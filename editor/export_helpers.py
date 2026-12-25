"""Vector PDF export helpers for text whiteout backgrounds, text alignment, and arrows."""

import pymupdf as fitz
from PyQt6.QtGui import QColor

from editor.constants import PDF_ZOOM
from editor.pdf_fonts import _measure_unicode_text_length, _write_unicode_line


def export_text_item_to_page(
    page,
    item,
    *,
    pdf_x: float,
    pdf_y: float,
    fm,
    scale: float,
    pdf_font_size: float,
    font_chain,
    fitz_color: tuple[float, float, float],
    morph,
    page_font_cache: dict,
) -> None:
    """Render a MovableTextItem with optional whiteout background box and left/center/right alignment."""
    text = item.toPlainText()
    lines = text.split("\n")
    is_underline = getattr(item, "font_underline", False)
    alignment = getattr(item, "text_alignment", "left")
    bg_color = getattr(item, "bg_color", None)

    # Precompute line widths in PDF points for alignment and background sizing
    line_widths: list[float] = []
    char_adv_list: list[list[float] | None] = []
    for line_text in lines:
        if item.letter_spacing == 0.0:
            w = _measure_unicode_text_length(line_text, font_chain, pdf_font_size)
            line_widths.append(w)
            char_adv_list.append(None)
        else:
            advs = [(fm.horizontalAdvance(ch) * scale) / PDF_ZOOM for ch in line_text]
            line_widths.append(sum(advs))
            char_adv_list.append(advs)

    br = item.boundingRect()
    box_w_pdf = max((br.width() * scale) / PDF_ZOOM, max(line_widths) if line_widths else 0.0)
    box_h_pdf = max((br.height() * scale) / PDF_ZOOM, (len(lines) * fm.lineSpacing() * scale) / PDF_ZOOM)

    if isinstance(bg_color, QColor) and bg_color.isValid():
        bg_rect = fitz.Rect(pdf_x, pdf_y, pdf_x + box_w_pdf, pdf_y + box_h_pdf)
        bg_fill = (bg_color.redF(), bg_color.greenF(), bg_color.blueF())
        page.draw_rect(bg_rect, color=None, fill=bg_fill, width=0, morph=morph)

    for i, line_text in enumerate(lines):
        line_w = line_widths[i]
        if alignment == "center":
            line_x = pdf_x + max(0.0, (box_w_pdf - line_w) / 2.0)
        elif alignment == "right":
            line_x = pdf_x + max(0.0, box_w_pdf - line_w)
        else:
            line_x = pdf_x

        line_ascent_scene = (fm.ascent() + i * fm.lineSpacing()) * scale
        line_pdf_y = pdf_y + (line_ascent_scene / PDF_ZOOM)

        _write_unicode_line(
            page,
            line_x,
            line_pdf_y,
            line_text,
            font_chain,
            pdf_font_size,
            fitz_color,
            morph=morph,
            char_advances=char_adv_list[i],
            page_font_cache=page_font_cache,
        )

        if is_underline and line_text:
            underline_y_scene = (fm.ascent() + 2 + i * fm.lineSpacing()) * scale
            underline_pdf_y = pdf_y + (underline_y_scene / PDF_ZOOM)
            page.draw_line(
                fitz.Point(line_x, underline_pdf_y),
                fitz.Point(line_x + line_w, underline_pdf_y),
                color=fitz_color,
                width=1.0 * scale / PDF_ZOOM,
                morph=morph,
            )


def export_vector_arrow_to_page(
    page,
    *,
    inner_x: float,
    inner_y: float,
    inner_w: float,
    inner_h: float,
    fitz_color: tuple[float, float, float],
    width: float,
    morph,
) -> None:
    """Draw a crisp native vector arrow (shaft + filled arrowhead) inside inner_rect."""
    mid_y = inner_y + inner_h / 2.0
    head_len = inner_w * (14.0 / 50.0)
    head_half_h = inner_h * (9.0 / 50.0)

    tip = fitz.Point(inner_x + inner_w, mid_y)
    shaft_end = fitz.Point(inner_x + inner_w - head_len * 0.7, mid_y)
    shaft_start = fitz.Point(inner_x, mid_y)
    wing_top = fitz.Point(inner_x + inner_w - head_len, mid_y - head_half_h)
    wing_bot = fitz.Point(inner_x + inner_w - head_len, mid_y + head_half_h)

    page.draw_line(shaft_start, shaft_end, color=fitz_color, width=width, morph=morph)
    page.draw_polyline(
        [tip, wing_top, wing_bot],
        color=fitz_color,
        fill=fitz_color,
        width=max(0.5, width * 0.3),
        closePath=True,
        morph=morph,
    )
