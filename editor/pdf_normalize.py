import logging
import math
import re

import pymupdf as fitz

logger = logging.getLogger(__name__)

_PDF_NUM_RE = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
_PDF_XREF_RE = re.compile(r"(\d+)\s+(\d+)\s+R")
_PDF_WS = set(" \t\r\n\x0c\x00")
_PDF_DELIMS = set("[]<>()/%")

_REFRESH_AP_ANNOT_TYPES = {
    fitz.PDF_ANNOT_HIGHLIGHT,
    fitz.PDF_ANNOT_UNDERLINE,
    fitz.PDF_ANNOT_SQUIGGLY,
    fitz.PDF_ANNOT_STRIKE_OUT,
    fitz.PDF_ANNOT_LINE,
    fitz.PDF_ANNOT_POLY_LINE,
    fitz.PDF_ANNOT_POLYGON,
    fitz.PDF_ANNOT_SQUARE,
    fitz.PDF_ANNOT_CIRCLE,
    fitz.PDF_ANNOT_TEXT,
    fitz.PDF_ANNOT_INK,
}

_NON_REGENERABLE_WIDGET_TYPES = {
    fitz.PDF_WIDGET_TYPE_RADIOBUTTON,
    fitz.PDF_WIDGET_TYPE_SIGNATURE,
    fitz.PDF_WIDGET_TYPE_BUTTON,
}


def _format_pdf_num(val: float) -> str:
    """Format a float as a strict ISO 32000-1 §7.3.3 decimal PDF number (never scientific notation)."""
    v = float(val)
    if not math.isfinite(v) or abs(v) < 1e-9:
        return "0"
    s = f"{v:.6f}".rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


def _parse_pdf_float_array(raw_val: str):
    return [float(m) for m in _PDF_NUM_RE.findall(raw_val or "")]


def _format_pdf_float_array(nums) -> str:
    return "[ " + " ".join(_format_pdf_num(v) for v in nums) + " ]"


def _transform_pdf_point(x: float, y: float, mat_vals):
    a, b, c, d, e, f = mat_vals
    return (a * x + c * y + e, b * x + d * y + f)


def _transform_pdf_rect_vals(vals, mat_vals):
    if len(vals) < 4:
        return vals
    x0, y0, x1, y1 = vals[0], vals[1], vals[2], vals[3]
    corners = [
        _transform_pdf_point(x0, y0, mat_vals),
        _transform_pdf_point(x0, y1, mat_vals),
        _transform_pdf_point(x1, y0, mat_vals),
        _transform_pdf_point(x1, y1, mat_vals),
    ]
    xs = [pt[0] for pt in corners]
    ys = [pt[1] for pt in corners]
    return [min(xs), min(ys), max(xs), max(ys)]


def _transform_pdf_point_pairs(vals, mat_vals):
    out = []
    for i in range(0, len(vals) - 1, 2):
        nx, ny = _transform_pdf_point(vals[i], vals[i + 1], mat_vals)
        out.append(nx)
        out.append(ny)
    return out


def _skip_pdf_ws_and_comments(s: str, i: int) -> int:
    n = len(s)
    while i < n:
        if s[i] in _PDF_WS:
            i += 1
        elif s[i] == "%":
            while i < n and s[i] not in "\r\n":
                i += 1
        else:
            break
    return i


def _skip_pdf_literal_str(s: str, i: int) -> int:
    n = len(s)
    depth = 1
    i += 1
    while i < n and depth > 0:
        if s[i] == "\\":
            i += 2
            continue
        if s[i] == "(":
            depth += 1
        elif s[i] == ")":
            depth -= 1
        i += 1
    return min(i, n)


def _skip_pdf_hex_str(s: str, i: int) -> int:
    n = len(s)
    i += 1
    while i < n and s[i] != ">":
        i += 1
    return i + 1 if i < n else n


def _scan_pdf_token(s: str, i: int):
    """Scan one complete PDF object token starting at i; return (token_str, next_index)."""
    n = len(s)
    i = _skip_pdf_ws_and_comments(s, i)
    if i >= n:
        return "", i
    start = i
    if s[i : i + 2] == "<<":
        depth = 1
        i += 2
        while i < n and depth > 0:
            ch = s[i]
            if ch == "%":
                i = _skip_pdf_ws_and_comments(s, i)
            elif ch == "(":
                i = _skip_pdf_literal_str(s, i)
            elif s[i : i + 2] == "<<":
                depth += 1
                i += 2
            elif s[i : i + 2] == ">>":
                depth -= 1
                i += 2
            elif ch == "<":
                i = _skip_pdf_hex_str(s, i)
            else:
                i += 1
        return s[start:i], i
    if s[i] == "[":
        depth = 1
        i += 1
        while i < n and depth > 0:
            ch = s[i]
            if ch == "%":
                i = _skip_pdf_ws_and_comments(s, i)
            elif ch == "(":
                i = _skip_pdf_literal_str(s, i)
            elif ch == "[":
                depth += 1
                i += 1
            elif ch == "]":
                depth -= 1
                i += 1
            elif ch == "<":
                i = i + 2 if s[i : i + 2] == "<<" else _skip_pdf_hex_str(s, i)
            else:
                i += 1
        return s[start:i], i
    if s[i] == "(":
        i = _skip_pdf_literal_str(s, i)
        return s[start:i], i
    if s[i] == "<":
        i = _skip_pdf_hex_str(s, i)
        return s[start:i], i
    if s[i] == "/":
        i += 1
        while i < n and s[i] not in _PDF_WS and s[i] not in _PDF_DELIMS:
            i += 1
        return s[start:i], i
    m = re.match(r"(\d+)\s+(\d+)\s+R(?=$|[\s\x00\[\]<>()/%])", s[i:])
    if m:
        return m.group(0), i + m.end()
    while i < n and s[i] not in _PDF_WS and s[i] not in _PDF_DELIMS:
        i += 1
    if i == start:
        i += 1
    return s[start:i], i


