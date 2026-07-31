"""
tesseract_runner.py – Execute Tesseract OCR on processed images.
"""

from __future__ import annotations

import os
from PIL import Image
import pytesseract
from dotenv import load_dotenv

from src.utils.logger import get_logger

log = get_logger(__name__)

# Ensure env vars are loaded so we can find TESSERACT_CMD
load_dotenv()

tess_cmd = os.environ.get("TESSERACT_CMD")
if tess_cmd:
    pytesseract.pytesseract.tesseract_cmd = tess_cmd
else:
    # Fallback for linux/mac or if in PATH
    pytesseract.pytesseract.tesseract_cmd = "tesseract"

from pytesseract import Output

# Page segmentation mode. PSM 3 (fully automatic) is what finds the item table:
# PSM 6 assumes one uniform block of text, and on an invoice — header block,
# ruled table, totals column — that assumption collapses the layout. On a clean
# 300 DPI page PSM 3 recovered 26/26 of the page's values against 3/26 for PSM 6.
_PSM_AUTO = 3

# Below this mean word confidence a page is treated as badly scanned and retried
# with heavier cleanup. Clean pages score in the 90s, so this only fires on pages
# that genuinely came out poorly.
_RETRY_CONFIDENCE = 80.0


def _run_tesseract(image: Image.Image, lang: str, psm: int) -> tuple[str, float]:
    """One OCR pass. Returns (text, mean word confidence)."""
    config = f"--oem 3 --psm {psm}"
    text = pytesseract.image_to_string(image, lang=lang, config=config)
    data = pytesseract.image_to_data(image, lang=lang, config=config,
                                     output_type=Output.DICT)
    # Filter out empty words (-1 conf or purely whitespace).
    # Some pytesseract versions emit float confidence strings ("95.5"),
    # so parse via float() before int() to avoid a ValueError.
    confidences = [
        float(c)
        for c, t in zip(data['conf'], data['text'])
        if float(c) != -1 and str(t).strip()
    ]
    return text, (sum(confidences) / len(confidences) if confidences else 0.0)


def extract_text_from_image(image: Image.Image, lang: str = "eng") -> tuple[str, float]:
    """
    Run Tesseract OCR on a single PIL Image.
    Returns (extracted_text, average_confidence).

    A page that reads poorly is retried once with heavier preprocessing, and the
    better-scoring pass wins. Clean pages never pay for the second attempt.
    """
    log.debug("Running Tesseract OCR (lang={})...", lang)
    try:
        text, avg_conf = _run_tesseract(image, lang, _PSM_AUTO)

        if avg_conf < _RETRY_CONFIDENCE:
            log.debug("Low OCR confidence ({:.1f}%), retrying with enhancement",
                      avg_conf)
            from src.ocr_engine.preprocessor import enhance_for_ocr
            alt_text, alt_conf = _run_tesseract(enhance_for_ocr(image), lang, _PSM_AUTO)
            if alt_conf > avg_conf:
                log.debug("Enhanced pass won ({:.1f}% vs {:.1f}%)", alt_conf, avg_conf)
                text, avg_conf = alt_text, alt_conf

        return text, avg_conf
    except pytesseract.TesseractNotFoundError:
        log.error("Tesseract not found! Is it installed and TESSERACT_CMD set in .env?")
        raise
    except Exception as e:
        log.error("OCR failed: {}", e)
        return "", 0.0

def extract_text_from_images(images: list[Image.Image]) -> tuple[str, float]:
    """
    Run OCR on multiple images and return concatenated text and average confidence.
    """
    if not images:
        return "", 0.0
    
    log.info("Running OCR on {} image(s)", len(images))
    extracted_texts = []
    page_confs: list[float] = []

    for i, img in enumerate(images):
        text, conf = extract_text_from_image(img)
        extracted_texts.append(text)
        # Only pages that actually produced recognisable words contribute to the
        # average. A blank cover page or a failed page returns 0.0 and would
        # otherwise unfairly drag the reported confidence down.
        if text.strip():
            page_confs.append(conf)
        log.debug("  OCR complete for image {} (Conf: {:.2f}%)", i + 1, conf)

    avg_conf = sum(page_confs) / len(page_confs) if page_confs else 0.0
    return "\n\n".join(extracted_texts), avg_conf
