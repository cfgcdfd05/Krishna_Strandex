"""
Strandex — geo_search.py
=========================
Reads gene names from Coding Genes (or Non-Coding Genes) tab,
searches NCBI GEO, writes results to:
  - "GEO Results"     tab (appends, skips already-searched genes)
  - "GEO Comparison"  tab (auto, when 2+ genes)

Usage:
  python geo_search.py --batch 50
  python geo_search.py --batch 50 --source noncoding
  python geo_search.py --genes TP53 BRCA1
  python geo_search.py --reset
"""

import argparse
import json
import os
import sys
import time
import gzip
from collections import defaultdict
from urllib import request, parse

import requests as req_lib
from dotenv import load_dotenv
from google.oauth2.service_account import Credentials
from google.auth.transport.requests import Request as GoogleRequest

load_dotenv()

# ── Config ───────────────────────────────────────────────────────────────────

CREDS_FILE     = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "./credentials/service_account.json")
SPREADSHEET_ID = os.environ.get("GOOGLE_SPREADSHEET_ID", "")
CODING_TAB     = os.environ.get("CODING_SHEET_TAB",    "Coding Genes")
NONCODING_TAB  = os.environ.get("NONCODING_SHEET_TAB", "Non-Coding Genes")
GEO_TAB        = os.environ.get("GEO_RESULTS_TAB",     "GEO Results")
COMP_TAB       = os.environ.get("GEO_COMPARISON_TAB",  "GEO Comparison")
PROGRESS_FILE  = "progress.json"

NCBI_BASE      = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
SHEETS_BASE    = "https://sheets.googleapis.com/v4/spreadsheets"

GEO_HEADER     = ["Gene", "GSE Accession", "Title", "Experiment Type",
                  "Organism", "Summary", "Publication Date", "N Samples"]
COMP_HEADER    = ["GSE Accession", "Title", "Shared by Genes", "Experiment Type", "Date"]

# ── Auth ─────────────────────────────────────────────────────────────────────

def get_token() -> str:
    """Fresh OAuth2 token from service account."""
    creds = Credentials.from_service_account_file(
        CREDS_FILE,
        scopes=["https://www.googleapis.com/auth/spreadsheets",
                "https://www.googleapis.com/auth/drive"],
    )
    creds.refresh(GoogleRequest())
    return creds.token

def auth_headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

# ── Sheets API (raw HTTP) ─────────────────────────────────────────────────────

SHEETS_TIMEOUT = 90   # seconds — raised from 30 to handle slow connections

def _sheets_request(method: str, url: str, token: str,
                    json_body=None, retries: int = 4) -> req_lib.Response:
    """Wrapper for all Sheets API calls with retry + exponential backoff."""
    for attempt in range(retries):
        try:
            kwargs = dict(headers=auth_headers(token), timeout=SHEETS_TIMEOUT)
            if json_body is not None:
                kwargs["json"] = json_body
            resp = getattr(req_lib, method)(url, **kwargs)
            resp.raise_for_status()
            return resp
        except (req_lib.exceptions.Timeout,
                req_lib.exceptions.ConnectionError) as e:
            wait = 5 * (attempt + 1)
            print(f"  [WARN] Sheets request timed out (attempt {attempt+1}/{retries}), "
                  f"retrying in {wait}s...")
            if attempt < retries - 1:
                time.sleep(wait)
            else:
                raise RuntimeError(f"Sheets API failed after {retries} attempts: {e}") from e

def sheets_get(token: str, range_: str) -> list[list]:
    """Read a range from the spreadsheet."""
    url  = f"{SHEETS_BASE}/{SPREADSHEET_ID}/values/{req_lib.utils.quote(range_, safe='!:')}"
    resp = _sheets_request("get", url, token)
    return resp.json().get("values", [])

def sheets_clear(token: str, tab: str):
    url  = f"{SHEETS_BASE}/{SPREADSHEET_ID}/values/{req_lib.utils.quote(tab + '!A:Z', safe='!:')}/clear"
    try:
        _sheets_request("post", url, token)
    except Exception as e:
        if "404" not in str(e):   # 404 = tab is empty/new, nothing to clear
            raise

def sheets_append(token: str, tab: str, rows: list[list]):
    """Append rows to a tab."""
    url  = (f"{SHEETS_BASE}/{SPREADSHEET_ID}/values/"
            f"{req_lib.utils.quote(tab + '!A1', safe='!:')}:append"
            f"?valueInputOption=RAW&insertDataOption=INSERT_ROWS")
    _sheets_request("post", url, token, json_body={"values": rows})

def sheets_update(token: str, tab: str, rows: list[list]):
    """Overwrite tab from A1."""
    url  = (f"{SHEETS_BASE}/{SPREADSHEET_ID}/values/"
            f"{req_lib.utils.quote(tab + '!A1', safe='!:')}"
            f"?valueInputOption=RAW")
    _sheets_request("put", url, token, json_body={"values": rows})

