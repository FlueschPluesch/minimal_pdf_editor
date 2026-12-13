import json
import os
import stat
import sys
import tempfile
import unittest
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

import _env_isolation

import pymupdf as fitz
from PyQt6.QtCore import QBuffer, QByteArray, QIODevice, QPointF, QRectF, QSettings, Qt
from PyQt6.QtGui import QColor, QImage, QPainter, QPixmap
from PyQt6.QtPrintSupport import QPrinter
from PyQt6.QtWidgets import QApplication, QDialog, QMessageBox

_env_isolation.configure_isolated_qsettings()

import editor.pdf_fonts as pdf_fonts
import editor.runtime as editor_runtime
import main as editor_main
import updater


def _png_bytes_from_qimage(qimg: QImage) -> bytes:
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    qimg.save(buf, "PNG")
    return bytes(ba.data())


def _count_pixels(pix, pred, step=1):
    w, h, n = pix.width, pix.height, pix.n
    buf = pix.samples
    stride = pix.stride
    total = 0
    for y in range(0, h, step):
        row = y * stride
        for x in range(0, w, step):
            idx = row + x * n
            if pred(buf[idx], buf[idx + 1], buf[idx + 2]):
                total += 1
    return total


def _color_bbox(pix, pred, step=1):
    w, h, n = pix.width, pix.height, pix.n
    buf = pix.samples
    stride = pix.stride
    min_x = w
    min_y = h
    max_x = -1
    max_y = -1
    for y in range(0, h, step):
        row = y * stride
        for x in range(0, w, step):
            idx = row + x * n
            if pred(buf[idx], buf[idx + 1], buf[idx + 2]):
                if x < min_x:
                    min_x = x
                if x > max_x:
                    max_x = x
                if y < min_y:
                    min_y = y
                if y > max_y:
                    max_y = y
    return (min_x, min_y, max_x, max_y) if max_x >= 0 else None


class PdfEngineFixesBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = _env_isolation.get_shared_qapp()
        cls._orig_default_fmt = QSettings.defaultFormat()
        cls._settings_dir = tempfile.TemporaryDirectory(prefix="mpe_pdf_fixes_settings_")
        QSettings.setDefaultFormat(QSettings.Format.IniFormat)
        QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, cls._settings_dir.name)

    @classmethod
    def tearDownClass(cls):
        QSettings.setDefaultFormat(cls._orig_default_fmt)
        _env_isolation.configure_isolated_qsettings()
        cls._settings_dir.cleanup()

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(prefix="mpe_pdf_fixes_case_")
        self.editor = editor_main.PDFEditor(skip_first_run=True)
        self.editor.settings.clear()

    def tearDown(self):
        try:
            self.editor.settings.clear()
            _env_isolation.destroy_qt_widget(self.editor)
        finally:
            self.tmpdir.cleanup()

    def _write_file(self, name: str, data: bytes) -> str:
        path = os.path.join(self.tmpdir.name, name)
        with open(path, "wb") as f:
            f.write(data)
        return path


