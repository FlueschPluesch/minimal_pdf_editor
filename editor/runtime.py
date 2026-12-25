import logging
from logging.handlers import RotatingFileHandler
import os
import platform
import shutil
import stat
import subprocess
import sys
import tempfile

try:
    import winreg
except ImportError:
    winreg = None

from PyQt6.QtCore import QPointF, QRectF, Qt, QTimer
from PyQt6.QtGui import QColor, QFont, QIcon, QPainter, QPalette, QPen, QPixmap, QPolygonF
from PyQt6.QtWidgets import QApplication, QMessageBox, QProxyStyle, QStyle, QStyleFactory

from editor.constants import PROJECT_ROOT
from updater.process_utils import is_safe_updater_run_dir

logger = logging.getLogger(__name__)
_ORIG_WINREG = winreg
_ORIG_IS_SAFE_UPDATER_RUN_DIR = is_safe_updater_run_dir


def resolve_attr(name: str, local_val, orig_val, facades=("main",)):
    """Resolve a symbol honoring direct submodule patches first, then facade/defining module patches."""
    if local_val is not orig_val:
        return local_val
    for mod_name in facades:
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, name):
            val = getattr(mod, name)
            if val is not orig_val:
                return val
    owner_name = getattr(orig_val, "__module__", None)
    if owner_name and owner_name.startswith(("editor.", "updater.")):
        owner_mod = sys.modules.get(owner_name)
        if owner_mod is not None and hasattr(owner_mod, name):
            val = getattr(owner_mod, name)
            if val is not orig_val:
                return val
    return local_val


def resource_path(relative_path: str) -> str:
    """Get absolute path to resource, works for dev and for PyInstaller."""
    base_path = getattr(sys, "_MEIPASS", PROJECT_ROOT)
    return os.path.join(base_path, relative_path)


def get_safe_log_path(filename: str = "log.txt") -> str:
    candidates = []
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        candidates.append(os.path.join(local_app, "MinimalPDFEditor"))
    elif sys.platform == "darwin":
        home_dir = os.environ.get("HOME") or os.path.expanduser("~")
        candidates.append(os.path.join(home_dir, "Library", "Logs", "MinimalPDFEditor"))
    else:
        xdg_data = os.environ.get("XDG_DATA_HOME") or os.path.join(
            os.environ.get("HOME") or os.path.expanduser("~"), ".local", "share"
        )
        candidates.append(os.path.join(xdg_data, "MinimalPDFEditor"))
    candidates.append(os.path.join(tempfile.gettempdir(), "MinimalPDFEditor"))

    for directory in candidates:
        if not directory:
            continue
        try:
            os.makedirs(directory, exist_ok=True)
            return os.path.join(directory, filename)
        except OSError:
            continue
    return os.path.join(tempfile.gettempdir(), filename)


IS_UPDATER_MODE = len(sys.argv) >= 3 and sys.argv[1] == "--updater"
LOG_PATH = get_safe_log_path("updater_log.txt" if IS_UPDATER_MODE else "log.txt")
_LAST_CONFIGURED_LOG_PATH = LOG_PATH


def get_current_log_path() -> str:
    """Return active log file path, honoring direct runtime patches and `main.LOG_PATH` overrides."""
    if LOG_PATH != _LAST_CONFIGURED_LOG_PATH:
        return LOG_PATH
    for mod_name in ("main", "__main__"):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, "LOG_PATH"):
            mod_val = getattr(mod, "LOG_PATH")
            if mod_val != _LAST_CONFIGURED_LOG_PATH:
                return mod_val
    return LOG_PATH


def global_exception_handler(exc_type, exc_value, exc_traceback):
    logger.error("Uncaught exception", exc_info=(exc_type, exc_value, exc_traceback))
    sys.__excepthook__(exc_type, exc_value, exc_traceback)


