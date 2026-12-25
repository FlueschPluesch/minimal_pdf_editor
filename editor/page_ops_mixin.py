"""Page management operations: rotate, reorder, duplicate, extract/split, and jump-to-page."""

import copy
import json
import logging
import os

import pymupdf as fitz
from PyQt6.QtCore import QPointF, Qt
from PyQt6.QtWidgets import QFileDialog, QInputDialog, QMessageBox

from editor.attachments_dialog import INTERNAL_EMBFILE_NAMES, AttachmentsDialog
from editor.constants import PAGE_SPACING, PDF_ZOOM, parse_page_range
from editor.crop_dialog import (
    CropAndNormalizeDialog,
    apply_crop_margins_to_doc,
    build_a4_normalized_pdf_bytes,
    reset_crop_to_mediabox,
)
from editor.export_dialog import format_file_size
from editor.metadata_dialog import DocumentMetadataDialog
from editor.pixmap_items import MovablePixmapItem
from editor.redaction_item import RedactionItem
from editor.text_highlight_items import HighlightItem, MovableTextItem
from editor.watermark_dialog import (
    WatermarkAndPageNumbersDialog,
    apply_page_numbers_to_doc,
    apply_watermark_to_doc,
)
from editor.widgets import SearchHighlightItem

logger = logging.getLogger(__name__)


