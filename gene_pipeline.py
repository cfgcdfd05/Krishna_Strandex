"""
Gene Information Extraction Pipeline (Groq + Llama → Google Sheets)
=====================================================================
Step 1 (once): GeneCards HTML → LLM learns structure → saves genecards_schema.json
Step 2 (every run): reads genes from Excel/JSON → LLM fills fields → appends to Google Sheet

Usage:
    # First time (learns structure from HTML):
    python gene_pipeline.py --html BRCA1.html --genes genes.xlsx

    # All future runs (schema already saved, processes next batch):
    python gene_pipeline.py --genes genes.xlsx --batch 100

Input formats supported:
    - Excel: genes.xlsx  (gene names in column A, with or without header)
    - JSON array: ["TP53", "EGFR"]
    - JSON object: {"genes": ["TP53", "EGFR"]}
"""

import argparse
import json
import os
import re
import time
import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build

load_dotenv()

SCHEMA_FILE = "genecards_schema.json"
GROQ_MODEL  = "llama-3.3-70b-versatile"


# ─────────────────────────────────────────────
# Call Groq API
# ─────────────────────────────────────────────
def call_llm(system_prompt: str, user_prompt: str) -> str:
    api_key = os.environ.get("GROQ_API_KEY", "")
    if not api_key:
        raise Exception("Set GROQ_API_KEY in your .env file.")

    response = requests.post(
        "https://api.groq.com/openai/v1/chat/completions",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        json={
            "model": GROQ_MODEL,
            "max_tokens": 4000,
            "temperature": 0.1,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user",   "content": user_prompt},
            ],
        },
    )
    data = response.json()
    if "choices" not in data:
        raise Exception(f"Groq API error: {data}")
    return data["choices"][0]["message"]["content"]


# ─────────────────────────────────────────────
# ONCE: Parse HTML → save schema.json
# ─────────────────────────────────────────────
def extract_text_from_html(html_path: str, max_chars: int = 15000) -> str:
    with open(html_path, "r", errors="ignore") as f:
        soup = BeautifulSoup(f, "html.parser")
    for tag in soup(["script", "style", "noscript", "nav", "footer", "header"]):
        tag.decompose()
    text = soup.get_text(separator="\n", strip=True)
    lines = [l for l in text.splitlines() if len(l.strip()) > 3]
    return "\n".join(lines)[:max_chars]


def learn_and_save_schema(html_path: str) -> dict:
    print(f"  Reading HTML: {html_path}")
    html_text = extract_text_from_html(html_path)
    print(f"  Extracted {len(html_text)} chars → sending to Llama...")

    system = """You are a bioinformatics data extraction expert.
Given GeneCards page text, extract all fields and their values.
Return ONLY valid JSON. No markdown fences, no extra text."""

    user = f"""Here is scraped text from a GeneCards gene page:

{html_text}

Return JSON with two keys:
1. "fields": list of ALL field names found on this page
2. "example_data": flat JSON object with field names as keys and this gene's values

Format:
{{
  "fields": ["field1", "field2", ...],
  "example_data": {{ "field1": "value1", ... }}
}}"""

    result = call_llm(system, user)
    result = re.sub(r"```json|```", "", result).strip()

    try:
        schema = json.loads(result)
    except Exception:
        match = re.search(r'\{.*\}', result, re.DOTALL)
        schema = json.loads(match.group()) if match else {"fields": [], "example_data": {}}

    with open(SCHEMA_FILE, "w") as f:
        json.dump(schema, f, indent=2)

    print(f"  ✅ Schema saved to {SCHEMA_FILE} ({len(schema.get('fields', []))} fields)")
    return schema


def load_schema() -> dict:
    with open(SCHEMA_FILE, "r") as f:
        return json.load(f)


# ─────────────────────────────────────────────
# Load genes from Excel OR JSON
# ─────────────────────────────────────────────
def load_genes(path: str) -> list:
    """
    Auto-detects file type:
      - .xlsx / .xls → reads column A, skips header if it looks like text
      - .json        → accepts ["TP53"] or {"genes": ["TP53"]}
    Returns a clean list of uppercase gene symbols.
    """
    ext = os.path.splitext(path)[1].lower()

    if ext in (".xlsx", ".xls"):
        return _load_from_excel(path)
    elif ext == ".json":
        return _load_from_json(path)
    else:
        raise ValueError(f"Unsupported file type: {ext}. Use .xlsx or .json")


