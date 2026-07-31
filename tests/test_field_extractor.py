"""Regression tests for src/ocr_engine/field_extractor.py."""
from pathlib import Path

from src.ocr_engine.field_extractor import extract_invoice_fields


def test_summary_parser_ignores_non_currency_integer():
    # "Total quantity: 5" must NOT be mistaken for a grand total of 5.
    text = "ACME Corp\nInvoice No: INV-1\nTotal quantity: 5\n"
    inv = extract_invoice_fields(text=text, source_file=Path("x.pdf"))
    assert inv.total_amount in (None, "")


def test_summary_parser_accepts_currency_shaped_total():
    text = "ACME Corp\nGrand Total 1,180.00\n"
    inv = extract_invoice_fields(text=text, source_file=Path("x.pdf"))
    assert inv.total_amount is not None
    # The resolver emits a clean numeric string; assert the value, not the
    # source formatting, so digit grouping stays an exporter concern.
    assert float(inv.total_amount) == 1180.00


def test_table_cell_preserves_zero_value():
    tables = [[
        ["Description", "Qty", "Unit Price", "Line Total"],
        ["Free sample", "0", "0.00", "0.00"],
    ]]
    inv = extract_invoice_fields(text="Description Qty Unit Price Line Total",
                                 source_file=Path("x.pdf"), tables=tables)
    assert inv.line_items, "expected one line item"
    # A legitimate 0 quantity must survive rather than being dropped as missing.
    assert inv.line_items[0].quantity == "0"


def test_none_header_does_not_create_none_column():
    tables = [[
        ["Description", None, "Line Total"],
        ["Widget", "extra", "100.00"],
    ]]
    inv = extract_invoice_fields(text="Description Line Total",
                                 source_file=Path("x.pdf"), tables=tables)
    assert inv.line_items
    assert "None" not in (inv.line_items[0].extra_fields or {})