def _parse_pdf_dict_top_level(dict_str: str):
    """Parse top-level (/RawName, raw_value) pairs from a PDF <<...>> dict string, preserving escaped names."""
    s = dict_str or ""
    n = len(s)
    pos = _skip_pdf_ws_and_comments(s, 0)
    if s[pos : pos + 2] != "<<":
        return []
    pos += 2
    pairs = []
    while pos < n:
        pos = _skip_pdf_ws_and_comments(s, pos)
        if pos >= n or s[pos : pos + 2] == ">>":
            break
        if s[pos] != "/":
            _, pos = _scan_pdf_token(s, pos)
            continue
        key_tok, pos = _scan_pdf_token(s, pos)
        pos = _skip_pdf_ws_and_comments(s, pos)
        if pos >= n or s[pos : pos + 2] == ">>":
            break
        val_tok, pos = _scan_pdf_token(s, pos)
        pairs.append((key_tok, val_tok))
    return pairs


def _split_pdf_array_elements(arr_str: str):
    """Tokenize top-level entries of a PDF array string, preserving balanced inline <<...>> dicts."""
    s = (arr_str or "").strip()
    if s.startswith("[") and s.endswith("]"):
        s = s[1:-1]
    n = len(s)
    i = 0
    elems = []
    while i < n:
        i = _skip_pdf_ws_and_comments(s, i)
        if i >= n:
            break
        tok, i = _scan_pdf_token(s, i)
        if tok.startswith("<<"):
            elems.append(("dict", tok))
        elif _PDF_XREF_RE.fullmatch(tok):
            elems.append(("ref", tok))
        else:
            elems.append(("other", tok))
    return elems


def _promote_inline_page_annots(page) -> bool:
    """Promote any direct (inline) <<...>> dictionaries in /Annots into indirect PDF objects (ISO 32000-1 §12.5.1)."""
    doc = getattr(page, "parent", None)
    if doc is None:
        return False
    try:
        axrefs = page.annot_xrefs()
    except Exception:
        return False
    if not any(entry[0] == 0 for entry in axrefs):
        return False
    try:
        ktype, kval = doc.xref_get_key(page.xref, "Annots")
        target_xref = None
        if ktype == "xref":
            target_xref = int(str(kval).split()[0])
            raw_arr = doc.xref_object(target_xref, compressed=False)
        elif ktype == "array":
            raw_arr = kval
        else:
            return False
        elems = _split_pdf_array_elements(raw_arr)
        promoted = False
        new_tokens = []
        for kind, tok in elems:
            if kind == "dict":
                nx = doc.get_new_xref()
                doc.update_object(nx, tok)
                new_tokens.append(f"{nx} 0 R")
                promoted = True
            else:
                new_tokens.append(tok)
        if not promoted:
            return False
        new_arr = "[ " + " ".join(new_tokens) + " ]"
        if target_xref is not None:
            # Allocate a fresh indirect array xref instead of mutating target_xref in place so
            # the live page's cached inline annot objects stay intact until doc.reload_page(page).
            new_arr_xref = doc.get_new_xref()
            doc.update_object(new_arr_xref, new_arr)
            doc.xref_set_key(page.xref, "Annots", f"{new_arr_xref} 0 R")
        else:
            doc.xref_set_key(page.xref, "Annots", new_arr)
        if hasattr(fitz, "JM_refresh_links"):
            try:
                fitz.JM_refresh_links(page._pdf_page())
            except Exception:
                pass
        return True
    except Exception as e:
        logger.debug(f"Could not promote inline /Annots on page {page.number}: {e}")
        return False


def _resolve_pdf_array_str(doc, ktype: str, kval: str):
    """Return a PDF array string from either a direct array value or an indirect xref reference."""
    if ktype == "array":
        return kval
    if ktype == "xref":
        try:
            ref_xref = int(str(kval).split()[0])
            obj = doc.xref_object(ref_xref, compressed=True)
            if obj and obj.lstrip().startswith("["):
                return obj
        except Exception:
            return None
    return None


