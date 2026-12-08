import hashlib
import http.client
import json
import logging
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import dataclass
from typing import Callable, Optional

import fitz
from PyQt6.QtCore import QEventLoop, Qt, QThread, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QColor, QDesktopServices, QFont, QIcon, QPalette
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QStyleFactory,
    QVBoxLayout,
    QWidget,
)

logger = logging.getLogger(__name__)
_detached_threads = set()

GITHUB_REPO_OWNER = "FlueschPluesch"
GITHUB_REPO_NAME = "minimal_pdf_editor"
GITHUB_REPO_URL = f"https://github.com/{GITHUB_REPO_OWNER}/{GITHUB_REPO_NAME}"
GITHUB_RELEASES_URL = f"{GITHUB_REPO_URL}/releases"
GITHUB_LATEST_RELEASE_API = (
    f"https://api.github.com/repos/{GITHUB_REPO_OWNER}/{GITHUB_REPO_NAME}/releases/latest"
)
DEFAULT_APP_VERSION = "V2.6.0"
PREFERRED_WINDOWS_ASSET_NAME = "Minimal_PDF_Editor.exe"

ALLOWED_GITHUB_HOSTS = {
    "github.com",
    "www.github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "github-releases.githubusercontent.com",
}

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
    comparison: int  # 1: latest > current, 0: equal, -1: current > latest


# ---------------------------------------------------------------------------
# Version Parsing & Comparison
# ---------------------------------------------------------------------------

_VERSION_RE = re.compile(r"^[vV]?\s*(\d+(?:\.\d+)*)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")


def parse_version(version_str: Optional[str]):
    """Parse a release tag like 'V2.5.0', 'v2.5', '2.5.0-rc.1'.

    Returns (normalized_nums, is_stable, prerelease_key) or None if unparseable.
    """
    if not version_str or not isinstance(version_str, str):
        return None
    s = version_str.strip()
    m = _VERSION_RE.match(s)
    if not m:
        return None

    nums = [int(p) for p in m.group(1).split(".")]
    while len(nums) > 1 and nums[-1] == 0:
        nums.pop()

    pre = m.group(2)
    if pre is None:
        return (tuple(nums), 1, ())

    pre_parts = []
    for token in re.split(r"[.-]", pre):
        if token.isdigit():
            # Numeric identifiers have lower precedence than non-numeric in SemVer
            pre_parts.append((0, int(token), ""))
        else:
            pre_parts.append((1, 0, token.lower()))
    return (tuple(nums), 0, tuple(pre_parts))


def compare_versions(current_version: Optional[str], latest_version: Optional[str]) -> int:
    """Compare current_version against latest_version.

    Returns:
         1 if latest_version is newer than current_version
         0 if they are considered equal
        -1 if current_version is newer than latest_version
    """
    cur_raw = (current_version or "").strip()
    lat_raw = (latest_version or "").strip()

    if not lat_raw:
        return 0
    if not cur_raw or cur_raw.lower() == "unknown":
        return 1

    cur_parsed = parse_version(cur_raw)
    lat_parsed = parse_version(lat_raw)

    if cur_parsed is not None and lat_parsed is not None:
        if lat_parsed > cur_parsed:
            return 1
        if lat_parsed < cur_parsed:
            return -1
        return 0

    if lat_parsed is not None and cur_parsed is None:
        return 1
    if cur_parsed is not None and lat_parsed is None:
        return 0

    return 0 if cur_raw.lower() == lat_raw.lower() else 1


def format_bytes(num_bytes: Optional[int]) -> str:
    if num_bytes is None or num_bytes < 0:
        return "Unknown size"
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024.0 or unit == "GB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} GB"


def is_safe_github_url(url: Optional[str], allow_insecure_local: bool = False) -> bool:
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urllib.parse.urlparse(url.strip())
    except Exception:
        return False
    host = (parsed.hostname or "").lower()
    if allow_insecure_local and parsed.scheme == "http" and host in ("127.0.0.1", "localhost"):
        return True
    if parsed.scheme != "https":
        return False
    return host in ALLOWED_GITHUB_HOSTS or host.endswith(".githubusercontent.com")


def open_url_in_browser(url: str) -> bool:
    target = url if is_safe_github_url(url) else GITHUB_REPO_URL
    try:
        if QDesktopServices.openUrl(QUrl(target)):
            return True
    except Exception as e:
        logger.warning(f"QDesktopServices.openUrl failed for {target}: {e}")
    try:
        return bool(webbrowser.open(target))
    except Exception as e:
        logger.error(f"webbrowser.open failed for {target}: {e}")
        return False


# ---------------------------------------------------------------------------
# GitHub Release Client
# ---------------------------------------------------------------------------

def select_windows_exe_asset(assets: list, allow_insecure_local: bool = False) -> Optional[dict]:
    if not isinstance(assets, list):
        return None

    candidates = []
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "")
        url = str(asset.get("browser_download_url") or "")
        if not name.lower().endswith(".exe"):
            continue
        if not is_safe_github_url(url, allow_insecure_local=allow_insecure_local):
            continue

        digest_raw = asset.get("digest") or ""
        sha256_hex = None
        if isinstance(digest_raw, str) and digest_raw.lower().startswith("sha256:"):
            candidate_hex = digest_raw.split(":", 1)[1].strip().lower()
            if re.fullmatch(r"[0-9a-f]{64}", candidate_hex):
                sha256_hex = candidate_hex

        size_val = asset.get("size")
        size_int = int(size_val) if isinstance(size_val, int) and size_val >= 0 else None

        candidates.append(
            {
                "name": name,
                "download_url": url,
                "size": size_int,
                "sha256": sha256_hex,
            }
        )

    if not candidates:
        return None

    for c in candidates:
        if c["name"].lower() == PREFERRED_WINDOWS_ASSET_NAME.lower():
            return c
    return candidates[0]


def fetch_latest_release(
    current_version: str,
    api_url: str = GITHUB_LATEST_RELEASE_API,
    timeout: int = 15,
    allow_insecure_local: bool = False,
) -> ReleaseInfo:
    req = urllib.request.Request(
        api_url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"MinimalPDFEditor/{current_version or 'unknown'}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise UpdateCheckError("No published releases were found on GitHub.") from e
        if e.code in (403, 429):
            raise UpdateCheckError(
                "GitHub API rate limit exceeded. Please try again later or check GitHub directly."
            ) from e
        raise UpdateCheckError(f"GitHub returned HTTP error {e.code}.") from e
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as e:
        raise UpdateCheckError(
            "Could not connect to GitHub. Please check your internet connection."
        ) from e
    except json.JSONDecodeError as e:
        raise UpdateCheckError("Received an invalid JSON response from GitHub.") from e

    if not isinstance(data, dict):
        raise UpdateCheckError("Received an unexpected release payload from GitHub.")

    tag_name = str(data.get("tag_name") or "").strip()
    release_name = str(data.get("name") or tag_name).strip()
    if not tag_name:
        raise UpdateCheckError("GitHub release data did not contain a version tag.")

    html_url_raw = str(data.get("html_url") or "").strip()
    html_url = html_url_raw if is_safe_github_url(html_url_raw) else GITHUB_RELEASES_URL

    body = str(data.get("body") or "").strip()
    published_at = str(data.get("published_at") or "").strip()

    win_asset = select_windows_exe_asset(
        data.get("assets") or [], allow_insecure_local=allow_insecure_local
    )

    comparison = compare_versions(current_version, tag_name)
    return ReleaseInfo(
        tag_name=tag_name,
        release_name=release_name,
        html_url=html_url,
        body=body,
        published_at=published_at,
        windows_asset_name=win_asset["name"] if win_asset else None,
        windows_download_url=win_asset["download_url"] if win_asset else None,
        windows_asset_size=win_asset["size"] if win_asset else None,
        windows_asset_sha256=win_asset["sha256"] if win_asset else None,
        is_update_available=(comparison > 0),
        comparison=comparison,
    )


# ---------------------------------------------------------------------------
# Process, Environment & File Replacement Helpers
# ---------------------------------------------------------------------------

def _is_path_inside_dir(candidate_path: str, base_dir_norm: str) -> bool:
    try:
        cand_norm = os.path.normcase(os.path.abspath(candidate_path))
    except Exception:
        return False
    return cand_norm == base_dir_norm or cand_norm.startswith(base_dir_norm + os.sep)


def get_clean_subprocess_env() -> dict:
    """Return a copy of os.environ safe for launching another PyInstaller onefile exe."""
    env = dict(os.environ)

    for key in list(env.keys()):
        upper = key.upper()
        if upper.startswith("_PYI_") or upper.startswith("_MEIPASS"):
            env.pop(key, None)

    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        meipass_norm = os.path.normcase(os.path.abspath(meipass))
        meipass_scoped_vars = {
            "QT_PLUGIN_PATH",
            "QML2_IMPORT_PATH",
            "QT_QPA_PLATFORM_PLUGIN_PATH",
            "TCL_LIBRARY",
            "TK_LIBRARY",
            "PYTHONHOME",
            "PYTHONPATH",
        }
        path_list_vars = {"PATH", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"}

        for key in list(env.keys()):
            upper = key.upper()
            val = env.get(key)
            if not val:
                continue
            if upper in meipass_scoped_vars:
                parts = [p for p in val.split(os.pathsep) if p]
                filtered = [p for p in parts if not _is_path_inside_dir(p, meipass_norm)]
                if not filtered:
                    env.pop(key, None)
                else:
                    env[key] = os.pathsep.join(filtered)
            elif upper in path_list_vars:
                parts = val.split(os.pathsep)
                filtered = [
                    entry for entry in parts
                    if entry and not _is_path_inside_dir(entry, meipass_norm)
                ]
                env[key] = os.pathsep.join(filtered)

    return env


def get_process_image_path(pid: int) -> Optional[str]:
    """Return executable path for a PID on Windows, or None if unavailable."""
    if sys.platform != "win32" or pid <= 0:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None
        try:
            buf_size = wintypes.DWORD(1024)
            buf = ctypes.create_unicode_buffer(buf_size.value)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_size)):
                return buf.value
            return None
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return None


