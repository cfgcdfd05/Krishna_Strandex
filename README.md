# Strandex 🧬

Genomics data pipeline — Ensembl GTF → Google Sheets, with NCBI GEO search,
transcription-regulator classification, and protein disorder/prion-domain
prediction.

---

## What it does

1. **`gene_catalog/gencode_to_sheets.py`** — Parses Ensembl GRCh38 GTF and writes ~78k genes to Sheet2
2. **`gene_catalog/split_sheets.py`** — Splits Sheet2 into `Coding Genes` and `Non-Coding Genes` tabs, sorted by biotype
3. **`geo/geo_search.py`** — Reads genes from either tab, searches NCBI GEO, writes results to `GEO Results` and `GEO Comparison` tabs
4. **`geo/geo_index.py`** — Alternative, GEO-first pipeline: fetches all GSE datasets and builds a searchable gene↔GSE index (`GEO Master`, `Gene-GSE Index`, `GSE-Gene Index` tabs)
5. **`tr_classification/tr_filter.py`** — Classifies all coding genes with Groq's LLM (llama-3.3-70b) plus NCBI Gene verification, identifying confirmed transcription regulators, written to the `Transcription Regulators` tab
6. **`protein/protein_enrich.py`** — Fetches Ensembl/UniProt protein-level data (sequence, domains, UniProt accession) for confirmed transcription regulators, written to the `TR Protein Data` tab
7. **`protein/protein_predict.py`** — Runs PLAAC (prion-like domain prediction) and metapredict (intrinsic disorder prediction) on those protein sequences, written to the `Protein Predictions` tab
8. **`gene_card/gene_pipeline.py`** — Separate GeneCards-based enrichment pipeline (learns a field schema from a GeneCards HTML page, then fills it in per-gene via Groq)

---

## Project structure

```
strandex/
├── lib/                          ← shared helpers, used by every script below
│   ├── sheets_auth.py            ← Google service-account auth (get_token / get_service)
│   ├── sheets_helpers.py         ← Sheets HTTP helpers (a1_range, get/append/clear/update, ensure_tab)
│   └── ncbi_client.py            ← NCBI eutils client (esearch/esummary, retry + rate limit)
│
├── gene_catalog/                 ← core gene list: GTF → Sheet2 → Coding / Non-Coding
│   ├── gencode_to_sheets.py      ← Step 1
│   └── split_sheets.py           ← Step 2
│
├── geo/                          ← everything NCBI GEO related
│   ├── geo_search.py             ← gene-first GEO search (Step 3)
│   └── geo_index.py              ← GEO-first index pipeline (Step 4, alternative/complementary)
│
├── tr_classification/            ← transcription regulator identification
│   └── tr_filter.py              ← Step 5
│
├── protein/                      ← protein-level annotation + prediction
│   ├── protein_enrich.py         ← Step 6: Ensembl/UniProt → 'TR Protein Data' tab
│   └── protein_predict.py        ← Step 7: PLAAC + metapredict → 'Protein Predictions' tab
│
├── gene_card/                    ← separate GeneCards/Groq enrichment pipeline
│   └── gene_pipeline.py
│
├── maintainence/                 ← sheet upkeep, not part of the main pipeline
│   ├── sheet_info.py             ← read-only: per-tab record counts
│   ├── sheet_cell_audit.py       ← read-only: per-tab grid size vs the 10M cell limit
│   └── shrink_sheet.py           ← trims grid padding to free cell budget
│
├── tools/
│   └── plaac.jar                 ← prebuilt PLAAC CLI tool (MIT license, github.com/whitehead/plaac)
│
├── workflows/
│   └── n8n_gene_workflow.json    ← n8n automation config (not part of the Python pipeline)
│
├── state/                        ← auto-generated checkpoint/cache files (see table below)
├── outputs/                      ← auto-generated deliverables (fasta, csv, tsv)
├── data/                         ← manual/reference inputs (GTF, GeneCards schema/HTML)
├── credentials/
│   └── service_account.json      ← Google service account key (never commit)
├── requirements.txt
├── .env                          ← secrets and config (never commit)
└── .gitignore
```

> Every script imports from `lib/`, so they must be run as modules from the
> project root (see "Running scripts" below) — not invoked directly as
> `python gene_catalog\split_sheets.py`, or the `lib` import will fail.

---

## Running scripts

Because of the `lib/` shared package, run everything with Python's `-m`
module flag from the project root, using dots instead of slashes/backslashes:

