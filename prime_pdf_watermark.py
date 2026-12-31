"""PRIME GHOST PDF watermark: a clickable colour strip on EVERY page (uses pypdf only).

Same look as the reference rename bot: a 30 pt strip is ADDED above the page
(the page grows, existing content is never covered or re-rendered), bold white
centred text, whole strip opens the link. Rotated pages get the strip on the
side that is visually on top, so existing links/annotations stay where they are.
"""

import logging

from pypdf import PageObject, PdfReader, PdfWriter
from pypdf.annotations import Link
from pypdf.generic import (ArrayObject, DecodedStreamObject, DictionaryObject, NameObject,
                           NumberObject, RectangleObject)

logger = logging.getLogger(__name__)

STRIP = 30.0
FONT_SIZE = 13.0

PRESETS = (
    ("#25D366", "🟢 Green"), ("#1E88E5", "🔵 Blue"), ("#E53935", "🔴 Red"), ("#FB8C00", "🟠 Orange"),
    ("#8E24AA", "🟣 Purple"), ("#000000", "⚫ Black"), ("#6D4C41", "🟤 Brown"), ("#00897B", "💠 Teal"),
)

# Helvetica-Bold advance widths (1/1000 em) for ASCII 32..126 (standard AFM).
_WIDTHS = (
    278, 333, 474, 556, 556, 889, 722, 238, 333, 333, 389, 584, 278, 333, 278, 278,
    556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 333, 333, 584, 584, 584, 611,
    975, 722, 722, 722, 722, 667, 611, 778, 722, 278, 556, 722, 611, 833, 722, 778,
    667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 333, 278, 333, 584, 556,
    333, 556, 611, 556, 611, 556, 333, 611, 611, 278, 278, 556, 278, 889, 611, 611,
    611, 611, 389, 556, 333, 611, 556, 778, 556, 556, 500, 389, 280, 389, 584,
)


def unsupported_chars(text):
    """Characters the built-in PDF font cannot draw (emoji, Hindi ...)."""
    bad = []
    for ch in text:
        try:
            ch.encode("cp1252")
        except UnicodeEncodeError:
            bad.append(ch)
    return "".join(dict.fromkeys(bad))


def _rgb(hex_color):
    h = hex_color.lstrip("#")
    return tuple(int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4))


def _text_width(data, size):
    return sum(_WIDTHS[b - 32] if 32 <= b <= 126 else 556 for b in data) * size / 1000.0


def _strip_geometry(box, rotation):
    """-> (matrix mapping banner coords (u right, v up) to page, banner width, new box, link rect)."""
    x0, y0, x1, y1 = box
    if rotation == 90:
        return (0, 1, -1, 0, x0, y0), y1 - y0, (x0 - STRIP, y0, x1, y1), (x0 - STRIP, y0, x0, y1)
    if rotation == 180:
        return (-1, 0, 0, -1, x1, y0), x1 - x0, (x0, y0 - STRIP, x1, y1), (x0, y0 - STRIP, x1, y0)
    if rotation == 270:
        return (0, -1, 1, 0, x1, y1), y1 - y0, (x0, y0, x1 + STRIP, y1), (x1, y0, x1 + STRIP, y1)
    return (1, 0, 0, 1, x0, y1), x1 - x0, (x0, y0, x1, y1 + STRIP), (x0, y1, x1, y1 + STRIP)


def apply_watermark(src_path, dst_path, text, url="", color="#25D366"):
    """Write `dst_path` = `src_path` plus the strip on every page. Returns the page count."""
    text, url = (text or "").strip(), (url or "").strip()
    if not text:
        raise ValueError("watermark text is empty")
    reader = PdfReader(src_path)
    if reader.is_encrypted and not reader.decrypt(""):
        raise ValueError("PDF is password protected")
    writer = PdfWriter(clone_from=reader)
    data = text.encode("cp1252", "replace")
    literal = data.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")
    r, g, b = _rgb(color)
    font = writer._add_object(DictionaryObject({
        NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica-Bold"),
        NameObject("/Encoding"): NameObject("/WinAnsiEncoding")}))

    links = []
    for index, page in enumerate(writer.pages):
        crop = page.cropbox
        box = (float(crop.left), float(crop.bottom), float(crop.right), float(crop.top))
        rotation = int(page.get("/Rotate", 0) or 0) % 360
        matrix, width, new_box, link_rect = _strip_geometry(box, rotation)
        size = min(FONT_SIZE, max(4.0, FONT_SIZE * (width - 12) / max(1.0, _text_width(data, FONT_SIZE))))
        start = (width - _text_width(data, size)) / 2.0

        page.mediabox = RectangleObject(new_box)
        page.cropbox = RectangleObject(new_box)
        for name in ("/TrimBox", "/ArtBox", "/BleedBox"):
            if name in page:
                del page[NameObject(name)]

        stream = DecodedStreamObject()
        stream.set_data(
            (f"q {' '.join(f'{v:.3f}' for v in matrix)} cm {r:.4f} {g:.4f} {b:.4f} rg "
             f"0 0 {width:.3f} {STRIP} re f BT /PGWM {size:.2f} Tf 1 1 1 rg "
             f"{start:.3f} {(STRIP - size) / 2 + size * 0.14:.3f} Td (").encode("ascii")
            + literal + b") Tj ET Q")
        overlay = PageObject.create_blank_page(None, 1, 1)
        overlay.mediabox = RectangleObject(new_box)
        overlay[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/PGWM"): font})})
        overlay[NameObject("/Contents")] = stream
        page.merge_page(overlay, over=True)                # wraps the original content in q/Q
        links.append((index, link_rect))

    if url:
        for index, rect in links:
            link = Link(rect=rect, url=url)
            link[NameObject("/Border")] = ArrayObject([NumberObject(0)] * 3)
            writer.add_annotation(index, link)
    with open(dst_path, "wb") as handle:
        writer.write(handle)
    return len(links)