def _load_from_excel(path: str) -> list:
    try:
        from openpyxl import load_workbook
    except ImportError:
        raise ImportError("Run: pip install openpyxl")

    wb = load_workbook(path, read_only=True, data_only=True)
    ws = wb.active
    genes = []
    for i, row in enumerate(ws.iter_rows(min_col=1, max_col=1, values_only=True)):
        val = row[0]
        if val is None:
            continue
        val = str(val).strip()
        if not val:
            continue
        # Skip header row if first cell looks like a label (not a gene symbol)
        if i == 0 and not re.match(r'^[A-Za-z0-9\-\.]+$', val):
            print(f"  Skipping header row: '{val}'")
            continue
        # Skip obviously non-gene values
        if val.lower() in ("gene", "gene_symbol", "gene symbol", "name", "symbol"):
            continue
        genes.append(val.upper())
    wb.close()
    return genes


def _load_from_json(path: str) -> list:
    with open(path, "r", encoding="utf-8-sig") as f:
        data = json.load(f)

    if isinstance(data, list):
        genes = data
    elif isinstance(data, dict) and "genes" in data:
        genes = data["genes"]
    else:
        raise ValueError(
            "JSON must be a list [\"TP53\", ...] or object with 'genes' key."
        )
    return [g.strip().upper() for g in genes if isinstance(g, str) and g.strip()]


# ─────────────────────────────────────────────
# Every run: Generate info for a gene (with retry)
# ─────────────────────────────────────────────
def generate_gene_info(gene_name: str, fields: list, retries: int = 2) -> dict:
    fields_str = "\n".join(f"- {f}" for f in fields)

    system = """You are a bioinformatics expert with deep knowledge of human genes.
Fill in the fields accurately from your knowledge.
Return ONLY valid JSON. Use null for unknown values. No markdown fences, no extra text."""

    user = f"""Gene: {gene_name}

Fill in the following fields based on your knowledge:
{fields_str}

Return a JSON object with exactly these field names as keys."""

    for attempt in range(1, retries + 2):
        try:
            result = call_llm(system, user)
            result = re.sub(r"```json|```", "", result).strip()
            match = re.search(r'\{.*\}', result, re.DOTALL)
            if match:
                result = match.group()
            data = json.loads(result)
            if 'gene_symbol' not in data or not data['gene_symbol']:
                data['gene_symbol'] = gene_name
            return data
        except Exception as e:
            if attempt <= retries:
                print(f'    ⚠️  Parse failed (attempt {attempt}/{retries+1}), retrying in 10s...')
                time.sleep(10)
            else:
                print(f'    ❌ All attempts failed for {gene_name}')
                return {'gene_symbol': gene_name, 'error': 'parse_failed'}


# ─────────────────────────────────────────────
# Google Sheets helpers
# ─────────────────────────────────────────────
def get_sheets_service():
    from google.oauth2.service_account import Credentials
    from googleapiclient.discovery import build

    creds_path = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "service_account.json")
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = Credentials.from_service_account_file(creds_path, scopes=scopes)
    return build("sheets", "v4", credentials=creds)


def get_or_create_spreadsheet(service, spreadsheet_id: str, sheet_title: str = "Gene Data"):
    if spreadsheet_id:
        print(f"  Using existing spreadsheet: {spreadsheet_id}")
        return spreadsheet_id

    body = {
        "properties": {"title": "Gene Info Extraction Results"},
        "sheets": [{"properties": {"title": sheet_title}}],
    }
    spreadsheet = service.spreadsheets().create(body=body).execute()
    new_id = spreadsheet["spreadsheetId"]
    print(f"\n  ✅ Created new spreadsheet!")
    print(f"  ⚠️  Save this ID in your .env as GOOGLE_SPREADSHEET_ID={new_id}")
    print(f"  URL: https://docs.google.com/spreadsheets/d/{new_id}\n")
    return new_id


