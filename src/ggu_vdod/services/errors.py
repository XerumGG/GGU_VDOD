"""Error classification, natural language translation, and batch recovery reporting for GGU_VDOD."""

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from ..auth.sanitizer import sanitize_log_text
from ..core.error_diagnostics import TechnicalDetails, diagnose_error


@dataclass
class ErrorDetails:
    """Structured error details with natural language explanations and actions."""

    code: str
    title: str
    simple_message: str
    recommendation: str
    severity: str  # 'CRITICAL', 'WARNING', 'INFO'
    sound_type: str  # 'MB_ICONHAND', 'MB_ICONSTOP', 'MB_ICONEXCLAMATION', 'MB_ICONASTERISK'
    raw_log: str
    action_type: str | None = None  # 'retry', 'change_dir', 'auth_setup', 'ffmpeg_browse', 'close_browser', 'change_quality', 'fallback_cpu_x264', 'update_tools', 'open_account'
    category: str = "internal"
    subcode: str = ""
    can_fallback_cpu_x264: bool = False
    technical: TechnicalDetails | None = None


def _localize_error_text(code: str, field: str, default: str) -> str:
    """Look up optional ``errors.<code>.<field>`` translation, falling back safely."""
    try:
        from .i18n import i18n

        key = f"errors.{code}.{field}"
        translated = i18n.translate(key, default=None)
        if translated != key:
            return translated
        if field == "simple_message":
            alt_key = f"errors.{code}.message"
            alt_translated = i18n.translate(alt_key, default=None)
            if alt_translated != alt_key:
                return alt_translated
    except Exception:
        pass
    return default


def _make_error(
    *,
    code: str,
    title: str,
    simple_message: str,
    recommendation: str,
    severity: str,
    sound_type: str,
    raw_log: str,
    action_type: str | None = None,
    category: str = "internal",
    subcode: str = "",
    can_fallback_cpu_x264: bool = False,
    technical: TechnicalDetails | None = None,
) -> ErrorDetails:
    return ErrorDetails(
        code=code,
        title=_localize_error_text(code, "title", title),
        simple_message=_localize_error_text(code, "simple_message", simple_message),
        recommendation=_localize_error_text(code, "recommendation", recommendation),
        severity=severity,
        sound_type=sound_type,
        raw_log=raw_log,
        action_type=action_type,
        category=category,
        subcode=subcode,
        can_fallback_cpu_x264=can_fallback_cpu_x264,
        technical=technical,
    )


def classify_error(
    error_input: Any,
    context: str | None = None,
    *,
    engine: str = "",
    exit_code: int | None = None,
    stderr: str = "",
    url: str = "",
    path: str = "",
) -> ErrorDetails:
    """Classify runtime exceptions or error strings into natural language ErrorDetails."""
    diag = diagnose_error(
        error_input,
        context=context,
        engine=engine,
        exit_code=exit_code,
        stderr=stderr,
        url=url,
        path=path,
    )
    return _make_error(
        code=diag.code,
        title=diag.title,
        simple_message=diag.root_cause,
        recommendation=diag.recovery_action,
        severity=diag.severity,
        sound_type=diag.sound_type,
        raw_log=diag.raw_log,
        action_type=diag.action_type,
        category=diag.category,
        subcode=diag.subcode,
        can_fallback_cpu_x264=diag.can_fallback_cpu_x264,
        technical=diag.technical,
    )


def _normalize_failure_item(entry: Any) -> dict[str, Any]:
    """Convert any failure record (tuple, dict, DownloadJob, or str) into a recovery dict."""
    if isinstance(entry, dict):
        url = str(entry.get("url") or "")
        if entry.get("code") and ("title" in entry) and ("message" in entry or "simple_message" in entry):
            raw_source = entry.get("raw_log")
            if raw_source is None:
                raw_source = entry.get("error") or entry.get("message") or entry.get("simple_message") or ""
            return {
                "url": url,
                "code": str(entry["code"]),
                "title": str(entry["title"]),
                "message": str(entry.get("message") or entry.get("simple_message") or ""),
                "recommendation": str(entry.get("recommendation") or ""),
                "action_type": entry.get("action_type"),
                "raw_log": sanitize_log_text(str(raw_source)),
            }
        err_val = entry.get("error") or entry.get("error_message") or entry.get("message") or ""
        details = classify_error(err_val, context=url)
        return {
            "url": url,
            "code": details.code,
            "title": details.title,
            "message": details.simple_message,
            "recommendation": details.recommendation,
            "action_type": details.action_type,
            "raw_log": details.raw_log,
        }

    if isinstance(entry, (tuple, list)):
        url = str(entry[0] or "") if len(entry) >= 1 else ""
        err_val = entry[1] if len(entry) >= 2 else ""
        details = classify_error(err_val, context=url)
    elif hasattr(entry, "url") and hasattr(entry, "error"):
        url = str(getattr(entry, "url", "") or "")
        err_details = getattr(entry, "error_details", None)
        if isinstance(err_details, ErrorDetails):
            details = err_details
        else:
            details = classify_error(getattr(entry, "error", "") or "", context=url)
    else:
        url = ""
        details = classify_error(entry)

    return {
        "url": url,
        "code": details.code,
        "title": details.title,
        "message": details.simple_message,
        "recommendation": details.recommendation,
        "action_type": details.action_type,
        "raw_log": details.raw_log,
    }


def build_batch_recovery_report(failures: Iterable[Any]) -> dict[str, Any]:
    """Aggregate queue failures into a structured recovery report grouped by error code."""
    items: list[dict[str, Any]] = [_normalize_failure_item(item) for item in (failures or ())]
    counts = Counter(item["code"] for item in items)
    by_code = dict(counts.most_common())
    total_failed = len(items)
    if total_failed == 0:
        summary = "No failed items."
    else:
        breakdown = ", ".join(f"{code} ({count})" for code, count in by_code.items())
        summary = f"{total_failed} item(s) failed: {breakdown}"
    return {
        "total_failed": total_failed,
        "by_code": by_code,
        "items": items,
        "summary": summary,
    }


def format_batch_recovery_text(report: dict[str, Any]) -> str:
    """Format a batch recovery report dict as sanitized, human-readable text."""
    total_failed = int(report.get("total_failed", 0) or 0)
    summary = str(report.get("summary") or f"{total_failed} item(s) failed.")
    by_code = report.get("by_code") or {}
    items = report.get("items") or []

    lines = [
        "=== GGU_VDOD Batch Recovery Report ===",
        f"Total Failed: {total_failed}",
        f"Summary: {summary}",
    ]
    if by_code:
        lines.append("Breakdown:")
        for code, count in by_code.items():
            lines.append(f"  - {code}: {count}")

    if items:
        lines.append("")
        lines.append("Failed Items:")
        for idx, item in enumerate(items, start=1):
            url_display = sanitize_log_text(str(item.get("url") or "(no URL)"))
            code = str(item.get("code") or "ERR_UNHANDLED_EXCEPTION")
            title = str(item.get("title") or "")
            message = str(item.get("message") or "")
            recommendation = str(item.get("recommendation") or "")
            action_type = item.get("action_type") or "none"
            lines.append(f"[{idx}] {url_display}")
            lines.append(f"    Code:        {code} ({title})")
            lines.append(f"    Reason:      {message}")
            lines.append(f"    Next Action: {recommendation} [action={action_type}]")
    return "\n".join(lines)
