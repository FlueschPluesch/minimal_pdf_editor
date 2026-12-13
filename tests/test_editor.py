import json
import logging
import os
import sys
import tempfile
import unittest
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

import _env_isolation

REPO_ROOT = _env_isolation.PROJECT_ROOT

import pymupdf as fitz
from PyQt6.QtCore import QRectF, QSettings, Qt
from PyQt6.QtGui import QColor, QImage, QPixmap
from PyQt6.QtPrintSupport import QPrinter
from PyQt6.QtWidgets import QApplication, QDialog, QMessageBox

_env_isolation.configure_isolated_qsettings()

import editor.runtime as editor_runtime
import main as editor_main
import updater


def _make_sample_pdf_bytes(
    pages=1,
    width=612.0,
    height=792.0,
    rotation=0,
    cropbox=None,
    text=None,
    with_image=False,
    repeat_image=1,
    with_vector=False,
    encryption=None,
    user_pw="",
    owner_pw="",
):
    doc = fitz.open()
    try:
        img_bytes = None
        if with_image:
            qi = QImage(40, 40, QImage.Format.Format_RGB32)
            for y in range(40):
                for x in range(40):
                    qi.setPixelColor(x, y, QColor(255, 0, 0) if y < 20 else QColor(0, 0, 255))
            from PyQt6.QtCore import QByteArray, QBuffer, QIODevice
            ba = QByteArray()
            buf = QBuffer(ba)
            buf.open(QIODevice.OpenModeFlag.WriteOnly)
            qi.save(buf, "PNG")
            img_bytes = bytes(ba.data())

        for idx in range(pages):
            p = doc.new_page(width=width, height=height)
            if cropbox is not None:
                p.set_cropbox(fitz.Rect(cropbox))
            if text:
                p.insert_text(fitz.Point(100, 120), f"{text}_{idx + 1}", fontsize=16, fontname="helvetica")
            if img_bytes:
                for rep in range(repeat_image):
                    r = fitz.Rect(100 + rep * 80, 200, 140 + rep * 80, 240)
                    p.insert_image(r, stream=img_bytes)
            if with_vector:
                p.draw_rect(fitz.Rect(200, 300, 260, 360), color=(0, 0.5, 0), fill=(0, 0.5, 0))
            if rotation:
                p.set_rotation(rotation)

        if encryption is not None:
            return doc.tobytes(encryption=encryption, user_pw=user_pw, owner_pw=owner_pw)
        return doc.tobytes()
    finally:
        doc.close()


def _find_color_bbox(pix, pred, step=2):
    xs, ys = [], []
    for y in range(0, pix.height, step):
        for x in range(0, pix.width, step):
            if pred(*pix.pixel(x, y)):
                xs.append(x)
                ys.append(y)
    return (min(xs), min(ys), max(xs), max(ys)) if xs else None


class EditorTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = _env_isolation.get_shared_qapp()
        cls._orig_default_fmt = QSettings.defaultFormat()
        cls._settings_dir = tempfile.TemporaryDirectory(prefix="mpe_test_settings_")
        QSettings.setDefaultFormat(QSettings.Format.IniFormat)
        QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, cls._settings_dir.name)

    @classmethod
    def tearDownClass(cls):
        QSettings.setDefaultFormat(cls._orig_default_fmt)
        _env_isolation.configure_isolated_qsettings()
        cls._settings_dir.cleanup()

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(prefix="mpe_test_case_")
        self.editor = editor_main.PDFEditor(skip_first_run=True)
        self.editor.settings.clear()

    def tearDown(self):
        try:
            self.editor.settings.clear()
            _env_isolation.destroy_qt_widget(self.editor)
        finally:
            self.tmpdir.cleanup()

    def _write_pdf(self, name, pdf_bytes):
        path = os.path.join(self.tmpdir.name, name)
        with open(path, "wb") as f:
            f.write(pdf_bytes)
        return path


