from PyQt6.QtCore import QEvent, QPointF, QRectF, Qt
from PyQt6.QtGui import QColor, QFont, QFontMetricsF, QPainter, QPainterPath, QPen, QTextOption, QTransform
from PyQt6.QtWidgets import (
    QGraphicsLineItem,
    QGraphicsRectItem,
    QGraphicsTextItem,
    QInputDialog,
    QStyle,
)


class MovableTextItem(QGraphicsTextItem):
    def __init__(
        self,
        text,
        font_size=16,
        letter_spacing=0.0,
        font_family="Courier New",
        bold=False,
        italic=False,
        underline=False,
        bg_color=None,
        alignment="left",
    ):
        super().__init__(text)
        self.setFlags(
            QGraphicsTextItem.GraphicsItemFlag.ItemIsMovable
            | QGraphicsTextItem.GraphicsItemFlag.ItemIsSelectable
            | QGraphicsTextItem.GraphicsItemFlag.ItemSendsGeometryChanges
        )
        self.setAcceptHoverEvents(True)
        self.setZValue(1.0)
        self.resizing = False
        self.handle_size = 3
        self.font_family = font_family
        self.font_size = float(font_size)
        self.letter_spacing = letter_spacing
        self.font_bold = bold
        self.font_italic = italic
        self.font_underline = underline
        self.bg_color = QColor(bg_color) if bg_color is not None and QColor(bg_color).isValid() else None
        self.text_alignment = alignment if alignment in ("left", "center", "right") else "left"

        font = QFont(font_family)
        font.setPointSizeF(float(font_size))
        font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, letter_spacing)
        font.setBold(bold)
        font.setItalic(italic)
        font.setUnderline(underline)
        self.setFont(font)
        self.document().setDocumentMargin(0)
        self.set_text_alignment(self.text_alignment)
        self.setDefaultTextColor(Qt.GlobalColor.black)
        self.type_str = "text"
        self._pre_interaction_state = None
        self._orig_pos_snap = None
        self._orig_scale_snap = None

    def set_font_size(self, point_size: float):
        self.font_size = max(6.0, min(144.0, float(point_size)))
        font = self.font()
        font.setPointSizeF(self.font_size)
        self.setFont(font)
        self._apply_alignment_width()

    def set_bg_color(self, color):
        self.bg_color = QColor(color) if color is not None and QColor(color).isValid() else None
        self.update()

    def _apply_alignment_width(self):
        opt = self.document().defaultTextOption()
        if self.text_alignment == "center":
            opt.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        elif self.text_alignment == "right":
            opt.setAlignment(Qt.AlignmentFlag.AlignRight)
        else:
            opt.setAlignment(Qt.AlignmentFlag.AlignLeft)
        self.document().setDefaultTextOption(opt)
        if self.text_alignment != "left" and "\n" in self.toPlainText():
            self.setTextWidth(-1)
            natural_w = self.document().idealWidth()
            if natural_w > 0:
                self.setTextWidth(natural_w)
        else:
            self.setTextWidth(-1)

    def set_text_alignment(self, alignment: str):
        self.text_alignment = alignment if alignment in ("left", "center", "right") else "left"
        self._apply_alignment_width()
        self.update()

    def get_handle_size(self):
        scale = self.scale() if self.scale() > 0 else 1.0
        base_px = 4.0
        if self.scene() and self.scene().views():
            zoom = getattr(self.scene().views()[0].parent_editor, "view_zoom", 1.0)
            if zoom > 0:
                base_px = max(3.0, min(12.0, 6.0 / zoom))
        return base_px / scale

    def _get_clamped_handle_dims(self, rect=None):
        if rect is None:
            rect = self.boundingRect()
        h_size = self.get_handle_size()
        hw = min(h_size, max(0.0, rect.width() * 0.45))
        hh = min(h_size, max(0.0, rect.height() * 0.45))
        return hw, hh

    def shape(self):
        path = QPainterPath()
        path.addRect(self.boundingRect())
        return path

    def hoverMoveEvent(self, event):
        editor = None
        if self.scene() and self.scene().views():
            editor = self.scene().views()[0].parent_editor
        if (editor and editor.current_tool is not None) or not self.isSelected():
            self.unsetCursor()
            super().hoverMoveEvent(event)
            return

        rect = self.boundingRect()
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
            if editor and hasattr(editor, "refresh_search_if_active"):
                editor.refresh_search_if_active()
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
        self._orig_scale_snap = self.scale()

        if editor and hasattr(editor, "bring_to_front"):
            editor.bring_to_front(self)

        super().mousePressEvent(event)

        rect = self.boundingRect()
        hw, hh = self._get_clamped_handle_dims(rect)
        if was_selected and hw > 0 and hh > 0 and event.pos().x() >= rect.right() - hw and event.pos().y() >= rect.bottom() - hh:
            self.setSelected(True)
            self.resizing = True
            self.orig_scale = self.scale()
            self.orig_scene_pos = event.scenePos()
            self.orig_top_left_scene = self.mapToScene(QPointF(0, 0))
            event.accept()
        else:
            self.resizing = False

    def mouseMoveEvent(self, event):
        if self.resizing:
            rect = self.boundingRect()
            if rect.width() <= 0 or rect.height() <= 0:
                event.accept()
                return
            diff = event.scenePos() - self.orig_scene_pos
            local_diff = QTransform().rotate(-self.rotation()).map(diff)
            orig_scene_width = rect.width() * self.orig_scale
            orig_scene_height = rect.height() * self.orig_scale
            if orig_scene_width <= 0 or orig_scene_height <= 0:
                event.accept()
                return
            min_scale_factor = min(1.0, max(10.0 / orig_scene_width, 10.0 / orig_scene_height))
            raw_scale_factor = (orig_scene_width + local_diff.x()) / orig_scene_width
            scale_factor = max(min_scale_factor, raw_scale_factor)
            new_scale = self.orig_scale * scale_factor
            self.setScale(new_scale)
            if hasattr(self, "orig_top_left_scene"):
                delta_tl = self.orig_top_left_scene - self.mapToScene(QPointF(0, 0))
                self.setPos(self.pos() + delta_tl)
            event.accept()
        else:
            super().mouseMoveEvent(event)

    def _finish_interaction(self):
        editor = None
        if self.scene() and self.scene().views():
            editor = self.scene().views()[0].parent_editor

        if self.resizing:
            self.resizing = False
            if editor and hasattr(editor, "last_scales"):
                editor.last_scales[self.type_str] = self.scale()

        changed = (
            self._orig_pos_snap is not None and self.pos() != self._orig_pos_snap
        ) or (
            self._orig_scale_snap is not None and self.scale() != self._orig_scale_snap
        )
        if changed and self._pre_interaction_state is not None and editor and hasattr(editor, "_commit_history_snapshot"):
            editor._commit_history_snapshot(self._pre_interaction_state)
        self._pre_interaction_state = None
        self._orig_pos_snap = None
        self._orig_scale_snap = None

        if changed and editor and hasattr(editor, "refresh_search_if_active"):
            editor.refresh_search_if_active()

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

    def mouseDoubleClickEvent(self, event):
        btn = event.button() if hasattr(event, "button") else Qt.MouseButton.LeftButton
        if btn != Qt.MouseButton.LeftButton:
            super().mouseDoubleClickEvent(event)
            return

        parent_widget = self.scene().views()[0] if self.scene() and self.scene().views() else None
        editor = getattr(parent_widget, "parent_editor", None) if parent_widget else None
        if editor is not None and getattr(editor, "current_tool", None) is not None:
            event.ignore()
            return

        rect = self.boundingRect()
        hw, hh = self._get_clamped_handle_dims(rect)
        # If clicking on the resize handle, ignore custom editing logic
        if self.isSelected() and hw > 0 and hh > 0 and event.pos().x() >= rect.right() - hw and event.pos().y() >= rect.bottom() - hh:
            super().mouseDoubleClickEvent(event)
            return

        text, ok = QInputDialog.getMultiLineText(parent_widget, "Edit Text", "Edit text:", self.toPlainText())
        if ok and text != self.toPlainText():
            if editor and hasattr(editor, "save_to_history"):
                editor.save_to_history()
            if not text:
                if self.scene():
                    self.scene().removeItem(self)
                if editor and hasattr(editor, "show_floating_menu"):
                    editor.show_floating_menu()
                elif editor and hasattr(editor, "floating_menu"):
                    editor.floating_menu.hide()
                if editor and hasattr(editor, "refresh_search_if_active"):
                    editor.refresh_search_if_active()
                event.accept()
                return
            old_tl = self.mapToScene(QPointF(0, 0))
            self.setPlainText(text)
            self._apply_alignment_width()
            self.setTransformOriginPoint(self.boundingRect().center())
            self.setPos(self.pos() + (old_tl - self.mapToScene(QPointF(0, 0))))
            if editor and hasattr(editor, "refresh_search_if_active"):
                editor.refresh_search_if_active()
            # Update floating menu position if needed
            if editor and hasattr(editor, "show_floating_menu") and self.isSelected():
                editor.show_floating_menu()
        event.accept()

    def paint(self, painter, option, widget=None):
        if isinstance(self.bg_color, QColor) and self.bg_color.isValid():
            painter.save()
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(self.bg_color)
            painter.drawRect(self.boundingRect())
            painter.restore()
        state = option.state
        option.state &= ~QStyle.StateFlag.State_Selected
        super().paint(painter, option, widget)
        option.state = state

        if self.isSelected():
            scale = self.scale() if self.scale() > 0 else 1.0
            pen_width = 2.0 / scale
            painter.setPen(QPen(QColor(0, 120, 215), pen_width, Qt.PenStyle.DashLine))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            rect = self.boundingRect()
            painter.drawRect(rect.adjusted(pen_width / 2, pen_width / 2, -pen_width / 2, -pen_width / 2))

            hw, hh = self._get_clamped_handle_dims(rect)
            if hw > 0 and hh > 0:
                painter.setBrush(QColor(0, 120, 215))
                painter.setPen(Qt.PenStyle.NoPen)
                painter.drawRect(QRectF(rect.right() - hw, rect.bottom() - hh, hw, hh))


