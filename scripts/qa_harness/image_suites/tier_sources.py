"""Image QA suite: 5-tier live URL ladder (Tier 1 direct through Tier 5 paywall/anti-bot)."""

from __future__ import annotations

import threading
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
from ggu_vdod.image_downloader.extractors import ImageExtractionError

from ..core import ensure_src_on_path
from ..probes import EngineLogCapture, verify_image_directory
from . import (
    BaseImageQASuite,
    ImageQACase,
    ImageQACaseResult,
    ImageQAContext,
    make_image_blocked_result,
    make_image_fail_result,
    make_image_skip_result,
    register_image_suite,
)

ensure_src_on_path()

SUITE_NAME = "sources"
_T5_HANG_LIMIT_SEC = 30.0
_T5_TIMER_CANCEL_SEC = 28.0


@dataclass(frozen=True)
class _SourceCaseSpec:
    case_id: str
    url_key: str
    tier: str
    description: str
    expected_format: str | None = None
    min_longest_edge: int = 0
    min_count: int = 1
    cache_artifact_key: str = ""
    expect_blocked_allowed: bool = False
    timeout_seconds: float = 20.0


_SOURCE_SPECS: tuple[_SourceCaseSpec, ...] = (
    _SourceCaseSpec(
        case_id="sources_t1_flickr_direct",
        url_key="t1_flickr_direct",
        tier="T1",
        description="Tier 1 direct Flickr JPEG (1024x603) & cache shared artifact",
        expected_format="jpeg",
        min_longest_edge=1024,
        cache_artifact_key="t1_direct_jpg",
    ),
    _SourceCaseSpec(
        case_id="sources_t1_wikimedia_file",
        url_key="t1_wikimedia_file",
        tier="T1",
        description="Tier 1 Wikimedia File page -> full-res image (not tiny UI thumb)",
        min_longest_edge=800,
    ),
    _SourceCaseSpec(
        case_id="sources_t1_wikimedia_8k",
        url_key="t1_wikimedia_8k",
        tier="T1",
        description="Tier 1 Wikimedia 8K Unsplash photo -> high-res discovery",
        min_longest_edge=1920,
    ),
    _SourceCaseSpec(
        case_id="sources_t2_artstation",
        url_key="t2_artstation",
        tier="T2",
        description="Tier 2 ArtStation artwork -> multiple renders capped to max_items",
        min_count=2,
    ),
    _SourceCaseSpec(
        case_id="sources_t2_nasa_html",
        url_key="t2_nasa_html",
        tier="T2",
        description="Tier 2 NASA GSFC HTML page -> valid images without corrupt files",
    ),
    _SourceCaseSpec(
        case_id="sources_t2_reddit",
        url_key="t2_reddit",
        tier="T2",
        description="Tier 2 Reddit post -> valid full-res image",
        min_longest_edge=800,
    ),
    _SourceCaseSpec(
        case_id="sources_t2_flickr_stream",
        url_key="t2_flickr_stream",
        tier="T2",
        description="Tier 2 Flickr photostream -> gallery extractor up to max_items",
    ),
    _SourceCaseSpec(
        case_id="sources_t3_unsplash",
        url_key="t3_unsplash",
        tier="T3",
        description="Tier 3 Unsplash photo -> high-res extraction & CDN un-resizer check",
    ),
    _SourceCaseSpec(
        case_id="sources_t3_behance",
        url_key="t3_behance",
        tier="T3",
        description="Tier 3 Behance gallery -> discovery count & valid images or clean diagnostic",
    ),
    _SourceCaseSpec(
        case_id="sources_t4_pixiv",
        url_key="t4_pixiv",
        tier="T4",
        description="Tier 4 Pixiv artwork -> Referer/anti-hotlink check (fail on 403/HTML-as-JPG)",
    ),
    _SourceCaseSpec(
        case_id="sources_t5_patreon",
        url_key="t5_patreon",
        tier="T5",
        description="Tier 5 Patreon locked post -> <=30s hang guard, no crash or corrupt bytes",
        expect_blocked_allowed=True,
        timeout_seconds=10.0,
    ),
    _SourceCaseSpec(
        case_id="sources_t5_getty",
        url_key="t5_getty",
        tier="T5",
        description="Tier 5 Getty Images -> <=30s hang guard, no crash or corrupt bytes",
        expect_blocked_allowed=True,
        timeout_seconds=10.0,
    ),
)


