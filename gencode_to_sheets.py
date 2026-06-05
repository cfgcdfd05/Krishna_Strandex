"""
Ensembl GRCh38 GTF → Google Sheets
=====================================
Parses a local Ensembl GTF file and writes all gene-level rows to Sheet2.

Usage:
    python gencode_to_sheets.py --local data/Homo_sapiens.GRCh38.113.gtf.gz
"""

import argparse
import gzip
import os
import re
import sys
import time
from dotenv import load_dotenv
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build

load_dotenv()

BATCH_SIZE = 1000

COLUMNS = [
    ("Gene Name",       "gene_name"),
    ("Ensembl Gene ID", "gene_id"),
    ("Chromosome",      "seqname"),
    ("Start",           "start"),
    ("End",             "end"),
    ("Strand",          "strand"),
    ("Gene Biotype",    "gene_biotype"),
    ("Source DB",       "gene_source"),
    ("Version",         "gene_version"),
]
HEADER_NAMES = [c[0] for c in COLUMNS]
FIELD_KEYS   = [c[1] for c in COLUMNS]


# ── GTF parser ────────────────────────────────────────────────────────────────
def parse_attributes(attr_str: str) -> dict:
    attrs = {}
    for match in re.finditer(r'(\w+)\s+"([^"]+)"', attr_str):
        attrs[match.group(1)] = match.group(2)
    return attrs


def parse_gtf_genes(gtf_path: str) -> list:
    genes = []
    print(f"  Parsing: {gtf_path}\n")

    opener = gzip.open if gtf_path.endswith(".gz") else open
    with opener(gtf_path, "rt", encoding="utf-8", errors="ignore") as fh:
        for line in fh:
            if line.startswith("#"):
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 9 or parts[2] != "gene":
                continue

            attrs = parse_attributes(parts[8])

            # Strip version suffix from Ensembl ID (ENSG00000141510.18 → ENSG00000141510)
            gene_id_raw = attrs.get("gene_id", "")
            gene_id     = gene_id_raw.split(".")[0] if "." in gene_id_raw else gene_id_raw

            genes.append({
                "gene_name":    attrs.get("gene_name", ""),
                "gene_id":      gene_id,
                "seqname":      parts[0],
                "start":        parts[3],
                "end":          parts[4],
                "strand":       parts[6],
                "gene_biotype": attrs.get("gene_biotype", ""),
                "gene_source":  attrs.get("gene_source", ""),
                "gene_version": attrs.get("gene_version", ""),
            })

            if len(genes) % 10000 == 0:
                print(f"  ... {len(genes):,} genes parsed")

    print(f"\n  ✅ {len(genes):,} gene rows parsed")
    return genes


# ── Google Sheets ─────────────────────────────────────────────────────────────
def get_sheets_service():
    creds_path = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "service_account.json")
    creds = Credentials.from_service_account_file(
        creds_path,
        scopes=[
            "https://www.googleapis.com/auth/spreadsheets",
            "https://www.googleapis.com/auth/drive",
        ]
    )
    return build("sheets", "v4", credentials=creds)


def get_existing_ids(service, spreadsheet_id: str, tab: str) -> set:
    """Read column B (Ensembl Gene ID) to find already uploaded genes."""
    try:
        result = service.spreadsheets().values().get(
            spreadsheetId=spreadsheet_id,
            range=f"'{tab}'!B:B"
        ).execute()
        values = result.get("values", [])
        return {row[0].strip() for row in values[1:] if row and row[0].strip()}
    except Exception:
        return set()


def ensure_header(service, spreadsheet_id: str, tab: str):
    result = service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=f"'{tab}'!A1:A1"
    ).execute()
    if result.get("values"):
        print("  Header already exists → skipping")
        return

    service.spreadsheets().values().update(
        spreadsheetId=spreadsheet_id,
        range=f"'{tab}'!A1",
        valueInputOption="RAW",
        body={"values": [HEADER_NAMES]},
    ).execute()
    print("  ✅ Header written")


def write_genes(service, spreadsheet_id: str, tab: str, genes: list):
    total   = len(genes)
    written = 0

    print(f"\n  Uploading {total:,} rows in batches of {BATCH_SIZE}...")

    for i in range(0, total, BATCH_SIZE):
        batch = genes[i: i + BATCH_SIZE]
        rows  = [[str(g.get(k, "") or "") for k in FIELD_KEYS] for g in batch]

        service.spreadsheets().values().append(
            spreadsheetId=spreadsheet_id,
            range=f"'{tab}'!A1",
            valueInputOption="RAW",
            insertDataOption="INSERT_ROWS",
            body={"values": rows},
        ).execute()

        written += len(batch)
        pct = written / total * 100
        sys.stdout.write(f"\r  {pct:5.1f}%  ({written:,} / {total:,})")
        sys.stdout.flush()

        if i + BATCH_SIZE < total:
            time.sleep(1.2)

    print(f"\n  ✅ {written:,} rows written to '{tab}'")


# ── Main ──────────────────────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--local", required=True, help="Path to GTF or GTF.gz file")
    parser.add_argument("--tab",   default=None,  help="Sheet tab name (default: GENCODE_SHEET_TAB from .env)")
    args = parser.parse_args()

    spreadsheet_id = os.environ.get("GOOGLE_SPREADSHEET_ID", "")
    tab            = args.tab or os.environ.get("GENCODE_SHEET_TAB", "Sheet2")

    if not spreadsheet_id:
        raise Exception("GOOGLE_SPREADSHEET_ID not set in .env")
    if not os.path.exists(args.local):
        raise FileNotFoundError(f"File not found: {args.local}")

    print(f"\n{'='*60}")
    print(f"  Ensembl GRCh38 → Google Sheets  |  Tab: '{tab}'")
    print(f"{'='*60}\n")

    # Step 1: Parse
    print("[STEP 1] Parsing GTF...")
    genes = parse_gtf_genes(args.local)

    # Step 2: Connect
    print("\n[STEP 2] Connecting to Google Sheets...")
    service = get_sheets_service()

    # Step 3: Check existing rows (skip duplicates)
    print("  Checking for already-uploaded genes...")
    existing = get_existing_ids(service, spreadsheet_id, tab)
    if existing:
        before = len(genes)
        genes  = [g for g in genes if g["gene_id"] not in existing]
        print(f"  {len(existing):,} already in sheet → skipping")
        print(f"  {len(genes):,} new genes to upload")
    else:
        print(f"  Sheet is empty → uploading all {len(genes):,} genes")

    if not genes:
        print("\n✅ Nothing to do — all genes already in sheet.")
        return

    # Step 4: Header
    print("\n[STEP 3] Writing header...")
    ensure_header(service, spreadsheet_id, tab)

    # Step 5: Upload
    print("\n[STEP 4] Uploading...")
    write_genes(service, spreadsheet_id, tab, genes)

    url = f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}"
    print(f"\n✅ Done!  {len(genes):,} genes written to '{tab}'")
    print(f"   {url}\n")


if __name__ == "__main__":
    main()