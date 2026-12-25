import os
import sys
import tempfile
import unittest
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

import _env_isolation

_env_isolation.configure_isolated_qsettings()

import pymupdf as fitz
from PyQt6.QtCore import QMimeData, QPointF, QUrl, Qt
from PyQt6.QtGui import QCloseEvent, QColor, QImage, QPixmap
from PyQt6.QtWidgets import QApplication, QDialog, QFileDialog, QInputDialog, QMessageBox

import updater
from editor.export_dialog import ExportFinalDialog, format_file_size
from editor.pixmap_items import MovablePixmapItem
from editor.text_highlight_items import MovableTextItem
from editor.welcome_widget import clear_recent_files, load_recent_files, record_recent_file
from editor.window import PDFEditor


def _make_pdf_bytes(text: str = "Hello Base", *, pages: int = 1, width: float = 595.0, height: float = 842.0) -> bytes:
    doc = fitz.open()
    for i in range(pages):
        p = doc.new_page(width=width, height=height)
        p.insert_text((50, 80), f"{text} p{i + 1}", fontsize=14)
    raw = doc.tobytes(garbage=4, deflate=True)
    doc.close()
    return raw


class ExportAndUXBaseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = _env_isolation.get_shared_qapp()

    def setUp(self):
        _env_isolation.reset_isolated_qsettings()
        self.tmpdir = tempfile.TemporaryDirectory(prefix="mpe_ux_case_")
        self.editor = PDFEditor(skip_first_run=True)
        self.editor.showNormal()
        self.editor.resize(1280, 900)
        QApplication.processEvents()

    def tearDown(self):
        try:
            _env_isolation.destroy_qt_widget(self.editor)
            _env_isolation.reset_isolated_qsettings()
        finally:
            self.tmpdir.cleanup()

    def _write_file(self, name: str, data: bytes) -> str:
        path = os.path.join(self.tmpdir.name, name)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def _write_png(self, name: str, w: int = 120, h: int = 80, *, noisy: bool = False) -> str:
        path = os.path.join(self.tmpdir.name, name)
        if noisy:
            raw = os.urandom(w * h * 3)
            img = QImage(raw, w, h, w * 3, QImage.Format.Format_RGB888).copy()
        else:
            img = QImage(w, h, QImage.Format.Format_ARGB32)
            img.fill(QColor(30, 110, 210, 255))
        self.assertTrue(img.save(path, "PNG"))
        return path