def get_existing_genes(service, spreadsheet_id: str, sheet_title: str) -> set:
    """Read column A to find genes already processed. Normalises to uppercase and strips spaces."""
    try:
        result = service.spreadsheets().values().get(
            spreadsheetId=spreadsheet_id,
            range=f"'{sheet_title}'!A:A"
        ).execute()
        values = result.get("values", [])
        existing = set()
        for row in values[1:]:   # skip header
            if row and row[0]:
                val = str(row[0]).strip().upper()
                existing.add(val)
                # also add without any trailing/leading punctuation
                existing.add(re.sub(r'[^A-Z0-9]', '', val))
        return existing
    except Exception:
        return set()


def get_sheet_id(service, spreadsheet_id: str, sheet_title: str) -> int:
    meta = service.spreadsheets().get(spreadsheetId=spreadsheet_id).execute()
    for sheet in meta["sheets"]:
        if sheet["properties"]["title"] == sheet_title:
            return sheet["properties"]["sheetId"]
    raise ValueError(f"Sheet '{sheet_title}' not found in spreadsheet {spreadsheet_id}")


def ensure_header_row(service, spreadsheet_id: str, sheet_title: str, fields: list):
    result = service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=f"'{sheet_title}'!A1:A1"
    ).execute()
    if result.get("values"):
        return  # Already exists

    headers = [f.replace("_", " ").title() for f in fields] + ["Source"]
    service.spreadsheets().values().update(
        spreadsheetId=spreadsheet_id,
        range=f"'{sheet_title}'!A1",
        valueInputOption="RAW",
        body={"values": [headers]},
    ).execute()

    sheet_id = get_sheet_id(service, spreadsheet_id, sheet_title)
    service.spreadsheets().batchUpdate(
        spreadsheetId=spreadsheet_id,
        body={"requests": [
            {
                "repeatCell": {
                    "range": {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": 1},
                    "cell": {
                        "userEnteredFormat": {
                            "backgroundColor": {"red": 0.18, "green": 0.52, "blue": 0.67},
                            "textFormat": {"bold": True, "foregroundColor": {"red": 1, "green": 1, "blue": 1}},
                            "horizontalAlignment": "CENTER",
                            "wrapStrategy": "WRAP",
                        }
                    },
                    "fields": "userEnteredFormat(backgroundColor,textFormat,horizontalAlignment,wrapStrategy)",
                }
            },
            {
                "updateSheetProperties": {
                    "properties": {
                        "sheetId": sheet_id,
                        "gridProperties": {"frozenRowCount": 1},
                    },
                    "fields": "gridProperties.frozenRowCount",
                }
            },
        ]}
    ).execute()
    print("  ✅ Header row written and formatted")


def append_rows_to_sheet(service, spreadsheet_id: str, sheet_title: str,
                          records: list, fields: list):
    rows = []
    for record in records:
        row = [str(record.get(f, "") or "") for f in fields]
        row.append(record.get("_source", "llm_generated"))
        rows.append(row)

    if not rows:
        print("  No new rows to write.")
        return

    service.spreadsheets().values().append(
        spreadsheetId=spreadsheet_id,
        range=f"'{sheet_title}'!A1",
        valueInputOption="RAW",
        insertDataOption="INSERT_ROWS",
        body={"values": rows},
    ).execute()

    # Reset formatting on data rows (prevent blue bleed from header)
    sheet_id_num = get_sheet_id(service, spreadsheet_id, sheet_title)
    total_rows = service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=f"'{sheet_title}'!A:A"
    ).execute()
    last_row = len(total_rows.get("values", []))
    if last_row > 1:
        service.spreadsheets().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={"requests": [{
                "repeatCell": {
                    "range": {"sheetId": sheet_id_num, "startRowIndex": 1, "endRowIndex": last_row},
                    "cell": {"userEnteredFormat": {
                        "backgroundColor": {"red": 1, "green": 1, "blue": 1},
                        "textFormat": {
                            "foregroundColor": {"red": 0, "green": 0, "blue": 0},
                            "bold": False
                        }
                    }},
                    "fields": "userEnteredFormat(backgroundColor,textFormat)"
                }
            }]}
        ).execute()

    print(f"  ✅ Appended {len(rows)} row(s) to Google Sheet")


