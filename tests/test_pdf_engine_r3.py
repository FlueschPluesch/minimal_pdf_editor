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
from PyQt6.QtCore import QSettings
from PyQt6.QtGui import QImage
from PyQt6.QtWidgets import QApplication, QMessageBox

_env_isolation.configure_isolated_qsettings()

import editor.pdf_fonts as pdf_fonts
from editor.pixmap_items import MovablePixmapItem
import main as editor_main


def _count_channel_diffs(pix1, pix2, tol=5) -> int:
    assert (pix1.width, pix1.height) == (pix2.width, pix2.height), (
        f"Pixmap size mismatch: {(pix1.width, pix1.height)} vs {(pix2.width, pix2.height)}"
    )
    if pix1.samples == pix2.samples:
        return 0
    return sum(1 for a, b in zip(pix1.samples, pix2.samples) if abs(a - b) > tol)


class PdfEngineR3Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = _env_isolation.get_shared_qapp()
        cls._orig_default_fmt = QSettings.defaultFormat()
        cls._settings_dir = tempfile.TemporaryDirectory(prefix="mpe_pdf_r3_settings_")
        QSettings.setDefaultFormat(QSettings.Format.IniFormat)
        QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, cls._settings_dir.name)

    @classmethod
    def tearDownClass(cls):
        QSettings.setDefaultFormat(cls._orig_default_fmt)
        _env_isolation.configure_isolated_qsettings()
        cls._settings_dir.cleanup()

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(prefix="mpe_pdf_r3_case_")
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


