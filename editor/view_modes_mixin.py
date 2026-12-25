"""Reading Mode (F11), Dark Page Mode (display-only), Image Export entry, and silent startup update checks."""

import logging
import os
import time

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import QApplication, QDialog, QMenu, QMessageBox, QPushButton, QTextBrowser, QVBoxLayout

from editor.attachments_dialog import list_foreign_attachments
from editor.autosave import (
    clear_autosave_snapshot,
    read_autosave_metadata,
    restore_autosave_snapshot,
    save_autosave_snapshot,
)
from editor.image_export_dialog import ExportPagesImagesDialog, export_pages_as_images
from editor.welcome_widget import load_recent_files
from updater import DEFAULT_APP_VERSION, UpdateCheckWorker

logger = logging.getLogger(__name__)

_AUTO_CHECK_INTERVAL_SECONDS = 24 * 60 * 60  # At most once every 24 hours
_AUTOSAVE_INTERVAL_MS = 60_000  # Periodic crash-recovery snapshot every 60 seconds
_DARK_MENU_STYLESHEET = """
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
"""


class ViewModesMixin:
    """Fullscreen Reading Mode (F11), Dark Page View, Page-to-Image export, Auto-Save, and update checks."""

    def _init_view_modes_state(self, *, skip_startup_checks: bool = False):
        self.reading_mode = False
        self._pre_reading_sidebar_visible = False
        self._pre_reading_window_state = None
        self.dark_page_mode = self.settings.value("dark_page_mode", False, type=bool)
        self.auto_check_updates = self.settings.value("auto_check_updates", True, type=bool)
        self._available_update_info = None
        self._bg_update_worker = None
        self._auto_update_timer = QTimer(self)
        self._auto_update_timer.setSingleShot(True)
        self._auto_update_timer.timeout.connect(self._run_background_update_check)

        self._pending_update_prompt_timer = QTimer(self)
        self._pending_update_prompt_timer.setSingleShot(True)
        self._pending_update_prompt_timer.timeout.connect(self._maybe_prompt_background_update)

        self._autosave_timer = QTimer(self)
        self._autosave_timer.setInterval(_AUTOSAVE_INTERVAL_MS)
        self._autosave_timer.timeout.connect(self._on_autosave_tick)
        self._autosave_timer.start()

        self._autosave_recovery_timer = QTimer(self)
        self._autosave_recovery_timer.setSingleShot(True)
        self._autosave_recovery_timer.timeout.connect(self._check_autosave_recovery)

        if not skip_startup_checks:
            self._autosave_recovery_timer.start(350)
            if self.auto_check_updates:
                self._auto_update_timer.start(2500)

    def _stop_view_modes_background_tasks(self):
        for attr in (
            "_auto_update_timer",
            "_pending_update_prompt_timer",
            "_autosave_timer",
            "_autosave_recovery_timer",
        ):
            t = getattr(self, attr, None)
            if t is not None:
                t.stop()
        worker = getattr(self, "_bg_update_worker", None)
        if worker is not None:
            try:
                if worker.isRunning():
                    worker.quit()
                    worker.wait(500)
            except RuntimeError:
                pass
            self._bg_update_worker = None

    def _on_autosave_tick(self):
        """Periodically persist a crash-recovery snapshot when the open document has unsaved edits."""
        if getattr(self, "doc", None) is not None and getattr(self, "is_dirty", False):
            save_autosave_snapshot(self)

    def _check_autosave_recovery(self):
        """Offer to restore an unsaved crash-recovery snapshot on startup when no document was opened via CLI."""
        if getattr(self, "doc", None) is not None or not self.isVisible():
            return
        if (
            QApplication.activeModalWidget() is not None
            or QApplication.activePopupWidget() is not None
            or not self.isEnabled()
        ):
            self._autosave_recovery_timer.start(500)
            return
        meta = read_autosave_metadata()
        if not meta:
            return
        fname = meta.get("original_filename") or "Untitled"
        saved_at = meta.get("saved_at") or "unknown time"
        enc_note = "\n(Password-protected — you will be prompted to unlock it.)" if meta.get("pdf_encrypted") else ""
        reply = QMessageBox.question(
            self,
            "Recover Unsaved Session?",
            f"An unsaved recovery snapshot was found for '{fname}' (saved {saved_at}).{enc_note}\n\n"
            "Would you like to recover it now?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if reply == QMessageBox.StandardButton.Yes:
            restore_autosave_snapshot(self)
        else:
            clear_autosave_snapshot()

    def toggle_reading_mode(self):
        """Toggle distraction-free fullscreen Reading Mode (F11) hiding toolbars & sidebar."""
        if not getattr(self, "reading_mode", False):
            self.reading_mode = True
            self._pre_reading_window_state = self.windowState()
            sidebar = getattr(self, "pages_sidebar", None)
            self._pre_reading_sidebar_visible = bool(sidebar is not None and sidebar.isVisible())
            for tb in (getattr(self, "toolbar1", None), getattr(self, "toolbar2", None), getattr(self, "toolbar3", None)):
                if tb is not None:
                    tb.hide()
            if sidebar is not None:
                sidebar.hide()
            self.showFullScreen()
        else:
            self.reading_mode = False
            for tb in (getattr(self, "toolbar1", None), getattr(self, "toolbar2", None), getattr(self, "toolbar3", None)):
                if tb is not None:
                    tb.show()
            sidebar = getattr(self, "pages_sidebar", None)
            if sidebar is not None and getattr(self, "_pre_reading_sidebar_visible", False):
                sidebar.show()
            prev = getattr(self, "_pre_reading_window_state", None)
            if prev is not None and (prev & Qt.WindowState.WindowMaximized):
                self.showMaximized()
            else:
                self.showNormal()

    def toggle_dark_page_mode(self):
        """Toggle display-only Dark Page Mode (inverts white PDF backgrounds for night reading)."""
        self.dark_page_mode = not bool(getattr(self, "dark_page_mode", False))
        self.settings.setValue("dark_page_mode", self.dark_page_mode)
        if self.doc and self.pdf_bg_items:
            self.refresh_pdf_page_pixmaps(invalidate=True)

    def export_pages_images_dialog(self) -> bool:
        """Open the Export Pages as Images dialog and write PNG/JPEG files."""
        if not self.doc or not self.page_rects:
            return False
        default_dir = self.session_save_dir or self.current_pdf_dir or ""
        dlg = ExportPagesImagesDialog(self, total_pages=len(self.doc), default_dir=default_dir)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return False
        cfg = dlg.get_result()
        if not isinstance(cfg, dict):
            return False

        try:
            paths = export_pages_as_images(
                self,
                cfg["output_dir"],
                page_indices=cfg["page_indices"],
                dpi=cfg["dpi"],
                fmt=cfg["fmt"],
                jpeg_quality=cfg["jpeg_quality"],
            )
        except Exception as e:
            logger.error(f"Failed exporting pages as images: {e}", exc_info=True)
            QMessageBox.critical(self, "Export Error", f"Could not export page images:\n\n{e}")
            return False

        if paths:
            self.session_save_dir = os.path.abspath(cfg["output_dir"])
            QMessageBox.information(
                self,
                "Images Exported",
                f"Exported {len(paths)} page image(s) to:\n{self.session_save_dir}",
            )
            return True
        return False

    def toggle_auto_check_updates(self):
        self.auto_check_updates = not bool(getattr(self, "auto_check_updates", True))
        self.settings.setValue("auto_check_updates", self.auto_check_updates)

    def _should_run_auto_update_check(self, now_ts: float | None = None) -> bool:
        if not getattr(self, "auto_check_updates", True):
            return False
        now = time.time() if now_ts is None else float(now_ts)
        try:
            last_ts = float(self.settings.value("last_auto_update_check_ts", 0.0) or 0.0)
        except (TypeError, ValueError):
            last_ts = 0.0
        return (now - last_ts) >= _AUTO_CHECK_INTERVAL_SECONDS

    def _run_background_update_check(self):
        if not self._should_run_auto_update_check():
            return
        if self._bg_update_worker is not None:
            return
        current_version = self.build_info.get("version", DEFAULT_APP_VERSION)
        worker = UpdateCheckWorker(current_version=current_version, parent=self)
        worker.finished_ok.connect(self._on_background_update_found)
        worker.finished_error.connect(self._on_background_update_failed)
        worker.finished.connect(self._cleanup_background_update_worker)
        self._bg_update_worker = worker
        worker.start()

    def _on_background_update_found(self, info):
        # Record check timestamp only after a successful GitHub response (offline startups retry next launch)
        self.settings.setValue("last_auto_update_check_ts", time.time())
        if getattr(info, "is_update_available", False):
            self._available_update_info = info
            btn = getattr(self, "btn_settings", None)
            if btn is not None:
                btn.setText("⚙️•")
                btn.setToolTip(f"Update available ({info.tag_name}) — click Settings to update")
                btn.setStyleSheet(
                    "QPushButton { background-color: #1f4e79; border: 1px solid #0099ff; color: #ffffff; }"
                    "QPushButton:hover { background-color: #296296; }"
                )
            # Automatically prompt ONCE per release tag (never nag again for the same release)
            last_prompted = str(self.settings.value("last_prompted_update_tag", "") or "")
            tag = str(getattr(info, "tag_name", "") or "")
            if tag and tag != last_prompted:
                timer = getattr(self, "_pending_update_prompt_timer", None)
                if timer is not None:
                    timer.start(100)

    def _maybe_prompt_background_update(self):
        info = getattr(self, "_available_update_info", None)
        if info is None or not getattr(info, "is_update_available", False):
            return
        if not self.isVisible():
            return
        if (
            QApplication.activeModalWidget() is not None
            or QApplication.activePopupWidget() is not None
            or not self.isEnabled()
        ):
            timer = getattr(self, "_pending_update_prompt_timer", None)
            if timer is not None:
                timer.start(600)
            return
        tag = str(getattr(info, "tag_name", "") or "")
        if not tag or tag == str(self.settings.value("last_prompted_update_tag", "") or ""):
            return
        # Persist immediately so this release tag is never auto-prompted a second time
        self.settings.setValue("last_prompted_update_tag", tag)
        self.check_for_updates(preloaded_info=info)

    def _on_background_update_failed(self, _err):
        # Silent by design — offline startups must never annoy the user
        pass

    def _cleanup_background_update_worker(self):
        worker = self._bg_update_worker
        self._bg_update_worker = None
        if worker is not None:
            worker.deleteLater()

    @staticmethod
    def _build_shortcuts_html() -> str:
        sections = [
            (
                "File & Export",
                [
                    ("Ctrl + O", "Open PDF"),
                    ("Ctrl + N", "New Blank PDF"),
                    ("Ctrl + S", "Save (lossless editable PDF)"),
                    ("Ctrl + Shift + S", "Save As..."),
                    ("Ctrl + Shift + E", "Export Clean Final PDF (flattened / compressed)"),
                    ("Ctrl + P", "Print PDF"),
                    ("Ctrl + Shift + P", "Print Preview"),
                ],
            ),
            (
                "Navigation & View",
                [
                    ("Space + Drag / Middle-Click", "Hand-Pan across pages"),
                    ("Ctrl + Wheel / Ctrl + + / -", "Zoom In / Zoom Out"),
                    ("Ctrl + 0", "Reset Zoom (100%)"),
                    ("Ctrl + G", "Go to Page..."),
                    ("F11", "Toggle Fullscreen Reading Mode (ESC to exit)"),
                    ("Ctrl + F", "Search Text in PDF"),
                    ("F3 / Shift + F3 / Enter", "Next / Previous Search Match"),
                ],
            ),
            (
                "Editing & Multi-Select",
                [
                    ("Ctrl + Z / Ctrl + Y", "Undo / Redo (also Ctrl + Shift + Z)"),
                    ("Drag on Empty Area", "Marquee Box Selection (Multi-Select)"),
                    ("Ctrl + A", "Select All Annotations (or text inside inputs)"),
                    ("Ctrl + C", "Copy Selected Text (Base PDF or Text Box)"),
                    ("Ctrl + V", "Paste Image / Screenshot / Text from Clipboard"),
                    ("Ctrl + D", "Duplicate Selected Item(s)"),
                    ("Arrow Keys", "Nudge Selected Item(s) by 1 px (or scroll)"),
                    ("Delete / Right-Click Item", "Delete Selected Item(s)"),
                    ("ESC / Right-Click", "Cancel Active Tool / Clear Search / Exit Reading Mode"),
                    ("F1", "Show this Keyboard Shortcuts Overview"),
                ],
            ),
        ]
        blocks = [
            "<style>"
            "body { color: #d4d4d4; font-family: 'Segoe UI', Arial, sans-serif; font-size: 13px; }"
            "h3 { color: #4fc1ff; margin: 10px 0 5px 0; font-size: 14px; border-bottom: 1px solid #3e3e42; padding-bottom: 3px; }"
            "table { width: 100%; border-collapse: collapse; margin-bottom: 4px; }"
            "td { padding: 3px 6px; vertical-align: middle; }"
            "td.key { width: 46%; padding-right: 16px; white-space: nowrap; }"
            "span.kbd { background-color: #333337; border: 1px solid #555555; border-radius: 4px; "
            "padding: 2px 6px; font-family: Consolas, monospace; font-size: 12px; color: #ffffff; }"
            "</style>"
        ]
        for heading, rows in sections:
            blocks.append(f"<h3>{heading}</h3><table>")
            for keys, desc in rows:
                blocks.append(
                    f"<tr><td class='key'><span class='kbd'>{keys}</span></td><td>{desc}</td></tr>"
                )
            blocks.append("</table>")
        return "".join(blocks)

    def _create_shortcuts_dialog(self) -> QDialog:
        dlg = QDialog(self)
        dlg.setWindowTitle("Keyboard Shortcuts")
        dlg.setMinimumSize(620, 620)
        dlg.setStyleSheet(
            "QDialog { background-color: #1e1e1e; color: #d4d4d4; }"
            "QTextBrowser { background-color: #252526; border: 1px solid #3e3e42; border-radius: 6px; padding: 8px; }"
            "QPushButton { background-color: #007acc; border: 1px solid #0099ff; border-radius: 5px; "
            "padding: 6px 18px; font-weight: bold; color: #ffffff; }"
            "QPushButton:hover { background-color: #168ad8; }"
        )
        layout = QVBoxLayout(dlg)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        browser = QTextBrowser(dlg)
        browser.setReadOnly(True)
        browser.setOpenExternalLinks(False)
        browser.setHtml(self._build_shortcuts_html())
        layout.addWidget(browser, 1)

        btn_close = QPushButton("Close", dlg)
        btn_close.setDefault(True)
        btn_close.clicked.connect(dlg.accept)
        layout.addWidget(btn_close, 0, Qt.AlignmentFlag.AlignRight)
        return dlg

    def show_shortcuts_dialog(self):
        """Show a compact dark-themed reference dialog listing all keyboard shortcuts (F1)."""
        dlg = self._create_shortcuts_dialog()
        dlg.exec()

    def show_document_menu(self):
        """Show the dedicated Document actions dropdown menu (Recent Files, Security, Watermarks, Crop/A4, Attachments, Metadata, Image Export, Print Preview)."""
        menu = QMenu(self)
        menu.setStyleSheet(_DARK_MENU_STYLESHEET)

        recents = load_recent_files(self.settings, existing_only=True)
        if recents:
            recent_menu = menu.addMenu("🕒 Recent Files")
            recent_menu.setStyleSheet(_DARK_MENU_STYLESHEET)
            for rpath in recents:
                act = recent_menu.addAction(os.path.basename(rpath))
                act.setToolTip(rpath)
                act.triggered.connect(lambda _checked=False, p=rpath: self.open_recent_pdf(p))
            recent_menu.addSeparator()
            clear_act = recent_menu.addAction("🗑️ Clear Recent Files")
            clear_act.triggered.connect(self._clear_recent_files)
            menu.addSeparator()

        has_doc = self.doc is not None

        security_action = menu.addAction("🔒 PDF Password && Permissions...")
        security_action.setEnabled(has_doc)
        security_action.triggered.connect(self.manage_pdf_security)

        wm_action = menu.addAction("💧 Watermark && Page Numbers...")
        wm_action.setEnabled(has_doc)
        wm_action.triggered.connect(self.open_watermark_dialog)

        crop_action = menu.addAction("✂️ Crop / Normalize to A4...")
        crop_action.setEnabled(has_doc)
        crop_action.triggered.connect(self.open_crop_dialog)

        att_count = len(list_foreign_attachments(self.doc)) if has_doc else 0
        att_label = f"📎 Embedded Attachments ({att_count})..." if att_count > 0 else "📎 Embedded Attachments..."
        att_action = menu.addAction(att_label)
        att_action.setEnabled(has_doc)
        att_action.triggered.connect(self.open_attachments_dialog)

        meta_action = menu.addAction("🏷️ Document Properties / Metadata...")
        meta_action.setEnabled(has_doc)
        meta_action.triggered.connect(self.open_metadata_dialog)

        menu.addSeparator()

        img_exp_action = menu.addAction("🖼️ Export Pages as Images (PNG/JPG)...")
        img_exp_action.setEnabled(has_doc)
        img_exp_action.triggered.connect(self.export_pages_images_dialog)

        preview_action = menu.addAction("👁️ Print Preview (Ctrl+Shift+P)")
        preview_action.setEnabled(has_doc)
        preview_action.triggered.connect(self.print_preview_pdf)

        anchor = getattr(self, "btn_document_menu", None)
        if anchor is not None:
            pos = anchor.mapToGlobal(anchor.rect().bottomLeft())
            menu.exec(pos)
        else:
            menu.exec()

    def show_view_menu(self):
        """Show the dedicated View modes dropdown menu (Reading Mode, Dark Page Mode, Sidebar, Form Highlights)."""
        menu = QMenu(self)
        menu.setStyleSheet(_DARK_MENU_STYLESHEET)

        read_prefix = "✅ " if getattr(self, "reading_mode", False) else "⬜ "
        reading_action = menu.addAction(f"{read_prefix}Reading Mode (F11)")
        reading_action.triggered.connect(self.toggle_reading_mode)

        dark_prefix = "✅ " if getattr(self, "dark_page_mode", False) else "⬜ "
        dark_page_action = menu.addAction(f"{dark_prefix}Dark Page Mode (Night View)")
        dark_page_action.triggered.connect(self.toggle_dark_page_mode)

        sidebar = getattr(self, "pages_sidebar", None)
        sb_prefix = "✅ " if (sidebar is not None and sidebar.isVisible()) else "⬜ "
        sidebar_action = menu.addAction(f"{sb_prefix}Pages Sidebar")
        sidebar_action.triggered.connect(self.toggle_pages_sidebar)

        if self.has_interactive_form_fields():
            menu.addSeparator()
            f_prefix = "✅ " if getattr(self, "show_form_highlights", True) else "⬜ "
            form_hl_action = menu.addAction(f"{f_prefix}Highlight Form Fields")
            form_hl_action.triggered.connect(self.toggle_form_highlights)

        anchor = getattr(self, "btn_view_menu", None)
        if anchor is not None:
            pos = anchor.mapToGlobal(anchor.rect().bottomLeft())
            menu.exec(pos)
        else:
            menu.exec()
