import os
import sys
import tempfile
import unittest
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

import _env_isolation

import pymupdf as fitz
from PyQt6.QtCore import QBuffer, QByteArray, QIODevice, QRectF, QSettings, Qt
from PyQt6.QtGui import QColor, QImage, QPainter, QPixmap
from PyQt6.QtWidgets import QApplication, QMessageBox

_env_isolation.configure_isolated_qsettings()

import editor.pdf_fonts as pdf_fonts
import main as editor_main


def _png_bytes_from_qimage(qimg: QImage) -> bytes:
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    qimg.save(buf, "PNG")
    return bytes(ba.data())


def _count_pixels(pix, pred, rect=None):
    x0 = 0 if rect is None else max(0, int(rect[0]))
    y0 = 0 if rect is None else max(0, int(rect[1]))
    x1 = pix.width if rect is None else min(pix.width, int(rect[2]))
    y1 = pix.height if rect is None else min(pix.height, int(rect[3]))
    n = pix.n
    buf = pix.samples
    stride = pix.stride
    total = 0
    for y in range(y0, y1):
        row = y * stride
        for x in range(x0, x1):
            idx = row + x * n
            if pred(buf[idx], buf[idx + 1], buf[idx + 2]):
                total += 1
    return total


def _color_bbox(pix, pred):
    w, h, n = pix.width, pix.height, pix.n
    buf = pix.samples
    stride = pix.stride
    min_x, min_y, max_x, max_y = w, h, -1, -1
    for y in range(h):
        row = y * stride
        for x in range(w):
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


def _make_quadrant_png_bytes(width=100, height=40) -> bytes:
    """Create asymmetric 4-quadrant PNG: TL=RED, TR=GREEN, BL=BLUE, BR=YELLOW."""
    qi = QImage(width, height, QImage.Format.Format_RGB888)
    qp = QPainter(qi)
    hw, hh = width // 2, height // 2
    qp.fillRect(0, 0, hw, hh, QColor(255, 0, 0))
    qp.fillRect(hw, 0, width - hw, hh, QColor(0, 255, 0))
    qp.fillRect(0, hh, hw, height - hh, QColor(0, 0, 255))
    qp.fillRect(hw, hh, width - hw, height - hh, QColor(255, 255, 0))
    qp.end()
    return _png_bytes_from_qimage(qi)


class PdfEngineR2Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = _env_isolation.get_shared_qapp()
        cls._orig_default_fmt = QSettings.defaultFormat()
        cls._settings_dir = tempfile.TemporaryDirectory(prefix="mpe_pdf_r2_settings_")
        QSettings.setDefaultFormat(QSettings.Format.IniFormat)
        QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, cls._settings_dir.name)

    @classmethod
    def tearDownClass(cls):
        QSettings.setDefaultFormat(cls._orig_default_fmt)
        _env_isolation.configure_isolated_qsettings()
        cls._settings_dir.cleanup()

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(prefix="mpe_pdf_r2_case_")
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


