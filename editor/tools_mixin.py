import math
import os

from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import QColor, QCursor, QFont, QPainter, QPainterPath, QPen, QPixmap, QPolygonF
from PyQt6.QtWidgets import (
    QColorDialog,
    QFileDialog,
    QGraphicsPathItem,
    QGraphicsPixmapItem,
    QGraphicsRectItem,
    QGraphicsTextItem,
    QInputDialog,
    QMessageBox,
)

from editor.pixmap_items import MovablePixmapItem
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

    def cancel_active_tool(self):
        self._safe_remove_scene_item(self.ghost_item)
        self.ghost_item = None
        self._safe_remove_scene_item(self.highlight_preview_item)
        self.highlight_preview_item = None
        self._safe_remove_scene_item(self.current_drawing_path)
        self.current_drawing_path = None
        self.is_drawing = False
        self.current_drawing_points = []
        self.highlight_drag_start = None
        self.current_tool = None
        if hasattr(self, "floating_menu"):
            self.floating_menu.hide()
        if hasattr(self, "view") and self.view is not None:
            self.view.viewport().setCursor(Qt.CursorShape.ArrowCursor)

    def activate_highlight(self):
        if not self.doc:
            return
        self.cancel_active_tool()
        self.scene.clearSelection()
        self.current_tool = "highlight"
        self.view.viewport().setCursor(Qt.CursorShape.CrossCursor)
        self.view.setFocus()

    def set_tool(self, tool_name):
        self.cancel_active_tool()
        self.scene.clearSelection()
        self.current_tool = tool_name
        if tool_name == "brush":
            self.view.viewport().setCursor(Qt.CursorShape.CrossCursor)
        else:
            self.view.viewport().setCursor(Qt.CursorShape.BlankCursor)

        bw = self.shape_border_width

        if tool_name == "text":
            self.ghost_item = QGraphicsTextItem("Text")
            font = QFont(self.combo_font.currentText(), 16)
            font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, self.spin_spacing.value())
            font.setBold(self.btn_bold.isChecked())
            font.setItalic(self.btn_italic.isChecked())
            font.setUnderline(self.btn_underline.isChecked())
            self.ghost_item.setFont(font)
            self.ghost_item.document().setDocumentMargin(0)
            self.ghost_item.setDefaultTextColor(Qt.GlobalColor.black)
        elif tool_name == "check":
            pixmap = QPixmap(30, 30)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.mark_color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.drawLine(5, 15, 12, 25)
            painter.drawLine(12, 25, 28, 5)
            painter.end()
            self.ghost_item = QGraphicsPixmapItem(pixmap)
        elif tool_name == "cross":
            pixmap = QPixmap(30, 30)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.mark_color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.drawLine(5, 5, 25, 25)
            painter.drawLine(25, 5, 5, 25)
            painter.end()
            self.ghost_item = QGraphicsPixmapItem(pixmap)
        elif tool_name in ["rect", "circle", "triangle"]:
            pixmap = QPixmap(60, 60)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.mark_color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)

            if self.shape_filled:
                painter.setBrush(self.mark_color)
            else:
                painter.setBrush(Qt.BrushStyle.NoBrush)

            if tool_name == "rect":
                painter.drawRect(5, 5, 50, 50)
            elif tool_name == "circle":
                painter.drawEllipse(5, 5, 50, 50)
            elif tool_name == "triangle":
                poly = QPolygonF([QPointF(30, 5), QPointF(55, 55), QPointF(5, 55)])
                painter.drawPolygon(poly)

            painter.end()
            self.ghost_item = QGraphicsPixmapItem(pixmap)
        elif tool_name == "line":
            pixmap = QPixmap(60, 60)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.mark_color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.drawLine(5, 30, 55, 30)
            painter.end()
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
            if tool_name == "text":
                self.ghost_item.setPos(scene_pos.x(), scene_pos.y())
            else:
                self.ghost_item.setPos(
                    scene_pos.x() - (rect.width() * scale) / 2,
                    scene_pos.y() - (rect.height() * scale) / 2,
                )
        self.view.setFocus()

    def apply_tool(self, pos):
        tool = self.current_tool
        self.current_tool = None
        self.view.viewport().setCursor(Qt.CursorShape.ArrowCursor)

        if self.ghost_item:
            self.scene.removeItem(self.ghost_item)
            self.ghost_item = None

        scale = self.last_scales.get(tool, 1.0)
        added_item = None
        bw = self.shape_border_width

        if tool == "text":
            text, ok = QInputDialog.getMultiLineText(self, "Add Text", "Enter text:")
            if ok and text:
                self.save_to_history()
                font_family = self.combo_font.currentText()
                item = MovableTextItem(
                    text,
                    font_family=font_family,
                    letter_spacing=self.spin_spacing.value(),
                    bold=self.btn_bold.isChecked(),
                    italic=self.btn_italic.isChecked(),
                    underline=self.btn_underline.isChecked(),
                )
                item.type_str = "text"
                item.setScale(scale)
                item.setPos(pos.x(), pos.y())
                self.scene.addItem(item)
                added_item = item
        elif tool == "check":
            pixmap = QPixmap(30, 30)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.mark_color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.drawLine(5, 15, 12, 25)
            painter.drawLine(12, 25, 28, 5)
            painter.end()

            self.save_to_history()
            item = MovablePixmapItem(pixmap, item_type="check")
            item.color = self.mark_color
            item.border_width = bw
            item.setScale(scale)
            rect = item.boundingRect()
            item.setPos(pos.x() - (rect.width() * scale) / 2, pos.y() - (rect.height() * scale) / 2)
            self.scene.addItem(item)
            added_item = item
        elif tool == "cross":
            pixmap = QPixmap(30, 30)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.mark_color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.drawLine(5, 5, 25, 25)
            painter.drawLine(25, 5, 5, 25)
            painter.end()

            self.save_to_history()
            item = MovablePixmapItem(pixmap, item_type="cross")
            item.color = self.mark_color
            item.border_width = bw
            item.setScale(scale)
            rect = item.boundingRect()
            item.setPos(pos.x() - (rect.width() * scale) / 2, pos.y() - (rect.height() * scale) / 2)
            self.scene.addItem(item)
            added_item = item
        elif tool in ["rect", "circle", "triangle"]:
            pixmap = QPixmap(60, 60)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.mark_color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)

            if self.shape_filled:
                painter.setBrush(self.mark_color)
            else:
                painter.setBrush(Qt.BrushStyle.NoBrush)

            if tool == "rect":
                painter.drawRect(5, 5, 50, 50)
            elif tool == "circle":
                painter.drawEllipse(5, 5, 50, 50)
            elif tool == "triangle":
                poly = QPolygonF([QPointF(30, 5), QPointF(55, 55), QPointF(5, 55)])
                painter.drawPolygon(poly)

            painter.end()
            self.save_to_history()
            item = MovablePixmapItem(pixmap, item_type=tool)
            item.color = self.mark_color
            item.border_width = bw
            item.filled = self.shape_filled
            item.setScale(scale)
            rect = item.boundingRect()
            item.setPos(pos.x() - (rect.width() * scale) / 2, pos.y() - (rect.height() * scale) / 2)
            self.scene.addItem(item)
            added_item = item
        elif tool == "line":
            pixmap = QPixmap(60, 60)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.mark_color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.drawLine(5, 30, 55, 30)
            painter.end()
            self.save_to_history()
            item = MovablePixmapItem(pixmap, item_type=tool)
            item.color = self.mark_color
            item.border_width = bw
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

    def add_text(self):
        if not self.doc:
            return
        self.set_tool("text")

    def add_check(self):
        if not self.doc:
            return
        self.set_tool("check")

    def add_cross(self):
        if not self.doc:
            return
        self.set_tool("cross")

    def add_rect(self):
        if not self.doc:
            return
        self.set_tool("rect")

    def add_circle(self):
        if not self.doc:
            return
        self.set_tool("circle")

    def add_triangle(self):
        if not self.doc:
            return
        self.set_tool("triangle")

    def add_line(self):
        if not self.doc:
            return
        self.set_tool("line")

    def add_brush(self):
        if not self.doc:
            return
        self.set_tool("brush")

    def start_drawing(self, pos):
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
            return

        path = self.current_drawing_path.path()
        self._safe_remove_scene_item(self.current_drawing_path)
        self.current_drawing_path = None

        if len(self.current_drawing_points) < 2:
            return

        rect = path.boundingRect()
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
        for i, pt in enumerate(self.current_drawing_points):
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
        self.scene.addItem(item)
        self.scene.clearSelection()
        item.setSelected(True)
        self.bring_to_front(item)

        self.current_tool = None
        self.view.viewport().setCursor(Qt.CursorShape.ArrowCursor)

    # ---------- Highlight draw helpers ----------
    def start_highlight(self, scene_pos):
        self.highlight_drag_start = scene_pos
        preview_color = QColor(self.highlight_color)
        preview_color.setAlpha(60)
        self.highlight_preview_item = QGraphicsRectItem(QRectF(scene_pos, scene_pos))
        self.highlight_preview_item.setBrush(preview_color)
        pen_color = QColor(self.highlight_color)
        pen_color.setAlpha(140)
        self.highlight_preview_item.setPen(QPen(pen_color, 1, Qt.PenStyle.DashLine))
        self.highlight_preview_item.setZValue(0.5)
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
            self.scene.removeItem(self.highlight_preview_item)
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
            if self.ghost_item and self.current_tool in ["check", "cross", "rect", "circle", "triangle", "line"]:
                current = self.current_tool
                self.set_tool(current)

    def add_image(self):
        if not self.doc:
            return
        self.set_tool("image")

    def set_signature(self):
        last_dir = self.settings.value("last_img_dir", "")
        file_path, _ = QFileDialog.getOpenFileName(self, "Select Signature Image", last_dir, "Images (*.png *.jpg *.jpeg)")
        if file_path:
            self.settings.setValue("last_img_dir", os.path.dirname(file_path))
            pixmap = QPixmap(file_path)
            if not pixmap.isNull():
                pixmap.save(self.signature_path)
                self.settings.setValue("signature_path", self.signature_path)
                QMessageBox.information(self, "Success", "Signature image updated successfully.")
            else:
                QMessageBox.warning(self, "Error", "Failed to load signature image.")

    def add_signature(self):
        if not self.doc:
            return
        if not os.path.exists(self.signature_path):
            QMessageBox.warning(self, "Warning", "No signature found. Please set a signature first.")
            return
        self.set_tool("signature")
