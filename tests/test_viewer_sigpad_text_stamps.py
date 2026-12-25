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
from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import QColor, QImage
from PyQt6.QtWidgets import QApplication, QDialog, QMessageBox

from editor.constants import PDF_ZOOM
from editor.pixmap_items import MovablePixmapItem
from editor.signature_pad import (
    SignatureCanvasWidget,
    SignaturePadDialog,
    crop_transparent_margins,
    list_saved_signatures,
    remove_white_background,
    sanitize_signature_filename,
)
from editor.text_highlight_items import MovableTextItem
from editor.viewer_mixin import TextSelectionHighlightItem, is_safe_external_link
from editor.window import PDFEditor


class Batch3BaseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = _env_isolation.get_shared_qapp()

    def setUp(self):
        _env_isolation.reset_isolated_qsettings()
        self.tmpdir = tempfile.TemporaryDirectory(prefix="mpe_b3_case_")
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


class TestViewerTextSelectionLinksAndNotes(Batch3BaseTest):
    def test_safe_external_link_validation(self):
        self.assertTrue(is_safe_external_link("https://example.com/docs"))
        self.assertTrue(is_safe_external_link("http://example.org"))
        self.assertTrue(is_safe_external_link("mailto:test@example.com"))
        for bad in ("", "javascript:alert(1)", "file:///C:/Windows/win.ini", "cmd://calc", "https://a\nb"):
            self.assertFalse(is_safe_external_link(bad), msg=f"Should reject {bad!r}")

    def test_base_pdf_text_selection_copy_links_and_foreign_sticky_note(self):
        doc = fitz.open()
        doc.new_page(width=500, height=700)
        doc.new_page(width=500, height=700)
        p1 = doc[0]
        p2 = doc[1]
        p1.insert_text((60, 80), "Invoice Total EUR 420", fontsize=14)
        p1.insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(60, 140, 220, 170), "uri": "https://example.com/pay"})
        p1.insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(60, 180, 220, 200), "uri": "javascript:alert(1)"})
        p1.insert_link({"kind": fitz.LINK_GOTO, "from": fitz.Rect(60, 220, 220, 250), "page": 1})
        note = p1.add_text_annot(fitz.Point(320, 220), "Please verify VAT number.")
        note.set_info(title="Reviewer")
        note.update()

        p2.insert_text((60, 80), "Second Page Details", fontsize=14)

        in_path = self._write_file("viewer_rich.pdf", doc.tobytes(garbage=4, deflate=True))
        doc.close()

        self.assertTrue(self.editor.open_pdf_file(in_path))
        # Unsafe javascript: link must have been filtered out
        self.assertEqual(len(self.editor._pdf_link_rects), 2)
        self.assertEqual(len(self.editor._pdf_foreign_notes), 1)

        # 1. Text selection & Ctrl+C copy from base PDF
        self.editor.activate_text_select()
        self.assertEqual(self.editor.current_tool, "text_select")
        self.assertTrue(self.editor.btn_text_select.isChecked())

        self.editor.start_text_selection(QPointF(50 * PDF_ZOOM, 60 * PDF_ZOOM))
        self.editor.update_text_selection(QPointF(260 * PDF_ZOOM, 95 * PDF_ZOOM))
        self.editor.finish_text_selection(QPointF(260 * PDF_ZOOM, 95 * PDF_ZOOM))

        self.assertGreater(len(self.editor._text_select_items), 0)
        # Transient selection highlights must NEVER leak into serialized get_state()
        self.assertEqual(json.loads(self.editor.get_state())["items"], [])

        self.assertTrue(self.editor.copy_selected_text())
        copied = QApplication.clipboard().text()
        self.assertIn("Invoice", copied)
        self.assertIn("420", copied)

        self.editor.cancel_active_tool()
        self.assertEqual(self.editor._text_select_items, [])

        # 2. Clicking external https link prompts confirmation and opens browser
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes), \
             mock.patch("editor.viewer_mixin.webbrowser.open") as mock_open:
            self.assertTrue(self.editor.handle_viewer_click(QPointF(100 * PDF_ZOOM, 155 * PDF_ZOOM)))
            mock_open.assert_called_once_with("https://example.com/pay")

        # 3. Clicking foreign sticky note shows reviewer note popup
        with mock.patch.object(QMessageBox, "information") as mock_info:
            self.assertTrue(self.editor.handle_viewer_click(QPointF(325 * PDF_ZOOM, 225 * PDF_ZOOM)))
            mock_info.assert_called_once()
            self.assertIn("VAT number", mock_info.call_args[0][2])

        # 4. Clicking internal GOTO link jumps to page 2 (index 1)
        with mock.patch.object(self.editor, "jump_to_page") as mock_jump:
            self.assertTrue(self.editor.handle_viewer_click(QPointF(100 * PDF_ZOOM, 235 * PDF_ZOOM)))
            mock_jump.assert_called_once_with(1)


