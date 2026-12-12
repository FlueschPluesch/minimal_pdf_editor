import hashlib
import http.client
import logging
import os
import re
import shutil
import socket
import struct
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
        _clear_readonly_if_needed(path)
        try:
            os.remove(path)
        except OSError:
            pass
    except OSError:
        pass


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
    opener = urllib.request.build_opener(
        _SafeRedirectHandler(allow_insecure_local=allow_insecure_local)
    )

    downloaded = 0
    hasher = hashlib.sha256()
    start_time = time.monotonic()
    last_emit = 0.0
    read_slice_timeout = min(2.0, max(0.2, float(timeout)))

    try:
        with opener.open(req, timeout=timeout) as resp:
            final_url = resp.geturl()
            if final_url and not safe_url_fn(
                final_url, allow_insecure_local=allow_insecure_local
            ):
                raise UpdateStepError(1, f"Blocked insecure redirect to: {final_url}")

            # Shorten socket read timeout so cancellation interrupts stalled streams promptly
            try:
                raw_sock = getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None)
                if raw_sock is not None and hasattr(raw_sock, "settimeout"):
                    raw_sock.settimeout(read_slice_timeout)
            except Exception:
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
            with open(dest_path, "wb") as out_f:
                while True:
                    if cancel_check and cancel_check():
                        raise UpdateCancelledError("Download cancelled by user.")

                    try:
                        chunk = resp.read(65536)
                    except (socket.timeout, TimeoutError) as te:
                        if cancel_check and cancel_check():
                            raise UpdateCancelledError("Download cancelled by user.") from te
                        if time.monotonic() - last_data_time >= timeout:
                            raise UpdateStepError(1, "Download timed out.") from te
                        continue

                    if not chunk:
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
        _safe_remove(dest_path)
        raise
    except urllib.error.HTTPError as e:
        _safe_remove(dest_path)
        raise UpdateStepError(1, f"Download failed with HTTP error {e.code}.") from e
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as e:
        _safe_remove(dest_path)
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
            created_local_copy = True
        except OSError as e:
            _safe_remove(staged_local)
            raise UpdateStepError(2, f"Could not stage update file in target directory: {e}") from e

    deadline = time.monotonic() + max_wait_seconds
    last_err = None
    backup_holds_original = False

    def _attempt_rollback() -> bool:
        nonlocal backup_holds_original
        if backup_holds_original and os.path.exists(backup_exe) and not os.path.exists(target_exe):
            try:
                _clear_readonly_if_needed(backup_exe)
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
                        _safe_remove(backup_exe)
                        _clear_readonly_if_needed(target_exe)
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
                    _safe_remove(downloaded_exe)
                if not keep_backup:
                    _safe_remove(backup_exe)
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
            _safe_remove(staged_local)
