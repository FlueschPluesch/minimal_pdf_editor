import logging
import platform
import sys
from typing import Optional

from PyQt6.QtCore import QThread, pyqtSignal
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
)

from updater.constants import (
    DEFAULT_APP_VERSION,
    DIALOG_DARK_STYLESHEET,
    GITHUB_LATEST_RELEASE_API,
    GITHUB_REPO_URL,
    ReleaseInfo,
    UpdateCheckError,
    _detached_threads,
    _ensure_app_quit_cleanup,
    resolve_facade_attr,
)
from updater.github_client import fetch_latest_release, format_bytes, open_url_in_browser

logger = logging.getLogger(__name__)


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
            fetch_fn = resolve_facade_attr("fetch_latest_release", fetch_latest_release)
            info = fetch_fn(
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
        preloaded_info: Optional[ReleaseInfo] = None,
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

        if preloaded_info is not None:
            self.on_check_success(preloaded_info)
        elif auto_start:
            self.start_check()

    def start_check(self):
        _ensure_app_quit_cleanup()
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
        elif info.comparison is None:
            self.lbl_status_title.setText("ℹ️ Version Comparison Unavailable")
            self.lbl_status_title.setStyleSheet("font-size: 16px; font-weight: bold; color: #dcdcaa;")
            self.lbl_status_subtitle.setText(
                f"Could not automatically compare your version ({self.current_version}) "
                f"with the GitHub release tag ({info.tag_name}). Click 'Show on GitHub' to inspect it."
            )
            self.lbl_latest_val.setStyleSheet("color: #dcdcaa; font-size: 13px; font-weight: bold;")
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

                if not self.is_frozen:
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
                elif not info.windows_asset_sha256:
                    self.btn_update.setEnabled(False)
                    self.btn_update.setToolTip(
                        "Automatic update requires a SHA-256 checksum for integrity verification."
                    )
                    self.lbl_hint.setText(
                        "This release does not provide a SHA-256 checksum for verification. "
                        "Click 'Show on GitHub' to inspect and download manually."
                    )
                    self.lbl_hint.setStyleSheet("font-size: 11px; color: #dcdcaa;")
                    self.lbl_hint.show()
                else:
                    self.btn_update.setEnabled(True)
                    self.lbl_hint.setText(
                        "Clicking Update will close the app, download and verify the .exe (SHA-256), "
                        "replace it safely, and restart automatically with your current PDF and editing state."
                    )
                    self.lbl_hint.setStyleSheet("font-size: 11px; color: #9cdcfe;")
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
        resolve_facade_attr("open_url_in_browser", open_url_in_browser)(url)

    def on_update_clicked(self):
        if (
            self.release_info
            and self.release_info.windows_download_url
            and self.release_info.windows_asset_sha256
            and self.is_frozen
        ):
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