class TestSignaturePadAndWhiteRemoval(Batch3BaseTest):
    def test_pure_qt_white_background_removal_and_crop_without_pil(self):
        # Create scanned-style image: pure white background with dark blue ink rectangle in center
        img = QImage(100, 60, QImage.Format.Format_ARGB32)
        img.fill(QColor(255, 255, 255, 255))
        for y in range(20, 40):
            for x in range(30, 70):
                img.setPixelColor(x, y, QColor(12, 40, 120, 255))

        with mock.patch.dict(sys.modules, {"PIL": None}):
            transparent = remove_white_background(img)
            cropped = crop_transparent_margins(transparent, pad=4)

        self.assertEqual(transparent.pixelColor(2, 2).alpha(), 0)
        self.assertEqual(transparent.pixelColor(50, 30).alpha(), 255)
        self.assertFalse(cropped.isNull())
        self.assertLess(cropped.width(), 60)
        self.assertLess(cropped.height(), 40)

    def test_signature_pad_draw_type_and_multi_signature_library(self):
        self.assertEqual(sanitize_signature_filename("  John's Initials! "), "Johns_Initials")

        # Draw strokes directly on SignatureCanvasWidget
        canvas = SignatureCanvasWidget()
        try:
            canvas.resize(400, 150)
            canvas.strokes.append(([QPointF(40, 80), QPointF(160, 60), QPointF(240, 95)], QColor(12, 52, 130), 3.0))
            self.assertTrue(canvas.has_ink())
            rendered = canvas.render_transparent_image(scale=1.0)
            self.assertFalse(rendered.isNull())
            self.assertGreater(rendered.width(), 100)
            canvas.undo_stroke()
            self.assertFalse(canvas.has_ink())
        finally:
            _env_isolation.destroy_qt_widget(canvas)

        # Save a typed signature via SignaturePadDialog into the multi-signature library
        self.assertTrue(self.editor.new_blank_pdf(prompt_if_dirty=False))

        def _fake_exec(dlg_self):
            dlg_self.tabs.setCurrentIndex(1)  # Type tab
            dlg_self.edit_typed_sig.setText("Jane Doe")
            dlg_self.edit_sig_name.setText("Jane Full")
            dlg_self._on_save_and_use()
            return QDialog.DialogCode.Accepted

        with mock.patch.object(SignaturePadDialog, "exec", _fake_exec):
            self.editor.open_signature_pad()

        self.assertTrue(os.path.isfile(self.editor.signature_path))
        self.assertTrue(self.editor.signature_path.endswith("Jane_Full.png"))
        self.assertEqual(self.editor.current_tool, "signature")
        saved_list = list_saved_signatures(self.editor.default_signature_path)
        self.assertTrue(any(label == "Jane Full" for label, _p in saved_list))