class PageOpsMixin:
    """Lossless page rotation, reordering, duplication, extraction, and direct page navigation."""

    def _iter_serialized_scene_items(self):
        """Yield live user annotation items in exact get_state() iteration order."""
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
                yield item

    def _compute_page_layout_metrics(self, pdf_doc) -> list[dict]:
        """Compute exact scene start_y, width, height per page for a PyMuPDF document."""
        metrics = []
        cur_y = 0.0
        for p_idx in range(len(pdf_doc)):
            irect = (pdf_doc[p_idx].rect * fitz.Matrix(PDF_ZOOM, PDF_ZOOM)).irect
            w = float(max(1, irect.width))
            h = float(max(1, irect.height))
            metrics.append({"page_num": p_idx, "start_y": cur_y, "width": w, "height": h})
            cur_y += h + PAGE_SPACING
        return metrics

    def _resolve_page_index(self, page_idx: int | None) -> int:
        if page_idx is None:
            return self._get_current_page_index()
        return max(0, min(len(self.doc) - 1, int(page_idx)))

    @staticmethod
    def _rotate_point_cw(px: float, py: float, old_w: float, old_h: float, delta_cw: int) -> tuple[float, float]:
        d = delta_cw % 360
        if d == 90:
            return (old_h - py, px)
        if d == 180:
            return (old_w - px, old_h - py)
        if d == 270:
            return (py, old_w - px)
        return (px, py)

    @staticmethod
    def _rotate_rect_cw(
        rx: float, ry: float, rw: float, rh: float, old_w: float, old_h: float, delta_cw: int
    ) -> tuple[float, float, float, float]:
        d = delta_cw % 360
        if d == 90:
            return (old_h - (ry + rh), rx, rh, rw)
        if d == 180:
            return (old_w - (rx + rw), old_h - (ry + rh), rw, rh)
        if d == 270:
            return (ry, old_w - (rx + rw), rh, rw)
        return (rx, ry, rw, rh)

    def rotate_page(self, delta_deg: int = 90, page_idx: int | None = None) -> bool:
        """Rotate a PDF page by delta_deg (multiple of 90) and transform its annotations accurately."""
        if not self.doc or len(self.doc) == 0:
            return False
        delta_cw = int(delta_deg) % 360
        if delta_cw not in (90, 180, 270):
            return False

        target_idx = self._resolve_page_index(page_idx)
        old_metrics = self._compute_page_layout_metrics(self.doc)

        try:
            with fitz.open("pdf", self.original_pdf_bytes) as temp_doc:
                pg = temp_doc[target_idx]
                pg.set_rotation((pg.rotation + delta_cw) % 360)
                new_metrics = self._compute_page_layout_metrics(temp_doc)
                new_bytes = self._temp_doc_tobytes(temp_doc)
        except Exception as e:
            logger.error(f"Failed to rotate page {target_idx}: {e}", exc_info=True)
            QMessageBox.critical(self, "Error Rotating Page", f"Could not rotate page:\n\n{e}")
            return False

        self.save_to_history()

        live_items = list(self._iter_serialized_scene_items())
        state = json.loads(self.get_state())
        items_data = state.get("items", [])

        old_target = old_metrics[target_idx]
        new_target = new_metrics[target_idx]
        delta_h = new_target["height"] - old_target["height"]

        # Track exact post-restore target centers for rotated MovableTextItem / MovablePixmapItem
        recenter_targets: dict[int, tuple[float, float]] = {}

        for idx, item_data in enumerate(items_data):
            live_item = live_items[idx] if idx < len(live_items) else None
            center = live_item.sceneBoundingRect().center() if live_item is not None else QPointF(item_data["x"], item_data["y"])
            page_match = self._get_page_for_y_nearest(center.y())
            if page_match is None:
                continue
            pnum = page_match["page_num"]

            if pnum > target_idx:
                item_data["y"] += delta_h
            elif pnum == target_idx:
                t = item_data.get("type")
                if t in ("highlight", "redaction"):
                    rel_x = float(item_data["x"])
                    rel_y = float(item_data["y"]) - old_target["start_y"]
                    nx, ny, nw, nh = self._rotate_rect_cw(
                        rel_x,
                        rel_y,
                        float(item_data["w"]),
                        float(item_data["h"]),
                        old_target["width"],
                        old_target["height"],
                        delta_cw,
                    )
                    item_data["x"] = nx
                    item_data["y"] = new_target["start_y"] + ny
                    item_data["w"] = nw
                    item_data["h"] = nh
                else:
                    local_cx = float(center.x())
                    local_cy = float(center.y()) - old_target["start_y"]
                    ncx, ncy = self._rotate_point_cw(
                        local_cx, local_cy, old_target["width"], old_target["height"], delta_cw
                    )
                    old_rot = float(item_data.get("rotation", 0.0))
                    new_rot = (old_rot + delta_cw) % 360.0
                    if new_rot > 180.0:
                        new_rot -= 360.0
                    item_data["rotation"] = new_rot
                    recenter_targets[idx] = (ncx, new_target["start_y"] + ncy)

        self._close_doc()
        self.original_pdf_bytes = new_bytes
        self.doc = fitz.open("pdf", self.original_pdf_bytes)
        self.pages_modified = True

        self.load_pdf(refresh_search=False)
        self.restore_state(json.dumps(state))

        # Align rotated text/pixmap items precisely to their computed scene centers (zero drift!)
        if recenter_targets:
            # restore_state adds items in items_data order; scene.items() returns newest first
            restored_live = list(reversed(list(self._iter_serialized_scene_items())))
            if len(restored_live) == len(items_data):
                for idx, (tcx, tcy) in recenter_targets.items():
                    it = restored_live[idx]
                    cur_c = it.sceneBoundingRect().center()
                    it.setPos(it.pos() + QPointF(tcx - cur_c.x(), tcy - cur_c.y()))
            self.refresh_search_if_active()

        self.jump_to_page(target_idx)
        return True

    def reorder_pages(self, new_order: list[int]) -> bool:
        """Reorder all pages according to permutation new_order (0-based old page indices)."""
        if not self.doc or len(self.doc) <= 1:
            return False
        total = len(self.doc)
        if len(new_order) != total or sorted(new_order) != list(range(total)):
            return False
        if new_order == list(range(total)):
            return False

        old_metrics = self._compute_page_layout_metrics(self.doc)
        old_to_new = {old_idx: new_idx for new_idx, old_idx in enumerate(new_order)}

        try:
            with fitz.open("pdf", self.original_pdf_bytes) as temp_doc:
                temp_doc.select(new_order)
                new_metrics = self._compute_page_layout_metrics(temp_doc)
                new_bytes = self._temp_doc_tobytes(temp_doc)
        except Exception as e:
            logger.error(f"Failed to reorder pages {new_order}: {e}", exc_info=True)
            QMessageBox.critical(self, "Error Reordering Pages", f"Could not reorder pages:\n\n{e}")
            return False

        self.save_to_history()

        live_items = list(self._iter_serialized_scene_items())
        state = json.loads(self.get_state())
        for idx, item_data in enumerate(state.get("items", [])):
            live_item = live_items[idx] if idx < len(live_items) else None
            cy = live_item.sceneBoundingRect().center().y() if live_item is not None else item_data["y"]
            page_match = self._get_page_for_y_nearest(cy)
            if page_match is None:
                continue
            old_p = page_match["page_num"]
            new_p = old_to_new.get(old_p, old_p)
            rel_y = float(item_data["y"]) - old_metrics[old_p]["start_y"]
            item_data["y"] = new_metrics[new_p]["start_y"] + rel_y

        self._close_doc()
        self.original_pdf_bytes = new_bytes
        self.doc = fitz.open("pdf", self.original_pdf_bytes)
        self.pages_modified = True

        self.load_pdf(refresh_search=False)
        self.restore_state(json.dumps(state))
        self.on_scroll_changed()
        return True

    def move_page(self, old_idx: int, new_idx: int) -> bool:
        """Move a single page from old_idx to new_idx (both 0-based)."""
        if not self.doc or len(self.doc) <= 1:
            return False
        total = len(self.doc)
        if not (0 <= old_idx < total and 0 <= new_idx < total) or old_idx == new_idx:
            return False
        order = list(range(total))
        moved = order.pop(old_idx)
        order.insert(new_idx, moved)
        if self.reorder_pages(order):
            self.jump_to_page(new_idx)
            return True
        return False

    def duplicate_page(self, page_idx: int | None = None) -> bool:
        """Duplicate the specified (or current) page and its annotations right after it."""
        if not self.doc or len(self.doc) == 0:
            return False
        target_idx = self._resolve_page_index(page_idx)
        old_metrics = self._compute_page_layout_metrics(self.doc)

        try:
            with fitz.open("pdf", self.original_pdf_bytes) as temp_doc:
                insert_to = target_idx + 1 if target_idx + 1 < len(temp_doc) else -1
                temp_doc.fullcopy_page(target_idx, insert_to)
                new_metrics = self._compute_page_layout_metrics(temp_doc)
                new_bytes = self._temp_doc_tobytes(temp_doc)
        except Exception as e:
            logger.error(f"Failed to duplicate page {target_idx}: {e}", exc_info=True)
            QMessageBox.critical(self, "Error Duplicating Page", f"Could not duplicate page:\n\n{e}")
            return False

        self.save_to_history()

        live_items = list(self._iter_serialized_scene_items())
        state = json.loads(self.get_state())
        orig_items = state.get("items", [])
        dup_height_shift = new_metrics[target_idx + 1]["height"] + PAGE_SPACING
        duplicated_items = []

        for idx, item_data in enumerate(orig_items):
            live_item = live_items[idx] if idx < len(live_items) else None
            cy = live_item.sceneBoundingRect().center().y() if live_item is not None else item_data["y"]
            page_match = self._get_page_for_y_nearest(cy)
            if page_match is None:
                continue
            pnum = page_match["page_num"]
            if pnum > target_idx:
                item_data["y"] += dup_height_shift
            elif pnum == target_idx:
                rel_y = float(item_data["y"]) - old_metrics[target_idx]["start_y"]
                cloned = copy.deepcopy(item_data)
                cloned["y"] = new_metrics[target_idx + 1]["start_y"] + rel_y
                duplicated_items.append(cloned)

        orig_items.extend(duplicated_items)

        self._close_doc()
        self.original_pdf_bytes = new_bytes
        self.doc = fitz.open("pdf", self.original_pdf_bytes)
        self.pages_modified = True

        self.load_pdf(refresh_search=False)
        self.restore_state(json.dumps(state))
        self.jump_to_page(target_idx + 1)
        return True

    def extract_pages(self, default_range: str | None = None) -> bool:
        """Extract a user-specified subset of pages (e.g. '1-3, 5') into a new clean PDF."""
        if not self.doc or len(self.doc) == 0:
            return False

        total = len(self.doc)
        cur_p = self._get_current_page_index() + 1
        preset = default_range if default_range is not None else str(cur_p)

        spec, ok = QInputDialog.getText(
            self,
            "Extract Pages",
            f"Enter pages or ranges to extract (1–{total}, e.g. '1-3, 5'):",
            text=preset,
        )
        if not ok or not spec.strip():
            return False

        try:
            indices = parse_page_range(spec, total)
        except ValueError as e:
            QMessageBox.warning(self, "Invalid Page Range", str(e))
            return False

        base_name = self.original_filename or "Document"
        suggested = f"{base_name}_pages.pdf"
        out_dir = self.session_save_dir or self.current_pdf_dir or ""
        initial_path = os.path.join(out_dir, suggested) if out_dir else suggested

        file_path, _ = QFileDialog.getSaveFileName(self, "Save Extracted Pages", initial_path, "PDF Files (*.pdf)")
        if not file_path:
            return False
        if not file_path.lower().endswith(".pdf"):
            file_path += ".pdf"

        if self.save_pdf_to_path(file_path, flatten=True, subset_fonts=True, page_indices=indices):
            abs_path = os.path.abspath(file_path)
            self.session_save_dir = os.path.dirname(abs_path)
            size_txt = ""
            try:
                size_txt = f"\nFile size: {format_file_size(os.path.getsize(abs_path))}"
            except OSError:
                pass
            QMessageBox.information(
                self,
                "Pages Extracted",
                f"Extracted {len(indices)} page(s) to:\n{abs_path}{size_txt}",
            )
            return True
        return False

    def jump_to_page(self, page_idx: int) -> None:
        """Scroll the viewport cleanly to the top of page_idx (0-based)."""
        if not self.doc or not self.page_rects:
            return
        idx = max(0, min(len(self.page_rects) - 1, int(page_idx)))
        target_y = self.page_rects[idx]["start_y"]
        view_h = self.view.viewport().height() / max(self.view_zoom, 0.01)
        self.view.centerOn(self.view.sceneRect().center().x(), target_y + view_h * 0.45)
        self.on_scroll_changed()

    def prompt_go_to_page(self) -> None:
        """Prompt for a 1-based page number and jump straight to it."""
        if not self.doc or not self.page_rects:
            return
        total = len(self.doc)
        cur = self._get_current_page_index() + 1
        target, ok = QInputDialog.getInt(self, "Go to Page", f"Page number (1–{total}):", cur, 1, total)
        if ok:
            self.jump_to_page(target - 1)

    def add_bookmark_dialog(self, title: str | None = None, page_idx: int | None = None) -> bool:
        """Add a top-level TOC bookmark pointing to page_idx (or current page) with Undo support."""
        if not self.doc or not self.original_pdf_bytes:
            return False
        target_p = self._resolve_page_index(page_idx)
        if title is None:
            text, ok = QInputDialog.getText(
                self, "Add Bookmark", f"Bookmark title for Page {target_p + 1}:", text=f"Page {target_p + 1}"
            )
            if not ok or not text.strip():
                return False
            title = text.strip()
        try:
            with fitz.open("pdf", self.original_pdf_bytes) as temp_doc:
                toc = list(temp_doc.get_toc(simple=True) or [])
                toc.append([1, title, target_p + 1])
                temp_doc.set_toc(toc)
                new_bytes = self._temp_doc_tobytes(temp_doc)
        except Exception as e:
            logger.error(f"Failed adding bookmark: {e}", exc_info=True)
            QMessageBox.critical(self, "Bookmark Error", f"Could not add bookmark:\n\n{e}")
            return False

        self.save_to_history()
        self._close_doc()
        self.original_pdf_bytes = new_bytes
        self.doc = fitz.open("pdf", self.original_pdf_bytes)
        self.pages_modified = True
        if hasattr(self, "pages_sidebar") and self.pages_sidebar is not None:
            self.pages_sidebar.refresh_toc()
            self.pages_sidebar._update_buttons_enabled()
        return True

    def delete_bookmark(self, toc_index: int) -> bool:
        """Remove a bookmark entry by index from the PDF TOC with Undo support."""
        if not self.doc or not self.original_pdf_bytes:
            return False
        try:
            with fitz.open("pdf", self.original_pdf_bytes) as temp_doc:
                toc = list(temp_doc.get_toc(simple=True) or [])
                if toc_index < 0 or toc_index >= len(toc):
                    return False
                toc.pop(toc_index)
                temp_doc.set_toc(toc)
                new_bytes = self._temp_doc_tobytes(temp_doc)
        except Exception as e:
            logger.error(f"Failed deleting bookmark: {e}", exc_info=True)
            QMessageBox.critical(self, "Bookmark Error", f"Could not delete bookmark:\n\n{e}")
            return False

        self.save_to_history()
        self._close_doc()
        self.original_pdf_bytes = new_bytes
        self.doc = fitz.open("pdf", self.original_pdf_bytes)
        self.pages_modified = True
        if hasattr(self, "pages_sidebar") and self.pages_sidebar is not None:
            self.pages_sidebar.refresh_toc()
            self.pages_sidebar._update_buttons_enabled()
        return True

    def open_watermark_dialog(self) -> bool:
        """Apply a batch Watermark or Page Numbers / Header-Footer onto the active PDF (Undoable)."""
        if not self.doc or not self.original_pdf_bytes:
            return False
        from PyQt6.QtWidgets import QDialog

        dlg = WatermarkAndPageNumbersDialog(self, total_pages=len(self.doc))
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return False
        cfg = dlg.get_result()
        if not isinstance(cfg, dict):
            return False

        try:
            with fitz.open("pdf", self.original_pdf_bytes) as temp_doc:
                if cfg["mode"] == "watermark":
                    modified = apply_watermark_to_doc(
                        temp_doc,
                        text=cfg["text"],
                        page_indices=cfg["page_indices"],
                        font_size=cfg["font_size"],
                        color=cfg["color"],
                        opacity=cfg["opacity"],
                        angle=cfg["angle"],
                    )
                else:
                    modified = apply_page_numbers_to_doc(
                        temp_doc,
                        template=cfg["template"],
                        page_indices=cfg["page_indices"],
                        position=cfg["position"],
                        start_number=cfg["start_number"],
                        font_size=cfg["font_size"],
                        margin=cfg["margin"],
                    )
                if modified <= 0:
                    return False
                new_bytes = self._temp_doc_tobytes(temp_doc)
        except Exception as e:
            logger.error(f"Failed applying watermark/page numbers: {e}", exc_info=True)
            QMessageBox.critical(self, "Error", f"Could not apply changes:\n\n{e}")
            return False

        self.save_to_history()
        self._close_doc()
        self.original_pdf_bytes = new_bytes
        self.doc = fitz.open("pdf", self.original_pdf_bytes)
        self.pages_modified = True
        self.refresh_pdf_page_pixmaps(invalidate=True)
        self.refresh_search_if_active()
        if hasattr(self, "pages_sidebar") and self.pages_sidebar is not None and self.pages_sidebar.isVisible():
            self.pages_sidebar.refresh_thumbnails()
        return True

    def open_metadata_dialog(self) -> bool:
        """View and edit or clear PDF document metadata properties (Undoable)."""
        if not self.doc or not self.original_pdf_bytes:
            return False
        from PyQt6.QtWidgets import QDialog

        if getattr(self, "pdf_password", None):
            enc_lbl = "Password-protected"
        elif getattr(self, "pdf_owner_only_encrypted", False):
            enc_lbl = "Permission-locked"
        else:
            enc_lbl = "None"

        dlg = DocumentMetadataDialog(
            self,
            metadata=getattr(self.doc, "metadata", None) or {},
            page_count=len(self.doc),
            byte_size=len(self.original_pdf_bytes),
            encryption_label=enc_lbl,
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return False
        new_meta = dlg.get_metadata()

        try:
            with fitz.open("pdf", self.original_pdf_bytes) as temp_doc:
                merged = dict(temp_doc.metadata or {})
                merged.update(new_meta)
                temp_doc.set_metadata(merged)
                new_bytes = self._temp_doc_tobytes(temp_doc)
        except Exception as e:
            logger.error(f"Failed updating PDF metadata: {e}", exc_info=True)
            QMessageBox.critical(self, "Metadata Error", f"Could not update PDF metadata:\n\n{e}")
            return False

        self.save_to_history()
        self._close_doc()
        self.original_pdf_bytes = new_bytes
        self.doc = fitz.open("pdf", self.original_pdf_bytes)
        self.pages_modified = True
        return True

    def open_attachments_dialog(self):
        """Open the Embedded PDF Attachments Manager (ZUGFeRD/Factur-X XML, arbitrary files)."""
        if not self.doc or not self.original_pdf_bytes:
            return
        dlg = AttachmentsDialog(self)
        dlg.exec()

    def add_pdf_attachment(self, file_path: str) -> bool:
        """Embed a local file into the active PDF document (Undoable)."""
        if not self.doc or not self.original_pdf_bytes or not file_path or not os.path.isfile(file_path):
            return False
        basename = os.path.basename(file_path)
        try:
            with open(file_path, "rb") as f:
                raw = f.read()
            with fitz.open("pdf", self.original_pdf_bytes) as temp_doc:
                existing = set(temp_doc.embfile_names() or [])
                key = basename
                if key in INTERNAL_EMBFILE_NAMES or key in existing:
                    stem, ext = os.path.splitext(basename)
                    idx = 1
                    while f"{stem}_{idx}{ext}" in existing or f"{stem}_{idx}{ext}" in INTERNAL_EMBFILE_NAMES:
                        idx += 1
                    key = f"{stem}_{idx}{ext}"
                temp_doc.embfile_add(key, raw, filename=basename)
                new_bytes = self._temp_doc_tobytes(temp_doc)
        except Exception as e:
            logger.error(f"Failed adding PDF attachment '{file_path}': {e}", exc_info=True)
            QMessageBox.critical(self, "Attachment Error", f"Could not attach file:\n\n{e}")
            return False

        self.save_to_history()
        self._close_doc()
        self.original_pdf_bytes = new_bytes
        self.doc = fitz.open("pdf", self.original_pdf_bytes)
        self.pages_modified = True
        return True

    def remove_pdf_attachment(self, name: str) -> bool:
        """Delete a foreign embedded attachment from the active PDF document (Undoable)."""
        if not self.doc or not self.original_pdf_bytes or not name or name in INTERNAL_EMBFILE_NAMES:
            return False
        try:
            with fitz.open("pdf", self.original_pdf_bytes) as temp_doc:
                if name not in (temp_doc.embfile_names() or []):
                    return False
                temp_doc.embfile_del(name)
                new_bytes = self._temp_doc_tobytes(temp_doc)
        except Exception as e:
            logger.error(f"Failed removing PDF attachment '{name}': {e}", exc_info=True)
            QMessageBox.critical(self, "Attachment Error", f"Could not remove attachment:\n\n{e}")
            return False

        self.save_to_history()
        self._close_doc()
        self.original_pdf_bytes = new_bytes
        self.doc = fitz.open("pdf", self.original_pdf_bytes)
        self.pages_modified = True
        return True

    def open_crop_dialog(self) -> bool:
        """Open the Crop Page Margins / Normalize to A4 dialog."""
        if not self.doc or not self.original_pdf_bytes:
            return False
        from PyQt6.QtWidgets import QDialog

        dlg = CropAndNormalizeDialog(
            self,
            total_pages=len(self.doc),
            current_page_1based=self._get_current_page_index() + 1,
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return False
        cfg = dlg.get_result()
        if not isinstance(cfg, dict):
            return False
        return self.apply_crop_or_normalize(cfg)

    def apply_crop_or_normalize(self, cfg: dict) -> bool:
        """Apply crop margins, reset crop to MediaBox, or normalize pages to A4 (Undoable)."""
        if not self.doc or not self.original_pdf_bytes or not isinstance(cfg, dict):
            return False

        mode = cfg.get("mode")
        page_indices = list(cfg.get("page_indices") or [])
        if not page_indices or mode not in ("crop", "reset_crop", "normalize_a4"):
            return False

        old_metrics = self._compute_page_layout_metrics(self.doc)
        old_crop_origins = [
            (float(self.doc[i].cropbox.x0), float(self.doc[i].cropbox.y0)) for i in range(len(self.doc))
        ]
        target_set = set(page_indices)

        try:
            with fitz.open("pdf", self.original_pdf_bytes) as temp_doc:
                if mode == "crop":
                    changed = apply_crop_margins_to_doc(
                        temp_doc,
                        page_indices=page_indices,
                        top_mm=float(cfg.get("top_mm", 0.0)),
                        bottom_mm=float(cfg.get("bottom_mm", 0.0)),
                        left_mm=float(cfg.get("left_mm", 0.0)),
                        right_mm=float(cfg.get("right_mm", 0.0)),
                    )
                    if changed <= 0:
                        return False
                    new_crop_origins = [
                        (float(temp_doc[i].cropbox.x0), float(temp_doc[i].cropbox.y0))
                        for i in range(len(temp_doc))
                    ]
                    new_metrics = self._compute_page_layout_metrics(temp_doc)
                    new_bytes = self._temp_doc_tobytes(temp_doc)
                elif mode == "reset_crop":
                    changed = reset_crop_to_mediabox(temp_doc, page_indices=page_indices)
                    if changed <= 0:
                        return False
                    new_crop_origins = [
                        (float(temp_doc[i].cropbox.x0), float(temp_doc[i].cropbox.y0))
                        for i in range(len(temp_doc))
                    ]
                    new_metrics = self._compute_page_layout_metrics(temp_doc)
                    new_bytes = self._temp_doc_tobytes(temp_doc)
                else:
                    new_bytes = build_a4_normalized_pdf_bytes(temp_doc, page_indices=page_indices)
                    with fitz.open("pdf", new_bytes) as norm_doc:
                        new_metrics = self._compute_page_layout_metrics(norm_doc)
                        new_crop_origins = [
                            (float(norm_doc[i].cropbox.x0), float(norm_doc[i].cropbox.y0))
                            for i in range(len(norm_doc))
                        ]
        except ValueError as e:
            QMessageBox.warning(self, "Invalid Crop Margins", str(e))
            return False
        except Exception as e:
            logger.error(f"Failed crop/normalize ({mode}): {e}", exc_info=True)
            QMessageBox.critical(self, "Page Size Error", f"Could not update page dimensions:\n\n{e}")
            return False

        self.save_to_history()

        live_items = list(self._iter_serialized_scene_items())
        state = json.loads(self.get_state())
        for idx, item_data in enumerate(state.get("items", [])):
            live_item = live_items[idx] if idx < len(live_items) else None
            cy = live_item.sceneBoundingRect().center().y() if live_item is not None else float(item_data["y"])
            page_match = self._get_page_for_y_nearest(cy)
            if page_match is None:
                continue
            pnum = page_match["page_num"]
            old_m = old_metrics[pnum]
            new_m = new_metrics[pnum]
            rel_x = float(item_data["x"])
            rel_y = float(item_data["y"]) - old_m["start_y"]

            if mode in ("crop", "reset_crop"):
                if pnum in target_set:
                    dx_pt = old_crop_origins[pnum][0] - new_crop_origins[pnum][0]
                    dy_pt = old_crop_origins[pnum][1] - new_crop_origins[pnum][1]
                    item_data["x"] = rel_x + dx_pt * PDF_ZOOM
                    item_data["y"] = new_m["start_y"] + rel_y + dy_pt * PDF_ZOOM
                else:
                    item_data["y"] = new_m["start_y"] + rel_y
            else:
                if pnum in target_set and old_m["width"] > 0 and old_m["height"] > 0:
                    scale = min(new_m["width"] / old_m["width"], new_m["height"] / old_m["height"])
                    pad_x = (new_m["width"] - old_m["width"] * scale) / 2.0
                    pad_y = (new_m["height"] - old_m["height"] * scale) / 2.0
                    item_data["x"] = pad_x + rel_x * scale
                    item_data["y"] = new_m["start_y"] + pad_y + rel_y * scale
                    t = item_data.get("type")
                    if t in ("highlight", "redaction"):
                        item_data["w"] = float(item_data["w"]) * scale
                        item_data["h"] = float(item_data["h"]) * scale
                    elif t == "text":
                        item_data["scale"] = float(item_data.get("scale", 1.0)) * scale
                    else:
                        item_data["scale_x"] = float(item_data.get("scale_x", 1.0)) * scale
                        item_data["scale_y"] = float(item_data.get("scale_y", 1.0)) * scale
                else:
                    item_data["y"] = new_m["start_y"] + rel_y

        cur_page = self._get_current_page_index()
        self._close_doc()
        self.original_pdf_bytes = new_bytes
        self.doc = fitz.open("pdf", self.original_pdf_bytes)
        self.pages_modified = True
        self.load_pdf(refresh_search=False)
        self.restore_state(json.dumps(state))
        self.refresh_search_if_active()
        self.jump_to_page(cur_page)
        return True
