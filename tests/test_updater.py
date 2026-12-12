import atexit
import hashlib
import http.client
import http.server
import json
import os
import shutil
import socketserver
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

# Isolate TEMP/TMP/LOCALAPPDATA BEFORE importing main so module-level logging and QSettings
# NEVER touch the user's real log.txt or registry settings (TST-02).
_TEST_ENV_ROOT = tempfile.mkdtemp(prefix="mpe_test_isolated_")
_TEST_TEMP_DIR = os.path.join(_TEST_ENV_ROOT, "temp")
_TEST_LOCALAPPDATA_DIR = os.path.join(_TEST_ENV_ROOT, "localappdata")
_TEST_QSETTINGS_DIR = os.path.join(_TEST_ENV_ROOT, "qsettings")
os.makedirs(_TEST_TEMP_DIR, exist_ok=True)
os.makedirs(_TEST_LOCALAPPDATA_DIR, exist_ok=True)
os.makedirs(_TEST_QSETTINGS_DIR, exist_ok=True)
os.environ["TEMP"] = _TEST_TEMP_DIR
os.environ["TMP"] = _TEST_TEMP_DIR
os.environ["TMPDIR"] = _TEST_TEMP_DIR
os.environ["LOCALAPPDATA"] = _TEST_LOCALAPPDATA_DIR
os.environ["XDG_DATA_HOME"] = _TEST_LOCALAPPDATA_DIR


def _cleanup_test_env_root():
    import logging

    logging.shutdown()
    shutil.rmtree(_TEST_ENV_ROOT, ignore_errors=True)


atexit.register(_cleanup_test_env_root)

# Ensure project root is on sys.path
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import pymupdf as fitz
from PyQt6.QtCore import QEvent, QPointF, QRectF, QSettings, Qt
from PyQt6.QtGui import QCloseEvent, QColor, QImage, QKeyEvent, QPixmap
from PyQt6.QtWidgets import QApplication

QSettings.setDefaultFormat(QSettings.Format.IniFormat)
QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, _TEST_QSETTINGS_DIR)

import main as app_main
import updater


def _make_minimal_pe(
    payload: bytes = b"", machine: int = 0x8664, characteristics: int = 0x0022
) -> bytes:
    """Build a minimal valid Windows PE/COFF executable image for testing."""
    dos = bytearray(64)
    dos[0:2] = b"MZ"
    struct.pack_into("<I", dos, 0x3C, 64)  # e_lfanew = 64
    coff = bytearray(20)
    struct.pack_into("<H", coff, 0, machine)
    struct.pack_into("<H", coff, 18, characteristics)
    return bytes(dos) + b"PE\x00\x00" + bytes(coff) + payload


class _MockHTTPHandler(http.server.BaseHTTPRequestHandler):
    routes = {}

    def do_GET(self):
        entry = self.routes.get(self.path)
        if entry is None:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"Not Found")
            return

        status, headers, body = entry
        if callable(body):
            body = body()
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        if "Content-Length" not in headers and isinstance(body, (bytes, bytearray)):
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if isinstance(body, (bytes, bytearray)):
            self.wfile.write(body)

    def log_message(self, format, *args):
        pass


class _LocalTestServer:
    def __init__(self, routes: dict):
        self.routes = routes
        self.server = None
        self.thread = None
        self.base_url = None

    def __enter__(self):
        handler_cls = type("BoundHandler", (_MockHTTPHandler,), {"routes": self.routes})
        self.server = socketserver.TCPServer(("127.0.0.1", 0), handler_cls)
        port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self.server:
            self.server.shutdown()
            self.server.server_close()


_QAPP = None


def _get_qapp():
    global _QAPP
    if _QAPP is None:
        _QAPP = QApplication.instance() or QApplication([])
    return _QAPP


def _process_events_until(predicate, timeout=10.0, interval=0.02):
    app = _get_qapp()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(interval)
    app.processEvents()
    return predicate()


def _create_sample_pdf_bytes(texts=("Hello Page 1", "Second Page Invoice Total")) -> bytes:
    doc = fitz.open()
    for text in texts:
        page = doc.new_page(width=595, height=842)
        page.insert_text(fitz.Point(72, 100), text, fontsize=16)
    data = doc.tobytes()
    doc.close()
    return data


class TestVersionComparison(unittest.TestCase):
    def test_equal_versions(self):
        self.assertEqual(updater.compare_versions("V2.5.0", "V2.5.0"), 0)
        self.assertEqual(updater.compare_versions("v2.5.0", "V2.5.0"), 0)
        self.assertEqual(updater.compare_versions("V2.5", "V2.5.0"), 0)
        self.assertEqual(updater.compare_versions("2.0.0", "V2.0"), 0)

    def test_newer_versions(self):
        self.assertEqual(updater.compare_versions("V2.5.0", "V2.6.0"), 1)
        self.assertEqual(updater.compare_versions("V2.5.0", "V2.10.0"), 1)
        self.assertEqual(updater.compare_versions("V2.4.1", "V2.5.0"), 1)
        self.assertEqual(updater.compare_versions("V2.5.0", "V3.0.0"), 1)
        self.assertEqual(updater.compare_versions("V2.5.0-beta.1", "V2.5.0"), 1)
        self.assertEqual(updater.compare_versions("V2.5.0-rc.1", "V2.5.0-rc.2"), 1)
        self.assertEqual(updater.compare_versions("V2.5.0-alpha", "V2.5.0-beta"), 1)

    def test_older_latest_versions(self):
        self.assertEqual(updater.compare_versions("V2.6.0", "V2.5.0"), -1)
        self.assertEqual(updater.compare_versions("V2.10.0", "V2.5.0"), -1)
        self.assertEqual(updater.compare_versions("V2.5.0", "V2.5.0-rc.1"), -1)

    def test_non_semver_and_unknown_edge_cases(self):
        self.assertEqual(updater.compare_versions("Unknown", "V2.5.0"), 1)
        self.assertEqual(updater.compare_versions("", "V2.5.0"), 1)
        self.assertEqual(updater.compare_versions(None, "V2.5.0"), 1)
        self.assertIsNone(updater.compare_versions("V2.5.0", ""))
        self.assertEqual(updater.compare_versions("Windows-Release", "V2.5.0"), 1)
        self.assertIsNone(updater.compare_versions("V2.5.0", "Windows-Release"))
        self.assertEqual(updater.compare_versions("Windows-Release", "Windows-Release"), 0)

    def test_semver_prerelease_hyphen_and_empty_token_rules(self):
        # SemVer splits prerelease on '.' only; hyphen is valid inside an identifier
        self.assertNotEqual(
            updater.parse_version("1.0.0-alpha-1"),
            updater.parse_version("1.0.0-alpha.1"),
        )
        # Numeric prerelease identifier has lower precedence than non-numeric '-1'
        self.assertEqual(updater.compare_versions("1.0.0-1", "1.0.0--1"), 1)
        # Empty dot-separated prerelease token is invalid
        self.assertIsNone(updater.parse_version("1.0.0-alpha..1"))
        self.assertIsNone(updater.parse_version("1.0.0-.1"))


