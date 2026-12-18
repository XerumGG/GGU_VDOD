"""Pure conversion and output-file policy helpers."""

from __future__ import annotations

from collections.abc import Sequence
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
from typing import Any
import uuid

from ..config.paths import get_default_ffmpeg_path
from ..converter.hardware import (
    ComputeDevice,
    detect_compute_devices,
    get_cached_compute_devices,
    resolve_compute_device,
    verify_encoder_self_test,
)
from ..core.constants import BITRATE_MAP, COMPRESSION_OPTIONS, VIDEO_CODEC_ARGS
from ..services.probe import get_ffprobe_binary_path

logger = logging.getLogger(__name__)

# Cap concurrent hardware encodes so multi-worker download queues (up to 8 workers)
# do not exhaust NVENC/QSV/AMF hardware encode session limits.
_GPU_ENCODE_MAX_CONCURRENT = 2
_GPU_ENCODE_SEMAPHORE = threading.BoundedSemaphore(_GPU_ENCODE_MAX_CONCURRENT)


def valid_bitrate(value):
    value = (value or "").strip()
    return value if re.fullmatch(r"\d+(?:\.\d+)?[kKmMgG]?", value) else ""


def video_fallback_args(target_ext):
    return {
        "mp4": ["-c:v", "libx264", "-c:a", "aac"],
        "mkv": ["-c:v", "libx264", "-c:a", "aac"],
        "mov": ["-c:v", "libx264", "-c:a", "aac"],
        "m4v": ["-c:v", "libx264", "-c:a", "aac"],
        "webm": ["-c:v", "libvpx-vp9", "-c:a", "libopus"],
        "avi": ["-c:v", "libxvid", "-c:a", "libmp3lame"],
        "flv": ["-c:v", "libx264", "-c:a", "aac"],
        "mpeg": ["-c:v", "mpeg2video", "-c:a", "mp2"],
        "ts": ["-c:v", "libx264", "-c:a", "aac"],
        "ogv": ["-c:v", "libtheora", "-c:a", "libvorbis"],
        "3gp": ["-c:v", "libx264", "-c:a", "aac"],
    }.get(target_ext, ["-c:v", "libx264", "-c:a", "aac"])


def audio_fallback_args(target_ext, output_format=""):
    codecs = {
        "mp3": "libmp3lame", "wav": "pcm_s16le", "aac": "aac", "flac": "flac",
        "ogg": "libvorbis", "opus": "libopus", "m4a": "aac", "wma": "wmav2",
        "aiff": "pcm_s16be", "alac": "alac",
    }
    if target_ext not in codecs:
        raise ValueError(f"Unsupported audio output format: {target_ext}")
    codec = "alac" if output_format == "ALAC" else codecs[target_ext]
    return ["-vn", "-c:a", codec]


# Video codecs that each container can actually mux. Selecting an incompatible
# codec falls back to the container's default instead of failing inside FFmpeg.
CONTAINER_SUPPORTED_VIDEO_CODECS = {
    "mp4": {"H.264", "H.265", "AV1"},
    "m4v": {"H.264", "H.265"},
    "mov": {"H.264", "H.265"},
    "mkv": {"H.264", "H.265", "VP9", "AV1"},
    "webm": {"VP9", "AV1"},
    "ts": {"H.264", "H.265"},
    "flv": {"H.264"},
    "avi": set(),
    "mpeg": set(),
    "ogv": set(),
    "3gp": set(),
}

CONTAINER_SUPPORTED_AUDIO_CODECS: dict[str, set[str]] = {
    "mp4": {"aac", "mp3", "alac", "ac3", "eac3"},
    "m4v": {"aac", "mp3", "alac", "ac3"},
    "mov": {"aac", "mp3", "alac", "pcm_s16le", "pcm_s24le"},
    "mkv": {"aac", "mp3", "opus", "vorbis", "flac", "ac3", "eac3", "pcm_s16le", "pcm_s24le", "dts"},
    "webm": {"opus", "vorbis"},
    "ts": {"aac", "mp3", "ac3", "eac3", "mp2"},
    "flv": {"aac", "mp3"},
    "avi": {"mp3", "aac", "ac3", "pcm_s16le"},
    "mpeg": {"mp2", "mp3", "ac3"},
    "ogv": {"vorbis", "opus", "flac"},
    "3gp": {"aac"},
}

_CODEC_FORMAT_SORT_MAP: dict[str, str] = {
    "H.264": "codec:h264:vp9:av01",
    "H.265": "codec:h265:h264:vp9:av01",
    "VP9": "codec:vp9:av01:h264",
    "AV1": "codec:av01:vp9:h264",
}

_SW_ENCODER_TO_HW_FAMILY: dict[str, str] = {
    "libx264": "h264",
    "h264": "h264",
    "libx265": "hevc",
    "hevc": "hevc",
    "h265": "hevc",
    "libaom-av1": "av1",
    "libsvtav1": "av1",
    "librav1e": "av1",
    "av1": "av1",
    "libvpx-vp9": "vp9",
    "vp9": "vp9",
}

_LEGACY_CPU_ONLY_ENCODERS = frozenset({"libxvid", "mpeg2video", "libtheora", "mpeg4", "wmv2"})

_VIDEO_FILTER_FLAGS = frozenset({"-vf", "-filter:v", "-r", "-b:v"})
_AUDIO_OVERRIDE_FLAGS = frozenset({"-ar", "-ac", "-b:a", "-af", "-filter:a", "-compression_level"})

_LOSSLESS_AUDIO_EXTS = {"wav", "flac", "aiff", "alac"}


def _coerce_bool_flag(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"true", "1", "yes", "on"}:
            return True
        if low in {"false", "0", "no", "off"}:
            return False
    return default


def normalize_video_codec(raw: Any) -> str:
    """Normalize yt-dlp/ffprobe/UI video codec strings to canonical names ('H.264', 'H.265', 'VP9', 'AV1')."""
    text = str(raw or "").strip().lower()
    if not text or text in {"none", "unknown", "auto"}:
        return ""
    if (
        text.startswith(("hev1", "hvc1", "hevc", "h265", "h.265", "x265", "libx265"))
        or "hevc" in text
        or "h265" in text
        or "h.265" in text
        or "x265" in text
    ):
        return "H.265"
    if (
        text.startswith(("avc1", "avc3", "avc", "h264", "h.264", "x264", "libx264"))
        or "h264" in text
        or "h.264" in text
        or "x264" in text
    ):
        return "H.264"
    if text.startswith(("vp09", "vp9", "libvpx-vp9")) or "vp9" in text or "vp09" in text:
        return "VP9"
    if (
        text.startswith(("av01", "av1", "libaom-av1", "libsvtav1", "librav1e"))
        or "av01" in text
        or text == "av1"
        or "av1_" in text
        or "_av1" in text
        or "-av1" in text
    ):
        return "AV1"
    return text


