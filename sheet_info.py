import os
import google.auth.transport.requests
from google.oauth2.service_account import Credentials
from dotenv import load_dotenv
import requests

load_dotenv()

SA       = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
SHEET_ID = os.getenv("GOOGLE_SPREADSHEET_ID")
BASE     = "https://sheets.googleapis.com/v4/spreadsheets"

creds = Credentials.from_service_account_file(
    SA, scopes=["https://www.googleapis.com/auth/spreadsheets.readonly"]
)
creds.refresh(google.auth.transport.requests.Request())
headers = {"Authorization": f"Bearer {creds.token}"}

# Get all tab names
meta = requests.get(f"{BASE}/{SHEET_ID}?fields=sheets.properties", headers=headers).json()
tabs = [s["properties"]["title"] for s in meta.get("sheets", [])]

print(f"\n{'Tab':<35} {'Records':>10}")
print("-" * 47)

for tab in tabs:
    range_ = requests.utils.quote(f"{tab}!A:A", safe="!:")
    data = requests.get(f"{BASE}/{SHEET_ID}/values/{range_}", headers=headers).json()
    values = data.get("values", [])
    # Subtract 1 for header row, but only if there's data
    count = max(0, len(values) - 1) if values else 0
    print(f"{tab:<35} {count:>10,}")

print()