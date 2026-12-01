"""Cross-process advisory file lock combining per-path RLock and OS locks."""

import errno
import os
from pathlib import Path
import sys
import threading
import time

if sys.platform == "win32":
    import msvcrt
    fcntl = None
else:
    import fcntl
    msvcrt = None

_CONTENTION_ERRNOS = frozenset({
    errno.EACCES,
    errno.EAGAIN,
    getattr(errno, "EWOULDBLOCK", errno.EAGAIN),
    getattr(errno, "EDEADLOCK", 36),
    getattr(errno, "EDEADLK", 35),
})


class _PathLockState:
    """In-process re-entrant lock state for a single canonical lock file path."""

    def __init__(self) -> None:
        self.rlock = threading.RLock()
        self.depth = 0
        self.owner_tid: int | None = None
        self.fd: int | None = None


_REGISTRY_LOCK = threading.Lock()
_PATH_STATES: dict[str, _PathLockState] = {}


def _get_path_state(norm_path: str) -> _PathLockState:
    with _REGISTRY_LOCK:
        state = _PATH_STATES.get(norm_path)
        if state is None:
            state = _PathLockState()
            _PATH_STATES[norm_path] = state
        return state


def _try_lock_fd(fd: int) -> None:
    if msvcrt is not None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    elif fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_fd(fd: int) -> None:
    if msvcrt is not None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    elif fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)


class CrossProcessFileLock:
    """Re-entrant thread + cross-process advisory file lock context manager."""

    def __init__(self, lock_path: str | os.PathLike[str], timeout: float = 5.0) -> None:
        self.lock_path = Path(os.path.abspath(os.fspath(lock_path)))
        self._key = os.path.normcase(str(self.lock_path))
        self.timeout = 5.0 if timeout is None else max(0.0, float(timeout))

    def acquire(self, timeout: float | None = None) -> bool:
        """Acquire both the in-process RLock and the OS advisory lock."""
        effective_timeout = self.timeout if timeout is None else max(0.0, float(timeout))
        deadline = time.monotonic() + effective_timeout
        state = _get_path_state(self._key)

        if not state.rlock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            raise TimeoutError(f"Timed out waiting for in-process lock: {self.lock_path}")

        fd: int | None = None
        try:
            if state.depth > 0:
                state.depth += 1
                return True

            os.makedirs(self.lock_path.parent, exist_ok=True)
            fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o666)
            delay = 0.005
            while True:
                try:
                    _try_lock_fd(fd)
                    break
                except OSError as exc:
                    if exc.errno not in _CONTENTION_ERRNOS:
                        raise
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(
                            f"Timed out waiting for file lock '{self.lock_path}' "
                            f"after {effective_timeout:.2f}s"
                        ) from exc
                    time.sleep(min(delay, remaining))
                    delay = min(delay * 1.5, 0.025)

            state.fd = fd
            fd = None
            state.owner_tid = threading.get_ident()
            state.depth = 1
            return True
        except Exception:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            state.rlock.release()
            raise

    def release(self) -> None:
        """Release one re-entrant acquisition and unlock OS handle when depth hits zero."""
        state = _get_path_state(self._key)
        if state.owner_tid != threading.get_ident() or state.depth <= 0:
            raise RuntimeError(f"Cannot release un-acquired lock: {self.lock_path}")

        try:
            state.depth -= 1
            if state.depth == 0:
                state.owner_tid = None
                fd = state.fd
                state.fd = None
                if fd is not None:
                    try:
                        _unlock_fd(fd)
                    finally:
                        try:
                            os.close(fd)
                        except OSError:
                            pass
        finally:
            state.rlock.release()

    def __enter__(self) -> "CrossProcessFileLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.release()
