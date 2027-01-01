"""Strict plugin.json parser, schema validator, and zero-emoji policy enforcement."""

from __future__ import annotations

import json
import keyword
import os
import re
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from ggu_vdod.core.deps.versioning import parse_version, satisfies
from ggu_vdod.core.plugins.models import (
    VALID_PLUGIN_RUNTIMES,
    VALID_PLUGIN_SURFACES,
    VALID_PLUGIN_TIERS,
    PluginManifest,
    PluginManifestError,
)

PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")
_ENTRY_MODULE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")
_ENTRY_SYMBOL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")

# Unicode emoji & pictograph ranges (explicitly avoids standard punctuation,
# arrows, math symbols, Latin, Arabic, Hebrew, Cyrillic, and CJK scripts).
_EMOJI_RANGES: tuple[tuple[int, int], ...] = (
    (0x20E3, 0x20E3),  # Combining enclosing keycap
    (0x231A, 0x231B),  # Watch, hourglass
    (0x23E9, 0x23FA),  # Media control / stopwatch / alarm symbols
    (0x25AA, 0x25AB),  # Small squares
    (0x25B6, 0x25B6),  # Play button
    (0x25C0, 0x25C0),  # Reverse button
    (0x25FB, 0x25FE),  # Medium squares
    (0x2600, 0x26FF),  # Miscellaneous Symbols (sun, warning, zap, gear, etc.)
    (0x2700, 0x27BF),  # Dingbats (sparkles, check, cross, heart, scissors, etc.)
    (0x2934, 0x2935),  # Curved arrows (emoji)
    (0x2B05, 0x2B07),  # Directional arrows (emoji)
    (0x2B1B, 0x2B1C),  # Large squares
    (0x2B50, 0x2B50),  # Star
    (0x2B55, 0x2B55),  # Heavy large circle
    (0x3030, 0x3030),  # Wavy dash
    (0x303D, 0x303D),  # Part alternation mark
    (0x3297, 0x3297),  # Circled Ideograph Congratulation
    (0x3299, 0x3299),  # Circled Ideograph Secret
    (0xFE0F, 0xFE0F),  # Variation Selector-16 (emoji presentation)
    (0x1F000, 0x1F02F),  # Mahjong Tiles
    (0x1F0A0, 0x1F0FF),  # Playing Cards
    (0x1F100, 0x1F1FF),  # Enclosed Alphanumeric Supplement + Regional Indicators (flags)
    (0x1F200, 0x1F2FF),  # Enclosed Ideographic Supplement
    (0x1F300, 0x1F5FF),  # Miscellaneous Symbols and Pictographs
    (0x1F600, 0x1F64F),  # Emoticons
    (0x1F680, 0x1F6FF),  # Transport and Map Symbols
    (0x1F700, 0x1F77F),  # Alchemical Symbols
    (0x1F780, 0x1F7FF),  # Geometric Shapes Extended
    (0x1F800, 0x1F8FF),  # Supplemental Arrows-C
    (0x1F900, 0x1F9FF),  # Supplemental Symbols and Pictographs
    (0x1FA00, 0x1FA6F),  # Chess Symbols
    (0x1FA70, 0x1FAFF),  # Symbols and Pictographs Extended-A
    (0xE0020, 0xE007F),  # Tags (subdivision flag sequences)
)


def _is_emoji_codepoint(cp: int) -> bool:
    for start, end in _EMOJI_RANGES:
        if start <= cp <= end:
            return True
    return False


def contains_emoji(text: str) -> bool:
    """Return True if *text* contains any Unicode emoji codepoint."""
    return any(_is_emoji_codepoint(ord(ch)) for ch in text)


