"""
Regression tests for src/ocr_engine/resolver.py.

These lock in the specific extraction failures the resolver was built to fix.
Each test names the real invoice layout it came from.
"""
import pytest

from src.ocr_engine.resolver import (
    CONF_RECONCILED,
    MONEY_TOKEN,
    parse_amount,
    parse_date,
    reconcile_totals,
    resolve_currency,
    resolve_invoice_date,
    resolve_invoice_number,
)


# ── Invoice number ────────────────────────────────────────────────────────────

def test_invoice_number_does_not_capture_label_across_newline():
    # The old pattern let "\s*" match the newline after the "TAX INVOICE"
    # banner, so the capture jumped to the next line and returned the literal
    # label "Invoice No" for every document.
    text = "TAX INVOICE\nInvoice No: KT/2026/INV/00842 Invoice Date: 25-Jun-2026"
    assert resolve_invoice_number(text).value == "KT/2026/INV/00842"


def test_invoice_number_stops_at_next_inline_label():
    text = "Invoice No: MHL/HYD/2026/6601 Date: 25/06/2026 E-Invoice IRN: FD7A8766F1362062"
    assert resolve_invoice_number(text).value == "MHL/HYD/2026/6601"


def test_invoice_number_ignores_banner_without_a_number_marker():
    # "TAX INVOICE" alone carries no no/number/# marker, so it is not a label.
    assert resolve_invoice_number("TAX INVOICE\nACME Corp\n").value is None


def test_invoice_number_rejects_a_date_as_an_identifier():
    assert resolve_invoice_number("Invoice No: 25/06/2026").value is None


# ── Dates ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    ("25-Jun-2026", "2026-06-25"),      # DD-Mon-YYYY had no pattern at all
    ("25 June 2026", "2026-06-25"),
    ("June 25, 2026", "2026-06-25"),
    ("25/06/2026", "2026-06-25"),
    ("06/25/2026", "2026-06-25"),       # MM/DD auto-detected
    ("2026-06-25", "2026-06-25"),
])
def test_parse_date_formats(raw, expected):
    assert parse_date(raw) == expected


def test_parse_date_rejects_impossible_values():
    assert parse_date("31/13/2024") is None


def test_invoice_date_prefers_the_labelled_date():
    text = "Invoice No: KT/1 Invoice Date: 25-Jun-2026\nDue Date: 25-Jul-2026"
    assert resolve_invoice_date(text).value == "2026-06-25"


# ── Totals reconciliation ─────────────────────────────────────────────────────

def test_subtotal_is_not_reported_as_the_grand_total():
    # "\btotal" matches inside "Sub-Total" (the hyphen creates a word boundary),
    # and first-match-wins therefore reported the subtotal as the grand total.
    text = (
        "Sub-Total $4,412,195.48\n"
        "Freight & Handling $88,243.91\n"
        "TX State Tax (8.25%) $364,006.13\n"
        "AMOUNT DUE (USD) $4,864,445.52\n"
    )
    result = reconcile_totals(text)
    assert result.reconciled
    assert result.subtotal.value == "4412195.48"
    assert result.total_amount.value == "4864445.52"


def test_tax_rate_in_parentheses_is_not_the_tax_amount():
    # The old pattern walked into "(8.25%)" and returned the rate as the amount.
    text = (
        "Sub-Total $4,412,195.48\n"
        "Freight & Handling $88,243.91\n"
        "TX State Tax (8.25%) $364,006.13\n"
        "AMOUNT DUE (USD) $4,864,445.52\n"
    )
    assert reconcile_totals(text).tax_amount.value == "364006.13"


def test_split_taxes_are_summed():
    text = (
        "Taxable Amount INR 3,384,489.54\n"
        "CGST @ 9% INR 304,604.06\n"
        "SGST @ 9% INR 304,604.06\n"
        "Grand Total 3,993,697.66\n"
    )
    result = reconcile_totals(text)
    assert result.reconciled
    assert result.tax_amount.value == "609208.12"
    assert result.total_amount.confidence == CONF_RECONCILED


def test_taxable_value_is_a_subtotal_not_a_tax():
    # "Total Taxable Value" contains both "total" and "tax"; it is neither the
    # grand total nor a tax line.
    text = (
        "Total Taxable Value: 3,117,164.35\n"
        "Total CGST: INR 187,029.86\n"
        "Total SGST: INR 187,029.86\n"
        "Total Invoice Value: 3,491,224.07\n"
    )
    result = reconcile_totals(text)
    assert result.subtotal.value == "3117164.35"
    assert result.total_amount.value == "3491224.07"


