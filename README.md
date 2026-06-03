# Gene Info Extraction Pipeline

Groq + Llama 3.3 70B → Google Sheets, containerised with Docker.

---

## What it does

1. **(Once)** Feed a GeneCards HTML page → LLM extracts structure → saves `genecards_schema.json`
2. **(Every run)** Reads `genes.json` → LLM generates gene data for each gene → appends to Google Sheet
3. **Skips duplicates** — genes already present in the sheet are never re-fetched

---

## Project structure

```
gene_pipeline/
├── gene_pipeline.py          ← main script
├── requirements.txt
├── Dockerfile
├── docker-compose.yml
├── .env.example              ← copy to .env and fill in
├── data/
│   ├── genes.json            ← your gene list (edit this)
│   ├── BRCA1.html            ← downloaded GeneCards page (first run only)
│   └── genecards_schema.json ← auto-generated, reused forever
└── credentials/
    └── service_account.json  ← Google service account key (never commit this)
```

---

## One-time setup

### 1. Groq API key

1. Go to https://console.groq.com → API Keys → Create key (`gsk_...`)
2. Add to `.env`: `GROQ_API_KEY=gsk_your_key_here`

### 2. Google Service Account

1. Go to [Google Cloud Console](https://console.cloud.google.com/)
2. Create a project (or use existing)
3. Enable **Google Sheets API** and **Google Drive API**
4. Go to **IAM & Admin → Service Accounts** → Create service account
5. Click the account → **Keys** → Add Key → JSON → Download
6. Save the file as `credentials/service_account.json`
7. Note the service account email (looks like `name@project.iam.gserviceaccount.com`)

### 3. Share your Google Sheet with the service account

- If you have an **existing sheet**: open it → Share → paste the service account email → Editor
- If starting fresh: leave `GOOGLE_SPREADSHEET_ID` blank; the script creates a new sheet automatically

### 4. Configure `.env`

```bash
cp .env.example .env
# Edit .env with your actual keys
```

```env
GROQ_API_KEY=gsk_your_key_here
GOOGLE_SPREADSHEET_ID=           # leave blank to auto-create, or paste your sheet ID
GOOGLE_SHEET_TAB=Gene Data
GOOGLE_SERVICE_ACCOUNT_JSON=./credentials/service_account.json
```

---

## genes.json format

Simple array (recommended):
```json
["TP53", "EGFR", "MYC", "PTEN", "KRAS"]
```

Object format also works:
```json
{"genes": ["TP53", "EGFR", "MYC"]}
```

---

## Running locally (without Docker)

```bash
pip install -r requirements.txt

# First time — learn schema from HTML:
python gene_pipeline.py --html data/BRCA1.html --genes data/genes.json

# All future runs:
python gene_pipeline.py --genes data/genes.json

# Force re-learn schema from a different HTML:
python gene_pipeline.py --html data/EGFR.html --relearn --genes data/genes.json
```

---

## Running with Docker

### Build the image

```bash
docker build -t gene-pipeline .
```

### First run (learns schema from HTML)

```bash
docker run --rm \
  --env-file .env \
  -v $(pwd)/data:/app/data \
  -v $(pwd)/credentials:/app/credentials \
  gene-pipeline \
  --html /app/data/BRCA1.html --genes /app/data/genes.json
```

### All future runs

```bash
docker run --rm \
  --env-file .env \
  -v $(pwd)/data:/app/data \
  -v $(pwd)/credentials:/app/credentials \
  gene-pipeline
```

### Using Docker Compose (easier)

```bash
# Normal run
docker compose up

# First-time schema learning
docker compose run gene-pipeline --html /app/data/BRCA1.html --genes /app/data/genes.json
```

---

## Automating with cron

To run daily and pick up new genes added to `genes.json`:

```bash
# Add to crontab (crontab -e):
0 8 * * * cd /path/to/gene_pipeline && docker compose up >> /var/log/gene_pipeline.log 2>&1
```

---

## CLI arguments

| Argument    | Default        | Description |
|-------------|----------------|-------------|
| `--html`    | None           | GeneCards HTML file (first run only) |
| `--genes`   | `genes.json`   | Path to JSON file with gene list |
| `--relearn` | False          | Force re-read HTML even if schema exists |

---

## Rate limits (Groq free tier)

- 14,400 requests/day, 6,000 tokens/minute
- Script waits **15 seconds between genes** to stay within limits
- For large batches (1000+ genes): run across multiple days, or upgrade to Groq Dev tier

---

## How the Google Sheets integration works

| Situation | Behaviour |
|-----------|-----------|
| `GOOGLE_SPREADSHEET_ID` is blank | Creates a new spreadsheet, prints the ID — save it to `.env` |
| Sheet already has a header row | Skips writing headers, appends rows only |
| Gene already exists in column A | Skipped (no duplicate rows) |
| New gene | LLM generates data, row appended |

The header row is auto-formatted (bold white text on blue background, frozen).

---

## n8n integration

1. Use an **Execute Command** node: `docker compose -f /path/to/docker-compose.yml up`
2. Trigger: File upload / Schedule / Webhook
3. The schema is already saved; n8n never touches HTML