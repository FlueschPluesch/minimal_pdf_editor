import hashlib
import json
import os
import socket
import stat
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
    _create_sample_pdf_bytes,
    _destroy_widget,
    _get_qapp,
    _make_minimal_pe,
    _process_events_until,
    app_main,
    updater,
)

import pymupdf as fitz
from PyQt6.QtCore import QSettings
from PyQt6.QtWidgets import QApplication, QMessageBox


def _make_encrypted_pdf_bytes(password: str = "secret123", text: str = "Confidential Page") -> bytes:
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((72, 72), text, fontsize=14)
    enc = doc.tobytes(
        encryption=fitz.PDF_ENCRYPT_AES_256,
        user_pw=password,
        owner_pw=password,
    )
    doc.close()
    return enc


def _make_release_info(url: str = "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V2.7.0/Minimal_PDF_Editor.exe"):
    return updater.ReleaseInfo(
        tag_name="V2.7.0",
        release_name="V2.7.0",
        html_url="https://github.com/FlueschPluesch/minimal_pdf_editor/releases/tag/V2.7.0",
        body="Fixes",
        published_at="",
        windows_asset_name="Minimal_PDF_Editor.exe",
        windows_download_url=url,
        windows_asset_size=1024,
        windows_asset_sha256="a" * 64,
        is_update_available=True,
        comparison=1,
    )