class TestCleanExportAndFontSubsetting(ExportAndUXBaseTest):
    def test_format_file_size(self):
        self.assertEqual(format_file_size(512), "512 B")
        self.assertEqual(format_file_size(2048), "2.0 KB")
        self.assertEqual(format_file_size(2 * 1024 * 1024), "2.00 MB")

    def test_clean_flat_export_removes_editor_attachments_keeps_foreign_and_subsets_fonts(self):
        # Build a rich PDF containing a link, an AcroForm field, metadata, and a foreign ZUGFeRD attachment
        src = fitz.open()
        p = src.new_page(width=595, height=842)
        p.insert_text((50, 70), "Invoice #2026-01", fontsize=14)
        p.insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(50, 90, 200, 110), "uri": "https://example.org"})
        w = fitz.Widget()
        w.field_type = fitz.PDF_WIDGET_TYPE_TEXT
        w.field_name = "customer"
        w.rect = fitz.Rect(50, 130, 220, 155)
        w.field_value = "Acme Corp"
        p.add_widget(w)
        src.set_metadata({"author": "Internal Author", "title": "Confidential Draft", "creator": "UnitTest"})
        src.embfile_add("zugferd_xml", b"<Invoice/>", filename="factur-x.xml")
        in_path = self._write_file("invoice.pdf", src.tobytes(garbage=4, deflate=True))
        src.close()

        self.assertTrue(self.editor.open_pdf_file(in_path))
        txt = MovableTextItem("Genehmigt €1.250,00 — ÄÖÜß", font_size=16, font_family="Arial")
        txt.setPos(80, 240)
        self.editor.scene.addItem(txt)

        # 1. Editable save (default) keeps original_pdf & editor_state
        editable_path = os.path.join(self.tmpdir.name, "editable.pdf")
        self.assertTrue(self.editor.save_pdf_to_path(editable_path))
        with fitz.open(editable_path) as ed_doc:
            self.assertIn("original_pdf", ed_doc.embfile_names())
            self.assertIn("editor_state", ed_doc.embfile_names())
            self.assertIn("zugferd_xml", ed_doc.embfile_names())

        # 2. Clean flat export with metadata scrub & font subsetting (even when re-opening editable.pdf!)
        self.assertTrue(self.editor.open_pdf_file(editable_path))
        unsubset_path = os.path.join(self.tmpdir.name, "flat_unsubset.pdf")
        flat_path = os.path.join(self.tmpdir.name, "flat_clean.pdf")

        self.assertTrue(
            self.editor.save_pdf_to_path(unsubset_path, flatten=True, scrub_metadata=False, subset_fonts=False)
        )
        self.assertTrue(
            self.editor.save_pdf_to_path(flat_path, flatten=True, scrub_metadata=True, subset_fonts=True)
        )

        # Font subsetting must dramatically shrink the embedded TrueType font size
        self.assertLess(os.path.getsize(flat_path), os.path.getsize(unsubset_path) * 0.5)

        with fitz.open(flat_path) as out_doc:
            embs = set(out_doc.embfile_names())
            self.assertNotIn("original_pdf", embs)
            self.assertNotIn("editor_state", embs)
            self.assertIn("zugferd_xml", embs)
            self.assertEqual(out_doc.metadata.get("author", ""), "")
            self.assertEqual(out_doc.metadata.get("title", ""), "")
            extracted = out_doc[0].get_text().replace("\xa0", " ")
            self.assertIn("Genehmigt €1.250,00 — ÄÖÜß", extracted)
            self.assertTrue(out_doc[0].search_for("Genehmigt"))
            self.assertEqual(len(out_doc[0].get_links()), 1)
            widgets = list(out_doc[0].widgets())
            self.assertEqual(len(widgets), 1)
            self.assertEqual(widgets[0].field_value, "Acme Corp")

    def test_clean_export_image_compression_works_without_pil(self):
        img_path = self._write_png("huge_scan.png", 1200, 900, noisy=True)
        self.assertTrue(self.editor.create_pdf_from_images([img_path], prompt_if_dirty=False))

        raw_flat = os.path.join(self.tmpdir.name, "raw_flat.pdf")
        comp_flat = os.path.join(self.tmpdir.name, "comp_flat.pdf")
        with mock.patch.dict(sys.modules, {"PIL": None}):
            self.assertTrue(self.editor.save_pdf_to_path(raw_flat, flatten=True, compress_images=None))
            self.assertTrue(
                self.editor.save_pdf_to_path(
                    comp_flat,
                    flatten=True,
                    compress_images={"dpi_threshold": 130, "dpi_target": 110, "quality": 65},
                )
            )
        self.assertLess(os.path.getsize(comp_flat), os.path.getsize(raw_flat) * 0.4)

    def test_export_final_dialog_and_flow_do_not_clobber_last_saved_path(self):
        in_path = self._write_file("contract.pdf", _make_pdf_bytes())
        self.assertTrue(self.editor.open_pdf_file(in_path))
        self.editor.save_to_history()
        self.assertTrue(self.editor.is_dirty)

        out_path = os.path.join(self.tmpdir.name, "contract_final.pdf")

        def _fake_exec(dlg_self):
            dlg_self.chk_scrub_metadata.setChecked(True)
            return QDialog.DialogCode.Accepted

        with mock.patch.object(ExportFinalDialog, "exec", _fake_exec), \
             mock.patch.object(QFileDialog, "getSaveFileName", return_value=(out_path, "")), \
             mock.patch.object(QMessageBox, "information") as mock_info:
            self.assertTrue(self.editor.export_final_pdf())
            mock_info.assert_called_once()

        self.assertTrue(os.path.isfile(out_path))
        self.assertFalse(self.editor.is_dirty)
        self.assertIsNone(self.editor.last_saved_path)
        with fitz.open(out_path) as d:
            self.assertEqual(d.embfile_names(), [])


