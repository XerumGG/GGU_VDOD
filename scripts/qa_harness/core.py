"""Core types, context, result dataclass, and suite registry for the QA harness."""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

QAStatus = Literal["PASS", "FAIL", "SKIP"]
EncodePath = str  # "passthrough" | "gpu:<encoder>" | "cpu:<encoder>" | "audio_only_copy" | "n/a"


def get_repo_root() -> Path:
    """Return the repository root directory (``D:\\GGU_VDOD``)."""
    return Path(__file__).resolve().parents[2]


def ensure_src_on_path() -> Path:
    """Ensure ``<repo>/src`` is on ``sys.path`` so ``ggu_vdod`` imports cleanly."""
    src_dir = get_repo_root() / "src"
    src_str = str(src_dir)
    if src_str not in sys.path:
        sys.path.insert(0, src_str)
    return src_dir


@dataclass
class QAContext:
    """Shared runtime context passed to every QA suite and test case."""

    url: str | None = None
    playlist_url: str | None = None
    out_dir: Path = field(default_factory=lambda: Path("scripts/qa_output"))
    keep_files: bool = False
    cooldown: float = 2.5
    extra: dict[str, str] = field(default_factory=dict)
    shared_artifacts: dict[str, Path] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.out_dir = Path(self.out_dir)

    def param(self, key: str, default: str | None = None) -> str | None:
        """Return a ``--param key=value`` extra parameter or *default*."""
        return self.extra.get(key, default)

    def case_dir(self, case_id: str) -> Path:
        """Return and create a dedicated working directory for *case_id* under ``out_dir``."""
        safe_id = "".join(ch if ch.isalnum() or ch in {"-", "_", "."} else "_" for ch in case_id)
        target = self.out_dir / "cases" / safe_id
        target.mkdir(parents=True, exist_ok=True)
        return target

    def get_shared_artifact(self, key: str) -> Path | None:
        """Return the cached artifact path for *key* if it exists on disk."""
        path = self.shared_artifacts.get(key)
        if path is None:
            return None
        resolved = Path(path)
        return resolved if resolved.exists() else None

    def set_shared_artifact(self, key: str, path: Path | str) -> Path:
        """Store *path* under *key* in ``shared_artifacts`` and return the resolved Path."""
        resolved = Path(path).resolve()
        self.shared_artifacts[key] = resolved
        return resolved

    def archive_db_path(self) -> Path:
        """Return an isolated archive DB path inside ``out_dir`` (never user AppData)."""
        self.out_dir.mkdir(parents=True, exist_ok=True)
        return self.out_dir / "qa_archive.db"


@dataclass
class QACaseResult:
    """Structured outcome for a single QA case execution."""

    case_id: str
    suite: str
    status: QAStatus
    elapsed_sec: float = 0.0
    file_size_mb: float | None = None
    vcodec: str = ""
    acodec: str = ""
    resolution: str = ""
    pix_fmt: str = ""
    metadata_date: str = ""
    encode_path: EncodePath = "n/a"
    details: dict[str, Any] = field(default_factory=dict)
    error: str = ""


@dataclass(frozen=True)
class QACase:
    """Declarative test case descriptor returned by ``BaseQASuite.get_cases``."""

    case_id: str
    fn: Callable[[QAContext], QACaseResult]
    description: str = ""
    is_network: bool = True


def format_error_tail(
    exc_or_text: BaseException | str,
    *,
    max_lines: int = 12,
    max_chars: int = 1200,
) -> str:
    """Return a concise tail of an exception message or stderr output."""
    raw = f"{type(exc_or_text).__name__}: {exc_or_text}" if isinstance(exc_or_text, BaseException) else str(exc_or_text)
    lines = [line.rstrip() for line in raw.strip().splitlines() if line.strip()]
    if not lines:
        return "Unknown failure"
    tail = "\n".join(lines[-max_lines:])
    if len(tail) > max_chars:
        tail = tail[-max_chars:]
    return tail


