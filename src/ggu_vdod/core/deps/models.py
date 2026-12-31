"""Data models and exceptions for the managed dependency engine."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

UpdatePolicy = Literal["rolling", "pinned"]
ExtractFormat = Literal["zip", "tar.gz", "single_exe", "7z"]
DepStage = Literal[
    "queued",
    "downloading",
    "verifying",
    "extracting",
    "ready",
    "failed",
    "cancelled",
]

VALID_UPDATE_POLICIES: tuple[UpdatePolicy, ...] = ("rolling", "pinned")
VALID_EXTRACT_FORMATS: tuple[ExtractFormat, ...] = ("zip", "tar.gz", "single_exe", "7z")


class DepError(Exception):
    """Base exception for dependency engine errors."""


class DepNotFoundError(DepError):
    """Raised when a requested dependency or version cannot be found."""


class DepConstraintError(DepError):
    """Raised when a dependency version fails to satisfy a constraint."""


class DepChecksumError(DepError):
    """Raised when a downloaded dependency artifact fails SHA-256 verification."""

    def __init__(
        self,
        message: str = "",
        dep_id: str = "",
        expected: str = "",
        actual: str = "",
    ) -> None:
        self.dep_id = dep_id
        self.expected = expected
        self.actual = actual
        if not message and (dep_id or expected or actual):
            message = (
                f"Checksum mismatch for {dep_id or 'dependency'}: "
                f"expected {expected or '<empty>'}, got {actual or '<empty>'}"
            )
        super().__init__(message)


class DepExtractionError(DepError):
    """Raised when extracting or locating binaries in a dependency archive fails."""


class DepCancelledError(DepError):
    """Raised when a dependency operation is cancelled by the caller."""


@dataclass(frozen=True)
class DepSpec:
    """Catalog specification for a managed Layer B dependency engine."""

    id: str
    name: str
    version: str
    update_policy: UpdatePolicy
    arch: str = "win-x64"
    url: str = ""
    sha256: str = ""
    size_bytes: int = 0
    extract: ExtractFormat = "zip"
    binaries: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.update_policy not in VALID_UPDATE_POLICIES:
            raise ValueError(
                f"Invalid update_policy {self.update_policy!r}; "
                f"expected one of {VALID_UPDATE_POLICIES}"
            )
        if self.extract not in VALID_EXTRACT_FORMATS:
            raise ValueError(
                f"Invalid extract format {self.extract!r}; "
                f"expected one of {VALID_EXTRACT_FORMATS}"
            )
        object.__setattr__(self, "size_bytes", int(self.size_bytes))
        object.__setattr__(self, "binaries", dict(self.binaries))

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DepSpec:
        if not isinstance(data, dict):
            raise ValueError(f"DepSpec data must be a dict, got {type(data).__name__}")

        dep_id = data.get("id")
        name = data.get("name")
        version = data.get("version")
        update_policy = data.get("update_policy")

        if not isinstance(dep_id, str) or not dep_id.strip():
            raise ValueError("DepSpec 'id' must be a non-empty string")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"DepSpec 'name' for {dep_id!r} must be a non-empty string")
        if not isinstance(version, str) or not version.strip():
            raise ValueError(f"DepSpec 'version' for {dep_id!r} must be a non-empty string")
        if update_policy not in VALID_UPDATE_POLICIES:
            raise ValueError(
                f"Invalid update_policy {update_policy!r} for {dep_id!r}; "
                f"expected one of {VALID_UPDATE_POLICIES}"
            )

        extract = data.get("extract", "zip")
        if extract not in VALID_EXTRACT_FORMATS:
            raise ValueError(
                f"Invalid extract format {extract!r} for {dep_id!r}; "
                f"expected one of {VALID_EXTRACT_FORMATS}"
            )

        raw_binaries = data.get("binaries", {})
        if not isinstance(raw_binaries, dict):
            raise ValueError(f"DepSpec 'binaries' for {dep_id!r} must be a dict")
        binaries = {str(k): str(v) for k, v in raw_binaries.items()}

        raw_size = data.get("size_bytes", 0)
        try:
            size_bytes = int(raw_size)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"DepSpec 'size_bytes' for {dep_id!r} must be an integer, got {raw_size!r}"
            ) from exc

        return cls(
            id=dep_id,
            name=name,
            version=version,
            update_policy=update_policy,
            arch=str(data.get("arch", "win-x64")),
            url=str(data.get("url", "")),
            sha256=str(data.get("sha256", "")),
            size_bytes=size_bytes,
            extract=extract,
            binaries=binaries,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "update_policy": self.update_policy,
            "arch": self.arch,
            "url": self.url,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "extract": self.extract,
            "binaries": dict(self.binaries),
        }


@dataclass
class InstalledDepRecord:
    """Persistent state record for an installed dependency."""

    id: str
    active_version: str
    installed_versions: list[str] = field(default_factory=list)
    sha256: str = ""
    size_bytes: int = 0
    dependents: list[str] = field(default_factory=list)
    pending_delete_versions: list[str] = field(default_factory=list)
    installed_at: str = ""
    updated_at: str = ""

    @property
    def ref_count(self) -> int:
        return len(self.dependents)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> InstalledDepRecord:
        if not isinstance(data, dict):
            raise ValueError(
                f"InstalledDepRecord data must be a dict, got {type(data).__name__}"
            )

        dep_id = data.get("id")
        active_version = data.get("active_version")
        if not isinstance(dep_id, str) or not dep_id.strip():
            raise ValueError("InstalledDepRecord 'id' must be a non-empty string")
        if not isinstance(active_version, str):
            raise ValueError(
                f"InstalledDepRecord 'active_version' for {dep_id!r} must be a string"
            )

        def _copy_str_list(key: str) -> list[str]:
            val = data.get(key, [])
            if not isinstance(val, list):
                raise ValueError(
                    f"InstalledDepRecord {key!r} for {dep_id!r} must be a list"
                )
            return [str(item) for item in val]

        raw_size = data.get("size_bytes", 0)
        try:
            size_bytes = int(raw_size)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"InstalledDepRecord 'size_bytes' for {dep_id!r} must be an integer, got {raw_size!r}"
            ) from exc

        return cls(
            id=dep_id,
            active_version=active_version,
            installed_versions=_copy_str_list("installed_versions"),
            sha256=str(data.get("sha256", "")),
            size_bytes=size_bytes,
            dependents=_copy_str_list("dependents"),
            pending_delete_versions=_copy_str_list("pending_delete_versions"),
            installed_at=str(data.get("installed_at", "")),
            updated_at=str(data.get("updated_at", "")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "active_version": self.active_version,
            "installed_versions": list(self.installed_versions),
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "dependents": list(self.dependents),
            "pending_delete_versions": list(self.pending_delete_versions),
            "installed_at": self.installed_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class DepProgress:
    """Progress snapshot emitted while installing or updating a dependency."""

    dep_id: str
    stage: DepStage
    downloaded_bytes: int = 0
    total_bytes: int = 0
    speed_bps: float = 0.0
    error: str | None = None


@dataclass(frozen=True)
class DepUpdateInfo:
    """Describes an available update for an installed dependency."""

    dep_id: str
    current_version: str
    available_version: str
    size_bytes: int
    update_policy: UpdatePolicy
