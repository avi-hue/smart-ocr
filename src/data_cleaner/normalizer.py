"""
normalizer.py – Clean and normalize raw extracted invoice field values.

Handles:
  - Date normalization   → YYYY-MM-DD (DD/MM assumed, but MM/DD auto-detected
                           when the day component is > 12)
  - Amount normalization → float (strips ₹ $ € £ / ISO codes / commas,
                           supports accounting negatives like "(1,234.56)")
  - String cleanup       → strip whitespace, collapse multiple spaces
  - Common OCR errors    → O→0, l/I→1 substitutions in numeric fields
"""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Optional

from src.ocr_engine.field_extractor import ExtractedInvoice, LineItem
from src.ocr_engine.resolver import looks_like_date, parse_amount, parse_date
from src.utils.logger import get_logger

log = get_logger(__name__)

# ──────────────────────────────────────────────────────────────────────────────
# Date parsing
# ──────────────────────────────────────────────────────────────────────────────

def normalize_date(raw: Optional[str], reference_date: Optional[str] = None) -> Optional[str]:
    """
    Parse a raw date string and return YYYY-MM-DD.

    If raw is a payment term like 'Net 30', compute the actual date from
    reference_date (or return the term unchanged if no reference is available).
    If the string is a recognisable date shape but the values are out of range,
    returns None. If the string matches no known date shape at all, the original
    text is returned unchanged so the value is not silently lost.

    The date grammar itself lives in ``resolver.parse_date`` so the extractor
    and the cleaner can never disagree about what a date looks like.
    """
    if not raw:
        return None
    raw = raw.strip()

    # Handle payment terms like "Net 30", "Net 60", "Net 90"
    net_match = re.match(r"(?i)net\s*(\d+)$", raw)
    if net_match:
        days = int(net_match.group(1))
        if reference_date:
            # Try to parse reference date and add N days
            ref = normalize_date(reference_date)  # recursive, reference_date is a real date
            if ref:
                from datetime import datetime, timedelta
                try:
                    ref_dt = datetime.strptime(ref, "%Y-%m-%d")
                    due_dt = ref_dt + timedelta(days=days)
                    return due_dt.strftime("%Y-%m-%d")
                except ValueError:
                    pass
        # If no reference date, return the term as-is (e.g. "Net 30")
        return raw

    iso = parse_date(raw)
    if iso:
        return iso

    if looks_like_date(raw):
        # Recognisable shape, impossible values (e.g. "31/13/2024").
        log.warning("Date has out-of-range values: '{}'", raw)
        return None

    log.warning("Could not parse date: '{}'", raw)
    return raw   # unrecognised shape — return as-is rather than losing the value


# ──────────────────────────────────────────────────────────────────────────────
# Amount / currency parsing
# ──────────────────────────────────────────────────────────────────────────────

def normalize_amount(raw: Optional[str]) -> Optional[float]:
    """
    Parse a currency string and return a float, handling European comma decimal
    separators and spaces/commas as thousand separators.

    The grammar lives in ``resolver.parse_amount`` so the extractor and the
    cleaner share one definition of what a number is. This wrapper only adds the
    warning for values the pipeline expected to be numeric.
    """
    val = parse_amount(raw)
    if val is None and raw:
        log.warning("Could not parse amount: '{}'", raw)
    return val


# ──────────────────────────────────────────────────────────────────────────────
# String cleanup
# ──────────────────────────────────────────────────────────────────────────────

def clean_string(raw: Optional[str]) -> Optional[str]:
    """Collapse multiple spaces and strip leading/trailing whitespace."""
    if not raw:
        return None
    return re.sub(r"\s+", " ", raw).strip()


# ──────────────────────────────────────────────────────────────────────────────
# Normalize an entire ExtractedInvoice
# ──────────────────────────────────────────────────────────────────────────────

def normalize_invoice(invoice: ExtractedInvoice) -> ExtractedInvoice:
    """
    Return a new ExtractedInvoice with all fields normalized.
    Does NOT mutate the input.
    """
    log.info("Normalizing invoice: {}", invoice.source_file.name)

    # Clean currency
    clean_curr = clean_string(invoice.currency)
    if clean_curr:
        if clean_curr.lower()[:3] in {"jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"}:
            clean_curr = ""
        elif len(clean_curr) > 5:
            clean_curr = ""

    normalized = replace(
        invoice,
        invoice_number = clean_string(invoice.invoice_number),
        invoice_date   = normalize_date(invoice.invoice_date),
        due_date       = normalize_date(invoice.due_date, reference_date=invoice.invoice_date),
        purchase_order = clean_string(invoice.purchase_order),
        vendor_name    = clean_string(invoice.vendor_name),
        vendor_address = clean_string(invoice.vendor_address),
        vendor_gstin   = clean_string(invoice.vendor_gstin),
        vendor_pan     = clean_string(invoice.vendor_pan),
        buyer_name     = clean_string(invoice.buyer_name),
        buyer_address  = clean_string(invoice.buyer_address),
        # Amounts stored as clean numeric strings; the exporter writes them as
        # real numeric cells so totals are summable in Excel.
        subtotal       = _format_amount(invoice.subtotal),
        tax_amount     = _format_amount(invoice.tax_amount),
        total_amount   = _format_amount(invoice.total_amount),
        currency       = clean_curr,
        line_items     = [_normalize_line_item(li) for li in invoice.line_items],
    )

    log.info("Normalization complete")
    return normalized


# Monetary line-item fields that should be normalized to clean numeric strings.
# Percentages (tax_rate, cgst_rate, …) and descriptions are deliberately excluded.
_LINE_ITEM_AMOUNT_FIELDS = (
    "quantity", "unit_price", "discount", "tax_amount",
    "cgst_amount", "sgst_amount", "line_total",
)


def _normalize_line_item(item: LineItem) -> LineItem:
    """Return a copy of a line item with its monetary fields normalized."""
    updates = {}
    for field_name in _LINE_ITEM_AMOUNT_FIELDS:
        raw = getattr(item, field_name, None)
        if raw is not None and str(raw).strip():
            updates[field_name] = _format_amount(raw)
    return replace(item, **updates) if updates else item


def _format_amount(raw: Optional[str]) -> Optional[str]:
    """Normalize amount and return as a clean numeric string (2 dp), or the
    original text if it isn't a parseable number (e.g. "10%")."""
    val = normalize_amount(raw)
    if val is None:
        return raw  # keep original if unparseable (percentages, free text)
    return f"{val:.2f}"
