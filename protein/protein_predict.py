"""
pipeline/protein_predict.py — Run PLAAC (prion-like domain prediction)
and metapredict (intrinsic disorder prediction) on confirmed
transcription regulators, using protein sequences already stored in the
'TR Protein Data' sheet tab.

See README for the full rationale (why sheet-sourced sequences instead
of re-fetching from NCBI, why metapredict instead of PONDR/RIDAO, why
PLAAC's CLI jar).

Usage:
    python pipeline/protein_predict.py                 # full run
    python pipeline/protein_predict.py --dry-run        # build FASTA + run predictors, don't write to sheet
    python pipeline/protein_predict.py --max-genes 20   # quick test on a subset
    python pipeline/protein_predict.py --write-only     # skip predictors, write existing outputs/protein_predictions.csv to sheet
"""

import os, sys, json, csv, argparse, subprocess

from lib import sheets_auth, sheets_helpers as sh

# ── Config ────────────────────────────────────────────────────────────────────

SOURCE_TAB = os.getenv("TR_PROTEIN_DATA_TAB", "TR Protein Data")
OUTPUT_TAB = "Protein Predictions"

FASTA_FILE     = "outputs/tr_proteins.fasta"
PLAAC_OUT_FILE = "outputs/plaac_output.tsv"
RESULTS_CSV    = "outputs/protein_predictions.csv"

PLAAC_JAR_PATH = os.getenv("PLAAC_JAR_PATH", "./tools/plaac.jar")
PLAAC_ALPHA = "1"  # S. cerevisiae background freqs (recommended unless scanning a whole proteome)

OUTPUT_HEADER = [
    "Gene Symbol", "Ensembl Protein ID", "UniProt Accession", "Protein Length",
    "PLAAC_LLR", "PLAAC_NLLR", "PLAAC_COREscore", "PLAAC_has_PrLD",
    "Metapredict_mean_disorder", "Metapredict_pct_disordered",
    "Metapredict_max_disorder", "Metapredict_has_IDR",
]


# ── Load gene + sequence data ──────────────────────────────────────────────────
def load_protein_data(token: str) -> list:
    print(f"Reading '{SOURCE_TAB}'...")
    rows = sh.sheets_get(token, SOURCE_TAB, "A:J")
    if not rows:
        print(f"ERROR: '{SOURCE_TAB}' appears empty.")
        sys.exit(1)

    header, *data_rows = rows
    try:
        sym_idx = header.index("Gene Name")
        ens_prot_idx = header.index("Ensembl Protein ID")
        uniprot_idx = header.index("UniProt Accession")
        seq_idx = header.index("Protein Sequence")
    except ValueError as e:
        print(f"ERROR: expected column not found in '{SOURCE_TAB}' header: {e}")
        print(f"  Header found: {header}")
        sys.exit(1)

    entries = []
    for r in data_rows:
        if len(r) <= seq_idx or not r[sym_idx].strip() or not r[seq_idx].strip():
            continue
        entries.append({
            "symbol": r[sym_idx].strip(),
            "ensembl_protein_id": r[ens_prot_idx].strip() if len(r) > ens_prot_idx else "",
            "uniprot": r[uniprot_idx].strip() if len(r) > uniprot_idx else "",
            "sequence": r[seq_idx].strip(),
        })

    print(f"  {len(entries):,} genes with sequences loaded")
    return entries


# ── PLAAC ─────────────────────────────────────────────────────────────────────
def run_plaac(fasta_path: str, out_path: str) -> bool:
    if not os.path.exists(PLAAC_JAR_PATH):
        print(f"  [WARN] {PLAAC_JAR_PATH} not found — skipping PLAAC. "
              f"Set PLAAC_JAR_PATH in .env to point at your plaac.jar")
        return False
    print(f"  Running PLAAC (alpha={PLAAC_ALPHA})...")
    with open(out_path, "w") as out_f:
        result = subprocess.run(
            ["java", "-jar", PLAAC_JAR_PATH, "-i", fasta_path, "-a", PLAAC_ALPHA],
            stdout=out_f, stderr=subprocess.PIPE, text=True
        )
    if result.returncode != 0:
        print(f"  [WARN] PLAAC exited with code {result.returncode}: {result.stderr[:500]}")
        return False
    return True


