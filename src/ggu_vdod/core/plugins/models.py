"""Data models, type literals, and exceptions for the headless Layer A plugin host."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from ggu_vdod.core.deps.models import DepProgress

PluginSurface = Literal["workspace_tab", "background_service", "extension"]
PluginTier = Literal["official", "community"]
PluginRuntime = Literal["python_sdk", "stdio_rpc"]
PluginInstallStage = Literal[
    "resolving",
    "downloading_plugin",
    "verifying_plugin",
    "downloading_deps",
    "activating",
    "ready",
    "failed",
    "cancelled",
]

VALID_PLUGIN_SURFACES: tuple[PluginSurface, ...] = (
    "workspace_tab",
    "background_service",
    "extension",
)
VALID_PLUGIN_TIERS: tuple[PluginTier, ...] = ("official", "community")
VALID_PLUGIN_RUNTIMES: tuple[PluginRuntime, ...] = ("python_sdk", "stdio_rpc")
VALID_PLUGIN_INSTALL_STAGES: tuple[PluginInstallStage, ...] = (
    "resolving",
    "downloading_plugin",
    "verifying_plugin",
    "downloading_deps",
    "activating",
    "ready",
    "failed",
    "cancelled",
)


class PluginError(Exception):
    """Base exception for Layer A plugin host errors."""


class PluginManifestError(PluginError):
    """Raised when a plugin manifest fails schema or policy validation."""


class PluginChecksumError(PluginError):
    """Raised when a downloaded plugin archive fails SHA-256 verification."""

    def __init__(
        self,
        message: str = "",
        plugin_id: str = "",
        expected: str = "",
        actual: str = "",
    ) -> None:
        self.plugin_id = plugin_id
        self.expected = expected
        self.actual = actual
        if not message and (plugin_id or expected or actual):
            message = (
                f"Checksum mismatch for plugin {plugin_id or '<unknown>'}: "
                f"expected {expected or '<empty>'}, got {actual or '<empty>'}"
            )
        super().__init__(message)


class PluginNotFoundError(PluginError):
    """Raised when a requested plugin cannot be found in catalog or installed state."""


class PluginRuntimeUnsupportedError(PluginError):
    """Raised when a plugin targets a runtime not supported by this host."""


class PluginConstraintError(PluginError):
    """Raised when host version or declared dependency constraints are violated."""


class PluginActivationError(PluginError):
    """Raised when loading or activating a plugin fails."""


class PluginCancelledError(PluginError):
    """Raised when a plugin installation or operation is cancelled by the caller."""


@dataclass(frozen=True)
class PluginManifest:
    """Validated metadata and contract declaration for a Layer A plugin."""

    id: str
    name: str
    version: str
    author: str
    tier: PluginTier
    category: str
    surface: PluginSurface
    description: str
    icon: str
    runtime: PluginRuntime
    entry: str
    min_host_version: str
    required_deps: dict[str, str] = field(default_factory=dict)
    optional_deps: dict[str, str] = field(default_factory=dict)
    capabilities: list[str] = field(default_factory=list)
    repo_url: str = ""
    builtin: bool = False
    i18n: dict[str, dict[str, str]] = field(default_factory=dict)
    download_url: str | None = None
    sha256: str | None = None
    size_bytes: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "required_deps", dict(self.required_deps))
        object.__setattr__(self, "optional_deps", dict(self.optional_deps))
        object.__setattr__(self, "capabilities", list(self.capabilities))
        object.__setattr__(
            self,
            "i18n",
            {str(lang): dict(entries) for lang, entries in self.i18n.items()},
        )
        object.__setattr__(self, "builtin", bool(self.builtin))
        object.__setattr__(self, "size_bytes", int(self.size_bytes))

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "author": self.author,
            "tier": self.tier,
            "category": self.category,
            "surface": self.surface,
            "description": self.description,
            "icon": self.icon,
            "runtime": self.runtime,
            "entry": self.entry,
            "min_host_version": self.min_host_version,
            "required_deps": dict(self.required_deps),
            "optional_deps": dict(self.optional_deps),
            "capabilities": list(self.capabilities),
            "repo_url": self.repo_url,
            "builtin": self.builtin,
            "i18n": {lang: dict(entries) for lang, entries in self.i18n.items()},
            "download_url": self.download_url,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PluginManifest:
        from ggu_vdod.core.plugins.manifest import parse_manifest

        return parse_manifest(data)


@dataclass
class InstalledPluginRecord:
    """Persistent state record for an installed, built-in, or sideloaded plugin."""

    id: str
    version: str
    enabled: bool = True
    builtin: bool = False
    sideloaded: bool = False
    install_path: str | None = None
    active_optional_deps: list[str] = field(default_factory=list)
    last_error: str | None = None
    installed_at: str = ""
    updated_at: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> InstalledPluginRecord:
        if not isinstance(data, dict):
            raise ValueError(
                f"InstalledPluginRecord data must be a dict, got {type(data).__name__}"
            )
        plugin_id = data.get("id")
        version = data.get("version")
        if not isinstance(plugin_id, str) or not plugin_id.strip():
            raise ValueError("InstalledPluginRecord 'id' must be a non-empty string")
        if not isinstance(version, str) or not version.strip():
            raise ValueError(
                f"InstalledPluginRecord 'version' for {plugin_id!r} must be a non-empty string"
            )

        raw_opt = data.get("active_optional_deps", [])
        if not isinstance(raw_opt, list):
            raise ValueError(
                f"InstalledPluginRecord 'active_optional_deps' for {plugin_id!r} must be a list"
            )

        install_path = data.get("install_path")
        if install_path is not None and not isinstance(install_path, str):
            raise ValueError(
                f"InstalledPluginRecord 'install_path' for {plugin_id!r} must be a string or null"
            )

        last_error = data.get("last_error")
        if last_error is not None and not isinstance(last_error, str):
            last_error = str(last_error)

        return cls(
            id=plugin_id,
            version=version,
            enabled=bool(data.get("enabled", True)),
            builtin=bool(data.get("builtin", False)),
            sideloaded=bool(data.get("sideloaded", False)),
            install_path=install_path,
            active_optional_deps=[str(item) for item in raw_opt],
            last_error=last_error,
            installed_at=str(data.get("installed_at", "")),
            updated_at=str(data.get("updated_at", "")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "version": self.version,
            "enabled": self.enabled,
            "builtin": self.builtin,
            "sideloaded": self.sideloaded,
            "install_path": self.install_path,
            "active_optional_deps": list(self.active_optional_deps),
            "last_error": self.last_error,
            "installed_at": self.installed_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class PluginInstallProgress:
    """Progress snapshot emitted while installing a Layer A plugin."""

    plugin_id: str
    stage: PluginInstallStage
    dep_progress: DepProgress | None = None
    downloaded_bytes: int = 0
    total_bytes: int = 0
    error: str | None = None


@dataclass(frozen=True)
class CommandEntry:
    """Command registered by an active plugin for Ctrl+K command palette integration."""

    id: str
    plugin_id: str
    title: str
    subtitle: str
    shortcut: str | None
    callback: Callable[[], Any]
