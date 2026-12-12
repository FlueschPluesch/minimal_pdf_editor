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

from updater.process_utils import _is_reparse_or_link

logger = logging.getLogger(__name__)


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


def _serialize_history_stack(
    stack: list, pdfs_dir: str, written_hashes: set, id_cache: Optional[dict] = None
) -> list:
    serialized = []
    for entry in stack:
        serialized.append(
            {
                "items_json": entry.get("items_json", "{\"items\": []}"),
                "pdf_hash": _store_pdf_blob(
                    pdfs_dir, entry.get("pdf_bytes"), written_hashes, id_cache=id_cache
                ),
                "z_highlight": entry.get("z_highlight", 10.0),
                "z_general": entry.get("z_general", 100.0),
                "z_comment": entry.get("z_comment", 1000.0),
            }
        )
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
    try:
        if _is_reparse_or_link(pdfs_dir) or _is_reparse_or_link(blob_path):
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


def _deserialize_history_stack(serialized: list, pdfs_dir: str, blob_cache: dict) -> list:
    result = []
    for entry in serialized or []:
        if not isinstance(entry, dict):
            continue
        pdf_hash = entry.get("pdf_hash")
        pdf_bytes = _load_verified_pdf_blob(pdfs_dir, pdf_hash, blob_cache) if pdf_hash else None
        if pdf_bytes is None:
            logger.warning("Dropping corrupted or missing history entry during session restore.")
            continue
        result.append(
            {
                "items_json": entry.get("items_json", "{\"items\": []}"),
                "pdf_bytes": pdf_bytes,
                "z_highlight": float(entry.get("z_highlight", 10.0)),
                "z_general": float(entry.get("z_general", 100.0)),
                "z_comment": float(entry.get("z_comment", 1000.0)),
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

    has_document = bool(editor.doc is not None and editor.original_pdf_bytes is not None)
    original_pdf_hash = (
        _store_pdf_blob(pdfs_dir, editor.original_pdf_bytes, written_hashes, id_cache=id_cache)
        if has_document
        else None
    )

    mark_c = QColor(editor.mark_color)
    hl_c = QColor(editor.highlight_color)

    scroll_x = editor.view.horizontalScrollBar().value() if hasattr(editor, "view") else 0
    scroll_y = editor.view.verticalScrollBar().value() if hasattr(editor, "view") else 0

    payload = {
        "schema_version": 1,
        "has_document": has_document,
        "original_pdf_hash": original_pdf_hash,
        "original_filename": editor.original_filename,
        "current_pdf_dir": editor.current_pdf_dir,
        "session_save_dir": editor.session_save_dir,
        "items_state_json": editor.get_state() if has_document else "{\"items\": []}",
        "z_highlight": float(getattr(editor, "z_highlight", 10.0)),
        "z_general": float(getattr(editor, "z_general", 100.0)),
        "z_comment": float(getattr(editor, "z_comment", 1000.0)),
        "undo_stack": _serialize_history_stack(
            getattr(editor, "undo_stack", []), pdfs_dir, written_hashes, id_cache=id_cache
        ),
        "redo_stack": _serialize_history_stack(
            getattr(editor, "redo_stack", []), pdfs_dir, written_hashes, id_cache=id_cache
        ),
        "view_zoom": float(getattr(editor, "view_zoom", 1.0)),
        "scroll_x": int(scroll_x),
        "scroll_y": int(scroll_y),
        "search_query": editor.search_input.text() if hasattr(editor, "search_input") else "",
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
        "letter_spacing": float(editor.spin_spacing.value()) if hasattr(editor, "spin_spacing") else 0.0,
        "rotation": float(editor.spin_rotation.value()) if hasattr(editor, "spin_rotation") else 0.0,
    }

    session_file = os.path.join(session_dir, "session.json")
    tmp_file = session_file + ".tmp"
    with open(tmp_file, "w", encoding="utf-8") as f:
        json.dump(payload, f)
    os.replace(tmp_file, session_file)
    return session_file


def restore_editor_session(editor, session_dir: str) -> bool:
    """Restore complete open PDF content, edits, undo/redo history, and UI state."""
    session_file = os.path.join(session_dir, "session.json")
    if _is_reparse_or_link(session_dir) or _is_reparse_or_link(session_file):
        logger.error(f"Refused symlink/junction session path: {session_file}")
        return False
    if not os.path.isfile(session_file):
        logger.warning(f"Session file not found: {session_file}")
        return False

    try:
        with open(session_file, "r", encoding="utf-8") as f:
            payload = json.load(f)
        if not isinstance(payload, dict):
            logger.error("Session payload is not a JSON object.")
            return False

        # Restore UI & tool state (blocking signals to avoid mutating history)
        editor.last_scales = dict(payload.get("last_scales") or {})

        mc = payload.get("mark_color")
        if isinstance(mc, list) and len(mc) == 3:
            editor.mark_color = QColor(int(mc[0]), int(mc[1]), int(mc[2]))

        hc = payload.get("highlight_color")
        if isinstance(hc, list) and len(hc) == 3:
            editor.highlight_color = QColor(int(hc[0]), int(hc[1]), int(hc[2]))
            if hasattr(editor, "_update_highlight_color_btn"):
                editor._update_highlight_color_btn()

        editor.shape_filled = bool(payload.get("shape_filled", False))
        if hasattr(editor, "btn_filled"):
            editor.btn_filled.blockSignals(True)
            editor.btn_filled.setChecked(editor.shape_filled)
            editor.btn_filled.setText("🟩 Fill: ON" if editor.shape_filled else "🟩 Fill: OFF")
            editor.btn_filled.blockSignals(False)

        editor.shape_border_width = float(payload.get("shape_border_width", 3.0))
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

        if hasattr(editor, "spin_spacing"):
            editor.spin_spacing.blockSignals(True)
            editor.spin_spacing.setValue(float(payload.get("letter_spacing", 0.0)))
            editor.spin_spacing.blockSignals(False)

        if hasattr(editor, "spin_rotation"):
            editor.spin_rotation.blockSignals(True)
            editor.spin_rotation.setValue(float(payload.get("rotation", 0.0)))
            editor.spin_rotation.blockSignals(False)

        editor.view_zoom = float(payload.get("view_zoom", 1.0))
        editor.apply_zoom()

        pdfs_dir = os.path.join(session_dir, "pdfs")
        blob_cache = {}

        if payload.get("has_document"):
            pdf_hash = payload.get("original_pdf_hash")
            pdf_bytes = _load_verified_pdf_blob(pdfs_dir, pdf_hash, blob_cache)
            if pdf_bytes is None:
                logger.error(f"Session PDF blob missing, invalid, or corrupted: {pdf_hash!r}")
                return False

            items_state_json = payload.get("items_state_json", "{\"items\": []}")
            if not isinstance(items_state_json, str):
                logger.error("Session items_state_json is not a string.")
                return False
            parsed_items = json.loads(items_state_json)
            if not isinstance(parsed_items, dict) or not isinstance(parsed_items.get("items", []), list):
                logger.error("Session items_state_json has invalid schema.")
                return False

            editor.original_pdf_bytes = pdf_bytes
            editor.original_filename = payload.get("original_filename")
            editor.current_pdf_dir = payload.get("current_pdf_dir")
            editor.session_save_dir = payload.get("session_save_dir")

            old_doc = getattr(editor, "doc", None)
            if old_doc is not None:
                try:
                    old_doc.close()
                except Exception:
                    pass
            editor.doc = fitz.open("pdf", editor.original_pdf_bytes)
            editor.load_pdf()

            editor.z_highlight = float(payload.get("z_highlight", 10.0))
            editor.z_general = float(payload.get("z_general", 100.0))
            editor.z_comment = float(payload.get("z_comment", 1000.0))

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
                return False

            editor.undo_stack = _deserialize_history_stack(
                payload.get("undo_stack", []), pdfs_dir, blob_cache
            )
            editor.redo_stack = _deserialize_history_stack(
                payload.get("redo_stack", []), pdfs_dir, blob_cache
            )
            editor.update_undo_redo_buttons()

            search_query = payload.get("search_query", "")
            if search_query and hasattr(editor, "search_input"):
                editor.search_input.blockSignals(True)
                editor.search_input.setText(search_query)
                editor.search_input.blockSignals(False)
                editor.perform_search(search_query)
                saved_idx = int(payload.get("current_search_index", -1))
                if 0 <= saved_idx < len(editor.search_matches):
                    editor.current_search_index = saved_idx
                    editor.update_search_active_match()

            scroll_x = int(payload.get("scroll_x", 0))
            scroll_y = int(payload.get("scroll_y", 0))

            def _apply_scroll():
                try:
                    editor.view.horizontalScrollBar().setValue(scroll_x)
                    editor.view.verticalScrollBar().setValue(scroll_y)
                    editor.on_scroll_changed()
                except RuntimeError:
                    pass

            _apply_scroll()
            QTimer.singleShot(50, _apply_scroll)

        logger.info(f"Restored editor session successfully from {session_dir}")
        return True
    except Exception:
        logger.error("Failed to restore editor session", exc_info=True)
        return False