class TestEncryptedPdfWorkflow(PdfEngineFixesBase):
    def test_pdf01_encrypted_pdf_full_lifecycle_preserves_password_and_encryption(self):
        """PDF-01: Encrypted PDFs support annotations, page ops, undo/redo, edit_pdf, save & re-open with original password."""
        for label, enc_mode in (
            ("aes256", fitz.PDF_ENCRYPT_AES_256),
            ("aes128", fitz.PDF_ENCRYPT_AES_128),
            ("rc4_128", fitz.PDF_ENCRYPT_RC4_128),
            ("rc4_40", fitz.PDF_ENCRYPT_RC4_40),
        ):
            with self.subTest(enc=label):
                doc = fitz.open()
                doc.new_page(width=400, height=500).insert_text((50, 80), f"TOP_SECRET_{label}", fontsize=16)
                enc_bytes = doc.tobytes(
                    encryption=enc_mode,
                    user_pw="secret_pw!",
                    owner_pw="owner_pw!",
                    permissions=fitz.PDF_PERM_PRINT | fitz.PDF_PERM_COPY,
                )
                doc.close()
                in_path = self._write_file(f"enc_{label}.pdf", enc_bytes)

                with mock.patch("main.QInputDialog.getText", return_value=("secret_pw!", True)):
                    self.assertTrue(self.editor.open_pdf_file(in_path))

                self.assertEqual(self.editor.pdf_password, "secret_pw!")
                self.assertEqual(self.editor.pdf_encryption_method, enc_mode)
                self.assertIsInstance(self.editor.pdf_permissions, int)
                # In-memory original_pdf_bytes must be decrypted so downstream fitz.open() succeeds
                with fitz.open("pdf", self.editor.original_pdf_bytes) as mem_doc:
                    self.assertFalse(mem_doc.needs_pass)

                # Add annotation, add blank page, undo, redo, delete page, and save
                txt = editor_main.MovableTextItem(f"NOTE_{label}", font_size=16)
                txt.setPos(80, 120)
                self.editor.scene.addItem(txt)

                with mock.patch("main.QInputDialog.getInt", return_value=(1, True)):
                    self.editor.add_blank_page()
                self.assertEqual(len(self.editor.doc), 2)
                self.editor.undo()
                self.assertEqual(len(self.editor.doc), 1)
                self.editor.redo()
                self.assertEqual(len(self.editor.doc), 2)

                with mock.patch.object(self.editor, "_get_current_page_index", return_value=1), \
                     mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
                    self.editor.delete_current_page()
                self.assertEqual(len(self.editor.doc), 1)

                # Insert another PDF into the encrypted document
                ins_doc = fitz.open()
                ins_doc.new_page(width=400, height=500).insert_text((40, 40), "INSERTED")
                ins_path = self._write_file(f"ins_{label}.pdf", ins_doc.tobytes())
                ins_doc.close()
                with mock.patch("main.QFileDialog.getOpenFileName", return_value=(ins_path, "")), \
                     mock.patch("main.QInputDialog.getInt", return_value=(1, True)):
                    self.editor.insert_pdf()
                self.assertEqual(len(self.editor.doc), 2)

                # Run edit_pdf() without crashing
                with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
                    self.editor.edit_pdf()

                out_path = os.path.join(self.tmpdir.name, f"enc_out_{label}.pdf")
                self.assertTrue(self.editor.save_pdf_to_path(out_path))

                # Saved PDF MUST still require the original password and preserve the encryption algorithm
                with fitz.open(out_path) as saved_doc:
                    self.assertTrue(saved_doc.needs_pass)
                    self.assertFalse(saved_doc.authenticate("wrong_pw"))
                    self.assertTrue(saved_doc.authenticate("secret_pw!"))
                    self.assertEqual(pdf_fonts.detect_pdf_encryption_method(saved_doc), enc_mode)
                    self.assertIn("original_pdf", saved_doc.embfile_names())
                    self.assertIn("editor_state", saved_doc.embfile_names())

                # Re-opening saved encrypted PDF restores editable annotations AND keeps pdf_password
                with mock.patch("main.QInputDialog.getText", return_value=("secret_pw!", True)):
                    self.assertTrue(self.editor.open_pdf_file(out_path))
                self.assertEqual(self.editor.pdf_password, "secret_pw!")
                restored_texts = [
                    it.toPlainText()
                    for it in self.editor.scene.items()
                    if isinstance(it, editor_main.MovableTextItem)
                ]
                self.assertTrue(any(f"NOTE_{label}" in t for t in restored_texts))

        # Opening a plain unencrypted PDF MUST clear pdf_password / encryption metadata
        plain_doc = fitz.open()
        plain_doc.new_page()
        plain_path = self._write_file("plain.pdf", plain_doc.tobytes())
        plain_doc.close()
        self.assertTrue(self.editor.open_pdf_file(plain_path))
        self.assertIsNone(self.editor.pdf_password)
        self.assertIsNone(self.editor.pdf_encryption_method)
        self.assertIsNone(self.editor.pdf_permissions)


