"""3-Tier image & RAW media extractor (gallery-dl -> Smart HTML Scrape -> yt-dlp fallback)."""

from __future__ import annotations

from html.parser import HTMLParser
import importlib.util
import json
import logging
import os
from pathlib import Path
import re
import shutil
import ssl
import subprocess
import sys
import threading
from typing import Any, Callable, Sequence
from urllib.parse import quote, unquote, urljoin, urlsplit
import urllib.error
import urllib.request
import uuid

from ..auth.sanitizer import sanitize_log_text
from ..config.paths import get_default_gallery_dl_path
from ..core.cache_policy import get_cache_policy
from .cdn_unresizer import (
    _DEFAULT_USER_AGENT,
    resolve_best_image_url,
    upgrade_cdn_url,
    verify_url_head,
)
from .models import (
    IMAGE_EXTENSIONS,
    RAW_IMAGE_EXTENSIONS,
    ImageAsset,
    ImageDownloadOptions,
    coerce_options,
    extract_domain,
    extract_ext_from_url,
    normalize_image_ext,
    sanitize_filename,
)

logger = logging.getLogger(__name__)

_TRACKER_NAME_HINTS: frozenset[str] = frozenset(
    {
        "pixel.gif",
        "spacer.gif",
        "blank.gif",
        "1x1.gif",
        "1x1.png",
        "transparent.gif",
        "clear.gif",
    }
)
_SRCSET_ENTRY_RE = re.compile(
    r"(?:^|,\s*)([^\s,][^\s]*?(?:,[^\s,]+)*?)(?:\s+(\d+(?:\.\d+)?[wx]))?(?=\s*(?:,|$))",
    re.IGNORECASE,
)
_META_IMAGE_KEYS: frozenset[str] = frozenset(
    {
        "og:image",
        "og:image:url",
        "og:image:secure_url",
        "twitter:image",
        "twitter:image:src",
        "image",
        "thumbnail",
    }
)
_IMG_ATTR_CANDIDATES: tuple[str, ...] = (
    "data-orig-file",
    "data-large-file",
    "data-full-src",
    "data-full-url",
    "data-highres",
    "data-zoom-image",
    "data-original",
    "data-lazy-src",
    "data-src",
    "src",
)
_SRCSET_ATTR_CANDIDATES: tuple[str, ...] = ("data-srcset", "srcset")
_CSS_BG_URL_RE = re.compile(
    r"background(?:-image)?\s*:[^;]*?\burl\(\s*(['\"]?)(.+?)\1\s*\)",
    re.IGNORECASE,
)
_SPRITE_HINTS: tuple[str, ...] = (
    "sprite",
    "spacer",
    "pixel",
    "blank",
    "1x1",
    "favicon",
    "transparent",
)
_ARTSTATION_ARTWORK_RE = re.compile(
    r"^https?://(?:(?:www\.)?artstation\.com/artwork|[A-Za-z0-9_-]+\.artstation\.com/projects)/([A-Za-z0-9_-]+)(?:[/?#].*)?$",
    re.IGNORECASE,
)
_WIKIMEDIA_FILE_RE = re.compile(
    r"^https?://([a-z0-9-]+\.(?:wikimedia|wikipedia)\.org)/wiki/((?:File|Image):[^?#]+)$",
    re.IGNORECASE,
)
_PIXIV_ARTWORK_RE = re.compile(
    r"^https?://(?:www\.)?pixiv\.net/(?:[a-z]{2}/)?artworks/(\d+)(?:[/?#].*)?$",
    re.IGNORECASE,
)
_NON_DIRECT_PAGE_PATH_MARKERS: tuple[str, ...] = (
    "/wiki/file:",
    "/wiki/image:",
    "/wiki/special:",
    "/photos/",
    "/artworks/",
    "/posts/",
    "/gallery/",
    "/projects/",
)
_HTTP_STATUS_PHRASE_RE = re.compile(r"\b(401|403|404|410|429|451|500|502|503|504)\b")

_SCAN_ERROR_TLS = threading.local()


class ImageExtractionError(RuntimeError):
    """Raised when image scanning fails due to an HTTP, site, or network error."""

    def __init__(self, message: str, *, status_code: int | None = None, url: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.url = url


def _push_scan_error_collector() -> list[tuple[int, str]]:
    stack = getattr(_SCAN_ERROR_TLS, "stack", None)
    if stack is None:
        stack = []
        _SCAN_ERROR_TLS.stack = stack
    bucket: list[tuple[int, str]] = []
    stack.append(bucket)
    return bucket


def _pop_scan_error_collector() -> None:
    stack = getattr(_SCAN_ERROR_TLS, "stack", None)
    if stack:
        stack.pop()


def _record_scan_error(message: str, *, priority: int = 10) -> None:
    cleaned = sanitize_log_text(str(message or "")).strip()
    if not cleaned:
        return
    stack = getattr(_SCAN_ERROR_TLS, "stack", None)
    if stack:
        stack[-1].append((priority, cleaned))


def _default_referer(url: str) -> str:
    try:
        parts = urlsplit(str(url or "").strip())
        if parts.scheme and parts.netloc:
            return f"{parts.scheme}://{parts.netloc}/"
    except ValueError:
        pass
    return str(url or "").strip()


def _build_browser_headers(
    url: str,
    options: ImageDownloadOptions,
    *,
    accept: str = "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    referer: str = "",
    is_json: bool = False,
) -> dict[str, str]:
    """Construct realistic browser request headers for smart-scrape and API requests."""
    headers: dict[str, str] = {
        "User-Agent": options.user_agent or _DEFAULT_USER_AGENT,
        "Accept": accept,
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": referer or _default_referer(url),
        "Sec-Fetch-Dest": "empty" if is_json else "document",
        "Sec-Fetch-Mode": "cors" if is_json else "navigate",
        "Sec-Fetch-Site": "same-origin" if is_json else "none",
    }
    if not is_json:
        headers["Upgrade-Insecure-Requests"] = "1"
    if options.headers:
        headers.update({str(k): str(v) for k, v in options.headers.items() if k and v is not None})
    return headers


def _is_probable_webpage_url(url: str) -> bool:
    """Return True when *url* matches a known webpage/gallery pattern rather than a direct image file."""
    try:
        parts = urlsplit(str(url or "").strip())
    except ValueError:
        return True
    path_low = unquote(parts.path or "").lower()
    if any(marker in path_low for marker in _NON_DIRECT_PAGE_PATH_MARKERS):
        return True
    return False


def _format_http_exception(exc: Exception, url: str = "") -> str:
    """Extract a concise, human-readable HTTP/site error reason from an exception."""
    resp = getattr(exc, "response", None)
    if resp is not None and getattr(resp, "status_code", None) is not None:
        code = int(resp.status_code)
        reason = str(getattr(resp, "reason_phrase", "") or getattr(resp, "reason", "") or "").strip()
        if not reason:
            reason = {
                401: "Unauthorized",
                403: "Forbidden",
                404: "Not Found",
                410: "Gone",
                429: "Too Many Requests",
                451: "Unavailable For Legal Reasons",
                500: "Internal Server Error",
                502: "Bad Gateway",
                503: "Service Unavailable",
                504: "Gateway Timeout",
            }.get(code, "HTTP Error")
        hdrs = getattr(resp, "headers", None) or {}
        server_hdr = str(hdrs.get("server") or hdrs.get("Server") or "").lower()
        cf_ray = hdrs.get("cf-ray") or hdrs.get("CF-Ray")
        body_snippet = ""
        try:
            body_snippet = str(getattr(resp, "text", "") or "")[:512].lower()
        except Exception:
            body_snippet = ""
        if code == 403 and ("cloudflare" in server_hdr or cf_ray):
            return f"{code} {reason} (Cloudflare anti-bot challenge)"
        if code in (401, 403) and "anubis" in body_snippet:
            return f"{code} {reason} (anti-bot challenge)"
        if code in (401, 403) and "unsplash.com" in str(url or "").lower():
            return f"{code} {reason} (Unsplash auth/anti-bot block)"
        return f"{code} {reason}"
    if isinstance(exc, urllib.error.HTTPError):
        reason = str(getattr(exc, "reason", "") or "HTTP Error").strip()
        return f"{exc.code} {reason}"
    msg = sanitize_log_text(str(exc) or type(exc).__name__).strip()
    return msg or type(exc).__name__


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def detect_image_engines() -> dict[str, bool]:
    """Detect available image extraction, transport, and processing backends."""
    has_gdl = bool(get_default_gallery_dl_path()) or (
        not getattr(sys, "frozen", False) and _has_module("gallery_dl")
    )
    return {
        "gallery_dl": has_gdl,
        "httpx": _has_module("httpx"),
        "curl_cffi": _has_module("curl_cffi"),
        "yt_dlp": _has_module("yt_dlp"),
        "pillow": _has_module("PIL"),
    }


def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("Image extraction cancelled")


def _emit_log(log_cb: Callable[[str], None] | None, message: str) -> None:
    if log_cb is not None:
        try:
            log_cb(message)
        except Exception:
            pass
    logger.debug("%s", message)


def _stage_cookiefile(cookies_file: str) -> tuple[str, bool]:
    """Stage user cookies inside ``get_cache_policy().get_temp_dir('ggu_img_')``.

    Returns ``(staged_path, should_delete_after_use)``.
    """
    if not cookies_file or not os.path.exists(cookies_file):
        return "", False
    policy = get_cache_policy()
    try:
        tmp_dir = Path(policy.get_temp_dir("ggu_img_"))
        tmp_dir.mkdir(parents=True, exist_ok=True)
        staged = tmp_dir / f"cookies_{os.getpid()}_{uuid.uuid4().hex[:8]}.txt"
        shutil.copy2(cookies_file, staged)
        return str(staged), True
    except OSError:
        return cookies_file, False


def _cleanup_staged_cookiefile(path: str, should_delete: bool) -> None:
    if should_delete and path:
        try:
            Path(path).unlink(missing_ok=True)
        except OSError:
            pass


def _parse_int_dim(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value))
    m = re.search(r"(\d+)", str(value))
    return max(0, int(m.group(1))) if m else 0


