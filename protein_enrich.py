"""
protein_enrich.py — Add protein-level data to the 'Transcription Regulators' tab.

For each of the 750 confirmed TRs (read from the sheet), this fetches:
  1. Ensembl canonical transcript + protein ID (ENSP)              [Ensembl REST]
  2. UniProt accession, cross-referenced from the ENSP              [Ensembl REST xrefs]
  3. Protein sequence (FASTA / raw amino acids)                     [Ensembl REST sequence]
  4. Domain/family annotation: Pfam IDs, InterPro IDs, DNA-binding
     domain keywords if present                                    [UniProt REST]

Writes a new tab 'TR Protein Data' with one row per gene, so the original
'Transcription Regulators' tab stays untouched.

Usage:
    python protein_enrich.py              # full run
    python protein_enrich.py --dry-run    # print first 10 rows, don't write
    python protein_enrich.py --resume     # skip already-done genes (checkpoint file)
"""

import os, sys, time, json, argparse
import requests as req
from dotenv import load_dotenv
from google.oauth2.service_account import Credentials
import google.auth.transport.requests

load_dotenv()

# ── Config ────────────────────────────────────────────────────────────────────

SPREADSHEET_ID = os.getenv("GOOGLE_SPREADSHEET_ID")
SA_FILE        = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
INPUT_TAB      = "Transcription Regulators"
OUTPUT_TAB     = "TR Protein Data"
SHEETS_BASE    = "https://sheets.googleapis.com/v4/spreadsheets"
SHEETS_TIMEOUT = 90

ENSEMBL_BASE   = "https://rest.ensembl.org"
UNIPROT_BASE   = "https://rest.uniprot.org"

CHECKPOINT_FILE = "protein_enrich_progress.json"
FAILED_WRITE_FILE = "protein_enrich_failed_write.json"

RANGE_SAFE_CHARS = "!:'"

# Ensembl REST: be polite — they rate limit aggressively without a key.
ENSEMBL_DELAY = 0.2   # ~5 req/s, under their ~15/s burst cap with margin
ENSEMBL_RETRIES = 4

OUTPUT_HEADER = [
    "Gene Name", "Ensembl Gene ID", "Ensembl Transcript ID", "Ensembl Protein ID",
    "UniProt Accession", "Protein Length (aa)", "Protein Sequence",
    "Pfam IDs", "InterPro IDs", "DNA-Binding Domain Keywords",
]

# ── Auth ──────────────────────────────────────────────────────────────────────

def get_token() -> str:
    creds = Credentials.from_service_account_file(
        SA_FILE, scopes=["https://www.googleapis.com/auth/spreadsheets"]
    )
    creds.refresh(google.auth.transport.requests.Request())
    return creds.token

# ── Sheets helpers ────────────────────────────────────────────────────────────

def a1_range(tab: str, cells: str) -> str:
    needs_quoting = not tab.replace("_", "").isalnum()
    name = "'" + tab.replace("'", "''") + "'" if needs_quoting else tab
    return f"{name}!{cells}"

def sheets_get(token: str, range_: str) -> list:
    url  = f"{SHEETS_BASE}/{SPREADSHEET_ID}/values/{req.utils.quote(range_, safe=RANGE_SAFE_CHARS)}"
    resp = req.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=SHEETS_TIMEOUT)
    resp.raise_for_status()
    return resp.json().get("values", [])

def ensure_tab(token: str, title: str):
    url  = f"{SHEETS_BASE}/{SPREADSHEET_ID}?fields=sheets.properties.title"
    resp = req.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=SHEETS_TIMEOUT)
    resp.raise_for_status()
    titles = [s["properties"]["title"] for s in resp.json().get("sheets", [])]
    if title in titles:
        print(f"  Tab '{title}' already exists — skipping creation.")
        return
    body = {"requests": [{"addSheet": {"properties": {
        "title": title,
        "gridProperties": {"rowCount": 1000, "columnCount": len(OUTPUT_HEADER) + 2}
    }}}]}
    r = req.post(f"{SHEETS_BASE}/{SPREADSHEET_ID}:batchUpdate",
                  headers={"Authorization": f"Bearer {token}"}, json=body, timeout=SHEETS_TIMEOUT)
    if r.status_code == 400:
        msg = r.json().get("error", {}).get("message", "")
        if "already exists" in msg.lower():
            print(f"  Tab '{title}' already exists — continuing.")
            return
        print(f"  [ERROR] addSheet failed (400): {msg}")
    r.raise_for_status()
    print(f"  Tab '{title}' created.")

