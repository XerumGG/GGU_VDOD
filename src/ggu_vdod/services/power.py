"""Cross-platform OS sleep/suspend inhibition for active download and conversion queues."""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
import logging
import os
import subprocess
import sys
import threading

logger = logging.getLogger(__name__)

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


class SleepInhibitor:
    """Thread-safe, reference-counted OS sleep inhibitor."""

    _DEFAULT_REASON = "Active download queue"

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._reasons: dict[str, int] = {}
        self._acquire_order: list[str] = []
        self._caffeinate_proc: subprocess.Popen | None = None

    @property
    def is_active(self) -> bool:
        """Return True while at least one sleep-inhibition reason is active."""
        with self._lock:
            return bool(self._reasons)

    @property
    def active_reasons(self) -> tuple[str, ...]:
        """Return unique currently active inhibition reasons in acquisition order."""
        with self._lock:
            return tuple(self._reasons.keys())

    @classmethod
    def _normalize_reason(cls, reason: str | None) -> str:
        if reason is None:
            return cls._DEFAULT_REASON
        cleaned = str(reason).strip()
        return cleaned or cls._DEFAULT_REASON

    def _set_win32_execution_state(self, flags: int) -> bool:
        try:
            windll = getattr(ctypes, "windll", None)
            kernel32 = getattr(windll, "kernel32", None) if windll is not None else None
            setter = (
                getattr(kernel32, "SetThreadExecutionState", None)
                if kernel32 is not None
                else None
            )
            if setter is None:
                logger.warning("SetThreadExecutionState is unavailable on this Windows runtime")
                return False
            result = setter(flags)
            if not result:
                logger.warning("SetThreadExecutionState(0x%08x) returned 0", flags)
                return False
            return True
        except Exception as exc:
            logger.warning("SetThreadExecutionState(0x%08x) failed: %s", flags, exc)
            return False

    def _activate_os(self) -> bool:
        if sys.platform == "win32":
            return self._set_win32_execution_state(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        if sys.platform == "darwin":
            try:
                self._caffeinate_proc = subprocess.Popen(
                    ["caffeinate", "-i", "-w", str(os.getpid())],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return True
            except OSError as exc:
                logger.debug("macOS caffeinate unavailable or failed to launch: %s", exc)
                self._caffeinate_proc = None
                return False
        logger.debug("Sleep inhibition is a no-op on platform %s", sys.platform)
        return True

    def _deactivate_os(self) -> bool:
        if sys.platform == "win32":
            return self._set_win32_execution_state(ES_CONTINUOUS)
        if sys.platform == "darwin":
            proc = self._caffeinate_proc
            self._caffeinate_proc = None
            if proc is None:
                return True
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=1.0)
                return True
            except (OSError, subprocess.SubprocessError) as exc:
                logger.debug("Failed to stop macOS caffeinate cleanly: %s", exc)
                return False
        logger.debug("Sleep inhibition release is a no-op on platform %s", sys.platform)
        return True

    def acquire(self, reason: str = _DEFAULT_REASON) -> bool:
        """Acquire sleep inhibition for ``reason``; activates OS inhibit on 0 -> >0."""
        key = self._normalize_reason(reason)
        with self._lock:
            if not self._reasons:
                if not self._activate_os():
                    return False
            self._reasons[key] = self._reasons.get(key, 0) + 1
            self._acquire_order.append(key)
            return True

    def release(self, reason: str | None = None) -> bool:
        """Release one reference for ``reason`` (or most recent if None); resets OS on 0."""
        with self._lock:
            if not self._reasons:
                return False
            if reason is None:
                key = self._acquire_order.pop()
            else:
                key = self._normalize_reason(reason)
                if key not in self._reasons:
                    return False
                for idx in range(len(self._acquire_order) - 1, -1, -1):
                    if self._acquire_order[idx] == key:
                        del self._acquire_order[idx]
                        break

            count = self._reasons.get(key, 0) - 1
            if count > 0:
                self._reasons[key] = count
                return True

            self._reasons.pop(key, None)
            if not self._reasons:
                return self._deactivate_os()
            return True

    def release_all(self) -> None:
        """Release all active inhibition reasons and restore normal OS sleep state."""
        with self._lock:
            if not self._reasons and self._caffeinate_proc is None:
                return
            self._reasons.clear()
            self._acquire_order.clear()
            self._deactivate_os()

    def close(self) -> None:
        """Cleanly release any active OS sleep inhibition."""
        self.release_all()

    @contextmanager
    def inhibit(self, reason: str = _DEFAULT_REASON):
        """Context manager acquiring sleep inhibition on entry and releasing on exit."""
        acquired = self.acquire(reason)
        try:
            yield acquired
        finally:
            if acquired:
                self.release(reason)

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


sleep_inhibitor = SleepInhibitor()

__all__ = [
    "ES_CONTINUOUS",
    "ES_SYSTEM_REQUIRED",
    "SleepInhibitor",
    "sleep_inhibitor",
]
