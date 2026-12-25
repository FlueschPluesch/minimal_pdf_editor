"""Interactive AcroForm (PDF form fields) discovery, highlighting, and lossless filling."""

import logging

import pymupdf as fitz
from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import QColor, QPen
from PyQt6.QtWidgets import QGraphicsRectItem, QInputDialog, QMessageBox, QToolTip

from editor.constants import PDF_ZOOM

logger = logging.getLogger(__name__)

_FILLABLE_WIDGET_TYPES = {
    fitz.PDF_WIDGET_TYPE_TEXT,
    fitz.PDF_WIDGET_TYPE_CHECKBOX,
    fitz.PDF_WIDGET_TYPE_COMBOBOX,
    fitz.PDF_WIDGET_TYPE_LISTBOX,
    fitz.PDF_WIDGET_TYPE_RADIOBUTTON,
}

_WIDGET_TYPE_LABELS = {
    fitz.PDF_WIDGET_TYPE_TEXT: "Text field",
    fitz.PDF_WIDGET_TYPE_CHECKBOX: "Checkbox (click to toggle)",
    fitz.PDF_WIDGET_TYPE_COMBOBOX: "Dropdown",
    fitz.PDF_WIDGET_TYPE_LISTBOX: "List box",
    fitz.PDF_WIDGET_TYPE_RADIOBUTTON: "Radio option (click to select)",
}


class FormFieldHighlightItem(QGraphicsRectItem):
    """Transient visual outline highlighting an interactive AcroForm field (never saved or printed)."""

    def __init__(self, rect: QRectF):
        super().__init__(rect)
        self.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.setAcceptHoverEvents(False)
        self.setFlags(QGraphicsRectItem.GraphicsItemFlag(0))
        self.setZValue(4800.0)
        self.setBrush(QColor(70, 150, 255, 42))
        pen = QPen(QColor(70, 150, 255, 165), 1.2)
        pen.setCosmetic(True)
        self.setPen(pen)


