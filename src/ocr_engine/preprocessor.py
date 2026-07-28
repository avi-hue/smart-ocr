"""
preprocessor.py – Image preprocessing pipeline to improve OCR accuracy.
"""

from __future__ import annotations

import cv2
import numpy as np
from PIL import Image
from src.utils.logger import get_logger

log = get_logger(__name__)

def preprocess_for_ocr(image: Image.Image) -> Image.Image:
    """
    Apply OpenCV preprocessing to improve Tesseract OCR accuracy.
    - Convert to grayscale
    - Apply adaptive thresholding / binarization
    - Denoise
    """
    # Convert PIL Image to OpenCV format (numpy array)
    open_cv_image = np.array(image)

    # 1. Grayscale — PIL gives RGB(A), so convert straight to gray with the
    #    correct luma weights. A round-trip through BGR would swap the R and B
    #    coefficients and slightly corrupt grayscale for coloured invoices.
    #    Images that are already single-channel (mode "L") are used as-is;
    #    running BGR2GRAY on a 2-D array would raise cv2.error.
    if open_cv_image.ndim == 2:
        gray = open_cv_image
    elif open_cv_image.shape[2] == 4:
        gray = cv2.cvtColor(open_cv_image, cv2.COLOR_RGBA2GRAY)
    else:
        gray = cv2.cvtColor(open_cv_image, cv2.COLOR_RGB2GRAY)

    # 2. Upscale 2x — single biggest improvement for small/dense text like numbers in tables
    gray = cv2.resize(gray, None, fx=2.0, fy=2.0, interpolation=cv2.INTER_CUBIC)

    # 3. Denoise — Gaussian blur is better for printed text than median
    blurred = cv2.GaussianBlur(gray, (3, 3), 0)

    # 4. Adaptive Thresholding — larger block size handles uneven lighting better
    binary = cv2.adaptiveThreshold(
        blurred, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 31, 10
    )

    # Deskew could be added here, but complex for invoices without strict baselines.
    
    # Convert back to PIL Image
    result_img = Image.fromarray(binary)
    return result_img
