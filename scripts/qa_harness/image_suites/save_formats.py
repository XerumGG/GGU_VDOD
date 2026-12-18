"""Save As format conversion QA suite (all 9 formats on T1 Direct JPEG)."""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..core import ensure_src_on_path
from ..probes import inspect_image_strict, verify_image_directory
from . import (
    BaseImageQASuite,
    ImageQACase,
    ImageQACaseResult,
    ImageQAContext,
    make_image_fail_result,
    make_image_skip_result,
    register_image_suite,
)

ensure_src_on_path()

from ggu_vdod.image_downloader import (
    ImageDownloader,
    ImageDownloadOptions,
    extract_images,
)
from ggu_vdod.image_downloader.models import extract_domain


@dataclass(frozen=True)
class _SaveFormatSpec:
    key: str
    save_as: str
    label: str
    expected_ext: str
    expected_format: str


_SAVE_FORMAT_SPECS: tuple[_SaveFormatSpec, ...] = (
    _SaveFormatSpec("original", "original", "Original (Raw)", "jpg", "jpeg"),
    _SaveFormatSpec("png", "png", "PNG", "png", "png"),
    _SaveFormatSpec("jpg", "jpg", "JPG", "jpg", "jpeg"),
    _SaveFormatSpec("webp", "webp", "WEBP", "webp", "webp"),
    _SaveFormatSpec("avif", "avif", "AVIF", "avif", "avif"),
    _SaveFormatSpec("tiff", "tiff", "TIFF", "tiff", "tiff"),
    _SaveFormatSpec("bmp", "bmp", "BMP", "bmp", "bmp"),
    _SaveFormatSpec("gif", "gif", "GIF", "gif", "gif"),
    _SaveFormatSpec("ico", "ico", "ICO", "ico", "ico"),
)


def _apply_optional_params(kwargs: dict[str, Any], ctx: ImageQAContext) -> dict[str, Any]:
    for key in ("cookies_file", "cookies_browser", "user_agent"):
        val = ctx.param(key)
        if val is not None and val.strip():
            kwargs[key] = val.strip()
    return kwargs


@register_image_suite(
    "formats",
    "All 9 Save As formats (Original, PNG, JPG, WEBP, AVIF, TIFF, BMP, GIF, ICO).",
    order=30,
)
class SaveFormatsImageSuite(BaseImageQASuite):
    """Verify every Save As output format with strict magic-byte and Pillow decode checks."""

    def get_cases(self, ctx: ImageQAContext) -> list[ImageQACase]:
        source_url = ctx.url("t1_flickr_direct", "") or ""
        host_key = extract_domain(source_url) or "live.staticflickr.com"
        return [
            ImageQACase(
                case_id=f"formats_save_{spec.key}",
                fn=lambda run_ctx, _spec=spec: self._run_format_case(run_ctx, _spec),
                tier="T1",
                description=f"Save T1 Direct JPEG as {spec.label}",
                is_network=True,
                host_key=host_key,
            )
            for spec in _SAVE_FORMAT_SPECS
        ]

    def _run_format_case(self, ctx: ImageQAContext, spec: _SaveFormatSpec) -> ImageQACaseResult:
        case_id = f"formats_save_{spec.key}"
        target_url = ctx.url("t1_flickr_direct")
        if not target_url:
            return make_image_skip_result(case_id, self.name, "No t1_flickr_direct URL configured", tier="T1")

        started = time.monotonic()
        case_dir = ctx.case_dir(case_id)
        logs: list[str] = []
        opts_kwargs: dict[str, Any] = {
            "output_dir": case_dir,
            "engine": "auto",
            "save_as": spec.save_as,
            "min_resolution": "any",
            "folder_structure": "flat",
            "parallel_streams": 1,
            "strip_exif": False,
            "dedupe_sha256": False,
            "max_assets_per_url": 1,
            "timeout_seconds": 15.0,
        }
        _apply_optional_params(opts_kwargs, ctx)
        opts = ImageDownloadOptions(**opts_kwargs)

        discovered_count = 0
        downloaded_count = 0
        engine_used = ""
        out_path: Path | None = None

        try:
            assets = extract_images([target_url], options=opts, log_cb=logs.append)
            assets = assets[:1]
            discovered_count = len(assets)
            if not assets:
                raise RuntimeError(f"extract_images returned 0 assets for {target_url}")

            engine_used = assets[0].engine or "direct"
            dl = ImageDownloader(opts, on_log=logs.append, rate_limit_retries=0)
            results = dl.download_all_sync(assets, options=opts)
            if len(results) != 1:
                raise RuntimeError(f"Expected 1 ImageJobResult, got {len(results)}")

            job_res = results[0]
            engine_used = job_res.engine or engine_used
            if job_res.status != "completed" or not job_res.output_path:
                raise RuntimeError(
                    f"Download failed (status={job_res.status}, error={job_res.error or job_res.skipped_reason})"
                )

            out_path = Path(job_res.output_path)
            actual_ext = out_path.suffix.lower().lstrip(".")
            if actual_ext != spec.expected_ext:
                raise ValueError(
                    f"Expected output extension .{spec.expected_ext} for {spec.label}, got .{actual_ext}"
                )

            probe = inspect_image_strict(out_path, expected_format=spec.expected_format, min_bytes=100)
            batch = verify_image_directory(case_dir, expected_format=spec.expected_format, min_bytes=100)
            if not probe.ok or batch.corrupt_count > 0 or batch.valid_count != 1:
                raise ValueError(probe.error or f"Batch validation failed: {batch.corrupt}")

            if spec.key == "ico" and not (1 <= probe.width <= 256 and 1 <= probe.height <= 256):
                raise ValueError(f"Invalid ICO dimensions {probe.resolution}; expected <= 256x256")

            downloaded_count = batch.valid_count
            return ImageQACaseResult(
                case_id=case_id,
                suite=self.name,
                tier="T1",
                status="PASS",
                elapsed_sec=round(time.monotonic() - started, 3),
                engine_used=engine_used,
                discovered_count=discovered_count,
                downloaded_count=downloaded_count,
                sample_format=probe.pillow_format.upper(),
                sample_resolution=probe.resolution,
                exif_present=probe.exif_present,
                corrupt_files=batch.corrupt_count,
                details={
                    "output_path": str(out_path),
                    "url": target_url,
                    "save_as": spec.label,
                    "expected_ext": spec.expected_ext,
                    "magic_format": probe.magic_format,
                    "pillow_format": probe.pillow_format,
                    "mode": probe.mode,
                    "size_bytes": probe.size_bytes,
                    "used_network": True,
                    "logs": logs[-20:],
                },
            )
        except Exception as exc:  # noqa: BLE001
            fail_details: dict[str, Any] = {
                "url": target_url,
                "save_as": spec.label,
                "used_network": True,
                "logs": logs[-20:],
            }
            if out_path is not None:
                fail_details["output_path"] = str(out_path)
            return make_image_fail_result(
                case_id,
                self.name,
                exc,
                tier="T1",
                elapsed_sec=round(time.monotonic() - started, 3),
                engine_used=engine_used,
                discovered_count=discovered_count,
                downloaded_count=downloaded_count,
                corrupt_files=1 if out_path is not None else 0,
                details=fail_details,
            )