def _get_widget_mk_rotation(doc, widget_xref: int) -> int:
    """Read widget /MK /R appearance rotation in degrees (0/90/180/270), resolving indirect /MK or /R."""
    if not widget_xref or widget_xref <= 0:
        return 0
    try:
        mk_type, mk_val = doc.xref_get_key(widget_xref, "MK")
        if mk_type == "xref":
            mk_xref = int(str(mk_val).split()[0])
            r_type, r_val = doc.xref_get_key(mk_xref, "R")
        elif mk_type == "dict":
            r_type, r_val = doc.xref_get_key(widget_xref, "MK/R")
        else:
            return 0
        if r_type == "xref":
            ref_xref = int(str(r_val).split()[0])
            r_val = doc.xref_object(ref_xref, compressed=True)
            r_type = "int"
        if r_type in ("int", "float"):
            return int(round(float(str(r_val).strip()))) % 360
    except Exception:
        pass
    return 0


def _set_widget_mk_rotation(doc, widget_xref: int, angle: int) -> None:
    """Set widget /MK /R appearance rotation safely, cloning indirect /MK dicts to avoid shared-dict aliasing."""
    if not widget_xref or widget_xref <= 0:
        return
    norm_angle = int(angle) % 360
    mk_type, mk_val = doc.xref_get_key(widget_xref, "MK")
    if mk_type == "xref":
        mk_xref = int(str(mk_val).split()[0])
        mk_obj = doc.xref_object(mk_xref, compressed=False)
        new_mk_xref = doc.get_new_xref()
        doc.update_object(new_mk_xref, mk_obj)
        doc.xref_set_key(new_mk_xref, "R", str(norm_angle))
        doc.xref_set_key(widget_xref, "MK", f"{new_mk_xref} 0 R")
    else:
        doc.xref_set_key(widget_xref, "MK/R", str(norm_angle))


def _get_annot_flags_int(doc, xref: int) -> int:
    """Read annotation /F bitflags integer from xref, resolving indirect integer refs if needed."""
    try:
        ft, fv = doc.xref_get_key(xref, "F")
        if ft == "xref":
            fv = doc.xref_object(int(str(fv).split()[0]), compressed=True)
            ft = "int"
        if ft == "int":
            return int(str(fv).strip())
    except Exception:
        pass
    return 0


def _subdict_has_ap_stream(doc, raw_sub: str) -> bool:
    for _raw_key, raw_val in _parse_pdf_dict_top_level(raw_sub):
        m = _PDF_XREF_RE.fullmatch(raw_val)
        if m and doc.xref_is_stream(int(m.group(1))):
            return True
    return False


def _widget_has_ap_stream(doc, widget_xref: int) -> bool:
    """Return True if widget_xref has at least one Form XObject stream under /AP (/N, /R, or /D)."""
    if not widget_xref or widget_xref <= 0:
        return False
    try:
        ap_t, ap_v = doc.xref_get_key(widget_xref, "AP")
        if ap_t not in ("dict", "xref"):
            return False
        ap_xref = int(str(ap_v).split()[0]) if ap_t == "xref" else None
        for sub in ("N", "R", "D"):
            st, sv = (
                doc.xref_get_key(ap_xref, sub)
                if ap_xref is not None
                else doc.xref_get_key(widget_xref, f"AP/{sub}")
            )
            if st == "xref":
                sx = int(str(sv).split()[0])
                if doc.xref_is_stream(sx):
                    return True
                if _subdict_has_ap_stream(doc, doc.xref_object(sx, compressed=False)):
                    return True
            elif st == "dict":
                if _subdict_has_ap_stream(doc, sv):
                    return True
    except Exception:
        pass
    return False


def _widget_requires_direct_ap_preserve(doc, widget) -> bool:
    """Return True if a widget must bypass MuPDF widget.update()/remove_rotation() regeneration."""
    if widget.xref <= 0:
        return False
    if widget.field_type in _NON_REGENERABLE_WIDGET_TYPES:
        return True
    if _widget_has_ap_stream(doc, widget.xref):
        return True
    return False


def _page_has_preserved_widgets(doc, page) -> bool:
    """Return True if any widget on page requires non-destructive /AP & state preservation."""
    if doc is None:
        return False
    try:
        for widget in page.widgets():
            if _widget_requires_direct_ap_preserve(doc, widget):
                return True
    except Exception:
        return False
    return False


