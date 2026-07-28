"""Regression tests for src/data_cleaner/normalizer.py.

These lock in the date and amount normalization fixes:
  - DD/MM vs MM/DD auto-detection and range validation
  - 2-digit year expansion
  - accounting negatives and currency/ISO-code stripping
  - "Net N" payment term handling
  - line-item monetary normalization
"""
from pathlib import Path

import pytest

from src.data_cleaner.normalizer import (
    normalize_date,
    normalize_amount,
    normalize_invoice,
)
from src.ocr_engine.field_extractor import ExtractedInvoice, LineItem


# ── Dates ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    ("25/06/2024", "2024-06-25"),   # DD/MM
    ("06/25/2024", "2024-06-25"),   # MM/DD auto-detected (25 can't be a month)
    ("03/06/2024", "2024-06-03"),   # ambiguous -> DD/MM default
    ("01/06/24",   "2024-06-01"),   # 2-digit year expands to 2000s
    ("01/06/85",   "1985-06-01"),   # 2-digit year >= 70 -> 1900s
    ("2024-06-01", "2024-06-01"),   # ISO passthrough
    ("June 1, 2024", "2024-06-01"), # named month
    ("01 June 2024", "2024-06-01"), # day named month
])
def test_normalize_date_valid(raw, expected):
    assert normalize_date(raw) == expected


def test_normalize_date_invalid_returns_none():
    # Month 13 with day 31: neither ordering yields a real date.
    assert normalize_date("31/13/2024") is None


def test_normalize_date_net_term_without_reference_is_preserved():
    assert normalize_date("Net 30") == "Net 30"


def test_normalize_date_net_term_with_reference_computes_due_date():
    assert normalize_date("Net 30", reference_date="2024-06-01") == "2024-07-01"


def test_normalize_date_none():
    assert normalize_date(None) is None
    assert normalize_date("") is None


# ── Amounts ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    ("1,800.00", 1800.0),
    ("11800.00", 11800.0),
    ("1.234,56", 1234.56),        # European decimal comma
    ("1 800,00", 1800.0),         # space thousands + comma decimal
    ("1,00,000.50", 100000.5),    # Indian lakh grouping
    ("(500.00)", -500.0),         # accounting negative
    ("-250.00", -250.0),          # leading minus (no double-negation)
    ("USD 5,000.00", 5000.0),     # ISO code stripped
])
def test_normalize_amount(raw, expected):
    assert normalize_amount(raw) == pytest.approx(expected)


def test_normalize_amount_currency_symbols():
    assert normalize_amount("₹1,800.00") == pytest.approx(1800.0)  # rupee


def test_normalize_amount_unparseable_returns_none():
    assert normalize_amount("N/A") is None
    assert normalize_amount(None) is None


# ── Whole-invoice normalization ───────────────────────────────────────────────

def test_normalize_invoice_amounts_are_clean_numeric_strings():
    inv = ExtractedInvoice(
        source_file=Path("x.pdf"),
        subtotal="₹1,000.00",
        tax_amount="180.00",
        total_amount="1,180.00",
    )
    out = normalize_invoice(inv)
    assert out.subtotal == "1000.00"
    assert out.total_amount == "1180.00"
    # Input must not be mutated.
    assert inv.subtotal == "₹1,000.00"


def test_normalize_invoice_normalizes_line_item_money_but_not_percent():
    inv = ExtractedInvoice(
        source_file=Path("x.pdf"),
        line_items=[LineItem(
            description="Widget",
            quantity="5,00",
            unit_price="22,00",
            tax_rate="10%",
            line_total="121,00",
        )],
    )
    out = normalize_invoice(inv)
    li = out.line_items[0]
    assert li.unit_price == "22.00"
    assert li.line_total == "121.00"
    assert li.tax_rate == "10%"        # percentage left untouched
    assert li.description == "Widget"