def _pick_best_from_srcset(srcset_val: str) -> str:
    """Select the highest-resolution candidate URL from a ``srcset`` attribute."""
    raw = str(srcset_val or "").strip()
    if not raw:
        return ""

    # Split robustly when URLs contain commas (e.g. Cloudinary transforms)
    tokens = re.split(r",\s+(?=(?:https?://|//|/|\.\.?/|data:|[A-Za-z0-9_.-]+/))", raw)
    if len(tokens) == 1 and "," in raw:
        # Fallback simple split when entries are `url 1x,url 2x` without space after comma
        alt_tokens = re.split(r"(?<=[wx]),\s*", raw, flags=re.IGNORECASE)
        if len(alt_tokens) > 1:
            tokens = alt_tokens

    best_url = ""
    best_score = -1.0
    for token in tokens:
        part = token.strip()
        if not part:
            continue
        pieces = part.rsplit(None, 1)
        if len(pieces) == 2 and re.match(r"^\d+(?:\.\d+)?[wx]$", pieces[1], re.IGNORECASE):
            cand_url = pieces[0].strip()
            desc = pieces[1].lower()
            try:
                val = float(desc[:-1])
                score = val if desc.endswith("w") else val * 1000.0
            except ValueError:
                score = 1.0
        else:
            cand_url = part
            score = 1.0
        if cand_url and score >= best_score:
            best_score = score
            best_url = cand_url
    return best_url


def _is_valid_http_image_candidate(url: str, width: int = 0, height: int = 0) -> bool:
    raw = str(url or "").strip()
    if not raw:
        return False
    lower = raw.lower()
    if lower.startswith(("data:", "blob:", "javascript:", "mailto:", "#")):
        return False
    if 0 < width <= 32 and 0 < height <= 32:
        return False
    try:
        parts = urlsplit(raw)
    except ValueError:
        return False
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return False
    base = Path(parts.path or "").name.lower()
    if base in _TRACKER_NAME_HINTS or any(hint in base for hint in _SPRITE_HINTS):
        return False
    return True


