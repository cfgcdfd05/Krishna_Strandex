"""
Strandex — geo_index.py
========================
GEO-first pipeline. Fetches ALL GSE datasets from NCBI GEO,
extracts gene mentions from metadata + PubMed abstracts,
and builds a searchable gene↔GSE index in Google Sheets.

Stages (run independently, each is resumable):
  python geo_index.py --step fetch-ids
  python geo_index.py --step fetch-meta      --batch 1000
  python geo_index.py --step fetch-abstracts --batch 500
  python geo_index.py --step build-index

Output tabs:
  GEO Master       — one row per GSE (all ~250k studies)
  Gene-GSE Index   — gene → list of GSEs (primary + mentioned)
  GSE-Gene Index   — GSE  → list of genes found in it

Progress: index_progress.json (independent from geo_search progress.json)
"""

import argparse
import json
import gzip
import os
import re
import sys
import time
from collections import defaultdict
from urllib import request, parse

import requests as req_lib
from dotenv import load_dotenv
from google.oauth2.service_account import Credentials
from google.auth.transport.requests import Request as GoogleRequest

load_dotenv()

# ── Config ────────────────────────────────────────────────────────────────────

CREDS_FILE      = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "./credentials/service_account.json")
SPREADSHEET_ID  = os.environ.get("GOOGLE_SPREADSHEET_ID", "")
CODING_TAB      = os.environ.get("CODING_SHEET_TAB",      "Coding Genes")
MASTER_TAB      = os.environ.get("GEO_MASTER_TAB",        "GEO Master")
GENE_GSE_TAB    = os.environ.get("GENE_GSE_INDEX_TAB",    "Gene-GSE Index")
GSE_GENE_TAB    = os.environ.get("GSE_GENE_INDEX_TAB",    "GSE-Gene Index")

NCBI_BASE       = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
SHEETS_BASE     = "https://sheets.googleapis.com/v4/spreadsheets"
PROGRESS_FILE   = "index_progress.json"
IDS_CACHE_FILE  = "geo_all_ids.json"        # local cache — avoids re-fetching 250k IDs
BATCH_SIZE      = 500                        # rows per Sheets API call

MASTER_HEADER   = ["GSE Accession", "Title", "Experiment Type", "Organism",
                   "Summary", "Publication Date", "N Samples", "PubMed ID", "Primary Genes"]
GENE_GSE_HEADER = ["Gene Name", "GSE Accession", "Relation", "Title", "Organism", "Date"]
GSE_GENE_HEADER = ["GSE Accession", "Primary Genes", "Mentioned Genes", "Title", "PubMed ID", "Date"]

# ── Auth ──────────────────────────────────────────────────────────────────────

def get_token() -> str:
    creds = Credentials.from_service_account_file(
        CREDS_FILE,
        scopes=["https://www.googleapis.com/auth/spreadsheets",
                "https://www.googleapis.com/auth/drive"],
    )
    creds.refresh(GoogleRequest())
    return creds.token

def auth_headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

# ── Sheets (raw HTTP) ─────────────────────────────────────────────────────────

def sheets_get(token: str, range_: str) -> list[list]:
    url  = f"{SHEETS_BASE}/{SPREADSHEET_ID}/values/{req_lib.utils.quote(range_, safe='!:')}"
    resp = req_lib.get(url, headers=auth_headers(token), timeout=30)
    resp.raise_for_status()
    return resp.json().get("values", [])

def _safe_cell(val) -> str:
    """Ensure cell is a string and won't be interpreted as a formula."""
    s = str(val) if val is not None else ""
    # Prefix with apostrophe if starts with = + - @ to prevent formula injection
    if s.startswith(("=", "+", "-", "@")):
        s = "'" + s
    return s

