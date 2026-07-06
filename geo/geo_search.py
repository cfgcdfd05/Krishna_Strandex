"""
pipeline/03_geo_search.py
===========================
Reads gene names from Coding Genes (or Non-Coding Genes) tab, searches
NCBI GEO, writes results to "GEO Results" (appends, skips already-
searched genes) and "GEO Comparison" (auto, when 2+ genes).

Usage:
  python pipeline/03_geo_search.py --batch 50
  python pipeline/03_geo_search.py --batch 50 --source noncoding
  python pipeline/03_geo_search.py --genes TP53 BRCA1
  python pipeline/03_geo_search.py --reset
"""

import argparse
import json
import os
import sys
import time
from collections import defaultdict

from lib import sheets_auth, sheets_helpers as sh, ncbi_client as ncbi

# ── Config ───────────────────────────────────────────────────────────────────

CODING_TAB    = os.environ.get("CODING_SHEET_TAB",    "Coding Genes")
NONCODING_TAB = os.environ.get("NONCODING_SHEET_TAB", "Non-Coding Genes")
GEO_TAB       = os.environ.get("GEO_RESULTS_TAB",     "GEO Results")
COMP_TAB      = os.environ.get("GEO_COMPARISON_TAB",  "GEO Comparison")
PROGRESS_FILE = "state/progress.json"

GEO_HEADER  = ["Gene", "GSE Accession", "Title", "Experiment Type",
               "Organism", "Summary", "Publication Date", "N Samples"]
COMP_HEADER = ["GSE Accession", "Title", "Shared by Genes", "Experiment Type", "Date"]

EXP_TYPE_GROUPS = {
    "methylation":   ["Methylation profiling by array",
                       "Methylation profiling by genome tiling array",
                       "Methylation profiling by high throughput sequencing"],
    "noncoding_rna": ["Non-coding RNA profiling by array",
                       "Non-coding RNA profiling by high throughput sequencing"],
    "expression":    ["Expression profiling by array",
                       "Expression profiling by high throughput sequencing",
                       "Expression profiling by genome tiling array",
                       "Expression profiling by SAGE",
                       "Expression profiling by RT-PCR"],
    "genome":        ["Genome binding/occupancy profiling by high throughput sequencing",
                       "Genome binding/occupancy profiling by genome tiling array",
                       "Genome variation profiling by array",
                       "Genome variation profiling by high throughput sequencing",
                       "Genome variation profiling by SNP array"],
    "other": [],
}


def classify_exp_type(exp_type: str) -> str:
    for group, types in EXP_TYPE_GROUPS.items():
        if exp_type in types:
            return group
    return "other"


# ── Gene name reading ─────────────────────────────────────────────────────────
def get_already_searched(token: str) -> set:
    try:
        rows = sh.sheets_get(token, GEO_TAB, "A:A")
        return {r[0].strip() for r in rows[1:] if r and r[0].strip()}
    except Exception:
        return set()


def read_gene_names(token: str, tab: str, start_idx: int, batch: int) -> list:
    rows = sh.sheets_get(token, tab, "A:A")
    data = [r[0].strip() for r in rows[1:]
            if r and r[0].strip() and not r[0].strip().startswith("--")]
    return data[start_idx: start_idx + batch]


# ── NCBI GEO ──────────────────────────────────────────────────────────────────
def search_geo(gene: str) -> list:
    """Search NCBI GEO for a gene, restricted to Homo sapiens only."""
    return ncbi.esearch("gds", ncbi.gene_search_term(gene), retmax=50)


def fetch_summaries(uids: list) -> list:
    """Fetch GEO summaries for UIDs, keeping only pure Homo sapiens entries."""
    if not uids:
        return []
    result = ncbi.esummary("gds", uids)
    return [
        {
            "accession":       item.get("accession", ""),
            "title":           item.get("title", ""),
            "experiment_type": item.get("gdstype", ""),
            "organism":        item.get("taxon", ""),
            "summary":         item.get("summary", "")[:500],
            "pub_date":        item.get("pdat", ""),
            "n_samples":       item.get("n_samples", ""),
        }
        for uid in result.get("uids", [])
        for item in [result.get(uid, {})]
        if item.get("accession", "").startswith("GSE")
        # Exact match only — rejects multi-organism entries like
        # "Homo sapiens; Mus musculus" which an `in` check would allow through
        and item.get("taxon", "").strip().lower() == "homo sapiens"
    ]


