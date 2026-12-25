"""Shared TST-02 test environment isolation helper.

Must be imported before `main`, `editor`, or `updater` in every test module so
module-level logging paths, QSettings, signature paths, and updater temp/session
directories NEVER touch the user's real profile or Windows registry.
"""

import atexit
import logging
import os
import shutil
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

_ENV_ROOT = os.environ.get("_MPE_TEST_ENV_ROOT")
if not _ENV_ROOT or not os.path.isdir(_ENV_ROOT):
    _ENV_ROOT = tempfile.mkdtemp(prefix="mpe_test_isolated_")
    os.environ["_MPE_TEST_ENV_ROOT"] = _ENV_ROOT

    def _cleanup_test_env_root(root=_ENV_ROOT):
        logging.shutdown()
        shutil.rmtree(root, ignore_errors=True)

    atexit.register(_cleanup_test_env_root)

TEST_TEMP_DIR = os.path.join(_ENV_ROOT, "temp")
TEST_LOCALAPPDATA_DIR = os.path.join(_ENV_ROOT, "localappdata")
TEST_APPDATA_DIR = os.path.join(_ENV_ROOT, "appdata")
TEST_CONFIG_DIR = os.path.join(_ENV_ROOT, "config")
TEST_CACHE_DIR = os.path.join(_ENV_ROOT, "cache")
TEST_DOWNLOADS_DIR = os.path.join(_ENV_ROOT, "downloads")
TEST_QSETTINGS_DIR = os.path.join(_ENV_ROOT, "qsettings")
TEST_HOME_DIR = os.path.join(_ENV_ROOT, "home")

for _iso_dir in (
    TEST_TEMP_DIR,
    TEST_LOCALAPPDATA_DIR,
    TEST_APPDATA_DIR,
    TEST_CONFIG_DIR,
    TEST_CACHE_DIR,
    TEST_DOWNLOADS_DIR,
    TEST_QSETTINGS_DIR,
    TEST_HOME_DIR,
):
    os.makedirs(_iso_dir, exist_ok=True)

os.environ["TEMP"] = TEST_TEMP_DIR
os.environ["TMP"] = TEST_TEMP_DIR
os.environ["TMPDIR"] = TEST_TEMP_DIR
# Invalidate/override stdlib tempfile's cached tempdir (populated by mkdtemp above)
tempfile.tempdir = TEST_TEMP_DIR
os.environ["LOCALAPPDATA"] = TEST_LOCALAPPDATA_DIR
os.environ["APPDATA"] = TEST_APPDATA_DIR
os.environ["XDG_DATA_HOME"] = TEST_LOCALAPPDATA_DIR
os.environ["XDG_CONFIG_HOME"] = TEST_CONFIG_DIR
os.environ["XDG_CACHE_HOME"] = TEST_CACHE_DIR
if sys.platform != "win32":
    os.environ["HOME"] = TEST_HOME_DIR

_ORIG_WRITABLE_LOCATION = None
_SHARED_QAPP = None


def get_shared_qapp():
    """Return a process-wide QApplication kept alive across all test modules."""
    global _SHARED_QAPP
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    _SHARED_QAPP = app
    return app


def destroy_qt_widget(widget) -> None:
    """Close, schedule deletion, and flush DeferredDelete synchronously for a Qt widget."""
    if widget is None:
        return
    from PyQt6.QtCore import QEvent
    from PyQt6.QtWidgets import QApplication

    try:
        settings = getattr(widget, "settings", None)
        if settings is not None:
            settings.sync()
    except RuntimeError:
        pass
    try:
        if hasattr(widget, "_bypass_unsaved_prompt"):
            widget._bypass_unsaved_prompt = True
        widget.close()
    except RuntimeError:
        pass
    try:
        widget.deleteLater()
    except RuntimeError:
        pass
    app = QApplication.instance()
    if app is not None:
        app.processEvents()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()


def configure_isolated_qsettings() -> None:
    """Point QSettings and QStandardPaths at the isolated test directory."""
    global _ORIG_WRITABLE_LOCATION
    from PyQt6.QtCore import QSettings, QStandardPaths

    QSettings.setDefaultFormat(QSettings.Format.IniFormat)
    QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, TEST_QSETTINGS_DIR)
    QStandardPaths.setTestModeEnabled(True)
    if _ORIG_WRITABLE_LOCATION is None:
        _ORIG_WRITABLE_LOCATION = QStandardPaths.writableLocation
        _loc_map = {
            QStandardPaths.StandardLocation.AppDataLocation: TEST_APPDATA_DIR,
            QStandardPaths.StandardLocation.AppLocalDataLocation: TEST_LOCALAPPDATA_DIR,
            QStandardPaths.StandardLocation.AppConfigLocation: TEST_CONFIG_DIR,
            QStandardPaths.StandardLocation.ConfigLocation: TEST_CONFIG_DIR,
            QStandardPaths.StandardLocation.CacheLocation: TEST_CACHE_DIR,
            QStandardPaths.StandardLocation.TempLocation: TEST_TEMP_DIR,
            QStandardPaths.StandardLocation.DownloadLocation: TEST_DOWNLOADS_DIR,
        }

        def _isolated_writable_location(loc):
            return _loc_map.get(loc, _ORIG_WRITABLE_LOCATION(loc))

        QStandardPaths.writableLocation = staticmethod(_isolated_writable_location)


def reset_isolated_qsettings() -> None:
    """Clear persisted QSettings in the isolated INI directory between tests."""
    from PyQt6.QtCore import QSettings

    configure_isolated_qsettings()
    for org, app in (("MyCompany", "PDFEditorApp"), ("MinimalPDFEditor", "MinimalPDFEditor")):
        s = QSettings(QSettings.defaultFormat(), QSettings.Scope.UserScope, org, app)
        s.clear()
        s.sync()
