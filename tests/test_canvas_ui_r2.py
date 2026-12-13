import os
import sys
import tempfile
import unittest
from unittest import mock

import pymupdf as fitz

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

import _env_isolation

_env_isolation.configure_isolated_qsettings()

from PyQt6.QtCore import QEvent, QEventLoop, QPointF, QRectF, QSettings, Qt, QTimer
from PyQt6.QtGui import QColor, QMouseEvent, QPixmap
from PyQt6.QtWidgets import QApplication, QMenu, QMessageBox

import editor.selection_mixin as selection_mixin
from editor.pixmap_items import MovablePixmapItem
from editor.text_highlight_items import HighlightItem, MovableTextItem
from editor.window import PDFEditor


class _FakeSceneMouseEvent:
    """Minimal stand-in for QGraphicsSceneMouseEvent."""

    def __init__(self, scene_pos=None, pos=None, button=Qt.MouseButton.LeftButton):
        self._scene_pos = QPointF(scene_pos) if scene_pos is not None else QPointF()
        self._pos = QPointF(pos) if pos is not None else QPointF()
        self._button = button
        self.accepted = False
        self.ignored = False

    def scenePos(self):
        return self._scene_pos

    def pos(self):
        return self._pos

    def button(self):
        return self._button

    def accept(self):
        self.accepted = True

    def ignore(self):
        self.ignored = True


def _count_pixmap_edge_pixels(pixmap):
    img = pixmap.toImage()
    w, h = img.width(), img.height()
    if w <= 0 or h <= 0:
        return 0
    edge = 0
    for x in range(w):
        if img.pixelColor(x, 0).alpha() > 0:
            edge += 1
        if img.pixelColor(x, h - 1).alpha() > 0:
            edge += 1
    for y in range(1, h - 1):
        if img.pixelColor(0, y).alpha() > 0:
            edge += 1
        if img.pixelColor(w - 1, y).alpha() > 0:
            edge += 1
    return edge


