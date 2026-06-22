# Strandex — Setup & Usage

Genomics pipeline: Ensembl GTF → Google Sheets + NCBI GEO search.

There are two independent tools in this repo:

- **`gencode_to_excel.py`** — standalone script, downloads GENCODE v47 and exports a local Excel file. No Google account needed.
- **`gencode_to_sheets.py` + `geo_search.py`** — full pipeline that writes to Google Sheets and searches NCBI GEO.

---

## Quick start — Excel export (no Google account needed)

If you just want a local Excel file of all GENCODE v47 genes, this is the only script you need.

### 1. Clone the repo

```bash
git clone https://github.com/your-username/strandex.git
cd strandex
```

### 2. Create a virtual environment

```bash
# Mac / Linux
python3 -m venv venv
source venv/bin/activate

# Windows
python -m venv venv
venv\Scripts\activate
```

### 3. Install dependencies

```bash
pip install openpyxl requests
```

### 4. Run

```bash
# Auto-downloads the GTF (~700 MB, one time only)
python gencode_to_excel.py

# Custom output filename
python gencode_to_excel.py --out my_gencode.xlsx

# If you already have the GTF locally
python gencode_to_excel.py --local gencode.v47.annotation.gtf.gz
```

If the script can't download automatically, get the file from [gencodegenes.org/human](https://www.gencodegenes.org/human/) → Release 47 → GTF → Comprehensive gene annotation (GRCh38), or directly:

```
https://ftp.ebi.ac.uk/pub/databases/gencode/Gencode_human/release_47/gencode.v47.annotation.gtf.gz
```

Save it as `gencode.v47.annotation.gtf.gz` and use the `--local` flag above.

### Output

`gencode_hg38.xlsx` with two sheets:
- **GENCODE v47 hg38** — all ~62,000 gene rows with columns: Gene Name · Ensembl Gene ID · Chromosome · Start · End · Strand · Gene Biotype · Source DB · Level · HGNC ID · Tag
- **Info** — source and column descriptions

### Estimated runtime

| Stage | Time |
|-------|------|
| Download (700 MB) | 5–15 min |
| Parsing | 2–4 min |
| Excel write | 1–2 min |
| **Total** | **~10–20 min** |

The GTF is cached locally — re-runs skip the download and take ~3–6 min.

---

## Full pipeline — Google Sheets + GEO search

The rest of this guide covers the Sheets-based pipeline (`gencode_to_sheets.py`, `split_sheets.py`, `geo_search.py`).

### Prerequisites

- Python 3.10+
- A Google account with access to Google Cloud Console
- A Google Spreadsheet you own or can edit

---

## 1. Clone the repo

```bash
git clone https://github.com/your-username/strandex.git
cd strandex
```

---

## 2. Install dependencies

```bash
pip install -r requirements.txt
```

---

## 3. Google Service Account

You need a service account to let the scripts read and write your Google Sheet.

1. Go to [console.cloud.google.com](https://console.cloud.google.com/)
2. Create or select a project
3. Enable **Google Sheets API** and **Google Drive API**
4. Navigate to **IAM & Admin → Service Accounts** → Create service account (any name)
5. Click the account → **Keys** tab → **Add Key → JSON** → Download the file
6. Save it as `credentials/service_account.json` inside the repo
7. Open your Google Sheet → **Share** → paste the service account email → give it **Editor** access

> The service account email looks like `name@project-id.iam.gserviceaccount.com` — it's in the downloaded JSON under `"client_email"`.

---

## 4. Configure `.env`

Create a `.env` file in the repo root:

```env
GOOGLE_SPREADSHEET_ID=your_spreadsheet_id_here
GOOGLE_SERVICE_ACCOUNT_JSON=./credentials/service_account.json

# Tab names (change only if you want different names in your sheet)
GOOGLE_SHEET_TAB=Gene Data
GENCODE_SHEET_TAB=Sheet2
CODING_SHEET_TAB=Coding Genes
NONCODING_SHEET_TAB=Non-Coding Genes
GEO_RESULTS_TAB=GEO Results
GEO_COMPARISON_TAB=GEO Comparison
GEO_MASTER_TAB=GEO Master
GENE_GSE_INDEX_TAB=Gene-GSE Index
GSE_GENE_INDEX_TAB=GSE-Gene Index

# Optional but recommended — triples NCBI rate limit from 3 to 10 req/s
NCBI_API_KEY=your_ncbi_key_here
```

**Finding your Spreadsheet ID:** it's the long string in the Google Sheets URL:
`https://docs.google.com/spreadsheets/d/`**`THIS_PART`**`/edit`

**Getting an NCBI API key (free):** [ncbi.nlm.nih.gov/account](https://www.ncbi.nlm.nih.gov/account/) → API Key Management.
Without it the pipeline still works, just slower (~3 min per 50 genes vs ~1 min).

---

## 5. Download the GTF file

```bash
wget https://ftp.ensembl.org/pub/release-113/gtf/homo_sapiens/Homo_sapiens.GRCh38.113.gtf.gz \
  -P data/
```

---

## Running the pipeline

Run the three steps in order. Each step builds on the previous one.

### Step 1 — Parse GTF → Sheet

Reads the GTF file and writes all ~78k genes to your sheet.
Safe to re-run — skips genes already present.

```bash
python gencode_to_sheets.py --local data/Homo_sapiens.GRCh38.113.gtf.gz
```

---

### Step 2 — Split into Coding / Non-Coding tabs

Splits the gene data into two tabs, grouped and sorted by biotype.

```bash
# Preview what will be written (no changes made)
python split_sheets.py --dry-run

# Write to sheet
python split_sheets.py
```

---

### Step 3 — Search NCBI GEO

Searches GEO for each gene and writes results to the `GEO Results` and `GEO Comparison` tabs.
Only pure *Homo sapiens* datasets are kept — multi-organism entries are excluded.

```bash
# Search coding genes, 50 at a time (auto-resumes from where you left off)
python geo_search.py --batch 50

# Search non-coding genes instead
python geo_search.py --batch 50 --source noncoding

# Search specific genes directly (skips batch/progress tracking)
python geo_search.py --genes TP53 BRCA1 EGFR

# Reset progress and start over for a source
python geo_search.py --reset --source coding
python geo_search.py --reset --source noncoding
```

Progress is saved automatically to `progress.json` after each batch.
Genes already in `GEO Results` are skipped on subsequent runs.

---

## Output tabs

| Tab | Contents |
|-----|----------|
| `Coding Genes` | ~42k protein-coding and related genes |
| `Non-Coding Genes` | ~36k non-coding genes |
| `GEO Results` | One row per GSE dataset per gene |
| `GEO Comparison` | Shared and gene-specific studies, grouped by experiment type |
| `GEO Master` | Aggregated master index |
| `Gene-GSE Index` | Gene → GSE accessions lookup |
| `GSE-Gene Index` | GSE accession → genes lookup |

---

## Estimated runtime (Step 3)

| | Rate | 50 genes |
|-|------|----------|
| No NCBI key | 3 req/s | ~3 min |
| With NCBI key | 10 req/s | ~1 min |

For all ~42k coding genes with an API key and `--batch 500`: roughly **14 hours** spread across multiple runs.