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
from PyQt6.QtCore import QBuffer, QByteArray, QIODevice, QPointF, QRectF, Qt
from PyQt6.QtGui import QColor, QImage, QPixmap
from PyQt6.QtWidgets import QApplication, QDialog, QFileDialog, QInputDialog, QMessageBox

from editor.constants import PDF_ZOOM
from editor.export_dialog import ExportFinalDialog
from editor.page_ops_mixin import parse_page_range
from editor.pixmap_items import MovablePixmapItem
from editor.redaction_item import RedactionItem
from editor.security_dialog import PDFSecurityDialog
from editor.text_highlight_items import HighlightItem, MovableTextItem
from editor.window import PDFEditor


def _make_multipage_pdf(pages_text: list[str], *, width: float = 400.0, height: float = 600.0) -> bytes:
    doc = fitz.open()
    for text in pages_text:
        p = doc.new_page(width=width, height=height)
        p.insert_text((50, 80), text, fontsize=14)
    raw = doc.tobytes(garbage=4, deflate=True)
    doc.close()
    return raw


class Batch2BaseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = _env_isolation.get_shared_qapp()

    def setUp(self):
        _env_isolation.reset_isolated_qsettings()
        self.tmpdir = tempfile.TemporaryDirectory(prefix="mpe_b2_case_")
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


class TestTrueRedaction(Batch2BaseTest):
    def test_redaction_tool_lifecycle_state_roundtrip_and_permanent_export(self):
        # Create PDF with sensitive text, public text, and a bright red embedded image
        doc = fitz.open()
        p = doc.new_page(width=450, height=500)
        p.insert_text((50, 80), "SECRET_IBAN_DE89", fontsize=14)
        p.insert_text((50, 220), "PUBLIC_KEEP_ME", fontsize=14)

        red_img = QImage(120, 80, QImage.Format.Format_RGB888)
        red_img.fill(QColor(240, 20, 20))
        ba = QByteArray()
        buf = QBuffer(ba)
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        red_img.save(buf, "PNG")
        p.insert_image(fitz.Rect(50, 300, 170, 380), stream=bytes(ba.data()))

        in_path = self._write_file("sensitive.pdf", doc.tobytes(garbage=4, deflate=True))
        doc.close()

        self.assertTrue(self.editor.open_pdf_file(in_path))

        # Activate redact tool & drag over the secret text and the red image
        self.editor.activate_redact()
        self.assertEqual(self.editor.current_tool, "redaction")
        self.assertTrue(self.editor.btn_redact.isChecked())

        self.editor.start_redaction(QPointF(40 * PDF_ZOOM, 60 * PDF_ZOOM))
        self.editor.update_redaction_preview(QPointF(260 * PDF_ZOOM, 95 * PDF_ZOOM))
        self.editor.finish_redaction(QPointF(260 * PDF_ZOOM, 95 * PDF_ZOOM))
        # Tool stays active for additional redactions
        self.assertEqual(self.editor.current_tool, "redaction")

        self.editor.start_redaction(QPointF(45 * PDF_ZOOM, 295 * PDF_ZOOM))
        self.editor.finish_redaction(QPointF(175 * PDF_ZOOM, 385 * PDF_ZOOM))

        self.editor.cancel_active_tool()
        self.assertIsNone(self.editor.current_tool)
        self.assertFalse(self.editor.btn_redact.isChecked())

        redactions = [it for it in self.editor.scene.items() if isinstance(it, RedactionItem)]
        self.assertEqual(len(redactions), 2)

        # Undo & Redo preserve RedactionItems
        self.editor.undo()
        self.assertEqual(len([it for it in self.editor.scene.items() if isinstance(it, RedactionItem)]), 1)
        self.editor.redo()
        self.assertEqual(len([it for it in self.editor.scene.items() if isinstance(it, RedactionItem)]), 2)

        # Also add an overlaid MovableTextItem underneath the first redaction -> must also be destroyed!
        ov = MovableTextItem("OVERLAY_SECRET", font_size=12)
        ov.setPos(60 * PDF_ZOOM, 68 * PDF_ZOOM)
        self.editor.scene.addItem(ov)

        # Export clean redacted PDF
        out_path = os.path.join(self.tmpdir.name, "redacted_clean.pdf")
        self.assertTrue(self.editor.save_pdf_to_path(out_path, flatten=True, subset_fonts=True))

        with fitz.open(out_path) as out_doc:
            self.assertEqual(out_doc.embfile_names(), [])
            text_after = out_doc[0].get_text()
            self.assertNotIn("SECRET_IBAN_DE89", text_after)
            self.assertNotIn("OVERLAY_SECRET", text_after)
            self.assertIn("PUBLIC_KEEP_ME", text_after)
            self.assertEqual(out_doc[0].search_for("SECRET_IBAN_DE89"), [])

            # Verify the red image region is permanently blacked out (no bright red pixels left)
            pix = out_doc[0].get_pixmap(matrix=fitz.Matrix(1, 1), alpha=False)
            r, g, b = pix.pixel(100, 340)
            self.assertLess(r, 20)
            self.assertLess(g, 20)
            self.assertLess(b, 20)

    def test_redaction_guards_editable_save_and_locks_export_dialog_flatten(self):
        in_path = self._write_file("warn.pdf", _make_multipage_pdf(["Secret"]))
        self.assertTrue(self.editor.open_pdf_file(in_path))
        r = RedactionItem(QRectF(0, 0, 120, 40))
        r.setPos(60, 60)
        self.editor.scene.addItem(r)
        self.assertTrue(self.editor._has_redactions())

        # ExportFinalDialog locks chk_flatten checked when redactions are present
        dlg = ExportFinalDialog(self.editor, has_redactions=True)
        try:
            self.assertTrue(dlg.chk_flatten.isChecked())
            self.assertFalse(dlg.chk_flatten.isEnabled())
            self.assertTrue(dlg.get_options()["flatten"])
        finally:
            _env_isolation.destroy_qt_widget(dlg)

        # save_pdf() prompts warning; 'cancel' aborts without calling save_pdf_to_path
        with mock.patch.object(self.editor, "_confirm_editable_save_with_redactions", return_value="cancel"), \
             mock.patch.object(self.editor, "save_pdf_to_path") as mock_save:
            self.assertFalse(self.editor.save_pdf())
            mock_save.assert_not_called()

        # 'export' redirects to export_final_pdf()
        with mock.patch.object(self.editor, "_confirm_editable_save_with_redactions", return_value="export"), \
             mock.patch.object(self.editor, "export_final_pdf", return_value=True) as mock_exp:
            self.assertTrue(self.editor.save_pdf())
            mock_exp.assert_called_once()