def normalize_audio_codec(raw: Any) -> str:
    """Normalize yt-dlp/ffprobe audio codec strings to canonical lowercase names ('aac', 'opus', etc.)."""
    text = str(raw or "").strip().lower()
    if not text or text in {"none", "unknown", "auto"}:
        return ""
    if text.startswith(("mp4a.69", "mp4a.6b")) or text in {"mp3", "libmp3lame"} or "mp3" in text:
        return "mp3"
    if text.startswith("mp4a") or text in {"aac", "libfdk_aac"} or "aac" in text:
        return "aac"
    if "opus" in text:
        return "opus"
    if "vorbis" in text:
        return "vorbis"
    if text == "flac" or "flac" in text:
        return "flac"
    if text == "alac" or "alac" in text:
        return "alac"
    if text in {"ec-3", "eac3", "ec3"} or "eac3" in text:
        return "eac3"
    if text in {"ac-3", "ac3"} or "ac3" in text:
        return "ac3"
    if text == "mp2":
        return "mp2"
    if "dts" in text:
        return "dts"
    return text


def build_codec_format_sort(
    video_codec: str,
    *,
    force_reencode: bool = False,
    conversion_resolution: str = "Source",
    frame_rate: str = "Source",
    video_bitrate: str = "",
    target_ext: str | None = None,
    base_sort: Sequence[str] | None = None,
) -> list[str]:
    """Prepend a yt-dlp ``codec:`` sort directive when stream-select-first can avoid re-encoding.

    Active only when ``force_reencode=False``, no resolution/FPS/bitrate overrides are set,
    ``video_codec`` is one of H.264 / H.265 / VP9 / AV1, and (when ``target_ext`` is given)
    the target container supports muxing that codec.
    """
    existing = list(base_sort) if base_sort is not None else []
    if _coerce_bool_flag(force_reencode, False):
        return existing
    res = str(conversion_resolution or "Source").strip() or "Source"
    fps = str(frame_rate or "Source").strip() or "Source"
    if res != "Source" or fps != "Source" or bool(valid_bitrate(video_bitrate)):
        return existing

    canonical = normalize_video_codec(video_codec)
    codec_sort_token = _CODEC_FORMAT_SORT_MAP.get(canonical)
    if not codec_sort_token:
        return existing

    if target_ext:
        ext = str(target_ext).strip().lower().lstrip(".")
        supported = CONTAINER_SUPPORTED_VIDEO_CODECS.get(ext)
        if supported is not None and canonical not in supported:
            return existing

    filtered = [
        item for item in existing
        if not str(item).strip().lower().startswith(("codec:", "vcodec:"))
    ]
    return [codec_sort_token, *filtered]


def _extract_audio_bitrate(raw_quality) -> str:
    """Extract a numeric kbps bitrate only from audio-bitrate strings (not e.g. '2160p (4K)')."""
    text = str(raw_quality or "").strip()
    if not text:
        return ""
    if text in BITRATE_MAP:
        return BITRATE_MAP[text]
    if text.lower() in {"best available", "best", "source"}:
        return ""
    kbps_match = re.search(r"\b(\d+)\s*kbps\b", text, re.IGNORECASE)
    if kbps_match:
        val = int(kbps_match.group(1))
        return str(val) if 0 < val <= 1000 else ""
    plain_match = re.fullmatch(r"(\d+)\s*k?", text, re.IGNORECASE)
    if plain_match:
        val = int(plain_match.group(1))
        return str(val) if 0 < val <= 1000 else ""
    return ""