class TestGitHubUrlAndAssetSelection(unittest.TestCase):
    def test_safe_github_urls(self):
        self.assertTrue(updater.is_safe_github_url("https://github.com/FlueschPluesch/minimal_pdf_editor"))
        self.assertTrue(
            updater.is_safe_github_url(
                "https://objects.githubusercontent.com/github-production-release-asset/foo.exe"
            )
        )
        self.assertFalse(updater.is_safe_github_url("http://github.com/FlueschPluesch/minimal_pdf_editor"))
        self.assertFalse(updater.is_safe_github_url("file:///C:/Windows/calc.exe"))
        self.assertFalse(updater.is_safe_github_url("https://evil.example.com/Minimal_PDF_Editor.exe"))
        self.assertFalse(updater.is_safe_github_url("javascript:alert(1)"))
        self.assertFalse(updater.is_safe_github_url(""))
        # UPD-03: reject arbitrary GitHub repos and wildcard *.githubusercontent.com hosts
        self.assertFalse(
            updater.is_safe_github_url("https://github.com/attacker/evil/releases/download/v1/app.exe")
        )
        self.assertFalse(
            updater.is_safe_github_url("https://raw.githubusercontent.com/attacker/evil/main/app.exe")
        )
        self.assertFalse(
            updater.is_safe_github_url("https://gist.githubusercontent.com/attacker/123/raw/app.exe")
        )
        self.assertTrue(
            updater.is_safe_github_url("http://127.0.0.1:8080/app.exe", allow_insecure_local=True)
        )

    def test_select_windows_exe_asset_prefers_named_exe(self):
        valid_hash = "a" * 64
        assets = [
            {
                "name": "source.zip",
                "browser_download_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V2.6.0/source.zip",
                "size": 1000,
            },
            {
                "name": "other_tool.exe",
                "browser_download_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V2.6.0/other_tool.exe",
                "size": 2000,
            },
            {
                "name": "Minimal_PDF_Editor.exe",
                "browser_download_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V2.6.0/Minimal_PDF_Editor.exe",
                "size": 65000000,
                "digest": f"sha256:{valid_hash}",
            },
        ]
        chosen = updater.select_windows_exe_asset(assets)
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen["name"], "Minimal_PDF_Editor.exe")
        self.assertEqual(chosen["size"], 65000000)
        self.assertEqual(chosen["sha256"], valid_hash)

    def test_select_windows_exe_asset_rejects_unsafe_url_and_bad_digest(self):
        assets = [
            {
                "name": "Minimal_PDF_Editor.exe",
                "browser_download_url": "https://evil.com/Minimal_PDF_Editor.exe",
                "digest": "sha256:not-a-valid-hex",
            },
            {
                "name": "unrelated_helper.exe",
                "browser_download_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V2.6.0/unrelated_helper.exe",
                "size": True,
            },
            {
                "name": "Minimal_PDF_Editor_x64.exe",
                "browser_download_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V2.6.0/Minimal_PDF_Editor_x64.exe",
                "digest": "sha256:short",
                "size": True,
            },
        ]
        chosen = updater.select_windows_exe_asset(assets)
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen["name"], "Minimal_PDF_Editor_x64.exe")
        self.assertIsNone(chosen["sha256"])
        # UPD-18: boolean size must not be accepted as int(True)==1
        self.assertIsNone(chosen["size"])

        # Unrelated .exe alone must NOT be blindly selected on fallback
        unrelated_only = [
            {
                "name": "some_other_tool.exe",
                "browser_download_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V2.6.0/some_other_tool.exe",
            }
        ]
        self.assertIsNone(updater.select_windows_exe_asset(unrelated_only))

    def test_select_windows_exe_asset_none_when_no_exe(self):
        assets = [
            {
                "name": "Minimal_PDF_Editor.AppImage",
                "browser_download_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V2.6.0/app.AppImage",
            }
        ]
        self.assertIsNone(updater.select_windows_exe_asset(assets))