def sheets_append(token: str, tab: str, rows: list[list]):
    """Append rows using USER_ENTERED mode (handles Unicode, unlike RAW)."""
    url  = (f"{SHEETS_BASE}/{SPREADSHEET_ID}/values/"
            f"{req_lib.utils.quote(tab + '!A1', safe='!:')}:append"
            f"?valueInputOption=USER_ENTERED&insertDataOption=INSERT_ROWS")
    safe_rows = [[_safe_cell(c) for c in row] for row in rows]
    resp = req_lib.post(url, headers=auth_headers(token),
                        json={"values": safe_rows}, timeout=60)
    if not resp.ok:
        print(f"  [ERROR] {resp.status_code}: {resp.text[:500]}")
        resp.raise_for_status()

def sheets_update(token: str, tab: str, rows: list[list]):
    url  = (f"{SHEETS_BASE}/{SPREADSHEET_ID}/values/"
            f"{req_lib.utils.quote(tab + '!A1', safe='!:')}"
            f"?valueInputOption=RAW")
    resp = req_lib.put(url, headers=auth_headers(token),
                       json={"values": rows}, timeout=60)
    resp.raise_for_status()

def sheets_clear(token: str, tab: str):
    url  = (f"{SHEETS_BASE}/{SPREADSHEET_ID}/values/"
            f"{req_lib.utils.quote(tab + '!A:Z', safe='!:')}/clear")
    resp = req_lib.post(url, headers=auth_headers(token), timeout=30)
    if resp.status_code != 404:
        resp.raise_for_status()

def ensure_tab(token: str, title: str, header: list[str]) -> bool:
    """Create tab if missing, write header if empty. Returns True if newly created."""
    url  = f"{SHEETS_BASE}/{SPREADSHEET_ID}?fields=sheets.properties.title"
    resp = req_lib.get(url, headers=auth_headers(token), timeout=30)
    resp.raise_for_status()
    titles = [s["properties"]["title"] for s in resp.json().get("sheets", [])]

    if title not in titles:
        body = {"requests": [{"addSheet": {"properties": {"title": title}}}]}
        resp = req_lib.post(f"{SHEETS_BASE}/{SPREADSHEET_ID}:batchUpdate",
                            headers=auth_headers(token), json=body, timeout=30)
        resp.raise_for_status()
        sheets_append(token, title, [header])
        print(f"  Tab '{title}' created.")
        return True

    existing = sheets_get(token, f"{title}!A1:A1")
    if not existing:
        sheets_append(token, title, [header])
    return False

def write_batched(token: str, tab: str, rows: list[list], label: str = ""):
    """Append rows in batches with progress display."""
    total, written = len(rows), 0
    # Refresh token every 20k rows
    _token = token
    for i in range(0, total, BATCH_SIZE):
        if written > 0 and written % 20000 == 0:
            _token = get_token()
        sheets_append(_token, tab, rows[i:i + BATCH_SIZE])
        written += len(rows[i:i + BATCH_SIZE])
        pct = written / total * 100
        sys.stdout.write(f"\r  {label} {pct:5.1f}%  ({written:,} / {total:,})")
        sys.stdout.flush()
        time.sleep(0.4)
    print()

# ── Progress ──────────────────────────────────────────────────────────────────

def load_progress() -> dict:
    if os.path.exists(PROGRESS_FILE):
        return json.load(open(PROGRESS_FILE))
    return {}

def save_progress(data: dict):
    existing = load_progress()
    existing.update(data)
    json.dump(existing, open(PROGRESS_FILE, "w"), indent=2)

# ── NCBI helpers ──────────────────────────────────────────────────────────────

def _http_get(url: str, retries: int = 4) -> str:
    for attempt in range(retries):
        try:
            req = request.Request(url, headers={"Accept-Encoding": "gzip"})
            with request.urlopen(req, timeout=20) as resp:
                raw = resp.read()
                if resp.info().get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return raw.decode("utf-8")
        except Exception as exc:
            if attempt < retries - 1:
                time.sleep(3 * (attempt + 1))
            else:
                print(f"  [WARN] HTTP failed: {exc}")
                return ""

