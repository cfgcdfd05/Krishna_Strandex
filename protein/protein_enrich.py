"""
protein/protein_enrich.py — Add protein-level data to the
'Transcription Regulators' tab.

For each confirmed TR (read from the sheet), fetches:
  1. Ensembl canonical transcript + protein ID (ENSP)    [Ensembl REST]
  2. UniProt accession, cross-referenced from ENSP        [Ensembl REST xrefs]
  3. Protein sequence (raw amino acids)                   [Ensembl REST sequence]
  4. Domain annotation: Pfam IDs, InterPro IDs,
     DNA-binding domain keywords                          [UniProt REST]

Writes a new 'TR Protein Data' tab — the original
'Transcription Regulators' tab is never modified.

Usage:
    python -m protein.protein_enrich              # full run
    python -m protein.protein_enrich --dry-run    # print first 10 rows, don't write
    python -m protein.protein_enrich --resume     # skip already-done genes (checkpoint)

Changes from original:
  - ensembl_get: 500 errors now return None instead of raising (Ensembl
    internal errors on specific IDs should not abort the whole run)
  - get_canonical_protein_id: two-step lookup — lightweight /lookup/id
    first (no expand) to get canonical_transcript ID, then expand only
    that one transcript. Avoids the large expand=1 payload that was
    timing out.
  - ENSEMBL_DELAY raised to 0.5s (~2 req/s) to stay well under rate limit
  - ENSEMBL_RETRIES raised to 4; backoff raised to 5*(attempt+1) seconds
  - ENSEMBL_TIMEOUT raised to 45s
  - get_protein_sequence: fallback to gene-level sequence fetch if
    ENSP-level returns None (handles retired/merged ENSP IDs)
  - Per-gene try/except in main() so one bad gene never aborts the run
"""

import os, sys, time, json, argparse
import requests as req

from lib import sheets_auth, sheets_helpers as sh

# ── Config ────────────────────────────────────────────────────────────────────

INPUT_TAB  = "Transcription Regulators"
OUTPUT_TAB = "TR Protein Data"

ENSEMBL_BASE    = "https://rest.ensembl.org"
UNIPROT_BASE    = "https://rest.uniprot.org"
ENSEMBL_DELAY   = 0.5    # ~2 req/s — well under Ensembl's burst cap with margin
ENSEMBL_RETRIES = 4
ENSEMBL_TIMEOUT = 45     # raised from 30 — expand calls can be slow

CHECKPOINT_FILE   = "state/protein_enrich_progress.json"
FAILED_WRITE_FILE = "state/protein_enrich_failed_write.json"

OUTPUT_HEADER = [
    "Gene Name", "Ensembl Gene ID", "Ensembl Transcript ID", "Ensembl Protein ID",
    "UniProt Accession", "Protein Length (aa)", "Protein Sequence",
    "Pfam IDs", "InterPro IDs", "DNA-Binding Domain Keywords",
]


# ── Ensembl ───────────────────────────────────────────────────────────────────

def ensembl_get(path: str) -> dict | None:
    """
    GET against Ensembl REST with retry on 429/5xx.
    Returns None on 404 (no data) or 500 (Ensembl internal error on this ID).
    Retries with escalating backoff on timeouts and connection errors.
    """
    url = f"{ENSEMBL_BASE}{path}"
    for attempt in range(ENSEMBL_RETRIES):
        try:
            r = req.get(
                url,
                headers={"Content-Type": "application/json"},
                timeout=ENSEMBL_TIMEOUT,
            )
            # 404 = gene/protein not in Ensembl; 500 = Ensembl internal error
            # on this specific ID (retired, merged, assembly mismatch).
            # Both are unrecoverable for this ID — skip rather than crash.
            if r.status_code in (404, 500):
                return None
            if r.status_code == 429:
                wait = int(r.headers.get("Retry-After", 10))
                print(f"    [WARN] Ensembl 429 rate limit — waiting {wait}s")
                time.sleep(min(wait, 60))
                continue
            r.raise_for_status()
            return r.json()
        except req.exceptions.RequestException as e:
            wait = 5 * (attempt + 1)   # 5s, 10s, 15s, 20s
            if attempt < ENSEMBL_RETRIES - 1:
                print(f"    [WARN] Ensembl request failed (attempt {attempt+1}/{ENSEMBL_RETRIES},"
                      f" retrying in {wait}s): {path} — {e}")
                time.sleep(wait)
            else:
                print(f"    [WARN] Ensembl request failed: {path} — {e}")
                return None
    return None


