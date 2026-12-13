import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Callable, Optional

from updater.constants import UpdateCancelledError, resolve_facade_attr


# ---------------------------------------------------------------------------
# Safe Path Validation & Environment Sanitization
# ---------------------------------------------------------------------------

def _is_reparse_or_link(path: str) -> bool:
    """Return True if path is a symlink or (on Windows) an NTFS junction."""
    if not path:
        return False
    try:
        if os.path.islink(path):
            return True
        isjunction = getattr(os.path, "isjunction", None)
        if isjunction is not None and isjunction(path):
            return True
    except OSError:
        return True
    return False


def get_updater_base_dir() -> str:
    """Return base temp directory for updater runs, respecting TEMP/TMP/TMPDIR env vars."""
    if sys.platform == "win32":
        temp_root = os.environ.get("TEMP") or os.environ.get("TMP") or tempfile.gettempdir()
    else:
        temp_root = (
            os.environ.get("TMPDIR")
            or os.environ.get("TEMP")
            or os.environ.get("TMP")
            or tempfile.gettempdir()
        )
    return os.path.join(temp_root, "MinimalPDFEditor_Updater")


def get_app_local_data_dir(create: bool = True) -> str:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    elif sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support")
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    path = os.path.join(base, "MinimalPDFEditor")
    if create:
        os.makedirs(path, exist_ok=True)
    return path


def get_update_sessions_base_dir() -> str:
    """Return base directory for persisted update sessions (respecting LOCALAPPDATA)."""
    return os.path.join(get_app_local_data_dir(create=False), "update_sessions")


def _has_unsafe_path_chars_or_traversal(path: object) -> bool:
    """Return True if path is invalid, contains ASCII control chars, or contains '..' segments."""
    if not path or not isinstance(path, str):
        return True
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        return True
    if ".." in re.split(r"[\\/]", path):
        return True
    return False


def _is_direct_safe_child_dir(path: str, base_dir: str, required_prefix: str) -> bool:
    if _has_unsafe_path_chars_or_traversal(path):
        return False
    is_link_fn = resolve_facade_attr("_is_reparse_or_link", _is_reparse_or_link)
    try:
        raw_abs = os.path.abspath(path)
        if is_link_fn(base_dir) or is_link_fn(path) or is_link_fn(raw_abs):
            return False
        if os.path.lexists(raw_abs) and not os.path.isdir(raw_abs):
            return False
        base_real = os.path.normcase(os.path.realpath(base_dir))
        raw_real = os.path.normcase(os.path.realpath(path))
        cand_real = os.path.normcase(os.path.realpath(raw_abs))
        if raw_real != cand_real:
            return False
        parent_real = os.path.dirname(cand_real)
        if parent_real != base_real:
            return False
        base_name = os.path.basename(cand_real)
        raw_name = os.path.basename(os.path.normpath(raw_abs))
        if not base_name.startswith(required_prefix) or not raw_name.startswith(required_prefix):
            return False
        return True
    except OSError:
        return False


def is_safe_updater_run_dir(path: str) -> bool:
    """Validate that path is a non-link direct run_* child directory under MinimalPDFEditor_Updater."""
    base_dir = resolve_facade_attr("get_updater_base_dir", get_updater_base_dir)()
    return _is_direct_safe_child_dir(path, base_dir, "run_")


def is_safe_update_session_dir(path: str) -> bool:
    """Validate that path is a non-link direct session_* child directory under update_sessions."""
    base_dir = resolve_facade_attr("get_update_sessions_base_dir", get_update_sessions_base_dir)()
    return _is_direct_safe_child_dir(path, base_dir, "session_")


def is_safe_update_ack_path(path: str) -> bool:
    """Validate that path is a non-link simple filename directly inside a safe updater run_* dir."""
    if _has_unsafe_path_chars_or_traversal(path):
        return False
    is_link_fn = resolve_facade_attr("_is_reparse_or_link", _is_reparse_or_link)
    try:
        raw_abs = os.path.abspath(path)
        if is_link_fn(path) or is_link_fn(raw_abs):
            return False
        if os.path.lexists(raw_abs) and os.path.isdir(raw_abs):
            return False
        raw_real = os.path.normcase(os.path.realpath(path))
        abs_real = os.path.normcase(os.path.realpath(raw_abs))
        if raw_real != abs_real:
            return False
        norm = os.path.normpath(raw_abs)
        parent = os.path.dirname(norm)
        name = os.path.basename(norm)
        if not name or name in (".", "..") or "/" in name or "\\" in name:
            return False
        if os.path.dirname(raw_real) != os.path.normcase(os.path.realpath(parent)):
            return False
        return resolve_facade_attr("is_safe_updater_run_dir", is_safe_updater_run_dir)(parent)
    except OSError:
        return False