class TestFetchLatestRelease(unittest.TestCase):
    def test_fetch_update_available_and_errors(self):
        good_payload = json.dumps(
            {
                "tag_name": "V2.6.0",
                "name": "V2.6.0",
                "html_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/tag/V2.6.0",
                "body": "### New Features\n- Auto-update",
                "published_at": "2026-12-08T12:00:00Z",
                "assets": [
                    {
                        "name": "Minimal_PDF_Editor.exe",
                        "browser_download_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V2.6.0/Minimal_PDF_Editor.exe",
                        "size": 64000000,
                        "digest": "sha256:" + ("b" * 64),
                    }
                ],
            }
        ).encode("utf-8")

        routes = {
            "/latest": (200, {"Content-Type": "application/json"}, good_payload),
            "/404": (404, {}, b'{"message":"Not Found"}'),
            "/403": (403, {"X-RateLimit-Remaining": "0"}, b'{"message":"API rate limit exceeded"}'),
            "/403_proxy": (403, {}, b'{"message":"Blocked by corporate firewall"}'),
            "/badjson": (200, {"Content-Type": "application/json"}, b"{invalid json"),
            "/notag": (200, {"Content-Type": "application/json"}, b'{"name":"No tag"}'),
        }

        with _LocalTestServer(routes) as srv:
            info = updater.fetch_latest_release(
                "V2.5.0", api_url=f"{srv.base_url}/latest", allow_insecure_local=True
            )
            self.assertTrue(info.is_update_available)
            self.assertEqual(info.tag_name, "V2.6.0")
            self.assertEqual(info.windows_asset_name, "Minimal_PDF_Editor.exe")
            self.assertEqual(info.windows_asset_sha256, "b" * 64)

            same = updater.fetch_latest_release(
                "V2.6.0", api_url=f"{srv.base_url}/latest", allow_insecure_local=True
            )
            self.assertFalse(same.is_update_available)
            self.assertEqual(same.comparison, 0)

            newer_local = updater.fetch_latest_release(
                "V2.7.0", api_url=f"{srv.base_url}/latest", allow_insecure_local=True
            )
            self.assertFalse(newer_local.is_update_available)
            self.assertEqual(newer_local.comparison, -1)

            with self.assertRaisesRegex(updater.UpdateCheckError, "No published releases"):
                updater.fetch_latest_release(
                    "V2.5.0", api_url=f"{srv.base_url}/404", allow_insecure_local=True
                )

            with self.assertRaisesRegex(updater.UpdateCheckError, "rate limit"):
                updater.fetch_latest_release(
                    "V2.5.0", api_url=f"{srv.base_url}/403", allow_insecure_local=True
                )

            # UPD-17: Non-rate-limit HTTP 403 must NOT falsely say "rate limit exceeded"
            with self.assertRaises(updater.UpdateCheckError) as ctx_proxy:
                updater.fetch_latest_release(
                    "V2.5.0", api_url=f"{srv.base_url}/403_proxy", allow_insecure_local=True
                )
            self.assertNotIn("rate limit", str(ctx_proxy.exception).lower())
            self.assertIn("403", str(ctx_proxy.exception))

            with self.assertRaisesRegex(updater.UpdateCheckError, "invalid JSON"):
                updater.fetch_latest_release(
                    "V2.5.0", api_url=f"{srv.base_url}/badjson", allow_insecure_local=True
                )

            with self.assertRaisesRegex(updater.UpdateCheckError, "version tag"):
                updater.fetch_latest_release(
                    "V2.5.0", api_url=f"{srv.base_url}/notag", allow_insecure_local=True
                )

    def test_fetch_default_api_url_mocked_and_companion_sha256(self):
        """TST-01 + UPD-06: Default GitHub API URL works offline via mock, including companion .sha256 fallback."""
        companion_hash = "d" * 64
        release_json = json.dumps(
            {
                "tag_name": "V2.7.0",
                "name": "V2.7.0",
                "html_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/tag/V2.7.0",
                "body": "Release notes",
                "assets": [
                    {
                        "name": "Minimal_PDF_Editor.exe",
                        "browser_download_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V2.7.0/Minimal_PDF_Editor.exe",
                        "size": 12345,
                    },
                    {
                        "name": "Minimal_PDF_Editor.exe.sha256",
                        "browser_download_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V2.7.0/Minimal_PDF_Editor.exe.sha256",
                    },
                ],
            }
        ).encode("utf-8")

        def _fake_open(req, timeout=15):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            resp = mock.MagicMock()
            resp.__enter__.return_value = resp
            resp.geturl.return_value = url
            if url.endswith(".sha256"):
                resp.read.return_value = f"{companion_hash}  Minimal_PDF_Editor.exe\n".encode("utf-8")
            else:
                resp.read.return_value = release_json
            return resp

        fake_opener = mock.MagicMock()
        fake_opener.open.side_effect = _fake_open
        with mock.patch.object(updater.urllib.request, "build_opener", return_value=fake_opener):
            info = updater.fetch_latest_release("V2.6.0")
        self.assertTrue(info.is_update_available)
        self.assertEqual(info.tag_name, "V2.7.0")
        self.assertEqual(info.windows_asset_sha256, companion_hash)

    @unittest.skipUnless(
        os.environ.get("RUN_LIVE_GITHUB_TESTS"),
        "Live GitHub network test disabled by default; set RUN_LIVE_GITHUB_TESTS=1 to run.",
    )
    def test_live_github_repo_release_fetch(self):
        info = updater.fetch_latest_release("V2.4.0")
        self.assertTrue(info.tag_name.lower().startswith("v"))
        self.assertTrue(info.is_update_available)
        self.assertEqual(info.windows_asset_name, "Minimal_PDF_Editor.exe")
        self.assertTrue(info.windows_download_url.startswith("https://github.com/"))


