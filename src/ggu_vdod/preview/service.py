"""Media metadata retrieval shared by present and future desktop interfaces."""

import html
from itertools import islice
import json
import logging
import os
import re
import urllib.parse
import urllib.request

import yt_dlp

logger = logging.getLogger(__name__)

from ..core.constants import APP_NAME
from ..services.network import looks_like_bot_check, looks_like_cookie_database_error
from .metadata import (
    best_thumbnail_url, download_thumbnail_bytes, format_duration,
    friendly_source_name, open_url, preview_target_url, youtube_video_id,
)


class PreviewError(Exception):
    """Raised when neither extractor nor public metadata can produce a preview."""


_PASSWORD_AUTH_MODES = {"", "credentials", "local_test", "password"}
_CUSTOM_COOKIES_LABEL = "Custom cookies.txt file..."


def fetch_preview(url, browser="None", cookies_file: str | None = None, proxy=""):
    """Fetch public metadata without downloading media or expanding playlists."""
    target_url = preview_target_url(url)
    options = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "socket_timeout": 12,
        "extractor_retries": 1,
        "age_limit": 99,
    }

    try:
        from ..config.paths import get_default_qjs_path
        qjs_bin = get_default_qjs_path()
        if qjs_bin and os.path.exists(qjs_bin):
            options["js_runtimes"] = {"quickjs": {"path": qjs_bin}}
    except Exception as exc:
        logger.debug("QuickJS runtime lookup failed for preview: %s", exc)

    options["remote_components"] = ["ejs:github"]

    extractor_args = {}
    try:
        from yt_dlp.networking.impersonate import ImpersonateTarget
        target = ImpersonateTarget.from_str("chrome")
        options["impersonate"] = target
        extractor_args["generic"] = ["impersonate"]
    except Exception as exc:
        logger.debug("Browser TLS impersonation unavailable for preview: %s", exc)
    if extractor_args:
        options["extractor_args"] = extractor_args

    try:
        parsed_domain = urllib.parse.urlparse(target_url).netloc
        if parsed_domain:
            from ..auth.manager import AuthManager
            session = AuthManager.resolve_domain_session(parsed_domain)
            auth_mode = str((session or {}).get("auth_mode") or "credentials").strip().casefold()
            if (
                session
                and auth_mode in _PASSWORD_AUTH_MODES
                and session.get("account_label")
                and session.get("secret")
            ):
                options["username"] = session["account_label"]
                options["password"] = session["secret"]
    except Exception as exc:
        logger.warning("Failed resolving domain session for preview: %s", exc)

    cookies_file = (cookies_file or "").strip()
    has_browser_cookies = bool(browser and browser not in ("None", _CUSTOM_COOKIES_LABEL))
    if cookies_file:
        options["cookiefile"] = cookies_file
    elif has_browser_cookies:
        options["cookiesfrombrowser"] = (browser.lower(), None, None, None)
    if proxy:
        options["proxy"] = proxy

    try:
        with yt_dlp.YoutubeDL(options) as downloader:
            info = downloader.extract_info(target_url, download=False)
    except Exception as error:
        final_error = error
        active_opts = options
        # Fallback 1: Retry without impersonate if TLS/curl_cffi connect error occurs
        if "impersonate" in options:
            clean_opts = dict(options)
            clean_opts.pop("impersonate", None)
            clean_opts.pop("extractor_args", None)
            active_opts = clean_opts
            try:
                with yt_dlp.YoutubeDL(clean_opts) as downloader:
                    info = downloader.extract_info(target_url, download=False)
                    final_error = None
            except Exception as retry_err:
                final_error = retry_err

        if final_error is not None and not has_browser_cookies and not cookies_file and looks_like_bot_check(final_error):
            # Retry with alternate YouTube clients using active_opts so stripped impersonation stays disabled.
            alt_opts = dict(active_opts)
            alt_args = dict(alt_opts.get("extractor_args") or {})
            yt_args = dict(alt_args.get("youtube") or {})
            yt_args["player_client"] = ["visionos", "web"]
            alt_args["youtube"] = yt_args
            alt_opts["extractor_args"] = alt_args
            try:
                with yt_dlp.YoutubeDL(alt_opts) as downloader:
                    info = downloader.extract_info(target_url, download=False)
                final_error = None
            except Exception as retry_err:
                final_error = retry_err

        if final_error is not None and has_browser_cookies and looks_like_cookie_database_error(final_error):
            stripped_opts = dict(active_opts)
            stripped_opts.pop("cookiesfrombrowser", None)
            stripped_opts.pop("impersonate", None)
            # Also remove stale generic impersonation extractor args.
            ea = stripped_opts.get("extractor_args")
            if isinstance(ea, dict) and "generic" in ea:
                ea = dict(ea)
                ea.pop("generic", None)
                if ea:
                    stripped_opts["extractor_args"] = ea
                else:
                    stripped_opts.pop("extractor_args", None)
            try:
                with yt_dlp.YoutubeDL(stripped_opts) as downloader:
                    info = downloader.extract_info(target_url, download=False)
                    final_error = None
            except Exception as retry_error:
                final_error = retry_error

        if final_error is not None:
            public_preview = get_public_title_preview(target_url, proxy=proxy)
            if public_preview:
                return public_preview
            raise PreviewError(str(final_error)) from final_error

    if not isinstance(info, dict):
        raise PreviewError("No preview metadata returned.")

    is_playlist = False
    playlist_title = ""
    playlist_count = 0
    if info.get("_type") == "playlist":
        is_playlist = True
        playlist_title = str(info.get("title") or info.get("playlist_title") or "").strip()
        raw_entries = info.get("entries") or []
        entries = [entry for entry in islice(raw_entries, 100) if entry]
        playlist_count = int(info.get("playlist_count") or len(entries) or 0)
        selected_video_id = youtube_video_id(url)
        matched = next(
            (
                entry for entry in entries
                if not selected_video_id or entry.get("id") == selected_video_id
            ),
            None,
        )
        if matched is not None:
            info = matched
        elif entries:
            info = entries[0]

    thumbnail_url = best_thumbnail_url(info, proxy=proxy)
    thumbnail_data = download_thumbnail_bytes(thumbnail_url, proxy=proxy)
    height = info.get("height")
    abr = info.get("abr")
    resolution = info.get("resolution") or (f"{height}p" if height else "")
    if not resolution and abr:
        resolution = f"{abr:.0f} kbps"
    result = {
        "title": info.get("title") or "Untitled media",
        "details": "  •  ".join(filter(None, [
            info.get("uploader") or info.get("channel"),
            format_duration(info.get("duration")),
            resolution,
        ])) or "Metadata available",
        "thumbnail_data": thumbnail_data,
        "thumbnail_url": thumbnail_url,
        "source": friendly_source_name(info.get("extractor_key") or info.get("extractor")),
    }
    if is_playlist:
        result["is_playlist"] = True
        result["playlist_title"] = playlist_title
        result["playlist_count"] = playlist_count
    return result