def sheets_clear(token: str, tab: str):
    url  = f"{SHEETS_BASE}/{SPREADSHEET_ID}/values/{req.utils.quote(a1_range(tab, 'A:Z'), safe=RANGE_SAFE_CHARS)}/clear"
    resp = req.post(url, headers={"Authorization": f"Bearer {token}"}, timeout=SHEETS_TIMEOUT)
    if resp.status_code != 404:
        resp.raise_for_status()

def sheets_append(token: str, tab: str, rows: list):
    url = (f"{SHEETS_BASE}/{SPREADSHEET_ID}/values/"
           f"{req.utils.quote(a1_range(tab, 'A:Z'), safe=RANGE_SAFE_CHARS)}:append"
           f"?valueInputOption=RAW&insertDataOption=INSERT_ROWS")
    resp = req.post(url, headers={"Authorization": f"Bearer {token}"},
                     json={"values": rows}, timeout=SHEETS_TIMEOUT)
    if not resp.ok:
        print(f"    [ERROR] Sheets append failed ({resp.status_code}): {resp.text}")
        with open(FAILED_WRITE_FILE, "w") as f:
            json.dump({"tab": tab, "rows": rows}, f)
        print(f"    [INFO] Payload saved to {FAILED_WRITE_FILE}")
    resp.raise_for_status()

# ── Ensembl ───────────────────────────────────────────────────────────────────

def ensembl_get(path: str) -> dict | None:
    """GET against Ensembl REST with retry on 429/5xx. Returns None on 404 (no data)."""
    url = f"{ENSEMBL_BASE}{path}"
    for attempt in range(ENSEMBL_RETRIES):
        try:
            r = req.get(url, headers={"Content-Type": "application/json"}, timeout=20)
            if r.status_code == 404:
                return None
            if r.status_code == 429:
                wait = int(r.headers.get("Retry-After", 2))
                time.sleep(min(wait, 30))
                continue
            r.raise_for_status()
            return r.json()
        except req.exceptions.RequestException as e:
            if attempt < ENSEMBL_RETRIES - 1:
                time.sleep(2 ** attempt)
            else:
                print(f"    [WARN] Ensembl request failed: {path} — {e}")
                return None
    return None

def get_canonical_protein_id(ensembl_gene_id: str) -> str | None:
    """Lookup gene with expand=1 to get transcripts; pick the canonical one's translation ID."""
    data = ensembl_get(f"/lookup/id/{ensembl_gene_id}?expand=1;content-type=application/json")
    if not data:
        return None, None
    transcripts = data.get("Transcript", [])
    canonical = next((t for t in transcripts if t.get("is_canonical")), None)
    if not canonical and transcripts:
        canonical = transcripts[0]  # fall back to first transcript
    if not canonical:
        return None, None
    translation = canonical.get("Translation")
    if not translation:
        return canonical.get("id"), None  # transcript exists but non-coding/no translation
    return canonical.get("id"), translation.get("id")

def get_uniprot_accession(ensp_id: str) -> str | None:
    """Cross-reference ENSP -> UniProt/Swiss-Prot accession via Ensembl xrefs."""
    data = ensembl_get(f"/xrefs/id/{ensp_id}?content-type=application/json;external_db=Uniprot/SWISSPROT")
    if not data:
        # fall back to TrEMBL if no reviewed Swiss-Prot entry
        data = ensembl_get(f"/xrefs/id/{ensp_id}?content-type=application/json;external_db=Uniprot/SPTREMBL")
    if not data:
        return None
    return data[0].get("primary_id") if data else None

def get_protein_sequence(ensp_id: str) -> str | None:
    data = ensembl_get(f"/sequence/id/{ensp_id}?content-type=application/json;type=protein")
    if not data:
        return None
    return data.get("seq")

# ── UniProt ───────────────────────────────────────────────────────────────────

