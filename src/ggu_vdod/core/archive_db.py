"""Pure-Python SQLite archive & queue-snapshot store (zero PySide6 imports).

Tracks completed media downloads for cross-session duplicate detection and
persists crash-safe queue snapshots in SQLite WAL mode.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading

from ..config import paths as _config_paths
from ..download.model import DownloadJob, JobStatus
from .url_utils import clean_url

DUPLICATE_POLICIES: frozenset[str] = frozenset({"skip", "overwrite", "rename", "better_only"})
_UNFINISHED_STATUSES: tuple[str, ...] = ("queued", "downloading", "paused", "retrying")
_AUDIO_ABR_UPGRADE_MARGIN = 16

_CREATE_DOWNLOADED_MEDIA_SQL = """
CREATE TABLE IF NOT EXISTS downloaded_media (
    media_key TEXT PRIMARY KEY,
    extractor TEXT NOT NULL,
    video_id TEXT NOT NULL,
    url TEXT NOT NULL,
    title TEXT NOT NULL,
    file_path TEXT NOT NULL,
    format_id TEXT DEFAULT '',
    height INTEGER DEFAULT 0,
    abr INTEGER DEFAULT 0,
    ext TEXT DEFAULT '',
    filesize_bytes INTEGER DEFAULT 0,
    downloaded_at TEXT NOT NULL
)
"""

_CREATE_QUEUE_SNAPSHOT_SQL = """
CREATE TABLE IF NOT EXISTS queue_snapshot (
    job_id TEXT PRIMARY KEY,
    position INTEGER NOT NULL,
    status TEXT NOT NULL,
    job_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""


@dataclass
class ArchivedRecord:
    """Metadata row describing a previously downloaded media artifact."""

    media_key: str
    extractor: str
    video_id: str
    url: str
    title: str
    file_path: str
    format_id: str = ""
    height: int = 0
    abr: int = 0
    ext: str = ""
    filesize_bytes: int = 0
    downloaded_at: str = ""


@dataclass(frozen=True)
class DuplicateDecision:
    """Pure policy outcome returned by :func:`evaluate_duplicate_policy`."""

    should_download: bool
    action: str  # "download" | "skip" | "overwrite" | "rename" | "upgrade"
    status_text: str = ""
    log_message: str = ""
    resolved_path: Path | None = None
    overwrites: bool = False


def build_media_key(extractor: str | None, video_id: str | None, url: str) -> str:
    """Build a stable media identifier from extractor+id or canonical cleaned URL."""
    ext_clean = str(extractor or "").strip().lower()
    vid_clean = str(video_id or "").strip()
    if ext_clean and vid_clean:
        return f"{ext_clean}:{vid_clean}"
    canonical = clean_url(url) or str(url or "").strip()
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def unique_path(path: Path | str) -> Path:
    """Return a non-existing path by appending `` (2)``, `` (3)``, etc. before extension."""
    target = Path(path)
    if not target.exists():
        return target
    parent = target.parent
    stem = target.stem
    suffix = target.suffix
    counter = 2
    while True:
        candidate = parent / f"{stem} ({counter}){suffix}"
        if not candidate.exists():
            return candidate
        counter += 1


def _paths_equal(first: Path, second: Path) -> bool:
    return os.path.normcase(os.path.abspath(os.fspath(first))) == os.path.normcase(
        os.path.abspath(os.fspath(second))
    )


def evaluate_duplicate_policy(
    policy: str | None,
    existing: ArchivedRecord | None,
    target_path: Path | str | None = None,
    new_height: int = 0,
    new_abr: int = 0,
) -> DuplicateDecision:
    """Evaluate how a download should proceed given an archive record and target path."""
    normalized = str(policy or "skip").strip().lower()
    if normalized not in DUPLICATE_POLICIES:
        normalized = "skip"

    target_p = Path(target_path) if target_path else None
    archived_path = Path(existing.file_path) if (existing and existing.file_path) else None
    archived_exists = bool(archived_path is not None and archived_path.exists())
    target_exists = bool(target_p is not None and target_p.exists())

    if normalized == "skip":
        if archived_exists and existing is not None:
            return DuplicateDecision(
                should_download=False,
                action="skip",
                status_text="Skipped (Duplicate)",
                log_message=f"Skipped (Duplicate): already archived at {existing.file_path}",
                resolved_path=archived_path,
                overwrites=False,
            )
        return DuplicateDecision(
            should_download=True,
            action="download",
            resolved_path=target_p,
            overwrites=False,
        )

    if normalized == "overwrite":
        msg = (
            "Overwriting existing media (duplicate policy: overwrite)"
            if (archived_exists or target_exists)
            else ""
        )
        return DuplicateDecision(
            should_download=True,
            action="overwrite",
            log_message=msg,
            resolved_path=target_p,
            overwrites=True,
        )

    if normalized == "rename":
        if target_p is not None and (
            target_exists
            or (archived_exists and archived_path is not None and _paths_equal(archived_path, target_p))
        ):
            renamed = unique_path(target_p)
            return DuplicateDecision(
                should_download=True,
                action="rename",
                log_message=f"Duplicate found; saving renamed output to {renamed}",
                resolved_path=renamed,
                overwrites=False,
            )
        if target_p is None and archived_exists and archived_path is not None:
            renamed = unique_path(archived_path)
            return DuplicateDecision(
                should_download=True,
                action="rename",
                log_message=f"Duplicate found; saving renamed output to {renamed}",
                resolved_path=renamed,
                overwrites=False,
            )
        return DuplicateDecision(
            should_download=True,
            action="download",
            resolved_path=target_p,
            overwrites=False,
        )

    # normalized == "better_only"
    if archived_exists and existing is not None:
        old_height = int(existing.height or 0)
        old_abr = int(existing.abr or 0)
        inc_height = int(new_height or 0)
        inc_abr = int(new_abr or 0)
        is_upgrade = (inc_height > old_height) or (
            inc_height == old_height and inc_abr > old_abr + _AUDIO_ABR_UPGRADE_MARGIN
        )
        if is_upgrade:
            return DuplicateDecision(
                should_download=True,
                action="upgrade",
                log_message=f"Upgraded from {old_height}p to {inc_height}p",
                resolved_path=target_p,
                overwrites=True,
            )
        return DuplicateDecision(
            should_download=False,
            action="skip",
            status_text="Skipped (Already best quality)",
            log_message=(
                f"Skipped (Already best quality): existing {old_height}p ({old_abr} kbps) "
                f">= incoming {inc_height}p ({inc_abr} kbps)"
            ),
            resolved_path=archived_path,
            overwrites=False,
        )

    return DuplicateDecision(
        should_download=True,
        action="download",
        resolved_path=target_p,
        overwrites=False,
    )


def _should_persist_history() -> bool:
    """Check cache policy lazily so importing archive_db never imports PySide6."""
    try:
        from .cache_policy import get_cache_policy

        return bool(get_cache_policy().should_persist_history())
    except ImportError:
        return True
    except Exception:
        return True


class ArchiveDB:
    """Thread-safe SQLite WAL database for download deduplication and queue snapshots."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        if db_path is None:
            resolved = Path(_config_paths.get_config_dir()) / "archive.db"
        else:
            resolved = Path(db_path)
        self.db_path: Path = resolved
        self._write_lock = threading.RLock()
        self._conn_lock = threading.Lock()
        self._local = threading.local()
        self._connections: list[sqlite3.Connection] = []
        self._closed = False
        self._schema_initialized = False
        self._ephemeral_records: dict[str, ArchivedRecord] = {}
        self._ephemeral_queue: list[tuple[str, str]] = []
        if _should_persist_history():
            self._init_schema()

    def __enter__(self) -> ArchiveDB:
        return self

    def __exit__(self, *_args) -> None:
        self.close()

    def _get_conn(self) -> sqlite3.Connection:
        if self._closed:
            raise RuntimeError("ArchiveDB is closed")
        conn = getattr(self._local, "conn", None)
        if conn is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.db_path), timeout=5.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            with self._conn_lock:
                if self._closed:
                    conn.close()
                    raise RuntimeError("ArchiveDB is closed")
                self._connections.append(conn)
            self._local.conn = conn
        return conn

    def _init_schema(self) -> None:
        with self._write_lock:
            if self._schema_initialized:
                return
            conn = self._get_conn()
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            with conn:
                conn.execute(_CREATE_DOWNLOADED_MEDIA_SQL)
                conn.execute(_CREATE_QUEUE_SNAPSHOT_SQL)
            self._schema_initialized = True

    def clear_ephemeral_state(self) -> None:
        """Clear session-only in-memory tracking used while history persistence is disabled."""
        with self._write_lock:
            self._ephemeral_records.clear()
            self._ephemeral_queue.clear()

    def lookup(self, media_key: str) -> ArchivedRecord | None:
        """Return the archived record for ``media_key``, or ``None`` if absent."""
        key = str(media_key or "").strip()
        if not key:
            return None
        if not _should_persist_history():
            with self._write_lock:
                return self._ephemeral_records.get(key)
        self._init_schema()
        conn = self._get_conn()
        row = conn.execute(
            """
            SELECT media_key, extractor, video_id, url, title, file_path,
                   format_id, height, abr, ext, filesize_bytes, downloaded_at
            FROM downloaded_media
            WHERE media_key = ?
            """,
            (key,),
        ).fetchone()
        if row is None:
            return None
        return ArchivedRecord(
            media_key=str(row["media_key"]),
            extractor=str(row["extractor"]),
            video_id=str(row["video_id"]),
            url=str(row["url"]),
            title=str(row["title"]),
            file_path=str(row["file_path"]),
            format_id=str(row["format_id"] or ""),
            height=int(row["height"] or 0),
            abr=int(row["abr"] or 0),
            ext=str(row["ext"] or ""),
            filesize_bytes=int(row["filesize_bytes"] or 0),
            downloaded_at=str(row["downloaded_at"]),
        )

    def record_download(self, record: ArchivedRecord) -> None:
        """Insert or update a downloaded media record atomically (RAM-only when Private)."""
        downloaded_at = record.downloaded_at.strip() if record.downloaded_at else ""
        if not downloaded_at:
            downloaded_at = datetime.now(timezone.utc).isoformat()
        with self._write_lock:
            if not _should_persist_history():
                self._ephemeral_records[str(record.media_key)] = ArchivedRecord(
                    media_key=str(record.media_key),
                    extractor=str(record.extractor or ""),
                    video_id=str(record.video_id or ""),
                    url=str(record.url or ""),
                    title=str(record.title or ""),
                    file_path=str(record.file_path or ""),
                    format_id=str(record.format_id or ""),
                    height=int(record.height or 0),
                    abr=int(record.abr or 0),
                    ext=str(record.ext or ""),
                    filesize_bytes=int(record.filesize_bytes or 0),
                    downloaded_at=downloaded_at,
                )
                return
            self._init_schema()
            conn = self._get_conn()
            with conn:
                conn.execute(
                    """
                    INSERT INTO downloaded_media (
                        media_key, extractor, video_id, url, title, file_path,
                        format_id, height, abr, ext, filesize_bytes, downloaded_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(media_key) DO UPDATE SET
                        extractor = excluded.extractor,
                        video_id = excluded.video_id,
                        url = excluded.url,
                        title = excluded.title,
                        file_path = excluded.file_path,
                        format_id = excluded.format_id,
                        height = excluded.height,
                        abr = excluded.abr,
                        ext = excluded.ext,
                        filesize_bytes = excluded.filesize_bytes,
                        downloaded_at = excluded.downloaded_at
                    """,
                    (
                        str(record.media_key),
                        str(record.extractor or ""),
                        str(record.video_id or ""),
                        str(record.url or ""),
                        str(record.title or ""),
                        str(record.file_path or ""),
                        str(record.format_id or ""),
                        int(record.height or 0),
                        int(record.abr or 0),
                        str(record.ext or ""),
                        int(record.filesize_bytes or 0),
                        downloaded_at,
                    ),
                )

    def save_queue_snapshot(self, jobs: list[DownloadJob]) -> None:
        """Replace the persisted queue snapshot in a single atomic transaction."""
        now = datetime.now(timezone.utc).isoformat()
        rows: list[tuple[str, int, str, str, str]] = []
        seen_ids: set[str] = set()
        for position, job in enumerate(jobs):
            payload = job.to_dict() if hasattr(job, "to_dict") else job.snapshot()
            status_str = str(payload.get("status") or JobStatus.QUEUED.value).strip().lower()
            extra = payload.get("extra") if isinstance(payload.get("extra"), dict) else {}
            raw_id = str(payload.get("job_id") or extra.get("job_id") or payload.get("url") or f"job-{position}")
            job_id = raw_id if raw_id not in seen_ids else f"{raw_id}#{position}"
            seen_ids.add(job_id)
            rows.append((
                job_id,
                position,
                status_str,
                json.dumps(payload, ensure_ascii=False),
                now,
            ))

        with self._write_lock:
            if not _should_persist_history():
                self._ephemeral_queue = [(row[2], row[3]) for row in rows]
                return
            self._init_schema()
            conn = self._get_conn()
            with conn:
                conn.execute("DELETE FROM queue_snapshot")
                if rows:
                    conn.executemany(
                        """
                        INSERT INTO queue_snapshot (
                            job_id, position, status, job_json, updated_at
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
                        rows,
                    )

    def load_unfinished_queue(self) -> list[DownloadJob]:
        """Load unfinished queue jobs ordered by position, resetting active items to queued."""
        if not _should_persist_history():
            with self._write_lock:
                rows = [
                    {"status": status_str, "job_json": job_json}
                    for status_str, job_json in self._ephemeral_queue
                    if status_str in _UNFINISHED_STATUSES
                ]
        else:
            self._init_schema()
            conn = self._get_conn()
            placeholders = ", ".join("?" for _ in _UNFINISHED_STATUSES)
            rows = conn.execute(
                f"""
                SELECT status, job_json
                FROM queue_snapshot
                WHERE status IN ({placeholders})
                ORDER BY position ASC
                """,
                _UNFINISHED_STATUSES,
            ).fetchall()
        restored: list[DownloadJob] = []
        for row in rows:
            data = json.loads(row["job_json"])
            if str(row["status"]).strip().lower() == JobStatus.DOWNLOADING.value:
                data["status"] = JobStatus.QUEUED.value
            job = DownloadJob.from_dict(data)
            if job.status == JobStatus.DOWNLOADING:
                job.status = JobStatus.QUEUED
            restored.append(job)
        return restored

    def clear_queue_snapshot(self) -> None:
        """Delete all rows from the persisted queue snapshot."""
        with self._write_lock:
            if not _should_persist_history():
                self._ephemeral_queue.clear()
                return
            self._init_schema()
            conn = self._get_conn()
            with conn:
                conn.execute("DELETE FROM queue_snapshot")

    def close(self) -> None:
        """Close all SQLite connections opened by this instance."""
        with self._write_lock, self._conn_lock:
            self._closed = True
            conns = list(self._connections)
            self._connections.clear()
            self._local = threading.local()
        for conn in conns:
            try:
                conn.close()
            except sqlite3.Error:
                pass
