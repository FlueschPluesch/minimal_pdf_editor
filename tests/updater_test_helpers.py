import http.server
import os
import socketserver
import struct
import sys
import threading
import time

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

# Isolate TEMP/TMP/LOCALAPPDATA BEFORE importing main so module-level logging and QSettings
# NEVER touch the user's real log.txt or registry settings (TST-02).
import _env_isolation

_TEST_ENV_ROOT = _env_isolation._ENV_ROOT
_TEST_TEMP_DIR = _env_isolation.TEST_TEMP_DIR
_TEST_LOCALAPPDATA_DIR = _env_isolation.TEST_LOCALAPPDATA_DIR
_TEST_QSETTINGS_DIR = _env_isolation.TEST_QSETTINGS_DIR
PROJECT_ROOT = _env_isolation.PROJECT_ROOT

import pymupdf as fitz
from PyQt6.QtWidgets import QApplication

_env_isolation.configure_isolated_qsettings()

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
    _env_isolation.configure_isolated_qsettings()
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
