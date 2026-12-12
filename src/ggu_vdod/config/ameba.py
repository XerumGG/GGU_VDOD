"""Environment configuration for AMEBA Studio's Supabase connection."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from importlib import import_module
from io import StringIO
from pathlib import Path
import re

from dotenv import dotenv_values

_PUBLIC_SUPABASE_KEYS = frozenset(
    {"AMEBA_SUPABASE_URL", "AMEBA_SUPABASE_ANON_KEY"}
)
_ENV_ASSIGNMENT_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")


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


def _read_local_supabase_values(path: Path) -> dict[str, str | None]:
    """Parse only the two public Supabase settings from a dotenv file."""
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines(keepends=True)
    except OSError:
        return {}

    selected_lines = []
    for line in lines:
        match = _ENV_ASSIGNMENT_RE.match(line)
        if match and match.group(1) in _PUBLIC_SUPABASE_KEYS:
            selected_lines.append(line)
    if not selected_lines:
        return {}

    parsed = dotenv_values(stream=StringIO("".join(selected_lines)))
    return {key: parsed.get(key) for key in _PUBLIC_SUPABASE_KEYS if key in parsed}


def load_ameba_environment() -> None:
    """Load only public Supabase settings without overriding shell values."""
    for name, value in _read_local_supabase_values(_env_file_path()).items():
        if value and not os.getenv(name, "").strip():
            os.environ[name] = value.strip()


def get_supabase_config() -> AmebaSupabaseConfig | None:
    """Resolve the public Supabase config from env, local .env, then build defaults."""
    local_values = _read_local_supabase_values(_env_file_path())
    try:
        build_values = import_module(f"{__package__}._build_supabase")
    except ImportError:
        build_url = ""
        build_anon_key = ""
    else:
        build_url = str(getattr(build_values, "DEFAULT_SUPABASE_URL", "") or "").strip()
        build_anon_key = str(
            getattr(build_values, "DEFAULT_SUPABASE_ANON_KEY", "") or ""
        ).strip()

    def resolve(name: str, build_value: str) -> str:
        return (
            os.getenv(name, "").strip()
            or str(local_values.get(name) or "").strip()
            or build_value
        )

    url = resolve("AMEBA_SUPABASE_URL", build_url)
    anon_key = resolve("AMEBA_SUPABASE_ANON_KEY", build_anon_key)
    if not url or not anon_key:
        return None
    return AmebaSupabaseConfig(url=url, anon_key=anon_key)
