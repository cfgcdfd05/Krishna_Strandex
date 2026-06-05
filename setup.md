# GENCODE hg38 → Excel  |  Setup & Run Guide

## What this script does
Downloads the full GENCODE v47 annotation database (hg38 / GRCh38),
extracts all ~62,000 gene-level rows, and saves a formatted Excel file.

Output columns:
  Gene Name | Ensembl Gene ID | Chromosome | Start | End |
  Strand | Gene Biotype | Source DB | Level | HGNC ID | Tag

---

## 1. One-time setup

### Create and activate a virtual environment

# On Mac/Linux:
python3 -m venv venv
source venv/bin/activate

# On Windows:
python -m venv venv
venv\Scripts\activate

### Install dependencies
pip install openpyxl requests

---

## 2. Run the script

### Normal run (auto-downloads GTF, ~700MB, one time only):
python gencode_to_excel.py

### Custom output filename:
python gencode_to_excel.py --out my_gencode.xlsx

### If you already downloaded the GTF manually:
python gencode_to_excel.py --local gencode.v47.annotation.gtf.gz

---

## 3. Manual download (optional)
If the script can't download automatically, get the file from:
https://www.gencodegenes.org/human/
→ Release 47 → GTF → Comprehensive gene annotation (GRCh38)

Or direct link:
https://ftp.ebi.ac.uk/pub/databases/gencode/Gencode_human/release_47/gencode.v47.annotation.gtf.gz

Save it as: gencode.v47.annotation.gtf.gz
Then run:  python gencode_to_excel.py --local gencode.v47.annotation.gtf.gz

---

## 4. Expected runtime
- Download:  5–15 min  (700 MB file, depends on internet speed)
- Parsing:   2–4 min
- Excel write: 1–2 min
- Total:     ~10–20 min

The GTF is saved locally so re-runs are instant (parsing only).

---

## 5. Output file
gencode_hg38.xlsx
  Sheet 1: "GENCODE v47 hg38"  — all ~62,000 gene rows
  Sheet 2: "Info"              — source, column descriptions

---

## Files needed
  gencode_to_excel.py   ← the script
  venv/                 ← your virtual environment (created above)