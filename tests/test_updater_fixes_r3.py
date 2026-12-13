import hashlib
import os
import shutil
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

import _env_isolation
from updater_test_helpers import (
    _LocalTestServer,
    _destroy_widget,
    _get_qapp,
    _make_minimal_pe,
    _process_events_until,
    app_main,
    updater,
)

from PyQt6.QtCore import QSettings
from PyQt6.QtWidgets import QMessageBox


def _kill_proc_safely(proc):
    if proc is None:
        return
    try:
        if proc.poll() is None:
            if sys.platform == "win32" and isinstance(getattr(proc, "pid", None), int):
                taskkill_exe = updater.process_utils._get_windows_taskkill_path()
                if taskkill_exe:
                    subprocess.run(
                        [taskkill_exe, "/PID", str(proc.pid), "/T", "/F"],
                        executable=taskkill_exe,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=5,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except Exception:
                    proc.kill()
                    proc.wait(timeout=2)
    except Exception:
        pass


class TestUpdaterRound3Step4ProcessAndAck(unittest.TestCase):
    def setUp(self):
        _get_qapp()
        self.addCleanup(_env_isolation.reset_isolated_qsettings)

    def test_r3_upd01_step4_timeout_terminates_hung_process_and_allows_rollback_and_retry(self):
        """R3-UPD-01: Step 4 ACK timeout terminates the hung process tree so Restore Previous App & Retry succeed."""
        spawned = []
        self.addCleanup(lambda: [_kill_proc_safely(p) for p in spawned])

        win_cmd = r"C:\Windows\System32\cmd.exe"
        use_real_win_exe = sys.platform == "win32" and os.path.isfile(win_cmd)
        if use_real_win_exe:
            with open(win_cmd, "rb") as f:
                new_pe = f.read()
            old_pe = new_pe
        else:
            old_pe = _make_minimal_pe(b"OLD_GOOD_BINARY")
            new_pe = _make_minimal_pe(b"NEW_HUNG_BINARY" * 50)
        new_sha = hashlib.sha256(new_pe).hexdigest()

        with tempfile.TemporaryDirectory() as tmp, _LocalTestServer({"/app.exe": (200, {}, new_pe)}) as srv:
            target = os.path.join(tmp, "Minimal_PDF_Editor.exe")
            with open(target, "wb") as f:
                f.write(old_pe)
            ack_file = os.path.join(tmp, "restored_ack.flag")

            manifest = {
                "target_exe": target,
                "download_url": f"{srv.base_url}/app.exe",
                "asset_name": "Minimal_PDF_Editor.exe",
                "expected_sha256": new_sha,
                "pids_to_wait": [],
                "session_dir": tmp,
                "ack_file": ack_file,
                "allow_insecure_local": True,
                "visual_pause_seconds": 0.0,
                "restart_ack_timeout_seconds": 0.4,
            }

            def _launch_hung(exe, session_dir=None, ack_file=None, cleanup_dir=None):
                if use_real_win_exe:
                    # Executes directly from target_exe so Windows holds a real image-section lock on target!
                    p = subprocess.Popen(
                        [exe, "/c", "ping -n 30 127.0.0.1 >nul"],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                else:
                    p = subprocess.Popen(
                        [sys.executable, "-c", "import time; time.sleep(30)"],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                spawned.append(p)
                return p

            crit_errors = []
            with mock.patch.object(updater, "launch_updated_app", side_effect=_launch_hung), \
                 mock.patch.object(QMessageBox, "critical", side_effect=lambda *a: crit_errors.append(a)):
                win = updater.AutoUpdateWindow(manifest, auto_close_ms=-1)
                self.addCleanup(_destroy_widget, win)
                win.show()
                self.assertTrue(_process_events_until(lambda: win._finished, timeout=15.0))
                self.assertEqual(win.step_rows[3].state, "error")
                self.assertIn("did not confirm startup", win.step_rows[3].lbl_detail.text())
                self.assertEqual(len(spawned), 1)
                # Hung process must ALREADY have been terminated on Step 4 timeout!
                self.assertIsNotNone(
                    spawned[0].poll(),
                    "Hung Step 4 process was left running after ACK timeout",
                )
                self.assertTrue(os.path.isfile(target + ".old.bak"))

                # 1. 'Retry' must roll back .old.bak -> target_exe without WinError 5 and succeed on retry!
                retry_launches = []

                def _launch_retry_ok(exe, session_dir=None, ack_file=None, cleanup_dir=None):
                    retry_launches.append(exe)
                    with open(ack_file, "w", encoding="utf-8") as af:
                        af.write("restored")
                    p = mock.MagicMock()
                    p.poll.return_value = None
                    return p

                with mock.patch.object(updater, "launch_updated_app", side_effect=_launch_retry_ok):
                    win._retry_update()
                    self.assertEqual(crit_errors, [], f"Retry showed error: {crit_errors}")
                    self.assertTrue(_process_events_until(lambda: win._finished, timeout=15.0))
                self.assertEqual(win.step_rows[3].state, "done")
                self.assertEqual(retry_launches, [target])
                self.assertFalse(os.path.exists(target + ".old.bak"))
                win.close()

            # 2. Separate timeout run -> 'Restore Previous App' must roll back target_exe without WinError 5!
            target2 = os.path.join(tmp, "Minimal_PDF_Editor_Restore.exe")
            with open(target2, "wb") as f:
                f.write(old_pe)
            ack_file2 = os.path.join(tmp, "restored_ack2.flag")
            manifest2 = dict(manifest, target_exe=target2, ack_file=ack_file2)
            with mock.patch.object(updater, "launch_updated_app", side_effect=_launch_hung), \
                 mock.patch.object(QMessageBox, "critical", side_effect=lambda *a: crit_errors.append(a)):
                win2 = updater.AutoUpdateWindow(manifest2, auto_close_ms=-1)
                self.addCleanup(_destroy_widget, win2)
                win2.show()
                self.assertTrue(_process_events_until(lambda: win2._finished, timeout=15.0))
                self.assertEqual(win2.step_rows[3].state, "error")
                self.assertEqual(len(spawned), 2)
                self.assertIsNotNone(spawned[1].poll())
                self.assertTrue(os.path.isfile(target2 + ".old.bak"))

                restored_launches = []
                with mock.patch.object(
                    updater,
                    "launch_updated_app",
                    side_effect=lambda exe, **kw: restored_launches.append((exe, kw)),
                ):
                    win2._restore_previous_app()

                self.assertEqual(crit_errors, [], f"Restore Previous App showed error: {crit_errors}")
                self.assertEqual(len(restored_launches), 1)
                self.assertEqual(restored_launches[0][0], target2)
                self.assertFalse(os.path.exists(target2 + ".old.bak"))
                with open(target2, "rb") as tf:
                    self.assertEqual(tf.read(), old_pe)
                win2.close()

    def test_r3_upd01_step4_success_detaches_job_without_killing_launched_process(self):
        """R3-UPD-01: Closing the Step 4 Windows Job Object on healthy launch must NOT kill the launched process."""
        spawned = []
        self.addCleanup(lambda: [_kill_proc_safely(p) for p in spawned])

        old_pe = _make_minimal_pe(b"OLD_OK")
        new_pe = _make_minimal_pe(b"NEW_OK" * 50)
        new_sha = hashlib.sha256(new_pe).hexdigest()

        created_jobs = []
        orig_create_job = updater._create_windows_job_for_process

        def _spy_create_job(proc):
            handle = orig_create_job(proc)
            created_jobs.append(handle)
            return handle

        with tempfile.TemporaryDirectory() as tmp, _LocalTestServer({"/app.exe": (200, {}, new_pe)}) as srv:
            target = os.path.join(tmp, "Minimal_PDF_Editor.exe")
            with open(target, "wb") as f:
                f.write(old_pe)
            ack_file = os.path.join(tmp, "restored_ack.flag")

            manifest = {
                "target_exe": target,
                "download_url": f"{srv.base_url}/app.exe",
                "asset_name": "Minimal_PDF_Editor.exe",
                "expected_sha256": new_sha,
                "pids_to_wait": [],
                "session_dir": tmp,
                "ack_file": ack_file,
                "allow_insecure_local": True,
                "visual_pause_seconds": 0.0,
                "restart_ack_timeout_seconds": 5.0,
            }

            def _launch_healthy(exe, session_dir=None, ack_file=None, cleanup_dir=None):
                p = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(20)"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0,
                )
                spawned.append(p)
                with open(ack_file, "w", encoding="utf-8") as af:
                    af.write("restored")
                return p

            with mock.patch.object(updater, "launch_updated_app", side_effect=_launch_healthy), \
                 mock.patch.object(updater, "_create_windows_job_for_process", side_effect=_spy_create_job):
                win = updater.AutoUpdateWindow(manifest, auto_close_ms=-1)
                self.addCleanup(_destroy_widget, win)
                win.show()
                self.assertTrue(_process_events_until(lambda: win._finished, timeout=10.0))
                self.assertEqual(win.step_rows[3].state, "done")
                self.assertFalse(os.path.exists(target + ".old.bak"))
                self.assertEqual(len(spawned), 1)
                if sys.platform == "win32":
                    self.assertTrue(
                        created_jobs and created_jobs[0],
                        "Expected a real Windows Job Object handle to be attached in Step 4",
                    )
                # Wait briefly after _close_windows_job() ran to confirm launched process stays alive!
                time.sleep(0.25)
                self.assertIsNone(
                    spawned[0].poll(),
                    "Closing Step 4 job handle unexpectedly killed the newly launched healthy process!",
                )
                win.close()

    def test_r3_xmod01_clean_exit_zero_without_ack_fails_step4_and_keeps_backup(self):
        """R3-XMOD-01: Exiting cleanly with rc=0 without ever writing ack_file must fail Step 4 and keep .old.bak."""
        old_pe = _make_minimal_pe(b"OLD_VER")
        new_pe = _make_minimal_pe(b"STUB_EXIT_ZERO" * 50)
        new_sha = hashlib.sha256(new_pe).hexdigest()

        with tempfile.TemporaryDirectory() as tmp, _LocalTestServer({"/app.exe": (200, {}, new_pe)}) as srv:
            target = os.path.join(tmp, "Minimal_PDF_Editor.exe")
            with open(target, "wb") as f:
                f.write(old_pe)
            ack_file = os.path.join(tmp, "restored_ack.flag")

            manifest = {
                "target_exe": target,
                "download_url": f"{srv.base_url}/app.exe",
                "asset_name": "Minimal_PDF_Editor.exe",
                "expected_sha256": new_sha,
                "pids_to_wait": [],
                "session_dir": tmp,
                "ack_file": ack_file,
                "allow_insecure_local": True,
                "visual_pause_seconds": 0.0,
                "restart_ack_timeout_seconds": 2.0,
            }

            def _launch_exit_zero(exe, **kw):
                p = mock.MagicMock()
                p.poll.return_value = 0
                return p

            with mock.patch.object(updater, "launch_updated_app", side_effect=_launch_exit_zero):
                win = updater.AutoUpdateWindow(manifest, auto_close_ms=-1)
                self.addCleanup(_destroy_widget, win)
                win.show()
                self.assertTrue(_process_events_until(lambda: win._finished, timeout=10.0))
                self.assertEqual(win.step_rows[3].state, "error")
                self.assertIn("exited before confirming startup", win.step_rows[3].lbl_detail.text())
                self.assertTrue(os.path.isfile(target + ".old.bak"))
                with open(target + ".old.bak", "rb") as bf:
                    self.assertEqual(bf.read(), old_pe)
                win.close()

    def test_r3_xmod01_post_loop_checks_crash_after_launched_and_final_slice_restored(self):
        """R3-XMOD-01: Post-loop checks catch non-zero crash after 'launched' and final-slice 'restored' ACK."""
        old_pe = _make_minimal_pe(b"OLD_BACKUP")
        new_pe = _make_minimal_pe(b"NEW_EXE" * 50)
        new_sha = hashlib.sha256(new_pe).hexdigest()

        with tempfile.TemporaryDirectory() as tmp, _LocalTestServer({"/app.exe": (200, {}, new_pe)}) as srv:
            # Subcase A: writes 'launched', alive during loop, crashes with rc=2 on post-loop poll
            target_a = os.path.join(tmp, "AppCrashFinal.exe")
            with open(target_a, "wb") as f:
                f.write(old_pe)
            ack_a = os.path.join(tmp, "ack_a.flag")
            manifest_a = {
                "target_exe": target_a,
                "download_url": f"{srv.base_url}/app.exe",
                "asset_name": "AppCrashFinal.exe",
                "expected_sha256": new_sha,
                "pids_to_wait": [],
                "session_dir": tmp,
                "ack_file": ack_a,
                "allow_insecure_local": True,
                "visual_pause_seconds": 0.0,
                "restart_ack_timeout_seconds": 0.05,
            }

            def _launch_crash_post_loop(exe, session_dir=None, ack_file=None, cleanup_dir=None):
                with open(ack_file, "w", encoding="utf-8") as af:
                    af.write("launched")
                p = mock.MagicMock()
                calls = {"n": 0}

                def _poll():
                    calls["n"] += 1
                    # First poll (inside loop) sees None; post-loop poll sees exit code 2
                    return None if calls["n"] == 1 else 2

                p.poll.side_effect = _poll
                return p

            with mock.patch.object(updater, "launch_updated_app", side_effect=_launch_crash_post_loop):
                win_a = updater.AutoUpdateWindow(manifest_a, auto_close_ms=-1)
                self.addCleanup(_destroy_widget, win_a)
                win_a.show()
                self.assertTrue(_process_events_until(lambda: win_a._finished, timeout=10.0))
                self.assertEqual(win_a.step_rows[3].state, "error")
                self.assertIn("code 2", win_a.step_rows[3].lbl_detail.text())
                self.assertTrue(os.path.isfile(target_a + ".old.bak"))
                win_a.close()

            # Subcase B: writes 'launched', then updates ack_file to 'restored' right during final sleep
            target_b = os.path.join(tmp, "AppFinalSlice.exe")
            with open(target_b, "wb") as f:
                f.write(old_pe)
            ack_b = os.path.join(tmp, "ack_b.flag")
            manifest_b = {
                "target_exe": target_b,
                "download_url": f"{srv.base_url}/app.exe",
                "asset_name": "AppFinalSlice.exe",
                "expected_sha256": new_sha,
                "pids_to_wait": [],
                "session_dir": tmp,
                "ack_file": ack_b,
                "allow_insecure_local": True,
                "visual_pause_seconds": 0.0,
                "restart_ack_timeout_seconds": 0.05,
            }

            def _launch_final_slice_restored(exe, session_dir=None, ack_file=None, cleanup_dir=None):
                with open(ack_file, "w", encoding="utf-8") as af:
                    af.write("launched")
                p = mock.MagicMock()

                def _poll_and_update():
                    # Simulate app finishing session restore right as loop sleeps past deadline
                    with open(ack_file, "w", encoding="utf-8") as af:
                        af.write("restored")
                    return None

                p.poll.side_effect = _poll_and_update
                return p

            with mock.patch.object(updater, "launch_updated_app", side_effect=_launch_final_slice_restored):
                win_b = updater.AutoUpdateWindow(manifest_b, auto_close_ms=-1)
                self.addCleanup(_destroy_widget, win_b)
                win_b.show()
                self.assertTrue(_process_events_until(lambda: win_b._finished, timeout=10.0))
                self.assertEqual(win_b.step_rows[3].state, "done")
                self.assertIn("previous content and editing state", win_b.step_rows[3].lbl_detail.text())
                self.assertFalse(os.path.exists(target_b + ".old.bak"))
                win_b.close()


class TestUpdaterRound3AckRetryAndPathValidation(unittest.TestCase):
    def test_r3_upd02_write_update_ack_retries_transient_permission_error_and_cleans_tmp(self):
        """R3-UPD-02: _write_update_ack retries transient WinError 5/PermissionError and cleans orphaned .tmp."""
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"TEMP": tmp, "TMP": tmp, "TMPDIR": tmp}):
                run_dir = os.path.join(updater.get_updater_base_dir(), "run_ack_retry")
                os.makedirs(run_dir, exist_ok=True)
                ack_path = os.path.join(run_dir, "restored_ack.flag")
                tmp_path = ack_path + ".tmp"

                app_main._write_update_ack(ack_path, "launched")
                with open(ack_path, "r", encoding="utf-8") as f:
                    self.assertEqual(f.read(), "launched")

                # 1. Transient PermissionError x3 then succeed
                orig_replace = os.replace
                attempts = {"n": 0}

                def _flaky_replace(src, dst):
                    attempts["n"] += 1
                    if attempts["n"] <= 3:
                        raise PermissionError(13, "Sharing violation")
                    return orig_replace(src, dst)

                with mock.patch("os.replace", side_effect=_flaky_replace):
                    app_main._write_update_ack(ack_path, "restored", max_wait_seconds=1.0)

                self.assertEqual(attempts["n"], 4)
                with open(ack_path, "r", encoding="utf-8") as f:
                    self.assertEqual(f.read(), "restored")
                self.assertFalse(os.path.exists(tmp_path))

                # 2. Persistent PermissionError cleans up orphaned .tmp file
                with mock.patch("os.replace", side_effect=PermissionError(13, "Locked")):
                    app_main._write_update_ack(ack_path, "failed", max_wait_seconds=0.06)
                self.assertFalse(os.path.exists(tmp_path))
                with open(ack_path, "r", encoding="utf-8") as f:
                    self.assertEqual(f.read(), "restored")

                # 3. Live concurrent polling reader thread: zero lost writes!
                stop_ev = threading.Event()

                def _poller():
                    while not stop_ev.is_set():
                        try:
                            with open(ack_path, "r", encoding="utf-8") as rf:
                                rf.read()
                        except OSError:
                            pass

                t = threading.Thread(target=_poller, daemon=True)
                t.start()
                try:
                    for i in range(40):
                        expected = f"restored_{i}"
                        app_main._write_update_ack(ack_path, expected, max_wait_seconds=1.0)
                        with open(ack_path, "r", encoding="utf-8") as f:
                            self.assertEqual(f.read(), expected)
                finally:
                    stop_ev.set()
                    t.join(timeout=2.0)

    def test_r3_upd03_safe_path_validators_reject_dotdot_control_chars_and_symlink_escape(self):
        """R3-UPD-03: is_safe_updater_run_dir, is_safe_update_session_dir, and is_safe_update_ack_path block .. and symlink/.. escapes."""
        with tempfile.TemporaryDirectory() as tmp:
            temp_root = os.path.join(tmp, "t")
            local_root = os.path.join(tmp, "l")
            outside_sub = os.path.join(tmp, "victim", "sub")
            os.makedirs(temp_root)
            os.makedirs(local_root)
            os.makedirs(outside_sub)

            with mock.patch.dict(
                os.environ,
                {
                    "TEMP": temp_root,
                    "TMP": temp_root,
                    "TMPDIR": temp_root,
                    "LOCALAPPDATA": local_root,
                    "XDG_DATA_HOME": local_root,
                },
            ):
                run_base = updater.get_updater_base_dir()
                sess_base = updater.get_update_sessions_base_dir()
                run_dir = os.path.join(run_base, "run_valid_1")
                sess_dir = os.path.join(sess_base, "session_valid_1")
                os.makedirs(run_dir)
                os.makedirs(sess_dir)

                # Legitimate paths remain accepted (including trailing separator and non-existent ack/.tmp)
                self.assertTrue(updater.is_safe_updater_run_dir(run_dir))
                self.assertTrue(updater.is_safe_updater_run_dir(run_dir + os.sep))
                self.assertTrue(updater.is_safe_update_session_dir(sess_dir))
                self.assertTrue(updater.is_safe_update_ack_path(os.path.join(run_dir, "restored_ack.flag")))
                self.assertTrue(updater.is_safe_update_ack_path(os.path.join(run_dir, "restored_ack.flag.tmp")))

                # Parent traversal '..' segments MUST be rejected even when lexically normalizing inside base
                bad_run_paths = [
                    os.path.join(run_dir, "sub", ".."),
                    os.path.join(run_base, "run_other", "..", "run_valid_1"),
                    run_dir + "\n",
                    run_dir + "\r",
                    run_dir + "\t",
                    run_dir + "\x7f",
                ]
                for p in bad_run_paths:
                    self.assertFalse(updater.is_safe_updater_run_dir(p), f"Should reject run dir: {p!r}")

                bad_sess_paths = [
                    os.path.join(sess_dir, "sub", ".."),
                    os.path.join(sess_base, "session_other", "..", "session_valid_1"),
                    sess_dir + "\r\n",
                ]
                for p in bad_sess_paths:
                    self.assertFalse(updater.is_safe_update_session_dir(p), f"Should reject session dir: {p!r}")

                bad_ack_paths = [
                    os.path.join(run_dir, "sub", "..", "restored_ack.flag"),
                    os.path.join(run_base, "run_other", "..", "run_valid_1", "restored_ack.flag"),
                    os.path.join(run_dir, "restored_ack.flag\n"),
                    os.path.join(run_dir, "restored_ack\t.flag"),
                ]
                for p in bad_ack_paths:
                    self.assertFalse(updater.is_safe_update_ack_path(p), f"Should reject ack path: {p!r}")

                # Real symlink escape test (runs natively on Linux/macOS and on Windows when symlinks permitted)
                sym_run = os.path.join(run_dir, "sym_escape")
                sym_sess = os.path.join(sess_dir, "sym_escape")
                try:
                    os.symlink(outside_sub, sym_run, target_is_directory=True)
                    os.symlink(outside_sub, sym_sess, target_is_directory=True)
                except (OSError, NotImplementedError):
                    pass
                else:
                    self.assertFalse(updater.is_safe_update_ack_path(os.path.join(sym_run, "..", "pwn.txt")))
                    self.assertFalse(updater.is_safe_updater_run_dir(os.path.join(sym_run, "..")))
                    self.assertFalse(updater.is_safe_update_session_dir(os.path.join(sym_sess, "..")))

                # Also verify raw_real != abs_real divergence check rejects mismatched realpath directly
                orig_realpath = os.path.realpath
                victim_file = os.path.join(tmp, "victim", "pwn.txt")

                def _divergent_realpath(p):
                    if p == os.path.join(run_dir, "tricky.flag"):
                        return victim_file
                    return orig_realpath(p)

                with mock.patch("os.path.realpath", side_effect=_divergent_realpath):
                    self.assertFalse(updater.is_safe_update_ack_path(os.path.join(run_dir, "tricky.flag")))


