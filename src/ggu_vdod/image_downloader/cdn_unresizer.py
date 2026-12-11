"""Pure-Python CDN/CMS thumbnail -> full-original URL upgrader and HEAD verifier."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import importlib.util
import posixpath
import re
import ssl
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import urllib.error
import urllib.request

from .models import CONTENT_TYPE_TO_EXT, IMAGE_EXTENSIONS

_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/132.0.0.0 Safari/537.36"
)

_WP_DIMS_RE = re.compile(
    r"-\d{2,5}x\d{2,5}(?=\.(?:jpe?g|png|webp|gif|avif|tiff?|bmp)$)",
    re.IGNORECASE,
)
_SHOPIFY_SUFFIX_RE = re.compile(
    r"_(?:pico|icon|thumb|small|compact|medium|large|grande|master|\d+x\d*|\d*x\d+)(?:_crop_[a-z]+)?(?:@\dx)?(?=\.(?:jpe?g|png|webp|gif|avif)$)",
    re.IGNORECASE,
)
_IMGUR_THUMB_RE = re.compile(
    r"^/([A-Za-z0-9]{5}|[A-Za-z0-9]{7})([sbtmlh])(\.(?:jpe?g|png|gif|webp|avif))$",
    re.IGNORECASE,
)
_WIKIMEDIA_THUMB_RE = re.compile(
    r"^(.*?)/thumb/([^/]+/[^/]+/[^/]+)/[^/]+$",
)
_GOOGLE_PARAM_SUFFIX_RE = re.compile(r"=(?:s|w|h)\d+(?:-[A-Za-z0-9_]+)*$", re.IGNORECASE)
_GOOGLE_PATH_SEG_RE = re.compile(r"/(?:s\d+|w\d+-h\d+)(?:-[A-Za-z0-9_]+)*/", re.IGNORECASE)
_ARTSTATION_SIZE_RE = re.compile(
    r"/(?:micro_square|smaller_square|small_square|medium_square|large_square|small|medium)/",
    re.IGNORECASE,
)
_TWITTER_COLON_SIZE_RE = re.compile(
    r":(?:thumb|small|medium|large|900x900|4096x4096|orig)$",
    re.IGNORECASE,
)
_TWITTER_PROFILE_SIZE_RE = re.compile(
    r"_(?:normal|bigger|mini|\d+x\d+)(?=\.(?:jpe?g|png|webp|gif)$)",
    re.IGNORECASE,
)
_TUMBLR_SIZE_RE = re.compile(
    r"_(?:75sq|100|250|400|500|540|640)(\.(?:jpe?g|png|webp|gif))$",
    re.IGNORECASE,
)
_FLICKR_SIZE_RE = re.compile(
    r"_([sqtmnwzc])(\.(?:jpe?g|png|gif|webp))$",
    re.IGNORECASE,
)
_CLOUDINARY_TRANSFORM_TOKEN_RE = re.compile(
    r"^(?:[whcqfdgeartopbl]_[^,/]+|f_auto|q_auto(?::[a-z]+)?|c_[a-z_]+|dpr_[^,/]+)$",
    re.IGNORECASE,
)
_IMGIX_RESIZE_PARAMS: frozenset[str] = frozenset(
    {
        "w",
        "h",
        "width",
        "height",
        "fit",
        "crop",
        "q",
        "quality",
        "auto",
        "dpr",
        "fm",
        "blur",
        "px",
        "max-w",
        "max-h",
        "min-w",
        "min-h",
        "rect",
        "fp-x",
        "fp-y",
        "fp-z",
        "ch",
        "cs",
        "lossless",
        "ar",
    }
)
_WP_RESIZE_PARAMS: frozenset[str] = frozenset({"w", "h", "resize", "fit", "crop", "zoom"})
_SHOPIFY_RESIZE_PARAMS: frozenset[str] = frozenset({"width", "height", "crop", "pad_color"})
_REDDIT_RESIZE_PARAMS: frozenset[str] = frozenset({"width", "height", "crop", "auto", "format", "s"})


@dataclass(slots=True)
class HeadCheckResult:
    """Result of a synchronous or asynchronous HTTP HEAD (or Range GET fallback) check."""

    url: str
    ok: bool = False
    status_code: int = 0
    content_type: str = ""
    content_length: int = 0
    final_url: str = ""
    error: str = ""

    @property
    def inferred_ext(self) -> str:
        ctype = self.content_type.split(";")[0].strip().lower()
        return CONTENT_TYPE_TO_EXT.get(ctype, "")

    @property
    def is_image(self) -> bool:
        ctype = self.content_type.split(";")[0].strip().lower()
        return ctype.startswith("image/") or ctype in CONTENT_TYPE_TO_EXT


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def _clean_query(query: str, drop_keys: frozenset[str]) -> str:
    if not query:
        return ""
    kept = [
        (k, v)
        for k, v in parse_qsl(query, keep_blank_values=True)
        if k.lower() not in drop_keys
    ]
    return urlencode(kept, doseq=True)


def _upgrade_cloudinary_path(path: str) -> str:
    marker = "/image/upload/"
    idx = path.find(marker)
    if idx == -1:
        return path
    prefix = path[: idx + len(marker)]
    rest = path[idx + len(marker) :]
    parts = [seg for seg in rest.split("/") if seg]
    kept: list[str] = []
    skipping_transforms = True
    for seg in parts:
        if skipping_transforms:
            if re.match(r"^v\d+$", seg):
                skipping_transforms = False
                kept.append(seg)
                continue
            tokens = [t.strip() for t in seg.split(",") if t.strip()]
            if tokens and all(_CLOUDINARY_TRANSFORM_TOKEN_RE.match(t) for t in tokens):
                continue
            skipping_transforms = False
        kept.append(seg)
    return prefix + "/".join(kept)


def _upgrade_deviantart_or_wixmp(scheme: str, host: str, path: str, query: str) -> tuple[str, str, str]:
    # Classic deviantart.net thumbnails: pre00.deviantart.net/.../th/pre/f/... -> orig00.deviantart.net/.../f/...
    if host.endswith("deviantart.net"):
        new_host = re.sub(r"^pre(\d+\.deviantart\.net)$", r"orig\1", host, flags=re.IGNORECASE)
        new_path = re.sub(r"/th/pre(?=/f/)", "", path, flags=re.IGNORECASE)
        return new_host, new_path, query

    # WixMP unsigned URLs: strip /v1/fill/... or /v1/fit/... transform segments when no token is present
    if "wixmp.com" in host:
        params = dict(parse_qsl(query, keep_blank_values=True))
        if "token" not in params:
            new_path = re.sub(r"/v1/(?:fill|fit|crop|thumbnail)/[^/]+(?=/[^/]+$)", "", path, flags=re.IGNORECASE)
            return host, new_path, query
    return host, path, query


def upgrade_cdn_url(url: str) -> str:
    """Upgrade a known CDN/CMS thumbnail or resized URL to its full-original URL.

    Pure-Python string transformation with zero network I/O. Unknown URLs are
    returned unchanged.
    """
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw

    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"} or not parts.netloc:
        return raw

    host = (parts.hostname or "").lower()
    port_suffix = f":{parts.port}" if parts.port is not None else ""
    auth_prefix = ""
    if parts.username is not None:
        auth_prefix = parts.username
        if parts.password is not None:
            auth_prefix = f"{auth_prefix}:{parts.password}"
        auth_prefix += "@"

    path = parts.path or ""
    query = parts.query or ""
    fragment = parts.fragment or ""

    # 1. X / Twitter (pbs.twimg.com)
    if host == "pbs.twimg.com":
        if "/profile_images/" in path:
            path = _TWITTER_PROFILE_SIZE_RE.sub("", path)
        else:
            path = _TWITTER_COLON_SIZE_RE.sub("", path)
            q_items = parse_qsl(query, keep_blank_values=True)
            q_dict = dict(q_items)
            new_items = [(k, ("orig" if k == "name" else v)) for k, v in q_items]
            if "name" not in q_dict:
                new_items.append(("name", "orig"))
            query = urlencode(new_items, doseq=True)
        return urlunsplit((scheme, f"{auth_prefix}{host}{port_suffix}", path, query, fragment))

    # 2. Wikimedia Commons / Wikipedia /thumb/
    if "wikimedia.org" in host or "/thumb/" in path:
        m = _WIKIMEDIA_THUMB_RE.match(path)
        if m:
            restored = f"{m.group(1)}/{m.group(2)}"
            _, ext = posixpath.splitext(restored.lower())
            if ext.lstrip(".") in IMAGE_EXTENSIONS:
                path = restored

    # 3. Imgur (i.imgur.com)
    if host in {"i.imgur.com", "imgur.com"}:
        if path.endswith("_d.webp") or "_d." in path:
            path = path.replace("_d.webp", ".jpg").replace("_d.", ".")
            query = _clean_query(query, frozenset({"maxwidth", "fidelity", "shape"}))
        m = _IMGUR_THUMB_RE.match(path)
        if m:
            path = f"/{m.group(1)}{m.group(3)}"
        return urlunsplit((scheme, f"{auth_prefix}{host}{port_suffix}", path, query, fragment))

    # 4. Reddit (i.redd.it / preview.redd.it / external-preview.redd.it)
    if host in {"preview.redd.it", "i.redd.it"}:
        base_name = posixpath.basename(path)
        _, ext = posixpath.splitext(base_name.lower())
        if host == "preview.redd.it" and ext.lstrip(".") in IMAGE_EXTENSIONS and "/" not in path.lstrip("/"):
            host = "i.redd.it"
            query = _clean_query(query, _REDDIT_RESIZE_PARAMS)
        elif host == "i.redd.it":
            query = _clean_query(query, _REDDIT_RESIZE_PARAMS)
        return urlunsplit((scheme, f"{auth_prefix}{host}{port_suffix}", path, query, fragment))

    # 5. Google Photos / Blogger / lh*.googleusercontent.com / ggpht.com
    if (
        host.endswith("googleusercontent.com")
        or host.endswith("ggpht.com")
        or host.endswith("bp.blogspot.com")
    ):
        if _GOOGLE_PARAM_SUFFIX_RE.search(path):
            path = _GOOGLE_PARAM_SUFFIX_RE.sub("=s0", path)
        elif _GOOGLE_PATH_SEG_RE.search(path):
            path = _GOOGLE_PATH_SEG_RE.sub("/s0/", path)
        return urlunsplit((scheme, f"{auth_prefix}{host}{port_suffix}", path, query, fragment))

    # 6. ArtStation
    if host.endswith("artstation.com"):
        path = _ARTSTATION_SIZE_RE.sub("/large/", path)
        return urlunsplit((scheme, f"{auth_prefix}{host}{port_suffix}", path, query, fragment))

    # 7. DeviantArt / WixMP
    if host.endswith("deviantart.net") or "wixmp.com" in host:
        host, path, query = _upgrade_deviantart_or_wixmp(scheme, host, path, query)
        return urlunsplit((scheme, f"{auth_prefix}{host}{port_suffix}", path, query, fragment))

    # 8. Shopify (cdn.shopify.com or /cdn/shop/ or _1024x1024.ext)
    if "shopify.com" in host or "/cdn/shop/" in path or _SHOPIFY_SUFFIX_RE.search(path):
        path = _SHOPIFY_SUFFIX_RE.sub("", path)
        if "shopify.com" in host or "/cdn/shop/" in path:
            query = _clean_query(query, _SHOPIFY_RESIZE_PARAMS)

    # 9. Cloudinary
    if "cloudinary.com" in host or "/image/upload/" in path:
        path = _upgrade_cloudinary_path(path)

    # 10. Imgix & Unsplash
    if host.endswith(".imgix.net") or host == "images.unsplash.com":
        params = dict(parse_qsl(query, keep_blank_values=True))
        if "s" not in params:
            query = _clean_query(query, _IMGIX_RESIZE_PARAMS)

    # 11. Tumblr
    if host.endswith("media.tumblr.com"):
        path = _TUMBLR_SIZE_RE.sub(r"_1280\1", path)

    # 12. Flickr
    if host.endswith("staticflickr.com"):
        path = _FLICKR_SIZE_RE.sub(r"_b\2", path)

    # 13. WordPress / general `-WxH.` & Photon (`i0.wp.com` .. `i2.wp.com`)
    path = _WP_DIMS_RE.sub("", path)
    if re.match(r"^i[0-2]\.wp\.com$", host) or "/wp-content/" in path:
        query = _clean_query(query, _WP_RESIZE_PARAMS)

    return urlunsplit((scheme, f"{auth_prefix}{host}{port_suffix}", path, query, fragment))


def get_upgrade_candidates(url: str) -> list[str]:
    """Return ordered candidate URLs from highest-res to original fallback."""
    raw = str(url or "").strip()
    if not raw:
        return []
    candidates: list[str] = []
    upgraded = upgrade_cdn_url(raw)
    # For ArtStation `/large/`, also offer `/4k/` as a top candidate when probing
    if "artstation.com" in upgraded.lower() and "/large/" in upgraded:
        cand_4k = upgraded.replace("/large/", "/4k/", 1)
        if cand_4k not in candidates:
            candidates.append(cand_4k)
    if upgraded and upgraded not in candidates:
        candidates.append(upgraded)
    if raw not in candidates:
        candidates.append(raw)
    return candidates


def _build_head_headers(headers: dict[str, str] | None = None) -> dict[str, str]:
    merged = {"User-Agent": _DEFAULT_USER_AGENT, "Accept": "*/*"}
    if headers:
        merged.update({str(k): str(v) for k, v in headers.items() if k and v is not None})
    return merged


def _parse_content_length(headers: Any) -> int:
    try:
        raw = headers.get("Content-Length") or headers.get("content-length") or "0"
        return max(0, int(str(raw).split(",")[0].strip()))
    except (TypeError, ValueError):
        return 0


def _verify_head_urllib(
    url: str,
    *,
    timeout: float = 10.0,
    headers: dict[str, str] | None = None,
    verify_ssl: bool = True,
) -> HeadCheckResult:
    req_headers = _build_head_headers(headers)
    ctx = None if verify_ssl else ssl._create_unverified_context()

    for method, extra_headers in (("HEAD", {}), ("GET", {"Range": "bytes=0-0"})):
        hdrs = dict(req_headers)
        hdrs.update(extra_headers)
        req = urllib.request.Request(url, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                status = int(getattr(resp, "status", 200) or 200)
                resp_headers = resp.headers
                ctype = str(resp_headers.get("Content-Type") or "")
                clen = _parse_content_length(resp_headers)
                if method == "GET" and clen == 0:
                    crange = str(resp_headers.get("Content-Range") or "")
                    if "/" in crange:
                        try:
                            clen = max(0, int(crange.rsplit("/", 1)[-1].strip()))
                        except ValueError:
                            pass
                return HeadCheckResult(
                    url=url,
                    ok=200 <= status < 400,
                    status_code=status,
                    content_type=ctype,
                    content_length=clen,
                    final_url=str(resp.geturl() or url),
                )
        except urllib.error.HTTPError as exc:
            if method == "HEAD" and exc.code in {405, 501}:
                continue
            return HeadCheckResult(
                url=url,
                ok=False,
                status_code=int(exc.code),
                content_type=str(exc.headers.get("Content-Type") or "") if exc.headers else "",
                error=str(exc),
            )
        except Exception as exc:
            return HeadCheckResult(url=url, ok=False, error=str(exc))

    return HeadCheckResult(url=url, ok=False, error="HEAD failed")


def verify_url_head(
    url: str,
    *,
    timeout: float = 10.0,
    headers: dict[str, str] | None = None,
    verify_ssl: bool = True,
) -> HeadCheckResult:
    """Synchronously verify *url* using HTTP HEAD (with Range-GET fallback on 405)."""
    target = str(url or "").strip()
    if not target:
        return HeadCheckResult(url="", ok=False, error="Empty URL")

    req_headers = _build_head_headers(headers)

    if _has_module("httpx"):
        try:
            import httpx

            with httpx.Client(
                follow_redirects=True,
                timeout=timeout,
                verify=verify_ssl,
                headers=req_headers,
            ) as client:
                resp = client.head(target)
                if resp.status_code in {405, 501}:
                    resp = client.get(target, headers={"Range": "bytes=0-0"})
                return HeadCheckResult(
                    url=target,
                    ok=200 <= resp.status_code < 400,
                    status_code=int(resp.status_code),
                    content_type=str(resp.headers.get("content-type") or ""),
                    content_length=_parse_content_length(resp.headers),
                    final_url=str(resp.url),
                )
        except Exception as exc:
            return HeadCheckResult(url=target, ok=False, error=str(exc))

    if _has_module("curl_cffi"):
        try:
            from curl_cffi import requests as cf_requests

            resp = cf_requests.head(
                target,
                headers=req_headers,
                timeout=timeout,
                allow_redirects=True,
                verify=verify_ssl,
                impersonate="chrome",
            )
            if resp.status_code in {405, 501}:
                range_hdrs = dict(req_headers)
                range_hdrs["Range"] = "bytes=0-0"
                resp = cf_requests.get(
                    target,
                    headers=range_hdrs,
                    timeout=timeout,
                    allow_redirects=True,
                    verify=verify_ssl,
                    impersonate="chrome",
                )
            return HeadCheckResult(
                url=target,
                ok=200 <= int(resp.status_code) < 400,
                status_code=int(resp.status_code),
                content_type=str(resp.headers.get("content-type") or ""),
                content_length=_parse_content_length(resp.headers),
                final_url=str(getattr(resp, "url", target) or target),
            )
        except Exception:
            pass

    return _verify_head_urllib(target, timeout=timeout, headers=req_headers, verify_ssl=verify_ssl)


async def async_verify_url_head(
    url: str,
    *,
    timeout: float = 10.0,
    headers: dict[str, str] | None = None,
    verify_ssl: bool = True,
) -> HeadCheckResult:
    """Asynchronously verify *url* using HTTP HEAD (httpx -> curl_cffi -> urllib thread)."""
    target = str(url or "").strip()
    if not target:
        return HeadCheckResult(url="", ok=False, error="Empty URL")

    req_headers = _build_head_headers(headers)

    if _has_module("httpx"):
        try:
            import httpx

            http2_ok = _has_module("h2")
            async with httpx.AsyncClient(
                http2=http2_ok,
                follow_redirects=True,
                timeout=timeout,
                verify=verify_ssl,
                headers=req_headers,
            ) as client:
                resp = await client.head(target)
                if resp.status_code in {405, 501}:
                    resp = await client.get(target, headers={"Range": "bytes=0-0"})
                return HeadCheckResult(
                    url=target,
                    ok=200 <= resp.status_code < 400,
                    status_code=int(resp.status_code),
                    content_type=str(resp.headers.get("content-type") or ""),
                    content_length=_parse_content_length(resp.headers),
                    final_url=str(resp.url),
                )
        except Exception as exc:
            return HeadCheckResult(url=target, ok=False, error=str(exc))

    if _has_module("curl_cffi"):
        try:
            from curl_cffi.requests import AsyncSession

            async with AsyncSession(impersonate="chrome", verify=verify_ssl) as session:
                resp = await session.head(
                    target,
                    headers=req_headers,
                    timeout=timeout,
                    allow_redirects=True,
                )
                if int(resp.status_code) in {405, 501}:
                    range_hdrs = dict(req_headers)
                    range_hdrs["Range"] = "bytes=0-0"
                    resp = await session.get(
                        target,
                        headers=range_hdrs,
                        timeout=timeout,
                        allow_redirects=True,
                    )
                return HeadCheckResult(
                    url=target,
                    ok=200 <= int(resp.status_code) < 400,
                    status_code=int(resp.status_code),
                    content_type=str(resp.headers.get("content-type") or ""),
                    content_length=_parse_content_length(resp.headers),
                    final_url=str(getattr(resp, "url", target) or target),
                )
        except Exception:
            pass

    return await asyncio.to_thread(
        _verify_head_urllib,
        target,
        timeout=timeout,
        headers=req_headers,
        verify_ssl=verify_ssl,
    )


def resolve_best_image_url(
    url: str,
    *,
    verify_head: bool = False,
    timeout: float = 10.0,
    headers: dict[str, str] | None = None,
    verify_ssl: bool = True,
) -> tuple[str, HeadCheckResult | None]:
    """Return the best upgraded URL for *url*, verifying via HEAD when requested."""
    candidates = get_upgrade_candidates(url)
    if not candidates:
        return str(url or ""), None
    if not verify_head:
        return upgrade_cdn_url(url), None

    last_res: HeadCheckResult | None = None
    for cand in candidates:
        res = verify_url_head(cand, timeout=timeout, headers=headers, verify_ssl=verify_ssl)
        last_res = res
        if res.ok and (not res.content_type or res.is_image):
            return res.final_url or cand, res
    return str(url), last_res
