"""Headless Layer A PluginHost: install, sideload, hot-toggle, crash containment, and removal."""

from __future__ import annotations

import dataclasses
import errno
import hashlib
import importlib
import importlib.machinery
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import threading
import types
import uuid
import zipfile
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

import httpx

from ggu_vdod.core.deps.manager import DependencyManager
from ggu_vdod.core.deps.models import DepCancelledError, DepProgress
from ggu_vdod.core.deps.versioning import compare_versions
from ggu_vdod.core.plugins.catalog import PluginCatalog
from ggu_vdod.core.plugins.manifest import (
    load_manifest_file,
    validate_entry,
    validate_manifest,
    validate_plugin_id,
)
from ggu_vdod.core.plugins.models import (
    CommandEntry,
    InstalledPluginRecord,
    PluginActivationError,
    PluginCancelledError,
    PluginChecksumError,
    PluginConstraintError,
    PluginError,
    PluginInstallProgress,
    PluginManifest,
    PluginManifestError,
    PluginNotFoundError,
    PluginRuntimeUnsupportedError,
)
from ggu_vdod.core.plugins.sdk import (
    AmebaPlugin,
    PluginContext,
    ScopedCommandRegistry,
    ScopedDepsClient,
    ScopedTranslator,
)
from ggu_vdod.core.plugins.state import PluginStateStore
from ggu_vdod.core.version import PACKAGE_VERSION

_DEFAULT_CHUNK_SIZE = 65536
_STAGING_DIRNAME = ".staging"
_MANIFEST_FILENAME = "plugin.json"

PluginEventListener = Callable[[str, str, dict[str, Any]], None]


