"""
resolver.py – Deterministic, self-validating resolution of invoice header and
totals fields.

Replaces the old first-match-wins regex scan with a three-stage pipeline:

  1. Candidate generation – every plausible (label, value) pair is collected.
     Matching happens *within a single line*, so a label can never bind to a
     value on a different line. (The old patterns used ``\\s*``, which matches
     newlines: the keyword in "TAX INVOICE" would anchor and the capture would
     jump to the next line, returning the literal label "Invoice No".)

  2. Scoring and validation – candidates are ranked by label specificity and
     rejected outright when their shape is wrong: a label phrase captured as an
     invoice number, a tax *rate* captured as a tax *amount*, and so on.

  3. Arithmetic reconciliation – for the money fields, the combination that
     actually balances (subtotal + taxes + charges == grand total) wins over
     the highest-scoring individual candidates. Invoices are self-validating
     documents; this turns that redundancy into the primary accuracy signal,
     and it is what stops "Sub-Total" from being reported as the grand total.

Fields resolved by reconciliation carry confidence 1.0. Fields resolved by
score alone carry a lower confidence so the exporter can flag them for review.

This module owns value parsing (``parse_amount`` / ``parse_date``) for the
whole project. It deliberately imports nothing from ``field_extractor`` so that
``normalizer`` and ``field_extractor`` can both depend on it without a cycle.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from itertools import combinations
from typing import Dict, List, Optional, Sequence, Tuple

from src.utils.logger import get_logger

log = get_logger(__name__)

# Two cents: absorbs per-line rounding without accepting a wrong combination.
RECONCILE_TOLERANCE = 0.02

# Confidence assigned to a field proven correct by arithmetic vs. one that is
# merely the best-scoring candidate. The exporter flags anything below 1.0.
CONF_RECONCILED = 1.0
CONF_DERIVED = 0.75
CONF_SCORED = 0.5


# ──────────────────────────────────────────────────────────────────────────────
# Value parsing (single source of truth for the project)
# ──────────────────────────────────────────────────────────────────────────────

# A currency-shaped number: it must carry a thousands separator or a decimal
# part. A bare integer is never an amount, so the "5" in "Total quantity: 5"
# and the "18" in "18% GST" can't be mistaken for money.
MONEY_TOKEN = re.compile(
    # Don't start mid-number: reject a preceding digit, or a separator that is
    # itself preceded by a digit (so "1.234,56" yields one token, not two).
    # A bare "." may precede, because "Rs.271,406.00" is a real currency prefix.
    r"(?<!\d)(?<![\d][.,])"
    r"(?:"
    # A single optional space after a separator: OCR routinely renders
    # "Rs.567,758.43" as "Rs.567, 758.43", and dropping the leading group
    # turned a 567k subtotal into 758.43.
    r"\d{1,3}(?:,[ ]?\d{2,3})+(?:\.\d{1,2})?"  # 4,412,195.48 · 1,00,000.50 (lakh)
    r"|\d{1,3}(?:\.[ ]?\d{3})+,\d{1,2}"        # 1.234,56 (European)
    r"|\d+\.\d{2}"                             # 1234.56
    r"|\d+,\d{2}(?![\d,])"                     # 1234,56 (European, ungrouped)
    r")"
    r"(?![\d])"
)

_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

_CURRENCY_NOISE = re.compile(
    r"[₹$€£]|Rs\.?|INR|US\$|USD|EUR|GBP|AED|SGD|AUD|CAD"
    r"|dollars?|rupees?|euros?|pounds?",
    re.IGNORECASE,
)

_ISO_CODES = ("INR", "USD", "EUR", "GBP", "AED", "SGD", "AUD", "CAD")

# Every proper fragment of a currency code — "I", "IN", "NR" for INR, and so on.
# A whole code is ordinary noise; a fragment means a column boundary cut through
# the token, which is a different problem and needs a different remedy.
_CODE_FRAGMENTS = sorted(
    {code[i:] for code in _ISO_CODES for i in range(1, len(code))}
    | {code[:i] for code in _ISO_CODES for i in range(1, len(code))},
    key=len, reverse=True,
)
_BLED_CODE_EDGE = re.compile(
    rf"^(?:{'|'.join(_CODE_FRAGMENTS)})(?=[\s\d])\s*"   # "NR 711.41"
    rf"|\s+(?:{'|'.join(_CODE_FRAGMENTS)})$"            # "35 I"
    rf"|(?<=\d)(?:{'|'.join(_CODE_FRAGMENTS)})$"        # "23IN"
)


def parse_amount(raw: Optional[str], *, _retry: bool = False) -> Optional[float]:
    """
    Parse a monetary string to a float, or None if it isn't a number.

    Handles currency symbols and ISO codes, US/European/Indian digit grouping,
    accounting negatives ("(1,234.56)"), and the common OCR glyph confusions
    (letter O for zero, l/I for one) when they sit next to digits.
    """
    if not raw:
        return None
    work = str(raw).strip()

    # Accounting-style negatives: "(1,234.56)" -> -1234.56
    negative = False
    if work.startswith("(") and work.endswith(")"):
        negative = True
        work = work[1:-1].strip()
    if work.startswith("-"):
        negative = True
        work = work[1:].strip()

    cleaned = _CURRENCY_NOISE.sub("", work)
    # Catch-all for ISO codes not listed above ("NZD 5,000.00").
    cleaned = re.sub(r"\b[A-Z]{3}\b", "", cleaned).strip()

    # OCR glyph repair, and only where the glyph actually touches a digit. This
    # has to run before any whitespace is removed: pdfplumber bleeds the leading
    # "I" of the next column's "INR" into the cell beside it, so a quantity of
    # 35 arrives as "35 I". Collapsing the space first made that I adjacent to a
    # digit and "repaired" it into 351 — a silent 10x error on 156 of 170 rows.
    cleaned = re.sub(r"(?<=[0-9])[Oo]|[Oo](?=[0-9])", "0", cleaned)
    cleaned = re.sub(r"(?<=[0-9])[lI]|[lI](?=[0-9])", "1", cleaned)

    # A space inside a number is noise in exactly two places: after a separator,
    # where OCR sprinkles it ("567, 758.43"), and between groups of three, which
    # is how French invoices group thousands ("1 800,00"). Every other space
    # separates two tokens that were never one number, so it is left in place
    # for float() below to reject.
    cleaned = re.sub(r"(?<=[.,])[ \t]+", "", cleaned)
    cleaned = re.sub(r"(?<=\d)[ \t]+(?=\d{3}(?!\d))", "", cleaned)

    # Resolve which separator is the decimal point. The rightmost of the two is
    # the decimal one; a lone separator is decimal only when exactly two digits
    # follow it, otherwise it groups thousands.
    if "." in cleaned and "," in cleaned:
        if cleaned.rfind(".") > cleaned.rfind(","):
            cleaned = cleaned.replace(",", "")
        else:
            cleaned = cleaned.replace(".", "").replace(",", ".")
    elif "," in cleaned:
        if re.search(r",\d{2}$", cleaned):
            cleaned = cleaned.replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "." in cleaned:
        if re.search(r"\.\d{3}$", cleaned):
            cleaned = cleaned.replace(".", "")   # 1.234 -> European thousands

    try:
        val = float(cleaned)
    except ValueError:
        # Last resort: a neighbouring column's currency code may have bled across
        # the cell boundary, leaving "NR 711.41 I" where the invoice reads
        # "INR 711.41". Retry once with those fragments removed. This can only
        # turn a rejection into a value — a string that already parsed never
        # reaches here — so it cannot silently change a correct answer.
        if not _retry:
            trimmed = _BLED_CODE_EDGE.sub("", str(raw).strip())
            if trimmed != str(raw).strip():
                return parse_amount(trimmed, _retry=True)
        return None
    return -val if negative else val


def _expand_year(y: int) -> int:
    """Expand a possibly 2-digit year (00-69 -> 2000s, 70-99 -> 1900s)."""
    if y >= 100:
        return y
    return 2000 + y if y < 70 else 1900 + y


def _ymd(y: int, mo: int, d: int) -> Optional[str]:
    """Format a validated Y/M/D triple, or None if it isn't a real date."""
    if not (1 <= mo <= 12 and 1 <= d <= 31):
        return None
    return f"{y:04d}-{mo:02d}-{d:02d}"