def video_conversion_args(settings, target_ext):
    codec_name = settings.get("video_codec", "Auto")
    selected_codec_args = list(VIDEO_CODEC_ARGS.get(codec_name, []))
    resolution = settings.get("conversion_resolution", "Source")
    frame_rate = settings.get("frame_rate", "Source")
    bitrate = valid_bitrate(settings.get("video_bitrate"))
    sample_rate = settings.get("sample_rate", "Source")
    channels = settings.get("channels", "Source")
    force_reencode = _coerce_bool_flag(settings.get("force_reencode"), False)

    # Drop a user codec the target container cannot mux; FFmpeg would fail otherwise.
    supported = CONTAINER_SUPPORTED_VIDEO_CODECS.get(target_ext)
    incompatible_codec = bool(selected_codec_args and supported is not None and codec_name not in supported)
    if incompatible_codec:
        selected_codec_args = []

    has_video_override = (
        bool(selected_codec_args)
        or incompatible_codec
        or resolution != "Source"
        or frame_rate != "Source"
        or bool(bitrate)
    )
    has_audio_override = sample_rate != "Source" or channels != "Source"
    needs_reencode = has_video_override or has_audio_override
    if not needs_reencode:
        return []

    fallback_args = video_fallback_args(target_ext)
    container_supports_copy = supported is None or len(supported) > 0
    if not has_video_override and has_audio_override and not force_reencode and container_supports_copy:
        # Audio-only override in video mode: copy the video stream instead of re-encoding it.
        args = ["-c:v", "copy"] + fallback_args[2:]
    else:
        args = (selected_codec_args or fallback_args[:2]) + fallback_args[2:]

    if resolution != "Source":
        res_match = re.search(r"(\d+)x(\d+)", str(resolution))
        if res_match:
            w, h = res_match.group(1), res_match.group(2)
            args += ["-vf", f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad=ceil(iw/2)*2:ceil(ih/2)*2"]
        else:
            h_match = re.search(r"\d+", str(resolution))
            if h_match:
                h = h_match.group(0)
                args += ["-vf", f"scale=-2:{h}"]

    fps_match = re.search(r"\d+", str(frame_rate))
    if fps_match and frame_rate != "Source":
        args += ["-r", fps_match.group(0)]

    if bitrate:
        args += ["-b:v", bitrate]

    sr_match = re.search(r"\d+", str(sample_rate))
    if sr_match and sample_rate != "Source":
        args += ["-ar", sr_match.group(0)]
    if channels == "Mono":
        args += ["-ac", "1"]
    elif channels == "Stereo":
        args += ["-ac", "2"]

    return args


def audio_conversion_args(settings, target_ext):
    output_format = str(settings.get("output_format") or "").upper()
    args = list(audio_fallback_args(target_ext, output_format))
    if target_ext not in _LOSSLESS_AUDIO_EXTS and output_format != "ALAC":
        bitrate_str = _extract_audio_bitrate(settings.get("quality", ""))
        if bitrate_str:
            args += ["-b:a", f"{bitrate_str}k"]
    sample_rate = settings.get("sample_rate", "Source")
    sr_match = re.search(r"\d+", str(sample_rate))
    if sr_match and sample_rate != "Source":
        # libopus supports only 48/24/16/12/8 kHz. It rejects the two other
        # sample-rate options exposed by the interface, so use its native 48 kHz.
        effective_rate = "48000" if target_ext == "opus" else sr_match.group(0)
        args += ["-ar", effective_rate]
    channels = settings.get("channels", "Source")
    if channels == "Mono":
        args += ["-ac", "1"]
    elif channels == "Stereo":
        args += ["-ac", "2"]
    compression = settings.get("compression_level", "Auto")
    if compression in COMPRESSION_OPTIONS and compression != "Auto" and target_ext in {"flac", "opus"}:
        args += ["-compression_level", str(compression)]
    return args


try:
    from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor
    from yt_dlp.utils import PostProcessingError
except ImportError:
    FFmpegPostProcessor = object

    class PostProcessingError(RuntimeError):  # type: ignore[no-redef]
        pass


def _safe_replace_file(src, dst):
    """Safely replace destination file with retry handling for transient Windows file locks."""
    import time
    for attempt in range(5):
        try:
            if os.path.exists(dst) and src != dst:
                try:
                    os.remove(dst)
                except OSError:
                    pass
            os.replace(src, dst)
            return True
        except OSError:
            time.sleep(0.15 * (attempt + 1))
    return False


def _available_converted_fallback_path(directory, stem, target_ext):
    """Return a unique non-`.ggu-conv.` fallback path when replacing the target fails."""
    candidate = os.path.join(directory, f"{stem}.converted.{target_ext}")
    if not os.path.exists(candidate):
        return candidate
    index = 1
    while True:
        candidate = os.path.join(directory, f"{stem}.converted ({index}).{target_ext}")
        if not os.path.exists(candidate):
            return candidate
        index += 1


def _finalize_converted_output(filename, out_filename, final_filename, target_ext, info):
    """Move converted output into place and remove the replaced source file."""
    if not os.path.exists(out_filename):
        return
    if _safe_replace_file(out_filename, final_filename):
        info["filepath"] = final_filename
    elif os.path.isfile(out_filename) and os.path.getsize(out_filename) > 0:
        dir_name = os.path.dirname(out_filename)
        stem = os.path.splitext(os.path.basename(filename))[0]
        fallback_path = _available_converted_fallback_path(dir_name, stem, target_ext)
        if _safe_replace_file(out_filename, fallback_path):
            logger.warning(
                "Could not replace locked output '%s'; saved converted media to '%s'.",
                final_filename,
                fallback_path,
            )
            info["filepath"] = fallback_path
        else:
            logger.warning(
                "Could not rename temporary converted output '%s' after lock retries.",
                out_filename,
            )
            info["filepath"] = out_filename
    else:
        info["filepath"] = out_filename
    info["ext"] = target_ext
    dest_path = info["filepath"]
    if (
        os.path.normcase(os.path.abspath(dest_path)) == os.path.normcase(os.path.abspath(final_filename))
        and os.path.normcase(os.path.abspath(final_filename)) != os.path.normcase(os.path.abspath(filename))
        and os.path.isfile(final_filename)
        and os.path.getsize(final_filename) > 0
        and os.path.exists(filename)
    ):
        try:
            os.remove(filename)
        except OSError as exc:
            logger.warning("Could not remove replaced source file '%s': %s", filename, exc)


def _temp_conv_filename(dir_name: str, stem: str, target_ext: str) -> str:
    """Build a process- and job-unique temporary conversion filename."""
    return os.path.join(
        dir_name,
        f"{stem}.{os.getpid()}.{uuid.uuid4().hex[:6]}.ggu-conv.{target_ext}",
    )


def _extract_flag_value(args: Sequence[str], *flags: str) -> str:
    """Return the value immediately following any matching flag in *args*, or ''."""
    flag_set = set(flags)
    items = list(args)
    for idx, token in enumerate(items):
        if token in flag_set and idx + 1 < len(items):
            return str(items[idx + 1])
    return ""


def _has_any_flag(args: Sequence[str], flags: frozenset[str] | set[str]) -> bool:
    return any(tok in flags for tok in args)


def _replace_video_codec_arg(args: Sequence[str], new_codec: str) -> list[str]:
    """Return a copy of *args* with `-c:v` / `-vcodec` set to *new_codec*."""
    out = list(args)
    for idx, token in enumerate(out):
        if token in {"-c:v", "-vcodec"} and idx + 1 < len(out):
            out[idx + 1] = new_codec
            return out
    return ["-c:v", new_codec, *out]


def _merge_vf_filter(args: Sequence[str], extra_vf: str) -> list[str]:
    """Append *extra_vf* into an existing `-vf` chain or insert a new `-vf` flag."""
    if not extra_vf:
        return list(args)
    merged: list[str] = []
    idx = 0
    vf_merged = False
    items = list(args)
    while idx < len(items):
        if items[idx] == "-vf" and idx + 1 < len(items):
            merged.extend(["-vf", f"{items[idx + 1]},{extra_vf}"])
            vf_merged = True
            idx += 2
        else:
            merged.append(items[idx])
            idx += 1
    if not vf_merged:
        merged.extend(["-vf", extra_vf])
    return merged


def build_gpu_reencode_args(
    ffmpeg_args: Sequence[str],
    target_ext: str,
    device: ComputeDevice | None,
) -> tuple[list[str], list[str], str]:
    """Rewrite software video encode args for *device* GPU acceleration.

    Returns ``(hw_input_args, hw_output_args, hw_encoder_name)``.
    When no compatible GPU encoder applies (CPU device, legacy container/codec such as
    AVI/libxvid, MPEG/mpeg2video, OGV/libtheora, or `-c:v copy`), returns
    ``([], list(ffmpeg_args), "")``.
    """
    base_args = list(ffmpeg_args)
    if device is None or device.backend in {"cpu", "auto"}:
        return [], base_args, ""

    ext = str(target_ext or "").strip().lower().lstrip(".")
    supported = CONTAINER_SUPPORTED_VIDEO_CODECS.get(ext)
    if supported is not None and len(supported) == 0:
        return [], base_args, ""

    sw_enc = _extract_flag_value(base_args, "-c:v", "-vcodec").strip().lower()
    if not sw_enc or sw_enc == "copy" or sw_enc in _LEGACY_CPU_ONLY_ENCODERS:
        return [], base_args, ""

    family = _SW_ENCODER_TO_HW_FAMILY.get(sw_enc)
    if not family:
        return [], base_args, ""

    hw_enc = device.encoders.get(family)
    if not hw_enc:
        return [], base_args, ""

    has_explicit_bitrate = bool(_extract_flag_value(base_args, "-b:v"))
    has_pix_fmt = bool(_extract_flag_value(base_args, "-pix_fmt"))
    crf_val = _extract_flag_value(base_args, "-crf").strip()

    backend_flags: list[str] = []
    if device.backend == "nvenc":
        backend_flags += ["-preset", "p4", "-rc", "vbr"]
        if not has_explicit_bitrate:
            backend_flags += ["-cq", crf_val or "23"]
        if not has_pix_fmt:
            backend_flags += ["-pix_fmt", "yuv420p"]
    elif device.backend == "qsv":
        backend_flags += ["-preset", "medium"]
        if not has_explicit_bitrate:
            backend_flags += ["-global_quality", crf_val or "23"]
    elif device.backend == "amf":
        backend_flags += ["-quality", "balanced"]
        if not has_explicit_bitrate:
            qp = crf_val or "22"
            backend_flags += ["-rc", "cqp", "-qp_i", qp, "-qp_p", qp]
    elif device.backend == "vaapi":
        if not has_explicit_bitrate:
            backend_flags += ["-qp", crf_val or "23"]
    elif device.backend == "videotoolbox":
        if not has_explicit_bitrate:
            backend_flags += ["-b:v", "5M"]
        if not has_pix_fmt:
            backend_flags += ["-pix_fmt", "yuv420p"]

    hw_out: list[str] = []
    idx = 0
    replaced_vcodec = False
    while idx < len(base_args):
        tok = base_args[idx]
        if tok in {"-c:v", "-vcodec"} and idx + 1 < len(base_args):
            hw_out.extend(["-c:v", hw_enc, *device.encoder_args, *backend_flags])
            replaced_vcodec = True
            idx += 2
            continue
        if tok in {"-crf", "-preset"} and idx + 1 < len(base_args):
            # Drop software-only CRF/preset flags replaced by backend-specific flags.
            idx += 2
            continue
        if tok == "-pix_fmt" and idx + 1 < len(base_args) and device.backend in {"qsv", "vaapi"}:
            # QSV/VAAPI hardware pipelines manage surface pixel formats via hwaccel/hwupload.
            idx += 2
            continue
        hw_out.append(tok)
        idx += 1

    if not replaced_vcodec:
        return [], base_args, ""

    if device.backend == "vaapi":
        hw_out = _merge_vf_filter(hw_out, "format=nv12,hwupload")

    return list(device.hwaccel_args), hw_out, hw_enc


def _probe_file_codecs(filepath: str, ffmpeg_path: str = "") -> tuple[str, str]:
    """Run a fast ffprobe stream inspection and return normalized ``(vcodec, acodec)``."""
    ffprobe_exe = get_ffprobe_binary_path(ffmpeg_path)
    if not ffprobe_exe:
        return "", ""
    cmd = [
        ffprobe_exe,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_streams",
        str(filepath),
    ]
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        res = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            creationflags=creationflags,
        )
        if res.returncode != 0 or not (res.stdout or "").strip():
            return "", ""
        payload = json.loads(res.stdout)
        raw_v = ""
        raw_a = ""
        for stream in payload.get("streams") or []:
            if not isinstance(stream, dict):
                continue
            ctype = str(stream.get("codec_type") or "").lower()
            if ctype == "video" and not raw_v:
                disp = stream.get("disposition") or {}
                if isinstance(disp, dict) and disp.get("attached_pic"):
                    continue
                raw_v = str(stream.get("codec_name") or "")
            elif ctype == "audio" and not raw_a:
                raw_a = str(stream.get("codec_name") or "")
        return normalize_video_codec(raw_v), normalize_audio_codec(raw_a)
    except Exception:
        return "", ""


