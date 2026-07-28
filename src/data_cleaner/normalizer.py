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
from src.utils.logger import get_logger

log = get_logger(__name__)

# ──────────────────────────────────────────────────────────────────────────────
# Date parsing
# ──────────────────────────────────────────────────────────────────────────────

_MONTH_MAP = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def _expand_year(y: int) -> int:
    """Expand a possibly 2-digit year to 4 digits (00-69 → 2000s, 70-99 → 1900s)."""
    if y >= 100:
        return y
    return 2000 + y if y < 70 else 1900 + y


def _assemble_ymd(a: int, b: int, y: int) -> Optional[str]:
    """
    Build YYYY-MM-DD from an ambiguous ``a/b/y`` date, defaulting to DD/MM.
    Swaps to MM/DD when only the second component is a valid month, and returns
    None when the values can't form a real calendar date.
    """
    y = _expand_year(y)
    day, mo = a, b
    if a > 12 and b <= 12:
        # DD/MM — first component is unambiguously a day (e.g. 25/06)
        day, mo = a, b
    elif b > 12 and a <= 12:
        # MM/DD — second component can't be a month, so it's the day (e.g. 06/25)
        day, mo = b, a
    # else: both ≤ 12 (ambiguous) → keep DD/MM default; both > 12 → invalid below
    if not (1 <= mo <= 12 and 1 <= day <= 31):
        return None
    return f"{y:04d}-{mo:02d}-{day:02d}"


def normalize_date(raw: Optional[str], reference_date: Optional[str] = None) -> Optional[str]:
    """
    Parse a raw date string and return YYYY-MM-DD.

    If raw is a payment term like 'Net 30', compute the actual date from
    reference_date (or return the term unchanged if no reference is available).
    If the string is a recognisable date shape but the values are out of range,
    returns None. If the string matches no known date shape at all, the original
    text is returned unchanged so the value is not silently lost.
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

    # Try YYYY-MM-DD style first (unambiguous, so it takes priority)
    m = re.match(r"(\d{4})[\/\-\.](\d{1,2})[\/\-\.](\d{1,2})$", raw)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
        log.warning("Date has out-of-range values: '{}'", raw)
        return None

    # Try DD/MM/YYYY (or MM/DD) style — 2- or 4-digit year
    m = re.match(r"(\d{1,2})[\/\-\.](\d{1,2})[\/\-\.](\d{2,4})$", raw)
    if m:
        result = _assemble_ymd(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if result is None:
            log.warning("Date has out-of-range values: '{}'", raw)
        return result

    # Try "Month DD, YYYY"
    m = re.match(r"([A-Za-z]+)\s+(\d{1,2}),?\s+(\d{2,4})", raw)
    if m:
        month_str = m.group(1).lower()[:3]
        mo = _MONTH_MAP.get(month_str)
        if mo:
            d, y = int(m.group(2)), _expand_year(int(m.group(3)))
            return f"{y:04d}-{mo:02d}-{d:02d}"

    # Try "DD Month YYYY"
    m = re.match(r"(\d{1,2})\s+([A-Za-z]+)\s+(\d{2,4})", raw)
    if m:
        month_str = m.group(2).lower()[:3]
        mo = _MONTH_MAP.get(month_str)
        if mo:
            d, y = int(m.group(1)), _expand_year(int(m.group(3)))
            return f"{y:04d}-{mo:02d}-{d:02d}"

    log.warning("Could not parse date: '{}'", raw)
    return raw   # unrecognised shape — return as-is rather than losing the value


# ──────────────────────────────────────────────────────────────────────────────
# Amount / currency parsing
# ──────────────────────────────────────────────────────────────────────────────

def normalize_amount(raw: Optional[str]) -> Optional[float]:
    """
    Parse a currency string and return a float, handling European comma decimal separators
    and spaces/commas as thousand separators.
    """
    if not raw:
        return None
    work = raw.strip()

    # Accounting-style negatives: "(1,234.56)" -> -1234.56
    negative = False
    if work.startswith("(") and work.endswith(")"):
        negative = True
        work = work[1:-1].strip()
    if work.startswith("-"):
        negative = True
        work = work[1:].strip()

    # Strip currency symbols, spelled-out names, and ISO codes (USD/EUR/GBP...).
    cleaned = re.sub(
        r"[₹$€£]|Rs\.?|INR|US\$|USD|EUR|GBP|AED|SGD|dollars?|rupees?|euros?|pounds?",
        "", work, flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"[A-Z]{3}", "", cleaned).strip()
    
    # Handle dot/comma combination or individual dots/commas
    if "." in cleaned and "," in cleaned:
        dot_pos = cleaned.rfind(".")
        comma_pos = cleaned.rfind(",")
        if dot_pos > comma_pos:
            cleaned = cleaned.replace(",", "")
        else:
            cleaned = cleaned.replace(".", "").replace(",", ".")
    elif "," in cleaned:
        if re.search(r",\d{2}$", cleaned):
            cleaned = re.sub(r"\s+", "", cleaned).replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "." in cleaned:
        if re.search(r"\.\d{2}$", cleaned):
            cleaned = re.sub(r"\s+", "", cleaned)
        else:
            if re.search(r"\.\d{3}$", cleaned):
                cleaned = cleaned.replace(".", "")
            else:
                cleaned = re.sub(r"\s+", "", cleaned)
    else:
        cleaned = re.sub(r"\s+", "", cleaned)

    # Fix common OCR substitutions in numeric context: letter O -> 0, l/I -> 1.
    # Apply when the glyph sits next to a digit on either side.
    cleaned = re.sub(r"(?<=[0-9])[Oo]|[Oo](?=[0-9])", "0", cleaned)
    cleaned = re.sub(r"(?<=[0-9])[lI]|[lI](?=[0-9])", "1", cleaned)
    try:
        val = float(cleaned)
        return -val if negative else val
    except ValueError:
        log.warning("Could not parse amount: '{}'", raw)
        return None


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