def _extract_json_ld_urls(payload: Any, results: list[tuple[str, str, int, int]]) -> None:
    """Recursively collect image URLs from parsed JSON-LD structures."""
    if isinstance(payload, str):
        cand = payload.strip()
        if cand:
            results.append((cand, "", 0, 0))
        return
    if isinstance(payload, list):
        for item in payload:
            _extract_json_ld_urls(item, results)
        return
    if not isinstance(payload, dict):
        return

    obj_type = str(payload.get("@type") or "").lower()
    if obj_type == "imageobject":
        for key in ("contentUrl", "url", "thumbnailUrl"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                w = _parse_int_dim(payload.get("width"))
                h = _parse_int_dim(payload.get("height"))
                title = str(payload.get("name") or payload.get("caption") or "").strip()
                results.append((val.strip(), title, w, h))

    for key in ("image", "contentUrl", "thumbnailUrl", "associatedMedia", "logo"):
        if key in payload:
            val = payload[key]
            if isinstance(val, str) and val.strip():
                results.append((val.strip(), str(payload.get("name") or payload.get("headline") or ""), 0, 0))
            elif isinstance(val, (dict, list)):
                _extract_json_ld_urls(val, results)

    for key, val in payload.items():
        if key not in {"image", "contentUrl", "thumbnailUrl", "associatedMedia", "logo"}:
            if isinstance(val, (dict, list)):
                _extract_json_ld_urls(val, results)


class _SmartImageHTMLParser(HTMLParser):
    """Zero-dependency HTML parser for images, srcset, picture, meta tags, JSON-LD, and RAW links."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.base_href: str = ""
        self.page_title: str = ""
        self._in_title: bool = False
        self._in_json_ld: bool = False
        self._title_chunks: list[str] = []
        self._json_ld_chunks: list[str] = []
        self.candidates: list[dict[str, Any]] = []
        self.json_ld_blobs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): (v or "").strip() for k, v in attrs if k}

        if tag_l == "base" and attr_map.get("href") and not self.base_href:
            self.base_href = attr_map["href"]
            return

        if tag_l == "title":
            self._in_title = True
            return

        if tag_l == "script":
            stype = attr_map.get("type", "").lower()
            if "ld+json" in stype:
                self._in_json_ld = True
                self._json_ld_chunks.clear()
            return

        if tag_l == "meta":
            key = (attr_map.get("property") or attr_map.get("name") or attr_map.get("itemprop") or "").lower()
            content = attr_map.get("content") or ""
            if key in _META_IMAGE_KEYS and content:
                self.candidates.append({"url": content, "title": "", "width": 0, "height": 0, "source": f"meta:{key}"})
            return

        if tag_l == "link":
            rel = attr_map.get("rel", "").lower()
            as_attr = attr_map.get("as", "").lower()
            href = attr_map.get("href") or ""
            if href and (rel == "image_src" or ("preload" in rel and as_attr == "image")):
                self.candidates.append({"url": href, "title": "", "width": 0, "height": 0, "source": "link"})
            return

        if tag_l == "source":
            for s_attr in _SRCSET_ATTR_CANDIDATES:
                if attr_map.get(s_attr):
                    picked = _pick_best_from_srcset(attr_map[s_attr])
                    if picked:
                        self.candidates.append({"url": picked, "title": "", "width": 0, "height": 0, "source": "picture:source"})
                        return
            if attr_map.get("src"):
                self.candidates.append({"url": attr_map["src"], "title": "", "width": 0, "height": 0, "source": "picture:source"})
            return

        if tag_l == "img":
            w = _parse_int_dim(attr_map.get("width"))
            h = _parse_int_dim(attr_map.get("height"))
            alt = attr_map.get("alt") or attr_map.get("title") or ""
            best_url = ""
            for s_attr in _SRCSET_ATTR_CANDIDATES:
                if attr_map.get(s_attr):
                    best_url = _pick_best_from_srcset(attr_map[s_attr])
                    if best_url:
                        break
            if not best_url:
                for i_attr in _IMG_ATTR_CANDIDATES:
                    if attr_map.get(i_attr):
                        best_url = attr_map[i_attr]
                        break
            if best_url:
                self.candidates.append({"url": best_url, "title": alt, "width": w, "height": h, "source": "img"})
            return

        if tag_l == "a" and attr_map.get("href"):
            href = attr_map["href"]
            ext = extract_ext_from_url(href)
            if ext in IMAGE_EXTENSIONS:
                title = attr_map.get("title") or attr_map.get("download") or ""
                self.candidates.append({"url": href, "title": title, "width": 0, "height": 0, "source": "anchor"})

        style_val = attr_map.get("style") or ""
        if style_val and "url(" in style_val.lower():
            for _quote, bg_url in _CSS_BG_URL_RE.findall(style_val):
                cleaned_bg = bg_url.strip()
                if cleaned_bg:
                    self.candidates.append(
                        {
                            "url": cleaned_bg,
                            "title": attr_map.get("aria-label") or attr_map.get("title") or "",
                            "width": _parse_int_dim(attr_map.get("width")),
                            "height": _parse_int_dim(attr_map.get("height")),
                            "source": "css-background",
                        }
                    )

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l == "title" and self._in_title:
            self._in_title = False
            self.page_title = "".join(self._title_chunks).strip()
        elif tag_l == "script" and self._in_json_ld:
            self._in_json_ld = False
            blob = "".join(self._json_ld_chunks).strip()
            if blob:
                self.json_ld_blobs.append(blob)
            self._json_ld_chunks.clear()

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_chunks.append(data)
        elif self._in_json_ld:
            self._json_ld_chunks.append(data)


def parse_html_images(
    html_text: str,
    base_url: str,
    *,
    upgrade_cdn: bool = True,
    include_raw: bool = True,
    allow_svg: bool = False,
    max_assets: int = 200,
) -> list[ImageAsset]:
    """Parse HTML text for image/RAW candidates and return deduplicated :class:`ImageAsset` items."""
    parser = _SmartImageHTMLParser()
    try:
        parser.feed(html_text or "")
        parser.close()
    except Exception as exc:
        logger.debug("HTML parse warning for %s: %s", base_url, exc)

    effective_base = urljoin(base_url, parser.base_href) if parser.base_href else base_url
    gallery_name = sanitize_filename(parser.page_title, fallback="") if parser.page_title else ""

    raw_candidates = list(parser.candidates)
    for blob in parser.json_ld_blobs:
        try:
            parsed = json.loads(blob)
        except Exception:
            continue
        ld_urls: list[tuple[str, str, int, int]] = []
        _extract_json_ld_urls(parsed, ld_urls)
        for u, title, w, h in ld_urls:
            raw_candidates.append({"url": u, "title": title, "width": w, "height": h, "source": "json-ld"})

    assets: list[ImageAsset] = []
    seen_urls: set[str] = set()
    source_domain = extract_domain(base_url)

    for item in raw_candidates:
        resolved = urljoin(effective_base, str(item.get("url") or "").strip())
        w = int(item.get("width") or 0)
        h = int(item.get("height") or 0)
        if not _is_valid_http_image_candidate(resolved, width=w, height=h):
            continue

        upgraded = upgrade_cdn_url(resolved) if upgrade_cdn else resolved
        ext = extract_ext_from_url(upgraded) or extract_ext_from_url(resolved)
        if not allow_svg and ext == "svg":
            continue
        if not include_raw and ext in RAW_IMAGE_EXTENSIONS:
            continue
        if upgraded in seen_urls:
            continue
        seen_urls.add(upgraded)

        assets.append(
            ImageAsset(
                url=upgraded,
                original_url=resolved,
                source_url=base_url,
                title=str(item.get("title") or "").strip(),
                ext=ext,
                width=w,
                height=h,
                thumbnail_url=resolved if resolved != upgraded else "",
                domain=extract_domain(upgraded) or source_domain,
                gallery_name=gallery_name,
                engine="smart-scrape",
                tier=2,
                headers={"Referer": base_url},
                metadata={"discovery": item.get("source", "html")},
            )
        )
        if len(assets) >= max_assets:
            break

    return assets


def _extract_status_code_from_exc(exc: Exception) -> int | None:
    resp = getattr(exc, "response", None)
    if resp is not None and getattr(resp, "status_code", None) is not None:
        return int(resp.status_code)
    if isinstance(exc, urllib.error.HTTPError):
        return int(exc.code)
    return None


def _fetch_html_sync(url: str, options: ImageDownloadOptions) -> tuple[str, str, str]:
    """Fetch *url* returning ``(final_url, content_type, text_or_empty)``."""
    headers = _build_browser_headers(url, options)
    last_exc: Exception | None = None
    tried_modern_client = False

    if _has_module("httpx"):
        import httpx

        tried_modern_client = True
        try:
            with httpx.Client(
                http2=_has_module("h2"),
                follow_redirects=True,
                timeout=options.timeout_seconds,
                verify=options.verify_ssl,
                headers=headers,
            ) as client:
                resp = client.get(url)
                resp.raise_for_status()
                ctype = str(resp.headers.get("content-type") or "").lower()
                text = resp.text if "image/" not in ctype else ""
                return str(resp.url), ctype, text
        except httpx.HTTPStatusError as exc:
            last_exc = exc
            # Retry anti-bot / Cloudflare / Anubis blocks with curl_cffi TLS impersonation if available.
            if exc.response.status_code not in (401, 403, 429, 503) or not _has_module("curl_cffi"):
                raise ImageExtractionError(
                    _format_http_exception(exc, url),
                    status_code=exc.response.status_code,
                    url=url,
                ) from exc
        except Exception as exc:
            last_exc = exc
            if not _has_module("curl_cffi"):
                raise ImageExtractionError(_format_http_exception(exc, url), url=url) from exc

    if _has_module("curl_cffi"):
        tried_modern_client = True
        try:
            from curl_cffi import requests as cf_requests

            try:
                resp = cf_requests.get(
                    url,
                    headers=headers,
                    timeout=options.timeout_seconds,
                    allow_redirects=True,
                    verify=options.verify_ssl,
                    impersonate="chrome131",
                )
            except Exception as imp_exc:
                if "impersonate" not in str(imp_exc).lower():
                    raise
                resp = cf_requests.get(
                    url,
                    headers=headers,
                    timeout=options.timeout_seconds,
                    allow_redirects=True,
                    verify=options.verify_ssl,
                    impersonate="chrome",
                )
            resp.raise_for_status()
            ctype = str(resp.headers.get("content-type") or "").lower()
            text = resp.text if "image/" not in ctype else ""
            return str(getattr(resp, "url", url) or url), ctype, text
        except Exception as exc:
            logger.debug("curl_cffi HTML fetch failed for %s: %s", url, exc)
            last_exc = exc
            raise ImageExtractionError(
                _format_http_exception(exc, url),
                status_code=_extract_status_code_from_exc(exc),
                url=url,
            ) from exc

    if tried_modern_client and last_exc is not None:
        raise ImageExtractionError(
            _format_http_exception(last_exc, url),
            status_code=_extract_status_code_from_exc(last_exc),
            url=url,
        ) from last_exc

    ctx = None if options.verify_ssl else ssl._create_unverified_context()
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=options.timeout_seconds, context=ctx) as resp:
            ctype = str(resp.headers.get("Content-Type") or "").lower()
            final_url = str(resp.geturl() or url)
            if "image/" in ctype:
                return final_url, ctype, ""
            charset = resp.headers.get_content_charset() or "utf-8"
            raw = resp.read(4 * 1024 * 1024)
            return final_url, ctype, raw.decode(charset, errors="replace")
    except Exception as exc:
        raise ImageExtractionError(
            _format_http_exception(exc, url),
            status_code=_extract_status_code_from_exc(exc),
            url=url,
        ) from exc


def _fetch_json_sync(url: str, options: ImageDownloadOptions, *, referer: str = "") -> Any:
    """Fetch a JSON endpoint with realistic browser headers and TLS impersonation fallback."""
    headers = _build_browser_headers(
        url,
        options,
        accept="application/json,text/plain,*/*",
        referer=referer,
        is_json=True,
    )
    last_exc: Exception | None = None

    if _has_module("curl_cffi"):
        try:
            from curl_cffi import requests as cf_requests

            resp = None
            last_cf_exc: Exception | None = None
            for imp in ("chrome131", "safari"):
                try:
                    candidate = cf_requests.get(
                        url,
                        headers=headers,
                        timeout=options.timeout_seconds,
                        allow_redirects=True,
                        verify=options.verify_ssl,
                        impersonate=imp,
                    )
                    candidate.raise_for_status()
                    resp = candidate
                    break
                except Exception as cf_exc:
                    last_cf_exc = cf_exc
                    status = _extract_status_code_from_exc(cf_exc)
                    if status in (401, 403) or "impersonate" in str(cf_exc).lower():
                        continue
                    raise
            if resp is None and last_cf_exc is not None:
                raise last_cf_exc
            return resp.json()
        except Exception as exc:
            last_exc = exc
            status = _extract_status_code_from_exc(exc)
            if status in (401, 403, 404, 410, 429):
                raise ImageExtractionError(
                    _format_http_exception(exc, url),
                    status_code=status,
                    url=url,
                ) from exc

    if _has_module("httpx"):
        import httpx

        try:
            with httpx.Client(
                http2=_has_module("h2"),
                follow_redirects=True,
                timeout=options.timeout_seconds,
                verify=options.verify_ssl,
                headers=headers,
            ) as client:
                resp = client.get(url)
                resp.raise_for_status()
                return resp.json()
        except Exception as exc:
            last_exc = exc
            raise ImageExtractionError(
                _format_http_exception(exc, url),
                status_code=_extract_status_code_from_exc(exc),
                url=url,
            ) from exc

    if last_exc is not None:
        raise ImageExtractionError(
            _format_http_exception(last_exc, url),
            status_code=_extract_status_code_from_exc(last_exc),
            url=url,
        ) from last_exc

    ctx = None if options.verify_ssl else ssl._create_unverified_context()
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=options.timeout_seconds, context=ctx) as resp:
            charset = resp.headers.get_content_charset() or "utf-8"
            raw = resp.read(4 * 1024 * 1024)
            return json.loads(raw.decode(charset, errors="replace"))
    except Exception as exc:
        raise ImageExtractionError(
            _format_http_exception(exc, url),
            status_code=_extract_status_code_from_exc(exc),
            url=url,
        ) from exc


def _extract_artstation_artwork(
    url: str,
    options: ImageDownloadOptions,
    cancel_event: threading.Event | None,
    log_cb: Callable[[str], None] | None,
) -> list[ImageAsset]:
    """Resolve ArtStation artwork URLs via ``https://www.artstation.com/projects/<hash>.json``."""
    m = _ARTSTATION_ARTWORK_RE.match(str(url or "").strip())
    if not m:
        return []
    _check_cancelled(cancel_event)

    artwork_hash = m.group(1)
    api_url = f"https://www.artstation.com/projects/{artwork_hash}.json"
    _emit_log(log_cb, f"[artstation] Resolving artwork {artwork_hash} via {api_url}")
    try:
        payload = _fetch_json_sync(
            api_url,
            options,
            referer=f"https://www.artstation.com/artwork/{artwork_hash}",
        )
    except InterruptedError:
        raise
    except Exception as exc:
        reason = _format_http_exception(exc, api_url)
        _emit_log(log_cb, f"[artstation] Failed resolving {artwork_hash}: {reason}")
        _record_scan_error(reason, priority=100)
        return []

    if not isinstance(payload, dict):
        return []

    raw_title = str(payload.get("title") or "").strip()
    gallery_name = sanitize_filename(raw_title, fallback="") if raw_title else ""
    user_meta = payload.get("user") if isinstance(payload.get("user"), dict) else {}
    artist_name = str(user_meta.get("full_name") or user_meta.get("username") or "").strip()
    permalink = str(payload.get("permalink") or url).strip() or url
    cover_url = str(payload.get("cover_url") or "").strip()

    assets: list[ImageAsset] = []
    seen_urls: set[str] = set()

    for item in payload.get("assets") or []:
        _check_cancelled(cancel_event)
        if not isinstance(item, dict):
            continue
        asset_type = str(item.get("asset_type") or "image").strip().lower()
        has_image = bool(item.get("has_image", True))
        raw_img = str(item.get("image_url") or "").strip()
        if not raw_img or (asset_type not in {"", "image", "cover"} and not has_image):
            continue
        if not _is_valid_http_image_candidate(raw_img):
            continue

        upgraded = upgrade_cdn_url(raw_img) if options.upgrade_cdn_urls else raw_img
        ext = extract_ext_from_url(upgraded) or extract_ext_from_url(raw_img) or "jpg"
        if not options.include_raw and ext in RAW_IMAGE_EXTENSIONS:
            continue
        if upgraded in seen_urls:
            continue
        seen_urls.add(upgraded)

        thumb_url = str(
            item.get("thumbnail_url")
            or item.get("smaller_square_image_url")
            or ""
        ).strip()
        if not thumb_url and raw_img != upgraded:
            thumb_url = raw_img

        item_title = str(item.get("title") or item.get("title_formatted") or raw_title).strip()
        assets.append(
            ImageAsset(
                url=upgraded,
                original_url=raw_img,
                source_url=permalink,
                title=item_title,
                ext=ext,
                width=_parse_int_dim(item.get("width")),
                height=_parse_int_dim(item.get("height")),
                thumbnail_url=thumb_url,
                domain=extract_domain(upgraded) or "artstation.com",
                gallery_name=gallery_name,
                engine="artstation",
                tier=2,
                headers={"Referer": "https://www.artstation.com/"},
                metadata={
                    "discovery": "artstation-json",
                    "artwork_hash": artwork_hash,
                    "asset_id": item.get("id"),
                    "asset_type": asset_type,
                    "artist": artist_name,
                },
            )
        )
        if len(assets) >= options.max_assets_per_url:
            break

    if not assets and cover_url and _is_valid_http_image_candidate(cover_url):
        upgraded_cover = upgrade_cdn_url(cover_url) if options.upgrade_cdn_urls else cover_url
        ext = extract_ext_from_url(upgraded_cover) or extract_ext_from_url(cover_url) or "jpg"
        if options.include_raw or ext not in RAW_IMAGE_EXTENSIONS:
            assets.append(
                ImageAsset(
                    url=upgraded_cover,
                    original_url=cover_url,
                    source_url=permalink,
                    title=raw_title,
                    ext=ext,
                    thumbnail_url=cover_url if cover_url != upgraded_cover else "",
                    domain=extract_domain(upgraded_cover) or "artstation.com",
                    gallery_name=gallery_name,
                    engine="artstation",
                    tier=2,
                    headers={"Referer": "https://www.artstation.com/"},
                    metadata={
                        "discovery": "artstation-cover",
                        "artwork_hash": artwork_hash,
                        "artist": artist_name,
                    },
                )
            )

    return assets


def _extract_tier1_gallery_dl(
    url: str,
    options: ImageDownloadOptions,
    cancel_event: threading.Event | None,
    log_cb: Callable[[str], None] | None,
) -> list[ImageAsset]:
    """Tier 1 extraction via ``gallery-dl --dump-json`` (when installed)."""
    gdl_bin = get_default_gallery_dl_path()
    if gdl_bin:
        cmd = [gdl_bin]
    elif not getattr(sys, "frozen", False) and _has_module("gallery_dl"):
        cmd = [sys.executable, "-m", "gallery_dl"]
    else:
        return []

    policy = get_cache_policy()
    cmd.extend(["--dump-json"])

    if policy.is_private():
        # Ensure gallery-dl writes zero cache files in Private Mode
        cmd.extend(["--config-ignore", "-o", "cache.file=null"])

    staged_cookie = ""
    delete_cookie = False
    if options.cookies_file:
        staged_cookie, delete_cookie = _stage_cookiefile(options.cookies_file)
        if staged_cookie:
            cmd.extend(["--cookies", staged_cookie])
    elif options.cookies_browser and options.cookies_browser.lower() not in {"none", "custom"}:
        cmd.extend(["--cookies-from-browser", options.cookies_browser.lower()])

    if options.max_assets_per_url and int(options.max_assets_per_url) > 0:
        range_limit = max(10, int(options.max_assets_per_url) * 2)
        cmd.extend(["--range", f"1-{range_limit}"])

    cmd.append(url)
    _emit_log(log_cb, f"[gallery-dl] Scanning {url}")

    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    if policy.is_private():
        temp_home = str(policy.get_temp_dir("ggu_gdl_"))
        env["GALLERYDL_CACHE"] = ""
        env["XDG_CACHE_HOME"] = temp_home

    import time as _time

    max_wait = max(30.0, float(getattr(options, "timeout_seconds", 20.0) or 20.0) * 3.0)
    deadline = _time.monotonic() + max_wait
    proc: subprocess.Popen[str] | None = None
    stdout = ""
    stderr = ""
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=creationflags,
        )

        try:
            while proc.poll() is None:
                _check_cancelled(cancel_event)
                if _time.monotonic() >= deadline:
                    proc.terminate()
                    try:
                        proc.wait(timeout=1.5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=1.0)
                    _emit_log(log_cb, f"[gallery-dl] Timed out after {int(max_wait)}s for {url}")
                    _record_scan_error("gallery-dl scan timed out", priority=45)
                    return []
                try:
                    stdout, stderr = proc.communicate(timeout=0.25)
                    break
                except subprocess.TimeoutExpired:
                    continue
            else:
                stdout, stderr = proc.communicate()
        except BaseException:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        pass
            raise
    finally:
        if proc is not None:
            for stream in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
                if stream is not None and hasattr(stream, "close"):
                    try:
                        stream.close()
                    except OSError:
                        pass
        _cleanup_staged_cookiefile(staged_cookie, delete_cookie)

    if proc.returncode != 0 and not (stdout or "").strip():
        err_text = sanitize_log_text((stderr or "").strip())
        _emit_log(log_cb, f"[gallery-dl] No results ({err_text[:160]})")
        if err_text:
            status_match = _HTTP_STATUS_PHRASE_RE.search(err_text)
            if status_match:
                code = status_match.group(1)
                reason_map = {
                    "401": "401 Unauthorized",
                    "403": "403 Forbidden",
                    "404": "404 Not Found",
                    "410": "410 Gone",
                    "429": "429 Too Many Requests",
                    "451": "451 Unavailable For Legal Reasons",
                    "500": "500 Internal Server Error",
                    "502": "502 Bad Gateway",
                    "503": "503 Service Unavailable",
                    "504": "504 Gateway Timeout",
                }
                _record_scan_error(f"{reason_map.get(code, code)} (gallery-dl)", priority=70)
            else:
                first_line = next((ln.strip() for ln in err_text.splitlines() if ln.strip()), "")
                if first_line:
                    _record_scan_error(first_line[:240], priority=40)
        return []

    raw_text = (stdout or "").strip()
    if not raw_text:
        return []

    entries: list[tuple[str, dict[str, Any]]] = []
    try:
        parsed = json.loads(raw_text)
        if isinstance(parsed, list):
            for item in parsed:
                if isinstance(item, list) and len(item) >= 2 and isinstance(item[0], int):
                    if item[0] == 3 and isinstance(item[1], str):
                        meta = item[2] if len(item) >= 3 and isinstance(item[2], dict) else {}
                        entries.append((item[1], meta))
                elif isinstance(item, dict) and item.get("url"):
                    entries.append((str(item["url"]), item))
    except json.JSONDecodeError:
        for line in raw_text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, list) and len(obj) >= 2 and obj[0] == 3 and isinstance(obj[1], str):
                meta = obj[2] if len(obj) >= 3 and isinstance(obj[2], dict) else {}
                entries.append((obj[1], meta))
            elif isinstance(obj, dict) and obj.get("url"):
                entries.append((str(obj["url"]), obj))

    assets: list[ImageAsset] = []
    seen: set[str] = set()
    for img_url, meta in entries:
        _check_cancelled(cancel_event)
        clean = str(img_url or "").strip()
        if not clean or clean in seen:
            continue
        seen.add(clean)
        ext = normalize_image_ext(meta.get("extension") or meta.get("ext")) or extract_ext_from_url(clean)
        if not options.include_raw and ext in RAW_IMAGE_EXTENSIONS:
            continue
        filename = str(meta.get("filename") or "")
        if filename and ext and not filename.lower().endswith(f".{ext}"):
            filename = f"{filename}.{ext}"
        author_meta = meta.get("author")
        author_name = author_meta.get("name", "") if isinstance(author_meta, dict) else ""
        gallery = str(
            meta.get("gallery_title")
            or meta.get("category")
            or meta.get("subcategory")
            or author_name
            or ""
        ).strip()
        assets.append(
            ImageAsset(
                url=clean,
                original_url=clean,
                source_url=url,
                title=str(meta.get("title") or meta.get("description") or "").strip(),
                filename=sanitize_filename(filename, fallback="") if filename else "",
                ext=ext,
                width=_parse_int_dim(meta.get("width")),
                height=_parse_int_dim(meta.get("height")),
                size_bytes=max(0, int(meta.get("filesize") or meta.get("size") or 0)),
                thumbnail_url=str(meta.get("thumbnail") or "").strip(),
                domain=extract_domain(clean) or extract_domain(url),
                gallery_name=gallery,
                engine="gallery-dl",
                tier=1,
                headers={"Referer": url},
                metadata=dict(meta),
            )
        )
        if len(assets) >= options.max_assets_per_url:
            break

    return assets


