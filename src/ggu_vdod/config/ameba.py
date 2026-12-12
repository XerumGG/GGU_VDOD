"""Environment configuration for AMEBA Studio's Supabase connection."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True)
class AmebaSupabaseConfig:
    """Supabase endpoint and publishable client key, when configured."""

    url: str
    anon_key: str


def _env_file_path() -> Path:
    """Return the expected .env location for source and frozen app runs."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / ".env"
    return Path(__file__).resolve().parents[3] / ".env"


def load_ameba_environment() -> None:
    """Load local AMEBA settings without overriding variables set by the shell."""
    load_dotenv(dotenv_path=_env_file_path(), override=False)


def get_supabase_config() -> AmebaSupabaseConfig | None:
    """Read Supabase settings from the environment, returning None if incomplete."""
    load_ameba_environment()
    url = os.getenv("AMEBA_SUPABASE_URL", "").strip()
    anon_key = os.getenv("AMEBA_SUPABASE_ANON_KEY", "").strip()
    if not url or not anon_key:
        return None
    return AmebaSupabaseConfig(url=url, anon_key=anon_key)
