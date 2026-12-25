import math

from PyQt6.QtCore import QEvent, QPointF, QRectF, Qt
from PyQt6.QtGui import QColor, QPainter, QPainterPath, QPen, QPixmap, QPolygonF, QTransform
from PyQt6.QtWidgets import QGraphicsPixmapItem, QStyle

SHAPE_INNER_SIZE = 50
MARK_INNER_SIZE = 26


def compute_shape_margin(border_width):
    bw = max(0.0, float(border_width))
    return max(5, int(math.ceil(bw / 2.0)) + 2)


def compute_mark_margin(border_width):
    bw = max(0.0, float(border_width))
    return max(2, int(math.ceil(bw / 2.0)) + 1)


def render_shape_mark_pixmap(item_type, color, border_width, filled=False):
    """Render a vector shape or mark into an unclipped transparent QPixmap; returns (pixmap, float_margin)."""
    bw = max(0.0, float(border_width))
    if item_type in ("check", "cross"):
        pad = compute_mark_margin(bw)
        size = MARK_INNER_SIZE + 2 * pad
        pixmap = QPixmap(size, size)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        pen = QPen(
            color,
            bw,
            Qt.PenStyle.SolidLine,
            Qt.PenCapStyle.RoundCap,
            Qt.PenJoinStyle.RoundJoin,
        )
        painter.setPen(pen)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if item_type == "check":
            path = QPainterPath(QPointF(pad + 3, pad + 13))
            path.lineTo(QPointF(pad + 10, pad + 23))
            path.lineTo(QPointF(pad + 26, pad + 3))
            painter.drawPath(path)
        else:
            painter.drawLine(pad + 3, pad + 3, pad + 23, pad + 23)
            painter.drawLine(pad + 23, pad + 3, pad + 3, pad + 23)
        painter.end()
        return pixmap, float(pad)

    if item_type in ("rect", "circle", "triangle", "line", "arrow"):
        pad = compute_shape_margin(bw)
        size = SHAPE_INNER_SIZE + 2 * pad
        pixmap = QPixmap(size, size)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        pen = QPen(color, bw)
        painter.setPen(pen)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if item_type in ("rect", "circle", "triangle"):
            if filled:
                painter.setBrush(color)
            else:
                painter.setBrush(Qt.BrushStyle.NoBrush)
            if item_type == "rect":
                painter.drawRect(pad, pad, SHAPE_INNER_SIZE, SHAPE_INNER_SIZE)
            elif item_type == "circle":
                painter.drawEllipse(pad, pad, SHAPE_INNER_SIZE, SHAPE_INNER_SIZE)
            elif item_type == "triangle":
                poly = QPolygonF(
                    [
                        QPointF(pad + SHAPE_INNER_SIZE / 2.0, pad),
                        QPointF(pad + SHAPE_INNER_SIZE, pad + SHAPE_INNER_SIZE),
                        QPointF(pad, pad + SHAPE_INNER_SIZE),
                    ]
                )
                painter.drawPolygon(poly)
        elif item_type == "arrow":
            mid_y = pad + SHAPE_INNER_SIZE / 2.0
            head_len = 14.0
            head_half_h = 9.0
            painter.drawLine(QPointF(pad, mid_y), QPointF(pad + SHAPE_INNER_SIZE - head_len * 0.7, mid_y))
            head = QPolygonF(
                [
                    QPointF(pad + SHAPE_INNER_SIZE, mid_y),
                    QPointF(pad + SHAPE_INNER_SIZE - head_len, mid_y - head_half_h),
                    QPointF(pad + SHAPE_INNER_SIZE - head_len, mid_y + head_half_h),
                ]
            )
            painter.setBrush(color)
            painter.setPen(QPen(color, max(1.0, bw * 0.3)))
            painter.drawPolygon(head)
        else:
            mid_y = pad + SHAPE_INNER_SIZE // 2
            painter.drawLine(pad, mid_y, pad + SHAPE_INNER_SIZE, mid_y)
        painter.end()
        return pixmap, float(pad)

    return QPixmap(), 0.0


