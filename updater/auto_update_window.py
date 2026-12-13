import json
import logging
import os
import shutil
import sys
import time
from typing import Optional

from PyQt6.QtCore import QTimer
from PyQt6.QtGui import QColor, QIcon, QPalette
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QStyleFactory,
    QVBoxLayout,
)

from updater.auto_update_worker import AutoUpdateWorker, StepRowWidget
from updater.constants import (
    DIALOG_DARK_STYLESHEET,
    GITHUB_RELEASES_URL,
    _detached_threads,
    _ensure_app_quit_cleanup,
    resolve_facade_attr,
)
from updater.download_replace import _safe_remove, replace_executable_safely
from updater.github_client import format_bytes, open_url_in_browser
from updater.launcher import validate_updater_manifest
from updater.process_utils import (
    _clear_readonly_if_needed,
    _is_reparse_or_link,
    is_safe_update_ack_path,
    launch_updated_app,
)

logger = logging.getLogger(__name__)

MAX_MANIFEST_BYTES = 1 * 1024 * 1024  # 1 MB ceiling for updater manifest JSON


def _replace_with_retry(src: str, dst: str, max_wait_seconds: float = 5.0) -> None:
    """Atomically replace dst with src, retrying briefly on transient Windows AV/process locks."""
    clear_ro = resolve_facade_attr("_clear_readonly_if_needed", _clear_readonly_if_needed)
    deadline = time.monotonic() + max_wait_seconds
    last_err = None
    while True:
        try:
            if os.path.exists(dst):
                clear_ro(dst)
            clear_ro(src)
            os.replace(src, dst)
            return
        except OSError as e:
            last_err = e
            if time.monotonic() >= deadline:
                raise last_err
            time.sleep(0.1)


