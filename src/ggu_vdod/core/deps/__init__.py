"""Core dependency engine: versioned, verified, ref-counted Layer B binaries."""

from .catalog import DepCatalog
from .manager import DependencyManager
from .models import (
    DepCancelledError,
    DepChecksumError,
    DepConstraintError,
    DepError,
    DepExtractionError,
    DepNotFoundError,
    DepProgress,
    DepSpec,
    DepUpdateInfo,
    InstalledDepRecord,
)
from .state import DepStateStore
from .versioning import compare_versions, is_newer_version, parse_version, satisfies

__all__ = [
    "DepCancelledError",
    "DepCatalog",
    "DepChecksumError",
    "DepConstraintError",
    "DepError",
    "DepExtractionError",
    "DepNotFoundError",
    "DepProgress",
    "DepSpec",
    "DepStateStore",
    "DepUpdateInfo",
    "DependencyManager",
    "InstalledDepRecord",
    "compare_versions",
    "is_newer_version",
    "parse_version",
    "satisfies",
]