def make_skip_result(
    case_id: str,
    suite: str,
    reason: str,
    *,
    elapsed_sec: float = 0.0,
    details: dict[str, Any] | None = None,
) -> QACaseResult:
    """Build a standardized ``SKIP`` result."""
    merged = dict(details or {})
    merged.setdefault("skip_reason", reason)
    return QACaseResult(
        case_id=case_id,
        suite=suite,
        status="SKIP",
        elapsed_sec=round(elapsed_sec, 3),
        encode_path="n/a",
        details=merged,
        error=reason,
    )


def make_fail_result(
    case_id: str,
    suite: str,
    error: BaseException | str,
    *,
    elapsed_sec: float = 0.0,
    file_size_mb: float | None = None,
    vcodec: str = "",
    acodec: str = "",
    resolution: str = "",
    pix_fmt: str = "",
    metadata_date: str = "",
    encode_path: EncodePath = "n/a",
    details: dict[str, Any] | None = None,
) -> QACaseResult:
    """Build a standardized ``FAIL`` result with formatted error tail."""
    return QACaseResult(
        case_id=case_id,
        suite=suite,
        status="FAIL",
        elapsed_sec=round(elapsed_sec, 3),
        file_size_mb=file_size_mb,
        vcodec=vcodec,
        acodec=acodec,
        resolution=resolution,
        pix_fmt=pix_fmt,
        metadata_date=metadata_date,
        encode_path=encode_path,
        details=dict(details or {}),
        error=format_error_tail(error),
    )


class BaseQASuite:
    """Abstract base class for QA suites."""

    name: str = ""
    description: str = ""
    order: int = 100

    def get_cases(self, ctx: QAContext) -> list[QACase]:
        """Return ordered ``QACase`` definitions for this suite."""
        raise NotImplementedError(f"{type(self).__name__} must implement get_cases(ctx)")

    def run(self, ctx: QAContext) -> list[QACaseResult]:
        """Execute all cases in this suite sequentially without runner pacing."""
        return [case.fn(ctx) for case in self.get_cases(ctx)]


@dataclass(frozen=True)
class SuiteMeta:
    """Metadata entry stored for each registered QA suite."""

    name: str
    description: str
    order: int
    suite_cls: type[BaseQASuite]


_SUITE_REGISTRY: dict[str, SuiteMeta] = {}


def register_suite(
    name: str,
    description: str,
    order: int = 100,
) -> Callable[[type[BaseQASuite]], type[BaseQASuite]]:
    """Class decorator registering a ``BaseQASuite`` subclass under *name*."""
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("Suite name must be non-empty")

    def decorator(cls: type[BaseQASuite]) -> type[BaseQASuite]:
        if not issubclass(cls, BaseQASuite):
            raise TypeError(f"{cls.__name__} must inherit from BaseQASuite")
        existing = _SUITE_REGISTRY.get(clean_name)
        if existing is not None and existing.suite_cls is not cls:
            raise ValueError(f"Duplicate QA suite registration for {clean_name!r}")
        cls.name = clean_name
        cls.description = description.strip()
        cls.order = int(order)
        _SUITE_REGISTRY[clean_name] = SuiteMeta(
            name=clean_name,
            description=cls.description,
            order=cls.order,
            suite_cls=cls,
        )
        return cls

    return decorator


def get_registered_suites() -> list[SuiteMeta]:
    """Return all registered suites sorted by ``(order, name)``."""
    return sorted(_SUITE_REGISTRY.values(), key=lambda meta: (meta.order, meta.name))


def get_suite(name: str) -> BaseQASuite:
    """Instantiate and return the registered suite named *name*."""
    meta = _SUITE_REGISTRY.get(name)
    if meta is None:
        available = ", ".join(m.name for m in get_registered_suites()) or "<none>"
        raise KeyError(f"Unknown QA suite {name!r}. Available suites: {available}")
    return meta.suite_cls()


def clear_suite_registry() -> None:
    """Clear all registered suites (intended for unit tests)."""
    _SUITE_REGISTRY.clear()


__all__ = [
    "BaseQASuite",
    "EncodePath",
    "QACase",
    "QACaseResult",
    "QAContext",
    "QAStatus",
    "SuiteMeta",
    "clear_suite_registry",
    "ensure_src_on_path",
    "format_error_tail",
    "get_registered_suites",
    "get_repo_root",
    "get_suite",
    "make_fail_result",
    "make_skip_result",
    "register_suite",
]