def _annot_has_ap_subdict_or_rd(doc, annot_xref: int) -> bool:
    """Return True if annot_xref has a state-subdict /AP/N or any Form XObject stream under /AP/R or /AP/D."""
    if doc is None or not annot_xref or annot_xref <= 0:
        return False
    try:
        ap_t, ap_v = doc.xref_get_key(annot_xref, "AP")
        if ap_t not in ("dict", "xref"):
            return False
        ap_xref = int(str(ap_v).split()[0]) if ap_t == "xref" else None
        nt, nv = doc.xref_get_key(ap_xref, "N") if ap_xref is not None else doc.xref_get_key(annot_xref, "AP/N")
        if nt == "dict":
            return True
        if nt == "xref":
            nx = int(str(nv).split()[0])
            if not doc.xref_is_stream(nx) and doc.xref_object(nx, compressed=False).lstrip().startswith("<<"):
                return True
        for sub in ("R", "D"):
            st, sv = (
                doc.xref_get_key(ap_xref, sub)
                if ap_xref is not None
                else doc.xref_get_key(annot_xref, f"AP/{sub}")
            )
            if st == "xref":
                sx = int(str(sv).split()[0])
                if doc.xref_is_stream(sx) or _subdict_has_ap_stream(doc, doc.xref_object(sx, compressed=False)):
                    return True
            elif st == "dict" and _subdict_has_ap_stream(doc, sv):
                return True
    except Exception:
        pass
    return False


def _page_has_complex_ap_annots(doc, page) -> bool:
    """Return True if any non-widget annot outside _REFRESH_AP_ANNOT_TYPES has subdict /AP/N or /AP/R|/D."""
    if doc is None:
        return False
    try:
        for annot in page.annots():
            if (
                annot.xref > 0
                and annot.type[0] not in _REFRESH_AP_ANNOT_TYPES
                and _annot_has_ap_subdict_or_rd(doc, annot.xref)
            ):
                return True
    except Exception:
        return False
    return False


def _rot_cw_linear(orig_rot: int):
    r = orig_rot % 360
    if r == 90:
        return (0.0, -1.0, 1.0, 0.0)
    if r == 180:
        return (-1.0, 0.0, 0.0, -1.0)
    if r == 270:
        return (0.0, 1.0, -1.0, 0.0)
    return (1.0, 0.0, 0.0, 1.0)


def _clone_ap_stream(doc, stream_xref: int) -> int:
    """Clone a Form XObject stream into a fresh xref without mutating the original."""
    new_xref = doc.get_new_xref()
    obj_str = doc.xref_object(stream_xref, compressed=False)
    doc.update_object(new_xref, obj_str)
    raw_stream = doc.xref_stream(stream_xref)
    doc.xref_set_key(new_xref, "Filter", "null")
    doc.xref_set_key(new_xref, "DecodeParms", "null")
    if raw_stream is not None:
        doc.update_stream(new_xref, raw_stream, compress=True)
    return new_xref


def _clone_and_rotate_ap_stream(doc, stream_xref: int, orig_rot: int, clone_cache: dict) -> int:
    """Clone a Form XObject stream and compose clockwise orig_rot into its /Matrix without aliasing other pages."""
    rot_norm = orig_rot % 360
    cache_key = (stream_xref, rot_norm)
    if cache_key in clone_cache:
        return clone_cache[cache_key]

    new_xref = _clone_ap_stream(doc, stream_xref)

    mt, mv = doc.xref_get_key(new_xref, "Matrix")
    mat_arr = _resolve_pdf_array_str(doc, mt, mv)
    nums = _parse_pdf_float_array(mat_arr) if mat_arr is not None else []
    if len(nums) >= 6:
        a, b, c, d, e, f = nums[:6]
    else:
        a, b, c, d, e, f = 1.0, 0.0, 0.0, 1.0, 0.0, 0.0

    ra, rb, rc, rd = _rot_cw_linear(rot_norm)
    new_mat = [
        ra * a + rc * b,
        rb * a + rd * b,
        ra * c + rc * d,
        rb * c + rd * d,
        ra * e + rc * f,
        rb * e + rd * f,
    ]
    doc.xref_set_key(new_xref, "Matrix", _format_pdf_float_array(new_mat))
    clone_cache[cache_key] = new_xref
    return new_xref


def _rewrite_ap_state_subdict(doc, raw_sub: str, orig_rot=None, clone_cache=None):
    """Clone (and optionally rotate) all Form XObject refs in a raw /AP state subdict, preserving escaped PDF names."""
    entries = _parse_pdf_dict_top_level(raw_sub)
    sub_changed = False
    new_pairs = []
    for raw_key, raw_val in entries:
        m = _PDF_XREF_RE.fullmatch(raw_val)
        if m:
            kx = int(m.group(1))
            if doc.xref_is_stream(kx):
                if orig_rot is not None and clone_cache is not None:
                    new_kx = _clone_and_rotate_ap_stream(doc, kx, orig_rot, clone_cache)
                else:
                    new_kx = _clone_ap_stream(doc, kx)
                new_pairs.append(f"{raw_key} {new_kx} 0 R")
                sub_changed = True
                continue
        new_pairs.append(f"{raw_key} {raw_val}")
    if not sub_changed:
        return None
    new_sub = doc.get_new_xref()
    doc.update_object(new_sub, "<< " + " ".join(new_pairs) + " >>")
    return new_sub


