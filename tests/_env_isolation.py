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
TEST_QSETTINGS_DIR = os.path.join(_ENV_ROOT, "qsettings")

os.makedirs(TEST_TEMP_DIR, exist_ok=True)
os.makedirs(TEST_LOCALAPPDATA_DIR, exist_ok=True)
os.makedirs(TEST_QSETTINGS_DIR, exist_ok=True)

os.environ["TEMP"] = TEST_TEMP_DIR
os.environ["TMP"] = TEST_TEMP_DIR
os.environ["TMPDIR"] = TEST_TEMP_DIR
os.environ["LOCALAPPDATA"] = TEST_LOCALAPPDATA_DIR
os.environ["XDG_DATA_HOME"] = TEST_LOCALAPPDATA_DIR


def configure_isolated_qsettings() -> None:
    """Point QSettings at the isolated INI directory."""
    from PyQt6.QtCore import QSettings

    QSettings.setDefaultFormat(QSettings.Format.IniFormat)
    QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, TEST_QSETTINGS_DIR)