def _extract_wikimedia_file(
    url: str,
    options: ImageDownloadOptions,
    cancel_event: threading.Event | None,
    log_cb: Callable[[str], None] | None,
) -> list[ImageAsset]:
    """Resolve Wikimedia Commons / Wikipedia ``/wiki/File:...`` pages via MediaWiki API."""
    m = _WIKIMEDIA_FILE_RE.match(str(url or "").strip())
    if not m:
        return []
    _check_cancelled(cancel_event)

    host = m.group(1)
    file_title = unquote(m.group(2)).strip()
    if file_title.lower().startswith("image:"):
        file_title = "File:" + file_title[6:]
    api_url = (
        f"https://{host}/w/api.php?action=query"
        f"&titles={quote(file_title, safe=':_()-')}"
        f"&prop=imageinfo&iiprop=url|size|mime&format=json"
    )
    _emit_log(log_cb, f"[wikimedia] Resolving {file_title} via {api_url}")
    wiki_opts = ImageDownloadOptions(
        output_dir=options.output_dir,
        timeout_seconds=options.timeout_seconds,
        verify_ssl=options.verify_ssl,
        user_agent="GGU-VDOD/3.2 (https://github.com/ameba-studio; desktop-media-client)",
    )
    try:
        payload = _fetch_json_sync(api_url, wiki_opts, referer=url)
    except InterruptedError:
        raise
    except Exception as exc:
        reason = _format_http_exception(exc, api_url)
        _emit_log(log_cb, f"[wikimedia] Failed resolving {file_title}: {reason}")
        _record_scan_error(reason, priority=95)
        return []

    pages = (payload.get("query") or {}).get("pages") if isinstance(payload, dict) else None
    if not isinstance(pages, dict):
        return []

    from .models import CONTENT_TYPE_TO_EXT

    assets: list[ImageAsset] = []
    for page in pages.values():
        if not isinstance(page, dict):
            continue
        title = str(page.get("title") or file_title).strip()
        for info in page.get("imageinfo") or []:
            if not isinstance(info, dict):
                continue
            img_url = str(info.get("url") or "").strip()
            if not img_url or not _is_valid_http_image_candidate(img_url):
                continue
            mime = str(info.get("mime") or "").split(";")[0].strip().lower()
            ext = CONTENT_TYPE_TO_EXT.get(mime, "") or extract_ext_from_url(img_url) or "jpg"
            if ext == "svg" and str(options.save_as or "").strip().lower() != "svg":
                continue
            if not options.include_raw and ext in RAW_IMAGE_EXTENSIONS:
                continue
            assets.append(
                ImageAsset(
                    url=img_url,
                    original_url=url,
                    source_url=url,
                    title=title,
                    ext=ext,
                    width=_parse_int_dim(info.get("width")),
                    height=_parse_int_dim(info.get("height")),
                    size_bytes=max(0, int(info.get("size") or 0)),
                    domain=extract_domain(img_url) or host,
                    gallery_name="Wikimedia Commons",
                    engine="wikimedia",
                    tier=2,
                    headers={"User-Agent": wiki_opts.user_agent},
                    metadata={"discovery": "mediawiki-imageinfo", "mime": mime},
                )
            )
            break
    return assets


