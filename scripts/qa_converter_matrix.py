"""Standalone CLI entrypoint and runner for the Exhaustive Universal Converter QA Harness."""

from __future__ import annotations

import argparse
import fnmatch
import os
import shutil
import sys
import threading
import time
from collections import defaultdict, deque
from collections.abc import Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path


def _bootstrap_paths() -> None:
    scripts_dir = Path(__file__).resolve().parent
    repo_root = scripts_dir.parent
    src_dir = repo_root / "src"
    for entry in (str(scripts_dir), str(src_dir)):
        if entry not in sys.path:
            sys.path.insert(0, entry)


_bootstrap_paths()

from qa_harness.converter_suites import (
    CATEGORY_SUITE_MAP,
    BaseConverterQASuite,
    ConverterQACase,
    ConverterQACaseResult,
    ConverterQAContext,
    discover_converter_suites,
    get_converter_suite,
    get_registered_converter_suites,
    make_converter_fail_result,
)
from qa_harness.converter_suites.bootstrapper import load_or_scan_manifest, run_bootstrap
from qa_harness.converter_suites.report_writer import (
    build_category_scorecard,
    format_converter_console_line,
    format_converter_totals_line,
    format_scorecard_table,
    write_converter_reports,
)
from qa_harness.core import ensure_src_on_path
from qa_harness.reporter import configure_console_colors

ensure_src_on_path()

from ggu_vdod.converter.models import FormatCategory


def _init_offscreen_qt() -> object | None:
    """Initialize QGuiApplication once on the main thread so worker threads can render SVG/PDF."""
    try:
        from PySide6.QtGui import QGuiApplication

        inst = QGuiApplication.instance()
        if inst is not None:
            return inst
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        return QGuiApplication([])
    except (ImportError, RuntimeError, OSError):
        return None


def _parse_suite_selection(raw_suite: str) -> list[BaseConverterQASuite]:
    registered = get_registered_converter_suites()
    clean = (raw_suite or "all").strip()
    if not clean or clean.lower() == "all":
        return [meta.suite_cls() for meta in registered]

    requested_names = [part.strip() for part in clean.split(",") if part.strip()]
    if not requested_names:
        return [meta.suite_cls() for meta in registered]

    selected: list[BaseConverterQASuite] = []
    seen: set[str] = set()
    for name in requested_names:
        suite = get_converter_suite(name)
        if suite.name in seen:
            continue
        seen.add(suite.name)
        selected.append(suite)
    return selected


def _cleanup_case_dir(result: ConverterQACaseResult, ctx: ConverterQAContext) -> None:
    if ctx.keep_files or result.status == "FAIL":
        return
    safe_id = "".join(ch if ch.isalnum() or ch in {"-", "_", "."} else "_" for ch in result.case_id)
    case_dir = ctx.out_dir / "cases" / safe_id
    if case_dir.is_dir():
        shutil.rmtree(case_dir, ignore_errors=True)