class TestDownloadAndReplace(unittest.TestCase):
    def test_download_valid_exe_with_sha256_and_progress(self):
        fake_exe = _make_minimal_pe(b"\x90" * 200_000)
        sha = hashlib.sha256(fake_exe).hexdigest()
        progress_events = []

        routes = {
            "/Minimal_PDF_Editor.exe": (200, {"Content-Type": "application/octet-stream"}, fake_exe),
            "/html_error.exe": (200, {"Content-Type": "text/html"}, b"<html>Error 500</html>"),
            "/empty.exe": (200, {"Content-Type": "application/octet-stream"}, b""),
        }

        with tempfile.TemporaryDirectory() as tmp, _LocalTestServer(routes) as srv:
            dest = os.path.join(tmp, "dl.exe")
            res = updater.download_file_with_progress(
                f"{srv.base_url}/Minimal_PDF_Editor.exe",
                dest,
                expected_size=len(fake_exe),
                expected_sha256=sha,
                progress_callback=lambda d, t, s: progress_events.append((d, t, s)),
                allow_insecure_local=True,
            )
            self.assertEqual(res["bytes"], len(fake_exe))
            self.assertTrue(res["sha256_verified"])
            self.assertGreaterEqual(len(progress_events), 1)
            self.assertEqual(progress_events[-1][0], len(fake_exe))
            with open(dest, "rb") as f:
                self.assertEqual(f.read(), fake_exe)

            # Wrong SHA256 must fail & clean up
            bad_sha_dest = os.path.join(tmp, "bad_sha.exe")
            with self.assertRaisesRegex(updater.UpdateStepError, "SHA-256"):
                updater.download_file_with_progress(
                    f"{srv.base_url}/Minimal_PDF_Editor.exe",
                    bad_sha_dest,
                    expected_sha256="0" * 64,
                    allow_insecure_local=True,
                )
            self.assertFalse(os.path.exists(bad_sha_dest))

            # Non-PE (HTML) file must fail & clean up
            html_dest = os.path.join(tmp, "html.exe")
            with self.assertRaisesRegex(updater.UpdateStepError, "valid Windows executable"):
                updater.download_file_with_progress(
                    f"{srv.base_url}/html_error.exe",
                    html_dest,
                    expected_sha256=hashlib.sha256(b"<html>Error 500</html>").hexdigest(),
                    allow_insecure_local=True,
                )
            self.assertFalse(os.path.exists(html_dest))

            # Empty file must fail
            empty_dest = os.path.join(tmp, "empty.exe")
            with self.assertRaisesRegex(updater.UpdateStepError, "empty"):
                updater.download_file_with_progress(
                    f"{srv.base_url}/empty.exe",
                    empty_dest,
                    expected_sha256=hashlib.sha256(b"").hexdigest(),
                    allow_insecure_local=True,
                )
            self.assertFalse(os.path.exists(empty_dest))

            # Cancellation must raise UpdateCancelledError & clean up
            cancel_dest = os.path.join(tmp, "cancel.exe")
            with self.assertRaises(updater.UpdateCancelledError):
                updater.download_file_with_progress(
                    f"{srv.base_url}/Minimal_PDF_Editor.exe",
                    cancel_dest,
                    expected_sha256=sha,
                    cancel_check=lambda: True,
                    allow_insecure_local=True,
                )
            self.assertFalse(os.path.exists(cancel_dest))

            # Unsafe URL blocked
            with self.assertRaisesRegex(updater.UpdateStepError, "unsafe download URL"):
                updater.download_file_with_progress(
                    "http://evil.example.com/Minimal_PDF_Editor.exe",
                    os.path.join(tmp, "evil.exe"),
                    expected_sha256=sha,
                    allow_insecure_local=False,
                )

    def test_replace_executable_safely_and_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "Minimal_PDF_Editor.exe")
            staged = os.path.join(tmp, ".Minimal_PDF_Editor.exe.update.tmp")
            old_bytes = _make_minimal_pe(b"OLD_VERSION_BINARY")
            new_bytes = _make_minimal_pe(b"NEW_VERSION_BINARY_V2")

            with open(target, "wb") as f:
                f.write(old_bytes)
            with open(staged, "wb") as f:
                f.write(new_bytes)

            updater.replace_executable_safely(target, staged, max_wait_seconds=3.0)
            with open(target, "rb") as f:
                self.assertEqual(f.read(), new_bytes)
            self.assertFalse(os.path.exists(staged))
            self.assertFalse(os.path.exists(target + ".old.bak"))

            # Test 1: Transient failure -> rollback -> retry succeeds!
            staged_retry = os.path.join(tmp, ".staged_retry.tmp")
            retry_bytes = _make_minimal_pe(b"RETRY_SUCCEEDED")
            with open(staged_retry, "wb") as f:
                f.write(retry_bytes)

            real_replace = os.replace
            fail_once = {"done": False}

            def fail_once_on_staged(src, dst):
                if src == staged_retry and not fail_once["done"]:
                    fail_once["done"] = True
                    raise PermissionError("Transient AV lock")
                return real_replace(src, dst)

            with mock.patch("os.replace", side_effect=fail_once_on_staged):
                updater.replace_executable_safely(target, staged_retry, max_wait_seconds=2.0)

            with open(target, "rb") as f:
                self.assertEqual(f.read(), retry_bytes)

            # Test 2: Persistent failure on staged swap -> must roll back original target intact!
            staged2 = os.path.join(tmp, ".staged2.tmp")
            with open(staged2, "wb") as f:
                f.write(_make_minimal_pe(b"SHOULD_FAIL"))

            def always_fail_staged(src, dst):
                if src == staged2:
                    raise PermissionError("Simulated permanent failure during swap")
                return real_replace(src, dst)

            with mock.patch("os.replace", side_effect=always_fail_staged):
                with self.assertRaises(updater.UpdateStepError):
                    updater.replace_executable_safely(target, staged2, max_wait_seconds=0.35)

            # Original target must be restored intact by rollback!
            self.assertTrue(os.path.exists(target))
            with open(target, "rb") as f:
                self.assertEqual(f.read(), retry_bytes)

    def test_wait_for_pids_to_exit(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.35)"])
        self.assertTrue(updater.is_process_alive(proc.pid))
        ok = updater.wait_for_pids_to_exit([proc.pid], timeout_seconds=5.0)
        self.assertTrue(ok)
        self.assertFalse(updater.is_process_alive(proc.pid))
        proc.wait()

        # Timeout test on longer-running process
        proc2 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
        try:
            ok2 = updater.wait_for_pids_to_exit([proc2.pid], timeout_seconds=0.25)
            self.assertFalse(ok2)
        finally:
            proc2.terminate()
            proc2.wait(timeout=3)

    def test_clean_subprocess_env(self):
        fake_meipass = os.path.abspath(os.path.join(tempfile.gettempdir(), "_MEI99999"))
        fake_env = {
            "_PYI_APPLICATION_HOME_DIR": fake_meipass,
            "_PYI_PARENT_PROCESS_LEVEL": "1",
            "_MEIPASS2": fake_meipass,
            "QT_PLUGIN_PATH": os.path.join(fake_meipass, "PyQt6", "Qt6", "plugins"),
            "QML2_IMPORT_PATH": os.path.join(fake_meipass, "PyQt6", "Qt6", "qml"),
            "PATH": os.pathsep.join([fake_meipass, r"C:\Windows\System32"]),
            "NORMAL_VAR": "keep_me",
        }
        with mock.patch.dict(os.environ, fake_env, clear=True), mock.patch.object(
            sys, "_MEIPASS", fake_meipass, create=True
        ):
            cleaned = updater.get_clean_subprocess_env()
            self.assertNotIn("_PYI_APPLICATION_HOME_DIR", cleaned)
            self.assertNotIn("_PYI_PARENT_PROCESS_LEVEL", cleaned)
            self.assertNotIn("_MEIPASS2", cleaned)
            self.assertNotIn("QT_PLUGIN_PATH", cleaned)
            self.assertNotIn("QML2_IMPORT_PATH", cleaned)
            self.assertEqual(cleaned["PATH"], r"C:\Windows\System32")
            self.assertEqual(cleaned["NORMAL_VAR"], "keep_me")

    def test_parse_startup_args(self):
        r1 = app_main.parse_startup_args(["app.exe", "--updater", r"C:\Temp Dir\manifest.json"])
        self.assertEqual(r1["mode"], "updater")
        self.assertEqual(r1["manifest_path"], r"C:\Temp Dir\manifest.json")

        r2 = app_main.parse_startup_args(
            [
                "app.exe",
                "--restore-session",
                r"C:\AppData\sess",
                "--update-ack",
                r"C:\Temp\ack.flag",
                "--cleanup-updater",
                r"C:\Temp\run_1",
            ]
        )
        self.assertEqual(r2["mode"], "editor")
        self.assertEqual(r2["restore_session"], r"C:\AppData\sess")
        self.assertEqual(r2["update_ack"], r"C:\Temp\ack.flag")
        self.assertEqual(r2["cleanup_updater"], r"C:\Temp\run_1")
        self.assertEqual(r2["positional"], [])

        r3 = app_main.parse_startup_args(["app.exe", r"C:\My", r"Folder\doc.pdf"])
        self.assertEqual(r3["mode"], "editor")
        self.assertEqual(r3["positional"], [r"C:\My", r"Folder\doc.pdf"])