class TestExportAccuracyAndNormalize(PdfEngineFixesBase):
    def test_pdf02_rotated_cropped_and_nonzero_mediabox_preserve_original_content(self):
        """PDF-02: Rotated pages with custom CropBox and/or non-zero/negative MediaBox preserve 100% content & dims."""
        cases = [
            ("cropped", (0, 0, 300, 400), (50, 80, 250, 350)),
            ("nzmb", (20, 40, 320, 440), None),
            ("nzmb_cropped", (20, 40, 320, 440), (50, 80, 250, 350)),
            ("neg_mb_cropped", (-50, -30, 250, 370), (0, 50, 200, 300)),
        ]
        is_red = lambda r, g, b: r > 200 and g < 50 and b < 50
        is_blue = lambda r, g, b: b > 200 and r < 50 and g < 50

        for label, mb, cb in cases:
            for rot in (0, 90, 180, 270):
                with self.subTest(case=label, rot=rot):
                    d = fitz.open()
                    p = d.new_page(width=mb[2] - mb[0], height=mb[3] - mb[1])
                    if mb != (0, 0, mb[2], mb[3]):
                        p.set_mediabox(fitz.Rect(*mb))
                    p.draw_rect(fitz.Rect(100, 130, 160, 160), color=(1, 0, 0), fill=(1, 0, 0))
                    p.insert_text((90, 200), "KEEP_ME", fontsize=14)
                    if cb is not None:
                        p.set_cropbox(fitz.Rect(*cb))
                    if rot:
                        p.set_rotation(rot)
                    raw = d.tobytes()
                    d.close()

                    with fitz.open("pdf", raw) as orig_d:
                        orig_rect = fitz.Rect(orig_d[0].rect)
                        orig_pix = orig_d[0].get_pixmap(matrix=fitz.Matrix(1, 1), alpha=False)
                        orig_red_bbox = _color_bbox(orig_pix, is_red)
                        orig_red_cnt = _count_pixels(orig_pix, is_red)
                        orig_text = orig_d[0].get_text().strip()
                    self.assertIsNotNone(orig_red_bbox)
                    self.assertEqual(orig_text, "KEEP_ME")

                    in_path = self._write_file(f"{label}_{rot}.pdf", raw)
                    self.assertTrue(self.editor.open_pdf_file(in_path))

                    # Add blue annotation at visual PDF (10, 10)
                    r_item = editor_main.MovablePixmapItem(QPixmap(), item_type="rect")
                    r_item.color = QColor(0, 0, 255)
                    r_item.filled = True
                    r_item.border_width = 2.0
                    r_item.redraw()
                    r_item.setPos(10 * editor_main.PDF_ZOOM - 5, 10 * editor_main.PDF_ZOOM - 5)
                    self.editor.scene.addItem(r_item)

                    out_path = os.path.join(self.tmpdir.name, f"{label}_{rot}_out.pdf")
                    self.assertTrue(self.editor.save_pdf_to_path(out_path))

                    with fitz.open(out_path) as out_d:
                        op = out_d[0]
                        self.assertAlmostEqual(op.rect.width, orig_rect.width, delta=1.0)
                        self.assertAlmostEqual(op.rect.height, orig_rect.height, delta=1.0)
                        self.assertIn("KEEP_ME", op.get_text())
                        opix = op.get_pixmap(matrix=fitz.Matrix(1, 1), alpha=False)
                        out_red_bbox = _color_bbox(opix, is_red)
                        out_red_cnt = _count_pixels(opix, is_red)
                        self.assertEqual(out_red_bbox, orig_red_bbox)
                        self.assertEqual(out_red_cnt, orig_red_cnt)
                        blue_bbox = _color_bbox(opix, is_blue)
                        self.assertIsNotNone(blue_bbox)
                        self.assertAlmostEqual(blue_bbox[0], 10, delta=3)
                        self.assertAlmostEqual(blue_bbox[1], 10, delta=3)

    def test_pdf07_and_pdf08_stretched_line_thickness_and_zero_border_hairline(self):
        """PDF-07 & PDF-08: Stretched horizontal line stays thin; border_width=0.0 exports visible 1px hairline."""
        d = fitz.open()
        d.new_page(width=400, height=500)
        in_path = self._write_file("shapes_bw.pdf", d.tobytes())
        d.close()
        self.assertTrue(self.editor.open_pdf_file(in_path))

        # PDF-07: Horizontal line stretched 10x in X, 1x in Y with border_width=3
        line = editor_main.MovablePixmapItem(QPixmap(), item_type="line")
        line.color = QColor(0, 0, 255)
        line.border_width = 3.0
        line.redraw()
        line.setTransformOriginPoint(line.boundingRect().center())
        line.setScaleXY(10.0, 1.0)
        line.setPos(300, 100)
        self.editor.scene.addItem(line)

        # PDF-08: Unfilled rect, circle, triangle, line, brush all with border_width=0.0
        rect0 = editor_main.MovablePixmapItem(QPixmap(), item_type="rect")
        rect0.color = QColor(255, 0, 0)
        rect0.filled = False
        rect0.border_width = 0.0
        rect0.redraw()
        rect0.setPos(60, 250)
        self.editor.scene.addItem(rect0)

        circ0 = editor_main.MovablePixmapItem(QPixmap(), item_type="circle")
        circ0.color = QColor(0, 180, 0)
        circ0.filled = False
        circ0.border_width = 0.0
        circ0.redraw()
        circ0.setPos(200, 250)
        self.editor.scene.addItem(circ0)

        tri0 = editor_main.MovablePixmapItem(QPixmap(), item_type="triangle")
        tri0.color = QColor(200, 0, 200)
        tri0.filled = False
        tri0.border_width = 0.0
        tri0.redraw()
        tri0.setPos(340, 250)
        self.editor.scene.addItem(tri0)

        brush0 = editor_main.MovablePixmapItem(QPixmap(), item_type="brush")
        brush0.color = QColor(255, 128, 0)
        brush0.border_width = 0.0
        brush0.drawing_points = [(10.0, 10.0), (80.0, 40.0), (140.0, 10.0)]
        brush0.redraw()
        brush0.setPos(60, 420)
        self.editor.scene.addItem(brush0)

        out_path = os.path.join(self.tmpdir.name, "shapes_bw_out.pdf")
        self.assertTrue(self.editor.save_pdf_to_path(out_path))

        with fitz.open(out_path) as out_d:
            pix = out_d[0].get_pixmap(matrix=fitz.Matrix(editor_main.PDF_ZOOM, editor_main.PDF_ZOOM), alpha=False)
            blue_bb = _color_bbox(pix, lambda r, g, b: b > 180 and r < 80 and g < 80)
            self.assertIsNotNone(blue_bb)
            # 3 scene px line must remain ~3px tall (definitely <= 6px, NOT 16px!)
            self.assertLessEqual(blue_bb[3] - blue_bb[1] + 1, 6)

            # All border_width=0.0 items must export visible hairline pixels
            self.assertIsNotNone(_color_bbox(pix, lambda r, g, b: r > 180 and g < 80 and b < 80))  # rect
            self.assertIsNotNone(_color_bbox(pix, lambda r, g, b: g > 120 and r < 80 and b < 80))  # circle
            self.assertIsNotNone(_color_bbox(pix, lambda r, g, b: r > 140 and b > 140 and g < 80))  # triangle
            self.assertIsNotNone(_color_bbox(pix, lambda r, g, b: r > 180 and 80 < g < 180 and b < 80))  # brush

    def test_tst08_export_circle_triangle_brush_check_cross_highlight_and_add_blank_page(self):
        """TST-08: Export coverage for circle, triangle, brush, check, cross, highlight opacity, and add_blank_page."""
        d = fitz.open()
        d.new_page(width=400, height=500).insert_text((30, 50), "BASE_TEXT", fontsize=14)
        in_path = self._write_file("all_types.pdf", d.tobytes())
        d.close()
        self.assertTrue(self.editor.open_pdf_file(in_path))

        for idx, (tname, col, filled) in enumerate(
            [
                ("circle", QColor(255, 0, 0), True),
                ("triangle", QColor(0, 180, 0), True),
                ("check", QColor(0, 0, 255), False),
                ("cross", QColor(180, 0, 180), False),
            ]
        ):
            it = editor_main.MovablePixmapItem(QPixmap(), item_type=tname)
            it.color = col
            it.filled = filled
            it.border_width = 4.0
            it.redraw()
            it.setPos(50 + idx * 140, 120)
            self.editor.scene.addItem(it)

        br = editor_main.MovablePixmapItem(QPixmap(), item_type="brush")
        br.color = QColor(0, 150, 150)
        br.border_width = 5.0
        br.drawing_points = [(10.0, 10.0), (100.0, 60.0)]
        br.redraw()
        br.setPos(60, 260)
        self.editor.scene.addItem(br)

        # Highlight over white background: fill_opacity=0.3 yellow -> RGB roughly (255, 249, 178), not solid opaque
        hl = editor_main.HighlightItem(QRectF(0, 0, 120, 40), QColor(255, 235, 0))
        hl.setPos(60, 380)
        self.editor.scene.addItem(hl)

        out_path = os.path.join(self.tmpdir.name, "all_types_out.pdf")
        self.assertTrue(self.editor.save_pdf_to_path(out_path))

        with fitz.open(out_path) as out_d:
            pix = out_d[0].get_pixmap(matrix=fitz.Matrix(editor_main.PDF_ZOOM, editor_main.PDF_ZOOM), alpha=False)
            self.assertIsNotNone(_color_bbox(pix, lambda r, g, b: r > 200 and g < 50 and b < 50, step=2))
            self.assertIsNotNone(_color_bbox(pix, lambda r, g, b: g > 140 and r < 50 and b < 50, step=2))
            self.assertIsNotNone(_color_bbox(pix, lambda r, g, b: b > 180 and r < 50 and g < 50, step=2))
            self.assertIsNotNone(_color_bbox(pix, lambda r, g, b: r > 140 and b > 140 and g < 50, step=2))
            self.assertIsNotNone(_color_bbox(pix, lambda r, g, b: g > 110 and b > 110 and r < 50, step=2))
            # Check highlight semi-transparency at center (120, 400)
            hr, hg, hb = pix.pixel(120, 400)
            self.assertGreater(hr, 230)
            self.assertGreater(hg, 230)
            self.assertGreater(hb, 140)
            self.assertLess(hb, 230)

        # Verify add_blank_page at beginning shifts all items down accurately and undoes cleanly
        orig_y = hl.pos().y()
        with mock.patch("main.QInputDialog.getInt", return_value=(0, True)):
            self.editor.add_blank_page()
        self.assertEqual(len(self.editor.doc), 2)
        shifted_hls = [it for it in self.editor.scene.items() if isinstance(it, editor_main.HighlightItem)]
        self.assertEqual(len(shifted_hls), 1)
        self.assertEqual(shifted_hls[0].pos().y(), orig_y + self.editor.page_rects[1]["start_y"])
        self.editor.undo()
        self.assertEqual(len(self.editor.doc), 1)


