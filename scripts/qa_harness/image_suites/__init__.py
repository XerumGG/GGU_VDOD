"""Isolated registry, context, result types, and auto-discovery for Image QA suites."""

from __future__ import annotations

import importlib
import pkgutil
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from ..core import ensure_src_on_path, format_error_tail

ImageQAStatus = Literal["PASS", "FAIL", "SKIP", "EXPECTED_BLOCKED"]

DEFAULT_IMAGE_QA_URLS: dict[str, str] = {
    "t1_flickr_direct": "https://live.staticflickr.com/7439/16398797386_9682a97ddd_o.jpg",
    "t1_wikimedia_file": "https://commons.wikimedia.org/wiki/File:City_landscape.jpg",
    "t1_wikimedia_8k": "https://commons.wikimedia.org/wiki/File:Landscape_(Unsplash).jpg",
    "t2_artstation": "https://www.artstation.com/artwork/WBd4dv",
    "t2_nasa_html": "https://science.gsfc.nasa.gov/600/featured_images.html",
    "t2_reddit": "https://www.reddit.com/r/EarthPorn/comments/17zkvgt/deep_within_a_new_zealand_forest_oc_1500x996/",
    "t2_flickr_stream": "https://www.flickr.com/photos/projectapolloarchive",
    "t3_unsplash": "https://unsplash.com/photos/landscape-photography-of-mountains-twukN12EN7c",
    "t3_behance": "https://www.behance.net/gallery/24810735/Almap-BBDO-Antarctica-VetorZero",
    "t4_pixiv": "https://www.pixiv.net/en/artworks/98112426",
    "t5_patreon": "https://www.patreon.com/posts/patreon-bonus-2-145610756",
    "t5_getty": "https://www.gettyimages.com/detail/photo/mountain-scenery-royalty-free-image/2179012638",
    "youtube_cover": "https://www.youtube.com/watch?v=xvT1jH8B9AM",
}


@dataclass
class ImageQAContext:
    """Shared runtime context passed to every Image QA suite and test case."""

    max_items: int = 5
    cooldown: float = 2.0
    out_dir: Path = field(default_factory=lambda: Path("scripts/qa_output/images"))
    keep_files: bool = False
    urls_manifest: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_IMAGE_QA_URLS))
    shared_artifacts: dict[str, Path] = field(default_factory=dict)
    extra: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.out_dir = Path(self.out_dir)
        merged = dict(DEFAULT_IMAGE_QA_URLS)
        merged.update(self.urls_manifest or {})
        self.urls_manifest = merged

    @property
    def urls(self) -> dict[str, str]:
        """Alias for ``urls_manifest`` for concise suite access (``ctx.urls[...]``)."""
        return self.urls_manifest

    def url(self, key: str, default: str | None = None) -> str | None:
        """Return a configured manifest URL by *key*, or *default* if absent/empty."""
        val = self.urls_manifest.get(key)
        if val is None or not str(val).strip():
            return default
        return str(val).strip()

    def param(self, key: str, default: str | None = None) -> str | None:
        """Return an extra parameter from ``ctx.extra`` or *default*."""
        return self.extra.get(key, default)

    def case_dir(self, case_id: str) -> Path:
        """Return and create a dedicated working directory for *case_id* under ``out_dir``."""
        safe_id = "".join(ch if ch.isalnum() or ch in {"-", "_", "."} else "_" for ch in case_id)
        target = self.out_dir / "cases" / safe_id
        target.mkdir(parents=True, exist_ok=True)
        return target

    def get_shared_artifact(self, key: str) -> Path | None:
        """Return cached artifact path for *key* if it exists on disk."""
        path = self.shared_artifacts.get(key)
        if path is None:
            return None
        resolved = Path(path)
        return resolved if resolved.exists() else None

    def set_shared_artifact(self, key: str, path: Path | str) -> Path:
        """Register *path* under *key* in ``shared_artifacts`` and return the resolved Path."""
        resolved = Path(path).resolve()
        self.shared_artifacts[key] = resolved
        return resolved


@dataclass
class ImageQACaseResult:
    """Structured outcome for a single Image QA case execution."""

    case_id: str
    suite: str
    tier: str = ""
    status: ImageQAStatus = "PASS"
    elapsed_sec: float = 0.0
    engine_used: str = ""
    discovered_count: int = 0
    downloaded_count: int = 0
    sample_format: str = ""
    sample_resolution: str = ""
    exif_present: bool | None = None
    corrupt_files: int = 0
    error: str = ""
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ImageQACase:
    """Declarative Image QA test case descriptor."""

    case_id: str
    fn: Callable[[ImageQAContext], ImageQACaseResult]
    tier: str = ""
    description: str = ""
    is_network: bool = True
    host_key: str = ""


def make_image_skip_result(
    case_id: str,
    suite: str,
    reason: str,
    *,
    tier: str = "",
    elapsed_sec: float = 0.0,
    details: dict[str, Any] | None = None,
) -> ImageQACaseResult:
    """Build a standardized ``SKIP`` Image QA result."""
    merged = dict(details or {})
    merged.setdefault("skip_reason", reason)
    return ImageQACaseResult(
        case_id=case_id,
        suite=suite,
        tier=tier,
        status="SKIP",
        elapsed_sec=round(elapsed_sec, 3),
        error=reason,
        details=merged,
    )