def _clone_annot_ap_entries(doc, annot_xref: int, orig_rot=None, clone_cache=None) -> bool:
    """Clone (and optionally rotate) all Form XObject entries under annot /AP (/N, /R, /D) via safe detached xrefs."""
    if doc is None or not annot_xref or annot_xref <= 0:
        return False
    ap_t, ap_v = doc.xref_get_key(annot_xref, "AP")
    if ap_t not in ("dict", "xref"):
        return False

    if ap_t == "xref":
        orig_ap_xref = int(str(ap_v).split()[0])
        ap_target_xref = doc.get_new_xref()
        doc.update_object(ap_target_xref, doc.xref_object(orig_ap_xref, compressed=False))
        ap_is_indirect = True
    else:
        ap_target_xref = annot_xref
        ap_is_indirect = False

    changed = False
    for sub in ("N", "R", "D"):
        key_path = sub if ap_is_indirect else f"AP/{sub}"
        st, sv = doc.xref_get_key(ap_target_xref, key_path)
        if st == "xref":
            sx = int(str(sv).split()[0])
            if doc.xref_is_stream(sx):
                new_sx = (
                    _clone_and_rotate_ap_stream(doc, sx, orig_rot, clone_cache)
                    if orig_rot is not None and clone_cache is not None
                    else _clone_ap_stream(doc, sx)
                )
                doc.xref_set_key(ap_target_xref, key_path, f"{new_sx} 0 R")
                changed = True
            else:
                new_sub = _rewrite_ap_state_subdict(
                    doc, doc.xref_object(sx, compressed=False), orig_rot=orig_rot, clone_cache=clone_cache
                )
                if new_sub is not None:
                    doc.xref_set_key(ap_target_xref, key_path, f"{new_sub} 0 R")
                    changed = True
        elif st == "dict":
            new_sub = _rewrite_ap_state_subdict(doc, sv, orig_rot=orig_rot, clone_cache=clone_cache)
            if new_sub is not None:
                doc.xref_set_key(ap_target_xref, key_path, f"{new_sub} 0 R")
                changed = True

    if ap_is_indirect and changed:
        doc.xref_set_key(annot_xref, "AP", f"{ap_target_xref} 0 R")
    return changed


def _rotate_widget_ap_entries(doc, widget_xref: int, orig_rot: int, clone_cache: dict) -> None:
    """Rotate all Form XObject /Matrix entries referenced under widget /AP (/N, /R, /D) via safe cloning."""
    _clone_annot_ap_entries(doc, widget_xref, orig_rot=orig_rot, clone_cache=clone_cache)


def _capture_page_annot_states(page, coord_transform):
    """Capture annotation visual rects, flags, rotations, and /AP/N matrices before mutating page rotation."""
    annot_states = []
    for annot in page.annots():
        try:
            apn_mat = None
            try:
                apn_mat = fitz.Matrix(annot.apn_matrix)
            except Exception:
                apn_mat = None
            a_rect = fitz.Rect(annot.rect)
            annot_states.append(
                {
                    "annot": annot,
                    "xref": annot.xref,
                    "type": annot.type[0],
                    "flags": int(annot.flags),
                    "rotation": annot.rotation,
                    "rect": a_rect,
                    "vis_rect": a_rect * coord_transform,
                    "apn_matrix": apn_mat,
                }
            )
        except Exception:
            pass
    return annot_states


def _transform_pdf_inklist(doc, raw_val: str, mat_vals):
    inner = (raw_val or "").strip()
    if inner.startswith("[") and inner.endswith("]"):
        inner = inner[1:-1]
    parts = []
    for m in re.finditer(r"(\[[^\]]*\])|(\d+)\s+\d+\s+R", inner):
        if m.group(1) is not None:
            sub_str = m.group(1)
        else:
            try:
                sub_str = doc.xref_object(int(m.group(2)), compressed=True)
            except Exception:
                sub_str = ""
        nums = _parse_pdf_float_array(sub_str)
        if len(nums) >= 2:
            parts.append(_format_pdf_float_array(_transform_pdf_point_pairs(nums, mat_vals)))
    return "[ " + " ".join(parts) + " ]" if parts else None


