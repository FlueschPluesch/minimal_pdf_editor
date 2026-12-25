from datetime import datetime
import math
import os

from PyQt6.QtCore import QRectF, QSize, Qt
from PyQt6.QtGui import QColor, QCursor, QFont, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PyQt6.QtWidgets import (
    QColorDialog,
    QDialog,
    QFileDialog,
    QGraphicsPathItem,
    QGraphicsPixmapItem,
    QGraphicsRectItem,
    QGraphicsTextItem,
    QInputDialog,
    QMenu,
    QMessageBox,
)

from editor.pixmap_items import MovablePixmapItem, render_shape_mark_pixmap
from editor.redaction_item import RedactionItem
from editor.signature_pad import SignaturePadDialog
from editor.text_highlight_items import HighlightItem, MovableTextItem


class ToolsMixin:
    """Interactive annotation tools, ghost cursor previews, freehand brush, highlight drag, and media placement."""

    def _safe_remove_scene_item(self, item):
        if item is None or not hasattr(self, "scene") or self.scene is None:
            return
        try:
            if item.scene() == self.scene:
                self.scene.removeItem(item)
        except RuntimeError:
            pass

    def cancel_in_progress_drag(self):
        if self.is_drawing or self.current_drawing_path is not None:
            self._safe_remove_scene_item(self.current_drawing_path)
            self.current_drawing_path = None
            self.is_drawing = False
            self.current_drawing_points = []
        if self.highlight_drag_start is not None or self.highlight_preview_item is not None:
            self._safe_remove_scene_item(self.highlight_preview_item)
            self.highlight_preview_item = None
            self.highlight_drag_start = None
        if getattr(self, "redaction_drag_start", None) is not None or getattr(self, "redaction_preview_item", None) is not None:
            self._safe_remove_scene_item(self.redaction_preview_item)
            self.redaction_preview_item = None
            self.redaction_drag_start = None

    def _tool_button_map(self) -> dict:
        mapping = {
            "text": getattr(self, "btn_text", None),
            "check": getattr(self, "btn_check", None),
            "cross": getattr(self, "btn_cross", None),
            "rect": getattr(self, "btn_rect", None),
            "circle": getattr(self, "btn_circle", None),
            "triangle": getattr(self, "btn_triangle", None),
            "line": getattr(self, "btn_line", None),
            "arrow": getattr(self, "btn_arrow", None),
            "brush": getattr(self, "btn_brush", None),
            "image": getattr(self, "btn_image", None),
            "signature": getattr(self, "btn_add_sig", None),
            "highlight": getattr(self, "btn_highlight", None),
            "redaction": getattr(self, "btn_redact", None),
            "text_select": getattr(self, "btn_text_select", None),
            "stamp": getattr(self, "btn_stamp", None),
        }
        return {k: v for k, v in mapping.items() if v is not None}

    def _sync_tool_button_states(self):
        active = getattr(self, "current_tool", None)
        for tool_name, btn in self._tool_button_map().items():
            if btn.isCheckable():
                btn.blockSignals(True)
                btn.setChecked(active == tool_name)
                btn.blockSignals(False)

    def toggle_sticky_tool_mode(self):
        self.sticky_tool_mode = not bool(getattr(self, "sticky_tool_mode", False))
        btn = getattr(self, "btn_sticky_tool", None)
        if btn is not None:
            btn.blockSignals(True)
            btn.setChecked(self.sticky_tool_mode)
            btn.setText("📌 Pin: ON" if self.sticky_tool_mode else "📌 Pin")
            btn.blockSignals(False)

    def _update_mark_color_btn(self):
        btn = getattr(self, "btn_color", None)
        if btn is None:
            return
        c = QColor(getattr(self, "mark_color", Qt.GlobalColor.black))
        swatch = QPixmap(14, 14)
        swatch.fill(Qt.GlobalColor.transparent)
        p = QPainter(swatch)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(QColor("#cccccc"), 1.2))
        p.setBrush(c)
        p.drawRoundedRect(1, 1, 12, 12, 3, 3)
        p.end()
        btn.setIcon(QIcon(swatch))
        btn.setIconSize(QSize(14, 14))

    def cancel_active_tool(self):
        self._safe_remove_scene_item(self.ghost_item)
        self.ghost_item = None
        self.cancel_in_progress_drag()
        if hasattr(self, "clear_pdf_text_selection"):
            self.clear_pdf_text_selection()
        self.current_tool = None
        self._sync_tool_button_states()
        if hasattr(self, "view") and self.view is not None:
            self.view.viewport().setCursor(Qt.CursorShape.ArrowCursor)
        if hasattr(self, "floating_menu"):
            if hasattr(self, "show_floating_menu"):
                self.show_floating_menu()
            else:
                self.floating_menu.hide()
        if hasattr(self, "_update_welcome_overlay"):
            self._update_welcome_overlay()

    def activate_highlight(self):
        if not self.doc:
            self._sync_tool_button_states()
            return
        if self.current_tool == "highlight":
            self.cancel_active_tool()
            return
        self.cancel_active_tool()
        self.scene.clearSelection()
        self.current_tool = "highlight"
        self._sync_tool_button_states()
        self.view.viewport().setCursor(Qt.CursorShape.CrossCursor)
        self.view.setFocus()

    def activate_redact(self):
        if not self.doc:
            self._sync_tool_button_states()
            return
        if self.current_tool == "redaction":
            self.cancel_active_tool()
            return
        self.cancel_active_tool()
        self.scene.clearSelection()
        self.current_tool = "redaction"
        self._sync_tool_button_states()
        self.view.viewport().setCursor(Qt.CursorShape.CrossCursor)
        self.view.setFocus()

    def set_tool(self, tool_name, focus_view=True):
        self.cancel_active_tool()
        self.scene.clearSelection()
        self.current_tool = tool_name
        self._sync_tool_button_states()
        if hasattr(self, "_update_welcome_overlay"):
            self._update_welcome_overlay()
        if tool_name == "brush":
            self.view.viewport().setCursor(Qt.CursorShape.CrossCursor)
        else:
            self.view.viewport().setCursor(Qt.CursorShape.BlankCursor)

        bw = self.shape_border_width

        if tool_name == "text":
            pt_size = self.spin_font_size.value() if hasattr(self, "spin_font_size") else 16.0
            self.ghost_item = QGraphicsTextItem("Text")
            font = QFont(self.combo_font.currentText())
            font.setPointSizeF(float(pt_size))
            font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, self.spin_spacing.value())
            font.setBold(self.btn_bold.isChecked())
            font.setItalic(self.btn_italic.isChecked())
            font.setUnderline(self.btn_underline.isChecked())
            self.ghost_item.setFont(font)
            self.ghost_item.document().setDocumentMargin(0)
            self.ghost_item.setDefaultTextColor(QColor(self.mark_color))
        elif tool_name == "stamp" and getattr(self, "_pending_stamp", None):
            st = self._pending_stamp
            self.ghost_item = QGraphicsTextItem(st["text"])
            font = QFont(st.get("font_family", "Arial"))
            font.setPointSizeF(float(st.get("font_size", 18.0)))
            font.setBold(bool(st.get("bold", True)))
            self.ghost_item.setFont(font)
            self.ghost_item.document().setDocumentMargin(0)
            self.ghost_item.setDefaultTextColor(QColor(st["color"]))
        elif tool_name in ("check", "cross", "rect", "circle", "triangle", "line", "arrow"):
            pixmap, _ = render_shape_mark_pixmap(tool_name, self.mark_color, bw, filled=self.shape_filled)
            self.ghost_item = QGraphicsPixmapItem(pixmap)
        elif tool_name == "image":
            self.ghost_item = QGraphicsTextItem("🖼️")
            font = QFont("Arial", 28)
            self.ghost_item.setFont(font)
        elif tool_name == "signature":
            pixmap = QPixmap(self.signature_path)
            if pixmap.isNull() or pixmap.width() <= 0 or pixmap.height() <= 0:
                self.cancel_active_tool()
                QMessageBox.warning(
                    self, "Error", "Failed to load signature image. Please set a valid signature first."
                )
                return
            if pixmap.width() > 200:
                pixmap = pixmap.scaledToWidth(200, Qt.TransformationMode.SmoothTransformation)
            self.ghost_item = QGraphicsPixmapItem(pixmap)

        if self.ghost_item:
            self.ghost_item.setOpacity(0.5)
            # Make sure the preview item is always drawn on top of all other graphics items
            self.ghost_item.setZValue(10000.0)
            scale = self.last_scales.get(tool_name, 1.0)
            self.ghost_item.setScale(scale)
            self.scene.addItem(self.ghost_item)
            pos = self.view.mapFromGlobal(QCursor.pos())
            scene_pos = self.view.mapToScene(pos)
            rect = self.ghost_item.boundingRect()
            if tool_name in ("text", "stamp"):
                self.ghost_item.setPos(scene_pos.x(), scene_pos.y())
            else:
                self.ghost_item.setPos(
                    scene_pos.x() - (rect.width() * scale) / 2,
                    scene_pos.y() - (rect.height() * scale) / 2,
                )
        if focus_view:
            self.view.setFocus()

    def apply_tool(self, pos):
        tool = self.current_tool
        self.current_tool = None
        self._sync_tool_button_states()
        self.view.viewport().setCursor(Qt.CursorShape.ArrowCursor)

        if self.ghost_item:
            self._safe_remove_scene_item(self.ghost_item)
            self.ghost_item = None

        scale = self.last_scales.get(tool, 1.0)
        added_item = None
        bw = self.shape_border_width

        if tool == "text":
            text, ok = QInputDialog.getMultiLineText(self, "Add Text", "Enter text:")
            if ok and text:
                self.save_to_history()
                font_family = self.combo_font.currentText()
                pt_size = self.spin_font_size.value() if hasattr(self, "spin_font_size") else 16.0
                bg_col = QColor(255, 255, 255) if getattr(self, "text_bg_enabled", False) else None
                align = getattr(self, "text_alignment", "left")
                item = MovableTextItem(
                    text,
                    font_size=pt_size,
                    letter_spacing=self.spin_spacing.value(),
                    font_family=font_family,
                    bold=self.btn_bold.isChecked(),
                    italic=self.btn_italic.isChecked(),
                    underline=self.btn_underline.isChecked(),
                    bg_color=bg_col,
                    alignment=align,
                )
                item.setDefaultTextColor(QColor(self.mark_color))
                item.type_str = "text"
                item.setScale(scale)
                item.setPos(pos.x(), pos.y())
                self.scene.addItem(item)
                added_item = item
        elif tool == "stamp" and getattr(self, "_pending_stamp", None):
            st = self._pending_stamp
            self.save_to_history()
            item = MovableTextItem(
                st["text"],
                font_size=float(st.get("font_size", 18.0)),
                letter_spacing=float(st.get("letter_spacing", 0.0)),
                font_family=st.get("font_family", "Arial"),
                bold=bool(st.get("bold", True)),
                bg_color=st.get("bg_color"),
            )
            item.setDefaultTextColor(QColor(st["color"]))
            item.setScale(scale)
            item.setPos(pos.x(), pos.y())
            self.scene.addItem(item)
            added_item = item
        elif tool in ("check", "cross", "rect", "circle", "triangle", "line", "arrow"):
            pixmap, margin = render_shape_mark_pixmap(tool, self.mark_color, bw, filled=self.shape_filled)
            self.save_to_history()
            item = MovablePixmapItem(pixmap, item_type=tool)
            item.color = self.mark_color
            item.border_width = bw
            item.draw_margin = margin
            if tool in ("rect", "circle", "triangle"):
                item.filled = self.shape_filled
            item.setScale(scale)
            rect = item.boundingRect()
            item.setPos(pos.x() - (rect.width() * scale) / 2, pos.y() - (rect.height() * scale) / 2)
            self.scene.addItem(item)
            added_item = item
        elif tool == "image":
            file_path, _ = QFileDialog.getOpenFileName(self, "Open Image", "", "Images (*.png *.jpg *.jpeg *.bmp)")
            if file_path:
                pixmap = QPixmap(file_path)
                if pixmap.isNull() or pixmap.width() <= 0 or pixmap.height() <= 0:
                    QMessageBox.warning(self, "Error", "Failed to load the selected image file.")
                    return
                self.save_to_history()
                if pixmap.width() > 300:
                    pixmap = pixmap.scaledToWidth(300, Qt.TransformationMode.SmoothTransformation)
                item = MovablePixmapItem(pixmap, img_path=file_path, item_type="image")
                item.setScale(scale)
                rect = item.boundingRect()
                item.setPos(pos.x() - (rect.width() * scale) / 2, pos.y() - (rect.height() * scale) / 2)
                self.scene.addItem(item)
                added_item = item
        elif tool == "signature":
            pixmap = QPixmap(self.signature_path)
            if pixmap.isNull() or pixmap.width() <= 0 or pixmap.height() <= 0:
                QMessageBox.warning(
                    self, "Error", "Failed to load signature image. Please set a valid signature first."
                )
                return
            self.save_to_history()
            if pixmap.width() > 200:
                pixmap = pixmap.scaledToWidth(200, Qt.TransformationMode.SmoothTransformation)
            item = MovablePixmapItem(pixmap, img_path=self.signature_path, item_type="signature")
            item.setScale(scale)
            rect = item.boundingRect()
            item.setPos(pos.x() - (rect.width() * scale) / 2, pos.y() - (rect.height() * scale) / 2)
            self.scene.addItem(item)
            added_item = item

        if added_item:
            self.scene.clearSelection()
            added_item.setSelected(True)
            self.bring_to_front(added_item)
            if isinstance(added_item, MovableTextItem):
                self.refresh_search_if_active()
            if getattr(self, "sticky_tool_mode", False) and tool in (
                "text",
                "check",
                "cross",
                "rect",
                "circle",
                "triangle",
                "line",
                "arrow",
                "signature",
                "stamp",
            ):
                self.set_tool(tool, focus_view=True)

    def _toggle_or_set_tool(self, tool_name: str):
        if not self.doc:
            self._sync_tool_button_states()
            return
        if self.current_tool == tool_name:
            self.cancel_active_tool()
            return
        self.set_tool(tool_name)

    def add_text(self):
        self._toggle_or_set_tool("text")

    def add_check(self):
        self._toggle_or_set_tool("check")

    def add_cross(self):
        self._toggle_or_set_tool("cross")

    def add_rect(self):
        self._toggle_or_set_tool("rect")

    def add_circle(self):
        self._toggle_or_set_tool("circle")

    def add_triangle(self):
        self._toggle_or_set_tool("triangle")

    def add_line(self):
        self._toggle_or_set_tool("line")

    def add_arrow(self):
        self._toggle_or_set_tool("arrow")

    def add_brush(self):
        self._toggle_or_set_tool("brush")

    def activate_stamp(
        self,
        text: str,
        color: QColor | None = None,
        *,
        font_size: float = 18.0,
        bold: bool = True,
        font_family: str = "Arial",
        bg_color: QColor | None = None,
    ):
        """Arm the stamp placement tool with a ready-to-place date or status stamp."""
        if not self.doc or not text:
            self._sync_tool_button_states()
            return
        self._pending_stamp = {
            "text": text,
            "color": QColor(color) if color is not None else QColor(self.mark_color),
            "font_size": float(font_size),
            "bold": bool(bold),
            "font_family": font_family,
            "bg_color": QColor(bg_color) if bg_color is not None else None,
        }
        self.set_tool("stamp")

    def show_stamp_menu(self):
        if not self.doc:
            self._sync_tool_button_states()
            return
        if self.current_tool == "stamp":
            self.cancel_active_tool()
            return
        today_de = datetime.now().strftime("%d.%m.%Y")
        today_iso = datetime.now().strftime("%Y-%m-%d")

        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu { background-color: #252526; border: 1px solid #3e3e42; color: #cccccc; }
            QMenu::item { padding: 7px 20px; }
            QMenu::item:selected { background-color: #3e3e42; color: #ffffff; }
        """)
        menu.addAction(f"📅 Today ({today_de})").triggered.connect(
            lambda: self.activate_stamp(today_de, self.mark_color, font_size=14.0, bold=False)
        )
        menu.addAction(f"📅 ISO Date ({today_iso})").triggered.connect(
            lambda: self.activate_stamp(today_iso, self.mark_color, font_size=14.0, bold=False)
        )
        menu.addSeparator()
        presets = [
            ("✅ APPROVED", "APPROVED", QColor(22, 130, 55)),
            ("💰 PAID", "PAID", QColor(15, 115, 180)),
            ("🔒 CONFIDENTIAL", "CONFIDENTIAL", QColor(195, 30, 30)),
            ("📝 DRAFT", "DRAFT", QColor(180, 110, 15)),
            ("✔️ REVIEWED", "REVIEWED", QColor(90, 60, 175)),
        ]
        for label, stamp_txt, col in presets:
            menu.addAction(label).triggered.connect(
                lambda _c=False, t=stamp_txt, c=col: self.activate_stamp(
                    t, c, font_size=22.0, bold=True, bg_color=QColor(255, 255, 255)
                )
            )
        menu.addSeparator()
        menu.addAction("✏️ Custom Stamp...").triggered.connect(self._prompt_custom_stamp)

        btn = getattr(self, "btn_stamp", None)
        if btn is not None:
            menu.exec(btn.mapToGlobal(btn.rect().bottomLeft()))
        else:
            menu.exec(QCursor.pos())
        self._sync_tool_button_states()

    def _prompt_custom_stamp(self):
        txt, ok = QInputDialog.getText(self, "Custom Stamp", "Stamp text:")
        if ok and txt.strip():
            self.activate_stamp(txt.strip().upper(), self.mark_color, font_size=20.0, bold=True)

    def open_signature_pad(self):
        """Open the integrated Signature Pad & multi-signature library dialog."""
        default_sig = getattr(self, "default_signature_path", self.signature_path)
        dlg = SignaturePadDialog(
            self,
            default_signature_path=default_sig,
            active_signature_path=self.signature_path,
        )
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.selected_signature_path:
            if os.path.isfile(dlg.selected_signature_path):
                self.signature_path = dlg.selected_signature_path
                self.settings.setValue("signature_path", self.signature_path)
                if self.doc:
                    self.set_tool("signature")

    def start_drawing(self, pos):
        self._safe_remove_scene_item(self.current_drawing_path)
        self.current_drawing_path = None
        self.is_drawing = True
        self.current_drawing_points = [pos]
        self.current_drawing_path = QGraphicsPathItem()
        pen = QPen(
            self.mark_color,
            self.shape_border_width,
            Qt.PenStyle.SolidLine,
            Qt.PenCapStyle.RoundCap,
            Qt.PenJoinStyle.RoundJoin,
        )
        self.current_drawing_path.setPen(pen)
        self.current_drawing_path.setZValue(10000.0)
        self.scene.addItem(self.current_drawing_path)
        path = QPainterPath(pos)
        self.current_drawing_path.setPath(path)

    def continue_drawing(self, pos):
        if not self.current_drawing_path:
            return
        self.current_drawing_points.append(pos)
        path = self.current_drawing_path.path()
        path.lineTo(pos)
        self.current_drawing_path.setPath(path)

    def finish_drawing(self):
        self.is_drawing = False
        if not self.current_drawing_path:
            self.current_drawing_points = []
            return

        path = self.current_drawing_path.path()
        self._safe_remove_scene_item(self.current_drawing_path)
        self.current_drawing_path = None

        points = list(self.current_drawing_points)
        self.current_drawing_points = []
        if len(points) < 2:
            return

        rect = path.boundingRect()
        if rect.width() <= 0.0 and rect.height() <= 0.0:
            return

        bw = self.shape_border_width
        pad = bw + 2

        w = max(1, int(math.ceil(rect.width() + pad * 2)))
        h = max(1, int(math.ceil(rect.height() + pad * 2)))

        pixmap = QPixmap(w, h)
        pixmap.fill(Qt.GlobalColor.transparent)

        painter = QPainter(pixmap)
        pen = QPen(
            self.mark_color,
            bw,
            Qt.PenStyle.SolidLine,
            Qt.PenCapStyle.RoundCap,
            Qt.PenJoinStyle.RoundJoin,
        )
        painter.setPen(pen)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        translated_path = QPainterPath()
        local_points = []
        for i, pt in enumerate(points):
            lx = pt.x() - rect.x() + pad
            ly = pt.y() - rect.y() + pad
            local_points.append((lx, ly))
            if i == 0:
                translated_path.moveTo(lx, ly)
            else:
                translated_path.lineTo(lx, ly)

        painter.drawPath(translated_path)
        painter.end()

        self.save_to_history()
        item = MovablePixmapItem(pixmap, item_type="brush")
        item.color = self.mark_color
        item.border_width = bw
        item.drawing_points = local_points
        item.setPos(rect.x() - pad, rect.y() - pad)
        keep_brush = bool(getattr(self, "sticky_tool_mode", False))
        if keep_brush:
            self.current_tool = "brush"
            self.view.viewport().setCursor(Qt.CursorShape.CrossCursor)
        else:
            self.current_tool = None
            self.view.viewport().setCursor(Qt.CursorShape.ArrowCursor)
        self._sync_tool_button_states()

        self.scene.addItem(item)
        self.scene.clearSelection()
        item.setSelected(True)
        self.bring_to_front(item)

    # ---------- Highlight draw helpers ----------
    def start_highlight(self, scene_pos):
        self._safe_remove_scene_item(self.highlight_preview_item)
        self.highlight_preview_item = None
        self.highlight_drag_start = scene_pos
        preview_color = QColor(self.highlight_color)
        preview_color.setAlpha(60)
        self.highlight_preview_item = QGraphicsRectItem(QRectF(scene_pos, scene_pos))
        self.highlight_preview_item.setBrush(preview_color)
        pen_color = QColor(self.highlight_color)
        pen_color.setAlpha(140)
        self.highlight_preview_item.setPen(QPen(pen_color, 1, Qt.PenStyle.DashLine))
        self.highlight_preview_item.setZValue(10000.0)
        self.scene.addItem(self.highlight_preview_item)

    def update_highlight_preview(self, scene_pos):
        if self.highlight_drag_start is None or self.highlight_preview_item is None:
            return
        start = self.highlight_drag_start
        rect = QRectF(
            min(start.x(), scene_pos.x()),
            min(start.y(), scene_pos.y()),
            abs(scene_pos.x() - start.x()),
            abs(scene_pos.y() - start.y()),
        )
        self.highlight_preview_item.setRect(rect)

    def finish_highlight(self, scene_pos):
        if self.highlight_drag_start is None:
            return
        start = self.highlight_drag_start
        self.highlight_drag_start = None

        if self.highlight_preview_item:
            self._safe_remove_scene_item(self.highlight_preview_item)
            self.highlight_preview_item = None

        x = min(start.x(), scene_pos.x())
        y = min(start.y(), scene_pos.y())
        w = abs(scene_pos.x() - start.x())
        h = abs(scene_pos.y() - start.y())
        if w < 5 or h < 5:
            return

        self.save_to_history()
        item = HighlightItem(QRectF(0, 0, w, h), QColor(self.highlight_color))
        item.setPos(x, y)
        self.scene.addItem(item)
        self.scene.clearSelection()
        item.setSelected(True)
        self.bring_to_front(item)

        # Keep tool active so user can draw multiple highlights (right-click or ESC to cancel)
        self.view.viewport().setCursor(Qt.CursorShape.CrossCursor)

    # ---------- True Redaction draw helpers ----------
    def start_redaction(self, scene_pos):
        self._safe_remove_scene_item(getattr(self, "redaction_preview_item", None))
        self.redaction_preview_item = None
        self.redaction_drag_start = scene_pos
        self.redaction_preview_item = QGraphicsRectItem(QRectF(scene_pos, scene_pos))
        self.redaction_preview_item.setBrush(QColor(15, 15, 18, 160))
        self.redaction_preview_item.setPen(QPen(QColor(235, 65, 65, 220), 1.5, Qt.PenStyle.DashLine))
        self.redaction_preview_item.setZValue(10000.0)
        self.scene.addItem(self.redaction_preview_item)

    def update_redaction_preview(self, scene_pos):
        if getattr(self, "redaction_drag_start", None) is None or getattr(self, "redaction_preview_item", None) is None:
            return
        start = self.redaction_drag_start
        rect = QRectF(
            min(start.x(), scene_pos.x()),
            min(start.y(), scene_pos.y()),
            abs(scene_pos.x() - start.x()),
            abs(scene_pos.y() - start.y()),
        )
        self.redaction_preview_item.setRect(rect)

    def finish_redaction(self, scene_pos):
        if getattr(self, "redaction_drag_start", None) is None:
            return
        start = self.redaction_drag_start
        self.redaction_drag_start = None

        if getattr(self, "redaction_preview_item", None):
            self._safe_remove_scene_item(self.redaction_preview_item)
            self.redaction_preview_item = None

        x = min(start.x(), scene_pos.x())
        y = min(start.y(), scene_pos.y())
        w = abs(scene_pos.x() - start.x())
        h = abs(scene_pos.y() - start.y())
        if w < 5 or h < 5:
            return

        self.save_to_history()
        item = RedactionItem(QRectF(0, 0, w, h))
        item.setPos(x, y)
        self.scene.addItem(item)
        self.scene.clearSelection()
        item.setSelected(True)
        self.bring_to_front(item)

        # Keep redaction tool active so user can mark multiple areas (right-click or ESC to exit)
        self.view.viewport().setCursor(Qt.CursorShape.CrossCursor)

    def toggle_filled(self):
        self.shape_filled = not self.shape_filled
        self.btn_filled.setText("🟩 Fill: ON" if self.shape_filled else "🟩 Fill: OFF")
        if self.ghost_item and self.current_tool in ["rect", "circle", "triangle"]:
            current = self.current_tool
            self.set_tool(current)

    def set_mark_color(self):
        color = QColorDialog.getColor(self.mark_color, self, "Select Mark Color")
        if color.isValid():
            self.mark_color = color
            self._update_mark_color_btn()
            if self.ghost_item and self.current_tool in ["check", "cross", "rect", "circle", "triangle", "line", "arrow"]:
                current = self.current_tool
                self.set_tool(current)
            elif self.ghost_item and self.current_tool == "text":
                self.ghost_item.setDefaultTextColor(QColor(self.mark_color))

    def add_image(self):
        self._toggle_or_set_tool("image")

    def set_signature(self):
        last_dir = self.settings.value("last_img_dir", "")
        file_path, _ = QFileDialog.getOpenFileName(self, "Select Signature Image", last_dir, "Images (*.png *.jpg *.jpeg)")
        if file_path:
            self.settings.setValue("last_img_dir", os.path.dirname(file_path))
            pixmap = QPixmap(file_path)
            if not pixmap.isNull():
                sig_dir = os.path.dirname(os.path.abspath(self.signature_path))
                if sig_dir:
                    try:
                        os.makedirs(sig_dir, exist_ok=True)
                    except OSError:
                        QMessageBox.warning(self, "Error", "Failed to save signature image.")
                        return
                if pixmap.save(self.signature_path, "PNG"):
                    self.settings.setValue("signature_path", self.signature_path)
                    QMessageBox.information(self, "Success", "Signature image updated successfully.")
                else:
                    QMessageBox.warning(self, "Error", "Failed to save signature image.")
            else:
                QMessageBox.warning(self, "Error", "Failed to load signature image.")

    def add_signature(self):
        if not self.doc:
            self._sync_tool_button_states()
            return
        if self.current_tool == "signature":
            self.cancel_active_tool()
            return
        if not os.path.exists(self.signature_path):
            self._sync_tool_button_states()
            QMessageBox.warning(self, "Warning", "No signature found. Please set a signature first.")
            return
        self.set_tool("signature")
