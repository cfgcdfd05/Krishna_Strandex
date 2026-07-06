"""
pipeline/split_sheets.py
=============================
Reads Sheet2 and splits into two new tabs:
  - Coding Genes     (Gene Name col A is filled)
  - Non-Coding Genes (Gene Name col A is empty)

Within each tab, rows are sorted by Gene Biotype so all protein_coding,
lncRNA etc. are grouped together, with a blank separator row between
each biotype group.

Usage:
    python pipeline/split_sheets.py
    python pipeline/split_sheets.py --dry-run   # preview counts, don't write
"""

import argparse
import os
import sys
import time
from collections import defaultdict

import requests as req_lib

from lib import sheets_auth

SPREADSHEET_ID = os.environ.get("GOOGLE_SPREADSHEET_ID", "")
SOURCE_TAB     = os.environ.get("GENCODE_SHEET_TAB",   "Sheet2")
CODING_TAB     = os.environ.get("CODING_SHEET_TAB",    "Coding Genes")
NONCODING_TAB  = os.environ.get("NONCODING_SHEET_TAB", "Non-Coding Genes")

BATCH_SIZE = 1000

# Sheet2 schema: Gene Name | Ensembl Gene ID | Chromosome | Start | End | Strand | Gene Biotype | Source DB | Version
COL_GENE_NAME = 0
COL_BIOTYPE   = 6

BIOTYPE_PRIORITY = [
    "protein_coding", "lncRNA", "processed_pseudogene", "unprocessed_pseudogene",
    "transcribed_unprocessed_pseudogene", "transcribed_processed_pseudogene",
    "misc_RNA", "snRNA", "miRNA", "snoRNA", "rRNA", "scaRNA", "vault_RNA",
    "sRNA", "ribozyme", "IG_V_gene", "IG_C_gene", "IG_J_gene", "IG_D_gene",
    "TR_V_gene", "TR_C_gene", "TR_J_gene", "TR_D_gene",
]


def biotype_sort_key(biotype: str) -> tuple:
    try:
        return (0, BIOTYPE_PRIORITY.index(biotype), biotype)
    except ValueError:
        return (1, 0, biotype)


# ── Sheets I/O ────────────────────────────────────────────────────────────────
def append_rows_raw(tab: str, rows: list, token: str):
    url = (f"https://sheets.googleapis.com/v4/spreadsheets/{SPREADSHEET_ID}"
           f"/values/{req_lib.utils.quote(tab, safe='')}!A1:append"
           f"?valueInputOption=RAW&insertDataOption=INSERT_ROWS")
    resp = req_lib.post(url, headers={"Authorization": f"Bearer {token}",
                                       "Content-Type": "application/json"},
                         json={"values": rows}, timeout=60)
    resp.raise_for_status()


def read_all_rows(service, tab: str) -> tuple:
    print(f"  Reading all rows from '{tab}'...")
    result = service.spreadsheets().values().get(
        spreadsheetId=SPREADSHEET_ID, range=f"'{tab}'!A:I").execute()
    values = result.get("values", [])
    if not values:
        sys.exit(f"[ERROR] '{tab}' is empty.")
    print(f"  -> {len(values) - 1:,} data rows read")
    return values[0], values[1:]


def get_or_create_sheet(service, title: str) -> int:
    meta = service.spreadsheets().get(spreadsheetId=SPREADSHEET_ID).execute()
    for s in meta["sheets"]:
        if s["properties"]["title"] == title:
            sheet_id = s["properties"]["sheetId"]
            print(f"  Tab '{title}' exists (id={sheet_id}) -> clearing")
            service.spreadsheets().values().clear(
                spreadsheetId=SPREADSHEET_ID, range=f"'{title}'!A:Z").execute()
            return sheet_id

    resp = service.spreadsheets().batchUpdate(
        spreadsheetId=SPREADSHEET_ID,
        body={"requests": [{"addSheet": {"properties": {"title": title}}}]}
    ).execute()
    sheet_id = resp["replies"][0]["addSheet"]["properties"]["sheetId"]
    print(f"  Tab '{title}' created (id={sheet_id})")
    return sheet_id


def write_rows_batched(tab: str, rows: list):
    total, written = len(rows), 0
    token = sheets_auth.get_token()
    for i in range(0, total, BATCH_SIZE):
        chunk = rows[i:i + BATCH_SIZE]
        if written > 0 and written % 20000 == 0:
            token = sheets_auth.get_token()
        append_rows_raw(tab, chunk, token)
        written += len(chunk)
        pct = written / total * 100
        sys.stdout.write(f"\r    {pct:5.1f}%  ({written:,} / {total:,})")
        sys.stdout.flush()
        if i + BATCH_SIZE < total:
            time.sleep(0.5)
    print()


