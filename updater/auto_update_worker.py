import logging
import os
import sys
import threading
import time
from typing import Optional

from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtWidgets import QHBoxLayout, QLabel, QVBoxLayout, QWidget

from updater.constants import UpdateCancelledError, UpdateStepError, resolve_facade_attr
from updater.download_replace import _safe_remove, download_file_with_progress, replace_executable_safely
from updater.github_client import format_bytes
from updater.process_utils import (
    _close_windows_job,
    _create_windows_job_for_process,
    _terminate_process_tree,
    launch_updated_app,
    wait_for_pids_to_exit,
)

logger = logging.getLogger(__name__)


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
        self._cancel_closers = []

    def _register_cancel_closer(self, closer) -> None:
        with self._state_lock:
            if self._cancelled:
                should_call = True
            else:
                self._cancel_closers.append(closer)
                should_call = False
        if should_call:
            try:
                closer()
            except Exception:
                pass

    def _unregister_cancel_closer(self, closer) -> None:
        with self._state_lock:
            try:
                self._cancel_closers.remove(closer)
            except ValueError:
                pass

    def request_cancel(self) -> bool:
        with self._state_lock:
            if self.in_non_cancellable_phase or self.in_critical_replace:
                return False
            self._cancelled = True
            closers = list(self._cancel_closers)
        for closer in closers:
            try:
                closer()
            except Exception:
                pass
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
        is_frozen = bool(getattr(sys, "frozen", False))
        raw_allow_local = self.manifest.get("allow_insecure_local", False)
        allow_insecure_local = False if is_frozen else (raw_allow_local is True)
        require_sha256 = True if is_frozen else (
            not (self.manifest.get("allow_missing_sha256_for_tests", False) is True)
        )
        visual_pause = float(self.manifest.get("visual_pause_seconds", 0.35))
        restart_ack_timeout = float(self.manifest.get("restart_ack_timeout_seconds", 30.0))

        staging_exe = os.path.join(
            os.path.dirname(os.path.abspath(target_exe)),
            f".{os.path.basename(target_exe)}.update.tmp",
        )
        current_step = 0
        backup_exe_path: Optional[str] = None

        wait_fn = resolve_facade_attr("wait_for_pids_to_exit", wait_for_pids_to_exit)
        download_fn = resolve_facade_attr("download_file_with_progress", download_file_with_progress)
        replace_fn = resolve_facade_attr("replace_executable_safely", replace_executable_safely)
        launch_fn = resolve_facade_attr("launch_updated_app", launch_updated_app)
        safe_remove_fn = resolve_facade_attr("_safe_remove", _safe_remove)
        create_job_fn = resolve_facade_attr(
            "_create_windows_job_for_process", _create_windows_job_for_process
        )
        close_job_fn = resolve_facade_attr("_close_windows_job", _close_windows_job)
        term_tree_fn = resolve_facade_attr("_terminate_process_tree", _terminate_process_tree)

        try:
            # --- Step 1: Closing Minimal PDF Editor ---
            current_step = 0
            self.step_started.emit(0, "Waiting for Minimal PDF Editor to close...")
            closed_ok = wait_fn(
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
            safe_remove_fn(staging_exe)
            self.step_started.emit(1, f"Downloading {asset_name}...")
            dl_info = download_fn(
                download_url,
                staging_exe,
                expected_size=expected_size,
                expected_sha256=expected_sha256,
                progress_callback=lambda d, t, spd: self.download_progress.emit(d, t, spd),
                cancel_check=self.is_cancelled,
                allow_insecure_local=allow_insecure_local,
                require_sha256=require_sha256,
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
                # Retain .old.bak through Step 4 so Restore Previous App can roll back if launch fails
                backup_exe_path = replace_fn(
                    target_exe,
                    staging_exe,
                    max_wait_seconds=15.0,
                    cancel_check=None,  # Never interrupt atomic swap mid-flight
                    keep_backup=True,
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
                safe_remove_fn(ack_file)

            proc = launch_fn(
                target_exe,
                session_dir=session_dir,
                ack_file=ack_file,
                cleanup_dir=updater_dir,
            )
            job_handle = create_job_fn(proc)

            _valid_ack_statuses = ("launched", "restored", "failed")

            def _read_ack_content() -> Optional[str]:
                if not ack_file or not os.path.exists(ack_file):
                    return None
                try:
                    with open(ack_file, "r", encoding="utf-8") as af:
                        content = af.read(256).strip().lower()
                    return content if content in _valid_ack_statuses else None
                except (OSError, UnicodeDecodeError):
                    # Transient sharing/AV lock or unreadable/corrupt content; caller retries until deadline
                    return None

            try:
                ack_status = None
                wait_limit = restart_ack_timeout if ack_file else 0.5
                deadline = time.monotonic() + wait_limit
                while time.monotonic() < deadline:
                    content = _read_ack_content()
                    if content:
                        ack_status = content
                        if content != "launched" or not session_dir:
                            break
                    rc = proc.poll()
                    if rc is not None:
                        if rc != 0:
                            raise UpdateStepError(
                                3, f"Updated application exited unexpectedly with code {rc}."
                            )
                        break
                    time.sleep(0.1)

                # Re-read ack_file once after loop to catch final-slice 'restored'/'failed' updates (R3-XMOD-01)
                if ack_file and ack_status in (None, "launched"):
                    final_content = _read_ack_content()
                    if final_content:
                        ack_status = final_content

                # Always check process exit status after loop even if ack_status == 'launched' (R3-XMOD-01)
                rc = proc.poll()
                if rc is not None and rc != 0:
                    raise UpdateStepError(
                        3, f"Updated application exited unexpectedly with code {rc}."
                    )

                if ack_file and ack_status is None:
                    if rc == 0:
                        # Clean exit without ever writing ack_file: fail & preserve .old.bak (R3-XMOD-01)
                        raise UpdateStepError(
                            3,
                            "Updated application exited before confirming startup. "
                            "Your previous version backup has been preserved — click 'Restore Previous App' to roll back.",
                        )
                    # Process hung without confirming startup: terminate hung process tree so target_exe
                    # releases its Windows image lock for 'Restore Previous App' / 'Retry' rollback (R3-UPD-01)
                    term_tree_fn(proc, job_handle=job_handle)
                    raise UpdateStepError(
                        3,
                        "Updated application did not confirm startup in time. "
                        "Your previous version backup has been preserved — click 'Restore Previous App' to roll back.",
                    )
            finally:
                # Detach job handle (created without KILL_ON_JOB_CLOSE, so healthy launches keep running)
                close_job_fn(job_handle)

            # Step 4 succeeded; safe to clean up the previous executable backup now
            if backup_exe_path:
                safe_remove_fn(backup_exe_path)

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
            safe_remove_fn(staging_exe)
            logger.info(f"Automatic update cancelled: {e}")
            self.step_cancelled.emit(current_step, str(e))
        except UpdateStepError as e:
            with self._state_lock:
                self.in_non_cancellable_phase = False
                self.in_critical_replace = False
            safe_remove_fn(staging_exe)
            logger.error(f"Update step {e.step_index} failed: {e}")
            self.step_failed.emit(e.step_index, str(e))
        except Exception as e:
            with self._state_lock:
                self.in_non_cancellable_phase = False
                self.in_critical_replace = False
            safe_remove_fn(staging_exe)
            logger.error("Unexpected error in AutoUpdateWorker", exc_info=True)
            self.step_failed.emit(current_step, f"Unexpected error: {e}")