class TestUpdaterRound4SecurityAndAckHardening(unittest.TestCase):
    def setUp(self):
        _get_qapp()
        self.addCleanup(_env_isolation.reset_isolated_qsettings)

    def test_r4_upd01_terminate_process_tree_uses_system32_taskkill_and_no_bare_fallback(self):
        """R4-UPD-01: _terminate_process_tree uses verified absolute System32\\taskkill.exe with zero bare fallback."""
        from updater import process_utils

        with tempfile.TemporaryDirectory() as tmp:
            fake_sys32 = os.path.join(tmp, "System32")
            os.makedirs(fake_sys32)
            fake_taskkill = os.path.join(fake_sys32, "taskkill.exe")
            with open(fake_taskkill, "wb") as f:
                f.write(b"MZ")

            # 1. Valid SystemRoot -> invokes absolute System32\taskkill.exe (with explicit executable=)
            fake_proc = mock.MagicMock()
            fake_proc.pid = 42424
            fake_proc.poll.return_value = None
            with mock.patch.object(process_utils.sys, "platform", "win32"), \
                 mock.patch.dict(os.environ, {"SystemRoot": tmp}), \
                 mock.patch.object(process_utils.subprocess, "run") as mock_run:
                process_utils._terminate_process_tree(fake_proc, job_handle=None)

            mock_run.assert_called_once()
            called_cmd = mock_run.call_args[0][0]
            self.assertEqual(called_cmd, [fake_taskkill, "/PID", "42424", "/T", "/F"])
            self.assertTrue(os.path.isabs(called_cmd[0]))
            self.assertNotEqual(called_cmd[0].lower(), "taskkill")
            self.assertEqual(mock_run.call_args[1].get("executable"), fake_taskkill)
            fake_proc.terminate.assert_called_once()

            # 2. Missing System32\taskkill.exe -> NEVER falls back to bare "taskkill" even if planted in CWD
            empty_sysroot = os.path.join(tmp, "empty_win")
            os.makedirs(empty_sysroot)
            planted_dir = os.path.join(tmp, "downloads_cwd")
            os.makedirs(planted_dir)
            with open(os.path.join(planted_dir, "taskkill.exe"), "wb") as f:
                f.write(b"MZ_PLANTED")

            fake_proc2 = mock.MagicMock()
            fake_proc2.pid = 51515
            fake_proc2.poll.return_value = None
            old_cwd = os.getcwd()
            try:
                os.chdir(planted_dir)
                with mock.patch.object(process_utils.sys, "platform", "win32"), \
                     mock.patch.dict(os.environ, {"SystemRoot": empty_sysroot}), \
                     mock.patch.object(process_utils.subprocess, "run") as mock_run2:
                    process_utils._terminate_process_tree(fake_proc2, job_handle=None)
            finally:
                os.chdir(old_cwd)

            mock_run2.assert_not_called()
            fake_proc2.terminate.assert_called_once()

            # 3. Relative SystemRoot is ignored (never resolves relative .\System32\taskkill.exe)
            rel_sys32 = os.path.join(planted_dir, "System32")
            os.makedirs(rel_sys32)
            with open(os.path.join(rel_sys32, "taskkill.exe"), "wb") as f:
                f.write(b"MZ_REL_PLANTED")
            old_cwd = os.getcwd()
            try:
                os.chdir(planted_dir)
                with mock.patch.object(process_utils.sys, "platform", "win32"), \
                     mock.patch.dict(os.environ, {"SystemRoot": "."}):
                    resolved = process_utils._get_windows_taskkill_path()
            finally:
                os.chdir(old_cwd)
            if resolved is not None:
                self.assertEqual(
                    os.path.normcase(resolved),
                    os.path.normcase(r"C:\Windows\System32\taskkill.exe"),
                )
            self.assertNotEqual(
                os.path.normcase(resolved or ""),
                os.path.normcase(os.path.join(rel_sys32, "taskkill.exe")),
            )

            # 4. Real Windows runtime checks: (a) Job termination skips taskkill; (b) job_handle=None runs System32\taskkill.exe, NOT CWD decoy
            if sys.platform == "win32":
                spawned = []
                self.addCleanup(lambda: [_kill_proc_safely(p) for p in spawned])
                real_proc = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(20)"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                spawned.append(real_proc)
                job = process_utils._create_windows_job_for_process(real_proc)
                self.assertIsNotNone(job)
                try:
                    with mock.patch.object(process_utils.subprocess, "run") as mock_run3:
                        process_utils._terminate_process_tree(real_proc, job_handle=job)
                    self.assertIsNotNone(real_proc.poll())
                    mock_run3.assert_not_called()
                finally:
                    process_utils._close_windows_job(job)

                # Plant a benign decoy taskkill.exe (copy of hostname.exe) in CWD and verify System32\taskkill.exe kills real_proc2
                hostname_exe = r"C:\Windows\System32\hostname.exe"
                if os.path.isfile(hostname_exe) and os.path.isfile(r"C:\Windows\System32\taskkill.exe"):
                    decoy_dir = os.path.join(tmp, "decoy_cwd")
                    os.makedirs(decoy_dir)
                    shutil.copy2(hostname_exe, os.path.join(decoy_dir, "taskkill.exe"))
                    real_proc2 = subprocess.Popen(
                        [sys.executable, "-c", "import time; time.sleep(20)"],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                    spawned.append(real_proc2)
                    old_cwd2 = os.getcwd()
                    try:
                        os.chdir(decoy_dir)
                        with mock.patch.object(real_proc2, "terminate") as spy_term:
                            process_utils._terminate_process_tree(real_proc2, job_handle=None)
                        self.assertIsNotNone(
                            real_proc2.poll(),
                            "Expected System32\\taskkill.exe (not CWD decoy) to terminate real_proc2",
                        )
                        spy_term.assert_not_called()
                    finally:
                        os.chdir(old_cwd2)

    def test_r4_upd02_step4_rejects_corrupt_and_invalid_utf8_ack_and_terminates_proc(self):
        """R4-UPD-02: Corrupt ASCII or invalid UTF-8 ack_file must not confirm launch and must terminate hung proc + keep .old.bak."""
        old_pe = _make_minimal_pe(b"OLD_GOOD_R4")
        new_pe = _make_minimal_pe(b"NEW_EXE_R4" * 50)
        new_sha = hashlib.sha256(new_pe).hexdigest()

        with tempfile.TemporaryDirectory() as tmp, _LocalTestServer({"/app.exe": (200, {}, new_pe)}) as srv:
            # Subcases A & B: unrecognized UTF-8 ('corrupt') and invalid UTF-8 (b'\xff\xfe')
            for label, bad_bytes in (("corrupt_ascii", b"corrupt"), ("invalid_utf8", b"\xff\xfe")):
                target = os.path.join(tmp, f"App_{label}.exe")
                with open(target, "wb") as f:
                    f.write(old_pe)
                ack_file = os.path.join(tmp, f"ack_{label}.flag")
                manifest = {
                    "target_exe": target,
                    "download_url": f"{srv.base_url}/app.exe",
                    "asset_name": os.path.basename(target),
                    "expected_sha256": new_sha,
                    "pids_to_wait": [],
                    "session_dir": tmp,
                    "ack_file": ack_file,
                    "allow_insecure_local": True,
                    "visual_pause_seconds": 0.0,
                    "restart_ack_timeout_seconds": 0.35,
                }

                terminated = []
                fake_proc = mock.MagicMock()
                fake_proc.pid = 77777
                fake_proc.poll.return_value = None

                def _launch_corrupt(exe, session_dir=None, ack_file=None, cleanup_dir=None, _b=bad_bytes, _p=fake_proc):
                    with open(ack_file, "wb") as af:
                        af.write(_b)
                    return _p

                with mock.patch.object(updater, "launch_updated_app", side_effect=_launch_corrupt), \
                     mock.patch.object(updater, "_create_windows_job_for_process", return_value=None), \
                     mock.patch.object(
                         updater,
                         "_terminate_process_tree",
                         side_effect=lambda p, job_handle=None: terminated.append(p),
                     ):
                    win = updater.AutoUpdateWindow(manifest, auto_close_ms=-1)
                    self.addCleanup(_destroy_widget, win)
                    win.show()
                    self.assertTrue(_process_events_until(lambda: win._finished, timeout=10.0), label)
                    self.assertEqual(win.step_rows[3].state, "error", label)
                    self.assertIn("did not confirm startup", win.step_rows[3].lbl_detail.text(), label)
                    self.assertEqual(terminated, [fake_proc], f"Hung proc not terminated for {label}")
                    self.assertTrue(os.path.isfile(target + ".old.bak"), f".old.bak deleted for {label}")
                    with open(target + ".old.bak", "rb") as bf:
                        self.assertEqual(bf.read(), old_pe)
                    win.close()

            # Subcase C: transient corrupt bytes overwritten by valid 'restored' before deadline succeeds cleanly
            target_c = os.path.join(tmp, "App_recover.exe")
            with open(target_c, "wb") as f:
                f.write(old_pe)
            ack_c = os.path.join(tmp, "ack_recover.flag")
            manifest_c = {
                "target_exe": target_c,
                "download_url": f"{srv.base_url}/app.exe",
                "asset_name": "App_recover.exe",
                "expected_sha256": new_sha,
                "pids_to_wait": [],
                "session_dir": tmp,
                "ack_file": ack_c,
                "allow_insecure_local": True,
                "visual_pause_seconds": 0.0,
                "restart_ack_timeout_seconds": 2.0,
            }

            fake_proc_c = mock.MagicMock()
            fake_proc_c.pid = 88888
            poll_count = {"n": 0}

            def _poll_recover():
                poll_count["n"] += 1
                if poll_count["n"] == 2:
                    with open(ack_c, "w", encoding="utf-8") as af:
                        af.write("restored")
                return None

            fake_proc_c.poll.side_effect = _poll_recover

            def _launch_recover(exe, session_dir=None, ack_file=None, cleanup_dir=None):
                with open(ack_file, "wb") as af:
                    af.write(b"\xffcorrupt")
                return fake_proc_c

            with mock.patch.object(updater, "launch_updated_app", side_effect=_launch_recover), \
                 mock.patch.object(updater, "_create_windows_job_for_process", return_value=None):
                win_c = updater.AutoUpdateWindow(manifest_c, auto_close_ms=-1)
                self.addCleanup(_destroy_widget, win_c)
                win_c.show()
                self.assertTrue(_process_events_until(lambda: win_c._finished, timeout=10.0))
                self.assertEqual(win_c.step_rows[3].state, "done")
                self.assertIn("previous content and editing state", win_c.step_rows[3].lbl_detail.text())
                self.assertFalse(os.path.exists(target_c + ".old.bak"))
                win_c.close()

    def test_r5_upd01_taskkill_path_rejects_unc_device_traversal_ads_and_reparse(self):
        """R5-UPD-01: _get_windows_taskkill_path rejects UNC, device, traversal, ADS, and symlink/junction paths."""
        import posixpath
        from updater import process_utils

        expected_fallback = os.path.join(os.path.normpath(r"C:\Windows"), "System32", "taskkill.exe")

        # 1. Untrusted SystemRoot variants must never be probed via isfile and must fall back to C:\Windows
        bad_roots = [
            r"\\attacker.invalid\share", "//attacker.invalid/share",
            r"\\?\UNC\attacker.invalid\share", r"\\?\C:\Windows", r"\\.\C:\Windows",
            r"\??\C:\Windows", r"C:\Windows\..\Users\Public", r"C:\Windows:evil",
            "C:\\Win\ndows", r"C:Windows",
        ]
        if os.name == "nt":
            bad_roots.append(r"\Windows")

        for bad_root in bad_roots:
            probed = []
            with mock.patch.object(process_utils.sys, "platform", "win32"), \
                 mock.patch.dict(os.environ, {"SystemRoot": bad_root}), \
                 mock.patch.object(process_utils, "_is_reparse_or_link", return_value=False), \
                 mock.patch.object(process_utils.os.path, "isfile", side_effect=lambda p, _pr=probed: (_pr.append(p) or True)):
                resolved = process_utils._get_windows_taskkill_path()
            self.assertEqual(resolved, expected_fallback, f"Failed fallback for {bad_root!r}")
            self.assertEqual(probed, [expected_fallback], f"Unexpectedly probed {probed!r} for {bad_root!r}")

        # 2. Reparse/symlink rejection on each component (sys_root, System32, taskkill.exe)
        with tempfile.TemporaryDirectory() as tmp:
            real_root = os.path.join(tmp, "real_win")
            real_s32 = os.path.join(real_root, "System32")
            os.makedirs(real_s32)
            real_tk = os.path.join(real_s32, "taskkill.exe")
            with open(real_tk, "wb") as f:
                f.write(b"MZ")

            for flagged_path in (real_root, real_s32, real_tk):
                flagged_norm = os.path.normcase(os.path.normpath(flagged_path))
                fake_proc = mock.MagicMock(pid=61616)
                fake_proc.poll.return_value = None
                with mock.patch.object(process_utils.sys, "platform", "win32"), \
                     mock.patch.dict(os.environ, {"SystemRoot": real_root}), \
                     mock.patch.object(
                         process_utils, "_is_reparse_or_link",
                         side_effect=lambda p, _f=flagged_norm: os.path.normcase(os.path.normpath(p)) == _f,
                     ), \
                     mock.patch.object(process_utils.subprocess, "run") as mock_run:
                    self.assertIsNone(process_utils._get_windows_taskkill_path(), flagged_path)
                    process_utils._terminate_process_tree(fake_proc, job_handle=None)
                mock_run.assert_not_called()

            # 3. Real OS filesystem checks: real System32 resolution, traversal, and junction/symlink rejection
            if sys.platform == "win32":
                if os.path.isfile(r"C:\Windows\System32\taskkill.exe"):
                    real_res = process_utils._get_windows_taskkill_path()
                    self.assertIsNotNone(real_res)
                    self.assertTrue(os.path.isfile(real_res))
                    with mock.patch.dict(os.environ, {"SystemRoot": r"C:\Windows   "}):
                        self.assertEqual(
                            os.path.normcase(process_utils._get_windows_taskkill_path() or ""),
                            os.path.normcase(r"C:\Windows\System32\taskkill.exe"),
                        )
                if real_root.upper().startswith("C:\\"):
                    trav_root = os.path.join(r"C:\Windows\..", os.path.relpath(real_root, "C:\\"))
                    with mock.patch.dict(os.environ, {"SystemRoot": trav_root}):
                        self.assertNotEqual(
                            os.path.normcase(process_utils._get_windows_taskkill_path() or ""),
                            os.path.normcase(real_tk),
                        )
                junc_root = os.path.join(tmp, "junc_win")
                parent_s32 = os.path.join(tmp, "parent_s32")
                os.makedirs(parent_s32)
                junc_s32 = os.path.join(parent_s32, "System32")
                try:
                    subprocess.run(["cmd", "/c", "mklink", "/J", junc_root, real_root], check=True, stdout=subprocess.DEVNULL)
                    subprocess.run(["cmd", "/c", "mklink", "/J", junc_s32, real_s32], check=True, stdout=subprocess.DEVNULL)
                    for candidate_root in (junc_root, junc_root + os.sep, parent_s32):
                        with mock.patch.dict(os.environ, {"SystemRoot": candidate_root}):
                            self.assertIsNone(process_utils._get_windows_taskkill_path(), candidate_root)
                finally:
                    for j in (junc_root, junc_s32):
                        if os.path.lexists(j):
                            os.rmdir(j)
            else:
                link_root = os.path.join(tmp, "link_win")
                os.symlink(real_root, link_root)
                for candidate_root in (link_root, link_root + "/"):
                    with mock.patch.object(process_utils.sys, "platform", "win32"), \
                         mock.patch.dict(os.environ, {"SystemRoot": candidate_root}):
                        self.assertIsNone(process_utils._get_windows_taskkill_path(), candidate_root)

        # 4. Simulated POSIX CI compatibility (os.name="posix", sys.platform="win32")
        with mock.patch.object(process_utils.sys, "platform", "win32"), \
             mock.patch.object(process_utils.os, "name", "posix"), \
             mock.patch.object(process_utils.os.path, "isabs", side_effect=posixpath.isabs), \
             mock.patch.object(process_utils.os.path, "normpath", side_effect=posixpath.normpath), \
             mock.patch.object(process_utils.os.path, "join", side_effect=posixpath.join), \
             mock.patch.object(process_utils, "_is_reparse_or_link", return_value=False), \
             mock.patch.object(process_utils.os.path, "isfile", return_value=True):
            with mock.patch.dict(os.environ, {"SystemRoot": "/tmp/fake_win"}):
                self.assertEqual(process_utils._get_windows_taskkill_path(), "/tmp/fake_win/System32/taskkill.exe")
            for posix_bad in ("//attacker/share", r"\\attacker\share", "/tmp/fake:ads", "/tmp/../etc"):
                with mock.patch.dict(os.environ, {"SystemRoot": posix_bad}):
                    self.assertEqual(
                        process_utils._get_windows_taskkill_path(),
                        posixpath.join(r"C:\Windows", "System32", "taskkill.exe"),
                    )


if __name__ == "__main__":
    unittest.main()
