"""Core data models and shared helpers for the Raw & High-Resolution Image Downloader."""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from pathlib import Path
import posixpath
import re
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit
import uuid

RAW_IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {
        "dng",
        "cr2",
        "cr3",
        "nef",
        "arw",
        "orf",
        "rw2",
        "raf",
    }
)

RASTER_AND_VECTOR_EXTENSIONS: frozenset[str] = frozenset(
    {
        "png",
        "jpg",
        "jpeg",
        "webp",
        "avif",
        "jxl",
        "tiff",
        "tif",
        "bmp",
        "gif",
        "svg",
        "heic",
        "heif",
        "ico",
    }
)

IMAGE_EXTENSIONS: frozenset[str] = RAW_IMAGE_EXTENSIONS | RASTER_AND_VECTOR_EXTENSIONS

CONTENT_TYPE_TO_EXT: dict[str, str] = {
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "image/avif": "avif",
    "image/jxl": "jxl",
    "image/tiff": "tiff",
    "image/bmp": "bmp",
    "image/x-ms-bmp": "bmp",
    "image/gif": "gif",
    "image/svg+xml": "svg",
    "image/heic": "heic",
    "image/heif": "heif",
    "image/x-icon": "ico",
    "image/vnd.microsoft.icon": "ico",
    "image/x-adobe-dng": "dng",
    "image/x-canon-cr2": "cr2",
    "image/x-canon-cr3": "cr3",
    "image/x-nikon-nef": "nef",
    "image/x-sony-arw": "arw",
    "image/x-olympus-orf": "orf",
    "image/x-panasonic-rw2": "rw2",
    "image/x-fuji-raf": "raf",
}

_INVALID_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_MULTISPACE_RE = re.compile(r"\s+")
_WINDOWS_RESERVED_NAMES: frozenset[str] = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
_HEIGHT_PRESET_TOKENS: frozenset[str] = frozenset(
    {"480p", "720p", "hd", "1080p", "fhd", "1440p", "2k", "qhd", "2160p", "4k", "uhd", "8k"}
)
_RESOLUTION_PRESETS: dict[str, int] = {
    "any": 0,
    "all": 0,
    "none": 0,
    "0": 0,
    "480p": 480,
    "720p": 720,
    "hd": 720,
    "1080p": 1080,
    "fhd": 1080,
    "1440p": 1440,
    "2k": 1440,
    "qhd": 1440,
    "2160p": 2160,
    "4k": 2160,
    "uhd": 2160,
    "8k": 4320,
}


def normalize_image_ext(ext: str | None) -> str:
    """Normalize an image file extension to lowercase without a leading dot."""
    cleaned = str(ext or "").strip().lower().lstrip(".")
    if cleaned == "tif":
        return "tiff"
    return cleaned


def extract_domain(url: str) -> str:
    """Extract normalized hostname (without leading ``www.``) from *url*."""
    try:
        host = (urlsplit(str(url or "").strip()).hostname or "").strip().lower()
    except ValueError:
        return ""
    if host.startswith("www."):
        host = host[4:]
    return host


