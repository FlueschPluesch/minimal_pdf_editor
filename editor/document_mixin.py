import json
import logging
import os

import pymupdf as fitz
from PyQt6.QtCore import QBuffer, QByteArray, QIODevice, QStandardPaths, Qt
from PyQt6.QtGui import QImage, QPixmap, QTransform
from PyQt6.QtWidgets import QFileDialog, QInputDialog, QLineEdit, QMessageBox

from editor.constants import PAGE_SPACING, PDF_ZOOM
from editor.pdf_fonts import detect_pdf_encryption_method
from editor.pixmap_items import MovablePixmapItem
from editor.redaction_item import RedactionItem
from editor.text_highlight_items import HighlightItem, MovableTextItem
from editor.welcome_widget import record_recent_file
from editor.widgets import SearchHighlightItem

logger = logging.getLogger(__name__)


class DocumentMixin:
    """PDF opening, password unlock, viewport-aware HiDPI page rendering, scrolling, and page management."""

    def _close_doc(self):
        if getattr(self, "doc", None) is not None:
            try:
                self.doc.close()
            except Exception:
                pass
            self.doc = None

    def open_pdf_dialog(self):
        if hasattr(self, "_confirm_discard_unsaved_changes") and not self._confirm_discard_unsaved_changes():
            return
        last_dir = self.settings.value(
            "last_pdf_dir", QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
        )
        file_path, _ = QFileDialog.getOpenFileName(self, "Open PDF", last_dir, "PDF Files (*.pdf)")
        if file_path:
            self.open_pdf_file(file_path)

    def open_recent_pdf(self, file_path: str) -> bool:
        """Open a PDF from the recent files list after confirming unsaved changes."""
        if not file_path:
            return False
        if hasattr(self, "_confirm_discard_unsaved_changes") and not self._confirm_discard_unsaved_changes():
            return False
        ok = self.open_pdf_file(file_path)
        if not ok and hasattr(self, "refresh_recent_files_ui"):
            self.refresh_recent_files_ui()
        return ok

    def new_blank_pdf(self, width: float = 595.0, height: float = 842.0, *, prompt_if_dirty: bool = True) -> bool:
        """Create a new single-page blank PDF (A4 by default) in memory."""
        if prompt_if_dirty and hasattr(self, "_confirm_discard_unsaved_changes"):
            if not self._confirm_discard_unsaved_changes():
                return False
        try:
            with fitz.open() as temp_doc:
                temp_doc.new_page(width=float(width), height=float(height))
                raw_bytes = temp_doc.tobytes(garbage=4, deflate=True)
            new_doc = fitz.open("pdf", raw_bytes)
        except Exception as e:
            logger.error(f"Failed to create blank PDF: {e}", exc_info=True)
            QMessageBox.critical(self, "Error Creating PDF", f"Could not create a new blank PDF:\n\n{e}")
            return False

        self._close_doc()
        self.current_file_path = None
        self.last_saved_path = None
        self.current_pdf_dir = None
        self.original_filename = "Untitled"
        self.original_pdf_bytes = raw_bytes
        self.pdf_password = None
        self.pdf_encryption_method = None
        self.pdf_permissions = None
        self.pdf_auth_level = 0
        self.pdf_owner_only_encrypted = False
        self.pdf_security_modified = False
        self.doc = new_doc
        self.pages_modified = False
        self._reset_history_for_new_document()
        self.load_pdf()
        return True

    def create_pdf_from_images(self, image_paths: list[str], *, prompt_if_dirty: bool = True) -> bool:
        """Create a new multi-page PDF with one page per valid image file."""
        valid_paths = [p for p in image_paths if p and os.path.isfile(p)]
        if not valid_paths:
            return False
        if prompt_if_dirty and hasattr(self, "_confirm_discard_unsaved_changes"):
            if not self._confirm_discard_unsaved_changes():
                return False

        try:
            with fitz.open() as temp_doc:
                added = 0
                for img_path in valid_paths:
                    pm = QPixmap(img_path)
                    if pm.isNull() or pm.width() <= 0 or pm.height() <= 0:
                        continue
                    # Fit image cleanly onto an A4 page preserving orientation and aspect ratio
                    img_w, img_h = float(pm.width()), float(pm.height())
                    page_w, page_h = (842.0, 595.0) if img_w > img_h else (595.0, 842.0)
                    margin = 24.0
                    avail_w = max(1.0, page_w - 2.0 * margin)
                    avail_h = max(1.0, page_h - 2.0 * margin)
                    scale = min(avail_w / img_w, avail_h / img_h)
                    draw_w = img_w * scale
                    draw_h = img_h * scale
                    x0 = (page_w - draw_w) / 2.0
                    y0 = (page_h - draw_h) / 2.0

                    ba = QByteArray()
                    buf = QBuffer(ba)
                    buf.open(QIODevice.OpenModeFlag.WriteOnly)
                    pm.toImage().save(buf, "PNG")
                    page = temp_doc.new_page(width=page_w, height=page_h)
                    page.insert_image(fitz.Rect(x0, y0, x0 + draw_w, y0 + draw_h), stream=bytes(ba.data()))
                    added += 1

                if added == 0:
                    QMessageBox.warning(self, "Invalid Image", "None of the dropped image files could be loaded.")
                    return False
                raw_bytes = temp_doc.tobytes(garbage=4, deflate=True)
            new_doc = fitz.open("pdf", raw_bytes)
        except Exception as e:
            logger.error(f"Failed to create PDF from images: {e}", exc_info=True)
            QMessageBox.critical(self, "Error Creating PDF", f"Could not create PDF from images:\n\n{e}")
            return False

        first_abs = os.path.abspath(valid_paths[0])
        self._close_doc()
        self.current_file_path = None
        self.last_saved_path = None
        self.current_pdf_dir = os.path.dirname(first_abs)
        self.original_filename = os.path.splitext(os.path.basename(first_abs))[0]
        self.original_pdf_bytes = raw_bytes
        self.pdf_password = None
        self.pdf_encryption_method = None
        self.pdf_permissions = None
        self.pdf_auth_level = 0
        self.pdf_owner_only_encrypted = False
        self.pdf_security_modified = False
        self.doc = new_doc
        self.pages_modified = True
        self._reset_history_for_new_document()
        self.load_pdf()
        return True

    def _authenticate_pdf_doc(self, doc, filepath="", preset_password=None, title="Password Protected PDF"):
        """Prompt for password if a PyMuPDF document is encrypted; return True if unlocked."""
        if not getattr(doc, "needs_pass", False):
            return True
        if preset_password is not None:
            try:
                rc = doc.authenticate(preset_password)
                if rc:
                    self._last_auth_password = preset_password
                    self._last_auth_level = int(rc)
                    return True
            except Exception:
                pass
        self._last_auth_password = None
        self._last_auth_level = 0
        label = f"'{os.path.basename(filepath)}'" if filepath else "This PDF"
        prompt = f"{label} is password-protected. Please enter the password:"
        while True:
            pwd, ok = QInputDialog.getText(
                self,
                title,
                prompt,
                QLineEdit.EchoMode.Password,
            )
            if not ok:
                return False
            try:
                rc = doc.authenticate(pwd)
                if rc:
                    self._last_auth_password = pwd
                    self._last_auth_level = int(rc)
                    return True
            except Exception:
                pass
            prompt = "Incorrect password. Please try again:"

    def _temp_doc_tobytes(self, temp_doc) -> bytes:
        """Serialize a mutated working PDF while preserving owner-password-only encryption if active."""
        tobytes_kwargs = {"garbage": 4, "deflate": True}
        if getattr(self, "pdf_owner_only_encrypted", False) and bool(
            (getattr(temp_doc, "metadata", None) or {}).get("encryption")
        ):
            tobytes_kwargs["encryption"] = fitz.PDF_ENCRYPT_KEEP
        return temp_doc.tobytes(**tobytes_kwargs)

    def open_pdf_file(self, file_path):
        if not file_path:
            return False

        if not os.path.isfile(file_path):
            logger.error(f"PDF file not found or not a regular file: {file_path}")
            QMessageBox.critical(self, "Error", f"Could not open PDF file:\n{file_path}\n\nFile does not exist.")
            return False

        temp_doc = None
        new_doc = None
        enc_password = None
        enc_method = None
        enc_perms = None
        enc_auth_level = 0
        owner_only_encrypted = False
        outer_was_encrypted = False
        try:
            with open(file_path, "rb") as f:
                raw_bytes = f.read()

            temp_doc = fitz.open("pdf", raw_bytes)
            if temp_doc.needs_pass:
                if not self._authenticate_pdf_doc(temp_doc, filepath=file_path, title="Unlock PDF"):
                    temp_doc.close()
                    return False
                outer_was_encrypted = True
                enc_password = getattr(self, "_last_auth_password", None)
                enc_auth_level = int(getattr(self, "_last_auth_level", 2) or 2)
                enc_method = detect_pdf_encryption_method(temp_doc)
                enc_perms = getattr(temp_doc, "permissions", None)
                owner_only_encrypted = False
            elif bool((getattr(temp_doc, "metadata", None) or {}).get("encryption")):
                owner_only_encrypted = True
                enc_password = None
                enc_auth_level = 0
                enc_method = detect_pdf_encryption_method(temp_doc)
                enc_perms = getattr(temp_doc, "permissions", None)

            emb_names = temp_doc.embfile_names()
            restored_state_json = None
            if "original_pdf" in emb_names and "editor_state" in emb_names:
                orig_bytes = temp_doc.embfile_get("original_pdf")
                state_json = temp_doc.embfile_get("editor_state").decode("utf-8")
                # Validate embedded JSON before mutating live state
                parsed_state = json.loads(state_json)
                if not isinstance(parsed_state, dict):
                    raise ValueError("Embedded editor_state is not a JSON object.")
                new_doc = fitz.open("pdf", orig_bytes)
                orig_was_encrypted = bool(new_doc.needs_pass)
                if orig_was_encrypted:
                    if not self._authenticate_pdf_doc(
                        new_doc,
                        filepath=file_path,
                        preset_password=enc_password,
                        title="Unlock Embedded PDF",
                    ):
                        new_doc.close()
                        temp_doc.close()
                        return False
                    if enc_password is None:
                        enc_password = getattr(self, "_last_auth_password", None)
                        enc_auth_level = int(getattr(self, "_last_auth_level", 2) or 2)
                        owner_only_encrypted = False
                    if enc_method is None:
                        enc_method = detect_pdf_encryption_method(new_doc)
                    if enc_perms is None:
                        enc_perms = getattr(new_doc, "permissions", None)
                elif (
                    not outer_was_encrypted
                    and not owner_only_encrypted
                    and bool((getattr(new_doc, "metadata", None) or {}).get("encryption"))
                ):
                    owner_only_encrypted = True
                    enc_method = detect_pdf_encryption_method(new_doc)
                    enc_perms = getattr(new_doc, "permissions", None)
                temp_doc.close()
                temp_doc = None
                if orig_was_encrypted:
                    new_original_bytes = new_doc.tobytes()
                    new_doc.close()
                    new_doc = fitz.open("pdf", new_original_bytes)
                else:
                    new_original_bytes = orig_bytes
                restored_state_json = state_json
            else:
                if outer_was_encrypted:
                    new_original_bytes = temp_doc.tobytes()
                    temp_doc.close()
                    temp_doc = None
                    new_doc = fitz.open("pdf", new_original_bytes)
                else:
                    new_doc = temp_doc
                    temp_doc = None
                    new_original_bytes = raw_bytes
        except Exception as e:
            logger.error(f"Failed to open PDF file '{file_path}': {e}", exc_info=True)
            for d in (new_doc, temp_doc):
                if d is not None:
                    try:
                        d.close()
                    except Exception:
                        pass
            QMessageBox.critical(
                self,
                "Error Opening PDF",
                f"Could not open PDF file:\n{file_path}\n\n{e}",
            )
            return False

        # Commit validated document state cleanly (existing document remains untouched on any error above)
        abs_file_path = os.path.abspath(file_path)
        self._close_doc()
        self.settings.setValue("last_pdf_dir", os.path.dirname(abs_file_path))
        self.current_file_path = abs_file_path
        self.last_saved_path = None
        self.current_pdf_dir = os.path.dirname(abs_file_path)
        self.original_filename = os.path.splitext(os.path.basename(abs_file_path))[0]
        self.original_pdf_bytes = new_original_bytes
        self.pdf_password = enc_password
        self.pdf_encryption_method = enc_method
        self.pdf_permissions = enc_perms
        self.pdf_auth_level = enc_auth_level
        self.pdf_owner_only_encrypted = owner_only_encrypted
        self.pdf_security_modified = False
        self.doc = new_doc
        self.pages_modified = False
        self._reset_history_for_new_document()
        record_recent_file(getattr(self, "settings", None), abs_file_path)
        if hasattr(self, "refresh_recent_files_ui"):
            self.refresh_recent_files_ui()

        if restored_state_json is not None:
            self.load_pdf(refresh_search=False)
            if not self.restore_state(restored_state_json):
                QMessageBox.warning(
                    self,
                    "Partial Restore Warning",
                    "The PDF opened, but its embedded editable annotations could not be fully restored.",
                )
        else:
            self.load_pdf()
        return True

    def _get_target_pdf_render_scale(self):
        """Compute native physical pixel scale for crisp PDF rendering at current zoom & display DPI."""
        dpr = float(self.devicePixelRatioF()) if hasattr(self, "devicePixelRatioF") else 1.0
        dpr = max(1.0, dpr)
        page_count = len(self.doc) if self.doc else 1
        max_scale = 2.0 if page_count > 30 else 3.0
        return max(0.35, min(max_scale, float(self.view_zoom) * dpr))

    def _get_visible_page_indices(self, buffer_pages=2):
        if not self.page_rects:
            return []
        vp_rect = self.view.viewport().rect()
        if vp_rect.width() <= 0 or vp_rect.height() <= 0:
            end_idx = min(len(self.page_rects) - 1, buffer_pages)
            return list(range(0, end_idx + 1))
        vis_rect = self.view.mapToScene(vp_rect).boundingRect()
        top_y = vis_rect.top()
        bot_y = vis_rect.bottom()
        first = None
        last = None
        for rect in self.page_rects:
            p_top = rect["start_y"]
            p_bot = p_top + rect["height"]
            if p_bot >= top_y and p_top <= bot_y:
                p_num = rect["page_num"]
                if first is None:
                    first = p_num
                last = p_num
        if first is None:
            cur = self._get_current_page_index()
            first = cur
            last = cur
        lo = max(0, first - buffer_pages)
        hi = min(len(self.page_rects) - 1, last + buffer_pages)
        return list(range(lo, hi + 1))

    def _render_page_pixmap(self, page, render_scale=None, *, ignore_dark_mode: bool = False):
        """Render a PDF page natively at target screen resolution while preserving exact 150-DPI scene bounds."""
        base_irect = (page.rect * fitz.Matrix(PDF_ZOOM, PDF_ZOOM)).irect
        base_w = max(1, base_irect.width)
        base_h = max(1, base_irect.height)

        eff_scale = render_scale if render_scale is not None else self._get_target_pdf_render_scale()
        mat = fitz.Matrix(PDF_ZOOM * eff_scale, PDF_ZOOM * eff_scale)
        pix = page.get_pixmap(matrix=mat, alpha=False)

        img = QImage(pix.samples, pix.width, pix.height, pix.stride, QImage.Format.Format_RGB888).copy()
        if not ignore_dark_mode and getattr(self, "dark_page_mode", False):
            # Display-only eye-friendly inversion (softened charcoal floor; never touches exports or prints)
            img.invertPixels(QImage.InvertMode.InvertRgb)
            from PyQt6.QtGui import QColor, QPainter

            p = QPainter(img)
            p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Lighten)
            p.fillRect(img.rect(), QColor(28, 28, 32))
            p.end()
        pixmap = QPixmap.fromImage(img)
        return pixmap, base_w, base_h, eff_scale

    @staticmethod
    def _apply_page_pixmap_to_item(bg_item, pixmap, base_w, base_h):
        bg_item.setPixmap(pixmap)
        bg_item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
        sx = base_w / max(1, pixmap.width())
        sy = base_h / max(1, pixmap.height())
        bg_item.setTransform(QTransform.fromScale(sx, sy))

    def refresh_pdf_page_pixmaps(self, force_scale=None, invalidate=False):
        """Re-render PDF page backgrounds in-place to match current zoom/DPI without disturbing annotations."""
        if not self.doc or not self.pdf_bg_items:
            return
        if len(self.pdf_bg_items) != len(self.doc):
            return

        target_scale = force_scale if force_scale is not None else self._get_target_pdf_render_scale()

        if force_scale is not None:
            # Explicit full-document scale override (e.g. print_pdf high-res upgrade/restore)
            for page_num in range(len(self.doc)):
                page = self.doc[page_num]
                pixmap, base_w, base_h, _ = self._render_page_pixmap(page, render_scale=target_scale)
                self._apply_page_pixmap_to_item(self.pdf_bg_items[page_num], pixmap, base_w, base_h)
                self._page_rendered_scales[page_num] = target_scale
            self._hires_page_lru.clear()
            self._rendered_pdf_scale = target_scale
            return

        if invalidate:
            self._page_rendered_scales.clear()
            self._hires_page_lru.clear()

        visible_pages = self._get_visible_page_indices(buffer_pages=2)
        visible_set = set(visible_pages)

        if invalidate:
            # Refresh far off-screen pages with lightweight low-res placeholders
            low_s = min(target_scale, self._lowres_placeholder_scale)
            for page_num in range(len(self.doc)):
                if page_num not in visible_set:
                    page = self.doc[page_num]
                    pixmap, base_w, base_h, _ = self._render_page_pixmap(page, render_scale=low_s)
                    self._apply_page_pixmap_to_item(self.pdf_bg_items[page_num], pixmap, base_w, base_h)
                    self._page_rendered_scales[page_num] = low_s

        for page_num in visible_pages:
            cur_scale = self._page_rendered_scales.get(page_num)
            if cur_scale is None or abs(target_scale - cur_scale) / max(cur_scale, 0.01) >= 0.05:
                page = self.doc[page_num]
                pixmap, base_w, base_h, _ = self._render_page_pixmap(page, render_scale=target_scale)
                self._apply_page_pixmap_to_item(self.pdf_bg_items[page_num], pixmap, base_w, base_h)
                self._page_rendered_scales[page_num] = target_scale
            self._hires_page_lru[page_num] = self._page_rendered_scales[page_num]
            self._hires_page_lru.move_to_end(page_num)

        # Evict oldest off-screen high-res pages beyond LRU budget back to low-res placeholders
        max_keep = max(self._max_hires_pages, len(visible_pages))
        low_s = min(target_scale, self._lowres_placeholder_scale)
        while len(self._hires_page_lru) > max_keep:
            evict_page = None
            for p_num in self._hires_page_lru:
                if p_num not in visible_set:
                    evict_page = p_num
                    break
            if evict_page is None:
                break
            self._hires_page_lru.pop(evict_page, None)
            if 0 <= evict_page < len(self.doc) and self._page_rendered_scales.get(evict_page, 0.0) > low_s * 1.05:
                page = self.doc[evict_page]
                pixmap, base_w, base_h, _ = self._render_page_pixmap(page, render_scale=low_s)
                self._apply_page_pixmap_to_item(self.pdf_bg_items[evict_page], pixmap, base_w, base_h)
                self._page_rendered_scales[evict_page] = low_s

        self._rendered_pdf_scale = target_scale

    def load_pdf(self, refresh_search=True):
        if not self.doc:
            return
        self._zoom_rerender_timer.stop()
        self._search_debounce_timer.stop()
        self.cancel_active_tool()
        self.scene.clear()
        self.page_rects = []
        self.pdf_bg_items = []
        self._page_rendered_scales.clear()
        self._hires_page_lru.clear()
        self.search_highlight_items.clear()
        self.search_matches.clear()
        self.current_search_index = -1
        self._search_truncated = False

        current_y = 0
        spacing = PAGE_SPACING
        eff_scale = self._get_target_pdf_render_scale()
        low_s = min(eff_scale, self._lowres_placeholder_scale)
        total_pages = len(self.doc)
        initial_hires_count = total_pages if total_pages <= self._max_hires_pages else min(total_pages, 5)

        for page_num in range(total_pages):
            page = self.doc[page_num]
            page_scale = eff_scale if page_num < initial_hires_count else low_s
            pixmap, base_w, base_h, _ = self._render_page_pixmap(page, render_scale=page_scale)

            bg_item = self.scene.addPixmap(pixmap)
            bg_item.setPos(0, current_y)
            self._apply_page_pixmap_to_item(bg_item, pixmap, base_w, base_h)
            self.pdf_bg_items.append(bg_item)
            self._page_rendered_scales[page_num] = page_scale
            if page_num < initial_hires_count:
                self._hires_page_lru[page_num] = page_scale

            self.page_rects.append({"page_num": page_num, "start_y": current_y, "height": base_h})

            current_y += base_h + spacing

        self._rendered_pdf_scale = eff_scale
        self.scene.setSceneRect(self.scene.itemsBoundingRect())
        if hasattr(self, "_update_welcome_overlay"):
            self._update_welcome_overlay()
        if hasattr(self, "update_window_title"):
            self.update_window_title()
        if hasattr(self, "_refresh_viewer_overlays"):
            self._refresh_viewer_overlays()
        if hasattr(self, "_refresh_form_fields"):
            self._refresh_form_fields()
        if hasattr(self, "pages_sidebar") and self.pages_sidebar is not None and self.pages_sidebar.isVisible():
            self.pages_sidebar.refresh_thumbnails()
        self.on_scroll_changed()

        if refresh_search and hasattr(self, "search_input") and self.search_input.text().strip():
            self.perform_search()
        elif not (hasattr(self, "search_input") and self.search_input.text().strip()):
            if hasattr(self, "lbl_search_count"):
                self.lbl_search_count.setText("0 / 0")
                self.lbl_search_count.setStyleSheet(
                    "color: #888888; font-weight: bold; margin-left: 4px; margin-right: 4px;"
                )
            if hasattr(self, "btn_search_prev"):
                self.btn_search_prev.setEnabled(False)
            if hasattr(self, "btn_search_next"):
                self.btn_search_next.setEnabled(False)
        if hasattr(self, "view") and self.view is not None:
            self.view.setFocus()

    def on_scroll_changed(self):
        self.update_page_info()
        if hasattr(self, "floating_menu"):
            self.show_floating_menu()
        if self.doc and self.pdf_bg_items:
            target_scale = self._get_target_pdf_render_scale()
            visible_pages = self._get_visible_page_indices(buffer_pages=2)
            needs_rerender = len(self.doc) > self._max_hires_pages or any(
                (cur := self._page_rendered_scales.get(p)) is None
                or abs(target_scale - cur) / max(cur, 0.01) >= 0.05
                for p in visible_pages
            )
            if needs_rerender:
                self._zoom_rerender_timer.start(80)

    def _get_page_for_y_nearest(self, y_pos):
        if not self.page_rects:
            return None
        for rect in self.page_rects:
            if rect["start_y"] <= y_pos <= (rect["start_y"] + rect["height"]):
                return rect
        if y_pos < self.page_rects[0]["start_y"]:
            return self.page_rects[0]
        if y_pos > self.page_rects[-1]["start_y"] + self.page_rects[-1]["height"]:
            return self.page_rects[-1]
        best = self.page_rects[0]
        best_dist = float("inf")
        for rect in self.page_rects:
            mid = rect["start_y"] + rect["height"] / 2.0
            dist = abs(y_pos - mid)
            if dist < best_dist:
                best_dist = dist
                best = rect
        return best

    def _get_current_page_index(self):
        if not self.page_rects:
            return 0
        view_center = self.view.viewport().rect().center()
        scene_y = self.view.mapToScene(view_center).y()
        rect = self._get_page_for_y_nearest(scene_y)
        return rect["page_num"] if rect is not None else 0

    def update_page_info(self):
        if not self.doc or not self.page_rects:
            self.lbl_page_info.setText(" Page: - / - ")
            if hasattr(self, "pages_sidebar") and self.pages_sidebar is not None:
                self.pages_sidebar.set_active_page(0)
            return

        current_page = self._get_current_page_index() + 1
        total_pages = len(self.doc)
        self.lbl_page_info.setText(f" Page: {current_page} / {total_pages} ")
        if hasattr(self, "pages_sidebar") and self.pages_sidebar is not None and self.pages_sidebar.isVisible():
            self.pages_sidebar.set_active_page(current_page - 1)

    @staticmethod
    def _page_scene_height(page):
        """Return exact integer 150-DPI scene height matching _render_page_pixmap."""
        return max(1, (page.rect * fitz.Matrix(PDF_ZOOM, PDF_ZOOM)).irect.height)

    def _collect_item_center_ys(self):
        """Collect visual scene center Y for every serialized item in exact get_state() order."""
        centers = []
        for item in self.scene.items():
            if item in self.pdf_bg_items:
                continue
            if item == self.ghost_item:
                continue
            if item == self.highlight_preview_item:
                continue
            if item == getattr(self, "redaction_preview_item", None):
                continue
            if isinstance(item, SearchHighlightItem):
                continue
            if isinstance(item, (HighlightItem, RedactionItem, MovableTextItem, MovablePixmapItem)):
                centers.append(item.sceneBoundingRect().center().y())
        return centers

    def delete_current_page(self):
        if not self.doc or len(self.doc) <= 1:
            QMessageBox.warning(self, "Warning", "Cannot delete the only page in the document.")
            return

        page_to_delete = self._get_current_page_index()

        reply = QMessageBox.question(
            self,
            "Delete Page",
            f"Are you sure you want to delete page {page_to_delete + 1}?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            try:
                with fitz.open("pdf", self.original_pdf_bytes) as temp_doc:
                    temp_doc.delete_page(page_to_delete)
                    new_bytes = self._temp_doc_tobytes(temp_doc)
            except Exception as e:
                logger.error(f"Failed to delete page {page_to_delete + 1}: {e}", exc_info=True)
                QMessageBox.critical(self, "Error Deleting Page", f"Could not delete page {page_to_delete + 1}:\n\n{e}")
                return

            self.save_to_history()
            state_json = self.get_state()
            item_centers = self._collect_item_center_ys()
            state = json.loads(state_json)

            deleted_rect = self.page_rects[page_to_delete]
            height_to_shift = deleted_rect["height"] + PAGE_SPACING

            new_items = []
            items_list = state.get("items", [])
            for idx, item in enumerate(items_list):
                center_y = item_centers[idx] if idx < len(item_centers) else item["y"]
                page_match = self._get_page_for_y_nearest(center_y)
                item_page = page_match["page_num"] if page_match is not None else page_to_delete
                if item_page < page_to_delete:
                    new_items.append(item)
                elif item_page > page_to_delete:
                    item["y"] = item["y"] - height_to_shift
                    new_items.append(item)
                # items belonging to deleted page are dropped

            state["items"] = new_items
            modified_state_json = json.dumps(state)

            self._close_doc()
            self.original_pdf_bytes = new_bytes
            self.doc = fitz.open("pdf", self.original_pdf_bytes)
            self.pages_modified = True

            self.load_pdf(refresh_search=False)
            self.restore_state(modified_state_json)
            self.on_scroll_changed()

    def insert_pdf(self):
        if not self.doc:
            return

        last_dir = self.settings.value(
            "last_pdf_dir", QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
        )
        file_path, _ = QFileDialog.getOpenFileName(self, "Select PDF to Insert", last_dir, "PDF Files (*.pdf)")
        if not file_path:
            return

        total_pages = len(self.doc)
        insert_after, ok = QInputDialog.getInt(
            self, "Insert PDF", "Insert after page number (0 for beginning):", total_pages, 0, total_pages
        )
        if ok:
            self.insert_pdf_files([file_path], insert_after=insert_after)

    def insert_pdf_files(self, file_paths: list[str], insert_after: int | None = None) -> bool:
        """Atomically insert one or more PDF files into the current document after insert_after."""
        if not self.doc or not file_paths:
            return False

        total_pages = len(self.doc)
        insert_idx = total_pages if insert_after is None else max(0, min(total_pages, int(insert_after)))
        cur_insert_idx = insert_idx
        height_to_shift = 0.0
        last_valid_path = None

        try:
            with fitz.open("pdf", self.original_pdf_bytes) as temp_doc:
                for file_path in file_paths:
                    with open(file_path, "rb") as f:
                        insert_bytes = f.read()
                    with fitz.open("pdf", insert_bytes) as insert_doc:
                        if insert_doc.needs_pass and not self._authenticate_pdf_doc(
                            insert_doc, filepath=file_path, title="Unlock Inserted PDF"
                        ):
                            return False
                        num_inserted_pages = len(insert_doc)
                        if num_inserted_pages <= 0:
                            QMessageBox.warning(
                                self,
                                "Warning",
                                f"The selected PDF has no pages to insert:\n{file_path}",
                            )
                            return False
                        height_to_shift += sum(
                            self._page_scene_height(insert_doc[i]) + PAGE_SPACING
                            for i in range(num_inserted_pages)
                        )
                        temp_doc.insert_pdf(insert_doc, start_at=cur_insert_idx)
                        cur_insert_idx += num_inserted_pages
                        last_valid_path = file_path
                new_bytes = self._temp_doc_tobytes(temp_doc)
        except Exception as e:
            logger.error(f"Failed to insert PDF '{file_paths}': {e}", exc_info=True)
            QMessageBox.critical(
                self,
                "Error Inserting PDF",
                f"Could not insert PDF file:\n{file_paths[0]}\n\n{e}",
            )
            return False

        if last_valid_path:
            self.settings.setValue("last_pdf_dir", os.path.dirname(os.path.abspath(last_valid_path)))
        self.save_to_history()

        # Save state and shift items belonging to pages at or after insert_idx
        state_json = self.get_state()
        item_centers = self._collect_item_center_ys()
        state = json.loads(state_json)

        for idx, item in enumerate(state.get("items", [])):
            center_y = item_centers[idx] if idx < len(item_centers) else item["y"]
            page_match = self._get_page_for_y_nearest(center_y)
            if page_match is not None and page_match["page_num"] >= insert_idx:
                item["y"] += height_to_shift

        modified_state_json = json.dumps(state)

        self._close_doc()
        self.original_pdf_bytes = new_bytes
        self.doc = fitz.open("pdf", self.original_pdf_bytes)
        self.pages_modified = True

        self.load_pdf(refresh_search=False)
        self.restore_state(modified_state_json)
        self.on_scroll_changed()
        return True

    def add_dropped_image(self, file_path: str, scene_pos=None) -> bool:
        """Place a dropped image directly onto the current PDF canvas."""
        if not self.doc or not file_path:
            return False
        pixmap = QPixmap(file_path)
        if pixmap.isNull() or pixmap.width() <= 0 or pixmap.height() <= 0:
            QMessageBox.warning(self, "Error", f"Failed to load image file:\n{file_path}")
            return False

        self.save_to_history()
        if pixmap.width() > 300:
            pixmap = pixmap.scaledToWidth(300, Qt.TransformationMode.SmoothTransformation)
        item = MovablePixmapItem(pixmap, img_path=file_path, item_type="image")
        scale = self.last_scales.get("image", 1.0)
        item.setScale(scale)
        rect = item.boundingRect()
        if scene_pos is None:
            scene_pos = self.view.mapToScene(self.view.viewport().rect().center())
        item.setPos(scene_pos.x() - (rect.width() * scale) / 2.0, scene_pos.y() - (rect.height() * scale) / 2.0)
        self.scene.addItem(item)
        self.scene.clearSelection()
        item.setSelected(True)
        self.bring_to_front(item)
        return True

    def add_blank_page(self):
        if not self.doc:
            self.new_blank_pdf(prompt_if_dirty=False)
            return

        total_pages = len(self.doc)
        current_page = self._get_current_page_index()

        insert_after, ok = QInputDialog.getInt(
            self, "Add Blank Page", "Insert after page number (0 for beginning):", current_page + 1, 0, total_pages
        )

        if ok:
            insert_idx = insert_after
            try:
                with fitz.open("pdf", self.original_pdf_bytes) as temp_doc:
                    # determine width and height from the previous page, or first page
                    ref_page_idx = insert_idx - 1 if insert_idx > 0 else 0
                    if ref_page_idx < len(temp_doc):
                        w, h = temp_doc[ref_page_idx].rect.width, temp_doc[ref_page_idx].rect.height
                    else:
                        w, h = 595.0, 842.0  # A4

                    new_page = temp_doc.new_page(pno=insert_idx, width=w, height=h)
                    height_to_shift = self._page_scene_height(new_page) + PAGE_SPACING
                    new_bytes = self._temp_doc_tobytes(temp_doc)
            except Exception as e:
                logger.error(f"Failed to add blank page at {insert_idx}: {e}", exc_info=True)
                QMessageBox.critical(self, "Error Adding Page", f"Could not add blank page:\n\n{e}")
                return

            self.save_to_history()

            # Save state
            state_json = self.get_state()
            item_centers = self._collect_item_center_ys()
            state = json.loads(state_json)

            for idx, item in enumerate(state.get("items", [])):
                center_y = item_centers[idx] if idx < len(item_centers) else item["y"]
                page_match = self._get_page_for_y_nearest(center_y)
                if page_match is not None and page_match["page_num"] >= insert_idx:
                    item["y"] += height_to_shift

            modified_state_json = json.dumps(state)

            self._close_doc()
            self.original_pdf_bytes = new_bytes
            self.doc = fitz.open("pdf", self.original_pdf_bytes)
            self.pages_modified = True

            self.load_pdf(refresh_search=False)
            self.restore_state(modified_state_json)
            self.on_scroll_changed()

    def get_page_for_y(self, y_pos):
        for rect in self.page_rects:
            if rect["start_y"] <= y_pos <= (rect["start_y"] + rect["height"]):
                return rect
        return None

    def _get_page_for_item(self, item):
        """Assign an item to the PDF page with maximum vertical visual overlap (falls back to None if off all pages)."""
        if not self.page_rects:
            return None
        bounds = item.sceneBoundingRect()
        top_y = bounds.top()
        bot_y = bounds.bottom()
        best_rect = None
        best_overlap = 0.0
        for rect in self.page_rects:
            p_top = rect["start_y"]
            p_bot = p_top + rect["height"]
            overlap = min(bot_y, p_bot) - max(top_y, p_top)
            if overlap > best_overlap:
                best_overlap = overlap
                best_rect = rect
        if best_rect is not None:
            return best_rect
        # Fallback for zero-height horizontal lines touching a page boundary
        if top_y == bot_y:
            return self.get_page_for_y(top_y)
        return None
