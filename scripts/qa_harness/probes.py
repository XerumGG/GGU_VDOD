"""Reusable media, image, metadata, and engine-log probes for QA suites."""

from __future__ import annotations

import logging
import os
import re
import shutil
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .core import ensure_src_on_path, get_repo_root

ensure_src_on_path()

from PIL import Image

from ggu_vdod.config.paths import get_default_ffprobe_path
from ggu_vdod.core.constants import VIDEO_SIDECAR_EXTENSIONS
from ggu_vdod.services.probe import get_ffprobe_binary_path, probe_media_file

_METADATA_YEAR_RE = re.compile(r"^\d{4}$")
_HW_ENC_LOG_RE = re.compile(r"Hardware re-encoding to \S+ using (\S+)", re.IGNORECASE)
_HW_FAIL_LOG_RE = re.compile(r"Hardware encode (?:using '([^']+)'|\(([^)]+)\)) failed", re.IGNORECASE)
_CPU_FALLBACK_RE = re.compile(
    r"(?:falling back to CPU encoder '([^']+)'|retrying with CPU encoder)",
    re.IGNORECASE,
)
_SLEEP_INTERVAL_RE = re.compile(r"sleep_interval_requests\s*[:=]\s*(\d+(?:\.\d+)?)", re.IGNORECASE)

_SIDECAR_ONLY_EXTS = frozenset(
    {".vtt", ".srt", ".ass", ".lrc", ".json", ".description", ".txt", ".part", ".ytdl"}
)


def locate_ffprobe(custom_ffmpeg_path: str = "") -> str | None:
    """Locate a working ``ffprobe`` executable across app bundle, repo, and system PATH."""
    resolved = get_ffprobe_binary_path(custom_ffmpeg_path)
    if resolved and os.path.exists(resolved):
        return resolved

    default_exe = get_default_ffprobe_path()
    if default_exe and os.path.exists(default_exe):
        return default_exe

    exe_name = "ffprobe.exe" if os.name == "nt" else "ffprobe"
    repo_root = get_repo_root()
    for candidate in (
        repo_root / "ffmpeg" / exe_name,
        repo_root / "bin" / exe_name,
    ):
        if candidate.is_file():
            return str(candidate)

    which_exe = shutil.which("ffprobe")
    if which_exe and os.path.exists(which_exe):
        return which_exe
    return None


def require_ffprobe(custom_ffmpeg_path: str = "") -> str:
    """Return a located ``ffprobe`` path or raise ``FileNotFoundError``."""
    exe = locate_ffprobe(custom_ffmpeg_path)
    if not exe:
        raise FileNotFoundError("ffprobe binary not found in repo ffmpeg/, bin/, or PATH")
    return exe


def check_file_size(path: Path | str, *, min_bytes: int = 1) -> tuple[bool, int, str]:
    """Verify *path* exists as a regular file and meets *min_bytes*."""
    target = Path(path)
    if not target.exists():
        return False, 0, f"Output file does not exist: {target}"
    if not target.is_file():
        return False, 0, f"Output path is not a regular file: {target}"
    size = target.stat().st_size
    if size < min_bytes:
        return False, size, f"Output file too small ({size} bytes < {min_bytes} bytes): {target.name}"
    return True, size, ""


def extract_metadata_date(tags: dict[str, Any] | None) -> str:
    """Extract the ``date`` tag case-insensitively from format tags."""
    if not isinstance(tags, dict):
        return ""
    for key, val in tags.items():
        if str(key).strip().lower() == "date":
            return str(val or "").strip()
    return ""


def validate_metadata_date(
    tags_or_date: dict[str, Any] | str | None,
    *,
    required: bool = False,
) -> tuple[bool, str, str]:
    """Validate metadata ``date`` is strictly 4 digits (``^\\d{4}$``) when present.

    Explicitly rejects corrupt values like ``65431`` or 8-digit ``YYYYMMDD`` strings.
    Returns ``(ok, date_value, reason)``.
    """
    value = extract_metadata_date(tags_or_date) if isinstance(tags_or_date, dict) else str(tags_or_date or "").strip()
    if not value:
        if required:
            return False, "", "Missing metadata date tag"
        return True, "", ""
    if value == "65431" or not _METADATA_YEAR_RE.fullmatch(value):
        return (
            False,
            value,
            f"Invalid metadata date {value!r}: expected strictly 4-digit year (^\\d{{4}}$)",
        )
    return True, value, ""


@dataclass
class MediaProbeSummary:
    """Structured ffprobe inspection output for a single media file."""

    path: Path
    exists: bool
    size_bytes: int
    size_mb: float
    format_name: str
    duration_sec: float | None
    vcodec: str
    acodec: str
    width: int
    height: int
    resolution: str
    pix_fmt: str
    video_streams: list[dict[str, Any]] = field(default_factory=list)
    audio_streams: list[dict[str, Any]] = field(default_factory=list)
    attached_pic_count: int = 0
    tags: dict[str, Any] = field(default_factory=dict)
    metadata_date: str = ""
    is_healthy: bool = False
    raw: dict[str, Any] = field(default_factory=dict)


def probe_media(
    path: Path | str,
    *,
    ffprobe_path: str = "",
    timeout: int = 15,
) -> MediaProbeSummary:
    """Run ``ffprobe`` on *path* and return a normalized :class:`MediaProbeSummary`."""
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(f"Media file not found: {target}")

    size_bytes = target.stat().st_size
    size_mb = round(size_bytes / (1024.0 * 1024.0), 3)
    ffprobe_exe = require_ffprobe(ffprobe_path)

    result = probe_media_file(str(target), ffprobe_path=ffprobe_exe, timeout=timeout)
    if not result.get("success"):
        raise RuntimeError(result.get("error") or f"ffprobe failed on {target}")

    raw_json = result.get("raw_json") or {}
    raw_streams = raw_json.get("streams") or []
    raw_format = raw_json.get("format") or {}

    video_streams: list[dict[str, Any]] = []
    audio_streams: list[dict[str, Any]] = []
    attached_pic_count = 0

    for stream in raw_streams:
        codec_type = str(stream.get("codec_type") or "").lower()
        if codec_type == "video":
            disposition = stream.get("disposition") or {}
            if isinstance(disposition, dict) and bool(disposition.get("attached_pic")):
                attached_pic_count += 1
                continue
            video_streams.append(stream)
        elif codec_type == "audio":
            audio_streams.append(stream)

    first_video = video_streams[0] if video_streams else {}
    first_audio = audio_streams[0] if audio_streams else {}

    width = int(first_video.get("width") or 0)
    height = int(first_video.get("height") or 0)
    resolution = f"{width}x{height}" if width > 0 and height > 0 else ""

    vcodec = str(first_video.get("codec_name") or "").strip().lower()
    acodec = str(first_audio.get("codec_name") or "").strip().lower()
    pix_fmt = str(first_video.get("pix_fmt") or "").strip().lower()

    raw_duration = raw_format.get("duration") or result.get("duration")
    try:
        duration_sec = float(raw_duration) if raw_duration is not None else None
    except (TypeError, ValueError):
        duration_sec = None

    tags = raw_format.get("tags") if isinstance(raw_format.get("tags"), dict) else {}
    metadata_date = extract_metadata_date(tags)
    format_name = str(raw_format.get("format_name") or result.get("format_name") or "").strip()

    return MediaProbeSummary(
        path=target,
        exists=True,
        size_bytes=size_bytes,
        size_mb=size_mb,
        format_name=format_name,
        duration_sec=duration_sec,
        vcodec=vcodec,
        acodec=acodec,
        width=width,
        height=height,
        resolution=resolution,
        pix_fmt=pix_fmt,
        video_streams=video_streams,
        audio_streams=audio_streams,
        attached_pic_count=attached_pic_count,
        tags=tags,
        metadata_date=metadata_date,
        is_healthy=bool(result.get("is_healthy")),
        raw=raw_json,
    )


@dataclass(frozen=True)
class ImageProbeSummary:
    """Structured Pillow inspection output for an image file."""

    path: Path
    size_bytes: int
    size_mb: float
    image_format: str
    mode: str
    width: int
    height: int
    resolution: str


def probe_image(path: Path | str, *, min_bytes: int = 100) -> ImageProbeSummary:
    """Inspect an image file via Pillow, verifying integrity and non-zero dimensions."""
    target = Path(path)
    ok, size_bytes, reason = check_file_size(target, min_bytes=min_bytes)
    if not ok:
        raise ValueError(reason)

    with Image.open(target) as img:
        img.verify()

    with Image.open(target) as img:
        width, height = img.size
        image_format = str(img.format or "").strip().lower()
        mode = str(img.mode or "").strip()

    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid image dimensions {width}x{height} for {target.name}")

    return ImageProbeSummary(
        path=target,
        size_bytes=size_bytes,
        size_mb=round(size_bytes / (1024.0 * 1024.0), 3),
        image_format=image_format,
        mode=mode,
        width=width,
        height=height,
        resolution=f"{width}x{height}",
    )