def _disambiguate_dmy(a: int, b: int, y: int) -> Optional[str]:
    """
    Build YYYY-MM-DD from an ambiguous ``a/b/y`` date, defaulting to DD/MM.
    Swaps to MM/DD when only the second component can be a day.
    """
    y = _expand_year(y)
    if a > 12 and b <= 12:
        day, mo = a, b            # 25/06 -> unambiguously DD/MM
    elif b > 12 and a <= 12:
        day, mo = b, a            # 06/25 -> unambiguously MM/DD
    else:
        day, mo = a, b            # ambiguous (or invalid) -> DD/MM default
    return _ymd(y, mo, day)


# Date shapes, tried in order. Each entry is (regex, builder).
_DATE_FORMS: List[Tuple[re.Pattern, "callable"]] = [
    # ISO first — unambiguous.
    (re.compile(r"(\d{4})[/\-.](\d{1,2})[/\-.](\d{1,2})\s*$"),
     lambda m: _ymd(int(m[1]), int(m[2]), int(m[3]))),
    # 25-Jun-2026 / 25 June 2026 / 25.Jun.26
    (re.compile(r"(\d{1,2})[\s/\-.]+([A-Za-z]{3,9})[\s/\-.,]+(\d{2,4})\s*$"),
     lambda m: (_ymd(_expand_year(int(m[3])), _MONTHS[m[2].lower()[:3]], int(m[1]))
                if m[2].lower()[:3] in _MONTHS else None)),
    # June 25, 2026 / Jun 25 2026
    (re.compile(r"([A-Za-z]{3,9})[\s.]+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{2,4})\s*$"),
     lambda m: (_ymd(_expand_year(int(m[3])), _MONTHS[m[1].lower()[:3]], int(m[2]))
                if m[1].lower()[:3] in _MONTHS else None)),
    # 25/06/2026 · 06/25/2026 · 01/06/85
    (re.compile(r"(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{2,4})\s*$"),
     lambda m: _disambiguate_dmy(int(m[1]), int(m[2]), int(m[3]))),
]


