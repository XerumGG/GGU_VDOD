"""Audio output format QA suite (all 10 formats at 320 kbps lossy / native lossless)."""

from __future__ import annotations

import time
from dataclasses import dataclass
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
    find_primary_media_file,
    inspect_engine_logs,
    locate_ffprobe,
    probe_media,
)

ensure_src_on_path()

from ggu_vdod.config.manager import default_settings
from ggu_vdod.download.engine import DownloadEngine


@dataclass(frozen=True)
class _AudioFormatSpec:
    key: str
    output_format: str
    target_ext: str
    lossy: bool
    expected_codecs: tuple[str, ...]


_AUDIO_SPECS: tuple[_AudioFormatSpec, ...] = (
    _AudioFormatSpec("mp3", "MP3", "mp3", True, ("mp3",)),
    _AudioFormatSpec("wav", "WAV", "wav", False, ("pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_f32le")),
    _AudioFormatSpec("ogg", "OGG", "ogg", True, ("vorbis",)),
    _AudioFormatSpec("m4a", "M4A", "m4a", True, ("aac",)),
    _AudioFormatSpec("flac", "FLAC", "flac", False, ("flac",)),
    _AudioFormatSpec("opus", "Opus", "opus", True, ("opus",)),
    _AudioFormatSpec("aac", "AAC", "aac", True, ("aac",)),
    _AudioFormatSpec("wma", "WMA", "wma", True, ("wmav2", "wmav1")),
    _AudioFormatSpec("aiff", "AIFF", "aiff", False, ("pcm_s16be", "pcm_s24be", "pcm_s32be")),
    _AudioFormatSpec("alac", "ALAC", "m4a", False, ("alac",)),
)


def _apply_optional_params(settings: dict[str, Any], ctx: QAContext) -> dict[str, Any]:
    for key in ("cookies_browser", "cookies_file", "proxy", "ffmpeg_path", "converter_device"):
        val = ctx.param(key)
        if val is not None and val.strip():
            settings[key] = val.strip()
    return settings


def _resolve_audio_duration(probe_duration: float | None, audio_streams: list[dict[str, Any]]) -> float | None:
    if probe_duration is not None and probe_duration > 0.0:
        return probe_duration
    if audio_streams:
        raw = audio_streams[0].get("duration")
        if raw is not None:
            try:
                val = float(raw)
                if val > 0.0:
                    return val
            except (TypeError, ValueError):
                pass
    return probe_duration


