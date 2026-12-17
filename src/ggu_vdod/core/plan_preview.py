"""Pure-Python download execution plan & redacted CLI preview builder (zero PySide6 imports)."""

from __future__ import annotations

from dataclasses import dataclass
import re
import shlex
from typing import Any, Literal

from ..config.manager import (
    _coerce_bool,
    default_settings,
    normalize_sponsorblock_categories,
    normalize_sponsorblock_mode,
)
from ..conversion.options import (
    CONTAINER_SUPPORTED_AUDIO_CODECS,
    CONTAINER_SUPPORTED_VIDEO_CODECS,
    FFmpegCustomAudioConvertPP,
    _extract_audio_bitrate,
    _extract_flag_value,
    audio_conversion_args,
    build_codec_format_sort,
    build_gpu_reencode_args,
    normalize_audio_codec,
    normalize_video_codec,
    output_template,
    valid_bitrate,
    video_conversion_args,
    video_fallback_args,
)
from ..converter.hardware import get_cached_compute_devices, resolve_compute_device
from .constants import (
    AUDIO_FORMAT_EXTENSIONS,
    COMPRESSION_OPTIONS,
    DEFAULT_SPONSORBLOCK_CATEGORIES,
    HEIGHT_MAP,
    VIDEO_CODEC_ARGS,
    VIDEO_FORMAT_EXTENSIONS,
)

ExecutionMode = Literal["instant_remux", "transcode"]

REDACTED_COOKIES_PLACEHOLDER = "<REDACTED_COOKIES_PATH>"

_VIDEO_EXT_LOOKUP = {k.upper(): v.lower() for k, v in VIDEO_FORMAT_EXTENSIONS.items()}
_AUDIO_EXT_LOOKUP = {k.upper(): v.lower() for k, v in AUDIO_FORMAT_EXTENSIONS.items()}

_FRIENDLY_RES_LABELS = {
    "3840x2160": "2160p",
    "2560x1440": "1440p",
    "1920x1080": "1080p",
    "1280x720": "720p",
    "854x480": "480p",
    "640x360": "360p",
}

_MERGE_CONTAINERS = frozenset(
    {"mp4", "mkv", "webm", "ogv", "flv", "avi", "mpeg", "mov", "m4v", "ts", "3gp"}
)

_BROWSER_COOKIES_SKIP = frozenset({"", "None", "custom", "Custom cookies.txt file..."})


@dataclass(frozen=True)
class DownloadPlan:
    """Structured pre-download execution plan and redacted yt-dlp CLI command."""

    execution_mode: ExecutionMode
    reason: str
    format_summary: str
    active_overrides: list[str]
    cli_command: str
    has_redacted_secrets: bool
    mode: Literal["video", "audio"] = "video"
    container: str = "MP4"
    target_ext: str = "mp4"
    quality: str = "Best available"
    format_selector: str = ""
    output_template: str = ""
    preset_id: str = ""
    gpu_encoder: str = ""
    gpu_label: str = ""


def _redact_url_credentials(raw_url: str) -> tuple[str, bool]:
    """Redact userinfo passwords in URLs as ``scheme://user:***@host:port``."""
    text = (raw_url or "").strip()
    if not text:
        return "", False

    scheme_match = re.match(r"^([a-zA-Z][a-zA-Z0-9+.-]*://)(.*)$", text)
    if scheme_match:
        scheme, remainder = scheme_match.group(1), scheme_match.group(2)
    else:
        scheme, remainder = "", text

    sep_idx = len(remainder)
    for sep in ("/", "?", "#"):
        idx = remainder.find(sep)
        if idx != -1 and idx < sep_idx:
            sep_idx = idx
    authority = remainder[:sep_idx]
    suffix = remainder[sep_idx:]

    if "@" not in authority:
        return text, False

    userinfo, hostport = authority.rsplit("@", 1)
    if ":" in userinfo:
        user, _ = userinfo.split(":", 1)
        redacted_userinfo = f"{user}:***" if user else "***"
    else:
        redacted_userinfo = "***"
    return f"{scheme}{redacted_userinfo}@{hostport}{suffix}", True


