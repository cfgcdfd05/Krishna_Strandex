"""
One-off: show every tab's grid size, actual used rows, and cell counts,
so we can see exactly where the 10,000,000 cell budget is going.
Doesn't modify anything.
"""
import os, requests as req
from dotenv import load_dotenv
from google.oauth2.service_account import Credentials
import google.auth.transport.requests

load_dotenv()
SA_FILE = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
SPREADSHEET_ID = os.getenv("GOOGLE_SPREADSHEET_ID")
SHEETS_BASE = "https://sheets.googleapis.com/v4/spreadsheets"

creds = Credentials.from_service_account_file(SA_FILE, scopes=["https://www.googleapis.com/auth/spreadsheets"])
creds.refresh(google.auth.transport.requests.Request())
headers = {"Authorization": f"Bearer {creds.token}"}

meta_resp = req.get(f"{SHEETS_BASE}/{SPREADSHEET_ID}?fields=sheets.properties", headers=headers)
meta_resp.raise_for_status()
sheets = meta_resp.json()["sheets"]

print(f"{'Tab':<28} {'Grid (rows x cols)':<22} {'Grid cells':>14}   {'Used rows':>10}")
print("-" * 85)

total_grid_cells = 0
for s in sheets:
    p = s["properties"]
    title = p["title"]
    grid = p.get("gridProperties", {})
    rows, cols = grid.get("rowCount", 0), grid.get("columnCount", 0)
    grid_cells = rows * cols
    total_grid_cells += grid_cells

    # actual used rows (column A non-empty)
    vals_url = f"{SHEETS_BASE}/{SPREADSHEET_ID}/values/'{title}'!A:A"
    vals_resp = req.get(vals_url, headers=headers)
    used_rows = len(vals_resp.json().get("values", [])) if vals_resp.ok else "?"

    print(f"{title:<28} {f'{rows:,} x {cols}':<22} {grid_cells:>14,}   {used_rows:>10}")

print("-" * 85)
print(f"{'TOTAL GRID CELLS':<28} {'':<22} {total_grid_cells:>14,}")
print(f"{'GOOGLE LIMIT':<28} {'':<22} {10_000_000:>14,}")
print(f"{'HEADROOM REMAINING':<28} {'':<22} {10_000_000 - total_grid_cells:>14,}")