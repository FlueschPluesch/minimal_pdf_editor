"""PDF Document Properties & Metadata editor dialog."""

from PyQt6.QtWidgets import (
    QDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
)

from editor.export_dialog import format_file_size

_METADATA_FIELDS = [
    ("title", "Title:"),
    ("author", "Author:"),
    ("subject", "Subject:"),
    ("keywords", "Keywords:"),
    ("creator", "Creator:"),
    ("producer", "Producer:"),
]

_DIALOG_STYLE = """
    QDialog { background-color: #1e1e1e; color: #d4d4d4; }
    QLabel { color: #cccccc; font-size: 13px; }
    QFrame#summaryBox {
        background-color: #252526; border: 1px solid #3e3e42; border-radius: 6px;
    }
    QLineEdit {
        background-color: #333333; border: 1px solid #3e3e42; border-radius: 5px;
        padding: 5px 8px; color: #ffffff; font-size: 13px;
    }
    QLineEdit:focus { border: 1px solid #007acc; }
    QPushButton {
        background-color: #333333; border: 1px solid #3e3e42; border-radius: 5px;
        padding: 6px 14px; font-size: 12px; font-weight: bold; color: #cccccc;
    }
    QPushButton:hover { background-color: #3e3e42; color: #ffffff; }
    QPushButton#btnPrimary { background-color: #007acc; border-color: #0099ff; color: #ffffff; }
    QPushButton#btnPrimary:hover { background-color: #168ad8; }
    QPushButton#btnDanger { background-color: #4a2323; border-color: #8c3b3b; color: #ffb3b3; }
    QPushButton#btnDanger:hover { background-color: #6b2d2d; color: #ffffff; }
"""


class DocumentMetadataDialog(QDialog):
    """View document properties and edit or clear PDF metadata fields."""

    def __init__(
        self,
        parent=None,
        *,
        metadata: dict | None = None,
        page_count: int = 0,
        byte_size: int = 0,
        encryption_label: str = "None",
    ):
        super().__init__(parent)
        self.setWindowTitle("Document Properties & Metadata")
        self.setMinimumWidth(470)
        self.setStyleSheet(_DIALOG_STYLE)
        meta = dict(metadata or {})
        self._fields: dict[str, QLineEdit] = {}
        self._cleared_all = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)

        title = QLabel("🏷️ Document Properties & Metadata")
        title.setStyleSheet("font-size: 16px; font-weight: bold; color: #ffffff;")
        layout.addWidget(title)

        summary = QFrame()
        summary.setObjectName("summaryBox")
        sum_lay = QVBoxLayout(summary)
        sum_lay.setContentsMargins(12, 9, 12, 9)
        fmt = meta.get("format") or "PDF"
        sum_lbl = QLabel(
            f"Format: {fmt}   •   Pages: {page_count}   •   "
            f"Size: {format_file_size(byte_size)}   •   Encryption: {encryption_label}"
        )
        sum_lbl.setWordWrap(True)
        sum_lbl.setStyleSheet("color: #b8b8b8; font-size: 12px;")
        sum_lay.addWidget(sum_lbl)
        layout.addWidget(summary)

        form = QFormLayout()
        form.setSpacing(8)
        for key, label in _METADATA_FIELDS:
            le = QLineEdit(str(meta.get(key) or ""))
            self._fields[key] = le
            form.addRow(label, le)
        layout.addLayout(form)

        btn_row = QHBoxLayout()
        self.btn_clear_all = QPushButton("🧹 Clear All")
        self.btn_clear_all.setObjectName("btnDanger")
        self.btn_clear_all.setToolTip("Erase all metadata fields including timestamps")
        self.btn_clear_all.clicked.connect(self._on_clear_all)
        btn_row.addWidget(self.btn_clear_all)

        btn_row.addStretch()

        btn_cancel = QPushButton("Cancel")
        btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(btn_cancel)

        self.btn_save = QPushButton("Apply Metadata")
        self.btn_save.setObjectName("btnPrimary")
        self.btn_save.setDefault(True)
        self.btn_save.clicked.connect(self.accept)
        btn_row.addWidget(self.btn_save)
        layout.addLayout(btn_row)

    def _on_clear_all(self):
        self._cleared_all = True
        for le in self._fields.values():
            le.clear()

    def get_metadata(self) -> dict:
        result = {key: le.text().strip() for key, le in self._fields.items()}
        if self._cleared_all:
            result["creationDate"] = ""
            result["modDate"] = ""
        return result
