import sys
import os
import platform
import subprocess
import re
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

from collections import OrderedDict
from datetime import datetime
import json
import base64
import shutil
import math
import tempfile
import pymupdf as fitz  # PyMuPDF
import logging
from logging.handlers import RotatingFileHandler
from PyQt6.QtWidgets import (QApplication, QMainWindow, QGraphicsView, QGraphicsScene, 
                             QGraphicsPixmapItem, QGraphicsTextItem, QGraphicsPathItem, QGraphicsRectItem, QGraphicsLineItem,
                             QVBoxLayout, QHBoxLayout,
                             QWidget, QPushButton, QFileDialog, QToolBar,
                             QInputDialog, QMessageBox, QStyle, QProxyStyle, QStyleFactory, QColorDialog, QDoubleSpinBox, QLabel, QComboBox,
                             QMenu, QSizePolicy, QPlainTextEdit, QDialog, QLineEdit, QAbstractSpinBox)
from PyQt6.QtGui import QImage, QPixmap, QFont, QTransform, QWheelEvent, QPen, QColor, QPainter, QCursor, QIcon, QPolygonF, QFontMetricsF, QPainterPath, QShortcut, QKeySequence, QPalette, QPageLayout
from PyQt6.QtCore import Qt, QSettings, QRectF, QByteArray, QBuffer, QIODevice, QPointF, QStandardPaths, QSize, QTimer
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


def get_safe_log_path(filename="log.txt"):
    candidates = []
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        candidates.append(os.path.join(local_app, "MinimalPDFEditor"))
    elif sys.platform == "darwin":
        candidates.append(os.path.join(os.path.expanduser("~/Library/Logs"), "MinimalPDFEditor"))
    else:
        candidates.append(os.path.join(os.path.expanduser("~/.local/share"), "MinimalPDFEditor"))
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
logger = logging.getLogger(__name__)


def global_exception_handler(exc_type, exc_value, exc_traceback):
    logger.error("Uncaught exception", exc_info=(exc_type, exc_value, exc_traceback))
    sys.__excepthook__(exc_type, exc_value, exc_traceback)


def configure_logging(log_path=None):
    """Configure UTF-8 rotating file logging safely (invoked from __main__, not on module import)."""
    global LOG_PATH
    target = log_path or get_safe_log_path("updater_log.txt" if IS_UPDATER_MODE else "log.txt")
    LOG_PATH = target

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.DEBUG)
    formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')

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


DPI = 150
PDF_ZOOM = DPI / 72.0  # Base rendering zoom from PDF to Scene
MIN_VIEW_ZOOM = 0.1
MAX_VIEW_ZOOM = 10.0
MAX_SEARCH_MATCHES = 2000

_FONT_OBJ_CACHE = {}


def _get_system_font_dirs():
    if sys.platform == "win32":
        win_dir = os.environ.get("WINDIR") or r"C:\Windows"
        dirs = [os.path.join(win_dir, "Fonts")]
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            dirs.append(os.path.join(local_app, "Microsoft", "Windows", "Fonts"))
        return [d for d in dirs if os.path.isdir(d)]
    if sys.platform == "darwin":
        dirs = [
            "/System/Library/Fonts",
            "/System/Library/Fonts/Supplemental",
            "/Library/Fonts",
            os.path.expanduser("~/Library/Fonts"),
        ]
        return [d for d in dirs if os.path.isdir(d)]
    dirs = [
        "/usr/share/fonts",
        "/usr/local/share/fonts",
        os.path.expanduser("~/.local/share/fonts"),
        os.path.expanduser("~/.fonts"),
    ]
    return [d for d in dirs if os.path.isdir(d)]


def _find_font_file(candidates):
    font_dirs = _get_system_font_dirs()
    for name in candidates:
        for base_dir in font_dirs:
            direct = os.path.join(base_dir, name)
            if os.path.isfile(direct):
                return direct
    if sys.platform != "win32":
        wanted = {c.lower() for c in candidates}
        for base_dir in font_dirs:
            for root, _sub, files in os.walk(base_dir):
                for fn in files:
                    if fn.lower() in wanted:
                        return os.path.join(root, fn)
    return None


def _load_cached_fitz_font(key, *, fontfile=None, builtin_name=None):
    if key in _FONT_OBJ_CACHE:
        return _FONT_OBJ_CACHE[key]
    font_obj = None
    try:
        if fontfile and os.path.isfile(fontfile):
            font_obj = fitz.Font(fontfile=fontfile)
        elif builtin_name:
            font_obj = fitz.Font(builtin_name)
    except Exception as e:
        logger.debug(f"Could not load font {key}: {e}")
        font_obj = None
    _FONT_OBJ_CACHE[key] = font_obj
    return font_obj


def _resolve_unicode_font_chain(font_family, bold=False, italic=False):
    """Return an ordered list of fitz.Font objects (primary TTF + symbol/CJK/base fallbacks)."""
    cache_key = ("chain", (font_family or "").lower(), bool(bold), bool(italic))
    if cache_key in _FONT_OBJ_CACHE:
        return _FONT_OBJ_CACHE[cache_key]

    fam = (font_family or "Courier New").strip().lower()
    style_idx = (1 if bold else 0) + (2 if italic else 0)  # 0=reg, 1=bold, 2=italic, 3=bolditalic

    win_map = {
        "courier new": ("cour.ttf", "courbd.ttf", "couri.ttf", "courbi.ttf"),
        "consolas": ("consola.ttf", "consolab.ttf", "consolai.ttf", "consolaz.ttf"),
        "arial": ("arial.ttf", "arialbd.ttf", "ariali.ttf", "arialbi.ttf"),
        "helvetica": ("arial.ttf", "arialbd.ttf", "ariali.ttf", "arialbi.ttf"),
        "segoe ui": ("segoeui.ttf", "segoeuib.ttf", "segoeuii.ttf", "segoeuiz.ttf"),
        "times new roman": ("times.ttf", "timesbd.ttf", "timesi.ttf", "timesbi.ttf"),
        "georgia": ("georgia.ttf", "georgiab.ttf", "georgiai.ttf", "georgiaz.ttf"),
        "verdana": ("verdana.ttf", "verdanab.ttf", "verdanai.ttf", "verdanaz.ttf"),
    }
    linux_mono = ("LiberationMono-Regular.ttf", "LiberationMono-Bold.ttf", "LiberationMono-Italic.ttf", "LiberationMono-BoldItalic.ttf")
    linux_dejavu_mono = ("DejaVuSansMono.ttf", "DejaVuSansMono-Bold.ttf", "DejaVuSansMono-Oblique.ttf", "DejaVuSansMono-BoldOblique.ttf")
    linux_sans = ("LiberationSans-Regular.ttf", "LiberationSans-Bold.ttf", "LiberationSans-Italic.ttf", "LiberationSans-BoldItalic.ttf")
    linux_dejavu_sans = ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf", "DejaVuSans-Oblique.ttf", "DejaVuSans-BoldOblique.ttf")
    linux_serif = ("LiberationSerif-Regular.ttf", "LiberationSerif-Bold.ttf", "LiberationSerif-Italic.ttf", "LiberationSerif-BoldItalic.ttf")
    linux_dejavu_serif = ("DejaVuSerif.ttf", "DejaVuSerif-Bold.ttf", "DejaVuSerif-Italic.ttf", "DejaVuSerif-BoldItalic.ttf")

    candidates = []
    if fam in win_map:
        candidates.append(win_map[fam][style_idx])
        candidates.append(win_map[fam][0])
    if any(m in fam for m in ("courier", "consolas", "monaco", "mono", "code")):
        candidates.extend([
            win_map["courier new"][style_idx], win_map["consolas"][style_idx],
            linux_mono[style_idx], linux_dejavu_mono[style_idx],
            "Courier New.ttf", "Menlo.ttc", "Monaco.ttf",
        ])
        base_builtin = ("cour", "cobo", "coit", "cobi")[style_idx]
    elif any(s in fam for s in ("times", "georgia", "serif")):
        candidates.extend([
            win_map["times new roman"][style_idx], win_map["georgia"][style_idx],
            linux_serif[style_idx], linux_dejavu_serif[style_idx],
            "Times New Roman.ttf", "Georgia.ttf",
        ])
        base_builtin = ("tiro", "tibo", "tiit", "tibi")[style_idx]
    else:
        candidates.extend([
            win_map["arial"][style_idx], win_map["segoe ui"][style_idx],
            linux_sans[style_idx], linux_dejavu_sans[style_idx],
            "Arial.ttf", "Helvetica.ttc",
        ])
        base_builtin = ("helv", "hebo", "heit", "hebi")[style_idx]

    chain = []
    seen_paths = set()

    primary_path = _find_font_file(candidates)
    if primary_path:
        f_primary = _load_cached_fitz_font(("file", primary_path), fontfile=primary_path)
        if f_primary is not None:
            chain.append(f_primary)
            seen_paths.add(primary_path)

    # Broad Unicode fallbacks (Latin-Extended, Cyrillic, Greek, Symbols, Dingbats, CJK)
    fallback_sets = [
        ["arial.ttf", "segoeui.ttf", "DejaVuSans.ttf", "LiberationSans-Regular.ttf", "NotoSans-Regular.ttf"],
        ["seguisym.ttf", "DejaVuSans.ttf", "NotoSansSymbols2-Regular.ttf", "Apple Symbols.ttf"],
        ["arialuni.ttf"],
    ]
    for fb_list in fallback_sets:
        fb_path = _find_font_file(fb_list)
        if fb_path and fb_path not in seen_paths:
            f_fb = _load_cached_fitz_font(("file", fb_path), fontfile=fb_path)
            if f_fb is not None:
                chain.append(f_fb)
                seen_paths.add(fb_path)

    f_cjk = _load_cached_fitz_font(("builtin", "cjk"), builtin_name="cjk")
    if f_cjk is not None:
        chain.append(f_cjk)

    f_base = _load_cached_fitz_font(("builtin", base_builtin), builtin_name=base_builtin)
    if f_base is not None:
        chain.append(f_base)

    _FONT_OBJ_CACHE[cache_key] = chain
    return chain


def _pick_font_for_char(ch, font_chain):
    cp = ord(ch)
    for font_obj in font_chain:
        try:
            if font_obj.has_glyph(cp):
                return font_obj
        except Exception:
            continue
    return font_chain[0]


def _measure_unicode_text_length(text, font_chain, fontsize):
    if not text or not font_chain:
        return 0.0
    total = 0.0
    run_font = None
    run_chars = []
    for ch in text:
        f = _pick_font_for_char(ch, font_chain)
        if f is run_font:
            run_chars.append(ch)
        else:
            if run_chars and run_font is not None:
                total += run_font.text_length("".join(run_chars), fontsize=fontsize)
            run_font = f
            run_chars = [ch]
    if run_chars and run_font is not None:
        total += run_font.text_length("".join(run_chars), fontsize=fontsize)
    return total


def _ensure_page_font(page, font_obj, page_font_cache):
    """Register a fitz.Font once on a page and return its PDF fontname for page.insert_text."""
    key = (page.number, id(font_obj))
    if key in page_font_cache:
        return page_font_cache[key]
    buf = getattr(font_obj, "buffer", None)
    if buf:
        reg_name = f"MPEF{len(page_font_cache)}"
        page.insert_font(fontname=reg_name, fontbuffer=buf)
    else:
        reg_name = getattr(font_obj, "name", None) or "helv"
    page_font_cache[key] = reg_name
    return reg_name


def _write_unicode_line(
    page, x, y, line_text, font_chain, fontsize, color, *, morph=None, char_advances=None, page_font_cache=None
):
    """Write a line of arbitrary Unicode text to a PDF page using embedded TrueType/fallback fonts.

    Uses page.insert_font() + page.insert_text() so CropBox origins and morph transforms are respected natively.
    """
    if not line_text or not font_chain:
        return
    if page_font_cache is None:
        page_font_cache = {}
    if char_advances is not None:
        cur_x = x
        for ch, adv in zip(line_text, char_advances):
            f = _pick_font_for_char(ch, font_chain)
            fname = _ensure_page_font(page, f, page_font_cache)
            try:
                page.insert_text(
                    fitz.Point(cur_x, y),
                    ch,
                    fontsize=fontsize,
                    color=color,
                    fontname=fname,
                    morph=morph,
                )
            except Exception:
                pass
            cur_x += adv
    else:
        cur_x = x
        run_font = None
        run_chars = []
        for ch in line_text:
            f = _pick_font_for_char(ch, font_chain)
            if f is run_font:
                run_chars.append(ch)
            else:
                if run_chars and run_font is not None:
                    seg = "".join(run_chars)
                    fname = _ensure_page_font(page, run_font, page_font_cache)
                    try:
                        page.insert_text(
                            fitz.Point(cur_x, y),
                            seg,
                            fontsize=fontsize,
                            color=color,
                            fontname=fname,
                            morph=morph,
                        )
                    except Exception:
                        pass
                    cur_x += run_font.text_length(seg, fontsize=fontsize)
                run_font = f
                run_chars = [ch]
        if run_chars and run_font is not None:
            seg = "".join(run_chars)
            fname = _ensure_page_font(page, run_font, page_font_cache)
            try:
                page.insert_text(
                    fitz.Point(cur_x, y),
                    seg,
                    fontsize=fontsize,
                    color=color,
                    fontname=fname,
                    morph=morph,
                )
            except Exception:
                pass


def _normalize_page_for_export(page):
    """Bake any /Rotate (90/180/270) into page contents while preserving non-zero CropBox bounds."""
    orig_rot = page.rotation % 360
    if orig_rot == 0:
        return
    orig_mb = fitz.Rect(page.mediabox)
    orig_cb = fitz.Rect(page.cropbox)
    has_custom_cb = (
        abs(orig_cb.x0 - orig_mb.x0) > 1e-3
        or abs(orig_cb.y0 - orig_mb.y0) > 1e-3
        or abs(orig_cb.x1 - orig_mb.x1) > 1e-3
        or abs(orig_cb.y1 - orig_mb.y1) > 1e-3
    )
    page.remove_rotation()
    if has_custom_cb:
        # Map original unrotated cropbox into the newly derotated MediaBox coordinate frame
        if orig_rot == 90:
            new_cb = fitz.Rect(
                orig_mb.y1 - orig_cb.y1,
                orig_cb.x0 - orig_mb.x0,
                orig_mb.y1 - orig_cb.y0,
                orig_cb.x1 - orig_mb.x0,
            )
        elif orig_rot == 180:
            new_cb = fitz.Rect(
                orig_mb.x1 - orig_cb.x1,
                orig_mb.y1 - orig_cb.y1,
                orig_mb.x1 - orig_cb.x0,
                orig_mb.y1 - orig_cb.y0,
            )
        elif orig_rot == 270:
            new_cb = fitz.Rect(
                orig_cb.y0 - orig_mb.y0,
                orig_mb.x1 - orig_cb.x1,
                orig_cb.y1 - orig_mb.y0,
                orig_mb.x1 - orig_cb.x0,
            )
        else:
            new_cb = orig_cb
        new_cb = new_cb & page.mediabox
        if not new_cb.is_empty and new_cb.width > 0 and new_cb.height > 0:
            page.set_cropbox(new_cb)


def _escape_desktop_exec_arg(arg: str) -> str:
    """Quote and escape an executable/script argument per the Freedesktop Desktop Entry Spec."""
    clean = str(arg).replace("\r", "").replace("\n", "")
    # Inside double quotes, escape backslash, double-quote, backtick, dollar, and percent
    escaped = (
        clean.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("`", "\\`")
        .replace("$", "\\$")
        .replace("%", "%%")
    )
    return f'"{escaped}"'

def resource_path(relative_path):
    """ Get absolute path to resource, works for dev and for PyInstaller """
    try:
        # PyInstaller creates a temp folder and stores path in _MEIPASS
        base_path = sys._MEIPASS
    except Exception:
        base_path = os.path.abspath(os.path.dirname(__file__))
    return os.path.join(base_path, relative_path)

class MovableTextItem(QGraphicsTextItem):
    def __init__(self, text, font_size=16, letter_spacing=0.0, font_family="Courier New", bold=False, italic=False, underline=False):
        super().__init__(text)
        self.setFlags(QGraphicsTextItem.GraphicsItemFlag.ItemIsMovable | 
                      QGraphicsTextItem.GraphicsItemFlag.ItemIsSelectable |
                      QGraphicsTextItem.GraphicsItemFlag.ItemSendsGeometryChanges)
        self.setAcceptHoverEvents(True)
        self.setZValue(1.0)
        self.resizing = False
        self.handle_size = 3
        self.font_family = font_family
        self.font_size = font_size
        self.letter_spacing = letter_spacing
        self.font_bold = bold
        self.font_italic = italic
        self.font_underline = underline

        font = QFont(font_family)
        font.setPointSizeF(float(font_size))
        font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, letter_spacing)
        font.setBold(bold)
        font.setItalic(italic)
        font.setUnderline(underline)
        self.setFont(font)
        self.document().setDocumentMargin(0)
        self.setDefaultTextColor(Qt.GlobalColor.black)
        self.type_str = "text"
        self._pre_interaction_state = None
        self._orig_pos_snap = None
        self._orig_scale_snap = None

    def get_handle_size(self):
        scale = self.scale() if self.scale() > 0 else 1.0
        base_px = 4.0
        if self.scene() and self.scene().views():
            zoom = getattr(self.scene().views()[0].parent_editor, 'view_zoom', 1.0)
            if zoom > 0:
                base_px = max(3.0, min(12.0, 6.0 / zoom))
        return base_px / scale

    def shape(self):
        path = QPainterPath()
        path.addRect(self.boundingRect())
        return path

    def hoverMoveEvent(self, event):
        editor = None
        if self.scene() and self.scene().views():
            editor = self.scene().views()[0].parent_editor
        if (editor and editor.current_tool is not None) or not self.isSelected():
            self.unsetCursor()
            super().hoverMoveEvent(event)
            return

        rect = self.boundingRect()
        h_size = self.get_handle_size()
        if event.pos().x() >= rect.right() - h_size and event.pos().y() >= rect.bottom() - h_size:
            self.setCursor(Qt.CursorShape.SizeFDiagCursor)
        else:
            self.setCursor(Qt.CursorShape.ArrowCursor)
        super().hoverMoveEvent(event)

    def hoverLeaveEvent(self, event):
        self.unsetCursor()
        super().hoverLeaveEvent(event)

    def mousePressEvent(self, event):
        editor = None
        if self.scene() and self.scene().views():
            editor = self.scene().views()[0].parent_editor
            if hasattr(editor, 'floating_menu'):
                editor.floating_menu.hide()

        if event.button() == Qt.MouseButton.RightButton:
            if editor and hasattr(editor, 'save_to_history'):
                editor.save_to_history()
            if self.scene():
                self.scene().removeItem(self)
            if editor and hasattr(editor, 'refresh_search_if_active'):
                editor.refresh_search_if_active()
            event.accept()
            return

        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return

        was_selected = self.isSelected()
        if editor and hasattr(editor, '_capture_history_snapshot'):
            self._pre_interaction_state = editor._capture_history_snapshot()
        else:
            self._pre_interaction_state = None
        self._orig_pos_snap = QPointF(self.pos())
        self._orig_scale_snap = self.scale()

        if editor and hasattr(editor, 'bring_to_front'):
            editor.bring_to_front(self)

        super().mousePressEvent(event)

        rect = self.boundingRect()
        h_size = self.get_handle_size()
        if was_selected and event.pos().x() >= rect.right() - h_size and event.pos().y() >= rect.bottom() - h_size:
            self.setSelected(True)
            self.resizing = True
            self.orig_scale = self.scale()
            self.orig_scene_pos = event.scenePos()
            self.orig_top_left_scene = self.mapToScene(QPointF(0, 0))
            event.accept()
        else:
            self.resizing = False

    def mouseMoveEvent(self, event):
        if self.resizing:
            rect = self.boundingRect()
            if rect.width() <= 0:
                event.accept()
                return
            diff = event.scenePos() - self.orig_scene_pos
            local_diff = QTransform().rotate(-self.rotation()).map(diff)
            orig_scene_width = rect.width() * self.orig_scale
            new_scene_width = orig_scene_width + local_diff.x()
            if new_scene_width > 10:
                new_scale = new_scene_width / rect.width()
                self.setScale(new_scale)
                if hasattr(self, 'orig_top_left_scene'):
                    delta_tl = self.orig_top_left_scene - self.mapToScene(QPointF(0, 0))
                    self.setPos(self.pos() + delta_tl)
            event.accept()
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        editor = None
        if self.scene() and self.scene().views():
            editor = self.scene().views()[0].parent_editor

        if self.resizing:
            self.resizing = False
            if editor and hasattr(editor, 'last_scales'):
                editor.last_scales[self.type_str] = self.scale()
            event.accept()
        else:
            super().mouseReleaseEvent(event)

        changed = (
            self._orig_pos_snap is not None and self.pos() != self._orig_pos_snap
        ) or (
            self._orig_scale_snap is not None and self.scale() != self._orig_scale_snap
        )
        if changed and self._pre_interaction_state is not None and editor and hasattr(editor, '_commit_history_snapshot'):
            editor._commit_history_snapshot(self._pre_interaction_state)
        self._pre_interaction_state = None
        self._orig_pos_snap = None
        self._orig_scale_snap = None

        if changed and editor and hasattr(editor, 'refresh_search_if_active'):
            editor.refresh_search_if_active()

        if editor and hasattr(editor, 'show_floating_menu') and self.isSelected():
            editor.show_floating_menu()

    def mouseDoubleClickEvent(self, event):
        rect = self.boundingRect()
        h_size = self.get_handle_size()
        # If clicking on the resize handle, ignore custom editing logic
        if self.isSelected() and event.pos().x() >= rect.right() - h_size and event.pos().y() >= rect.bottom() - h_size:
            super().mouseDoubleClickEvent(event)
            return

        parent_widget = self.scene().views()[0] if self.scene() and self.scene().views() else None
        editor = getattr(parent_widget, 'parent_editor', None) if parent_widget else None
        text, ok = QInputDialog.getMultiLineText(parent_widget, "Edit Text", "Edit text:", self.toPlainText())
        if ok and text != self.toPlainText():
            if editor and hasattr(editor, 'save_to_history'):
                editor.save_to_history()
            if not text:
                if self.scene():
                    self.scene().removeItem(self)
                if editor and hasattr(editor, 'floating_menu'):
                    editor.floating_menu.hide()
                if editor and hasattr(editor, 'refresh_search_if_active'):
                    editor.refresh_search_if_active()
                event.accept()
                return
            old_tl = self.mapToScene(QPointF(0, 0))
            self.setPlainText(text)
            self.setTransformOriginPoint(self.boundingRect().center())
            self.setPos(self.pos() + (old_tl - self.mapToScene(QPointF(0, 0))))
            if editor and hasattr(editor, 'refresh_search_if_active'):
                editor.refresh_search_if_active()
            # Update floating menu position if needed
            if editor and hasattr(editor, 'show_floating_menu') and self.isSelected():
                editor.show_floating_menu()
        event.accept()

    def paint(self, painter, option, widget=None):
        state = option.state
        option.state &= ~QStyle.StateFlag.State_Selected
        super().paint(painter, option, widget)
        option.state = state
        
        if self.isSelected():
            scale = self.scale() if self.scale() > 0 else 1.0
            pen_width = 2.0 / scale
            painter.setPen(QPen(QColor(0, 120, 215), pen_width, Qt.PenStyle.DashLine))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            rect = self.boundingRect()
            painter.drawRect(rect.adjusted(pen_width/2, pen_width/2, -pen_width/2, -pen_width/2))
            
            h_size = self.get_handle_size()
            painter.setBrush(QColor(0, 120, 215))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRect(QRectF(rect.right() - h_size, rect.bottom() - h_size, h_size, h_size))

class CommentBoxItem(QGraphicsTextItem):
    def __init__(self, text, max_width, parent_highlight=None):
        super().__init__()
        self.max_width = max_width
        self.parent_highlight = parent_highlight
        self.setFlags(QGraphicsTextItem.GraphicsItemFlag(0))
        font = QFont("Arial", 12)
        self.setFont(font)
        self.setDefaultTextColor(QColor(255, 255, 255))
        self.document().setDocumentMargin(8)
        self.setZValue(2.0)
        
        self.original_text = text
        self.wrap_to_width(max_width)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.parent_highlight is not None:
            sc = self.scene()
            if sc is not None and self.parent_highlight.scene() == sc:
                sc.clearSelection()
                self.parent_highlight.setSelected(True)
                event.accept()
                return
        super().mousePressEvent(event)
        
    def wrap_to_width(self, max_width):
        font = self.font()
        metrics = QFontMetricsF(font)
        # Margin is 8 on each side, so available text width is max_width - 16
        available_width = max_width - 16
        if available_width < 10:
            available_width = 10
        
        final_lines = []
        for paragraph in self.original_text.split('\n'):
            if paragraph == "":
                final_lines.append("")
                continue
            words = paragraph.split(' ')
            current_line = ""
            for word in words:
                test_line = current_line + (" " if current_line else "") + word
                if metrics.horizontalAdvance(test_line) <= available_width:
                    current_line = test_line
                else:
                    if current_line:
                        final_lines.append(current_line)
                        current_line = ""
                    if metrics.horizontalAdvance(word) <= available_width:
                        current_line = word
                    else:
                        chunk = ""
                        for ch in word:
                            if chunk and metrics.horizontalAdvance(chunk + ch) > available_width:
                                final_lines.append(chunk)
                                chunk = ch
                            else:
                                chunk += ch
                        current_line = chunk
            final_lines.append(current_line)
                
        self.wrapped_text = "\n".join(final_lines)
        self.setPlainText(self.wrapped_text)
        self.setTextWidth(-1) # Let it naturally size to the longest line
            
    def paint(self, painter, option, widget=None):
        painter.save()
        # Draw background
        rect = self.boundingRect()
        painter.setBrush(QColor(0, 0, 0, 220)) # black, mostly opaque
        painter.setPen(QPen(QColor(100, 100, 100), 1.5)) # grey border
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.drawRoundedRect(rect, 4, 4)
        painter.restore()
        
        # Draw text
        super().paint(painter, option, widget)