def get_pids_to_wait_for(target_exe: str) -> list:
    """Return current PID plus PyInstaller bootloader parent PID if it runs target_exe."""
    pids = [os.getpid()]
    if sys.platform == "win32" and getattr(sys, "frozen", False):
        ppid = os.getppid()
        if ppid and ppid != os.getpid():
            parent_img = get_process_image_path(ppid)
            if parent_img and os.path.normcase(os.path.abspath(parent_img)) == os.path.normcase(
                os.path.abspath(target_exe)
            ):
                pids.append(ppid)
    return pids


def is_process_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        SYNCHRONIZE = 0x00100000
        WAIT_TIMEOUT = 0x00000102
        ERROR_ACCESS_DENIED = 5
        ERROR_INVALID_PARAMETER = 87

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
        if not handle:
            err = ctypes.get_last_error()
            if err == ERROR_INVALID_PARAMETER:
                return False
            if err == ERROR_ACCESS_DENIED:
                return True
            return False
        try:
            res = kernel32.WaitForSingleObject(handle, 0)
            return res == WAIT_TIMEOUT
        finally:
            kernel32.CloseHandle(handle)
    else:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True


def _clear_readonly_if_needed(path: str) -> None:
    """Clear read-only file attribute if set so update replacement/deletion does not falsely fail."""
    if not path:
        return
    try:
        st = os.stat(path)
        if not (st.st_mode & stat.S_IWRITE):
            os.chmod(path, st.st_mode | stat.S_IWRITE)
    except OSError:
        pass


def is_file_writable_unlocked(file_path: str) -> bool:
    """Return True if file_path does not exist or can be opened for read/write."""
    if not os.path.exists(file_path):
        return True
    _clear_readonly_if_needed(file_path)
    try:
        with open(file_path, "r+b"):
            return True
    except OSError:
        return False


def wait_for_pids_to_exit(
    pids: list,
    target_exe: Optional[str] = None,
    timeout_seconds: float = 30.0,
    poll_interval: float = 0.1,
    cancel_check: Optional[Callable[[], bool]] = None,
    status_callback: Optional[Callable[[str], None]] = None,
) -> bool:
    """Wait until all PIDs have exited and target_exe is no longer locked."""
    deadline = time.monotonic() + timeout_seconds
    valid_pids = [int(p) for p in pids if isinstance(p, int) and p > 0]
    pids_exited_at: Optional[float] = None
    notified_other_instance = False

    while True:
        if cancel_check and cancel_check():
            raise UpdateCancelledError("Update cancelled while waiting for app to close.")

        still_alive = [p for p in valid_pids if is_process_alive(p)]
        if not still_alive:
            if not target_exe or is_file_writable_unlocked(target_exe):
                return True
            now = time.monotonic()
            if pids_exited_at is None:
                pids_exited_at = now
            elif not notified_other_instance and (now - pids_exited_at) >= 1.5:
                notified_other_instance = True
                if status_callback:
                    status_callback(
                        "Another window of Minimal PDF Editor is still open. "
                        "Please close all open windows to continue..."
                    )

        if time.monotonic() >= deadline:
            return False
        time.sleep(poll_interval)


