"""UniversalConverter local smoke checks (video, audio, and thumbnail conversions)."""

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
    check_duration_close,
    check_file_size,
    find_primary_media_file,
    locate_ffprobe,
    probe_image,
    probe_media,
)

ensure_src_on_path()

from ggu_vdod.config.manager import default_settings
from ggu_vdod.config.paths import get_default_ffmpeg_path
from ggu_vdod.converter.engine import get_universal_converter
from ggu_vdod.download.engine import DownloadEngine, load_yt_dlp


def _apply_optional_params(settings: dict[str, Any], ctx: QAContext) -> dict[str, Any]:
    for key in ("cookies_browser", "cookies_file", "proxy", "ffmpeg_path", "converter_device"):
        val = ctx.param(key)
        if val is not None and val.strip():
            settings[key] = val.strip()
    return settings


def _resolve_ffmpeg_option(ctx: QAContext) -> str:
    return (ctx.param("ffmpeg_path") or "").strip() or (get_default_ffmpeg_path() or "")


def _download_single_source(
    ctx: QAContext,
    *,
    sub_dir_name: str,
    overrides: dict[str, Any],
    preferred_ext: str,
) -> Path:
    source_dir = ctx.out_dir / "cases" / "_shared_converter_sources" / sub_dir_name
    source_dir.mkdir(parents=True, exist_ok=True)
    settings = default_settings()
    settings.update(
        {
            "output_dir": str(source_dir),
            "single_only": True,
            "clean_sidecars": True,
            "duplicate_policy": "overwrite",
        }
    )
    settings.update(overrides)
    _apply_optional_params(settings, ctx)

    with EngineLogCapture() as cap:
        engine = DownloadEngine(
            settings,
            log=cap.log_callback,
            status=cap.status_callback,
            error=cap.error_callback,
            archive_db_path=ctx.archive_db_path(),
        )
        engine.process_url(ctx.url or "", dict(settings))
        last_result = dict(engine.last_result or {})
        final_file = str(last_result.get("final_file") or "").strip()
        out_path = Path(final_file) if final_file else None
        if out_path is None or not out_path.is_file():
            out_path = find_primary_media_file(source_dir, preferred_exts=[preferred_ext])
        if out_path is None or not out_path.is_file():
            raise FileNotFoundError(
                f"Standalone Downloader failed to produce .{preferred_ext} in {source_dir}"
            )
        return out_path


def _ensure_mp4_artifact(ctx: QAContext) -> tuple[Path | None, bool]:
    for key in ("1080p.mp4", "mp4_1080p"):
        cached = ctx.get_shared_artifact(key)
        if cached is not None:
            return cached, False
    if not ctx.url:
        return None, False
    downloaded = _download_single_source(
        ctx,
        sub_dir_name="mp4_1080p",
        overrides={
            "format": "video",
            "quality": "1080p",
            "output_format": "MP4",
        },
        preferred_ext="mp4",
    )
    return ctx.set_shared_artifact("1080p.mp4", downloaded), True


def _ensure_mp3_artifact(ctx: QAContext) -> tuple[Path | None, bool]:
    cached = ctx.get_shared_artifact("320k.mp3")
    if cached is not None:
        return cached, False
    if not ctx.url:
        return None, False
    downloaded = _download_single_source(
        ctx,
        sub_dir_name="mp3_320k",
        overrides={
            "format": "audio",
            "quality": "320 kbps (Best)",
            "output_format": "MP3",
        },
        preferred_ext="mp3",
    )
    return ctx.set_shared_artifact("320k.mp3", downloaded), True


