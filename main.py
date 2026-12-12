"""Entry point and public facade for Minimal PDF Editor."""

import os
import platform
import shutil
import sys

try:
    import winreg
except ImportError:
    winreg = None

_DLL_DIR_HANDLES = []


def _ensure_bundled_windows_dlls():
    """Ensure bundled MSVC++ runtime DLLs are registered and preloaded before PyMuPDF/Qt load."""
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return
    meipass = getattr(sys, "_MEIPASS", None)
    if not meipass:
        return

    qt_bin_dir = os.path.join(meipass, "PyQt6", "Qt6", "bin")
    search_dirs = [d for d in (qt_bin_dir, meipass) if os.path.isdir(d)]

    add_dll_dir = getattr(os, "add_dll_directory", None)
    if add_dll_dir is not None:
        for d in search_dirs:
            try:
                _DLL_DIR_HANDLES.append(add_dll_dir(d))
            except OSError:
                pass

    import ctypes

    for dll_name in ("msvcp140.dll", "msvcp140_1.dll", "msvcp140_2.dll"):
        for d in search_dirs:
            dll_path = os.path.join(d, dll_name)
            if os.path.isfile(dll_path):
                try:
                    ctypes.WinDLL(dll_path)
                except OSError:
                    pass
                break


_ensure_bundled_windows_dlls()

import logging

from PyQt6.QtWidgets import QApplication, QFileDialog, QInputDialog, QMenu

from editor import (
    CommentBoxItem,
    DPI,
    DarkFusionProxyStyle,
    FloatingMenu,
    HighlightItem,
    IS_UPDATER_MODE,
    LOG_PATH,
    MAX_SEARCH_MATCHES,
    MAX_VIEW_ZOOM,
    MIN_VIEW_ZOOM,
    MovablePixmapItem,
    MovableTextItem,
    PDFEditor,
    PDFGraphicsView,
    PDF_ZOOM,
    SearchHighlightItem,
    SearchLineEdit,
    _escape_desktop_exec_arg,
    _strip_outer_double_quotes,
    apply_dark_app_style,
    configure_logging,
    create_arrow_icon,
    get_preferred_app_icon_path,
    get_safe_log_path,
    global_exception_handler,
    load_app_icon,
    parse_startup_args,
    resolve_startup_pdf_path,
    resource_path,
    schedule_updater_cleanup,
    set_windows_app_user_model_id,
)
from editor.pdf_fonts import (
    _ensure_page_font,
    _find_font_file,
    _get_system_font_dirs,
    _load_cached_fitz_font,
    _measure_unicode_text_length,
    _normalize_page_for_export,
    _pick_font_for_char,
    _resolve_unicode_font_chain,
    _write_unicode_line,
)
from updater import (
    DEFAULT_APP_VERSION,
    UpdateCheckDialog,
    cleanup_stale_updater_dirs,
    is_safe_update_ack_path,
    is_safe_update_session_dir,
    is_safe_updater_run_dir,
    prepare_and_launch_updater,
    restore_editor_session,
    run_updater_mode,
)

logger = logging.getLogger(__name__)


def main() -> int:
    startup_args = parse_startup_args(sys.argv)
    configure_logging(
        get_safe_log_path("updater_log.txt" if startup_args["mode"] == "updater" else "log.txt")
    )

    if startup_args["mode"] == "updater":
        set_windows_app_user_model_id("FlueschPluesch.MinimalPDFEditor.Updater")
        return run_updater_mode(
            startup_args["manifest_path"],
            icon_path=get_preferred_app_icon_path(),
        )

    cleanup_stale_updater_dirs()

    set_windows_app_user_model_id("FlueschPluesch.MinimalPDFEditor")
    app = QApplication(sys.argv)
    apply_dark_app_style(app)
    app.setOrganizationName("MinimalPDFEditor")
    app.setApplicationName("MinimalPDFEditor")
    app.setWindowIcon(load_app_icon())
    window = PDFEditor(skip_first_run=bool(startup_args["restore_session"]))
    window.showMaximized()

    if startup_args["restore_session"]:
        app.processEvents()
        session_dir = startup_args["restore_session"]
        restored = False
        if is_safe_update_session_dir(session_dir):
            restored = restore_editor_session(window, session_dir)
        else:
            logger.warning(f"Rejected unsafe --restore-session path: {session_dir}")
        app.processEvents()
        ack_path = startup_args["update_ack"]
        if ack_path:
            if is_safe_update_ack_path(ack_path):
                try:
                    ack_tmp = ack_path + ".tmp"
                    with open(ack_tmp, "w", encoding="utf-8") as ack_f:
                        ack_f.write("restored" if restored else "failed")
                    os.replace(ack_tmp, ack_path)
                except OSError as e:
                    logger.error(f"Could not write update ack file: {e}")
            else:
                logger.warning(f"Rejected unsafe --update-ack path: {ack_path}")
        if restored and is_safe_update_session_dir(session_dir):
            shutil.rmtree(session_dir, ignore_errors=True)
    elif startup_args["positional"]:
        file_path = resolve_startup_pdf_path(startup_args["positional"])
        if file_path:
            logger.info(f"Startup argument path: {file_path}")
            window.open_pdf_file(file_path)
        else:
            logger.warning(f"Startup file path not found or invalid: {startup_args['positional']}")

    if startup_args["cleanup_updater"]:
        schedule_updater_cleanup(startup_args["cleanup_updater"], parent=window)

    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
