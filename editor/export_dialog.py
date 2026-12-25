"""Clean / final PDF export options dialog and size formatting helpers."""

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
)

IMAGE_COMPRESSION_PRESETS = [
    ("Off (keep original quality)", None),
    ("High quality (220 DPI, JPEG 85%)", {"dpi_threshold": 240, "dpi_target": 220, "quality": 85}),
    ("Standard — recommended (150 DPI, JPEG 75%)", {"dpi_threshold": 180, "dpi_target": 150, "quality": 75}),
    ("Compact — smallest (110 DPI, JPEG 65%)", {"dpi_threshold": 130, "dpi_target": 110, "quality": 65}),
]

_DIALOG_STYLE = """
    QDialog {
        background-color: #1e1e1e;
        color: #d4d4d4;
    }
    QLabel {
        color: #cccccc;
        font-size: 13px;
    }
    QCheckBox {
        color: #e0e0e0;
        font-size: 13px;
        spacing: 8px;
        padding: 3px 0;
    }
    QComboBox {
        background-color: #333333;
        border: 1px solid #3e3e42;
        border-radius: 6px;
        padding: 5px 10px;
        color: #e0e0e0;
        font-size: 13px;
    }
    QComboBox QAbstractItemView {
        background-color: #252526;
        color: #e0e0e0;
        selection-background-color: #007acc;
        border: 1px solid #3e3e42;
    }
    QFrame#infoBox {
        background-color: #252526;
        border: 1px solid #3e3e42;
        border-radius: 6px;
    }
    QPushButton {
        background-color: #333333;
        border: 1px solid #3e3e42;
        border-radius: 6px;
        padding: 7px 16px;
        font-size: 13px;
        font-weight: bold;
        color: #cccccc;
    }
    QPushButton:hover {
        background-color: #3e3e42;
        color: #ffffff;
    }
    QPushButton#btnPrimary {
        background-color: #007acc;
        border-color: #0099ff;
        color: #ffffff;
    }
    QPushButton#btnPrimary:hover {
        background-color: #168ad8;
    }
"""


def format_file_size(num_bytes: int) -> str:
    """Format a byte count as a compact human-readable string."""
    size = max(0, int(num_bytes))
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024.0:.1f} KB"
    return f"{size / (1024.0 * 1024.0):.2f} MB"


class ExportFinalDialog(QDialog):
    """Modal dialog configuring clean, share-ready PDF export options."""

    def __init__(self, parent=None, *, has_redactions: bool = False, has_forms: bool = False):
        super().__init__(parent)
        self.setWindowTitle("Export Clean PDF (For Sharing)")
        self.setMinimumWidth(460)
        self.setStyleSheet(_DIALOG_STYLE)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)

        title = QLabel("Export Final PDF")
        title.setStyleSheet("font-size: 16px; font-weight: bold; color: #ffffff;")
        layout.addWidget(title)

        info_box = QFrame()
        info_box.setObjectName("infoBox")
        info_layout = QVBoxLayout(info_box)
        info_layout.setContentsMargins(12, 10, 12, 10)
        if has_redactions:
            info_box.setStyleSheet("QFrame#infoBox { background-color: #3a2020; border: 1px solid #a04040; border-radius: 6px; }")
            info_text = (
                "True Redaction active: Redacted areas will be permanently destroyed in the exported PDF.\n"
                "Hidden project attachments (original.pdf & state.json) are locked OFF so removed content cannot be recovered."
            )
            info_label = QLabel(info_text)
            info_label.setStyleSheet("color: #ffcccc; font-size: 12px;")
        else:
            info_label = QLabel(
                "Creates a clean, flat PDF ready to send via email or upload portals.\n"
                "Your editable working session remains open and untouched."
            )
            info_label.setStyleSheet("color: #b8b8b8; font-size: 12px;")
        info_label.setWordWrap(True)
        info_layout.addWidget(info_label)
        layout.addWidget(info_box)

        self.chk_flatten = QCheckBox("Remove editable project data (original.pdf && state.json)")
        self.chk_flatten.setChecked(True)
        if has_redactions:
            self.chk_flatten.setEnabled(False)
        self.chk_flatten.setToolTip(
            "Omits hidden editor attachments so recipients cannot extract the unmodified original PDF "
            "or raw signature PNG."
        )
        layout.addWidget(self.chk_flatten)

        self.chk_subset_fonts = QCheckBox("Optimize embedded fonts (subset unused glyphs)")
        self.chk_subset_fonts.setChecked(True)
        self.chk_subset_fonts.setToolTip("Reduces embedded TrueType font size significantly while keeping text searchable.")
        layout.addWidget(self.chk_subset_fonts)

        self.chk_scrub_metadata = QCheckBox("Strip document metadata (author, creator, timestamps, thumbnails)")
        self.chk_scrub_metadata.setChecked(False)
        self.chk_scrub_metadata.setToolTip(
            "Removes hidden PDF metadata and XMP properties while preserving links, form fields, and text."
        )
        layout.addWidget(self.chk_scrub_metadata)

        self.chk_flatten_forms = QCheckBox("Flatten interactive form fields (make non-editable)")
        self.chk_flatten_forms.setChecked(False)
        self.chk_flatten_forms.setEnabled(bool(has_forms))
        self.chk_flatten_forms.setToolTip(
            "Bakes filled AcroForm fields permanently into static page content so recipients cannot alter them."
        )
        layout.addWidget(self.chk_flatten_forms)

        img_row = QHBoxLayout()
        img_row.setSpacing(10)
        lbl_img = QLabel("Compress images:")
        lbl_img.setStyleSheet("color: #e0e0e0; font-weight: bold;")
        img_row.addWidget(lbl_img)

        self.combo_compression = QComboBox()
        for label, _preset in IMAGE_COMPRESSION_PRESETS:
            self.combo_compression.addItem(label)
        self.combo_compression.setCurrentIndex(0)
        img_row.addWidget(self.combo_compression, 1)
        layout.addLayout(img_row)

        btn_row = QHBoxLayout()
        btn_row.addStretch()

        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(self.btn_cancel)

        self.btn_export = QPushButton("📤 Export PDF...")
        self.btn_export.setObjectName("btnPrimary")
        self.btn_export.setDefault(True)
        self.btn_export.clicked.connect(self.accept)
        btn_row.addWidget(self.btn_export)

        layout.addSpacing(4)
        layout.addLayout(btn_row)

    def get_options(self) -> dict:
        """Return the selected export options."""
        idx = self.combo_compression.currentIndex()
        preset = IMAGE_COMPRESSION_PRESETS[idx][1] if 0 <= idx < len(IMAGE_COMPRESSION_PRESETS) else None
        return {
            "flatten": bool(self.chk_flatten.isChecked()),
            "subset_fonts": bool(self.chk_subset_fonts.isChecked()),
            "scrub_metadata": bool(self.chk_scrub_metadata.isChecked()),
            "flatten_forms": bool(self.chk_flatten_forms.isChecked() and self.chk_flatten_forms.isEnabled()),
            "compress_images": dict(preset) if isinstance(preset, dict) else None,
        }