class TestPDFSecurityManager(Batch2BaseTest):
    def test_set_change_and_remove_aes256_password_and_permissions(self):
        in_path = self._write_file("plain.pdf", _make_multipage_pdf(["Confidential"]))
        self.assertTrue(self.editor.open_pdf_file(in_path))

        # 1. Set user password + restricted permissions (print allowed, copy/modify disallowed)
        def _exec_set_pw(dlg_self):
            dlg_self.edit_user_pw.setText("TopSecret#2026")
            dlg_self.edit_confirm_pw.setText("TopSecret#2026")
            dlg_self.chk_allow_print.setChecked(True)
            dlg_self.chk_allow_copy.setChecked(False)
            dlg_self.chk_allow_modify.setChecked(False)
            dlg_self._on_apply()
            return QDialog.DialogCode.Accepted

        with mock.patch.object(PDFSecurityDialog, "exec", _exec_set_pw), \
             mock.patch.object(QMessageBox, "information"):
            self.assertTrue(self.editor.manage_pdf_security())

        self.assertTrue(self.editor.is_dirty)
        enc_path = os.path.join(self.tmpdir.name, "protected.pdf")
        self.assertTrue(self.editor.save_pdf_to_path(enc_path, flatten=True))

        with fitz.open(enc_path) as d_enc:
            self.assertTrue(d_enc.needs_pass)
            self.assertFalse(d_enc.authenticate("wrong"))
            rc = d_enc.authenticate("TopSecret#2026")
            self.assertEqual(rc, 2)  # authenticated as user so permissions are enforced
            self.assertTrue(bool(d_enc.permissions & fitz.PDF_PERM_PRINT))
            self.assertFalse(bool(d_enc.permissions & fitz.PDF_PERM_COPY))

        # 2. Switch to owner-only permission lock (no open password, print disallowed, copy allowed)
        def _exec_owner_only(dlg_self):
            dlg_self.edit_user_pw.setText("")
            dlg_self.edit_confirm_pw.setText("")
            dlg_self.chk_allow_print.setChecked(False)
            dlg_self.chk_allow_copy.setChecked(True)
            dlg_self.chk_allow_modify.setChecked(True)
            dlg_self._on_apply()
            return QDialog.DialogCode.Accepted

        with mock.patch.object(PDFSecurityDialog, "exec", _exec_owner_only), \
             mock.patch.object(QMessageBox, "information"):
            self.assertTrue(self.editor.manage_pdf_security())

        owner_path = os.path.join(self.tmpdir.name, "owner_only.pdf")
        self.assertTrue(self.editor.save_pdf_to_path(owner_path, flatten=True))

        with fitz.open(owner_path) as d_own:
            self.assertFalse(d_own.needs_pass)
            self.assertTrue(bool((d_own.metadata or {}).get("encryption")))
            self.assertFalse(bool(d_own.permissions & fitz.PDF_PERM_PRINT))
            self.assertTrue(bool(d_own.permissions & fitz.PDF_PERM_COPY))

        # 3. Re-open owner-only PDF and REMOVE protection completely
        self.assertTrue(self.editor.open_pdf_file(owner_path))
        self.assertTrue(self.editor.pdf_owner_only_encrypted)

        def _exec_remove(dlg_self):
            dlg_self._on_remove()
            return QDialog.DialogCode.Accepted

        with mock.patch.object(PDFSecurityDialog, "exec", _exec_remove), \
             mock.patch.object(QMessageBox, "information"):
            self.assertTrue(self.editor.manage_pdf_security())

        unlocked_path = os.path.join(self.tmpdir.name, "unlocked.pdf")
        self.assertTrue(self.editor.save_pdf_to_path(unlocked_path, flatten=True))

        with fitz.open(unlocked_path) as d_un:
            self.assertFalse(d_un.needs_pass)
            self.assertFalse(bool((d_un.metadata or {}).get("encryption")))

    def test_security_dialog_rejects_mismatched_passwords(self):
        dlg = PDFSecurityDialog(self.editor)
        try:
            dlg.edit_user_pw.setText("abc")
            dlg.edit_confirm_pw.setText("xyz")
            with mock.patch.object(QMessageBox, "warning") as mock_warn:
                dlg._on_apply()
                mock_warn.assert_called_once()
            self.assertIsNone(dlg.get_result())
        finally:
            _env_isolation.destroy_qt_widget(dlg)


