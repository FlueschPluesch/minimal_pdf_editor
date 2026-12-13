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

from PyQt6.QtCore import QEvent, QPointF, QRectF, QSettings, Qt
from PyQt6.QtGui import QColor, QFocusEvent, QImage, QKeyEvent, QMouseEvent, QPainter, QPixmap
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import (
    QApplication,
    QGraphicsPathItem,
    QGraphicsRectItem,
    QMessageBox,
    QPlainTextEdit,
)

import editor.selection_mixin as selection_mixin
import editor.tools_mixin as tools_mixin
from editor.pixmap_items import MovablePixmapItem
from editor.text_highlight_items import HighlightItem, MovableTextItem
from editor.window import PDFEditor


class _FakeSceneMouseEvent:
    """Minimal stand-in for QGraphicsSceneMouseEvent (which PyQt6 cannot instantiate directly)."""

    def __init__(self, scene_pos=None, pos=None, button=Qt.MouseButton.LeftButton):
        self._scene_pos = QPointF(scene_pos) if scene_pos is not None else QPointF()
        self._pos = QPointF(pos) if pos is not None else QPointF()
        self._button = button
        self.accepted = False

    def scenePos(self):
        return self._scene_pos

    def pos(self):
        return self._pos

    def button(self):
        return self._button

    def accept(self):
        self.accepted = True


class CanvasUIBaseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = _env_isolation.get_shared_qapp()
        cls._orig_default_fmt = QSettings.defaultFormat()
        cls._settings_dir = tempfile.TemporaryDirectory(prefix="mpe_canvas_settings_")
        QSettings.setDefaultFormat(QSettings.Format.IniFormat)
        QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, cls._settings_dir.name)

    @classmethod
    def tearDownClass(cls):
        QSettings.setDefaultFormat(cls._orig_default_fmt)
        _env_isolation.configure_isolated_qsettings()
        cls._settings_dir.cleanup()

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(prefix="mpe_canvas_case_")
        self.editor = PDFEditor(skip_first_run=True)
        self.editor.settings.clear()
        self.editor.showNormal()
        self.editor.resize(1920, 1000)
        self.editor.show()
        self.editor.activateWindow()
        QApplication.processEvents()

    def tearDown(self):
        try:
            self.editor.settings.clear()
            _env_isolation.destroy_qt_widget(self.editor)
        finally:
            self.tmpdir.cleanup()