class HighlightItem(QGraphicsRectItem):
    """A semi-transparent coloured rectangle used as a text highlighter."""
    def __init__(self, rect, color):
        super().__init__(rect)
        self.type_str = "highlight"
        self.highlight_color = color
        self.setFlags(
            QGraphicsRectItem.GraphicsItemFlag.ItemIsMovable |
            QGraphicsRectItem.GraphicsItemFlag.ItemIsSelectable |
            QGraphicsRectItem.GraphicsItemFlag.ItemSendsGeometryChanges
        )
        self.setAcceptHoverEvents(True)
        self.setZValue(0.5)   # above PDF background, below other elements
        self.resizing = False
        self.handle_size = 3
        self.comment_text = ""
        self.comment_box = None
        self.comment_line = None
        self._pre_interaction_state = None
        self._orig_pos_snap = None
        self._orig_rect_snap = None
        self._apply_color(color)

    def _apply_color(self, color):
        self.highlight_color = color
        fill = QColor(color)
        fill.setAlpha(80)           # ~31 % opacity
        self.setBrush(fill)
        border = QColor(color)
        border.setAlpha(160)
        self.setPen(QPen(border, 1.5))
        
        if self.comment_line:
            self.comment_line.setPen(QPen(border, 2))

    def set_comment(self, text):
        self.comment_text = text
        sc = self.scene()
        if sc is None:
            return
        if not text:
            if self.comment_box:
                if self.comment_box.scene() == sc:
                    sc.removeItem(self.comment_box)
                self.comment_box = None
            if self.comment_line:
                if self.comment_line.scene() == sc:
                    sc.removeItem(self.comment_line)
                self.comment_line = None
            return

        if not self.comment_box:
            # We will create it with dummy width and update it later
            self.comment_box = CommentBoxItem(text, 100, parent_highlight=self)
            sc.addItem(self.comment_box)
        else:
            self.comment_box.original_text = text
        if not self.comment_line:
            self.comment_line = QGraphicsLineItem()
            border = QColor(self.highlight_color)
            border.setAlpha(160)
            self.comment_line.setPen(QPen(border, 2))
            sc.addItem(self.comment_line)
            
        self.update_comment_position()

    def update_comment_position(self):
        if not self.comment_box or not self.comment_line: return
        if not self.scene() or not self.scene().views(): return
        
        view = self.scene().views()[0]
        # Calculate the absolute scene position of the highlight's bottom-right first
        scene_bottom_right = self.mapToScene(self.rect().bottomRight())
        max_pdf_x = 800  # fallback
        editor = getattr(view, 'parent_editor', None)
        if editor and hasattr(editor, 'pdf_bg_items') and editor.pdf_bg_items:
            page_info = None
            if hasattr(editor, '_get_page_for_y_nearest'):
                page_info = editor._get_page_for_y_nearest(scene_bottom_right.y())
            elif hasattr(editor, 'get_page_for_y'):
                page_info = editor.get_page_for_y(scene_bottom_right.y())
            if page_info is not None and 0 <= page_info['page_num'] < len(editor.pdf_bg_items):
                max_pdf_x = editor.pdf_bg_items[page_info['page_num']].sceneBoundingRect().right()
            else:
                max_pdf_x = editor.pdf_bg_items[0].sceneBoundingRect().right()
            
        # User requirements: max width 22.5%, 1% right margin inside the PDF
        max_box_width = max_pdf_x * 0.225
        margin_right = max_pdf_x * 0.01
        
        # Re-evaluate text wrapping based on new max_width
        self.comment_box.wrap_to_width(max_box_width)
        box_width = self.comment_box.boundingRect().width()
        # Target position: X = right edge - margin - box width, Y = bottom right Y of highlight
        target_x = max_pdf_x - margin_right - box_width
        target_y = scene_bottom_right.y()
        
        self.comment_box.setPos(target_x, target_y)
        
        # Strictly horizontal line from highlight bottom-right to comment box left edge
        self.comment_line.setLine(scene_bottom_right.x(), scene_bottom_right.y(), target_x, scene_bottom_right.y())

    def itemChange(self, change, value):
        if change == QGraphicsRectItem.GraphicsItemChange.ItemPositionHasChanged:
            self.update_comment_position()
        return super().itemChange(change, value)

    def get_handle_size(self):
        if self.scene() and self.scene().views():
            zoom = getattr(self.scene().views()[0].parent_editor, 'view_zoom', 1.0)
            if zoom > 0:
                return max(3.0, min(12.0, 6.0 / zoom))
        return 4.0

    def hoverMoveEvent(self, event):
        editor = None
        if self.scene() and self.scene().views():
            editor = self.scene().views()[0].parent_editor
        if (editor and editor.current_tool is not None) or not self.isSelected():
            self.unsetCursor()
            super().hoverMoveEvent(event)
            return

        r = self.rect()
        h = self.get_handle_size()
        pos = event.pos()
        if pos.x() >= r.right() - h and pos.y() >= r.bottom() - h:
            self.setCursor(Qt.CursorShape.SizeFDiagCursor)
        else:
            self.setCursor(Qt.CursorShape.ArrowCursor)
        super().hoverMoveEvent(event)

    def hoverLeaveEvent(self, event):
        self.unsetCursor()
        super().hoverLeaveEvent(event)

    def mousePressEvent(self, event):
        editor = None
        if self.scene() and self.scene().views():
            editor = self.scene().views()[0].parent_editor
            if hasattr(editor, 'floating_menu'):
                editor.floating_menu.hide()

        if event.button() == Qt.MouseButton.RightButton:
            if editor and hasattr(editor, 'save_to_history'):
                editor.save_to_history()
            sc = self.scene()
            if sc:
                if self.comment_box and self.comment_box.scene() == sc:
                    sc.removeItem(self.comment_box)
                if self.comment_line and self.comment_line.scene() == sc:
                    sc.removeItem(self.comment_line)
                sc.removeItem(self)
            event.accept()
            return

        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return

        was_selected = self.isSelected()
        if editor and hasattr(editor, '_capture_history_snapshot'):
            self._pre_interaction_state = editor._capture_history_snapshot()
        else:
            self._pre_interaction_state = None
        self._orig_pos_snap = QPointF(self.pos())
        self._orig_rect_snap = QRectF(self.rect())

        if editor and hasattr(editor, 'bring_to_front'):
            editor.bring_to_front(self)

        super().mousePressEvent(event)
        r = self.rect()
        h = self.get_handle_size()
        if was_selected and event.pos().x() >= r.right() - h and event.pos().y() >= r.bottom() - h:
            self.resizing = True
            self.orig_rect = QRectF(r)
            self.orig_scene_pos = event.scenePos()
            event.accept()
        else:
            self.resizing = False

    def mouseMoveEvent(self, event):
        if self.resizing:
            diff = event.scenePos() - self.orig_scene_pos
            new_w = max(10.0, self.orig_rect.width() + diff.x())
            new_h = max(10.0, self.orig_rect.height() + diff.y())
            self.setRect(QRectF(self.orig_rect.x(), self.orig_rect.y(), new_w, new_h))
            self.update_comment_position()
            event.accept()
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        editor = None
        if self.scene() and self.scene().views():
            editor = self.scene().views()[0].parent_editor

        if self.resizing:
            self.resizing = False
            event.accept()
        else:
            super().mouseReleaseEvent(event)

        changed = (
            self._orig_pos_snap is not None and self.pos() != self._orig_pos_snap
        ) or (
            self._orig_rect_snap is not None and self.rect() != self._orig_rect_snap
        )
        if changed and self._pre_interaction_state is not None and editor and hasattr(editor, '_commit_history_snapshot'):
            editor._commit_history_snapshot(self._pre_interaction_state)
        self._pre_interaction_state = None
        self._orig_pos_snap = None
        self._orig_rect_snap = None

        if editor and hasattr(editor, 'show_floating_menu') and self.isSelected():
            editor.show_floating_menu()

    def paint(self, painter, option, widget=None):
        state = option.state
        option.state &= ~QStyle.StateFlag.State_Selected
        super().paint(painter, option, widget)
        option.state = state

        if self.isSelected():
            r = self.rect()
            pen_width = 2.0
            painter.setPen(QPen(QColor(0, 120, 215), pen_width, Qt.PenStyle.DashLine))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(r.adjusted(pen_width/2, pen_width/2, -pen_width/2, -pen_width/2))
            h = self.get_handle_size()
            painter.setBrush(QColor(0, 120, 215))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRect(QRectF(r.right() - h, r.bottom() - h, h, h))


