"""Pure conversion and output-file policy helpers."""

import logging
import os
import re
import uuid

from ..core.constants import BITRATE_MAP, COMPRESSION_OPTIONS, VIDEO_CODEC_ARGS

logger = logging.getLogger(__name__)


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
    "m4v": {"H.264", "H.265", "AV1"},
    "mov": {"H.264", "H.265", "AV1"},
    "mkv": {"H.264", "H.265", "VP9", "AV1"},
    "webm": {"VP9", "AV1"},
    "ts": {"H.264", "H.265"},
    "flv": {"H.264"},
    "avi": set(),
    "mpeg": set(),
    "ogv": set(),
    "3gp": {"H.264"},
}

_LOSSLESS_AUDIO_EXTS = {"wav", "flac", "aiff", "alac"}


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

    # Drop a user codec the target container cannot mux; FFmpeg would fail otherwise.
    supported = CONTAINER_SUPPORTED_VIDEO_CODECS.get(target_ext)
    incompatible_codec = bool(selected_codec_args and supported is not None and codec_name not in supported)
    if incompatible_codec:
        selected_codec_args = []

    needs_reencode = (
        bool(selected_codec_args)
        or incompatible_codec
        or resolution != "Source"
        or frame_rate != "Source"
        or bool(bitrate)
        or sample_rate != "Source"
        or channels != "Source"
    )
    if not needs_reencode:
        return []

    fallback_args = video_fallback_args(target_ext)
    args = selected_codec_args or fallback_args[:2]
    args += fallback_args[2:]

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
except ImportError:
    FFmpegPostProcessor = object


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


class FFmpegCustomReencodePP(FFmpegPostProcessor):
    """Convert a video file locally when advanced conversion options are used."""

    def __init__(self, downloader, target_ext, ffmpeg_args, trim_args: list[str] | None = None):
        super().__init__(downloader)
        self.target_ext = target_ext
        self.ffmpeg_args = list(ffmpeg_args or [])
        self.trim_args = list(trim_args or [])

    def run(self, info):
        filename = info.get("filepath")
        if not filename or not os.path.exists(filename):
            return [], info
        dir_name, base_name = os.path.split(filename)
        stem = os.path.splitext(base_name)[0]
        out_filename = _temp_conv_filename(dir_name, stem, self.target_ext)
        self.to_screen(f"[FFmpeg] Re-encoding media to {self.target_ext} with custom parameters...")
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
