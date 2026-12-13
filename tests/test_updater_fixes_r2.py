import hashlib
import http.client
import io
import json
import os
import shutil
import socket
import ssl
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
from PyQt6.QtCore import QRectF, QSettings
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import QApplication, QMessageBox


def _make_encrypted_pdf(password: str, text: str = "Confidential Ledger") -> bytes:
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((72, 72), text, fontsize=14)
    raw = doc.tobytes(
        encryption=fitz.PDF_ENCRYPT_AES_256,
        user_pw=password,
        owner_pw=password,
        permissions=fitz.PDF_PERM_PRINT,
    )
    doc.close()
    return raw


class TestUpdaterRound2SecurityAndValidation(unittest.TestCase):
    def setUp(self):
        _get_qapp()
        self.addCleanup(_env_isolation.reset_isolated_qsettings)

    def test_r2_upd01_manifest_blocks_mixed_slash_unc_device_ads_and_control_chars(self):
        """R2-UPD-01: Reject mixed-slash UNC/device paths, NTFS ADS, and control chars in manifest paths."""
        good_url = "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V2.7.0/Minimal_PDF_Editor.exe"
        bad_targets = [
            r"/\attacker\share\evil.exe",
            r"\/attacker/share/evil.exe",
            r"/\?\C:\Windows\System32\cmd.exe",
            r"\/?\C:\Windows\System32\cmd.exe",
            r"/\.\C:\Windows\System32\cmd.exe",
            r"\/./C:/Windows/System32/cmd.exe",
            r"C:\Apps\Minimal_PDF_Editor.exe:stream.exe",
            "C:\\Apps\\Minimal_PDF_Editor\r\n.exe",
            "C:\\Apps\\Minimal_PDF_Editor\t.exe",
            "\nC:\\Apps\\Minimal_PDF_Editor.exe",
        ]
        for bad in bad_targets:
            with self.assertRaises(ValueError, msg=f"Should reject target_exe={bad!r}"):
                updater.validate_updater_manifest(
                    {"target_exe": bad, "download_url": good_url},
                    strict_paths=True,
                )

        # Control chars in auxiliary manifest paths must also be rejected
        for key in ("ready_file", "ack_file", "updater_dir", "session_dir"):
            with self.assertRaises(ValueError, msg=f"Should reject control char in {key}"):
                updater.validate_updater_manifest(
                    {
                        "target_exe": r"C:\Apps\Minimal_PDF_Editor.exe",
                        "download_url": good_url,
                        key: "C:\\Temp\\bad\r\npath",
                    },
                    strict_paths=False,
                )

        # Legitimate path with outer spaces still succeeds cleanly
        with tempfile.TemporaryDirectory() as tmp:
            legit = os.path.join(tmp, "Minimal_PDF_Editor.exe")
            sanitized = updater.validate_updater_manifest(
                {"target_exe": f"  {legit}  ", "download_url": good_url},
                strict_paths=False,
            )
            self.assertEqual(sanitized["target_exe"], legit)

    def test_r2_upd03_url_allowlist_blocks_semicolon_params_crlf_spaces_and_quotes(self):
        """R2-UPD-03: Block urlparse ;params bypass, leading/trailing control chars, spaces, and quotes."""
        blocked = [
            "https://github.com/FlueschPluesch/minimal_pdf_editor;%2f..%2f..%2fattacker%2fmalware",
            "https://github.com/FlueschPluesch/minimal_pdf_editor;evil",
            "https://github.com/FlueschPluesch/minimal_pdf_editor;foo%5c..%00",
            "https://api.github.com/repos/FlueschPluesch/minimal_pdf_editor;evil",
            "\r\nhttps://github.com/FlueschPluesch/minimal_pdf_editor/releases\r\n",
            "\thttps://github.com/FlueschPluesch/minimal_pdf_editor/releases\t",
            " https://github.com/FlueschPluesch/minimal_pdf_editor/releases",
            "https://github.com/FlueschPluesch/minimal_pdf_editor/releases ",
            "https://github.com/FlueschPluesch/minimal_pdf_editor/releases HTTP/1.1",
            'https://github.com/FlueschPluesch/minimal_pdf_editor/releases" --flag',
            "https://github.com/FlueschPluesch/minimal_pdf_editor/releases' --flag",
            "https://github.com/FlueschPluesch/minimal_pdf_editor/releases<tag>",
        ]
        for bad in blocked:
            self.assertFalse(updater.is_safe_github_url(bad), f"Expected blocked: {bad!r}")

        # Legitimate GitHub URLs (including percent-encoded %20 and :443) remain allowed
        allowed = [
            "https://github.com/FlueschPluesch/minimal_pdf_editor/releases",
            "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V2.6.0/Minimal%20PDF%20Editor.exe",
            "https://github.com:443/FlueschPluesch/minimal_pdf_editor/releases/tag/V2.6.0",
            "https://api.github.com/repos/FlueschPluesch/minimal_pdf_editor/releases/latest",
        ]
        for good in allowed:
            self.assertTrue(updater.is_safe_github_url(good), f"Expected allowed: {good!r}")


