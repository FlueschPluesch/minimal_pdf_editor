"""Unit and syntax regression tests for build.ps1, build.sh, and README build docs.

Covers Round-2 build findings:
- R2-BLD-01: PowerShell 5.1 ErrorActionPreference="Stop" + stderr redirection safety
  in Invoke-Checked and Python version probes, plus Python <3.6 format compatibility.
- R2-BLD-02: Scrubbing $env:PATH around PyInstaller so third-party host directories
  cannot leak outdated UCRT/api-ms-win DLLs into dist/Minimal_PDF_Editor.exe.
- R2-BLD-03: --upgrade-strategy eager under -UpgradeDeps / --upgrade-deps in
  build.ps1, build.sh, and README.md.
"""

import base64
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

import _env_isolation

REPO_ROOT = Path(_env_isolation.PROJECT_ROOT)
BUILD_PS1 = REPO_ROOT / "build.ps1"
BUILD_SH = REPO_ROOT / "build.sh"
README_MD = REPO_ROOT / "README.md"
GITATTRIBUTES = REPO_ROOT / ".gitattributes"


def _run_powershell(script: str, timeout: int = 30) -> subprocess.CompletedProcess:
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-OutputFormat", "Text", "-EncodedCommand", encoded],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _find_working_bash() -> str | None:
    """Return a working bash binary path, avoiding the unconfigured Windows WSL stub."""
    candidates = []
    which_bash = shutil.which("bash")
    if which_bash:
        candidates.append(which_bash)
    if sys.platform == "win32":
        for git_bash in (
            r"C:\Program Files\Git\bin\bash.exe",
            r"C:\Program Files\Git\usr\bin\bash.exe",
        ):
            if os.path.isfile(git_bash) and git_bash not in candidates:
                candidates.append(git_bash)

    for cand in candidates:
        if sys.platform == "win32" and os.path.normcase(cand).endswith(r"\system32\bash.exe"):
            continue
        try:
            probe = subprocess.run(
                [cand, "-c", "exit 0"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if probe.returncode == 0:
                return cand
        except OSError:
            continue
    return None


class TestBuildScripts(unittest.TestCase):
    def test_build_ps1_static_contracts_r2_bld_01_02_03(self):
        """Verify build.ps1 contains R2-BLD-01/02/03 protections and companion DLL bundling."""
        text = BUILD_PS1.read_text(encoding="utf-8")

        # R2-BLD-01: Invoke-Checked and version probes relax ErrorActionPreference inside try/finally
        self.assertIn('$ErrorActionPreference = "Continue"', text)
        self.assertIn("$ErrorActionPreference = $prevEap", text)
        self.assertIn(
            "'{0}.{1}'.format(sys.version_info.major, sys.version_info.minor)",
            text,
        )
        self.assertNotIn("f'{sys.version_info", text)

        # R2-BLD-02: PATH scrubbed to venv\Scripts, sys.base_prefix, System32, SystemRoot around PyInstaller
        self.assertIn("sys.base_prefix", text)
        self.assertIn("$origPath = $env:PATH", text)
        self.assertIn("$env:PATH = $origPath", text)
        self.assertRegex(text, r'Join-Path\s+\$venvDir\s+"Scripts"')
        self.assertRegex(text, r'Join-Path\s+\$sysRoot\s+"System32"')

        # Companion MSVC++ runtime DLLs remain explicitly bundled into PyQt6\Qt6\bin
        for dll in (
            "concrt140.dll",
            "msvcp140_atomic_wait.dll",
            "msvcp140_codecvt_ids.dll",
            "vcruntime140_threads.dll",
        ):
            self.assertIn(dll, text)

        # R2-BLD-03: -UpgradeDeps uses eager strategy (never only-if-needed)
        self.assertIn('"--upgrade-strategy", "eager"', text)
        self.assertNotIn("only-if-needed", text)

    @unittest.skipUnless(sys.platform == "win32", "Windows PowerShell 5.1 AST & runtime tests")
    def test_build_ps1_parses_cleanly_with_powershell_parser(self):
        """build.ps1 must have 0 syntax errors under Windows PowerShell 5.1 Parser::ParseFile."""
        ps_script = f"""
$tokens = $null
$errors = $null
[void][System.Management.Automation.Language.Parser]::ParseFile('{BUILD_PS1}', [ref]$tokens, [ref]$errors)
if ($errors.Count -gt 0) {{
    $errors | ForEach-Object {{ Write-Output $_.ToString() }}
    exit 1
}}
Write-Output "PARSE_OK"
"""
        proc = _run_powershell(ps_script)
        self.assertEqual(proc.returncode, 0, f"Parser failed:\nstdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn("PARSE_OK", proc.stdout)

    @unittest.skipUnless(sys.platform == "win32", "Windows PowerShell 5.1 native stderr behavior test")
    def test_build_ps1_invoke_checked_and_version_probe_survive_stderr_under_stop(self):
        """R2-BLD-01: Actual Invoke-Checked from build.ps1 tolerates stderr under 2>&1 and still fails on rc!=0."""
        py_exe = sys.executable.replace("'", "''")
        ps_script = f"""
$ErrorActionPreference = "Stop"
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile('{BUILD_PS1}', [ref]$tokens, [ref]$errors)
if ($errors.Count -gt 0) {{ throw "Parse errors in build.ps1" }}
$fnAst = $ast.Find({{ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Invoke-Checked' }}, $true)
if ($null -eq $fnAst) {{ throw "Invoke-Checked not found" }}
Invoke-Expression $fnAst.Extent.Text

# 1. Native command writing to stderr with exit code 0 under 2>&1 must NOT throw RemoteException
$out = Invoke-Checked -FilePath '{py_exe}' -ArgumentList @('-B', '-c', "import sys; sys.stderr.write('INFO: benign log\\n'); sys.exit(0)") -Description 'Benign stderr' 2>&1
if ($ErrorActionPreference -ne 'Stop') {{ throw "EAP not restored after success: $ErrorActionPreference" }}
Write-Output "CASE1_OK"

# 2. Native command exiting non-zero MUST throw checked error AND still restore EAP to Stop
$threwExpected = $false
try {{
    Invoke-Checked -FilePath '{py_exe}' -ArgumentList @('-B', '-c', "import sys; sys.stderr.write('boom\\n'); sys.exit(7)") -Description 'Expected fail' 2>&1 | Out-Null
}} catch {{
    if ($_.Exception.Message -like '*Expected fail failed with exit code 7*') {{
        $threwExpected = $true
    }} else {{
        throw "Unexpected error message: $($_.Exception.Message)"
    }}
}}
if (-not $threwExpected) {{ throw "Invoke-Checked did not throw on exit code 7" }}
if ($ErrorActionPreference -ne 'Stop') {{ throw "EAP not restored after failure: $ErrorActionPreference" }}
Write-Output "CASE2_OK"

# 3. Version-probe pattern with 2>$null survives stderr warnings when EAP="Stop"
$pyVersionCheckCode = "import sys; sys.stderr.write('DeprecationWarning: noise\\n'); print('{{0}}.{{1}}'.format(sys.version_info.major, sys.version_info.minor)); sys.exit(0 if sys.version_info >= (3, 11) else 1)"
$prevEap = $ErrorActionPreference
$ErrorActionPreference = "Continue"
$global:LASTEXITCODE = 0
try {{
    $ver = ((& '{py_exe}' -B -c $pyVersionCheckCode 2>$null) | Select-Object -Last 1)
    $rc = $LASTEXITCODE
}} finally {{
    $ErrorActionPreference = $prevEap
}}
if ($rc -ne 0) {{ throw "Version probe returned rc=$rc" }}
if ($ver -notmatch '^\\d+\\.\\d+$') {{ throw "Unexpected version output: '$ver'" }}
if ($ErrorActionPreference -ne 'Stop') {{ throw "EAP not restored after version probe" }}
Write-Output "CASE3_OK:$ver"
"""
        proc = _run_powershell(ps_script)
        self.assertEqual(proc.returncode, 0, f"PS runtime check failed:\nstdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn("CASE1_OK", proc.stdout)
        self.assertIn("CASE2_OK", proc.stdout)
        self.assertIn("CASE3_OK:", proc.stdout)

    def test_build_sh_lf_endings_contracts_and_bash_syntax(self):
        """R2-BLD-03 & portability: build.sh has LF endings, eager upgrade strategy, and passes bash -n."""
        raw = BUILD_SH.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "build.sh must not have a UTF-8 BOM")
        self.assertNotIn(b"\r\n", raw, "build.sh must use LF line endings (not CRLF)")

        text = raw.decode("utf-8")
        self.assertIn("set -euo pipefail", text)
        self.assertIn("--upgrade-strategy eager", text)
        self.assertNotIn("only-if-needed", text)
        self.assertIn(
            '"{0}.{1}".format(sys.version_info.major, sys.version_info.minor)',
            text,
        )
        self.assertNotIn('f"{sys.version_info', text)

        bash_bin = _find_working_bash()
        if bash_bin is not None:
            proc = subprocess.run(
                [bash_bin, "-n", str(BUILD_SH)],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"bash -n build.sh failed:\nstdout={proc.stdout}\nstderr={proc.stderr}",
            )

    def test_gitattributes_pins_shell_scripts_to_lf(self):
        """R3-BLD-01: .gitattributes must pin *.sh to eol=lf so windows-latest CI never checks out CRLF."""
        self.assertTrue(GITATTRIBUTES.is_file(), ".gitattributes must exist at repository root")
        text = GITATTRIBUTES.read_text(encoding="utf-8")
        self.assertRegex(text, r"(?m)^\*\.sh\s+.*\beol=lf\b")
        self.assertRegex(text, r"(?m)^\*\.ps1\s+.*\beol=crlf\b")

        git_bin = shutil.which("git")
        if git_bin and (REPO_ROOT / ".git").exists():
            proc = subprocess.run(
                [git_bin, "check-attr", "eol", "build.sh"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"git check-attr failed:\nstdout={proc.stdout}\nstderr={proc.stderr}",
            )
            self.assertRegex(proc.stdout.strip(), r"build\.sh:\s*eol:\s*lf$")

    def test_readme_documents_eager_upgrade_strategy(self):
        """R2-BLD-03: README.md accurately documents eager transitive dependency refresh."""
        readme = README_MD.read_text(encoding="utf-8")
        self.assertIn("--upgrade-strategy eager", readme)
        self.assertIn("-UpgradeDeps", readme)
        self.assertIn("--upgrade-deps", readme)
        self.assertNotIn("only-if-needed", readme)


if __name__ == "__main__":
    unittest.main()
