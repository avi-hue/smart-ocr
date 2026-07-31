"""
Evaluate Extraction Accuracy

Reports how often the pipeline extracts the *correct* value, by comparing
against the hand-verified ground truth in ``tests/golden/``.

    python scripts/evaluate_accuracy.py              # correctness (default)
    python scripts/evaluate_accuracy.py --coverage   # fill rate across the corpus

The default mode is the one that matters. The older "coverage" mode only counts
whether a field came back non-empty, which cannot tell a right answer from a
wrong one: an extractor that returned the literal label "Invoice No" for every
document still scored 100% on it.
"""

import argparse
import sys
from collections import Counter
from pathlib import Path

# Make the project root importable regardless of the current working directory.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.utils.evaluation import GOLDEN_DIR, load_golden, score_document  # noqa: E402
from src.utils.invoice_structures import ALL_FIELDS  # noqa: E402


def run_correctness(golden_dir: Path = GOLDEN_DIR) -> int:
    """Score every golden document. Returns a process exit code."""
    specs = load_golden(golden_dir)
    if not specs:
        print(f"No golden files found in {golden_dir}")
        return 1

    results = []
    for spec in specs:
        try:
            results.append(score_document(spec))
        except Exception as exc:  # noqa: BLE001 - report and keep going
            print(f"ERROR processing {spec.get('source')}: {exc}")

    print("=" * 72)
    print("EXTRACTION ACCURACY  (vs. hand-verified ground truth)")
    print("=" * 72)

    per_field = Counter()
    per_field_total = Counter()
    hits = total = 0
    item_hits = item_total = 0

    for res in results:
        status = "OK" if res.hits == res.total and res.items_ok else "FAIL"
        cells = (f"   pinned cells {res.item_hits}/{res.item_total}"
                 if res.item_total else "")
        print(f"\n{res.name}  [{status}]  fields {res.hits}/{res.total}"
              f"   line items {res.actual_items}/{res.expected_items}{cells}")
        for f in res.fields:
            per_field_total[f.name] += 1
            per_field[f.name] += f.ok
            if not f.ok:
                print(f"    MISS {f.name:16} expected={f.expected!r} got={f.actual!r}")
        for f in res.item_fields:
            if not f.ok:
                print(f"    MISS {f.name:24} expected={f.expected!r} got={f.actual!r}")
        hits += res.hits
        total += res.total
        item_hits += res.item_hits
        item_total += res.item_total

    print("\n" + "-" * 72)
    print("Per field:")
    for name in sorted(per_field_total):
        got, tot = per_field[name], per_field_total[name]
        print(f"  {name:18} {got}/{tot}  ({got / tot * 100:5.1f}%)")

    items_ok = sum(1 for r in results if r.items_ok)
    print(f"\n  line-item counts   {items_ok}/{len(results)}")
    if item_total:
        # Counting rows only proves the table was found. These are cells read
        # off the PDF by hand, so a column mapped into the wrong field shows up
        # here even while every count still matches.
        print(f"  line-item cells    {item_hits}/{item_total}  "
              f"({item_hits / item_total * 100:5.1f}%)")
    print("-" * 72)
    if total:
        print(f"OVERALL: {hits}/{total} fields correct ({hits / total * 100:.1f}%)")

    failed = hits != total or items_ok != len(results)
    return 1 if failed else 0


def run_coverage(sample_size: int = 50) -> int:
    """Fill-rate sweep over the whole sample corpus (no ground truth needed)."""
    import random

    from tqdm import tqdm

    from src.ocr_engine.field_extractor import extract_invoice_fields
    from src.pdf_processor.classifier import classify_pdf
    from src.pdf_processor.text_extractor import extract_text_pages

    data_dir = PROJECT_ROOT / "data" / "samples"
    all_pdfs = sorted(data_dir.rglob("*.pdf"))
    if not all_pdfs:
        print(f"No PDFs found in {data_dir}")
        return 1

    sample = random.sample(all_pdfs, min(sample_size, len(all_pdfs)))
    print(f"Found {len(all_pdfs)} PDFs; sampling {len(sample)}...\n")

    field_success = Counter()
    processed = 0

    for pdf_path in tqdm(sample):
        try:
            classification = classify_pdf(pdf_path)
            if classification.overall_type == "scanned" or classification.total_pages > 50:
                continue
            doc_text = extract_text_pages(pdf_path, classification)
            if not doc_text.full_text.strip():
                continue
            extracted = extract_invoice_fields(
                doc_text.full_text, pdf_path, doc_text.all_tables)
            processed += 1
            for f in ALL_FIELDS:
                val = getattr(extracted, f.name, None)
                if val is not None and str(val).strip() not in ("", "0.0"):
                    field_success[f.name] += 1
        except Exception as exc:  # noqa: BLE001
            print(f"\nError processing {pdf_path.name}: {exc}")

    print("\n" + "=" * 60)
    print("FIELD COVERAGE (fill rate, NOT correctness)")
    print("=" * 60)
    if processed == 0:
        print("No valid text-based PDFs were processed.")
        return 0
    print(f"PDFs processed: {processed}\n")
    for f in ALL_FIELDS:
        got = field_success[f.name]
        flag = "[REQUIRED]" if f.required else "[OPTIONAL]"
        print(f"{f.name:20s} {flag:10s} : {got}/{processed} ({got / processed * 100:.1f}%)")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--coverage", action="store_true",
                        help="report fill rate over the sample corpus instead")
    parser.add_argument("--sample-size", type=int, default=50)
    parser.add_argument("--golden-dir", default=None,
                        help="score a different ground-truth set (e.g. one "
                             "produced by generate_multiple_samples.py)")
    args = parser.parse_args()

    if args.coverage:
        sys.exit(run_coverage(args.sample_size))
    sys.exit(run_correctness(Path(args.golden_dir) if args.golden_dir else GOLDEN_DIR))
