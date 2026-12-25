# Minimal PDF Editor

A fully standalone, cross-platform PDF Editor application written in Python and PyQt6. This powerful tool allows you to deeply modify existing PDF documents, freely draw and add graphics, and manage pages directly on your device.

## Features

- **Clean Final PDF Export & Font Subsetting:** Export share-ready flat PDFs (`📤 Export`, `Ctrl+Shift+E`) without hidden project attachments (`original.pdf` / `state.json`), with automatic TrueType font subsetting, optional metadata scrubbing, optional interactive form flattening, and optional native image compression — while regular **Save** (`Ctrl+S`) remains lossless and re-editable.
- **True Redaction (`⬛ Redact`):** Permanently black out and destroy sensitive text, image pixels, and vector graphics on export via PyMuPDF `apply_redactions`, with automatic leak-prevention warnings when saving editable copies.
- **Unsaved Changes Protection, Auto-Save & Crash-Recovery:** Dynamic `*Filename.pdf` window title, save/discard confirmation on close or document switch, safe first-time `Ctrl+S` (protects the original file via smart filenames), direct quick-save afterwards, explicit `Ctrl+Shift+S` (Save As), plus lightweight 60-second background Auto-Save with crash-recovery prompt on startup (AES-256 encrypted for password-protected PDFs, leaving zero plaintext on disk).
- **Drag & Drop, Welcome Screen, New Blank PDF & Recent Files:** Drop single or multiple PDFs to open or merge, drop images directly onto pages (or turn images into a new PDF), create blank A4 PDFs (`Ctrl+N`), and reopen Recent Files from the start screen or Settings menu.
- **Interactive PDF Forms (AcroForms):** Automatically detects and highlights fillable form fields (Text, Checkbox, Dropdown, Listbox, Radio) for direct click-to-fill editing with Undo/Redo and optional flattening on export.
- **Base-PDF Text Copy, Clickable Links & Foreign Notes:** Select and copy text straight from the underlying PDF (`🔤 Select` + `Ctrl+C`), follow internal page jumps and safe external hyperlinks (`http`/`https`/`mailto`), and view existing PDF sticky-note comments.
- **Integrated Signature Pad & Library (`✍️ Sig Pad`):** Draw smooth freehand signatures, type script signatures, or import scanned images with pure-Qt automatic white-background removal, and manage multiple named signatures/initials.
- **Full Page Management, Crop/A4 & 3-Tab Sidebar (`📑 Pages`):** Collapsible left panel with **Page Thumbnails** (drag-and-drop reordering, `⟲`/`⟳` 90°/180° rotation with drift-free annotation rotation, duplicate, extract/split ranges like `1-3, 5`, add/insert/delete, Go to Page `Ctrl+G`), **Bookmarks (TOC)** with click-to-jump and add/delete, a **Notes & Comments** overview, plus **Crop Page Margins / Reset Crop / Normalize to A4** (`📄 Document ▾ → ✂️ Crop / Normalize to A4...`).
- **Edit Existing Content:** Select, modify, move, scale, and rotate existing text, images, and vector graphics extracted straight from the source PDF (`✏️ Edit PDF`).
- **Typography, Sizing, Alignment & Whiteout Box:** Choose from Monospace and Standard fonts with live previews, set exact font sizes (`6–144 pt`), letter spacing (`0.5` steps), **Bold** / *Italic* / <u>Underline</u>, text alignment (`Left` / `Center` / `Right`), and solid white background boxes (`⬜ BG` whiteout) with 1:1 native PDF export.
- **Shapes, Vector Arrow, Stamps & Brush:** Draw lines, vector arrows (`➡️`), rectangles, circles, triangles (with Fill ON/OFF & Line Width), check/cross marks (`✅`/`❌`), freehand brush strokes, and 1-click Date / Status Stamps (`📅 Stamp`: today's date, `APPROVED`, `PAID`, `CONFIDENTIAL`, `DRAFT`, `REVIEWED`, or custom).
- **Ergonomic Tool UX, Marquee Multi-Select & Clipboard:** Active tool indicators, optional Sticky Tool mode (`📌 Pin`), live color swatch, drag-box **Marquee Selection** (`RubberBandDrag`) & `Ctrl+A` Select All with a dedicated Multi-Select floating toolbar (Bulk Color, Bulk Duplicate, Align Left / Center / Top, Send All to Back, Delete All), `Bring to Front` & `Send to Back` (`⬇️`), `📋` duplication (`Ctrl+D`), `Ctrl+V` clipboard paste for screenshots/images and text, `Fit Width` / `Fit Page` + Zoom `%`, and smooth Hand-Panning (`Space`+Drag or Middle-Click Drag).
- **Security, Embedded Attachments, Watermarks, Page Numbers, Metadata & Image Export (`📄 Document ▾`):** AES-256 PDF Password & Permissions Manager, **Embedded Attachments Manager** (`📎 Embedded Attachments...` to inspect, extract, attach, or delete files such as ZUGFeRD / Factur-X XML invoices), batch diagonal/horizontal Unicode watermarks & formatted page numbers, Document Properties / Metadata Editor, Print Preview (`Ctrl+Shift+P`) & High-DPI Direct Print (`Ctrl+P`), and Page-to-Image export (`PNG` / `JPEG` at 150–300 DPI).
- **Reading Mode (`F11`) & Dark Page View (`👁️ View ▾`):** Distraction-free fullscreen Reading Mode (`F11` / `ESC`) and display-only Dark Page Mode for comfortable night reading without affecting exports or prints, plus a quick **Keyboard Shortcuts Reference (`F1`)** in `⚙️ Settings`.
- **In-PDF Text Search & Undo / Redo:** Fast full-text search (`Ctrl+F`, `F3`, `Shift+F3`) across base PDF pages and editable text blocks, plus 254-step Undo/Redo history (`Ctrl+Z` / `Ctrl+Y`).
- **Auto-Update Check & Graphical Windows Self-Updater:** Optional once-daily startup check that automatically prompts **once per new GitHub release** (never nagging again for the same version, while keeping a subtle `⚙️•` badge) plus `⚙️ → Check for Updates` and a 4-step graphical Windows updater with SHA-256/PE verification, rollback protection, and full session restore.

## Project Structure & Architecture Guidelines

The codebase is modularized by responsibility, with a standing project goal that **no Python source or test file exceeds 1000 lines** (automatically checked in CI via `tests/test_architecture.py`):

- `main.py`: Thin application entry point, Windows bundled DLL bootstrap, CLI startup orchestration, and backward-compatible public facade.
- `editor/`: Core PDF editor package split into focused modules (`constants.py`, `runtime.py`, `autosave.py`, `pdf_fonts.py`, `pdf_normalize.py`, `export_helpers.py`, `text_highlight_items.py`, `pixmap_items.py`, `redaction_item.py`, `widgets.py`, `welcome_widget.py`, `pages_sidebar.py`, `export_dialog.py`, `security_dialog.py`, `signature_pad.py`, `watermark_dialog.py`, `metadata_dialog.py`, `attachments_dialog.py`, `crop_dialog.py`, `image_export_dialog.py`, `ui_setup.py`, `selection_mixin.py`, `tools_mixin.py`, `document_mixin.py`, `page_ops_mixin.py`, `forms_mixin.py`, `viewer_mixin.py`, `view_modes_mixin.py`, `state_history_mixin.py`, `export_print_mixin.py`, `search_mixin.py`, `window.py`).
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
