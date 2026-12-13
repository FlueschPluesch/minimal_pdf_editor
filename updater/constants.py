import json
import os
import sys
import weakref
from dataclasses import dataclass
from typing import Optional

from PyQt6.QtWidgets import QApplication

_detached_threads = set()
_app_quit_hooked = weakref.WeakSet()

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

GITHUB_REPO_OWNER = "FlueschPluesch"
GITHUB_REPO_NAME = "minimal_pdf_editor"
GITHUB_REPO_URL = f"https://github.com/{GITHUB_REPO_OWNER}/{GITHUB_REPO_NAME}"
GITHUB_RELEASES_URL = f"{GITHUB_REPO_URL}/releases"
GITHUB_LATEST_RELEASE_API = (
    f"https://api.github.com/repos/{GITHUB_REPO_OWNER}/{GITHUB_REPO_NAME}/releases/latest"
)


_MISSING = object()
_FACADE_DEFAULTS = {}


def register_facade_defaults(mapping: dict) -> None:
    """Record original unpatched symbols exported on the top-level `updater` package."""
    _FACADE_DEFAULTS.update(mapping)


def resolve_facade_attr(name: str, local_val):
    """Resolve `name` honoring direct submodule patches, `updater` facade patches, and defining-module patches.

    Priority:
      1. Direct patch on the calling submodule's binding (`local_val is not orig`).
      2. Patch on the public `updater` package facade (`getattr(updater, name) is not orig`).
      3. Patch on the symbol's defining submodule (`getattr(owner_mod, name) is not orig`).
      4. Original/local value.
    """
    orig = _FACADE_DEFAULTS.get(name, _MISSING)
    if orig is not _MISSING and local_val is not orig:
        return local_val

    pkg = sys.modules.get("updater")
    if pkg is not None and hasattr(pkg, name):
        pkg_val = getattr(pkg, name)
        if orig is _MISSING or pkg_val is not orig:
            return pkg_val

    if orig is not _MISSING:
        owner_name = getattr(orig, "__module__", None)
        owner_mod = sys.modules.get(owner_name) if owner_name else None
        if owner_mod is not None and hasattr(owner_mod, name):
            owner_val = getattr(owner_mod, name)
            if owner_val is not orig:
                return owner_val

    return local_val


# Backward-compatible alias for internal callers
_pkg_attr = resolve_facade_attr


def _load_default_app_version() -> str:
    """Read default app version from version.json as single source of truth."""
    try:
        base_dir = getattr(sys, "_MEIPASS", PROJECT_ROOT)
        version_path = os.path.join(base_dir, "version.json")
        if os.path.isfile(version_path):
            with open(version_path, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            if isinstance(data, dict):
                v = data.get("version")
                if isinstance(v, str) and v.strip():
                    return v.strip()
    except Exception:
        pass
    return "V2.6.0"


DEFAULT_APP_VERSION = _load_default_app_version()
PREFERRED_WINDOWS_ASSET_NAME = "Minimal_PDF_Editor.exe"

MAX_API_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MB ceiling for release API JSON
MAX_CHECKSUM_RESPONSE_BYTES = 64 * 1024  # 64 KB ceiling for companion .sha256 file
MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024  # 512 MB hard ceiling for downloaded executable

GITHUB_CDN_HOSTS = {
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "github-releases.githubusercontent.com",
}

ALLOWED_GITHUB_HOSTS = {
    "github.com",
    "www.github.com",
    "api.github.com",
    *GITHUB_CDN_HOSTS,
}


def _wait_for_detached_threads(timeout_ms: int = 3000) -> None:
    """Best-effort graceful drain of background QThreads before QApplication teardown."""
    for t in list(_detached_threads):
        try:
            if hasattr(t, "request_cancel"):
                t.request_cancel()
            if t.isRunning():
                t.wait(timeout_ms)
        except RuntimeError:
            _detached_threads.discard(t)


def _ensure_app_quit_cleanup() -> None:
    """Attach a one-time aboutToQuit handler to drain detached worker threads cleanly."""
    app = QApplication.instance()
    if app is None:
        return
    try:
        if app not in _app_quit_hooked:
            _app_quit_hooked.add(app)
            app.aboutToQuit.connect(_wait_for_detached_threads)
    except TypeError:
        pass


DIALOG_DARK_STYLESHEET = """
    QDialog {
        background-color: #1e1e1e;
        color: #cccccc;
    }
    QLabel {
        color: #cccccc;
    }
    QFrame#card {
        background-color: #252526;
        border: 1px solid #3e3e42;
        border-radius: 8px;
    }
    QPlainTextEdit {
        background-color: #252526;
        color: #d4d4d4;
        border: 1px solid #3e3e42;
        border-radius: 6px;
        padding: 6px;
    }
    QProgressBar {
        background-color: #2d2d30;
        border: 1px solid #3e3e42;
        border-radius: 5px;
        height: 14px;
        text-align: center;
        color: #ffffff;
        font-size: 11px;
        font-weight: bold;
    }
    QProgressBar::chunk {
        background-color: #007acc;
        border-radius: 4px;
    }
    QPushButton {
        background-color: #333333;
        border: 1px solid #3e3e42;
        border-radius: 6px;
        padding: 7px 14px;
        font-size: 13px;
        font-weight: bold;
        color: #cccccc;
        min-height: 18px;
    }
    QPushButton:hover {
        background-color: #3e3e42;
        border-color: #555555;
        color: #ffffff;
    }
    QPushButton:pressed {
        background-color: #007acc;
        border-color: #007acc;
        color: #ffffff;
    }
    QPushButton:disabled {
        background-color: #2a2a2a;
        border-color: #333333;
        color: #666666;
    }
    QPushButton#primaryButton {
        background-color: #007acc;
        border: 1px solid #0098ff;
        color: #ffffff;
    }
    QPushButton#primaryButton:hover {
        background-color: #1c97ea;
        border-color: #38a8f5;
    }
    QPushButton#primaryButton:pressed {
        background-color: #005a9e;
    }
    QPushButton#primaryButton:disabled {
        background-color: #264f78;
        border-color: #264f78;
        color: #888888;
    }
"""


class UpdateCheckError(Exception):
    """Raised when checking GitHub for updates fails."""


class UpdateStepError(Exception):
    """Raised when a step of the automatic update fails."""

    def __init__(self, step_index: int, message: str):
        super().__init__(message)
        self.step_index = step_index


class UpdateCancelledError(Exception):
    """Raised when the user cancels an in-progress update."""


@dataclass
class ReleaseInfo:
    tag_name: str
    release_name: str
    html_url: str
    body: str
    published_at: str
    windows_asset_name: Optional[str]
    windows_download_url: Optional[str]
    windows_asset_size: Optional[int]
    windows_asset_sha256: Optional[str]
    is_update_available: bool
    comparison: Optional[int]  # 1: latest > current, 0: equal, -1: current > latest, None: unparseable