class TestPdfExportRotationAndTransforms(EditorTestBase):
    def test_rotated_and_cropbox_pages_export_at_exact_visual_coords(self):
        """IO-01: Saving annotations to /Rotate 0/90/180/270 (with default and non-zero CropBox) lands accurately."""
        configs = [
            ("default_cb", None),
            ("offset_cb", (50, 100, 550, 750)),
        ]
        for label, cb in configs:
            for rot in (0, 90, 180, 270):
                with self.subTest(label=label, rot=rot):
                    raw_pdf = _make_sample_pdf_bytes(width=612.0, height=792.0, rotation=rot, cropbox=cb)
                    in_path = self._write_pdf(f"{label}_{rot}.pdf", raw_pdf)
                    self.assertTrue(self.editor.open_pdf_file(in_path))

                    with fitz.open("pdf", raw_pdf) as orig_doc:
                        expected_w = round(orig_doc[0].rect.width)
                        expected_h = round(orig_doc[0].rect.height)

                    # Place a filled green rect whose inner 50x50 scene box starts at visual PDF (20, 20)
                    # Inner width/height in PDF points is 50 / PDF_ZOOM (~24.0 pt) -> visual (20, 20) to (44, 44)
                    rect_pm = QPixmap(60, 60)
                    rect_pm.fill(Qt.GlobalColor.transparent)
                    rect_item = editor_main.MovablePixmapItem(rect_pm, item_type="rect")
                    rect_item.color = QColor(0, 255, 0)
                    rect_item.filled = True
                    rect_item.border_width = 2
                    rect_item.redraw()
                    rect_item.setPos(20 * editor_main.PDF_ZOOM - 5, 20 * editor_main.PDF_ZOOM - 5)
                    self.editor.scene.addItem(rect_item)

                    # Place text at visual PDF (30, 120)
                    txt = editor_main.MovableTextItem("ROT_OK", font_size=18, font_family="Arial")
                    txt.setDefaultTextColor(QColor(255, 0, 0))
                    txt.setPos(30 * editor_main.PDF_ZOOM, 120 * editor_main.PDF_ZOOM)
                    self.editor.scene.addItem(txt)

                    out_path = os.path.join(self.tmpdir.name, f"out_{label}_{rot}.pdf")
                    self.assertTrue(self.editor.save_pdf_to_path(out_path))

                    with fitz.open(out_path) as out_doc:
                        # Embedded original_pdf must remain byte-for-byte identical
                        self.assertEqual(out_doc.embfile_get("original_pdf"), raw_pdf)
                        p = out_doc[0]
                        self.assertEqual(round(p.rect.width), expected_w)
                        self.assertEqual(round(p.rect.height), expected_h)
                        pix = p.get_pixmap(matrix=fitz.Matrix(1, 1), alpha=False)
                        green_bbox = _find_color_bbox(pix, lambda r, g, b: g > 200 and r < 50 and b < 50)
                        self.assertIsNotNone(green_bbox, f"Green rect missing for {label} rot={rot}")
                        inner_pt = 50.0 / editor_main.PDF_ZOOM
                        self.assertAlmostEqual(green_bbox[0], 20, delta=4)
                        self.assertAlmostEqual(green_bbox[1], 20, delta=4)
                        self.assertAlmostEqual(green_bbox[2], 20 + inner_pt, delta=4)
                        self.assertAlmostEqual(green_bbox[3], 20 + inner_pt, delta=4)

                        red_bbox = _find_color_bbox(pix, lambda r, g, b: r > 180 and g < 80 and b < 80)
                        self.assertIsNotNone(red_bbox, f"Red text missing for {label} rot={rot}")
                        self.assertAlmostEqual(red_bbox[0], 30, delta=12)
                        self.assertAlmostEqual(red_bbox[1], 120, delta=16)

    def test_rotated_items_no_double_rotation_or_aspect_distortion(self):
        """IO-02 & UI-05: Rotated text and non-uniformly scaled rotated shapes/images export at exact canvas bounds."""
        raw_pdf = _make_sample_pdf_bytes(width=612.0, height=792.0)
        in_path = self._write_pdf("rot_items.pdf", raw_pdf)
        self.assertTrue(self.editor.open_pdf_file(in_path))

        # 1. Rotated scaled text (90 deg CW around center)
        txt = editor_main.MovableTextItem("HELLO", font_size=20, font_family="Arial")
        txt.setDefaultTextColor(QColor(255, 0, 0))
        txt.setPos(300, 300)
        txt.setTransformOriginPoint(txt.boundingRect().center())
        txt.setScale(2.0)
        txt.setRotation(90.0)
        self.editor.scene.addItem(txt)
        txt_sb = txt.sceneBoundingRect()

        # 2. Non-uniformly scaled rotated image (40x20 scaled 4x x 2x => 160x40, rotated 90 deg => 40x160!)
        qi = QImage(40, 20, QImage.Format.Format_RGB32)
        qi.fill(QColor(0, 0, 255))
        img_item = editor_main.MovablePixmapItem(QPixmap.fromImage(qi), item_type="image")
        img_item.setPos(600, 500)
        img_item.setTransformOriginPoint(img_item.boundingRect().center())
        img_item.setScaleXY(4.0, 2.0)
        img_item.setRotation(90.0)
        self.editor.scene.addItem(img_item)
        img_sb = img_item.sceneTransform().mapRect(QRectF(0.0, 0.0, 40.0, 20.0))
        # Verify UI-05: rotated 90 deg must swap visual width & height (exact 40x160, not 160x40)
        self.assertAlmostEqual(img_sb.width(), 40.0, delta=0.5)
        self.assertAlmostEqual(img_sb.height(), 160.0, delta=0.5)

        out_path = os.path.join(self.tmpdir.name, "rot_items_out.pdf")
        self.assertTrue(self.editor.save_pdf_to_path(out_path))

        with fitz.open(out_path) as out_doc:
            pix = out_doc[0].get_pixmap(matrix=fitz.Matrix(editor_main.PDF_ZOOM, editor_main.PDF_ZOOM), alpha=False)
            blue_bbox = _find_color_bbox(pix, lambda r, g, b: b > 200 and r < 50 and g < 50, step=2)
            self.assertIsNotNone(blue_bbox)
            self.assertAlmostEqual(blue_bbox[0], img_sb.left(), delta=6)
            self.assertAlmostEqual(blue_bbox[1], img_sb.top(), delta=6)
            self.assertAlmostEqual(blue_bbox[2], img_sb.right(), delta=6)
            self.assertAlmostEqual(blue_bbox[3], img_sb.bottom(), delta=6)

            red_bbox = _find_color_bbox(pix, lambda r, g, b: r > 180 and g < 80 and b < 80, step=2)
            self.assertIsNotNone(red_bbox)
            # 90 deg CW rotated text must be vertical (height > width) and start right at txt_sb.top()
            # along txt_sb.center().x() (proving zero double-rotation orbit regardless of offscreen font width)
            red_cx = (red_bbox[0] + red_bbox[2]) / 2.0
            self.assertGreater(red_bbox[3] - red_bbox[1], red_bbox[2] - red_bbox[0])
            self.assertAlmostEqual(red_cx, txt_sb.center().x(), delta=18)
            self.assertAlmostEqual(red_bbox[1], txt_sb.top(), delta=12)

    def test_unicode_text_and_comment_export_without_corruption(self):
        """IO-07: Non-Latin-1 Unicode chars (€, —, Cyrillic, CJK, ✓, Polish) export cleanly without '·'."""
        raw_pdf = _make_sample_pdf_bytes(width=612.0, height=792.0)
        in_path = self._write_pdf("unicode.pdf", raw_pdf)
        self.assertTrue(self.editor.open_pdf_file(in_path))

        sample = "AOU äöüß € — Привет 日本語 ✓ łżć"
        txt = editor_main.MovableTextItem(sample, font_size=16, font_family="Arial")
        txt.setPos(100, 100)
        self.editor.scene.addItem(txt)

        hl = editor_main.HighlightItem(QRectF(0, 0, 100, 30), QColor(255, 235, 0))
        hl.setPos(100, 260)
        self.editor.scene.addItem(hl)
        hl.set_comment("Preis: 50€ ✓ Привет")

        out_path = os.path.join(self.tmpdir.name, "unicode_out.pdf")
        self.assertTrue(self.editor.save_pdf_to_path(out_path))

        with fitz.open(out_path) as out_doc:
            extracted = out_doc[0].get_text()
            self.assertNotIn("·", extracted)
            for token in ("äöüß", "€", "—", "Привет", "日本語", "✓", "łżć", "50€"):
                self.assertIn(token, extracted)

    def test_top_edge_line_not_dropped_and_comment_zorder_respected(self):
        """IO-12: Line placed at top of page (scenePos.y < 0) is NOT dropped; comment box draws on top."""
        raw_pdf = _make_sample_pdf_bytes(width=612.0, height=792.0)
        in_path = self._write_pdf("top_edge.pdf", raw_pdf)
        self.assertTrue(self.editor.open_pdf_file(in_path))

        # Line is drawn at y=30 inside 60x60 pixmap, so placing its visible line at y=10 gives pos.y = -20!
        line_pm = QPixmap(60, 60)
        line_pm.fill(Qt.GlobalColor.transparent)
        line_item = editor_main.MovablePixmapItem(line_pm, item_type="line")
        line_item.color = QColor(0, 200, 0)
        line_item.border_width = 4
        line_item.redraw()
        line_item.setScaleXY(2.0, 2.0)
        line_item.setPos(100, -20)
        self.editor.scene.addItem(line_item)

        # TST-06: Highlight with comment box overlapping a bright red rectangle behind it (comment box must draw on top)
        hl = editor_main.HighlightItem(QRectF(0, 0, 120, 30), QColor(255, 235, 0))
        hl.setPos(100, 300)
        self.editor.scene.addItem(hl)
        hl.set_comment("TOP_COMMENT_ZORDER")
        self.editor.bring_to_front(hl)
        self.assertIsNotNone(hl.comment_box)
        cb_scene = hl.comment_box.sceneBoundingRect()

        # Place a bright red filled rect behind the comment box (z_general ~100 << z_comment ~1000)
        red_pm = QPixmap(60, 60)
        red_pm.fill(Qt.GlobalColor.transparent)
        red_rect = editor_main.MovablePixmapItem(red_pm, item_type="rect")
        red_rect.color = QColor(255, 0, 0)
        red_rect.filled = True
        red_rect.border_width = 2
        red_rect.redraw()
        red_rect.setScaleXY(max(1.0, cb_scene.width() / 50.0 + 1.0), max(1.0, cb_scene.height() / 50.0 + 1.0))
        red_rect.setPos(cb_scene.left() - 20, cb_scene.top() - 20)
        self.editor.scene.addItem(red_rect)
        self.editor.bring_to_front(red_rect)
        self.assertLess(red_rect.zValue(), hl.comment_box.zValue())

        out_path = os.path.join(self.tmpdir.name, "top_edge_out.pdf")
        self.assertTrue(self.editor.save_pdf_to_path(out_path))

        with fitz.open(out_path) as out_doc:
            pix = out_doc[0].get_pixmap(matrix=fitz.Matrix(1, 1), alpha=False)
            green_bbox = _find_color_bbox(pix, lambda r, g, b: g > 150 and r < 50 and b < 50, step=1)
            self.assertIsNotNone(green_bbox, "Top-edge line with negative scenePos.y was silently dropped!")
            # Verify comment text exported AND dark comment box (alpha 0.85 over red => r < 90) sits ON TOP of red rect
            self.assertIn("TOP_COMMENT_ZORDER", out_doc[0].get_text().replace("\n", ""))
            cb_cx = min(pix.width - 1, max(0, int((cb_scene.center().x()) / editor_main.PDF_ZOOM)))
            cb_cy = min(pix.height - 1, max(0, int((cb_scene.center().y()) / editor_main.PDF_ZOOM)))
            sample_r, sample_g, sample_b = pix.pixel(cb_cx, cb_cy)
            # Either white comment glyph or dark semi-opaque black box over red (never bright pure red r>200,g<40,b<40)
            self.assertFalse(
                sample_r > 200 and sample_g < 40 and sample_b < 40,
                f"Red rect drew on top of comment box at ({cb_cx},{cb_cy}): RGB=({sample_r},{sample_g},{sample_b})",
            )

    def test_save_handles_duplicate_embfiles_deleted_img_path_and_atomic_failure(self):
        """IO-06: Duplicate embfile names, missing item.img_path, and atomic failure preservation."""
        # Create a PDF that already has ONLY 'original_pdf' embedded
        doc = fitz.open()
        doc.new_page()
        doc.embfile_add("original_pdf", b"stale", filename="original.pdf")
        raw_pdf = doc.tobytes()
        doc.close()

        in_path = self._write_pdf("dup_emb.pdf", raw_pdf)
        self.assertTrue(self.editor.open_pdf_file(in_path))

        # Place an image whose disk img_path is deleted before saving
        ghost_img_path = os.path.join(self.tmpdir.name, "ephemeral.png")
        qi = QImage(30, 30, QImage.Format.Format_RGB32)
        qi.fill(QColor(200, 0, 200))
        qi.save(ghost_img_path, "PNG")
        pm = QPixmap(ghost_img_path)
        os.remove(ghost_img_path)

        img_item = editor_main.MovablePixmapItem(pm, img_path=ghost_img_path, item_type="image")
        img_item.setPos(120, 120)
        self.editor.scene.addItem(img_item)

        out_path = os.path.join(self.tmpdir.name, "dup_emb_out.pdf")
        self.assertTrue(self.editor.save_pdf_to_path(out_path))

        with fitz.open(out_path) as saved_doc:
            self.assertIn("original_pdf", saved_doc.embfile_names())
            self.assertIn("editor_state", saved_doc.embfile_names())
            self.assertTrue(len(saved_doc[0].get_images()) >= 1)

        # Atomic save: if os.replace fails, existing target bytes must remain intact
        sentinel = b"%PDF-1.4\nSENTINEL_INTACT"
        with open(out_path, "wb") as f:
            f.write(sentinel)
        with mock.patch("main.os.replace", side_effect=OSError("disk full")), \
             mock.patch.object(QMessageBox, "critical"):
            self.assertFalse(self.editor.save_pdf_to_path(out_path))
        with open(out_path, "rb") as f:
            self.assertEqual(f.read(), sentinel)


