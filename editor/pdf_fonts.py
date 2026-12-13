import logging
import os
import sys

import pymupdf as fitz

from editor.pdf_normalize import (
    _PDF_NUM_RE,
    _REFRESH_AP_ANNOT_TYPES,
    _apply_post_remove_rotation_fixups,
    _capture_page_annot_states,
    _format_pdf_float_array,
    _format_pdf_num,
    _get_widget_mk_rotation,
    _normalize_page_for_export,
    _parse_pdf_float_array,
    _promote_inline_page_annots,
    _resolve_pdf_array_str,
    _set_widget_mk_rotation,
    _split_pdf_array_elements,
    _transform_page_annots_after_normalize,
    _transform_pdf_inklist,
    _transform_pdf_point,
    _transform_pdf_point_pairs,
    _transform_pdf_rect_vals,
)

logger = logging.getLogger(__name__)

_FONT_OBJ_CACHE = {}


def _get_system_font_dirs():
    if sys.platform == "win32":
        win_dir = os.environ.get("WINDIR") or r"C:\Windows"
        dirs = [os.path.join(win_dir, "Fonts")]
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            dirs.append(os.path.join(local_app, "Microsoft", "Windows", "Fonts"))
        return [d for d in dirs if os.path.isdir(d)]
    if sys.platform == "darwin":
        dirs = [
            "/System/Library/Fonts",
            "/System/Library/Fonts/Supplemental",
            "/Library/Fonts",
            os.path.expanduser("~/Library/Fonts"),
        ]
        return [d for d in dirs if os.path.isdir(d)]
    dirs = [
        "/usr/share/fonts",
        "/usr/local/share/fonts",
        os.path.expanduser("~/.local/share/fonts"),
        os.path.expanduser("~/.fonts"),
    ]
    return [d for d in dirs if os.path.isdir(d)]


def _find_font_file(candidates):
    font_dirs = _get_system_font_dirs()
    for name in candidates:
        for base_dir in font_dirs:
            direct = os.path.join(base_dir, name)
            if os.path.isfile(direct):
                return direct
    if sys.platform != "win32":
        wanted = {c.lower() for c in candidates}
        found = {}
        for base_dir in font_dirs:
            for root, _sub, files in os.walk(base_dir):
                for fn in files:
                    low = fn.lower()
                    if low in wanted and low not in found:
                        found[low] = os.path.join(root, fn)
                        if len(found) == len(wanted):
                            break
                if len(found) == len(wanted):
                    break
            if len(found) == len(wanted):
                break
        for name in candidates:
            hit = found.get(name.lower())
            if hit:
                return hit
    return None


def _load_cached_fitz_font(key, *, fontfile=None, builtin_name=None):
    if key in _FONT_OBJ_CACHE:
        return _FONT_OBJ_CACHE[key]
    font_obj = None
    try:
        if fontfile and os.path.isfile(fontfile):
            font_obj = fitz.Font(fontfile=fontfile)
        elif builtin_name:
            font_obj = fitz.Font(builtin_name)
    except Exception as e:
        logger.debug(f"Could not load font {key}: {e}")
        font_obj = None
    _FONT_OBJ_CACHE[key] = font_obj
    return font_obj


