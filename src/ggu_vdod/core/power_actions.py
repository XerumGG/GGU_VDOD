"""Headless post-queue power & folder action helpers (zero PySide6 imports)."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from typing import Callable

logger = logging.getLogger(__name__)

POST_QUEUE_ACTIONS: tuple[str, ...] = (
    "none",
    "open_folder",
    "sleep",
    "hibernate",
    "shutdown",
)

_POWER_TRANSITION_ACTIONS: frozenset[str] = frozenset({"sleep", "hibernate", "shutdown"})


def normalize_post_queue_action(action: str | None) -> str:
    """Return a canonical post-queue action key, falling back to ``'none'``."""
    if not isinstance(action, str):
        return "none"
    candidate = action.strip().lower()
    return candidate if candidate in POST_QUEUE_ACTIONS else "none"


def should_trigger_post_queue_action(
    action: str,
    *,
    cancelled: bool,
    completed_count: int,
) -> bool:
    """Return True only when a valid non-none action should run after a queue completes."""
    normalized = normalize_post_queue_action(action)
    if normalized == "none":
        return False
    if bool(cancelled):
        return False
    try:
        completed = int(completed_count or 0)
    except (TypeError, ValueError):
        return False
    return completed > 0


def is_power_transition_action(action: str) -> bool:
    """Return True when *action* transitions OS power state (sleep/hibernate/shutdown)."""
    return normalize_post_queue_action(action) in _POWER_TRANSITION_ACTIONS


def build_power_command(action: str) -> list[str] | None:
    """Return the OS command list for a power transition action, or ``None``."""
    normalized = normalize_post_queue_action(action)
    if normalized == "shutdown":
        return ["shutdown", "/s", "/t", "0"]
    if normalized == "hibernate":
        return ["shutdown", "/h"]
    if normalized == "sleep":
        return ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"]
    return None


def _default_open_folder(target: str, runner: Callable[..., object]) -> bool:
    if sys.platform == "win32" and hasattr(os, "startfile"):
        os.startfile(target)  # type: ignore[attr-defined]
        return True
    if sys.platform == "darwin":
        res = runner(["open", target])
    elif sys.platform == "win32":
        res = runner(["explorer", target])
    else:
        res = runner(["xdg-open", target])
    rc = getattr(res, "returncode", None)
    return not (isinstance(rc, int) and rc != 0)


def execute_power_action(
    action: str,
    *,
    folder_path: str | os.PathLike[str] | None = None,
    runner: Callable[..., object] = subprocess.run,
    folder_opener: Callable[[str], object] | None = None,
) -> bool:
    """Execute a post-queue folder or OS power action safely and mockably."""
    normalized = normalize_post_queue_action(action)
    if normalized == "none":
        return False

    if normalized == "open_folder":
        if not folder_path:
            return False
        target = os.fspath(folder_path)
        if not target:
            return False
        try:
            if folder_opener is not None:
                res = folder_opener(target)
                return res is not False
            return _default_open_folder(target, runner)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("Failed opening output folder %r: %s", target, exc)
            return False

    cmd = build_power_command(normalized)
    if not cmd:
        return False
    try:
        res = runner(cmd)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Failed executing post-queue power action %r: %s", normalized, exc)
        return False
    rc = getattr(res, "returncode", None)
    return not (isinstance(rc, int) and rc != 0)


__all__ = [
    "POST_QUEUE_ACTIONS",
    "build_power_command",
    "execute_power_action",
    "is_power_transition_action",
    "normalize_post_queue_action",
    "should_trigger_post_queue_action",
]