class CanvasUIR2Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = _env_isolation.get_shared_qapp()
        cls._orig_default_fmt = QSettings.defaultFormat()
        cls._settings_dir = tempfile.TemporaryDirectory(prefix="mpe_canvas_r2_settings_")
        QSettings.setDefaultFormat(QSettings.Format.IniFormat)
        QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, cls._settings_dir.name)

    @classmethod
    def tearDownClass(cls):
        QSettings.setDefaultFormat(cls._orig_default_fmt)
        _env_isolation.configure_isolated_qsettings()
        cls._settings_dir.cleanup()

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(prefix="mpe_canvas_r2_case_")
        self.editor = PDFEditor(skip_first_run=True)
        self.editor.settings.clear()
        self.editor.showNormal()
        self.editor.resize(1600, 950)
        self.editor.show()
        self.editor.activateWindow()
        QApplication.processEvents()

    def tearDown(self):
        try:
            self.editor.settings.clear()
            _env_isolation.destroy_qt_widget(self.editor)
        finally:
            self.tmpdir.cleanup()

    def _open_blank_pdf(self, width=595, height=842):
        pdf_path = os.path.join(self.tmpdir.name, "sample.pdf")
        doc = fitz.open()
        doc.new_page(width=width, height=height)
        doc.save(pdf_path)
        doc.close()
        self.assertTrue(self.editor.open_pdf_file(pdf_path))
        QApplication.processEvents()
        return pdf_path

    def _send_viewport_mouse(self, ev_type, scene_pt, button, buttons, modifiers=Qt.KeyboardModifier.NoModifier):
        vp = self.editor.view.viewport()
        vp_pt = self.editor.view.mapFromScene(scene_pt)
        ev = QMouseEvent(
            ev_type,
            QPointF(vp_pt),
            QPointF(vp.mapToGlobal(vp_pt)),
            button,
            buttons,
            modifiers,
        )
        QApplication.sendEvent(vp, ev)
        QApplication.processEvents()

    def test_r2_pdf05_window_init_state_contract(self):
        """R2-PDF-05 contract: PDFEditor._init_state initializes auth level and owner-only encryption flags."""
        self.assertIsNone(self.editor.pdf_password)
        self.assertIsNone(self.editor.pdf_encryption_method)
        self.assertIsNone(self.editor.pdf_permissions)
        self.assertEqual(self.editor.pdf_auth_level, 0)
        self.assertFalse(self.editor.pdf_owner_only_encrypted)
        self.assertIsNone(self.editor._last_auth_password)
        self.assertEqual(self.editor._last_auth_level, 0)

    def test_r2_canvas01_double_click_during_active_tool_and_non_left_buttons(self):
        """R2-CANVAS-01: Double-clicks route through active tools and non-left double-clicks never edit text."""
        self._open_blank_pdf()
        txt = MovableTextItem("KeepOriginal")
        txt.setPos(120.0, 120.0)
        self.editor.scene.addItem(txt)
        QApplication.processEvents()
        txt_center = txt.sceneBoundingRect().center()

        with mock.patch("editor.text_highlight_items.QInputDialog.getMultiLineText", return_value=("Edited", True)) as m_dlg:
            # 1. Highlight tool active + left double-click over MovableTextItem starts highlight, never edits text
            self.editor.activate_highlight()
            self._send_viewport_mouse(
                QEvent.Type.MouseButtonDblClick, txt_center, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton
            )
            self.assertIsNotNone(self.editor.highlight_drag_start)
            self._send_viewport_mouse(
                QEvent.Type.MouseButtonRelease,
                txt_center + QPointF(80.0, 30.0),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.NoButton,
            )
            m_dlg.assert_not_called()
            self.assertEqual(txt.toPlainText(), "KeepOriginal")
            self.assertEqual(len([i for i in self.editor.scene.items() if isinstance(i, HighlightItem)]), 1)

            # 2. Double-right-click over text while Highlight tool is active cancels tool without opening Edit Text
            self._send_viewport_mouse(
                QEvent.Type.MouseButtonPress, txt_center, Qt.MouseButton.RightButton, Qt.MouseButton.RightButton
            )
            self._send_viewport_mouse(
                QEvent.Type.MouseButtonRelease, txt_center, Qt.MouseButton.RightButton, Qt.MouseButton.NoButton
            )
            self.assertIsNone(self.editor.current_tool)
            self._send_viewport_mouse(
                QEvent.Type.MouseButtonDblClick, txt_center, Qt.MouseButton.RightButton, Qt.MouseButton.RightButton
            )
            self._send_viewport_mouse(
                QEvent.Type.MouseButtonRelease, txt_center, Qt.MouseButton.RightButton, Qt.MouseButton.NoButton
            )
            m_dlg.assert_not_called()

            # 3. Middle-button double-click on MovableTextItem with no tool active does not open Edit Text
            self._send_viewport_mouse(
                QEvent.Type.MouseButtonDblClick, txt_center, Qt.MouseButton.MiddleButton, Qt.MouseButton.MiddleButton
            )
            self._send_viewport_mouse(
                QEvent.Type.MouseButtonRelease, txt_center, Qt.MouseButton.MiddleButton, Qt.MouseButton.NoButton
            )
            m_dlg.assert_not_called()

            # 4. Rapid click-release (dot) then double-click-drag in Brush tool creates a brush stroke
            self.editor.set_tool("brush")
            p1 = QPointF(220.0, 320.0)
            p2 = QPointF(320.0, 360.0)
            self._send_viewport_mouse(QEvent.Type.MouseButtonPress, p1, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
            self._send_viewport_mouse(QEvent.Type.MouseButtonRelease, p1, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)
            self.assertEqual(self.editor.current_tool, "brush")
            self._send_viewport_mouse(QEvent.Type.MouseButtonDblClick, p1, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
            self._send_viewport_mouse(QEvent.Type.MouseMove, p2, Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton)
            self._send_viewport_mouse(QEvent.Type.MouseButtonRelease, p2, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)
            brushes = [i for i in self.editor.scene.items() if isinstance(i, MovablePixmapItem) and i.type_str == "brush"]
            self.assertEqual(len(brushes), 1)
            self.assertIsNone(self.editor.current_tool)

            # 5. Normal left double-click on MovableTextItem with no tool active still edits text
            self._send_viewport_mouse(
                QEvent.Type.MouseButtonDblClick, txt_center, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton
            )
            self._send_viewport_mouse(
                QEvent.Type.MouseButtonRelease, txt_center, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton
            )
            m_dlg.assert_called_once()
            self.assertEqual(txt.toPlainText(), "Edited")

    def test_r2_canvas02_movable_text_resize_clamping_wide_and_narrow(self):
        """R2-CANVAS-02: MovableTextItem resize clamps smoothly on fast drags, prevents height collapse, and grows narrow text."""
        self.editor.scene.setSceneRect(0, 0, 1600, 1000)

        # 1. Wide text dragged quickly far left must clamp (never freeze at original width, never collapse height < 10px)
        wide = MovableTextItem("The quick brown fox jumps over the lazy dog repeatedly in one line", font_size=16)
        wide.setPos(50.0, 50.0)
        self.editor.scene.addItem(wide)
        orig_w = wide.boundingRect().width() * wide.scale()
        orig_h = wide.boundingRect().height() * wide.scale()
        wide.resizing = True
        wide.orig_scale = wide.scale()
        wide.orig_scene_pos = QPointF(50.0 + orig_w, 50.0 + orig_h)
        wide.orig_top_left_scene = wide.mapToScene(QPointF(0, 0))
        wide.mouseMoveEvent(_FakeSceneMouseEvent(scene_pos=QPointF(-200.0, 50.0 + orig_h)))
        new_w = wide.boundingRect().width() * wide.scale()
        new_h = wide.boundingRect().height() * wide.scale()
        self.assertLess(new_w, orig_w)
        self.assertGreaterEqual(new_h, 9.9)
        self.assertGreaterEqual(new_w, 9.9)

        # 2. Narrow text (< 10px wide) grows smoothly on small +2px drag right and doesn't jump on drag left
        narrow = MovableTextItem("I", font_size=6)
        narrow.setPos(50.0, 150.0)
        self.editor.scene.addItem(narrow)
        orig_nw = narrow.boundingRect().width() * narrow.scale()
        self.assertLess(orig_nw, 10.0)
        narrow.resizing = True
        narrow.orig_scale = narrow.scale()
        narrow.orig_scene_pos = QPointF(50.0 + orig_nw, 150.0)
        narrow.orig_top_left_scene = narrow.mapToScene(QPointF(0, 0))
        narrow.mouseMoveEvent(_FakeSceneMouseEvent(scene_pos=QPointF(50.0 + orig_nw + 2.0, 150.0)))
        self.assertAlmostEqual(narrow.boundingRect().width() * narrow.scale(), orig_nw + 2.0, delta=0.2)
        narrow.mouseMoveEvent(_FakeSceneMouseEvent(scene_pos=QPointF(10.0, 150.0)))
        self.assertAlmostEqual(narrow.boundingRect().width() * narrow.scale(), orig_nw, delta=0.2)

    def test_r2_canvas03_finish_drawing_shows_floating_menu_immediately(self):
        """R2-CANVAS-03: Completing a brush stroke clears current_tool before selection so FloatingMenu shows immediately."""
        self._open_blank_pdf()
        self.editor.set_tool("brush")
        self.editor.start_drawing(QPointF(120.0, 120.0))
        self.editor.continue_drawing(QPointF(240.0, 180.0))
        self.editor.finish_drawing()

        self.assertIsNone(self.editor.current_tool)
        sel = self.editor.scene.selectedItems()
        self.assertEqual(len(sel), 1)
        self.assertIsInstance(sel[0], MovablePixmapItem)
        self.assertEqual(sel[0].type_str, "brush")
        self.assertTrue(self.editor.floating_menu.isVisible())
        QApplication.processEvents()
        self.assertTrue(self.editor.floating_menu.isVisible())

    def test_r2_canvas05_ungrab_mouse_mid_drag_and_resize_commits_undo_and_restores_ui(self):
        """R2-CANVAS-05: Lost mouse grab (UngrabMouse) finalizes interaction, commits undo once, and restores UI."""
        self._open_blank_pdf()

        # 1. MovableTextItem mid-resize ungrab + active search refresh
        txt = MovableTextItem("UngrabText")
        txt.setPos(100.0, 100.0)
        self.editor.scene.addItem(txt)
        txt.setSelected(True)
        self.editor.search_input.setText("UngrabText")
        self.editor.perform_search()
        self.editor.undo_stack.clear()
        QApplication.processEvents()

        h_pt = txt.mapToScene(QPointF(txt.boundingRect().right() - 1.0, txt.boundingRect().bottom() - 1.0))
        self._send_viewport_mouse(QEvent.Type.MouseButtonPress, h_pt, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        self._send_viewport_mouse(
            QEvent.Type.MouseMove, h_pt + QPointF(70.0, 0.0), Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton
        )
        self.assertTrue(txt.resizing)
        self.assertGreater(txt.scale(), 1.1)
        self.assertEqual(len(self.editor.undo_stack), 0)

        txt.ungrabMouse()
        QApplication.processEvents()
        self.assertFalse(txt.resizing)
        self.assertIsNone(txt._pre_interaction_state)
        self.assertEqual(len(self.editor.undo_stack), 1)
        self.assertTrue(self.editor.floating_menu.isVisible())
        self.assertTrue(self.editor.search_highlight_items)
        self.assertAlmostEqual(
            self.editor.search_highlight_items[0].rect().width(),
            txt.sceneBoundingRect().width() + 4.0,
            delta=1.5,
        )
        self.editor.search_input.clear()

        # 2. MovablePixmapItem mid-drag ungrab
        pm_item = MovablePixmapItem(QPixmap(60, 60), item_type="rect")
        pm_item.color = QColor(Qt.GlobalColor.black)
        pm_item.border_width = 3.0
        pm_item.redraw()
        pm_item.setPos(100.0, 260.0)
        self.editor.scene.addItem(pm_item)
        self.editor.scene.clearSelection()
        pm_item.setSelected(True)
        self.editor.undo_stack.clear()
        QApplication.processEvents()

        c_pt = pm_item.mapToScene(pm_item.boundingRect().center())
        self._send_viewport_mouse(QEvent.Type.MouseButtonPress, c_pt, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        self._send_viewport_mouse(
            QEvent.Type.MouseMove, c_pt + QPointF(60.0, 40.0), Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton
        )
        pm_item.ungrabMouse()
        QApplication.processEvents()
        self.assertFalse(pm_item.resizing)
        self.assertIsNone(pm_item._pre_interaction_state)
        self.assertEqual(len(self.editor.undo_stack), 1)
        self.assertTrue(self.editor.floating_menu.isVisible())

        # 3. HighlightItem mid-resize ungrab
        hl = HighlightItem(QRectF(0.0, 0.0, 80.0, 30.0), QColor(255, 235, 0))
        hl.setPos(300.0, 260.0)
        self.editor.scene.addItem(hl)
        self.editor.scene.clearSelection()
        hl.setSelected(True)
        self.editor.undo_stack.clear()
        QApplication.processEvents()

        hl_h = hl.mapToScene(QPointF(79.0, 29.0))
        self._send_viewport_mouse(QEvent.Type.MouseButtonPress, hl_h, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        self._send_viewport_mouse(
            QEvent.Type.MouseMove, hl_h + QPointF(50.0, 20.0), Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton
        )
        self.assertTrue(hl.resizing)
        hl.ungrabMouse()
        QApplication.processEvents()
        self.assertFalse(hl.resizing)
        self.assertIsNone(hl._pre_interaction_state)
        self.assertEqual(len(self.editor.undo_stack), 1)
        self.assertTrue(self.editor.floating_menu.isVisible())

        # 4. Normal drag + release must commit exactly ONCE (not duplicated by trailing UngrabMouse)
        self.editor.undo_stack.clear()
        hl_c = hl.mapToScene(hl.rect().center())
        self._send_viewport_mouse(QEvent.Type.MouseButtonPress, hl_c, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        self._send_viewport_mouse(
            QEvent.Type.MouseMove, hl_c + QPointF(30.0, 15.0), Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton
        )
        self._send_viewport_mouse(
            QEvent.Type.MouseButtonRelease, hl_c + QPointF(30.0, 15.0), Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton
        )
        self.assertEqual(len(self.editor.undo_stack), 1)

    def test_r2_canvas06_right_click_delete_in_multi_selection_shows_menu_for_remaining(self):
        """R2-CANVAS-06: Right-click deleting 1 of 2 multi-selected items shows FloatingMenu for the remaining item."""
        self._open_blank_pdf()
        pairs = [
            (MovableTextItem("A1"), MovableTextItem("A2")),
            (MovablePixmapItem(QPixmap(60, 60), item_type="rect"), MovablePixmapItem(QPixmap(60, 60), item_type="circle")),
            (
                HighlightItem(QRectF(0.0, 0.0, 60.0, 20.0), QColor(255, 235, 0)),
                HighlightItem(QRectF(0.0, 0.0, 60.0, 20.0), QColor(0, 200, 255)),
            ),
        ]
        for idx, (first, second) in enumerate(pairs):
            first.setPos(80.0, 80.0 + idx * 100.0)
            second.setPos(260.0, 80.0 + idx * 100.0)
            self.editor.scene.addItem(first)
            self.editor.scene.addItem(second)
            self.editor.scene.clearSelection()
            first.setSelected(True)
            second.setSelected(True)
            QApplication.processEvents()
            self.assertFalse(self.editor.floating_menu.isVisible())

            first.mousePressEvent(_FakeSceneMouseEvent(button=Qt.MouseButton.RightButton))
            QApplication.processEvents()
            self.assertEqual(self.editor.scene.selectedItems(), [second])
            self.assertTrue(self.editor.floating_menu.isVisible())

            second.mousePressEvent(_FakeSceneMouseEvent(button=Qt.MouseButton.RightButton))
            QApplication.processEvents()
            self.assertEqual(self.editor.scene.selectedItems(), [])
            self.assertFalse(self.editor.floating_menu.isVisible())

    def test_r2_canvas07_multi_select_drag_via_pixmap_or_highlight_refreshes_search(self):
        """R2-CANVAS-07: Dragging a co-selected MovableTextItem via a MovablePixmapItem or HighlightItem refreshes search."""
        self._open_blank_pdf()
        txt = MovableTextItem("NEEDLE_R2")
        txt.setPos(100.0, 150.0)
        pm = MovablePixmapItem(QPixmap(60, 60), item_type="rect")
        pm.setPos(300.0, 150.0)
        hl = HighlightItem(QRectF(0.0, 0.0, 80.0, 30.0), QColor(255, 235, 0))
        hl.setPos(300.0, 280.0)
        for it in (txt, pm, hl):
            self.editor.scene.addItem(it)

        self.editor.search_input.setText("NEEDLE_R2")
        self.editor.perform_search()
        QApplication.processEvents()
        self.assertEqual(len(self.editor.search_highlight_items), 1)

        # Drag via MovablePixmapItem
        self.editor.scene.clearSelection()
        txt.setSelected(True)
        pm.setSelected(True)
        p_start = pm.sceneBoundingRect().center()
        p_end = p_start + QPointF(80.0, 60.0)
        self._send_viewport_mouse(QEvent.Type.MouseButtonPress, p_start, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        self._send_viewport_mouse(QEvent.Type.MouseMove, p_end, Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton)
        self._send_viewport_mouse(QEvent.Type.MouseButtonRelease, p_end, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)
        self.assertAlmostEqual(self.editor.search_highlight_items[0].rect().x(), txt.sceneBoundingRect().x() - 2.0, delta=1.0)
        self.assertAlmostEqual(self.editor.search_highlight_items[0].rect().y(), txt.sceneBoundingRect().y() - 1.0, delta=1.0)

        # Drag via HighlightItem
        self.editor.scene.clearSelection()
        txt.setSelected(True)
        hl.setSelected(True)
        h_start = hl.sceneBoundingRect().center()
        h_end = h_start + QPointF(40.0, 50.0)
        self._send_viewport_mouse(QEvent.Type.MouseButtonPress, h_start, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        self._send_viewport_mouse(QEvent.Type.MouseMove, h_end, Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton)
        self._send_viewport_mouse(QEvent.Type.MouseButtonRelease, h_end, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)
        self.assertAlmostEqual(self.editor.search_highlight_items[0].rect().x(), txt.sceneBoundingRect().x() - 2.0, delta=1.0)
        self.assertAlmostEqual(self.editor.search_highlight_items[0].rect().y(), txt.sceneBoundingRect().y() - 1.0, delta=1.0)

    def test_r2_canvas08_dynamic_shape_mark_padding_no_clipping_and_center_preservation(self):
        """R2-CANVAS-08: Shapes/marks pad dynamically with zero clipping, expose draw_margin, and preserve scene center."""
        self._open_blank_pdf()

        # 1. Backward compatibility at bw <= 6: shapes stay 60x60 with draw_margin == 5.0
        for shape in ("rect", "circle", "triangle", "line"):
            self.editor.shape_border_width = 3.0
            self.editor.set_tool(shape)
            self.assertEqual(self.editor.ghost_item.pixmap().width(), 60)
            self.assertEqual(self.editor.ghost_item.pixmap().height(), 60)
            self.editor.apply_tool(QPointF(200.0, 200.0))
            item = self.editor.scene.selectedItems()[0]
            self.assertEqual(item.draw_margin, 5.0)
            self.assertEqual(item.pixmap().width(), 60)
            self.assertEqual(_count_pixmap_edge_pixels(item.pixmap()), 0)

        # 2. Thick stroke bw=20: zero clipping on ghost, placed item, and redraw(); center preserved when rotated/scaled
        for kind, expected_margin, expected_size in (
            ("rect", 12.0, 74),
            ("circle", 12.0, 74),
            ("triangle", 12.0, 74),
            ("line", 12.0, 74),
            ("check", 11.0, 48),
            ("cross", 11.0, 48),
        ):
            self.editor.shape_border_width = 20.0
            self.editor.set_tool(kind)
            self.assertEqual(self.editor.ghost_item.pixmap().width(), expected_size)
            self.assertEqual(_count_pixmap_edge_pixels(self.editor.ghost_item.pixmap()), 0)
            self.editor.apply_tool(QPointF(300.0, 300.0))
            item = self.editor.scene.selectedItems()[0]
            self.assertEqual(item.draw_margin, expected_margin)
            self.assertEqual(item.pixmap().width(), expected_size)
            self.assertEqual(_count_pixmap_edge_pixels(item.pixmap()), 0)

        # 3. Center & inner-geometry preservation across border_width 3 -> 20 -> 1 on a rotated, non-uniformly scaled rect
        self.editor.shape_border_width = 3.0
        self.editor.set_tool("rect")
        self.editor.apply_tool(QPointF(250.0, 400.0))
        rect_item = self.editor.scene.selectedItems()[0]
        rect_item.setScaleXY(1.8, 0.7)
        self.editor.update_rotation(45.0)
        orig_center = rect_item.mapToScene(rect_item.boundingRect().center())
        orig_inner_tl = rect_item.mapToScene(QPointF(rect_item.draw_margin, rect_item.draw_margin))

        rect_item.border_width = 20.0
        rect_item.redraw()
        self.assertEqual(rect_item.draw_margin, 12.0)
        self.assertEqual(rect_item.pixmap().width(), 74)
        self.assertEqual(_count_pixmap_edge_pixels(rect_item.pixmap()), 0)
        new_center = rect_item.mapToScene(rect_item.boundingRect().center())
        new_inner_tl = rect_item.mapToScene(QPointF(rect_item.draw_margin, rect_item.draw_margin))
        self.assertAlmostEqual(new_center.x(), orig_center.x(), delta=1e-4)
        self.assertAlmostEqual(new_center.y(), orig_center.y(), delta=1e-4)
        self.assertAlmostEqual(new_inner_tl.x(), orig_inner_tl.x(), delta=1e-4)
        self.assertAlmostEqual(new_inner_tl.y(), orig_inner_tl.y(), delta=1e-4)

        # 4. Duplicating a thick-stroke rect infers draw_margin automatically from its pixmap size
        target_global = self.editor.view.mapToGlobal(self.editor.view.mapFromScene(QPointF(400.0, 400.0)))
        with mock.patch.object(selection_mixin.QCursor, "pos", return_value=target_global):
            self.editor.duplicate_selected()
        dup = self.editor.scene.selectedItems()[0]
        self.assertIsNot(dup, rect_item)
        self.assertEqual(dup.draw_margin, 12.0)

        # Shrink border_width back to 1.0 -> returns to 60x60 with zero drift
        rect_item.border_width = 1.0
        rect_item.redraw()
        self.assertEqual(rect_item.draw_margin, 5.0)
        self.assertEqual(rect_item.pixmap().width(), 60)
        back_center = rect_item.mapToScene(rect_item.boundingRect().center())
        self.assertAlmostEqual(back_center.x(), orig_center.x(), delta=1e-4)
        self.assertAlmostEqual(back_center.y(), orig_center.y(), delta=1e-4)

    def test_r2_xmod03_check_first_run_defers_while_modal_widget_active(self):
        """R2-XMOD-03: check_first_run() defers by 500ms while a modal widget is active and prompts once clear."""
        self.editor.settings.remove("asked_for_default")

        # While a modal widget is active, check_first_run must defer via owned _first_run_timer and NOT prompt
        with mock.patch.object(QApplication, "activeModalWidget", return_value=object()), mock.patch.object(
            self.editor._first_run_timer, "start"
        ) as m_start, mock.patch.object(QMessageBox, "question") as m_question:
            self.editor.check_first_run()
        m_question.assert_not_called()
        m_start.assert_called_once_with(500)

        # Once modal closes, check_first_run prompts normally and records decision
        with mock.patch.object(QApplication, "activeModalWidget", return_value=None), mock.patch.object(
            QApplication, "activePopupWidget", return_value=None
        ), mock.patch.object(
            QMessageBox, "question", return_value=QMessageBox.StandardButton.No
        ) as m_question:
            self.editor.check_first_run()
        m_question.assert_called_once()
        self.assertTrue(self.editor.settings.value("asked_for_default", False, type=bool))

        # When already asked, check_first_run does not re-arm timer even if a modal is open
        with mock.patch.object(QApplication, "activeModalWidget", return_value=object()), mock.patch.object(
            self.editor._first_run_timer, "start"
        ) as m_start, mock.patch.object(QMessageBox, "question") as m_question:
            self.editor.check_first_run()
        m_start.assert_not_called()
        m_question.assert_not_called()

    def test_r3_canvas01_check_first_run_defers_for_popup_disabled_and_stops_on_close(self):
        """R3-CANVAS-01: check_first_run() defers while disabled or QMenu open, stops on closeEvent, and prompts once clear."""
        self.editor.settings.remove("asked_for_default")
        self.assertTrue(self.editor._first_run_timer.isSingleShot())

        # 1. Disabled editor (e.g. prepare_and_launch_updater readiness wait loop): must defer, not prompt
        self.editor.setEnabled(False)
        try:
            with mock.patch.object(QApplication, "activeModalWidget", return_value=None), mock.patch.object(
                QApplication, "activePopupWidget", return_value=None
            ), mock.patch.object(self.editor._first_run_timer, "start") as m_start, mock.patch.object(
                QMessageBox, "question"
            ) as m_question:
                self.editor.check_first_run()
            m_question.assert_not_called()
            m_start.assert_called_once_with(500)
        finally:
            self.editor.setEnabled(True)

        # 2. Live QMenu popup (activeModalWidget() is None, activePopupWidget() is QMenu): must defer, not prompt
        menu = QMenu(self.editor)
        menu.addAction("Check for Updates")
        popup_observed = {}
        with mock.patch.object(self.editor._first_run_timer, "start") as m_start, mock.patch.object(
            QMessageBox, "question"
        ) as m_question:
            def _trigger_during_menu():
                popup_observed["modal"] = QApplication.activeModalWidget()
                popup_observed["popup"] = QApplication.activePopupWidget()
                self.editor.check_first_run()
                menu.close()

            QTimer.singleShot(20, _trigger_during_menu)
            QTimer.singleShot(500, menu.close)
            menu.exec()
        self.assertIsNone(popup_observed.get("modal"))
        self.assertIs(popup_observed.get("popup"), menu)
        m_question.assert_not_called()
        m_start.assert_called_once_with(500)

        # 3. Once re-enabled and popup/modal clear, check_first_run prompts normally and persists setting
        with mock.patch.object(QApplication, "activeModalWidget", return_value=None), mock.patch.object(
            QApplication, "activePopupWidget", return_value=None
        ), mock.patch.object(
            QMessageBox, "question", return_value=QMessageBox.StandardButton.No
        ) as m_question:
            self.editor.check_first_run()
        m_question.assert_called_once()
        self.assertTrue(self.editor.settings.value("asked_for_default", False, type=bool))

        # 4. Closed window: closeEvent stops _first_run_timer and hidden/closed check_first_run returns without prompting
        ed2 = PDFEditor(skip_first_run=False)
        try:
            ed2.settings.remove("asked_for_default")
            ed2.showNormal()
            ed2.show()
            QApplication.processEvents()
            self.assertTrue(ed2._first_run_timer.isActive())

            ed2.close()
            QApplication.processEvents()
            self.assertFalse(ed2._first_run_timer.isActive())
            self.assertFalse(ed2.isVisible())

            with mock.patch.object(QMessageBox, "question") as m_question:
                loop = QEventLoop()
                QTimer.singleShot(600, loop.quit)
                loop.exec()
                # Also verify direct call while closed/hidden neither prompts nor re-arms timer
                ed2.check_first_run()
            m_question.assert_not_called()
            self.assertFalse(ed2._first_run_timer.isActive())
        finally:
            _env_isolation.destroy_qt_widget(ed2)


if __name__ == "__main__":
    unittest.main()