def ncbi_url(endpoint: str, params: dict, api_key: str | None) -> str:
    p        = "&".join(f"{k}={v}" for k, v in params.items())
    key_part = f"&api_key={api_key}" if api_key else ""
    return f"{NCBI_BASE}/{endpoint}?{p}{key_part}"

def get_delay(api_key: str | None) -> float:
    return 0.11 if api_key else 0.34

# ── Step 1: fetch-ids ─────────────────────────────────────────────────────────

def step_fetch_ids(api_key: str | None):
    """
    Fetch all GSE IDs from NCBI GEO using esearch with WebEnv/query_key paging.
    Saves to geo_all_ids.json locally (avoids re-fetching 250k IDs next time).
    """
    print(f"\n[fetch-ids] Fetching all GSE IDs from NCBI GEO...")

    if os.path.exists(IDS_CACHE_FILE):
        ids = json.load(open(IDS_CACHE_FILE))
        print(f"  Cached: {len(ids):,} IDs already in {IDS_CACHE_FILE}")
        print(f"  Delete {IDS_CACHE_FILE} and re-run to refresh.")
        return

    delay     = get_delay(api_key)
    page_size = 10000
    all_ids   = []

    # Initial search to get total count + WebEnv
    url = ncbi_url("esearch.fcgi", {
        "db":       "gds",
        "term":     "GSE[ETYP]",   # only GSE records, not GPL/GSM
        "retmax":   str(page_size),
        "retmode":  "json",
        "usehistory": "y",
    }, api_key)

    time.sleep(delay)
    data     = json.loads(_http_get(url))
    result   = data.get("esearchresult", {})
    total    = int(result.get("count", 0))
    web_env  = result.get("webenv", "")
    qkey     = result.get("querykey", "")
    all_ids += result.get("idlist", [])

    print(f"  Total GSE records: {total:,}")
    print(f"  Fetching in pages of {page_size:,}...")

    for retstart in range(page_size, total, page_size):
        url = ncbi_url("esearch.fcgi", {
            "db":        "gds",
            "term":      "GSE[ETYP]",
            "retmax":    str(page_size),
            "retstart":  str(retstart),
            "retmode":   "json",
            "usehistory": "y",
            "WebEnv":    web_env,
            "query_key": qkey,
        }, api_key)
        time.sleep(delay)
        raw = _http_get(url)
        if not raw:
            continue
        page_ids = json.loads(raw).get("esearchresult", {}).get("idlist", [])
        all_ids += page_ids
        pct = len(all_ids) / total * 100
        sys.stdout.write(f"\r  {pct:5.1f}%  ({len(all_ids):,} / {total:,})")
        sys.stdout.flush()

    print(f"\n  ✅ {len(all_ids):,} GSE IDs fetched → saved to {IDS_CACHE_FILE}")
    json.dump(all_ids, open(IDS_CACHE_FILE, "w"))

# ── Step 2: fetch-meta ────────────────────────────────────────────────────────