def _extract_pixiv_artwork(
    url: str,
    options: ImageDownloadOptions,
    cancel_event: threading.Event | None,
    log_cb: Callable[[str], None] | None,
) -> list[ImageAsset]:
    """Resolve Pixiv artwork pages via Pixiv Ajax pages API with required Referer header."""
    m = _PIXIV_ARTWORK_RE.match(str(url or "").strip())
    if not m:
        return []
    _check_cancelled(cancel_event)

    illust_id = m.group(1)
    pages_api = f"https://www.pixiv.net/ajax/illust/{illust_id}/pages"
    referer = f"https://www.pixiv.net/en/artworks/{illust_id}"
    _emit_log(log_cb, f"[pixiv] Resolving artwork {illust_id} via {pages_api}")
    try:
        payload = _fetch_json_sync(pages_api, options, referer=referer)
    except InterruptedError:
        raise
    except Exception as exc:
        reason = _format_http_exception(exc, pages_api)
        _emit_log(log_cb, f"[pixiv] Failed resolving {illust_id}: {reason}")
        _record_scan_error(reason, priority=100)
        return []

    if not isinstance(payload, dict) or payload.get("error"):
        err_msg = str(payload.get("message") or "Pixiv artwork requires authentication") if isinstance(payload, dict) else "Pixiv API error"
        _record_scan_error(f"403 Forbidden: {err_msg}", priority=100)
        return []

    body = payload.get("body")
    if not isinstance(body, list):
        return []

    assets: list[ImageAsset] = []
    seen_urls: set[str] = set()
    for idx, page in enumerate(body):
        _check_cancelled(cancel_event)
        if not isinstance(page, dict):
            continue
        urls_map = page.get("urls") if isinstance(page.get("urls"), dict) else {}
        orig_url = str(
            urls_map.get("original")
            or urls_map.get("regular")
            or urls_map.get("small")
            or ""
        ).strip()
        if not orig_url or orig_url in seen_urls or not _is_valid_http_image_candidate(orig_url):
            continue
        seen_urls.add(orig_url)
        ext = extract_ext_from_url(orig_url) or "jpg"
        if ext == "svg":
            continue
        thumb_url = str(urls_map.get("small") or urls_map.get("thumb_mini") or "").strip()
        assets.append(
            ImageAsset(
                url=orig_url,
                original_url=orig_url,
                source_url=referer,
                title=f"pixiv_{illust_id}_p{idx}",
                ext=ext,
                width=_parse_int_dim(page.get("width")),
                height=_parse_int_dim(page.get("height")),
                thumbnail_url=thumb_url,
                domain=extract_domain(orig_url) or "i.pximg.net",
                gallery_name=f"pixiv_{illust_id}",
                engine="pixiv",
                tier=2,
                headers={"Referer": "https://www.pixiv.net/"},
                metadata={"discovery": "pixiv-ajax", "illust_id": illust_id, "page": idx},
            )
        )
        if len(assets) >= options.max_assets_per_url:
            break
    return assets


