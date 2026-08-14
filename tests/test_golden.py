"""
End-to-end accuracy gate.

Runs the real pipeline over the sample invoices and compares every field against
the hand-verified ground truth in tests/golden/. This is the test that stops
accuracy from regressing silently: unit tests can all pass while the numbers
landing in the spreadsheet are wrong.

Run the same comparison as a report with:
    python scripts/evaluate_accuracy.py
"""
import pytest

from src.utils.evaluation import PROJECT_ROOT, load_golden, score_document

GOLDEN = load_golden()


@pytest.mark.skipif(not GOLDEN, reason="no golden files present")
@pytest.mark.parametrize("spec", GOLDEN, ids=lambda s: s["source"].rsplit("/", 1)[-1])
def test_golden_document(spec):
    if not (PROJECT_ROOT / spec["source"]).exists():
        pytest.skip(f"sample missing: {spec['source']}")

    result = score_document(spec)

    wrong = [f"{f.name}: expected {f.expected!r}, got {f.actual!r}"
             for f in result.fields if not f.ok]
    assert not wrong, "incorrect fields:\n  " + "\n  ".join(wrong)

    assert result.actual_items == result.expected_items, (
        f"line-item count drifted: got {result.actual_items}, "
        f"expected {result.expected_items}"
    )

    # A count only proves the table was found. These are the cells read off the
    # PDF by hand, so a column landing in the wrong field fails here even when
    # every count and every header field still matches.
    wrong_cells = [f"{f.name}: expected {f.expected!r}, got {f.actual!r}"
                   for f in result.item_fields if not f.ok]
    assert not wrong_cells, "incorrect line-item cells:\n  " + "\n  ".join(wrong_cells)