def step_fetch_meta(api_key: str | None, batch: int):
    """
    Reads GSE IDs from cache, fetches esummary for each,
    appends to GEO Master tab. Resumable.
    """
    print(f"\n[fetch-meta] Fetching GSE metadata → '{MASTER_TAB}'")

    if not os.path.exists(IDS_CACHE_FILE):
        sys.exit(f"[ERROR] {IDS_CACHE_FILE} not found. Run --step fetch-ids first.")

    all_ids  = json.load(open(IDS_CACHE_FILE))
    progress = load_progress()
    done_idx = progress.get("fetch_meta_idx", 0)
    token    = get_token()

    ensure_tab(token, MASTER_TAB, MASTER_HEADER)

    # Find already-written GSEs to skip
    print("  Checking already-written GSEs...")
    existing_col = sheets_get(token, f"{MASTER_TAB}!A:A")
    existing     = {r[0].strip() for r in existing_col[1:] if r and r[0].strip()}
    print(f"  {len(existing):,} GSEs already in sheet")

    ids_to_fetch = [i for i in all_ids[done_idx:done_idx + batch]
                    if i not in existing]

    if not ids_to_fetch:
        new_idx = done_idx + batch
        save_progress({"fetch_meta_idx": new_idx})
        print(f"  All in this batch already written. Advanced to idx {new_idx}.")
        return

    delay     = get_delay(api_key)
    chunk     = 200   # esummary handles up to 500, 200 is safe
    all_rows  = []

    print(f"  Fetching summaries for {len(ids_to_fetch):,} GSEs...")
    for i in range(0, len(ids_to_fetch), chunk):
        uid_chunk = ids_to_fetch[i:i + chunk]
        url = ncbi_url("esummary.fcgi", {
            "db":      "gds",
            "id":      ",".join(uid_chunk),
            "retmode": "json",
        }, api_key)
        time.sleep(delay)
        raw = _http_get(url)
        if not raw:
            continue

        result = json.loads(raw).get("result", {})
        for uid in result.get("uids", []):
            item = result.get(uid, {})
            acc  = item.get("accession", "")
            if not acc.startswith("GSE"):
                continue
            # Extract primary genes from title (simple heuristic — genes in CAPS)
            title        = item.get("title", "")
            primary_genes = extract_gene_names_from_text(title, set())  # filled after gene list loads
            all_rows.append([
                acc,
                title,
                item.get("gdstype", ""),
                item.get("taxon", ""),
                item.get("summary", "")[:600],
                item.get("pdat", ""),
                str(item.get("n_samples", "")),
                str(item.get("pubmedids", [""])[0]) if item.get("pubmedids") else "",
                "",   # Primary Genes — filled in build-index step
            ])

        pct = min((i + chunk) / len(ids_to_fetch) * 100, 100)
        sys.stdout.write(f"\r  {pct:5.1f}%  ({min(i+chunk, len(ids_to_fetch)):,} / {len(ids_to_fetch):,})")
        sys.stdout.flush()

    print(f"\n  Writing {len(all_rows):,} rows to '{MASTER_TAB}'...")
    write_batched(token, MASTER_TAB, all_rows, "Writing:")

    new_idx = done_idx + batch
    save_progress({"fetch_meta_idx": new_idx})
    print(f"  ✅ Done. Progress saved → next run starts at idx {new_idx}")
    print(f"     Total GSEs remaining: {len(all_ids) - new_idx:,}")

# ── Step 3: fetch-abstracts ───────────────────────────────────────────────────

def step_fetch_abstracts(api_key: str | None, batch: int):
    """
    Reads PubMed IDs from GEO Master col H,
    fetches abstracts and stores them in a local JSON cache.
    Used by build-index for richer gene mention extraction.
    """
    ABSTRACT_CACHE = "pubmed_abstracts.json"
    print(f"\n[fetch-abstracts] Fetching PubMed abstracts...")

    token    = get_token()
    progress = load_progress()
    done_idx = progress.get("fetch_abstracts_idx", 0)

    # Load existing cache
    cache = json.load(open(ABSTRACT_CACHE)) if os.path.exists(ABSTRACT_CACHE) else {}

    # Read PubMed IDs from GEO Master
    print(f"  Reading PubMed IDs from '{MASTER_TAB}'...")
    rows   = sheets_get(token, f"{MASTER_TAB}!A:H")
    # col A=GSE, col H=PubMed ID (index 7)
    pmids  = [(r[0], r[7]) for r in rows[1:] if len(r) > 7 and r[7].strip()
              and r[7].strip() not in cache]
    pmids  = pmids[done_idx:done_idx + batch]

    if not pmids:
        print(f"  All abstracts in this batch already cached.")
        save_progress({"fetch_abstracts_idx": done_idx + batch})
        return

    delay = get_delay(api_key)
    chunk = 100

    print(f"  Fetching {len(pmids):,} abstracts...")
    for i in range(0, len(pmids), chunk):
        gse_pmid_chunk = pmids[i:i + chunk]
        pmid_list      = [p for _, p in gse_pmid_chunk]
        url = ncbi_url("efetch.fcgi", {
            "db":      "pubmed",
            "id":      ",".join(pmid_list),
            "rettype": "abstract",
            "retmode": "text",
        }, api_key)
        time.sleep(delay)
        raw = _http_get(url)
        if not raw:
            continue

        # Parse individual abstracts (separated by blank lines + PMID header)
        current_pmid    = None
        current_lines   = []
        for line in raw.splitlines():
            pmid_match = re.match(r"^(\d+)\.", line)
            if pmid_match and line.strip().endswith("."):
                if current_pmid and current_lines:
                    cache[current_pmid] = " ".join(current_lines)
                current_pmid  = pmid_match.group(1)
                current_lines = []
            elif current_pmid:
                current_lines.append(line.strip())
        if current_pmid and current_lines:
            cache[current_pmid] = " ".join(current_lines)

        pct = min((i + chunk) / len(pmids) * 100, 100)
        sys.stdout.write(f"\r  {pct:5.1f}%  ({min(i+chunk, len(pmids)):,} / {len(pmids):,})")
        sys.stdout.flush()

    json.dump(cache, open(ABSTRACT_CACHE, "w"))
    new_idx = done_idx + batch
    save_progress({"fetch_abstracts_idx": new_idx})
    print(f"\n  ✅ {len(cache):,} abstracts cached → {ABSTRACT_CACHE}")
    print(f"     Next run starts at idx {new_idx}")

