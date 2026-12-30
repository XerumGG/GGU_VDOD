"""Headless ameba_sdk contract: AmebaPlugin ABC and scoped PluginContext bridge."""

from __future__ import annotations

import threading
from abc import ABC, abstractmethod
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ggu_vdod.core.deps.manager import DependencyManager
from ggu_vdod.core.deps.models import DepProgress
from ggu_vdod.core.plugins.models import (
    CommandEntry,
    PluginConstraintError,
    PluginError,
    PluginManifest,
)


class _LinkedCancelEvent(threading.Event):
    """Read-only cancel event that reports set when any linked event is set."""

    def __init__(self, *events: threading.Event | None) -> None:
        super().__init__()
        self._events = tuple(ev for ev in events if ev is not None)

    def is_set(self) -> bool:
        return super().is_set() or any(ev.is_set() for ev in self._events)


class ScopedDepsClient:
    """Plugin-scoped facade over Layer B ``DependencyManager``."""

    def __init__(
        self,
        plugin_id: str,
        manifest: PluginManifest,
        dep_manager: DependencyManager,
        on_optional_acquired: Callable[[str], None],
        default_cancel_event: threading.Event | None = None,
    ) -> None:
        self._plugin_id = plugin_id
        self._manifest = manifest
        self._dep_manager = dep_manager
        self._on_optional_acquired = on_optional_acquired
        self._default_cancel_event = default_cancel_event

    def get_binary(self, dep_id: str, binary_name: str | None = None) -> Path | None:
        """Resolve an installed dependency binary path, or ``None`` if unavailable."""
        return self._dep_manager.get_binary(dep_id, binary_name=binary_name)

    def is_installed(self, dep_id: str, constraint: str = "*") -> bool:
        """Return True if *dep_id* is installed and satisfies *constraint*."""
        return self._dep_manager.is_installed(dep_id, constraint=constraint)

    def ensure_optional(
        self,
        dep_id: str,
        progress_cb: Callable[[DepProgress], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> Path:
        """Lazily acquire a declared optional dependency and track it for cleanup on uninstall."""
        if dep_id not in self._manifest.optional_deps:
            raise PluginConstraintError(
                f"Optional dependency '{dep_id}' is not declared in manifest "
                f"optional_deps for plugin '{self._plugin_id}'"
            )
        constraint = self._manifest.optional_deps[dep_id]
        if cancel_event is not None and self._default_cancel_event is not None:
            effective_cancel: threading.Event | None = _LinkedCancelEvent(
                self._default_cancel_event,
                cancel_event,
            )
        else:
            effective_cancel = (
                cancel_event if cancel_event is not None else self._default_cancel_event
            )
        acquired = self._dep_manager.acquire(
            self._plugin_id,
            {dep_id: constraint},
            progress_cb=progress_cb,
            cancel_event=effective_cancel,
        )
        self._on_optional_acquired(dep_id)
        return acquired[dep_id]


class ScopedCommandRegistry:
    """Plugin-scoped Ctrl+K command palette registration bridge."""

    def __init__(
        self,
        plugin_id: str,
        register_fn: Callable[[CommandEntry], None],
        unregister_fn: Callable[[str, str], bool],
        clear_fn: Callable[[str], None],
        cancel_event: threading.Event | None = None,
    ) -> None:
        self._plugin_id = plugin_id
        self._register_fn = register_fn
        self._unregister_fn = unregister_fn
        self._clear_fn = clear_fn
        self._cancel_event = cancel_event

    def register(
        self,
        cmd_id: str,
        title: str,
        callback: Callable[[], Any],
        subtitle: str = "",
        shortcut: str | None = None,
    ) -> CommandEntry:
        """Register a command scoped to this plugin."""
        if self._cancel_event is not None and self._cancel_event.is_set():
            raise PluginError(
                f"Cannot register command '{cmd_id}' on deactivated plugin '{self._plugin_id}'"
            )
        if not isinstance(cmd_id, str) or not cmd_id.strip():
            raise ValueError("Command 'cmd_id' must be a non-empty string")
        if not isinstance(title, str) or not title.strip():
            raise ValueError("Command 'title' must be a non-empty string")
        if not callable(callback):
            raise TypeError("Command 'callback' must be callable")
        entry = CommandEntry(
            id=cmd_id.strip(),
            plugin_id=self._plugin_id,
            title=title.strip(),
            subtitle=str(subtitle or ""),
            shortcut=shortcut,
            callback=callback,
        )
        self._register_fn(entry)
        return entry

    def unregister(self, cmd_id: str) -> bool:
        """Unregister a single command belonging to this plugin."""
        return self._unregister_fn(self._plugin_id, cmd_id)

    def clear(self) -> None:
        """Unregister all commands belonging to this plugin."""
        self._clear_fn(self._plugin_id)


class ScopedTranslator:
    """Plugin-scoped translator with ``user_locale -> base_locale -> en -> default`` fallback."""

    def __init__(
        self,
        i18n_table: dict[str, dict[str, str]],
        locale_getter: Callable[[], str],
    ) -> None:
        # Normalize locale keys to lowercase for resilient lookups (e.g., "ar-SA", "ar_SA").
        self._tables: dict[str, dict[str, str]] = {
            lang.strip().lower().replace("_", "-"): dict(entries)
            for lang, entries in i18n_table.items()
            if isinstance(lang, str) and lang.strip()
        }
        self._locale_getter = locale_getter

    def t(self, key: str, default: str = "") -> str:
        """Translate *key* using ``user_locale -> base_lang -> 'en' -> default``."""
        try:
            raw_locale = self._locale_getter()
        except Exception:
            raw_locale = "en"

        norm_locale = str(raw_locale or "en").strip().lower().replace("_", "-")
        candidates: list[str] = []
        if norm_locale:
            candidates.append(norm_locale)
            if "-" in norm_locale:
                base = norm_locale.split("-", 1)[0]
                if base and base not in candidates:
                    candidates.append(base)
        if "en" not in candidates:
            candidates.append("en")

        for locale in candidates:
            table = self._tables.get(locale)
            if table is not None and key in table:
                return table[key]
        return default


class PluginContext:
    """Scoped runtime context injected into a plugin on activation."""

    def __init__(
        self,
        plugin_id: str,
        data_dir: Path,
        deps: ScopedDepsClient,
        commands: ScopedCommandRegistry,
        i18n: ScopedTranslator,
        cancel_event: threading.Event | None = None,
    ) -> None:
        self.plugin_id = plugin_id
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.deps = deps
        self.commands = commands
        self.i18n = i18n
        self.cancel_event = cancel_event if cancel_event is not None else threading.Event()
        self._cleanup_lock = threading.Lock()
        self._cleanup_hooks: list[Callable[[], None]] = []
        self._cleaned_up = False

    def on_cleanup(self, fn: Callable[[], None]) -> None:
        """Register a teardown hook guaranteed to run when the plugin deactivates."""
        if not callable(fn):
            raise TypeError("Cleanup hook must be callable")
        run_now = False
        with self._cleanup_lock:
            if self._cleaned_up:
                run_now = True
            else:
                self._cleanup_hooks.append(fn)
        if run_now:
            try:
                fn()
            except Exception:
                pass

    def run_cleanup(self) -> list[Exception]:
        """Execute all registered cleanup hooks in LIFO order, isolating failures."""
        with self._cleanup_lock:
            self._cleaned_up = True
            hooks = list(reversed(self._cleanup_hooks))
            self._cleanup_hooks.clear()
        errors: list[Exception] = []
        for hook in hooks:
            try:
                hook()
            except Exception as exc:
                errors.append(exc)
        return errors


class AmebaPlugin(ABC):
    """Base contract implemented by all Layer A Python SDK plugins (zero PySide6 imports)."""

    @abstractmethod
    def on_activate(self, ctx: PluginContext) -> None:
        """Initialize plugin state, register commands, and prepare resources."""

    def create_widget(self, ctx: PluginContext) -> Any:
        """Lazily create a UI widget for ``workspace_tab`` plugins (returns ``None`` otherwise)."""
        return None

    @abstractmethod
    def on_deactivate(self) -> None:
        """Stop plugin activity and release transient resources on disable or shutdown."""

    def on_uninstall(self) -> None:
        """Optional hook called once when the plugin is being permanently removed."""
        return None