def _apply_post_remove_rotation_fixups(page, orig_rot, coord_transform, widget_mk_rots, annot_states):
    """Adjust widget /MK /R and fix NoRotate Stamp/FreeText / rotatable fallback /AP matrices after remove_rotation()."""
    doc = getattr(page, "parent", None)
    if doc is None:
        return
    if widget_mk_rots:
        for widget in page.widgets():
            w_xref = widget.xref
            if w_xref in widget_mk_rots:
                try:
                    is_no_rotate = bool(_get_annot_flags_int(doc, w_xref) & fitz.PDF_ANNOT_IS_NO_ROTATE)
                    old_mk_r = widget_mk_rots[w_xref]
                    new_mk_r = old_mk_r if is_no_rotate else (old_mk_r - orig_rot) % 360
                    _set_widget_mk_rotation(doc, w_xref, new_mk_r)
                    if widget.field_type not in _NON_REGENERABLE_WIDGET_TYPES:
                        widget.update()
                except Exception as e:
                    logger.debug(f"Could not update widget /MK/R for xref {w_xref}: {e}")
    if annot_states:
        cur_annots = {a.xref: a for a in page.annots() if a.xref > 0}
        for state in annot_states:
            annot = cur_annots.get(state["xref"])
            if annot is None:
                continue
            apn = state.get("apn_matrix")
            annot_type = state["type"]
            is_no_rotate = bool(state["flags"] & fitz.PDF_ANNOT_IS_NO_ROTATE)
            try:
                if annot_type == fitz.PDF_ANNOT_STAMP:
                    if is_no_rotate and apn is not None:
                        annot.set_apn_matrix(apn)
                elif annot_type == fitz.PDF_ANNOT_FREE_TEXT:
                    if is_no_rotate:
                        if state["rotation"] != -1:
                            doc.xref_set_key(annot.xref, "Rotate", str(state["rotation"]))
                        if apn is not None:
                            annot.set_apn_matrix(apn)
                    else:
                        old_rot = state["rotation"] if state["rotation"] != -1 else 0
                        doc.xref_set_key(annot.xref, "Rotate", str((old_rot - orig_rot) % 360))
                elif annot_type not in _REFRESH_AP_ANNOT_TYPES:
                    if apn is not None:
                        if is_no_rotate:
                            annot.set_apn_matrix(apn)
                        else:
                            annot.set_apn_matrix(apn * coord_transform if orig_rot == 180 else apn * ~coord_transform)
            except Exception:
                pass


