"""FFmpeg media conversion handler with dynamic format probing, remux fast-path, GPU fallback, and two-pass GIF."""

from __future__ import annotations

from collections import deque
from functools import lru_cache
import json
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Sequence

from ...config.paths import get_default_ffmpeg_path
from ...services.probe import get_ffprobe_binary_path
from ..hardware import (
    ComputeDevice,
    detect_compute_devices,
    get_cached_compute_devices,
    resolve_compute_device,
)
from .base import (
    BaseFormatHandler,
    ConversionContext,
    ConversionEdge,
    FormatCategory,
    check_cancelled,
    normalize_ext,
    registry_exts,
    report_progress,
)

FFMPEG_MUXER_BLACKLIST: frozenset[str] = frozenset(
    {
        "null",
        "framecrc",
        "framemd5",
        "hash",
        "streamhash",
        "md5",
        "crc",
        "tee",
        "segment",
        "stream_segment",
        "ssegment",
        "fifo",
        "uncodedframecrc",
        "image2pipe",
        "rawvideo",
        "v4l2",
        "dshow",
        "gdigrab",
        "avfoundation",
        "pulse",
        "alsa",
        "sdl",
    }
)

_FORMAT_LINE_RE = re.compile(r"^\s*([D ])([E ])([d ])\s+([^\s]+)\s*(.*)$")
_OUT_TIME_HMS_RE = re.compile(r"^(\d+):(\d{2}):(\d+(?:\.\d+)?)$")

_FFMPEG_FORMAT_TO_EXTS: dict[str, tuple[str, ...]] = {
    "matroska": ("mkv", "mka"),
    "webm": ("webm",),
    "mov": ("mov", "mp4", "m4v", "m4a", "m4b", "m4r", "f4v"),
    "mp4": ("mp4", "m4v"),
    "ipod": ("m4a", "m4b"),
    "avi": ("avi",),
    "flv": ("flv",),
    "asf": ("wmv", "wma", "asf"),
    "mpegts": ("ts", "mts", "m2ts"),
    "mpeg": ("mpg", "mpeg", "vob"),
    "vob": ("vob",),
    "3gp": ("3gp",),
    "3g2": ("3g2",),
    "ogg": ("ogg", "ogv", "oga", "opus", "spx"),
    "opus": ("opus",),
    "mp3": ("mp3", "mp2", "mpa"),
    "mp2": ("mp2",),
    "wav": ("wav",),
    "flac": ("flac",),
    "adts": ("aac",),
    "aac": ("aac",),
    "aiff": ("aiff", "aif"),
    "ac3": ("ac3",),
    "eac3": ("eac3",),
    "amr": ("amr",),
    "alac": ("m4a",),
    "caf": ("caf",),
    "gif": ("gif",),
    "apng": ("apng",),
    "webp": ("webp",),
    "mjpeg": ("jpg", "jpeg"),
    "image2": ("png", "jpg", "bmp", "tiff"),
    "rm": ("rm", "rmvb"),
    "nut": ("nut",),
    "mxf": ("mxf",),
    "dv": ("dv",),
    "swf": ("swf",),
    "au": ("au",),
    "wv": ("wv",),
    "s16le": ("s16le", "pcm"),
    "f32le": ("f32le",),
    "mulaw": ("ulaw",),
    "alaw": ("alaw",),
    "dts": ("dts",),
    "tta": ("tta",),
    "gsm": ("gsm",),
    "voc": ("voc",),
    "hevc": ("hevc", "h265"),
    "ivf": ("ivf",),
    "roq": ("roq",),
    "amv": ("amv",),
    "dnxhd": ("dnxhd",),
    "f4v": ("f4v",),
}

_COMPATIBLE_VIDEO_CODECS: dict[str, frozenset[str]] = {
    "mp4": frozenset({"H264", "HEVC", "H265", "AV1", "MPEG4"}),
    "m4v": frozenset({"H264", "HEVC", "H265", "MPEG4"}),
    "mov": frozenset({"H264", "HEVC", "H265", "PRORES", "MPEG4"}),
    "mkv": frozenset({"H264", "HEVC", "H265", "VP8", "VP9", "AV1", "MPEG4", "THEORA"}),
    "webm": frozenset({"VP8", "VP9", "AV1"}),
}

_COMPATIBLE_AUDIO_CODECS: dict[str, frozenset[str]] = {
    "mp4": frozenset({"AAC", "MP3", "ALAC", "AC3", "EAC3"}),
    "m4v": frozenset({"AAC", "MP3", "ALAC", "AC3"}),
    "mov": frozenset({"AAC", "MP3", "ALAC", "PCM_S16LE", "PCM_S24LE"}),
    "mkv": frozenset({"AAC", "MP3", "OPUS", "VORBIS", "FLAC", "AC3", "EAC3", "PCM_S16LE", "PCM_S24LE", "DTS"}),
    "webm": frozenset({"OPUS", "VORBIS"}),
}

_REMUX_CONTAINER_PAIRS: frozenset[tuple[str, str]] = frozenset(
    {
        ("mp4", "mkv"),
        ("mkv", "mp4"),
        ("mp4", "mov"),
        ("mov", "mp4"),
        ("mov", "mkv"),
        ("mkv", "mov"),
        ("ts", "mp4"),
        ("ts", "mkv"),
        ("flv", "mp4"),
        ("flv", "mkv"),
        ("m4v", "mp4"),
        ("m4v", "mkv"),
    }
)