class TestUpdateCheckDialogUI(unittest.TestCase):
    def setUp(self):
        _get_qapp()

    def test_dialog_update_available_windows_frozen(self):
        payload = json.dumps(
            {
                "tag_name": "V2.6.0",
                "name": "V2.6.0",
                "html_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/tag/V2.6.0",
                "body": "Bug fixes and updater",
                "assets": [
                    {
                        "name": "Minimal_PDF_Editor.exe",
                        "browser_download_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V2.6.0/Minimal_PDF_Editor.exe",
                        "size": 65000000,
                        "digest": "sha256:" + ("c" * 64),
                    }
                ],
            }
        ).encode("utf-8")

        with _LocalTestServer({"/latest": (200, {}, payload)}) as srv:
            dlg = updater.UpdateCheckDialog(
                None,
                current_version="V2.5.0",
                build_number=61,
                platform_system="Windows",
                is_frozen=True,
                api_url=f"{srv.base_url}/latest",
                allow_insecure_local=True,
            )
            self.assertTrue(_process_events_until(lambda: dlg.release_info is not None))
            self.assertIn("V2.5.0", dlg.lbl_current_val.text())
            self.assertEqual(dlg.lbl_latest_val.text(), "V2.6.0")
            self.assertFalse(dlg.btn_update.isHidden())
            self.assertTrue(dlg.btn_update.isEnabled())

            # Test Show on GitHub button opens release page
            with mock.patch.object(updater, "open_url_in_browser") as mock_open:
                dlg.btn_github.click()
                mock_open.assert_called_once_with(
                    "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/tag/V2.6.0"
                )

            # Clicking Update sets update_requested=True
            dlg.btn_update.click()
            self.assertTrue(dlg.update_requested)
            dlg.close()

    def test_dialog_windows_non_frozen_disables_update_button(self):
        payload = json.dumps(
            {
                "tag_name": "V2.6.0",
                "html_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/tag/V2.6.0",
                "assets": [
                    {
                        "name": "Minimal_PDF_Editor.exe",
                        "browser_download_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V2.6.0/Minimal_PDF_Editor.exe",
                        "size": 65000000,
                        "digest": "sha256:" + ("c" * 64),
                    }
                ],
            }
        ).encode("utf-8")

        with _LocalTestServer({"/latest": (200, {}, payload)}) as srv:
            dlg = updater.UpdateCheckDialog(
                None,
                current_version="V2.5.0",
                build_number=61,
                platform_system="Windows",
                is_frozen=False,
                api_url=f"{srv.base_url}/latest",
                allow_insecure_local=True,
            )
            self.assertTrue(_process_events_until(lambda: dlg.release_info is not None))
            self.assertFalse(dlg.btn_update.isHidden())
            self.assertFalse(dlg.btn_update.isEnabled())
            dlg.close()

    def test_dialog_linux_hides_update_button(self):
        payload = json.dumps(
            {
                "tag_name": "V2.6.0",
                "html_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/tag/V2.6.0",
                "assets": [
                    {
                        "name": "Minimal_PDF_Editor.exe",
                        "browser_download_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V2.6.0/Minimal_PDF_Editor.exe",
                        "digest": "sha256:" + ("c" * 64),
                    }
                ],
            }
        ).encode("utf-8")

        with _LocalTestServer({"/latest": (200, {}, payload)}) as srv:
            dlg = updater.UpdateCheckDialog(
                None,
                current_version="V2.5.0",
                build_number=61,
                platform_system="Linux",
                is_frozen=True,
                api_url=f"{srv.base_url}/latest",
                allow_insecure_local=True,
            )
            self.assertTrue(_process_events_until(lambda: dlg.release_info is not None))
            self.assertTrue(dlg.btn_update.isHidden())
            dlg.close()

    def test_dialog_up_to_date_and_error(self):
        payload = json.dumps(
            {
                "tag_name": "V2.5.0",
                "html_url": "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/tag/V2.5.0",
                "assets": [],
            }
        ).encode("utf-8")

        with _LocalTestServer({"/latest": (200, {}, payload), "/fail": (500, {}, b"err")}) as srv:
            dlg = updater.UpdateCheckDialog(
                None,
                current_version="V2.5.0",
                build_number=61,
                platform_system="Windows",
                is_frozen=True,
                api_url=f"{srv.base_url}/latest",
                allow_insecure_local=True,
            )
            self.assertTrue(_process_events_until(lambda: dlg.release_info is not None))
            self.assertTrue(dlg.btn_update.isHidden())
            dlg.btn_ok.click()
            self.assertFalse(dlg.update_requested)
            dlg.close()

            dlg_err = updater.UpdateCheckDialog(
                None,
                current_version="V2.5.0",
                build_number=61,
                platform_system="Windows",
                is_frozen=True,
                api_url=f"{srv.base_url}/fail",
                allow_insecure_local=True,
            )
            self.assertTrue(_process_events_until(lambda: dlg_err.lbl_latest_val.text() == "Unavailable"))
            self.assertTrue(dlg_err.btn_update.isHidden())
            with mock.patch.object(updater, "open_url_in_browser") as mock_open:
                dlg_err.btn_github.click()
                mock_open.assert_called_once_with(updater.GITHUB_REPO_URL)
            dlg_err.close()


