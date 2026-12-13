import hashlib
import http.client
import http.server
import os
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from updater_test_helpers import (
    _LocalTestServer,
    _env_isolation,
    _get_qapp,
    _make_minimal_pe,
    _process_events_until,
    updater,
)

from PyQt6.QtCore import QEvent, Qt
from PyQt6.QtGui import QCloseEvent, QKeyEvent
from PyQt6.QtWidgets import QApplication


class TestAutoUpdateWindowCancellation(unittest.TestCase):
    def setUp(self):
        _get_qapp()
        _env_isolation.reset_isolated_qsettings()
        self.addCleanup(_env_isolation.reset_isolated_qsettings)

    def _track_widget(self, widget):
        self.addCleanup(_env_isolation.destroy_qt_widget, widget)
        return widget

    def test_auto_update_window_cancel_shows_cancelled_state_and_primary_restore(self):
        """Cancelling during download shows 'Update Cancelled' (not 'Update Failed') and highlights Restore."""
        send_started = threading.Event()
        release_stream = threading.Event()

        class _SlowStreamHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", str(65536 * 20))
                self.end_headers()
                self.wfile.write(b"MZ" + b"\x00" * 65534)
                self.wfile.flush()
                send_started.set()
                release_stream.wait(timeout=3.0)
                try:
                    self.wfile.write(b"\x00" * 65536)
                    self.wfile.flush()
                except OSError:
                    pass
            def log_message(self, *a):
                pass

        srv = socketserver.TCPServer(("127.0.0.1", 0), _SlowStreamHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                target_exe = os.path.join(tmp, "Minimal_PDF_Editor.exe")
                old_pe = _make_minimal_pe(b"OLD_SAFE")
                with open(target_exe, "wb") as f:
                    f.write(old_pe)
                manifest = {
                    "target_exe": target_exe,
                    "download_url": f"http://127.0.0.1:{port}/slow.exe",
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
                self.assertTrue(_process_events_until(lambda: send_started.is_set(), timeout=5.0))
                win.btn_cancel_or_close.click()
                release_stream.set()
                self.assertTrue(_process_events_until(lambda: win._finished, timeout=10.0))
                self.assertEqual(win.lbl_header.text(), "Update Cancelled")
                self.assertFalse(win.btn_restore.isHidden())
                self.assertEqual(win.btn_restore.objectName(), "primaryButton")
                with open(target_exe, "rb") as f:
                    self.assertEqual(f.read(), old_pe)
                win.close()
        finally:
            release_stream.set()
            srv.shutdown()
            srv.server_close()

    def test_auto_update_window_escape_during_step2_cancels_and_stays_open(self):
        """Regression test: Escape during Step 2 must cancel cleanly and stay open with 'Update Cancelled' + 'Restore Previous App'."""
        send_started = threading.Event()
        release_stream = threading.Event()

        class _SlowStreamHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", str(65536 * 20))
                self.end_headers()
                self.wfile.write(b"MZ" + b"\x00" * 65534)
                self.wfile.flush()
                send_started.set()
                release_stream.wait(timeout=3.0)
                try:
                    self.wfile.write(b"\x00" * 65536)
                    self.wfile.flush()
                except OSError:
                    pass

            def log_message(self, *a):
                pass

        srv = socketserver.TCPServer(("127.0.0.1", 0), _SlowStreamHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                target_exe = os.path.join(tmp, "Minimal_PDF_Editor.exe")
                old_pe = _make_minimal_pe(b"OLD_ESCAPE_SAFE")
                with open(target_exe, "wb") as f:
                    f.write(old_pe)
                manifest = {
                    "target_exe": target_exe,
                    "download_url": f"http://127.0.0.1:{port}/slow.exe",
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
                self.assertTrue(
                    _process_events_until(
                        lambda: send_started.is_set() and win.step_rows[1].state == "active",
                        timeout=5.0,
                    )
                )

                # Press Escape during Step 2 (download) — asserts synchronous cancelling state before
                # draining queued worker step_cancelled signals via _process_events_until below
                esc_ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
                QApplication.sendEvent(win, esc_ev)

                # Window MUST remain visible while cancelling (not silently rejected/closed)
                self.assertTrue(win.isVisible())
                self.assertEqual(win.lbl_footer_status.text(), "Cancelling update...")
                self.assertFalse(win.btn_cancel_or_close.isEnabled())

                # Second Escape while still cancelling must also keep the window open
                esc_ev2 = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
                QApplication.sendEvent(win, esc_ev2)
                self.assertTrue(win.isVisible())
                self.assertEqual(win.lbl_footer_status.text(), "Cancelling update...")

                release_stream.set()
                self.assertTrue(_process_events_until(lambda: win._finished, timeout=10.0))

                self.assertTrue(win.isVisible())
                self.assertEqual(win.lbl_header.text(), "Update Cancelled")
                self.assertFalse(win.btn_restore.isHidden())
                self.assertEqual(win.btn_restore.objectName(), "primaryButton")
                with open(target_exe, "rb") as f:
                    self.assertEqual(f.read(), old_pe)

                # Once finished, Escape closes the dialog cleanly
                esc_after = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
                QApplication.sendEvent(win, esc_after)
                _get_qapp().processEvents()
                self.assertFalse(win.isVisible())
        finally:
            release_stream.set()
            srv.shutdown()
            srv.server_close()

    def test_auto_update_window_escape_and_x_during_step1_cancels_and_stays_open(self):
        """Regression test: Escape and window-X during Step 1 must cancel cleanly and keep the window open."""
        with tempfile.TemporaryDirectory() as tmp:
            target_exe = os.path.join(tmp, "Minimal_PDF_Editor.exe")
            with open(target_exe, "wb") as f:
                f.write(b"MZ_OLD_STEP1")

            # Simulate target_exe locked after parent already closed -> Step 1 waits, Restore should appear on cancel
            manifest = {
                "target_exe": target_exe,
                "download_url": "http://127.0.0.1:9/unused.exe",
                "asset_name": "Minimal_PDF_Editor.exe",
                "current_version": "V2.5.0",
                "new_version": "V2.6.0",
                "pids_to_wait": [],
                "session_dir": tmp,
                "allow_insecure_local": True,
                "visual_pause_seconds": 0.0,
            }

            with mock.patch.object(updater, "is_file_writable_unlocked", return_value=False):
                # 1. Escape during Step 1
                win = self._track_widget(updater.AutoUpdateWindow(manifest, auto_close_ms=-1))
                win.show()
                self.assertTrue(
                    _process_events_until(lambda: win.step_rows[0].state == "active", timeout=5.0)
                )
                esc_ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
                QApplication.sendEvent(win, esc_ev)
                _get_qapp().processEvents()
                self.assertTrue(win.isVisible())
                self.assertTrue(_process_events_until(lambda: win._finished, timeout=10.0))
                self.assertTrue(win.isVisible())
                self.assertEqual(win.lbl_header.text(), "Update Cancelled")
                self.assertFalse(win.btn_restore.isHidden())
                win.close()

                # 2. Window-X close event during Step 1
                win2 = self._track_widget(updater.AutoUpdateWindow(manifest, auto_close_ms=-1))
                win2.show()
                self.assertTrue(
                    _process_events_until(lambda: win2.step_rows[0].state == "active", timeout=5.0)
                )
                close_ev = QCloseEvent()
                QApplication.sendEvent(win2, close_ev)
                _get_qapp().processEvents()
                self.assertFalse(close_ev.isAccepted())
                self.assertTrue(win2.isVisible())
                self.assertTrue(_process_events_until(lambda: win2._finished, timeout=10.0))
                self.assertTrue(win2.isVisible())
                self.assertEqual(win2.lbl_header.text(), "Update Cancelled")
                self.assertFalse(win2.btn_restore.isHidden())
                win2.close()

    def test_auto_update_window_escape_and_close_ignored_during_step3(self):
        """Regression test: Escape, window-X, and reject() during Step 3 must be ignored without cancelling or closing."""
        new_exe_bytes = _make_minimal_pe(b"STEP3_GUARD_TEST" * 500)
        new_sha = hashlib.sha256(new_exe_bytes).hexdigest()
        step3_entered = threading.Event()
        release_step3 = threading.Event()
        real_replace = updater.replace_executable_safely

        def paused_replace(target_exe, downloaded_exe, **kwargs):
            step3_entered.set()
            release_step3.wait(timeout=5.0)
            return real_replace(target_exe, downloaded_exe, **kwargs)

        with tempfile.TemporaryDirectory() as tmp, _LocalTestServer(
            {"/Minimal_PDF_Editor.exe": (200, {}, new_exe_bytes)}
        ) as srv:
            target_exe = os.path.join(tmp, "Minimal_PDF_Editor.exe")
            with open(target_exe, "wb") as f:
                f.write(_make_minimal_pe(b"OLD_STEP3"))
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

            try:
                with mock.patch.object(
                    updater, "replace_executable_safely", side_effect=paused_replace
                ), mock.patch.object(updater, "launch_updated_app", side_effect=fake_launch):
                    win = self._track_widget(updater.AutoUpdateWindow(manifest, auto_close_ms=-1))
                    win.show()
                    self.assertTrue(
                        _process_events_until(
                            lambda: step3_entered.is_set() and win.step_rows[2].state == "active",
                            timeout=10.0,
                        )
                    )
                    footer_before = win.lbl_footer_status.text()
                    self.assertFalse(win.btn_cancel_or_close.isEnabled())

                    # Escape, QCloseEvent, reject(), done(Rejected) must ALL be ignored
                    QApplication.sendEvent(
                        win, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
                    )
                    close_ev = QCloseEvent()
                    QApplication.sendEvent(win, close_ev)
                    win.reject()
                    win.done(updater.QDialog.DialogCode.Rejected)
                    _get_qapp().processEvents()

                    self.assertFalse(close_ev.isAccepted())
                    self.assertTrue(win.isVisible())
                    self.assertFalse(win._finished)
                    self.assertEqual(win.lbl_footer_status.text(), footer_before)
                    self.assertNotIn("Cancelling", win.lbl_footer_status.text())
                    self.assertFalse(win.worker.is_cancelled())

                    release_step3.set()
                    self.assertTrue(_process_events_until(lambda: win._finished, timeout=10.0))
                    for i, row in enumerate(win.step_rows):
                        self.assertEqual(row.state, "done", f"Step {i} was {row.state}")
                    win.close()
            finally:
                release_step3.set()

    def test_auto_update_window_escape_and_close_ignored_during_step4(self):
        """Regression test: Escape and window-X during Step 4 must be ignored without 'Cancelling update...' or premature close."""
        new_exe_bytes = _make_minimal_pe(b"STEP4_GUARD_TEST" * 500)
        new_sha = hashlib.sha256(new_exe_bytes).hexdigest()
        step4_entered = threading.Event()

        with tempfile.TemporaryDirectory() as tmp, _LocalTestServer(
            {"/Minimal_PDF_Editor.exe": (200, {}, new_exe_bytes)}
        ) as srv:
            target_exe = os.path.join(tmp, "Minimal_PDF_Editor.exe")
            with open(target_exe, "wb") as f:
                f.write(_make_minimal_pe(b"OLD_STEP4"))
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
                "restart_ack_timeout_seconds": 10.0,
            }

            def fake_launch(exe, session_dir=None, ack_file=None, cleanup_dir=None):
                # Do NOT write ack_file yet so Step 4 remains active while we test Escape & X
                step4_entered.set()
                p = mock.MagicMock()
                p.poll.return_value = None
                return p

            with mock.patch.object(updater, "launch_updated_app", side_effect=fake_launch):
                win = self._track_widget(updater.AutoUpdateWindow(manifest, auto_close_ms=-1))
                win.show()
                try:
                    self.assertTrue(
                        _process_events_until(
                            lambda: step4_entered.is_set() and win.step_rows[3].state == "active",
                            timeout=10.0,
                        )
                    )
                    # Verify we are in the exact post-replace Step 4 window where in_critical_replace is already False
                    self.assertFalse(win.worker.in_critical_replace)
                    self.assertTrue(win.worker.is_non_cancellable())
                    self.assertFalse(win.btn_cancel_or_close.isEnabled())
                    footer_before = win.lbl_footer_status.text()
                    self.assertIn("Restarting", footer_before)

                    # 1. Press Escape during Step 4 (both on window and child widget) -> must be ignored
                    esc_ev = QKeyEvent(
                        QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier
                    )
                    QApplication.sendEvent(win, esc_ev)
                    QApplication.sendEvent(
                        win.progress_bar,
                        QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier),
                    )
                    _get_qapp().processEvents()
                    self.assertTrue(win.isVisible())
                    self.assertFalse(win._finished)
                    self.assertEqual(win.lbl_footer_status.text(), footer_before)
                    self.assertNotIn("Cancelling", win.lbl_footer_status.text())
                    self.assertFalse(win.worker.is_cancelled())

                    # 2. Synthetic QCloseEvent during Step 4 -> must be ignored
                    close_ev = QCloseEvent()
                    QApplication.sendEvent(win, close_ev)
                    _get_qapp().processEvents()
                    self.assertFalse(close_ev.isAccepted())
                    self.assertTrue(win.isVisible())
                    self.assertEqual(win.lbl_footer_status.text(), footer_before)
                    self.assertNotIn("Cancelling", win.lbl_footer_status.text())

                    # 3. Genuine Windows WM_CLOSE (when running on real Win32 QPA) + QWidget.close() path -> must be ignored
                    self.assertFalse(win.close(), "win.close() must return False while Step 4 is non-cancellable")
                    _get_qapp().processEvents()
                    self.assertTrue(win.isVisible())
                    self.assertEqual(win.lbl_footer_status.text(), footer_before)
                    self.assertNotIn("Cancelling", win.lbl_footer_status.text())

                    if sys.platform == "win32" and _get_qapp().platformName().lower() == "windows":
                        import ctypes

                        WM_CLOSE = 0x0010
                        user32 = ctypes.WinDLL("user32", use_last_error=True)
                        wid = int(win.winId())
                        self.assertTrue(user32.IsWindow(wid), f"Expected real Win32 HWND, got {wid}")
                        user32.SendMessageW(wid, WM_CLOSE, 0, 0)
                        _get_qapp().processEvents()
                        self.assertTrue(win.isVisible())
                        self.assertEqual(win.lbl_footer_status.text(), footer_before)
                        self.assertNotIn("Cancelling", win.lbl_footer_status.text())

                    # 4. Direct reject() / done(Rejected) -> must be ignored
                    win.reject()
                    win.done(updater.QDialog.DialogCode.Rejected)
                    _get_qapp().processEvents()
                    self.assertTrue(win.isVisible())
                    self.assertEqual(win.lbl_footer_status.text(), footer_before)

                    # Now allow Step 4 to complete by writing the session-restored ack
                    with open(ack_file, "w", encoding="utf-8") as af:
                        af.write("restored")
                    self.assertTrue(_process_events_until(lambda: win._finished, timeout=10.0))

                    for i, row in enumerate(win.step_rows):
                        self.assertEqual(row.state, "done", f"Step {i} was {row.state}")
                    self.assertIn("Update Complete", win.lbl_header.text())
                    with open(target_exe, "rb") as f:
                        self.assertEqual(f.read(), new_exe_bytes)

                    # Once finished, Escape closes the dialog cleanly
                    QApplication.sendEvent(
                        win, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
                    )
                    _get_qapp().processEvents()
                    self.assertFalse(win.isVisible())
                finally:
                    # Ensure worker unblocks even if an assertion failed
                    if not os.path.exists(ack_file):
                        with open(ack_file, "w", encoding="utf-8") as af:
                            af.write("restored")
                    _process_events_until(lambda: win._finished, timeout=5.0)
                    win.close()

    def test_auto_update_window_cancel_during_pause_before_step3_aborts_cleanly(self):
        """Regression test (TST-03 deterministic): Cancelling during pause between Step 2 and Step 3 aborts before replacing the .exe."""
        new_exe_bytes = _make_minimal_pe(b"PAUSE_CANCEL_TEST" * 500)
        new_sha = hashlib.sha256(new_exe_bytes).hexdigest()
        pause_entered = threading.Event()
        release_pause = threading.Event()
        real_sleep = time.sleep
        pause_calls = {"n": 0}

        def _deterministic_pause_sleep(seconds):
            # Step 1 pause is call #1; Step 2 pause (before Step 3) is call #2
            if abs(seconds - 0.1234) < 1e-6:
                pause_calls["n"] += 1
                if pause_calls["n"] == 2:
                    pause_entered.set()
                    release_pause.wait(timeout=5.0)
                    return
                return
            real_sleep(seconds)

        with tempfile.TemporaryDirectory() as tmp, _LocalTestServer(
            {"/Minimal_PDF_Editor.exe": (200, {}, new_exe_bytes)}
        ) as srv:
            target_exe = os.path.join(tmp, "Minimal_PDF_Editor.exe")
            old_pe = _make_minimal_pe(b"OLD_PAUSE_SAFE")
            with open(target_exe, "wb") as f:
                f.write(old_pe)
            manifest = {
                "target_exe": target_exe,
                "download_url": f"{srv.base_url}/Minimal_PDF_Editor.exe",
                "asset_name": "Minimal_PDF_Editor.exe",
                "expected_sha256": new_sha,
                "current_version": "V2.5.0",
                "new_version": "V2.6.0",
                "pids_to_wait": [],
                "session_dir": tmp,
                "allow_insecure_local": True,
                "visual_pause_seconds": 0.1234,
            }
            try:
                with mock.patch.object(updater.time, "sleep", side_effect=_deterministic_pause_sleep):
                    win = self._track_widget(updater.AutoUpdateWindow(manifest, auto_close_ms=-1))
                    win.show()
                    self.assertTrue(
                        _process_events_until(
                            lambda: pause_entered.is_set()
                            and win.step_rows[1].state == "done"
                            and win.step_rows[2].state == "pending",
                            timeout=5.0,
                        )
                    )
                    QApplication.sendEvent(
                        win, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
                    )
                    _get_qapp().processEvents()
                    self.assertTrue(win.isVisible())
                    release_pause.set()
                    self.assertTrue(_process_events_until(lambda: win._finished, timeout=10.0))
                    self.assertTrue(win.isVisible())
                    self.assertEqual(win.lbl_header.text(), "Update Cancelled")
                    self.assertEqual(win.step_rows[1].state, "done")
                    self.assertEqual(win.step_rows[2].state, "error")
                    self.assertFalse(win.btn_restore.isHidden())
                    with open(target_exe, "rb") as f:
                        self.assertEqual(f.read(), old_pe)
                    win.close()
            finally:
                release_pause.set()

    def test_auto_update_window_escape_during_step1_with_live_closing_pid_shows_restore(self):
        """Regression test (TST-03 deterministic): Escape during Step 1 while closing main app PID is alive shows Restore."""
        with tempfile.TemporaryDirectory() as tmp:
            target_exe = os.path.join(tmp, "Minimal_PDF_Editor.exe")
            with open(target_exe, "wb") as f:
                f.write(_make_minimal_pe(b"OLD_LIVE_PID"))

            # Long sleep terminated deterministically in finally so slow machines never race it
            closing_app = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            try:
                manifest = {
                    "target_exe": target_exe,
                    "download_url": "http://127.0.0.1:9/unused.exe",
                    "asset_name": "Minimal_PDF_Editor.exe",
                    "expected_sha256": "a" * 64,
                    "current_version": "V2.5.0",
                    "new_version": "V2.6.0",
                    "pids_to_wait": [closing_app.pid],
                    "session_dir": tmp,
                    "allow_insecure_local": True,
                    "visual_pause_seconds": 0.0,
                }
                win = self._track_widget(updater.AutoUpdateWindow(manifest, auto_close_ms=-1))
                win.show()
                self.assertTrue(
                    _process_events_until(lambda: win.step_rows[0].state == "active", timeout=5.0)
                )
                self.assertTrue(updater.is_process_alive(closing_app.pid))

                # Press Escape while closing_app is still alive in Step 1
                QApplication.sendEvent(
                    win, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
                )
                self.assertTrue(_process_events_until(lambda: win._finished, timeout=10.0))

                self.assertTrue(win.isVisible())
                self.assertEqual(win.lbl_header.text(), "Update Cancelled")
                self.assertFalse(
                    win.btn_restore.isHidden(),
                    "'Restore Previous App' must be visible even if parent PID was still exiting at cancel time",
                )
                self.assertEqual(win.btn_restore.objectName(), "primaryButton")
                self.assertTrue(win.btn_restore.isDefault())
                self.assertFalse(win.btn_cancel_or_close.isDefault())

                # Pressing Enter on Update Cancelled must trigger Restore Previous App, not Close
                with mock.patch.object(updater, "launch_updated_app") as mock_restore:
                    QApplication.sendEvent(
                        win,
                        QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier),
                    )
                    _get_qapp().processEvents()
                    mock_restore.assert_called_once_with(
                        target_exe,
                        session_dir=tmp,
                        ack_file=None,
                        cleanup_dir=None,
                    )
                win.close()
            finally:
                if closing_app.poll() is None:
                    closing_app.terminate()
                closing_app.wait(timeout=5)

    def test_auto_update_window_enter_ignored_during_active_steps_and_activates_primary_on_failure(self):
        """Regression test: Enter/Return during Steps 1-2 must not cancel, and Enter on Update Failed must activate Retry (not Close)."""
        attempts = {"count": 0}
        new_exe_bytes = _make_minimal_pe(b"ENTER_RETRY_OK" * 500)
        new_sha = hashlib.sha256(new_exe_bytes).hexdigest()
        step2_started = threading.Event()
        release_step2 = threading.Event()

        class _FailFirstThenSucceedHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                attempts["count"] += 1
                if attempts["count"] == 1:
                    step2_started.set()
                    release_step2.wait(timeout=5.0)
                    self.send_response(503)
                    self.end_headers()
                    self.wfile.write(b"Transient error")
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(new_exe_bytes)))
                self.end_headers()
                self.wfile.write(new_exe_bytes)

            def log_message(self, *a):
                pass

        srv = socketserver.TCPServer(("127.0.0.1", 0), _FailFirstThenSucceedHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                target_exe = os.path.join(tmp, "Minimal_PDF_Editor.exe")
                with open(target_exe, "wb") as f:
                    f.write(_make_minimal_pe(b"OLD_ENTER"))
                ack_file = os.path.join(tmp, "ack.flag")
                manifest = {
                    "target_exe": target_exe,
                    "download_url": f"http://127.0.0.1:{port}/app.exe",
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
                    win = self._track_widget(updater.AutoUpdateWindow(manifest, auto_close_ms=-1))
                    win.show()
                    self.assertTrue(
                        _process_events_until(
                            lambda: step2_started.is_set() and win.step_rows[1].state == "active",
                            timeout=5.0,
                        )
                    )

                    # Enter during Step 2 must NOT accidentally trigger Cancel
                    self.assertFalse(win.btn_cancel_or_close.isDefault())
                    QApplication.sendEvent(
                        win,
                        QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier),
                    )
                    _get_qapp().processEvents()
                    self.assertFalse(win.worker.is_cancelled())
                    self.assertNotIn("Cancelling", win.lbl_footer_status.text())

                    # Let first download fail (503) -> Update Failed
                    release_step2.set()
                    self.assertTrue(_process_events_until(lambda: win._finished, timeout=10.0))
                    self.assertEqual(win.lbl_header.text(), "Update Failed")
                    self.assertTrue(win.btn_retry.isDefault())
                    self.assertFalse(win.btn_cancel_or_close.isDefault())

                    # Pressing Enter on Update Failed must trigger Retry (NOT Close)
                    QApplication.sendEvent(
                        win,
                        QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier),
                    )
                    self.assertTrue(
                        _process_events_until(
                            lambda: win._finished and "Update Complete" in win.lbl_header.text(),
                            timeout=10.0,
                        )
                    )
                    self.assertEqual(attempts["count"], 2)
                    self.assertTrue(win.isVisible())
                    with open(target_exe, "rb") as f:
                        self.assertEqual(f.read(), new_exe_bytes)
                    win.close()
        finally:
            release_step2.set()
            srv.shutdown()
            srv.server_close()

    def test_auto_update_window_pre_start_window_cancel_escape_and_x_do_not_write_ready_file(self):
        """Regression test (TST-03 deterministic): Escape, window-X, and Cancel during pre-start close cleanly without signaling ready."""
        with tempfile.TemporaryDirectory() as tmp:
            for idx, mode in enumerate(("escape", "close", "cancel_btn")):
                ready_file = os.path.join(tmp, f"ready_{idx}.flag")
                manifest = {
                    "target_exe": os.path.join(tmp, f"app_{idx}.exe"),
                    "download_url": "http://127.0.0.1:9/unused.exe",
                    "ready_file": ready_file,
                    "pids_to_wait": [],
                    "allow_insecure_local": True,
                }
                win = self._track_widget(updater.AutoUpdateWindow(manifest, auto_close_ms=-1))
                # Use a deterministic longer start timer so slow CI machines never race 50ms
                orig_start = win._start_timer.start
                with mock.patch.object(win._start_timer, "start", side_effect=lambda _ms: orig_start(5000)):
                    win.show()
                    _get_qapp().processEvents()
                    self.assertTrue(win._start_timer.isActive())
                    if mode == "escape":
                        QApplication.sendEvent(
                            win, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
                        )
                    elif mode == "close":
                        close_ev = QCloseEvent()
                        QApplication.sendEvent(win, close_ev)
                        self.assertTrue(close_ev.isAccepted())
                    else:
                        win.btn_cancel_or_close.click()
                    _get_qapp().processEvents()
                self.assertFalse(win._start_timer.isActive(), f"Pre-start {mode} left _start_timer active")
                self.assertFalse(win.isVisible(), f"Pre-start {mode} left window visible")
                self.assertFalse(os.path.exists(ready_file), f"Pre-start {mode} still wrote ready_file")
                self.assertIsNone(win.worker)

    def test_auto_update_window_escape_on_focused_child_widget_and_retry_after_step3_failure(self):
        """Regression test: Retry after Step 3 failure resets non-cancellable state, and Escape sent to a focused child widget cancels Step 2 cleanly."""
        send_started = threading.Event()
        release_stream = threading.Event()
        req_count = {"n": 0}
        first_body = _make_minimal_pe(b"S" * 5000)
        first_sha = hashlib.sha256(first_body).hexdigest()

        class _RetryStreamHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                req_count["n"] += 1
                if req_count["n"] == 1:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(first_body)))
                    self.end_headers()
                    self.wfile.write(first_body)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(65536 * 20))
                self.end_headers()
                self.wfile.write(b"MZ" + b"\x00" * 65534)
                self.wfile.flush()
                send_started.set()
                release_stream.wait(timeout=5.0)
                try:
                    self.wfile.write(b"\x00" * 65536)
                    self.wfile.flush()
                except OSError:
                    pass

            def log_message(self, *a):
                pass

        srv = socketserver.TCPServer(("127.0.0.1", 0), _RetryStreamHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                target_exe = os.path.join(tmp, "Minimal_PDF_Editor.exe")
                with open(target_exe, "wb") as f:
                    f.write(_make_minimal_pe(b"OLD_STEP3_RETRY"))
                manifest = {
                    "target_exe": target_exe,
                    "download_url": f"http://127.0.0.1:{port}/app.exe",
                    "asset_name": "Minimal_PDF_Editor.exe",
                    "expected_sha256": first_sha,
                    "current_version": "V2.5.0",
                    "new_version": "V2.6.0",
                    "pids_to_wait": [],
                    "session_dir": tmp,
                    "allow_insecure_local": True,
                    "visual_pause_seconds": 0.0,
                }
                with mock.patch.object(
                    updater,
                    "replace_executable_safely",
                    side_effect=updater.UpdateStepError(2, "Simulated replace failure"),
                ):
                    win = self._track_widget(updater.AutoUpdateWindow(manifest, auto_close_ms=-1))
                    win.show()
                    self.assertTrue(_process_events_until(lambda: win._finished, timeout=10.0))
                    self.assertEqual(win.lbl_header.text(), "Update Failed")
                    self.assertEqual(win.step_rows[2].state, "error")
                    self.assertFalse(win._is_non_cancellable())

                    # Click Retry -> enters Step 2 -> send Escape to focused child widget (btn_cancel_or_close)
                    win.btn_retry.click()
                    self.assertTrue(
                        _process_events_until(
                            lambda: send_started.is_set() and win.step_rows[1].state == "active",
                            timeout=5.0,
                        )
                    )
                    win.btn_cancel_or_close.setFocus()
                    QApplication.sendEvent(
                        win.btn_cancel_or_close,
                        QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier),
                    )

                    # Assert synchronous cancelling state before draining queued worker step_cancelled
                    self.assertTrue(win.isVisible())
                    self.assertEqual(win.lbl_footer_status.text(), "Cancelling update...")
                    self.assertFalse(win.btn_cancel_or_close.isEnabled())
                    # Late queued step_started(1) must not overwrite 'Cancelling update...'
                    win._on_step_started(1, "Downloading...")
                    self.assertEqual(win.lbl_footer_status.text(), "Cancelling update...")

                    release_stream.set()
                    self.assertTrue(_process_events_until(lambda: win._finished, timeout=10.0))
                    self.assertTrue(win.isVisible())
                    self.assertEqual(win.lbl_header.text(), "Update Cancelled")
                    self.assertFalse(win.btn_restore.isHidden())
                    win.close()
        finally:
            release_stream.set()
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