def _ensure_thumbnail_artifact(ctx: QAContext) -> tuple[Path | None, bool]:
    for key in ("thumbnail.jpg", "thumbnail.webp", "thumbnail"):
        cached = ctx.get_shared_artifact(key)
        if cached is not None:
            return cached, False
    if not ctx.url:
        return None, False

    thumb_dir = ctx.out_dir / "cases" / "_shared_converter_sources" / "thumbnail"
    thumb_dir.mkdir(parents=True, exist_ok=True)
    settings = default_settings()
    settings.update(
        {
            "output_dir": str(thumb_dir),
            "single_only": True,
            "duplicate_policy": "overwrite",
        }
    )
    _apply_optional_params(settings, ctx)

    yt_dlp_mod = load_yt_dlp()
    if yt_dlp_mod is None:
        raise RuntimeError("yt-dlp library is missing")

    with EngineLogCapture() as cap:
        engine = DownloadEngine(
            settings,
            log=cap.log_callback,
            status=cap.status_callback,
            error=cap.error_callback,
            archive_db_path=ctx.archive_db_path(),
        )
        ydl_opts = engine.build_ytdlp_options(ctx.url, settings, output_dir=str(thumb_dir))
        ydl_opts["skip_download"] = True
        ydl_opts["writethumbnail"] = True
        ydl_opts["outtmpl"] = str(thumb_dir / "thumbnail.%(ext)s")
        ydl_opts["postprocessors"] = [{"key": "FFmpegThumbnailsConvertor", "format": "jpg"}]

        with yt_dlp_mod.YoutubeDL(ydl_opts) as ydl:
            ydl.extract_info(ctx.url, download=True)

    thumb_path = find_primary_media_file(thumb_dir, preferred_exts=["jpg", "jpeg", "webp", "png"])
    if thumb_path is None or not thumb_path.is_file():
        raise FileNotFoundError(f"Failed to download thumbnail into {thumb_dir}")

    probe_image(thumb_path, min_bytes=100)
    cache_key = "thumbnail.jpg" if thumb_path.suffix.lower() in {".jpg", ".jpeg"} else "thumbnail"
    return ctx.set_shared_artifact(cache_key, thumb_path), True


def _detect_conv_encode_path(log_lines: list[str], fallback: str = "universal_converter") -> str:
    joined = "\n".join(log_lines).lower()
    if "remux" in joined or "copy" in joined:
        return "passthrough"
    for line in log_lines:
        if "[step " in line.lower() and " via " in line.lower():
            return line.split(" via ", 1)[-1].strip()
    return fallback


