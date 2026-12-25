"""Export PDF pages (with all user annotations & redactions) as crisp PNG or JPEG images."""

import logging
import os

from PyQt6.QtCore import QRectF, Qt
from PyQt6.QtGui import QColor, QImage, QPainter
from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSlider,
    QVBoxLayout,
)

from editor.constants import PDF_ZOOM, parse_page_range
from editor.redaction_item import RedactionItem

logger = logging.getLogger(__name__)

_DPI_OPTIONS = [
    ("Standard (150 DPI)", 150),
    ("High (200 DPI — recommended)", 200),
    ("Print Quality (300 DPI)", 300),
]

_FORMAT_OPTIONS = [
    ("PNG (lossless)", "PNG"),
    ("JPEG (smaller files)", "JPEG"),
]

_DIALOG_STYLE = """
    QDialog { background-color: #1e1e1e; color: #d4d4d4; }
    QLabel { color: #cccccc; font-size: 13px; }
    QLineEdit, QComboBox {
        background-color: #333333; border: 1px solid #3e3e42; border-radius: 5px;
        padding: 5px 8px; color: #ffffff; font-size: 13px;
    }
    QPushButton {
        background-color: #333333; border: 1px solid #3e3e42; border-radius: 5px;
        padding: 6px 14px; font-size: 12px; font-weight: bold; color: #cccccc;
    }
    QPushButton:hover { background-color: #3e3e42; color: #ffffff; }
    QPushButton#btnPrimary { background-color: #007acc; border-color: #0099ff; color: #ffffff; }
    QPushButton#btnPrimary:hover { background-color: #168ad8; }
"""


def export_pages_as_images(
    editor,
    output_dir: str,
    *,
    page_indices: list[int],
    dpi: int = 200,
    fmt: str = "PNG",
    jpeg_quality: int = 88,
) -> list[str]:
    """Render selected pages including all annotations/redactions to PNG or JPEG files (pure PyQt6 + PyMuPDF)."""
    if not editor.doc or not editor.page_rects or not page_indices:
        return []
    os.makedirs(output_dir, exist_ok=True)
    fmt_upper = "JPEG" if str(fmt).upper() in ("JPG", "JPEG") else "PNG"
    ext = "jpg" if fmt_upper == "JPEG" else "png"
    base_name = editor.original_filename or "Document"
    render_scale = max(0.5, float(dpi) / 150.0)

    # Save selection and hide transient UI overlays (including dark page mode!)
    selected_items = list(editor.scene.selectedItems())
    editor.scene.clearSelection()

    overlay_states = []
    for attr in ("ghost_item", "highlight_preview_item", "redaction_preview_item", "current_drawing_path"):
        it = getattr(editor, attr, None)
        if it is not None:
            overlay_states.append((it, it.isVisible()))
            it.setVisible(False)
    for it in (
        *getattr(editor, "search_highlight_items", []),
        *getattr(editor, "_text_select_items", []),
        *getattr(editor, "_form_highlight_items", []),
    ):
        if it.isVisible():
            overlay_states.append((it, True))
            it.setVisible(False)
    if hasattr(editor, "floating_menu"):
        editor.floating_menu.hide()
    if hasattr(editor, "multi_select_menu"):
        editor.multi_select_menu.hide()

    redaction_items = [it for it in editor.scene.items() if isinstance(it, RedactionItem)]
    for rit in redaction_items:
        rit.set_print_mode(True)

    written_paths: list[str] = []
    try:
        for idx in page_indices:
            if idx < 0 or idx >= len(editor.page_rects):
                continue
            p_rect = editor.page_rects[idx]
            page_num = p_rect["page_num"]
            page = editor.doc[page_num]
            p_w = float(page.rect.width)
            p_h = float(page.rect.height)

            out_w = max(1, int(round(p_w * (dpi / 72.0))))
            out_h = max(1, int(round(p_h * (dpi / 72.0))))

            bg_item = editor.pdf_bg_items[page_num] if 0 <= page_num < len(editor.pdf_bg_items) else None
            saved_pm = None
            saved_tf = None
            if bg_item is not None:
                saved_pm = bg_item.pixmap()
                saved_tf = bg_item.transform()
                # Always render in normal light mode at target DPI for crisp image export
                hi_pm, base_w, base_h, _ = editor._render_page_pixmap(
                    page, render_scale=render_scale, ignore_dark_mode=True
                )
                editor._apply_page_pixmap_to_item(bg_item, hi_pm, base_w, base_h)

            try:
                img = QImage(out_w, out_h, QImage.Format.Format_RGB888)
                img.fill(QColor(255, 255, 255))
                painter = QPainter(img)
                painter.setRenderHints(
                    QPainter.RenderHint.Antialiasing
                    | QPainter.RenderHint.TextAntialiasing
                    | QPainter.RenderHint.SmoothPixmapTransform
                )
                scene_rect = QRectF(0.0, p_rect["start_y"], p_w * PDF_ZOOM, p_h * PDF_ZOOM)
                editor.scene.render(painter, QRectF(0.0, 0.0, float(out_w), float(out_h)), scene_rect)
                painter.end()

                out_path = os.path.join(output_dir, f"{base_name}_page_{page_num + 1:03d}.{ext}")
                quality = int(jpeg_quality) if fmt_upper == "JPEG" else -1
                if img.save(out_path, fmt_upper, quality):
                    written_paths.append(out_path)
            finally:
                if bg_item is not None and saved_pm is not None:
                    bg_item.setPixmap(saved_pm)
                    bg_item.setTransform(saved_tf)
    finally:
        for rit in redaction_items:
            try:
                rit.set_print_mode(False)
            except RuntimeError:
                pass
        for it, was_vis in overlay_states:
            try:
                it.setVisible(was_vis)
            except RuntimeError:
                pass
        for it in selected_items:
            try:
                if it.scene() == editor.scene:
                    it.setSelected(True)
            except RuntimeError:
                pass
    return written_paths