_IMAGE_EXTS: frozenset[str] = frozenset({"png", "jpg", "jpeg", "webp", "bmp", "tiff", "gif", "apng"})
_STATIC_IMAGE_EXTS: frozenset[str] = frozenset({"png", "jpg", "jpeg", "webp", "bmp", "tiff"})
_AUDIO_TARGET_EXTS: frozenset[str] = frozenset(
    {
        "mp3",
        "wav",
        "flac",
        "opus",
        "aac",
        "ogg",
        "oga",
        "m4a",
        "m4b",
        "m4r",
        "wma",
        "aiff",
        "alac",
        "au",
        "caf",
        "amr",
        "ac3",
        "eac3",
        "mp2",
        "mpa",
        "mka",
        "wv",
        "dts",
        "tta",
        "spx",
        "gsm",
        "voc",
        "pcm",
        "s16le",
        "f32le",
        "alaw",
        "ulaw",
    }
)
RAW_AUDIO_INPUT_ARGS: dict[str, tuple[str, ...]] = {
    "s16le": ("-f", "s16le", "-ar", "44100", "-ac", "2"),
    "f32le": ("-f", "f32le", "-ar", "44100", "-ac", "2"),
    "pcm": ("-f", "s16le", "-ar", "44100", "-ac", "2"),
    "alaw": ("-f", "alaw", "-ar", "8000", "-ac", "1"),
    "ulaw": ("-f", "mulaw", "-ar", "8000", "-ac", "1"),
    "mulaw": ("-f", "mulaw", "-ar", "8000", "-ac", "1"),
    "s16be": ("-f", "s16be", "-ar", "44100", "-ac", "2"),
    "s24le": ("-f", "s24le", "-ar", "44100", "-ac", "2"),
    "s24be": ("-f", "s24be", "-ar", "44100", "-ac", "2"),
    "s32le": ("-f", "s32le", "-ar", "44100", "-ac", "2"),
    "s32be": ("-f", "s32be", "-ar", "44100", "-ac", "2"),
    "u8": ("-f", "u8", "-ar", "44100", "-ac", "2"),
    "u16le": ("-f", "u16le", "-ar", "44100", "-ac", "2"),
    "f64le": ("-f", "f64le", "-ar", "44100", "-ac", "2"),
}
_GPU_CAPABLE_VIDEO_TARGETS: frozenset[str] = frozenset(
    {"mp4", "mkv", "mov", "m4v", "ts", "mts", "m2ts", "webm", "f4v"}
)
_AUDIO_WAVEFORM_SOURCES: frozenset[str] = frozenset({"mp3", "wav", "flac", "ogg", "opus", "aac", "m4a", "wma", "aiff", "mka"})
_WAVEFORM_VIDEO_TARGETS: frozenset[str] = frozenset({"mp4", "mkv", "webm", "mov"})
_VIDEO_FALLBACK_EXTS: frozenset[str] = frozenset(
    {
        "mp4",
        "mkv",
        "webm",
        "mov",
        "avi",
        "flv",
        "wmv",
        "ts",
        "mts",
        "m2ts",
        "m4v",
        "mpeg",
        "mpg",
        "3gp",
        "3g2",
        "ogv",
        "asf",
        "vob",
        "mxf",
        "f4v",
    }
)


def parse_ffmpeg_formats(output: str) -> tuple[set[str], set[str]]:
    """Parse `ffmpeg -hide_banner -formats` into (demux_exts, mux_exts), excluding blacklisted muxers."""
    demux_exts: set[str] = set()
    mux_exts: set[str] = set()
    in_table = False

    for raw_line in (output or "").splitlines():
        if raw_line.strip().startswith("---"):
            in_table = True
            continue
        if not in_table:
            continue

        match = _FORMAT_LINE_RE.match(raw_line)
        if not match:
            continue
        can_demux = match.group(1) == "D"
        can_mux = match.group(2) == "E"
        is_device = match.group(3) == "d"
        if is_device:
            continue

        names = [n.strip().lower() for n in match.group(4).split(",") if n.strip()]
        if not names or any(n in FFMPEG_MUXER_BLACKLIST for n in names):
            continue

        mapped: set[str] = set()
        for name in names:
            if name in _FFMPEG_FORMAT_TO_EXTS:
                mapped.update(_FFMPEG_FORMAT_TO_EXTS[name])
            elif name.isalnum() and len(name) <= 8:
                mapped.add(name)

        if can_demux:
            demux_exts.update(mapped)
        if can_mux:
            mux_exts.update(mapped)

    return demux_exts, mux_exts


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
    raise RuntimeError("FFmpeg binary not found")