# ─────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────
def run_pipeline(html_path: str, genes_path: str, batch_size: int, relearn: bool = False):
    print(f"\n{'='*60}")
    print("GENE INFO EXTRACTION PIPELINE  (Groq + Llama 3.3 70B)")
    print(f"{'='*60}\n")

    spreadsheet_id = os.environ.get("GOOGLE_SPREADSHEET_ID", "")
    sheet_title    = os.environ.get("GOOGLE_SHEET_TAB", "Gene Data")

    # ── Step 1: Schema ──────────────────────────────────────────
    schema_exists = os.path.exists(SCHEMA_FILE)
    if html_path and (not schema_exists or relearn):
        print("[STEP 1] Learning schema from HTML (first time only)...")
        schema = learn_and_save_schema(html_path)
    elif schema_exists:
        print(f"[STEP 1] Schema already exists → loading {SCHEMA_FILE}\n")
        schema = load_schema()
    else:
        raise Exception("No schema.json found and no --html provided. Run with --html first.")

    fields = schema.get("fields", [])
    print(f"         {len(fields)} fields loaded\n")

    # ── Step 2: Load genes ──────────────────────────────────────
    print(f"[STEP 2] Loading gene list from {genes_path}...")
    all_genes = load_genes(genes_path)
    print(f"         {len(all_genes):,} total gene(s) in file\n")

    # ── Step 3: Connect to Google Sheets ────────────────────────
    print("[STEP 3] Connecting to Google Sheets...")
    service = get_sheets_service()
    spreadsheet_id = get_or_create_spreadsheet(service, spreadsheet_id, sheet_title)
    ensure_header_row(service, spreadsheet_id, sheet_title, fields)

    # Skip genes already in the sheet
    print("         Checking for already-processed genes...")
    existing  = get_existing_genes(service, spreadsheet_id, sheet_title)
    new_genes = [g for g in all_genes if g not in existing]

    print(f"         {len(existing):,} already in sheet → skipping")
    print(f"         {len(new_genes):,} remaining\n")

    if not new_genes:
        print("  ✅ All genes already processed — nothing to do.")
        return

    # Apply batch limit
    batch = new_genes[:batch_size]
    remaining_after = len(new_genes) - len(batch)
    print(f"         Processing batch of {len(batch):,} gene(s)")
    if remaining_after > 0:
        print(f"         {remaining_after:,} gene(s) will be processed in future runs\n")

    # ── Step 4: Generate & write one gene at a time ─────────────
    print(f"[STEP 4] Generating and uploading {len(batch)} gene(s) one by one...\n")
    added = 0

    # If learning schema from HTML, upload that gene's data first
    if html_path and (not schema_exists or relearn):
        example = schema.get("example_data", {})
        if example:
            example["_source"] = "extracted_from_html"
            gene_sym = example.get("gene_symbol", "").upper()
            if gene_sym and gene_sym not in existing:
                append_rows_to_sheet(service, spreadsheet_id, sheet_title, [example], fields)
                added += 1

    for i, gene in enumerate(batch, 1):
        overall = len(existing) + added + 1
        print(f"  [{i}/{len(batch)}] Generating {gene}  ({overall:,}/{len(all_genes):,} total)...")
        gene_data = generate_gene_info(gene, fields)
        gene_data["_source"] = "llm_generated"

        print(f"  [{i}/{len(batch)}] Uploading  {gene} → Google Sheets...", end=" ")
        append_rows_to_sheet(service, spreadsheet_id, sheet_title, [gene_data], fields)
        added += 1

        if i < len(batch):
            print(f"  Waiting 20s (rate limit)...")
            time.sleep(20)

    url = f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}"
    print(f"\n✅ Done! {added} gene(s) added this run.")
    print(f"   Progress: {len(existing) + added:,} / {len(all_genes):,} total")
    if remaining_after > 0:
        print(f"   Re-run the same command to process the next batch of up to {batch_size}.")
    print(f"   Sheet: {url}\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Gene Info Extraction Pipeline → Google Sheets")
    parser.add_argument("--html",    default=None,         help="GeneCards HTML file (only needed first time)")
    parser.add_argument("--genes",   default="data/genes.json", help="Excel (.xlsx) or JSON file with gene list")
    parser.add_argument("--batch",   type=int, default=100, help="Max genes to process per run (default: 100)")
    parser.add_argument("--relearn", action="store_true",  help="Force re-read HTML even if schema exists")
    args = parser.parse_args()

    run_pipeline(args.html, args.genes, args.batch, args.relearn)