class TestCanvasUIFixes(CanvasUIBaseTest):
    def test_window_init_contracts_pdf01_and_pdf08(self):
        """PDF-01 state contract & PDF-08 spin_border minimum=0.0 decision."""
        self.assertIsNone(self.editor.pdf_password)
        self.assertIsNone(self.editor.pdf_encryption_method)
        self.assertIsNone(self.editor.pdf_permissions)
        self.assertIsNone(self.editor._last_auth_password)
        self.assertEqual(self.editor.spin_border.minimum(), 0.0)

    def test_canvas01_duplicate_scaled_text_centers_at_cursor_and_image_has_no_border_width(self):
        """CANVAS-01: Duplicating scaled/rotated MovableTextItem centers at cursor; image dup omits border_width."""
        txt = MovableTextItem("Hello World", font_size=16)
        txt.setScale(3.0)
        txt.setRotation(30.0)
        txt.setPos(100.0, 100.0)
        self.editor.scene.addItem(txt)
        txt.setSelected(True)

        target_scene = QPointF(400.0, 300.0)
        global_pt = self.editor.view.mapToGlobal(self.editor.view.mapFromScene(target_scene))
        with mock.patch.object(selection_mixin.QCursor, "pos", return_value=global_pt):
            self.editor.duplicate_selected()

        selected = self.editor.scene.selectedItems()
        self.assertEqual(len(selected), 1)
        dup = selected[0]
        self.assertIsInstance(dup, MovableTextItem)
        self.assertIsNot(dup, txt)
        actual_center = dup.mapToScene(dup.boundingRect().center())
        self.assertAlmostEqual(actual_center.x(), target_scene.x(), delta=2.0)
        self.assertAlmostEqual(actual_center.y(), target_scene.y(), delta=2.0)

        # Duplicating an image item must not attach border_width or clobber spin_border
        self.editor.shape_border_width = 9.0
        self.editor.spin_border.setValue(9.0)
        img_pm = QPixmap(40, 40)
        img_pm.fill(Qt.GlobalColor.blue)
        img_item = MovablePixmapItem(img_pm, item_type="image")
        self.editor.scene.addItem(img_item)
        self.editor.scene.clearSelection()
        img_item.setSelected(True)
        with mock.patch.object(selection_mixin.QCursor, "pos", return_value=global_pt):
            self.editor.duplicate_selected()
        dup_img = self.editor.scene.selectedItems()[0]
        self.assertIsInstance(dup_img, MovablePixmapItem)
        self.assertFalse(hasattr(dup_img, "border_width"))
        self.assertEqual(self.editor.spin_border.value(), 9.0)

    def test_canvas02_pixmap_resize_clamps_instead_of_snapping_back(self):
        """CANVAS-02: Shrinking MovablePixmapItem past 10px clamps cleanly across right/bottom/corner modes."""
        pm = QPixmap(60, 60)
        pm.fill(Qt.GlobalColor.red)
        item = MovablePixmapItem(pm, item_type="rect")
        item.setScaleXY(3.0, 3.0)
        item.setPos(100.0, 100.0)
        self.editor.scene.addItem(item)

        # Right-edge shrink past 10px
        item.resizing = True
        item.resize_mode = "right"
        item.orig_scale_x = 3.0
        item.orig_scale_y = 3.0
        item.orig_scene_pos = QPointF(280.0, 190.0)
        item.orig_top_left_scene = item.mapToScene(QPointF(0, 0))
        item.mouseMoveEvent(_FakeSceneMouseEvent(scene_pos=QPointF(50.0, 190.0)))
        self.assertAlmostEqual(item.boundingRect().width() * item.scale_x, 10.0, delta=0.5)

        # Bottom-edge shrink past 10px
        item.setScaleXY(3.0, 3.0)
        item.resize_mode = "bottom"
        item.orig_scene_pos = QPointF(190.0, 280.0)
        item.orig_top_left_scene = item.mapToScene(QPointF(0, 0))
        item.mouseMoveEvent(_FakeSceneMouseEvent(scene_pos=QPointF(190.0, 20.0)))
        self.assertAlmostEqual(item.boundingRect().height() * item.scale_y, 10.0, delta=0.5)

        # Corner shrink on a wide/flat item enforces >= 10px on BOTH axes without collapsing height
        wide_pm = QPixmap(200, 20)
        wide_pm.fill(Qt.GlobalColor.green)
        wide = MovablePixmapItem(wide_pm, item_type="image")
        wide.setScaleXY(1.5, 1.5)
        wide.setPos(50.0, 50.0)
        self.editor.scene.addItem(wide)
        wide.resizing = True
        wide.resize_mode = "corner"
        wide.orig_scale_x = 1.5
        wide.orig_scale_y = 1.5
        wide.orig_scene_pos = QPointF(350.0, 80.0)
        wide.orig_top_left_scene = wide.mapToScene(QPointF(0, 0))
        wide.mouseMoveEvent(_FakeSceneMouseEvent(scene_pos=QPointF(-100.0, 80.0)))
        self.assertGreaterEqual(wide.boundingRect().height() * wide.scale_y, 9.9)
        self.assertGreaterEqual(wide.boundingRect().width() * wide.scale_x, 9.9)
        self.assertLess(wide.scale_x, 1.5)

    def test_canvas03_clamped_resize_handles_allow_drag_edit_and_stay_in_bounds(self):
        """CANVAS-03: MovableTextItem and HighlightItem clamp handle dims to <= 45% of rect."""
        self.editor.view_zoom = 0.5

        txt = MovableTextItem("X", font_size=16)
        txt.setScale(0.5)
        txt.setPos(100.0, 100.0)
        self.editor.scene.addItem(txt)
        txt.setSelected(True)

        t_rect = txt.boundingRect()
        t_hw, t_hh = txt._get_clamped_handle_dims(t_rect)
        self.assertGreater(txt.get_handle_size(), t_rect.width())
        self.assertLessEqual(t_hw, t_rect.width() * 0.45 + 1e-6)
        self.assertLessEqual(t_hh, t_rect.height() * 0.45 + 1e-6)

        # Top-left quadrant must NOT trigger resize or block double-click editing
        tl_pos = QPointF(t_rect.left() + 1.0, t_rect.top() + 1.0)
        with mock.patch("editor.text_highlight_items.QInputDialog.getMultiLineText", return_value=("Y", True)) as m_dlg:
            txt.mouseDoubleClickEvent(_FakeSceneMouseEvent(pos=tl_pos, scene_pos=txt.mapToScene(tl_pos)))
        m_dlg.assert_called_once()
        self.assertEqual(txt.toPlainText(), "Y")

        # HighlightItem (10x10 at zoom=0.5 -> raw h=12.0, clamped <= 4.5)
        hl = HighlightItem(QRectF(0.0, 0.0, 10.0, 10.0), QColor(255, 235, 0))
        hl.setPos(200.0, 200.0)
        self.editor.scene.addItem(hl)
        hl.setSelected(True)
        hl_hw, hl_hh = hl._get_clamped_handle_dims()
        self.assertGreater(hl.get_handle_size(), hl.rect().width())
        self.assertAlmostEqual(hl_hw, 4.5, delta=1e-6)
        self.assertAlmostEqual(hl_hh, 4.5, delta=1e-6)

        # Verify paint() does not crash on small selected text or highlight
        img = QImage(100, 100, QImage.Format.Format_ARGB32)
        img.fill(Qt.GlobalColor.transparent)
        painter = QPainter(img)
        try:
            self.editor.scene.render(painter, QRectF(0, 0, 100, 100), QRectF(90, 90, 150, 150))
        finally:
            painter.end()

    def test_canvas04_lost_release_mid_brush_or_highlight_leaves_no_orphans_or_stuck_drag(self):
        """CANVAS-04: NoButton mouseMove, focusOut, and repeated start_* never orphan paths/previews."""
        # 1. Brush: NoButton move cancels stuck drag; repeated start_drawing cleans previous path
        self.editor.set_tool("brush")
        self.editor.start_drawing(QPointF(50.0, 50.0))
        first_path = self.editor.current_drawing_path
        self.assertIsNotNone(first_path)

        nobtn_move = QMouseEvent(
            QEvent.Type.MouseMove,
            QPointF(80.0, 80.0),
            QPointF(80.0, 80.0),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
        self.editor.view.mouseMoveEvent(nobtn_move)
        self.assertFalse(self.editor.is_drawing)
        self.assertIsNone(self.editor.current_drawing_path)
        self.assertNotIn(first_path, self.editor.scene.items())

        # Direct repeated start_drawing without finish_drawing must clean up earlier path
        self.editor.start_drawing(QPointF(10.0, 10.0))
        second_path = self.editor.current_drawing_path
        self.editor.start_drawing(QPointF(120.0, 120.0))
        self.assertNotIn(second_path, self.editor.scene.items())
        self.editor.continue_drawing(QPointF(160.0, 160.0))
        self.editor.finish_drawing()
        stray_paths = [it for it in self.editor.scene.items() if isinstance(it, QGraphicsPathItem)]
        self.assertEqual(stray_paths, [])

        # 2. Highlight: NoButton move, focusOutEvent & repeated start_highlight leave no stray QGraphicsRectItem
        self.editor.doc = object()
        try:
            self.editor.activate_highlight()
            self.editor.start_highlight(QPointF(15.0, 15.0))
            nobtn_prev = self.editor.highlight_preview_item
            self.editor.view.mouseMoveEvent(nobtn_move)
            self.assertIsNone(self.editor.highlight_drag_start)
            self.assertIsNone(self.editor.highlight_preview_item)
            self.assertNotIn(nobtn_prev, self.editor.scene.items())

            self.editor.start_highlight(QPointF(20.0, 20.0))
            first_prev = self.editor.highlight_preview_item
            self.editor.view.focusOutEvent(QFocusEvent(QEvent.Type.FocusOut))
            self.assertIsNone(self.editor.highlight_drag_start)
            self.assertIsNone(self.editor.highlight_preview_item)
            self.assertNotIn(first_prev, self.editor.scene.items())

            self.editor.start_highlight(QPointF(30.0, 30.0))
            second_prev = self.editor.highlight_preview_item
            self.editor.start_highlight(QPointF(100.0, 100.0))
            self.assertNotIn(second_prev, self.editor.scene.items())
            self.editor.finish_highlight(QPointF(180.0, 140.0))
            self.editor.cancel_active_tool()
            stray_rects = [it for it in self.editor.scene.items() if type(it) is QGraphicsRectItem]
            self.assertEqual(stray_rects, [])
        finally:
            self.editor.doc = None

    def test_canvas05_undo_redo_shortcuts_work_from_focused_spinbox_and_search_input(self):
        """CANVAS-05: Ctrl+Z/Ctrl+Y undo/redo canvas edits when QDoubleSpinBox has focus and fall through on QLineEdit."""
        txt = MovableTextItem("UndoMe", font_size=16)
        self.editor.scene.addItem(txt)
        txt.setSelected(True)

        # Case 1: spin_spacing stepUp -> real Ctrl+Z undoes, Ctrl+Y redoes
        self.editor.spin_spacing.setFocus()
        QApplication.processEvents()
        self.editor.spin_spacing.stepUp()
        QApplication.processEvents()
        self.assertEqual(len(self.editor.undo_stack), 1)
        self.assertEqual(txt.letter_spacing, 0.5)

        QTest.keyClick(self.editor.spin_spacing, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        QApplication.processEvents()
        self.assertEqual(len(self.editor.undo_stack), 0)
        self.assertEqual(len(self.editor.redo_stack), 1)
        restored = [it for it in self.editor.scene.items() if isinstance(it, MovableTextItem)][0]
        self.assertEqual(restored.letter_spacing, 0.0)

        QTest.keyClick(self.editor.spin_spacing, Qt.Key.Key_Y, Qt.KeyboardModifier.ControlModifier)
        QApplication.processEvents()
        self.assertEqual(len(self.editor.undo_stack), 1)
        self.assertEqual(len(self.editor.redo_stack), 0)
        redone = [it for it in self.editor.scene.items() if isinstance(it, MovableTextItem)][0]
        self.assertEqual(redone.letter_spacing, 0.5)

        # Case 2: typing into spin_spacing + waiting past coalesce window -> Ctrl+Z pops (never grows) undo_stack
        redone.setSelected(True)
        self.editor.spin_spacing.setFocus()
        QApplication.processEvents()
        QTest.keyClick(self.editor.spin_spacing, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
        QTest.keyClicks(self.editor.spin_spacing, "12")
        QApplication.processEvents()
        QTest.qWait(450)
        self.assertEqual(len(self.editor.undo_stack), 2)
        QTest.keyClick(self.editor.spin_spacing, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        QApplication.processEvents()
        self.assertEqual(len(self.editor.undo_stack), 1)
        after_type_undo = [it for it in self.editor.scene.items() if isinstance(it, MovableTextItem)][0]
        self.assertEqual(after_type_undo.letter_spacing, 0.5)

        # Ctrl+Shift+Z redoes back to 12.0 while spinbox still focused
        QTest.keyClick(
            self.editor.spin_spacing,
            Qt.Key.Key_Z,
            Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier,
        )
        QApplication.processEvents()
        self.assertEqual(len(self.editor.undo_stack), 2)
        after_shift_redo = [it for it in self.editor.scene.items() if isinstance(it, MovableTextItem)][0]
        self.assertEqual(after_shift_redo.letter_spacing, 12.0)

        # Undo once back to undo_stack=1 for Case 3
        QTest.keyClick(self.editor.spin_spacing, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        QApplication.processEvents()
        self.assertEqual(len(self.editor.undo_stack), 1)

        # Case 3: SearchLineEdit undoes typed text first, then falls through to canvas undo when exhausted
        self.editor.search_input.setFocus()
        QApplication.processEvents()
        QTest.keyClicks(self.editor.search_input, "abc")
        QApplication.processEvents()
        undo_before = len(self.editor.undo_stack)
        QTest.keyClick(self.editor.search_input, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        QApplication.processEvents()
        self.assertEqual(self.editor.search_input.text(), "")
        self.assertEqual(len(self.editor.undo_stack), undo_before)

        QTest.keyClick(self.editor.search_input, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        QApplication.processEvents()
        self.assertEqual(len(self.editor.undo_stack), undo_before - 1)

        # Case 4: QPlainTextEdit path handles document().isUndoAvailable() without AttributeError
        pte = QPlainTextEdit(self.editor)
        pte.show()
        pte.setFocus()
        QApplication.processEvents()
        with mock.patch.object(QApplication, "focusWidget", return_value=pte):
            self.editor._on_undo_shortcut()
            self.editor._on_redo_shortcut()
        _env_isolation.destroy_qt_widget(pte)

    def test_canvas06_selecting_shape_syncs_shape_border_width(self):
        """CANVAS-06: Selecting a shape/brush with custom border_width syncs self.shape_border_width."""
        self.editor.shape_border_width = 3.0
        self.editor.spin_border.setValue(3.0)
        rect_item = MovablePixmapItem(QPixmap(60, 60), item_type="rect")
        rect_item.border_width = 12.0
        self.editor.scene.addItem(rect_item)
        rect_item.setSelected(True)
        self.assertEqual(self.editor.spin_border.value(), 12.0)
        self.assertEqual(self.editor.shape_border_width, 12.0)

    def test_canvas07_escape_cancels_active_tool_and_search_when_spinbox_focused(self):
        """CANVAS-07: ESC cancels active tool and returns focus to view even when QDoubleSpinBox has focus."""
        self.editor.set_tool("text")
        self.editor.spin_spacing.setFocus()
        QApplication.processEvents()
        self.assertIs(QApplication.focusWidget(), self.editor.spin_spacing)

        ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(self.editor.spin_spacing, ev)
        QApplication.processEvents()
        self.assertIsNone(self.editor.current_tool)
        self.assertIsNone(self.editor.ghost_item)
        self.assertIs(QApplication.focusWidget(), self.editor.view)

        # Also clears active search when spinbox is focused and no tool is active
        self.editor.search_input.setText("needle")
        self.editor.spin_spacing.setFocus()
        QApplication.processEvents()
        ev2 = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(self.editor.spin_spacing, ev2)
        QApplication.processEvents()
        self.assertEqual(self.editor.search_input.text(), "")
        self.assertIs(QApplication.focusWidget(), self.editor.view)

    def test_canvas08_update_border_does_not_steal_focus_from_spin_border(self):
        """CANVAS-08: Changing spin_border while a shape tool is active keeps focus in spin_border."""
        self.editor.resize(2500, 900)
        QApplication.processEvents()
        self.editor.set_tool("rect")
        self.editor.spin_border.setFocus()
        QApplication.processEvents()
        self.assertIs(QApplication.focusWidget(), self.editor.spin_border)

        self.editor.spin_border.setValue(7.0)
        QApplication.processEvents()
        self.assertEqual(self.editor.current_tool, "rect")
        self.assertIsNotNone(self.editor.ghost_item)
        self.assertIs(QApplication.focusWidget(), self.editor.spin_border)

    def test_canvas09_font_combo_returns_focus_and_delete_works_outside_text_inputs(self):
        """CANVAS-09: Font selection refocuses canvas; Delete removes selected item even if combo_font has focus."""
        txt = MovableTextItem("FontTest", font_size=16)
        self.editor.scene.addItem(txt)
        txt.setSelected(True)

        self.editor.combo_font.setFocus()
        QApplication.processEvents()
        self.editor.combo_font.setCurrentText("Arial")
        QApplication.processEvents()
        self.assertIs(QApplication.focusWidget(), self.editor.view)

        # Even if combo_font manually has focus, Key_Delete deletes the selected item
        self.editor.combo_font.setFocus()
        QApplication.processEvents()
        self.assertIs(QApplication.focusWidget(), self.editor.combo_font)
        del_ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Delete, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(self.editor.combo_font, del_ev)
        QApplication.processEvents()
        self.assertNotIn(txt, self.editor.scene.items())

        # Key_Delete inside spinbox must NOT delete selected canvas item
        txt2 = MovableTextItem("KeepMe", font_size=16)
        self.editor.scene.addItem(txt2)
        txt2.setSelected(True)
        self.editor.spin_spacing.setFocus()
        QApplication.processEvents()
        del_ev2 = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Delete, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(self.editor.spin_spacing, del_ev2)
        QApplication.processEvents()
        self.assertIn(txt2, self.editor.scene.items())

    def test_canvas10_cancel_active_tool_restores_floating_menu_for_new_highlight(self):
        """CANVAS-10: Exiting highlight mode shows FloatingMenu for the still-selected HighlightItem."""
        self.editor.doc = object()
        try:
            self.editor.activate_highlight()
            self.editor.start_highlight(QPointF(100.0, 100.0))
            self.editor.finish_highlight(QPointF(240.0, 140.0))
            self.assertEqual(len(self.editor.scene.selectedItems()), 1)
            self.assertFalse(self.editor.floating_menu.isVisible())

            self.editor.cancel_active_tool()
            self.assertIsNone(self.editor.current_tool)
            self.assertEqual(len(self.editor.scene.selectedItems()), 1)
            self.assertTrue(self.editor.floating_menu.isVisible())
        finally:
            self.editor.doc = None

    def test_canvas11_unchanged_comment_does_not_push_undo_or_wipe_redo(self):
        """CANVAS-11: Clicking OK on unchanged highlight comment neither pushes undo nor clears redo."""
        hl = HighlightItem(QRectF(0.0, 0.0, 100.0, 30.0), QColor(255, 235, 0))
        hl.setPos(50.0, 50.0)
        self.editor.scene.addItem(hl)
        hl.set_comment("Existing")
        hl.setSelected(True)
        self.editor.undo_stack.clear()
        self.editor.redo_stack = [{"sentinel": True}]

        with mock.patch.object(selection_mixin.QInputDialog, "getMultiLineText", return_value=("Existing", True)):
            self.editor.add_comment_to_selected()
        self.assertEqual(len(self.editor.undo_stack), 0)
        self.assertEqual(len(self.editor.redo_stack), 1)

        with mock.patch.object(selection_mixin.QInputDialog, "getMultiLineText", return_value=("Updated", True)):
            self.editor.add_comment_to_selected()
        self.assertEqual(len(self.editor.undo_stack), 1)
        self.assertEqual(len(self.editor.redo_stack), 0)
        self.assertEqual(hl.comment_text, "Updated")

    def test_canvas12_zero_length_brush_stroke_is_skipped(self):
        """CANVAS-12: Identical brush points create no invisible item or undo entry; straight lines still work."""
        self.editor.undo_stack.clear()
        self.editor.set_tool("brush")
        self.editor.start_drawing(QPointF(100.0, 100.0))
        self.editor.continue_drawing(QPointF(100.0, 100.0))
        self.editor.finish_drawing()

        brushes = [it for it in self.editor.scene.items() if isinstance(it, MovablePixmapItem) and it.type_str == "brush"]
        self.assertEqual(len(brushes), 0)
        self.assertEqual(len(self.editor.undo_stack), 0)
        self.assertEqual(self.editor.current_drawing_points, [])

        # Horizontal non-zero stroke must still succeed
        self.editor.set_tool("brush")
        self.editor.start_drawing(QPointF(100.0, 100.0))
        self.editor.continue_drawing(QPointF(150.0, 100.0))
        self.editor.finish_drawing()
        brushes = [it for it in self.editor.scene.items() if isinstance(it, MovablePixmapItem) and it.type_str == "brush"]
        self.assertEqual(len(brushes), 1)
        self.assertEqual(len(self.editor.undo_stack), 1)
        self.assertEqual(self.editor.current_drawing_points, [])

    def test_canvas13_right_clicking_unselected_item_preserves_selected_floating_menu(self):
        """CANVAS-13: Right-click deleting an unselected item keeps the selected item's FloatingMenu visible."""
        item_a = MovableTextItem("SelectedA")
        item_a.setPos(100.0, 100.0)
        item_b = MovableTextItem("UnselectedB")
        item_b.setPos(300.0, 100.0)
        pm_c = MovablePixmapItem(QPixmap(40, 40), item_type="rect")
        pm_c.setPos(300.0, 200.0)
        hl_d = HighlightItem(QRectF(0.0, 0.0, 60.0, 20.0), QColor(255, 235, 0))
        hl_d.setPos(300.0, 280.0)
        for it in (item_a, item_b, pm_c, hl_d):
            self.editor.scene.addItem(it)

        item_a.setSelected(True)
        self.assertTrue(self.editor.floating_menu.isVisible())

        for target in (item_b, pm_c, hl_d):
            target.mousePressEvent(_FakeSceneMouseEvent(button=Qt.MouseButton.RightButton))
            self.assertNotIn(target, self.editor.scene.items())
            self.assertTrue(item_a.isSelected())
            self.assertTrue(self.editor.floating_menu.isVisible())

        # Right-click deleting the selected item itself DOES hide the FloatingMenu
        item_a.mousePressEvent(_FakeSceneMouseEvent(button=Qt.MouseButton.RightButton))
        self.assertNotIn(item_a, self.editor.scene.items())
        self.assertFalse(self.editor.floating_menu.isVisible())

    def test_canvas14_set_signature_checks_pixmap_save_result(self):
        """CANVAS-14: set_signature() shows warning and does not persist setting when QPixmap.save() fails."""
        src_sig = os.path.join(self.tmpdir.name, "sig_src.png")
        pm = QPixmap(32, 16)
        pm.fill(Qt.GlobalColor.black)
        self.assertTrue(pm.save(src_sig, "PNG"))

        self.editor.signature_path = os.path.join(self.tmpdir.name, "sub", "sig.png")
        self.editor.settings.remove("signature_path")

        with mock.patch.object(tools_mixin.QFileDialog, "getOpenFileName", return_value=(src_sig, "")):
            with mock.patch.object(tools_mixin.QPixmap, "save", return_value=False):
                with mock.patch.object(QMessageBox, "warning") as m_warn, mock.patch.object(
                    QMessageBox, "information"
                ) as m_info:
                    self.editor.set_signature()
        m_warn.assert_called_once()
        m_info.assert_not_called()
        self.assertEqual(self.editor.settings.value("signature_path", ""), "")

        # Succeeding save persists path and informs user
        with mock.patch.object(tools_mixin.QFileDialog, "getOpenFileName", return_value=(src_sig, "")):
            with mock.patch.object(QMessageBox, "warning") as m_warn, mock.patch.object(
                QMessageBox, "information"
            ) as m_info:
                self.editor.set_signature()
        m_warn.assert_not_called()
        m_info.assert_called_once()
        self.assertTrue(os.path.isfile(self.editor.signature_path))
        self.assertEqual(self.editor.settings.value("signature_path", ""), self.editor.signature_path)

    def test_canvas15_highlight_preview_z_and_right_margin_comment_connector(self):
        """CANVAS-15: highlight_preview_item draws on top (z=10000); right-margin comment line never crosses box."""
        self.editor.doc = object()
        try:
            self.editor.activate_highlight()
            self.editor.start_highlight(QPointF(50.0, 50.0))
            self.assertEqual(self.editor.highlight_preview_item.zValue(), 10000.0)
            self.editor.cancel_active_tool()
        finally:
            self.editor.doc = None

        # Highlight overlapping the right-margin comment box (fallback max_pdf_x=800)
        hl = HighlightItem(QRectF(0.0, 0.0, 100.0, 25.0), QColor(255, 235, 0))
        hl.setPos(650.0, 100.0)  # bottom-right x = 750, inside comment box near right edge
        self.editor.scene.addItem(hl)
        hl.set_comment("Right margin comment")
        box_left = hl.comment_box.pos().x()
        box_right = box_left + hl.comment_box.boundingRect().width()
        line = hl.comment_line.line()
        # Line must NOT cross from inside/right of the box back to box_left
        self.assertGreaterEqual(min(line.x1(), line.x2()), box_left - 1e-6)
        self.assertLessEqual(line.length(), 1e-6)

        # Highlight further right than box_right connects to box_right (not box_left)
        hl.setPos(750.0, 100.0)  # bottom-right x = 850 > box_right
        line2 = hl.comment_line.line()
        self.assertAlmostEqual(line2.x1(), 850.0, delta=0.5)
        self.assertAlmostEqual(line2.x2(), box_right, delta=0.5)

    def test_canvas16_layout_method_not_shadowed_on_editor_or_floating_menu(self):
        """CANVAS-16: QWidget.layout() remains callable on both PDFEditor and FloatingMenu."""
        self.assertTrue(callable(self.editor.layout))
        self.assertTrue(callable(self.editor.floating_menu.layout))
        self.assertIsNotNone(self.editor.layout())
        self.assertIs(self.editor.floating_menu.layout(), self.editor.floating_menu._layout)
        self.assertIs(self.editor.central_widget.layout(), self.editor.main_layout)


if __name__ == "__main__":
    unittest.main()
