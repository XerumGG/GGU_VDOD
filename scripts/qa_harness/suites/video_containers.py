"""QA suite: all 11 video containers at 1080p plus 4K checks on MP4 & MKV."""

from __future__ import annotations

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
    check_duration_close,
    check_file_size,
    find_primary_media_file,
    inspect_engine_logs,
    probe_media,
    validate_metadata_date,
)

ensure_src_on_path()

SUITE_NAME = "video"
MIN_VIDEO_BYTES = 100 * 1024 + 1  # Strictly > 100 KB
MP4_METADATA_DATE_EXTS = frozenset({"mp4", "m4v", "mov"})

# (case_id, ui_output_format, ext, quality_label, cache_1080p_mp4, is_legacy_reencode)
_VIDEO_CONTAINER_SPECS: tuple[tuple[str, str, str, str, bool, bool], ...] = (
    ("video_mp4", "MP4", "mp4", "1080p", True, False),
    ("video_mkv", "MKV", "mkv", "1080p", False, False),
    ("video_webm", "WebM", "webm", "1080p", False, False),
    ("video_mov", "MOV", "mov", "1080p", False, False),
    ("video_m4v", "M4V", "m4v", "1080p", False, False),
    ("video_ts", "TS", "ts", "1080p", False, False),
    ("video_avi", "AVI", "avi", "1080p", False, True),
    ("video_mpeg", "MPEG", "mpeg", "1080p", False, True),
    ("video_ogv", "OGV", "ogv", "1080p", False, True),
    ("video_flv", "FLV", "flv", "1080p", False, True),
    ("video_3gp", "3GP", "3gp", "1080p", False, True),
    ("video_mp4_4k", "MP4", "mp4", "2160p (4K)", False, False),
    ("video_mkv_4k", "MKV", "mkv", "2160p (4K)", False, False),
)

_SOURCE_DURATION_CACHE: dict[str, float | None] = {}


def _apply_optional_env_params(settings: dict[str, Any], ctx: QAContext) -> None:
    for key in ("cookies_browser", "cookies_file", "proxy", "ffmpeg_path"):
        val = ctx.param(key)
        if val:
            settings[key] = val


def _build_video_settings(
    ctx: QAContext,
    case_dir: Path,
    *,
    output_format: str,
    quality_label: str,
) -> dict[str, Any]:
    settings = default_settings()
    settings.update(
        {
            "format": "video",
            "quality": quality_label,
            "output_format": output_format,
            "output_dir": str(case_dir),
            "single_only": True,
            "clean_sidecars": True,
            "duplicate_policy": "overwrite",
            "embed_metadata": True,
            "embed_chapters": True,
            "force_reencode": False,
            "video_codec": "Auto",
            "converter_device": "auto",
        }
    )
    _apply_optional_env_params(settings, ctx)
    return settings


def _get_source_duration(
    ctx: QAContext,
    engine: DownloadEngine,
    url: str,
    settings: dict[str, Any],
) -> tuple[float | None, str]:
    override = ctx.param("source_duration")
    if override:
        try:
            parsed = float(override)
            if parsed > 0:
                return parsed, ""
        except ValueError:
            pass

    if url in _SOURCE_DURATION_CACHE:
        return _SOURCE_DURATION_CACHE[url], ""

    yt_dlp_mod = load_yt_dlp()
    if yt_dlp_mod is None:
        _SOURCE_DURATION_CACHE[url] = None
        return None, "yt-dlp unavailable for source duration lookup"

    try:
        ydl_opts = engine.build_ytdlp_options(url, dict(settings))
        ydl_opts["quiet"] = True
        ydl_opts["no_warnings"] = True
        with yt_dlp_mod.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
        raw_dur = info.get("duration") if isinstance(info, dict) else None
        duration_val = float(raw_dur) if raw_dur is not None and float(raw_dur) > 0 else None
        _SOURCE_DURATION_CACHE[url] = duration_val
        return duration_val, ""
    except Exception as exc:  # noqa: BLE001
        _SOURCE_DURATION_CACHE[url] = None
        return None, f"{type(exc).__name__}: {exc}"


def _resolve_encode_path(
    log_cap: EngineLogCapture,
    *,
    is_legacy: bool,
    vcodec: str,
) -> str:
    inspection = inspect_engine_logs(log_cap)
    if inspection.encode_path != "n/a":
        return inspection.encode_path
    text_low = log_cap.text().lower()
    if "not converting video file" in text_low or "already is in target format" in text_low:
        return "passthrough"
    if is_legacy or "converting video from" in text_low:
        return f"cpu:{vcodec or 'ffmpeg'}"
    if "merging formats into" in text_low:
        return "passthrough"
    return "n/a"