@register_suite(
    "converter",
    "Local UniversalConverter smoke checks (mp4->mkv/webm, mp3->flac/wav, thumb->png/webp).",
    order=50,
)
class ConverterSmokeSuite(BaseQASuite):
    """Run local media and image conversions via UniversalConverter."""

    def get_cases(self, ctx: QAContext) -> list[QACase]:
        return [
            QACase(
                case_id="converter_mp4_to_mkv",
                fn=lambda c: self._run_video_conv(c, "converter_mp4_to_mkv", "mkv", {"h264", "hevc", "vp9", "av1", "mpeg4"}),
                description="Convert cached 1080p.mp4 to MKV",
                is_network=False,
            ),
            QACase(
                case_id="converter_mp4_to_webm",
                fn=lambda c: self._run_video_conv(c, "converter_mp4_to_webm", "webm", {"vp9", "vp8", "av1"}),
                description="Convert cached 1080p.mp4 to WebM",
                is_network=False,
            ),
            QACase(
                case_id="converter_mp3_to_flac",
                fn=lambda c: self._run_audio_conv(c, "converter_mp3_to_flac", "flac", ("flac",)),
                description="Convert cached 320k.mp3 to FLAC",
                is_network=False,
            ),
            QACase(
                case_id="converter_mp3_to_wav",
                fn=lambda c: self._run_audio_conv(
                    c,
                    "converter_mp3_to_wav",
                    "wav",
                    ("pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_f32le"),
                ),
                description="Convert cached 320k.mp3 to WAV",
                is_network=False,
            ),
            QACase(
                case_id="converter_thumb_to_png",
                fn=lambda c: self._run_thumb_conv(c, "converter_thumb_to_png", "png"),
                description="Convert thumbnail jpg/webp to PNG",
                is_network=False,
            ),
            QACase(
                case_id="converter_thumb_to_webp",
                fn=lambda c: self._run_thumb_conv(c, "converter_thumb_to_webp", "webp"),
                description="Convert thumbnail jpg/png to WebP",
                is_network=False,
            ),
        ]

    def _run_video_conv(
        self,
        ctx: QAContext,
        case_id: str,
        dst_ext: str,
        expected_vcodecs: set[str],
    ) -> QACaseResult:
        started = time.monotonic()
        used_network = False
        dst_path = ctx.case_dir(case_id) / f"converted_1080p.{dst_ext}"
        try:
            src_path, used_network = _ensure_mp4_artifact(ctx)
            if src_path is None:
                return make_skip_result(
                    case_id,
                    self.name,
                    "No cached 1080p.mp4 in shared_artifacts and no --url supplied",
                )

            ffmpeg_path = _resolve_ffmpeg_option(ctx)
            ffprobe_exe = locate_ffprobe(ffmpeg_path) or ""
            src_probe = probe_media(src_path, ffprobe_path=ffprobe_exe)

            logs: list[str] = []
            conv = get_universal_converter()
            out_path = conv.execute(
                src_path,
                dst_path,
                accelerator="auto",
                options={"ffmpeg_path": ffmpeg_path},
                log_cb=logs.append,
            )

            size_ok, size_bytes, size_err = check_file_size(out_path, min_bytes=32 * 1024)
            if not size_ok:
                raise ValueError(size_err)

            probe = probe_media(out_path, ffprobe_path=ffprobe_exe)
            if not probe.video_streams:
                raise ValueError(f"Converted {out_path.name} has zero video streams")
            if not probe.audio_streams:
                raise ValueError(f"Converted {out_path.name} has zero audio streams")
            if expected_vcodecs and probe.vcodec not in expected_vcodecs:
                raise ValueError(
                    f"Expected video codec in {sorted(expected_vcodecs)}, got {probe.vcodec!r}"
                )
            if dst_ext == "webm" and probe.acodec not in {"opus", "vorbis"}:
                raise ValueError(f"Expected WebM audio codec opus/vorbis, got {probe.acodec!r}")

            dur_ok, dur_err = check_duration_close(probe.duration_sec, src_probe.duration_sec, tolerance_sec=3.0)
            if not dur_ok:
                raise ValueError(dur_err)

            return QACaseResult(
                case_id=case_id,
                suite=self.name,
                status="PASS",
                elapsed_sec=round(time.monotonic() - started, 3),
                file_size_mb=probe.size_mb,
                vcodec=probe.vcodec,
                acodec=probe.acodec,
                resolution=probe.resolution,
                pix_fmt=probe.pix_fmt,
                encode_path=_detect_conv_encode_path(logs),
                details={
                    "output_path": str(out_path),
                    "source_path": str(src_path),
                    "size_bytes": size_bytes,
                    "duration_sec": probe.duration_sec,
                    "used_network": used_network,
                    "pipeline_logs": logs,
                },
            )
        except Exception as exc:  # noqa: BLE001
            fail_details: dict[str, Any] = {"used_network": used_network}
            if dst_path.exists():
                fail_details["output_path"] = str(dst_path)
            return make_fail_result(
                case_id,
                self.name,
                exc,
                elapsed_sec=round(time.monotonic() - started, 3),
                details=fail_details,
            )

    def _run_audio_conv(
        self,
        ctx: QAContext,
        case_id: str,
        dst_ext: str,
        expected_acodecs: tuple[str, ...],
    ) -> QACaseResult:
        started = time.monotonic()
        used_network = False
        dst_path = ctx.case_dir(case_id) / f"converted_320k.{dst_ext}"
        try:
            src_path, used_network = _ensure_mp3_artifact(ctx)
            if src_path is None:
                return make_skip_result(
                    case_id,
                    self.name,
                    "No cached 320k.mp3 in shared_artifacts and no --url supplied",
                )

            ffmpeg_path = _resolve_ffmpeg_option(ctx)
            ffprobe_exe = locate_ffprobe(ffmpeg_path) or ""
            src_probe = probe_media(src_path, ffprobe_path=ffprobe_exe)

            logs: list[str] = []
            conv = get_universal_converter()
            out_path = conv.execute(
                src_path,
                dst_path,
                accelerator="auto",
                options={"ffmpeg_path": ffmpeg_path},
                log_cb=logs.append,
            )

            size_ok, size_bytes, size_err = check_file_size(out_path, min_bytes=16 * 1024)
            if not size_ok:
                raise ValueError(size_err)

            probe = probe_media(out_path, ffprobe_path=ffprobe_exe)
            if not probe.audio_streams:
                raise ValueError(f"Converted {out_path.name} has zero audio streams")
            if probe.video_streams:
                raise ValueError(f"Audio output {out_path.name} unexpectedly contains video streams")
            if probe.acodec not in expected_acodecs:
                raise ValueError(
                    f"Expected audio codec in {expected_acodecs}, got {probe.acodec!r}"
                )

            dur_ok, dur_err = check_duration_close(probe.duration_sec, src_probe.duration_sec, tolerance_sec=3.0)
            if not dur_ok:
                raise ValueError(dur_err)

            return QACaseResult(
                case_id=case_id,
                suite=self.name,
                status="PASS",
                elapsed_sec=round(time.monotonic() - started, 3),
                file_size_mb=probe.size_mb,
                acodec=probe.acodec,
                encode_path=_detect_conv_encode_path(logs),
                details={
                    "output_path": str(out_path),
                    "source_path": str(src_path),
                    "size_bytes": size_bytes,
                    "duration_sec": probe.duration_sec,
                    "used_network": used_network,
                    "pipeline_logs": logs,
                },
            )
        except Exception as exc:  # noqa: BLE001
            fail_details: dict[str, Any] = {"used_network": used_network}
            if dst_path.exists():
                fail_details["output_path"] = str(dst_path)
            return make_fail_result(
                case_id,
                self.name,
                exc,
                elapsed_sec=round(time.monotonic() - started, 3),
                details=fail_details,
            )

    def _run_thumb_conv(self, ctx: QAContext, case_id: str, dst_ext: str) -> QACaseResult:
        started = time.monotonic()
        used_network = False
        case_dir = ctx.case_dir(case_id)
        dst_path = case_dir / f"thumbnail_converted.{dst_ext}"
        try:
            thumb_path, used_network = _ensure_thumbnail_artifact(ctx)
            if thumb_path is None:
                return make_skip_result(
                    case_id,
                    self.name,
                    "No cached thumbnail in shared_artifacts and no --url supplied",
                )

            ffmpeg_path = _resolve_ffmpeg_option(ctx)
            conv = get_universal_converter()
            src_for_conv = thumb_path
            if thumb_path.suffix.lower().lstrip(".") == dst_ext:
                cached_png = ctx.get_shared_artifact("thumbnail.png")
                if cached_png is not None:
                    src_for_conv = cached_png
                else:
                    intermediate_png = case_dir / "thumbnail_intermediate.png"
                    conv.execute(
                        thumb_path,
                        intermediate_png,
                        accelerator="auto",
                        options={"ffmpeg_path": ffmpeg_path},
                    )
                    src_for_conv = ctx.set_shared_artifact("thumbnail.png", intermediate_png)

            logs: list[str] = []
            out_path = conv.execute(
                src_for_conv,
                dst_path,
                accelerator="auto",
                options={"ffmpeg_path": ffmpeg_path},
                log_cb=logs.append,
            )

            img_probe = probe_image(out_path, min_bytes=100)
            if img_probe.image_format != dst_ext:
                raise ValueError(
                    f"Expected image format {dst_ext!r}, got {img_probe.image_format!r}"
                )

            if dst_ext == "png":
                ctx.set_shared_artifact("thumbnail.png", out_path)

            return QACaseResult(
                case_id=case_id,
                suite=self.name,
                status="PASS",
                elapsed_sec=round(time.monotonic() - started, 3),
                file_size_mb=img_probe.size_mb,
                resolution=img_probe.resolution,
                encode_path=_detect_conv_encode_path(logs, fallback="pillow"),
                details={
                    "output_path": str(out_path),
                    "source_path": str(src_for_conv),
                    "image_format": img_probe.image_format,
                    "mode": img_probe.mode,
                    "size_bytes": img_probe.size_bytes,
                    "used_network": used_network,
                    "pipeline_logs": logs,
                },
            )
        except Exception as exc:  # noqa: BLE001
            fail_details: dict[str, Any] = {"used_network": used_network}
            if dst_path.exists():
                fail_details["output_path"] = str(dst_path)
            return make_fail_result(
                case_id,
                self.name,
                exc,
                elapsed_sec=round(time.monotonic() - started, 3),
                details=fail_details,
            )
