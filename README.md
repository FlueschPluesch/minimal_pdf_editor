# Minimal PDF Editor

A fully standalone, cross-platform PDF Editor application written in Python and PyQt6. This powerful tool allows you to deeply modify existing PDF documents, freely draw and add graphics, and manage pages directly on your device.

## Features

- **Edit existing content:** Select, modify, move, scale, and rotate existing text, images, and vector graphics extracted straight from the source PDF.
- **Typography & Font Selection:** Choose from popular Monospace fonts (Courier New [default], Consolas, Monaco, Liberation Mono, Fira Code) and Standard fonts (Arial, Helvetica, Segoe UI, Times New Roman, Georgia, Verdana) with live visual typography previews directly in the dropdown menu.
- **Rich Text Formatting (Bold, Italic, Underline):** Apply **Bold** (**B**), *Italic* (*I*), and <u>Underline</u> (<u>U</u>) styles to new or selected text elements with instant visual feedback and 1:1 native PDF export.
- **Element Duplication (Copy):** Instantly clone any focused item (text, shapes, highlights, images, signatures, freehand drawings) right at your mouse cursor position using the `📋` (Copy) button in the floating context menu.
- **Draw primitives & brush:** Add and configure straight lines, rectangles, circles, and triangles with customized border widths (Line Width) and background colors (Fill: ON/OFF), or paint using a customizable vector brush.
- **Add custom text and checkmarks:** Insert multiline text with letter spacing controls (0.5 steps), as well as scalable "check" (✅) or "cross" (❌) markings.
- **Media and Signatures:** Import local images (`.png`, `.jpg`, etc.) or define a persistent personal signature image (saved to user AppData) to quickly sign multiple documents.
- **Page Management:** Insert a blank page, delete an unwanted page, or import an entire secondary PDF document exactly where you need it.
- **Highlight and Comment:** Mark important text with semi-transparent highlights and attach detailed side-comments. Comments are automatically linked to their highlights and stay synchronized during edits.
- **In-PDF Text Search:** Fast full-text search across all PDF pages and editable text items. Features match counters ("X / Y"), previous/next navigation buttons (◀ / ▶), keyboard shortcuts (`Ctrl+F`, `F3`, `Shift+F3`, `Enter`, `Shift+Enter`), automatic viewport centering on the active match, and distinct color highlights (active orange vs. general yellow).
- **Undo / Redo:** Full session history tracking for all actions. Revert or re-apply changes (moving, scaling, coloring, adding/deleting) with ease (up to 254 steps).
- **True Vector Saves:** All modified elements and freehand drawings are written directly into the PDF backend as true vector drawings or native text objects using PyMuPDF – keeping your documents crisp and lightweight.
- **Lossless Edits:** The application safely embeds your session state inside the PDF file itself. Whenever you re-open a modified PDF in the editor, all your added and edited elements remain fully selectable and interactive.
- **Check for Updates & Graphical Windows Auto-Updater:** Check directly from the Settings menu (`⚙️ → Check for Updates`) for newer GitHub releases, view current vs. latest release details and release notes, open GitHub in your browser, or (on Windows) update directly with a live 4-step graphical progress window that closes the app, downloads and verifies the new `.exe`, replaces it safely with automatic rollback protection, and restarts with your previous PDF content and complete editing state restored.
- **Crisp Zoom- & DPI-Aware Rendering:** Native PyMuPDF rendering matched to your current zoom level and display DPI scaling keeps text and vector content sharp on Windows 10/11 High-DPI displays.

## Project Structure & Architecture Guidelines

The codebase is modularized by responsibility, with a standing project goal that **no Python source or test file exceeds 1000 lines** (automatically checked in CI via `tests/test_architecture.py`):

- `main.py`: Thin application entry point, Windows bundled DLL bootstrap, CLI startup orchestration, and backward-compatible public facade.
- `editor/`: Core PDF editor package split into focused modules (`constants.py`, `runtime.py`, `pdf_fonts.py`, `text_highlight_items.py`, `pixmap_items.py`, `widgets.py`, `ui_setup.py`, `selection_mixin.py`, `tools_mixin.py`, `document_mixin.py`, `state_history_mixin.py`, `export_print_mixin.py`, `search_mixin.py`, `window.py`).
- `updater/`: Self-updater package split into focused modules (`constants.py`, `github_client.py`, `process_utils.py`, `download_replace.py`, `session_store.py`, `check_dialog.py`, `launcher.py`, `auto_update_worker.py`, `auto_update_window.py`).
- `tests/`: Automated unit, UI, security, and architecture test suite (`test_editor.py`, `test_updater_*.py`, `test_architecture.py`).

When contributing new features or tests, keep modules cohesive and well below the 1000-line ceiling by extracting dedicated submodules whenever a module grows too large.

## Requirements

The app runs on Python 3.11+ and uses pinned dependencies in `requirements.txt`:
- `PyQt6` (for the graphical user interface)
- `PyMuPDF` (for the deep PDF backend manipulation)
- `Pillow` (for multi-resolution icon conversion during builds)
- `pyinstaller` (only needed if you wish to compile standalone executables)

Release metadata (`version`, `build_number`, `year`) is tracked in `version.json` as the single source of truth.

## Building from Source

We provide automated build scripts for Windows, macOS, and Linux that create an isolated virtual environment, install the pinned dependencies from `requirements.txt`, and package the application into a single executable file.

### Windows
1. Open PowerShell.
2. Run the build script:
   ```powershell
   .\build.ps1
   ```
   Optional flags:
   - `-Force`: forcefully close any running `Minimal_PDF_Editor` instance before building.
   - `-UpgradeDeps`: upgrade `pip` and eagerly refresh transitive dependencies (`--upgrade-strategy eager`) while keeping exact pins in `requirements.txt` fixed (bump direct versions in `requirements.txt` explicitly).
3. You will find your standalone `Minimal_PDF_Editor.exe` in the newly created `dist/` directory.

### macOS / Linux
1. Open your Terminal.
2. Make the script executable:
   ```bash
   chmod +x build.sh
   ```
3. Run the script (optionally pass `--upgrade-deps` to upgrade `pip` and eagerly refresh transitive dependencies via `--upgrade-strategy eager` while keeping exact pins in `requirements.txt` fixed):
   ```bash
   ./build.sh
   ```
4. You will find your `Minimal_PDF_Editor` executable (or `.app` bundle on macOS) in the `dist/` directory.

## License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.
