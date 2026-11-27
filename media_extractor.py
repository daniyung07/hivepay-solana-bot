"""
media_extractor.py
Local high-speed OCR and media analysis module for WhatsApp Web automation.
Ported from autobot-copy with zero-API-token Windows OCR capabilities.
Used to extract payment references, bank transfer confirmations, and receipt text
from screenshots and images sent by users.
"""

import base64
import io
import logging
import os
import re
import sys
import urllib.parse
from typing import Any, Optional, Union

from PIL import Image

try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

try:
    import winocr
except ImportError:
    winocr = None

try:
    import pymupdf as fitz
except ImportError:
    try:
        import fitz
    except ImportError:
        fitz = None

try:
    import pypdf
except ImportError:
    pypdf = None

try:
    import docx
except ImportError:
    docx = None

logger = logging.getLogger(__name__)


def extract_image_ocr(image_input: Union[str, Image.Image, bytes, io.BytesIO]) -> Optional[str]:
    """
    Performs fast local OCR on Windows without sending to an external API (0 token cost).
    `image_input` can be a file path, PIL Image, raw bytes, or base64 string.
    Returns: extracted text string (or None).
    """
    if not winocr:
        logger.warning("winocr is not installed or available on this system.")
        return None

    try:
        pil_img: Optional[Image.Image] = None

        if isinstance(image_input, str):
            if os.path.exists(image_input):
                pil_img = Image.open(image_input)
            elif image_input.startswith("data:image") or len(image_input) > 200:
                # Base64 data URI or raw base64 string
                raw_b64 = image_input.split(",")[-1]
                img_bytes = base64.b64decode(raw_b64)
                pil_img = Image.open(io.BytesIO(img_bytes))
        elif isinstance(image_input, bytes):
            pil_img = Image.open(io.BytesIO(image_input))
        elif isinstance(image_input, io.BytesIO):
            pil_img = Image.open(image_input)
        elif isinstance(image_input, Image.Image):
            pil_img = image_input

        if pil_img is not None:
            if pil_img.mode != "RGB":
                pil_img = pil_img.convert("RGB")

            ocr_res = winocr.recognize_pil_sync(pil_img)
            text = ""
            if isinstance(ocr_res, dict):
                text = ocr_res.get("text", "").strip()
            elif hasattr(ocr_res, "text"):
                text = str(ocr_res.text).strip()

            if text and len(text) >= 10:
                logger.info("Local Windows OCR extracted %d characters from image (0 tokens used).", len(text))
                return text

    except Exception as exc:
        logger.warning("Local Windows OCR failed: %s", exc)

    return None


def extract_document_text(file_path: str, max_chars: int = 4000) -> Optional[str]:
    """
    Extracts text locally from PDF, DOCX, or text files with 0 API tokens.
    Returns: extracted text string (or None if unreadable/scanned).
    """
    if not file_path or not os.path.exists(file_path):
        return None

    ext = os.path.splitext(file_path)[1].lower()

    if ext == ".pdf":
        if fitz:
            try:
                doc = fitz.open(file_path)
                text = ""
                for page in doc:
                    text += page.get_text() + "\n"
                    if len(text) >= max_chars:
                        break
                text = text.strip()
                if len(text) > 30:
                    return text[:max_chars]
            except Exception as exc:
                logger.warning("PyMuPDF extraction failed: %s", exc)

        if pypdf:
            try:
                reader = pypdf.PdfReader(file_path)
                text = ""
                for page in reader.pages:
                    t = page.extract_text()
                    if t:
                        text += t + "\n"
                    if len(text) >= max_chars:
                        break
                text = text.strip()
                if len(text) > 30:
                    return text[:max_chars]
            except Exception as exc:
                logger.warning("pypdf extraction failed: %s", exc)

    elif ext in [".docx", ".doc"]:
        if docx:
            try:
                doc = docx.Document(file_path)
                text = "\n".join([p.text for p in doc.paragraphs if p.text.strip()]).strip()
                if len(text) > 20:
                    return text[:max_chars]
            except Exception as exc:
                logger.warning("docx extraction failed: %s", exc)

    elif ext in [".txt", ".py", ".json", ".md", ".csv"]:
        try:
            with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
                text = f.read(max_chars).strip()
                if len(text) > 10:
                    return text
        except Exception as exc:
            logger.warning("Plain text read failed: %s", exc)

    return None
