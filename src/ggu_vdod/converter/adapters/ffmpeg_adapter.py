"""FFmpeg & FFprobe adapter for media remuxing, transcoding, GIF creation, and keyframe extraction."""

from __future__ import annotations

from collections import deque
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time
from typing import Any, Sequence

from ...config.paths import get_default_ffmpeg_path
from ...services.probe import get_ffprobe_binary_path
from ..graph import ConversionCancelledError, ConversionEdge, ConversionError, ConversionGraph, normalize_ext
from ..hardware import (
    ComputeDevice,
    detect_compute_devices,
    get_cached_compute_devices,
    resolve_compute_device,
)
from ..probe import probe_file

_VIDEO_TARGETS = ("MP4", "MKV", "WEBM", "MOV")
_VIDEO_SOURCES = _VIDEO_TARGETS + ("AVI", "FLV", "WMV", "TS", "M4V", "MPEG", "3GP", "OGV")
_AUDIO_TARGETS = ("MP3", "WAV", "FLAC", "OPUS")
_AUDIO_SOURCES = _AUDIO_TARGETS + ("AAC", "M4A", "OGG", "WMA", "AIFF", "ALAC")
_IMAGE_FFMPEG_SOURCES = ("PNG", "JPG", "WEBP", "BMP", "TIFF")
_IMAGE_FFMPEG_TARGETS = ("PNG", "JPG", "WEBP")

_COMPATIBLE_VIDEO_CODECS: dict[str, frozenset[str]] = {
    "MP4": frozenset({"H264", "HEVC", "H265", "AV1", "MPEG4"}),
    "MOV": frozenset({"H264", "HEVC", "H265", "PRORES", "MPEG4"}),
    "MKV": frozenset({"H264", "HEVC", "H265", "VP8", "VP9", "AV1", "MPEG4", "THEORA"}),
    "WEBM": frozenset({"VP8", "VP9", "AV1"}),
}

_COMPATIBLE_AUDIO_CODECS: dict[str, frozenset[str]] = {
    "MP4": frozenset({"AAC", "MP3", "ALAC", "AC3", "EAC3"}),
    "MOV": frozenset({"AAC", "MP3", "ALAC", "PCM_S16LE", "PCM_S24LE"}),
    "MKV": frozenset({"AAC", "MP3", "OPUS", "VORBIS", "FLAC", "AC3", "EAC3", "PCM_S16LE", "PCM_S24LE", "DTS"}),
    "WEBM": frozenset({"OPUS", "VORBIS"}),
}

_ACTIVE_PIDS_LOCK = threading.Lock()
_ACTIVE_FFMPEG_PIDS: set[int] = set()

_OUT_TIME_HMS_RE = re.compile(r"^(\d+):(\d{2}):(\d+(?:\.\d+)?)$")


def get_active_ffmpeg_pids() -> frozenset[int]:
    """Return currently active FFmpeg subprocess PIDs spawned by this adapter."""
    with _ACTIVE_PIDS_LOCK:
        return frozenset(_ACTIVE_FFMPEG_PIDS)


def _track_pid(pid: int) -> None:
    if pid > 0:
        with _ACTIVE_PIDS_LOCK:
            _ACTIVE_FFMPEG_PIDS.add(pid)
    try:
        from ...download.engine import register_ffmpeg_pid

        register_ffmpeg_pid(pid)
    except Exception:
        pass


def _untrack_pid(pid: int) -> None:
    with _ACTIVE_PIDS_LOCK:
        _ACTIVE_FFMPEG_PIDS.discard(pid)
    try:
        from ...download.engine import unregister_ffmpeg_pid

        unregister_ffmpeg_pid(pid)
    except Exception:
        pass


def _resolve_ffmpeg_exe(custom_path: str = "") -> str:
    if custom_path:
        p = Path(custom_path)
        if p.is_file():
            return str(p)
        candidate = p / ("ffmpeg.exe" if sys.platform == "win32" else "ffmpeg")
        if candidate.is_file():
            return str(candidate)
    exe = get_default_ffmpeg_path()
    if exe and Path(exe).is_file():
        return str(exe)
    raise ConversionError("FFmpeg binary not found")


def _parse_hms(value: str) -> float | None:
    match = _OUT_TIME_HMS_RE.match(value.strip())
    if not match:
        return None
    hrs, mins, secs = int(match.group(1)), int(match.group(2)), float(match.group(3))
    return hrs * 3600.0 + mins * 60.0 + secs


