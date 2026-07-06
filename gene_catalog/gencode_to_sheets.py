"""
pipeline/gencode_to_sheets.py
=================================
Parses a local Ensembl GTF file and writes all gene-level rows to Sheet2.

Usage:
    python pipeline/gencode_to_sheets.py --local data/Homo_sapiens.GRCh38.113.gtf.gz
"""

import argparse
import gzip
import os
import re
import sys
import time

from lib import sheets_auth, sheets_helpers as sh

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
FIELD_KEYS = [c[1] for c in COLUMNS]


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
            gene_id_raw = attrs.get("gene_id", "")
            gene_id = gene_id_raw.split(".")[0] if "." in gene_id_raw else gene_id_raw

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

    print(f"\n  done — {len(genes):,} gene rows parsed")
    return genes


# ── Sheets I/O ────────────────────────────────────────────────────────────────
def get_existing_ids(token: str, tab: str) -> set:
    """Read column B (Ensembl Gene ID) to find already uploaded genes."""
    try:
        values = sh.sheets_get(token, tab, "B:B")
        return {row[0].strip() for row in values[1:] if row and row[0].strip()}
    except Exception:
        return set()


def write_genes(token: str, tab: str, genes: list):
    total = len(genes)
    written = 0
    print(f"\n  Uploading {total:,} rows in batches of {BATCH_SIZE}...")

    for i in range(0, total, BATCH_SIZE):
        batch = genes[i: i + BATCH_SIZE]
        rows = [[str(g.get(k, "") or "") for k in FIELD_KEYS] for g in batch]
        sh.sheets_append(token, tab, rows)
        written += len(batch)
        pct = written / total * 100
        sys.stdout.write(f"\r  {pct:5.1f}%  ({written:,} / {total:,})")
        sys.stdout.flush()
        if i + BATCH_SIZE < total:
            time.sleep(1.2)

    print(f"\n  done — {written:,} rows written to '{tab}'")


# ── Main ──────────────────────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--local", required=True, help="Path to GTF or GTF.gz file")
    parser.add_argument("--tab", default=None, help="Sheet tab name (default: GENCODE_SHEET_TAB from .env)")
    args = parser.parse_args()

    spreadsheet_id = sh.SPREADSHEET_ID
    tab = args.tab or os.environ.get("GENCODE_SHEET_TAB", "Sheet2")

    if not spreadsheet_id:
        raise Exception("GOOGLE_SPREADSHEET_ID not set in .env")
    if not os.path.exists(args.local):
        raise FileNotFoundError(f"File not found: {args.local}")

    print(f"\n{'='*60}")
    print(f"  Ensembl GRCh38 -> Google Sheets  |  Tab: '{tab}'")
    print(f"{'='*60}\n")

    print("[STEP 1] Parsing GTF...")
    genes = parse_gtf_genes(args.local)

    print("\n[STEP 2] Connecting to Google Sheets...")
    token = sheets_auth.get_token()

    print("  Checking for already-uploaded genes...")
    existing = get_existing_ids(token, tab)
    if existing:
        genes = [g for g in genes if g["gene_id"] not in existing]
        print(f"  {len(existing):,} already in sheet -> skipping")
        print(f"  {len(genes):,} new genes to upload")
    else:
        print(f"  Sheet is empty -> uploading all {len(genes):,} genes")

    if not genes:
        print("\nNothing to do — all genes already in sheet.")
        return

    print("\n[STEP 3] Ensuring header...")
    sh.ensure_tab(token, tab, header=HEADER_NAMES)

    print("\n[STEP 4] Uploading...")
    write_genes(token, tab, genes)

    url = f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}"
    print(f"\nDone!  {len(genes):,} genes written to '{tab}'")
    print(f"   {url}\n")


if __name__ == "__main__":
    main()