def looks_like_date(raw: Optional[str]) -> bool:
    """True when the string has a recognisable date *shape*, valid or not."""
    if not raw:
        return False
    s = str(raw).strip()
    return any(pat.fullmatch(s) for pat, _ in _DATE_FORMS)


def parse_date(raw: Optional[str]) -> Optional[str]:
    """
    Parse a date string to YYYY-MM-DD, or None if it is not a valid date.

    Accepts ISO, DD/MM/YYYY (with MM/DD auto-detection), DD-Mon-YYYY and
    "Month DD, YYYY" forms, with 2- or 4-digit years.
    """
    if not raw:
        return None
    s = str(raw).strip()
    for pat, build in _DATE_FORMS:
        m = pat.fullmatch(s)
        if m:
            try:
                return build(m)
            except (KeyError, ValueError):
                return None
    return None


# ──────────────────────────────────────────────────────────────────────────────
# Candidates
# ──────────────────────────────────────────────────────────────────────────────

@dataclass
class Candidate:
    """One plausible value for a field, with the evidence that produced it."""
    value: str
    score: float
    label: str
    line_no: int


@dataclass
class Resolved:
    """A resolved field value plus how much we trust it."""
    value: Optional[str] = None
    confidence: float = 0.0
    source: str = "none"


def _lines(text: str) -> List[str]:
    return [ln.rstrip() for ln in (text or "").split("\n")]


# Cuts a value short at the next inline label ("… 00842 Invoice Date: 25-Jun-2026")
# or at a run of whitespace used as a column gap.
_VALUE_CUT = re.compile(r"\s{2,}|\s+(?=[A-Za-z][A-Za-z.&/'-]*(?:\s[A-Za-z.&/'-]+){0,3}\s*:)")


def _value_after(line: str, pos: int) -> str:
    """Return the value text following a label match, trimmed at the next label."""
    tail = line[pos:].lstrip(" \t:#|")
    cut = _VALUE_CUT.search(tail)
    if cut:
        tail = tail[:cut.start()]
    return tail.strip(" \t:;|,")


def _collect(text: str, specs: Sequence[Tuple[str, float]]) -> List[Candidate]:
    """
    Collect labelled values line by line.

    ``specs`` is a sequence of (label_regex, score). Higher scores mean a more
    specific label, so "Grand Total" outranks a bare "Total".
    """
    out: List[Candidate] = []
    for idx, line in enumerate(_lines(text)):
        if not line.strip():
            continue
        for pattern, score in specs:
            for m in re.finditer(pattern, line, re.IGNORECASE):
                value = _value_after(line, m.end())
                if value:
                    out.append(Candidate(value, score, m.group(0).strip(), idx))
    return out