class TestUpdaterRound2DownloadCancellation(unittest.TestCase):
    def test_r2_upd04_keepalive_empty_response_fails_immediately_as_empty(self):
        """R2-UPD-04: HTTP/1.1 Keep-Alive Content-Length: 0 reports empty immediately instead of hanging to timeout."""
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.settimeout(5.0)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        stop_ev = threading.Event()

        def _serve():
            conn = None
            try:
                conn, _ = srv.accept()
                conn.recv(4096)
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: keep-alive\r\n\r\n")
                stop_ev.wait(timeout=5.0)
            except OSError:
                pass
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except OSError:
                        pass

        t = threading.Thread(target=_serve, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                dest = os.path.join(tmp, "empty.exe")
                t0 = time.monotonic()
                with self.assertRaisesRegex(updater.UpdateStepError, "empty"):
                    updater.download_file_with_progress(
                        f"http://127.0.0.1:{port}/empty.exe",
                        dest,
                        allow_insecure_local=True,
                        require_sha256=False,
                        timeout=5,
                    )
                self.assertLess(time.monotonic() - t0, 1.5)
        finally:
            stop_ev.set()
            try:
                srv.close()
            except OSError:
                pass
            t.join(timeout=3.0)

    def test_r2_upd04_chunked_header_stall_cancels_promptly_and_chunked_normal_succeeds(self):
        """R2-UPD-04: Stalled chunked header cancels promptly (<2s), while valid chunked downloads succeed."""
        # 1. Stalled mid-chunk-header cancels promptly
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.settimeout(5.0)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        stop_ev = threading.Event()

        def _serve_stall():
            conn = None
            try:
                conn, _ = srv.accept()
                conn.recv(4096)
                conn.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nMZ123\r\n")
                time.sleep(0.05)
                conn.sendall(b"10")  # incomplete chunk header followed by stall
                stop_ev.wait(timeout=6.0)
            except OSError:
                pass
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except OSError:
                        pass

        t_stall = threading.Thread(target=_serve_stall, daemon=True)
        t_stall.start()
        cancelled = threading.Event()
        timer = threading.Timer(0.25, cancelled.set)
        timer.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                dest = os.path.join(tmp, "chunk_stall.exe")
                t0 = time.monotonic()
                with self.assertRaises(updater.UpdateCancelledError):
                    updater.download_file_with_progress(
                        f"http://127.0.0.1:{port}/chunked.exe",
                        dest,
                        cancel_check=cancelled.is_set,
                        allow_insecure_local=True,
                        require_sha256=False,
                        timeout=10,
                    )
                self.assertLess(time.monotonic() - t0, 2.0)
                self.assertFalse(os.path.exists(dest))
        finally:
            timer.cancel()
            stop_ev.set()
            try:
                srv.close()
            except OSError:
                pass
            t_stall.join(timeout=3.0)

        # 2. Normal multi-chunk download completes intact
        payload = _make_minimal_pe(b"CHUNKED_OK_" * 1000)
        sha = hashlib.sha256(payload).hexdigest()
        srv2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv2.settimeout(5.0)
        srv2.bind(("127.0.0.1", 0))
        srv2.listen(1)
        port2 = srv2.getsockname()[1]

        def _serve_ok():
            conn = None
            try:
                conn, _ = srv2.accept()
                conn.recv(4096)
                conn.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
                mid = len(payload) // 2
                for part in (payload[:mid], payload[mid:]):
                    conn.sendall(f"{len(part):x}\r\n".encode("ascii") + part + b"\r\n")
                conn.sendall(b"0\r\n\r\n")
            except OSError:
                pass
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except OSError:
                        pass

        t_ok = threading.Thread(target=_serve_ok, daemon=True)
        t_ok.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                dest2 = os.path.join(tmp, "chunk_ok.exe")
                res = updater.download_file_with_progress(
                    f"http://127.0.0.1:{port2}/chunked.exe",
                    dest2,
                    expected_sha256=sha,
                    allow_insecure_local=True,
                    timeout=5,
                )
                self.assertEqual(res["bytes"], len(payload))
                self.assertTrue(res["sha256_verified"])
        finally:
            try:
                srv2.close()
            except OSError:
                pass
            t_ok.join(timeout=3.0)

    def test_r2_upd04_mock_non_socket_stream_still_supported(self):
        """R2-UPD-04: Non-socket file-like mocked responses fall back cleanly to resp.read()."""
        payload = _make_minimal_pe(b"MOCK_STREAM_OK")
        sha = hashlib.sha256(payload).hexdigest()

        class _FakeResp:
            def __init__(self, data: bytes, url: str):
                self._bio = io.BytesIO(data)
                self._url = url
                self.headers = {"Content-Length": str(len(data))}

            def geturl(self):
                return self._url

            def read(self, n=-1):
                return self._bio.read(n)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self._bio.close()

        url = "https://github.com/FlueschPluesch/minimal_pdf_editor/releases/download/V2.7.0/Minimal_PDF_Editor.exe"
        fake_opener = mock.MagicMock()
        fake_opener.open.return_value = _FakeResp(payload, url)
        with tempfile.TemporaryDirectory() as tmp, mock.patch("urllib.request.build_opener", return_value=fake_opener):
            dest = os.path.join(tmp, "mock.exe")
            res = updater.download_file_with_progress(url, dest, expected_size=len(payload), expected_sha256=sha)
            self.assertEqual(res["bytes"], len(payload))
            self.assertTrue(res["sha256_verified"])

    def test_r2_upd04_tls_partial_record_stall_cancels_promptly(self):
        """R2-UPD-04: Real TLS SSLSocket partial-record stall cancels promptly (<2s) via non-blocking SSLWantReadError."""
        openssl_exe = shutil.which("openssl")
        if not openssl_exe and sys.platform == "win32":
            for cand in (
                r"C:\Program Files\Git\usr\bin\openssl.exe",
                r"C:\Program Files\Git\mingw64\bin\openssl.exe",
            ):
                if os.path.isfile(cand):
                    openssl_exe = cand
                    break
        if not openssl_exe:
            self.skipTest("openssl binary not available for loopback TLS test")

        with tempfile.TemporaryDirectory() as td:
            cert = os.path.join(td, "cert.pem")
            key = os.path.join(td, "key.pem")
            subprocess.run(
                [
                    openssl_exe, "req", "-x509", "-newkey", "rsa:2048",
                    "-keyout", key, "-out", cert, "-days", "1", "-nodes", "-subj", "/CN=127.0.0.1",
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
            )
            s_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            s_ctx.load_cert_chain(cert, key)
            c_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            c_ctx.check_hostname = False
            c_ctx.verify_mode = ssl.CERT_NONE

            srv = socket.socket()
            srv.settimeout(5.0)
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)
            srv_port = srv.getsockname()[1]

            proxy = socket.socket()
            proxy.settimeout(5.0)
            proxy.bind(("127.0.0.1", 0))
            proxy.listen(1)
            proxy_port = proxy.getsockname()[1]
            stop_ev = threading.Event()
            stall_next_read = threading.Event()
            send_second_record = threading.Event()

            def _run_srv():
                c = None
                tc = None
                try:
                    c, _ = srv.accept()
                    tc = s_ctx.wrap_socket(c, server_side=True)
                    tc.recv(4096)
                    tc.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 20000\r\n\r\n" + b"A" * 100)
                    # Wait deterministically until the client has consumed the first 100-byte chunk
                    if send_second_record.wait(timeout=5.0) and not stop_ev.is_set():
                        tc.sendall(b"B" * 10000)
                    stop_ev.wait(timeout=6.0)
                except OSError:
                    pass
                finally:
                    for sock_obj in (tc, c):
                        if sock_obj is not None:
                            try:
                                sock_obj.close()
                            except OSError:
                                pass

            def _run_proxy():
                cli = None
                s = None
                t_c2s = None
                try:
                    cli, _ = proxy.accept()
                    s = socket.create_connection(("127.0.0.1", srv_port), timeout=5.0)
                    s.settimeout(None)

                    def _c2s():
                        try:
                            while d := cli.recv(4096):
                                s.sendall(d)
                        except OSError:
                            pass

                    t_c2s = threading.Thread(target=_c2s, daemon=True)
                    t_c2s.start()
                    while d := s.recv(65536):
                        if stall_next_read.is_set():
                            # Forward only a 20-byte prefix of the 10KB TLS record (incomplete record) then stall
                            cli.sendall(d[: min(20, len(d))])
                            stop_ev.wait(timeout=6.0)
                            break
                        cli.sendall(d)
                except OSError:
                    pass
                finally:
                    for sock_obj in (cli, s):
                        if sock_obj is not None:
                            try:
                                sock_obj.close()
                            except OSError:
                                pass
                    if t_c2s is not None:
                        t_c2s.join(timeout=2.0)

            t_srv = threading.Thread(target=_run_srv, daemon=True)
            t_proxy = threading.Thread(target=_run_proxy, daemon=True)
            t_srv.start()
            t_proxy.start()

            conn = http.client.HTTPSConnection("127.0.0.1", proxy_port, timeout=10.0, context=c_ctx)
            cancelled = threading.Event()
            timer = threading.Timer(0.3, cancelled.set)
            try:
                conn.request("GET", "/file.exe")
                resp = conn.getresponse()
                raw_sock = resp.fp.raw._sock
                from updater.download_replace import _read_http_chunk_cancellable

                c1 = _read_http_chunk_cancellable(resp, raw_sock, 65536, 10.0, 0.2, time.monotonic(), cancelled.is_set)
                self.assertEqual(len(c1), 100)

                # Arm deterministic partial-record stall BEFORE releasing the second 10KB TLS record
                stall_next_read.set()
                send_second_record.set()
                timer.start()
                t0 = time.monotonic()
                with self.assertRaises(updater.UpdateCancelledError):
                    _read_http_chunk_cancellable(resp, raw_sock, 65536, 10.0, 0.2, time.monotonic(), cancelled.is_set)
                self.assertLess(time.monotonic() - t0, 2.0)
            finally:
                timer.cancel()
                stop_ev.set()
                send_second_record.set()
                conn.close()
                for sock_obj in (proxy, srv):
                    try:
                        sock_obj.close()
                    except OSError:
                        pass
                t_proxy.join(timeout=3.0)
                t_srv.join(timeout=3.0)


class TestUpdaterRound2SessionEncryptionAndCleanup(unittest.TestCase):
    def setUp(self):
        _get_qapp()
        self.addCleanup(_env_isolation.reset_isolated_qsettings)

    def test_r2_upd02_encrypted_session_stores_zero_plaintext_and_roundtrips_metadata(self):
        """R2-UPD-02 + R2-PDF-05: Encrypted PDF session hides all text/annotations/comments/history/search in session_state.enc.pdf."""
        pw = "VaultSecret#2026"
        secret_pdf_text = "TOP_SECRET_ACCOUNT_99887766"
        secret_note = "CONFIDENTIAL_ANNOTATION_XYZ"
        secret_comment = "PRIVATE_HIGHLIGHT_COMMENT_ABC"
        secret_search = "ACCOUNT_9988"

        enc_bytes = _make_encrypted_pdf(pw, text=secret_pdf_text)
        with tempfile.TemporaryDirectory() as tmp:
            pdf_path = os.path.join(tmp, "vault.pdf")
            with open(pdf_path, "wb") as f:
                f.write(enc_bytes)

            ed1 = app_main.PDFEditor(skip_first_run=True)
            self.addCleanup(_destroy_widget, ed1)

            def _auth_ed1(d, *args, **kwargs):
                rc = d.authenticate(pw)
                if rc:
                    ed1._last_auth_password = pw
                    ed1._last_auth_level = rc
                return bool(rc)

            with mock.patch.object(ed1, "_authenticate_pdf_doc", side_effect=_auth_ed1):
                self.assertTrue(ed1.open_pdf_file(pdf_path))
            # Simulate user-only restricted auth level (R2-PDF-05 contract)
            ed1.pdf_auth_level = 2
            ed1.pdf_owner_only_encrypted = False

            # Add confidential text, highlight+comment, and run Edit PDF (extracting PDF text into scene items)
            txt = app_main.MovableTextItem(secret_note, font_size=14)
            txt.setPos(100, 120)
            ed1.scene.addItem(txt)
            hl = app_main.HighlightItem(QRectF(0, 0, 120, 24), QColor(255, 235, 0))
            hl.setPos(80, 160)
            ed1.scene.addItem(hl)
            hl.set_comment(secret_comment)
            ed1.save_to_history()

            with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
                ed1.edit_pdf()
            # Create a redo entry too so both undo_stack and redo_stack are tested
            ed1.save_to_history()
            ed1.undo()

            ed1.search_input.blockSignals(True)
            ed1.search_input.setText(secret_search)
            ed1.search_input.blockSignals(False)

            sess_dir = os.path.join(tmp, "session_vault")
            sess_file = updater.capture_editor_session(ed1, sess_dir)

            # Verify ZERO plaintext secrets appear anywhere on disk inside session_dir
            sensitive_tokens = [
                pw.encode("utf-8"),
                secret_pdf_text.encode("utf-8"),
                secret_note.encode("utf-8"),
                secret_comment.encode("utf-8"),
                secret_search.encode("utf-8"),
            ]
            for root, _dirs, files in os.walk(sess_dir):
                for fname in files:
                    fpath = os.path.join(root, fname)
                    with open(fpath, "rb") as fh:
                        blob = fh.read()
                    for tok in sensitive_tokens:
                        self.assertNotIn(tok, blob, f"Plaintext token {tok!r} leaked in {fpath}")

            # Verify session_state.enc.pdf exists and is encrypted
            enc_state_path = os.path.join(sess_dir, "session_state.enc.pdf")
            self.assertTrue(os.path.isfile(enc_state_path))
            with fitz.open(enc_state_path) as sdoc:
                self.assertTrue(sdoc.needs_pass)

            # Verify session.json omits plaintext items/search
            with open(sess_file, "r", encoding="utf-8") as sf:
                payload = json.load(sf)
            self.assertNotIn("items_state_json", payload)
            self.assertNotIn("search_query", payload)
            self.assertEqual(payload["protected_state_file"], "session_state.enc.pdf")
            self.assertEqual(payload["pdf_auth_level"], 2)
            for entry in payload["undo_stack"] + payload["redo_stack"]:
                self.assertNotIn("items_json", entry)

            # Restore seamlessly with password into fresh editor
            ed2 = app_main.PDFEditor(skip_first_run=True)
            self.addCleanup(_destroy_widget, ed2)

            def _auth_ed2(d, *args, **kwargs):
                rc = d.authenticate(pw)
                if rc:
                    ed2._last_auth_password = pw
                    ed2._last_auth_level = rc
                return bool(rc)

            with mock.patch.object(ed2, "_authenticate_pdf_doc", side_effect=_auth_ed2):
                self.assertTrue(updater.restore_editor_session(ed2, sess_dir))

            restored_state = ed2.get_state()
            self.assertIn(secret_pdf_text, restored_state)
            self.assertIn(secret_note, restored_state)
            self.assertIn(secret_comment, restored_state)
            self.assertEqual(ed2.search_input.text(), secret_search)
            self.assertEqual(ed2.pdf_password, pw)
            self.assertEqual(ed2.pdf_auth_level, 2)
            self.assertFalse(ed2.pdf_owner_only_encrypted)
            self.assertGreaterEqual(len(ed2.undo_stack), 1)
            self.assertGreaterEqual(len(ed2.redo_stack), 1)
            self.assertIn(secret_note, ed2.undo_stack[0]["items_json"])

            # Tampering session_state.enc.pdf fails integrity check cleanly
            with open(enc_state_path, "ab") as ef:
                ef.write(b"TAMPER")
            ed3 = app_main.PDFEditor(skip_first_run=True)
            self.addCleanup(_destroy_widget, ed3)
            with mock.patch.object(ed3, "_authenticate_pdf_doc", side_effect=lambda d, *a, **kw: (setattr(ed3, "_last_auth_password", pw), bool(d.authenticate(pw)))[1]):
                self.assertFalse(updater.restore_editor_session(ed3, sess_dir))
            self.assertIsNone(ed3.doc)

    def test_r2_upd02_owner_only_encryption_metadata_roundtrips(self):
        """R2-PDF-05 sync: Owner-only encrypted PDF metadata persists across session capture & restore."""
        doc = fitz.open()
        doc.new_page(width=595, height=842).insert_text((72, 72), "Owner Restricted")
        owner_bytes = doc.tobytes(
            encryption=fitz.PDF_ENCRYPT_AES_128,
            user_pw="",
            owner_pw="OwnerSecret",
            permissions=fitz.PDF_PERM_PRINT,
        )
        doc.close()

        ed1 = app_main.PDFEditor(skip_first_run=True)
        self.addCleanup(_destroy_widget, ed1)
        ed1.original_pdf_bytes = owner_bytes
        ed1.doc = fitz.open("pdf", owner_bytes)
        ed1.original_filename = "owner_only"
        ed1.pdf_password = None
        ed1.pdf_owner_only_encrypted = True
        ed1.pdf_encryption_method = fitz.PDF_ENCRYPT_AES_128
        ed1.pdf_permissions = fitz.PDF_PERM_PRINT
        ed1.pdf_auth_level = 0
        ed1.load_pdf()

        with tempfile.TemporaryDirectory() as tmp:
            sess_dir = os.path.join(tmp, "session_owner_only")
            updater.capture_editor_session(ed1, sess_dir)

            ed2 = app_main.PDFEditor(skip_first_run=True)
            self.addCleanup(_destroy_widget, ed2)
            self.assertTrue(updater.restore_editor_session(ed2, sess_dir))
            self.assertIsNone(ed2.pdf_password)
            self.assertTrue(ed2.pdf_owner_only_encrypted)
            self.assertEqual(ed2.pdf_encryption_method, fitz.PDF_ENCRYPT_AES_128)
            self.assertEqual(ed2.pdf_permissions, fitz.PDF_PERM_PRINT)
            self.assertEqual(ed2.pdf_auth_level, 0)

    def test_r2_upd06_failed_session_restore_prevalidates_and_cleans_all_state(self):
        """R2-UPD-06: Invalid scroll/search fields fail pre-commit; post-load_pdf failure cleans all editor state."""
        with tempfile.TemporaryDirectory() as tmp:
            pdf_path = os.path.join(tmp, "report.pdf")
            with open(pdf_path, "wb") as f:
                f.write(_create_sample_pdf_bytes())

            ed1 = app_main.PDFEditor(skip_first_run=True)
            self.addCleanup(_destroy_widget, ed1)
            ed1.open_pdf_file(pdf_path)
            ed1.pages_modified = True
            ed1.save_to_history()
            ed1.search_input.blockSignals(True)
            ed1.search_input.setText("Invoice")
            ed1.search_input.blockSignals(False)
            sess_dir = os.path.join(tmp, "session_cleanup")
            sf = updater.capture_editor_session(ed1, sess_dir)

            # 1. Corrupt scroll_x -> must fail BEFORE committing doc/metadata/page_info
            with open(sf, "r", encoding="utf-8") as f:
                orig_payload = json.load(f)
            bad_payload = dict(orig_payload, scroll_x="not_an_int")
            with open(sf, "w", encoding="utf-8") as f:
                json.dump(bad_payload, f)

            ed2 = app_main.PDFEditor(skip_first_run=True)
            self.addCleanup(_destroy_widget, ed2)
            self.assertFalse(updater.restore_editor_session(ed2, sess_dir))
            self.assertIsNone(ed2.doc)
            self.assertIsNone(ed2.original_filename)
            self.assertFalse(ed2.pages_modified)
            self.assertEqual(len(ed2.undo_stack), 0)
            self.assertFalse(ed2.btn_undo.isEnabled())
            self.assertEqual(ed2.lbl_page_info.text(), " Page: - / - ")

            # 2. Restore valid JSON, then simulate failure AFTER load_pdf() inside restore_state()
            with open(sf, "w", encoding="utf-8") as f:
                json.dump(orig_payload, f)

            ed3 = app_main.PDFEditor(skip_first_run=True)
            self.addCleanup(_destroy_widget, ed3)
            with mock.patch.object(ed3, "restore_state", return_value=False):
                self.assertFalse(updater.restore_editor_session(ed3, sess_dir))
            self.assertIsNone(ed3.doc)
            self.assertIsNone(ed3.original_pdf_bytes)
            self.assertIsNone(ed3.original_filename)
            self.assertIsNone(ed3.session_save_dir)
            self.assertFalse(ed3.pages_modified)
            self.assertEqual(ed3.undo_stack, [])
            self.assertEqual(ed3.redo_stack, [])
            self.assertFalse(ed3.btn_undo.isEnabled())
            self.assertEqual(ed3.search_matches, [])
            self.assertEqual(ed3.search_highlight_items, [])
            self.assertEqual(ed3.lbl_page_info.text(), " Page: - / - ")
            self.assertEqual(ed3.pdf_auth_level, 0)
            self.assertFalse(ed3.pdf_owner_only_encrypted)


class TestUpdaterRound2Step4AckLifecycle(unittest.TestCase):
    def setUp(self):
        _get_qapp()
        self.addCleanup(_env_isolation.reset_isolated_qsettings)

    def test_r2_upd05_main_writes_launched_ack_before_restore_then_updates_to_restored(self):
        """R2-UPD-05: main.py writes 'launched' ack before restore_editor_session() and updates to 'restored'/'failed' after."""
        with tempfile.TemporaryDirectory() as tmp:
            temp_root = os.path.join(tmp, "t")
            local_root = os.path.join(tmp, "l")
            os.makedirs(temp_root)
            os.makedirs(local_root)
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
                sess_dir = os.path.join(updater.get_update_sessions_base_dir(), "session_early_ack")
                run_dir = os.path.join(updater.get_updater_base_dir(), "run_early_ack")
                os.makedirs(sess_dir)
                os.makedirs(run_dir)
                ack_path = os.path.join(run_dir, "restored_ack.flag")

                observed_during_restore = []

                def _spy_restore(win, sdir):
                    self.assertTrue(os.path.isfile(ack_path))
                    with open(ack_path, "r", encoding="utf-8") as af:
                        observed_during_restore.append(af.read())
                    return True

                real_win = app_main.PDFEditor(skip_first_run=True)
                self.addCleanup(_destroy_widget, real_win)
                with mock.patch.object(
                    sys,
                    "argv",
                    ["app.exe", "--restore-session", sess_dir, "--update-ack", ack_path],
                ), mock.patch.object(app_main, "configure_logging"), \
                   mock.patch.object(app_main, "set_windows_app_user_model_id"), \
                   mock.patch.object(app_main, "PDFEditor", return_value=real_win), \
                   mock.patch.object(real_win, "showMaximized"), \
                   mock.patch.object(app_main, "restore_editor_session", side_effect=_spy_restore), \
                   mock.patch.object(QApplication.instance(), "exec", return_value=0):
                    self.assertEqual(app_main.main(), 0)

                self.assertEqual(observed_during_restore, ["launched"])
                with open(ack_path, "r", encoding="utf-8") as af:
                    self.assertEqual(af.read(), "restored")

    def test_r2_upd05_step4_ack_timeout_fails_and_preserves_old_bak_while_launched_succeeds(self):
        """R2-UPD-05: Missing startup ack fails Step 4 and preserves .old.bak; 'launched' ack while alive completes cleanly."""
        old_pe = _make_minimal_pe(b"OLD_GOOD_BACKUP")
        new_pe = _make_minimal_pe(b"NEW_EXE_PAYLOAD" * 100)
        new_sha = hashlib.sha256(new_pe).hexdigest()

        with tempfile.TemporaryDirectory() as tmp, _LocalTestServer({"/app.exe": (200, {}, new_pe)}) as srv:
            # Case 1: New app hangs without writing ack_file -> Step 4 MUST fail and keep .old.bak intact!
            target1 = os.path.join(tmp, "AppHang.exe")
            with open(target1, "wb") as f:
                f.write(old_pe)
            ack1 = os.path.join(tmp, "ack_hang.flag")
            manifest1 = {
                "target_exe": target1,
                "download_url": f"{srv.base_url}/app.exe",
                "asset_name": "AppHang.exe",
                "expected_sha256": new_sha,
                "pids_to_wait": [],
                "session_dir": tmp,
                "ack_file": ack1,
                "allow_insecure_local": True,
                "visual_pause_seconds": 0.0,
                "restart_ack_timeout_seconds": 0.4,
            }

            def _hang_launch(exe, **kw):
                p = mock.MagicMock()
                p.poll.return_value = None
                return p

            with mock.patch.object(updater, "launch_updated_app", side_effect=_hang_launch):
                win1 = updater.AutoUpdateWindow(manifest1, auto_close_ms=-1)
                self.addCleanup(_destroy_widget, win1)
                win1.show()
                self.assertTrue(_process_events_until(lambda: win1._finished, timeout=10.0))
                self.assertEqual(win1.step_rows[3].state, "error")
                self.assertIn("did not confirm startup", win1.step_rows[3].lbl_detail.text())
                self.assertTrue(os.path.isfile(target1 + ".old.bak"))
                with open(target1 + ".old.bak", "rb") as bf:
                    self.assertEqual(bf.read(), old_pe)
                win1.close()

            # Case 2: New app writes 'launched' (e.g. paused at PDF password dialog) and stays alive -> Step 4 completes cleanly!
            target2 = os.path.join(tmp, "AppLaunched.exe")
            with open(target2, "wb") as f:
                f.write(old_pe)
            ack2 = os.path.join(tmp, "ack_launched.flag")
            manifest2 = {
                "target_exe": target2,
                "download_url": f"{srv.base_url}/app.exe",
                "asset_name": "AppLaunched.exe",
                "expected_sha256": new_sha,
                "pids_to_wait": [],
                "session_dir": tmp,
                "ack_file": ack2,
                "allow_insecure_local": True,
                "visual_pause_seconds": 0.0,
                "restart_ack_timeout_seconds": 0.4,
            }

            def _launched_only(exe, session_dir=None, ack_file=None, cleanup_dir=None):
                with open(ack_file, "w", encoding="utf-8") as af:
                    af.write("launched")
                p = mock.MagicMock()
                p.poll.return_value = None
                return p

            with mock.patch.object(updater, "launch_updated_app", side_effect=_launched_only):
                win2 = updater.AutoUpdateWindow(manifest2, auto_close_ms=-1)
                self.addCleanup(_destroy_widget, win2)
                win2.show()
                self.assertTrue(_process_events_until(lambda: win2._finished, timeout=10.0))
                self.assertEqual(win2.step_rows[3].state, "done")
                self.assertFalse(os.path.exists(target2 + ".old.bak"))
                win2.close()


if __name__ == "__main__":
    unittest.main()
