"""PDF Embedded Attachments Manager (view, extract, add, and remove foreign attachments like ZUGFeRD XML)."""

import os

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from editor.export_dialog import format_file_size

INTERNAL_EMBFILE_NAMES = {"original_pdf", "editor_state"}

_DIALOG_STYLE = """
    QDialog { background-color: #1e1e1e; color: #d4d4d4; }
    QLabel { color: #cccccc; font-size: 13px; }
    QListWidget {
        background-color: #252526; border: 1px solid #3e3e42; border-radius: 6px;
        color: #e0e0e0; font-size: 13px; padding: 4px;
    }
    QListWidget::item { padding: 7px 8px; border-radius: 4px; }
    QListWidget::item:selected { background-color: #094771; color: #ffffff; }
    QPushButton {
        background-color: #333333; border: 1px solid #3e3e42; border-radius: 5px;
        padding: 6px 12px; font-size: 12px; font-weight: bold; color: #cccccc;
    }
    QPushButton:hover { background-color: #3e3e42; color: #ffffff; }
    QPushButton:disabled { background-color: #2a2a2a; color: #666666; }
    QPushButton#btnPrimary { background-color: #007acc; border-color: #0099ff; color: #ffffff; }
    QPushButton#btnPrimary:hover { background-color: #168ad8; }
    QPushButton#btnDanger { background-color: #4a2323; border-color: #8c3b3b; color: #ffb3b3; }
    QPushButton#btnDanger:hover { background-color: #6b2d2d; color: #ffffff; }
"""


def list_foreign_attachments(doc) -> list[dict]:
    """Return metadata dicts for all non-internal embedded files inside a PyMuPDF document."""
    if doc is None:
        return []
    result = []
    try:
        names = list(doc.embfile_names() or [])
    except Exception:
        return []
    for name in names:
        if name in INTERNAL_EMBFILE_NAMES:
            continue
        try:
            info = doc.embfile_info(name) or {}
            fname = str(info.get("filename") or name)
            size = int(info.get("size") or 0)
            desc = str(info.get("desc") or "")
            result.append({"name": name, "filename": fname, "size": size, "desc": desc})
        except Exception:
            result.append({"name": name, "filename": str(name), "size": 0, "desc": ""})
    return result


class AttachmentsDialog(QDialog):
    """Inspect, extract, attach, and delete foreign embedded files (e.g. ZUGFeRD / Factur-X XML)."""

    def __init__(self, editor):
        super().__init__(editor)
        self.editor = editor
        self.setWindowTitle("PDF Embedded Attachments")
        self.setMinimumSize(520, 380)
        self.setStyleSheet(_DIALOG_STYLE)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        title = QLabel("📎 Embedded PDF Attachments")
        title.setStyleSheet("font-size: 16px; font-weight: bold; color: #ffffff;")
        layout.addWidget(title)

        sub = QLabel(
            "View, extract, add, or remove embedded document attachments (e.g. ZUGFeRD / Factur-X XML invoices)."
        )
        sub.setWordWrap(True)
        sub.setStyleSheet("color: #aaaaaa; font-size: 12px;")
        layout.addWidget(sub)

        self.list_widget = QListWidget(self)
        self.list_widget.currentRowChanged.connect(self._update_buttons)
        self.list_widget.itemDoubleClicked.connect(lambda _it: self._on_save_selected())
        layout.addWidget(self.list_widget, 1)

        self.lbl_empty = QLabel("This PDF contains no embedded attachments.")
        self.lbl_empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_empty.setStyleSheet("color: #888888; font-size: 12px;")
        layout.addWidget(self.lbl_empty)

        btn_row = QHBoxLayout()
        self.btn_add = QPushButton("➕ Add File...")
        self.btn_add.setObjectName("btnPrimary")
        self.btn_add.clicked.connect(self._on_add_file)
        btn_row.addWidget(self.btn_add)

        self.btn_save = QPushButton("💾 Save As...")
        self.btn_save.clicked.connect(self._on_save_selected)
        btn_row.addWidget(self.btn_save)

        self.btn_remove = QPushButton("🗑️ Remove")
        self.btn_remove.setObjectName("btnDanger")
        self.btn_remove.clicked.connect(self._on_remove_selected)
        btn_row.addWidget(self.btn_remove)

        btn_row.addStretch()
        btn_close = QPushButton("Close")
        btn_close.clicked.connect(self.accept)
        btn_row.addWidget(btn_close)
        layout.addLayout(btn_row)

        self.refresh_list()

    def refresh_list(self):
        self.list_widget.clear()
        entries = list_foreign_attachments(getattr(self.editor, "doc", None))
        for entry in entries:
            size_txt = format_file_size(entry["size"])
            label = f"📄 {entry['filename']}   ({size_txt})"
            if entry["desc"]:
                label += f" — {entry['desc']}"
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, entry)
            self.list_widget.addItem(item)
        self.lbl_empty.setVisible(len(entries) == 0)
        if entries:
            self.list_widget.setCurrentRow(0)
        self._update_buttons()

    def _selected_entry(self) -> dict | None:
        item = self.list_widget.currentItem()
        if item is None:
            return None
        data = item.data(Qt.ItemDataRole.UserRole)
        return data if isinstance(data, dict) else None

    def _update_buttons(self):
        has_sel = self._selected_entry() is not None
        self.btn_save.setEnabled(has_sel)
        self.btn_remove.setEnabled(has_sel)

    def _on_save_selected(self):
        entry = self._selected_entry()
        if entry is None or not getattr(self.editor, "doc", None):
            return
        default_dir = self.editor.session_save_dir or self.editor.current_pdf_dir or ""
        init_path = os.path.join(default_dir, entry["filename"]) if default_dir else entry["filename"]
        out_path, _ = QFileDialog.getSaveFileName(self, "Extract Attachment", init_path, "All Files (*.*)")
        if not out_path:
            return
        try:
            raw = self.editor.doc.embfile_get(entry["name"])
            with open(out_path, "wb") as f:
                f.write(raw)
            QMessageBox.information(self, "Attachment Saved", f"Saved attachment to:\n{out_path}")
        except Exception as e:
            QMessageBox.critical(self, "Extraction Error", f"Could not save attachment:\n\n{e}")

    def _on_add_file(self):
        start_dir = self.editor.current_pdf_dir or ""
        file_path, _ = QFileDialog.getOpenFileName(self, "Select File to Attach", start_dir, "All Files (*.*)")
        if not file_path:
            return
        if self.editor.add_pdf_attachment(file_path):
            self.refresh_list()

    def _on_remove_selected(self):
        entry = self._selected_entry()
        if entry is None:
            return
        if self.editor.remove_pdf_attachment(entry["name"]):
            self.refresh_list()
