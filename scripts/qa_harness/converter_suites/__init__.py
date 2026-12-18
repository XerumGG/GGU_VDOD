"""Converter QA suite registry, context/result dataclasses, and auto-discovery."""

from __future__ import annotations

import importlib
import pkgutil
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from ..core import ensure_src_on_path, format_error_tail

ensure_src_on_path()

from ggu_vdod.converter.models import FormatCategory

ConverterQAStatus = Literal[
    "PASS",
    "FAIL",
    "SKIP_MISSING_TOOL",
    "NO_FIXTURE",
    "SKIP_UNSUPPORTED",
]

CATEGORY_SUITE_MAP: dict[FormatCategory, tuple[str, str]] = {
    FormatCategory.IMAGE: ("image", "01_Image"),
    FormatCategory.VECTOR: ("vector", "02_Vector"),
    FormatCategory.VIDEO: ("video", "03_Video"),
    FormatCategory.AUDIO: ("audio", "04_Audio"),
    FormatCategory.DOCUMENT: ("doc", "05_Document"),
    FormatCategory.SPREADSHEET: ("sheets", "06_Spreadsheet"),
    FormatCategory.PRESENTATION: ("slides", "07_Presentation"),
    FormatCategory.ARCHIVE: ("archive", "08_Archive"),
    FormatCategory.DATA: ("data", "09_Data"),
    FormatCategory.FONT: ("font", "10_Font"),
    FormatCategory.MODEL_3D: ("3d", "11_3D"),
    FormatCategory.DATABASE: ("db", "12_Database"),
    FormatCategory.TEXT: ("text", "13_Text"),
    FormatCategory.CODE: ("code", "14_Code"),
}

SUITE_TO_CATEGORY: dict[str, FormatCategory] = {
    suite_name: cat for cat, (suite_name, _) in CATEGORY_SUITE_MAP.items()
}

SUITE_ALIASES: dict[str, str] = {
    "document": "doc",
    "docs": "doc",
    "spreadsheet": "sheets",
    "sheet": "sheets",
    "presentation": "slides",
    "slide": "slides",
    "model3d": "3d",
    "model_3d": "3d",
    "database": "db",
}


@dataclass
class ConverterQAContext:
    """Shared runtime context passed to every Converter QA suite and case."""

    seeds_dir: Path = field(default_factory=lambda: Path("scripts/qa_fixtures/converter"))
    extra_corpus_dir: Path | None = None
    out_dir: Path = field(default_factory=lambda: Path("scripts/qa_output/converter"))
    strategy: str = "hub-and-spoke"
    workers: int = 4
    timeout: float = 45.0
    max_cases: int = 2000
    keep_files: bool = False
    manifest: dict[str, dict[str, Any]] = field(default_factory=dict)
    extra: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.seeds_dir = Path(self.seeds_dir)
        self.out_dir = Path(self.out_dir)
        if self.extra_corpus_dir is not None:
            self.extra_corpus_dir = Path(self.extra_corpus_dir)

    def case_dir(self, case_id: str) -> Path:
        """Return and create a dedicated working directory for *case_id* under ``out_dir``."""
        safe_id = "".join(ch if ch.isalnum() or ch in {"-", "_", "."} else "_" for ch in case_id)
        target = self.out_dir / "cases" / safe_id
        target.mkdir(parents=True, exist_ok=True)
        return target

    def fixture_entry(self, ext: str) -> dict[str, Any] | None:
        """Return manifest entry for canonical *ext* if present and existing on disk."""
        clean = str(ext or "").strip().lower().lstrip(".")
        entry = self.manifest.get(clean)
        if not entry:
            return None
        path_str = str(entry.get("path") or "").strip()
        if not path_str or entry.get("fixture_source") == "missing":
            return None
        if not Path(path_str).is_file():
            return None
        return entry


@dataclass
class ConverterQACaseResult:
    """Structured outcome for a single Converter QA case execution."""

    case_id: str
    suite: str
    category: str
    pass_kind: str
    src_ext: str
    dst_ext: str
    status: ConverterQAStatus
    elapsed_sec: float = 0.0
    size_bytes: int = 0
    route_label: str = ""
    engines: list[str] = field(default_factory=list)
    fixture_source: str = ""
    missing_tool: str = ""
    verifier: str = ""
    summary: str = ""
    error: str = ""
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ConverterQACase:
    """Declarative Converter QA test case descriptor."""

    case_id: str
    category: str
    pass_kind: str
    src_ext: str
    dst_ext: str
    fn: Callable[[ConverterQAContext], ConverterQACaseResult]
    description: str = ""
    has_fixture: bool = True
    has_route: bool = True


