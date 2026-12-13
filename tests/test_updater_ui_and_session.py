import json
import os
import sys
import tempfile
import unittest
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from updater_test_helpers import (
    _LocalTestServer,
    _create_sample_pdf_bytes,
    _env_isolation,
    _get_qapp,
    _process_events_until,
    app_main,
    updater,
)

import pymupdf as fitz
from PyQt6.QtCore import QRectF
from PyQt6.QtGui import QColor, QImage, QPixmap


class _WidgetCleanupMixin:
    def setUp(self):
        _get_qapp()
        _env_isolation.reset_isolated_qsettings()
        self.addCleanup(_env_isolation.reset_isolated_qsettings)

    def _track_widget(self, widget):
        self.addCleanup(_env_isolation.destroy_qt_widget, widget)
        return widget


class TestUpdateCheckDialogUI(_WidgetCleanupMixin, unittest.TestCase):

    def test_dialog_update_available_windows_frozen(self):
        payload = json.dumps(
            {
                "tag_name": "V2.6.0",
                "name": "V2.6.0",
                "html_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/tag/V2.6.0",
                "body": "Bug fixes and updater",
                "assets": [
                    {
                        "name": "Minimal_PDF_Editor.exe",
                        "browser_download_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V2.6.0/Minimal_PDF_Editor.exe",
                        "size": 65000000,
                        "digest": "sha256:" + ("c" * 64),
                    }
                ],
            }
        ).encode("utf-8")

        with _LocalTestServer({"/latest": (200, {}, payload)}) as srv:
            dlg = self._track_widget(
                updater.UpdateCheckDialog(
                    None,
                    current_version="V2.5.0",
                    build_number=61,
                    platform_system="Windows",
                    is_frozen=True,
                    api_url=f"{srv.base_url}/latest",
                    allow_insecure_local=True,
                )
            )
            self.assertTrue(_process_events_until(lambda: dlg.release_info is not None))
            self.assertIn("V2.5.0", dlg.lbl_current_val.text())
            self.assertEqual(dlg.lbl_latest_val.text(), "V2.6.0")
            self.assertFalse(dlg.btn_update.isHidden())
            self.assertTrue(dlg.btn_update.isEnabled())

            # Test Show on GitHub button opens release page
            with mock.patch.object(updater, "open_url_in_browser") as mock_open:
                dlg.btn_github.click()
                mock_open.assert_called_once_with(
                    "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/tag/V2.6.0"
                )

            # Clicking Update sets update_requested=True
            dlg.btn_update.click()
            self.assertTrue(dlg.update_requested)
            dlg.close()

    def test_dialog_windows_non_frozen_disables_update_button(self):
        payload = json.dumps(
            {
                "tag_name": "V2.6.0",
                "html_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/tag/V2.6.0",
                "assets": [
                    {
                        "name": "Minimal_PDF_Editor.exe",
                        "browser_download_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V2.6.0/Minimal_PDF_Editor.exe",
                        "size": 65000000,
                        "digest": "sha256:" + ("c" * 64),
                    }
                ],
            }
        ).encode("utf-8")

        with _LocalTestServer({"/latest": (200, {}, payload)}) as srv:
            dlg = self._track_widget(
                updater.UpdateCheckDialog(
                    None,
                    current_version="V2.5.0",
                    build_number=61,
                    platform_system="Windows",
                    is_frozen=False,
                    api_url=f"{srv.base_url}/latest",
                    allow_insecure_local=True,
                )
            )
            self.assertTrue(_process_events_until(lambda: dlg.release_info is not None))
            self.assertFalse(dlg.btn_update.isHidden())
            self.assertFalse(dlg.btn_update.isEnabled())
            dlg.close()

    def test_dialog_linux_hides_update_button(self):
        payload = json.dumps(
            {
                "tag_name": "V2.6.0",
                "html_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/tag/V2.6.0",
                "assets": [
                    {
                        "name": "Minimal_PDF_Editor.exe",
                        "browser_download_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V2.6.0/Minimal_PDF_Editor.exe",
                        "digest": "sha256:" + ("c" * 64),
                    }
                ],
            }
        ).encode("utf-8")

        with _LocalTestServer({"/latest": (200, {}, payload)}) as srv:
            dlg = self._track_widget(
                updater.UpdateCheckDialog(
                    None,
                    current_version="V2.5.0",
                    build_number=61,
                    platform_system="Linux",
                    is_frozen=True,
                    api_url=f"{srv.base_url}/latest",
                    allow_insecure_local=True,
                )
            )
            self.assertTrue(_process_events_until(lambda: dlg.release_info is not None))
            self.assertTrue(dlg.btn_update.isHidden())
            dlg.close()

    def test_dialog_up_to_date_and_error(self):
        payload = json.dumps(
            {
                "tag_name": "V2.5.0",
                "html_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/tag/V2.5.0",
                "assets": [],
            }
        ).encode("utf-8")

        with _LocalTestServer({"/latest": (200, {}, payload), "/fail": (500, {}, b"err")}) as srv:
            dlg = self._track_widget(
                updater.UpdateCheckDialog(
                    None,
                    current_version="V2.5.0",
                    build_number=61,
                    platform_system="Windows",
                    is_frozen=True,
                    api_url=f"{srv.base_url}/latest",
                    allow_insecure_local=True,
                )
            )
            self.assertTrue(_process_events_until(lambda: dlg.release_info is not None))
            self.assertTrue(dlg.btn_update.isHidden())
            dlg.btn_ok.click()
            self.assertFalse(dlg.update_requested)
            dlg.close()

            dlg_err = self._track_widget(
                updater.UpdateCheckDialog(
                    None,
                    current_version="V2.5.0",
                    build_number=61,
                    platform_system="Windows",
                    is_frozen=True,
                    api_url=f"{srv.base_url}/fail",
                    allow_insecure_local=True,
                )
            )
            self.assertTrue(_process_events_until(lambda: dlg_err.lbl_latest_val.text() == "Unavailable"))
            self.assertTrue(dlg_err.btn_update.isHidden())
            with mock.patch.object(updater, "open_url_in_browser") as mock_open:
                dlg_err.btn_github.click()
                mock_open.assert_called_once_with(updater.GITHUB_REPO_URL)
            dlg_err.close()