```bash
python -m gene_catalog.gencode_to_sheets --local data/Homo_sapiens.GRCh38.113.gtf.gz
python -m gene_catalog.split_sheets --dry-run
python -m geo.geo_search --batch 50
python -m tr_classification.tr_filter --dry-run
python -m protein.protein_enrich --dry-run
python -m protein.protein_predict --dry-run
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

### 2. NCBI API Key + Email

- Free key at [ncbi.nlm.nih.gov/account](https://www.ncbi.nlm.nih.gov/account/) → API Key Management
- Triples rate limit: 3 req/s → 10 req/s
- Add to `.env` as `NCBI_API_KEY=your_key`
- NCBI's Entrez API (used by `tr_filter.py`, `protein_enrich.py`, and `geo_index.py`)
  also requires a contact email — add `NCBI_EMAIL=your_real_email@example.com` to `.env`

### 3. Groq API Key (for `tr_filter.py` and `gene_pipeline.py`)

- Free at [console.groq.com](https://console.groq.com/) → API Keys
- Add to `.env` as `GROQ_API_KEY=gsk_your_key_here`

### 4. Java + PLAAC (for `protein_predict.py`)

- Requires a Java runtime (JRE 11+). Check with `java -version`.
- `plaac.jar` is included in this repo at `tools/plaac.jar`, prebuilt from the
  official source at [github.com/whitehead/plaac](https://github.com/whitehead/plaac)
  (MIT license). No need to rebuild it yourself — point `PLAAC_JAR_PATH` in
  `.env` at it (default: `./tools/plaac.jar`).

### 5. metapredict (for `protein_predict.py`, disorder prediction)

PONDR itself has no public API, and its practical bulk-access tool (RIDAO)
requires a logged-in web account, so it can't be automated. metapredict is
used instead — a peer-reviewed, actively maintained disorder predictor with
comparable accuracy to PONDR-FIT.

```bash
pip install metapredict==2.65.1 --break-system-packages
```

> **Windows note:** `pip install metapredict` (latest, 3.0.x) fails on Windows
> with `WinError 123` because the package's test fixtures include filenames
> containing `|`, which Windows can't represent. Pin to `2.65.1` instead,
> which predates those test files and installs cleanly. It's still a fully
> peer-reviewed, citable version of the tool (the "V2-FF" release).

### 6. Configure `.env`

```env
GROQ_API_KEY=gsk_your_key_here
GOOGLE_SPREADSHEET_ID=your_spreadsheet_id
GOOGLE_SHEET_TAB=Gene Data
GOOGLE_SERVICE_ACCOUNT_JSON=./credentials/service_account.json

# GTF sheet tab
GENCODE_SHEET_TAB=Sheet2

# Split sheet tabs
CODING_SHEET_TAB=Coding-Genes
NONCODING_SHEET_TAB=Non-Coding Genes

# GEO output tabs
GEO_RESULTS_TAB=GEO Results
GEO_COMPARISON_TAB=GEO Comparison
GEO_MASTER_TAB=GEO Master
GENE_GSE_INDEX_TAB=Gene-GSE Index
GSE_GENE_INDEX_TAB=GSE-Gene Index

# NCBI
NCBI_API_KEY=your_key_here
NCBI_EMAIL=your_real_email@example.com

# Protein prediction
TR_PROTEIN_DATA_TAB=TR Protein Data
PLAAC_JAR_PATH=./tools/plaac.jar
```

### 7. Install dependencies

```bash
pip install -r requirements.txt
pip install metapredict==2.65.1 --break-system-packages   # see note above re: Windows
```

### 8. Download GTF file

```bash
# From Ensembl FTP (GRCh38 release 113):
wget https://ftp.ensembl.org/pub/release-113/gtf/homo_sapiens/Homo_sapiens.GRCh38.113.gtf.gz \
  -P data/
