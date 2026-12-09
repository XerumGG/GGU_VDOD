"""Crash report writer: app version, OS, last action, sanitized settings, traceback."""

from collections import deque
from datetime import datetime
import json as _json
import logging
import os
import platform
import sys
import threading
import time
import traceback

logger = logging.getLogger(__name__)

_last_action: str = ""
_in_memory_crash_reports: deque[str] = deque(maxlen=20)
_in_memory_lock = threading.Lock()


def get_in_memory_crash_reports() -> list[str]:
    """Return sanitized crash reports captured in RAM during Private Mode."""
    with _in_memory_lock:
        return list(_in_memory_crash_reports)


def clear_in_memory_crash_reports() -> None:
    """Clear in-memory crash diagnostics."""
    with _in_memory_lock:
        _in_memory_crash_reports.clear()


def set_last_action(action: str | None) -> None:
    """Record the most recent high-level user/app action for crash diagnostics."""
    global _last_action
    _last_action = str(action) if action else ""


def get_last_action() -> str:
    """Return the most recently recorded action string."""
    return _last_action


def _crash_dir():
    from ..config.paths import get_config_dir

    path = os.path.join(get_config_dir(), "crashes")
    os.makedirs(path, exist_ok=True)
    return path


def write_crash_report(exc_type, exc_value, exc_tb, last_action: str | None = None):
    try:
        from ..core.version import DEVELOPMENT_BUILD_LABEL
        from ..auth.sanitizer import sanitize_dict, sanitize_log_text

        settings_json = "{}"
        try:
            from ..config.manager import settings_manager

            sanitized_settings = sanitize_dict(settings_manager.snapshot())
            settings_json = sanitize_log_text(_json.dumps(sanitized_settings, default=str))
        except Exception as exc:
            logger.warning("Failed to capture sanitized settings in crash report: %s", exc)

        raw_action = last_action if last_action is not None else _last_action
        action_text = sanitize_log_text(str(raw_action)) if raw_action else "(none)"
        raw_tb = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        sanitized_tb = sanitize_log_text(raw_tb)

        body = "\n".join([
            "=== GGU_VDOD CRASH REPORT ===",
            f"time:        {time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"build:       {DEVELOPMENT_BUILD_LABEL}",
            f"os:          {platform.platform()} ({sys.platform})",
            f"python:      {sys.version.split()[0]}",
            f"last_action: {action_text}",
            f"settings:    {settings_json}",
            "",
            "--- traceback ---",
            sanitized_tb,
        ])

        from ..core.cache_policy import get_cache_policy

        if not get_cache_policy().should_persist_logs():
            with _in_memory_lock:
                _in_memory_crash_reports.append(body)
            return None

        crash_dir = _crash_dir()
        stamp = datetime.now().strftime("crash_%Y%m%d_%H%M%S_%f")
        report_path = None
        for suffix in ("", f"_{os.getpid()}_{threading.get_ident()}"):
            candidate = os.path.join(crash_dir, f"{stamp}{suffix}.txt")
            try:
                with open(candidate, "x", encoding="utf-8") as f:
                    f.write(body)
                report_path = candidate
                break
            except FileExistsError:
                continue
        if report_path is None:
            counter = 1
            while True:
                candidate = os.path.join(crash_dir, f"{stamp}_{counter}.txt")
                try:
                    with open(candidate, "x", encoding="utf-8") as f:
                        f.write(body)
                    report_path = candidate
                    break
                except FileExistsError:
                    counter += 1

        # Keep the newest 20 reports.
        files = sorted(f for f in os.listdir(crash_dir) if f.startswith("crash_"))
        for old in files[:-20]:
            try:
                os.remove(os.path.join(crash_dir, old))
            except OSError as exc:
                logger.warning("Failed to prune old crash report %s: %s", old, exc)
        return report_path
    except Exception as exc:
        logger.warning("Failed to write crash report: %s", exc)
        return None


def install_crash_handlers():
    """Hook both main-thread and thread exceptions into crash reports."""

    previous = sys.excepthook

    def _hook(exc_type, exc_value, exc_tb):
        write_crash_report(exc_type, exc_value, exc_tb)
        if previous is not None:
            previous(exc_type, exc_value, exc_tb)

    sys.excepthook = _hook

    prev_thread = getattr(threading, "excepthook", None)
    if prev_thread is None:
        return

    def _thread_hook(args):
        if args.exc_type not in (SystemExit, KeyboardInterrupt):
            write_crash_report(args.exc_type, args.exc_value, args.exc_traceback)
        prev_thread(args)

    threading.excepthook = _thread_hook