# ──────────────────────────────────────────────────────────────────────────────
# Header fields
# ──────────────────────────────────────────────────────────────────────────────

# A label is only an invoice-number label when it carries a no/number/# marker.
# This is what keeps the "TAX INVOICE" banner and the "Invoice Date:" label from
# ever producing an invoice-number candidate.
_INVOICE_NO_SPECS = [
    (r"\binvoice\s*(?:no\.?|number|num\.?|#)\s*[:.#]?", 10.0),
    (r"\b(?:bill|receipt|folio)\s*(?:no\.?|number|#)\s*[:.#]?", 8.0),
    (r"\binvoice\s*(?!date|to|from|value|total|amount)\s*:", 6.0),
    (r"\b(?:document|doc)\s*(?:no\.?|number|#)\s*[:.#]?", 5.0),
]

# Values that are labels rather than identifiers.
_NOT_AN_ID = {
    "invoice", "invoiceno", "invoicenumber", "invoicedate", "taxinvoice",
    "number", "no", "date", "bill", "billto", "billno", "dateofissue",
    "dateissued", "reference", "ref", "na", "nil", "none",
}


def _valid_invoice_number(value: str) -> bool:
    """An identifier must contain a digit, be plausibly short, and not be a label."""
    if not value or not (3 <= len(value) <= 32):
        return False
    if not re.search(r"\d", value):
        return False
    if re.sub(r"[^a-z0-9]", "", value.lower()) in _NOT_AN_ID:
        return False
    if parse_date(value):          # a date is never an invoice number
        return False
    return True


def _best(cands: List[Candidate], validate=None) -> Optional[Candidate]:
    """Highest-scoring valid candidate; ties break toward the earliest line."""
    usable = [c for c in cands if validate is None or validate(c.value)]
    if not usable:
        return None
    return max(usable, key=lambda c: (c.score, -c.line_no))


def resolve_invoice_number(text: str) -> Resolved:
    best = _best(_collect(text, _INVOICE_NO_SPECS), _valid_invoice_number)
    if not best:
        return Resolved()
    return Resolved(best.value, CONF_RECONCILED, f"label:{best.label}")


_INVOICE_DATE_SPECS = [
    (r"\binvoice\s*date\s*[:.]?", 10.0),
    (r"\bdate\s+of\s+issue\s*[:.]?", 10.0),
    (r"\bdate\s+issued\s*[:.]?", 10.0),
    (r"\bissue\s*date\s*[:.]?", 9.0),
    (r"\bdated\s*[:.]?", 7.0),
    (r"(?<!due\s)\bdate\s*[:.]", 5.0),
]

_DUE_DATE_SPECS = [
    (r"\bdue\s*date\s*[:.]?", 10.0),
    (r"\bpayment\s*due\s*(?:date)?\s*[:.]?", 10.0),
    (r"\bdue\s*(?:by|on)\s*[:.]?", 8.0),
    (r"\bpayment\s*terms?\s*[:.]?", 4.0),
    (r"\bterms?\s*[:.]", 3.0),
]

_NET_TERM = re.compile(r"(?i)\bnet\s*\d+\b")


def _resolve_date_field(text: str, specs, allow_terms: bool) -> Resolved:
    """
    Resolve a date field. When ``allow_terms`` is set, a payment term such as
    "Net 30" is an acceptable answer if no explicit date is present.
    """
    cands = _collect(text, specs)

    dated = [(c, parse_date(c.value)) for c in cands]
    dated = [(c, iso) for c, iso in dated if iso]
    if dated:
        c, iso = max(dated, key=lambda p: (p[0].score, -p[0].line_no))
        return Resolved(iso, CONF_RECONCILED, f"label:{c.label}")

    if allow_terms:
        for c in sorted(cands, key=lambda c: (-c.score, c.line_no)):
            term = _NET_TERM.search(c.value)
            if term:
                return Resolved(term.group(0), CONF_SCORED, f"term:{c.label}")
    return Resolved()


def resolve_invoice_date(text: str) -> Resolved:
    return _resolve_date_field(text, _INVOICE_DATE_SPECS, allow_terms=False)


def resolve_due_date(text: str) -> Resolved:
    return _resolve_date_field(text, _DUE_DATE_SPECS, allow_terms=True)


