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

from editor.autosave import clear_autosave_snapshot
from editor.constants import MAX_VIEW_ZOOM, MIN_VIEW_ZOOM, PDF_ZOOM
from editor.document_mixin import DocumentMixin
from editor.export_print_mixin import ExportPrintMixin
from editor.forms_mixin import FormsMixin
from editor.page_ops_mixin import PageOpsMixin
from editor.pixmap_items import MovablePixmapItem
from editor.redaction_item import RedactionItem
from editor.runtime import (
    get_current_log_path,
    load_app_icon,
    register_default_pdf_editor,
    resolve_attr,
)
from editor.search_mixin import SearchMixin
from editor.security_dialog import PDFSecurityDialog
from editor.selection_mixin import SelectionMixin
from editor.state_history_mixin import StateHistoryMixin
from editor.text_highlight_items import HighlightItem, MovableTextItem
from editor.tools_mixin import ToolsMixin
from editor.ui_setup import EditorUISetupMixin
from editor.view_modes_mixin import ViewModesMixin
from editor.viewer_mixin import ViewerInteractionMixin
from editor.welcome_widget import clear_recent_files
from updater import DEFAULT_APP_VERSION, UpdateCheckDialog, prepare_and_launch_updater

_DROPPABLE_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".bmp", ".webp", ".gif", ".tif", ".tiff"}

_ORIG_QMENU = QMenu
_ORIG_UPDATE_CHECK_DIALOG = UpdateCheckDialog
_ORIG_PREPARE_AND_LAUNCH_UPDATER = prepare_and_launch_updater


