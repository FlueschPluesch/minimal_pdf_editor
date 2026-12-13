from collections import OrderedDict
import math
import os

import pymupdf as fitz
from PyQt6.QtCore import QEvent, QSettings, Qt, QTimer
from PyQt6.QtGui import QColor, QFont, QKeySequence, QTransform
from PyQt6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QDialog,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from editor.constants import MAX_VIEW_ZOOM, MIN_VIEW_ZOOM
from editor.document_mixin import DocumentMixin
from editor.export_print_mixin import ExportPrintMixin
from editor.runtime import (
    get_current_log_path,
    load_app_icon,
    register_default_pdf_editor,
    resolve_attr,
)
from editor.search_mixin import SearchMixin
from editor.selection_mixin import SelectionMixin
from editor.state_history_mixin import StateHistoryMixin
from editor.tools_mixin import ToolsMixin
from editor.ui_setup import EditorUISetupMixin
from updater import DEFAULT_APP_VERSION, UpdateCheckDialog, prepare_and_launch_updater

_ORIG_QMENU = QMenu
_ORIG_UPDATE_CHECK_DIALOG = UpdateCheckDialog
_ORIG_PREPARE_AND_LAUNCH_UPDATER = prepare_and_launch_updater


class PDFEditor(
    EditorUISetupMixin,
    DocumentMixin,
    SelectionMixin,
    ToolsMixin,
    StateHistoryMixin,
    ExportPrintMixin,
    SearchMixin,
    QMainWindow,
):
    def __init__(self, skip_first_run=False):
        super().__init__()
        self.setWindowTitle("Minimal PDF Editor")
        self.setGeometry(100, 100, 1024, 768)
        self.setWindowState(Qt.WindowState.WindowMaximized)
        self.setWindowIcon(self.create_app_icon())

        self.settings = QSettings(
            QSettings.defaultFormat(), QSettings.Scope.UserScope, "MyCompany", "PDFEditorApp"
        )

        # Checkbox "Add date to filename" (default: True)
        self.add_date_to_filename = self.settings.value("add_date_to_filename", True, type=bool)

        self._load_build_info()
        self._init_state()
        self._init_signature_path()
        self._init_ui()

        self.apply_zoom()
        self.update_undo_redo_buttons()
        self._init_shortcuts()

        # Check if we should ask to set as default (only on first start, skipped during update session restore)
        self._first_run_timer = QTimer(self)
        self._first_run_timer.setSingleShot(True)
        self._first_run_timer.timeout.connect(self.check_first_run)
        if not skip_first_run:
            self._first_run_timer.start(500)

        self._screen_change_connected = False

    def _init_state(self):
        self.doc = None
        self.original_pdf_bytes = None
        self.pdf_password = None
        self.pdf_encryption_method = None
        self.pdf_permissions = None
        self.pdf_auth_level = 0
        self.pdf_owner_only_encrypted = False
        self._last_auth_password = None
        self._last_auth_level = 0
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

        self.page_rects = []  # stores dicts with page_num, start_y, height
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

    def closeEvent(self, event):
        self._first_run_timer.stop()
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

    @staticmethod
    def _is_spinbox_focus(widget):
        return isinstance(widget, QAbstractSpinBox) or (
            isinstance(widget, QLineEdit) and isinstance(widget.parent(), QAbstractSpinBox)
        )

    @staticmethod
    def _match_undo_redo_key(event):
        if event.matches(QKeySequence.StandardKey.Undo):
            return "undo"
        if event.matches(QKeySequence.StandardKey.Redo) or (
            event.key() == Qt.Key.Key_Y and event.modifiers() == Qt.KeyboardModifier.ControlModifier
        ):
            return "redo"
        return None

    def eventFilter(self, obj, event):
        if self._is_spinbox_focus(obj):
            etype = event.type()
            if etype == QEvent.Type.ShortcutOverride:
                if self._match_undo_redo_key(event) is not None:
                    # Prevent QDoubleSpinBox/internal QLineEdit from swallowing Ctrl+Z/Ctrl+Y/Ctrl+Shift+Z
                    event.ignore()
                    return True
            elif etype == QEvent.Type.KeyPress:
                action = self._match_undo_redo_key(event)
                if action == "undo":
                    self._on_undo_shortcut()
                    event.accept()
                    return True
                if action == "redo":
                    self._on_redo_shortcut()
                    event.accept()
                    return True
        return super().eventFilter(obj, event)

    def _on_undo_shortcut(self):
        fw = QApplication.focusWidget()
        if self._is_spinbox_focus(fw):
            self.undo()
            return
        if isinstance(fw, QLineEdit):
            if fw.isUndoAvailable():
                fw.undo()
                return
        elif isinstance(fw, QPlainTextEdit):
            if fw.document().isUndoAvailable():
                fw.undo()
                return
        self.undo()

    def _on_redo_shortcut(self):
        fw = QApplication.focusWidget()
        if self._is_spinbox_focus(fw):
            self.redo()
            return
        if isinstance(fw, QLineEdit):
            if fw.isRedoAvailable():
                fw.redo()
                return
        elif isinstance(fw, QPlainTextEdit):
            if fw.document().isRedoAvailable():
                fw.redo()
                return
        self.redo()

    def keyPressEvent(self, event):
        fw = QApplication.focusWidget()
        in_spinbox = self._is_spinbox_focus(fw)
        in_text_input = isinstance(fw, (QLineEdit, QPlainTextEdit)) and not in_spinbox

        if event.key() == Qt.Key.Key_Escape:
            if not in_text_input:
                if self.current_tool or self.is_drawing or self.highlight_drag_start is not None:
                    self.cancel_active_tool()
                    self.view.setFocus()
                    event.accept()
                    return
                if hasattr(self, "search_input") and self.search_input.text():
                    self.search_input.clear()
                    self.view.setFocus()
                    event.accept()
                    return
                if in_spinbox:
                    self.view.setFocus()
                    event.accept()
                    return

        if event.key() == Qt.Key.Key_Delete:
            if not in_text_input and not in_spinbox:
                if hasattr(self, "scene") and self.scene is not None and self.scene.selectedItems():
                    self.delete_selected()
                    event.accept()
                    return

        super().keyPressEvent(event)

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
        if hasattr(self, "floating_menu"):
            self.show_floating_menu()
        if hasattr(self, "lbl_page_info"):
            self.update_page_info()
        if self.doc and self.pdf_bg_items:
            self._zoom_rerender_timer.start(120)

    def show_settings_menu(self):
        menu_cls = resolve_attr("QMenu", QMenu, _ORIG_QMENU, facades=("main",))
        menu = menu_cls(self)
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

        log_path = get_current_log_path()
        log_content = "Log file not found."
        if os.path.exists(log_path):
            try:
                with open(log_path, "r", encoding="utf-8", errors="replace") as f:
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

        QMessageBox.about(
            self,
            "About Minimal PDF Editor",
            f"<h3>Minimal PDF Editor</h3>"
            f"<p>A powerful and easy-to-use PDF editor built with Python and PyQt6.</p>"
            f"<p><b>Author:</b> FlueschPluesch<br>"
            f"<b>Release:</b> {app_version}<br>"
            f"<b>Build Number:</b> {build_num}<br>"
            f"<b>Build Year:</b> {build_year}<br>"
            f"<b>PDF Engine (PyMuPDF):</b> v{pymupdf_version}</p>"
            f"<p>&copy; {build_year} FlueschPluesch</p>",
        )

    def check_for_updates(self):
        current_version = self.build_info.get("version", DEFAULT_APP_VERSION)
        build_num = self.build_info.get("build_number", "Unknown")
        dialog_cls = resolve_attr(
            "UpdateCheckDialog",
            UpdateCheckDialog,
            _ORIG_UPDATE_CHECK_DIALOG,
            facades=("main", "updater"),
        )
        dialog = dialog_cls(
            self,
            current_version=current_version,
            build_number=build_num,
        )
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.update_requested and dialog.release_info:
            launch_updater_fn = resolve_attr(
                "prepare_and_launch_updater",
                prepare_and_launch_updater,
                _ORIG_PREPARE_AND_LAUNCH_UPDATER,
                facades=("main", "updater"),
            )
            launch_updater_fn(
                self,
                dialog.release_info,
                current_version=current_version,
            )

    def set_as_default_pdf_editor(self):
        return register_default_pdf_editor(self)

    def check_first_run(self):
        if self.settings.value("asked_for_default", False, type=bool):
            return
        if not self.isVisible():
            return
        if (
            QApplication.activeModalWidget() is not None
            or QApplication.activePopupWidget() is not None
            or not self.isEnabled()
        ):
            self._first_run_timer.start(500)
            return
        reply = QMessageBox.question(
            self,
            "Set as Default?",
            "Would you like to set Minimal PDF Editor as your default PDF handler?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )

        if reply == QMessageBox.StandardButton.Yes:
            if self.set_as_default_pdf_editor():
                self.settings.setValue("asked_for_default", True)
        elif reply == QMessageBox.StandardButton.No:
            self.settings.setValue("asked_for_default", True)