def make_image_fail_result(
    case_id: str,
    suite: str,
    error: BaseException | str,
    *,
    tier: str = "",
    elapsed_sec: float = 0.0,
    engine_used: str = "",
    discovered_count: int = 0,
    downloaded_count: int = 0,
    sample_format: str = "",
    sample_resolution: str = "",
    exif_present: bool | None = None,
    corrupt_files: int = 0,
    details: dict[str, Any] | None = None,
) -> ImageQACaseResult:
    """Build a standardized ``FAIL`` Image QA result with formatted error tail."""
    return ImageQACaseResult(
        case_id=case_id,
        suite=suite,
        tier=tier,
        status="FAIL",
        elapsed_sec=round(elapsed_sec, 3),
        engine_used=engine_used,
        discovered_count=discovered_count,
        downloaded_count=downloaded_count,
        sample_format=sample_format,
        sample_resolution=sample_resolution,
        exif_present=exif_present,
        corrupt_files=corrupt_files,
        error=format_error_tail(error),
        details=dict(details or {}),
    )


def make_image_blocked_result(
    case_id: str,
    suite: str,
    reason: str,
    *,
    tier: str = "",
    elapsed_sec: float = 0.0,
    engine_used: str = "",
    discovered_count: int = 0,
    downloaded_count: int = 0,
    details: dict[str, Any] | None = None,
) -> ImageQACaseResult:
    """Build a standardized ``EXPECTED_BLOCKED`` result for paywalled/auth-gated Tier 5 sources."""
    return ImageQACaseResult(
        case_id=case_id,
        suite=suite,
        tier=tier,
        status="EXPECTED_BLOCKED",
        elapsed_sec=round(elapsed_sec, 3),
        engine_used=engine_used,
        discovered_count=discovered_count,
        downloaded_count=downloaded_count,
        error=format_error_tail(reason),
        details=dict(details or {}),
    )


class BaseImageQASuite:
    """Abstract base class for Image QA suites."""

    name: str = ""
    description: str = ""
    order: int = 100

    def get_cases(self, ctx: ImageQAContext) -> list[ImageQACase]:
        """Return ordered ``ImageQACase`` definitions for this suite."""
        raise NotImplementedError(f"{type(self).__name__} must implement get_cases(ctx)")

    def run(self, ctx: ImageQAContext) -> list[ImageQACaseResult]:
        """Execute all cases in this suite sequentially."""
        return [case.fn(ctx) for case in self.get_cases(ctx)]


@dataclass(frozen=True)
class ImageSuiteMeta:
    """Metadata entry stored for each registered Image QA suite."""

    name: str
    description: str
    order: int
    suite_cls: type[BaseImageQASuite]


_IMAGE_SUITE_REGISTRY: dict[str, ImageSuiteMeta] = {}


def register_image_suite(
    name: str,
    description: str,
    order: int = 100,
) -> Callable[[type[BaseImageQASuite]], type[BaseImageQASuite]]:
    """Class decorator registering a ``BaseImageQASuite`` subclass under *name*."""
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("Image suite name must be non-empty")

    def decorator(cls: type[BaseImageQASuite]) -> type[BaseImageQASuite]:
        if not issubclass(cls, BaseImageQASuite):
            raise TypeError(f"{cls.__name__} must inherit from BaseImageQASuite")
        existing = _IMAGE_SUITE_REGISTRY.get(clean_name)
        if existing is not None and existing.suite_cls is not cls:
            raise ValueError(f"Duplicate Image QA suite registration for {clean_name!r}")
        cls.name = clean_name
        cls.description = description.strip()
        cls.order = int(order)
        _IMAGE_SUITE_REGISTRY[clean_name] = ImageSuiteMeta(
            name=clean_name,
            description=cls.description,
            order=cls.order,
            suite_cls=cls,
        )
        return cls

    return decorator


def get_registered_image_suites() -> list[ImageSuiteMeta]:
    """Return all registered Image QA suites sorted by ``(order, name)``."""
    return sorted(_IMAGE_SUITE_REGISTRY.values(), key=lambda meta: (meta.order, meta.name))


def get_image_suite(name: str) -> BaseImageQASuite:
    """Instantiate and return the registered Image QA suite named *name*."""
    meta = _IMAGE_SUITE_REGISTRY.get(name)
    if meta is None:
        available = ", ".join(m.name for m in get_registered_image_suites()) or "<none>"
        raise KeyError(f"Unknown Image QA suite {name!r}. Available suites: {available}")
    return meta.suite_cls()


def clear_image_suite_registry() -> None:
    """Clear all registered Image QA suites (intended for unit tests)."""
    _IMAGE_SUITE_REGISTRY.clear()


def discover_image_suites() -> list[str]:
    """Import every ``*.py`` module under ``qa_harness.image_suites`` via ``pkgutil.iter_modules``."""
    ensure_src_on_path()
    imported: list[str] = []
    for module_info in pkgutil.iter_modules(__path__):
        if module_info.name.startswith("_"):
            continue
        full_name = f"{__name__}.{module_info.name}"
        importlib.import_module(full_name)
        imported.append(full_name)
    return imported


__all__ = [
    "DEFAULT_IMAGE_QA_URLS",
    "BaseImageQASuite",
    "ImageQACase",
    "ImageQACaseResult",
    "ImageQAContext",
    "ImageQAStatus",
    "ImageSuiteMeta",
    "clear_image_suite_registry",
    "discover_image_suites",
    "get_image_suite",
    "get_registered_image_suites",
    "make_image_blocked_result",
    "make_image_fail_result",
    "make_image_skip_result",
    "register_image_suite",
]