class TestRenderingEditPdfAndErrorGuards(PdfEngineFixesBase):
    def test_pdf03_scroll_rerenders_hires_on_small_multi_page_pdfs(self):
        """PDF-03: PDFs with <= 12 pages trigger HiDPI re-rendering when scrolled after zoom or invalidate."""
        d = fitz.open()
        for i in range(8):
            d.new_page(width=300, height=400).insert_text((40, 40), f"Page {i + 1}")
        in_path = self._write_file("eight_pages.pdf", d.tobytes())
        d.close()

        self.editor.resize(600, 500)
        self.assertTrue(self.editor.open_pdf_file(in_path))

        self.editor.view_zoom = 2.5
        self.editor.apply_zoom()
        self.editor._zoom_rerender_timer.stop()
        self.editor.refresh_pdf_page_pixmaps()
        self.assertLess(self.editor._page_rendered_scales.get(7, 0.0), 2.0)

        self.editor.view.verticalScrollBar().setValue(self.editor.view.verticalScrollBar().maximum())
        self.editor.on_scroll_changed()
        self.assertTrue(self.editor._zoom_rerender_timer.isActive())
        self.editor._zoom_rerender_timer.stop()
        self.editor.refresh_pdf_page_pixmaps()
        self.assertAlmostEqual(self.editor._page_rendered_scales[7], 2.5, delta=0.05)

        # Also after invalidate=True (as triggered by edit_pdf)
        self.editor.view.verticalScrollBar().setValue(0)
        self.editor.refresh_pdf_page_pixmaps(invalidate=True)
        self.assertAlmostEqual(self.editor._page_rendered_scales[7], 0.35, delta=0.05)
        self.editor.view.verticalScrollBar().setValue(self.editor.view.verticalScrollBar().maximum())
        self.editor.on_scroll_changed()
        self.assertTrue(self.editor._zoom_rerender_timer.isActive())

    def test_pdf04_pdf05_pdf06_edit_pdf_smask_vectors_and_rotated_text(self):
        """PDF-04, PDF-05, PDF-06: edit_pdf preserves SMask alpha, redacts strokes + H/V lines, and preserves text rotation."""
        # 1. Transparent PNG (/SMask)
        qi = QImage(40, 40, QImage.Format.Format_ARGB32)
        qi.fill(Qt.GlobalColor.transparent)
        qp = QPainter(qi)
        qp.fillRect(12, 12, 16, 16, QColor(255, 0, 0, 255))
        qp.end()
        d = fitz.open()
        pg = d.new_page(width=400, height=400)
        pg.insert_image(fitz.Rect(20, 20, 100, 100), stream=_png_bytes_from_qimage(qi))
        # Stroked rect, H-line, V-line, diagonal line, oval
        pg.draw_rect(fitz.Rect(140, 20, 220, 80), color=(1, 0, 0), width=4)
        pg.draw_line(fitz.Point(20, 150), fitz.Point(220, 150), color=(0, 0, 1), width=4)
        pg.draw_line(fitz.Point(260, 20), fitz.Point(260, 160), color=(0, 0.7, 0), width=4)
        pg.draw_line(fitz.Point(20, 200), fitz.Point(100, 260), color=(1, 0, 1), width=3)
        pg.draw_oval(fitz.Rect(140, 200, 210, 260), color=(0, 0.5, 0.5), width=3)
        # Rotated vertical text on unrotated page
        pg.insert_text((320, 300), "VERTICAL_LABEL", fontsize=16, rotate=90)
        in_path = self._write_file("edit_all.pdf", d.tobytes())
        d.close()

        self.assertTrue(self.editor.open_pdf_file(in_path))
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.editor.edit_pdf()

        # PDF-04: Extracted transparent image preserves alpha == 0 at corners
        pms = [it for it in self.editor.scene.items() if isinstance(it, editor_main.MovablePixmapItem)]
        self.assertGreaterEqual(len(pms), 6)  # 1 PNG + 5 vector shapes (including H & V lines!)
        has_transparent_corner = any(
            it.pixmap().toImage().pixelColor(0, 0).alpha() == 0
            and it.pixmap().toImage().pixelColor(it.pixmap().width() // 2, it.pixmap().height() // 2).red() > 200
            for it in pms
        )
        self.assertTrue(has_transparent_corner, "Transparent PNG lost alpha channel in edit_pdf()")

        # PDF-05: Zero residual vector ghosts left in background PDF
        self.assertEqual(len(self.editor.doc[0].get_drawings()), 0)

        # PDF-06: Vertical text keeps ~-90 deg rotation
        texts = [it for it in self.editor.scene.items() if isinstance(it, editor_main.MovableTextItem)]
        self.assertEqual(len(texts), 1)
        self.assertAlmostEqual(texts[0].rotation(), -90.0, delta=1.0)

        # PDF-06 on /Rotate 90 page: text written horizontally before rotation becomes +90 deg visually;
        # landscape text (rotate=90 before /Rotate 90) becomes 0 deg visually!
        d2 = fitz.open()
        p2 = d2.new_page(width=300, height=400)
        p2.insert_text((80, 120), "SIDEWAYS", fontsize=16)
        p2.insert_text((200, 260), "UPRIGHT_LS", fontsize=16, rotate=90)
        p2.set_rotation(90)
        rot_path = self._write_file("edit_rot_txt.pdf", d2.tobytes())
        d2.close()
        self.assertTrue(self.editor.open_pdf_file(rot_path))
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.editor.edit_pdf()
        by_text = {
            it.toPlainText(): it
            for it in self.editor.scene.items()
            if isinstance(it, editor_main.MovableTextItem)
        }
        self.assertAlmostEqual(by_text["SIDEWAYS"].rotation(), 90.0, delta=1.0)
        self.assertAlmostEqual(by_text["UPRIGHT_LS"].rotation(), 0.0, delta=1.0)

    def test_pdf09_error_guards_preserve_undo_stack_and_warn_on_partial_restore(self):
        """PDF-09: delete_current_page, add_blank_page, edit_pdf catch PyMuPDF errors before mutating undo/scene."""
        d = fitz.open()
        d.new_page()
        d.new_page()
        in_path = self._write_file("two_pg.pdf", d.tobytes())
        d.close()
        self.assertTrue(self.editor.open_pdf_file(in_path))

        # Corrupt in-memory bytes to force fitz.open() failure
        saved_good_bytes = self.editor.original_pdf_bytes
        self.editor.original_pdf_bytes = b"not a valid pdf"
        try:
            with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes), \
                 mock.patch.object(QMessageBox, "critical") as mock_crit:
                self.editor.delete_current_page()
            self.assertEqual(mock_crit.call_count, 1)
            self.assertEqual(len(self.editor.undo_stack), 0)

            with mock.patch("main.QInputDialog.getInt", return_value=(1, True)), \
                 mock.patch.object(QMessageBox, "critical") as mock_crit:
                self.editor.add_blank_page()
            self.assertEqual(mock_crit.call_count, 1)
            self.assertEqual(len(self.editor.undo_stack), 0)

            with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes), \
                 mock.patch.object(QMessageBox, "critical") as mock_crit:
                self.editor.edit_pdf()
            self.assertEqual(mock_crit.call_count, 1)
            self.assertEqual(len(self.editor.undo_stack), 0)
        finally:
            self.editor.original_pdf_bytes = saved_good_bytes

        # open_pdf_file must warn user if embedded editor_state fails restore_state()
        bad_emb = fitz.open()
        bad_emb.new_page()
        bad_emb.embfile_add("original_pdf", saved_good_bytes, filename="original.pdf")
        bad_emb.embfile_add("editor_state", json.dumps({"items": [{"type": "text"}]}).encode("utf-8"), filename="s.json")
        bad_path = self._write_file("bad_state.pdf", bad_emb.tobytes())
        bad_emb.close()
        with mock.patch.object(QMessageBox, "warning") as mock_warn:
            self.assertTrue(self.editor.open_pdf_file(bad_path))
        self.assertEqual(mock_warn.call_count, 1)