def configure_logging(log_path=None):
    """Configure UTF-8 rotating file logging safely (invoked from __main__, not on module import)."""
    global LOG_PATH, _LAST_CONFIGURED_LOG_PATH
    target = log_path or get_safe_log_path("updater_log.txt" if IS_UPDATER_MODE else "log.txt")
    LOG_PATH = target
    _LAST_CONFIGURED_LOG_PATH = target
    for mod_name in ("main", "__main__"):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, "LOG_PATH"):
            mod.LOG_PATH = target

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.DEBUG)
    formatter = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")

    for existing in list(root_logger.handlers):
        try:
            existing.close()
        except Exception:
            pass
        root_logger.removeHandler(existing)

    try:
        parent_dir = os.path.dirname(target)
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)
        handler = RotatingFileHandler(
            target,
            mode="a",
            maxBytes=5 * 1024 * 1024,
            backupCount=2,
            encoding="utf-8",
        )
        handler.setFormatter(formatter)
        root_logger.addHandler(handler)
    except OSError:
        root_logger.addHandler(logging.NullHandler())

    sys.excepthook = global_exception_handler
    logger.info("Application started")
    return target


def _escape_desktop_exec_arg(arg: str) -> str:
    """Quote and escape an executable/script argument per the Freedesktop Desktop Entry Spec."""
    clean = str(arg).replace("\r", "").replace("\n", "")
    # Two-level escaping: Desktop Entry string unescaping (\\ -> \) runs before Exec double-quote unescaping
    escaped = (
        clean.replace("\\", "\\\\\\\\")
        .replace('"', '\\\\"')
        .replace("`", "\\\\`")
        .replace("$", "\\\\$")
        .replace("%", "%%")
    )
    return f'"{escaped}"'


def parse_startup_args(argv):
    """Parse internal updater/session flags while preserving raw positional PDF paths."""
    result = {
        "mode": "editor",
        "manifest_path": None,
        "restore_session": None,
        "update_ack": None,
        "cleanup_updater": None,
        "positional": [],
    }
    args = list(argv[1:]) if len(argv) > 1 else []
    if len(args) >= 2 and args[0] == "--updater":
        result["mode"] = "updater"
        result["manifest_path"] = args[1]
        return result

    i = 0
    while i < len(args):
        token = args[i]
        if token == "--restore-session" and i + 1 < len(args):
            result["restore_session"] = args[i + 1]
            i += 2
        elif token == "--update-ack" and i + 1 < len(args):
            result["update_ack"] = args[i + 1]
            i += 2
        elif token == "--cleanup-updater" and i + 1 < len(args):
            result["cleanup_updater"] = args[i + 1]
            i += 2
        else:
            result["positional"].append(token)
            i += 1
    return result


def _rmtree_handle_readonly(func, path, _exc_info):
    """Clear read-only attributes (e.g. copied read-only .exe on Windows) and retry removal."""
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        func(path)
    except OSError:
        pass


def _rmtree_ignore_errors_readonly(path: str) -> None:
    try:
        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=_rmtree_handle_readonly)
        else:
            shutil.rmtree(path, onerror=_rmtree_handle_readonly)
    except OSError:
        pass


def schedule_updater_cleanup(cleanup_dir, parent=None, max_attempts=40, initial_delay_ms=1500):
    """Asynchronously remove a validated temporary updater run directory after updater exits."""
    if not cleanup_dir:
        return
    safe_run_dir_fn = resolve_attr(
        "is_safe_updater_run_dir",
        is_safe_updater_run_dir,
        _ORIG_IS_SAFE_UPDATER_RUN_DIR,
        facades=("main", "updater"),
    )
    if not safe_run_dir_fn(cleanup_dir):
        logger.warning(f"Rejected unsafe --cleanup-updater path: {cleanup_dir}")
        return

    attempts = {"count": 0}
    timer = QTimer(parent)
    timer.setInterval(500)

    def _try_cleanup():
        attempts["count"] += 1
        if not os.path.exists(cleanup_dir):
            timer.stop()
            return
        if not safe_run_dir_fn(cleanup_dir):
            logger.warning(f"Aborted cleanup of unsafe updater path: {cleanup_dir}")
            timer.stop()
            return
        _rmtree_ignore_errors_readonly(cleanup_dir)
        if not os.path.exists(cleanup_dir) or attempts["count"] >= max_attempts:
            timer.stop()

    timer.timeout.connect(_try_cleanup)
    if initial_delay_ms > 0:
        QTimer.singleShot(initial_delay_ms, timer.start)
    else:
        timer.start()