class CommentBoxItem(QGraphicsTextItem):
    def __init__(self, text, max_width, parent_highlight=None):
        super().__init__()
        self.max_width = max_width
        self.parent_highlight = parent_highlight
        self.setFlags(QGraphicsTextItem.GraphicsItemFlag(0))
        font = QFont("Arial", 12)
        self.setFont(font)
        self.setDefaultTextColor(QColor(255, 255, 255))
        self.document().setDocumentMargin(8)
        self.setZValue(2.0)

        self.original_text = text
        self.wrap_to_width(max_width)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.parent_highlight is not None:
            sc = self.scene()
            if sc is not None and self.parent_highlight.scene() == sc:
                sc.clearSelection()
                self.parent_highlight.setSelected(True)
                event.accept()
                return
        super().mousePressEvent(event)

    def wrap_to_width(self, max_width):
        font = self.font()
        metrics = QFontMetricsF(font)
        # Margin is 8 on each side, so available text width is max_width - 16
        available_width = max_width - 16
        if available_width < 10:
            available_width = 10

        final_lines = []
        for paragraph in self.original_text.split("\n"):
            if paragraph == "":
                final_lines.append("")
                continue
            words = paragraph.split(" ")
            current_line = ""
            for word in words:
                test_line = current_line + (" " if current_line else "") + word
                if metrics.horizontalAdvance(test_line) <= available_width:
                    current_line = test_line
                else:
                    if current_line:
                        final_lines.append(current_line)
                        current_line = ""
                    if metrics.horizontalAdvance(word) <= available_width:
                        current_line = word
                    else:
                        chunk = ""
                        for ch in word:
                            if chunk and metrics.horizontalAdvance(chunk + ch) > available_width:
                                final_lines.append(chunk)
                                chunk = ch
                            else:
                                chunk += ch
                        current_line = chunk
            final_lines.append(current_line)

        self.wrapped_text = "\n".join(final_lines)
        self.setPlainText(self.wrapped_text)
        self.setTextWidth(-1)  # Let it naturally size to the longest line

    def paint(self, painter, option, widget=None):
        painter.save()
        # Draw background
        rect = self.boundingRect()
        painter.setBrush(QColor(0, 0, 0, 220))  # black, mostly opaque
        painter.setPen(QPen(QColor(100, 100, 100), 1.5))  # grey border
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.drawRoundedRect(rect, 4, 4)
        painter.restore()

        # Draw text
        super().paint(painter, option, widget)


