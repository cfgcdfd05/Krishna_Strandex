"""
Strandex — split_sheets.py
===========================
Reads Sheet2 and splits into two new tabs:
  - Coding Genes    (Gene Name col A is filled)
  - Non-Coding Genes (Gene Name col A is empty)

Within each tab, rows are sorted by Gene Biotype so all
protein_coding, lncRNA etc. are grouped together.
A blank separator row is inserted between each biotype group.

Usage:
    python split_sheets.py
    python split_sheets.py --dry-run      # preview counts, don't write
"""

import argparse
import os
import sys
import time
from collections import defaultdict
import json
import requests as req_lib
from dotenv import load_dotenv
from google.oauth2.service_account import Credentials
from google.auth.transport.requests import Request as GoogleRequest
from googleapiclient.discovery import build

load_dotenv()

# ── Config from .env ──────────────────────────────────────────────────────────

SPREADSHEET_ID    = os.environ.get("GOOGLE_SPREADSHEET_ID", "")
CREDS_FILE        = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "./credentials/service_account.json")
SOURCE_TAB        = os.environ.get("GENCODE_SHEET_TAB",    "Sheet2")
CODING_TAB        = os.environ.get("CODING_SHEET_TAB",     "Coding Genes")
NONCODING_TAB     = os.environ.get("NONCODING_SHEET_TAB",  "Non-Coding Genes")

BATCH_SIZE        = 1000

# Column indices (0-based) matching Sheet2 schema:
# Gene Name | Ensembl Gene ID | Chromosome | Start | End | Strand | Gene Biotype | Source DB | Version
COL_GENE_NAME  = 0
COL_BIOTYPE    = 6

# Biotype sort order — known important ones first, rest alphabetically after
BIOTYPE_PRIORITY = [
    "protein_coding",
    "lncRNA",
    "processed_pseudogene",
    "unprocessed_pseudogene",
    "transcribed_unprocessed_pseudogene",
    "transcribed_processed_pseudogene",
    "misc_RNA",
    "snRNA",
    "miRNA",
    "snoRNA",
    "rRNA",
    "scaRNA",
    "vault_RNA",
    "sRNA",
    "ribozyme",
    "IG_V_gene",
    "IG_C_gene",
    "IG_J_gene",
    "IG_D_gene",
    "TR_V_gene",
    "TR_C_gene",
    "TR_J_gene",
    "TR_D_gene",
]

def biotype_sort_key(biotype: str) -> tuple:
    """Known biotypes first (by priority index), unknown ones alphabetically after."""
    try:
        return (0, BIOTYPE_PRIORITY.index(biotype), biotype)
    except ValueError:
        return (1, 0, biotype)


# ── Google Sheets helpers ─────────────────────────────────────────────────────

def get_service():
    creds = Credentials.from_service_account_file(
        CREDS_FILE,
        scopes=[
            "https://www.googleapis.com/auth/spreadsheets",
            "https://www.googleapis.com/auth/drive",
        ]
    )
    return build("sheets", "v4", credentials=creds)


def get_access_token() -> str:
    """Get a fresh OAuth2 access token using service account credentials.
    Used for raw HTTP calls to avoid googleapiclient memory leaks."""
    creds = Credentials.from_service_account_file(
        CREDS_FILE,
        scopes=[
            "https://www.googleapis.com/auth/spreadsheets",
            "https://www.googleapis.com/auth/drive",
        ]
    )
    creds.refresh(GoogleRequest())
    return creds.token


def append_rows_raw(spreadsheet_id: str, tab: str, rows: list[list], token: str):
    """Append rows via raw HTTP — bypasses googleapiclient schema memory leak."""
    url = (
        f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}"
        f"/values/{req_lib.utils.quote(tab, safe='')}!A1:append"
        f"?valueInputOption=RAW&insertDataOption=INSERT_ROWS"
    )
    resp = req_lib.post(
        url,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json={"values": rows},
        timeout=60,
    )
    resp.raise_for_status()


def read_all_rows(service, spreadsheet_id: str, tab: str) -> tuple[list, list]:
    """Returns (header_row, data_rows)."""
    print(f"  Reading all rows from '{tab}'...")
    result = service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=f"'{tab}'!A:I",
    ).execute()
    values = result.get("values", [])
    if not values:
        sys.exit(f"[ERROR] '{tab}' is empty.")
    header = values[0]
    data   = values[1:]
    print(f"  → {len(data):,} data rows read")
    return header, data


