"""Async concurrent HTTP/2 image downloader with atomic .part writes, SHA-256 dedupe, and Private Mode caching."""

from __future__ import annotations

import asyncio
import hashlib
from http.cookiejar import MozillaCookieJar
import importlib.util
import logging
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Sequence
import urllib.request
from urllib.parse import urlsplit
import uuid

from ..config.manager import settings_manager
from ..config.paths import get_default_gallery_dl_path, get_default_output_dir
from ..core.cache_policy import get_cache_policy
from ..core.pacing import (
    DomainPacer,
    get_domain_pacer,
    is_rate_limit_error,
    normalize_batch_pacing,
    normalize_domain,
)
from .cdn_unresizer import _DEFAULT_USER_AGENT
from .models import (
    CONTENT_TYPE_TO_EXT,
    IMAGE_EXTENSIONS,
    RAW_IMAGE_EXTENSIONS,
    ImageAsset,
    ImageDownloadOptions,
    ImageJobResult,
    coerce_options,
    extract_domain,
    extract_ext_from_url,
    meets_min_resolution,
    normalize_image_ext,
    normalize_save_as,
    parse_min_resolution,
    sanitize_filename,
)
from .postprocess import postprocess_image

logger = logging.getLogger(__name__)

_CHUNK_SIZE = 64 * 1024

_NON_IMAGE_CONTENT_TYPES: frozenset[str] = frozenset(
    {
        "text/html",
        "application/xhtml+xml",
        "application/json",
        "text/plain",
        "application/xml",
        "text/xml",
    }
)

_DISGUISED_TEXT_PREFIXES: tuple[bytes, ...] = (
    b"<!doctype",
    b"<html",
    b"<head",
    b"<body",
    b"<script",
    b"<title",
    b"<error",
    b"<accessdenied",
)


def detect_magic_image_ext(head: bytes) -> str:
    """Identify image format from magic bytes, or return '' if unrecognized."""
    if not head:
        return ""
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brands = head[8:32].lower()
        if any(tag in brands for tag in (b"avif", b"avis")):
            return "avif"
        if any(tag in brands for tag in (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"miaf")):
            return "heic"
    if head.startswith(b"BM"):
        return "bmp"
    if head.startswith((b"II*\x00", b"MM\x00*")):
        return "tiff"
    if head.startswith((b"\x00\x00\x01\x00", b"\x00\x00\x02\x00")):
        return "ico"
    text_head = head.lstrip(b"\xef\xbb\xbf\r\n\t ").lower()
    if text_head.startswith(b"<svg") or (text_head.startswith(b"<?xml") and b"<svg" in text_head):
        return "svg"
    return ""


def validate_downloaded_image_payload(
    path: Path,
    *,
    content_type: str = "",
    expected_ext: str = "",
    allow_svg: bool = False,
) -> tuple[bool, str, str]:
    """Validate Content-Type and leading magic bytes on *path*.

    Returns ``(ok, detected_ext, error_reason)``.
    """
    ctype = str(content_type or "").split(";")[0].strip().lower()
    if ctype and (
        ctype in _NON_IMAGE_CONTENT_TYPES
        or (ctype.startswith("text/") and ctype != "image/svg+xml")
    ):
        return False, "", f"Rejected non-image Content-Type {ctype!r}"

    try:
        with path.open("rb") as fh:
            head = fh.read(512)
    except OSError as exc:
        return False, "", f"Unable to read downloaded payload: {exc}"

    if not head:
        return False, "", "Downloaded payload is empty (0 bytes)"

    stripped_low = head.lstrip(b"\xef\xbb\xbf\r\n\t ").lower()
    if any(stripped_low.startswith(prefix) for prefix in _DISGUISED_TEXT_PREFIXES):
        return False, "", "HTML/XML page disguised as image"

    if stripped_low.startswith((b"{", b"[")) and any(
        tok in stripped_low for tok in (b'"error"', b'"message"', b'"status"', b'"detail"')
    ):
        return False, "", "JSON error payload disguised as image"

    magic_ext = detect_magic_image_ext(head)
    if magic_ext == "svg":
        if not allow_svg:
            return False, "svg", "Unexpected SVG payload (expected raster image)"
        return True, "svg", ""

    if magic_ext:
        return True, magic_ext, ""

    exp_norm = normalize_image_ext(expected_ext)
    if exp_norm in RAW_IMAGE_EXTENSIONS:
        # Camera RAW formats (e.g. DNG/CR2/CR3/NEF/ARW/RAF) vary in header layout;
        # HTML/XML/JSON disguised payloads were already rejected above.
        return True, exp_norm, ""

    return False, "", "Unrecognized or corrupt image magic bytes"