def _canonical_vcodec_name(raw_vcodec: Any) -> str:
    """Map raw ffprobe/yt-dlp vcodec strings (e.g. 'vp09.00', 'avc1') to canonical names."""
    return normalize_video_codec(raw_vcodec)


def _friendly_resolution_label(resolution: str) -> str:
    res = str(resolution or "").strip()
    if res in _FRIENDLY_RES_LABELS:
        return _FRIENDLY_RES_LABELS[res]
    return res


def _build_format_selector_and_sort(
    mode: Literal["video", "audio"],
    quality: str,
    exact_format_id: str,
    *,
    video_codec: str = "Auto",
    force_reencode: bool = False,
    conversion_resolution: str = "Source",
    frame_rate: str = "Source",
    video_bitrate: str = "",
    target_ext: str | None = None,
) -> tuple[str, list[str]]:
    if exact_format_id:
        return exact_format_id, []
    if mode == "audio":
        return "bestaudio[protocol^=http]/bestaudio/best", ["abr", "quality", "proto:https:m3u8"]
    height = HEIGHT_MAP.get(quality)
    if height:
        selector = (
            f"bestvideo[height={height}]+bestaudio[protocol^=http]"
            f"/bestvideo[height={height}]+bestaudio"
            f"/bestvideo[height<={height}]+bestaudio[protocol^=http]"
            f"/bestvideo[height<={height}]+bestaudio"
            f"/bestvideo[width<={height}]+bestaudio[protocol^=http]"
            f"/bestvideo[width<={height}]+bestaudio"
            f"/best[height<={height}]"
            f"/bestvideo+bestaudio[protocol^=http]"
            f"/bestvideo+bestaudio"
            f"/best"
        )
        base_sort = [f"res:{height}", "fps", "codec:av01:vp9:h264", "proto:https:m3u8"]
    else:
        selector = "bestvideo+bestaudio[protocol^=http]/bestvideo+bestaudio/best"
        base_sort = ["res", "fps", "codec:av01:vp9:h264", "proto:https:m3u8"]

    sort_fields = build_codec_format_sort(
        video_codec,
        force_reencode=force_reencode,
        conversion_resolution=conversion_resolution,
        frame_rate=frame_rate,
        video_bitrate=video_bitrate,
        target_ext=target_ext,
        base_sort=base_sort,
    )
    return selector, sort_fields


def _extract_preview_source_info(
    preview_meta: dict[str, Any] | None,
) -> tuple[str, float | None, str, str, str]:
    """Extract (source_ext, source_abr, source_vcodec, source_acodec, target_url) from preview metadata."""
    if not isinstance(preview_meta, dict):
        return "", None, "", "", ""
    source_ext = str(preview_meta.get("source_ext") or preview_meta.get("ext") or "").strip().lower().lstrip(".")
    raw_abr = preview_meta.get("source_abr")
    if raw_abr is None:
        raw_abr = preview_meta.get("abr") or preview_meta.get("tbr")
    source_abr: float | None = None
    if raw_abr is not None and not isinstance(raw_abr, bool):
        try:
            parsed = float(raw_abr)
            if parsed > 0:
                source_abr = parsed
        except (TypeError, ValueError):
            pass
    source_vcodec = _canonical_vcodec_name(preview_meta.get("vcodec"))
    source_acodec = normalize_audio_codec(preview_meta.get("acodec"))
    target_url = str(preview_meta.get("webpage_url") or preview_meta.get("url") or "").strip()
    return source_ext, source_abr, source_vcodec, source_acodec, target_url