class TestPdfEngineRound3Fixes(PdfEngineR3Base):
    def test_r3_pdf01_inline_annots_direct_and_indirect_array_on_rotated_std_and_cropped(self):
        """R3-PDF-01: Direct inline /Annots dicts must never raise bad xref or shift links off-page."""
        tricky_uri = "https://example.com/(a<<b)>>"
        for use_crop in (False, True):
            for indirect_annots in (False, True):
                for rot in (90, 180, 270):
                    with self.subTest(crop=use_crop, indirect_annots=indirect_annots, rot=rot):
                        doc = fitz.open()
                        page = doc.new_page(width=600, height=800)
                        page.insert_link(
                            {
                                "kind": fitz.LINK_URI,
                                "from": fitz.Rect(150, 220, 300, 260),
                                "uri": tricky_uri,
                            }
                        )
                        hl = page.add_highlight_annot(fitz.Rect(150, 230, 300, 255))
                        hl.update()

                        # Convert the Link into a direct inline <<...>> dict while keeping Highlight indirect
                        inline_parts = []
                        found_link = False
                        for info in page.annot_xrefs():
                            axref = info[0]
                            sub = doc.xref_get_key(axref, "Subtype")[1]
                            if sub == "/Link":
                                inline_parts.append(doc.xref_object(axref, compressed=True))
                                found_link = True
                            else:
                                inline_parts.append(f"{axref} 0 R")
                        self.assertTrue(found_link, "Test setup failed to create /Link annotation")
                        arr_str = "[ " + " ".join(inline_parts) + " ]"
                        if indirect_annots:
                            arr_xref = doc.get_new_xref()
                            doc.update_object(arr_xref, arr_str)
                            doc.xref_set_key(page.xref, "Annots", f"{arr_xref} 0 R")
                        else:
                            doc.xref_set_key(page.xref, "Annots", arr_str)

                        if use_crop:
                            page.set_cropbox(fitz.Rect(80, 100, 500, 700))
                        page.set_rotation(rot)
                        raw = doc.tobytes()
                        doc.close()

                        src_path = self._write_file(f"inline_{use_crop}_{indirect_annots}_{rot}.pdf", raw)
                        out_path = os.path.join(self.tmpdir.name, f"inline_out_{use_crop}_{indirect_annots}_{rot}.pdf")

                        with fitz.open(src_path) as before_doc:
                            p_before = before_doc[0]
                            self.assertTrue(
                                any(entry[0] == 0 for entry in p_before.annot_xrefs()),
                                f"Expected inline annot xref==0 before save, got {p_before.annot_xrefs()}",
                            )
                            links_before = [(fitz.Rect(l["from"]), l.get("uri")) for l in p_before.get_links()]
                            self.assertEqual(len(links_before), 1)
                            pix_before = p_before.get_pixmap(dpi=72)

                        self.assertTrue(self.editor.open_pdf_file(src_path))
                        self.assertTrue(self.editor.save_pdf_to_path(out_path))

                        with fitz.open(out_path) as after_doc:
                            p_after = after_doc[0]
                            self.assertEqual(p_after.rotation, 0)
                            self.assertTrue(all(entry[0] > 0 for entry in p_after.annot_xrefs()))
                            links_after = [(fitz.Rect(l["from"]), l.get("uri")) for l in p_after.get_links()]
                            self.assertEqual(len(links_after), 1)
                            for (r_b, u_b), (r_a, u_a) in zip(links_before, links_after):
                                self.assertEqual(u_a, u_b)
                                for c_b, c_a in zip(r_b, r_a):
                                    self.assertAlmostEqual(c_a, c_b, delta=0.5)
                            pix_after = p_after.get_pixmap(dpi=72)
                            self.assertEqual(_count_channel_diffs(pix_before, pix_after), 0)

    def test_r3_pdf02_acroform_widgets_mk_rotation_preserved_across_rotations_and_types(self):
        """R3-PDF-02: Widget /MK /R must update to (old_mk_r - orig_rot) % 360 on both normalization paths."""
        # 1. Exhaustive 12 rot x old_mk_r matrix for Text widgets on both standard and cropped pages
        for use_crop in (False, True):
            for rot in (90, 180, 270):
                for mk_r in (0, 90, 180, 270):
                    with self.subTest(crop=use_crop, rot=rot, mk_r=mk_r):
                        doc = fitz.open()
                        p = doc.new_page(width=600, height=800)
                        w = fitz.Widget()
                        w.field_type = fitz.PDF_WIDGET_TYPE_TEXT
                        w.field_name = "fld_txt"
                        w.field_value = "ABCDEF"
                        w.rect = fitz.Rect(200, 200, 230, 400) if (mk_r % 180 == 90) else fitz.Rect(200, 200, 400, 230)
                        p.add_widget(w)
                        w0 = list(p.widgets())[0]
                        if mk_r:
                            doc.xref_set_key(w0.xref, "MK/R", str(mk_r))
                        w0.update()
                        if use_crop:
                            p.set_cropbox(fitz.Rect(50, 50, 550, 750))
                        p.set_rotation(rot)
                        raw = doc.tobytes()
                        doc.close()

                        doc = fitz.open("pdf", raw)
                        p = doc[0]
                        pix_before = p.get_pixmap(dpi=72)
                        pdf_fonts._normalize_page_for_export(p)
                        out_bytes = doc.tobytes()
                        doc.close()

                        doc2 = fitz.open("pdf", out_bytes)
                        p2 = doc2[0]
                        self.assertEqual(p2.rotation, 0)
                        w_after = list(p2.widgets())[0]
                        expected_mk_r = (mk_r - rot) % 360
                        self.assertEqual(pdf_fonts._get_widget_mk_rotation(doc2, w_after.xref), expected_mk_r)
                        pix_after = p2.get_pixmap(dpi=72)
                        self.assertEqual(_count_channel_diffs(pix_before, pix_after), 0)
                        doc2.close()

        # 2. Checkbox, ComboBox, and indirect /MK dictionary on both paths
        for use_crop in (False, True):
            for wtype_name, wtype, val in (
                ("CHECKBOX", fitz.PDF_WIDGET_TYPE_CHECKBOX, True),
                ("COMBOBOX", fitz.PDF_WIDGET_TYPE_COMBOBOX, "OptA"),
            ):
                for rot in (90, 180, 270):
                    with self.subTest(crop=use_crop, wtype=wtype_name, rot=rot):
                        doc = fitz.open()
                        p = doc.new_page(width=600, height=800)
                        w = fitz.Widget()
                        w.field_type = wtype
                        w.field_name = f"fld_{wtype_name}"
                        if wtype == fitz.PDF_WIDGET_TYPE_COMBOBOX:
                            w.choice_values = ["OptA", "OptB"]
                        w.field_value = val
                        w.rect = (
                            fitz.Rect(200, 200, 230, 350)
                            if wtype == fitz.PDF_WIDGET_TYPE_COMBOBOX
                            else fitz.Rect(200, 200, 230, 230)
                        )
                        p.add_widget(w)
                        w0 = list(p.widgets())[0]
                        # Put /MK in an indirect object to test indirect /MK resolution & safe cloning
                        mk_xref = doc.get_new_xref()
                        doc.update_object(mk_xref, f"<< /R {rot} >>")
                        doc.xref_set_key(w0.xref, "MK", f"{mk_xref} 0 R")
                        w0.update()
                        if use_crop:
                            p.set_cropbox(fitz.Rect(50, 50, 550, 750))
                        p.set_rotation(rot)
                        raw = doc.tobytes()
                        doc.close()

                        doc = fitz.open("pdf", raw)
                        p = doc[0]
                        pix_before = p.get_pixmap(dpi=72)
                        pdf_fonts._normalize_page_for_export(p)
                        out_bytes = doc.tobytes()
                        doc.close()

                        doc2 = fitz.open("pdf", out_bytes)
                        p2 = doc2[0]
                        w_after = list(p2.widgets())[0]
                        self.assertEqual(pdf_fonts._get_widget_mk_rotation(doc2, w_after.xref), 0)
                        pix_after = p2.get_pixmap(dpi=72)
                        self.assertEqual(_count_channel_diffs(pix_before, pix_after), 0)
                        doc2.close()

    def test_r3_pdf03_edit_pdf_preserves_1bit_explicit_hard_mask_same_and_mismatched_size(self):
        """R3-PDF-03: 1-bit explicit /Mask streams (colorspace=None, alpha=1) must composite with alpha intact."""
        doc = fitz.open()
        pg = doc.new_page(width=240, height=200)

        # Same-size 8x8 1-bit /Mask: top 4 rows 0xF0 (left 4 transparent, right 4 opaque), bottom 4 rows 0x0F
        mask8 = doc.get_new_xref()
        doc.update_object(
            mask8,
            "<< /Type /XObject /Subtype /Image /Width 8 /Height 8 /BitsPerComponent 1 /ImageMask true >>",
        )
        doc.update_stream(mask8, bytes([0xF0] * 4 + [0x0F] * 4))
        img_same = doc.get_new_xref()
        doc.update_object(
            img_same,
            f"<< /Type /XObject /Subtype /Image /Width 8 /Height 8 /BitsPerComponent 8 "
            f"/ColorSpace /DeviceRGB /Mask {mask8} 0 R >>",
        )
        doc.update_stream(img_same, bytes([255, 0, 0] * 64))

        # Mismatched-size 4x4 1-bit /Mask on 8x8 base: left half transparent (0xC0 = 1100xxxx), right half opaque
        mask4 = doc.get_new_xref()
        doc.update_object(
            mask4,
            "<< /Type /XObject /Subtype /Image /Width 4 /Height 4 /BitsPerComponent 1 /ImageMask true >>",
        )
        doc.update_stream(mask4, bytes([0xC0] * 4))
        img_mis = doc.get_new_xref()
        doc.update_object(
            img_mis,
            f"<< /Type /XObject /Subtype /Image /Width 8 /Height 8 /BitsPerComponent 8 "
            f"/ColorSpace /DeviceRGB /Mask {mask4} 0 R >>",
        )
        doc.update_stream(img_mis, bytes([0, 255, 0] * 64))

        doc.xref_set_key(pg.xref, "Resources", f"<< /XObject << /ImSame {img_same} 0 R /ImMis {img_mis} 0 R >> >>")
        fitz.TOOLS._insert_contents(
            pg,
            b"q 80 0 0 80 20 60 cm /ImSame Do Q\nq 80 0 0 80 130 60 cm /ImMis Do Q\n",
            True,
        )
        raw = doc.tobytes()
        doc.close()

        # Direct helper verification for both same-size and mismatched-size 1-bit /Mask
        with fitz.open("pdf", raw) as chk_doc:
            for xref, smask, expected_rgb in ((img_same, mask8, (255, 0, 0)), (img_mis, mask4, (0, 255, 0))):
                bp = fitz.Pixmap(chk_doc, xref)
                mp = fitz.Pixmap(chk_doc, smask)
                self.assertIsNone(mp.colorspace)
                self.assertEqual(mp.alpha, 1)
                qi = self.editor._composite_smask_qimage(bp, mp)
                self.assertFalse(qi.isNull())
                self.assertTrue(qi.hasAlphaChannel())
                self.assertEqual(qi.pixelColor(0, 0).alpha(), 0)
                c_opaque = qi.pixelColor(7, 0)
                self.assertEqual(c_opaque.alpha(), 255)
                self.assertEqual((c_opaque.red(), c_opaque.green(), c_opaque.blue()), expected_rgb)

        # Full edit_pdf() verification
        src_path = self._write_file("explicit_hard_masks.pdf", raw)
        self.assertTrue(self.editor.open_pdf_file(src_path))
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.editor.edit_pdf()

        img_items = [
            it
            for it in self.editor.scene.items()
            if isinstance(it, MovablePixmapItem) and it.type_str == "image"
        ]
        self.assertEqual(len(img_items), 2)
        for item in img_items:
            qi = item.pixmap().toImage().convertToFormat(QImage.Format.Format_RGBA8888)
            self.assertEqual(qi.pixelColor(0, 0).alpha(), 0)
            self.assertEqual(qi.pixelColor(qi.width() - 1, 0).alpha(), 255)
        self.assertEqual(len(self.editor.doc[0].get_images(full=True)), 0)

    def test_r3_pdf04_indirect_rect_quadpoints_line_and_inklist_arrays_on_rotated_cropped_page(self):
        """R3-PDF-04: Indirect /Rect, /QuadPoints, /L, /InkList (and indirect InkList sub-arrays) must transform."""
        for rot in (90, 180, 270):
            with self.subTest(rot=rot):
                doc = fitz.open()
                p = doc.new_page(width=600, height=800)
                p.insert_link(
                    {
                        "kind": fitz.LINK_URI,
                        "from": fitz.Rect(150, 220, 300, 260),
                        "uri": "https://indirect.example.com",
                    }
                )
                p.add_highlight_annot(fitz.Rect(150, 230, 300, 255)).update()
                p.add_line_annot(fitz.Point(150, 350), fitz.Point(350, 390)).update()
                p.add_ink_annot([[(150, 450), (220, 480), (290, 460)], [(160, 500), (240, 520)]]).update()

                # Turn /Rect (Link), /QuadPoints (Highlight), /L (Line), /InkList & inner stroke (Ink) into indirect xrefs
                for info in p.annot_xrefs():
                    axref = info[0]
                    sub = doc.xref_get_key(axref, "Subtype")[1]
                    if sub == "/Link":
                        _, rval = doc.xref_get_key(axref, "Rect")
                        rx = doc.get_new_xref()
                        doc.update_object(rx, rval)
                        doc.xref_set_key(axref, "Rect", f"{rx} 0 R")
                    elif sub == "/Highlight":
                        _, qval = doc.xref_get_key(axref, "QuadPoints")
                        qx = doc.get_new_xref()
                        doc.update_object(qx, qval)
                        doc.xref_set_key(axref, "QuadPoints", f"{qx} 0 R")
                    elif sub == "/Line":
                        _, lval = doc.xref_get_key(axref, "L")
                        lx = doc.get_new_xref()
                        doc.update_object(lx, lval)
                        doc.xref_set_key(axref, "L", f"{lx} 0 R")
                    elif sub == "/Ink":
                        _, ival = doc.xref_get_key(axref, "InkList")
                        # Wrap first stroke as an indirect sub-array inside an indirect /InkList array!
                        inner = ival.strip()[1:-1]
                        subs = [s for s in inner.split("]") if "[" in s]
                        first_sub = subs[0][subs[0].index("[") :] + "]"
                        second_sub = subs[1][subs[1].index("[") :] + "]"
                        s1_xref = doc.get_new_xref()
                        doc.update_object(s1_xref, first_sub)
                        ink_xref = doc.get_new_xref()
                        doc.update_object(ink_xref, f"[ {s1_xref} 0 R {second_sub} ]")
                        doc.xref_set_key(axref, "InkList", f"{ink_xref} 0 R")

                p.set_cropbox(fitz.Rect(80, 100, 500, 700))
                p.set_rotation(rot)
                raw = doc.tobytes()
                doc.close()

                doc = fitz.open("pdf", raw)
                p = doc[0]
                links_before = [(fitz.Rect(l["from"]), l.get("uri")) for l in p.get_links()]
                pix_before = p.get_pixmap(dpi=72)
                pdf_fonts._normalize_page_for_export(p)
                out_bytes = doc.tobytes()
                doc.close()

                doc2 = fitz.open("pdf", out_bytes)
                p2 = doc2[0]
                self.assertEqual(p2.rotation, 0)
                links_after = [(fitz.Rect(l["from"]), l.get("uri")) for l in p2.get_links()]
                self.assertEqual(len(links_after), len(links_before))
                for (r_b, u_b), (r_a, u_a) in zip(links_before, links_after):
                    self.assertEqual(u_a, u_b)
                    for c_b, c_a in zip(r_b, r_a):
                        self.assertAlmostEqual(c_a, c_b, delta=0.5)
                pix_after = p2.get_pixmap(dpi=72)
                self.assertEqual(_count_channel_diffs(pix_before, pix_after), 0)
                doc2.close()

    def test_r3_pdf05_norotate_stamp_and_rotatable_redact_caret_file_ap_on_both_paths(self):
        """R3-PDF-05: NoRotate stamps must stay upright; Redact/Caret/FileAttachment /AP must rotate cleanly."""
        cases = (
            (
                "Stamp_NoRotate",
                lambda p: (
                    lambda a: (a.set_flags(a.flags | fitz.PDF_ANNOT_IS_NO_ROTATE), a.update())
                )(p.add_stamp_annot(fitz.Rect(300, 450, 440, 510), stamp=0)),
            ),
            (
                "Stamp_Normal",
                lambda p: p.add_stamp_annot(fitz.Rect(300, 450, 440, 510), stamp=0).update(),
            ),
            (
                "Redact",
                lambda p: p.add_redact_annot(
                    fitz.Rect(150, 300, 350, 360), text="REDACT", fill=(0, 0, 0), text_color=(1, 1, 1)
                ).update(),
            ),
            (
                "Caret",
                lambda p: p.add_caret_annot(fitz.Point(200, 300)).update(),
            ),
            (
                "FileAttachment",
                lambda p: p.add_file_annot(fitz.Point(200, 300), b"payload", "note.txt").update(),
            ),
        )
        for use_crop in (False, True):
            for name, add_fn in cases:
                for rot in (90, 180, 270):
                    with self.subTest(crop=use_crop, case=name, rot=rot):
                        doc = fitz.open()
                        p = doc.new_page(width=600, height=800)
                        add_fn(p)
                        if use_crop:
                            p.set_cropbox(fitz.Rect(80, 100, 500, 700))
                        p.set_rotation(rot)
                        raw = doc.tobytes()
                        doc.close()

                        doc = fitz.open("pdf", raw)
                        p = doc[0]
                        pix_before = p.get_pixmap(dpi=72)
                        pdf_fonts._normalize_page_for_export(p)
                        out_bytes = doc.tobytes()
                        doc.close()

                        doc2 = fitz.open("pdf", out_bytes)
                        p2 = doc2[0]
                        self.assertEqual(p2.rotation, 0)
                        pix_after = p2.get_pixmap(dpi=72)
                        self.assertEqual(_count_channel_diffs(pix_before, pix_after), 0)
                        doc2.close()

    def test_r3_pdf06_edit_pdf_standalone_1bit_stencil_mask_preserves_color_alpha_and_undo(self):
        """R3-PDF-06: Standalone /ImageMask true stencil masks keep fill color + alpha instead of inverted opaque B&W."""
        for rot in (0, 90):
            with self.subTest(rot=rot):
                doc = fitz.open()
                pg = doc.new_page(width=200, height=200)
                im_xref = doc.get_new_xref()
                doc.update_object(
                    im_xref,
                    "<< /Type /XObject /Subtype /Image /Width 8 /Height 8 /BitsPerComponent 1 /ImageMask true >>",
                )
                # Top 4 rows: left half transparent (1), right half painted blue (0); bottom 4 rows swapped
                doc.update_stream(im_xref, bytes([0xF0] * 4 + [0x0F] * 4))
                doc.xref_set_key(pg.xref, "Resources", f"<< /XObject << /ImStencil {im_xref} 0 R >> >>")
                fitz.TOOLS._insert_contents(pg, b"q 0 0 1 rg 80 0 0 80 20 20 cm /ImStencil Do Q\n", True)
                if rot:
                    pg.set_rotation(rot)
                raw = doc.tobytes()
                doc.close()

                src_path = self._write_file(f"stencil_rot{rot}.pdf", raw)
                self.assertTrue(self.editor.open_pdf_file(src_path))
                with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
                    self.editor.edit_pdf()

                img_items = [
                    it
                    for it in self.editor.scene.items()
                    if isinstance(it, MovablePixmapItem) and it.type_str == "image"
                ]
                self.assertEqual(len(img_items), 1)
                qi = img_items[0].pixmap().toImage().convertToFormat(QImage.Format.Format_RGBA8888)
                self.assertTrue(qi.hasAlphaChannel())

                # Inspect the 4 quadrants: 2 must be transparent (alpha==0) and 2 must be opaque blue (not white/black!)
                w, h = qi.width(), qi.height()
                quad_colors = [
                    qi.pixelColor(w // 4, h // 4),
                    qi.pixelColor((3 * w) // 4, h // 4),
                    qi.pixelColor(w // 4, (3 * h) // 4),
                    qi.pixelColor((3 * w) // 4, (3 * h) // 4),
                ]
                transparent_quads = [c for c in quad_colors if c.alpha() == 0]
                blue_quads = [c for c in quad_colors if c.alpha() >= 240 and c.blue() > 220 and c.red() < 20 and c.green() < 20]
                self.assertEqual(len(transparent_quads), 2, f"Expected 2 transparent quadrants, got {[c.getRgb() for c in quad_colors]}")
                self.assertEqual(len(blue_quads), 2, f"Expected 2 opaque blue quadrants, got {[c.getRgb() for c in quad_colors]}")

                # Underlying stencil mask removed from base PDF
                self.assertEqual(len(self.editor.doc[0].get_images(full=True)), 0)

                # Undo restores original stencil mask in PDF and removes extracted item; Redo reapplies cleanly
                self.editor.undo()
                self.assertEqual(len(self.editor.doc[0].get_images(full=True)), 1)
                self.editor.redo()
                self.assertEqual(len(self.editor.doc[0].get_images(full=True)), 0)

    def test_r3_pdf06_null_colorspace_fallback_does_not_crash(self):
        """R3-PDF-06: Pixmap fallback path handles NULL-colorspace alpha-only pixmaps without ValueError."""
        doc = fitz.open()
        pg = doc.new_page(width=120, height=120)
        im_xref = doc.get_new_xref()
        doc.update_object(
            im_xref,
            "<< /Type /XObject /Subtype /Image /Width 8 /Height 8 /BitsPerComponent 1 /ImageMask true >>",
        )
        doc.update_stream(im_xref, bytes([0xF0] * 8))
        doc.xref_set_key(pg.xref, "Resources", f"<< /XObject << /ImNull {im_xref} 0 R >> >>")
        fitz.TOOLS._insert_contents(pg, b"q 40 0 0 40 20 20 cm /ImNull Do Q\n", True)
        raw = doc.tobytes()
        doc.close()

        src_path = self._write_file("null_cs_fallback.pdf", raw)
        self.assertTrue(self.editor.open_pdf_file(src_path))
        # Force ImageMask detection off and extract_image to None to exercise the fitz.Pixmap fallback directly
        orig_get_key = fitz.Document.xref_get_key

        def fake_get_key(self_doc, xref, key):
            if key == "ImageMask":
                return ("null", "null")
            return orig_get_key(self_doc, xref, key)

        with (
            mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes),
            mock.patch.object(fitz.Document, "xref_get_key", fake_get_key),
            mock.patch.object(fitz.Document, "extract_image", return_value=None),
        ):
            self.editor.edit_pdf()

        img_items = [
            it
            for it in self.editor.scene.items()
            if isinstance(it, MovablePixmapItem) and it.type_str == "image"
        ]
        self.assertEqual(len(img_items), 1)
        qi = img_items[0].pixmap().toImage().convertToFormat(QImage.Format.Format_RGBA8888)
        self.assertEqual(qi.pixelColor(0, 0).alpha(), 0)
        self.assertEqual(qi.pixelColor(7, 0).alpha(), 255)


if __name__ == "__main__":
    unittest.main()