def _cleanup_empty_cases_root(ctx: ConverterQAContext) -> None:
    if ctx.keep_files:
        return
    cases_root = ctx.out_dir / "cases"
    if cases_root.is_dir():
        try:
            if not any(cases_root.iterdir()):
                cases_root.rmdir()
        except OSError:
            pass


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for ``qa_converter_matrix.py``."""
    parser = argparse.ArgumentParser(
        prog="qa_converter_matrix.py",
        description="Standalone report-only Exhaustive Universal Converter QA Harness.",
    )
    parser.add_argument(
        "--list-suites",
        action="store_true",
        help="List all discovered Converter QA suites and exit.",
    )
    parser.add_argument(
        "--bootstrap",
        action="store_true",
        help="Stage 1: synthesize missing fixtures and generate bootstrapped_manifest.json.",
    )
    parser.add_argument(
        "--seeds-dir",
        type=Path,
        default=Path("scripts/qa_fixtures/converter"),
        help="Directory containing canonical seed folders 01_Image .. 14_Code (default: scripts/qa_fixtures/converter).",
    )
    parser.add_argument(
        "--extra-corpus-dir",
        type=Path,
        default=None,
        help="Optional directory recursively scanned for extra test fixtures (e.g. p2r3/convert/test).",
    )
    parser.add_argument(
        "--suite",
        default="all",
        help="Comma-separated suites (all|image,vector,video,audio,doc,sheets,slides,archive,data,font,3d,db,text,code,registry).",
    )
    parser.add_argument(
        "--strategy",
        choices=("hub-and-spoke", "cartesian"),
        default="hub-and-spoke",
        help="Execution strategy: hub-and-spoke (Pass A+B+C) or cartesian (default: hub-and-spoke).",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=4,
        help="Concurrent conversion workers (default: 4).",
    )
    parser.add_argument(
        "--max-cases",
        type=int,
        default=2000,
        help="Safety cap on total cases in --strategy cartesian mode (default: 2000).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=45.0,
        help="Per-conversion timeout in seconds (default: 45.0).",
    )
    parser.add_argument(
        "--case",
        default=None,
        help="Optional glob pattern to filter case IDs (e.g. 'pass_a_image_*' or '*_to_pdf').",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path("scripts/qa_output/converter"),
        help="Output directory for bootstrapped fixtures, manifests, and reports (default: scripts/qa_output/converter).",
    )
    parser.add_argument(
        "--keep-files",
        action="store_true",
        help="Keep PASS output files after verification.",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="Disable ANSI colored console output.",
    )
    return parser


def _execute_case(suite: BaseConverterQASuite, case: ConverterQACase, ctx: ConverterQAContext) -> ConverterQACaseResult:
    started = time.monotonic()
    try:
        return case.fn(ctx)
    except Exception as exc:  # noqa: BLE001
        return make_converter_fail_result(
            case.case_id,
            suite.name,
            case.category,
            case.pass_kind,
            case.src_ext,
            case.dst_ext,
            exc,
            elapsed_sec=round(time.monotonic() - started, 3),
        )


def _round_robin_cartesian(
    planned: list[tuple[BaseConverterQASuite, ConverterQACase]],
    max_cases: int,
) -> list[tuple[BaseConverterQASuite, ConverterQACase]]:
    by_suite_runnable: dict[str, deque[tuple[BaseConverterQASuite, ConverterQACase]]] = defaultdict(deque)
    suite_order: list[str] = []
    rest: list[tuple[BaseConverterQASuite, ConverterQACase]] = []
    for s, c in planned:
        if c.has_fixture and c.has_route:
            if s.name not in by_suite_runnable:
                suite_order.append(s.name)
            by_suite_runnable[s.name].append((s, c))
        else:
            rest.append((s, c))

    selected: list[tuple[BaseConverterQASuite, ConverterQACase]] = []
    while len(selected) < max_cases and suite_order:
        next_order: list[str] = []
        for s_name in suite_order:
            q = by_suite_runnable[s_name]
            if q and len(selected) < max_cases:
                selected.append(q.popleft())
            if q:
                next_order.append(s_name)
        suite_order = next_order

    if len(selected) < max_cases:
        selected.extend(rest[: max_cases - len(selected)])
    return selected[:max_cases]


def run_converter_matrix(
    ctx: ConverterQAContext,
    suites: Sequence[BaseConverterQASuite],
    *,
    case_glob: str | None = None,
    use_color: bool = False,
) -> list[ConverterQACaseResult]:
    """Execute planned converter cases once with bounded workers, timeout guard, and live reporting."""
    ctx.out_dir.mkdir(parents=True, exist_ok=True)
    planned: list[tuple[BaseConverterQASuite, ConverterQACase]] = []
    for suite in suites:
        for case in suite.get_cases(ctx):
            if case_glob and not fnmatch.fnmatch(case.case_id, case_glob):
                continue
            planned.append((suite, case))

    if ctx.strategy == "cartesian" and len(planned) > ctx.max_cases:
        total_before = len(planned)
        planned = _round_robin_cartesian(planned, ctx.max_cases)
        print(
            f"[INFO] Cartesian matrix truncated from {total_before} to --max-cases={ctx.max_cases} cases.",
            flush=True,
        )

    if not planned:
        return []

    workers = max(1, int(ctx.workers))
    hard_limit = float(ctx.timeout) + 10.0
    print_lock = threading.Lock()
    state_lock = threading.Lock()
    case_started_at: dict[int, float] = {}
    indexed_results: dict[int, ConverterQACaseResult] = {}
    had_hung_worker = False

    def _run_tracked(idx: int, suite: BaseConverterQASuite, case: ConverterQACase) -> ConverterQACaseResult:
        with state_lock:
            case_started_at[idx] = time.monotonic()
        return _execute_case(suite, case, ctx)

    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="qa_conv")
    try:
        # Keep a bounded submission queue (at most `workers` in flight) so hung workers don't stall unrelated cases
        next_idx = 0
        pending: dict[Future[ConverterQACaseResult], tuple[int, BaseConverterQASuite, ConverterQACase]] = {}

        def _fill_pool() -> None:
            nonlocal next_idx
            while next_idx < len(planned) and len(pending) < workers:
                suite, case = planned[next_idx]
                fut = pool.submit(_run_tracked, next_idx, suite, case)
                pending[fut] = (next_idx, suite, case)
                next_idx += 1

        _fill_pool()
        while pending:
            done, _ = wait(pending.keys(), timeout=0.5, return_when=FIRST_COMPLETED)
            for fut in done:
                idx, suite, case = pending.pop(fut)
                try:
                    res = fut.result()
                except Exception as exc:  # noqa: BLE001
                    res = make_converter_fail_result(
                        case.case_id,
                        suite.name,
                        case.category,
                        case.pass_kind,
                        case.src_ext,
                        case.dst_ext,
                        exc,
                    )
                indexed_results[idx] = res
                with print_lock:
                    print(format_converter_console_line(res, use_color=use_color), flush=True)
                _cleanup_case_dir(res, ctx)

            now = time.monotonic()
            timed_out_futs: list[Future[ConverterQACaseResult]] = []
            with state_lock:
                for fut, (idx, _, _) in pending.items():
                    started_t = case_started_at.get(idx)
                    if started_t is not None and (now - started_t) > hard_limit:
                        timed_out_futs.append(fut)

            for fut in timed_out_futs:
                idx, suite, case = pending.pop(fut)
                had_hung_worker = True
                fut.cancel()
                res = make_converter_fail_result(
                    case.case_id,
                    suite.name,
                    case.category,
                    case.pass_kind,
                    case.src_ext,
                    case.dst_ext,
                    f"Worker exceeded hard timeout after {hard_limit:.1f}s",
                    elapsed_sec=round(hard_limit, 3),
                )
                indexed_results[idx] = res
                with print_lock:
                    print(format_converter_console_line(res, use_color=use_color), flush=True)
                _cleanup_case_dir(res, ctx)

            if timed_out_futs and workers == 1 and next_idx < len(planned):
                # Replace the hung single-worker pool so remaining cases can still run
                pool.shutdown(wait=False, cancel_futures=False)
                pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="qa_conv")

            _fill_pool()
    finally:
        pool.shutdown(wait=not had_hung_worker, cancel_futures=had_hung_worker)

    _cleanup_empty_cases_root(ctx)
    return [indexed_results[i] for i in range(len(planned))]


def _print_bootstrap_summary(info: dict[str, object]) -> None:
    payload = info["payload"]  # type: ignore[index]
    counts = payload["counts"]  # type: ignore[index]
    manifest_path = info["manifest_path"]  # type: ignore[index]
    entries = payload["entries"]  # type: ignore[index]

    print(f"Bootstrapped manifest: {manifest_path}", flush=True)
    print(
        f"Total extensions: {payload['total_extensions']} | "
        f"seed={counts['seed']} | extra_corpus={counts['extra_corpus']} | "
        f"bootstrapped={counts['bootstrapped']} | missing={counts['missing']}",
        flush=True,
    )
    print("\nPer-Category Fixture Summary:", flush=True)
    for cat in FormatCategory:
        _, folder = CATEGORY_SUITE_MAP[cat]
        cat_entries = [e for e in entries if e["category"] == cat.value]
        ready = sum(1 for e in cat_entries if e["fixture_source"] != "missing")
        missing = len(cat_entries) - ready
        print(f"  {cat.value:13s} ({folder:15s}): ready={ready:3d}/{len(cat_entries):3d} | missing={missing:2d}", flush=True)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``scripts/qa_converter_matrix.py``."""
    ensure_src_on_path()
    discover_converter_suites()

    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.workers < 1:
        parser.error("--workers must be >= 1")
    if args.max_cases < 1:
        parser.error("--max-cases must be >= 1")
    if args.timeout <= 0:
        parser.error("--timeout must be > 0")

    use_color = configure_console_colors(no_color=bool(args.no_color))

    if args.list_suites:
        suites_meta = get_registered_converter_suites()
        if not suites_meta:
            print("No Converter QA suites registered.")
            return 0
        print("Registered Converter QA suites:")
        for meta in suites_meta:
            print(f"  - {meta.name:10s} (order={meta.order:2d}): {meta.description}")
        return 0

    if args.bootstrap:
        info = run_bootstrap(
            seeds_dir=args.seeds_dir,
            extra_corpus_dir=args.extra_corpus_dir,
            out_dir=args.out_dir,
        )
        _print_bootstrap_summary(info)
        return 0

    try:
        selected_suites = _parse_suite_selection(args.suite)
    except KeyError as exc:
        parser.error(str(exc))

    _qt_app = _init_offscreen_qt()
    manifest = load_or_scan_manifest(
        seeds_dir=args.seeds_dir,
        extra_corpus_dir=args.extra_corpus_dir,
        out_dir=args.out_dir,
    )

    ctx = ConverterQAContext(
        seeds_dir=args.seeds_dir,
        extra_corpus_dir=args.extra_corpus_dir,
        out_dir=args.out_dir,
        strategy=args.strategy,
        workers=int(args.workers),
        timeout=float(args.timeout),
        max_cases=int(args.max_cases),
        keep_files=bool(args.keep_files),
        manifest=manifest,
    )

    results = run_converter_matrix(
        ctx,
        selected_suites,
        case_glob=args.case,
        use_color=use_color,
    )
    if not results:
        print("No Converter QA cases matched the selected --suite / --case filters.", flush=True)
        return 2

    latest_json, latest_md, archive_json = write_converter_reports(results, ctx)
    scorecard = build_category_scorecard(results, ctx)

    print(flush=True)
    print(format_scorecard_table(scorecard), flush=True)
    print(flush=True)
    print(format_converter_totals_line(results, use_color=use_color), flush=True)
    print(f"Reports: {latest_json} | {latest_md} | {archive_json}", flush=True)

    has_failures = any(r.status == "FAIL" for r in results)
    return 1 if has_failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