def check_duration_close(
    actual_sec: float | None,
    expected_sec: float | None,
    *,
    tolerance_sec: float = 3.0,
) -> tuple[bool, str]:
    """Verify *actual_sec* is positive and within *tolerance_sec* of *expected_sec*."""
    if actual_sec is None or actual_sec <= 0.0:
        return False, f"Invalid or zero duration: {actual_sec}"
    if expected_sec is None or expected_sec <= 0.0:
        return True, ""
    delta = abs(actual_sec - expected_sec)
    if delta > tolerance_sec:
        return (
            False,
            f"Duration mismatch: actual={actual_sec:.2f}s vs source={expected_sec:.2f}s (delta={delta:.2f}s > {tolerance_sec:.2f}s)",
        )
    return True, ""


def check_resolution_tier(
    actual_width: int,
    actual_height: int,
    requested_height: int,
    *,
    min_ratio: float = 0.5,
) -> tuple[bool, str]:
    """Verify output video height is ``<= requested_height`` and matches the tier."""
    if actual_width <= 0 or actual_height <= 0:
        return False, f"Invalid video dimensions: {actual_width}x{actual_height}"
    if actual_height > requested_height:
        return (
            False,
            f"Output height {actual_height}px exceeds requested tier {requested_height}p",
        )
    min_expected = max(1, int(requested_height * min_ratio))
    if actual_height < min_expected:
        return (
            False,
            f"Output height {actual_height}px below expected tier floor {min_expected}px for {requested_height}p",
        )
    return True, ""


class _CaptureLoggingHandler(logging.Handler):
    def __init__(self, sink: EngineLogCapture) -> None:
        super().__init__(level=logging.DEBUG)
        self._sink = sink

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
        except (ValueError, TypeError):
            msg = record.getMessage()
        self._sink.append(f"[{record.levelname}] {record.name}: {msg}")


class EngineLogCapture:
    """Thread-safe collector capturing both engine callbacks and ``ggu_vdod`` Python logs."""

    def __init__(self, logger_name: str = "ggu_vdod") -> None:
        self._logger_name = logger_name
        self._lock = threading.Lock()
        self._lines: list[str] = []
        self._handler: _CaptureLoggingHandler | None = None

    def __enter__(self) -> EngineLogCapture:  # noqa: PYI034
        target_logger = logging.getLogger(self._logger_name)
        self._handler = _CaptureLoggingHandler(self)
        target_logger.addHandler(self._handler)
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._handler is not None:
            logging.getLogger(self._logger_name).removeHandler(self._handler)
            self._handler = None

    def append(self, message: str) -> None:
        """Append one log line cleanly."""
        text = str(message or "").rstrip()
        if not text:
            return
        with self._lock:
            self._lines.extend(line for line in text.splitlines() if line.strip())

    def log_callback(self, message: str) -> None:
        """Callback suitable for ``DownloadEngine(..., log=cap.log_callback)``."""
        self.append(message)

    def status_callback(self, message: str) -> None:
        """Callback suitable for ``DownloadEngine(..., status=cap.status_callback)``."""
        if message:
            self.append(f"[STATUS] {message}")

    def error_callback(self, url: str, message: str) -> None:
        """Callback suitable for ``DownloadEngine(..., error=cap.error_callback)``."""
        self.append(f"[ERROR] {url}: {message}" if url else f"[ERROR] {message}")

    @property
    def lines(self) -> list[str]:
        with self._lock:
            return list(self._lines)

    def text(self) -> str:
        return "\n".join(self.lines)


@dataclass(frozen=True)
class EngineLogInspection:
    """Parsed diagnostics extracted from captured ``ggu_vdod`` engine logs."""

    used_passthrough: bool
    used_audio_only_copy: bool
    used_gpu: bool
    gpu_encoder: str
    fell_back_to_cpu: bool
    cpu_encoder: str
    encode_path: str
    pacing_activated: bool
    pacing_sleep_interval_requests: float | None
    pacing_cooldown_triggered: bool
    rate_limit_429_seen: bool
    matched_lines: list[str] = field(default_factory=list)


def inspect_engine_logs(logs: Sequence[str] | str | EngineLogCapture) -> EngineLogInspection:
    """Parse captured engine/postprocessor logs for passthrough, GPU, CPU fallback, and pacing."""
    if isinstance(logs, EngineLogCapture):
        lines = logs.lines
    elif isinstance(logs, str):
        lines = [line.strip() for line in logs.splitlines() if line.strip()]
    else:
        lines = [str(line).strip() for line in logs if str(line).strip()]

    used_passthrough = False
    used_audio_only_copy = False
    gpu_encoder = ""
    gpu_failed = False
    fell_back_to_cpu = False
    cpu_encoder = ""
    pacing_activated = False
    sleep_interval_requests: float | None = None
    pacing_cooldown_triggered = False
    rate_limit_429_seen = False
    matched_lines: list[str] = []

    for line in lines:
        low = line.lower()

        if (
            "smart passthrough" in low
            or "with -c copy" in low
            or "skipping re-encode (0% transcode)" in low
            or "-c copy" in low
        ):
            used_passthrough = True
            matched_lines.append(line)

        if "-c:v copy" in low or "copying video stream (-c:v copy)" in low:
            used_audio_only_copy = True
            matched_lines.append(line)

        hw_match = _HW_ENC_LOG_RE.search(line)
        if hw_match:
            gpu_encoder = hw_match.group(1).strip()
            matched_lines.append(line)

        if _HW_FAIL_LOG_RE.search(line):
            gpu_failed = True
            matched_lines.append(line)

        cpu_match = _CPU_FALLBACK_RE.search(line)
        if cpu_match:
            fell_back_to_cpu = True
            if cpu_match.group(1):
                cpu_encoder = cpu_match.group(1).strip()
            matched_lines.append(line)
        elif "re-encoding media to" in low and not gpu_encoder:
            matched_lines.append(line)

        if "domainpacer" in low or "pacing:" in low or "jitter" in low:
            pacing_activated = True
            matched_lines.append(line)

        sleep_match = _SLEEP_INTERVAL_RE.search(line)
        if sleep_match:
            pacing_activated = True
            sleep_interval_requests = float(sleep_match.group(1))
            matched_lines.append(line)

        if "cooling down" in low and "rate-limit protection" in low:
            pacing_cooldown_triggered = True
            matched_lines.append(line)

        if "http error 429" in low or "429 too many requests" in low or "status 429" in low:
            rate_limit_429_seen = True
            matched_lines.append(line)

    used_gpu = bool(gpu_encoder) and not gpu_failed and not fell_back_to_cpu

    if used_audio_only_copy:
        encode_path = "audio_only_copy"
    elif used_passthrough:
        encode_path = "passthrough"
    elif used_gpu:
        encode_path = f"gpu:{gpu_encoder}"
    elif (
        fell_back_to_cpu
        or cpu_encoder
        or any("re-encoding media to" in line.lower() for line in lines)
    ):
        encode_path = f"cpu:{cpu_encoder or 'software'}"
    else:
        encode_path = "n/a"

    return EngineLogInspection(
        used_passthrough=used_passthrough,
        used_audio_only_copy=used_audio_only_copy,
        used_gpu=used_gpu,
        gpu_encoder=gpu_encoder,
        fell_back_to_cpu=fell_back_to_cpu,
        cpu_encoder=cpu_encoder,
        encode_path=encode_path,
        pacing_activated=pacing_activated,
        pacing_sleep_interval_requests=sleep_interval_requests,
        pacing_cooldown_triggered=pacing_cooldown_triggered,
        rate_limit_429_seen=rate_limit_429_seen,
        matched_lines=matched_lines,
    )


def find_primary_media_file(
    directory: Path | str,
    *,
    preferred_exts: Sequence[str] | None = None,
) -> Path | None:
    """Locate the primary produced media file inside *directory*, skipping sidecars."""
    root = Path(directory)
    if not root.is_dir():
        return None

    allowed = {f".{ext.lower().lstrip('.')}" for ext in preferred_exts} if preferred_exts else None
    candidates: list[Path] = []
    for entry in root.rglob("*"):
        if not entry.is_file():
            continue
        suffix = entry.suffix.lower()
        if suffix in _SIDECAR_ONLY_EXTS:
            continue
        if allowed is not None:
            if suffix in allowed:
                candidates.append(entry)
        elif suffix in VIDEO_SIDECAR_EXTENSIONS or suffix not in _SIDECAR_ONLY_EXTS:
            candidates.append(entry)

    if not candidates:
        return None
    candidates.sort(key=lambda p: p.stat().st_size, reverse=True)
    return candidates[0]


@dataclass(frozen=True)
class PacingInspection:
    """Structured verification state for ``DomainPacer`` and yt-dlp sleep options."""

    host: str
    mode: str
    batch_count: int
    tier: int
    min_jitter_seconds: float
    max_jitter_seconds: float
    sleep_interval_requests: float | None
    domain_next_start: float
    cooldown_remaining: float
    jitter_active: bool
    sleep_opts_active: bool
    rate_limit_429_seen: bool