def get_canonical_protein_id(ensembl_gene_id: str) -> tuple:
    """
    Two-step lookup:
      1. Lightweight /lookup/id (no expand) — gets canonical_transcript field fast.
      2. Expand only that one transcript to find its Translation (ENSP ID).

    This avoids fetching the full transcript tree for the gene in one call,
    which was timing out on genes with many transcripts.

    Returns (transcript_id, ensp_id). Either may be None.
    """
    # Step 1: lightweight gene lookup — just need the canonical_transcript pointer
    data = ensembl_get(
        f"/lookup/id/{ensembl_gene_id}"
        f"?content-type=application/json"
        f"&expand=0"
    )
    if not data:
        return None, None

    canonical_transcript_id = data.get("canonical_transcript")
    if not canonical_transcript_id:
        # Some entries don't have canonical_transcript set — fall back to
        # a full expand and pick the first transcript marked is_canonical
        data_expanded = ensembl_get(
            f"/lookup/id/{ensembl_gene_id}"
            f"?content-type=application/json"
            f"&expand=1"
        )
        if not data_expanded:
            return None, None
        transcripts = data_expanded.get("Transcript", [])
        canonical = next((t for t in transcripts if t.get("is_canonical")), None)
        if not canonical and transcripts:
            canonical = transcripts[0]
        if not canonical:
            return None, None
        translation = canonical.get("Translation")
        if not translation:
            return canonical.get("id"), None
        return canonical.get("id"), translation.get("id")

    # Strip version suffix if present (ENST00000123456.7 → ENST00000123456)
    canonical_transcript_id = canonical_transcript_id.split(".")[0]

    # Step 2: expand only this one transcript
    time.sleep(ENSEMBL_DELAY)
    transcript_data = ensembl_get(
        f"/lookup/id/{canonical_transcript_id}"
        f"?content-type=application/json"
        f"&expand=1"
    )
    if not transcript_data:
        return canonical_transcript_id, None

    translation = transcript_data.get("Translation")
    if not translation:
        # Non-coding transcript — no protein
        return canonical_transcript_id, None

    return canonical_transcript_id, translation.get("id")


def get_uniprot_accession(ensp_id: str) -> str | None:
    """
    Cross-reference ENSP -> UniProt accession via Ensembl xrefs.
    Tries Swiss-Prot (reviewed) first, falls back to TrEMBL.
    """
    data = ensembl_get(
        f"/xrefs/id/{ensp_id}"
        f"?content-type=application/json"
        f";external_db=Uniprot/SWISSPROT"
    )
    if not data:
        data = ensembl_get(
            f"/xrefs/id/{ensp_id}"
            f"?content-type=application/json"
            f";external_db=Uniprot/SPTREMBL"
        )
    if not data:
        return None
    return data[0].get("primary_id") if data else None


def get_protein_sequence(ensp_id: str, ensembl_gene_id: str = "") -> str | None:
    """
    Fetch protein sequence for an ENSP ID.
    Falls back to a gene-level sequence fetch if the ENSP endpoint returns
    None (handles retired/merged ENSP IDs that 500 or 404).
    """
    # Primary: fetch by ENSP
    data = ensembl_get(
        f"/sequence/id/{ensp_id}"
        f"?content-type=application/json"
        f";type=protein"
    )
    if data:
        return data.get("seq")

    # Fallback: fetch by gene ID with object_type=gene
    # Ensembl returns the canonical protein sequence in this case
    if ensembl_gene_id:
        print(f"    [INFO] ENSP sequence fetch failed for {ensp_id}, "
              f"trying gene-level fallback ({ensembl_gene_id})...")
        data = ensembl_get(
            f"/sequence/id/{ensembl_gene_id}"
            f"?content-type=application/json"
            f";type=protein"
            f";object_type=gene"
        )
        if data:
            return data.get("seq")

    return None


# ── UniProt ───────────────────────────────────────────────────────────────────

