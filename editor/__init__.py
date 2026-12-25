"""Modular PDF editor package for Minimal PDF Editor."""

from editor.attachments_dialog import AttachmentsDialog
from editor.constants import (
    DPI,
    FONT_LIST,
    MAX_SEARCH_MATCHES,
    MAX_VIEW_ZOOM,
    MIN_VIEW_ZOOM,
    PAGE_SPACING,
    PDF_ZOOM,
    PROJECT_ROOT,
)
from editor.crop_dialog import CropAndNormalizeDialog
from editor.export_dialog import ExportFinalDialog
from editor.forms_mixin import FormFieldHighlightItem
from editor.image_export_dialog import ExportPagesImagesDialog
from editor.metadata_dialog import DocumentMetadataDialog
from editor.pages_sidebar import PagesSidebarWidget
from editor.pixmap_items import MovablePixmapItem
from editor.redaction_item import RedactionItem
from editor.security_dialog import PDFSecurityDialog
from editor.signature_pad import SignaturePadDialog
from editor.viewer_mixin import TextSelectionHighlightItem
from editor.watermark_dialog import WatermarkAndPageNumbersDialog
from editor.runtime import (
    IS_UPDATER_MODE,
    LOG_PATH,
    DarkFusionProxyStyle,
    _escape_desktop_exec_arg,
    _strip_outer_double_quotes,
    apply_dark_app_style,
    configure_logging,
    get_current_log_path,
    get_preferred_app_icon_path,
    get_safe_log_path,
    global_exception_handler,
    load_app_icon,
    parse_startup_args,
    register_default_pdf_editor,
    resolve_startup_pdf_path,
    resource_path,
    schedule_updater_cleanup,
    set_windows_app_user_model_id,
)
from editor.text_highlight_items import CommentBoxItem, HighlightItem, MovableTextItem
from editor.widgets import (
    FloatingMenu,
    MultiSelectFloatingMenu,
    PDFGraphicsView,
    SearchHighlightItem,
    SearchLineEdit,
    create_arrow_icon,
)
from editor.window import PDFEditor

__all__ = [
    "AttachmentsDialog",
    "CommentBoxItem",
    "CropAndNormalizeDialog",
    "DPI",
    "DarkFusionProxyStyle",
    "DocumentMetadataDialog",
    "ExportFinalDialog",
    "ExportPagesImagesDialog",
    "FONT_LIST",
    "FloatingMenu",
    "FormFieldHighlightItem",
    "HighlightItem",
    "IS_UPDATER_MODE",
    "LOG_PATH",
    "MAX_SEARCH_MATCHES",
    "MAX_VIEW_ZOOM",
    "MIN_VIEW_ZOOM",
    "MovablePixmapItem",
    "MovableTextItem",
    "MultiSelectFloatingMenu",
    "PAGE_SPACING",
    "PDFEditor",
    "PDFGraphicsView",
    "PDFSecurityDialog",
    "PDF_ZOOM",
    "PROJECT_ROOT",
    "PagesSidebarWidget",
    "RedactionItem",
    "SearchHighlightItem",
    "SearchLineEdit",
    "SignaturePadDialog",
    "TextSelectionHighlightItem",
    "WatermarkAndPageNumbersDialog",
    "apply_dark_app_style",
    "configure_logging",
    "create_arrow_icon",
    "get_current_log_path",
    "get_preferred_app_icon_path",
    "get_safe_log_path",
    "global_exception_handler",
    "load_app_icon",
    "parse_startup_args",
    "register_default_pdf_editor",
    "resolve_startup_pdf_path",
    "resource_path",
    "schedule_updater_cleanup",
    "set_windows_app_user_model_id",
]