class TestSessionCaptureAndRestore(_WidgetCleanupMixin, unittest.TestCase):
    def test_full_pdf_editing_state_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf_path = os.path.join(tmp, "contract_draft.pdf")
            with open(pdf_path, "wb") as f:
                f.write(_create_sample_pdf_bytes())

            ed1 = self._track_widget(app_main.PDFEditor(skip_first_run=True))
            ed1.open_pdf_file(pdf_path)
            ed1.session_save_dir = tmp

            # 1. Text item with custom styling
            ed1.save_to_history()
            txt = app_main.MovableTextItem(
                "Approved by QA",
                font_size=18,
                letter_spacing=1.5,
                font_family="Arial",
                bold=True,
                italic=True,
                underline=True,
            )
            txt.setDefaultTextColor(QColor(200, 30, 40))
            txt.setPos(120, 180)
            txt.setScale(1.3)
            txt.setRotation(15.0)
            ed1.scene.addItem(txt)

            # 2. Highlight with comment
            ed1.save_to_history()
            hl = app_main.HighlightItem(QRectF(0, 0, 180, 32), QColor(255, 220, 0))
            hl.setPos(80, 260)
            ed1.scene.addItem(hl)
            hl.set_comment("Check clause 4 carefully")

            # 3. Shape (filled rect)
            ed1.save_to_history()
            rect_item = app_main.MovablePixmapItem(QPixmap(60, 60), item_type="rect")
            rect_item.color = QColor(10, 120, 210)
            rect_item.filled = True
            rect_item.border_width = 4
            rect_item.redraw()
            rect_item.setScaleXY(1.5, 0.8)
            rect_item.setPos(220, 340)
            ed1.scene.addItem(rect_item)

            # 4. Brush drawing
            ed1.save_to_history()
            brush = app_main.MovablePixmapItem(QPixmap(), item_type="brush")
            brush.color = QColor(0, 160, 80)
            brush.border_width = 5
            brush.drawing_points = [(10.0, 10.0), (50.0, 40.0), (140.0, 95.0)]
            brush.redraw()
            brush.setPos(300, 420)
            ed1.scene.addItem(brush)

            # 5. Embedded image item
            img = QImage(24, 16, QImage.Format.Format_ARGB32)
            img.fill(QColor(255, 0, 128))
            img_item = app_main.MovablePixmapItem(QPixmap.fromImage(img), item_type="image")
            img_item.setPos(400, 500)
            ed1.scene.addItem(img_item)

            # 6. Modify PDF pages in memory (add a blank 3rd page)
            ed1.save_to_history()
            temp_doc = fitz.open("pdf", ed1.original_pdf_bytes)
            temp_doc.new_page(pno=2, width=595, height=842)
            ed1.original_pdf_bytes = temp_doc.tobytes()
            temp_doc.close()
            ed1.doc = fitz.open("pdf", ed1.original_pdf_bytes)
            saved_state_json = ed1.get_state()
            ed1.load_pdf()
            ed1.restore_state(saved_state_json)

            # Create 1 redo entry too
            ed1.save_to_history()
            extra_txt = app_main.MovableTextItem("Temporary")
            extra_txt.setPos(50, 50)
            ed1.scene.addItem(extra_txt)
            ed1.undo()  # moves "Temporary" to redo_stack

            # Configure toolbar & search state
            ed1.view_zoom = 1.44
            ed1.apply_zoom()
            ed1.mark_color = QColor(12, 34, 56)
            ed1.highlight_color = QColor(100, 200, 50)
            ed1.shape_filled = True
            ed1.shape_border_width = 5.5
            ed1.last_scales["text"] = 1.35
            ed1.search_input.setText("Invoice")
            _process_events_until(lambda: len(ed1.search_matches) >= 1, timeout=2.0)

            orig_undo_len = len(ed1.undo_stack)
            orig_redo_len = len(ed1.redo_stack)
            self.assertGreaterEqual(orig_undo_len, 4)
            self.assertEqual(orig_redo_len, 1)

            session_dir = os.path.join(tmp, "session")
            updater.capture_editor_session(ed1, session_dir)

            # Deduplicated PDF blobs: only 2 distinct PDFs (2-page original + 3-page modified)
            pdf_blobs = os.listdir(os.path.join(session_dir, "pdfs"))
            self.assertEqual(len(pdf_blobs), 2)

            # Restore into a completely fresh PDFEditor instance
            ed2 = self._track_widget(app_main.PDFEditor(skip_first_run=True))
            self.assertTrue(updater.restore_editor_session(ed2, session_dir))

            self.assertIsNotNone(ed2.doc)
            self.assertEqual(len(ed2.doc), 3)
            self.assertEqual(ed2.original_filename, "contract_draft")
            self.assertEqual(ed2.current_pdf_dir, tmp)
            self.assertEqual(ed2.session_save_dir, tmp)
            self.assertAlmostEqual(ed2.view_zoom, 1.44, places=3)
            self.assertEqual(ed2.mark_color.getRgb()[:3], (12, 34, 56))
            self.assertEqual(ed2.highlight_color.getRgb()[:3], (100, 200, 50))
            self.assertTrue(ed2.shape_filled)
            self.assertAlmostEqual(ed2.shape_border_width, 5.5, places=2)
            self.assertAlmostEqual(ed2.last_scales["text"], 1.35, places=2)
            self.assertEqual(ed2.search_input.text(), "Invoice")
            self.assertGreaterEqual(len(ed2.search_matches), 1)
            self.assertEqual(len(ed2.undo_stack), orig_undo_len)
            self.assertEqual(len(ed2.redo_stack), orig_redo_len)

            # Verify every item restored accurately
            restored_texts = [i for i in ed2.scene.items() if isinstance(i, app_main.MovableTextItem)]
            self.assertEqual(len(restored_texts), 1)
            rt = restored_texts[0]
            self.assertEqual(rt.toPlainText(), "Approved by QA")
            self.assertEqual(rt.font_family, "Arial")
            self.assertTrue(rt.font_bold)
            self.assertTrue(rt.font_italic)
            self.assertTrue(rt.font_underline)
            self.assertAlmostEqual(rt.letter_spacing, 1.5, places=2)
            self.assertAlmostEqual(rt.rotation(), 15.0, places=2)

            restored_hls = [i for i in ed2.scene.items() if isinstance(i, app_main.HighlightItem)]
            self.assertEqual(len(restored_hls), 1)
            self.assertEqual(restored_hls[0].comment_text, "Check clause 4 carefully")
            self.assertIsNotNone(restored_hls[0].comment_box)

            restored_brushes = [
                i
                for i in ed2.scene.items()
                if isinstance(i, app_main.MovablePixmapItem) and i.type_str == "brush"
            ]
            self.assertEqual(len(restored_brushes), 1)
            self.assertEqual(len(restored_brushes[0].drawing_points), 3)
            self.assertGreater(restored_brushes[0].boundingRect().width(), 130)

            restored_imgs = [
                i
                for i in ed2.scene.items()
                if isinstance(i, app_main.MovablePixmapItem) and i.type_str == "image"
            ]
            self.assertEqual(len(restored_imgs), 1)
            self.assertEqual(restored_imgs[0].pixmap().width(), 24)
            self.assertEqual(restored_imgs[0].pixmap().height(), 16)

            # Verify Redo still works after restoration!
            ed2.redo()
            restored_texts_after_redo = [
                i for i in ed2.scene.items() if isinstance(i, app_main.MovableTextItem)
            ]
            self.assertEqual(len(restored_texts_after_redo), 2)

            ed1.close()
            ed2.close()

    def test_empty_editor_session_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            ed1 = self._track_widget(app_main.PDFEditor(skip_first_run=True))
            ed1.view_zoom = 1.25
            ed1.apply_zoom()
            ed1.shape_filled = True

            session_dir = os.path.join(tmp, "empty_session")
            updater.capture_editor_session(ed1, session_dir)

            ed2 = self._track_widget(app_main.PDFEditor(skip_first_run=True))
            self.assertTrue(updater.restore_editor_session(ed2, session_dir))
            self.assertIsNone(ed2.doc)
            self.assertAlmostEqual(ed2.view_zoom, 1.25, places=3)
            self.assertTrue(ed2.shape_filled)

            ed1.close()
            ed2.close()


if __name__ == "__main__":
    unittest.main()