class TestTextControlsArrowStampsAndSendToBack(Batch3BaseTest):
    def test_text_size_alignment_whiteout_bg_arrow_stamp_and_send_to_back(self):
        # Create a dark-red background PDF so whiteout box export is visually verifiable!
        doc = fitz.open()
        p = doc.new_page(width=450, height=500)
        p.draw_rect(fitz.Rect(0, 0, 450, 500), color=None, fill=(0.8, 0.1, 0.1))
        in_path = self._write_file("red_bg.pdf", doc.tobytes(garbage=4, deflate=True))
        doc.close()

        self.assertTrue(self.editor.open_pdf_file(in_path))

        # 1. Text with custom size (22 pt), center alignment, and solid whiteout background
        txt = MovableTextItem("Line One\nShort", font_size=16, font_family="Arial")
        txt.setPos(60 * PDF_ZOOM, 80 * PDF_ZOOM)
        self.editor.scene.addItem(txt)
        txt.setSelected(True)

        self.editor.spin_font_size.setValue(22.0)
        self.assertEqual(txt.font_size, 22.0)

        self.editor.btn_text_bg.setChecked(True)
        self.editor.toggle_text_bg()
        self.assertEqual(txt.bg_color, QColor(255, 255, 255))

        self.editor.cycle_text_alignment()
        self.assertEqual(txt.text_alignment, "center")

        # 2. Vector arrow shape
        self.editor.mark_color = QColor(0, 220, 40)
        self.editor.add_arrow()
        self.assertEqual(self.editor.current_tool, "arrow")
        self.editor.apply_tool(QPointF(150 * PDF_ZOOM, 240 * PDF_ZOOM))
        arrows = [it for it in self.editor.scene.items() if isinstance(it, MovablePixmapItem) and it.type_str == "arrow"]
        self.assertEqual(len(arrows), 1)

        # 3. Date / status stamp tool
        self.editor.activate_stamp("APPROVED", QColor(20, 120, 40), font_size=20.0, bold=True, bg_color=QColor(255, 255, 255))
        self.assertEqual(self.editor.current_tool, "stamp")
        self.editor.apply_tool(QPointF(60 * PDF_ZOOM, 340 * PDF_ZOOM))
        stamps = [it for it in self.editor.scene.items() if isinstance(it, MovableTextItem) and it.toPlainText() == "APPROVED"]
        self.assertEqual(len(stamps), 1)

        # 4. Send to Back lowers selected item behind siblings while keeping z >= 20.0
        top_z = stamps[0].zValue()
        self.assertGreater(top_z, arrows[0].zValue())
        self.editor.scene.clearSelection()
        stamps[0].setSelected(True)
        self.editor.send_to_back_selected()
        self.assertLess(stamps[0].zValue(), arrows[0].zValue())
        self.assertGreaterEqual(stamps[0].zValue(), 20.0)

        # 5. State roundtrip preserves bg_color, alignment, font_size, and arrow
        saved_state = self.editor.get_state()
        parsed = json.loads(saved_state)
        txt_entries = [e for e in parsed["items"] if e["type"] == "text" and "Line One" in e["text"]]
        self.assertEqual(len(txt_entries), 1)
        self.assertEqual(txt_entries[0]["font_size"], 22.0)
        self.assertEqual(txt_entries[0]["alignment"], "center")
        self.assertEqual(txt_entries[0]["bg_color"], [255, 255, 255])

        # 6. Export clean PDF and verify whiteout box, stamp text, and green vector arrow!
        out_path = os.path.join(self.tmpdir.name, "exported_b3.pdf")
        self.assertTrue(self.editor.save_pdf_to_path(out_path, flatten=True, subset_fonts=True))

        with fitz.open(out_path) as out_doc:
            extracted = out_doc[0].get_text().replace("\xa0", " ")
            self.assertIn("Line One", extracted)
            self.assertIn("APPROVED", extracted)

            pix = out_doc[0].get_pixmap(matrix=fitz.Matrix(1, 1), alpha=False)
            # Check for pure white pixels from the whiteout box over the red PDF background
            white_count = 0
            green_count = 0
            for y in range(75, 135):
                for x in range(60, 170):
                    r, g, b = pix.pixel(x, y)
                    if r > 240 and g > 240 and b > 240:
                        white_count += 1
            for y in range(215, 265):
                for x in range(110, 190):
                    r, g, b = pix.pixel(x, y)
                    if g > 160 and r < 80 and b < 80:
                        green_count += 1
            self.assertGreater(white_count, 200, "Expected whiteout text background box in exported PDF")
            self.assertGreater(green_count, 30, "Expected green vector arrow in exported PDF")


if __name__ == "__main__":
    unittest.main()
