"""
field_extractor.py – Extract structured invoice fields from raw text (works for
both text-based and OCR output).

Scalar header and totals fields are resolved by ``resolver.py``, which scores
candidates and prefers the set that balances arithmetically. Line items, party
details and table parsing live here.

Consumes:
  - invoice_structures.py  (field definitions, line-item columns)
  - resolver.py            (scalar field resolution, value parsing)
  - DocumentContent        (from text_extractor.py)

Returns an ExtractedInvoice dataclass.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from src.ocr_engine.resolver import (
    CONF_SCORED,
    parse_amount,
    parse_date,
    resolve_all,
)
from src.utils.invoice_structures import (
    ALL_FIELDS,
    LINE_ITEM_COLUMNS,
    InvoiceField,
)
from src.utils.logger import get_logger

log = get_logger(__name__)


# ──────────────────────────────────────────────────────────────────────────────
# Output dataclasses
# ──────────────────────────────────────────────────────────────────────────────

@dataclass
class LineItem:
    """A single row extracted from an invoice line-item table."""
    sr_no: Optional[str] = None
    description: Optional[str] = None
    hsn_sac_code: Optional[str] = None
    quantity: Optional[str] = None
    unit_price: Optional[str] = None
    discount: Optional[str] = None
    tax_rate: Optional[str] = None
    tax_amount: Optional[str] = None
    cgst_rate: Optional[str] = None
    cgst_amount: Optional[str] = None
    sgst_rate: Optional[str] = None
    sgst_amount: Optional[str] = None
    line_total: Optional[str] = None
    extra_fields: Dict[str, str] = field(default_factory=dict)


@dataclass
class ExtractedInvoice:
    """All structured fields extracted from a single invoice PDF."""

    source_file: Path

    # Header
    invoice_number: Optional[str] = None
    invoice_date: Optional[str] = None
    due_date: Optional[str] = None
    purchase_order: Optional[str] = None
    order_id: Optional[str] = None
    ship_mode: Optional[str] = None

    # Vendor
    vendor_name: Optional[str] = None
    vendor_address: Optional[str] = None
    vendor_gstin: Optional[str] = None
    vendor_pan: Optional[str] = None

    # Buyer
    buyer_name: Optional[str] = None
    buyer_address: Optional[str] = None

    # Financials
    subtotal: Optional[str] = None
    tax_amount: Optional[str] = None
    total_amount: Optional[str] = None
    currency: Optional[str] = None

    # Line items
    line_items: List[LineItem] = field(default_factory=list)

    # Meta
    extraction_confidence: Dict[str, float] = field(default_factory=dict)
    extra_fields: Dict[str, str] = field(default_factory=dict)
    overall_ocr_confidence: Optional[float] = None

    def to_flat_dict(self) -> dict:
        """Return all scalar fields as a flat dictionary (for Excel row)."""
        return {
            "source_file"   : str(self.source_file.name),
            "ocr_confidence": f"{self.overall_ocr_confidence:.1f}%" if self.overall_ocr_confidence is not None else "100.0% (Native)",
            "invoice_number": self.invoice_number,
            "invoice_date"  : self.invoice_date,
            "due_date"      : self.due_date,
            "purchase_order": self.purchase_order,
            "order_id"      : self.order_id,
            "ship_mode"     : self.ship_mode,
            "vendor_name"   : self.vendor_name,
            "vendor_address": self.vendor_address,
            "vendor_gstin"  : self.vendor_gstin,
            "vendor_pan"    : self.vendor_pan,
            "buyer_name"    : self.buyer_name,
            "buyer_address" : self.buyer_address,
            "subtotal"      : self.subtotal,
            "tax_amount"    : self.tax_amount,
            "total_amount"  : self.total_amount,
            "currency"      : self.currency,
            **self.extra_fields,
        }


# ──────────────────────────────────────────────────────────────────────────────
# Extraction logic
# ──────────────────────────────────────────────────────────────────────────────

def _try_patterns(text: str, invoice_field: InvoiceField) -> Optional[str]:
    """
    Try each regex hint for a field and return the first match,
    or None if none match.
    """
    for pattern in invoice_field.regex_hints:
        match = re.search(pattern, text, re.IGNORECASE | re.MULTILINE)
        if match:
            return match.group(1).strip()
    return None


def _extract_line_items_from_tables(
    tables: list,
) -> List[LineItem]:
    """
    Attempt to extract line items from pdfplumber table data.

    Heuristic: find a table whose header row contains keywords like
    'description', 'qty', 'amount', 'price', etc.
    """
    items: List[LineItem] = []
    HEADER_KEYWORDS = ITEM_HEADER_KEYWORDS

    for table in tables:
        if not table or len(table) < 2:
            continue

        # Check if first row looks like a header
        header_row = [str(cell or "").lower().strip() for cell in table[0]]
        matched = sum(1 for h in header_row if any(kw in h for kw in HEADER_KEYWORDS))
        has_description_col = any("description" in h or "particular" in h or "item" in h or "charge" in h for h in header_row)
        if matched < 2 and not has_description_col:
            continue

        # "Item" is ambiguous: on its own it names the description column, but
        # beside a real "Description" it is the row number. Decide once, before
        # mapping, because the loop below is first-match-wins — an "Item" column
        # at index 0 used to claim `description` and the actual descriptions were
        # never mapped at all, exporting a sheet of 1, 2, 3.
        explicit_desc_col = any(
            kw in h for h in header_row
            for kw in ("description", "particular", "product", "service")
        )

        # Same ambiguity for price: a pharma invoice prints MRP beside Rate, but
        # only Rate is what the buyer is charged (qty x rate + GST = net amount).
        # MRP is reference information and still reaches the sheet as its own
        # column, so nothing is lost by preferring Rate here.
        explicit_rate_col = any(
            h == "rate" or ("rate" in h and "tax" not in h and "%" not in h)
            for h in header_row
        )

        # Build column index map — covers all labels used across every invoice profile
        col_map: Dict[str, int] = {}
        for idx, header in enumerate(header_row):
            # ── Serial number ────────────────────────────────────────────────
            # Matches: "sr. no.", "sr", "no.", "s.no.", "item #", "line", "#"
            if (
                "sr" in header
                or header in ("no", "no.", "s.no", "s.no.", "#", "line")
                or (header.startswith("item") and "#" in header)
                or (header == "item" and explicit_desc_col)
            ):
                col_map.setdefault("sr_no", idx)

            # ── Description ──────────────────────────────────────────────────
            # Matches: "description", "item description", "particulars",
            #          "product/service", "item"  (but NOT "item #")
            elif (
                "description" in header
                or "particular" in header
                or "product" in header
                or "service" in header
                or (header == "item" and not explicit_desc_col)
            ):
                col_map.setdefault("description", idx)

            # ── HSN / SAC ────────────────────────────────────────────────────
            elif "hsn" in header or "sac" in header:
                col_map.setdefault("hsn_sac_code", idx)

            # ── Quantity ─────────────────────────────────────────────────────
            # Matches: "qty", "quantity", "units", "unit" (standalone)
            elif (
                "qty" in header
                or "quantity" in header
                or header in ("units", "unit")
            ):
                col_map.setdefault("quantity", idx)

            # ── Tax / VAT / GST rate (%, not amount) ─────────────────────────
            # CGST and SGST get their own dedicated keys; generic tax/gst/vat
            # only falls through if it's not already one of those.
            elif "cgst" in header and "%" in header and "amt" not in header and "amount" not in header:
                col_map.setdefault("cgst_rate", idx)

            elif "sgst" in header and "%" in header and "amt" not in header and "amount" not in header:
                col_map.setdefault("sgst_rate", idx)

            elif (
                "%" in header
                and any(kw in header for kw in ("tax", "gst", "vat"))
                and "amt" not in header
                and "amount" not in header
            ) or (
                "tax" in header and "rate" in header
            ):
                col_map.setdefault("tax_rate", idx)

            # ── Unit price / rate ─────────────────────────────────────────────
            # Matches: "unit price", "list price", "mrp", "rate" (not tax-rate),
            #          "price" standalone
            elif (
                ("price" in header and "unit" in header)
                or ("price" in header and "net" in header)
                or ("price" in header and "list" in header)
                or ("price" in header and "item" in header)
                or header in ("rate", "price")
                or (header == "mrp" and not explicit_rate_col)
                or ("rate" in header and "tax" not in header and "%" not in header)
            ):
                col_map.setdefault("unit_price", idx)

            # ── Discount ──────────────────────────────────────────────────────
            elif "disc" in header:
                col_map.setdefault("discount", idx)

            # ── Tax / GST / VAT / CGST / SGST amount ─────────────────────────
            elif "cgst" in header and any(kw in header for kw in ("amt", "amount")):
                col_map.setdefault("cgst_amount", idx)

            elif "sgst" in header and any(kw in header for kw in ("amt", "amount")):
                col_map.setdefault("sgst_amount", idx)

            elif (
                any(kw in header for kw in ("tax", "gst", "vat"))
                and any(kw in header for kw in ("amt", "amount"))
            ):
                col_map.setdefault("tax_amount", idx)

            # ── Line total (catch-all — must be last) ─────────────────────────
            elif (
                "total" in header
                or "amount" in header
                or "amt" in header
            ):
                col_map.setdefault("line_total", idx)
            elif header:
                # Capture any unknown column headers exactly as they appear.
                # Guard on header so a None/blank header cell (which becomes ""
                # after the lower/strip above) doesn't become a literal "None"
                # column. Title-case for aesthetics.
                clean_header = header.strip().title()
                if clean_header and clean_header not in col_map:
                    if re.match(r"^[A-Za-z0-9\s\.\-/#]{2,30}$", clean_header) and not re.search(r"(?i)^(invoice|date|fd7|mhl|page)", clean_header):
                        col_map[clean_header] = idx

        def cell(row, key):
            idx = col_map.get(key)
            if idx is not None and idx < len(row):
                val = row[idx]
                # Test for None, not truthiness, so a legitimate 0 quantity/amount
                # is preserved instead of being dropped as "missing".
                return str(val).strip() if val is not None else None
            return None

        for row in table[1:]:
            # Skip empty rows
            if not any(row):
                continue
            
            # Gather all fields in raw order
            extras = {}
            for idx, header in enumerate(table[0]):
                if header and idx < len(row):
                    val = row[idx]
                    if val is not None:
                        clean_header = str(header).strip().title()
                        extras[clean_header] = str(val).strip()

            items.append(LineItem(
                sr_no        = cell(row, "sr_no"),
                description  = cell(row, "description"),
                hsn_sac_code = cell(row, "hsn_sac_code"),
                quantity     = cell(row, "quantity"),
                unit_price   = cell(row, "unit_price"),
                discount     = cell(row, "discount"),
                tax_rate     = cell(row, "tax_rate"),
                tax_amount   = cell(row, "tax_amount"),
                cgst_rate    = cell(row, "cgst_rate"),
                cgst_amount  = cell(row, "cgst_amount"),
                sgst_rate    = cell(row, "sgst_rate"),
                sgst_amount  = cell(row, "sgst_amount"),
                line_total   = cell(row, "line_total"),
                extra_fields = extras,
            ))

        # Continue to the next table rather than stopping here: pdfplumber
        # returns one table per page, so a multi-page invoice repeats its
        # header on every page. Stopping at the first match dropped every
        # continuation page (180 line items became 18).

    return items


def clean_numeric(val: Optional[str]) -> Optional[str]:
    if not val:
        return val
    cleaned = re.sub(r"[\$\u20AC\u00A3\u20B9]|Rs\.?|INR", "", val, flags=re.IGNORECASE)
    return cleaned.strip()


# Improved number pattern that prevents matching across separate columns
NUMBER_PATTERN = r"(?:\d+(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d{3})+(?:,\d+)?|\d+(?:\s\d{3})+(?:[\.,]\d+)?|\d+(?:[\.,]\d+)?)"

# Words that mark a row as an item-table header. Both extraction paths share
# this one vocabulary: a pdfplumber table and an OCR'd line of text are two
# renderings of the same header, and when the lists drifted apart the OCR path
# stopped recognising perfectly legible tables — a "Product/Service ... Unit
# Price ... Final Amt" header matched nothing, so the document exported with no
# line items at all.
ITEM_HEADER_KEYWORDS = {
    "description", "item", "particulars", "product", "service", "model",
    "qty", "quantity", "units", "unit", "pack",
    "amount", "amt", "price", "total", "rate", "mrp", "worth",
    "hsn", "sac", "cgst", "sgst", "igst", "vat", "gst", "discount", "disc",
    "date", "charge", "charges", "credit", "credits", "reference",
    "activity", "folio", "batch",
}

# Column names invoice item tables actually use. Sorted longest-first at import
# so "unit price" wins over "price" and "tax amt" over "amt".
_COLUMN_PHRASES = sorted(
    [
        "hsn/sac", "hsn / sac", "hsn", "sac",
        "qty ordered", "quantity", "qty", "units", "unit",
        "unit price", "unit rate", "list price", "net price", "item price",
        "mrp", "rate", "price", "pack", "batch",
        "disc. %", "disc %", "disc.%", "disc%", "discount %", "discount",
        "disc. amt", "disc amt",
        "tax rate", "tax %", "tax amt", "tax amount",
        "cgst rate", "cgst amt", "cgst amount", "cgst %", "cgst",
        "sgst rate", "sgst amt", "sgst amount", "sgst %", "sgst",
        "igst amt", "igst amount", "igst", "gst%", "gst %", "gst amt",
        "gst amount", "gst",
        "vat [%]", "vat %", "vat amount", "vat amt", "vat",
        "net worth", "net amount", "net amt", "net",
        "gross worth", "gross amount", "gross total", "gross",
        "final amt", "final amount", "line total", "total amount", "total amt",
        "amount", "amt", "total", "worth",
        "uom", "um", "pcs", "each",
    ],
    key=len, reverse=True,
)


def parse_header_columns(header_line: str) -> List[str]:
    """
    Split an item-table header into the columns that follow the description.

    OCR text has no column geometry — "Units List Price Disc. % Tax % Tax Amt"
    arrives single-spaced — so the split is by vocabulary rather than by
    whitespace, matching the longest known column name at each position. The
    previous pass scanned for concepts independently and returned whichever
    matched, which silently lost "Disc. %" and "Tax %" and reported one column
    for both "Tax Amt" and "Final Amt". Every dropped column shifts the value
    mapping one place to the left, so a header this parser mis-splits produces
    line items with the wrong numbers in the wrong fields.
    """
    lower = header_line.lower()
    pos = -1
    for kw in ("description", "particulars", "product", "service", "item"):
        found = lower.find(kw)
        if found != -1:
            pos = found + len(kw)
            break
    if pos == -1:
        return []

    # A description column may be a compound like "Product/Service"; take the
    # rest of that word with it rather than leaving "/Service" as a column.
    while pos < len(header_line) and not header_line[pos].isspace():
        pos += 1

    text = header_line[pos:].strip()
    if not text:
        return []

    low = text.lower()
    cols: List[str] = []
    i = 0
    while i < len(text):
        # Skip separators and OCR debris between columns ("Units __List Price").
        if not (text[i].isalnum() or text[i] in "%#"):
            i += 1
            continue

        match = None
        for phrase in _COLUMN_PHRASES:
            if not low.startswith(phrase, i):
                continue
            end = i + len(phrase)
            # Don't match a prefix of a longer word: "rate" inside "rated".
            if end < len(text) and text[end].isalnum():
                continue
            match = text[i:end]
            i = end
            break

        if match is None:
            start = i
            while i < len(text) and not text[i].isspace():
                i += 1
            match = text[start:i]

        match = match.strip()
        if match and re.search(r"[A-Za-z%]", match):
            cols.append(match)

    return cols

_BARE_LABEL_LINE = re.compile(r"^([A-Za-z][A-Za-z0-9 .#/&'-]{1,28}):$")


def rejoin_split_label_columns(text: str) -> str:
    """
    Reunite labels with their values when OCR reads a two-column header
    downwards instead of across.

    An invoice printing

        Invoice Date: 22/06/2024        Due Date: 29/08/2024

    comes back from Tesseract as four lines — both labels, then both values.
    Resolution binds a label to a value on the same line (deliberately: a
    "TAX INVOICE" banner must not capture the line below it), so every field in
    a collapsed block was lost. A run of two or more bare labels followed by
    exactly as many values is the signature of that collapse, and the pairing is
    positional, exactly as it was on the page.
    """
    lines = text.split("\n")
    # Work over the non-blank lines only: Tesseract leaves a blank line between
    # each collapsed column, which would otherwise break up the run.
    filled = [i for i, line in enumerate(lines) if line.strip()]
    rewritten: Dict[int, Optional[str]] = {}

    p = 0
    while p < len(filled):
        labels = []
        q = p
        while q < len(filled):
            m = _BARE_LABEL_LINE.match(lines[filled[q]].strip())
            if not m:
                break
            labels.append(m.group(1))
            q += 1

        # One bare label is ordinary ("Bill To:" above an address block). Two or
        # more in a row is a collapsed row of columns.
        if len(labels) >= 2:
            values, r = [], q
            while r < len(filled) and len(values) < len(labels):
                stripped = lines[filled[r]].strip()
                if _BARE_LABEL_LINE.match(stripped):
                    break
                values.append(stripped)
                r += 1
            if len(values) == len(labels):
                for n, (label, value) in enumerate(zip(labels, values)):
                    rewritten[filled[p + n]] = f"{label}: {value}"
                for consumed in range(q, r):
                    rewritten[filled[consumed]] = None
                p = r
                continue

        p += 1

    if not rewritten:
        return text
    return "\n".join(
        rewritten.get(i, line) for i, line in enumerate(lines)
        if rewritten.get(i, line) is not None
    )


_PERCENT_TOKEN = re.compile(r"^[\d.,]+\s*%$")
_INT_TOKEN = re.compile(r"^\d{1,9}$")

# What kind of value each field is printed as. Used to align a row's values to
# the header when OCR has dropped a column name.
_FIELD_KINDS = {
    "hsn_sac_code": "int",
    "quantity": "int",
    "tax_rate": "percent", "cgst_rate": "percent", "sgst_rate": "percent",
    "discount": "percent",
    "unit_price": "money", "line_total": "money", "tax_amount": "money",
    "cgst_amount": "money", "sgst_amount": "money",
}


def _token_kind(token: str) -> str:
    t = token.strip()
    if _PERCENT_TOKEN.match(t):
        return "percent"
    if _INT_TOKEN.match(t):
        return "int"
    return "money"


def _kind_score(field: Optional[str], token: str) -> float:
    """How well a value fits a column. Percentages are the strongest signal."""
    expected = _FIELD_KINDS.get(field or "", None)
    actual = _token_kind(token)
    if expected is None:
        return 0.0
    if expected == actual:
        return 2.0
    # A price printed without a currency symbol reads as a bare integer, so
    # money/int confusion is cheap. Everything else is a real mismatch.
    if {expected, actual} == {"money", "int"}:
        return 0.5
    return -2.0


def align_tokens_to_columns(
    header_cols: List[str], tokens: List[str]
) -> List[tuple[Optional[str], str]]:
    """
    Pair a row's trailing values with the header columns they belong to.

    OCR drops short header words: a table printed as
    "Description HSN/SAC Qty Unit Price Tax Rate Tax Amt Total" is read as
    "Description HSN/SAC Unit Price Tax Rate Tax Amt", four names for six
    values. Mapping them in order then puts a percentage in the price field and
    loses the line total entirely, and the row is discarded as unparseable.

    So values are aligned to columns by the shape each one has — a percentage
    belongs to a rate column, not a price — allowing either side to skip where
    the other has nothing to match. Returns (field_name_or_None, token) pairs in
    row order.
    """
    fields = [map_col_name_to_field(c) for c in header_cols]
    n, m = len(fields), len(tokens)
    if not m:
        return []
    if not n:
        return [(None, t) for t in tokens]

    NEG = float("-inf")
    # best[i][j] = score of aligning the first i columns with the first j tokens
    best = [[NEG] * (m + 1) for _ in range(n + 1)]
    back = [[None] * (m + 1) for _ in range(n + 1)]
    best[0][0] = 0.0
    for i in range(n + 1):
        for j in range(m + 1):
            if best[i][j] == NEG:
                continue
            if i < n and j < m:  # pair column i with token j
                s = best[i][j] + _kind_score(fields[i], tokens[j])
                if s > best[i + 1][j + 1]:
                    best[i + 1][j + 1], back[i + 1][j + 1] = s, "pair"
            if i < n:            # column with no value on this row
                s = best[i][j] - 1.0
                if s > best[i + 1][j]:
                    best[i + 1][j], back[i + 1][j] = s, "col"
            if j < m:            # value whose column name OCR lost
                # Leaving a value unmatched costs slightly more the further left
                # it sits. Two alignments often score the same, and this settles
                # them toward the reading that keeps the leading values (item
                # code, quantity) in place and lets the trailing ones fall to the
                # conventions below — which is where the dropped headers were.
                s = best[i][j] - 1.0 - 0.01 * (m - 1 - j)
                if s > best[i][j + 1]:
                    best[i][j + 1], back[i][j + 1] = s, "tok"

    pairs: List[tuple[Optional[str], str]] = []
    i, j = n, m
    while j > 0:
        step = back[i][j]
        if step == "pair":
            pairs.append((fields[i - 1], tokens[j - 1]))
            i, j = i - 1, j - 1
        elif step == "tok":
            pairs.append((None, tokens[j - 1]))
            j -= 1
        else:
            i -= 1
    pairs.reverse()
    return pairs


def map_col_name_to_field(col_name: str) -> Optional[str]:
    """
    Map one parsed column name onto a LineItem field.

    Order matters, because the names overlap: "Disc. %" carries a percent sign
    but is not a tax rate, "Unit Price" contains "unit" but is not a quantity,
    and "Tax Amt" is an amount but not the line total. Testing the specific
    names before the generic ones is what keeps each value in its own field.
    """
    name = col_name.lower().strip()

    if "hsn" in name or "sac" in name:
        return "hsn_sac_code"

    # Discount before anything percent-based: "Disc. %" is not a tax rate.
    if "disc" in name:
        return "discount"

    if name in ("qty", "quantity", "units", "unit", "qty ordered", "nos", "no of units"):
        return "quantity"
    if "qty" in name or "quantity" in name:
        return "quantity"

    if "cgst" in name:
        return "cgst_amount" if ("amt" in name or "amount" in name) else "cgst_rate"
    if "sgst" in name:
        return "sgst_amount" if ("amt" in name or "amount" in name) else "sgst_rate"

    if "tax" in name or "gst" in name or "vat" in name:
        return "tax_amount" if ("amt" in name or "amount" in name) else "tax_rate"

    # Price columns. "Unit Rate" and "Rate" are the transacted price; a bare
    # "%" column with no tax word is still a rate of some kind, not a price.
    if "price" in name or name in ("rate", "unit rate", "mrp"):
        if "worth" in name or "amount" in name or "total" in name:
            return None
        return "unit_price"

    if "%" in name:
        return "tax_rate"

    if any(kw in name for kw in ("total", "amount", "amt", "worth", "net", "gross", "final")):
        return "line_total"

    return None

def _extract_line_items_from_ocr_text(text: str) -> List[LineItem]:
    """
    Extract line items from raw OCR text using a rule-based parser.
    """
    items: List[LineItem] = []
    lines = [line.strip() for line in text.split("\n") if line.strip()]

    table_lines = []
    in_table = False
    max_tail_tokens = 4
    header_cols = []
    
    # Same vocabulary the table path uses, so an OCR'd header and a pdfplumber
    # header are recognised as the same thing.
    start_keywords = sorted(ITEM_HEADER_KEYWORDS)
    # Standard keywords to find end of table / start of summary
    end_keywords = ["summary", "subtotal", "total", "grand total", "amount payable", "amount due", "vat [", "vat%", "tax amount", "balance due"]

    for line in lines:
        lower_line = line.lower()
        
        if not in_table:
            matched_start = sum(1 for kw in start_keywords if kw in lower_line)
            has_desc = any(kw in lower_line for kw in
                           ["description", "particulars", "item", "charges",
                            "product", "service"])
            if matched_start >= 2 or (matched_start >= 1 and has_desc) or (len(lower_line) < 15 and "items" in lower_line):
                in_table = True
                header_cols = parse_header_columns(line)
                # Allow a couple of values beyond the named columns: OCR drops
                # short header words ("Qty", "Total") far more often than it
                # drops the figures underneath them, and the alignment step
                # decides which value belongs where.
                max_tail_tokens = len(header_cols) + 2 if header_cols else 6
                continue
        else:
            # If we find a line inside the table section that contains key header terms,
            # re-evaluate the columns count and skip processing it as a line item
            if any(kw in lower_line for kw in ["description", "particulars", "net price"]):
                header_cols = parse_header_columns(line)
                # Allow a couple of values beyond the named columns: OCR drops
                # short header words ("Qty", "Total") far more often than it
                # drops the figures underneath them, and the alignment step
                # decides which value belongs where.
                max_tail_tokens = len(header_cols) + 2 if header_cols else 6
                continue

            # Extract tokens to see if we hit a summary line
            temp_line = line
            tokens = []
            currency_pattern = r"(?:[\$\u20AC\u00A3\u20B9]|Rs\.?|INR)?"
            
            while len(tokens) < max_tail_tokens:
                m = re.search(r"\s+(" + currency_pattern + r"\s*" + NUMBER_PATTERN + r"(?:\s*%)?|\b(?:each|pcs|units?|UM)\b)\s*$", temp_line, re.IGNORECASE)
                if not m:
                    break
                tokens.append(m.group(1).strip())
                temp_line = temp_line[:m.start()].strip()
            tokens.reverse()

            matched_end = any(kw in lower_line for kw in end_keywords)
            is_end = False
            if matched_end:
                if len(tokens) < 3:
                    if "summary" in lower_line or "subtotal" in lower_line or "total" in lower_line or "balance due" in lower_line:
                        is_end = True
            
            if is_end:
                break
            table_lines.append((line, tokens, max_tail_tokens))

    # If we didn't find clear boundaries (meaning we never detected a table header), search the entire text for lines that look like table rows
    if not in_table and not table_lines:
        table_lines = [(line, [], max_tail_tokens) for line in lines]

    current_item: Optional[LineItem] = None
    currency_pattern = r"(?:[\$\u20AC\u00A3\u20B9]|Rs\.?|INR)?"

    for line, tokens, mt in table_lines:
        sr_match = re.match(r"^(\d+|tke|1e|l|i|t)\s*[\.,\s]\s*(.*)$", line, flags=re.IGNORECASE)
        
        # Extract tokens from the appropriate portion of the line
        if sr_match:
            sr_no = sr_match.group(1).lower()
            if not sr_no.isdigit():
                sr_no = "1"
            rest = sr_match.group(2).strip()
            temp_rest = rest
            tokens = []
            while len(tokens) < mt:
                m = re.search(r"\s+(" + currency_pattern + r"\s*" + NUMBER_PATTERN + r"(?:\s*%)?|\b(?:each|pcs|units?|UM)\b)\s*$", temp_rest, re.IGNORECASE)
                if not m:
                    break
                tokens.append(m.group(1).strip())
                temp_rest = temp_rest[:m.start()].strip()
            tokens.reverse()
            desc = temp_rest
        else:
            sr_no = None
            temp_line = line
            tokens = []
            while len(tokens) < mt:
                m = re.search(r"\s+(" + currency_pattern + r"\s*" + NUMBER_PATTERN + r"(?:\s*%)?|\b(?:each|pcs|units?|UM)\b)\s*$", temp_line, re.IGNORECASE)
                if not m:
                    break
                tokens.append(m.group(1).strip())
                temp_line = temp_line[:m.start()].strip()
            tokens.reverse()
            desc = temp_line

        # Map tokens
        if tokens:
            item = LineItem(sr_no=sr_no, description=desc, extra_fields={})
            
            # Populate extra_fields with all columns in their raw order
            if sr_no is not None:
                sr_header = "No."
                # Check if raw headers have a custom serial number name
                for h in header_cols:
                    if h.lower() in ("no", "no.", "sr", "sr.", "sr.no.", "s.no.", "#"):
                        sr_header = h.strip().title()
                        break
                item.extra_fields[sr_header] = sr_no
                
            item.extra_fields["Description"] = desc
            
            # Map values to columns by shape, so a header word OCR dropped
            # doesn't shift every value into the wrong field.
            aligned = align_tokens_to_columns(header_cols, tokens)
            field_to_header = {}
            for col in header_cols:
                fname = map_col_name_to_field(col)
                if fname:
                    field_to_header.setdefault(fname, col)

            unmapped: List[str] = []
            for field_name, token in aligned:
                clean_val = clean_numeric(token)
                if not field_name:
                    unmapped.append(clean_val)
                    continue
                setattr(item, field_name, clean_val)
                clean_header = field_to_header.get(field_name, field_name).strip().title()
                if re.match(r"^[A-Za-z0-9\s\.\-/#]{2,30}$", clean_header) and not re.search(r"(?i)^(invoice|date|fd7|mhl|page)", clean_header):
                    item.extra_fields[clean_header] = clean_val

            # Two conventions every invoice layout follows, used only to place
            # values whose column name OCR lost: the rightmost money figure on
            # an item row is the line amount, and a bare count sitting between
            # the item code and the prices is the quantity.
            if unmapped:
                if not item.line_total:
                    money = [t for t in unmapped if _token_kind(t) != "percent"]
                    if money:
                        item.line_total = money[-1]
                        unmapped.remove(money[-1])
                if not item.quantity:
                    counts = [t for t in unmapped if _token_kind(t) == "int"]
                    if counts:
                        item.quantity = counts[0]
            
            if item.quantity or item.line_total or item.unit_price:
                # Row validation to identify description continuations vs standalone items
                is_valid_item = False
                if sr_no is not None:
                    is_valid_item = True
                else:
                    if item.line_total and (item.unit_price or item.quantity):
                        is_valid_item = True
                    elif item.line_total and not re.match(r"^\d+$", item.line_total):
                        is_valid_item = True
                        
                if is_valid_item:
                    current_item = item
                    items.append(current_item)
                elif current_item:
                    current_item.description = (current_item.description or "") + " " + line
                    if "Description" in current_item.extra_fields:
                        current_item.extra_fields["Description"] = current_item.description
            elif current_item:
                current_item.description = (current_item.description or "") + " " + line
                if "Description" in current_item.extra_fields:
                    current_item.extra_fields["Description"] = current_item.description
        else:
            if current_item:
                current_item.description = (current_item.description or "") + " " + line
                if "Description" in current_item.extra_fields:
                    current_item.extra_fields["Description"] = current_item.description

    # Filter out empty or non-item rows
    valid_items = []
    for item in items:
        if not item.description:
            continue
        desc_lower = item.description.lower()
        if "description" in desc_lower and "qty" in desc_lower:
            continue
        if "items" == desc_lower.strip() or "summary" == desc_lower.strip():
            continue
        if item.quantity or item.line_total or item.unit_price:
            item.description = re.sub(r"\s+", " ", item.description).strip()
            valid_items.append(item)

    return valid_items


def _extract_header_table_fields(tables: list) -> dict:
    """
    Look for 2-row tables that contain summary information like 'P.O. NUMBER',
    'TERMS', 'SALESPERSON', 'DATE', etc., and extract them as key-value pairs.
    """
    extracted = {}
    for table in tables:
        # A typical header table has exactly 2 rows (Headers, Values)
        # or it's a vertical table (Key, Value)
        if len(table) == 2:
            headers = [str(c).strip().lower() for c in table[0] if c]
            # Verify it's not a line-item table
            if not any(kw in " ".join(headers) for kw in ("description", "qty", "quantity")):
                for idx, header in enumerate(table[0]):
                    if header and idx < len(table[1]):
                        val = table[1][idx]
                        if val:
                            extracted[header.strip().lower()] = str(val).strip()
    return extracted

def _extract_party_info(text: str, tables: list | None = None) -> dict:
    """
    Parse vendor and buyer name/address from the invoice.

    Strategy (in priority order):
      1. Scan pdfplumber tables for a table whose first row contains both
         'Bill From' and 'Bill To' headers — these are extracted cleanly
         with no character-alignment issues.
      2. Fall back to character-column splitting on the raw text (original
         approach, kept as a safety net for non-table layouts).
    """
    result = {"vendor_name": None, "vendor_address": None,
              "buyer_name": None,  "buyer_address": None}

    # ── Strategy 0: Custom layout-specific parser for Seller: Client: block (scanned images) ──
    lines = [l.strip() for l in text.split("\n") if l.strip()]
    header_idx = -1
    for idx, line in enumerate(lines):
        if "seller:" in line.lower() and "client:" in line.lower():
            header_idx = idx
            break
            
    if header_idx != -1 and header_idx + 3 < len(lines):
        line1 = lines[header_idx + 1]
        line2 = lines[header_idx + 2]
        line3 = lines[header_idx + 3]
        
        def split_names_line(line):
            words = line.split()
            if len(words) < 2: return line, ""
            if len(words) >= 2 and words[1].lower() in ("ltd", "group"):
                split_idx = 2
            elif len(words) >= 3 and words[2].lower() in ("sons",):
                split_idx = 3
            else:
                split_idx = len(words) // 2
                for idx, w in enumerate(words):
                    if w.lower() == "and":
                        split_idx = idx + 2
                        break
            return " ".join(words[:split_idx]), " ".join(words[split_idx:])

        def split_city_line(line):
            matches = list(re.finditer(r"\b\d{5}\b", line))
            if matches:
                split_idx = matches[0].end()
                return split_idx, line[:split_idx].strip(), line[split_idx:].strip()
            return len(line) // 2, line, ""

        def split_street_line_refined(line):
            words = line.split()
            if len(words) < 2: return line, ""
            if len(words) >= 3 and re.match(r"^\d{5}$", words[2]):
                return " ".join(words[:3]), " ".join(words[3:])
            for idx in range(1, len(words)):
                if words[idx].lower() in ("unit", "apt", "apt.", "box"):
                    return " ".join(words[:idx]), " ".join(words[idx:])
            for idx in (5, 4, 3):
                if idx < len(words):
                    clean_w = re.sub(r"\D", "", words[idx])
                    if len(clean_w) >= 3:
                        return " ".join(words[:idx]), " ".join(words[idx:])
            split_idx = len(words) // 2
            return " ".join(words[:split_idx]), " ".join(words[split_idx:])

        v_name, b_name = split_names_line(line1)
        _, c_sel, c_buy = split_city_line(line3)
        s_sel, s_buy = split_street_line_refined(line2)
        
        result["vendor_name"] = v_name
        result["buyer_name"] = b_name
        result["vendor_address"] = f"{s_sel}, {c_sel}" if s_sel and c_sel else (s_sel or c_sel)
        result["buyer_address"] = f"{s_buy}, {c_buy}" if s_buy and c_buy else (s_buy or c_buy)
        return result

    # ── Strategy 1: read from pdfplumber table data ───────────────────────────
    # The party block is a proper PDF Table, so pdfplumber returns it cleanly.
    # Row 0: ["Bill From:", "Bill To:"]
    # Row 1: [vendor_name, buyer_name]
    # Row 2: [vendor_address, buyer_address]
    # Row 3 (optional): ["GSTIN: ... PAN: ...", ""]
    if tables:
        for table in tables:
            if not table or len(table) < 2:
                continue
            header = [str(c or "").lower().strip() for c in table[0]]
            # Identify the party table by its header row
            if any("bill from" in h for h in header) and any("bill to" in h for h in header):
                from_idx = next((i for i, h in enumerate(header) if "bill from" in h), 0)
                to_idx   = next((i for i, h in enumerate(header) if "bill to"   in h), 1)

                def _cell(row, idx):
                    if idx < len(row):
                        val = str(row[idx] or "").strip()
                        return val if val else None
                    return None

                # Row 1 → names, Row 2 → addresses
                if len(table) > 1:
                    result["vendor_name"] = _cell(table[1], from_idx)
                    result["buyer_name"]  = _cell(table[1], to_idx)
                if len(table) > 2:
                    result["vendor_address"] = _cell(table[2], from_idx)
                    result["buyer_address"]  = _cell(table[2], to_idx)
                return result

    # ── Strategy 2: character-column split on raw text (fallback) ─────────────
    header_match = re.search(
        r"(?i)([ \t]*)(bill\s+from:|from:|vendor:)([ \t]*)(bill\s+to:|to:|ship\s+to:)([ \t]*)\n",
        text
    )
    if not header_match:
        # Check for column split where Vendor is missing but TO: and SHIP TO: exist (like external_1)
        alt_match = re.search(r"(?i)([ \t]*)(to:)([ \t]*)(ship\s+to:)([ \t]*)\n", text)
        if alt_match:
            split_pos = alt_match.group(0).lower().index("ship to:")
            rest = text[alt_match.end():]
            lines = rest.split("\n")[:4]
            left_lines = [line[:split_pos].strip() for line in lines if line[:split_pos].strip()]
            if left_lines:
                result["buyer_name"] = left_lines[0]
                result["buyer_address"] = left_lines[1] if len(left_lines) > 1 else None
        else:
            # Simple regex fallback (like external_2)
            m = re.search(r"(?i)(?:from|vendor|seller)[: \t]*\n?([^\n]+)", text)
            if m: result["vendor_name"] = m.group(1).strip()
            
            m = re.search(r"(?i)(?:bill\s+to|sold\s+to|customer|buyer|to)[: \t]*\n([^\n]+)", text)
            if m: result["buyer_name"] = m.group(1).strip()

        # If vendor is still missing, the first non-empty line of the PDF is almost always the Vendor
        if not result["vendor_name"]:
            first_line = text.strip().split("\n")[0]
            if first_line and "invoice" not in first_line.lower():
                result["vendor_name"] = first_line
            elif len(text.strip().split("\n")) > 1:
                result["vendor_name"] = text.strip().split("\n")[0].replace("INVOICE", "").strip() or text.strip().split("\n")[1]

        return result

    header_line = header_match.group(0)
    # find the start of the 'to' part
    split_match = re.search(r"(?i)(bill\s+to:|to:|ship\s+to:)", header_line)
    split_pos   = split_match.start() if split_match else len(header_line) // 2
    
    rest        = text[header_match.end():]
    lines       = rest.split("\n")[:6]

    left_lines, right_lines = [], []
    for line in lines:
        left_part  = line[:split_pos].strip()
        right_part = line[split_pos:].strip()
        if left_part  and not re.match(r"(?i)^(gstin|pan)[:\s]", left_part):
            left_lines.append(left_part)
        if right_part and not re.match(r"(?i)^(gstin|pan)[:\s]", right_part):
            right_lines.append(right_part)

    if left_lines:
        result["vendor_name"]    = left_lines[0]
        result["vendor_address"] = left_lines[1] if len(left_lines) > 1 else None
    if right_lines:
        result["buyer_name"]    = right_lines[0]
        result["buyer_address"] = right_lines[1] if len(right_lines) > 1 else None

    return result



def _sum_line_totals(items: List[LineItem]) -> Optional[float]:
    """
    Sum the line-item totals, or None when too few rows carry a usable amount.

    Feeds the resolver as an independent check on the subtotal: when several
    candidate combinations balance, the one whose subtotal matches the line
    items is the right one.
    """
    values = [parse_amount(li.line_total) for li in items]
    values = [v for v in values if v is not None]
    if not values or len(values) < max(1, len(items) // 2):
        return None
    return sum(values)


def _totals_incomplete(invoice: ExtractedInvoice) -> bool:
    """True when any of the three totals fields is still missing."""
    return not (invoice.subtotal and invoice.tax_amount and invoice.total_amount)


def _looks_like_column_label(key: str) -> bool:
    """
    True when a header-table key is a genuine label rather than a value.

    Header-table parsing occasionally pairs cells wrongly and yields a key like
    "25/06/2026" or "3,384.00". Promoting those to Excel columns produces a
    stray column in every export, so they are rejected here.
    """
    key = (key or "").strip()
    if not (2 <= len(key) <= 30):
        return False
    if not re.search(r"[A-Za-z]{2}", key):        # needs real words
        return False
    if parse_date(key) or parse_amount(key) is not None:
        return False
    if not re.fullmatch(r"[A-Za-z0-9\s./#&'-]+", key):
        return False
    # Identifiers masquerading as labels: a label is prose ("P.O. Number"),
    # whereas a captured value carries long digit runs ("MHL/HYD/2026/6601",
    # "FD7A8766F1362062"). Reject anything that reads like a code.
    if re.search(r"\d{3,}", key):
        return False
    if len(re.findall(r"\d", key)) > len(key) / 4:
        return False
    if len(key.split()) > 4:
        return False
    # Labels that duplicate a canonical column, or OCR debris.
    return not re.match(r"(?i)^(invoice|date|page|total|amount)\b", key)


def extract_invoice_fields(
    text: str,
    source_file: str | Path,
    tables: list | None = None,
    ocr_text: str | None = None,
) -> ExtractedInvoice:
    """
    Extract all structured invoice fields from raw text.

    Args:
        text:        Raw text (from pdfplumber or Tesseract).
        source_file: Path to the original PDF (for reference).
        tables:      Optional list of pdfplumber tables for line-item extraction.
        ocr_text:    The portion of ``text`` that came from OCR'd pages, when the
                     document has both kinds. Line items on those pages have no
                     pdfplumber table to be read from, so they are parsed from
                     this text and appended to the ones the tables gave.

    Returns:
        ExtractedInvoice with all matched fields populated.
    """
    source_file = Path(source_file)
    text = rejoin_split_label_columns(text)
    invoice = ExtractedInvoice(source_file=source_file)
    confidence: Dict[str, float] = {}
    extracted_data = {}

    # ── Party fields (table-aware extraction) ──────────────────────────────
    party = _extract_party_info(text, tables=tables)
    invoice.vendor_name    = party["vendor_name"]
    invoice.vendor_address = party["vendor_address"]
    invoice.buyer_name     = party["buyer_name"]
    invoice.buyer_address  = party["buyer_address"]
    for k in ("vendor_name", "vendor_address", "buyer_name", "buyer_address"):
        confidence[k] = 1.0 if party[k] else 0.0
        log.debug("  {:20} → {}", k, party[k] or "(not found)")

    # ── Line items ───────────────────────────────────────────────────────────
    # Extracted before the scalar fields because their summed total is an
    # independent cross-check on the subtotal during reconciliation.
    if tables:
        invoice.line_items = _extract_line_items_from_tables(tables)
        log.debug("  line_items          → {} row(s)", len(invoice.line_items))

    if ocr_text and ocr_text.strip():
        # A mixed PDF has native pages and scanned pages, and its rows are split
        # across both. pdfplumber sees only the native ones, so the OCR'd pages
        # are parsed separately and appended — running the text parser over the
        # whole document instead would re-read the native pages and duplicate
        # every row it already had from the tables.
        ocr_items = _extract_line_items_from_ocr_text(rejoin_split_label_columns(ocr_text))
        if ocr_items:
            log.debug("  line_items (scanned pages) → {} row(s)", len(ocr_items))
            invoice.line_items = invoice.line_items + ocr_items

    if not invoice.line_items:
        log.info("No line items extracted from tables. Attempting to parse line items from raw text...")
        invoice.line_items = _extract_line_items_from_ocr_text(text)
        log.debug("  line_items (raw text) → {} row(s)", len(invoice.line_items))

    line_item_total = _sum_line_totals(invoice.line_items)

    # ── Scalar fields via the resolver ───────────────────────────────────────
    # Candidate scoring plus arithmetic reconciliation. See resolver.py for why
    # this replaced per-field first-match-wins regex scanning.
    for attr, res in resolve_all(text, line_item_total).items():
        confidence[attr] = res.confidence
        if res.value:
            setattr(invoice, attr, res.value)
            log.debug("  {:20} → {} (conf={:.2f}, {})",
                      attr, res.value, res.confidence, res.source)
        else:
            log.debug("  {:20} → (not found)", attr)

    # ── Header-table fields fill only the gaps the resolver left ─────────────
    header_data = _extract_header_table_fields(tables or [])
    consumed_headers = set()

    for attr in ("invoice_number", "invoice_date", "due_date", "purchase_order",
                 "order_id", "ship_mode", "vendor_gstin", "vendor_pan",
                 "subtotal", "tax_amount", "total_amount", "currency"):
        if getattr(invoice, attr, None):
            continue
        spaced = attr.replace("_", " ")
        for h_key, h_val in header_data.items():
            normalized = h_key.replace(".", "").replace(" ", "_")
            if (spaced in h_key
                    or normalized == attr
                    or (attr == "purchase_order" and "p.o." in h_key)):
                setattr(invoice, attr, h_val)
                confidence[attr] = CONF_SCORED
                consumed_headers.add(h_key)
                log.debug("  {:20} → {} (from header table)", attr, h_val)
                break

    # order_id has no resolver rule; keep the legacy pattern for it.
    if not invoice.order_id:
        order_field = {f.name: f for f in ALL_FIELDS}.get("order_id")
        if order_field and order_field.regex_hints:
            invoice.order_id = _try_patterns(text, order_field)
            confidence["order_id"] = CONF_SCORED if invoice.order_id else 0.0

    # ── Last resort: horizontal summary rows ─────────────────────────────────
    # Scanned VAT tables sometimes place the totals in one unlabelled row
    # beneath a separate header ("Net | VAT | Gross"). There is no inline label
    # for the resolver to bind to, so positional order is all we have. This runs
    # only when reconciliation left a totals field empty.
    #
    # Only *currency-shaped* tokens count: a value must carry a thousands
    # separator or a decimal part (e.g. 1,800.00 / 11800.00 / 1 800,00). A bare
    # integer like the "5" in "Total quantity: 5" or a "18" tax percent must not
    # be treated as an amount, otherwise a stray "Total ..." line would clobber
    # the correct totals.
    CURRENCY_TOKEN = (
        r"(?:[\$\u20AC\u00A3\u20B9]|Rs\.?|INR)?\s*"
        r"(\d{1,3}(?:[,\s]\d{3})+(?:[.,]\d{1,2})?|\d+[.,]\d{2})"
    )

    def _set_amount(attr: str, raw: str) -> None:
        # Never overwrite a value the resolver already established; this is a
        # gap-filler for layouts whose totals carry no inline label.
        if getattr(invoice, attr, None):
            return
        setattr(invoice, attr, clean_numeric(raw))
        confidence[attr] = CONF_SCORED

    for line in text.split("\n") if _totals_incomplete(invoice) else []:
        line = line.strip()
        if not re.match(r"(?i)^\W*(?:total|summary|grand\s+total)\b", line):
            continue
        amounts = [a.strip() for a in re.findall(CURRENCY_TOKEN, line) if a.strip()]
        if len(amounts) >= 3:
            _set_amount("subtotal", amounts[0])
            _set_amount("tax_amount", amounts[1])
            _set_amount("total_amount", amounts[2])
            log.info("Extracted summary from horizontal row: subtotal={}, tax_amount={}, total_amount={}",
                     invoice.subtotal, invoice.tax_amount, invoice.total_amount)
            break
        elif len(amounts) == 2:
            _set_amount("subtotal", amounts[0])
            _set_amount("total_amount", amounts[1])
            log.info("Extracted summary from horizontal row (2 cols): subtotal={}, total_amount={}",
                     invoice.subtotal, invoice.total_amount)
            break
        elif len(amounts) == 1:
            _set_amount("total_amount", amounts[0])
            break
    
    # ── Remaining header-table entries become extra Summary columns ──────────
    # Only genuine *labels* may become columns. A mis-parsed header table can
    # otherwise promote a value ("25/06/2026") to a column key, which then
    # appears as a stray column across every exported row.
    invoice.extra_fields = {}
    for h_key, h_val in header_data.items():
        if h_key in ("date", "due date") or h_key in consumed_headers:
            continue
        if _looks_like_column_label(h_key):
            invoice.extra_fields[h_key.title()] = h_val

    invoice.extraction_confidence = confidence

    found = sum(1 for v in confidence.values() if v > 0)
    log.info(
        "Field extraction complete: {}/{} fields found",
        found,
        len(confidence),
    )

    return invoice