class MovablePixmapItem(QGraphicsPixmapItem):
    def __init__(self, pixmap, img_path=None, item_type="image"):
        super().__init__(pixmap)
        self.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
        self.setFlags(
            QGraphicsPixmapItem.GraphicsItemFlag.ItemIsMovable
            | QGraphicsPixmapItem.GraphicsItemFlag.ItemIsSelectable
            | QGraphicsPixmapItem.GraphicsItemFlag.ItemSendsGeometryChanges
        )
        self.setAcceptHoverEvents(True)
        self.resizing = False
        self.handle_size = 3
        self.img_path = img_path
        self.type_str = item_type
        self.scale_x = 1.0
        self.scale_y = 1.0
        self._rot_angle = 0.0
        self._pre_interaction_state = None
        self._orig_pos_snap = None
        self._orig_scale_x_snap = None
        self._orig_scale_y_snap = None
        if item_type in ("rect", "circle", "triangle", "line", "arrow"):
            if pixmap is not None and not pixmap.isNull() and pixmap.width() >= SHAPE_INNER_SIZE:
                self.draw_margin = max(5.0, (pixmap.width() - SHAPE_INNER_SIZE) / 2.0)
            else:
                self.draw_margin = 5.0
        elif item_type in ("check", "cross"):
            if pixmap is not None and not pixmap.isNull() and pixmap.width() >= MARK_INNER_SIZE:
                self.draw_margin = max(2.0, (pixmap.width() - MARK_INNER_SIZE) / 2.0)
            else:
                self.draw_margin = 2.0

    def _update_transform(self):
        origin = self.transformOriginPoint()
        ox, oy = origin.x(), origin.y()
        t = QTransform()
        t.translate(ox, oy)
        t.rotate(self._rot_angle)
        t.scale(self.scale_x, self.scale_y)
        t.translate(-ox, -oy)
        self.setTransform(t)

    def rotation(self):
        return self._rot_angle

    def setRotation(self, angle):
        self._rot_angle = float(angle)
        super().setRotation(0.0)
        self._update_transform()

    def setTransformOriginPoint(self, *args):
        if len(args) == 1:
            pt = QPointF(args[0])
        elif len(args) == 2:
            pt = QPointF(float(args[0]), float(args[1]))
        else:
            raise TypeError("setTransformOriginPoint expects (QPointF) or (x, y)")
        super().setTransformOriginPoint(pt)
        self._update_transform()

    def setScale(self, scale):
        self.scale_x = float(scale)
        self.scale_y = float(scale)
        self._update_transform()

    def setScaleXY(self, sx, sy):
        self.scale_x = float(sx)
        self.scale_y = float(sy)
        self._update_transform()

    def get_handle_size(self):
        scale = max(self.scale_x, self.scale_y)
        if scale <= 0:
            scale = 1.0
        return 3.0 / scale

    def get_handle_margins(self):
        sx = self.scale_x if self.scale_x > 0 else 1.0
        sy = self.scale_y if self.scale_y > 0 else 1.0
        base_px = 4.0
        if self.scene() and self.scene().views():
            zoom = getattr(self.scene().views()[0].parent_editor, "view_zoom", 1.0)
            if zoom > 0:
                base_px = max(3.0, min(12.0, 6.0 / zoom))
        return (base_px / sx, base_px / sy)

    def get_handle_area(self, pos):
        rect = self.boundingRect()
        if rect.width() <= 0 or rect.height() <= 0:
            return None
        hx, hy = self.get_handle_margins()
        hx = min(hx, rect.width() * 0.45)
        hy = min(hy, rect.height() * 0.45)
        x, y = pos.x(), pos.y()
        in_right = x >= rect.right() - hx
        in_bottom = y >= rect.bottom() - hy

        if in_right and in_bottom:
            return "corner"
        elif in_right:
            return "right"
        elif in_bottom:
            return "bottom"
        return None

    def redraw(self):
        if not hasattr(self, "color"):
            return
        self.prepareGeometryChange()
        bw = getattr(self, "border_width", 3)
        if self.type_str in ("check", "cross", "rect", "circle", "triangle", "line", "arrow"):
            existing_pm = self.pixmap()
            has_existing = not existing_pm.isNull() and existing_pm.width() > 0 and existing_pm.height() > 0
            old_w = existing_pm.width() if has_existing else 0
            old_h = existing_pm.height() if has_existing else 0
            old_center_scene = (
                self.mapToScene(QPointF(old_w / 2.0, old_h / 2.0)) if has_existing and self.scene() else None
            )
            pixmap, margin = render_shape_mark_pixmap(
                self.type_str,
                self.color,
                bw,
                filled=getattr(self, "filled", False),
            )
            self.draw_margin = margin
            self.setPixmap(pixmap)
            if old_center_scene is not None and (pixmap.width() != old_w or pixmap.height() != old_h):
                old_origin = self.transformOriginPoint()
                if old_origin != QPointF(0.0, 0.0):
                    dx = (pixmap.width() - old_w) / 2.0
                    dy = (pixmap.height() - old_h) / 2.0
                    self.setTransformOriginPoint(QPointF(old_origin.x() + dx, old_origin.y() + dy))
                new_center_scene = self.mapToScene(QPointF(pixmap.width() / 2.0, pixmap.height() / 2.0))
                self.setPos(self.pos() + (old_center_scene - new_center_scene))
        elif self.type_str == "brush":
            if hasattr(self, "drawing_points") and self.drawing_points:
                pad = bw + 2.0
                min_x = min(p[0] for p in self.drawing_points)
                max_x = max(p[0] for p in self.drawing_points)
                min_y = min(p[1] for p in self.drawing_points)
                max_y = max(p[1] for p in self.drawing_points)
                existing_pm = self.pixmap()
                has_existing = not existing_pm.isNull() and existing_pm.width() > 0 and existing_pm.height() > 0
                if (
                    has_existing
                    and min_x >= pad - 0.5
                    and min_y >= pad - 0.5
                    and max_x + pad <= existing_pm.width() + 0.5
                    and max_y + pad <= existing_pm.height() + 0.5
                ):
                    w = existing_pm.width()
                    h = existing_pm.height()
                else:
                    old_anchor = self.mapToScene(QPointF(min_x, min_y)) if has_existing and self.scene() else None
                    dx = max(0.0, pad - min_x)
                    dy = max(0.0, pad - min_y)
                    if dx > 0.0 or dy > 0.0:
                        self.drawing_points = [(p[0] + dx, p[1] + dy) for p in self.drawing_points]
                        min_x += dx
                        max_x += dx
                        min_y += dy
                        max_y += dy
                    req_w = max(1, int(math.ceil(max_x + pad)))
                    req_h = max(1, int(math.ceil(max_y + pad)))
                    w = max(existing_pm.width(), req_w) if has_existing else req_w
                    h = max(existing_pm.height(), req_h) if has_existing else req_h
                    pixmap = QPixmap(w, h)
                    pixmap.fill(Qt.GlobalColor.transparent)
                    painter = QPainter(pixmap)
                    pen = QPen(
                        self.color,
                        bw,
                        Qt.PenStyle.SolidLine,
                        Qt.PenCapStyle.RoundCap,
                        Qt.PenJoinStyle.RoundJoin,
                    )
                    painter.setPen(pen)
                    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                    path = QPainterPath()
                    for i, p in enumerate(self.drawing_points):
                        if i == 0:
                            path.moveTo(p[0], p[1])
                        else:
                            path.lineTo(p[0], p[1])
                    painter.drawPath(path)
                    painter.end()
                    self.setPixmap(pixmap)
                    if old_anchor is not None:
                        new_anchor = self.mapToScene(QPointF(min_x, min_y))
                        self.setPos(self.pos() + (old_anchor - new_anchor))
                    return
                pixmap = QPixmap(w, h)
                pixmap.fill(Qt.GlobalColor.transparent)
                painter = QPainter(pixmap)
                pen = QPen(
                    self.color,
                    bw,
                    Qt.PenStyle.SolidLine,
                    Qt.PenCapStyle.RoundCap,
                    Qt.PenJoinStyle.RoundJoin,
                )
                painter.setPen(pen)
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                path = QPainterPath()
                for i, p in enumerate(self.drawing_points):
                    if i == 0:
                        path.moveTo(p[0], p[1])
                    else:
                        path.lineTo(p[0], p[1])
                painter.drawPath(path)
                painter.end()
                self.setPixmap(pixmap)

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

        area = self.get_handle_area(event.pos())
        if area == "corner":
            self.setCursor(Qt.CursorShape.SizeFDiagCursor)
        elif area == "right":
            self.setCursor(Qt.CursorShape.SizeHorCursor)
        elif area == "bottom":
            self.setCursor(Qt.CursorShape.SizeVerCursor)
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
        self._orig_scale_x_snap = self.scale_x
        self._orig_scale_y_snap = self.scale_y

        if editor and hasattr(editor, "bring_to_front"):
            editor.bring_to_front(self)

        super().mousePressEvent(event)

        area = self.get_handle_area(event.pos()) if was_selected else None
        if area:
            self.setSelected(True)
            self.resizing = True
            self.resize_mode = area
            self.orig_scale_x = self.scale_x
            self.orig_scale_y = self.scale_y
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
            # Map the scene diff to the item's local rotation orientation
            trans = QTransform().rotate(-self.rotation())
            local_diff = trans.map(diff)

            orig_scene_width = rect.width() * self.orig_scale_x
            orig_scene_height = rect.height() * self.orig_scale_y
            if orig_scene_width <= 0 or orig_scene_height <= 0:
                event.accept()
                return

            new_scale_x = self.orig_scale_x
            new_scale_y = self.orig_scale_y

            if self.resize_mode == "corner":
                min_scale_factor = min(1.0, max(10.0 / orig_scene_width, 10.0 / orig_scene_height))
                raw_scale_factor = (orig_scene_width + local_diff.x()) / orig_scene_width
                scale_factor = max(min_scale_factor, raw_scale_factor)
                new_scale_x = self.orig_scale_x * scale_factor
                new_scale_y = self.orig_scale_y * scale_factor
            elif self.resize_mode == "right":
                min_w = min(10.0, orig_scene_width)
                new_scene_width = max(min_w, orig_scene_width + local_diff.x())
                new_scale_x = new_scene_width / rect.width()
            elif self.resize_mode == "bottom":
                min_h = min(10.0, orig_scene_height)
                new_scene_height = max(min_h, orig_scene_height + local_diff.y())
                new_scale_y = new_scene_height / rect.height()

            self.setScaleXY(new_scale_x, new_scale_y)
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
                # Save the max scale to use for new items
                editor.last_scales[self.type_str] = max(self.scale_x, self.scale_y)

        changed = (
            self._orig_pos_snap is not None and self.pos() != self._orig_pos_snap
        ) or (
            self._orig_scale_x_snap is not None and self.scale_x != self._orig_scale_x_snap
        ) or (
            self._orig_scale_y_snap is not None and self.scale_y != self._orig_scale_y_snap
        )
        if changed and self._pre_interaction_state is not None and editor and hasattr(editor, "_commit_history_snapshot"):
            editor._commit_history_snapshot(self._pre_interaction_state)
        self._pre_interaction_state = None
        self._orig_pos_snap = None
        self._orig_scale_x_snap = None
        self._orig_scale_y_snap = None

        if changed and editor and hasattr(editor, "refresh_search_if_active") and self.scene():
            if any(getattr(it, "type_str", None) == "text" for it in self.scene().selectedItems()):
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
            scale_x = self.scale_x if self.scale_x > 0 else 1.0
            scale_y = self.scale_y if self.scale_y > 0 else 1.0

            # Use inverse scaling for the pen so the border looks uniform
            painter.save()
            painter.setTransform(QTransform().scale(1 / scale_x, 1 / scale_y), True)

            rect = self.boundingRect()
            scaled_rect = QRectF(
                rect.x() * scale_x,
                rect.y() * scale_y,
                rect.width() * scale_x,
                rect.height() * scale_y,
            )

            pen_width = 2.0
            painter.setPen(QPen(QColor(0, 120, 215), pen_width, Qt.PenStyle.DashLine))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(scaled_rect.adjusted(pen_width / 2, pen_width / 2, -pen_width / 2, -pen_width / 2))

            h_size = 3.0
            painter.setBrush(QColor(0, 120, 215))
            painter.setPen(Qt.PenStyle.NoPen)

            # Corner
            painter.drawRect(QRectF(scaled_rect.right() - h_size, scaled_rect.bottom() - h_size, h_size, h_size))
            # Right edge
            painter.drawRect(
                QRectF(scaled_rect.right() - h_size, scaled_rect.center().y() - h_size / 2, h_size, h_size)
            )
            # Bottom edge
            painter.drawRect(
                QRectF(scaled_rect.center().x() - h_size / 2, scaled_rect.bottom() - h_size, h_size, h_size)
            )

            painter.restore()
