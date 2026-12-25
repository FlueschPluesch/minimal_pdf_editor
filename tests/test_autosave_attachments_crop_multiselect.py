"""Tests for Batch 6: Auto-Save/Crash-Recovery (plain + AES-256), Embedded Attachments, Marquee Multi-Select, and Crop/A4."""

import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

import _env_isolation

_env_isolation.configure_isolated_qsettings()

import pymupdf as fitz
from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import QColor, QPixmap
from PyQt6.QtWidgets import QApplication, QGraphicsView, QMessageBox

from editor.attachments_dialog import INTERNAL_EMBFILE_NAMES, AttachmentsDialog, list_foreign_attachments
from editor.autosave import (
    clear_autosave_snapshot,
    get_autosave_dir,
    has_autosave_snapshot,
    read_autosave_metadata,
    restore_autosave_snapshot,
    save_autosave_snapshot,
)
from editor.crop_dialog import (
    CropAndNormalizeDialog,
    apply_crop_margins_to_doc,
    build_a4_normalized_pdf_bytes,
    reset_crop_to_mediabox,
)
from editor.pixmap_items import MovablePixmapItem
from editor.text_highlight_items import HighlightItem, MovableTextItem
from editor.window import PDFEditor


class TestAutoSaveAttachmentsCropMultiSelect(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="pdf_batch6_test_")
        clear_autosave_snapshot()
        self.editor = PDFEditor(skip_first_run=True)
        self.editor._bypass_unsaved_prompt = True
        self.editor.resize(1200, 800)
        self.editor.show()
        QApplication.processEvents()

    def tearDown(self):
        clear_autosave_snapshot()
        self.editor._bypass_unsaved_prompt = True
        self.editor.close()
        self.editor.deleteLater()
        QApplication.processEvents()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _make_pdf(self, name="sample.pdf", pages=None, password=None, attachments=None) -> str:
        path = os.path.join(self.tmpdir, name)
        with fitz.open() as doc:
            for w, h, label in pages or [(595.0, 842.0, "Hello Page 1")]:
                p = doc.new_page(width=w, height=h)
                p.insert_text((72, 100), label, fontsize=14)
            for k, (fname, data) in (attachments or {}).items():
                doc.embfile_add(k, data, filename=fname)
            if password:
                doc.save(
                    path,
                    encryption=fitz.PDF_ENCRYPT_AES_256,
                    user_pw=password,
                    owner_pw="owner-secret",
                )
            else:
                doc.save(path)
        return path

    # ------------------------------------------------------------------
    # 1. Auto-Save & Crash-Recovery (Plain + AES-256 Encrypted)
    # ------------------------------------------------------------------
    def test_autosave_plain_snapshot_restore_and_mark_clean_cleanup(self):
        pdf_path = self._make_pdf("plain_doc.pdf")
        self.assertTrue(self.editor.open_pdf_file(pdf_path))
        self.assertFalse(save_autosave_snapshot(self.editor))  # Not dirty yet

        self.editor.save_to_history()
        txt = MovableTextItem("RECOVER_ME_PLAIN_42")
        txt.setPos(120.0, 140.0)
        self.editor.scene.addItem(txt)
        self.assertTrue(self.editor.is_dirty)

        self.assertTrue(save_autosave_snapshot(self.editor))
        self.assertTrue(has_autosave_snapshot())
        meta = read_autosave_metadata()
        self.assertIsNotNone(meta)
        self.assertEqual(meta["original_filename"], "plain_doc")
        self.assertFalse(meta["pdf_encrypted"])

        # Simulate fresh launch recovering the snapshot into a brand-new editor instance
        recovered = PDFEditor(skip_first_run=True)
        recovered._bypass_unsaved_prompt = True
        try:
            self.assertTrue(restore_autosave_snapshot(recovered))
            self.assertTrue(recovered.is_dirty)
            texts = [it.toPlainText() for it in recovered.scene.items() if isinstance(it, MovableTextItem)]
            self.assertIn("RECOVER_ME_PLAIN_42", texts)

            # Saving cleanly removes the autosave snapshot
            recovered.mark_clean()
            self.assertFalse(has_autosave_snapshot())
        finally:
            recovered.close()
            recovered.deleteLater()
            QApplication.processEvents()

    def test_autosave_encrypted_pdf_leaves_zero_plaintext_on_disk(self):
        pw = "TopSecret#2026"
        secret_note = "CONFIDENTIAL_SALARY_999888"
        pdf_path = self._make_pdf("vault.pdf", pages=[(595.0, 842.0, "Vault Body Secret")], password=pw)

        with patch("PyQt6.QtWidgets.QInputDialog.getText", return_value=(pw, True)):
            self.assertTrue(self.editor.open_pdf_file(pdf_path))

        self.editor.save_to_history()
        txt = MovableTextItem(secret_note)
        txt.setPos(100.0, 120.0)
        self.editor.scene.addItem(txt)

        self.assertTrue(save_autosave_snapshot(self.editor))
        autosave_dir = get_autosave_dir()
        meta = read_autosave_metadata(autosave_dir)
        self.assertIsNotNone(meta)
        self.assertTrue(meta["pdf_encrypted"])
        self.assertNotIn("items_state_json", meta)
        self.assertIn("encrypted_state_file", meta)

        # Verify ZERO plaintext leak across ALL files in autosave_dir
        self.assertIn("mpe_test_isolated_", autosave_dir)
        for fname in os.listdir(autosave_dir):
            with open(os.path.join(autosave_dir, fname), "rb") as f:
                raw = f.read()
            self.assertNotIn(secret_note.encode("utf-8"), raw, f"Plaintext annotation leaked in {fname}!")
            self.assertNotIn(b"Vault Body Secret", raw, f"Plaintext PDF text leaked in {fname}!")

        # Recover into a fresh editor by supplying the password
        recovered = PDFEditor(skip_first_run=True)
        recovered._bypass_unsaved_prompt = True
        try:
            with patch("PyQt6.QtWidgets.QInputDialog.getText", return_value=(pw, True)):
                self.assertTrue(restore_autosave_snapshot(recovered, autosave_dir))
            self.assertTrue(recovered.is_dirty)
            self.assertEqual(recovered.pdf_password, pw)
            texts = [it.toPlainText() for it in recovered.scene.items() if isinstance(it, MovableTextItem)]
            self.assertIn(secret_note, texts)
        finally:
            recovered.close()
            recovered.deleteLater()
            QApplication.processEvents()

    # ------------------------------------------------------------------
    # 2. PDF Embedded Attachments Manager (ZUGFeRD / Factur-X XML etc.)
    # ------------------------------------------------------------------
    def test_attachments_list_add_remove_and_undo_ignores_internal(self):
        xml_bytes = b"<?xml version='1.0'?><Invoice><ID>INV-2026-01</ID></Invoice>"
        pdf_path = self._make_pdf(
            "invoice.pdf",
            attachments={"factur-x.xml": ("factur-x.xml", xml_bytes)},
        )
        self.assertTrue(self.editor.open_pdf_file(pdf_path))

        # Verify list_foreign_attachments excludes internal editor_state / original_pdf on a saved editable PDF
        saved_editable = os.path.join(self.tmpdir, "invoice_editable.pdf")
        self.assertTrue(self.editor.save_pdf_to_path(saved_editable, flatten=False))
        with fitz.open(saved_editable) as saved_doc:
            raw_names = set(saved_doc.embfile_names())
            self.assertTrue(INTERNAL_EMBFILE_NAMES.issubset(raw_names))
            foreign_in_saved = [e["name"] for e in list_foreign_attachments(saved_doc)]
            self.assertIn("factur-x.xml", foreign_in_saved)
            for internal in INTERNAL_EMBFILE_NAMES:
                self.assertNotIn(internal, foreign_in_saved)

        # Foreign attachments on open document show factur-x.xml
        foreign = list_foreign_attachments(self.editor.doc)
        names = [e["name"] for e in foreign]
        self.assertEqual(names, ["factur-x.xml"])

        # Attach a second file
        extra_path = os.path.join(self.tmpdir, "readme_attach.txt")
        with open(extra_path, "wb") as f:
            f.write(b"Attached contract addendum")
        self.assertTrue(self.editor.add_pdf_attachment(extra_path))
        foreign_after_add = [e["filename"] for e in list_foreign_attachments(self.editor.doc)]
        self.assertIn("readme_attach.txt", foreign_after_add)

        # Dialog displays both foreign attachments cleanly
        dlg = AttachmentsDialog(self.editor)
        self.assertEqual(dlg.list_widget.count(), 2)
        dlg.close()

        # Remove added attachment and verify Undo restores it
        self.assertTrue(self.editor.remove_pdf_attachment("readme_attach.txt"))
        self.assertNotIn("readme_attach.txt", [e["name"] for e in list_foreign_attachments(self.editor.doc)])
        self.editor.undo()
        self.assertIn("readme_attach.txt", [e["name"] for e in list_foreign_attachments(self.editor.doc)])

    # ------------------------------------------------------------------
    # 3. Marquee Selection (RubberBandDrag) & Multi-Select Bulk Actions
    # ------------------------------------------------------------------
    def test_marquee_drag_mode_and_multiselect_bulk_actions(self):
        self.assertEqual(self.editor.view.dragMode(), QGraphicsView.DragMode.RubberBandDrag)
        self.assertTrue(self.editor.open_pdf_file(self._make_pdf("canvas.pdf")))

        t1 = MovableTextItem("Item One")
        t1.setPos(100.0, 120.0)
        t2 = MovableTextItem("Item Two")
        t2.setPos(260.0, 200.0)
        r1 = MovablePixmapItem(QPixmap(60, 40), item_type="rect")
        r1.setPos(180.0, 280.0)
        for it in (t1, t2, r1):
            self.editor.scene.addItem(it)

        # Ctrl+A selects all annotations
        self.editor.select_all_items()
        QApplication.processEvents()
        self.assertEqual(len(self.editor.scene.selectedItems()), 3)
        # Contract: single-item FloatingMenu stays hidden while MultiSelectFloatingMenu is shown
        self.assertFalse(self.editor.floating_menu.isVisible())
        self.assertTrue(self.editor.multi_select_menu.isVisible())

        # Bulk Color changes all 3 items in a single undo step
        new_color = QColor(20, 140, 220)
        with patch("PyQt6.QtWidgets.QColorDialog.getColor", return_value=new_color):
            self.editor.change_selected_color()
        self.assertEqual(t1.defaultTextColor(), new_color)
        self.assertEqual(t2.defaultTextColor(), new_color)
        self.assertEqual(r1.color, new_color)

        # Align Left lines up all selected items' left edge
        self.assertTrue(self.editor.align_selected("left"))
        lefts = [it.sceneBoundingRect().left() for it in (t1, t2, r1)]
        self.assertAlmostEqual(lefts[0], lefts[1], delta=1.0)
        self.assertAlmostEqual(lefts[0], lefts[2], delta=1.0)

        # Align Top lines up all selected items' top edge
        self.assertTrue(self.editor.align_selected("top"))
        tops = [it.sceneBoundingRect().top() for it in (t1, t2, r1)]
        self.assertAlmostEqual(tops[0], tops[1], delta=1.0)
        self.assertAlmostEqual(tops[0], tops[2], delta=1.0)

        # Bulk Duplicate clones all 3 items at (+20, +20) offset
        before_count = len([it for it in self.editor.scene.items() if getattr(it, "type_str", None)])
        self.editor.duplicate_selected()
        after_count = len([it for it in self.editor.scene.items() if getattr(it, "type_str", None)])
        self.assertEqual(after_count, before_count * 2)
        self.assertEqual(len(self.editor.scene.selectedItems()), 3)

    # ------------------------------------------------------------------
    # 4. Crop Page Margins, Reset Crop & Normalize to A4
    # ------------------------------------------------------------------
    def test_crop_reset_and_normalize_to_a4_with_undo(self):
        # Page 0: small receipt (300 x 500 pt), Page 1: wide landscape (1000 x 600 pt)
        pdf_path = self._make_pdf(
            "mixed_sizes.pdf",
            pages=[(300.0, 500.0, "Receipt"), (1000.0, 600.0, "Wide Slide")],
        )
        self.assertTrue(self.editor.open_pdf_file(pdf_path))
        orig_w0 = float(self.editor.doc[0].rect.width)
        orig_h0 = float(self.editor.doc[0].rect.height)

        # Crop 10 mm from each edge of page 0
        self.assertTrue(
            self.editor.apply_crop_or_normalize(
                {"mode": "crop", "page_indices": [0], "top_mm": 10.0, "bottom_mm": 10.0, "left_mm": 10.0, "right_mm": 10.0}
            )
        )
        expected_trim = 20.0 * (72.0 / 25.4)
        self.assertAlmostEqual(float(self.editor.doc[0].rect.width), orig_w0 - expected_trim, delta=1.0)
        self.assertAlmostEqual(float(self.editor.doc[0].rect.height), orig_h0 - expected_trim, delta=1.0)

        # Excessive crop is rejected cleanly without mutating the document
        with patch.object(QMessageBox, "warning") as mock_warn:
            self.assertFalse(
                self.editor.apply_crop_or_normalize(
                    {"mode": "crop", "page_indices": [0], "top_mm": 200.0, "bottom_mm": 200.0, "left_mm": 0.0, "right_mm": 0.0}
                )
            )
            mock_warn.assert_called_once()

        # Reset Crop restores original MediaBox size
        self.assertTrue(self.editor.apply_crop_or_normalize({"mode": "reset_crop", "page_indices": [0]}))
        self.assertAlmostEqual(float(self.editor.doc[0].rect.width), orig_w0, delta=1.0)
        self.assertAlmostEqual(float(self.editor.doc[0].rect.height), orig_h0, delta=1.0)

        # Normalize both pages to A4 (page 0 -> Portrait A4, page 1 -> Landscape A4)
        self.assertTrue(self.editor.apply_crop_or_normalize({"mode": "normalize_a4", "page_indices": [0, 1]}))
        self.assertAlmostEqual(float(self.editor.doc[0].rect.width), 595.28, delta=1.0)
        self.assertAlmostEqual(float(self.editor.doc[0].rect.height), 841.89, delta=1.0)
        self.assertAlmostEqual(float(self.editor.doc[1].rect.width), 841.89, delta=1.0)
        self.assertAlmostEqual(float(self.editor.doc[1].rect.height), 595.28, delta=1.0)

        # Undo restores pre-normalization dimensions
        self.editor.undo()
        self.assertAlmostEqual(float(self.editor.doc[0].rect.width), orig_w0, delta=1.0)
        self.assertAlmostEqual(float(self.editor.doc[1].rect.width), 1000.0, delta=1.0)

    def test_crop_dialog_smoke(self):
        dlg = CropAndNormalizeDialog(self.editor, total_pages=3, current_page_1based=2)
        self.assertEqual(dlg.edit_range.text(), "2")
        dlg.spin_top.setValue(12.0)
        dlg._on_apply()
        res = dlg.get_result()
        self.assertEqual(res["mode"], "crop")
        self.assertEqual(res["page_indices"], [1])
        self.assertEqual(res["top_mm"], 12.0)
        dlg.close()

    def test_keyboard_shortcuts_dialog_and_f1_shortcut(self):
        self.assertEqual(self.editor.shortcut_help.key().toString(), "F1")
        dlg = self.editor._create_shortcuts_dialog()
        html = self.editor._build_shortcuts_html()
        for expected in ("Ctrl + Shift + E", "Ctrl + G", "F11", "Space + Drag", "Ctrl + A", "F1"):
            self.assertIn(expected, html)
        dlg.close()

    def test_document_view_and_lean_settings_menus(self):
        from PyQt6.QtWidgets import QMenu

        self.assertTrue(self.editor.new_blank_pdf())
        captured = {}

        def _capture(key, fn):
            labels = []

            def _fake_exec(menu_self, *args, **kwargs):
                labels.extend(a.text() for a in menu_self.actions() if a.text())
                return None

            with patch.object(QMenu, "exec", _fake_exec):
                fn()
            captured[key] = labels

        _capture("doc", self.editor.show_document_menu)
        _capture("view", self.editor.show_view_menu)
        _capture("settings", self.editor.show_settings_menu)

        self.assertTrue(any("Password" in s for s in captured["doc"]))
        self.assertTrue(any("Watermark" in s for s in captured["doc"]))
        self.assertTrue(any("Crop / Normalize" in s for s in captured["doc"]))
        self.assertTrue(any("Embedded Attachments" in s for s in captured["doc"]))
        self.assertTrue(any("Print Preview" in s for s in captured["doc"]))

        self.assertTrue(any("Reading Mode" in s for s in captured["view"]))
        self.assertTrue(any("Dark Page Mode" in s for s in captured["view"]))
        self.assertTrue(any("Pages Sidebar" in s for s in captured["view"]))

        # Settings menu contains only app settings & help — no document/view clutter
        self.assertTrue(any("Check for Updates" in s for s in captured["settings"]))
        self.assertTrue(any("Keyboard Shortcuts" in s for s in captured["settings"]))
        for moved in ("Password", "Watermark", "Crop", "Attachments", "Reading Mode", "Dark Page"):
            self.assertFalse(any(moved in s for s in captured["settings"]), f"'{moved}' leaked back into Settings!")


if __name__ == "__main__":
    unittest.main()
