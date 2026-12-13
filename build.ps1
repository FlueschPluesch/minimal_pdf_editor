# Run this script to generate a single executable file for Minimal PDF Editor
param(
    [switch]$Force,
    [switch]$UpgradeDeps
)

$ErrorActionPreference = "Stop"

$scriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { (Get-Location).ProviderPath }

function Resolve-BuildPath {
    param([Parameter(Mandatory = $true)][string]$Path)
    return $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Path)
}

function Invoke-Checked {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [Parameter(Mandatory = $true)][string[]]$ArgumentList,
        [Parameter(Mandatory = $true)][string]$Description
    )
    # Verify command exists under active ErrorActionPreference so missing executables fail fast
    if ($FilePath -match '[\\/]' -or $FilePath -match '^[A-Za-z]:') {
        if (-not (Test-Path -LiteralPath $FilePath)) {
            throw "$Description failed: executable not found at '$FilePath'."
        }
    } else {
        $null = Get-Command -Name $FilePath -ErrorAction Stop
    }
    # Temporarily relax ErrorActionPreference to Continue so Windows PowerShell 5.1 does not
    # turn benign native stderr output (e.g. PyInstaller INFO logs or pip notices under 2>&1)
    # into a terminating RemoteException; strictly check $LASTEXITCODE instead.
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $global:LASTEXITCODE = 0
    try {
        & $FilePath @ArgumentList
        $exitCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevEap
    }
    if ($exitCode -ne 0) {
        throw "$Description failed with exit code $exitCode."
    }
}

function Write-Utf8NoBom {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Content
    )
    $fullPath = Resolve-BuildPath -Path $Path
    $tmpPath = "$fullPath.tmp"
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($tmpPath, $Content, $utf8NoBom)
    Move-Item -Path $tmpPath -Destination $fullPath -Force
}

