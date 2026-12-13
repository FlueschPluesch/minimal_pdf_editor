import hashlib
import http.client
import logging
import os
import re
import selectors
import shutil
import socket
import ssl
import struct
import threading
import time
import urllib.error
import urllib.request
from typing import Callable, Optional

from updater.constants import (
    MAX_DOWNLOAD_BYTES,
    UpdateCancelledError,
    UpdateStepError,
    resolve_facade_attr,
)
from updater.github_client import _SafeRedirectHandler, format_bytes, is_safe_github_url
from updater.process_utils import _clear_readonly_if_needed

logger = logging.getLogger(__name__)

_PE_VALID_MACHINES = {0x8664, 0x014C}  # IMAGE_FILE_MACHINE_AMD64, IMAGE_FILE_MACHINE_I386
_IMAGE_FILE_EXECUTABLE_IMAGE = 0x0002
_IMAGE_FILE_DLL = 0x2000


def validate_windows_pe_executable(file_path: str) -> tuple:
    """Validate DOS header, PE signature, COFF machine type, and executable (non-DLL) flags."""
    try:
        file_size = os.path.getsize(file_path)
        if file_size < 64:
            return False, "File is too small to be a valid Windows executable (.exe)."
        with open(file_path, "rb") as f:
            dos_header = f.read(64)
            if len(dos_header) < 64 or dos_header[:2] != b"MZ":
                return False, "File is not a valid Windows executable (.exe)."
            e_lfanew = struct.unpack_from("<I", dos_header, 0x3C)[0]
            if e_lfanew < 64 or e_lfanew + 24 > file_size:
                return False, "File has an invalid Windows PE header offset."
            f.seek(e_lfanew)
            pe_hdr = f.read(24)
            if len(pe_hdr) < 24 or pe_hdr[:4] != b"PE\x00\x00":
                return False, "File is missing a valid Windows PE signature."
            machine = struct.unpack_from("<H", pe_hdr, 4)[0]
            if machine not in _PE_VALID_MACHINES:
                return False, f"Executable has unsupported architecture (machine=0x{machine:04x})."
            characteristics = struct.unpack_from("<H", pe_hdr, 22)[0]
            if not (characteristics & _IMAGE_FILE_EXECUTABLE_IMAGE):
                return False, "PE file is not marked as executable."
            if characteristics & _IMAGE_FILE_DLL:
                return False, "PE file is a DLL rather than a Windows executable (.exe)."
        return True, ""
    except OSError as e:
        return False, f"Could not inspect downloaded executable: {e}"


def _safe_remove(path: str):
    if not path or not os.path.exists(path):
        return
    try:
        os.remove(path)
    except PermissionError:
        resolve_facade_attr("_clear_readonly_if_needed", _clear_readonly_if_needed)(path)
        try:
            os.remove(path)
        except OSError:
            pass
    except OSError:
        pass


def _wait_socket_event(raw_sock, event_mask: int, wait_for: float) -> bool:
    """Wait up to wait_for seconds for raw_sock readiness via DefaultSelector (avoids POSIX FD_SETSIZE limits)."""
    with selectors.DefaultSelector() as sel:
        sel.register(raw_sock, event_mask)
        return bool(sel.select(timeout=wait_for))