_PO_SPECS = [
    (r"\bp\.?\s*o\.?\s*(?:reference|ref\.?|no\.?|number|#)\s*[:.#]?", 10.0),
    (r"\bpurchase\s*order\s*(?:no\.?|number|#)?\s*[:.#]?", 10.0),
    (r"\b(?:customer|client|your|buyer)\s*(?:ref\.?|reference|po)\s*[:.#]?", 8.0),
    (r"\border\s*(?:ref\.?|reference)\s*[:.#]?", 7.0),
]

# Strong value-shape fallback: a bare "PO-…" token is almost always a PO number.
# Needed for layouts that split the label across lines ("PO\nNumber: PO-MHL-…").
_PO_SHAPE = re.compile(r"\bPO[-/][A-Z0-9][A-Z0-9\-/]{1,24}\b")


def _valid_po(value: str) -> bool:
    return bool(value) and 2 <= len(value) <= 32 and not parse_date(value)


def resolve_purchase_order(text: str) -> Resolved:
    best = _best(_collect(text, _PO_SPECS), _valid_po)
    if best:
        # The label may have captured trailing words; keep the identifier token.
        shaped = _PO_SHAPE.search(best.value)
        value = shaped.group(0) if shaped else best.value
        return Resolved(value, CONF_RECONCILED, f"label:{best.label}")

    shaped = _PO_SHAPE.search(text or "")
    if shaped:
        return Resolved(shaped.group(0), CONF_SCORED, "shape:PO-")
    return Resolved()


_SHIP_MODE_SPECS = [
    (r"\bship\s*(?:mode|via|method)\s*[:.]?", 10.0),
    (r"\bshipping\s*(?:mode|method|via)\s*[:.]?", 10.0),
    (r"\bdispatch(?:ed)?\s*(?:via|through)\s*[:.]?", 8.0),
]


def resolve_ship_mode(text: str) -> Resolved:
    best = _best(_collect(text, _SHIP_MODE_SPECS), lambda v: 2 <= len(v) <= 40)
    if not best:
        return Resolved()
    return Resolved(best.value, CONF_RECONCILED, f"label:{best.label}")


# Identity numbers are shape-unique, so a plain value scan is reliable. The
# vendor's own number appears in the letterhead, ahead of the buyer's.
_GSTIN = re.compile(r"\b[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b")
_PAN = re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b")


# Both numbers have a fixed grammar, which is what makes them repairable after
# OCR: d = digit, L = letter, X = either, Z = the literal Z a GSTIN always
# carries in position 14.
_GSTIN_SHAPE = "ddLLLLLddddLXZX"
_PAN_SHAPE = "LLLLLddddL"

# Glyphs Tesseract swaps in each direction. Only applied where the grammar says
# which one it must be, so there is no guessing involved.
_AS_DIGIT = str.maketrans({"O": "0", "Q": "0", "D": "0", "I": "1", "L": "1",
                           "S": "5", "B": "8", "Z": "2", "G": "6"})
_AS_LETTER = str.maketrans({"0": "O", "1": "I", "5": "S", "8": "B", "2": "Z",
                            "6": "G"})

_GSTIN_LABELLED = re.compile(r"(?i)\bGSTIN\b[^A-Z0-9]{0,4}([A-Z0-9]{15})\b")
_PAN_LABELLED = re.compile(r"(?i)\bPAN\b[^A-Z0-9]{0,4}([A-Z0-9]{10})\b")


def _repair_to_shape(token: str, shape: str) -> Optional[str]:
    """
    Force a token into a fixed identifier grammar, or None if it can't be.

    A GSTIN reads "13YQNFL3914I6ZB", and Tesseract renders that I as a 1. The
    strict pattern then matches nothing and the field comes back empty on every
    scanned invoice — even though the position is required to be a letter, so
    what the character must be is not in doubt.
    """
    token = token.strip().upper()
    if len(token) != len(shape):
        return None

    out = []
    for char, kind in zip(token, shape):
        if kind == "d":
            char = char.translate(_AS_DIGIT)
            if not char.isdigit():
                return None
        elif kind == "L":
            char = char.translate(_AS_LETTER)
            if not char.isalpha():
                return None
        elif kind == "Z":
            # Position 14 of a GSTIN is always Z; a 2 there is a misread Z.
            char = "Z" if char in ("Z", "2") else char
            if char != "Z":
                return None
        elif not char.isalnum():
            return None
        out.append(char)
    return "".join(out)


