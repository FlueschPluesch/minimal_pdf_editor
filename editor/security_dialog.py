"""PDF password protection and permissions dialog (AES-256 encryption)."""

import pymupdf as fitz
from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

_DEFAULT_PERMISSIONS = (
    fitz.PDF_PERM_PRINT
    | fitz.PDF_PERM_COPY
    | fitz.PDF_PERM_ANNOTATE
    | fitz.PDF_PERM_FORM
    | fitz.PDF_PERM_MODIFY
    | fitz.PDF_PERM_ACCESSIBILITY
)

_DIALOG_STYLE = """
    QDialog {
        background-color: #1e1e1e;
        color: #d4d4d4;
    }
    QLabel {
        color: #cccccc;
        font-size: 13px;
    }
    QFrame#statusBox {
        background-color: #252526;
        border: 1px solid #3e3e42;
        border-radius: 6px;
    }
    QLineEdit {
        background-color: #333333;
        border: 1px solid #3e3e42;
        border-radius: 6px;
        padding: 6px 10px;
        color: #ffffff;
        font-size: 13px;
    }
    QLineEdit:focus {
        border: 1px solid #007acc;
    }
    QCheckBox {
        color: #e0e0e0;
        font-size: 13px;
        spacing: 8px;
        padding: 2px 0;
    }
    QPushButton {
        background-color: #333333;
        border: 1px solid #3e3e42;
        border-radius: 6px;
        padding: 7px 14px;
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
    QPushButton#btnDanger {
        background-color: #4a2323;
        border-color: #8c3b3b;
        color: #ffb3b3;
    }
    QPushButton#btnDanger:hover {
        background-color: #6b2d2d;
        color: #ffffff;
    }
"""


