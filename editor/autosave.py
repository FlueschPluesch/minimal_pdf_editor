"""Lightweight periodic Auto-Save & Crash-Recovery with AES-256 protection for encrypted PDFs."""

from datetime import datetime
import hashlib
import json
import logging
import os
import secrets
import shutil
import sys

import pymupdf as fitz
from PyQt6.QtWidgets import QMessageBox

logger = logging.getLogger(__name__)

_AUTOSAVE_SCHEMA = 1
_STATE_CONTAINER_NAME = "autosave_state.pdf"
_STATE_EMBFILE_KEY = "autosave_state_json"


def get_autosave_dir() -> str:
    """Return the per-user MinimalPDFEditor autosave directory (automatically isolated in tests)."""
    if sys.platform == "win32":
        base_root = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(base_root, "MinimalPDFEditor", "autosave")
    if sys.platform == "darwin":
        home = os.environ.get("HOME") or os.path.expanduser("~")
        return os.path.join(home, "Library", "Application Support", "MinimalPDFEditor", "autosave")
    xdg = os.environ.get("XDG_DATA_HOME") or os.path.join(
        os.environ.get("HOME") or os.path.expanduser("~"), ".local", "share"
    )
    return os.path.join(xdg, "MinimalPDFEditor", "autosave")


def _atomic_write_bytes(path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
        raise


def _write_encrypted_state_container(path: str, state_json: str, password: str) -> None:
    """Store JSON state inside an AES-256 encrypted PDF container so no plaintext touches disk."""
    with fitz.open() as container:
        container.new_page(width=100, height=100)
        container.embfile_add(_STATE_EMBFILE_KEY, state_json.encode("utf-8"), filename="state.json")
        raw = container.tobytes(
            garbage=4,
            deflate=True,
            encryption=fitz.PDF_ENCRYPT_AES_256,
            user_pw=password,
            owner_pw=secrets.token_urlsafe(24),
        )
    _atomic_write_bytes(path, raw)


def _read_encrypted_state_container(path: str, password: str) -> str:
    with fitz.open(path) as container:
        if container.needs_pass and not container.authenticate(password):
            raise ValueError("Invalid password for encrypted autosave state.")
        if _STATE_EMBFILE_KEY not in container.embfile_names():
            raise ValueError("Encrypted autosave state container is corrupted.")
        return container.embfile_get(_STATE_EMBFILE_KEY).decode("utf-8")


def has_autosave_snapshot(autosave_dir: str | None = None) -> bool:
    d = autosave_dir or get_autosave_dir()
    return os.path.isfile(os.path.join(d, "autosave.json"))


def clear_autosave_snapshot(autosave_dir: str | None = None) -> None:
    """Remove all autosave files cleanly."""
    d = autosave_dir or get_autosave_dir()
    if os.path.isdir(d):
        shutil.rmtree(d, ignore_errors=True)


def save_autosave_snapshot(editor, autosave_dir: str | None = None) -> bool:
    """Persist a lightweight crash-recovery snapshot of the current dirty document.

    Deduplicates the PDF blob by SHA-256 and encrypts both PDF and annotation state
    with AES-256 whenever the open PDF is password-protected.
    """
    if getattr(editor, "doc", None) is None or not getattr(editor, "original_pdf_bytes", None):
        return False
    if not getattr(editor, "is_dirty", False):
        return False

    d = autosave_dir or get_autosave_dir()
    os.makedirs(d, exist_ok=True)

    pdf_bytes = editor.original_pdf_bytes
    pdf_pw = getattr(editor, "pdf_password", None)
    enc_method = getattr(editor, "pdf_encryption_method", None) or fitz.PDF_ENCRYPT_AES_256
    enc_perms = getattr(editor, "pdf_permissions", None)
    auth_level = int(getattr(editor, "pdf_auth_level", 0) or 0)
    owner_only = bool(getattr(editor, "pdf_owner_only_encrypted", False))

    try:
        # Compute stable hash of current working PDF bytes for deduplication
        raw_hash = hashlib.sha256(pdf_bytes).hexdigest()
        pdf_filename = f"doc_{raw_hash[:16]}.pdf"
        pdf_path = os.path.join(d, pdf_filename)

        if not os.path.isfile(pdf_path):
            if pdf_pw:
                with fitz.open("pdf", pdf_bytes) as temp_doc:
                    owner_pw = pdf_pw if auth_level >= 4 else secrets.token_urlsafe(24)
                    kw = {
                        "garbage": 4,
                        "deflate": True,
                        "encryption": enc_method,
                        "user_pw": pdf_pw,
                        "owner_pw": owner_pw,
                    }
                    if isinstance(enc_perms, int):
                        kw["permissions"] = enc_perms
                    blob_to_write = temp_doc.tobytes(**kw)
            else:
                blob_to_write = pdf_bytes
            _atomic_write_bytes(pdf_path, blob_to_write)
            # Clean up older doc_*.pdf blobs from earlier edits
            for fname in os.listdir(d):
                if fname.startswith("doc_") and fname.endswith(".pdf") and fname != pdf_filename:
                    try:
                        os.remove(os.path.join(d, fname))
                    except OSError:
                        pass

        items_state_json = editor.get_state()
        manifest = {
            "schema_version": _AUTOSAVE_SCHEMA,
            "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "original_filename": editor.original_filename or "Untitled",
            "current_file_path": getattr(editor, "current_file_path", None),
            "current_pdf_dir": getattr(editor, "current_pdf_dir", None),
            "pdf_file": pdf_filename,
            "pdf_encrypted": bool(pdf_pw),
            "pdf_encryption_method": enc_method if (pdf_pw or owner_only) else None,
            "pdf_permissions": enc_perms if (pdf_pw or owner_only) else None,
            "pdf_auth_level": auth_level if pdf_pw else 0,
            "pdf_owner_only_encrypted": owner_only,
            "pages_modified": bool(getattr(editor, "pages_modified", False)),
            "z_highlight": float(getattr(editor, "z_highlight", 10.0)),
            "z_general": float(getattr(editor, "z_general", 100.0)),
            "z_comment": float(getattr(editor, "z_comment", 1000.0)),
        }

        enc_state_path = os.path.join(d, _STATE_CONTAINER_NAME)
        if pdf_pw:
            _write_encrypted_state_container(enc_state_path, items_state_json, pdf_pw)
            manifest["encrypted_state_file"] = _STATE_CONTAINER_NAME
        else:
            if os.path.isfile(enc_state_path):
                try:
                    os.remove(enc_state_path)
                except OSError:
                    pass
            manifest["items_state_json"] = items_state_json

        manifest_bytes = json.dumps(manifest).encode("utf-8")
        _atomic_write_bytes(os.path.join(d, "autosave.json"), manifest_bytes)
        editor._autosave_owned_by_session = True
        return True
    except Exception:
        logger.error("Auto-save snapshot failed", exc_info=True)
        return False


def read_autosave_metadata(autosave_dir: str | None = None) -> dict | None:
    """Read autosave.json metadata if present and valid; return None otherwise."""
    d = autosave_dir or get_autosave_dir()
    meta_path = os.path.join(d, "autosave.json")
    if not os.path.isfile(meta_path):
        return None
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or not data.get("pdf_file"):
            return None
        pdf_file = os.path.basename(str(data["pdf_file"]))
        if not os.path.isfile(os.path.join(d, pdf_file)):
            return None
        return data
    except Exception:
        return None


def restore_autosave_snapshot(editor, autosave_dir: str | None = None) -> bool:
    """Restore an autosaved crash-recovery session into editor and mark it dirty."""
    d = autosave_dir or get_autosave_dir()
    data = read_autosave_metadata(d)
    if data is None:
        return False

    pdf_path = os.path.join(d, os.path.basename(str(data["pdf_file"])))
    new_doc = None
    try:
        with open(pdf_path, "rb") as f:
            raw_pdf = f.read()

        temp_doc = fitz.open("pdf", raw_pdf)
        restored_pw = None
        restored_auth_level = 0
        if temp_doc.needs_pass:
            label = str(data.get("original_filename") or "Recovered PDF")
            if not editor._authenticate_pdf_doc(temp_doc, filepath=label, title="Unlock Recovered PDF"):
                temp_doc.close()
                return False
            restored_pw = getattr(editor, "_last_auth_password", None)
            restored_auth_level = int(getattr(editor, "_last_auth_level", 2) or 2)
            working_bytes = temp_doc.tobytes()
            temp_doc.close()
            new_doc = fitz.open("pdf", working_bytes)
        else:
            working_bytes = raw_pdf
            new_doc = temp_doc

        if data.get("encrypted_state_file"):
            if not restored_pw:
                raise ValueError("Missing password for encrypted autosave state.")
            state_path = os.path.join(d, os.path.basename(str(data["encrypted_state_file"])))
            items_state_json = _read_encrypted_state_container(state_path, restored_pw)
        else:
            items_state_json = str(data.get("items_state_json") or '{"items": []}')

        editor._close_doc()
        editor.original_pdf_bytes = working_bytes
        editor.original_filename = data.get("original_filename") or "Recovered"
        editor.current_file_path = data.get("current_file_path")
        editor.last_saved_path = None
        editor.current_pdf_dir = data.get("current_pdf_dir")
        editor.pages_modified = bool(data.get("pages_modified", False))
        editor.pdf_password = restored_pw
        editor.pdf_encryption_method = data.get("pdf_encryption_method")
        editor.pdf_permissions = data.get("pdf_permissions")
        editor.pdf_auth_level = restored_auth_level if restored_pw else 0
        editor.pdf_owner_only_encrypted = bool(data.get("pdf_owner_only_encrypted", False))
        editor.pdf_security_modified = False
        editor.doc = new_doc
        new_doc = None

        editor._reset_history_for_new_document()
        editor.load_pdf(refresh_search=False)
        editor.z_highlight = float(data.get("z_highlight", 10.0))
        editor.z_general = float(data.get("z_general", 100.0))
        editor.z_comment = float(data.get("z_comment", 1000.0))
        editor.restore_state(items_state_json)

        # Mark recovered session dirty so user is reminded to Save
        editor._next_revision = 1
        editor._current_revision = 1
        editor._saved_revision = 0
        editor._autosave_owned_by_session = True
        editor._sync_dirty_state()
        return True
    except Exception as e:
        logger.error(f"Failed restoring autosave snapshot: {e}", exc_info=True)
        if new_doc is not None:
            try:
                new_doc.close()
            except Exception:
                pass
        QMessageBox.warning(editor, "Recovery Failed", f"Could not recover the autosaved session:\n\n{e}")
        return False