def parse_ffmpeg_progress_line(line: str, duration_sec: float = 0.0) -> tuple[float | None, bool]:
    """Parse one FFmpeg `-progress pipe:1` line into (fraction_0_to_1, is_end)."""
    text = line.strip()
    if not text or "=" not in text:
        return None, False
    key, val = text.split("=", 1)
    key = key.strip()
    val = val.strip()

    if key == "progress":
        return (1.0, True) if val.lower() == "end" else (None, False)

    if duration_sec <= 0:
        return None, False

    elapsed_sec: float | None = None
    if key == "out_time_us":
        try:
            us = int(val)
            if us >= 0:
                elapsed_sec = us / 1_000_000.0
        except ValueError:
            elapsed_sec = None
    elif key == "out_time_ms":
        try:
            # FFmpeg's -progress out_time_ms field is emitted in microseconds.
            us = int(val)
            if us >= 0:
                elapsed_sec = us / 1_000_000.0
        except ValueError:
            elapsed_sec = None
    elif key == "out_time":
        elapsed_sec = _parse_hms(val)

    if elapsed_sec is None:
        return None, False
    return max(0.0, min(0.99, elapsed_sec / duration_sec)), False


def _probe_codecs_and_duration(
    src_path: Path,
    *,
    ffmpeg_path: str = "",
) -> tuple[float, str, str]:
    """Return (duration_sec, video_codec, audio_codec) via FFprobe when available."""
    ffprobe_exe = get_ffprobe_binary_path(ffmpeg_path)
    if not ffprobe_exe:
        return 0.0, "", ""
    cmd = [
        ffprobe_exe,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(src_path),
    ]
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            creationflags=creationflags,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return 0.0, "", ""
        import json

        data = json.loads(res.stdout)
        fmt = data.get("format") or {}
        try:
            duration = max(0.0, float(fmt.get("duration") or 0.0))
        except (TypeError, ValueError):
            duration = 0.0
        v_codec = ""
        a_codec = ""
        for st in data.get("streams") or []:
            if not isinstance(st, dict):
                continue
            ctype = st.get("codec_type")
            if ctype == "video" and not v_codec:
                disp = st.get("disposition") or {}
                if isinstance(disp, dict) and disp.get("attached_pic"):
                    continue
                v_codec = str(st.get("codec_name") or "").upper()
            elif ctype == "audio" and not a_codec:
                a_codec = str(st.get("codec_name") or "").upper()
        return duration, v_codec, a_codec
    except Exception:
        return 0.0, "", ""


def _terminate_process(proc: subprocess.Popen[str]) -> None:
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=1.5)
    except Exception:
        pass


def _run_ffmpeg_command(
    cmd: list[str],
    *,
    duration_sec: float,
    cancel_event: threading.Event | None = None,
    progress_cb=None,
    log_cb=None,
) -> None:
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        creationflags=creationflags,
    )
    _track_pid(proc.pid)

    stderr_tail: deque[str] = deque(maxlen=25)
    line_queue: queue.Queue[str | None] = queue.Queue()

    def _drain_stdout() -> None:
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                line_queue.put(line)
        finally:
            line_queue.put(None)

    def _drain_stderr() -> None:
        try:
            assert proc.stderr is not None
            for line in proc.stderr:
                stripped = line.strip()
                if stripped:
                    stderr_tail.append(stripped)
        except Exception:
            pass

    t_out = threading.Thread(target=_drain_stdout, daemon=True)
    t_err = threading.Thread(target=_drain_stderr, daemon=True)
    t_out.start()
    t_err.start()

    eof_seen = False
    try:
        while not eof_seen or proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                _terminate_process(proc)
                raise ConversionCancelledError("FFmpeg conversion cancelled")

            try:
                line = line_queue.get(timeout=0.08)
            except queue.Empty:
                continue

            if line is None:
                eof_seen = True
                if proc.poll() is not None:
                    break
                continue

            frac, is_end = parse_ffmpeg_progress_line(line, duration_sec=duration_sec)
            if frac is not None and progress_cb is not None:
                progress_cb(frac)
            if is_end and proc.poll() is not None:
                break

        returncode = proc.wait()
        t_out.join(timeout=1.0)
        t_err.join(timeout=1.0)
        if cancel_event is not None and cancel_event.is_set():
            raise ConversionCancelledError("FFmpeg conversion cancelled")
        if returncode != 0:
            err_detail = " | ".join(stderr_tail) or f"FFmpeg exited with code {returncode}"
            if log_cb is not None:
                log_cb(f"[FFmpeg Error] {err_detail}")
            raise ConversionError(err_detail)
    finally:
        _untrack_pid(proc.pid)


