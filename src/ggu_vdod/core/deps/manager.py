"""Thread-safe dependency downloader, verifier, extractor, and lifecycle manager."""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import threading
import time
import uuid
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath

import httpx

from .catalog import DepCatalog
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
from .versioning import is_newer_version, satisfies

_DEFAULT_CHUNK_SIZE = 65536
_STATE_FILENAME = "deps_state.json"
_STAGING_DIRNAME = ".staging"
_WAIT_POLL_INTERVAL_S = 0.02


def _default_base_dir() -> Path:
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data) / "AMEBA_Studio" / "deps"
        return Path.home() / "AppData" / "Local" / "AMEBA_Studio" / "deps"
    return Path.home() / ".local" / "share" / "AMEBA_Studio" / "deps"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_segment(value: str, label: str) -> str:
    if not isinstance(value, str) or not value or value.strip() != value:
        raise DepExtractionError(f"Invalid {label} path segment: {value!r}")
    if value in (".", ".."):
        raise DepExtractionError(f"Invalid {label} path segment: {value!r}")
    if any(ch in value for ch in ("/", "\\", ":", "\x00")):
        raise DepExtractionError(f"Invalid {label} path segment: {value!r}")
    win = PureWindowsPath(value)
    if os.path.isabs(value) or win.is_absolute() or win.drive or win.root:
        raise DepExtractionError(f"Invalid {label} path segment: {value!r}")
    return value


def _validate_relative_path(
    raw_path: str,
    dest_root: Path,
    *,
    allow_dir: bool = False,
) -> Path:
    if not isinstance(raw_path, str) or not raw_path or "\x00" in raw_path:
        raise DepExtractionError(f"Unsafe archive member path: {raw_path!r}")
    if raw_path.startswith(("/", "\\")):
        raise DepExtractionError(f"Absolute archive member path rejected: {raw_path!r}")

    win = PureWindowsPath(raw_path)
    if win.drive or win.root or win.is_absolute():
        raise DepExtractionError(f"Drive or absolute path rejected: {raw_path!r}")

    posix = PurePosixPath(raw_path)
    if posix.is_absolute():
        raise DepExtractionError(f"Absolute archive member path rejected: {raw_path!r}")

    normalized_parts: list[str] = []
    for part in raw_path.replace("\\", "/").split("/"):
        if part in ("", "."):
            continue
        if part == ".." or ":" in part:
            raise DepExtractionError(f"Path traversal rejected: {raw_path!r}")
        normalized_parts.append(part)

    resolved_root = dest_root.resolve()
    if not normalized_parts:
        if allow_dir:
            return resolved_root
        raise DepExtractionError(f"Empty archive file path: {raw_path!r}")

    candidate = (resolved_root / PurePosixPath(*normalized_parts)).resolve()
    if not candidate.is_relative_to(resolved_root):
        raise DepExtractionError(f"Archive path escapes destination root: {raw_path!r}")
    if not allow_dir and candidate == resolved_root:
        raise DepExtractionError(f"Archive file path resolves to root: {raw_path!r}")

    # Refuse to traverse through an existing symlink inside dest_root.
    current = resolved_root
    for part in normalized_parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise DepExtractionError(f"Symlink component rejected: {raw_path!r}")
    if candidate.is_symlink():
        raise DepExtractionError(f"Symlink target rejected: {raw_path!r}")

    return candidate


def _safe_rmtree(path: Path) -> bool:
    """Remove a directory tree. Returns True if removed or absent, False on OS error."""
    if not path.exists() and not path.is_symlink():
        return True
    try:
        shutil.rmtree(path)
        return True
    except OSError:
        return False


def _add_unique(items: list[str], value: str) -> None:
    if value and value not in items:
        items.append(value)


def _remove_all(items: list[str], value: str) -> None:
    items[:] = [item for item in items if item != value]


def _parse_content_length(header_value: str | None, fallback: int) -> int:
    if header_value:
        try:
            parsed = int(header_value.strip())
            if parsed > 0:
                return parsed
        except ValueError:
            pass
    return max(0, int(fallback or 0))


@dataclass
class _Waiter:
    progress_cb: Callable[[DepProgress], None] | None
    cancel_event: threading.Event | None
    active: bool = True
    cancel_notified: bool = False


@dataclass
class _InflightTask:
    dep_id: str
    version: str
    part_path: Path
    extract_dir: Path
    done: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)
    waiters: list[_Waiter] = field(default_factory=list)
    installed_path: Path | None = None
    error: BaseException | None = None
    last_progress: DepProgress | None = None