def ensure_tab(token: str, title: str, header: list[str]):
    """Create tab if missing, write header if tab is empty."""
    url  = f"{SHEETS_BASE}/{SPREADSHEET_ID}?fields=sheets.properties.title"
    resp = _sheets_request("get", url, token)
    titles = [s["properties"]["title"] for s in resp.json().get("sheets", [])]

    if title not in titles:
        body = {"requests": [{"addSheet": {"properties": {"title": title}}}]}
        _sheets_request("post", f"{SHEETS_BASE}/{SPREADSHEET_ID}:batchUpdate",
                        token, json_body=body)
        sheets_append(token, title, [header])
        print(f"  Tab '{title}' created.")
    else:
        existing = sheets_get(token, f"{title}!A1:A1")
        if not existing:
            sheets_append(token, title, [header])
            print(f"  Tab '{title}' exists — header written.")
        else:
            print(f"  Tab '{title}' exists — appending.")

def get_already_searched(token: str) -> set[str]:
    """Return gene names already present in GEO Results col A."""
    try:
        rows = sheets_get(token, f"{GEO_TAB}!A:A")
        return {r[0].strip() for r in rows[1:] if r and r[0].strip()}
    except Exception:
        return set()

# ── Gene name reading ─────────────────────────────────────────────────────────

def read_gene_names(token: str, tab: str, start_idx: int, batch: int) -> list[str]:
    """Read col A from tab, skip headers/separator rows, apply offset+batch."""
    rows = sheets_get(token, f"{tab}!A:A")
    data = [
        r[0].strip() for r in rows[1:]
        if r and r[0].strip() and not r[0].strip().startswith("──")
    ]
    return data[start_idx: start_idx + batch]

# ── NCBI GEO ──────────────────────────────────────────────────────────────────

def _http_get(url: str, retries: int = 3) -> str:
    for attempt in range(retries):
        try:
            req = request.Request(url, headers={"Accept-Encoding": "gzip"})
            with request.urlopen(req, timeout=15) as resp:
                raw = resp.read()
                if resp.info().get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return raw.decode("utf-8")
        except Exception as exc:
            if attempt < retries - 1:
                time.sleep(2 * (attempt + 1))
            else:
                raise exc

def ncbi_url(endpoint: str, params: dict, api_key: str | None) -> str:
    p = "&".join(f"{k}={v}" for k, v in params.items())
    key_part = f"&api_key={api_key}" if api_key else ""
    return f"{NCBI_BASE}/{endpoint}?{p}{key_part}"

def search_geo(gene: str, api_key: str | None, delay: float) -> list[str]:
    """Search NCBI GEO for a gene, restricted to Homo sapiens only."""
    query = parse.quote(f"{gene}[Gene Name] AND \"Homo sapiens\"[Organism]")
    url   = ncbi_url("esearch.fcgi", {"db": "gds", "term": query,
                                       "retmax": "50", "retmode": "json"}, api_key)
    time.sleep(delay)
    try:
        return json.loads(_http_get(url)).get("esearchresult", {}).get("idlist", [])
    except Exception as e:
        print(f"  [WARN] esearch failed for {gene}: {e}")
        return []

def fetch_summaries(uids: list[str], api_key: str | None, delay: float) -> list[dict]:
    """Fetch GEO summaries for a list of UIDs, keeping only pure Homo sapiens entries."""
    if not uids:
        return []
    url = ncbi_url("esummary.fcgi", {"db": "gds", "id": ",".join(uids),
                                      "retmode": "json"}, api_key)
    time.sleep(delay)
    try:
        result = json.loads(_http_get(url)).get("result", {})
        return [
            {
                "accession":       item.get("accession", ""),
                "title":           item.get("title", ""),
                "experiment_type": item.get("gdstype", ""),
                "organism":        item.get("taxon", ""),
                "summary":         item.get("summary", "")[:500],
                "pub_date":        item.get("pdat", ""),
                "n_samples":       item.get("n_samples", ""),
            }
            for uid in result.get("uids", [])
            for item in [result.get(uid, {})]
            if item.get("accession", "").startswith("GSE")
            # Exact match only — rejects multi-organism entries like
            # "Homo sapiens; Mus musculus" which the old `in` check allowed through
            and item.get("taxon", "").strip().lower() == "homo sapiens"
        ]
    except Exception as e:
        print(f"  [WARN] esummary failed: {e}")
        return []

# ── GEO Comparison ────────────────────────────────────────────────────────────

