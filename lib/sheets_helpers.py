"""
lib/sheets_helpers.py — shared raw-HTTP Sheets API helpers.

Raw HTTP (not googleapiclient) is used deliberately throughout this
pipeline — split_sheets.py's comments note googleapiclient has a memory
leak on long batch runs. This module is the single place that pattern
lives, instead of being copy-pasted (with small, drifting differences)
across geo_search.py, tr_filter.py, and protein_predict.py.

sheets_append() here uses tr_filter.py's behavior: on failure it prints
Google's actual error body and dumps the payload to disk so a failed
write doesn't lose a long run's results. The other scripts previously
had weaker versions of this (silent data loss on failure) — this is now
the one version everyone gets.
"""

import json
import requests as req
from lib import sheets_auth

SPREADSHEET_ID = __import__("os").getenv("GOOGLE_SPREADSHEET_ID", "")
SHEETS_BASE = "https://sheets.googleapis.com/v4/spreadsheets"
SHEETS_TIMEOUT = 90

# '!' ':' and "'" must survive un-encoded for the Sheets API to parse an
# A1 range correctly — see a1_range() docstring below.
RANGE_SAFE_CHARS = "!:'"

FAILED_WRITE_FILE = "state/failed_sheet_write.json"


def a1_range(tab: str, cells: str) -> str:
    """
    Build a valid A1-notation range. Sheet names containing anything
    other than letters/digits/underscore (spaces, hyphens, etc.) MUST be
    wrapped in single quotes per Google's A1 syntax, or the API returns
    'Unable to parse range'. Embedded single quotes are escaped by
    doubling. Example:
        a1_range("Transcription Regulators", "A1")
        -> "'Transcription Regulators'!A1"
    """
    needs_quoting = not tab.replace("_", "").isalnum()
    name = "'" + tab.replace("'", "''") + "'" if needs_quoting else tab
    return f"{name}!{cells}"


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


def sheets_get(token: str, tab: str, cells: str = "A:Z") -> list:
    """Read a range from the spreadsheet. Returns list of row-lists."""
    url = f"{SHEETS_BASE}/{SPREADSHEET_ID}/values/{req.utils.quote(a1_range(tab, cells), safe=RANGE_SAFE_CHARS)}"
    resp = req.get(url, headers=_headers(token), timeout=SHEETS_TIMEOUT)
    if not resp.ok:
        print(f"    [ERROR] Sheets get failed ({resp.status_code}): {resp.text}")
    resp.raise_for_status()
    return resp.json().get("values", [])


def ensure_tab(token: str, title: str, header: list = None, grid_cols: int = None):
    """
    Create the tab if missing. If `header` is given and the tab is empty,
    write the header row too (covers geo_search.py's "create + seed
    header" pattern as well as tr_filter.py's "create only" pattern).
    """
    url = f"{SHEETS_BASE}/{SPREADSHEET_ID}?fields=sheets.properties.title"
    resp = req.get(url, headers=_headers(token), timeout=SHEETS_TIMEOUT)
    resp.raise_for_status()
    titles = [s["properties"]["title"] for s in resp.json().get("sheets", [])]

    if title not in titles:
        props = {"title": title}
        if grid_cols:
            props["gridProperties"] = {"rowCount": 1000, "columnCount": grid_cols}
        body = {"requests": [{"addSheet": {"properties": props}}]}
        r = req.post(f"{SHEETS_BASE}/{SPREADSHEET_ID}:batchUpdate",
                      headers=_headers(token), json=body, timeout=SHEETS_TIMEOUT)
        if r.status_code == 400 and "already exists" in r.text.lower():
            print(f"  Tab '{title}' already exists (race) — continuing.")
        else:
            r.raise_for_status()
            print(f"  Tab '{title}' created.")
        if header:
            sheets_append(token, title, [header])
        return

    print(f"  Tab '{title}' already exists — skipping creation.")
    if header:
        existing = sheets_get(token, title, "A1:A1")
        if not existing:
            sheets_append(token, title, [header])
            print(f"  Header written to existing empty tab '{title}'.")


def sheets_clear(token: str, tab: str):
    url = f"{SHEETS_BASE}/{SPREADSHEET_ID}/values/{req.utils.quote(a1_range(tab, 'A:Z'), safe=RANGE_SAFE_CHARS)}/clear"
    resp = req.post(url, headers=_headers(token), timeout=SHEETS_TIMEOUT)
    if resp.status_code != 404:  # 404 = tab is empty/new, nothing to clear
        if not resp.ok:
            print(f"    [ERROR] Sheets clear failed ({resp.status_code}): {resp.text}")
        resp.raise_for_status()


def sheets_append(token: str, tab: str, rows: list):
    """
    Append rows to a tab. On failure: print Google's actual error body
    and dump the payload to FAILED_WRITE_FILE so a long run's results
    aren't lost — rerun just the write once the cause is fixed, no need
    to redo upstream API/LLM calls.

    NOTE: the range must be a real range ("A:Z"), not a bare single cell
    ("A1") — with a bare "A1" the URL path becomes ".../A1:append", which
    Google's A1 parser reads as range "A1:append" and rejects. A column
    range avoids the ambiguity; append() ignores width beyond the data.
    """
    url = (f"{SHEETS_BASE}/{SPREADSHEET_ID}/values/"
           f"{req.utils.quote(a1_range(tab, 'A:Z'), safe=RANGE_SAFE_CHARS)}:append"
           f"?valueInputOption=RAW&insertDataOption=INSERT_ROWS")
    resp = req.post(url, headers=_headers(token), json={"values": rows}, timeout=SHEETS_TIMEOUT)
    if not resp.ok:
        print(f"    [ERROR] Sheets append failed ({resp.status_code}): {resp.text}")
        try:
            with open(FAILED_WRITE_FILE, "w") as f:
                json.dump({"tab": tab, "rows": rows}, f)
            print(f"    [INFO] Payload saved to {FAILED_WRITE_FILE} — rerun the write "
                  f"from this file once the cause is fixed.")
        except Exception as e:
            print(f"    [WARN] Could not save failed payload: {e}")
    resp.raise_for_status()


def sheets_update(token: str, tab: str, rows: list):
    """Overwrite a tab's contents starting at A1."""
    url = (f"{SHEETS_BASE}/{SPREADSHEET_ID}/values/"
           f"{req.utils.quote(a1_range(tab, 'A1'), safe=RANGE_SAFE_CHARS)}"
           f"?valueInputOption=RAW")
    resp = req.put(url, headers=_headers(token), json={"values": rows}, timeout=SHEETS_TIMEOUT)
    if not resp.ok:
        print(f"    [ERROR] Sheets update failed ({resp.status_code}): {resp.text}")
    resp.raise_for_status()


def print_cell_usage(token: str):
    """Print every tab's grid size vs the 10M cell limit."""
    url = f"{SHEETS_BASE}/{SPREADSHEET_ID}?fields=sheets.properties"
    resp = req.get(url, headers=_headers(token), timeout=SHEETS_TIMEOUT)
    resp.raise_for_status()
    total = 0
    for s in resp.json()["sheets"]:
        p = s["properties"]
        g = p.get("gridProperties", {})
        cells = g.get("rowCount", 0) * g.get("columnCount", 0)
        total += cells
        print(f"  {p['title']!r}: {g.get('rowCount', 0)} x {g.get('columnCount', 0)} = {cells:,} cells")
    print(f"  TOTAL: {total:,} / 10,000,000")