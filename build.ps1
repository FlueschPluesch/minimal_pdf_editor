# Run this script to generate a single executable file for Minimal PDF Editor
param(
    [switch]$Force,
    [switch]$UpgradeDeps
)

$ErrorActionPreference = "Stop"

function Invoke-Checked {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [Parameter(Mandatory = $true)][string[]]$ArgumentList,
        [Parameter(Mandatory = $true)][string]$Description
    )
    & $FilePath @ArgumentList
    if ($LASTEXITCODE -ne 0) {
        throw "$Description failed with exit code $LASTEXITCODE."
    }
}

function Write-Utf8NoBom {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Content
    )
    $fullPath = [System.IO.Path]::GetFullPath($Path)
    $tmpPath = "$fullPath.tmp"
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($tmpPath, $Content, $utf8NoBom)
    Move-Item -Path $tmpPath -Destination $fullPath -Force
}

Write-Host "Setting up environment for Minimal PDF Editor..."

# Ensure Python is available BEFORE mutating version.json
if (!(Get-Command "python" -ErrorAction SilentlyContinue)) {
    Write-Error "Python is not installed or not in your PATH. Please install Python 3.10+ and try again."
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
if (!(Test-Path -Path ".\venv")) {
    Write-Host "Creating virtual environment..."
    Invoke-Checked -FilePath "python" -ArgumentList @("-m", "venv", "venv") -Description "Virtual environment creation"
}

$python = ".\venv\Scripts\python.exe"
if (!(Test-Path -Path $python)) {
    Write-Error "Virtual environment Python executable not found at $python."
    exit 1
}

# Install pinned dependencies (opt-in upgrade via -UpgradeDeps)
if ($UpgradeDeps) {
    Write-Host "Upgrading dependencies from requirements.txt (-UpgradeDeps)..."
    Invoke-Checked -FilePath $python -ArgumentList @("-m", "pip", "install", "--upgrade", "pip", "--quiet") -Description "pip upgrade"
    Invoke-Checked -FilePath $python -ArgumentList @("-m", "pip", "install", "--upgrade", "-r", "requirements.txt", "--quiet") -Description "Dependency upgrade"
} else {
    Write-Host "Installing pinned dependencies from requirements.txt..."
    Invoke-Checked -FilePath $python -ArgumentList @("-m", "pip", "install", "-r", "requirements.txt", "--quiet") -Description "Dependency installation"
}

# Convert icon.png to icon.ico if it exists (high-quality multi-resolution)
if (Test-Path ".\icon.png") {
    Write-Host "Converting icon.png to icon.ico (high-quality)..."
    $iconScript = "from PIL import Image; img = Image.open('icon.png').convert('RGBA'); side = max(img.size); square = Image.new('RGBA', (side, side), (0,0,0,0)); square.paste(img, ((side - img.width)//2, (side - img.height)//2)); square.save('icon.ico', sizes=[(16,16), (32,32), (48,48), (64,64), (128,128), (256,256)])"
    Invoke-Checked -FilePath $python -ArgumentList @("-c", $iconScript) -Description "Icon conversion"
}

# Snapshot version.json so it can be restored if PyInstaller fails
$versionFile = ".\version.json"
$hadVersionFile = Test-Path $versionFile
$originalVersionBytes = $null
if ($hadVersionFile) {
    $originalVersionBytes = [System.IO.File]::ReadAllBytes([System.IO.Path]::GetFullPath($versionFile))
}

Write-Host "Updating build version..."
if ($hadVersionFile) {
    $rawVersion = [System.IO.File]::ReadAllText([System.IO.Path]::GetFullPath($versionFile), [System.Text.Encoding]::UTF8)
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
    Write-Utf8NoBom -Path $versionFile -Content ($version | ConvertTo-Json)
    Write-Host "Release: $($version.version) | New Build Number: $($version.build_number)"
} else {
    $version = [ordered]@{ version = "V2.6.0"; build_number = 1; year = (Get-Date).Year }
    Write-Utf8NoBom -Path $versionFile -Content ($version | ConvertTo-Json)
    Write-Host "Initialized version.json with Release V2.6.0 and Build Number 1"
}

try {
    # Clean up old spec files to ensure a fresh build with the latest settings
    Remove-Item -Path "*.spec" -ErrorAction SilentlyContinue

    Write-Host "Building Minimal PDF Editor executable..."
    $buildArgs = @("-m", "PyInstaller", "--noconfirm", "--onefile", "--windowed")

    if (Test-Path ".\icon.ico") {
        $buildArgs += "--icon", "icon.ico"
        $buildArgs += "--add-data", "icon.ico;."
    }

    $buildArgs += "--name", "Minimal_PDF_Editor"
    $buildArgs += "--add-data", "version.json;."
    if (Test-Path ".\icon.png") {
        $buildArgs += "--add-data", "icon.png;."
    }

    # Bundle companion MSVC++ runtime DLLs into PyQt6\Qt6\bin (where PyQt6's hook already places
    # msvcp140*.dll / vcruntime140*.dll and main.py registers os.add_dll_directory()) without duplicating
    # DLLs into _MEIPASS root.
    $qtBinDir = ".\venv\Lib\site-packages\PyQt6\Qt6\bin"
    foreach ($dllName in @("concrt140.dll", "msvcp140_atomic_wait.dll", "msvcp140_codecvt_ids.dll", "vcruntime140_threads.dll")) {
        $dllPath = Join-Path $qtBinDir $dllName
        if (Test-Path $dllPath) {
            $buildArgs += "--add-binary", "$dllPath;PyQt6\Qt6\bin"
        }
    }

    $buildArgs += ".\main.py"

    Invoke-Checked -FilePath $python -ArgumentList $buildArgs -Description "PyInstaller build"

    if (!(Test-Path ".\dist\Minimal_PDF_Editor.exe")) {
        throw "Build finished but .\dist\Minimal_PDF_Editor.exe was not produced."
    }
} catch {
    Write-Warning "Build failed; restoring previous version.json..."
    $fullVersionPath = [System.IO.Path]::GetFullPath($versionFile)
    if ($hadVersionFile -and $null -ne $originalVersionBytes) {
        [System.IO.File]::WriteAllBytes($fullVersionPath, $originalVersionBytes)
    } elseif (-not $hadVersionFile -and (Test-Path $fullVersionPath)) {
        Remove-Item -Path $fullVersionPath -Force -ErrorAction SilentlyContinue
    }
    throw
}

Write-Host "Build complete! You can find the executable in 'dist\Minimal_PDF_Editor.exe'."
