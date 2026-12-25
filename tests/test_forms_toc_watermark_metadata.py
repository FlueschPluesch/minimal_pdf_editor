import json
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
from PyQt6.QtCore import QPointF, QRectF
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import QApplication, QDialog, QInputDialog

from editor.constants import PDF_ZOOM
from editor.export_dialog import ExportFinalDialog
from editor.metadata_dialog import DocumentMetadataDialog
from editor.redaction_item import RedactionItem
from editor.text_highlight_items import HighlightItem
from editor.watermark_dialog import WatermarkAndPageNumbersDialog
from editor.window import PDFEditor


class Batch4BaseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = _env_isolation.get_shared_qapp()

    def setUp(self):
        _env_isolation.reset_isolated_qsettings()
        self.tmpdir = tempfile.TemporaryDirectory(prefix="mpe_b4_case_")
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


class TestInteractiveAcroForms(Batch4BaseTest):
    def test_acroform_detect_fill_undo_redo_and_flatten_export(self):
        doc = fitz.open()
        p = doc.new_page(width=500, height=500)
        w1 = fitz.Widget()
        w1.field_type = fitz.PDF_WIDGET_TYPE_TEXT
        w1.field_name = "full_name"
        w1.rect = fitz.Rect(50, 50, 220, 75)
        w1.field_value = "Initial"
        p.add_widget(w1)

        w2 = fitz.Widget()
        w2.field_type = fitz.PDF_WIDGET_TYPE_CHECKBOX
        w2.field_name = "accept_terms"
        w2.rect = fitz.Rect(50, 100, 72, 122)
        w2.field_value = False
        p.add_widget(w2)

        w3 = fitz.Widget()
        w3.field_type = fitz.PDF_WIDGET_TYPE_COMBOBOX
        w3.field_name = "country"
        w3.rect = fitz.Rect(50, 150, 200, 175)
        w3.choice_values = ["DE", "AT", "CH"]
        w3.field_value = "DE"
        p.add_widget(w3)

        in_path = self._write_file("form.pdf", doc.tobytes(garbage=4, deflate=True))
        doc.close()

        self.assertTrue(self.editor.open_pdf_file(in_path))
        self.assertTrue(self.editor.has_interactive_form_fields())
        self.assertEqual(len(self.editor._pdf_form_fields), 3)
        self.assertEqual(len(self.editor._form_highlight_items), 3)
        # Transient form highlights must never pollute get_state()
        self.assertEqual(json.loads(self.editor.get_state())["items"], [])

        # Toggle highlights off and back on
        self.editor.toggle_form_highlights()
        self.assertEqual(len(self.editor._form_highlight_items), 0)
        self.editor.toggle_form_highlights()
        self.assertEqual(len(self.editor._form_highlight_items), 3)

        # 1. Click text field -> update to "Max Mustermann"
        with mock.patch.object(QInputDialog, "getText", return_value=("Max Mustermann", True)):
            self.assertTrue(self.editor.handle_viewer_click(QPointF(100 * PDF_ZOOM, 62 * PDF_ZOOM)))

        # 2. Click checkbox -> toggles to True
        self.assertTrue(self.editor.handle_viewer_click(QPointF(60 * PDF_ZOOM, 110 * PDF_ZOOM)))

        # 3. Click dropdown -> select "CH"
        with mock.patch.object(QInputDialog, "getItem", return_value=("CH", True)):
            self.assertTrue(self.editor.handle_viewer_click(QPointF(100 * PDF_ZOOM, 162 * PDF_ZOOM)))

        vals = {f["field_name"]: f["field_value"] for f in self.editor._pdf_form_fields}
        self.assertEqual(vals["full_name"], "Max Mustermann")
        self.assertEqual(vals["country"], "CH")
        self.assertNotEqual(str(vals["accept_terms"]).lower(), "off")

        # Undo restores dropdown to "DE", Redo restores "CH"
        self.editor.undo()
        vals_undo = {f["field_name"]: f["field_value"] for f in self.editor._pdf_form_fields}
        self.assertEqual(vals_undo["country"], "DE")
        self.editor.redo()
        vals_redo = {f["field_name"]: f["field_value"] for f in self.editor._pdf_form_fields}
        self.assertEqual(vals_redo["country"], "CH")

        # ExportFinalDialog enables chk_flatten_forms when has_forms=True
        dlg = ExportFinalDialog(self.editor, has_forms=True)
        try:
            self.assertTrue(dlg.chk_flatten_forms.isEnabled())
            dlg.chk_flatten_forms.setChecked(True)
            self.assertTrue(dlg.get_options()["flatten_forms"])
        finally:
            _env_isolation.destroy_qt_widget(dlg)

        # Flattened form export bakes all widgets permanently into static content
        out_flat = os.path.join(self.tmpdir.name, "form_flattened.pdf")
        self.assertTrue(self.editor.save_pdf_to_path(out_flat, flatten=True, flatten_forms=True))
        with fitz.open(out_flat) as d_out:
            self.assertEqual(len(list(d_out[0].widgets())), 0)
            extracted = d_out[0].get_text().replace("\xa0", " ")
            self.assertIn("Max Mustermann", extracted)
            self.assertIn("CH", extracted)


