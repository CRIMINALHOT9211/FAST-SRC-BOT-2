#!/usr/bin/env python3
"""
PRIME SRC v8.2 — Video & PDF Custom Thumbnail and PDF Cover Page Tools

Applied ONLY in Download -> Upload -> Save workflows (never in Direct Save,
Reference Save, or direct forwarding).
"""

import io
import logging
import os
from typing import Optional

logger = logging.getLogger("prime_pdf_tools")

try:
    from PIL import Image, ImageOps
    PIL_AVAILABLE = True
except Exception:
    Image = None
    ImageOps = None
    PIL_AVAILABLE = False

try:
    from pypdf import PdfReader, PdfWriter
    PYPDF_AVAILABLE = True
except Exception:
    PdfReader = None
    PdfWriter = None
    PYPDF_AVAILABLE = False


def is_pdf_file(path: str, mime_type: str = "") -> bool:
    """Return True if `path` or `mime_type` represents a PDF document."""
    if mime_type and "pdf" in str(mime_type).lower():
        return True
    if path and str(path).lower().endswith(".pdf"):
        return True
    if path and os.path.isfile(path):
        try:
            with open(path, "rb") as f:
                return f.read(5) == b"%PDF-"
        except Exception:
            pass
    return False


def normalize_custom_thumbnail(
    image_path: str,
    out_path: str,
    max_dim: int = 320,
) -> Optional[str]:
    """Normalize a user-uploaded custom thumbnail into a Telegram-compliant JPEG (<= 320x320).
    Returns `out_path` on success, or `None` if invalid/unavailable."""
    if not image_path or not os.path.isfile(image_path):
        return None
    if not PIL_AVAILABLE:
        logger.warning("Pillow not available; cannot normalize custom thumbnail.")
        return None
    try:
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        with Image.open(image_path) as im:
            im = ImageOps.exif_transpose(im)
            if im.mode != "RGB":
                im = im.convert("RGB")
            im.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
            im.save(out_path, format="JPEG", quality=88, optimize=True)
        if os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
            return out_path
    except Exception as exc:
        logger.warning("Custom thumbnail normalization failed: %r", exc)
    return None


def prepend_pdf_cover_page(
    pdf_path: str,
    cover_image_path: str,
    out_path: str,
) -> str:
    """Prepend `cover_image_path` as Page 1 of `pdf_path` and write to `out_path`.
    Preserves all original PDF pages and metadata.
    Falls back to returning `pdf_path` unchanged if cover image or PDF tools are unavailable."""
    if not pdf_path or not os.path.isfile(pdf_path):
        return pdf_path
    if not cover_image_path or not os.path.isfile(cover_image_path):
        return pdf_path
    if not PIL_AVAILABLE or not PYPDF_AVAILABLE:
        logger.warning("PIL or pypdf unavailable; skipping PDF cover page.")
        return pdf_path

    try:
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)

        # Convert cover image into a 1-page PDF in memory
        with Image.open(cover_image_path) as im:
            im = ImageOps.exif_transpose(im)
            if im.mode != "RGB":
                im = im.convert("RGB")
            cover_pdf_buf = io.BytesIO()
            im.save(cover_pdf_buf, format="PDF", resolution=150.0)
            cover_pdf_buf.seek(0)

        cover_reader = PdfReader(cover_pdf_buf)
        orig_reader = PdfReader(pdf_path)

        writer = PdfWriter()
        for page in cover_reader.pages:
            writer.add_page(page)
        for page in orig_reader.pages:
            writer.add_page(page)

        if orig_reader.metadata:
            try:
                writer.add_metadata(dict(orig_reader.metadata))
            except Exception:
                pass

        with open(out_path, "wb") as f_out:
            writer.write(f_out)

        # Verify output PDF integrity
        verify_reader = PdfReader(out_path)
        if len(verify_reader.pages) == len(orig_reader.pages) + len(cover_reader.pages):
            return out_path
        logger.warning("PDF cover page verification mismatch; using original PDF.")
    except Exception as exc:
        logger.warning("Failed to prepend PDF cover page: %r", exc)

    return pdf_path
