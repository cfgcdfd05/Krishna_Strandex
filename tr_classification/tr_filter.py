"""
tr_classification/tr_filter.py — Identify transcription regulators from
Coding Genes tab.

Strategy:
  1. Groq llama-3.3-70b classifies all 42k genes in batches of 50
  2. NCBI Gene API verifies flagged genes
  3. Confirmed hits written to 'Transcription Regulators' tab

Usage:
    python -m tr_classification.tr_filter              # full run (Groq + NCBI)
    python -m tr_classification.tr_filter --dry-run    # print matches, don't write to sheet
    python -m tr_classification.tr_filter --resume     # skip Groq, load cache -> go to NCBI
    python -m tr_classification.tr_filter --groq-only  # run Groq pass only, save cache, stop
"""

import os, sys, time, json, argparse
import requests as req

from lib import sheets_auth, sheets_helpers as sh, ncbi_client as ncbi

# ── Config ────────────────────────────────────────────────────────────────────

CODING_TAB   = os.getenv("CODING_SHEET_TAB", "Coding-Genes")
OUTPUT_TAB   = "Transcription Regulators"
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
GROQ_URL     = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODEL   = "llama-3.3-70b-versatile"
GROQ_BATCH   = 50

CACHE_FILE        = "state/groq_flagged.json"
PROGRESS_FILE     = "state/groq_progress.json"
NCBI_CACHE_FILE   = "state/ncbi_confirmed.json"
FAILED_WRITE_FILE = sh.FAILED_WRITE_FILE

# Groq free tier: ~30 req/min. 2.5s delay gives real margin under the limit.
GROQ_DELAY   = 2.5
# Cap for per-minute 429s (e.g. burst limit). Daily limit is handled
# separately below — no point retrying when the daily quota is exhausted.
GROQ_429_CAP = 600

OUTPUT_HEADER = [
    "Gene Name", "Ensembl Gene ID", "Chromosome", "Start", "End",
    "Strand", "Gene Biotype", "Source DB", "Version",
    "NCBI Gene ID", "NCBI Description", "Groq Reasoning"
]

TR_NCBI_KEYWORDS = [
    "transcription factor", "transcription regulator", "transcriptional",
    "dna-binding", "rna polymerase", "chromatin", "histone",
    "coactivator", "corepressor", "nuclear receptor", "zinc finger",
    "homeobox", "helix-loop-helix", "leucine zipper",
]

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
    content = content.strip()
    if content.startswith("```"):
        parts = content.split("```")
        content = parts[1] if len(parts) > 1 else content
        if content.startswith("json"):
            content = content[4:]
    content = content.strip()
    import re
    content = re.sub(r',\s*([}\]])', r'\1', content)
    return json.loads(content).get("regulators", [])


def groq_classify(gene_symbols: list, retries: int = 5) -> list | None:
    """
    Send a batch to Groq.
    Returns:
      - list of hits on success
      - [] on per-minute rate limit (retried with backoff)
      - None on daily token limit (caller should stop immediately)
    """
    prompt = "Classify these human genes:\n" + ", ".join(gene_symbols)
    for attempt in range(retries):
        try:
            resp = req.post(
                GROQ_URL,
                headers={"Authorization": f"Bearer {GROQ_API_KEY}",
                         "Content-Type": "application/json"},
                json={"model": GROQ_MODEL,
                      "messages": [{"role": "system", "content": GROQ_SYSTEM},
                                   {"role": "user", "content": prompt}],
                      "temperature": 0.1, "max_tokens": 2048},
                timeout=60
            )

            if resp.status_code == 429:
                raw_wait = int(resp.headers.get("Retry-After", 30))
                body = resp.json().get("error", {}).get("message", "")

                # Daily token limit — no point retrying, tell caller to stop
                if "tokens per day" in body:
                    print(f"\n  [DAILY LIMIT] Token quota exhausted.")
                    print(f"  Groq says: try again in ~{raw_wait // 60}m{raw_wait % 60}s")
                    print(f"  Progress saved — re-run tomorrow to resume from where you left off.")
                    return None

                # Per-minute / burst limit — wait and retry
                wait = min(raw_wait, GROQ_429_CAP)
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