def resolve_gstin(text: str) -> Resolved:
    m = _GSTIN.search(text or "")
    if m:
        return Resolved(m.group(0), CONF_RECONCILED, "shape:gstin")

    # Nothing matched cleanly: fall back to the labelled token and repair it.
    # The label anchors the guess, and the value still has to satisfy the whole
    # grammar afterwards, so this can't invent an identifier out of prose.
    labelled = _GSTIN_LABELLED.search(text or "")
    if labelled:
        repaired = _repair_to_shape(labelled.group(1), _GSTIN_SHAPE)
        if repaired and _GSTIN.match(repaired):
            return Resolved(repaired, CONF_DERIVED, "shape:gstin+ocr-repair")
    return Resolved()


def resolve_pan(text: str) -> Resolved:
    m = _PAN.search(text or "")
    if m:
        return Resolved(m.group(0), CONF_RECONCILED, "shape:pan")

    labelled = _PAN_LABELLED.search(text or "")
    if labelled:
        repaired = _repair_to_shape(labelled.group(1), _PAN_SHAPE)
        if repaired and _PAN.match(repaired):
            return Resolved(repaired, CONF_DERIVED, "shape:pan+ocr-repair")
    return Resolved()


# Currency: an explicit ISO code beats a symbol, and "$" is disambiguated by any
# ISO code present in the document (AUD 1.00 and $1.00 on the same invoice).
_ISO_CODES = ("INR", "USD", "EUR", "GBP", "AUD", "CAD", "SGD", "AED", "JPY", "CHF")
_SYMBOL_TO_ISO = {"₹": "INR", "Rs": "INR", "$": "USD", "€": "EUR", "£": "GBP"}


def resolve_currency(text: str) -> Resolved:
    body = text or ""
    counts = {code: len(re.findall(rf"\b{code}\b", body)) for code in _ISO_CODES}
    best_code = max(counts, key=lambda c: counts[c]) if counts else None
    if best_code and counts[best_code] > 0:
        return Resolved(best_code, CONF_RECONCILED, "iso-code")

    for sym, iso in _SYMBOL_TO_ISO.items():
        if sym in body:
            return Resolved(iso, CONF_SCORED, f"symbol:{sym}")
    return Resolved()


# ──────────────────────────────────────────────────────────────────────────────
# Totals: harvest, classify, reconcile
# ──────────────────────────────────────────────────────────────────────────────

SUBTOTAL, GRAND, TAX, CHARGE = "subtotal", "grand", "tax", "charge"

# Role patterns are tried in this order and the first hit wins, so the more
# specific concept must come first: "Total Taxable Value" and "Total Exclusive
# of GST" are subtotals even though they contain "total" and "GST".
_ROLE_PATTERNS: List[Tuple[str, List[str]]] = [
    (SUBTOTAL, [
        r"sub\s*-?\s*total", r"taxable\s+(?:amount|value)", r"total\s+taxable",
        r"exclusive\s+of", r"before\s+tax", r"net\s+amount", r"net\s+worth",
        r"net\s+total", r"goods\s+value", r"basic\s+amount",
    ]),
    (GRAND, [
        r"grand\s+total", r"total\s+amount\s+due", r"amount\s+due",
        r"total\s+invoice\s+value", r"invoice\s+total", r"balance\s+due",
        r"total\s+due", r"amount\s+payable", r"total\s+payable",
        r"net\s+payable", r"gross\s+worth", r"total\s+amount",
        r"total\s+value", r"inclusive\s+of",
    ]),
    (TAX, [
        r"\bcgst\b", r"\bsgst\b", r"\bigst\b", r"\bugst\b", r"\bgst\b",
        r"\bvat\b", r"sales\s+tax", r"state\s+tax", r"service\s+tax",
        r"\bcess\b", r"\btax\b",
    ]),
    (CHARGE, [
        r"freight", r"shipping", r"handling", r"packing", r"forwarding",
        r"insurance", r"round(?:ing|\s*-?\s*off)?", r"delivery", r"courier",
        r"\bdiscount\b", r"\bsurcharge\b",
    ]),
]

_COMPILED_ROLES = [
    (role, [re.compile(p, re.IGNORECASE) for p in pats])
    for role, pats in _ROLE_PATTERNS
]

# Keep the search space small: an invoice never has dozens of genuine tax lines,
# and bounded lists keep the subset search trivial.
_MAX_PER_ROLE = 12