def inspect_engine_pacing(
    engine: Any,
    url: str,
    *,
    batch_count: int | None = None,
    mode: str = "auto",
    logs: Sequence[str] | str | EngineLogCapture | None = None,
) -> PacingInspection:
    """Inspect ``DownloadEngine.pacer``, ``build_ytdlp_options``, and optional logs."""
    pacer = engine.pacer
    plan = pacer.get_plan(url, batch_count=batch_count, mode=mode)
    ydl_opts = engine.build_ytdlp_options(url, dict(engine.settings))
    raw_sleep = ydl_opts.get("sleep_interval_requests")
    sleep_interval = float(raw_sleep) if raw_sleep is not None else None
    next_start_map = getattr(pacer, "_domain_next_start", {})
    domain_next_start = float(next_start_map.get(plan.host, 0.0) or 0.0)
    cooldown_remaining = float(pacer.get_cooldown_remaining(url))
    log_info = inspect_engine_logs(logs) if logs is not None else None

    return PacingInspection(
        host=plan.host,
        mode=plan.mode,
        batch_count=plan.batch_count,
        tier=plan.tier,
        min_jitter_seconds=plan.min_jitter_seconds,
        max_jitter_seconds=plan.max_jitter_seconds,
        sleep_interval_requests=sleep_interval,
        domain_next_start=domain_next_start,
        cooldown_remaining=cooldown_remaining,
        jitter_active=bool(plan.max_jitter_seconds > 0.0 and domain_next_start > 0.0),
        sleep_opts_active=bool(sleep_interval is not None and sleep_interval > 0.0),
        rate_limit_429_seen=bool(log_info.rate_limit_429_seen) if log_info else False,
    )


_TIFF_STRUCTURAL_TAGS = frozenset(
    {254, 255, 256, 257, 258, 259, 262, 266, 273, 277, 278, 279, 282, 283, 284, 296, 317, 320, 338, 339}
)

_IMAGE_FORMAT_ALIASES: dict[str, str] = {
    "jpg": "jpeg",
    "jpeg": "jpeg",
    "jpe": "jpeg",
    "tif": "tiff",
    "tiff": "tiff",
    "png": "png",
    "webp": "webp",
    "avif": "avif",
    "bmp": "bmp",
    "gif": "gif",
    "ico": "ico",
    "svg": "svg",
}

_DISGUISED_ERROR_PREFIXES: tuple[tuple[str, str], ...] = (
    ("<!doctype html", "HTML page disguised as image"),
    ("<html", "HTML page disguised as image"),
    ("<head", "HTML page disguised as image"),
    ("<body", "HTML page disguised as image"),
    ("<script", "HTML script payload disguised as image"),
    ("<title", "HTML page disguised as image"),
    ("<error", "XML error payload disguised as image"),
    ("<accessdenied", "XML AccessDenied payload disguised as image"),
)

_DISGUISED_ERROR_KEYWORDS: tuple[str, ...] = (
    "403 forbidden",
    "access denied",
    "attention required",
    "cloudflare",
    "rate limit",
    "too many requests",
    "just a moment",
    "enable javascript",
)


def _read_header_bytes(data_or_path: bytes | Path | str, size: int = 512) -> bytes:
    if isinstance(data_or_path, (bytes, bytearray)):
        return bytes(data_or_path[:size])
    target = Path(data_or_path)
    with target.open("rb") as fh:
        return fh.read(size)


def normalize_image_format_name(fmt: str | None) -> str:
    """Normalize format tokens such as ``jpg``/``jpeg`` and ``tif``/``tiff``."""
    clean = str(fmt or "").strip().lower().lstrip(".")
    if clean in {"", "original", "original (raw)", "raw"}:
        return ""
    return _IMAGE_FORMAT_ALIASES.get(clean, clean)


def detect_image_magic(data_or_path: bytes | Path | str) -> str | None:
    """Detect image container type from leading magic bytes, or ``None`` if unrecognized."""
    head = _read_header_bytes(data_or_path, size=512)
    if not head:
        return None
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if head.startswith(b"BM"):
        return "bmp"
    if head.startswith((b"II*\x00", b"MM\x00*")):
        return "tiff"
    if head.startswith((b"\x00\x00\x01\x00", b"\x00\x00\x02\x00")):
        return "ico"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brands = head[8:32].lower()
        if any(tag in brands for tag in (b"avif", b"avis", b"mif1", b"miaf")):
            return "avif"
    text_head = head.lstrip(b"\xef\xbb\xbf\r\n\t ").decode("utf-8", errors="ignore").lower()
    if text_head.startswith("<svg") or (text_head.startswith("<?xml") and "<svg" in text_head):
        return "svg"
    return None


def detect_disguised_error_payload(data_or_path: bytes | Path | str) -> str | None:
    """Detect HTML, XML, JSON, or HTTP 403/429 error text disguised as an image file."""
    head = _read_header_bytes(data_or_path, size=512)
    if not head:
        return "Empty 0-byte payload"
    magic = detect_image_magic(head)
    if magic is not None and magic != "svg":
        return None

    stripped = head.lstrip(b"\xef\xbb\xbf\r\n\t ").decode("utf-8", errors="ignore")
    low = stripped.lower()
    for prefix, reason in _DISGUISED_ERROR_PREFIXES:
        if low.startswith(prefix):
            return reason

    if low.startswith(("{", "[")) and any(
        tok in low for tok in ('"error"', '"message"', '"status"', '"code"', '"detail"')
    ):
        return "JSON error payload disguised as image"

    if magic != "svg":
        for kw in _DISGUISED_ERROR_KEYWORDS:
            if kw in low:
                return f"HTTP/anti-bot error payload ({kw}) disguised as image"
    return None


@dataclass(frozen=True)
class ExifInspection:
    """Summary of EXIF and GPS metadata tags present on an image."""

    exif_present: bool
    exif_tag_count: int
    gps_tag_count: int
    exif_ifd_count: int
    has_raw_exif_bytes: bool


def inspect_image_exif(path_or_img: Path | str | Image.Image) -> ExifInspection:
    """Inspect EXIF, ExifIFD, and GPS IFD tags on an image path or opened Pillow image."""
    if isinstance(path_or_img, Image.Image):
        return _inspect_opened_image_exif(path_or_img)
    with Image.open(path_or_img) as img:
        return _inspect_opened_image_exif(img)


def _inspect_opened_image_exif(img: Image.Image) -> ExifInspection:
    pil_fmt = normalize_image_format_name(img.format)
    has_raw_exif = bool(img.info.get("exif"))
    exif_tag_count = 0
    gps_tag_count = 0
    exif_ifd_count = 0

    try:
        exif = img.getexif()
    except (AttributeError, OSError, ValueError):
        exif = None

    if exif is not None:
        if pil_fmt == "tiff":
            exif_tag_count = sum(1 for tag_id in exif if tag_id not in _TIFF_STRUCTURAL_TAGS)
        else:
            exif_tag_count = len(exif)

        try:
            exif_ifd = exif.get_ifd(0x8769)
            exif_ifd_count = len(exif_ifd) if exif_ifd else 0
        except (AttributeError, KeyError, OSError, ValueError):
            exif_ifd_count = 0

        try:
            gps_ifd = exif.get_ifd(0x8825)
            gps_tag_count = len(gps_ifd) if gps_ifd else 0
        except (AttributeError, KeyError, OSError, ValueError):
            gps_tag_count = 0

    total_exif = exif_tag_count + exif_ifd_count + gps_tag_count
    exif_present = bool(total_exif > 0 or has_raw_exif)
    return ExifInspection(
        exif_present=exif_present,
        exif_tag_count=exif_tag_count + exif_ifd_count,
        gps_tag_count=gps_tag_count,
        exif_ifd_count=exif_ifd_count,
        has_raw_exif_bytes=has_raw_exif,
    )


@dataclass(frozen=True)
class StrictImageProbeSummary:
    """Strict magic-byte + Pillow verify/decode + EXIF inspection result."""

    path: Path
    ok: bool
    size_bytes: int
    size_mb: float
    magic_format: str
    pillow_format: str
    mode: str
    width: int
    height: int
    resolution: str
    exif_present: bool
    exif_tag_count: int
    gps_tag_count: int
    disguised_error: str = ""
    error: str = ""


