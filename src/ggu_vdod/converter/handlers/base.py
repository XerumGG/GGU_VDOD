"""Base format handler contract and lazy-loading helpers for converter plugins."""

from __future__ import annotations

from abc import ABC, abstractmethod
from functools import lru_cache
import importlib
import importlib.util
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any, Iterable

from ..models import (
    ConversionContext,
    ConversionEdge,
    FileFormat,
    FormatCategory,
    SecurityError,
)

__all__ = [
    "BaseFormatHandler",
    "ConversionContext",
    "ConversionEdge",
    "FileFormat",
    "FormatCategory",
    "SecurityError",
    "check_cancelled",
    "has_module",
    "lazy_import",
    "normalize_ext",
    "registry_exts",
    "registry_formats",
    "report_progress",
    "run_subprocess",
    "which_binary",
]


def normalize_ext(ext: str | None) -> str:
    """Normalize an extension or format token to lowercase without leading dots."""
    if not ext:
        return ""
    return str(ext).strip().lstrip(".").lower()


@lru_cache(maxsize=128)
def has_module(module_name: str) -> bool:
    """Return True if *module_name* can be imported without actually importing it."""
    try:
        return importlib.util.find_spec(module_name) is not None
    except Exception:
        return False


@lru_cache(maxsize=128)
def lazy_import(module_name: str) -> Any | None:
    """Import *module_name* on first use, returning None if unavailable."""
    try:
        return importlib.import_module(module_name)
    except Exception:
        return None


def which_binary(name: str, custom_path: str = "") -> str | None:
    """Resolve a CLI executable from *custom_path* or system PATH."""
    is_win_magick = sys.platform == "win32" and name.lower() in (
        "magick",
        "magick.exe",
        "imagemagick",
        "convert",
        "convert.exe",
    )

    def _valid_candidate(resolved: str | None) -> str | None:
        if not resolved:
            return None
        if is_win_magick and Path(resolved).name.lower() == "convert.exe":
            return None
        return resolved

    if custom_path:
        p = Path(custom_path)
        if p.is_file():
            hit = _valid_candidate(str(p))
            if hit:
                return hit
        exe_name = f"{name}.exe" if sys.platform == "win32" and not name.lower().endswith(".exe") else name
        candidate = p / exe_name
        if candidate.is_file():
            hit = _valid_candidate(str(candidate))
            if hit:
                return hit
    if is_win_magick:
        if name.lower() in ("convert", "convert.exe"):
            return None
        return _valid_candidate(shutil.which("magick.exe")) or _valid_candidate(shutil.which("magick"))
    return _valid_candidate(shutil.which(name))


def check_cancelled(ctx: ConversionContext) -> None:
    """Raise RuntimeError if the conversion context has been cancelled."""
    cancel_event = getattr(ctx, "cancel_event", None)
    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("Conversion cancelled")


def report_progress(ctx: ConversionContext, fraction: float) -> None:
    """Safely invoke *ctx.progress_cb* clamped to [0.0, 1.0]."""
    cb = getattr(ctx, "progress_cb", None)
    if cb is not None:
        cb(max(0.0, min(1.0, float(fraction))))


def registry_formats(registry: Any) -> list[FileFormat]:
    """Extract FileFormat entries from *registry* across common registry APIs."""
    if registry is None:
        return []
    if hasattr(registry, "all_formats") and callable(registry.all_formats):
        return list(registry.all_formats())
    if hasattr(registry, "formats"):
        fmts = registry.formats
        if isinstance(fmts, dict):
            return list(fmts.values())
        if isinstance(fmts, Iterable):
            return list(fmts)
    if hasattr(registry, "values") and callable(registry.values):
        return list(registry.values())
    if isinstance(registry, Iterable):
        return list(registry)
    return []


def registry_exts(registry: Any, category: FormatCategory | None = None) -> set[str]:
    """Return normalized lowercase extensions present in *registry*, optionally filtered by category."""
    exts: set[str] = set()
    for fmt in registry_formats(registry):
        if category is not None and getattr(fmt, "category", None) != category:
            continue
        ext = normalize_ext(getattr(fmt, "ext", ""))
        if ext:
            exts.add(ext)
    return exts


def run_subprocess(
    cmd: list[str],
    *,
    error_prefix: str = "Command failed",
    timeout: float | None = None,
    cwd: Path | str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a subprocess without flashing a console window on Windows."""
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        cwd=str(cwd) if cwd is not None else None,
        creationflags=creationflags,
    )
    if res.returncode != 0:
        detail = res.stderr.strip() or res.stdout.strip() or f"exit code {res.returncode}"
        raise RuntimeError(f"{error_prefix}: {detail}")
    return res


class BaseFormatHandler(ABC):
    """Abstract base class for all Universal Converter format handlers."""

    id: str = "base"
    priority: int = 50

    @abstractmethod
    def is_available(self) -> bool:
        """Return True when this handler's runtime dependencies are available."""

    @abstractmethod
    def discover_edges(self, registry: Any) -> list[ConversionEdge]:
        """Return all ConversionEdge instances this handler can execute for *registry*."""

    @abstractmethod
    def convert(self, ctx: ConversionContext) -> Path:
        """Execute a single-hop conversion described by *ctx* and return the output Path."""