class TestDirtyStateSaveAsAndSession(ExportAndUXBaseTest):
    def test_dirty_state_window_title_undo_redo_and_save_vs_save_as(self):
        self.assertEqual(self.editor.windowTitle(), "Minimal PDF Editor")
        in_path = self._write_file("report.pdf", _make_pdf_bytes())
        self.assertTrue(self.editor.open_pdf_file(in_path))
        self.assertFalse(self.editor.is_dirty)
        self.assertEqual(self.editor.current_file_path, os.path.abspath(in_path))
        self.assertEqual(self.editor.windowTitle(), "report.pdf — Minimal PDF Editor")

        # Mutate -> dirty with '*'
        self.editor.save_to_history()
        txt = MovableTextItem("Change 1")
        txt.setPos(50, 50)
        self.editor.scene.addItem(txt)
        self.assertTrue(self.editor.is_dirty)
        self.assertTrue(self.editor.windowTitle().startswith("*report.pdf"))

        # Undo back to original clean revision clears dirty flag
        self.editor.undo()
        self.assertFalse(self.editor.is_dirty)
        self.assertFalse(self.editor.windowTitle().startswith("*"))

        # Redo restores dirty flag
        self.editor.redo()
        self.assertTrue(self.editor.is_dirty)

        # First Ctrl+S opens Save dialog (protects original!)
        saved_v1 = os.path.join(self.tmpdir.name, "report_saved.pdf")
        with mock.patch.object(QFileDialog, "getSaveFileName", return_value=(saved_v1, "")) as mock_dlg:
            self.assertTrue(self.editor.save_pdf())
            mock_dlg.assert_called_once()
        self.assertFalse(self.editor.is_dirty)
        self.assertEqual(self.editor.last_saved_path, os.path.abspath(saved_v1))

        # Second Ctrl+S after another edit writes directly to last_saved_path WITHOUT opening dialog
        self.editor.save_to_history()
        txt2 = MovableTextItem("Change 2")
        txt2.setPos(80, 120)
        self.editor.scene.addItem(txt2)
        self.assertTrue(self.editor.is_dirty)
        with mock.patch.object(QFileDialog, "getSaveFileName") as mock_dlg2:
            self.assertTrue(self.editor.save_pdf())
            mock_dlg2.assert_not_called()
        self.assertFalse(self.editor.is_dirty)

        # Ctrl+Shift+S (save_pdf_as) ALWAYS opens Save dialog
        saved_v2 = os.path.join(self.tmpdir.name, "report_copy.pdf")
        with mock.patch.object(QFileDialog, "getSaveFileName", return_value=(saved_v2, "")) as mock_dlg3:
            self.assertTrue(self.editor.save_pdf_as())
            mock_dlg3.assert_called_once()
        self.assertEqual(self.editor.last_saved_path, os.path.abspath(saved_v2))

    def test_close_event_prompts_only_when_visible_and_dirty(self):
        in_path = self._write_file("guard.pdf", _make_pdf_bytes())
        self.assertTrue(self.editor.open_pdf_file(in_path))
        self.editor.show()
        QApplication.processEvents()
        self.editor.save_to_history()
        self.assertTrue(self.editor.is_dirty)

        # Cancel keeps window open
        ev_cancel = QCloseEvent()
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Cancel):
            self.editor.closeEvent(ev_cancel)
        self.assertFalse(ev_cancel.isAccepted())
        self.assertIsNotNone(self.editor.doc)

        # Discard accepts close
        ev_discard = QCloseEvent()
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Discard):
            self.editor.closeEvent(ev_discard)
        self.assertTrue(ev_discard.isAccepted())

    def test_session_store_preserves_dirty_state_and_last_saved_path(self):
        in_path = self._write_file("sess.pdf", _make_pdf_bytes())
        self.assertTrue(self.editor.open_pdf_file(in_path))
        saved_path = os.path.join(self.tmpdir.name, "sess_saved.pdf")
        self.editor.last_saved_path = saved_path
        self.editor.save_to_history()
        self.assertTrue(self.editor.is_dirty)

        sess_dir = os.path.join(self.tmpdir.name, "session")
        updater.capture_editor_session(self.editor, sess_dir)

        ed2 = PDFEditor(skip_first_run=True)
        try:
            self.assertTrue(updater.restore_editor_session(ed2, sess_dir))
            self.assertTrue(ed2.is_dirty)
            self.assertEqual(ed2.last_saved_path, saved_path)
            self.assertEqual(ed2.current_file_path, os.path.abspath(in_path))
            self.assertTrue(ed2.windowTitle().startswith("*sess.pdf"))
        finally:
            _env_isolation.destroy_qt_widget(ed2)


