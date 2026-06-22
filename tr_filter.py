"""
tr_filter.py — Identify transcription regulators from Coding Genes tab.

Strategy:
  1. Groq llama-3.3-70b classifies all 42k genes in batches of 50
  2. NCBI Gene API verifies flagged genes
  3. Confirmed hits written to 'Transcription Regulators' tab

Usage:
    python tr_filter.py              # full run (Groq + NCBI)
    python tr_filter.py --dry-run    # print matches, don't write to sheet
    python tr_filter.py --resume     # skip Groq, load groq_flagged.json → go to NCBI
    python tr_filter.py --groq-only  # run Groq pass only, save cache, stop
"""

import os, sys, time, json, argparse
from urllib import parse
import requests as req
from dotenv import load_dotenv
from google.oauth2.service_account import Credentials
import google.auth.transport.requests

load_dotenv()

# ── Config ────────────────────────────────────────────────────────────────────

SPREADSHEET_ID  = os.getenv("GOOGLE_SPREADSHEET_ID")
SA_FILE         = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
CODING_TAB      = os.getenv("CODING_SHEET_TAB", "Coding-Genes")
OUTPUT_TAB      = "Transcription Regulators"
GROQ_API_KEY    = os.getenv("GROQ_API_KEY")
NCBI_API_KEY    = os.getenv("NCBI_API_KEY")
SHEETS_BASE     = "https://sheets.googleapis.com/v4/spreadsheets"
NCBI_BASE       = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
GROQ_URL        = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODEL      = "llama-3.3-70b-versatile"
GROQ_BATCH      = 50
SHEETS_TIMEOUT  = 90
CACHE_FILE      = "groq_flagged.json"
PROGRESS_FILE   = "groq_progress.json"    # tracks Groq batch progress
NCBI_CACHE_FILE = "ncbi_confirmed.json"   # tracks NCBI verification progress
FAILED_WRITE_FILE = "failed_sheet_write.json"  # last-resort dump if the sheet write fails

# Groq free tier: ~30 req/min. 2s delay = safe. On 429, cap wait at 60s.
GROQ_DELAY      = 2.0
GROQ_429_CAP    = 60   # never wait more than 60s on a 429

# NCBI retry config
NCBI_RETRIES    = 4    # attempts per gene before giving up
NCBI_RETRY_WAIT = 5    # seconds between retries (DNS failures need a real pause)

OUTPUT_HEADER = [
    "Gene Name", "Ensembl Gene ID", "Chromosome", "Start", "End",
    "Strand", "Gene Biotype", "Source DB", "Version",
    "NCBI Gene ID", "NCBI Description", "Groq Reasoning"
]

# ── Auth ──────────────────────────────────────────────────────────────────────

def get_token() -> str:
    creds = Credentials.from_service_account_file(
        SA_FILE, scopes=["https://www.googleapis.com/auth/spreadsheets"]
    )
    creds.refresh(google.auth.transport.requests.Request())
    return creds.token

# ── Sheets helpers ────────────────────────────────────────────────────────────

# Characters that must survive un-encoded in the URL path for the Sheets API
# to parse an A1 range correctly. Google's range parser wants a literal `'`
# around quoted sheet names — if `quote()` is allowed to percent-encode it to
# `%27`, the API rejects the whole range with "Unable to parse range", even
# though the same encoding works fine for unquoted tab names. `!` and `:`
# also need to stay literal (range separator and row:col separator).
RANGE_SAFE_CHARS = "!:'"

def a1_range(tab: str, cells: str) -> str:
    """
    Build a valid A1-notation range. Sheet names containing anything
    other than letters/digits/underscore (e.g. spaces, hyphens) MUST be
    wrapped in single quotes per Google's A1 syntax, or the API returns
    'Unable to parse range'. Embedded single quotes are escaped by doubling.
    Example: a1_range("Transcription Regulators", "A1") -> "'Transcription Regulators'!A1"
    """
    needs_quoting = not tab.replace("_", "").isalnum()
    name = "'" + tab.replace("'", "''") + "'" if needs_quoting else tab
    return f"{name}!{cells}"

def sheets_get(token: str, range_: str) -> list:
    url  = f"{SHEETS_BASE}/{SPREADSHEET_ID}/values/{req.utils.quote(range_, safe=RANGE_SAFE_CHARS)}"
    resp = req.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=SHEETS_TIMEOUT)
    resp.raise_for_status()
    return resp.json().get("values", [])