def _resolve_unicode_font_chain(font_family, bold=False, italic=False):
    """Return an ordered list of fitz.Font objects (primary TTF + symbol/CJK/base fallbacks)."""
    cache_key = ("chain", (font_family or "").lower(), bool(bold), bool(italic))
    if cache_key in _FONT_OBJ_CACHE:
        return _FONT_OBJ_CACHE[cache_key]

    fam = (font_family or "Courier New").strip().lower()
    style_idx = (1 if bold else 0) + (2 if italic else 0)  # 0=reg, 1=bold, 2=italic, 3=bolditalic

    win_map = {
        "courier new": ("cour.ttf", "courbd.ttf", "couri.ttf", "courbi.ttf"),
        "consolas": ("consola.ttf", "consolab.ttf", "consolai.ttf", "consolaz.ttf"),
        "arial": ("arial.ttf", "arialbd.ttf", "ariali.ttf", "arialbi.ttf"),
        "helvetica": ("arial.ttf", "arialbd.ttf", "ariali.ttf", "arialbi.ttf"),
        "segoe ui": ("segoeui.ttf", "segoeuib.ttf", "segoeuii.ttf", "segoeuiz.ttf"),
        "times new roman": ("times.ttf", "timesbd.ttf", "timesi.ttf", "timesbi.ttf"),
        "georgia": ("georgia.ttf", "georgiab.ttf", "georgiai.ttf", "georgiaz.ttf"),
        "verdana": ("verdana.ttf", "verdanab.ttf", "verdanai.ttf", "verdanaz.ttf"),
    }
    linux_mono = ("LiberationMono-Regular.ttf", "LiberationMono-Bold.ttf", "LiberationMono-Italic.ttf", "LiberationMono-BoldItalic.ttf")
    linux_dejavu_mono = ("DejaVuSansMono.ttf", "DejaVuSansMono-Bold.ttf", "DejaVuSansMono-Oblique.ttf", "DejaVuSansMono-BoldOblique.ttf")
    linux_sans = ("LiberationSans-Regular.ttf", "LiberationSans-Bold.ttf", "LiberationSans-Italic.ttf", "LiberationSans-BoldItalic.ttf")
    linux_dejavu_sans = ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf", "DejaVuSans-Oblique.ttf", "DejaVuSans-BoldOblique.ttf")
    linux_serif = ("LiberationSerif-Regular.ttf", "LiberationSerif-Bold.ttf", "LiberationSerif-Italic.ttf", "LiberationSerif-BoldItalic.ttf")
    linux_dejavu_serif = ("DejaVuSerif.ttf", "DejaVuSerif-Bold.ttf", "DejaVuSerif-Italic.ttf", "DejaVuSerif-BoldItalic.ttf")

    candidates = []
    if fam in win_map:
        candidates.append(win_map[fam][style_idx])
        candidates.append(win_map[fam][0])
    if any(m in fam for m in ("courier", "consolas", "monaco", "mono", "code")):
        candidates.extend([
            win_map["courier new"][style_idx], win_map["consolas"][style_idx],
            linux_mono[style_idx], linux_dejavu_mono[style_idx],
            "Courier New.ttf", "Menlo.ttc", "Monaco.ttf",
        ])
        base_builtin = ("cour", "cobo", "coit", "cobi")[style_idx]
    elif any(s in fam for s in ("times", "georgia", "serif")):
        candidates.extend([
            win_map["times new roman"][style_idx], win_map["georgia"][style_idx],
            linux_serif[style_idx], linux_dejavu_serif[style_idx],
            "Times New Roman.ttf", "Georgia.ttf",
        ])
        base_builtin = ("tiro", "tibo", "tiit", "tibi")[style_idx]
    else:
        candidates.extend([
            win_map["arial"][style_idx], win_map["segoe ui"][style_idx],
            linux_sans[style_idx], linux_dejavu_sans[style_idx],
            "Arial.ttf", "Helvetica.ttc",
        ])
        base_builtin = ("helv", "hebo", "heit", "hebi")[style_idx]

    chain = []
    seen_paths = set()

    primary_path = _find_font_file(candidates)
    if primary_path:
        f_primary = _load_cached_fitz_font(("file", primary_path), fontfile=primary_path)
        if f_primary is not None:
            chain.append(f_primary)
            seen_paths.add(primary_path)

    # Broad Unicode fallbacks (Latin-Extended, Cyrillic, Greek, Symbols, Dingbats, CJK)
    fallback_sets = [
        ["arial.ttf", "segoeui.ttf", "DejaVuSans.ttf", "LiberationSans-Regular.ttf", "NotoSans-Regular.ttf"],
        ["seguisym.ttf", "DejaVuSans.ttf", "NotoSansSymbols2-Regular.ttf", "Apple Symbols.ttf"],
        ["arialuni.ttf"],
    ]
    for fb_list in fallback_sets:
        fb_path = _find_font_file(fb_list)
        if fb_path and fb_path not in seen_paths:
            f_fb = _load_cached_fitz_font(("file", fb_path), fontfile=fb_path)
            if f_fb is not None:
                chain.append(f_fb)
                seen_paths.add(fb_path)

    f_cjk = _load_cached_fitz_font(("builtin", "cjk"), builtin_name="cjk")
    if f_cjk is not None:
        chain.append(f_cjk)

    f_base = _load_cached_fitz_font(("builtin", base_builtin), builtin_name=base_builtin)
    if f_base is not None:
        chain.append(f_base)

    _FONT_OBJ_CACHE[cache_key] = chain
    return chain


def _pick_font_for_char(ch, font_chain):
    cp = ord(ch)
    for font_obj in font_chain:
        try:
            if font_obj.has_glyph(cp):
                return font_obj
        except Exception:
            continue
    return font_chain[0]


