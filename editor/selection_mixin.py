from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import QColor, QCursor, QFont, QPixmap
from PyQt6.QtWidgets import QColorDialog, QInputDialog

from editor.pixmap_items import MovablePixmapItem
from editor.text_highlight_items import HighlightItem, MovableTextItem


class SelectionMixin:
    """Floating context menu, selection synchronization, item formatting, duplication, deletion, and Z-order."""

    def show_floating_menu(self):
        if not hasattr(self, "scene") or self.scene is None:
            return
        if self.current_tool is not None:
            self.floating_menu.hide()
            return
        try:
            items = self.scene.selectedItems()
        except (RuntimeError, AttributeError):
            return
        if len(items) == 1:
            item = items[0]
            if not getattr(item, "type_str", None):
                self.floating_menu.hide()
                return

            rect = item.sceneBoundingRect()
            vp_rect = self.view.viewport().rect()
            if vp_rect.width() <= 0 or vp_rect.height() <= 0:
                self.floating_menu.hide()
                return
            visible_scene = self.view.mapToScene(vp_rect).boundingRect()
            if not visible_scene.intersects(rect):
                self.floating_menu.hide()
                return

            self.floating_menu.show_for_item(item)

            top_center_scene = QPointF(rect.center().x(), rect.top())
            view_pos = self.view.mapFromScene(top_center_scene)

            menu_w = self.floating_menu.width()
            menu_h = self.floating_menu.height()
            max_x = max(10, vp_rect.width() - menu_w - 10)
            max_y = max(10, vp_rect.height() - menu_h - 10)

            x = view_pos.x() - (menu_w // 2)
            y = view_pos.y() - menu_h - 15

            x = max(10, min(x, max_x))

            if y < 10:
                bottom_center_scene = QPointF(rect.center().x(), rect.bottom())
                bottom_view_pos = self.view.mapFromScene(bottom_center_scene)
                y = bottom_view_pos.y() + 15

            y = max(10, min(y, max_y))

            self.floating_menu.move(int(x), int(y))
            self.floating_menu.raise_()
        else:
            self.floating_menu.hide()

    def _update_highlight_color_btn(self):
        c = self.highlight_color
        self.btn_highlight_color.setStyleSheet(
            f"background-color: rgba({c.red()},{c.green()},{c.blue()},200); "
            f"border: 1px solid #555; border-radius: 4px;"
        )

    def set_highlight_color(self):
        color = QColorDialog.getColor(self.highlight_color, self, "Select Highlight Color")
        if color.isValid():
            self.highlight_color = color
            self._update_highlight_color_btn()

    def add_comment_to_selected(self):
        items = self.scene.selectedItems()
        if not items:
            return
        item = items[0]
        if isinstance(item, HighlightItem):
            current_text = item.comment_text if hasattr(item, "comment_text") else ""
            text, ok = QInputDialog.getMultiLineText(self, "Highlight Comment", "Enter your comment:", current_text)
            if ok:
                self.save_to_history()
                item.set_comment(text)
                if text:
                    self.bring_to_front(item)
                self.floating_menu.hide()

    def change_selected_color(self):
        items = self.scene.selectedItems()
        if not items:
            return
        item = items[0]

        if isinstance(item, HighlightItem):
            color = QColorDialog.getColor(item.highlight_color, self, "Select Highlight Color")
            if color.isValid():
                self.save_to_history()
                item._apply_color(color)
            return

        current_color = getattr(item, "color", Qt.GlobalColor.black)
        if isinstance(item, MovableTextItem):
            current_color = item.defaultTextColor()

        color = QColorDialog.getColor(QColor(current_color), self, "Select Item Color")
        if color.isValid():
            self.save_to_history()
            if isinstance(item, MovableTextItem):
                item.setDefaultTextColor(color)
            elif isinstance(item, MovablePixmapItem):
                item.color = color
                item.redraw()

    def toggle_selected_fill(self):
        items = self.scene.selectedItems()
        if not items:
            return
        item = items[0]
        if isinstance(item, MovablePixmapItem) and item.type_str in ["rect", "circle", "triangle"]:
            self.save_to_history()
            item.filled = not getattr(item, "filled", False)
            item.redraw()
            self.show_floating_menu()

    def duplicate_selected(self):
        items = self.scene.selectedItems()
        if not items:
            return
        src_item = items[0]

        self.save_to_history()

        # Get target position at mouse cursor location
        cursor_global_pos = QCursor.pos()
        cursor_view_pos = self.view.mapFromGlobal(cursor_global_pos)
        target_scene_pos = self.view.mapToScene(cursor_view_pos)

        new_item = None
        pending_comment = ""

        if isinstance(src_item, MovableTextItem):
            new_item = MovableTextItem(
                src_item.toPlainText(),
                font_size=src_item.font_size,
                letter_spacing=src_item.letter_spacing,
                font_family=getattr(src_item, "font_family", "Courier New"),
                bold=getattr(src_item, "font_bold", False),
                italic=getattr(src_item, "font_italic", False),
                underline=getattr(src_item, "font_underline", False),
            )
            new_item.setDefaultTextColor(src_item.defaultTextColor())
            new_item.setScale(src_item.scale())
            new_item.setRotation(src_item.rotation())
        elif isinstance(src_item, MovablePixmapItem):
            new_item = MovablePixmapItem(
                QPixmap(src_item.pixmap()),
                img_path=getattr(src_item, "img_path", None),
                item_type=src_item.type_str,
            )
            src_color = getattr(src_item, "color", Qt.GlobalColor.black)
            new_item.color = QColor(src_color)
            new_item.filled = getattr(src_item, "filled", False)
            new_item.border_width = getattr(src_item, "border_width", 3)
            sx = getattr(src_item, "scale_x", 1.0)
            sy = getattr(src_item, "scale_y", 1.0)
            if hasattr(src_item, "drawing_points"):
                new_item.drawing_points = list(src_item.drawing_points)
            new_item.setTransformOriginPoint(new_item.boundingRect().center())
            new_item.setScaleXY(sx, sy)
            new_item.setRotation(src_item.rotation())
        elif isinstance(src_item, HighlightItem):
            new_item = HighlightItem(
                QRectF(src_item.rect()),
                QColor(src_item.highlight_color),
            )
            if hasattr(src_item, "comment_text") and src_item.comment_text:
                pending_comment = src_item.comment_text

        if new_item:
            rect = new_item.boundingRect()
            if isinstance(new_item, MovablePixmapItem):
                new_item.setTransformOriginPoint(rect.center())
                new_item.setPos(target_scene_pos.x() - rect.center().x(), target_scene_pos.y() - rect.center().y())
            else:
                scale = new_item.scale() if new_item.scale() > 0 else 1.0
                new_item.setTransformOriginPoint(rect.center())
                new_item.setPos(
                    target_scene_pos.x() - (rect.width() * scale) / 2.0,
                    target_scene_pos.y() - (rect.height() * scale) / 2.0,
                )
            self.scene.addItem(new_item)
            if isinstance(new_item, HighlightItem) and pending_comment:
                new_item.set_comment(pending_comment)
            self.bring_to_front(new_item)

            # Immediately focus the new item
            self.scene.clearSelection()
            new_item.setSelected(True)
            self.show_floating_menu()
            if isinstance(new_item, MovableTextItem):
                self.refresh_search_if_active()

    def delete_selected(self):
        items_to_del = self.scene.selectedItems()
        if not items_to_del:
            return
        self.save_to_history()
        deleted_text = False
        for item in items_to_del:
            if isinstance(item, MovableTextItem):
                deleted_text = True
            if isinstance(item, HighlightItem):
                self._safe_remove_scene_item(item.comment_box)
                self._safe_remove_scene_item(item.comment_line)
            self._safe_remove_scene_item(item)
        self.floating_menu.hide()
        if deleted_text:
            self.refresh_search_if_active()

    def on_selection_changed(self):
        if not hasattr(self, "scene") or self.scene is None:
            return
        try:
            self.show_floating_menu()
            items = self.scene.selectedItems()
        except (RuntimeError, AttributeError):
            return
        if len(items) == 1 and isinstance(items[0], MovableTextItem):
            item = items[0]
            self.spin_spacing.blockSignals(True)
            self.spin_spacing.setValue(item.letter_spacing)
            self.spin_spacing.blockSignals(False)

            self.combo_font.blockSignals(True)
            idx = self.combo_font.findText(item.font_family)
            if idx >= 0:
                self.combo_font.setCurrentIndex(idx)
                self.combo_font.setFont(QFont(item.font_family, 11))
            self.combo_font.blockSignals(False)

            self.btn_bold.blockSignals(True)
            self.btn_bold.setChecked(getattr(item, "font_bold", False))
            self.btn_bold.blockSignals(False)

            self.btn_italic.blockSignals(True)
            self.btn_italic.setChecked(getattr(item, "font_italic", False))
            self.btn_italic.blockSignals(False)

            self.btn_underline.blockSignals(True)
            self.btn_underline.setChecked(getattr(item, "font_underline", False))
            self.btn_underline.blockSignals(False)

            self.spin_rotation.blockSignals(True)
            self.spin_rotation.setValue(item.rotation())
            self.spin_rotation.blockSignals(False)
        else:
            self.btn_bold.blockSignals(True)
            self.btn_bold.setChecked(False)
            self.btn_bold.blockSignals(False)

            self.btn_italic.blockSignals(True)
            self.btn_italic.setChecked(False)
            self.btn_italic.blockSignals(False)

            self.btn_underline.blockSignals(True)
            self.btn_underline.setChecked(False)
            self.btn_underline.blockSignals(False)

            if len(items) == 1 and isinstance(items[0], MovablePixmapItem):
                item = items[0]
                if hasattr(item, "border_width"):
                    self.spin_border.blockSignals(True)
                    self.spin_border.setValue(item.border_width)
                    self.spin_border.blockSignals(False)
                self.spin_rotation.blockSignals(True)
                self.spin_rotation.setValue(item.rotation())
                self.spin_rotation.blockSignals(False)
            else:
                self.spin_rotation.blockSignals(True)
                self.spin_rotation.setValue(0.0)
                self.spin_rotation.blockSignals(False)

    def toggle_bold(self):
        checked = self.btn_bold.isChecked()
        if self.current_tool == "text" and self.ghost_item:
            font = self.ghost_item.font()
            font.setBold(checked)
            self.ghost_item.setFont(font)

        targets = [item for item in self.scene.selectedItems() if isinstance(item, MovableTextItem)]
        if targets:
            self.save_to_history()
            for item in targets:
                old_tl = item.mapToScene(QPointF(0, 0))
                item.font_bold = checked
                font = item.font()
                font.setBold(checked)
                item.setFont(font)
                item.setTransformOriginPoint(item.boundingRect().center())
                item.setPos(item.pos() + (old_tl - item.mapToScene(QPointF(0, 0))))
            self.show_floating_menu()
            self.refresh_search_if_active()

    def toggle_italic(self):
        checked = self.btn_italic.isChecked()
        if self.current_tool == "text" and self.ghost_item:
            font = self.ghost_item.font()
            font.setItalic(checked)
            self.ghost_item.setFont(font)

        targets = [item for item in self.scene.selectedItems() if isinstance(item, MovableTextItem)]
        if targets:
            self.save_to_history()
            for item in targets:
                old_tl = item.mapToScene(QPointF(0, 0))
                item.font_italic = checked
                font = item.font()
                font.setItalic(checked)
                item.setFont(font)
                item.setTransformOriginPoint(item.boundingRect().center())
                item.setPos(item.pos() + (old_tl - item.mapToScene(QPointF(0, 0))))
            self.show_floating_menu()
            self.refresh_search_if_active()

    def toggle_underline(self):
        checked = self.btn_underline.isChecked()
        if self.current_tool == "text" and self.ghost_item:
            font = self.ghost_item.font()
            font.setUnderline(checked)
            self.ghost_item.setFont(font)

        targets = [item for item in self.scene.selectedItems() if isinstance(item, MovableTextItem)]
        if targets:
            self.save_to_history()
            for item in targets:
                old_tl = item.mapToScene(QPointF(0, 0))
                item.font_underline = checked
                font = item.font()
                font.setUnderline(checked)
                item.setFont(font)
                item.setTransformOriginPoint(item.boundingRect().center())
                item.setPos(item.pos() + (old_tl - item.mapToScene(QPointF(0, 0))))
            self.show_floating_menu()
            self.refresh_search_if_active()

    def update_border(self, val):
        self.shape_border_width = val
        if self.current_tool in ["check", "cross", "rect", "circle", "triangle", "line", "brush"] and self.ghost_item:
            current = self.current_tool
            self.set_tool(current)

        targets = [
            item
            for item in self.scene.selectedItems()
            if isinstance(item, MovablePixmapItem)
            and item.type_str in ["check", "cross", "rect", "circle", "triangle", "line", "brush"]
        ]
        if targets:
            self._save_history_coalesced("border")
            for item in targets:
                item.border_width = val
                item.redraw()
            self.show_floating_menu()

    def update_rotation(self, val):
        targets = [
            item
            for item in self.scene.selectedItems()
            if isinstance(item, (MovablePixmapItem, MovableTextItem))
        ]
        if targets:
            self._save_history_coalesced("rotation")
            rotated_text = False
            for item in targets:
                rect = item.boundingRect()
                center = rect.center()
                old_center_scene = item.mapToScene(center)
                item.setTransformOriginPoint(center)
                item.setRotation(val)
                new_center_scene = item.mapToScene(center)
                item.setPos(item.pos() + (old_center_scene - new_center_scene))
                if isinstance(item, MovableTextItem):
                    rotated_text = True
            self.show_floating_menu()
            if rotated_text:
                self.schedule_search_refresh_if_active()

    def update_font_family(self, family):
        self.combo_font.setFont(QFont(family, 11))
        if self.current_tool == "text" and self.ghost_item:
            font = self.ghost_item.font()
            font.setFamily(family)
            self.ghost_item.setFont(font)

        targets = [item for item in self.scene.selectedItems() if isinstance(item, MovableTextItem)]
        if targets:
            self.save_to_history()
            for item in targets:
                old_tl = item.mapToScene(QPointF(0, 0))
                item.font_family = family
                font = item.font()
                font.setFamily(family)
                item.setFont(font)
                item.setTransformOriginPoint(item.boundingRect().center())
                item.setPos(item.pos() + (old_tl - item.mapToScene(QPointF(0, 0))))
            self.show_floating_menu()
            self.refresh_search_if_active()

    def update_spacing(self, val):
        if self.current_tool == "text" and self.ghost_item:
            font = self.ghost_item.font()
            font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, val)
            self.ghost_item.setFont(font)
            # Reposition ghost item (left-aligned for text)
            pos = self.view.mapFromGlobal(QCursor.pos())
            scene_pos = self.view.mapToScene(pos)
            self.ghost_item.setPos(scene_pos.x(), scene_pos.y())

        targets = [item for item in self.scene.selectedItems() if isinstance(item, MovableTextItem)]
        if targets:
            self._save_history_coalesced("spacing")
            for item in targets:
                old_tl = item.mapToScene(QPointF(0, 0))
                item.letter_spacing = val
                font = item.font()
                font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, val)
                item.setFont(font)
                item.setTransformOriginPoint(item.boundingRect().center())
                item.setPos(item.pos() + (old_tl - item.mapToScene(QPointF(0, 0))))
            self.show_floating_menu()
            self.schedule_search_refresh_if_active()

    def bring_to_front(self, item):
        """Increase Z-value of the item and its children within their respective layers."""
        if isinstance(item, HighlightItem):
            self.z_highlight += 0.01
            item.setZValue(self.z_highlight)
            if item.comment_line:
                item.comment_line.setZValue(self.z_highlight + 0.001)
            if item.comment_box:
                self.z_comment += 0.01
                item.comment_box.setZValue(self.z_comment)
        elif isinstance(item, (MovableTextItem, MovablePixmapItem)):
            self.z_general += 0.01
            item.setZValue(self.z_general)

        self.update_page_info()