def resolve_default_bundled_plugins_dir() -> Path:
    """Resolve ``<repo_root>/plugins`` in dev mode or ``<_MEIPASS>/plugins`` in frozen builds."""
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidate = Path(meipass) / "plugins"
            if candidate.is_dir():
                return candidate
        return Path(sys.executable).resolve().parent / "plugins"
    # Source mode: src/ggu_vdod/core/plugins/host.py -> parents[4] is repository root
    return Path(__file__).resolve().parents[4] / "plugins"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_rmtree(path: Path) -> bool:
    if not path.exists() and not path.is_symlink():
        return True
    try:
        shutil.rmtree(path)
        return True
    except OSError:
        return False


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            json.dump(payload, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _validate_archive_member_path(
    raw_path: str,
    dest_root: Path,
    *,
    allow_dir: bool = False,
) -> Path:
    if not isinstance(raw_path, str) or not raw_path or "\x00" in raw_path:
        raise PluginError(f"Unsafe plugin archive member path: {raw_path!r}")
    if raw_path.startswith(("/", "\\")):
        raise PluginError(f"Absolute plugin archive member path rejected: {raw_path!r}")

    win = PureWindowsPath(raw_path)
    if win.drive or win.root or win.is_absolute():
        raise PluginError(f"Drive or absolute plugin archive path rejected: {raw_path!r}")

    if PurePosixPath(raw_path).is_absolute():
        raise PluginError(f"Absolute plugin archive member path rejected: {raw_path!r}")

    normalized_parts: list[str] = []
    for part in raw_path.replace("\\", "/").split("/"):
        if part in ("", "."):
            continue
        if part == ".." or ":" in part:
            raise PluginError(f"Path traversal rejected in plugin archive: {raw_path!r}")
        normalized_parts.append(part)

    resolved_root = dest_root.resolve()
    if not normalized_parts:
        if allow_dir:
            return resolved_root
        raise PluginError(f"Empty plugin archive file path: {raw_path!r}")

    candidate = (resolved_root / PurePosixPath(*normalized_parts)).resolve()
    if not candidate.is_relative_to(resolved_root):
        raise PluginError(f"Plugin archive path escapes destination root: {raw_path!r}")
    if not allow_dir and candidate == resolved_root:
        raise PluginError(f"Plugin archive file path resolves to root: {raw_path!r}")

    current = resolved_root
    for part in normalized_parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise PluginError(f"Symlink component rejected in plugin archive: {raw_path!r}")
    if candidate.is_symlink():
        raise PluginError(f"Symlink target rejected in plugin archive: {raw_path!r}")

    return candidate


def _parse_content_length(header_value: str | None, fallback: int) -> int:
    if header_value:
        try:
            parsed = int(header_value.strip())
            if parsed > 0:
                return parsed
        except ValueError:
            pass
    return max(0, int(fallback or 0))


class PluginHost:
    """Headless Layer A plugin lifecycle manager (zero PySide6 imports)."""

    def __init__(
        self,
        plugins_dir: Path | str,
        plugin_data_dir: Path | str,
        state_store: PluginStateStore,
        catalog: PluginCatalog,
        dep_manager: DependencyManager,
        host_version: str = PACKAGE_VERSION,
        locale_getter: Callable[[], str] | None = None,
        http_client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
        chunk_size: int = _DEFAULT_CHUNK_SIZE,
        bundled_plugins_dir: Path | str | None = None,
    ) -> None:
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        self._plugins_dir = Path(plugins_dir)
        self._plugin_data_dir = Path(plugin_data_dir)
        self._staging_dir = self._plugins_dir / _STAGING_DIRNAME
        self._bundled_plugins_dir: Path | None = (
            Path(bundled_plugins_dir).resolve() if bundled_plugins_dir is not None else None
        )
        self._state = state_store
        self._catalog = catalog
        self._deps = dep_manager
        self._host_version = host_version
        self._locale_getter = locale_getter if locale_getter is not None else (lambda: "en")
        self._external_http_client = http_client
        self._transport = transport
        self._owned_http_client: httpx.Client | None = None
        self._client_lock = threading.Lock()
        self._chunk_size = chunk_size

        self._lock = threading.RLock()
        self._plugin_locks: dict[str, threading.RLock] = {}
        self._builtins: dict[str, tuple[PluginManifest, Callable[[], AmebaPlugin]]] = {}
        self._local_bundled_plugins: dict[str, tuple[PluginManifest, Path]] = {}
        self._loaded_manifests: dict[str, PluginManifest] = {}
        self._active_instances: dict[str, AmebaPlugin] = {}
        self._active_contexts: dict[str, PluginContext] = {}
        self._widget_cache: dict[str, Any] = {}
        self._loaded_namespaces: dict[str, str] = {}
        self._load_generation: int = 0
        self._commands: dict[tuple[str, str], CommandEntry] = {}
        self._listeners: list[PluginEventListener] = []

        if self._bundled_plugins_dir is not None:
            self.discover_bundled_plugins()

    def __enter__(self) -> PluginHost:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def close(self) -> None:
        """Close the internally owned HTTP client if one was created."""
        with self._client_lock:
            client = self._owned_http_client
            self._owned_http_client = None
        if client is not None:
            client.close()

    def _get_http_client(self) -> httpx.Client:
        if self._external_http_client is not None:
            return self._external_http_client
        with self._client_lock:
            if self._owned_http_client is None:
                self._owned_http_client = httpx.Client(
                    transport=self._transport,
                    follow_redirects=True,
                )
            return self._owned_http_client

    def _get_plugin_lock(self, plugin_id: str) -> threading.RLock:
        with self._lock:
            lock = self._plugin_locks.get(plugin_id)
            if lock is None:
                lock = threading.RLock()
                self._plugin_locks[plugin_id] = lock
            return lock

    # ------------------------------------------------------------------
    # Observer helpers
    # ------------------------------------------------------------------

    def subscribe(self, listener: PluginEventListener) -> None:
        """Register an event listener called as ``listener(event, plugin_id, details)``."""
        if not callable(listener):
            raise TypeError("Event listener must be callable")
        with self._lock:
            if listener not in self._listeners:
                self._listeners.append(listener)

    def unsubscribe(self, listener: PluginEventListener) -> None:
        """Remove a previously registered event listener."""
        with self._lock:
            self._listeners = [cb for cb in self._listeners if cb is not listener]

    def _emit(
        self,
        event: str,
        plugin_id: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        with self._lock:
            listeners = list(self._listeners)
        payload = dict(details or {})
        for listener in listeners:
            try:
                listener(event, plugin_id, payload)
            except Exception:
                continue

    @staticmethod
    def _emit_progress(
        progress_cb: Callable[[PluginInstallProgress], None] | None,
        progress: PluginInstallProgress,
    ) -> None:
        if progress_cb is None:
            return
        try:
            progress_cb(progress)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Internal command & context helpers
    # ------------------------------------------------------------------

    def _register_command(self, entry: CommandEntry) -> None:
        with self._lock:
            self._commands[(entry.plugin_id, entry.id)] = entry
        self._emit("commands_changed", entry.plugin_id, {"command_id": entry.id})

    def _unregister_command(self, plugin_id: str, cmd_id: str) -> bool:
        with self._lock:
            removed = self._commands.pop((plugin_id, cmd_id), None) is not None
        if removed:
            self._emit("commands_changed", plugin_id, {"command_id": cmd_id})
        return removed

    def _clear_plugin_commands(self, plugin_id: str) -> None:
        with self._lock:
            keys = [key for key in self._commands if key[0] == plugin_id]
            for key in keys:
                del self._commands[key]
        if keys:
            self._emit("commands_changed", plugin_id, {"cleared": len(keys)})

    def _record_optional_dep_acquired(self, plugin_id: str, dep_id: str) -> None:
        def _mutate(records: dict[str, InstalledPluginRecord]) -> None:
            rec = records.get(plugin_id)
            if rec is None:
                return
            if dep_id not in rec.active_optional_deps:
                rec.active_optional_deps.append(dep_id)
                rec.updated_at = _utc_now_iso()

        self._state.mutate(_mutate)

    def _plugin_data_path(self, plugin_id: str) -> Path:
        validate_plugin_id(plugin_id)
        root = self._plugin_data_dir.resolve()
        candidate = (root / plugin_id).resolve()
        if not candidate.is_relative_to(root) or candidate == root:
            raise PluginError(f"Unsafe plugin data directory for '{plugin_id}'")
        return candidate

    def _plugin_install_path(self, plugin_id: str) -> Path:
        validate_plugin_id(plugin_id)
        root = self._plugins_dir.resolve()
        candidate = (root / plugin_id).resolve()
        if not candidate.is_relative_to(root) or candidate == root:
            raise PluginError(f"Unsafe plugin install directory for '{plugin_id}'")
        return candidate

    def _build_context(self, manifest: PluginManifest) -> PluginContext:
        cancel_event = threading.Event()
        data_dir = self._plugin_data_path(manifest.id)
        scoped_deps = ScopedDepsClient(
            plugin_id=manifest.id,
            manifest=manifest,
            dep_manager=self._deps,
            on_optional_acquired=lambda dep_id: self._record_optional_dep_acquired(
                manifest.id, dep_id
            ),
            default_cancel_event=cancel_event,
        )
        scoped_commands = ScopedCommandRegistry(
            plugin_id=manifest.id,
            register_fn=self._register_command,
            unregister_fn=self._unregister_command,
            clear_fn=self._clear_plugin_commands,
            cancel_event=cancel_event,
        )
        scoped_i18n = ScopedTranslator(
            i18n_table=manifest.i18n,
            locale_getter=self._locale_getter,
        )
        return PluginContext(
            plugin_id=manifest.id,
            data_dir=data_dir,
            deps=scoped_deps,
            commands=scoped_commands,
            i18n=scoped_i18n,
            cancel_event=cancel_event,
        )

    def _ensure_tab_order_contains(self, plugin_id: str, manifest: PluginManifest) -> None:
        if manifest.surface != "workspace_tab":
            return
        current = self._state.get_tab_order()
        if plugin_id not in current:
            current.append(plugin_id)
            self._state.set_tab_order(current)

    # ------------------------------------------------------------------
    # Dynamic isolated module loader
    # ------------------------------------------------------------------

    def _purge_plugin_modules(self, plugin_id: str) -> None:
        with self._lock:
            ns_name = self._loaded_namespaces.pop(plugin_id, None)
        if not ns_name:
            return
        prefix = f"{ns_name}."
        for mod_name in list(sys.modules):
            if mod_name == ns_name or mod_name.startswith(prefix):
                sys.modules.pop(mod_name, None)

    def _instantiate_from_disk(
        self,
        manifest: PluginManifest,
        install_dir: Path,
    ) -> AmebaPlugin:
        module_path, symbol_name = validate_entry(manifest.entry)
        resolved_dir = install_dir.resolve()
        if not resolved_dir.is_dir():
            raise PluginActivationError(
                f"Plugin directory for '{manifest.id}' does not exist: {resolved_dir}"
            )

        self._purge_plugin_modules(manifest.id)
        with self._lock:
            self._load_generation += 1
            gen = self._load_generation
        safe_id = re.sub(r"[^a-zA-Z0-9_]", "_", manifest.id)
        ns_name = f"_ameba_plugin_{safe_id}_g{gen}"

        ns_spec = importlib.machinery.ModuleSpec(
            ns_name,
            loader=None,
            is_package=True,
        )
        ns_spec.submodule_search_locations = [str(resolved_dir)]
        ns_loader_cls = getattr(importlib.machinery, "NamespaceLoader", None)
        if ns_loader_cls is not None:
            ns_spec.loader = ns_loader_cls(
                ns_name,
                [str(resolved_dir)],
                lambda _name, _path, _spec=ns_spec: _spec,
            )
        ns_pkg = types.ModuleType(ns_name)
        ns_pkg.__spec__ = ns_spec
        ns_pkg.__path__ = list(ns_spec.submodule_search_locations)
        ns_pkg.__package__ = ns_name
        init_py = resolved_dir / "__init__.py"
        if init_py.is_file():
            ns_pkg.__file__ = str(init_py)
        sys.modules[ns_name] = ns_pkg

        with self._lock:
            self._loaded_namespaces[manifest.id] = ns_name

        try:
            importlib.invalidate_caches()
            full_module_name = f"{ns_name}.{module_path}"
            module = importlib.import_module(full_module_name)
            symbol = getattr(module, symbol_name)
            if not callable(symbol):
                raise PluginActivationError(
                    f"Entry symbol '{manifest.entry}' for plugin '{manifest.id}' is not callable"
                )
            instance = symbol()
            if not callable(getattr(instance, "on_activate", None)) or not callable(
                getattr(instance, "on_deactivate", None)
            ):
                raise PluginActivationError(
                    f"Entry '{manifest.entry}' for plugin '{manifest.id}' did not return "
                    "an AmebaPlugin-compatible instance"
                )
            return instance
        except Exception:
            self._purge_plugin_modules(manifest.id)
            raise

    # ------------------------------------------------------------------
    # Archive download & safe extraction
    # ------------------------------------------------------------------

    def _download_archive(
        self,
        manifest: PluginManifest,
        part_path: Path,
        progress_cb: Callable[[PluginInstallProgress], None] | None,
        cancel_event: threading.Event | None,
    ) -> tuple[str, int]:
        if not manifest.download_url:
            raise PluginError(f"Plugin '{manifest.id}' has no download_url configured")

        expected_sha = (manifest.sha256 or "").strip().lower()
        if not expected_sha:
            raise PluginChecksumError(
                f"Plugin '{manifest.id}' cannot be downloaded without a SHA-256 checksum",
                plugin_id=manifest.id,
                expected="",
                actual="",
            )

        self._staging_dir.mkdir(parents=True, exist_ok=True)
        part_path.unlink(missing_ok=True)

        client = self._get_http_client()
        hasher = hashlib.sha256()
        downloaded = 0
        total = max(0, int(manifest.size_bytes or 0))

        if cancel_event is not None and cancel_event.is_set():
            raise PluginCancelledError(f"Installation of plugin '{manifest.id}' cancelled")

        try:
            with client.stream("GET", manifest.download_url) as response:
                if response.status_code < 200 or response.status_code >= 300:
                    raise PluginError(
                        f"Failed to download plugin '{manifest.id}': HTTP {response.status_code}"
                    )
                total = _parse_content_length(
                    response.headers.get("Content-Length"),
                    manifest.size_bytes,
                )
                with open(part_path, "wb") as out:
                    for chunk in response.iter_bytes(chunk_size=self._chunk_size):
                        if cancel_event is not None and cancel_event.is_set():
                            raise PluginCancelledError(
                                f"Installation of plugin '{manifest.id}' cancelled"
                            )
                        if not chunk:
                            continue
                        out.write(chunk)
                        hasher.update(chunk)
                        downloaded += len(chunk)
                        self._emit_progress(
                            progress_cb,
                            PluginInstallProgress(
                                plugin_id=manifest.id,
                                stage="downloading_plugin",
                                downloaded_bytes=downloaded,
                                total_bytes=total,
                            ),
                        )
        except (PluginCancelledError, PluginError):
            part_path.unlink(missing_ok=True)
            raise
        except httpx.HTTPError as exc:
            part_path.unlink(missing_ok=True)
            raise PluginError(f"Failed to download plugin '{manifest.id}': {exc}") from exc
        except OSError as exc:
            part_path.unlink(missing_ok=True)
            raise PluginError(f"I/O error downloading plugin '{manifest.id}': {exc}") from exc

        if cancel_event is not None and cancel_event.is_set():
            part_path.unlink(missing_ok=True)
            raise PluginCancelledError(f"Installation of plugin '{manifest.id}' cancelled")

        self._emit_progress(
            progress_cb,
            PluginInstallProgress(
                plugin_id=manifest.id,
                stage="verifying_plugin",
                downloaded_bytes=downloaded,
                total_bytes=total or downloaded,
            ),
        )

        actual_sha = hasher.hexdigest().lower()
        if actual_sha != expected_sha:
            part_path.unlink(missing_ok=True)
            raise PluginChecksumError(
                f"SHA-256 mismatch for plugin '{manifest.id}' {manifest.version}: "
                f"expected {expected_sha}, got {actual_sha}",
                plugin_id=manifest.id,
                expected=expected_sha,
                actual=actual_sha,
            )

        return actual_sha, downloaded

    def _extract_plugin_zip(self, part_path: Path, extract_dir: Path) -> None:
        extract_dir.mkdir(parents=True, exist_ok=True)
        try:
            with zipfile.ZipFile(part_path, "r") as zf:
                infos = zf.infolist()
                validated: list[tuple[zipfile.ZipInfo, Path, int]] = []
                for info in infos:
                    mode = (info.external_attr >> 16) & 0o170000
                    if mode == stat.S_IFLNK:
                        raise PluginError(
                            f"Symlink member rejected in plugin zip: {info.filename!r}"
                        )
                    if mode in (stat.S_IFBLK, stat.S_IFCHR, stat.S_IFIFO, stat.S_IFSOCK):
                        raise PluginError(
                            f"Special file member rejected in plugin zip: {info.filename!r}"
                        )
                    is_dir = info.is_dir() or mode == stat.S_IFDIR
                    target = _validate_archive_member_path(
                        info.filename,
                        extract_dir,
                        allow_dir=is_dir,
                    )
                    validated.append((info, target, mode))

                resolved_root = extract_dir.resolve()
                for info, target, mode in validated:
                    if info.is_dir() or mode == stat.S_IFDIR:
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    if target == resolved_root:
                        raise PluginError(
                            f"Invalid file target in plugin zip: {info.filename!r}"
                        )
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info, "r") as src, open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst, length=self._chunk_size)
                    if os.name != "nt" and (mode & 0o111):
                        os.chmod(target, (mode & 0o777) | 0o111)
        except PluginError:
            raise
        except (zipfile.BadZipFile, OSError, ValueError, RuntimeError) as exc:
            raise PluginError(f"Failed to extract plugin archive: {exc}") from exc

    @staticmethod
    def _resolve_extracted_root(extract_dir: Path) -> Path:
        if (extract_dir / _MANIFEST_FILENAME).is_file():
            return extract_dir
        entries = list(extract_dir.iterdir())
        if len(entries) == 1 and entries[0].is_dir() and not entries[0].is_symlink():
            if (entries[0] / _MANIFEST_FILENAME).is_file():
                return entries[0]
        return extract_dir

    @staticmethod
    def _move_dir(source_dir: Path, dest_dir: Path) -> None:
        try:
            os.rename(source_dir, dest_dir)
        except OSError as exc:
            if exc.errno == errno.EXDEV:
                shutil.move(str(source_dir), str(dest_dir))
            else:
                raise

    def _swap_into_place(self, source_dir: Path, dest_dir: Path) -> None:
        dest_dir.parent.mkdir(parents=True, exist_ok=True)
        backup_dir: Path | None = None
        if dest_dir.exists():
            backup_dir = self._staging_dir / f".backup-{dest_dir.name}-{uuid.uuid4().hex}"
            self._staging_dir.mkdir(parents=True, exist_ok=True)
            try:
                self._move_dir(dest_dir, backup_dir)
            except OSError as exc:
                _safe_rmtree(backup_dir)
                raise PluginError(
                    f"Failed to prepare existing plugin directory '{dest_dir}' for update: {exc}"
                ) from exc
        try:
            self._move_dir(source_dir, dest_dir)
        except OSError as exc:
            if backup_dir is not None and backup_dir.exists():
                try:
                    self._move_dir(backup_dir, dest_dir)
                except OSError:
                    pass
            raise PluginError(
                f"Failed to move extracted plugin into '{dest_dir}': {exc}"
            ) from exc
        else:
            if backup_dir is not None:
                _safe_rmtree(backup_dir)

    def _validate_host_compatibility(self, manifest: PluginManifest) -> None:
        if manifest.runtime != "python_sdk":
            raise PluginRuntimeUnsupportedError(
                f"Plugin '{manifest.id}' targets unsupported runtime '{manifest.runtime}'; "
                "only 'python_sdk' is supported"
            )
        if compare_versions(self._host_version, manifest.min_host_version) < 0:
            raise PluginConstraintError(
                f"Plugin '{manifest.id}' requires host version >= {manifest.min_host_version}, "
                f"but current host version is {self._host_version}"
            )

    # ------------------------------------------------------------------
    # Local bundled plugins/ folder discovery
    # ------------------------------------------------------------------

    def discover_bundled_plugins(
        self,
        *,
        auto_enable_builtins: bool = True,
    ) -> dict[str, PluginManifest]:
        """Scan ``bundled_plugins_dir`` for ``<plugin_id>/plugin.json`` folders.

        - Built-in plugins (``builtin: true``) are auto-registered and activated
          according to persisted state (enabled by default on fresh install).
        - Non-builtin plugins (``builtin: false``) are surfaced in Explore and
          installed directly from their local folder with zero zip download.
        """
        root = self._bundled_plugins_dir
        if root is None or not root.is_dir():
            return {}

        discovered: dict[str, tuple[PluginManifest, Path]] = {}
        try:
            entries = sorted(root.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return {}

        resolved_root = root.resolve()
        for entry in entries:
            if entry.name.startswith(".") or not entry.is_dir() or entry.is_symlink():
                continue
            try:
                resolved_entry = entry.resolve()
                if not resolved_entry.is_relative_to(resolved_root):
                    continue
            except OSError:
                continue
            manifest_path = resolved_entry / _MANIFEST_FILENAME
            if not manifest_path.is_file():
                continue
            try:
                manifest = load_manifest_file(manifest_path)
            except PluginManifestError:
                continue
            discovered[manifest.id] = (manifest, resolved_entry)

        with self._lock:
            self._local_bundled_plugins = dict(discovered)

        for plugin_id, (manifest, plugin_dir) in discovered.items():
            if not manifest.builtin:
                continue
            with self._lock:
                already_registered = plugin_id in self._builtins
            if already_registered:
                continue
            try:
                self._validate_host_compatibility(manifest)
            except PluginError:
                continue

            def _make_factory(
                m: PluginManifest = manifest,
                d: Path = plugin_dir,
            ) -> AmebaPlugin:
                return self._instantiate_from_disk(m, d)

            self.register_builtin(
                manifest,
                _make_factory,
                auto_enable=auto_enable_builtins,
            )

        return {pid: m for pid, (m, _) in discovered.items()}

    # ------------------------------------------------------------------
    # Public lifecycle API
    # ------------------------------------------------------------------

    def register_builtin(
        self,
        manifest: PluginManifest,
        factory: Callable[[], AmebaPlugin],
        *,
        auto_enable: bool = True,
    ) -> InstalledPluginRecord:
        """Register an official built-in plugin pack as installed without zip download."""
        if not callable(factory):
            raise TypeError("Built-in plugin factory must be callable")
        validated = validate_manifest(manifest)
        builtin_manifest = dataclasses.replace(validated, builtin=True)
        self._validate_host_compatibility(builtin_manifest)

        with self._get_plugin_lock(builtin_manifest.id):
            with self._lock:
                self._builtins[builtin_manifest.id] = (builtin_manifest, factory)
                self._loaded_manifests[builtin_manifest.id] = builtin_manifest

            now = _utc_now_iso()
            should_activate = False

            def _upsert_builtin(records: dict[str, InstalledPluginRecord]) -> InstalledPluginRecord:
                nonlocal should_activate
                existing = records.get(builtin_manifest.id)
                if existing is None:
                    rec = InstalledPluginRecord(
                        id=builtin_manifest.id,
                        version=builtin_manifest.version,
                        enabled=bool(auto_enable),
                        builtin=True,
                        sideloaded=False,
                        install_path=None,
                        active_optional_deps=[],
                        last_error=None,
                        installed_at=now,
                        updated_at=now,
                    )
                    records[builtin_manifest.id] = rec
                    should_activate = bool(auto_enable)
                    return rec

                existing.version = builtin_manifest.version
                existing.builtin = True
                existing.sideloaded = False
                existing.install_path = None
                existing.updated_at = now
                should_activate = existing.enabled
                return existing

            record = self._state.mutate(_upsert_builtin)
            self._ensure_tab_order_contains(builtin_manifest.id, builtin_manifest)

            if should_activate:
                self.activate(builtin_manifest.id)
                refreshed = self._state.get(builtin_manifest.id)
                if refreshed is not None:
                    record = refreshed
            return record

    def install(
        self,
        plugin_id: str,
        progress_cb: Callable[[PluginInstallProgress], None] | None = None,
        cancel_event: threading.Event | None = None,
        auto_enable: bool = True,
    ) -> InstalledPluginRecord:
        """Install (or update/reinstall) a Layer A plugin from catalog and acquire its B-deps."""
        with self._get_plugin_lock(plugin_id):
            return self._install_locked(
                plugin_id,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
                auto_enable=auto_enable,
            )

    def _install_locked(
        self,
        plugin_id: str,
        *,
        progress_cb: Callable[[PluginInstallProgress], None] | None,
        cancel_event: threading.Event | None,
        auto_enable: bool,
    ) -> InstalledPluginRecord:
        self._emit_progress(
            progress_cb,
            PluginInstallProgress(plugin_id=plugin_id, stage="resolving"),
        )

        if cancel_event is not None and cancel_event.is_set():
            self._emit_progress(
                progress_cb,
                PluginInstallProgress(
                    plugin_id=plugin_id,
                    stage="cancelled",
                    error=f"Installation of plugin '{plugin_id}' cancelled",
                ),
            )
            raise PluginCancelledError(f"Installation of plugin '{plugin_id}' cancelled")

        with self._lock:
            builtin_entry = self._builtins.get(plugin_id)
            local_bundled_entry = self._local_bundled_plugins.get(plugin_id)

        if builtin_entry is not None:
            builtin_manifest = builtin_entry[0]
            try:
                builtin_manifest = validate_manifest(builtin_manifest)
                self._validate_host_compatibility(builtin_manifest)
            except Exception as exc:
                self._emit_progress(
                    progress_cb,
                    PluginInstallProgress(plugin_id=plugin_id, stage="failed", error=str(exc)),
                )
                raise
            return self._install_builtin_deps(
                builtin_manifest,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
                auto_enable=auto_enable,
            )

        if local_bundled_entry is not None:
            local_manifest, local_source_dir = local_bundled_entry
            return self._install_local_bundled(
                local_manifest,
                local_source_dir,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
                auto_enable=auto_enable,
            )

        manifest = self._catalog.get(plugin_id)
        if manifest is None:
            err_msg = f"Plugin '{plugin_id}' not found in catalog"
            self._emit_progress(
                progress_cb,
                PluginInstallProgress(plugin_id=plugin_id, stage="failed", error=err_msg),
            )
            raise PluginNotFoundError(err_msg)

        try:
            manifest = validate_manifest(manifest)
            self._validate_host_compatibility(manifest)
            if manifest.builtin:
                raise PluginError(
                    f"Built-in plugin '{plugin_id}' is not registered on this host"
                )
        except Exception as exc:
            self._emit_progress(
                progress_cb,
                PluginInstallProgress(plugin_id=plugin_id, stage="failed", error=str(exc)),
            )
            raise

        existing_record = self._state.get(plugin_id)
        was_installed = existing_record is not None
        prev_manifest = self.get_manifest(plugin_id) if was_installed else None
        prev_held_deps = {
            rec.id for rec in self._deps.list_installed() if plugin_id in rec.dependents
        }

        uid = uuid.uuid4().hex
        part_path = self._staging_dir / f"{plugin_id}-{manifest.version}-{uid}.part"
        extract_dir = self._staging_dir / f"{plugin_id}-{manifest.version}.extract.{uid}"

        def _rollback_newly_acquired_deps() -> None:
            newly_added = [
                rec.id
                for rec in self._deps.list_installed()
                if plugin_id in rec.dependents and rec.id not in prev_held_deps
            ]
            if newly_added:
                self._deps.release(plugin_id, dep_ids=newly_added, remove_orphans=True)

        try:
            self._download_archive(manifest, part_path, progress_cb, cancel_event)
            self._extract_plugin_zip(part_path, extract_dir)
            extracted_root = self._resolve_extracted_root(extract_dir)

            manifest_file = extracted_root / _MANIFEST_FILENAME
            if manifest_file.is_file():
                archive_manifest = load_manifest_file(manifest_file)
                if archive_manifest.id != manifest.id:
                    raise PluginManifestError(
                        f"Archive plugin.json id {archive_manifest.id!r} does not match "
                        f"catalog id {manifest.id!r}"
                    )
                if archive_manifest.builtin:
                    raise PluginManifestError(
                        f"Downloaded plugin archive '{manifest.id}' cannot declare builtin=true"
                    )
                self._validate_host_compatibility(archive_manifest)
                effective_manifest = dataclasses.replace(
                    archive_manifest,
                    builtin=False,
                    download_url=archive_manifest.download_url or manifest.download_url,
                    sha256=archive_manifest.sha256 or manifest.sha256,
                    size_bytes=archive_manifest.size_bytes or manifest.size_bytes,
                )
            else:
                effective_manifest = dataclasses.replace(manifest, builtin=False)
                _atomic_write_json(manifest_file, effective_manifest.to_dict())

            # Acquire required Layer B dependencies BEFORE modifying the installed plugin dir.
            if effective_manifest.required_deps:
                def _on_dep_progress(dp: DepProgress) -> None:
                    self._emit_progress(
                        progress_cb,
                        PluginInstallProgress(
                            plugin_id=plugin_id,
                            stage="downloading_deps",
                            dep_progress=dp,
                            downloaded_bytes=dp.downloaded_bytes,
                            total_bytes=dp.total_bytes,
                            error=dp.error,
                        ),
                    )

                self._emit_progress(
                    progress_cb,
                    PluginInstallProgress(plugin_id=plugin_id, stage="downloading_deps"),
                )
                try:
                    self._deps.acquire(
                        plugin_id,
                        effective_manifest.required_deps,
                        progress_cb=_on_dep_progress,
                        cancel_event=cancel_event,
                    )
                except DepCancelledError as exc:
                    raise PluginCancelledError(str(exc)) from exc

            if cancel_event is not None and cancel_event.is_set():
                raise PluginCancelledError(f"Installation of plugin '{plugin_id}' cancelled")

            # Deactivate existing running instance (if updating/reinstalling) without touching data_dir.
            if plugin_id in self._active_instances:
                self.deactivate(plugin_id)

            dest_dir = self._plugin_install_path(plugin_id)
            self._swap_into_place(extracted_root, dest_dir)

            now = _utc_now_iso()
            prev_optional = (
                list(existing_record.active_optional_deps)
                if existing_record is not None
                else []
            )
            kept_optional = [
                dep_id for dep_id in prev_optional if dep_id in effective_manifest.optional_deps
            ]

            record = InstalledPluginRecord(
                id=plugin_id,
                version=effective_manifest.version,
                enabled=False,
                builtin=False,
                sideloaded=False,
                install_path=str(dest_dir),
                active_optional_deps=kept_optional,
                last_error=None,
                installed_at=(
                    existing_record.installed_at
                    if existing_record is not None and existing_record.installed_at
                    else now
                ),
                updated_at=now,
            )
            self._state.upsert(record)
            with self._lock:
                self._loaded_manifests[plugin_id] = effective_manifest
            self._ensure_tab_order_contains(plugin_id, effective_manifest)

            # Release obsolete deps from a previous version if this was an update.
            if prev_manifest is not None:
                prev_deps = set(prev_manifest.required_deps) | set(prev_optional)
                current_deps = set(effective_manifest.required_deps) | set(kept_optional)
                obsolete = sorted(prev_deps - current_deps)
                if obsolete:
                    self._deps.release(plugin_id, dep_ids=obsolete, remove_orphans=True)

            if auto_enable:
                self._emit_progress(
                    progress_cb,
                    PluginInstallProgress(plugin_id=plugin_id, stage="activating"),
                )
                activated = self.activate(plugin_id)
                updated_rec = self._state.get(plugin_id)
                if updated_rec is not None:
                    record = updated_rec
                if activated:
                    self._emit_progress(
                        progress_cb,
                        PluginInstallProgress(plugin_id=plugin_id, stage="ready"),
                    )
                else:
                    self._emit_progress(
                        progress_cb,
                        PluginInstallProgress(
                            plugin_id=plugin_id,
                            stage="failed",
                            error=record.last_error,
                        ),
                    )
            else:
                self._emit_progress(
                    progress_cb,
                    PluginInstallProgress(plugin_id=plugin_id, stage="ready"),
                )

            self._emit("installed", plugin_id, {"version": record.version})
            return record

        except PluginCancelledError as exc:
            _rollback_newly_acquired_deps()
            self._emit_progress(
                progress_cb,
                PluginInstallProgress(
                    plugin_id=plugin_id,
                    stage="cancelled",
                    error=str(exc),
                ),
            )
            raise
        except Exception as exc:
            _rollback_newly_acquired_deps()
            self._emit_progress(
                progress_cb,
                PluginInstallProgress(
                    plugin_id=plugin_id,
                    stage="failed",
                    error=str(exc),
                ),
            )
            raise
        finally:
            part_path.unlink(missing_ok=True)
            _safe_rmtree(extract_dir)

    def _install_builtin_deps(
        self,
        manifest: PluginManifest,
        *,
        progress_cb: Callable[[PluginInstallProgress], None] | None,
        cancel_event: threading.Event | None,
        auto_enable: bool,
    ) -> InstalledPluginRecord:
        plugin_id = manifest.id
        prev_held_deps = {
            rec.id for rec in self._deps.list_installed() if plugin_id in rec.dependents
        }

        def _rollback_newly_acquired_deps() -> None:
            newly_added = [
                rec.id
                for rec in self._deps.list_installed()
                if plugin_id in rec.dependents and rec.id not in prev_held_deps
            ]
            if newly_added:
                self._deps.release(plugin_id, dep_ids=newly_added, remove_orphans=True)

        if manifest.required_deps:
            def _on_dep_progress(dp: DepProgress) -> None:
                self._emit_progress(
                    progress_cb,
                    PluginInstallProgress(
                        plugin_id=plugin_id,
                        stage="downloading_deps",
                        dep_progress=dp,
                        downloaded_bytes=dp.downloaded_bytes,
                        total_bytes=dp.total_bytes,
                        error=dp.error,
                    ),
                )

            self._emit_progress(
                progress_cb,
                PluginInstallProgress(plugin_id=plugin_id, stage="downloading_deps"),
            )
            try:
                self._deps.acquire(
                    plugin_id,
                    manifest.required_deps,
                    progress_cb=_on_dep_progress,
                    cancel_event=cancel_event,
                )
            except DepCancelledError as exc:
                _rollback_newly_acquired_deps()
                self._emit_progress(
                    progress_cb,
                    PluginInstallProgress(
                        plugin_id=plugin_id,
                        stage="cancelled",
                        error=str(exc),
                    ),
                )
                raise PluginCancelledError(str(exc)) from exc
            except Exception as exc:
                _rollback_newly_acquired_deps()
                self._emit_progress(
                    progress_cb,
                    PluginInstallProgress(
                        plugin_id=plugin_id,
                        stage="failed",
                        error=str(exc),
                    ),
                )
                raise

        if auto_enable:
            self._emit_progress(
                progress_cb,
                PluginInstallProgress(plugin_id=plugin_id, stage="activating"),
            )
            activated = self.activate(plugin_id)
            rec = self._state.get(plugin_id)
            assert rec is not None
            if activated:
                self._emit_progress(
                    progress_cb,
                    PluginInstallProgress(plugin_id=plugin_id, stage="ready"),
                )
            else:
                self._emit_progress(
                    progress_cb,
                    PluginInstallProgress(
                        plugin_id=plugin_id,
                        stage="failed",
                        error=rec.last_error,
                    ),
                )
            return rec

        rec = self._state.get(plugin_id)
        assert rec is not None
        self._emit_progress(
            progress_cb,
            PluginInstallProgress(plugin_id=plugin_id, stage="ready"),
        )
        return rec

    def _install_local_bundled(
        self,
        manifest: PluginManifest,
        source_dir: Path,
        *,
        progress_cb: Callable[[PluginInstallProgress], None] | None,
        cancel_event: threading.Event | None,
        auto_enable: bool,
    ) -> InstalledPluginRecord:
        """Install a non-builtin official plugin directly from ``bundled_plugins_dir`` (no zip HTTP)."""
        plugin_id = manifest.id
        try:
            manifest_file = source_dir / _MANIFEST_FILENAME
            if not source_dir.is_dir() or not manifest_file.is_file():
                raise PluginNotFoundError(
                    f"Local bundled plugin '{plugin_id}' folder is missing: {source_dir}"
                )
            fresh_manifest = load_manifest_file(manifest_file)
            if fresh_manifest.id != plugin_id:
                raise PluginManifestError(
                    f"Local plugin.json id {fresh_manifest.id!r} does not match '{plugin_id}'"
                )
            self._validate_host_compatibility(fresh_manifest)
            effective_manifest = dataclasses.replace(fresh_manifest, builtin=False)
        except Exception as exc:
            self._emit_progress(
                progress_cb,
                PluginInstallProgress(plugin_id=plugin_id, stage="failed", error=str(exc)),
            )
            raise

        existing_record = self._state.get(plugin_id)
        prev_manifest = self.get_manifest(plugin_id) if existing_record is not None else None
        prev_held_deps = {
            rec.id for rec in self._deps.list_installed() if plugin_id in rec.dependents
        }

        uid = uuid.uuid4().hex
        stage_copy_dir = self._staging_dir / f"{plugin_id}-{effective_manifest.version}.local.{uid}"

        def _rollback_newly_acquired_deps() -> None:
            newly_added = [
                rec.id
                for rec in self._deps.list_installed()
                if plugin_id in rec.dependents and rec.id not in prev_held_deps
            ]
            if newly_added:
                self._deps.release(plugin_id, dep_ids=newly_added, remove_orphans=True)

        try:
            if cancel_event is not None and cancel_event.is_set():
                raise PluginCancelledError(f"Installation of plugin '{plugin_id}' cancelled")

            # Acquire required Layer B dependencies only (zero external plugin zip download).
            if effective_manifest.required_deps:
                def _on_dep_progress(dp: DepProgress) -> None:
                    self._emit_progress(
                        progress_cb,
                        PluginInstallProgress(
                            plugin_id=plugin_id,
                            stage="downloading_deps",
                            dep_progress=dp,
                            downloaded_bytes=dp.downloaded_bytes,
                            total_bytes=dp.total_bytes,
                            error=dp.error,
                        ),
                    )

                self._emit_progress(
                    progress_cb,
                    PluginInstallProgress(plugin_id=plugin_id, stage="downloading_deps"),
                )
                try:
                    self._deps.acquire(
                        plugin_id,
                        effective_manifest.required_deps,
                        progress_cb=_on_dep_progress,
                        cancel_event=cancel_event,
                    )
                except DepCancelledError as exc:
                    raise PluginCancelledError(str(exc)) from exc

            if cancel_event is not None and cancel_event.is_set():
                raise PluginCancelledError(f"Installation of plugin '{plugin_id}' cancelled")

            self._staging_dir.mkdir(parents=True, exist_ok=True)
            shutil.copytree(
                source_dir,
                stage_copy_dir,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
                symlinks=False,
            )

            if plugin_id in self._active_instances:
                self.deactivate(plugin_id)

            dest_dir = self._plugin_install_path(plugin_id)
            self._swap_into_place(stage_copy_dir, dest_dir)

            now = _utc_now_iso()
            prev_optional = (
                list(existing_record.active_optional_deps)
                if existing_record is not None
                else []
            )
            kept_optional = [
                dep_id for dep_id in prev_optional if dep_id in effective_manifest.optional_deps
            ]

            record = InstalledPluginRecord(
                id=plugin_id,
                version=effective_manifest.version,
                enabled=False,
                builtin=False,
                sideloaded=False,
                install_path=str(dest_dir),
                active_optional_deps=kept_optional,
                last_error=None,
                installed_at=(
                    existing_record.installed_at
                    if existing_record is not None and existing_record.installed_at
                    else now
                ),
                updated_at=now,
            )
            self._state.upsert(record)
            with self._lock:
                self._loaded_manifests[plugin_id] = effective_manifest
            self._ensure_tab_order_contains(plugin_id, effective_manifest)

            if prev_manifest is not None:
                prev_deps = set(prev_manifest.required_deps) | set(prev_optional)
                current_deps = set(effective_manifest.required_deps) | set(kept_optional)
                obsolete = sorted(prev_deps - current_deps)
                if obsolete:
                    self._deps.release(plugin_id, dep_ids=obsolete, remove_orphans=True)

            if auto_enable:
                self._emit_progress(
                    progress_cb,
                    PluginInstallProgress(plugin_id=plugin_id, stage="activating"),
                )
                activated = self.activate(plugin_id)
                updated_rec = self._state.get(plugin_id)
                if updated_rec is not None:
                    record = updated_rec
                if activated:
                    self._emit_progress(
                        progress_cb,
                        PluginInstallProgress(plugin_id=plugin_id, stage="ready"),
                    )
                else:
                    self._emit_progress(
                        progress_cb,
                        PluginInstallProgress(
                            plugin_id=plugin_id,
                            stage="failed",
                            error=record.last_error,
                        ),
                    )
            else:
                self._emit_progress(
                    progress_cb,
                    PluginInstallProgress(plugin_id=plugin_id, stage="ready"),
                )

            self._emit("installed", plugin_id, {"version": record.version, "local_bundled": True})
            return record

        except PluginCancelledError as exc:
            _rollback_newly_acquired_deps()
            self._emit_progress(
                progress_cb,
                PluginInstallProgress(
                    plugin_id=plugin_id,
                    stage="cancelled",
                    error=str(exc),
                ),
            )
            raise
        except Exception as exc:
            _rollback_newly_acquired_deps()
            self._emit_progress(
                progress_cb,
                PluginInstallProgress(
                    plugin_id=plugin_id,
                    stage="failed",
                    error=str(exc),
                ),
            )
            raise
        finally:
            _safe_rmtree(stage_copy_dir)

    def sideload(
        self,
        folder_path: Path | str,
        auto_enable: bool = True,
    ) -> InstalledPluginRecord:
        """Developer Mode loader for a local unpacked plugin directory."""
        folder = Path(folder_path).resolve()
        if not folder.is_dir():
            raise PluginNotFoundError(f"Sideload folder does not exist: {folder}")

        manifest_path = folder / _MANIFEST_FILENAME
        if not manifest_path.is_file():
            raise PluginManifestError(
                f"Sideload folder '{folder}' is missing '{_MANIFEST_FILENAME}'"
            )

        manifest = load_manifest_file(manifest_path)
        self._validate_host_compatibility(manifest)
        manifest = dataclasses.replace(manifest, builtin=False)

        with self._get_plugin_lock(manifest.id):
            with self._lock:
                if manifest.id in self._builtins:
                    raise PluginError(
                        f"Cannot sideload over built-in plugin '{manifest.id}'"
                    )

            existing = self._state.get(manifest.id)
            if existing is not None and existing.builtin:
                raise PluginError(f"Cannot sideload over built-in plugin '{manifest.id}'")

            prev_manifest = self.get_manifest(manifest.id) if existing is not None else None
            prev_held_deps = {
                rec.id for rec in self._deps.list_installed() if manifest.id in rec.dependents
            }

            def _rollback_newly_acquired_deps() -> None:
                newly_added = [
                    rec.id
                    for rec in self._deps.list_installed()
                    if manifest.id in rec.dependents and rec.id not in prev_held_deps
                ]
                if newly_added:
                    self._deps.release(manifest.id, dep_ids=newly_added, remove_orphans=True)

            try:
                if manifest.required_deps:
                    self._deps.acquire(manifest.id, manifest.required_deps)

                if manifest.id in self._active_instances:
                    self.deactivate(manifest.id)

                now = _utc_now_iso()
                prev_optional = (
                    list(existing.active_optional_deps) if existing is not None else []
                )
                kept_optional = [
                    d for d in prev_optional if d in manifest.optional_deps
                ]
                record = InstalledPluginRecord(
                    id=manifest.id,
                    version=manifest.version,
                    enabled=False,
                    builtin=False,
                    sideloaded=True,
                    install_path=str(folder),
                    active_optional_deps=kept_optional,
                    last_error=None,
                    installed_at=(
                        existing.installed_at
                        if existing is not None and existing.installed_at
                        else now
                    ),
                    updated_at=now,
                )
                self._state.upsert(record)
                with self._lock:
                    self._loaded_manifests[manifest.id] = manifest
                self._ensure_tab_order_contains(manifest.id, manifest)

                if prev_manifest is not None:
                    prev_deps = set(prev_manifest.required_deps) | set(prev_optional)
                    current_deps = set(manifest.required_deps) | set(kept_optional)
                    obsolete = sorted(prev_deps - current_deps)
                    if obsolete:
                        self._deps.release(manifest.id, dep_ids=obsolete, remove_orphans=True)
            except Exception:
                _rollback_newly_acquired_deps()
                raise

            if auto_enable:
                self.activate(manifest.id)
                refreshed = self._state.get(manifest.id)
                if refreshed is not None:
                    record = refreshed

            self._emit(
                "sideloaded",
                manifest.id,
                {"path": str(folder), "version": record.version},
            )
            return record

    def activate(self, plugin_id: str) -> bool:
        """Load and activate an installed plugin with full crash containment."""
        with self._get_plugin_lock(plugin_id):
            record = self._state.get(plugin_id)
            if record is None:
                raise PluginNotFoundError(f"Plugin '{plugin_id}' is not installed")

            with self._lock:
                if plugin_id in self._active_instances:
                    if not record.enabled:
                        record.enabled = True
                        record.updated_at = _utc_now_iso()
                        self._state.upsert(record)
                    return True

            manifest = self.get_manifest(plugin_id)
            if manifest is None:
                error_msg = f"Manifest for installed plugin '{plugin_id}' could not be loaded"
                self._record_activation_failure(plugin_id, error_msg)
                return False

            self._validate_host_compatibility(manifest)

            ctx = self._build_context(manifest)
            try:
                with self._lock:
                    builtin_entry = self._builtins.get(plugin_id)

                if builtin_entry is not None:
                    _, factory = builtin_entry
                    instance = factory()
                else:
                    if not record.install_path:
                        raise PluginActivationError(
                            f"Installed plugin '{plugin_id}' has no install_path"
                        )
                    instance = self._instantiate_from_disk(manifest, Path(record.install_path))

                instance.on_activate(ctx)
            except Exception as exc:
                error_msg = f"{type(exc).__name__}: {exc}"
                ctx.cancel_event.set()
                ctx.run_cleanup()
                self._clear_plugin_commands(plugin_id)
                if plugin_id not in self._builtins:
                    self._purge_plugin_modules(plugin_id)
                self._record_activation_failure(plugin_id, error_msg)
                return False

            with self._lock:
                self._active_instances[plugin_id] = instance
                self._active_contexts[plugin_id] = ctx
                self._loaded_manifests[plugin_id] = manifest

            def _mark_enabled(records: dict[str, InstalledPluginRecord]) -> None:
                rec = records.get(plugin_id)
                if rec is None:
                    return
                rec.enabled = True
                rec.last_error = None
                rec.updated_at = _utc_now_iso()

            self._state.mutate(_mark_enabled)
            self._ensure_tab_order_contains(plugin_id, manifest)
            self._emit("activated", plugin_id, {"version": manifest.version})
            return True

    def _record_activation_failure(self, plugin_id: str, error_msg: str) -> None:
        def _mark_failed(records: dict[str, InstalledPluginRecord]) -> None:
            rec = records.get(plugin_id)
            if rec is None:
                return
            rec.enabled = False
            rec.last_error = error_msg
            rec.updated_at = _utc_now_iso()

        self._state.mutate(_mark_failed)
        self._emit("error", plugin_id, {"phase": "activate", "error": error_msg})

    def deactivate(self, plugin_id: str) -> bool:
        """Hot-toggle a plugin off, cancelling tasks, running cleanup hooks, and clearing commands."""
        with self._get_plugin_lock(plugin_id):
            return self._deactivate_locked(plugin_id, purge_modules=True)

    def _deactivate_locked(self, plugin_id: str, *, purge_modules: bool) -> bool:
        record = self._state.get(plugin_id)
        if record is None:
            raise PluginNotFoundError(f"Plugin '{plugin_id}' is not installed")

        with self._lock:
            instance = self._active_instances.pop(plugin_id, None)
            ctx = self._active_contexts.pop(plugin_id, None)
            self._widget_cache.pop(plugin_id, None)
            is_builtin = plugin_id in self._builtins

        deactivate_error: str | None = None
        if ctx is not None:
            ctx.cancel_event.set()

        if instance is not None:
            try:
                instance.on_deactivate()
            except Exception as exc:
                deactivate_error = f"{type(exc).__name__}: {exc}"

        if ctx is not None:
            ctx.run_cleanup()

        self._clear_plugin_commands(plugin_id)
        if purge_modules and not is_builtin:
            self._purge_plugin_modules(plugin_id)

        def _mark_disabled(records: dict[str, InstalledPluginRecord]) -> None:
            rec = records.get(plugin_id)
            if rec is None:
                return
            rec.enabled = False
            if deactivate_error is not None:
                rec.last_error = deactivate_error
            rec.updated_at = _utc_now_iso()

        self._state.mutate(_mark_disabled)

        if deactivate_error is not None:
            self._emit("error", plugin_id, {"phase": "deactivate", "error": deactivate_error})
        self._emit("deactivated", plugin_id, {})
        return True

    def record_plugin_error(
        self,
        plugin_id: str,
        error_msg: str,
        *,
        phase: str = "runtime",
        deactivate: bool = True,
    ) -> None:
        """Auto-disable a misbehaving plugin, persist ``last_error``, and emit ``error``.

        Deactivation runs BEFORE emitting ``error`` so listeners always observe
        ``is_active(plugin_id) == False``, cleared commands, and the preserved error.
        """
        cleaned_error = str(error_msg or "Unknown plugin error")
        with self._get_plugin_lock(plugin_id):
            if deactivate:
                try:
                    self._deactivate_locked(plugin_id, purge_modules=True)
                except PluginNotFoundError:
                    pass
                except Exception:
                    pass

            def _mark_error(records: dict[str, InstalledPluginRecord]) -> None:
                rec = records.get(plugin_id)
                if rec is not None:
                    rec.enabled = False
                    rec.last_error = cleaned_error
                    rec.updated_at = _utc_now_iso()

            self._state.mutate(_mark_error)
            self._emit("error", plugin_id, {"phase": phase, "error": cleaned_error})

    def get_or_create_widget(self, plugin_id: str) -> Any:
        """Lazily instantiate and cache a ``workspace_tab`` plugin's widget (crash-contained)."""
        with self._get_plugin_lock(plugin_id):
            with self._lock:
                if plugin_id in self._widget_cache:
                    return self._widget_cache[plugin_id]
                instance = self._active_instances.get(plugin_id)
                ctx = self._active_contexts.get(plugin_id)

            if instance is None or ctx is None:
                return None

            manifest = self.get_manifest(plugin_id)
            if manifest is None or manifest.surface != "workspace_tab":
                return None

            try:
                widget = instance.create_widget(ctx)
            except Exception as exc:
                self.record_plugin_error(
                    plugin_id,
                    f"{type(exc).__name__}: {exc}",
                    phase="create_widget",
                    deactivate=True,
                )
                return None

            if widget is not None:
                with self._lock:
                    if plugin_id in self._active_instances:
                        self._widget_cache[plugin_id] = widget
            return widget

    def remove(
        self,
        plugin_id: str,
        remove_orphan_deps: bool = True,
        delete_user_data: bool = False,
    ) -> list[str]:
        """Uninstall a non-builtin plugin, releasing required + optional Layer B deps."""
        with self._get_plugin_lock(plugin_id):
            record = self._state.get(plugin_id)
            if record is None:
                raise PluginNotFoundError(f"Plugin '{plugin_id}' is not installed")

            with self._lock:
                is_builtin = record.builtin or plugin_id in self._builtins
                active_instance = self._active_instances.get(plugin_id)

            if is_builtin:
                raise PluginError(
                    f"Built-in plugin '{plugin_id}' cannot be removed; deactivate it instead"
                )

            manifest = self.get_manifest(plugin_id)
            uninstall_instance = active_instance

            if active_instance is not None or record.enabled:
                # Keep loaded modules intact until on_uninstall() finishes so
                # lazy relative imports inside on_uninstall() continue to work.
                self._deactivate_locked(plugin_id, purge_modules=False)

            try:
                if (
                    uninstall_instance is None
                    and manifest is not None
                    and record.install_path
                    and Path(record.install_path).is_dir()
                ):
                    try:
                        uninstall_instance = self._instantiate_from_disk(
                            manifest,
                            Path(record.install_path),
                        )
                    except Exception:
                        uninstall_instance = None

                if uninstall_instance is not None:
                    try:
                        uninstall_hook = getattr(uninstall_instance, "on_uninstall", None)
                        if callable(uninstall_hook):
                            uninstall_hook()
                    except Exception as exc:
                        self._emit(
                            "error",
                            plugin_id,
                            {"phase": "uninstall", "error": f"{type(exc).__name__}: {exc}"},
                        )
            finally:
                self._purge_plugin_modules(plugin_id)

            # Delete plugin code dir only for managed installs (never developer sideload folders).
            if not record.sideloaded:
                install_dir = self._plugin_install_path(plugin_id)
                _safe_rmtree(install_dir)

            # Release all Layer B dependencies referenced by this plugin (required + active_optional).
            removed_orphans = self._deps.release(
                plugin_id,
                dep_ids=None,
                remove_orphans=remove_orphan_deps,
            )

            # Preserve <plugin_data_dir>/<plugin_id>/ unless explicitly requested.
            if delete_user_data:
                data_dir = self._plugin_data_path(plugin_id)
                _safe_rmtree(data_dir)

            self._state.delete(plugin_id)
            with self._lock:
                self._loaded_manifests.pop(plugin_id, None)
                self._widget_cache.pop(plugin_id, None)

            self._emit(
                "removed",
                plugin_id,
                {
                    "removed_orphan_deps": list(removed_orphans),
                    "deleted_user_data": bool(delete_user_data),
                },
            )
            return removed_orphans

    def activate_enabled(self) -> dict[str, bool]:
        """Activate all installed plugins whose persisted ``enabled`` flag is True."""
        results: dict[str, bool] = {}
        for rec in self._state.load().values():
            if rec.enabled:
                try:
                    results[rec.id] = self.activate(rec.id)
                except PluginError as exc:
                    self._record_activation_failure(rec.id, f"{type(exc).__name__}: {exc}")
                    results[rec.id] = False
        return results

    # ------------------------------------------------------------------
    # UI-ready query helpers (zero Qt imports)
    # ------------------------------------------------------------------

    def is_active(self, plugin_id: str) -> bool:
        """Return True if *plugin_id* is currently active in memory."""
        with self._lock:
            return plugin_id in self._active_instances

    def get_active_instance(self, plugin_id: str) -> AmebaPlugin | None:
        """Return the live active ``AmebaPlugin`` instance for *plugin_id*, if active."""
        with self._lock:
            return self._active_instances.get(plugin_id)

    def get_active_context(self, plugin_id: str) -> PluginContext | None:
        """Return the active ``PluginContext`` for *plugin_id*, if active."""
        with self._lock:
            return self._active_contexts.get(plugin_id)

    def is_local_bundled(self, plugin_id: str) -> bool:
        """Return True if *plugin_id* was discovered in ``bundled_plugins_dir``."""
        with self._lock:
            return plugin_id in self._local_bundled_plugins

    def get_plugin_dir(self, plugin_id: str) -> Path | None:
        """Return the local directory containing *plugin_id*'s assets, if available."""
        record = self._state.get(plugin_id)
        if record is not None and record.install_path:
            installed_dir = Path(record.install_path)
            if installed_dir.is_dir():
                return installed_dir
        with self._lock:
            local = self._local_bundled_plugins.get(plugin_id)
            if local is not None and local[1].is_dir():
                return local[1]
        return None

    def get_record(self, plugin_id: str) -> InstalledPluginRecord | None:
        """Return the persisted ``InstalledPluginRecord`` for *plugin_id*."""
        return self._state.get(plugin_id)

    def list_installed(self) -> list[InstalledPluginRecord]:
        """Return all installed, built-in, and sideloaded plugin records."""
        return list(self._state.load().values())

    def list_explore(self, *, include_installed: bool = False) -> list[PluginManifest]:
        """Return catalog and local bundled plugin manifests available in Explore."""
        merged: dict[str, PluginManifest] = {}
        for m in self._catalog.list_manifests():
            merged[m.id] = m
        with self._lock:
            for pid, (local_manifest, _) in self._local_bundled_plugins.items():
                merged[pid] = local_manifest
        manifests = list(merged.values())
        if include_installed:
            return manifests
        installed_ids = set(self._state.load().keys())
        return [m for m in manifests if m.id not in installed_ids]

    def get_manifest(self, plugin_id: str) -> PluginManifest | None:
        """Resolve manifest from built-ins, installed disk metadata, local bundled, or catalog."""
        with self._lock:
            builtin_entry = self._builtins.get(plugin_id)
            if builtin_entry is not None:
                return builtin_entry[0]
            cached = self._loaded_manifests.get(plugin_id)
            if cached is not None:
                return cached

        record = self._state.get(plugin_id)
        if record is not None and record.install_path:
            manifest_path = Path(record.install_path) / _MANIFEST_FILENAME
            if manifest_path.is_file():
                try:
                    loaded = load_manifest_file(manifest_path)
                except PluginManifestError:
                    return None
                with self._lock:
                    self._loaded_manifests[plugin_id] = loaded
                return loaded

        with self._lock:
            local = self._local_bundled_plugins.get(plugin_id)
            if local is not None:
                return local[0]

        return self._catalog.get(plugin_id)

    def get_net_install_size(self, plugin_id: str) -> int:
        """Return net download bytes: plugin archive size (0 for local/builtin) + missing B-deps."""
        manifest = self.get_manifest(plugin_id)
        if manifest is None:
            raise PluginNotFoundError(f"Plugin '{plugin_id}' not found")
        with self._lock:
            is_local = plugin_id in self._local_bundled_plugins
        plugin_bytes = (
            0
            if (manifest.builtin or is_local)
            else max(0, int(manifest.size_bytes or 0))
        )
        dep_bytes = self._deps.estimate_download_size(manifest.required_deps)
        return plugin_bytes + dep_bytes

    def list_active_commands(self) -> list[CommandEntry]:
        """Return all Ctrl+K commands registered by currently active plugins."""
        with self._lock:
            return list(self._commands.values())

    def get_sidebar_tabs(self) -> list[PluginManifest]:
        """Return enabled ``workspace_tab`` plugin manifests sorted by persisted ``tab_order``."""
        records, tab_order = self._state.load_full()
        enabled_tabs: dict[str, PluginManifest] = {}
        for plugin_id, rec in records.items():
            if not rec.enabled:
                continue
            manifest = self.get_manifest(plugin_id)
            if manifest is not None and manifest.surface == "workspace_tab":
                enabled_tabs[plugin_id] = manifest

        ordered: list[PluginManifest] = []
        seen: set[str] = set()
        for plugin_id in tab_order:
            if plugin_id in enabled_tabs and plugin_id not in seen:
                ordered.append(enabled_tabs[plugin_id])
                seen.add(plugin_id)
        for plugin_id, manifest in enabled_tabs.items():
            if plugin_id not in seen:
                ordered.append(manifest)
                seen.add(plugin_id)
        return ordered

    def set_tab_order(self, order: list[str]) -> list[str]:
        """Persist custom sidebar tab ordering and notify listeners."""
        cleaned = self._state.set_tab_order(order)
        self._emit("tab_order_changed", "", {"tab_order": list(cleaned)})
        return cleaned