def _transform_page_annots_after_normalize(
    page, orig_rot, mat_vals, coord_transform, vis_h, annot_states, widget_states, annot_xrefs
):
    """Transform links, annotations, popups, and form widgets into the normalized upright coordinate space."""
    doc = getattr(page, "parent", None)
    if doc is None:
        return

    handled_xrefs = set()
    ap_clone_cache = {}

    # 1. Update AcroForm widgets cleanly: preserve existing /AP & Radio/Sig/PushButton states without widget.update()
    for w_state in widget_states:
        widget = w_state["widget"]
        vis_rect = w_state["vis_rect"]
        w_xref = w_state["xref"]
        old_mk_r = w_state["old_mk_r"]
        has_ap = w_state["has_ap"]
        w_type = w_state["field_type"]
        is_no_rotate = bool(w_state["annot_flags"] & fitz.PDF_ANNOT_IS_NO_ROTATE)
        try:
            if vis_rect.is_empty or vis_rect.is_infinite:
                continue
            new_mk_r = old_mk_r if is_no_rotate else (old_mk_r - orig_rot) % 360
            _set_widget_mk_rotation(doc, w_xref, new_mk_r)
            if has_ap or w_type in _NON_REGENERABLE_WIDGET_TYPES:
                pdf_rect_vals = [vis_rect.x0, vis_h - vis_rect.y1, vis_rect.x1, vis_h - vis_rect.y0]
                doc.xref_set_key(w_xref, "Rect", _format_pdf_float_array(pdf_rect_vals))
                handled_xrefs.add(w_xref)
                if has_ap and not is_no_rotate:
                    _rotate_widget_ap_entries(doc, w_xref, orig_rot, ap_clone_cache)
            else:
                widget.rect = vis_rect
                widget.update()
                handled_xrefs.add(w_xref)
        except Exception as e:
            logger.debug(f"Could not update widget xref {w_xref} during export normalize: {e}")

    # 2. Update /Rect of page.annots() from their exact visual rect (preserves NoRotate sticky-note anchor!)
    annot_vis_rects = {}
    for state in annot_states:
        vr = state.get("vis_rect")
        if vr is not None and not vr.is_empty and not vr.is_infinite:
            annot_vis_rects[state["xref"]] = vr

    # 3. Transform /Rect and vector coordinate arrays for all remaining /Annots xrefs (links, notes, markup, popups)
    for xref in annot_xrefs:
        if xref <= 0 or xref in handled_xrefs:
            continue
        try:
            if xref in annot_vis_rects:
                vr = annot_vis_rects[xref]
                pdf_rect_vals = [vr.x0, vis_h - vr.y1, vr.x1, vis_h - vr.y0]
                doc.xref_set_key(xref, "Rect", _format_pdf_float_array(pdf_rect_vals))
            else:
                ktype, kval = doc.xref_get_key(xref, "Rect")
                rect_arr = _resolve_pdf_array_str(doc, ktype, kval)
                if rect_arr is not None:
                    nums = _parse_pdf_float_array(rect_arr)
                    if len(nums) >= 4:
                        doc.xref_set_key(
                            xref, "Rect", _format_pdf_float_array(_transform_pdf_rect_vals(nums, mat_vals))
                        )
            for pair_key in ("QuadPoints", "L", "Vertices", "CL"):
                pt_type, pt_val = doc.xref_get_key(xref, pair_key)
                pt_arr = _resolve_pdf_array_str(doc, pt_type, pt_val)
                if pt_arr is not None:
                    nums = _parse_pdf_float_array(pt_arr)
                    if len(nums) >= 2:
                        doc.xref_set_key(
                            xref,
                            pair_key,
                            _format_pdf_float_array(_transform_pdf_point_pairs(nums, mat_vals)),
                        )
            ink_type, ink_val = doc.xref_get_key(xref, "InkList")
            ink_arr = _resolve_pdf_array_str(doc, ink_type, ink_val)
            if ink_arr is not None:
                new_ink = _transform_pdf_inklist(doc, ink_arr, mat_vals)
                if new_ink:
                    doc.xref_set_key(xref, "InkList", new_ink)
        except Exception as e:
            logger.debug(f"Could not transform annot xref {xref} during export normalize: {e}")

    # 4. Refresh annotation rotations and appearance streams to match normalized upright orientation
    for state in annot_states:
        annot = state["annot"]
        annot_xref = state["xref"]
        annot_type = state["type"]
        is_no_rotate = bool(state["flags"] & fitz.PDF_ANNOT_IS_NO_ROTATE)
        try:
            if annot_type in _REFRESH_AP_ANNOT_TYPES:
                annot._update_appearance(rotate=0 if annot_type == fitz.PDF_ANNOT_TEXT else -1)
                continue
            has_complex_ap = annot_xref > 0 and _annot_has_ap_subdict_or_rd(doc, annot_xref)
            if annot_type == fitz.PDF_ANNOT_FREE_TEXT:
                if not is_no_rotate:
                    old_rot = state["rotation"] if state["rotation"] != -1 else 0
                    new_arot = (old_rot - orig_rot) % 360
                    doc.xref_set_key(annot_xref, "Rotate", str(new_arot))
                if has_complex_ap:
                    if not is_no_rotate:
                        _clone_annot_ap_entries(doc, annot_xref, orig_rot=orig_rot, clone_cache=ap_clone_cache)
                else:
                    apn = state.get("apn_matrix")
                    if is_no_rotate:
                        if apn is not None:
                            annot.set_apn_matrix(apn)
                    elif apn is not None:
                        flip180 = fitz.Matrix(-1, 0, 0, -1, 0, 0) if orig_rot in (90, 270) else fitz.Identity
                        annot.set_apn_matrix(apn * coord_transform * flip180)
            elif has_complex_ap:
                if not is_no_rotate:
                    _clone_annot_ap_entries(doc, annot_xref, orig_rot=orig_rot, clone_cache=ap_clone_cache)
            elif annot_type == fitz.PDF_ANNOT_STAMP:
                apn = state.get("apn_matrix")
                if apn is not None and not is_no_rotate:
                    if orig_rot == 180:
                        annot.set_apn_matrix(apn * coord_transform)
                    else:
                        annot.set_apn_matrix(apn * ~coord_transform)
            else:
                apn = state.get("apn_matrix")
                if apn is not None:
                    if is_no_rotate:
                        annot.set_apn_matrix(apn)
                    else:
                        annot.set_apn_matrix(apn * coord_transform if orig_rot == 180 else apn * ~coord_transform)
        except Exception:
            pass

    try:
        if hasattr(fitz, "JM_refresh_links"):
            fitz.JM_refresh_links(page._pdf_page())
    except Exception:
        pass