def ncbi_verify(gene_symbol: str) -> tuple:
    """Returns (is_tr, ncbi_gene_id, description)."""
    ids = ncbi.esearch("gene", ncbi.gene_search_term(gene_symbol), retmax=1)
    if not ids:
        return False, "", ""
    gene_id = ids[0]
    result = ncbi.esummary("gene", [gene_id])
    doc = result.get(gene_id, {})
    desc = doc.get("description", "")
    combined = (desc + " " + doc.get("summary", "")).lower()
    is_tr = any(kw in combined for kw in TR_NCBI_KEYWORDS)
    return is_tr, gene_id, desc


# ── NCBI cache ────────────────────────────────────────────────────────────────

def _save_ncbi_cache(ncbi_done: dict, confirmed: list):
    payload = {
        "done": list(ncbi_done.values()),
        "confirmed": [{"symbol": sym, "ncbi_id": nid, "ncbi_desc": ndesc, "reason": reason}
                      for sym, nid, ndesc, reason in confirmed]
    }
    os.makedirs(os.path.dirname(NCBI_CACHE_FILE), exist_ok=True)
    with open(NCBI_CACHE_FILE, "w") as f:
        json.dump(payload, f, indent=2)


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--groq-only", action="store_true")
    parser.add_argument("--write-failed", action="store_true")
    args = parser.parse_args()

    os.makedirs("state", exist_ok=True)

    print("Authenticating...")
    token = sheets_auth.get_token()

    if args.write_failed:
        if not os.path.exists(FAILED_WRITE_FILE):
            print(f"ERROR: {FAILED_WRITE_FILE} not found — nothing to retry.")
            sys.exit(1)
        with open(FAILED_WRITE_FILE) as f:
            saved = json.load(f)
        tab, rows = saved["tab"], saved["rows"]
        print(f"--write-failed: retrying write of {len(rows) - 1:,} rows to '{tab}'...")
        sh.print_cell_usage(token)
        sh.ensure_tab(token, tab)
        sh.sheets_clear(token, tab)
        sh.sheets_append(token, tab, rows)
        print(f"  done — '{tab}' tab updated")
        os.remove(FAILED_WRITE_FILE)
        return

    print(f"Reading '{CODING_TAB}'...")
    rows = sh.sheets_get(token, CODING_TAB, "A:I")
    if not rows:
        print("No data found.")
        sys.exit(1)

    data = [r for r in rows[1:] if r and r[0].strip() and not r[0].strip().startswith("--")]
    gene_rows = {r[0].strip().upper(): r for r in data}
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
        start_batch, groq_flagged = 0, {}
        if os.path.exists(PROGRESS_FILE):
            prog = json.load(open(PROGRESS_FILE))
            start_batch = prog.get("next_batch", 0)
            groq_flagged = prog.get("flagged", {})
            if start_batch > 0:
                print(f"  Resuming Groq from batch {start_batch + 1} "
                      f"({len(groq_flagged):,} already flagged)...")

        total_batches = (len(all_symbols) + GROQ_BATCH - 1) // GROQ_BATCH
        print(f"\nGroq classification ({len(all_symbols):,} genes, batches of {GROQ_BATCH}, "
              f"starting at {start_batch + 1}/{total_batches})...")

        for i in range(start_batch * GROQ_BATCH, len(all_symbols), GROQ_BATCH):
            batch = all_symbols[i:i + GROQ_BATCH]
            batch_num = i // GROQ_BATCH + 1
            if batch_num % 50 == 0 or batch_num == start_batch + 1:
                print(f"  Batch {batch_num}/{total_batches} — flagged so far: {len(groq_flagged):,}")

            hits = groq_classify(batch)

            # None = daily limit hit — save and exit cleanly
            if hits is None:
                with open(PROGRESS_FILE, "w") as f:
                    json.dump({"next_batch": batch_num, "flagged": groq_flagged}, f)
                with open(CACHE_FILE, "w") as f:
                    json.dump(groq_flagged, f, indent=2)
                print(f"  Saved progress at batch {batch_num} — re-run tomorrow to continue.")
                sys.exit(0)

            for h in hits:
                sym = h.get("gene", "").upper()
                if sym in gene_rows:
                    groq_flagged[sym] = h.get("reason", "")

            with open(PROGRESS_FILE, "w") as f:
                json.dump({"next_batch": batch_num, "flagged": groq_flagged}, f)
            with open(CACHE_FILE, "w") as f:
                json.dump(groq_flagged, f, indent=2)
            time.sleep(GROQ_DELAY)

        print(f"\n  done — Groq flagged {len(groq_flagged):,} candidates")

        if args.groq_only:
            print("  --groq-only: stopping here. Run with --resume to do NCBI verification.")
            return

    # ── NCBI verification ─────────────────────────────────────────────────────
    ncbi_done, ncbi_confirmed_saved = {}, []
    if os.path.exists(NCBI_CACHE_FILE):
        saved = json.load(open(NCBI_CACHE_FILE))
        ncbi_done = {e["symbol"]: e for e in saved.get("done", [])}
        ncbi_confirmed_saved = [(e["symbol"], e["ncbi_id"], e["ncbi_desc"], e["reason"])
                                for e in saved.get("confirmed", [])]
        if ncbi_done:
            print(f"  Resuming NCBI from checkpoint — {len(ncbi_done):,} already checked, "
                  f"{len(ncbi_confirmed_saved):,} confirmed so far")

    candidates = list(groq_flagged.items())
    remaining = [(sym, reason) for sym, reason in candidates if sym not in ncbi_done]
    confirmed = list(ncbi_confirmed_saved)

    print(f"\nNCBI verification ({len(candidates):,} candidates, {len(remaining):,} remaining)...")

    for idx, (symbol, reason) in enumerate(remaining, 1):
        if idx % 100 == 0:
            print(f"  Verified {idx}/{len(remaining)} remaining — confirmed so far: {len(confirmed):,}")
        is_tr, ncbi_id, ncbi_desc = ncbi_verify(symbol)
        ncbi_done[symbol] = {"symbol": symbol, "is_tr": is_tr,
                             "ncbi_id": ncbi_id, "ncbi_desc": ncbi_desc}
        if is_tr:
            confirmed.append((symbol, ncbi_id, ncbi_desc, reason))
        if idx % 25 == 0:
            _save_ncbi_cache(ncbi_done, confirmed)

    _save_ncbi_cache(ncbi_done, confirmed)
    print(f"\n  done — NCBI confirmed {len(confirmed):,} transcription regulators")

    out_rows = []
    for symbol, ncbi_id, ncbi_desc, groq_reason in sorted(confirmed):
        row = gene_rows.get(symbol, [symbol])
        padded = row + [""] * (9 - len(row))
        out_rows.append(padded[:9] + [ncbi_id, ncbi_desc[:300], groq_reason[:300]])

    if args.dry_run:
        print("\n-- DRY RUN — first 20 confirmed hits --")
        print(f"{'Gene':<20} {'NCBI Desc':<50} {'Groq Reason'}")
        print("-" * 100)
        for r in out_rows[:20]:
            print(f"{r[0]:<20} {r[10][:50]:<50} {r[11][:40]}")
        print(f"\n  Total: {len(out_rows):,} would be written to '{OUTPUT_TAB}'")
        return

    print(f"\nWriting {len(out_rows):,} rows to '{OUTPUT_TAB}'...")
    print("  Refreshing auth token before write...")
    token = sheets_auth.get_token()
    sh.ensure_tab(token, OUTPUT_TAB)
    sh.sheets_clear(token, OUTPUT_TAB)
    sh.sheets_append(token, OUTPUT_TAB, [OUTPUT_HEADER] + out_rows)
    print(f"  done — '{OUTPUT_TAB}' tab updated")

    if os.path.exists(NCBI_CACHE_FILE):
        os.remove(NCBI_CACHE_FILE)
        print(f"  Cleaned up {NCBI_CACHE_FILE}")


if __name__ == "__main__":
    main()