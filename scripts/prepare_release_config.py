"""Generate frozen-client defaults from explicitly public release configuration.

Only the project's HTTPS endpoint and publishable client key belong here.
Server-side keys and user credentials must never be packaged in a release.
"""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urlsplit


def prepare(repo_root: Path) -> Path:
    manifest = repo_root / "release" / "public-client-config.json"
    values = json.loads(manifest.read_text(encoding="utf-8"))
    if set(values) != {"supabase_url", "supabase_publishable_key"}:
        raise ValueError("Release configuration must contain only the two public client fields.")
    url = values["supabase_url"]
    key = values["supabase_publishable_key"]
    if not isinstance(url, str) or not isinstance(key, str):
        raise TypeError("Public release configuration fields must be strings.")
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Release configuration requires an HTTPS endpoint without credentials.")
    if parsed.query or parsed.fragment:
        raise ValueError("Release endpoint must not contain query parameters or a fragment.")
    if not key.startswith("sb_publishable_") or len(key) <= len("sb_publishable_"):
        raise ValueError("Only a Supabase publishable client key may be bundled.")
    target = repo_root / "src" / "ggu_vdod" / "config" / "_build_supabase.py"
    target.write_text(
        f"DEFAULT_SUPABASE_URL = {url!r}\n"
        f"DEFAULT_SUPABASE_ANON_KEY = {key!r}\n",
        encoding="utf-8",
    )
    return target


if __name__ == "__main__":
    prepare(Path(__file__).resolve().parents[1])
    print("Prepared public client configuration for the release build.")