EXP_TYPE_GROUPS = {
    "methylation":   ["Methylation profiling by array",
                      "Methylation profiling by genome tiling array",
                      "Methylation profiling by high throughput sequencing"],
    "noncoding_rna": ["Non-coding RNA profiling by array",
                      "Non-coding RNA profiling by high throughput sequencing"],
    "expression":    ["Expression profiling by array",
                      "Expression profiling by high throughput sequencing",
                      "Expression profiling by genome tiling array",
                      "Expression profiling by SAGE",
                      "Expression profiling by RT-PCR"],
    "genome":        ["Genome binding/occupancy profiling by high throughput sequencing",
                      "Genome binding/occupancy profiling by genome tiling array",
                      "Genome variation profiling by array",
                      "Genome variation profiling by high throughput sequencing",
                      "Genome variation profiling by SNP array"],
    "other":         [],
}

def classify_exp_type(exp_type: str) -> str:
    for group, types in EXP_TYPE_GROUPS.items():
        if exp_type in types:
            return group
    return "other"

def build_comparison(gene_studies: dict[str, list[dict]]) -> list[list]:
    acc_genes: dict[str, set]  = defaultdict(set)
    acc_meta:  dict[str, dict] = {}

    for gene, studies in gene_studies.items():
        for s in studies:
            acc_genes[s["accession"]].add(gene)
            acc_meta.setdefault(s["accession"], s)

    shared = {a: g for a, g in acc_genes.items() if len(g) > 1}
    unique = {a: g for a, g in acc_genes.items() if len(g) == 1}

    group_labels = {
        "methylation":   "METHYLATION PROFILING",
        "noncoding_rna": "NON-CODING RNA PROFILING",
        "expression":    "EXPRESSION PROFILING",
        "genome":        "GENOME PROFILING",
        "other":         "OTHER / MIXED",
    }

    def section(title, entries):
        """Build a labelled section grouped by experiment type."""
        if not entries:
            return []
        by_group = defaultdict(list)
        for row in entries:
            cat = classify_exp_type(row[3])
            by_group[cat].append(row)

        out = [["", "", "", "", ""],
               [f"=== {title} ===", "", "", "", ""],
               COMP_HEADER]
        for group in EXP_TYPE_GROUPS:
            rows_in_group = by_group.get(group, [])
            if not rows_in_group:
                continue
            out.append([f"── {group_labels[group]} ──", "", "", "", ""])
            out.extend(sorted(rows_in_group, key=lambda r: r[4], reverse=True))
        return out

    shared_rows = [
        [a, acc_meta[a]["title"], ", ".join(sorted(g)),
         acc_meta[a]["experiment_type"], acc_meta[a]["pub_date"]]
        for a, g in sorted(shared.items(), key=lambda x: -len(x[1]))
    ]
    unique_rows = [
        [a, acc_meta[a]["title"], next(iter(g)),
         acc_meta[a]["experiment_type"], acc_meta[a]["pub_date"]]
        for a, g in sorted(unique.items())
    ]

    return (
        section("SHARED STUDIES (appear in 2+ genes)", shared_rows) +
        section("GENE-SPECIFIC STUDIES", unique_rows)
    )

# ── Progress ──────────────────────────────────────────────────────────────────

def load_progress(source: str) -> dict:
    if os.path.exists(PROGRESS_FILE):
        data = json.load(open(PROGRESS_FILE))
        return data.get(source, _empty_progress())
    return _empty_progress()

