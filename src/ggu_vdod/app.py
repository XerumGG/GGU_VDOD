"""Application composition root.

This module connects the desktop UI to the application entry point. Business
logic remains in its existing implementation while the codebase is migrated
module by module.
"""

from __future__ import annotations

import argparse
import sys
from typing import Sequence


def build_cli_parser() -> argparse.ArgumentParser:
    """Create the startup CLI parser without importing PySide6 or settings."""
    parser = argparse.ArgumentParser(
        prog="ggu-vdod",
        description="GGU_VDOD desktop media downloader and local converter",
    )
    parser.add_argument(
        "--profile",
        dest="profile",
        default=None,
        help="Named isolated configuration profile (e.g. 'work' or 'personal').",
    )
    parser.add_argument(
        "--config-dir",
        dest="config_dir",
        default=None,
        help="Explicit directory for config, history, sessions, and temp cookies.",
    )
    parser.add_argument(
        "--multi-instance",
        action="store_true",
        default=False,
        help="Allow running an independent window even if this profile already has an active instance.",
    )
    parser.add_argument(
        "--minimized",
        "--tray",
        dest="minimized",
        action="store_true",
        default=False,
        help="Start minimized or hidden to the system tray when tray support is available.",
    )
    parser.add_argument(
        "--private",
        "--incognito",
        dest="private",
        action="store_true",
        default=False,
        help="Launch in Incognito (ephemeral RAM/temp-only cache; no disk cache, logs, or history persisted).",
    )
    parser.add_argument(
        "urls",
        nargs="*",
        help="Optional media or playlist URLs to enqueue on startup or forward to the running window.",
    )
    return parser


def parse_cli_args(
    argv: Sequence[str] | None = None,
) -> tuple[argparse.Namespace, list[str]]:
    """Parse known CLI profile/instance flags and positional URLs before Qt init."""
    arg_list = list(sys.argv[1:] if argv is None else argv)
    return build_cli_parser().parse_known_args(arg_list)


def apply_cli_profile_args(parsed: argparse.Namespace) -> None:
    """Apply --profile / --config-dir / --private overrides immediately when provided."""
    config_dir = getattr(parsed, "config_dir", None)
    profile = getattr(parsed, "profile", None)
    if config_dir is not None or profile is not None:
        from .config.paths import set_active_config_dir, set_active_profile

        if profile is not None:
            if config_dir is None:
                set_active_config_dir(None)
            set_active_profile(profile or None)
        if config_dir is not None:
            set_active_config_dir(config_dir or None)

    if getattr(parsed, "private", False):
        from .core.cache_policy import CacheMode, get_cache_policy

        get_cache_policy().set_mode(CacheMode.PRIVATE)


def main(argv: Sequence[str] | None = None) -> int:
    """Parse CLI options, configure profile isolation, and launch the PySide6 app."""
    arg_list = list(sys.argv[1:] if argv is None else argv)
    parsed, unknown_args = parse_cli_args(arg_list)
    apply_cli_profile_args(parsed)

    from .config.ameba import load_ameba_environment

    load_ameba_environment()

    from .ui.qt.application import run_qt_application

    return run_qt_application(
        arg_list,
        parsed_args=parsed,
        qt_arguments=unknown_args,
    )