def _extract_tier2_smart_scrape(
    url: str,
    options: ImageDownloadOptions,
    cancel_event: threading.Event | None,
    log_cb: Callable[[str], None] | None,
) -> list[ImageAsset]:
    """Tier 2 extraction: Wikimedia/ArtStation/Pixiv APIs, direct image/RAW links, or Smart HTML Scrape + CDN unresize."""
    _check_cancelled(cancel_event)
    if _WIKIMEDIA_FILE_RE.match(str(url or "").strip()):
        wiki_assets = _extract_wikimedia_file(url, options, cancel_event, log_cb)
        if wiki_assets:
            return wiki_assets

    if _ARTSTATION_ARTWORK_RE.match(str(url or "").strip()):
        art_assets = _extract_artstation_artwork(url, options, cancel_event, log_cb)
        if art_assets:
            return art_assets

    if _PIXIV_ARTWORK_RE.match(str(url or "").strip()):
        pixiv_assets = _extract_pixiv_artwork(url, options, cancel_event, log_cb)
        if pixiv_assets:
            return pixiv_assets

    direct_ext = extract_ext_from_url(url)
    if direct_ext in IMAGE_EXTENSIONS and not _is_probable_webpage_url(url):
        if not options.include_raw and direct_ext in RAW_IMAGE_EXTENSIONS:
            return []
        if options.upgrade_cdn_urls:
            best_url, head_res = resolve_best_image_url(
                url,
                verify_head=options.probe_head,
                timeout=min(options.timeout_seconds, 10.0),
                headers=options.headers,
                verify_ssl=options.verify_ssl,
            )
        else:
            best_url = url
            head_res = (
                verify_url_head(
                    url,
                    timeout=min(options.timeout_seconds, 10.0),
                    headers=options.headers,
                    verify_ssl=options.verify_ssl,
                )
                if options.probe_head
                else None
            )
        head_ctype = (head_res.content_type if head_res else "").split(";")[0].strip().lower()
        is_non_image_head = bool(
            head_ctype
            and (
                head_ctype in {"text/html", "application/xhtml+xml", "application/json", "text/plain", "application/xml", "text/xml"}
                or (head_ctype.startswith("text/") and head_ctype != "image/svg+xml")
            )
        )
        if not is_non_image_head:
            resolved_ext = (head_res.inferred_ext if head_res else "") or extract_ext_from_url(best_url) or direct_ext
            return [
                ImageAsset(
                    url=best_url,
                    original_url=url,
                    source_url=url,
                    ext=resolved_ext,
                    size_bytes=head_res.content_length if head_res else 0,
                    domain=extract_domain(best_url),
                    engine="direct",
                    tier=2,
                )
            ]

    _emit_log(log_cb, f"[smart-scrape] Fetching {url}")
    try:
        final_url, ctype, html_text = _fetch_html_sync(url, options)
    except InterruptedError:
        raise
    except Exception as exc:
        reason = _format_http_exception(exc, url)
        _emit_log(log_cb, f"[smart-scrape] Fetch failed for {url}: {reason}")
        _record_scan_error(reason, priority=90)
        return []

    _check_cancelled(cancel_event)
    if "image/" in ctype:
        best_url = upgrade_cdn_url(final_url) if options.upgrade_cdn_urls else final_url
        from .models import CONTENT_TYPE_TO_EXT

        inferred_ext = CONTENT_TYPE_TO_EXT.get(ctype.split(";")[0].strip(), "") or extract_ext_from_url(best_url)
        return [
            ImageAsset(
                url=best_url,
                original_url=final_url,
                source_url=url,
                ext=inferred_ext,
                domain=extract_domain(best_url),
                engine="direct",
                tier=2,
            )
        ]

    if not html_text:
        return []

    allow_svg = (
        str(options.save_as or "").strip().lower() == "svg"
        or extract_ext_from_url(url) == "svg"
    )
    assets = parse_html_images(
        html_text,
        final_url,
        upgrade_cdn=options.upgrade_cdn_urls,
        include_raw=options.include_raw,
        allow_svg=allow_svg,
        max_assets=options.max_assets_per_url,
    )

    if options.probe_head and assets:
        # Probe up to first 24 discovered assets to verify upgraded URLs & populate sizes
        filtered_assets: list[ImageAsset] = []
        for idx, asset in enumerate(assets):
            if idx < 24 and (asset.url != asset.original_url or not asset.ext or asset.size_bytes == 0):
                _check_cancelled(cancel_event)
                res = verify_url_head(
                    asset.url,
                    timeout=min(options.timeout_seconds, 8.0),
                    headers=asset.headers,
                    verify_ssl=options.verify_ssl,
                )
                if res.ok and (not res.content_type or res.is_image):
                    if res.final_url:
                        asset.url = res.final_url
                    if res.content_length > 0:
                        asset.size_bytes = res.content_length
                    if not asset.ext and res.inferred_ext:
                        asset.ext = res.inferred_ext
                elif not res.ok and asset.original_url and asset.original_url != asset.url:
                    fallback_res = verify_url_head(
                        asset.original_url,
                        timeout=min(options.timeout_seconds, 8.0),
                        headers=asset.headers,
                        verify_ssl=options.verify_ssl,
                    )
                    if fallback_res.ok:
                        asset.url = fallback_res.final_url or asset.original_url
                        if fallback_res.content_length > 0:
                            asset.size_bytes = fallback_res.content_length
                        if not asset.ext and fallback_res.inferred_ext:
                            asset.ext = fallback_res.inferred_ext

            # Skip tiny UI sprites (< 512 B, or < 2 KB icon/sprite/gif/ico)
            is_tiny_sprite = (
                (0 < asset.size_bytes < 512)
                or (
                    0 < asset.size_bytes < 2048
                    and (
                        asset.ext in {"gif", "ico"}
                        or (0 < asset.width <= 64)
                        or any(tok in asset.filename.lower() for tok in ("sprite", "icon", "badge", "logo", "spacer", "pixel"))
                    )
                )
            )
            if not is_tiny_sprite:
                filtered_assets.append(asset)
        assets = filtered_assets

    return assets