class PDFEditor(
    EditorUISetupMixin,
    DocumentMixin,
    PageOpsMixin,
    FormsMixin,
    ViewModesMixin,
    ViewerInteractionMixin,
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
        self.setAcceptDrops(True)

        self.settings = QSettings(
            QSettings.defaultFormat(), QSettings.Scope.UserScope, "MyCompany", "PDFEditorApp"
        )

        # Checkbox "Add date to filename" (default: True)
        self.add_date_to_filename = self.settings.value("add_date_to_filename", True, type=bool)

        self._load_build_info()
        self._init_state()
        self._init_view_modes_state(skip_startup_checks=skip_first_run)
        self._init_signature_path()
        self.default_signature_path = self.signature_path
        self._init_ui()

        self.apply_zoom()
        self.update_undo_redo_buttons()
        self._init_shortcuts()
        self.view.setFocus()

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
        self.pdf_security_modified = False
        self._last_auth_password = None
        self._last_auth_level = 0
        self.original_filename = None
        self.current_file_path = None
        self.last_saved_path = None
        self.is_dirty = False
        self._current_revision = 0
        self._saved_revision = 0
        self._next_revision = 0
        self._bypass_unsaved_prompt = False
        self.pages_modified = False
        self.current_tool = None
        self.sticky_tool_mode = False
        self.text_bg_enabled = False
        self.text_alignment = "left"
        self._pending_stamp = None
        self._init_viewer_interaction_state()
        self._init_forms_state()
        self.ghost_item = None
        self.last_scales = {}
        self.highlight_color = QColor(255, 235, 0)  # default: yellow
        self.highlight_drag_start = None
        self.highlight_preview_item = None
        self.redaction_drag_start = None
        self.redaction_preview_item = None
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

    def update_window_title(self):
        """Update window title with current document name and unsaved (*) indicator."""
        if not getattr(self, "doc", None):
            self.setWindowTitle("Minimal PDF Editor")
            return
        name = self.original_filename or "Untitled"
        display_name = name if name.lower().endswith(".pdf") else f"{name}.pdf"
        prefix = "*" if getattr(self, "is_dirty", False) else ""
        self.setWindowTitle(f"{prefix}{display_name} — Minimal PDF Editor")

    def _update_welcome_overlay(self):
        overlay = getattr(self, "welcome_overlay", None)
        if overlay is None:
            return
        has_user_items = False
        if hasattr(self, "scene") and self.scene is not None:
            for item in self.scene.items():
                if isinstance(item, (MovableTextItem, MovablePixmapItem, HighlightItem, RedactionItem)):
                    has_user_items = True
                    break
        should_show = self.doc is None and not has_user_items and self.current_tool is None
        if should_show:
            overlay.refresh_recent_files()
            overlay.show()
            overlay.raise_()
        else:
            overlay.hide()

    def refresh_recent_files_ui(self):
        overlay = getattr(self, "welcome_overlay", None)
        if overlay is not None:
            overlay.refresh_recent_files()

    def _confirm_discard_unsaved_changes(self) -> bool:
        """Prompt to save/discard unsaved changes. Return True if safe to proceed."""
        if (
            getattr(self, "doc", None) is None
            or not getattr(self, "is_dirty", False)
            or getattr(self, "_bypass_unsaved_prompt", False)
            or not self.isEnabled()
        ):
            return True

        name = self.original_filename or "Untitled"
        display_name = name if name.lower().endswith(".pdf") else f"{name}.pdf"
        reply = QMessageBox.question(
            self,
            "Unsaved Changes",
            f"You have unsaved changes in '{display_name}'.\nDo you want to save before continuing?",
            QMessageBox.StandardButton.Save
            | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Save,
        )
        if reply == QMessageBox.StandardButton.Discard:
            return True
        if reply == QMessageBox.StandardButton.Save:
            return bool(self.save_pdf()) and not self.is_dirty
        return False

    def _extract_droppable_paths(self, mime_data) -> tuple[list[str], list[str]]:
        if mime_data is None or not mime_data.hasUrls():
            return [], []
        pdfs = []
        images = []
        for url in mime_data.urls():
            if not url.isLocalFile():
                continue
            local_path = url.toLocalFile()
            if not local_path or not os.path.isfile(local_path):
                continue
            ext = os.path.splitext(local_path)[1].lower()
            if ext == ".pdf":
                pdfs.append(local_path)
            elif ext in _DROPPABLE_IMAGE_EXTS:
                images.append(local_path)
        return pdfs, images

    def _can_accept_drop(self, mime_data) -> bool:
        pdfs, images = self._extract_droppable_paths(mime_data)
        return bool(pdfs or images)

    def _handle_drop_mime(self, mime_data, scene_pos=None) -> bool:
        pdfs, images = self._extract_droppable_paths(mime_data)
        if not pdfs and not images:
            return False

        if pdfs:
            if self.doc is None:
                if not self.open_pdf_file(pdfs[0]):
                    return False
                if len(pdfs) > 1:
                    self.insert_pdf_files(pdfs[1:], insert_after=len(self.doc))
                return True

            msg = QMessageBox(self)
            msg.setWindowTitle("Drop PDF")
            count_txt = f"{len(pdfs)} PDF files" if len(pdfs) > 1 else f"'{os.path.basename(pdfs[0])}'"
            msg.setText(f"What would you like to do with {count_txt}?")
            btn_append = msg.addButton("Append to Current PDF", QMessageBox.ButtonRole.AcceptRole)
            btn_open = msg.addButton("Open as New Document", QMessageBox.ButtonRole.ActionRole)
            msg.addButton(QMessageBox.StandardButton.Cancel)
            msg.setDefaultButton(btn_append)
            msg.exec()
            clicked = msg.clickedButton()
            if clicked == btn_append:
                return self.insert_pdf_files(pdfs, insert_after=len(self.doc))
            if clicked == btn_open:
                if not self._confirm_discard_unsaved_changes():
                    return False
                if not self.open_pdf_file(pdfs[0]):
                    return False
                if len(pdfs) > 1:
                    self.insert_pdf_files(pdfs[1:], insert_after=len(self.doc))
                return True
            return False

        # Image drop(s)
        if self.doc is None:
            return self.create_pdf_from_images(images, prompt_if_dirty=False)

        placed = False
        offset = 0.0
        for img_path in images:
            pos = scene_pos
            if pos is not None and offset > 0.0:
                from PyQt6.QtCore import QPointF

                pos = QPointF(pos.x() + offset, pos.y() + offset)
            if self.add_dropped_image(img_path, scene_pos=pos):
                placed = True
                offset += 24.0
        return placed

    def dragEnterEvent(self, event):
        if self._can_accept_drop(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        if self._can_accept_drop(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):
        if self._handle_drop_mime(event.mimeData(), scene_pos=None):
            event.acceptProposedAction()
        else:
            event.ignore()

    def closeEvent(self, event):
        if self.isVisible() and not self._confirm_discard_unsaved_changes():
            event.ignore()
            return
        if getattr(self, "_autosave_owned_by_session", False) and not getattr(self, "_bypass_unsaved_prompt", False):
            clear_autosave_snapshot()
            self._autosave_owned_by_session = False
        self._stop_view_modes_background_tasks()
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

    def _on_duplicate_shortcut(self):
        fw = QApplication.focusWidget()
        if isinstance(fw, (QLineEdit, QPlainTextEdit)) and not self._is_spinbox_focus(fw):
            return
        if hasattr(self, "scene") and self.scene is not None and self.scene.selectedItems():
            self.duplicate_selected()

    def keyPressEvent(self, event):
        fw = QApplication.focusWidget()
        in_spinbox = self._is_spinbox_focus(fw)
        in_text_input = isinstance(fw, (QLineEdit, QPlainTextEdit)) and not in_spinbox

        if event.key() == Qt.Key.Key_Escape:
            if not in_text_input:
                if (
                    self.current_tool
                    or self.is_drawing
                    or self.highlight_drag_start is not None
                    or getattr(self, "redaction_drag_start", None) is not None
                ):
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
                if getattr(self, "reading_mode", False):
                    self.toggle_reading_mode()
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

    def fit_width(self):
        if not self.doc or not self.page_rects:
            return
        cur_idx = self._get_current_page_index()
        page = self.doc[self.page_rects[cur_idx]["page_num"]]
        page_scene_w = max(1.0, float(page.rect.width) * PDF_ZOOM)
        vp_w = max(100, self.view.viewport().width() - 32)
        self.view_zoom = self._clamp_zoom(vp_w / page_scene_w)
        self.apply_zoom()

    def fit_page(self):
        if not self.doc or not self.page_rects:
            return
        cur_idx = self._get_current_page_index()
        page = self.doc[self.page_rects[cur_idx]["page_num"]]
        page_scene_w = max(1.0, float(page.rect.width) * PDF_ZOOM)
        page_scene_h = max(1.0, float(page.rect.height) * PDF_ZOOM)
        vp_w = max(100, self.view.viewport().width() - 32)
        vp_h = max(100, self.view.viewport().height() - 32)
        self.view_zoom = self._clamp_zoom(min(vp_w / page_scene_w, vp_h / page_scene_h))
        self.apply_zoom()

    def paste_from_clipboard(self):
        """Paste an image, local PDF/image URL, or text from the system clipboard onto the PDF."""
        fw = QApplication.focusWidget()
        if isinstance(fw, QLineEdit):
            fw.paste()
            return
        if isinstance(fw, QPlainTextEdit):
            fw.paste()
            return

        clipboard = QApplication.clipboard()
        if clipboard is None:
            return
        mime = clipboard.mimeData()
        if mime is None:
            return

        center_scene = self.view.mapToScene(self.view.viewport().rect().center())

        if mime.hasUrls() and self._can_accept_drop(mime):
            self._handle_drop_mime(mime, scene_pos=center_scene)
            return

        if mime.hasImage():
            pixmap = clipboard.pixmap()
            if pixmap.isNull():
                img = clipboard.image()
                if not img.isNull():
                    from PyQt6.QtGui import QPixmap

                    pixmap = QPixmap.fromImage(img)
            if pixmap.isNull() or pixmap.width() <= 0 or pixmap.height() <= 0:
                return
            if self.doc is None:
                if not self.new_blank_pdf(prompt_if_dirty=False):
                    return
                center_scene = self.view.mapToScene(self.view.viewport().rect().center())
            self.save_to_history()
            if pixmap.width() > 400:
                pixmap = pixmap.scaledToWidth(400, Qt.TransformationMode.SmoothTransformation)
            item = MovablePixmapItem(pixmap, item_type="image")
            rect = item.boundingRect()
            item.setPos(center_scene.x() - rect.width() / 2.0, center_scene.y() - rect.height() / 2.0)
            self.scene.addItem(item)
            self.scene.clearSelection()
            item.setSelected(True)
            self.bring_to_front(item)
            return

        if mime.hasText():
            text = mime.text()
            if not text or not text.strip():
                return
            if self.doc is None:
                return
            self.save_to_history()
            item = MovableTextItem(
                text,
                font_family=self.combo_font.currentText(),
                letter_spacing=self.spin_spacing.value(),
                bold=self.btn_bold.isChecked(),
                italic=self.btn_italic.isChecked(),
                underline=self.btn_underline.isChecked(),
            )
            item.setDefaultTextColor(QColor(self.mark_color))
            item.setScale(self.last_scales.get("text", 1.0))
            rect = item.boundingRect()
            scale = item.scale()
            item.setPos(
                center_scene.x() - (rect.width() * scale) / 2.0,
                center_scene.y() - (rect.height() * scale) / 2.0,
            )
            self.scene.addItem(item)
            self.scene.clearSelection()
            item.setSelected(True)
            self.bring_to_front(item)
            self.refresh_search_if_active()

    def apply_zoom(self):
        self.view_zoom = self._clamp_zoom(self.view_zoom)
        self.settings.setValue("view_zoom", self.view_zoom)
        transform = QTransform()
        transform.scale(self.view_zoom, self.view_zoom)
        self.view.setTransform(transform)
        if hasattr(self, "btn_zoom_reset"):
            self.btn_zoom_reset.setText(f"{int(round(self.view_zoom * 100))}%")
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
            QMenu::item:disabled {
                color: #666666;
            }
            QMenu::separator {
                height: 1px;
                background-color: #3e3e42;
                margin: 4px 10px;
            }
        """)
        if getattr(self, "_available_update_info", None) is not None:
            upd_info = self._available_update_info
            avail_action = menu.addAction(f"⬆️ Update Available ({upd_info.tag_name})!")
            avail_action.triggered.connect(
                lambda _checked=False, info=upd_info: self.check_for_updates(preloaded_info=info)
            )
            menu.addSeparator()

        prefix = "✅ " if self.add_date_to_filename else "⬜ "
        add_date_action = menu.addAction(f"{prefix}Add date to filename")
        add_date_action.triggered.connect(self.toggle_add_date_to_filename)

        auto_upd_prefix = "✅ " if getattr(self, "auto_check_updates", True) else "⬜ "
        auto_upd_action = menu.addAction(f"{auto_upd_prefix}Auto-check updates on startup")
        auto_upd_action.triggered.connect(self.toggle_auto_check_updates)

        default_action = menu.addAction("📌 Set as default PDF editor")
        default_action.triggered.connect(self.set_as_default_pdf_editor)

        menu.addSeparator()

        shortcuts_action = menu.addAction("⌨️ Keyboard Shortcuts (F1)")
        shortcuts_action.triggered.connect(self.show_shortcuts_dialog)

        update_action = menu.addAction("🔄 Check for Updates")
        update_action.triggered.connect(self.check_for_updates)

        log_action = menu.addAction("📋 Application Log")
        log_action.triggered.connect(self.show_log_dialog)

        about_action = menu.addAction("ℹ️ About")
        about_action.triggered.connect(self.show_about_dialog)

        # Position menu below the settings button
        btn_pos = self.btn_settings.mapToGlobal(self.btn_settings.rect().bottomLeft())
        menu.exec(btn_pos)

    def _clear_recent_files(self):
        clear_recent_files(self.settings)
        self.refresh_recent_files_ui()

    def toggle_pages_sidebar(self):
        sidebar = getattr(self, "pages_sidebar", None)
        btn = getattr(self, "btn_pages_sidebar", None)
        if sidebar is None:
            return
        show_now = not sidebar.isVisible()
        sidebar.setVisible(show_now)
        if btn is not None:
            btn.blockSignals(True)
            btn.setChecked(show_now)
            btn.blockSignals(False)
        if show_now:
            sidebar.refresh_thumbnails()
            if hasattr(self, "main_splitter"):
                total_w = max(400, self.main_splitter.width())
                sidebar_w = 250
                self.main_splitter.setSizes([sidebar_w, max(200, total_w - sidebar_w)])
        if hasattr(self, "welcome_overlay") and self.welcome_overlay is not None:
            self.welcome_overlay.reposition()

    def manage_pdf_security(self) -> bool:
        """Open the PDF Password & Permissions dialog and apply AES-256 protection settings."""
        if not self.doc:
            QMessageBox.information(self, "No PDF Open", "Please open or create a PDF first.")
            return False

        dlg = PDFSecurityDialog(
            self,
            has_user_password=bool(getattr(self, "pdf_password", None)),
            owner_only_encrypted=bool(getattr(self, "pdf_owner_only_encrypted", False)),
            current_permissions=getattr(self, "pdf_permissions", None),
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return False
        res = dlg.get_result()
        if not isinstance(res, dict):
            return False

        if res.get("action") == "remove":
            self.pdf_password = None
            self.pdf_owner_only_encrypted = False
            self.pdf_encryption_method = None
            self.pdf_permissions = None
            self.pdf_auth_level = 0
            self.pdf_security_modified = True
            self._next_revision = int(getattr(self, "_next_revision", 0)) + 1
            self._current_revision = self._next_revision
            self._sync_dirty_state()
            QMessageBox.information(
                self,
                "Protection Removed",
                "PDF password and permission restrictions will be removed when you Save or Export.",
            )
            return True

        if res.get("action") == "set":
            self.pdf_password = res.get("user_password")
            self.pdf_owner_only_encrypted = bool(res.get("owner_only", False))
            self.pdf_encryption_method = res.get("encryption_method", fitz.PDF_ENCRYPT_AES_256)
            self.pdf_permissions = res.get("permissions")
            # Use auth_level=2 so a distinct owner_pw is generated and recipient permissions are enforced
            self.pdf_auth_level = 2 if self.pdf_password else 0
            self.pdf_security_modified = True
            self._next_revision = int(getattr(self, "_next_revision", 0)) + 1
            self._current_revision = self._next_revision
            self._sync_dirty_state()
            QMessageBox.information(
                self,
                "Protection Configured",
                "AES-256 PDF security settings updated. Save or Export the PDF to apply them.",
            )
            return True
        return False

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

    def check_for_updates(self, preloaded_info=None):
        current_version = self.build_info.get("version", DEFAULT_APP_VERSION)
        build_num = self.build_info.get("build_number", "Unknown")
        dialog_cls = resolve_attr(
            "UpdateCheckDialog",
            UpdateCheckDialog,
            _ORIG_UPDATE_CHECK_DIALOG,
            facades=("main", "updater"),
        )
        dlg_kwargs = {
            "current_version": current_version,
            "build_number": build_num,
        }
        if preloaded_info is not None:
            dlg_kwargs["preloaded_info"] = preloaded_info
        try:
            dialog = dialog_cls(self, **dlg_kwargs)
        except TypeError:
            # Keep backward compatibility if tests monkeypatch dialog_cls without preloaded_info
            dialog = dialog_cls(self, current_version=current_version, build_number=build_num)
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
