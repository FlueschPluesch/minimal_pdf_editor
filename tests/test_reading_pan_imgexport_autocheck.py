import os
import sys
import tempfile
import time
import unittest
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

import _env_isolation

_env_isolation.configure_isolated_qsettings()

import pymupdf as fitz
from PyQt6.QtCore import QEvent, QPointF, QRectF, Qt
from PyQt6.QtGui import QColor, QFocusEvent, QImage, QKeyEvent, QMouseEvent
from PyQt6.QtWidgets import QApplication, QDialog, QMessageBox

import updater
from editor.constants import PDF_ZOOM
from editor.image_export_dialog import ExportPagesImagesDialog, export_pages_as_images
from editor.redaction_item import RedactionItem
from editor.text_highlight_items import MovableTextItem
from editor.window import PDFEditor


def _make_multipage_pdf(pages: int = 2) -> bytes:
    doc = fitz.open()
    for i in range(pages):
        p = doc.new_page(width=595, height=842)
        p.insert_text((60, 100), f"Sample Page {i + 1}", fontsize=18)
    raw = doc.tobytes(garbage=4, deflate=True)
    doc.close()
    return raw


class Batch5BaseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = _env_isolation.get_shared_qapp()

    def setUp(self):
        _env_isolation.reset_isolated_qsettings()
        self.tmpdir = tempfile.TemporaryDirectory(prefix="mpe_b5_case_")
        self.editor = PDFEditor(skip_first_run=True)
        self.editor.showNormal()
        self.editor.resize(900, 650)
        self.editor.show()
        QApplication.processEvents()

    def tearDown(self):
        try:
            _env_isolation.destroy_qt_widget(self.editor)
            _env_isolation.reset_isolated_qsettings()
        finally:
            self.tmpdir.cleanup()

    def _write_pdf(self, name: str, pages: int = 2) -> str:
        path = os.path.join(self.tmpdir.name, name)
        with open(path, "wb") as f:
            f.write(_make_multipage_pdf(pages=pages))
        return path


class TestHandPanningReadingAndDarkPageMode(Batch5BaseTest):
    def test_hand_panning_with_space_and_middle_mouse_drag(self):
        in_path = self._write_pdf("pan.pdf", pages=3)
        self.assertTrue(self.editor.open_pdf_file(in_path))
        self.editor.view_zoom = 1.5
        self.editor.apply_zoom()
        QApplication.processEvents()

        vbar = self.editor.view.verticalScrollBar()
        vbar.setValue(200)
        start_val = vbar.value()
        self.assertGreater(start_val, 0)

        # 1. Middle-button drag upwards scrolls content down (increases scrollbar value)
        ev_down = QMouseEvent(
            QEvent.Type.MouseButtonPress,
            QPointF(200, 200),
            QPointF(200, 200),
            Qt.MouseButton.MiddleButton,
            Qt.MouseButton.MiddleButton,
            Qt.KeyboardModifier.NoModifier,
        )
        ev_move = QMouseEvent(
            QEvent.Type.MouseMove,
            QPointF(200, 120),
            QPointF(200, 120),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.MiddleButton,
            Qt.KeyboardModifier.NoModifier,
        )
        ev_up = QMouseEvent(
            QEvent.Type.MouseButtonRelease,
            QPointF(200, 120),
            QPointF(200, 120),
            Qt.MouseButton.MiddleButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
        self.editor.view.mousePressEvent(ev_down)
        self.assertTrue(self.editor.view._is_panning)
        self.editor.view.mouseMoveEvent(ev_move)
        self.editor.view.mouseReleaseEvent(ev_up)
        self.assertFalse(self.editor.view._is_panning)
        self.assertGreater(vbar.value(), start_val)

        # 2. Space + Left-drag pans and focusOut cleans up cleanly
        self.editor.view.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier))
        self.assertTrue(self.editor.view._space_pan_held)
        self.editor.view.focusOutEvent(QFocusEvent(QEvent.Type.FocusOut))
        self.assertFalse(self.editor.view._space_pan_held)
        self.assertFalse(self.editor.view._is_panning)

    def test_reading_mode_toggle_esc_and_dark_page_mode_display_only(self):
        in_path = self._write_pdf("read.pdf", pages=2)
        self.assertTrue(self.editor.open_pdf_file(in_path))
        self.editor.toggle_pages_sidebar()
        self.assertTrue(self.editor.pages_sidebar.isVisible())

        # Enter Reading Mode -> hides toolbars & sidebar
        self.editor.toggle_reading_mode()
        self.assertTrue(self.editor.reading_mode)
        self.assertFalse(self.editor.toolbar1.isVisible())
        self.assertFalse(self.editor.toolbar2.isVisible())
        self.assertFalse(self.editor.toolbar3.isVisible())
        self.assertFalse(self.editor.pages_sidebar.isVisible())

        # ESC exits Reading Mode and restores toolbars & sidebar
        self.editor.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier))
        self.assertFalse(self.editor.reading_mode)
        self.assertTrue(self.editor.toolbar1.isVisible())
        self.assertTrue(self.editor.pages_sidebar.isVisible())

        # Dark Page Mode inverts white canvas pages to dark charcoal while ignore_dark_mode stays white
        self.assertFalse(self.editor.dark_page_mode)
        self.editor.toggle_dark_page_mode()
        self.assertTrue(self.editor.dark_page_mode)
        self.assertTrue(self.editor.settings.value("dark_page_mode", False, type=bool))

        dark_pm = self.editor.pdf_bg_items[0].pixmap().toImage()
        c_dark = dark_pm.pixelColor(5, 5)
        self.assertLess(c_dark.red(), 50)
        self.assertLess(c_dark.green(), 50)
        self.assertLess(c_dark.blue(), 50)

        light_pm, _, _, _ = self.editor._render_page_pixmap(self.editor.doc[0], render_scale=1.0, ignore_dark_mode=True)
        c_light = light_pm.toImage().pixelColor(5, 5)
        self.assertGreater(c_light.red(), 240)


