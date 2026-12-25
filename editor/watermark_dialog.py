"""Watermark & Page Numbers / Header-Footer batch dialog and native PyMuPDF renderer."""

import pymupdf as fitz
from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSlider,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from editor.constants import parse_page_range
from editor.pdf_fonts import _resolve_unicode_font_chain

_WATERMARK_COLORS = [
    ("Gray", (0.45, 0.45, 0.45)),
    ("Red", (0.82, 0.14, 0.14)),
    ("Blue", (0.12, 0.36, 0.78)),
    ("Black", (0.1, 0.1, 0.1)),
]

_WATERMARK_ANGLES = [
    ("Diagonal (-45°)", -45),
    ("Diagonal (+45°)", 45),
    ("Horizontal (0°)", 0),
]

_PAGE_NUM_POSITIONS = [
    ("Bottom Center", "bottom_center"),
    ("Bottom Right", "bottom_right"),
    ("Bottom Left", "bottom_left"),
    ("Top Center", "top_center"),
    ("Top Right", "top_right"),
    ("Top Left", "top_left"),
]

_DIALOG_STYLE = """
    QDialog { background-color: #1e1e1e; color: #d4d4d4; }
    QLabel { color: #cccccc; font-size: 13px; }
    QTabWidget::pane { border: 1px solid #3e3e42; background-color: #252526; border-radius: 4px; }
    QTabBar::tab {
        background-color: #2d2d30; color: #bbbbbb; padding: 7px 14px;
        border: 1px solid #3e3e42; border-bottom: none; border-top-left-radius: 5px; border-top-right-radius: 5px;
    }
    QTabBar::tab:selected { background-color: #007acc; color: #ffffff; font-weight: bold; }
    QLineEdit, QComboBox, QSpinBox {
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


def _resolve_writer_font(bold: bool = True):
    chain = _resolve_unicode_font_chain("Arial", bold=bold)
    return chain[0] if chain else fitz.Font("helv")


def apply_watermark_to_doc(
    doc,
    *,
    text: str,
    page_indices: list[int],
    font_size: float = 54.0,
    color: tuple[float, float, float] = (0.45, 0.45, 0.45),
    opacity: float = 0.25,
    angle: int = -45,
) -> int:
    """Stamp a centered semi-transparent Unicode watermark across selected pages. Returns modified page count."""
    cleaned = (text or "").strip()
    if not cleaned or not page_indices:
        return 0
    font = _resolve_writer_font(bold=True)
    fs = max(12.0, min(160.0, float(font_size)))
    op = max(0.05, min(1.0, float(opacity)))
    count = 0
    for p_idx in page_indices:
        if p_idx < 0 or p_idx >= len(doc):
            continue
        page = doc[p_idx]
        rect = page.rect
        text_w = font.text_length(cleaned, fontsize=fs)
        cx = rect.x0 + rect.width / 2.0
        cy = rect.y0 + rect.height / 2.0
        start_x = cx - text_w / 2.0
        start_y = cy + fs * 0.32

        tw = fitz.TextWriter(rect)
        tw.append(fitz.Point(start_x, start_y), cleaned, font=font, fontsize=fs)
        morph = (fitz.Point(cx, cy), fitz.Matrix(float(angle))) if angle else None
        tw.write_text(page, color=color, opacity=op, morph=morph)
        count += 1
    return count


def apply_page_numbers_to_doc(
    doc,
    *,
    template: str = "Page {page} of {total}",
    page_indices: list[int],
    position: str = "bottom_center",
    start_number: int = 1,
    font_size: float = 10.0,
    margin: float = 28.0,
    color: tuple[float, float, float] = (0.25, 0.25, 0.25),
) -> int:
    """Stamp formatted page numbers or header/footer text across selected pages. Returns modified page count."""
    if not template or not page_indices:
        return 0
    font = _resolve_writer_font(bold=False)
    fs = max(6.0, min(36.0, float(font_size)))
    m = max(10.0, min(120.0, float(margin)))
    total_display = len(page_indices) + max(0, int(start_number) - 1)
    count = 0

    for seq_idx, p_idx in enumerate(page_indices):
        if p_idx < 0 or p_idx >= len(doc):
            continue
        page = doc[p_idx]
        rect = page.rect
        page_num_val = int(start_number) + seq_idx
        rendered = template.replace("{page}", str(page_num_val)).replace("{total}", str(total_display))
        text_w = font.text_length(rendered, fontsize=fs)

        if position.endswith("left"):
            x = rect.x0 + m
        elif position.endswith("right"):
            x = max(rect.x0 + m, rect.x1 - m - text_w)
        else:
            x = rect.x0 + (rect.width - text_w) / 2.0

        if position.startswith("top"):
            y = rect.y0 + m + fs * 0.8
        else:
            y = max(rect.y0 + fs, rect.y1 - m)

        tw = fitz.TextWriter(rect)
        tw.append(fitz.Point(x, y), rendered, font=font, fontsize=fs)
        tw.write_text(page, color=color, opacity=1.0)
        count += 1
    return count


class WatermarkAndPageNumbersDialog(QDialog):
    """Modal dialog configuring either a batch Watermark or Page Numbers / Header-Footer."""

    def __init__(self, parent=None, *, total_pages: int = 1):
        super().__init__(parent)
        self.setWindowTitle("Watermark & Page Numbers")
        self.setMinimumWidth(460)
        self.setStyleSheet(_DIALOG_STYLE)
        self.total_pages = max(1, int(total_pages))
        self._result: dict | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(12)

        self.tabs = QTabWidget()
        self._build_watermark_tab()
        self._build_page_numbers_tab()
        layout.addWidget(self.tabs)

        range_row = QHBoxLayout()
        range_row.addWidget(QLabel(f"Pages (1–{self.total_pages}, blank = all):"))
        self.edit_page_range = QLineEdit()
        self.edit_page_range.setPlaceholderText(f"All (1-{self.total_pages})")
        range_row.addWidget(self.edit_page_range, 1)
        layout.addLayout(range_row)

        btns = QHBoxLayout()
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

    def _build_watermark_tab(self):
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(10)

        lay.addWidget(QLabel("Watermark text:"))
        self.edit_wm_text = QLineEdit("CONFIDENTIAL")
        lay.addWidget(self.edit_wm_text)

        presets = QHBoxLayout()
        for preset in ("CONFIDENTIAL", "DRAFT", "COPY", "INTERNAL"):
            b = QPushButton(preset)
            b.clicked.connect(lambda _c=False, t=preset: self.edit_wm_text.setText(t))
            presets.addWidget(b)
        lay.addLayout(presets)

        row1 = QHBoxLayout()
        row1.addWidget(QLabel("Size (pt):"))
        self.spin_wm_size = QSpinBox()
        self.spin_wm_size.setRange(16, 140)
        self.spin_wm_size.setValue(54)
        row1.addWidget(self.spin_wm_size)

        row1.addWidget(QLabel("Color:"))
        self.combo_wm_color = QComboBox()
        for label, _col in _WATERMARK_COLORS:
            self.combo_wm_color.addItem(label)
        row1.addWidget(self.combo_wm_color, 1)
        lay.addLayout(row1)

        row2 = QHBoxLayout()
        row2.addWidget(QLabel("Angle:"))
        self.combo_wm_angle = QComboBox()
        for label, _ang in _WATERMARK_ANGLES:
            self.combo_wm_angle.addItem(label)
        row2.addWidget(self.combo_wm_angle, 1)

        row2.addWidget(QLabel("Opacity:"))
        self.slider_wm_opacity = QSlider()
        self.slider_wm_opacity.setOrientation(self.slider_wm_opacity.orientation().Horizontal)
        self.slider_wm_opacity.setRange(10, 70)
        self.slider_wm_opacity.setValue(25)
        self.lbl_opacity = QLabel("25%")
        self.slider_wm_opacity.valueChanged.connect(lambda v: self.lbl_opacity.setText(f"{v}%"))
        row2.addWidget(self.slider_wm_opacity)
        row2.addWidget(self.lbl_opacity)
        lay.addLayout(row2)

        self.tabs.addTab(tab, "💧 Watermark")

    def _build_page_numbers_tab(self):
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(10)

        lay.addWidget(QLabel("Format template (use {page} and {total}):"))
        self.edit_pn_template = QLineEdit("Page {page} of {total}")
        lay.addWidget(self.edit_pn_template)

        row1 = QHBoxLayout()
        row1.addWidget(QLabel("Position:"))
        self.combo_pn_pos = QComboBox()
        for label, _key in _PAGE_NUM_POSITIONS:
            self.combo_pn_pos.addItem(label)
        row1.addWidget(self.combo_pn_pos, 1)
        lay.addLayout(row1)

        row2 = QHBoxLayout()
        row2.addWidget(QLabel("Start at:"))
        self.spin_pn_start = QSpinBox()
        self.spin_pn_start.setRange(1, 9999)
        self.spin_pn_start.setValue(1)
        row2.addWidget(self.spin_pn_start)

        row2.addWidget(QLabel("Font pt:"))
        self.spin_pn_size = QSpinBox()
        self.spin_pn_size.setRange(6, 28)
        self.spin_pn_size.setValue(10)
        row2.addWidget(self.spin_pn_size)

        row2.addWidget(QLabel("Margin:"))
        self.spin_pn_margin = QSpinBox()
        self.spin_pn_margin.setRange(12, 90)
        self.spin_pn_margin.setValue(28)
        row2.addWidget(self.spin_pn_margin)
        lay.addLayout(row2)

        self.tabs.addTab(tab, "#️⃣ Page Numbers")

    def _on_apply(self):
        spec = self.edit_page_range.text().strip()
        if not spec:
            indices = list(range(self.total_pages))
        else:
            try:
                indices = parse_page_range(spec, self.total_pages)
            except ValueError as e:
                QMessageBox.warning(self, "Invalid Page Range", str(e))
                return

        if self.tabs.currentIndex() == 0:
            text = self.edit_wm_text.text().strip()
            if not text:
                QMessageBox.warning(self, "Empty Watermark", "Please enter watermark text.")
                return
            c_idx = self.combo_wm_color.currentIndex()
            a_idx = self.combo_wm_angle.currentIndex()
            self._result = {
                "mode": "watermark",
                "page_indices": indices,
                "text": text,
                "font_size": float(self.spin_wm_size.value()),
                "color": _WATERMARK_COLORS[c_idx][1] if 0 <= c_idx < len(_WATERMARK_COLORS) else (0.45, 0.45, 0.45),
                "opacity": self.slider_wm_opacity.value() / 100.0,
                "angle": _WATERMARK_ANGLES[a_idx][1] if 0 <= a_idx < len(_WATERMARK_ANGLES) else -45,
            }
        else:
            tpl = self.edit_pn_template.text().strip()
            if not tpl:
                QMessageBox.warning(self, "Empty Template", "Please enter a page number template.")
                return
            p_idx = self.combo_pn_pos.currentIndex()
            self._result = {
                "mode": "page_numbers",
                "page_indices": indices,
                "template": tpl,
                "position": _PAGE_NUM_POSITIONS[p_idx][1] if 0 <= p_idx < len(_PAGE_NUM_POSITIONS) else "bottom_center",
                "start_number": int(self.spin_pn_start.value()),
                "font_size": float(self.spin_pn_size.value()),
                "margin": float(self.spin_pn_margin.value()),
            }
        self.accept()

    def get_result(self) -> dict | None:
        return self._result