def _video_encode_args(dst_ext: str) -> list[str]:
    if dst_ext == "WEBM":
        return ["-c:v", "libvpx-vp9", "-crf", "30", "-b:v", "0", "-c:a", "libopus", "-b:a", "128k"]
    if dst_ext in {"MP4", "MOV"}:
        return [
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "21",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
        ]
    return ["-c:v", "libx264", "-preset", "medium", "-crf", "21", "-c:a", "aac", "-b:a", "192k"]


def _resolve_codec_family(dst_ext: str, video_codec: str = "") -> str:
    vc = (video_codec or "").strip().lower()
    if dst_ext == "WEBM":
        if "av1" in vc:
            return "av1"
        return "vp9"
    if "hevc" in vc or "h265" in vc or "h.265" in vc or "265" in vc:
        return "hevc"
    if "av1" in vc:
        return "av1"
    return "h264"


def build_video_encode_args(
    dst_ext: str,
    *,
    device: ComputeDevice | None = None,
    video_codec: str = "",
) -> tuple[list[str], list[str], bool]:
    """Return (input_hwaccel_args, output_encode_args, uses_hardware) for dst_ext."""
    if device is None or device.backend in {"cpu", "auto"}:
        return [], _video_encode_args(dst_ext), False

    if dst_ext == "WEBM":
        preferred = _resolve_codec_family(dst_ext, video_codec)
        hw_enc = device.encoders.get(preferred) or device.encoders.get("vp9") or device.encoders.get("av1")
        if not hw_enc:
            return [], _video_encode_args(dst_ext), False
    else:
        family = _resolve_codec_family(dst_ext, video_codec)
        hw_enc = device.encoders.get(family)
        if not hw_enc and family != "h264" and (not video_codec or video_codec.strip().lower() == "auto"):
            hw_enc = device.encoders.get("h264")
        if not hw_enc:
            return [], _video_encode_args(dst_ext), False

    out_args: list[str] = ["-c:v", hw_enc, *device.encoder_args]
    if device.backend == "nvenc":
        out_args += ["-preset", "p4", "-cq", "23", "-pix_fmt", "yuv420p"]
    elif device.backend == "qsv":
        out_args += ["-preset", "medium", "-global_quality", "23"]
    elif device.backend == "amf":
        out_args += ["-quality", "balanced", "-rc", "cqp", "-qp_i", "22", "-qp_p", "22"]
    elif device.backend == "vaapi":
        out_args += ["-vf", "format=nv12,hwupload", "-qp", "23"]
    elif device.backend == "videotoolbox":
        out_args += ["-b:v", "5M", "-pix_fmt", "yuv420p"]

    if dst_ext == "WEBM":
        out_args += ["-c:a", "libopus", "-b:a", "128k"]
    elif dst_ext in {"MP4", "MOV"}:
        out_args += ["-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart"]
    else:
        out_args += ["-c:a", "aac", "-b:a", "192k"]

    return list(device.hwaccel_args), out_args, True


def _resolve_device_for_options(options: dict[str, Any], custom_ffmpeg: str) -> ComputeDevice:
    explicit = options.get("device")
    if isinstance(explicit, ComputeDevice):
        return explicit
    device_id = str(options.get("device_id") or "auto").strip() or "auto"
    if device_id.lower() in {"cpu", "software"}:
        return resolve_compute_device("cpu", ())
    devices = get_cached_compute_devices()
    if not devices:
        devices = detect_compute_devices(ffmpeg_path=custom_ffmpeg)
    return resolve_compute_device(device_id, devices)


def _build_ffmpeg_base_cmd(
    ffmpeg_exe: str,
    src_path: Path,
    *,
    hwaccel_args: Sequence[str] = (),
) -> list[str]:
    return [
        ffmpeg_exe,
        "-hide_banner",
        "-y",
        "-progress",
        "pipe:1",
        "-nostats",
        *hwaccel_args,
        "-i",
        str(src_path),
    ]


