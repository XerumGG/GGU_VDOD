"""Colored console formatting, Per-Category Scorecard, Failure Clusters, and JSON/MD writers for Converter QA."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..core import ensure_src_on_path, get_repo_root
from ..reporter import (
    _BOLD,
    _CYAN,
    _DIM,
    _GREEN,
    _RED,
    _YELLOW,
    _colorize,
    _join_pipe,
    _single_line_reason,
)
from . import ConverterQACaseResult, ConverterQAContext

ensure_src_on_path()

from ggu_vdod.converter.models import FormatCategory
from ggu_vdod.converter.registry import get_default_registry

_TEMP_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s'\"]+|/tmp/[^\s'\"]+")
_CASE_TOKEN_RE = re.compile(r"\b(?:out|sample)_[A-Za-z0-9_.-]+\b")


def _converter_badge(status: str, *, use_color: bool) -> str:
    color = {
        "PASS": _GREEN,
        "FAIL": _RED,
        "SKIP_MISSING_TOOL": _YELLOW,
        "NO_FIXTURE": _CYAN,
        "SKIP_UNSUPPORTED": _DIM,
    }.get(status, "")
    style = f"{_BOLD}{color}" if color and color != _DIM else color
    return _colorize(f"[{status}]", style, use_color=use_color)


def format_converter_console_line(result: ConverterQACaseResult, *, use_color: bool = False) -> str:
    """Format one live single-line console output for a Converter QA case."""
    elapsed = f"{result.elapsed_sec:.2f}s"
    badge = _converter_badge(result.status, use_color=use_color)
    pair = f"{result.src_ext}->{result.dst_ext}"

    if result.status == "PASS":
        size_part = f"{result.size_bytes}B" if result.size_bytes < 1024 else f"{result.size_bytes / 1024.0:.1f}KB"
        parts = [f"{badge} {result.case_id} ({elapsed})", pair]
        if result.summary:
            parts.append(result.summary)
        elif size_part:
            parts.append(size_part)
        if result.route_label:
            parts.append(result.route_label)
        return _join_pipe(parts, use_color=use_color)

    if result.status == "SKIP_MISSING_TOOL":
        tool_str = f"missing={result.missing_tool}" if result.missing_tool else _single_line_reason(result.error)
        return _join_pipe([f"{badge} {result.case_id} ({elapsed})", pair, tool_str], use_color=use_color)

    if result.status == "NO_FIXTURE":
        return _join_pipe(
            [f"{badge} {result.case_id} ({elapsed})", pair, f"no fixture for .{result.src_ext}"],
            use_color=use_color,
        )

    if result.status == "SKIP_UNSUPPORTED":
        reason = _single_line_reason(result.error or "unsupported")
        return _join_pipe([f"{badge} {result.case_id} ({elapsed})", pair, reason], use_color=use_color)

    reason = _single_line_reason(result.error or "failed")
    parts = [f"{badge} {result.case_id} ({elapsed})", pair]
    if result.route_label:
        parts.append(result.route_label)
    parts.append(reason)
    return _join_pipe(parts, use_color=use_color)


def summarize_converter_results(results: Sequence[ConverterQACaseResult]) -> dict[str, Any]:
    """Compute aggregate status counts and elapsed runtime."""
    counts = {
        "total": len(results),
        "passed": sum(1 for r in results if r.status == "PASS"),
        "failed": sum(1 for r in results if r.status == "FAIL"),
        "skip_missing_tool": sum(1 for r in results if r.status == "SKIP_MISSING_TOOL"),
        "no_fixture": sum(1 for r in results if r.status == "NO_FIXTURE"),
        "skip_unsupported": sum(1 for r in results if r.status == "SKIP_UNSUPPORTED"),
        "total_elapsed_sec": round(sum(float(r.elapsed_sec or 0.0) for r in results), 3),
    }
    return counts


def build_category_scorecard(
    results: Sequence[ConverterQACaseResult],
    ctx: ConverterQAContext,
) -> list[dict[str, Any]]:
    """Build per-category scorecard rows across all 14 FormatCategory enums (+ Registry if run)."""
    reg = get_default_registry()
    by_cat: dict[str, list[ConverterQACaseResult]] = defaultdict(list)
    registry_results: list[ConverterQACaseResult] = []
    for r in results:
        if r.suite == "registry" or r.pass_kind == "audit":
            registry_results.append(r)
        else:
            by_cat[r.category].append(r)

    rows: list[dict[str, Any]] = []
    for cat in FormatCategory:
        exts = [f.ext for f in reg.by_category(cat)]
        fixtures_ready = sum(1 for ext in exts if ctx.fixture_entry(ext) is not None)
        cat_results = by_cat.get(cat.value, [])
        rows.append(
            {
                "category": cat.value,
                "total_exts": len(exts),
                "fixtures_ready": fixtures_ready,
                "passed": sum(1 for r in cat_results if r.status == "PASS"),
                "failed": sum(1 for r in cat_results if r.status == "FAIL"),
                "missing_tool": sum(1 for r in cat_results if r.status == "SKIP_MISSING_TOOL"),
                "no_fixture": sum(1 for r in cat_results if r.status == "NO_FIXTURE"),
                "unsupported": sum(1 for r in cat_results if r.status == "SKIP_UNSUPPORTED"),
            }
        )

    if registry_results:
        rows.append(
            {
                "category": "Registry",
                "total_exts": len(reg),
                "fixtures_ready": sum(1 for ext in reg.all_extensions() if ctx.fixture_entry(ext) is not None),
                "passed": sum(1 for r in registry_results if r.status == "PASS"),
                "failed": sum(1 for r in registry_results if r.status == "FAIL"),
                "missing_tool": sum(1 for r in registry_results if r.status == "SKIP_MISSING_TOOL"),
                "no_fixture": sum(1 for r in registry_results if r.status == "NO_FIXTURE"),
                "unsupported": sum(1 for r in registry_results if r.status == "SKIP_UNSUPPORTED"),
            }
        )
    return rows


def _normalize_error_signature(error_text: str) -> str:
    lines = [ln.strip() for ln in str(error_text or "").splitlines() if ln.strip()]
    tail = lines[-1] if lines else "Unknown failure"
    norm = _TEMP_PATH_RE.sub("<PATH>", tail)
    norm = _CASE_TOKEN_RE.sub("<FILE>", norm)
    return norm[:200]


def build_failure_clusters(results: Sequence[ConverterQACaseResult]) -> list[dict[str, Any]]:
    """Group FAIL results by identical normalized error message and backend engines."""
    groups: dict[tuple[str, str], list[ConverterQACaseResult]] = defaultdict(list)
    for r in results:
        if r.status != "FAIL":
            continue
        backend = " -> ".join(r.engines) if r.engines else (r.verifier or "unknown")
        sig = _normalize_error_signature(r.error)
        groups[(backend, sig)].append(r)

    clusters: list[dict[str, Any]] = []
    for (backend, sig), items in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0][0], kv[0][1])):
        clusters.append(
            {
                "count": len(items),
                "backend": backend,
                "error_signature": sig,
                "categories": sorted({it.category for it in items}),
                "sample_cases": [f"{it.case_id} ({it.src_ext}->{it.dst_ext})" for it in items[:10]],
                "raw_error_sample": items[0].error,
            }
        )
    return clusters


def format_converter_totals_line(results: Sequence[ConverterQACaseResult], *, use_color: bool = False) -> str:
    """Format the colored final converter QA totals line."""
    s = summarize_converter_results(results)
    parts = [
        _colorize(f"Passed: {s['passed']} / {s['total']}", f"{_BOLD}{_GREEN}", use_color=use_color),
        _colorize(f"Failed: {s['failed']}", f"{_BOLD}{_RED}" if s["failed"] else _DIM, use_color=use_color),
        _colorize(
            f"Missing Tool: {s['skip_missing_tool']}",
            f"{_BOLD}{_YELLOW}" if s["skip_missing_tool"] else _DIM,
            use_color=use_color,
        ),
        _colorize(
            f"No Fixture: {s['no_fixture']}",
            f"{_BOLD}{_CYAN}" if s["no_fixture"] else _DIM,
            use_color=use_color,
        ),
        _colorize(f"Unsupported: {s['skip_unsupported']}", _DIM, use_color=use_color),
    ]
    return _join_pipe(parts, use_color=use_color)


def format_scorecard_table(scorecard: Sequence[dict[str, Any]]) -> str:
    """Render an ASCII Per-Category Scorecard table for console output."""
    headers = ("Category", "Total Exts", "Fixtures Ready", "Passed", "Failed", "Missing Tool", "No Fixture", "Unsupported")
    str_rows = [
        (
            str(r["category"]),
            str(r["total_exts"]),
            str(r["fixtures_ready"]),
            str(r["passed"]),
            str(r["failed"]),
            str(r["missing_tool"]),
            str(r["no_fixture"]),
            str(r["unsupported"]),
        )
        for r in scorecard
    ]
    widths = [max(len(headers[i]), *(len(row[i]) for row in str_rows)) for i in range(len(headers))]
    sep = " | "
    fmt_row = lambda cols: sep.join(
        cols[i].ljust(widths[i]) if i == 0 else cols[i].rjust(widths[i]) for i in range(len(cols))
    )
    divider = "-+-".join("-" * w for w in widths)
    out = [fmt_row(headers), divider]
    out.extend(fmt_row(row) for row in str_rows)
    return "\n".join(out)


def _render_converter_markdown(
    results: Sequence[ConverterQACaseResult],
    ctx: ConverterQAContext,
    scorecard: Sequence[dict[str, Any]],
    clusters: Sequence[dict[str, Any]],
    *,
    now_local: datetime,
) -> str:
    summary = summarize_converter_results(results)
    lines: list[str] = [
        "# GGU_VDOD Exhaustive Universal Converter QA Report",
        "",
        f"- **Generated (UTC):** {now_local.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}",
        f"- **Strategy:** `{ctx.strategy}` | **Workers:** `{ctx.workers}` | **Timeout:** `{ctx.timeout}s`",
        f"- **Seeds Dir:** `{ctx.seeds_dir}` | **Extra Corpus Dir:** `{ctx.extra_corpus_dir or 'none'}`",
        f"- **Totals:** `{format_converter_totals_line(results, use_color=False)}`",
        f"- **Total Elapsed:** {summary['total_elapsed_sec']:.2f}s",
        "",
        "## Per-Category Scorecard",
        "",
        "| Category | Total Exts | Fixtures Ready | Passed | Failed | Missing Tool | No Fixture | Unsupported |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in scorecard:
        lines.append(
            f"| `{row['category']}` | {row['total_exts']} | {row['fixtures_ready']} | "
            f"{row['passed']} | {row['failed']} | {row['missing_tool']} | "
            f"{row['no_fixture']} | {row['unsupported']} |"
        )

    lines.extend(["", "## Top Failure Clusters", ""])
    if not clusters:
        lines.append("No failures recorded.")
    else:
        for idx, cl in enumerate(clusters, start=1):
            lines.extend(
                [
                    f"### {idx}. [{cl['count']}x] `{cl['backend']}` — `{cl['error_signature']}`",
                    "",
                    f"- **Categories:** {', '.join(cl['categories'])}",
                    f"- **Sample Cases:** {', '.join(f'`{c}`' for c in cl['sample_cases'])}",
                    "",
                    "```text",
                    cl["raw_error_sample"],
                    "```",
                    "",
                ]
            )

    missing_tools: dict[str, int] = defaultdict(int)
    for r in results:
        if r.status == "SKIP_MISSING_TOOL":
            missing_tools[r.missing_tool or "unknown"] += 1
    if missing_tools:
        lines.extend(["", "## Missing Optional Tools Summary", "", "| Missing Tool / Module | Skipped Cases |", "| --- | ---: |"])
        for tool, cnt in sorted(missing_tools.items(), key=lambda kv: (-kv[1], kv[0])):
            lines.append(f"| `{tool}` | {cnt} |")

    lines.extend(
        [
            "",
            "## Case Results",
            "",
            "| Suite | Category | Pass | Case | Route | Status | Elapsed | Size (B) | Verifier | Notes |",
            "| --- | --- | --- | --- | --- | --- | ---: | ---: | --- | --- |",
        ]
    )
    for r in results:
        note = ""
        if r.status == "PASS":
            note = r.summary
        elif r.status == "SKIP_MISSING_TOOL":
            note = f"missing={r.missing_tool}" if r.missing_tool else _single_line_reason(r.error, max_len=90)
        else:
            note = _single_line_reason(r.error, max_len=90)
        note = note.replace("|", "\\|")
        route_str = (r.route_label or "-").replace("|", "\\|")
        lines.append(
            f"| `{r.suite}` | `{r.category}` | `{r.pass_kind}` | `{r.case_id}` | `{route_str}` | "
            f"**{r.status}** | {r.elapsed_sec:.2f}s | {r.size_bytes} | `{r.verifier or '-'}` | {note} |"
        )

    return "\n".join(lines).rstrip() + "\n"


def write_converter_reports(
    results: Sequence[ConverterQACaseResult],
    ctx: ConverterQAContext,
    *,
    now: datetime | None = None,
) -> tuple[Path, Path, Path]:
    """Write ``qa_converter_report.json``, ``qa_converter_report.md``, and timestamped archive JSON."""
    out_dir = Path(ctx.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    current = now or datetime.now()
    stamp = current.strftime("%Y%m%d_%H%M%S")

    scorecard = build_category_scorecard(results, ctx)
    clusters = build_failure_clusters(results)
    payload = {
        "generated_at": current.astimezone(timezone.utc).isoformat(),
        "timestamp": stamp,
        "summary": summarize_converter_results(results),
        "scorecard": scorecard,
        "failure_clusters": clusters,
        "context": {
            "seeds_dir": str(ctx.seeds_dir),
            "extra_corpus_dir": str(ctx.extra_corpus_dir) if ctx.extra_corpus_dir else None,
            "out_dir": str(out_dir),
            "strategy": ctx.strategy,
            "workers": ctx.workers,
            "timeout": ctx.timeout,
            "max_cases": ctx.max_cases,
            "keep_files": ctx.keep_files,
            "extra": dict(ctx.extra),
        },
        "results": [asdict(r) for r in results],
    }

    json_text = json.dumps(payload, indent=2, default=str) + "\n"
    md_text = _render_converter_markdown(results, ctx, scorecard, clusters, now_local=current)

    latest_json = out_dir / "qa_converter_report.json"
    latest_md = out_dir / "qa_converter_report.md"
    archive_json = out_dir / f"qa_converter_report_{stamp}.json"

    latest_json.write_text(json_text, encoding="utf-8")
    latest_md.write_text(md_text, encoding="utf-8")
    archive_json.write_text(json_text, encoding="utf-8")

    # Also mirror to scripts/qa_converter_report.md when using the default converter output dir
    default_out = (get_repo_root() / "scripts" / "qa_output" / "converter").resolve()
    if out_dir.resolve() == default_out:
        root_md = get_repo_root() / "scripts" / "qa_converter_report.md"
        root_md.write_text(md_text, encoding="utf-8")

    return latest_json, latest_md, archive_json


__all__ = [
    "build_category_scorecard",
    "build_failure_clusters",
    "format_converter_console_line",
    "format_converter_totals_line",
    "format_scorecard_table",
    "summarize_converter_results",
    "write_converter_reports",
]