@dataclass
class AmountLine:
    """A money value found on a labelled line, with its inferred role."""
    role: str
    label: str
    amount: float
    line_no: int


def _classify(label: str) -> Optional[str]:
    for role, patterns in _COMPILED_ROLES:
        if any(p.search(label) for p in patterns):
            return role
    return None


def _line_amount(line: str) -> Optional[Tuple[float, int]]:
    """
    Return (amount, label_end) for a line, choosing the last money token that is
    not a percentage. "TX State Tax (8.25%) $364,006.13" must yield 364006.13,
    never the 8.25 rate.
    """
    matches = list(MONEY_TOKEN.finditer(line))
    if not matches:
        return None
    label_end = matches[0].start()
    for m in reversed(matches):
        after = line[m.end():m.end() + 2]
        if after.lstrip().startswith("%"):
            continue
        value = parse_amount(m.group(0))
        if value is not None:
            return value, label_end
    return None


def harvest_amount_lines(text: str) -> List[AmountLine]:
    """
    Find every labelled money line that plays a role in the totals block.

    Line-item rows are excluded implicitly: their leading text is a product
    description, which matches none of the role patterns.
    """
    found: List[AmountLine] = []
    for idx, line in enumerate(_lines(text)):
        got = _line_amount(line)
        if not got:
            continue
        amount, label_end = got
        label = line[:label_end].strip()
        if not label:
            continue
        role = _classify(label)
        if role:
            found.append(AmountLine(role, label, amount, idx))
    return found


def _by_role(lines: Sequence[AmountLine], role: str) -> List[AmountLine]:
    """Candidates for a role, keeping the last ones (totals sit at the end)."""
    return [a for a in lines if a.role == role][-_MAX_PER_ROLE:]


def _subset_sums(items: Sequence[AmountLine]) -> List[Tuple[int, float]]:
    """
    All subset (size, sum) pairs for a role's candidates.

    Materialised once per reconciliation so the search below stays a cheap
    lookup instead of re-enumerating subsets inside nested loops.
    """
    n = len(items)
    out: List[Tuple[int, float]] = []
    for size in range(n + 1):
        for combo in combinations(range(n), size):
            out.append((size, sum(items[i].amount for i in combo)))
    return out


def _sum_index(subsets: Sequence[Tuple[int, float]]) -> Dict[int, int]:
    """
    Map a subset sum (in whole cents) to the largest subset size reaching it,
    so a balancing combination can be found by lookup rather than by scanning.
    """
    index: Dict[int, int] = {}
    for size, total in subsets:
        cents = int(round(total * 100))
        if size > index.get(cents, -1):
            index[cents] = size
    return index


@dataclass
class TotalsResult:
    subtotal: Resolved = field(default_factory=Resolved)
    tax_amount: Resolved = field(default_factory=Resolved)
    total_amount: Resolved = field(default_factory=Resolved)
    reconciled: bool = False


def _fmt(v: float) -> str:
    return f"{v:.2f}"