class MovablePixmapItem(QGraphicsPixmapItem):
    def __init__(self, pixmap, img_path=None, item_type="image"):
        super().__init__(pixmap)
        self.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
        self.setFlags(QGraphicsPixmapItem.GraphicsItemFlag.ItemIsMovable | 
                      QGraphicsPixmapItem.GraphicsItemFlag.ItemIsSelectable |
                      QGraphicsPixmapItem.GraphicsItemFlag.ItemSendsGeometryChanges)
        self.setAcceptHoverEvents(True)
        self.resizing = False
        self.handle_size = 3
        self.img_path = img_path
        self.type_str = item_type
        self.scale_x = 1.0
        self.scale_y = 1.0
        self._rot_angle = 0.0
        self._pre_interaction_state = None
        self._orig_pos_snap = None
        self._orig_scale_x_snap = None
        self._orig_scale_y_snap = None

    def _update_transform(self):
        origin = self.transformOriginPoint()
        ox, oy = origin.x(), origin.y()
        t = QTransform()
        t.translate(ox, oy)
        t.rotate(self._rot_angle)
        t.scale(self.scale_x, self.scale_y)
        t.translate(-ox, -oy)
        self.setTransform(t)

    def rotation(self):
        return self._rot_angle

    def setRotation(self, angle):
        self._rot_angle = float(angle)
        super().setRotation(0.0)
        self._update_transform()

    def setTransformOriginPoint(self, *args):
        if len(args) == 1:
            pt = QPointF(args[0])
        elif len(args) == 2:
            pt = QPointF(float(args[0]), float(args[1]))
        else:
            raise TypeError("setTransformOriginPoint expects (QPointF) or (x, y)")
        super().setTransformOriginPoint(pt)
        self._update_transform()

    def setScale(self, scale):
        self.scale_x = float(scale)
        self.scale_y = float(scale)
        self._update_transform()

    def setScaleXY(self, sx, sy):
        self.scale_x = float(sx)
        self.scale_y = float(sy)
        self._update_transform()

    def get_handle_size(self):
        scale = max(self.scale_x, self.scale_y)
        if scale <= 0: scale = 1.0
        return 3.0 / scale

    def get_handle_margins(self):
        sx = self.scale_x if self.scale_x > 0 else 1.0
        sy = self.scale_y if self.scale_y > 0 else 1.0
        base_px = 4.0
        if self.scene() and self.scene().views():
            zoom = getattr(self.scene().views()[0].parent_editor, 'view_zoom', 1.0)
            if zoom > 0:
                base_px = max(3.0, min(12.0, 6.0 / zoom))
        return (base_px / sx, base_px / sy)

    def get_handle_area(self, pos):
        rect = self.boundingRect()
        if rect.width() <= 0 or rect.height() <= 0:
            return None
        hx, hy = self.get_handle_margins()
        hx = min(hx, rect.width() * 0.45)
        hy = min(hy, rect.height() * 0.45)
        x, y = pos.x(), pos.y()
        in_right = x >= rect.right() - hx
        in_bottom = y >= rect.bottom() - hy
        
        if in_right and in_bottom:
            return "corner"
        elif in_right:
            return "right"
        elif in_bottom:
            return "bottom"
        return None

    def redraw(self):
        if not hasattr(self, 'color'): return
        self.prepareGeometryChange()
        bw = getattr(self, 'border_width', 3)
        if self.type_str == "check":
            pixmap = QPixmap(30, 30)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.drawLine(5, 15, 12, 25)
            painter.drawLine(12, 25, 28, 5)
            painter.end()
            self.setPixmap(pixmap)
        elif self.type_str == "cross":
            pixmap = QPixmap(30, 30)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.drawLine(5, 5, 25, 25)
            painter.drawLine(25, 5, 5, 25)
            painter.end()
            self.setPixmap(pixmap)
        elif self.type_str in ["rect", "circle", "triangle"]:
            pixmap = QPixmap(60, 60)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if getattr(self, 'filled', False):
                painter.setBrush(self.color)
            else:
                painter.setBrush(Qt.BrushStyle.NoBrush)
            if self.type_str == "rect":
                painter.drawRect(5, 5, 50, 50)
            elif self.type_str == "circle":
                painter.drawEllipse(5, 5, 50, 50)
            elif self.type_str == "triangle":
                poly = QPolygonF([QPointF(30, 5), QPointF(55, 55), QPointF(5, 55)])
                painter.drawPolygon(poly)
            painter.end()
            self.setPixmap(pixmap)
        elif self.type_str == "line":
            pixmap = QPixmap(60, 60)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.drawLine(5, 30, 55, 30)
            painter.end()
            self.setPixmap(pixmap)
        elif self.type_str == "brush":
            if hasattr(self, 'drawing_points') and self.drawing_points:
                pad = bw + 2.0
                min_x = min(p[0] for p in self.drawing_points)
                max_x = max(p[0] for p in self.drawing_points)
                min_y = min(p[1] for p in self.drawing_points)
                max_y = max(p[1] for p in self.drawing_points)
                existing_pm = self.pixmap()
                has_existing = (not existing_pm.isNull() and existing_pm.width() > 0 and existing_pm.height() > 0)
                if (
                    has_existing
                    and min_x >= pad - 0.5
                    and min_y >= pad - 0.5
                    and max_x + pad <= existing_pm.width() + 0.5
                    and max_y + pad <= existing_pm.height() + 0.5
                ):
                    w = existing_pm.width()
                    h = existing_pm.height()
                else:
                    old_anchor = self.mapToScene(QPointF(min_x, min_y)) if has_existing and self.scene() else None
                    dx = max(0.0, pad - min_x)
                    dy = max(0.0, pad - min_y)
                    if dx > 0.0 or dy > 0.0:
                        self.drawing_points = [(p[0] + dx, p[1] + dy) for p in self.drawing_points]
                        min_x += dx
                        max_x += dx
                        min_y += dy
                        max_y += dy
                    req_w = max(1, int(math.ceil(max_x + pad)))
                    req_h = max(1, int(math.ceil(max_y + pad)))
                    w = max(existing_pm.width(), req_w) if has_existing else req_w
                    h = max(existing_pm.height(), req_h) if has_existing else req_h
                    pixmap = QPixmap(w, h)
                    pixmap.fill(Qt.GlobalColor.transparent)
                    painter = QPainter(pixmap)
                    pen = QPen(self.color, bw, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
                    painter.setPen(pen)
                    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                    path = QPainterPath()
                    for i, p in enumerate(self.drawing_points):
                        if i == 0:
                            path.moveTo(p[0], p[1])
                        else:
                            path.lineTo(p[0], p[1])
                    painter.drawPath(path)
                    painter.end()
                    self.setPixmap(pixmap)
                    if old_anchor is not None:
                        new_anchor = self.mapToScene(QPointF(min_x, min_y))
                        self.setPos(self.pos() + (old_anchor - new_anchor))
                    return
                pixmap = QPixmap(w, h)
                pixmap.fill(Qt.GlobalColor.transparent)
                painter = QPainter(pixmap)
                pen = QPen(self.color, bw, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
                painter.setPen(pen)
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                path = QPainterPath()
                for i, p in enumerate(self.drawing_points):
                    if i == 0:
                        path.moveTo(p[0], p[1])
                    else:
                        path.lineTo(p[0], p[1])
                painter.drawPath(path)
                painter.end()
                self.setPixmap(pixmap)

    def shape(self):
        path = QPainterPath()
        path.addRect(self.boundingRect())
        return path

    def hoverMoveEvent(self, event):
        editor = None
        if self.scene() and self.scene().views():
            editor = self.scene().views()[0].parent_editor
        if (editor and editor.current_tool is not None) or not self.isSelected():
            self.unsetCursor()
            super().hoverMoveEvent(event)
            return

        area = self.get_handle_area(event.pos())
        if area == "corner":
            self.setCursor(Qt.CursorShape.SizeFDiagCursor)
        elif area == "right":
            self.setCursor(Qt.CursorShape.SizeHorCursor)
        elif area == "bottom":
            self.setCursor(Qt.CursorShape.SizeVerCursor)
        else:
            self.setCursor(Qt.CursorShape.ArrowCursor)
        super().hoverMoveEvent(event)

    def hoverLeaveEvent(self, event):
        self.unsetCursor()
        super().hoverLeaveEvent(event)

    def mousePressEvent(self, event):
        editor = None
        if self.scene() and self.scene().views():
            editor = self.scene().views()[0].parent_editor
            if hasattr(editor, 'floating_menu'):
                editor.floating_menu.hide()

        if event.button() == Qt.MouseButton.RightButton:
            if editor and hasattr(editor, 'save_to_history'):
                editor.save_to_history()
            if self.scene():
                self.scene().removeItem(self)
            event.accept()
            return

        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return

        was_selected = self.isSelected()
        if editor and hasattr(editor, '_capture_history_snapshot'):
            self._pre_interaction_state = editor._capture_history_snapshot()
        else:
            self._pre_interaction_state = None
        self._orig_pos_snap = QPointF(self.pos())
        self._orig_scale_x_snap = self.scale_x
        self._orig_scale_y_snap = self.scale_y

        if editor and hasattr(editor, 'bring_to_front'):
            editor.bring_to_front(self)

        super().mousePressEvent(event)

        area = self.get_handle_area(event.pos()) if was_selected else None
        if area:
            self.setSelected(True)
            self.resizing = True
            self.resize_mode = area
            self.orig_scale_x = self.scale_x
            self.orig_scale_y = self.scale_y
            self.orig_scene_pos = event.scenePos()
            self.orig_top_left_scene = self.mapToScene(QPointF(0, 0))
            event.accept()
        else:
            self.resizing = False

    def mouseMoveEvent(self, event):
        if self.resizing:
            rect = self.boundingRect()
            if rect.width() <= 0 or rect.height() <= 0:
                event.accept()
                return
            diff = event.scenePos() - self.orig_scene_pos
            # Map the scene diff to the item's local rotation orientation
            trans = QTransform().rotate(-self.rotation())
            local_diff = trans.map(diff)
            
            orig_scene_width = rect.width() * self.orig_scale_x
            orig_scene_height = rect.height() * self.orig_scale_y
            if orig_scene_width <= 0 or orig_scene_height <= 0:
                event.accept()
                return
            
            new_scale_x = self.orig_scale_x
            new_scale_y = self.orig_scale_y
            
            if self.resize_mode == "corner":
                new_scene_width = orig_scene_width + local_diff.x()
                if new_scene_width > 10:
                    scale_factor = new_scene_width / orig_scene_width
                    new_scale_x = self.orig_scale_x * scale_factor
                    new_scale_y = self.orig_scale_y * scale_factor
            elif self.resize_mode == "right":
                new_scene_width = orig_scene_width + local_diff.x()
                if new_scene_width > 10:
                    new_scale_x = new_scene_width / rect.width()
            elif self.resize_mode == "bottom":
                new_scene_height = orig_scene_height + local_diff.y()
                if new_scene_height > 10:
                    new_scale_y = new_scene_height / rect.height()
                    
            self.setScaleXY(new_scale_x, new_scale_y)
            if hasattr(self, 'orig_top_left_scene'):
                delta_tl = self.orig_top_left_scene - self.mapToScene(QPointF(0, 0))
                self.setPos(self.pos() + delta_tl)
            event.accept()
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        editor = None
        if self.scene() and self.scene().views():
            editor = self.scene().views()[0].parent_editor

        if self.resizing:
            self.resizing = False
            if editor and hasattr(editor, 'last_scales'):
                # Save the max scale to use for new items
                editor.last_scales[self.type_str] = max(self.scale_x, self.scale_y)
            event.accept()
        else:
            super().mouseReleaseEvent(event)

        changed = (
            self._orig_pos_snap is not None and self.pos() != self._orig_pos_snap
        ) or (
            self._orig_scale_x_snap is not None and self.scale_x != self._orig_scale_x_snap
        ) or (
            self._orig_scale_y_snap is not None and self.scale_y != self._orig_scale_y_snap
        )
        if changed and self._pre_interaction_state is not None and editor and hasattr(editor, '_commit_history_snapshot'):
            editor._commit_history_snapshot(self._pre_interaction_state)
        self._pre_interaction_state = None
        self._orig_pos_snap = None
        self._orig_scale_x_snap = None
        self._orig_scale_y_snap = None

        if editor and hasattr(editor, 'show_floating_menu') and self.isSelected():
            editor.show_floating_menu()

    def paint(self, painter, option, widget=None):
        state = option.state
        option.state &= ~QStyle.StateFlag.State_Selected
        super().paint(painter, option, widget)
        option.state = state
        
        if self.isSelected():
            scale_x = self.scale_x if self.scale_x > 0 else 1.0
            scale_y = self.scale_y if self.scale_y > 0 else 1.0
            
            # Use inverse scaling for the pen so the border looks uniform
            painter.save()
            painter.setTransform(QTransform().scale(1/scale_x, 1/scale_y), True)
            
            rect = self.boundingRect()
            scaled_rect = QRectF(rect.x() * scale_x, rect.y() * scale_y, 
                                 rect.width() * scale_x, rect.height() * scale_y)
            
            pen_width = 2.0
            painter.setPen(QPen(QColor(0, 120, 215), pen_width, Qt.PenStyle.DashLine))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(scaled_rect.adjusted(pen_width/2, pen_width/2, -pen_width/2, -pen_width/2))
            
            h_size = 3.0
            painter.setBrush(QColor(0, 120, 215))
            painter.setPen(Qt.PenStyle.NoPen)
            
            # Corner
            painter.drawRect(QRectF(scaled_rect.right() - h_size, scaled_rect.bottom() - h_size, h_size, h_size))
            # Right edge
            painter.drawRect(QRectF(scaled_rect.right() - h_size, scaled_rect.center().y() - h_size/2, h_size, h_size))
            # Bottom edge
            painter.drawRect(QRectF(scaled_rect.center().x() - h_size/2, scaled_rect.bottom() - h_size, h_size, h_size))
            
            painter.restore()

class FloatingMenu(QWidget):
    def __init__(self, editor):
        super().__init__(editor.view)
        self.editor = editor
        self.layout = QHBoxLayout(self)
        self.layout.setContentsMargins(4, 4, 4, 4)
        self.layout.setSpacing(4)
        self.setStyleSheet("""
            QWidget {
                background-color: #252526;
                border: 1px solid #3e3e42;
                border-radius: 6px;
            }
            QPushButton {
                background-color: #333333;
                border: 1px solid #3e3e42;
                border-radius: 4px;
                padding: 4px 8px;
                font-size: 14px;
                color: #cccccc;
            }
            QPushButton:hover { background-color: #3e3e42; color: #ffffff; }
            QPushButton:pressed { background-color: #007acc; color: #ffffff; }
        """)
        self.btn_comment = QPushButton("💬")
        self.btn_comment.setToolTip("Add/Edit Comment")
        self.btn_comment.clicked.connect(self.editor.add_comment_to_selected)
        self.layout.addWidget(self.btn_comment)
        
        self.btn_color = QPushButton("🎨")
        self.btn_color.setToolTip("Change Color")
        self.btn_color.clicked.connect(self.editor.change_selected_color)
        self.layout.addWidget(self.btn_color)
        
        self.btn_fill = QPushButton("🟩")
        self.btn_fill.setToolTip("Toggle Fill")
        self.btn_fill.clicked.connect(self.editor.toggle_selected_fill)
        self.layout.addWidget(self.btn_fill)
        
        self.btn_duplicate = QPushButton("📋")
        self.btn_duplicate.setToolTip("Duplicate Item (Copy)")
        self.btn_duplicate.clicked.connect(self.editor.duplicate_selected)
        self.layout.addWidget(self.btn_duplicate)
        
        self.btn_delete = QPushButton("🗑️")
        self.btn_delete.setToolTip("Delete Item")
        self.btn_delete.clicked.connect(self.editor.delete_selected)
        self.layout.addWidget(self.btn_delete)

        for btn in (self.btn_comment, self.btn_color, self.btn_fill, self.btn_duplicate, self.btn_delete):
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        
        # Give the floating menu its own cursor so it doesn't inherit the view's crosshair
        self.setCursor(Qt.CursorShape.ArrowCursor)
        
        self.hide()

    def show_for_item(self, item):
        type_str = getattr(item, 'type_str', None)
        if not type_str:
            self.hide()
            return
        self.btn_comment.setVisible(type_str == "highlight")
        self.btn_color.setVisible(type_str in ["text", "check", "cross", "rect", "circle", "triangle", "line", "brush", "highlight"])
        self.btn_fill.setVisible(type_str in ["rect", "circle", "triangle"])
        
        if type_str in ["rect", "circle", "triangle"]:
            filled = getattr(item, 'filled', False)
            self.btn_fill.setText("🟩" if filled else "⬛")
            
        self.adjustSize()
        self.show()

def create_arrow_icon(direction, color='#cccccc', disabled_color='#555555', active_color='#ffffff', size=16):
    path = QPainterPath()
    if direction == 'left':
        path.moveTo(13, 8)
        path.lineTo(3.5, 8)
        path.moveTo(7.5, 4)
        path.lineTo(3.5, 8)
        path.lineTo(7.5, 12)
    elif direction == 'right':
        path.moveTo(3, 8)
        path.lineTo(12.5, 8)
        path.moveTo(8.5, 4)
        path.lineTo(12.5, 8)
        path.lineTo(8.5, 12)
        
    icon = QIcon()
    for col, mode in [(color, QIcon.Mode.Normal), (disabled_color, QIcon.Mode.Disabled), (active_color, QIcon.Mode.Active)]:
        pix = QPixmap(size, size)
        pix.fill(Qt.GlobalColor.transparent)
        p = QPainter(pix)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(col), 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.drawPath(path)
        p.end()
        icon.addPixmap(pix, mode, QIcon.State.Off)
    return icon

class SearchHighlightItem(QGraphicsRectItem):
    def __init__(self, rect, is_active=False):
        super().__init__(rect)
        self.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.setAcceptHoverEvents(False)
        self.setFlags(QGraphicsRectItem.GraphicsItemFlag(0))
        self.is_active = is_active
        self.update_style()

    def set_active(self, is_active):
        if self.is_active != is_active:
            self.is_active = is_active
            self.update_style()
            self.update()

    def update_style(self):
        if self.is_active:
            self.setZValue(5001.0)
            self._fill_color = QColor(255, 140, 0, 190)
            self._border_color = QColor(230, 70, 0, 255)
            self._border_width = 2
        else:
            self.setZValue(5000.0)
            self._fill_color = QColor(255, 235, 59, 130)
            self._border_color = QColor(230, 180, 0, 180)
            self._border_width = 1

    def paint(self, painter, option, widget=None):
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(self._border_color, self._border_width)
        pen.setCosmetic(True)
        painter.setPen(pen)
        painter.setBrush(self._fill_color)
        painter.drawRoundedRect(self.rect(), 2.0, 2.0)
        painter.restore()


class SearchLineEdit(QLineEdit):
    def __init__(self, parent_editor=None):
        super().__init__()
        self.parent_editor = parent_editor

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.clear()
            self.clearFocus()
            if self.parent_editor and hasattr(self.parent_editor, 'view'):
                self.parent_editor.view.setFocus()
            event.accept()
            return
        elif event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if self.parent_editor:
                timer = getattr(self.parent_editor, '_search_debounce_timer', None)
                if timer is not None and timer.isActive():
                    timer.stop()
                    self.parent_editor.perform_search()
                    event.accept()
                    return
                if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                    self.parent_editor.search_prev()
                else:
                    self.parent_editor.search_next()
            event.accept()
            return
        super().keyPressEvent(event)


class PDFGraphicsView(QGraphicsView):
    def __init__(self, scene, parent=None):
        super().__init__(scene, parent)
        self.setRenderHints(
            QPainter.RenderHint.Antialiasing
            | QPainter.RenderHint.TextAntialiasing
            | QPainter.RenderHint.SmoothPixmapTransform
        )
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setMouseTracking(True)
        self.parent_editor = parent

    def mouseMoveEvent(self, event):
        super().mouseMoveEvent(event)
        scene_pos = self.mapToScene(event.pos())
        
        if self.parent_editor.current_tool == "brush" and getattr(self.parent_editor, 'is_drawing', False):
            self.parent_editor.continue_drawing(scene_pos)
            event.accept()
            return

        if self.parent_editor.current_tool == "highlight" and getattr(self.parent_editor, 'highlight_drag_start', None) is not None:
            self.parent_editor.update_highlight_preview(scene_pos)
            event.accept()
            return
            
        if self.parent_editor.current_tool and self.parent_editor.ghost_item:
            rect = self.parent_editor.ghost_item.boundingRect()
            scale = self.parent_editor.ghost_item.scale()
            if self.parent_editor.current_tool == "text":
                self.parent_editor.ghost_item.setPos(scene_pos.x(), scene_pos.y())
            else:
                self.parent_editor.ghost_item.setPos(scene_pos.x() - (rect.width()*scale) / 2, scene_pos.y() - (rect.height()*scale) / 2)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.parent_editor:
            if hasattr(self.parent_editor, 'show_floating_menu'):
                self.parent_editor.show_floating_menu()
            if self.parent_editor.doc and self.parent_editor.pdf_bg_items and hasattr(self.parent_editor, '_zoom_rerender_timer'):
                self.parent_editor._zoom_rerender_timer.start(80)

    def wheelEvent(self, event: QWheelEvent):
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            dy = event.angleDelta().y()
            if dy > 0:
                self.parent_editor.zoom_in()
            elif dy < 0:
                self.parent_editor.zoom_out()
            event.accept()
        else:
            super().wheelEvent(event)

    def mousePressEvent(self, event):
        if self.parent_editor.current_tool:
            if event.button() == Qt.MouseButton.LeftButton:
                scene_pos = self.mapToScene(event.pos())
                if self.parent_editor.current_tool == "brush":
                    self.parent_editor.start_drawing(scene_pos)
                elif self.parent_editor.current_tool == "highlight":
                    self.parent_editor.start_highlight(scene_pos)
                else:
                    self.parent_editor.apply_tool(scene_pos)
                event.accept()
                return
            elif event.button() == Qt.MouseButton.RightButton:
                self.parent_editor.cancel_active_tool()
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if self.parent_editor.current_tool == "brush" and getattr(self.parent_editor, 'is_drawing', False):
            if event.button() == Qt.MouseButton.LeftButton:
                self.parent_editor.finish_drawing()
                event.accept()
                return
        if self.parent_editor.current_tool == "highlight" and getattr(self.parent_editor, 'highlight_drag_start', None) is not None:
            if event.button() == Qt.MouseButton.LeftButton:
                scene_pos = self.mapToScene(event.pos())
                self.parent_editor.finish_highlight(scene_pos)
                event.accept()
                return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            if (
                self.parent_editor.current_tool
                or getattr(self.parent_editor, 'is_drawing', False)
                or getattr(self.parent_editor, 'highlight_drag_start', None) is not None
            ):
                self.parent_editor.cancel_active_tool()
                event.accept()
                return
            elif hasattr(self.parent_editor, 'search_input') and self.parent_editor.search_input.text():
                self.parent_editor.search_input.clear()
                event.accept()
                return

        if event.key() == Qt.Key.Key_Delete:
            self.parent_editor.delete_selected()
            event.accept()
            return

        # Arrow keys: move selected element by 1px, otherwise scroll
        if event.key() in (Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Up, Qt.Key.Key_Down):
            selected = [
                item for item in self.scene().selectedItems()
                if item.flags() & item.GraphicsItemFlag.ItemIsMovable
            ]
            if selected:
                self.parent_editor._save_history_coalesced("nudge")
                dx, dy = 0, 0
                if event.key() == Qt.Key.Key_Left:
                    dx = -1
                elif event.key() == Qt.Key.Key_Right:
                    dx = 1
                elif event.key() == Qt.Key.Key_Up:
                    dy = -1
                elif event.key() == Qt.Key.Key_Down:
                    dy = 1
                moved_text = False
                for item in selected:
                    item.moveBy(dx, dy)
                    if isinstance(item, MovableTextItem):
                        moved_text = True
                if hasattr(self.parent_editor, 'show_floating_menu'):
                    self.parent_editor.show_floating_menu()
                if moved_text and hasattr(self.parent_editor, 'schedule_search_refresh_if_active'):
                    self.parent_editor.schedule_search_refresh_if_active()
                event.accept()
                return

        super().keyPressEvent(event)

class PDFEditor(QMainWindow):
    def __init__(self, skip_first_run=False):
        super().__init__()
        self.setWindowTitle("Minimal PDF Editor")
        self.setGeometry(100, 100, 1024, 768)
        self.setWindowState(Qt.WindowState.WindowMaximized)
        self.setWindowIcon(self.create_app_icon())
        
        self.settings = QSettings("MyCompany", "PDFEditorApp")
        
        # Checkbox "Add date to filename" (default: True)
        self.add_date_to_filename = self.settings.value("add_date_to_filename", True, type=bool)
        
        # Load build version info
        self.build_info = {"version": DEFAULT_APP_VERSION, "build_number": "Unknown", "year": "2026"}
        try:
            version_file = resource_path("version.json")
            if os.path.exists(version_file):
                with open(version_file, "r", encoding="utf-8-sig") as f:
                    loaded_info = json.load(f)
                    if isinstance(loaded_info, dict):
                        self.build_info.update(loaded_info)
        except Exception as e:
            logger.error(f"Failed to load version.json: {e}")
        
        self.doc = None
        self.original_pdf_bytes = None
        self.original_filename = None
        self.pages_modified = False
        self.current_tool = None
        self.ghost_item = None
        self.last_scales = {}
        self.highlight_color = QColor(255, 235, 0)  # default: yellow
        self.highlight_drag_start = None
        self.highlight_preview_item = None
        self.mark_color = QColor(Qt.GlobalColor.black)
        self.shape_filled = False

        # Search state
        self.search_matches = []
        self.current_search_index = -1
        self.search_highlight_items = []
        self._search_truncated = False
        self._search_debounce_timer = QTimer(self)
        self._search_debounce_timer.setSingleShot(True)
        self._search_debounce_timer.setInterval(180)
        self._search_debounce_timer.timeout.connect(self.perform_search)
        
        # Undo/Redo history
        self.undo_stack = []
        self.redo_stack = []
        self.max_history = 254
        self._pixmap_png_cache = OrderedDict()
        self._history_coalesce_key = None
        self._history_coalesce_timer = QTimer(self)
        self._history_coalesce_timer.setSingleShot(True)
        self._history_coalesce_timer.setInterval(400)
        self._history_coalesce_timer.timeout.connect(self._reset_history_coalesce)
        
        # Z-order counters to manage stacking
        self.z_highlight = 10.0
        self.z_general = 100.0
        self.z_comment = 1000.0
        self.shape_border_width = 3
        self.is_drawing = False
        self.current_drawing_points = []
        self.current_drawing_path = None
        
        raw_app_data = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppDataLocation)
        legacy_nested_sig = os.path.join(raw_app_data, "MinimalPDFEditor", "signature.png")
        if os.path.basename(os.path.normpath(raw_app_data)).lower() == "minimalpdfeditor":
            app_data_dir = raw_app_data
        else:
            app_data_dir = os.path.join(raw_app_data, "MinimalPDFEditor")
        os.makedirs(app_data_dir, exist_ok=True)
        self.signature_path = os.path.join(app_data_dir, "signature.png")
        
        # Check if custom path stored in settings exists
        saved_sig = self.settings.value("signature_path", "")
        if saved_sig and os.path.exists(saved_sig):
            self.signature_path = saved_sig
        elif not os.path.exists(self.signature_path):
            # Fallback search across legacy nested/script/exe directories to migrate existing signature
            candidate_paths = [
                legacy_nested_sig,
                os.path.join(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation), "signature.png"),
                os.path.join(os.path.expanduser("~"), "AppData", "Local", "main", "signature.png"),
                os.path.join(os.path.expanduser("~"), "AppData", "Local", "python", "signature.png"),
                os.path.join(os.path.expanduser("~"), "AppData", "Local", "Minimal_PDF_Editor", "signature.png"),
                os.path.join(os.path.dirname(__file__), "signature.png")
            ]
            for candidate in candidate_paths:
                if os.path.exists(candidate) and os.path.abspath(candidate) != os.path.abspath(self.signature_path):
                    try:
                        shutil.copy2(candidate, self.signature_path)
                        logger.info(f"Restored existing signature from {candidate}")
                        break
                    except Exception as e:
                        logger.error(f"Failed copying candidate signature: {e}")
        
        self.page_rects = [] # stores (page_num, start_y, height)
        self.pdf_bg_items = []
        self._rendered_pdf_scale = None
        self._page_rendered_scales = {}
        self._hires_page_lru = OrderedDict()
        self._max_hires_pages = 12
        self._lowres_placeholder_scale = 0.35
        self._zoom_rerender_timer = QTimer(self)
        self._zoom_rerender_timer.setSingleShot(True)
        self._zoom_rerender_timer.timeout.connect(self.refresh_pdf_page_pixmaps)
        self.current_pdf_dir = None
        self.session_save_dir = None
        
        # Load last zoom or default to 1.0 (validated & clamped)
        try:
            loaded_zoom = float(self.settings.value("view_zoom", 1.0))
        except (TypeError, ValueError):
            loaded_zoom = 1.0
        self.view_zoom = self._clamp_zoom(loaded_zoom)
        
        # Central widget and layout
        self.central_widget = QWidget()
        self.setCentralWidget(self.central_widget)
        self.layout = QVBoxLayout(self.central_widget)
        self.layout.setContentsMargins(0, 0, 0, 0)
        self.layout.setSpacing(0)
        
        # Global Dark Theme
        self.setStyleSheet("""
            QMainWindow {
                background-color: #1e1e1e;
            }
            QGraphicsView {
                background-color: #2d2d30;
                border: none;
            }
            QToolBar {
                background-color: #252526;
                border-bottom: 1px solid #3e3e42;
                padding: 8px;
                spacing: 8px;
            }
            QPushButton {
                background-color: #333333;
                border: 1px solid #3e3e42;
                border-radius: 6px;
                padding: 6px 12px;
                font-size: 13px;
                font-weight: bold;
                color: #cccccc;
            }
            QPushButton:hover {
                background-color: #3e3e42;
                border-color: #555555;
                color: #ffffff;
            }
            QPushButton:pressed {
                background-color: #007acc;
                border-color: #007acc;
                color: #ffffff;
            }
            QPushButton:disabled {
                background-color: #2a2a2a;
                border-color: #333333;
                color: #666666;
            }
            QToolBar::separator {
                width: 2px;
                background-color: #3e3e42;
                margin: 0 8px;
            }
            QLineEdit {
                background-color: #333333;
                border: 1px solid #3e3e42;
                border-radius: 6px;
                padding: 4px 8px;
                color: #ffffff;
                font-size: 13px;
            }
            QLineEdit:hover {
                border-color: #555555;
            }
            QLineEdit:focus {
                border: 1px solid #007acc;
                background-color: #2a2d2e;
            }
            QComboBox {
                background-color: #333333;
                border: 1px solid #3e3e42;
                border-radius: 6px;
                padding: 4px 8px;
                color: #cccccc;
                font-size: 13px;
            }
            QComboBox:hover {
                border-color: #555555;
                color: #ffffff;
            }
            QComboBox QAbstractItemView {
                background-color: #252526;
                color: #cccccc;
                selection-background-color: #007acc;
                selection-color: #ffffff;
                border: 1px solid #3e3e42;
                padding: 4px;
            }
            QDoubleSpinBox {
                background-color: #333333;
                border: 1px solid #3e3e42;
                border-radius: 6px;
                padding-top: 4px;
                padding-bottom: 4px;
                padding-left: 6px;
                padding-right: 25px;
                color: #cccccc;
                font-size: 13px;
            }
            QDoubleSpinBox:hover {
                border-color: #555555;
                color: #ffffff;
            }
            QDoubleSpinBox QLineEdit {
                background: transparent;
                border: none;
                margin-right: 18px;
            }
        """)

        # Toolbar 1 (File & View)
        self.toolbar1 = QToolBar()
        self.toolbar1.setMovable(False)
        self.addToolBar(self.toolbar1)
        
        self.btn_open = QPushButton("📂 Open PDF")
        self.btn_open.clicked.connect(self.open_pdf_dialog)
        self.toolbar1.addWidget(self.btn_open)
        
        self.btn_edit = QPushButton("✏️ Edit PDF")
        self.btn_edit.clicked.connect(self.edit_pdf)
        self.toolbar1.addWidget(self.btn_edit)
        
        self.btn_save = QPushButton("💾 Save PDF")
        self.btn_save.setShortcut("Ctrl+S")
        self.btn_save.clicked.connect(self.save_pdf)
        self.toolbar1.addWidget(self.btn_save)
        
        self.btn_print = QPushButton("🖨️ Print PDF")
        self.btn_print.setShortcut("Ctrl+P")
        self.btn_print.clicked.connect(self.print_pdf)
        self.toolbar1.addWidget(self.btn_print)
        
        self.toolbar1.addSeparator()

        self.btn_undo = QPushButton("⏪ Undo")
        self.btn_undo.setToolTip("Undo (Ctrl+Z)")
        self.btn_undo.clicked.connect(self.undo)
        self.btn_undo.setEnabled(False)
        self.toolbar1.addWidget(self.btn_undo)

        self.btn_redo = QPushButton("⏩ Redo")
        self.btn_redo.setToolTip("Redo (Ctrl+Y)")
        self.btn_redo.clicked.connect(self.redo)
        self.btn_redo.setEnabled(False)
        self.toolbar1.addWidget(self.btn_redo)
        
        self.toolbar1.addSeparator()
        
        self.btn_zoom_in = QPushButton("🔍 Zoom In")
        self.btn_zoom_in.clicked.connect(self.zoom_in)
        self.toolbar1.addWidget(self.btn_zoom_in)
        
        self.btn_zoom_out = QPushButton("🔎 Zoom Out")
        self.btn_zoom_out.clicked.connect(self.zoom_out)
        self.toolbar1.addWidget(self.btn_zoom_out)
        
        self.btn_zoom_reset = QPushButton("🔄 Reset Zoom")
        self.btn_zoom_reset.clicked.connect(self.reset_zoom)
        self.toolbar1.addWidget(self.btn_zoom_reset)

        # Spacer to push search and settings to the right
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.toolbar1.addWidget(spacer)

        # Divider before search
        self.toolbar1.addSeparator()

        # Search field
        self.search_input = SearchLineEdit(self)
        self.search_input.setPlaceholderText("🔍 Find in PDF...")
        self.search_input.setToolTip("Search in PDF (Ctrl+F)")
        self.search_input.setFixedWidth(160)
        self.search_input.setFixedHeight(28)
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self.on_search_text_changed)
        self.toolbar1.addWidget(self.search_input)

        # Match count label
        self.lbl_search_count = QLabel("0 / 0")
        self.lbl_search_count.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_search_count.setStyleSheet("color: #888888; font-weight: bold; margin-left: 4px; margin-right: 4px;")
        self.lbl_search_count.setMinimumWidth(45)
        self.toolbar1.addWidget(self.lbl_search_count)

        # Previous match button
        self.btn_search_prev = QPushButton()
        self.btn_search_prev.setIcon(create_arrow_icon('left'))
        self.btn_search_prev.setIconSize(QSize(16, 16))
        self.btn_search_prev.setToolTip("Previous match (Shift+Enter / Shift+F3)")
        self.btn_search_prev.setFixedSize(30, 28)
        self.btn_search_prev.setEnabled(False)
        self.btn_search_prev.clicked.connect(self.search_prev)
        self.toolbar1.addWidget(self.btn_search_prev)

        # Next match button
        self.btn_search_next = QPushButton()
        self.btn_search_next.setIcon(create_arrow_icon('right'))
        self.btn_search_next.setIconSize(QSize(16, 16))
        self.btn_search_next.setToolTip("Next match (Enter / F3)")
        self.btn_search_next.setFixedSize(30, 28)
        self.btn_search_next.setEnabled(False)
        self.btn_search_next.clicked.connect(self.search_next)
        self.toolbar1.addWidget(self.btn_search_next)

        # Divider before settings
        self.toolbar1.addSeparator()

        self.btn_settings = QPushButton("⚙️")
        self.btn_settings.setToolTip("Settings")
        self.btn_settings.setFixedWidth(40)
        self.btn_settings.clicked.connect(self.show_settings_menu)
        self.toolbar1.addWidget(self.btn_settings)

        self.addToolBarBreak()

        # Toolbar 2 (Tools)
        self.toolbar2 = QToolBar()
        self.toolbar2.setMovable(False)
        self.addToolBar(self.toolbar2)
        
        self.btn_text = QPushButton("📝 Text")
        self.btn_text.clicked.connect(self.add_text)
        self.toolbar2.addWidget(self.btn_text)
        
        lbl_font = QLabel(" Font:")
        lbl_font.setStyleSheet("color: #cccccc; font-weight: bold; margin-left: 5px;")
        self.toolbar2.addWidget(lbl_font)
        
        self.combo_font = QComboBox()
        font_list = [
            "Courier New",
            "Consolas",
            "Monaco",
            "Liberation Mono",
            "Fira Code",
            "Arial",
            "Helvetica",
            "Segoe UI",
            "Times New Roman",
            "Georgia",
            "Verdana"
        ]
        self.combo_font.addItems(font_list)
        for idx, f_name in enumerate(font_list):
            self.combo_font.setItemData(idx, QFont(f_name, 11), Qt.ItemDataRole.FontRole)
        self.combo_font.setFixedWidth(150)
        self.combo_font.setFont(QFont("Courier New", 11))
        self.combo_font.currentTextChanged.connect(self.update_font_family)
        self.toolbar2.addWidget(self.combo_font)
        
        btn_fmt_style = """
            QPushButton {
                background-color: #333333;
                border: 1px solid #3e3e42;
                border-radius: 5px;
                color: #cccccc;
            }
            QPushButton:hover {
                background-color: #444444;
                border-color: #555555;
                color: #ffffff;
            }
            QPushButton:checked {
                background-color: #007acc;
                border-color: #0099ff;
                color: #ffffff;
                font-weight: bold;
            }
        """

        self.btn_bold = QPushButton("B")
        self.btn_bold.setCheckable(True)
        self.btn_bold.setFixedSize(32, 28)
        self.btn_bold.setToolTip("Bold")
        self.btn_bold.setStyleSheet(btn_fmt_style + " QPushButton { font-weight: bold; font-size: 14px; }")
        self.btn_bold.clicked.connect(self.toggle_bold)
        self.toolbar2.addWidget(self.btn_bold)

        self.btn_italic = QPushButton("I")
        self.btn_italic.setCheckable(True)
        self.btn_italic.setFixedSize(32, 28)
        self.btn_italic.setToolTip("Italic")
        self.btn_italic.setStyleSheet(btn_fmt_style + " QPushButton { font-style: italic; font-size: 14px; font-family: 'Times New Roman', serif; }")
        self.btn_italic.clicked.connect(self.toggle_italic)
        self.toolbar2.addWidget(self.btn_italic)

        self.btn_underline = QPushButton("U")
        self.btn_underline.setCheckable(True)
        self.btn_underline.setFixedSize(32, 28)
        self.btn_underline.setToolTip("Underline")
        self.btn_underline.setStyleSheet(btn_fmt_style + " QPushButton { text-decoration: underline; font-size: 14px; }")
        self.btn_underline.clicked.connect(self.toggle_underline)
        self.toolbar2.addWidget(self.btn_underline)
        
        lbl_spacing = QLabel(" Spacing:")
        lbl_spacing.setStyleSheet("color: #cccccc; font-weight: bold; margin-left: 5px;")
        self.toolbar2.addWidget(lbl_spacing)
        
        self.spin_spacing = QDoubleSpinBox()
        self.spin_spacing.setRange(-20.0, 50.0)
        self.spin_spacing.setValue(0.0)
        self.spin_spacing.setSingleStep(0.5)
        self.spin_spacing.setDecimals(1)
        self.spin_spacing.setFixedWidth(100)
        self.spin_spacing.valueChanged.connect(self.update_spacing)
        self.toolbar2.addWidget(self.spin_spacing)
        
        self.btn_check = QPushButton("✅ Check")
        self.btn_check.clicked.connect(self.add_check)
        self.toolbar2.addWidget(self.btn_check)
        
        self.btn_cross = QPushButton("❌ Cross")
        self.btn_cross.clicked.connect(self.add_cross)
        self.toolbar2.addWidget(self.btn_cross)
        
        self.toolbar2.addSeparator()
        
        self.btn_rect = QPushButton("⬛ Rect")
        self.btn_rect.clicked.connect(self.add_rect)
        self.toolbar2.addWidget(self.btn_rect)
        
        self.btn_circle = QPushButton("⭕ Circle")
        self.btn_circle.clicked.connect(self.add_circle)
        self.toolbar2.addWidget(self.btn_circle)
        
        self.btn_triangle = QPushButton("🔺 Triangle")
        self.btn_triangle.clicked.connect(self.add_triangle)
        self.toolbar2.addWidget(self.btn_triangle)
        
        self.btn_line = QPushButton("➖ Line")
        self.btn_line.clicked.connect(self.add_line)
        self.toolbar2.addWidget(self.btn_line)
        
        self.btn_brush = QPushButton("🖌️ Brush")
        self.btn_brush.clicked.connect(self.add_brush)
        self.toolbar2.addWidget(self.btn_brush)
        
        self.btn_filled = QPushButton("🟩 Fill: OFF")
        self.btn_filled.clicked.connect(self.toggle_filled)
        self.btn_filled.setCheckable(True)
        self.toolbar2.addWidget(self.btn_filled)
        
        lbl_border = QLabel(" Line Width:")
        lbl_border.setStyleSheet("color: #cccccc; font-weight: bold; margin-left: 5px;")
        self.toolbar2.addWidget(lbl_border)
        
        self.spin_border = QDoubleSpinBox()
        self.spin_border.setRange(0.0, 20.0)
        self.spin_border.setValue(3.0)
        self.spin_border.setSingleStep(1.0)
        self.spin_border.setDecimals(1)
        self.spin_border.setFixedWidth(95)
        self.spin_border.valueChanged.connect(self.update_border)
        self.toolbar2.addWidget(self.spin_border)
        
        lbl_rot = QLabel(" Rotation:")
        lbl_rot.setStyleSheet("color: #cccccc; font-weight: bold; margin-left: 5px;")
        self.toolbar2.addWidget(lbl_rot)
        
        self.spin_rotation = QDoubleSpinBox()
        self.spin_rotation.setRange(-360.0, 360.0)
        self.spin_rotation.setValue(0.0)
        self.spin_rotation.setSingleStep(15.0)
        self.spin_rotation.setDecimals(1)
        self.spin_rotation.setFixedWidth(100)
        self.spin_rotation.valueChanged.connect(self.update_rotation)
        self.toolbar2.addWidget(self.spin_rotation)
        
        self.addToolBarBreak()
        
        # Toolbar 3 (Media & Settings)
        self.toolbar3 = QToolBar()
        self.toolbar3.setMovable(False)
        self.addToolBar(self.toolbar3)
        
        self.btn_color = QPushButton("🎨 Color")
        self.btn_color.clicked.connect(self.set_mark_color)
        self.toolbar3.addWidget(self.btn_color)
        
        self.btn_image = QPushButton("🖼️ Image")
        self.btn_image.clicked.connect(self.add_image)
        self.toolbar3.addWidget(self.btn_image)
        
        self.toolbar3.addSeparator()
        
        self.btn_set_sig = QPushButton("⚙️ Set Signature")
        self.btn_set_sig.clicked.connect(self.set_signature)
        self.toolbar3.addWidget(self.btn_set_sig)
        
        self.btn_add_sig = QPushButton("🖋️ Add Signature")
        self.btn_add_sig.clicked.connect(self.add_signature)
        self.toolbar3.addWidget(self.btn_add_sig)
        
        self.toolbar3.addSeparator()

        # --- Highlight tool ---
        self.btn_highlight = QPushButton("🖍️ Highlight / Comment")
        self.btn_highlight.clicked.connect(self.activate_highlight)
        self.toolbar3.addWidget(self.btn_highlight)

        self.btn_highlight_color = QPushButton()
        self.btn_highlight_color.setToolTip("Highlight Color")
        self.btn_highlight_color.setFixedWidth(32)
        self.btn_highlight_color.clicked.connect(self.set_highlight_color)
        self._update_highlight_color_btn()
        self.toolbar3.addWidget(self.btn_highlight_color)

        self.toolbar3.addSeparator()
        
        self.lbl_page_info = QLabel(" Page: - / - ")
        self.lbl_page_info.setStyleSheet("color: #cccccc; font-weight: bold; margin-left: 5px; margin-right: 5px;")
        self.toolbar3.addWidget(self.lbl_page_info)
        
        self.btn_add_page = QPushButton("📄 Add Blank Page")
        self.btn_add_page.clicked.connect(self.add_blank_page)
        self.toolbar3.addWidget(self.btn_add_page)
        
        self.btn_insert_pdf = QPushButton("📑 Insert PDF")
        self.btn_insert_pdf.clicked.connect(self.insert_pdf)
        self.toolbar3.addWidget(self.btn_insert_pdf)
        
        self.btn_del_page = QPushButton("🗑️ Delete Page")
        self.btn_del_page.clicked.connect(self.delete_current_page)
        self.toolbar3.addWidget(self.btn_del_page)

        # Prevent toolbar action buttons from stealing keyboard focus from the canvas
        for tb in (self.toolbar1, self.toolbar2, self.toolbar3):
            for btn in tb.findChildren(QPushButton):
                btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        # Graphics View
        self.scene = QGraphicsScene()
        self.scene.selectionChanged.connect(self.on_selection_changed)
        self.view = PDFGraphicsView(self.scene, self)
        self.view.verticalScrollBar().valueChanged.connect(self.on_scroll_changed)
        self.view.horizontalScrollBar().valueChanged.connect(self.on_scroll_changed)
        self.layout.addWidget(self.view)
        
        self.floating_menu = FloatingMenu(self)
        
        self.apply_zoom()
        
        self.update_undo_redo_buttons()

        # Undo/Redo shortcuts (decoupled from button setText so dynamic labels never wipe them)
        self.shortcut_undo = QShortcut(QKeySequence("Ctrl+Z"), self)
        self.shortcut_undo.activated.connect(self._on_undo_shortcut)
        self.shortcut_redo = QShortcut(QKeySequence("Ctrl+Y"), self)
        self.shortcut_redo.activated.connect(self._on_redo_shortcut)
        self.shortcut_redo_alt = QShortcut(QKeySequence("Ctrl+Shift+Z"), self)
        self.shortcut_redo_alt.activated.connect(self._on_redo_shortcut)

        # Search shortcuts
        self.shortcut_find = QShortcut(QKeySequence("Ctrl+F"), self)
        self.shortcut_find.activated.connect(self.focus_search)
        self.shortcut_find_next = QShortcut(QKeySequence("F3"), self)
        self.shortcut_find_next.activated.connect(self.search_next)
        self.shortcut_find_prev = QShortcut(QKeySequence("Shift+F3"), self)
        self.shortcut_find_prev.activated.connect(self.search_prev)
        
        # Check if we should ask to set as default (only on first start, skipped during update session restore)
        if not skip_first_run:
            QTimer.singleShot(500, self.check_first_run)

        self._screen_change_connected = False

    def _close_doc(self):
        if getattr(self, "doc", None) is not None:
            try:
                self.doc.close()
            except Exception:
                pass
            self.doc = None

    def closeEvent(self, event):
        self._zoom_rerender_timer.stop()
        self._search_debounce_timer.stop()
        self._history_coalesce_timer.stop()
        self._close_doc()
        super().closeEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        if not self._screen_change_connected and self.windowHandle() is not None:
            self._screen_change_connected = True
            self.windowHandle().screenChanged.connect(
                lambda _scr: self._zoom_rerender_timer.start(120) if self.doc and self.pdf_bg_items else None
            )

    def create_app_icon(self):
        return load_app_icon()

    @staticmethod
    def _clamp_zoom(val):
        try:
            z = float(val)
        except (TypeError, ValueError):
            return 1.0
        if not math.isfinite(z) or z <= 0.0:
            return 1.0
        return max(MIN_VIEW_ZOOM, min(MAX_VIEW_ZOOM, z))

    def _on_undo_shortcut(self):
        fw = QApplication.focusWidget()
        if isinstance(fw, QLineEdit):
            fw.undo()
            return
        if isinstance(fw, QAbstractSpinBox):
            le = fw.lineEdit()
            if le is not None:
                le.undo()
            return
        if isinstance(fw, QPlainTextEdit):
            fw.undo()
            return
        self.undo()

    def _on_redo_shortcut(self):
        fw = QApplication.focusWidget()
        if isinstance(fw, QLineEdit):
            fw.redo()
            return
        if isinstance(fw, QAbstractSpinBox):
            le = fw.lineEdit()
            if le is not None:
                le.redo()
            return
        if isinstance(fw, QPlainTextEdit):
            fw.redo()
            return
        self.redo()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            fw = QApplication.focusWidget()
            if not isinstance(fw, (QLineEdit, QAbstractSpinBox, QPlainTextEdit)):
                if (
                    self.current_tool
                    or self.is_drawing
                    or self.highlight_drag_start is not None
                ):
                    self.cancel_active_tool()
                    self.view.setFocus()
                    event.accept()
                    return
                if hasattr(self, 'search_input') and self.search_input.text():
                    self.search_input.clear()
                    self.view.setFocus()
                    event.accept()
                    return
        super().keyPressEvent(event)

    def _safe_remove_scene_item(self, item):
        if item is None or not hasattr(self, 'scene') or self.scene is None:
            return
        try:
            if item.scene() == self.scene:
                self.scene.removeItem(item)
        except RuntimeError:
            pass

    def cancel_active_tool(self):
        self._safe_remove_scene_item(self.ghost_item)
        self.ghost_item = None
        self._safe_remove_scene_item(self.highlight_preview_item)
        self.highlight_preview_item = None
        self._safe_remove_scene_item(self.current_drawing_path)
        self.current_drawing_path = None
        self.is_drawing = False
        self.current_drawing_points = []
        self.highlight_drag_start = None
        self.current_tool = None
        if hasattr(self, 'floating_menu'):
            self.floating_menu.hide()
        if hasattr(self, 'view') and self.view is not None:
            self.view.viewport().setCursor(Qt.CursorShape.ArrowCursor)

    def zoom_in(self):
        self.view_zoom = self._clamp_zoom(self.view_zoom * 1.2)
        self.apply_zoom()

    def zoom_out(self):
        self.view_zoom = self._clamp_zoom(self.view_zoom / 1.2)
        self.apply_zoom()
        
    def reset_zoom(self):
        self.view_zoom = 1.0
        self.apply_zoom()

    def apply_zoom(self):
        self.view_zoom = self._clamp_zoom(self.view_zoom)
        self.settings.setValue("view_zoom", self.view_zoom)
        transform = QTransform()
        transform.scale(self.view_zoom, self.view_zoom)
        self.view.setTransform(transform)
        if hasattr(self, 'floating_menu'):
            self.show_floating_menu()
        if hasattr(self, 'lbl_page_info'):
            self.update_page_info()
        if self.doc and self.pdf_bg_items:
            self._zoom_rerender_timer.start(120)

    def show_settings_menu(self):
        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu {
                background-color: #252526;
                border: 1px solid #3e3e42;
                color: #cccccc;
            }
            QMenu::item {
                padding: 8px 24px;
            }
            QMenu::item:selected {
                background-color: #3e3e42;
                color: #ffffff;
            }
        """)
        about_action = menu.addAction("ℹ️ About")
        about_action.triggered.connect(self.show_about_dialog)
        
        update_action = menu.addAction("🔄 Check for Updates")
        update_action.triggered.connect(self.check_for_updates)
        
        log_action = menu.addAction("📋 Log")
        log_action.triggered.connect(self.show_log_dialog)
        
        menu.addSeparator()
        
        prefix = "✅ " if self.add_date_to_filename else "⬜ "
        add_date_action = menu.addAction(f"{prefix}Add date to filename")
        add_date_action.triggered.connect(self.toggle_add_date_to_filename)
        
        menu.addSeparator()
        
        default_action = menu.addAction("📌 Set as default PDF editor")
        default_action.triggered.connect(self.set_as_default_pdf_editor)
        
        # Position menu below the settings button
        btn_pos = self.btn_settings.mapToGlobal(self.btn_settings.rect().bottomLeft())
        menu.exec(btn_pos)

    def toggle_add_date_to_filename(self):
        self.add_date_to_filename = not self.add_date_to_filename
        self.settings.setValue("add_date_to_filename", self.add_date_to_filename)

    def show_log_dialog(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("Application Log")
        dialog.setMinimumSize(800, 600)
        
        layout = QVBoxLayout(dialog)
        
        text_edit = QPlainTextEdit()
        text_edit.setReadOnly(True)
        text_edit.setFont(QFont("Consolas", 10))
        
        log_content = "Log file not found."
        if os.path.exists(LOG_PATH):
            try:
                with open(LOG_PATH, "r", encoding="utf-8", errors="replace") as f:
                    log_content = f.read()
            except Exception as e:
                log_content = f"Error reading log file: {e}"
        
        text_edit.setPlainText(log_content)
        text_edit.verticalScrollBar().setValue(text_edit.verticalScrollBar().maximum())
        layout.addWidget(text_edit)
        
        btn_close = QPushButton("Close")
        btn_close.clicked.connect(dialog.accept)
        layout.addWidget(btn_close)
        
        dialog.exec()

    def show_about_dialog(self):
        app_version = self.build_info.get("version", DEFAULT_APP_VERSION)
        build_num = self.build_info.get("build_number", "Unknown")
        build_year = self.build_info.get("year", "2026")
        pymupdf_version = getattr(fitz, "__version__", "Unknown")
        
        QMessageBox.about(self, "About Minimal PDF Editor",
            f"<h3>Minimal PDF Editor</h3>"
            f"<p>A powerful and easy-to-use PDF editor built with Python and PyQt6.</p>"
            f"<p><b>Author:</b> FlueschPluesch<br>"
            f"<b>Release:</b> {app_version}<br>"
            f"<b>Build Number:</b> {build_num}<br>"
            f"<b>Build Year:</b> {build_year}<br>"
            f"<b>PDF Engine (PyMuPDF):</b> v{pymupdf_version}</p>"
            f"<p>&copy; {build_year} FlueschPluesch</p>"
        )

    def check_for_updates(self):
        current_version = self.build_info.get("version", DEFAULT_APP_VERSION)
        build_num = self.build_info.get("build_number", "Unknown")
        dialog = UpdateCheckDialog(
            self,
            current_version=current_version,
            build_number=build_num,
        )
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.update_requested and dialog.release_info:
            prepare_and_launch_updater(
                self,
                dialog.release_info,
                current_version=current_version,
            )

    def set_as_default_pdf_editor(self):
        system = platform.system()
        is_frozen = bool(getattr(sys, 'frozen', False))
        
        if system == "Windows":
            if winreg is None:
                QMessageBox.warning(self, "Not Supported", "Registry operations are only supported on Windows.")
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
                    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\.pdf", 0, winreg.KEY_ALL_ACCESS) as key:
                        val, _ = winreg.QueryValueEx(key, "")
                        if val == prog_id:
                            winreg.DeleteValue(key, "")
                except OSError:
                    pass

                # 1. Register ProgID
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"Software\Classes\{prog_id}") as key:
                    winreg.SetValue(key, "", winreg.REG_SZ, "PDF Document")
                    winreg.SetValueEx(key, "FriendlyTypeName", 0, winreg.REG_SZ, "PDF Document")
                    with winreg.CreateKey(key, r"Application") as app_key:
                        winreg.SetValueEx(app_key, "ApplicationName", 0, winreg.REG_SZ, "Minimal PDF Editor")
                    with winreg.CreateKey(key, r"DefaultIcon") as icon_key:
                        winreg.SetValue(icon_key, "", winreg.REG_SZ, default_icon)
                    with winreg.CreateKey(key, r"shell\open") as open_key:
                        winreg.SetValueEx(open_key, "FriendlyAppName", 0, winreg.REG_SZ, "Minimal PDF Editor")
                    with winreg.CreateKey(key, r"shell\open\command") as cmd_key:
                        winreg.SetValue(cmd_key, "", winreg.REG_SZ, command)
                
                # 2. Register OpenWithProgids under .pdf using REG_NONE per Windows Shell spec
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\.pdf\OpenWithProgids") as key:
                    winreg.SetValueEx(key, prog_id, 0, winreg.REG_NONE, b"")
                    
                # 3. Register under Applications\<exe_name> ONLY in frozen mode (never hijack python.exe!)
                if is_frozen and exe_name:
                    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"Software\Classes\Applications\{exe_name}") as app_root:
                        winreg.SetValueEx(app_root, "FriendlyAppName", 0, winreg.REG_SZ, "Minimal PDF Editor")
                        with winreg.CreateKey(app_root, r"SupportedTypes") as sup_key:
                            winreg.SetValueEx(sup_key, ".pdf", 0, winreg.REG_SZ, "")
                        with winreg.CreateKey(app_root, r"shell\open\command") as cmd_key:
                            winreg.SetValue(cmd_key, "", winreg.REG_SZ, command)
                    
                # 4. Add to Explorer FileExts OpenWithProgids list using REG_NONE
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts\.pdf\OpenWithProgids") as key:
                    winreg.SetValueEx(key, prog_id, 0, winreg.REG_NONE, b"")

                # 5. Notify Windows Shell to refresh file associations immediately
                try:
                    import ctypes
                    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
                    shell32.SHChangeNotify(0x08000000, 0x0000, None, None)
                except Exception as notify_err:
                    logger.debug(f"SHChangeNotify skipped: {notify_err}")
                    
                QMessageBox.information(self, "Success", 
                    "Minimal PDF Editor has been registered in the Windows registry as a valid PDF handler.\n\n"
                    "Windows 10/11 will no longer block or reset the association. You can now use 'Open with' -> 'Choose another app', "
                    "select 'Minimal PDF Editor', and choose 'Always' to set it as default.")
                logger.info("Successfully registered as a PDF handler on Windows")
                return True
            except Exception as e:
                logger.error(f"Failed to set as default PDF editor on Windows: {e}")
                QMessageBox.critical(self, "Error", f"Failed to set as default PDF editor: {e}")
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
                
                QMessageBox.information(self, "Success", "Minimal PDF Editor has been registered and set as the default PDF viewer via xdg-mime.")
                logger.info("Successfully registered as default PDF handler on Linux")
                return True
            except Exception as e:
                logger.error(f"Failed to set as default PDF editor on Linux: {e}")
                QMessageBox.critical(self, "Error", f"Failed to set as default PDF editor: {e}")
                return False
                
        elif system == "Darwin": # macOS
            QMessageBox.information(self, "macOS Information", 
                "On macOS, the best way to set the default PDF editor is:\n\n"
                "1. Right-click any PDF file in Finder.\n"
                "2. Select 'Get Info'.\n"
                "3. Under 'Open with:', select 'Minimal PDF Editor'.\n"
                "4. Click 'Change All...'.\n\n"
                "If you are using a built .app bundle, this association is handled automatically if configured in the build settings.")
            return True
        else:
            QMessageBox.warning(self, "Not Supported", f"Setting default editor is not yet implemented for {system}.")
            return False

    def check_first_run(self):
        if not self.settings.value("asked_for_default", False, type=bool):
            reply = QMessageBox.question(self, "Set as Default?", 
                "Would you like to set Minimal PDF Editor as your default PDF handler?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            
            if reply == QMessageBox.StandardButton.Yes:
                if self.set_as_default_pdf_editor():
                    self.settings.setValue("asked_for_default", True)
            elif reply == QMessageBox.StandardButton.No:
                self.settings.setValue("asked_for_default", True)

    def show_floating_menu(self):
        if not hasattr(self, 'scene') or self.scene is None: return
        if self.current_tool is not None:
            self.floating_menu.hide()
            return
        try:
            items = self.scene.selectedItems()
        except (RuntimeError, AttributeError):
            return
        if len(items) == 1:
            item = items[0]
            if not getattr(item, 'type_str', None):
                self.floating_menu.hide()
                return

            rect = item.sceneBoundingRect()
            vp_rect = self.view.viewport().rect()
            if vp_rect.width() <= 0 or vp_rect.height() <= 0:
                self.floating_menu.hide()
                return
            visible_scene = self.view.mapToScene(vp_rect).boundingRect()
            if not visible_scene.intersects(rect):
                self.floating_menu.hide()
                return

            self.floating_menu.show_for_item(item)

            top_center_scene = QPointF(rect.center().x(), rect.top())
            view_pos = self.view.mapFromScene(top_center_scene)

            menu_w = self.floating_menu.width()
            menu_h = self.floating_menu.height()
            max_x = max(10, vp_rect.width() - menu_w - 10)
            max_y = max(10, vp_rect.height() - menu_h - 10)

            x = view_pos.x() - (menu_w // 2)
            y = view_pos.y() - menu_h - 15

            x = max(10, min(x, max_x))

            if y < 10:
                bottom_center_scene = QPointF(rect.center().x(), rect.bottom())
                bottom_view_pos = self.view.mapFromScene(bottom_center_scene)
                y = bottom_view_pos.y() + 15

            y = max(10, min(y, max_y))

            self.floating_menu.move(int(x), int(y))
            self.floating_menu.raise_()
        else:
            self.floating_menu.hide()

    def _update_highlight_color_btn(self):
        c = self.highlight_color
        self.btn_highlight_color.setStyleSheet(
            f"background-color: rgba({c.red()},{c.green()},{c.blue()},200); "
            f"border: 1px solid #555; border-radius: 4px;"
        )

    def set_highlight_color(self):
        color = QColorDialog.getColor(self.highlight_color, self, "Select Highlight Color")
        if color.isValid():
            self.highlight_color = color
            self._update_highlight_color_btn()

    def activate_highlight(self):
        if not self.doc: return
        self.cancel_active_tool()
        self.scene.clearSelection()
        self.current_tool = "highlight"
        self.view.viewport().setCursor(Qt.CursorShape.CrossCursor)
        self.view.setFocus()

    def add_comment_to_selected(self):
        items = self.scene.selectedItems()
        if not items: return
        item = items[0]
        if isinstance(item, HighlightItem):
            current_text = item.comment_text if hasattr(item, 'comment_text') else ""
            text, ok = QInputDialog.getMultiLineText(self, "Highlight Comment", "Enter your comment:", current_text)
            if ok:
                self.save_to_history()
                item.set_comment(text)
                if text:
                    self.bring_to_front(item)
                self.floating_menu.hide()

    def change_selected_color(self):
        items = self.scene.selectedItems()
        if not items: return
        item = items[0]
        
        if isinstance(item, HighlightItem):
            color = QColorDialog.getColor(item.highlight_color, self, "Select Highlight Color")
            if color.isValid():
                self.save_to_history()
                item._apply_color(color)
            return

        current_color = getattr(item, 'color', Qt.GlobalColor.black)
        if isinstance(item, MovableTextItem):
            current_color = item.defaultTextColor()
            
        color = QColorDialog.getColor(QColor(current_color), self, "Select Item Color")
        if color.isValid():
            self.save_to_history()
            if isinstance(item, MovableTextItem):
                item.setDefaultTextColor(color)
            elif isinstance(item, MovablePixmapItem):
                item.color = color
                item.redraw()

    def toggle_selected_fill(self):
        items = self.scene.selectedItems()
        if not items: return
        item = items[0]
        if isinstance(item, MovablePixmapItem) and item.type_str in ["rect", "circle", "triangle"]:
            self.save_to_history()
            item.filled = not getattr(item, 'filled', False)
            item.redraw()
            self.show_floating_menu()

    def duplicate_selected(self):
        items = self.scene.selectedItems()
        if not items: return
        src_item = items[0]
        
        self.save_to_history()
        
        # Get target position at mouse cursor location
        cursor_global_pos = QCursor.pos()
        cursor_view_pos = self.view.mapFromGlobal(cursor_global_pos)
        target_scene_pos = self.view.mapToScene(cursor_view_pos)
        
        new_item = None
        pending_comment = ""
        
        if isinstance(src_item, MovableTextItem):
            new_item = MovableTextItem(
                src_item.toPlainText(),
                font_size=src_item.font_size,
                letter_spacing=src_item.letter_spacing,
                font_family=getattr(src_item, 'font_family', "Courier New"),
                bold=getattr(src_item, 'font_bold', False),
                italic=getattr(src_item, 'font_italic', False),
                underline=getattr(src_item, 'font_underline', False)
            )
            new_item.setDefaultTextColor(src_item.defaultTextColor())
            new_item.setScale(src_item.scale())
            new_item.setRotation(src_item.rotation())
        elif isinstance(src_item, MovablePixmapItem):
            new_item = MovablePixmapItem(
                QPixmap(src_item.pixmap()),
                img_path=getattr(src_item, 'img_path', None),
                item_type=src_item.type_str
            )
            src_color = getattr(src_item, 'color', Qt.GlobalColor.black)
            new_item.color = QColor(src_color)
            new_item.filled = getattr(src_item, 'filled', False)
            new_item.border_width = getattr(src_item, 'border_width', 3)
            sx = getattr(src_item, 'scale_x', 1.0)
            sy = getattr(src_item, 'scale_y', 1.0)
            if hasattr(src_item, 'drawing_points'):
                new_item.drawing_points = list(src_item.drawing_points)
            new_item.setTransformOriginPoint(new_item.boundingRect().center())
            new_item.setScaleXY(sx, sy)
            new_item.setRotation(src_item.rotation())
        elif isinstance(src_item, HighlightItem):
            new_item = HighlightItem(
                QRectF(src_item.rect()),
                QColor(src_item.highlight_color)
            )
            if hasattr(src_item, 'comment_text') and src_item.comment_text:
                pending_comment = src_item.comment_text
                
        if new_item:
            rect = new_item.boundingRect()
            if isinstance(new_item, MovablePixmapItem):
                sx = new_item.scale_x if new_item.scale_x > 0 else 1.0
                sy = new_item.scale_y if new_item.scale_y > 0 else 1.0
                new_item.setTransformOriginPoint(rect.center())
                new_item.setPos(target_scene_pos.x() - rect.center().x(), target_scene_pos.y() - rect.center().y())
            else:
                scale = new_item.scale() if new_item.scale() > 0 else 1.0
                new_item.setTransformOriginPoint(rect.center())
                new_item.setPos(target_scene_pos.x() - (rect.width() * scale) / 2.0, target_scene_pos.y() - (rect.height() * scale) / 2.0)
            self.scene.addItem(new_item)
            if isinstance(new_item, HighlightItem) and pending_comment:
                new_item.set_comment(pending_comment)
            self.bring_to_front(new_item)
            
            # Immediately focus the new item
            self.scene.clearSelection()
            new_item.setSelected(True)
            self.show_floating_menu()
            if isinstance(new_item, MovableTextItem):
                self.refresh_search_if_active()

    def delete_selected(self):
        items_to_del = self.scene.selectedItems()
        if not items_to_del: return
        self.save_to_history()
        deleted_text = False
        for item in items_to_del:
            if isinstance(item, MovableTextItem):
                deleted_text = True
            if isinstance(item, HighlightItem):
                self._safe_remove_scene_item(item.comment_box)
                self._safe_remove_scene_item(item.comment_line)
            self._safe_remove_scene_item(item)
        self.floating_menu.hide()
        if deleted_text:
            self.refresh_search_if_active()

    def on_selection_changed(self):
        if not hasattr(self, 'scene') or self.scene is None: return
        try:
            self.show_floating_menu()
            items = self.scene.selectedItems()
        except (RuntimeError, AttributeError):
            return
        if len(items) == 1 and isinstance(items[0], MovableTextItem):
            item = items[0]
            self.spin_spacing.blockSignals(True)
            self.spin_spacing.setValue(item.letter_spacing)
            self.spin_spacing.blockSignals(False)
            
            self.combo_font.blockSignals(True)
            idx = self.combo_font.findText(item.font_family)
            if idx >= 0:
                self.combo_font.setCurrentIndex(idx)
                self.combo_font.setFont(QFont(item.font_family, 11))
            self.combo_font.blockSignals(False)

            self.btn_bold.blockSignals(True)
            self.btn_bold.setChecked(getattr(item, 'font_bold', False))
            self.btn_bold.blockSignals(False)

            self.btn_italic.blockSignals(True)
            self.btn_italic.setChecked(getattr(item, 'font_italic', False))
            self.btn_italic.blockSignals(False)

            self.btn_underline.blockSignals(True)
            self.btn_underline.setChecked(getattr(item, 'font_underline', False))
            self.btn_underline.blockSignals(False)

            self.spin_rotation.blockSignals(True)
            self.spin_rotation.setValue(item.rotation())
            self.spin_rotation.blockSignals(False)
        else:
            self.btn_bold.blockSignals(True)
            self.btn_bold.setChecked(False)
            self.btn_bold.blockSignals(False)

            self.btn_italic.blockSignals(True)
            self.btn_italic.setChecked(False)
            self.btn_italic.blockSignals(False)

            self.btn_underline.blockSignals(True)
            self.btn_underline.setChecked(False)
            self.btn_underline.blockSignals(False)

            if len(items) == 1 and isinstance(items[0], MovablePixmapItem):
                item = items[0]
                if hasattr(item, 'border_width'):
                    self.spin_border.blockSignals(True)
                    self.spin_border.setValue(item.border_width)
                    self.spin_border.blockSignals(False)
                self.spin_rotation.blockSignals(True)
                self.spin_rotation.setValue(item.rotation())
                self.spin_rotation.blockSignals(False)
            else:
                self.spin_rotation.blockSignals(True)
                self.spin_rotation.setValue(0.0)
                self.spin_rotation.blockSignals(False)

    def toggle_bold(self):
        checked = self.btn_bold.isChecked()
        if self.current_tool == "text" and self.ghost_item:
            font = self.ghost_item.font()
            font.setBold(checked)
            self.ghost_item.setFont(font)

        targets = [item for item in self.scene.selectedItems() if isinstance(item, MovableTextItem)]
        if targets:
            self.save_to_history()
            for item in targets:
                old_tl = item.mapToScene(QPointF(0, 0))
                item.font_bold = checked
                font = item.font()
                font.setBold(checked)
                item.setFont(font)
                item.setTransformOriginPoint(item.boundingRect().center())
                item.setPos(item.pos() + (old_tl - item.mapToScene(QPointF(0, 0))))
            self.show_floating_menu()
            self.refresh_search_if_active()

    def toggle_italic(self):
        checked = self.btn_italic.isChecked()
        if self.current_tool == "text" and self.ghost_item:
            font = self.ghost_item.font()
            font.setItalic(checked)
            self.ghost_item.setFont(font)

        targets = [item for item in self.scene.selectedItems() if isinstance(item, MovableTextItem)]
        if targets:
            self.save_to_history()
            for item in targets:
                old_tl = item.mapToScene(QPointF(0, 0))
                item.font_italic = checked
                font = item.font()
                font.setItalic(checked)
                item.setFont(font)
                item.setTransformOriginPoint(item.boundingRect().center())
                item.setPos(item.pos() + (old_tl - item.mapToScene(QPointF(0, 0))))
            self.show_floating_menu()
            self.refresh_search_if_active()

    def toggle_underline(self):
        checked = self.btn_underline.isChecked()
        if self.current_tool == "text" and self.ghost_item:
            font = self.ghost_item.font()
            font.setUnderline(checked)
            self.ghost_item.setFont(font)

        targets = [item for item in self.scene.selectedItems() if isinstance(item, MovableTextItem)]
        if targets:
            self.save_to_history()
            for item in targets:
                old_tl = item.mapToScene(QPointF(0, 0))
                item.font_underline = checked
                font = item.font()
                font.setUnderline(checked)
                item.setFont(font)
                item.setTransformOriginPoint(item.boundingRect().center())
                item.setPos(item.pos() + (old_tl - item.mapToScene(QPointF(0, 0))))
            self.show_floating_menu()
            self.refresh_search_if_active()

    def update_border(self, val):
        self.shape_border_width = val
        if self.current_tool in ["check", "cross", "rect", "circle", "triangle", "line", "brush"] and self.ghost_item:
            current = self.current_tool
            self.set_tool(current)

        targets = [
            item for item in self.scene.selectedItems()
            if isinstance(item, MovablePixmapItem)
            and item.type_str in ["check", "cross", "rect", "circle", "triangle", "line", "brush"]
        ]
        if targets:
            self._save_history_coalesced("border")
            for item in targets:
                item.border_width = val
                item.redraw()
            self.show_floating_menu()

    def update_rotation(self, val):
        targets = [
            item for item in self.scene.selectedItems()
            if isinstance(item, (MovablePixmapItem, MovableTextItem))
        ]
        if targets:
            self._save_history_coalesced("rotation")
            rotated_text = False
            for item in targets:
                rect = item.boundingRect()
                center = rect.center()
                old_center_scene = item.mapToScene(center)
                item.setTransformOriginPoint(center)
                item.setRotation(val)
                new_center_scene = item.mapToScene(center)
                item.setPos(item.pos() + (old_center_scene - new_center_scene))
                if isinstance(item, MovableTextItem):
                    rotated_text = True
            self.show_floating_menu()
            if rotated_text:
                self.schedule_search_refresh_if_active()

    def update_font_family(self, family):
        self.combo_font.setFont(QFont(family, 11))
        if self.current_tool == "text" and self.ghost_item:
            font = self.ghost_item.font()
            font.setFamily(family)
            self.ghost_item.setFont(font)

        targets = [item for item in self.scene.selectedItems() if isinstance(item, MovableTextItem)]
        if targets:
            self.save_to_history()
            for item in targets:
                old_tl = item.mapToScene(QPointF(0, 0))
                item.font_family = family
                font = item.font()
                font.setFamily(family)
                item.setFont(font)
                item.setTransformOriginPoint(item.boundingRect().center())
                item.setPos(item.pos() + (old_tl - item.mapToScene(QPointF(0, 0))))
            self.show_floating_menu()
            self.refresh_search_if_active()

    def update_spacing(self, val):
        if self.current_tool == "text" and self.ghost_item:
            font = self.ghost_item.font()
            font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, val)
            self.ghost_item.setFont(font)
            # Reposition ghost item (left-aligned for text)
            pos = self.view.mapFromGlobal(QCursor.pos())
            scene_pos = self.view.mapToScene(pos)
            self.ghost_item.setPos(scene_pos.x(), scene_pos.y())

        targets = [item for item in self.scene.selectedItems() if isinstance(item, MovableTextItem)]
        if targets:
            self._save_history_coalesced("spacing")
            for item in targets:
                old_tl = item.mapToScene(QPointF(0, 0))
                item.letter_spacing = val
                font = item.font()
                font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, val)
                item.setFont(font)
                item.setTransformOriginPoint(item.boundingRect().center())
                item.setPos(item.pos() + (old_tl - item.mapToScene(QPointF(0, 0))))
            self.show_floating_menu()
            self.schedule_search_refresh_if_active()

    def open_pdf_dialog(self):
        last_dir = self.settings.value("last_pdf_dir", QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation))
        file_path, _ = QFileDialog.getOpenFileName(self, "Open PDF", last_dir, "PDF Files (*.pdf)")
        if file_path:
            self.open_pdf_file(file_path)

    def _authenticate_pdf_doc(self, doc, title="Password Protected PDF"):
        """Prompt for password if a PyMuPDF document is encrypted; return True if unlocked."""
        if not getattr(doc, "needs_pass", False):
            return True
        prompt = "This PDF is password-protected. Please enter the password:"
        while True:
            pwd, ok = QInputDialog.getText(
                self,
                title,
                prompt,
                QLineEdit.EchoMode.Password,
            )
            if not ok:
                return False
            try:
                if doc.authenticate(pwd):
                    return True
            except Exception:
                pass
            prompt = "Incorrect password. Please try again:"

    def open_pdf_file(self, file_path):
        if not file_path:
            return False

        if not os.path.isfile(file_path):
            logger.error(f"PDF file not found or not a regular file: {file_path}")
            QMessageBox.critical(self, "Error", f"Could not open PDF file:\n{file_path}\n\nFile does not exist.")
            return False

        temp_doc = None
        new_doc = None
        try:
            with open(file_path, "rb") as f:
                raw_bytes = f.read()

            temp_doc = fitz.open("pdf", raw_bytes)
            if temp_doc.needs_pass:
                if not self._authenticate_pdf_doc(temp_doc, title="Unlock PDF"):
                    temp_doc.close()
                    return False

            emb_names = temp_doc.embfile_names()
            restored_state_json = None
            if "original_pdf" in emb_names and "editor_state" in emb_names:
                orig_bytes = temp_doc.embfile_get("original_pdf")
                state_json = temp_doc.embfile_get("editor_state").decode("utf-8")
                # Validate embedded JSON before mutating live state
                parsed_state = json.loads(state_json)
                if not isinstance(parsed_state, dict):
                    raise ValueError("Embedded editor_state is not a JSON object.")
                new_doc = fitz.open("pdf", orig_bytes)
                if new_doc.needs_pass and not self._authenticate_pdf_doc(new_doc, title="Unlock Embedded PDF"):
                    new_doc.close()
                    temp_doc.close()
                    return False
                temp_doc.close()
                temp_doc = None
                new_original_bytes = orig_bytes
                restored_state_json = state_json
            else:
                new_doc = temp_doc
                temp_doc = None
                new_original_bytes = raw_bytes
        except Exception as e:
            logger.error(f"Failed to open PDF file '{file_path}': {e}", exc_info=True)
            for d in (new_doc, temp_doc):
                if d is not None:
                    try:
                        d.close()
                    except Exception:
                        pass
            QMessageBox.critical(
                self,
                "Error Opening PDF",
                f"Could not open PDF file:\n{file_path}\n\n{e}",
            )
            return False

        # Commit validated document state cleanly (existing document remains untouched on any error above)
        self._close_doc()
        self.settings.setValue("last_pdf_dir", os.path.dirname(os.path.abspath(file_path)))
        self.current_pdf_dir = os.path.dirname(os.path.abspath(file_path))
        self.original_filename = os.path.splitext(os.path.basename(file_path))[0]
        self.original_pdf_bytes = new_original_bytes
        self.doc = new_doc
        self.pages_modified = False
        self._reset_history_for_new_document()

        if restored_state_json is not None:
            self.load_pdf(refresh_search=False)
            self.restore_state(restored_state_json)
        else:
            self.load_pdf()
        return True

    def _reset_history_for_new_document(self):
        self._history_coalesce_timer.stop()
        self._history_coalesce_key = None
        self.undo_stack.clear()
        self.redo_stack.clear()
        self._pixmap_png_cache.clear()
        self.z_highlight = 10.0
        self.z_general = 100.0
        self.z_comment = 1000.0
        self.update_undo_redo_buttons()

    def _get_target_pdf_render_scale(self):
        """Compute native physical pixel scale for crisp PDF rendering at current zoom & display DPI."""
        dpr = float(self.devicePixelRatioF()) if hasattr(self, "devicePixelRatioF") else 1.0
        dpr = max(1.0, dpr)
        page_count = len(self.doc) if self.doc else 1
        max_scale = 2.0 if page_count > 30 else 3.0
        return max(0.35, min(max_scale, float(self.view_zoom) * dpr))

    def _get_visible_page_indices(self, buffer_pages=2):
        if not self.page_rects:
            return []
        vp_rect = self.view.viewport().rect()
        if vp_rect.width() <= 0 or vp_rect.height() <= 0:
            end_idx = min(len(self.page_rects) - 1, buffer_pages)
            return list(range(0, end_idx + 1))
        vis_rect = self.view.mapToScene(vp_rect).boundingRect()
        top_y = vis_rect.top()
        bot_y = vis_rect.bottom()
        first = None
        last = None
        for rect in self.page_rects:
            p_top = rect['start_y']
            p_bot = p_top + rect['height']
            if p_bot >= top_y and p_top <= bot_y:
                p_num = rect['page_num']
                if first is None:
                    first = p_num
                last = p_num
        if first is None:
            cur = self._get_current_page_index()
            first = cur
            last = cur
        lo = max(0, first - buffer_pages)
        hi = min(len(self.page_rects) - 1, last + buffer_pages)
        return list(range(lo, hi + 1))

    def _render_page_pixmap(self, page, render_scale=None):
        """Render a PDF page natively at target screen resolution while preserving exact 150-DPI scene bounds."""
        base_irect = (page.rect * fitz.Matrix(PDF_ZOOM, PDF_ZOOM)).irect
        base_w = max(1, base_irect.width)
        base_h = max(1, base_irect.height)

        eff_scale = render_scale if render_scale is not None else self._get_target_pdf_render_scale()
        mat = fitz.Matrix(PDF_ZOOM * eff_scale, PDF_ZOOM * eff_scale)
        pix = page.get_pixmap(matrix=mat, alpha=False)

        img = QImage(pix.samples, pix.width, pix.height, pix.stride, QImage.Format.Format_RGB888).copy()
        pixmap = QPixmap.fromImage(img)
        return pixmap, base_w, base_h, eff_scale

    @staticmethod
    def _apply_page_pixmap_to_item(bg_item, pixmap, base_w, base_h):
        bg_item.setPixmap(pixmap)
        bg_item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
        sx = base_w / max(1, pixmap.width())
        sy = base_h / max(1, pixmap.height())
        bg_item.setTransform(QTransform.fromScale(sx, sy))

    def refresh_pdf_page_pixmaps(self, force_scale=None, invalidate=False):
        """Re-render PDF page backgrounds in-place to match current zoom/DPI without disturbing annotations."""
        if not self.doc or not self.pdf_bg_items:
            return
        if len(self.pdf_bg_items) != len(self.doc):
            return

        target_scale = force_scale if force_scale is not None else self._get_target_pdf_render_scale()

        if force_scale is not None:
            # Explicit full-document scale override (e.g. print_pdf high-res upgrade/restore)
            for page_num in range(len(self.doc)):
                page = self.doc[page_num]
                pixmap, base_w, base_h, _ = self._render_page_pixmap(page, render_scale=target_scale)
                self._apply_page_pixmap_to_item(self.pdf_bg_items[page_num], pixmap, base_w, base_h)
                self._page_rendered_scales[page_num] = target_scale
            self._hires_page_lru.clear()
            self._rendered_pdf_scale = target_scale
            return

        if invalidate:
            self._page_rendered_scales.clear()
            self._hires_page_lru.clear()

        visible_pages = self._get_visible_page_indices(buffer_pages=2)
        visible_set = set(visible_pages)

        if invalidate:
            # Refresh far off-screen pages with lightweight low-res placeholders
            low_s = min(target_scale, self._lowres_placeholder_scale)
            for page_num in range(len(self.doc)):
                if page_num not in visible_set:
                    page = self.doc[page_num]
                    pixmap, base_w, base_h, _ = self._render_page_pixmap(page, render_scale=low_s)
                    self._apply_page_pixmap_to_item(self.pdf_bg_items[page_num], pixmap, base_w, base_h)
                    self._page_rendered_scales[page_num] = low_s

        for page_num in visible_pages:
            cur_scale = self._page_rendered_scales.get(page_num)
            if (
                cur_scale is None
                or abs(target_scale - cur_scale) / max(cur_scale, 0.01) >= 0.05
            ):
                page = self.doc[page_num]
                pixmap, base_w, base_h, _ = self._render_page_pixmap(page, render_scale=target_scale)
                self._apply_page_pixmap_to_item(self.pdf_bg_items[page_num], pixmap, base_w, base_h)
                self._page_rendered_scales[page_num] = target_scale
            self._hires_page_lru[page_num] = self._page_rendered_scales[page_num]
            self._hires_page_lru.move_to_end(page_num)

        # Evict oldest off-screen high-res pages beyond LRU budget back to low-res placeholders
        max_keep = max(self._max_hires_pages, len(visible_pages))
        low_s = min(target_scale, self._lowres_placeholder_scale)
        while len(self._hires_page_lru) > max_keep:
            evict_page = None
            for p_num in self._hires_page_lru:
                if p_num not in visible_set:
                    evict_page = p_num
                    break
            if evict_page is None:
                break
            self._hires_page_lru.pop(evict_page, None)
            if 0 <= evict_page < len(self.doc) and self._page_rendered_scales.get(evict_page, 0.0) > low_s * 1.05:
                page = self.doc[evict_page]
                pixmap, base_w, base_h, _ = self._render_page_pixmap(page, render_scale=low_s)
                self._apply_page_pixmap_to_item(self.pdf_bg_items[evict_page], pixmap, base_w, base_h)
                self._page_rendered_scales[evict_page] = low_s

        self._rendered_pdf_scale = target_scale

    def load_pdf(self, refresh_search=True):
        if not self.doc: return
        self._zoom_rerender_timer.stop()
        self._search_debounce_timer.stop()
        self.cancel_active_tool()
        self.scene.clear()
        self.page_rects = []
        self.pdf_bg_items = []
        self._page_rendered_scales.clear()
        self._hires_page_lru.clear()
        self.search_highlight_items.clear()
        self.search_matches.clear()
        self.current_search_index = -1
        self._search_truncated = False
        
        current_y = 0
        spacing = 20 # pixels between pages
        eff_scale = self._get_target_pdf_render_scale()
        low_s = min(eff_scale, self._lowres_placeholder_scale)
        total_pages = len(self.doc)
        initial_hires_count = total_pages if total_pages <= self._max_hires_pages else min(total_pages, 5)
        
        for page_num in range(total_pages):
            page = self.doc[page_num]
            page_scale = eff_scale if page_num < initial_hires_count else low_s
            pixmap, base_w, base_h, _ = self._render_page_pixmap(page, render_scale=page_scale)
            
            bg_item = self.scene.addPixmap(pixmap)
            bg_item.setPos(0, current_y)
            self._apply_page_pixmap_to_item(bg_item, pixmap, base_w, base_h)
            self.pdf_bg_items.append(bg_item)
            self._page_rendered_scales[page_num] = page_scale
            if page_num < initial_hires_count:
                self._hires_page_lru[page_num] = page_scale
            
            self.page_rects.append({
                'page_num': page_num,
                'start_y': current_y,
                'height': base_h
            })
            
            current_y += base_h + spacing

        self._rendered_pdf_scale = eff_scale
        self.scene.setSceneRect(self.scene.itemsBoundingRect())
        self.on_scroll_changed()

        if refresh_search and hasattr(self, 'search_input') and self.search_input.text().strip():
            self.perform_search()
        elif not (hasattr(self, 'search_input') and self.search_input.text().strip()):
            if hasattr(self, 'lbl_search_count'):
                self.lbl_search_count.setText("0 / 0")
                self.lbl_search_count.setStyleSheet("color: #888888; font-weight: bold; margin-left: 4px; margin-right: 4px;")
            if hasattr(self, 'btn_search_prev'):
                self.btn_search_prev.setEnabled(False)
            if hasattr(self, 'btn_search_next'):
                self.btn_search_next.setEnabled(False)

    def set_tool(self, tool_name):
        self.cancel_active_tool()
        self.scene.clearSelection()
        self.current_tool = tool_name
        if tool_name == "brush":
            self.view.viewport().setCursor(Qt.CursorShape.CrossCursor)
        else:
            self.view.viewport().setCursor(Qt.CursorShape.BlankCursor)
            
        bw = self.shape_border_width
        
        if tool_name == "text":
            self.ghost_item = QGraphicsTextItem("Text")
            font = QFont(self.combo_font.currentText(), 16)
            font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, self.spin_spacing.value())
            font.setBold(self.btn_bold.isChecked())
            font.setItalic(self.btn_italic.isChecked())
            font.setUnderline(self.btn_underline.isChecked())
            self.ghost_item.setFont(font)
            self.ghost_item.document().setDocumentMargin(0)
            self.ghost_item.setDefaultTextColor(Qt.GlobalColor.black)
        elif tool_name == "check":
            pixmap = QPixmap(30, 30)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.mark_color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.drawLine(5, 15, 12, 25)
            painter.drawLine(12, 25, 28, 5)
            painter.end()
            self.ghost_item = QGraphicsPixmapItem(pixmap)
        elif tool_name == "cross":
            pixmap = QPixmap(30, 30)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.mark_color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.drawLine(5, 5, 25, 25)
            painter.drawLine(25, 5, 5, 25)
            painter.end()
            self.ghost_item = QGraphicsPixmapItem(pixmap)
        elif tool_name in ["rect", "circle", "triangle"]:
            pixmap = QPixmap(60, 60)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.mark_color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            
            if self.shape_filled:
                painter.setBrush(self.mark_color)
            else:
                painter.setBrush(Qt.BrushStyle.NoBrush)
                
            if tool_name == "rect":
                painter.drawRect(5, 5, 50, 50)
            elif tool_name == "circle":
                painter.drawEllipse(5, 5, 50, 50)
            elif tool_name == "triangle":
                poly = QPolygonF([QPointF(30, 5), QPointF(55, 55), QPointF(5, 55)])
                painter.drawPolygon(poly)
                
            painter.end()
            self.ghost_item = QGraphicsPixmapItem(pixmap)
        elif tool_name == "line":
            pixmap = QPixmap(60, 60)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.mark_color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.drawLine(5, 30, 55, 30)
            painter.end()
            self.ghost_item = QGraphicsPixmapItem(pixmap)
        elif tool_name == "image":
            self.ghost_item = QGraphicsTextItem("🖼️")
            font = QFont("Arial", 28)
            self.ghost_item.setFont(font)
        elif tool_name == "signature":
            pixmap = QPixmap(self.signature_path)
            if pixmap.isNull() or pixmap.width() <= 0 or pixmap.height() <= 0:
                self.cancel_active_tool()
                QMessageBox.warning(self, "Error", "Failed to load signature image. Please set a valid signature first.")
                return
            if pixmap.width() > 200:
                pixmap = pixmap.scaledToWidth(200, Qt.TransformationMode.SmoothTransformation)
            self.ghost_item = QGraphicsPixmapItem(pixmap)

        if self.ghost_item:
            self.ghost_item.setOpacity(0.5)
            self.ghost_item.setZValue(10000.0)  # Make sure the preview item is always drawn on top of all other graphics items
            scale = self.last_scales.get(tool_name, 1.0)
            self.ghost_item.setScale(scale)
            self.scene.addItem(self.ghost_item)
            pos = self.view.mapFromGlobal(QCursor.pos())
            scene_pos = self.view.mapToScene(pos)
            rect = self.ghost_item.boundingRect()
            if tool_name == "text":
                self.ghost_item.setPos(scene_pos.x(), scene_pos.y())
            else:
                self.ghost_item.setPos(scene_pos.x() - (rect.width()*scale) / 2, scene_pos.y() - (rect.height()*scale) / 2)
        self.view.setFocus()

    def apply_tool(self, pos):
        tool = self.current_tool
        self.current_tool = None
        self.view.viewport().setCursor(Qt.CursorShape.ArrowCursor)
        
        if self.ghost_item:
            self.scene.removeItem(self.ghost_item)
            self.ghost_item = None
            
        scale = self.last_scales.get(tool, 1.0)
        added_item = None
        bw = self.shape_border_width
        
        if tool == "text":
            text, ok = QInputDialog.getMultiLineText(self, "Add Text", "Enter text:")
            if ok and text:
                self.save_to_history()
                font_family = self.combo_font.currentText()
                item = MovableTextItem(
                    text,
                    font_family=font_family,
                    letter_spacing=self.spin_spacing.value(),
                    bold=self.btn_bold.isChecked(),
                    italic=self.btn_italic.isChecked(),
                    underline=self.btn_underline.isChecked()
                )
                item.type_str = "text"
                item.setScale(scale)
                item.setPos(pos.x(), pos.y())
                self.scene.addItem(item)
                added_item = item
        elif tool == "check":
            pixmap = QPixmap(30, 30)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.mark_color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.drawLine(5, 15, 12, 25)
            painter.drawLine(12, 25, 28, 5)
            painter.end()
            
            self.save_to_history()
            item = MovablePixmapItem(pixmap, item_type="check")
            item.color = self.mark_color
            item.border_width = bw
            item.setScale(scale)
            rect = item.boundingRect()
            item.setPos(pos.x() - (rect.width()*scale) / 2, pos.y() - (rect.height()*scale) / 2)
            self.scene.addItem(item)
            added_item = item
        elif tool == "cross":
            pixmap = QPixmap(30, 30)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.mark_color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.drawLine(5, 5, 25, 25)
            painter.drawLine(25, 5, 5, 25)
            painter.end()
            
            self.save_to_history()
            item = MovablePixmapItem(pixmap, item_type="cross")
            item.color = self.mark_color
            item.border_width = bw
            item.setScale(scale)
            rect = item.boundingRect()
            item.setPos(pos.x() - (rect.width()*scale) / 2, pos.y() - (rect.height()*scale) / 2)
            self.scene.addItem(item)
            added_item = item
        elif tool in ["rect", "circle", "triangle"]:
            pixmap = QPixmap(60, 60)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.mark_color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            
            if self.shape_filled:
                painter.setBrush(self.mark_color)
            else:
                painter.setBrush(Qt.BrushStyle.NoBrush)
                
            if tool == "rect":
                painter.drawRect(5, 5, 50, 50)
            elif tool == "circle":
                painter.drawEllipse(5, 5, 50, 50)
            elif tool == "triangle":
                poly = QPolygonF([QPointF(30, 5), QPointF(55, 55), QPointF(5, 55)])
                painter.drawPolygon(poly)
                
            painter.end()
            self.save_to_history()
            item = MovablePixmapItem(pixmap, item_type=tool)
            item.color = self.mark_color
            item.border_width = bw
            item.filled = self.shape_filled
            item.setScale(scale)
            rect = item.boundingRect()
            item.setPos(pos.x() - (rect.width()*scale) / 2, pos.y() - (rect.height()*scale) / 2)
            self.scene.addItem(item)
            added_item = item
        elif tool == "line":
            pixmap = QPixmap(60, 60)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            pen = QPen(self.mark_color, bw)
            painter.setPen(pen)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.drawLine(5, 30, 55, 30)
            painter.end()
            self.save_to_history()
            item = MovablePixmapItem(pixmap, item_type=tool)
            item.color = self.mark_color
            item.border_width = bw
            item.setScale(scale)
            rect = item.boundingRect()
            item.setPos(pos.x() - (rect.width()*scale) / 2, pos.y() - (rect.height()*scale) / 2)
            self.scene.addItem(item)
            added_item = item
        elif tool == "image":
            file_path, _ = QFileDialog.getOpenFileName(self, "Open Image", "", "Images (*.png *.jpg *.jpeg *.bmp)")
            if file_path:
                pixmap = QPixmap(file_path)
                if pixmap.isNull() or pixmap.width() <= 0 or pixmap.height() <= 0:
                    QMessageBox.warning(self, "Error", "Failed to load the selected image file.")
                    return
                self.save_to_history()
                if pixmap.width() > 300:
                    pixmap = pixmap.scaledToWidth(300, Qt.TransformationMode.SmoothTransformation)
                item = MovablePixmapItem(pixmap, img_path=file_path, item_type="image")
                item.setScale(scale)
                rect = item.boundingRect()
                item.setPos(pos.x() - (rect.width()*scale) / 2, pos.y() - (rect.height()*scale) / 2)
                self.scene.addItem(item)
                added_item = item
        elif tool == "signature":
            pixmap = QPixmap(self.signature_path)
            if pixmap.isNull() or pixmap.width() <= 0 or pixmap.height() <= 0:
                QMessageBox.warning(self, "Error", "Failed to load signature image. Please set a valid signature first.")
                return
            self.save_to_history()
            if pixmap.width() > 200:
                pixmap = pixmap.scaledToWidth(200, Qt.TransformationMode.SmoothTransformation)
            item = MovablePixmapItem(pixmap, img_path=self.signature_path, item_type="signature")
            item.setScale(scale)
            rect = item.boundingRect()
            item.setPos(pos.x() - (rect.width()*scale) / 2, pos.y() - (rect.height()*scale) / 2)
            self.scene.addItem(item)
            added_item = item
            
        if added_item:
            self.scene.clearSelection()
            added_item.setSelected(True)
            self.bring_to_front(added_item)
            if isinstance(added_item, MovableTextItem):
                self.refresh_search_if_active()

    def add_text(self):
        if not self.doc: return
        self.set_tool("text")

    def add_check(self):
        if not self.doc: return
        self.set_tool("check")

    def add_cross(self):
        if not self.doc: return
        self.set_tool("cross")

    def add_rect(self):
        if not self.doc: return
        self.set_tool("rect")

    def add_circle(self):
        if not self.doc: return
        self.set_tool("circle")

    def add_triangle(self):
        if not self.doc: return
        self.set_tool("triangle")

    def add_line(self):
        if not self.doc: return
        self.set_tool("line")

    def add_brush(self):
        if not self.doc: return
        self.set_tool("brush")

    def start_drawing(self, pos):
        self.is_drawing = True
        self.current_drawing_points = [pos]
        self.current_drawing_path = QGraphicsPathItem()
        pen = QPen(self.mark_color, self.shape_border_width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        self.current_drawing_path.setPen(pen)
        self.current_drawing_path.setZValue(10000.0)
        self.scene.addItem(self.current_drawing_path)
        path = QPainterPath(pos)
        self.current_drawing_path.setPath(path)

    def continue_drawing(self, pos):
        if not self.current_drawing_path:
            return
        self.current_drawing_points.append(pos)
        path = self.current_drawing_path.path()
        path.lineTo(pos)
        self.current_drawing_path.setPath(path)

    def finish_drawing(self):
        self.is_drawing = False
        if not self.current_drawing_path: return
        
        path = self.current_drawing_path.path()
        self._safe_remove_scene_item(self.current_drawing_path)
        self.current_drawing_path = None
        
        if len(self.current_drawing_points) < 2:
            return
            
        rect = path.boundingRect()
        bw = self.shape_border_width
        pad = bw + 2
        
        w = max(1, int(math.ceil(rect.width() + pad * 2)))
        h = max(1, int(math.ceil(rect.height() + pad * 2)))
        
        pixmap = QPixmap(w, h)
        pixmap.fill(Qt.GlobalColor.transparent)
        
        painter = QPainter(pixmap)
        pen = QPen(self.mark_color, bw, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        
        translated_path = QPainterPath()
        local_points = []
        for i, pt in enumerate(self.current_drawing_points):
            lx = pt.x() - rect.x() + pad
            ly = pt.y() - rect.y() + pad
            local_points.append((lx, ly))
            if i == 0:
                translated_path.moveTo(lx, ly)
            else:
                translated_path.lineTo(lx, ly)
                
        painter.drawPath(translated_path)
        painter.end()
        
        self.save_to_history()
        item = MovablePixmapItem(pixmap, item_type="brush")
        item.color = self.mark_color
        item.border_width = bw
        item.drawing_points = local_points
        item.setPos(rect.x() - pad, rect.y() - pad)
        self.scene.addItem(item)
        self.scene.clearSelection()
        item.setSelected(True)
        self.bring_to_front(item)
        
        self.current_tool = None
        self.view.viewport().setCursor(Qt.CursorShape.ArrowCursor)

    # ---------- Highlight draw helpers ----------
    def start_highlight(self, scene_pos):
        self.highlight_drag_start = scene_pos
        # Create preview rect
        preview_color = QColor(self.highlight_color)
        preview_color.setAlpha(60)
        self.highlight_preview_item = QGraphicsRectItem(QRectF(scene_pos, scene_pos))
        self.highlight_preview_item.setBrush(preview_color)
        pen_color = QColor(self.highlight_color)
        pen_color.setAlpha(140)
        self.highlight_preview_item.setPen(QPen(pen_color, 1, Qt.PenStyle.DashLine))
        self.highlight_preview_item.setZValue(0.5)
        self.scene.addItem(self.highlight_preview_item)

    def update_highlight_preview(self, scene_pos):
        if self.highlight_drag_start is None or self.highlight_preview_item is None:
            return
        start = self.highlight_drag_start
        rect = QRectF(
            min(start.x(), scene_pos.x()),
            min(start.y(), scene_pos.y()),
            abs(scene_pos.x() - start.x()),
            abs(scene_pos.y() - start.y())
        )
        self.highlight_preview_item.setRect(rect)

    def finish_highlight(self, scene_pos):
        if self.highlight_drag_start is None:
            return
        start = self.highlight_drag_start
        self.highlight_drag_start = None

        # Remove preview
        if self.highlight_preview_item:
            self.scene.removeItem(self.highlight_preview_item)
            self.highlight_preview_item = None

        x = min(start.x(), scene_pos.x())
        y = min(start.y(), scene_pos.y())
        w = abs(scene_pos.x() - start.x())
        h = abs(scene_pos.y() - start.y())
        if w < 5 or h < 5:
            # ...
            return

        self.save_to_history()
        item = HighlightItem(QRectF(0, 0, w, h), QColor(self.highlight_color))
        item.setPos(x, y)
        self.scene.addItem(item)
        self.scene.clearSelection()
        item.setSelected(True)
        self.bring_to_front(item)

        # Keep tool active so user can draw multiple highlights
        # (right-click or ESC to cancel)
        self.view.viewport().setCursor(Qt.CursorShape.CrossCursor)

    # ---------- end highlight helpers ----------

    def toggle_filled(self):
        self.shape_filled = not self.shape_filled
        self.btn_filled.setText("🟩 Fill: ON" if self.shape_filled else "🟩 Fill: OFF")
        if self.ghost_item and self.current_tool in ["rect", "circle", "triangle"]:
            current = self.current_tool
            self.set_tool(current)

    def set_mark_color(self):
        color = QColorDialog.getColor(self.mark_color, self, "Select Mark Color")
        if color.isValid():
            self.mark_color = color
            if self.ghost_item and self.current_tool in ["check", "cross", "rect", "circle", "triangle", "line"]:
                current = self.current_tool
                self.set_tool(current)

    def add_image(self):
        if not self.doc: return
        self.set_tool("image")

    def set_signature(self):
        last_dir = self.settings.value("last_img_dir", "")
        file_path, _ = QFileDialog.getOpenFileName(self, "Select Signature Image", last_dir, "Images (*.png *.jpg *.jpeg)")
        if file_path:
            self.settings.setValue("last_img_dir", os.path.dirname(file_path))
            pixmap = QPixmap(file_path)
            if not pixmap.isNull():
                pixmap.save(self.signature_path)
                self.settings.setValue("signature_path", self.signature_path)
                QMessageBox.information(self, "Success", "Signature image updated successfully.")
            else:
                QMessageBox.warning(self, "Error", "Failed to load signature image.")

    def add_signature(self):
        if not self.doc: return
        if not os.path.exists(self.signature_path):
            QMessageBox.warning(self, "Warning", "No signature found. Please set a signature first.")
            return
        self.set_tool("signature")

    def on_scroll_changed(self):
        self.update_page_info()
        if hasattr(self, 'floating_menu'):
            self.show_floating_menu()
        if self.doc and self.pdf_bg_items and len(self.doc) > self._max_hires_pages:
            self._zoom_rerender_timer.start(80)

    def _get_page_for_y_nearest(self, y_pos):
        if not self.page_rects:
            return None
        for rect in self.page_rects:
            if rect['start_y'] <= y_pos <= (rect['start_y'] + rect['height']):
                return rect
        if y_pos < self.page_rects[0]['start_y']:
            return self.page_rects[0]
        if y_pos > self.page_rects[-1]['start_y'] + self.page_rects[-1]['height']:
            return self.page_rects[-1]
        best = self.page_rects[0]
        best_dist = float('inf')
        for rect in self.page_rects:
            mid = rect['start_y'] + rect['height'] / 2.0
            dist = abs(y_pos - mid)
            if dist < best_dist:
                best_dist = dist
                best = rect
        return best

    def _get_current_page_index(self):
        if not self.page_rects:
            return 0
        view_center = self.view.viewport().rect().center()
        scene_y = self.view.mapToScene(view_center).y()
        rect = self._get_page_for_y_nearest(scene_y)
        return rect['page_num'] if rect is not None else 0

    def update_page_info(self):
        if not self.doc or not self.page_rects:
            self.lbl_page_info.setText(" Page: - / - ")
            return
        
        current_page = self._get_current_page_index() + 1
        total_pages = len(self.doc)
        self.lbl_page_info.setText(f" Page: {current_page} / {total_pages} ")

    def bring_to_front(self, item):
        """Increase Z-value of the item and its children within their respective layers."""
        if isinstance(item, HighlightItem):
            self.z_highlight += 0.01
            item.setZValue(self.z_highlight)
            if item.comment_line:
                item.comment_line.setZValue(self.z_highlight + 0.001)
            if item.comment_box:
                self.z_comment += 0.01
                item.comment_box.setZValue(self.z_comment)
        elif isinstance(item, (MovableTextItem, MovablePixmapItem)):
            self.z_general += 0.01
            item.setZValue(self.z_general)
        
        self.update_page_info()

    @staticmethod
    def _page_scene_height(page):
        """Return exact integer 150-DPI scene height matching _render_page_pixmap."""
        return max(1, (page.rect * fitz.Matrix(PDF_ZOOM, PDF_ZOOM)).irect.height)

    def _collect_item_center_ys(self):
        """Collect visual scene center Y for every serialized item in exact get_state() order."""
        centers = []
        for item in self.scene.items():
            if item in self.pdf_bg_items:
                continue
            if item == self.ghost_item:
                continue
            if item == self.highlight_preview_item:
                continue
            if isinstance(item, SearchHighlightItem):
                continue
            if isinstance(item, (HighlightItem, MovableTextItem, MovablePixmapItem)):
                centers.append(item.sceneBoundingRect().center().y())
        return centers

    def delete_current_page(self):
        if not self.doc or len(self.doc) <= 1:
            QMessageBox.warning(self, "Warning", "Cannot delete the only page in the document.")
            return
            
        page_to_delete = self._get_current_page_index()
                
        reply = QMessageBox.question(self, "Delete Page", f"Are you sure you want to delete page {page_to_delete + 1}?", 
                                     QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if reply == QMessageBox.StandardButton.Yes:
            self.save_to_history()
            state_json = self.get_state()
            item_centers = self._collect_item_center_ys()
            state = json.loads(state_json)
            
            deleted_rect = self.page_rects[page_to_delete]
            height_to_shift = deleted_rect['height'] + 20 # 20 is the spacing
            
            new_items = []
            items_list = state.get('items', [])
            for idx, item in enumerate(items_list):
                center_y = item_centers[idx] if idx < len(item_centers) else item['y']
                page_match = self._get_page_for_y_nearest(center_y)
                item_page = page_match['page_num'] if page_match is not None else page_to_delete
                if item_page < page_to_delete:
                    new_items.append(item)
                elif item_page > page_to_delete:
                    item['y'] = item['y'] - height_to_shift
                    new_items.append(item)
                # items belonging to deleted page are dropped

            state['items'] = new_items
            modified_state_json = json.dumps(state)

            with fitz.open("pdf", self.original_pdf_bytes) as temp_doc:
                temp_doc.delete_page(page_to_delete)
                new_bytes = temp_doc.tobytes(garbage=4, deflate=True)

            self._close_doc()
            self.original_pdf_bytes = new_bytes
            self.doc = fitz.open("pdf", self.original_pdf_bytes)
            self.pages_modified = True
            
            self.load_pdf(refresh_search=False)
            self.restore_state(modified_state_json)
            self.on_scroll_changed()

    def insert_pdf(self):
        if not self.doc: return
        
        last_dir = self.settings.value("last_pdf_dir", QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation))
        file_path, _ = QFileDialog.getOpenFileName(self, "Select PDF to Insert", last_dir, "PDF Files (*.pdf)")
        if not file_path: return
            
        total_pages = len(self.doc)
        insert_after, ok = QInputDialog.getInt(self, "Insert PDF", "Insert after page number (0 for beginning):", total_pages, 0, total_pages)
        
        if ok:
            insert_idx = insert_after
            try:
                with open(file_path, "rb") as f:
                    insert_bytes = f.read()
                with fitz.open("pdf", insert_bytes) as insert_doc:
                    if insert_doc.needs_pass and not self._authenticate_pdf_doc(insert_doc, title="Unlock Inserted PDF"):
                        return
                    num_inserted_pages = len(insert_doc)
                    if num_inserted_pages <= 0:
                        QMessageBox.warning(self, "Warning", "The selected PDF has no pages to insert.")
                        return
                    height_to_shift = sum(
                        self._page_scene_height(insert_doc[i]) + 20
                        for i in range(num_inserted_pages)
                    )
                    with fitz.open("pdf", self.original_pdf_bytes) as temp_doc:
                        temp_doc.insert_pdf(insert_doc, start_at=insert_idx)
                        new_bytes = temp_doc.tobytes(garbage=4, deflate=True)
            except Exception as e:
                logger.error(f"Failed to insert PDF '{file_path}': {e}", exc_info=True)
                QMessageBox.critical(self, "Error Inserting PDF", f"Could not insert PDF file:\n{file_path}\n\n{e}")
                return

            self.settings.setValue("last_pdf_dir", os.path.dirname(os.path.abspath(file_path)))
            self.save_to_history()

            # Save state and shift items belonging to pages at or after insert_idx
            state_json = self.get_state()
            item_centers = self._collect_item_center_ys()
            state = json.loads(state_json)
            
            for idx, item in enumerate(state.get('items', [])):
                center_y = item_centers[idx] if idx < len(item_centers) else item['y']
                page_match = self._get_page_for_y_nearest(center_y)
                if page_match is not None and page_match['page_num'] >= insert_idx:
                    item['y'] += height_to_shift
                    
            modified_state_json = json.dumps(state)
            
            self._close_doc()
            self.original_pdf_bytes = new_bytes
            self.doc = fitz.open("pdf", self.original_pdf_bytes)
            self.pages_modified = True
            
            self.load_pdf(refresh_search=False)
            self.restore_state(modified_state_json)
            self.on_scroll_changed()

    def add_blank_page(self):
        if not self.doc: return
        
        total_pages = len(self.doc)
        current_page = self._get_current_page_index()
                
        insert_after, ok = QInputDialog.getInt(self, "Add Blank Page", "Insert after page number (0 for beginning):", current_page + 1, 0, total_pages)
        
        if ok:
            self.save_to_history()
            insert_idx = insert_after
            
            # Save state
            state_json = self.get_state()
            item_centers = self._collect_item_center_ys()
            state = json.loads(state_json)
            
            with fitz.open("pdf", self.original_pdf_bytes) as temp_doc:
                # determine width and height from the previous page, or first page
                ref_page_idx = insert_idx - 1 if insert_idx > 0 else 0
                if ref_page_idx < len(temp_doc):
                    w, h = temp_doc[ref_page_idx].rect.width, temp_doc[ref_page_idx].rect.height
                else:
                    w, h = 595.0, 842.0 # A4
                    
                new_page = temp_doc.new_page(pno=insert_idx, width=w, height=h)
                height_to_shift = self._page_scene_height(new_page) + 20
                new_bytes = temp_doc.tobytes(garbage=4, deflate=True)
            
            for idx, item in enumerate(state.get('items', [])):
                center_y = item_centers[idx] if idx < len(item_centers) else item['y']
                page_match = self._get_page_for_y_nearest(center_y)
                if page_match is not None and page_match['page_num'] >= insert_idx:
                    item['y'] += height_to_shift
                    
            modified_state_json = json.dumps(state)
            
            self._close_doc()
            self.original_pdf_bytes = new_bytes
            self.doc = fitz.open("pdf", self.original_pdf_bytes)
            self.pages_modified = True
            
            self.load_pdf(refresh_search=False)
            self.restore_state(modified_state_json)
            self.on_scroll_changed()

    def get_page_for_y(self, y_pos):
        for rect in self.page_rects:
            if rect['start_y'] <= y_pos <= (rect['start_y'] + rect['height']):
                return rect
        return None

    def get_state(self):
        items_data = []
        for item in self.scene.items():
            if item in self.pdf_bg_items: continue
            if item == self.ghost_item: continue
            if item == self.highlight_preview_item: continue
            if isinstance(item, SearchHighlightItem): continue

            pos = item.pos()
            scale = item.scale()
            rot = item.rotation()
            origin = item.transformOriginPoint()

            if isinstance(item, HighlightItem):
                r = item.rect()
                c = item.highlight_color
                hl_data = {
                    "type": "highlight",
                    "x": pos.x() + r.x(), "y": pos.y() + r.y(),
                    "w": r.width(), "h": r.height(),
                    "color": [c.red(), c.green(), c.blue()],
                    "comment": getattr(item, 'comment_text', ""),
                    "z": item.zValue()
                }
                if item.comment_box is not None:
                    hl_data["comment_z"] = item.comment_box.zValue()
                if item.comment_line is not None:
                    hl_data["comment_line_z"] = item.comment_line.zValue()
                items_data.append(hl_data)
                continue

            if isinstance(item, MovableTextItem):
                c = item.defaultTextColor()
                items_data.append({
                    "type": "text", "text": item.toPlainText(),
                    "x": pos.x(), "y": pos.y(), "scale": scale, "rotation": rot,
                    "origin": [origin.x(), origin.y()],
                    "color": [c.red(), c.green(), c.blue()],
                    "font_size": item.font_size,
                    "letter_spacing": item.letter_spacing,
                    "font_family": getattr(item, 'font_family', "Courier New"),
                    "bold": getattr(item, 'font_bold', False),
                    "italic": getattr(item, 'font_italic', False),
                    "underline": getattr(item, 'font_underline', False),
                    "z": item.zValue()
                })
            elif isinstance(item, MovablePixmapItem):
                c = getattr(item, 'color', Qt.GlobalColor.black)
                qc = c if isinstance(c, QColor) else QColor(c)
                c_val = [qc.red(), qc.green(), qc.blue()] if qc.isValid() else [0, 0, 0]
                
                scale_x = getattr(item, 'scale_x', scale)
                scale_y = getattr(item, 'scale_y', scale)
                
                data = {
                    "type": item.type_str,
                    "x": pos.x(), "y": pos.y(), "scale": scale, "scale_x": scale_x, "scale_y": scale_y, "rotation": rot,
                    "origin": [origin.x(), origin.y()],
                    "color": c_val,
                    "filled": getattr(item, 'filled', False),
                    "border_width": getattr(item, 'border_width', 3),
                    "z": item.zValue()
                }
                
                if item.type_str == "brush" and hasattr(item, 'drawing_points'):
                    data["drawing_points"] = item.drawing_points
                    pm = item.pixmap()
                    if pm.width() > 0 and pm.height() > 0:
                        data["pixmap_w"] = pm.width()
                        data["pixmap_h"] = pm.height()
                
                if item.type_str in ["image", "signature"]:
                    pm = item.pixmap()
                    ck = pm.cacheKey()
                    cached_b64 = self._pixmap_png_cache.get(ck)
                    if cached_b64 is not None:
                        self._pixmap_png_cache.move_to_end(ck)
                        data["b64_png"] = cached_b64
                    else:
                        img = pm.toImage()
                        ba = QByteArray()
                        buf = QBuffer(ba)
                        buf.open(QIODevice.OpenModeFlag.WriteOnly)
                        img.save(buf, "PNG")
                        b64_png = base64.b64encode(ba.data()).decode("utf-8")
                        self._pixmap_png_cache[ck] = b64_png
                        if len(self._pixmap_png_cache) > 256:
                            self._pixmap_png_cache.popitem(last=False)
                        data["b64_png"] = b64_png
                
                items_data.append(data)
        return json.dumps({"items": items_data})

    def restore_state(self, json_str, *, raise_on_error=False):
        try:
            data = json.loads(json_str)
            if not isinstance(data, dict):
                raise ValueError("Editor state payload must be a JSON object.")
            items = data.get("items", [])
            if not isinstance(items, list):
                raise ValueError("Editor state 'items' field must be a list.")
            for item_data in items:
                if not isinstance(item_data, dict):
                    raise ValueError("Editor state item entry must be a JSON object.")
                t = item_data["type"]
                x = item_data["x"]
                y = item_data["y"]
                scale = item_data.get("scale", 1.0)
                scale_x = item_data.get("scale_x", scale)
                scale_y = item_data.get("scale_y", scale)
                rot = item_data.get("rotation", 0.0)
                saved_origin = item_data.get("origin")

                if t == "highlight":
                    c = item_data.get("color", [255, 235, 0])
                    color = QColor(c[0], c[1], c[2])
                    rect = QRectF(0, 0, item_data["w"], item_data["h"])
                    item = HighlightItem(rect, color)
                    item.setPos(x, y)
                    hl_z = item_data.get("z", self.z_highlight)
                    item.setZValue(hl_z)
                    if hl_z > self.z_highlight: self.z_highlight = hl_z
                    self.scene.addItem(item)
                    comment = item_data.get("comment", "")
                    if comment:
                        item.set_comment(comment)
                        if item.comment_line is not None:
                            line_z = item_data.get("comment_line_z", hl_z + 0.001)
                            item.comment_line.setZValue(line_z)
                        if item.comment_box is not None:
                            if "comment_z" in item_data:
                                box_z = item_data["comment_z"]
                            else:
                                self.z_comment += 0.01
                                box_z = self.z_comment
                            item.comment_box.setZValue(box_z)
                            if box_z > self.z_comment: self.z_comment = box_z
                    continue

                if t == "text":
                    font_family = item_data.get("font_family", "Courier New")
                    bold = item_data.get("bold", False)
                    italic = item_data.get("italic", False)
                    underline = item_data.get("underline", False)
                    item = MovableTextItem(
                        item_data["text"],
                        font_size=item_data.get("font_size", 16),
                        letter_spacing=item_data.get("letter_spacing", 0.0),
                        font_family=font_family,
                        bold=bold,
                        italic=italic,
                        underline=underline
                    )
                    color_arr = item_data.get("color", [0,0,0])
                    item.setDefaultTextColor(QColor(color_arr[0], color_arr[1], color_arr[2]))
                    if isinstance(saved_origin, list) and len(saved_origin) == 2:
                        item.setTransformOriginPoint(QPointF(saved_origin[0], saved_origin[1]))
                    elif rot != 0.0:
                        item.setTransformOriginPoint(item.boundingRect().center())
                    item.setScale(scale)
                    item.setPos(x, y)
                    item.setRotation(rot)
                    item.setZValue(item_data.get("z", self.z_general))
                    if item_data.get("z", 0) > self.z_general: self.z_general = item_data["z"]
                    self.scene.addItem(item)
                else:
                    color_arr = item_data.get("color", [0,0,0])
                    qcolor = QColor(color_arr[0], color_arr[1], color_arr[2])
                    
                    if t in ["image", "signature"]:
                        b64 = item_data.get("b64_png", "")
                        if b64:
                            ba = QByteArray(base64.b64decode(b64))
                            img = QImage()
                            img.loadFromData(ba, "PNG")
                            pixmap = QPixmap.fromImage(img)
                            item = MovablePixmapItem(pixmap, item_type=t)
                            item.color = qcolor
                            if isinstance(saved_origin, list) and len(saved_origin) == 2:
                                item.setTransformOriginPoint(QPointF(saved_origin[0], saved_origin[1]))
                            elif rot != 0.0:
                                item.setTransformOriginPoint(item.boundingRect().center())
                            item.setScaleXY(scale_x, scale_y)
                            item.setPos(x, y)
                            item.setRotation(rot)
                            item.setZValue(item_data.get("z", self.z_general))
                            if item_data.get("z", 0) > self.z_general: self.z_general = item_data["z"]
                            self.scene.addItem(item)
                    else:
                        pw = item_data.get("pixmap_w")
                        ph = item_data.get("pixmap_h")
                        init_pm = (
                            QPixmap(int(pw), int(ph))
                            if t == "brush" and isinstance(pw, (int, float)) and isinstance(ph, (int, float)) and pw > 0 and ph > 0
                            else QPixmap()
                        )
                        item = MovablePixmapItem(init_pm, item_type=t)
                        item.color = qcolor
                        item.filled = item_data.get("filled", False)
                        item.border_width = item_data.get("border_width", 3)
                        if "drawing_points" in item_data:
                            item.drawing_points = [tuple(p) for p in item_data["drawing_points"]]
                        item.redraw()
                        if isinstance(saved_origin, list) and len(saved_origin) == 2:
                            item.setTransformOriginPoint(QPointF(saved_origin[0], saved_origin[1]))
                        elif rot != 0.0:
                            item.setTransformOriginPoint(item.boundingRect().center())
                        item.setScaleXY(scale_x, scale_y)
                        item.setPos(x, y)
                        item.setRotation(rot)
                        item.setZValue(item_data.get("z", self.z_general))
                        if item_data.get("z", 0) > self.z_general: self.z_general = item_data["z"]
                        self.scene.addItem(item)
            self.refresh_search_if_active()
            return True
        except Exception:
            logger.error("Failed to restore state", exc_info=True)
            if raise_on_error:
                raise
            return False

    def edit_pdf(self):
        if not self.doc: return
        
        reply = QMessageBox.question(self, "Edit PDF", 
            "Convert all text and images in the current PDF into editable elements? "
            "(This cannot be easily undone until saved/reloaded without saving)", 
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            
        if reply != QMessageBox.StandardButton.Yes:
            return

        self.save_to_history()
        dpi_y = float(self.logicalDpiY()) if hasattr(self, "logicalDpiY") and self.logicalDpiY() > 0 else 96.0
        text_scale_factor = PDF_ZOOM / (dpi_y / 72.0)

        with fitz.open("pdf", self.original_pdf_bytes) as temp_doc:
            for page_num in range(len(temp_doc)):
                if page_num >= len(self.page_rects):
                    continue
                page = temp_doc[page_num]
                rect_info = self.page_rects[page_num]
                start_y = rect_info['start_y']
                page_rot = page.rotation % 360
                rot_mat = page.rotation_matrix if page_rot != 0 else None
                
                # Extract texts
                text_data = page.get_text("dict")
                for block in text_data.get("blocks", []):
                    if block.get("type") == 0:  # Text block
                        for line in block.get("lines", []):
                            for span in line.get("spans", []):
                                text = span.get("text", "").strip()
                                if not text: continue
                                
                                raw_bbox = fitz.Rect(span["bbox"])
                                vis_bbox = raw_bbox * rot_mat if rot_mat is not None else raw_bbox
                                font_size = span["size"]
                                color_int = span["color"]
                                
                                b = color_int & 255
                                g = (color_int >> 8) & 255
                                r = (color_int >> 16) & 255
                                
                                page.add_redact_annot(raw_bbox, cross_out=False, fill=None)
                                
                                item = MovableTextItem(text, font_size=font_size)
                                item.setDefaultTextColor(QColor(r, g, b))
                                
                                scene_x = vis_bbox.x0 * PDF_ZOOM
                                scene_y = start_y + vis_bbox.y0 * PDF_ZOOM
                                item.setPos(scene_x, scene_y)
                                
                                item.setScale(text_scale_factor)
                                self.z_general += 0.01
                                item.setZValue(self.z_general)
                                self.scene.addItem(item)
                
                # Extract images (handle all placements of each xref + fallback via fitz.Pixmap)
                seen_xrefs = set()
                for img_info in page.get_images(full=True):
                    xref = img_info[0]
                    if xref in seen_xrefs:
                        continue
                    seen_xrefs.add(xref)
                    rects = page.get_image_rects(xref)
                    if not rects:
                        continue

                    qimg = QImage()
                    loaded = False
                    try:
                        base_image = temp_doc.extract_image(xref)
                    except Exception:
                        base_image = None
                    if base_image and base_image.get("image"):
                        ba = QByteArray(base_image["image"])
                        loaded = qimg.loadFromData(ba)

                    if not loaded or qimg.isNull():
                        try:
                            fitz_pix = fitz.Pixmap(temp_doc, xref)
                            if fitz_pix.n - fitz_pix.alpha not in (3,) or fitz_pix.colorspace is None or fitz_pix.colorspace.n != 3:
                                fitz_pix = fitz.Pixmap(fitz.csRGB, fitz_pix)
                            fmt = QImage.Format.Format_RGBA8888 if fitz_pix.alpha else QImage.Format.Format_RGB888
                            qimg = QImage(fitz_pix.samples, fitz_pix.width, fitz_pix.height, fitz_pix.stride, fmt).copy()
                        except Exception as img_err:
                            logger.warning(f"Skipping unsupported PDF image xref {xref}: {img_err}")
                            continue

                    base_pixmap = QPixmap.fromImage(qimg)
                    if base_pixmap.isNull() or base_pixmap.width() <= 0 or base_pixmap.height() <= 0:
                        continue
                    if page_rot != 0:
                        base_pixmap = base_pixmap.transformed(
                            QTransform().rotate(page_rot),
                            Qt.TransformationMode.SmoothTransformation,
                        )
                        if base_pixmap.isNull() or base_pixmap.width() <= 0 or base_pixmap.height() <= 0:
                            continue

                    for raw_bbox in rects:
                        raw_rect = fitz.Rect(raw_bbox)
                        vis_bbox = raw_rect * rot_mat if rot_mat is not None else raw_rect
                        if vis_bbox.width <= 0 or vis_bbox.height <= 0:
                            continue
                        page.add_redact_annot(raw_rect, cross_out=False, fill=None)
                        item = MovablePixmapItem(QPixmap(base_pixmap), item_type="image")
                        
                        scene_x = vis_bbox.x0 * PDF_ZOOM
                        scene_y = start_y + vis_bbox.y0 * PDF_ZOOM
                        item.setPos(scene_x, scene_y)
                        
                        scale_x = vis_bbox.width * PDF_ZOOM / base_pixmap.width()
                        scale_y = vis_bbox.height * PDF_ZOOM / base_pixmap.height()
                        item.setScaleXY(scale_x, scale_y)
                        self.z_general += 0.01
                        item.setZValue(self.z_general)
                        self.scene.addItem(item)
                
                # Apply redactions for text and images first so they aren't captured in the vector graphic pixmaps
                page.apply_redactions(images=2)
                
                # Extract vector graphics (paths)
                drawings = page.get_drawings()
                if drawings:
                    valid_rects = []
                    page_area = page.rect.get_area()
                    for d in drawings:
                        r = fitz.Rect(d["rect"])
                        if not r.is_empty and r.get_area() < page_area * 0.5:
                            valid_rects.append(r)
                    
                    merged = True
                    while merged:
                        merged = False
                        new_rects = []
                        while valid_rects:
                            r1 = valid_rects.pop(0)
                            merged_r1 = False
                            for i, r2 in enumerate(new_rects):
                                r2_exp = fitz.Rect(r2.x0 - 2, r2.y0 - 2, r2.x1 + 2, r2.y1 + 2)
                                if r1.intersects(r2_exp):
                                    new_rects[i] = r2 | r1
                                    merged_r1 = True
                                    merged = True
                                    break
                            if not merged_r1:
                                new_rects.append(r1)
                        valid_rects = new_rects

                    mat = fitz.Matrix(PDF_ZOOM, PDF_ZOOM)
                    for raw_bbox in valid_rects:
                        vis_bbox = raw_bbox * rot_mat if rot_mat is not None else raw_bbox
                        clip_rect = vis_bbox & page.rect
                        if clip_rect.is_empty or clip_rect.width <= 0 or clip_rect.height <= 0:
                            continue
                        pix = page.get_pixmap(matrix=mat, clip=clip_rect, alpha=True, annots=False)
                        if pix.width > 0 and pix.height > 0:
                            img = QImage(pix.samples, pix.width, pix.height, pix.stride, QImage.Format.Format_RGBA8888 if pix.alpha else QImage.Format.Format_RGB888).copy()
                            pixmap = QPixmap.fromImage(img)
                            item = MovablePixmapItem(pixmap, item_type="image")
                            
                            scene_x = clip_rect.x0 * PDF_ZOOM
                            scene_y = start_y + clip_rect.y0 * PDF_ZOOM
                            item.setPos(scene_x, scene_y)
                            item.setScale(1.0)
                            self.z_general += 0.01
                            item.setZValue(self.z_general)
                            self.scene.addItem(item)
                            
                            page.add_redact_annot(raw_bbox, cross_out=False, fill=None)
                    
                page.apply_redactions(images=2)
            new_bytes = temp_doc.tobytes(garbage=4, deflate=True)
        
        self._close_doc()
        self.original_pdf_bytes = new_bytes
        self.doc = fitz.open("pdf", self.original_pdf_bytes)
        self.pages_modified = True
        self.refresh_pdf_page_pixmaps(invalidate=True)
        self.refresh_search_if_active()

    def _build_save_filename(self):
        """Build a suggested filename with suffixes based on modifications."""
        base = self.original_filename if self.original_filename else ""
        if not base:
            return ""
        
        # Clean up any previously appended editor suffixes without emptying the stem (e.g. '_M.pdf')
        if base.endswith("_MS") and len(base) > 3:
            base = base[:-3]
        elif base.endswith("_M") and len(base) > 2:
            base = base[:-2]
        
        if self.add_date_to_filename:
            # Match valid ISO-8601 (YYYY-MM-DD) or DD-MM-YYYY / DD-MM-YY / DD_MM date prefixes
            # without false-matching version numbers like '1.2_Spec.pdf' or invalid dates like '99-99_Report.pdf'
            iso_date_re = r'\d{4}[_.\-/](?:0?[1-9]|1[0-2])[_.\-/](?:0?[1-9]|[12]\d|3[01])'
            dmy_full_re = r'(?:0?[1-9]|[12]\d|3[01])[_.\-/](?:0?[1-9]|1[0-2])[_.\-/](?:\d{4}|\d{2})'
            dm_short_re = r'(?:0[1-9]|[12]\d|3[01])[_.\-/](?:0[1-9]|1[0-2])'
            date_prefix_re = rf'^(?:{iso_date_re}|{dmy_full_re}|{dm_short_re})(?=[_.\-\s]|$)'
            has_date = re.match(date_prefix_re, base) is not None
            if not has_date:
                date_prefix = datetime.now().strftime("%d_%m_%Y")
                base = f"{date_prefix}_{base}"
        
        has_modifications = bool(getattr(self, "pages_modified", False))
        has_signature = False
        
        for item in self.scene.items():
            if item in self.pdf_bg_items:
                continue
            if item == self.ghost_item:
                continue
            if item is self.highlight_preview_item:
                continue
            if isinstance(item, SearchHighlightItem):
                continue
            # Any user-added element (including highlights/comments) counts as a modification
            if isinstance(item, (MovableTextItem, MovablePixmapItem, HighlightItem)):
                has_modifications = True
                if isinstance(item, MovablePixmapItem) and item.type_str == "signature":
                    has_signature = True
        
        suffix = ""
        if has_modifications:
            suffix += "_M"
        if has_signature:
            suffix += "S"
        
        return base + suffix + ".pdf"

    def _reset_history_coalesce(self):
        self._history_coalesce_key = None

    def _capture_history_snapshot(self):
        return {
            "items_json": self.get_state(),
            "pdf_bytes": self.original_pdf_bytes,
            "z_highlight": self.z_highlight,
            "z_general": self.z_general,
            "z_comment": self.z_comment,
            "pages_modified": bool(getattr(self, "pages_modified", False)),
        }

    def _commit_history_snapshot(self, state):
        self._history_coalesce_timer.stop()
        self._history_coalesce_key = None
        self.undo_stack.append(state)
        if len(self.undo_stack) > self.max_history:
            self.undo_stack.pop(0)
        self.redo_stack.clear()
        self.update_undo_redo_buttons()

    def _save_history_coalesced(self, key):
        if not self._history_coalesce_timer.isActive() or self._history_coalesce_key != key:
            self._commit_history_snapshot(self._capture_history_snapshot())
            self._history_coalesce_key = key
        self._history_coalesce_timer.start()

    def save_to_history(self):
        # Capture current state BEFORE it is modified by an action.
        self._commit_history_snapshot(self._capture_history_snapshot())

    def update_undo_redo_buttons(self):
        undo_count = len(self.undo_stack)
        redo_count = len(self.redo_stack)
        
        self.btn_undo.setText(f"⏪ Undo ({undo_count})" if undo_count > 0 else "⏪ Undo")
        self.btn_undo.setEnabled(undo_count > 0)
        
        self.btn_redo.setText(f"⏩ Redo ({redo_count})" if redo_count > 0 else "⏩ Redo")
        self.btn_redo.setEnabled(redo_count > 0)

    def undo(self):
        if not self.undo_stack:
            return
        self._history_coalesce_timer.stop()
        self._history_coalesce_key = None
        
        # Save CURRENT state to redo stack
        current_state = self._capture_history_snapshot()
        self.redo_stack.append(current_state)
        
        # Restore state from undo stack
        prev_state = self.undo_stack.pop()
        self._apply_history_state(prev_state)
        self.update_undo_redo_buttons()

    def redo(self):
        if not self.redo_stack:
            return
        self._history_coalesce_timer.stop()
        self._history_coalesce_key = None
        
        # Save CURRENT state to undo stack
        current_state = self._capture_history_snapshot()
        self.undo_stack.append(current_state)
        
        # Restore state from redo stack
        next_state = self.redo_stack.pop()
        self._apply_history_state(next_state)
        self.update_undo_redo_buttons()

    def _apply_history_state(self, state):
        self.cancel_active_tool()
        self.z_highlight = state["z_highlight"]
        self.z_general = state["z_general"]
        self.z_comment = state["z_comment"]
        if "pages_modified" in state:
            self.pages_modified = bool(state["pages_modified"])
        
        if state["pdf_bytes"] != self.original_pdf_bytes:
            self._close_doc()
            self.original_pdf_bytes = state["pdf_bytes"]
            self.doc = fitz.open("pdf", self.original_pdf_bytes)
            self.load_pdf(refresh_search=False)
        else:
            # Clear annotation items safely while keeping PDF backgrounds and search highlights
            for item in list(self.scene.items()):
                if (
                    item not in self.pdf_bg_items
                    and item != self.ghost_item
                    and item != self.highlight_preview_item
                    and not isinstance(item, SearchHighlightItem)
                ):
                    if isinstance(item, HighlightItem):
                        self._safe_remove_scene_item(item.comment_box)
                        self._safe_remove_scene_item(item.comment_line)
                    self._safe_remove_scene_item(item)
        
        self.restore_state(state["items_json"])

    def _get_page_for_item(self, item):
        """Assign an item to the PDF page with maximum vertical visual overlap (falls back to None if off all pages)."""
        if not self.page_rects:
            return None
        bounds = item.sceneBoundingRect()
        top_y = bounds.top()
        bot_y = bounds.bottom()
        best_rect = None
        best_overlap = 0.0
        for rect in self.page_rects:
            p_top = rect['start_y']
            p_bot = p_top + rect['height']
            overlap = min(bot_y, p_bot) - max(top_y, p_top)
            if overlap > best_overlap:
                best_overlap = overlap
                best_rect = rect
        if best_rect is not None:
            return best_rect
        # Fallback for zero-height horizontal lines touching a page boundary
        if top_y == bot_y:
            return self.get_page_for_y(top_y)
        return None

    def save_pdf(self):
        if not self.doc:
            return
        if len(self.doc) == 0:
            QMessageBox.warning(self, "Warning", "Cannot save a PDF with zero pages.")
            return
        
        suggested_name = self._build_save_filename()
        
        # Determine initial path (session save dir > current pdf dir > filename only)
        if self.session_save_dir:
            initial_path = os.path.join(self.session_save_dir, suggested_name)
        elif self.current_pdf_dir:
            initial_path = os.path.join(self.current_pdf_dir, suggested_name)
        else:
            initial_path = suggested_name
            
        file_path, _ = QFileDialog.getSaveFileName(self, "Save PDF", initial_path, "PDF Files (*.pdf)")
        if not file_path:
            return
        if not file_path.lower().endswith(".pdf"):
            file_path += ".pdf"

        if self.save_pdf_to_path(file_path):
            self.session_save_dir = os.path.dirname(os.path.abspath(file_path))

    def save_pdf_to_path(self, file_path):
        """Export the current PDF and all editable annotations atomically to file_path."""
        if not self.doc or len(self.doc) == 0 or not self.original_pdf_bytes:
            return False

        dpi_y = float(self.logicalDpiY()) if hasattr(self, "logicalDpiY") and self.logicalDpiY() > 0 else 96.0
        tmp_path = None
        out_doc = None
        try:
            out_doc = fitz.open("pdf", self.original_pdf_bytes)

            # Bake any /Rotate (90/180/270) while preserving CropBox so all drawing ops use upright visual coords
            for p_idx in range(len(out_doc)):
                _normalize_page_for_export(out_doc[p_idx])

            page_font_cache = {}

            # Precompute highlight comment layouts (clamped before drawing connector lines) for Z-ordered rendering
            comment_line_map = {}
            comment_box_map = {}
            for hl in self.scene.items():
                if not isinstance(hl, HighlightItem):
                    continue
                if not (getattr(hl, 'comment_text', "") and hl.comment_box and hl.comment_line):
                    continue
                hl_page_info = self._get_page_for_item(hl)
                if not hl_page_info or hl_page_info['page_num'] >= len(out_doc):
                    continue
                hl_pnum = hl_page_info['page_num']
                hl_start_y = hl_page_info['start_y']
                hl_page = out_doc[hl_pnum]

                c = hl.highlight_color
                hl_fill = (c.redF(), c.greenF(), c.blueF())

                cb_font = hl.comment_box.font()
                cb_fm = QFontMetricsF(cb_font)
                cb_pt = cb_font.pointSizeF() if cb_font.pointSizeF() > 0 else 12.0
                cb_pdf_font_size = cb_pt * (dpi_y / DPI)
                cb_font_chain = _resolve_unicode_font_chain(cb_font.family() or "Arial", cb_font.bold(), cb_font.italic())
                cb_lines = hl.comment_box.toPlainText().split('\n')

                max_text_w = 0.0
                for ln in cb_lines:
                    w = _measure_unicode_text_length(ln, cb_font_chain, cb_pdf_font_size)
                    if w > max_text_w:
                        max_text_w = w

                margin_pdf = 8.0 / PDF_ZOOM
                line_h_pdf = max(cb_fm.lineSpacing(), cb_fm.height(), 1.0) / PDF_ZOOM
                ascent_pdf = cb_fm.ascent() / PDF_ZOOM
                pdf_bw = max_text_w + 2.0 * margin_pdf
                pdf_bh = len(cb_lines) * line_h_pdf + 2.0 * margin_pdf

                b_pos = hl.comment_box.scenePos()
                pdf_bx = b_pos.x() / PDF_ZOOM
                pdf_by = (b_pos.y() - hl_start_y) / PDF_ZOOM

                # Clamp horizontally inside page BEFORE computing connector line endpoint
                if pdf_bx + pdf_bw > hl_page.rect.width:
                    pdf_bx = max(0.0, hl_page.rect.width - pdf_bw - 4.0 / PDF_ZOOM)

                line_obj = hl.comment_line.line()
                l_start = line_obj.p1()
                l_end = line_obj.p2()
                pdf_lx0 = l_start.x() / PDF_ZOOM
                pdf_ly0 = (l_start.y() - hl_start_y) / PDF_ZOOM
                pdf_lx1 = min(l_end.x() / PDF_ZOOM, pdf_bx) if pdf_lx0 <= pdf_bx else max(l_end.x() / PDF_ZOOM, pdf_bx + pdf_bw)
                pdf_ly1 = (l_end.y() - hl_start_y) / PDF_ZOOM

                comment_line_map[id(hl.comment_line)] = (hl_pnum, fitz.Point(pdf_lx0, pdf_ly0), fitz.Point(pdf_lx1, pdf_ly1), hl_fill)
                comment_box_map[id(hl.comment_box)] = (
                    hl_pnum,
                    fitz.Rect(pdf_bx, pdf_by, pdf_bx + pdf_bw, pdf_by + pdf_bh),
                    cb_lines,
                    cb_font_chain,
                    cb_pdf_font_size,
                    margin_pdf,
                    ascent_pdf,
                    line_h_pdf,
                )

            # Iterate through items in REVERSED order (back to front) to respect exact scene Z-order in PDF export
            for item in reversed(self.scene.items()):
                if item in self.pdf_bg_items:
                    continue
                if item == self.ghost_item:
                    continue
                if item is self.highlight_preview_item:
                    continue
                if item is self.current_drawing_path:
                    continue
                if isinstance(item, SearchHighlightItem):
                    continue

                item_id = id(item)
                if item_id in comment_line_map:
                    c_pnum, lp0, lp1, l_color = comment_line_map[item_id]
                    out_doc[c_pnum].draw_line(lp0, lp1, color=l_color, width=1.5 / PDF_ZOOM)
                    continue

                if item_id in comment_box_map:
                    c_pnum, bg_rect, cb_lines, cb_chain, cb_fs, m_pdf, asc_pdf, lh_pdf = comment_box_map[item_id]
                    c_page = out_doc[c_pnum]
                    c_page.draw_rect(bg_rect, color=(0.4, 0.4, 0.4), fill=(0, 0, 0), fill_opacity=0.85, width=1.0)
                    cur_y = bg_rect.y0 + m_pdf + asc_pdf
                    for ln in cb_lines:
                        _write_unicode_line(
                            c_page,
                            bg_rect.x0 + m_pdf,
                            cur_y,
                            ln,
                            cb_chain,
                            cb_fs,
                            (1, 1, 1),
                            page_font_cache=page_font_cache,
                        )
                        cur_y += lh_pdf
                    continue

                page_info = self._get_page_for_item(item)
                if not page_info or page_info['page_num'] >= len(out_doc):
                    continue  # item is completely outside all page bounds

                page_num = page_info['page_num']
                start_y = page_info['start_y']
                page = out_doc[page_num]

                if isinstance(item, MovableTextItem):
                    text = item.toPlainText()
                    color = item.defaultTextColor()
                    r, g, b, _ = color.getRgbF()
                    fitz_color = (r, g, b)

                    font = item.font()
                    fm = QFontMetricsF(font)
                    scale = item.scale() if item.scale() > 0 else 1.0
                    pdf_font_size = (item.font_size * scale) * (dpi_y / DPI)

                    is_bold = getattr(item, 'font_bold', False)
                    is_italic = getattr(item, 'font_italic', False)
                    is_underline = getattr(item, 'font_underline', False)
                    font_chain = _resolve_unicode_font_chain(
                        getattr(item, 'font_family', 'Courier New'),
                        bold=is_bold,
                        italic=is_italic,
                    )

                    # Compute exact unrotated scaled top-left around the true scene pivot
                    origin = item.transformOriginPoint()
                    center_scene = item.mapToScene(origin)
                    unrot_tl_x = center_scene.x() - origin.x() * scale
                    unrot_tl_y = center_scene.y() - origin.y() * scale
                    pdf_x = unrot_tl_x / PDF_ZOOM
                    pdf_y = (unrot_tl_y - start_y) / PDF_ZOOM

                    rot = item.rotation()
                    morph = None
                    if rot != 0:
                        cx = center_scene.x() / PDF_ZOOM
                        cy = (center_scene.y() - start_y) / PDF_ZOOM
                        morph = (fitz.Point(cx, cy), fitz.Matrix(-rot))

                    lines = text.split('\n')
                    for i, line_text in enumerate(lines):
                        line_ascent_scene = (fm.ascent() + i * fm.lineSpacing()) * scale
                        line_pdf_y = pdf_y + (line_ascent_scene / PDF_ZOOM)

                        if item.letter_spacing == 0.0:
                            _write_unicode_line(
                                page, pdf_x, line_pdf_y, line_text, font_chain, pdf_font_size, fitz_color,
                                morph=morph, page_font_cache=page_font_cache,
                            )
                            line_width_pdf = _measure_unicode_text_length(line_text, font_chain, pdf_font_size)
                        else:
                            char_advances = [(fm.horizontalAdvance(ch) * scale) / PDF_ZOOM for ch in line_text]
                            _write_unicode_line(
                                page, pdf_x, line_pdf_y, line_text, font_chain, pdf_font_size, fitz_color,
                                morph=morph, char_advances=char_advances, page_font_cache=page_font_cache,
                            )
                            line_width_pdf = sum(char_advances)

                        if is_underline and line_text:
                            underline_y_scene = (fm.ascent() + 2 + i * fm.lineSpacing()) * scale
                            underline_pdf_y = pdf_y + (underline_y_scene / PDF_ZOOM)
                            pdf_x_end = pdf_x + line_width_pdf
                            page.draw_line(
                                fitz.Point(pdf_x, underline_pdf_y),
                                fitz.Point(pdf_x_end, underline_pdf_y),
                                color=fitz_color,
                                width=1.0 * scale / PDF_ZOOM,
                                morph=morph,
                            )

                elif isinstance(item, HighlightItem):
                    r = item.rect()
                    tl_scene = item.mapToScene(r.topLeft())
                    br_scene = item.mapToScene(r.bottomRight())
                    pdf_x0 = min(tl_scene.x(), br_scene.x()) / PDF_ZOOM
                    pdf_y0 = (min(tl_scene.y(), br_scene.y()) - start_y) / PDF_ZOOM
                    pdf_x1 = max(tl_scene.x(), br_scene.x()) / PDF_ZOOM
                    pdf_y1 = (max(tl_scene.y(), br_scene.y()) - start_y) / PDF_ZOOM
                    c = item.highlight_color
                    fitz_fill = (c.redF(), c.greenF(), c.blueF())
                    fitz_rect = fitz.Rect(pdf_x0, pdf_y0, pdf_x1, pdf_y1)
                    page.draw_rect(fitz_rect, color=None, fill=fitz_fill, fill_opacity=0.3, width=0)

                elif isinstance(item, MovablePixmapItem):
                    scale_x = getattr(item, 'scale_x', 1.0)
                    scale_y = getattr(item, 'scale_y', 1.0)
                    avg_scale = (abs(scale_x) + abs(scale_y)) / 2.0
                    rot = item.rotation()

                    # Align directly with MovablePixmapItem's unified T(pos)*T(origin)*R(rot)*S(sx,sy)*T(-origin)
                    origin = item.transformOriginPoint()
                    center_scene = item.mapToScene(origin)
                    unrot_tl_x = center_scene.x() - origin.x() * scale_x
                    unrot_tl_y = center_scene.y() - origin.y() * scale_y
                    pdf_x = unrot_tl_x / PDF_ZOOM
                    pdf_y = (unrot_tl_y - start_y) / PDF_ZOOM

                    morph = None
                    if rot != 0:
                        cx = center_scene.x() / PDF_ZOOM
                        cy = (center_scene.y() - start_y) / PDF_ZOOM
                        morph = (fitz.Point(cx, cy), fitz.Matrix(-rot))

                    if item.type_str in ["rect", "circle", "triangle", "line"]:
                        qc = item.color if isinstance(item.color, QColor) else QColor(item.color)
                        fitz_color = (qc.redF(), qc.greenF(), qc.blueF())
                        fill_color = fitz_color if getattr(item, 'filled', False) else None
                        width = getattr(item, 'border_width', 3) * avg_scale / PDF_ZOOM

                        inner_x = pdf_x + (5 * scale_x / PDF_ZOOM)
                        inner_y = pdf_y + (5 * scale_y / PDF_ZOOM)
                        inner_w = 50 * scale_x / PDF_ZOOM
                        inner_h = 50 * scale_y / PDF_ZOOM
                        inner_rect = fitz.Rect(inner_x, inner_y, inner_x + inner_w, inner_y + inner_h)

                        if item.type_str == "rect":
                            page.draw_rect(inner_rect, color=fitz_color, fill=fill_color, width=width, morph=morph)
                        elif item.type_str == "circle":
                            page.draw_oval(inner_rect, color=fitz_color, fill=fill_color, width=width, morph=morph)
                        elif item.type_str == "triangle":
                            p1 = fitz.Point(inner_rect.x0 + inner_w / 2, inner_rect.y0)
                            p2 = fitz.Point(inner_rect.x1, inner_rect.y1)
                            p3 = fitz.Point(inner_rect.x0, inner_rect.y1)
                            page.draw_polygon([p1, p2, p3], color=fitz_color, fill=fill_color, width=width, morph=morph)
                        elif item.type_str == "line":
                            p1 = fitz.Point(pdf_x + (5 * scale_x / PDF_ZOOM), pdf_y + (30 * scale_y / PDF_ZOOM))
                            p2 = fitz.Point(pdf_x + (55 * scale_x / PDF_ZOOM), pdf_y + (30 * scale_y / PDF_ZOOM))
                            page.draw_line(p1, p2, color=fitz_color, width=width, morph=morph)
                    elif item.type_str == "brush" and hasattr(item, 'drawing_points'):
                        qc = item.color if isinstance(item.color, QColor) else QColor(item.color)
                        fitz_color = (qc.redF(), qc.greenF(), qc.blueF())
                        width = getattr(item, 'border_width', 3) * avg_scale / PDF_ZOOM

                        pdf_points = [
                            fitz.Point(pdf_x + (px * scale_x / PDF_ZOOM), pdf_y + (py * scale_y / PDF_ZOOM))
                            for px, py in item.drawing_points
                        ]
                        if len(pdf_points) > 1:
                            page.draw_polyline(
                                pdf_points,
                                color=fitz_color,
                                width=width,
                                lineCap=1,
                                lineJoin=1,
                                morph=morph,
                            )
                    else:
                        pm = item.pixmap()
                        if pm.isNull() or pm.width() <= 0 or pm.height() <= 0:
                            continue

                        pm_rect = QRectF(0.0, 0.0, float(pm.width()), float(pm.height()))
                        if rot == 0:
                            pdf_rect = fitz.Rect(
                                pdf_x,
                                pdf_y,
                                pdf_x + (pm_rect.width() * scale_x) / PDF_ZOOM,
                                pdf_y + (pm_rect.height() * scale_y) / PDF_ZOOM,
                            )
                            export_img = pm.toImage()
                        else:
                            # Render directly through item.sceneTransform() so non-uniform scale + rotation match canvas exactly
                            sb = item.sceneTransform().mapRect(pm_rect)
                            if sb.width() <= 0 or sb.height() <= 0:
                                continue
                            max_dim = max(sb.width(), sb.height())
                            render_factor = min(2.0, 2400.0 / max(max_dim, 1.0))
                            out_w = max(1, int(round(sb.width() * render_factor)))
                            out_h = max(1, int(round(sb.height() * render_factor)))
                            export_img = QImage(out_w, out_h, QImage.Format.Format_ARGB32_Premultiplied)
                            export_img.fill(Qt.GlobalColor.transparent)
                            p = QPainter(export_img)
                            p.setRenderHints(
                                QPainter.RenderHint.Antialiasing
                                | QPainter.RenderHint.SmoothPixmapTransform
                            )
                            p.scale(out_w / sb.width(), out_h / sb.height())
                            p.translate(-sb.x(), -sb.y())
                            p.setTransform(item.sceneTransform(), combine=True)
                            p.drawPixmap(0, 0, pm)
                            p.end()

                            pdf_rect = fitz.Rect(
                                sb.left() / PDF_ZOOM,
                                (sb.top() - start_y) / PDF_ZOOM,
                                sb.right() / PDF_ZOOM,
                                (sb.bottom() - start_y) / PDF_ZOOM,
                            )

                        # Always serialize from in-memory pixmap bytes (never re-read item.img_path from disk)
                        byte_array = QByteArray()
                        buffer = QBuffer(byte_array)
                        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
                        export_img.save(buffer, "PNG")
                        page.insert_image(pdf_rect, stream=bytes(byte_array.data()), keep_proportion=False)

            state_json = self.get_state()
            existing_embs = set(out_doc.embfile_names())
            for emb_name in ("original_pdf", "editor_state"):
                if emb_name in existing_embs:
                    out_doc.embfile_del(emb_name)
            out_doc.embfile_add("original_pdf", self.original_pdf_bytes, filename="original.pdf")
            out_doc.embfile_add("editor_state", state_json.encode("utf-8"), filename="state.json")

            target_dir = os.path.dirname(os.path.abspath(file_path)) or "."
            os.makedirs(target_dir, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(prefix=".save_", suffix=".pdf.tmp", dir=target_dir)
            os.close(fd)
            out_doc.save(tmp_path, garbage=4, deflate=True)
            out_doc.close()
            out_doc = None
            os.replace(tmp_path, file_path)
            tmp_path = None
            return True
        except Exception as e:
            logger.error(f"Failed to save PDF to '{file_path}': {e}", exc_info=True)
            if out_doc is not None:
                try:
                    out_doc.close()
                except Exception:
                    pass
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            QMessageBox.critical(self, "Error Saving PDF", f"Could not save PDF file:\n{file_path}\n\n{e}")
            return False

    def print_pdf(self):
        if not self.doc or not self.page_rects:
            return
            
        from PyQt6.QtPrintSupport import QPrinter, QPrintDialog
        
        printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        if self.original_filename:
            printer.setDocName(self.original_filename)
        else:
            printer.setDocName("Document")
            
        dialog = QPrintDialog(printer, self)
        dialog.setMinMax(1, len(self.page_rects))
        if dialog.exec() != QPrintDialog.DialogCode.Accepted:
            return

        total_pages = len(self.page_rects)
        pr_range = printer.printRange()
        if pr_range == QPrinter.PrintRange.PageRange:
            start_p = max(1, printer.fromPage()) if printer.fromPage() > 0 else 1
            end_p = min(total_pages, printer.toPage()) if printer.toPage() > 0 else total_pages
            if start_p > end_p:
                start_p, end_p = end_p, start_p
            page_indices = list(range(start_p - 1, end_p))
        elif pr_range == QPrinter.PrintRange.CurrentPage:
            cur_idx = max(0, min(total_pages - 1, self._get_current_page_index()))
            page_indices = [cur_idx]
        else:
            page_indices = list(range(total_pages))

        if printer.pageOrder() == QPrinter.PageOrder.LastPageFirst:
            page_indices.reverse()
        if not page_indices:
            return

        # Save selection and overlay visibility before printing
        selected_items = list(self.scene.selectedItems())
        self.scene.clearSelection()

        ghost_visible = False
        preview_visible = False
        drawing_visible = False
        if self.ghost_item:
            ghost_visible = self.ghost_item.isVisible()
            self.ghost_item.setVisible(False)
        if self.highlight_preview_item:
            preview_visible = self.highlight_preview_item.isVisible()
            self.highlight_preview_item.setVisible(False)
        if self.current_drawing_path:
            drawing_visible = self.current_drawing_path.isVisible()
            self.current_drawing_path.setVisible(False)
        search_items_to_restore = []
        for item in getattr(self, 'search_highlight_items', []):
            if item.isVisible():
                search_items_to_restore.append(item)
                item.setVisible(False)
        if hasattr(self, 'floating_menu'):
            self.floating_menu.hide()

        painter = QPainter()
        try:
            # Configure first page orientation before opening the painter
            first_page = self.doc[self.page_rects[page_indices[0]]['page_num']]
            first_orient = (
                QPageLayout.Orientation.Landscape
                if first_page.rect.width > first_page.rect.height
                else QPageLayout.Orientation.Portrait
            )
            printer.setPageOrientation(first_orient)

            if not painter.begin(printer):
                logger.warning("QPainter.begin(printer) failed; print job aborted.")
                QMessageBox.warning(self, "Print Failed", "Could not start printing to the selected printer.")
                return

            painter.setRenderHints(
                QPainter.RenderHint.Antialiasing
                | QPainter.RenderHint.TextAntialiasing
                | QPainter.RenderHint.SmoothPixmapTransform
            )

            print_render_scale = 2.0
            for out_idx, rect_idx in enumerate(page_indices):
                p_rect = self.page_rects[rect_idx]
                page_num = p_rect['page_num']
                page = self.doc[page_num]
                p_width = page.rect.width
                p_height = page.rect.height

                page_orient = (
                    QPageLayout.Orientation.Landscape
                    if p_width > p_height
                    else QPageLayout.Orientation.Portrait
                )
                if out_idx > 0:
                    printer.setPageOrientation(page_orient)
                    if not printer.newPage():
                        raise RuntimeError("Printer rejected newPage() during multi-page print.")

                # Lazily upgrade ONLY the currently printed page to 300 DPI to avoid OOM on large PDFs
                bg_item = self.pdf_bg_items[page_num] if 0 <= page_num < len(self.pdf_bg_items) else None
                saved_pm = None
                saved_tf = None
                if bg_item is not None and self._page_rendered_scales.get(page_num, 0.0) < print_render_scale:
                    saved_pm = bg_item.pixmap()
                    saved_tf = bg_item.transform()
                    hi_pm, base_w, base_h, _ = self._render_page_pixmap(page, render_scale=print_render_scale)
                    self._apply_page_pixmap_to_item(bg_item, hi_pm, base_w, base_h)

                try:
                    scene_rect = QRectF(0, p_rect['start_y'], p_width * PDF_ZOOM, p_height * PDF_ZOOM)
                    # QPainter on non-fullPage QPrinter already has origin (0, 0) at printable margin top-left
                    printer_rect = printer.pageLayout().paintRectPixels(printer.resolution())
                    target_rect = (
                        QRectF(printer_rect)
                        if printer.fullPage()
                        else QRectF(0.0, 0.0, float(printer_rect.width()), float(printer_rect.height()))
                    )
                    self.scene.render(painter, target_rect, scene_rect)
                finally:
                    if bg_item is not None and saved_pm is not None:
                        bg_item.setPixmap(saved_pm)
                        bg_item.setTransform(saved_tf)
        except Exception as e:
            logger.error(f"Printing failed: {e}", exc_info=True)
            QMessageBox.critical(self, "Print Error", f"An error occurred while printing:\n{e}")
        finally:
            if painter.isActive():
                painter.end()
            for item in selected_items:
                try:
                    if item.scene() == self.scene:
                        item.setSelected(True)
                except RuntimeError:
                    pass
            if self.ghost_item:
                try:
                    self.ghost_item.setVisible(ghost_visible)
                except RuntimeError:
                    pass
            if self.highlight_preview_item:
                try:
                    self.highlight_preview_item.setVisible(preview_visible)
                except RuntimeError:
                    pass
            if self.current_drawing_path:
                try:
                    self.current_drawing_path.setVisible(drawing_visible)
                except RuntimeError:
                    pass
            for item in search_items_to_restore:
                try:
                    item.setVisible(True)
                except RuntimeError:
                    pass

    # -------------------------------------------------------------
    # Search Functionality
    # -------------------------------------------------------------
    def focus_search(self):
        if hasattr(self, 'search_input'):
            self.search_input.setFocus()
            self.search_input.selectAll()

    def clear_search(self):
        if hasattr(self, '_search_debounce_timer'):
            self._search_debounce_timer.stop()
        for item in getattr(self, 'search_highlight_items', []):
            self._safe_remove_scene_item(item)
        self.search_highlight_items.clear()
        self.search_matches.clear()
        self.current_search_index = -1
        self._search_truncated = False
        if hasattr(self, 'lbl_search_count'):
            self.lbl_search_count.setText("0 / 0")
            self.lbl_search_count.setStyleSheet("color: #888888; font-weight: bold; margin-left: 4px; margin-right: 4px;")
        if hasattr(self, 'btn_search_prev'):
            self.btn_search_prev.setEnabled(False)
        if hasattr(self, 'btn_search_next'):
            self.btn_search_next.setEnabled(False)

    def on_search_text_changed(self, text):
        query = text.strip()
        if not query:
            self.clear_search()
            return
        self._search_debounce_timer.start(180)

    def schedule_search_refresh_if_active(self):
        if hasattr(self, 'search_input') and self.search_input.text().strip():
            self._search_debounce_timer.start(180)

    def refresh_search_if_active(self):
        if hasattr(self, 'search_input') and self.search_input.text().strip():
            self.perform_search()

    def perform_search(self, query=None):
        if hasattr(self, '_search_debounce_timer'):
            self._search_debounce_timer.stop()
        if query is None:
            query = self.search_input.text().strip()
        if not query:
            self.clear_search()
            return

        # Clear previous highlights
        for item in self.search_highlight_items:
            self._safe_remove_scene_item(item)
        self.search_highlight_items.clear()
        self.search_matches.clear()
        self.current_search_index = -1
        self._search_truncated = False

        if not self.doc or not self.page_rects:
            self.lbl_search_count.setText("0 / 0")
            self.lbl_search_count.setStyleSheet("color: #888888; font-weight: bold; margin-left: 4px; margin-right: 4px;")
            self.btn_search_prev.setEnabled(False)
            self.btn_search_next.setEnabled(False)
            return

        pad_x = 2.0
        pad_y = 1.0

        # 1. Search in base PDF document (capped to prevent UI freezes on 1-letter queries)
        for page_num in range(len(self.doc)):
            if len(self.search_matches) >= MAX_SEARCH_MATCHES:
                self._search_truncated = True
                break
            if page_num >= len(self.page_rects):
                continue
            rect_info = self.page_rects[page_num]
            start_y = rect_info['start_y']
            page = self.doc[page_num]
            try:
                hits = page.search_for(query)
            except Exception as e:
                logger.error(f"Error searching text on page {page_num}: {e}")
                hits = []

            rot_mat = page.rotation_matrix if page.rotation != 0 else None
            for hit_rect in hits:
                if len(self.search_matches) >= MAX_SEARCH_MATCHES:
                    self._search_truncated = True
                    break
                if rot_mat is not None:
                    hit_rect = hit_rect * rot_mat
                sx = hit_rect.x0 * PDF_ZOOM
                sy = start_y + hit_rect.y0 * PDF_ZOOM
                sw = (hit_rect.x1 - hit_rect.x0) * PDF_ZOOM
                sh = (hit_rect.y1 - hit_rect.y0) * PDF_ZOOM

                scene_rect = QRectF(sx - pad_x, sy - pad_y, sw + 2 * pad_x, sh + 2 * pad_y)
                highlight_item = SearchHighlightItem(scene_rect, is_active=False)
                self.scene.addItem(highlight_item)
                self.search_highlight_items.append(highlight_item)
                self.search_matches.append({
                    'page_num': page_num,
                    'scene_rect': scene_rect,
                    'item': highlight_item
                })

        # 2. Search in user-added text items (MovableTextItem)
        query_lower = query.lower()
        for item in self.scene.items():
            if len(self.search_matches) >= MAX_SEARCH_MATCHES:
                self._search_truncated = True
                break
            if isinstance(item, MovableTextItem) and item.isVisible():
                item_text = item.toPlainText()
                if query_lower in item_text.lower():
                    item_scene_rect = item.sceneBoundingRect()
                    scene_rect = QRectF(item_scene_rect.x() - pad_x, item_scene_rect.y() - pad_y,
                                        item_scene_rect.width() + 2 * pad_x, item_scene_rect.height() + 2 * pad_y)
                    page_info = self._get_page_for_y_nearest(item_scene_rect.center().y())
                    p_num = page_info['page_num'] if page_info else 0

                    highlight_item = SearchHighlightItem(scene_rect, is_active=False)
                    self.scene.addItem(highlight_item)
                    self.search_highlight_items.append(highlight_item)
                    self.search_matches.append({
                        'page_num': p_num,
                        'scene_rect': scene_rect,
                        'item': highlight_item
                    })

        total = len(self.search_matches)
        if total == 0:
            self.lbl_search_count.setText("0 / 0")
            self.lbl_search_count.setStyleSheet("color: #e06c75; font-weight: bold; margin-left: 4px; margin-right: 4px;")
            self.btn_search_prev.setEnabled(False)
            self.btn_search_next.setEnabled(False)
            return

        # Sort matches in natural reading order: page, then top-to-bottom, left-to-right
        self.search_matches.sort(key=lambda m: (m['page_num'], m['scene_rect'].top(), m['scene_rect'].left()))

        # Determine best match near current viewport
        view_top = self.view.mapToScene(0, 0).y()
        best_idx = 0
        for idx, m in enumerate(self.search_matches):
            if m['scene_rect'].bottom() >= view_top:
                best_idx = idx
                break

        self.current_search_index = best_idx
        self.update_search_active_match()

    def update_search_active_match(self):
        total = len(self.search_matches)
        if total == 0 or self.current_search_index < 0:
            self.lbl_search_count.setText("0 / 0")
            self.lbl_search_count.setStyleSheet("color: #888888; font-weight: bold; margin-left: 4px; margin-right: 4px;")
            self.btn_search_prev.setEnabled(False)
            self.btn_search_next.setEnabled(False)
            return

        self.btn_search_prev.setEnabled(True)
        self.btn_search_next.setEnabled(True)
        suffix = "+" if getattr(self, '_search_truncated', False) else ""
        self.lbl_search_count.setText(f"{self.current_search_index + 1} / {total}{suffix}")
        self.lbl_search_count.setStyleSheet("color: #61afef; font-weight: bold; margin-left: 4px; margin-right: 4px;")

        for i, match in enumerate(self.search_matches):
            match['item'].set_active(i == self.current_search_index)

        # Center on active match in the view
        active_match = self.search_matches[self.current_search_index]
        self.view.centerOn(active_match['scene_rect'].center())

    def search_next(self):
        if not self.search_matches:
            return
        self.current_search_index = (self.current_search_index + 1) % len(self.search_matches)
        self.update_search_active_match()

    def search_prev(self):
        if not self.search_matches:
            return
        self.current_search_index = (self.current_search_index - 1) % len(self.search_matches)
        self.update_search_active_match()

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


def schedule_updater_cleanup(cleanup_dir, parent=None, max_attempts=40, initial_delay_ms=1500):
    """Asynchronously remove a validated temporary updater run directory after updater exits."""
    if not cleanup_dir:
        return
    if not is_safe_updater_run_dir(cleanup_dir):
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
        if not is_safe_updater_run_dir(cleanup_dir):
            logger.warning(f"Aborted cleanup of unsafe updater path: {cleanup_dir}")
            timer.stop()
            return
        shutil.rmtree(cleanup_dir, ignore_errors=True)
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
        super().drawPrimitive(element, option, painter, widget)


def apply_dark_app_style(app: QApplication) -> None:
    """Apply Fusion dark palette & crisp vector indicator arrows (prevents Qt 6.12 Win11 dark-box spinbox bug)."""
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


if __name__ == "__main__":
    startup_args = parse_startup_args(sys.argv)
    configure_logging(
        get_safe_log_path("updater_log.txt" if startup_args["mode"] == "updater" else "log.txt")
    )

    if startup_args["mode"] == "updater":
        set_windows_app_user_model_id("FlueschPluesch.MinimalPDFEditor.Updater")
        sys.exit(
            run_updater_mode(
                startup_args["manifest_path"],
                icon_path=get_preferred_app_icon_path(),
            )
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
            
    sys.exit(app.exec())