@register_suite(
    "audio",
    "All 10 audio output formats at 320 kbps (lossy) or native (lossless).",
    order=40,
)
class AudioFormatsSuite(BaseQASuite):
    """Verify all 10 UI audio formats through the real DownloadEngine."""

    def get_cases(self, ctx: QAContext) -> list[QACase]:
        return [
            QACase(
                case_id=f"audio_{spec.key}",
                fn=lambda run_ctx, _spec=spec: self._run_format_case(run_ctx, _spec),
                description=f"Audio format {spec.output_format} ({'320 kbps' if spec.lossy else 'native lossless'})",
                is_network=True,
            )
            for spec in _AUDIO_SPECS
        ]

    def _run_format_case(self, ctx: QAContext, spec: _AudioFormatSpec) -> QACaseResult:
        case_id = f"audio_{spec.key}"
        if not ctx.url:
            return make_skip_result(case_id, self.name, "No --url supplied")

        started = time.monotonic()
        case_dir = ctx.case_dir(case_id)
        settings = default_settings()
        settings.update(
            {
                "format": "audio",
                "output_format": spec.output_format,
                "quality": "320 kbps (Best)",
                "output_dir": str(case_dir),
                "single_only": True,
                "clean_sidecars": True,
                "duplicate_policy": "overwrite",
            }
        )
        _apply_optional_params(settings, ctx)

        out_path: Path | None = None
        with EngineLogCapture() as cap:
            engine = DownloadEngine(
                settings,
                log=cap.log_callback,
                status=cap.status_callback,
                error=cap.error_callback,
                archive_db_path=ctx.archive_db_path(),
            )
            try:
                engine.process_url(ctx.url, dict(settings))
                last_result = dict(engine.last_result or {})
                final_file = str(last_result.get("final_file") or "").strip()
                out_path = Path(final_file) if final_file else None
                if out_path is None or not out_path.is_file():
                    out_path = find_primary_media_file(case_dir, preferred_exts=[spec.target_ext])

                if out_path is None:
                    raise FileNotFoundError(
                        f"No .{spec.target_ext} output produced in {case_dir} for {spec.output_format}"
                    )

                size_ok, size_bytes, size_err = check_file_size(out_path, min_bytes=16 * 1024)
                if not size_ok:
                    raise ValueError(size_err)

                if out_path.suffix.lower() != f".{spec.target_ext}":
                    raise ValueError(
                        f"Expected extension .{spec.target_ext} for {spec.output_format}, got {out_path.suffix}"
                    )

                ffprobe_exe = locate_ffprobe(str(settings.get("ffmpeg_path") or "")) or ""
                probe = probe_media(out_path, ffprobe_path=ffprobe_exe)
                duration_sec = _resolve_audio_duration(probe.duration_sec, probe.audio_streams)
                log_info = inspect_engine_logs(cap)

                details: dict[str, Any] = {
                    "output_path": str(out_path),
                    "output_format": spec.output_format,
                    "target_ext": spec.target_ext,
                    "lossy": spec.lossy,
                    "requested_bitrate": "320k" if spec.lossy else "native",
                    "size_bytes": size_bytes,
                    "duration_sec": duration_sec,
                    "audio_stream_count": len(probe.audio_streams),
                    "video_stream_count": len(probe.video_streams),
                    "attached_pic_count": probe.attached_pic_count,
                    "sample_rate": probe.audio_streams[0].get("sample_rate") if probe.audio_streams else None,
                    "channels": probe.audio_streams[0].get("channels") if probe.audio_streams else None,
                    "bit_rate": probe.audio_streams[0].get("bit_rate") if probe.audio_streams else None,
                    "used_network": True,
                }

                if not probe.audio_streams:
                    raise ValueError(f"Output {out_path.name} has zero audio streams")
                if probe.video_streams:
                    raise ValueError(
                        f"Audio output {out_path.name} unexpectedly contains {len(probe.video_streams)} "
                        f"non-cover-art video stream(s)"
                    )
                if probe.acodec not in spec.expected_codecs:
                    raise ValueError(
                        f"Expected audio codec in {spec.expected_codecs}, got {probe.acodec!r}"
                    )
                if duration_sec is None or duration_sec <= 0.0:
                    raise ValueError(f"Invalid or zero audio duration: {duration_sec}")

                if spec.key == "mp3":
                    ctx.set_shared_artifact("320k.mp3", out_path)
                    details["cached_artifact"] = "320k.mp3"

                return QACaseResult(
                    case_id=case_id,
                    suite=self.name,
                    status="PASS",
                    elapsed_sec=round(time.monotonic() - started, 3),
                    file_size_mb=probe.size_mb,
                    acodec=probe.acodec,
                    metadata_date=probe.metadata_date,
                    encode_path=log_info.encode_path,
                    details=details,
                )
            except Exception as exc:  # noqa: BLE001
                err_tail = cap.text()
                msg = f"{type(exc).__name__}: {exc}"
                if err_tail:
                    msg = f"{msg}\n{err_tail}"
                fail_details: dict[str, Any] = {
                    "output_format": spec.output_format,
                    "target_ext": spec.target_ext,
                    "used_network": True,
                }
                if out_path is not None:
                    fail_details["output_path"] = str(out_path)
                return make_fail_result(
                    case_id,
                    self.name,
                    msg,
                    elapsed_sec=round(time.monotonic() - started, 3),
                    details=fail_details,
                )