class TestWelcomeDragDropClipboardAndToolUX(ExportAndUXBaseTest):
    def test_welcome_overlay_recent_files_and_new_blank_pdf(self):
        self.assertTrue(self.editor.welcome_overlay.isVisible())

        # add_blank_page works even with no document open
        self.editor.add_blank_page()
        self.assertIsNotNone(self.editor.doc)
        self.assertEqual(len(self.editor.doc), 1)
        self.assertFalse(self.editor.welcome_overlay.isVisible())

        # Recent files persistence & dedup
        p1 = self._write_file("one.pdf", _make_pdf_bytes("One"))
        p2 = self._write_file("two.pdf", _make_pdf_bytes("Two"))
        self.assertTrue(self.editor.open_pdf_file(p1))
        self.assertTrue(self.editor.open_pdf_file(p2))
        self.assertTrue(self.editor.open_pdf_file(p1))
        recents = load_recent_files(self.editor.settings)
        self.assertEqual(recents, [os.path.abspath(p1), os.path.abspath(p2)])

        record_recent_file(self.editor.settings, os.path.join(self.tmpdir.name, "missing.pdf"))
        self.assertEqual(load_recent_files(self.editor.settings, existing_only=True), [os.path.abspath(p1), os.path.abspath(p2)])
        clear_recent_files(self.editor.settings)
        self.assertEqual(load_recent_files(self.editor.settings), [])

    def test_drag_and_drop_pdfs_and_images(self):
        p1 = self._write_file("drop1.pdf", _make_pdf_bytes("Drop1", pages=1))
        p2 = self._write_file("drop2.pdf", _make_pdf_bytes("Drop2", pages=2))
        img = self._write_png("sticker.png", 100, 60)

        # Dropping 2 PDFs on empty editor opens first and appends second
        mime_pdfs = QMimeData()
        mime_pdfs.setUrls([QUrl.fromLocalFile(p1), QUrl.fromLocalFile(p2)])
        self.assertTrue(self.editor._can_accept_drop(mime_pdfs))
        self.assertTrue(self.editor._handle_drop_mime(mime_pdfs))
        self.assertEqual(len(self.editor.doc), 3)

        # Dropping an image onto an open PDF inserts a MovablePixmapItem at drop location
        mime_img = QMimeData()
        mime_img.setUrls([QUrl.fromLocalFile(img)])
        self.assertTrue(self.editor._handle_drop_mime(mime_img, scene_pos=QPointF(200.0, 250.0)))
        imgs = [it for it in self.editor.scene.items() if isinstance(it, MovablePixmapItem) and it.type_str == "image"]
        self.assertEqual(len(imgs), 1)
        self.assertAlmostEqual(imgs[0].sceneBoundingRect().center().x(), 200.0, delta=2.0)

    def test_tool_active_state_sticky_mode_color_text_zoom_and_clipboard(self):
        self.assertTrue(self.editor.new_blank_pdf(prompt_if_dirty=False))

        # Active tool indicator & re-click toggle off
        self.editor.add_check()
        self.assertEqual(self.editor.current_tool, "check")
        self.assertTrue(self.editor.btn_check.isChecked())
        self.editor.add_check()
        self.assertIsNone(self.editor.current_tool)
        self.assertFalse(self.editor.btn_check.isChecked())

        # Color swatch & mark_color applied to newly placed text
        red = QColor(200, 20, 30)
        with mock.patch("editor.tools_mixin.QColorDialog.getColor", return_value=red):
            self.editor.set_mark_color()
        self.assertFalse(self.editor.btn_color.icon().isNull())

        self.editor.add_text()
        self.assertEqual(self.editor.ghost_item.defaultTextColor(), red)
        with mock.patch.object(QInputDialog, "getMultiLineText", return_value=("Colored Note", True)):
            self.editor.apply_tool(QPointF(100.0, 120.0))
        texts = [it for it in self.editor.scene.items() if isinstance(it, MovableTextItem)]
        self.assertEqual(len(texts), 1)
        self.assertEqual(texts[0].defaultTextColor(), red)
        self.assertIsNone(self.editor.current_tool)  # default non-sticky clears tool

        # Sticky tool mode keeps tool active after placement
        self.editor.toggle_sticky_tool_mode()
        self.assertTrue(self.editor.sticky_tool_mode)
        self.editor.add_check()
        self.editor.apply_tool(QPointF(150.0, 180.0))
        self.assertEqual(self.editor.current_tool, "check")
        self.assertTrue(self.editor.btn_check.isChecked())
        self.editor.cancel_active_tool()

        # Zoom ergonomics: Fit Width, Fit Page, and live percentage text
        self.editor.fit_width()
        self.assertTrue(self.editor.btn_zoom_reset.text().endswith("%"))
        self.editor.fit_page()
        self.assertTrue(self.editor.btn_zoom_reset.text().endswith("%"))
        self.editor.reset_zoom()
        self.assertEqual(self.editor.btn_zoom_reset.text(), "100%")

        # Clipboard paste (image & text)
        cb = QApplication.clipboard()
        pm = QPixmap(80, 40)
        pm.fill(QColor(0, 150, 80))
        cb.setPixmap(pm)
        self.editor.paste_from_clipboard()
        pasted_imgs = [it for it in self.editor.scene.items() if isinstance(it, MovablePixmapItem) and it.type_str == "image"]
        self.assertEqual(len(pasted_imgs), 1)

        cb.setText("Pasted Clipboard Text")
        self.editor.paste_from_clipboard()
        all_texts = [it.toPlainText() for it in self.editor.scene.items() if isinstance(it, MovableTextItem)]
        self.assertIn("Pasted Clipboard Text", all_texts)


if __name__ == "__main__":
    unittest.main()