def _extract_tier3_ytdlp(
    url: str,
    options: ImageDownloadOptions,
    cancel_event: threading.Event | None,
    log_cb: Callable[[str], None] | None,
) -> list[ImageAsset]:
    """Tier 3 fallback extraction using ``yt-dlp`` (``download=False``) for covers/thumbnails."""
    _check_cancelled(cancel_event)
    if not _has_module("yt_dlp"):
        return []

    import yt_dlp

    policy = get_cache_policy()
    ydl_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "extract_flat": "in_playlist",
        "ignoreerrors": True,
    }
    if policy.is_private():
        ydl_opts["cachedir"] = False
    staged_cookie = ""
    delete_cookie = False
    if options.cookies_file:
        staged_cookie, delete_cookie = _stage_cookiefile(options.cookies_file)
        if staged_cookie:
            ydl_opts["cookiefile"] = staged_cookie
    elif options.cookies_browser and options.cookies_browser.lower() not in {"none", "custom"}:
        ydl_opts["cookiesfrombrowser"] = (options.cookies_browser.lower(),)

    _emit_log(log_cb, f"[yt-dlp] Extracting cover/thumbnails for {url}")
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except InterruptedError:
        raise
    except Exception as exc:
        reason = sanitize_log_text(str(exc) or type(exc).__name__).strip()
        _emit_log(log_cb, f"[yt-dlp] Fallback failed for {url}: {reason}")
        prio = 10 if "unsupported url" in reason.lower() else 50
        _record_scan_error(reason, priority=prio)
        return []
    finally:
        _cleanup_staged_cookiefile(staged_cookie, delete_cookie)

    if not isinstance(info, dict):
        return []

    items = info.get("entries") if isinstance(info.get("entries"), list) else [info]
    assets: list[ImageAsset] = []
    seen: set[str] = set()

    for entry in items:
        _check_cancelled(cancel_event)
        if not isinstance(entry, dict):
            continue
        title = str(entry.get("title") or info.get("title") or "").strip()
        gallery = str(info.get("title") or entry.get("extractor_key") or "").strip()
        best_thumb_url = ""
        best_w = 0
        best_h = 0

        thumbs = entry.get("thumbnails")
        if isinstance(thumbs, list) and thumbs:
            scored: list[tuple[int, int, int, str]] = []
            for t in thumbs:
                if not isinstance(t, dict) or not t.get("url"):
                    continue
                tw = _parse_int_dim(t.get("width"))
                th = _parse_int_dim(t.get("height"))
                pref = int(t.get("preference") or 0)
                scored.append((tw * th, pref, tw, str(t["url"]).strip()))
            if scored:
                scored.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
                _, _, _, best_thumb_url = scored[0]
                for t in thumbs:
                    if isinstance(t, dict) and str(t.get("url") or "").strip() == best_thumb_url:
                        best_w = _parse_int_dim(t.get("width"))
                        best_h = _parse_int_dim(t.get("height"))
                        break

        if not best_thumb_url and entry.get("thumbnail"):
            best_thumb_url = str(entry["thumbnail"]).strip()

        if not best_thumb_url:
            continue

        upgraded = upgrade_cdn_url(best_thumb_url) if options.upgrade_cdn_urls else best_thumb_url
        if upgraded in seen:
            continue
        seen.add(upgraded)

        ext = extract_ext_from_url(upgraded) or "jpg"
        assets.append(
            ImageAsset(
                url=upgraded,
                original_url=best_thumb_url,
                source_url=str(entry.get("webpage_url") or url),
                title=title,
                ext=ext,
                width=best_w,
                height=best_h,
                thumbnail_url=best_thumb_url if best_thumb_url != upgraded else "",
                domain=extract_domain(upgraded) or extract_domain(url),
                gallery_name=gallery,
                engine="yt-dlp",
                tier=3,
            )
        )
        if len(assets) >= options.max_assets_per_url:
            break

    return assets


