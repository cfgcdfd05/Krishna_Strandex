"""
lib/sheets_auth.py — shared Google service-account auth.

Every pipeline script was independently doing:
    creds = Credentials.from_service_account_file(SA_FILE, scopes=[...])
    creds.refresh(google.auth.transport.requests.Request())
    token = creds.token

This consolidates that into one place so the scopes, the env var name,
and the refresh logic only exist once.
"""

import os
import google.auth.transport.requests
from google.oauth2.service_account import Credentials
from dotenv import load_dotenv

load_dotenv()

SA_FILE = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "./credentials/service_account.json")

# Full read/write scope — every script in this pipeline writes to the
# sheet, so there's no real benefit to per-script narrower scopes, and
# narrower scopes (e.g. spreadsheets.readonly) historically caused silent
# auth mismatches when a script was later extended to write.
SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]


def get_token(scopes: list = None) -> str:
    """Return a fresh OAuth2 access token for the service account."""
    creds = Credentials.from_service_account_file(SA_FILE, scopes=scopes or SCOPES)
    creds.refresh(google.auth.transport.requests.Request())
    return creds.token


def get_service():
    """Return a googleapiclient Sheets service object (for scripts using
    the high-level client instead of raw HTTP, e.g. batch formatting calls
    that don't have a clean raw-HTTP equivalent)."""
    from googleapiclient.discovery import build
    creds = Credentials.from_service_account_file(SA_FILE, scopes=SCOPES)
    return build("sheets", "v4", credentials=creds)