def get_or_create_sheet(service, spreadsheet_id: str, title: str) -> int:
    """Returns sheet_id. Creates tab if it doesn't exist."""
    meta = service.spreadsheets().get(spreadsheetId=spreadsheet_id).execute()
    for s in meta["sheets"]:
        if s["properties"]["title"] == title:
            sheet_id = s["properties"]["sheetId"]
            print(f"  Tab '{title}' exists (id={sheet_id}) → clearing")
            # Clear existing content
            service.spreadsheets().values().clear(
                spreadsheetId=spreadsheet_id,
                range=f"'{title}'!A:Z",
            ).execute()
            return sheet_id

    # Create new tab
    resp = service.spreadsheets().batchUpdate(
        spreadsheetId=spreadsheet_id,
        body={"requests": [{"addSheet": {"properties": {"title": title}}}]}
    ).execute()
    sheet_id = resp["replies"][0]["addSheet"]["properties"]["sheetId"]
    print(f"  Tab '{title}' created (id={sheet_id})")
    return sheet_id


def write_rows_batched(spreadsheet_id: str, tab: str, rows: list[list]):
    """Append rows via raw HTTP in batches — no googleapiclient memory leak."""
    total   = len(rows)
    written = 0
    # Refresh token once per tab write (valid for 1hr, plenty for 36k rows)
    token   = get_access_token()
    for i in range(0, total, BATCH_SIZE):
        chunk = rows[i:i + BATCH_SIZE]
        # Refresh token every 2000 rows just in case of long runs
        if written > 0 and written % 20000 == 0:
            token = get_access_token()
        append_rows_raw(spreadsheet_id, tab, chunk, token)
        written += len(chunk)
        pct = written / total * 100
        sys.stdout.write(f"\r    {pct:5.1f}%  ({written:,} / {total:,})")
        sys.stdout.flush()
        if i + BATCH_SIZE < total:
            time.sleep(0.5)
    print()


def bold_header(service, spreadsheet_id: str, sheet_id: int):
    """Bold the first row of a sheet."""
    service.spreadsheets().batchUpdate(
        spreadsheetId=spreadsheet_id,
        body={"requests": [{
            "repeatCell": {
                "range": {
                    "sheetId":       sheet_id,
                    "startRowIndex": 0,
                    "endRowIndex":   1,
                },
                "cell": {
                    "userEnteredFormat": {
                        "textFormat": {"bold": True},
                        "backgroundColor": {"red": 0.85, "green": 0.92, "blue": 0.98},
                    }
                },
                "fields": "userEnteredFormat(textFormat,backgroundColor)",
            }
        }]}
    ).execute()


def bold_biotype_separators(service, spreadsheet_id: str, sheet_id: int, separator_rows: list[int]):
    """Grey background on biotype label rows."""
    requests = []
    for row_idx in separator_rows:
        requests.append({
            "repeatCell": {
                "range": {
                    "sheetId":       sheet_id,
                    "startRowIndex": row_idx,
                    "endRowIndex":   row_idx + 1,
                },
                "cell": {
                    "userEnteredFormat": {
                        "textFormat":      {"bold": True, "italic": True},
                        "backgroundColor": {"red": 0.95, "green": 0.95, "blue": 0.95},
                    }
                },
                "fields": "userEnteredFormat(textFormat,backgroundColor)",
            }
        })
    if requests:
        service.spreadsheets().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={"requests": requests}
        ).execute()


# ── Split + sort logic ────────────────────────────────────────────────────────

def split_rows(data: list[list]) -> tuple[list, list]:
    """Split into coding (col A filled) and non-coding (col A empty)."""
    coding, noncoding = [], []
    for row in data:
        # Pad short rows
        while len(row) < 9:
            row.append("")
        gene_name = row[COL_GENE_NAME].strip()
        if gene_name:
            coding.append(row)
        else:
            noncoding.append(row)
    return coding, noncoding


def sort_by_biotype(rows: list[list]) -> list[list]:
    """Sort rows by biotype priority."""
    return sorted(rows, key=lambda r: biotype_sort_key(r[COL_BIOTYPE] if len(r) > COL_BIOTYPE else ""))


def group_with_separators(rows: list[list]) -> tuple[list[list], list[int], dict]:
    """
    Insert a biotype label row before each group.
    Returns (all_rows_with_separators, separator_row_indices, biotype_counts).
    """
    grouped  = defaultdict(list)
    for row in rows:
        biotype = row[COL_BIOTYPE] if len(row) > COL_BIOTYPE else ""
        grouped[biotype].append(row)

    sorted_biotypes = sorted(grouped.keys(), key=biotype_sort_key)

    result         = []
    separator_idxs = []   # 0-based row indices of label rows (after header)
    counts         = {}

    for biotype in sorted_biotypes:
        group = grouped[biotype]
        counts[biotype] = len(group)

        # Blank spacer (except before the very first group)
        if result:
            result.append([""] * 9)

        # Biotype label row
        label = [f"── {biotype} ({len(group):,} genes) ──"] + [""] * 8
        separator_idxs.append(len(result) + 1)   # +1 for header row
        result.append(label)

        result.extend(group)

    return result, separator_idxs, counts