def _is_path_inside_dir(candidate_path: str, base_dir_norm: str) -> bool:
    try:
        cand_norm = os.path.normcase(os.path.realpath(candidate_path))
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
        meipass_norm = os.path.normcase(os.path.realpath(meipass))
        meipass_scoped_vars = {
            "QT_PLUGIN_PATH",
            "QML2_IMPORT_PATH",
            "QML_IMPORT_PATH",
            "QT_QPA_PLATFORM_PLUGIN_PATH",
            "QT_QPA_FONTDIR",
            "SSL_CERT_FILE",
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


# ---------------------------------------------------------------------------
# Process Inspection, Waiting, Launching & Cleanup
# ---------------------------------------------------------------------------

def get_process_creation_time(pid: int) -> Optional[int]:
    """Return 64-bit Windows FILETIME process creation timestamp, or None if unavailable."""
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
        kernel32.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
        ]
        kernel32.GetProcessTimes.restype = wintypes.BOOL

        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None
        try:
            creation = wintypes.FILETIME()
            exit_t = wintypes.FILETIME()
            kernel_t = wintypes.FILETIME()
            user_t = wintypes.FILETIME()
            if kernel32.GetProcessTimes(
                handle,
                ctypes.byref(creation),
                ctypes.byref(exit_t),
                ctypes.byref(kernel_t),
                ctypes.byref(user_t),
            ):
                return (creation.dwHighDateTime << 32) | creation.dwLowDateTime
            return None
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return None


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
            if parent_img and os.path.normcase(os.path.realpath(parent_img)) == os.path.normcase(
                os.path.realpath(target_exe)
            ):
                pids.append(ppid)
    return pids


def get_pid_identities_to_wait_for(target_exe: str) -> list:
    """Return PID identity dicts with creation timestamps and image paths to prevent PID reuse."""
    identities = []
    for pid in get_pids_to_wait_for(target_exe):
        identities.append(
            {
                "pid": pid,
                "create_time": get_process_creation_time(pid),
                "image_path": get_process_image_path(pid) or os.path.abspath(target_exe),
            }
        )
    return identities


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
    resolve_facade_attr("_clear_readonly_if_needed", _clear_readonly_if_needed)(file_path)
    try:
        with open(file_path, "r+b"):
            return True
    except OSError:
        return False


def _is_tracked_process_still_alive(entry: dict) -> bool:
    """Check if a tracked PID (optionally with creation time & image path) is still the same process."""
    pid = entry["pid"]
    alive_fn = resolve_facade_attr("is_process_alive", is_process_alive)
    if not alive_fn(pid):
        return False

    expected_ct = entry.get("create_time")
    if expected_ct is not None and sys.platform == "win32":
        ct_fn = resolve_facade_attr("get_process_creation_time", get_process_creation_time)
        cur_ct = ct_fn(pid)
        # If cur_ct is None (e.g. ERROR_ACCESS_DENIED on recycled elevated/SYSTEM PID or just exited)
        # or does not match the recorded creation time, the original process has exited.
        if cur_ct is None or cur_ct != expected_ct:
            return False

    expected_img = entry.get("image_path")
    if expected_img and sys.platform == "win32":
        img_fn = resolve_facade_attr("get_process_image_path", get_process_image_path)
        cur_img = img_fn(pid)
        if cur_img is not None:
            if os.path.normcase(os.path.realpath(cur_img)) != os.path.normcase(
                os.path.realpath(expected_img)
            ):
                return False

    return True