class DependencyManager:
    """Manages versioned, checksum-verified, ref-counted Layer B dependencies."""

    def __init__(
        self,
        base_dir: Path | str | None = None,
        catalog: DepCatalog | None = None,
        http_client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
        chunk_size: int = _DEFAULT_CHUNK_SIZE,
    ) -> None:
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        self._base_dir = Path(base_dir) if base_dir is not None else _default_base_dir()
        self._staging_dir = self._base_dir / _STAGING_DIRNAME
        self._state = DepStateStore(self._base_dir / _STATE_FILENAME)
        self._catalog = catalog if catalog is not None else DepCatalog(cache_dir=self._base_dir)
        self._external_http_client = http_client
        self._transport = transport
        self._owned_http_client: httpx.Client | None = None
        self._client_lock = threading.Lock()
        self._chunk_size = chunk_size
        self._inflight: dict[str, _InflightTask] = {}
        self._inflight_lock = threading.Lock()
        # Guards short filesystem/state transitions (never held during downloads).
        self._fs_lock = threading.RLock()

    def __enter__(self) -> DependencyManager:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def close(self) -> None:
        """Close the internally owned HTTP client, if one was created."""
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

    def _version_dir(self, dep_id: str, version: str) -> Path:
        _validate_segment(dep_id, "dep_id")
        _validate_segment(version, "version")
        return self._base_dir / dep_id / version

    def _emit_progress(self, task: _InflightTask, progress: DepProgress) -> None:
        with task.lock:
            task.last_progress = progress
            callbacks: list[Callable[[DepProgress], None]] = []
            if progress.stage == "cancelled":
                for w in task.waiters:
                    if (
                        w.progress_cb is not None
                        and not w.cancel_notified
                        and (w.active or (w.cancel_event is not None and w.cancel_event.is_set()))
                    ):
                        w.cancel_notified = True
                        callbacks.append(w.progress_cb)
            else:
                callbacks = [
                    w.progress_cb
                    for w in task.waiters
                    if w.active
                    and w.progress_cb is not None
                    and (w.cancel_event is None or not w.cancel_event.is_set())
                ]
        for cb in callbacks:
            try:
                cb(progress)
            except Exception:
                # Isolate listener failures so other waiters continue uninterrupted.
                continue

    def _emit_single_cancel(self, waiter: _Waiter, task: _InflightTask) -> None:
        with task.lock:
            if waiter.cancel_notified or waiter.progress_cb is None:
                waiter.cancel_notified = True
                return
            waiter.cancel_notified = True
            cb = waiter.progress_cb
            prev = task.last_progress
        progress = DepProgress(
            dep_id=task.dep_id,
            stage="cancelled",
            downloaded_bytes=prev.downloaded_bytes if prev else 0,
            total_bytes=prev.total_bytes if prev else 0,
            speed_bps=0.0,
            error=f"Cancelled waiting for '{task.dep_id}'",
        )
        try:
            cb(progress)
        except Exception:
            pass

    def _should_cancel(self, task: _InflightTask) -> bool:
        with task.lock:
            if not task.waiters:
                return True
            return all(
                (not w.active) or (w.cancel_event is not None and w.cancel_event.is_set())
                for w in task.waiters
            )

    def _download_to_part(
        self,
        task: _InflightTask,
        spec: DepSpec,
    ) -> tuple[str, int]:
        if not spec.url:
            raise DepError(f"Dependency '{spec.id}' has no download URL configured")

        self._staging_dir.mkdir(parents=True, exist_ok=True)
        part_path = task.part_path
        if part_path.exists():
            part_path.unlink(missing_ok=True)

        client = self._get_http_client()
        hasher = hashlib.sha256()
        downloaded = 0
        total = max(0, int(spec.size_bytes or 0))
        started = time.monotonic()

        self._emit_progress(
            task,
            DepProgress(
                dep_id=spec.id,
                stage="queued",
                downloaded_bytes=0,
                total_bytes=total,
                speed_bps=0.0,
            ),
        )

        if self._should_cancel(task):
            raise DepCancelledError(f"Download of '{spec.id}' cancelled")

        try:
            with client.stream("GET", spec.url) as response:
                if response.status_code < 200 or response.status_code >= 300:
                    raise DepError(
                        f"Failed to download '{spec.id}': HTTP {response.status_code}"
                    )
                total = _parse_content_length(
                    response.headers.get("Content-Length"),
                    spec.size_bytes,
                )
                with open(part_path, "wb") as out:
                    for chunk in response.iter_bytes(chunk_size=self._chunk_size):
                        if self._should_cancel(task):
                            raise DepCancelledError(f"Download of '{spec.id}' cancelled")
                        if not chunk:
                            continue
                        out.write(chunk)
                        hasher.update(chunk)
                        downloaded += len(chunk)
                        elapsed = max(time.monotonic() - started, 1e-6)
                        self._emit_progress(
                            task,
                            DepProgress(
                                dep_id=spec.id,
                                stage="downloading",
                                downloaded_bytes=downloaded,
                                total_bytes=total,
                                speed_bps=downloaded / elapsed,
                            ),
                        )
        except (DepCancelledError, DepError):
            part_path.unlink(missing_ok=True)
            raise
        except httpx.HTTPError as exc:
            part_path.unlink(missing_ok=True)
            raise DepError(f"Failed to download '{spec.id}': {exc}") from exc
        except OSError as exc:
            part_path.unlink(missing_ok=True)
            raise DepError(f"I/O error downloading '{spec.id}': {exc}") from exc

        if self._should_cancel(task):
            part_path.unlink(missing_ok=True)
            raise DepCancelledError(f"Download of '{spec.id}' cancelled")

        self._emit_progress(
            task,
            DepProgress(
                dep_id=spec.id,
                stage="verifying",
                downloaded_bytes=downloaded,
                total_bytes=total or downloaded,
                speed_bps=downloaded / max(time.monotonic() - started, 1e-6),
            ),
        )

        actual_sha = hasher.hexdigest().lower()
        expected_sha = spec.sha256.strip().lower()
        if expected_sha and actual_sha != expected_sha:
            part_path.unlink(missing_ok=True)
            msg = (
                f"SHA-256 mismatch for '{spec.id}' {spec.version}: "
                f"expected {expected_sha}, got {actual_sha}"
            )
            raise DepChecksumError(
                msg,
                dep_id=spec.id,
                expected=expected_sha,
                actual=actual_sha,
            )

        return actual_sha, downloaded

    def _extract_zip(self, part_path: Path, extract_dir: Path) -> None:
        try:
            with zipfile.ZipFile(part_path, "r") as zf:
                infos = zf.infolist()
                validated: list[tuple[zipfile.ZipInfo, Path, int]] = []
                for info in infos:
                    mode = (info.external_attr >> 16) & 0o170000
                    if mode == stat.S_IFLNK:
                        raise DepExtractionError(
                            f"Symlink member rejected in zip: {info.filename!r}"
                        )
                    if mode in (stat.S_IFBLK, stat.S_IFCHR, stat.S_IFIFO, stat.S_IFSOCK):
                        raise DepExtractionError(
                            f"Special file member rejected in zip: {info.filename!r}"
                        )
                    is_dir = info.is_dir() or mode == stat.S_IFDIR
                    target = _validate_relative_path(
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
                        raise DepExtractionError(
                            f"Invalid file target in zip: {info.filename!r}"
                        )
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info, "r") as src, open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst, length=self._chunk_size)
                    if os.name != "nt" and (mode & 0o111):
                        os.chmod(target, (mode & 0o777) | 0o111)
        except DepExtractionError:
            raise
        except (zipfile.BadZipFile, OSError, ValueError, RuntimeError) as exc:
            raise DepExtractionError(f"Failed to extract zip archive: {exc}") from exc

    def _extract_tar_gz(self, part_path: Path, extract_dir: Path) -> None:
        try:
            with tarfile.open(part_path, "r:gz") as tf:
                members = tf.getmembers()
                validated: list[tuple[tarfile.TarInfo, Path]] = []
                for member in members:
                    if member.issym():
                        raise DepExtractionError(
                            f"Symlink member rejected in tar.gz: {member.name!r}"
                        )
                    if member.islnk():
                        raise DepExtractionError(
                            f"Hardlink member rejected in tar.gz: {member.name!r}"
                        )
                    if member.isdev():
                        raise DepExtractionError(
                            f"Device/FIFO member rejected in tar.gz: {member.name!r}"
                        )
                    if not (member.isdir() or member.isfile()):
                        raise DepExtractionError(
                            f"Unsupported member type rejected in tar.gz: {member.name!r}"
                        )
                    target = _validate_relative_path(
                        member.name,
                        extract_dir,
                        allow_dir=member.isdir(),
                    )
                    validated.append((member, target))

                resolved_root = extract_dir.resolve()
                for member, target in validated:
                    if member.isdir():
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    if target == resolved_root:
                        raise DepExtractionError(
                            f"Invalid file target in tar.gz: {member.name!r}"
                        )
                    target.parent.mkdir(parents=True, exist_ok=True)
                    src = tf.extractfile(member)
                    if src is None:
                        raise DepExtractionError(
                            f"Could not read regular file in tar.gz: {member.name!r}"
                        )
                    with src, open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst, length=self._chunk_size)
                    if os.name != "nt" and (member.mode & 0o111):
                        os.chmod(target, (member.mode & 0o777) | 0o111)
        except DepExtractionError:
            raise
        except (tarfile.TarError, OSError, ValueError) as exc:
            raise DepExtractionError(f"Failed to extract tar.gz archive: {exc}") from exc

    def _extract_single_exe(
        self,
        spec: DepSpec,
        part_path: Path,
        extract_dir: Path,
    ) -> None:
        rel_target = next(iter(spec.binaries.values())) if spec.binaries else f"{spec.id}.exe"
        target = _validate_relative_path(rel_target, extract_dir, allow_dir=False)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(part_path, target)
        except OSError as exc:
            raise DepExtractionError(
                f"Failed to place single executable for '{spec.id}': {exc}"
            ) from exc

    @staticmethod
    def _find_bsdtar() -> str | None:
        if sys.platform == "win32":
            sys_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
            win_tar = Path(sys_root) / "System32" / "tar.exe"
            if win_tar.is_file():
                return str(win_tar)
        return shutil.which("tar")

    def _extract_7z(self, part_path: Path, extract_dir: Path) -> None:
        tar_exe = self._find_bsdtar()
        if not tar_exe:
            raise DepExtractionError(
                "No tar executable found to extract .7z archive"
            )
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        try:
            verbose = subprocess.run(
                [tar_exe, "-tvf", str(part_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creationflags,
                timeout=60,
            )
            listing = subprocess.run(
                [tar_exe, "-tf", str(part_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creationflags,
                timeout=60,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise DepExtractionError(f"Failed to inspect .7z archive: {exc}") from exc

        if verbose.returncode != 0:
            raise DepExtractionError(
                f"Failed to inspect .7z archive: {verbose.stderr.strip() or verbose.stdout.strip()}"
            )
        if listing.returncode != 0:
            raise DepExtractionError(
                f"Failed to list .7z archive: {listing.stderr.strip() or listing.stdout.strip()}"
            )

        verbose_lines = [ln for ln in verbose.stdout.splitlines() if ln.strip()]
        name_lines = [ln for ln in listing.stdout.splitlines() if ln.strip()]
        if not name_lines or len(verbose_lines) != len(name_lines):
            raise DepExtractionError(
                "Unsafe or empty .7z archive listing (entry count mismatch)"
            )

        for vline, member_name in zip(verbose_lines, name_lines, strict=True):
            mode_ch = vline[0]
            if mode_ch == "l":
                raise DepExtractionError(
                    f"Symlink member rejected in .7z: {member_name!r}"
                )
            if mode_ch == "h":
                raise DepExtractionError(
                    f"Hardlink member rejected in .7z: {member_name!r}"
                )
            if mode_ch not in ("-", "d"):
                raise DepExtractionError(
                    f"Unsupported member type {mode_ch!r} rejected in .7z: {member_name!r}"
                )
            _validate_relative_path(
                member_name,
                extract_dir,
                allow_dir=(mode_ch == "d"),
            )

        try:
            proc = subprocess.run(
                [tar_exe, "-xf", str(part_path), "-C", str(extract_dir)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creationflags,
                timeout=180,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise DepExtractionError(f"Failed to extract .7z archive: {exc}") from exc

        if proc.returncode != 0:
            raise DepExtractionError(
                f"Failed to extract .7z archive: {proc.stderr.strip() or proc.stdout.strip()}"
            )

        resolved_root = extract_dir.resolve()
        for root, dirs, files in os.walk(resolved_root, followlinks=False):
            root_path = Path(root)
            for entry in (*dirs, *files):
                candidate = root_path / entry
                if candidate.is_symlink():
                    raise DepExtractionError(
                        f"Symlink extracted from .7z archive rejected: {candidate}"
                    )
                if not candidate.resolve().is_relative_to(resolved_root):
                    raise DepExtractionError(
                        f"Extracted .7z entry escapes destination root: {candidate}"
                    )

    def _extract_archive(self, spec: DepSpec, part_path: Path, extract_dir: Path) -> None:
        extract_dir.mkdir(parents=True, exist_ok=True)
        if spec.extract == "zip":
            self._extract_zip(part_path, extract_dir)
        elif spec.extract == "tar.gz":
            self._extract_tar_gz(part_path, extract_dir)
        elif spec.extract == "7z":
            self._extract_7z(part_path, extract_dir)
        elif spec.extract == "single_exe":
            self._extract_single_exe(spec, part_path, extract_dir)
        else:
            raise DepExtractionError(
                f"Unsupported archive format for '{spec.id}': {spec.extract!r}"
            )

    def _move_into_place(self, extract_dir: Path, dest_dir: Path) -> None:
        dest_dir.parent.mkdir(parents=True, exist_ok=True)
        if dest_dir.exists():
            if not _safe_rmtree(dest_dir):
                raise DepExtractionError(
                    f"Destination directory is locked and cannot be replaced: {dest_dir}"
                )
        try:
            os.rename(extract_dir, dest_dir)
        except OSError:
            try:
                shutil.move(str(extract_dir), str(dest_dir))
            except OSError as exc:
                raise DepExtractionError(
                    f"Failed to move extracted dependency into {dest_dir}: {exc}"
                ) from exc

    def _cleanup_old_version(self, dep_id: str, old_version: str, new_version: str) -> None:
        if not old_version or old_version == new_version:
            return
        try:
            old_dir = self._version_dir(dep_id, old_version)
        except DepExtractionError:
            return

        if _safe_rmtree(old_dir):
            def _mark_removed(records: dict[str, InstalledDepRecord]) -> None:
                rec = records.get(dep_id)
                if rec is None or rec.active_version == old_version:
                    return
                _remove_all(rec.installed_versions, old_version)
                _remove_all(rec.pending_delete_versions, old_version)
                rec.updated_at = _utc_now_iso()

            self._state.mutate(_mark_removed)
        else:
            def _mark_pending(records: dict[str, InstalledDepRecord]) -> None:
                rec = records.get(dep_id)
                if rec is None or rec.active_version == old_version:
                    return
                _add_unique(rec.installed_versions, old_version)
                _add_unique(rec.pending_delete_versions, old_version)
                rec.updated_at = _utc_now_iso()

            self._state.mutate(_mark_pending)

    def _run_install_task(
        self,
        task: _InflightTask,
        spec: DepSpec,
        *,
        flip_active: bool,
        keep_old_pending_on_lock: bool,
    ) -> None:
        actual_sha = ""
        downloaded = 0
        try:
            actual_sha, downloaded = self._download_to_part(task, spec)

            if self._should_cancel(task):
                raise DepCancelledError(f"Download of '{spec.id}' cancelled")

            self._emit_progress(
                task,
                DepProgress(
                    dep_id=spec.id,
                    stage="extracting",
                    downloaded_bytes=downloaded,
                    total_bytes=downloaded,
                    speed_bps=0.0,
                ),
            )
            self._extract_archive(spec, task.part_path, task.extract_dir)

            if self._should_cancel(task):
                raise DepCancelledError(f"Installation of '{spec.id}' cancelled")

            dest_dir = self._version_dir(spec.id, spec.version)
            old_version_holder: list[str] = [""]

            with self._fs_lock:
                self._move_into_place(task.extract_dir, dest_dir)
                now = _utc_now_iso()

                def _record_install(records: dict[str, InstalledDepRecord]) -> None:
                    rec = records.get(spec.id)
                    if rec is None:
                        rec = InstalledDepRecord(
                            id=spec.id,
                            active_version=spec.version,
                            installed_versions=[spec.version],
                            sha256=actual_sha,
                            size_bytes=downloaded or spec.size_bytes,
                            dependents=[],
                            pending_delete_versions=[],
                            installed_at=now,
                            updated_at=now,
                        )
                        records[spec.id] = rec
                        return

                    prev_active = rec.active_version
                    _add_unique(rec.installed_versions, spec.version)
                    _remove_all(rec.pending_delete_versions, spec.version)
                    if flip_active or not prev_active:
                        rec.active_version = spec.version
                        rec.sha256 = actual_sha
                        rec.size_bytes = downloaded or spec.size_bytes
                        if prev_active and prev_active != spec.version:
                            _add_unique(rec.installed_versions, prev_active)
                            old_version_holder[0] = prev_active
                    rec.updated_at = now

                self._state.mutate(_record_install)

            if keep_old_pending_on_lock and old_version_holder[0]:
                self._cleanup_old_version(spec.id, old_version_holder[0], spec.version)

            task.installed_path = dest_dir
            self._emit_progress(
                task,
                DepProgress(
                    dep_id=spec.id,
                    stage="ready",
                    downloaded_bytes=downloaded,
                    total_bytes=downloaded,
                    speed_bps=0.0,
                ),
            )
        except DepCancelledError as exc:
            task.error = exc
            self._emit_progress(
                task,
                DepProgress(
                    dep_id=spec.id,
                    stage="cancelled",
                    downloaded_bytes=downloaded,
                    total_bytes=spec.size_bytes,
                    speed_bps=0.0,
                    error=str(exc),
                ),
            )
        except BaseException as exc:
            task.error = exc
            self._emit_progress(
                task,
                DepProgress(
                    dep_id=spec.id,
                    stage="failed",
                    downloaded_bytes=downloaded,
                    total_bytes=spec.size_bytes,
                    speed_bps=0.0,
                    error=str(exc),
                ),
            )
        finally:
            task.part_path.unlink(missing_ok=True)
            _safe_rmtree(task.extract_dir)
            with self._inflight_lock:
                if self._inflight.get(task.dep_id) is task:
                    del self._inflight[task.dep_id]
            task.done.set()

    def _install_or_join(
        self,
        spec: DepSpec,
        progress_cb: Callable[[DepProgress], None] | None = None,
        cancel_event: threading.Event | None = None,
        *,
        flip_active: bool = True,
        keep_old_pending_on_lock: bool = True,
    ) -> Path:
        _validate_segment(spec.id, "dep_id")
        _validate_segment(spec.version, "version")

        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise DepCancelledError(f"Download of '{spec.id}' cancelled")

            task_to_wait: _InflightTask | None = None
            joined_same_version = False
            existing_dest: Path | None = None
            cleanup_old = ""
            waiter = _Waiter(progress_cb=progress_cb, cancel_event=cancel_event)

            with self._inflight_lock:
                existing = self._inflight.get(spec.id)
                if existing is not None:
                    task_to_wait = existing
                    if existing.version == spec.version:
                        with existing.lock:
                            existing.waiters.append(waiter)
                        joined_same_version = True
                else:
                    # Re-check disk to avoid re-downloading if a prior thread just
                    # completed the exact same version before we acquired the lock.
                    dest_dir = self._version_dir(spec.id, spec.version)
                    if dest_dir.is_dir():
                        rec = self._state.get(spec.id)
                        if rec is not None and spec.version in rec.installed_versions:
                            if flip_active and rec.active_version != spec.version:
                                old_ver = rec.active_version
                                now = _utc_now_iso()

                                def _activate_existing(
                                    records: dict[str, InstalledDepRecord],
                                    _dep_id: str = spec.id,
                                    _new_ver: str = spec.version,
                                    _old_ver: str = old_ver,
                                    _now: str = now,
                                ) -> None:
                                    cur = records.get(_dep_id)
                                    if cur is None:
                                        return
                                    cur.active_version = _new_ver
                                    _remove_all(cur.pending_delete_versions, _new_ver)
                                    if _old_ver and _old_ver != _new_ver:
                                        _add_unique(cur.installed_versions, _old_ver)
                                    cur.updated_at = _now

                                self._state.mutate(_activate_existing)
                                if keep_old_pending_on_lock and old_ver:
                                    cleanup_old = old_ver
                            existing_dest = dest_dir

                    if existing_dest is None:
                        uid = uuid.uuid4().hex
                        part_path = self._staging_dir / f"{spec.id}-{spec.version}.part"
                        extract_dir = self._staging_dir / f"{spec.id}-{spec.version}.extract.{uid}"
                        task = _InflightTask(
                            dep_id=spec.id,
                            version=spec.version,
                            part_path=part_path,
                            extract_dir=extract_dir,
                            waiters=[waiter],
                        )
                        self._inflight[spec.id] = task
                        task_to_wait = task
                        joined_same_version = True
                        worker = threading.Thread(
                            target=self._run_install_task,
                            args=(task, spec),
                            kwargs={
                                "flip_active": flip_active,
                                "keep_old_pending_on_lock": keep_old_pending_on_lock,
                            },
                            name=f"dep-install-{spec.id}",
                            daemon=True,
                        )
                        worker.start()

            if existing_dest is not None:
                if cleanup_old:
                    self._cleanup_old_version(spec.id, cleanup_old, spec.version)
                return existing_dest

            assert task_to_wait is not None
            while not task_to_wait.done.wait(timeout=_WAIT_POLL_INTERVAL_S):
                if cancel_event is not None and cancel_event.is_set():
                    if joined_same_version:
                        with task_to_wait.lock:
                            waiter.active = False
                        self._emit_single_cancel(waiter, task_to_wait)
                    raise DepCancelledError(f"Download of '{spec.id}' cancelled")

            if joined_same_version:
                with task_to_wait.lock:
                    waiter.active = False
                if cancel_event is not None and cancel_event.is_set():
                    if isinstance(task_to_wait.error, DepCancelledError):
                        self._emit_single_cancel(waiter, task_to_wait)
                        raise task_to_wait.error
                    if task_to_wait.installed_path is None:
                        self._emit_single_cancel(waiter, task_to_wait)
                        raise DepCancelledError(f"Download of '{spec.id}' cancelled")
                if task_to_wait.error is not None:
                    raise task_to_wait.error
                if task_to_wait.installed_path is None:
                    raise DepError(f"Installation of '{spec.id}' completed without a path")
                return task_to_wait.installed_path

            # We waited on a different version's task; loop to check/start ours.

    def _attach_dependent(self, dep_id: str, plugin_id: str) -> None:
        if not plugin_id:
            return
        rec = self._state.get(dep_id)
        if rec is not None and plugin_id in rec.dependents:
            return

        def _mutate(records: dict[str, InstalledDepRecord]) -> None:
            cur = records.get(dep_id)
            if cur is None:
                return
            _add_unique(cur.dependents, plugin_id)
            cur.updated_at = _utc_now_iso()

        self._state.mutate(_mutate)

    def acquire(
        self,
        plugin_id: str,
        deps: dict[str, str],
        progress_cb: Callable[[DepProgress], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Path]:
        """Ensure all requested dependencies are installed and referenced by plugin_id."""
        if cancel_event is not None and cancel_event.is_set():
            raise DepCancelledError("Dependency acquisition cancelled")

        result: dict[str, Path] = {}
        for dep_id, constraint in deps.items():
            if cancel_event is not None and cancel_event.is_set():
                raise DepCancelledError(f"Dependency acquisition cancelled at '{dep_id}'")

            _validate_segment(dep_id, "dep_id")

            # Fast path: reuse compatible already-installed active version with 0 HTTP requests.
            fast_path: Path | None = None
            with self._fs_lock:
                rec = self._state.get(dep_id)
                if rec is not None and rec.active_version:
                    active_dir = self._version_dir(dep_id, rec.active_version)
                    if active_dir.is_dir() and satisfies(rec.active_version, constraint):
                        self._attach_dependent(dep_id, plugin_id)
                        fast_path = active_dir

            if fast_path is not None:
                result[dep_id] = fast_path
                continue

            spec = self._catalog.get(dep_id)
            if spec is None:
                raise DepNotFoundError(f"Dependency '{dep_id}' not found in catalog")

            _validate_segment(spec.id, "dep_id")
            _validate_segment(spec.version, "version")

            if not satisfies(spec.version, constraint):
                raise DepConstraintError(
                    f"Catalog version '{spec.version}' of '{dep_id}' "
                    f"does not satisfy constraint '{constraint}'"
                )

            installed_path = self._install_or_join(
                spec,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
                flip_active=True,
                keep_old_pending_on_lock=True,
            )

            with self._fs_lock:
                self._attach_dependent(dep_id, plugin_id)
            result[dep_id] = installed_path

        return result

    def release(
        self,
        plugin_id: str,
        dep_ids: list[str] | None = None,
        remove_orphans: bool = True,
    ) -> list[str]:
        """Release plugin_id's references and optionally remove unreferenced dependencies."""
        removed: list[str] = []

        with self._fs_lock:
            orphan_candidates: list[str] = []

            def _detach(records: dict[str, InstalledDepRecord]) -> None:
                targets = (
                    list(dep_ids)
                    if dep_ids is not None
                    else [d for d, r in records.items() if plugin_id in r.dependents]
                )
                now = _utc_now_iso()
                for dep_id in targets:
                    rec = records.get(dep_id)
                    if rec is None:
                        continue
                    _remove_all(rec.dependents, plugin_id)
                    rec.updated_at = now
                    if remove_orphans and not rec.dependents:
                        orphan_candidates.append(dep_id)

            self._state.mutate(_detach)

            for dep_id in orphan_candidates:
                with self._inflight_lock:
                    if dep_id in self._inflight:
                        continue

                try:
                    _validate_segment(dep_id, "dep_id")
                except DepExtractionError:
                    continue

                dep_root = self._base_dir / dep_id
                if _safe_rmtree(dep_root):
                    deleted_holder: list[bool] = [False]

                    def _delete_record(
                        records: dict[str, InstalledDepRecord],
                        _dep_id: str = dep_id,
                        _holder: list[bool] = deleted_holder,
                    ) -> None:
                        rec = records.get(_dep_id)
                        if rec is not None and not rec.dependents:
                            del records[_dep_id]
                            _holder[0] = True

                    self._state.mutate(_delete_record)
                    if deleted_holder[0]:
                        removed.append(dep_id)
                else:
                    disk_versions: list[str] = []
                    if dep_root.is_dir():
                        try:
                            disk_versions = [
                                child.name for child in dep_root.iterdir() if child.is_dir()
                            ]
                        except OSError:
                            disk_versions = []

                    def _mark_orphan_pending(
                        records: dict[str, InstalledDepRecord],
                        _dep_id: str = dep_id,
                        _disk_versions: list[str] = disk_versions,
                    ) -> None:
                        rec = records.get(_dep_id)
                        if rec is None or rec.dependents:
                            return
                        for ver in list(rec.installed_versions) + _disk_versions:
                            _add_unique(rec.pending_delete_versions, ver)
                            _add_unique(rec.installed_versions, ver)
                        if rec.active_version:
                            _add_unique(rec.pending_delete_versions, rec.active_version)
                            rec.active_version = ""
                        rec.updated_at = _utc_now_iso()

                    self._state.mutate(_mark_orphan_pending)

        return removed

    def check_updates(self, include_pinned: bool = False) -> list[DepUpdateInfo]:
        """Compare installed active versions against the catalog and report newer releases."""
        updates: list[DepUpdateInfo] = []
        for rec in self._state.load().values():
            if not rec.active_version:
                continue
            spec = self._catalog.get(rec.id)
            if spec is None:
                continue
            if spec.update_policy == "pinned" and not include_pinned:
                continue
            if is_newer_version(spec.version, rec.active_version):
                updates.append(
                    DepUpdateInfo(
                        dep_id=rec.id,
                        current_version=rec.active_version,
                        available_version=spec.version,
                        size_bytes=spec.size_bytes,
                        update_policy=spec.update_policy,
                    )
                )
        return updates

    def update(
        self,
        dep_id: str,
        progress_cb: Callable[[DepProgress], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> Path:
        """Update an already-installed dependency to the latest catalog version."""
        _validate_segment(dep_id, "dep_id")
        rec = self._state.get(dep_id)
        if rec is None or not rec.active_version:
            raise DepNotFoundError(f"Dependency '{dep_id}' is not installed")

        spec = self._catalog.get(dep_id)
        if spec is None:
            raise DepNotFoundError(f"Dependency '{dep_id}' not found in catalog")

        _validate_segment(spec.version, "version")
        if spec.version == rec.active_version:
            existing_dir = self._version_dir(dep_id, rec.active_version)
            if existing_dir.is_dir():
                return existing_dir

        return self._install_or_join(
            spec,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
            flip_active=True,
            keep_old_pending_on_lock=True,
        )

    def sweep_stale(self) -> int:
        """Retry deleting pending version directories and remove orphaned staging entries."""
        cleaned = 0

        with self._inflight_lock:
            active_dep_versions = {
                (t.dep_id, t.version) for t in self._inflight.values()
            }
            active_dep_ids = set(self._inflight.keys())
            active_staging_paths: set[Path] = set()
            for t in self._inflight.values():
                active_staging_paths.add(t.part_path.resolve())
                active_staging_paths.add(t.extract_dir.resolve())

        with self._fs_lock:
            records_snapshot = self._state.load()
            for dep_id, rec in records_snapshot.items():
                removed_versions: list[str] = []
                for ver in list(rec.pending_delete_versions):
                    if ver == rec.active_version or (dep_id, ver) in active_dep_versions:
                        continue
                    try:
                        ver_dir = self._version_dir(dep_id, ver)
                    except DepExtractionError:
                        removed_versions.append(ver)
                        continue
                    if _safe_rmtree(ver_dir):
                        removed_versions.append(ver)
                        cleaned += 1

                if removed_versions:
                    def _prune_versions(
                        records: dict[str, InstalledDepRecord],
                        _dep_id: str = dep_id,
                        _removed: list[str] = removed_versions,
                    ) -> None:
                        cur = records.get(_dep_id)
                        if cur is None:
                            return
                        for ver in _removed:
                            if ver != cur.active_version:
                                _remove_all(cur.pending_delete_versions, ver)
                                _remove_all(cur.installed_versions, ver)
                        cur.updated_at = _utc_now_iso()

                    self._state.mutate(_prune_versions)

                cur_rec = self._state.get(dep_id)
                if (
                    cur_rec is not None
                    and not cur_rec.active_version
                    and not cur_rec.dependents
                    and not cur_rec.pending_delete_versions
                    and dep_id not in active_dep_ids
                ):
                    try:
                        _validate_segment(dep_id, "dep_id")
                        dep_root = self._base_dir / dep_id
                    except DepExtractionError:
                        dep_root = None

                    if dep_root is None or _safe_rmtree(dep_root):
                        def _drop_empty(
                            records: dict[str, InstalledDepRecord],
                            _dep_id: str = dep_id,
                        ) -> None:
                            r = records.get(_dep_id)
                            if (
                                r is not None
                                and not r.active_version
                                and not r.dependents
                                and not r.pending_delete_versions
                            ):
                                del records[_dep_id]

                        self._state.mutate(_drop_empty)

        if self._staging_dir.is_dir():
            try:
                entries = list(self._staging_dir.iterdir())
            except OSError:
                entries = []
            for entry in entries:
                name = entry.name
                if not (name.endswith(".part") or ".extract." in name):
                    continue
                if entry.resolve() in active_staging_paths:
                    continue
                try:
                    if entry.is_dir() and not entry.is_symlink():
                        if _safe_rmtree(entry):
                            cleaned += 1
                    else:
                        entry.unlink()
                        cleaned += 1
                except OSError:
                    continue

        return cleaned

    def is_installed(self, dep_id: str, constraint: str = "*") -> bool:
        """Return True when dep_id is installed on disk and satisfies constraint."""
        try:
            _validate_segment(dep_id, "dep_id")
        except DepExtractionError:
            return False
        rec = self._state.get(dep_id)
        if rec is None or not rec.active_version:
            return False
        try:
            dep_dir = self._version_dir(dep_id, rec.active_version)
        except DepExtractionError:
            return False
        if not dep_dir.is_dir():
            return False
        return satisfies(rec.active_version, constraint)

    def get_dep_dir(self, dep_id: str) -> Path | None:
        """Return the active version directory for dep_id if installed on disk."""
        try:
            _validate_segment(dep_id, "dep_id")
        except DepExtractionError:
            return None
        rec = self._state.get(dep_id)
        if rec is None or not rec.active_version:
            return None
        try:
            dep_dir = self._version_dir(dep_id, rec.active_version)
        except DepExtractionError:
            return None
        return dep_dir if dep_dir.is_dir() else None

    def get_binary(self, dep_id: str, binary_name: str | None = None) -> Path | None:
        """Resolve a dependency binary path safely inside its active version directory."""
        dep_dir = self.get_dep_dir(dep_id)
        if dep_dir is None:
            return None

        spec = self._catalog.get(dep_id)
        if binary_name is not None:
            if spec is not None and binary_name in spec.binaries:
                rel = spec.binaries[binary_name]
            else:
                rel = binary_name
        else:
            if spec is not None and dep_id in spec.binaries:
                rel = spec.binaries[dep_id]
            elif spec is not None and spec.binaries:
                rel = next(iter(spec.binaries.values()))
            else:
                rel = f"{dep_id}.exe"

        try:
            candidate = _validate_relative_path(rel, dep_dir, allow_dir=False)
        except DepExtractionError:
            return None
        return candidate if candidate.is_file() else None

    def estimate_download_size(self, deps: dict[str, str]) -> int:
        """Return total estimated download bytes for deps not already compatibly installed."""
        total = 0
        for dep_id, constraint in deps.items():
            if self.is_installed(dep_id, constraint):
                continue
            spec = self._catalog.get(dep_id)
            if spec is None:
                raise DepNotFoundError(f"Dependency '{dep_id}' not found in catalog")
            if not satisfies(spec.version, constraint):
                raise DepConstraintError(
                    f"Catalog version '{spec.version}' of '{dep_id}' "
                    f"does not satisfy constraint '{constraint}'"
                )
            total += max(0, int(spec.size_bytes or 0))
        return total

    def list_installed(self) -> list[InstalledDepRecord]:
        """Return all installed dependency records from the state store."""
        return list(self._state.load().values())

    def total_disk_usage(self) -> int:
        """Return total bytes stored inside installed dependency directories."""
        if not self._base_dir.is_dir():
            return 0
        total = 0
        try:
            top_entries = list(self._base_dir.iterdir())
        except OSError:
            return 0
        for entry in top_entries:
            if entry.name == _STAGING_DIRNAME or not entry.is_dir() or entry.is_symlink():
                continue
            for root, _dirs, files in os.walk(entry):
                for fname in files:
                    fpath = Path(root) / fname
                    try:
                        if not fpath.is_symlink():
                            total += fpath.stat().st_size
                    except OSError:
                        continue
        return total