def uniprot_get_domains(accession: str) -> tuple:
    """
    Fetch a UniProt entry and pull Pfam IDs, InterPro IDs, and any
    DNA-binding-related feature/keyword descriptions.
    Returns (pfam_ids, interpro_ids, dna_binding_keywords) as comma-joined strings.
    """
    url = f"{UNIPROT_BASE}/uniprotkb/{accession}.json"
    for attempt in range(3):
        try:
            r = req.get(url, timeout=20)
            if r.status_code == 404:
                return "", "", ""
            r.raise_for_status()
            data = r.json()
            break
        except req.exceptions.RequestException:
            if attempt < 2:
                time.sleep(2 ** attempt)
            else:
                return "", "", ""

    pfam_ids, interpro_ids = [], []
    for xref in data.get("uniProtKBCrossReferences", []):
        if xref.get("database") == "Pfam":
            pfam_ids.append(xref.get("id", ""))
        elif xref.get("database") == "InterPro":
            interpro_ids.append(xref.get("id", ""))

    dna_binding_kw = []
    for feature in data.get("features", []):
        if feature.get("type") == "DNA binding":
            desc = feature.get("description", "")
            if desc:
                dna_binding_kw.append(desc)

    return ", ".join(pfam_ids), ", ".join(interpro_ids), "; ".join(dna_binding_kw)

# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="Print first 10 rows, don't write")
    parser.add_argument("--resume",  action="store_true", help="Resume from checkpoint")
    args = parser.parse_args()

    print("Authenticating...")
    token = get_token()

    print(f"Reading '{INPUT_TAB}'...")
    rows = sheets_get(token, a1_range(INPUT_TAB, "A:L"))
    if not rows:
        print("No data found."); sys.exit(1)

    header = rows[0]
    data   = rows[1:]
    name_idx = header.index("Gene Name")
    ens_idx  = header.index("Ensembl Gene ID")
    print(f"  {len(data):,} genes loaded from '{INPUT_TAB}'")

    done = {}
    if args.resume and os.path.exists(CHECKPOINT_FILE):
        with open(CHECKPOINT_FILE) as f:
            done = json.load(f)
        print(f"  Resuming — {len(done):,} already processed")

    out_rows = []
    for idx, row in enumerate(data, 1):
        gene_name = row[name_idx] if len(row) > name_idx else ""
        ensembl_gene_id = row[ens_idx] if len(row) > ens_idx else ""

        if not ensembl_gene_id:
            continue

        if ensembl_gene_id in done:
            out_rows.append(done[ensembl_gene_id])
            continue

        if idx % 50 == 0:
            print(f"  {idx}/{len(data)} processed...")

        transcript_id, ensp_id = get_canonical_protein_id(ensembl_gene_id)
        time.sleep(ENSEMBL_DELAY)

        uniprot_acc, seq, pfam, interpro, dna_kw = "", "", "", "", ""
        if ensp_id:
            uniprot_acc = get_uniprot_accession(ensp_id) or ""
            time.sleep(ENSEMBL_DELAY)
            seq = get_protein_sequence(ensp_id) or ""
            time.sleep(ENSEMBL_DELAY)
            if uniprot_acc:
                pfam, interpro, dna_kw = uniprot_get_domains(uniprot_acc)

        out_row = [
            gene_name, ensembl_gene_id, transcript_id or "", ensp_id or "",
            uniprot_acc, str(len(seq)) if seq else "", seq,
            pfam, interpro, dna_kw,
        ]
        out_rows.append(out_row)
        done[ensembl_gene_id] = out_row

        if idx % 20 == 0:
            with open(CHECKPOINT_FILE, "w") as f:
                json.dump(done, f)

    with open(CHECKPOINT_FILE, "w") as f:
        json.dump(done, f)

    if args.dry_run:
        print(f"\n── DRY RUN — first 10 rows ──")
        for r in out_rows[:10]:
            seq_preview = (r[6][:40] + "...") if r[6] else "(no sequence)"
            print(f"  {r[0]:<15} ENSP={r[3]:<18} UniProt={r[4]:<10} len={r[5]:<6} seq={seq_preview}")
        print(f"\n  Total: {len(out_rows):,} would be written to '{OUTPUT_TAB}'")
        return

    print(f"\nWriting {len(out_rows):,} rows to '{OUTPUT_TAB}'...")
    token = get_token()
    ensure_tab(token, OUTPUT_TAB)
    sheets_clear(token, OUTPUT_TAB)
    sheets_append(token, OUTPUT_TAB, [OUTPUT_HEADER] + out_rows)
    print(f"  ✓ Done — '{OUTPUT_TAB}' tab updated")

    if os.path.exists(CHECKPOINT_FILE):
        os.remove(CHECKPOINT_FILE)


if __name__ == "__main__":
    main()