def print_cell_usage(token: str):
    url  = f"{SHEETS_BASE}/{SPREADSHEET_ID}?fields=sheets.properties"
    resp = req.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=SHEETS_TIMEOUT)
    resp.raise_for_status()
    total = 0
    for s in resp.json()["sheets"]:
        p = s["properties"]
        g = p.get("gridProperties", {})
        cells = g.get("rowCount", 0) * g.get("columnCount", 0)
        total += cells
        print(f"  {p['title']!r}: {g.get('rowCount',0)} x {g.get('columnCount',0)} = {cells:,} cells")
    print(f"  TOTAL: {total:,} / 10,000,000")

def ensure_tab(token: str, title: str):
    """Create the tab if it doesn't exist. If it already exists, do nothing."""
    url  = f"{SHEETS_BASE}/{SPREADSHEET_ID}?fields=sheets.properties.title"
    resp = req.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=SHEETS_TIMEOUT)
    resp.raise_for_status()
    titles = [s["properties"]["title"] for s in resp.json().get("sheets", [])]
    print(f"  Existing tabs: {titles}")
    if title in titles:
        print(f"  Tab '{title}' already exists — skipping creation.")
        return
    body = {"requests": [{"addSheet": {"properties": {
        "title": title,
        "gridProperties": {"rowCount": 1000, "columnCount": len(OUTPUT_HEADER) + 2}
    }}}]}
    r = req.post(
        f"{SHEETS_BASE}/{SPREADSHEET_ID}:batchUpdate",
        headers={"Authorization": f"Bearer {token}"},
        json=body, timeout=SHEETS_TIMEOUT
    )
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
        if not resp.ok:
            print(f"    [ERROR] Sheets clear failed ({resp.status_code}): {resp.text}")
        resp.raise_for_status()

def sheets_append(token: str, tab: str, rows: list):
    """
    Append rows to a tab. On failure, print Google's actual error body
    (raise_for_status alone discards it, which hides the real cause of 400s)
    and dump the payload to disk so the run's results aren't lost.

    NOTE: the range must be a real range (e.g. "A:Z"), not a bare single
    cell like "A1". The append endpoint's URL path is
    .../values/{range}:append — with a bare "A1" that produces the literal
    path segment "A1:append", which Google's A1-notation parser reads as
    range "A1:append" (interpreting "append" as a bogus column reference)
    and rejects with "Unable to parse range". Using a column range avoids
    the ambiguity entirely, and append() ignores width beyond the data
    anyway — it just searches the range for the existing table and appends
    after it.
    """
    url = (f"{SHEETS_BASE}/{SPREADSHEET_ID}/values/"
           f"{req.utils.quote(a1_range(tab, 'A:Z'), safe=RANGE_SAFE_CHARS)}:append"
           f"?valueInputOption=RAW&insertDataOption=INSERT_ROWS")
    resp = req.post(url, headers={"Authorization": f"Bearer {token}"},
                     json={"values": rows}, timeout=SHEETS_TIMEOUT)
    if not resp.ok:
        print(f"    [ERROR] Sheets append failed ({resp.status_code}): {resp.text}")
        try:
            with open(FAILED_WRITE_FILE, "w") as f:
                json.dump({"tab": tab, "rows": rows}, f)
            print(f"    [INFO] Payload saved to {FAILED_WRITE_FILE} — rerun a write "
                  f"from this file once the cause is fixed, no need to redo NCBI/Groq.")
        except Exception as e:
            print(f"    [WARN] Could not save failed payload: {e}")
    resp.raise_for_status()

# ── Groq pass ─────────────────────────────────────────────────────────────────

GROQ_SYSTEM = """You are a genomics expert. Given a list of human gene symbols,
identify which are transcription regulators. This includes:
- Transcription factors (bind DNA to activate/repress genes)
- Transcriptional co-activators and co-repressors
- Chromatin remodelers and histone modifiers
- RNA polymerase subunits and general transcription factors
- Nuclear receptors

Respond ONLY with valid JSON. No trailing commas. No text outside the JSON.
Format: {"regulators": [{"gene": "SYMBOL", "reason": "brief reason"}]}
Only include genes you are confident are transcription regulators.
If none qualify, return: {"regulators": []}"""