def build_download_plan(
    config: dict[str, Any] | None,
    preview_meta: dict[str, Any] | None = None,
    *,
    include_secrets: bool = False,
) -> DownloadPlan:
    """Compute execution mode, plain-English reason, active overrides, and yt-dlp CLI command.

    By default (``include_secrets=False``), proxy credentials and cookie file paths
    are redacted from ``cli_command`` and ``has_redacted_secrets`` is set to ``True``.
    """
    defaults = default_settings()
    cfg = {**defaults, **(dict(config) if isinstance(config, dict) else {})}

    mode: Literal["video", "audio"] = (
        "audio" if str(cfg.get("format", "video")).strip().lower() == "audio" else "video"
    )
    default_container = "MP3" if mode == "audio" else "MP4"
    container = str(cfg.get("output_format") or default_container).strip() or default_container
    ext_lookup = _AUDIO_EXT_LOOKUP if mode == "audio" else _VIDEO_EXT_LOOKUP
    target_ext = ext_lookup.get(container.upper(), container.lower().lstrip("."))

    default_quality = "320 kbps (Best)" if mode == "audio" else "Best available"
    quality = str(cfg.get("quality") or default_quality).strip() or default_quality

    exact_format_id = str(cfg.get("exact_format_id") or "").strip()
    force_reencode = _coerce_bool(cfg.get("force_reencode"), False)
    video_codec = str(cfg.get("video_codec") or "Auto").strip() or "Auto"
    resolution = str(cfg.get("conversion_resolution") or "Source").strip() or "Source"
    fps = str(cfg.get("frame_rate") or "Source").strip() or "Source"
    bitrate = valid_bitrate(cfg.get("video_bitrate"))
    sample_rate = str(cfg.get("sample_rate") or "Source").strip() or "Source"
    channels = str(cfg.get("channels") or "Source").strip() or "Source"
    compression = str(cfg.get("compression_level") or "Auto").strip() or "Auto"
    start_time = str(cfg.get("start_time") or "").strip()
    end_time = str(cfg.get("end_time") or "").strip()
    trim_active = bool(start_time or end_time)
    trim_args: list[str] = []
    if start_time:
        trim_args.extend(["-ss", start_time])
    if end_time:
        trim_args.extend(["-to", end_time])

    source_ext, source_abr, source_vcodec, source_acodec, preview_url = _extract_preview_source_info(preview_meta)
    target_url = preview_url or str(cfg.get("url") or "").strip()

    transcode_reasons: list[str] = []
    active_overrides: list[str] = []
    gpu_encoder = ""
    gpu_label = ""

    if exact_format_id:
        active_overrides.append(f"Exact format ID: {exact_format_id}")

    if mode == "audio":
        audio_args = audio_conversion_args(cfg, target_ext)
        video_args: list[str] = []

        if sample_rate != "Source":
            msg = f"Sample rate override: {sample_rate} Hz"
            transcode_reasons.append(msg)
            active_overrides.append(msg)
        if channels != "Source":
            msg = f"Channel override: {channels}"
            transcode_reasons.append(msg)
            active_overrides.append(msg)
        if compression in COMPRESSION_OPTIONS and compression != "Auto" and target_ext in {"flac", "opus"}:
            msg = f"Compression level: {compression}"
            transcode_reasons.append(msg)
            active_overrides.append(msg)
        if trim_active:
            msg = f"Timestamp trim: {start_time or '00:00'} -> {end_time or 'END'}"
            transcode_reasons.append(msg)
            active_overrides.append(msg)
        if force_reencode:
            msg = "Force Re-Encode enabled"
            transcode_reasons.append(msg)
            active_overrides.append(msg)

        if source_ext and not force_reencode:
            pp = FFmpegCustomAudioConvertPP(None, target_ext, audio_args, trim_args=trim_args)
            is_passthrough = pp._is_passthrough(source_ext, source_abr=source_abr)
        else:
            is_passthrough = False

        if is_passthrough:
            execution_mode: ExecutionMode = "instant_remux"
            reason = f"Source {container} already matches target format (passthrough)"
        else:
            execution_mode = "transcode"
            audio_reason = f"Audio conversion to {container}"
            if transcode_reasons:
                reason = f"{audio_reason} ({'; '.join(transcode_reasons)})"
            else:
                reason = audio_reason
    else:
        video_args = video_conversion_args(cfg, target_ext)
        supported_codecs = CONTAINER_SUPPORTED_VIDEO_CODECS.get(target_ext)
        incompatible_user_codec = bool(
            VIDEO_CODEC_ARGS.get(video_codec)
            and supported_codecs is not None
            and video_codec not in supported_codecs
        )

        if VIDEO_CODEC_ARGS.get(video_codec):
            msg = f"Video codec override: {video_codec}"
            transcode_reasons.append(msg)
            active_overrides.append(msg)
            if incompatible_user_codec:
                active_overrides.append(
                    f"Codec {video_codec} unsupported in {container}; falling back to container default"
                )
        if resolution != "Source":
            msg = f"Resolution scaled to {_friendly_resolution_label(resolution)}"
            transcode_reasons.append(msg)
            active_overrides.append(msg)
        if fps != "Source":
            msg = f"Frame rate override: {fps} fps"
            transcode_reasons.append(msg)
            active_overrides.append(msg)
        if bitrate:
            msg = f"Video bitrate override: {bitrate}"
            transcode_reasons.append(msg)
            active_overrides.append(msg)
        if sample_rate != "Source":
            msg = f"Sample rate override: {sample_rate} Hz"
            transcode_reasons.append(msg)
            active_overrides.append(msg)
        if channels != "Source":
            msg = f"Channel override: {channels}"
            transcode_reasons.append(msg)
            active_overrides.append(msg)
        if trim_active:
            msg = f"Timestamp trim: {start_time or '00:00'} -> {end_time or 'END'}"
            transcode_reasons.append(msg)
            active_overrides.append(msg)
        if force_reencode:
            msg = "Force Re-Encode enabled"
            transcode_reasons.append(msg)
            active_overrides.append(msg)
            if not video_args:
                video_args = list(video_fallback_args(target_ext))

        # Container-level or locked-stream codec incompatibility checks
        incompatible_container = supported_codecs is not None and len(supported_codecs) == 0
        incompatible_source_stream = bool(
            exact_format_id
            and source_vcodec
            and supported_codecs is not None
            and source_vcodec not in supported_codecs
        )
        if incompatible_container:
            transcode_reasons.append(f"Container {container} requires transcoding")
        elif incompatible_source_stream:
            transcode_reasons.append(
                f"Source stream codec {source_vcodec} incompatible with {container}"
            )

        has_video_filters = (resolution != "Source") or (fps != "Source") or bool(bitrate)
        has_audio_overrides = (sample_rate != "Source") or (channels != "Source")
        canonical_target_vcodec = _canonical_vcodec_name(video_codec)
        stream_select_eligible = bool(
            not force_reencode
            and not trim_active
            and not has_video_filters
            and not incompatible_container
            and not incompatible_user_codec
            and canonical_target_vcodec
            and (supported_codecs is None or canonical_target_vcodec in supported_codecs)
        )
        supported_audio_codecs = CONTAINER_SUPPORTED_AUDIO_CODECS.get(target_ext)
        source_audio_compatible = (
            (not source_acodec)
            or (supported_audio_codecs is None)
            or (source_acodec in supported_audio_codecs)
            or (bool(source_ext) and source_ext == target_ext)
        )
        smart_passthrough_matched = bool(
            stream_select_eligible
            and not has_audio_overrides
            and not incompatible_source_stream
            and source_vcodec
            and source_vcodec == canonical_target_vcodec
            and source_audio_compatible
        )
        is_audio_only_video_copy = bool(
            not force_reencode
            and not trim_active
            and not has_video_filters
            and not VIDEO_CODEC_ARGS.get(video_codec)
            and has_audio_overrides
            and not incompatible_container
            and not incompatible_source_stream
            and _extract_flag_value(video_args, "-c:v", "-vcodec").lower() == "copy"
        )

        if smart_passthrough_matched:
            execution_mode = "instant_remux"
            reason = (
                f"Smart passthrough (-c copy): source {source_vcodec} already matches "
                f"{container} target (0% re-encode)"
            )
        elif force_reencode or video_args or trim_active or incompatible_container or incompatible_source_stream:
            execution_mode = "transcode"
            reason = "; ".join(transcode_reasons) if transcode_reasons else f"Transcode to {container}"
            if is_audio_only_video_copy:
                reason = f"{reason} (audio-only re-encode; video stream copied via -c:v copy)"
            elif stream_select_eligible and not has_audio_overrides:
                reason = (
                    f"{reason} (stream-select first; -c copy passthrough if native "
                    f"{canonical_target_vcodec} stream available)"
                )

            # Check cached GPU acceleration when video transcoding is required.
            if not is_audio_only_video_copy and not incompatible_container and video_args:
                device_pref = str(cfg.get("converter_device") or "auto").strip() or "auto"
                if device_pref.lower() not in {"cpu", "software"}:
                    cached_devices = get_cached_compute_devices()
                    if cached_devices:
                        resolved_dev = resolve_compute_device(device_pref, cached_devices)
                        _, _, hw_enc = build_gpu_reencode_args(video_args, target_ext, resolved_dev)
                        if hw_enc:
                            gpu_encoder = hw_enc
                            gpu_label = resolved_dev.display_label
                            reason = f"{reason} [GPU: {resolved_dev.short_tag} ({hw_enc})]"
        else:
            execution_mode = "instant_remux"
            reason = f"Direct stream download & remux to {container} (no re-encode)"

        if compression not in ("", "Auto"):
            active_overrides.append(f"Compression profile: {compression}")

    # Non-transcode option overrides for display
    embed_subtitles = _coerce_bool(cfg.get("embed_subtitles"), False)
    auto_subtitles = _coerce_bool(cfg.get("auto_subtitles"), False)
    subtitle_langs = str(cfg.get("subtitle_langs") or "en.*").strip() or "en.*"
    embed_metadata = _coerce_bool(cfg.get("embed_metadata", True), True)
    embed_chapters = _coerce_bool(cfg.get("embed_chapters", True), True)
    split_chapters = _coerce_bool(cfg.get("split_chapters"), False)
    embed_thumbnail = _coerce_bool(cfg.get("embed_thumbnail"), False)
    live_from_start = _coerce_bool(cfg.get("live_start_from_beginning"), False)
    single_only = _coerce_bool(cfg.get("single_only", True), True)

    sb_mode = normalize_sponsorblock_mode(cfg.get("sponsorblock_mode", "off"))
    if "sponsorblock_categories" in cfg:
        sb_categories = normalize_sponsorblock_categories(cfg.get("sponsorblock_categories"))
    else:
        sb_categories = list(DEFAULT_SPONSORBLOCK_CATEGORIES)

    if embed_subtitles:
        active_overrides.append(f"Subtitles: {subtitle_langs}")
    if sb_mode != "off" and sb_categories:
        active_overrides.append(f"SponsorBlock ({sb_mode}): {', '.join(sb_categories)}")
    if split_chapters:
        active_overrides.append("Split chapters")
    if embed_thumbnail:
        active_overrides.append("Embed thumbnail")
    if live_from_start:
        active_overrides.append("Live from start")

    # Format summary
    summary_parts = [
        "Audio" if mode == "audio" else "Video",
        quality,
        container,
    ]
    if mode == "video" and video_codec != "Auto":
        summary_parts.append(video_codec)
    elif mode == "video":
        summary_parts.append("Auto codec")
    if resolution != "Source" and mode == "video":
        summary_parts.append(_friendly_resolution_label(resolution))
    if sample_rate != "Source":
        summary_parts.append(f"{sample_rate} Hz")
    if channels != "Source":
        summary_parts.append(channels)
    format_summary = " · ".join(summary_parts)

    # Build accurate yt-dlp CLI command
    format_selector, format_sort = _build_format_selector_and_sort(
        mode,
        quality,
        exact_format_id,
        video_codec=video_codec,
        force_reencode=force_reencode,
        conversion_resolution=resolution,
        frame_rate=fps,
        video_bitrate=bitrate,
        target_ext=target_ext if mode == "video" else None,
    )
    out_dir = str(cfg.get("output_dir") or ".").strip() or "."
    outtmpl = output_template(cfg, out_dir, target_ext)

    cmd: list[str] = ["yt-dlp"]
    if single_only:
        cmd.append("--no-playlist")
    if format_selector:
        cmd.extend(["-f", format_selector])
    if format_sort:
        cmd.extend(["-S", ",".join(format_sort)])

    if mode == "audio":
        cmd.extend(["-x", "--audio-format", target_ext])
        if target_ext not in {"wav", "flac", "aiff", "alac"} and container.upper() != "ALAC":
            abr_str = _extract_audio_bitrate(quality)
            if abr_str:
                cmd.extend(["--audio-quality", f"{abr_str}K"])
    else:
        merge_fmt = target_ext if target_ext in _MERGE_CONTAINERS else "mkv"
        cmd.extend(["--merge-output-format", merge_fmt])
        if execution_mode == "instant_remux":
            cmd.extend(["--remux-video", target_ext])
        elif video_args:
            cmd.extend(["--postprocessor-args", f"ffmpeg:{' '.join(video_args)}"])

    cmd.extend(["-o", outtmpl])
    if split_chapters:
        cmd.append("--split-chapters")

    if embed_subtitles:
        cmd.extend(["--write-subs", "--embed-subs"])
        if auto_subtitles:
            cmd.append("--write-auto-subs")
        cmd.extend(["--sub-langs", subtitle_langs])

    if embed_metadata:
        cmd.append("--embed-metadata")
    if embed_chapters:
        cmd.append("--embed-chapters")
    if embed_thumbnail:
        cmd.append("--embed-thumbnail")

    if sb_mode == "mark" and sb_categories:
        cmd.extend(["--sponsorblock-mark", ",".join(sb_categories)])
    elif sb_mode == "remove" and sb_categories:
        cmd.extend(["--sponsorblock-remove", ",".join(sb_categories)])

    if live_from_start:
        cmd.append("--live-from-start")

    if trim_active:
        cmd.extend([
            "--download-sections",
            f"*{start_time or '00:00'}-{end_time or 'inf'}",
            "--force-keyframes-at-cuts",
        ])

    ffmpeg_path = str(cfg.get("ffmpeg_path") or "").strip()
    if ffmpeg_path:
        cmd.extend(["--ffmpeg-location", ffmpeg_path])

    has_redacted_secrets = False
    cookies_file = str(cfg.get("cookies_file") or "").strip()
    cookies_browser = str(cfg.get("cookies_browser") or "").strip()
    if cookies_file:
        if include_secrets:
            cmd.extend(["--cookies", cookies_file])
        else:
            cmd.extend(["--cookies", REDACTED_COOKIES_PLACEHOLDER])
            has_redacted_secrets = True
    elif cookies_browser not in _BROWSER_COOKIES_SKIP:
        cmd.extend(["--cookies-from-browser", cookies_browser.lower()])

    proxy = str(cfg.get("proxy") or "").strip()
    if proxy:
        if include_secrets:
            cmd.extend(["--proxy", proxy])
        else:
            redacted_proxy, proxy_was_redacted = _redact_url_credentials(proxy)
            cmd.extend(["--proxy", redacted_proxy])
            if proxy_was_redacted:
                has_redacted_secrets = True

    if target_url:
        if include_secrets:
            cmd.append(target_url)
        else:
            redacted_target, url_was_redacted = _redact_url_credentials(target_url)
            cmd.append(redacted_target)
            if url_was_redacted:
                has_redacted_secrets = True

    cli_command = shlex.join(cmd)
    return DownloadPlan(
        execution_mode=execution_mode,
        reason=reason,
        format_summary=format_summary,
        active_overrides=active_overrides,
        cli_command=cli_command,
        has_redacted_secrets=has_redacted_secrets,
        mode=mode,
        container=container,
        target_ext=target_ext,
        quality=quality,
        format_selector=format_selector,
        output_template=outtmpl,
        preset_id=str(cfg.get("active_preset_id") or "").strip(),
        gpu_encoder=gpu_encoder,
        gpu_label=gpu_label,
    )