def inspect_image_strict(
    path: Path | str,
    *,
    expected_format: str | None = None,
    min_bytes: int = 100,
    allow_svg: bool = False,
) -> StrictImageProbeSummary:
    """Verify an image via size, disguised-error check, magic bytes, Pillow verify/load, and EXIF."""
    target = Path(path)
    ok_size, size_bytes, size_reason = check_file_size(target, min_bytes=min_bytes)
    size_mb = round(size_bytes / (1024.0 * 1024.0), 3)
    if not target.is_file():
        return StrictImageProbeSummary(
            path=target,
            ok=False,
            size_bytes=0,
            size_mb=0.0,
            magic_format="",
            pillow_format="",
            mode="",
            width=0,
            height=0,
            resolution="",
            exif_present=False,
            exif_tag_count=0,
            gps_tag_count=0,
            error=size_reason,
        )

    disguised = detect_disguised_error_payload(target)
    magic = detect_image_magic(target) or ""
    if disguised:
        return StrictImageProbeSummary(
            path=target,
            ok=False,
            size_bytes=size_bytes,
            size_mb=size_mb,
            magic_format=magic,
            pillow_format="",
            mode="",
            width=0,
            height=0,
            resolution="",
            exif_present=False,
            exif_tag_count=0,
            gps_tag_count=0,
            disguised_error=disguised,
            error=disguised,
        )

    if not ok_size:
        return StrictImageProbeSummary(
            path=target,
            ok=False,
            size_bytes=size_bytes,
            size_mb=size_mb,
            magic_format=magic,
            pillow_format="",
            mode="",
            width=0,
            height=0,
            resolution="",
            exif_present=False,
            exif_tag_count=0,
            gps_tag_count=0,
            error=size_reason,
        )

    if not magic:
        return StrictImageProbeSummary(
            path=target,
            ok=False,
            size_bytes=size_bytes,
            size_mb=size_mb,
            magic_format="",
            pillow_format="",
            mode="",
            width=0,
            height=0,
            resolution="",
            exif_present=False,
            exif_tag_count=0,
            gps_tag_count=0,
            error=f"Unrecognized image magic bytes in {target.name}",
        )

    expected_norm = normalize_image_format_name(expected_format)
    if magic == "svg":
        if not allow_svg or (expected_norm and expected_norm != "svg"):
            return StrictImageProbeSummary(
                path=target,
                ok=False,
                size_bytes=size_bytes,
                size_mb=size_mb,
                magic_format="svg",
                pillow_format="svg",
                mode="",
                width=0,
                height=0,
                resolution="",
                exif_present=False,
                exif_tag_count=0,
                gps_tag_count=0,
                error=f"Unexpected SVG payload (expected {expected_norm or 'raster image'})",
            )
        return StrictImageProbeSummary(
            path=target,
            ok=True,
            size_bytes=size_bytes,
            size_mb=size_mb,
            magic_format="svg",
            pillow_format="svg",
            mode="SVG",
            width=0,
            height=0,
            resolution="vector",
            exif_present=False,
            exif_tag_count=0,
            gps_tag_count=0,
        )

    try:
        from ggu_vdod.converter.handlers.image_handler import _register_optional_pillow_plugins

        _register_optional_pillow_plugins()
    except ImportError:
        pass

    try:
        with Image.open(target) as img_verify:
            img_verify.verify()
        with Image.open(target) as img:
            img.load()
            width, height = img.size
            pillow_fmt = normalize_image_format_name(img.format)
            mode = str(img.mode or "").strip()
            exif_info = _inspect_opened_image_exif(img)
    except Exception as exc:  # noqa: BLE001
        return StrictImageProbeSummary(
            path=target,
            ok=False,
            size_bytes=size_bytes,
            size_mb=size_mb,
            magic_format=magic,
            pillow_format="",
            mode="",
            width=0,
            height=0,
            resolution="",
            exif_present=False,
            exif_tag_count=0,
            gps_tag_count=0,
            error=f"Pillow verification/decode failed for {target.name}: {exc}",
        )

    if width <= 0 or height <= 0:
        return StrictImageProbeSummary(
            path=target,
            ok=False,
            size_bytes=size_bytes,
            size_mb=size_mb,
            magic_format=magic,
            pillow_format=pillow_fmt,
            mode=mode,
            width=width,
            height=height,
            resolution="",
            exif_present=exif_info.exif_present,
            exif_tag_count=exif_info.exif_tag_count,
            gps_tag_count=exif_info.gps_tag_count,
            error=f"Invalid decoded dimensions {width}x{height} for {target.name}",
        )

    if expected_norm and (magic != expected_norm or pillow_fmt != expected_norm):
        return StrictImageProbeSummary(
            path=target,
            ok=False,
            size_bytes=size_bytes,
            size_mb=size_mb,
            magic_format=magic,
            pillow_format=pillow_fmt,
            mode=mode,
            width=width,
            height=height,
            resolution=f"{width}x{height}",
            exif_present=exif_info.exif_present,
            exif_tag_count=exif_info.exif_tag_count,
            gps_tag_count=exif_info.gps_tag_count,
            error=(
                f"Format mismatch for {target.name}: expected={expected_norm}, "
                f"magic={magic}, pillow={pillow_fmt}"
            ),
        )

    if magic != pillow_fmt:
        return StrictImageProbeSummary(
            path=target,
            ok=False,
            size_bytes=size_bytes,
            size_mb=size_mb,
            magic_format=magic,
            pillow_format=pillow_fmt,
            mode=mode,
            width=width,
            height=height,
            resolution=f"{width}x{height}",
            exif_present=exif_info.exif_present,
            exif_tag_count=exif_info.exif_tag_count,
            gps_tag_count=exif_info.gps_tag_count,
            error=f"Magic/Pillow format mismatch for {target.name}: magic={magic}, pillow={pillow_fmt}",
        )

    return StrictImageProbeSummary(
        path=target,
        ok=True,
        size_bytes=size_bytes,
        size_mb=size_mb,
        magic_format=magic,
        pillow_format=pillow_fmt,
        mode=mode,
        width=width,
        height=height,
        resolution=f"{width}x{height}",
        exif_present=exif_info.exif_present,
        exif_tag_count=exif_info.exif_tag_count,
        gps_tag_count=exif_info.gps_tag_count,
    )


@dataclass(frozen=True)
class ImageBatchInspection:
    """Aggregate strict image verification summary across a directory or file list."""

    files: list[Path]
    valid: list[StrictImageProbeSummary]
    corrupt: dict[str, str]
    valid_count: int
    corrupt_count: int
    sample_format: str
    sample_resolution: str
    any_exif_present: bool
    all_exif_stripped: bool


def verify_image_paths(
    paths: Sequence[Path | str],
    *,
    expected_format: str | None = None,
    min_bytes: int = 100,
    allow_svg: bool = False,
) -> ImageBatchInspection:
    """Strictly inspect every file in *paths* via magic bytes, Pillow verify/load, and EXIF."""
    resolved = [Path(p) for p in paths]
    valid: list[StrictImageProbeSummary] = []
    corrupt: dict[str, str] = {}

    for target in resolved:
        summary = inspect_image_strict(
            target,
            expected_format=expected_format,
            min_bytes=min_bytes,
            allow_svg=allow_svg,
        )
        if summary.ok:
            valid.append(summary)
        else:
            corrupt[str(target)] = summary.error or "Image verification failed"

    best_sample = max(valid, key=lambda s: (s.width * s.height, s.size_bytes), default=None)
    sample_format = best_sample.pillow_format.upper() if best_sample else ""
    sample_resolution = best_sample.resolution if best_sample else ""
    any_exif = any(s.exif_present for s in valid)
    all_stripped = bool(valid) and all(not s.exif_present and s.gps_tag_count == 0 for s in valid)

    return ImageBatchInspection(
        files=resolved,
        valid=valid,
        corrupt=corrupt,
        valid_count=len(valid),
        corrupt_count=len(corrupt),
        sample_format=sample_format,
        sample_resolution=sample_resolution,
        any_exif_present=any_exif,
        all_exif_stripped=all_stripped,
    )


def verify_image_directory(
    directory: Path | str,
    *,
    expected_format: str | None = None,
    min_bytes: int = 100,
    recursive: bool = True,
    allow_svg: bool = False,
) -> ImageBatchInspection:
    """Scan *directory* for downloaded files and verify all via :func:`verify_image_paths`."""
    root = Path(directory)
    if not root.is_dir():
        return ImageBatchInspection(
            files=[],
            valid=[],
            corrupt={},
            valid_count=0,
            corrupt_count=0,
            sample_format="",
            sample_resolution="",
            any_exif_present=False,
            all_exif_stripped=False,
        )
    iterator = root.rglob("*") if recursive else root.iterdir()
    files = sorted(
        p for p in iterator if p.is_file() and not p.name.endswith((".part", ".ytdl", ".tmp"))
    )
    return verify_image_paths(
        files,
        expected_format=expected_format,
        min_bytes=min_bytes,
        allow_svg=allow_svg,
    )


@dataclass(frozen=True)
class ConvertedOutputVerification:
    """Deep validation summary for any Universal Converter output file."""

    ok: bool
    path: Path
    expected_ext: str
    actual_ext: str
    size_bytes: int
    verifier: str
    summary: str = ""
    error: str = ""
    details: dict[str, Any] = field(default_factory=dict)


_CONV_PILLOW_EXTS: dict[str, tuple[str, ...]] = {
    "png": ("PNG",),
    "apng": ("PNG",),
    "jpg": ("JPEG",),
    "jpeg": ("JPEG",),
    "jpe": ("JPEG",),
    "webp": ("WEBP",),
    "gif": ("GIF",),
    "bmp": ("BMP",),
    "dib": ("DIB", "BMP"),
    "tiff": ("TIFF",),
    "tif": ("TIFF",),
    "ico": ("ICO",),
    "cur": ("ICO", "CUR"),
    "tga": ("TGA",),
    "pcx": ("PCX",),
    "ppm": ("PPM",),
    "pgm": ("PPM",),
    "pbm": ("PPM",),
    "pnm": ("PPM",),
    "sgi": ("SGI",),
    "xbm": ("XBM",),
    "xpm": ("XPM",),
    "qoi": ("QOI",),
    "dds": ("DDS",),
    "icns": ("ICNS",),
    "jp2": ("JPEG2000",),
    "j2k": ("JPEG2000",),
    "jpf": ("JPEG2000",),
    "jpx": ("JPEG2000",),
    "heic": ("HEIF",),
    "heif": ("HEIF",),
    "avif": ("AVIF", "HEIF"),
    "jxl": ("JXL",),
    "psd": ("PSD",),
    "blp": ("BLP",),
    "msp": ("MSP",),
    "fits": ("FITS",),
    "ras": ("SUN",),
}

