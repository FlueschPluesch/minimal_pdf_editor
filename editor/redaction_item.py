"""Movable, resizable True Redaction box item for permanently blacking out PDF content."""

from PyQt6.QtCore import QEvent, QPointF, QRectF, Qt
from PyQt6.QtGui import QBrush, QColor, QFont, QPainter, QPen
from PyQt6.QtWidgets import QGraphicsRectItem, QStyle


class RedactionItem(QGraphicsRectItem):
    """Canvas overlay representing a permanent PDF redaction area until exported."""

    def __init__(self, rect: QRectF):
        super().__init__(QRectF(rect))
        self.setFlags(
            QGraphicsRectItem.GraphicsItemFlag.ItemIsMovable
            | QGraphicsRectItem.GraphicsItemFlag.ItemIsSelectable
            | QGraphicsRectItem.GraphicsItemFlag.ItemSendsGeometryChanges
        )
        self.setAcceptHoverEvents(True)
        self.setZValue(900.0)
        self.type_str = "redaction"
        self._print_mode = False
        self.resizing = False
        self.orig_rect = None
        self.orig_scene_pos = None
        self._pre_interaction_state = None
        self._orig_pos_snap = None
        self._orig_rect_snap = None

    def set_print_mode(self, enabled: bool) -> None:
        """Toggle solid opaque black rendering for printing (hides editor border/label)."""
        self._print_mode = bool(enabled)
        self.update()

    def get_handle_size(self) -> float:
        base_px = 6.0
        if self.scene() and self.scene().views():
            zoom = getattr(self.scene().views()[0].parent_editor, "view_zoom", 1.0)
            if zoom > 0:
                base_px = max(4.0, min(14.0, 8.0 / zoom))
        return base_px

    def _get_clamped_handle_dims(self, rect=None):
        if rect is None:
            rect = self.rect()
        h = self.get_handle_size()
        return min(h, max(0.0, rect.width() * 0.45)), min(h, max(0.0, rect.height() * 0.45))

    def hoverMoveEvent(self, event):
        editor = None
        if self.scene() and self.scene().views():
            editor = self.scene().views()[0].parent_editor
        if (editor and editor.current_tool is not None) or not self.isSelected():
            self.unsetCursor()
            super().hoverMoveEvent(event)
            return

        rect = self.rect()
        hw, hh = self._get_clamped_handle_dims(rect)
        if hw > 0 and hh > 0 and event.pos().x() >= rect.right() - hw and event.pos().y() >= rect.bottom() - hh:
            self.setCursor(Qt.CursorShape.SizeFDiagCursor)
        else:
            self.setCursor(Qt.CursorShape.ArrowCursor)
        super().hoverMoveEvent(event)

    def hoverLeaveEvent(self, event):
        self.unsetCursor()
        super().hoverLeaveEvent(event)

    def mousePressEvent(self, event):
        editor = None
        if self.scene() and self.scene().views():
            editor = self.scene().views()[0].parent_editor

        if event.button() == Qt.MouseButton.RightButton:
            if editor and hasattr(editor, "save_to_history"):
                editor.save_to_history()
            if self.scene():
                self.scene().removeItem(self)
            if editor and hasattr(editor, "show_floating_menu"):
                editor.show_floating_menu()
            elif editor and hasattr(editor, "floating_menu"):
                editor.floating_menu.hide()
            event.accept()
            return

        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return

        if editor and hasattr(editor, "floating_menu"):
            editor.floating_menu.hide()

        was_selected = self.isSelected()
        if editor and hasattr(editor, "_capture_history_snapshot"):
            self._pre_interaction_state = editor._capture_history_snapshot()
        else:
            self._pre_interaction_state = None
        self._orig_pos_snap = QPointF(self.pos())
        self._orig_rect_snap = QRectF(self.rect())

        if editor and hasattr(editor, "bring_to_front"):
            editor.bring_to_front(self)

        super().mousePressEvent(event)

        rect = self.rect()
        hw, hh = self._get_clamped_handle_dims(rect)
        if was_selected and hw > 0 and hh > 0 and event.pos().x() >= rect.right() - hw and event.pos().y() >= rect.bottom() - hh:
            self.setSelected(True)
            self.resizing = True
            self.orig_rect = QRectF(rect)
            self.orig_scene_pos = event.scenePos()
            event.accept()
        else:
            self.resizing = False

    def mouseMoveEvent(self, event):
        if self.resizing and self.orig_rect is not None and self.orig_scene_pos is not None:
            diff = event.scenePos() - self.orig_scene_pos
            new_w = max(10.0, self.orig_rect.width() + diff.x())
            new_h = max(8.0, self.orig_rect.height() + diff.y())
            self.setRect(QRectF(self.orig_rect.x(), self.orig_rect.y(), new_w, new_h))
            event.accept()
        else:
            super().mouseMoveEvent(event)

    def _finish_interaction(self):
        editor = None
        if self.scene() and self.scene().views():
            editor = self.scene().views()[0].parent_editor

        if self.resizing:
            self.resizing = False

        changed = (
            self._orig_pos_snap is not None and self.pos() != self._orig_pos_snap
        ) or (
            self._orig_rect_snap is not None and self.rect() != self._orig_rect_snap
        )
        if changed and self._pre_interaction_state is not None and editor and hasattr(editor, "_commit_history_snapshot"):
            editor._commit_history_snapshot(self._pre_interaction_state)
        self._pre_interaction_state = None
        self._orig_pos_snap = None
        self._orig_rect_snap = None

        if editor and hasattr(editor, "show_floating_menu") and self.isSelected():
            editor.show_floating_menu()

    def mouseReleaseEvent(self, event):
        btn = event.button() if hasattr(event, "button") else Qt.MouseButton.LeftButton
        if btn != Qt.MouseButton.LeftButton:
            super().mouseReleaseEvent(event)
            return
        if self.resizing:
            self._finish_interaction()
            event.accept()
        else:
            super().mouseReleaseEvent(event)
            self._finish_interaction()

    def sceneEvent(self, event):
        if event.type() == QEvent.Type.UngrabMouse:
            if self.resizing or self._pre_interaction_state is not None:
                self._finish_interaction()
        return super().sceneEvent(event)

    def paint(self, painter: QPainter, option, widget=None):
        rect = self.rect()
        painter.save()
        if self._print_mode:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(QColor(0, 0, 0, 255)))
            painter.drawRect(rect)
            painter.restore()
            return

        # Editor preview: dark opaque fill + crisp red outline so true redactions stand out clearly
        painter.setBrush(QBrush(QColor(15, 15, 18, 225)))
        pen = QPen(QColor(235, 65, 65), 1.5, Qt.PenStyle.DashLine)
        pen.setCosmetic(True)
        painter.setPen(pen)
        painter.drawRect(rect)

        if rect.width() >= 58.0 and rect.height() >= 18.0:
            font = QFont("Segoe UI", 8)
            font.setBold(True)
            painter.setFont(font)
            painter.setPen(QColor(255, 110, 110, 210))
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, "REDACT")

        if option.state & QStyle.StateFlag.State_Selected:
            sel_pen = QPen(QColor(255, 90, 90), 2.0)
            sel_pen.setCosmetic(True)
            painter.setPen(sel_pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(rect)

            hw, hh = self._get_clamped_handle_dims(rect)
            if hw > 0 and hh > 0:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QBrush(QColor(255, 90, 90)))
                painter.drawRect(QRectF(rect.right() - hw, rect.bottom() - hh, hw, hh))

        painter.restore()