def _host_from_url(url: str | None) -> str:
    if not url:
        return ""
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _build_options(ctx: ImageQAContext, case_dir: Any, spec: _SourceCaseSpec) -> ImageDownloadOptions:
    return ImageDownloadOptions(
        output_dir=case_dir,
        engine="auto",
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
        timeout_seconds=spec.timeout_seconds,
        max_assets_per_url=ctx.max_items,
    )


def _summarize_engines(assets: list[ImageAsset], results: list[ImageJobResult]) -> str:
    engines = [r.engine for r in results if r.engine] or [a.engine for a in assets if a.engine]
    unique: list[str] = []
    for eng in engines:
        if eng not in unique:
            unique.append(eng)
    return ",".join(unique) if unique else "auto"


def _is_expected_block_error(text: str) -> bool:
    low = str(text or "").lower()
    markers = (
        "401",
        "403",
        "429",
        "unauthorized",
        "forbidden",
        "cloudflare",
        "paywall",
        "patreon",
        "login",
        "sign in",
        "bot",
        "captcha",
        "access denied",
    )
    return any(m in low for m in markers)


def _run_source_case(ctx: ImageQAContext, spec: _SourceCaseSpec) -> ImageQACaseResult:
    target_url = ctx.url(spec.url_key)
    if not target_url:
        return make_image_skip_result(
            spec.case_id,
            SUITE_NAME,
            f"Missing URL manifest entry for {spec.url_key!r}",
            tier=spec.tier,
        )

    started = time.monotonic()
    case_dir = ctx.case_dir(spec.case_id)
    opts = _build_options(ctx, case_dir, spec)
    cancel_event = threading.Event()
    timed_out_flag = [False]
    timer: threading.Timer | None = None

    if spec.expect_blocked_allowed:
        def _on_timeout() -> None:
            timed_out_flag[0] = True
            cancel_event.set()

        timer = threading.Timer(_T5_TIMER_CANCEL_SEC, _on_timeout)
        timer.daemon = True
        timer.start()

    details: dict[str, Any] = {
        "url_key": spec.url_key,
        "url": target_url,
        "max_items": ctx.max_items,
        "used_network": True,
    }

    assets: list[ImageAsset] = []
    results: list[ImageJobResult] = []
    extraction_err: Exception | None = None

    with EngineLogCapture() as log_cap:
        try:
            assets = extract_images(
                [target_url],
                options=opts,
                cancel_event=cancel_event,
                log_cb=log_cap.log_callback,
            )
            selected = assets[: ctx.max_items]
            if selected:
                downloader = ImageDownloader(
                    opts,
                    on_log=log_cap.log_callback,
                    cancel_event=cancel_event,
                    rate_limit_retries=0,
                )
                results = downloader.download_all_sync(selected, options=opts)
        except Exception as exc:  # noqa: BLE001
            extraction_err = exc
        finally:
            if timer is not None:
                timer.cancel()

    elapsed = time.monotonic() - started
    discovered_count = len(assets)
    engine_used = _summarize_engines(assets, results)
    details["log_tail"] = log_cap.lines[-12:]
    details["discovered_urls"] = [a.url for a in assets[: ctx.max_items]]
    details["upgraded_urls"] = [
        {"original": a.original_url, "resolved": a.url}
        for a in assets[: ctx.max_items]
        if a.original_url and a.url != a.original_url
    ]

    if spec.expect_blocked_allowed and (timed_out_flag[0] or elapsed > _T5_HANG_LIMIT_SEC):
        return make_image_fail_result(
            spec.case_id,
            SUITE_NAME,
            f"Tier 5 hang guard exceeded ({elapsed:.2f}s > {_T5_HANG_LIMIT_SEC:.0f}s)",
            tier=spec.tier,
            elapsed_sec=elapsed,
            engine_used=engine_used,
            discovered_count=discovered_count,
            details=details,
        )

    batch = verify_image_directory(
        case_dir,
        expected_format=spec.expected_format,
        min_bytes=100,
        allow_svg=False,
    )
    details["output_files"] = [str(p) for p in batch.files]
    details["corrupt_details"] = batch.corrupt
    details["valid_resolutions"] = [v.resolution for v in batch.valid]

    if batch.corrupt_count > 0:
        first_err = next(iter(batch.corrupt.values()))
        return make_image_fail_result(
            spec.case_id,
            SUITE_NAME,
            f"Corrupt or disguised non-image file(s) saved ({batch.corrupt_count}): {first_err}",
            tier=spec.tier,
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

    if extraction_err is not None:
        if spec.expect_blocked_allowed and isinstance(extraction_err, ImageExtractionError):
            return make_image_blocked_result(
                spec.case_id,
                SUITE_NAME,
                f"Structured extraction block: {extraction_err}",
                tier=spec.tier,
                elapsed_sec=elapsed,
                engine_used=engine_used,
                discovered_count=discovered_count,
                details=details,
            )
        return make_image_fail_result(
            spec.case_id,
            SUITE_NAME,
            extraction_err,
            tier=spec.tier,
            elapsed_sec=elapsed,
            engine_used=engine_used,
            discovered_count=discovered_count,
            details=details,
        )

    if batch.valid_count == 0:
        failed_msgs = [r.error for r in results if r.status == "failed" and r.error]
        reason = "; ".join(failed_msgs[:3]) if failed_msgs else (
            f"0 assets discovered from {target_url}"
            if discovered_count == 0
            else f"0 valid images downloaded ({discovered_count} discovered)"
        )
        if spec.expect_blocked_allowed and (
            discovered_count == 0 or any(_is_expected_block_error(m) for m in failed_msgs)
        ):
            return make_image_blocked_result(
                spec.case_id,
                SUITE_NAME,
                reason,
                tier=spec.tier,
                elapsed_sec=elapsed,
                engine_used=engine_used,
                discovered_count=discovered_count,
                details=details,
            )
        return make_image_fail_result(
            spec.case_id,
            SUITE_NAME,
            reason,
            tier=spec.tier,
            elapsed_sec=elapsed,
            engine_used=engine_used,
            discovered_count=discovered_count,
            details=details,
        )

    expected_min = min(spec.min_count, ctx.max_items)
    if batch.valid_count < expected_min:
        return make_image_fail_result(
            spec.case_id,
            SUITE_NAME,
            f"Expected at least {expected_min} valid image(s), got {batch.valid_count}",
            tier=spec.tier,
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
    longest_edge = max(best_valid.width, best_valid.height)
    details["best_width"] = best_valid.width
    details["best_height"] = best_valid.height
    details["is_4k_plus"] = best_valid.width >= 3840

    if spec.min_longest_edge > 0 and longest_edge < spec.min_longest_edge:
        return make_image_fail_result(
            spec.case_id,
            SUITE_NAME,
            (
                f"Expected high-res image >= {spec.min_longest_edge}px; "
                f"got {best_valid.resolution}"
            ),
            tier=spec.tier,
            elapsed_sec=elapsed,
            engine_used=engine_used,
            discovered_count=discovered_count,
            downloaded_count=batch.valid_count,
            sample_format=batch.sample_format,
            sample_resolution=batch.sample_resolution,
            exif_present=batch.any_exif_present,
            details=details,
        )

    if spec.cache_artifact_key:
        cached = ctx.set_shared_artifact(spec.cache_artifact_key, best_valid.path)
        details["cached_shared_artifact"] = str(cached)

    return ImageQACaseResult(
        case_id=spec.case_id,
        suite=SUITE_NAME,
        tier=spec.tier,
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
    "5-tier image source URL ladder (T1 direct through T5 paywall/anti-bot)",
    order=10,
)
class TierSourcesImageSuite(BaseImageQASuite):
    """Verify image discovery and download across all 5 source difficulty tiers."""

    def get_cases(self, ctx: ImageQAContext) -> list[ImageQACase]:
        cases: list[ImageQACase] = []
        for spec in _SOURCE_SPECS:
            def _make_fn(s: _SourceCaseSpec = spec):
                return lambda c: _run_source_case(c, s)

            cases.append(
                ImageQACase(
                    case_id=spec.case_id,
                    fn=_make_fn(),
                    tier=spec.tier,
                    description=spec.description,
                    is_network=True,
                    host_key=_host_from_url(ctx.url(spec.url_key)),
                )
            )
        return cases
