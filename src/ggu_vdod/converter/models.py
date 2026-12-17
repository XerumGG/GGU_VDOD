"""Core pure-Python data models and exceptions for the Universal File Converter."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
import threading
from typing import Any, Callable


class FormatCategory(str, Enum):
    """Canonical 14 format categories across the Universal File Converter."""

    IMAGE = "Image"
    VECTOR = "Vector"
    VIDEO = "Video"
    AUDIO = "Audio"
    TEXT = "Text"
    DATA = "Data"
    CODE = "Code"
    DOCUMENT = "Document"
    SPREADSHEET = "Spreadsheet"
    PRESENTATION = "Presentation"
    ARCHIVE = "Archive"
    FONT = "Font"
    MODEL_3D = "3D"
    DATABASE = "Database"


class ConversionError(RuntimeError):
    """Raised when a conversion route is unavailable or fails during execution."""


class ConversionCancelledError(ConversionError):
    """Raised when a conversion is cancelled via cancel_event."""


class SecurityError(ConversionError):
    """Raised when a conversion encounters a security violation (e.g. Zip-Slip)."""


@dataclass(frozen=True, slots=True)
class FileFormat:
    """Canonical descriptor for a single file format extension."""

    ext: str
    mime: str
    name: str
    category: FormatCategory
    aliases: tuple[str, ...] = ()
    is_lossless: bool = False
    is_popular: bool = False
    is_intermediate: bool = True
    is_dead_end: bool = False


@dataclass(frozen=True, slots=True)
class ConversionEdge:
    """Directed weighted conversion edge between two canonical format extensions."""

    src: str
    dst: str
    handler_id: str
    cost: float
    supports_gpu: bool = False
    is_remux: bool = False
    is_lossless: bool = False
    is_wrapper: bool = False

    @property
    def src_ext(self) -> str:
        return self.src

    @property
    def dst_ext(self) -> str:
        return self.dst

    @property
    def engine(self) -> str:
        return self.handler_id


@dataclass(frozen=True, slots=True)
class ConversionRoute:
    """Resolved single-hop or multi-hop path from source to target extension."""

    src: str
    dst: str
    edges: tuple[ConversionEdge, ...]
    total_cost: float

    @property
    def hops(self) -> tuple[str, ...]:
        if not self.edges:
            return (self.src,) if self.src == self.dst else ()
        return (self.src,) + tuple(edge.dst for edge in self.edges)

    @property
    def engines(self) -> tuple[str, ...]:
        return tuple(edge.handler_id for edge in self.edges)

    @property
    def steps(self) -> int:
        return len(self.edges)

    @property
    def src_ext(self) -> str:
        return self.src

    @property
    def dst_ext(self) -> str:
        return self.dst


@dataclass(frozen=True, slots=True)
class ConversionContext:
    """Execution context passed to format handlers for a single conversion hop."""

    src_path: Path
    dst_path: Path
    src_ext: str
    dst_ext: str
    sandbox_dir: Path
    accelerator: str = "auto"
    cancel_event: threading.Event | None = None
    progress_cb: Callable[[float, str], None] | None = None
    options: dict[str, Any] = field(default_factory=dict)


__all__ = [
    "ConversionCancelledError",
    "ConversionContext",
    "ConversionEdge",
    "ConversionError",
    "ConversionRoute",
    "FileFormat",
    "FormatCategory",
    "SecurityError",
]