class TestOpenPageOpsAndEditPdf(EditorTestBase):
    def test_open_corrupt_missing_and_encrypted_pdf_preserves_state(self):
        """IO-03 & IO-05: Corrupt/missing/cancelled encrypted open preserves active doc; valid open clears undo."""
        valid_path = self._write_pdf("valid.pdf", _make_sample_pdf_bytes(text="VALID"))
        self.assertTrue(self.editor.open_pdf_file(valid_path))
        self.editor.save_to_history()
        self.assertEqual(len(self.editor.undo_stack), 1)

        # Corrupt file must not mutate current open doc
        corrupt_path = self._write_pdf("corrupt.pdf", b"not a pdf at all")
        with mock.patch.object(QMessageBox, "critical"):
            self.assertFalse(self.editor.open_pdf_file(corrupt_path))
        self.assertEqual(self.editor.original_filename, "valid")
        self.assertEqual(len(self.editor.undo_stack), 1)

        # Encrypted PDF: cancelled password returns False and keeps valid.pdf intact
        enc_bytes = _make_sample_pdf_bytes(
            text="SECRET",
            encryption=fitz.PDF_ENCRYPT_AES_256,
            user_pw="pw123",
            owner_pw="owner123",
        )
        enc_path = self._write_pdf("encrypted.pdf", enc_bytes)
        with mock.patch("main.QInputDialog.getText", return_value=("", False)):
            self.assertFalse(self.editor.open_pdf_file(enc_path))
        self.assertEqual(self.editor.original_filename, "valid")

        # Encrypted PDF: correct password succeeds and resets undo stack (IO-05 / UI-03)
        with mock.patch("main.QInputDialog.getText", return_value=("pw123", True)):
            self.assertTrue(self.editor.open_pdf_file(enc_path))
        self.assertEqual(self.editor.original_filename, "encrypted")
        self.assertEqual(len(self.editor.undo_stack), 0)
        self.assertEqual(len(self.editor.redo_stack), 0)

    def test_delete_page_garbage_collects_deleted_image_xrefs(self):
        """IO-09: Deleting a page with an image removes its image xrefs from saved PDF and embedded original_pdf."""
        doc = fitz.open()
        p0 = doc.new_page()
        qi = QImage(60, 60, QImage.Format.Format_RGB32)
        qi.fill(QColor(12, 34, 56))
        from PyQt6.QtCore import QByteArray, QBuffer, QIODevice
        ba = QByteArray()
        buf = QBuffer(ba)
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        qi.save(buf, "PNG")
        p0.insert_image(fitz.Rect(10, 10, 100, 100), stream=bytes(ba.data()))
        p1 = doc.new_page()
        p1.insert_text((50, 50), "Public Page 2")
        raw = doc.tobytes()
        doc.close()

        in_path = self._write_pdf("two_pages_img.pdf", raw)
        self.assertTrue(self.editor.open_pdf_file(in_path))

        with mock.patch.object(self.editor, "_get_current_page_index", return_value=0), \
             mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.editor.delete_current_page()

        self.assertEqual(len(self.editor.doc), 1)
        self.assertTrue(self.editor.pages_modified)

        out_path = os.path.join(self.tmpdir.name, "after_del.pdf")
        self.assertTrue(self.editor.save_pdf_to_path(out_path))

        with fitz.open(out_path) as out_doc:
            img_xrefs = [
                x for x in range(1, out_doc.xref_length())
                if out_doc.xref_get_key(x, "Subtype")[1] == "/Image"
            ]
            self.assertEqual(img_xrefs, [])
            with fitz.open("pdf", out_doc.embfile_get("original_pdf")) as orig_embedded:
                emb_imgs = [
                    x for x in range(1, orig_embedded.xref_length())
                    if orig_embedded.xref_get_key(x, "Subtype")[1] == "/Image"
                ]
                self.assertEqual(emb_imgs, [])

    def test_insert_pdf_exact_a4_shift_and_corrupt_rejection(self):
        """IO-10: insert_pdf rejects corrupt file without polluting undo_stack and shifts fractional A4 pages cleanly."""
        # Standard A4 height 841.89 pt has fractional 150-DPI height (1753.9375 -> irect 1754)
        base_pdf = _make_sample_pdf_bytes(pages=2, width=595.28, height=841.89)
        in_path = self._write_pdf("base_a4.pdf", base_pdf)
        self.assertTrue(self.editor.open_pdf_file(in_path))

        # Place text on page 2 at offset +100 from page 2 start_y
        p2_start_before = self.editor.page_rects[1]["start_y"]
        txt = editor_main.MovableTextItem("PAGE2_MARKER", font_size=14)
        txt.setPos(50, p2_start_before + 100)
        self.editor.scene.addItem(txt)

        # Corrupt insert must fail cleanly without adding to undo_stack
        corrupt_path = self._write_pdf("bad_insert.pdf", b"broken")
        with mock.patch("main.QFileDialog.getOpenFileName", return_value=(corrupt_path, "")), \
             mock.patch("main.QInputDialog.getInt", return_value=(1, True)), \
             mock.patch.object(QMessageBox, "critical"):
            self.editor.insert_pdf()
        self.assertEqual(len(self.editor.undo_stack), 0)
        self.assertEqual(len(self.editor.doc), 2)

        # Valid 5-page A4 insert after page 1 must preserve exact integer offset on page 2 (now page 7)
        insert_path = self._write_pdf("five_a4.pdf", _make_sample_pdf_bytes(pages=5, width=595.28, height=841.89))
        with mock.patch("main.QFileDialog.getOpenFileName", return_value=(insert_path, "")), \
             mock.patch("main.QInputDialog.getInt", return_value=(1, True)):
            self.editor.insert_pdf()

        self.assertEqual(len(self.editor.doc), 7)
        p7_start = self.editor.page_rects[6]["start_y"]
        texts = [it for it in self.editor.scene.items() if isinstance(it, editor_main.MovableTextItem)]
        self.assertEqual(len(texts), 1)
        self.assertEqual(texts[0].pos().y() - p7_start, 100.0)

    def test_edit_pdf_on_rotated_page_with_repeated_image(self):
        """IO-13 & VER-01: edit_pdf extracts text, ALL occurrences of repeated images, and vectors on /Rotate 90."""
        raw = _make_sample_pdf_bytes(
            width=612.0, height=792.0, rotation=90, text="EDITME", with_image=True, repeat_image=2, with_vector=True
        )
        in_path = self._write_pdf("edit_rot90.pdf", raw)
        self.assertTrue(self.editor.open_pdf_file(in_path))

        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.editor.edit_pdf()

        text_items = [it for it in self.editor.scene.items() if isinstance(it, editor_main.MovableTextItem)]
        img_items = [it for it in self.editor.scene.items() if isinstance(it, editor_main.MovablePixmapItem)]
        self.assertGreaterEqual(len(text_items), 1)
        # 2 repeated image placements + 1 vector graphic item => >= 3 image items
        self.assertGreaterEqual(len(img_items), 3)
        # On /Rotate 90 of 612x792 (visual 792x612), text originally at (100,120) maps near visual x ~ 672
        self.assertGreater(text_items[0].pos().x(), 600 * editor_main.PDF_ZOOM)
        # UI-24: all extracted items must have z >= 100 (above highlights)
        for it in text_items + img_items:
            self.assertGreaterEqual(it.zValue(), 100.0)


