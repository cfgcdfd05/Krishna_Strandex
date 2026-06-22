# Strandex 🧬

Genomics data pipeline — Ensembl GTF → Google Sheets, with NCBI GEO search and gene classification.

---

## What it does

1. **`gencode_to_sheets.py`** — Parses Ensembl GRCh38 GTF and writes ~78k genes to Sheet2
2. **`split_sheets.py`** — Splits Sheet2 into `Coding Genes` and `Non-Coding Genes` tabs, sorted by biotype
3. **`geo_search.py`** — Reads genes from either tab, searches NCBI GEO, writes results to `GEO Results` and `GEO Comparison` tabs

---

## Project structure

```
strandex/
├── gencode_to_sheets.py      ← Step 1: GTF → Sheet2
├── split_sheets.py           ← Step 2: Sheet2 → Coding / Non-Coding tabs
├── geo_search.py             ← Step 3: GEO search per gene
├── requirements.txt
├── .env                      ← secrets and config (never commit)
├── .gitignore
├── progress.json             ← auto-generated, tracks GEO search progress
├── data/
│   └── Homo_sapiens.GRCh38.113.gtf.gz   ← download manually (see below)
└── credentials/
    └── service_account.json  ← Google service account key (never commit)
```

---

## One-time setup

### 1. Google Service Account

