"""Modular self-updater package for Minimal PDF Editor.

Re-exports the public updater API so `import updater` and `from updater import ...`
continue to work seamlessly across the application and test suite.
"""

import hashlib
import os
import shutil
import subprocess
import time
import urllib
import urllib.request

from PyQt6.QtWidgets import QDialog

from updater.auto_update_window import AutoUpdateWindow, run_updater_mode
from updater.auto_update_worker import AutoUpdateWorker, StepRowWidget
from updater.check_dialog import UpdateCheckDialog, UpdateCheckWorker
from updater.constants import (
    ALLOWED_GITHUB_HOSTS,
    DEFAULT_APP_VERSION,
    DIALOG_DARK_STYLESHEET,
    GITHUB_CDN_HOSTS,
    GITHUB_LATEST_RELEASE_API,
    GITHUB_RELEASES_URL,
    GITHUB_REPO_NAME,
    GITHUB_REPO_OWNER,
    GITHUB_REPO_URL,
    MAX_API_RESPONSE_BYTES,
    MAX_CHECKSUM_RESPONSE_BYTES,
    MAX_DOWNLOAD_BYTES,
    PREFERRED_WINDOWS_ASSET_NAME,
    ReleaseInfo,
    UpdateCancelledError,
    UpdateCheckError,
    UpdateStepError,
    _app_quit_hooked,
    _detached_threads,
    _ensure_app_quit_cleanup,
    _load_default_app_version,
    _wait_for_detached_threads,
    register_facade_defaults,
)
from updater.download_replace import (
    _safe_remove,
    download_file_with_progress,
    replace_executable_safely,
    validate_windows_pe_executable,
)
from updater.github_client import (
    _SafeRedirectHandler,
    _fetch_companion_sha256,
    _find_companion_checksum_url,
    _parse_sha256_text,
    compare_versions,
    fetch_latest_release,
    format_bytes,
    is_safe_github_url,
    open_url_in_browser,
    parse_version,
    select_windows_exe_asset,
)
from updater.launcher import prepare_and_launch_updater, validate_updater_manifest
from updater.process_utils import (
    _clear_readonly_if_needed,
    _close_windows_job,
    _create_windows_job_for_process,
    _is_direct_safe_child_dir,
    _is_path_inside_dir,
    _is_reparse_or_link,
    _is_tracked_process_still_alive,
    _terminate_process_tree,
    check_directory_writable,
    cleanup_stale_update_sessions,
    cleanup_stale_updater_dirs,
    get_app_local_data_dir,
    get_clean_subprocess_env,
    get_pid_identities_to_wait_for,
    get_pids_to_wait_for,
    get_process_creation_time,
    get_process_image_path,
    get_update_sessions_base_dir,
    get_updater_base_dir,
    is_file_writable_unlocked,
    is_process_alive,
    is_safe_update_ack_path,
    is_safe_update_session_dir,
    is_safe_updater_run_dir,
    launch_updated_app,
    wait_for_pids_to_exit,
)
from updater.session_store import (
    _deserialize_history_stack,
    _load_verified_pdf_blob,
    _serialize_history_stack,
    _store_pdf_blob,
    capture_editor_session,
    restore_editor_session,
)

__all__ = [
    "ALLOWED_GITHUB_HOSTS",
    "AutoUpdateWindow",
    "AutoUpdateWorker",
    "DEFAULT_APP_VERSION",
    "DIALOG_DARK_STYLESHEET",
    "GITHUB_CDN_HOSTS",
    "GITHUB_LATEST_RELEASE_API",
    "GITHUB_RELEASES_URL",
    "GITHUB_REPO_NAME",
    "GITHUB_REPO_OWNER",
    "GITHUB_REPO_URL",
    "MAX_API_RESPONSE_BYTES",
    "MAX_CHECKSUM_RESPONSE_BYTES",
    "MAX_DOWNLOAD_BYTES",
    "PREFERRED_WINDOWS_ASSET_NAME",
    "ReleaseInfo",
    "StepRowWidget",
    "UpdateCancelledError",
    "UpdateCheckDialog",
    "UpdateCheckError",
    "UpdateCheckWorker",
    "UpdateStepError",
    "capture_editor_session",
    "check_directory_writable",
    "cleanup_stale_update_sessions",
    "cleanup_stale_updater_dirs",
    "compare_versions",
    "download_file_with_progress",
    "fetch_latest_release",
    "format_bytes",
    "get_app_local_data_dir",
    "get_clean_subprocess_env",
    "get_pid_identities_to_wait_for",
    "get_pids_to_wait_for",
    "get_process_creation_time",
    "get_process_image_path",
    "get_update_sessions_base_dir",
    "get_updater_base_dir",
    "is_file_writable_unlocked",
    "is_process_alive",
    "is_safe_github_url",
    "is_safe_update_ack_path",
    "is_safe_update_session_dir",
    "is_safe_updater_run_dir",
    "launch_updated_app",
    "open_url_in_browser",
    "parse_version",
    "prepare_and_launch_updater",
    "replace_executable_safely",
    "restore_editor_session",
    "run_updater_mode",
    "select_windows_exe_asset",
    "validate_updater_manifest",
    "validate_windows_pe_executable",
    "wait_for_pids_to_exit",
]

register_facade_defaults({name: globals()[name] for name in __all__ if name in globals()})
register_facade_defaults(
    {
        "_fetch_companion_sha256": _fetch_companion_sha256,
        "_find_companion_checksum_url": _find_companion_checksum_url,
        "_SafeRedirectHandler": _SafeRedirectHandler,
        "_clear_readonly_if_needed": _clear_readonly_if_needed,
        "_create_windows_job_for_process": _create_windows_job_for_process,
        "_close_windows_job": _close_windows_job,
        "_terminate_process_tree": _terminate_process_tree,
        "_is_reparse_or_link": _is_reparse_or_link,
        "_is_tracked_process_still_alive": _is_tracked_process_still_alive,
        "_safe_remove": _safe_remove,
    }
)
