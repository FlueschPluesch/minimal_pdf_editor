# Run this script to generate a single executable file for the PDF Editor App
Write-Host "Updating build version..."
$versionFile = ".\version.json"
if (Test-Path $versionFile) {
    $version = Get-Content $versionFile | ConvertFrom-Json
    if (-not ($version.PSObject.Properties.Name -contains "version") -or [string]::IsNullOrWhiteSpace($version.version)) {
        $version | Add-Member -NotePropertyName "version" -NotePropertyValue "V2.6.0" -Force
    }
    $version.build_number = [int]$version.build_number + 1
    $version.year = (Get-Date).Year
    $version | ConvertTo-Json | Set-Content $versionFile
    Write-Host "Release: $($version.version) | New Build Number: $($version.build_number)"
} else {
    $version = [ordered]@{ version = "V2.6.0"; build_number = 1; year = (Get-Date).Year }
    $version | ConvertTo-Json | Set-Content $versionFile
    Write-Host "Initialized version.json with Release V2.6.0 and Build Number 1"
}

Write-Host "Setting up environment for PDF Editor..."

# Ensure Python is available
if (!(Get-Command "python" -ErrorAction SilentlyContinue)) {
    Write-Error "Python is not installed or not in your PATH. Please install Python 3.10+ and try again."
    exit 1
}

# Create virtual environment if it doesn't exist
if (!(Test-Path -Path "venv")) {
    Write-Host "Creating virtual environment..."
    python -m venv venv
}

# Install or upgrade dependencies
Write-Host "Installing/Upgrading dependencies (including latest PyMuPDF)..."
.\venv\Scripts\python.exe -m pip install --upgrade pip --quiet
.\venv\Scripts\python.exe -m pip install --upgrade -r requirements.txt --quiet

# Convert icon.png to icon.ico if it exists (high-quality multi-resolution)
if (Test-Path ".\icon.png") {
    Write-Host "Converting icon.png to icon.ico (high-quality)..."
    .\venv\Scripts\python.exe -c "from PIL import Image; img = Image.open('icon.png').convert('RGBA'); side = max(img.size); square = Image.new('RGBA', (side, side), (0,0,0,0)); square.paste(img, ((side - img.width)//2, (side - img.height)//2)); square.save('icon.ico', sizes=[(16,16), (32,32), (48,48), (64,64), (128,128), (256,256)])"
}

# Close any running instance of the editor before building so PyInstaller can write to dist
$running = Get-Process -Name "Minimal_PDF_Editor" -ErrorAction SilentlyContinue
if ($running) {
    Write-Host "Closing running instance of Minimal_PDF_Editor..."
    $running | Stop-Process -Force -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 1
}

# Clean up old spec files to ensure a fresh build with the new icon settings
Remove-Item -Path "*.spec" -ErrorAction SilentlyContinue

Write-Host "Building Minimal PDF Editor executable..."
$python = ".\venv\Scripts\python.exe"
$buildArgs = @("-m", "PyInstaller", "--noconfirm", "--onefile", "--windowed")

if (Test-Path ".\icon.ico") {
    $buildArgs += "--icon", "icon.ico"
    $buildArgs += "--add-data", "icon.ico;."
}

$buildArgs += "--name", "Minimal_PDF_Editor"
$buildArgs += "--add-data", "version.json;."
$buildArgs += "--add-data", "icon.png;."

# Bundle MSVC++ runtime DLLs into _MEIPASS root so PyMuPDF & Qt run on clean Windows 10/11 without VC++ Redistributable
$qtBinDir = ".\venv\Lib\site-packages\PyQt6\Qt6\bin"
foreach ($dllName in @("msvcp140.dll", "msvcp140_1.dll", "msvcp140_2.dll")) {
    $dllPath = Join-Path $qtBinDir $dllName
    if (Test-Path $dllPath) {
        $buildArgs += "--add-binary", "$dllPath;."
    }
}

$buildArgs += ".\main.py"

& $python $buildArgs

Write-Host "Build complete! You can find the executable in the 'dist' folder."