def save_progress(source: str, next_idx: int, total_genes: int, total_studies: int):
    data = json.load(open(PROGRESS_FILE)) if os.path.exists(PROGRESS_FILE) else {}
    data[source] = {
        "next_idx":      next_idx,
        "total_genes":   total_genes,
        "total_studies": total_studies,
        "last_run":      time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    json.dump(data, open(PROGRESS_FILE, "w"), indent=2)

def reset_progress(source: str | None):
    if not os.path.exists(PROGRESS_FILE):
        print("  No progress file found.")
        return
    if source:
        data = json.load(open(PROGRESS_FILE))
        data.pop(source, None)
        json.dump(data, open(PROGRESS_FILE, "w"), indent=2)
        print(f"  Progress reset for '{source}'.")
    else:
        os.remove(PROGRESS_FILE)
        print("  All progress reset.")

def _empty_progress() -> dict:
    return {"next_idx": 0, "total_genes": 0, "total_studies": 0}

# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Strandex — GEO Search")
    parser.add_argument("--batch",   type=int,   help="Number of genes to process")
    parser.add_argument("--source",  choices=["coding", "noncoding"], default="coding",
                        help="Source tab: coding (default) or noncoding")
    parser.add_argument("--genes",   nargs="+",  help="Specific gene names (bypasses sheet)")
    parser.add_argument("--reset",   action="store_true", help="Reset progress for chosen source")
    parser.add_argument("--api-key", type=str,   default=os.environ.get("NCBI_API_KEY"))
    args = parser.parse_args()

    source_tab = CODING_TAB if args.source == "coding" else NONCODING_TAB
    api_key    = args.api_key
    delay      = 0.11 if api_key else 0.34

    if args.reset:
        reset_progress(args.source)
        if not args.batch and not args.genes:
            return

    if not SPREADSHEET_ID:
        sys.exit("[ERROR] GOOGLE_SPREADSHEET_ID not set in .env")

    print(f"\n{'='*52}")
    print(f"  Strandex — GEO Search")
    print(f"  Source : {source_tab}")
    print(f"  Rate   : {'10 req/s (API key)' if api_key else '3 req/s (no key)'}")
    print(f"{'='*52}\n")

    print("Authenticating...")
    token = get_token()

    # ── Gene list ─────────────────────────────────────────────────────────
    if args.genes:
        genes     = args.genes
        prog      = {}
        start_idx = 0
        print(f"Using {len(genes)} gene(s) from --genes: {genes}")
    else:
        if not args.batch:
            sys.exit("[ERROR] Provide --batch N or --genes GENE1 GENE2 ...")
        prog      = load_progress(args.source)
        start_idx = prog["next_idx"]
        print(f"Reading {args.batch} genes from '{source_tab}' (offset {start_idx})...")
        print(f"  [Progress] {prog['total_genes']} genes / {prog['total_studies']} studies so far")
        genes = read_gene_names(token, source_tab, start_idx, args.batch)
        print(f"  → {len(genes)} genes loaded")

    if not genes:
        sys.exit("[ERROR] No genes found — all batches may be complete. Use --reset to restart.")

    # Skip already-searched genes (dedup across runs)
    already = get_already_searched(token)
    genes   = [g for g in genes if g not in already]
    if not genes:
        print("  All genes in this batch already searched. Advancing progress.")
        if not args.genes and args.batch:
            save_progress(args.source, start_idx + args.batch,
                          prog["total_genes"], prog["total_studies"])
        return
    print(f"  → {len(already)} already searched (skipping), {len(genes)} to process")

    # ── Ensure output tabs exist ──────────────────────────────────────────
    ensure_tab(token, GEO_TAB,  GEO_HEADER)
    ensure_tab(token, COMP_TAB, COMP_HEADER)

    # ── Search NCBI GEO ───────────────────────────────────────────────────
    gene_studies: dict[str, list[dict]] = {}
    all_rows: list[list] = []
    total = len(genes)

    for i, gene in enumerate(genes, 1):
        print(f"[{i}/{total}] {gene} ...", end=" ", flush=True)
        uids    = search_geo(gene, api_key, delay)
        studies = fetch_summaries(uids, api_key, delay) if uids else []
        gene_studies[gene] = studies
        print(f"{len(studies)} studies")

        for s in studies:
            all_rows.append([gene, s["accession"], s["title"], s["experiment_type"],
                             s["organism"], s["summary"], s["pub_date"], s["n_samples"]])

        # Refresh token every 50 genes (long runs)
        if i % 50 == 0:
            token = get_token()

    # ── Write GEO Results (append) ────────────────────────────────────────
    print(f"\nAppending {len(all_rows)} rows to '{GEO_TAB}'...")
    chunk = 500
    for i in range(0, len(all_rows), chunk):
        sheets_append(token, GEO_TAB, all_rows[i:i + chunk])
        time.sleep(0.5)

    # ── Write GEO Comparison (overwrite) ─────────────────────────────────
    if len(gene_studies) >= 2:
        print(f"Building '{COMP_TAB}'...")
        comp_rows    = build_comparison(gene_studies)
        sheets_clear(token, COMP_TAB)
        sheets_update(token, COMP_TAB, comp_rows)
        shared_count = sum(1 for r in comp_rows if len(r) > 2
                           and "," in str(r[2]) and str(r[0]).startswith("GSE"))
        print(f"  → {shared_count} shared studies across {total} genes")

    # ── Save progress ─────────────────────────────────────────────────────
    if not args.genes:
        new_idx = start_idx + args.batch
        save_progress(args.source, new_idx,
                      prog.get("total_genes", 0)   + total,
                      prog.get("total_studies", 0) + len(all_rows))
        print(f"  [Progress saved] Next run resumes at offset {new_idx}")

    # ── Summary ───────────────────────────────────────────────────────────
    print(f"\n{'='*52}")
    print(f"  Source   : {source_tab}")
    print(f"  Searched : {total} genes")
    print(f"  Studies  : {len(all_rows)} rows → '{GEO_TAB}'")
    if len(gene_studies) >= 2:
        print(f"  Compared : '{COMP_TAB}'")
    print(f"{'='*52}\n")

if __name__ == "__main__":
    main()