_CONV_RAW_MEDIA_EXTS: frozenset[str] = frozenset(
    {
        "s16le",
        "f32le",
        "pcm",
        "ulaw",
        "alaw",
        "rawvideo",
        "h264",
        "h265",
        "hevc",
        "av1",
        "m2v",
        "mpv",
        "mjpeg",
        "mjpg",
        "dnxhd",
        "prores",
        "cineform",
        "utvideo",
        "ffv1",
        "gsm",
        "sbc",
        "rtttl",
    }
)

_CONV_MEDIA_EXTS: frozenset[str] = frozenset(
    {
        "mp4",
        "mkv",
        "webm",
        "mov",
        "avi",
        "flv",
        "wmv",
        "ts",
        "mts",
        "m2ts",
        "m4v",
        "mpeg",
        "mpg",
        "3gp",
        "3g2",
        "ogv",
        "asf",
        "vob",
        "mxf",
        "nut",
        "rm",
        "rmvb",
        "f4v",
        "swf",
        "ivf",
        "y4m",
        "dv",
        "roq",
        "amv",
        "wtv",
        "ogm",
        "nsv",
        "divx",
        "xvid",
        "mp3",
        "wav",
        "flac",
        "opus",
        "ogg",
        "oga",
        "aac",
        "m4a",
        "m4b",
        "m4r",
        "wma",
        "aiff",
        "aif",
        "aifc",
        "alac",
        "mka",
        "ac3",
        "eac3",
        "dts",
        "dtshd",
        "amr",
        "awb",
        "ape",
        "wv",
        "mpc",
        "tta",
        "spx",
        "au",
        "snd",
        "caf",
        "ra",
        "voc",
        "mp2",
        "mpa",
    }
)

_CONV_EXT_ALIASES: dict[str, str] = {
    "jpeg": "jpg",
    "jpe": "jpg",
    "jfif": "jpg",
    "tif": "tiff",
    "htm": "html",
    "xhtml": "html",
    "markdown": "md",
    "yml": "yaml",
    "tar.gz": "tgz",
    "tar.bz2": "tbz2",
    "tar.xz": "txz",
    "tar.zst": "tzst",
    "aif": "aiff",
    "sqlite3": "sqlite",
    "db3": "sqlite",
    "mpg": "mpeg",
    "wave": "wav",
    "dataurl": "datauri",
    "urlencoded": "url",
}


def _resolve_conv_ext(path: Path) -> str:
    lower_name = path.name.lower()
    for compound in (".tar.gz", ".tar.bz2", ".tar.xz", ".tar.zst"):
        if lower_name.endswith(compound):
            return _CONV_EXT_ALIASES.get(compound.lstrip("."), compound.lstrip("."))
    raw = path.suffix.lower().lstrip(".")
    return _CONV_EXT_ALIASES.get(raw, raw)


def _norm_conv_token(ext: str) -> str:
    raw = str(ext or "").strip().lower().lstrip(".")
    return _CONV_EXT_ALIASES.get(raw, raw)


