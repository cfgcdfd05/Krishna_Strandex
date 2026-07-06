"""
lib/ncbi_client.py — shared NCBI eutils client.

geo_search.py and tr_filter.py each had their own NCBI fetch loop with
overlapping but inconsistent retry behavior (3 retries / exponential
backoff vs. 4 retries / fixed 5s wait). This unifies both into one
client so the retry behavior is the same everywhere and only needs to
be fixed once. Defaults match tr_filter.py's more conservative settings
(NCBI DNS hiccups need a real pause, not a quick backoff).
"""

import json
import os
import time
from urllib import parse, request
import gzip

NCBI_BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
NCBI_API_KEY = os.getenv("NCBI_API_KEY")
NCBI_EMAIL = os.getenv("NCBI_EMAIL")

DEFAULT_RETRIES = 4
DEFAULT_RETRY_WAIT = 5  # seconds, fixed (not exponential) — DNS failures need a real pause

# Rate limit: 3 req/s without an API key, 10 req/s with one.
RATE_DELAY = 0.11 if NCBI_API_KEY else 0.34


def _build_url(endpoint: str, params: dict) -> str:
    p = dict(params)
    if NCBI_API_KEY:
        p["api_key"] = NCBI_API_KEY
    if NCBI_EMAIL:
        p["email"] = NCBI_EMAIL
    query = "&".join(f"{k}={v}" for k, v in p.items())
    return f"{NCBI_BASE}/{endpoint}?{query}"


def _http_get(url: str, retries: int = DEFAULT_RETRIES, wait: int = DEFAULT_RETRY_WAIT) -> str:
    for attempt in range(retries):
        try:
            req_obj = request.Request(url, headers={"Accept-Encoding": "gzip"})
            with request.urlopen(req_obj, timeout=20) as resp:
                raw = resp.read()
                if resp.info().get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return raw.decode("utf-8")
        except Exception as e:
            if attempt < retries - 1:
                print(f"    [WARN] NCBI request failed (attempt {attempt+1}/{retries}): "
                      f"{type(e).__name__} — retrying in {wait}s...")
                time.sleep(wait)
            else:
                print(f"    [WARN] NCBI request failed after {retries} attempts: {e}")
                raise


def esearch(db: str, term: str, retmax: int = 50) -> list:
    """Search NCBI, returns list of UIDs."""
    url = _build_url("esearch.fcgi", {
        "db": db, "term": parse.quote(term), "retmax": retmax, "retmode": "json",
    })
    time.sleep(RATE_DELAY)
    try:
        return json.loads(_http_get(url)).get("esearchresult", {}).get("idlist", [])
    except Exception:
        return []


def esummary(db: str, uids: list) -> dict:
    """Fetch summaries for a list of UIDs. Returns {uid: doc_dict}."""
    if not uids:
        return {}
    url = _build_url("esummary.fcgi", {"db": db, "id": ",".join(uids), "retmode": "json"})
    time.sleep(RATE_DELAY)
    try:
        return json.loads(_http_get(url)).get("result", {})
    except Exception:
        return {}


def gene_search_term(symbol: str) -> str:
    """Standard 'gene symbol, human only' search term used across the pipeline."""
    return f'{symbol}[Gene Name] AND "Homo sapiens"[Organism]'