class TestUpdaterDownloadAndUrlSecurity(unittest.TestCase):
    def setUp(self):
        _get_qapp()
        self.addCleanup(_env_isolation.reset_isolated_qsettings)

    def test_upd01_download_survives_midstream_stall_and_cancels_promptly(self):
        """UPD-01: Download survives >2s mid-stream stall without SocketIO timeout error, and cancels promptly."""
        payload = _make_minimal_pe(b"S" * 80000)
        sha = hashlib.sha256(payload).hexdigest()

        # 1. Mid-stream 1.1s pause with timeout=5.0 (exceeds 0.5s select slice, well below 5s timeout)
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.settimeout(5.0)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        def _serve_stalled():
            conn = None
            try:
                conn, _ = srv.accept()
                conn.recv(4096)
                hdr = f"HTTP/1.1 200 OK\r\nContent-Length: {len(payload)}\r\n\r\n".encode()
                conn.sendall(hdr + payload[:8192])
                time.sleep(1.1)
                conn.sendall(payload[8192:])
            except OSError:
                pass
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except OSError:
                        pass

        t = threading.Thread(target=_serve_stalled, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                dest = os.path.join(tmp, "stalled.exe")
                res = updater.download_file_with_progress(
                    f"http://127.0.0.1:{port}/Minimal_PDF_Editor.exe",
                    dest,
                    expected_size=len(payload),
                    expected_sha256=sha,
                    allow_insecure_local=True,
                    timeout=5,
                )
                self.assertEqual(res["bytes"], len(payload))
                self.assertTrue(res["sha256_verified"])
                with open(dest, "rb") as f:
                    self.assertEqual(f.read(), payload)
        finally:
            try:
                srv.close()
            except OSError:
                pass
            t.join(timeout=3.0)

        # 2. Stalled stream cancels promptly (< 2s) when cancel_check flips True
        srv2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv2.settimeout(5.0)
        srv2.bind(("127.0.0.1", 0))
        srv2.listen(1)
        port2 = srv2.getsockname()[1]
        stop_srv2 = threading.Event()

        def _serve_forever_stall():
            conn = None
            try:
                conn, _ = srv2.accept()
                conn.recv(4096)
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 200000\r\n\r\n" + b"MZ" + b"\x00" * 510)
                stop_srv2.wait(timeout=5.0)
            except OSError:
                pass
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except OSError:
                        pass

        t2 = threading.Thread(target=_serve_forever_stall, daemon=True)
        t2.start()
        cancelled = threading.Event()
        timer = threading.Timer(0.25, cancelled.set)
        timer.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                dest2 = os.path.join(tmp, "cancel_stall.exe")
                t0 = time.monotonic()
                with self.assertRaises(updater.UpdateCancelledError):
                    updater.download_file_with_progress(
                        f"http://127.0.0.1:{port2}/Minimal_PDF_Editor.exe",
                        dest2,
                        expected_sha256=sha,
                        cancel_check=cancelled.is_set,
                        allow_insecure_local=True,
                        timeout=10,
                    )
                self.assertLess(time.monotonic() - t0, 2.0)
                self.assertFalse(os.path.exists(dest2))
        finally:
            timer.cancel()
            stop_srv2.set()
            try:
                srv2.close()
            except OSError:
                pass
            t2.join(timeout=3.0)

        # 3. Single-packet HTTP/1.1 keep-alive finishes immediately (doesn't wait for timeout)
        srv3 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv3.settimeout(5.0)
        srv3.bind(("127.0.0.1", 0))
        srv3.listen(1)
        port3 = srv3.getsockname()[1]
        small_pe = _make_minimal_pe(b"KEEPALIVE")
        small_sha = hashlib.sha256(small_pe).hexdigest()
        stop_srv3 = threading.Event()

        def _serve_keepalive():
            conn = None
            try:
                conn, _ = srv3.accept()
                conn.recv(4096)
                conn.sendall(
                    f"HTTP/1.1 200 OK\r\nContent-Length: {len(small_pe)}\r\n\r\n".encode() + small_pe
                )
                stop_srv3.wait(timeout=3.0)
            except OSError:
                pass
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except OSError:
                        pass

        t3 = threading.Thread(target=_serve_keepalive, daemon=True)
        t3.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                dest3 = os.path.join(tmp, "keepalive.exe")
                t0 = time.monotonic()
                res3 = updater.download_file_with_progress(
                    f"http://127.0.0.1:{port3}/Minimal_PDF_Editor.exe",
                    dest3,
                    expected_size=len(small_pe),
                    expected_sha256=small_sha,
                    allow_insecure_local=True,
                    timeout=5,
                )
                self.assertLess(time.monotonic() - t0, 1.5)
                self.assertEqual(res3["bytes"], len(small_pe))
        finally:
            stop_srv3.set()
            try:
                srv3.close()
            except OSError:
                pass
            t3.join(timeout=3.0)

    def test_upd02_url_allowlist_hardening_and_cdn_redirect_scope(self):
        """UPD-02: Block userinfo, backslashes, encoded .., non-443/invalid ports, and CDN hosts on initial URLs."""
        blocked_urls = [
            r"https://evil.com\@github.com/FlueschPluesch/minimal_pdf_editor",
            "https://user:pass@github.com/FlueschPluesch/minimal_pdf_editor",
            "https://github.com:abc/FlueschPluesch/minimal_pdf_editor",
            "https://github.com:4444/FlueschPluesch/minimal_pdf_editor",
            "https://github.com/FlueschPluesch/minimal_pdf_editor/%2e%2e/%2e%2e/evil/repo",
            "https://github.com/FlueschPluesch/minimal_pdf_editor/..%2f..%2fevil/repo",
            "https://github.com/FlueschPluesch/minimal_pdf_editor/%252e%252e/%252e%252e/evil/repo",
            r"https://github.com/FlueschPluesch/minimal_pdf_editor/..\..\evil/repo",
            "https://objects.githubusercontent.com/github-production-release-asset/evil.exe",
            "https://release-assets.githubusercontent.com/arbitrary/evil.exe",
            "https://github-releases.githubusercontent.com/arbitrary/evil.exe",
        ]
        for bad in blocked_urls:
            self.assertFalse(updater.is_safe_github_url(bad), f"Expected blocked: {bad}")

        # CDN hosts ARE allowed strictly when allow_cdn_hosts=True (redirect hops)
        self.assertTrue(
            updater.is_safe_github_url(
                "https://objects.githubusercontent.com/github-production-release-asset/foo.exe",
                allow_cdn_hosts=True,
            )
        )
        # Explicit :443 on repo host is allowed
        self.assertTrue(
            updater.is_safe_github_url("https://github.com:443/FlueschPluesch/minimal_pdf_editor/releases")
        )

        # validate_updater_manifest rejects CDN host as initial download_url
        with self.assertRaises(ValueError):
            updater.validate_updater_manifest(
                {
                    "target_exe": r"C:\Apps\Minimal_PDF_Editor.exe",
                    "download_url": "https://objects.githubusercontent.com/attacker/evil.exe",
                },
                strict_paths=False,
            )

        # open_url_in_browser falls back to GITHUB_REPO_URL for bypass attempts & CDN URLs
        opened = []
        with mock.patch("PyQt6.QtGui.QDesktopServices.openUrl", side_effect=lambda q: (opened.append(q.toString()), True)[1]):
            updater.open_url_in_browser(r"https://evil.com\@github.com/FlueschPluesch/minimal_pdf_editor")
            updater.open_url_in_browser("https://github.com/FlueschPluesch/minimal_pdf_editor/%2e%2e/%2e%2e/evil/repo")
            updater.open_url_in_browser("https://objects.githubusercontent.com/attacker/phish.html")
        self.assertEqual(opened, [updater.GITHUB_REPO_URL] * 3)

    def test_upd09_companion_sha256_bom_handling(self):
        """UPD-09: UTF-8 BOM in companion .sha256 checksum files is parsed cleanly."""
        digest = "e" * 64
        bom_bytes = f"\ufeff{digest}  Minimal_PDF_Editor.exe\r\n".encode("utf-8")
        self.assertEqual(
            updater._parse_sha256_text(bom_bytes.decode("utf-8"), asset_name="Minimal_PDF_Editor.exe"),
            digest,
        )
        with _LocalTestServer({"/Minimal_PDF_Editor.exe.sha256": (200, {}, bom_bytes)}) as srv:
            got = updater._fetch_companion_sha256(
                f"{srv.base_url}/Minimal_PDF_Editor.exe.sha256",
                "Minimal_PDF_Editor.exe",
                allow_insecure_local=True,
            )
            self.assertEqual(got, digest)

    def test_upd11_select_windows_exe_allows_x86_64_and_rejects_x86(self):
        """UPD-11: x86_64 / x86-64 fallback assets are accepted while 32-bit x86/arm64/uninst are rejected."""
        base = "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V2.7.0"
        for ok_name in ("Minimal_PDF_Editor-x86_64.exe", "Minimal_PDF_Editor_win_x86-64.exe"):
            chosen = updater.select_windows_exe_asset(
                [{"name": ok_name, "browser_download_url": f"{base}/{ok_name}", "size": 5000}]
            )
            self.assertIsNotNone(chosen, f"Expected {ok_name} to be selected")
            self.assertEqual(chosen["name"], ok_name)

        for bad_name in (
            "Minimal_PDF_Editor-x86.exe",
            "Minimal_PDF_Editor-arm64.exe",
            "Minimal_PDF_Editor-32bit.exe",
            "Minimal_PDF_Editor-uninst.exe",
        ):
            chosen = updater.select_windows_exe_asset(
                [{"name": bad_name, "browser_download_url": f"{base}/{bad_name}", "size": 5000}]
            )
            self.assertIsNone(chosen, f"Expected {bad_name} to be rejected")


class TestUpdaterManifestLauncherAndRollback(unittest.TestCase):
    def setUp(self):
        _get_qapp()
        self.addCleanup(_env_isolation.reset_isolated_qsettings)

    def test_upd04_retry_aborts_instead_of_overwriting_old_bak_on_lock(self):
        """UPD-04: Persistent lock on pre-retry rollback aborts retry and preserves .old.bak intact."""
        old_pe = _make_minimal_pe(b"GOOD_ORIGINAL_V25")
        bad_pe = _make_minimal_pe(b"BROKEN_CRASH_V26" * 50)
        bad_sha = hashlib.sha256(bad_pe).hexdigest()

        with tempfile.TemporaryDirectory() as tmp, _LocalTestServer({"/app.exe": (200, {}, bad_pe)}) as srv:
            target = os.path.join(tmp, "Minimal_PDF_Editor.exe")
            with open(target, "wb") as f:
                f.write(old_pe)
            manifest = {
                "target_exe": target,
                "download_url": f"{srv.base_url}/app.exe",
                "asset_name": "Minimal_PDF_Editor.exe",
                "expected_sha256": bad_sha,
                "pids_to_wait": [],
                "session_dir": tmp,
                "ack_file": os.path.join(tmp, "ack.flag"),
                "allow_insecure_local": True,
                "visual_pause_seconds": 0.0,
                "restart_ack_timeout_seconds": 2.0,
            }

            def _crash_launch(exe, **kw):
                p = mock.MagicMock()
                p.poll.return_value = 1
                return p

            with mock.patch.object(updater, "launch_updated_app", side_effect=_crash_launch):
                win = updater.AutoUpdateWindow(manifest, auto_close_ms=-1)
                self.addCleanup(_destroy_widget, win)
                win.show()
                self.assertTrue(_process_events_until(lambda: win._finished, timeout=10.0))
                self.assertTrue(win._step3_replaced)
                with open(target + ".old.bak", "rb") as f:
                    self.assertEqual(f.read(), old_pe)

                with mock.patch("updater.auto_update_window._replace_with_retry", side_effect=PermissionError("Locked")), \
                     mock.patch.object(QMessageBox, "critical") as mock_crit:
                    win._retry_update()
                    mock_crit.assert_called_once()
                    self.assertIn("Retry Aborted", mock_crit.call_args[0][1])

                # Original .old.bak must remain untouched!
                with open(target + ".old.bak", "rb") as f:
                    self.assertEqual(f.read(), old_pe)

    def test_upd05_manifest_target_exe_and_run_updater_mode_validation(self):
        """UPD-05: Reject UNC, relative, traversal, and dir target_exe; validate manifest_path in run_updater_mode."""
        good_url = "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V2.7.0/Minimal_PDF_Editor.exe"
        with tempfile.TemporaryDirectory() as tmp:
            dir_exe = os.path.join(tmp, "folder.exe")
            os.makedirs(dir_exe)
            for bad_target in (
                r"\\evil.example.com\share\Minimal_PDF_Editor.exe",
                "//evil.example.com/share/Minimal_PDF_Editor.exe",
                "Minimal_PDF_Editor.exe",
                r"sub\Minimal_PDF_Editor.exe",
                r"C:relative.exe",
                r"C:\Apps\..\Evil\Minimal_PDF_Editor.exe",
                dir_exe,
            ):
                with self.assertRaises(ValueError, msg=f"Should reject target_exe={bad_target!r}"):
                    updater.validate_updater_manifest(
                        {"target_exe": bad_target, "download_url": good_url},
                        strict_paths=False,
                    )

            # Trailing whitespace is stripped cleanly
            sanitized = updater.validate_updater_manifest(
                {"target_exe": f"  {os.path.join(tmp, 'app.exe')}  ", "download_url": good_url},
                strict_paths=False,
            )
            self.assertEqual(sanitized["target_exe"], os.path.join(tmp, "app.exe"))

            # run_updater_mode rejects missing, symlink, oversized, and frozen-outside-run-dir manifests
            with mock.patch.object(QMessageBox, "critical") as mock_crit:
                self.assertEqual(updater.run_updater_mode(os.path.join(tmp, "missing.json")), 1)
                self.assertTrue(mock_crit.called)

                big_manifest = os.path.join(tmp, "big.json")
                with open(big_manifest, "w", encoding="utf-8") as f:
                    f.write(" " * (1024 * 1024 + 64))
                self.assertEqual(updater.run_updater_mode(big_manifest), 1)

                small_manifest = os.path.join(tmp, "manifest.json")
                with open(small_manifest, "w", encoding="utf-8") as f:
                    json.dump({"target_exe": os.path.join(tmp, "app.exe"), "download_url": good_url}, f)

                with mock.patch.object(updater, "_is_reparse_or_link", return_value=True):
                    self.assertEqual(updater.run_updater_mode(small_manifest), 1)

                with mock.patch.object(sys, "frozen", True, create=True):
                    self.assertEqual(updater.run_updater_mode(small_manifest), 1)

                # Valid manifest invokes AutoUpdateWindow and app.exec() without redundant setStyle() on Fusion
                mock_win = mock.MagicMock()
                with mock.patch("updater.auto_update_window.AutoUpdateWindow", return_value=mock_win) as mock_cls, \
                     mock.patch.object(QApplication.instance(), "setStyle") as mock_set_style, \
                     mock.patch.object(QApplication.instance(), "exec", return_value=0):
                    rc = updater.run_updater_mode(small_manifest)
                    self.assertEqual(rc, 0)
                    mock_cls.assert_called_once()
                    mock_win.show.assert_called_once()
                    mock_set_style.assert_not_called()

                # When current app style is non-Fusion (e.g. Windows11 fresh process), Fusion IS applied once
                fake_win_style = mock.MagicMock()
                fake_win_style.objectName.return_value = "windows11"
                del fake_win_style.baseStyle
                fake_fusion = mock.MagicMock()
                with mock.patch.object(QApplication.instance(), "style", return_value=fake_win_style), \
                     mock.patch("updater.auto_update_window.QStyleFactory.create", return_value=fake_fusion) as mock_sf, \
                     mock.patch.object(QApplication.instance(), "setStyle") as mock_set_style:
                    self.assertEqual(updater.run_updater_mode(os.path.join(tmp, "missing.json")), 1)
                    mock_sf.assert_called_once_with("Fusion")
                    mock_set_style.assert_called_once_with(fake_fusion)

    def test_upd06_prepare_and_launch_restores_ui_and_cleans_on_makedirs_error(self):
        """UPD-06: OSError in sessions_root or updater_root creation restores editor UI, cursor, and cleans session_dir."""
        ed = app_main.PDFEditor(skip_first_run=True)
        self.addCleanup(_destroy_widget, ed)
        rel = _make_release_info()

        with tempfile.TemporaryDirectory() as tmp:
            fake_exe = os.path.join(tmp, "Minimal_PDF_Editor.exe")
            with open(fake_exe, "wb") as f:
                f.write(_make_minimal_pe(b"EXE"))

            # Case 1: sessions_root makedirs raises OSError
            real_makedirs = os.makedirs

            def _fail_sessions(path, *a, **kw):
                if "update_sessions" in path:
                    raise OSError("Simulated LOCALAPPDATA full")
                return real_makedirs(path, *a, **kw)

            with mock.patch("os.makedirs", side_effect=_fail_sessions), \
                 mock.patch.object(QMessageBox, "critical") as mock_crit:
                ok = updater.prepare_and_launch_updater(ed, rel, "V2.6.0", target_exe=fake_exe)
                self.assertFalse(ok)
                self.assertTrue(ed.isEnabled())
                self.assertIsNone(QApplication.overrideCursor())
                mock_crit.assert_called_once()

            # Case 2: updater_root makedirs raises OSError -> session_dir cleaned up and editor re-enabled
            created_sessions = []
            real_mkdtemp = tempfile.mkdtemp

            def _track_mkdtemp(*a, **kw):
                d = real_mkdtemp(*a, **kw)
                if kw.get("prefix", "").startswith("session_"):
                    created_sessions.append(d)
                return d

            def _fail_updater(path, *a, **kw):
                if "MinimalPDFEditor_Updater" in path:
                    raise OSError("Simulated TEMP unwritable")
                return real_makedirs(path, *a, **kw)

            with mock.patch("tempfile.mkdtemp", side_effect=_track_mkdtemp), \
                 mock.patch("os.makedirs", side_effect=_fail_updater), \
                 mock.patch.object(QMessageBox, "critical") as mock_crit:
                ok2 = updater.prepare_and_launch_updater(ed, rel, "V2.6.0", target_exe=fake_exe)
                self.assertFalse(ok2)
                self.assertTrue(ed.isEnabled())
                self.assertIsNone(QApplication.overrideCursor())
                self.assertEqual(len(created_sessions), 1)
                self.assertFalse(os.path.exists(created_sessions[0]))
                mock_crit.assert_called_once()

    def test_upd07_restore_previous_app_fallbacks_and_retry(self):
        """UPD-07: Recover from missing target+bak via updater copy or sys.executable, and retry locked .old.bak."""
        good_pe = _make_minimal_pe(b"GOOD_FALLBACK_BINARY")
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "Minimal_PDF_Editor.exe")
            upd_dir = os.path.join(tmp, "run_1")
            os.makedirs(upd_dir)
            upd_copy = os.path.join(upd_dir, "Minimal_PDF_Editor_Updater.exe")
            with open(upd_copy, "wb") as f:
                f.write(good_pe)

            # 1. Both target_exe and .old.bak missing (_step3_replaced=False) -> restores from updater_copy!
            manifest = {
                "target_exe": target,
                "download_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V2.7.0/Minimal_PDF_Editor.exe",
                "updater_dir": upd_dir,
            }
            win = updater.AutoUpdateWindow(manifest, auto_close_ms=-1)
            self.addCleanup(_destroy_widget, win)
            with mock.patch.object(updater, "launch_updated_app") as mock_launch:
                win._restore_previous_app()
                mock_launch.assert_called_once()
            self.assertTrue(os.path.isfile(target))
            with open(target, "rb") as f:
                self.assertEqual(f.read(), good_pe)

            # 2. updater_dir set, updater_copy missing, sys.frozen=True -> reaches sys.executable fallback!
            os.remove(target)
            os.remove(upd_copy)
            fake_sys_exe = os.path.join(tmp, "running_frozen.exe")
            with open(fake_sys_exe, "wb") as f:
                f.write(good_pe)
            with mock.patch.object(sys, "frozen", True, create=True), \
                 mock.patch.object(sys, "executable", fake_sys_exe), \
                 mock.patch.object(updater, "launch_updated_app") as mock_launch:
                win._restore_previous_app()
                mock_launch.assert_called_once()
            self.assertTrue(os.path.isfile(target))

            # 3. .old.bak rollback retries on transient PermissionError
            bak = target + ".old.bak"
            with open(bak, "wb") as f:
                f.write(good_pe)
            win._step3_replaced = True
            real_replace = os.replace
            attempts = {"n": 0}

            def _flaky(src, dst):
                if src == bak and dst == target and attempts["n"] == 0:
                    attempts["n"] += 1
                    raise PermissionError("Transient AV lock")
                return real_replace(src, dst)

            with mock.patch("os.replace", side_effect=_flaky), \
                 mock.patch.object(updater, "launch_updated_app") as mock_launch:
                win._restore_previous_app()
                self.assertEqual(attempts["n"], 1)
                mock_launch.assert_called_once()

    def test_upd10_readonly_updater_copy_cleared_and_stale_cleanup_removes_readonly(self):
        """UPD-10: Read-only target_exe copy is made writable and stale cleanup deletes read-only run dirs."""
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
                stale_run = os.path.join(upd_base, "run_old_ro")
                os.makedirs(stale_run)
                ro_exe = os.path.join(stale_run, "Minimal_PDF_Editor_Updater.exe")
                with open(ro_exe, "wb") as f:
                    f.write(_make_minimal_pe(b"READONLY_COPY"))
                os.chmod(ro_exe, stat.S_IREAD)
                old_ts = time.time() - 7200
                os.utime(stale_run, (old_ts, old_ts))

                updater.cleanup_stale_updater_dirs(max_age_seconds=60.0)
                self.assertFalse(os.path.exists(stale_run))