def extract_ext_from_url(url: str) -> str:
    """Infer an image extension from *url* path or CDN query parameters."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return ""

    path = unquote(parts.path or "")
    # Handle Twitter/X `:orig` / `:large` suffix attached to path
    if ":" in posixpath.basename(path):
        base, _, _suffix = posixpath.basename(path).rpartition(":")
        if "." in base:
            path = base
    _, ext = posixpath.splitext(path.lower())
    ext_clean = ext.lstrip(".")
    if ext_clean in IMAGE_EXTENSIONS:
        return ext_clean

    for key, val in parse_qsl(parts.query, keep_blank_values=False):
        if key.lower() in {"format", "fm", "ext"}:
            cand = val.strip().lower().lstrip(".")
            if cand in IMAGE_EXTENSIONS:
                return cand
    return ""


def sanitize_filename(name: str, fallback: str = "image") -> str:
    """Sanitize a filename or folder segment safely for Windows and POSIX paths."""
    raw = unquote(str(name or "").strip())
    raw = raw.replace("..", "_")
    cleaned = _INVALID_FILENAME_CHARS_RE.sub("_", raw)
    cleaned = _MULTISPACE_RE.sub(" ", cleaned).strip(" .")
    if not cleaned:
        cleaned = fallback
    stem_part = cleaned.partition(".")[0].upper()
    if stem_part in _WINDOWS_RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    if len(cleaned) > 160:
        stem, dot, ext = cleaned.rpartition(".")
        if dot and len(ext) <= 8:
            cleaned = f"{stem[:150]}.{ext}"
        else:
            cleaned = cleaned[:160]
    return cleaned


def parse_min_resolution(value: str | int | None) -> int:
    """Parse a minimum resolution filter (e.g. ``'1080p'``, ``'>= 800px'``, ``800``) to pixels."""
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value))
    text = str(value).strip().lower()
    if not text:
        return 0
    if text in _RESOLUTION_PRESETS:
        return _RESOLUTION_PRESETS[text]
    for token, px in _RESOLUTION_PRESETS.items():
        if token not in {"0", "any", "all", "none"} and re.search(rf"\b{re.escape(token)}\b", text):
            return px
    match = re.search(r"(\d{2,5})", text)
    if match:
        return max(0, int(match.group(1)))
    return 0


def meets_min_resolution(width: int, height: int, min_resolution: str | int | None) -> bool:
    """Return True if ``(width, height)`` satisfies *min_resolution* (or dimensions are unknown)."""
    min_px = parse_min_resolution(min_resolution)
    if min_px <= 0 or (width <= 0 and height <= 0):
        return True
    text = str(min_resolution or "").strip().lower()
    is_height_preset = any(
        re.search(rf"\b{re.escape(tok)}\b", text) for tok in _HEIGHT_PRESET_TOKENS
    )
    if is_height_preset and width > 0 and height > 0:
        return min(width, height) >= min_px
    return max(width, height) >= min_px


def normalize_save_as(value: str | None) -> str:
    """Normalize a ``save_as`` target format string to ``'original'`` or lowercase ext."""
    raw = str(value or "").strip().lower()
    if not raw or "original" in raw or raw in {"raw", "keep", "auto"}:
        return "original"
    # Support labels like "PNG (Lossless)" or "JPEG (.jpg)"
    token = raw.split("(")[0].strip().lstrip(".")
    if token == "jpeg":
        return "jpg"
    if token == "tif":
        return "tiff"
    return token


def sanitize_header_dict(headers: dict[str, str] | None) -> dict[str, str]:
    """Return a clean string-keyed header dictionary."""
    if not isinstance(headers, dict):
        return {}
    return {str(k): str(v) for k, v in headers.items() if k is not None and v is not None}


@dataclass(slots=True)
class ImageAsset:
    """Discovered image or RAW photo candidate returned by extractors."""

    url: str
    original_url: str = ""
    source_url: str = ""
    title: str = ""
    filename: str = ""
    ext: str = ""
    width: int = 0
    height: int = 0
    size_bytes: int = 0
    thumbnail_url: str = ""
    domain: str = ""
    gallery_name: str = ""
    engine: str = ""
    tier: int = 2
    selected: bool = True
    asset_id: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.url = str(self.url or "").strip()
        self.original_url = str(self.original_url or "").strip() or self.url
        self.source_url = str(self.source_url or "").strip()
        self.title = str(self.title or "").strip()
        self.ext = normalize_image_ext(self.ext) or extract_ext_from_url(self.url)
        self.width = max(0, int(self.width or 0))
        self.height = max(0, int(self.height or 0))
        self.size_bytes = max(0, int(self.size_bytes or 0))
        self.thumbnail_url = str(self.thumbnail_url or "").strip()
        if not self.domain:
            self.domain = extract_domain(self.url) or extract_domain(self.source_url)
        self.gallery_name = str(self.gallery_name or "").strip()
        self.engine = str(self.engine or "").strip()
        self.tier = int(self.tier or 2)
        self.selected = bool(self.selected)
        if not self.asset_id:
            self.asset_id = uuid.uuid4().hex[:12]
        if not self.filename:
            self.filename = self._infer_filename()
        self.headers = sanitize_header_dict(self.headers)
        if not isinstance(self.metadata, dict):
            self.metadata = {}

    def _infer_filename(self) -> str:
        try:
            path = unquote(urlsplit(self.url).path or "")
        except ValueError:
            path = ""
        base = posixpath.basename(path)
        if ":" in base:
            head, _, _ = base.rpartition(":")
            if "." in head:
                base = head
        if base:
            cleaned = sanitize_filename(base, fallback="")
            if cleaned:
                if self.ext and "." not in cleaned:
                    return f"{cleaned}.{self.ext}"
                return cleaned
        if self.title:
            stem = sanitize_filename(self.title, fallback="image")
            if self.ext and not stem.lower().endswith(f".{self.ext}"):
                return f"{stem}.{self.ext}"
            return stem
        ext = self.ext or "jpg"
        return f"image_{self.asset_id[:8]}.{ext}"

    @property
    def resolution_label(self) -> str:
        if self.width > 0 and self.height > 0:
            return f"{self.width}x{self.height}"
        return ""

    @property
    def display_name(self) -> str:
        return self.filename or self.title or self.url

    @property
    def id(self) -> str:
        return self.asset_id

    @id.setter
    def id(self, value: str) -> None:
        self.asset_id = str(value or "").strip()

    @property
    def preview_url(self) -> str:
        return self.thumbnail_url or self.original_url or self.url

    @preview_url.setter
    def preview_url(self, value: str) -> None:
        self.thumbnail_url = str(value or "").strip()

    @property
    def source_tier(self) -> str:
        override = self.metadata.get("source_tier")
        if override:
            return str(override)
        return f"Tier {self.tier} ({self.engine})" if self.engine else f"Tier {self.tier}"

    @source_tier.setter
    def source_tier(self, value: str) -> None:
        self.metadata["source_tier"] = str(value or "").strip()

    @property
    def site_name(self) -> str:
        override = self.metadata.get("site_name")
        if override:
            return str(override)
        return self.domain or self.gallery_name

    @site_name.setter
    def site_name(self, value: str) -> None:
        self.metadata["site_name"] = str(value or "").strip()

    @property
    def exif_summary(self) -> str:
        explicit = self.metadata.get("exif_summary")
        if explicit:
            return str(explicit)
        parts: list[str] = []
        for label, key in (
            ("Camera", "camera"),
            ("Model", "model"),
            ("Color", "color_space"),
            ("Profile", "icc_profile_name"),
        ):
            val = self.metadata.get(key)
            if val:
                parts.append(f"{label}: {val}")
        if parts:
            return " · ".join(parts)
        if self.ext and self.resolution_label:
            return f"{self.ext.upper()} · {self.resolution_label}"
        return self.ext.upper() if self.ext else ""

    @exif_summary.setter
    def exif_summary(self, value: str) -> None:
        self.metadata["exif_summary"] = str(value or "").strip()


@dataclass(slots=True)
class ImageDownloadOptions:
    """Configuration options for extraction, downloading, and postprocessing."""

    output_dir: str | Path = ""
    engine: str = "auto"
    save_as: str = "original"
    min_resolution: str | int = "any"
    folder_structure: str = "flat"
    parallel_streams: int = 4
    strip_exif: bool = False
    dedupe_sha256: bool = True
    probe_head: bool = True
    upgrade_cdn_urls: bool = True
    include_raw: bool = True
    cookies_file: str = ""
    cookies_browser: str = ""
    user_agent: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    timeout_seconds: float = 30.0
    max_assets_per_url: int = 200
    image_quality: int = 92
    verify_ssl: bool = True

    def __post_init__(self) -> None:
        self.engine = str(self.engine or "auto").strip().lower()
        self.save_as = str(self.save_as or "original").strip()
        self.folder_structure = str(self.folder_structure or "flat").strip().lower()
        if self.folder_structure not in {"flat", "gallery", "domain"}:
            self.folder_structure = "flat"
        self.parallel_streams = max(1, min(16, int(self.parallel_streams or 4)))
        self.timeout_seconds = max(1.0, float(self.timeout_seconds or 30.0))
        self.max_assets_per_url = max(1, int(self.max_assets_per_url or 200))
        self.image_quality = max(1, min(100, int(self.image_quality or 92)))
        self.headers = sanitize_header_dict(self.headers)

    @property
    def folder_mode(self) -> str:
        return self.folder_structure

    @folder_mode.setter
    def folder_mode(self, value: str) -> None:
        norm = str(value or "flat").strip().lower()
        self.folder_structure = norm if norm in {"flat", "gallery", "domain"} else "flat"

    @property
    def concurrency(self) -> int:
        return self.parallel_streams

    @concurrency.setter
    def concurrency(self, value: int) -> None:
        self.parallel_streams = max(1, min(16, int(value or 4)))

    @property
    def deduplicate_sha256(self) -> bool:
        return self.dedupe_sha256

    @deduplicate_sha256.setter
    def deduplicate_sha256(self, value: bool) -> None:
        self.dedupe_sha256 = bool(value)

    @property
    def extractor_mode(self) -> str:
        return self.engine

    @extractor_mode.setter
    def extractor_mode(self, value: str) -> None:
        self.engine = str(value or "auto").strip().lower()


@dataclass(slots=True)
class ImageJobResult:
    """Outcome record for one downloaded (or skipped/failed) image asset."""

    asset: ImageAsset | None = None
    url: str = ""
    status: str = "pending"
    output_path: str = ""
    sha256: str = ""
    bytes_downloaded: int = 0
    width: int = 0
    height: int = 0
    ext: str = ""
    engine: str = ""
    error: str = ""
    skipped_reason: str = ""
    postprocessed: bool = False
    elapsed_seconds: float = 0.0

    @property
    def path(self) -> Path | None:
        return Path(self.output_path) if self.output_path else None


def coerce_options(options: ImageDownloadOptions | dict[str, Any] | None) -> ImageDownloadOptions:
    """Convert None or a mapping into an :class:`ImageDownloadOptions` instance."""
    if isinstance(options, ImageDownloadOptions):
        return options
    if not isinstance(options, dict):
        return ImageDownloadOptions()
    alias_map = {
        "folder_mode": "folder_structure",
        "concurrency": "parallel_streams",
        "deduplicate_sha256": "dedupe_sha256",
        "extractor_mode": "engine",
    }
    normalized = dict(options)
    for alias, target in alias_map.items():
        if alias in normalized and target not in normalized:
            normalized[target] = normalized[alias]
    valid_names = {f.name for f in fields(ImageDownloadOptions)}
    filtered = {k: v for k, v in normalized.items() if k in valid_names}
    return ImageDownloadOptions(**filtered)