def extract_images(
    urls: str | Sequence[str],
    options: ImageDownloadOptions | dict[str, Any] | None = None,
    cancel_event: threading.Event | None = None,
    log_cb: Callable[[str], None] | None = None,
) -> list[ImageAsset]:
    """Discover image and RAW assets across *urls* using the 3-Tier pipeline.

    Tier 1: ``gallery-dl`` (when installed)
    Tier 2: Smart HTML Scrape (``srcset``, ``<picture>``, ``data-src``, OpenGraph, JSON-LD, RAW links)
    Tier 3: ``yt-dlp`` cover/thumbnail fallback (``download=False``)
    """
    opts = coerce_options(options)
    url_list = [urls] if isinstance(urls, str) else list(urls or [])
    cleaned_urls = [str(u or "").strip() for u in url_list if str(u or "").strip()]
    if not cleaned_urls:
        return []

    engine_mode = opts.engine.lower().strip()
    engines = detect_image_engines()
    all_assets: list[ImageAsset] = []
    seen_global: set[str] = set()
    scan_errors = _push_scan_error_collector()

    try:
        for target_url in cleaned_urls:
            _check_cancelled(cancel_event)
            found: list[ImageAsset] = []

            if engine_mode in {"gallery-dl", "gallery_dl"}:
                if engines["gallery_dl"]:
                    found = _extract_tier1_gallery_dl(target_url, opts, cancel_event, log_cb)
            elif engine_mode in {"smart-scrape", "smart_scrape", "scrape", "html"}:
                found = _extract_tier2_smart_scrape(target_url, opts, cancel_event, log_cb)
            elif engine_mode in {"yt-dlp", "yt_dlp", "ytdlp"}:
                if engines["yt_dlp"]:
                    found = _extract_tier3_ytdlp(target_url, opts, cancel_event, log_cb)
            else:
                # Auto 3-Tier Cascade (with Wikimedia / ArtStation / Pixiv fast-paths)
                if _WIKIMEDIA_FILE_RE.match(target_url):
                    found = _extract_wikimedia_file(target_url, opts, cancel_event, log_cb)
                elif _ARTSTATION_ARTWORK_RE.match(target_url):
                    found = _extract_artstation_artwork(target_url, opts, cancel_event, log_cb)
                elif _PIXIV_ARTWORK_RE.match(target_url):
                    found = _extract_pixiv_artwork(target_url, opts, cancel_event, log_cb)

                direct_ext = extract_ext_from_url(target_url)
                if not found and direct_ext in IMAGE_EXTENSIONS and not _is_probable_webpage_url(target_url):
                    found = _extract_tier2_smart_scrape(target_url, opts, cancel_event, log_cb)
                if not found and engines["gallery_dl"]:
                    found = _extract_tier1_gallery_dl(target_url, opts, cancel_event, log_cb)
                if not found:
                    found = _extract_tier2_smart_scrape(target_url, opts, cancel_event, log_cb)
                if not found and engines["yt_dlp"]:
                    found = _extract_tier3_ytdlp(target_url, opts, cancel_event, log_cb)

            for asset in found:
                if asset.url not in seen_global:
                    seen_global.add(asset.url)
                    all_assets.append(asset)
    finally:
        _pop_scan_error_collector()

    if not all_assets and scan_errors:
        scan_errors.sort(key=lambda item: item[0], reverse=True)
        best_reason = scan_errors[0][1]
        status_m = _HTTP_STATUS_PHRASE_RE.search(best_reason)
        status_code = int(status_m.group(1)) if status_m else None
        raise ImageExtractionError(best_reason, status_code=status_code, url=cleaned_urls[0])

    return all_assets
