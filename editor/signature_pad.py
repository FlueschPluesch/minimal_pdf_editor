"""Integrated Signature Pad (Draw, Type, Import + White-Background Removal) and multi-signature library."""

import os
import re

from PyQt6.QtCore import QPointF, QRect, QRectF, QSize, Qt
from PyQt6.QtGui import QColor, QFont, QIcon, QImage, QPainter, QPainterPath, QPen, QPixmap
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSlider,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

_INK_COLORS = [
    ("Black", QColor(15, 15, 20)),
    ("Dark Blue", QColor(12, 52, 130)),
    ("Royal Blue", QColor(24, 90, 210)),
    ("Crimson", QColor(175, 25, 35)),
]

_SCRIPT_FONTS = [
    "Segoe Script",
    "Gabriola",
    "Lucida Handwriting",
    "Georgia",
    "Times New Roman",
    "Arial",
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
    QLineEdit, QComboBox {
        background-color: #333333; border: 1px solid #3e3e42; border-radius: 5px;
        padding: 5px 8px; color: #ffffff; font-size: 13px;
    }
    QListWidget {
        background-color: #1e1e1e; border: 1px solid #3e3e42; border-radius: 5px; color: #cccccc;
    }
    QListWidget::item { padding: 6px; border-radius: 4px; }
    QListWidget::item:selected { background-color: #094771; color: #ffffff; }
    QPushButton {
        background-color: #333333; border: 1px solid #3e3e42; border-radius: 5px;
        padding: 6px 12px; font-size: 12px; font-weight: bold; color: #cccccc;
    }
    QPushButton:hover { background-color: #3e3e42; color: #ffffff; }
    QPushButton#btnPrimary { background-color: #007acc; border-color: #0099ff; color: #ffffff; }
    QPushButton#btnPrimary:hover { background-color: #168ad8; }
"""


def remove_white_background(image: QImage, threshold: int = 235, feather: int = 35) -> QImage:
    """Convert near-white paper pixels to transparent using pure PyQt6 QImage (no PIL/numpy).

    Preserves crisp antialiased ink edges via smooth luminance feathering.
    """
    if image is None or image.isNull():
        return QImage()
    img = image.convertToFormat(QImage.Format.Format_ARGB32).copy()
    w, h = img.width(), img.height()
    if w <= 0 or h <= 0:
        return img

    low = max(0, int(threshold) - max(1, int(feather)))
    high = min(255, int(threshold))
    span = max(1, high - low)

    ptr = img.bits()
    ptr.setsize(img.sizeInBytes())
    buf = bytearray(ptr.asstring(img.sizeInBytes()))
    stride = img.bytesPerLine()

    # Format_ARGB32 in little-endian memory is [B, G, R, A] per 4-byte pixel
    for y in range(h):
        row_off = y * stride
        for x in range(w):
            off = row_off + x * 4
            a = buf[off + 3]
            if a == 0:
                continue
            b = buf[off]
            g = buf[off + 1]
            r = buf[off + 2]
            # Perceived luminance (0..255)
            lum = (299 * r + 587 * g + 114 * b) // 1000
            if lum >= high:
                buf[off + 3] = 0
            elif lum > low:
                # Smoothly ramp alpha down as pixel approaches paper white
                factor = (high - lum) / span
                buf[off + 3] = int(round(a * factor))

    result = QImage(bytes(buf), w, h, stride, QImage.Format.Format_ARGB32).copy()
    return result


def crop_transparent_margins(image: QImage, pad: int = 8) -> QImage:
    """Tightly crop transparent borders around a signature image with small padding."""
    if image is None or image.isNull():
        return QImage()
    img = image.convertToFormat(QImage.Format.Format_ARGB32)
    w, h = img.width(), img.height()
    if w <= 0 or h <= 0:
        return img

    ptr = img.constBits()
    ptr.setsize(img.sizeInBytes())
    raw = ptr.asstring(img.sizeInBytes())
    stride = img.bytesPerLine()

    min_x, min_y = w, h
    max_x, max_y = -1, -1
    for y in range(h):
        row_off = y * stride
        for x in range(w):
            if raw[row_off + x * 4 + 3] > 8:
                if x < min_x:
                    min_x = x
                if x > max_x:
                    max_x = x
                if y < min_y:
                    min_y = y
                if y > max_y:
                    max_y = y

    if max_x < min_x or max_y < min_y:
        return QImage()

    x0 = max(0, min_x - pad)
    y0 = max(0, min_y - pad)
    x1 = min(w - 1, max_x + pad)
    y1 = min(h - 1, max_y + pad)
    return img.copy(QRect(x0, y0, x1 - x0 + 1, y1 - y0 + 1))


def sanitize_signature_filename(name: str) -> str:
    """Convert a user-provided signature label into a safe .png filename stem."""
    cleaned = re.sub(r"[^A-Za-z0-9_\-\s]+", "", (name or "").strip())
    cleaned = re.sub(r"\s+", "_", cleaned).strip("_")
    return cleaned[:48] or "Signature"


def get_signatures_dir(default_signature_path: str) -> str:
    base_dir = os.path.dirname(os.path.abspath(default_signature_path))
    sig_dir = os.path.join(base_dir, "signatures")
    os.makedirs(sig_dir, exist_ok=True)
    return sig_dir


def list_saved_signatures(default_signature_path: str) -> list[tuple[str, str]]:
    """Return list of (display_name, file_path) including default signature and saved library entries."""
    entries: list[tuple[str, str]] = []
    seen = set()
    if default_signature_path and os.path.isfile(default_signature_path):
        abs_def = os.path.abspath(default_signature_path)
        entries.append(("Default Signature", abs_def))
        seen.add(os.path.normcase(abs_def))

    sig_dir = get_signatures_dir(default_signature_path)
    for fname in sorted(os.listdir(sig_dir)):
        if not fname.lower().endswith(".png"):
            continue
        full = os.path.abspath(os.path.join(sig_dir, fname))
        key = os.path.normcase(full)
        if key in seen or not os.path.isfile(full):
            continue
        label = os.path.splitext(fname)[0].replace("_", " ")
        entries.append((label, full))
        seen.add(key)
    return entries


class SignatureCanvasWidget(QWidget):
    """Smooth antialiased freehand drawing pad with crisp transparent output."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(460, 170)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.strokes: list[tuple[list[QPointF], QColor, float]] = []
        self._current_stroke: list[QPointF] = []
        self.ink_color = QColor(15, 15, 20)
        self.pen_width = 3.0

    def clear(self):
        self.strokes.clear()
        self._current_stroke = []
        self.update()

    def undo_stroke(self):
        if self.strokes:
            self.strokes.pop()
            self.update()

    def has_ink(self) -> bool:
        return bool(self.strokes)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position() if hasattr(event, "position") else QPointF(event.pos())
            self._current_stroke = [QPointF(pos)]
            self.update()

    def mouseMoveEvent(self, event):
        if event.buttons() & Qt.MouseButton.LeftButton and self._current_stroke:
            pos = event.position() if hasattr(event, "position") else QPointF(event.pos())
            self._current_stroke.append(QPointF(pos))
            self.update()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._current_stroke:
            if len(self._current_stroke) == 1:
                p0 = self._current_stroke[0]
                self._current_stroke.append(QPointF(p0.x() + 0.5, p0.y() + 0.5))
            self.strokes.append((list(self._current_stroke), QColor(self.ink_color), float(self.pen_width)))
            self._current_stroke = []
            self.update()

    def _paint_strokes(self, painter: QPainter, scale: float = 1.0):
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        all_strokes = list(self.strokes)
        if self._current_stroke:
            all_strokes.append((self._current_stroke, self.ink_color, self.pen_width))
        for pts, color, width in all_strokes:
            if not pts:
                continue
            pen = QPen(color, width * scale, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            path = QPainterPath(QPointF(pts[0].x() * scale, pts[0].y() * scale))
            for pt in pts[1:]:
                path.lineTo(pt.x() * scale, pt.y() * scale)
            painter.drawPath(path)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), QColor(248, 248, 250))
        painter.setPen(QPen(QColor(210, 210, 220), 1, Qt.PenStyle.DashLine))
        baseline_y = int(self.height() * 0.74)
        painter.drawLine(24, baseline_y, self.width() - 24, baseline_y)
        self._paint_strokes(painter, scale=1.0)
        painter.end()

    def render_transparent_image(self, scale: float = 2.0) -> QImage:
        """Render strokes at high resolution onto a transparent background and crop margins."""
        if not self.strokes:
            return QImage()
        w = max(1, int(round(self.width() * scale)))
        h = max(1, int(round(self.height() * scale)))
        img = QImage(w, h, QImage.Format.Format_ARGB32)
        img.fill(Qt.GlobalColor.transparent)
        painter = QPainter(img)
        self._paint_strokes(painter, scale=scale)
        painter.end()
        return crop_transparent_margins(img, pad=10)


class SignaturePadDialog(QDialog):
    """Multi-mode signature creator (Draw / Type / Import + White Removal) and saved library."""

    def __init__(self, parent=None, *, default_signature_path: str = "", active_signature_path: str = ""):
        super().__init__(parent)
        self.setWindowTitle("Signature Pad & Library")
        self.setMinimumSize(680, 460)
        self.setStyleSheet(_DIALOG_STYLE)
        self.default_signature_path = default_signature_path
        self.selected_signature_path = active_signature_path or default_signature_path
        self._imported_image: QImage | None = None

        root = QHBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(14)

        # Left column: Saved Signatures Library
        left_col = QVBoxLayout()
        left_col.setSpacing(8)
        lbl_lib = QLabel("Saved Signatures")
        lbl_lib.setStyleSheet("color: #ffffff; font-weight: bold;")
        left_col.addWidget(lbl_lib)

        self.sig_list = QListWidget()
        self.sig_list.setIconSize(QSize(130, 44))
        self.sig_list.setFixedWidth(210)
        self.sig_list.itemClicked.connect(self._on_library_clicked)
        self.sig_list.itemDoubleClicked.connect(self._on_use_library_item)
        left_col.addWidget(self.sig_list, 1)

        lib_btns = QHBoxLayout()
        self.btn_use_selected = QPushButton("Use Selected")
        self.btn_use_selected.clicked.connect(self._on_use_library_item)
        self.btn_delete_sig = QPushButton("🗑️")
        self.btn_delete_sig.setFixedWidth(36)
        self.btn_delete_sig.setToolTip("Delete selected saved signature")
        self.btn_delete_sig.clicked.connect(self._on_delete_library_item)
        lib_btns.addWidget(self.btn_use_selected, 1)
        lib_btns.addWidget(self.btn_delete_sig)
        left_col.addLayout(lib_btns)
        root.addLayout(left_col)

        # Right column: Create / Import Tabs
        right_col = QVBoxLayout()
        right_col.setSpacing(10)

        self.tabs = QTabWidget()
        self._build_draw_tab()
        self._build_type_tab()
        self._build_import_tab()
        right_col.addWidget(self.tabs, 1)

        name_row = QHBoxLayout()
        name_row.addWidget(QLabel("Save as name:"))
        self.edit_sig_name = QLineEdit("My Signature")
        name_row.addWidget(self.edit_sig_name, 1)
        right_col.addLayout(name_row)

        footer = QHBoxLayout()
        footer.addStretch()
        btn_cancel = QPushButton("Cancel")
        btn_cancel.clicked.connect(self.reject)
        footer.addWidget(btn_cancel)

        self.btn_save_use = QPushButton("✍️ Save && Use Signature")
        self.btn_save_use.setObjectName("btnPrimary")
        self.btn_save_use.setDefault(True)
        self.btn_save_use.clicked.connect(self._on_save_and_use)
        footer.addWidget(self.btn_save_use)
        right_col.addLayout(footer)

        root.addLayout(right_col, 1)
        self._refresh_library()

    def _build_draw_tab(self):
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(8)

        ctrl = QHBoxLayout()
        ctrl.addWidget(QLabel("Ink:"))
        self.combo_draw_color = QComboBox()
        for label, _col in _INK_COLORS:
            self.combo_draw_color.addItem(label)
        self.combo_draw_color.currentIndexChanged.connect(self._on_draw_style_changed)
        ctrl.addWidget(self.combo_draw_color)

        ctrl.addWidget(QLabel("Width:"))
        self.slider_width = QSlider(Qt.Orientation.Horizontal)
        self.slider_width.setRange(15, 65)
        self.slider_width.setValue(30)
        self.slider_width.setFixedWidth(95)
        self.slider_width.valueChanged.connect(self._on_draw_style_changed)
        ctrl.addWidget(self.slider_width)

        ctrl.addStretch()
        btn_undo = QPushButton("Undo")
        btn_undo.clicked.connect(lambda: self.canvas.undo_stroke())
        btn_clear = QPushButton("Clear")
        btn_clear.clicked.connect(lambda: self.canvas.clear())
        ctrl.addWidget(btn_undo)
        ctrl.addWidget(btn_clear)
        lay.addLayout(ctrl)

        self.canvas = SignatureCanvasWidget()
        lay.addWidget(self.canvas, 1)
        self.tabs.addTab(tab, "✍️ Draw")

    def _build_type_tab(self):
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(10)

        self.edit_typed_sig = QLineEdit()
        self.edit_typed_sig.setPlaceholderText("Type your name or initials...")
        self.edit_typed_sig.textChanged.connect(self._update_typed_preview)
        lay.addWidget(self.edit_typed_sig)

        opts = QHBoxLayout()
        opts.addWidget(QLabel("Font:"))
        self.combo_type_font = QComboBox()
        self.combo_type_font.addItems(_SCRIPT_FONTS)
        self.combo_type_font.currentTextChanged.connect(self._update_typed_preview)
        opts.addWidget(self.combo_type_font, 1)

        opts.addWidget(QLabel("Ink:"))
        self.combo_type_color = QComboBox()
        for label, _col in _INK_COLORS:
            self.combo_type_color.addItem(label)
        self.combo_type_color.currentIndexChanged.connect(self._update_typed_preview)
        opts.addWidget(self.combo_type_color)
        lay.addLayout(opts)

        self.lbl_type_preview = QLabel("Signature Preview")
        self.lbl_type_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_type_preview.setMinimumHeight(130)
        self.lbl_type_preview.setStyleSheet(
            "background-color: #f8f8fa; color: #111111; border-radius: 6px; padding: 12px;"
        )
        lay.addWidget(self.lbl_type_preview, 1)
        self.tabs.addTab(tab, "🔤 Type")
        self._update_typed_preview()

    def _build_import_tab(self):
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(10)

        top = QHBoxLayout()
        self.btn_pick_img = QPushButton("📂 Choose Signature Image...")
        self.btn_pick_img.clicked.connect(self._on_choose_import_image)
        top.addWidget(self.btn_pick_img)
        top.addStretch()
        lay.addLayout(top)

        self.chk_remove_white = QCheckBox("Remove white/paper background automatically (make transparent)")
        self.chk_remove_white.setChecked(True)
        self.chk_remove_white.toggled.connect(self._update_import_preview)
        lay.addWidget(self.chk_remove_white)

        self.lbl_import_preview = QLabel("No image selected.")
        self.lbl_import_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_import_preview.setMinimumHeight(130)
        self.lbl_import_preview.setStyleSheet(
            "background-color: #2d2d30; color: #999999; border: 1px dashed #555; border-radius: 6px;"
        )
        lay.addWidget(self.lbl_import_preview, 1)
        self.tabs.addTab(tab, "🖼️ Import Image")

    def _on_draw_style_changed(self):
        idx = self.combo_draw_color.currentIndex()
        if 0 <= idx < len(_INK_COLORS):
            self.canvas.ink_color = QColor(_INK_COLORS[idx][1])
        self.canvas.pen_width = self.slider_width.value() / 10.0

    def _render_typed_image(self) -> QImage:
        text = self.edit_typed_sig.text().strip()
        if not text:
            return QImage()
        font = QFont(self.combo_type_font.currentText(), 42)
        font.setItalic(True)
        idx = self.combo_type_color.currentIndex()
        color = _INK_COLORS[idx][1] if 0 <= idx < len(_INK_COLORS) else QColor(15, 15, 20)

        tmp = QImage(1200, 320, QImage.Format.Format_ARGB32)
        tmp.fill(Qt.GlobalColor.transparent)
        p = QPainter(tmp)
        p.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.TextAntialiasing)
        p.setFont(font)
        p.setPen(color)
        p.drawText(QRectF(20, 20, 1160, 280), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, text)
        p.end()
        return crop_transparent_margins(tmp, pad=10)

    def _update_typed_preview(self):
        img = self._render_typed_image()
        if img.isNull():
            self.lbl_type_preview.setPixmap(QPixmap())
            self.lbl_type_preview.setText("Type your name above to preview")
            return
        pm = QPixmap.fromImage(img).scaled(420, 110, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        self.lbl_type_preview.setPixmap(pm)

    def _on_choose_import_image(self):
        path, _ = QFileDialog.getOpenFileName(self, "Choose Signature Image", "", "Images (*.png *.jpg *.jpeg *.bmp)")
        if not path:
            return
        img = QImage(path)
        if img.isNull():
            QMessageBox.warning(self, "Error", "Could not load the selected image.")
            return
        self._imported_image = img
        self.edit_sig_name.setText(os.path.splitext(os.path.basename(path))[0])
        self._update_import_preview()

    def _build_processed_import_image(self) -> QImage:
        if self._imported_image is None or self._imported_image.isNull():
            return QImage()
        img = self._imported_image
        if self.chk_remove_white.isChecked():
            img = remove_white_background(img)
            cropped = crop_transparent_margins(img, pad=8)
            if not cropped.isNull():
                img = cropped
        return img

    def _update_import_preview(self):
        img = self._build_processed_import_image()
        if img.isNull():
            return
        pm = QPixmap.fromImage(img).scaled(420, 115, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        self.lbl_import_preview.setPixmap(pm)

    def _refresh_library(self):
        self.sig_list.clear()
        entries = list_saved_signatures(self.default_signature_path)
        active_norm = os.path.normcase(os.path.abspath(self.selected_signature_path)) if self.selected_signature_path else ""
        selected_row = -1
        for row, (label, path) in enumerate(entries):
            pm = QPixmap(path)
            item = QListWidgetItem(label)
            if not pm.isNull():
                item.setIcon(QIcon(pm.scaled(120, 40, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)))
            item.setData(Qt.ItemDataRole.UserRole, path)
            item.setToolTip(path)
            self.sig_list.addItem(item)
            if os.path.normcase(os.path.abspath(path)) == active_norm:
                selected_row = row
        if selected_row >= 0:
            self.sig_list.setCurrentRow(selected_row)
        elif self.sig_list.count() > 0:
            self.sig_list.setCurrentRow(0)

    def _on_library_clicked(self, item: QListWidgetItem):
        path = item.data(Qt.ItemDataRole.UserRole)
        if path:
            self.selected_signature_path = str(path)

    def _on_use_library_item(self, *_args):
        item = self.sig_list.currentItem()
        if item is None:
            return
        path = item.data(Qt.ItemDataRole.UserRole)
        if path and os.path.isfile(path):
            self.selected_signature_path = str(path)
            self.accept()

    def _on_delete_library_item(self):
        item = self.sig_list.currentItem()
        if item is None:
            return
        path = str(item.data(Qt.ItemDataRole.UserRole) or "")
        if not path or not os.path.isfile(path):
            return
        try:
            os.remove(path)
        except OSError as e:
            QMessageBox.warning(self, "Error", f"Could not delete signature:\n{e}")
            return
        self._refresh_library()

    def _on_save_and_use(self):
        tab_idx = self.tabs.currentIndex()
        if tab_idx == 0:
            img = self.canvas.render_transparent_image()
        elif tab_idx == 1:
            img = self._render_typed_image()
        else:
            img = self._build_processed_import_image()

        if img.isNull():
            QMessageBox.warning(self, "Empty Signature", "Please draw, type, or import a signature first.")
            return

        sig_dir = get_signatures_dir(self.default_signature_path)
        stem = sanitize_signature_filename(self.edit_sig_name.text())
        out_path = os.path.join(sig_dir, f"{stem}.png")
        if not img.save(out_path, "PNG"):
            QMessageBox.warning(self, "Error", "Failed to save signature PNG.")
            return
        self.selected_signature_path = out_path
        self.accept()