def _normalize_page_for_export(page):
    """Bake any /Rotate (90/180/270) into page contents while preserving CropBox, MediaBox bounds, and /Annots."""
    orig_rot = page.rotation % 360
    if orig_rot == 0:
        return

    doc = getattr(page, "parent", None)
    mb = fitz.Rect(page.mediabox)
    cb_fitz = fitz.Rect(page.cropbox)
    # Convert PyMuPDF top-left CropBox into exact PDF bottom-left (y-up) user-space bounds,
    # and clamp to MediaBox per PDF spec §14.11.2.1 (visible page area = MediaBox ∩ CropBox).
    raw_cx0 = cb_fitz.x0
    raw_cx1 = cb_fitz.x1
    raw_cy0 = mb.y1 - cb_fitz.y1
    raw_cy1 = mb.y1 - cb_fitz.y0
    cx0 = max(mb.x0, raw_cx0)
    cx1 = min(mb.x1, raw_cx1)
    cy0 = max(mb.y0, raw_cy0)
    cy1 = min(mb.y1, raw_cy1)
    cw = cx1 - cx0
    ch = cy1 - cy0
    if cw <= 0 or ch <= 0:
        if _promote_inline_page_annots(page) and doc is not None:
            page = doc.reload_page(page)
        page.remove_rotation()
        return

    # Promote direct inline /Annots dicts and reload the page so MuPDF's cached C annot/widget lists stay in sync
    if _promote_inline_page_annots(page) and doc is not None:
        page = doc.reload_page(page)

    # Detach shared /AP Form XObject streams on non-widget annots so remove_rotation() / set_apn_matrix() never alias
    if doc is not None:
        detached_ap = False
        for annot in page.annots():
            if annot.xref > 0:
                try:
                    if _clone_annot_ap_entries(doc, annot.xref):
                        detached_ap = True
                except Exception as e:
                    logger.debug(f"Could not detach /AP streams for annot xref {annot.xref}: {e}")
        if detached_ap:
            page = doc.reload_page(page)

    # Fast path for standard (0,0)-origin MediaBox where visible region equals MediaBox AND no widget needs
    # non-destructive /AP or Radio/Signature/PushButton preservation (remove_rotation() regenerates widgets):
    is_std_mb_cb = (
        abs(mb.x0) <= 1e-3
        and abs(mb.y0) <= 1e-3
        and abs(cx0 - mb.x0) <= 1e-3
        and abs(cy0 - mb.y0) <= 1e-3
        and abs(cx1 - mb.x1) <= 1e-3
        and abs(cy1 - mb.y1) <= 1e-3
    )
    if is_std_mb_cb and not _page_has_preserved_widgets(doc, page) and not _page_has_complex_ap_annots(doc, page):
        # If raw /CropBox extended outside /MediaBox, clamp it before remove_rotation()
        if (
            abs(raw_cx0 - mb.x0) > 1e-3
            or abs(raw_cy0 - mb.y0) > 1e-3
            or abs(raw_cx1 - mb.x1) > 1e-3
            or abs(raw_cy1 - mb.y1) > 1e-3
        ):
            page.set_cropbox(mb)
        coord_transform = +page.rotation_matrix
        widget_mk_rots = (
            {w.xref: _get_widget_mk_rotation(doc, w.xref) for w in page.widgets() if w.xref > 0}
            if doc is not None
            else {}
        )
        annot_states = _capture_page_annot_states(page, coord_transform)
        page.remove_rotation()
        _apply_post_remove_rotation_fixups(page, orig_rot, coord_transform, widget_mk_rots, annot_states)
        return

    if orig_rot == 90:
        vis_w, vis_h = ch, cw
        mat_vals = (0.0, -1.0, 1.0, 0.0, -cy0, cx1)
    elif orig_rot == 180:
        vis_w, vis_h = cw, ch
        mat_vals = (-1.0, 0.0, 0.0, -1.0, cx1, cy1)
    elif orig_rot == 270:
        vis_w, vis_h = ch, cw
        mat_vals = (0.0, 1.0, -1.0, 0.0, cy1, -cx0)
    else:
        return

    # Capture annotation, widget, and link state BEFORE mutating page boxes and rotation
    coord_transform = +page.rotation_matrix
    annot_xrefs = [x[0] for x in page.annot_xrefs() if x[0] > 0]
    widget_states = []
    for widget in page.widgets():
        try:
            w_xref = widget.xref
            old_mk_r = _get_widget_mk_rotation(doc, w_xref) if doc is not None else 0
            has_ap = _widget_has_ap_stream(doc, w_xref) if doc is not None else False
            annot_flags = _get_annot_flags_int(doc, w_xref) if doc is not None else 0
            widget_states.append(
                {
                    "widget": widget,
                    "vis_rect": fitz.Rect(widget.rect) * coord_transform,
                    "xref": w_xref,
                    "old_mk_r": old_mk_r,
                    "has_ap": has_ap,
                    "field_type": widget.field_type,
                    "annot_flags": annot_flags,
                }
            )
        except Exception:
            pass
    annot_states = _capture_page_annot_states(page, coord_transform)

    # Isolate original stream state, prepend exact upright transform + visible CropBox clip,
    # then re-wrap so subsequently drawn annotations execute in clean upright [0..vis_w]x[0..vis_h] space.
    page.wrap_contents()
    a, b, c, d, e, f = mat_vals
    cmd = (
        f"{_format_pdf_num(a)} {_format_pdf_num(b)} {_format_pdf_num(c)} {_format_pdf_num(d)} "
        f"{_format_pdf_num(e)} {_format_pdf_num(f)} cm "
        f"{_format_pdf_num(cx0)} {_format_pdf_num(cy0)} {_format_pdf_num(cw)} {_format_pdf_num(ch)} re W n\n"
    ).encode("ascii")
    fitz.TOOLS._insert_contents(page, cmd, False)
    page.wrap_contents()

    new_box = fitz.Rect(0.0, 0.0, vis_w, vis_h)
    page.set_mediabox(new_box)
    # Use the quantized page.mediabox rect so float64-vs-float32 rounding never triggers CropBox-not-in-MediaBox
    page.set_cropbox(page.mediabox)
    page.set_rotation(0)

    _transform_page_annots_after_normalize(
        page, orig_rot, mat_vals, coord_transform, vis_h, annot_states, widget_states, annot_xrefs
    )