class TestImageExportAndAutoUpdateCheck(Batch5BaseTest):
    def test_export_pages_as_png_and_jpeg_without_pil_and_ignores_dark_mode(self):
        in_path = self._write_pdf("img_exp.pdf", pages=2)
        self.assertTrue(self.editor.open_pdf_file(in_path))

        # Turn ON dark page mode to verify exported images still render in normal white light mode!
        self.editor.toggle_dark_page_mode()
        self.assertTrue(self.editor.dark_page_mode)

        txt = MovableTextItem("EXPORTED_NOTE", font_size=18)
        txt.setPos(80 * PDF_ZOOM, 200 * PDF_ZOOM)
        self.editor.scene.addItem(txt)

        red = RedactionItem(QRectF(0, 0, 120, 40))
        red.setPos(80 * PDF_ZOOM, 300 * PDF_ZOOM)
        self.editor.scene.addItem(red)

        out_dir_png = os.path.join(self.tmpdir.name, "png_out")
        out_dir_jpg = os.path.join(self.tmpdir.name, "jpg_out")

        with mock.patch.dict(sys.modules, {"PIL": None}):
            pngs = export_pages_as_images(self.editor, out_dir_png, page_indices=[0, 1], dpi=150, fmt="PNG")
            jpgs = export_pages_as_images(self.editor, out_dir_jpg, page_indices=[0], dpi=150, fmt="JPEG", jpeg_quality=85)

        self.assertEqual(len(pngs), 2)
        self.assertEqual(len(jpgs), 1)
        self.assertTrue(pngs[0].endswith(".png") and os.path.isfile(pngs[0]))
        self.assertTrue(jpgs[0].endswith(".jpg") and os.path.isfile(jpgs[0]))

        # Page background in exported PNG must be white (NOT inverted by dark page mode), redaction solid black!
        exported = QImage(pngs[0])
        self.assertFalse(exported.isNull())
        bg_c = exported.pixelColor(5, 5)
        self.assertGreater(bg_c.red(), 240)
        self.assertGreater(bg_c.green(), 240)
        self.assertGreater(bg_c.blue(), 240)
        red_c = exported.pixelColor(int(80 * PDF_ZOOM + 50), int(300 * PDF_ZOOM + 20))
        self.assertLess(red_c.red(), 15)
        self.assertLess(red_c.green(), 15)
        self.assertLess(red_c.blue(), 15)

        # Dialog flow test
        def _fake_exec(dlg_self):
            dlg_self.edit_dir.setText(out_dir_png)
            dlg_self.edit_range.setText("1")
            dlg_self._on_export()
            return QDialog.DialogCode.Accepted

        with mock.patch.object(ExportPagesImagesDialog, "exec", _fake_exec), \
             mock.patch.object(QMessageBox, "information") as mock_info:
            self.assertTrue(self.editor.export_pages_images_dialog())
            mock_info.assert_called_once()

    def test_background_startup_update_check_throttle_and_badge(self):
        # Fresh settings -> should allow check; recent timestamp -> throttled for 24h
        now = time.time()
        self.assertTrue(self.editor._should_run_auto_update_check(now))
        self.editor.settings.setValue("last_auto_update_check_ts", now - 3600)
        self.assertFalse(self.editor._should_run_auto_update_check(now))
        self.editor.settings.setValue("last_auto_update_check_ts", now - 25 * 3600)
        self.assertTrue(self.editor._should_run_auto_update_check(now))

        # Toggling off disables startup check
        self.editor.toggle_auto_check_updates()
        self.assertFalse(self.editor.auto_check_updates)
        self.assertFalse(self.editor._should_run_auto_update_check(now))

        # Receiving an available release adds subtle badge and auto-prompts ONCE per release tag
        rel = updater.ReleaseInfo(
            tag_name="V2.9.0",
            release_name="V2.9.0",
            html_url="https://github.com/FlueschPluesch/minimal_pdf_editor/releases/tag/V2.9.0",
            body="Bug fixes and features",
            published_at="",
            windows_asset_name="Minimal_PDF_Editor.exe",
            windows_download_url="https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V2.9.0/Minimal_PDF_Editor.exe",
            windows_asset_size=100,
            windows_asset_sha256="a" * 64,
            is_update_available=True,
            comparison=1,
        )
        with mock.patch.object(self.editor, "check_for_updates") as mock_prompt:
            self.editor._on_background_update_found(rel)
            self.assertIs(self.editor._available_update_info, rel)
            self.assertEqual(self.editor.btn_settings.text(), "⚙️•")
            self.assertIn("V2.9.0", self.editor.btn_settings.toolTip())
            self.assertTrue(self.editor._pending_update_prompt_timer.isActive())
            self.editor._pending_update_prompt_timer.stop()
            self.editor._maybe_prompt_background_update()
            mock_prompt.assert_called_once_with(preloaded_info=rel)
            self.assertEqual(self.editor.settings.value("last_prompted_update_tag", ""), "V2.9.0")

            # Same release tag must NEVER auto-prompt a second time
            self.editor._on_background_update_found(rel)
            self.assertFalse(self.editor._pending_update_prompt_timer.isActive())
            self.editor._maybe_prompt_background_update()
            mock_prompt.assert_called_once()

            # A newer release tag prompts once again
            rel_next = updater.ReleaseInfo(
                tag_name="V3.0.0",
                release_name="V3.0.0",
                html_url="https://github.com/FlueschPluesch/minimal_pdf_editor/releases/tag/V3.0.0",
                body="Major release",
                published_at="",
                windows_asset_name="Minimal_PDF_Editor.exe",
                windows_download_url="https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V3.0.0/Minimal_PDF_Editor.exe",
                windows_asset_size=200,
                windows_asset_sha256="b" * 64,
                is_update_available=True,
                comparison=1,
            )
            self.editor._on_background_update_found(rel_next)
            self.assertTrue(self.editor._pending_update_prompt_timer.isActive())
            self.editor._pending_update_prompt_timer.stop()
            self.editor._maybe_prompt_background_update()
            self.assertEqual(mock_prompt.call_count, 2)
            mock_prompt.assert_called_with(preloaded_info=rel_next)

        # UpdateCheckDialog with preloaded_info skips duplicate network fetch
        preloaded_dlg = updater.UpdateCheckDialog(
            self.editor, current_version="V2.6.1", build_number=90, preloaded_info=rel
        )
        self.assertIsNone(preloaded_dlg.worker)
        self.assertIs(preloaded_dlg.release_info, rel)
        self.assertIn("V2.9.0", preloaded_dlg.lbl_latest_val.text())
        preloaded_dlg.close()

        # Verify actual UpdateCheckWorker signal wiring (finished_ok / finished_error) end-to-end
        self.editor.auto_check_updates = True
        self.editor.settings.setValue("last_auto_update_check_ts", 0.0)
        with mock.patch("updater.fetch_latest_release", return_value=rel):
            self.editor._run_background_update_check()
            worker = self.editor._bg_update_worker
            self.assertIsNotNone(worker)
            worker.wait(5000)
            QApplication.processEvents()
            self.assertIs(self.editor._available_update_info, rel)

        # Network errors are completely silent
        self.editor._on_background_update_failed("offline")

    def test_session_store_preserves_security_modified_and_text_toolbar_state(self):
        self.assertTrue(self.editor.new_blank_pdf())
        self.editor.pdf_security_modified = True
        self.editor.spin_font_size.setValue(24.0)
        self.editor.text_bg_enabled = True
        self.editor.btn_text_bg.setChecked(True)
        self.editor.text_alignment = "center"

        sess_dir = os.path.join(self.tmpdir.name, "sess_roundtrip")
        updater.capture_editor_session(self.editor, sess_dir)

        restored = PDFEditor(skip_first_run=True)
        restored._bypass_unsaved_prompt = True
        try:
            self.assertTrue(updater.restore_editor_session(restored, sess_dir))
            self.assertTrue(restored.pdf_security_modified)
            self.assertAlmostEqual(restored.spin_font_size.value(), 24.0, places=1)
            self.assertTrue(restored.text_bg_enabled)
            self.assertTrue(restored.btn_text_bg.isChecked())
            self.assertEqual(restored.text_alignment, "center")
        finally:
            restored.close()
            restored.deleteLater()
            QApplication.processEvents()


if __name__ == "__main__":
    unittest.main()