class DarkFusionProxyStyle(QProxyStyle):
    """Consistent Fusion dark theme with crisp vector spinbox & combobox arrows across Qt 6 / Win 10 & 11."""

    def drawPrimitive(self, element, option, painter, widget=None):
        if element in (
            QStyle.PrimitiveElement.PE_IndicatorSpinUp,
            QStyle.PrimitiveElement.PE_IndicatorSpinDown,
            QStyle.PrimitiveElement.PE_IndicatorArrowDown,
        ):
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            enabled = bool(option.state & QStyle.StateFlag.State_Enabled)
            hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
            if not enabled:
                color = QColor("#666666")
            elif hovered:
                color = QColor("#ffffff")
            else:
                color = QColor("#d4d4d4")
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            r = option.rect
            cx = r.center().x() + 0.5
            cy = r.center().y() + 0.5
            if element == QStyle.PrimitiveElement.PE_IndicatorSpinUp:
                w, h = 4.0, 2.5
                poly = QPolygonF([QPointF(cx, cy - h), QPointF(cx - w, cy + h), QPointF(cx + w, cy + h)])
            else:
                w = 4.2 if element == QStyle.PrimitiveElement.PE_IndicatorArrowDown else 4.0
                h = 2.8 if element == QStyle.PrimitiveElement.PE_IndicatorArrowDown else 2.5
                poly = QPolygonF([QPointF(cx, cy + h), QPointF(cx - w, cy - h), QPointF(cx + w, cy - h)])
            painter.drawPolygon(poly)
            painter.restore()
            return
        if element == QStyle.PrimitiveElement.PE_IndicatorCheckBox:
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            enabled = bool(option.state & QStyle.StateFlag.State_Enabled)
            checked = bool(option.state & QStyle.StateFlag.State_On)
            hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
            r = QRectF(option.rect).adjusted(1.0, 1.0, -1.0, -1.0)
            side = min(r.width(), r.height())
            box = QRectF(r.center().x() - side / 2.0, r.center().y() - side / 2.0, side, side)
            if checked:
                fill = QColor("#007acc") if enabled else QColor("#2a5470")
                border = QColor("#0099ff") if (enabled and hovered) else fill
            else:
                fill = QColor("#2d2d30") if enabled else QColor("#252526")
                border = QColor("#777777") if (enabled and hovered) else QColor("#555555")
            painter.setPen(QPen(border, 1.2))
            painter.setBrush(fill)
            painter.drawRoundedRect(box, 3.0, 3.0)
            if checked:
                ck_color = QColor("#ffffff") if enabled else QColor("#a8c4d8")
                pen = QPen(ck_color, 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
                painter.setPen(pen)
                x0, y0, w, h = box.x(), box.y(), box.width(), box.height()
                painter.drawLine(QPointF(x0 + w * 0.22, y0 + h * 0.52), QPointF(x0 + w * 0.42, y0 + h * 0.72))
                painter.drawLine(QPointF(x0 + w * 0.42, y0 + h * 0.72), QPointF(x0 + w * 0.78, y0 + h * 0.28))
            painter.restore()
            return
        super().drawPrimitive(element, option, painter, widget)


def apply_dark_app_style(app: QApplication) -> None:
    """Apply Fusion dark palette & crisp vector indicator arrows (prevents Qt 6.12 Win11 dark-box spinbox bug)."""
    if not isinstance(app.style(), DarkFusionProxyStyle):
        fusion = QStyleFactory.create("Fusion")
        if fusion is not None:
            app.setStyle(DarkFusionProxyStyle(fusion))

    pal = QPalette()
    pal.setColor(QPalette.ColorRole.Window, QColor("#1e1e1e"))
    pal.setColor(QPalette.ColorRole.WindowText, QColor("#cccccc"))
    pal.setColor(QPalette.ColorRole.Base, QColor("#252526"))
    pal.setColor(QPalette.ColorRole.AlternateBase, QColor("#2d2d30"))
    pal.setColor(QPalette.ColorRole.ToolTipBase, QColor("#252526"))
    pal.setColor(QPalette.ColorRole.ToolTipText, QColor("#ffffff"))
    pal.setColor(QPalette.ColorRole.Text, QColor("#ffffff"))
    pal.setColor(QPalette.ColorRole.Button, QColor("#333333"))
    pal.setColor(QPalette.ColorRole.ButtonText, QColor("#dcdcdc"))
    pal.setColor(QPalette.ColorRole.BrightText, QColor("#ffffff"))
    pal.setColor(QPalette.ColorRole.Link, QColor("#4ec9b0"))
    pal.setColor(QPalette.ColorRole.Highlight, QColor("#007acc"))
    pal.setColor(QPalette.ColorRole.HighlightedText, QColor("#ffffff"))
    pal.setColor(QPalette.ColorRole.Mid, QColor("#3e3e42"))
    pal.setColor(QPalette.ColorRole.Dark, QColor("#181818"))
    pal.setColor(QPalette.ColorRole.Light, QColor("#4a4a4e"))
    pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, QColor("#666666"))
    pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, QColor("#666666"))
    pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText, QColor("#666666"))
    app.setPalette(pal)