# ── Step 4: build-index ───────────────────────────────────────────────────────

PMID_GENES_CACHE = "pmid_genes.json"   # {pmid: [gene1, gene2, ...]} — no raw text stored

def fetch_abstract_genes(pmids: list[str], known_genes: dict,
                          api_key: str | None, delay: float) -> dict[str, set]:
    """
    Fetch PubMed abstracts via esummary JSON, extract gene names, discard text.
    Returns {pmid: set_of_gene_names}.
    """
    if not pmids:
        return {}
    url = ncbi_url("esummary.fcgi", {
        "db":      "pubmed",
        "id":      ",".join(pmids),
        "retmode": "json",
    }, api_key)
    time.sleep(delay)
    raw = _http_get(url)
    if not raw:
        return {}

    result: dict[str, set] = {}
    try:
        data   = json.loads(raw)
        items  = data.get("result", {})
        for pmid in items.get("uids", []):
            item  = items.get(pmid, {})
            # Combine title + abstract-like fields available in esummary
            text  = " ".join([
                item.get("title", ""),
                item.get("sorttitle", ""),
                " ".join(a.get("name", "") for a in item.get("authors", [])),
            ])
            genes = extract_gene_names_from_text(text, known_genes)
            if genes:
                result[pmid] = genes
    except Exception as e:
        print(f"  [WARN] abstract parse error: {e}")
    return result


