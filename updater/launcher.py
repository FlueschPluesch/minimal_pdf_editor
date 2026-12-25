import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Optional

from PyQt6.QtCore import QEventLoop, Qt, QTimer
from PyQt6.QtWidgets import QApplication, QMessageBox

from updater.constants import PREFERRED_WINDOWS_ASSET_NAME, ReleaseInfo, resolve_facade_attr
from updater.github_client import is_safe_github_url
from updater.process_utils import (
    _clear_readonly_if_needed,
    _close_windows_job,
    _create_windows_job_for_process,
    _is_reparse_or_link,
    _rmtree_readonly_safe,
    _terminate_process_tree,
    check_directory_writable,
    get_clean_subprocess_env,
    get_pid_identities_to_wait_for,
    get_update_sessions_base_dir,
    get_updater_base_dir,
    is_safe_update_ack_path,
    is_safe_update_session_dir,
    is_safe_updater_run_dir,
)
from updater.session_store import capture_editor_session

logger = logging.getLogger(__name__)


def validate_updater_manifest(manifest: object, strict_paths: Optional[bool] = None) -> dict:
    """Validate and sanitize an updater manifest before running AutoUpdateWindow / AutoUpdateWorker."""
    if not isinstance(manifest, dict):
        raise ValueError("Update manifest must be a JSON object.")

    sanitized = dict(manifest)
    is_frozen = bool(getattr(sys, "frozen", False))

    # NEVER allow insecure local HTTP or skipping SHA-256 in frozen production executables
    if is_frozen:
        allow_insecure_local = False
        sanitized["allow_insecure_local"] = False
        sanitized.pop("allow_missing_sha256_for_tests", None)
    else:
        raw_allow = sanitized.get("allow_insecure_local", False)
        allow_insecure_local = raw_allow if isinstance(raw_allow, bool) else False
        sanitized["allow_insecure_local"] = allow_insecure_local

    if strict_paths is None:
        strict_paths = is_frozen or not allow_insecure_local

    is_link_fn = resolve_facade_attr("_is_reparse_or_link", _is_reparse_or_link)
    target_exe = sanitized.get("target_exe")
    if not isinstance(target_exe, str) or any(ord(ch) < 32 or ord(ch) == 127 for ch in target_exe):
        raise ValueError("Update manifest is missing a valid 'target_exe' path.")
    target_exe_clean = target_exe.strip()
    if not target_exe_clean:
        raise ValueError("Update manifest is missing a valid 'target_exe' path.")
    slash_norm = target_exe_clean.replace("/", "\\")
    if slash_norm.startswith(("\\\\", "\\??\\")):
        raise ValueError("Update manifest 'target_exe' cannot be a UNC or device path.")
    is_win_drive_abs = bool(re.match(r"^[A-Za-z]:[\\/]", target_exe_clean))
    if not (os.path.isabs(target_exe_clean) or is_win_drive_abs):
        raise ValueError("Update manifest 'target_exe' must be an absolute path.")
    if ":" in (target_exe_clean[2:] if is_win_drive_abs else target_exe_clean):
        raise ValueError("Update manifest 'target_exe' cannot contain alternate data stream syntax (':').")
    if os.path.abspath(target_exe_clean).startswith("\\\\"):
        raise ValueError("Update manifest 'target_exe' cannot be a UNC or device path.")
    if ".." in re.split(r"[\\/]", target_exe_clean):
        raise ValueError("Update manifest 'target_exe' cannot contain parent traversal ('..').")
    if not target_exe_clean.lower().endswith(".exe"):
        raise ValueError("Update manifest 'target_exe' must point to a Windows executable (.exe).")
    if is_link_fn(target_exe_clean):
        raise ValueError("Update manifest 'target_exe' cannot be a symlink or junction.")
    if os.path.isdir(target_exe_clean):
        raise ValueError("Update manifest 'target_exe' cannot be a directory.")
    sanitized["target_exe"] = target_exe_clean

    safe_url_fn = resolve_facade_attr("is_safe_github_url", is_safe_github_url)
    safe_run_dir_fn = resolve_facade_attr("is_safe_updater_run_dir", is_safe_updater_run_dir)
    safe_sess_dir_fn = resolve_facade_attr("is_safe_update_session_dir", is_safe_update_session_dir)
    safe_ack_fn = resolve_facade_attr("is_safe_update_ack_path", is_safe_update_ack_path)

    download_url = sanitized.get("download_url")
    if not isinstance(download_url, str) or not safe_url_fn(
        download_url, allow_insecure_local=allow_insecure_local
    ):
        raise ValueError("Update manifest contains an invalid or disallowed 'download_url'.")

    for path_key in ("ready_file", "ack_file", "updater_dir", "session_dir"):
        val = sanitized.get(path_key)
        if val is None or val == "":
            continue
        if (
            not isinstance(val, str)
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in val)
            or is_link_fn(val)
            or is_link_fn(os.path.abspath(val))
        ):
            raise ValueError(f"Update manifest '{path_key}' is invalid or a symlink/junction.")

    if strict_paths:
        updater_dir = sanitized.get("updater_dir")
        if updater_dir and not safe_run_dir_fn(updater_dir):
            raise ValueError(f"Disallowed updater staging directory: {updater_dir}")
        session_dir = sanitized.get("session_dir")
        if session_dir and not safe_sess_dir_fn(session_dir):
            raise ValueError(f"Disallowed update session directory: {session_dir}")
        ack_file = sanitized.get("ack_file")
        if ack_file and not safe_ack_fn(ack_file):
            raise ValueError(f"Disallowed update ack file path: {ack_file}")
        ready_file = sanitized.get("ready_file")
        if ready_file and not safe_ack_fn(ready_file):
            raise ValueError(f"Disallowed updater ready file path: {ready_file}")

    return sanitized