def _merge_video_filter(output_args: list[str], extra_vf: str) -> list[str]:
    if not extra_vf:
        return list(output_args)
    merged: list[str] = []
    idx = 0
    vf_merged = False
    while idx < len(output_args):
        if output_args[idx] == "-vf" and idx + 1 < len(output_args):
            merged.extend(["-vf", f"{extra_vf},{output_args[idx + 1]}"])
            vf_merged = True
            idx += 2
        else:
            merged.append(output_args[idx])
            idx += 1
    if not vf_merged:
        merged = ["-vf", extra_vf] + merged
    return merged


def _audio_encode_args(dst_ext: str) -> list[str]:
    if dst_ext == "MP3":
        return ["-vn", "-c:a", "libmp3lame", "-b:a", "320k"]
    if dst_ext == "WAV":
        return ["-vn", "-c:a", "pcm_s16le"]
    if dst_ext == "FLAC":
        return ["-vn", "-c:a", "flac"]
    if dst_ext == "OPUS":
        return ["-vn", "-c:a", "libopus", "-b:a", "160k"]
    raise ConversionError(f"Unsupported FFmpeg audio target: {dst_ext}")


def _can_stream_copy(src_ext: str, dst_ext: str, v_codec: str, a_codec: str, *, is_audio_only: bool) -> bool:
    if src_ext == dst_ext and not is_audio_only:
        return True
    if is_audio_only:
        return src_ext == dst_ext and a_codec in {"MP3", "PCM_S16LE", "FLAC", "OPUS"}
    if dst_ext not in _COMPATIBLE_VIDEO_CODECS:
        return False
    v_ok = not v_codec or v_codec in _COMPATIBLE_VIDEO_CODECS[dst_ext]
    a_ok = not a_codec or a_codec in _COMPATIBLE_AUDIO_CODECS[dst_ext]
    return v_ok and a_ok


def extract_video_keyframe_bytes(
    path: str | Path,
    ffmpeg_path: str = "",
    *,
    timeout: int = 8,
) -> bytes:
    """Extract a single scaled PNG/JPEG keyframe from a video file without disk temps."""
    src = Path(path)
    if not src.is_file():
        return b""
    try:
        ffmpeg_exe = _resolve_ffmpeg_exe(ffmpeg_path)
    except ConversionError:
        return b""

    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    for seek in ("00:00:01", "00:00:00"):
        cmd = [
            ffmpeg_exe,
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            seek,
            "-i",
            str(src),
            "-frames:v",
            "1",
            "-vf",
            "scale=320:-1",
            "-f",
            "image2pipe",
            "-",
        ]
        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                timeout=timeout,
                creationflags=creationflags,
            )
            if res.returncode == 0 and res.stdout:
                return res.stdout
        except Exception:
            continue
    return b""