Push-Location -LiteralPath $scriptDir
try {
Write-Host "Setting up environment for Minimal PDF Editor..."

# Ensure Python 3.11+ is available BEFORE mutating version.json
if (!(Get-Command "python" -ErrorAction SilentlyContinue)) {
    Write-Error "Python is not installed or not in your PATH. Please install Python 3.11+ and try again."
    exit 1
}

$pyVersionCheckCode = "import sys; print('{0}.{1}'.format(sys.version_info.major, sys.version_info.minor)); sys.exit(0 if sys.version_info >= (3, 11) else 1)"
$prevEap = $ErrorActionPreference
$ErrorActionPreference = "Continue"
$global:LASTEXITCODE = 0
try {
    $pyVersion = ((& python -c $pyVersionCheckCode 2>$null) | Select-Object -Last 1)
    $pyExitCode = $LASTEXITCODE
} finally {
    $ErrorActionPreference = $prevEap
}
if ($pyExitCode -ne 0) {
    $foundPy = if ($pyVersion) { "Python $pyVersion" } else { "an unsupported or broken Python executable" }
    Write-Error "Python 3.11+ is required by requirements.txt (found $foundPy). Please install Python 3.11+ and try again."
    exit 1
}

# Check for running instances before modifying build artifacts
$running = Get-Process -Name "Minimal_PDF_Editor" -ErrorAction SilentlyContinue
if ($running) {
    if (-not $Force) {
        Write-Error "Minimal_PDF_Editor is currently running. Please close all open windows (to avoid losing unsaved work) or re-run with -Force."
        exit 1
    }
    Write-Host "Closing running instance(s) of Minimal_PDF_Editor (-Force)..."
    $running | Stop-Process -Force -ErrorAction SilentlyContinue
    $waitDeadline = (Get-Date).AddSeconds(5)
    while ((Get-Process -Name "Minimal_PDF_Editor" -ErrorAction SilentlyContinue) -and ((Get-Date) -lt $waitDeadline)) {
        Start-Sleep -Milliseconds 200
    }
    if (Get-Process -Name "Minimal_PDF_Editor" -ErrorAction SilentlyContinue) {
        Write-Error "Running Minimal_PDF_Editor process did not exit in time."
        exit 1
    }
}

# Create virtual environment if it doesn't exist
$venvDir = Join-Path $scriptDir "venv"
if (!(Test-Path -LiteralPath $venvDir)) {
    Write-Host "Creating virtual environment..."
    Invoke-Checked -FilePath "python" -ArgumentList @("-m", "venv", $venvDir) -Description "Virtual environment creation"
}

$python = Join-Path $venvDir "Scripts\python.exe"
if (!(Test-Path -LiteralPath $python)) {
    Write-Error "Virtual environment Python executable not found at $python."
    exit 1
}

$prevEap = $ErrorActionPreference
$ErrorActionPreference = "Continue"
$global:LASTEXITCODE = 0
try {
    $venvPyVersion = ((& $python -c $pyVersionCheckCode 2>$null) | Select-Object -Last 1)
    $venvPyExitCode = $LASTEXITCODE
} finally {
    $ErrorActionPreference = $prevEap
}
if ($venvPyExitCode -ne 0) {
    $foundVenvPy = if ($venvPyVersion) { "Python $venvPyVersion" } else { "an unsupported Python version" }
    Write-Error "Virtual environment at $venvDir uses $foundVenvPy, but Python 3.11+ is required. Remove .\venv and re-run."
    exit 1
}

# Install pinned dependencies (-UpgradeDeps upgrades pip and eagerly refreshes transitive deps while honoring exact pins)
if ($UpgradeDeps) {
    Write-Host "Upgrading pip and eagerly refreshing transitive dependencies from requirements.txt (-UpgradeDeps; exact pins in requirements.txt remain fixed)..."
    Invoke-Checked -FilePath $python -ArgumentList @("-m", "pip", "install", "--upgrade", "pip", "--quiet") -Description "pip upgrade"
    Invoke-Checked -FilePath $python -ArgumentList @("-m", "pip", "install", "--upgrade", "--upgrade-strategy", "eager", "-r", (Join-Path $scriptDir "requirements.txt"), "--quiet") -Description "Dependency refresh"
} else {
    Write-Host "Installing pinned dependencies from requirements.txt..."
    Invoke-Checked -FilePath $python -ArgumentList @("-m", "pip", "install", "-r", (Join-Path $scriptDir "requirements.txt"), "--quiet") -Description "Dependency installation"
}

# Convert icon.png to icon.ico if it exists (high-quality multi-resolution)
$iconPngPath = Join-Path $scriptDir "icon.png"
$iconIcoPath = Join-Path $scriptDir "icon.ico"
if (Test-Path -LiteralPath $iconPngPath) {
    Write-Host "Converting icon.png to icon.ico (high-quality)..."
    $iconScript = "from PIL import Image; img = Image.open('icon.png').convert('RGBA'); side = max(img.size); square = Image.new('RGBA', (side, side), (0,0,0,0)); square.paste(img, ((side - img.width)//2, (side - img.height)//2)); square.save('icon.ico', sizes=[(16,16), (32,32), (48,48), (64,64), (128,128), (256,256)])"
    Invoke-Checked -FilePath $python -ArgumentList @("-c", $iconScript) -Description "Icon conversion"
}

# Snapshot version.json so it is restored on any failure OR Ctrl+C interruption
$versionFile = Join-Path $scriptDir "version.json"
$hadVersionFile = Test-Path -LiteralPath $versionFile
$originalVersionBytes = $null
if ($hadVersionFile) {
    $originalVersionBytes = [System.IO.File]::ReadAllBytes($versionFile)
}

$versionMutated = $false
$buildSucceeded = $false

try {
    Write-Host "Updating build version..."
    if ($hadVersionFile) {
        $rawVersion = [System.IO.File]::ReadAllText($versionFile, [System.Text.Encoding]::UTF8)
        $version = $rawVersion | ConvertFrom-Json
        if (-not ($version.PSObject.Properties.Name -contains "version") -or [string]::IsNullOrWhiteSpace($version.version)) {
            $version | Add-Member -NotePropertyName "version" -NotePropertyValue "V2.6.0" -Force
        }
        $currentBuild = 0
        if ($version.PSObject.Properties.Name -contains "build_number" -and $null -ne $version.build_number) {
            $currentBuild = [int]$version.build_number
        }
        $version | Add-Member -NotePropertyName "build_number" -NotePropertyValue ($currentBuild + 1) -Force
        $version | Add-Member -NotePropertyName "year" -NotePropertyValue (Get-Date).Year -Force
        $versionMutated = $true
        Write-Utf8NoBom -Path $versionFile -Content ($version | ConvertTo-Json)
        Write-Host "Release: $($version.version) | New Build Number: $($version.build_number)"
    } else {
        $version = [ordered]@{ version = "V2.6.0"; build_number = 1; year = (Get-Date).Year }
        $versionMutated = $true
        Write-Utf8NoBom -Path $versionFile -Content ($version | ConvertTo-Json)
        Write-Host "Initialized version.json with Release V2.6.0 and Build Number 1"
    }

    # Clean up old spec files to ensure a fresh build with the latest settings
    Remove-Item -Path (Join-Path $scriptDir "*.spec") -ErrorAction SilentlyContinue

    Write-Host "Building Minimal PDF Editor executable..."
    $buildArgs = @(
        "-m", "PyInstaller",
        "--noconfirm",
        "--onefile",
        "--windowed",
        "--noupx",
        "--exclude-module", "PIL",
        "--exclude-module", "numpy",
        "--exclude-module", "onnxruntime",
        "--exclude-module", "pymupdf_layout",
        "--exclude-module", "pymupdf4llm"
    )

    if (Test-Path -LiteralPath $iconIcoPath) {
        $buildArgs += "--icon", "icon.ico"
        $buildArgs += "--add-data", "icon.ico;."
    }

    $buildArgs += "--name", "Minimal_PDF_Editor"
    $buildArgs += "--add-data", "version.json;."
    if (Test-Path -LiteralPath $iconPngPath) {
        $buildArgs += "--add-data", "icon.png;."
    }

    # Bundle companion MSVC++ runtime DLLs into PyQt6\Qt6\bin (where PyQt6's hook already places
    # msvcp140*.dll / vcruntime140*.dll and main.py registers os.add_dll_directory()) without duplicating
    # DLLs into _MEIPASS root.
    $qtBinDir = Join-Path $venvDir "Lib\site-packages\PyQt6\Qt6\bin"
    foreach ($dllName in @("concrt140.dll", "msvcp140_atomic_wait.dll", "msvcp140_codecvt_ids.dll", "vcruntime140_threads.dll")) {
        $dllPath = Join-Path $qtBinDir $dllName
        if (Test-Path -LiteralPath $dllPath) {
            $buildArgs += "--add-binary", "$dllPath;PyQt6\Qt6\bin"
        }
    }

    $buildArgs += (Join-Path $scriptDir "main.py")

    # Scrub PATH during PyInstaller analysis so unrelated third-party app directories on the build
    # machine (which may ship outdated ucrtbase.dll / api-ms-win-*.dll) cannot leak into dist\.
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $global:LASTEXITCODE = 0
    try {
        $basePyDir = ((& $python -c "import sys; print(sys.base_prefix)" 2>$null) | Select-Object -Last 1)
        $basePyExit = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevEap
    }
    if ($basePyExit -ne 0 -or [string]::IsNullOrWhiteSpace($basePyDir)) {
        throw "Failed to determine base Python directory from $python."
    }
    $sysRoot = if ($env:SystemRoot) { $env:SystemRoot } else { [System.Environment]::GetFolderPath("Windows") }
    $cleanPathEntries = @(
        (Join-Path $venvDir "Scripts"),
        $basePyDir.Trim(),
        (Join-Path $sysRoot "System32"),
        $sysRoot
    ) | Where-Object { -not [string]::IsNullOrWhiteSpace($_) } | Select-Object -Unique

    $origPath = $env:PATH
    $env:PATH = ($cleanPathEntries -join ";")
    try {
        Invoke-Checked -FilePath $python -ArgumentList $buildArgs -Description "PyInstaller build"
    } finally {
        $env:PATH = $origPath
    }

    $distExe = Join-Path $scriptDir "dist\Minimal_PDF_Editor.exe"
    if (!(Test-Path -LiteralPath $distExe)) {
        throw "Build finished but $distExe was not produced."
    }

    $buildSucceeded = $true
} finally {
    if ($versionMutated -and -not $buildSucceeded) {
        Write-Warning "Build did not complete; restoring previous version.json..."
        if ($hadVersionFile -and $null -ne $originalVersionBytes) {
            [System.IO.File]::WriteAllBytes($versionFile, $originalVersionBytes)
        } elseif (-not $hadVersionFile -and (Test-Path -LiteralPath $versionFile)) {
            Remove-Item -LiteralPath $versionFile -Force -ErrorAction SilentlyContinue
        }
    }
}

Write-Host "Build complete! You can find the executable in 'dist\Minimal_PDF_Editor.exe'."
} finally {
    Pop-Location
}