def uniprot_get_domains(accession: str) -> tuple:
    """Returns (pfam_ids, interpro_ids, dna_binding_keywords) as comma/semicolon strings."""
    url = f"{UNIPROT_BASE}/uniprotkb/{accession}.json"
    for attempt in range(3):
        try:
            r = req.get(url, timeout=ENSEMBL_TIMEOUT)
            if r.status_code == 404:
                return "", "", ""
            r.raise_for_status()
            data = r.json()
            break
        except req.exceptions.RequestException as e:
            if attempt < 2:
                wait = 5 * (attempt + 1)
                print(f"    [WARN] UniProt request failed (attempt {attempt+1}/3, "
                      f"retrying in {wait}s): {accession} — {e}")
                time.sleep(wait)
            else:
                print(f"    [WARN] UniProt request failed, skipping {accession}: {e}")
                return "", "", ""

    pfam_ids, interpro_ids, dna_binding_kw = [], [], []
    for xref in data.get("uniProtKBCrossReferences", []):
        if xref.get("database") == "Pfam":
            pfam_ids.append(xref.get("id", ""))
        elif xref.get("database") == "InterPro":
            interpro_ids.append(xref.get("id", ""))
    for feature in data.get("features", []):
        if feature.get("type") == "DNA binding":
            desc = feature.get("description", "")
            if desc:
                dna_binding_kw.append(desc)

    return ", ".join(pfam_ids), ", ".join(interpro_ids), "; ".join(dna_binding_kw)


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true",
                        help="Print first 10 rows, don't write to sheet")
    parser.add_argument("--resume", action="store_true",
                        help="Resume from checkpoint (skip already-done genes)")
    args = parser.parse_args()

    os.makedirs("state", exist_ok=True)

    print("Authenticating...")
    token = sheets_auth.get_token()

    print(f"Reading '{INPUT_TAB}'...")
    rows = sh.sheets_get(token, INPUT_TAB, "A:L")
    if not rows:
        print("No data found.")
        sys.exit(1)

    header = rows[0]
    data   = rows[1:]

    try:
        name_idx = header.index("Gene Name")
        ens_idx  = header.index("Ensembl Gene ID")
    except ValueError as e:
        print(f"ERROR: expected column not found in '{INPUT_TAB}' header: {e}")
        print(f"  Header found: {header}")
        sys.exit(1)

    print(f"  {len(data):,} genes loaded from '{INPUT_TAB}'")

    # Load checkpoint if resuming
    done = {}
    if args.resume and os.path.exists(CHECKPOINT_FILE):
        with open(CHECKPOINT_FILE) as f:
            done = json.load(f)
        print(f"  Resuming — {len(done):,} already processed")

    out_rows  = []
    skipped   = 0
    errored   = 0

    for idx, row in enumerate(data, 1):
        gene_name       = row[name_idx] if len(row) > name_idx else ""
        ensembl_gene_id = row[ens_idx]  if len(row) > ens_idx  else ""

        if not ensembl_gene_id:
            skipped += 1
            continue

        # Already processed in a previous run — use cached result
        if ensembl_gene_id in done:
            out_rows.append(done[ensembl_gene_id])
            continue

        if idx % 50 == 0:
            print(f"  {idx}/{len(data)} processed "
                  f"(done={len(done)}, errors={errored}, skipped={skipped})...")

        # Per-gene try/except — one bad gene never aborts the whole run
        try:
            transcript_id, ensp_id = get_canonical_protein_id(ensembl_gene_id)
            time.sleep(ENSEMBL_DELAY)

            uniprot_acc, seq, pfam, interpro, dna_kw = "", "", "", "", ""

            if ensp_id:
                uniprot_acc = get_uniprot_accession(ensp_id) or ""
                time.sleep(ENSEMBL_DELAY)

                seq = get_protein_sequence(ensp_id, ensembl_gene_id) or ""
                time.sleep(ENSEMBL_DELAY)

                if uniprot_acc:
                    pfam, interpro, dna_kw = uniprot_get_domains(uniprot_acc)

        except Exception as e:
            print(f"    [ERROR] Unexpected error for {gene_name} ({ensembl_gene_id}): {e}")
            errored += 1
            # Write a partial row so the gene isn't silently dropped from output
            out_row = [
                gene_name, ensembl_gene_id, "", "", "", "", "",
                "", "", f"ERROR: {e}",
            ]
            out_rows.append(out_row)
            done[ensembl_gene_id] = out_row
            continue

        out_row = [
            gene_name,
            ensembl_gene_id,
            transcript_id or "",
            ensp_id or "",
            uniprot_acc,
            str(len(seq)) if seq else "",
            seq,
            pfam,
            interpro,
            dna_kw,
        ]
        out_rows.append(out_row)
        done[ensembl_gene_id] = out_row

        # Checkpoint every 20 genes — limits work lost if run is interrupted
        if idx % 20 == 0:
            with open(CHECKPOINT_FILE, "w") as f:
                json.dump(done, f)

    # Final checkpoint save
    with open(CHECKPOINT_FILE, "w") as f:
        json.dump(done, f)

    print(f"\n  Finished: {len(out_rows):,} rows, {errored} errors, {skipped} skipped")

    if args.dry_run:
        print(f"\n-- DRY RUN — first 10 rows --")
        for r in out_rows[:10]:
            seq_preview = (r[6][:40] + "...") if r[6] else "(no sequence)"
            print(f"  {r[0]:<15} ENSP={r[3]:<18} UniProt={r[4]:<10} "
                  f"len={r[5]:<6} seq={seq_preview}")
        print(f"\n  Total: {len(out_rows):,} would be written to '{OUTPUT_TAB}'")
        return

    print(f"\nWriting {len(out_rows):,} rows to '{OUTPUT_TAB}'...")
    token = sheets_auth.get_token()   # refresh — Ensembl pass can exceed 1hr token lifetime
    sh.ensure_tab(token, OUTPUT_TAB)
    sh.sheets_clear(token, OUTPUT_TAB)
    sh.sheets_append(token, OUTPUT_TAB, [OUTPUT_HEADER] + out_rows)
    print(f"  done — '{OUTPUT_TAB}' tab updated")

    if os.path.exists(CHECKPOINT_FILE):
        os.remove(CHECKPOINT_FILE)
        print(f"  Cleaned up {CHECKPOINT_FILE}")


if __name__ == "__main__":
    main()