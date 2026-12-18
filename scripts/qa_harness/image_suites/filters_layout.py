"""Resolution filters, folder structure layouts, and parallel stream concurrency QA suite."""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..core import ensure_src_on_path
from ..probes import verify_image_directory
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
    ImageAsset,
    ImageDownloader,
    ImageDownloadOptions,
    extract_images,
    sanitize_filename,
)
from ggu_vdod.image_downloader.models import extract_domain


@dataclass(frozen=True)
class _MinResSpec:
    case_id: str
    min_resolution: str
    threshold_px: int


_MIN_RES_SPECS: tuple[_MinResSpec, ...] = (
    _MinResSpec("filters_min_res_all", "any", 0),
    _MinResSpec("filters_min_res_800", "800", 800),
    _MinResSpec("filters_min_res_1920", "1920", 1920),
    _MinResSpec("filters_min_res_3840", "3840", 3840),
)


def _apply_optional_params(kwargs: dict[str, Any], ctx: ImageQAContext) -> dict[str, Any]:
    for key in ("cookies_file", "cookies_browser", "user_agent"):
        val = ctx.param(key)
        if val is not None and val.strip():
            kwargs[key] = val.strip()
    return kwargs


def _collect_mixed_resolution_assets(
    ctx: ImageQAContext,
    opts: ImageDownloadOptions,
    logs: list[str],
) -> list[ImageAsset]:
    """Gather mixed-res assets from T1 Direct (2400x1413), T1 8K (8134x5562), and NASA HTML."""
    urls = [
        u
        for u in (
            ctx.url("t1_flickr_direct"),
            ctx.url("t1_wikimedia_8k"),
            ctx.url("t2_nasa_html"),
        )
        if u
    ]
    if not urls:
        return []

    collected: list[ImageAsset] = []
    seen_urls: set[str] = set()
    for idx, src_url in enumerate(urls):
        per_url_cap = 1 if idx < 2 else max(2, ctx.max_items)
        per_opts = ImageDownloadOptions(
            output_dir=opts.output_dir,
            engine=opts.engine,
            save_as=opts.save_as,
            min_resolution=opts.min_resolution,
            folder_structure=opts.folder_structure,
            parallel_streams=opts.parallel_streams,
            strip_exif=opts.strip_exif,
            dedupe_sha256=opts.dedupe_sha256,
            cookies_file=opts.cookies_file,
            cookies_browser=opts.cookies_browser,
            user_agent=opts.user_agent,
            max_assets_per_url=per_url_cap,
            timeout_seconds=opts.timeout_seconds,
        )
        found = extract_images([src_url], options=per_opts, log_cb=logs.append)
        # Keep the primary full-res image from single-file sources and up to cap from NASA HTML
        for asset in found[:per_url_cap]:
            if asset.url not in seen_urls:
                seen_urls.add(asset.url)
                collected.append(asset)
    return collected


