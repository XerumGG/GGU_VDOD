"""Console live-status, Windows-safe ANSI colors, and JSON/Markdown report generation."""

from __future__ import annotations

import ctypes
import json
import os
import sys
from collections.abc import Sequence
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .core import QACaseResult, QAContext

_RESET = "\033[0m"
_BOLD = "\033[1m"
_DIM = "\033[2m"
_GREEN = "\033[32m"
_RED = "\033[31m"
_YELLOW = "\033[33m"
_CYAN = "\033[36m"

_ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
_STD_OUTPUT_HANDLE = -11


def _enable_windows_vt_mode() -> bool:
    if sys.platform != "win32":
        return True
    try:
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.GetStdHandle(_STD_OUTPUT_HANDLE)
        if handle in (0, -1):
            return False
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        if mode.value & _ENABLE_VIRTUAL_TERMINAL_PROCESSING:
            return True
        return bool(kernel32.SetConsoleMode(handle, mode.value | _ENABLE_VIRTUAL_TERMINAL_PROCESSING))
    except (AttributeError, OSError, ValueError):
        return False


def configure_console_colors(*, no_color: bool = False) -> bool:
    """Enable Windows VT mode when appropriate and return whether ANSI colors should be used."""
    if no_color or bool(os.environ.get("NO_COLOR")):
        return False
    if os.environ.get("FORCE_COLOR"):
        _enable_windows_vt_mode()
        return True
    if not sys.stdout.isatty():
        return False
    if sys.platform == "win32":
        return _enable_windows_vt_mode()
    return True


def _colorize(text: str, code: str, *, use_color: bool) -> str:
    if not use_color or not code:
        return text
    return f"{code}{text}{_RESET}"


def _status_badge(status: str, *, use_color: bool) -> str:
    color = {
        "PASS": _GREEN,
        "FAIL": _RED,
        "SKIP": _YELLOW,
        "EXPECTED_BLOCKED": _CYAN,
    }.get(status, "")
    return _colorize(f"[{status}]", f"{_BOLD}{color}" if color else "", use_color=use_color)


def _join_pipe(parts: Sequence[str], *, use_color: bool) -> str:
    sep = f" {_colorize('|', _DIM, use_color=use_color)} "
    return sep.join(parts)


def _single_line_reason(text: str, *, max_len: int = 160) -> str:
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    if not lines:
        return "unknown reason"
    summary = lines[-1] if len(lines[-1]) <= max_len else lines[-1][: max_len - 3] + "..."
    return summary


# ---------------------------------------------------------------------------
# Video QA formatting and report writers (preserved compatibility)
# ---------------------------------------------------------------------------


def format_console_line(result: QACaseResult, *, use_color: bool = False) -> str:
    """Format the live single-line console summary for one ``QACaseResult``."""
    elapsed = f"{result.elapsed_sec:.1f}s"
    badge = _status_badge(result.status, use_color=use_color)
    if result.status == "PASS":
        codecs = "/".join(part for part in (result.vcodec, result.acodec) if part)
        media_parts = [part for part in (codecs, result.resolution) if part]
        media_str = " ".join(media_parts)
        segments = [f"{badge} {result.case_id} ({elapsed})"]
        if media_str:
            segments.append(media_str)
        elif result.file_size_mb is not None:
            segments.append(f"{result.file_size_mb:.2f} MB")
        segments.append(result.encode_path or "n/a")
        return _join_pipe(segments, use_color=use_color)

    if result.status == "SKIP":
        reason = _single_line_reason(
            result.error or str(result.details.get("skip_reason") or "skipped")
        )
        return _join_pipe([f"{badge} {result.case_id} ({elapsed})", reason], use_color=use_color)

    reason = _single_line_reason(result.error or "failed")
    return _join_pipe([f"{badge} {result.case_id} ({elapsed})", reason], use_color=use_color)


def summarize_results(results: Sequence[QACaseResult]) -> dict[str, Any]:
    """Compute aggregate counts and total elapsed time for *results*."""
    passed = sum(1 for r in results if r.status == "PASS")
    failed = sum(1 for r in results if r.status == "FAIL")
    skipped = sum(1 for r in results if r.status == "SKIP")
    total = len(results)
    total_elapsed = round(sum(float(r.elapsed_sec or 0.0) for r in results), 3)
    return {
        "total": total,
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "executed": passed + failed,
        "total_elapsed_sec": total_elapsed,
    }