class TestPrintFontsSearchAndRuntimeFixes(PdfEngineFixesBase):
    def test_pdf10_print_pdf_out_of_range_from_page_clamps_without_indexerror(self):
        """PDF-10: Out-of-range fromPage > total_pages clamps cleanly instead of raising IndexError."""
        d = fitz.open()
        for _ in range(3):
            d.new_page(width=300, height=400)
        in_path = self._write_file("three_pg.pdf", d.tobytes())
        d.close()
        self.assertTrue(self.editor.open_pdf_file(in_path))

        printed_pdf = os.path.join(self.tmpdir.name, "clamped_print.pdf")

        def _fake_exec(dlg_self):
            pr = dlg_self.printer()
            pr.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
            pr.setOutputFileName(printed_pdf)
            pr.setPrintRange(QPrinter.PrintRange.PageRange)
            pr.setFromTo(5, 8)
            return QDialog.DialogCode.Accepted

        with mock.patch("PyQt6.QtPrintSupport.QPrintDialog.exec", _fake_exec), \
             mock.patch.object(QMessageBox, "critical") as mock_crit:
            self.editor.print_pdf()
        self.assertEqual(mock_crit.call_count, 0)
        with fitz.open(printed_pdf) as pdoc:
            self.assertEqual(len(pdoc), 1)

    def test_pdf11_find_font_file_respects_candidate_priority_on_non_windows(self):
        """PDF-11: On Linux/macOS nested font trees, _find_font_file returns highest-priority candidate, not os.walk order."""
        sub_a = os.path.join(self.tmpdir.name, "a_dir")
        sub_z = os.path.join(self.tmpdir.name, "z_dir")
        os.makedirs(sub_a, exist_ok=True)
        os.makedirs(sub_z, exist_ok=True)
        low_prio = os.path.join(sub_a, "Arial.ttf")
        high_prio = os.path.join(sub_z, "Arial-Bold.ttf")
        open(low_prio, "wb").close()
        open(high_prio, "wb").close()

        with mock.patch.object(sys, "platform", "linux"), \
             mock.patch.object(pdf_fonts, "_get_system_font_dirs", return_value=[self.tmpdir.name]):
            picked = pdf_fonts._find_font_file(["Arial-Bold.ttf", "Arial.ttf"])
        self.assertEqual(picked, high_prio)

    def test_pdf12_tst02_xmod02_upd10_xmod03_and_linux_desktop_registration(self):
        """PDF-12, TST-02, XMOD-02, UPD-10, XMOD-03, TST-08: Escaping, XDG log path, cleanup patching/RO, search strip, Linux xdg."""
        # PDF-12: Two-level Desktop Entry escaping
        esc = editor_runtime._escape_desktop_exec_arg('/opt/a\\b/"c"`d`$e%f\n')
        self.assertEqual(esc, '"/opt/a\\\\\\\\b/\\\\"c\\\\"\\\\`d\\\\`\\\\$e%%f"')

        # TST-02: Linux XDG_DATA_HOME and macOS HOME honored by get_safe_log_path
        xdg_dir = os.path.join(self.tmpdir.name, "xdg_data")
        with mock.patch.object(sys, "platform", "linux"), \
             mock.patch.dict(os.environ, {"XDG_DATA_HOME": xdg_dir}):
            p_linux = editor_runtime.get_safe_log_path("log.txt")
        self.assertEqual(p_linux, os.path.join(xdg_dir, "MinimalPDFEditor", "log.txt"))

        mac_home = os.path.join(self.tmpdir.name, "mac_home")
        with mock.patch.object(sys, "platform", "darwin"), \
             mock.patch.dict(os.environ, {"HOME": mac_home}):
            p_mac = editor_runtime.get_safe_log_path("log.txt")
        self.assertEqual(p_mac, os.path.join(mac_home, "Library", "Logs", "MinimalPDFEditor", "log.txt"))

        # XMOD-02 & UPD-10: schedule_updater_cleanup honors main/updater facade patch AND deletes read-only files
        run_dir = os.path.join(self.tmpdir.name, "MinimalPDFEditor_Updater", "run_ro_test")
        os.makedirs(run_dir, exist_ok=True)
        ro_exe = os.path.join(run_dir, "Minimal_PDF_Editor_Updater.exe")
        with open(ro_exe, "wb") as f:
            f.write(b"MZ")
        os.chmod(ro_exe, stat.S_IREAD)

        with mock.patch("main.is_safe_updater_run_dir", return_value=True) as mock_safe:
            editor_runtime.schedule_updater_cleanup(run_dir, parent=self.editor, initial_delay_ms=0, max_attempts=3)
            # Trigger timer callback deterministically
            for child in self.editor.findChildren(type(self.editor._zoom_rerender_timer)):
                if child.interval() == 500 and child.isActive():
                    child.timeout.emit()
                    child.stop()
            QApplication.processEvents()
        self.assertTrue(mock_safe.called)
        self.assertFalse(os.path.exists(run_dir), "Read-only file blocked schedule_updater_cleanup")

        # XMOD-03: perform_search("   ") strips whitespace and clears search
        d = fitz.open()
        d.new_page().insert_text((40, 40), "Hello   World")
        self.assertTrue(self.editor.open_pdf_file(self._write_file("ws.pdf", d.tobytes())))
        d.close()
        t = editor_main.MovableTextItem("A   B")
        t.setPos(50, 50)
        self.editor.scene.addItem(t)
        self.editor.perform_search("   ")
        self.assertEqual(len(self.editor.search_matches), 0)

        # TST-08: Linux .desktop + xdg-mime registration
        fake_home = os.path.join(self.tmpdir.name, "linux_home")
        os.makedirs(fake_home, exist_ok=True)

        def _fake_expanduser(p: str) -> str:
            return p.replace("~", fake_home, 1) if p.startswith("~") else p

        with mock.patch("editor.runtime.platform.system", return_value="Linux"), \
             mock.patch("editor.runtime.os.path.expanduser", side_effect=_fake_expanduser), \
             mock.patch("editor.runtime.subprocess.run") as mock_sub, \
             mock.patch.object(QMessageBox, "information"):
            self.assertTrue(editor_runtime.register_default_pdf_editor(self.editor))
        desktop_file = os.path.join(fake_home, ".local", "share", "applications", "minimal-pdf-editor.desktop")
        self.assertTrue(os.path.isfile(desktop_file))
        with open(desktop_file, "r", encoding="utf-8") as f:
            content = f.read()
        self.assertIn("MimeType=application/pdf;", content)
        self.assertIn("Exec=", content)
        mock_sub.assert_called_once_with(
            ["xdg-mime", "default", "minimal-pdf-editor.desktop", "application/pdf"],
            check=True,
        )


if __name__ == "__main__":
    unittest.main()