def step_build_index(api_key: str | None = None):
    """
    Single-pass pipeline:
    1. Reads GEO Master (286k rows) from Sheets
    2. Loads known genes from Coding Genes tab
    3. For each GSE: extracts genes from title + summary
    4. For GSEs with PubMed IDs: fetches abstract on-the-fly,
       extracts genes immediately, discards raw text
    5. Caches {pmid: [genes]} to pmid_genes.json (resumable)
    6. Writes Gene-GSE Index + GSE-Gene Index tabs
    """
    print(f"\n[build-index] Building gene↔GSE index (single pass)...")
    token   = get_token()
    delay   = get_delay(api_key)

    # ── Load known gene names ─────────────────────────────────────────────
    print(f"  Loading gene names from '{CODING_TAB}'...")
    gene_rows   = sheets_get(token, f"{CODING_TAB}!A:A")
    known_genes = {
        r[0].strip().upper(): r[0].strip()
        for r in gene_rows[1:]
        if r and r[0].strip() and not r[0].strip().startswith("──")
    }
    print(f"  {len(known_genes):,} known gene names loaded")

    # ── Load PMID gene cache (resume support) ────────────────────────────
    pmid_genes: dict[str, list] = {}
    if os.path.exists(PMID_GENES_CACHE):
        pmid_genes = json.load(open(PMID_GENES_CACHE))
        print(f"  {len(pmid_genes):,} PMIDs already in gene cache")

    # ── Read GEO Master ───────────────────────────────────────────────────
    print(f"  Reading '{MASTER_TAB}'...")
    master_rows = sheets_get(token, f"{MASTER_TAB}!A:I")
    total       = len(master_rows) - 1
    print(f"  {total:,} GSE records to process")

    # ── Collect all unique PMIDs not yet cached ───────────────────────────
    all_pmids = list({
        row[7].strip()
        for row in master_rows[1:]
        if len(row) > 7 and row[7].strip()
        and row[7].strip() not in pmid_genes
    })
    print(f"  {len(all_pmids):,} new PMIDs to fetch abstracts for...")

    def save_cache():
        with open(PMID_GENES_CACHE, "w") as f:
            json.dump(pmid_genes, f)
            f.flush()
            os.fsync(f.fileno())

    # Fetch abstracts in batches, extract genes, cache immediately
    ab_chunk = 100
    fetched  = 0
    for i in range(0, len(all_pmids), ab_chunk):
        batch   = all_pmids[i:i + ab_chunk]
        results = fetch_abstract_genes(batch, known_genes, api_key, delay)
        for pmid, genes in results.items():
            pmid_genes[pmid] = sorted(genes)
        fetched += len(batch)
        pct = fetched / len(all_pmids) * 100 if all_pmids else 100
        sys.stdout.write(f"\r  Fetching abstracts: {pct:5.1f}%  ({fetched:,} / {len(all_pmids):,})")
        sys.stdout.flush()
        # Save cache every 500 PMIDs with fsync
        if fetched % 500 == 0 and fetched > 0:
            save_cache()

    if all_pmids:
        save_cache()
        print(f"\n  Gene cache saved → {PMID_GENES_CACHE} ({len(pmid_genes):,} PMIDs)")

    # ── Build index in memory ─────────────────────────────────────────────
    print(f"  Building index...")
    gene_gse_map: dict[str, list] = defaultdict(list)
    gse_gene_map: dict[str, dict] = {}

    for idx, row in enumerate(master_rows[1:], 1):
        if len(row) < 3:
            continue
        gse      = row[0] if len(row) > 0 else ""
        title    = row[1] if len(row) > 1 else ""
        organism = row[3] if len(row) > 3 else ""
        summary  = row[4] if len(row) > 4 else ""
        date     = row[5] if len(row) > 5 else ""
        pmid     = row[7] if len(row) > 7 else ""

        # Primary: in title
        primary   = extract_gene_names_from_text(title, known_genes)
        # Mentioned: in summary + abstract genes (exclude primary)
        ab_genes  = set(pmid_genes.get(pmid, []))
        summary_genes = extract_gene_names_from_text(summary, known_genes)
        mentioned = (summary_genes | ab_genes) - primary

        for gene in primary:
            gene_gse_map[gene].append([gene, gse, "primary", title, organism, date])
        for gene in mentioned:
            gene_gse_map[gene].append([gene, gse, "mentioned", title, organism, date])

        if primary or mentioned:
            gse_gene_map[gse] = {
                "primary":   ", ".join(sorted(primary)),
                "mentioned": ", ".join(sorted(mentioned)),
                "title":     title,
                "pmid":      pmid,
                "date":      date,
            }

        if idx % 10000 == 0:
            pct = idx / total * 100
            sys.stdout.write(f"\r  Indexing: {pct:5.1f}%  ({idx:,} / {total:,})")
            sys.stdout.flush()

    print(f"\r  Indexing: 100.0%  ({total:,} / {total:,})")
    print(f"  {len(gene_gse_map):,} unique genes across {len(gse_gene_map):,} GSE records")

    # ── Refresh token before writing (fetch took hours) ─────────────────
    print(f"  Refreshing auth token...")
    token = get_token()

    # ── Write Gene-GSE Index ──────────────────────────────────────────────
    print(f"\n  Writing '{GENE_GSE_TAB}'...")
    ensure_tab(token, GENE_GSE_TAB, GENE_GSE_HEADER)
    sheets_clear(token, GENE_GSE_TAB)
    sheets_append(token, GENE_GSE_TAB, [GENE_GSE_HEADER])

    gene_gse_rows = []
    for gene in sorted(gene_gse_map.keys()):
        entries = sorted(gene_gse_map[gene],
                         key=lambda r: (0 if r[2] == "primary" else 1, r[5]))
        gene_gse_rows.extend(entries)
        gene_gse_rows.append([""] * 6)

    write_batched(token, GENE_GSE_TAB, gene_gse_rows, "Gene-GSE:")
    print(f"  ✅ {len(gene_gse_rows):,} rows → '{GENE_GSE_TAB}'")

    # ── Write GSE-Gene Index ──────────────────────────────────────────────
    print(f"\n  Writing '{GSE_GENE_TAB}'...")
    ensure_tab(token, GSE_GENE_TAB, GSE_GENE_HEADER)
    sheets_clear(token, GSE_GENE_TAB)
    sheets_append(token, GSE_GENE_TAB, [GSE_GENE_HEADER])

    gse_gene_rows = [
        [gse, v["primary"], v["mentioned"], v["title"], v["pmid"], v["date"]]
        for gse, v in sorted(gse_gene_map.items())
    ]
    write_batched(token, GSE_GENE_TAB, gse_gene_rows, "GSE-Gene:")
    print(f"  ✅ {len(gse_gene_rows):,} rows → '{GSE_GENE_TAB}'")

    save_progress({"build_index_last_run": time.strftime("%Y-%m-%d %H:%M:%S"),
                   "genes_indexed": len(gene_gse_map),
                   "gses_indexed":  len(gse_gene_map)})
    print(f"\n  ✅ Index complete!")