def format_totals_line(results: Sequence[QACaseResult], *, use_color: bool = False) -> str:
    """Format the required final totals line: ``Passed: X / Y | Failed: Z | Skipped: S``."""
    summary = summarize_results(results)
    passed_part = _colorize(
        f"Passed: {summary['passed']} / {summary['total']}",
        f"{_BOLD}{_GREEN}",
        use_color=use_color,
    )
    failed_part = _colorize(
        f"Failed: {summary['failed']}",
        f"{_BOLD}{_RED}" if summary["failed"] else _DIM,
        use_color=use_color,
    )
    skipped_part = _colorize(
        f"Skipped: {summary['skipped']}",
        f"{_BOLD}{_YELLOW}" if summary["skipped"] else _DIM,
        use_color=use_color,
    )
    return _join_pipe([passed_part, failed_part, skipped_part], use_color=use_color)


def _serialize_json_payload(
    results: Sequence[QACaseResult],
    ctx: QAContext,
    *,
    now_local: datetime,
) -> dict[str, Any]:
    summary = summarize_results(results)
    return {
        "generated_at": now_local.astimezone(timezone.utc).isoformat(),
        "timestamp": now_local.strftime("%Y%m%d_%H%M%S"),
        "summary": summary,
        "context": {
            "url": ctx.url,
            "playlist_url": ctx.playlist_url,
            "out_dir": str(ctx.out_dir),
            "keep_files": ctx.keep_files,
            "cooldown": ctx.cooldown,
            "extra": dict(ctx.extra),
        },
        "results": [asdict(r) for r in results],
    }


def _render_markdown_report(
    results: Sequence[QACaseResult],
    ctx: QAContext,
    *,
    now_local: datetime,
) -> str:
    summary = summarize_results(results)
    lines: list[str] = [
        "# GGU_VDOD Live QA Matrix Report",
        "",
        f"- **Generated (UTC):** {now_local.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}",
        f"- **Totals:** `{format_totals_line(results)}`",
        f"- **Total Elapsed:** {summary['total_elapsed_sec']:.2f}s",
        f"- **URL:** `{ctx.url or 'none'}`",
        f"- **Playlist URL:** `{ctx.playlist_url or 'none'}`",
        f"- **Keep Files:** `{ctx.keep_files}` | **Cooldown:** `{ctx.cooldown}s`",
        "",
        "## Case Results",
        "",
        "| Suite | Case | Status | Elapsed | Size (MB) | Codecs | Resolution | Pix Fmt | Date | Encode Path | Notes |",
        "| --- | --- | --- | ---: | ---: | --- | --- | --- | --- | --- | --- |",
    ]

    for r in results:
        size_str = f"{r.file_size_mb:.2f}" if r.file_size_mb is not None else "-"
        codecs = "/".join(p for p in (r.vcodec, r.acodec) if p) or "-"
        res_str = r.resolution or "-"
        pix_str = r.pix_fmt or "-"
        date_str = r.metadata_date or "-"
        enc_str = r.encode_path or "n/a"
        note = ""
        if r.status != "PASS":
            note = _single_line_reason(r.error or str(r.details.get("skip_reason") or ""), max_len=100)
        note = note.replace("|", "\\|")
        lines.append(
            f"| `{r.suite}` | `{r.case_id}` | **{r.status}** | {r.elapsed_sec:.2f}s | {size_str} | "
            f"{codecs} | {res_str} | {pix_str} | {date_str} | `{enc_str}` | {note} |"
        )

    failures = [r for r in results if r.status == "FAIL"]
    if failures:
        lines.extend(["", "## Failures", ""])
        for fail in failures:
            lines.extend(
                [
                    f"### `{fail.suite}` / `{fail.case_id}`",
                    "",
                    "```text",
                    fail.error or "Unknown failure",
                    "```",
                    "",
                ]
            )

    return "\n".join(lines).rstrip() + "\n"


def write_reports(
    results: Sequence[QACaseResult],
    ctx: QAContext,
    *,
    now: datetime | None = None,
) -> tuple[Path, Path, Path]:
    """Write ``qa_live_report.json``, ``qa_live_report.md``, and timestamped archive JSON."""
    ctx.out_dir.mkdir(parents=True, exist_ok=True)
    current = now or datetime.now()
    stamp = current.strftime("%Y%m%d_%H%M%S")

    payload = _serialize_json_payload(results, ctx, now_local=current)
    json_text = json.dumps(payload, indent=2, default=str) + "\n"
    md_text = _render_markdown_report(results, ctx, now_local=current)

    latest_json = ctx.out_dir / "qa_live_report.json"
    latest_md = ctx.out_dir / "qa_live_report.md"
    archive_json = ctx.out_dir / f"qa_live_report_{stamp}.json"

    latest_json.write_text(json_text, encoding="utf-8")
    latest_md.write_text(md_text, encoding="utf-8")
    archive_json.write_text(json_text, encoding="utf-8")
    return latest_json, latest_md, archive_json


