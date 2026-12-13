import json
import logging
import os
import shutil

from PyQt6.QtCore import QSize, QStandardPaths, Qt
from PyQt6.QtGui import QFont, QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QComboBox,
    QDoubleSpinBox,
    QGraphicsScene,
    QLabel,
    QPushButton,
    QSizePolicy,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from editor.constants import FONT_LIST, PROJECT_ROOT
from editor.runtime import resource_path
from editor.widgets import FloatingMenu, PDFGraphicsView, SearchLineEdit, create_arrow_icon
from updater import DEFAULT_APP_VERSION

logger = logging.getLogger(__name__)

EDITOR_DARK_STYLESHEET = """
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
"""

_BTN_FMT_STYLE = """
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


class EditorUISetupMixin:
    """Builds toolbars, central graphics canvas, shortcuts, and loads build/signature metadata."""

    def _load_build_info(self):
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

    def _init_signature_path(self):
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
                os.path.join(
                    QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation),
                    "signature.png",
                ),
                os.path.join(os.path.expanduser("~"), "AppData", "Local", "main", "signature.png"),
                os.path.join(os.path.expanduser("~"), "AppData", "Local", "python", "signature.png"),
                os.path.join(os.path.expanduser("~"), "AppData", "Local", "Minimal_PDF_Editor", "signature.png"),
                os.path.join(PROJECT_ROOT, "signature.png"),
            ]
            for candidate in candidate_paths:
                if os.path.exists(candidate) and os.path.abspath(candidate) != os.path.abspath(self.signature_path):
                    try:
                        shutil.copy2(candidate, self.signature_path)
                        logger.info(f"Restored existing signature from {candidate}")
                        break
                    except Exception as e:
                        logger.error(f"Failed copying candidate signature: {e}")

    def _init_ui(self):
        # Central widget and layout
        self.central_widget = QWidget()
        self.setCentralWidget(self.central_widget)
        self.main_layout = QVBoxLayout(self.central_widget)
        self.main_layout.setContentsMargins(0, 0, 0, 0)
        self.main_layout.setSpacing(0)

        # Global Dark Theme
        self.setStyleSheet(EDITOR_DARK_STYLESHEET)

        self._build_toolbar1()
        self.addToolBarBreak()
        self._build_toolbar2()
        self.addToolBarBreak()
        self._build_toolbar3()

        # Prevent toolbar action buttons from stealing keyboard focus from the canvas
        for tb in (self.toolbar1, self.toolbar2, self.toolbar3):
            for btn in tb.findChildren(QPushButton):
                btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        # Ensure Ctrl+Z / Ctrl+Y / Ctrl+Shift+Z undo/redo canvas edits even when a toolbar spinbox has focus
        for sb in (self.spin_spacing, self.spin_border, self.spin_rotation):
            sb.installEventFilter(self)
            if sb.lineEdit() is not None:
                sb.lineEdit().installEventFilter(self)

        # Graphics View
        self.scene = QGraphicsScene()
        self.scene.selectionChanged.connect(self.on_selection_changed)
        self.view = PDFGraphicsView(self.scene, self)
        self.view.verticalScrollBar().valueChanged.connect(self.on_scroll_changed)
        self.view.horizontalScrollBar().valueChanged.connect(self.on_scroll_changed)
        self.main_layout.addWidget(self.view)

        self.floating_menu = FloatingMenu(self)

    def _build_toolbar1(self):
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
        self.btn_search_prev.setIcon(create_arrow_icon("left"))
        self.btn_search_prev.setIconSize(QSize(16, 16))
        self.btn_search_prev.setToolTip("Previous match (Shift+Enter / Shift+F3)")
        self.btn_search_prev.setFixedSize(30, 28)
        self.btn_search_prev.setEnabled(False)
        self.btn_search_prev.clicked.connect(self.search_prev)
        self.toolbar1.addWidget(self.btn_search_prev)

        # Next match button
        self.btn_search_next = QPushButton()
        self.btn_search_next.setIcon(create_arrow_icon("right"))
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

    def _build_toolbar2(self):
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
        self.combo_font.addItems(FONT_LIST)
        for idx, f_name in enumerate(FONT_LIST):
            self.combo_font.setItemData(idx, QFont(f_name, 11), Qt.ItemDataRole.FontRole)
        self.combo_font.setFixedWidth(150)
        self.combo_font.setFont(QFont("Courier New", 11))
        self.combo_font.currentTextChanged.connect(self.update_font_family)
        self.combo_font.activated.connect(
            lambda _idx: self.view.setFocus() if hasattr(self, "view") and self.view is not None else None
        )
        self.toolbar2.addWidget(self.combo_font)

        self.btn_bold = QPushButton("B")
        self.btn_bold.setCheckable(True)
        self.btn_bold.setFixedSize(32, 28)
        self.btn_bold.setToolTip("Bold")
        self.btn_bold.setStyleSheet(_BTN_FMT_STYLE + " QPushButton { font-weight: bold; font-size: 14px; }")
        self.btn_bold.clicked.connect(self.toggle_bold)
        self.toolbar2.addWidget(self.btn_bold)

        self.btn_italic = QPushButton("I")
        self.btn_italic.setCheckable(True)
        self.btn_italic.setFixedSize(32, 28)
        self.btn_italic.setToolTip("Italic")
        self.btn_italic.setStyleSheet(
            _BTN_FMT_STYLE + " QPushButton { font-style: italic; font-size: 14px; font-family: 'Times New Roman', serif; }"
        )
        self.btn_italic.clicked.connect(self.toggle_italic)
        self.toolbar2.addWidget(self.btn_italic)

        self.btn_underline = QPushButton("U")
        self.btn_underline.setCheckable(True)
        self.btn_underline.setFixedSize(32, 28)
        self.btn_underline.setToolTip("Underline")
        self.btn_underline.setStyleSheet(_BTN_FMT_STYLE + " QPushButton { text-decoration: underline; font-size: 14px; }")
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

    def _build_toolbar3(self):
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

    def _init_shortcuts(self):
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
