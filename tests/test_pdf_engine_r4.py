import io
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
from PyQt6.QtCore import QBuffer, QByteArray, QIODevice, QSettings
from PyQt6.QtGui import QColor, QImage
from PyQt6.QtWidgets import QMessageBox

_env_isolation.configure_isolated_qsettings()

import editor.pdf_fonts as pdf_fonts
import editor.pdf_normalize as pdf_normalize
from editor.pixmap_items import MovablePixmapItem
import main as editor_main


def _count_channel_diffs(pix1, pix2, tol=5) -> int:
    assert (pix1.width, pix1.height) == (pix2.width, pix2.height), (
        f"Pixmap size mismatch: {(pix1.width, pix1.height)} vs {(pix2.width, pix2.height)}"
    )
    if pix1.samples == pix2.samples:
        return 0
    return sum(1 for a, b in zip(pix1.samples, pix2.samples) if abs(a - b) > tol)


def _make_jpeg_bytes(left_rgb, right_rgb, size=4) -> bytes:
    qi = QImage(size, size, QImage.Format.Format_RGB888)
    for y in range(size):
        for x in range(size):
            rgb = left_rgb if x < size // 2 else right_rgb
            qi.setPixelColor(x, y, QColor(*rgb))
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    qi.save(buf, "JPEG", 100)
    return bytes(ba.data())


class PdfEngineR4Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = _env_isolation.get_shared_qapp()
        cls._orig_default_fmt = QSettings.defaultFormat()
        cls._settings_dir = tempfile.TemporaryDirectory(prefix="mpe_pdf_r4_settings_")
        QSettings.setDefaultFormat(QSettings.Format.IniFormat)
        QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, cls._settings_dir.name)

    @classmethod
    def tearDownClass(cls):
        QSettings.setDefaultFormat(cls._orig_default_fmt)
        _env_isolation.configure_isolated_qsettings()
        cls._settings_dir.cleanup()

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(prefix="mpe_pdf_r4_case_")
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