def bold_header(service, sheet_id: int):
    service.spreadsheets().batchUpdate(
        spreadsheetId=SPREADSHEET_ID,
        body={"requests": [{
            "repeatCell": {
                "range": {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": 1},
                "cell": {"userEnteredFormat": {
                    "textFormat": {"bold": True},
                    "backgroundColor": {"red": 0.85, "green": 0.92, "blue": 0.98}}},
                "fields": "userEnteredFormat(textFormat,backgroundColor)",
            }
        }]}
    ).execute()


def bold_biotype_separators(service, sheet_id: int, separator_rows: list):
    requests = [{
        "repeatCell": {
            "range": {"sheetId": sheet_id, "startRowIndex": r, "endRowIndex": r + 1},
            "cell": {"userEnteredFormat": {
                "textFormat": {"bold": True, "italic": True},
                "backgroundColor": {"red": 0.95, "green": 0.95, "blue": 0.95}}},
            "fields": "userEnteredFormat(textFormat,backgroundColor)",
        }
    } for r in separator_rows]
    if requests:
        service.spreadsheets().batchUpdate(
            spreadsheetId=SPREADSHEET_ID, body={"requests": requests}).execute()


# ── Split + sort logic ────────────────────────────────────────────────────────
def split_rows(data: list) -> tuple:
    coding, noncoding = [], []
    for row in data:
        while len(row) < 9:
            row.append("")
        (coding if row[COL_GENE_NAME].strip() else noncoding).append(row)
    return coding, noncoding


def sort_by_biotype(rows: list) -> list:
    return sorted(rows, key=lambda r: biotype_sort_key(r[COL_BIOTYPE] if len(r) > COL_BIOTYPE else ""))


def group_with_separators(rows: list) -> tuple:
    grouped = defaultdict(list)
    for row in rows:
        grouped[row[COL_BIOTYPE] if len(row) > COL_BIOTYPE else ""].append(row)

    sorted_biotypes = sorted(grouped.keys(), key=biotype_sort_key)
    result, separator_idxs, counts = [], [], {}

    for biotype in sorted_biotypes:
        group = grouped[biotype]
        counts[biotype] = len(group)
        if result:
            result.append([""] * 9)
        label = [f"-- {biotype} ({len(group):,} genes) --"] + [""] * 8
        separator_idxs.append(len(result) + 1)  # +1 for header row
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

    print(f"\n{'='*60}\n  Strandex — Sheet Splitter\n  Source  : {SOURCE_TAB}\n"
          f"  Output  : '{CODING_TAB}'  +  '{NONCODING_TAB}'\n{'='*60}\n")

    print("[1/5] Connecting to Google Sheets...")
    service = sheets_auth.get_service()

    print(f"\n[2/5] Reading '{SOURCE_TAB}'...")
    header, data = read_all_rows(service, SOURCE_TAB)

    print("\n[3/5] Splitting rows...")
    coding_rows, noncoding_rows = split_rows(data)
    print(f"  Coding     : {len(coding_rows):,} genes (Gene Name filled)")
    print(f"  Non-Coding : {len(noncoding_rows):,} genes (Gene Name empty)")

    coding_grouped, coding_sep_idxs, coding_counts = group_with_separators(sort_by_biotype(coding_rows))
    noncoding_grouped, noncoding_sep_idxs, noncoding_counts = group_with_separators(sort_by_biotype(noncoding_rows))

    print("\n  Coding biotypes:")
    for bt, cnt in sorted(coding_counts.items(), key=lambda x: biotype_sort_key(x[0])):
        print(f"    {bt:<45} {cnt:>6,}")
    print("\n  Non-Coding biotypes:")
    for bt, cnt in sorted(noncoding_counts.items(), key=lambda x: biotype_sort_key(x[0])):
        print(f"    {bt:<45} {cnt:>6,}")

    if args.dry_run:
        print("\n[DRY RUN] No changes written. Remove --dry-run to write.")
        return

    print(f"\n[4/5] Writing '{CODING_TAB}'...")
    coding_sheet_id = get_or_create_sheet(service, CODING_TAB)
    write_rows_batched(CODING_TAB, [header] + coding_grouped)
    bold_header(service, coding_sheet_id)
    bold_biotype_separators(service, coding_sheet_id, coding_sep_idxs)
    print(f"  done — {len(coding_rows):,} coding genes written")

    print(f"\n[5/5] Writing '{NONCODING_TAB}'...")
    noncoding_sheet_id = get_or_create_sheet(service, NONCODING_TAB)
    write_rows_batched(NONCODING_TAB, [header] + noncoding_grouped)
    bold_header(service, noncoding_sheet_id)
    bold_biotype_separators(service, noncoding_sheet_id, noncoding_sep_idxs)
    print(f"  done — {len(noncoding_rows):,} non-coding genes written")

    url = f"https://docs.google.com/spreadsheets/d/{SPREADSHEET_ID}"
    print(f"\n{'='*60}\n  Done!\n  Coding genes     : {len(coding_rows):,}  -> '{CODING_TAB}'\n"
          f"  Non-coding genes : {len(noncoding_rows):,}  -> '{NONCODING_TAB}'\n  {url}\n{'='*60}\n")


if __name__ == "__main__":
    main()