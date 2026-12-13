import hashlib
import http.client
import http.server
import json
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
    _create_sample_pdf_bytes,
    _env_isolation,
    _get_qapp,
    _make_minimal_pe,
    _process_events_until,
    app_main,
    updater,
)


class TestAuditSecurityAndReliabilityRegressions(unittest.TestCase):
    """Regression suite for audit findings UPD-01..UPD-18 and TST-04."""

    def setUp(self):
        _get_qapp()
        _env_isolation.reset_isolated_qsettings()
        self.addCleanup(_env_isolation.reset_isolated_qsettings)

    def _track_widget(self, widget):
        self.addCleanup(_env_isolation.destroy_qt_widget, widget)
        return widget

    def test_upd01_transient_rollback_failure_never_deletes_backup_on_retry(self):
        """UPD-01: If rollback os.replace(backup, target) fails on iter 1, iter 2 must NOT delete backup_exe."""
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "Minimal_PDF_Editor.exe")
            staged = os.path.join(tmp, ".staged.tmp")
            backup = target + ".old.bak"
            old_pe = _make_minimal_pe(b"ORIGINAL_EXECUTABLE_MUST_SURVIVE")
            new_pe = _make_minimal_pe(b"NEW_EXECUTABLE_LOCKED")
            with open(target, "wb") as f:
                f.write(old_pe)
            with open(staged, "wb") as f:
                f.write(new_pe)

            real_replace = os.replace
            rollback_attempts = {"n": 0}

            def flaky_replace(src, dst):
                if src == staged:
                    raise PermissionError("AV lock on staged")
                if src == backup and dst == target:
                    rollback_attempts["n"] += 1
                    if rollback_attempts["n"] == 1:
                        raise PermissionError("Transient AV lock on backup during first rollback")
                return real_replace(src, dst)

            with mock.patch("os.replace", side_effect=flaky_replace):
                with self.assertRaises(updater.UpdateStepError):
                    updater.replace_executable_safely(target, staged, max_wait_seconds=0.4)

            # Original binary MUST still exist intact at target!
            self.assertTrue(os.path.exists(target), "Original target_exe was permanently lost!")
            with open(target, "rb") as f:
                self.assertEqual(f.read(), old_pe)

    def test_upd01_cross_directory_copy_failure_raises_step_error_and_cleans_up(self):
        """UPD-01: Cross-directory staging failure cleans partial temp copy and raises UpdateStepError(2)."""
        with tempfile.TemporaryDirectory() as src_dir, tempfile.TemporaryDirectory() as dst_dir:
            target = os.path.join(dst_dir, "Minimal_PDF_Editor.exe")
            staged = os.path.join(src_dir, "dl.exe")
            with open(target, "wb") as f:
                f.write(_make_minimal_pe(b"OLD"))
            with open(staged, "wb") as f:
                f.write(_make_minimal_pe(b"NEW"))

            def partial_copy(s, d):
                with open(d, "wb") as out:
                    out.write(b"partial")
                raise OSError("Disk full")

            with mock.patch.object(updater.shutil, "copy2", side_effect=partial_copy):
                with self.assertRaises(updater.UpdateStepError) as ctx:
                    updater.replace_executable_safely(target, staged)
                self.assertEqual(ctx.exception.step_index, 2)
            self.assertFalse(os.path.exists(os.path.join(dst_dir, ".Minimal_PDF_Editor.exe.staged.tmp")))

    def test_upd02_safe_path_validators_reject_traversal_outside_and_links(self):
        """UPD-02: Shared path validators accept direct run_/session_ children and reject outside/traversal/links."""
        with tempfile.TemporaryDirectory() as tmp:
            temp_root = os.path.join(tmp, "t")
            local_root = os.path.join(tmp, "l")
            os.makedirs(temp_root)
            os.makedirs(local_root)
            with mock.patch.dict(
                os.environ,
                {"TEMP": temp_root, "TMP": temp_root, "TMPDIR": temp_root, "LOCALAPPDATA": local_root, "XDG_DATA_HOME": local_root},
            ):
                upd_base = updater.get_updater_base_dir()
                sess_base = updater.get_update_sessions_base_dir()
                valid_run = os.path.join(upd_base, "run_123_abc")
                valid_sess = os.path.join(sess_base, "session_123_abc")
                valid_ack = os.path.join(valid_run, "restored_ack.flag")
                os.makedirs(valid_run)
                os.makedirs(valid_sess)

                self.assertTrue(updater.is_safe_updater_run_dir(valid_run))
                self.assertTrue(updater.is_safe_update_session_dir(valid_sess))
                self.assertTrue(updater.is_safe_update_ack_path(valid_ack))

                # Reject outside dirs, base dirs themselves, wrong prefix, nested subdirs, traversal
                self.assertFalse(updater.is_safe_updater_run_dir(tmp))
                self.assertFalse(updater.is_safe_updater_run_dir(upd_base))
                self.assertFalse(updater.is_safe_updater_run_dir(os.path.join(upd_base, "other_dir")))
                self.assertFalse(updater.is_safe_updater_run_dir(os.path.join(valid_run, "nested")))
                self.assertFalse(updater.is_safe_updater_run_dir(os.path.join(upd_base, "run_1", "..", "..")))
                self.assertFalse(updater.is_safe_update_session_dir(tmp))
                self.assertFalse(updater.is_safe_update_session_dir(sess_base))
                self.assertFalse(updater.is_safe_update_session_dir(os.path.join(sess_base, "other")))
                self.assertFalse(updater.is_safe_update_ack_path(os.path.join(tmp, "ack.flag")))
                self.assertFalse(updater.is_safe_update_ack_path(os.path.join(valid_run, "..", "evil.flag")))

                # Symlink / junction check
                with mock.patch.object(updater.os.path, "islink", return_value=True):
                    self.assertFalse(updater.is_safe_updater_run_dir(valid_run))
                    self.assertFalse(updater.is_safe_update_session_dir(valid_sess))
                    self.assertFalse(updater.is_safe_update_ack_path(valid_ack))

    def test_upd04_step4_failure_keeps_backup_and_restore_rolls_back_previous_binary(self):
        """UPD-04: If Step 4 crashes (rc!=0), backup is retained and Restore Previous App rolls target_exe back before launching."""
        old_exe_bytes = _make_minimal_pe(b"GOOD_OLD_V25_BINARY")
        new_exe_bytes = _make_minimal_pe(b"BROKEN_NEW_V26_BINARY" * 200)
        new_sha = hashlib.sha256(new_exe_bytes).hexdigest()

        with tempfile.TemporaryDirectory() as tmp, _LocalTestServer(
            {"/Minimal_PDF_Editor.exe": (200, {}, new_exe_bytes)}
        ) as srv:
            target_exe = os.path.join(tmp, "Minimal_PDF_Editor.exe")
            with open(target_exe, "wb") as f:
                f.write(old_exe_bytes)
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
                "restart_ack_timeout_seconds": 3.0,
            }

            launch_calls = []

            def crashing_launch(exe, session_dir=None, ack_file=None, cleanup_dir=None):
                with open(exe, "rb") as f:
                    launch_calls.append(f.read())
                p = mock.MagicMock()
                p.poll.return_value = 1 if len(launch_calls) == 1 else None
                return p

            with mock.patch.object(updater, "launch_updated_app", side_effect=crashing_launch):
                win = self._track_widget(updater.AutoUpdateWindow(manifest, auto_close_ms=-1))
                win.show()
                self.assertTrue(_process_events_until(lambda: win._finished, timeout=10.0))
                self.assertEqual(win.step_rows[2].state, "done")
                self.assertEqual(win.step_rows[3].state, "error")
                # Backup must still exist after Step 4 failure!
                self.assertTrue(os.path.exists(target_exe + ".old.bak"))
                self.assertEqual(launch_calls[0], new_exe_bytes)

                # Clicking Restore Previous App must roll back target_exe to old_exe_bytes BEFORE relaunching!
                win.btn_restore.click()
                _get_qapp().processEvents()
                self.assertEqual(len(launch_calls), 2)
                self.assertEqual(launch_calls[1], old_exe_bytes)
                with open(target_exe, "rb") as f:
                    self.assertEqual(f.read(), old_exe_bytes)
                win.close()

    def test_upd05_restore_session_fails_when_restore_state_fails(self):
        """UPD-05: restore_editor_session must return False if items_state_json is malformed or restore_state fails."""
        with tempfile.TemporaryDirectory() as tmp:
            pdf_bytes = _create_sample_pdf_bytes()
            pdf_hash = hashlib.sha256(pdf_bytes).hexdigest()
            pdfs_dir = os.path.join(tmp, "pdfs")
            os.makedirs(pdfs_dir)
            with open(os.path.join(pdfs_dir, f"{pdf_hash}.pdf"), "wb") as f:
                f.write(pdf_bytes)

            # Case 1: Malformed items_state_json
            with open(os.path.join(tmp, "session.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "schema_version": 1,
                        "has_document": True,
                        "original_pdf_hash": pdf_hash,
                        "items_state_json": "{not valid json",
                    },
                    f,
                )
            ed = self._track_widget(app_main.PDFEditor(skip_first_run=True))
            self.assertFalse(updater.restore_editor_session(ed, tmp))

            # Case 2: editor.restore_state returns False
            with open(os.path.join(tmp, "session.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "schema_version": 1,
                        "has_document": True,
                        "original_pdf_hash": pdf_hash,
                        "items_state_json": '{"items": []}',
                    },
                    f,
                )
            with mock.patch.object(ed, "restore_state", return_value=False):
                self.assertFalse(updater.restore_editor_session(ed, tmp))
            ed.close()

    def test_upd06_missing_sha256_rejected_in_download_and_disables_dialog_button(self):
        """UPD-06: Missing SHA-256 checksum is refused by download_file_with_progress and disables UpdateCheckDialog Update button."""
        fake_exe = _make_minimal_pe(b"NO_HASH_EXE")
        with tempfile.TemporaryDirectory() as tmp, _LocalTestServer(
            {
                "/app.exe": (200, {}, fake_exe),
                "/latest_no_digest": (
                    200,
                    {},
                    json.dumps(
                        {
                            "tag_name": "V2.7.0",
                            "html_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/tag/V2.7.0",
                            "assets": [
                                {
                                    "name": "Minimal_PDF_Editor.exe",
                                    "browser_download_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V2.7.0/Minimal_PDF_Editor.exe",
                                    "size": len(fake_exe),
                                }
                            ],
                        }
                    ).encode("utf-8"),
                ),
            }
        ) as srv:
            dest = os.path.join(tmp, "dl.exe")
            with self.assertRaisesRegex(updater.UpdateStepError, "SHA-256 checksum is missing"):
                updater.download_file_with_progress(
                    f"{srv.base_url}/app.exe",
                    dest,
                    expected_sha256=None,
                    allow_insecure_local=True,
                )
            self.assertFalse(os.path.exists(dest))

            dlg = self._track_widget(
                updater.UpdateCheckDialog(
                    None,
                    current_version="V2.6.0",
                    build_number=71,
                    platform_system="Windows",
                    is_frozen=True,
                    api_url=f"{srv.base_url}/latest_no_digest",
                    allow_insecure_local=True,
                )
            )
            self.assertTrue(_process_events_until(lambda: dlg.release_info is not None))
            self.assertFalse(dlg.btn_update.isHidden())
            self.assertFalse(dlg.btn_update.isEnabled())
            self.assertIn("SHA-256", dlg.lbl_hint.text())
            dlg.close()

    def test_upd07_manifest_validation_ignores_allow_insecure_local_when_frozen_and_rejects_bad_manifests(self):
        """UPD-07: Frozen mode ignores allow_insecure_local; non-dict and unsafe-path manifests are rejected."""
        with self.assertRaises(ValueError):
            updater.validate_updater_manifest(["not", "a", "dict"])
        with self.assertRaises(ValueError):
            updater.validate_updater_manifest({"target_exe": "C:\\app.txt", "download_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V2.6.0/Minimal_PDF_Editor.exe"})

        with mock.patch.object(sys, "frozen", True, create=True):
            # In frozen mode, allow_insecure_local=True MUST be ignored so http://127.0.0.1 is rejected!
            with self.assertRaises(ValueError):
                updater.validate_updater_manifest(
                    {
                        "target_exe": r"C:\Apps\Minimal_PDF_Editor.exe",
                        "download_url": "http://127.0.0.1:8080/Minimal_PDF_Editor.exe",
                        "allow_insecure_local": True,
                    }
                )
            # In frozen mode, updater_dir outside MinimalPDFEditor_Updater must be rejected!
            with self.assertRaises(ValueError):
                updater.validate_updater_manifest(
                    {
                        "target_exe": r"C:\Apps\Minimal_PDF_Editor.exe",
                        "download_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V2.6.0/Minimal_PDF_Editor.exe",
                        "updater_dir": r"C:\Users\victim\Documents",
                    }
                )

    def test_upd08_session_pdf_hash_traversal_corrupt_blob_and_missing_history_blob(self):
        """UPD-08: Path traversal and SHA-256 mismatch in pdf_hash are rejected; missing history blobs never insert pdf_bytes=None."""
        with tempfile.TemporaryDirectory() as tmp:
            # Place a valid PDF OUTSIDE pdfs/ to prove traversal cannot read it
            outside_pdf = os.path.join(tmp, "secret.pdf")
            with open(outside_pdf, "wb") as f:
                f.write(_create_sample_pdf_bytes())

            sess_dir = os.path.join(tmp, "sess")
            pdfs_dir = os.path.join(sess_dir, "pdfs")
            os.makedirs(pdfs_dir)

            # 1. Path traversal in original_pdf_hash
            with open(os.path.join(sess_dir, "session.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "schema_version": 1,
                        "has_document": True,
                        "original_pdf_hash": "../../secret",
                        "items_state_json": '{"items": []}',
                    },
                    f,
                )
            ed = self._track_widget(app_main.PDFEditor(skip_first_run=True))
            self.assertFalse(updater.restore_editor_session(ed, sess_dir))

            # 2. Corrupted PDF blob (digest mismatch)
            good_pdf = _create_sample_pdf_bytes()
            good_hash = hashlib.sha256(good_pdf).hexdigest()
            with open(os.path.join(pdfs_dir, f"{good_hash}.pdf"), "wb") as f:
                f.write(b"CORRUPTED_BYTES")
            with open(os.path.join(sess_dir, "session.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "schema_version": 1,
                        "has_document": True,
                        "original_pdf_hash": good_hash,
                        "items_state_json": '{"items": []}',
                    },
                    f,
                )
            self.assertFalse(updater.restore_editor_session(ed, sess_dir))

            # 3. Missing history blob is dropped instead of leaving pdf_bytes=None
            with open(os.path.join(pdfs_dir, f"{good_hash}.pdf"), "wb") as f:
                f.write(good_pdf)
            missing_hash = "f" * 64
            with open(os.path.join(sess_dir, "session.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "schema_version": 1,
                        "has_document": True,
                        "original_pdf_hash": good_hash,
                        "items_state_json": '{"items": []}',
                        "undo_stack": [
                            {"items_json": '{"items": []}', "pdf_hash": good_hash},
                            {"items_json": '{"items": []}', "pdf_hash": missing_hash},
                        ],
                    },
                    f,
                )
            self.assertTrue(updater.restore_editor_session(ed, sess_dir))
            self.assertEqual(len(ed.undo_stack), 1)
            self.assertIsNotNone(ed.undo_stack[0]["pdf_bytes"])
            ed.close()

    @unittest.skipUnless(sys.platform == "win32", "Windows GetProcessTimes API test")
    def test_upd09_pid_reuse_detected_via_creation_time(self):
        """UPD-09: Recycled PID with different creation timestamp is treated as exited rather than stalling."""
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            real_ct = updater.get_process_creation_time(proc.pid)
            self.assertIsNotNone(real_ct, "get_process_creation_time() must return a valid FILETIME on Windows")
            # Matching identity keeps waiting (process is still the original one)
            matching_identity = [{"pid": proc.pid, "create_time": real_ct, "image_path": None}]
            self.assertFalse(updater.wait_for_pids_to_exit(matching_identity, timeout_seconds=0.15, poll_interval=0.05))
            # Stale creation timestamp (recycled PID) is immediately treated as exited
            stale_identity = [{"pid": proc.pid, "create_time": real_ct - 1000, "image_path": None}]
            ok = updater.wait_for_pids_to_exit(stale_identity, timeout_seconds=1.0, poll_interval=0.05)
            self.assertTrue(ok)
        finally:
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=5)

    def test_upd09_tracked_process_alive_cross_platform_mocked(self):
        """TST-05: Cross-platform unit test for _is_tracked_process_still_alive creation-time & image-path checks."""
        entry = {"pid": 4321, "create_time": 100000, "image_path": r"C:\Apps\Minimal_PDF_Editor.exe"}
        with mock.patch("updater.process_utils.sys.platform", "win32"), \
             mock.patch.object(updater, "is_process_alive", return_value=True), \
             mock.patch.object(updater, "get_process_creation_time", return_value=100000), \
             mock.patch.object(updater, "get_process_image_path", return_value=r"C:\Apps\Minimal_PDF_Editor.exe"):
            self.assertTrue(updater._is_tracked_process_still_alive(entry))

        with mock.patch("updater.process_utils.sys.platform", "win32"), \
             mock.patch.object(updater, "is_process_alive", return_value=True), \
             mock.patch.object(updater, "get_process_creation_time", return_value=999999):
            self.assertFalse(updater._is_tracked_process_still_alive(entry))

        with mock.patch("updater.process_utils.sys.platform", "win32"), \
             mock.patch.object(updater, "is_process_alive", return_value=True), \
             mock.patch.object(updater, "get_process_creation_time", return_value=None):
            self.assertFalse(updater._is_tracked_process_still_alive(entry))

        with mock.patch("updater.process_utils.sys.platform", "win32"), \
             mock.patch.object(updater, "is_process_alive", return_value=True), \
             mock.patch.object(updater, "get_process_creation_time", return_value=100000), \
             mock.patch.object(updater, "get_process_image_path", return_value=r"C:\Windows\notepad.exe"):
            self.assertFalse(updater._is_tracked_process_still_alive(entry))

    def test_upd10_cleanup_stale_update_sessions(self):
        """UPD-10: cleanup_stale_update_sessions removes old session_* dirs and preserves fresh/unrelated ones."""
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"LOCALAPPDATA": tmp, "XDG_DATA_HOME": tmp}):
                sess_base = updater.get_update_sessions_base_dir()
                old_sess = os.path.join(sess_base, "session_old_1")
                new_sess = os.path.join(sess_base, "session_new_2")
                other_dir = os.path.join(sess_base, "keep_me")
                os.makedirs(old_sess)
                os.makedirs(new_sess)
                os.makedirs(other_dir)
                old_time = time.time() - 90000
                os.utime(old_sess, (old_time, old_time))

                updater.cleanup_stale_update_sessions(max_age_seconds=3600.0)
                self.assertFalse(os.path.exists(old_sess))
                self.assertTrue(os.path.exists(new_sess))
                self.assertTrue(os.path.exists(other_dir))

    def test_upd12_step4_ack_polling_retries_on_transient_oserror(self):
        """UPD-12: Transient PermissionError reading ack_file retries until readable instead of breaking."""
        new_exe_bytes = _make_minimal_pe(b"ACK_RETRY_TEST" * 200)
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

            real_open = open
            ack_reads = {"n": 0}

            def flaky_open(file, mode="r", *args, **kwargs):
                if file == ack_file and "r" in mode:
                    ack_reads["n"] += 1
                    if ack_reads["n"] == 1:
                        raise PermissionError("Transient AV lock on ack_file")
                return real_open(file, mode, *args, **kwargs)

            with mock.patch.object(updater, "launch_updated_app", side_effect=fake_launch), mock.patch(
                "builtins.open", side_effect=flaky_open
            ):
                win = self._track_widget(updater.AutoUpdateWindow(manifest, auto_close_ms=-1))
                win.show()
                self.assertTrue(_process_events_until(lambda: win._finished, timeout=10.0))
                self.assertGreaterEqual(ack_reads["n"], 2)
                self.assertIn("previous content and editing state", win.step_rows[3].lbl_detail.text())
                win.close()

    def test_upd13_streaming_download_enforces_size_cap_before_exhausting_disk(self):
        """UPD-13: Streaming response larger than expected_size/max_bytes aborts immediately."""
        oversized = _make_minimal_pe(b"Z" * 150_000)

        class _NoLenOversizedHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(oversized)
            def log_message(self, *a):
                pass

        srv = socketserver.TCPServer(("127.0.0.1", 0), _NoLenOversizedHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                dest = os.path.join(tmp, "capped.exe")
                with self.assertRaisesRegex(updater.UpdateStepError, "exceeded allowed size limit"):
                    updater.download_file_with_progress(
                        f"http://127.0.0.1:{port}/big.exe",
                        dest,
                        expected_size=65536,
                        expected_sha256="a" * 64,
                        allow_insecure_local=True,
                    )
                self.assertFalse(os.path.exists(dest))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_upd14_capture_session_memoizes_identical_pdf_bytes_hashing(self):
        """UPD-14: Identical original_pdf_bytes across undo_stack entries is hashed only once."""
        with tempfile.TemporaryDirectory() as tmp:
            pdf_path = os.path.join(tmp, "memo.pdf")
            with open(pdf_path, "wb") as f:
                f.write(_create_sample_pdf_bytes())
            ed = self._track_widget(app_main.PDFEditor(skip_first_run=True))
            ed.open_pdf_file(pdf_path)
            for _ in range(10):
                ed.save_to_history()

            real_sha256 = hashlib.sha256
            hash_calls = {"n": 0}

            def counting_sha256(*args, **kwargs):
                hash_calls["n"] += 1
                return real_sha256(*args, **kwargs)

            with mock.patch.object(updater.hashlib, "sha256", side_effect=counting_sha256):
                updater.capture_editor_session(ed, os.path.join(tmp, "sess"))
            self.assertEqual(hash_calls["n"], 1)
            ed.close()

    def test_upd17_dialog_does_not_claim_up_to_date_on_unparseable_tag(self):
        """UPD-17: UpdateCheckDialog shows Version Comparison Unavailable (not Up to Date) on non-SemVer tag."""
        payload = json.dumps(
            {
                "tag_name": "Windows-Release",
                "html_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/tag/Windows-Release",
                "assets": [],
            }
        ).encode("utf-8")
        with _LocalTestServer({"/unparseable": (200, {}, payload)}) as srv:
            dlg = self._track_widget(
                updater.UpdateCheckDialog(
                    None,
                    current_version="V2.6.0",
                    build_number=71,
                    platform_system="Windows",
                    is_frozen=True,
                    api_url=f"{srv.base_url}/unparseable",
                    allow_insecure_local=True,
                )
            )
            self.assertTrue(_process_events_until(lambda: dlg.release_info is not None))
            self.assertNotIn("Up to Date", dlg.lbl_status_title.text())
            self.assertIn("Unavailable", dlg.lbl_status_title.text())
            dlg.close()

    def test_upd18_full_pe_header_validation_rejects_mz_text_dll_and_wrong_arch(self):
        """UPD-18: validate_windows_pe_executable rejects bare MZ text, DLLs, and unsupported machine types."""
        with tempfile.TemporaryDirectory() as tmp:
            cases = [
                ("bare_mz.exe", b"MZ_NOT_A_REAL_PE_BINARY" * 10),
                ("truncated.exe", b"MZ" + b"\x00" * 30),
                ("is_dll.exe", _make_minimal_pe(b"DLL", machine=0x8664, characteristics=0x2002)),
                ("arm64.exe", _make_minimal_pe(b"ARM", machine=0xAA64, characteristics=0x0022)),
            ]
            for name, content in cases:
                p = os.path.join(tmp, name)
                with open(p, "wb") as f:
                    f.write(content)
                ok, _ = updater.validate_windows_pe_executable(p)
                self.assertFalse(ok, f"Expected {name} to fail full PE validation")

            valid_p = os.path.join(tmp, "valid_x64.exe")
            with open(valid_p, "wb") as f:
                f.write(_make_minimal_pe(b"VALID"))
            ok, reason = updater.validate_windows_pe_executable(valid_p)
            self.assertTrue(ok, f"Valid PE rejected: {reason}")


if __name__ == "__main__":
    unittest.main()