class TestSessionEncryptionAndCrossModuleContracts(unittest.TestCase):
    def setUp(self):
        _get_qapp()
        self.addCleanup(_env_isolation.reset_isolated_qsettings)

    def test_upd03_pdf01_encrypted_session_capture_and_restore_contract(self):
        """UPD-03 + PDF-01: Encrypted PDFs store encrypted blobs (no plaintext password), prompt on restore, and preserve pdf_password."""
        pw = "TopSecret#2026"
        enc_bytes = _make_encrypted_pdf_bytes(password=pw, text="Private Ledger")
        with fitz.open("pdf", enc_bytes) as d:
            self.assertTrue(d.needs_pass)
            self.assertTrue(d.authenticate(pw))
            dec_bytes = d.tobytes()

        ed1 = app_main.PDFEditor(skip_first_run=True)
        self.addCleanup(_destroy_widget, ed1)
        ed1.original_pdf_bytes = dec_bytes
        ed1.doc = fitz.open("pdf", dec_bytes)
        ed1.original_filename = "ledger"
        ed1.pdf_password = pw
        ed1.pdf_encryption_method = fitz.PDF_ENCRYPT_AES_256
        ed1.pdf_permissions = fitz.PDF_PERM_PRINT | fitz.PDF_PERM_COPY
        ed1.pages_modified = True
        ed1.load_pdf()
        ed1.save_to_history()  # pushes encrypted-eligible snapshot into undo_stack

        with tempfile.TemporaryDirectory() as tmp:
            sess_dir = os.path.join(tmp, "session_enc_1")
            session_file = updater.capture_editor_session(ed1, sess_dir)

            # Password must NEVER appear in session.json
            with open(session_file, "r", encoding="utf-8") as sf:
                raw_json = sf.read()
            self.assertNotIn(pw, raw_json)
            payload = json.loads(raw_json)
            self.assertTrue(payload["pdf_encrypted"])
            self.assertEqual(payload["pdf_encryption_method"], fitz.PDF_ENCRYPT_AES_256)
            self.assertTrue(payload["pages_modified"])
            self.assertTrue(payload["undo_stack"][0]["pages_modified"])

            # Every PDF blob on disk must be encrypted (needs_pass == True)
            pdfs_dir = os.path.join(sess_dir, "pdfs")
            blobs = os.listdir(pdfs_dir)
            self.assertEqual(len(blobs), 1)
            with fitz.open(os.path.join(pdfs_dir, blobs[0])) as disk_doc:
                self.assertTrue(disk_doc.needs_pass)

            # Cancelled password prompt -> returns False without leaving a broken editor.doc
            ed_cancel = app_main.PDFEditor(skip_first_run=True)
            self.addCleanup(_destroy_widget, ed_cancel)
            with mock.patch.object(ed_cancel, "_authenticate_pdf_doc", return_value=False):
                self.assertFalse(updater.restore_editor_session(ed_cancel, sess_dir))
            self.assertIsNone(ed_cancel.doc)
            self.assertIsNone(ed_cancel.original_pdf_bytes)

            # Successful password prompt -> restores decrypted doc, history, pdf_password, and pages_modified
            ed2 = app_main.PDFEditor(skip_first_run=True)
            self.addCleanup(_destroy_widget, ed2)

            def _fake_auth(doc, *args, **kwargs):
                ok = bool(doc.authenticate(pw))
                if ok:
                    ed2._last_auth_password = pw
                return ok

            with mock.patch.object(ed2, "_authenticate_pdf_doc", side_effect=_fake_auth):
                self.assertTrue(updater.restore_editor_session(ed2, sess_dir))

            self.assertIsNotNone(ed2.doc)
            self.assertFalse(ed2.doc.needs_pass)
            self.assertIn("Private Ledger", ed2.doc[0].get_text())
            self.assertEqual(ed2.pdf_password, pw)
            self.assertEqual(ed2.pdf_encryption_method, fitz.PDF_ENCRYPT_AES_256)
            self.assertEqual(ed2.pdf_permissions, fitz.PDF_PERM_PRINT | fitz.PDF_PERM_COPY)
            self.assertTrue(ed2.pages_modified)
            self.assertEqual(len(ed2.undo_stack), 1)
            self.assertTrue(ed2.undo_stack[0]["pages_modified"])
            with fitz.open("pdf", ed2.undo_stack[0]["pdf_bytes"]) as hdoc:
                self.assertFalse(hdoc.needs_pass)

        # Verify _detect_pdf_encryption_method handles real PyMuPDF metadata strings across all 4 ciphers
        from updater.session_store import _detect_pdf_encryption_method

        for expected_const in (
            fitz.PDF_ENCRYPT_AES_256,
            fitz.PDF_ENCRYPT_AES_128,
            fitz.PDF_ENCRYPT_RC4_128,
            fitz.PDF_ENCRYPT_RC4_40,
        ):
            base = fitz.open()
            base.new_page()
            raw = base.tobytes(encryption=expected_const, user_pw="pw", owner_pw="pw")
            base.close()
            with fitz.open("pdf", raw) as probe:
                self.assertTrue(probe.authenticate("pw"))
                self.assertEqual(
                    _detect_pdf_encryption_method(probe),
                    expected_const,
                    f"Misclassified metadata={(probe.metadata or {}).get('encryption')!r}",
                )

    def test_upd08_and_xmod03_pages_modified_and_stripped_search_query(self):
        """UPD-08 & XMOD-03: pages_modified roundtrips and search_query is stripped before perform_search."""
        with tempfile.TemporaryDirectory() as tmp:
            pdf_path = os.path.join(tmp, "doc.pdf")
            with open(pdf_path, "wb") as f:
                f.write(_create_sample_pdf_bytes())

            ed1 = app_main.PDFEditor(skip_first_run=True)
            self.addCleanup(_destroy_widget, ed1)
            ed1.open_pdf_file(pdf_path)
            ed1.pages_modified = True
            ed1.save_to_history()
            ed1.search_input.blockSignals(True)
            ed1.search_input.setText("  Invoice  ")
            ed1.search_input.blockSignals(False)

            sess_dir = os.path.join(tmp, "session_pm")
            updater.capture_editor_session(ed1, sess_dir)

            ed2 = app_main.PDFEditor(skip_first_run=True)
            self.addCleanup(_destroy_widget, ed2)
            self.assertTrue(updater.restore_editor_session(ed2, sess_dir))
            self.assertTrue(ed2.pages_modified)
            self.assertEqual(ed2.search_input.text(), "Invoice")
            self.assertGreaterEqual(len(ed2.search_matches), 1)

            # Whitespace-only query must NOT trigger perform_search
            with open(os.path.join(sess_dir, "session.json"), "r+", encoding="utf-8") as f:
                data = json.load(f)
                data["search_query"] = "    "
                f.seek(0)
                json.dump(data, f)
                f.truncate()
            ed3 = app_main.PDFEditor(skip_first_run=True)
            self.addCleanup(_destroy_widget, ed3)
            with mock.patch.object(ed3, "perform_search") as mock_search:
                self.assertTrue(updater.restore_editor_session(ed3, sess_dir))
                mock_search.assert_not_called()

    def test_xmod01_and_xmod02_cleanup_exclusions_and_facade_patching(self):
        """XMOD-01 & XMOD-02: cleanup_stale_updater_dirs honors facade patches and exclude_updater_dir/exclude_session_dir."""
        with tempfile.TemporaryDirectory() as tmp:
            upd_base = os.path.join(tmp, "MinimalPDFEditor_Updater")
            sess_base = os.path.join(tmp, "update_sessions")
            keep_run = os.path.join(upd_base, "run_active")
            drop_run = os.path.join(upd_base, "run_stale")
            keep_sess = os.path.join(sess_base, "session_active")
            drop_sess = os.path.join(sess_base, "session_stale")
            old_ts = time.time() - 100000
            for d in (keep_run, drop_run, keep_sess, drop_sess):
                os.makedirs(d)
                os.utime(d, (old_ts, old_ts))

            with mock.patch.object(updater, "get_updater_base_dir", return_value=upd_base), \
                 mock.patch.object(updater, "get_update_sessions_base_dir", return_value=sess_base):
                updater.cleanup_stale_updater_dirs(
                    max_age_seconds=60.0,
                    session_max_age_seconds=60.0,
                    exclude_updater_dir=keep_run,
                    exclude_session_dir=keep_sess,
                )

            self.assertTrue(os.path.exists(keep_run))
            self.assertFalse(os.path.exists(drop_run))
            self.assertTrue(os.path.exists(keep_sess))
            self.assertFalse(os.path.exists(drop_sess))