class TestPrintSessionCliFilenamesAndOs(EditorTestBase):
    def test_print_pdf_respects_page_range_orientation_and_margin_origin(self):
        """IO-08: print_pdf honors PageRange, sets landscape orientation, fixes double-margin shift, restores selection."""
        doc = fitz.open()
        doc.new_page(width=595, height=842)  # Page 1 Portrait
        doc.new_page(width=842, height=595)  # Page 2 Landscape
        doc.new_page(width=595, height=842)  # Page 3 Portrait
        in_path = self._write_pdf("mixed_orient.pdf", doc.tobytes())
        doc.close()
        self.assertTrue(self.editor.open_pdf_file(in_path))

        txt = editor_main.MovableTextItem("PRINT_SEL")
        txt.setPos(50, 50)
        self.editor.scene.addItem(txt)
        txt.setSelected(True)

        printed_pdf = os.path.join(self.tmpdir.name, "printed_out.pdf")
        captured_targets = []
        orig_render = self.editor.scene.render

        def _spy_render(painter, target, source, *args, **kwargs):
            captured_targets.append(QRectF(target))
            return orig_render(painter, target, source, *args, **kwargs)

        def _fake_dialog_exec(dlg_self):
            pr = dlg_self.printer()
            pr.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
            pr.setOutputFileName(printed_pdf)
            pr.setPrintRange(QPrinter.PrintRange.PageRange)
            pr.setFromTo(2, 2)  # Only print Page 2 (Landscape)
            return QDialog.DialogCode.Accepted

        with mock.patch("PyQt6.QtPrintSupport.QPrintDialog.exec", _fake_dialog_exec), \
             mock.patch.object(self.editor.scene, "render", side_effect=_spy_render):
            self.editor.print_pdf()

        # Selection restored
        self.assertTrue(txt.isSelected())
        # Target rect must start at (0, 0) for non-fullPage printer (no double-margin shift!)
        self.assertEqual(len(captured_targets), 1)
        self.assertEqual(captured_targets[0].x(), 0.0)
        self.assertEqual(captured_targets[0].y(), 0.0)

        # Printed PDF must have ONLY 1 page and be Landscape (width > height)
        with fitz.open(printed_pdf) as pdoc:
            self.assertEqual(len(pdoc), 1)
            self.assertGreater(pdoc[0].rect.width, pdoc[0].rect.height)

    def test_restore_state_propagates_failure_to_session_restore(self):
        """IO-11: Malformed state JSON causes restore_state() -> False and restore_editor_session() -> False."""
        self.assertFalse(self.editor.restore_state("{not valid json"))
        with self.assertRaises(json.JSONDecodeError):
            self.editor.restore_state("{not valid json", raise_on_error=True)

        sess_dir = os.path.join(self.tmpdir.name, "session_corrupt")
        os.makedirs(os.path.join(sess_dir, "pdfs"), exist_ok=True)
        raw = _make_sample_pdf_bytes()
        import hashlib
        h = hashlib.sha256(raw).hexdigest()
        with open(os.path.join(sess_dir, "pdfs", f"{h}.pdf"), "wb") as f:
            f.write(raw)
        with open(os.path.join(sess_dir, "session.json"), "w", encoding="utf-8") as f:
            json.dump({
                "schema_version": 1,
                "has_document": True,
                "original_pdf_hash": h,
                "items_state_json": "{corrupt_items",
            }, f)

        self.assertFalse(updater.restore_editor_session(self.editor, sess_dir))

    def test_smart_filename_generation_edge_cases(self):
        """IO-17: _build_save_filename handles HighlightItem, pages_modified, ISO dates, numeric prefixes, and _M.pdf."""
        self.editor.add_date_to_filename = True

        # ISO-8601 date must NOT be duplicated
        self.editor.original_filename = "2026-04-12_Invoice"
        self.assertEqual(self.editor._build_save_filename(), "2026-04-12_Invoice.pdf")

        # Version prefix 1.2_Spec and invalid date 99-99_Report MUST receive date prefix
        self.editor.original_filename = "1.2_Spec"
        self.assertRegex(self.editor._build_save_filename(), r"^\d{2}_\d{2}_\d{4}_1\.2_Spec\.pdf$")
        self.editor.original_filename = "99-99_Report"
        self.assertRegex(self.editor._build_save_filename(), r"^\d{2}_\d{2}_\d{4}_99-99_Report\.pdf$")

        # _M.pdf and _MS.pdf must never strip to empty stem '.pdf'
        self.editor.add_date_to_filename = False
        self.editor.original_filename = "_M"
        self.assertEqual(self.editor._build_save_filename(), "_M.pdf")
        self.editor.original_filename = "_MS"
        self.assertEqual(self.editor._build_save_filename(), "_MS.pdf")

        # HighlightItem-only modification must append _M
        self.editor.original_filename = "Doc"
        hl = editor_main.HighlightItem(QRectF(0, 0, 50, 20), QColor(255, 235, 0))
        self.editor.scene.addItem(hl)
        self.assertEqual(self.editor._build_save_filename(), "Doc_M.pdf")
        self.editor.scene.removeItem(hl)

        # pages_modified flag alone must append _M
        self.editor.pages_modified = True
        self.assertEqual(self.editor._build_save_filename(), "Doc_M.pdf")

    def test_cli_path_resolution_and_cleanup_safety(self):
        """IO-04 & IO-18: Preserve single quotes, reject dirs, and reject unsafe --cleanup-updater paths."""
        # Single-quoted filename is valid and must NOT be stripped
        quoted_file = self._write_pdf("'Draft'.pdf", _make_sample_pdf_bytes())
        self.assertEqual(editor_main.resolve_startup_pdf_path([quoted_file]), os.path.abspath(quoted_file))
        self.assertEqual(editor_main.resolve_startup_pdf_path([f'"{quoted_file}"']), os.path.abspath(quoted_file))

        # Directory ending with .pdf must be rejected
        dir_pdf = os.path.join(self.tmpdir.name, "folder.pdf")
        os.makedirs(dir_pdf, exist_ok=True)
        self.assertIsNone(editor_main.resolve_startup_pdf_path([dir_pdf]))

        # schedule_updater_cleanup must refuse to delete arbitrary directories outside MinimalPDFEditor_Updater
        victim_dir = os.path.join(self.tmpdir.name, "important_user_dir")
        os.makedirs(victim_dir, exist_ok=True)
        editor_main.schedule_updater_cleanup(victim_dir, parent=self.editor, initial_delay_ms=0)
        QApplication.processEvents()
        self.assertTrue(os.path.isdir(victim_dir))

    def test_logging_utf8_roundtrip_and_empty_localappdata(self):
        """IO-15, IO-16 & TST-03: UTF-8 logging with umlauts/Cyrillic reads cleanly; empty LOCALAPPDATA stays isolated."""
        with mock.patch.object(sys, "platform", "win32"), \
             mock.patch.dict(os.environ, {"LOCALAPPDATA": ""}), \
             mock.patch("editor.runtime.os.path.expanduser", return_value=self.tmpdir.name):
            safe_path = editor_main.get_safe_log_path("test_log.txt")
            self.assertTrue(os.path.isabs(safe_path))
            self.assertTrue(safe_path.startswith(self.tmpdir.name))

        tmp_log = os.path.join(self.tmpdir.name, "utf8_log.txt")
        old_log_path = editor_main.LOG_PATH
        old_runtime_log_path = editor_runtime.LOG_PATH
        old_last_configured = editor_runtime._LAST_CONFIGURED_LOG_PATH
        old_handlers = list(logging.getLogger().handlers)
        try:
            editor_main.configure_logging(tmp_log)
            editor_main.logger.info("Pfad: C:\\Users\\Müller\\Rechnung_Привет_€.pdf")
            for h in logging.getLogger().handlers:
                h.flush()
            with open(tmp_log, "r", encoding="utf-8") as f:
                content = f.read()
            self.assertIn("Müller", content)
            self.assertIn("Привет", content)
            self.assertIn("€", content)
        finally:
            root = logging.getLogger()
            for h in list(root.handlers):
                try:
                    h.close()
                except Exception:
                    pass
                root.removeHandler(h)
            for h in old_handlers:
                root.addHandler(h)
            editor_main.LOG_PATH = old_log_path
            editor_runtime.LOG_PATH = old_runtime_log_path
            editor_runtime._LAST_CONFIGURED_LOG_PATH = old_last_configured

    def test_os_registration_safety_and_desktop_escaping(self):
        """IO-14 & IO-20: Desktop Entry escaping, Windows non-frozen skips Applications\\python.exe, first_run retry."""
        escaped = editor_main._escape_desktop_exec_arg('/opt/My "App"/bin/$test%1\nExec=evil')
        self.assertNotIn("\n", escaped)
        self.assertIn('\\"', escaped)
        self.assertIn("\\$", escaped)
        self.assertIn("%%", escaped)

        # Windows non-frozen registration must NOT write Applications\python.exe
        created_keys = []
        set_values_ex = []

        class _FakeKey:
            def __init__(self, path):
                self.path = path
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        def _fake_create_key(root, subkey):
            full = f"{root.path}\\{subkey}" if isinstance(root, _FakeKey) else subkey
            created_keys.append(full)
            return _FakeKey(full)

        def _fake_set_value_ex(key, name, reserved, vtype, val):
            set_values_ex.append((key.path, name, vtype, val))

        fake_winreg = mock.MagicMock()
        fake_winreg.HKEY_CURRENT_USER = "HKCU"
        fake_winreg.REG_SZ = 1
        fake_winreg.REG_NONE = 0
        fake_winreg.KEY_ALL_ACCESS = 0xF003F
        fake_winreg.OpenKey.side_effect = OSError("not found")
        fake_winreg.CreateKey.side_effect = _fake_create_key
        fake_winreg.SetValueEx.side_effect = _fake_set_value_ex

        fake_shell32 = mock.MagicMock()
        with mock.patch("main.platform.system", return_value="Windows"), \
             mock.patch("main.winreg", fake_winreg), \
             mock.patch("ctypes.WinDLL", return_value=fake_shell32, create=True), \
             mock.patch.object(sys, "frozen", False, create=True), \
             mock.patch.object(QMessageBox, "information"):
            self.assertTrue(self.editor.set_as_default_pdf_editor())
        fake_shell32.SHChangeNotify.assert_called_once()

        self.assertFalse(any("Applications\\python.exe" in k for k in created_keys))
        progid_entries = [e for e in set_values_ex if e[1] == "MinimalPDFEditor.AssocFile.PDF"]
        self.assertTrue(progid_entries)
        for _path, _name, vtype, val in progid_entries:
            self.assertEqual(vtype, fake_winreg.REG_NONE)
            self.assertEqual(val, b"")

        # check_first_run must NOT persist asked_for_default=True when registration fails
        self.editor.settings.setValue("asked_for_default", False)
        self.editor.show()
        QApplication.processEvents()
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes) as mock_q, \
             mock.patch.object(self.editor, "set_as_default_pdf_editor", return_value=False) as mock_reg:
            self.editor.check_first_run()
        mock_q.assert_called_once()
        mock_reg.assert_called_once()
        self.assertFalse(self.editor.settings.value("asked_for_default", False, type=bool))