def _ffmpeg_convert_handler(src_path: Path, dst_path: Path, options: dict[str, Any]) -> Path:
    src_ext = normalize_ext(options.get("_src_ext") or src_path.suffix)
    dst_ext = normalize_ext(options.get("_dst_ext") or dst_path.suffix)
    custom_ffmpeg = str(options.get("ffmpeg_path") or "")
    ffmpeg_exe = _resolve_ffmpeg_exe(custom_ffmpeg)
    cancel_event = options.get("_cancel_event")
    progress_cb = options.get("_progress_cb")
    log_cb = options.get("_log_cb")

    duration_sec = float(options.get("duration_sec") or 0.0)
    probed_dur, v_codec, a_codec = _probe_codecs_and_duration(src_path, ffmpeg_path=custom_ffmpeg)
    if duration_sec <= 0 and probed_dur > 0:
        duration_sec = probed_dur

    if duration_sec <= 0 and src_ext in {"GIF", "PNG", "JPG", "WEBP", "BMP", "TIFF"}:
        # Image/GIF fallback probe gives clean progress when duration is unspecified.
        info = probe_file(src_path, run_ffprobe=False)
        duration_sec = info.duration_sec

    base_prefix = _build_ffmpeg_base_cmd(ffmpeg_exe, src_path)

    if dst_ext == "GIF":
        # Palette-free crisp Lanczos GIF encoding in single command via split/palettegen.
        vf = (
            "fps=15,scale='min(480,iw)':-1:flags=lanczos,"
            "split[s0][s1];[s0]palettegen=stats_mode=diff[p];[s1][p]paletteuse=dither=bayer"
        )
        cmd = base_prefix + ["-vf", vf, "-loop", "0", str(dst_path)]
        _run_ffmpeg_command(
            cmd,
            duration_sec=duration_sec,
            cancel_event=cancel_event,
            progress_cb=progress_cb,
            log_cb=log_cb,
        )
        return dst_path

    if src_ext == "GIF" and dst_ext in _VIDEO_TARGETS:
        device = _resolve_device_for_options(options, custom_ffmpeg)
        video_codec = str(options.get("video_codec") or "")
        hw_in_args, out_args, uses_hw = build_video_encode_args(
            dst_ext,
            device=device,
            video_codec=video_codec,
        )
        vf = "pad=ceil(iw/2)*2:ceil(ih/2)*2"
        if uses_hw:
            hw_cmd = _build_ffmpeg_base_cmd(ffmpeg_exe, src_path, hwaccel_args=hw_in_args) + _merge_video_filter(
                out_args, vf
            ) + [str(dst_path)]
            try:
                if log_cb is not None:
                    log_cb(f"[HW] Using {device.display_label}")
                _run_ffmpeg_command(
                    hw_cmd,
                    duration_sec=duration_sec,
                    cancel_event=cancel_event,
                    progress_cb=progress_cb,
                    log_cb=log_cb,
                )
                return dst_path
            except ConversionCancelledError:
                raise
            except ConversionError as exc:
                if dst_path.exists():
                    dst_path.unlink(missing_ok=True)
                if log_cb is not None:
                    log_cb(f"[HW] Fallback to CPU ({exc})")
        cpu_cmd = base_prefix + ["-vf", vf] + _video_encode_args(dst_ext) + [str(dst_path)]
        _run_ffmpeg_command(
            cpu_cmd,
            duration_sec=duration_sec,
            cancel_event=cancel_event,
            progress_cb=progress_cb,
            log_cb=log_cb,
        )
        return dst_path

    if src_ext in _IMAGE_FFMPEG_SOURCES and dst_ext in _IMAGE_FFMPEG_TARGETS:
        cmd = base_prefix + ["-frames:v", "1", str(dst_path)]
        _run_ffmpeg_command(
            cmd,
            duration_sec=1.0,
            cancel_event=cancel_event,
            progress_cb=progress_cb,
            log_cb=log_cb,
        )
        return dst_path

    is_audio_target = dst_ext in _AUDIO_TARGETS
    force_reencode = bool(options.get("force_reencode"))

    if not force_reencode and _can_stream_copy(
        src_ext,
        dst_ext,
        v_codec,
        a_codec,
        is_audio_only=is_audio_target,
    ):
        copy_args = ["-c", "copy"]
        if dst_ext in {"MP4", "MOV"}:
            copy_args += ["-movflags", "+faststart"]
        if is_audio_target:
            copy_args = ["-vn", "-c:a", "copy"]
        copy_cmd = base_prefix + copy_args + [str(dst_path)]
        try:
            if log_cb is not None:
                log_cb(f"[FFmpeg] Fast stream copy remux {src_ext} -> {dst_ext}")
            _run_ffmpeg_command(
                copy_cmd,
                duration_sec=duration_sec,
                cancel_event=cancel_event,
                progress_cb=progress_cb,
                log_cb=log_cb,
            )
            if dst_path.is_file() and dst_path.stat().st_size > 0:
                return dst_path
        except ConversionCancelledError:
            raise
        except ConversionError:
            if log_cb is not None:
                log_cb(f"[FFmpeg] Stream copy incompatible; falling back to transcode {src_ext} -> {dst_ext}")

    if is_audio_target:
        encode_args = _audio_encode_args(dst_ext)
        cmd = base_prefix + encode_args + [str(dst_path)]
        _run_ffmpeg_command(
            cmd,
            duration_sec=duration_sec,
            cancel_event=cancel_event,
            progress_cb=progress_cb,
            log_cb=log_cb,
        )
        return dst_path

    device = _resolve_device_for_options(options, custom_ffmpeg)
    video_codec = str(options.get("video_codec") or "")
    hw_in_args, out_args, uses_hw = build_video_encode_args(
        dst_ext,
        device=device,
        video_codec=video_codec,
    )
    if uses_hw:
        hw_cmd = _build_ffmpeg_base_cmd(ffmpeg_exe, src_path, hwaccel_args=hw_in_args) + out_args + [str(dst_path)]
        try:
            if log_cb is not None:
                log_cb(f"[HW] Using {device.display_label}")
            _run_ffmpeg_command(
                hw_cmd,
                duration_sec=duration_sec,
                cancel_event=cancel_event,
                progress_cb=progress_cb,
                log_cb=log_cb,
            )
            return dst_path
        except ConversionCancelledError:
            raise
        except ConversionError as exc:
            if dst_path.exists():
                dst_path.unlink(missing_ok=True)
            if log_cb is not None:
                log_cb(f"[HW] Fallback to CPU ({exc})")

    cpu_cmd = base_prefix + _video_encode_args(dst_ext) + [str(dst_path)]
    _run_ffmpeg_command(
        cpu_cmd,
        duration_sec=duration_sec,
        cancel_event=cancel_event,
        progress_cb=progress_cb,
        log_cb=log_cb,
    )
    return dst_path