# ---------------------------------------------------------------------------
# Image QA formatting and report writers
# ---------------------------------------------------------------------------


def format_image_console_line(result: Any, *, use_color: bool = False) -> str:
    """Format the live console line for one ``ImageQACaseResult``."""
    elapsed = f"{float(result.elapsed_sec):.1f}s"
    badge = _status_badge(result.status, use_color=use_color)
    counts = f"discovered={result.discovered_count} saved={result.downloaded_count}"
    engine_str = f"engine={result.engine_used or 'auto'}"

    if result.status == "PASS":
        fmt_res = " ".join(
            part for part in (result.sample_format, result.sample_resolution) if part
        ) or "verified"
        return _join_pipe(
            [f"{badge} {result.case_id} ({elapsed})", counts, fmt_res, engine_str],
            use_color=use_color,
        )

    if result.status == "EXPECTED_BLOCKED":
        reason = _single_line_reason(result.error or "blocked by auth/paywall")
        return _join_pipe(
            [f"{badge} {result.case_id} ({elapsed})", counts, engine_str, reason],
            use_color=use_color,
        )

    if result.status == "SKIP":
        reason = _single_line_reason(
            result.error or str(getattr(result, "details", {}).get("skip_reason") or "skipped")
        )
        return _join_pipe([f"{badge} {result.case_id} ({elapsed})", reason], use_color=use_color)

    reason = _single_line_reason(result.error or "failed")
    corrupt_part = f"corrupt={result.corrupt_files}" if result.corrupt_files else ""
    parts = [f"{badge} {result.case_id} ({elapsed})", counts]
    if corrupt_part:
        parts.append(corrupt_part)
    parts.append(engine_str)
    parts.append(reason)
    return _join_pipe(parts, use_color=use_color)


def summarize_image_results(results: Sequence[Any]) -> dict[str, Any]:
    """Compute aggregate counts and total elapsed time for Image QA results."""
    passed = sum(1 for r in results if r.status == "PASS")
    blocked = sum(1 for r in results if r.status == "EXPECTED_BLOCKED")
    failed = sum(1 for r in results if r.status == "FAIL")
    skipped = sum(1 for r in results if r.status == "SKIP")
    total = len(results)
    total_elapsed = round(sum(float(r.elapsed_sec or 0.0) for r in results), 3)
    total_corrupt = sum(int(getattr(r, "corrupt_files", 0) or 0) for r in results)
    return {
        "total": total,
        "passed": passed,
        "expected_blocked": blocked,
        "failed": failed,
        "skipped": skipped,
        "executed": passed + blocked + failed,
        "corrupt_files": total_corrupt,
        "total_elapsed_sec": total_elapsed,
    }


def format_image_totals_line(results: Sequence[Any], *, use_color: bool = False) -> str:
    """Format the colored Image QA totals summary line."""
    summary = summarize_image_results(results)
    passed_part = _colorize(
        f"Passed: {summary['passed']} / {summary['total']}",
        f"{_BOLD}{_GREEN}",
        use_color=use_color,
    )
    blocked_part = _colorize(
        f"Expected Blocked: {summary['expected_blocked']}",
        f"{_BOLD}{_CYAN}" if summary["expected_blocked"] else _DIM,
        use_color=use_color,
    )
    failed_part = _colorize(
        f"Failed: {summary['failed']}",
        f"{_BOLD}{_RED}" if summary["failed"] else _DIM,
        use_color=use_color,
    )
    skipped_part = _colorize(
        f"Skipped: {summary['skipped']}",
        f"{_BOLD}{_YELLOW}" if summary["skipped"] else _DIM,
        use_color=use_color,
    )
    return _join_pipe(
        [passed_part, blocked_part, failed_part, skipped_part],
        use_color=use_color,
    )


