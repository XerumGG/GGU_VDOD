"""Mode-based caching policy (Normal vs Private Mode) with zero Qt import at module load."""

from __future__ import annotations

import atexit
from collections import OrderedDict
import ctypes
from enum import Enum
import logging
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)

_PRIVATE_DIR_PREFIX = "ggu_private_"
_PID_MARKER_NAME = ".pid"
_MAX_EPHEMERAL_METADATA_ENTRIES = 256


class CacheMode(str, Enum):
    """Application cache persistence mode."""

    NORMAL = "normal"
    PRIVATE = "private"


def _normalize_mode(mode: CacheMode | str) -> CacheMode:
    if isinstance(mode, CacheMode):
        return mode
    normalized = str(mode or "").strip().lower()
    return CacheMode(normalized)


class _SignalFallback:
    """Thread-safe fallback signal used when PySide6.QtCore is not loaded."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._callbacks: list[Any] = []

    def connect(self, callback: Any) -> None:
        with self._lock:
            if callback not in self._callbacks:
                self._callbacks.append(callback)

    def disconnect(self, callback: Any = None) -> None:
        with self._lock:
            if callback is None:
                self._callbacks.clear()
            elif callback in self._callbacks:
                self._callbacks.remove(callback)

    def emit(self, *args: Any) -> None:
        with self._lock:
            callbacks = list(self._callbacks)
        for callback in callbacks:
            try:
                callback(*args)
            except TypeError:
                callback()

    def drain_callbacks(self) -> list[Any]:
        with self._lock:
            callbacks = list(self._callbacks)
            self._callbacks.clear()
            return callbacks


_QT_BRIDGE_CLS: type | None = None


def _create_qt_signal_bridge(qt_core: Any) -> Any:
    """Create a QObject signal bridge using an already-loaded PySide6.QtCore module."""
    global _QT_BRIDGE_CLS
    if _QT_BRIDGE_CLS is None:
        qobject_cls = qt_core.QObject
        signal_fn = qt_core.Signal

        class _CachePolicySignalBridge(qobject_cls):
            mode_changed = signal_fn(object)

        _QT_BRIDGE_CLS = _CachePolicySignalBridge
    return _QT_BRIDGE_CLS()


def _clear_qt_pixmap_cache() -> None:
    """Clear Qt's QPixmapCache when a Qt application instance is active."""
    qt_core = sys.modules.get("PySide6.QtCore")
    if qt_core is None:
        return
    try:
        app_cls = getattr(qt_core, "QCoreApplication", None)
        if app_cls is None or app_cls.instance() is None:
            return
        qt_gui = sys.modules.get("PySide6.QtGui")
        if qt_gui is None:
            return
        pixmap_cache = getattr(qt_gui, "QPixmapCache", None)
        if pixmap_cache is not None:
            pixmap_cache.clear()
    except Exception:
        pass


def _clear_crash_runtime_state() -> None:
    """Clear private-session in-memory crash diagnostics if crash service is loaded."""
    crash_mod = sys.modules.get("ggu_vdod.services.crash")
    if crash_mod is None:
        return
    try:
        clear_fn = getattr(crash_mod, "clear_in_memory_crash_reports", None)
        if callable(clear_fn):
            clear_fn()
        set_action_fn = getattr(crash_mod, "set_last_action", None)
        if callable(set_action_fn):
            set_action_fn("")
    except Exception:
        pass