class ExportPagesImagesDialog(QDialog):
    """Modal dialog configuring page range, format, DPI, and output folder for image export."""

    def __init__(self, parent=None, *, total_pages: int = 1, default_dir: str = ""):
        super().__init__(parent)
        self.setWindowTitle("Export Pages as Images")
        self.setMinimumWidth(460)
        self.setStyleSheet(_DIALOG_STYLE)
        self.total_pages = max(1, int(total_pages))
        self._result: dict | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(11)

        title = QLabel("🖼️ Export Pages as Images")
        title.setStyleSheet("font-size: 16px; font-weight: bold; color: #ffffff;")
        layout.addWidget(title)

        row_fmt = QHBoxLayout()
        row_fmt.addWidget(QLabel("Format:"))
        self.combo_format = QComboBox()
        for label, _code in _FORMAT_OPTIONS:
            self.combo_format.addItem(label)
        self.combo_format.currentIndexChanged.connect(self._on_format_changed)
        row_fmt.addWidget(self.combo_format, 1)

        row_fmt.addWidget(QLabel("DPI:"))
        self.combo_dpi = QComboBox()
        for label, _dpi in _DPI_OPTIONS:
            self.combo_dpi.addItem(label)
        self.combo_dpi.setCurrentIndex(1)  # 200 DPI default
        row_fmt.addWidget(self.combo_dpi, 1)
        layout.addLayout(row_fmt)

        self.quality_row_widget = QHBoxLayout()
        self.lbl_quality_cap = QLabel("JPEG Quality:")
        self.slider_quality = QSlider(Qt.Orientation.Horizontal)
        self.slider_quality.setRange(50, 100)
        self.slider_quality.setValue(88)
        self.lbl_quality_val = QLabel("88%")
        self.slider_quality.valueChanged.connect(lambda v: self.lbl_quality_val.setText(f"{v}%"))
        self.quality_row_widget.addWidget(self.lbl_quality_cap)
        self.quality_row_widget.addWidget(self.slider_quality, 1)
        self.quality_row_widget.addWidget(self.lbl_quality_val)
        layout.addLayout(self.quality_row_widget)

        row_pages = QHBoxLayout()
        row_pages.addWidget(QLabel(f"Pages (1–{self.total_pages}, blank = all):"))
        self.edit_range = QLineEdit()
        self.edit_range.setPlaceholderText(f"All (1-{self.total_pages})")
        row_pages.addWidget(self.edit_range, 1)
        layout.addLayout(row_pages)

        row_dir = QHBoxLayout()
        row_dir.addWidget(QLabel("Folder:"))
        self.edit_dir = QLineEdit(default_dir or "")
        self.btn_browse = QPushButton("Browse...")
        self.btn_browse.clicked.connect(self._on_browse)
        row_dir.addWidget(self.edit_dir, 1)
        row_dir.addWidget(self.btn_browse)
        layout.addLayout(row_dir)

        btns = QHBoxLayout()
        btns.addStretch()
        btn_cancel = QPushButton("Cancel")
        btn_cancel.clicked.connect(self.reject)
        btns.addWidget(btn_cancel)

        self.btn_export = QPushButton("🖼️ Export Images")
        self.btn_export.setObjectName("btnPrimary")
        self.btn_export.setDefault(True)
        self.btn_export.clicked.connect(self._on_export)
        btns.addWidget(self.btn_export)
        layout.addLayout(btns)

        self._on_format_changed()

    def _on_format_changed(self):
        is_jpg = self.combo_format.currentIndex() == 1
        self.lbl_quality_cap.setVisible(is_jpg)
        self.slider_quality.setVisible(is_jpg)
        self.lbl_quality_val.setVisible(is_jpg)

    def _on_browse(self):
        chosen = QFileDialog.getExistingDirectory(self, "Select Output Folder", self.edit_dir.text())
        if chosen:
            self.edit_dir.setText(chosen)

    def _on_export(self):
        out_dir = self.edit_dir.text().strip()
        if not out_dir:
            QMessageBox.warning(self, "Output Folder Required", "Please choose an output folder.")
            return
        spec = self.edit_range.text().strip()
        if not spec:
            indices = list(range(self.total_pages))
        else:
            try:
                indices = parse_page_range(spec, self.total_pages)
            except ValueError as e:
                QMessageBox.warning(self, "Invalid Page Range", str(e))
                return

        fmt = _FORMAT_OPTIONS[self.combo_format.currentIndex()][1]
        dpi = _DPI_OPTIONS[self.combo_dpi.currentIndex()][1]
        self._result = {
            "output_dir": out_dir,
            "page_indices": indices,
            "fmt": fmt,
            "dpi": dpi,
            "jpeg_quality": int(self.slider_quality.value()),
        }
        self.accept()

    def get_result(self) -> dict | None:
        return self._result