def _image_row_dict(result: Any) -> dict[str, Any]:
    return {
        "case_id": result.case_id,
        "suite": result.suite,
        "tier": result.tier,
        "status": result.status,
        "elapsed_sec": result.elapsed_sec,
        "engine_used": result.engine_used,
        "discovered_count": result.discovered_count,
        "downloaded_count": result.downloaded_count,
        "sample_format": result.sample_format,
        "sample_resolution": result.sample_resolution,
        "exif_present": result.exif_present,
        "corrupt_files": result.corrupt_files,
        "error": result.error,
        "details": dict(getattr(result, "details", {}) or {}),
    }


def _render_image_markdown_report(
    results: Sequence[Any],
    ctx: Any,
    *,
    now_local: datetime,
) -> str:
    summary = summarize_image_results(results)
    lines: list[str] = [
        "# GGU_VDOD Images QA Matrix Report",
        "",
        f"- **Generated (UTC):** {now_local.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}",
        f"- **Totals:** `{format_image_totals_line(results)}`",
        f"- **Total Elapsed:** {summary['total_elapsed_sec']:.2f}s",
        f"- **Max Items:** `{ctx.max_items}` | **Keep Files:** `{ctx.keep_files}` | **Cooldown:** `{ctx.cooldown}s`",
        "",
        "## Case Results",
        "",
        "| Suite | Tier | Case | Status | Elapsed | Engine | Discovered | Saved | Format | Resolution | EXIF | Corrupt | Notes |",
        "| --- | --- | --- | --- | ---: | --- | ---: | ---: | --- | --- | --- | ---: | --- |",
    ]

    for r in results:
        exif_str = "-" if r.exif_present is None else ("yes" if r.exif_present else "no")
        note = ""
        if r.status != "PASS":
            note = _single_line_reason(
                r.error or str(getattr(r, "details", {}).get("skip_reason") or ""),
                max_len=100,
            )
        note = note.replace("|", "\\|")
        lines.append(
            f"| `{r.suite}` | `{r.tier or '-'}` | `{r.case_id}` | **{r.status}** | "
            f"{float(r.elapsed_sec):.2f}s | `{r.engine_used or '-'}` | {r.discovered_count} | "
            f"{r.downloaded_count} | {r.sample_format or '-'} | {r.sample_resolution or '-'} | "
            f"{exif_str} | {r.corrupt_files} | {note} |"
        )

    notable = [r for r in results if r.status in {"FAIL", "EXPECTED_BLOCKED"}]
    if notable:
        lines.extend(["", "## Failures & Blocked Diagnostics", ""])
        for item in notable:
            lines.extend(
                [
                    f"### `{item.suite}` / `{item.case_id}` ({item.status})",
                    "",
                    "```text",
                    item.error or "No diagnostic message recorded",
                    "```",
                    "",
                ]
            )

    return "\n".join(lines).rstrip() + "\n"


def write_image_reports(
    results: Sequence[Any],
    ctx: Any,
    *,
    now: datetime | None = None,
) -> tuple[Path, Path, Path]:
    """Write ``qa_images_report.json``, ``qa_images_report.md``, and timestamped archive JSON."""
    out_dir = Path(ctx.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    current = now or datetime.now()
    stamp = current.strftime("%Y%m%d_%H%M%S")

    payload = {
        "generated_at": current.astimezone(timezone.utc).isoformat(),
        "timestamp": stamp,
        "summary": summarize_image_results(results),
        "context": {
            "max_items": ctx.max_items,
            "cooldown": ctx.cooldown,
            "out_dir": str(out_dir),
            "keep_files": ctx.keep_files,
            "urls_manifest": dict(ctx.urls_manifest),
            "extra": dict(ctx.extra),
        },
        "results": [_image_row_dict(r) for r in results],
    }

    json_text = json.dumps(payload, indent=2, default=str) + "\n"
    md_text = _render_image_markdown_report(results, ctx, now_local=current)

    latest_json = out_dir / "qa_images_report.json"
    latest_md = out_dir / "qa_images_report.md"
    archive_json = out_dir / f"qa_images_report_{stamp}.json"

    latest_json.write_text(json_text, encoding="utf-8")
    latest_md.write_text(md_text, encoding="utf-8")
    archive_json.write_text(json_text, encoding="utf-8")
    return latest_json, latest_md, archive_json


__all__ = [
    "configure_console_colors",
    "format_console_line",
    "format_image_console_line",
    "format_image_totals_line",
    "format_totals_line",
    "summarize_image_results",
    "summarize_results",
    "write_image_reports",
    "write_reports",
]