def check_directory_writable(dir_path: str) -> tuple:
    """Test actual write permission by creating & deleting a probe file."""
    if not dir_path or not os.path.isdir(dir_path):
        return False, f"Directory does not exist: {dir_path}"
    probe_path = os.path.join(dir_path, f".mpe_write_test_{os.getpid()}_{int(time.time() * 1000)}.tmp")
    try:
        with open(probe_path, "wb") as f:
            f.write(b"ok")
        os.remove(probe_path)
        return True, ""
    except OSError as e:
        try:
            if os.path.exists(probe_path):
                os.remove(probe_path)
        except OSError:
            pass
        return False, str(e)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validate every redirect hop BEFORE following it to prevent HTTPS->HTTP downgrades."""

    def __init__(self, allow_insecure_local: bool = False):
        super().__init__()
        self.allow_insecure_local = allow_insecure_local

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        parsed = urllib.parse.urlparse(resolved)
        host = (parsed.hostname or "").lower()
        is_allowed_local = (
            self.allow_insecure_local
            and parsed.scheme == "http"
            and host in ("127.0.0.1", "localhost")
        )
        if parsed.scheme != "https" and not is_allowed_local:
            raise UpdateStepError(1, f"Blocked insecure redirect to: {resolved}")
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def download_file_with_progress(
    url: str,
    dest_path: str,
    expected_size: Optional[int] = None,
    expected_sha256: Optional[str] = None,
    progress_callback: Optional[Callable[[int, int, float], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    allow_insecure_local: bool = False,
    timeout: int = 30,
) -> dict:
    """Download an .exe file to dest_path with live progress and integrity checks."""
    if not is_safe_github_url(url, allow_insecure_local=allow_insecure_local):
        raise UpdateStepError(1, f"Blocked unsafe download URL: {url}")

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "MinimalPDFEditor-Updater",
            "Accept": "application/octet-stream",
        },
    )
    opener = urllib.request.build_opener(_SafeRedirectHandler(allow_insecure_local=allow_insecure_local))

    downloaded = 0
    hasher = hashlib.sha256()
    header_bytes = b""
    start_time = time.monotonic()
    last_emit = 0.0

    try:
        with opener.open(req, timeout=timeout) as resp:
            final_url = resp.geturl()
            if final_url and not allow_insecure_local:
                parsed_final = urllib.parse.urlparse(final_url)
                if parsed_final.scheme != "https":
                    raise UpdateStepError(1, f"Blocked insecure redirect to: {final_url}")

            content_length_hdr = resp.headers.get("Content-Length")
            content_length = (
                int(content_length_hdr)
                if content_length_hdr and content_length_hdr.isdigit()
                else None
            )
            total_bytes = content_length or expected_size or 0

            with open(dest_path, "wb") as out_f:
                while True:
                    if cancel_check and cancel_check():
                        raise UpdateCancelledError("Download cancelled by user.")

                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    if len(header_bytes) < 2:
                        header_bytes += chunk[: 2 - len(header_bytes)]
                    out_f.write(chunk)
                    hasher.update(chunk)
                    downloaded += len(chunk)

                    now = time.monotonic()
                    if progress_callback and (now - last_emit >= 0.05 or downloaded == total_bytes):
                        elapsed = max(now - start_time, 0.001)
                        progress_callback(downloaded, total_bytes, downloaded / elapsed)
                        last_emit = now

            if progress_callback:
                elapsed = max(time.monotonic() - start_time, 0.001)
                progress_callback(downloaded, total_bytes or downloaded, downloaded / elapsed)

            if downloaded == 0:
                raise UpdateStepError(1, "Downloaded file is empty.")
            if content_length is not None and downloaded != content_length:
                raise UpdateStepError(
                    1,
                    f"Download was incomplete ({format_bytes(downloaded)} of {format_bytes(content_length)}).",
                )
            if expected_size is not None and expected_size > 0 and downloaded != expected_size:
                raise UpdateStepError(
                    1,
                    f"Downloaded file size mismatch ({format_bytes(downloaded)} vs expected {format_bytes(expected_size)}).",
                )
            if header_bytes != b"MZ":
                raise UpdateStepError(
                    1,
                    "Downloaded file is not a valid Windows executable (.exe).",
                )

            actual_sha256 = hasher.hexdigest().lower()
            if expected_sha256 and actual_sha256 != expected_sha256.lower():
                raise UpdateStepError(
                    1,
                    "Downloaded executable failed SHA-256 integrity verification.",
                )

            return {
                "bytes": downloaded,
                "sha256": actual_sha256,
                "sha256_verified": bool(expected_sha256),
            }
    except (UpdateCancelledError, UpdateStepError):
        _safe_remove(dest_path)
        raise
    except urllib.error.HTTPError as e:
        _safe_remove(dest_path)
        raise UpdateStepError(1, f"Download failed with HTTP error {e.code}.") from e
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as e:
        _safe_remove(dest_path)
        raise UpdateStepError(1, f"Download failed: {e}") from e


def _safe_remove(path: str):
    if not path or not os.path.exists(path):
        return
    try:
        os.remove(path)
    except PermissionError:
        _clear_readonly_if_needed(path)
        try:
            os.remove(path)
        except OSError:
            pass
    except OSError:
        pass


def replace_executable_safely(
    target_exe: str,
    downloaded_exe: str,
    max_wait_seconds: float = 15.0,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> None:
    """Atomically replace target_exe with downloaded_exe with automatic rollback."""
    if not os.path.exists(downloaded_exe):
        raise UpdateStepError(2, "Downloaded executable file is missing.")

    with open(downloaded_exe, "rb") as f:
        if f.read(2) != b"MZ":
            raise UpdateStepError(2, "Staged update file is not a valid Windows executable.")

    target_dir = os.path.dirname(os.path.abspath(target_exe))
    backup_exe = target_exe + ".old.bak"

    # Ensure downloaded_exe is on the same directory/volume as target_exe for atomic replace
    staged_local = downloaded_exe
    created_local_copy = False
    if os.path.normcase(os.path.dirname(os.path.abspath(downloaded_exe))) != os.path.normcase(target_dir):
        staged_local = os.path.join(target_dir, f".{os.path.basename(target_exe)}.staged.tmp")
        shutil.copy2(downloaded_exe, staged_local)
        created_local_copy = True

    deadline = time.monotonic() + max_wait_seconds
    last_err = None

    try:
        while True:
            if cancel_check and cancel_check():
                raise UpdateCancelledError("Update cancelled before file replacement.")

            try:
                _safe_remove(backup_exe)
                had_existing = os.path.exists(target_exe)
                if had_existing:
                    _clear_readonly_if_needed(target_exe)
                    os.replace(target_exe, backup_exe)
                try:
                    os.replace(staged_local, target_exe)
                except Exception as swap_err:
                    # Roll back backup immediately so target_exe is never missing
                    if had_existing and os.path.exists(backup_exe) and not os.path.exists(target_exe):
                        try:
                            os.replace(backup_exe, target_exe)
                        except OSError as rb_err:
                            logger.error(f"Rollback failed: {rb_err}")
                    raise swap_err

                if created_local_copy:
                    _safe_remove(downloaded_exe)
                _safe_remove(backup_exe)
                return
            except PermissionError as e:
                last_err = e
            except OSError as e:
                last_err = e

            if time.monotonic() >= deadline:
                raise UpdateStepError(
                    2,
                    f"Could not replace {os.path.basename(target_exe)} (file may still be locked): {last_err}",
                )
            time.sleep(0.25)
    finally:
        if created_local_copy and os.path.exists(staged_local):
            _safe_remove(staged_local)


def launch_updated_app(
    target_exe: str,
    session_dir: Optional[str] = None,
    ack_file: Optional[str] = None,
    cleanup_dir: Optional[str] = None,
) -> subprocess.Popen:
    cmd = [target_exe]
    if session_dir:
        cmd.extend(["--restore-session", session_dir])
    if ack_file:
        cmd.extend(["--update-ack", ack_file])
    if cleanup_dir:
        cmd.extend(["--cleanup-updater", cleanup_dir])

    clean_env = get_clean_subprocess_env()
    creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
    return subprocess.Popen(
        cmd,
        env=clean_env,
        cwd=os.path.dirname(os.path.abspath(target_exe)) or None,
        close_fds=True,
        creationflags=creationflags,
    )


def cleanup_stale_updater_dirs(max_age_seconds: float = 3600.0):
    """Best-effort cleanup of abandoned updater staging folders in %TEMP%."""
    base = os.path.join(tempfile.gettempdir(), "MinimalPDFEditor_Updater")
    if not os.path.isdir(base):
        return
    now = time.time()
    try:
        for name in os.listdir(base):
            path = os.path.join(base, name)
            if not os.path.isdir(path):
                continue
            try:
                if now - os.path.getmtime(path) >= max_age_seconds:
                    shutil.rmtree(path, ignore_errors=True)
            except OSError:
                pass
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Full Editor Session Serialization & Restoration
# ---------------------------------------------------------------------------

def get_app_local_data_dir() -> str:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA", os.path.expanduser("~"))
    elif sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support")
    else:
        base = os.path.expanduser("~/.local/share")
    path = os.path.join(base, "MinimalPDFEditor")
    os.makedirs(path, exist_ok=True)
    return path


def _store_pdf_blob(pdfs_dir: str, pdf_bytes: Optional[bytes], written_hashes: set) -> Optional[str]:
    if not pdf_bytes:
        return None
    digest = hashlib.sha256(pdf_bytes).hexdigest()
    if digest not in written_hashes:
        out_path = os.path.join(pdfs_dir, f"{digest}.pdf")
        with open(out_path, "wb") as f:
            f.write(pdf_bytes)
        written_hashes.add(digest)
    return digest


def _serialize_history_stack(stack: list, pdfs_dir: str, written_hashes: set) -> list:
    serialized = []
    for entry in stack:
        serialized.append(
            {
                "items_json": entry.get("items_json", "{\"items\": []}"),
                "pdf_hash": _store_pdf_blob(pdfs_dir, entry.get("pdf_bytes"), written_hashes),
                "z_highlight": entry.get("z_highlight", 10.0),
                "z_general": entry.get("z_general", 100.0),
                "z_comment": entry.get("z_comment", 1000.0),
            }
        )
    return serialized


def _deserialize_history_stack(serialized: list, pdfs_dir: str, blob_cache: dict) -> list:
    result = []
    for entry in serialized or []:
        pdf_hash = entry.get("pdf_hash")
        pdf_bytes = None
        if pdf_hash:
            if pdf_hash not in blob_cache:
                blob_path = os.path.join(pdfs_dir, f"{pdf_hash}.pdf")
                if os.path.exists(blob_path):
                    with open(blob_path, "rb") as f:
                        blob_cache[pdf_hash] = f.read()
                else:
                    blob_cache[pdf_hash] = None
            pdf_bytes = blob_cache[pdf_hash]
        result.append(
            {
                "items_json": entry.get("items_json", "{\"items\": []}"),
                "pdf_bytes": pdf_bytes,
                "z_highlight": float(entry.get("z_highlight", 10.0)),
                "z_general": float(entry.get("z_general", 100.0)),
                "z_comment": float(entry.get("z_comment", 1000.0)),
            }
        )
    return result


def capture_editor_session(editor, session_dir: str) -> str:
    """Persist complete open PDF content, edits, undo/redo history, and UI state."""
    os.makedirs(session_dir, exist_ok=True)
    pdfs_dir = os.path.join(session_dir, "pdfs")
    os.makedirs(pdfs_dir, exist_ok=True)
    written_hashes = set()

    has_document = bool(editor.doc is not None and editor.original_pdf_bytes is not None)
    original_pdf_hash = (
        _store_pdf_blob(pdfs_dir, editor.original_pdf_bytes, written_hashes)
        if has_document
        else None
    )

    mark_c = QColor(editor.mark_color)
    hl_c = QColor(editor.highlight_color)

    scroll_x = editor.view.horizontalScrollBar().value() if hasattr(editor, "view") else 0
    scroll_y = editor.view.verticalScrollBar().value() if hasattr(editor, "view") else 0

    payload = {
        "schema_version": 1,
        "has_document": has_document,
        "original_pdf_hash": original_pdf_hash,
        "original_filename": editor.original_filename,
        "current_pdf_dir": editor.current_pdf_dir,
        "session_save_dir": editor.session_save_dir,
        "items_state_json": editor.get_state() if has_document else "{\"items\": []}",
        "z_highlight": float(getattr(editor, "z_highlight", 10.0)),
        "z_general": float(getattr(editor, "z_general", 100.0)),
        "z_comment": float(getattr(editor, "z_comment", 1000.0)),
        "undo_stack": _serialize_history_stack(
            getattr(editor, "undo_stack", []), pdfs_dir, written_hashes
        ),
        "redo_stack": _serialize_history_stack(
            getattr(editor, "redo_stack", []), pdfs_dir, written_hashes
        ),
        "view_zoom": float(getattr(editor, "view_zoom", 1.0)),
        "scroll_x": int(scroll_x),
        "scroll_y": int(scroll_y),
        "search_query": editor.search_input.text() if hasattr(editor, "search_input") else "",
        "current_search_index": int(getattr(editor, "current_search_index", -1)),
        "last_scales": dict(getattr(editor, "last_scales", {})),
        "mark_color": [mark_c.red(), mark_c.green(), mark_c.blue()],
        "highlight_color": [hl_c.red(), hl_c.green(), hl_c.blue()],
        "shape_filled": bool(getattr(editor, "shape_filled", False)),
        "shape_border_width": float(getattr(editor, "shape_border_width", 3.0)),
        "font_family": editor.combo_font.currentText() if hasattr(editor, "combo_font") else "Courier New",
        "font_bold": bool(editor.btn_bold.isChecked()) if hasattr(editor, "btn_bold") else False,
        "font_italic": bool(editor.btn_italic.isChecked()) if hasattr(editor, "btn_italic") else False,
        "font_underline": bool(editor.btn_underline.isChecked()) if hasattr(editor, "btn_underline") else False,
        "letter_spacing": float(editor.spin_spacing.value()) if hasattr(editor, "spin_spacing") else 0.0,
        "rotation": float(editor.spin_rotation.value()) if hasattr(editor, "spin_rotation") else 0.0,
    }

    session_file = os.path.join(session_dir, "session.json")
    tmp_file = session_file + ".tmp"
    with open(tmp_file, "w", encoding="utf-8") as f:
        json.dump(payload, f)
    os.replace(tmp_file, session_file)
    return session_file


def restore_editor_session(editor, session_dir: str) -> bool:
    """Restore complete open PDF content, edits, undo/redo history, and UI state."""
    session_file = os.path.join(session_dir, "session.json")
    if not os.path.exists(session_file):
        logger.warning(f"Session file not found: {session_file}")
        return False

    try:
        with open(session_file, "r", encoding="utf-8") as f:
            payload = json.load(f)

        # Restore UI & tool state (blocking signals to avoid mutating history)
        editor.last_scales = dict(payload.get("last_scales") or {})

        mc = payload.get("mark_color")
        if isinstance(mc, list) and len(mc) == 3:
            editor.mark_color = QColor(int(mc[0]), int(mc[1]), int(mc[2]))

        hc = payload.get("highlight_color")
        if isinstance(hc, list) and len(hc) == 3:
            editor.highlight_color = QColor(int(hc[0]), int(hc[1]), int(hc[2]))
            if hasattr(editor, "_update_highlight_color_btn"):
                editor._update_highlight_color_btn()

        editor.shape_filled = bool(payload.get("shape_filled", False))
        if hasattr(editor, "btn_filled"):
            editor.btn_filled.blockSignals(True)
            editor.btn_filled.setChecked(editor.shape_filled)
            editor.btn_filled.setText("🟩 Fill: ON" if editor.shape_filled else "🟩 Fill: OFF")
            editor.btn_filled.blockSignals(False)

        editor.shape_border_width = float(payload.get("shape_border_width", 3.0))
        if hasattr(editor, "spin_border"):
            editor.spin_border.blockSignals(True)
            editor.spin_border.setValue(editor.shape_border_width)
            editor.spin_border.blockSignals(False)

        if hasattr(editor, "combo_font"):
            family = payload.get("font_family", "Courier New")
            idx = editor.combo_font.findText(family)
            if idx >= 0:
                editor.combo_font.blockSignals(True)
                editor.combo_font.setCurrentIndex(idx)
                editor.combo_font.setFont(QFont(family, 11))
                editor.combo_font.blockSignals(False)

        for attr, key in (("btn_bold", "font_bold"), ("btn_italic", "font_italic"), ("btn_underline", "font_underline")):
            if hasattr(editor, attr):
                btn = getattr(editor, attr)
                btn.blockSignals(True)
                btn.setChecked(bool(payload.get(key, False)))
                btn.blockSignals(False)

        if hasattr(editor, "spin_spacing"):
            editor.spin_spacing.blockSignals(True)
            editor.spin_spacing.setValue(float(payload.get("letter_spacing", 0.0)))
            editor.spin_spacing.blockSignals(False)

        if hasattr(editor, "spin_rotation"):
            editor.spin_rotation.blockSignals(True)
            editor.spin_rotation.setValue(float(payload.get("rotation", 0.0)))
            editor.spin_rotation.blockSignals(False)

        editor.view_zoom = float(payload.get("view_zoom", 1.0))
        editor.apply_zoom()

        pdfs_dir = os.path.join(session_dir, "pdfs")
        blob_cache = {}

        if payload.get("has_document"):
            pdf_hash = payload.get("original_pdf_hash")
            pdf_path = os.path.join(pdfs_dir, f"{pdf_hash}.pdf") if pdf_hash else None
            if not pdf_path or not os.path.exists(pdf_path):
                logger.error(f"Session PDF blob missing: {pdf_path}")
                return False

            with open(pdf_path, "rb") as f:
                pdf_bytes = f.read()
            blob_cache[pdf_hash] = pdf_bytes

            editor.original_pdf_bytes = pdf_bytes
            editor.original_filename = payload.get("original_filename")
            editor.current_pdf_dir = payload.get("current_pdf_dir")
            editor.session_save_dir = payload.get("session_save_dir")
            editor.doc = fitz.open("pdf", editor.original_pdf_bytes)
            editor.load_pdf()

            editor.z_highlight = float(payload.get("z_highlight", 10.0))
            editor.z_general = float(payload.get("z_general", 100.0))
            editor.z_comment = float(payload.get("z_comment", 1000.0))

            items_state_json = payload.get("items_state_json", "{\"items\": []}")
            editor.restore_state(items_state_json)

            editor.undo_stack = _deserialize_history_stack(
                payload.get("undo_stack", []), pdfs_dir, blob_cache
            )
            editor.redo_stack = _deserialize_history_stack(
                payload.get("redo_stack", []), pdfs_dir, blob_cache
            )
            editor.update_undo_redo_buttons()

            search_query = payload.get("search_query", "")
            if search_query and hasattr(editor, "search_input"):
                editor.search_input.blockSignals(True)
                editor.search_input.setText(search_query)
                editor.search_input.blockSignals(False)
                editor.perform_search(search_query)
                saved_idx = int(payload.get("current_search_index", -1))
                if 0 <= saved_idx < len(editor.search_matches):
                    editor.current_search_index = saved_idx
                    editor.update_search_active_match()

            scroll_x = int(payload.get("scroll_x", 0))
            scroll_y = int(payload.get("scroll_y", 0))

            def _apply_scroll():
                try:
                    editor.view.horizontalScrollBar().setValue(scroll_x)
                    editor.view.verticalScrollBar().setValue(scroll_y)
                    editor.on_scroll_changed()
                except RuntimeError:
                    pass

            _apply_scroll()
            QTimer.singleShot(50, _apply_scroll)

        logger.info(f"Restored editor session successfully from {session_dir}")
        return True
    except Exception:
        logger.error("Failed to restore editor session", exc_info=True)
        return False


# ---------------------------------------------------------------------------
# Update Check Background Worker & Modal Dialog
# ---------------------------------------------------------------------------

class UpdateCheckWorker(QThread):
    finished_ok = pyqtSignal(object)  # ReleaseInfo
    finished_error = pyqtSignal(str)

    def __init__(
        self,
        current_version: str,
        api_url: str = GITHUB_LATEST_RELEASE_API,
        allow_insecure_local: bool = False,
        parent=None,
    ):
        super().__init__(parent)
        self.current_version = current_version
        self.api_url = api_url
        self.allow_insecure_local = allow_insecure_local

    def run(self):
        try:
            info = fetch_latest_release(
                self.current_version,
                api_url=self.api_url,
                allow_insecure_local=self.allow_insecure_local,
            )
            self.finished_ok.emit(info)
        except UpdateCheckError as e:
            self.finished_error.emit(str(e))
        except Exception as e:
            logger.error("Unexpected error checking for updates", exc_info=True)
            self.finished_error.emit(f"Unexpected error while checking for updates: {e}")


class UpdateCheckDialog(QDialog):
    """Modal dialog showing active vs. latest GitHub release with OK, Show on GitHub, and Update (Windows)."""

    def __init__(
        self,
        parent,
        current_version: str,
        build_number="Unknown",
        platform_system: Optional[str] = None,
        is_frozen: Optional[bool] = None,
        api_url: str = GITHUB_LATEST_RELEASE_API,
        allow_insecure_local: bool = False,
        auto_start: bool = True,
    ):
        super().__init__(parent)
        self.current_version = current_version or DEFAULT_APP_VERSION
        self.build_number = build_number
        self.platform_system = platform_system if platform_system is not None else platform.system()
        self.is_frozen = is_frozen if is_frozen is not None else getattr(sys, "frozen", False)
        self.api_url = api_url
        self.allow_insecure_local = allow_insecure_local

        self.release_info: Optional[ReleaseInfo] = None
        self.update_requested = False
        self.worker: Optional[UpdateCheckWorker] = None

        self.setWindowTitle("Check for Updates")
        self.setModal(True)
        self.setMinimumWidth(480)
        self.setStyleSheet(DIALOG_DARK_STYLESHEET)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 18)
        layout.setSpacing(14)

        # Header
        self.lbl_status_title = QLabel("🔍 Checking for Updates...")
        self.lbl_status_title.setStyleSheet("font-size: 16px; font-weight: bold; color: #ffffff;")
        layout.addWidget(self.lbl_status_title)

        self.lbl_status_subtitle = QLabel("Contacting GitHub to check for the latest release...")
        self.lbl_status_subtitle.setWordWrap(True)
        self.lbl_status_subtitle.setStyleSheet("font-size: 12px; color: #aaaaaa;")
        layout.addWidget(self.lbl_status_subtitle)

        # Version comparison card
        card = QFrame()
        card.setObjectName("card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(14, 12, 14, 12)
        card_layout.setSpacing(8)

        row_cur = QHBoxLayout()
        lbl_cur_title = QLabel("Current Release (Active):")
        lbl_cur_title.setStyleSheet("color: #9e9e9e; font-size: 13px;")
        self.lbl_current_val = QLabel(f"{self.current_version}  (Build #{self.build_number})")
        self.lbl_current_val.setStyleSheet("color: #ffffff; font-size: 13px; font-weight: bold;")
        row_cur.addWidget(lbl_cur_title)
        row_cur.addStretch()
        row_cur.addWidget(self.lbl_current_val)
        card_layout.addLayout(row_cur)

        row_lat = QHBoxLayout()
        lbl_lat_title = QLabel("Latest Release (GitHub):")
        lbl_lat_title.setStyleSheet("color: #9e9e9e; font-size: 13px;")
        self.lbl_latest_val = QLabel("Checking...")
        self.lbl_latest_val.setStyleSheet("color: #cccccc; font-size: 13px; font-weight: bold;")
        row_lat.addWidget(lbl_lat_title)
        row_lat.addStretch()
        row_lat.addWidget(self.lbl_latest_val)
        card_layout.addLayout(row_lat)

        self.lbl_asset_info = QLabel("")
        self.lbl_asset_info.setWordWrap(True)
        self.lbl_asset_info.setStyleSheet("color: #888888; font-size: 11px; margin-top: 2px;")
        self.lbl_asset_info.hide()
        card_layout.addWidget(self.lbl_asset_info)

        layout.addWidget(card)

        # Busy progress bar while checking
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedHeight(8)
        layout.addWidget(self.progress_bar)

        # Release notes box (shown when release notes exist)
        self.lbl_notes_header = QLabel("Release Notes:")
        self.lbl_notes_header.setStyleSheet("font-size: 12px; font-weight: bold; color: #cccccc;")
        self.lbl_notes_header.hide()
        layout.addWidget(self.lbl_notes_header)

        self.txt_notes = QPlainTextEdit()
        self.txt_notes.setReadOnly(True)
        self.txt_notes.setMaximumHeight(130)
        self.txt_notes.setFont(QFont("Segoe UI", 9))
        self.txt_notes.hide()
        layout.addWidget(self.txt_notes)

        # Inline note (e.g. session preservation info or non-frozen hint)
        self.lbl_hint = QLabel("")
        self.lbl_hint.setWordWrap(True)
        self.lbl_hint.setStyleSheet("font-size: 11px; color: #9cdcfe;")
        self.lbl_hint.hide()
        layout.addWidget(self.lbl_hint)

        # Buttons
        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)

        self.btn_github = QPushButton("🌐 Show on GitHub")
        self.btn_github.clicked.connect(self.open_github)
        btn_row.addWidget(self.btn_github)

        btn_row.addStretch()

        self.btn_update = QPushButton("⬇️ Update")
        self.btn_update.setObjectName("primaryButton")
        self.btn_update.clicked.connect(self.on_update_clicked)
        self.btn_update.hide()
        btn_row.addWidget(self.btn_update)

        self.btn_ok = QPushButton("OK")
        self.btn_ok.setDefault(True)
        self.btn_ok.clicked.connect(self.accept)
        btn_row.addWidget(self.btn_ok)

        layout.addLayout(btn_row)

        if auto_start:
            self.start_check()

    def start_check(self):
        worker = UpdateCheckWorker(
            self.current_version,
            api_url=self.api_url,
            allow_insecure_local=self.allow_insecure_local,
            parent=None,
        )
        _detached_threads.add(worker)

        def _on_worker_finished(w=worker):
            if self.worker is w:
                self.worker = None
            _detached_threads.discard(w)
            w.deleteLater()

        worker.finished.connect(_on_worker_finished)
        worker.finished_ok.connect(self.on_check_success)
        worker.finished_error.connect(self.on_check_error)
        self.worker = worker
        worker.start()

    def on_check_success(self, info: ReleaseInfo):
        self.release_info = info
        self.progress_bar.hide()

        self.lbl_latest_val.setText(info.tag_name)

        if info.is_update_available:
            self.lbl_status_title.setText("✨ New Release Available!")
            self.lbl_status_title.setStyleSheet("font-size: 16px; font-weight: bold; color: #4ec9b0;")
            self.lbl_status_subtitle.setText(
                f"A newer version ({info.tag_name}) is available on GitHub."
            )
            self.lbl_latest_val.setStyleSheet("color: #4ec9b0; font-size: 13px; font-weight: bold;")
        elif info.comparison == 0:
            self.lbl_status_title.setText("✅ You Are Up to Date")
            self.lbl_status_title.setStyleSheet("font-size: 16px; font-weight: bold; color: #6a9955;")
            self.lbl_status_subtitle.setText(
                "You are already running the latest release of Minimal PDF Editor."
            )
            self.lbl_latest_val.setStyleSheet("color: #ffffff; font-size: 13px; font-weight: bold;")
        else:
            self.lbl_status_title.setText("✅ Up to Date (Development / Newer Build)")
            self.lbl_status_title.setStyleSheet("font-size: 16px; font-weight: bold; color: #61afef;")
            self.lbl_status_subtitle.setText(
                f"Your active version ({self.current_version}) is newer than the latest GitHub release ({info.tag_name})."
            )
            self.lbl_latest_val.setStyleSheet("color: #cccccc; font-size: 13px; font-weight: bold;")

        if info.body:
            self.lbl_notes_header.show()
            self.txt_notes.setPlainText(info.body)
            self.txt_notes.show()

        # Windows direct update button handling
        is_windows = self.platform_system == "Windows"
        if is_windows and info.is_update_available:
            self.btn_update.show()
            if info.windows_download_url:
                size_txt = format_bytes(info.windows_asset_size) if info.windows_asset_size else "size unknown"
                self.lbl_asset_info.setText(
                    f"Windows Executable: {info.windows_asset_name} ({size_txt})"
                )
                self.lbl_asset_info.show()

                if self.is_frozen:
                    self.btn_update.setEnabled(True)
                    self.lbl_hint.setText(
                        "Clicking Update will close the app, download and replace the .exe, "
                        "and restart automatically with your current PDF and editing state."
                    )
                    self.lbl_hint.setStyleSheet("font-size: 11px; color: #9cdcfe;")
                    self.lbl_hint.show()
                else:
                    self.btn_update.setEnabled(False)
                    self.btn_update.setToolTip(
                        "Automatic update requires running the standalone Windows executable (.exe)."
                    )
                    self.lbl_hint.setText(
                        "Automatic update is only available when running the standalone Windows .exe "
                        "(currently running from Python source)."
                    )
                    self.lbl_hint.setStyleSheet("font-size: 11px; color: #dcdcaa;")
                    self.lbl_hint.show()
            else:
                self.btn_update.setEnabled(False)
                self.btn_update.setToolTip("No Windows .exe file was attached to this GitHub release.")
                self.lbl_hint.setText(
                    "This release does not include a Windows .exe asset. Click 'Show on GitHub' to view details."
                )
                self.lbl_hint.setStyleSheet("font-size: 11px; color: #dcdcaa;")
                self.lbl_hint.show()
        else:
            self.btn_update.hide()

        self.adjustSize()

    def on_check_error(self, error_msg: str):
        self.progress_bar.hide()
        self.lbl_status_title.setText("⚠️ Update Check Failed")
        self.lbl_status_title.setStyleSheet("font-size: 16px; font-weight: bold; color: #e06c75;")
        self.lbl_status_subtitle.setText(error_msg)
        self.lbl_latest_val.setText("Unavailable")
        self.lbl_latest_val.setStyleSheet("color: #e06c75; font-size: 13px; font-weight: bold;")
        self.btn_update.hide()
        self.adjustSize()

    def open_github(self):
        url = self.release_info.html_url if self.release_info else GITHUB_REPO_URL
        open_url_in_browser(url)

    def on_update_clicked(self):
        if self.release_info and self.release_info.windows_download_url and self.is_frozen:
            self.update_requested = True
            self.accept()

    def closeEvent(self, event):
        self._stop_worker_safely()
        super().closeEvent(event)

    def done(self, result):
        self._stop_worker_safely()
        super().done(result)

    def _stop_worker_safely(self):
        if self.worker is not None:
            w = self.worker
            self.worker = None
            try:
                w.finished_ok.disconnect(self.on_check_success)
            except Exception:
                pass
            try:
                w.finished_error.disconnect(self.on_check_error)
            except Exception:
                pass
            try:
                if w.isRunning():
                    w.wait(200)
            except RuntimeError:
                pass


# ---------------------------------------------------------------------------
# Automatic Updater Staging & Graphical Progress Window (Windows)
# ---------------------------------------------------------------------------

def prepare_and_launch_updater(
    editor,
    release_info: ReleaseInfo,
    current_version: str,
    target_exe: Optional[str] = None,
    updater_source_exe: Optional[str] = None,
    allow_insecure_local: bool = False,
    ready_timeout_seconds: float = 30.0,
) -> bool:
    """Save complete session state, launch standalone updater window, and close main app."""
    if target_exe is None:
        if sys.platform != "win32" or not getattr(sys, "frozen", False):
            QMessageBox.warning(
                editor,
                "Automatic Update Unavailable",
                "Automatic updating is only supported when running the standalone Windows executable (.exe).",
            )
            return False
        target_exe = os.path.abspath(sys.executable)

    target_exe = os.path.abspath(target_exe)
    target_dir = os.path.dirname(target_exe)

    writable, err_reason = check_directory_writable(target_dir)
    if not writable:
        QMessageBox.warning(
            editor,
            "Permission Required",
            f"Cannot automatically update because the application folder is not writable:\n\n"
            f"{target_dir}\n\n"
            f"Details: {err_reason}\n\n"
            f"Please run Minimal PDF Editor as Administrator or download the new release manually from GitHub.",
        )
        return False

    ts = int(time.time())
    pid = os.getpid()

    # Freeze user interaction while capturing session, staging updater exe, and waiting for window
    was_enabled = editor.isEnabled()
    editor.setEnabled(False)
    QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
    QApplication.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)

    def _restore_editor_ui():
        QApplication.restoreOverrideCursor()
        editor.setEnabled(was_enabled)

    # 1. Capture complete editing session
    sessions_root = os.path.join(get_app_local_data_dir(), "update_sessions")
    session_dir = os.path.join(sessions_root, f"session_{ts}_{pid}")
    try:
        capture_editor_session(editor, session_dir)
    except Exception as e:
        logger.error("Failed to save session before update", exc_info=True)
        shutil.rmtree(session_dir, ignore_errors=True)
        _restore_editor_ui()
        QMessageBox.critical(
            editor,
            "Update Aborted",
            f"Could not save your current editing state before updating:\n{e}\n\n"
            f"The update was cancelled so your work remains safe.",
        )
        return False

    # 2. Prepare temp updater copy so target_exe is not locked while replacing
    updater_root = os.path.join(tempfile.gettempdir(), "MinimalPDFEditor_Updater")
    updater_dir = os.path.join(updater_root, f"run_{ts}_{pid}")
    os.makedirs(updater_dir, exist_ok=True)

    ready_file = os.path.join(updater_dir, "updater_ready.flag")
    ack_file = os.path.join(updater_dir, "restored_ack.flag")
    manifest_path = os.path.join(updater_dir, "manifest.json")

    try:
        src_exe = updater_source_exe or target_exe
        updater_exe = os.path.join(updater_dir, "Minimal_PDF_Editor_Updater.exe")
        shutil.copy2(src_exe, updater_exe)

        manifest = {
            "target_exe": target_exe,
            "download_url": release_info.windows_download_url,
            "asset_name": release_info.windows_asset_name or PREFERRED_WINDOWS_ASSET_NAME,
            "expected_size": release_info.windows_asset_size,
            "expected_sha256": release_info.windows_asset_sha256,
            "current_version": current_version,
            "new_version": release_info.tag_name,
            "release_url": release_info.html_url,
            "pids_to_wait": get_pids_to_wait_for(target_exe),
            "session_dir": session_dir,
            "ready_file": ready_file,
            "ack_file": ack_file,
            "updater_dir": updater_dir,
            "allow_insecure_local": bool(allow_insecure_local),
        }
        with open(manifest_path, "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=2)

        clean_env = get_clean_subprocess_env()
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
        proc = subprocess.Popen(
            [updater_exe, "--updater", manifest_path],
            env=clean_env,
            cwd=updater_dir,
            close_fds=True,
            creationflags=creationflags,
        )
    except Exception as e:
        logger.error("Failed to launch updater process", exc_info=True)
        shutil.rmtree(session_dir, ignore_errors=True)
        shutil.rmtree(updater_dir, ignore_errors=True)
        _restore_editor_ui()
        QMessageBox.critical(
            editor,
            "Update Failed to Start",
            f"Could not launch the automatic updater:\n{e}",
        )
        return False

    # 3. Wait until the graphical updater window signals it is visible on screen
    ready = False
    deadline = time.monotonic() + ready_timeout_seconds
    try:
        while time.monotonic() < deadline:
            QApplication.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
            if os.path.exists(ready_file):
                ready = True
                break
            if proc.poll() is not None:
                break
            time.sleep(0.05)
    finally:
        QApplication.restoreOverrideCursor()

    if not ready:
        logger.error("Updater process exited or timed out before signaling readiness")
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                pass
        shutil.rmtree(session_dir, ignore_errors=True)
        shutil.rmtree(updater_dir, ignore_errors=True)
        editor.setEnabled(was_enabled)
        QMessageBox.critical(
            editor,
            "Update Failed to Start",
            "The automatic updater window did not start in time. "
            "Your application has been kept open and your work is untouched.",
        )
        return False

    # 4. Close the main application cleanly so the updater can replace the .exe
    logger.info("Updater is ready; closing main application for update.")
    editor.close()
    app = QApplication.instance()
    if app is not None:
        QTimer.singleShot(0, app.quit)
    return True


class StepRowWidget(QWidget):
    """Graphical row representing a single stage of the automatic update."""

    SPINNER_FRAMES = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]

    def __init__(self, step_number: int, title: str, parent=None):
        super().__init__(parent)
        self.step_number = step_number
        self.state = "pending"  # pending | active | done | error
        self._spinner_idx = 0

        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(12)

        self.lbl_icon = QLabel("○")
        self.lbl_icon.setFixedSize(26, 26)
        self.lbl_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_icon.setStyleSheet("font-size: 16px; color: #666666;")
        layout.addWidget(self.lbl_icon, 0, Qt.AlignmentFlag.AlignTop)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(2)

        self.lbl_title = QLabel(f"{step_number}. {title}")
        self.lbl_title.setStyleSheet("font-size: 13px; font-weight: bold; color: #888888;")
        text_col.addWidget(self.lbl_title)

        self.lbl_detail = QLabel("Waiting...")
        self.lbl_detail.setWordWrap(True)
        self.lbl_detail.setStyleSheet("font-size: 11px; color: #777777;")
        text_col.addWidget(self.lbl_detail)

        layout.addLayout(text_col, 1)

    def set_pending(self, detail: str = "Waiting..."):
        self.state = "pending"
        self.lbl_icon.setText("○")
        self.lbl_icon.setStyleSheet("font-size: 16px; color: #666666;")
        self.lbl_title.setStyleSheet("font-size: 13px; font-weight: bold; color: #888888;")
        self.lbl_detail.setText(detail)
        self.lbl_detail.setStyleSheet("font-size: 11px; color: #777777;")

    def set_active(self, detail: str):
        self.state = "active"
        self.lbl_icon.setText(self.SPINNER_FRAMES[self._spinner_idx])
        self.lbl_icon.setStyleSheet("font-size: 16px; color: #0098ff; font-weight: bold;")
        self.lbl_title.setStyleSheet("font-size: 13px; font-weight: bold; color: #ffffff;")
        self.lbl_detail.setText(detail)
        self.lbl_detail.setStyleSheet("font-size: 11px; color: #9cdcfe;")

    def set_detail(self, detail: str):
        self.lbl_detail.setText(detail)

    def set_done(self, detail: str):
        self.state = "done"
        self.lbl_icon.setText("✓")
        self.lbl_icon.setStyleSheet("font-size: 16px; color: #4caf50; font-weight: bold;")
        self.lbl_title.setStyleSheet("font-size: 13px; font-weight: bold; color: #d4d4d4;")
        self.lbl_detail.setText(detail)
        self.lbl_detail.setStyleSheet("font-size: 11px; color: #89d185;")

    def set_error(self, detail: str):
        self.state = "error"
        self.lbl_icon.setText("✕")
        self.lbl_icon.setStyleSheet("font-size: 16px; color: #f14c4c; font-weight: bold;")
        self.lbl_title.setStyleSheet("font-size: 13px; font-weight: bold; color: #f14c4c;")
        self.lbl_detail.setText(detail)
        self.lbl_detail.setStyleSheet("font-size: 11px; color: #f48771;")

    def tick_spinner(self):
        if self.state == "active":
            self._spinner_idx = (self._spinner_idx + 1) % len(self.SPINNER_FRAMES)
            self.lbl_icon.setText(self.SPINNER_FRAMES[self._spinner_idx])


class AutoUpdateWorker(QThread):
    step_started = pyqtSignal(int, str)
    step_detail = pyqtSignal(int, str)
    step_completed = pyqtSignal(int, str)
    download_progress = pyqtSignal(object, object, float)  # downloaded, total, speed_bps
    step_failed = pyqtSignal(int, str)
    step_cancelled = pyqtSignal(int, str)
    all_completed = pyqtSignal()

    def __init__(self, manifest: dict, parent=None):
        super().__init__(parent)
        self.manifest = dict(manifest)
        self._state_lock = threading.Lock()
        self._cancelled = False
        self.in_critical_replace = False
        self.in_non_cancellable_phase = False

    def request_cancel(self) -> bool:
        with self._state_lock:
            if self.in_non_cancellable_phase or self.in_critical_replace:
                return False
            self._cancelled = True
            return True

    def is_cancelled(self) -> bool:
        with self._state_lock:
            return self._cancelled

    def is_non_cancellable(self) -> bool:
        with self._state_lock:
            return bool(self.in_non_cancellable_phase or self.in_critical_replace)

    def run(self):
        target_exe = self.manifest["target_exe"]
        download_url = self.manifest["download_url"]
        asset_name = self.manifest.get("asset_name") or os.path.basename(target_exe)
        expected_size = self.manifest.get("expected_size")
        expected_sha256 = self.manifest.get("expected_sha256")
        pids_to_wait = self.manifest.get("pids_to_wait") or []
        session_dir = self.manifest.get("session_dir")
        ack_file = self.manifest.get("ack_file")
        updater_dir = self.manifest.get("updater_dir")
        allow_insecure_local = bool(self.manifest.get("allow_insecure_local", False))
        visual_pause = float(self.manifest.get("visual_pause_seconds", 0.35))
        restart_ack_timeout = float(self.manifest.get("restart_ack_timeout_seconds", 30.0))

        staging_exe = os.path.join(
            os.path.dirname(os.path.abspath(target_exe)),
            f".{os.path.basename(target_exe)}.update.tmp",
        )
        current_step = 0

        try:
            # --- Step 1: Closing Minimal PDF Editor ---
            current_step = 0
            self.step_started.emit(0, "Waiting for Minimal PDF Editor to close...")
            closed_ok = wait_for_pids_to_exit(
                pids_to_wait,
                target_exe=target_exe,
                timeout_seconds=30.0,
                cancel_check=self.is_cancelled,
                status_callback=lambda msg: self.step_detail.emit(0, msg),
            )
            if not closed_ok:
                raise UpdateStepError(
                    0,
                    "Minimal PDF Editor did not close in time. Please close any running windows and click Retry.",
                )
            self.step_completed.emit(0, "Application closed.")
            if visual_pause > 0:
                time.sleep(visual_pause)

            # --- Step 2: Downloading new .exe ---
            current_step = 1
            if self.is_cancelled():
                raise UpdateCancelledError("Update cancelled before download.")
            _safe_remove(staging_exe)
            self.step_started.emit(1, f"Downloading {asset_name}...")
            dl_info = download_file_with_progress(
                download_url,
                staging_exe,
                expected_size=expected_size,
                expected_sha256=expected_sha256,
                progress_callback=lambda d, t, spd: self.download_progress.emit(d, t, spd),
                cancel_check=self.is_cancelled,
                allow_insecure_local=allow_insecure_local,
            )
            verified_suffix = " (SHA-256 verified)" if dl_info["sha256_verified"] else ""
            self.step_completed.emit(
                1, f"Downloaded {format_bytes(dl_info['bytes'])}{verified_suffix}."
            )
            if visual_pause > 0:
                time.sleep(visual_pause)

            # --- Step 3: Replacing executable (non-cancellable through Step 4) ---
            current_step = 2
            with self._state_lock:
                if self._cancelled:
                    raise UpdateCancelledError("Update cancelled before replacing executable.")
                self.in_non_cancellable_phase = True
                self.in_critical_replace = True
            self.step_started.emit(2, f"Replacing {os.path.basename(target_exe)}...")
            try:
                replace_executable_safely(
                    target_exe,
                    staging_exe,
                    max_wait_seconds=15.0,
                    cancel_check=None,  # Never interrupt atomic swap mid-flight
                )
            finally:
                with self._state_lock:
                    self.in_critical_replace = False
            self.step_completed.emit(2, f"{os.path.basename(target_exe)} replaced successfully.")
            if visual_pause > 0:
                time.sleep(visual_pause)

            # --- Step 4: Restarting app with previous content & editing state ---
            current_step = 3
            self.step_started.emit(
                3, "Starting updated Minimal PDF Editor and restoring your previous session..."
            )
            if ack_file:
                _safe_remove(ack_file)

            proc = launch_updated_app(
                target_exe,
                session_dir=session_dir,
                ack_file=ack_file,
                cleanup_dir=updater_dir,
            )

            ack_status = None
            wait_limit = restart_ack_timeout if ack_file else 0.5
            deadline = time.monotonic() + wait_limit
            while time.monotonic() < deadline:
                if ack_file and os.path.exists(ack_file):
                    try:
                        with open(ack_file, "r", encoding="utf-8") as af:
                            ack_status = af.read().strip().lower()
                    except OSError:
                        ack_status = ""
                    break
                rc = proc.poll()
                if rc is not None:
                    if rc != 0:
                        raise UpdateStepError(
                            3, f"Updated application exited unexpectedly with code {rc}."
                        )
                    break
                time.sleep(0.1)

            if ack_status == "restored":
                self.step_completed.emit(
                    3, "Application restarted with your previous content and editing state."
                )
            elif ack_status == "failed":
                logger.warning("Updated app restarted, but reported session restoration failure.")
                self.step_completed.emit(
                    3, "Updated application restarted (previous session could not be restored)."
                )
            else:
                self.step_completed.emit(3, "Updated application launched.")

            with self._state_lock:
                self.in_non_cancellable_phase = False
            self.all_completed.emit()
        except UpdateCancelledError as e:
            with self._state_lock:
                self.in_non_cancellable_phase = False
                self.in_critical_replace = False
            _safe_remove(staging_exe)
            logger.info(f"Automatic update cancelled: {e}")
            self.step_cancelled.emit(current_step, str(e))
        except UpdateStepError as e:
            with self._state_lock:
                self.in_non_cancellable_phase = False
                self.in_critical_replace = False
            _safe_remove(staging_exe)
            logger.error(f"Update step {e.step_index} failed: {e}")
            self.step_failed.emit(e.step_index, str(e))
        except Exception as e:
            with self._state_lock:
                self.in_non_cancellable_phase = False
                self.in_critical_replace = False
            _safe_remove(staging_exe)
            logger.error("Unexpected error in AutoUpdateWorker", exc_info=True)
            self.step_failed.emit(current_step, f"Unexpected error: {e}")


class AutoUpdateWindow(QDialog):
    """Graphical progress window showing all 4 stages of the automatic update."""

    def __init__(self, manifest: dict, icon: Optional[QIcon] = None, auto_close_ms: int = 1600):
        super().__init__()
        self.manifest = dict(manifest)
        self.auto_close_ms = auto_close_ms
        self.worker: Optional[AutoUpdateWorker] = None
        self._started = False
        self._finished = False
        self._in_progress = False
        self._non_cancellable = False
        self._cancelling = False

        self.setWindowTitle("Minimal PDF Editor — Automatic Update")
        if icon is not None:
            self.setWindowIcon(icon)
        self.setMinimumSize(520, 410)
        self.setStyleSheet(DIALOG_DARK_STYLESHEET)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 18)
        layout.setSpacing(14)

        # Title & Version Transition
        self.lbl_header = QLabel("Updating Minimal PDF Editor")
        self.lbl_header.setStyleSheet("font-size: 17px; font-weight: bold; color: #ffffff;")
        layout.addWidget(self.lbl_header)

        cur_v = self.manifest.get("current_version", "")
        new_v = self.manifest.get("new_version", "")
        self.lbl_versions = QLabel(f"{cur_v}  →  {new_v}" if cur_v and new_v else "Automatic Update")
        self.lbl_versions.setStyleSheet("font-size: 13px; font-weight: bold; color: #4ec9b0;")
        layout.addWidget(self.lbl_versions)

        # Steps card
        steps_card = QFrame()
        steps_card.setObjectName("card")
        steps_layout = QVBoxLayout(steps_card)
        steps_layout.setContentsMargins(12, 10, 12, 10)
        steps_layout.setSpacing(4)

        self.step_rows = [
            StepRowWidget(1, "Closing Minimal PDF Editor"),
            StepRowWidget(2, "Downloading new executable (.exe)"),
            StepRowWidget(3, "Replacing application executable"),
            StepRowWidget(4, "Restarting with previous content & editing state"),
        ]
        for row in self.step_rows:
            steps_layout.addWidget(row)

        layout.addWidget(steps_card)

        # Overall / Download progress bar
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        layout.addWidget(self.progress_bar)

        # Error / status box
        self.lbl_footer_status = QLabel("Preparing update...")
        self.lbl_footer_status.setWordWrap(True)
        self.lbl_footer_status.setStyleSheet("font-size: 12px; color: #aaaaaa;")
        layout.addWidget(self.lbl_footer_status)

        # Action buttons (shown on failure/completion or cancel during download)
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        self.btn_github = QPushButton("🌐 Show on GitHub")
        self.btn_github.clicked.connect(self._open_github)
        self.btn_github.hide()
        btn_row.addWidget(self.btn_github)

        btn_row.addStretch()

        self.btn_restore = QPushButton("↩️ Restore Previous App")
        self.btn_restore.clicked.connect(self._restore_previous_app)
        self.btn_restore.hide()
        btn_row.addWidget(self.btn_restore)

        self.btn_retry = QPushButton("🔄 Retry")
        self.btn_retry.setObjectName("primaryButton")
        self.btn_retry.clicked.connect(self._retry_update)
        self.btn_retry.hide()
        btn_row.addWidget(self.btn_retry)

        self.btn_cancel_or_close = QPushButton("Cancel")
        self.btn_cancel_or_close.clicked.connect(self._on_cancel_or_close)
        btn_row.addWidget(self.btn_cancel_or_close)

        # Prevent QDialog auto-default from firing Cancel/Close on Enter/Return
        for btn in (self.btn_github, self.btn_restore, self.btn_retry, self.btn_cancel_or_close):
            btn.setAutoDefault(False)
            btn.setDefault(False)

        layout.addLayout(btn_row)

        # Timers
        self._start_timer = QTimer(self)
        self._start_timer.setSingleShot(True)
        self._start_timer.timeout.connect(self._signal_ready_and_start)

        self._auto_close_timer = QTimer(self)
        self._auto_close_timer.setSingleShot(True)
        self._auto_close_timer.timeout.connect(self.accept)

        # Spinner animation timer
        self._spinner_timer = QTimer(self)
        self._spinner_timer.timeout.connect(self._tick_spinners)
        self._spinner_timer.start(100)

    def showEvent(self, event):
        super().showEvent(event)
        if not self._started:
            self._started = True
            fw = self.focusWidget()
            if fw is not None:
                fw.clearFocus()
            self._start_timer.start(50)

    def _signal_ready_and_start(self):
        ready_file = self.manifest.get("ready_file")
        if ready_file:
            try:
                with open(ready_file, "w", encoding="utf-8") as f:
                    f.write("ready")
            except OSError as e:
                logger.error(f"Could not write ready_file {ready_file}: {e}")
        self._start_worker()

    def _start_worker(self):
        self._finished = False
        self._in_progress = True
        self._non_cancellable = False
        self._cancelling = False
        self._auto_close_timer.stop()
        self._set_primary_button(None)
        fw = self.focusWidget()
        if fw is not None:
            fw.clearFocus()
        self.btn_retry.hide()
        self.btn_restore.hide()
        self.btn_github.hide()
        self.btn_cancel_or_close.setText("Cancel")
        self.btn_cancel_or_close.setEnabled(True)
        for row in self.step_rows:
            row.set_pending()
        self.progress_bar.setRange(0, 0)
        self.lbl_footer_status.setText("Update in progress...")
        self.lbl_footer_status.setStyleSheet("font-size: 12px; color: #aaaaaa;")

        worker = AutoUpdateWorker(self.manifest, parent=None)
        _detached_threads.add(worker)

        def _on_worker_finished(w=worker):
            if self.worker is w:
                self.worker = None
                if not self._finished:
                    self._in_progress = False
                    self._non_cancellable = False
                    self._cancelling = False
            _detached_threads.discard(w)
            w.deleteLater()

        worker.finished.connect(_on_worker_finished)
        worker.step_started.connect(self._on_step_started)
        worker.step_detail.connect(self._on_step_detail)
        worker.step_completed.connect(self._on_step_completed)
        worker.download_progress.connect(self._on_download_progress)
        worker.step_failed.connect(self._on_step_failed)
        worker.step_cancelled.connect(self._on_step_cancelled)
        worker.all_completed.connect(self._on_all_completed)
        self.worker = worker
        worker.start()

    def _tick_spinners(self):
        for row in self.step_rows:
            row.tick_spinner()

    def _on_step_started(self, idx: int, detail: str):
        if 0 <= idx < len(self.step_rows):
            self.step_rows[idx].set_active(detail)
        if idx == 0:
            self.progress_bar.setRange(0, 0)
            if not self._cancelling:
                self.lbl_footer_status.setText("Closing running application...")
        elif idx == 1:
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(0)
            if not self._cancelling:
                self.lbl_footer_status.setText("Downloading update from GitHub...")
        elif idx == 2:
            self._non_cancellable = True
            self.btn_cancel_or_close.setEnabled(False)
            self.progress_bar.setRange(0, 0)
            self.lbl_footer_status.setText("Replacing executable — please do not close this window...")
        elif idx == 3:
            self._non_cancellable = True
            self.btn_cancel_or_close.setEnabled(False)
            self.progress_bar.setRange(0, 0)
            self.lbl_footer_status.setText("Restarting Minimal PDF Editor with your previous session...")

    def _on_step_detail(self, idx: int, detail: str):
        if 0 <= idx < len(self.step_rows):
            self.step_rows[idx].set_detail(detail)

    def _on_step_completed(self, idx: int, detail: str):
        if 0 <= idx < len(self.step_rows):
            self.step_rows[idx].set_done(detail)
        if idx == 1:
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(100)

    def _on_download_progress(self, downloaded: int, total: int, speed_bps: float):
        if total > 0:
            pct = max(0, min(100, int((downloaded * 100) / total)))
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(pct)
            detail = (
                f"{format_bytes(downloaded)} / {format_bytes(total)} ({pct}%) — "
                f"{format_bytes(int(speed_bps))}/s"
            )
        else:
            self.progress_bar.setRange(0, 0)
            detail = f"{format_bytes(downloaded)} downloaded — {format_bytes(int(speed_bps))}/s"
        self.step_rows[1].set_detail(detail)

    def _set_primary_button(self, primary_btn: Optional[QPushButton]):
        for btn in (self.btn_retry, self.btn_restore):
            is_primary = btn is primary_btn
            btn.setObjectName("primaryButton" if is_primary else "")
            btn.setDefault(is_primary)
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        self.btn_github.setDefault(False)
        self.btn_cancel_or_close.setDefault(primary_btn is self.btn_cancel_or_close)
        if primary_btn is not None:
            primary_btn.setFocus()

    def _on_step_failed(self, idx: int, error_msg: str):
        self._finished = True
        self._in_progress = False
        self._non_cancellable = False
        self._cancelling = False
        if 0 <= idx < len(self.step_rows):
            self.step_rows[idx].set_error(error_msg)
        self.progress_bar.setRange(0, 100)
        self.lbl_header.setText("Update Failed")
        self.lbl_header.setStyleSheet("font-size: 17px; font-weight: bold; color: #f14c4c;")
        self.lbl_footer_status.setText(
            "You can retry the update or restore the previous version with your saved session."
        )
        self.lbl_footer_status.setStyleSheet("font-size: 12px; color: #f48771;")

        self.btn_retry.show()
        if self.manifest.get("target_exe"):
            self.btn_restore.show()
        self.btn_github.show()
        self.btn_cancel_or_close.setText("Close")
        self.btn_cancel_or_close.setEnabled(True)
        self._set_primary_button(self.btn_retry)

    def _on_step_cancelled(self, idx: int, cancel_msg: str):
        self._finished = True
        self._in_progress = False
        self._non_cancellable = False
        self._cancelling = False
        if 0 <= idx < len(self.step_rows):
            self.step_rows[idx].set_error(cancel_msg)
        self.progress_bar.setRange(0, 100)
        self.lbl_header.setText("Update Cancelled")
        self.lbl_header.setStyleSheet("font-size: 17px; font-weight: bold; color: #dcdcaa;")
        self.lbl_footer_status.setText(
            "The update was cancelled. Click 'Restore Previous App' to reopen Minimal PDF Editor with your saved session."
        )
        self.lbl_footer_status.setStyleSheet("font-size: 12px; color: #dcdcaa;")

        has_target = bool(self.manifest.get("target_exe"))
        if has_target:
            self.btn_restore.show()
        self.btn_retry.show()
        self.btn_github.show()
        self.btn_cancel_or_close.setText("Close")
        self.btn_cancel_or_close.setEnabled(True)
        self._set_primary_button(self.btn_restore if has_target else self.btn_retry)

    def _on_all_completed(self):
        self._finished = True
        self._in_progress = False
        self._non_cancellable = False
        self._cancelling = False
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)
        self.lbl_header.setText("✅ Update Complete!")
        self.lbl_header.setStyleSheet("font-size: 17px; font-weight: bold; color: #4ec9b0;")
        self.lbl_footer_status.setText("Minimal PDF Editor has been updated and restarted.")
        self.lbl_footer_status.setStyleSheet("font-size: 12px; color: #89d185;")
        self.btn_cancel_or_close.setText("Close")
        self.btn_cancel_or_close.setEnabled(True)
        self._set_primary_button(self.btn_cancel_or_close)

        if self.auto_close_ms >= 0:
            self._auto_close_timer.start(self.auto_close_ms)

    def _retry_update(self):
        self.lbl_header.setText("Updating Minimal PDF Editor")
        self.lbl_header.setStyleSheet("font-size: 17px; font-weight: bold; color: #ffffff;")
        self._start_worker()

    def _restore_previous_app(self):
        target_exe = self.manifest.get("target_exe")
        session_dir = self.manifest.get("session_dir")
        updater_dir = self.manifest.get("updater_dir")
        if not target_exe or not os.path.exists(target_exe):
            QMessageBox.critical(
                self,
                "Restore Failed",
                f"Could not find the application executable to restore:\n{target_exe or '(unknown)'}",
            )
            return
        try:
            launch_updated_app(
                target_exe,
                session_dir=session_dir,
                ack_file=None,
                cleanup_dir=updater_dir,
            )
        except Exception as e:
            QMessageBox.critical(self, "Restore Failed", f"Could not restart previous app:\n{e}")
            return
        self.accept()

    def _open_github(self):
        open_url_in_browser(self.manifest.get("release_url") or GITHUB_RELEASES_URL)

    def _is_worker_running(self) -> bool:
        if self.worker is None:
            return False
        try:
            return bool(self.worker.isRunning())
        except RuntimeError:
            self.worker = None
            return False

    def _is_non_cancellable(self) -> bool:
        if self._finished:
            return False
        if self._non_cancellable:
            return True
        if self.worker is None:
            return False
        try:
            return bool(self.worker.isRunning() and self.worker.is_non_cancellable())
        except RuntimeError:
            self.worker = None
            return False

    def _is_active_cancellable(self) -> bool:
        if self._finished or self._is_non_cancellable():
            return False
        return bool(self._in_progress or self._is_worker_running())

    def _on_cancel_or_close(self):
        if self._finished:
            self.accept()
            return
        if self._is_non_cancellable():
            return
        if not self._in_progress and not self._is_worker_running():
            self._start_timer.stop()
            self.reject()
            return
        if self._is_worker_running():
            try:
                accepted = self.worker.request_cancel()
            except RuntimeError:
                self.worker = None
                return
            if not accepted:
                self._non_cancellable = True
                self.btn_cancel_or_close.setEnabled(False)
                return
            self._cancelling = True
            self.btn_cancel_or_close.setEnabled(False)
            self.lbl_footer_status.setText("Cancelling update...")

    def _cleanup_worker(self):
        self._start_timer.stop()
        self._auto_close_timer.stop()
        self._spinner_timer.stop()
        self._in_progress = False
        self._non_cancellable = False
        self._cancelling = False
        if self.worker is not None:
            w = self.worker
            self.worker = None
            for sig, slot in (
                (w.step_started, self._on_step_started),
                (w.step_detail, self._on_step_detail),
                (w.step_completed, self._on_step_completed),
                (w.download_progress, self._on_download_progress),
                (w.step_failed, self._on_step_failed),
                (w.step_cancelled, self._on_step_cancelled),
                (w.all_completed, self._on_all_completed),
            ):
                try:
                    sig.disconnect(slot)
                except Exception:
                    pass
            try:
                if w.isRunning():
                    if not self._finished:
                        w.request_cancel()
                    w.wait(5000)
            except RuntimeError:
                pass

    def reject(self):
        if self._is_non_cancellable():
            return
        if self._is_active_cancellable():
            self._on_cancel_or_close()
            return
        super().reject()

    def done(self, result):
        if self._is_non_cancellable():
            return
        if result == QDialog.DialogCode.Rejected and self._is_active_cancellable():
            self._on_cancel_or_close()
            return
        self._cleanup_worker()
        super().done(result)

    def closeEvent(self, event):
        if self._is_non_cancellable():
            event.ignore()
            return
        if self._is_active_cancellable():
            # Cancel cleanly and keep window visible so the user can click 'Restore Previous App'
            self._on_cancel_or_close()
            event.ignore()
            return
        self._cleanup_worker()
        super().closeEvent(event)


def run_updater_mode(manifest_path: str, icon_path: Optional[str] = None) -> int:
    """Entry point when Minimal_PDF_Editor.exe is launched with --updater <manifest_path>."""
    app = QApplication(sys.argv)
    fusion = QStyleFactory.create("Fusion")
    if fusion is not None:
        app.setStyle(fusion)
    pal = QPalette()
    pal.setColor(QPalette.ColorRole.Window, QColor("#1e1e1e"))
    pal.setColor(QPalette.ColorRole.WindowText, QColor("#cccccc"))
    pal.setColor(QPalette.ColorRole.Base, QColor("#252526"))
    pal.setColor(QPalette.ColorRole.Text, QColor("#ffffff"))
    pal.setColor(QPalette.ColorRole.Button, QColor("#333333"))
    pal.setColor(QPalette.ColorRole.ButtonText, QColor("#dcdcdc"))
    pal.setColor(QPalette.ColorRole.Highlight, QColor("#007acc"))
    pal.setColor(QPalette.ColorRole.HighlightedText, QColor("#ffffff"))
    app.setPalette(pal)
    app.setOrganizationName("MinimalPDFEditor")
    app.setApplicationName("MinimalPDFEditor-Updater")

    icon = None
    if icon_path and os.path.exists(icon_path):
        candidate = QIcon(icon_path)
        if not candidate.isNull():
            icon = candidate
            app.setWindowIcon(icon)

    if not os.path.exists(manifest_path):
        logger.error(f"Updater manifest not found: {manifest_path}")
        QMessageBox.critical(None, "Update Error", f"Update manifest not found:\n{manifest_path}")
        return 1

    try:
        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
    except Exception as e:
        logger.error(f"Failed to read updater manifest: {e}", exc_info=True)
        QMessageBox.critical(None, "Update Error", f"Invalid update manifest:\n{e}")
        return 1

    window = AutoUpdateWindow(manifest, icon=icon)
    window.show()
    window.raise_()
    window.activateWindow()
    return app.exec()