class PDFSecurityDialog(QDialog):
    """Manage AES-256 user/owner password and permission flags for the active PDF."""

    def __init__(
        self,
        parent=None,
        *,
        has_user_password: bool = False,
        owner_only_encrypted: bool = False,
        current_permissions: int | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("PDF Password & Permissions")
        self.setMinimumWidth(460)
        self.setStyleSheet(_DIALOG_STYLE)
        self._result_config = None
        self._currently_protected = bool(has_user_password or owner_only_encrypted)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)

        title = QLabel("🔒 PDF Security (AES-256)")
        title.setStyleSheet("font-size: 16px; font-weight: bold; color: #ffffff;")
        layout.addWidget(title)

        status_box = QFrame()
        status_box.setObjectName("statusBox")
        status_layout = QVBoxLayout(status_box)
        status_layout.setContentsMargins(12, 10, 12, 10)
        if has_user_password:
            status_text = "Current status: Password-protected (requires password to open)."
        elif owner_only_encrypted:
            status_text = "Current status: Permission-restricted (opens without password, owner lock active)."
        else:
            status_text = "Current status: Unprotected (no password set)."
        self.lbl_status = QLabel(status_text)
        self.lbl_status.setWordWrap(True)
        self.lbl_status.setStyleSheet("color: #c8c8c8; font-size: 12px;")
        status_layout.addWidget(self.lbl_status)
        layout.addWidget(status_box)

        lbl_pw = QLabel("Password to open PDF (leave blank for permission-only lock):")
        layout.addWidget(lbl_pw)
        self.edit_user_pw = QLineEdit()
        self.edit_user_pw.setEchoMode(QLineEdit.EchoMode.Password)
        self.edit_user_pw.setPlaceholderText("Enter open password...")
        layout.addWidget(self.edit_user_pw)

        lbl_confirm = QLabel("Confirm open password:")
        layout.addWidget(lbl_confirm)
        self.edit_confirm_pw = QLineEdit()
        self.edit_confirm_pw.setEchoMode(QLineEdit.EchoMode.Password)
        self.edit_confirm_pw.setPlaceholderText("Re-enter open password...")
        layout.addWidget(self.edit_confirm_pw)

        self.chk_show_pw = QCheckBox("Show password")
        self.chk_show_pw.toggled.connect(self._toggle_password_visibility)
        layout.addWidget(self.chk_show_pw)

        lbl_perms = QLabel("Permissions for recipients:")
        lbl_perms.setStyleSheet("color: #ffffff; font-weight: bold; margin-top: 4px;")
        layout.addWidget(lbl_perms)

        perms = _DEFAULT_PERMISSIONS if current_permissions is None else int(current_permissions)
        self.chk_allow_print = QCheckBox("Allow printing")
        self.chk_allow_print.setChecked(bool(perms & fitz.PDF_PERM_PRINT))
        layout.addWidget(self.chk_allow_print)

        self.chk_allow_copy = QCheckBox("Allow copying text && images")
        self.chk_allow_copy.setChecked(bool(perms & fitz.PDF_PERM_COPY))
        layout.addWidget(self.chk_allow_copy)

        self.chk_allow_modify = QCheckBox("Allow modifying && adding annotations")
        self.chk_allow_modify.setChecked(bool(perms & (fitz.PDF_PERM_MODIFY | fitz.PDF_PERM_ANNOTATE)))
        layout.addWidget(self.chk_allow_modify)

        note = QLabel("Changes take effect the next time you Save or Export the PDF.")
        note.setStyleSheet("color: #8f8f8f; font-size: 11px;")
        note.setWordWrap(True)
        layout.addWidget(note)

        btn_row = QHBoxLayout()
        if self._currently_protected:
            self.btn_remove = QPushButton("🔓 Remove Protection")
            self.btn_remove.setObjectName("btnDanger")
            self.btn_remove.clicked.connect(self._on_remove)
            btn_row.addWidget(self.btn_remove)

        btn_row.addStretch()

        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(self.btn_cancel)

        self.btn_apply = QPushButton("Apply Protection")
        self.btn_apply.setObjectName("btnPrimary")
        self.btn_apply.setDefault(True)
        self.btn_apply.clicked.connect(self._on_apply)
        btn_row.addWidget(self.btn_apply)

        layout.addSpacing(4)
        layout.addLayout(btn_row)

    def _toggle_password_visibility(self, visible: bool):
        mode = QLineEdit.EchoMode.Normal if visible else QLineEdit.EchoMode.Password
        self.edit_user_pw.setEchoMode(mode)
        self.edit_confirm_pw.setEchoMode(mode)

    def _build_permissions_mask(self) -> int:
        perms = fitz.PDF_PERM_ACCESSIBILITY
        if self.chk_allow_print.isChecked():
            perms |= fitz.PDF_PERM_PRINT
        if self.chk_allow_copy.isChecked():
            perms |= fitz.PDF_PERM_COPY
        if self.chk_allow_modify.isChecked():
            perms |= fitz.PDF_PERM_MODIFY | fitz.PDF_PERM_ANNOTATE | fitz.PDF_PERM_FORM
        return int(perms)

    def _on_remove(self):
        self._result_config = {"action": "remove"}
        self.accept()

    def _on_apply(self):
        pw = self.edit_user_pw.text()
        confirm = self.edit_confirm_pw.text()
        if pw != confirm:
            QMessageBox.warning(self, "Password Mismatch", "The entered passwords do not match.")
            self.edit_confirm_pw.setFocus()
            return

        perms = self._build_permissions_mask()
        all_allowed = (
            self.chk_allow_print.isChecked()
            and self.chk_allow_copy.isChecked()
            and self.chk_allow_modify.isChecked()
        )
        if not pw and all_allowed:
            QMessageBox.warning(
                self,
                "No Protection Selected",
                "Enter an open password or uncheck at least one permission restriction, "
                "or click 'Remove Protection' to unlock the PDF.",
            )
            return

        self._result_config = {
            "action": "set",
            "user_password": pw if pw else None,
            "owner_only": not bool(pw),
            "encryption_method": fitz.PDF_ENCRYPT_AES_256,
            "permissions": perms,
        }
        self.accept()

    def get_result(self) -> dict | None:
        return self._result_config