def _is_pid_alive(pid: int) -> bool:
    """Return True if *pid* refers to a currently running OS process."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        process_query_limited = 0x1000
        still_active = 259
        error_access_denied = 5
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.OpenProcess(process_query_limited, False, int(pid))
            if not handle:
                return ctypes.get_last_error() == error_access_denied
            try:
                exit_code = ctypes.c_ulong(0)
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return int(exit_code.value) == still_active
                return True
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _handle_remove_readonly(func: Any, path: str, _exc_info: Any) -> None:
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        pass


def _rmtree_with_retry(path: Path, attempts: int = 5) -> None:
    """Remove a private session directory with Windows file-lock retries and fallback."""
    if not path.exists():
        return
    if not path.name.startswith(_PRIVATE_DIR_PREFIX):
        raise ValueError(f"Refusing to remove non-private directory: {path}")

    delays = (0.02, 0.05, 0.1, 0.2)
    for attempt in range(attempts):
        try:
            if sys.version_info >= (3, 12):
                shutil.rmtree(path, onexc=lambda fn, p, _exc: _handle_remove_readonly(fn, p, None))
            else:
                shutil.rmtree(path, onerror=_handle_remove_readonly)
            return
        except OSError:
            if not path.exists():
                return
            if attempt < len(delays):
                time.sleep(delays[attempt])

    shutil.rmtree(path, ignore_errors=True)


_ACTIVE_PRIVATE_DIRS_LOCK = threading.Lock()
_ACTIVE_PRIVATE_DIRS: set[Path] = set()


def _track_private_dir(path: Path) -> None:
    with _ACTIVE_PRIVATE_DIRS_LOCK:
        _ACTIVE_PRIVATE_DIRS.add(path)


def _untrack_private_dir(path: Path) -> None:
    with _ACTIVE_PRIVATE_DIRS_LOCK:
        _ACTIVE_PRIVATE_DIRS.discard(path)


def _is_tracked_private_dir(path: Path) -> bool:
    resolved = path.resolve()
    with _ACTIVE_PRIVATE_DIRS_LOCK:
        return any(active.resolve() == resolved for active in _ACTIVE_PRIVATE_DIRS if active.exists())


class CachePolicyManager:
    """Central authority controlling Normal vs Private Mode caching and cleanup."""

    MAX_EPHEMERAL_CACHE_ENTRIES = _MAX_EPHEMERAL_METADATA_ENTRIES

    def __init__(self, app_cache_dir: str | Path | None = None) -> None:
        self._lock = threading.RLock()
        self._mode: CacheMode = CacheMode.NORMAL
        self._app_cache_dir_override: Path | None = (
            Path(app_cache_dir) if app_cache_dir is not None else None
        )
        self._private_temp_obj: tempfile.TemporaryDirectory[str] | None = None
        self._private_dir: Path | None = None
        self._ephemeral_metadata: OrderedDict[str, Any] = OrderedDict()
        self._fallback_signal = _SignalFallback()
        self._qt_bridge: Any = None

    @property
    def mode_changed(self) -> Any:
        """Return a Qt Signal(object) when PySide6.QtCore is loaded, else a safe fallback."""
        with self._lock:
            if self._qt_bridge is not None:
                return self._qt_bridge.mode_changed
            qt_core = sys.modules.get("PySide6.QtCore")
            if qt_core is not None:
                try:
                    bridge = _create_qt_signal_bridge(qt_core)
                    for cb in self._fallback_signal.drain_callbacks():
                        bridge.mode_changed.connect(cb)
                    self._qt_bridge = bridge
                    return bridge.mode_changed
                except Exception:
                    pass
            return self._fallback_signal

    def _emit_mode_changed(self, mode: CacheMode) -> None:
        with self._lock:
            qt_bridge = self._qt_bridge
            fallback = self._fallback_signal
        if qt_bridge is not None:
            try:
                qt_bridge.mode_changed.emit(mode)
            except RuntimeError:
                pass
        fallback.emit(mode)

    @property
    def mode(self) -> CacheMode:
        with self._lock:
            return self._mode

    def is_private(self) -> bool:
        with self._lock:
            return self._mode == CacheMode.PRIVATE

    def _create_private_dir(self) -> Path:
        temp_obj = tempfile.TemporaryDirectory(prefix=_PRIVATE_DIR_PREFIX)
        priv_path = Path(temp_obj.name)
        if os.name != "nt":
            try:
                os.chmod(priv_path, 0o700)
            except OSError:
                pass
        try:
            (priv_path / _PID_MARKER_NAME).write_text(str(os.getpid()), encoding="utf-8")
        except OSError:
            pass
        self._private_temp_obj = temp_obj
        self._private_dir = priv_path
        _track_private_dir(priv_path)
        return priv_path

    def _remove_private_dir(self) -> None:
        with self._lock:
            priv_path = self._private_dir
            temp_obj = self._private_temp_obj
            self._private_dir = None
            self._private_temp_obj = None

        if priv_path is not None:
            _untrack_private_dir(priv_path)
            _rmtree_with_retry(priv_path)
        if temp_obj is not None:
            try:
                temp_obj.cleanup()
            except Exception:
                pass

    def set_mode(self, mode: CacheMode | str) -> None:
        target = _normalize_mode(mode)
        changed = False
        exited_private = False

        with self._lock:
            if target == self._mode:
                if target == CacheMode.PRIVATE and (self._private_dir is None or not self._private_dir.exists()):
                    self._create_private_dir()
                return
            previous = self._mode
            self._mode = target
            changed = True
            if target == CacheMode.PRIVATE:
                self._ephemeral_metadata.clear()
                self._create_private_dir()
            else:
                exited_private = previous == CacheMode.PRIVATE
                self._ephemeral_metadata.clear()

        if exited_private:
            _clear_qt_pixmap_cache()
            _clear_crash_runtime_state()
            self._remove_private_dir()

        if changed:
            self._emit_mode_changed(target)

    def get_app_cache_dir(self) -> Path:
        """Return the persistent Normal Mode cache directory (without creating it)."""
        with self._lock:
            override = self._app_cache_dir_override
        if override is not None:
            return override
        from ..config.paths import get_config_dir

        return Path(get_config_dir()) / "cache"

    def get_thumbnail_dir(self) -> Path | None:
        """Return thumbnail cache directory in Normal Mode, or None in Private Mode."""
        if self.is_private():
            return None
        thumb_dir = self.get_app_cache_dir() / "thumbnails"
        thumb_dir.mkdir(parents=True, exist_ok=True)
        return thumb_dir

    def get_temp_dir(self, prefix: str = "ggu_") -> Path:
        """Return temp working directory (app_cache/tmp in Normal, session_dir/tmp in Private)."""
        _ = prefix  # Preserved for caller context / API compatibility.
        with self._lock:
            if self._mode == CacheMode.PRIVATE:
                if self._private_dir is None or not self._private_dir.exists():
                    self._create_private_dir()
                temp_dir = self._private_dir / "tmp"
            else:
                temp_dir = self.get_app_cache_dir() / "tmp"
        temp_dir.mkdir(parents=True, exist_ok=True)
        return temp_dir

    def get_metadata_cache_path(self, name: str) -> Path | None:
        """Return JSON metadata cache path in Normal Mode, or None in Private Mode."""
        if self.is_private():
            return None
        clean_name = os.path.basename(str(name or "").strip())
        if clean_name.lower().endswith(".json"):
            clean_name = clean_name[:-5]
        if not clean_name:
            raise ValueError("Metadata cache name must be non-empty")
        return self.get_app_cache_dir() / f"{clean_name}.json"

    def get_cached_metadata(self, key: str) -> Any | None:
        """Look up metadata in the bounded in-memory LRU cache."""
        with self._lock:
            if key not in self._ephemeral_metadata:
                return None
            self._ephemeral_metadata.move_to_end(key)
            return self._ephemeral_metadata[key]

    def set_cached_metadata(self, key: str, val: Any) -> None:
        """Store metadata in the bounded (<= 256) in-memory LRU cache."""
        with self._lock:
            self._ephemeral_metadata[key] = val
            self._ephemeral_metadata.move_to_end(key)
            while len(self._ephemeral_metadata) > self.MAX_EPHEMERAL_CACHE_ENTRIES:
                self._ephemeral_metadata.popitem(last=False)

    def clear_ephemeral_caches(self) -> None:
        """Clear in-memory LRU metadata cache and Qt QPixmapCache when available."""
        with self._lock:
            self._ephemeral_metadata.clear()
        _clear_qt_pixmap_cache()

    def should_persist_history(self) -> bool:
        """Return True when download/conversion history may be persisted to disk."""
        return not self.is_private()

    def should_persist_logs(self) -> bool:
        """Return True when disk log/crash files may be written."""
        return not self.is_private()

    def cleanup(self) -> None:
        """Clear ephemeral RAM caches and remove any Private Mode session temp dir."""
        was_private = self.is_private()
        self.clear_ephemeral_caches()
        if was_private:
            _clear_crash_runtime_state()
        self._remove_private_dir()

    @staticmethod
    def sweep_orphan_private_dirs(max_age_seconds: float | None = None) -> int:
        """Remove leftover ``ggu_private_*`` directories from crashed processes."""
        temp_root = Path(tempfile.gettempdir())
        removed = 0
        now = time.time()
        try:
            entries = list(temp_root.iterdir())
        except OSError:
            return 0

        for entry in entries:
            try:
                if not entry.is_dir() or not entry.name.startswith(_PRIVATE_DIR_PREFIX):
                    continue
                if _is_tracked_private_dir(entry):
                    continue

                pid_file = entry / _PID_MARKER_NAME
                pid_alive = False
                if pid_file.is_file():
                    try:
                        pid_val = int(pid_file.read_text(encoding="utf-8").strip())
                        pid_alive = _is_pid_alive(pid_val)
                    except (OSError, ValueError):
                        pid_alive = False
                if pid_alive:
                    continue

                if max_age_seconds is not None and not pid_file.is_file():
                    try:
                        age = now - entry.stat().st_mtime
                        if age < float(max_age_seconds):
                            continue
                    except OSError:
                        pass

                _rmtree_with_retry(entry)
                if not entry.exists():
                    removed += 1
            except OSError as exc:
                logger.debug("Skipping orphan private dir %s: %s", entry, exc)

        return removed


_SINGLETON_LOCK = threading.Lock()
_SINGLETON: CachePolicyManager | None = None


def get_cache_policy() -> CachePolicyManager:
    """Return the process-wide :class:`CachePolicyManager` singleton."""
    global _SINGLETON
    with _SINGLETON_LOCK:
        if _SINGLETON is None:
            _SINGLETON = CachePolicyManager()
        return _SINGLETON


def reset_cache_policy_for_tests(
    app_cache_dir: str | Path | None = None,
) -> CachePolicyManager:
    """Clean up and replace the singleton policy manager for isolated tests."""
    global _SINGLETON
    with _SINGLETON_LOCK:
        if _SINGLETON is not None:
            _SINGLETON.cleanup()
        _SINGLETON = CachePolicyManager(app_cache_dir=app_cache_dir)
        return _SINGLETON


def _atexit_cleanup() -> None:
    with _SINGLETON_LOCK:
        singleton = _SINGLETON
    if singleton is not None:
        singleton.cleanup()
    with _ACTIVE_PRIVATE_DIRS_LOCK:
        leftovers = list(_ACTIVE_PRIVATE_DIRS)
    for leftover in leftovers:
        try:
            _rmtree_with_retry(leftover)
        except Exception:
            pass


atexit.register(_atexit_cleanup)
