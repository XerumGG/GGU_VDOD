"""Structured ring-buffered log storage and filter helpers (Qt-free)."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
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

    def __init__(self, maxlen: int = 2000):
        self._maxlen = max(1, int(maxlen))
        self._entries: deque[LogEntry] = deque(maxlen=self._maxlen)
        self._lock = threading.RLock()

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