def make_converter_fail_result(
    case_id: str,
    suite: str,
    category: str,
    pass_kind: str,
    src_ext: str,
    dst_ext: str,
    error: BaseException | str,
    *,
    elapsed_sec: float = 0.0,
    route_label: str = "",
    engines: list[str] | None = None,
    fixture_source: str = "",
    verifier: str = "",
    details: dict[str, Any] | None = None,
) -> ConverterQACaseResult:
    """Build a standardized ``FAIL`` Converter QA result with formatted error tail."""
    return ConverterQACaseResult(
        case_id=case_id,
        suite=suite,
        category=category,
        pass_kind=pass_kind,
        src_ext=src_ext,
        dst_ext=dst_ext,
        status="FAIL",
        elapsed_sec=round(elapsed_sec, 3),
        route_label=route_label,
        engines=list(engines or []),
        fixture_source=fixture_source,
        verifier=verifier,
        error=format_error_tail(error),
        details=dict(details or {}),
    )


class BaseConverterQASuite:
    """Abstract base class for Converter QA suites."""

    name: str = ""
    description: str = ""
    order: int = 100
    category: FormatCategory | None = None

    def get_cases(self, ctx: ConverterQAContext) -> list[ConverterQACase]:
        """Return ordered ``ConverterQACase`` definitions for this suite."""
        raise NotImplementedError(f"{type(self).__name__} must implement get_cases(ctx)")


@dataclass(frozen=True)
class ConverterSuiteMeta:
    """Metadata entry stored for each registered Converter QA suite."""

    name: str
    description: str
    order: int
    suite_cls: type[BaseConverterQASuite]


_CONVERTER_SUITE_REGISTRY: dict[str, ConverterSuiteMeta] = {}


def register_converter_suite(
    name: str,
    description: str,
    order: int = 100,
) -> Callable[[type[BaseConverterQASuite]], type[BaseConverterQASuite]]:
    """Class decorator registering a ``BaseConverterQASuite`` subclass under *name*."""
    clean_name = name.strip().lower()
    if not clean_name:
        raise ValueError("Converter suite name must be non-empty")

    def decorator(cls: type[BaseConverterQASuite]) -> type[BaseConverterQASuite]:
        if not issubclass(cls, BaseConverterQASuite):
            raise TypeError(f"{cls.__name__} must inherit from BaseConverterQASuite")
        existing = _CONVERTER_SUITE_REGISTRY.get(clean_name)
        if existing is not None and existing.suite_cls is not cls:
            raise ValueError(f"Duplicate Converter QA suite registration for {clean_name!r}")
        cls.name = clean_name
        cls.description = description.strip()
        cls.order = int(order)
        _CONVERTER_SUITE_REGISTRY[clean_name] = ConverterSuiteMeta(
            name=clean_name,
            description=cls.description,
            order=cls.order,
            suite_cls=cls,
        )
        return cls

    return decorator


def get_registered_converter_suites() -> list[ConverterSuiteMeta]:
    """Return all registered Converter QA suites sorted by ``(order, name)``."""
    return sorted(_CONVERTER_SUITE_REGISTRY.values(), key=lambda meta: (meta.order, meta.name))


def get_converter_suite(name: str) -> BaseConverterQASuite:
    """Instantiate and return the registered Converter QA suite named *name*."""
    clean = SUITE_ALIASES.get(name.strip().lower(), name.strip().lower())
    meta = _CONVERTER_SUITE_REGISTRY.get(clean)
    if meta is None:
        available = ", ".join(m.name for m in get_registered_converter_suites()) or "<none>"
        raise KeyError(f"Unknown Converter QA suite {name!r}. Available suites: {available}")
    return meta.suite_cls()


def discover_converter_suites() -> list[str]:
    """Import every ``*.py`` module under ``qa_harness.converter_suites`` via ``pkgutil.iter_modules``."""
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
    "CATEGORY_SUITE_MAP",
    "SUITE_ALIASES",
    "SUITE_TO_CATEGORY",
    "BaseConverterQASuite",
    "ConverterQACase",
    "ConverterQACaseResult",
    "ConverterQAContext",
    "ConverterQAStatus",
    "ConverterSuiteMeta",
    "discover_converter_suites",
    "get_converter_suite",
    "get_registered_converter_suites",
    "make_converter_fail_result",
    "register_converter_suite",
]