def _measure_unicode_text_length(text, font_chain, fontsize):
    if not text or not font_chain:
        return 0.0
    total = 0.0
    run_font = None
    run_chars = []
    for ch in text:
        f = _pick_font_for_char(ch, font_chain)
        if f is run_font:
            run_chars.append(ch)
        else:
            if run_chars and run_font is not None:
                total += run_font.text_length("".join(run_chars), fontsize=fontsize)
            run_font = f
            run_chars = [ch]
    if run_chars and run_font is not None:
        total += run_font.text_length("".join(run_chars), fontsize=fontsize)
    return total


def _ensure_page_font(page, font_obj, page_font_cache):
    """Register a fitz.Font once on a page and return its PDF fontname for page.insert_text."""
    key = (page.number, id(font_obj))
    if key in page_font_cache:
        return page_font_cache[key]
    buf = getattr(font_obj, "buffer", None)
    if buf:
        used_key = ("_used_names", page.number)
        used_names = page_font_cache.get(used_key)
        if used_names is None:
            try:
                used_names = {str(f[4]).lstrip("/") for f in page.get_fonts() if len(f) > 4 and f[4]}
            except Exception:
                used_names = set()
            page_font_cache[used_key] = used_names
        idx = len(used_names)
        reg_name = f"MPEF{idx}"
        while reg_name in used_names:
            idx += 1
            reg_name = f"MPEF{idx}"
        used_names.add(reg_name)
        page.insert_font(fontname=reg_name, fontbuffer=buf)
    else:
        reg_name = getattr(font_obj, "name", None) or "helv"
    page_font_cache[key] = reg_name
    return reg_name


def _write_unicode_line(
    page, x, y, line_text, font_chain, fontsize, color, *, morph=None, char_advances=None, page_font_cache=None
):
    """Write a line of arbitrary Unicode text to a PDF page using embedded TrueType/fallback fonts.

    Uses page.insert_font() + page.insert_text() so CropBox origins and morph transforms are respected natively.
    """
    if not line_text or not font_chain:
        return
    if page_font_cache is None:
        page_font_cache = {}
    if char_advances is not None:
        cur_x = x
        for ch, adv in zip(line_text, char_advances):
            f = _pick_font_for_char(ch, font_chain)
            fname = _ensure_page_font(page, f, page_font_cache)
            try:
                page.insert_text(
                    fitz.Point(cur_x, y),
                    ch,
                    fontsize=fontsize,
                    color=color,
                    fontname=fname,
                    morph=morph,
                )
            except Exception:
                pass
            cur_x += adv
    else:
        cur_x = x
        run_font = None
        run_chars = []
        for ch in line_text:
            f = _pick_font_for_char(ch, font_chain)
            if f is run_font:
                run_chars.append(ch)
            else:
                if run_chars and run_font is not None:
                    seg = "".join(run_chars)
                    fname = _ensure_page_font(page, run_font, page_font_cache)
                    try:
                        page.insert_text(
                            fitz.Point(cur_x, y),
                            seg,
                            fontsize=fontsize,
                            color=color,
                            fontname=fname,
                            morph=morph,
                        )
                    except Exception:
                        pass
                    cur_x += run_font.text_length(seg, fontsize=fontsize)
                run_font = f
                run_chars = [ch]
        if run_chars and run_font is not None:
            seg = "".join(run_chars)
            fname = _ensure_page_font(page, run_font, page_font_cache)
            try:
                page.insert_text(
                    fitz.Point(cur_x, y),
                    seg,
                    fontsize=fontsize,
                    color=color,
                    fontname=fname,
                    morph=morph,
                )
            except Exception:
                pass


def detect_pdf_encryption_method(pdf_doc) -> int:
    """Detect the PyMuPDF PDF_ENCRYPT_* algorithm constant from an authenticated document's metadata."""
    meta = getattr(pdf_doc, "metadata", None) or {}
    enc = str(meta.get("encryption") or "").upper()
    if "AES" in enc and "256" in enc:
        return fitz.PDF_ENCRYPT_AES_256
    if "AES" in enc and "128" in enc:
        return fitz.PDF_ENCRYPT_AES_128
    if "RC4" in enc and "128" in enc:
        return fitz.PDF_ENCRYPT_RC4_128
    if "RC4" in enc and "40" in enc:
        return fitz.PDF_ENCRYPT_RC4_40
    return fitz.PDF_ENCRYPT_AES_256