def _extract_codecs_from_info(info: dict[str, Any] | None) -> tuple[str, str, bool]:
    """Return ``(vcodec, acodec, audio_explicitly_none)`` extracted from a yt-dlp *info* dict."""
    if not isinstance(info, dict):
        return "", "", False

    raw_vcodecs: list[Any] = []
    raw_acodecs: list[Any] = []

    def _collect(entry: dict[str, Any]) -> None:
        if "vcodec" in entry:
            raw_vcodecs.append(entry.get("vcodec"))
        if "acodec" in entry:
            raw_acodecs.append(entry.get("acodec"))
        for subkey in ("requested_formats", "requested_downloads"):
            items = entry.get(subkey)
            if isinstance(items, (list, tuple)):
                for sub in items:
                    if isinstance(sub, dict):
                        _collect(sub)

    _collect(info)

    vcodec = ""
    for candidate in raw_vcodecs:
        norm = normalize_video_codec(candidate)
        if norm:
            vcodec = norm
            break

    acodec = ""
    for candidate in raw_acodecs:
        norm = normalize_audio_codec(candidate)
        if norm:
            acodec = norm
            break

    audio_explicitly_none = (
        not acodec
        and bool(raw_acodecs)
        and all(str(val or "").strip().lower() == "none" for val in raw_acodecs)
    )
    return vcodec, acodec, audio_explicitly_none


def _probe_output_stream_counts(filepath: str, ffmpeg_path: str = "") -> tuple[bool, int, int]:
    """Probe *filepath* via ffprobe and return ``(probed_ok, video_count, audio_count)``."""
    ffprobe_exe = get_ffprobe_binary_path(ffmpeg_path)
    if not ffprobe_exe or not filepath or not os.path.isfile(filepath):
        return False, 0, 0
    cmd = [
        ffprobe_exe,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_streams",
        str(filepath),
    ]
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        res = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=creationflags,
        )
        if res.returncode != 0 or not (res.stdout or "").strip():
            return False, 0, 0
        payload = json.loads(res.stdout)
        v_count = 0
        a_count = 0
        for stream in payload.get("streams") or []:
            if not isinstance(stream, dict):
                continue
            ctype = str(stream.get("codec_type") or "").lower()
            if ctype == "video":
                disp = stream.get("disposition") or {}
                if isinstance(disp, dict) and disp.get("attached_pic"):
                    continue
                v_count += 1
            elif ctype == "audio":
                a_count += 1
        return True, v_count, a_count
    except Exception:
        return False, 0, 0


def _verify_encoded_output_streams(
    filepath: str,
    *,
    expect_audio: bool = False,
    ffmpeg_path: str = "",
) -> None:
    """Verify converted video output contains >= 1 video stream (and audio if input had audio)."""
    probed_ok, v_count, a_count = _probe_output_stream_counts(filepath, ffmpeg_path=ffmpeg_path)
    if not probed_ok:
        return
    if v_count < 1 or (expect_audio and a_count < 1):
        try:
            os.remove(filepath)
        except OSError:
            pass
        raise PostProcessingError(
            f"Converted output '{os.path.basename(filepath)}' failed stream integrity check "
            f"(video_streams={v_count}, audio_streams={a_count}, expect_audio={expect_audio})."
        )


