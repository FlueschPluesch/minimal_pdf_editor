"""Base-PDF text selection & copy, clickable PDF links, and foreign sticky-note popups."""

import logging
from urllib.parse import urlsplit
import webbrowser

import pymupdf as fitz
from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import QColor, QPen
from PyQt6.QtWidgets import QApplication, QGraphicsRectItem, QLineEdit, QMessageBox, QPlainTextEdit, QToolTip

from editor.constants import PDF_ZOOM
from editor.forms_mixin import FormFieldHighlightItem
from editor.text_highlight_items import MovableTextItem

logger = logging.getLogger(__name__)

_SAFE_EXTERNAL_SCHEMES = {"http", "https", "mailto"}


class TextSelectionHighlightItem(QGraphicsRectItem):
    """Transient visual highlight for base-PDF text selection (never saved or printed)."""

    def __init__(self, rect: QRectF):
        super().__init__(rect)
        self.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.setAcceptHoverEvents(False)
        self.setFlags(QGraphicsRectItem.GraphicsItemFlag(0))
        self.setZValue(4900.0)
        self.setBrush(QColor(0, 122, 204, 110))
        self.setPen(QPen(Qt.PenStyle.NoPen))


def is_safe_external_link(uri: str) -> bool:
    """Return True only for safe external link schemes (http, https, mailto)."""
    if not uri or not isinstance(uri, str):
        return False
    stripped = uri.strip()
    if not stripped or any(ord(ch) < 32 for ch in stripped):
        return False
    try:
        parsed = urlsplit(stripped)
    except ValueError:
        return False
    return parsed.scheme.lower() in _SAFE_EXTERNAL_SCHEMES