# ── Main ─────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Strandex — Split Sheet2 into Coding / Non-Coding tabs")
    parser.add_argument("--dry-run", action="store_true", help="Preview counts without writing to sheets")
    args = parser.parse_args()

    if not SPREADSHEET_ID:
        sys.exit("[ERROR] GOOGLE_SPREADSHEET_ID not set in .env")

    print(f"\n{'='*60}")
    print(f"  Strandex — Sheet Splitter")
    print(f"  Source  : {SOURCE_TAB}")
    print(f"  Output  : '{CODING_TAB}'  +  '{NONCODING_TAB}'")
    print(f"{'='*60}\n")

    # ── Connect ────────────────────────────────────────────────────────────
    print("[1/5] Connecting to Google Sheets...")
    service = get_service()

    # ── Read Sheet2 ────────────────────────────────────────────────────────
    print(f"\n[2/5] Reading '{SOURCE_TAB}'...")
    header, data = read_all_rows(service, SPREADSHEET_ID, SOURCE_TAB)

    # ── Split ──────────────────────────────────────────────────────────────
    print(f"\n[3/5] Splitting rows...")
    coding_rows, noncoding_rows = split_rows(data)
    print(f"  Coding     : {len(coding_rows):,} genes (Gene Name filled)")
    print(f"  Non-Coding : {len(noncoding_rows):,} genes (Gene Name empty)")

    # ── Sort + group ───────────────────────────────────────────────────────
    coding_sorted    = sort_by_biotype(coding_rows)
    noncoding_sorted = sort_by_biotype(noncoding_rows)

    coding_grouped,    coding_sep_idxs,    coding_counts    = group_with_separators(coding_sorted)
    noncoding_grouped, noncoding_sep_idxs, noncoding_counts = group_with_separators(noncoding_sorted)

    # ── Preview ────────────────────────────────────────────────────────────
    print(f"\n  Coding biotypes:")
    for bt, cnt in sorted(coding_counts.items(), key=lambda x: biotype_sort_key(x[0])):
        print(f"    {bt:<45} {cnt:>6,}")

    print(f"\n  Non-Coding biotypes:")
    for bt, cnt in sorted(noncoding_counts.items(), key=lambda x: biotype_sort_key(x[0])):
        print(f"    {bt:<45} {cnt:>6,}")

    if args.dry_run:
        print(f"\n[DRY RUN] No changes written. Remove --dry-run to write.")
        return

    # ── Write Coding tab ───────────────────────────────────────────────────
    print(f"\n[4/5] Writing '{CODING_TAB}'...")
    coding_sheet_id = get_or_create_sheet(service, SPREADSHEET_ID, CODING_TAB)
    write_rows_batched(SPREADSHEET_ID, CODING_TAB, [header] + coding_grouped)
    bold_header(service, SPREADSHEET_ID, coding_sheet_id)
    bold_biotype_separators(service, SPREADSHEET_ID, coding_sheet_id, coding_sep_idxs)
    print(f"  ✅ {len(coding_rows):,} coding genes written")

    # ── Write Non-Coding tab ───────────────────────────────────────────────
    print(f"\n[5/5] Writing '{NONCODING_TAB}'...")
    noncoding_sheet_id = get_or_create_sheet(service, SPREADSHEET_ID, NONCODING_TAB)
    write_rows_batched(SPREADSHEET_ID, NONCODING_TAB, [header] + noncoding_grouped)
    bold_header(service, SPREADSHEET_ID, noncoding_sheet_id)
    bold_biotype_separators(service, SPREADSHEET_ID, noncoding_sheet_id, noncoding_sep_idxs)
    print(f"  ✅ {len(noncoding_rows):,} non-coding genes written")

    # ── Summary ────────────────────────────────────────────────────────────
    url = f"https://docs.google.com/spreadsheets/d/{SPREADSHEET_ID}"
    print(f"\n{'='*60}")
    print(f"  Done!")
    print(f"  Coding genes     : {len(coding_rows):,}  → '{CODING_TAB}'")
    print(f"  Non-coding genes : {len(noncoding_rows):,}  → '{NONCODING_TAB}'")
    print(f"  {url}")
    print(f"{'='*60}\n")


if __name__ == "__main__":
    main()