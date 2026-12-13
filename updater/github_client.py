import http.client
import json
import logging
import os
import posixpath
import re
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from typing import Optional

from PyQt6.QtCore import QUrl
from PyQt6.QtGui import QDesktopServices

from updater.constants import (
    ALLOWED_GITHUB_HOSTS,
    GITHUB_CDN_HOSTS,
    GITHUB_LATEST_RELEASE_API,
    GITHUB_RELEASES_URL,
    GITHUB_REPO_NAME,
    GITHUB_REPO_OWNER,
    GITHUB_REPO_URL,
    MAX_API_RESPONSE_BYTES,
    MAX_CHECKSUM_RESPONSE_BYTES,
    PREFERRED_WINDOWS_ASSET_NAME,
    ReleaseInfo,
    UpdateCheckError,
    UpdateStepError,
    resolve_facade_attr,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Version Parsing & Comparison
# ---------------------------------------------------------------------------

_VERSION_RE = re.compile(r"^[vV]?\s*(\d+(?:\.\d+)*)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")


def parse_version(version_str: Optional[str]):
    """Parse a release tag like 'V2.5.0', 'v2.5', '2.5.0-rc.1'.

    Returns (normalized_nums, is_stable, prerelease_key) or None if unparseable.
    """
    if not version_str or not isinstance(version_str, str):
        return None
    s = version_str.strip()
    m = _VERSION_RE.match(s)
    if not m:
        return None

    nums = [int(p) for p in m.group(1).split(".")]
    while len(nums) > 1 and nums[-1] == 0:
        nums.pop()

    pre = m.group(2)
    if pre is None:
        return (tuple(nums), 1, ())

    # SemVer 2.0.0: dot-separated prerelease identifiers (hyphens are valid inside an identifier)
    pre_tokens = pre.split(".")
    if any(token == "" for token in pre_tokens):
        return None

    pre_parts = []
    for token in pre_tokens:
        if token.isascii() and token.isdigit():
            # Numeric identifiers have lower precedence than non-numeric in SemVer
            pre_parts.append((0, int(token), ""))
        else:
            pre_parts.append((1, 0, token.lower()))
    return (tuple(nums), 0, tuple(pre_parts))


def compare_versions(current_version: Optional[str], latest_version: Optional[str]) -> Optional[int]:
    """Compare current_version against latest_version.

    Returns:
         1 if latest_version is newer than current_version
         0 if they are considered equal
        -1 if current_version is newer than latest_version
      None if latest_version cannot be reliably parsed/compared against a parseable current_version
    """
    cur_raw = (current_version or "").strip()
    lat_raw = (latest_version or "").strip()

    if not lat_raw:
        return None
    if not cur_raw or cur_raw.lower() == "unknown":
        return 1

    cur_parsed = parse_version(cur_raw)
    lat_parsed = parse_version(lat_raw)

    if cur_parsed is not None and lat_parsed is not None:
        if lat_parsed > cur_parsed:
            return 1
        if lat_parsed < cur_parsed:
            return -1
        return 0

    if lat_parsed is not None and cur_parsed is None:
        return 1
    if cur_parsed is not None and lat_parsed is None:
        return None

    return 0 if cur_raw.lower() == lat_raw.lower() else 1


def format_bytes(num_bytes: Optional[int]) -> str:
    if num_bytes is None or num_bytes < 0:
        return "Unknown size"
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024.0 or unit == "GB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} GB"


def is_safe_github_url(
    url: Optional[str],
    allow_insecure_local: bool = False,
    allow_cdn_hosts: bool = False,
) -> bool:
    if not url or not isinstance(url, str):
        return False
    if any(ord(ch) <= 32 or ord(ch) == 127 or ch.isspace() or ch in "\"'<>\\" for ch in url):
        return False
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port
    except Exception:
        return False
    if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
        return False
    host = (parsed.hostname or "").lower()
    if allow_insecure_local and parsed.scheme == "http" and host in ("127.0.0.1", "localhost"):
        return True
    if parsed.scheme != "https":
        return False
    if port not in (None, 443):
        return False
    if host not in ALLOWED_GITHUB_HOSTS:
        return False
    if host in GITHUB_CDN_HOSTS and not allow_cdn_hosts:
        return False

    raw_path = parsed.path or ""
    decoded_path = raw_path
    for _ in range(4):
        nxt = urllib.parse.unquote(decoded_path)
        if nxt == decoded_path:
            break
        decoded_path = nxt
    if "\\" in decoded_path or "\x00" in decoded_path or any(ord(ch) < 32 or ord(ch) == 127 for ch in decoded_path):
        return False
    if ".." in raw_path.split("/") or ".." in decoded_path.split("/"):
        return False

    if host in ("github.com", "www.github.com"):
        expected_repo = f"/{GITHUB_REPO_OWNER}/{GITHUB_REPO_NAME}".lower()
        for candidate in (raw_path, decoded_path, posixpath.normpath(decoded_path or "/")):
            cand_lower = candidate.lower()
            if not (cand_lower == expected_repo or cand_lower.startswith(expected_repo + "/")):
                return False
        return True

    if host == "api.github.com":
        expected_api = f"/repos/{GITHUB_REPO_OWNER}/{GITHUB_REPO_NAME}".lower()
        for candidate in (raw_path, decoded_path, posixpath.normpath(decoded_path or "/")):
            cand_lower = candidate.lower()
            if not (cand_lower == expected_api or cand_lower.startswith(expected_api + "/")):
                return False
        return True

    return True


def open_url_in_browser(url: str) -> bool:
    safe_url_fn = resolve_facade_attr("is_safe_github_url", is_safe_github_url)
    target = url if safe_url_fn(url) else GITHUB_REPO_URL
    try:
        if QDesktopServices.openUrl(QUrl(target)):
            return True
    except Exception as e:
        logger.warning(f"QDesktopServices.openUrl failed for {target}: {e}")
    try:
        return bool(webbrowser.open(target))
    except Exception as e:
        logger.error(f"webbrowser.open failed for {target}: {e}")
        return False


# ---------------------------------------------------------------------------
# GitHub Release Client & Safe Redirect Handler
# ---------------------------------------------------------------------------

class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validate every redirect hop BEFORE following it (HTTPS + strict GitHub host allowlist)."""

    def __init__(self, allow_insecure_local: bool = False, allow_cdn_hosts: bool = True):
        super().__init__()
        self.allow_insecure_local = allow_insecure_local
        self.allow_cdn_hosts = allow_cdn_hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        safe_url_fn = resolve_facade_attr("is_safe_github_url", is_safe_github_url)
        if not safe_url_fn(
            resolved,
            allow_insecure_local=self.allow_insecure_local,
            allow_cdn_hosts=self.allow_cdn_hosts,
        ):
            raise UpdateStepError(1, f"Blocked insecure redirect to: {resolved}")
        return super().redirect_request(req, fp, code, msg, headers, resolved)


_DISALLOWED_FALLBACK_EXE_TOKENS = ("arm64", "x86", "32bit", "uninst")


def _parse_sha256_text(text: str, asset_name: Optional[str] = None) -> Optional[str]:
    """Parse a 64-hex SHA-256 digest from a checksum file (matching asset_name when present)."""
    if not text or not isinstance(text, str):
        return None
    target_lower = os.path.basename(asset_name).lower() if asset_name else None
    all_hashes = []
    for raw_line in text.splitlines():
        line = raw_line.lstrip("\ufeff").strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"^(?:sha256:)?([0-9a-fA-F]{64})(?:[\s*]+(.+))?$", line)
        if not m:
            continue
        digest = m.group(1).lower()
        fname = (m.group(2) or "").strip()
        if target_lower and fname:
            if os.path.basename(fname.lstrip("*")).lower() == target_lower:
                return digest
        all_hashes.append((digest, fname))
    if len(all_hashes) == 1 and (not all_hashes[0][1] or not target_lower):
        return all_hashes[0][0]
    return None


def _fetch_companion_sha256(
    checksum_url: str,
    asset_name: str,
    timeout: int = 15,
    allow_insecure_local: bool = False,
) -> Optional[str]:
    """Download and parse a companion .sha256 / SHA256SUMS release asset safely."""
    safe_url_fn = resolve_facade_attr("is_safe_github_url", is_safe_github_url)
    if not safe_url_fn(checksum_url, allow_insecure_local=allow_insecure_local):
        return None
    req = urllib.request.Request(
        checksum_url,
        headers={"User-Agent": "MinimalPDFEditor-Updater"},
    )
    redirect_cls = resolve_facade_attr("_SafeRedirectHandler", _SafeRedirectHandler)
    opener = urllib.request.build_opener(
        redirect_cls(allow_insecure_local=allow_insecure_local, allow_cdn_hosts=True)
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            final_url = resp.geturl()
            if final_url and not safe_url_fn(
                final_url,
                allow_insecure_local=allow_insecure_local,
                allow_cdn_hosts=True,
            ):
                return None
            raw = resp.read(MAX_CHECKSUM_RESPONSE_BYTES + 1)
            if len(raw) > MAX_CHECKSUM_RESPONSE_BYTES:
                return None
            text = raw.decode("utf-8-sig", errors="replace")
            return _parse_sha256_text(text, asset_name=asset_name)
    except Exception as e:
        logger.warning(f"Could not fetch companion SHA-256 checksum from {checksum_url}: {e}")
        return None


def _find_companion_checksum_url(
    assets: list, exe_name: str, allow_insecure_local: bool = False
) -> Optional[str]:
    if not isinstance(assets, list) or not exe_name:
        return None
    exe_lower = exe_name.lower()
    exact_names = {f"{exe_lower}.sha256", f"{exe_lower}.sha256sum"}
    generic_names = {"sha256sums", "sha256sums.txt", "checksums.sha256", "checksums.txt"}
    safe_url_fn = resolve_facade_attr("is_safe_github_url", is_safe_github_url)
    fallback_url = None
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "").strip().lower()
        url = str(asset.get("browser_download_url") or "").strip()
        if not name or not safe_url_fn(url, allow_insecure_local=allow_insecure_local):
            continue
        if name in exact_names:
            return url
        if name in generic_names and fallback_url is None:
            fallback_url = url
    return fallback_url


def select_windows_exe_asset(assets: list, allow_insecure_local: bool = False) -> Optional[dict]:
    if not isinstance(assets, list):
        return None

    safe_url_fn = resolve_facade_attr("is_safe_github_url", is_safe_github_url)
    candidates = []
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "").strip()
        url = str(asset.get("browser_download_url") or "").strip()
        if not name.lower().endswith(".exe"):
            continue
        if not safe_url_fn(url, allow_insecure_local=allow_insecure_local):
            continue

        digest_raw = asset.get("digest") or ""
        sha256_hex = None
        if isinstance(digest_raw, str) and digest_raw.lower().startswith("sha256:"):
            candidate_hex = digest_raw.split(":", 1)[1].strip().lower()
            if re.fullmatch(r"[0-9a-f]{64}", candidate_hex):
                sha256_hex = candidate_hex

        size_val = asset.get("size")
        size_int = (
            int(size_val)
            if isinstance(size_val, int) and not isinstance(size_val, bool) and size_val >= 0
            else None
        )

        candidates.append(
            {
                "name": name,
                "download_url": url,
                "size": size_int,
                "sha256": sha256_hex,
            }
        )

    if not candidates:
        return None

    chosen = None
    for c in candidates:
        if c["name"].lower() == PREFERRED_WINDOWS_ASSET_NAME.lower():
            chosen = c
            break

    if chosen is None:
        # Only fall back to clearly named Minimal_PDF_Editor Windows x64/generic executables
        for c in candidates:
            low = c["name"].lower()
            normalized_arch = low.replace("x86_64", "amd64").replace("x86-64", "amd64")
            if low.startswith("minimal_pdf_editor") and not any(
                tok in normalized_arch for tok in _DISALLOWED_FALLBACK_EXE_TOKENS
            ):
                chosen = c
                break

    if chosen is None:
        return None

    if chosen["sha256"] is None:
        find_chk_fn = resolve_facade_attr("_find_companion_checksum_url", _find_companion_checksum_url)
        chosen["sha256_url"] = find_chk_fn(
            assets, chosen["name"], allow_insecure_local=allow_insecure_local
        )
    else:
        chosen["sha256_url"] = None
    return chosen


def fetch_latest_release(
    current_version: str,
    api_url: str = GITHUB_LATEST_RELEASE_API,
    timeout: int = 15,
    allow_insecure_local: bool = False,
) -> ReleaseInfo:
    safe_url_fn = resolve_facade_attr("is_safe_github_url", is_safe_github_url)
    if not safe_url_fn(api_url, allow_insecure_local=allow_insecure_local):
        raise UpdateCheckError(f"Blocked unsafe GitHub API URL: {api_url}")

    req = urllib.request.Request(
        api_url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"MinimalPDFEditor/{current_version or 'unknown'}",
        },
    )
    redirect_cls = resolve_facade_attr("_SafeRedirectHandler", _SafeRedirectHandler)
    opener = urllib.request.build_opener(
        redirect_cls(allow_insecure_local=allow_insecure_local, allow_cdn_hosts=False)
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            final_url = resp.geturl()
            if final_url and not safe_url_fn(
                final_url, allow_insecure_local=allow_insecure_local
            ):
                raise UpdateCheckError(f"Blocked insecure redirect to: {final_url}")
            raw_bytes = resp.read(MAX_API_RESPONSE_BYTES + 1)
            if len(raw_bytes) > MAX_API_RESPONSE_BYTES:
                raise UpdateCheckError("GitHub API response exceeded maximum allowed size.")
            raw = raw_bytes.decode("utf-8", errors="replace")
            data = json.loads(raw)
    except UpdateStepError as e:
        raise UpdateCheckError(str(e)) from e
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise UpdateCheckError("No published releases were found on GitHub.") from e
        if e.code == 429:
            raise UpdateCheckError(
                "GitHub API rate limit exceeded. Please try again later or check GitHub directly."
            ) from e
        if e.code == 403:
            headers = getattr(e, "headers", None) or {}
            remaining = str(headers.get("X-RateLimit-Remaining", "")).strip()
            retry_after = headers.get("Retry-After")
            err_body = ""
            try:
                err_body = e.read(4096).decode("utf-8", errors="replace").lower()
            except Exception:
                pass
            if remaining == "0" or retry_after or "rate limit" in err_body:
                raise UpdateCheckError(
                    "GitHub API rate limit exceeded. Please try again later or check GitHub directly."
                ) from e
            raise UpdateCheckError(
                "Access to GitHub API was forbidden (HTTP 403). Check proxy/network settings or visit GitHub directly."
            ) from e
        raise UpdateCheckError(f"GitHub returned HTTP error {e.code}.") from e
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as e:
        raise UpdateCheckError(
            "Could not connect to GitHub. Please check your internet connection."
        ) from e
    except json.JSONDecodeError as e:
        raise UpdateCheckError("Received an invalid JSON response from GitHub.") from e

    if not isinstance(data, dict):
        raise UpdateCheckError("Received an unexpected release payload from GitHub.")

    tag_name = str(data.get("tag_name") or "").strip()
    release_name = str(data.get("name") or tag_name).strip()
    if not tag_name:
        raise UpdateCheckError("GitHub release data did not contain a version tag.")

    html_url_raw = str(data.get("html_url") or "").strip()
    html_url = html_url_raw if safe_url_fn(html_url_raw) else GITHUB_RELEASES_URL

    body = str(data.get("body") or "").strip()
    published_at = str(data.get("published_at") or "").strip()

    select_asset_fn = resolve_facade_attr("select_windows_exe_asset", select_windows_exe_asset)
    fetch_sha_fn = resolve_facade_attr("_fetch_companion_sha256", _fetch_companion_sha256)
    compare_fn = resolve_facade_attr("compare_versions", compare_versions)

    win_asset = select_asset_fn(
        data.get("assets") or [], allow_insecure_local=allow_insecure_local
    )
    if win_asset and not win_asset["sha256"] and win_asset.get("sha256_url"):
        win_asset["sha256"] = fetch_sha_fn(
            win_asset["sha256_url"],
            win_asset["name"],
            timeout=timeout,
            allow_insecure_local=allow_insecure_local,
        )

    comparison = compare_fn(current_version, tag_name)
    return ReleaseInfo(
        tag_name=tag_name,
        release_name=release_name,
        html_url=html_url,
        body=body,
        published_at=published_at,
        windows_asset_name=win_asset["name"] if win_asset else None,
        windows_download_url=win_asset["download_url"] if win_asset else None,
        windows_asset_size=win_asset["size"] if win_asset else None,
        windows_asset_sha256=win_asset["sha256"] if win_asset else None,
        is_update_available=(comparison == 1),
        comparison=comparison,
    )