@register_image_suite(
    "filters",
    "Min resolution filters (All/800/1920/3840), folder layouts (flat/gallery/domain), and parallel streams (1/4/8).",
    order=40,
)
class FiltersLayoutImageSuite(BaseImageQASuite):
    """Verify ImageDownloader resolution thresholds, folder layouts, and concurrent streams."""

    def get_cases(self, ctx: ImageQAContext) -> list[ImageQACase]:
        cases: list[ImageQACase] = [
            ImageQACase(
                case_id=spec.case_id,
                fn=lambda run_ctx, _spec=spec: self._run_min_res(run_ctx, _spec),
                tier="T1+T2",
                description=f"Min resolution filter {spec.min_resolution} on mixed-resolution set",
                is_network=True,
                host_key="mixed",
            )
            for spec in _MIN_RES_SPECS
        ]

        cases.extend(
            [
                ImageQACase(
                    case_id="filters_folder_flat",
                    fn=lambda run_ctx: self._run_folder_layout(run_ctx, "filters_folder_flat", "flat"),
                    tier="T1",
                    description="Folder layout: Flat (Single folder)",
                    is_network=True,
                    host_key=extract_domain(ctx.url("t1_flickr_direct", "") or "") or "live.staticflickr.com",
                ),
                ImageQACase(
                    case_id="filters_folder_gallery",
                    fn=lambda run_ctx: self._run_folder_layout(run_ctx, "filters_folder_gallery", "gallery"),
                    tier="T2",
                    description="Folder layout: By Gallery / Title",
                    is_network=True,
                    host_key=extract_domain(ctx.url("t2_artstation", "") or "") or "artstation.com",
                ),
                ImageQACase(
                    case_id="filters_folder_domain",
                    fn=lambda run_ctx: self._run_folder_layout(run_ctx, "filters_folder_domain", "domain"),
                    tier="T1",
                    description="Folder layout: By Source Domain",
                    is_network=True,
                    host_key=extract_domain(ctx.url("t1_flickr_direct", "") or "") or "live.staticflickr.com",
                ),
            ]
        )

        for streams in (1, 4, 8):
            cid = f"filters_parallel_{streams}"
            cases.append(
                ImageQACase(
                    case_id=cid,
                    fn=lambda run_ctx, _cid=cid, _n=streams: self._run_parallel_streams(run_ctx, _cid, _n),
                    tier="T2",
                    description=f"Parallel Streams = {streams} on a 5-item batch",
                    is_network=True,
                    host_key=extract_domain(ctx.url("t2_artstation", "") or "") or "artstation.com",
                )
            )
        return cases

    def _run_min_res(self, ctx: ImageQAContext, spec: _MinResSpec) -> ImageQACaseResult:
        started = time.monotonic()
        case_dir = ctx.case_dir(spec.case_id)
        logs: list[str] = []
        opts_kwargs: dict[str, Any] = {
            "output_dir": case_dir,
            "engine": "auto",
            "save_as": "original",
            "min_resolution": spec.min_resolution,
            "folder_structure": "flat",
            "parallel_streams": 4,
            "strip_exif": False,
            "dedupe_sha256": True,
            "max_assets_per_url": max(3, ctx.max_items),
            "timeout_seconds": 20.0,
        }
        _apply_optional_params(opts_kwargs, ctx)
        opts = ImageDownloadOptions(**opts_kwargs)

        discovered_count = 0
        downloaded_count = 0
        corrupt_count = 0
        engine_used = ""
        output_files: list[str] = []

        try:
            assets = _collect_mixed_resolution_assets(ctx, opts, logs)
            if not assets:
                return make_image_skip_result(
                    spec.case_id,
                    self.name,
                    "No mixed-resolution URLs configured",
                    tier="T1+T2",
                )

            discovered_count = len(assets)
            engine_used = ",".join(sorted({a.engine for a in assets if a.engine})) or "auto"
            dl = ImageDownloader(opts, on_log=logs.append, rate_limit_retries=0)
            results = dl.download_all_sync(assets, options=opts)
            completed = [r for r in results if r.status == "completed" and r.output_path]
            output_files = [r.output_path for r in completed]

            batch = verify_image_directory(
                case_dir,
                min_bytes=100,
                allow_svg=(spec.threshold_px == 0),
            )
            corrupt_count = batch.corrupt_count
            downloaded_count = batch.valid_count

            if corrupt_count > 0:
                raise ValueError(f"Corrupt files detected: {batch.corrupt}")
            if downloaded_count == 0:
                raise RuntimeError(
                    f"0 images saved for min_resolution={spec.min_resolution}; "
                    f"statuses={[r.status + ':' + (r.skipped_reason or r.error) for r in results]}"
                )

            saved_dimensions: list[dict[str, Any]] = []
            violations: list[str] = []
            for item in batch.valid:
                saved_dimensions.append(
                    {
                        "file": item.path.name,
                        "format": item.pillow_format,
                        "width": item.width,
                        "height": item.height,
                        "max_dim": max(item.width, item.height),
                    }
                )
                if spec.threshold_px > 0:
                    if item.width <= 0 or item.height <= 0:
                        violations.append(f"{item.path.name} has unknown dimensions {item.resolution}")
                    elif max(item.width, item.height) < spec.threshold_px:
                        violations.append(
                            f"{item.path.name} ({item.resolution}) has max_dim={max(item.width, item.height)} < {spec.threshold_px}"
                        )

            if violations:
                raise ValueError(f"Min-resolution filter violation: {'; '.join(violations)}")

            return ImageQACaseResult(
                case_id=spec.case_id,
                suite=self.name,
                tier="T1+T2",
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
                    "min_resolution": spec.min_resolution,
                    "threshold_px": spec.threshold_px,
                    "saved_dimensions": saved_dimensions,
                    "skipped_below_threshold": sum(
                        1 for r in results if r.status == "skipped" and r.skipped_reason == "below_min_resolution"
                    ),
                    "used_network": True,
                    "logs": logs[-20:],
                },
            )
        except Exception as exc:  # noqa: BLE001
            return make_image_fail_result(
                spec.case_id,
                self.name,
                exc,
                tier="T1+T2",
                elapsed_sec=round(time.monotonic() - started, 3),
                engine_used=engine_used,
                discovered_count=discovered_count,
                downloaded_count=downloaded_count,
                corrupt_files=corrupt_count,
                details={
                    "output_files": output_files,
                    "min_resolution": spec.min_resolution,
                    "used_network": True,
                    "logs": logs[-20:],
                },
            )

    def _run_folder_layout(
        self,
        ctx: ImageQAContext,
        case_id: str,
        folder_structure: str,
    ) -> ImageQACaseResult:
        url_key = "t2_artstation" if folder_structure == "gallery" else "t1_flickr_direct"
        tier = "T2" if folder_structure == "gallery" else "T1"
        target_url = ctx.url(url_key) or ctx.url("t1_flickr_direct")
        if not target_url:
            return make_image_skip_result(case_id, self.name, f"No {url_key} URL configured", tier=tier)

        started = time.monotonic()
        case_dir = ctx.case_dir(case_id)
        logs: list[str] = []
        opts_kwargs: dict[str, Any] = {
            "output_dir": case_dir,
            "engine": "auto",
            "save_as": "original",
            "min_resolution": "any",
            "folder_structure": folder_structure,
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
        corrupt_count = 0
        engine_used = ""
        output_files: list[str] = []

        try:
            assets = extract_images([target_url], options=opts, log_cb=logs.append)[:1]
            discovered_count = len(assets)
            if not assets:
                raise RuntimeError(f"extract_images returned 0 assets for {target_url}")

            asset = assets[0]
            engine_used = asset.engine or "auto"
            dl = ImageDownloader(opts, on_log=logs.append, rate_limit_retries=0)
            results = dl.download_all_sync([asset], options=opts)
            if len(results) != 1 or results[0].status != "completed" or not results[0].output_path:
                err = results[0].error if results else "no job result"
                raise RuntimeError(f"Download failed for folder_structure={folder_structure}: {err}")

            saved_path = Path(results[0].output_path).resolve()
            output_files = [str(saved_path)]
            batch = verify_image_directory(case_dir, min_bytes=100)
            corrupt_count = batch.corrupt_count
            downloaded_count = batch.valid_count
            if corrupt_count > 0 or batch.valid_count != 1:
                raise ValueError(f"Invalid image output in {case_dir}: {batch.corrupt}")

            resolved_case_dir = case_dir.resolve()
            if folder_structure == "flat":
                if saved_path.parent != resolved_case_dir:
                    raise AssertionError(
                        f"Expected flat layout parent {resolved_case_dir}, got {saved_path.parent}"
                    )
                expected_dir = resolved_case_dir
            elif folder_structure == "gallery":
                expected_sub = sanitize_filename(asset.gallery_name or asset.domain or "gallery", fallback="gallery")
                expected_dir = (resolved_case_dir / expected_sub).resolve()
                if saved_path.parent != expected_dir:
                    raise AssertionError(
                        f"Expected gallery layout dir {expected_dir}, got {saved_path.parent}"
                    )
            else:
                expected_sub = sanitize_filename(asset.domain or extract_domain(asset.url) or "unknown", fallback="unknown")
                expected_dir = (resolved_case_dir / expected_sub).resolve()
                if saved_path.parent != expected_dir:
                    raise AssertionError(
                        f"Expected domain layout dir {expected_dir}, got {saved_path.parent}"
                    )

            return ImageQACaseResult(
                case_id=case_id,
                suite=self.name,
                tier=tier,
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
                    "folder_structure": folder_structure,
                    "expected_dir": str(expected_dir),
                    "actual_parent": str(saved_path.parent),
                    "relative_path": str(saved_path.relative_to(resolved_case_dir)),
                    "used_network": True,
                    "logs": logs[-20:],
                },
            )
        except Exception as exc:  # noqa: BLE001
            return make_image_fail_result(
                case_id,
                self.name,
                exc,
                tier=tier,
                elapsed_sec=round(time.monotonic() - started, 3),
                engine_used=engine_used,
                discovered_count=discovered_count,
                downloaded_count=downloaded_count,
                corrupt_files=corrupt_count,
                details={
                    "output_files": output_files,
                    "folder_structure": folder_structure,
                    "used_network": True,
                    "logs": logs[-20:],
                },
            )

    def _run_parallel_streams(
        self,
        ctx: ImageQAContext,
        case_id: str,
        parallel_streams: int,
    ) -> ImageQACaseResult:
        target_url = ctx.url("t2_artstation") or "https://www.artstation.com/artwork/WBd4dv"
        if not target_url:
            return make_image_skip_result(case_id, self.name, "No t2_artstation URL configured", tier="T2")

        started = time.monotonic()
        case_dir = ctx.case_dir(case_id)
        logs: list[str] = []
        batch_target = min(5, max(1, ctx.max_items))
        opts_kwargs: dict[str, Any] = {
            "output_dir": case_dir,
            "engine": "auto",
            "save_as": "original",
            "min_resolution": "any",
            "folder_structure": "flat",
            "parallel_streams": parallel_streams,
            "strip_exif": False,
            "dedupe_sha256": False,
            "max_assets_per_url": batch_target,
            "timeout_seconds": 25.0,
        }
        _apply_optional_params(opts_kwargs, ctx)
        opts = ImageDownloadOptions(**opts_kwargs)

        discovered_count = 0
        downloaded_count = 0
        corrupt_count = 0
        engine_used = ""
        output_files: list[str] = []

        try:
            assets = extract_images([target_url], options=opts, log_cb=logs.append)[:batch_target]
            if len(assets) < batch_target:
                fallback_url = ctx.url("t2_nasa_html") or ctx.url("t2_artstation")
                if fallback_url and fallback_url != target_url:
                    extra = extract_images([fallback_url], options=opts, log_cb=logs.append)
                    seen = {a.url for a in assets}
                    for item in extra:
                        if item.url not in seen:
                            seen.add(item.url)
                            assets.append(item)
                        if len(assets) >= batch_target:
                            break

            discovered_count = len(assets)
            if discovered_count < batch_target:
                raise RuntimeError(
                    f"Expected at least {batch_target} assets for parallel={parallel_streams} batch, got {discovered_count}"
                )

            engine_used = ",".join(sorted({a.engine for a in assets if a.engine})) or "auto"
            dl = ImageDownloader(opts, on_log=logs.append, rate_limit_retries=0)
            results = dl.download_all_sync(assets, options=opts)
            failures = [r for r in results if r.status != "completed" or not r.output_path]
            output_files = [r.output_path for r in results if r.output_path]
            if failures:
                raise RuntimeError(
                    f"{len(failures)}/{len(results)} items failed under parallel_streams={parallel_streams}: "
                    f"{[f.error or f.status for f in failures]}"
                )

            leftover_parts = [p.name for p in case_dir.rglob("*.part")]
            if leftover_parts:
                raise RuntimeError(f"Leftover .part files after parallel run: {leftover_parts}")

            batch = verify_image_directory(case_dir, min_bytes=100, allow_svg=False)
            corrupt_count = batch.corrupt_count
            downloaded_count = batch.valid_count
            if corrupt_count > 0:
                raise ValueError(f"Corrupt files in parallel={parallel_streams} run: {batch.corrupt}")
            if downloaded_count != len(assets):
                raise ValueError(
                    f"Expected {len(assets)} valid files on disk, found {downloaded_count}"
                )

            return ImageQACaseResult(
                case_id=case_id,
                suite=self.name,
                tier="T2",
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
                    "parallel_streams": parallel_streams,
                    "batch_size": len(assets),
                    "used_network": True,
                    "logs": logs[-20:],
                },
            )
        except Exception as exc:  # noqa: BLE001
            return make_image_fail_result(
                case_id,
                self.name,
                exc,
                tier="T2",
                elapsed_sec=round(time.monotonic() - started, 3),
                engine_used=engine_used,
                discovered_count=discovered_count,
                downloaded_count=downloaded_count,
                corrupt_files=corrupt_count,
                details={
                    "output_files": output_files,
                    "parallel_streams": parallel_streams,
                    "used_network": True,
                    "logs": logs[-20:],
                },
            )