class AutoUpdateWindow(QDialog):
    """Graphical progress window showing all 4 stages of the automatic update."""

    def __init__(self, manifest: dict, icon: Optional[QIcon] = None, auto_close_ms: int = 1600):
        super().__init__()
        if not isinstance(manifest, dict):
            raise ValueError("Update manifest must be a JSON object.")
        self.manifest = dict(manifest)
        self.auto_close_ms = auto_close_ms
        self.worker: Optional[AutoUpdateWorker] = None
        self._started = False
        self._finished = False
        self._in_progress = False
        self._non_cancellable = False
        self._cancelling = False
        self._step3_replaced = False
        self._backup_exe_path: Optional[str] = None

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
        _ensure_app_quit_cleanup()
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

        worker_cls = resolve_facade_attr("AutoUpdateWorker", AutoUpdateWorker)
        worker = worker_cls(self.manifest, parent=None)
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
        if idx == 0:
            # Original process has already exited; clear stale PIDs so Retry never waits on recycled PIDs
            self.manifest["pids_to_wait"] = []
        elif idx == 1:
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(100)
        elif idx == 2:
            self._step3_replaced = True
            target_exe = self.manifest.get("target_exe")
            self._backup_exe_path = (target_exe + ".old.bak") if target_exe else None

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
        self._step3_replaced = False
        self._backup_exe_path = None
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
        # If Step 3 already replaced target_exe before Step 4 failed, roll back .old.bak first
        # so the retry never deletes/overwrites the original good backup with a broken binary.
        target_exe = self.manifest.get("target_exe")
        backup_candidate = self._backup_exe_path or ((target_exe + ".old.bak") if target_exe else None)
        if self._step3_replaced and target_exe:
            if not backup_candidate or not os.path.exists(backup_candidate):
                QMessageBox.critical(
                    self,
                    "Retry Aborted",
                    "Cannot retry safely because the previous version backup (.old.bak) is missing.\n"
                    "Click 'Restore Previous App' or download the release manually from GitHub.",
                )
                return
            try:
                _replace_with_retry(backup_candidate, target_exe, max_wait_seconds=5.0)
                self._step3_replaced = False
                self._backup_exe_path = None
            except OSError as e:
                logger.error(f"Could not roll back backup before retry: {e}")
                QMessageBox.critical(
                    self,
                    "Retry Aborted",
                    f"Could not restore the previous executable before retrying (file may be locked):\n{e}\n\n"
                    "Your previous version backup (.old.bak) has been preserved. "
                    "Close any lingering processes and try again.",
                )
                return
        self.lbl_header.setText("Updating Minimal PDF Editor")
        self.lbl_header.setStyleSheet("font-size: 17px; font-weight: bold; color: #ffffff;")
        self._start_worker()

    def _restore_previous_app(self):
        target_exe = self.manifest.get("target_exe")
        session_dir = self.manifest.get("session_dir")
        updater_dir = self.manifest.get("updater_dir")
        if not target_exe:
            QMessageBox.critical(
                self,
                "Restore Failed",
                "Could not find the application executable to restore:\n(unknown)",
            )
            return

        # If Step 3 already replaced target_exe or target_exe is missing, roll back from
        # .old.bak (or updater_exe / running frozen exe) BEFORE relaunching!
        backup_candidate = self._backup_exe_path or (target_exe + ".old.bak")
        if self._step3_replaced or not os.path.exists(target_exe):
            rollback_src = None
            is_temp_copy = False
            if os.path.exists(backup_candidate):
                rollback_src = backup_candidate
            if not rollback_src and updater_dir:
                updater_copy = os.path.join(updater_dir, "Minimal_PDF_Editor_Updater.exe")
                if os.path.exists(updater_copy):
                    rollback_src = updater_copy
                    is_temp_copy = True
            if not rollback_src and getattr(sys, "frozen", False) and os.path.exists(sys.executable):
                rollback_src = sys.executable
                is_temp_copy = True

            if not rollback_src:
                QMessageBox.critical(
                    self,
                    "Restore Failed",
                    "The previous version backup is unavailable, so automatic rollback could not complete.",
                )
                return

            clear_ro_fn = resolve_facade_attr("_clear_readonly_if_needed", _clear_readonly_if_needed)
            safe_remove_fn = resolve_facade_attr("_safe_remove", _safe_remove)
            try:
                if is_temp_copy:
                    # Copy updater binary to a temp staged file in target dir so we don't move our running exe
                    target_dir = os.path.dirname(os.path.abspath(target_exe))
                    staged_rb = os.path.join(target_dir, f".{os.path.basename(target_exe)}.rollback.tmp")
                    shutil.copy2(rollback_src, staged_rb)
                    clear_ro_fn(staged_rb)
                    try:
                        replace_fn = resolve_facade_attr("replace_executable_safely", replace_executable_safely)
                        replace_fn(target_exe, staged_rb, max_wait_seconds=10.0, keep_backup=False)
                    finally:
                        safe_remove_fn(staged_rb)
                else:
                    _replace_with_retry(rollback_src, target_exe, max_wait_seconds=10.0)
                self._step3_replaced = False
                self._backup_exe_path = None
            except Exception as e:
                QMessageBox.critical(
                    self,
                    "Restore Failed",
                    f"Could not roll back to the previous application version:\n{e}",
                )
                return

        if not os.path.exists(target_exe):
            QMessageBox.critical(
                self,
                "Restore Failed",
                f"Could not find the application executable to restore:\n{target_exe}",
            )
            return
        try:
            launch_fn = resolve_facade_attr("launch_updated_app", launch_updated_app)
            launch_fn(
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
        resolve_facade_attr("open_url_in_browser", open_url_in_browser)(
            self.manifest.get("release_url") or GITHUB_RELEASES_URL
        )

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
    app = QApplication.instance() or QApplication(sys.argv)
    current_style = app.style()
    current_style_name = current_style.objectName().lower() if current_style is not None else ""
    base_style = current_style.baseStyle() if hasattr(current_style, "baseStyle") else None
    base_style_name = base_style.objectName().lower() if base_style is not None else ""
    if current_style_name != "fusion" and base_style_name != "fusion":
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

    is_link_fn = resolve_facade_attr("_is_reparse_or_link", _is_reparse_or_link)
    safe_ack_fn = resolve_facade_attr("is_safe_update_ack_path", is_safe_update_ack_path)

    if not manifest_path or not isinstance(manifest_path, str) or "\x00" in manifest_path:
        logger.error("Updater manifest path is missing or invalid.")
        QMessageBox.critical(None, "Update Error", "Invalid update manifest path.")
        return 1

    if is_link_fn(manifest_path) or is_link_fn(os.path.abspath(manifest_path)):
        logger.error(f"Refused symlink/junction updater manifest: {manifest_path}")
        QMessageBox.critical(None, "Update Error", f"Invalid update manifest path:\n{manifest_path}")
        return 1

    if getattr(sys, "frozen", False) and not safe_ack_fn(manifest_path):
        logger.error(f"Refused updater manifest outside safe run dir: {manifest_path}")
        QMessageBox.critical(None, "Update Error", f"Disallowed update manifest location:\n{manifest_path}")
        return 1

    if not os.path.isfile(manifest_path):
        logger.error(f"Updater manifest not found: {manifest_path}")
        QMessageBox.critical(None, "Update Error", f"Update manifest not found:\n{manifest_path}")
        return 1

    try:
        if os.path.getsize(manifest_path) > MAX_MANIFEST_BYTES:
            raise ValueError(f"Update manifest exceeds maximum allowed size ({MAX_MANIFEST_BYTES} bytes).")
        with open(manifest_path, "r", encoding="utf-8") as f:
            raw_text = f.read(MAX_MANIFEST_BYTES + 1)
        if len(raw_text.encode("utf-8")) > MAX_MANIFEST_BYTES:
            raise ValueError(f"Update manifest exceeds maximum allowed size ({MAX_MANIFEST_BYTES} bytes).")
        raw_manifest = json.loads(raw_text)
        validate_fn = resolve_facade_attr("validate_updater_manifest", validate_updater_manifest)
        manifest = validate_fn(raw_manifest, strict_paths=True)
    except Exception as e:
        logger.error(f"Failed to read or validate updater manifest: {e}", exc_info=True)
        QMessageBox.critical(None, "Update Error", f"Invalid update manifest:\n{e}")
        return 1

    window = AutoUpdateWindow(manifest, icon=icon)
    window.show()
    window.raise_()
    window.activateWindow()
    return app.exec()
