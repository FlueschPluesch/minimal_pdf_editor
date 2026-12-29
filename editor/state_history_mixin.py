import base64
import json
import logging
import math

import pymupdf as fitz
from PyQt6.QtCore import QBuffer, QByteArray, QIODevice, QPointF, QRect, QRectF, Qt
from PyQt6.QtGui import QColor, QImage, QPainter, QPixmap, QTransform
from PyQt6.QtWidgets import QMessageBox

from editor.autosave import clear_autosave_snapshot
from editor.constants import PDF_ZOOM
from editor.forms_mixin import FormFieldHighlightItem
from editor.pixmap_items import MovablePixmapItem
from editor.redaction_item import RedactionItem
from editor.text_highlight_items import HighlightItem, MovableTextItem
from editor.viewer_mixin import TextSelectionHighlightItem
from editor.widgets import SearchHighlightItem

logger = logging.getLogger(__name__)


class StateHistoryMixin:
    """Lossless state serialization/restoration, Undo/Redo history, and PDF content extraction (Edit PDF)."""

    def _reset_history_for_new_document(self):
        self._history_coalesce_timer.stop()
        self._history_coalesce_key = None
        self.undo_stack.clear()
        self.redo_stack.clear()
        self._pixmap_png_cache.clear()
        self.z_highlight = 10.0
        self.z_general = 100.0
        self.z_comment = 1000.0
        self._current_revision = 0
        self._saved_revision = 0
        self._next_revision = 0
        self.is_dirty = False
        self.update_undo_redo_buttons()
        if hasattr(self, "update_window_title"):
            self.update_window_title()

    def mark_clean(self):
        """Mark the current document revision as saved (clears the dirty indicator and session autosave)."""
        self._saved_revision = getattr(self, "_current_revision", 0)
        self._sync_dirty_state()
        if getattr(self, "_autosave_owned_by_session", False):
            clear_autosave_snapshot()
            self._autosave_owned_by_session = False

    def _sync_dirty_state(self):
        has_doc = getattr(self, "doc", None) is not None
        cur_rev = getattr(self, "_current_revision", 0)
        saved_rev = getattr(self, "_saved_revision", 0)
        self.is_dirty = bool(has_doc and cur_rev != saved_rev)
        if hasattr(self, "update_window_title"):
            self.update_window_title()

    def get_state(self):
        items_data = []
        for item in self.scene.items():
            if item in self.pdf_bg_items:
                continue
            if item == self.ghost_item:
                continue
            if item == self.highlight_preview_item:
                continue
            if item == getattr(self, "redaction_preview_item", None):
                continue
            if isinstance(item, (SearchHighlightItem, TextSelectionHighlightItem, FormFieldHighlightItem)):
                continue

            pos = item.pos()
            scale = item.scale()
            rot = item.rotation()
            origin = item.transformOriginPoint()

            if isinstance(item, RedactionItem):
                r = item.rect()
                items_data.append(
                    {
                        "type": "redaction",
                        "x": pos.x() + r.x(),
                        "y": pos.y() + r.y(),
                        "w": r.width(),
                        "h": r.height(),
                        "z": item.zValue(),
                    }
                )
                continue

            if isinstance(item, HighlightItem):
                r = item.rect()
                c = item.highlight_color
                hl_data = {
                    "type": "highlight",
                    "x": pos.x() + r.x(),
                    "y": pos.y() + r.y(),
                    "w": r.width(),
                    "h": r.height(),
                    "color": [c.red(), c.green(), c.blue()],
                    "comment": getattr(item, "comment_text", ""),
                    "z": item.zValue(),
                }
                if item.comment_box is not None:
                    hl_data["comment_z"] = item.comment_box.zValue()
                if item.comment_line is not None:
                    hl_data["comment_line_z"] = item.comment_line.zValue()
                items_data.append(hl_data)
                continue

            if isinstance(item, MovableTextItem):
                c = item.defaultTextColor()
                text_entry = {
                    "type": "text",
                    "text": item.toPlainText(),
                    "x": pos.x(),
                    "y": pos.y(),
                    "scale": scale,
                    "rotation": rot,
                    "origin": [origin.x(), origin.y()],
                    "color": [c.red(), c.green(), c.blue()],
                    "font_size": item.font_size,
                    "letter_spacing": item.letter_spacing,
                    "font_family": getattr(item, "font_family", "Courier New"),
                    "bold": getattr(item, "font_bold", False),
                    "italic": getattr(item, "font_italic", False),
                    "underline": getattr(item, "font_underline", False),
                    "alignment": getattr(item, "text_alignment", "left"),
                    "z": item.zValue(),
                }
                bg_c = getattr(item, "bg_color", None)
                if isinstance(bg_c, QColor) and bg_c.isValid():
                    text_entry["bg_color"] = [bg_c.red(), bg_c.green(), bg_c.blue()]
                items_data.append(text_entry)
            elif isinstance(item, MovablePixmapItem):
                c = getattr(item, "color", Qt.GlobalColor.black)
                qc = c if isinstance(c, QColor) else QColor(c)
                c_val = [qc.red(), qc.green(), qc.blue()] if qc.isValid() else [0, 0, 0]

                scale_x = getattr(item, "scale_x", scale)
                scale_y = getattr(item, "scale_y", scale)

                data = {
                    "type": item.type_str,
                    "x": pos.x(),
                    "y": pos.y(),
                    "scale": scale,
                    "scale_x": scale_x,
                    "scale_y": scale_y,
                    "rotation": rot,
                    "origin": [origin.x(), origin.y()],
                    "color": c_val,
                    "filled": getattr(item, "filled", False),
                    "border_width": getattr(item, "border_width", 3),
                    "z": item.zValue(),
                }

                if item.type_str == "brush" and hasattr(item, "drawing_points"):
                    data["drawing_points"] = item.drawing_points
                    pm = item.pixmap()
                    if pm.width() > 0 and pm.height() > 0:
                        data["pixmap_w"] = pm.width()
                        data["pixmap_h"] = pm.height()

                if item.type_str in ["image", "signature"]:
                    pm = item.pixmap()
                    ck = pm.cacheKey()
                    cached_b64 = self._pixmap_png_cache.get(ck)
                    if cached_b64 is not None:
                        self._pixmap_png_cache.move_to_end(ck)
                        data["b64_png"] = cached_b64
                    else:
                        img = pm.toImage()
                        ba = QByteArray()
                        buf = QBuffer(ba)
                        buf.open(QIODevice.OpenModeFlag.WriteOnly)
                        img.save(buf, "PNG")
                        b64_png = base64.b64encode(ba.data()).decode("utf-8")
                        self._pixmap_png_cache[ck] = b64_png
                        if len(self._pixmap_png_cache) > 256:
                            self._pixmap_png_cache.popitem(last=False)
                        data["b64_png"] = b64_png

                items_data.append(data)
        return json.dumps({"items": items_data})

    def restore_state(self, json_str, *, raise_on_error=False):
        try:
            data = json.loads(json_str)
            if not isinstance(data, dict):
                raise ValueError("Editor state payload must be a JSON object.")
            items = data.get("items", [])
            if not isinstance(items, list):
                raise ValueError("Editor state 'items' field must be a list.")
            # get_state() records the top item first. Add the bottom one first
            # so annotations with the same Z value keep their stacking order.
            for item_data in reversed(items):
                if not isinstance(item_data, dict):
                    raise ValueError("Editor state item entry must be a JSON object.")
                t = item_data["type"]
                x = item_data["x"]
                y = item_data["y"]
                scale = item_data.get("scale", 1.0)
                scale_x = item_data.get("scale_x", scale)
                scale_y = item_data.get("scale_y", scale)
                rot = item_data.get("rotation", 0.0)
                saved_origin = item_data.get("origin")

                if t == "redaction":
                    rect = QRectF(0, 0, item_data["w"], item_data["h"])
                    item = RedactionItem(rect)
                    item.setPos(x, y)
                    red_z = item_data.get("z", max(900.0, self.z_general))
                    item.setZValue(red_z)
                    if red_z > self.z_general:
                        self.z_general = red_z
                    self.scene.addItem(item)
                    continue

                if t == "highlight":
                    c = item_data.get("color", [255, 235, 0])
                    color = QColor(c[0], c[1], c[2])
                    rect = QRectF(0, 0, item_data["w"], item_data["h"])
                    item = HighlightItem(rect, color)
                    item.setPos(x, y)
                    hl_z = item_data.get("z", self.z_highlight)
                    item.setZValue(hl_z)
                    if hl_z > self.z_highlight:
                        self.z_highlight = hl_z
                    self.scene.addItem(item)
                    comment = item_data.get("comment", "")
                    if comment:
                        item.set_comment(comment)
                        if item.comment_line is not None:
                            line_z = item_data.get("comment_line_z", hl_z + 0.001)
                            item.comment_line.setZValue(line_z)
                        if item.comment_box is not None:
                            if "comment_z" in item_data:
                                box_z = item_data["comment_z"]
                            else:
                                self.z_comment += 0.01
                                box_z = self.z_comment
                            item.comment_box.setZValue(box_z)
                            if box_z > self.z_comment:
                                self.z_comment = box_z
                    continue

                if t == "text":
                    font_family = item_data.get("font_family", "Courier New")
                    bold = item_data.get("bold", False)
                    italic = item_data.get("italic", False)
                    underline = item_data.get("underline", False)
                    bg_arr = item_data.get("bg_color")
                    bg_qcolor = (
                        QColor(bg_arr[0], bg_arr[1], bg_arr[2])
                        if isinstance(bg_arr, list) and len(bg_arr) >= 3
                        else None
                    )
                    item = MovableTextItem(
                        item_data["text"],
                        font_size=item_data.get("font_size", 16),
                        letter_spacing=item_data.get("letter_spacing", 0.0),
                        font_family=font_family,
                        bold=bold,
                        italic=italic,
                        underline=underline,
                        bg_color=bg_qcolor,
                        alignment=item_data.get("alignment", "left"),
                    )
                    color_arr = item_data.get("color", [0, 0, 0])
                    item.setDefaultTextColor(QColor(color_arr[0], color_arr[1], color_arr[2]))
                    if isinstance(saved_origin, list) and len(saved_origin) == 2:
                        item.setTransformOriginPoint(QPointF(saved_origin[0], saved_origin[1]))
                    elif rot != 0.0:
                        item.setTransformOriginPoint(item.boundingRect().center())
                    item.setScale(scale)
                    item.setPos(x, y)
                    item.setRotation(rot)
                    item.setZValue(item_data.get("z", self.z_general))
                    if item_data.get("z", 0) > self.z_general:
                        self.z_general = item_data["z"]
                    self.scene.addItem(item)
                else:
                    color_arr = item_data.get("color", [0, 0, 0])
                    qcolor = QColor(color_arr[0], color_arr[1], color_arr[2])

                    if t in ["image", "signature"]:
                        b64 = item_data.get("b64_png", "")
                        if b64:
                            ba = QByteArray(base64.b64decode(b64))
                            img = QImage()
                            img.loadFromData(ba, "PNG")
                            pixmap = QPixmap.fromImage(img)
                            item = MovablePixmapItem(pixmap, item_type=t)
                            item.color = qcolor
                            if isinstance(saved_origin, list) and len(saved_origin) == 2:
                                item.setTransformOriginPoint(QPointF(saved_origin[0], saved_origin[1]))
                            elif rot != 0.0:
                                item.setTransformOriginPoint(item.boundingRect().center())
                            item.setScaleXY(scale_x, scale_y)
                            item.setPos(x, y)
                            item.setRotation(rot)
                            item.setZValue(item_data.get("z", self.z_general))
                            if item_data.get("z", 0) > self.z_general:
                                self.z_general = item_data["z"]
                            self.scene.addItem(item)
                    else:
                        pw = item_data.get("pixmap_w")
                        ph = item_data.get("pixmap_h")
                        init_pm = (
                            QPixmap(int(pw), int(ph))
                            if t == "brush"
                            and isinstance(pw, (int, float))
                            and isinstance(ph, (int, float))
                            and pw > 0
                            and ph > 0
                            else QPixmap()
                        )
                        item = MovablePixmapItem(init_pm, item_type=t)
                        item.color = qcolor
                        item.filled = item_data.get("filled", False)
                        item.border_width = item_data.get("border_width", 3)
                        if "drawing_points" in item_data:
                            item.drawing_points = [tuple(p) for p in item_data["drawing_points"]]
                        item.redraw()
                        if isinstance(saved_origin, list) and len(saved_origin) == 2:
                            item.setTransformOriginPoint(QPointF(saved_origin[0], saved_origin[1]))
                        elif rot != 0.0:
                            item.setTransformOriginPoint(item.boundingRect().center())
                        item.setScaleXY(scale_x, scale_y)
                        item.setPos(x, y)
                        item.setRotation(rot)
                        item.setZValue(item_data.get("z", self.z_general))
                        if item_data.get("z", 0) > self.z_general:
                            self.z_general = item_data["z"]
                        self.scene.addItem(item)
            self.refresh_search_if_active()
            if hasattr(self, "pages_sidebar") and self.pages_sidebar is not None and self.pages_sidebar.isVisible():
                self.pages_sidebar.refresh_notes()
            return True
        except Exception:
            logger.error("Failed to restore state", exc_info=True)
            if raise_on_error:
                raise
            return False

    @staticmethod
    def _composite_smask_qimage(base_pix, mask_pix) -> QImage:
        """Composite a PDF base Pixmap with its /SMask or 1-bit /Mask Pixmap, supporting mismatched dimensions (ISO 32000-1 §11.6.5.3 / §8.9.6.3)."""
        if base_pix.colorspace is None:
            raise ValueError("Cannot composite /SMask onto a NULL-colorspace stencil pixmap")
        if base_pix.alpha and base_pix.colorspace is not None:
            base_pix = fitz.Pixmap(base_pix, 0)
        if base_pix.colorspace.name != "DeviceRGB" or base_pix.colorspace.n != 3:
            base_pix = fitz.Pixmap(fitz.csRGB, base_pix)
        if mask_pix.alpha and mask_pix.colorspace is not None:
            mask_pix = fitz.Pixmap(mask_pix, 0)
        if mask_pix.colorspace is not None and (
            mask_pix.colorspace.name != "DeviceGray" or mask_pix.colorspace.n != 1
        ):
            mask_pix = fitz.Pixmap(fitz.csGRAY, mask_pix)

        if mask_pix.width == base_pix.width and mask_pix.height == base_pix.height:
            fitz_pix = fitz.Pixmap(base_pix, mask_pix)
            return QImage(
                fitz_pix.samples,
                fitz_pix.width,
                fitz_pix.height,
                fitz_pix.stride,
                QImage.Format.Format_RGBA8888_Premultiplied,
            ).copy()

        base_qimg = QImage(
            base_pix.samples,
            base_pix.width,
            base_pix.height,
            base_pix.stride,
            QImage.Format.Format_RGB888,
        ).convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
        alpha_qimg = QImage(
            mask_pix.samples,
            mask_pix.width,
            mask_pix.height,
            mask_pix.stride,
            QImage.Format.Format_Alpha8,
        ).copy()
        painter = QPainter(base_qimg)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
        painter.drawImage(QRect(0, 0, base_pix.width, base_pix.height), alpha_qimg)
        painter.end()
        return base_qimg

    @staticmethod
    def _should_bypass_extract_image(pdf_doc, xref: int) -> bool:
        """Return True if raw extract_image() could drop PDF-level /Mask, /Decode, or non-DeviceRGB/Gray /ColorSpace."""
        try:
            mask_type, _ = pdf_doc.xref_get_key(xref, "Mask")
            if mask_type != "null":
                return True
            dec_type, _ = pdf_doc.xref_get_key(xref, "Decode")
            if dec_type != "null":
                return True
            cs_type, cs_val = pdf_doc.xref_get_key(xref, "ColorSpace")
            if cs_type == "xref":
                cs_obj = pdf_doc.xref_object(int(str(cs_val).split()[0]), compressed=True)
                cs_name = (cs_obj or "").strip()
            elif cs_type == "name":
                cs_name = str(cs_val).strip()
            else:
                return True
            if cs_name not in ("/DeviceRGB", "/DeviceGray"):
                return True
        except Exception:
            return True
        return False

    @staticmethod
    def _orient_image_pixmap_for_placement(base_pixmap: QPixmap, img_mat, rot_mat) -> QPixmap:
        """Apply combined PDF image CTM and page rotation transform to an extracted image pixmap."""
        vis_mat = img_mat * rot_mat if rot_mat is not None else img_mat
        len_x = math.hypot(vis_mat.a, vis_mat.b)
        len_y = math.hypot(vis_mat.c, vis_mat.d)
        if len_x <= 1e-6 or len_y <= 1e-6:
            return QPixmap(base_pixmap)

        ux, uy = vis_mat.a / len_x, vis_mat.b / len_x
        vx, vy = vis_mat.c / len_y, vis_mat.d / len_y
        if abs(ux - 1.0) < 1e-3 and abs(uy) < 1e-3 and abs(vx) < 1e-3 and abs(vy - 1.0) < 1e-3:
            return QPixmap(base_pixmap)

        axis_aligned = (abs(ux) < 1e-3 or abs(uy) < 1e-3) and (abs(vx) < 1e-3 or abs(vy) < 1e-3)
        if axis_aligned:
            orient_tf = QTransform(ux, uy, vx, vy, 0.0, 0.0)
        else:
            bw = max(1.0, float(base_pixmap.width()))
            bh = max(1.0, float(base_pixmap.height()))
            scale_ref = max(len_x / bw, len_y / bh, 1e-6)
            orient_tf = QTransform(
                (vis_mat.a / bw) / scale_ref,
                (vis_mat.b / bw) / scale_ref,
                (vis_mat.c / bh) / scale_ref,
                (vis_mat.d / bh) / scale_ref,
                0.0,
                0.0,
            )
        return base_pixmap.transformed(orient_tf, Qt.TransformationMode.SmoothTransformation)

    def edit_pdf(self):
        if not self.doc:
            return

        reply = QMessageBox.question(
            self,
            "Edit PDF",
            "Convert all text and images in the current PDF into editable elements? "
            "(This cannot be easily undone until saved/reloaded without saving)",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )

        if reply != QMessageBox.StandardButton.Yes:
            return

        dpi_y = float(self.logicalDpiY()) if hasattr(self, "logicalDpiY") and self.logicalDpiY() > 0 else 96.0
        text_scale_factor = PDF_ZOOM / (dpi_y / 72.0)

        extracted_texts = []
        extracted_images = []
        extracted_vectors = []
        try:
            with fitz.open("pdf", self.original_pdf_bytes) as temp_doc:
                for page_num in range(len(temp_doc)):
                    if page_num >= len(self.page_rects):
                        continue
                    page = temp_doc[page_num]
                    rect_info = self.page_rects[page_num]
                    start_y = rect_info["start_y"]
                    page_rot = page.rotation % 360
                    rot_mat = page.rotation_matrix if page_rot != 0 else None

                    # Extract texts (preserving visual orientation from line["dir"] + page rotation)
                    text_data = page.get_text("dict")
                    for block in text_data.get("blocks", []):
                        if block.get("type") == 0:  # Text block
                            for line in block.get("lines", []):
                                line_dir = line.get("dir", (1.0, 0.0))
                                dx, dy = float(line_dir[0]), float(line_dir[1])
                                if rot_mat is not None:
                                    vdx = dx * rot_mat.a + dy * rot_mat.c
                                    vdy = dx * rot_mat.b + dy * rot_mat.d
                                else:
                                    vdx, vdy = dx, dy
                                angle = (
                                    math.degrees(math.atan2(vdy, vdx))
                                    if (abs(vdx) > 1e-6 or abs(vdy) > 1e-6)
                                    else 0.0
                                )
                                if abs(angle) < 0.5 or abs(abs(angle) - 360.0) < 0.5:
                                    angle = 0.0

                                for span in line.get("spans", []):
                                    text = span.get("text", "").strip()
                                    if not text:
                                        continue

                                    raw_bbox = fitz.Rect(span["bbox"])
                                    vis_bbox = raw_bbox * rot_mat if rot_mat is not None else raw_bbox
                                    font_size = span["size"]
                                    color_int = span["color"]

                                    b = color_int & 255
                                    g = (color_int >> 8) & 255
                                    r = (color_int >> 16) & 255

                                    page.add_redact_annot(raw_bbox, cross_out=False, fill=None)

                                    item = MovableTextItem(text, font_size=font_size)
                                    item.setDefaultTextColor(QColor(r, g, b))
                                    item.setScale(text_scale_factor)

                                    if angle != 0.0:
                                        item.setTransformOriginPoint(item.boundingRect().center())
                                        item.setRotation(angle)
                                        target_cx = (vis_bbox.x0 + vis_bbox.x1) * 0.5 * PDF_ZOOM
                                        target_cy = start_y + (vis_bbox.y0 + vis_bbox.y1) * 0.5 * PDF_ZOOM
                                        cur_center = item.mapToScene(item.boundingRect().center())
                                        item.setPos(target_cx - cur_center.x(), target_cy - cur_center.y())
                                    else:
                                        scene_x = vis_bbox.x0 * PDF_ZOOM
                                        scene_y = start_y + vis_bbox.y0 * PDF_ZOOM
                                        item.setPos(scene_x, scene_y)

                                    extracted_texts.append(item)

                    # Extract images (handle all placements with per-placement CTM transform, /SMask alpha compositing, + fallback)
                    seen_xrefs = set()
                    for img_info in page.get_images(full=True):
                        xref = img_info[0]
                        smask = img_info[1] if len(img_info) > 1 else 0
                        if xref in seen_xrefs:
                            continue
                        seen_xrefs.add(xref)
                        placements = page.get_image_rects(xref, transform=True)
                        if not placements:
                            continue

                        is_stencil_mask = False
                        try:
                            im_type, im_val = temp_doc.xref_get_key(xref, "ImageMask")
                            if im_type == "xref":
                                im_val = temp_doc.xref_object(int(str(im_val).split()[0]), compressed=True)
                            is_stencil_mask = str(im_val).strip().lower() == "true"
                        except Exception:
                            is_stencil_mask = False

                        if is_stencil_mask:
                            clip_mat = fitz.Matrix(PDF_ZOOM, PDF_ZOOM)
                            for raw_bbox, _img_mat in placements:
                                raw_rect = fitz.Rect(raw_bbox)
                                vis_bbox = raw_rect * rot_mat if rot_mat is not None else raw_rect
                                clip_rect = vis_bbox & page.rect
                                if clip_rect.is_empty or clip_rect.width <= 0 or clip_rect.height <= 0:
                                    continue
                                try:
                                    pix = page.get_pixmap(matrix=clip_mat, clip=clip_rect, alpha=True, annots=False)
                                    if pix.width <= 0 or pix.height <= 0:
                                        continue
                                    qimg = QImage(
                                        pix.samples,
                                        pix.width,
                                        pix.height,
                                        pix.stride,
                                        QImage.Format.Format_RGBA8888_Premultiplied
                                        if pix.alpha
                                        else QImage.Format.Format_RGB888,
                                    ).copy()
                                    placed_pm = QPixmap.fromImage(qimg)
                                except Exception as mask_err:
                                    logger.warning(f"Skipping unsupported stencil mask xref {xref}: {mask_err}")
                                    continue
                                if placed_pm.isNull() or placed_pm.width() <= 0 or placed_pm.height() <= 0:
                                    continue
                                page.add_redact_annot(raw_rect, cross_out=False, fill=None)
                                item = MovablePixmapItem(placed_pm, item_type="image")
                                item.setPos(clip_rect.x0 * PDF_ZOOM, start_y + clip_rect.y0 * PDF_ZOOM)
                                item.setScaleXY(
                                    clip_rect.width * PDF_ZOOM / placed_pm.width(),
                                    clip_rect.height * PDF_ZOOM / placed_pm.height(),
                                )
                                extracted_images.append(item)
                            continue

                        qimg = QImage()
                        loaded = False
                        if smask and smask > 0:
                            try:
                                base_pix = fitz.Pixmap(temp_doc, xref)
                                mask_pix = fitz.Pixmap(temp_doc, smask)
                                qimg = self._composite_smask_qimage(base_pix, mask_pix)
                                loaded = not qimg.isNull()
                            except Exception as smask_err:
                                logger.debug(f"SMask composite failed for xref {xref} (smask {smask}): {smask_err}")

                        if (not loaded or qimg.isNull()) and not self._should_bypass_extract_image(temp_doc, xref):
                            try:
                                base_image = temp_doc.extract_image(xref)
                            except Exception:
                                base_image = None
                            if base_image and base_image.get("image"):
                                ba = QByteArray(base_image["image"])
                                loaded = qimg.loadFromData(ba)

                        if not loaded or qimg.isNull():
                            try:
                                fitz_pix = fitz.Pixmap(temp_doc, xref)
                                if fitz_pix.colorspace is None:
                                    if fitz_pix.alpha and fitz_pix.n == 1:
                                        qimg = QImage(
                                            fitz_pix.width,
                                            fitz_pix.height,
                                            QImage.Format.Format_ARGB32_Premultiplied,
                                        )
                                        qimg.fill(Qt.GlobalColor.black)
                                        alpha_qimg = QImage(
                                            fitz_pix.samples,
                                            fitz_pix.width,
                                            fitz_pix.height,
                                            fitz_pix.stride,
                                            QImage.Format.Format_Alpha8,
                                        ).copy()
                                        painter = QPainter(qimg)
                                        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
                                        painter.drawImage(0, 0, alpha_qimg)
                                        painter.end()
                                    else:
                                        raise ValueError("Unsupported NULL-colorspace image pixmap")
                                else:
                                    if (
                                        fitz_pix.colorspace.name != "DeviceRGB"
                                        or fitz_pix.n - fitz_pix.alpha != 3
                                        or fitz_pix.colorspace.n != 3
                                    ):
                                        fitz_pix = fitz.Pixmap(fitz.csRGB, fitz_pix)
                                    fmt = (
                                        QImage.Format.Format_RGBA8888_Premultiplied
                                        if fitz_pix.alpha
                                        else QImage.Format.Format_RGB888
                                    )
                                    qimg = QImage(
                                        fitz_pix.samples, fitz_pix.width, fitz_pix.height, fitz_pix.stride, fmt
                                    ).copy()
                            except Exception as img_err:
                                logger.warning(f"Skipping unsupported PDF image xref {xref}: {img_err}")
                                continue

                        base_pixmap = QPixmap.fromImage(qimg)
                        if base_pixmap.isNull() or base_pixmap.width() <= 0 or base_pixmap.height() <= 0:
                            continue

                        for raw_bbox, img_mat in placements:
                            raw_rect = fitz.Rect(raw_bbox)
                            vis_bbox = raw_rect * rot_mat if rot_mat is not None else raw_rect
                            if vis_bbox.width <= 0 or vis_bbox.height <= 0:
                                continue
                            placed_pm = self._orient_image_pixmap_for_placement(base_pixmap, img_mat, rot_mat)
                            if placed_pm.isNull() or placed_pm.width() <= 0 or placed_pm.height() <= 0:
                                continue
                            page.add_redact_annot(raw_rect, cross_out=False, fill=None)
                            item = MovablePixmapItem(placed_pm, item_type="image")

                            scene_x = vis_bbox.x0 * PDF_ZOOM
                            scene_y = start_y + vis_bbox.y0 * PDF_ZOOM
                            item.setPos(scene_x, scene_y)

                            scale_x = vis_bbox.width * PDF_ZOOM / placed_pm.width()
                            scale_y = vis_bbox.height * PDF_ZOOM / placed_pm.height()
                            item.setScaleXY(scale_x, scale_y)
                            extracted_images.append(item)

                    # Apply redactions for text and images only (keep vector graphics intact for extraction below)
                    page.apply_redactions(images=2, graphics=fitz.PDF_REDACT_LINE_ART_NONE)

                    # Extract vector graphics (paths) with stroke-width padding so H/V lines and strokes are preserved
                    drawings = page.get_drawings()
                    has_large_bg = False
                    if drawings:
                        valid_rects = []
                        page_area = page.rect.get_area()
                        for d in drawings:
                            r = fitz.Rect(d["rect"])
                            if r.is_infinite or r.x0 > r.x1 or r.y0 > r.y1:
                                continue
                            stroke_w = float(d.get("width") or 0.0)
                            if r.width == 0.0 and r.height == 0.0 and stroke_w <= 0.0:
                                continue
                            pad = stroke_w / 2.0 + 1.0
                            r_exp = fitz.Rect(r.x0 - pad, r.y0 - pad, r.x1 + pad, r.y1 + pad)
                            if r_exp.is_empty:
                                continue
                            if r_exp.get_area() < page_area * 0.5:
                                valid_rects.append(r_exp)
                            else:
                                has_large_bg = True

                        merged = True
                        while merged:
                            merged = False
                            new_rects = []
                            while valid_rects:
                                r1 = valid_rects.pop(0)
                                merged_r1 = False
                                for i, r2 in enumerate(new_rects):
                                    r2_exp = fitz.Rect(r2.x0 - 2, r2.y0 - 2, r2.x1 + 2, r2.y1 + 2)
                                    if r1.intersects(r2_exp):
                                        new_rects[i] = r2 | r1
                                        merged_r1 = True
                                        merged = True
                                        break
                                if not merged_r1:
                                    new_rects.append(r1)
                            valid_rects = new_rects

                        mat = fitz.Matrix(PDF_ZOOM, PDF_ZOOM)
                        for raw_bbox in valid_rects:
                            vis_bbox = raw_bbox * rot_mat if rot_mat is not None else raw_bbox
                            clip_rect = vis_bbox & page.rect
                            if clip_rect.is_empty or clip_rect.width <= 0 or clip_rect.height <= 0:
                                continue
                            pix = page.get_pixmap(matrix=mat, clip=clip_rect, alpha=True, annots=False)
                            if pix.width > 0 and pix.height > 0:
                                img = QImage(
                                    pix.samples,
                                    pix.width,
                                    pix.height,
                                    pix.stride,
                                    QImage.Format.Format_RGBA8888_Premultiplied
                                    if pix.alpha
                                    else QImage.Format.Format_RGB888,
                                ).copy()
                                pixmap = QPixmap.fromImage(img)
                                item = MovablePixmapItem(pixmap, item_type="image")

                                scene_x = clip_rect.x0 * PDF_ZOOM
                                scene_y = start_y + clip_rect.y0 * PDF_ZOOM
                                item.setPos(scene_x, scene_y)
                                item.setScale(1.0)
                                extracted_vectors.append(item)

                                page.add_redact_annot(raw_bbox, cross_out=False, fill=None)

                    vec_graphics_mode = (
                        fitz.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED
                        if has_large_bg
                        else fitz.PDF_REDACT_LINE_ART_REMOVE_IF_TOUCHED
                    )
                    page.apply_redactions(images=2, graphics=vec_graphics_mode)
                if hasattr(self, "_temp_doc_tobytes"):
                    new_bytes = self._temp_doc_tobytes(temp_doc)
                else:
                    new_bytes = temp_doc.tobytes(garbage=4, deflate=True)
        except Exception as e:
            logger.error(f"Failed to convert PDF to editable elements: {e}", exc_info=True)
            QMessageBox.critical(self, "Error Editing PDF", f"Could not convert PDF content for editing:\n\n{e}")
            return

        self.save_to_history()
        # Add back-to-front (vectors -> images -> texts) so backgrounds never bury text
        for item in (*extracted_vectors, *extracted_images, *extracted_texts):
            self.z_general += 0.01
            item.setZValue(self.z_general)
            self.scene.addItem(item)

        self._close_doc()
        self.original_pdf_bytes = new_bytes
        self.doc = fitz.open("pdf", self.original_pdf_bytes)
        self.pages_modified = True
        self.refresh_pdf_page_pixmaps(invalidate=True)
        self.refresh_search_if_active()

    def _reset_history_coalesce(self):
        self._history_coalesce_key = None

    def _capture_history_snapshot(self):
        return {
            "items_json": self.get_state(),
            "pdf_bytes": self.original_pdf_bytes,
            "z_highlight": self.z_highlight,
            "z_general": self.z_general,
            "z_comment": self.z_comment,
            "pages_modified": bool(getattr(self, "pages_modified", False)),
            "rev_id": int(getattr(self, "_current_revision", 0)),
        }

    def _commit_history_snapshot(self, state):
        self._history_coalesce_timer.stop()
        self._history_coalesce_key = None
        self.undo_stack.append(state)
        if len(self.undo_stack) > self.max_history:
            self.undo_stack.pop(0)
        self.redo_stack.clear()
        self._next_revision = int(getattr(self, "_next_revision", 0)) + 1
        self._current_revision = self._next_revision
        self._sync_dirty_state()
        self.update_undo_redo_buttons()
        if hasattr(self, "_update_welcome_overlay"):
            self._update_welcome_overlay()

    def _save_history_coalesced(self, key):
        if not self._history_coalesce_timer.isActive() or self._history_coalesce_key != key:
            self._commit_history_snapshot(self._capture_history_snapshot())
            self._history_coalesce_key = key
        self._history_coalesce_timer.start()

    def save_to_history(self):
        # Capture current state BEFORE it is modified by an action.
        self._commit_history_snapshot(self._capture_history_snapshot())

    def update_undo_redo_buttons(self):
        undo_count = len(self.undo_stack)
        redo_count = len(self.redo_stack)

        self.btn_undo.setText(f"⏪ Undo ({undo_count})" if undo_count > 0 else "⏪ Undo")
        self.btn_undo.setEnabled(undo_count > 0)

        self.btn_redo.setText(f"⏩ Redo ({redo_count})" if redo_count > 0 else "⏩ Redo")
        self.btn_redo.setEnabled(redo_count > 0)

    def undo(self):
        if not self.undo_stack:
            return
        self._history_coalesce_timer.stop()
        self._history_coalesce_key = None

        # Save CURRENT state to redo stack
        current_state = self._capture_history_snapshot()
        self.redo_stack.append(current_state)

        # Restore state from undo stack
        prev_state = self.undo_stack.pop()
        if "rev_id" in prev_state:
            self._current_revision = int(prev_state["rev_id"])
        else:
            self._next_revision = int(getattr(self, "_next_revision", 0)) + 1
            self._current_revision = self._next_revision
        self._apply_history_state(prev_state)
        self._sync_dirty_state()
        self.update_undo_redo_buttons()

    def redo(self):
        if not self.redo_stack:
            return
        self._history_coalesce_timer.stop()
        self._history_coalesce_key = None

        # Save CURRENT state to undo stack
        current_state = self._capture_history_snapshot()
        self.undo_stack.append(current_state)

        # Restore state from redo stack
        next_state = self.redo_stack.pop()
        if "rev_id" in next_state:
            self._current_revision = int(next_state["rev_id"])
        else:
            self._next_revision = int(getattr(self, "_next_revision", 0)) + 1
            self._current_revision = self._next_revision
        self._apply_history_state(next_state)
        self._sync_dirty_state()
        self.update_undo_redo_buttons()

    def _apply_history_state(self, state):
        self.cancel_active_tool()
        self.z_highlight = state["z_highlight"]
        self.z_general = state["z_general"]
        self.z_comment = state["z_comment"]
        if "pages_modified" in state:
            self.pages_modified = bool(state["pages_modified"])

        if state["pdf_bytes"] != self.original_pdf_bytes:
            self._close_doc()
            self.original_pdf_bytes = state["pdf_bytes"]
            self.doc = fitz.open("pdf", self.original_pdf_bytes)
            self.load_pdf(refresh_search=False)
        else:
            # Clear annotation items safely while keeping PDF backgrounds and search highlights
            for item in list(self.scene.items()):
                if (
                    item not in self.pdf_bg_items
                    and item != self.ghost_item
                    and item != self.highlight_preview_item
                    and item != getattr(self, "redaction_preview_item", None)
                    and not isinstance(item, (SearchHighlightItem, TextSelectionHighlightItem, FormFieldHighlightItem))
                ):
                    if isinstance(item, HighlightItem):
                        self._safe_remove_scene_item(item.comment_box)
                        self._safe_remove_scene_item(item.comment_line)
                    self._safe_remove_scene_item(item)

        self.restore_state(state["items_json"])
