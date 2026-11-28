"""Structured download job model shared by the UI and the download engine."""

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class JobStatus(str, Enum):
    """Lifecycle states for a single download job."""

    QUEUED = "queued"
    DOWNLOADING = "downloading"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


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

    def snapshot(self) -> dict:
        """Thread-safe plain-dict view of the job for signal/slot transport."""
        return {
            "url": self.url,
            "title": self.title,
            "format": self.format,
            "quality": self.quality,
            "output_format": self.output_format,
            "output_dir": self.output_dir,
            "status": self.status.value if isinstance(self.status, JobStatus) else str(self.status),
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

    @property
    def is_terminal(self) -> bool:
        return self.status in (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED)

    def mark_downloading(self, attempt: int = 1) -> None:
        """Transition job into active downloading state for the given attempt."""
        self.status = JobStatus.DOWNLOADING
        self.attempt = max(1, int(attempt))
        self.error = ""
        self.error_code = ""
        self.error_title = ""
        self.error_recommendation = ""
        self.error_action_type = ""

    def mark_processing(self) -> None:
        """Transition job into post-processing state."""
        self.status = JobStatus.PROCESSING

    def mark_completed(self, final_file: str = "", title: str = "", output_dir: str = "") -> None:
        """Finalize job as completed and update resolved artifact metadata."""
        self.status = JobStatus.COMPLETED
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
        self.error = str(error or "")
        self.error_code = str(error_code or "")
        self.error_title = str(error_title or "")
        self.error_recommendation = str(error_recommendation or "")
        self.error_action_type = str(error_action_type or "")

    def mark_cancelled(self, error: str = "Cancelled by user") -> None:
        """Finalize job as cancelled."""
        self.status = JobStatus.CANCELLED
        self.error = str(error or "")
        self.error_code = ""
        self.error_title = ""
        self.error_recommendation = ""
        self.error_action_type = ""


def make_job(url: str, settings: dict, title: str = "") -> DownloadJob:
    """Build a job from the flat settings dict currently produced by the UI."""
    return DownloadJob(
        url=url,
        title=str(title or ""),
        format=str(settings.get("format", "video")),
        quality=str(settings.get("quality", "")),
        output_format=str(settings.get("output_format", "")),
        output_dir=str(settings.get("output_dir", "")),
    )
