"""
preprocessor.py – Image preparation for Tesseract.

The guiding measurement: on a 300 DPI render of a clean invoice, plain grayscale
recovers 26/26 of the page's values, while the previous pipeline here (2x upscale
-> Gaussian blur -> adaptive threshold) recovered 6/26. On a deliberately
degraded scan of the same page — skew, blur, JPEG noise — grayscale still won,
20/26 against 14/26. Tesseract does its own binarization and scale normalisation
internally, and it does them better than a fixed recipe applied blind, so this
module now does as little as possible and keeps the heavy handling for pages
that actually come out badly.
"""

from __future__ import annotations

import cv2
import numpy as np
from PIL import Image

from src.utils.logger import get_logger

log = get_logger(__name__)

# Tesseract wants roughly 300 DPI. A page rendered below this is upscaled; an
# A4 page at 150 DPI is about 1240 px across, so anything narrower than this is
# small enough that interpolation helps more than it blurs.
_MIN_WIDTH_FOR_OCR = 1400


def to_grayscale(image: Image.Image) -> np.ndarray:
    """
    Single-channel view of a PIL image.

    PIL gives RGB(A), so convert straight to gray with the correct luma weights.
    A round-trip through BGR would swap the R and B coefficients and slightly
    corrupt grayscale for coloured invoices. Images that are already
    single-channel are used as-is; RGB2GRAY on a 2-D array would raise.
    """
    arr = np.array(image)
    if arr.ndim == 2:
        return arr
    if arr.shape[2] == 4:
        return cv2.cvtColor(arr, cv2.COLOR_RGBA2GRAY)
    return cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY)


def preprocess_for_ocr(image: Image.Image) -> Image.Image:
    """
    Prepare a page for the first OCR pass: grayscale, and upscale only if the
    image is too small for Tesseract to resolve the glyphs.
    """
    gray = to_grayscale(image)

    if gray.shape[1] < _MIN_WIDTH_FOR_OCR:
        scale = min(3.0, _MIN_WIDTH_FOR_OCR / gray.shape[1])
        gray = cv2.resize(gray, None, fx=scale, fy=scale,
                          interpolation=cv2.INTER_CUBIC)
        log.debug("Upscaled small page {:.1f}x for OCR", scale)

    return Image.fromarray(gray)


def enhance_for_ocr(image: Image.Image) -> Image.Image:
    """
    Heavier cleanup for pages the first pass could not read: denoise, then
    binarize with Otsu (a global threshold chosen from the page's own histogram,
    which handles a dim or unevenly exposed scan without the halo that adaptive
    thresholding leaves around thick glyphs).

    Only worth running when the plain pass came back with low confidence — on a
    clean page this actively loses text, which is why it is not the default.
    """
    gray = to_grayscale(image)

    if gray.shape[1] < _MIN_WIDTH_FOR_OCR * 2:
        gray = cv2.resize(gray, None, fx=2.0, fy=2.0, interpolation=cv2.INTER_CUBIC)

    denoised = cv2.bilateralFilter(gray, 5, 50, 50)
    binary = cv2.threshold(denoised, 0, 255,
                           cv2.THRESH_BINARY | cv2.THRESH_OTSU)[1]
    return Image.fromarray(binary)
