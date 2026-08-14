"""
End-to-end guard on the OCR configuration.

The page segmentation mode and the amount of preprocessing are not cosmetic
choices. On a clean 300 DPI render of a generated invoice, the settings this
test locks in read the item table in full, while the previous ones (PSM 6, plus
a 2x upscale -> blur -> adaptive threshold) returned rows of mush like
"2 | Giang savess [sos | Raaraas" — 3 of the page's 26 values against 26 of 26.
Nothing else in the suite would notice, because every other test starts from
text that has already been read.

The invoice is generated here rather than committed: the failure showed up on a
ruled table with a dark header band, which is exactly what the generator emits.
"""
import subprocess
import sys
from pathlib import Path

import pytest

fitz = pytest.importorskip("fitz")
from PIL import Image  # noqa: E402

from src.ocr_engine.preprocessor import preprocess_for_ocr  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parent.parent
GENERATOR = PROJECT_ROOT / "scripts" / "generate_multiple_samples.py"


@pytest.fixture(scope="module")
def ocr_of_generated_invoice(tmp_path_factory):
    """Generate one invoice, render it as a scan would, and OCR it."""
    if not GENERATOR.exists():
        pytest.skip("sample generator not present")

    out_dir = tmp_path_factory.mktemp("generated")
    result = subprocess.run(
        [sys.executable, str(GENERATOR), "--count", "1", "--seed", "7",
         "--output-dir", str(out_dir)],
        capture_output=True, text=True, cwd=str(PROJECT_ROOT),
    )
    pdfs = sorted(out_dir.glob("*.pdf"))
    if not pdfs:
        pytest.skip(f"generator produced nothing: {result.stderr[-300:]}")

    with fitz.open(str(pdfs[0])) as doc:
        pix = doc[0].get_pixmap(dpi=300)
        page = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)

    from src.ocr_engine.tesseract_runner import extract_text_from_image
    import pytesseract
    try:
        return extract_text_from_image(preprocess_for_ocr(page))
    except pytesseract.TesseractNotFoundError:
        pytest.skip("Tesseract is not installed on this machine")


def test_ocr_reads_whole_item_rows_not_just_the_heading(ocr_of_generated_invoice):
    """
    The old configuration left the header legible and turned every data row to
    mush, so counting readable rows is the assertion that matters. Each row of
    this layout carries a description and an Rs. amount.
    """
    text, _ = ocr_of_generated_invoice
    rows = [line for line in text.splitlines()
            if "Rs." in line and sum(c.isalpha() for c in line) > 8
            and "otal" not in line and "Tax Amount" not in line]
    assert len(rows) >= 3, (
        f"only {len(rows)} item rows survived OCR; the table came back as:\n"
        + "\n".join(text.splitlines()[:25])
    )


def test_ocr_recovers_the_amounts_on_those_rows(ocr_of_generated_invoice):
    # Rows that read as text but whose figures are garbled are just as useless.
    import re
    text, _ = ocr_of_generated_invoice
    amounts = re.findall(r"Rs\.[\d,]+\.\d{2}", text)
    assert len(amounts) >= 6, f"only {len(amounts)} amounts came back: {amounts}"


def test_ocr_confidence_on_a_clean_render_is_high(ocr_of_generated_invoice):
    # A clean render should score in the 90s. Falling to the 60s means the
    # preprocessing is damaging the page rather than helping it.
    _, conf = ocr_of_generated_invoice
    assert conf > 85.0, f"mean word confidence fell to {conf:.1f}%"