def set_windows_app_user_model_id(app_id: str) -> None:
    """Bind the Windows taskbar identity before creating QApplication so the app icon is always shown."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes

        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [wintypes.LPCWSTR]
        shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
        shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception as e:
        logger.debug(f"Could not set Windows AppUserModelID: {e}")


def get_preferred_app_icon_path() -> str:
    """Prefer multi-resolution icon.ico on Windows (crisp taskbar sizes), falling back to icon.png."""
    candidates = ("icon.ico", "icon.png") if sys.platform == "win32" else ("icon.png", "icon.ico")
    for name in candidates:
        path = resource_path(name)
        if os.path.exists(path):
            return path
    return resource_path("icon.png")


def load_app_icon() -> QIcon:
    """Load the best available application icon with graceful fallback."""
    candidates = ("icon.ico", "icon.png") if sys.platform == "win32" else ("icon.png", "icon.ico")
    for name in candidates:
        path = resource_path(name)
        if os.path.exists(path):
            icon = QIcon(path)
            if not icon.isNull():
                return icon

    # Fallback to generated icon if icon assets are missing
    pixmap = QPixmap(64, 64)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)

    painter.setBrush(QColor("#007acc"))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawRoundedRect(4, 4, 56, 56, 12, 12)

    painter.setPen(Qt.GlobalColor.white)
    font = QFont("Arial", 16, QFont.Weight.Bold)
    painter.setFont(font)
    painter.drawText(QRectF(4, 4, 56, 56), Qt.AlignmentFlag.AlignCenter, "PDF")

    painter.end()
    return QIcon(pixmap)


def _strip_outer_double_quotes(path_str: str) -> str:
    """Strip only matching outer double quotes while preserving legitimate single quotes/apostrophes."""
    s = path_str.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        return s[1:-1]
    return s


def resolve_startup_pdf_path(pos_args):
    """Resolve positional CLI arguments into a verified existing PDF file path, or None."""
    if not pos_args:
        return None
    candidate = os.path.abspath(_strip_outer_double_quotes(pos_args[0]))
    if not os.path.isfile(candidate) and len(pos_args) > 1:
        joined = os.path.abspath(_strip_outer_double_quotes(" ".join(pos_args)))
        if os.path.isfile(joined):
            candidate = joined
    if os.path.isfile(candidate) and candidate.lower().endswith(".pdf"):
        return candidate
    return None


def register_default_pdf_editor(parent_widget) -> bool:
    """Register Minimal PDF Editor as a valid/default PDF handler for the current OS."""
    system = platform.system()
    is_frozen = bool(getattr(sys, "frozen", False))

    if system == "Windows":
        winreg_mod = resolve_attr("winreg", winreg, _ORIG_WINREG, facades=("main",))
        if winreg_mod is None:
            QMessageBox.warning(parent_widget, "Not Supported", "Registry operations are only supported on Windows.")
            return False

        if is_frozen:
            command = f'"{sys.executable}" "%1"'
            default_icon = f'"{sys.executable}",0'
        else:
            command = f'"{sys.executable}" "{os.path.abspath(sys.argv[0])}" "%1"'
            icon_file = get_preferred_app_icon_path()
            default_icon = f'"{icon_file}",0' if icon_file.lower().endswith(".ico") else f'"{sys.executable}",0'

        prog_id = "MinimalPDFEditor.AssocFile.PDF"
        exe_name = os.path.basename(sys.executable) if is_frozen else None

        try:
            # Clean up legacy direct association that triggers Windows 10/11 UserChoice resets
            try:
                with winreg_mod.OpenKey(
                    winreg_mod.HKEY_CURRENT_USER, r"Software\Classes\.pdf", 0, winreg_mod.KEY_ALL_ACCESS
                ) as key:
                    val, _ = winreg_mod.QueryValueEx(key, "")
                    if val == prog_id:
                        winreg_mod.DeleteValue(key, "")
            except OSError:
                pass

            # 1. Register ProgID
            with winreg_mod.CreateKey(winreg_mod.HKEY_CURRENT_USER, rf"Software\Classes\{prog_id}") as key:
                winreg_mod.SetValue(key, "", winreg_mod.REG_SZ, "PDF Document")
                winreg_mod.SetValueEx(key, "FriendlyTypeName", 0, winreg_mod.REG_SZ, "PDF Document")
                with winreg_mod.CreateKey(key, r"Application") as app_key:
                    winreg_mod.SetValueEx(app_key, "ApplicationName", 0, winreg_mod.REG_SZ, "Minimal PDF Editor")
                with winreg_mod.CreateKey(key, r"DefaultIcon") as icon_key:
                    winreg_mod.SetValue(icon_key, "", winreg_mod.REG_SZ, default_icon)
                with winreg_mod.CreateKey(key, r"shell\open") as open_key:
                    winreg_mod.SetValueEx(open_key, "FriendlyAppName", 0, winreg_mod.REG_SZ, "Minimal PDF Editor")
                with winreg_mod.CreateKey(key, r"shell\open\command") as cmd_key:
                    winreg_mod.SetValue(cmd_key, "", winreg_mod.REG_SZ, command)

            # 2. Register OpenWithProgids under .pdf using REG_NONE per Windows Shell spec
            with winreg_mod.CreateKey(winreg_mod.HKEY_CURRENT_USER, r"Software\Classes\.pdf\OpenWithProgids") as key:
                winreg_mod.SetValueEx(key, prog_id, 0, winreg_mod.REG_NONE, b"")

            # 3. Register under Applications\<exe_name> ONLY in frozen mode (never hijack python.exe!)
            if is_frozen and exe_name:
                with winreg_mod.CreateKey(
                    winreg_mod.HKEY_CURRENT_USER, rf"Software\Classes\Applications\{exe_name}"
                ) as app_root:
                    winreg_mod.SetValueEx(app_root, "FriendlyAppName", 0, winreg_mod.REG_SZ, "Minimal PDF Editor")
                    with winreg_mod.CreateKey(app_root, r"SupportedTypes") as sup_key:
                        winreg_mod.SetValueEx(sup_key, ".pdf", 0, winreg_mod.REG_SZ, "")
                    with winreg_mod.CreateKey(app_root, r"shell\open\command") as cmd_key:
                        winreg_mod.SetValue(cmd_key, "", winreg_mod.REG_SZ, command)

            # 4. Add to Explorer FileExts OpenWithProgids list using REG_NONE
            with winreg_mod.CreateKey(
                winreg_mod.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts\.pdf\OpenWithProgids",
            ) as key:
                winreg_mod.SetValueEx(key, prog_id, 0, winreg_mod.REG_NONE, b"")

            # 5. Notify Windows Shell to refresh file associations immediately
            try:
                import ctypes

                shell32 = ctypes.WinDLL("shell32", use_last_error=True)
                shell32.SHChangeNotify(0x08000000, 0x0000, None, None)
            except Exception as notify_err:
                logger.debug(f"SHChangeNotify skipped: {notify_err}")

            QMessageBox.information(
                parent_widget,
                "Success",
                "Minimal PDF Editor has been registered in the Windows registry as a valid PDF handler.\n\n"
                "Windows 10/11 will no longer block or reset the association. You can now use 'Open with' -> 'Choose another app', "
                "select 'Minimal PDF Editor', and choose 'Always' to set it as default.",
            )
            logger.info("Successfully registered as a PDF handler on Windows")
            return True
        except Exception as e:
            logger.error(f"Failed to set as default PDF editor on Windows: {e}")
            QMessageBox.critical(parent_widget, "Error", f"Failed to set as default PDF editor: {e}")
            return False

    elif system == "Linux":
        try:
            if is_frozen:
                exec_cmd = f"{_escape_desktop_exec_arg(sys.executable)} %f"
            else:
                exec_cmd = f"{_escape_desktop_exec_arg(sys.executable)} {_escape_desktop_exec_arg(os.path.abspath(sys.argv[0]))} %f"

            # Copy icon to a persistent XDG icon path so frozen _MEIPASS cleanup never breaks it
            src_icon = resource_path("icon.png")
            icon_entry = src_icon
            try:
                icon_dest_dir = os.path.expanduser("~/.local/share/icons/hicolor/256x256/apps")
                os.makedirs(icon_dest_dir, exist_ok=True)
                icon_dest = os.path.join(icon_dest_dir, "minimal-pdf-editor.png")
                if os.path.isfile(src_icon):
                    shutil.copy2(src_icon, icon_dest)
                    icon_entry = icon_dest
            except OSError as icon_err:
                logger.warning(f"Could not install persistent desktop icon: {icon_err}")

            icon_entry_clean = str(icon_entry).replace("\r", "").replace("\n", "")
            desktop_content = (
                "[Desktop Entry]\n"
                "Name=Minimal PDF Editor\n"
                "Comment=Edit PDF files\n"
                f"Exec={exec_cmd}\n"
                "Terminal=false\n"
                "Type=Application\n"
                f"Icon={icon_entry_clean}\n"
                "MimeType=application/pdf;\n"
                "Categories=Office;Graphics;\n"
            )
            desktop_dir = os.path.expanduser("~/.local/share/applications")
            os.makedirs(desktop_dir, exist_ok=True)
            desktop_file = os.path.join(desktop_dir, "minimal-pdf-editor.desktop")

            with open(desktop_file, "w", encoding="utf-8") as f:
                f.write(desktop_content)

            # Update mime database and set as default
            subprocess.run(["xdg-mime", "default", "minimal-pdf-editor.desktop", "application/pdf"], check=True)

            QMessageBox.information(
                parent_widget,
                "Success",
                "Minimal PDF Editor has been registered and set as the default PDF viewer via xdg-mime.",
            )
            logger.info("Successfully registered as default PDF handler on Linux")
            return True
        except Exception as e:
            logger.error(f"Failed to set as default PDF editor on Linux: {e}")
            QMessageBox.critical(parent_widget, "Error", f"Failed to set as default PDF editor: {e}")
            return False

    elif system == "Darwin":  # macOS
        QMessageBox.information(
            parent_widget,
            "macOS Information",
            "On macOS, the best way to set the default PDF editor is:\n\n"
            "1. Right-click any PDF file in Finder.\n"
            "2. Select 'Get Info'.\n"
            "3. Under 'Open with:', select 'Minimal PDF Editor'.\n"
            "4. Click 'Change All...'.\n\n"
            "If you are using a built .app bundle, this association is handled automatically if configured in the build settings.",
        )
        return True
    else:
        QMessageBox.warning(
            parent_widget,
            "Not Supported",
            f"Setting default editor is not yet implemented for {system}.",
        )
        return False