class TestSidebarTocNotesWatermarksMetadataAndPreview(Batch4BaseTest):
    def test_toc_bookmarks_and_notes_sidebar_tabs(self):
        doc = fitz.open()
        doc.new_page(width=400, height=500)
        doc.new_page(width=400, height=500)
        doc[0].insert_text((50, 50), "Intro", fontsize=14)
        doc[1].insert_text((50, 50), "Details", fontsize=14)
        note = doc[0].add_text_annot(fitz.Point(200, 120), "Foreign reviewer comment")
        note.set_info(title="QA")
        note.update()
        doc.set_toc([[1, "Chapter 1", 1], [2, "Section 1.1", 2]])
        in_path = self._write_file("toc_notes.pdf", doc.tobytes(garbage=4, deflate=True))
        doc.close()

        self.assertTrue(self.editor.open_pdf_file(in_path))
        self.editor.toggle_pages_sidebar()

        # TOC tree populated with nested Chapter 1 -> Section 1.1
        self.assertEqual(self.editor.pages_sidebar.toc_tree.topLevelItemCount(), 1)
        top_item = self.editor.pages_sidebar.toc_tree.topLevelItem(0)
        self.assertIn("Chapter 1", top_item.text(0))
        self.assertEqual(top_item.childCount(), 1)
        self.assertIn("Section 1.1", top_item.child(0).text(0))

        # Add & delete bookmark with Undo support
        self.assertTrue(self.editor.add_bookmark_dialog(title="Appendix", page_idx=1))
        self.assertEqual(len(self.editor.doc.get_toc()), 3)
        self.assertTrue(self.editor.delete_bookmark(2))
        self.assertEqual(len(self.editor.doc.get_toc()), 2)
        self.editor.undo()
        self.assertEqual(len(self.editor.doc.get_toc()), 3)

        # Notes tab shows Highlights + Comments, Redactions, and Foreign PDF Notes
        hl = HighlightItem(QRectF(0, 0, 100, 24), QColor(255, 235, 0))
        hl.setPos(60, 100)
        self.editor.scene.addItem(hl)
        hl.set_comment("Check this clause")

        red = RedactionItem(QRectF(0, 0, 80, 20))
        red.setPos(60, 180)
        self.editor.scene.addItem(red)

        self.editor.pages_sidebar.refresh_notes()
        self.assertEqual(self.editor.pages_sidebar.notes_list.count(), 3)
        labels = [
            self.editor.pages_sidebar.notes_list.item(i).toolTip()
            for i in range(self.editor.pages_sidebar.notes_list.count())
        ]
        self.assertTrue(any("Check this clause" in lb for lb in labels))
        self.assertTrue(any("Redaction" in lb for lb in labels))
        self.assertTrue(any("Foreign reviewer comment" in lb for lb in labels))

    def test_watermark_page_numbers_metadata_and_print_preview(self):
        doc = fitz.open()
        for i in range(2):
            p = doc.new_page(width=595, height=842)
            p.insert_text((50, 80), f"Body {i + 1}", fontsize=12)
        doc.set_metadata({"title": "Old Title", "author": "Old Author"})
        in_path = self._write_file("batch_ops.pdf", doc.tobytes(garbage=4, deflate=True))
        doc.close()

        self.assertTrue(self.editor.open_pdf_file(in_path))

        # 1. Apply diagonal Unicode watermark on page 1 only
        def _exec_wm(dlg_self):
            dlg_self.tabs.setCurrentIndex(0)
            dlg_self.edit_wm_text.setText("VERTRAULICH — ÄÖÜß")
            dlg_self.edit_page_range.setText("1")
            dlg_self._on_apply()
            return QDialog.DialogCode.Accepted

        with mock.patch.object(WatermarkAndPageNumbersDialog, "exec", _exec_wm):
            self.assertTrue(self.editor.open_watermark_dialog())

        self.assertIn("VERTRAULICH", self.editor.doc[0].get_text().replace("\xa0", " "))
        self.assertNotIn("VERTRAULICH", self.editor.doc[1].get_text().replace("\xa0", " "))

        # Undo removes watermark cleanly
        self.editor.undo()
        self.assertNotIn("VERTRAULICH", self.editor.doc[0].get_text().replace("\xa0", " "))

        # 2. Apply page numbers across all pages
        def _exec_pn(dlg_self):
            dlg_self.tabs.setCurrentIndex(1)
            dlg_self.edit_pn_template.setText("Page {page} of {total}")
            dlg_self.edit_page_range.setText("")
            dlg_self._on_apply()
            return QDialog.DialogCode.Accepted

        with mock.patch.object(WatermarkAndPageNumbersDialog, "exec", _exec_pn):
            self.assertTrue(self.editor.open_watermark_dialog())

        self.assertIn("Page 1 of 2", self.editor.doc[0].get_text().replace("\xa0", " "))
        self.assertIn("Page 2 of 2", self.editor.doc[1].get_text().replace("\xa0", " "))

        # 3. Edit & Clear metadata via DocumentMetadataDialog
        def _exec_meta_set(dlg_self):
            dlg_self._fields["title"].setText("Final Report 2026")
            dlg_self._fields["author"].setText("Jane Doe")
            return QDialog.DialogCode.Accepted

        with mock.patch.object(DocumentMetadataDialog, "exec", _exec_meta_set):
            self.assertTrue(self.editor.open_metadata_dialog())
        self.assertEqual(self.editor.doc.metadata.get("title"), "Final Report 2026")
        self.assertEqual(self.editor.doc.metadata.get("author"), "Jane Doe")

        def _exec_meta_clear(dlg_self):
            dlg_self._on_clear_all()
            return QDialog.DialogCode.Accepted

        with mock.patch.object(DocumentMetadataDialog, "exec", _exec_meta_clear):
            self.assertTrue(self.editor.open_metadata_dialog())
        self.assertEqual(self.editor.doc.metadata.get("title", ""), "")
        self.assertEqual(self.editor.doc.metadata.get("author", ""), "")

        # 4. Print Preview constructs QPrintPreviewDialog and triggers paintRequested safely
        from PyQt6.QtPrintSupport import QPrintPreviewDialog

        called = []
        with mock.patch.object(QPrintPreviewDialog, "exec", return_value=0) as mock_prev_exec, \
             mock.patch.object(self.editor, "_render_document_to_printer", side_effect=lambda pr: called.append(pr)):
            self.editor.print_preview_pdf()
            mock_prev_exec.assert_called_once()


if __name__ == "__main__":
    unittest.main()