class TestUiRegressionCore(EditorTestBase):
    def test_duplicate_highlight_with_comment_and_shortcuts(self):
        """UI-01, UI-04, UI-08: Duplicate commented highlight succeeds; Ctrl+Z/Ctrl+Y survive setText; CommentBox non-selectable."""
        raw = _make_sample_pdf_bytes()
        self.assertTrue(self.editor.open_pdf_file(self._write_pdf("ui.pdf", raw)))

        hl = editor_main.HighlightItem(QRectF(0, 0, 80, 30), QColor(255, 235, 0))
        hl.setPos(50, 50)
        self.editor.scene.addItem(hl)
        hl.set_comment("Note 1")
        self.assertFalse(bool(hl.comment_box.flags() & hl.comment_box.GraphicsItemFlag.ItemIsSelectable))

        hl.setSelected(True)
        self.editor.duplicate_selected()
        highlights = [it for it in self.editor.scene.items() if isinstance(it, editor_main.HighlightItem)]
        self.assertEqual(len(highlights), 2)
        self.assertTrue(all(h.comment_box is not None and h.comment_line is not None for h in highlights))

        # Dedicated QShortcut must remain bound even after update_undo_redo_buttons changes button labels
        self.editor.update_undo_redo_buttons()
        self.assertEqual(self.editor.shortcut_undo.key().toString(), "Ctrl+Z")
        self.assertEqual(self.editor.shortcut_redo.key().toString(), "Ctrl+Y")

    def test_load_pdf_cancels_active_tool_safely_and_search_rotated(self):
        """UI-02, UI-14: Active tool cancelled cleanly across load_pdf(); rotated PDF search transforms hits."""
        raw = _make_sample_pdf_bytes(width=612.0, height=792.0, rotation=90, text="FINDME")
        path = self._write_pdf("search_rot90.pdf", raw)
        self.assertTrue(self.editor.open_pdf_file(path))

        self.editor.set_tool("rect")
        self.assertIsNotNone(self.editor.ghost_item)
        # Re-opening / reloading must cancel active tool and clear dangling C++ ref
        self.editor.load_pdf()
        self.assertIsNone(self.editor.ghost_item)
        self.assertIsNone(self.editor.current_tool)

        self.editor.perform_search("FINDME")
        self.assertEqual(len(self.editor.search_matches), 1)
        m = self.editor.search_matches[0]
        self.assertGreaterEqual(m["item"].zValue(), 5000.0)
        # Visual x on rot=90 of 612x792 should be near 672 * PDF_ZOOM (> 600 * PDF_ZOOM)
        self.assertGreater(m["scene_rect"].left(), 600 * editor_main.PDF_ZOOM)


if __name__ == "__main__":
    unittest.main()
