import hashlib
import http.client
import http.server
import json
import os
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from updater_test_helpers import (
    _LocalTestServer,
    _create_sample_pdf_bytes,
    _env_isolation,
    _get_qapp,
    _make_minimal_pe,
    _process_events_until,
    app_main,
    updater,
)

from PyQt6.QtCore import QPointF, QRectF
from PyQt6.QtGui import QColor, QPixmap


class TestAutoUpdateWindowPipeline(unittest.TestCase):
    def setUp(self):
        _get_qapp()
        _env_isolation.reset_isolated_qsettings()
        self.addCleanup(_env_isolation.reset_isolated_qsettings)

    def _track_widget(self, widget):
        self.addCleanup(_env_isolation.destroy_qt_widget, widget)
        return widget

    def test_graphical_auto_update_all_four_steps(self):
        new_exe_bytes = _make_minimal_pe(b"NEW_RELEASE_EXE_CONTENT" * 2000)
        new_sha = hashlib.sha256(new_exe_bytes).hexdigest()

        with tempfile.TemporaryDirectory() as tmp, _LocalTestServer(
            {"/Minimal_PDF_Editor.exe": (200, {"Content-Type": "application/octet-stream"}, new_exe_bytes)}
        ) as srv:
            target_exe = os.path.join(tmp, "Minimal_PDF_Editor.exe")
            with open(target_exe, "wb") as f:
                f.write(_make_minimal_pe(b"OLD_EXE_CONTENT"))

            ready_file = os.path.join(tmp, "ready.flag")
            ack_file = os.path.join(tmp, "ack.flag")
            session_dir = os.path.join(tmp, "session")
            os.makedirs(session_dir, exist_ok=True)

            # Deterministic child process acting as the "closing main app" (exits when stdin closes)
            dummy_app = subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.stdin.read()"],
                stdin=subprocess.PIPE,
            )
            try:
                manifest = {
                    "target_exe": target_exe,
                    "download_url": f"{srv.base_url}/Minimal_PDF_Editor.exe",
                    "asset_name": "Minimal_PDF_Editor.exe",
                    "expected_size": len(new_exe_bytes),
                    "expected_sha256": new_sha,
                    "current_version": "V2.5.0",
                    "new_version": "V2.6.0",
                    "release_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/tag/V2.6.0",
                    "pids_to_wait": [dummy_app.pid],
                    "session_dir": session_dir,
                    "ready_file": ready_file,
                    "ack_file": ack_file,
                    "updater_dir": tmp,
                    "allow_insecure_local": True,
                    "visual_pause_seconds": 0.05,
                    "restart_ack_timeout_seconds": 5.0,
                }

                launched_cmds = []

                def fake_launch(exe, session_dir=None, ack_file=None, cleanup_dir=None):
                    launched_cmds.append((exe, session_dir, ack_file, cleanup_dir))
                    # Simulate newly launched app writing ack_file after restoring session
                    if ack_file:
                        with open(ack_file, "w", encoding="utf-8") as af:
                            af.write("restored")
                    dummy_restarted = mock.MagicMock()
                    dummy_restarted.poll.return_value = None
                    return dummy_restarted

                with mock.patch.object(updater, "launch_updated_app", side_effect=fake_launch):
                    win = self._track_widget(updater.AutoUpdateWindow(manifest, auto_close_ms=-1))
                    win.show()
                    # Wait until updater signals readiness / starts Step 1, then release dummy_app cleanly
                    self.assertTrue(_process_events_until(lambda: os.path.exists(ready_file), timeout=5.0))
                    dummy_app.stdin.close()
                    done = _process_events_until(lambda: win._finished, timeout=15.0)
                    self.assertTrue(done, "AutoUpdateWindow did not finish in time")

                    # Verify ready_file was written
                    self.assertTrue(os.path.exists(ready_file))

                    # Verify all 4 graphical step rows finished cleanly
                    for i, row in enumerate(win.step_rows):
                        self.assertEqual(row.state, "done", f"Step {i} state was {row.state}: {row.lbl_detail.text()}")
                    self.assertEqual(win.progress_bar.value(), 100)
                    self.assertIn("Update Complete", win.lbl_header.text())

                    # Verify executable was actually replaced with exact downloaded bytes
                    with open(target_exe, "rb") as f:
                        self.assertEqual(f.read(), new_exe_bytes)

                    # Verify relaunch passed session_dir, ack_file, cleanup_dir
                    self.assertEqual(len(launched_cmds), 1)
                    self.assertEqual(launched_cmds[0][0], target_exe)
                    self.assertEqual(launched_cmds[0][1], session_dir)
                    self.assertEqual(launched_cmds[0][2], ack_file)
                    self.assertEqual(launched_cmds[0][3], tmp)

                    win.close()
            finally:
                if dummy_app.stdin and not dummy_app.stdin.closed:
                    dummy_app.stdin.close()
                if dummy_app.poll() is None:
                    dummy_app.terminate()
                dummy_app.wait(timeout=5)

    def test_graphical_auto_update_download_error_preserves_old_exe_and_offers_restore(self):
        with tempfile.TemporaryDirectory() as tmp, _LocalTestServer(
            {"/broken.exe": (500, {}, b"Server Error")}
        ) as srv:
            target_exe = os.path.join(tmp, "Minimal_PDF_Editor.exe")
            old_bytes = _make_minimal_pe(b"INTACT_ORIGINAL")
            with open(target_exe, "wb") as f:
                f.write(old_bytes)

            manifest = {
                "target_exe": target_exe,
                "download_url": f"{srv.base_url}/broken.exe",
                "asset_name": "Minimal_PDF_Editor.exe",
                "expected_sha256": "a" * 64,
                "current_version": "V2.5.0",
                "new_version": "V2.6.0",
                "pids_to_wait": [],
                "session_dir": tmp,
                "allow_insecure_local": True,
                "visual_pause_seconds": 0.0,
            }

            win = self._track_widget(updater.AutoUpdateWindow(manifest, auto_close_ms=-1))
            win.show()
            self.assertTrue(_process_events_until(lambda: win._finished, timeout=10.0))

            self.assertEqual(win.step_rows[0].state, "done")
            self.assertEqual(win.step_rows[1].state, "error")
            self.assertFalse(win.btn_retry.isHidden())
            self.assertFalse(win.btn_restore.isHidden())
            self.assertFalse(win.btn_github.isHidden())

            # Old exe MUST remain untouched!
            with open(target_exe, "rb") as f:
                self.assertEqual(f.read(), old_bytes)

            # Clicking "Restore Previous App" must relaunch target_exe with session_dir!
            with mock.patch.object(updater, "launch_updated_app") as mock_restore:
                win.btn_restore.click()
                mock_restore.assert_called_once_with(
                    target_exe,
                    session_dir=tmp,
                    ack_file=None,
                    cleanup_dir=None,
                )

            win.close()

    def test_graphical_auto_update_retry_after_transient_failure(self):
        new_exe_bytes = _make_minimal_pe(b"RETRIED_EXE" * 500)
        new_sha = hashlib.sha256(new_exe_bytes).hexdigest()
        attempts = {"count": 0}

        class _FlakyHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                attempts["count"] += 1
                if attempts["count"] == 1:
                    self.send_response(503)
                    self.end_headers()
                    self.wfile.write(b"Temporary outage")
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(new_exe_bytes)))
                self.end_headers()
                self.wfile.write(new_exe_bytes)

            def log_message(self, format, *args):
                pass

        srv = socketserver.TCPServer(("127.0.0.1", 0), _FlakyHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                target_exe = os.path.join(tmp, "Minimal_PDF_Editor.exe")
                with open(target_exe, "wb") as f:
                    f.write(_make_minimal_pe(b"OLD"))
                ack_file = os.path.join(tmp, "ack.flag")

                manifest = {
                    "target_exe": target_exe,
                    "download_url": f"http://127.0.0.1:{port}/Minimal_PDF_Editor.exe",
                    "asset_name": "Minimal_PDF_Editor.exe",
                    "expected_sha256": new_sha,
                    "current_version": "V2.5.0",
                    "new_version": "V2.6.0",
                    "pids_to_wait": [],
                    "session_dir": tmp,
                    "ack_file": ack_file,
                    "allow_insecure_local": True,
                    "visual_pause_seconds": 0.0,
                    "restart_ack_timeout_seconds": 5.0,
                }

                def fake_launch(exe, session_dir=None, ack_file=None, cleanup_dir=None):
                    if ack_file:
                        with open(ack_file, "w", encoding="utf-8") as af:
                            af.write("restored")
                    p = mock.MagicMock()
                    p.poll.return_value = None
                    return p

                with mock.patch.object(updater, "launch_updated_app", side_effect=fake_launch):
                    win = self._track_widget(updater.AutoUpdateWindow(manifest, auto_close_ms=-1))
                    win.show()
                    # First attempt fails on download (HTTP 503)
                    self.assertTrue(_process_events_until(lambda: win._finished, timeout=10.0))
                    self.assertEqual(win.step_rows[1].state, "error")

                    # Click Retry -> second attempt succeeds across all 4 steps!
                    win.btn_retry.click()
                    self.assertTrue(_process_events_until(lambda: win._finished, timeout=10.0))
                    for i, row in enumerate(win.step_rows):
                        self.assertEqual(row.state, "done", f"Retry step {i} was {row.state}")
                    with open(target_exe, "rb") as f:
                        self.assertEqual(f.read(), new_exe_bytes)
                    win.close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_settings_menu_contains_check_for_updates_action(self):
        ed = self._track_widget(app_main.PDFEditor(skip_first_run=True))
        captured_actions = []
        RealQMenu = app_main.QMenu

        class CapturingMenu(RealQMenu):
            def exec(self_menu, *args, **kwargs):
                for a in self_menu.actions():
                    if not a.isSeparator():
                        captured_actions.append((a.text(), a))
                return None

        with mock.patch.object(app_main, "QMenu", CapturingMenu):
            ed.show_settings_menu()

        update_entries = [(t, a) for t, a in captured_actions if "Check for Updates" in t]
        self.assertEqual(
            len(update_entries),
            1,
            f"Expected 'Check for Updates' action in settings menu: {[t for t, _ in captured_actions]}",
        )

        # Verify triggering the action calls ed.check_for_updates
        with mock.patch.object(ed, "check_for_updates") as mock_check:
            with mock.patch.object(app_main, "QMenu", CapturingMenu):
                captured_actions.clear()
                ed.show_settings_menu()
            _, action = next((t, a) for t, a in captured_actions if "Check for Updates" in t)
            action.trigger()
            mock_check.assert_called_once()
        ed.close()

    def test_prepare_and_launch_rejects_unwritable_dir_safely(self):
        ed = self._track_widget(app_main.PDFEditor(skip_first_run=True))
        rel = updater.ReleaseInfo(
            tag_name="V2.6.0",
            release_name="V2.6.0",
            html_url="https://github.com/FlueschPluesch/minimal_pdf_editor/releases/tag/V2.6.0",
            body="",
            published_at="",
            windows_asset_name="Minimal_PDF_Editor.exe",
            windows_download_url="https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V2.6.0/Minimal_PDF_Editor.exe",
            windows_asset_size=100,
            windows_asset_sha256=None,
            is_update_available=True,
            comparison=1,
        )
        with mock.patch.object(
            updater, "check_directory_writable", return_value=(False, "Access denied")
        ), mock.patch("PyQt6.QtWidgets.QMessageBox.warning") as mock_warn:
            ok = updater.prepare_and_launch_updater(
                ed, rel, current_version="V2.5.0", target_exe=r"C:\Program Files\App\Minimal_PDF_Editor.exe"
            )
            self.assertFalse(ok)
            mock_warn.assert_called_once()
        ed.close()

    def test_update_check_dialog_early_close_while_network_slow_no_crash(self):
        unblock = threading.Event()

        def slow_body():
            unblock.wait(timeout=2.0)
            return b'{"tag_name":"V2.6.0","assets":[]}'

        with _LocalTestServer({"/slow": (200, {}, slow_body)}) as srv:
            dlg = self._track_widget(
                updater.UpdateCheckDialog(
                    None,
                    current_version="V2.5.0",
                    build_number=61,
                    platform_system="Windows",
                    is_frozen=True,
                    api_url=f"{srv.base_url}/slow",
                    allow_insecure_local=True,
                )
            )
            dlg.show()
            _get_qapp().processEvents()
            # Close immediately while network request is still blocked!
            dlg.accept()
            dlg.close()
            unblock.set()
            _process_events_until(lambda: len(updater._detached_threads) == 0, timeout=5.0)
            self.assertEqual(len(updater._detached_threads), 0)

    def test_auto_update_window_auto_close_after_worker_deleted(self):
        """Regression test: auto_close_ms timer firing after worker.deleteLater() must close cleanly."""
        new_exe_bytes = _make_minimal_pe(b"AUTOCLOSE_TEST" * 500)
        new_sha = hashlib.sha256(new_exe_bytes).hexdigest()
        with tempfile.TemporaryDirectory() as tmp, _LocalTestServer(
            {"/Minimal_PDF_Editor.exe": (200, {}, new_exe_bytes)}
        ) as srv:
            target_exe = os.path.join(tmp, "Minimal_PDF_Editor.exe")
            with open(target_exe, "wb") as f:
                f.write(_make_minimal_pe(b"OLD"))
            ack_file = os.path.join(tmp, "ack.flag")
            manifest = {
                "target_exe": target_exe,
                "download_url": f"{srv.base_url}/Minimal_PDF_Editor.exe",
                "asset_name": "Minimal_PDF_Editor.exe",
                "expected_sha256": new_sha,
                "current_version": "V2.5.0",
                "new_version": "V2.6.0",
                "pids_to_wait": [],
                "session_dir": tmp,
                "ack_file": ack_file,
                "allow_insecure_local": True,
                "visual_pause_seconds": 0.0,
                "restart_ack_timeout_seconds": 5.0,
            }

            def fake_launch(exe, session_dir=None, ack_file=None, cleanup_dir=None):
                with open(ack_file, "w", encoding="utf-8") as af:
                    af.write("restored")
                p = mock.MagicMock()
                p.poll.return_value = None
                return p

            with mock.patch.object(updater, "launch_updated_app", side_effect=fake_launch):
                win = self._track_widget(updater.AutoUpdateWindow(manifest, auto_close_ms=150))
                win.show()
                # Wait for auto-close to hide & accept dialog AFTER worker finishes and deletes itself
                closed = _process_events_until(
                    lambda: win._finished and not win.isVisible() and len(updater._detached_threads) == 0,
                    timeout=10.0,
                )
                self.assertTrue(closed, "AutoUpdateWindow did not auto-close cleanly after worker deletion")
                self.assertEqual(win.result(), updater.QDialog.DialogCode.Accepted)

    def test_session_roundtrip_zero_drift_rotated_scaled_brush_and_comment_z(self):
        """Regression test: scaled/rotated items, horizontal/rotated brushes, and comment Z-order must not drift."""
        with tempfile.TemporaryDirectory() as tmp:
            pdf_path = os.path.join(tmp, "geometry_test.pdf")
            with open(pdf_path, "wb") as f:
                f.write(_create_sample_pdf_bytes())

            ed1 = self._track_widget(app_main.PDFEditor(skip_first_run=True))
            ed1.open_pdf_file(pdf_path)

            # Scaled text without rotation (same transform origin (0,0) as apply_tool / edit_pdf)
            txt_scaled = app_main.MovableTextItem("Scaled Plain", font_size=16)
            txt_scaled.setScale(2.5)
            txt_scaled.setPos(100, 120)
            ed1.scene.addItem(txt_scaled)

            # Scaled + rotated text (origin at center, as set by update_rotation)
            txt_rot = app_main.MovableTextItem("Scaled Rotated", font_size=16)
            txt_rot.setScale(1.8)
            txt_rot.setPos(100, 260)
            txt_rot.setTransformOriginPoint(txt_rot.boundingRect().center())
            txt_rot.setRotation(30.0)
            ed1.scene.addItem(txt_rot)

            # Non-uniformly scaled + rotated shape
            rect_rot = app_main.MovablePixmapItem(QPixmap(60, 60), item_type="rect")
            rect_rot.color = QColor(0, 100, 200)
            rect_rot.border_width = 3
            rect_rot.filled = False
            rect_rot.redraw()
            rect_rot.setScaleXY(2.0, 0.7)
            rect_rot.setPos(200, 400)
            rect_rot.setTransformOriginPoint(rect_rot.boundingRect().center())
            rect_rot.setRotation(30.0)
            ed1.scene.addItem(rect_rot)

            # Pure horizontal brush stroke + rotated diagonal brush stroke
            ed1.shape_border_width = 4.0
            ed1.mark_color = QColor(180, 20, 20)
            ed1.start_drawing(QPointF(50, 500))
            ed1.continue_drawing(QPointF(250, 500))
            ed1.finish_drawing()
            brush_h = [
                i for i in ed1.scene.items()
                if isinstance(i, app_main.MovablePixmapItem) and i.type_str == "brush"
            ][0]

            ed1.start_drawing(QPointF(50, 580))
            ed1.continue_drawing(QPointF(120, 630))
            ed1.continue_drawing(QPointF(180, 600))
            ed1.finish_drawing()
            brush_d = [
                i for i in ed1.scene.items()
                if isinstance(i, app_main.MovablePixmapItem) and i.type_str == "brush" and i is not brush_h
            ][0]
            brush_d.setScaleXY(1.5, 1.5)
            brush_d.setTransformOriginPoint(brush_d.boundingRect().center())
            brush_d.setRotation(25.0)

            # Highlight with comment brought to front
            hl = app_main.HighlightItem(QRectF(0, 0, 150, 30), QColor(255, 220, 0))
            hl.setPos(100, 700)
            ed1.scene.addItem(hl)
            hl.set_comment("Preserve my Z-order")
            ed1.bring_to_front(hl)

            expected_rects = {
                "txt_scaled": txt_scaled.sceneBoundingRect(),
                "txt_rot": txt_rot.sceneBoundingRect(),
                "rect_rot": rect_rot.sceneBoundingRect(),
                "brush_h": brush_h.sceneBoundingRect(),
                "brush_d": brush_d.sceneBoundingRect(),
            }
            expected_z = (hl.zValue(), hl.comment_line.zValue(), hl.comment_box.zValue())

            sess_dir = os.path.join(tmp, "sess")
            updater.capture_editor_session(ed1, sess_dir)

            ed2 = self._track_widget(app_main.PDFEditor(skip_first_run=True))
            self.assertTrue(updater.restore_editor_session(ed2, sess_dir))

            txts = {i.toPlainText(): i for i in ed2.scene.items() if isinstance(i, app_main.MovableTextItem)}
            r_rect = [
                i for i in ed2.scene.items()
                if isinstance(i, app_main.MovablePixmapItem) and i.type_str == "rect"
            ][0]
            r_brushes = sorted(
                [
                    i for i in ed2.scene.items()
                    if isinstance(i, app_main.MovablePixmapItem) and i.type_str == "brush"
                ],
                key=lambda b: b.pos().y(),
            )
            r_hl = [i for i in ed2.scene.items() if isinstance(i, app_main.HighlightItem)][0]

            actual_rects = {
                "txt_scaled": txts["Scaled Plain"].sceneBoundingRect(),
                "txt_rot": txts["Scaled Rotated"].sceneBoundingRect(),
                "rect_rot": r_rect.sceneBoundingRect(),
                "brush_h": r_brushes[0].sceneBoundingRect(),
                "brush_d": r_brushes[1].sceneBoundingRect(),
            }
            for key, exp in expected_rects.items():
                act = actual_rects[key]
                self.assertAlmostEqual(act.x(), exp.x(), places=2, msg=f"{key} x drifted")
                self.assertAlmostEqual(act.y(), exp.y(), places=2, msg=f"{key} y drifted")
                self.assertAlmostEqual(act.width(), exp.width(), places=2, msg=f"{key} width drifted")
                self.assertAlmostEqual(act.height(), exp.height(), places=2, msg=f"{key} height drifted")

            self.assertEqual((r_hl.zValue(), r_hl.comment_line.zValue(), r_hl.comment_box.zValue()), expected_z)

            # Also check legacy state JSON (without origin / pixmap_w / comment_z) restores cleanly
            legacy_json = json.dumps({
                "items": [
                    {"type": "text", "text": "Legacy Scaled", "x": 100.0, "y": 120.0, "scale": 2.0, "rotation": 0.0},
                    {"type": "highlight", "x": 50.0, "y": 200.0, "w": 120.0, "h": 25.0, "color": [255, 235, 0], "comment": "Legacy note", "z": 12.0},
                ]
            })
            ed3 = self._track_widget(app_main.PDFEditor(skip_first_run=True))
            ed3.open_pdf_file(pdf_path)
            ed3.restore_state(legacy_json)
            lt = [i for i in ed3.scene.items() if isinstance(i, app_main.MovableTextItem)][0]
            self.assertAlmostEqual(lt.sceneBoundingRect().x(), 100.0, places=2)
            lhl = [i for i in ed3.scene.items() if isinstance(i, app_main.HighlightItem)][0]
            self.assertGreater(lhl.comment_box.zValue(), 100.0)
            self.assertGreater(lhl.comment_line.zValue(), lhl.zValue())

            ed1.close()
            ed2.close()
            ed3.close()

    def test_readonly_target_exe_unlock_and_replace(self):
        """Read-only target_exe must not stall Step 1 or leave .old.bak behind."""
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "Minimal_PDF_Editor.exe")
            staged = os.path.join(tmp, ".staged.tmp")
            old_pe = _make_minimal_pe(b"OLD_RO")
            new_pe = _make_minimal_pe(b"NEW_RW")
            with open(target, "wb") as f:
                f.write(old_pe)
            with open(staged, "wb") as f:
                f.write(new_pe)
            os.chmod(target, stat.S_IREAD)

            self.assertTrue(updater.is_file_writable_unlocked(target))

            os.chmod(target, stat.S_IREAD)
            updater.replace_executable_safely(target, staged, max_wait_seconds=2.0)
            self.assertFalse(os.path.exists(target + ".old.bak"))
            with open(target, "rb") as f:
                self.assertEqual(f.read(), new_pe)

    def test_wait_for_pids_reports_other_open_instance(self):
        """When parent PIDs exit but target_exe remains locked, status_callback must notify user."""
        statuses = []
        with mock.patch.object(updater, "is_file_writable_unlocked", return_value=False):
            ok = updater.wait_for_pids_to_exit(
                [],
                target_exe="dummy.exe",
                timeout_seconds=1.8,
                poll_interval=0.1,
                status_callback=statuses.append,
            )
        self.assertFalse(ok)
        self.assertEqual(len(statuses), 1)
        self.assertIn("Another window", statuses[0])

    def test_download_blocks_http_downgrade_redirect_and_size_mismatch_and_incomplete_read(self):
        """Verify _SafeRedirectHandler blocks HTTP downgrade & cross-host HTTPS, and size mismatch / IncompleteRead fail cleanly."""
        fake_exe = _make_minimal_pe(b"X" * 5000)
        fake_sha = hashlib.sha256(fake_exe).hexdigest()

        with tempfile.TemporaryDirectory() as tmp:
            # 1a. _SafeRedirectHandler blocks https -> http downgrade before following
            handler = updater._SafeRedirectHandler(allow_insecure_local=False)
            req = updater.urllib.request.Request("https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V2.6.0/Minimal_PDF_Editor.exe")
            with self.assertRaisesRegex(updater.UpdateStepError, "Blocked insecure redirect"):
                handler.redirect_request(req, None, 302, "Found", {}, "http://evil.example.com/app.exe")

            # 1b. UPD-03: _SafeRedirectHandler blocks cross-host HTTPS redirects to arbitrary hosts
            with self.assertRaisesRegex(updater.UpdateStepError, "Blocked insecure redirect"):
                handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example.com/app.exe")
            with self.assertRaisesRegex(updater.UpdateStepError, "Blocked insecure redirect"):
                handler.redirect_request(req, None, 302, "Found", {}, "https://raw.githubusercontent.com/evil/repo/main/app.exe")

            # 2. expected_size mismatch caught even when server omits Content-Length
            class _NoLengthHandler(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(fake_exe)
                def log_message(self, *a):
                    pass

            srv = socketserver.TCPServer(("127.0.0.1", 0), _NoLengthHandler)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                dest = os.path.join(tmp, "mismatch.exe")
                with self.assertRaisesRegex(updater.UpdateStepError, "size mismatch"):
                    updater.download_file_with_progress(
                        f"http://127.0.0.1:{port}/app.exe",
                        dest,
                        expected_size=len(fake_exe) + 1024,
                        expected_sha256=fake_sha,
                        allow_insecure_local=True,
                    )
                self.assertFalse(os.path.exists(dest))
            finally:
                srv.shutdown()
                srv.server_close()

            # 3. http.client.IncompleteRead caught and cleaned up as UpdateStepError
            dest2 = os.path.join(tmp, "incomplete.exe")
            fake_resp = mock.MagicMock()
            fake_resp.__enter__.return_value = fake_resp
            fake_resp.geturl.return_value = "https://objects.githubusercontent.com/test.exe"
            fake_resp.headers = {}
            fake_resp.read.side_effect = [b"MZ1234", http.client.IncompleteRead(b"partial", 100)]
            fake_opener = mock.MagicMock()
            fake_opener.open.return_value = fake_resp
            with mock.patch.object(updater.urllib.request, "build_opener", return_value=fake_opener):
                with self.assertRaisesRegex(updater.UpdateStepError, "Download failed"):
                    updater.download_file_with_progress(
                        "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V2.6.0/Minimal_PDF_Editor.exe",
                        dest2,
                        expected_sha256=fake_sha,
                    )
            self.assertFalse(os.path.exists(dest2))

    def test_clean_subprocess_env_respects_path_boundaries_and_multi_entry_qt_vars(self):
        fake_meipass = os.path.abspath(os.path.join(tempfile.gettempdir(), "_MEI12"))
        sibling_dir = os.path.abspath(os.path.join(tempfile.gettempdir(), "_MEI1234"))
        other_qt = os.path.abspath(os.path.join(tempfile.gettempdir(), "other_qt_plugins"))
        fake_env = {
            "QT_PLUGIN_PATH": os.pathsep.join([os.path.join(fake_meipass, "plugins"), other_qt]),
            "PATH": os.pathsep.join([fake_meipass, sibling_dir, r"C:\Windows\System32"]),
            "PYTHONPATH": fake_meipass,
        }
        with mock.patch.dict(os.environ, fake_env, clear=True), mock.patch.object(
            sys, "_MEIPASS", fake_meipass, create=True
        ):
            cleaned = updater.get_clean_subprocess_env()
            self.assertEqual(cleaned["QT_PLUGIN_PATH"], other_qt)
            self.assertIn(sibling_dir, cleaned["PATH"].split(os.pathsep))
            self.assertNotIn(fake_meipass, cleaned["PATH"].split(os.pathsep))
            self.assertNotIn("PYTHONPATH", cleaned)

    def test_auto_update_window_reports_failed_ack_accurately(self):
        """If updated app writes 'failed' into ack_file, Step 4 must not falsely claim session was restored."""
        new_exe_bytes = _make_minimal_pe(b"ACK_FAIL_TEST" * 500)
        new_sha = hashlib.sha256(new_exe_bytes).hexdigest()
        with tempfile.TemporaryDirectory() as tmp, _LocalTestServer(
            {"/Minimal_PDF_Editor.exe": (200, {}, new_exe_bytes)}
        ) as srv:
            target_exe = os.path.join(tmp, "Minimal_PDF_Editor.exe")
            with open(target_exe, "wb") as f:
                f.write(_make_minimal_pe(b"OLD"))
            ack_file = os.path.join(tmp, "ack.flag")
            manifest = {
                "target_exe": target_exe,
                "download_url": f"{srv.base_url}/Minimal_PDF_Editor.exe",
                "asset_name": "Minimal_PDF_Editor.exe",
                "expected_sha256": new_sha,
                "current_version": "V2.5.0",
                "new_version": "V2.6.0",
                "pids_to_wait": [],
                "session_dir": tmp,
                "ack_file": ack_file,
                "allow_insecure_local": True,
                "visual_pause_seconds": 0.0,
                "restart_ack_timeout_seconds": 5.0,
            }

            def fake_launch(exe, session_dir=None, ack_file=None, cleanup_dir=None):
                with open(ack_file, "w", encoding="utf-8") as af:
                    af.write("failed")
                p = mock.MagicMock()
                p.poll.return_value = None
                return p

            with mock.patch.object(updater, "launch_updated_app", side_effect=fake_launch):
                win = self._track_widget(updater.AutoUpdateWindow(manifest, auto_close_ms=-1))
                win.show()
                self.assertTrue(_process_events_until(lambda: win._finished, timeout=10.0))
                self.assertEqual(win.step_rows[3].state, "done")
                self.assertIn("could not be restored", win.step_rows[3].lbl_detail.text())
                win.close()

    def test_prepare_and_launch_reenables_editor_on_timeout(self):
        """Editor is disabled during updater handoff and re-enabled cleanly if updater fails to signal ready."""
        ed = self._track_widget(app_main.PDFEditor(skip_first_run=True))
        rel = updater.ReleaseInfo(
            tag_name="V2.6.0",
            release_name="V2.6.0",
            html_url="https://github.com/FlueschPluesch/minimal_pdf_editor/releases/tag/V2.6.0",
            body="",
            published_at="",
            windows_asset_name="Minimal_PDF_Editor.exe",
            windows_download_url="https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V2.6.0/Minimal_PDF_Editor.exe",
            windows_asset_size=100,
            windows_asset_sha256=None,
            is_update_available=True,
            comparison=1,
        )
        with tempfile.TemporaryDirectory() as tmp:
            fake_exe = os.path.join(tmp, "Minimal_PDF_Editor.exe")
            with open(fake_exe, "wb") as f:
                f.write(b"MZ_FAKE")

            fake_proc = mock.MagicMock()
            fake_proc.poll.return_value = 1  # exited immediately before writing ready_file

            with mock.patch.object(updater.subprocess, "Popen", return_value=fake_proc), mock.patch(
                "PyQt6.QtWidgets.QMessageBox.critical"
            ) as mock_crit:
                ok = updater.prepare_and_launch_updater(
                    ed,
                    rel,
                    current_version="V2.5.0",
                    target_exe=fake_exe,
                    ready_timeout_seconds=0.5,
                )
                self.assertFalse(ok)
                self.assertTrue(ed.isEnabled())
                mock_crit.assert_called_once()
        ed.close()


if __name__ == "__main__":
    unittest.main()