def parse_groq_json(content: str) -> list:
    """Parse Groq response, stripping markdown fences and fixing common JSON issues."""
    content = content.strip()
    # Strip ```json ... ``` or ``` ... ```
    if content.startswith("```"):
        parts = content.split("```")
        content = parts[1] if len(parts) > 1 else content
        if content.startswith("json"):
            content = content[4:]
    content = content.strip()
    # Fix trailing commas before ] or } (common LLM mistake)
    import re
    content = re.sub(r',\s*([}\]])', r'\1', content)
    return json.loads(content).get("regulators", [])

def groq_classify(gene_symbols: list, retries: int = 5) -> list:
    """Send a batch to Groq with capped exponential backoff on 429s."""
    prompt = "Classify these human genes:\n" + ", ".join(gene_symbols)
    for attempt in range(retries):
        try:
            resp = req.post(
                GROQ_URL,
                headers={"Authorization": f"Bearer {GROQ_API_KEY}",
                         "Content-Type": "application/json"},
                json={
                    "model":       GROQ_MODEL,
                    "messages":    [
                        {"role": "system", "content": GROQ_SYSTEM},
                        {"role": "user",   "content": prompt}
                    ],
                    "temperature": 0.1,
                    "max_tokens":  2048,
                },
                timeout=60
            )

            if resp.status_code == 429:
                raw_wait   = int(resp.headers.get("Retry-After", 30))
                wait       = min(raw_wait, GROQ_429_CAP)
                print(f"    [429] Rate limited — waiting {wait}s "
                      f"(attempt {attempt+1}/{retries})...")
                time.sleep(wait)
                continue

            resp.raise_for_status()
            return parse_groq_json(resp.json()["choices"][0]["message"]["content"])

        except json.JSONDecodeError as e:
            print(f"    [WARN] JSON parse error (attempt {attempt+1}): {e} — retrying...")
            time.sleep(2 ** attempt)
        except req.exceptions.HTTPError:
            raise
        except Exception as e:
            wait = min(2 ** attempt, 30)
            print(f"    [WARN] Groq attempt {attempt+1} failed: {e} — retrying in {wait}s...")
            time.sleep(wait)

    print("    [WARN] Batch skipped after all retries.")
    return []

# ── NCBI verify ───────────────────────────────────────────────────────────────

TR_NCBI_KEYWORDS = [
    "transcription factor", "transcription regulator", "transcriptional",
    "dna-binding", "rna polymerase", "chromatin", "histone",
    "coactivator", "corepressor", "nuclear receptor", "zinc finger",
    "homeobox", "helix-loop-helix", "leucine zipper",
]

def ncbi_verify(gene_symbol: str) -> tuple:
    """
    Query NCBI Gene. Returns (is_tr, ncbi_gene_id, description).
    Retries up to NCBI_RETRIES times on transient network errors with a fixed wait.
    """
    key_part = f"&api_key={NCBI_API_KEY}" if NCBI_API_KEY else ""
    search_url = (f"{NCBI_BASE}/esearch.fcgi?db=gene&term="
                  f"{parse.quote(gene_symbol + '[Gene Name] AND Homo sapiens[Organism]')}"
                  f"&retmax=1&retmode=json{key_part}")

    for attempt in range(NCBI_RETRIES):
        try:
            sr = req.get(search_url, timeout=20)
            sr.raise_for_status()
            ids = sr.json().get("esearchresult", {}).get("idlist", [])
            if not ids:
                return False, "", ""

            gene_id = ids[0]
            time.sleep(0.11 if NCBI_API_KEY else 0.34)

            sumr = req.get(
                f"{NCBI_BASE}/esummary.fcgi?db=gene&id={gene_id}&retmode=json{key_part}",
                timeout=20)
            sumr.raise_for_status()
            doc      = sumr.json().get("result", {}).get(gene_id, {})
            desc     = doc.get("description", "")
            combined = (desc + " " + doc.get("summary", "")).lower()
            is_tr    = any(kw in combined for kw in TR_NCBI_KEYWORDS)
            return is_tr, gene_id, desc

        except Exception as e:
            if attempt < NCBI_RETRIES - 1:
                print(f"    [WARN] NCBI lookup failed for {gene_symbol} "
                      f"(attempt {attempt+1}/{NCBI_RETRIES}): {type(e).__name__} — "
                      f"retrying in {NCBI_RETRY_WAIT}s...")
                time.sleep(NCBI_RETRY_WAIT)
            else:
                print(f"    [WARN] NCBI lookup failed for {gene_symbol} "
                      f"after {NCBI_RETRIES} attempts: {e}")

    return False, "", ""

