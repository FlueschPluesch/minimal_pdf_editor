from PyQt6.QtCore import QEvent, Qt
from PyQt6.QtGui import QColor, QIcon, QKeySequence, QPainter, QPainterPath, QPen, QPixmap, QWheelEvent
from PyQt6.QtWidgets import (
    QGraphicsRectItem,
    QGraphicsView,
    QHBoxLayout,
    QLineEdit,
    QPushButton,
    QWidget,
)

from editor.text_highlight_items import MovableTextItem


class FloatingMenu(QWidget):
    def __init__(self, editor):
        super().__init__(editor.view)
        self.editor = editor
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(4, 4, 4, 4)
        self._layout.setSpacing(4)
        self.setStyleSheet("""
            QWidget {
                background-color: #252526;
                border: 1px solid #3e3e42;
                border-radius: 6px;
            }
            QPushButton {
                background-color: #333333;
                border: 1px solid #3e3e42;
                border-radius: 4px;
                padding: 4px 8px;
                font-size: 14px;
                color: #cccccc;
            }
            QPushButton:hover { background-color: #3e3e42; color: #ffffff; }
            QPushButton:pressed { background-color: #007acc; color: #ffffff; }
        """)
        self.btn_comment = QPushButton("💬")
        self.btn_comment.setToolTip("Add/Edit Comment")
        self.btn_comment.clicked.connect(self.editor.add_comment_to_selected)
        self._layout.addWidget(self.btn_comment)

        self.btn_color = QPushButton("🎨")
        self.btn_color.setToolTip("Change Color")
        self.btn_color.clicked.connect(self.editor.change_selected_color)
        self._layout.addWidget(self.btn_color)

        self.btn_fill = QPushButton("🟩")
        self.btn_fill.setToolTip("Toggle Fill")
        self.btn_fill.clicked.connect(self.editor.toggle_selected_fill)
        self._layout.addWidget(self.btn_fill)

        self.btn_duplicate = QPushButton("📋")
        self.btn_duplicate.setToolTip("Duplicate Item (Copy)")
        self.btn_duplicate.clicked.connect(self.editor.duplicate_selected)
        self._layout.addWidget(self.btn_duplicate)

        self.btn_delete = QPushButton("🗑️")
        self.btn_delete.setToolTip("Delete Item")
        self.btn_delete.clicked.connect(self.editor.delete_selected)
        self._layout.addWidget(self.btn_delete)

        for btn in (self.btn_comment, self.btn_color, self.btn_fill, self.btn_duplicate, self.btn_delete):
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        # Give the floating menu its own cursor so it doesn't inherit the view's crosshair
        self.setCursor(Qt.CursorShape.ArrowCursor)

        self.hide()

    def show_for_item(self, item):
        type_str = getattr(item, "type_str", None)
        if not type_str:
            self.hide()
            return
        self.btn_comment.setVisible(type_str == "highlight")
        self.btn_color.setVisible(
            type_str in ["text", "check", "cross", "rect", "circle", "triangle", "line", "brush", "highlight"]
        )
        self.btn_fill.setVisible(type_str in ["rect", "circle", "triangle"])

        if type_str in ["rect", "circle", "triangle"]:
            filled = getattr(item, "filled", False)
            self.btn_fill.setText("🟩" if filled else "⬛")

        self.adjustSize()
        self.show()


def create_arrow_icon(direction, color="#cccccc", disabled_color="#555555", active_color="#ffffff", size=16):
    path = QPainterPath()
    if direction == "left":
        path.moveTo(13, 8)
        path.lineTo(3.5, 8)
        path.moveTo(7.5, 4)
        path.lineTo(3.5, 8)
        path.lineTo(7.5, 12)
    elif direction == "right":
        path.moveTo(3, 8)
        path.lineTo(12.5, 8)
        path.moveTo(8.5, 4)
        path.lineTo(12.5, 8)
        path.lineTo(8.5, 12)

    icon = QIcon()
    for col, mode in [(color, QIcon.Mode.Normal), (disabled_color, QIcon.Mode.Disabled), (active_color, QIcon.Mode.Active)]:
        pix = QPixmap(size, size)
        pix.fill(Qt.GlobalColor.transparent)
        p = QPainter(pix)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(col), 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.drawPath(path)
        p.end()
        icon.addPixmap(pix, mode, QIcon.State.Off)
    return icon