def _abort_socket(raw_sock) -> None:
    """Best-effort immediate shutdown/close of the underlying OS socket to unblock stalled reads on cancellation."""
    if raw_sock is None:
        return
    try:
        socket.socket.shutdown(raw_sock, socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        real_close = getattr(socket.socket, "_real_close", None)
        if callable(real_close):
            real_close(raw_sock)
        else:
            socket.socket.close(raw_sock)
    except OSError:
        pass


def _read_http_chunk_cancellable(
    resp,
    raw_sock,
    buf_size: int,
    timeout: float,
    read_slice_timeout: float,
    last_data_time: float,
    cancel_check: Optional[Callable[[], bool]],
) -> bytes:
    """Read a chunk using selector slices so cancellation interrupts stalls without tripping SocketIO._timeout_occurred."""
    is_ssl = isinstance(raw_sock, ssl.SSLSocket)
    while True:
        if cancel_check and cancel_check():
            raise UpdateCancelledError("Download cancelled by user.")
        if resp.isclosed():
            return b""
        if not getattr(resp, "chunked", False) and getattr(resp, "length", None) == 0:
            return b""

        is_chunked = bool(getattr(resp, "chunked", False))
        awaiting_chunk_header = is_chunked and getattr(resp, "chunk_left", None) in (None, 0)

        # For HTTPS (SSLSocket) when not inside chunked readline(), drive read1() non-blockingly so
        # partial TLS records or TLS 1.3 post-handshake control records raise SSLWantReadError/SSLWantWriteError
        # immediately without blocking for the full socket timeout or tripping SocketIO._timeout_occurred.
        if is_ssl and not awaiting_chunk_header:
            if raw_sock.fileno() == -1:
                if cancel_check and cancel_check():
                    raise UpdateCancelledError("Download cancelled by user.")
                return resp.read1(buf_size)
            old_to = raw_sock.gettimeout()
            raw_sock.setblocking(False)
            want_event = None
            try:
                return resp.read1(buf_size)
            except ssl.SSLWantReadError:
                want_event = selectors.EVENT_READ
            except ssl.SSLWantWriteError:
                want_event = selectors.EVENT_WRITE
            finally:
                try:
                    if raw_sock.fileno() != -1:
                        raw_sock.settimeout(old_to)
                except OSError:
                    pass

            if cancel_check and cancel_check():
                raise UpdateCancelledError("Download cancelled by user.")
            remaining = timeout - (time.monotonic() - last_data_time)
            if remaining <= 0:
                raise UpdateStepError(1, "Download timed out.")
            wait_for = min(read_slice_timeout, remaining)
            if raw_sock.fileno() == -1:
                continue
            _wait_socket_event(raw_sock, want_event, wait_for)
            if cancel_check and cancel_check():
                raise UpdateCancelledError("Download cancelled by user.")
            if time.monotonic() - last_data_time >= timeout:
                raise UpdateStepError(1, "Download timed out.")
            continue

        has_buffered = False
        want_event = selectors.EVENT_READ
        try:
            if hasattr(raw_sock, "pending") and raw_sock.pending() > 0:
                has_buffered = True
            elif resp.fp is not None and hasattr(resp.fp, "peek"):
                old_to = raw_sock.gettimeout()
                raw_sock.setblocking(False)
                try:
                    if resp.fp.peek(1):
                        has_buffered = True
                except ssl.SSLWantWriteError:
                    has_buffered = False
                    want_event = selectors.EVENT_WRITE
                except (BlockingIOError, ssl.SSLWantReadError):
                    has_buffered = False
                finally:
                    try:
                        if raw_sock.fileno() != -1:
                            raw_sock.settimeout(old_to)
                    except OSError:
                        pass
        except OSError:
            has_buffered = True

        if has_buffered:
            return resp.read1(buf_size)

        remaining = timeout - (time.monotonic() - last_data_time)
        if remaining <= 0:
            raise UpdateStepError(1, "Download timed out.")
        wait_for = min(read_slice_timeout, remaining)
        if raw_sock.fileno() == -1:
            if cancel_check and cancel_check():
                raise UpdateCancelledError("Download cancelled by user.")
            return resp.read1(buf_size)

        if _wait_socket_event(raw_sock, want_event, wait_for):
            if cancel_check and cancel_check():
                raise UpdateCancelledError("Download cancelled by user.")
            return resp.read1(buf_size)
        if cancel_check and cancel_check():
            raise UpdateCancelledError("Download cancelled by user.")
        if time.monotonic() - last_data_time >= timeout:
            raise UpdateStepError(1, "Download timed out.")


def download_file_with_progress(
    url: str,
    dest_path: str,
    expected_size: Optional[int] = None,
    expected_sha256: Optional[str] = None,
    progress_callback: Optional[Callable[[int, int, float], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    allow_insecure_local: bool = False,
    timeout: int = 30,
    require_sha256: bool = True,
    max_bytes: int = MAX_DOWNLOAD_BYTES,
) -> dict:
    """Download an .exe file to dest_path with live progress and integrity checks."""
    safe_url_fn = resolve_facade_attr("is_safe_github_url", is_safe_github_url)
    validate_pe_fn = resolve_facade_attr("validate_windows_pe_executable", validate_windows_pe_executable)
    if not safe_url_fn(url, allow_insecure_local=allow_insecure_local):
        raise UpdateStepError(1, f"Blocked unsafe download URL: {url}")

    normalized_sha256 = None
    if expected_sha256 is not None:
        if isinstance(expected_sha256, str) and re.fullmatch(
            r"[0-9a-fA-F]{64}", expected_sha256.strip()
        ):
            normalized_sha256 = expected_sha256.strip().lower()
        else:
            raise UpdateStepError(1, "Invalid expected SHA-256 digest format.")

    if require_sha256 and not normalized_sha256:
        raise UpdateStepError(
            1,
            "SHA-256 checksum is missing for this release. "
            "Please click 'Show on GitHub' to download manually.",
        )

    if expected_size is not None and expected_size > max_bytes:
        raise UpdateStepError(
            1,
            f"Release asset exceeds maximum allowed download size ({format_bytes(max_bytes)}).",
        )
    max_allowed = (
        min(expected_size, max_bytes)
        if (expected_size is not None and expected_size > 0)
        else max_bytes
    )

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "MinimalPDFEditor-Updater",
            "Accept": "application/octet-stream",
        },
    )
    safe_remove_fn = resolve_facade_attr("_safe_remove", _safe_remove)
    redirect_cls = resolve_facade_attr("_SafeRedirectHandler", _SafeRedirectHandler)
    opener = urllib.request.build_opener(
        redirect_cls(allow_insecure_local=allow_insecure_local, allow_cdn_hosts=True)
    )

    downloaded = 0
    hasher = hashlib.sha256()
    start_time = time.monotonic()
    last_emit = 0.0
    read_slice_timeout = min(0.5, max(0.1, float(timeout)))

    try:
        with opener.open(req, timeout=timeout) as resp:
            final_url = resp.geturl()
            if final_url and not safe_url_fn(
                final_url,
                allow_insecure_local=allow_insecure_local,
                allow_cdn_hosts=True,
            ):
                raise UpdateStepError(1, f"Blocked insecure redirect to: {final_url}")

            raw_sock = getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None)
            use_select_reader = (
                isinstance(resp, http.client.HTTPResponse)
                and isinstance(raw_sock, socket.socket)
                and hasattr(resp, "read1")
            )
            if use_select_reader:
                try:
                    raw_sock.settimeout(float(timeout))
                except OSError:
                    pass

            content_length_hdr = (resp.headers.get("Content-Length") or "").strip()
            content_length = (
                int(content_length_hdr)
                if content_length_hdr and content_length_hdr.isascii() and content_length_hdr.isdigit()
                else None
            )
            if content_length is not None and content_length > max_allowed:
                raise UpdateStepError(
                    1,
                    f"Downloaded file size exceeds limit ({format_bytes(content_length)} > {format_bytes(max_allowed)}).",
                )
            total_bytes = content_length or expected_size or 0

            last_data_time = time.monotonic()
            cancel_watch_stop = threading.Event()
            cancel_watcher = None
            cancel_owner = getattr(cancel_check, "__self__", None) if cancel_check else None
            cancel_closer = None
            if use_select_reader and cancel_check is not None:
                cancel_closer = lambda _s=raw_sock: _abort_socket(_s)
                reg_fn = getattr(cancel_owner, "_register_cancel_closer", None)
                if callable(reg_fn):
                    reg_fn(cancel_closer)

                def _watch_cancel():
                    while not cancel_watch_stop.wait(0.05):
                        try:
                            if cancel_check():
                                _abort_socket(raw_sock)
                                return
                        except Exception:
                            return

                cancel_watcher = threading.Thread(
                    target=_watch_cancel,
                    name="mpe-download-cancel-watch",
                    daemon=True,
                )
                cancel_watcher.start()

            try:
                with open(dest_path, "wb") as out_f:
                    while True:
                        if cancel_check and cancel_check():
                            raise UpdateCancelledError("Download cancelled by user.")

                        try:
                            if use_select_reader:
                                chunk = _read_http_chunk_cancellable(
                                    resp,
                                    raw_sock,
                                    65536,
                                    float(timeout),
                                    read_slice_timeout,
                                    last_data_time,
                                    cancel_check,
                                )
                            else:
                                chunk = resp.read(65536)
                        except (socket.timeout, TimeoutError) as te:
                            if cancel_check and cancel_check():
                                raise UpdateCancelledError("Download cancelled by user.") from te
                            raise UpdateStepError(1, "Download timed out.") from te
                        except (OSError, http.client.HTTPException, ValueError) as io_err:
                            if cancel_check and cancel_check():
                                raise UpdateCancelledError("Download cancelled by user.") from io_err
                            raise

                        if not chunk:
                            if cancel_check and cancel_check():
                                raise UpdateCancelledError("Download cancelled by user.")
                            break
                        last_data_time = time.monotonic()
                        if downloaded + len(chunk) > max_allowed:
                            raise UpdateStepError(
                                1,
                                f"Downloaded file exceeded allowed size limit ({format_bytes(max_allowed)}).",
                            )
                        out_f.write(chunk)
                        hasher.update(chunk)
                        downloaded += len(chunk)

                        now = time.monotonic()
                        if progress_callback and (now - last_emit >= 0.05 or downloaded == total_bytes):
                            elapsed = max(now - start_time, 0.001)
                            progress_callback(downloaded, total_bytes, downloaded / elapsed)
                            last_emit = now
            finally:
                cancel_watch_stop.set()
                if cancel_closer is not None:
                    unreg_fn = getattr(cancel_owner, "_unregister_cancel_closer", None)
                    if callable(unreg_fn):
                        unreg_fn(cancel_closer)
                if cancel_watcher is not None:
                    cancel_watcher.join(timeout=1.0)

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

            pe_ok, pe_reason = validate_pe_fn(dest_path)
            if not pe_ok:
                raise UpdateStepError(1, pe_reason)

            actual_sha256 = hasher.hexdigest().lower()
            if normalized_sha256 and actual_sha256 != normalized_sha256:
                raise UpdateStepError(
                    1,
                    "Downloaded executable failed SHA-256 integrity verification.",
                )

            return {
                "bytes": downloaded,
                "sha256": actual_sha256,
                "sha256_verified": bool(normalized_sha256),
            }
    except (UpdateCancelledError, UpdateStepError):
        safe_remove_fn(dest_path)
        raise
    except urllib.error.HTTPError as e:
        safe_remove_fn(dest_path)
        raise UpdateStepError(1, f"Download failed with HTTP error {e.code}.") from e
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError) as e:
        safe_remove_fn(dest_path)
        if cancel_check and cancel_check():
            raise UpdateCancelledError("Download cancelled by user.") from e
        raise UpdateStepError(1, f"Download failed: {e}") from e