class TestPdfEngineRound2Fixes(PdfEngineR2Base):
    def test_r2_pdf01_ensure_page_font_avoids_existing_mpef_collision(self):
        """R2-PDF-01: Saving onto a flattened PDF with existing /MPEF0 allocates a new font name without glyph loss."""
        d = fitz.open()
        pg = d.new_page(width=400, height=300)
        chain_cour = pdf_fonts._resolve_unicode_font_chain("Courier New")
        pdf_fonts._write_unicode_line(pg, 50, 60, "SavedEarlier", chain_cour, 18, (0, 0, 0), page_font_cache={})
        in_path = self._write_file("flattened_mpef0.pdf", d.tobytes())
        d.close()

        self.assertTrue(self.editor.open_pdf_file(in_path))
        ti = editor_main.MovableTextItem("中文测试", font_size=18, font_family="Arial")
        ti.setDefaultTextColor(QColor(255, 0, 0))
        ti.setPos(80, 220)
        self.editor.scene.addItem(ti)

        out_path = os.path.join(self.tmpdir.name, "flattened_mpef0_out.pdf")
        self.assertTrue(self.editor.save_pdf_to_path(out_path))

        with fitz.open(out_path) as out_d:
            op = out_d[0]
            extracted = op.get_text()
            self.assertIn("SavedEarlier", extracted)
            self.assertIn("中文测试", extracted)
            self.assertNotIn("\x00", extracted)
            font_names = {f[4] for f in op.get_fonts()}
            self.assertGreaterEqual(len(font_names), 2)
            self.assertIn("MPEF0", font_names)
            pix = op.get_pixmap(matrix=fitz.Matrix(1, 1), alpha=False)
            red_px = _count_pixels(pix, lambda r, g, b: r > 180 and g < 80 and b < 80)
            self.assertGreater(red_px, 50)

    def test_r2_pdf02_normalize_preserves_links_annots_and_widgets_on_rotated_cropped_and_nzmb(self):
        """R2-PDF-02: Links, annotations, highlight QuadPoints, and AcroForm widgets stay aligned after normalization."""
        cases = [
            ("cropped", (0, 0, 600, 800), (50, 100, 550, 700)),
            ("nzmb_cropped", (50, 100, 650, 900), (100, 200, 550, 750)),
        ]
        for label, mb, cb in cases:
            for rot in (90, 180, 270):
                with self.subTest(case=label, rot=rot):
                    doc = fitz.open()
                    p = doc.new_page(width=mb[2] - mb[0], height=mb[3] - mb[1])
                    if mb != (0, 0, mb[2], mb[3]):
                        p.set_mediabox(fitz.Rect(*mb))
                    p.insert_text(fitz.Point(150, 250), "CLICK_HERE", fontsize=18)
                    p.insert_link(
                        {"kind": fitz.LINK_URI, "from": fitz.Rect(140, 230, 300, 270), "uri": "https://example.com"}
                    )
                    p.add_text_annot(fitz.Point(170, 320), "Note content")
                    p.add_highlight_annot(fitz.Rect(140, 230, 300, 270))
                    w = fitz.Widget()
                    w.field_name = "field1"
                    w.field_type = fitz.PDF_WIDGET_TYPE_TEXT
                    w.field_value = "val"
                    w.rect = fitz.Rect(150, 380, 300, 410)
                    p.add_widget(w)
                    p.set_cropbox(fitz.Rect(*cb))
                    p.set_rotation(rot)
                    raw = doc.tobytes()
                    doc.close()

                    with fitz.open("pdf", raw) as orig:
                        op = orig[0]
                        rm = op.rotation_matrix
                        exp_link = fitz.Rect(op.get_links()[0]["from"])
                        exp_annots = {a.type[1]: fitz.Rect(a.rect) * rm for a in op.annots()}
                        exp_widget = fitz.Rect(next(op.widgets()).rect) * rm
                        exp_rect = fitz.Rect(op.rect)

                    in_path = self._write_file(f"annots_{label}_{rot}.pdf", raw)
                    self.assertTrue(self.editor.open_pdf_file(in_path))
                    out_path = os.path.join(self.tmpdir.name, f"annots_{label}_{rot}_out.pdf")
                    self.assertTrue(self.editor.save_pdf_to_path(out_path))

                    with fitz.open(out_path) as saved:
                        sp = saved[0]
                        self.assertEqual(sp.rotation, 0)
                        self.assertAlmostEqual(sp.rect.width, exp_rect.width, delta=1.0)
                        self.assertAlmostEqual(sp.rect.height, exp_rect.height, delta=1.0)

                        links = sp.get_links()
                        self.assertEqual(len(links), 1)
                        self.assertEqual(links[0].get("uri"), "https://example.com")
                        got_link = fitz.Rect(links[0]["from"])
                        for attr in ("x0", "y0", "x1", "y1"):
                            self.assertAlmostEqual(getattr(got_link, attr), getattr(exp_link, attr), delta=1.5)

                        got_annots = {a.type[1]: fitz.Rect(a.rect) for a in sp.annots()}
                        for atype, exp_r in exp_annots.items():
                            self.assertIn(atype, got_annots)
                            for attr in ("x0", "y0", "x1", "y1"):
                                self.assertAlmostEqual(
                                    getattr(got_annots[atype], attr), getattr(exp_r, attr), delta=2.0
                                )

                        got_widgets = list(sp.widgets())
                        self.assertEqual(len(got_widgets), 1)
                        self.assertEqual(got_widgets[0].field_name, "field1")
                        for attr in ("x0", "y0", "x1", "y1"):
                            self.assertAlmostEqual(
                                getattr(got_widgets[0].rect, attr), getattr(exp_widget, attr), delta=1.5
                            )

    def test_r2_pdf03_edit_pdf_z_order_keeps_text_above_vectors_and_images(self):
        """R2-PDF-03: edit_pdf places vectors at bottom, images middle, texts on top so text is never buried."""
        doc = fitz.open()
        p = doc.new_page(width=400, height=300)
        p.draw_rect(fitz.Rect(20, 20, 380, 70), color=(0, 0, 0.8), fill=(0, 0, 0.8), width=1)
        p.insert_text(fitz.Point(40, 52), "INVOICE HEADER", fontsize=20, color=(1, 1, 1))
        img_q = QImage(360, 60, QImage.Format.Format_RGB888)
        img_q.fill(QColor(150, 230, 150))
        p.insert_image(fitz.Rect(20, 100, 380, 160), stream=_png_bytes_from_qimage(img_q))
        p.insert_text(fitz.Point(40, 138), "TEXT OVER IMAGE", fontsize=18, color=(0, 0, 0))
        in_path = self._write_file("zorder_edit.pdf", doc.tobytes())
        doc.close()

        self.assertTrue(self.editor.open_pdf_file(in_path))
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.editor.edit_pdf()

        texts = [it for it in self.editor.scene.items() if isinstance(it, editor_main.MovableTextItem)]
        pms = [it for it in self.editor.scene.items() if isinstance(it, editor_main.MovablePixmapItem)]
        self.assertEqual(len(texts), 2)
        self.assertGreaterEqual(len(pms), 2)
        self.assertGreater(min(t.zValue() for t in texts), max(pm.zValue() for pm in pms))

        out_path = os.path.join(self.tmpdir.name, "zorder_edit_out.pdf")
        self.assertTrue(self.editor.save_pdf_to_path(out_path))
        with fitz.open(out_path) as out_d:
            pix = out_d[0].get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
            white_in_blue = _count_pixels(
                pix, lambda r, g, b: r > 200 and g > 200 and b > 200, rect=(80, 50, 480, 130)
            )
            black_in_green = _count_pixels(
                pix, lambda r, g, b: r < 50 and g < 50 and b < 50, rect=(80, 210, 480, 310)
            )
            self.assertGreater(white_in_blue, 100)
            self.assertGreater(black_in_green, 100)

    def test_r2_pdf04_edit_pdf_preserves_vectors_inside_text_and_image_bboxes(self):
        """R2-PDF-04: Step-1 text/image redaction passes graphics=NONE so underlines/highlights/overlays survive."""
        doc = fitz.open()
        p = doc.new_page(width=400, height=300)
        p.draw_rect(fitz.Rect(52, 46, 150, 62), color=None, fill=(1.0, 1.0, 0.0), width=0)
        p.draw_line(fitz.Point(52, 61), fitz.Point(150, 61), color=(1.0, 0.0, 0.0), width=2.0)
        p.draw_line(fitz.Point(52, 53), fitz.Point(150, 53), color=(0.0, 0.0, 1.0), width=2.0)
        p.insert_text(fitz.Point(50, 60), "UNDERLINED_WORD", fontsize=20, color=(0, 0, 0))
        img_q = QImage(100, 100, QImage.Format.Format_RGB888)
        img_q.fill(QColor(220, 220, 220))
        p.insert_image(fitz.Rect(50, 100, 200, 250), stream=_png_bytes_from_qimage(img_q))
        p.draw_circle(fitz.Point(125, 175), 30, color=(1, 0, 0), width=4)
        in_path = self._write_file("vectors_under_text.pdf", doc.tobytes())
        doc.close()

        self.assertTrue(self.editor.open_pdf_file(in_path))
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.editor.edit_pdf()

        # Expect at least 3 pixmap items: 1 raster image + 2 extracted vector groups (text-area vectors + red circle)
        pms = [it for it in self.editor.scene.items() if isinstance(it, editor_main.MovablePixmapItem)]
        self.assertGreaterEqual(len(pms), 3)

        # Verify the extracted vector graphics carry red (underline/circle), blue (strikethrough), and yellow (highlight)
        has_yellow = False
        has_blue = False
        has_red = False
        for pm_item in pms:
            qimg = pm_item.pixmap().toImage().convertToFormat(QImage.Format.Format_RGBA8888)
            for y in range(0, qimg.height(), 2):
                for x in range(0, qimg.width(), 2):
                    c = qimg.pixelColor(x, y)
                    if c.alpha() > 100:
                        if c.red() > 200 and c.green() > 200 and c.blue() < 60:
                            has_yellow = True
                        if c.blue() > 180 and c.red() < 60 and c.green() < 60:
                            has_blue = True
                        if c.red() > 180 and c.green() < 60 and c.blue() < 60:
                            has_red = True
        self.assertTrue(has_yellow, "Yellow vector highlight behind text was wiped before vector extraction")
        self.assertTrue(has_blue, "Blue vector strikethrough was wiped before vector extraction")
        self.assertTrue(has_red, "Red vector underline / circle was wiped before vector extraction")

    def test_r2_pdf05_owner_only_and_user_vs_owner_encryption_preservation(self):
        """R2-PDF-05: Owner-only encryption & user-level permission restrictions survive edits, page ops, and saves."""
        # 1. Owner-password-only PDF across all 4 ciphers + page ops + edit_pdf + save
        for label, enc_mode in (
            ("aes256", fitz.PDF_ENCRYPT_AES_256),
            ("aes128", fitz.PDF_ENCRYPT_AES_128),
            ("rc4_128", fitz.PDF_ENCRYPT_RC4_128),
            ("rc4_40", fitz.PDF_ENCRYPT_RC4_40),
        ):
            with self.subTest(owner_only=label):
                d = fitz.open()
                d.new_page(width=300, height=400).insert_text((40, 60), f"OWNER_ONLY_{label}", fontsize=14)
                raw = d.tobytes(
                    encryption=enc_mode,
                    user_pw="",
                    owner_pw="owner_secret!",
                    permissions=fitz.PDF_PERM_PRINT,
                )
                d.close()
                in_path = self._write_file(f"owner_only_{label}.pdf", raw)

                self.assertTrue(self.editor.open_pdf_file(in_path))
                self.assertIsNone(self.editor.pdf_password)
                self.assertTrue(self.editor.pdf_owner_only_encrypted)
                self.assertEqual(self.editor.pdf_encryption_method, enc_mode)
                self.assertEqual(self.editor.pdf_auth_level, 0)

                with mock.patch("main.QInputDialog.getInt", return_value=(1, True)):
                    self.editor.add_blank_page()
                with mock.patch.object(self.editor, "_get_current_page_index", return_value=1), \
                     mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
                    self.editor.delete_current_page()
                with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
                    self.editor.edit_pdf()

                out_path = os.path.join(self.tmpdir.name, f"owner_only_{label}_out.pdf")
                self.assertTrue(self.editor.save_pdf_to_path(out_path))

                with fitz.open(out_path) as saved:
                    self.assertFalse(saved.needs_pass)
                    self.assertTrue(bool((saved.metadata or {}).get("encryption")))
                    self.assertEqual(pdf_fonts.detect_pdf_encryption_method(saved), enc_mode)
                    self.assertTrue(bool(saved.permissions & fitz.PDF_PERM_PRINT))
                    self.assertFalse(bool(saved.permissions & fitz.PDF_PERM_COPY))
                    self.assertFalse(bool(saved.permissions & fitz.PDF_PERM_MODIFY))
                    self.assertEqual(saved.authenticate("owner_secret!"), 4)

        # Fallback path: owner_only flag active even if working bytes lost original /Encrypt dict
        d_plain = fitz.open()
        d_plain.new_page()
        self.editor.original_pdf_bytes = d_plain.tobytes()
        d_plain.close()
        self.editor.pdf_password = None
        self.editor.pdf_owner_only_encrypted = True
        self.editor.pdf_encryption_method = fitz.PDF_ENCRYPT_AES_256
        self.editor.pdf_permissions = fitz.PDF_PERM_PRINT
        fb_out = os.path.join(self.tmpdir.name, "owner_only_fallback.pdf")
        self.assertTrue(self.editor.save_pdf_to_path(fb_out))
        with fitz.open(fb_out) as fb_doc:
            self.assertFalse(fb_doc.needs_pass)
            self.assertEqual(pdf_fonts.detect_pdf_encryption_method(fb_doc), fitz.PDF_ENCRYPT_AES_256)
            self.assertFalse(bool(fb_doc.permissions & fitz.PDF_PERM_COPY))
            self.assertFalse(bool(fb_doc.permissions & fitz.PDF_PERM_MODIFY))

        # 2. User+Owner PDF unlocked with user_pw MUST preserve restricted permissions (auth_rc == 2, NOT 6!)
        d_uo = fitz.open()
        d_uo.new_page().insert_text((40, 60), "RESTRICTED_USER")
        uo_raw = d_uo.tobytes(
            encryption=fitz.PDF_ENCRYPT_AES_256,
            user_pw="user_pw!",
            owner_pw="owner_pw!",
            permissions=fitz.PDF_PERM_PRINT,
        )
        d_uo.close()
        uo_path = self._write_file("user_owner.pdf", uo_raw)

        with mock.patch("main.QInputDialog.getText", return_value=("user_pw!", True)):
            self.assertTrue(self.editor.open_pdf_file(uo_path))
        self.assertEqual(self.editor.pdf_auth_level, 2)
        self.assertFalse(self.editor.pdf_owner_only_encrypted)

        uo_out = os.path.join(self.tmpdir.name, "user_owner_out.pdf")
        self.assertTrue(self.editor.save_pdf_to_path(uo_out))
        with fitz.open(uo_out) as saved_uo:
            self.assertTrue(saved_uo.needs_pass)
            rc = saved_uo.authenticate("user_pw!")
            self.assertEqual(rc, 2)
            self.assertTrue(bool(saved_uo.permissions & fitz.PDF_PERM_PRINT))
            self.assertFalse(bool(saved_uo.permissions & fitz.PDF_PERM_COPY))
            self.assertFalse(bool(saved_uo.permissions & fitz.PDF_PERM_MODIFY))

        # 3. Same PDF unlocked with owner_pw keeps owner privilege (auth_rc >= 4)
        with mock.patch("main.QInputDialog.getText", return_value=("owner_pw!", True)):
            self.assertTrue(self.editor.open_pdf_file(uo_path))
        self.assertGreaterEqual(self.editor.pdf_auth_level, 4)
        uo_own_out = os.path.join(self.tmpdir.name, "user_owner_ownerauth_out.pdf")
        self.assertTrue(self.editor.save_pdf_to_path(uo_own_out))
        with fitz.open(uo_own_out) as saved_own:
            self.assertGreaterEqual(saved_own.authenticate("owner_pw!"), 4)

        # 4. Opening unencrypted PDF clears all 5 encryption attributes cleanly
        d_u = fitz.open()
        d_u.new_page()
        plain_path = self._write_file("plain_reset.pdf", d_u.tobytes())
        d_u.close()
        self.assertTrue(self.editor.open_pdf_file(plain_path))
        self.assertIsNone(self.editor.pdf_password)
        self.assertIsNone(self.editor.pdf_encryption_method)
        self.assertIsNone(self.editor.pdf_permissions)
        self.assertEqual(self.editor.pdf_auth_level, 0)
        self.assertFalse(self.editor.pdf_owner_only_encrypted)

    def test_r2_pdf06_edit_pdf_premultiplied_alpha_no_darkening(self):
        """R2-PDF-06: Semi-transparent /SMask images and vector fills do not double-premultiply/darken."""
        doc = fitz.open()
        p = doc.new_page(width=300, height=300)
        # 50%-opacity white vector rect + 50%-opacity yellow vector rect
        p.draw_rect(fitz.Rect(20, 20, 100, 100), color=None, fill=(1.0, 1.0, 1.0), fill_opacity=0.5, width=0)
        p.draw_rect(fitz.Rect(140, 20, 220, 100), color=None, fill=(1.0, 1.0, 0.0), fill_opacity=0.5, width=0)
        # 50%-opacity white RGBA PNG + 50%-opacity yellow RGBA PNG
        white50 = QImage(40, 40, QImage.Format.Format_RGBA8888)
        white50.fill(QColor(255, 255, 255, 128))
        p.insert_image(fitz.Rect(20, 140, 100, 220), stream=_png_bytes_from_qimage(white50))
        yellow50 = QImage(40, 40, QImage.Format.Format_RGBA8888)
        yellow50.fill(QColor(255, 255, 0, 128))
        p.insert_image(fitz.Rect(140, 140, 220, 220), stream=_png_bytes_from_qimage(yellow50))
        in_path = self._write_file("semi_alpha.pdf", doc.tobytes())
        doc.close()

        self.assertTrue(self.editor.open_pdf_file(in_path))
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.editor.edit_pdf()

        out_path = os.path.join(self.tmpdir.name, "semi_alpha_out.pdf")
        self.assertTrue(self.editor.save_pdf_to_path(out_path))

        with fitz.open(out_path) as out_d:
            pix = out_d[0].get_pixmap(matrix=fitz.Matrix(1, 1), alpha=False)
            # Vector 50% white over white -> ~(255,255,255), NOT darkened (191,191,191)
            wv = pix.pixel(60, 60)
            self.assertGreaterEqual(wv[0], 250)
            self.assertGreaterEqual(wv[1], 250)
            self.assertGreaterEqual(wv[2], 250)
            # Vector 50% yellow over white -> ~(255,255,127), NOT olive (191,191,127)
            yv = pix.pixel(180, 60)
            self.assertGreaterEqual(yv[0], 245)
            self.assertGreaterEqual(yv[1], 245)
            self.assertGreaterEqual(yv[2], 115)
            self.assertLessEqual(yv[2], 145)
            # Image 50% white over white -> ~(255,255,255)
            wi = pix.pixel(60, 180)
            self.assertGreaterEqual(wi[0], 250)
            self.assertGreaterEqual(wi[1], 250)
            self.assertGreaterEqual(wi[2], 250)
            # Image 50% yellow over white -> ~(255,255,127)
            yi = pix.pixel(180, 180)
            self.assertGreaterEqual(yi[0], 245)
            self.assertGreaterEqual(yi[1], 245)
            self.assertGreaterEqual(yi[2], 115)
            self.assertLessEqual(yi[2], 145)

    def test_r2_pdf07_edit_pdf_ctm_rotated_flipped_images_and_mismatched_smask(self):
        """R2-PDF-07: edit_pdf preserves CTM image rotations/flips and resamples mismatched-size /SMask."""
        quad_png = _make_quadrant_png_bytes(100, 40)
        for page_rot, img_rot in ((0, 90), (0, 180), (0, 270), (90, 0), (90, 90)):
            with self.subTest(page_rot=page_rot, img_rot=img_rot):
                doc = fitz.open()
                p = doc.new_page(width=300, height=400)
                rect = fitz.Rect(50, 50, 150, 90) if img_rot in (0, 180) else fitz.Rect(50, 50, 90, 150)
                p.insert_image(rect, stream=quad_png, rotate=img_rot)
                if page_rot:
                    p.set_rotation(page_rot)
                raw = doc.tobytes()
                doc.close()

                with fitz.open("pdf", raw) as orig:
                    op = orig[0]
                    rm = op.rotation_matrix if op.rotation else fitz.Identity
                    vis_r = rect * rm
                    opix = op.get_pixmap(matrix=fitz.Matrix(1, 1), alpha=False)
                    exp_quads = [
                        opix.pixel(int(vis_r.x0 + rx * vis_r.width), int(vis_r.y0 + ry * vis_r.height))
                        for rx, ry in ((0.25, 0.25), (0.75, 0.25), (0.25, 0.75), (0.75, 0.75))
                    ]

                in_path = self._write_file(f"ctm_{page_rot}_{img_rot}.pdf", raw)
                self.assertTrue(self.editor.open_pdf_file(in_path))
                with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
                    self.editor.edit_pdf()
                out_path = os.path.join(self.tmpdir.name, f"ctm_{page_rot}_{img_rot}_out.pdf")
                self.assertTrue(self.editor.save_pdf_to_path(out_path))

                with fitz.open(out_path) as out_d:
                    gpix = out_d[0].get_pixmap(matrix=fitz.Matrix(1, 1), alpha=False)
                    got_quads = [
                        gpix.pixel(int(vis_r.x0 + rx * vis_r.width), int(vis_r.y0 + ry * vis_r.height))
                        for rx, ry in ((0.25, 0.25), (0.75, 0.25), (0.25, 0.75), (0.75, 0.75))
                    ]
                    for exp_c, got_c in zip(exp_quads, got_quads):
                        for ch in range(3):
                            self.assertAlmostEqual(got_c[ch], exp_c[ch], delta=15)

        # Mismatched-size /SMask: 40x40 green base + 20x20 grayscale mask (left opaque, right transparent)
        doc_sm = fitz.open()
        pg = doc_sm.new_page(width=200, height=200)
        base_q = QImage(40, 40, QImage.Format.Format_RGB888)
        base_q.fill(QColor(0, 200, 0))
        xref_base = pg.insert_image(fitz.Rect(20, 20, 100, 100), stream=_png_bytes_from_qimage(base_q))
        smask_xref = doc_sm.get_new_xref()
        doc_sm.update_object(
            smask_xref,
            "<< /Type /XObject /Subtype /Image /Width 20 /Height 20 /ColorSpace /DeviceGray /BitsPerComponent 8 >>",
        )
        mask_bytes = bytes(255 if x < 10 else 0 for _y in range(20) for x in range(20))
        doc_sm.update_stream(smask_xref, mask_bytes)
        doc_sm.xref_set_key(xref_base, "SMask", f"{smask_xref} 0 R")
        sm_path = self._write_file("mismatched_smask.pdf", doc_sm.tobytes())
        doc_sm.close()

        self.assertTrue(self.editor.open_pdf_file(sm_path))
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.editor.edit_pdf()
        sm_out = os.path.join(self.tmpdir.name, "mismatched_smask_out.pdf")
        self.assertTrue(self.editor.save_pdf_to_path(sm_out))
        with fitz.open(sm_out) as out_sm:
            spix = out_sm[0].get_pixmap(matrix=fitz.Matrix(1, 1), alpha=False)
            left_px = spix.pixel(40, 60)
            right_px = spix.pixel(80, 60)
            self.assertLess(left_px[0], 20)
            self.assertGreater(left_px[1], 180)
            self.assertGreater(right_px[0], 245)
            self.assertGreater(right_px[1], 245)
            self.assertGreater(right_px[2], 245)

    def test_r2_pdf08_normalize_clamps_oversized_cropbox_to_mediabox(self):
        """R2-PDF-08: /CropBox extending past /MediaBox is intersected with /MediaBox before normalization."""
        cases = [
            ("std_mb_oversized_cb", (0, 0, 400, 500), (-50, -50, 450, 550)),
            ("nz_mb_oversized_cb", (20, 30, 420, 530), (-10, 0, 460, 560)),
        ]
        is_red = lambda r, g, b: r > 180 and g < 80 and b < 80
        for label, mb, cb in cases:
            for rot in (90, 180, 270):
                with self.subTest(case=label, rot=rot):
                    d = fitz.open()
                    p = d.new_page(width=mb[2] - mb[0], height=mb[3] - mb[1])
                    d.xref_set_key(p.xref, "MediaBox", f"[{mb[0]} {mb[1]} {mb[2]} {mb[3]}]")
                    d.xref_set_key(p.xref, "CropBox", f"[{cb[0]} {cb[1]} {cb[2]} {cb[3]}]")
                    b0 = d.tobytes()
                    d.close()

                    d = fitz.open("pdf", b0)
                    p = d[0]
                    p.draw_rect(fitz.Rect(60, 80, 140, 130), color=(1, 0, 0), fill=(1, 0, 0))
                    p.set_rotation(rot)
                    raw = d.tobytes()
                    d.close()

                    with fitz.open("pdf", raw) as orig:
                        exp_rect = fitz.Rect(orig[0].rect)
                        exp_bb = _color_bbox(orig[0].get_pixmap(matrix=fitz.Matrix(1, 1), alpha=False), is_red)
                    self.assertIsNotNone(exp_bb)

                    in_path = self._write_file(f"overcb_{label}_{rot}.pdf", raw)
                    self.assertTrue(self.editor.open_pdf_file(in_path))
                    out_path = os.path.join(self.tmpdir.name, f"overcb_{label}_{rot}_out.pdf")
                    self.assertTrue(self.editor.save_pdf_to_path(out_path))

                    with fitz.open(out_path) as out_d:
                        self.assertAlmostEqual(out_d[0].rect.width, exp_rect.width, delta=1.0)
                        self.assertAlmostEqual(out_d[0].rect.height, exp_rect.height, delta=1.0)
                        got_bb = _color_bbox(out_d[0].get_pixmap(matrix=fitz.Matrix(1, 1), alpha=False), is_red)
                        self.assertEqual(got_bb, exp_bb)

    def test_r2_pdf09_comment_connector_line_never_crosses_comment_box(self):
        """R2-PDF-09: Comment connector line is omitted inside box span and terminates at clamped box edge outside."""
        d = fitz.open()
        d.new_page(width=600, height=800)
        in_path = self._write_file("comment_line.pdf", d.tobytes())
        d.close()
        self.assertTrue(self.editor.open_pdf_file(in_path))

        # 1. Highlight whose right edge sits horizontally inside the comment box span (right ~23.5% of page)
        hl_in = editor_main.HighlightItem(QRectF(0, 0, 125, 30), QColor(255, 0, 0))
        hl_in.setPos(1000, 200)
        self.editor.scene.addItem(hl_in)
        hl_in.set_comment("Short comment")

        # 2. Highlight on left of page with connector line to box left edge
        hl_left = editor_main.HighlightItem(QRectF(0, 0, 100, 30), QColor(0, 0, 255))
        hl_left.setPos(100, 400)
        self.editor.scene.addItem(hl_left)
        hl_left.set_comment("Left highlight comment")

        out_path = os.path.join(self.tmpdir.name, "comment_line_out.pdf")
        self.assertTrue(self.editor.save_pdf_to_path(out_path))

        with fitz.open(out_path) as out_d:
            drawings = out_d[0].get_drawings()
            # Stroke-only red line (fill=None) MUST NOT exist for hl_in!
            red_lines = [
                dr for dr in drawings if dr.get("fill") is None and dr.get("color") and dr["color"][0] > 0.8
            ]
            self.assertEqual(len(red_lines), 0, f"Unexpected red connector line crossing comment box: {red_lines}")

            # Stroke-only blue line MUST exist and stop cleanly at the blue comment box's left edge
            blue_lines = [
                dr for dr in drawings if dr.get("fill") is None and dr.get("color") and dr["color"][2] > 0.8
            ]
            self.assertEqual(len(blue_lines), 1)
            comment_boxes = [
                dr for dr in drawings if dr.get("fill") == (0.0, 0.0, 0.0) and dr["rect"].y0 > 180
            ]
            self.assertEqual(len(comment_boxes), 1)
            self.assertAlmostEqual(blue_lines[0]["rect"].x1, comment_boxes[0]["rect"].x0, delta=0.5)

    def test_r2_canvas08_export_respects_dynamic_draw_margin_for_thick_shapes(self):
        """R2-CANVAS-08 export contract: Vector shapes use item.draw_margin instead of hardcoded 5px."""
        d = fitz.open()
        d.new_page(width=400, height=400)
        in_path = self._write_file("thick_margin.pdf", d.tobytes())
        d.close()
        self.assertTrue(self.editor.open_pdf_file(in_path))

        # Simulate a thick-stroke rect & line with draw_margin=12.0 (74x74 pixmap, inner 50x50 from 12..62)
        rect_item = editor_main.MovablePixmapItem(QPixmap(74, 74), item_type="rect")
        rect_item.color = QColor(255, 0, 0)
        rect_item.filled = False
        rect_item.border_width = 20.0
        rect_item.draw_margin = 12.0
        rect_item.setPos(100.0, 100.0)
        self.editor.scene.addItem(rect_item)

        line_item = editor_main.MovablePixmapItem(QPixmap(74, 74), item_type="line")
        line_item.color = QColor(0, 0, 255)
        line_item.border_width = 20.0
        line_item.draw_margin = 12.0
        line_item.setPos(100.0, 250.0)
        self.editor.scene.addItem(line_item)

        out_path = os.path.join(self.tmpdir.name, "thick_margin_out.pdf")
        self.assertTrue(self.editor.save_pdf_to_path(out_path))

        with fitz.open(out_path) as out_d:
            drawings = out_d[0].get_drawings()
            red_rects = [dr["rect"] for dr in drawings if dr.get("color") and dr["color"][0] > 0.8]
            blue_lines = [dr["rect"] for dr in drawings if dr.get("color") and dr["color"][2] > 0.8]
            self.assertEqual(len(red_rects), 1)
            self.assertEqual(len(blue_lines), 1)
            # Expected inner rect x0 = (100 + 12) / PDF_ZOOM, NOT (100 + 5) / PDF_ZOOM!
            exp_x0 = (100.0 + 12.0) / editor_main.PDF_ZOOM
            exp_y0 = (100.0 + 12.0) / editor_main.PDF_ZOOM
            self.assertAlmostEqual(red_rects[0].x0, exp_x0, delta=0.5)
            self.assertAlmostEqual(red_rects[0].y0, exp_y0, delta=0.5)
            # Expected line y = (250 + 12 + 25) / PDF_ZOOM
            exp_ly = (250.0 + 12.0 + 25.0) / editor_main.PDF_ZOOM
            self.assertAlmostEqual(blue_lines[0].x0, exp_x0, delta=0.5)
            self.assertAlmostEqual(blue_lines[0].y0, exp_ly, delta=0.5)


if __name__ == "__main__":
    unittest.main()