def validate_plugin_id(plugin_id: Any) -> str:
    """Validate and return a plugin identifier."""
    if not isinstance(plugin_id, str) or not PLUGIN_ID_RE.fullmatch(plugin_id):
        raise PluginManifestError(
            f"Invalid plugin id {plugin_id!r}; must match {PLUGIN_ID_RE.pattern}"
        )
    if ".." in plugin_id or plugin_id.endswith("."):
        raise PluginManifestError(
            f"Invalid plugin id {plugin_id!r}; must not contain '..' or end with '.'"
        )
    return plugin_id


def validate_icon_path(icon: Any) -> str:
    """Validate a relative ``.svg`` icon path with strict path-traversal rejection."""
    if not isinstance(icon, str) or not icon.strip() or icon != icon.strip():
        raise PluginManifestError(f"Invalid icon path {icon!r}; expected relative .svg filename")
    if "\x00" in icon or ":" in icon:
        raise PluginManifestError(f"Unsafe icon path rejected: {icon!r}")
    if icon.startswith(("/", "\\")):
        raise PluginManifestError(f"Absolute icon path rejected: {icon!r}")

    win = PureWindowsPath(icon)
    if win.drive or win.root or win.is_absolute():
        raise PluginManifestError(f"Drive or absolute icon path rejected: {icon!r}")
    if os.path.isabs(icon) or PurePosixPath(icon).is_absolute():
        raise PluginManifestError(f"Absolute icon path rejected: {icon!r}")

    parts = icon.replace("\\", "/").split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise PluginManifestError(f"Path traversal or invalid segment in icon path: {icon!r}")

    filename = parts[-1]
    if not filename.lower().endswith(".svg") or len(filename) <= 4:
        raise PluginManifestError(
            f"Invalid icon {icon!r}; must be a non-empty .svg filename"
        )
    return "/".join(parts)


def validate_entry(entry: Any) -> tuple[str, str]:
    """Validate ``module:Symbol`` entry string and return ``(module_path, symbol_name)``."""
    if not isinstance(entry, str) or entry.count(":") != 1:
        raise PluginManifestError(
            f"Invalid entry {entry!r}; expected 'module:ClassName'"
        )
    module_path, symbol_name = entry.split(":", 1)
    if not _ENTRY_MODULE_RE.fullmatch(module_path):
        raise PluginManifestError(
            f"Invalid module path {module_path!r} in entry {entry!r}"
        )
    if any(keyword.iskeyword(seg) for seg in module_path.split(".")):
        raise PluginManifestError(
            f"Module path {module_path!r} in entry {entry!r} contains a Python keyword"
        )
    if not _ENTRY_SYMBOL_RE.fullmatch(symbol_name) or keyword.iskeyword(symbol_name):
        raise PluginManifestError(
            f"Invalid symbol name {symbol_name!r} in entry {entry!r}"
        )
    return module_path, symbol_name


def _validate_dep_map(raw: Any, field_name: str, plugin_id: str) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise PluginManifestError(
            f"Manifest '{field_name}' for {plugin_id!r} must be a dict"
        )
    validated: dict[str, str] = {}
    for dep_id, constraint in raw.items():
        if (
            not isinstance(dep_id, str)
            or not dep_id
            or dep_id.strip() != dep_id
            or dep_id in (".", "..")
            or any(ch in dep_id for ch in ("/", "\\", ":", "\x00"))
        ):
            raise PluginManifestError(
                f"Invalid dependency id {dep_id!r} in '{field_name}' for {plugin_id!r}"
            )
        if not isinstance(constraint, str):
            raise PluginManifestError(
                f"Constraint for dep {dep_id!r} in '{field_name}' must be a string"
            )
        stripped = constraint.strip()
        if stripped and stripped != "*":
            for clause in stripped.split(","):
                if not clause.strip():
                    raise PluginManifestError(
                        f"Empty clause in version constraint {constraint!r} for dep {dep_id!r} "
                        f"in '{field_name}'"
                    )
                try:
                    satisfies("1.0.0", clause)
                except ValueError as exc:
                    raise PluginManifestError(
                        f"Invalid version constraint {constraint!r} for dep {dep_id!r} "
                        f"in '{field_name}': {exc}"
                    ) from exc
        validated[dep_id] = constraint
    return validated


