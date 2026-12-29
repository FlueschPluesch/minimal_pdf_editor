"""Crop PDF page margins and normalize mixed-size pages cleanly to standard A4."""

import pymupdf as fitz
from PyQt6.QtWidgets import (
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from editor.constants import parse_page_range

_MM_TO_PT = 72.0 / 25.4
_A4_WIDTH_PT = 595.28
_A4_HEIGHT_PT = 841.89

_DIALOG_STYLE = """
    QDialog { background-color: #1e1e1e; color: #d4d4d4; }
    QLabel { color: #cccccc; font-size: 13px; }
    QTabWidget::pane { border: 1px solid #3e3e42; background-color: #252526; border-radius: 4px; }
    QTabBar::tab {
        background-color: #2d2d30; color: #bbbbbb; padding: 7px 14px;
        border: 1px solid #3e3e42; border-bottom: none; border-top-left-radius: 5px; border-top-right-radius: 5px;
    }
    QTabBar::tab:selected { background-color: #007acc; color: #ffffff; font-weight: bold; }
    QLineEdit, QDoubleSpinBox {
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


def apply_crop_margins_to_doc(
    doc,
    *,
    page_indices: list[int],
    top_mm: float = 0.0,
    bottom_mm: float = 0.0,
    left_mm: float = 0.0,
    right_mm: float = 0.0,
) -> int:
    """Trim margins (in mm) from selected pages via CropBox, safely clamped inside MediaBox."""
    t_pt = max(0.0, float(top_mm)) * _MM_TO_PT
    b_pt = max(0.0, float(bottom_mm)) * _MM_TO_PT
    l_pt = max(0.0, float(left_mm)) * _MM_TO_PT
    r_pt = max(0.0, float(right_mm)) * _MM_TO_PT
    if t_pt == 0.0 and b_pt == 0.0 and l_pt == 0.0 and r_pt == 0.0:
        return 0

    changed = 0
    for idx in page_indices:
        if idx < 0 or idx >= len(doc):
            continue
        page = doc[idx]
        cb = fitz.Rect(page.cropbox)
        mb = fitz.Rect(page.mediabox)
        new_cb = fitz.Rect(cb.x0 + l_pt, cb.y0 + t_pt, cb.x1 - r_pt, cb.y1 - b_pt)
        # Intersect with MediaBox and guarantee a valid non-collapsed page (>= 36 pt)
        new_cb &= mb
        if new_cb.width < 36.0 or new_cb.height < 36.0:
            raise ValueError(f"Page {idx + 1}: crop margins exceed page dimensions.")
        page.set_cropbox(new_cb)
        changed += 1
    return changed


def reset_crop_to_mediabox(doc, *, page_indices: list[int]) -> int:
    """Restore selected pages' CropBox back to their full MediaBox."""
    changed = 0
    for idx in page_indices:
        if idx < 0 or idx >= len(doc):
            continue
        page = doc[idx]
        page.set_cropbox(fitz.Rect(page.mediabox))
        changed += 1
    return changed


def build_a4_normalized_pdf_bytes(src_doc, *, page_indices: list[int]) -> bytes:
    """Return PDF bytes with selected pages proportionally fitted onto standard A4 (portrait/landscape)."""
    target_set = set(page_indices)
    with fitz.open() as out_doc:
        for idx in range(len(src_doc)):
            src_page = src_doc[idx]
            if idx in target_set:
                w = float(src_page.rect.width)
                h = float(src_page.rect.height)
                if w > h:
                    new_w, new_h = _A4_HEIGHT_PT, _A4_WIDTH_PT
                else:
                    new_w, new_h = _A4_WIDTH_PT, _A4_HEIGHT_PT
                dst_page = out_doc.new_page(width=new_w, height=new_h)
                if src_page.rotation:
                    # show_pdf_page uses unrotated content. Work on a single-page
                    # copy so its clip box and the source document stay independent.
                    with fitz.open() as source:
                        source.insert_pdf(src_doc, from_page=idx, to_page=idx, links=False, annots=False, widgets=False)
                        source[0].set_rotation(0)
                        dst_page.show_pdf_page(dst_page.rect, source, 0, rotate=-src_page.rotation)
                else:
                    dst_page.show_pdf_page(dst_page.rect, src_doc, idx, keep_proportion=True)
            else:
                out_doc.insert_pdf(src_doc, from_page=idx, to_page=idx)
        # Preserve TOC, metadata, and foreign embedded attachments (e.g. ZUGFeRD XML)
        try:
            toc = src_doc.get_toc()
            if toc:
                out_doc.set_toc(toc)
            meta = src_doc.metadata
            if meta:
                out_doc.set_metadata(meta)
            for name in src_doc.embfile_names():
                if name in {"original_pdf", "editor_state"}:
                    continue
                info = src_doc.embfile_info(name) or {}
                out_doc.embfile_add(
                    name,
                    src_doc.embfile_get(name),
                    filename=str(info.get("filename") or name),
                    desc=str(info.get("desc") or ""),
                )
        except Exception:
            pass
        return out_doc.tobytes(garbage=4, deflate=True)


class CropAndNormalizeDialog(QDialog):
    """2-tab dialog for trimming page margins (CropBox) or normalizing mixed pages to A4."""

    def __init__(self, parent=None, *, total_pages: int = 1, current_page_1based: int = 1):
        super().__init__(parent)
        self.setWindowTitle("Crop & Normalize Page Size")
        self.setMinimumWidth(450)
        self.setStyleSheet(_DIALOG_STYLE)
        self.total_pages = max(1, int(total_pages))
        self._result: dict | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(12)

        self.tabs = QTabWidget()
        self._build_crop_tab()
        self._build_normalize_tab()
        layout.addWidget(self.tabs)

        range_row = QHBoxLayout()
        range_row.addWidget(QLabel(f"Pages (1–{self.total_pages}, blank = all):"))
        self.edit_range = QLineEdit(str(current_page_1based))
        self.edit_range.setPlaceholderText(f"All (1-{self.total_pages})")
        range_row.addWidget(self.edit_range, 1)
        layout.addLayout(range_row)

        btns = QHBoxLayout()
        self.btn_reset_crop = QPushButton("↩️ Reset Crop")
        self.btn_reset_crop.setToolTip("Restore selected pages back to full MediaBox")
        self.btn_reset_crop.clicked.connect(self._on_reset_crop)
        btns.addWidget(self.btn_reset_crop)

        btns.addStretch()
        btn_cancel = QPushButton("Cancel")
        btn_cancel.clicked.connect(self.reject)
        btns.addWidget(btn_cancel)

        self.btn_apply = QPushButton("Apply")
        self.btn_apply.setObjectName("btnPrimary")
        self.btn_apply.setDefault(True)
        self.btn_apply.clicked.connect(self._on_apply)
        btns.addWidget(self.btn_apply)
        layout.addLayout(btns)

        self.tabs.currentChanged.connect(lambda idx: self.btn_reset_crop.setVisible(idx == 0))

    def _make_mm_spin(self) -> QDoubleSpinBox:
        sp = QDoubleSpinBox()
        sp.setRange(0.0, 200.0)
        sp.setSingleStep(2.0)
        sp.setDecimals(1)
        sp.setSuffix(" mm")
        return sp

    def _build_crop_tab(self):
        tab = QWidget()
        form = QFormLayout(tab)
        form.setContentsMargins(14, 14, 14, 14)
        form.setSpacing(10)

        self.spin_top = self._make_mm_spin()
        self.spin_bottom = self._make_mm_spin()
        self.spin_left = self._make_mm_spin()
        self.spin_right = self._make_mm_spin()
        form.addRow("Trim Top:", self.spin_top)
        form.addRow("Trim Bottom:", self.spin_bottom)
        form.addRow("Trim Left:", self.spin_left)
        form.addRow("Trim Right:", self.spin_right)
        self.tabs.addTab(tab, "✂️ Crop Margins")

    def _build_normalize_tab(self):
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(14, 14, 14, 14)
        lay.setSpacing(10)
        info = QLabel(
            "Fits the selected pages proportionally onto standard A4 paper (210 × 297 mm), "
            "automatically preserving Portrait vs. Landscape orientation.\n\n"
            "Ideal for receipts and mixed-size document scans."
        )
        info.setWordWrap(True)
        info.setStyleSheet("color: #c8c8c8; font-size: 13px;")
        lay.addWidget(info)
        lay.addStretch()
        self.tabs.addTab(tab, "📐 Normalize to A4")

    def _resolve_indices(self) -> list[int] | None:
        spec = self.edit_range.text().strip()
        if not spec:
            return list(range(self.total_pages))
        try:
            return parse_page_range(spec, self.total_pages)
        except ValueError as e:
            QMessageBox.warning(self, "Invalid Page Range", str(e))
            return None

    def _on_reset_crop(self):
        indices = self._resolve_indices()
        if indices is None:
            return
        self._result = {"mode": "reset_crop", "page_indices": indices}
        self.accept()

    def _on_apply(self):
        indices = self._resolve_indices()
        if indices is None:
            return
        if self.tabs.currentIndex() == 0:
            t, b = self.spin_top.value(), self.spin_bottom.value()
            l, r = self.spin_left.value(), self.spin_right.value()
            if t == 0.0 and b == 0.0 and l == 0.0 and r == 0.0:
                QMessageBox.warning(self, "No Margins Entered", "Enter at least one non-zero trim margin.")
                return
            self._result = {
                "mode": "crop",
                "page_indices": indices,
                "top_mm": t,
                "bottom_mm": b,
                "left_mm": l,
                "right_mm": r,
            }
        else:
            self._result = {"mode": "normalize_a4", "page_indices": indices}
        self.accept()

    def get_result(self) -> dict | None:
        return self._result
