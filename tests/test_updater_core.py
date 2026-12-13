import hashlib
import json
import os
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
    _make_minimal_pe,
    app_main,
    updater,
)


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
        cdn_url = "https://objects.githubusercontent.com/github-production-release-asset/foo.exe"
        # UPD-02: CDN hosts are allowed only on redirect hops (allow_cdn_hosts=True), not as initial URLs
        self.assertFalse(updater.is_safe_github_url(cdn_url))
        self.assertTrue(updater.is_safe_github_url(cdn_url, allow_cdn_hosts=True))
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
        # Deterministic child process: exits promptly when its stdin pipe is closed
        proc = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"],
            stdin=subprocess.PIPE,
        )
        closer = None
        try:
            self.assertTrue(updater.is_process_alive(proc.pid))
            closer = threading.Timer(0.15, proc.stdin.close)
            closer.start()
            ok = updater.wait_for_pids_to_exit([proc.pid], timeout_seconds=5.0)
            self.assertTrue(ok)
            self.assertFalse(updater.is_process_alive(proc.pid))
        finally:
            if closer is not None:
                closer.cancel()
                closer.join(timeout=2.0)
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=5)

        # Timeout test on longer-running process
        proc2 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            ok2 = updater.wait_for_pids_to_exit([proc2.pid], timeout_seconds=0.25)
            self.assertFalse(ok2)
        finally:
            if proc2.poll() is None:
                proc2.terminate()
            proc2.wait(timeout=5)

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


if __name__ == "__main__":
    unittest.main()
