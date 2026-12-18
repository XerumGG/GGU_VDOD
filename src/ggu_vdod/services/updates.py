"""GitHub Releases update service for GGU_VDOD."""

import hashlib
import hmac
import json
import logging
import os
import re
import socket
import struct
import urllib.parse
import urllib.request

logger = logging.getLogger(__name__)

RELEASES_API = "https://api.github.com/repos/XerumGG/GGU_VDOD/releases/latest"
RELEASES_PAGE = "https://github.com/XerumGG/GGU_VDOD/releases/latest"
EXPANDED_ASSETS = "https://github.com/XerumGG/GGU_VDOD/releases/expanded_assets/{tag}"
USER_AGENT = "GGU_VDOD-Updater"
MIN_TRICKLE_BPS = 1024


def parse_version(text):
    """Extract a comparable tuple from strings like 'v0.2.12' or '0.02.12'."""
    parts = re.findall(r"\d+", str(text or ""))[:3]
    while len(parts) < 3:
        parts.append("0")
    return tuple(int(p) for p in parts)


def current_version_tuple():
    from ..core.version import PACKAGE_VERSION
    return parse_version(PACKAGE_VERSION)


def fetch_latest_release(timeout=10):
    """Return dict(tag_name, version_tuple, installer_url, installer_size, sha256) or raise.

    The REST API allows only ~60 unauthenticated requests per hour per IP and
    answers HTTP 403 'rate limit exceeded' beyond that, so on any API failure
    we fall back to the public Releases page, which has no such quota.
    """
    try:
        return _fetch_via_api(timeout)
    except Exception as api_error:
        try:
            return _fetch_via_releases_page(timeout)
        except Exception as fallback_error:
            raise RuntimeError(
                f"GitHub API check failed ({api_error}); "
                f"Releases page fallback failed ({fallback_error})"
            ) from fallback_error


def _extract_sha256_digest(digest_value):
    raw = str(digest_value or "").strip().lower()
    if raw.startswith("sha256:"):
        raw = raw.split(":", 1)[1].strip()
    if re.fullmatch(r"[0-9a-f]{64}", raw):
        return raw
    return ""