class FormsMixin:
    """Detect and interactively fill PDF AcroForm fields (Text, Checkbox, Dropdown, Listbox, Radio)."""

    def _init_forms_state(self):
        self._pdf_form_fields: list[dict] = []
        self._form_highlight_items: list[FormFieldHighlightItem] = []
        self.show_form_highlights: bool = True

    def clear_form_highlights(self):
        for it in list(getattr(self, "_form_highlight_items", [])):
            self._safe_remove_scene_item(it)
        self._form_highlight_items = []

    def has_interactive_form_fields(self) -> bool:
        return bool(getattr(self, "_pdf_form_fields", []))

    def toggle_form_highlights(self):
        self.show_form_highlights = not bool(getattr(self, "show_form_highlights", True))
        self._rebuild_form_highlight_items()

    def _rebuild_form_highlight_items(self):
        self.clear_form_highlights()
        if not getattr(self, "show_form_highlights", True):
            return
        if not hasattr(self, "scene") or self.scene is None:
            return
        for entry in getattr(self, "_pdf_form_fields", []):
            hl = FormFieldHighlightItem(entry["rect"])
            self.scene.addItem(hl)
            self._form_highlight_items.append(hl)

    def _refresh_form_fields(self):
        """Scan all pages of self.doc for fillable AcroForm widgets."""
        self.clear_form_highlights()
        self._pdf_form_fields = []
        if not self.doc or not self.page_rects:
            return

        for p_info in self.page_rects:
            pnum = p_info["page_num"]
            start_y = float(p_info["start_y"])
            if pnum < 0 or pnum >= len(self.doc):
                continue
            page = self.doc[pnum]
            try:
                for w_idx, w in enumerate(page.widgets() or []):
                    ftype = int(getattr(w, "field_type", -1))
                    if ftype not in _FILLABLE_WIDGET_TYPES:
                        continue
                    # Skip read-only fields (PDF field flag bit 0 = 1)
                    if int(getattr(w, "field_flags", 0) or 0) & 1:
                        continue
                    wr = fitz.Rect(w.rect)
                    if wr.is_empty:
                        continue
                    scene_rect = QRectF(
                        wr.x0 * PDF_ZOOM,
                        start_y + wr.y0 * PDF_ZOOM,
                        max(10.0, wr.width * PDF_ZOOM),
                        max(10.0, wr.height * PDF_ZOOM),
                    )
                    choices = list(w.choice_values) if getattr(w, "choice_values", None) else []
                    # Normalize (export, display) tuples if present
                    norm_choices = [
                        str(c[0]) if isinstance(c, (tuple, list)) and c else str(c)
                        for c in choices
                    ]
                    self._pdf_form_fields.append(
                        {
                            "page_num": pnum,
                            "widget_idx": w_idx,
                            "xref": int(getattr(w, "xref", 0) or 0),
                            "field_name": str(getattr(w, "field_name", "") or f"Field {w_idx + 1}"),
                            "field_label": str(getattr(w, "field_label", "") or ""),
                            "field_type": ftype,
                            "field_flags": int(getattr(w, "field_flags", 0) or 0),
                            "field_value": getattr(w, "field_value", ""),
                            "choices": norm_choices,
                            "rect": scene_rect,
                        }
                    )
            except Exception:
                logger.debug(f"Could not inspect form widgets on page {pnum}", exc_info=True)

        self._rebuild_form_highlight_items()

    def _hit_test_form_field(self, scene_pos: QPointF) -> dict | None:
        for entry in getattr(self, "_pdf_form_fields", []):
            if entry["rect"].contains(scene_pos):
                return entry
        return None

    def handle_form_hover(self, scene_pos: QPointF, global_pos) -> bool:
        """Show pointer cursor and helpful tooltip when hovering over a fillable AcroForm field."""
        if self.current_tool is not None or not self.doc:
            return False
        field = self._hit_test_form_field(scene_pos)
        if field is None:
            return False
        self.view.viewport().setCursor(Qt.CursorShape.PointingHandCursor)
        label = field["field_label"] or field["field_name"]
        kind = _WIDGET_TYPE_LABELS.get(field["field_type"], "Form field")
        QToolTip.showText(global_pos, f"📋 {label} — {kind}", self.view.viewport())
        return True

    def handle_form_click(self, scene_pos: QPointF) -> bool:
        """Interactively edit or toggle the clicked AcroForm field."""
        if self.current_tool is not None or not self.doc:
            return False
        field = self._hit_test_form_field(scene_pos)
        if field is None:
            return False

        ftype = field["field_type"]
        label = field["field_label"] or field["field_name"]
        cur_val = field["field_value"]

        if ftype == fitz.PDF_WIDGET_TYPE_CHECKBOX:
            is_checked = bool(cur_val) and str(cur_val).lower() not in ("off", "false", "0", "")
            return self.set_form_field_value(field["page_num"], field["widget_idx"], not is_checked)

        if ftype == fitz.PDF_WIDGET_TYPE_RADIOBUTTON:
            return self.set_form_field_value(field["page_num"], field["widget_idx"], True)

        if ftype in (fitz.PDF_WIDGET_TYPE_COMBOBOX, fitz.PDF_WIDGET_TYPE_LISTBOX):
            choices = field.get("choices") or []
            if choices:
                cur_str = str(cur_val or "")
                cur_idx = choices.index(cur_str) if cur_str in choices else 0
                editable = bool(ftype == fitz.PDF_WIDGET_TYPE_COMBOBOX and (field["field_flags"] & (1 << 18)))
                chosen, ok = QInputDialog.getItem(
                    self,
                    f"Form Field: {label}",
                    f"Select value for '{label}':",
                    choices,
                    cur_idx,
                    editable,
                )
                if ok and chosen != cur_str:
                    return self.set_form_field_value(field["page_num"], field["widget_idx"], chosen)
                return True

        # Text field (single-line or multi-line if PDF multiline flag bit 12 = 4096 is set)
        is_multiline = bool(field["field_flags"] & (1 << 12))
        cur_text = "" if cur_val is None else str(cur_val)
        if is_multiline:
            new_val, ok = QInputDialog.getMultiLineText(
                self, f"Form Field: {label}", f"Enter value for '{label}':", cur_text
            )
        else:
            new_val, ok = QInputDialog.getText(
                self, f"Form Field: {label}", f"Enter value for '{label}':", text=cur_text
            )
        if ok and new_val != cur_text:
            return self.set_form_field_value(field["page_num"], field["widget_idx"], new_val)
        return True

    def set_form_field_value(self, page_num: int, widget_idx: int, new_value) -> bool:
        """Commit an AcroForm field edit into original_pdf_bytes with full Undo/Redo support."""
        if not self.doc or not self.original_pdf_bytes:
            return False
        try:
            with fitz.open("pdf", self.original_pdf_bytes) as temp_doc:
                if page_num < 0 or page_num >= len(temp_doc):
                    return False
                page = temp_doc[page_num]
                widgets = list(page.widgets() or [])
                if widget_idx < 0 or widget_idx >= len(widgets):
                    return False
                w = widgets[widget_idx]
                ftype = int(getattr(w, "field_type", -1))

                if ftype == fitz.PDF_WIDGET_TYPE_CHECKBOX:
                    w.field_value = bool(new_value)
                    w.update()
                elif ftype == fitz.PDF_WIDGET_TYPE_RADIOBUTTON:
                    on_val = None
                    try:
                        on_val = w.on_state()
                    except Exception:
                        on_val = None
                    w.field_value = on_val if on_val else bool(new_value)
                    w.update()
                else:
                    w.field_value = "" if new_value is None else str(new_value)
                    w.update()

                new_bytes = self._temp_doc_tobytes(temp_doc)
        except Exception as e:
            logger.error(f"Failed updating form widget p={page_num} idx={widget_idx}: {e}", exc_info=True)
            QMessageBox.warning(self, "Form Field Error", f"Could not update form field:\n\n{e}")
            return False

        self.save_to_history()
        self._close_doc()
        self.original_pdf_bytes = new_bytes
        self.doc = fitz.open("pdf", self.original_pdf_bytes)
        self.pages_modified = True
        self.refresh_pdf_page_pixmaps(invalidate=True)
        self._refresh_form_fields()
        self.refresh_search_if_active()
        if hasattr(self, "pages_sidebar") and self.pages_sidebar is not None and self.pages_sidebar.isVisible():
            self.pages_sidebar.refresh_thumbnails()
        return True