# ── Gene name extraction ──────────────────────────────────────────────────────

def extract_gene_names_from_text(text: str, known_genes: dict | set) -> set[str]:
    """
    Extract known gene names from free text.
    Matches whole words only, case-insensitive lookup against known gene set.
    Returns original-case gene names.
    """
    if not text or not known_genes:
        return set()
    # Tokenise on non-alphanumeric boundaries
    tokens  = re.findall(r"\b[A-Za-z][A-Za-z0-9\-]+\b", text)
    found   = set()
    for token in tokens:
        upper = token.upper()
        if upper in known_genes:
            found.add(known_genes[upper] if isinstance(known_genes, dict) else token)
    return found


# ── Step 5: sort-master ───────────────────────────────────────────────────────

def sheets_update_range(token: str, tab: str, start_row: int, rows: list[list]):
    """Update specific rows in place using row offset — no cell count increase."""
    range_ = f"{tab}!A{start_row}"
    url    = (f"{SHEETS_BASE}/{SPREADSHEET_ID}/values/"
              f"{req_lib.utils.quote(range_, safe='!:')}?valueInputOption=USER_ENTERED")
    safe_rows = [[_safe_cell(c) for c in row] for row in rows]
    resp = req_lib.put(url, headers=auth_headers(token),
                       json={"values": safe_rows}, timeout=60)
    if not resp.ok:
        print(f"  [ERROR] {resp.status_code}: {resp.text[:300]}")
        resp.raise_for_status()


