"""EXIF/GPS privacy stripping and SHA-256 deduplication QA suite."""

from __future__ import annotations

import time
import uuid
from dataclasses import replace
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


def _apply_optional_params(kwargs: dict[str, Any], ctx: ImageQAContext) -> dict[str, Any]:
    for key in ("cookies_file", "cookies_browser", "user_agent"):
        val = ctx.param(key)
        if val is not None and val.strip():
            kwargs[key] = val.strip()
    return kwargs


@register_image_suite(
    "privacy",
    "EXIF/GPS metadata keep vs strip and SHA-256 duplicate detection (off vs on).",
    order=50,
)
class PrivacyDedupImageSuite(BaseImageQASuite):
    """Verify EXIF/GPS metadata preservation/removal and SHA-256 batch deduplication."""

    def get_cases(self, ctx: ImageQAContext) -> list[ImageQACase]:
        target_url = ctx.url("t1_flickr_direct", "") or ""
        host_key = extract_domain(target_url) or "live.staticflickr.com"
        return [
            ImageQACase(
                case_id="privacy_exif_keep",
                fn=lambda c: self._run_exif_case(c, "privacy_exif_keep", strip_exif=False),
                tier="T1",
                description="Strip EXIF & GPS = False keeps EXIF metadata",
                is_network=True,
                host_key=host_key,
            ),
            ImageQACase(
                case_id="privacy_exif_strip",
                fn=lambda c: self._run_exif_case(c, "privacy_exif_strip", strip_exif=True),
                tier="T1",
                description="Strip EXIF & GPS = True strips all EXIF/GPS while preserving dimensions",
                is_network=True,
                host_key=host_key,
            ),
            ImageQACase(
                case_id="privacy_dedup_off",
                fn=lambda c: self._run_dedup_case(c, "privacy_dedup_off", dedupe_sha256=False),
                tier="T1",
                description="Deduplicate via SHA-256 = False saves both duplicate items",
                is_network=True,
                host_key=host_key,
            ),
            ImageQACase(
                case_id="privacy_dedup_on",
                fn=lambda c: self._run_dedup_case(c, "privacy_dedup_on", dedupe_sha256=True),
                tier="T1",
                description="Deduplicate via SHA-256 = True saves 1 unique file and skips duplicate",
                is_network=True,
                host_key=host_key,
            ),
        ]

    def _run_exif_case(
        self,
        ctx: ImageQAContext,
        case_id: str,
        *,
        strip_exif: bool,
    ) -> ImageQACaseResult:
        target_url = ctx.url("t1_flickr_direct")
        if not target_url:
            return make_image_skip_result(case_id, self.name, "No t1_flickr_direct URL configured", tier="T1")

        started = time.monotonic()
        case_dir = ctx.case_dir(case_id)
        logs: list[str] = []
        opts_kwargs: dict[str, Any] = {
            "output_dir": case_dir,
            "engine": "auto",
            "save_as": "original",
            "min_resolution": "any",
            "folder_structure": "flat",
            "parallel_streams": 1,
            "strip_exif": strip_exif,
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
            assets = extract_images([target_url], options=opts, log_cb=logs.append)[:1]
            discovered_count = len(assets)
            if not assets:
                raise RuntimeError(f"extract_images returned 0 assets for {target_url}")

            engine_used = assets[0].engine or "direct"
            dl = ImageDownloader(opts, on_log=logs.append, rate_limit_retries=0)
            results = dl.download_all_sync(assets, options=opts)
            if len(results) != 1 or results[0].status != "completed" or not results[0].output_path:
                err = results[0].error if results else "no job result"
                raise RuntimeError(f"Download failed (strip_exif={strip_exif}): {err}")

            job_res = results[0]
            engine_used = job_res.engine or engine_used
            out_path = Path(job_res.output_path)
            downloaded_count = 1

            probe = inspect_image_strict(out_path, expected_format="jpeg", min_bytes=100)
            if not probe.ok:
                raise ValueError(probe.error or f"Strict image check failed on {out_path.name}")

            if strip_exif:
                if probe.exif_present or probe.exif_tag_count > 0 or probe.gps_tag_count > 0:
                    raise AssertionError(
                        f"EXIF/GPS metadata was NOT fully stripped: exif_present={probe.exif_present}, "
                        f"exif_tags={probe.exif_tag_count}, gps_tags={probe.gps_tag_count}"
                    )
                if (
                    job_res.width > 0
                    and job_res.height > 0
                    and {probe.width, probe.height} != {job_res.width, job_res.height}
                ):
                    raise AssertionError(
                        f"Dimensions changed after EXIF strip: before={job_res.width}x{job_res.height}, "
                        f"after={probe.resolution}"
                    )
            else:
                if not probe.exif_present or probe.exif_tag_count <= 0:
                    raise AssertionError(
                        f"Expected EXIF metadata on {out_path.name}, got exif_present={probe.exif_present}, "
                        f"exif_tags={probe.exif_tag_count}"
                    )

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
                corrupt_files=0,
                details={
                    "output_path": str(out_path),
                    "url": target_url,
                    "strip_exif": strip_exif,
                    "exif_present": probe.exif_present,
                    "exif_tag_count": probe.exif_tag_count,
                    "gps_tag_count": probe.gps_tag_count,
                    "original_dimensions": f"{job_res.width}x{job_res.height}",
                    "postprocessed": job_res.postprocessed,
                    "used_network": True,
                    "logs": logs[-20:],
                },
            )
        except Exception as exc:  # noqa: BLE001
            fail_details: dict[str, Any] = {
                "url": target_url,
                "strip_exif": strip_exif,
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

    def _run_dedup_case(
        self,
        ctx: ImageQAContext,
        case_id: str,
        *,
        dedupe_sha256: bool,
    ) -> ImageQACaseResult:
        target_url = ctx.url("t1_flickr_direct")
        if not target_url:
            return make_image_skip_result(case_id, self.name, "No t1_flickr_direct URL configured", tier="T1")

        started = time.monotonic()
        case_dir = ctx.case_dir(case_id)
        logs: list[str] = []
        opts_kwargs: dict[str, Any] = {
            "output_dir": case_dir,
            "engine": "auto",
            "save_as": "original",
            "min_resolution": "any",
            "folder_structure": "flat",
            "parallel_streams": 2,
            "strip_exif": False,
            "dedupe_sha256": dedupe_sha256,
            "max_assets_per_url": 2,
            "timeout_seconds": 15.0,
        }
        _apply_optional_params(opts_kwargs, ctx)
        opts = ImageDownloadOptions(**opts_kwargs)

        discovered_count = 0
        downloaded_count = 0
        corrupt_count = 0
        engine_used = ""
        output_files: list[str] = []

        try:
            base_assets = extract_images([target_url], options=opts, log_cb=logs.append)[:1]
            if not base_assets:
                raise RuntimeError(f"extract_images returned 0 assets for {target_url}")

            first_asset = base_assets[0]
            duplicate_asset = replace(first_asset, asset_id=uuid.uuid4().hex[:12])
            batch_assets = [first_asset, duplicate_asset]
            discovered_count = len(batch_assets)
            engine_used = first_asset.engine or "direct"

            dl = ImageDownloader(opts, on_log=logs.append, rate_limit_retries=0)
            results = dl.download_all_sync(batch_assets, options=opts)
            completed = [r for r in results if r.status == "completed" and r.output_path]
            skipped_dupes = [
                r for r in results if r.status == "skipped" and r.skipped_reason == "duplicate_sha256"
            ]

            batch = verify_image_directory(case_dir, expected_format="jpeg", min_bytes=100)
            corrupt_count = batch.corrupt_count
            downloaded_count = batch.valid_count
            output_files = [str(s.path) for s in batch.valid]

            if corrupt_count > 0:
                raise ValueError(f"Corrupt files found: {batch.corrupt}")

            if dedupe_sha256:
                if len(completed) != 1 or len(skipped_dupes) != 1 or downloaded_count != 1:
                    raise AssertionError(
                        f"Expected 1 saved and 1 duplicate_sha256 skip; got completed={len(completed)}, "
                        f"skipped_dupes={len(skipped_dupes)}, files_on_disk={downloaded_count}"
                    )
            else:
                if len(completed) != 2 or downloaded_count != 2:
                    raise AssertionError(
                        f"Expected 2 saved files with dedupe_sha256=False; got completed={len(completed)}, "
                        f"files_on_disk={downloaded_count}"
                    )

            return ImageQACaseResult(
                case_id=case_id,
                suite=self.name,
                tier="T1",
                status="PASS",
                elapsed_sec=round(time.monotonic() - started, 3),
                engine_used=engine_used,
                discovered_count=discovered_count,
                downloaded_count=downloaded_count,
                sample_format=batch.sample_format,
                sample_resolution=batch.sample_resolution,
                exif_present=batch.any_exif_present,
                corrupt_files=corrupt_count,
                details={
                    "output_files": output_files,
                    "url": target_url,
                    "dedupe_sha256": dedupe_sha256,
                    "completed_count": len(completed),
                    "skipped_duplicate_count": len(skipped_dupes),
                    "sha256_values": [r.sha256 for r in results if r.sha256],
                    "used_network": True,
                    "logs": logs[-20:],
                },
            )
        except Exception as exc:  # noqa: BLE001
            return make_image_fail_result(
                case_id,
                self.name,
                exc,
                tier="T1",
                elapsed_sec=round(time.monotonic() - started, 3),
                engine_used=engine_used,
                discovered_count=discovered_count,
                downloaded_count=downloaded_count,
                corrupt_files=corrupt_count,
                details={
                    "output_files": output_files,
                    "url": target_url,
                    "dedupe_sha256": dedupe_sha256,
                    "used_network": True,
                    "logs": logs[-20:],
                },
            )