class TestMainAndProcessUtilsCoverage(unittest.TestCase):
    def setUp(self):
        _get_qapp()
        self.addCleanup(_env_isolation.reset_isolated_qsettings)

    def test_main_updater_mode_restore_session_ack_cleanup_and_xmod01_xmod04(self):
        """XMOD-01, XMOD-04 & TST-08: Cover main.main() updater dispatch, standalone --update-ack, stale cleanup order, and positional PDF."""
        # 1. --updater dispatches directly to run_updater_mode
        with mock.patch.object(sys, "argv", ["app.exe", "--updater", "C:\\tmp\\manifest.json"]), \
             mock.patch.object(app_main, "configure_logging"), \
             mock.patch.object(app_main, "set_windows_app_user_model_id"), \
             mock.patch.object(app_main, "run_updater_mode", return_value=42) as mock_run:
            self.assertEqual(app_main.main(), 42)
            mock_run.assert_called_once()

        # 2. Editor mode with >24h old --restore-session + --update-ack + --cleanup-updater
        with tempfile.TemporaryDirectory() as tmp:
            temp_root = os.path.join(tmp, "t")
            local_root = os.path.join(tmp, "l")
            os.makedirs(temp_root)
            os.makedirs(local_root)
            with mock.patch.dict(
                os.environ,
                {"TEMP": temp_root, "TMP": temp_root, "TMPDIR": temp_root, "LOCALAPPDATA": local_root, "XDG_DATA_HOME": local_root},
            ):
                sess_base = updater.get_update_sessions_base_dir()
                upd_base = updater.get_updater_base_dir()
                active_sess = os.path.join(sess_base, "session_old_active")
                stale_sess = os.path.join(sess_base, "session_old_other")
                active_run = os.path.join(upd_base, "run_old_active")
                os.makedirs(active_sess)
                os.makedirs(stale_sess)
                os.makedirs(active_run)

                # Capture a valid empty session, then backdate mtime > 24h
                ed_src = app_main.PDFEditor(skip_first_run=True)
                updater.capture_editor_session(ed_src, active_sess)
                _destroy_widget(ed_src)
                old_ts = time.time() - 100000
                os.utime(active_sess, (old_ts, old_ts))
                os.utime(stale_sess, (old_ts, old_ts))
                os.utime(active_run, (old_ts, old_ts))
                ack_path = os.path.join(active_run, "restored_ack.flag")

                real_win = app_main.PDFEditor(skip_first_run=True)
                self.addCleanup(_destroy_widget, real_win)
                with mock.patch.object(
                    sys,
                    "argv",
                    [
                        "app.exe",
                        "--restore-session",
                        active_sess,
                        "--update-ack",
                        ack_path,
                        "--cleanup-updater",
                        active_run,
                    ],
                ), mock.patch.object(app_main, "configure_logging"), \
                   mock.patch.object(app_main, "set_windows_app_user_model_id"), \
                   mock.patch.object(app_main, "PDFEditor", return_value=real_win), \
                   mock.patch.object(real_win, "showMaximized"), \
                   mock.patch.object(app_main, "schedule_updater_cleanup") as mock_sched, \
                   mock.patch.object(QApplication.instance(), "exec", return_value=0):
                    rc = app_main.main()
                    self.assertEqual(rc, 0)
                    mock_sched.assert_called_once_with(active_run, parent=real_win)

                # XMOD-01: Restore succeeded BEFORE stale cleanup; ack written, stale sibling deleted, active_run kept for scheduled cleanup
                self.assertTrue(os.path.isfile(ack_path))
                with open(ack_path, "r", encoding="utf-8") as af:
                    self.assertEqual(af.read(), "restored")
                self.assertFalse(os.path.exists(active_sess))  # deleted after successful restore
                self.assertFalse(os.path.exists(stale_sess))
                self.assertTrue(os.path.exists(active_run))

                # 3. XMOD-04: Standalone --update-ack WITHOUT --restore-session writes "launched"
                ack2 = os.path.join(active_run, "ack2.flag")
                with mock.patch.object(sys, "argv", ["app.exe", "--update-ack", ack2]), \
                     mock.patch.object(app_main, "configure_logging"), \
                     mock.patch.object(app_main, "set_windows_app_user_model_id"), \
                     mock.patch.object(app_main, "PDFEditor", return_value=real_win), \
                     mock.patch.object(real_win, "showMaximized"), \
                     mock.patch.object(QApplication.instance(), "exec", return_value=0):
                    self.assertEqual(app_main.main(), 0)
                with open(ack2, "r", encoding="utf-8") as af:
                    self.assertEqual(af.read(), "launched")

                # 4. XMOD-04: Rejects unsafe ack_tmp (e.g. symlink at ack_path + ".tmp")
                ack3 = os.path.join(active_run, "ack3.flag")
                with mock.patch.object(sys, "argv", ["app.exe", "--update-ack", ack3]), \
                     mock.patch.object(app_main, "configure_logging"), \
                     mock.patch.object(app_main, "set_windows_app_user_model_id"), \
                     mock.patch.object(app_main, "PDFEditor", return_value=real_win), \
                     mock.patch.object(real_win, "showMaximized"), \
                     mock.patch.object(
                         app_main,
                         "is_safe_update_ack_path",
                         side_effect=lambda p: not str(p).endswith(".tmp"),
                     ), mock.patch.object(QApplication.instance(), "exec", return_value=0):
                    self.assertEqual(app_main.main(), 0)
                self.assertFalse(os.path.exists(ack3))

                # 5. Positional PDF argument invokes window.open_pdf_file()
                sample_pdf = os.path.join(tmp, "startup_sample.pdf")
                with open(sample_pdf, "wb") as pf:
                    pf.write(_create_sample_pdf_bytes())
                with mock.patch.object(sys, "argv", ["app.exe", sample_pdf]), \
                     mock.patch.object(app_main, "configure_logging"), \
                     mock.patch.object(app_main, "set_windows_app_user_model_id"), \
                     mock.patch.object(app_main, "PDFEditor", return_value=real_win), \
                     mock.patch.object(real_win, "showMaximized"), \
                     mock.patch.object(real_win, "open_pdf_file") as mock_open_pdf, \
                     mock.patch.object(QApplication.instance(), "exec", return_value=0):
                    self.assertEqual(app_main.main(), 0)
                    mock_open_pdf.assert_called_once_with(sample_pdf)

    def test_tst08_prepare_and_launch_happy_and_genuine_timeout_cleanup(self):
        """TST-08: Cover prepare_and_launch_updater happy path (ready_file written) and genuine timeout cleanup."""
        ed = app_main.PDFEditor(skip_first_run=True)
        self.addCleanup(_destroy_widget, ed)
        rel = _make_release_info()

        with tempfile.TemporaryDirectory() as tmp:
            fake_exe = os.path.join(tmp, "Minimal_PDF_Editor.exe")
            with open(fake_exe, "wb") as f:
                f.write(_make_minimal_pe(b"HAPPY"))
            os.chmod(fake_exe, stat.S_IREAD)

            # 1. Happy path: Popen writes ready_file and clears read-only on updater_exe
            spawned_manifest = {}

            def _fake_popen_ready(cmd, **kw):
                mpath = cmd[2]
                with open(mpath, "r", encoding="utf-8") as mf:
                    spawned_manifest.update(json.load(mf))
                with open(spawned_manifest["ready_file"], "w", encoding="utf-8") as rf:
                    rf.write("ready")
                p = mock.MagicMock()
                p.pid = 99999
                p._handle = 0
                p.poll.return_value = None
                return p

            with mock.patch.object(updater.subprocess, "Popen", side_effect=_fake_popen_ready), \
                 mock.patch.object(ed, "close") as mock_close, \
                 mock.patch("updater.launcher.QTimer.singleShot") as mock_quit_timer:
                ok = updater.prepare_and_launch_updater(ed, rel, "V2.6.0", target_exe=fake_exe, ready_timeout_seconds=2.0)
                self.assertTrue(ok)
                mock_close.assert_called_once()
                mock_quit_timer.assert_called_once()

            # Verify copied updater_exe had read-only bit cleared (UPD-10)
            upd_exe = os.path.join(spawned_manifest["updater_dir"], "Minimal_PDF_Editor_Updater.exe")
            self.assertTrue(os.stat(upd_exe).st_mode & stat.S_IWRITE)
            # Clean up happy-path staging dirs
            updater.process_utils._rmtree_readonly_safe(spawned_manifest["updater_dir"])
            updater.process_utils._rmtree_readonly_safe(spawned_manifest["session_dir"])

            # 2. Genuine timeout path: child stays alive without writing ready_file -> terminated & dirs cleaned
            ed.setEnabled(True)
            timeout_manifest = {}
            real_popen = subprocess.Popen
            spawned_procs = []

            def _fake_popen_hang(cmd, **kw):
                with open(cmd[2], "r", encoding="utf-8") as mf:
                    timeout_manifest.update(json.load(mf))
                p = real_popen([sys.executable, "-c", "import time; time.sleep(30)"])
                spawned_procs.append(p)
                return p

            with mock.patch.object(updater.subprocess, "Popen", side_effect=_fake_popen_hang), \
                 mock.patch.object(QMessageBox, "critical") as mock_crit:
                ok2 = updater.prepare_and_launch_updater(
                    ed, rel, "V2.6.0", target_exe=fake_exe, ready_timeout_seconds=0.25
                )
                self.assertFalse(ok2)
                self.assertTrue(ed.isEnabled())
                mock_crit.assert_called_once()
                self.assertIn("did not start in time", mock_crit.call_args[0][2])
            self.assertEqual(len(spawned_procs), 1)
            self.assertIsNotNone(spawned_procs[0].poll())
            self.assertFalse(os.path.exists(timeout_manifest["updater_dir"]))
            self.assertFalse(os.path.exists(timeout_manifest["session_dir"]))

    def test_tst08_get_pids_identities_and_terminate_process_tree(self):
        """TST-08: Cover get_pids_to_wait_for, get_pid_identities_to_wait_for, and _terminate_process_tree."""
        pids = updater.get_pids_to_wait_for(sys.executable)
        self.assertIn(os.getpid(), pids)

        identities = updater.get_pid_identities_to_wait_for(sys.executable)
        self.assertGreaterEqual(len(identities), 1)
        self.assertEqual(identities[0]["pid"], os.getpid())
        self.assertTrue(identities[0]["image_path"])

        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        job = updater._create_windows_job_for_process(proc)
        try:
            updater._terminate_process_tree(proc, job_handle=job)
        finally:
            updater._close_windows_job(job)
        self.assertIsNotNone(proc.poll())


if __name__ == "__main__":
    unittest.main()