def _require_non_empty_str(data: dict[str, Any], key: str, plugin_id: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise PluginManifestError(
            f"Manifest '{key}' for {plugin_id!r} must be a non-empty string"
        )
    return value.strip()


def validate_manifest(manifest: PluginManifest) -> PluginManifest:
    """Validate an already-constructed ``PluginManifest`` instance."""
    return parse_manifest(manifest.to_dict())


def parse_manifest(data: dict[str, Any]) -> PluginManifest:
    """Parse and strictly validate a ``plugin.json`` dictionary into a ``PluginManifest``."""
    if not isinstance(data, dict):
        raise PluginManifestError(
            f"Plugin manifest must be a JSON object, got {type(data).__name__}"
        )

    plugin_id = validate_plugin_id(data.get("id"))
    name = _require_non_empty_str(data, "name", plugin_id)
    description = _require_non_empty_str(data, "description", plugin_id)
    if contains_emoji(name):
        raise PluginManifestError(
            f"Manifest 'name' for {plugin_id!r} must not contain Unicode emoji"
        )
    if contains_emoji(description):
        raise PluginManifestError(
            f"Manifest 'description' for {plugin_id!r} must not contain Unicode emoji"
        )

    version = _require_non_empty_str(data, "version", plugin_id)
    try:
        parse_version(version)
    except ValueError as exc:
        raise PluginManifestError(
            f"Invalid manifest version {version!r} for {plugin_id!r}: {exc}"
        ) from exc

    min_host_version = _require_non_empty_str(data, "min_host_version", plugin_id)
    try:
        parse_version(min_host_version)
    except ValueError as exc:
        raise PluginManifestError(
            f"Invalid min_host_version {min_host_version!r} for {plugin_id!r}: {exc}"
        ) from exc

    author = _require_non_empty_str(data, "author", plugin_id)
    category = _require_non_empty_str(data, "category", plugin_id)

    tier = data.get("tier")
    if tier not in VALID_PLUGIN_TIERS:
        raise PluginManifestError(
            f"Invalid tier {tier!r} for {plugin_id!r}; expected one of {VALID_PLUGIN_TIERS}"
        )

    surface = data.get("surface")
    if surface not in VALID_PLUGIN_SURFACES:
        raise PluginManifestError(
            f"Invalid surface {surface!r} for {plugin_id!r}; "
            f"expected one of {VALID_PLUGIN_SURFACES}"
        )

    runtime = data.get("runtime")
    if runtime not in VALID_PLUGIN_RUNTIMES:
        raise PluginManifestError(
            f"Invalid runtime {runtime!r} for {plugin_id!r}; "
            f"expected one of {VALID_PLUGIN_RUNTIMES}"
        )

    icon = validate_icon_path(data.get("icon"))
    entry = data.get("entry")
    validate_entry(entry)
    assert isinstance(entry, str)

    required_deps = _validate_dep_map(data.get("required_deps"), "required_deps", plugin_id)
    optional_deps = _validate_dep_map(data.get("optional_deps"), "optional_deps", plugin_id)

    raw_caps = data.get("capabilities", [])
    if raw_caps is None:
        raw_caps = []
    if not isinstance(raw_caps, list) or not all(
        isinstance(c, str) and c.strip() for c in raw_caps
    ):
        raise PluginManifestError(
            f"Manifest 'capabilities' for {plugin_id!r} must be a list of non-empty strings"
        )
    capabilities = [c.strip() for c in raw_caps]

    raw_repo = data.get("repo_url", "")
    if raw_repo is None:
        raw_repo = ""
    if not isinstance(raw_repo, str):
        raise PluginManifestError(
            f"Manifest 'repo_url' for {plugin_id!r} must be a string"
        )

    raw_builtin = data.get("builtin", False)
    if not isinstance(raw_builtin, bool):
        raise PluginManifestError(
            f"Manifest 'builtin' for {plugin_id!r} must be a boolean"
        )

    raw_i18n = data.get("i18n", {})
    if raw_i18n is None:
        raw_i18n = {}
    if not isinstance(raw_i18n, dict):
        raise PluginManifestError(
            f"Manifest 'i18n' for {plugin_id!r} must be a dict of locale -> translations"
        )
    i18n: dict[str, dict[str, str]] = {}
    for locale, table in raw_i18n.items():
        if not isinstance(locale, str) or not locale.strip() or not isinstance(table, dict):
            raise PluginManifestError(
                f"Manifest 'i18n' entry for locale {locale!r} in {plugin_id!r} must be a dict"
            )
        cleaned_table: dict[str, str] = {}
        for k, v in table.items():
            if not isinstance(k, str) or not isinstance(v, str):
                raise PluginManifestError(
                    f"Manifest 'i18n' keys and values for {plugin_id!r} must be strings"
                )
            if k in ("name", "description") and contains_emoji(v):
                raise PluginManifestError(
                    f"Manifest i18n '{locale}.{k}' for {plugin_id!r} must not contain Unicode emoji"
                )
            cleaned_table[k] = v
        i18n[locale.strip()] = cleaned_table

    raw_url = data.get("download_url")
    if raw_url is not None and not isinstance(raw_url, str):
        raise PluginManifestError(
            f"Manifest 'download_url' for {plugin_id!r} must be a string or null"
        )
    download_url = raw_url.strip() if isinstance(raw_url, str) and raw_url.strip() else None

    raw_sha = data.get("sha256")
    if raw_sha is not None and not isinstance(raw_sha, str):
        raise PluginManifestError(
            f"Manifest 'sha256' for {plugin_id!r} must be a string or null"
        )
    sha256: str | None = None
    if isinstance(raw_sha, str) and raw_sha.strip():
        sha_clean = raw_sha.strip().lower()
        if not _SHA256_RE.fullmatch(sha_clean):
            raise PluginManifestError(
                f"Manifest 'sha256' for {plugin_id!r} must be a 64-character hex digest"
            )
        sha256 = sha_clean

    raw_size = data.get("size_bytes", 0)
    if isinstance(raw_size, bool):
        raise PluginManifestError(
            f"Manifest 'size_bytes' for {plugin_id!r} must be a non-negative integer"
        )
    try:
        size_bytes = int(raw_size)
    except (TypeError, ValueError) as exc:
        raise PluginManifestError(
            f"Manifest 'size_bytes' for {plugin_id!r} must be a non-negative integer"
        ) from exc
    if size_bytes < 0:
        raise PluginManifestError(
            f"Manifest 'size_bytes' for {plugin_id!r} must not be negative"
        )

    return PluginManifest(
        id=plugin_id,
        name=name,
        version=version,
        author=author,
        tier=tier,
        category=category,
        surface=surface,
        description=description,
        icon=icon,
        runtime=runtime,
        entry=entry,
        min_host_version=min_host_version,
        required_deps=required_deps,
        optional_deps=optional_deps,
        capabilities=capabilities,
        repo_url=raw_repo.strip(),
        builtin=raw_builtin,
        i18n=i18n,
        download_url=download_url,
        sha256=sha256,
        size_bytes=size_bytes,
    )


def load_manifest_file(path: Path | str) -> PluginManifest:
    """Read and strictly validate a ``plugin.json`` file from disk."""
    manifest_path = Path(path)
    try:
        raw_text = manifest_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise PluginManifestError(
            f"Failed to read plugin manifest '{manifest_path}': {exc}"
        ) from exc
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise PluginManifestError(
            f"Invalid JSON in plugin manifest '{manifest_path}': {exc}"
        ) from exc
    return parse_manifest(payload)