class TestPdfEngineRound4Fixes(PdfEngineR4Base):
    def test_r4_modular_exports_pdf_normalize_and_pdf_fonts_backward_compat(self):
        """Modular extraction keeps editor.pdf_normalize standalone and editor.pdf_fonts re-exports intact."""
        for sym in (
            "_normalize_page_for_export",
            "_promote_inline_page_annots",
            "_split_pdf_array_elements",
            "_format_pdf_num",
            "_format_pdf_float_array",
            "_get_widget_mk_rotation",
            "_set_widget_mk_rotation",
        ):
            self.assertIs(getattr(pdf_fonts, sym), getattr(pdf_normalize, sym))

    def test_r4_pdf01_inline_non_link_annot_and_inline_widget_save_cleanly(self):
        """R4-PDF-01: Inline non-Link annots and inline Widgets reload cleanly after promotion without crashing save."""
        annot_specs = (
            (
                "inline_text",
                "<</Type/Annot/Subtype/Text/Rect[60 220 84 244]/Contents(inline note)/F 28>>",
            ),
            (
                "inline_widget",
                "<</Type/Annot/Subtype/Widget/FT/Tx/T(inline_fld)/V(InlineVal)/Rect[60 120 220 155]/DA(/Helv 12 Tf 0 g)/F 4>>",
            ),
        )
        for tag, dict_str in annot_specs:
            for use_crop in (False, True):
                for indirect_arr in (False, True):
                    for rot in (90, 180, 270):
                        with self.subTest(tag=tag, crop=use_crop, indirect_arr=indirect_arr, rot=rot):
                            doc = fitz.open()
                            page = doc.new_page(width=400, height=600)
                            arr_str = f"[ {dict_str} ]"
                            if indirect_arr:
                                ax = doc.get_new_xref()
                                doc.update_object(ax, arr_str)
                                doc.xref_set_key(page.xref, "Annots", f"{ax} 0 R")
                            else:
                                doc.xref_set_key(page.xref, "Annots", arr_str)
                            if use_crop:
                                page.set_cropbox(fitz.Rect(20, 30, 380, 570))
                            page.set_rotation(rot)
                            raw = doc.tobytes()
                            doc.close()

                            src = self._write_file(f"{tag}_{int(use_crop)}_{int(indirect_arr)}_{rot}.pdf", raw)
                            out = os.path.join(
                                self.tmpdir.name,
                                f"{tag}_out_{int(use_crop)}_{int(indirect_arr)}_{rot}.pdf",
                            )
                            self.assertTrue(self.editor.open_pdf_file(src))
                            self.assertTrue(self.editor.save_pdf_to_path(out))

                            with fitz.open(out) as after_doc:
                                p_after = after_doc[0]
                                self.assertEqual(p_after.rotation, 0)
                                xrefs = p_after.annot_xrefs()
                                self.assertEqual(len(xrefs), 1)
                                self.assertGreater(xrefs[0][0], 0)
                                if tag == "inline_widget":
                                    ws = list(p_after.widgets())
                                    self.assertEqual(len(ws), 1)
                                    self.assertEqual(ws[0].field_value, "InlineVal")
                                else:
                                    ans = list(p_after.annots())
                                    self.assertEqual(len(ans), 1)

    def test_r4_pdf02_fractional_rotated_cropbox_a4_bleed_saves_without_cropbox_error(self):
        """R4-PDF-02: Standard ISO A4 + 3mm bleed and tiny fractional rotated CropBoxes must not raise CropBox-not-in-MediaBox."""
        specs = (
            ("a4_3mm_bleed", "[0 0 612.28346 858.89764]", "[8.50394 8.50394 603.77953 850.39370]"),
            ("tiny_origin", "[0 0 400 600]", "[0.00005 10 390 590]"),
        )
        for label, mb_str, cb_str in specs:
            for rot in (90, 180, 270):
                with self.subTest(label=label, rot=rot):
                    doc = fitz.open()
                    page = doc.new_page(width=600, height=800)
                    doc.xref_set_key(page.xref, "MediaBox", mb_str)
                    doc.xref_set_key(page.xref, "CropBox", cb_str)
                    doc.xref_set_key(page.xref, "Rotate", str(rot))
                    # Paint visible markers inside CropBox
                    c_xref = doc.get_new_xref()
                    doc.update_object(c_xref, "<<>>")
                    doc.update_stream(
                        c_xref,
                        b"q 1 0 0 rg 40 40 50 50 re f 0 0 1 rg 200 300 60 60 re f Q",
                    )
                    doc.xref_set_key(page.xref, "Contents", f"{c_xref} 0 R")
                    raw = doc.tobytes()
                    doc.close()

                    with fitz.open("pdf", raw) as before_doc:
                        pix_before = before_doc[0].get_pixmap(dpi=72, alpha=False)

                    src = self._write_file(f"bleed_{label}_{rot}.pdf", raw)
                    out = os.path.join(self.tmpdir.name, f"bleed_out_{label}_{rot}.pdf")
                    self.assertTrue(self.editor.open_pdf_file(src))
                    self.assertTrue(self.editor.save_pdf_to_path(out))

                    with fitz.open(out) as after_doc:
                        p_after = after_doc[0]
                        self.assertEqual(p_after.rotation, 0)
                        pix_after = p_after.get_pixmap(dpi=72, alpha=False)
                        self.assertEqual(_count_channel_diffs(pix_before, pix_after), 0)

    def test_r4_pdf03_no_scientific_notation_in_rects_or_content_streams(self):
        """R4-PDF-03: Strict decimal formatting prevents [null ...] /Rect corruption and 'e-' syntax errors."""
        # 1. Direct formatter check against small, sub-epsilon, negative-zero, and large magnitudes
        for val, expected in (
            (1e-5, "0.00001"),
            (-1.2207e-5, "-0.000012"),
            (-1.1368683772161603e-13, "0"),
            (-0.0, "0"),
            (1234567.5, "1234567.5"),
            (42.0, "42"),
        ):
            out_s = pdf_normalize._format_pdf_num(val)
            self.assertEqual(out_s, expected)
            self.assertNotIn("e", out_s.lower())

        arr_s = pdf_normalize._format_pdf_float_array([1e-5, -1.2207e-5, -1e-13, 1234567.25])
        self.assertNotIn("e", arr_s.lower())

        # 2. Full-bleed Link touching fractional A4 CropBox edge across rot 90/180/270
        for rot in (90, 180, 270):
            with self.subTest(case="link_edge", rot=rot):
                doc = fitz.open()
                p = doc.new_page(width=600, height=800)
                doc.xref_set_key(p.xref, "MediaBox", "[0 0 595.28 841.89]")
                doc.xref_set_key(p.xref, "CropBox", "[10.1 20.2 585.2 821.7]")
                ax = doc.get_new_xref()
                doc.update_object(
                    ax,
                    "<</Type/Annot/Subtype/Link/Rect[10.1 20.2 300 100]/A<</S/URI/URI(https://example.com)>> >>",
                )
                doc.xref_set_key(p.xref, "Annots", f"[{ax} 0 R]")
                doc.xref_set_key(p.xref, "Rotate", str(rot))
                raw = doc.tobytes()
                doc.close()

                with fitz.open("pdf", raw) as bdoc:
                    links_before = [fitz.Rect(l["from"]) for l in bdoc[0].get_links()]
                src = self._write_file(f"sci_link_{rot}.pdf", raw)
                out = os.path.join(self.tmpdir.name, f"sci_link_out_{rot}.pdf")
                self.assertTrue(self.editor.open_pdf_file(src))
                self.assertTrue(self.editor.save_pdf_to_path(out))

                with fitz.open(out) as adoc:
                    p_after = adoc[0]
                    for info in p_after.annot_xrefs():
                        _, rval = adoc.xref_get_key(info[0], "Rect")
                        self.assertNotIn("null", rval.lower())
                        self.assertNotIn("e", rval.lower())
                    links_after = [fitz.Rect(l["from"]) for l in p_after.get_links()]
                    self.assertEqual(len(links_after), 1)
                    for c_b, c_a in zip(links_before[0], links_after[0]):
                        self.assertAlmostEqual(c_a, c_b, delta=0.5)

        # 3. Rotated CropBox with cx0 = 0.00005 must not write scientific notation into content stream
        for rot in (90, 180, 270):
            with self.subTest(case="tiny_cx0_stream", rot=rot):
                doc = fitz.open()
                p = doc.new_page(width=400, height=600)
                doc.xref_set_key(p.xref, "CropBox", "[0.00005 10 390 590]")
                doc.xref_set_key(p.xref, "Rotate", str(rot))
                raw = doc.tobytes()
                doc.close()

                src = self._write_file(f"sci_stream_{rot}.pdf", raw)
                out = os.path.join(self.tmpdir.name, f"sci_stream_out_{rot}.pdf")
                self.assertTrue(self.editor.open_pdf_file(src))
                self.assertTrue(self.editor.save_pdf_to_path(out))

                with fitz.open(out) as adoc:
                    stream_txt = adoc[0].read_contents().decode("latin1")
                    self.assertNotIn("e-", stream_txt.lower())
                    self.assertNotIn("e+", stream_txt.lower())

    def test_r4_pdf04_radio_signature_pushbutton_and_custom_ap_widgets_preserved(self):
        """R4-PDF-04: Radio selections, signed signature artwork, PushButtons, NoMK fields & cross-page shared /AP stay intact."""
        for use_crop in (False, True):
            for rot in (90, 180, 270):
                with self.subTest(crop=use_crop, rot=rot):
                    doc = fitz.open()
                    p = doc.new_page(width=400, height=500)

                    # 1. Parent-child Radio button group sharing ap_on / ap_off XObjects
                    parent_x, kid1_x, kid2_x = doc.get_new_xref(), doc.get_new_xref(), doc.get_new_xref()
                    ap_on, ap_off = doc.get_new_xref(), doc.get_new_xref()
                    doc.update_object(ap_on, "<</Type/XObject/Subtype/Form/BBox[0 0 20 20]/Matrix[1 0 0 1 0 0]>>")
                    doc.update_stream(ap_on, b"q 0 0 0 RG 1 w 2 2 16 16 re S 0 0 1 rg 5 5 10 10 re f Q")
                    doc.update_object(ap_off, "<</Type/XObject/Subtype/Form/BBox[0 0 20 20]/Matrix[1 0 0 1 0 0]>>")
                    doc.update_stream(ap_off, b"q 0 0 0 RG 1 w 2 2 16 16 re S Q")
                    doc.update_object(
                        parent_x,
                        f"<</FT/Btn/Ff 49152/T(choice)/V/YesOpt/Kids[{kid1_x} 0 R {kid2_x} 0 R]>>",
                    )
                    doc.update_object(
                        kid1_x,
                        f"<</Type/Annot/Subtype/Widget/Parent {parent_x} 0 R/P {p.xref} 0 R"
                        f"/Rect[60 100 80 120]/F 4/AS/YesOpt/AP<</N<</YesOpt {ap_on} 0 R/Off {ap_off} 0 R>>>> >>",
                    )
                    doc.update_object(
                        kid2_x,
                        f"<</Type/Annot/Subtype/Widget/Parent {parent_x} 0 R/P {p.xref} 0 R"
                        f"/Rect[100 100 120 120]/F 4/AS/Off/AP<</N<</NoOpt {ap_on} 0 R/Off {ap_off} 0 R>>>> >>",
                    )

                    # 2. Signed digital Signature widget with custom visual signature /AP /N
                    sig_x, sig_v, sig_ap = doc.get_new_xref(), doc.get_new_xref(), doc.get_new_xref()
                    doc.update_object(
                        sig_v,
                        "<</Type/Sig/Filter/Adobe.PPKLite/SubFilter/adbe.pkcs7.detached"
                        "/ByteRange[0 10 20 30]/Contents<0000>>>",
                    )
                    doc.update_object(sig_ap, "<</Type/XObject/Subtype/Form/BBox[0 0 100 30]/Matrix[1 0 0 1 0 0]>>")
                    doc.update_stream(sig_ap, b"q 0.9 0.9 1 rg 0 0 100 30 re f 1 0 0 RG 3 w 5 5 m 95 25 l S Q")
                    doc.update_object(
                        sig_x,
                        f"<</Type/Annot/Subtype/Widget/FT/Sig/T(Sig1)/V {sig_v} 0 R/P {p.xref} 0 R"
                        f"/Rect[60 200 160 230]/F 4/AP<</N {sig_ap} 0 R>> >>",
                    )

                    # 3. PushButton widget with custom green artwork /AP /N
                    btn_x, btn_ap = doc.get_new_xref(), doc.get_new_xref()
                    doc.update_object(btn_ap, "<</Type/XObject/Subtype/Form/BBox[0 0 100 30]/Matrix[1 0 0 1 0 0]>>")
                    doc.update_stream(btn_ap, b"q 0.2 0.7 0.2 rg 0 0 100 30 re f 1 1 1 rg 15 8 70 14 re f Q")
                    doc.update_object(
                        btn_x,
                        f"<</Type/Annot/Subtype/Widget/FT/Btn/Ff 65536/T(Btn1)/P {p.xref} 0 R"
                        f"/Rect[60 300 160 330]/F 4/AP<</N {btn_ap} 0 R>> >>",
                    )

                    # 4. Borderless custom-styled Text widget with NO /MK dict
                    txt_x, txt_ap = doc.get_new_xref(), doc.get_new_xref()
                    doc.update_object(txt_ap, "<</Type/XObject/Subtype/Form/BBox[0 0 120 30]/Matrix[1 0 0 1 0 0]>>")
                    doc.update_stream(txt_ap, b"q 1 0.95 0.8 rg 0 0 120 30 re f 0 0 0 rg 10 10 80 10 re f Q")
                    doc.update_object(
                        txt_x,
                        f"<</Type/Annot/Subtype/Widget/FT/Tx/T(NoMK)/V(Styled)/DA(/Helv 12 Tf 0 g)"
                        f"/BS<</S/S/W 0>>/P {p.xref} 0 R/Rect[200 200 320 230]/F 4/AP<</N {txt_ap} 0 R>> >>",
                    )

                    doc.xref_set_key(
                        p.xref,
                        "Annots",
                        f"[{kid1_x} 0 R {kid2_x} 0 R {sig_x} 0 R {btn_x} 0 R {txt_x} 0 R]",
                    )
                    doc.xref_set_key(
                        doc.pdf_catalog(),
                        "AcroForm",
                        f"<</Fields[{parent_x} 0 R {sig_x} 0 R {btn_x} 0 R {txt_x} 0 R]/SigFlags 3>>",
                    )

                    if use_crop:
                        p.set_cropbox(fitz.Rect(20, 20, 380, 480))
                    p.set_rotation(rot)

                    # Page 2 (unrotated) shares the SAME ap_on/ap_off checkbox XObjects to prove zero cross-page aliasing!
                    p2 = doc.new_page(width=200, height=200)
                    chk_p2 = doc.get_new_xref()
                    doc.update_object(
                        chk_p2,
                        f"<</Type/Annot/Subtype/Widget/FT/Btn/T(p2_chk)/V/Yes/AS/Yes/P {p2.xref} 0 R"
                        f"/Rect[50 50 70 70]/F 4/AP<</N<</Yes {ap_on} 0 R/Off {ap_off} 0 R>>>> >>",
                    )
                    doc.xref_set_key(p2.xref, "Annots", f"[{chk_p2} 0 R]")

                    raw = doc.tobytes()
                    doc.close()

                    with fitz.open("pdf", raw) as bdoc:
                        pix0_before = bdoc[0].get_pixmap(dpi=72, alpha=False)
                        pix1_before = bdoc[1].get_pixmap(dpi=72, alpha=False)

                    src = self._write_file(f"r4_widgets_{int(use_crop)}_{rot}.pdf", raw)
                    out = os.path.join(self.tmpdir.name, f"r4_widgets_out_{int(use_crop)}_{rot}.pdf")
                    self.assertTrue(self.editor.open_pdf_file(src))
                    self.assertTrue(self.editor.save_pdf_to_path(out))

                    with fitz.open(out) as adoc:
                        self.assertEqual(adoc[0].rotation, 0)
                        ws = list(adoc[0].widgets())
                        radios = [w for w in ws if w.field_type == fitz.PDF_WIDGET_TYPE_RADIOBUTTON]
                        self.assertEqual(len(radios), 2)
                        radio_as = [adoc.xref_get_key(w.xref, "AS")[1] for w in radios]
                        self.assertEqual(radio_as, ["/YesOpt", "/Off"])

                        sig_ws = [w for w in ws if w.field_type == fitz.PDF_WIDGET_TYPE_SIGNATURE]
                        self.assertEqual(len(sig_ws), 1)
                        sig_ap_after = int(adoc.xref_get_key(sig_ws[0].xref, "AP/N")[1].split()[0])
                        self.assertIn(b"0.9 0.9 1 rg", adoc.xref_stream(sig_ap_after))

                        # Exact pixel parity on both rotated page 0 and unrotated shared-/AP page 1!
                        pix0_after = adoc[0].get_pixmap(dpi=72, alpha=False)
                        pix1_after = adoc[1].get_pixmap(dpi=72, alpha=False)
                        self.assertEqual(_count_channel_diffs(pix0_before, pix0_after), 0)
                        self.assertEqual(_count_channel_diffs(pix1_before, pix1_after), 0)

    def test_r4_pdf05_norotate_freetext_stays_upright_on_std_and_cropped_pages(self):
        """R4-PDF-05: FreeText annotations with PDF_ANNOT_IS_NO_ROTATE must stay upright across both paths & rotations."""
        for use_crop in (False, True):
            for rot in (90, 180, 270):
                with self.subTest(crop=use_crop, rot=rot):
                    doc = fitz.open()
                    p = doc.new_page(width=240, height=300)
                    if use_crop:
                        p.set_cropbox(fitz.Rect(15, 15, 225, 285))
                    ap_x = doc.get_new_xref()
                    doc.update_object(ap_x, "<</Type/XObject/Subtype/Form/BBox[0 0 60 20]/Matrix[1 0 0 1 0 0]>>")
                    doc.update_stream(ap_x, b"q 1 0 0 rg 0 0 30 20 re f 0 0 1 rg 30 0 30 20 re f Q")
                    ax = doc.get_new_xref()
                    doc.update_object(
                        ax,
                        f"<</Type/Annot/Subtype/FreeText/Rect[80 120 140 140]/F 20/Contents(Hi)"
                        f"/DA(/Helv 12 Tf 0 g)/AP<</N {ap_x} 0 R>> >>",
                    )
                    doc.xref_set_key(p.xref, "Annots", f"[{ax} 0 R]")
                    p.set_rotation(rot)
                    raw = doc.tobytes()
                    doc.close()

                    with fitz.open("pdf", raw) as bdoc:
                        pix_before = bdoc[0].get_pixmap(dpi=72, alpha=False)

                    src = self._write_file(f"ft_norot_{int(use_crop)}_{rot}.pdf", raw)
                    out = os.path.join(self.tmpdir.name, f"ft_norot_out_{int(use_crop)}_{rot}.pdf")
                    self.assertTrue(self.editor.open_pdf_file(src))
                    self.assertTrue(self.editor.save_pdf_to_path(out))

                    with fitz.open(out) as adoc:
                        self.assertEqual(adoc[0].rotation, 0)
                        pix_after = adoc[0].get_pixmap(dpi=72, alpha=False)
                        self.assertEqual(_count_channel_diffs(pix_before, pix_after), 0)

    def test_r4_pdf06_edit_pdf_preserves_dct_colorkey_mask_decode_and_cmyk_jpeg(self):
        """R4-PDF-06: edit_pdf() preserves Color-Key /Mask alpha, /Decode arrays, and CMYK color management on DCT JPEGs."""
        rgb_jpg = _make_jpeg_bytes((255, 0, 0), (0, 255, 0), size=4)

        def _make_dct_pdf(extra_dict: str, stream_bytes: bytes, cs: str = "/DeviceRGB") -> bytes:
            d = fitz.open()
            p = d.new_page(width=200, height=200)
            ix = d.get_new_xref()
            d.update_object(
                ix,
                f"<</Type/XObject/Subtype/Image/Width 4/Height 4/ColorSpace{cs}/BitsPerComponent 8 {extra_dict}>>",
            )
            d.update_stream(ix, stream_bytes, compress=False)
            d.xref_set_key(ix, "Filter", "/DCTDecode")
            rx = d.get_new_xref()
            d.update_object(rx, f"<</XObject<</Im0 {ix} 0 R>>>>")
            d.xref_set_key(p.xref, "Resources", f"{rx} 0 R")
            cx = d.get_new_xref()
            d.update_object(cx, "<<>>")
            d.update_stream(cx, b"q 100 0 0 100 20 20 cm /Im0 Do Q")
            d.xref_set_key(p.xref, "Contents", f"{cx} 0 R")
            out_bytes = d.tobytes()
            d.close()
            return out_bytes

        # 1. DCTDecode JPEG with Color-Key /Mask (masks out red half -> alpha=0, green half stays opaque)
        ck_raw = _make_dct_pdf("/Mask [200 255 0 50 0 50]", rgb_jpg)
        ck_src = self._write_file("dct_colorkey.pdf", ck_raw)
        self.assertTrue(self.editor.open_pdf_file(ck_src))
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.editor.edit_pdf()
        imgs = [it for it in self.editor.scene.items() if isinstance(it, MovablePixmapItem) and it.type_str == "image"]
        self.assertEqual(len(imgs), 1)
        qi = imgs[0].pixmap().toImage().convertToFormat(QImage.Format.Format_RGBA8888)
        self.assertTrue(qi.hasAlphaChannel())
        self.assertEqual(qi.pixelColor(0, 0).alpha(), 0)
        c_green = qi.pixelColor(3, 0)
        self.assertEqual(c_green.alpha(), 255)
        self.assertGreater(c_green.green(), 220)
        self.assertLess(c_green.red(), 30)

        # 2. DCTDecode JPEG with custom /Decode [1 0 1 0 1 0] (inverts red -> cyan)
        dec_raw = _make_dct_pdf("/Decode [1 0 1 0 1 0]", rgb_jpg)
        dec_src = self._write_file("dct_decode.pdf", dec_raw)
        self.assertTrue(self.editor.open_pdf_file(dec_src))
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.editor.edit_pdf()
        imgs = [it for it in self.editor.scene.items() if isinstance(it, MovablePixmapItem) and it.type_str == "image"]
        self.assertEqual(len(imgs), 1)
        qi = imgs[0].pixmap().toImage().convertToFormat(QImage.Format.Format_RGBA8888)
        c_cyan = qi.pixelColor(0, 0)
        self.assertLess(c_cyan.red(), 20)
        self.assertGreater(c_cyan.green(), 230)
        self.assertGreater(c_cyan.blue(), 230)

        # 3. CMYK DCTDecode JPEG with Adobe /Decode [1 0 1 0 1 0 1 0] matches MuPDF color-managed render
        from PIL import Image

        pil_cmyk = Image.new("CMYK", (4, 4), (255, 0, 0, 0))
        bio = io.BytesIO()
        pil_cmyk.save(bio, format="JPEG", quality=100)
        cmyk_raw = _make_dct_pdf("/Decode [1 0 1 0 1 0 1 0]", bio.getvalue(), cs="/DeviceCMYK")
        with fitz.open("pdf", cmyk_raw) as chk:
            expected_rgb = chk[0].get_pixmap(alpha=False).pixel(50, 120)
        cmyk_src = self._write_file("dct_cmyk.pdf", cmyk_raw)
        self.assertTrue(self.editor.open_pdf_file(cmyk_src))
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.editor.edit_pdf()
        imgs = [it for it in self.editor.scene.items() if isinstance(it, MovablePixmapItem) and it.type_str == "image"]
        self.assertEqual(len(imgs), 1)
        c_out = imgs[0].pixmap().toImage().pixelColor(0, 0)
        for ch_got, ch_exp in zip((c_out.red(), c_out.green(), c_out.blue()), expected_rgb):
            self.assertAlmostEqual(ch_got, ch_exp, delta=10)

    def test_r4_pdf07_edit_pdf_converts_3channel_non_devicergb_lab_calrgb_devicen_with_smask(self):
        """R4-PDF-07: 3-channel non-DeviceRGB spaces (Lab, CalRGB, DeviceN(3)) convert via csRGB in both /SMask & Pixmap paths."""
        cases = (
            (
                "lab_smask",
                "[/Lab<</WhitePoint[0.9505 1.0 1.0890]/Range[-100 100 -100 100]>>]",
                bytes([128, 200, 128] * 16),
                (221, 27, 123),
                True,
            ),
            (
                "calrgb_smask",
                "[/CalRGB<</WhitePoint[0.9505 1.0 1.0890]/Gamma[2.2 2.2 2.2]>>]",
                bytes([255, 0, 0] * 16),
                (255, 0, 72),
                True,
            ),
            (
                "lab_no_smask",
                "[/Lab<</WhitePoint[0.9505 1.0 1.0890]/Range[-100 100 -100 100]>>]",
                bytes([128, 200, 128] * 16),
                (221, 27, 123),
                False,
            ),
        )
        for label, cs_str, raw_samples, expected_rgb, with_smask in cases:
            with self.subTest(case=label):
                d = fitz.open()
                p = d.new_page(width=200, height=200)
                ix = d.get_new_xref()
                d.update_object(
                    ix,
                    f"<</Type/XObject/Subtype/Image/Width 4/Height 4/ColorSpace {cs_str}/BitsPerComponent 8>>",
                )
                d.update_stream(ix, raw_samples)
                if with_smask:
                    sm = d.get_new_xref()
                    d.update_object(
                        sm,
                        "<</Type/XObject/Subtype/Image/Width 4/Height 4/ColorSpace/DeviceGray/BitsPerComponent 8>>",
                    )
                    d.update_stream(sm, bytes([200] * 16))
                    d.xref_set_key(ix, "SMask", f"{sm} 0 R")
                rx = d.get_new_xref()
                d.update_object(rx, f"<</XObject<</Im0 {ix} 0 R>>>>")
                d.xref_set_key(p.xref, "Resources", f"{rx} 0 R")
                cx = d.get_new_xref()
                d.update_object(cx, "<<>>")
                d.update_stream(cx, b"q 100 0 0 100 20 20 cm /Im0 Do Q")
                d.xref_set_key(p.xref, "Contents", f"{cx} 0 R")
                raw = d.tobytes()
                d.close()

                src = self._write_file(f"{label}.pdf", raw)
                self.assertTrue(self.editor.open_pdf_file(src))
                with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
                    self.editor.edit_pdf()
                imgs = [
                    it
                    for it in self.editor.scene.items()
                    if isinstance(it, MovablePixmapItem) and it.type_str == "image"
                ]
                self.assertEqual(len(imgs), 1)
                c = imgs[0].pixmap().toImage().convertToFormat(QImage.Format.Format_RGBA8888).pixelColor(0, 0)
                if with_smask:
                    self.assertAlmostEqual(c.alpha(), 200, delta=5)
                for ch_got, ch_exp in zip((c.red(), c.green(), c.blue()), expected_rgb):
                    self.assertAlmostEqual(ch_got, ch_exp, delta=12)

        # Also test 3-ink /DeviceN (CMY -> RGB) + /SMask
        d = fitz.open()
        p = d.new_page(width=200, height=200)
        fn_x = d.get_new_xref()
        d.update_object(fn_x, "<</FunctionType 4/Domain[0 1 0 1 0 1]/Range[0 1 0 1 0 1]>>")
        d.update_stream(fn_x, b"{ 1 exch sub 3 1 roll 1 exch sub 3 1 roll 1 exch sub 3 1 roll }")
        ix = d.get_new_xref()
        d.update_object(
            ix,
            f"<</Type/XObject/Subtype/Image/Width 4/Height 4"
            f"/ColorSpace[/DeviceN[/Cyan/Magenta/Yellow]/DeviceRGB {fn_x} 0 R]/BitsPerComponent 8>>",
        )
        d.update_stream(ix, bytes([255, 0, 0] * 16))
        sm = d.get_new_xref()
        d.update_object(
            sm,
            "<</Type/XObject/Subtype/Image/Width 4/Height 4/ColorSpace/DeviceGray/BitsPerComponent 8>>",
        )
        d.update_stream(sm, bytes([200] * 16))
        d.xref_set_key(ix, "SMask", f"{sm} 0 R")
        rx = d.get_new_xref()
        d.update_object(rx, f"<</XObject<</Im0 {ix} 0 R>>>>")
        d.xref_set_key(p.xref, "Resources", f"{rx} 0 R")
        cx = d.get_new_xref()
        d.update_object(cx, "<<>>")
        d.update_stream(cx, b"q 100 0 0 100 20 20 cm /Im0 Do Q")
        d.xref_set_key(p.xref, "Contents", f"{cx} 0 R")
        raw = d.tobytes()
        d.close()

        src = self._write_file("devicen3_smask.pdf", raw)
        self.assertTrue(self.editor.open_pdf_file(src))
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.editor.edit_pdf()
        imgs = [it for it in self.editor.scene.items() if isinstance(it, MovablePixmapItem) and it.type_str == "image"]
        self.assertEqual(len(imgs), 1)
        c = imgs[0].pixmap().toImage().convertToFormat(QImage.Format.Format_RGBA8888).pixelColor(0, 0)
        self.assertAlmostEqual(c.alpha(), 200, delta=5)
        self.assertLess(c.red(), 15)
        self.assertGreater(c.green(), 240)
        self.assertGreater(c.blue(), 240)

    def test_r5_pdf01_escaped_pdf_name_keys_in_widget_ap_subdicts(self):
        """R5-PDF-01: Escaped PDF names (#20/#28/#29/#23/UTF-8/#2F) in widget /AP subdicts rotate cleanly without corruption."""
        specs = (
            ("space", "/Option#201", True, False),
            ("parens", "/Choice#281#29", True, True),
            ("hash", "/Item#231", True, False),
            ("utf8", "/Ja#C3#BC", True, True),
            ("slash", "/Yes#2FNo", True, False),
            ("slash_only_ind", "/Yes#2FNo", False, True),
        )
        for tag, key_pdf, include_off, ind_sub in specs:
            for use_crop in (False, True):
                for rot in (90, 180, 270):
                    with self.subTest(tag=tag, crop=use_crop, rot=rot):
                        d = fitz.open()
                        p = d.new_page(width=300, height=400)
                        ap_on, ap_off = d.get_new_xref(), d.get_new_xref()
                        d.update_object(ap_on, "<</Type/XObject/Subtype/Form/BBox[0 0 40 20]/Matrix[1 0 0 1 0 0]>>")
                        d.update_stream(ap_on, b"q 1 0 0 rg 0 0 20 20 re f 0 0 1 rg 20 0 20 20 re f Q")
                        d.update_object(ap_off, "<</Type/XObject/Subtype/Form/BBox[0 0 40 20]/Matrix[1 0 0 1 0 0]>>")
                        d.update_stream(ap_off, b"q 0 1 0 rg 0 0 40 20 re f Q")
                        entries = f"{key_pdf} {ap_on} 0 R" + (f"/Off {ap_off} 0 R" if include_off else "")
                        if ind_sub:
                            sx = d.get_new_xref()
                            d.update_object(sx, f"<<{entries}>>")
                            n_val = f"{sx} 0 R"
                        else:
                            n_val = f"<<{entries}>>"
                        wx = d.get_new_xref()
                        d.update_object(
                            wx,
                            f"<</Type/Annot/Subtype/Widget/FT/Btn/T(c)/V{key_pdf}/AS{key_pdf}/P {p.xref} 0 R"
                            f"/Rect[50 50 90 70]/F 4/AP<</N {n_val}>>>>",
                        )
                        d.xref_set_key(p.xref, "Annots", f"[{wx} 0 R]")
                        d.xref_set_key(d.pdf_catalog(), "AcroForm", f"<</Fields[{wx} 0 R]>>")
                        if use_crop:
                            p.set_cropbox(fitz.Rect(20, 20, 280, 380))
                        p.set_rotation(rot)
                        raw = d.tobytes()
                        d.close()

                        with fitz.open("pdf", raw) as bdoc:
                            bp = bdoc[0]
                            bw = list(bp.widgets())[0]
                            self.assertTrue(pdf_normalize._widget_has_ap_stream(bdoc, bw.xref))
                            exp_rect = bw.rect * bp.rotation_matrix
                            pix_b = bp.get_pixmap(dpi=72, alpha=False)

                        src = self._write_file(f"r5_01_{tag}_{int(use_crop)}_{rot}.pdf", raw)
                        out = os.path.join(self.tmpdir.name, f"r5_01_{tag}_{int(use_crop)}_{rot}_out.pdf")
                        self.assertTrue(self.editor.open_pdf_file(src))
                        self.assertTrue(self.editor.save_pdf_to_path(out))

                        with fitz.open(out) as adoc:
                            ap_page = adoc[0]
                            self.assertEqual(ap_page.rotation, 0)
                            w_after = list(ap_page.widgets())[0]
                            for c_exp, c_got in zip(exp_rect, w_after.rect):
                                self.assertAlmostEqual(c_got, c_exp, delta=0.5)
                            kt, kv = adoc.xref_get_key(w_after.xref, "AP/N")
                            sub_txt = adoc.xref_object(int(kv.split()[0]), compressed=False) if kt == "xref" else kv
                            self.assertNotIn("replace me", sub_txt)
                            self.assertEqual(_count_channel_diffs(pix_b, ap_page.get_pixmap(dpi=72, alpha=False)), 0)

        # Even if _rotate_widget_ap_entries raises, widget /Rect must not be double-transformed by fallback loop
        d = fitz.open()
        p = d.new_page(width=300, height=400)
        ap_x = d.get_new_xref()
        d.update_object(ap_x, "<</Type/XObject/Subtype/Form/BBox[0 0 40 20]/Matrix[1 0 0 1 0 0]>>")
        d.update_stream(ap_x, b"q 1 0 0 rg 0 0 40 20 re f Q")
        wx = d.get_new_xref()
        d.update_object(
            wx,
            f"<</Type/Annot/Subtype/Widget/FT/Btn/Ff 65536/T(b)/P {p.xref} 0 R/Rect[50 50 90 70]/F 4/AP<</N {ap_x} 0 R>>>>",
        )
        d.xref_set_key(p.xref, "Annots", f"[{wx} 0 R]")
        d.xref_set_key(d.pdf_catalog(), "AcroForm", f"<</Fields[{wx} 0 R]>>")
        p.set_rotation(90)
        raw_err = d.tobytes()
        d.close()
        with fitz.open("pdf", raw_err) as chk:
            exp_r = list(chk[0].widgets())[0].rect * chk[0].rotation_matrix
        with fitz.open("pdf", raw_err) as td:
            with mock.patch.object(pdf_normalize, "_rotate_widget_ap_entries", side_effect=RuntimeError("boom")):
                pdf_normalize._normalize_page_for_export(td[0])
            got_r = list(td[0].widgets())[0].rect
            for c_exp, c_got in zip(exp_r, got_r):
                self.assertAlmostEqual(c_got, c_exp, delta=0.5)

    def test_r5_pdf02_shared_non_widget_ap_streams_do_not_alias_across_pages_or_flags(self):
        """R5-PDF-02: Shared Stamp /AP/N streams across pages or normal+NoRotate annots must detach before /Matrix edits."""
        cross_cases = (
            ("rot90_rot0_std", 90, 0, False, False),
            ("rot90_rot0_crop", 90, 0, True, False),
            ("rot90_rot0_ind_ap", 90, 0, False, True),
            ("rot90_rot90_std", 90, 90, False, False),
            ("rot90_rot90_crop", 90, 90, True, True),
        )
        for label, r0, r1, use_crop, ind_ap in cross_cases:
            with self.subTest(case=label):
                d = fitz.open()
                d.new_page(width=300, height=400)
                d.new_page(width=300, height=400)
                ap = d.get_new_xref()
                d.update_object(ap, "<</Type/XObject/Subtype/Form/BBox[0 0 80 30]/Matrix[1 0 0 1 0 0]>>")
                d.update_stream(ap, b"q 1 0 0 rg 0 0 40 30 re f 0 0 1 rg 40 0 40 30 re f Q")
                if ind_ap:
                    ap_dict = d.get_new_xref()
                    d.update_object(ap_dict, f"<</N {ap} 0 R>>")
                    ap_spec = f"/AP {ap_dict} 0 R"
                else:
                    ap_spec = f"/AP<</N {ap} 0 R>>"
                a0, a1 = d.get_new_xref(), d.get_new_xref()
                d.update_object(a0, f"<</Type/Annot/Subtype/Stamp/Rect[50 50 130 80]/F 4 {ap_spec}>>")
                d.update_object(a1, f"<</Type/Annot/Subtype/Stamp/Rect[50 50 130 80]/F 4 {ap_spec}>>")
                d.xref_set_key(d.page_xref(0), "Annots", f"[{a0} 0 R]")
                d.xref_set_key(d.page_xref(1), "Annots", f"[{a1} 0 R]")
                if use_crop:
                    d[0].set_cropbox(fitz.Rect(15, 15, 285, 385))
                    if r1 != 0:
                        d[1].set_cropbox(fitz.Rect(15, 15, 285, 385))
                d[0].set_rotation(r0)
                d[1].set_rotation(r1)
                raw = d.tobytes()
                d.close()

                with fitz.open("pdf", raw) as bdoc:
                    pb0 = bdoc[0].get_pixmap(dpi=72, alpha=False)
                    pb1 = bdoc[1].get_pixmap(dpi=72, alpha=False)
                src = self._write_file(f"r5_02_{label}.pdf", raw)
                out = os.path.join(self.tmpdir.name, f"r5_02_{label}_out.pdf")
                self.assertTrue(self.editor.open_pdf_file(src))
                self.assertTrue(self.editor.save_pdf_to_path(out))
                with fitz.open(out) as adoc:
                    self.assertEqual(adoc[0].rotation, 0)
                    self.assertEqual(adoc[1].rotation, 0)
                    self.assertEqual(_count_channel_diffs(pb0, adoc[0].get_pixmap(dpi=72, alpha=False)), 0)
                    self.assertEqual(_count_channel_diffs(pb1, adoc[1].get_pixmap(dpi=72, alpha=False)), 0)

        for use_crop in (False, True):
            for rot in (90, 180, 270):
                with self.subTest(case="same_page_normal_norotate", crop=use_crop, rot=rot):
                    d = fitz.open()
                    p = d.new_page(width=300, height=400)
                    ap = d.get_new_xref()
                    d.update_object(ap, "<</Type/XObject/Subtype/Form/BBox[0 0 80 30]/Matrix[1 0 0 1 0 0]>>")
                    d.update_stream(ap, b"q 1 0 0 rg 0 0 40 30 re f 0 0 1 rg 40 0 40 30 re f Q")
                    a0, a1 = d.get_new_xref(), d.get_new_xref()
                    d.update_object(a0, f"<</Type/Annot/Subtype/Stamp/Rect[50 50 130 80]/F 4/AP<</N {ap} 0 R>>>>")
                    d.update_object(a1, f"<</Type/Annot/Subtype/Stamp/Rect[50 200 130 230]/F 20/AP<</N {ap} 0 R>>>>")
                    d.xref_set_key(p.xref, "Annots", f"[{a0} 0 R {a1} 0 R]")
                    if use_crop:
                        p.set_cropbox(fitz.Rect(15, 15, 285, 385))
                    p.set_rotation(rot)
                    raw = d.tobytes()
                    d.close()

                    with fitz.open("pdf", raw) as bdoc:
                        pb = bdoc[0].get_pixmap(dpi=72, alpha=False)
                    src = self._write_file(f"r5_02_same_{int(use_crop)}_{rot}.pdf", raw)
                    out = os.path.join(self.tmpdir.name, f"r5_02_same_{int(use_crop)}_{rot}_out.pdf")
                    self.assertTrue(self.editor.open_pdf_file(src))
                    self.assertTrue(self.editor.save_pdf_to_path(out))
                    with fitz.open(out) as adoc:
                        self.assertEqual(adoc[0].rotation, 0)
                        self.assertEqual(_count_channel_diffs(pb, adoc[0].get_pixmap(dpi=72, alpha=False)), 0)

    def test_r5_pdf03_apless_rotatable_freetext_preserves_orientation_on_both_paths(self):
        """R5-PDF-03: Rotatable /AP-less FreeText with omitted /Rotate writes (0 - orig_rot) % 360 on both paths."""
        for use_crop in (False, True):
            for rot in (90, 180, 270):
                with self.subTest(crop=use_crop, rot=rot):
                    d = fitz.open()
                    p = d.new_page(width=300, height=400)
                    ax = d.get_new_xref()
                    d.update_object(
                        ax,
                        "<</Type/Annot/Subtype/FreeText/Rect[40 120 160 160]/F 4/Contents(NoAP)"
                        "/DA(/Helv 12 Tf 0 g)/C[1 0.9 0.9]>>",
                    )
                    d.xref_set_key(p.xref, "Annots", f"[{ax} 0 R]")
                    if use_crop:
                        p.set_cropbox(fitz.Rect(20, 20, 280, 380))
                    p.set_rotation(rot)
                    raw = d.tobytes()
                    d.close()

                    with fitz.open("pdf", raw) as bdoc:
                        pb = bdoc[0].get_pixmap(dpi=72, alpha=False)
                    src = self._write_file(f"r5_03_{int(use_crop)}_{rot}.pdf", raw)
                    out = os.path.join(self.tmpdir.name, f"r5_03_{int(use_crop)}_{rot}_out.pdf")
                    self.assertTrue(self.editor.open_pdf_file(src))
                    self.assertTrue(self.editor.save_pdf_to_path(out))
                    with fitz.open(out) as adoc:
                        p_a = adoc[0]
                        self.assertEqual(p_a.rotation, 0)
                        self.assertEqual(list(p_a.annots())[0].rotation, (0 - rot) % 360)
                        self.assertEqual(_count_channel_diffs(pb, p_a.get_pixmap(dpi=72, alpha=False)), 0)

    def test_r5_pdf04_apless_norotate_widget_keeps_mk_rotation_on_uncropped_pages(self):
        """R5-PDF-04: /AP-less NoRotate widgets preserve /MK /R and rotatable widgets regenerate /AP with or without /NeedAppearances."""
        for need_ap in (True, False):
            for use_crop in (False, True):
                for rot in (90, 180, 270):
                    with self.subTest(need_ap=need_ap, crop=use_crop, rot=rot):
                        d = fitz.open()
                        p = d.new_page(width=300, height=400)
                        w_norot, w_rot = d.get_new_xref(), d.get_new_xref()
                        d.update_object(
                            w_norot,
                            f"<</Type/Annot/Subtype/Widget/FT/Tx/T(NoRot)/V(AB)/DA(/Helv 14 Tf 0 g)"
                            f"/MK<</R 0/BC[1 0 0]/BG[1 1 0]>>/P {p.xref} 0 R/Rect[60 120 160 155]/F 20>>",
                        )
                        d.update_object(
                            w_rot,
                            f"<</Type/Annot/Subtype/Widget/FT/Tx/T(Rot)/V(CD)/DA(/Helv 14 Tf 0 g)"
                            f"/MK<</R 0/BC[0 0 1]/BG[0.9 1 0.9]>>/P {p.xref} 0 R/Rect[60 220 160 255]/F 4>>",
                        )
                        d.xref_set_key(p.xref, "Annots", f"[{w_norot} 0 R {w_rot} 0 R]")
                        na_flag = "/NeedAppearances true" if need_ap else ""
                        d.xref_set_key(d.pdf_catalog(), "AcroForm", f"<</Fields[{w_norot} 0 R {w_rot} 0 R]{na_flag}>>")
                        if use_crop:
                            p.set_cropbox(fitz.Rect(15, 15, 285, 385))
                        p.set_rotation(rot)
                        raw = d.tobytes()
                        d.close()

                        with fitz.open("pdf", raw) as bdoc:
                            pb = bdoc[0].get_pixmap(dpi=72, alpha=False)
                        src = self._write_file(f"r5_04_{int(need_ap)}_{int(use_crop)}_{rot}.pdf", raw)
                        out = os.path.join(self.tmpdir.name, f"r5_04_{int(need_ap)}_{int(use_crop)}_{rot}_out.pdf")
                        self.assertTrue(self.editor.open_pdf_file(src))
                        self.assertTrue(self.editor.save_pdf_to_path(out))
                        with fitz.open(out) as adoc:
                            p_a = adoc[0]
                            self.assertEqual(p_a.rotation, 0)
                            by_name = {w.field_name: w for w in p_a.widgets()}
                            self.assertEqual(pdf_normalize._get_widget_mk_rotation(adoc, by_name["NoRot"].xref), 0)
                            self.assertEqual(
                                pdf_normalize._get_widget_mk_rotation(adoc, by_name["Rot"].xref), (0 - rot) % 360
                            )
                            self.assertEqual(_count_channel_diffs(pb, p_a.get_pixmap(dpi=72, alpha=False)), 0)

    def test_r6_pdf01_nonwidget_ap_subdict_and_rd_streams_preserve_appearance_and_structure(self):
        """R6-PDF-01: Non-widget annots with /AP/N state subdicts or /AP/R|/D rotate cleanly without /Matrix pollution."""
        # 1. All 48 combos: Stamp, FreeText, FileAttachment, Watermark x crop x rot x rotatable/NoRotate with /AP/N subdict
        for subtype in ("Stamp", "FreeText", "FileAttachment", "Watermark"):
            for use_crop in (False, True):
                for rot in (90, 180, 270):
                    for no_rot in (False, True):
                        with self.subTest(mode="subdict", subtype=subtype, crop=use_crop, rot=rot, no_rot=no_rot):
                            d = fitz.open()
                            p = d.new_page(width=300, height=400)
                            fx = d.get_new_xref()
                            d.update_object(fx, "<</Type/XObject/Subtype/Form/BBox[0 0 80 40]/Matrix[1 0 0 1 0 0]>>")
                            d.update_stream(
                                fx,
                                b"q 1 0 0 rg 0 0 20 40 re f 0 0 1 rg 0 0 80 10 re f 0 1 0 rg 60 25 20 15 re f Q",
                            )
                            ax = d.get_new_xref()
                            flags = 20 if no_rot else 4
                            extra = "/DA(/Helv 12 Tf 0 g)/Contents(Hi)/Rotate 90" if subtype == "FreeText" else ""
                            d.update_object(
                                ax,
                                f"<</Type/Annot/Subtype/{subtype}/Rect[80 160 160 200]/F {flags}{extra}"
                                f"/AS/State#201/AP<</N<</State#201 {fx} 0 R/Off null>>>>>>",
                            )
                            d.xref_set_key(p.xref, "Annots", f"[{ax} 0 R]")
                            if use_crop:
                                p.set_cropbox(fitz.Rect(15, 20, 285, 380))
                            p.set_rotation(rot)
                            raw = d.tobytes()
                            d.close()

                            with fitz.open("pdf", raw) as bdoc:
                                pb = bdoc[0].get_pixmap(dpi=72, alpha=False)
                            tag = f"r6_sub_{subtype}_{int(use_crop)}_{rot}_{int(no_rot)}"
                            src = self._write_file(f"{tag}.pdf", raw)
                            out = os.path.join(self.tmpdir.name, f"{tag}_out.pdf")
                            self.assertTrue(self.editor.open_pdf_file(src))
                            self.assertTrue(self.editor.save_pdf_to_path(out))
                            with fitz.open(out) as adoc:
                                p_a = adoc[0]
                                self.assertEqual(p_a.rotation, 0)
                                self.assertEqual(_count_channel_diffs(pb, p_a.get_pixmap(dpi=72, alpha=False)), 0)
                                a_out = list(p_a.annots())[0]
                                nt, nv = adoc.xref_get_key(a_out.xref, "AP/N")
                                sub_raw = adoc.xref_object(int(nv.split()[0]), compressed=True) if nt == "xref" else nv
                                self.assertNotIn("/Matrix", sub_raw)
                                self.assertIn("/State#201", sub_raw)
                                if subtype == "FreeText":
                                    self.assertEqual(a_out.rotation, 90 if no_rot else (90 - rot) % 360)

        # 2. Direct /AP/N + /AP/R + /AP/D streams on rotatable & NoRotate Stamp/FreeText/FileAttachment across both paths
        for subtype in ("Stamp", "FreeText", "FileAttachment"):
            for use_crop in (False, True):
                for rot in (90, 180, 270):
                    for no_rot in (False, True):
                        with self.subTest(mode="nrd", subtype=subtype, crop=use_crop, rot=rot, no_rot=no_rot):
                            d = fitz.open()
                            p = d.new_page(width=300, height=400)
                            sxs = {}
                            for key, cmd in (
                                ("N", b"q 1 0 0 rg 0 0 20 40 re f 0 0 1 rg 0 0 80 10 re f Q"),
                                ("R", b"q 0 1 0 rg 0 0 20 40 re f Q"),
                                ("D", b"q 0 0 1 rg 0 0 20 40 re f Q"),
                            ):
                                sx = d.get_new_xref()
                                d.update_object(sx, "<</Type/XObject/Subtype/Form/BBox[0 0 80 40]/Matrix[1 0 0 1 0 0]>>")
                                d.update_stream(sx, cmd)
                                sxs[key] = sx
                            ax = d.get_new_xref()
                            flags = 20 if no_rot else 4
                            extra = "/DA(/Helv 12 Tf 0 g)/Contents(Hi)" if subtype == "FreeText" else ""
                            d.update_object(
                                ax,
                                f"<</Type/Annot/Subtype/{subtype}/Rect[80 160 160 200]/F {flags}{extra}"
                                f"/AP<</N {sxs['N']} 0 R/R {sxs['R']} 0 R/D {sxs['D']} 0 R>>>>",
                            )
                            d.xref_set_key(p.xref, "Annots", f"[{ax} 0 R]")
                            if use_crop:
                                p.set_cropbox(fitz.Rect(15, 20, 285, 380))
                            p.set_rotation(rot)
                            raw = d.tobytes()
                            d.close()

                            with fitz.open("pdf", raw) as bdoc:
                                pb = bdoc[0].get_pixmap(dpi=72, alpha=False)
                            tag = f"r6_nrd_{subtype}_{int(use_crop)}_{rot}_{int(no_rot)}"
                            src = self._write_file(f"{tag}.pdf", raw)
                            out = os.path.join(self.tmpdir.name, f"{tag}_out.pdf")
                            self.assertTrue(self.editor.open_pdf_file(src))
                            self.assertTrue(self.editor.save_pdf_to_path(out))
                            with fitz.open(out) as adoc:
                                p_a = adoc[0]
                                self.assertEqual(p_a.rotation, 0)
                                self.assertEqual(_count_channel_diffs(pb, p_a.get_pixmap(dpi=72, alpha=False)), 0)
                                a_out = list(p_a.annots())[0]
                                exp_lin = (1.0, 0.0, 0.0, 1.0) if no_rot else pdf_normalize._rot_cw_linear(rot)
                                for subk in ("N", "R", "D"):
                                    st, sv = adoc.xref_get_key(a_out.xref, f"AP/{subk}")
                                    self.assertEqual(st, "xref")
                                    _, mv = adoc.xref_get_key(int(sv.split()[0]), "Matrix")
                                    nums = pdf_normalize._parse_pdf_float_array(mv)
                                    self.assertGreaterEqual(len(nums), 4)
                                    for i in range(4):
                                        self.assertAlmostEqual(nums[i], exp_lin[i], places=4)


if __name__ == "__main__":
    unittest.main()
