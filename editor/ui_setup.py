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
    QSplitter,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from editor.constants import FONT_LIST, PROJECT_ROOT
from editor.pages_sidebar import PagesSidebarWidget
from editor.runtime import resource_path
from editor.welcome_widget import WelcomeOverlay
from editor.widgets import (
    FloatingMenu,
    MultiSelectFloatingMenu,
    PDFGraphicsView,
    SearchLineEdit,
    create_arrow_icon,
)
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
        padding: 4px 6px;
        spacing: 4px;
    }
    QPushButton {
        background-color: #333333;
        border: 1px solid #3e3e42;
        border-radius: 5px;
        padding: 4px 8px;
        font-size: 12px;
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
    QPushButton:checked {
        background-color: #007acc;
        border-color: #0099ff;
        color: #ffffff;
    }
    QPushButton:disabled {
        background-color: #2a2a2a;
        border-color: #333333;
        color: #666666;
    }
    QToolBar::separator {
        width: 1px;
        background-color: #3e3e42;
        margin: 0 4px;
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
        for sb in (self.spin_font_size, self.spin_spacing, self.spin_border, self.spin_rotation):
            sb.installEventFilter(self)
            if sb.lineEdit() is not None:
                sb.lineEdit().installEventFilter(self)

        # Graphics View + collapsible Pages Sidebar inside a QSplitter
        self.scene = QGraphicsScene()
        self.scene.selectionChanged.connect(self.on_selection_changed)
        self.view = PDFGraphicsView(self.scene, self)
        self.view.verticalScrollBar().valueChanged.connect(self.on_scroll_changed)
        self.view.horizontalScrollBar().valueChanged.connect(self.on_scroll_changed)

        self.pages_sidebar = PagesSidebarWidget(self)
        self.pages_sidebar.hide()

        self.main_splitter = QSplitter(Qt.Orientation.Horizontal, self.central_widget)
        self.main_splitter.setChildrenCollapsible(False)
        self.main_splitter.setHandleWidth(2)
        self.main_splitter.setStyleSheet("QSplitter::handle { background-color: #3e3e42; }")
        self.main_splitter.addWidget(self.pages_sidebar)
        self.main_splitter.addWidget(self.view)
        self.main_splitter.setStretchFactor(0, 0)
        self.main_splitter.setStretchFactor(1, 1)
        self.main_layout.addWidget(self.main_splitter)

        self.floating_menu = FloatingMenu(self)
        self.multi_select_menu = MultiSelectFloatingMenu(self)
        self.welcome_overlay = WelcomeOverlay(self)
        self._update_welcome_overlay()

    def _build_toolbar1(self):
        # Toolbar 1 (File & View)
        self.toolbar1 = QToolBar()
        self.toolbar1.setMovable(False)
        self.addToolBar(self.toolbar1)

        self.btn_open = QPushButton("📂 Open")
        self.btn_open.setToolTip("Open PDF (Ctrl+O)")
        self.btn_open.clicked.connect(self.open_pdf_dialog)
        self.toolbar1.addWidget(self.btn_open)

        self.btn_new_pdf = QPushButton("📄 New")
        self.btn_new_pdf.setToolTip("New Blank PDF (Ctrl+N)")
        self.btn_new_pdf.clicked.connect(self.new_blank_pdf)
        self.toolbar1.addWidget(self.btn_new_pdf)

        self.btn_edit = QPushButton("✏️ Edit PDF")
        self.btn_edit.setToolTip("Convert existing PDF text, images & vectors into editable elements")
        self.btn_edit.clicked.connect(self.edit_pdf)
        self.toolbar1.addWidget(self.btn_edit)

        self.btn_text_select = QPushButton("🔤 Select")
        self.btn_text_select.setCheckable(True)
        self.btn_text_select.setToolTip("Select & copy text from the underlying PDF (Ctrl+C to copy, ESC to exit)")
        self.btn_text_select.clicked.connect(self.activate_text_select)
        self.toolbar1.addWidget(self.btn_text_select)

        self.btn_save = QPushButton("💾 Save")
        self.btn_save.setToolTip("Save editable PDF (Ctrl+S) / Save As (Ctrl+Shift+S)")
        self.btn_save.setShortcut("Ctrl+S")
        self.btn_save.clicked.connect(self.save_pdf)
        self.toolbar1.addWidget(self.btn_save)

        self.btn_export = QPushButton("📤 Export")
        self.btn_export.setToolTip("Export clean final PDF for sharing (Ctrl+Shift+E)")
        self.btn_export.clicked.connect(self.export_final_pdf)
        self.toolbar1.addWidget(self.btn_export)

        self.btn_print = QPushButton("🖨️ Print")
        self.btn_print.setToolTip("Print PDF (Ctrl+P)")
        self.btn_print.setShortcut("Ctrl+P")
        self.btn_print.clicked.connect(self.print_pdf)
        self.toolbar1.addWidget(self.btn_print)

        self.btn_document_menu = QPushButton("📄 Document ▾")
        self.btn_document_menu.setToolTip(
            "Document tools: Recent Files, Password, Watermarks, Crop/A4, Attachments, Metadata, Image Export, Print Preview"
        )
        self.btn_document_menu.clicked.connect(self.show_document_menu)
        self.toolbar1.addWidget(self.btn_document_menu)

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

        self.btn_zoom_in = QPushButton("🔍+")
        self.btn_zoom_in.setToolTip("Zoom In (Ctrl++)")
        self.btn_zoom_in.clicked.connect(self.zoom_in)
        self.toolbar1.addWidget(self.btn_zoom_in)

        self.btn_zoom_out = QPushButton("🔎-")
        self.btn_zoom_out.setToolTip("Zoom Out (Ctrl+-)")
        self.btn_zoom_out.clicked.connect(self.zoom_out)
        self.toolbar1.addWidget(self.btn_zoom_out)

        self.btn_zoom_reset = QPushButton("100%")
        self.btn_zoom_reset.setToolTip("Reset Zoom to 100% (Ctrl+0)")
        self.btn_zoom_reset.setMinimumWidth(52)
        self.btn_zoom_reset.clicked.connect(self.reset_zoom)
        self.toolbar1.addWidget(self.btn_zoom_reset)

        self.btn_fit_width = QPushButton("↔️ Fit W")
        self.btn_fit_width.setToolTip("Fit page width to window")
        self.btn_fit_width.clicked.connect(self.fit_width)
        self.toolbar1.addWidget(self.btn_fit_width)

        self.btn_fit_page = QPushButton("⬜ Fit P")
        self.btn_fit_page.setToolTip("Fit entire page to window")
        self.btn_fit_page.clicked.connect(self.fit_page)
        self.toolbar1.addWidget(self.btn_fit_page)

        self.btn_view_menu = QPushButton("👁️ View ▾")
        self.btn_view_menu.setToolTip("View modes: Reading Mode (F11), Dark Page Mode, Sidebar, Form Highlights")
        self.btn_view_menu.clicked.connect(self.show_view_menu)
        self.toolbar1.addWidget(self.btn_view_menu)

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
        self.btn_text.setCheckable(True)
        self.btn_text.clicked.connect(self.add_text)
        self.toolbar2.addWidget(self.btn_text)

        lbl_font = QLabel(" Font:")
        lbl_font.setStyleSheet("color: #cccccc; font-weight: bold; margin-left: 5px;")
        self.toolbar2.addWidget(lbl_font)

        self.combo_font = QComboBox()
        self.combo_font.addItems(FONT_LIST)
        for idx, f_name in enumerate(FONT_LIST):
            self.combo_font.setItemData(idx, QFont(f_name, 11), Qt.ItemDataRole.FontRole)
        self.combo_font.setFixedWidth(130)
        self.combo_font.setFont(QFont("Courier New", 11))
        self.combo_font.currentTextChanged.connect(self.update_font_family)
        self.combo_font.activated.connect(
            lambda _idx: self.view.setFocus() if hasattr(self, "view") and self.view is not None else None
        )
        self.toolbar2.addWidget(self.combo_font)

        lbl_size = QLabel(" pt:")
        lbl_size.setStyleSheet("color: #cccccc; font-weight: bold; margin-left: 2px;")
        self.toolbar2.addWidget(lbl_size)

        self.spin_font_size = QDoubleSpinBox()
        self.spin_font_size.setRange(6.0, 144.0)
        self.spin_font_size.setValue(16.0)
        self.spin_font_size.setSingleStep(1.0)
        self.spin_font_size.setDecimals(1)
        self.spin_font_size.setFixedWidth(74)
        self.spin_font_size.setToolTip("Text font size (pt)")
        self.spin_font_size.valueChanged.connect(self.update_font_size)
        self.toolbar2.addWidget(self.spin_font_size)

        self.btn_bold = QPushButton("B")
        self.btn_bold.setCheckable(True)
        self.btn_bold.setFixedSize(28, 26)
        self.btn_bold.setToolTip("Bold")
        self.btn_bold.setStyleSheet(_BTN_FMT_STYLE + " QPushButton { font-weight: bold; font-size: 13px; }")
        self.btn_bold.clicked.connect(self.toggle_bold)
        self.toolbar2.addWidget(self.btn_bold)

        self.btn_italic = QPushButton("I")
        self.btn_italic.setCheckable(True)
        self.btn_italic.setFixedSize(28, 26)
        self.btn_italic.setToolTip("Italic")
        self.btn_italic.setStyleSheet(
            _BTN_FMT_STYLE + " QPushButton { font-style: italic; font-size: 13px; font-family: 'Times New Roman', serif; }"
        )
        self.btn_italic.clicked.connect(self.toggle_italic)
        self.toolbar2.addWidget(self.btn_italic)

        self.btn_underline = QPushButton("U")
        self.btn_underline.setCheckable(True)
        self.btn_underline.setFixedSize(28, 26)
        self.btn_underline.setToolTip("Underline")
        self.btn_underline.setStyleSheet(_BTN_FMT_STYLE + " QPushButton { text-decoration: underline; font-size: 13px; }")
        self.btn_underline.clicked.connect(self.toggle_underline)
        self.toolbar2.addWidget(self.btn_underline)

        self.btn_text_align = QPushButton("⬅")
        self.btn_text_align.setFixedSize(28, 26)
        self.btn_text_align.setToolTip("Text Alignment: Left (click to cycle)")
        self.btn_text_align.clicked.connect(self.cycle_text_alignment)
        self.toolbar2.addWidget(self.btn_text_align)

        self.btn_text_bg = QPushButton("⬜ BG")
        self.btn_text_bg.setCheckable(True)
        self.btn_text_bg.setToolTip("Toggle solid white background box behind text (Whiteout)")
        self.btn_text_bg.clicked.connect(self.toggle_text_bg)
        self.toolbar2.addWidget(self.btn_text_bg)

        lbl_spacing = QLabel(" Sp:")
        lbl_spacing.setStyleSheet("color: #cccccc; font-weight: bold; margin-left: 2px;")
        self.toolbar2.addWidget(lbl_spacing)

        self.spin_spacing = QDoubleSpinBox()
        self.spin_spacing.setRange(-20.0, 50.0)
        self.spin_spacing.setValue(0.0)
        self.spin_spacing.setSingleStep(0.5)
        self.spin_spacing.setDecimals(1)
        self.spin_spacing.setFixedWidth(74)
        self.spin_spacing.setToolTip("Letter spacing")
        self.spin_spacing.valueChanged.connect(self.update_spacing)
        self.toolbar2.addWidget(self.spin_spacing)

        self.toolbar2.addSeparator()

        self.btn_check = QPushButton("✅")
        self.btn_check.setCheckable(True)
        self.btn_check.setToolTip("Insert Check Mark (✓)")
        self.btn_check.clicked.connect(self.add_check)
        self.toolbar2.addWidget(self.btn_check)

        self.btn_cross = QPushButton("❌")
        self.btn_cross.setCheckable(True)
        self.btn_cross.setToolTip("Insert Cross Mark (X)")
        self.btn_cross.clicked.connect(self.add_cross)
        self.toolbar2.addWidget(self.btn_cross)

        self.toolbar2.addSeparator()

        self.btn_rect = QPushButton("⬛")
        self.btn_rect.setCheckable(True)
        self.btn_rect.setToolTip("Insert Rectangle")
        self.btn_rect.clicked.connect(self.add_rect)
        self.toolbar2.addWidget(self.btn_rect)

        self.btn_circle = QPushButton("⭕")
        self.btn_circle.setCheckable(True)
        self.btn_circle.setToolTip("Insert Circle")
        self.btn_circle.clicked.connect(self.add_circle)
        self.toolbar2.addWidget(self.btn_circle)

        self.btn_triangle = QPushButton("🔺")
        self.btn_triangle.setCheckable(True)
        self.btn_triangle.setToolTip("Insert Triangle")
        self.btn_triangle.clicked.connect(self.add_triangle)
        self.toolbar2.addWidget(self.btn_triangle)

        self.btn_line = QPushButton("➖")
        self.btn_line.setCheckable(True)
        self.btn_line.setToolTip("Insert Line")
        self.btn_line.clicked.connect(self.add_line)
        self.toolbar2.addWidget(self.btn_line)

        self.btn_arrow = QPushButton("➡️")
        self.btn_arrow.setCheckable(True)
        self.btn_arrow.setToolTip("Insert Vector Arrow")
        self.btn_arrow.clicked.connect(self.add_arrow)
        self.toolbar2.addWidget(self.btn_arrow)

        self.btn_brush = QPushButton("🖌️")
        self.btn_brush.setCheckable(True)
        self.btn_brush.setToolTip("Freehand Brush")
        self.btn_brush.clicked.connect(self.add_brush)
        self.toolbar2.addWidget(self.btn_brush)

        self.btn_filled = QPushButton("🟩 Fill: OFF")
        self.btn_filled.clicked.connect(self.toggle_filled)
        self.btn_filled.setCheckable(True)
        self.toolbar2.addWidget(self.btn_filled)

        lbl_border = QLabel(" W:")
        lbl_border.setStyleSheet("color: #cccccc; font-weight: bold; margin-left: 2px;")
        self.toolbar2.addWidget(lbl_border)

        self.spin_border = QDoubleSpinBox()
        self.spin_border.setRange(0.0, 20.0)
        self.spin_border.setValue(3.0)
        self.spin_border.setSingleStep(1.0)
        self.spin_border.setDecimals(1)
        self.spin_border.setFixedWidth(72)
        self.spin_border.setToolTip("Line / border width")
        self.spin_border.valueChanged.connect(self.update_border)
        self.toolbar2.addWidget(self.spin_border)

        lbl_rot = QLabel(" Rot:")
        lbl_rot.setStyleSheet("color: #cccccc; font-weight: bold; margin-left: 2px;")
        self.toolbar2.addWidget(lbl_rot)

        self.spin_rotation = QDoubleSpinBox()
        self.spin_rotation.setRange(-360.0, 360.0)
        self.spin_rotation.setValue(0.0)
        self.spin_rotation.setSingleStep(15.0)
        self.spin_rotation.setDecimals(1)
        self.spin_rotation.setFixedWidth(78)
        self.spin_rotation.setToolTip("Rotation angle (degrees)")
        self.spin_rotation.valueChanged.connect(self.update_rotation)
        self.toolbar2.addWidget(self.spin_rotation)

        self.toolbar2.addSeparator()

        self.btn_sticky_tool = QPushButton("📌 Pin")
        self.btn_sticky_tool.setCheckable(True)
        self.btn_sticky_tool.setToolTip("Keep active tool selected after placing an item (ESC or right-click to exit)")
        self.btn_sticky_tool.clicked.connect(self.toggle_sticky_tool_mode)
        self.toolbar2.addWidget(self.btn_sticky_tool)

    def _build_toolbar3(self):
        # Toolbar 3 (Media, Signatures, Highlights, Redaction & Pages)
        self.toolbar3 = QToolBar()
        self.toolbar3.setMovable(False)
        self.addToolBar(self.toolbar3)

        self.btn_color = QPushButton("Color")
        self.btn_color.setToolTip("Select active color for text, marks, shapes, and brush")
        self.btn_color.clicked.connect(self.set_mark_color)
        self._update_mark_color_btn()
        self.toolbar3.addWidget(self.btn_color)

        self.btn_image = QPushButton("🖼️ Image")
        self.btn_image.setCheckable(True)
        self.btn_image.clicked.connect(self.add_image)
        self.toolbar3.addWidget(self.btn_image)

        self.btn_stamp = QPushButton("📅 Stamp")
        self.btn_stamp.setCheckable(True)
        self.btn_stamp.setToolTip("Insert today's date or status stamp (APPROVED, PAID, CONFIDENTIAL, ...)")
        self.btn_stamp.clicked.connect(self.show_stamp_menu)
        self.toolbar3.addWidget(self.btn_stamp)

        self.toolbar3.addSeparator()

        self.btn_sig_pad = QPushButton("✍️ Sig Pad")
        self.btn_sig_pad.setToolTip("Draw, type, or import signatures (with automatic white-background removal)")
        self.btn_sig_pad.clicked.connect(self.open_signature_pad)
        self.toolbar3.addWidget(self.btn_sig_pad)

        self.btn_set_sig = QPushButton("⚙️ Set Sig")
        self.btn_set_sig.setToolTip("Import signature image directly from file")
        self.btn_set_sig.clicked.connect(self.set_signature)
        self.toolbar3.addWidget(self.btn_set_sig)

        self.btn_add_sig = QPushButton("🖋️ Sign")
        self.btn_add_sig.setCheckable(True)
        self.btn_add_sig.setToolTip("Place active signature onto PDF")
        self.btn_add_sig.clicked.connect(self.add_signature)
        self.toolbar3.addWidget(self.btn_add_sig)

        self.toolbar3.addSeparator()

        # --- Highlight & Redaction ---
        self.btn_highlight = QPushButton("🖍️ Highlight")
        self.btn_highlight.setCheckable(True)
        self.btn_highlight.setToolTip("Highlight & add comments")
        self.btn_highlight.clicked.connect(self.activate_highlight)
        self.toolbar3.addWidget(self.btn_highlight)

        self.btn_highlight_color = QPushButton()
        self.btn_highlight_color.setToolTip("Highlight Color")
        self.btn_highlight_color.setFixedWidth(28)
        self.btn_highlight_color.clicked.connect(self.set_highlight_color)
        self._update_highlight_color_btn()
        self.toolbar3.addWidget(self.btn_highlight_color)

        self.btn_redact = QPushButton("⬛ Redact")
        self.btn_redact.setCheckable(True)
        self.btn_redact.setToolTip("True Redaction: permanently remove sensitive text & image pixels on export")
        self.btn_redact.clicked.connect(self.activate_redact)
        self.toolbar3.addWidget(self.btn_redact)

        self.toolbar3.addSeparator()

        self.btn_pages_sidebar = QPushButton("📑 Pages")
        self.btn_pages_sidebar.setCheckable(True)
        self.btn_pages_sidebar.setToolTip("Show/Hide Page Thumbnails Sidebar (reorder, rotate, duplicate, extract)")
        self.btn_pages_sidebar.clicked.connect(self.toggle_pages_sidebar)
        self.toolbar3.addWidget(self.btn_pages_sidebar)

        self.lbl_page_info = QLabel(" Page: - / - ")
        self.lbl_page_info.setToolTip("Click or press Ctrl+G to jump to a page")
        self.lbl_page_info.setCursor(Qt.CursorShape.PointingHandCursor)
        self.lbl_page_info.setStyleSheet("color: #cccccc; font-weight: bold; margin-left: 3px; margin-right: 3px;")
        self.lbl_page_info.mousePressEvent = lambda _ev: self.prompt_go_to_page()
        self.toolbar3.addWidget(self.lbl_page_info)

        self.btn_rot_left = QPushButton("⟲")
        self.btn_rot_left.setToolTip("Rotate current page 90° left")
        self.btn_rot_left.setFixedWidth(30)
        self.btn_rot_left.clicked.connect(lambda: self.rotate_page(-90))
        self.toolbar3.addWidget(self.btn_rot_left)

        self.btn_rot_right = QPushButton("⟳")
        self.btn_rot_right.setToolTip("Rotate current page 90° right")
        self.btn_rot_right.setFixedWidth(30)
        self.btn_rot_right.clicked.connect(lambda: self.rotate_page(90))
        self.toolbar3.addWidget(self.btn_rot_right)

        self.btn_add_page = QPushButton("📄 +Page")
        self.btn_add_page.setToolTip("Add Blank Page")
        self.btn_add_page.clicked.connect(self.add_blank_page)
        self.toolbar3.addWidget(self.btn_add_page)

        self.btn_insert_pdf = QPushButton("📑 Insert")
        self.btn_insert_pdf.setToolTip("Insert another PDF into this document")
        self.btn_insert_pdf.clicked.connect(self.insert_pdf)
        self.toolbar3.addWidget(self.btn_insert_pdf)

        self.btn_extract_pages = QPushButton("✂️ Extract")
        self.btn_extract_pages.setToolTip("Extract selected pages (e.g. 1-3, 5) to a new PDF")
        self.btn_extract_pages.clicked.connect(self.extract_pages)
        self.toolbar3.addWidget(self.btn_extract_pages)

        self.btn_del_page = QPushButton("🗑️ Del")
        self.btn_del_page.setToolTip("Delete current page")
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

        # File, clipboard, duplication, and zoom shortcuts
        self.shortcut_open = QShortcut(QKeySequence.StandardKey.Open, self)
        self.shortcut_open.activated.connect(self.open_pdf_dialog)
        self.shortcut_new = QShortcut(QKeySequence.StandardKey.New, self)
        self.shortcut_new.activated.connect(self.new_blank_pdf)
        self.shortcut_save_as = QShortcut(QKeySequence("Ctrl+Shift+S"), self)
        self.shortcut_save_as.activated.connect(self.save_pdf_as)
        self.shortcut_export = QShortcut(QKeySequence("Ctrl+Shift+E"), self)
        self.shortcut_export.activated.connect(self.export_final_pdf)
        self.shortcut_copy = QShortcut(QKeySequence.StandardKey.Copy, self)
        self.shortcut_copy.activated.connect(self.copy_selected_text)
        self.shortcut_paste = QShortcut(QKeySequence.StandardKey.Paste, self)
        self.shortcut_paste.activated.connect(self.paste_from_clipboard)
        self.shortcut_duplicate = QShortcut(QKeySequence("Ctrl+D"), self)
        self.shortcut_duplicate.activated.connect(self._on_duplicate_shortcut)
        self.shortcut_select_all = QShortcut(QKeySequence.StandardKey.SelectAll, self)
        self.shortcut_select_all.activated.connect(self.select_all_items)
        self.shortcut_zoom_reset = QShortcut(QKeySequence("Ctrl+0"), self)
        self.shortcut_zoom_reset.activated.connect(self.reset_zoom)
        self.shortcut_zoom_in = QShortcut(QKeySequence("Ctrl++"), self)
        self.shortcut_zoom_in.activated.connect(self.zoom_in)
        self.shortcut_zoom_in_eq = QShortcut(QKeySequence("Ctrl+="), self)
        self.shortcut_zoom_in_eq.activated.connect(self.zoom_in)
        self.shortcut_zoom_out = QShortcut(QKeySequence("Ctrl+-"), self)
        self.shortcut_zoom_out.activated.connect(self.zoom_out)
        self.shortcut_goto_page = QShortcut(QKeySequence("Ctrl+G"), self)
        self.shortcut_goto_page.activated.connect(self.prompt_go_to_page)
        self.shortcut_print_preview = QShortcut(QKeySequence("Ctrl+Shift+P"), self)
        self.shortcut_print_preview.activated.connect(self.print_preview_pdf)
        self.shortcut_reading_mode = QShortcut(QKeySequence("F11"), self)
        self.shortcut_reading_mode.activated.connect(self.toggle_reading_mode)
        self.shortcut_help = QShortcut(QKeySequence("F1"), self)
        self.shortcut_help.activated.connect(self.show_shortcuts_dialog)