class TestPagesSidebarAndPageOperations(Batch2BaseTest):
    def test_parse_page_range(self):
        self.assertEqual(parse_page_range("1", 5), [0])
        self.assertEqual(parse_page_range("1-3, 5", 5), [0, 1, 2, 4])
        self.assertEqual(parse_page_range("4-2", 5), [3, 2, 1])
        for bad in ("", "0", "6", "1-6", "a-b", "1,,2", "1-2-3"):
            with self.assertRaises(ValueError):
                parse_page_range(bad, 5)

    def test_rotate_page_transforms_annotations_and_four_rotations_return_to_origin(self):
        in_path = self._write_file("rot.pdf", _make_multipage_pdf(["PageOne", "PageTwo"], width=400.0, height=600.0))
        self.assertTrue(self.editor.open_pdf_file(in_path))

        p1_start = self.editor.page_rects[0]["start_y"]
        p2_start = self.editor.page_rects[1]["start_y"]

        txt = MovableTextItem("ROT_TXT", font_size=16)
        txt.setPos(100.0, p1_start + 150.0)
        self.editor.scene.addItem(txt)

        hl = HighlightItem(QRectF(0, 0, 120.0, 30.0), QColor(255, 235, 0))
        hl.setPos(80.0, p1_start + 220.0)
        self.editor.scene.addItem(hl)
        hl.set_comment("Rotate me")

        red = RedactionItem(QRectF(0, 0, 100.0, 25.0))
        red.setPos(50.0, p1_start + 300.0)
        self.editor.scene.addItem(red)

        p2_txt = MovableTextItem("PAGE2_STAY", font_size=14)
        p2_txt.setPos(70.0, p2_start + 90.0)
        self.editor.scene.addItem(p2_txt)

        orig_txt_center = txt.sceneBoundingRect().center()
        orig_hl_pos = QPointF(hl.pos())
        orig_hl_rect = QRectF(hl.rect())
        orig_red_pos = QPointF(red.pos())

        # Rotate page 1 clockwise 90 deg -> becomes landscape (width 600, height 400)
        self.assertTrue(self.editor.rotate_page(90, page_idx=0))
        self.assertEqual(self.editor.doc[0].rotation, 90)
        self.assertGreater(self.editor.doc[0].rect.width, self.editor.doc[0].rect.height)

        # Page 2 annotation must keep exact page-local offset +90 despite page 1 height shrink
        p2_new_start = self.editor.page_rects[1]["start_y"]
        p2_items = [it for it in self.editor.scene.items() if isinstance(it, MovableTextItem) and it.toPlainText() == "PAGE2_STAY"]
        self.assertEqual(len(p2_items), 1)
        self.assertAlmostEqual(p2_items[0].pos().y() - p2_new_start, 90.0, places=1)

        # Rotate 3 more times (total 360 deg) -> all items return to original positions!
        for _ in range(3):
            self.assertTrue(self.editor.rotate_page(90, page_idx=0))

        self.assertEqual(self.editor.doc[0].rotation, 0)
        txt_after = [it for it in self.editor.scene.items() if isinstance(it, MovableTextItem) and it.toPlainText() == "ROT_TXT"][0]
        hl_after = [it for it in self.editor.scene.items() if isinstance(it, HighlightItem)][0]
        red_after = [it for it in self.editor.scene.items() if isinstance(it, RedactionItem)][0]

        self.assertAlmostEqual(txt_after.sceneBoundingRect().center().x(), orig_txt_center.x(), delta=1.5)
        self.assertAlmostEqual(txt_after.sceneBoundingRect().center().y(), orig_txt_center.y(), delta=1.5)
        self.assertAlmostEqual(txt_after.rotation() % 360.0, 0.0, delta=0.1)
        self.assertAlmostEqual(hl_after.pos().x(), orig_hl_pos.x(), delta=1.0)
        self.assertAlmostEqual(hl_after.pos().y(), orig_hl_pos.y(), delta=1.0)
        self.assertAlmostEqual(hl_after.rect().width(), orig_hl_rect.width(), delta=1.0)
        self.assertAlmostEqual(red_after.pos().x(), orig_red_pos.x(), delta=1.0)
        self.assertAlmostEqual(red_after.pos().y(), orig_red_pos.y(), delta=1.0)

        # Undo restores previous 270 deg state cleanly
        self.editor.undo()
        self.assertEqual(self.editor.doc[0].rotation, 270)

    def test_rotate_middle_page_keeps_the_right_annotation_at_each_center(self):
        path = self._write_file("stacked.pdf", _make_multipage_pdf(["A", "B", "C"]))
        self.assertTrue(self.editor.open_pdf_file(path))
        rows = self.editor.page_rects
        pixmap = QPixmap(60, 30)
        pixmap.fill(QColor("blue"))
        image = MovablePixmapItem(pixmap, item_type="image")
        image.setScaleXY(1.7, 0.6)
        for item, page, x, z in (
            (MovableTextItem("first"), 0, 60, 130),
            (image, 1, 110, 120),
            (MovableTextItem("middle"), 1, 270, 110),
            (MovableTextItem("last"), 2, 190, 100),
        ):
            item.setTransformOriginPoint(QPointF(12, 7))
            item.setRotation(25)
            item.setPos(x, rows[page]["start_y"] + 180)
            item.setZValue(z)
            self.editor.scene.addItem(item)

        def centers():
            return {
                item.zValue(): item.sceneBoundingRect().center()
                for item in self.editor._iter_serialized_scene_items()
            }

        before = centers()
        self.assertTrue(self.editor.rotate_page(90, page_idx=1))
        after = centers()
        offset = rows[1]["start_y"]
        self.assertEqual(after[130], before[130])
        for z in (110, 120):
            self.assertAlmostEqual(after[z].x(), rows[1]["height"] - (before[z].y() - offset), delta=0.1)
            self.assertAlmostEqual(after[z].y(), offset + before[z].x(), delta=0.1)
        self.assertAlmostEqual(after[100].x(), before[100].x(), delta=0.1)
        self.assertAlmostEqual(
            after[100].y() - self.editor.page_rects[2]["start_y"],
            before[100].y() - rows[2]["start_y"], delta=0.1,
        )
        self.editor.undo()
        self.assertEqual(centers(), before)
        self.editor.redo()
        self.assertEqual(centers(), after)
        self.assertTrue(self.editor.rotate_page(-90, page_idx=1))
        for z, point in centers().items():
            self.assertLess((point - before[z]).manhattanLength(), 0.1)

    def test_a4_preserves_pivots_and_equal_z_stacking(self):
        path = self._write_file("fit.pdf", _make_multipage_pdf(["A"], width=288, height=432))
        self.assertTrue(self.editor.open_pdf_file(path))
        for text in ("below", "above"):
            item = MovableTextItem(text)
            item.setPos(80, 160)
            item.setTransformOriginPoint(QPointF(40, 20))
            item.setRotation(30)
            item.setScale(1.5)
            item.setZValue(100)
            self.editor.scene.addItem(item)
        before = item.sceneBoundingRect().center()
        self.assertTrue(self.editor.apply_crop_or_normalize({"mode": "normalize_a4", "page_indices": [0]}))
        items = list(self.editor._iter_serialized_scene_items())
        rect = self.editor.doc[0].rect
        factor = rect.height / 432
        pad = (rect.width - 288 * factor) * PDF_ZOOM / 2
        after = next(it for it in items if it.toPlainText() == "above").sceneBoundingRect().center()
        self.assertAlmostEqual(after.x(), pad + factor * before.x(), delta=1)
        self.assertAlmostEqual(after.y(), factor * before.y(), delta=1)
        self.assertEqual([it.toPlainText() for it in items], ["above", "below"])

    def test_a4_keeps_rotated_pdf_content_under_its_annotation(self):
        with fitz.open() as doc:
            for angle in (0, 90, 180, 270):
                page = doc.new_page(width=320, height=480)
                page.draw_rect(fitz.Rect(76, 113, 116, 153), fill=(1, 0, 0))
                page.set_cropbox(fitz.Rect(16, 24, 304, 456))
                page.set_rotation(angle)
            path = self._write_file("targets.pdf", doc.tobytes())
        self.assertTrue(self.editor.open_pdf_file(path))
        for i, page in enumerate(self.editor.doc):
            center = fitz.Point(80, 109) * page.rotation_matrix
            marker = HighlightItem(QRectF(0, 0, 12, 12), QColor("yellow"))
            marker.setPos(center.x * PDF_ZOOM - 6, self.editor.page_rects[i]["start_y"] + center.y * PDF_ZOOM - 6)
            self.editor.scene.addItem(marker)
        self.assertTrue(self.editor.apply_crop_or_normalize({"mode": "normalize_a4", "page_indices": [0, 1, 2, 3]}))
        for item in self.editor._iter_serialized_scene_items():
            pos = item.sceneBoundingRect().center()
            row = self.editor._get_page_for_y_nearest(pos.y())
            page = self.editor.doc[row["page_num"]]
            pixel = page.get_pixmap().pixel(round(pos.x() / PDF_ZOOM), round((pos.y() - row["start_y"]) / PDF_ZOOM))
            self.assertEqual(pixel, (255, 0, 0), msg=f"page {row['page_num']}")

    def test_asymmetric_crop_moves_annotations_in_display_axes(self):
        with fitz.open() as doc:
            for angle in (0, 90, 180, 270):
                page = doc.new_page(width=300, height=400)
                page.set_rotation(angle)
            path = self._write_file("crop.pdf", doc.tobytes())
        self.assertTrue(self.editor.open_pdf_file(path))
        for i, row in enumerate(self.editor.page_rects):
            text = MovableTextItem(str(i))
            text.setPos(180, row["start_y"] + 200)
            self.editor.scene.addItem(text)

        def check_offsets(margins):
            for item in self.editor._iter_serialized_scene_items():
                i = int(item.toPlainText())
                left, top = margins[i]
                y = item.y() - self.editor.page_rects[i]["start_y"]
                self.assertAlmostEqual(item.x(), 180 - left * PDF_ZOOM * 72 / 25.4, delta=0.01)
                self.assertAlmostEqual(y, 200 - top * PDF_ZOOM * 72 / 25.4, delta=0.01)

        pages = [0, 1, 2, 3]
        self.assertTrue(self.editor.apply_crop_or_normalize({
            "mode": "crop", "page_indices": pages,
            "left_mm": 2, "top_mm": 3, "right_mm": 5, "bottom_mm": 7,
        }))
        check_offsets([(2, 3), (7, 2), (5, 7), (3, 5)])
        self.assertTrue(self.editor.apply_crop_or_normalize({"mode": "reset_crop", "page_indices": pages}))
        check_offsets([(0, 0)] * 4)

    def test_reorder_duplicate_extract_and_pages_sidebar(self):
        in_path = self._write_file("multi.pdf", _make_multipage_pdf(["ALPHA", "BETA", "GAMMA"]))
        self.assertTrue(self.editor.open_pdf_file(in_path))

        # Place distinctive text on Page 1 (ALPHA) and Page 3 (GAMMA)
        t1 = MovableTextItem("ON_ALPHA")
        t1.setPos(60, self.editor.page_rects[0]["start_y"] + 120)
        self.editor.scene.addItem(t1)

        t3 = MovableTextItem("ON_GAMMA")
        t3.setPos(60, self.editor.page_rects[2]["start_y"] + 140)
        self.editor.scene.addItem(t3)

        # Show sidebar and check thumbnails
        self.assertFalse(self.editor.pages_sidebar.isVisible())
        self.editor.toggle_pages_sidebar()
        self.assertTrue(self.editor.pages_sidebar.isVisible())
        self.assertEqual(self.editor.pages_sidebar.list_widget.count(), 3)

        # Reorder [2, 0, 1] -> GAMMA, ALPHA, BETA
        self.assertTrue(self.editor.reorder_pages([2, 0, 1]))
        self.assertEqual([p.get_text().strip() for p in self.editor.doc], ["GAMMA", "ALPHA", "BETA"])

        txts = {it.toPlainText(): it for it in self.editor.scene.items() if isinstance(it, MovableTextItem)}
        self.assertAlmostEqual(txts["ON_GAMMA"].pos().y() - self.editor.page_rects[0]["start_y"], 140.0, delta=1.0)
        self.assertAlmostEqual(txts["ON_ALPHA"].pos().y() - self.editor.page_rects[1]["start_y"], 120.0, delta=1.0)

        # Duplicate page 2 (ALPHA) -> GAMMA, ALPHA, ALPHA, BETA (4 pages) and duplicates ON_ALPHA too
        self.assertTrue(self.editor.duplicate_page(page_idx=1))
        self.assertEqual([p.get_text().strip() for p in self.editor.doc], ["GAMMA", "ALPHA", "ALPHA", "BETA"])
        self.assertEqual(self.editor.pages_sidebar.list_widget.count(), 4)
        alpha_notes = [it for it in self.editor.scene.items() if isinstance(it, MovableTextItem) and it.toPlainText() == "ON_ALPHA"]
        self.assertEqual(len(alpha_notes), 2)

        # Undo duplicate -> back to 3 pages
        self.editor.undo()
        self.assertEqual(len(self.editor.doc), 3)
        self.assertEqual(self.editor.pages_sidebar.list_widget.count(), 3)

        # Extract pages "1, 2" (GAMMA, ALPHA) into a new standalone PDF
        ext_path = os.path.join(self.tmpdir.name, "extracted.pdf")
        with mock.patch.object(QInputDialog, "getText", return_value=("1, 2", True)), \
             mock.patch.object(QFileDialog, "getSaveFileName", return_value=(ext_path, "")), \
             mock.patch.object(QMessageBox, "information"):
            self.assertTrue(self.editor.extract_pages())

        with fitz.open(ext_path) as d_ext:
            self.assertEqual(len(d_ext), 2)
            self.assertEqual(d_ext.embfile_names(), [])
            self.assertIn("GAMMA", d_ext[0].get_text())
            self.assertIn("ON_GAMMA", d_ext[0].get_text().replace("\xa0", " "))
            self.assertIn("ALPHA", d_ext[1].get_text())
            self.assertIn("ON_ALPHA", d_ext[1].get_text().replace("\xa0", " "))


if __name__ == "__main__":
    unittest.main()