class _ImageHTTPStatusError(RuntimeError):
    """HTTP status error preserving status code and headers (including Retry-After)."""

    def __init__(self, message: str, *, status_code: int, headers: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.headers = dict(headers or {})


def build_gallery_dl_pacing_args(
    url_or_host: str,
    *,
    batch_count: int | None = None,
    mode: str | None = None,
    pacer: DomainPacer | None = None,
) -> list[str]:
    """Return ``gallery-dl`` CLI sleep arguments derived from the domain pacing tier."""
    active_pacer = pacer if pacer is not None else get_domain_pacer()
    resolved_mode = normalize_batch_pacing(
        mode if mode is not None else settings_manager.get("batch_pacing", "auto")
    )
    plan = active_pacer.get_plan(url_or_host, batch_count=batch_count, mode=resolved_mode)
    if plan.max_jitter_seconds <= 0.0:
        return []
    args = ["--sleep", f"{plan.min_jitter_seconds:g}-{plan.max_jitter_seconds:g}"]
    req_sleep = plan.ytdlp_sleep_opts.get("sleep_interval_requests")
    if req_sleep and req_sleep > 0.0:
        args.extend(["--sleep-request", f"{req_sleep:g}"])
    return args


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def _thumb_cache_hash(url: str) -> str:
    return hashlib.sha256(str(url).encode("utf-8")).hexdigest()[:24]


def clear_private_session_state() -> None:
    """Clear ephemeral in-memory image preview caches without touching user deliverables."""
    try:
        policy = get_cache_policy()
        policy.clear_ephemeral_caches()
    except Exception as exc:
        logger.debug("Failed clearing private session state: %s", exc)


def _run_coro_sync(coro: Any) -> Any:
    """Execute *coro* synchronously even if an event loop is already running on this thread."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    result_box: dict[str, Any] = {}
    exc_box: dict[str, BaseException] = {}

    def _runner() -> None:
        try:
            result_box["value"] = asyncio.run(coro)
        except BaseException as exc:  # noqa: BLE001
            exc_box["error"] = exc

    t = threading.Thread(target=_runner, daemon=True)
    t.start()
    t.join()
    if "error" in exc_box:
        raise exc_box["error"]
    return result_box.get("value")


def _probe_image_dimensions(path: Path, ext_hint: str = "") -> tuple[int, int]:
    """Return ``(width, height)`` using Pillow if available, else ``(0, 0)``."""
    ext = normalize_image_ext(ext_hint or path.suffix)
    if ext == "svg" or ext in RAW_IMAGE_EXTENSIONS or not _has_module("PIL"):
        return 0, 0
    try:
        from PIL import Image

        with Image.open(path) as img:
            w, h = img.size
            return max(0, int(w)), max(0, int(h))
    except Exception:
        return 0, 0


def _hash_file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(_CHUNK_SIZE)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


class ImageDownloader:
    """Concurrent async image downloader supporting HTTP/2, pause/cancel, SHA-256 dedupe, and Private Mode."""

    def __init__(
        self,
        options: ImageDownloadOptions | dict[str, Any] | None = None,
        *,
        on_progress: Callable[[ImageAsset, int, int | None], None] | None = None,
        on_status: Callable[[ImageAsset, str, str], None] | None = None,
        on_log: Callable[[str], None] | None = None,
        on_item_done: Callable[[ImageJobResult], None] | None = None,
        cancel_event: threading.Event | None = None,
        pacer: DomainPacer | None = None,
        batch_pacing: str | None = None,
        rate_limit_retries: int = 1,
    ) -> None:
        raw_opts = options if isinstance(options, dict) else None
        self.options = coerce_options(options)
        self.on_progress = on_progress
        self.on_status = on_status
        self.on_log = on_log
        self.on_item_done = on_item_done
        self._cancel_event = cancel_event or threading.Event()
        self._pause_event = threading.Event()
        self._pause_event.set()  # Set means running (not paused)
        self._hash_lock: asyncio.Lock | None = None
        self._seen_hashes: dict[str, Path] = {}
        self._indexed_dirs: set[Path] = set()
        self._pacer: DomainPacer = pacer if pacer is not None else get_domain_pacer()
        if batch_pacing is not None:
            self._batch_pacing_override: str | None = normalize_batch_pacing(batch_pacing)
        elif raw_opts is not None and "batch_pacing" in raw_opts:
            self._batch_pacing_override = normalize_batch_pacing(raw_opts["batch_pacing"])
        else:
            self._batch_pacing_override = None
        self._rate_limit_retries: int = max(0, int(rate_limit_retries))

    def _resolve_batch_pacing_mode(self, options: ImageDownloadOptions | dict[str, Any] | None = None) -> str:
        if isinstance(options, dict) and "batch_pacing" in options and options["batch_pacing"] is not None:
            return normalize_batch_pacing(options["batch_pacing"])
        if self._batch_pacing_override is not None:
            return self._batch_pacing_override
        try:
            return normalize_batch_pacing(settings_manager.get("batch_pacing", "auto"))
        except Exception:
            return "auto"

    @staticmethod
    def _asset_domain_key(asset: ImageAsset) -> str:
        return normalize_domain(asset.url or asset.source_url or asset.domain)

    def pause(self) -> None:
        """Pause active streaming downloads without discarding partial files or completed outputs."""
        self._pause_event.clear()

    def resume(self) -> None:
        """Resume paused downloads."""
        self._pause_event.set()

    def is_paused(self) -> bool:
        return not self._pause_event.is_set()

    def cancel(self) -> None:
        """Cancel active downloads cleanly (waking any paused workers)."""
        self._cancel_event.set()
        self._pause_event.set()

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def clear_private_session_state(self) -> None:
        """Clear in-memory caches and ephemeral session state without deleting user deliverables."""
        clear_private_session_state()

    def _log(self, msg: str) -> None:
        if self.on_log is not None:
            try:
                self.on_log(msg)
            except Exception:
                pass
        logger.debug("%s", msg)

    def _notify_status(self, asset: ImageAsset, status: str, detail: str = "") -> None:
        if self.on_status is not None:
            try:
                self.on_status(asset, status, detail)
            except Exception:
                pass

    def _notify_progress(self, asset: ImageAsset, done: int, total: int | None) -> None:
        if self.on_progress is not None:
            try:
                self.on_progress(asset, done, total)
            except Exception:
                pass

    def _notify_item_done(self, result: ImageJobResult) -> None:
        if self.on_item_done is not None:
            try:
                self.on_item_done(result)
            except Exception:
                pass

    async def _wait_if_paused_or_cancelled(self) -> None:
        while not self._pause_event.is_set():
            if self._cancel_event.is_set():
                raise InterruptedError("Cancelled by user")
            await asyncio.sleep(0.05)
        if self._cancel_event.is_set():
            raise InterruptedError("Cancelled by user")

    def _resolve_base_output_dir(self, opts: ImageDownloadOptions) -> Path:
        raw = str(opts.output_dir or "").strip()
        if raw:
            base = Path(raw)
        else:
            base = Path(get_default_output_dir())
        base.mkdir(parents=True, exist_ok=True)
        return base

    def _resolve_target_dir(self, asset: ImageAsset, opts: ImageDownloadOptions) -> Path:
        base = self._resolve_base_output_dir(opts)
        structure = opts.folder_structure
        if structure == "gallery":
            sub = sanitize_filename(asset.gallery_name or asset.domain or "gallery", fallback="gallery")
            target = base / sub
        elif structure == "domain":
            sub = sanitize_filename(asset.domain or extract_domain(asset.url) or "unknown", fallback="unknown")
            target = base / sub
        else:
            target = base
        target.mkdir(parents=True, exist_ok=True)
        return target

    def _seed_existing_hashes(self, base_dir: Path, target_dir: Path) -> None:
        if get_cache_policy().is_private():
            return
        for scan_dir in (base_dir, target_dir):
            if scan_dir in self._indexed_dirs or not scan_dir.is_dir():
                continue
            self._indexed_dirs.add(scan_dir)
            for item in scan_dir.rglob("*") if scan_dir == base_dir else scan_dir.iterdir():
                if not item.is_file() or item.name.endswith(".part"):
                    continue
                ext = normalize_image_ext(item.suffix)
                if ext not in IMAGE_EXTENSIONS:
                    continue
                try:
                    digest = _hash_file_sha256(item)
                    self._seen_hashes.setdefault(digest, item)
                except OSError:
                    continue

    def _unique_destination(self, target_dir: Path, filename: str, target_ext: str) -> Path:
        cleaned = sanitize_filename(filename, fallback="image")
        stem, dot, orig_ext = cleaned.rpartition(".")
        if not dot or len(orig_ext) > 8:
            stem = cleaned
            orig_ext = ""
        ext = normalize_image_ext(target_ext or orig_ext) or "jpg"
        candidate = target_dir / f"{stem}.{ext}"
        counter = 1
        while candidate.exists():
            candidate = target_dir / f"{stem} ({counter}).{ext}"
            counter += 1
        return candidate

    def _cookie_header_for_url(self, url: str, cookies_file: str) -> str:
        if not cookies_file or not os.path.exists(cookies_file):
            return ""
        staged: Path | None = None
        try:
            tmp_dir = Path(get_cache_policy().get_temp_dir("ggu_img_"))
            tmp_dir.mkdir(parents=True, exist_ok=True)
            staged = tmp_dir / f"cookies_{os.getpid()}_{uuid.uuid4().hex[:8]}.txt"
            shutil.copy2(cookies_file, staged)
            jar = MozillaCookieJar()
            jar.load(str(staged), ignore_discard=True, ignore_expires=True)
            parts = urlsplit(url)
            host = (parts.hostname or "").lower()
            path = parts.path or "/"
            is_https = parts.scheme.lower() == "https"
            pairs: list[str] = []
            for c in jar:
                if c.secure and not is_https:
                    continue
                cdom = (c.domain or "").lstrip(".").lower()
                if not cdom:
                    continue
                if host == cdom or host.endswith(f".{cdom}"):
                    if path.startswith(c.path or "/"):
                        pairs.append(f"{c.name}={c.value}")
            return "; ".join(pairs)
        except Exception:
            return ""
        finally:
            if staged is not None:
                try:
                    staged.unlink(missing_ok=True)
                except OSError:
                    pass

    def _build_request_headers(self, asset: ImageAsset, opts: ImageDownloadOptions) -> dict[str, str]:
        headers: dict[str, str] = {
            "User-Agent": opts.user_agent or _DEFAULT_USER_AGENT,
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        }
        headers.update(opts.headers)
        headers.update(asset.headers)
        lower_keys = {k.lower() for k in headers}
        if "referer" not in lower_keys:
            dom = (asset.domain or extract_domain(asset.url)).lower()
            if dom.endswith(("pximg.net", "pixiv.net")):
                headers["Referer"] = "https://www.pixiv.net/"
            elif asset.source_url:
                headers["Referer"] = asset.source_url
        if opts.cookies_file and "cookie" not in {k.lower() for k in headers}:
            cookie_hdr = self._cookie_header_for_url(asset.url, opts.cookies_file)
            if cookie_hdr:
                headers["Cookie"] = cookie_hdr
        return headers

    async def _stream_to_part_httpx(
        self,
        client: Any,
        url: str,
        headers: dict[str, str],
        part_path: Path,
        asset: ImageAsset,
        timeout: float,
    ) -> tuple[str, str, int]:
        hasher = hashlib.sha256()
        total_written = 0
        async with client.stream("GET", url, headers=headers, timeout=timeout) as resp:
            resp.raise_for_status()
            ctype = str(resp.headers.get("content-type") or "").split(";")[0].strip().lower()
            try:
                total_len = int(resp.headers.get("content-length") or 0) or None
            except (TypeError, ValueError):
                total_len = None

            with part_path.open("wb") as fh:
                async for chunk in resp.aiter_bytes(_CHUNK_SIZE):
                    await self._wait_if_paused_or_cancelled()
                    if not chunk:
                        continue
                    fh.write(chunk)
                    hasher.update(chunk)
                    total_written += len(chunk)
                    self._notify_progress(asset, total_written, total_len)

        return hasher.hexdigest(), ctype, total_written

    async def _stream_to_part_curl_cffi(
        self,
        session: Any,
        url: str,
        headers: dict[str, str],
        part_path: Path,
        asset: ImageAsset,
        timeout: float,
    ) -> tuple[str, str, int]:
        hasher = hashlib.sha256()
        total_written = 0
        async with session.stream("GET", url, headers=headers, timeout=timeout, allow_redirects=True) as resp:
            if int(resp.status_code) >= 400:
                hdrs = dict(getattr(resp, "headers", None) or {})
                raise _ImageHTTPStatusError(
                    f"HTTP {resp.status_code} for {url}",
                    status_code=int(resp.status_code),
                    headers=hdrs,
                )
            ctype = str(resp.headers.get("content-type") or "").split(";")[0].strip().lower()
            try:
                total_len = int(resp.headers.get("content-length") or 0) or None
            except (TypeError, ValueError):
                total_len = None

            with part_path.open("wb") as fh:
                async for chunk in resp.aiter_content(chunk_size=_CHUNK_SIZE):
                    await self._wait_if_paused_or_cancelled()
                    if not chunk:
                        continue
                    fh.write(chunk)
                    hasher.update(chunk)
                    total_written += len(chunk)
                    self._notify_progress(asset, total_written, total_len)

        return hasher.hexdigest(), ctype, total_written

    def _stream_to_part_urllib_sync(
        self,
        url: str,
        headers: dict[str, str],
        part_path: Path,
        asset: ImageAsset,
        timeout: float,
        verify_ssl: bool,
    ) -> tuple[str, str, int]:
        ctx = None if verify_ssl else ssl._create_unverified_context()
        req = urllib.request.Request(url, headers=headers, method="GET")
        hasher = hashlib.sha256()
        total_written = 0
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            ctype = str(resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            try:
                total_len = int(resp.headers.get("Content-Length") or 0) or None
            except (TypeError, ValueError):
                total_len = None
            with part_path.open("wb") as fh:
                while True:
                    while not self._pause_event.is_set():
                        if self._cancel_event.is_set():
                            raise InterruptedError("Cancelled by user")
                        time.sleep(0.05)
                    if self._cancel_event.is_set():
                        raise InterruptedError("Cancelled by user")
                    chunk = resp.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    fh.write(chunk)
                    hasher.update(chunk)
                    total_written += len(chunk)
                    self._notify_progress(asset, total_written, total_len)
        return hasher.hexdigest(), ctype, total_written

    async def _download_single(
        self,
        asset: ImageAsset,
        opts: ImageDownloadOptions,
        semaphore: asyncio.Semaphore,
        http_client: Any = None,
        client_kind: str = "urllib",
        *,
        domain_batch_count: int = 1,
        pacing_mode: str = "auto",
    ) -> ImageJobResult:
        started = time.monotonic()
        if self._hash_lock is None:
            self._hash_lock = asyncio.Lock()

        min_px = parse_min_resolution(opts.min_resolution)
        if not meets_min_resolution(asset.width, asset.height, opts.min_resolution):
            res = ImageJobResult(
                asset=asset,
                url=asset.url,
                status="skipped",
                width=asset.width,
                height=asset.height,
                ext=asset.ext,
                engine=asset.engine,
                skipped_reason="below_min_resolution",
                elapsed_seconds=time.monotonic() - started,
            )
            self._notify_status(asset, "skipped", f"Below {min_px}px")
            self._notify_item_done(res)
            return res

        host = self._asset_domain_key(asset)
        max_attempts = 1 + self._rate_limit_retries

        for attempt in range(max_attempts):
            part_path: Path | None = None
            try:
                await self._wait_if_paused_or_cancelled()
                await self._pacer.async_wait_before_start(
                    host,
                    batch_count=domain_batch_count,
                    mode=pacing_mode,
                    cancel_event=self._cancel_event,
                    on_log=self._log,
                )
                await self._wait_if_paused_or_cancelled()

                async with semaphore:
                    await self._wait_if_paused_or_cancelled()
                    self._notify_status(asset, "downloading", asset.url)
                    target_dir = self._resolve_target_dir(asset, opts)

                    part_name = f".{sanitize_filename(asset.filename, fallback='img')}.{uuid.uuid4().hex[:8]}.part"
                    part_path = target_dir / part_name
                    headers = self._build_request_headers(asset, opts)

                    if client_kind == "httpx" and http_client is not None:
                        sha256_hex, ctype, bytes_dl = await self._stream_to_part_httpx(
                            http_client, asset.url, headers, part_path, asset, opts.timeout_seconds
                        )
                    elif client_kind == "curl_cffi" and http_client is not None:
                        sha256_hex, ctype, bytes_dl = await self._stream_to_part_curl_cffi(
                            http_client, asset.url, headers, part_path, asset, opts.timeout_seconds
                        )
                    else:
                        sha256_hex, ctype, bytes_dl = await asyncio.to_thread(
                            self._stream_to_part_urllib_sync,
                            asset.url,
                            headers,
                            part_path,
                            asset,
                            opts.timeout_seconds,
                            opts.verify_ssl,
                        )

                    await self._wait_if_paused_or_cancelled()
                    self._pacer.record_success(host)

                    # Universal Content-Type & Magic-Byte Gate before trusting/committing payload
                    raw_hint_ext = (
                        CONTENT_TYPE_TO_EXT.get(ctype, "")
                        or normalize_image_ext(asset.ext)
                        or extract_ext_from_url(asset.url)
                    )
                    allow_svg = (
                        normalize_save_as(opts.save_as) == "svg"
                        or extract_ext_from_url(asset.source_url) == "svg"
                        or (
                            (not asset.source_url or asset.source_url == asset.url)
                            and extract_ext_from_url(asset.url) == "svg"
                        )
                    )
                    valid_payload, magic_ext, payload_err = validate_downloaded_image_payload(
                        part_path,
                        content_type=ctype,
                        expected_ext=raw_hint_ext,
                        allow_svg=allow_svg,
                    )
                    if not valid_payload:
                        raise ValueError(f"{payload_err} for {asset.url}")

                    # Determine actual source extension (prefer verified magic bytes over URL guess)
                    inferred_ext = (
                        magic_ext
                        or raw_hint_ext
                        or "jpg"
                    )

                    # Probe real dimensions via Pillow
                    w, h = _probe_image_dimensions(part_path, inferred_ext)
                    if w == 0 and h == 0:
                        w, h = asset.width, asset.height

                    if not meets_min_resolution(w, h, opts.min_resolution):
                        part_path.unlink(missing_ok=True)
                        res = ImageJobResult(
                            asset=asset,
                            url=asset.url,
                            status="skipped",
                            sha256=sha256_hex,
                            bytes_downloaded=bytes_dl,
                            width=w,
                            height=h,
                            ext=inferred_ext,
                            engine=asset.engine,
                            skipped_reason="below_min_resolution",
                            elapsed_seconds=time.monotonic() - started,
                        )
                        self._notify_status(asset, "skipped", f"Below {min_px}px ({w}x{h})")
                        self._notify_item_done(res)
                        return res

                    save_as_norm = normalize_save_as(opts.save_as)
                    final_ext = inferred_ext if save_as_norm == "original" else save_as_norm

                    async with self._hash_lock:
                        if opts.dedupe_sha256:
                            self._seed_existing_hashes(self._resolve_base_output_dir(opts), target_dir)
                            existing = self._seen_hashes.get(sha256_hex)
                            if existing is not None:
                                part_path.unlink(missing_ok=True)
                                res = ImageJobResult(
                                    asset=asset,
                                    url=asset.url,
                                    status="skipped",
                                    output_path=str(existing),
                                    sha256=sha256_hex,
                                    bytes_downloaded=bytes_dl,
                                    width=w,
                                    height=h,
                                    ext=inferred_ext,
                                    engine=asset.engine,
                                    skipped_reason="duplicate_sha256",
                                    elapsed_seconds=time.monotonic() - started,
                                )
                                self._notify_status(asset, "skipped", "Skipped (Duplicate)")
                                self._notify_item_done(res)
                                return res

                        final_path = self._unique_destination(target_dir, asset.filename, final_ext)

                        needs_post = bool(opts.strip_exif) or (
                            save_as_norm != "original" and save_as_norm != inferred_ext
                        )
                        postprocessed = False
                        if needs_post:
                            self._notify_status(asset, "processing", f"Post-processing ({final_ext})")
                            # Stage with proper extension in cache-policy temp dir so ImageHandler/Pillow knows src_ext
                            tmp_dir = get_cache_policy().get_temp_dir("ggu_img_dl_")
                            tmp_dir.mkdir(parents=True, exist_ok=True)
                            tmp_src = tmp_dir / f"src_{uuid.uuid4().hex[:8]}.{inferred_ext}"
                            try:
                                await asyncio.to_thread(shutil.move, str(part_path), str(tmp_src))
                                part_path = None
                                await asyncio.to_thread(
                                    postprocess_image,
                                    tmp_src,
                                    final_path,
                                    target_format=save_as_norm,
                                    strip_exif=bool(opts.strip_exif),
                                    quality=opts.image_quality,
                                    cancel_event=self._cancel_event,
                                )
                                postprocessed = True
                            finally:
                                try:
                                    tmp_src.unlink(missing_ok=True)
                                except OSError:
                                    pass
                        else:
                            os.replace(part_path, final_path)
                            part_path = None

                        if opts.dedupe_sha256:
                            self._seen_hashes[sha256_hex] = final_path

                    res = ImageJobResult(
                        asset=asset,
                        url=asset.url,
                        status="completed",
                        output_path=str(final_path),
                        sha256=sha256_hex,
                        bytes_downloaded=bytes_dl,
                        width=w,
                        height=h,
                        ext=final_ext,
                        engine=asset.engine,
                        postprocessed=postprocessed,
                        elapsed_seconds=time.monotonic() - started,
                    )
                    self._notify_status(asset, "completed", final_path.name)
                    self._notify_item_done(res)
                    return res

            except InterruptedError as exc:
                if part_path is not None:
                    try:
                        part_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                res = ImageJobResult(
                    asset=asset,
                    url=asset.url,
                    status="cancelled",
                    ext=asset.ext,
                    engine=asset.engine,
                    error=str(exc),
                    elapsed_seconds=time.monotonic() - started,
                )
                self._notify_status(asset, "cancelled", str(exc))
                self._notify_item_done(res)
                return res
            except Exception as exc:
                if part_path is not None:
                    try:
                        part_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                if is_rate_limit_error(exc):
                    self._pacer.record_rate_limit(host, error=exc, on_log=self._log)
                    if attempt + 1 < max_attempts and not self._cancel_event.is_set():
                        continue
                self._log(f"[image-downloader] Failed {asset.url}: {exc}")
                res = ImageJobResult(
                    asset=asset,
                    url=asset.url,
                    status="failed",
                    ext=asset.ext,
                    engine=asset.engine,
                    error=str(exc),
                    elapsed_seconds=time.monotonic() - started,
                )
                self._notify_status(asset, "failed", str(exc))
                self._notify_item_done(res)
                return res

        # Unreachable safeguard
        res = ImageJobResult(
            asset=asset,
            url=asset.url,
            status="failed",
            ext=asset.ext,
            engine=asset.engine,
            error="Rate limit retries exhausted",
            elapsed_seconds=time.monotonic() - started,
        )
        self._notify_status(asset, "failed", res.error)
        self._notify_item_done(res)
        return res

    async def download_asset(
        self,
        asset: ImageAsset,
        options: ImageDownloadOptions | dict[str, Any] | None = None,
    ) -> ImageJobResult:
        """Download a single :class:`ImageAsset` asynchronously."""
        results = await self.download_all([asset], options=options)
        return results[0]

    async def download_all(
        self,
        assets: Sequence[ImageAsset],
        options: ImageDownloadOptions | dict[str, Any] | None = None,
    ) -> list[ImageJobResult]:
        """Download *assets* concurrently using HTTP/2 (when available) and bounded semaphore."""
        opts = coerce_options(options) if options is not None else self.options
        selected_assets = [a for a in (assets or []) if a.selected]
        if not selected_assets:
            return []

        pacing_mode = self._resolve_batch_pacing_mode(options)
        domain_keys = [self._asset_domain_key(a) for a in selected_assets]
        domain_batch_counts = self._pacer.register_batch(domain_keys)

        self._hash_lock = asyncio.Lock()
        semaphore = asyncio.Semaphore(opts.parallel_streams)

        try:
            if _has_module("httpx"):
                import httpx

                http2_ok = _has_module("h2")
                async with httpx.AsyncClient(
                    http2=http2_ok,
                    follow_redirects=True,
                    verify=opts.verify_ssl,
                    timeout=opts.timeout_seconds,
                ) as client:
                    tasks = [
                        self._download_single(
                            asset,
                            opts,
                            semaphore,
                            http_client=client,
                            client_kind="httpx",
                            domain_batch_count=domain_batch_counts.get(host, 1),
                            pacing_mode=pacing_mode,
                        )
                        for asset, host in zip(selected_assets, domain_keys, strict=True)
                    ]
                    return list(await asyncio.gather(*tasks))

            if _has_module("curl_cffi"):
                from curl_cffi.requests import AsyncSession

                async with AsyncSession(
                    impersonate="chrome",
                    verify=opts.verify_ssl,
                    max_clients=max(10, opts.parallel_streams * 2),
                ) as session:
                    tasks = [
                        self._download_single(
                            asset,
                            opts,
                            semaphore,
                            http_client=session,
                            client_kind="curl_cffi",
                            domain_batch_count=domain_batch_counts.get(host, 1),
                            pacing_mode=pacing_mode,
                        )
                        for asset, host in zip(selected_assets, domain_keys, strict=True)
                    ]
                    return list(await asyncio.gather(*tasks))

            tasks = [
                self._download_single(
                    asset,
                    opts,
                    semaphore,
                    http_client=None,
                    client_kind="urllib",
                    domain_batch_count=domain_batch_counts.get(host, 1),
                    pacing_mode=pacing_mode,
                )
                for asset, host in zip(selected_assets, domain_keys, strict=True)
            ]
            return list(await asyncio.gather(*tasks))
        finally:
            self._pacer.release_batch(domain_keys)

    def download_all_sync(
        self,
        assets: Sequence[ImageAsset],
        options: ImageDownloadOptions | dict[str, Any] | None = None,
    ) -> list[ImageJobResult]:
        """Synchronous convenience wrapper around :meth:`download_all`."""
        return _run_coro_sync(self.download_all(assets, options=options))

    def run_gallery_dl(
        self,
        urls: Sequence[str],
        options: ImageDownloadOptions | dict[str, Any] | None = None,
        *,
        extra_args: Sequence[str] | None = None,
    ) -> list[ImageJobResult]:
        """Run ``gallery-dl`` for *urls* with shared domain pacing and 429 cooldown handling."""
        opts = coerce_options(options) if options is not None else self.options
        clean_urls = [str(u or "").strip() for u in (urls or []) if str(u or "").strip()]
        if not clean_urls:
            return []

        gdl_bin = get_default_gallery_dl_path()
        if gdl_bin:
            base_cmd = [gdl_bin]
        elif not getattr(sys, "frozen", False) and _has_module("gallery_dl"):
            base_cmd = [sys.executable, "-m", "gallery_dl"]
        else:
            raise RuntimeError("gallery-dl is not installed")

        pacing_mode = self._resolve_batch_pacing_mode(options)
        target_dir = self._resolve_base_output_dir(opts)
        domain_keys = [normalize_domain(u) for u in clean_urls]
        domain_batch_counts = self._pacer.register_batch(domain_keys)
        results: list[ImageJobResult] = []

        env = os.environ.copy()
        if get_cache_policy().is_private():
            env["GALLERYDL_CACHE"] = ""

        try:
            for url, host in zip(clean_urls, domain_keys, strict=True):
                started = time.monotonic()
                batch_count = domain_batch_counts.get(host, 1)
                max_attempts = 1 + self._rate_limit_retries
                job_result: ImageJobResult | None = None

                for attempt in range(max_attempts):
                    if self._cancel_event.is_set():
                        job_result = ImageJobResult(
                            url=url,
                            status="cancelled",
                            engine="gallery-dl",
                            error="Cancelled by user",
                            elapsed_seconds=time.monotonic() - started,
                        )
                        break

                    self._pacer.wait_before_start(
                        host,
                        batch_count=batch_count,
                        mode=pacing_mode,
                        cancel_event=self._cancel_event,
                        on_log=self._log,
                    )
                    if self._cancel_event.is_set():
                        job_result = ImageJobResult(
                            url=url,
                            status="cancelled",
                            engine="gallery-dl",
                            error="Cancelled by user",
                            elapsed_seconds=time.monotonic() - started,
                        )
                        break

                    cmd = list(base_cmd)
                    cmd.extend(["-d", str(target_dir)])
                    cmd.extend(
                        build_gallery_dl_pacing_args(
                            host,
                            batch_count=batch_count,
                            mode=pacing_mode,
                            pacer=self._pacer,
                        )
                    )
                    if opts.cookies_file and os.path.exists(opts.cookies_file):
                        cmd.extend(["--cookies", opts.cookies_file])
                    if extra_args:
                        cmd.extend(str(a) for a in extra_args)
                    cmd.append(url)

                    try:
                        proc = subprocess.run(
                            cmd,
                            capture_output=True,
                            text=True,
                            timeout=max(30.0, float(opts.timeout_seconds)),
                            env=env,
                            check=False,
                        )
                    except Exception as exc:
                        if is_rate_limit_error(exc):
                            self._pacer.record_rate_limit(host, error=exc, on_log=self._log)
                            if attempt + 1 < max_attempts and not self._cancel_event.is_set():
                                continue
                        job_result = ImageJobResult(
                            url=url,
                            status="failed",
                            engine="gallery-dl",
                            error=str(exc),
                            elapsed_seconds=time.monotonic() - started,
                        )
                        break

                    combined_out = "\n".join(p for p in (proc.stderr, proc.stdout) if p).strip()
                    if proc.returncode == 0:
                        allow_svg = normalize_save_as(opts.save_as) == "svg" or extract_ext_from_url(url) == "svg"
                        for item in target_dir.rglob("*"):
                            if not item.is_file() or item.name.endswith(".part"):
                                continue
                            ok_file, _m_ext, _err = validate_downloaded_image_payload(
                                item,
                                expected_ext=normalize_image_ext(item.suffix),
                                allow_svg=allow_svg,
                            )
                            if not ok_file:
                                try:
                                    item.unlink(missing_ok=True)
                                except OSError:
                                    pass
                        self._pacer.record_success(host)
                        job_result = ImageJobResult(
                            url=url,
                            status="completed",
                            output_path=str(target_dir),
                            engine="gallery-dl",
                            elapsed_seconds=time.monotonic() - started,
                        )
                        break

                    if is_rate_limit_error(combined_out):
                        self._pacer.record_rate_limit(host, error=combined_out, on_log=self._log)
                        if attempt + 1 < max_attempts and not self._cancel_event.is_set():
                            continue

                    err_msg = combined_out or f"gallery-dl exited with code {proc.returncode}"
                    self._log(f"[gallery-dl] Failed {url}: {err_msg}")
                    job_result = ImageJobResult(
                        url=url,
                        status="failed",
                        engine="gallery-dl",
                        error=err_msg,
                        elapsed_seconds=time.monotonic() - started,
                    )
                    break

                if job_result is not None:
                    self._notify_item_done(job_result)
                    results.append(job_result)
            return results
        finally:
            self._pacer.release_batch(domain_keys)

    async def fetch_thumbnail(
        self,
        url: str,
        *,
        max_bytes: int = 5 * 1024 * 1024,
        headers: dict[str, str] | None = None,
    ) -> bytes | None:
        """Fetch thumbnail preview bytes, respecting ``get_cache_policy()`` (RAM in Private, disk in Normal)."""
        target = str(url or "").strip()
        if not target:
            return None

        policy = get_cache_policy()
        cache_key = f"img_thumb:{target}"

        if policy.is_private():
            cached = policy.get_cached_metadata(cache_key)
            if isinstance(cached, (bytes, bytearray)):
                return bytes(cached)
        else:
            thumb_dir = policy.get_thumbnail_dir()
            if thumb_dir is not None:
                disk_path = Path(thumb_dir) / f"{_thumb_cache_hash(target)}.bin"
                try:
                    if disk_path.is_file():
                        return disk_path.read_bytes()
                except OSError:
                    pass

        req_headers = {"User-Agent": self.options.user_agent or _DEFAULT_USER_AGENT, "Accept": "image/*,*/*;q=0.8"}
        req_headers.update(self.options.headers)
        if headers:
            req_headers.update({str(k): str(v) for k, v in headers.items() if k and v is not None})

        raw_bytes: bytes | None = None
        try:
            if _has_module("httpx"):
                import httpx

                async with httpx.AsyncClient(
                    http2=_has_module("h2"),
                    follow_redirects=True,
                    verify=self.options.verify_ssl,
                    timeout=min(self.options.timeout_seconds, 12.0),
                ) as client:
                    resp = await client.get(target, headers=req_headers)
                    if resp.status_code < 400:
                        raw_bytes = resp.content[:max_bytes]
            elif _has_module("curl_cffi"):
                from curl_cffi.requests import AsyncSession

                async with AsyncSession(impersonate="chrome", verify=self.options.verify_ssl) as session:
                    resp = await session.get(
                        target,
                        headers=req_headers,
                        timeout=min(self.options.timeout_seconds, 12.0),
                        allow_redirects=True,
                    )
                    if int(resp.status_code) < 400:
                        raw_bytes = bytes(resp.content)[:max_bytes]
            else:
                def _urllib_get() -> bytes:
                    ctx = None if self.options.verify_ssl else ssl._create_unverified_context()
                    req = urllib.request.Request(target, headers=req_headers, method="GET")
                    with urllib.request.urlopen(req, timeout=min(self.options.timeout_seconds, 12.0), context=ctx) as r:
                        return r.read(max_bytes)

                raw_bytes = await asyncio.to_thread(_urllib_get)
        except Exception as exc:
            self._log(f"[thumb] Preview fetch failed for {target}: {exc}")
            return None

        if not raw_bytes:
            return None

        if policy.is_private():
            policy.set_cached_metadata(cache_key, raw_bytes)
        else:
            thumb_dir = policy.get_thumbnail_dir()
            if thumb_dir is not None:
                try:
                    dest_dir = Path(thumb_dir)
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    dest = dest_dir / f"{_thumb_cache_hash(target)}.bin"
                    tmp = dest.with_suffix(f".{uuid.uuid4().hex[:6]}.tmp")
                    tmp.write_bytes(raw_bytes)
                    os.replace(tmp, dest)
                except OSError:
                    pass
            else:
                policy.set_cached_metadata(cache_key, raw_bytes)

        return raw_bytes

    def fetch_thumbnail_sync(
        self,
        url: str,
        *,
        max_bytes: int = 5 * 1024 * 1024,
        headers: dict[str, str] | None = None,
    ) -> bytes | None:
        """Synchronous convenience wrapper around :meth:`fetch_thumbnail`."""
        return _run_coro_sync(self.fetch_thumbnail(url, max_bytes=max_bytes, headers=headers))