class TestSessionCaptureAndRestore(unittest.TestCase):
    def setUp(self):
        _get_qapp()

    def test_full_pdf_editing_state_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf_path = os.path.join(tmp, "contract_draft.pdf")
            with open(pdf_path, "wb") as f:
                f.write(_create_sample_pdf_bytes())

            ed1 = app_main.PDFEditor(skip_first_run=True)
            ed1.open_pdf_file(pdf_path)
            ed1.session_save_dir = tmp

            # 1. Text item with custom styling
            ed1.save_to_history()
            txt = app_main.MovableTextItem(
                "Approved by QA",
                font_size=18,
                letter_spacing=1.5,
                font_family="Arial",
                bold=True,
                italic=True,
                underline=True,
            )
            txt.setDefaultTextColor(QColor(200, 30, 40))
            txt.setPos(120, 180)
            txt.setScale(1.3)
            txt.setRotation(15.0)
            ed1.scene.addItem(txt)

            # 2. Highlight with comment
            ed1.save_to_history()
            hl = app_main.HighlightItem(QRectF(0, 0, 180, 32), QColor(255, 220, 0))
            hl.setPos(80, 260)
            ed1.scene.addItem(hl)
            hl.set_comment("Check clause 4 carefully")

            # 3. Shape (filled rect)
            ed1.save_to_history()
            rect_item = app_main.MovablePixmapItem(QPixmap(60, 60), item_type="rect")
            rect_item.color = QColor(10, 120, 210)
            rect_item.filled = True
            rect_item.border_width = 4
            rect_item.redraw()
            rect_item.setScaleXY(1.5, 0.8)
            rect_item.setPos(220, 340)
            ed1.scene.addItem(rect_item)

            # 4. Brush drawing
            ed1.save_to_history()
            brush = app_main.MovablePixmapItem(QPixmap(), item_type="brush")
            brush.color = QColor(0, 160, 80)
            brush.border_width = 5
            brush.drawing_points = [(10.0, 10.0), (50.0, 40.0), (140.0, 95.0)]
            brush.redraw()
            brush.setPos(300, 420)
            ed1.scene.addItem(brush)

            # 5. Embedded image item
            img = QImage(24, 16, QImage.Format.Format_ARGB32)
            img.fill(QColor(255, 0, 128))
            img_item = app_main.MovablePixmapItem(QPixmap.fromImage(img), item_type="image")
            img_item.setPos(400, 500)
            ed1.scene.addItem(img_item)

            # 6. Modify PDF pages in memory (add a blank 3rd page)
            ed1.save_to_history()
            temp_doc = fitz.open("pdf", ed1.original_pdf_bytes)
            temp_doc.new_page(pno=2, width=595, height=842)
            ed1.original_pdf_bytes = temp_doc.tobytes()
            temp_doc.close()
            ed1.doc = fitz.open("pdf", ed1.original_pdf_bytes)
            saved_state_json = ed1.get_state()
            ed1.load_pdf()
            ed1.restore_state(saved_state_json)

            # Create 1 redo entry too
            ed1.save_to_history()
            extra_txt = app_main.MovableTextItem("Temporary")
            extra_txt.setPos(50, 50)
            ed1.scene.addItem(extra_txt)
            ed1.undo()  # moves "Temporary" to redo_stack

            # Configure toolbar & search state
            ed1.view_zoom = 1.44
            ed1.apply_zoom()
            ed1.mark_color = QColor(12, 34, 56)
            ed1.highlight_color = QColor(100, 200, 50)
            ed1.shape_filled = True
            ed1.shape_border_width = 5.5
            ed1.last_scales["text"] = 1.35
            ed1.search_input.setText("Invoice")
            _process_events_until(lambda: len(ed1.search_matches) >= 1, timeout=2.0)

            orig_undo_len = len(ed1.undo_stack)
            orig_redo_len = len(ed1.redo_stack)
            self.assertGreaterEqual(orig_undo_len, 4)
            self.assertEqual(orig_redo_len, 1)

            session_dir = os.path.join(tmp, "session")
            updater.capture_editor_session(ed1, session_dir)

            # Deduplicated PDF blobs: only 2 distinct PDFs (2-page original + 3-page modified)
            pdf_blobs = os.listdir(os.path.join(session_dir, "pdfs"))
            self.assertEqual(len(pdf_blobs), 2)

            # Restore into a completely fresh PDFEditor instance
            ed2 = app_main.PDFEditor(skip_first_run=True)
            self.assertTrue(updater.restore_editor_session(ed2, session_dir))

            self.assertIsNotNone(ed2.doc)
            self.assertEqual(len(ed2.doc), 3)
            self.assertEqual(ed2.original_filename, "contract_draft")
            self.assertEqual(ed2.current_pdf_dir, tmp)
            self.assertEqual(ed2.session_save_dir, tmp)
            self.assertAlmostEqual(ed2.view_zoom, 1.44, places=3)
            self.assertEqual(ed2.mark_color.getRgb()[:3], (12, 34, 56))
            self.assertEqual(ed2.highlight_color.getRgb()[:3], (100, 200, 50))
            self.assertTrue(ed2.shape_filled)
            self.assertAlmostEqual(ed2.shape_border_width, 5.5, places=2)
            self.assertAlmostEqual(ed2.last_scales["text"], 1.35, places=2)
            self.assertEqual(ed2.search_input.text(), "Invoice")
            self.assertGreaterEqual(len(ed2.search_matches), 1)
            self.assertEqual(len(ed2.undo_stack), orig_undo_len)
            self.assertEqual(len(ed2.redo_stack), orig_redo_len)

            # Verify every item restored accurately
            restored_texts = [i for i in ed2.scene.items() if isinstance(i, app_main.MovableTextItem)]
            self.assertEqual(len(restored_texts), 1)
            rt = restored_texts[0]
            self.assertEqual(rt.toPlainText(), "Approved by QA")
            self.assertEqual(rt.font_family, "Arial")
            self.assertTrue(rt.font_bold)
            self.assertTrue(rt.font_italic)
            self.assertTrue(rt.font_underline)
            self.assertAlmostEqual(rt.letter_spacing, 1.5, places=2)
            self.assertAlmostEqual(rt.rotation(), 15.0, places=2)

            restored_hls = [i for i in ed2.scene.items() if isinstance(i, app_main.HighlightItem)]
            self.assertEqual(len(restored_hls), 1)
            self.assertEqual(restored_hls[0].comment_text, "Check clause 4 carefully")
            self.assertIsNotNone(restored_hls[0].comment_box)

            restored_brushes = [
                i
                for i in ed2.scene.items()
                if isinstance(i, app_main.MovablePixmapItem) and i.type_str == "brush"
            ]
            self.assertEqual(len(restored_brushes), 1)
            self.assertEqual(len(restored_brushes[0].drawing_points), 3)
            self.assertGreater(restored_brushes[0].boundingRect().width(), 130)

            restored_imgs = [
                i
                for i in ed2.scene.items()
                if isinstance(i, app_main.MovablePixmapItem) and i.type_str == "image"
            ]
            self.assertEqual(len(restored_imgs), 1)
            self.assertEqual(restored_imgs[0].pixmap().width(), 24)
            self.assertEqual(restored_imgs[0].pixmap().height(), 16)

            # Verify Redo still works after restoration!
            ed2.redo()
            restored_texts_after_redo = [
                i for i in ed2.scene.items() if isinstance(i, app_main.MovableTextItem)
            ]
            self.assertEqual(len(restored_texts_after_redo), 2)

            ed1.close()
            ed2.close()

    def test_empty_editor_session_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            ed1 = app_main.PDFEditor(skip_first_run=True)
            ed1.view_zoom = 1.25
            ed1.apply_zoom()
            ed1.shape_filled = True

            session_dir = os.path.join(tmp, "empty_session")
            updater.capture_editor_session(ed1, session_dir)

            ed2 = app_main.PDFEditor(skip_first_run=True)
            self.assertTrue(updater.restore_editor_session(ed2, session_dir))
            self.assertIsNone(ed2.doc)
            self.assertAlmostEqual(ed2.view_zoom, 1.25, places=3)
            self.assertTrue(ed2.shape_filled)

            ed1.close()
            ed2.close()