def reconcile_totals(
    text: str,
    line_item_total: Optional[float] = None,
) -> TotalsResult:
    """
    Resolve subtotal / tax / grand total, preferring the combination that
    balances: ``subtotal + taxes + charges == grand total``.

    ``line_item_total`` (the sum of the line-item amounts) is used as an
    independent tie-breaker when several combinations balance.
    """
    harvested = harvest_amount_lines(text)
    subtotals = _by_role(harvested, SUBTOTAL)
    grands = _by_role(harvested, GRAND)
    taxes = _by_role(harvested, TAX)
    charges = _by_role(harvested, CHARGE)

    tax_subsets = _subset_sums(taxes)
    charge_index = _sum_index(_subset_sums(charges))
    # Probe the neighbouring cents so per-line rounding still balances.
    tolerance_cents = int(round(RECONCILE_TOLERANCE * 100))
    probes = range(-tolerance_cents, tolerance_cents + 1)

    best: Optional[Tuple[tuple, AmountLine, AmountLine, float]] = None
    for grand in grands:
        for sub in subtotals:
            if sub.amount > grand.amount + RECONCILE_TOLERANCE:
                continue  # a subtotal can't exceed the grand total
            for tax_size, tax_sum in tax_subsets:
                remainder = int(round((grand.amount - sub.amount - tax_sum) * 100))
                charge_size = None
                for delta in probes:
                    hit = charge_index.get(remainder + delta)
                    if hit is not None and (charge_size is None or hit > charge_size):
                        charge_size = hit
                if charge_size is None:
                    continue
                # Rank: explain the most lines, then prefer a subtotal that
                # agrees with the line items, then the latest grand total.
                agreement = 0.0
                if line_item_total is not None and line_item_total > 0:
                    agreement = -abs(sub.amount - line_item_total)
                rank = (tax_size + charge_size, agreement, grand.line_no)
                if best is None or rank > best[0]:
                    best = (rank, sub, grand, tax_sum)

    if best is not None:
        _, sub, grand, tax_sum = best
        log.info(
            "Totals reconciled: subtotal={} + tax={} (+charges) = total={}",
            _fmt(sub.amount), _fmt(tax_sum), _fmt(grand.amount),
        )
        return TotalsResult(
            subtotal=Resolved(_fmt(sub.amount), CONF_RECONCILED, f"reconciled:{sub.label}"),
            tax_amount=Resolved(_fmt(tax_sum), CONF_RECONCILED, "reconciled:sum-of-taxes"),
            total_amount=Resolved(_fmt(grand.amount), CONF_RECONCILED, f"reconciled:{grand.label}"),
            reconciled=True,
        )

    return _fallback_totals(subtotals, taxes, charges, grands)


def _pick_last(items: Sequence[AmountLine]) -> Optional[AmountLine]:
    """Without arithmetic proof, the last occurrence is the best guess."""
    return items[-1] if items else None


def _fallback_totals(
    subtotals: Sequence[AmountLine],
    taxes: Sequence[AmountLine],
    charges: Sequence[AmountLine],
    grands: Sequence[AmountLine],
) -> TotalsResult:
    """
    Nothing balanced. Fall back to the best individual candidates, derive a
    missing component where the other two are known, and mark everything as
    unproven so the exporter can flag it.
    """
    sub = _pick_last(subtotals)
    grand = _pick_last(grands)
    tax_sum = sum(t.amount for t in taxes) if taxes else None

    result = TotalsResult()
    if sub:
        result.subtotal = Resolved(_fmt(sub.amount), CONF_SCORED, f"scored:{sub.label}")
    if tax_sum is not None:
        result.tax_amount = Resolved(_fmt(tax_sum), CONF_SCORED, "scored:sum-of-taxes")
    if grand:
        result.total_amount = Resolved(_fmt(grand.amount), CONF_SCORED, f"scored:{grand.label}")

    charge_sum = sum(c.amount for c in charges)
    if grand is None and sub is not None and tax_sum is not None:
        derived = sub.amount + tax_sum + charge_sum
        result.total_amount = Resolved(_fmt(derived), CONF_DERIVED, "derived:subtotal+tax")
    elif sub is None and grand is not None and tax_sum is not None:
        derived = grand.amount - tax_sum - charge_sum
        if derived > 0:
            result.subtotal = Resolved(_fmt(derived), CONF_DERIVED, "derived:total-tax")

    if result.total_amount.value:
        log.warning("Totals did not reconcile; using best-scored candidates "
                    "(subtotal={}, tax={}, total={})",
                    result.subtotal.value, result.tax_amount.value,
                    result.total_amount.value)
    return result


# ──────────────────────────────────────────────────────────────────────────────
# Public entry point
# ──────────────────────────────────────────────────────────────────────────────

def resolve_all(text: str, line_item_total: Optional[float] = None) -> Dict[str, Resolved]:
    """
    Resolve every scalar field this module owns.

    Returns a mapping of ``ExtractedInvoice`` attribute name -> Resolved.
    Callers should only overwrite fields they don't already have from a more
    authoritative source (an LLM extraction, say).
    """
    totals = reconcile_totals(text, line_item_total)
    return {
        "invoice_number": resolve_invoice_number(text),
        "invoice_date": resolve_invoice_date(text),
        "due_date": resolve_due_date(text),
        "purchase_order": resolve_purchase_order(text),
        "ship_mode": resolve_ship_mode(text),
        "vendor_gstin": resolve_gstin(text),
        "vendor_pan": resolve_pan(text),
        "currency": resolve_currency(text),
        "subtotal": totals.subtotal,
        "tax_amount": totals.tax_amount,
        "total_amount": totals.total_amount,
    }