def test_unreconciled_totals_are_marked_low_confidence():
    # Numbers that don't add up must not be presented as verified.
    text = "Sub-Total 100.00\nGrand Total 999.00\n"
    result = reconcile_totals(text)
    assert not result.reconciled
    assert result.total_amount.confidence < CONF_RECONCILED


def test_line_item_rows_are_not_mistaken_for_totals():
    text = (
        "1 IT Service Component 1 998315 54 INR 481.73 15% INR 3,902.01 INR 22,111.41\n"
        "Taxable Amount INR 1,000.00\n"
        "CGST @ 9% INR 90.00\n"
        "Grand Total 1,090.00\n"
    )
    result = reconcile_totals(text)
    assert result.reconciled
    assert result.total_amount.value == "1090.00"


# ── Amounts and currency ──────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    ("1,800.00", 1800.0),
    ("1.234,56", 1234.56),
    ("1 800,00", 1800.0),
    ("1,00,000.50", 100000.5),   # Indian lakh grouping
    ("(500.00)", -500.0),
    ("USD 5,000.00", 5000.0),
])
def test_parse_amount(raw, expected):
    assert parse_amount(raw) == pytest.approx(expected)


@pytest.mark.parametrize("raw,expected", [
    ("35 I", 35.0),            # qty 35, wearing the "I" of the next cell's INR
    ("97 I", 97.0),
    ("23IN", 23.0),            # same bleed, no space to separate it
    ("NR 711.41 I", 711.41),   # cut on both sides: "INR 711.41 INR"
    ("R 3,447.61", 3447.61),
])
def test_a_currency_code_bled_across_a_column_boundary_is_recovered(raw, expected):
    # pdfplumber cuts cells mid-token, so a column of "INR 711.41" arrives as
    # "NR 711.41 I". Left alone these rows exported as unusable text; worse, the
    # OCR glyph repair used to read that trailing I as a 1 and turn a quantity of
    # 35 into 351 — a silent 10x error on 156 of 170 rows of one invoice.
    assert parse_amount(raw) == pytest.approx(expected)


@pytest.mark.parametrize("raw", [
    "12 34",   # two columns collided; the answer is neither 12 nor 1234
    "35 l",    # lowercase l is a misread digit as often as a bled code
])
def test_an_ambiguous_collision_is_rejected_rather_than_guessed(raw):
    # Recovery is only safe where the residue is unmistakably part of a currency
    # code. Everywhere else a fabricated number is worse than an empty cell.
    assert parse_amount(raw) is None


def test_glyph_repair_still_fires_when_the_glyph_touches_a_digit():
    # The repair is real and must survive the fix above: OCR genuinely renders
    # 12 as "I2" and 105 as "1O5" with no space in between.
    assert parse_amount("I2") == pytest.approx(12.0)
    assert parse_amount("1O5") == pytest.approx(105.0)


def test_currency_prefers_an_explicit_iso_code_over_a_symbol():
    # An AUD invoice prints "$" too; the ISO code decides.
    assert resolve_currency("Total Amount Due: 3,279,415.27 AUD").value == "AUD"


# ── Money tokenisation across real-world renderings ───────────────────────────

def test_amount_after_a_currency_prefix_ending_in_a_period():
    # "Rs." is the rupee prefix; a lookbehind that rejected any preceding "."
    # made every Rs. amount invisible, so subtotal/tax silently came back empty.
    assert MONEY_TOKEN.findall("Subtotal: Rs.271,406.00") == ["271,406.00"]


def test_ocr_space_after_thousands_separator():
    # Tesseract renders "Rs.567,758.43" as "Rs.567, 758.43"; without tolerating
    # the space only "758.43" matched, turning a 567k subtotal into 758.43.
    assert parse_amount("567, 758.43") == pytest.approx(567758.43)


def test_european_grouping_stays_a_single_token():
    # The space tolerance must not split "1.234,56" into two numbers.
    assert MONEY_TOKEN.findall("1.234,56") == ["1.234,56"]


def test_footer_layout_with_colon_labels_reconciles():
    # Layout used by the generated sample profiles.
    text = (
        "Subtotal: Rs.271,406.00\n"
        "Tax Amount: Rs.48,654.32\n"
        "Grand Total: Rs.320,060.32\n"
    )
    result = reconcile_totals(text)
    assert result.reconciled
    assert result.subtotal.value == "271406.00"
    assert result.tax_amount.value == "48654.32"
    assert result.total_amount.value == "320060.32"
