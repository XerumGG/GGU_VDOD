"""PySide6 background workers for instant quick previews and bounded conversion queues."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
import math
import os
from pathlib import Path
import struct
import subprocess
import sys
import threading
import time
from typing import Any
import uuid
import wave

from PySide6.QtCore import QObject, QRunnable, QSize, QThreadPool, Signal
from PySide6.QtGui import QImage, QImageReader

from ..config.paths import get_default_ffmpeg_path, get_default_output_dir
from .adapters import build_default_conversion_graph, extract_video_keyframe_bytes
from .graph import ConversionCancelledError, ConversionGraph, ConversionRoute, TraversionGraph, normalize_ext
from .hardware import detect_compute_devices
from .pipeline import ConversionPipeline
from .probe import FileProbeInfo, probe_file


def resolve_output_path(
    src_path: Path | str,
    dst_ext: str,
    *,
    dest_mode: str = "source",
    custom_dir: Path | str | None = None,
    default_downloads_dir: Path | str | None = None,
) -> Path:
    """Resolve non-destructive output path; never overwrites source or existing files."""
    src = Path(src_path)
    ext_norm = normalize_ext(dst_ext).lower()
    if not ext_norm:
        ext_norm = src.suffix.lstrip(".").lower() or "out"

    mode = (dest_mode or "source").strip().lower()
    if mode == "downloads":
        out_dir = (
            Path(default_downloads_dir)
            if default_downloads_dir
            else Path(get_default_output_dir()) / "Converted"
        )
    elif mode == "custom" and custom_dir:
        out_dir = Path(custom_dir)
    else:
        out_dir = src.parent

    stem = src.stem
    candidate = out_dir / f"{stem}.{ext_norm}"
    src_norm = os.path.normcase(os.path.abspath(str(src)))

    def _conflicts(path: Path) -> bool:
        cand_norm = os.path.normcase(os.path.abspath(str(path)))
        return cand_norm == src_norm or path.exists()

    if not _conflicts(candidate):
        return candidate

    converted_candidate = out_dir / f"{stem} (converted).{ext_norm}"
    if not _conflicts(converted_candidate):
        return converted_candidate

    idx = 2
    while True:
        numbered = out_dir / f"{stem} (converted {idx}).{ext_norm}"
        if not _conflicts(numbered):
            return numbered
        idx += 1


@dataclass
class QuickPreviewResult:
    """Result payload emitted by QuickPreviewRunnable."""

    path: Path
    cache_key: tuple[str, int, int]
    probe: FileProbeInfo
    image: QImage | None = None
    waveform_bars: list[float] = field(default_factory=list)
    text_snippet: str = ""
    preview_kind: str = "generic"
    elapsed_ms: float = 0.0
    from_cache: bool = False
    error: str = ""


class QuickPreviewCache:
    """Thread-safe bounded LRU cache keyed by (path, mtime_ns, size_bytes)."""

    def __init__(self, max_entries: int = 64) -> None:
        self._max_entries = max(1, int(max_entries))
        self._lock = threading.Lock()
        self._store: OrderedDict[tuple[str, int, int], QuickPreviewResult] = OrderedDict()

    @staticmethod
    def make_key(path: Path | str) -> tuple[str, int, int]:
        p = Path(path)
        try:
            st = p.stat()
            return (os.path.normcase(os.path.abspath(str(p))), int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            return (os.path.normcase(os.path.abspath(str(p))), 0, 0)

    def get(self, key: tuple[str, int, int]) -> QuickPreviewResult | None:
        with self._lock:
            item = self._store.get(key)
            if item is None:
                return None
            self._store.move_to_end(key)
            return item

    def put(self, key: tuple[str, int, int], value: QuickPreviewResult) -> None:
        with self._lock:
            self._store[key] = value
            self._store.move_to_end(key)
            while len(self._store) > self._max_entries:
                self._store.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._store)


def _fit_size(orig: QSize, max_w: int, max_h: int) -> QSize:
    w, h = orig.width(), orig.height()
    if w <= 0 or h <= 0:
        return QSize(max_w, max_h)
    scale = min(max_w / w, max_h / h, 1.0)
    return QSize(max(1, int(round(w * scale))), max(1, int(round(h * scale))))


def _load_scaled_thumbnail(path: Path, max_w: int = 312, max_h: int = 176) -> QImage | None:
    reader = QImageReader(str(path))
    reader.setAutoTransform(True)
    orig_size = reader.size()
    if orig_size.isValid():
        reader.setScaledSize(_fit_size(orig_size, max_w, max_h))
    img = reader.read()
    if img.isNull():
        return None
    if img.width() > max_w or img.height() > max_h:
        img = img.scaled(_fit_size(img.size(), max_w, max_h))
    return img


def _samples_to_bars(pcm_bytes: bytes, bar_count: int = 36) -> list[float]:
    sample_count = len(pcm_bytes) // 2
    if sample_count <= 0:
        return []
    samples = struct.unpack(f"<{sample_count}h", pcm_bytes[: sample_count * 2])
    chunk_size = max(1, sample_count // bar_count)
    bars: list[float] = []
    for i in range(bar_count):
        start = i * chunk_size
        end = min(sample_count, start + chunk_size)
        if start >= end:
            bars.append(0.1)
            continue
        peak = max(abs(s) for s in samples[start:end])
        bars.append(round(max(0.08, min(1.0, peak / 32768.0)), 3))
    return bars


def _compute_audio_waveform_bars(
    path: Path,
    ext: str,
    *,
    custom_ffmpeg_path: str = "",
    bar_count: int = 36,
) -> list[float]:
    if ext == "WAV":
        try:
            with wave.open(str(path), "rb") as wf:
                n_frames = wf.getnframes()
                sampwidth = wf.getsampwidth()
                n_channels = wf.getnchannels()
                if n_frames > 0 and sampwidth == 2:
                    raw = wf.readframes(min(n_frames, 240_000))
                    if n_channels > 1:
                        # Take first channel stride
                        step = 2 * n_channels
                        raw = b"".join(raw[i : i + 2] for i in range(0, len(raw) - 1, step))
                    bars = _samples_to_bars(raw, bar_count=bar_count)
                    if bars:
                        return bars
        except Exception:
            pass

    ffmpeg_exe = custom_ffmpeg_path or get_default_ffmpeg_path()
    if ffmpeg_exe and Path(ffmpeg_exe).is_file():
        cmd = [
            ffmpeg_exe,
            "-hide_banner",
            "-loglevel",
            "error",
            "-t",
            "20",
            "-i",
            str(path),
            "-ac",
            "1",
            "-ar",
            "4000",
            "-f",
            "s16le",
            "-",
        ]
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                timeout=4,
                creationflags=creationflags,
            )
            if res.returncode == 0 and res.stdout:
                bars = _samples_to_bars(res.stdout[:320_000], bar_count=bar_count)
                if bars:
                    return bars
        except Exception:
            pass

    # Lightweight deterministic fallback envelope when binary decode is unavailable.
    try:
        with path.open("rb") as fh:
            fh.seek(min(256, max(0, path.stat().st_size // 4)))
            chunk = fh.read(bar_count * 16)
        if chunk:
            step = max(1, len(chunk) // bar_count)
            return [
                round(0.15 + 0.75 * abs(math.sin((chunk[min(len(chunk) - 1, i * step)] / 255.0) * math.pi)), 3)
                for i in range(bar_count)
            ]
    except OSError:
        pass
    return [0.25] * bar_count


class QuickPreviewSignals(QObject):
    """Qt signals emitted by QuickPreviewRunnable."""

    ready = Signal(object)
    failed = Signal(str, str)


class QuickPreviewRunnable(QRunnable):
    """Background runnable producing cached thumbnails, keyframes, audio bars, or 1KB snippets."""

    def __init__(
        self,
        path: Path | str,
        *,
        cache: QuickPreviewCache | None = None,
        max_size: tuple[int, int] = (312, 176),
        custom_ffmpeg_path: str = "",
        cancel_event: threading.Event | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__()
        self.path = Path(path)
        self.cache = cache
        self.max_size = max_size
        self.custom_ffmpeg_path = custom_ffmpeg_path
        self.cancel_event = cancel_event
        self.signals = QuickPreviewSignals(parent)

    def run(self) -> None:
        started = time.perf_counter()
        key = QuickPreviewCache.make_key(self.path)
        if self.cancel_event is not None and self.cancel_event.is_set():
            return

        if self.cache is not None:
            cached = self.cache.get(key)
            if cached is not None:
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                hit = QuickPreviewResult(
                    path=cached.path,
                    cache_key=cached.cache_key,
                    probe=cached.probe,
                    image=cached.image,
                    waveform_bars=list(cached.waveform_bars),
                    text_snippet=cached.text_snippet,
                    preview_kind=cached.preview_kind,
                    elapsed_ms=round(elapsed_ms, 2),
                    from_cache=True,
                    error=cached.error,
                )
                self._emit_ready(hit)
                return

        try:
            probe = probe_file(
                self.path,
                run_ffprobe=True,
                custom_ffmpeg_path=self.custom_ffmpeg_path,
                timeout=6,
            )
            if self.cancel_event is not None and self.cancel_event.is_set():
                return

            image: QImage | None = None
            bars: list[float] = []
            snippet = ""
            kind = "generic"

            if probe.category == "Image" or probe.ext == "SVG":
                image = _load_scaled_thumbnail(self.path, max_w=self.max_size[0], max_h=self.max_size[1])
                kind = "image" if image is not None else ("text" if probe.text_snippet else "generic")
                if image is None and probe.text_snippet:
                    snippet = "\n".join(probe.text_snippet.splitlines()[:4])
            elif probe.category == "Video":
                kind = "video"
                frame_bytes = extract_video_keyframe_bytes(
                    self.path,
                    ffmpeg_path=self.custom_ffmpeg_path,
                    timeout=6,
                )
                if frame_bytes:
                    qimg = QImage.fromData(frame_bytes)
                    if not qimg.isNull():
                        if qimg.width() > self.max_size[0] or qimg.height() > self.max_size[1]:
                            qimg = qimg.scaled(_fit_size(qimg.size(), self.max_size[0], self.max_size[1]))
                        image = qimg
            elif probe.category == "Audio":
                kind = "audio"
                bars = _compute_audio_waveform_bars(
                    self.path,
                    probe.ext,
                    custom_ffmpeg_path=self.custom_ffmpeg_path,
                )
            elif probe.text_snippet:
                kind = "text"
                snippet = "\n".join(probe.text_snippet.splitlines()[:4])
            elif probe.category == "Archive":
                kind = "archive"

            elapsed_ms = (time.perf_counter() - started) * 1000.0
            result = QuickPreviewResult(
                path=self.path,
                cache_key=key,
                probe=probe,
                image=image,
                waveform_bars=bars,
                text_snippet=snippet,
                preview_kind=kind,
                elapsed_ms=round(elapsed_ms, 2),
                from_cache=False,
            )
            if self.cache is not None and self.path.is_file():
                self.cache.put(key, result)
            if self.cancel_event is None or not self.cancel_event.is_set():
                self._emit_ready(result)
        except Exception as exc:
            try:
                self.signals.failed.emit(str(self.path), str(exc))
            except RuntimeError:
                pass

    def _emit_ready(self, result: QuickPreviewResult) -> None:
        try:
            self.signals.ready.emit(result)
        except RuntimeError:
            pass


class DeviceDetectSignals(QObject):
    """Qt signals emitted by DeviceDetectRunnable."""

    ready = Signal(object)
    failed = Signal(str)


class DeviceDetectRunnable(QRunnable):
    """Background runnable probing available GPU/CPU compute devices off the UI thread."""

    def __init__(
        self,
        *,
        ffmpeg_path: str = "",
        force_refresh: bool = False,
        cancel_event: threading.Event | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__()
        self.ffmpeg_path = ffmpeg_path
        self.force_refresh = force_refresh
        self.cancel_event = cancel_event
        self.signals = DeviceDetectSignals(parent)

    def run(self) -> None:
        if self.cancel_event is not None and self.cancel_event.is_set():
            return
        try:
            devices = detect_compute_devices(
                ffmpeg_path=self.ffmpeg_path,
                force_refresh=self.force_refresh,
            )
            if self.cancel_event is not None and self.cancel_event.is_set():
                return
            try:
                self.signals.ready.emit(devices)
            except RuntimeError:
                pass
        except Exception as exc:
            try:
                self.signals.failed.emit(str(exc))
            except RuntimeError:
                pass


@dataclass
class ConversionJob:
    """Mutable job descriptor tracked by ConversionQueueManager."""

    src_path: Path
    dst_path: Path
    src_ext: str
    dst_ext: str
    job_id: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    route: ConversionRoute | None = None
    prefer_engine: str = "auto"
    device_id: str = "auto"
    options: dict[str, Any] = field(default_factory=dict)
    status: str = "queued"
    progress: float = 0.0
    message: str = ""
    error: str = ""
    elapsed_sec: float = 0.0


class _ConversionWorkerRunnable(QRunnable):
    def __init__(
        self,
        manager: ConversionQueueManager,
        graph: ConversionGraph | TraversionGraph,
        job: ConversionJob,
        cancel_event: threading.Event,
        pause_event: threading.Event,
        pipeline: ConversionPipeline | None = None,
    ) -> None:
        super().__init__()
        self._manager = manager
        self._graph = graph
        self._pipeline = pipeline
        self._job = job
        self._cancel_event = cancel_event
        self._pause_event = pause_event

    def run(self) -> None:
        job = self._job
        started = time.perf_counter()
        if self._cancel_event.is_set():
            job.status = "cancelled"
            self._manager._on_worker_finished(job, False, "Cancelled", "cancelled")
            return

        job.status = "converting"
        self._manager._on_worker_started(job)

        def _progress(pct: float, detail: str) -> None:
            job.progress = max(0.0, min(100.0, float(pct)))
            job.message = detail
            self._manager._on_worker_progress(job, job.progress, detail)

        def _log(msg: str) -> None:
            self._manager._on_worker_log(msg)

        opts = dict(job.options)
        opts.setdefault("src_ext", job.src_ext)
        opts.setdefault("dst_ext", job.dst_ext)
        opts.setdefault("device_id", job.device_id or "auto")

        try:
            if self._pipeline is not None:
                out_path = self._pipeline.execute(
                    job.src_path,
                    job.dst_path,
                    src_ext=job.src_ext,
                    dst_ext=job.dst_ext,
                    route=job.route if not isinstance(job.route, ConversionRoute) else None,
                    accelerator=job.device_id or "auto",
                    prefer_engine=job.prefer_engine,
                    options=opts,
                    cancel_event=self._cancel_event,
                    pause_event=self._pause_event,
                    progress_cb=_progress,
                    log_cb=_log,
                )
            else:
                out_path = self._graph.execute_route(
                    job.src_path,
                    job.dst_path,
                    prefer_engine=job.prefer_engine,
                    options=opts,
                    cancel_event=self._cancel_event,
                    pause_event=self._pause_event,
                    progress_cb=_progress,
                    log_cb=_log,
                )
            job.elapsed_sec = round(time.perf_counter() - started, 3)
            job.progress = 100.0
            job.status = "completed"
            job.dst_path = out_path
            self._manager._on_worker_finished(job, True, str(out_path), "completed")
        except ConversionCancelledError as exc:
            job.elapsed_sec = round(time.perf_counter() - started, 3)
            job.status = "cancelled"
            job.error = str(exc)
            self._manager._on_worker_finished(job, False, str(exc), "cancelled")
        except Exception as exc:
            job.elapsed_sec = round(time.perf_counter() - started, 3)
            job.status = "failed"
            job.error = str(exc)
            _log(f"[Error] {job.src_path.name}: {exc}")
            self._manager._on_worker_finished(job, False, str(exc), "failed")


class ConversionQueueManager(QObject):
    """Bounded QThreadPool conversion queue manager with pause/resume/cancel signals."""

    job_started = Signal(str)
    job_progress = Signal(str, float, str)
    job_finished = Signal(str, bool, str, str)
    log_emitted = Signal(str)
    queue_finished = Signal()

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        max_workers: int = 2,
        graph: ConversionGraph | TraversionGraph | None = None,
        pipeline: ConversionPipeline | None = None,
    ) -> None:
        super().__init__(parent)
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(max(1, min(4, int(max_workers))))
        self._graph = graph
        self._pipeline = pipeline
        self._lock = threading.Lock()
        self._jobs: list[ConversionJob] = []
        self._active_ids: set[str] = set()
        self._cancel_event = threading.Event()
        self._pause_event = threading.Event()

    def set_pipeline(self, pipeline: ConversionPipeline | None) -> None:
        self._pipeline = pipeline

    def set_converter(self, converter: Any) -> None:
        """Attach a UniversalConverter (sets both TraversionGraph and ConversionPipeline)."""
        self._graph = getattr(converter, "graph", self._graph)
        self._pipeline = getattr(converter, "pipeline", self._pipeline)

    def _get_graph(self) -> ConversionGraph | TraversionGraph:
        if self._graph is None:
            self._graph = build_default_conversion_graph()
        return self._graph

    def set_graph(self, graph: ConversionGraph | TraversionGraph) -> None:
        self._graph = graph

    def jobs(self) -> list[ConversionJob]:
        with self._lock:
            return list(self._jobs)

    def is_running(self) -> bool:
        with self._lock:
            return bool(self._active_ids)

    def start_jobs(
        self,
        jobs: list[ConversionJob],
        *,
        graph: ConversionGraph | None = None,
        prefer_engine: str | None = None,
        device_id: str | None = None,
        options: dict[str, Any] | None = None,
    ) -> list[ConversionJob]:
        if graph is not None:
            self._graph = graph
        active_graph = self._get_graph()

        with self._lock:
            if not self._active_ids:
                self._cancel_event = threading.Event()
                self._pause_event = threading.Event()
            cancel_ev = self._cancel_event
            pause_ev = self._pause_event

            for job in jobs:
                if prefer_engine is not None:
                    job.prefer_engine = prefer_engine
                if device_id is not None:
                    job.device_id = str(device_id).strip() or "auto"
                if options:
                    merged = dict(options)
                    merged.update(job.options)
                    job.options = merged
                if job.device_id and "device_id" not in job.options:
                    job.options["device_id"] = job.device_id
                elif "device_id" in job.options and job.device_id == "auto":
                    job.device_id = str(job.options["device_id"] or "auto").strip() or "auto"
                if job.route is None:
                    job.route = active_graph.find_route(
                        job.src_ext,
                        job.dst_ext,
                        prefer_engine=job.prefer_engine,
                    )
                job.status = "queued"
                job.progress = 0.0
                job.error = ""
                self._jobs.append(job)
                self._active_ids.add(job.job_id)

        for job in jobs:
            runnable = _ConversionWorkerRunnable(
                self,
                active_graph,
                job,
                cancel_ev,
                pause_ev,
                pipeline=self._pipeline,
            )
            self._pool.start(runnable)

        return list(jobs)

    def pause_all(self) -> None:
        self._pause_event.set()
        with self._lock:
            for job in self._jobs:
                if job.status == "queued":
                    job.status = "paused"
                    self.job_progress.emit(job.job_id, job.progress, "Paused")
        self.log_emitted.emit("[Queue] Paused conversion queue")

    def resume_all(self) -> None:
        self._pause_event.clear()
        with self._lock:
            for job in self._jobs:
                if job.status == "paused":
                    job.status = "queued"
                    self.job_progress.emit(job.job_id, job.progress, "Queued")
        self.log_emitted.emit("[Queue] Resumed conversion queue")

    def cancel_all(self) -> None:
        self._cancel_event.set()
        self._pause_event.clear()
        if self._pipeline is not None:
            self._pipeline.terminate_active_processes()
        self.log_emitted.emit("[Queue] Cancelling active conversions...")

    def clear(self) -> None:
        with self._lock:
            self._jobs = [j for j in self._jobs if j.job_id in self._active_ids]

    def wait_for_done(self, msecs: int = -1) -> bool:
        return self._pool.waitForDone(msecs)

    def _on_worker_started(self, job: ConversionJob) -> None:
        try:
            self.job_started.emit(job.job_id)
        except RuntimeError:
            pass

    def _on_worker_progress(self, job: ConversionJob, pct: float, detail: str) -> None:
        try:
            self.job_progress.emit(job.job_id, pct, detail)
        except RuntimeError:
            pass

    def _on_worker_log(self, msg: str) -> None:
        try:
            self.log_emitted.emit(msg)
        except RuntimeError:
            pass

    def _on_worker_finished(
        self,
        job: ConversionJob,
        success: bool,
        payload: str,
        status: str,
    ) -> None:
        emit_queue_done = False
        with self._lock:
            self._active_ids.discard(job.job_id)
            emit_queue_done = len(self._active_ids) == 0
        try:
            self.job_finished.emit(job.job_id, success, payload, status)
            if emit_queue_done:
                self.queue_finished.emit()
        except RuntimeError:
            pass


__all__ = [
    "ConversionJob",
    "ConversionQueueManager",
    "DeviceDetectRunnable",
    "DeviceDetectSignals",
    "QuickPreviewCache",
    "QuickPreviewResult",
    "QuickPreviewRunnable",
    "QuickPreviewSignals",
    "resolve_output_path",
]