class HighlightItem(QGraphicsRectItem):
    """A semi-transparent coloured rectangle used as a text highlighter."""

    def __init__(self, rect, color):
        super().__init__(rect)
        self.type_str = "highlight"
        self.highlight_color = color
        self.setFlags(
            QGraphicsRectItem.GraphicsItemFlag.ItemIsMovable
            | QGraphicsRectItem.GraphicsItemFlag.ItemIsSelectable
            | QGraphicsRectItem.GraphicsItemFlag.ItemSendsGeometryChanges
        )
        self.setAcceptHoverEvents(True)
        self.setZValue(0.5)  # above PDF background, below other elements
        self.resizing = False
        self.handle_size = 3
        self.comment_text = ""
        self.comment_box = None
        self.comment_line = None
        self._pre_interaction_state = None
        self._orig_pos_snap = None
        self._orig_rect_snap = None
        self._apply_color(color)

    def _apply_color(self, color):
        self.highlight_color = color
        fill = QColor(color)
        fill.setAlpha(80)  # ~31 % opacity
        self.setBrush(fill)
        border = QColor(color)
        border.setAlpha(160)
        self.setPen(QPen(border, 1.5))

        if self.comment_line:
            self.comment_line.setPen(QPen(border, 2))

    def set_comment(self, text):
        self.comment_text = text
        sc = self.scene()
        if sc is None:
            return
        if not text:
            if self.comment_box:
                if self.comment_box.scene() == sc:
                    sc.removeItem(self.comment_box)
                self.comment_box = None
            if self.comment_line:
                if self.comment_line.scene() == sc:
                    sc.removeItem(self.comment_line)
                self.comment_line = None
            return

        if not self.comment_box:
            # We will create it with dummy width and update it later
            self.comment_box = CommentBoxItem(text, 100, parent_highlight=self)
            sc.addItem(self.comment_box)
        else:
            self.comment_box.original_text = text
        if not self.comment_line:
            self.comment_line = QGraphicsLineItem()
            border = QColor(self.highlight_color)
            border.setAlpha(160)
            self.comment_line.setPen(QPen(border, 2))
            sc.addItem(self.comment_line)

        self.update_comment_position()

    def update_comment_position(self):
        if not self.comment_box or not self.comment_line:
            return
        if not self.scene() or not self.scene().views():
            return

        view = self.scene().views()[0]
        # Calculate the absolute scene position of the highlight's bottom-right first
        scene_bottom_right = self.mapToScene(self.rect().bottomRight())
        max_pdf_x = 800  # fallback
        editor = getattr(view, "parent_editor", None)
        if editor and hasattr(editor, "pdf_bg_items") and editor.pdf_bg_items:
            page_info = None
            if hasattr(editor, "_get_page_for_y_nearest"):
                page_info = editor._get_page_for_y_nearest(scene_bottom_right.y())
            elif hasattr(editor, "get_page_for_y"):
                page_info = editor.get_page_for_y(scene_bottom_right.y())
            if page_info is not None and 0 <= page_info["page_num"] < len(editor.pdf_bg_items):
                max_pdf_x = editor.pdf_bg_items[page_info["page_num"]].sceneBoundingRect().right()
            else:
                max_pdf_x = editor.pdf_bg_items[0].sceneBoundingRect().right()

        # User requirements: max width 22.5%, 1% right margin inside the PDF
        max_box_width = max_pdf_x * 0.225
        margin_right = max_pdf_x * 0.01

        # Re-evaluate text wrapping based on new max_width
        self.comment_box.wrap_to_width(max_box_width)
        box_width = self.comment_box.boundingRect().width()
        # Target position: X = right edge - margin - box width, Y = bottom right Y of highlight
        target_x = max_pdf_x - margin_right - box_width
        target_y = scene_bottom_right.y()

        self.comment_box.setPos(target_x, target_y)

        # Strictly horizontal line to nearest comment box edge without crossing through the box
        box_left = target_x
        box_right = target_x + box_width
        sx = scene_bottom_right.x()
        if sx < box_left:
            end_x = box_left
        elif sx > box_right:
            end_x = box_right
        else:
            end_x = sx
        self.comment_line.setLine(sx, scene_bottom_right.y(), end_x, scene_bottom_right.y())

    def itemChange(self, change, value):
        if change == QGraphicsRectItem.GraphicsItemChange.ItemPositionHasChanged:
            self.update_comment_position()
        return super().itemChange(change, value)

    def get_handle_size(self):
        if self.scene() and self.scene().views():
            zoom = getattr(self.scene().views()[0].parent_editor, "view_zoom", 1.0)
            if zoom > 0:
                return max(3.0, min(12.0, 6.0 / zoom))
        return 4.0

    def _get_clamped_handle_dims(self, rect=None):
        if rect is None:
            rect = self.rect()
        h = self.get_handle_size()
        hw = min(h, max(0.0, rect.width() * 0.45))
        hh = min(h, max(0.0, rect.height() * 0.45))
        return hw, hh

    def hoverMoveEvent(self, event):
        editor = None
        if self.scene() and self.scene().views():
            editor = self.scene().views()[0].parent_editor
        if (editor and editor.current_tool is not None) or not self.isSelected():
            self.unsetCursor()
            super().hoverMoveEvent(event)
            return

        r = self.rect()
        hw, hh = self._get_clamped_handle_dims(r)
        pos = event.pos()
        if hw > 0 and hh > 0 and pos.x() >= r.right() - hw and pos.y() >= r.bottom() - hh:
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
            sc = self.scene()
            if sc:
                if self.comment_box and self.comment_box.scene() == sc:
                    sc.removeItem(self.comment_box)
                if self.comment_line and self.comment_line.scene() == sc:
                    sc.removeItem(self.comment_line)
                sc.removeItem(self)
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
        r = self.rect()
        hw, hh = self._get_clamped_handle_dims(r)
        if was_selected and hw > 0 and hh > 0 and event.pos().x() >= r.right() - hw and event.pos().y() >= r.bottom() - hh:
            self.resizing = True
            self.orig_rect = QRectF(r)
            self.orig_scene_pos = event.scenePos()
            event.accept()
        else:
            self.resizing = False

    def mouseMoveEvent(self, event):
        if self.resizing:
            diff = event.scenePos() - self.orig_scene_pos
            new_w = max(10.0, self.orig_rect.width() + diff.x())
            new_h = max(10.0, self.orig_rect.height() + diff.y())
            self.setRect(QRectF(self.orig_rect.x(), self.orig_rect.y(), new_w, new_h))
            self.update_comment_position()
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

        if changed and editor and hasattr(editor, "refresh_search_if_active") and self.scene():
            if any(isinstance(it, MovableTextItem) for it in self.scene().selectedItems()):
                editor.refresh_search_if_active()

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

    def paint(self, painter, option, widget=None):
        state = option.state
        option.state &= ~QStyle.StateFlag.State_Selected
        super().paint(painter, option, widget)
        option.state = state

        if self.isSelected():
            r = self.rect()
            pen_width = 2.0
            painter.setPen(QPen(QColor(0, 120, 215), pen_width, Qt.PenStyle.DashLine))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(r.adjusted(pen_width / 2, pen_width / 2, -pen_width / 2, -pen_width / 2))
            hw, hh = self._get_clamped_handle_dims(r)
            if hw > 0 and hh > 0:
                painter.setBrush(QColor(0, 120, 215))
                painter.setPen(Qt.PenStyle.NoPen)
                painter.drawRect(QRectF(r.right() - hw, r.bottom() - hh, hw, hh))
