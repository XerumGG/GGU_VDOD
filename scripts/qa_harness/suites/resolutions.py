"""QA suite: all 7 resolution tiers in MP4 (2160p down to 144p)."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from ggu_vdod.config.manager import default_settings
from ggu_vdod.download.engine import DownloadEngine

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
    check_file_size,
    check_resolution_tier,
    find_primary_media_file,
    inspect_engine_logs,
    probe_media,
    validate_metadata_date,
)

ensure_src_on_path()

SUITE_NAME = "resolutions"
MIN_TIER_BYTES = 32 * 1024

# (case_id, ui_quality_label, requested_height)
_RESOLUTION_TIERS: tuple[tuple[str, str, int], ...] = (
    ("resolutions_2160p", "2160p (4K)", 2160),
    ("resolutions_1440p", "1440p (2K)", 1440),
    ("resolutions_1080p", "1080p", 1080),
    ("resolutions_720p", "720p", 720),
    ("resolutions_480p", "480p", 480),
    ("resolutions_360p", "360p", 360),
    ("resolutions_144p", "144p", 144),
)


def _apply_optional_env_params(settings: dict[str, Any], ctx: QAContext) -> None:
    for key in ("cookies_browser", "cookies_file", "proxy", "ffmpeg_path"):
        val = ctx.param(key)
        if val:
            settings[key] = val


def _build_resolution_settings(
    ctx: QAContext,
    case_dir: Path,
    *,
    quality_label: str,
) -> dict[str, Any]:
    settings = default_settings()
    settings.update(
        {
            "format": "video",
            "quality": quality_label,
            "output_format": "MP4",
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


def _resolve_encode_path(log_cap: EngineLogCapture) -> str:
    inspection = inspect_engine_logs(log_cap)
    if inspection.encode_path != "n/a":
        return inspection.encode_path
    text_low = log_cap.text().lower()
    if "not converting video file" in text_low or "merging formats into" in text_low:
        return "passthrough"
    return "n/a"


def _run_resolution_case(
    ctx: QAContext,
    *,
    case_id: str,
    quality_label: str,
    requested_height: int,
) -> QACaseResult:
    if not ctx.url:
        return make_skip_result(case_id, SUITE_NAME, "Missing --url")

    started = time.monotonic()
    case_dir = ctx.case_dir(case_id)
    settings = _build_resolution_settings(ctx, case_dir, quality_label=quality_label)
    details: dict[str, Any] = {
        "quality": quality_label,
        "requested_height": requested_height,
        "output_format": "MP4",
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
        final_path = find_primary_media_file(case_dir, preferred_exts=["mp4"])

    if final_path is None:
        details["log_tail"] = log_cap.lines[-12:]
        return make_fail_result(
            case_id,
            SUITE_NAME,
            f"No .mp4 output file produced in {case_dir}",
            elapsed_sec=time.monotonic() - started,
            details=details,
        )

    details["output_path"] = str(final_path)
    if final_path.suffix.lower() != ".mp4":
        return make_fail_result(
            case_id,
            SUITE_NAME,
            f"Unexpected output extension {final_path.suffix!r} (expected '.mp4')",
            elapsed_sec=time.monotonic() - started,
            details=details,
        )

    size_ok, size_bytes, size_err = check_file_size(final_path, min_bytes=MIN_TIER_BYTES)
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

    encode_path = _resolve_encode_path(log_cap)
    details.update(
        {
            "actual_width": probe.width,
            "actual_height": probe.height,
            "duration_sec": probe.duration_sec,
            "format_warnings": [
                line for line in log_cap.lines if "requested" in line.lower() and "p;" in line.lower()
            ],
        }
    )

    if not probe.is_healthy or not probe.video_streams or not probe.audio_streams:
        return make_fail_result(
            case_id,
            SUITE_NAME,
            (
                f"Expected healthy MP4 with video & audio streams; got "
                f"healthy={probe.is_healthy}, video={len(probe.video_streams)}, audio={len(probe.audio_streams)}"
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

    tier_ok, tier_err = check_resolution_tier(probe.width, probe.height, requested_height)
    if not tier_ok:
        return make_fail_result(
            case_id,
            SUITE_NAME,
            tier_err,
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
            encode_path=encode_path,
            details=details,
        )

    if requested_height == 1080 and ctx.get_shared_artifact("1080p.mp4") is None:
        ctx.set_shared_artifact("1080p.mp4", final_path)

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
        encode_path=encode_path,
        details=details,
        error="",
    )


@register_suite(
    SUITE_NAME,
    "All 7 resolution tiers in MP4 (2160p, 1440p, 1080p, 720p, 480p, 360p, 144p)",
    order=20,
)
class ResolutionsSuite(BaseQASuite):
    """Verify MP4 resolution selection across all 7 HEIGHT_MAP tiers."""

    def get_cases(self, ctx: QAContext) -> list[QACase]:
        cases: list[QACase] = []
        for case_id, quality_label, requested_height in _RESOLUTION_TIERS:
            def _make_fn(
                cid: str = case_id,
                qual: str = quality_label,
                req_h: int = requested_height,
            ):
                return lambda c: _run_resolution_case(
                    c,
                    case_id=cid,
                    quality_label=qual,
                    requested_height=req_h,
                )

            cases.append(
                QACase(
                    case_id=case_id,
                    fn=_make_fn(),
                    description=f"Download MP4 at {quality_label} (height <= {requested_height})",
                    is_network=True,
                )
            )
        return cases
