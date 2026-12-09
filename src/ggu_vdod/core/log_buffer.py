"""Structured ring-buffered log storage and filter helpers (Qt-free)."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import logging
from pathlib import Path
import re
import threading
import time
from typing import Literal

LogLevel = Literal["INFO", "DETAIL", "WARN", "ERROR"]
LogFilterMode = Literal["all", "simple", "details", "errors"]

VALID_LOG_LEVELS: frozenset[str] = frozenset({"INFO", "DETAIL", "WARN", "ERROR"})
VALID_FILTER_MODES: frozenset[str] = frozenset({"all", "simple", "details", "errors"})

_DETAIL_PREFIXES = (
    "[detail]",
    "[debug]",
    "[download]",
    "[ffmpeg]",
    "[merger]",
    "[extractaudio]",
    "[metadata]",
    "[embedthumbnail]",
    "[sponsorblock]",
    "[modifychapters]",
    "[splitchapters]",
    "[youtube]",
    "[generic]",
    "[info]",
)

_HIGH_LEVEL_LIFECYCLE_RE = re.compile(
    r"(?:\b(started|completed|skipped|cancelled|canceled)\b|^===\s*starting download|\[finished\]|\[success\]|\[notice\]|\[update\]|new link list ready|cleaned links)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class LogEntry:
    """Single log line stored inside :class:`LogBuffer`."""

    timestamp: str
    level: LogLevel
    text: str


def classify_log_level(text: str, explicit_level: LogLevel | None = None) -> LogLevel:
    """Classify a log line into ``INFO``, ``DETAIL``, ``WARN``, or ``ERROR``."""
    if explicit_level in VALID_LOG_LEVELS:
        return explicit_level

    stripped = str(text or "").strip()
    lower = stripped.lower()
    if not stripped:
        return "INFO"

    if (
        lower.startswith("[error]")
        or lower.startswith("error:")
        or lower.startswith("[critical]")
        or "traceback (most recent call last)" in lower
    ):
        return "ERROR"

    if (
        lower.startswith("[warning]")
        or lower.startswith("[warn]")
        or lower.startswith("warning:")
        or lower.startswith("warn:")
    ):
        return "WARN"

    if lower.startswith("[detail]") or lower.startswith("[debug]"):
        return "DETAIL"

    # Explicit yt-dlp / FFmpeg verbose markers and format tables
    if lower.startswith("format_id |") or lower.startswith("available formats ("):
        return "DETAIL"
    if any(
        tag in lower
        for tag in (
            "[download]",
            "[ffmpeg]",
            "[merger]",
            "[extractaudio]",
            "[sponsorblock]",
            "[modifychapters]",
            "[splitchapters]",
            "[youtube]",
            "[ydl]",
        )
    ):
        if _HIGH_LEVEL_LIFECYCLE_RE.search(stripped) and not lower.startswith("[download]"):
            return "INFO"
        return "DETAIL"

    if lower.startswith("[info]"):
        body = stripped[6:].strip()
        body_lower = body.lower()
        if any(
            token in body_lower
            for token in (
                "using ffmpeg",
                "downloading fragment",
                "fetching exact format",
                "video timestamp cutter",
                "playlist pre-check",
                "scheduled 24-hr",
                "performing scheduled",
            )
        ):
            return "DETAIL"
        if _HIGH_LEVEL_LIFECYCLE_RE.search(body) or any(
            word in body_lower
            for word in (
                "queue",
                "imported",
                "pasted",
                "duplicate",
                "saved",
                "wiped",
                "restart",
                "audio error",
                "minimize to tray",
                "tray completion",
                "prevent system sleep",
                "smart clipboard",
                "developer mode",
                "ui zoom",
                "cancellation requested",
                "item cancelled",
                "new link list",
            )
        ):
            return "INFO"
        return "DETAIL"

    if _HIGH_LEVEL_LIFECYCLE_RE.search(stripped):
        return "INFO"

    if lower.startswith("[") and any(lower.startswith(prefix) for prefix in _DETAIL_PREFIXES):
        return "DETAIL"

    return "INFO"


def matches_filter_mode(entry: LogEntry, mode: str) -> bool:
    """Return True if *entry* should be visible under *mode*."""
    normalized = str(mode or "all").strip().lower()
    if normalized == "simple":
        return entry.level == "INFO"
    if normalized == "details":
        return entry.level == "DETAIL"
    if normalized == "errors":
        return entry.level in ("WARN", "ERROR")
    return True


class LogBuffer:
    """Thread-safe bounded ring buffer of structured :class:`LogEntry` items."""

    def __init__(self, maxlen: int = 2000, log_file: str | Path | None = None):
        self._maxlen = max(1, int(maxlen))
        self._entries: deque[LogEntry] = deque(maxlen=self._maxlen)
        self._lock = threading.RLock()
        self._log_file = Path(log_file) if log_file is not None else None

    @property
    def maxlen(self) -> int:
        return self._maxlen

    def append(
        self,
        text: str,
        level: LogLevel | None = None,
        timestamp: str | None = None,
    ) -> list[LogEntry]:
        """Split multi-line text into classified entries and append them."""
        raw = str(text or "")
        lines = [line for line in raw.splitlines() if line.strip()]
        if not lines:
            return []

        stamp = timestamp or time.strftime("%H:%M:%S")
        added: list[LogEntry] = []
        with self._lock:
            for line in lines:
                resolved_level = classify_log_level(line, explicit_level=level)
                entry = LogEntry(timestamp=stamp, level=resolved_level, text=line)
                self._entries.append(entry)
                added.append(entry)
            target_file = self._log_file

        if target_file is not None and should_persist_logs():
            try:
                target_file.parent.mkdir(parents=True, exist_ok=True)
                with target_file.open("a", encoding="utf-8") as fh:
                    for entry in added:
                        fh.write(f"[{entry.timestamp}] [{entry.level}] {entry.text}\n")
            except OSError:
                pass
        return added

    def entries(self) -> list[LogEntry]:
        with self._lock:
            return list(self._entries)

    def filter(self, mode: LogFilterMode | str = "all") -> list[LogEntry]:
        with self._lock:
            return [entry for entry in self._entries if matches_filter_mode(entry, mode)]

    def render(self, mode: LogFilterMode | str = "all") -> str:
        """Render matching entries as newline-joined display text."""
        filtered = self.filter(mode)
        return "\n".join(entry.text for entry in filtered)

    def count(self, mode: LogFilterMode | str = "all") -> int:
        return len(self.filter(mode))

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


def should_persist_logs() -> bool:
    """Return True when disk logging is permitted by the active cache policy."""
    from .cache_policy import get_cache_policy

    return get_cache_policy().should_persist_logs()


def get_default_log_file_path() -> Path:
    """Return the Normal Mode disk log file path without creating directories."""
    from .cache_policy import get_cache_policy

    return get_cache_policy().get_app_cache_dir() / "logs" / "ggu_vdod.log"


_ACTIVE_CONTROLLERS_LOCK = threading.Lock()
_ACTIVE_CONTROLLERS: list[PolicyLogFileController] = []


class PolicyLogFileController:
    """Attach or detach a ``logging.FileHandler`` in sync with cache policy mode."""

    def __init__(
        self,
        target_logger: logging.Logger | str | None = None,
        log_path: str | Path | None = None,
        *,
        level: int = logging.INFO,
        formatter: logging.Formatter | None = None,
        policy=None,
    ) -> None:
        from .cache_policy import get_cache_policy

        self._lock = threading.RLock()
        if isinstance(target_logger, logging.Logger):
            self._logger = target_logger
        else:
            self._logger = logging.getLogger(target_logger or "ggu_vdod")
        self._explicit_log_path = Path(log_path) if log_path is not None else None
        self._level = int(level)
        self._formatter = formatter or logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
        )
        self._policy = policy if policy is not None else get_cache_policy()
        self._handler: logging.FileHandler | None = None
        self._closed = False

        self._policy.mode_changed.connect(self._on_mode_changed)
        with _ACTIVE_CONTROLLERS_LOCK:
            _ACTIVE_CONTROLLERS.append(self)
        self.sync()

    @property
    def is_attached(self) -> bool:
        with self._lock:
            return self._handler is not None

    @property
    def handler(self) -> logging.FileHandler | None:
        with self._lock:
            return self._handler

    def _resolve_log_path(self) -> Path:
        if self._explicit_log_path is not None:
            return self._explicit_log_path
        return self._policy.get_app_cache_dir() / "logs" / "ggu_vdod.log"

    def _on_mode_changed(self, _mode=None) -> None:
        self.sync()

    def sync(self) -> None:
        """Attach FileHandler in Normal Mode; detach and close it in Private Mode."""
        with self._lock:
            if self._closed:
                return
            if self._policy.should_persist_logs():
                if self._handler is None:
                    log_path = self._resolve_log_path()
                    log_path.parent.mkdir(parents=True, exist_ok=True)
                    handler = logging.FileHandler(log_path, encoding="utf-8")
                    handler.setLevel(self._level)
                    handler.setFormatter(self._formatter)
                    self._logger.addHandler(handler)
                    self._handler = handler
            else:
                self._detach_locked()

    def _detach_locked(self) -> None:
        handler = self._handler
        self._handler = None
        if handler is None:
            return
        try:
            self._logger.removeHandler(handler)
        except Exception:
            pass
        try:
            handler.flush()
        except Exception:
            pass
        try:
            handler.close()
        except Exception:
            pass

    def close(self) -> None:
        """Detach any active FileHandler and unsubscribe from mode changes."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._detach_locked()
        try:
            self._policy.mode_changed.disconnect(self._on_mode_changed)
        except Exception:
            pass
        with _ACTIVE_CONTROLLERS_LOCK:
            if self in _ACTIVE_CONTROLLERS:
                _ACTIVE_CONTROLLERS.remove(self)


def attach_policy_file_handler(
    target_logger: logging.Logger | str | None = None,
    log_path: str | Path | None = None,
    *,
    level: int = logging.INFO,
    formatter: logging.Formatter | None = None,
    policy=None,
) -> PolicyLogFileController:
    """Create and register a policy-aware ``logging.FileHandler`` controller."""
    return PolicyLogFileController(
        target_logger=target_logger,
        log_path=log_path,
        level=level,
        formatter=formatter,
        policy=policy,
    )


def detach_policy_file_handlers() -> None:
    """Close and detach all registered :class:`PolicyLogFileController` instances."""
    with _ACTIVE_CONTROLLERS_LOCK:
        controllers = list(_ACTIVE_CONTROLLERS)
    for controller in controllers:
        controller.close()
