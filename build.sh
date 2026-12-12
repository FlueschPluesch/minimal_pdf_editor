#!/usr/bin/env bash
set -euo pipefail

# Run this script to generate a single executable file for Minimal PDF Editor
UPGRADE_DEPS=0
for arg in "$@"; do
    case "$arg" in
        --upgrade-deps)
            UPGRADE_DEPS=1
            ;;
        *)
            echo "Error: Unknown argument '$arg'. Supported options: --upgrade-deps" >&2
            exit 1
            ;;
    esac
done

echo "Setting up environment for Minimal PDF Editor..."

# Check if python3 is installed BEFORE mutating version.json
if ! command -v python3 &> /dev/null; then
    echo "Error: Python 3 is not installed or not in your PATH. Please install Python 3.10+ and try again." >&2
    exit 1
fi

# Create virtual environment if it doesn't exist
if [ ! -d "venv" ]; then
    echo "Creating virtual environment..."
    python3 -m venv venv
fi

# Activate virtual environment
# shellcheck disable=SC1091
source venv/bin/activate

# Install pinned dependencies (opt-in upgrade via --upgrade-deps)
if [ "$UPGRADE_DEPS" -eq 1 ]; then
    echo "Upgrading dependencies from requirements.txt (--upgrade-deps)..."
    python3 -m pip install --upgrade pip --quiet
    python3 -m pip install --upgrade -r requirements.txt --quiet
else
    echo "Installing pinned dependencies from requirements.txt..."
    python3 -m pip install -r requirements.txt --quiet
fi

OS_NAME="$(uname -s)"

# Convert icon.png to platform icon format(s)
if [ -f "icon.png" ]; then
    echo "Converting icon.png to icon.ico (high-quality)..."
    python3 -c "from PIL import Image; img = Image.open('icon.png').convert('RGBA'); side = max(img.size); square = Image.new('RGBA', (side, side), (0,0,0,0)); square.paste(img, ((side - img.width)//2, (side - img.height)//2)); square.save('icon.ico', sizes=[(16,16), (32,32), (48,48), (64,64), (128,128), (256,256)])"
    if [ "$OS_NAME" = "Darwin" ]; then
        echo "Converting icon.png to icon.icns for macOS..."
        python3 -c "from PIL import Image; img = Image.open('icon.png').convert('RGBA'); side = max(img.size); square = Image.new('RGBA', (side, side), (0,0,0,0)); square.paste(img, ((side - img.width)//2, (side - img.height)//2)); square.save('icon.icns')" || echo "Warning: Could not generate icon.icns; proceeding without macOS bundle icon."
    fi
fi

# Snapshot version.json so it is restored if PyInstaller fails
VERSION_BACKUP=""
HAD_VERSION_FILE=0
if [ -f "version.json" ]; then
    HAD_VERSION_FILE=1
    VERSION_BACKUP="$(mktemp)"
    cp "version.json" "$VERSION_BACKUP"
fi

restore_version_on_error() {
    local exit_code=$?
    if [ "$exit_code" -ne 0 ]; then
        echo "Build failed; restoring previous version.json..." >&2
        if [ "$HAD_VERSION_FILE" -eq 1 ] && [ -n "$VERSION_BACKUP" ] && [ -f "$VERSION_BACKUP" ]; then
            cp "$VERSION_BACKUP" "version.json"
        elif [ "$HAD_VERSION_FILE" -eq 0 ]; then
            rm -f "version.json"
        fi
    fi
    if [ -n "$VERSION_BACKUP" ] && [ -f "$VERSION_BACKUP" ]; then
        rm -f "$VERSION_BACKUP"
    fi
}
trap restore_version_on_error EXIT

echo "Updating build version..."
python3 - <<'PY'
import datetime, json, os

path = "version.json"
if os.path.exists(path):
    with open(path, "r", encoding="utf-8-sig") as f:
        v = json.load(f)
    if not isinstance(v, dict):
        v = {}
    if not v.get("version"):
        v["version"] = "V2.6.0"
    v["build_number"] = int(v.get("build_number", 0)) + 1
    v["year"] = datetime.datetime.now().year
    msg = f"Release: {v['version']} | New Build Number: {v['build_number']}"
else:
    v = {"version": "V2.6.0", "build_number": 1, "year": datetime.datetime.now().year}
    msg = f"Initialized version.json with Release {v['version']} and Build Number 1"

tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as f:
    json.dump(v, f, indent=4)
    f.write("\n")
os.replace(tmp, path)
print(msg)
PY

# Clean up old spec files
rm -f *.spec

echo "Building Minimal PDF Editor executable..."
PYINSTALLER_ARGS=("--noconfirm" "--onefile" "--windowed")

if [ "$OS_NAME" = "Darwin" ]; then
    if [ -f "icon.icns" ]; then
        PYINSTALLER_ARGS+=("--icon" "icon.icns")
    fi
else
    if [ -f "icon.ico" ]; then
        PYINSTALLER_ARGS+=("--icon" "icon.ico")
    fi
fi

PYINSTALLER_ARGS+=("--name" "Minimal_PDF_Editor")
# Note: Path separator for --add-data is ':' on Linux/macOS
PYINSTALLER_ARGS+=("--add-data" "version.json:.")
if [ -f "icon.png" ]; then
    PYINSTALLER_ARGS+=("--add-data" "icon.png:.")
fi
if [ -f "icon.ico" ]; then
    PYINSTALLER_ARGS+=("--add-data" "icon.ico:.")
fi
PYINSTALLER_ARGS+=("main.py")

python3 -m PyInstaller "${PYINSTALLER_ARGS[@]}"

echo "Build complete! You can find the executable in the 'dist' folder."
