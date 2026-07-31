"""
evaluation.py – Score the extraction pipeline against hand-verified ground truth.

Accuracy is only meaningful if it is measured. The golden files under
``tests/golden/`` record the correct values for the sample invoices, so a change
that silently degrades extraction shows up as a failing number instead of being
noticed months later in a spreadsheet.

Each golden file scores only the fields it lists, so a document can assert the
values that were actually verified by hand and stay silent about the rest.

Used by ``scripts/evaluate_accuracy.py`` (report) and ``tests/test_golden.py``
(regression gate).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

PROJECT_ROOT = Path(__file__).resolve().parents[2]
GOLDEN_DIR = PROJECT_ROOT / "tests" / "golden"

# Fields compared numerically rather than as text, so "1000.00" == "1000.0".
_NUMERIC_FIELDS = {"subtotal", "tax_amount", "total_amount"}
_NUMERIC_ITEM_FIELDS = {"quantity", "unit_price", "line_total", "tax_amount",
                        "cgst_amount", "sgst_amount"}
_AMOUNT_TOLERANCE = 0.01


@dataclass
class FieldResult:
    name: str
    expected: str
    actual: Optional[str]
    ok: bool


@dataclass
class DocResult:
    name: str
    fields: List[FieldResult] = field(default_factory=list)
    expected_items: Optional[int] = None
    actual_items: int = 0
    # Pinned line-item cells, kept apart from the header fields so the headline
    # accuracy figure keeps meaning the same thing it always did.
    item_fields: List[FieldResult] = field(default_factory=list)

    @property
    def hits(self) -> int:
        return sum(1 for f in self.fields if f.ok)

    @property
    def total(self) -> int:
        return len(self.fields)

    @property
    def item_hits(self) -> int:
        return sum(1 for f in self.item_fields if f.ok)

    @property
    def item_total(self) -> int:
        return len(self.item_fields)

    @property
    def items_ok(self) -> bool:
        counts_ok = self.expected_items is None or self.expected_items == self.actual_items
        return counts_ok and self.item_hits == self.item_total


def load_golden(golden_dir: Path = GOLDEN_DIR) -> List[dict]:
    """Load every golden spec, newest naming order irrelevant — sorted by name."""
    return [json.loads(p.read_text(encoding="utf-8"))
            for p in sorted(golden_dir.glob("*.json"))]


def extract_for_evaluation(pdf_path: Path):
    """
    Run the real pipeline over one file and return the normalized invoice — the
    same values that reach the Excel export.

    Delegates to ``main.process_file`` rather than re-assembling the steps, so
    the score always reflects what the pipeline actually does, including the
    OCR path for scanned pages and image files.

    The import is local so importing this module stays cheap for callers that
    only want the dataclasses.
    """
    from main import process_file

    return process_file(Path(pdf_path), extractor_mode="local")


def _matches(name: str, expected: str, actual: Optional[str]) -> bool:
    if actual is None:
        return False
    if name in _NUMERIC_FIELDS:
        try:
            return abs(float(actual) - float(expected)) <= _AMOUNT_TOLERANCE
        except ValueError:
            return False
    return str(actual).strip() == str(expected).strip()


def _item_matches(field_name: str, expected: str, actual: Optional[str]) -> bool:
    """
    Compare one pinned line-item cell.

    Numbers compare numerically ("54" == "54.00"), and text compares on collapsed
    whitespace, because a description that wraps mid-cell in the PDF arrives with
    a newline where the eye reads a space.
    """
    if actual is None:
        return False
    if field_name in _NUMERIC_ITEM_FIELDS:
        try:
            return abs(float(actual) - float(expected)) <= _AMOUNT_TOLERANCE
        except ValueError:
            return False
    return " ".join(str(actual).split()) == " ".join(str(expected).split())


def _score_line_items(spec: dict, items: list) -> List[FieldResult]:
    """
    Score the rows a golden file pins down.

    Counting line items only proves the table was found, not that its columns
    were read into the right fields. Two real defects hid behind a 100% score
    with 730/730 items: an "Item" column claimed `description` and exported a
    sheet of row numbers, and a bled currency letter turned a quantity of 35
    into 351. Both change a pinned cell; neither changes a count.
    """
    results: List[FieldResult] = []
    for pin in spec.get("line_items", []):
        idx = pin.get("index", 0)
        try:
            item = items[idx]
        except IndexError:
            item = None
        for field_name, expected in pin.items():
            if field_name == "index":
                continue
            actual = getattr(item, field_name, None) if item is not None else None
            results.append(FieldResult(
                f"item[{idx}].{field_name}", expected, actual,
                _item_matches(field_name, expected, actual),
            ))
    return results


def score_document(spec: dict, project_root: Path = PROJECT_ROOT) -> DocResult:
    """Extract one golden document and compare every field it pins down."""
    pdf_path = project_root / spec["source"]
    invoice = extract_for_evaluation(pdf_path)

    result = DocResult(
        name=pdf_path.name,
        expected_items=spec.get("line_item_count"),
        # A file the pipeline skipped entirely scores zero rather than crashing,
        # so one unreadable document can't hide the rest of the report.
        actual_items=len(invoice.line_items) if invoice else 0,
    )
    for name, expected in spec.get("fields", {}).items():
        actual = getattr(invoice, name, None) if invoice else None
        result.fields.append(
            FieldResult(name, expected, actual, _matches(name, expected, actual))
        )
    result.item_fields = _score_line_items(spec, invoice.line_items if invoice else [])
    return result


def score_all(golden_dir: Path = GOLDEN_DIR) -> List[DocResult]:
    return [score_document(spec) for spec in load_golden(golden_dir)]