def _run_video_case(
    ctx: QAContext,
    *,
    case_id: str,
    output_format: str,
    ext: str,
    quality_label: str,
    cache_1080p_mp4: bool,
    is_legacy: bool,
) -> QACaseResult:
    if not ctx.url:
        return make_skip_result(case_id, SUITE_NAME, "Missing --url")

    started = time.monotonic()
    case_dir = ctx.case_dir(case_id)
    settings = _build_video_settings(
        ctx,
        case_dir,
        output_format=output_format,
        quality_label=quality_label,
    )
    details: dict[str, Any] = {
        "output_format": output_format,
        "ext": ext,
        "quality": quality_label,
        "legacy_reencode": is_legacy,
        "used_network": True,
    }

    with EngineLogCapture() as log_cap:
        engine = DownloadEngine(
            settings,
            log=log_cap.log_callback,
            status=log_cap.status_callback,
            error=log_cap.error_callback,
            archive_db_path=ctx.archive_db_path(),
        )
        try:
            engine.process_url(ctx.url, dict(settings))
        except Exception as exc:  # noqa: BLE001
            details["log_tail"] = log_cap.lines[-12:]
            return make_fail_result(
                case_id,
                SUITE_NAME,
                exc,
                elapsed_sec=time.monotonic() - started,
                details=details,
            )

    last_res = engine.last_result if isinstance(engine.last_result, dict) else {}
    if last_res.get("skipped"):
        details["log_tail"] = log_cap.lines[-12:]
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
        final_path = find_primary_media_file(case_dir, preferred_exts=[ext])

    if final_path is None:
        details["log_tail"] = log_cap.lines[-12:]
        return make_fail_result(
            case_id,
            SUITE_NAME,
            f"No .{ext} output file produced in {case_dir}",
            elapsed_sec=time.monotonic() - started,
            details=details,
        )

    details["output_path"] = str(final_path)
    if final_path.suffix.lower() != f".{ext}":
        return make_fail_result(
            case_id,
            SUITE_NAME,
            f"Unexpected output extension {final_path.suffix!r} (expected '.{ext}')",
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

    encode_path = _resolve_encode_path(log_cap, is_legacy=is_legacy, vcodec=probe.vcodec)
    details.update(
        {
            "format_name": probe.format_name,
            "duration_sec": probe.duration_sec,
            "video_stream_count": len(probe.video_streams),
            "audio_stream_count": len(probe.audio_streams),
        }
    )

    if not probe.is_healthy or not probe.format_name:
        return make_fail_result(
            case_id,
            SUITE_NAME,
            f"Unhealthy or invalid container probe for {final_path.name}",
            elapsed_sec=time.monotonic() - started,
            file_size_mb=probe.size_mb,
            vcodec=probe.vcodec,
            acodec=probe.acodec,
            resolution=probe.resolution,
            pix_fmt=probe.pix_fmt,
            metadata_date=probe.metadata_date,
            encode_path=encode_path,
            details=details,
        )

    if not probe.video_streams or not probe.audio_streams or probe.width <= 0 or probe.height <= 0:
        return make_fail_result(
            case_id,
            SUITE_NAME,
            (
                f"Expected non-zero video & audio streams; got "
                f"video={len(probe.video_streams)}, audio={len(probe.audio_streams)}, "
                f"res={probe.resolution or 'none'}"
            ),
            elapsed_sec=time.monotonic() - started,
            file_size_mb=probe.size_mb,
            vcodec=probe.vcodec,
            acodec=probe.acodec,
            resolution=probe.resolution,
            pix_fmt=probe.pix_fmt,
            metadata_date=probe.metadata_date,
            encode_path=encode_path,
            details=details,
        )

    source_duration, dur_lookup_err = _get_source_duration(ctx, engine, ctx.url, settings)
    details["source_duration_sec"] = source_duration
    if dur_lookup_err:
        details["source_duration_lookup_note"] = dur_lookup_err

    dur_ok, dur_err = check_duration_close(probe.duration_sec, source_duration, tolerance_sec=3.0)
    if not dur_ok:
        return make_fail_result(
            case_id,
            SUITE_NAME,
            dur_err,
            elapsed_sec=time.monotonic() - started,
            file_size_mb=probe.size_mb,
            vcodec=probe.vcodec,
            acodec=probe.acodec,
            resolution=probe.resolution,
            pix_fmt=probe.pix_fmt,
            metadata_date=probe.metadata_date,
            encode_path=encode_path,
            details=details,
        )

    metadata_date = probe.metadata_date
    if ext in MP4_METADATA_DATE_EXTS:
        date_ok, date_val, date_err = validate_metadata_date(probe.tags, required=False)
        metadata_date = date_val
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
                encode_path=encode_path,
                details=details,
            )

    if quality_label == "2160p (4K)" and probe.height > 2160:
        return make_fail_result(
            case_id,
            SUITE_NAME,
            f"Output height {probe.height}px exceeds 2160p cap",
            elapsed_sec=time.monotonic() - started,
            file_size_mb=probe.size_mb,
            vcodec=probe.vcodec,
            acodec=probe.acodec,
            resolution=probe.resolution,
            pix_fmt=probe.pix_fmt,
            metadata_date=metadata_date,
            encode_path=encode_path,
            details=details,
        )

    if cache_1080p_mp4:
        cached = ctx.set_shared_artifact("1080p.mp4", final_path)
        details["cached_shared_artifact"] = str(cached)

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
        metadata_date=metadata_date,
        encode_path=encode_path,
        details=details,
        error="",
    )


@register_suite(
    SUITE_NAME,
    "All 11 video containers at 1080p (remux & legacy) plus 2160p 4K MP4/MKV",
    order=10,
)
class VideoContainersSuite(BaseQASuite):
    """Verify live video downloads across all 11 supported containers."""

    def get_cases(self, ctx: QAContext) -> list[QACase]:
        cases: list[QACase] = []
        for case_id, output_format, ext, quality_label, cache_1080p_mp4, is_legacy in _VIDEO_CONTAINER_SPECS:
            def _make_fn(
                cid: str = case_id,
                fmt: str = output_format,
                target_ext: str = ext,
                qual: str = quality_label,
                cache_mp4: bool = cache_1080p_mp4,
                legacy: bool = is_legacy,
            ):
                return lambda c: _run_video_case(
                    c,
                    case_id=cid,
                    output_format=fmt,
                    ext=target_ext,
                    quality_label=qual,
                    cache_1080p_mp4=cache_mp4,
                    is_legacy=legacy,
                )

            cases.append(
                QACase(
                    case_id=case_id,
                    fn=_make_fn(),
                    description=f"Download {quality_label} as {output_format} (.{ext})",
                    is_network=True,
                )
            )
        return cases
