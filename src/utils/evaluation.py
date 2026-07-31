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

    @property
    def hits(self) -> int:
        return sum(1 for f in self.fields if f.ok)

    @property
    def total(self) -> int:
        return len(self.fields)

    @property
    def items_ok(self) -> bool:
        return self.expected_items is None or self.expected_items == self.actual_items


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
    return result


def score_all(golden_dir: Path = GOLDEN_DIR) -> List[DocResult]:
    return [score_document(spec) for spec in load_golden(golden_dir)]
