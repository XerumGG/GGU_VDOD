"""Playlist batch pacing QA suite (DomainPacer jitter + sleep_interval_requests without 429)."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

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
    inspect_engine_logs,
    inspect_engine_pacing,
    locate_ffprobe,
    probe_media,
)

ensure_src_on_path()

from ggu_vdod.config.manager import default_settings
from ggu_vdod.core.pacing import DomainPacer
from ggu_vdod.download.engine import DownloadEngine, expand_playlist_urls


def _apply_optional_params(settings: dict[str, Any], ctx: QAContext) -> dict[str, Any]:
    for key in ("cookies_browser", "cookies_file", "proxy", "ffmpeg_path", "converter_device"):
        val = ctx.param(key)
        if val is not None and val.strip():
            settings[key] = val.strip()
    return settings


@register_suite(
    "pacing",
    "Playlist batch pacing check (DomainPacer jitter + sleep_interval_requests without HTTP 429).",
    order=60,
)
class PacingSuite(BaseQASuite):
    """Verify DomainPacer activates Tier 2+ pacing on a 10+ item playlist (first 3 items)."""

    def get_cases(self, ctx: QAContext) -> list[QACase]:
        return [
            QACase(
                case_id="pacing_playlist_auto",
                fn=self._run_playlist_pacing,
                description="10+ item playlist first-3-items run with batch_pacing='auto'",
                is_network=True,
            )
        ]

    def _run_playlist_pacing(self, ctx: QAContext) -> QACaseResult:
        case_id = "pacing_playlist_auto"
        if not ctx.playlist_url:
            return make_skip_result(case_id, self.name, "No --playlist-url supplied")

        started = time.monotonic()
        case_dir = ctx.case_dir(case_id)
        settings = default_settings()
        settings.update(
            {
                "format": "video",
                "quality": "360p",
                "output_format": "MP4",
                "output_dir": str(case_dir),
                "single_only": True,
                "clean_sidecars": True,
                "duplicate_policy": "overwrite",
                "batch_pacing": "auto",
                "max_concurrent_downloads": 1,
            }
        )
        _apply_optional_params(settings, ctx)

        output_files: list[str] = []
        item_timestamps: list[dict[str, Any]] = []
        pacer = DomainPacer()

        def _on_item_started(url: str, index: int, total: int) -> None:
            item_timestamps.append(
                {
                    "url": url,
                    "index": index,
                    "total": total,
                    "started_monotonic": round(time.monotonic() - started, 3),
                }
            )

        def _on_item_finished(url: str, success: bool, _fmt: str = "video", result: dict | None = None) -> None:
            final_file = str((result or {}).get("final_file") or "").strip()
            if final_file:
                output_files.append(final_file)
            for entry in item_timestamps:
                if entry["url"] == url and "finished_monotonic" not in entry:
                    entry["finished_monotonic"] = round(time.monotonic() - started, 3)
                    entry["success"] = bool(success)
                    break

        with EngineLogCapture() as cap:
            try:
                expanded = expand_playlist_urls(
                    [ctx.playlist_url],
                    log=cap.log_callback,
                    max_items=50,
                    settings=settings,
                )
                total_count = len(expanded)
                if total_count < 10:
                    raise ValueError(
                        f"Playlist expanded to {total_count} item(s); need >= 10 items to trigger "
                        "DomainPacer batch pacing (Tier 2+)"
                    )

                first_three = expanded[:3]
                first_three_urls = [item_url for _title, item_url in first_three]
                settings["playlist_count"] = total_count

                engine = DownloadEngine(
                    settings,
                    log=cap.log_callback,
                    status=cap.status_callback,
                    error=cap.error_callback,
                    on_item_started=_on_item_started,
                    on_item_finished=_on_item_finished,
                    archive_db_path=ctx.archive_db_path(),
                    pacer=pacer,
                )

                success_count, failure_count = engine.run_queue(first_three_urls)
                log_info = inspect_engine_logs(cap)
                pacing_info = inspect_engine_pacing(
                    engine,
                    first_three_urls[0],
                    batch_count=total_count,
                    mode="auto",
                    logs=cap,
                )

                if any("retrying" in line.lower() for line in cap.lines):
                    raise RuntimeError("Downloader triggered internal retry or fallback during single-run QA check")
                if pacing_info.rate_limit_429_seen or log_info.rate_limit_429_seen:
                    raise RuntimeError("HTTP 429 rate limit detected in engine logs")
                if log_info.pacing_cooldown_triggered:
                    raise RuntimeError("DomainPacer rate-limit cooldown triggered unexpectedly")
                if failure_count > 0 or success_count != len(first_three_urls):
                    raise RuntimeError(
                        f"Playlist first-3 run incomplete: success={success_count}, failed={failure_count}"
                    )
                if pacing_info.tier < 2:
                    raise ValueError(
                        f"Expected DomainPacer tier >= 2 for {total_count} items, got tier={pacing_info.tier}"
                    )
                if not pacing_info.jitter_active:
                    raise ValueError(
                        f"Expected DomainPacer jitter active (min={pacing_info.min_jitter_seconds}, "
                        f"max={pacing_info.max_jitter_seconds}, next_start={pacing_info.domain_next_start})"
                    )
                if not pacing_info.sleep_opts_active:
                    raise ValueError(
                        f"Expected yt-dlp sleep_interval_requests > 0, got {pacing_info.sleep_interval_requests!r}"
                    )

                ffprobe_exe = locate_ffprobe(str(settings.get("ffmpeg_path") or "")) or ""
                total_bytes = 0
                for raw_path in output_files:
                    p = Path(raw_path)
                    size_ok, size_bytes, size_err = check_file_size(p, min_bytes=32 * 1024)
                    if not size_ok:
                        raise ValueError(size_err)
                    total_bytes += size_bytes
                    probe = probe_media(p, ffprobe_path=ffprobe_exe)
                    if not probe.is_healthy:
                        raise ValueError(f"Unhealthy playlist item output: {p.name}")

                if len(output_files) != len(first_three_urls):
                    raise ValueError(
                        f"Expected {len(first_three_urls)} output files, found {len(output_files)}"
                    )

                return QACaseResult(
                    case_id=case_id,
                    suite=self.name,
                    status="PASS",
                    elapsed_sec=round(time.monotonic() - started, 3),
                    file_size_mb=round(total_bytes / (1024.0 * 1024.0), 3),
                    encode_path=log_info.encode_path,
                    details={
                        "output_files": output_files,
                        "playlist_url": ctx.playlist_url,
                        "playlist_item_count": total_count,
                        "tested_item_urls": first_three_urls,
                        "host": pacing_info.host,
                        "mode": pacing_info.mode,
                        "tier": pacing_info.tier,
                        "min_jitter_seconds": pacing_info.min_jitter_seconds,
                        "max_jitter_seconds": pacing_info.max_jitter_seconds,
                        "sleep_interval_requests": pacing_info.sleep_interval_requests,
                        "domain_next_start": pacing_info.domain_next_start,
                        "jitter_active": pacing_info.jitter_active,
                        "sleep_opts_active": pacing_info.sleep_opts_active,
                        "rate_limit_429_seen": pacing_info.rate_limit_429_seen,
                        "item_timestamps": item_timestamps,
                        "used_network": True,
                    },
                )
            except Exception as exc:  # noqa: BLE001
                err_tail = cap.text()
                msg = f"{type(exc).__name__}: {exc}"
                if err_tail:
                    msg = f"{msg}\n{err_tail}"
                return make_fail_result(
                    case_id,
                    self.name,
                    msg,
                    elapsed_sec=round(time.monotonic() - started, 3),
                    details={
                        "output_files": output_files,
                        "playlist_url": ctx.playlist_url,
                        "item_timestamps": item_timestamps,
                        "used_network": True,
                    },
                )
