"""Standalone CLI entrypoint and runner for the GGU_VDOD Images QA matrix."""

from __future__ import annotations

import argparse
import fnmatch
import json
import sys
import time
from collections.abc import Sequence
from pathlib import Path


def _bootstrap_paths() -> None:
    scripts_dir = Path(__file__).resolve().parent
    repo_root = scripts_dir.parent
    src_dir = repo_root / "src"
    for entry in (str(scripts_dir), str(src_dir)):
        if entry not in sys.path:
            sys.path.insert(0, entry)


_bootstrap_paths()

from qa_harness.core import ensure_src_on_path
from qa_harness.image_suites import (
    DEFAULT_IMAGE_QA_URLS,
    BaseImageQASuite,
    ImageQACase,
    ImageQACaseResult,
    ImageQAContext,
    discover_image_suites,
    get_image_suite,
    get_registered_image_suites,
    make_image_fail_result,
)
from qa_harness.reporter import (
    configure_console_colors,
    format_image_console_line,
    format_image_totals_line,
    write_image_reports,
)


def _load_urls_manifest(urls_file: Path | None) -> dict[str, str]:
    manifest = dict(DEFAULT_IMAGE_QA_URLS)
    if urls_file is None:
        return manifest
    raw = json.loads(urls_file.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise TypeError(f"--urls-file {urls_file} must contain a JSON object mapping key -> url")
    for key, val in raw.items():
        if not isinstance(key, str) or not isinstance(val, str):
            raise TypeError(f"--urls-file entries must be string->string (bad key {key!r})")
        manifest[key.strip()] = val.strip()
    return manifest


def _parse_suite_selection(raw_suite: str) -> list[BaseImageQASuite]:
    registered = get_registered_image_suites()
    clean = (raw_suite or "all").strip()
    if not clean or clean.lower() == "all":
        return [meta.suite_cls() for meta in registered]

    requested_names = [part.strip() for part in clean.split(",") if part.strip()]
    if not requested_names:
        return [meta.suite_cls() for meta in registered]

    selected: list[BaseImageQASuite] = []
    seen: set[str] = set()
    for name in requested_names:
        if name in seen:
            continue
        seen.add(name)
        selected.append(get_image_suite(name))
    return selected


def _collect_case_output_paths(
    case_id: str,
    result: ImageQACaseResult,
    ctx: ImageQAContext,
) -> set[Path]:
    paths: set[Path] = set()

    single = result.details.get("output_path")
    if isinstance(single, (str, Path)) and str(single).strip():
        paths.add(Path(single).resolve())

    for key in ("output_files", "artifacts"):
        items = result.details.get(key)
        if isinstance(items, (list, tuple, set)):
            for item in items:
                if isinstance(item, (str, Path)) and str(item).strip():
                    paths.add(Path(item).resolve())

    safe_id = "".join(ch if ch.isalnum() or ch in {"-", "_", "."} else "_" for ch in case_id)
    case_dir = ctx.out_dir / "cases" / safe_id
    if case_dir.is_dir():
        for entry in case_dir.rglob("*"):
            if entry.is_file():
                paths.add(entry.resolve())
    return paths


def _safe_unlink(path: Path) -> None:
    try:
        if path.is_file():
            path.unlink()
    except OSError:
        pass


def _prune_empty_dirs(root: Path) -> None:
    if not root.is_dir():
        return
    for entry in sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if entry.is_dir():
            try:
                entry.rmdir()
            except OSError:
                pass
    try:
        root.rmdir()
    except OSError:
        pass


def _cleanup_case_outputs(
    case_id: str,
    result: ImageQACaseResult,
    ctx: ImageQAContext,
    failed_paths: set[Path],
) -> None:
    output_paths = _collect_case_output_paths(case_id, result, ctx)
    if result.status == "FAIL" or result.corrupt_files > 0:
        failed_paths.update(output_paths)
        return

    if ctx.keep_files or result.status == "SKIP":
        return

    protected = {Path(p).resolve() for p in ctx.shared_artifacts.values()} | failed_paths
    for path in output_paths:
        if path not in protected:
            _safe_unlink(path)

    safe_id = "".join(ch if ch.isalnum() or ch in {"-", "_", "."} else "_" for ch in case_id)
    _prune_empty_dirs(ctx.out_dir / "cases" / safe_id)


def _cleanup_end_of_run(ctx: ImageQAContext, failed_paths: set[Path]) -> None:
    if ctx.keep_files:
        return
    for path in ctx.shared_artifacts.values():
        resolved = Path(path).resolve()
        if resolved not in failed_paths:
            _safe_unlink(resolved)
    _prune_empty_dirs(ctx.out_dir / "cases")


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for ``qa_images_matrix.py``."""
    parser = argparse.ArgumentParser(
        prog="qa_images_matrix.py",
        description="Run standalone GGU_VDOD Images QA matrix suites against real image_downloader engines.",
    )
    parser.add_argument(
        "--list-suites",
        action="store_true",
        help="List all discovered Image QA suites and exit.",
    )
    parser.add_argument(
        "--suite",
        default="all",
        help="Comma-separated image suite names (sources,engines,formats,filters,privacy) or 'all'.",
    )
    parser.add_argument(
        "--case",
        default=None,
        help="Optional glob pattern to filter case IDs (e.g. 'sources_t1_*').",
    )
    parser.add_argument(
        "--max-items",
        type=int,
        default=5,
        help="Maximum items per URL/gallery scan (default: 5).",
    )
    parser.add_argument(
        "--cooldown",
        type=float,
        default=2.0,
        help="Seconds to sleep between consecutive live host requests (default: 2.0).",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path("scripts/qa_output/images"),
        help="Output directory for reports and temporary/kept artifacts (default: scripts/qa_output/images).",
    )
    parser.add_argument(
        "--keep-files",
        action="store_true",
        help="Keep PASS output files and shared artifacts after inspection.",
    )
    parser.add_argument(
        "--urls-file",
        type=Path,
        default=None,
        help="Optional JSON file overriding URL manifest entries.",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="Disable ANSI colored console output.",
    )
    return parser


def run_image_matrix(
    ctx: ImageQAContext,
    suites: Sequence[BaseImageQASuite],
    *,
    case_glob: str | None = None,
    use_color: bool = False,
) -> list[ImageQACaseResult]:
    """Execute selected Image QA suites/cases with cooldown pacing, printing, and cleanup."""
    ctx.out_dir.mkdir(parents=True, exist_ok=True)
    planned: list[tuple[BaseImageQASuite, ImageQACase]] = []
    for suite in suites:
        for case in suite.get_cases(ctx):
            if case_glob and not fnmatch.fnmatch(case.case_id, case_glob):
                continue
            planned.append((suite, case))

    if not planned:
        return []

    results: list[ImageQACaseResult] = []
    failed_paths: set[Path] = set()
    last_case_used_network = False

    try:
        for suite, case in planned:
            if case.is_network and last_case_used_network and ctx.cooldown > 0.0:
                time.sleep(ctx.cooldown)

            started = time.monotonic()
            try:
                result = case.fn(ctx)
            except Exception as exc:  # noqa: BLE001
                result = make_image_fail_result(
                    case.case_id,
                    suite.name,
                    exc,
                    tier=case.tier,
                    elapsed_sec=round(time.monotonic() - started, 3),
                )

            if result.elapsed_sec <= 0.0 and result.status != "SKIP":
                result.elapsed_sec = round(time.monotonic() - started, 3)

            results.append(result)
            print(format_image_console_line(result, use_color=use_color), flush=True)

            _cleanup_case_outputs(case.case_id, result, ctx, failed_paths)

            if result.status != "SKIP":
                last_case_used_network = bool(
                    result.details.get("used_network", case.is_network)
                )
    finally:
        _cleanup_end_of_run(ctx, failed_paths)

    return results


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``scripts/qa_images_matrix.py``."""
    ensure_src_on_path()
    discover_image_suites()

    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.max_items < 1:
        parser.error("--max-items must be >= 1")
    if args.cooldown < 0:
        parser.error("--cooldown must be >= 0")

    use_color = configure_console_colors(no_color=bool(args.no_color))

    if args.list_suites:
        suites_meta = get_registered_image_suites()
        if not suites_meta:
            print("No Image QA suites registered.")
            return 0
        print("Registered Image QA suites:")
        for meta in suites_meta:
            print(f"  - {meta.name} (order={meta.order}): {meta.description}")
        return 0

    try:
        urls_manifest = _load_urls_manifest(args.urls_file)
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        parser.error(str(exc))

    try:
        selected_suites = _parse_suite_selection(args.suite)
    except KeyError as exc:
        parser.error(str(exc))

    ctx = ImageQAContext(
        max_items=int(args.max_items),
        cooldown=float(args.cooldown),
        out_dir=args.out_dir,
        keep_files=bool(args.keep_files),
        urls_manifest=urls_manifest,
    )

    results = run_image_matrix(
        ctx,
        selected_suites,
        case_glob=args.case,
        use_color=use_color,
    )
    if not results:
        print("No Image QA cases matched the selected --suite / --case filters.", flush=True)
        return 2

    latest_json, latest_md, archive_json = write_image_reports(results, ctx)
    print(flush=True)
    print(format_image_totals_line(results, use_color=use_color), flush=True)
    print(f"Reports: {latest_json} | {latest_md} | {archive_json}", flush=True)

    has_failures = any(r.status == "FAIL" for r in results)
    return 1 if has_failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
