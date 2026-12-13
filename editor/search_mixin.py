import logging

from PyQt6.QtCore import QRectF

from editor.constants import MAX_SEARCH_MATCHES, PDF_ZOOM
from editor.text_highlight_items import MovableTextItem
from editor.widgets import SearchHighlightItem

logger = logging.getLogger(__name__)


class SearchMixin:
    """In-PDF full-text and editable text-block search with highlighted overlays and navigation."""

    def focus_search(self):
        if hasattr(self, "search_input"):
            self.search_input.setFocus()
            self.search_input.selectAll()

    def clear_search(self):
        if hasattr(self, "_search_debounce_timer"):
            self._search_debounce_timer.stop()
        for item in getattr(self, "search_highlight_items", []):
            self._safe_remove_scene_item(item)
        self.search_highlight_items.clear()
        self.search_matches.clear()
        self.current_search_index = -1
        self._search_truncated = False
        if hasattr(self, "lbl_search_count"):
            self.lbl_search_count.setText("0 / 0")
            self.lbl_search_count.setStyleSheet(
                "color: #888888; font-weight: bold; margin-left: 4px; margin-right: 4px;"
            )
        if hasattr(self, "btn_search_prev"):
            self.btn_search_prev.setEnabled(False)
        if hasattr(self, "btn_search_next"):
            self.btn_search_next.setEnabled(False)

    def on_search_text_changed(self, text):
        query = text.strip()
        if not query:
            self.clear_search()
            return
        self._search_debounce_timer.start(180)

    def schedule_search_refresh_if_active(self):
        if hasattr(self, "search_input") and self.search_input.text().strip():
            self._search_debounce_timer.start(180)

    def refresh_search_if_active(self):
        if hasattr(self, "search_input") and self.search_input.text().strip():
            self.perform_search()

    def perform_search(self, query=None):
        if hasattr(self, "_search_debounce_timer"):
            self._search_debounce_timer.stop()
        if query is None:
            query = self.search_input.text()
        query = str(query).strip() if query is not None else ""
        if not query:
            self.clear_search()
            return

        # Clear previous highlights
        for item in self.search_highlight_items:
            self._safe_remove_scene_item(item)
        self.search_highlight_items.clear()
        self.search_matches.clear()
        self.current_search_index = -1
        self._search_truncated = False

        if not self.doc or not self.page_rects:
            self.lbl_search_count.setText("0 / 0")
            self.lbl_search_count.setStyleSheet(
                "color: #888888; font-weight: bold; margin-left: 4px; margin-right: 4px;"
            )
            self.btn_search_prev.setEnabled(False)
            self.btn_search_next.setEnabled(False)
            return

        pad_x = 2.0
        pad_y = 1.0

        # 1. Search in base PDF document (capped to prevent UI freezes on 1-letter queries)
        for page_num in range(len(self.doc)):
            if len(self.search_matches) >= MAX_SEARCH_MATCHES:
                self._search_truncated = True
                break
            if page_num >= len(self.page_rects):
                continue
            rect_info = self.page_rects[page_num]
            start_y = rect_info["start_y"]
            page = self.doc[page_num]
            try:
                hits = page.search_for(query)
            except Exception as e:
                logger.error(f"Error searching text on page {page_num}: {e}")
                hits = []

            rot_mat = page.rotation_matrix if page.rotation != 0 else None
            for hit_rect in hits:
                if len(self.search_matches) >= MAX_SEARCH_MATCHES:
                    self._search_truncated = True
                    break
                if rot_mat is not None:
                    hit_rect = hit_rect * rot_mat
                sx = hit_rect.x0 * PDF_ZOOM
                sy = start_y + hit_rect.y0 * PDF_ZOOM
                sw = (hit_rect.x1 - hit_rect.x0) * PDF_ZOOM
                sh = (hit_rect.y1 - hit_rect.y0) * PDF_ZOOM

                scene_rect = QRectF(sx - pad_x, sy - pad_y, sw + 2 * pad_x, sh + 2 * pad_y)
                highlight_item = SearchHighlightItem(scene_rect, is_active=False)
                self.scene.addItem(highlight_item)
                self.search_highlight_items.append(highlight_item)
                self.search_matches.append(
                    {"page_num": page_num, "scene_rect": scene_rect, "item": highlight_item}
                )

        # 2. Search in user-added text items (MovableTextItem)
        query_lower = query.lower()
        for item in self.scene.items():
            if len(self.search_matches) >= MAX_SEARCH_MATCHES:
                self._search_truncated = True
                break
            if isinstance(item, MovableTextItem) and item.isVisible():
                item_text = item.toPlainText()
                if query_lower in item_text.lower():
                    item_scene_rect = item.sceneBoundingRect()
                    scene_rect = QRectF(
                        item_scene_rect.x() - pad_x,
                        item_scene_rect.y() - pad_y,
                        item_scene_rect.width() + 2 * pad_x,
                        item_scene_rect.height() + 2 * pad_y,
                    )
                    page_info = self._get_page_for_y_nearest(item_scene_rect.center().y())
                    p_num = page_info["page_num"] if page_info else 0

                    highlight_item = SearchHighlightItem(scene_rect, is_active=False)
                    self.scene.addItem(highlight_item)
                    self.search_highlight_items.append(highlight_item)
                    self.search_matches.append(
                        {"page_num": p_num, "scene_rect": scene_rect, "item": highlight_item}
                    )

        total = len(self.search_matches)
        if total == 0:
            self.lbl_search_count.setText("0 / 0")
            self.lbl_search_count.setStyleSheet(
                "color: #e06c75; font-weight: bold; margin-left: 4px; margin-right: 4px;"
            )
            self.btn_search_prev.setEnabled(False)
            self.btn_search_next.setEnabled(False)
            return

        # Sort matches in natural reading order: page, then top-to-bottom, left-to-right
        self.search_matches.sort(key=lambda m: (m["page_num"], m["scene_rect"].top(), m["scene_rect"].left()))

        # Determine best match near current viewport
        view_top = self.view.mapToScene(0, 0).y()
        best_idx = 0
        for idx, m in enumerate(self.search_matches):
            if m["scene_rect"].bottom() >= view_top:
                best_idx = idx
                break

        self.current_search_index = best_idx
        self.update_search_active_match()

    def update_search_active_match(self):
        total = len(self.search_matches)
        if total == 0 or self.current_search_index < 0:
            self.lbl_search_count.setText("0 / 0")
            self.lbl_search_count.setStyleSheet(
                "color: #888888; font-weight: bold; margin-left: 4px; margin-right: 4px;"
            )
            self.btn_search_prev.setEnabled(False)
            self.btn_search_next.setEnabled(False)
            return

        self.btn_search_prev.setEnabled(True)
        self.btn_search_next.setEnabled(True)
        suffix = "+" if getattr(self, "_search_truncated", False) else ""
        self.lbl_search_count.setText(f"{self.current_search_index + 1} / {total}{suffix}")
        self.lbl_search_count.setStyleSheet(
            "color: #61afef; font-weight: bold; margin-left: 4px; margin-right: 4px;"
        )

        for i, match in enumerate(self.search_matches):
            match["item"].set_active(i == self.current_search_index)

        # Center on active match in the view
        active_match = self.search_matches[self.current_search_index]
        self.view.centerOn(active_match["scene_rect"].center())

    def search_next(self):
        if not self.search_matches:
            return
        self.current_search_index = (self.current_search_index + 1) % len(self.search_matches)
        self.update_search_active_match()

    def search_prev(self):
        if not self.search_matches:
            return
        self.current_search_index = (self.current_search_index - 1) % len(self.search_matches)
        self.update_search_active_match()