def _apply_container_encode_profile(args: Sequence[str], target_ext: str, *, action: str) -> list[str]:
    """Ensure container-specific muxer/stream-mapping/compatibility flags are present when needed."""
    out = list(args)
    ext = str(target_ext or "").strip().lower().lstrip(".")
    if action == "skip":
        return out

    if ext == "ts":
        if "-map" not in out:
            out = ["-map", "0:v:0", "-map", "0:a:0?", *out]
        if "-f" not in out:
            out.extend(["-f", "mpegts"])
        return out

    if ext == "3gp" and action == "transcode":
        sw_enc = _extract_flag_value(out, "-c:v", "-vcodec").strip().lower()
        if sw_enc in {"libx264", "h264"}:
            if "-profile:v" not in out:
                out.extend(["-profile:v", "baseline", "-level", "3.0"])
            if "-pix_fmt" not in out:
                out.extend(["-pix_fmt", "yuv420p"])
        if "-vf" not in out and "-filter:v" not in out:
            out = _merge_vf_filter(out, "scale=trunc(iw/2)*2:trunc(ih/2)*2")
        if "-ac" not in out:
            out.extend(["-ac", "2"])
        if "-ar" not in out:
            out.extend(["-ar", "44100"])
        if "-b:a" not in out:
            out.extend(["-b:a", "128k"])
        if "-f" not in out:
            out.extend(["-f", "3gp"])
        return out

    if ext in {"mov", "m4v"} and action == "transcode":
        sw_enc = _extract_flag_value(out, "-c:v", "-vcodec").strip().lower()
        if sw_enc in {"libx264", "libx265"} and "-pix_fmt" not in out:
            out.extend(["-pix_fmt", "yuv420p"])
        if "-f" not in out:
            out.extend(["-f", "ipod" if ext == "m4v" else "mov"])
        return out

    if ext == "webm" and action in {"transcode", "video_copy_audio_encode"}:
        if "-b:a" not in out and _extract_flag_value(out, "-c:a", "-acodec") == "libopus":
            out.extend(["-b:a", "160k"])
        if "-f" not in out:
            out.extend(["-f", "webm"])
        return out

    return out


