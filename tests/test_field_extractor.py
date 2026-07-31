"""Regression tests for src/ocr_engine/field_extractor.py."""
from pathlib import Path

import pytest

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


def test_item_column_beside_a_description_column_is_the_row_number():
    # "Item" names the description on one invoice and the row number on the
    # next. Mapping was first-match-wins, so an "Item" column at index 0 claimed
    # `description` and the real descriptions were never mapped — 160 rows of an
    # invoice exported with "1", "2", "3" where the product should be.
    tables = [[
        ["Item", "Description", "Qty", "Unit Price", "Total Amount"],
        ["1", "Construction Material - Batch 487", "77", "383.54", "30861.55"],
    ]]
    inv = extract_invoice_fields(text="Item Description Qty Unit Price Total Amount",
                                 source_file=Path("x.pdf"), tables=tables)
    assert inv.line_items
    item = inv.line_items[0]
    assert item.description == "Construction Material - Batch 487"
    assert item.sr_no == "1"


def test_item_column_alone_still_carries_the_description():
    # The other half of the rule: with no Description column, "Item" is it.
    tables = [[
        ["Item", "Qty", "Amount"],
        ["Consulting hours", "10", "1000.00"],
    ]]
    inv = extract_invoice_fields(text="Item Qty Amount",
                                 source_file=Path("x.pdf"), tables=tables)
    assert inv.line_items
    assert inv.line_items[0].description == "Consulting hours"


def test_rate_outranks_mrp_as_the_unit_price():
    # A pharma invoice prints both. MRP is the printed retail price; Rate is
    # what the buyer is actually charged (qty x rate + GST = net amount), so
    # taking MRP made every line fail its own arithmetic.
    tables = [[
        ["S/N", "Product Name", "Qty", "MRP", "Rate", "GST Amt", "Net Amt"],
        ["1", "Omeprazole 20mg", "35", "711.41", "547.24", "3447.61", "22601.01"],
    ]]
    inv = extract_invoice_fields(text="S/N Product Name Qty MRP Rate GST Amt Net Amt",
                                 source_file=Path("x.pdf"), tables=tables)
    assert inv.line_items
    item = inv.line_items[0]
    assert item.unit_price == "547.24"
    assert float(item.quantity) * float(item.unit_price) + float(item.tax_amount) == \
        pytest.approx(float(item.line_total))


def test_none_header_does_not_create_none_column():
    tables = [[
        ["Description", None, "Line Total"],
        ["Widget", "extra", "100.00"],
    ]]
    inv = extract_invoice_fields(text="Description Line Total",
                                 source_file=Path("x.pdf"), tables=tables)
    assert inv.line_items
    assert "None" not in (inv.line_items[0].extra_fields or {})
