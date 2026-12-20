#!/usr/bin/env python3
"""
PRIME SRC v8.2+ — Video & PDF Custom Thumbnail and PDF Cover Page Tools

Applied ONLY in Download -> Upload -> Save workflows (never in Direct Save,
Reference Save, or direct forwarding).
"""

import io
import logging
import os
from typing import Any, Dict, Optional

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


def prepend_pdf_cover_page_ex(
    pdf_path: str,
    cover_image_path: str,
    out_path: str,
) -> Dict[str, Any]:
    """Prepend `cover_image_path` as Page 1 of `pdf_path` and write to `out_path`.

    Returns a structured status dict:
        {"ok": bool, "out_path": str, "orig_pages": int, "final_pages": int, "error": str}
    - Handles empty-password / owner-restricted PDFs via `decrypt("")`.
    - Safely copies original metadata without failing the cover merge.
    - Verifies actual output PDF page count (`final_pages == orig_pages + cover_pages`).
    - Never silently reports success on failure.
    """
    if not pdf_path or not os.path.isfile(pdf_path):
        return {"ok": False, "out_path": pdf_path, "orig_pages": 0, "final_pages": 0, "error": "pdf_file_missing"}
    if not cover_image_path or not os.path.isfile(cover_image_path):
        return {"ok": False, "out_path": pdf_path, "orig_pages": 0, "final_pages": 0, "error": "cover_image_missing"}
    if not PIL_AVAILABLE:
        logger.warning("Pillow unavailable; skipping PDF cover page.")
        return {"ok": False, "out_path": pdf_path, "orig_pages": 0, "final_pages": 0, "error": "pillow_unavailable"}
    if not PYPDF_AVAILABLE:
        logger.warning("pypdf unavailable; skipping PDF cover page.")
        return {"ok": False, "out_path": pdf_path, "orig_pages": 0, "final_pages": 0, "error": "pypdf_unavailable"}

    orig_pages = 0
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

        # Handle encrypted / copy-restricted PDFs that allow empty user password
        if getattr(orig_reader, "is_encrypted", False):
            try:
                dec_res = orig_reader.decrypt("")
                if dec_res == 0:
                    return {
                        "ok": False,
                        "out_path": pdf_path,
                        "orig_pages": 0,
                        "final_pages": 0,
                        "error": "pdf_password_protected",
                    }
            except Exception as dec_exc:
                return {
                    "ok": False,
                    "out_path": pdf_path,
                    "orig_pages": 0,
                    "final_pages": 0,
                    "error": f"pdf_decrypt_failed:{type(dec_exc).__name__}",
                }

        orig_pages = len(orig_reader.pages)
        cover_pages = len(cover_reader.pages)

        writer = PdfWriter()
        for page in cover_reader.pages:
            writer.add_page(page)
        for page in orig_reader.pages:
            writer.add_page(page)

        if orig_reader.metadata:
            try:
                safe_meta = {}
                for k, v in dict(orig_reader.metadata).items():
                    if isinstance(k, str) and k.startswith("/") and v is not None:
                        safe_meta[k] = str(v)
                if safe_meta:
                    writer.add_metadata(safe_meta)
            except Exception:
                pass

        with open(out_path, "wb") as f_out:
            writer.write(f_out)

        # Verify output PDF integrity and page count
        verify_reader = PdfReader(out_path)
        final_pages = len(verify_reader.pages)
        if final_pages == orig_pages + cover_pages:
            return {
                "ok": True,
                "out_path": out_path,
                "orig_pages": orig_pages,
                "final_pages": final_pages,
                "error": "",
            }

        logger.warning(
            "PDF cover page verification mismatch (%s != %s + %s); using original PDF.",
            final_pages, orig_pages, cover_pages,
        )
        return {
            "ok": False,
            "out_path": pdf_path,
            "orig_pages": orig_pages,
            "final_pages": final_pages,
            "error": f"page_count_mismatch:{final_pages}!={orig_pages + cover_pages}",
        }
    except Exception as exc:
        err_msg = f"{type(exc).__name__}: {exc}"
        logger.warning("Failed to prepend PDF cover page: %s", err_msg)
        return {
            "ok": False,
            "out_path": pdf_path,
            "orig_pages": orig_pages,
            "final_pages": 0,
            "error": err_msg[:180],
        }


def prepend_pdf_cover_page(
    pdf_path: str,
    cover_image_path: str,
    out_path: str,
) -> str:
    """Backward-compatible wrapper returning `out_path` on success or `pdf_path` on failure."""
    res = prepend_pdf_cover_page_ex(pdf_path, cover_image_path, out_path)
    return res["out_path"] if res.get("ok") else pdf_path