def _fetch_via_api(timeout):
    request = urllib.request.Request(
        RELEASES_API,
        headers={"Accept": "application/vnd.github+json", "User-Agent": USER_AGENT},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = json.loads(response.read(1024 * 1024).decode("utf-8"))

    installer_url = ""
    installer_size = 0
    installer_sha256 = ""
    for asset in data.get("assets", []):
        name = asset.get("name", "")
        if name.startswith("GGU_VDOD-setup-") and name.endswith(".exe"):
            installer_url = asset.get("browser_download_url", "")
            installer_size = asset.get("size", 0)
            installer_sha256 = _extract_sha256_digest(asset.get("digest"))
            break
    return {
        "tag_name": data.get("tag_name", ""),
        "version_tuple": parse_version(data.get("tag_name")),
        "installer_url": installer_url,
        "installer_size": installer_size,
        "sha256": installer_sha256,
        "html_url": data.get("html_url") or RELEASES_PAGE,
    }


def _fetch_via_releases_page(timeout):
    """Rate-limit-free fallback: /releases/latest 302s to /releases/tag/<tag>."""
    request = urllib.request.Request(RELEASES_PAGE, headers={"User-Agent": USER_AGENT}, method="HEAD")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        final_url = response.geturl() or ""

    match = re.search(r"/releases/tag/([^/?#]+)", final_url)
    if not match:
        raise RuntimeError("Could not resolve the latest release tag from the Releases page")
    tag = urllib.parse.unquote(match.group(1))
    encoded_tag = urllib.parse.quote(tag, safe="")

    installer_url = None
    try:
        assets_request = urllib.request.Request(
            EXPANDED_ASSETS.format(tag=encoded_tag), headers={"User-Agent": USER_AGENT}
        )
        with urllib.request.urlopen(assets_request, timeout=timeout) as response:
            html = response.read(1024 * 1024).decode("utf-8", "ignore")
        asset_match = re.search(
            r'href="(/[^"]*GGU_VDOD-setup-[^"]*\.exe|https://github\.com[^"]*GGU_VDOD-setup-[^"]*\.exe)"',
            html,
        )
        if asset_match:
            href = asset_match.group(1)
            installer_url = "https://github.com" + href if href.startswith("/") else href
    except Exception as exc:
        logger.warning(
            "Failed to scrape installer asset URL from %s: %s",
            EXPANDED_ASSETS.format(tag=encoded_tag),
            exc,
        )

    return {
        "tag_name": tag,
        "version_tuple": parse_version(tag),
        "installer_url": installer_url,
        "installer_size": 0,
        "sha256": "",
        "html_url": f"https://github.com/XerumGG/GGU_VDOD/releases/tag/{encoded_tag}",
    }


def is_newer(latest_tuple):
    return latest_tuple > current_version_tuple()


MIN_INSTALLER_BYTES = 5 * 1024 * 1024


def verify_installer_detailed(
    path, expected_sha256: str = "", min_bytes: int = MIN_INSTALLER_BYTES
) -> tuple[bool, str]:
    """Verify installer PE executable and return (ok, human_readable_reason)."""
    try:
        if not path or not os.path.isfile(path):
            return False, f"Installer file is missing or not a regular file: {path or '(empty path)'}"
        size = os.path.getsize(path)
        if size < min_bytes or size < 0x40:
            return (
                False,
                f"Installer file is too small ({size} bytes; expected at least {max(min_bytes, 0x40)} bytes).",
            )

        with open(path, "rb") as f:
            dos_header = f.read(0x40)
            if len(dos_header) < 0x40 or dos_header[:2] != b"MZ":
                return (
                    False,
                    "Installer file is missing a valid MZ executable header (may be corrupt or an HTML error page).",
                )
            e_lfanew = struct.unpack("<I", dos_header[0x3C:0x40])[0]
            if e_lfanew < 0x40 or e_lfanew + 4 > size:
                return False, "Installer file has an invalid PE header offset (corrupt or truncated executable)."
            f.seek(e_lfanew)
            if f.read(4) != b"PE\x00\x00":
                return False, "Installer file is missing a valid PE signature (not a valid Windows executable)."

            expected_hex = _extract_sha256_digest(expected_sha256)
            if str(expected_sha256 or "").strip() and not expected_hex:
                return False, "Expected SHA-256 checksum is malformed."
            if expected_hex:
                f.seek(0)
                hasher = hashlib.sha256()
                while True:
                    chunk = f.read(1024 * 1024)
                    if not chunk:
                        break
                    hasher.update(chunk)
                actual_hex = hasher.hexdigest().lower()
                if not hmac.compare_digest(actual_hex, expected_hex):
                    return (
                        False,
                        f"Installer SHA-256 mismatch (expected {expected_hex[:12]}..., got {actual_hex[:12]}...).",
                    )
        return True, "Installer verified."
    except OSError as exc:
        return False, f"Could not read installer file for verification: {exc}"


def verify_installer_file(path, expected_sha256: str = "", min_bytes: int = MIN_INSTALLER_BYTES):
    """True only if path is a valid PE executable above min_bytes (and matches expected_sha256 if given)."""
    ok, _reason = verify_installer_detailed(path, expected_sha256=expected_sha256, min_bytes=min_bytes)
    return ok


def download_installer(url, dest_path, progress_cb=None, timeout=30,
                       stall_deadline_s=180, should_stop=None):
    """Stream the setup exe over HTTPS to dest_path; progress_cb(bytes_done, total_bytes, speed_bps).

    Raises ValueError for non-HTTPS URLs, TimeoutError on dead or trickle stalls,
    and InterruptedError if should_stop() returns True (partial file is removed).
    """
    import time as _time

    parsed = urllib.parse.urlparse(str(url or "").strip())
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise ValueError(f"Installer download URL must use https:// (got {url!r})")

    socket_timeout = min(30, max(5, int(stall_deadline_s)))
    if timeout and timeout > 0:
        socket_timeout = min(float(timeout), float(socket_timeout))

    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=socket_timeout) as response:
        final_url = response.geturl() or ""
        if final_url:
            final_scheme = urllib.parse.urlparse(final_url).scheme.lower()
            if final_scheme and final_scheme != "https":
                raise ValueError(f"Redirected installer URL must use https:// (got {final_url!r})")

        done = 0
        start_time = _time.monotonic()
        last_activity = start_time
        window_start = start_time
        window_bytes = 0
        try:
            raw_len = str(response.headers.get("Content-Length") or "").strip()
            try:
                total = max(0, int(raw_len)) if raw_len else 0
            except (TypeError, ValueError) as exc:
                logger.warning("Ignoring invalid Content-Length header %r: %s", raw_len, exc)
                total = 0
            with open(dest_path, "wb") as f:
                while True:
                    if should_stop is not None and should_stop():
                        raise InterruptedError("cancelled")
                    now = _time.monotonic()
                    if now - last_activity >= stall_deadline_s:
                        raise TimeoutError(
                            f"no data received for {stall_deadline_s}s (stalled connection)"
                        )
                    try:
                        chunk = response.read(65536)
                    except (TimeoutError, socket.timeout) as read_err:
                        if should_stop is not None and should_stop():
                            raise InterruptedError("cancelled") from read_err
                        now = _time.monotonic()
                        if now - last_activity >= stall_deadline_s:
                            raise TimeoutError(
                                f"no data received for {stall_deadline_s}s (stalled connection)"
                            ) from read_err
                        continue
                    if not chunk:
                        break
                    f.write(chunk)
                    done += len(chunk)
                    last_activity = _time.monotonic()

                    if stall_deadline_s > 0:
                        window_elapsed = last_activity - window_start
                        if window_elapsed >= stall_deadline_s:
                            window_speed = (done - window_bytes) / window_elapsed
                            if window_speed < MIN_TRICKLE_BPS:
                                raise TimeoutError(
                                    f"download stalled (speed below {MIN_TRICKLE_BPS} B/s over {stall_deadline_s}s)"
                                )
                            window_start = last_activity
                            window_bytes = done

                    if progress_cb:
                        elapsed = last_activity - start_time
                        speed_bps = (done / elapsed) if elapsed > 0 else 0
                        progress_cb(done, total, speed_bps)

                if total > 0 and done < total:
                    raise ConnectionError(
                        f"incomplete installer download: received {done} of {total} bytes"
                    )
        except BaseException as exc:
            try:
                if os.path.exists(dest_path):
                    os.remove(dest_path)
            except OSError:
                pass
            if should_stop is not None and should_stop():
                raise InterruptedError("cancelled") from exc
            raise
    return dest_path


def find_installed_uninstaller():
    """Path of Inno's unins000.exe beside this exe, or '' in dev/portable mode."""
    if getattr(__import__("sys"), "frozen", False):
        candidate = os.path.join(os.path.dirname(os.path.abspath(__import__("sys").executable)), "unins000.exe")
        if os.path.isfile(candidate):
            return candidate
    return ""


def get_config_dir():
    from ..config.paths import get_config_dir as _gcd
    return _gcd()