def wait_for_pids_to_exit(
    pids: list,
    target_exe: Optional[str] = None,
    timeout_seconds: float = 30.0,
    poll_interval: float = 0.1,
    cancel_check: Optional[Callable[[], bool]] = None,
    status_callback: Optional[Callable[[str], None]] = None,
) -> bool:
    """Wait until all tracked PIDs have exited and target_exe is no longer locked."""
    deadline = time.monotonic() + timeout_seconds
    tracked = []
    for item in pids or []:
        if isinstance(item, dict):
            pid_val = item.get("pid")
            if isinstance(pid_val, int) and not isinstance(pid_val, bool) and pid_val > 0:
                tracked.append(
                    {
                        "pid": pid_val,
                        "create_time": item.get("create_time"),
                        "image_path": item.get("image_path"),
                    }
                )
        elif isinstance(item, int) and not isinstance(item, bool) and item > 0:
            tracked.append({"pid": item, "create_time": None, "image_path": None})

    pids_exited_at: Optional[float] = None
    notified_other_instance = False
    writable_check = resolve_facade_attr("is_file_writable_unlocked", is_file_writable_unlocked)
    tracked_alive_fn = resolve_facade_attr(
        "_is_tracked_process_still_alive", _is_tracked_process_still_alive
    )

    while True:
        if cancel_check and cancel_check():
            raise UpdateCancelledError("Update cancelled while waiting for app to close.")

        still_alive = [e for e in tracked if tracked_alive_fn(e)]
        if not still_alive:
            if not target_exe or writable_check(target_exe):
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

    clean_env = resolve_facade_attr("get_clean_subprocess_env", get_clean_subprocess_env)()
    creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
    return subprocess.Popen(
        cmd,
        env=clean_env,
        cwd=os.path.dirname(os.path.abspath(target_exe)) or None,
        close_fds=True,
        creationflags=creationflags,
    )


def _rmtree_readonly_safe(path: str) -> None:
    """Best-effort recursive removal clearing read-only attributes on Windows."""
    if not path or not os.path.exists(path):
        return
    clear_ro = resolve_facade_attr("_clear_readonly_if_needed", _clear_readonly_if_needed)

    def _handle_exc(func, p, exc):
        clear_ro(p)
        try:
            func(p)
        except OSError:
            pass

    try:
        shutil.rmtree(path, onexc=_handle_exc)
    except TypeError:
        shutil.rmtree(path, onerror=lambda f, p, ei: _handle_exc(f, p, ei[1]))
    except OSError:
        pass


def _normalized_dir_set(path: Optional[str]) -> set:
    if not path or not isinstance(path, str):
        return set()
    res = set()
    try:
        res.add(os.path.normcase(os.path.abspath(path)))
    except OSError:
        pass
    try:
        res.add(os.path.normcase(os.path.realpath(path)))
    except OSError:
        pass
    return res


def cleanup_stale_update_sessions(
    max_age_seconds: float = 86400.0,
    exclude_dir: Optional[str] = None,
):
    """Best-effort cleanup of abandoned update session folders in LOCALAPPDATA."""
    base = resolve_facade_attr("get_update_sessions_base_dir", get_update_sessions_base_dir)()
    is_link_fn = resolve_facade_attr("_is_reparse_or_link", _is_reparse_or_link)
    safe_sess_fn = resolve_facade_attr("is_safe_update_session_dir", is_safe_update_session_dir)
    if is_link_fn(base) or not os.path.isdir(base):
        return
    excluded = _normalized_dir_set(exclude_dir)
    now = time.time()
    try:
        for name in os.listdir(base):
            if not name.startswith("session_"):
                continue
            path = os.path.join(base, name)
            if is_link_fn(path) or not os.path.isdir(path):
                continue
            if excluded and (_normalized_dir_set(path) & excluded):
                continue
            if not safe_sess_fn(path):
                continue
            try:
                if now - os.path.getmtime(path) >= max_age_seconds:
                    _rmtree_readonly_safe(path)
            except OSError:
                pass
    except OSError:
        pass