# ── NCBI cache ────────────────────────────────────────────────────────────────

def _save_ncbi_cache(ncbi_done: dict, confirmed: list):
    """Persist NCBI verification progress to disk."""
    payload = {
        "done": list(ncbi_done.values()),
        "confirmed": [
            {"symbol": sym, "ncbi_id": nid, "ncbi_desc": ndesc, "reason": reason}
            for sym, nid, ndesc, reason in confirmed
        ]
    }
    with open(NCBI_CACHE_FILE, "w") as f:
        json.dump(payload, f, indent=2)

# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run",   action="store_true",
                        help="Print matches without writing to sheet")
    parser.add_argument("--resume",    action="store_true",
                        help=f"Skip Groq pass entirely — load {CACHE_FILE} and go to NCBI")
    parser.add_argument("--groq-only", action="store_true",
                        help="Run Groq pass only, save cache, then stop")
    parser.add_argument("--write-failed", action="store_true",
                        help=f"Retry the sheet write using the saved {FAILED_WRITE_FILE} "
                             f"payload, skipping Groq/NCBI entirely")
    args = parser.parse_args()

    print("Authenticating...")
    token = get_token()

    if args.write_failed:
        if not os.path.exists(FAILED_WRITE_FILE):
            print(f"ERROR: {FAILED_WRITE_FILE} not found — nothing to retry.")
            sys.exit(1)
        with open(FAILED_WRITE_FILE) as f:
            saved = json.load(f)
        tab, rows = saved["tab"], saved["rows"]
        print(f"--write-failed: retrying write of {len(rows) - 1:,} rows to '{tab}' "
              f"from {FAILED_WRITE_FILE}...")
        print_cell_usage(token)
        ensure_tab(token, tab)
        sheets_clear(token, tab)
        sheets_append(token, tab, rows)
        print(f"  ✓ Done — '{tab}' tab updated")
        os.remove(FAILED_WRITE_FILE)
        print(f"  Cleaned up {FAILED_WRITE_FILE}")
        return

    # ── Read genes ────────────────────────────────────────────────────────────
    print(f"Reading '{CODING_TAB}'...")
    rows = sheets_get(token, a1_range(CODING_TAB, "A:I"))
    if not rows:
        print("No data found."); sys.exit(1)

    data        = [r for r in rows[1:]
                   if r and r[0].strip() and not r[0].strip().startswith("──")]
    gene_rows   = {r[0].strip().upper(): r for r in data}
    all_symbols = list(gene_rows.keys())
    print(f"  {len(all_symbols):,} genes loaded")

    # ── Groq pass ─────────────────────────────────────────────────────────────
    if args.resume:
        if not os.path.exists(CACHE_FILE):
            print(f"ERROR: {CACHE_FILE} not found. Run without --resume first.")
            sys.exit(1)
        print(f"--resume: loading Groq cache from {CACHE_FILE}...")
        with open(CACHE_FILE) as f:
            groq_flagged = json.load(f)
        print(f"  {len(groq_flagged):,} candidates loaded")
    else:
        start_batch  = 0
        groq_flagged = {}
        if os.path.exists(PROGRESS_FILE):
            with open(PROGRESS_FILE) as f:
                prog = json.load(f)
            start_batch  = prog.get("next_batch", 0)
            groq_flagged = prog.get("flagged", {})
            if start_batch > 0:
                print(f"  Resuming Groq from batch {start_batch + 1} "
                      f"({len(groq_flagged):,} already flagged)...")

        total_batches = (len(all_symbols) + GROQ_BATCH - 1) // GROQ_BATCH
        print(f"\nGroq classification ({len(all_symbols):,} genes, "
              f"batches of {GROQ_BATCH}, starting at {start_batch + 1}/{total_batches})...")

        for i in range(start_batch * GROQ_BATCH, len(all_symbols), GROQ_BATCH):
            batch     = all_symbols[i:i + GROQ_BATCH]
            batch_num = i // GROQ_BATCH + 1

            if batch_num % 50 == 0 or batch_num == start_batch + 1:
                print(f"  Batch {batch_num}/{total_batches} "
                      f"— flagged so far: {len(groq_flagged):,}")

            hits = groq_classify(batch)
            for h in hits:
                sym = h.get("gene", "").upper()
                if sym in gene_rows:
                    groq_flagged[sym] = h.get("reason", "")

            with open(PROGRESS_FILE, "w") as f:
                json.dump({"next_batch": batch_num, "flagged": groq_flagged}, f)
            with open(CACHE_FILE, "w") as f:
                json.dump(groq_flagged, f, indent=2)

            time.sleep(GROQ_DELAY)

        print(f"\n  ✓ Groq flagged {len(groq_flagged):,} candidates")

        if args.groq_only:
            print(f"  --groq-only: stopping here. Run with --resume to do NCBI verification.")
            return

    # ── NCBI verification ─────────────────────────────────────────────────────

    # Load any previously saved NCBI progress
    ncbi_done            = {}
    ncbi_confirmed_saved = []

    if os.path.exists(NCBI_CACHE_FILE):
        with open(NCBI_CACHE_FILE) as f:
            saved = json.load(f)
        ncbi_done            = {e["symbol"]: e for e in saved.get("done", [])}
        ncbi_confirmed_saved = [
            (e["symbol"], e["ncbi_id"], e["ncbi_desc"], e["reason"])
            for e in saved.get("confirmed", [])
        ]
        if ncbi_done:
            print(f"  Resuming NCBI from checkpoint — "
                  f"{len(ncbi_done):,} already checked, "
                  f"{len(ncbi_confirmed_saved):,} confirmed so far")

    candidates = list(groq_flagged.items())
    remaining  = [(sym, reason) for sym, reason in candidates if sym not in ncbi_done]
    confirmed  = list(ncbi_confirmed_saved)

    print(f"\nNCBI verification ({len(candidates):,} candidates, "
          f"{len(remaining):,} remaining)...")

    for idx, (symbol, reason) in enumerate(remaining, 1):
        if idx % 100 == 0:
            print(f"  Verified {idx}/{len(remaining)} remaining "
                  f"— confirmed so far: {len(confirmed):,}")

        is_tr, ncbi_id, ncbi_desc = ncbi_verify(symbol)

        ncbi_done[symbol] = {"symbol": symbol, "is_tr": is_tr,
                             "ncbi_id": ncbi_id, "ncbi_desc": ncbi_desc}
        if is_tr:
            confirmed.append((symbol, ncbi_id, ncbi_desc, reason))

        if idx % 25 == 0:
            _save_ncbi_cache(ncbi_done, confirmed)

    _save_ncbi_cache(ncbi_done, confirmed)
    print(f"\n  ✓ NCBI confirmed {len(confirmed):,} transcription regulators")

    # ── Build output rows ─────────────────────────────────────────────────────
    out_rows = []
    for symbol, ncbi_id, ncbi_desc, groq_reason in sorted(confirmed):
        row    = gene_rows.get(symbol, [symbol])
        padded = row + [""] * (9 - len(row))
        out_rows.append(padded[:9] + [ncbi_id, ncbi_desc[:300], groq_reason[:300]])

    if args.dry_run:
        print(f"\n── DRY RUN — first 20 confirmed hits ──")
        print(f"{'Gene':<20} {'NCBI Desc':<50} {'Groq Reason'}")
        print("-" * 100)
        for r in out_rows[:20]:
            print(f"{r[0]:<20} {r[10][:50]:<50} {r[11][:40]}")
        print(f"\n  Total: {len(out_rows):,} would be written to '{OUTPUT_TAB}'")
        return

    # ── Write to sheet ────────────────────────────────────────────────────────
    print(f"\nWriting {len(out_rows):,} rows to '{OUTPUT_TAB}'...")
    print("  Refreshing auth token before write...")
    token = get_token()   # refresh — NCBI pass can exceed the 1hr token expiry
    ensure_tab(token, OUTPUT_TAB)
    sheets_clear(token, OUTPUT_TAB)
    sheets_append(token, OUTPUT_TAB, [OUTPUT_HEADER] + out_rows)
    print(f"  ✓ Done — '{OUTPUT_TAB}' tab updated")

    # Clean up NCBI cache on successful write
    if os.path.exists(NCBI_CACHE_FILE):
        os.remove(NCBI_CACHE_FILE)
        print(f"  Cleaned up {NCBI_CACHE_FILE}")


if __name__ == "__main__":
    main()