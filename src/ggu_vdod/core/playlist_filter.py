"""Pure-Python playlist filtering, selection-range parsing, and flat extraction (zero PySide6 imports)."""

from __future__ import annotations

import math
import os
import re
import sys
from typing import Any, Callable, Literal, Sequence
import urllib.parse

from .constants import SHORTS_FILTER_MODES

ShortsFilterMode = Literal["all", "exclude_shorts", "only_shorts"]

_SHORTS_FILTER_SET = frozenset(SHORTS_FILTER_MODES)
_UNSIGNED_INT_RE = re.compile(r"^\d+$")
_SHORT_URL_HINT_RE = re.compile(r"/shorts/", re.IGNORECASE)
_IG_REEL_URL_RE = re.compile(r"(?:instagram\.com|instagr\.am)/reels?(?:/|\?|$)", re.IGNORECASE)
_IG_POST_URL_RE = re.compile(r"(?:instagram\.com|instagr\.am)/p(?:/|\?|$)", re.IGNORECASE)
_YT_HOST_RE = re.compile(r"(?:^|\.)(?:youtube\.com|youtu\.be|youtube-nocookie\.com)$", re.IGNORECASE)
_TIKTOK_HOST_RE = re.compile(r"(?:^|\.)tiktok\.com$", re.IGNORECASE)
_IG_HOST_RE = re.compile(r"(?:^|\.)(?:instagram\.com|instagr\.am)$", re.IGNORECASE)

yt_dlp = None


def normalize_shorts_filter(value: Any) -> ShortsFilterMode:
    """Validate *value* against canonical shorts filter modes, defaulting to ``'all'``."""
    if isinstance(value, str):
        candidate = value.strip().lower()
        if candidate in _SHORTS_FILTER_SET:
            return candidate  # type: ignore[return-value]
    return "all"


def load_yt_dlp():
    """Import yt-dlp lazily so core helpers stay cold-start friendly and mockable."""
    if yt_dlp is not None:
        return yt_dlp
    engine_mod = sys.modules.get("ggu_vdod.download.engine")
    if engine_mod is not None and getattr(engine_mod, "yt_dlp", None) is not None:
        return engine_mod.yt_dlp
    try:
        import yt_dlp as _yt_dlp
        return _yt_dlp
    except ImportError:
        return None


def _coerce_finite_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed):
        return None
    return parsed


def _iter_entry_urls(entry: dict[str, Any]) -> list[str]:
    urls: list[str] = []
    for key in ("webpage_url", "url", "original_url"):
        raw = entry.get(key)
        if isinstance(raw, str):
            text = raw.strip()
            if text:
                urls.append(text)
    return urls


def _matches_short_platform(entry: dict[str, Any], urls: list[str]) -> bool:
    for key in ("ie_key", "extractor", "extractor_key"):
        raw = entry.get(key)
        if isinstance(raw, str):
            lowered = raw.strip().lower()
            if "youtube" in lowered or "tiktok" in lowered:
                return True
            if "instagram" in lowered:
                # Avoid treating explicit /p/ static/regular posts as Reels unless /reel/ matches.
                if any(_IG_POST_URL_RE.search(u) for u in urls) and not any(_IG_REEL_URL_RE.search(u) for u in urls):
                    continue
                return True

    for raw_url in urls:
        if _IG_REEL_URL_RE.search(raw_url):
            return True
        try:
            host = (urllib.parse.urlsplit(raw_url).hostname or "").lower().rstrip(".")
        except ValueError:
            host = ""
        if host and (_YT_HOST_RE.search(host) or _TIKTOK_HOST_RE.search(host)):
            return True
        if host and _IG_HOST_RE.search(host) and "/reel" in raw_url.lower():
            return True
    return False


def parse_selection_range(expr: str, total: int) -> set[int]:
    """Parse 1-based inclusive range expressions (e.g. ``'1-10, 15, 5-, -3'``).

    Clamps bounds to ``[1, total]`` and ignores malformed tokens without raising.
    """
    if isinstance(total, bool):
        return set()
    try:
        total_int = int(total)
    except (TypeError, ValueError):
        return set()
    if total_int <= 0 or not isinstance(expr, str) or not expr.strip():
        return set()

    selected: set[int] = set()
    for raw_token in expr.split(","):
        token = raw_token.strip()
        if not token:
            continue

        if "-" not in token:
            if not _UNSIGNED_INT_RE.match(token):
                continue
            val = int(token)
            if 1 <= val <= total_int:
                selected.add(val)
            continue

        parts = token.split("-")
        if len(parts) != 2:
            continue
        left, right = parts[0].strip(), parts[1].strip()
        if not left and not right:
            continue

        if left:
            if not _UNSIGNED_INT_RE.match(left):
                continue
            start = int(left)
        else:
            start = 1

        if right:
            if not _UNSIGNED_INT_RE.match(right):
                continue
            end = int(right)
        else:
            end = total_int

        clamped_start = max(1, start)
        clamped_end = min(total_int, end)
        if clamped_start <= clamped_end:
            selected.update(range(clamped_start, clamped_end + 1))

    return selected


