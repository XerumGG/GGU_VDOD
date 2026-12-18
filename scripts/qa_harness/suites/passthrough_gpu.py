"""QA suite: smart passthrough, audio-only override (-c:v copy), and GPU re-encode."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

from ggu_vdod.config.manager import default_settings
from ggu_vdod.download.engine import DownloadEngine, load_yt_dlp

from ..core import (
    BaseQASuite,
    QACase,
    QACaseResult,
    QAContext,
    ensure_src_on_path,
    make_fail_result,
    make_skip_result,
    register_suite,
)
from ..probes import (
    EngineLogCapture,
    MediaProbeSummary,
    check_file_size,
    find_primary_media_file,
    inspect_engine_logs,
    probe_media,
    validate_metadata_date,
)

ensure_src_on_path()

SUITE_NAME = "passthrough"
MIN_VIDEO_BYTES = 100 * 1024 + 1  # Strictly > 100 KB
_EXPECTED_HW_H264_ENCODERS = frozenset({"h264_qsv", "h264_nvenc", "h264_amf"})
logger = logging.getLogger(__name__)


def _apply_optional_env_params(settings: dict[str, Any], ctx: QAContext) -> None:
    for key in ("cookies_browser", "cookies_file", "proxy", "ffmpeg_path"):
        val = ctx.param(key)
        if val:
            settings[key] = val


def _base_settings(ctx: QAContext, case_dir: Path, **overrides: Any) -> dict[str, Any]:
    settings = default_settings()
    settings.update(
        {
            "format": "video",
            "quality": "1080p",
            "output_dir": str(case_dir),
            "single_only": True,
            "clean_sidecars": True,
            "duplicate_policy": "overwrite",
            "embed_metadata": True,
            "embed_chapters": True,
        }
    )
    settings.update(overrides)
    _apply_optional_env_params(settings, ctx)
    return settings


def _run_download_and_probe(
    ctx: QAContext,
    *,
    case_id: str,
    settings: dict[str, Any],
    expected_ext: str,
    details: dict[str, Any],
) -> tuple[EngineLogCapture, Path, MediaProbeSummary] | QACaseResult:
    started = time.monotonic()
    case_dir = Path(settings["output_dir"])

    with EngineLogCapture() as log_cap:
        engine = DownloadEngine(
            settings,
            log=log_cap.log_callback,
            status=log_cap.status_callback,
            error=log_cap.error_callback,
            archive_db_path=ctx.archive_db_path(),
        )
        try:
            engine.process_url(ctx.url or "", dict(settings))
        except Exception as exc:  # noqa: BLE001
            details["log_tail"] = log_cap.lines[-15:]
            return make_fail_result(
                case_id,
                SUITE_NAME,
                exc,
                elapsed_sec=time.monotonic() - started,
                details=details,
            )

    last_res = engine.last_result if isinstance(engine.last_result, dict) else {}
    if last_res.get("skipped"):
        details["log_tail"] = log_cap.lines[-15:]
        return make_fail_result(
            case_id,
            SUITE_NAME,
            f"Downloader unexpectedly skipped item: {last_res.get('status_label') or 'skipped'}",
            elapsed_sec=time.monotonic() - started,
            details=details,
        )

    raw_final = str(last_res.get("final_file") or "").strip()
    final_path = Path(raw_final) if raw_final else None
    if final_path is None or not final_path.is_file():
        final_path = find_primary_media_file(case_dir, preferred_exts=[expected_ext])

    if final_path is None:
        details["log_tail"] = log_cap.lines[-15:]
        return make_fail_result(
            case_id,
            SUITE_NAME,
            f"No .{expected_ext} output file produced in {case_dir}",
            elapsed_sec=time.monotonic() - started,
            details=details,
        )

    details["output_path"] = str(final_path)
    if final_path.suffix.lower() != f".{expected_ext}":
        return make_fail_result(
            case_id,
            SUITE_NAME,
            f"Unexpected output extension {final_path.suffix!r} (expected '.{expected_ext}')",
            elapsed_sec=time.monotonic() - started,
            details=details,
        )

    size_ok, size_bytes, size_err = check_file_size(final_path, min_bytes=MIN_VIDEO_BYTES)
    if not size_ok:
        return make_fail_result(
            case_id,
            SUITE_NAME,
            size_err,
            elapsed_sec=time.monotonic() - started,
            file_size_mb=round(size_bytes / (1024.0 * 1024.0), 3),
            details=details,
        )

    try:
        probe = probe_media(final_path)
    except Exception as exc:  # noqa: BLE001
        return make_fail_result(
            case_id,
            SUITE_NAME,
            exc,
            elapsed_sec=time.monotonic() - started,
            file_size_mb=round(size_bytes / (1024.0 * 1024.0), 3),
            details=details,
        )

    if not probe.is_healthy or not probe.video_streams or not probe.audio_streams:
        return make_fail_result(
            case_id,
            SUITE_NAME,
            (
                f"Expected healthy media with video & audio streams; got "
                f"healthy={probe.is_healthy}, video={len(probe.video_streams)}, audio={len(probe.audio_streams)}"
            ),
            elapsed_sec=time.monotonic() - started,
            file_size_mb=probe.size_mb,
            vcodec=probe.vcodec,
            acodec=probe.acodec,
            resolution=probe.resolution,
            pix_fmt=probe.pix_fmt,
            metadata_date=probe.metadata_date,
            details=details,
        )

    return log_cap, final_path, probe


def _detect_input_pix_fmt(
    ctx: QAContext,
    url: str,
    settings: dict[str, Any],
) -> tuple[str, str]:
    """Return ``(input_pix_fmt, source_label)`` from cached 1080p.mp4 or yt-dlp metadata."""
    cached = ctx.get_shared_artifact("1080p.mp4")
    if cached is not None:
        try:
            shared_probe = probe_media(cached)
            if shared_probe.pix_fmt:
                return shared_probe.pix_fmt, "shared_1080p_artifact"
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not probe cached 1080p.mp4 for input pix_fmt: %s", exc)

    yt_dlp_mod = load_yt_dlp()
    if yt_dlp_mod is not None:
        try:
            engine = DownloadEngine(settings, archive_db_path=ctx.archive_db_path())
            ydl_opts = engine.build_ytdlp_options(url, dict(settings))
            ydl_opts["quiet"] = True
            ydl_opts["no_warnings"] = True
            with yt_dlp_mod.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)
            if isinstance(info, dict):
                candidates = list(info.get("requested_formats") or []) + [info]
                for item in candidates:
                    if not isinstance(item, dict):
                        continue
                    if item.get("vcodec") in (None, "none"):
                        continue
                    raw_pix = str(item.get("pix_fmt") or "").strip().lower()
                    if raw_pix:
                        return raw_pix, "ytdlp_metadata"
                    dyn = str(item.get("dynamic_range") or "").strip()
                    if dyn:
                        return f"inferred:{dyn}", "ytdlp_dynamic_range"
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not extract yt-dlp metadata for input pix_fmt: %s", exc)

    return "unknown", "unavailable"


def _case_h264_passthrough(ctx: QAContext) -> QACaseResult:
    case_id = "passthrough_h264_copy"
    if not ctx.url:
        return make_skip_result(case_id, SUITE_NAME, "Missing --url")

    started = time.monotonic()
    case_dir = ctx.case_dir(case_id)
    settings = _base_settings(
        ctx,
        case_dir,
        output_format="MP4",
        video_codec="H.264",
        force_reencode=False,
    )
    details: dict[str, Any] = {
        "ui_options": {
            "quality": "1080p",
            "output_format": "MP4",
            "video_codec": "H.264",
            "force_reencode": False,
        },
        "used_network": True,
    }

    outcome = _run_download_and_probe(
        ctx,
        case_id=case_id,
        settings=settings,
        expected_ext="mp4",
        details=details,
    )
    if isinstance(outcome, QACaseResult):
        return outcome
    log_cap, _final_path, probe = outcome

    log_info = inspect_engine_logs(log_cap)
    details["matched_log_lines"] = log_info.matched_lines
    details["used_passthrough"] = log_info.used_passthrough
    details["used_audio_only_copy"] = log_info.used_audio_only_copy
    details["used_gpu"] = log_info.used_gpu
    details["fell_back_to_cpu"] = log_info.fell_back_to_cpu

    date_ok, date_val, date_err = validate_metadata_date(probe.tags, required=False)
    if not date_ok:
        return make_fail_result(
            case_id,
            SUITE_NAME,
            date_err,
            elapsed_sec=time.monotonic() - started,
            file_size_mb=probe.size_mb,
            vcodec=probe.vcodec,
            acodec=probe.acodec,
            resolution=probe.resolution,
            pix_fmt=probe.pix_fmt,
            metadata_date=date_val,
            encode_path=log_info.encode_path,
            details=details,
        )

    if probe.vcodec != "h264":
        return make_fail_result(
            case_id,
            SUITE_NAME,
            f"Expected video codec 'h264', got {probe.vcodec!r}",
            elapsed_sec=time.monotonic() - started,
            file_size_mb=probe.size_mb,
            vcodec=probe.vcodec,
            acodec=probe.acodec,
            resolution=probe.resolution,
            pix_fmt=probe.pix_fmt,
            metadata_date=date_val,
            encode_path=log_info.encode_path,
            details=details,
        )

    zero_video_reencode = (
        (log_info.used_passthrough or log_info.used_audio_only_copy)
        and not log_info.used_gpu
        and not log_info.fell_back_to_cpu
        and "re-encoding media to" not in log_cap.text().lower()
    )
    if not zero_video_reencode:
        details["log_tail"] = log_cap.lines[-15:]
        return make_fail_result(
            case_id,
            SUITE_NAME,
            (
                f"Expected smart passthrough (-c copy / 0% transcode) without video re-encode; "
                f"observed encode_path={log_info.encode_path!r}"
            ),
            elapsed_sec=time.monotonic() - started,
            file_size_mb=probe.size_mb,
            vcodec=probe.vcodec,
            acodec=probe.acodec,
            resolution=probe.resolution,
            pix_fmt=probe.pix_fmt,
            metadata_date=date_val,
            encode_path=log_info.encode_path,
            details=details,
        )

    return QACaseResult(
        case_id=case_id,
        suite=SUITE_NAME,
        status="PASS",
        elapsed_sec=round(time.monotonic() - started, 3),
        file_size_mb=probe.size_mb,
        vcodec=probe.vcodec,
        acodec=probe.acodec,
        resolution=probe.resolution,
        pix_fmt=probe.pix_fmt,
        metadata_date=date_val,
        encode_path=log_info.encode_path,
        details=details,
        error="",
    )


def _case_audio_only_override(ctx: QAContext) -> QACaseResult:
    case_id = "passthrough_audio_only_override"
    if not ctx.url:
        return make_skip_result(case_id, SUITE_NAME, "Missing --url")

    started = time.monotonic()
    case_dir = ctx.case_dir(case_id)
    # ggu_vdod triggers `-c:v copy` audio-only override in video mode via sample_rate / channels
    # (there is no `audio_bitrate` setting in video_conversion_args). MKV supports all modern
    # video codecs (H.264/H.265/VP9/AV1) so Auto stream selection never forces video transcode.
    settings = _base_settings(
        ctx,
        case_dir,
        output_format="MKV",
        video_codec="Auto",
        force_reencode=False,
        sample_rate="48000",
        channels="Stereo",
    )
    details: dict[str, Any] = {
        "ui_options": {
            "quality": "1080p",
            "output_format": "MKV",
            "video_codec": "Auto",
            "force_reencode": False,
            "sample_rate": "48000",
            "channels": "Stereo",
        },
        "used_network": True,
    }

    outcome = _run_download_and_probe(
        ctx,
        case_id=case_id,
        settings=settings,
        expected_ext="mkv",
        details=details,
    )
    if isinstance(outcome, QACaseResult):
        return outcome
    log_cap, _final_path, probe = outcome

    log_info = inspect_engine_logs(log_cap)
    first_audio = probe.audio_streams[0] if probe.audio_streams else {}
    audio_sample_rate = str(first_audio.get("sample_rate") or "")
    audio_channels = int(first_audio.get("channels") or 0)
    details.update(
        {
            "matched_log_lines": log_info.matched_lines,
            "used_audio_only_copy": log_info.used_audio_only_copy,
            "used_gpu": log_info.used_gpu,
            "fell_back_to_cpu": log_info.fell_back_to_cpu,
            "audio_sample_rate": audio_sample_rate,
            "audio_channels": audio_channels,
        }
    )

    if not log_info.used_audio_only_copy or log_info.used_gpu or log_info.fell_back_to_cpu:
        details["log_tail"] = log_cap.lines[-15:]
        return make_fail_result(
            case_id,
            SUITE_NAME,
            (
                f"Expected video-copy + audio-transcode (-c:v copy); "
                f"observed encode_path={log_info.encode_path!r}"
            ),
            elapsed_sec=time.monotonic() - started,
            file_size_mb=probe.size_mb,
            vcodec=probe.vcodec,
            acodec=probe.acodec,
            resolution=probe.resolution,
            pix_fmt=probe.pix_fmt,
            metadata_date=probe.metadata_date,
            encode_path=log_info.encode_path,
            details=details,
        )

    if probe.acodec != "aac" or audio_sample_rate != "48000" or audio_channels != 2:
        return make_fail_result(
            case_id,
            SUITE_NAME,
            (
                f"Expected transcoded AAC stereo @ 48000 Hz; got "
                f"acodec={probe.acodec!r}, sample_rate={audio_sample_rate!r}, channels={audio_channels}"
            ),
            elapsed_sec=time.monotonic() - started,
            file_size_mb=probe.size_mb,
            vcodec=probe.vcodec,
            acodec=probe.acodec,
            resolution=probe.resolution,
            pix_fmt=probe.pix_fmt,
            metadata_date=probe.metadata_date,
            encode_path=log_info.encode_path,
            details=details,
        )

    return QACaseResult(
        case_id=case_id,
        suite=SUITE_NAME,
        status="PASS",
        elapsed_sec=round(time.monotonic() - started, 3),
        file_size_mb=probe.size_mb,
        vcodec=probe.vcodec,
        acodec=probe.acodec,
        resolution=probe.resolution,
        pix_fmt=probe.pix_fmt,
        metadata_date=probe.metadata_date,
        encode_path="audio_only_copy",
        details=details,
        error="",
    )


def _case_gpu_reencode(ctx: QAContext) -> QACaseResult:
    case_id = "passthrough_gpu_reencode"
    if not ctx.url:
        return make_skip_result(case_id, SUITE_NAME, "Missing --url")

    started = time.monotonic()
    case_dir = ctx.case_dir(case_id)
    settings = _base_settings(
        ctx,
        case_dir,
        output_format="MP4",
        video_codec="Auto",
        force_reencode=True,
        converter_device="auto",
    )
    input_pix_fmt, input_pix_source = _detect_input_pix_fmt(ctx, ctx.url, settings)
    details: dict[str, Any] = {
        "ui_options": {
            "quality": "1080p",
            "output_format": "MP4",
            "video_codec": "Auto",
            "force_reencode": True,
            "converter_device": "auto",
        },
        "input_pix_fmt": input_pix_fmt,
        "input_pix_fmt_source": input_pix_source,
        "used_network": True,
    }

    outcome = _run_download_and_probe(
        ctx,
        case_id=case_id,
        settings=settings,
        expected_ext="mp4",
        details=details,
    )
    if isinstance(outcome, QACaseResult):
        return outcome
    log_cap, _final_path, probe = outcome

    log_info = inspect_engine_logs(log_cap)
    details.update(
        {
            "output_pix_fmt": probe.pix_fmt,
            "gpu_encoder": log_info.gpu_encoder,
            "stayed_on_gpu": log_info.used_gpu,
            "fell_back_to_cpu": log_info.fell_back_to_cpu,
            "cpu_encoder": log_info.cpu_encoder,
            "matched_log_lines": log_info.matched_lines,
        }
    )

    date_ok, date_val, date_err = validate_metadata_date(probe.tags, required=False)
    if not date_ok:
        return make_fail_result(
            case_id,
            SUITE_NAME,
            date_err,
            elapsed_sec=time.monotonic() - started,
            file_size_mb=probe.size_mb,
            vcodec=probe.vcodec,
            acodec=probe.acodec,
            resolution=probe.resolution,
            pix_fmt=probe.pix_fmt,
            metadata_date=date_val,
            encode_path=log_info.encode_path,
            details=details,
        )

    gpu_selected_and_succeeded = (
        log_info.gpu_encoder in _EXPECTED_HW_H264_ENCODERS
        and log_info.used_gpu
        and not log_info.fell_back_to_cpu
    )
    if not gpu_selected_and_succeeded:
        details["log_tail"] = log_cap.lines[-15:]
        return make_fail_result(
            case_id,
            SUITE_NAME,
            (
                f"Expected hardware encoder ({', '.join(sorted(_EXPECTED_HW_H264_ENCODERS))}) "
                f"to succeed on GPU; got gpu_encoder={log_info.gpu_encoder!r}, "
                f"stayed_on_gpu={log_info.used_gpu}, fell_back_to_cpu={log_info.fell_back_to_cpu}"
            ),
            elapsed_sec=time.monotonic() - started,
            file_size_mb=probe.size_mb,
            vcodec=probe.vcodec,
            acodec=probe.acodec,
            resolution=probe.resolution,
            pix_fmt=probe.pix_fmt,
            metadata_date=date_val,
            encode_path=log_info.encode_path,
            details=details,
        )

    return QACaseResult(
        case_id=case_id,
        suite=SUITE_NAME,
        status="PASS",
        elapsed_sec=round(time.monotonic() - started, 3),
        file_size_mb=probe.size_mb,
        vcodec=probe.vcodec,
        acodec=probe.acodec,
        resolution=probe.resolution,
        pix_fmt=probe.pix_fmt,
        metadata_date=date_val,
        encode_path=log_info.encode_path,
        details=details,
        error="",
    )


@register_suite(
    SUITE_NAME,
    "Smart passthrough (-c copy), audio-only override (-c:v copy), and GPU re-encode at 1080p",
    order=30,
)
class PassthroughGPUSuite(BaseQASuite):
    """Verify passthrough, video-copy audio transcode, and GPU hardware encoding."""

    def get_cases(self, ctx: QAContext) -> list[QACase]:
        return [
            QACase(
                case_id="passthrough_h264_copy",
                fn=_case_h264_passthrough,
                description="1080p H.264 with force_reencode=False -> zero video re-encode",
                is_network=True,
            ),
            QACase(
                case_id="passthrough_audio_only_override",
                fn=_case_audio_only_override,
                description="1080p video mode + audio-only override (sample_rate/channels) -> -c:v copy",
                is_network=True,
            ),
            QACase(
                case_id="passthrough_gpu_reencode",
                fn=_case_gpu_reencode,
                description="1080p MP4 with force_reencode=True -> GPU H.264 encoder & pix_fmt check",
                is_network=True,
            ),
        ]