class TestAutoUpdateWindowPipeline(unittest.TestCase):
    def setUp(self):
        _get_qapp()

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

            # Real short-lived child process acting as the "closing main app"
            dummy_app = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.3)"])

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
                win = updater.AutoUpdateWindow(manifest, auto_close_ms=-1)
                win.show()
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
                dummy_app.wait()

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

            win = updater.AutoUpdateWindow(manifest, auto_close_ms=-1)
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
                    win = updater.AutoUpdateWindow(manifest, auto_close_ms=-1)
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
        ed = app_main.PDFEditor(skip_first_run=True)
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
        ed = app_main.PDFEditor(skip_first_run=True)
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
            dlg = updater.UpdateCheckDialog(
                None,
                current_version="V2.5.0",
                build_number=61,
                platform_system="Windows",
                is_frozen=True,
                api_url=f"{srv.base_url}/slow",
                allow_insecure_local=True,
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
                win = updater.AutoUpdateWindow(manifest, auto_close_ms=150)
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

            ed1 = app_main.PDFEditor(skip_first_run=True)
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

            ed2 = app_main.PDFEditor(skip_first_run=True)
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
            ed3 = app_main.PDFEditor(skip_first_run=True)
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
                win = updater.AutoUpdateWindow(manifest, auto_close_ms=-1)
                win.show()
                self.assertTrue(_process_events_until(lambda: win._finished, timeout=10.0))
                self.assertEqual(win.step_rows[3].state, "done")
                self.assertIn("could not be restored", win.step_rows[3].lbl_detail.text())
                win.close()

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
                win = updater.AutoUpdateWindow(manifest, auto_close_ms=-1)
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

    def test_prepare_and_launch_reenables_editor_on_timeout(self):
        """Editor is disabled during updater handoff and re-enabled cleanly if updater fails to signal ready."""
        ed = app_main.PDFEditor(skip_first_run=True)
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
                win = updater.AutoUpdateWindow(manifest, auto_close_ms=-1)
                win.show()
                self.assertTrue(
                    _process_events_until(
                        lambda: send_started.is_set() and win.step_rows[1].state == "active",
                        timeout=5.0,
                    )
                )

                # Press Escape during Step 2 (download)
                esc_ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
                QApplication.sendEvent(win, esc_ev)
                _get_qapp().processEvents()

                # Window MUST remain visible while cancelling (not silently rejected/closed)
                self.assertTrue(win.isVisible())
                self.assertEqual(win.lbl_footer_status.text(), "Cancelling update...")
                self.assertFalse(win.btn_cancel_or_close.isEnabled())

                # Second Escape while still cancelling must also keep the window open
                esc_ev2 = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
                QApplication.sendEvent(win, esc_ev2)
                _get_qapp().processEvents()
                self.assertTrue(win.isVisible())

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
                win = updater.AutoUpdateWindow(manifest, auto_close_ms=-1)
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
                win2 = updater.AutoUpdateWindow(manifest, auto_close_ms=-1)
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
                    win = updater.AutoUpdateWindow(manifest, auto_close_ms=-1)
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
                win = updater.AutoUpdateWindow(manifest, auto_close_ms=-1)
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

                    # 3. Genuine Windows WM_CLOSE (spontaneous window X click) -> must be ignored
                    if sys.platform == "win32":
                        import ctypes

                        WM_CLOSE = 0x0010
                        ctypes.windll.user32.SendMessageW(int(win.winId()), WM_CLOSE, 0, 0)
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
                    win = updater.AutoUpdateWindow(manifest, auto_close_ms=-1)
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
                win = updater.AutoUpdateWindow(manifest, auto_close_ms=-1)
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
                    win = updater.AutoUpdateWindow(manifest, auto_close_ms=-1)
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
                win = updater.AutoUpdateWindow(manifest, auto_close_ms=-1)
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
                    win = updater.AutoUpdateWindow(manifest, auto_close_ms=-1)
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
                    _get_qapp().processEvents()

                    self.assertTrue(win.isVisible())
                    self.assertEqual(win.lbl_footer_status.text(), "Cancelling update...")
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


class TestAuditSecurityAndReliabilityRegressions(unittest.TestCase):
    """Regression suite for audit findings UPD-01..UPD-18 and TST-04."""

    def setUp(self):
        _get_qapp()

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
                win = updater.AutoUpdateWindow(manifest, auto_close_ms=-1)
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
            ed = app_main.PDFEditor(skip_first_run=True)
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

            dlg = updater.UpdateCheckDialog(
                None,
                current_version="V2.6.0",
                build_number=71,
                platform_system="Windows",
                is_frozen=True,
                api_url=f"{srv.base_url}/latest_no_digest",
                allow_insecure_local=True,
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
            ed = app_main.PDFEditor(skip_first_run=True)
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

    def test_upd09_pid_reuse_detected_via_creation_time(self):
        """UPD-09: Recycled PID with different creation timestamp is treated as exited rather than stalling."""
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            real_ct = updater.get_process_creation_time(proc.pid)
            if sys.platform == "win32" and real_ct is not None:
                stale_identity = [{"pid": proc.pid, "create_time": real_ct - 1000, "image_path": None}]
                ok = updater.wait_for_pids_to_exit(stale_identity, timeout_seconds=1.0, poll_interval=0.05)
                self.assertTrue(ok)
        finally:
            proc.terminate()
            proc.wait(timeout=5)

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
                win = updater.AutoUpdateWindow(manifest, auto_close_ms=-1)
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
            ed = app_main.PDFEditor(skip_first_run=True)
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
            dlg = updater.UpdateCheckDialog(
                None,
                current_version="V2.6.0",
                build_number=71,
                platform_system="Windows",
                is_frozen=True,
                api_url=f"{srv.base_url}/unparseable",
                allow_insecure_local=True,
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
    unittest.main(verbosity=2)