1. Go to [Google Cloud Console](https://console.cloud.google.com/)
2. Create or select a project
3. Enable **Google Sheets API** and **Google Drive API**
4. Go to **IAM & Admin → Service Accounts** → Create service account
5. Click the account → **Keys** → Add Key → JSON → Download
6. Save as `credentials/service_account.json`
7. Open your Google Sheet → Share → paste the service account email → Editor

### 2. NCBI API Key (optional but recommended)

- Free at [ncbi.nlm.nih.gov/account](https://www.ncbi.nlm.nih.gov/account/) → API Key Management
- Triples rate limit: 3 req/s → 10 req/s
- Add to `.env` as `NCBI_API_KEY=your_key`

### 3. Configure `.env`

```env
GROQ_API_KEY=gsk_your_key_here
GOOGLE_SPREADSHEET_ID=your_spreadsheet_id
GOOGLE_SHEET_TAB=Gene Data
GOOGLE_SERVICE_ACCOUNT_JSON=./credentials/service_account.json

# GTF sheet tab
GENCODE_SHEET_TAB=Sheet2

# Split sheet tabs
CODING_SHEET_TAB=Coding Genes
NONCODING_SHEET_TAB=Non-Coding Genes

# GEO output tabs
GEO_RESULTS_TAB=GEO Results
GEO_COMPARISON_TAB=GEO Comparison
GEO_MASTER_TAB=GEO Master
GENE_GSE_INDEX_TAB=Gene-GSE Index
GSE_GENE_INDEX_TAB=GSE-Gene Index

# NCBI (optional)
NCBI_API_KEY=your_key_here
```

### 4. Install dependencies

```bash
pip install -r requirements.txt
```

### 5. Download GTF file

```bash
# From Ensembl FTP (GRCh38 release 113):
wget https://ftp.ensembl.org/pub/release-113/gtf/homo_sapiens/Homo_sapiens.GRCh38.113.gtf.gz \
  -P data/
```

---

## Pipeline — step by step

### Step 1 — Parse GTF → Sheet2

Parses the Ensembl GTF and writes all ~78k gene rows to Sheet2.
Skips duplicates on re-runs (checks Ensembl Gene ID in col B).

```bash
python gencode_to_sheets.py --local data/Homo_sapiens.GRCh38.113.gtf.gz
```

**Sheet2 schema:**

| Gene Name | Ensembl Gene ID | Chromosome | Start | End | Strand | Gene Biotype | Source DB | Version |
|-----------|----------------|------------|-------|-----|--------|-------------|-----------|---------|

---

### Step 2 — Split into Coding / Non-Coding tabs

Reads Sheet2 and splits into two tabs sorted by Gene Biotype.
Biotype groups are visually separated with labelled divider rows.

```bash
# Preview counts without writing
python split_sheets.py --dry-run

# Write to sheets
python split_sheets.py
```

**Split logic:**
- `Coding Genes` — rows where Gene Name (col A) is filled
- `Non-Coding Genes` — rows where Gene Name (col A) is empty

**Biotype order (within each tab):**
`protein_coding` → `lncRNA` → `processed_pseudogene` → `unprocessed_pseudogene` → ... → remaining alphabetically

---

### Step 3 — GEO Search

Reads gene names from the `Coding Genes` or `Non-Coding Genes` tab,
searches NCBI GEO (Homo sapiens filter), and writes results to two tabs.

```bash
# Search coding genes in batches (auto-resumes from last position)
python geo_search.py --batch 50

# Search non-coding genes
python geo_search.py --batch 50 --source noncoding

# Search specific genes directly
python geo_search.py --genes TP53 BRCA1 EGFR

# Reset progress for a source and start over
python geo_search.py --reset --source coding
python geo_search.py --reset --source noncoding
```

**GEO Results tab schema:**

| Gene | GSE Accession | Title | Experiment Type | Organism | Summary | Publication Date | N Samples |
|------|--------------|-------|----------------|----------|---------|-----------------|-----------|

**GEO Comparison tab** — auto-generated whenever 2+ genes are searched. Results are divided into two sections, each grouped by experiment type:

- **Shared studies** — GSE datasets appearing across multiple genes (sorted by overlap count)
- **Gene-specific studies** — datasets unique to one gene

Within each section, studies are grouped under labelled headings:

| Group | Experiment types included |
|-------|--------------------------|
| Methylation Profiling | Methylation profiling by array, genome tiling array, or high throughput sequencing |
| Non-Coding RNA Profiling | Non-coding RNA profiling by array or high throughput sequencing |
| Expression Profiling | Expression profiling by array, HTS, genome tiling array, SAGE, or RT-PCR |
| Genome Profiling | Genome binding/occupancy and variation profiling (array, HTS, SNP array) |
| Other / Mixed | Anything not matched above |

Within each group, studies are sorted by publication date (newest first).

**Organism filter** — only pure *Homo sapiens* entries are kept. Multi-organism datasets (e.g. `Homo sapiens; Mus musculus`) are excluded.

---

## Progress tracking

`geo_search.py` saves progress to `progress.json` after each batch.
Each source (`coding`, `noncoding`) is tracked independently.

```json
{
  "coding": {
    "next_idx": 150,
    "total_genes": 150,
    "total_studies": 1842,
    "last_run": "2026-06-04 14:23:11"
  },
  "noncoding": {
    "next_idx": 50,
    "total_genes": 50,
    "total_studies": 203,
    "last_run": "2026-06-04 15:10:44"
  }
}
```

Genes already present in `GEO Results` are automatically skipped (deduplication).

---

## Rate limits

| Scenario | Rate | 50 genes ≈ |
|----------|------|------------|
| No NCBI API key | 3 req/s | ~3 min |
| With NCBI API key | 10 req/s | ~1 min |

For 42k coding genes at 10 req/s with `--batch 500`: ~14 hours total across runs.

---

## .gitignore

```
.env
credentials/
data/
progress.json
__pycache__/
*.pyc
```

---

## Gene counts (GRCh38.113)

| Tab | Genes |
|-----|-------|
| Sheet2 (all) | 78,932 |
| Coding Genes | 42,745 |
| Non-Coding Genes | 36,187 |

Top biotypes in `Coding Genes`: `protein_coding` (19,474) · `processed_pseudogene` (6,421) · `lncRNA` (5,907)

Top biotypes in `Non-Coding Genes`: `lncRNA` (29,161) · `TEC` (998) · `processed_pseudogene` (3,069)