class FFmpegCustomReencodePP(FFmpegPostProcessor):
    """Convert a video file locally with smart passthrough and GPU acceleration."""

    def __init__(
        self,
        downloader,
        target_ext,
        ffmpeg_args,
        trim_args: list[str] | None = None,
        *,
        force_reencode: bool | None = None,
        video_codec: str | None = None,
        settings: dict[str, Any] | None = None,
        device_id: str | None = None,
        ffmpeg_path: str = "",
    ):
        super().__init__(downloader)
        self.target_ext = str(target_ext or "").strip().lower().lstrip(".")
        self.ffmpeg_args = list(ffmpeg_args or [])
        self.trim_args = list(trim_args or [])
        cfg = dict(settings) if isinstance(settings, dict) else {}
        self.settings = cfg
        raw_force = cfg.get("force_reencode", False) if force_reencode is None else force_reencode
        self.force_reencode = _coerce_bool_flag(raw_force, False)
        if video_codec is not None:
            self.video_codec = str(video_codec or "Auto").strip() or "Auto"
            self._explicit_video_codec = True
        elif "video_codec" in cfg:
            self.video_codec = str(cfg.get("video_codec") or "Auto").strip() or "Auto"
            self._explicit_video_codec = True
        else:
            self.video_codec = "Auto"
            self._explicit_video_codec = False
        self.device_id = (
            device_id
            if device_id is not None
            else str(cfg.get("converter_device") or "auto").strip() or "auto"
        )
        self.ffmpeg_path = str(ffmpeg_path or cfg.get("ffmpeg_path") or "").strip()
        self.last_hwaccel_args: list[str] = []
        self.last_used_gpu: bool = False
        self.last_encoder: str = ""
        self.last_mode: str = ""
        self._last_expect_audio: bool = False

    def _resolve_ffmpeg_exe(self) -> str:
        """Resolve FFmpeg binary path from explicit path, yt-dlp location, bundled default, or PATH."""
        candidates: list[str] = []
        if self.ffmpeg_path:
            candidates.append(self.ffmpeg_path)
        if hasattr(self, "get_param"):
            try:
                loc = self.get_param("ffmpeg_location")
                if loc:
                    candidates.append(str(loc))
            except Exception:
                pass
        exe_attr = getattr(self, "executable", None)
        if exe_attr and os.path.isfile(str(exe_attr)):
            candidates.append(str(exe_attr))
        paths_map = getattr(self, "_paths", None)
        if isinstance(paths_map, dict):
            mapped = paths_map.get("ffmpeg")
            if mapped and os.path.isfile(str(mapped)):
                candidates.append(str(mapped))
        default_ffmpeg = get_default_ffmpeg_path()
        if default_ffmpeg:
            candidates.append(str(default_ffmpeg))
        path_ffmpeg = shutil.which("ffmpeg")
        if path_ffmpeg:
            candidates.append(path_ffmpeg)

        exe_name = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
        for raw in candidates:
            p = Path(raw)
            if p.is_file():
                return str(p)
            if p.is_dir():
                inner = p / exe_name
                if inner.is_file():
                    return str(inner)
                continue
            if raw:
                return raw
        return ""

    def _target_video_codec(self) -> str:
        """Return canonical target video codec ('H.264', 'H.265', 'VP9', 'AV1') or '' for Auto."""
        if self._explicit_video_codec:
            return normalize_video_codec(self.video_codec)
        sw_enc = _extract_flag_value(self.ffmpeg_args, "-c:v", "-vcodec").strip().lower()
        if not sw_enc or sw_enc == "copy":
            return ""
        return normalize_video_codec(sw_enc)

    def _inspect_source_codecs(self, filename: str, info: dict[str, Any]) -> tuple[str, str, bool]:
        vcodec, acodec, audio_explicitly_none = _extract_codecs_from_info(info)
        if not vcodec or (not acodec and not audio_explicitly_none):
            probed_v, probed_a = _probe_file_codecs(filename, ffmpeg_path=self._resolve_ffmpeg_exe())
            if not vcodec and probed_v:
                vcodec = probed_v
            if not acodec and not audio_explicitly_none and probed_a:
                acodec = probed_a
        return vcodec, acodec, audio_explicitly_none

    def _plan_execution(
        self,
        filename: str,
        info: dict[str, Any],
        source_ext: str,
    ) -> tuple[str, list[str]]:
        """Decide between skip, `-c copy` remux, `-c:v copy` audio-only encode, or full transcode."""
        raw_args = list(self.ffmpeg_args)
        base_args = raw_args or list(video_fallback_args(self.target_ext))
        actual_vcodec, actual_acodec, audio_explicitly_none = self._inspect_source_codecs(filename, info)
        self._last_expect_audio = bool(actual_acodec) and not audio_explicitly_none

        if self.force_reencode or self.trim_args:
            return "transcode", _apply_container_encode_profile(base_args, self.target_ext, action="transcode")

        supported_video = CONTAINER_SUPPORTED_VIDEO_CODECS.get(self.target_ext)
        if supported_video is not None and len(supported_video) == 0:
            # Legacy container (AVI/MPEG/OGV/3GP): always transcode to container's CPU codec.
            return "transcode", _apply_container_encode_profile(base_args, self.target_ext, action="transcode")

        has_video_filters = _has_any_flag(raw_args, _VIDEO_FILTER_FLAGS)
        has_audio_overrides = _has_any_flag(raw_args, _AUDIO_OVERRIDE_FLAGS)

        sw_enc = _extract_flag_value(raw_args, "-c:v", "-vcodec").strip().lower()
        target_vcodec = self._target_video_codec()

        if (
            source_ext == self.target_ext
            and not has_video_filters
            and not has_audio_overrides
            and not target_vcodec
            and sw_enc in ("", "copy")
            and (supported_video is None or len(supported_video) > 0)
        ):
            return "skip", []

        # If caller asked for -c:v copy (e.g. audio-only override) but actual vcodec is
        # known and incompatible with target_ext, upgrade to container fallback transcode.
        if sw_enc == "copy":
            if actual_vcodec and supported_video is not None and actual_vcodec not in supported_video:
                fallback_v = video_fallback_args(self.target_ext)[1]
                return "transcode", _apply_container_encode_profile(
                    _replace_video_codec_arg(base_args, fallback_v),
                    self.target_ext,
                    action="transcode",
                )
            if has_audio_overrides or has_video_filters:
                return "video_copy_audio_encode", _apply_container_encode_profile(
                    base_args, self.target_ext, action="video_copy_audio_encode"
                )

        if has_video_filters or not actual_vcodec:
            return "transcode", _apply_container_encode_profile(base_args, self.target_ext, action="transcode")

        vcodec_supported = supported_video is None or actual_vcodec in supported_video
        vcodec_matches_target = (not target_vcodec) or (actual_vcodec == target_vcodec)
        if not (vcodec_supported and vcodec_matches_target):
            return "transcode", _apply_container_encode_profile(base_args, self.target_ext, action="transcode")

        # Video stream is already compatible and matches target codec -> never re-encode video!
        supported_audio = CONTAINER_SUPPORTED_AUDIO_CODECS.get(self.target_ext)
        audio_compatible = (
            audio_explicitly_none
            or (
                bool(actual_acodec)
                and (supported_audio is None or actual_acodec in supported_audio)
            )
            or (not actual_acodec and source_ext == self.target_ext)
        )

        if not has_audio_overrides and audio_compatible:
            if source_ext == self.target_ext:
                return "skip", []
            return "remux_copy", _apply_container_encode_profile(["-c", "copy"], self.target_ext, action="remux_copy")

        return "video_copy_audio_encode", _apply_container_encode_profile(
            _replace_video_codec_arg(base_args, "copy"),
            self.target_ext,
            action="video_copy_audio_encode",
        )

    def _select_hardware_args(self, cpu_args: list[str]) -> tuple[list[str], list[str], str, ComputeDevice | None]:
        """Resolve and self-test a GPU encoder for *cpu_args*, returning CPU args on fallback."""
        wanted_id = (self.device_id or "auto").strip().lower()
        if wanted_id in {"cpu", "software"}:
            return [], cpu_args, "", None

        ffmpeg_exe = self._resolve_ffmpeg_exe()
        devices = get_cached_compute_devices()
        if not devices and ffmpeg_exe:
            try:
                devices = detect_compute_devices(ffmpeg_path=ffmpeg_exe)
            except Exception as exc:
                logger.debug("Hardware device detection failed; falling back to CPU: %s", exc)
                devices = ()

        device = resolve_compute_device(self.device_id, devices)
        if device is None or device.backend in {"cpu", "auto"}:
            return [], cpu_args, "", None

        hw_in_args, hw_out_args, hw_enc = build_gpu_reencode_args(cpu_args, self.target_ext, device)
        if not hw_enc:
            return [], cpu_args, "", None

        if not verify_encoder_self_test(
            ffmpeg_exe,
            hw_enc,
            hwaccel_args=device.hwaccel_args,
            encoder_args=device.encoder_args,
        ):
            logger.info(
                "Hardware encoder '%s' failed self-test; falling back to CPU encoder.",
                hw_enc,
            )
            return [], cpu_args, "", None

        return hw_in_args, hw_out_args, hw_enc, device

    def _invoke_ffmpeg(
        self,
        filename: str,
        out_filename: str,
        output_args: list[str],
        input_args: list[str] | None = None,
    ) -> None:
        """Invoke yt-dlp's FFmpeg runner, passing input args (e.g. `-hwaccel`) before `-i`."""
        in_args = list(input_args or [])
        has_custom_run_ffmpeg = "run_ffmpeg" in self.__dict__ or (
            type(self).run_ffmpeg is not FFmpegPostProcessor.run_ffmpeg
        )
        if in_args and not has_custom_run_ffmpeg and hasattr(self, "real_run_ffmpeg"):
            self.real_run_ffmpeg([(filename, in_args)], [(out_filename, output_args)])
        else:
            self.run_ffmpeg(filename, out_filename, output_args)

    def _cleanup_partial(self, path: str) -> None:
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass

    def run(self, info):
        filename = info.get("filepath")
        if not filename or not os.path.exists(filename):
            return [], info

        dir_name, base_name = os.path.split(filename)
        stem, raw_ext = os.path.splitext(base_name)
        source_ext = raw_ext[1:].lower() if raw_ext else str(info.get("ext") or "").strip().lower().lstrip(".")

        self.last_hwaccel_args = []
        self.last_used_gpu = False
        self.last_encoder = ""
        self.last_mode = ""

        action, planned_args = self._plan_execution(filename, info, source_ext)
        self.last_mode = action

        if action == "skip":
            self.last_encoder = "copy"
            msg = (
                f"Smart passthrough: source already matches target {self.target_ext.upper()} codecs; "
                "skipping re-encode (0% transcode)."
            )
            logger.info(msg)
            self.to_screen(f"[FFmpeg] {msg}")
            return [], info

        out_filename = _temp_conv_filename(dir_name, stem, self.target_ext)
        cpu_run_args = list(planned_args) + list(self.trim_args)
        is_custom_runner = (
            "run_ffmpeg" in self.__dict__
            or "real_run_ffmpeg" in self.__dict__
            or (type(self).run_ffmpeg is not FFmpegPostProcessor.run_ffmpeg)
        )

        if action == "remux_copy":
            self.last_encoder = "copy"
            msg = f"Smart passthrough: remuxing to {self.target_ext} with -c copy (no re-encode)..."
            logger.info(msg)
            self.to_screen(f"[FFmpeg] {msg}")
            try:
                self._invoke_ffmpeg(filename, out_filename, cpu_run_args)
            except Exception:
                self._cleanup_partial(out_filename)
                raise
        elif action == "video_copy_audio_encode":
            self.last_encoder = "copy"
            msg = f"Copying video stream (-c:v copy) and re-encoding audio to {self.target_ext}..."
            logger.info(msg)
            self.to_screen(f"[FFmpeg] {msg}")
            try:
                self._invoke_ffmpeg(filename, out_filename, cpu_run_args)
            except Exception:
                self._cleanup_partial(out_filename)
                raise
        else:
            hw_in_args, hw_out_args, hw_enc, device = self._select_hardware_args(planned_args)
            if hw_enc:
                hw_run_args = list(hw_out_args) + list(self.trim_args)
                self.last_hwaccel_args = list(hw_in_args)
                self.last_used_gpu = True
                self.last_encoder = hw_enc
                label = device.display_label if device is not None else hw_enc
                msg = f"Hardware re-encoding to {self.target_ext} using {hw_enc} ({label})..."
                logger.info(msg)
                self.to_screen(f"[FFmpeg] {msg}")
                hw_failed_exc: Exception | None = None
                try:
                    with _GPU_ENCODE_SEMAPHORE:
                        self._invoke_ffmpeg(filename, out_filename, hw_run_args, input_args=hw_in_args)
                except Exception as exc:
                    if exc.__class__.__name__ in {"DownloadCancelled", "_JobPaused"}:
                        self._cleanup_partial(out_filename)
                        raise
                    hw_failed_exc = exc
                    self._cleanup_partial(out_filename)

                if hw_failed_exc is not None:
                    self.last_hwaccel_args = []
                    self.last_used_gpu = False
                    self.last_encoder = _extract_flag_value(cpu_run_args, "-c:v", "-vcodec")
                    logger.warning(
                        "Hardware encode using '%s' failed (%s); falling back to CPU encoder '%s'.",
                        hw_enc,
                        hw_failed_exc,
                        self.last_encoder or "software",
                    )
                    self.to_screen(
                        f"[FFmpeg] Hardware encode ({hw_enc}) failed; retrying with CPU encoder..."
                    )
                    try:
                        self._invoke_ffmpeg(filename, out_filename, cpu_run_args)
                    except Exception:
                        self._cleanup_partial(out_filename)
                        raise
            else:
                self.last_encoder = _extract_flag_value(cpu_run_args, "-c:v", "-vcodec")
                msg = f"Re-encoding media to {self.target_ext} with custom parameters..."
                logger.info(msg)
                self.to_screen(f"[FFmpeg] {msg}")
                try:
                    self._invoke_ffmpeg(filename, out_filename, cpu_run_args)
                except Exception:
                    self._cleanup_partial(out_filename)
                    raise

        if not is_custom_runner:
            _verify_encoded_output_streams(
                out_filename,
                expect_audio=self._last_expect_audio,
                ffmpeg_path=self._resolve_ffmpeg_exe(),
            )

        final_filename = _available_final_path(dir_name, stem, self.target_ext, filename)
        _finalize_converted_output(filename, out_filename, final_filename, self.target_ext, info)
        return [], info


