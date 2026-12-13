#!/usr/bin/env bash
set -euo pipefail

# Anchor to repository root regardless of caller's working directory
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# Run this script to generate a standalone build for Minimal PDF Editor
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

# Check if python3 (3.11+) is installed BEFORE mutating version.json
if ! command -v python3 &> /dev/null; then
    echo "Error: Python 3 is not installed or not in your PATH. Please install Python 3.11+ and try again." >&2
    exit 1
fi

if ! python3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)"; then
    FOUND_PY="$(python3 -c 'import sys; print("{0}.{1}".format(sys.version_info.major, sys.version_info.minor))' 2>/dev/null || echo 'unknown')"
    echo "Error: Python 3.11+ is required by requirements.txt (found Python ${FOUND_PY}). Please install Python 3.11+ and try again." >&2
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

if ! python3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)"; then
    FOUND_VENV_PY="$(python3 -c 'import sys; print("{0}.{1}".format(sys.version_info.major, sys.version_info.minor))' 2>/dev/null || echo 'unknown')"
    echo "Error: Virtual environment ./venv uses Python ${FOUND_VENV_PY}, but Python 3.11+ is required. Remove ./venv and re-run." >&2
    exit 1
fi

# Install pinned dependencies (--upgrade-deps upgrades pip and eagerly refreshes transitive deps while honoring exact pins)
if [ "$UPGRADE_DEPS" -eq 1 ]; then
    echo "Upgrading pip and eagerly refreshing transitive dependencies from requirements.txt (--upgrade-deps; exact pins in requirements.txt remain fixed)..."
    python3 -m pip install --upgrade pip --quiet
    python3 -m pip install --upgrade --upgrade-strategy eager -r requirements.txt --quiet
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

# Snapshot version.json so it is restored if PyInstaller fails or is interrupted
VERSION_BACKUP=""
HAD_VERSION_FILE=0
VERSION_MUTATED=0
BUILD_SUCCEEDED=0
if [ -f "version.json" ]; then
    HAD_VERSION_FILE=1
    VERSION_BACKUP="$(mktemp)"
    cp "version.json" "$VERSION_BACKUP"
fi

restore_version_on_error() {
    if [ "$VERSION_MUTATED" -eq 1 ] && [ "$BUILD_SUCCEEDED" -ne 1 ]; then
        echo "Build did not complete; restoring previous version.json..." >&2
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
trap 'exit 130' INT
trap 'exit 143' TERM

echo "Updating build version..."
VERSION_MUTATED=1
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
    v["build_number"] = int(v.get("build_number") or 0) + 1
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
if [ "$OS_NAME" = "Darwin" ]; then
    # PyInstaller 6.x deprecates --onefile + --windowed on macOS (will error in v7.0)
    PYINSTALLER_ARGS=("--noconfirm" "--onedir" "--windowed" "--noupx")
else
    PYINSTALLER_ARGS=("--noconfirm" "--onefile" "--windowed" "--noupx")
fi

PYINSTALLER_ARGS+=(
    "--exclude-module" "PIL"
    "--exclude-module" "numpy"
    "--exclude-module" "onnxruntime"
    "--exclude-module" "pymupdf_layout"
    "--exclude-module" "pymupdf4llm"
)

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

if [ "$OS_NAME" = "Darwin" ]; then
    if [ ! -d "dist/Minimal_PDF_Editor.app" ]; then
        echo "Error: Build finished but dist/Minimal_PDF_Editor.app was not produced." >&2
        exit 1
    fi
else
    if [ ! -f "dist/Minimal_PDF_Editor" ]; then
        echo "Error: Build finished but dist/Minimal_PDF_Editor was not produced." >&2
        exit 1
    fi
fi

BUILD_SUCCEEDED=1
echo "Build complete! You can find the output in the 'dist' folder."