# ── GEO Comparison ────────────────────────────────────────────────────────────
def build_comparison(gene_studies: dict) -> list:
    acc_genes, acc_meta = defaultdict(set), {}
    for gene, studies in gene_studies.items():
        for s in studies:
            acc_genes[s["accession"]].add(gene)
            acc_meta.setdefault(s["accession"], s)

    shared = {a: g for a, g in acc_genes.items() if len(g) > 1}
    unique = {a: g for a, g in acc_genes.items() if len(g) == 1}

    group_labels = {
        "methylation": "METHYLATION PROFILING", "noncoding_rna": "NON-CODING RNA PROFILING",
        "expression": "EXPRESSION PROFILING", "genome": "GENOME PROFILING", "other": "OTHER / MIXED",
    }

    def section(title, entries):
        if not entries:
            return []
        by_group = defaultdict(list)
        for row in entries:
            by_group[classify_exp_type(row[3])].append(row)
        out = [["", "", "", "", ""], [f"=== {title} ===", "", "", "", ""], COMP_HEADER]
        for group in EXP_TYPE_GROUPS:
            rows_in_group = by_group.get(group, [])
            if not rows_in_group:
                continue
            out.append([f"-- {group_labels[group]} --", "", "", "", ""])
            out.extend(sorted(rows_in_group, key=lambda r: r[4], reverse=True))
        return out

    shared_rows = [[a, acc_meta[a]["title"], ", ".join(sorted(g)),
                     acc_meta[a]["experiment_type"], acc_meta[a]["pub_date"]]
                    for a, g in sorted(shared.items(), key=lambda x: -len(x[1]))]
    unique_rows = [[a, acc_meta[a]["title"], next(iter(g)),
                     acc_meta[a]["experiment_type"], acc_meta[a]["pub_date"]]
                    for a, g in sorted(unique.items())]

    return (section("SHARED STUDIES (appear in 2+ genes)", shared_rows) +
            section("GENE-SPECIFIC STUDIES", unique_rows))


# ── Progress ──────────────────────────────────────────────────────────────────
def _empty_progress() -> dict:
    return {"next_idx": 0, "total_genes": 0, "total_studies": 0}


def load_progress(source: str) -> dict:
    if os.path.exists(PROGRESS_FILE):
        return json.load(open(PROGRESS_FILE)).get(source, _empty_progress())
    return _empty_progress()


def save_progress(source: str, next_idx: int, total_genes: int, total_studies: int):
    data = json.load(open(PROGRESS_FILE)) if os.path.exists(PROGRESS_FILE) else {}
    data[source] = {"next_idx": next_idx, "total_genes": total_genes,
                     "total_studies": total_studies,
                     "last_run": time.strftime("%Y-%m-%d %H:%M:%S")}
    os.makedirs(os.path.dirname(PROGRESS_FILE), exist_ok=True)
    json.dump(data, open(PROGRESS_FILE, "w"), indent=2)


def reset_progress(source: str = None):
    if not os.path.exists(PROGRESS_FILE):
        print("  No progress file found.")
        return
    if source:
        data = json.load(open(PROGRESS_FILE))
        data.pop(source, None)
        json.dump(data, open(PROGRESS_FILE, "w"), indent=2)
        print(f"  Progress reset for '{source}'.")
    else:
        os.remove(PROGRESS_FILE)
        print("  All progress reset.")