def prepare_and_launch_updater(
    editor,
    release_info: ReleaseInfo,
    current_version: str,
    target_exe: Optional[str] = None,
    updater_source_exe: Optional[str] = None,
    allow_insecure_local: bool = False,
    ready_timeout_seconds: float = 30.0,
) -> bool:
    """Save complete session state, launch standalone updater window, and close main app."""
    if target_exe is None:
        if sys.platform != "win32" or not getattr(sys, "frozen", False):
            QMessageBox.warning(
                editor,
                "Automatic Update Unavailable",
                "Automatic updating is only supported when running the standalone Windows executable (.exe).",
            )
            return False
        target_exe = os.path.abspath(sys.executable)

    target_exe = os.path.abspath(target_exe)
    target_dir = os.path.dirname(target_exe)

    writable_check = resolve_facade_attr("check_directory_writable", check_directory_writable)
    writable, err_reason = writable_check(target_dir)
    if not writable:
        QMessageBox.warning(
            editor,
            "Permission Required",
            f"Cannot automatically update because the application folder is not writable:\n\n"
            f"{target_dir}\n\n"
            f"Details: {err_reason}\n\n"
            f"Please run Minimal PDF Editor as Administrator or download the new release manually from GitHub.",
        )
        return False

    ts = int(time.time())
    pid = os.getpid()

    # Freeze user interaction while capturing session, staging updater exe, and waiting for window
    was_enabled = editor.isEnabled()
    editor.setEnabled(False)
    QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
    QApplication.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)

    def _restore_editor_ui():
        QApplication.restoreOverrideCursor()
        editor.setEnabled(was_enabled)

    # 1. Capture complete editing session in an unpredictable mkdtemp directory
    session_dir = None
    try:
        sessions_root = resolve_facade_attr("get_update_sessions_base_dir", get_update_sessions_base_dir)()
        os.makedirs(sessions_root, exist_ok=True)
        session_dir = tempfile.mkdtemp(prefix=f"session_{ts}_{pid}_", dir=sessions_root)
        capture_fn = resolve_facade_attr("capture_editor_session", capture_editor_session)
        capture_fn(editor, session_dir)
    except Exception as e:
        logger.error("Failed to save session before update", exc_info=True)
        if session_dir:
            _rmtree_readonly_safe(session_dir)
        _restore_editor_ui()
        QMessageBox.critical(
            editor,
            "Update Aborted",
            f"Could not save your current editing state before updating:\n{e}\n\n"
            f"The update was cancelled so your work remains safe.",
        )
        return False

    # 2. Prepare temp updater copy in an unpredictable mkdtemp directory so target_exe is unlocked
    updater_dir = None
    ready_file = None
    job_handle = None
    clear_ro_fn = resolve_facade_attr("_clear_readonly_if_needed", _clear_readonly_if_needed)
    create_job_fn = resolve_facade_attr("_create_windows_job_for_process", _create_windows_job_for_process)
    close_job_fn = resolve_facade_attr("_close_windows_job", _close_windows_job)
    term_tree_fn = resolve_facade_attr("_terminate_process_tree", _terminate_process_tree)

    try:
        updater_root = resolve_facade_attr("get_updater_base_dir", get_updater_base_dir)()
        os.makedirs(updater_root, exist_ok=True)
        updater_dir = tempfile.mkdtemp(prefix=f"run_{ts}_{pid}_", dir=updater_root)

        ready_file = os.path.join(updater_dir, "updater_ready.flag")
        ack_file = os.path.join(updater_dir, "restored_ack.flag")
        manifest_path = os.path.join(updater_dir, "manifest.json")

        src_exe = updater_source_exe or target_exe
        updater_exe = os.path.join(updater_dir, "Minimal_PDF_Editor_Updater.exe")
        shutil.copy2(src_exe, updater_exe)
        clear_ro_fn(updater_exe)

        effective_allow_local = (
            bool(allow_insecure_local) if not getattr(sys, "frozen", False) else False
        )
        manifest = {
            "target_exe": target_exe,
            "download_url": release_info.windows_download_url,
            "asset_name": release_info.windows_asset_name or PREFERRED_WINDOWS_ASSET_NAME,
            "expected_size": release_info.windows_asset_size,
            "expected_sha256": release_info.windows_asset_sha256,
            "current_version": current_version,
            "new_version": release_info.tag_name,
            "release_url": release_info.html_url,
            "pids_to_wait": resolve_facade_attr(
                "get_pid_identities_to_wait_for", get_pid_identities_to_wait_for
            )(target_exe),
            "session_dir": session_dir,
            "ready_file": ready_file,
            "ack_file": ack_file,
            "updater_dir": updater_dir,
            "allow_insecure_local": effective_allow_local,
        }
        with open(manifest_path, "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=2)

        clean_env = resolve_facade_attr("get_clean_subprocess_env", get_clean_subprocess_env)()
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
        proc = subprocess.Popen(
            [updater_exe, "--updater", manifest_path],
            env=clean_env,
            cwd=updater_dir,
            close_fds=True,
            creationflags=creationflags,
        )
        job_handle = create_job_fn(proc)
    except Exception as e:
        logger.error("Failed to launch updater process", exc_info=True)
        close_job_fn(job_handle)
        _rmtree_readonly_safe(session_dir)
        if updater_dir:
            _rmtree_readonly_safe(updater_dir)
        _restore_editor_ui()
        QMessageBox.critical(
            editor,
            "Update Failed to Start",
            f"Could not launch the automatic updater:\n{e}",
        )
        return False

    # 3. Wait until the graphical updater window signals it is visible on screen
    ready = False
    deadline = time.monotonic() + ready_timeout_seconds
    try:
        while time.monotonic() < deadline:
            QApplication.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
            if ready_file and os.path.exists(ready_file):
                ready = True
                break
            if proc.poll() is not None:
                break
            time.sleep(0.05)
    finally:
        QApplication.restoreOverrideCursor()

    if not ready:
        logger.error("Updater process exited or timed out before signaling readiness")
        term_tree_fn(proc, job_handle=job_handle)
        close_job_fn(job_handle)
        _rmtree_readonly_safe(session_dir)
        _rmtree_readonly_safe(updater_dir)
        editor.setEnabled(was_enabled)
        QMessageBox.critical(
            editor,
            "Update Failed to Start",
            "The automatic updater window did not start in time. "
            "Your application has been kept open and your work is untouched.",
        )
        return False

    # Detach job handle cleanly without killing the running updater process tree
    close_job_fn(job_handle)

    # 4. Close the main application cleanly so the updater can replace the .exe
    logger.info("Updater is ready; closing main application for update.")
    editor._bypass_unsaved_prompt = True
    editor.close()
    app = QApplication.instance()
    if app is not None:
        QTimer.singleShot(0, app.quit)
    return True