def register_ffmpeg_edges(graph: ConversionGraph, *, ffmpeg_path: str = "") -> None:
    """Register genuine media/container/codec/GIF edges backed by FFmpeg."""
    def _handler(src: Path, dst: Path, options: dict[str, Any]) -> Path:
        if ffmpeg_path and "ffmpeg_path" not in options:
            options = dict(options)
            options["ffmpeg_path"] = ffmpeg_path
        return _ffmpeg_convert_handler(src, dst, options)

    # Video -> Video (including same-extension remux)
    for src in _VIDEO_SOURCES:
        for dst in _VIDEO_TARGETS:
            is_same = src == dst
            graph.add_edge(
                ConversionEdge(
                    src_ext=src,
                    dst_ext=dst,
                    cost=0.2 if is_same else 1.0,
                    engine="FFmpeg",
                    handler=_handler,
                    is_lossless=is_same,
                )
            )

    # Video -> Audio extraction
    for src in _VIDEO_SOURCES:
        for dst in _AUDIO_TARGETS:
            graph.add_edge(
                ConversionEdge(
                    src_ext=src,
                    dst_ext=dst,
                    cost=1.2,
                    engine="FFmpeg",
                    handler=_handler,
                    is_lossless=dst in {"WAV", "FLAC"},
                )
            )

    # Video <-> GIF
    for src in _VIDEO_SOURCES:
        graph.add_edge(
            ConversionEdge(
                src_ext=src,
                dst_ext="GIF",
                cost=1.5,
                engine="FFmpeg",
                handler=_handler,
                is_lossless=False,
            )
        )
    for dst in _VIDEO_TARGETS:
        graph.add_edge(
            ConversionEdge(
                src_ext="GIF",
                dst_ext=dst,
                cost=1.4,
                engine="FFmpeg",
                handler=_handler,
                is_lossless=False,
            )
        )

    # Audio -> Audio (including same-extension remux)
    for src in _AUDIO_SOURCES:
        for dst in _AUDIO_TARGETS:
            is_same = src == dst
            lossless_pair = is_same or (src in {"WAV", "FLAC", "AIFF", "ALAC"} and dst in {"WAV", "FLAC"})
            graph.add_edge(
                ConversionEdge(
                    src_ext=src,
                    dst_ext=dst,
                    cost=0.2 if is_same else 1.0,
                    engine="FFmpeg",
                    handler=_handler,
                    is_lossless=lossless_pair,
                )
            )

    # Secondary FFmpeg image edges (higher cost than Pillow so auto picks Pillow,
    # while prefer_engine="ffmpeg" uses FFmpeg cleanly).
    for src in _IMAGE_FFMPEG_SOURCES:
        for dst in _IMAGE_FFMPEG_TARGETS:
            graph.add_edge(
                ConversionEdge(
                    src_ext=src,
                    dst_ext=dst,
                    cost=3.0,
                    engine="FFmpeg",
                    handler=_handler,
                    is_lossless=dst == "PNG",
                )
            )


__all__ = [
    "build_video_encode_args",
    "extract_video_keyframe_bytes",
    "get_active_ffmpeg_pids",
    "parse_ffmpeg_progress_line",
    "register_ffmpeg_edges",
]
