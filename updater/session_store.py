import hashlib
import inspect
import json
import logging
import os
import re
from typing import Optional

import pymupdf as fitz
from PyQt6.QtCore import QTimer
from PyQt6.QtGui import QColor, QFont

from updater.constants import resolve_facade_attr
from updater.process_utils import _is_reparse_or_link

logger = logging.getLogger(__name__)


def _detect_pdf_encryption_method(pdf_doc) -> int:
    """Map PyMuPDF document metadata encryption string to a fitz.PDF_ENCRYPT_* constant."""
    enc_str = str((getattr(pdf_doc, "metadata", None) or {}).get("encryption") or "").upper()
    if "AES" in enc_str and "256" in enc_str:
        return fitz.PDF_ENCRYPT_AES_256
    if "AES" in enc_str and "128" in enc_str:
        return fitz.PDF_ENCRYPT_AES_128
    if "RC4" in enc_str and "128" in enc_str:
        return fitz.PDF_ENCRYPT_RC4_128
    if "RC4" in enc_str and "40" in enc_str:
        return fitz.PDF_ENCRYPT_RC4_40
    return fitz.PDF_ENCRYPT_AES_256


def _encrypt_pdf_bytes_if_needed(
    pdf_bytes: Optional[bytes],
    password: Optional[str],
    enc_method: Optional[int],
    enc_perms: Optional[int],
    encrypted_id_cache: Optional[dict] = None,
) -> Optional[bytes]:
    """Re-encrypt in-memory PDF bytes before persisting to session storage when document is protected."""
    if not pdf_bytes or not password:
        return pdf_bytes
    obj_id = id(pdf_bytes)
    if encrypted_id_cache is not None and obj_id in encrypted_id_cache:
        return encrypted_id_cache[obj_id]
    method = enc_method if isinstance(enc_method, int) else fitz.PDF_ENCRYPT_AES_256
    with fitz.open("pdf", pdf_bytes) as doc:
        if doc.needs_pass:
            out_bytes = pdf_bytes
        else:
            save_kwargs = {
                "encryption": method,
                "user_pw": password,
                "owner_pw": password,
            }
            if isinstance(enc_perms, int):
                save_kwargs["permissions"] = enc_perms
            out_bytes = doc.tobytes(**save_kwargs)
    if encrypted_id_cache is not None:
        encrypted_id_cache[obj_id] = out_bytes
    return out_bytes


def _store_pdf_blob(
    pdfs_dir: str,
    pdf_bytes: Optional[bytes],
    written_hashes: set,
    id_cache: Optional[dict] = None,
) -> Optional[str]:
    if not pdf_bytes:
        return None
    obj_id = id(pdf_bytes)
    if id_cache is not None and obj_id in id_cache:
        return id_cache[obj_id]
    digest = hashlib.sha256(pdf_bytes).hexdigest()
    if digest not in written_hashes:
        out_path = os.path.join(pdfs_dir, f"{digest}.pdf")
        tmp_path = out_path + ".tmp"
        with open(tmp_path, "wb") as f:
            f.write(pdf_bytes)
        os.replace(tmp_path, out_path)
        written_hashes.add(digest)
    if id_cache is not None:
        id_cache[obj_id] = digest
    return digest


def _write_protected_state_container(
    session_dir: str,
    protected_state: dict,
    password: str,
) -> tuple:
    """Persist sensitive session JSON (items, history items, search query) inside an AES-256 encrypted PDF container."""
    filename = "session_state.enc.pdf"
    out_path = os.path.join(session_dir, filename)
    tmp_path = out_path + ".tmp"
    state_bytes = json.dumps(protected_state).encode("utf-8")
    with fitz.open() as container:
        container.new_page(width=1, height=1)
        container.embfile_add("protected_state.json", state_bytes, filename="protected_state.json")
        enc_bytes = container.tobytes(
            encryption=fitz.PDF_ENCRYPT_AES_256,
            user_pw=password,
            owner_pw=password,
        )
    digest = hashlib.sha256(enc_bytes).hexdigest()
    with open(tmp_path, "wb") as f:
        f.write(enc_bytes)
    os.replace(tmp_path, out_path)
    return filename, digest