class SearchHighlightItem(QGraphicsRectItem):
    def __init__(self, rect, is_active=False):
        super().__init__(rect)
        self.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.setAcceptHoverEvents(False)
        self.setFlags(QGraphicsRectItem.GraphicsItemFlag(0))
        self.is_active = is_active
        self.update_style()

    def set_active(self, is_active):
        if self.is_active != is_active:
            self.is_active = is_active
            self.update_style()
            self.update()

    def update_style(self):
        if self.is_active:
            self.setZValue(5001.0)
            self._fill_color = QColor(255, 140, 0, 190)
            self._border_color = QColor(230, 70, 0, 255)
            self._border_width = 2
        else:
            self.setZValue(5000.0)
            self._fill_color = QColor(255, 235, 59, 130)
            self._border_color = QColor(230, 180, 0, 180)
            self._border_width = 1

    def paint(self, painter, option, widget=None):
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(self._border_color, self._border_width)
        pen.setCosmetic(True)
        painter.setPen(pen)
        painter.setBrush(self._fill_color)
        painter.drawRoundedRect(self.rect(), 2.0, 2.0)
        painter.restore()


class SearchLineEdit(QLineEdit):
    def __init__(self, parent_editor=None):
        super().__init__()
        self.parent_editor = parent_editor

    def event(self, event):
        if event.type() == QEvent.Type.ShortcutOverride:
            if event.matches(QKeySequence.StandardKey.Undo) and not self.isUndoAvailable():
                event.ignore()
                return False
            if (
                event.matches(QKeySequence.StandardKey.Redo)
                or (event.key() == Qt.Key.Key_Y and event.modifiers() == Qt.KeyboardModifier.ControlModifier)
            ) and not self.isRedoAvailable():
                event.ignore()
                return False
        return super().event(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.clear()
            self.clearFocus()
            if self.parent_editor and hasattr(self.parent_editor, "view"):
                self.parent_editor.view.setFocus()
            event.accept()
            return
        elif event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if self.parent_editor:
                timer = getattr(self.parent_editor, "_search_debounce_timer", None)
                if timer is not None and timer.isActive():
                    timer.stop()
                    self.parent_editor.perform_search()
                    event.accept()
                    return
                if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                    self.parent_editor.search_prev()
                else:
                    self.parent_editor.search_next()
            event.accept()
            return
        super().keyPressEvent(event)


class PDFGraphicsView(QGraphicsView):
    def __init__(self, scene, parent=None):
        super().__init__(scene, parent)
        self.setRenderHints(
            QPainter.RenderHint.Antialiasing
            | QPainter.RenderHint.TextAntialiasing
            | QPainter.RenderHint.SmoothPixmapTransform
        )
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setMouseTracking(True)
        self.parent_editor = parent

    def mouseMoveEvent(self, event):
        super().mouseMoveEvent(event)
        if not self.parent_editor:
            return
        scene_pos = self.mapToScene(event.pos())

        if self.parent_editor.current_tool == "brush" and getattr(self.parent_editor, "is_drawing", False):
            if not (event.buttons() & Qt.MouseButton.LeftButton):
                self.parent_editor.cancel_in_progress_drag()
                event.accept()
                return
            self.parent_editor.continue_drawing(scene_pos)
            event.accept()
            return

        if (
            self.parent_editor.current_tool == "highlight"
            and getattr(self.parent_editor, "highlight_drag_start", None) is not None
        ):
            if not (event.buttons() & Qt.MouseButton.LeftButton):
                self.parent_editor.cancel_in_progress_drag()
                event.accept()
                return
            self.parent_editor.update_highlight_preview(scene_pos)
            event.accept()
            return

        if self.parent_editor.current_tool and self.parent_editor.ghost_item:
            rect = self.parent_editor.ghost_item.boundingRect()
            scale = self.parent_editor.ghost_item.scale()
            if self.parent_editor.current_tool == "text":
                self.parent_editor.ghost_item.setPos(scene_pos.x(), scene_pos.y())
            else:
                self.parent_editor.ghost_item.setPos(
                    scene_pos.x() - (rect.width() * scale) / 2,
                    scene_pos.y() - (rect.height() * scale) / 2,
                )

    def focusOutEvent(self, event):
        if self.parent_editor and hasattr(self.parent_editor, "cancel_in_progress_drag"):
            self.parent_editor.cancel_in_progress_drag()
        super().focusOutEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.parent_editor:
            if hasattr(self.parent_editor, "show_floating_menu"):
                self.parent_editor.show_floating_menu()
            if (
                self.parent_editor.doc
                and self.parent_editor.pdf_bg_items
                and hasattr(self.parent_editor, "_zoom_rerender_timer")
            ):
                self.parent_editor._zoom_rerender_timer.start(80)

    def wheelEvent(self, event: QWheelEvent):
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            dy = event.angleDelta().y()
            if dy > 0:
                self.parent_editor.zoom_in()
            elif dy < 0:
                self.parent_editor.zoom_out()
            event.accept()
        else:
            super().wheelEvent(event)

    def mousePressEvent(self, event):
        if self.parent_editor and self.parent_editor.current_tool:
            if event.button() == Qt.MouseButton.LeftButton:
                scene_pos = self.mapToScene(event.pos())
                if self.parent_editor.current_tool == "brush":
                    self.parent_editor.start_drawing(scene_pos)
                elif self.parent_editor.current_tool == "highlight":
                    self.parent_editor.start_highlight(scene_pos)
                else:
                    self.parent_editor.apply_tool(scene_pos)
                event.accept()
                return
            elif event.button() == Qt.MouseButton.RightButton:
                self.parent_editor.cancel_active_tool()
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        if self.parent_editor and self.parent_editor.current_tool:
            self.mousePressEvent(event)
            return
        super().mouseDoubleClickEvent(event)

    def mouseReleaseEvent(self, event):
        if self.parent_editor.current_tool == "brush" and getattr(self.parent_editor, "is_drawing", False):
            if event.button() == Qt.MouseButton.LeftButton:
                self.parent_editor.finish_drawing()
                event.accept()
                return
        if (
            self.parent_editor.current_tool == "highlight"
            and getattr(self.parent_editor, "highlight_drag_start", None) is not None
        ):
            if event.button() == Qt.MouseButton.LeftButton:
                scene_pos = self.mapToScene(event.pos())
                self.parent_editor.finish_highlight(scene_pos)
                event.accept()
                return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            if (
                self.parent_editor.current_tool
                or getattr(self.parent_editor, "is_drawing", False)
                or getattr(self.parent_editor, "highlight_drag_start", None) is not None
            ):
                self.parent_editor.cancel_active_tool()
                event.accept()
                return
            elif hasattr(self.parent_editor, "search_input") and self.parent_editor.search_input.text():
                self.parent_editor.search_input.clear()
                event.accept()
                return

        if event.key() == Qt.Key.Key_Delete:
            self.parent_editor.delete_selected()
            event.accept()
            return

        # Arrow keys: move selected element by 1px, otherwise scroll
        if event.key() in (Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Up, Qt.Key.Key_Down):
            selected = [
                item
                for item in self.scene().selectedItems()
                if item.flags() & item.GraphicsItemFlag.ItemIsMovable
            ]
            if selected:
                self.parent_editor._save_history_coalesced("nudge")
                dx, dy = 0, 0
                if event.key() == Qt.Key.Key_Left:
                    dx = -1
                elif event.key() == Qt.Key.Key_Right:
                    dx = 1
                elif event.key() == Qt.Key.Key_Up:
                    dy = -1
                elif event.key() == Qt.Key.Key_Down:
                    dy = 1
                moved_text = False
                for item in selected:
                    item.moveBy(dx, dy)
                    if isinstance(item, MovableTextItem):
                        moved_text = True
                if hasattr(self.parent_editor, "show_floating_menu"):
                    self.parent_editor.show_floating_menu()
                if moved_text and hasattr(self.parent_editor, "schedule_search_refresh_if_active"):
                    self.parent_editor.schedule_search_refresh_if_active()
                event.accept()
                return

        super().keyPressEvent(event)