def step_sort_master():
    """
    Reads GEO Master, sorts by Organism → Date,
    writes back using PUT (update in place — no cell count increase).
    """
    print(f"\n[sort-master] Sorting '{MASTER_TAB}' by Organism → Date...")
    token = get_token()

    print(f"  Reading '{MASTER_TAB}'...")
    rows = sheets_get(token, f"{MASTER_TAB}!A:I")
    if not rows:
        sys.exit("[ERROR] GEO Master is empty.")

    header = rows[0]
    data   = rows[1:]
    print(f"  {len(data):,} rows read")

    def sort_key(row):
        organism = row[3].strip().lower() if len(row) > 3 else ""
        date     = row[5].strip()         if len(row) > 5 else ""
        return (organism, date)

    data_sorted = sorted(data, key=sort_key)
    all_rows    = [header] + data_sorted
    total       = len(all_rows)
    print(f"  Sorted. Writing back in place (no cell count increase)...")

    # Write using PUT with explicit range — overwrites existing cells, no new allocation
    chunk   = 5000
    written = 0
    for i in range(0, total, chunk):
        if written > 0 and written % 50000 == 0:
            token = get_token()
        start_row = i + 1   # Sheets rows are 1-indexed
        sheets_update_range(token, MASTER_TAB, start_row, all_rows[i:i + chunk])
        written += len(all_rows[i:i + chunk])
        pct = written / total * 100
        sys.stdout.write(f"\r  Writing: {pct:5.1f}%  ({written:,} / {total:,})")
        sys.stdout.flush()
        time.sleep(0.3)

    print(f"\n  ✅ {len(data_sorted):,} rows sorted by Organism → Date")

    from collections import Counter
    organisms = Counter(r[3].strip() for r in data_sorted if len(r) > 3 and r[3].strip())
    print(f"\n  Top organisms:")
    for org, count in organisms.most_common(10):
        print(f"    {org:<40} {count:>6,}")

# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Strandex — GEO Index Pipeline")
    parser.add_argument("--step", required=True,
                        choices=["fetch-ids", "fetch-meta", "fetch-abstracts", "build-index", "sort-master"],
                        help="Pipeline stage to run")
    parser.add_argument("--batch",   type=int, default=1000,
                        help="Records per run for fetch-meta / fetch-abstracts (default: 1000)")
    parser.add_argument("--loop",    action="store_true",
                        help="Keep running batches until all records are processed")
    parser.add_argument("--api-key", type=str, default=os.environ.get("NCBI_API_KEY"))
    args = parser.parse_args()

    if not SPREADSHEET_ID:
        sys.exit("[ERROR] GOOGLE_SPREADSHEET_ID not set in .env")

    api_key = args.api_key

    print(f"\n{'='*54}")
    print(f"  Strandex — GEO Index  |  step: {args.step}")
    print(f"  NCBI rate: {'10 req/s (API key)' if api_key else '3 req/s (no key)'}")
    print(f"{'='*54}")

    if   args.step == "fetch-ids":
        step_fetch_ids(api_key)
    elif args.step == "fetch-meta":
        if args.loop:
            all_ids = json.load(open(IDS_CACHE_FILE)) if os.path.exists(IDS_CACHE_FILE) else []
            total   = len(all_ids)
            while True:
                prog     = load_progress()
                done_idx = prog.get("fetch_meta_idx", 0)
                if done_idx >= total:
                    print(f"\n✅ All {total:,} GSEs processed!")
                    break
                print(f"\n── Batch starting at {done_idx:,} / {total:,} ──")
                step_fetch_meta(api_key, args.batch)
                time.sleep(2)
        else:
            step_fetch_meta(api_key, args.batch)
    elif args.step == "fetch-abstracts":
        if args.loop:
            while True:
                prog     = load_progress()
                done_idx = prog.get("fetch_abstracts_idx", 0)
                rows     = []  # just check progress
                print(f"\n── Abstract batch starting at {done_idx:,} ──")
                step_fetch_abstracts(api_key, args.batch)
                prog2    = load_progress()
                if prog2.get("fetch_abstracts_idx", 0) == done_idx:
                    print("\n✅ All abstracts processed!")
                    break
                time.sleep(2)
        else:
            step_fetch_abstracts(api_key, args.batch)
    elif args.step == "build-index":
        step_build_index(api_key)
    elif args.step == "sort-master":
        step_sort_master()

if __name__ == "__main__":
    main()