def parse_plaac_output(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        lines = [l for l in f if not l.startswith("##")]
    if not lines:
        return {}
    reader = csv.DictReader(lines, delimiter="\t")
    return {row["SEQid"]: row for row in reader if row.get("SEQid")}


# ── metapredict ───────────────────────────────────────────────────────────────
def run_metapredict(sequence: str) -> dict:
    import metapredict as meta
    if not sequence:
        return {}
    try:
        scores = meta.predict_disorder(sequence)
        n = len(scores)
        if n == 0:
            return {}
        return {
            "mean": sum(scores) / n,
            "max": max(scores),
            "pct_disordered": 100.0 * sum(1 for s in scores if s >= 0.5) / n,
        }
    except Exception as e:
        print(f"    [WARN] metapredict failed: {e}")
        return {}


# ── Main ──────────────────────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--max-genes", type=int, default=None)
    parser.add_argument("--write-only", action="store_true")
    args = parser.parse_args()

    os.makedirs("outputs", exist_ok=True)

    if args.write_only:
        if not os.path.exists(RESULTS_CSV):
            print(f"ERROR: {RESULTS_CSV} not found — nothing to write. Run without --write-only first.")
            sys.exit(1)
        print(f"--write-only: reading {RESULTS_CSV}...")
        with open(RESULTS_CSV, newline="") as f:
            reader = csv.reader(f)
            header = next(reader)
            out_rows = list(reader)
        print(f"  {len(out_rows):,} rows loaded")

        print("Authenticating...")
        token = sheets_auth.get_token()
        print(f"\nWriting {len(out_rows):,} rows to '{OUTPUT_TAB}'...")
        sh.ensure_tab(token, OUTPUT_TAB)
        sh.sheets_clear(token, OUTPUT_TAB)
        sh.sheets_append(token, OUTPUT_TAB, [header] + out_rows)
        print(f"  done — '{OUTPUT_TAB}' tab updated")
        return

    print("Authenticating...")
    token = sheets_auth.get_token()

    entries = load_protein_data(token)
    if args.max_genes:
        entries = entries[:args.max_genes]
        print(f"  --max-genes: limited to {len(entries)} genes")

    print(f"\nWriting combined FASTA to {FASTA_FILE} "
          f"(also usable for a manual RIDAO/PONDR cross-check)...")
    with open(FASTA_FILE, "w") as f:
        for e in entries:
            seq_id = f"{e['symbol']}|{e['ensembl_protein_id'] or e['uniprot'] or 'NA'}"
            e["seq_id"] = seq_id
            f.write(f">{seq_id}\n{e['sequence']}\n")
    print(f"  done — {len(entries):,} sequences written")

    print("\nRunning PLAAC...")
    plaac_ok = run_plaac(FASTA_FILE, PLAAC_OUT_FILE)
    plaac_scores = parse_plaac_output(PLAAC_OUT_FILE) if plaac_ok else {}
    print(f"  done — PLAAC scored {len(plaac_scores):,} sequences" if plaac_ok else "  PLAAC skipped")

    print(f"\nRunning metapredict on {len(entries):,} sequences...")
    for idx, e in enumerate(entries, 1):
        if idx % 100 == 0:
            print(f"  Predicted {idx}/{len(entries)}...")
        e["meta"] = run_metapredict(e["sequence"])
    print(f"  done — metapredict scored {len(entries):,} sequences")

    out_rows = []
    for e in sorted(entries, key=lambda x: x["symbol"]):
        plaac = plaac_scores.get(e["seq_id"], {})
        mp = e.get("meta", {})

        llr, nllr, core = plaac.get("LLR", ""), plaac.get("NLLR", ""), plaac.get("COREscore", "")
        has_prld = "YES" if (nllr and float(nllr) > 0) else ("NO" if nllr else "")

        mean_d, pct_d, max_d = mp.get("mean", ""), mp.get("pct_disordered", ""), mp.get("max", "")
        has_idr = "YES" if (pct_d != "" and pct_d >= 10) else ("NO" if pct_d != "" else "")

        out_rows.append([
            e["symbol"], e["ensembl_protein_id"], e["uniprot"], len(e["sequence"]),
            llr, nllr, core, has_prld,
            f"{mean_d:.4f}" if mean_d != "" else "",
            f"{pct_d:.2f}" if pct_d != "" else "",
            f"{max_d:.4f}" if max_d != "" else "",
            has_idr,
        ])

    with open(RESULTS_CSV, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(OUTPUT_HEADER)
        writer.writerows(out_rows)
    print(f"\n  done — results saved locally to {RESULTS_CSV}")

    if args.dry_run:
        print("\n-- DRY RUN — first 10 results --")
        print(f"{'Gene':<12} {'PLAAC NLLR':<12} {'%Disordered':<12} {'Has PrLD':<10} {'Has IDR'}")
        print("-" * 70)
        for r in out_rows[:10]:
            print(f"{r[0]:<12} {str(r[5]):<12} {str(r[9]):<12} {str(r[7]):<10} {r[11]}")
        print(f"\n  Total: {len(out_rows):,} rows would be written to '{OUTPUT_TAB}'")
        return

    print(f"\nWriting {len(out_rows):,} rows to '{OUTPUT_TAB}'...")
    sh.ensure_tab(token, OUTPUT_TAB)
    sh.sheets_clear(token, OUTPUT_TAB)
    sh.sheets_append(token, OUTPUT_TAB, [OUTPUT_HEADER] + out_rows)
    print(f"  done — '{OUTPUT_TAB}' tab updated")


if __name__ == "__main__":
    main()