"""
Regression tests for the OCR text path.

These cover the failures that made scanned invoices export with no line items
at all: the vocabulary drift between the two extraction paths, a header split
that dropped columns, and OCR losing short header words entirely.
"""
from pathlib import Path

import pytest

from src.ocr_engine.field_extractor import (
    _extract_line_items_from_ocr_text,
    align_tokens_to_columns,
    extract_invoice_fields,
    parse_header_columns,
    rejoin_split_label_columns,
)
from src.ocr_engine.resolver import resolve_gstin, resolve_pan


# ── Header splitting ──────────────────────────────────────────────────────────

def test_header_keeps_every_column_it_names():
    # OCR gives single-spaced headers, so the split is by vocabulary. The old
    # concept scan lost "Disc. %" and "Tax %" and reported one column for both
    # "Tax Amt" and "Final Amt"; each loss shifts the values one field left.
    cols = parse_header_columns(
        "Product/Service HSN/SAC Units List Price Disc. % Tax % Tax Amt Final Amt")
    assert cols == ["HSN/SAC", "Units", "List Price", "Disc. %", "Tax %",
                    "Tax Amt", "Final Amt"]


def test_header_ignores_ocr_debris_between_columns():
    cols = parse_header_columns("Description HSN/SAC Units __List Price Tax Amt")
    assert cols == ["HSN/SAC", "Units", "List Price", "Tax Amt"]


def test_compound_description_column_is_not_split():
    # "Product/Service" is one column; "/Service" must not become another.
    assert "Service" not in parse_header_columns("Product/Service Qty Amount")


# ── Value alignment ───────────────────────────────────────────────────────────

def test_values_align_by_shape_when_ocr_drops_header_words():
    # Tesseract routinely loses the narrow "Qty" and "Total" headings while
    # reading the figures under them perfectly. Mapping in order then puts a
    # percentage in the price field and loses the line total, and the row is
    # discarded — which is why a legible scan exported zero line items.
    pairs = align_tokens_to_columns(
        ["HSN/SAC", "Unit Price", "Tax Rate", "Tax Amt"],
        ["1306", "10", "Rs.2747.81", "9%", "Rs.2473.03", "Rs.29951.13"],
    )
    assigned = {field: token for field, token in pairs if field}
    assert assigned["hsn_sac_code"] == "1306"
    assert assigned["unit_price"] == "Rs.2747.81"
    assert assigned["tax_rate"] == "9%"
    assert assigned["tax_amount"] == "Rs.2473.03"


def test_row_survives_a_header_missing_qty_and_total():
    text = (
        "Description HSN/SAC Unit Price Tax Rate Tax Amt\n"
        "Equipment Rental 1306 10 Rs.2747.81 9% Rs.2473.03 Rs.29951.13\n"
        "Subtotal: Rs.29,951.13\n"
    )
    items = _extract_line_items_from_ocr_text(text)
    assert len(items) == 1
    item = items[0]
    assert item.description == "Equipment Rental"
    assert float(item.quantity) == 10
    assert float(item.unit_price) == pytest.approx(2747.81)
    assert float(item.line_total) == pytest.approx(29951.13)
    # The row is internally consistent: 10 x 2747.81 + 9% tax = 29,951.13.
    assert float(item.quantity) * float(item.unit_price) + float(item.tax_amount) == \
        pytest.approx(float(item.line_total), abs=0.02)


def test_product_service_header_is_recognised_as_an_item_table():
    # Both extraction paths now share one header vocabulary. While they had
    # separate lists, this header matched nothing on the OCR side and the whole
    # document exported without line items.
    text = (
        "Product/Service HSN/SAC Units List Price Disc. % Tax % Tax Amt Final Amt\n"
        "1 Marketing Campaign 8964 50 Rs.601.33 15% 28% Rs.7155.83 Rs.32712.35\n"
        "Subtotal: Rs.32,712.35\n"
    )
    items = _extract_line_items_from_ocr_text(text)
    assert len(items) == 1
    assert items[0].description == "Marketing Campaign"
    assert items[0].discount == "15%"
    assert float(items[0].line_total) == pytest.approx(32712.35)


# ── Collapsed two-column headers ──────────────────────────────────────────────

def test_labels_are_rejoined_with_their_values():
    # A page printing "Invoice Date: 22/06 <gap> Due Date: 29/08" comes back
    # from Tesseract as both labels then both values. Resolution binds within a
    # line, so every field in the block was lost.
    text = "Invoice Date:\n\nDue Date:\n\n22/06/2024\n\n29/08/2024\n"
    out = rejoin_split_label_columns(text)
    assert "Invoice Date: 22/06/2024" in out
    assert "Due Date: 29/08/2024" in out


def test_a_lone_label_is_left_alone():
    # One bare label above a block is ordinary layout, not a collapsed row.
    text = "Bill To:\nOscorp LLC\n45 Lake Dr\n"
    assert rejoin_split_label_columns(text) == text


def test_collapsed_dates_reach_the_extracted_invoice():
    text = ("TAX INVOICE\nInvoice No.: INV-11513\n"
            "Invoice Date:\n\nDue Date:\n\n22/06/2024\n\n29/08/2024\n")
    inv = extract_invoice_fields(text=text, source_file=Path("x.pdf"))
    assert inv.invoice_date == "2024-06-22"


# ── Identifier repair ─────────────────────────────────────────────────────────

def test_gstin_survives_a_misread_letter():
    # A GSTIN's 12th character is always a letter, so a 1 there is a misread I.
    # Without this the field came back empty on every scanned invoice.
    assert resolve_gstin("GSTIN: 13YQNFL391416ZB").value == "13YQNFL3914I6ZB"


def test_pan_survives_a_misread_letter():
    assert resolve_pan("PAN: NPIDW18840").value == "NPIDW1884O"


@pytest.mark.parametrize("text", [
    "GSTIN: NOTAVALIDTOKENX",
    "GSTIN: 1234567890",
    "Reference 1234567890123456",
    "no identifiers here",
])
def test_repair_never_invents_an_identifier(text):
    # The repair only rewrites characters the grammar has already pinned down;
    # anything that cannot satisfy the full shape stays unset.
    assert resolve_gstin(text).value is None
