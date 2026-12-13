import ast
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

# Isolate TEMP/TMP/LOCALAPPDATA/QSettings BEFORE importing main/editor/updater (TST-02).
import _env_isolation

REPO_ROOT = Path(_env_isolation.PROJECT_ROOT)
MAX_LINES_PER_FILE = 1000
IGNORED_DIRS = {
    ".git",
    "venv",
    ".venv",
    "env",
    "ENV",
    "scratch",
    "build",
    "dist",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".tox",
}


def _is_ignored_repo_path(py_file: Path, repo_root: Path = REPO_ROOT) -> bool:
    """Return True if py_file sits under an ignored directory relative to repo_root."""
    rel = py_file.relative_to(repo_root)
    return any(part in IGNORED_DIRS for part in rel.parts)


def _discover_app_modules() -> list:
    modules = ["main", "editor", "updater"]
    for pkg in ("editor", "updater"):
        for py_file in sorted((REPO_ROOT / pkg).glob("*.py")):
            if py_file.name != "__init__.py":
                modules.append(f"{pkg}.{py_file.stem}")
    return modules


class TestModularArchitecture(unittest.TestCase):
    def test_no_python_file_exceeds_max_line_limit(self):
        """Architectural rule: every Python source and test file must stay at or below 1000 lines."""
        offenders = []
        checked_count = 0
        for py_file in sorted(REPO_ROOT.rglob("*.py")):
            if _is_ignored_repo_path(py_file, REPO_ROOT):
                continue
            checked_count += 1
            line_count = len(py_file.read_text(encoding="utf-8").splitlines())
            if line_count > MAX_LINES_PER_FILE:
                rel = py_file.relative_to(REPO_ROOT)
                offenders.append(f"{rel}: {line_count} lines (limit {MAX_LINES_PER_FILE})")

        self.assertGreater(checked_count, 10, "Expected modularized Python modules to be discovered.")
        self.assertEqual(
            offenders,
            [],
            "Files exceeding the 1000-line modularization limit:\n" + "\n".join(offenders),
        )

    def test_ignored_dir_filter_ignores_ancestor_path_components(self):
        """R3-TST-03: Parent dirs named build/env/scratch outside REPO_ROOT must not skip repo files."""
        for parent_name in ("build", "env", "scratch", "dist"):
            fake_root = Path("/tmp") / parent_name / "minimal_pdf_editor"
            self.assertFalse(_is_ignored_repo_path(fake_root / "main.py", fake_root))
            self.assertFalse(_is_ignored_repo_path(fake_root / "editor" / "window.py", fake_root))
            self.assertTrue(_is_ignored_repo_path(fake_root / "build" / "gen.py", fake_root))
            self.assertTrue(_is_ignored_repo_path(fake_root / "venv" / "lib.py", fake_root))

    def test_all_editor_and_updater_submodules_import_cleanly_in_isolation(self):
        """Every discovered module under main, editor/, and updater/ imports cleanly in a fresh process."""
        modules = _discover_app_modules()
        self.assertGreaterEqual(len(modules), 26)

        with tempfile.TemporaryDirectory(prefix="mpe_arch_imp_") as td:
            env = dict(
                os.environ,
                QT_QPA_PLATFORM="offscreen",
                LOCALAPPDATA=td,
                TEMP=td,
                TMP=td,
                TMPDIR=td,
                XDG_DATA_HOME=td,
            )

            def _check_one(mod_name: str):
                proc = subprocess.run(
                    [sys.executable, "-B", "-W", "error::SyntaxWarning", "-c", f"import {mod_name}"],
                    cwd=str(REPO_ROOT),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                return mod_name, proc.returncode, proc.stderr.strip()

            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(_check_one, modules))

        failures = [f"{m}: rc={rc}\n{err}" for m, rc, err in results if rc != 0]
        self.assertEqual(failures, [], "Isolated module import failures:\n" + "\n".join(failures))

    def test_updater_package_has_no_reverse_dependency_on_editor_or_main(self):
        """Architectural layering: updater/ must stay independent of editor/ and main."""
        violations = []
        for py_file in sorted((REPO_ROOT / "updater").glob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "main" or alias.name.startswith(("main.", "editor")):
                            violations.append(f"{py_file.name}:{node.lineno} imports {alias.name}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    if node.module == "main" or node.module.startswith(("main.", "editor")):
                        violations.append(f"{py_file.name}:{node.lineno} imports from {node.module}")
        self.assertEqual(violations, [], "Disallowed reverse imports in updater/:\n" + "\n".join(violations))

    def test_resource_paths_and_default_version_resolve_project_root_and_meipass(self):
        """Subpackages must resolve assets at REPO_ROOT in dev mode and at sys._MEIPASS when frozen."""
        import editor.constants as editor_constants
        import editor.runtime as editor_runtime
        import updater
        import updater.constants as updater_constants

        self.assertEqual(Path(editor_constants.PROJECT_ROOT).resolve(), REPO_ROOT)
        self.assertEqual(Path(updater_constants.PROJECT_ROOT).resolve(), REPO_ROOT)

        version_file = Path(editor_runtime.resource_path("version.json"))
        self.assertTrue(version_file.is_file(), f"version.json not found via resource_path: {version_file}")
        version_data = json.loads(version_file.read_text(encoding="utf-8-sig"))
        self.assertEqual(updater.DEFAULT_APP_VERSION, version_data["version"])

        # Only icon.png is tracked in Git (icon.ico is a gitignored build output generated by build scripts)
        icon_png_path = Path(editor_runtime.resource_path("icon.png"))
        self.assertTrue(icon_png_path.is_file(), f"Missing tracked root asset via resource_path: {icon_png_path}")
        self.assertEqual(Path(editor_runtime.resource_path("icon.ico")), REPO_ROOT / "icon.ico")

        # Verify PyInstaller frozen (_MEIPASS) resolution for version.json, icon.png, and bundled icon.ico
        with tempfile.TemporaryDirectory(prefix="mpe_meipass_") as fake_meipass:
            (Path(fake_meipass) / "version.json").write_text(
                json.dumps({"version": "V9.8.7", "build_number": 999, "year": 2030}),
                encoding="utf-8",
            )
            (Path(fake_meipass) / "icon.png").write_bytes(b"png")
            (Path(fake_meipass) / "icon.ico").write_bytes(b"ico")
            with mock.patch.object(sys, "_MEIPASS", fake_meipass, create=True):
                self.assertEqual(
                    Path(editor_runtime.resource_path("version.json")),
                    Path(fake_meipass) / "version.json",
                )
                self.assertEqual(
                    Path(editor_runtime.resource_path("icon.png")),
                    Path(fake_meipass) / "icon.png",
                )
                self.assertEqual(
                    Path(editor_runtime.resource_path("icon.ico")),
                    Path(fake_meipass) / "icon.ico",
                )
                self.assertTrue(Path(editor_runtime.resource_path("icon.ico")).is_file())
                self.assertEqual(updater_constants._load_default_app_version(), "V9.8.7")

    def test_main_and_updater_facades_expose_public_symbols(self):
        """Public facades on `main` and `updater` stay backward-compatible for callers and tests."""
        import main as app_main
        import updater

        for sym in (
            "PDFEditor",
            "MovableTextItem",
            "HighlightItem",
            "MovablePixmapItem",
            "CommentBoxItem",
            "FloatingMenu",
            "PDFGraphicsView",
            "PDF_ZOOM",
            "configure_logging",
            "get_safe_log_path",
            "parse_startup_args",
            "resolve_startup_pdf_path",
            "schedule_updater_cleanup",
            "resource_path",
            "load_app_icon",
            "apply_dark_app_style",
            "LOG_PATH",
            "logger",
            "QFileDialog",
            "QInputDialog",
            "QMenu",
        ):
            self.assertTrue(hasattr(app_main, sym), f"main facade missing symbol: {sym}")

        for sym in (
            "AutoUpdateWindow",
            "AutoUpdateWorker",
            "UpdateCheckDialog",
            "UpdateCheckWorker",
            "ReleaseInfo",
            "UpdateCheckError",
            "UpdateStepError",
            "UpdateCancelledError",
            "fetch_latest_release",
            "download_file_with_progress",
            "replace_executable_safely",
            "prepare_and_launch_updater",
            "capture_editor_session",
            "restore_editor_session",
            "run_updater_mode",
            "validate_updater_manifest",
            "validate_windows_pe_executable",
            "is_safe_github_url",
            "is_safe_updater_run_dir",
            "is_safe_update_session_dir",
            "is_safe_update_ack_path",
        ):
            self.assertTrue(hasattr(updater, sym), f"updater facade missing symbol: {sym}")

    def test_dual_boundary_monkeypatching_and_test_isolation(self):
        """Both facade patches (main/updater) and direct submodule patches must be honored, and LOG_PATH stays isolated."""
        from PyQt6.QtWidgets import QApplication, QMessageBox

        import editor.runtime as editor_runtime
        import main as app_main
        import updater

        _app = _env_isolation.get_shared_qapp()
        _env_isolation.configure_isolated_qsettings()
        self.addCleanup(_env_isolation.reset_isolated_qsettings)

        # TST-02 / TST-03: module-level LOG_PATH and tempfile.gettempdir() must stay inside isolated test env
        self.assertIn("mpe_test_isolated_", app_main.LOG_PATH)
        self.assertIn("mpe_test_isolated_", editor_runtime.LOG_PATH)
        self.assertIn("mpe_test_isolated_", tempfile.gettempdir())

        # 1. Submodule vs facade patching on updater.process_utils.is_file_writable_unlocked
        sub_calls = []
        with mock.patch(
            "updater.process_utils.is_file_writable_unlocked",
            side_effect=lambda p: (sub_calls.append(p), True)[1],
        ):
            self.assertTrue(updater.wait_for_pids_to_exit([], target_exe="probe.exe", timeout_seconds=0.2))
        self.assertEqual(sub_calls, ["probe.exe"])

        # 2. Facade patching on updater.is_safe_github_url is honored by validate_updater_manifest
        with mock.patch.object(updater, "is_safe_github_url", return_value=True):
            sanitized = updater.validate_updater_manifest(
                {"target_exe": r"C:\Apps\Minimal_PDF_Editor.exe", "download_url": "http://example.test/a.exe"},
                strict_paths=False,
            )
            self.assertEqual(sanitized["download_url"], "http://example.test/a.exe")

        # 3. Direct submodule patching on updater.check_dialog.open_url_in_browser is honored
        dlg = updater.UpdateCheckDialog(None, "V2.6.0", auto_start=False)
        opened = []
        with mock.patch("updater.check_dialog.open_url_in_browser", side_effect=lambda u: opened.append(u)):
            dlg.open_github()
        _env_isolation.destroy_qt_widget(dlg)
        self.assertEqual(len(opened), 1)

        # 4. Direct submodule patching on editor.runtime.LOG_PATH AND main.LOG_PATH both work
        with mock.patch("editor.runtime.LOG_PATH", "/tmp/direct_sub_log.txt"):
            self.assertEqual(editor_runtime.get_current_log_path(), "/tmp/direct_sub_log.txt")
        with mock.patch("main.LOG_PATH", "/tmp/main_facade_log.txt"):
            self.assertEqual(editor_runtime.get_current_log_path(), "/tmp/main_facade_log.txt")

        # 5. Direct submodule patching on editor.runtime.winreg, editor.window.QMenu, and UpdateCheckDialog
        ed = app_main.PDFEditor(skip_first_run=True)
        try:
            self.assertIn("mpe_test_isolated_", ed.signature_path)
            sub_winreg = mock.MagicMock()
            sub_winreg.OpenKey.side_effect = OSError("skip")
            sub_winreg.CreateKey.side_effect = RuntimeError("SUBMODULE_WINREG_CALLED")
            with mock.patch("platform.system", return_value="Windows"), \
                 mock.patch("editor.runtime.winreg", sub_winreg), \
                 mock.patch.object(QMessageBox, "critical"):
                self.assertFalse(ed.set_as_default_pdf_editor())
            self.assertTrue(sub_winreg.CreateKey.called)

            menu_hits = []

            class _SubMenu(app_main.QMenu):
                def exec(self_menu, *args, **kwargs):
                    menu_hits.append("sub")
                    return None

            with mock.patch("editor.window.QMenu", _SubMenu):
                ed.show_settings_menu()
            self.assertEqual(menu_hits, ["sub"])

            with mock.patch.object(updater, "UpdateCheckDialog") as mock_u_dlg:
                mock_u_dlg.return_value.exec.return_value = 0
                ed.check_for_updates()
                mock_u_dlg.assert_called_once()
        finally:
            _env_isolation.destroy_qt_widget(ed)


if __name__ == "__main__":
    unittest.main()