class ViewerInteractionMixin:
    """Native PDF viewer ergonomics: text copy, clickable hyperlinks, and foreign annotation notes."""

    def _init_viewer_interaction_state(self):
        self._pdf_link_rects: list[dict] = []
        self._pdf_foreign_notes: list[dict] = []
        self._page_words_cache: dict[int, list] = {}
        self._text_select_start: QPointF | None = None
        self._text_select_items: list[TextSelectionHighlightItem] = []
        self._selected_pdf_text: str = ""

    def clear_pdf_text_selection(self):
        """Remove transient base-PDF text selection rectangles."""
        for it in list(getattr(self, "_text_select_items", [])):
            self._safe_remove_scene_item(it)
        self._text_select_items = []
        self._text_select_start = None
        self._selected_pdf_text = ""

    def activate_text_select(self):
        if not self.doc:
            self._sync_tool_button_states()
            return
        if self.current_tool == "text_select":
            self.cancel_active_tool()
            return
        self.cancel_active_tool()
        self.scene.clearSelection()
        self.current_tool = "text_select"
        self._sync_tool_button_states()
        self.view.viewport().setCursor(Qt.CursorShape.IBeamCursor)
        self.view.setFocus()

    def _refresh_viewer_overlays(self):
        """Extract clickable links and foreign sticky notes from self.doc for hover/click handling."""
        self.clear_pdf_text_selection()
        self._pdf_link_rects = []
        self._pdf_foreign_notes = []
        self._page_words_cache = {}
        if not self.doc or not self.page_rects:
            return

        for p_info in self.page_rects:
            pnum = p_info["page_num"]
            start_y = float(p_info["start_y"])
            if pnum < 0 or pnum >= len(self.doc):
                continue
            page = self.doc[pnum]
            try:
                for link in page.get_links():
                    lrect = link.get("from")
                    if lrect is None:
                        continue
                    r = fitz.Rect(lrect)
                    if r.is_empty:
                        continue
                    scene_rect = QRectF(
                        r.x0 * PDF_ZOOM,
                        start_y + r.y0 * PDF_ZOOM,
                        r.width * PDF_ZOOM,
                        r.height * PDF_ZOOM,
                    )
                    kind = link.get("kind")
                    if kind == fitz.LINK_GOTO and isinstance(link.get("page"), int):
                        self._pdf_link_rects.append(
                            {
                                "rect": scene_rect,
                                "kind": "goto",
                                "target_page": int(link["page"]),
                                "tooltip": f"Go to page {int(link['page']) + 1}",
                            }
                        )
                    elif kind == fitz.LINK_URI and link.get("uri"):
                        uri = str(link["uri"]).strip()
                        if is_safe_external_link(uri):
                            self._pdf_link_rects.append(
                                {
                                    "rect": scene_rect,
                                    "kind": "uri",
                                    "uri": uri,
                                    "tooltip": f"Open link: {uri}",
                                }
                            )
            except Exception:
                logger.debug(f"Could not inspect links on page {pnum}", exc_info=True)

            try:
                for annot in page.annots() or []:
                    info = annot.info or {}
                    content = (info.get("content") or "").strip()
                    if not content:
                        continue
                    ar = fitz.Rect(annot.rect)
                    if ar.is_empty:
                        continue
                    scene_rect = QRectF(
                        ar.x0 * PDF_ZOOM,
                        start_y + ar.y0 * PDF_ZOOM,
                        max(18.0, ar.width * PDF_ZOOM),
                        max(18.0, ar.height * PDF_ZOOM),
                    )
                    author = (info.get("title") or "").strip()
                    self._pdf_foreign_notes.append(
                        {
                            "rect": scene_rect,
                            "author": author,
                            "content": content,
                            "page_num": pnum,
                        }
                    )
            except Exception:
                logger.debug(f"Could not inspect annotations on page {pnum}", exc_info=True)

    def _hit_test_pdf_link(self, scene_pos: QPointF) -> dict | None:
        for entry in getattr(self, "_pdf_link_rects", []):
            if entry["rect"].contains(scene_pos):
                return entry
        return None

    def _hit_test_foreign_note(self, scene_pos: QPointF) -> dict | None:
        for entry in getattr(self, "_pdf_foreign_notes", []):
            if entry["rect"].contains(scene_pos):
                return entry
        return None

    def handle_viewer_hover(self, scene_pos: QPointF, global_pos) -> bool:
        """Update cursor & tooltip when hovering over PDF links or foreign sticky notes."""
        if self.current_tool is not None or not self.doc:
            return False

        # Do not override cursor if hovering over an interactive user annotation
        for it in self.scene.items(scene_pos):
            if it not in self.pdf_bg_items and not isinstance(it, (TextSelectionHighlightItem, FormFieldHighlightItem)):
                return False

        if hasattr(self, "handle_form_hover") and self.handle_form_hover(scene_pos, global_pos):
            return True

        link = self._hit_test_pdf_link(scene_pos)
        if link is not None:
            self.view.viewport().setCursor(Qt.CursorShape.PointingHandCursor)
            QToolTip.showText(global_pos, link["tooltip"], self.view.viewport())
            return True

        note = self._hit_test_foreign_note(scene_pos)
        if note is not None:
            self.view.viewport().setCursor(Qt.CursorShape.WhatsThisCursor)
            preview = note["content"] if len(note["content"]) <= 180 else note["content"][:177] + "..."
            tip = f"💬 {note['author']}: {preview}" if note["author"] else f"💬 {preview}"
            QToolTip.showText(global_pos, tip, self.view.viewport())
            return True

        if self.view.viewport().cursor().shape() in (
            Qt.CursorShape.PointingHandCursor,
            Qt.CursorShape.WhatsThisCursor,
        ):
            self.view.viewport().setCursor(Qt.CursorShape.ArrowCursor)
        return False

    def handle_viewer_click(self, scene_pos: QPointF) -> bool:
        """Activate clicked PDF form field, link, or foreign sticky note popup."""
        if self.current_tool is not None or not self.doc:
            return False

        for it in self.scene.items(scene_pos):
            if it not in self.pdf_bg_items and not isinstance(it, (TextSelectionHighlightItem, FormFieldHighlightItem)):
                return False

        if hasattr(self, "handle_form_click") and self.handle_form_click(scene_pos):
            return True

        link = self._hit_test_pdf_link(scene_pos)
        if link is not None:
            if link["kind"] == "goto":
                self.jump_to_page(link["target_page"])
                return True
            if link["kind"] == "uri":
                uri = link["uri"]
                reply = QMessageBox.question(
                    self,
                    "Open External Link",
                    f"Open this external link in your browser?\n\n{uri}",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                )
                if reply == QMessageBox.StandardButton.Yes:
                    webbrowser.open(uri)
                return True

        note = self._hit_test_foreign_note(scene_pos)
        if note is not None:
            header = f"Note by {note['author']}" if note["author"] else "PDF Note"
            QMessageBox.information(self, header, note["content"])
            return True
        return False

    def _get_page_words(self, page_num: int) -> list:
        cache = getattr(self, "_page_words_cache", {})
        if page_num not in cache:
            try:
                # PyMuPDF get_text("words"): (x0, y0, x1, y1, word, block_no, line_no, word_no)
                cache[page_num] = list(self.doc[page_num].get_text("words"))
            except Exception:
                cache[page_num] = []
        return cache[page_num]

    def start_text_selection(self, scene_pos: QPointF):
        self.clear_pdf_text_selection()
        self._text_select_start = QPointF(scene_pos)

    def update_text_selection(self, scene_pos: QPointF):
        start = getattr(self, "_text_select_start", None)
        if start is None or not self.doc or not self.page_rects:
            return

        for it in list(self._text_select_items):
            self._safe_remove_scene_item(it)
        self._text_select_items = []
        self._selected_pdf_text = ""

        sel_rect = QRectF(
            min(start.x(), scene_pos.x()),
            min(start.y(), scene_pos.y()),
            max(1.0, abs(scene_pos.x() - start.x())),
            max(1.0, abs(scene_pos.y() - start.y())),
        )

        # Group selected words cleanly by (page_num, block_no, line_no) for readable copy output
        line_groups: dict[tuple[int, int, int], list[tuple[float, str]]] = {}
        for p_info in self.page_rects:
            pnum = p_info["page_num"]
            start_y = float(p_info["start_y"])
            p_bot = start_y + float(p_info["height"])
            if p_bot < sel_rect.top() or start_y > sel_rect.bottom():
                continue
            words = self._get_page_words(pnum)
            for w in words:
                wx0, wy0, wx1, wy1, text, bno, lno, _wno = w
                w_rect = QRectF(
                    wx0 * PDF_ZOOM,
                    start_y + wy0 * PDF_ZOOM,
                    max(1.0, (wx1 - wx0) * PDF_ZOOM),
                    max(1.0, (wy1 - wy0) * PDF_ZOOM),
                )
                if sel_rect.intersects(w_rect):
                    hl = TextSelectionHighlightItem(w_rect)
                    self.scene.addItem(hl)
                    self._text_select_items.append(hl)
                    line_groups.setdefault((pnum, int(bno), int(lno)), []).append((wx0, text))

        if line_groups:
            lines = []
            for key in sorted(line_groups.keys()):
                ordered = [t for _x, t in sorted(line_groups[key], key=lambda pair: pair[0])]
                lines.append(" ".join(ordered))
            self._selected_pdf_text = "\n".join(lines)

    def finish_text_selection(self, scene_pos: QPointF):
        if getattr(self, "_text_select_start", None) is not None:
            self.update_text_selection(scene_pos)
            self._text_select_start = None

    def copy_selected_text(self) -> bool:
        """Copy focused QLineEdit text, base-PDF text selection, or selected MovableTextItem(s) to clipboard."""
        fw = QApplication.focusWidget()
        if isinstance(fw, (QLineEdit, QPlainTextEdit)):
            fw.copy()
            return True

        clipboard = QApplication.clipboard()
        if clipboard is None:
            return False

        pdf_text = getattr(self, "_selected_pdf_text", "")
        if pdf_text:
            clipboard.setText(pdf_text)
            return True

        if hasattr(self, "scene") and self.scene is not None:
            selected_texts = [
                it.toPlainText()
                for it in self.scene.selectedItems()
                if isinstance(it, MovableTextItem) and it.toPlainText()
            ]
            if selected_texts:
                clipboard.setText("\n".join(selected_texts))
                return True
        return False
