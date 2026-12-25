from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import QColor, QCursor, QFont, QPixmap
from PyQt6.QtWidgets import QApplication, QColorDialog, QInputDialog, QLineEdit, QPlainTextEdit

from editor.pixmap_items import MovablePixmapItem
from editor.redaction_item import RedactionItem
from editor.text_highlight_items import HighlightItem, MovableTextItem

_COLORABLE_PIXMAP_TYPES = frozenset({"check", "cross", "rect", "circle", "triangle", "line", "arrow", "brush"})


class SelectionMixin:
    """Floating context menu, selection synchronization, item formatting, duplication, deletion, and Z-order."""

    def _hide_selection_menus(self):
        if hasattr(self, "floating_menu") and self.floating_menu is not None:
            self.floating_menu.hide()
        multi = getattr(self, "multi_select_menu", None)
        if multi is not None:
            multi.hide()

    def _place_floating_widget(self, widget, rect: QRectF):
        vp_rect = self.view.viewport().rect()
        top_center_scene = QPointF(rect.center().x(), rect.top())
        view_pos = self.view.mapFromScene(top_center_scene)

        menu_w = widget.width()
        menu_h = widget.height()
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
        widget.move(int(x), int(y))
        widget.raise_()

    def show_floating_menu(self):
        if not hasattr(self, "scene") or self.scene is None:
            return
        if self.current_tool is not None:
            self._hide_selection_menus()
            return
        try:
            items = self.scene.selectedItems()
        except (RuntimeError, AttributeError):
            return

        multi = getattr(self, "multi_select_menu", None)
        if len(items) == 1:
            if multi is not None:
                multi.hide()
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
            self._place_floating_widget(self.floating_menu, rect)
        elif len(items) >= 2:
            # Keep single-item FloatingMenu hidden during multi-selection (contract preserved)
            self.floating_menu.hide()
            if multi is None:
                return
            valid = [it for it in items if getattr(it, "type_str", None)]
            if len(valid) < 2:
                multi.hide()
                return
            combined = QRectF(valid[0].sceneBoundingRect())
            for it in valid[1:]:
                combined = combined.united(it.sceneBoundingRect())
            vp_rect = self.view.viewport().rect()
            if vp_rect.width() <= 0 or vp_rect.height() <= 0:
                multi.hide()
                return
            visible_scene = self.view.mapToScene(vp_rect).boundingRect()
            if not visible_scene.intersects(combined):
                multi.hide()
                return
            multi.show_for_items(valid)
            self._place_floating_widget(multi, combined)
        else:
            self._hide_selection_menus()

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
            if ok and text != current_text:
                self.save_to_history()
                item.set_comment(text)
                if text:
                    self.bring_to_front(item)
                self.floating_menu.hide()

    def change_selected_color(self):
        items = self.scene.selectedItems()
        if not items:
            return

        targets = [
            it
            for it in items
            if isinstance(it, (HighlightItem, MovableTextItem))
            or (isinstance(it, MovablePixmapItem) and getattr(it, "type_str", None) in _COLORABLE_PIXMAP_TYPES)
        ]
        if not targets:
            return

        first = targets[0]
        if isinstance(first, HighlightItem):
            init_color = QColor(first.highlight_color)
            title = "Select Highlight Color" if len(targets) == 1 else "Select Color for Selected Items"
        elif isinstance(first, MovableTextItem):
            init_color = QColor(first.defaultTextColor())
            title = "Select Item Color" if len(targets) == 1 else "Select Color for Selected Items"
        else:
            init_color = QColor(getattr(first, "color", Qt.GlobalColor.black))
            title = "Select Item Color" if len(targets) == 1 else "Select Color for Selected Items"

        color = QColorDialog.getColor(init_color, self, title)
        if not color.isValid():
            return

        self.save_to_history()
        for it in targets:
            if isinstance(it, HighlightItem):
                it._apply_color(color)
            elif isinstance(it, MovableTextItem):
                it.setDefaultTextColor(color)
            elif isinstance(it, MovablePixmapItem):
                it.color = QColor(color)
                it.redraw()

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

    def _clone_scene_item(self, src_item):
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
                bg_color=getattr(src_item, "bg_color", None),
                alignment=getattr(src_item, "text_alignment", "left"),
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
            if src_item.type_str in _COLORABLE_PIXMAP_TYPES:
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
        elif isinstance(src_item, RedactionItem):
            new_item = RedactionItem(QRectF(src_item.rect()))
        return new_item, pending_comment

    def duplicate_selected(self):
        items = [it for it in self.scene.selectedItems() if getattr(it, "type_str", None)]
        if not items:
            return

        self.save_to_history()

        if len(items) == 1:
            src_item = items[0]
            cursor_global_pos = QCursor.pos()
            cursor_view_pos = self.view.mapFromGlobal(cursor_global_pos)
            target_scene_pos = self.view.mapToScene(cursor_view_pos)

            new_item, pending_comment = self._clone_scene_item(src_item)
            if new_item is None:
                return
            rect = new_item.boundingRect()
            new_item.setTransformOriginPoint(rect.center())
            new_item.setPos(target_scene_pos.x() - rect.center().x(), target_scene_pos.y() - rect.center().y())
            self.scene.addItem(new_item)
            if isinstance(new_item, HighlightItem) and pending_comment:
                new_item.set_comment(pending_comment)
            self.bring_to_front(new_item)

            self.scene.clearSelection()
            new_item.setSelected(True)
            self.show_floating_menu()
            if isinstance(new_item, MovableTextItem):
                self.refresh_search_if_active()
            return

        # Multi-select bulk duplicate: preserve exact relative layout shifted by (+20, +20)
        offset = QPointF(20.0, 20.0)
        created = []
        created_text = False
        for src_item in items:
            new_item, pending_comment = self._clone_scene_item(src_item)
            if new_item is None:
                continue
            rect = new_item.boundingRect()
            new_item.setTransformOriginPoint(rect.center())
            new_item.setPos(src_item.pos() + offset)
            self.scene.addItem(new_item)
            if isinstance(new_item, HighlightItem) and pending_comment:
                new_item.set_comment(pending_comment)
            self.bring_to_front(new_item)
            created.append(new_item)
            if isinstance(new_item, MovableTextItem):
                created_text = True

        if created:
            self.scene.blockSignals(True)
            self.scene.clearSelection()
            for it in created:
                it.setSelected(True)
            self.scene.blockSignals(False)
            self.on_selection_changed()
            if created_text:
                self.refresh_search_if_active()

    def align_selected(self, mode: str) -> bool:
        """Align 2+ selected annotations along their left edges, horizontal center, or top edges."""
        if mode not in ("left", "center", "top"):
            return False
        items = [it for it in self.scene.selectedItems() if getattr(it, "type_str", None)]
        if len(items) < 2:
            return False

        rects = [it.sceneBoundingRect() for it in items]
        deltas = []
        if mode == "left":
            target_x = min(r.left() for r in rects)
            deltas = [(target_x - r.left(), 0.0) for r in rects]
        elif mode == "center":
            target_cx = sum(r.center().x() for r in rects) / len(rects)
            deltas = [(target_cx - r.center().x(), 0.0) for r in rects]
        else:
            target_y = min(r.top() for r in rects)
            deltas = [(0.0, target_y - r.top()) for r in rects]

        if not any(abs(dx) > 1e-4 or abs(dy) > 1e-4 for dx, dy in deltas):
            return False

        self.save_to_history()
        moved_text = False
        for it, (dx, dy) in zip(items, deltas):
            if abs(dx) > 1e-4 or abs(dy) > 1e-4:
                it.moveBy(dx, dy)
                if isinstance(it, HighlightItem):
                    it.update_comment_position()
                elif isinstance(it, MovableTextItem):
                    moved_text = True

        self.show_floating_menu()
        if moved_text:
            self.refresh_search_if_active()
        return True

    def select_all_items(self):
        """Ctrl+A: select all text in a non-empty focused input field, or select all annotations on the canvas."""
        fw = QApplication.focusWidget()
        if isinstance(fw, QLineEdit) and fw.text():
            fw.selectAll()
            return
        if isinstance(fw, QPlainTextEdit) and fw.toPlainText():
            fw.selectAll()
            return
        if not hasattr(self, "scene") or self.scene is None:
            return
        if self.current_tool is not None:
            self.cancel_active_tool()
        targets = [
            it
            for it in self.scene.items()
            if isinstance(it, (MovableTextItem, MovablePixmapItem, HighlightItem, RedactionItem))
        ]
        if not targets:
            return
        self.scene.blockSignals(True)
        self.scene.clearSelection()
        for it in targets:
            it.setSelected(True)
        self.scene.blockSignals(False)
        self.on_selection_changed()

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
        self._hide_selection_menus()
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

            if hasattr(self, "spin_font_size"):
                self.spin_font_size.blockSignals(True)
                self.spin_font_size.setValue(float(getattr(item, "font_size", 16.0)))
                self.spin_font_size.blockSignals(False)
            if hasattr(self, "btn_text_bg"):
                has_bg = isinstance(getattr(item, "bg_color", None), QColor) and item.bg_color.isValid()
                self.btn_text_bg.blockSignals(True)
                self.btn_text_bg.setChecked(has_bg)
                self.btn_text_bg.blockSignals(False)
            if hasattr(self, "btn_text_align"):
                self._sync_text_align_button(getattr(item, "text_alignment", "left"))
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
                    self.shape_border_width = item.border_width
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
        if self.current_tool in ["check", "cross", "rect", "circle", "triangle", "line", "arrow", "brush"] and self.ghost_item:
            current = self.current_tool
            self.set_tool(current, focus_view=False)

        targets = [
            item
            for item in self.scene.selectedItems()
            if isinstance(item, MovablePixmapItem)
            and item.type_str in ["check", "cross", "rect", "circle", "triangle", "line", "arrow", "brush"]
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

        if hasattr(self, "view") and self.view is not None:
            self.view.setFocus()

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

    def update_font_size(self, val):
        pt = max(6.0, min(144.0, float(val)))
        if self.current_tool == "text" and self.ghost_item:
            font = self.ghost_item.font()
            font.setPointSizeF(pt)
            self.ghost_item.setFont(font)

        targets = [item for item in self.scene.selectedItems() if isinstance(item, MovableTextItem)]
        if targets:
            self._save_history_coalesced("font_size")
            for item in targets:
                old_tl = item.mapToScene(QPointF(0, 0))
                item.set_font_size(pt)
                item.setTransformOriginPoint(item.boundingRect().center())
                item.setPos(item.pos() + (old_tl - item.mapToScene(QPointF(0, 0))))
            self.show_floating_menu()
            self.schedule_search_refresh_if_active()

    def toggle_text_bg(self):
        checked = bool(self.btn_text_bg.isChecked()) if hasattr(self, "btn_text_bg") else False
        self.text_bg_enabled = checked
        targets = [item for item in self.scene.selectedItems() if isinstance(item, MovableTextItem)]
        if targets:
            self.save_to_history()
            new_bg = QColor(255, 255, 255) if checked else None
            for item in targets:
                item.set_bg_color(new_bg)
            self.show_floating_menu()

    def _sync_text_align_button(self, align: str):
        btn = getattr(self, "btn_text_align", None)
        if btn is None:
            return
        icons = {"left": "⬅", "center": "⬌", "right": "➡"}
        labels = {"left": "Left", "center": "Center", "right": "Right"}
        btn.setText(icons.get(align, "⬅"))
        btn.setToolTip(f"Text Alignment: {labels.get(align, 'Left')} (click to cycle)")

    def cycle_text_alignment(self):
        order = ("left", "center", "right")
        targets = [item for item in self.scene.selectedItems() if isinstance(item, MovableTextItem)]
        cur = getattr(targets[0], "text_alignment", self.text_alignment) if targets else getattr(self, "text_alignment", "left")
        next_align = order[(order.index(cur) + 1) % len(order)] if cur in order else "left"
        self.text_alignment = next_align
        self._sync_text_align_button(next_align)
        if targets:
            self.save_to_history()
            for item in targets:
                old_tl = item.mapToScene(QPointF(0, 0))
                item.set_text_alignment(next_align)
                item.setTransformOriginPoint(item.boundingRect().center())
                item.setPos(item.pos() + (old_tl - item.mapToScene(QPointF(0, 0))))
            self.show_floating_menu()

    def send_to_back_selected(self):
        """Send selected annotation item(s) behind sibling items in their layer while staying above PDF pages."""
        items = self.scene.selectedItems()
        if not items:
            return
        self.save_to_history()
        for item in items:
            if isinstance(item, HighlightItem):
                siblings = [
                    it.zValue()
                    for it in self.scene.items()
                    if isinstance(it, HighlightItem) and it is not item
                ]
                min_z = min(siblings) if siblings else 10.0
                new_z = max(1.0, min_z - 0.05)
                item.setZValue(new_z)
                if item.comment_line is not None:
                    item.comment_line.setZValue(new_z + 0.001)
            elif isinstance(item, (MovableTextItem, MovablePixmapItem, RedactionItem)):
                siblings = [
                    it.zValue()
                    for it in self.scene.items()
                    if isinstance(it, (MovableTextItem, MovablePixmapItem, RedactionItem)) and it is not item
                ]
                min_z = min(siblings) if siblings else 100.0
                new_z = max(20.0, min_z - 0.05)
                item.setZValue(new_z)
        self.show_floating_menu()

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
        elif isinstance(item, (MovableTextItem, MovablePixmapItem, RedactionItem)):
            self.z_general += 0.01
            item.setZValue(max(900.0, self.z_general) if isinstance(item, RedactionItem) else self.z_general)

        self.update_page_info()