# ── Main ──────────────────────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(description="Strandex — GEO Search")
    parser.add_argument("--batch", type=int, help="Number of genes to process")
    parser.add_argument("--source", choices=["coding", "noncoding"], default="coding")
    parser.add_argument("--genes", nargs="+", help="Specific gene names (bypasses sheet)")
    parser.add_argument("--reset", action="store_true", help="Reset progress for chosen source")
    args = parser.parse_args()

    source_tab = CODING_TAB if args.source == "coding" else NONCODING_TAB

    if args.reset:
        reset_progress(args.source)
        if not args.batch and not args.genes:
            return

    if not sh.SPREADSHEET_ID:
        sys.exit("[ERROR] GOOGLE_SPREADSHEET_ID not set in .env")

    print(f"\n{'='*52}\n  Strandex — GEO Search\n  Source : {source_tab}\n"
          f"  Rate   : {'10 req/s (API key)' if ncbi.NCBI_API_KEY else '3 req/s (no key)'}\n{'='*52}\n")

    print("Authenticating...")
    token = sheets_auth.get_token()

    if args.genes:
        genes, prog, start_idx = args.genes, {}, 0
        print(f"Using {len(genes)} gene(s) from --genes: {genes}")
    else:
        if not args.batch:
            sys.exit("[ERROR] Provide --batch N or --genes GENE1 GENE2 ...")
        prog = load_progress(args.source)
        start_idx = prog["next_idx"]
        print(f"Reading {args.batch} genes from '{source_tab}' (offset {start_idx})...")
        print(f"  [Progress] {prog['total_genes']} genes / {prog['total_studies']} studies so far")
        genes = read_gene_names(token, source_tab, start_idx, args.batch)
        print(f"  -> {len(genes)} genes loaded")

    if not genes:
        sys.exit("[ERROR] No genes found — all batches may be complete. Use --reset to restart.")

    already = get_already_searched(token)
    genes = [g for g in genes if g not in already]
    if not genes:
        print("  All genes in this batch already searched. Advancing progress.")
        if not args.genes and args.batch:
            save_progress(args.source, start_idx + args.batch, prog["total_genes"], prog["total_studies"])
        return
    print(f"  -> {len(already)} already searched (skipping), {len(genes)} to process")

    sh.ensure_tab(token, GEO_TAB, header=GEO_HEADER)
    sh.ensure_tab(token, COMP_TAB, header=COMP_HEADER)

    gene_studies, all_rows = {}, []
    total = len(genes)

    for i, gene in enumerate(genes, 1):
        print(f"[{i}/{total}] {gene} ...", end=" ", flush=True)
        uids = search_geo(gene)
        studies = fetch_summaries(uids) if uids else []
        gene_studies[gene] = studies
        print(f"{len(studies)} studies")
        for s in studies:
            all_rows.append([gene, s["accession"], s["title"], s["experiment_type"],
                              s["organism"], s["summary"], s["pub_date"], s["n_samples"]])
        if i % 50 == 0:
            token = sheets_auth.get_token()

    print(f"\nAppending {len(all_rows)} rows to '{GEO_TAB}'...")
    chunk = 500
    for i in range(0, len(all_rows), chunk):
        sh.sheets_append(token, GEO_TAB, all_rows[i:i + chunk])
        time.sleep(0.5)

    if len(gene_studies) >= 2:
        print(f"Building '{COMP_TAB}'...")
        comp_rows = build_comparison(gene_studies)
        sh.sheets_clear(token, COMP_TAB)
        sh.sheets_update(token, COMP_TAB, comp_rows)
        shared_count = sum(1 for r in comp_rows if len(r) > 2
                            and "," in str(r[2]) and str(r[0]).startswith("GSE"))
        print(f"  -> {shared_count} shared studies across {total} genes")

    if not args.genes:
        new_idx = start_idx + args.batch
        save_progress(args.source, new_idx,
                      prog.get("total_genes", 0) + total,
                      prog.get("total_studies", 0) + len(all_rows))
        print(f"  [Progress saved] Next run resumes at offset {new_idx}")

    print(f"\n{'='*52}\n  Source   : {source_tab}\n  Searched : {total} genes\n"
          f"  Studies  : {len(all_rows)} rows -> '{GEO_TAB}'")
    if len(gene_studies) >= 2:
        print(f"  Compared : '{COMP_TAB}'")
    print(f"{'='*52}\n")


if __name__ == "__main__":
    main()