"""Image QA suite: explicit extraction engine checks (Auto, gallery-dl, smart-scrape, yt-dlp)."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from ggu_vdod.image_downloader import (
    ImageAsset,
    ImageDownloader,
    ImageDownloadOptions,
    ImageJobResult,
    extract_images,
)

from ..core import ensure_src_on_path
from ..probes import EngineLogCapture, verify_image_directory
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

SUITE_NAME = "engines"


@dataclass(frozen=True)
class _EngineCaseSpec:
    case_id: str
    url_key: str
    engine_opt: str
    expected_asset_engines: frozenset[str]
    description: str
    min_width: int = 0
    min_height: int = 0


_ENGINE_SPECS: tuple[_EngineCaseSpec, ...] = (
    _EngineCaseSpec(
        case_id="engines_auto_artstation",
        url_key="t2_artstation",
        engine_opt="auto",
        expected_asset_engines=frozenset({"artstation", "gallery-dl", "smart-scrape", "direct", "yt-dlp"}),
        description="Auto (Recommended) engine on ArtStation artwork URL",
    ),
    _EngineCaseSpec(
        case_id="engines_gallery_artstation",
        url_key="t2_artstation",
        engine_opt="gallery_dl",
        expected_asset_engines=frozenset({"gallery-dl"}),
        description="Gallery Extractor (gallery-dl) forced on ArtStation artwork URL",
    ),
    _EngineCaseSpec(
        case_id="engines_unresizer_unsplash",
        url_key="t3_unsplash",
        engine_opt="smart_scrape",
        expected_asset_engines=frozenset({"smart-scrape", "direct"}),
        description="Web & CDN Un-Resizer (smart_scrape) forced on Unsplash URL",
    ),
    _EngineCaseSpec(
        case_id="engines_cover_youtube",
        url_key="youtube_cover",
        engine_opt="yt_dlp",
        expected_asset_engines=frozenset({"yt-dlp"}),
        description="Cover & Thumbnails (yt_dlp) forced on YouTube URL (>= 1280x720)",
        min_width=1280,
        min_height=720,
    ),
)


def _host_from_url(url: str | None) -> str:
    if not url:
        return ""
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _summarize_engines(assets: list[ImageAsset], results: list[ImageJobResult]) -> list[str]:
    seen: list[str] = []
    for item in ([r.engine for r in results if r.engine] or [a.engine for a in assets if a.engine]):
        if item not in seen:
            seen.append(item)
    return seen


def _run_engine_case(ctx: ImageQAContext, spec: _EngineCaseSpec) -> ImageQACaseResult:
    target_url = ctx.url(spec.url_key)
    if not target_url:
        return make_image_skip_result(
            spec.case_id,
            SUITE_NAME,
            f"Missing URL manifest entry for {spec.url_key!r}",
            tier="Engine",
        )

    started = time.monotonic()
    case_dir = ctx.case_dir(spec.case_id)
    opts = ImageDownloadOptions(
        output_dir=case_dir,
        engine=spec.engine_opt,
        save_as="original",
        min_resolution="any",
        folder_structure="flat",
        parallel_streams=4,
        strip_exif=False,
        dedupe_sha256=True,
        probe_head=True,
        upgrade_cdn_urls=True,
        include_raw=True,
        cookies_file=ctx.param("cookies_file") or "",
        cookies_browser=ctx.param("cookies_browser") or "",
        timeout_seconds=20.0,
        max_assets_per_url=ctx.max_items,
    )
    details: dict[str, Any] = {
        "requested_engine": spec.engine_opt,
        "url_key": spec.url_key,
        "url": target_url,
        "used_network": True,
    }

    assets: list[ImageAsset] = []
    results: list[ImageJobResult] = []
    with EngineLogCapture() as log_cap:
        try:
            assets = extract_images(
                [target_url],
                options=opts,
                log_cb=log_cap.log_callback,
            )
            selected = assets[: ctx.max_items]
            if selected:
                downloader = ImageDownloader(
                    opts,
                    on_log=log_cap.log_callback,
                    rate_limit_retries=0,
                )
                results = downloader.download_all_sync(selected, options=opts)
        except Exception as exc:  # noqa: BLE001
            details["log_tail"] = log_cap.lines[-12:]
            return make_image_fail_result(
                spec.case_id,
                SUITE_NAME,
                exc,
                tier="Engine",
                elapsed_sec=time.monotonic() - started,
                engine_used=spec.engine_opt,
                details=details,
            )

    elapsed = time.monotonic() - started
    discovered_count = len(assets)
    observed_engines = _summarize_engines(assets, results)
    engine_used = ",".join(observed_engines) if observed_engines else spec.engine_opt
    details["log_tail"] = log_cap.lines[-12:]
    details["observed_engines"] = observed_engines
    details["upgraded_urls"] = [
        {"original": a.original_url, "resolved": a.url}
        for a in assets[: ctx.max_items]
        if a.original_url and a.url != a.original_url
    ]

    batch = verify_image_directory(case_dir, min_bytes=100, allow_svg=False)
    details["output_files"] = [str(p) for p in batch.files]
    details["corrupt_details"] = batch.corrupt
    details["valid_resolutions"] = [v.resolution for v in batch.valid]

    if batch.corrupt_count > 0:
        first_err = next(iter(batch.corrupt.values()))
        return make_image_fail_result(
            spec.case_id,
            SUITE_NAME,
            f"Corrupt non-image file(s) saved ({batch.corrupt_count}): {first_err}",
            tier="Engine",
            elapsed_sec=elapsed,
            engine_used=engine_used,
            discovered_count=discovered_count,
            downloaded_count=batch.valid_count + batch.corrupt_count,
            sample_format=batch.sample_format,
            sample_resolution=batch.sample_resolution,
            exif_present=batch.any_exif_present if batch.valid_count else None,
            corrupt_files=batch.corrupt_count,
            details=details,
        )

    if batch.valid_count == 0:
        failed_msgs = [r.error for r in results if r.status == "failed" and r.error]
        reason = "; ".join(failed_msgs[:3]) if failed_msgs else (
            f"Engine {spec.engine_opt!r} discovered 0 assets"
            if discovered_count == 0
            else f"Engine {spec.engine_opt!r} saved 0 valid images"
        )
        return make_image_fail_result(
            spec.case_id,
            SUITE_NAME,
            reason,
            tier="Engine",
            elapsed_sec=elapsed,
            engine_used=engine_used,
            discovered_count=discovered_count,
            details=details,
        )

    if not any(eng in spec.expected_asset_engines for eng in observed_engines):
        return make_image_fail_result(
            spec.case_id,
            SUITE_NAME,
            (
                f"Expected asset engine in {sorted(spec.expected_asset_engines)}, "
                f"got {observed_engines}"
            ),
            tier="Engine",
            elapsed_sec=elapsed,
            engine_used=engine_used,
            discovered_count=discovered_count,
            downloaded_count=batch.valid_count,
            sample_format=batch.sample_format,
            sample_resolution=batch.sample_resolution,
            exif_present=batch.any_exif_present,
            details=details,
        )

    best_valid = max(batch.valid, key=lambda v: (v.width * v.height, v.size_bytes))
    details["best_width"] = best_valid.width
    details["best_height"] = best_valid.height

    if (spec.min_width > 0 and best_valid.width < spec.min_width) or (
        spec.min_height > 0 and best_valid.height < spec.min_height
    ):
        return make_image_fail_result(
            spec.case_id,
            SUITE_NAME,
            (
                f"Expected resolution >= {spec.min_width}x{spec.min_height}; "
                f"got {best_valid.resolution}"
            ),
            tier="Engine",
            elapsed_sec=elapsed,
            engine_used=engine_used,
            discovered_count=discovered_count,
            downloaded_count=batch.valid_count,
            sample_format=batch.sample_format,
            sample_resolution=batch.sample_resolution,
            exif_present=batch.any_exif_present,
            details=details,
        )

    return ImageQACaseResult(
        case_id=spec.case_id,
        suite=SUITE_NAME,
        tier="Engine",
        status="PASS",
        elapsed_sec=round(elapsed, 3),
        engine_used=engine_used,
        discovered_count=discovered_count,
        downloaded_count=batch.valid_count,
        sample_format=batch.sample_format,
        sample_resolution=batch.sample_resolution,
        exif_present=batch.any_exif_present,
        corrupt_files=0,
        error="",
        details=details,
    )


@register_image_suite(
    SUITE_NAME,
    "All 4 extraction engines (Auto, gallery-dl, smart_scrape, yt_dlp)",
    order=20,
)
class ImageEnginesSuite(BaseImageQASuite):
    """Verify each of the 4 image extraction engines explicitly."""

    def get_cases(self, ctx: ImageQAContext) -> list[ImageQACase]:
        cases: list[ImageQACase] = []
        for spec in _ENGINE_SPECS:
            def _make_fn(s: _EngineCaseSpec = spec):
                return lambda c: _run_engine_case(c, s)

            cases.append(
                ImageQACase(
                    case_id=spec.case_id,
                    fn=_make_fn(),
                    tier="Engine",
                    description=spec.description,
                    is_network=True,
                    host_key=_host_from_url(ctx.url(spec.url_key)),
                )
            )
        return cases