```

---

## Pipeline — step by step

### Step 1 — Parse GTF → Sheet2

```bash
python -m gene_catalog.gencode_to_sheets --local data/Homo_sapiens.GRCh38.113.gtf.gz
```

**Sheet2 schema:**

| Gene Name | Ensembl Gene ID | Chromosome | Start | End | Strand | Gene Biotype | Source DB | Version |
|-----------|----------------|------------|-------|-----|--------|-------------|-----------|---------|

---

### Step 2 — Split into Coding / Non-Coding tabs

```bash
python -m gene_catalog.split_sheets --dry-run   # preview
python -m gene_catalog.split_sheets             # write
```

---

### Step 3 — GEO Search (gene-first)

```bash
python -m geo.geo_search --batch 50
python -m geo.geo_search --batch 50 --source noncoding
python -m geo.geo_search --genes TP53 BRCA1 EGFR
python -m geo.geo_search --reset --source coding
```

### Step 4 — GEO Index (GEO-first, alternative/complementary)

Resumable, run stages independently:

```bash
python -m geo.geo_index --step fetch-ids
python -m geo.geo_index --step fetch-meta --batch 1000
python -m geo.geo_index --step fetch-abstracts --batch 500
python -m geo.geo_index --step build-index
python -m geo.geo_index --step sort-master
```

---

### Step 5 — Transcription Regulator Classification

Classifies all coding genes using Groq's LLM, then verifies each flagged
candidate against NCBI Gene descriptions before confirming it as a
transcription regulator.

```bash
python -m tr_classification.tr_filter                # full run (Groq classification + NCBI verify)
python -m tr_classification.tr_filter --dry-run       # print matches, don't write to sheet
python -m tr_classification.tr_filter --groq-only     # run Groq pass only, cache results, stop
python -m tr_classification.tr_filter --resume        # skip Groq (load cache), go straight to NCBI verify
python -m tr_classification.tr_filter --write-failed  # retry a failed sheet write from the saved payload
```

**Transcription Regulators tab schema:**

| Gene Name | Ensembl Gene ID | Chromosome | Start | End | Strand | Gene Biotype | Source DB | Version | NCBI Gene ID | NCBI Description | Groq Reasoning |
|-----------|-----------------|------------|-------|-----|--------|---------------|-----------|---------|--------------|-------------------|------------------|

Progress is checkpointed to `state/groq_progress.json` (Groq batch position)
and `state/ncbi_confirmed.json` (NCBI verification position) so interrupted
runs can resume without re-querying genes already processed.

---

### Step 6 — Protein Enrichment

Fetches canonical transcript/protein IDs, UniProt accession, protein
sequence, and domain annotation (Pfam, InterPro, DNA-binding keywords) for
each confirmed transcription regulator.

```bash
python -m protein.protein_enrich              # full run
python -m protein.protein_enrich --dry-run    # print first 10 rows, don't write
python -m protein.protein_enrich --resume     # skip already-done genes (checkpoint file)
```

Writes the `TR Protein Data` tab, which Step 7 reads from.

---

### Step 7 — Protein Disorder & Prion-Domain Prediction

Reads gene + protein sequence data from the `TR Protein Data` tab (populated
by Step 6) and runs two predictors on every sequence:

- **PLAAC** — scores prion-like domains (LLR, NLLR, core domain score)
- **metapredict** — scores intrinsic disorder (mean/max disorder, % disordered)

```bash
python -m protein.protein_predict                  # full run
python -m protein.protein_predict --dry-run         # build FASTA + run predictors, don't write to sheet
python -m protein.protein_predict --max-genes 20    # quick test on a subset
python -m protein.protein_predict --write-only      # skip predictors, write existing outputs/protein_predictions.csv to the sheet
```

**Protein Predictions tab schema:**

| Gene Symbol | Ensembl Protein ID | UniProt Accession | Protein Length | PLAAC_LLR | PLAAC_NLLR | PLAAC_COREscore | PLAAC_has_PrLD | Metapredict_mean_disorder | Metapredict_pct_disordered | Metapredict_max_disorder | Metapredict_has_IDR |
|---|---|---|---|---|---|---|---|---|---|---|---|

A combined FASTA (`outputs/tr_proteins.fasta`) is also written on every run,
usable for a manual cross-check against PONDR via [RIDAO](https://ridao.app)
if desired (RIDAO requires a free account; not automatable from a script).

---

### Optional — GeneCards Enrichment

A separate, schema-driven pipeline: learns a field schema from a GeneCards
HTML page once, then fills it in per-gene via Groq.

```bash
python -m gene_card.gene_pipeline --html data/BRCA1.html --genes data/genes.json   # first run, learns schema
python -m gene_card.gene_pipeline --genes data/genes.json --batch 100               # subsequent runs
```

---

## Sheet cell-budget maintenance

Google Sheets caps every spreadsheet at **10,000,000 cells total**, across
all tabs combined (grid size, not just rows with data). As more tabs get
added, this can be hit unexpectedly on a write that otherwise looks fine.

```bash
python -m maintainence.sheet_cell_audit    # read-only: shows every tab's grid size vs the 10M limit
python -m maintainence.sheet_info          # read-only: per-tab record (row) counts
python -m maintainence.shrink_sheet        # trims each target tab's grid to used rows + 500 buffer rows
```

`shrink_sheet.py` only changes grid dimensions (metadata), never touches
actual data.

---

## Progress tracking

Each pipeline stage checkpoints its own progress file under `state/`, so
interrupted runs resume without redoing completed work:

| File | Stage |
|---|---|
| `state/progress.json` | `geo_search.py` |
| `state/index_progress.json` | `geo_index.py` |
| `state/groq_progress.json`, `state/groq_flagged.json` | `tr_filter.py` (Groq pass) |
| `state/ncbi_confirmed.json` | `tr_filter.py` (NCBI verification pass) |
| `state/protein_seq_cache.json` | `protein_enrich.py` / `protein_predict.py` |
| `state/failed_sheet_write.json` | any script, only created if a sheet write fails (auto-deleted on next successful write) |

---

## Rate limits

| Scenario | Rate | 50 genes ≈ |
|----------|------|------------|
| No NCBI API key | 3 req/s | ~3 min |
| With NCBI API key | 10 req/s | ~1 min |

For 42k coding genes at 10 req/s with `--batch 500`: ~14 hours total across runs.

Groq free tier: ~30 req/min (`tr_filter.py` uses a 2s delay between batches of 50 genes).

---

## .gitignore

```
.env
credentials/
data/
state/
outputs/
__pycache__/
*.pyc
```

---

## Gene counts (GRCh38.113)

| Tab | Genes |
|-----|-------|
| Sheet2 (all) | 78,932 |
| Coding-Genes | 42,814 |
| Non-Coding Genes | 35,879 |
| Transcription Regulators | 750 |

Top biotypes in `Coding-Genes`: `protein_coding` (19,474) · `processed_pseudogene` (6,421) · `lncRNA` (5,907)

Top biotypes in `Non-Coding Genes`: `lncRNA` (29,161) · `TEC` (998) · `processed_pseudogene` (3,069)