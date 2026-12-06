"""Structured download job model shared by the UI and the download engine."""

from dataclasses import dataclass, field
from enum import Enum
import uuid


class JobStatus(str, Enum):
    """Lifecycle states for a single download job."""

    QUEUED = "queued"
    DOWNLOADING = "downloading"
    PROCESSING = "processing"
    PAUSED = "paused"
    RETRYING = "retrying"
    COMPLETED = "completed"
    SKIPPED = "skipped"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @classmethod
    def coerce(cls, value, default: "JobStatus | None" = None) -> "JobStatus":
        """Parse a JobStatus from an enum instance or string, falling back safely."""
        if isinstance(value, cls):
            return value
        raw = str(value or "").strip().lower()
        for member in cls:
            if member.value == raw:
                return member
        return default if default is not None else cls.QUEUED


@dataclass
class DownloadJob:
    """Everything known about one queued media item.

    The UI creates jobs; the engine mutates and reports them. Progress fields
    are plain primitives so events can cross thread boundaries cheaply.
    """

    url: str
    title: str = ""
    format: str = "video"  # "video" | "audio"
    quality: str = ""
    output_format: str = ""
    output_dir: str = ""
    status: JobStatus = JobStatus.QUEUED
    error: str = ""
    error_code: str = ""
    error_title: str = ""
    error_recommendation: str = ""
    error_action_type: str = ""
    progress: float = 0.0  # percent 0-100
    speed: str = "0 B/s"
    eta: str = "—"
    transferred: str = "0 B"
    final_file: str = ""
    attempt: int = 0
    extra: dict = field(default_factory=dict)
    status_label: str = ""
    job_id: str = ""

    def __post_init__(self) -> None:
        raw_id = str(self.job_id or "").strip()
        if not raw_id and isinstance(self.extra, dict):
            raw_id = str(self.extra.get("job_id") or "").strip()
        self.job_id = raw_id or uuid.uuid4().hex[:12]

    def snapshot(self) -> dict:
        """Thread-safe plain-dict view of the job for signal/slot transport."""
        return {
            "job_id": self.job_id,
            "url": self.url,
            "title": self.title,
            "format": self.format,
            "quality": self.quality,
            "output_format": self.output_format,
            "output_dir": self.output_dir,
            "status": self.status.value if isinstance(self.status, JobStatus) else str(self.status),
            "status_label": self.status_label,
            "error": self.error,
            "error_code": self.error_code,
            "error_title": self.error_title,
            "error_recommendation": self.error_recommendation,
            "error_action_type": self.error_action_type,
            "progress": self.progress,
            "speed": self.speed,
            "eta": self.eta,
            "transferred": self.transferred,
            "final_file": self.final_file,
            "attempt": self.attempt,
        }

    def to_dict(self) -> dict:
        """Serialize the job (including ``extra``) to a JSON-compatible dict."""
        data = self.snapshot()
        data["extra"] = dict(self.extra) if isinstance(self.extra, dict) else {}
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "DownloadJob":
        """Reconstruct a :class:`DownloadJob` from a serialized dictionary."""
        payload = dict(data or {})
        raw_extra = payload.get("extra")
        extra = dict(raw_extra) if isinstance(raw_extra, dict) else {}
        try:
            progress = float(payload.get("progress", 0.0) or 0.0)
        except (TypeError, ValueError):
            progress = 0.0
        try:
            attempt = int(payload.get("attempt", 0) or 0)
        except (TypeError, ValueError):
            attempt = 0
        raw_job_id = str(payload.get("job_id") or extra.get("job_id") or "").strip()
        return cls(
            url=str(payload.get("url") or ""),
            title=str(payload.get("title") or ""),
            format=str(payload.get("format") or "video"),
            quality=str(payload.get("quality") or ""),
            output_format=str(payload.get("output_format") or ""),
            output_dir=str(payload.get("output_dir") or ""),
            status=JobStatus.coerce(payload.get("status"), default=JobStatus.QUEUED),
            error=str(payload.get("error") or ""),
            error_code=str(payload.get("error_code") or ""),
            error_title=str(payload.get("error_title") or ""),
            error_recommendation=str(payload.get("error_recommendation") or ""),
            error_action_type=str(payload.get("error_action_type") or ""),
            progress=progress,
            speed=str(payload.get("speed") or "0 B/s"),
            eta=str(payload.get("eta") or "—"),
            transferred=str(payload.get("transferred") or "0 B"),
            final_file=str(payload.get("final_file") or ""),
            attempt=attempt,
            extra=extra,
            status_label=str(payload.get("status_label") or ""),
            job_id=raw_job_id,
        )

    @property
    def is_terminal(self) -> bool:
        return self.status in (
            JobStatus.COMPLETED,
            JobStatus.SKIPPED,
            JobStatus.FAILED,
            JobStatus.CANCELLED,
        )

    def mark_downloading(self, attempt: int = 1) -> None:
        """Transition job into active downloading state for the given attempt."""
        self.status = JobStatus.DOWNLOADING
        self.status_label = ""
        self.attempt = max(1, int(attempt))
        self.error = ""
        self.error_code = ""
        self.error_title = ""
        self.error_recommendation = ""
        self.error_action_type = ""

    def mark_processing(self) -> None:
        """Transition job into post-processing state."""
        self.status = JobStatus.PROCESSING

    def mark_paused(self, status_label: str = "Paused") -> None:
        """Transition job into paused state while preserving partial progress."""
        self.status = JobStatus.PAUSED
        self.status_label = str(status_label or "Paused")
        self.speed = "0 B/s"
        self.eta = "—"

    def mark_completed(self, final_file: str = "", title: str = "", output_dir: str = "") -> None:
        """Finalize job as completed and update resolved artifact metadata."""
        self.status = JobStatus.COMPLETED
        self.status_label = ""
        self.progress = 100.0
        self.error = ""
        self.error_code = ""
        self.error_title = ""
        self.error_recommendation = ""
        self.error_action_type = ""
        if title:
            self.title = title
        if output_dir:
            self.output_dir = output_dir
        if final_file:
            self.final_file = final_file

    def mark_skipped(
        self,
        status_label: str = "Skipped (Duplicate)",
        final_file: str = "",
        title: str = "",
        output_dir: str = "",
    ) -> None:
        """Finalize job as skipped due to duplicate policy without re-downloading."""
        self.status = JobStatus.SKIPPED
        self.status_label = str(status_label or "Skipped (Duplicate)")
        self.progress = 100.0
        self.error = ""
        self.error_code = ""
        self.error_title = ""
        self.error_recommendation = ""
        self.error_action_type = ""
        if title:
            self.title = title
        if output_dir:
            self.output_dir = output_dir
        if final_file:
            self.final_file = final_file

    def mark_failed(
        self,
        error: str = "",
        error_code: str = "",
        error_title: str = "",
        error_recommendation: str = "",
        error_action_type: str = "",
    ) -> None:
        """Finalize job as failed while preserving the error message and classified details."""
        self.status = JobStatus.FAILED
        self.status_label = ""
        self.error = str(error or "")
        self.error_code = str(error_code or "")
        self.error_title = str(error_title or "")
        self.error_recommendation = str(error_recommendation or "")
        self.error_action_type = str(error_action_type or "")

    def mark_cancelled(self, error: str = "Cancelled by user") -> None:
        """Finalize job as cancelled."""
        self.status = JobStatus.CANCELLED
        self.status_label = ""
        self.error = str(error or "")
        self.error_code = ""
        self.error_title = ""
        self.error_recommendation = ""
        self.error_action_type = ""


def make_job(url: str, settings: dict, title: str = "", job_id: str = "") -> DownloadJob:
    """Build a job from the flat settings dict currently produced by the UI."""
    return DownloadJob(
        url=url,
        title=str(title or ""),
        format=str(settings.get("format", "video")),
        quality=str(settings.get("quality", "")),
        output_format=str(settings.get("output_format", "")),
        output_dir=str(settings.get("output_dir", "")),
        job_id=str(job_id or ""),
    )
