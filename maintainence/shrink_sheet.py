"""
One-off: trim a sheet's grid (rowCount/columnCount) down to its actual used
size, freeing cell budget. Run once, doesn't touch any data.

Updated to include GEO Master (296,679 used rows out of 297,679 allocated —
that padding alone is worth 26,000 cells, and GEO Master is by far the
largest tab at ~7.7M of the workbook's ~10M cell budget).
"""
import os, requests as req
from dotenv import load_dotenv
from google.oauth2.service_account import Credentials
import google.auth.transport.requests

load_dotenv()
SA_FILE = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
SPREADSHEET_ID = os.getenv("GOOGLE_SPREADSHEET_ID")
SHEETS_BASE = "https://sheets.googleapis.com/v4/spreadsheets"

TARGET_TABS = [
    "Coding-Genes", "Non-Coding Genes", "Gene-GSE Index", "GEO Results",
    "GEO Comparison", "Transcription Regulators", "GEO Master",
    "TR Protein Data", "Protein Predictions",
]
BUFFER_ROWS = 500          # headroom above current data for future appends

creds = Credentials.from_service_account_file(SA_FILE, scopes=["https://www.googleapis.com/auth/spreadsheets"])
creds.refresh(google.auth.transport.requests.Request())
token = creds.token
headers = {"Authorization": f"Bearer {token}"}

meta_resp = req.get(f"{SHEETS_BASE}/{SPREADSHEET_ID}?fields=sheets.properties", headers=headers)
meta_resp.raise_for_status()
meta = meta_resp.json()
by_title = {s["properties"]["title"]: s for s in meta["sheets"]}

batch_requests = []
total_freed = 0

for TARGET_TAB in TARGET_TABS:
    target = by_title.get(TARGET_TAB)
    if not target:
        print(f"Tab '{TARGET_TAB}' not found — skipping")
        continue

    sheet_id = target["properties"]["sheetId"]
    cur_rows = target["properties"]["gridProperties"]["rowCount"]
    cur_cols = target["properties"]["gridProperties"]["columnCount"]

    vals_url = f"{SHEETS_BASE}/{SPREADSHEET_ID}/values/'{TARGET_TAB}'!A:A"
    vals_resp = req.get(vals_url, headers=headers)
    vals_resp.raise_for_status()
    vals = vals_resp.json().get("values", [])
    used_rows = len(vals)

    new_rows = min(cur_rows, used_rows + BUFFER_ROWS)
    freed = (cur_rows - new_rows) * cur_cols

    print(f"'{TARGET_TAB}': used_rows={used_rows}, current grid={cur_rows}x{cur_cols}, "
          f"new rowCount={new_rows}, frees {freed:,} cells")

    if new_rows < cur_rows:
        batch_requests.append({
            "updateSheetProperties": {
                "properties": {
                    "sheetId": sheet_id,
                    "gridProperties": {"rowCount": new_rows, "columnCount": cur_cols}
                },
                "fields": "gridProperties.rowCount,gridProperties.columnCount"
            }
        })
        total_freed += freed

if not batch_requests:
    print("\nNothing to shrink across any target tab.")
    exit(0)

print(f"\nTotal cells to free: {total_freed:,}")
resp = req.post(f"{SHEETS_BASE}/{SPREADSHEET_ID}:batchUpdate", headers=headers,
                 json={"requests": batch_requests})
print(resp.status_code, resp.text[:800])