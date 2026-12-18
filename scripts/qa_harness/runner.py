"""CLI entrypoint and orchestration runner for the live QA matrix harness."""

from __future__ import annotations

import argparse
import fnmatch
import time
from collections.abc import Sequence
from pathlib import Path

from .core import (
    BaseQASuite,
    QACase,
    QACaseResult,
    QAContext,
    ensure_src_on_path,
    get_registered_suites,
    get_suite,
    make_fail_result,
)
from .reporter import (
    configure_console_colors,
    format_console_line,
    format_totals_line,
    write_reports,
)
from .suites import discover_suites


def _parse_params(raw_params: Sequence[str]) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for item in raw_params:
        if "=" not in item:
            raise ValueError(f"Invalid --param {item!r}: expected key=value")
        key, value = item.split("=", 1)
        clean_key = key.strip()
        if not clean_key:
            raise ValueError(f"Invalid --param {item!r}: key must be non-empty")
        parsed[clean_key] = value
    return parsed


def _parse_suite_selection(raw_suite: str) -> list[BaseQASuite]:
    registered = get_registered_suites()
    clean = (raw_suite or "all").strip()
    if not clean or clean.lower() == "all":
        return [meta.suite_cls() for meta in registered]

    requested_names = [part.strip() for part in clean.split(",") if part.strip()]
    if not requested_names:
        return [meta.suite_cls() for meta in registered]

    selected: list[BaseQASuite] = []
    seen: set[str] = set()
    for name in requested_names:
        if name in seen:
            continue
        seen.add(name)
        selected.append(get_suite(name))
    return selected


def _collect_case_output_paths(case_id: str, result: QACaseResult, ctx: QAContext) -> set[Path]:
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
    result: QACaseResult,
    ctx: QAContext,
    failed_paths: set[Path],
) -> None:
    output_paths = _collect_case_output_paths(case_id, result, ctx)
    if result.status == "FAIL":
        failed_paths.update(output_paths)
        return

    if ctx.keep_files or result.status != "PASS":
        return

    protected = {Path(p).resolve() for p in ctx.shared_artifacts.values()} | failed_paths
    for path in output_paths:
        if path not in protected:
            _safe_unlink(path)

    safe_id = "".join(ch if ch.isalnum() or ch in {"-", "_", "."} else "_" for ch in case_id)
    _prune_empty_dirs(ctx.out_dir / "cases" / safe_id)


def _cleanup_end_of_run(ctx: QAContext, failed_paths: set[Path]) -> None:
    if ctx.keep_files:
        return

    for path in ctx.shared_artifacts.values():
        resolved = Path(path).resolve()
        if resolved not in failed_paths:
            _safe_unlink(resolved)

    _prune_empty_dirs(ctx.out_dir / "cases")

    db_path = ctx.out_dir / "qa_archive.db"
    for candidate in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
        _safe_unlink(candidate)


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for ``qa_live_matrix.py``."""
    parser = argparse.ArgumentParser(
        prog="qa_live_matrix.py",
        description="Run live GGU_VDOD QA matrix suites against real Downloader & Converter engines.",
    )
    parser.add_argument(
        "--list-suites",
        action="store_true",
        help="List all discovered QA suites and exit.",
    )
    parser.add_argument(
        "--url",
        default=None,
        help="Target single media URL for video/resolutions/passthrough/audio/converter suites.",
    )
    parser.add_argument(
        "--playlist-url",
        default=None,
        help="Target 10+ item playlist URL for the pacing suite.",
    )
    parser.add_argument(
        "--suite",
        default="all",
        help="Comma-separated suite names to run, or 'all' (default: all).",
    )
    parser.add_argument(
        "--case",
        default=None,
        help="Optional glob pattern to filter case IDs (e.g. 'video_*' or '*mp4*').",
    )
    parser.add_argument(
        "--param",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Extra key=value parameter passed via ctx.extra (repeatable).",
    )
    parser.add_argument(
        "--cooldown",
        type=float,
        default=2.5,
        help="Seconds to sleep between consecutive live network cases (default: 2.5).",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path("scripts/qa_output"),
        help="Output directory for reports and temporary/kept artifacts (default: scripts/qa_output).",
    )
    parser.add_argument(
        "--keep-files",
        action="store_true",
        help="Keep PASS output files and shared artifacts after inspection.",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="Disable ANSI colored console output.",
    )
    return parser


def run_matrix(
    ctx: QAContext,
    suites: Sequence[BaseQASuite],
    *,
    case_glob: str | None = None,
    use_color: bool = False,
) -> list[QACaseResult]:
    """Execute selected suites/cases with cooldown pacing, live printing, and cleanup."""
    ctx.out_dir.mkdir(parents=True, exist_ok=True)
    planned: list[tuple[BaseQASuite, QACase]] = []
    for suite in suites:
        for case in suite.get_cases(ctx):
            if case_glob and not fnmatch.fnmatch(case.case_id, case_glob):
                continue
            planned.append((suite, case))

    if not planned:
        return []

    results: list[QACaseResult] = []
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
                result = make_fail_result(
                    case.case_id,
                    suite.name,
                    exc,
                    elapsed_sec=round(time.monotonic() - started, 3),
                )

            if result.elapsed_sec <= 0.0 and result.status != "SKIP":
                result.elapsed_sec = round(time.monotonic() - started, 3)

            results.append(result)
            print(format_console_line(result, use_color=use_color), flush=True)

            _cleanup_case_outputs(case.case_id, result, ctx, failed_paths)

            if result.status != "SKIP":
                last_case_used_network = bool(result.details.get("used_network", case.is_network))
    finally:
        _cleanup_end_of_run(ctx, failed_paths)

    return results


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``scripts/qa_live_matrix.py``."""
    ensure_src_on_path()
    discover_suites()

    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.cooldown < 0:
        parser.error("--cooldown must be >= 0")

    try:
        extra_params = _parse_params(args.param)
    except ValueError as exc:
        parser.error(str(exc))

    use_color = configure_console_colors(no_color=bool(args.no_color))

    if args.list_suites:
        suites_meta = get_registered_suites()
        if not suites_meta:
            print("No QA suites registered.")
            return 0
        print("Registered QA suites:")
        for meta in suites_meta:
            print(f"  - {meta.name} (order={meta.order}): {meta.description}")
        return 0

    try:
        selected_suites = _parse_suite_selection(args.suite)
    except KeyError as exc:
        parser.error(str(exc))

    ctx = QAContext(
        url=args.url,
        playlist_url=args.playlist_url,
        out_dir=args.out_dir,
        keep_files=bool(args.keep_files),
        cooldown=float(args.cooldown),
        extra=extra_params,
    )

    results = run_matrix(ctx, selected_suites, case_glob=args.case, use_color=use_color)
    if not results:
        print("No QA cases matched the selected --suite / --case filters.", flush=True)
        return 2

    latest_json, latest_md, archive_json = write_reports(results, ctx)
    print(flush=True)
    print(format_totals_line(results, use_color=use_color), flush=True)
    print(f"Reports: {latest_json} | {latest_md} | {archive_json}", flush=True)

    has_failures = any(r.status == "FAIL" for r in results)
    return 1 if has_failures else 0


__all__ = ["build_parser", "main", "run_matrix"]