def replace_executable_safely(
    target_exe: str,
    downloaded_exe: str,
    max_wait_seconds: float = 15.0,
    cancel_check: Optional[Callable[[], bool]] = None,
    keep_backup: bool = False,
) -> Optional[str]:
    """Atomically replace target_exe with downloaded_exe with automatic rollback.

    When keep_backup=True, preserves target_exe + '.old.bak' and returns its path
    so callers can roll back if launching the updated binary fails in Step 4.
    """
    if not os.path.exists(downloaded_exe):
        raise UpdateStepError(2, "Downloaded executable file is missing.")

    validate_pe_fn = resolve_facade_attr("validate_windows_pe_executable", validate_windows_pe_executable)
    pe_ok, pe_reason = validate_pe_fn(downloaded_exe)
    if not pe_ok:
        raise UpdateStepError(2, f"Staged update file is not a valid Windows executable: {pe_reason}")

    safe_remove_fn = resolve_facade_attr("_safe_remove", _safe_remove)
    clear_ro_fn = resolve_facade_attr("_clear_readonly_if_needed", _clear_readonly_if_needed)

    target_dir = os.path.dirname(os.path.abspath(target_exe))
    backup_exe = target_exe + ".old.bak"

    # Ensure downloaded_exe is on the same directory/volume as target_exe for atomic replace
    staged_local = downloaded_exe
    created_local_copy = False
    if os.path.normcase(
        os.path.realpath(os.path.dirname(os.path.abspath(downloaded_exe)))
    ) != os.path.normcase(os.path.realpath(target_dir)):
        staged_local = os.path.join(target_dir, f".{os.path.basename(target_exe)}.staged.tmp")
        try:
            shutil.copy2(downloaded_exe, staged_local)
            clear_ro_fn(staged_local)
            created_local_copy = True
        except OSError as e:
            safe_remove_fn(staged_local)
            raise UpdateStepError(2, f"Could not stage update file in target directory: {e}") from e

    deadline = time.monotonic() + max_wait_seconds
    last_err = None
    backup_holds_original = False

    def _attempt_rollback() -> bool:
        nonlocal backup_holds_original
        if backup_holds_original and os.path.exists(backup_exe) and not os.path.exists(target_exe):
            try:
                clear_ro_fn(backup_exe)
                os.replace(backup_exe, target_exe)
                backup_holds_original = False
                return True
            except OSError as rb_err:
                logger.error(f"Rollback failed: {rb_err}")
                return False
        return True

    try:
        while True:
            if cancel_check and cancel_check():
                _attempt_rollback()
                raise UpdateCancelledError("Update cancelled before file replacement.")

            try:
                if not backup_holds_original:
                    if os.path.exists(target_exe):
                        safe_remove_fn(backup_exe)
                        clear_ro_fn(target_exe)
                        os.replace(target_exe, backup_exe)
                        backup_holds_original = True
                    elif os.path.exists(backup_exe):
                        # Never delete a surviving backup when target_exe is already missing!
                        backup_holds_original = True

                try:
                    os.replace(staged_local, target_exe)
                except Exception as swap_err:
                    # Roll back backup immediately; if rollback transiently fails,
                    # keep backup_holds_original=True so retries never delete backup_exe.
                    _attempt_rollback()
                    raise swap_err

                if created_local_copy:
                    safe_remove_fn(downloaded_exe)
                if not keep_backup:
                    safe_remove_fn(backup_exe)
                    return None
                return backup_exe if (backup_holds_original and os.path.exists(backup_exe)) else None
            except PermissionError as e:
                last_err = e
            except OSError as e:
                last_err = e

            if time.monotonic() >= deadline:
                # Final best-effort rollback retries before reporting failure
                for _ in range(5):
                    if _attempt_rollback():
                        break
                    time.sleep(0.1)
                raise UpdateStepError(
                    2,
                    f"Could not replace {os.path.basename(target_exe)} (file may still be locked): {last_err}",
                )
            time.sleep(0.25)
    finally:
        if created_local_copy and os.path.exists(staged_local):
            safe_remove_fn(staged_local)