def _strip_json5_comments(raw: str) -> str:
    out: list[str] = []
    i = 0
    n = len(raw)
    in_str = False
    quote_ch = ""
    while i < n:
        ch = raw[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(raw[i + 1])
                i += 2
                continue
            if ch == quote_ch:
                in_str = False
            i += 1
            continue
        if ch in ('"', "'"):
            in_str = True
            quote_ch = ch
            out.append('"')
            i += 1
            continue
        if ch == "/" and i + 1 < n and raw[i + 1] == "/":
            i += 2
            while i < n and raw[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and raw[i + 1] == "*":
            i += 2
            while i + 1 < n and not (raw[i] == "*" and raw[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    cleaned = "".join(out)
    cleaned = re.sub(r",(\s*[}\]])", r"\1", cleaned)
    return re.sub(r"([{,]\s*)([A-Za-z_$][A-Za-z0-9_$-]*)(\s*:)", r'\1"\2"\3', cleaned)


def verify_converted_output(
    path: Path | str,
    expected_ext: str,
    *,
    ffprobe_path: str = "",
) -> ConvertedOutputVerification:
    """Deeply validate a Universal Converter output file (existence, size > 0, extension, format structure)."""
    import base64
    import bz2
    import configparser
    import csv
    import gzip
    import importlib.util
    import io
    import json
    import lzma
    import plistlib
    import sqlite3
    import struct
    import tarfile
    import xml.etree.ElementTree as ET
    import zipfile

    import tomllib

    target = Path(path)
    exp = _norm_conv_token(expected_ext)
    actual = _resolve_conv_ext(target) if target.name else ""

    def _fail(verifier: str, err: str, details: dict[str, Any] | None = None) -> ConvertedOutputVerification:
        size_b = target.stat().st_size if target.is_file() else 0
        return ConvertedOutputVerification(
            ok=False,
            path=target,
            expected_ext=exp,
            actual_ext=actual,
            size_bytes=size_b,
            verifier=verifier,
            error=err,
            details=details or {},
        )

    def _pass(verifier: str, size_b: int, summary: str, details: dict[str, Any] | None = None) -> ConvertedOutputVerification:
        return ConvertedOutputVerification(
            ok=True,
            path=target,
            expected_ext=exp,
            actual_ext=actual,
            size_bytes=size_b,
            verifier=verifier,
            summary=summary,
            details=details or {},
        )

    ok_size, size_bytes, size_reason = check_file_size(target, min_bytes=1)
    if not ok_size:
        return _fail("file_size", size_reason)

    # Handle pipeline multi-page/multi-table ZIP repacks (e.g. sqlite->csv.zip, pdf->png.zip)
    if actual != exp:
        if actual == "zip" and exp in {"csv", "tsv", "png", "jpg", "svg"}:
            try:
                with zipfile.ZipFile(target, "r") as zf:
                    bad = zf.testzip()
                    if bad is not None:
                        return _fail("zipfile", f"Corrupt repacked ZIP entry: {bad}")
                    names = [n for n in zf.namelist() if not n.endswith("/")]
                    matching = [n for n in names if n.lower().endswith(f".{exp}")]
                    if not matching:
                        return _fail("zipfile", f"Repacked ZIP missing .{exp} entries: {names[:5]}")
                    return _pass(
                        "zipfile_repack",
                        size_bytes,
                        f"{len(matching)}x .{exp} in zip",
                        {"repacked_zip": True, "entries": len(matching)},
                    )
            except Exception as exc:  # noqa: BLE001
                return _fail("zipfile_repack", f"Invalid repacked ZIP: {exc}")
        return _fail("extension", f"Extension mismatch: expected .{exp}, got .{actual or '<none>'}")

    # 1. Raster images
    if exp in _CONV_PILLOW_EXTS:
        disguised = detect_disguised_error_payload(target)
        if disguised:
            return _fail("pillow", disguised)
        try:
            from ggu_vdod.converter.handlers.image_handler import _register_optional_pillow_plugins

            _register_optional_pillow_plugins()
        except ImportError:
            pass
        try:
            with Image.open(target) as img_v:
                img_v.verify()
            with Image.open(target) as img:
                img.load()
                w, h = img.size
                pil_fmt = str(img.format or "").upper()
                mode = str(img.mode or "")
            if w <= 0 or h <= 0:
                return _fail("pillow", f"Invalid image dimensions {w}x{h}")
            allowed_fmts = _CONV_PILLOW_EXTS[exp]
            if pil_fmt and pil_fmt not in allowed_fmts:
                return _fail("pillow", f"Image format mismatch: expected {allowed_fmts}, got {pil_fmt}")
            return _pass("pillow", size_bytes, f"{w}x{h} {mode} ({pil_fmt})", {"width": w, "height": h, "format": pil_fmt})
        except Exception as exc:  # noqa: BLE001
            # For formats Pillow can write or ImageMagick writes, check if ImageMagick can identify if available
            if exp in {"heic", "heif", "jxl", "psd", "fits"}:
                magick_exe = shutil.which("magick")
                if magick_exe:
                    import subprocess

                    res = subprocess.run([magick_exe, "identify", str(target)], check=False, capture_output=True, text=True, timeout=10)
                    if res.returncode == 0 and res.stdout.strip():
                        return _pass("magick_identify", size_bytes, res.stdout.strip().splitlines()[0][:80])
            return _fail("pillow", f"Pillow verify/load failed: {exc}")

    if exp in {"rgb", "rgba"}:
        disguised = detect_disguised_error_payload(target)
        if disguised:
            return _fail("raw_pixels", disguised)
        channel_mod = 3 if exp == "rgb" else 4
        if size_bytes % channel_mod != 0:
            return _fail("raw_pixels", f"Raw {exp} byte size {size_bytes} not divisible by {channel_mod}")
        return _pass("raw_pixels", size_bytes, f"{size_bytes // channel_mod} pixels")

    if exp in {"exr", "hdr", "pfm", "dpx", "cin", "pam", "wbmp"}:
        head = _read_header_bytes(target, size=64)
        if exp == "exr" and not head.startswith(b"\x76\x2f\x31\x01"):
            return _fail("magic", "Invalid OpenEXR magic header")
        if exp == "hdr" and not head.startswith((b"#?RADIANCE", b"#?RGBE")):
            return _fail("magic", "Invalid Radiance HDR header")
        if exp == "pfm" and not head.startswith((b"PF", b"Pf")):
            return _fail("magic", "Invalid PFM header")
        if exp == "dpx" and not head.startswith((b"SDPX", b"XPDS")):
            return _fail("magic", "Invalid DPX magic header")
        if exp == "cin" and not head.startswith(b"\x80\x2a\x5f\xd7"):
            return _fail("magic", "Invalid Cineon magic header")
        if exp == "pam" and not head.startswith(b"P7"):
            return _fail("magic", "Invalid PAM magic header")
        return _pass("magic", size_bytes, f"{exp.upper()} {size_bytes}B")

    # 2. Vector formats
    if exp == "svg":
        try:
            text = target.read_text(encoding="utf-8")
            root = ET.fromstring(text)
            tag = root.tag.rsplit("}", 1)[-1].lower()
            if tag != "svg":
                return _fail("xml_svg", f"Expected <svg> root, got <{tag}>")
            return _pass("xml_svg", size_bytes, f"SVG {len(list(root))} children")
        except Exception as exc:  # noqa: BLE001
            return _fail("xml_svg", f"Invalid SVG XML: {exc}")

    if exp == "svgz":
        try:
            raw_xml = gzip.decompress(target.read_bytes()).decode("utf-8")
            root = ET.fromstring(raw_xml)
            tag = root.tag.rsplit("}", 1)[-1].lower()
            if tag != "svg":
                return _fail("gzip_svg", f"Expected <svg> root inside svgz, got <{tag}>")
            return _pass("gzip_svg", size_bytes, "SVGZ valid gzip+SVG")
        except Exception as exc:  # noqa: BLE001
            return _fail("gzip_svg", f"Invalid SVGZ: {exc}")

    if exp in {"eps", "ps"}:
        head = _read_header_bytes(target, size=64)
        if not head.lstrip().startswith(b"%!PS"):
            return _fail("postscript", "Missing %!PS PostScript header")
        return _pass("postscript", size_bytes, f"{exp.upper()} {size_bytes}B")

    # 3. Audio / Video (FFprobe or raw stream check)
    if exp in _CONV_RAW_MEDIA_EXTS:
        if exp == "s16le" and size_bytes % 2 != 0:
            return _fail("raw_audio", f"Odd byte count {size_bytes} for s16le")
        if exp == "f32le" and size_bytes % 4 != 0:
            return _fail("raw_audio", f"Unaligned byte count {size_bytes} for f32le")
        if exp == "y4m" and not _read_header_bytes(target, size=16).startswith(b"YUV4MPEG2"):
            return _fail("raw_video", "Missing YUV4MPEG2 header")
        return _pass("raw_media", size_bytes, f"raw {exp} {size_bytes}B")

    if exp in {"midi", "kar"}:
        if not _read_header_bytes(target, size=8).startswith(b"MThd"):
            return _fail("midi", "Missing MThd MIDI header")
        return _pass("midi", size_bytes, f"MIDI {size_bytes}B")

    if exp in _CONV_MEDIA_EXTS:
        try:
            ffprobe_exe = locate_ffprobe(ffprobe_path) or ""
            probe = probe_media(target, ffprobe_path=ffprobe_exe, timeout=15)
            has_video = bool(probe.video_streams)
            has_audio = bool(probe.audio_streams)
            if not has_video and not has_audio:
                return _fail("ffprobe", f"ffprobe found 0 streams in {target.name}")
            codecs = "/".join(p for p in (probe.vcodec, probe.acodec) if p)
            dur = f"{probe.duration_sec:.2f}s" if probe.duration_sec is not None else "n/a"
            return _pass(
                "ffprobe",
                size_bytes,
                f"{codecs or 'media'} {probe.resolution or ''} {dur}".strip(),
                {"vcodec": probe.vcodec, "acodec": probe.acodec, "duration_sec": probe.duration_sec},
            )
        except Exception as exc:  # noqa: BLE001
            return _fail("ffprobe", f"ffprobe failed: {exc}")

    # 4. Archives
    if exp in {"zip", "cbz", "jar", "apk", "whl", "xpi", "ipa"}:
        try:
            with zipfile.ZipFile(target, "r") as zf:
                bad = zf.testzip()
                if bad is not None:
                    return _fail("zipfile", f"Corrupt ZIP entry: {bad}")
                names = zf.namelist()
                if not names:
                    return _fail("zipfile", "Empty ZIP archive")
                return _pass("zipfile", size_bytes, f"{len(names)} entries")
        except Exception as exc:  # noqa: BLE001
            return _fail("zipfile", f"Invalid ZIP archive: {exc}")

    if exp in {"tar", "cbt", "tgz", "tbz2", "txz"}:
        try:
            with tarfile.open(target, "r:*") as tf:
                members = tf.getmembers()
                if not members:
                    return _fail("tarfile", "Empty TAR archive")
                return _pass("tarfile", size_bytes, f"{len(members)} entries")
        except Exception as exc:  # noqa: BLE001
            return _fail("tarfile", f"Invalid TAR archive: {exc}")

    if exp == "gz":
        try:
            with gzip.open(target, "rb") as gf:
                chunk = gf.read(1024)
            if not chunk:
                return _fail("gzip", "Decompressed gzip payload is empty")
            return _pass("gzip", size_bytes, f"gzip >= {len(chunk)}B")
        except Exception as exc:  # noqa: BLE001
            return _fail("gzip", f"Invalid gzip stream: {exc}")

    if exp == "bz2":
        try:
            with bz2.open(target, "rb") as bf:
                chunk = bf.read(1024)
            if not chunk:
                return _fail("bz2", "Decompressed bz2 payload is empty")
            return _pass("bz2", size_bytes, f"bz2 >= {len(chunk)}B")
        except Exception as exc:  # noqa: BLE001
            return _fail("bz2", f"Invalid bz2 stream: {exc}")

    if exp in {"xz", "lzma"}:
        try:
            with lzma.open(target, "rb") as lf:
                chunk = lf.read(1024)
            if not chunk:
                return _fail("lzma", f"Decompressed {exp} payload is empty")
            return _pass("lzma", size_bytes, f"{exp} >= {len(chunk)}B")
        except Exception as exc:  # noqa: BLE001
            return _fail("lzma", f"Invalid {exp} stream: {exc}")

    if exp in {"7z", "cb7"}:
        head = _read_header_bytes(target, size=16)
        if not head.startswith(b"7z\xbc\xaf\x27\x1c"):
            return _fail("7z_magic", "Invalid 7z magic header")
        return _pass("7z_magic", size_bytes, f"7z {size_bytes}B")

    if exp in {"rar", "cbr"}:
        head = _read_header_bytes(target, size=16)
        if not head.startswith(b"Rar!\x1a\x07"):
            return _fail("rar_magic", "Invalid RAR magic header")
        return _pass("rar_magic", size_bytes, f"RAR {size_bytes}B")

    # 5. Documents / Office / Spreadsheets / Slides
    if exp == "pdf":
        raw = target.read_bytes()
        if not raw.startswith(b"%PDF-"):
            return _fail("pdf", "Missing %PDF- header")
        if b"%%EOF" not in raw[-1024:]:
            return _fail("pdf", "Missing %%EOF trailer")
        if importlib.util.find_spec("fitz") is not None:
            try:
                import fitz

                with fitz.open(str(target)) as doc:
                    if len(doc) < 1:
                        return _fail("pdf", "PDF has 0 pages")
                    return _pass("pdf_fitz", size_bytes, f"PDF {len(doc)} page(s)")
            except Exception as exc:  # noqa: BLE001
                return _fail("pdf_fitz", f"PyMuPDF failed to open PDF: {exc}")
        return _pass("pdf", size_bytes, f"PDF {size_bytes}B")

    if exp in {"docx", "docm", "dotx", "xlsx", "xlsm", "xltx", "pptx", "pptm", "ppsx", "potx"}:
        required_part = {
            "docx": "word/document.xml",
            "docm": "word/document.xml",
            "dotx": "word/document.xml",
            "xlsx": "xl/workbook.xml",
            "xlsm": "xl/workbook.xml",
            "xltx": "xl/workbook.xml",
            "pptx": "ppt/presentation.xml",
            "pptm": "ppt/presentation.xml",
            "ppsx": "ppt/presentation.xml",
            "potx": "ppt/presentation.xml",
        }[exp]
        try:
            with zipfile.ZipFile(target, "r") as zf:
                bad = zf.testzip()
                if bad is not None:
                    return _fail("ooxml", f"Corrupt OOXML entry: {bad}")
                names = set(zf.namelist())
                if "[Content_Types].xml" not in names or required_part not in names:
                    return _fail("ooxml", f"Missing OOXML part ({required_part})")
                ET.fromstring(zf.read(required_part))
                return _pass("ooxml", size_bytes, f"OOXML {exp.upper()} ({len(names)} parts)")
        except Exception as exc:  # noqa: BLE001
            return _fail("ooxml", f"Invalid OOXML {exp}: {exc}")

    if exp in {"odt", "ods", "odp"}:
        try:
            with zipfile.ZipFile(target, "r") as zf:
                bad = zf.testzip()
                if bad is not None:
                    return _fail("odf", f"Corrupt ODF entry: {bad}")
                names = set(zf.namelist())
                if "content.xml" not in names:
                    return _fail("odf", "Missing content.xml in ODF container")
                ET.fromstring(zf.read("content.xml"))
                return _pass("odf", size_bytes, f"ODF {exp.upper()} ({len(names)} parts)")
        except Exception as exc:  # noqa: BLE001
            return _fail("odf", f"Invalid ODF {exp}: {exc}")

    if exp == "epub":
        try:
            with zipfile.ZipFile(target, "r") as zf:
                bad = zf.testzip()
                if bad is not None:
                    return _fail("epub", f"Corrupt EPUB entry: {bad}")
                names = set(zf.namelist())
                if "META-INF/container.xml" not in names:
                    return _fail("epub", "Missing META-INF/container.xml")
                return _pass("epub", size_bytes, f"EPUB ({len(names)} parts)")
        except Exception as exc:  # noqa: BLE001
            return _fail("epub", f"Invalid EPUB: {exc}")

    if exp == "rtf":
        try:
            txt = target.read_text(encoding="utf-8", errors="replace").strip()
            if not txt.startswith("{\\rtf"):
                return _fail("rtf", "Missing {\\rtf header")
            return _pass("rtf", size_bytes, f"RTF {len(txt)} chars")
        except Exception as exc:  # noqa: BLE001
            return _fail("rtf", f"Invalid RTF: {exc}")

    # 6. Database
    if exp in {"db", "sqlite", "itdb"}:
        head = _read_header_bytes(target, size=16)
        if not head.startswith(b"SQLite format 3\x00"):
            return _fail("sqlite3", "Missing SQLite format 3 header")
        try:
            conn = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
            try:
                chk = conn.execute("PRAGMA integrity_check").fetchone()
                if not chk or str(chk[0]).lower() != "ok":
                    return _fail("sqlite3", f"PRAGMA integrity_check failed: {chk}")
                tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
                return _pass("sqlite3", size_bytes, f"SQLite ({len(tables)} tables)")
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001
            return _fail("sqlite3", f"sqlite3 validation failed: {exc}")

    # 7. Fonts
    if exp in {"ttf", "otf", "woff", "woff2", "ttc"}:
        head = _read_header_bytes(target, size=12)
        valid_magic = {
            "ttf": head.startswith((b"\x00\x01\x00\x00", b"true", b"typ1")),
            "otf": head.startswith(b"OTTO"),
            "woff": head.startswith(b"wOFF"),
            "woff2": head.startswith(b"wOF2"),
            "ttc": head.startswith(b"ttcf"),
        }[exp]
        if not valid_magic:
            return _fail("font_magic", f"Invalid {exp.upper()} font header")
        if exp == "woff":
            import zlib

            raw_woff = target.read_bytes()
            if len(raw_woff) < 44:
                return _fail("woff_struct", f"Truncated WOFF 1.0 header ({len(raw_woff)}B)")
            sig, _flavor, total_len, num_tables = struct.unpack(">4s4sIH", raw_woff[:14])
            if sig != b"wOFF" or total_len != len(raw_woff) or len(raw_woff) < 44 + num_tables * 20:
                return _fail("woff_struct", f"Corrupt WOFF 1.0 header (declared={total_len}, actual={len(raw_woff)})")
            for i in range(num_tables):
                off = 44 + i * 20
                tag, offset, comp_len, orig_len, _checksum = struct.unpack(">4sIIII", raw_woff[off : off + 20])
                if offset < 44 + num_tables * 20 or offset + comp_len > len(raw_woff):
                    return _fail("woff_struct", f"WOFF table {tag!r} out of bounds (offset={offset}, len={comp_len})")
                chunk = raw_woff[offset : offset + comp_len]
                if comp_len < orig_len:
                    try:
                        decompressed = zlib.decompress(chunk)
                    except zlib.error as exc:
                        return _fail("woff_struct", f"Corrupt compressed WOFF table {tag!r}: {exc}")
                    if len(decompressed) != orig_len:
                        return _fail("woff_struct", f"WOFF table {tag!r} size mismatch ({len(decompressed)} != {orig_len})")
        if exp != "ttc" and importlib.util.find_spec("fontTools") is not None:
            try:
                from fontTools.ttLib import TTFont

                with TTFont(str(target)) as font:
                    tables = list(font.keys())
                    if not tables:
                        return _fail("fonttools", "Font contains 0 SFNT tables")
                    return _pass("fonttools", size_bytes, f"{exp.upper()} ({len(tables)} tables)")
            except Exception as exc:  # noqa: BLE001
                return _fail("fonttools", f"fontTools failed: {exc}")
        if exp == "woff":
            return _pass("woff_struct", size_bytes, f"WOFF 1.0 ({size_bytes}B)")
        return _pass("font_magic", size_bytes, f"{exp.upper()} {size_bytes}B")

    # 8. 3D Models
    if exp == "obj":
        try:
            text = target.read_text(encoding="utf-8")
            verts = sum(1 for ln in text.splitlines() if ln.lstrip().startswith("v "))
            if verts <= 0:
                return _fail("mesh3d", "OBJ contains 0 vertices")
            return _pass("mesh3d", size_bytes, f"OBJ {verts} vertices")
        except Exception as exc:  # noqa: BLE001
            return _fail("mesh3d", f"Invalid OBJ: {exc}")

    if exp == "stl":
        raw = target.read_bytes()
        if len(raw) >= 84:
            tri_count = struct.unpack("<I", raw[80:84])[0]
            if 84 + tri_count * 50 == len(raw) and tri_count > 0:
                return _pass("mesh3d", size_bytes, f"Binary STL {tri_count} tris")
        text = raw.decode("utf-8", errors="replace")
        if "solid" in text.lower() and "vertex" in text.lower():
            return _pass("mesh3d", size_bytes, f"ASCII STL {size_bytes}B")
        return _fail("mesh3d", "Invalid or empty STL mesh")

    if exp == "ply":
        raw = target.read_bytes()
        if not raw.startswith(b"ply"):
            return _fail("mesh3d", "Missing PLY header")
        if b"end_header" not in raw[:2048]:
            return _fail("mesh3d", "Missing PLY end_header")
        m = re.search(rb"element vertex (\d+)", raw[:2048])
        if m and int(m.group(1)) <= 0:
            return _fail("mesh3d", "PLY has 0 vertices")
        return _pass("mesh3d", size_bytes, f"PLY {m.group(1).decode() if m else '?'} vertices")

    if exp == "off":
        try:
            lines = [ln.strip() for ln in target.read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.strip().startswith("#")]
            if not lines or not lines[0].upper().startswith("OFF"):
                return _fail("mesh3d", "Missing OFF header")
            counts = lines[0][3:].strip().split() or (lines[1].split() if len(lines) > 1 else [])
            if not counts or int(counts[0]) <= 0:
                return _fail("mesh3d", "OFF has 0 vertices")
            return _pass("mesh3d", size_bytes, f"OFF {counts[0]} vertices")
        except Exception as exc:  # noqa: BLE001
            return _fail("mesh3d", f"Invalid OFF: {exc}")

    if exp == "gltf":
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or "asset" not in data or not data.get("meshes"):
                return _fail("mesh3d", "glTF missing asset/meshes")
            return _pass("mesh3d", size_bytes, f"glTF {len(data.get('meshes', []))} mesh(es)")
        except Exception as exc:  # noqa: BLE001
            return _fail("mesh3d", f"Invalid glTF JSON: {exc}")

    if exp == "glb":
        raw = target.read_bytes()
        if len(raw) < 20 or raw[:4] != b"glTF":
            return _fail("mesh3d", "Invalid GLB magic header")
        version, total_len = struct.unpack("<II", raw[4:12])
        if version != 2 or total_len != len(raw):
            return _fail("mesh3d", f"Invalid GLB version={version} or length={total_len}!={len(raw)}")
        return _pass("mesh3d", size_bytes, f"GLB v2 {size_bytes}B")

    if exp == "3mf":
        try:
            with zipfile.ZipFile(target, "r") as zf:
                names = zf.namelist()
                if not any(n.lower().endswith(".model") for n in names):
                    return _fail("mesh3d", "3MF missing .model entry")
                return _pass("mesh3d", size_bytes, f"3MF ({len(names)} parts)")
        except Exception as exc:  # noqa: BLE001
            return _fail("mesh3d", f"Invalid 3MF: {exc}")

    if exp == "dae":
        try:
            root = ET.fromstring(target.read_text(encoding="utf-8"))
            return _pass("mesh3d", size_bytes, f"COLLADA <{root.tag.rsplit('}', 1)[-1]}>")
        except Exception as exc:  # noqa: BLE001
            return _fail("mesh3d", f"Invalid COLLADA DAE: {exc}")

    # 9. Structured Data & Encodings
    if exp in {"json", "har"}:
        try:
            json.loads(target.read_text(encoding="utf-8"))
            return _pass("json", size_bytes, f"{exp.upper()} {size_bytes}B")
        except Exception as exc:  # noqa: BLE001
            return _fail("json", f"Invalid {exp.upper()}: {exc}")

    if exp in {"json5", "jsonc"}:
        try:
            json.loads(_strip_json5_comments(target.read_text(encoding="utf-8")))
            return _pass("json5", size_bytes, f"{exp.upper()} {size_bytes}B")
        except Exception as exc:  # noqa: BLE001
            return _fail("json5", f"Invalid {exp.upper()}: {exc}")

    if exp in {"jsonl", "ndjson"}:
        try:
            lines = [ln for ln in target.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if not lines:
                return _fail("jsonl", f"Empty {exp.upper()} file")
            for ln in lines:
                json.loads(ln)
            return _pass("jsonl", size_bytes, f"{len(lines)} JSON line(s)")
        except Exception as exc:  # noqa: BLE001
            return _fail("jsonl", f"Invalid {exp.upper()}: {exc}")

    if exp == "toml":
        try:
            tomllib.loads(target.read_text(encoding="utf-8"))
            return _pass("toml", size_bytes, f"TOML {size_bytes}B")
        except Exception as exc:  # noqa: BLE001
            return _fail("toml", f"Invalid TOML: {exc}")

    if exp in {"yaml", "yml"}:
        disguised = detect_disguised_error_payload(target)
        if disguised:
            return _fail("yaml", disguised)
        try:
            text = target.read_text(encoding="utf-8")
            if not text.strip():
                return _fail("yaml", "Empty YAML file")
            if importlib.util.find_spec("yaml") is not None:
                import yaml

                parsed = yaml.safe_load(text)
                if parsed is None:
                    return _fail("yaml", "YAML parsed to empty/None")
            else:
                from ggu_vdod.converter.handlers.data_text_handler import _pure_yaml_load

                parsed = _pure_yaml_load(text)
                if parsed is None or parsed == {}:
                    return _fail("yaml", "YAML parsed to empty structure")
            return _pass("yaml", size_bytes, f"YAML {len(text.splitlines())} lines")
        except Exception as exc:  # noqa: BLE001
            return _fail("yaml", f"Invalid YAML: {exc}")

    if exp in {"xml", "xspf", "rss", "atom"}:
        try:
            root = ET.fromstring(target.read_text(encoding="utf-8"))
            return _pass("xml", size_bytes, f"XML <{root.tag.rsplit('}', 1)[-1]}>")
        except Exception as exc:  # noqa: BLE001
            return _fail("xml", f"Invalid XML: {exc}")

    if exp == "plist":
        try:
            plistlib.loads(target.read_bytes())
            return _pass("plist", size_bytes, f"plist {size_bytes}B")
        except Exception as exc:  # noqa: BLE001
            return _fail("plist", f"Invalid plist: {exc}")

    if exp in {"csv", "tsv"}:
        try:
            delim = "\t" if exp == "tsv" else ","
            text = target.read_text(encoding="utf-8")
            rows = [r for r in csv.reader(io.StringIO(text), delimiter=delim) if any(c.strip() for c in r)]
            if not rows:
                return _fail("csv", f"Empty {exp.upper()} table")
            return _pass("csv", size_bytes, f"{len(rows)} row(s)")
        except Exception as exc:  # noqa: BLE001
            return _fail("csv", f"Invalid {exp.upper()}: {exc}")

    if exp in {"ini", "cfg", "conf"}:
        try:
            text = target.read_text(encoding="utf-8")
            if not text.strip():
                return _fail("ini", f"Empty {exp.upper()} file")
            cp = configparser.ConfigParser()
            try:
                cp.read_string(text)
            except configparser.MissingSectionHeaderError:
                cp.read_string("[DEFAULT]\n" + text)
            return _pass("ini", size_bytes, f"{len(cp.sections())} section(s)")
        except Exception as exc:  # noqa: BLE001
            return _fail("ini", f"Invalid {exp.upper()}: {exc}")

    if exp == "parquet":
        raw = target.read_bytes()
        if not (raw.startswith(b"PAR1") and raw.endswith(b"PAR1")):
            return _fail("parquet", "Missing PAR1 Parquet magic")
        if importlib.util.find_spec("pyarrow") is not None:
            import pyarrow.parquet as pq

            tbl = pq.read_table(str(target))
            return _pass("parquet", size_bytes, f"Parquet {tbl.num_rows} rows x {tbl.num_columns} cols")
        return _pass("parquet", size_bytes, f"Parquet {size_bytes}B")

    if exp == "b64":
        try:
            cleaned = "".join(target.read_text(encoding="utf-8").split())
            decoded = base64.b64decode(cleaned, validate=True)
            if not decoded:
                return _fail("base64", "Decoded base64 is empty")
            return _pass("base64", size_bytes, f"b64 -> {len(decoded)}B")
        except Exception as exc:  # noqa: BLE001
            return _fail("base64", f"Invalid base64: {exc}")

    if exp == "hex":
        try:
            cleaned = re.sub(r"\s+", "", target.read_text(encoding="utf-8"))
            decoded = bytes.fromhex(cleaned)
            if not decoded:
                return _fail("hex", "Decoded hex is empty")
            return _pass("hex", size_bytes, f"hex -> {len(decoded)}B")
        except Exception as exc:  # noqa: BLE001
            return _fail("hex", f"Invalid hex: {exc}")

    if exp == "bin":
        try:
            bits = re.sub(r"\s+", "", target.read_text(encoding="utf-8"))
            if not bits or not set(bits) <= {"0", "1"} or len(bits) % 8 != 0:
                return _fail("bin_bits", "Invalid binary bitstring")
            return _pass("bin_bits", size_bytes, f"{len(bits) // 8} byte(s)")
        except Exception as exc:  # noqa: BLE001
            return _fail("bin_bits", f"Invalid bin text: {exc}")

    if exp == "datauri":
        try:
            txt = target.read_text(encoding="utf-8").strip()
            if not txt.startswith("data:") or "," not in txt:
                return _fail("datauri", "Invalid Data URI format")
            _, payload = txt.split(",", 1)
            decoded = base64.b64decode("".join(payload.split()), validate=True)
            if not decoded:
                return _fail("datauri", "Data URI decoded payload is empty")
            return _pass("datauri", size_bytes, f"datauri -> {len(decoded)}B")
        except Exception as exc:  # noqa: BLE001
            return _fail("datauri", f"Invalid Data URI: {exc}")

    if exp == "wasm":
        if not _read_header_bytes(target, size=8).startswith(b"\x00asm"):
            return _fail("wasm", "Missing \\x00asm WASM header")
        return _pass("wasm", size_bytes, f"WASM {size_bytes}B")

    # 10. HTML, Subtitles, Playlists, Text, Code
    try:
        text = target.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        return _fail("utf8", f"Non-UTF-8 text output for .{exp}: {exc}")

    if not text.strip():
        return _fail("utf8", f"Empty text content in .{exp}")

    if exp in {"html", "htm", "xhtml"}:
        if "<" not in text:
            return _fail("html", "HTML output contains no tags")
        return _pass("html", size_bytes, f"HTML {len(text)} chars")
    if exp == "vtt" and not text.lstrip().startswith("WEBVTT"):
        return _fail("vtt", "Missing WEBVTT header")
    if exp == "srt" and "-->" not in text:
        return _fail("srt", "Missing SRT timestamp arrow '-->'")
    if exp in {"ass", "ssa"} and "Dialogue:" not in text and "[Script Info]" not in text:
        return _fail("ass", f"Missing ASS/SSA sections in .{exp}")
    if exp in {"m3u", "m3u8"} and "#EXTM3U" not in text:
        return _fail("m3u", "Missing #EXTM3U header")
    if exp == "pls" and "[playlist]" not in text.lower():
        return _fail("pls", "Missing [playlist] header")
    if exp == "ics" and "BEGIN:VCALENDAR" not in text:
        return _fail("ics", "Missing BEGIN:VCALENDAR")
    if exp == "vcf" and "BEGIN:VCARD" not in text:
        return _fail("vcf", "Missing BEGIN:VCARD")

    return _pass("utf8", size_bytes, f"{exp.upper()} {len(text.splitlines())} line(s)")


__all__ = [
    "ConvertedOutputVerification",
    "EngineLogCapture",
    "EngineLogInspection",
    "ExifInspection",
    "ImageBatchInspection",
    "ImageProbeSummary",
    "MediaProbeSummary",
    "PacingInspection",
    "StrictImageProbeSummary",
    "check_duration_close",
    "check_file_size",
    "check_resolution_tier",
    "detect_disguised_error_payload",
    "detect_image_magic",
    "extract_metadata_date",
    "find_primary_media_file",
    "inspect_engine_logs",
    "inspect_engine_pacing",
    "inspect_image_exif",
    "inspect_image_strict",
    "locate_ffprobe",
    "normalize_image_format_name",
    "probe_image",
    "probe_media",
    "require_ffprobe",
    "validate_metadata_date",
    "verify_converted_output",
    "verify_image_directory",
    "verify_image_paths",
]