def _parse_kbps(value) -> float | None:
    """Parse numeric kbps from float/int or strings like '320k' / '128 kbps'."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        val = float(value)
        return val if val > 0 else None
    text = str(value).strip().lower()
    if not text:
        return None
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(?:kbps|k)?", text)
    if not match:
        return None
    val = float(match.group(1))
    return val if val > 0 else None


class FFmpegCustomAudioConvertPP(FFmpegPostProcessor):
    """Convert any supported audio target with ffmpeg, including WMA, AIFF, and OGG."""

    _OVERRIDE_FLAGS = {"-b:a", "-ar", "-ac", "-compression_level"}
    _DEFAULT_AUDIO_BITRATES = {"320k"}
    # Codecs that are themselves the user's request (lossless/explicit targets):
    # matching containers must still be re-encoded, e.g. ALAC inside .m4a.
    _MUST_ENCODE_CODECS = {"alac", "flac", "pcm_s16le", "pcm_s16be", "wmav2"}

    def __init__(self, downloader, target_ext, ffmpeg_args, trim_args: list[str] | None = None):
        super().__init__(downloader)
        self.target_ext = target_ext
        self.ffmpeg_args = list(ffmpeg_args or [])
        self.trim_args = list(trim_args or [])

    def _is_passthrough(self, source_ext: str, source_abr: float | int | None = None) -> bool:
        """True when the file already matches the target and no user override
        (bitrate mismatch/upgrade, sample-rate/channels/compression, trim, or explicit codec demand)
        requires a re-encode."""
        if source_ext != self.target_ext:
            return False
        if self.trim_args:
            return False
        args = self.ffmpeg_args
        src_kbps = _parse_kbps(source_abr)
        for idx, flag in enumerate(args):
            if flag not in self._OVERRIDE_FLAGS:
                continue
            if flag == "-b:a":
                bitrate = str(args[idx + 1]).lower() if idx + 1 < len(args) else ""
                req_kbps = _parse_kbps(bitrate)
                if src_kbps is not None and req_kbps is not None:
                    if bitrate in self._DEFAULT_AUDIO_BITRATES:
                        if src_kbps >= req_kbps:
                            continue
                    elif abs(src_kbps - req_kbps) <= 1.0:
                        continue
                    return False
                if bitrate in self._DEFAULT_AUDIO_BITRATES:
                    continue
            return False
        if "-c:a" in args:
            idx = args.index("-c:a")
            if idx + 1 < len(args) and str(args[idx + 1]).lower() in self._MUST_ENCODE_CODECS:
                return False
        return True

    def run(self, info):
        filename = info.get("filepath")
        if not filename or not os.path.exists(filename):
            return [], info

        dir_name, base_name = os.path.split(filename)
        stem = os.path.splitext(base_name)[0]
        source_ext = os.path.splitext(base_name)[1][1:].lower()
        source_abr = info.get("abr") or info.get("tbr")
        if source_abr is None:
            for item in info.get("requested_downloads") or []:
                if isinstance(item, dict) and (item.get("abr") or item.get("tbr")):
                    source_abr = item.get("abr") or item.get("tbr")
                    break
        if self._is_passthrough(source_ext, source_abr=source_abr):
            self.to_screen(f"[FFmpeg] {self.target_ext.upper()} already matches the selected output; keeping the original file.")
            return [], info

        out_filename = _temp_conv_filename(dir_name, stem, self.target_ext)
        final_filename = _available_final_path(dir_name, stem, self.target_ext, filename)
        self.to_screen(f"[FFmpeg] Converting audio to {self.target_ext}...")
        run_args = list(self.ffmpeg_args) + list(self.trim_args)
        try:
            self.run_ffmpeg(filename, out_filename, run_args)
        except Exception:
            # Never leave a partial .ggu-conv twin beside the original on failure.
            if os.path.exists(out_filename):
                try:
                    os.remove(out_filename)
                except OSError:
                    pass
            raise
        _finalize_converted_output(filename, out_filename, final_filename, self.target_ext, info)
        return [], info


def _available_final_path(directory, stem, target_ext, source_filename):
    """Avoid replacing a completed file that happens to share the target name."""
    candidate = os.path.join(directory, f"{stem}.{target_ext}")
    if (
        os.path.normcase(os.path.abspath(candidate))
        == os.path.normcase(os.path.abspath(source_filename))
        or not os.path.exists(candidate)
    ):
        return candidate
    index = 1
    while True:
        candidate = os.path.join(directory, f"{stem} ({index}).{target_ext}")
        if not os.path.exists(candidate):
            return candidate
        index += 1


_PID_CONV_MARKER_RE = re.compile(r"\.(\d+)\.[0-9a-f]{6}\.ggu-conv\.", re.IGNORECASE)


def _extract_sidecar_stem(name: str) -> str:
    """Return the normalized base stem for sidecar/part/fragment matching."""
    base = re.sub(r"\.part-frag\d+\.part$", "", name, flags=re.IGNORECASE)
    lower = base.casefold()
    if lower.endswith(".part") or lower.endswith(".ytdl"):
        base = base[:-5]
    stem = os.path.splitext(base)[0]
    stem = re.sub(r"(?:\.\d+\.[0-9a-f]{6})?\.ggu-conv$", "", stem, flags=re.IGNORECASE)
    stem = re.sub(r"\.ggu-converted$", "", stem, flags=re.IGNORECASE)
    stem = re.sub(r"\.temp$", "", stem, flags=re.IGNORECASE)
    stem = re.sub(r"\.f\d+$", "", stem, flags=re.IGNORECASE)
    return stem.casefold()


def clean_video_sidecars(
    output_dir,
    started_at=0,
    target_ext="",
    protected_paths=None,
    *,
    allowed_stems=None,
    include_active_parts: bool = True,
    owner_pid: int | None = None,
):
    """Keep the requested media file and remove matching temporary sidecars and stream fragments."""
    if not output_dir or not os.path.isdir(output_dir):
        return 0

    protected_set = {
        os.path.normcase(os.path.abspath(p))
        for p in (protected_paths or ())
        if isinstance(p, str) and p
    }
    protected_stems = {
        _extract_sidecar_stem(os.path.basename(p))
        for p in (protected_paths or ())
        if isinstance(p, str) and p
    }
    normalized_allowed = (
        {str(s).casefold() for s in allowed_stems if s}
        if allowed_stems is not None
        else None
    )

    def _is_protected(path):
        return os.path.normcase(os.path.abspath(path)) in protected_set

    def _is_foreign_pid_conv(name):
        if owner_pid is None:
            return False
        match = _PID_CONV_MARKER_RE.search(name)
        return bool(match and int(match.group(1)) != int(owner_pid))

    def _is_recent(path):
        if started_at == 0:
            return True
        try:
            return os.path.getmtime(path) >= started_at - 2
        except OSError:
            return False

    target_ext = (target_ext or "").lower().lstrip(".")
    removed = 0
    removed_paths = set()

    for root, dirs, names in os.walk(output_dir):
        # Never enter another job's isolated .ggu_work_* staging directory.
        dirs[:] = [d for d in dirs if not d.startswith(".ggu_work_")]

        finished_media = []
        for name in names:
            path = os.path.join(root, name)
            if not os.path.isfile(path):
                continue
            if target_ext and not name.casefold().endswith(f".{target_ext}"):
                continue
            cf = name.casefold()
            if (
                re.search(r"\.f\d+\.", name, re.IGNORECASE)
                or ".temp." in cf
                or ".part" in cf
                or ".ytdl" in cf
                or ".ggu-conv." in cf
                or ".ggu-converted." in cf
            ) and not _is_protected(path):
                continue
            if _is_recent(path):
                finished_media.append(name)

        part_stems = (
            normalized_allowed
            if normalized_allowed is not None
            else ({os.path.splitext(fn)[0].casefold() for fn in finished_media} | protected_stems)
        )

        # 1. Clean explicit temporary sidecar markers (.ggu-conv, .ggu-converted, .temp, .part, .ytdl)
        for name in names:
            cf = name.casefold()
            is_part_marker = cf.endswith(".part") or cf.endswith(".ytdl")
            is_conv_or_temp = (
                ".ggu-conv." in cf
                or ".ggu-converted." in cf
                or ".temp." in cf
            )
            if not (is_part_marker or is_conv_or_temp):
                continue
            if _is_foreign_pid_conv(name):
                continue
            if is_part_marker:
                if not include_active_parts or _extract_sidecar_stem(name) not in part_stems:
                    continue
            elif normalized_allowed is not None and _extract_sidecar_stem(name) not in normalized_allowed:
                continue
            path = os.path.join(root, name)
            if _is_protected(path):
                continue
            if os.path.isfile(path) and _is_recent(path):
                try:
                    os.remove(path)
                    removed_paths.add(path)
                    removed += 1
                except OSError:
                    pass

        # 2. Clean matching stream format fragments (.f251, .f398, etc.) for finished files
        for final_name in finished_media:
            stem = os.path.splitext(final_name)[0]
            if normalized_allowed is not None and stem.casefold() not in normalized_allowed:
                continue
            fragment_re = re.compile(rf"^{re.escape(stem)}\.f\d+\.", re.IGNORECASE)
            for name in names:
                if name == final_name:
                    continue
                path = os.path.join(root, name)
                if path in removed_paths or _is_protected(path) or not os.path.isfile(path):
                    continue
                if fragment_re.match(name) and _is_recent(path):
                    try:
                        os.remove(path)
                        removed_paths.add(path)
                        removed += 1
                    except OSError:
                        pass
    return removed


def output_template(settings, output_dir, target_ext):
    pattern = settings.get("filename_pattern", "").strip()
    if not pattern:
        if settings.get("format", "video") == "video":
            pattern = "%(title)s [%(height)sp]"
        else:
            output_format = str(settings.get("output_format") or "").upper()
            is_lossless = str(target_ext or "").lower() in _LOSSLESS_AUDIO_EXTS or output_format == "ALAC"
            bitrate = "" if is_lossless else _extract_audio_bitrate(settings.get("quality", ""))
            pattern = f"%(title)s [{bitrate}kbps]" if bitrate else "%(title)s"
    if "%(ext)" not in pattern:
        pattern += ".%(ext)s"
    return os.path.join(output_dir, pattern)