def _load_protected_state_container(
    norm_session_dir: str,
    filename: object,
    expected_sha256: object,
    password: Optional[str],
) -> Optional[dict]:
    """Validate, verify SHA-256, and decrypt session_state.enc.pdf using the authenticated document password."""
    if (
        not isinstance(filename, str)
        or not filename
        or "\x00" in filename
        or "/" in filename
        or "\\" in filename
        or filename in (".", "..")
        or os.path.basename(filename) != filename
    ):
        logger.error(f"Invalid protected_state_file name rejected: {filename!r}")
        return None
    if not isinstance(expected_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        logger.error(f"Invalid protected_state_sha256 rejected: {expected_sha256!r}")
        return None

    enc_path = os.path.join(norm_session_dir, filename)
    is_link_fn = resolve_facade_attr("_is_reparse_or_link", _is_reparse_or_link)
    try:
        if is_link_fn(norm_session_dir) or is_link_fn(enc_path):
            logger.error(f"Refused symlink/junction protected state container: {enc_path}")
            return None
        sess_real = os.path.normcase(os.path.realpath(norm_session_dir))
        enc_real = os.path.normcase(os.path.realpath(enc_path))
        if os.path.dirname(enc_real) != sess_real or not os.path.isfile(enc_path):
            logger.error(f"Protected state container missing or outside session dir: {enc_path}")
            return None
        with open(enc_path, "rb") as f:
            raw = f.read()
        actual_hash = hashlib.sha256(raw).hexdigest()
        if actual_hash != expected_sha256:
            logger.error(
                f"Protected state container integrity mismatch: expected {expected_sha256}, got {actual_hash}"
            )
            return None
        with fitz.open("pdf", raw) as sdoc:
            if sdoc.needs_pass:
                if not password or not sdoc.authenticate(password):
                    logger.error("Could not authenticate protected state container with provided password.")
                    return None
            if "protected_state.json" not in sdoc.embfile_names():
                logger.error("Protected state container missing embedded protected_state.json.")
                return None
            data = json.loads(sdoc.embfile_get("protected_state.json").decode("utf-8"))
            if not isinstance(data, dict):
                logger.error("Protected state container payload is not a JSON object.")
                return None
            return data
    except Exception as e:
        logger.error(f"Could not load protected state container {enc_path}: {e}")
        return None


def _serialize_history_stack(
    stack: list,
    pdfs_dir: str,
    written_hashes: set,
    id_cache: Optional[dict] = None,
    pdf_password: Optional[str] = None,
    pdf_enc_method: Optional[int] = None,
    pdf_perms: Optional[int] = None,
    encrypted_id_cache: Optional[dict] = None,
    omit_items_json: bool = False,
) -> list:
    serialized = []
    for entry in stack:
        raw_bytes = entry.get("pdf_bytes")
        disk_bytes = _encrypt_pdf_bytes_if_needed(
            raw_bytes,
            pdf_password,
            pdf_enc_method,
            pdf_perms,
            encrypted_id_cache=encrypted_id_cache,
        )
        record = {
            "pdf_hash": _store_pdf_blob(
                pdfs_dir, disk_bytes, written_hashes, id_cache=id_cache
            ),
            "z_highlight": entry.get("z_highlight", 10.0),
            "z_general": entry.get("z_general", 100.0),
            "z_comment": entry.get("z_comment", 1000.0),
            "pages_modified": bool(entry.get("pages_modified", False)),
        }
        if not omit_items_json:
            record["items_json"] = entry.get("items_json", "{\"items\": []}")
        serialized.append(record)
    return serialized


def _load_verified_pdf_blob(
    pdfs_dir: str, pdf_hash: object, blob_cache: dict
) -> Optional[bytes]:
    """Validate 64-hex pdf_hash (blocking traversal), read blob, and verify its SHA-256 digest."""
    if not isinstance(pdf_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", pdf_hash):
        logger.error(f"Invalid or unsafe session pdf_hash rejected: {pdf_hash!r}")
        return None
    if pdf_hash in blob_cache:
        return blob_cache[pdf_hash]

    blob_path = os.path.join(pdfs_dir, f"{pdf_hash}.pdf")
    is_link_fn = resolve_facade_attr("_is_reparse_or_link", _is_reparse_or_link)
    try:
        if is_link_fn(pdfs_dir) or is_link_fn(blob_path):
            logger.error(f"Refused symlink/junction session PDF blob: {blob_path}")
            blob_cache[pdf_hash] = None
            return None
        pdfs_real = os.path.normcase(os.path.realpath(pdfs_dir))
        blob_real = os.path.normcase(os.path.realpath(blob_path))
        if os.path.dirname(blob_real) != pdfs_real or not os.path.isfile(blob_path):
            logger.error(f"Session PDF blob missing or outside pdfs dir: {blob_path}")
            blob_cache[pdf_hash] = None
            return None
        with open(blob_path, "rb") as f:
            data = f.read()
        actual_hash = hashlib.sha256(data).hexdigest()
        if actual_hash != pdf_hash:
            logger.error(
                f"Session PDF blob integrity mismatch for {pdf_hash}: got {actual_hash}"
            )
            blob_cache[pdf_hash] = None
            return None
        blob_cache[pdf_hash] = data
        return data
    except OSError as e:
        logger.error(f"Could not read session PDF blob {blob_path}: {e}")
        blob_cache[pdf_hash] = None
        return None


def _decrypt_history_pdf_blob(
    pdf_hash: str,
    pdf_bytes: bytes,
    password: Optional[str],
    decrypted_cache: dict,
) -> Optional[bytes]:
    if pdf_hash in decrypted_cache:
        return decrypted_cache[pdf_hash]
    try:
        with fitz.open("pdf", pdf_bytes) as hdoc:
            if hdoc.needs_pass:
                if not password or not hdoc.authenticate(password):
                    logger.warning("Dropping encrypted history entry that could not be decrypted.")
                    decrypted_cache[pdf_hash] = None
                    return None
                dec_bytes = hdoc.tobytes()
                decrypted_cache[pdf_hash] = dec_bytes
                return dec_bytes
        decrypted_cache[pdf_hash] = pdf_bytes
        return pdf_bytes
    except Exception as e:
        logger.warning(f"Dropping unreadable history PDF blob {pdf_hash}: {e}")
        decrypted_cache[pdf_hash] = None
        return None


def _deserialize_history_stack(
    serialized: list,
    pdfs_dir: str,
    blob_cache: dict,
    password: Optional[str] = None,
    decrypted_cache: Optional[dict] = None,
    override_items_json: Optional[list] = None,
) -> list:
    if not isinstance(serialized, list):
        return []
    dec_cache = decrypted_cache if decrypted_cache is not None else {}
    result = []
    for idx, entry in enumerate(serialized):
        if not isinstance(entry, dict):
            continue
        pdf_hash = entry.get("pdf_hash")
        pdf_bytes = _load_verified_pdf_blob(pdfs_dir, pdf_hash, blob_cache) if pdf_hash else None
        if pdf_bytes is None:
            logger.warning("Dropping corrupted or missing history entry during session restore.")
            continue
        if isinstance(pdf_hash, str):
            pdf_bytes = _decrypt_history_pdf_blob(pdf_hash, pdf_bytes, password, dec_cache)
            if pdf_bytes is None:
                continue
        if override_items_json is not None:
            if idx >= len(override_items_json) or not isinstance(override_items_json[idx], str):
                logger.warning("Dropping history entry missing decrypted items_json during session restore.")
                continue
            items_json_val = override_items_json[idx]
        else:
            items_json_val = entry.get("items_json", "{\"items\": []}")
        result.append(
            {
                "items_json": items_json_val,
                "pdf_bytes": pdf_bytes,
                "z_highlight": float(entry.get("z_highlight", 10.0)),
                "z_general": float(entry.get("z_general", 100.0)),
                "z_comment": float(entry.get("z_comment", 1000.0)),
                "pages_modified": bool(entry.get("pages_modified", False)),
            }
        )
    return result


def capture_editor_session(editor, session_dir: str) -> str:
    """Persist complete open PDF content, edits, undo/redo history, and UI state."""
    os.makedirs(session_dir, exist_ok=True)
    pdfs_dir = os.path.join(session_dir, "pdfs")
    os.makedirs(pdfs_dir, exist_ok=True)
    written_hashes = set()
    id_cache = {}
    encrypted_id_cache = {}

    has_document = bool(editor.doc is not None and editor.original_pdf_bytes is not None)
    pdf_password = getattr(editor, "pdf_password", None) if has_document else None
    if not isinstance(pdf_password, str) or not pdf_password:
        pdf_password = None
    pdf_owner_only_encrypted = (
        bool(getattr(editor, "pdf_owner_only_encrypted", False)) if has_document else False
    )
    raw_auth_level = getattr(editor, "pdf_auth_level", 0) if has_document else 0
    pdf_auth_level = (
        raw_auth_level
        if isinstance(raw_auth_level, int) and not isinstance(raw_auth_level, bool)
        else 0
    )
    raw_enc_method = getattr(editor, "pdf_encryption_method", None) if has_document else None
    pdf_enc_method = (
        raw_enc_method
        if isinstance(raw_enc_method, int) and not isinstance(raw_enc_method, bool)
        else None
    )
    raw_perms = getattr(editor, "pdf_permissions", None) if has_document else None
    pdf_perms = (
        raw_perms
        if isinstance(raw_perms, int) and not isinstance(raw_perms, bool)
        else None
    )
    if pdf_password:
        if pdf_enc_method is None:
            pdf_enc_method = fitz.PDF_ENCRYPT_AES_256
    elif not pdf_owner_only_encrypted:
        pdf_enc_method = None
        pdf_perms = None
        pdf_auth_level = 0

    original_disk_bytes = (
        _encrypt_pdf_bytes_if_needed(
            editor.original_pdf_bytes,
            pdf_password,
            pdf_enc_method,
            pdf_perms,
            encrypted_id_cache=encrypted_id_cache,
        )
        if has_document
        else None
    )
    original_pdf_hash = (
        _store_pdf_blob(pdfs_dir, original_disk_bytes, written_hashes, id_cache=id_cache)
        if has_document
        else None
    )

    mark_c = QColor(editor.mark_color)
    hl_c = QColor(editor.highlight_color)

    scroll_x = editor.view.horizontalScrollBar().value() if hasattr(editor, "view") else 0
    scroll_y = editor.view.verticalScrollBar().value() if hasattr(editor, "view") else 0

    raw_items_state_json = editor.get_state() if has_document else "{\"items\": []}"
    raw_search_query = editor.search_input.text() if hasattr(editor, "search_input") else ""
    raw_undo_stack = list(getattr(editor, "undo_stack", []))
    raw_redo_stack = list(getattr(editor, "redo_stack", []))

    protected_state_file = None
    protected_state_sha256 = None
    encrypt_state = bool(has_document and pdf_password)
    if encrypt_state:
        protected_state_payload = {
            "items_state_json": raw_items_state_json,
            "undo_items_json": [e.get("items_json", "{\"items\": []}") for e in raw_undo_stack],
            "redo_items_json": [e.get("items_json", "{\"items\": []}") for e in raw_redo_stack],
            "search_query": raw_search_query,
        }
        protected_state_file, protected_state_sha256 = _write_protected_state_container(
            session_dir, protected_state_payload, pdf_password
        )

    payload = {
        "schema_version": 1,
        "has_document": has_document,
        "original_pdf_hash": original_pdf_hash,
        "original_filename": editor.original_filename,
        "current_file_path": getattr(editor, "current_file_path", None),
        "last_saved_path": getattr(editor, "last_saved_path", None),
        "is_dirty": bool(getattr(editor, "is_dirty", False)),
        "current_pdf_dir": editor.current_pdf_dir,
        "session_save_dir": editor.session_save_dir,
        "pages_modified": bool(getattr(editor, "pages_modified", False)),
        "pdf_encrypted": bool(pdf_password),
        "pdf_encryption_method": pdf_enc_method if (pdf_password or pdf_owner_only_encrypted) else None,
        "pdf_permissions": pdf_perms if (pdf_password or pdf_owner_only_encrypted) else None,
        "pdf_auth_level": pdf_auth_level if pdf_password else 0,
        "pdf_owner_only_encrypted": pdf_owner_only_encrypted,
        "pdf_security_modified": bool(getattr(editor, "pdf_security_modified", False)) if has_document else False,
        "z_highlight": float(getattr(editor, "z_highlight", 10.0)),
        "z_general": float(getattr(editor, "z_general", 100.0)),
        "z_comment": float(getattr(editor, "z_comment", 1000.0)),
        "undo_stack": _serialize_history_stack(
            raw_undo_stack,
            pdfs_dir,
            written_hashes,
            id_cache=id_cache,
            pdf_password=pdf_password,
            pdf_enc_method=pdf_enc_method,
            pdf_perms=pdf_perms,
            encrypted_id_cache=encrypted_id_cache,
            omit_items_json=encrypt_state,
        ),
        "redo_stack": _serialize_history_stack(
            raw_redo_stack,
            pdfs_dir,
            written_hashes,
            id_cache=id_cache,
            pdf_password=pdf_password,
            pdf_enc_method=pdf_enc_method,
            pdf_perms=pdf_perms,
            encrypted_id_cache=encrypted_id_cache,
            omit_items_json=encrypt_state,
        ),
        "view_zoom": float(getattr(editor, "view_zoom", 1.0)),
        "scroll_x": int(scroll_x),
        "scroll_y": int(scroll_y),
        "current_search_index": int(getattr(editor, "current_search_index", -1)),
        "last_scales": dict(getattr(editor, "last_scales", {})),
        "mark_color": [mark_c.red(), mark_c.green(), mark_c.blue()],
        "highlight_color": [hl_c.red(), hl_c.green(), hl_c.blue()],
        "shape_filled": bool(getattr(editor, "shape_filled", False)),
        "shape_border_width": float(getattr(editor, "shape_border_width", 3.0)),
        "font_family": editor.combo_font.currentText() if hasattr(editor, "combo_font") else "Courier New",
        "font_bold": bool(editor.btn_bold.isChecked()) if hasattr(editor, "btn_bold") else False,
        "font_italic": bool(editor.btn_italic.isChecked()) if hasattr(editor, "btn_italic") else False,
        "font_underline": bool(editor.btn_underline.isChecked()) if hasattr(editor, "btn_underline") else False,
        "font_size": float(editor.spin_font_size.value()) if hasattr(editor, "spin_font_size") else 16.0,
        "text_bg_enabled": bool(getattr(editor, "text_bg_enabled", False)),
        "text_alignment": str(getattr(editor, "text_alignment", "left")),
        "letter_spacing": float(editor.spin_spacing.value()) if hasattr(editor, "spin_spacing") else 0.0,
        "rotation": float(editor.spin_rotation.value()) if hasattr(editor, "spin_rotation") else 0.0,
    }
    if encrypt_state:
        payload["protected_state_file"] = protected_state_file
        payload["protected_state_sha256"] = protected_state_sha256
    else:
        payload["items_state_json"] = raw_items_state_json
        payload["search_query"] = raw_search_query

    session_file = os.path.join(session_dir, "session.json")
    tmp_file = session_file + ".tmp"
    with open(tmp_file, "w", encoding="utf-8") as f:
        json.dump(payload, f)
    os.replace(tmp_file, session_file)
    return session_file


def _cleanup_failed_document_restore(editor, new_doc) -> None:
    if new_doc is not None:
        try:
            new_doc.close()
        except Exception:
            pass
    if getattr(editor, "doc", None) is new_doc:
        editor.doc = None
    editor.original_pdf_bytes = None
    editor.original_filename = None
    if hasattr(editor, "current_file_path"):
        editor.current_file_path = None
    editor.current_pdf_dir = None
    editor.session_save_dir = None
    editor.pages_modified = False
    editor.pdf_password = None
    editor.pdf_encryption_method = None
    if hasattr(editor, "pdf_security_modified"):
        editor.pdf_security_modified = False
    editor.pdf_permissions = None
    editor.pdf_auth_level = 0
    editor.pdf_owner_only_encrypted = False

    for timer_attr in ("_zoom_rerender_timer", "_search_debounce_timer"):
        t = getattr(editor, timer_attr, None)
        if t is not None:
            try:
                t.stop()
            except Exception:
                pass

    if hasattr(editor, "scene") and editor.scene is not None:
        try:
            editor.scene.clear()
        except Exception:
            pass
    if hasattr(editor, "page_rects"):
        editor.page_rects = []
    if hasattr(editor, "pdf_bg_items"):
        editor.pdf_bg_items = []
    if hasattr(editor, "_page_rendered_scales") and isinstance(editor._page_rendered_scales, dict):
        editor._page_rendered_scales.clear()
    if hasattr(editor, "_hires_page_lru") and hasattr(editor._hires_page_lru, "clear"):
        editor._hires_page_lru.clear()

    editor.z_highlight = 10.0
    editor.z_general = 100.0
    editor.z_comment = 1000.0

    if hasattr(editor, "undo_stack"):
        editor.undo_stack = []
    if hasattr(editor, "redo_stack"):
        editor.redo_stack = []
    if hasattr(editor, "update_undo_redo_buttons"):
        try:
            editor.update_undo_redo_buttons()
        except Exception:
            pass

    if hasattr(editor, "search_highlight_items"):
        editor.search_highlight_items = []
    if hasattr(editor, "search_matches"):
        editor.search_matches = []
    if hasattr(editor, "current_search_index"):
        editor.current_search_index = -1
    if hasattr(editor, "_search_truncated"):
        editor._search_truncated = False
    if hasattr(editor, "search_input"):
        try:
            editor.search_input.blockSignals(True)
            editor.search_input.clear()
            editor.search_input.blockSignals(False)
        except Exception:
            pass
    if hasattr(editor, "lbl_search_count"):
        try:
            editor.lbl_search_count.setText("0 / 0")
            editor.lbl_search_count.setStyleSheet(
                "color: #888888; font-weight: bold; margin-left: 4px; margin-right: 4px;"
            )
        except Exception:
            pass
    for btn_attr in ("btn_search_prev", "btn_search_next"):
        btn = getattr(editor, btn_attr, None)
        if btn is not None:
            try:
                btn.setEnabled(False)
            except Exception:
                pass
    if hasattr(editor, "update_page_info"):
        try:
            editor.update_page_info()
        except Exception:
            pass


def restore_editor_session(editor, session_dir: str) -> bool:
    """Restore complete open PDF content, edits, undo/redo history, and UI state."""
    norm_session_dir = os.path.abspath(session_dir) if session_dir else ""
    session_file = os.path.join(norm_session_dir, "session.json")
    is_link_fn = resolve_facade_attr("_is_reparse_or_link", _is_reparse_or_link)
    if is_link_fn(norm_session_dir) or is_link_fn(session_file):
        logger.error(f"Refused symlink/junction session path: {session_file}")
        return False
    if not os.path.isfile(session_file):
        logger.warning(f"Session file not found: {session_file}")
        return False

    new_doc = None
    committed_doc = False
    try:
        with open(session_file, "r", encoding="utf-8") as f:
            payload = json.load(f)
        if not isinstance(payload, dict):
            logger.error("Session payload is not a JSON object.")
            return False

        # Pre-validate scalar UI & scroll/search fields BEFORE mutating live editor state (R2-UPD-06)
        parsed_last_scales = dict(payload.get("last_scales") or {})
        mc = payload.get("mark_color")
        parsed_mark_color = (
            QColor(int(mc[0]), int(mc[1]), int(mc[2]))
            if isinstance(mc, list) and len(mc) == 3
            else None
        )
        hc = payload.get("highlight_color")
        parsed_highlight_color = (
            QColor(int(hc[0]), int(hc[1]), int(hc[2]))
            if isinstance(hc, list) and len(hc) == 3
            else None
        )
        parsed_shape_filled = bool(payload.get("shape_filled", False))
        parsed_shape_border_width = float(payload.get("shape_border_width", 3.0))
        parsed_letter_spacing = float(payload.get("letter_spacing", 0.0))
        parsed_rotation = float(payload.get("rotation", 0.0))
        parsed_view_zoom = float(payload.get("view_zoom", 1.0))
        parsed_z_highlight = float(payload.get("z_highlight", 10.0))
        parsed_z_general = float(payload.get("z_general", 100.0))
        parsed_z_comment = float(payload.get("z_comment", 1000.0))
        parsed_search_idx = int(payload.get("current_search_index", -1))
        parsed_scroll_x = int(payload.get("scroll_x", 0))
        parsed_scroll_y = int(payload.get("scroll_y", 0))

        pdfs_dir = os.path.join(norm_session_dir, "pdfs")
        blob_cache = {}
        decrypted_cache = {}
        has_doc = bool(payload.get("has_document"))

        items_state_json = "{\"items\": []}"
        search_query = payload.get("search_query", "")
        normalized_pdf_bytes = None
        restored_pw = None
        restored_enc_method = None
        restored_enc_perms = None
        restored_auth_level = 0
        restored_owner_only = False
        restored_undo = []
        restored_redo = []

        # Validate, open, and authenticate document BEFORE mutating live editor state
        if has_doc:
            pdf_hash = payload.get("original_pdf_hash")
            pdf_bytes = _load_verified_pdf_blob(pdfs_dir, pdf_hash, blob_cache)
            if pdf_bytes is None:
                logger.error(f"Session PDF blob missing, invalid, or corrupted: {pdf_hash!r}")
                return False

            new_doc = fitz.open("pdf", pdf_bytes)
            if new_doc.needs_pass:
                auth_fn = getattr(editor, "_authenticate_pdf_doc", None)
                if auth_fn is None:
                    new_doc.close()
                    new_doc = None
                    logger.error("Encrypted session PDF cannot be authenticated (missing _authenticate_pdf_doc).")
                    return False
                editor._last_auth_password = None
                editor._last_auth_level = 0
                auth_target = payload.get("current_file_path") or payload.get("original_filename") or ""
                if not auth_fn(new_doc, auth_target):
                    new_doc.close()
                    new_doc = None
                    logger.info("User cancelled password prompt during session restore.")
                    return False
                # Detect encryption method & permissions AFTER authenticate() (metadata is None while locked)
                raw_method = payload.get("pdf_encryption_method")
                detected_method = (
                    raw_method
                    if isinstance(raw_method, int) and not isinstance(raw_method, bool)
                    else _detect_pdf_encryption_method(new_doc)
                )
                raw_perms = payload.get("pdf_permissions")
                detected_perms = (
                    raw_perms
                    if isinstance(raw_perms, int) and not isinstance(raw_perms, bool)
                    else (new_doc.permissions if isinstance(getattr(new_doc, "permissions", None), int) else None)
                )
                raw_auth_level = payload.get("pdf_auth_level")
                if isinstance(raw_auth_level, int) and not isinstance(raw_auth_level, bool) and raw_auth_level > 0:
                    restored_auth_level = raw_auth_level
                else:
                    last_level = getattr(editor, "_last_auth_level", 0)
                    restored_auth_level = (
                        last_level
                        if isinstance(last_level, int) and not isinstance(last_level, bool)
                        else 0
                    )
                restored_pw = getattr(editor, "_last_auth_password", None)
                restored_enc_method = detected_method
                restored_enc_perms = detected_perms
                restored_owner_only = False
                decrypted_bytes = new_doc.tobytes()
                new_doc.close()
                new_doc = fitz.open("pdf", decrypted_bytes)
                normalized_pdf_bytes = decrypted_bytes
                if isinstance(pdf_hash, str):
                    decrypted_cache[pdf_hash] = decrypted_bytes
            else:
                normalized_pdf_bytes = pdf_bytes
                if isinstance(pdf_hash, str):
                    decrypted_cache[pdf_hash] = pdf_bytes
                if "pdf_owner_only_encrypted" in payload:
                    restored_owner_only = bool(payload.get("pdf_owner_only_encrypted"))
                else:
                    restored_owner_only = bool((getattr(new_doc, "metadata", None) or {}).get("encryption"))
                if restored_owner_only:
                    raw_method = payload.get("pdf_encryption_method")
                    restored_enc_method = (
                        raw_method
                        if isinstance(raw_method, int) and not isinstance(raw_method, bool)
                        else _detect_pdf_encryption_method(new_doc)
                    )
                    raw_perms = payload.get("pdf_permissions")
                    restored_enc_perms = (
                        raw_perms
                        if isinstance(raw_perms, int) and not isinstance(raw_perms, bool)
                        else (new_doc.permissions if isinstance(getattr(new_doc, "permissions", None), int) else None)
                    )

            undo_items_override = None
            redo_items_override = None
            protected_state_file = payload.get("protected_state_file")
            if protected_state_file:
                protected_data = _load_protected_state_container(
                    norm_session_dir,
                    protected_state_file,
                    payload.get("protected_state_sha256"),
                    restored_pw,
                )
                if protected_data is None:
                    new_doc.close()
                    new_doc = None
                    return False
                items_state_json = protected_data.get("items_state_json", "{\"items\": []}")
                search_query = protected_data.get("search_query", "")
                raw_u_ov = protected_data.get("undo_items_json")
                raw_r_ov = protected_data.get("redo_items_json")
                if not isinstance(raw_u_ov, list) or not isinstance(raw_r_ov, list):
                    logger.error("Protected state container has invalid history items schema.")
                    new_doc.close()
                    new_doc = None
                    return False
                undo_items_override = raw_u_ov
                redo_items_override = raw_r_ov
            else:
                items_state_json = payload.get("items_state_json", "{\"items\": []}")

            if not isinstance(items_state_json, str):
                logger.error("Session items_state_json is not a string.")
                new_doc.close()
                new_doc = None
                return False
            parsed_items = json.loads(items_state_json)
            if not isinstance(parsed_items, dict) or not isinstance(parsed_items.get("items", []), list):
                logger.error("Session items_state_json has invalid schema.")
                new_doc.close()
                new_doc = None
                return False

            restored_undo = _deserialize_history_stack(
                payload.get("undo_stack", []),
                pdfs_dir,
                blob_cache,
                password=restored_pw,
                decrypted_cache=decrypted_cache,
                override_items_json=undo_items_override,
            )
            restored_redo = _deserialize_history_stack(
                payload.get("redo_stack", []),
                pdfs_dir,
                blob_cache,
                password=restored_pw,
                decrypted_cache=decrypted_cache,
                override_items_json=redo_items_override,
            )

        # Restore UI & tool state (blocking signals to avoid mutating history)
        editor.last_scales = parsed_last_scales

        if parsed_mark_color is not None:
            editor.mark_color = parsed_mark_color

        if parsed_highlight_color is not None:
            editor.highlight_color = parsed_highlight_color
            if hasattr(editor, "_update_highlight_color_btn"):
                editor._update_highlight_color_btn()

        editor.shape_filled = parsed_shape_filled
        if hasattr(editor, "btn_filled"):
            editor.btn_filled.blockSignals(True)
            editor.btn_filled.setChecked(editor.shape_filled)
            editor.btn_filled.setText("🟩 Fill: ON" if editor.shape_filled else "🟩 Fill: OFF")
            editor.btn_filled.blockSignals(False)

        editor.shape_border_width = parsed_shape_border_width
        if hasattr(editor, "spin_border"):
            editor.spin_border.blockSignals(True)
            editor.spin_border.setValue(editor.shape_border_width)
            editor.spin_border.blockSignals(False)

        if hasattr(editor, "combo_font"):
            family = payload.get("font_family", "Courier New")
            idx = editor.combo_font.findText(family)
            if idx >= 0:
                editor.combo_font.blockSignals(True)
                editor.combo_font.setCurrentIndex(idx)
                editor.combo_font.setFont(QFont(family, 11))
                editor.combo_font.blockSignals(False)

        for attr, key in (("btn_bold", "font_bold"), ("btn_italic", "font_italic"), ("btn_underline", "font_underline")):
            if hasattr(editor, attr):
                btn = getattr(editor, attr)
                btn.blockSignals(True)
                btn.setChecked(bool(payload.get(key, False)))
                btn.blockSignals(False)

        if hasattr(editor, "spin_font_size") and "font_size" in payload:
            try:
                editor.spin_font_size.blockSignals(True)
                editor.spin_font_size.setValue(max(6.0, min(144.0, float(payload["font_size"]))))
                editor.spin_font_size.blockSignals(False)
            except (TypeError, ValueError):
                pass

        if "text_bg_enabled" in payload:
            editor.text_bg_enabled = bool(payload["text_bg_enabled"])
            if hasattr(editor, "btn_text_bg"):
                editor.btn_text_bg.blockSignals(True)
                editor.btn_text_bg.setChecked(editor.text_bg_enabled)
                editor.btn_text_bg.blockSignals(False)

        if "text_alignment" in payload and payload["text_alignment"] in ("left", "center", "right"):
            editor.text_alignment = payload["text_alignment"]
            if hasattr(editor, "_sync_text_align_button"):
                editor._sync_text_align_button(editor.text_alignment)

        if hasattr(editor, "spin_spacing"):
            editor.spin_spacing.blockSignals(True)
            editor.spin_spacing.setValue(parsed_letter_spacing)
            editor.spin_spacing.blockSignals(False)

        if hasattr(editor, "spin_rotation"):
            editor.spin_rotation.blockSignals(True)
            editor.spin_rotation.setValue(parsed_rotation)
            editor.spin_rotation.blockSignals(False)

        editor.view_zoom = parsed_view_zoom
        editor.apply_zoom()

        if has_doc:
            old_doc = getattr(editor, "doc", None)
            if old_doc is not None:
                try:
                    old_doc.close()
                except Exception:
                    pass

            editor.original_pdf_bytes = normalized_pdf_bytes
            editor.original_filename = payload.get("original_filename")
            if "current_file_path" in payload:
                editor.current_file_path = payload.get("current_file_path")
            if "last_saved_path" in payload:
                editor.last_saved_path = payload.get("last_saved_path")
            editor.current_pdf_dir = payload.get("current_pdf_dir")
            editor.session_save_dir = payload.get("session_save_dir")
            editor.pages_modified = bool(payload.get("pages_modified", False))
            editor.pdf_password = restored_pw
            editor.pdf_encryption_method = restored_enc_method
            editor.pdf_permissions = restored_enc_perms
            editor.pdf_auth_level = restored_auth_level
            editor.pdf_owner_only_encrypted = restored_owner_only
            editor.pdf_security_modified = bool(payload.get("pdf_security_modified", False))
            editor.doc = new_doc
            committed_doc = True

            editor.load_pdf()

            editor.z_highlight = parsed_z_highlight
            editor.z_general = parsed_z_general
            editor.z_comment = parsed_z_comment

            restore_fn = editor.restore_state
            try:
                sig = inspect.signature(restore_fn)
                supports_raise = "raise_on_error" in sig.parameters
            except (TypeError, ValueError):
                supports_raise = False

            restore_result = (
                restore_fn(items_state_json, raise_on_error=True)
                if supports_raise
                else restore_fn(items_state_json)
            )
            if restore_result is False:
                logger.error("editor.restore_state() reported failure.")
                _cleanup_failed_document_restore(editor, new_doc)
                return False

            editor.undo_stack = restored_undo
            editor.redo_stack = restored_redo
            if payload.get("is_dirty"):
                editor._next_revision = max(int(getattr(editor, "_next_revision", 0)), len(restored_undo) + 1)
                editor._current_revision = editor._next_revision
                editor._saved_revision = -1
            if hasattr(editor, "_sync_dirty_state"):
                editor._sync_dirty_state()
            if hasattr(editor, "_update_mark_color_btn"):
                editor._update_mark_color_btn()
            editor.update_undo_redo_buttons()

            if isinstance(search_query, str) and search_query.strip() and hasattr(editor, "search_input"):
                cleaned_query = search_query.strip()
                editor.search_input.blockSignals(True)
                editor.search_input.setText(cleaned_query)
                editor.search_input.blockSignals(False)
                editor.perform_search(cleaned_query)
                if 0 <= parsed_search_idx < len(editor.search_matches):
                    editor.current_search_index = parsed_search_idx
                    editor.update_search_active_match()

            def _apply_scroll():
                try:
                    editor.view.horizontalScrollBar().setValue(parsed_scroll_x)
                    editor.view.verticalScrollBar().setValue(parsed_scroll_y)
                    editor.on_scroll_changed()
                except RuntimeError:
                    pass

            _apply_scroll()
            QTimer.singleShot(50, _apply_scroll)
        else:
            editor.pdf_password = None
            editor.pdf_encryption_method = None
            editor.pdf_permissions = None
            editor.pdf_auth_level = 0
            editor.pdf_owner_only_encrypted = False
            editor.pdf_security_modified = False
            editor.pages_modified = False

        logger.info(f"Restored editor session successfully from {norm_session_dir}")
        return True
    except Exception:
        logger.error("Failed to restore editor session", exc_info=True)
        if committed_doc:
            _cleanup_failed_document_restore(editor, new_doc)
        elif new_doc is not None:
            try:
                new_doc.close()
            except Exception:
                pass
        return False