def is_short_entry(entry: dict[str, Any]) -> bool:
    """Return True when *entry* appears to be a Short, TikTok, or Instagram Reel."""
    if not isinstance(entry, dict):
        return False

    urls = _iter_entry_urls(entry)
    if any(_SHORT_URL_HINT_RE.search(u) for u in urls):
        return True

    duration = _coerce_finite_number(entry.get("duration"))
    if duration is None or not (0 < duration <= 60):
        return False

    width = _coerce_finite_number(entry.get("width"))
    height = _coerce_finite_number(entry.get("height"))
    if width is not None and height is not None and width > 0 and height > width:
        return True

    return _matches_short_platform(entry, urls)


def filter_playlist_entries(
    entries: Sequence[dict[str, Any]],
    query: str = "",
    shorts_mode: ShortsFilterMode = "all",
) -> list[dict[str, Any]]:
    """Filter playlist *entries* by case-insensitive *query* and *shorts_mode*."""
    if not entries:
        return []
    needle = str(query or "").strip().casefold()
    mode = normalize_shorts_filter(shorts_mode)

    result: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue

        if mode == "exclude_shorts" and is_short_entry(entry):
            continue
        if mode == "only_shorts" and not is_short_entry(entry):
            continue

        if needle:
            haystack_parts = (
                entry.get("title"),
                entry.get("uploader"),
                entry.get("channel"),
                entry.get("id"),
                entry.get("url"),
                entry.get("webpage_url"),
                entry.get("original_url"),
            )
            if not any(
                isinstance(val, str) and needle in val.casefold()
                for val in haystack_parts
            ):
                continue

        result.append(entry)

    return result


def _resolve_flat_entry_url(entry: dict[str, Any], playlist_url: str) -> str:
    """Resolve a usable HTTP(S) URL for a flat playlist entry when available."""
    ie_key = str(entry.get("ie_key") or "").lower()
    raw_candidates = [
        entry.get("webpage_url"),
        entry.get("original_url"),
        entry.get("url"),
    ]
    if "youtube" in ie_key and entry.get("id"):
        raw_candidates.append(entry.get("id"))

    for raw in raw_candidates:
        if not isinstance(raw, str):
            continue
        candidate = raw.strip()
        if not candidate:
            continue
        if candidate.startswith("//"):
            candidate = f"https:{candidate}"
        lower = candidate.lower()
        if lower.startswith(("http://", "https://")):
            return candidate
        parsed = urllib.parse.urlparse(candidate)
        if parsed.scheme:
            return candidate
        if "youtube" in ie_key and "/" not in candidate:
            return f"https://www.youtube.com/watch?v={candidate}"
        if candidate.startswith(("/", "./", "../")) or (
            ("/" in candidate or "." in candidate)
            and not any(ch.isspace() for ch in candidate)
        ):
            joined = urllib.parse.urljoin(playlist_url, candidate)
            if joined.lower().startswith(("http://", "https://")):
                return joined
    return ""


def fetch_flat_playlist_entries(
    url: str,
    *,
    settings: dict[str, Any] | None = None,
    playlist_end: int = 500,
    cancel_check: Callable[[], bool] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Fetch flat playlist metadata and entries without downloading media."""
    target_url = str(url or "").strip()
    if not target_url:
        return "", []
    if callable(cancel_check) and cancel_check():
        return "", []

    yt_dlp_mod = load_yt_dlp()
    if yt_dlp_mod is None:
        raise RuntimeError("yt-dlp library is missing.")

    cap = max(1, int(playlist_end or 500))
    cfg = dict(settings or {})
    ydl_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "extract_flat": "in_playlist",
        "playlistend": cap,
    }

    cookies_file = str(cfg.get("cookies_file") or "").strip()
    cookies_browser = str(cfg.get("cookies_browser") or "").strip()
    if cookies_file and os.path.exists(cookies_file):
        ydl_opts["cookiefile"] = cookies_file
    elif cookies_browser and cookies_browser not in ("None", "custom", "Custom cookies.txt file..."):
        ydl_opts["cookiesfrombrowser"] = (cookies_browser.lower(),)

    proxy = str(cfg.get("proxy") or "").strip()
    if proxy:
        ydl_opts["proxy"] = proxy

    with yt_dlp_mod.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(target_url, download=False)

    if callable(cancel_check) and cancel_check():
        return "", []
    if not isinstance(info, dict):
        return "", []

    playlist_title = str(info.get("title") or info.get("playlist_title") or "").strip()
    raw_entries = info.get("entries")
    if raw_entries is None:
        if any(info.get(k) for k in ("id", "url", "webpage_url", "title")):
            item = dict(info)
            resolved = _resolve_flat_entry_url(item, target_url)
            if resolved and not item.get("url"):
                item["url"] = resolved
            return playlist_title, [item]
        return playlist_title, []

    entries: list[dict[str, Any]] = []
    for raw_entry in raw_entries:
        if callable(cancel_check) and cancel_check():
            return "", []
        if not isinstance(raw_entry, dict):
            continue
        item = dict(raw_entry)
        resolved = _resolve_flat_entry_url(item, target_url)
        if resolved:
            if not item.get("webpage_url") and not str(item.get("url") or "").lower().startswith(("http://", "https://")):
                item["url"] = resolved
            elif not item.get("url"):
                item["url"] = resolved
        entries.append(item)
        if len(entries) >= cap:
            break

    return playlist_title, entries