def cleanup_stale_updater_dirs(
    max_age_seconds: float = 3600.0,
    session_max_age_seconds: float = 86400.0,
    exclude_updater_dir: Optional[str] = None,
    exclude_session_dir: Optional[str] = None,
):
    """Best-effort cleanup of abandoned updater staging folders and stale update sessions."""
    base = resolve_facade_attr("get_updater_base_dir", get_updater_base_dir)()
    is_link_fn = resolve_facade_attr("_is_reparse_or_link", _is_reparse_or_link)
    safe_run_fn = resolve_facade_attr("is_safe_updater_run_dir", is_safe_updater_run_dir)
    if not is_link_fn(base) and os.path.isdir(base):
        excluded = _normalized_dir_set(exclude_updater_dir)
        now = time.time()
        try:
            for name in os.listdir(base):
                if not name.startswith("run_"):
                    continue
                path = os.path.join(base, name)
                if is_link_fn(path) or not os.path.isdir(path):
                    continue
                if excluded and (_normalized_dir_set(path) & excluded):
                    continue
                if not safe_run_fn(path):
                    continue
                try:
                    if now - os.path.getmtime(path) >= max_age_seconds:
                        _rmtree_readonly_safe(path)
                except OSError:
                    pass
        except OSError:
            pass
    cleanup_sessions_fn = resolve_facade_attr(
        "cleanup_stale_update_sessions", cleanup_stale_update_sessions
    )
    if exclude_session_dir is not None:
        cleanup_sessions_fn(
            max_age_seconds=session_max_age_seconds,
            exclude_dir=exclude_session_dir,
        )
    else:
        cleanup_sessions_fn(max_age_seconds=session_max_age_seconds)


def _create_windows_job_for_process(proc: subprocess.Popen):
    """Attach proc to a Windows Job Object (without KILL_ON_JOB_CLOSE) so timeout can terminate the entire tree."""
    if sys.platform != "win32" or getattr(proc, "pid", None) is None:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        proc_handle = getattr(proc, "_handle", None)
        if not isinstance(proc_handle, int) or proc_handle <= 0:
            return None

        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        if not kernel32.AssignProcessToJobObject(job, proc_handle):
            kernel32.CloseHandle(job)
            return None
        return job
    except Exception:
        return None


def _close_windows_job(job_handle) -> None:
    if not job_handle or sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle(job_handle)
    except Exception:
        pass


def _is_valid_windows_sysroot(sys_root: str) -> bool:
    """Validate SystemRoot is a clean local absolute directory (never UNC, device, traversal, or ADS)."""
    if _has_unsafe_path_chars_or_traversal(sys_root):
        return False
    slash_norm = sys_root.replace("/", "\\")
    if slash_norm.startswith(("\\\\", "\\??\\")):
        return False
    is_win_drive_abs = bool(re.match(r"^[A-Za-z]:[\\/]", sys_root))
    if os.name == "nt":
        if not is_win_drive_abs:
            return False
        if ":" in sys_root[2:]:
            return False
    else:
        if not (os.path.isabs(sys_root) or is_win_drive_abs):
            return False
        if ":" in (sys_root[2:] if is_win_drive_abs else sys_root):
            return False
    return True


def _get_windows_taskkill_path() -> Optional[str]:
    """Return verified absolute path to Windows System32\\taskkill.exe, or None (never bare 'taskkill')."""
    if sys.platform != "win32":
        return None
    raw_sys_root = (os.environ.get("SystemRoot") or r"C:\Windows").strip()
    sys_root = os.path.normpath(
        raw_sys_root if _is_valid_windows_sysroot(raw_sys_root) else r"C:\Windows"
    )
    is_link_fn = resolve_facade_attr("_is_reparse_or_link", _is_reparse_or_link)
    sys32_dir = os.path.join(sys_root, "System32")
    candidate = os.path.join(sys32_dir, "taskkill.exe")
    if is_link_fn(sys_root) or is_link_fn(sys32_dir) or is_link_fn(candidate):
        return None
    return candidate if os.path.isfile(candidate) else None


def _terminate_process_tree(proc: subprocess.Popen, job_handle=None) -> None:
    """Terminate spawned updater bootloader AND all child processes cleanly before cleaning staging dirs."""
    job_terminated = False
    if job_handle and sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
            kernel32.TerminateJobObject.restype = wintypes.BOOL
            job_terminated = bool(kernel32.TerminateJobObject(job_handle, 1))
        except Exception:
            pass
        if job_terminated:
            try:
                proc.wait(timeout=2)
            except Exception:
                pass

    if (
        sys.platform == "win32"
        and not (job_terminated and proc.poll() is not None)
        and isinstance(getattr(proc, "pid", None), int)
        and not isinstance(proc.pid, bool)
        and proc.pid > 0
    ):
        taskkill_exe = _get_windows_taskkill_path()
        if taskkill_exe:
            try:
                subprocess.run(
                    [taskkill_exe, "/PID", str(proc.pid), "/T", "/F"],
                    executable=taskkill_exe,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception:
                pass

    if proc.poll() is None:
        try:
            proc.terminate()
        except Exception:
            pass
    try:
        proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=2)
        except Exception:
            pass
