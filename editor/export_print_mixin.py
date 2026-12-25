from datetime import datetime
import logging
import os
import re
import secrets
import tempfile

import pymupdf as fitz
from PyQt6.QtCore import QBuffer, QByteArray, QIODevice, QRectF, Qt
from PyQt6.QtGui import QColor, QFontMetricsF, QImage, QPageLayout, QPainter
from PyQt6.QtWidgets import QDialog, QFileDialog, QMessageBox

from editor.constants import DPI, PDF_ZOOM
from editor.export_dialog import ExportFinalDialog, format_file_size
from editor.export_helpers import export_text_item_to_page, export_vector_arrow_to_page
from editor.forms_mixin import FormFieldHighlightItem
from editor.pdf_fonts import (
    _measure_unicode_text_length,
    _normalize_page_for_export,
    _resolve_unicode_font_chain,
    _write_unicode_line,
)
from editor.pixmap_items import MovablePixmapItem
from editor.redaction_item import RedactionItem
from editor.text_highlight_items import HighlightItem, MovableTextItem
from editor.viewer_mixin import TextSelectionHighlightItem
from editor.welcome_widget import record_recent_file
from editor.widgets import SearchHighlightItem

logger = logging.getLogger(__name__)


class ExportPrintMixin:
    """Smart filename generation, atomic vector/Unicode PDF export, and high-DPI direct printing."""

    def _build_save_filename(self):
        """Build a suggested filename with suffixes based on modifications."""
        base = self.original_filename if self.original_filename else ""
        if not base:
            return ""

        # Clean up any previously appended editor suffixes without emptying the stem (e.g. '_M.pdf')
        if base.endswith("_MS") and len(base) > 3:
            base = base[:-3]
        elif base.endswith("_M") and len(base) > 2:
            base = base[:-2]

        if self.add_date_to_filename:
            # Match valid ISO-8601 (YYYY-MM-DD) or DD-MM-YYYY / DD-MM-YY / DD_MM date prefixes
            # without false-matching version numbers like '1.2_Spec.pdf' or invalid dates like '99-99_Report.pdf'
            iso_date_re = r"\d{4}[_.\-/](?:0?[1-9]|1[0-2])[_.\-/](?:0?[1-9]|[12]\d|3[01])"
            dmy_full_re = r"(?:0?[1-9]|[12]\d|3[01])[_.\-/](?:0?[1-9]|1[0-2])[_.\-/](?:\d{4}|\d{2})"
            dm_short_re = r"(?:0[1-9]|[12]\d|3[01])[_.\-/](?:0[1-9]|1[0-2])"
            date_prefix_re = rf"^(?:{iso_date_re}|{dmy_full_re}|{dm_short_re})(?=[_.\-\s]|$)"
            has_date = re.match(date_prefix_re, base) is not None
            if not has_date:
                date_prefix = datetime.now().strftime("%d_%m_%Y")
                base = f"{date_prefix}_{base}"

        has_modifications = bool(getattr(self, "pages_modified", False))
        has_signature = False

        for item in self.scene.items():
            if item in self.pdf_bg_items:
                continue
            if item == self.ghost_item:
                continue
            if item is self.highlight_preview_item:
                continue
            if item is getattr(self, "redaction_preview_item", None):
                continue
            if isinstance(item, (SearchHighlightItem, TextSelectionHighlightItem, FormFieldHighlightItem)):
                continue
            # Any user-added element (including highlights/comments/redactions) counts as a modification
            if isinstance(item, (MovableTextItem, MovablePixmapItem, HighlightItem, RedactionItem)):
                has_modifications = True
                if isinstance(item, MovablePixmapItem) and item.type_str == "signature":
                    has_signature = True

        suffix = ""
        if has_modifications:
            suffix += "_M"
        if has_signature:
            suffix += "S"

        return base + suffix + ".pdf"

    def _get_suggested_save_path(self) -> str:
        suggested_name = self._build_save_filename() or "Document.pdf"
        if self.session_save_dir:
            return os.path.join(self.session_save_dir, suggested_name)
        if self.current_pdf_dir:
            return os.path.join(self.current_pdf_dir, suggested_name)
        return suggested_name

    def _has_redactions(self) -> bool:
        if not hasattr(self, "scene") or self.scene is None:
            return False
        return any(isinstance(it, RedactionItem) for it in self.scene.items())

    def _confirm_editable_save_with_redactions(self) -> str:
        """Warn user before saving an editable PDF that contains redactions.

        Returns 'export', 'save_editable', or 'cancel'.
        """
        msg = QMessageBox(self)
        msg.setWindowTitle("Redactions Present")
        msg.setIcon(QMessageBox.Icon.Warning)
        msg.setText(
            "This document contains permanent redaction areas.\n\n"
            "• 'Export Clean Redacted PDF' permanently removes redacted data and strips the embedded original "
            "(safe to share).\n"
            "• 'Save Editable Project' keeps the original PDF embedded so you can still adjust redactions later "
            "(DO NOT share this file)."
        )
        btn_export = msg.addButton("📤 Export Clean Redacted PDF", QMessageBox.ButtonRole.AcceptRole)
        btn_editable = msg.addButton("💾 Save Editable Project", QMessageBox.ButtonRole.ActionRole)
        msg.addButton(QMessageBox.StandardButton.Cancel)
        msg.setDefaultButton(btn_export)
        msg.exec()
        clicked = msg.clickedButton()
        if clicked == btn_export:
            return "export"
        if clicked == btn_editable:
            return "save_editable"
        return "cancel"

    def save_pdf(self):
        if not self.doc:
            return False
        if len(self.doc) == 0:
            QMessageBox.warning(self, "Warning", "Cannot save a PDF with zero pages.")
            return False

        if self._has_redactions():
            choice = self._confirm_editable_save_with_redactions()
            if choice == "export":
                return self.export_final_pdf()
            if choice != "save_editable":
                return False

        # Protect the untouched original file on first save; subsequent Ctrl+S saves directly to last_saved_path
        last_saved = getattr(self, "last_saved_path", None)
        if last_saved:
            if self.save_pdf_to_path(last_saved):
                self.session_save_dir = os.path.dirname(os.path.abspath(last_saved))
                if hasattr(self, "mark_clean"):
                    self.mark_clean()
                return True
            return False

        return self.save_pdf_as(_skip_redaction_warning=True)

    def save_pdf_as(self, *, _skip_redaction_warning: bool = False):
        if not self.doc:
            return False
        if len(self.doc) == 0:
            QMessageBox.warning(self, "Warning", "Cannot save a PDF with zero pages.")
            return False

        if not _skip_redaction_warning and self._has_redactions():
            choice = self._confirm_editable_save_with_redactions()
            if choice == "export":
                return self.export_final_pdf()
            if choice != "save_editable":
                return False

        initial_path = self._get_suggested_save_path()
        file_path, _ = QFileDialog.getSaveFileName(self, "Save PDF", initial_path, "PDF Files (*.pdf)")
        if not file_path:
            return False
        if not file_path.lower().endswith(".pdf"):
            file_path += ".pdf"

        if self.save_pdf_to_path(file_path):
            abs_path = os.path.abspath(file_path)
            self.session_save_dir = os.path.dirname(abs_path)
            self.last_saved_path = abs_path
            self.current_file_path = abs_path
            self.original_filename = os.path.splitext(os.path.basename(abs_path))[0]
            record_recent_file(getattr(self, "settings", None), abs_path)
            if hasattr(self, "mark_clean"):
                self.mark_clean()
            if hasattr(self, "refresh_recent_files_ui"):
                self.refresh_recent_files_ui()
            return True
        return False

    def export_final_pdf(self):
        """Export a clean, share-ready PDF (flat by default, without hidden project attachments)."""
        if not self.doc:
            return False
        if len(self.doc) == 0:
            QMessageBox.warning(self, "Warning", "Cannot export a PDF with zero pages.")
            return False

        has_redactions = self._has_redactions()
        has_forms = bool(hasattr(self, "has_interactive_form_fields") and self.has_interactive_form_fields())
        dlg = ExportFinalDialog(self, has_redactions=has_redactions, has_forms=has_forms)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return False
        opts = dlg.get_options()

        initial_path = self._get_suggested_save_path()
        file_path, _ = QFileDialog.getSaveFileName(self, "Export Clean PDF", initial_path, "PDF Files (*.pdf)")
        if not file_path:
            return False
        if not file_path.lower().endswith(".pdf"):
            file_path += ".pdf"

        ok = self.save_pdf_to_path(
            file_path,
            flatten=True if has_redactions else opts["flatten"],
            scrub_metadata=opts["scrub_metadata"],
            subset_fonts=opts["subset_fonts"],
            compress_images=opts["compress_images"],
            flatten_forms=opts.get("flatten_forms", False),
        )
        if ok:
            abs_path = os.path.abspath(file_path)
            self.session_save_dir = os.path.dirname(abs_path)
            if hasattr(self, "mark_clean"):
                self.mark_clean()
            size_text = ""
            try:
                size_text = f"\nFile size: {format_file_size(os.path.getsize(abs_path))}"
            except OSError:
                pass
            QMessageBox.information(
                self,
                "Export Complete",
                f"Clean PDF exported successfully:\n{abs_path}{size_text}",
            )
            return True
        return False

    def save_pdf_to_path(
        self,
        file_path,
        *,
        flatten: bool = False,
        scrub_metadata: bool = False,
        subset_fonts: bool = True,
        compress_images: dict | None = None,
        page_indices: list[int] | None = None,
        flatten_forms: bool = False,
    ):
        """Export the current PDF and annotations atomically to file_path."""
        if not self.doc or len(self.doc) == 0 or not self.original_pdf_bytes:
            return False

        dpi_y = float(self.logicalDpiY()) if hasattr(self, "logicalDpiY") and self.logicalDpiY() > 0 else 96.0
        tmp_path = None
        out_doc = None
        try:
            out_doc = fitz.open("pdf", self.original_pdf_bytes)

            # Bake any /Rotate (90/180/270) while preserving CropBox so all drawing ops use upright visual coords
            for p_idx in range(len(out_doc)):
                _normalize_page_for_export(out_doc[p_idx])

            page_font_cache = {}

            # Precompute highlight comment layouts (clamped before drawing connector lines) for Z-ordered rendering
            comment_line_map = {}
            comment_box_map = {}
            for hl in self.scene.items():
                if not isinstance(hl, HighlightItem):
                    continue
                if not (getattr(hl, "comment_text", "") and hl.comment_box and hl.comment_line):
                    continue
                hl_page_info = self._get_page_for_item(hl)
                if not hl_page_info or hl_page_info["page_num"] >= len(out_doc):
                    continue
                hl_pnum = hl_page_info["page_num"]
                hl_start_y = hl_page_info["start_y"]
                hl_page = out_doc[hl_pnum]

                c = hl.highlight_color
                hl_fill = (c.redF(), c.greenF(), c.blueF())

                cb_font = hl.comment_box.font()
                cb_fm = QFontMetricsF(cb_font)
                cb_pt = cb_font.pointSizeF() if cb_font.pointSizeF() > 0 else 12.0
                cb_pdf_font_size = cb_pt * (dpi_y / DPI)
                cb_font_chain = _resolve_unicode_font_chain(cb_font.family() or "Arial", cb_font.bold(), cb_font.italic())
                cb_lines = hl.comment_box.toPlainText().split("\n")

                max_text_w = 0.0
                for ln in cb_lines:
                    w = _measure_unicode_text_length(ln, cb_font_chain, cb_pdf_font_size)
                    if w > max_text_w:
                        max_text_w = w

                margin_pdf = 8.0 / PDF_ZOOM
                line_h_pdf = max(cb_fm.lineSpacing(), cb_fm.height(), 1.0) / PDF_ZOOM
                ascent_pdf = cb_fm.ascent() / PDF_ZOOM
                pdf_bw = max_text_w + 2.0 * margin_pdf
                pdf_bh = len(cb_lines) * line_h_pdf + 2.0 * margin_pdf

                b_pos = hl.comment_box.scenePos()
                pdf_bx = b_pos.x() / PDF_ZOOM
                pdf_by = (b_pos.y() - hl_start_y) / PDF_ZOOM

                # Clamp horizontally inside page BEFORE computing connector line endpoint
                if pdf_bx + pdf_bw > hl_page.rect.width:
                    pdf_bx = max(0.0, hl_page.rect.width - pdf_bw - 4.0 / PDF_ZOOM)

                line_obj = hl.comment_line.line()
                l_start = line_obj.p1()
                pdf_lx0 = l_start.x() / PDF_ZOOM
                pdf_ly0 = (l_start.y() - hl_start_y) / PDF_ZOOM
                if pdf_lx0 < pdf_bx:
                    pdf_lx1 = pdf_bx
                elif pdf_lx0 > pdf_bx + pdf_bw:
                    pdf_lx1 = pdf_bx + pdf_bw
                else:
                    pdf_lx1 = pdf_lx0
                pdf_ly1 = pdf_ly0

                comment_line_map[id(hl.comment_line)] = (
                    hl_pnum,
                    fitz.Point(pdf_lx0, pdf_ly0),
                    fitz.Point(pdf_lx1, pdf_ly1),
                    hl_fill,
                )
                comment_box_map[id(hl.comment_box)] = (
                    hl_pnum,
                    fitz.Rect(pdf_bx, pdf_by, pdf_bx + pdf_bw, pdf_by + pdf_bh),
                    cb_lines,
                    cb_font_chain,
                    cb_pdf_font_size,
                    margin_pdf,
                    ascent_pdf,
                    line_h_pdf,
                )

            # Iterate through items in REVERSED order (back to front) to respect exact scene Z-order in PDF export
            redactions_by_page: dict[int, list] = {}
            for item in reversed(self.scene.items()):
                if item in self.pdf_bg_items:
                    continue
                if item == self.ghost_item:
                    continue
                if item is self.highlight_preview_item:
                    continue
                if item is getattr(self, "redaction_preview_item", None):
                    continue
                if item is self.current_drawing_path:
                    continue
                if isinstance(item, (SearchHighlightItem, TextSelectionHighlightItem, FormFieldHighlightItem)):
                    continue

                item_id = id(item)
                if item_id in comment_line_map:
                    c_pnum, lp0, lp1, l_color = comment_line_map[item_id]
                    if abs(lp1.x - lp0.x) >= 1e-3 or abs(lp1.y - lp0.y) >= 1e-3:
                        out_doc[c_pnum].draw_line(lp0, lp1, color=l_color, width=1.5 / PDF_ZOOM)
                    continue

                if item_id in comment_box_map:
                    c_pnum, bg_rect, cb_lines, cb_chain, cb_fs, m_pdf, asc_pdf, lh_pdf = comment_box_map[item_id]
                    c_page = out_doc[c_pnum]
                    c_page.draw_rect(bg_rect, color=(0.4, 0.4, 0.4), fill=(0, 0, 0), fill_opacity=0.85, width=1.0)
                    cur_y = bg_rect.y0 + m_pdf + asc_pdf
                    for ln in cb_lines:
                        _write_unicode_line(
                            c_page,
                            bg_rect.x0 + m_pdf,
                            cur_y,
                            ln,
                            cb_chain,
                            cb_fs,
                            (1, 1, 1),
                            page_font_cache=page_font_cache,
                        )
                        cur_y += lh_pdf
                    continue

                page_info = self._get_page_for_item(item)
                if not page_info or page_info["page_num"] >= len(out_doc):
                    continue  # item is completely outside all page bounds

                page_num = page_info["page_num"]
                start_y = page_info["start_y"]
                page = out_doc[page_num]

                if isinstance(item, RedactionItem):
                    r = item.rect()
                    pos = item.scenePos()
                    x0 = max(0.0, (pos.x() + r.x()) / PDF_ZOOM)
                    y0 = max(0.0, (pos.y() + r.y() - start_y) / PDF_ZOOM)
                    x1 = min(page.rect.width, (pos.x() + r.x() + r.width()) / PDF_ZOOM)
                    y1 = min(page.rect.height, (pos.y() + r.y() + r.height() - start_y) / PDF_ZOOM)
                    if x1 > x0 and y1 > y0:
                        redactions_by_page.setdefault(page_num, []).append(fitz.Rect(x0, y0, x1, y1))
                    continue

                if isinstance(item, MovableTextItem):
                    color = item.defaultTextColor()
                    r, g, b, _ = color.getRgbF()
                    fitz_color = (r, g, b)

                    font = item.font()
                    fm = QFontMetricsF(font)
                    scale = item.scale() if item.scale() > 0 else 1.0
                    pdf_font_size = (item.font_size * scale) * (dpi_y / DPI)

                    is_bold = getattr(item, "font_bold", False)
                    is_italic = getattr(item, "font_italic", False)
                    font_chain = _resolve_unicode_font_chain(
                        getattr(item, "font_family", "Courier New"),
                        bold=is_bold,
                        italic=is_italic,
                    )

                    origin = item.transformOriginPoint()
                    center_scene = item.mapToScene(origin)
                    unrot_tl_x = center_scene.x() - origin.x() * scale
                    unrot_tl_y = center_scene.y() - origin.y() * scale
                    pdf_x = unrot_tl_x / PDF_ZOOM
                    pdf_y = (unrot_tl_y - start_y) / PDF_ZOOM

                    rot = item.rotation()
                    morph = None
                    if rot != 0:
                        cx = center_scene.x() / PDF_ZOOM
                        cy = (center_scene.y() - start_y) / PDF_ZOOM
                        morph = (fitz.Point(cx, cy), fitz.Matrix(-rot))

                    export_text_item_to_page(
                        page,
                        item,
                        pdf_x=pdf_x,
                        pdf_y=pdf_y,
                        fm=fm,
                        scale=scale,
                        pdf_font_size=pdf_font_size,
                        font_chain=font_chain,
                        fitz_color=fitz_color,
                        morph=morph,
                        page_font_cache=page_font_cache,
                    )

                elif isinstance(item, HighlightItem):
                    r = item.rect()
                    tl_scene = item.mapToScene(r.topLeft())
                    br_scene = item.mapToScene(r.bottomRight())
                    pdf_x0 = min(tl_scene.x(), br_scene.x()) / PDF_ZOOM
                    pdf_y0 = (min(tl_scene.y(), br_scene.y()) - start_y) / PDF_ZOOM
                    pdf_x1 = max(tl_scene.x(), br_scene.x()) / PDF_ZOOM
                    pdf_y1 = (max(tl_scene.y(), br_scene.y()) - start_y) / PDF_ZOOM
                    c = item.highlight_color
                    fitz_fill = (c.redF(), c.greenF(), c.blueF())
                    fitz_rect = fitz.Rect(pdf_x0, pdf_y0, pdf_x1, pdf_y1)
                    page.draw_rect(fitz_rect, color=None, fill=fitz_fill, fill_opacity=0.3, width=0)

                elif isinstance(item, MovablePixmapItem):
                    scale_x = getattr(item, "scale_x", 1.0)
                    scale_y = getattr(item, "scale_y", 1.0)
                    avg_scale = (abs(scale_x) + abs(scale_y)) / 2.0
                    rot = item.rotation()

                    # Align directly with MovablePixmapItem's unified T(pos)*T(origin)*R(rot)*S(sx,sy)*T(-origin)
                    origin = item.transformOriginPoint()
                    center_scene = item.mapToScene(origin)
                    unrot_tl_x = center_scene.x() - origin.x() * scale_x
                    unrot_tl_y = center_scene.y() - origin.y() * scale_y
                    pdf_x = unrot_tl_x / PDF_ZOOM
                    pdf_y = (unrot_tl_y - start_y) / PDF_ZOOM

                    morph = None
                    if rot != 0:
                        cx = center_scene.x() / PDF_ZOOM
                        cy = (center_scene.y() - start_y) / PDF_ZOOM
                        morph = (fitz.Point(cx, cy), fitz.Matrix(-rot))

                    if item.type_str in ["rect", "circle", "triangle", "line", "arrow"]:
                        qc = item.color if isinstance(item.color, QColor) else QColor(item.color)
                        fitz_color = (qc.redF(), qc.greenF(), qc.blueF())
                        fill_color = fitz_color if getattr(item, "filled", False) else None
                        raw_bw = float(getattr(item, "border_width", 3))
                        if raw_bw <= 0.0:
                            width = 1.0 / PDF_ZOOM
                        else:
                            stroke_scale = (
                                abs(scale_y)
                                if item.type_str in ("line", "arrow")
                                else min(abs(scale_x), abs(scale_y))
                            )
                            if stroke_scale <= 0.0:
                                stroke_scale = avg_scale if avg_scale > 0.0 else 1.0
                            width = raw_bw * stroke_scale / PDF_ZOOM

                        margin = float(getattr(item, "draw_margin", 5.0))
                        inner_x = pdf_x + (margin * scale_x / PDF_ZOOM)
                        inner_y = pdf_y + (margin * scale_y / PDF_ZOOM)
                        inner_w = 50.0 * scale_x / PDF_ZOOM
                        inner_h = 50.0 * scale_y / PDF_ZOOM
                        inner_rect = fitz.Rect(inner_x, inner_y, inner_x + inner_w, inner_y + inner_h)

                        if item.type_str == "rect":
                            page.draw_rect(inner_rect, color=fitz_color, fill=fill_color, width=width, morph=morph)
                        elif item.type_str == "circle":
                            page.draw_oval(inner_rect, color=fitz_color, fill=fill_color, width=width, morph=morph)
                        elif item.type_str == "triangle":
                            p1 = fitz.Point(inner_rect.x0 + inner_w / 2, inner_rect.y0)
                            p2 = fitz.Point(inner_rect.x1, inner_rect.y1)
                            p3 = fitz.Point(inner_rect.x0, inner_rect.y1)
                            page.draw_polyline(
                                [p1, p2, p3],
                                color=fitz_color,
                                fill=fill_color,
                                width=width,
                                closePath=True,
                                morph=morph,
                            )
                        elif item.type_str == "arrow":
                            export_vector_arrow_to_page(
                                page,
                                inner_x=inner_x,
                                inner_y=inner_y,
                                inner_w=inner_w,
                                inner_h=inner_h,
                                fitz_color=fitz_color,
                                width=width,
                                morph=morph,
                            )
                        elif item.type_str == "line":
                            line_y = pdf_y + ((margin + 25.0) * scale_y / PDF_ZOOM)
                            p1 = fitz.Point(inner_x, line_y)
                            p2 = fitz.Point(inner_x + inner_w, line_y)
                            page.draw_line(p1, p2, color=fitz_color, width=width, morph=morph)
                    elif item.type_str == "brush" and hasattr(item, "drawing_points"):
                        qc = item.color if isinstance(item.color, QColor) else QColor(item.color)
                        fitz_color = (qc.redF(), qc.greenF(), qc.blueF())
                        raw_bw = float(getattr(item, "border_width", 3))
                        if raw_bw <= 0.0:
                            width = 1.0 / PDF_ZOOM
                        else:
                            stroke_scale = min(abs(scale_x), abs(scale_y))
                            if stroke_scale <= 0.0:
                                stroke_scale = avg_scale if avg_scale > 0.0 else 1.0
                            width = raw_bw * stroke_scale / PDF_ZOOM

                        pdf_points = [
                            fitz.Point(pdf_x + (px * scale_x / PDF_ZOOM), pdf_y + (py * scale_y / PDF_ZOOM))
                            for px, py in item.drawing_points
                        ]
                        if len(pdf_points) > 1:
                            page.draw_polyline(
                                pdf_points,
                                color=fitz_color,
                                width=width,
                                lineCap=1,
                                lineJoin=1,
                                morph=morph,
                            )
                    else:
                        pm = item.pixmap()
                        if pm.isNull() or pm.width() <= 0 or pm.height() <= 0:
                            continue

                        pm_rect = QRectF(0.0, 0.0, float(pm.width()), float(pm.height()))
                        if rot == 0:
                            pdf_rect = fitz.Rect(
                                pdf_x,
                                pdf_y,
                                pdf_x + (pm_rect.width() * scale_x) / PDF_ZOOM,
                                pdf_y + (pm_rect.height() * scale_y) / PDF_ZOOM,
                            )
                            export_img = pm.toImage()
                        else:
                            # Render directly through item.sceneTransform() so non-uniform scale + rotation match canvas exactly
                            sb = item.sceneTransform().mapRect(pm_rect)
                            if sb.width() <= 0 or sb.height() <= 0:
                                continue
                            max_dim = max(sb.width(), sb.height())
                            render_factor = min(2.0, 2400.0 / max(max_dim, 1.0))
                            out_w = max(1, int(round(sb.width() * render_factor)))
                            out_h = max(1, int(round(sb.height() * render_factor)))
                            export_img = QImage(out_w, out_h, QImage.Format.Format_ARGB32_Premultiplied)
                            export_img.fill(Qt.GlobalColor.transparent)
                            p = QPainter(export_img)
                            p.setRenderHints(
                                QPainter.RenderHint.Antialiasing
                                | QPainter.RenderHint.SmoothPixmapTransform
                            )
                            p.scale(out_w / sb.width(), out_h / sb.height())
                            p.translate(-sb.x(), -sb.y())
                            p.setTransform(item.sceneTransform(), combine=True)
                            p.drawPixmap(0, 0, pm)
                            p.end()

                            pdf_rect = fitz.Rect(
                                sb.left() / PDF_ZOOM,
                                (sb.top() - start_y) / PDF_ZOOM,
                                sb.right() / PDF_ZOOM,
                                (sb.bottom() - start_y) / PDF_ZOOM,
                            )

                        # Always serialize from in-memory pixmap bytes (never re-read item.img_path from disk)
                        byte_array = QByteArray()
                        buffer = QBuffer(byte_array)
                        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
                        export_img.save(buffer, "PNG")
                        page.insert_image(pdf_rect, stream=bytes(byte_array.data()), keep_proportion=False)

            # Permanently apply all true redactions (destroys underlying PDF text, images, vectors, and overlaid text)
            for r_pnum, r_rects in redactions_by_page.items():
                r_page = out_doc[r_pnum]
                for r_rect in r_rects:
                    r_page.add_redact_annot(r_rect, fill=(0, 0, 0))
                r_page.apply_redactions(
                    images=fitz.PDF_REDACT_IMAGE_PIXELS,
                    graphics=fitz.PDF_REDACT_LINE_ART_REMOVE_IF_TOUCHED,
                    text=fitz.PDF_REDACT_TEXT_REMOVE,
                )

            if page_indices is not None:
                out_doc.select(list(page_indices))

            if flatten_forms:
                try:
                    out_doc.bake(annots=False, widgets=True)
                except Exception:
                    logger.warning("Form flattening skipped due to non-fatal error", exc_info=True)

            if subset_fonts:
                try:
                    out_doc.subset_fonts()
                except Exception:
                    logger.warning("Font subsetting skipped due to non-fatal error", exc_info=True)

            if isinstance(compress_images, dict) and compress_images:
                try:
                    out_doc.rewrite_images(**compress_images)
                except Exception:
                    logger.warning("Image compression skipped due to non-fatal error", exc_info=True)

            existing_embs = set(out_doc.embfile_names())
            for emb_name in ("original_pdf", "editor_state"):
                if emb_name in existing_embs:
                    out_doc.embfile_del(emb_name)
            if not flatten:
                state_json = self.get_state()
                out_doc.embfile_add("original_pdf", self.original_pdf_bytes, filename="original.pdf")
                out_doc.embfile_add("editor_state", state_json.encode("utf-8"), filename="state.json")

            if scrub_metadata:
                try:
                    out_doc.scrub(
                        attached_files=False,
                        clean_pages=False,
                        embedded_files=False,
                        hidden_text=False,
                        javascript=False,
                        metadata=True,
                        redactions=False,
                        redact_images=0,
                        remove_links=False,
                        reset_fields=False,
                        reset_responses=False,
                        thumbnails=True,
                        xml_metadata=True,
                    )
                except Exception:
                    logger.warning("Metadata scrubbing skipped due to non-fatal error", exc_info=True)

            target_dir = os.path.dirname(os.path.abspath(file_path)) or "."
            os.makedirs(target_dir, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(prefix=".save_", suffix=".pdf.tmp", dir=target_dir)
            os.close(fd)
            save_kwargs = {"garbage": 4, "deflate": True}
            pdf_pw = getattr(self, "pdf_password", None)
            enc_method = getattr(self, "pdf_encryption_method", None) or fitz.PDF_ENCRYPT_AES_256
            enc_perms = getattr(self, "pdf_permissions", None)
            auth_level = int(getattr(self, "pdf_auth_level", 0) or 0)
            if pdf_pw:
                owner_pw = pdf_pw if auth_level >= 4 else secrets.token_urlsafe(24)
                save_kwargs.update(
                    {
                        "encryption": enc_method,
                        "user_pw": pdf_pw,
                        "owner_pw": owner_pw,
                    }
                )
                if isinstance(enc_perms, int):
                    save_kwargs["permissions"] = enc_perms
            elif getattr(self, "pdf_owner_only_encrypted", False):
                if (
                    not getattr(self, "pdf_security_modified", False)
                    and bool((getattr(out_doc, "metadata", None) or {}).get("encryption"))
                ):
                    save_kwargs["encryption"] = fitz.PDF_ENCRYPT_KEEP
                else:
                    save_kwargs.update(
                        {
                            "encryption": enc_method,
                            "user_pw": "",
                            "owner_pw": secrets.token_urlsafe(24),
                        }
                    )
                    if isinstance(enc_perms, int):
                        save_kwargs["permissions"] = enc_perms
            out_doc.save(tmp_path, **save_kwargs)
            out_doc.close()
            out_doc = None
            os.replace(tmp_path, file_path)
            tmp_path = None
            return True
        except Exception as e:
            logger.error(f"Failed to save PDF to '{file_path}': {e}", exc_info=True)
            if out_doc is not None:
                try:
                    out_doc.close()
                except Exception:
                    pass
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            QMessageBox.critical(self, "Error Saving PDF", f"Could not save PDF file:\n{file_path}\n\n{e}")
            return False

    def _build_printer(self):
        from PyQt6.QtPrintSupport import QPrinter

        printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        printer.setDocName(self.original_filename or "Document")
        return printer

    def print_preview_pdf(self):
        """Show a native Print Preview dialog before sending pages to a printer."""
        if not self.doc or not self.page_rects:
            return
        from PyQt6.QtPrintSupport import QPrintPreviewDialog

        printer = self._build_printer()
        preview = QPrintPreviewDialog(printer, self)
        preview.setWindowTitle("Print Preview — Minimal PDF Editor")
        preview.resize(1000, 760)
        preview.paintRequested.connect(lambda pr: self._render_document_to_printer(pr))
        preview.exec()

    def print_pdf(self):
        if not self.doc or not self.page_rects:
            return

        from PyQt6.QtPrintSupport import QPrintDialog, QPrinter

        printer = self._build_printer()
        dialog = QPrintDialog(printer, self)
        dialog.setMinMax(1, len(self.page_rects))
        if dialog.exec() != QPrintDialog.DialogCode.Accepted:
            return

        total_pages = len(self.page_rects)
        pr_range = printer.printRange()
        if pr_range == QPrinter.PrintRange.PageRange:
            start_p = min(total_pages, max(1, printer.fromPage())) if printer.fromPage() > 0 else 1
            end_p = min(total_pages, max(1, printer.toPage())) if printer.toPage() > 0 else total_pages
            if start_p > end_p:
                start_p, end_p = end_p, start_p
            page_indices = list(range(start_p - 1, end_p))
        elif pr_range == QPrinter.PrintRange.CurrentPage:
            cur_idx = max(0, min(total_pages - 1, self._get_current_page_index()))
            page_indices = [cur_idx]
        else:
            page_indices = list(range(total_pages))

        if printer.pageOrder() == QPrinter.PageOrder.LastPageFirst:
            page_indices.reverse()
        self._render_document_to_printer(printer, page_indices=page_indices)

    def _render_document_to_printer(self, printer, page_indices: list[int] | None = None):
        if not self.doc or not self.page_rects:
            return
        if page_indices is None:
            page_indices = list(range(len(self.page_rects)))
        if not page_indices:
            return

        # Save selection and overlay visibility before printing
        selected_items = list(self.scene.selectedItems())
        self.scene.clearSelection()

        ghost_visible = False
        preview_visible = False
        redact_preview_visible = False
        drawing_visible = False
        if self.ghost_item:
            ghost_visible = self.ghost_item.isVisible()
            self.ghost_item.setVisible(False)
        if self.highlight_preview_item:
            preview_visible = self.highlight_preview_item.isVisible()
            self.highlight_preview_item.setVisible(False)
        if getattr(self, "redaction_preview_item", None):
            redact_preview_visible = self.redaction_preview_item.isVisible()
            self.redaction_preview_item.setVisible(False)
        if self.current_drawing_path:
            drawing_visible = self.current_drawing_path.isVisible()
            self.current_drawing_path.setVisible(False)
        redaction_items = [it for it in self.scene.items() if isinstance(it, RedactionItem)]
        for rit in redaction_items:
            rit.set_print_mode(True)
        search_items_to_restore = []
        for item in (
            *getattr(self, "search_highlight_items", []),
            *getattr(self, "_text_select_items", []),
            *getattr(self, "_form_highlight_items", []),
        ):
            if item.isVisible():
                search_items_to_restore.append(item)
                item.setVisible(False)
        if hasattr(self, "floating_menu"):
            self.floating_menu.hide()
        if hasattr(self, "multi_select_menu"):
            self.multi_select_menu.hide()

        painter = QPainter()
        try:
            # Configure first page orientation before opening the painter
            first_page = self.doc[self.page_rects[page_indices[0]]["page_num"]]
            first_orient = (
                QPageLayout.Orientation.Landscape
                if first_page.rect.width > first_page.rect.height
                else QPageLayout.Orientation.Portrait
            )
            printer.setPageOrientation(first_orient)

            if not painter.begin(printer):
                logger.warning("QPainter.begin(printer) failed; print job aborted.")
                QMessageBox.warning(self, "Print Failed", "Could not start printing to the selected printer.")
                return

            painter.setRenderHints(
                QPainter.RenderHint.Antialiasing
                | QPainter.RenderHint.TextAntialiasing
                | QPainter.RenderHint.SmoothPixmapTransform
            )

            print_render_scale = 2.0
            for out_idx, rect_idx in enumerate(page_indices):
                p_rect = self.page_rects[rect_idx]
                page_num = p_rect["page_num"]
                page = self.doc[page_num]
                p_width = page.rect.width
                p_height = page.rect.height

                page_orient = (
                    QPageLayout.Orientation.Landscape
                    if p_width > p_height
                    else QPageLayout.Orientation.Portrait
                )
                if out_idx > 0:
                    printer.setPageOrientation(page_orient)
                    if not printer.newPage():
                        raise RuntimeError("Printer rejected newPage() during multi-page print.")

                # Lazily upgrade ONLY the currently printed page to 300 DPI (and always force light mode!)
                bg_item = self.pdf_bg_items[page_num] if 0 <= page_num < len(self.pdf_bg_items) else None
                saved_pm = None
                saved_tf = None
                needs_print_rerender = bool(getattr(self, "dark_page_mode", False)) or (
                    self._page_rendered_scales.get(page_num, 0.0) < print_render_scale
                )
                if bg_item is not None and needs_print_rerender:
                    saved_pm = bg_item.pixmap()
                    saved_tf = bg_item.transform()
                    hi_pm, base_w, base_h, _ = self._render_page_pixmap(
                        page, render_scale=print_render_scale, ignore_dark_mode=True
                    )
                    self._apply_page_pixmap_to_item(bg_item, hi_pm, base_w, base_h)

                try:
                    scene_rect = QRectF(0, p_rect["start_y"], p_width * PDF_ZOOM, p_height * PDF_ZOOM)
                    # QPainter on non-fullPage QPrinter already has origin (0, 0) at printable margin top-left
                    printer_rect = printer.pageLayout().paintRectPixels(printer.resolution())
                    target_rect = (
                        QRectF(printer_rect)
                        if printer.fullPage()
                        else QRectF(0.0, 0.0, float(printer_rect.width()), float(printer_rect.height()))
                    )
                    self.scene.render(painter, target_rect, scene_rect)
                finally:
                    if bg_item is not None and saved_pm is not None:
                        bg_item.setPixmap(saved_pm)
                        bg_item.setTransform(saved_tf)
        except Exception as e:
            logger.error(f"Printing failed: {e}", exc_info=True)
            QMessageBox.critical(self, "Print Error", f"An error occurred while printing:\n{e}")
        finally:
            if painter.isActive():
                painter.end()
            for item in selected_items:
                try:
                    if item.scene() == self.scene:
                        item.setSelected(True)
                except RuntimeError:
                    pass
            if self.ghost_item:
                try:
                    self.ghost_item.setVisible(ghost_visible)
                except RuntimeError:
                    pass
            if self.highlight_preview_item:
                try:
                    self.highlight_preview_item.setVisible(preview_visible)
                except RuntimeError:
                    pass
            if getattr(self, "redaction_preview_item", None):
                try:
                    self.redaction_preview_item.setVisible(redact_preview_visible)
                except RuntimeError:
                    pass
            for rit in redaction_items:
                try:
                    rit.set_print_mode(False)
                except RuntimeError:
                    pass
            if self.current_drawing_path:
                try:
                    self.current_drawing_path.setVisible(drawing_visible)
                except RuntimeError:
                    pass
            for item in search_items_to_restore:
                try:
                    item.setVisible(True)
                except RuntimeError:
                    pass