@lru_cache(maxsize=4)
def _probe_ffmpeg_formats_cached(ffmpeg_exe: str) -> tuple[frozenset[str], frozenset[str]]:
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        res = subprocess.run(
            [ffmpeg_exe, "-hide_banner", "-formats"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=6,
            creationflags=creationflags,
        )
        if res.returncode != 0:
            return frozenset(), frozenset()
        demux, mux = parse_ffmpeg_formats(res.stdout)
        return frozenset(demux), frozenset(mux)
    except Exception:
        return frozenset(), frozenset()


_ENCODER_LINE_RE = re.compile(r"^[VASFXBD\.]{6}\s+([^\s]+)\s+")


@lru_cache(maxsize=4)
def _probe_ffmpeg_encoders_cached(ffmpeg_exe: str) -> frozenset[str]:
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        res = subprocess.run(
            [ffmpeg_exe, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=6,
            creationflags=creationflags,
        )
        if res.returncode != 0:
            return frozenset()
        encoders: set[str] = set()
        for line in (res.stdout or "").splitlines():
            m = _ENCODER_LINE_RE.match(line.strip())
            if m:
                encoders.add(m.group(1).strip().lower())
        return frozenset(encoders)
    except Exception:
        return frozenset()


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
    if key in ("out_time_us", "out_time_ms"):
        try:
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


def _probe_codecs_and_duration(src_path: Path, ffmpeg_path: str = "") -> tuple[float, str, str]:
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


_PROC_HOOKS_TLS = threading.local()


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
    progress_cb: Callable[[float], Any] | None = None,
    progress_offset: float = 0.0,
    progress_span: float = 1.0,
) -> None:
    """Run an FFmpeg command with `-progress pipe:1 -nostats` throttled <= 30 Hz."""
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
    reg_cb = getattr(_PROC_HOOKS_TLS, "register", None)
    unreg_cb = getattr(_PROC_HOOKS_TLS, "unregister", None)
    if callable(reg_cb):
        try:
            reg_cb(proc)
        except Exception:
            pass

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

    min_interval = 1.0 / 30.0
    last_emit = 0.0
    eof_seen = False

    try:
        while not eof_seen or proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                _terminate_process(proc)
                raise RuntimeError("FFmpeg conversion cancelled")

            try:
                line = line_queue.get(timeout=0.05)
            except queue.Empty:
                continue

            if line is None:
                eof_seen = True
                if proc.poll() is not None:
                    break
                continue

            frac, is_end = parse_ffmpeg_progress_line(line, duration_sec=duration_sec)
            if frac is not None and progress_cb is not None:
                now = time.monotonic()
                if is_end or (now - last_emit) >= min_interval:
                    scaled = progress_offset + frac * progress_span
                    progress_cb(max(0.0, min(1.0, scaled)))
                    last_emit = now
            if is_end and proc.poll() is not None:
                break

        returncode = proc.wait()
        t_out.join(timeout=1.0)
        t_err.join(timeout=1.0)
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("FFmpeg conversion cancelled")
        if returncode != 0:
            err_detail = " | ".join(stderr_tail) or f"FFmpeg exited with code {returncode}"
            raise RuntimeError(err_detail)
    finally:
        if proc.poll() is None:
            _terminate_process(proc)
        if callable(unreg_cb):
            try:
                unreg_cb(proc)
            except Exception:
                pass
        for stream in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
            if stream is not None and hasattr(stream, "close"):
                try:
                    stream.close()
                except OSError:
                    pass


def _cpu_video_encode_args(
    dst_ext: str,
    video_codec: str = "",
    *,
    available_encoders: frozenset[str] = frozenset(),
    has_audio: bool = True,
) -> list[str]:
    vc = (video_codec or "").strip().lower()
    if dst_ext == "webm":
        if "av1" in vc:
            return ["-c:v", "libsvtav1", "-crf", "32", "-b:v", "0", "-c:a", "libopus", "-b:a", "128k"]
        return ["-c:v", "libvpx-vp9", "-crf", "30", "-b:v", "0", "-c:a", "libopus", "-b:a", "128k"]

    if dst_ext in {"hevc", "h265"}:
        return ["-an", "-c:v", "libx265", "-f", "hevc"]
    if dst_ext == "ivf":
        vp_enc = "libvpx" if (available_encoders and "libvpx-vp9" not in available_encoders and "libvpx" in available_encoders) else "libvpx-vp9"
        if vp_enc == "libvpx":
            return ["-an", "-c:v", "libvpx", "-b:v", "1M", "-f", "ivf"]
        return ["-an", "-c:v", "libvpx-vp9", "-b:v", "0", "-crf", "32", "-f", "ivf"]
    if dst_ext == "roq":
        audio_args = ["-c:a", "roq_dpcm", "-ar", "22050", "-ac", "2"] if has_audio else ["-an"]
        return ["-c:v", "roqvideo", "-vf", "scale=256:256", "-r", "30", *audio_args, "-f", "roq"]
    if dst_ext == "swf":
        has_mp3 = not available_encoders or "libmp3lame" in available_encoders
        audio_args = ["-c:a", "libmp3lame", "-ar", "44100"] if (has_audio and has_mp3) else ["-an"]
        return ["-c:v", "flv1", *audio_args, "-f", "swf"]
    if dst_ext == "amv":
        audio_args = ["-c:a", "adpcm_ima_amv", "-ar", "22050", "-ac", "1", "-block_size", "1470"] if has_audio else ["-an"]
        return ["-c:v", "amv", "-vf", "scale=160:128", "-r", "15", *audio_args, "-strict", "-2", "-f", "amv"]
    if dst_ext == "dnxhd":
        return ["-c:v", "dnxhd", "-profile:v", "dnxhr_sq", "-pix_fmt", "yuv422p", "-an", "-f", "dnxhd"]
    if dst_ext in {"rm", "rmvb"}:
        rv_enc = "rv20" if (not available_encoders or "rv20" in available_encoders) else "rv10"
        audio_args = ["-c:a", "ac3"] if has_audio else ["-an"]
        return ["-c:v", rv_enc, *audio_args, "-f", "rm"]

    if dst_ext == "ogv":
        return ["-c:v", "libtheora", "-q:v", "7", "-c:a", "libvorbis", "-q:a", "5"]
    if dst_ext in {"wmv", "asf"}:
        return ["-c:v", "wmv2", "-b:v", "2500k", "-c:a", "wmav2", "-b:a", "192k"]
    if dst_ext in {"mpeg", "mpg", "vob"}:
        return ["-c:v", "mpeg2video", "-q:v", "3", "-c:a", "mp2", "-b:a", "192k"]
    if dst_ext in {"3gp", "3g2"}:
        return ["-c:v", "libx264", "-preset", "medium", "-crf", "23", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k"]
    if dst_ext == "flv":
        return ["-c:v", "libx264", "-preset", "medium", "-crf", "22", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "44100", "-b:a", "128k"]
    if dst_ext == "avi":
        return ["-c:v", "mpeg4", "-q:v", "3", "-c:a", "libmp3lame", "-b:a", "192k"]
    if dst_ext == "mxf":
        return ["-c:v", "mpeg2video", "-q:v", "2", "-pix_fmt", "yuv422p", "-c:a", "pcm_s16le", "-ar", "48000"]
    if dst_ext == "apng":
        return ["-f", "apng", "-plays", "0", "-vf", "fps=15,scale='min(640,iw)':-1:flags=lanczos"]
    if dst_ext == "webp":
        return ["-c:v", "libwebp", "-loop", "0", "-q:v", "75", "-vf", "fps=15,scale='min(640,iw)':-1:flags=lanczos", "-an"]

    if "av1" in vc:
        v_args = ["-c:v", "libsvtav1", "-crf", "30", "-pix_fmt", "yuv420p"]
    elif "hevc" in vc or "265" in vc:
        v_args = ["-c:v", "libx265", "-preset", "medium", "-crf", "24", "-pix_fmt", "yuv420p"]
    else:
        v_args = ["-c:v", "libx264", "-preset", "medium", "-crf", "21", "-pix_fmt", "yuv420p"]

    if dst_ext in {"mp4", "mov", "m4v", "f4v"}:
        return v_args + ["-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart"]
    return v_args + ["-c:a", "aac", "-b:a", "192k"]


def _gpu_video_encode_args(
    dst_ext: str,
    device: ComputeDevice | None,
    video_codec: str = "",
    *,
    available_encoders: frozenset[str] = frozenset(),
    has_audio: bool = True,
) -> tuple[list[str], list[str], bool]:
    if device is None or device.backend in {"cpu", "auto"} or dst_ext not in _GPU_CAPABLE_VIDEO_TARGETS:
        return [], _cpu_video_encode_args(
            dst_ext, video_codec, available_encoders=available_encoders, has_audio=has_audio
        ), False

    vc = (video_codec or "").strip().lower()
    if dst_ext == "webm":
        family = "av1" if "av1" in vc else "vp9"
        hw_enc = device.encoders.get(family) or device.encoders.get("vp9") or device.encoders.get("av1")
    else:
        if "hevc" in vc or "265" in vc:
            family = "hevc"
        elif "av1" in vc:
            family = "av1"
        else:
            family = "h264"
        hw_enc = device.encoders.get(family)
        if not hw_enc and family != "h264" and (not vc or vc == "auto"):
            hw_enc = device.encoders.get("h264")

    if not hw_enc:
        return [], _cpu_video_encode_args(
            dst_ext, video_codec, available_encoders=available_encoders, has_audio=has_audio
        ), False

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

    if dst_ext == "webm":
        out_args += ["-c:a", "libopus", "-b:a", "128k"]
    elif dst_ext in {"mp4", "mov", "m4v"}:
        out_args += ["-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart"]
    else:
        out_args += ["-c:a", "aac", "-b:a", "192k"]

    return list(device.hwaccel_args), out_args, True


def _audio_encode_args(dst_ext: str, *, available_encoders: frozenset[str] = frozenset()) -> list[str]:
    mapping: dict[str, list[str]] = {
        "mp3": ["-vn", "-c:a", "libmp3lame", "-b:a", "320k"],
        "wav": ["-vn", "-c:a", "pcm_s16le"],
        "flac": ["-vn", "-c:a", "flac"],
        "opus": ["-vn", "-c:a", "libopus", "-b:a", "160k"],
        "aac": ["-vn", "-c:a", "aac", "-b:a", "192k"],
        "m4a": ["-vn", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart"],
        "m4b": ["-vn", "-c:a", "aac", "-b:a", "128k", "-f", "ipod"],
        "m4r": ["-vn", "-c:a", "aac", "-b:a", "128k", "-f", "ipod"],
        "alac": ["-vn", "-c:a", "alac", "-f", "ipod"],
        "ogg": ["-vn", "-c:a", "libvorbis", "-q:a", "5"],
        "oga": ["-vn", "-c:a", "libvorbis", "-q:a", "5", "-f", "ogg"],
        "wma": ["-vn", "-c:a", "wmav2", "-b:a", "192k"],
        "ac3": ["-vn", "-c:a", "ac3", "-b:a", "192k"],
        "eac3": ["-vn", "-c:a", "eac3", "-b:a", "256k"],
        "aiff": ["-vn", "-c:a", "pcm_s16be"],
        "au": ["-vn", "-c:a", "pcm_s16be", "-f", "au"],
        "caf": ["-vn", "-c:a", "pcm_s16le", "-f", "caf"],
        "amr": ["-vn", "-c:a", "libopencore_amrnb", "-ar", "8000", "-ac", "1", "-b:a", "12.2k"],
        "mp2": ["-vn", "-c:a", "mp2", "-b:a", "192k"],
        "mpa": ["-vn", "-c:a", "mp2", "-b:a", "192k", "-f", "mp2"],
        "mka": ["-vn", "-c:a", "flac", "-f", "matroska"],
        "wv": ["-vn", "-c:a", "wavpack"],
        "dts": ["-vn", "-c:a", "dca", "-strict", "-2", "-ar", "48000", "-b:a", "768k", "-f", "dts"],
        "tta": ["-vn", "-c:a", "tta", "-f", "tta"],
        "spx": ["-vn", "-c:a", "libspeex", "-ar", "16000", "-f", "ogg"],
        "gsm": ["-vn", "-c:a", "libgsm", "-ar", "8000", "-ac", "1", "-b:a", "13k", "-f", "gsm"],
        "voc": ["-vn", "-c:a", "pcm_u8", "-f", "voc"],
        "alaw": ["-vn", "-c:a", "pcm_alaw", "-ar", "8000", "-ac", "1", "-f", "alaw"],
        "ulaw": ["-vn", "-c:a", "pcm_mulaw", "-ar", "8000", "-ac", "1", "-f", "mulaw"],
        "pcm": ["-vn", "-c:a", "pcm_s16le", "-f", "s16le"],
        "s16le": ["-vn", "-c:a", "pcm_s16le", "-f", "s16le"],
        "f32le": ["-vn", "-c:a", "pcm_f32le", "-f", "f32le"],
    }
    if dst_ext not in mapping:
        raise RuntimeError(f"Unsupported FFmpeg audio target: {dst_ext}")
    if available_encoders:
        required_enc = {
            "dts": ("dca",),
            "tta": ("tta",),
            "spx": ("libspeex",),
            "gsm": ("libgsm",),
        }.get(dst_ext)
        if required_enc and not any(enc in available_encoders for enc in required_enc):
            raise RuntimeError(f"Required FFmpeg encoder ({'/'.join(required_enc)}) is not compiled in for .{dst_ext}")
    return mapping[dst_ext]


def _raw_audio_input_args(src_ext: str, options: dict[str, Any] | None = None) -> list[str]:
    """Return pre-``-i`` demuxer flags for headerless raw PCM/A-law/Mu-law audio inputs."""
    base = RAW_AUDIO_INPUT_ARGS.get(src_ext)
    if not base:
        return []
    args = list(base)
    opts = options or {}
    if opts.get("sample_rate") and "-ar" in args:
        args[args.index("-ar") + 1] = str(opts["sample_rate"])
    if opts.get("channels") and "-ac" in args:
        args[args.index("-ac") + 1] = str(opts["channels"])
    return args


def _can_stream_copy(src_ext: str, dst_ext: str, v_codec: str, a_codec: str, *, is_audio_only: bool) -> bool:
    if src_ext in RAW_AUDIO_INPUT_ARGS:
        return False
    if is_audio_only:
        return src_ext == dst_ext and a_codec in {"MP3", "PCM_S16LE", "FLAC", "OPUS", "AAC"}
    if src_ext == dst_ext:
        return True
    if dst_ext not in _COMPATIBLE_VIDEO_CODECS:
        return False
    v_ok = not v_codec or v_codec in _COMPATIBLE_VIDEO_CODECS[dst_ext]
    a_ok = not a_codec or a_codec in _COMPATIBLE_AUDIO_CODECS[dst_ext]
    return v_ok and a_ok


def _build_base_cmd(
    ffmpeg_exe: str,
    src_path: Path,
    hwaccel_args: Sequence[str] = (),
    input_args: Sequence[str] = (),
) -> list[str]:
    return [
        ffmpeg_exe,
        "-hide_banner",
        "-y",
        "-progress",
        "pipe:1",
        "-nostats",
        *hwaccel_args,
        *input_args,
        "-i",
        str(src_path),
    ]


class FFmpegHandler(BaseFormatHandler):
    """Media handler powered by FFmpeg/FFprobe for video, audio, and animated GIF."""

    id = "ffmpeg"
    priority = 20

    def is_available(self) -> bool:
        try:
            _resolve_ffmpeg_exe()
            return True
        except RuntimeError:
            return False

    def discover_edges(self, registry: Any) -> list[ConversionEdge]:
        try:
            ffmpeg_exe = _resolve_ffmpeg_exe()
        except RuntimeError:
            return []

        demux_exts, mux_exts = _probe_ffmpeg_formats_cached(ffmpeg_exe)
        if not demux_exts and not mux_exts:
            return []
        avail_encoders = _probe_ffmpeg_encoders_cached(ffmpeg_exe)
        unsupported_targets: set[str] = set()
        if avail_encoders:
            if not any(e in avail_encoders for e in ("libx265", "hevc_nvenc", "hevc_qsv", "hevc_amf", "hevc_vaapi", "hevc_videotoolbox")):
                unsupported_targets.update({"hevc", "h265"})
            if not any(e in avail_encoders for e in ("libvpx-vp9", "libvpx")):
                unsupported_targets.add("ivf")
            if "roqvideo" not in avail_encoders:
                unsupported_targets.add("roq")
            if not any(e in avail_encoders for e in ("flv", "flv1")):
                unsupported_targets.add("swf")
            if "amv" not in avail_encoders or "adpcm_ima_amv" not in avail_encoders:
                unsupported_targets.add("amv")
            if "dnxhd" not in avail_encoders:
                unsupported_targets.add("dnxhd")
            if not any(e in avail_encoders for e in ("rv20", "rv10")):
                unsupported_targets.update({"rm", "rmvb"})
            if "dca" not in avail_encoders:
                unsupported_targets.add("dts")
            if "tta" not in avail_encoders:
                unsupported_targets.add("tta")
            if "libspeex" not in avail_encoders:
                unsupported_targets.add("spx")
            if "libgsm" not in avail_encoders:
                unsupported_targets.add("gsm")
            if "pcm_alaw" not in avail_encoders:
                unsupported_targets.add("alaw")
            if "pcm_mulaw" not in avail_encoders:
                unsupported_targets.add("ulaw")
        mux_exts = mux_exts - unsupported_targets

        reg_video = registry_exts(registry, FormatCategory.VIDEO)
        reg_audio = registry_exts(registry, FormatCategory.AUDIO)
        reg_image = registry_exts(registry, FormatCategory.IMAGE)

        if reg_video or reg_audio:
            v_src = (reg_video & demux_exts) if reg_video else (_VIDEO_FALLBACK_EXTS & demux_exts)
            v_dst = (reg_video & mux_exts) if reg_video else (_VIDEO_FALLBACK_EXTS & mux_exts)
            a_src = (reg_audio & demux_exts) if reg_audio else (_AUDIO_TARGET_EXTS & demux_exts)
            a_dst = (reg_audio & mux_exts) if reg_audio else (_AUDIO_TARGET_EXTS & mux_exts)
            i_src = (reg_image & _IMAGE_EXTS & demux_exts) if reg_image else (_IMAGE_EXTS & demux_exts)
        else:
            v_src = _VIDEO_FALLBACK_EXTS & demux_exts
            v_dst = _VIDEO_FALLBACK_EXTS & mux_exts
            a_src = _AUDIO_TARGET_EXTS & demux_exts
            a_dst = _AUDIO_TARGET_EXTS & mux_exts
            i_src = _IMAGE_EXTS & demux_exts

        edges: list[ConversionEdge] = []

        # Video -> Video (remux fast-path vs GPU-accelerated transcode)
        for src in sorted(v_src):
            for dst in sorted(v_dst):
                if src == dst:
                    continue
                is_remux = (src, dst) in _REMUX_CONTAINER_PAIRS
                edges.append(
                    ConversionEdge(
                        src=src,
                        dst=dst,
                        handler_id=self.id,
                        cost=1.2 if is_remux else 2.2,
                        supports_gpu=not is_remux,
                        is_remux=is_remux,
                    )
                )

        # Video -> Audio extraction
        for src in sorted(v_src):
            for dst in sorted(a_dst):
                edges.append(
                    ConversionEdge(
                        src=src,
                        dst=dst,
                        handler_id=self.id,
                        cost=1.8,
                        supports_gpu=False,
                        is_remux=False,
                    )
                )

        # Audio -> Audio
        for src in sorted(a_src):
            for dst in sorted(a_dst):
                if src == dst:
                    continue
                edges.append(
                    ConversionEdge(
                        src=src,
                        dst=dst,
                        handler_id=self.id,
                        cost=1.5,
                        supports_gpu=False,
                        is_remux=False,
                    )
                )

        # Video/Image -> Animated GIF (two-pass palette), APNG, and animated WEBP
        if "gif" in mux_exts:
            for src in sorted(v_src | (i_src - {"gif"})):
                edges.append(
                    ConversionEdge(
                        src=src,
                        dst="gif",
                        handler_id=self.id,
                        cost=2.4,
                        supports_gpu=False,
                        is_remux=False,
                    )
                )
        for anim_dst in ("apng", "webp"):
            if anim_dst in mux_exts and (not reg_image or anim_dst in reg_image):
                for src in sorted(v_src):
                    edges.append(
                        ConversionEdge(
                            src=src,
                            dst=anim_dst,
                            handler_id=self.id,
                            cost=2.3,
                            supports_gpu=False,
                            is_remux=False,
                        )
                    )

        # Video -> Still Image keyframe extraction (PNG/JPG/BMP/TIFF)
        frame_targets = sorted((reg_image & {"png", "jpg", "bmp", "tiff"}) if reg_image else {"png", "jpg", "bmp", "tiff"})
        for src in sorted(v_src):
            for dst in frame_targets:
                edges.append(
                    ConversionEdge(
                        src=src,
                        dst=dst,
                        handler_id=self.id,
                        cost=2.2,
                        supports_gpu=False,
                        is_remux=False,
                    )
                )

        # Animated GIF & Static Images -> Video
        img_to_vid_sources = ({"gif"} if "gif" in demux_exts else set()) | (i_src & _STATIC_IMAGE_EXTS)
        for src in sorted(img_to_vid_sources):
            for dst in sorted(v_dst):
                edges.append(
                    ConversionEdge(
                        src=src,
                        dst=dst,
                        handler_id=self.id,
                        cost=2.0 if src == "gif" else 2.5,
                        supports_gpu=True,
                        is_remux=False,
                    )
                )

        # Audio -> Waveform/Spectrum Video and Waveform Image
        wf_srcs = sorted(a_src & _AUDIO_WAVEFORM_SOURCES)
        wf_vid_dsts = sorted(v_dst & _WAVEFORM_VIDEO_TARGETS)
        wf_img_dsts = sorted((reg_image & {"png", "jpg", "webp"}) if reg_image else {"png", "jpg", "webp"})
        for src in wf_srcs:
            for dst in wf_vid_dsts:
                edges.append(
                    ConversionEdge(
                        src=src,
                        dst=dst,
                        handler_id=self.id,
                        cost=2.8,
                        supports_gpu=False,
                        is_remux=False,
                    )
                )
            for dst in wf_img_dsts:
                edges.append(
                    ConversionEdge(
                        src=src,
                        dst=dst,
                        handler_id=self.id,
                        cost=2.6,
                        supports_gpu=False,
                        is_remux=False,
                        is_wrapper=True,
                    )
                )

        return edges

    def convert(self, ctx: ConversionContext) -> Path:
        check_cancelled(ctx)
        options = ctx.options or {}
        prev_reg = getattr(_PROC_HOOKS_TLS, "register", None)
        prev_unreg = getattr(_PROC_HOOKS_TLS, "unregister", None)
        _PROC_HOOKS_TLS.register = options.get("_register_process")
        _PROC_HOOKS_TLS.unregister = options.get("_unregister_process")
        try:
            return self._convert_impl(ctx, options)
        finally:
            _PROC_HOOKS_TLS.register = prev_reg
            _PROC_HOOKS_TLS.unregister = prev_unreg

    def _convert_impl(self, ctx: ConversionContext, options: dict[str, Any]) -> Path:
        custom_ffmpeg = str(options.get("ffmpeg_path") or "")
        ffmpeg_exe = _resolve_ffmpeg_exe(custom_ffmpeg)

        src_ext = normalize_ext(ctx.src_ext or ctx.src_path.suffix)
        dst_ext = normalize_ext(ctx.dst_ext or ctx.dst_path.suffix)
        ctx.dst_path.parent.mkdir(parents=True, exist_ok=True)
        raw_input_args = _raw_audio_input_args(src_ext, options)
        avail_encoders = _probe_ffmpeg_encoders_cached(ffmpeg_exe)

        duration_sec = float(options.get("duration_sec") or 0.0)
        probed_dur, v_codec, a_codec = (
            (0.0, "", "") if raw_input_args else _probe_codecs_and_duration(ctx.src_path, ffmpeg_path=custom_ffmpeg)
        )
        if duration_sec <= 0 and probed_dur > 0:
            duration_sec = probed_dur

        # 1. Two-pass palette GIF
        if dst_ext == "gif":
            return self._convert_two_pass_gif(ctx, ffmpeg_exe, duration_sec)

        # 1b. Video -> Still Image keyframe extraction
        if src_ext in _VIDEO_FALLBACK_EXTS and dst_ext in {"png", "jpg", "jpeg", "bmp", "tiff"}:
            seek = str(options.get("frame_time") or ("00:00:01" if duration_sec >= 1.5 else "00:00:00"))
            cmd = [
                ffmpeg_exe,
                "-hide_banner",
                "-y",
                "-progress",
                "pipe:1",
                "-nostats",
                "-ss",
                seek,
                "-i",
                str(ctx.src_path),
                "-frames:v",
                "1",
                str(ctx.dst_path),
            ]
            _run_ffmpeg_command(
                cmd,
                duration_sec=1.0,
                cancel_event=ctx.cancel_event,
                progress_cb=ctx.progress_cb,
            )
            report_progress(ctx, 1.0)
            return ctx.dst_path

        # 1c. Audio -> Waveform Image (showwavespic)
        if src_ext in _AUDIO_TARGET_EXTS and dst_ext in {"png", "jpg", "jpeg", "webp"}:
            cmd = _build_base_cmd(ffmpeg_exe, ctx.src_path, input_args=raw_input_args) + [
                "-filter_complex",
                "showwavespic=s=1200x320:colors=#38bdf8",
                "-frames:v",
                "1",
                str(ctx.dst_path),
            ]
            _run_ffmpeg_command(
                cmd,
                duration_sec=max(1.0, duration_sec),
                cancel_event=ctx.cancel_event,
                progress_cb=ctx.progress_cb,
            )
            report_progress(ctx, 1.0)
            return ctx.dst_path

        # 1d. Audio -> Waveform Video (showwaves + audio)
        if src_ext in _AUDIO_TARGET_EXTS and dst_ext in _VIDEO_FALLBACK_EXTS:
            wf_args = _cpu_video_encode_args(
                dst_ext, str(options.get("video_codec") or ""), available_encoders=avail_encoders, has_audio=True
            )
            cmd = _build_base_cmd(ffmpeg_exe, ctx.src_path, input_args=raw_input_args) + [
                "-filter_complex",
                "[0:a]showwaves=s=1280x720:mode=cline:rate=25:colors=#38bdf8[v]",
                "-map",
                "[v]",
                "-map",
                "0:a",
                *wf_args,
                "-shortest",
                str(ctx.dst_path),
            ]
            _run_ffmpeg_command(
                cmd,
                duration_sec=duration_sec,
                cancel_event=ctx.cancel_event,
                progress_cb=ctx.progress_cb,
            )
            report_progress(ctx, 1.0)
            return ctx.dst_path

        # 1e. Static Image -> Video clip (loop single frame)
        if src_ext in _STATIC_IMAGE_EXTS and dst_ext in _VIDEO_FALLBACK_EXTS:
            clip_dur = str(max(1.0, float(options.get("image_video_duration", 3.0) or 3.0)))
            vid_args = _merge_video_filter(
                _cpu_video_encode_args(dst_ext, str(options.get("video_codec") or "")),
                "pad=ceil(iw/2)*2:ceil(ih/2)*2",
            )
            cmd = [
                ffmpeg_exe,
                "-hide_banner",
                "-y",
                "-progress",
                "pipe:1",
                "-nostats",
                "-loop",
                "1",
                "-t",
                clip_dur,
                "-i",
                str(ctx.src_path),
                *vid_args,
                str(ctx.dst_path),
            ]
            _run_ffmpeg_command(
                cmd,
                duration_sec=float(clip_dur),
                cancel_event=ctx.cancel_event,
                progress_cb=ctx.progress_cb,
            )
            report_progress(ctx, 1.0)
            return ctx.dst_path

        # 2. Audio target
        if dst_ext in _AUDIO_TARGET_EXTS:
            if not options.get("force_reencode") and _can_stream_copy(
                src_ext, dst_ext, v_codec, a_codec, is_audio_only=True
            ):
                copy_cmd = _build_base_cmd(ffmpeg_exe, ctx.src_path, input_args=raw_input_args) + ["-vn", "-c:a", "copy", str(ctx.dst_path)]
                try:
                    _run_ffmpeg_command(
                        copy_cmd,
                        duration_sec=duration_sec,
                        cancel_event=ctx.cancel_event,
                        progress_cb=ctx.progress_cb,
                    )
                    if ctx.dst_path.is_file() and ctx.dst_path.stat().st_size > 0:
                        report_progress(ctx, 1.0)
                        return ctx.dst_path
                except RuntimeError:
                    if ctx.cancel_event is not None and ctx.cancel_event.is_set():
                        raise
            cmd = (
                _build_base_cmd(ffmpeg_exe, ctx.src_path, input_args=raw_input_args)
                + _audio_encode_args(dst_ext, available_encoders=avail_encoders)
                + [str(ctx.dst_path)]
            )
            _run_ffmpeg_command(
                cmd,
                duration_sec=duration_sec,
                cancel_event=ctx.cancel_event,
                progress_cb=ctx.progress_cb,
            )
            report_progress(ctx, 1.0)
            return ctx.dst_path

        # 3. Zero-copy remux fast-path
        if not options.get("force_reencode") and _can_stream_copy(
            src_ext, dst_ext, v_codec, a_codec, is_audio_only=False
        ):
            copy_args = ["-c", "copy"]
            if dst_ext in {"mp4", "mov", "m4v"}:
                copy_args += ["-movflags", "+faststart"]
            copy_cmd = _build_base_cmd(ffmpeg_exe, ctx.src_path) + copy_args + [str(ctx.dst_path)]
            try:
                _run_ffmpeg_command(
                    copy_cmd,
                    duration_sec=duration_sec,
                    cancel_event=ctx.cancel_event,
                    progress_cb=ctx.progress_cb,
                )
                if ctx.dst_path.is_file() and ctx.dst_path.stat().st_size > 0:
                    report_progress(ctx, 1.0)
                    return ctx.dst_path
            except RuntimeError:
                if ctx.cancel_event is not None and ctx.cancel_event.is_set():
                    raise
                if ctx.dst_path.exists():
                    ctx.dst_path.unlink(missing_ok=True)

        # 4. GPU transcode + 1-shot CPU fallback
        device = self._resolve_device(ctx, custom_ffmpeg)
        video_codec = str(options.get("video_codec") or "")
        extra_vf = "pad=ceil(iw/2)*2:ceil(ih/2)*2" if src_ext == "gif" else ""
        has_audio = bool(a_codec) or (src_ext in _AUDIO_TARGET_EXTS) or (not v_codec and src_ext not in _STATIC_IMAGE_EXTS)
        hw_in_args, hw_out_args, uses_hw = _gpu_video_encode_args(
            dst_ext, device, video_codec, available_encoders=avail_encoders, has_audio=has_audio
        )

        if uses_hw:
            out_args = _merge_video_filter(hw_out_args, extra_vf) if extra_vf else hw_out_args
            hw_cmd = _build_base_cmd(ffmpeg_exe, ctx.src_path, hw_in_args) + out_args + [str(ctx.dst_path)]
            try:
                _run_ffmpeg_command(
                    hw_cmd,
                    duration_sec=duration_sec,
                    cancel_event=ctx.cancel_event,
                    progress_cb=ctx.progress_cb,
                )
                report_progress(ctx, 1.0)
                return ctx.dst_path
            except RuntimeError:
                if ctx.cancel_event is not None and ctx.cancel_event.is_set():
                    raise
                if ctx.dst_path.exists():
                    ctx.dst_path.unlink(missing_ok=True)

        cpu_out = _cpu_video_encode_args(
            dst_ext, video_codec, available_encoders=avail_encoders, has_audio=has_audio
        )
        if extra_vf:
            cpu_out = _merge_video_filter(cpu_out, extra_vf)
        cpu_cmd = _build_base_cmd(ffmpeg_exe, ctx.src_path, input_args=raw_input_args) + cpu_out + [str(ctx.dst_path)]
        _run_ffmpeg_command(
            cpu_cmd,
            duration_sec=duration_sec,
            cancel_event=ctx.cancel_event,
            progress_cb=ctx.progress_cb,
        )
        report_progress(ctx, 1.0)
        return ctx.dst_path

    def _resolve_device(self, ctx: ConversionContext, custom_ffmpeg: str) -> ComputeDevice:
        accel = str(getattr(ctx, "accelerator", "auto") or "auto").strip().lower()
        if accel in {"cpu", "software"}:
            return resolve_compute_device("cpu", ())
        options = ctx.options or {}
        explicit = options.get("device")
        if isinstance(explicit, ComputeDevice):
            return explicit
        devices = get_cached_compute_devices()
        if not devices:
            devices = detect_compute_devices(ffmpeg_path=custom_ffmpeg)
        return resolve_compute_device(accel, devices)

    def _convert_two_pass_gif(
        self,
        ctx: ConversionContext,
        ffmpeg_exe: str,
        duration_sec: float,
    ) -> Path:
        sandbox = ctx.sandbox_dir if ctx.sandbox_dir else ctx.dst_path.parent
        sandbox.mkdir(parents=True, exist_ok=True)
        palette_path = sandbox / f"{ctx.dst_path.stem}_palette.png"
        vf_base = "fps=15,scale='min(480,iw)':-1:flags=lanczos"

        try:
            # Pass 1: generate optimal palette
            pass1_cmd = _build_base_cmd(ffmpeg_exe, ctx.src_path) + [
                "-vf",
                f"{vf_base},palettegen=stats_mode=diff",
                str(palette_path),
            ]
            _run_ffmpeg_command(
                pass1_cmd,
                duration_sec=duration_sec,
                cancel_event=ctx.cancel_event,
                progress_cb=ctx.progress_cb,
                progress_offset=0.0,
                progress_span=0.5,
            )

            # Pass 2: apply palette with Bayer dithering
            pass2_cmd = [
                ffmpeg_exe,
                "-hide_banner",
                "-y",
                "-progress",
                "pipe:1",
                "-nostats",
                "-i",
                str(ctx.src_path),
                "-i",
                str(palette_path),
                "-lavfi",
                f"{vf_base}[x];[x][1:v]paletteuse=dither=bayer:bayer_scale=5",
                "-loop",
                "0",
                str(ctx.dst_path),
            ]
            _run_ffmpeg_command(
                pass2_cmd,
                duration_sec=duration_sec,
                cancel_event=ctx.cancel_event,
                progress_cb=ctx.progress_cb,
                progress_offset=0.5,
                progress_span=0.5,
            )
        finally:
            palette_path.unlink(missing_ok=True)

        report_progress(ctx, 1.0)
        return ctx.dst_path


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