def get_public_title_preview(url, proxy=""):
    """Retrieve public oEmbed/Open Graph metadata without bypassing access checks."""
    title = ""
    uploader = ""
    thumbnail_url = ""
    source = ""
    try:
        host = urllib.parse.urlsplit(url).netloc.casefold().split(":")[0]
        source = host.removeprefix("www.")
        if host in {
            "youtube.com",
            "www.youtube.com",
            "m.youtube.com",
            "music.youtube.com",
            "youtube-nocookie.com",
            "www.youtube-nocookie.com",
            "youtu.be",
            "www.youtu.be",
        }:
            oembed_url = "https://www.youtube.com/oembed?" + urllib.parse.urlencode({
                "url": url,
                "format": "json",
            })
            request = urllib.request.Request(oembed_url, headers={"User-Agent": APP_NAME})
            with open_url(request, timeout=8, proxy=proxy) as response:
                oembed = json.loads(response.read(512 * 1024).decode("utf-8", errors="replace"))
            title = str(oembed.get("title") or "").strip()
            uploader = str(oembed.get("author_name") or "").strip()
            thumbnail_url = str(oembed.get("thumbnail_url") or "").strip()
    except Exception as exc:
        logger.debug("YouTube oEmbed preview lookup failed for %s: %s", url, exc)

    if not title:
        try:
            request = urllib.request.Request(url, headers={
                "User-Agent": f"Mozilla/5.0 ({APP_NAME} public title preview)",
                "Accept": "text/html,application/xhtml+xml",
            })
            with open_url(request, timeout=8, proxy=proxy) as response:
                headers = getattr(response, "headers", None)
                content_type = str(headers.get("Content-Type") or "").casefold() if headers is not None else ""
                if content_type and not (
                    "text/html" in content_type or "application/xhtml+xml" in content_type
                ):
                    return None
                page = response.read(1024 * 1024).decode("utf-8", errors="replace")
            metadata = {}
            for tag in re.findall(r"<meta\b[^>]*>", page, flags=re.IGNORECASE):
                attributes = {
                    name.casefold(): value
                    for name, value in re.findall(r'''([:\w-]+)\s*=\s*["']([^"']*)["']''', tag)
                }
                key = (attributes.get("property") or attributes.get("name") or "").casefold()
                value = attributes.get("content") or ""
                if key and value:
                    metadata[key] = html.unescape(value).strip()
            title = metadata.get("og:title") or metadata.get("twitter:title") or ""
            uploader = metadata.get("og:site_name") or ""
            thumbnail_url = metadata.get("og:image") or metadata.get("twitter:image") or thumbnail_url
            if not title:
                match = re.search(r"<title[^>]*>(.*?)</title>", page, flags=re.IGNORECASE | re.DOTALL)
                if match:
                    title = html.unescape(re.sub(r"<[^>]+>", "", match.group(1))).strip()
        except Exception as exc:
            logger.warning("Public HTML title preview failed for %s: %s", url, exc)
            return None

    title = re.sub(r"\s+", " ", title).strip()
    if not title:
        return None
    return {
        "title": title,
        "details": "  •  ".join(filter(None, [uploader, "Public page metadata only"])),
        "thumbnail_data": download_thumbnail_bytes(thumbnail_url, proxy=proxy),
        "thumbnail_url": thumbnail_url,
        "source": friendly_source_name(source),
        "status": "Title preview only — sign-in or age verification may be required to download.",
    }
