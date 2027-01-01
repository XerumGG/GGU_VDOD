"""Theme-aware SVG icon, logo, media placeholder, and tray icon helpers."""

from __future__ import annotations

from functools import lru_cache
import hashlib
import logging
import os
from pathlib import Path
import sys
import tempfile

from PySide6.QtCore import QByteArray, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap

try:
    from PySide6.QtSvg import QSvgRenderer
except ImportError:  # pragma: no cover - fallback when QtSvg is unavailable
    QSvgRenderer = None

from ...config.paths import get_app_dir
from .theme import _contrast_ratio, theme_palette_tokens

logger = logging.getLogger(__name__)

_WINDOW_ICON_SIZES = (16, 24, 32, 48, 64, 128, 256)
_TRAY_ICON_SIZES = (16, 24, 32, 48)
_VALID_TRAY_STATES = frozenset({"idle", "downloading", "error"})
_BUILTIN_SVG_TEMPLATES: dict[str, str] = {
    "svg/icons/checkbox_check.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16" fill="none" '
        'stroke="{{CHECKBOX_FG}}" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M3.5 8.5L6.5 11.5L12.5 4.5"/>'
        "</svg>"
    ),
    "svg/icons/upload.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/>'
        '<polyline points="17 8 12 3 7 8"/>'
        '<line x1="12" y1="3" x2="12" y2="15"/>'
        "</svg>"
    ),
    "svg/icons/private_mode.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M9.88 9.88a3 3 0 1 0 4.24 4.24"/>'
        '<path d="M10.73 5.08A10.43 10.43 0 0 1 12 5c7 0 10 7 10 7a13.16 13.16 0 0 1-1.67 2.68"/>'
        '<path d="M6.61 6.61A13.526 13.526 0 0 0 2 12s3 7 10 7a9.74 9.74 0 0 0 5.39-1.61"/>'
        '<line x1="2" y1="2" x2="22" y2="22"/>'
        "</svg>"
    ),
    "svg/icons/images.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<rect x="3" y="6" width="15" height="15" rx="2"/>'
        '<circle cx="8" cy="11" r="1.5"/>'
        '<path d="M18 16l-3.5-3.5a1.8 1.8 0 0 0-2.55 0L6.5 18"/>'
        '<path d="M7 3h12a2 2 0 0 1 2 2v12"/>'
        "</svg>"
    ),
    "svg/icons/zoom.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<circle cx="11" cy="11" r="7"/>'
        '<line x1="21" y1="21" x2="16.4" y2="16.4"/>'
        "</svg>"
    ),
    "svg/icons/incognito.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M3 11h18"/><path d="M5 11l2-6h10l2 6"/>'
        '<circle cx="8" cy="16" r="2.5"/><circle cx="16" cy="16" r="2.5"/>'
        '<path d="M10.5 16h3"/>'
        "</svg>"
    ),
    "svg/icons/ameba_logo.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<rect x="3" y="3" width="18" height="18" rx="4"/>'
        '<path d="M9.5 8l6.5 4-6.5 4V8z"/>'
        "</svg>"
    ),
    "svg/icons/spinner_scan.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2" stroke-linecap="round">'
        '<path d="M21 12a9 9 0 1 1-6.219-8.56"/>'
        "</svg>"
    ),
    "svg/icons/plus.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<line x1="12" y1="5" x2="12" y2="19"/>'
        '<line x1="5" y1="12" x2="19" y2="12"/>'
        "</svg>"
    ),
    "svg/icons/puzzle.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M19.439 7.85c-.049.322.059.648.289.878l1.568 1.568c.47.47.706 1.087.706 1.704s-.235 1.233-.706 1.704l-1.611 1.611a.98.98 0 0 1-.837.276c-.47-.07-.802-.48-.968-.925a2.501 2.501 0 1 0-3.214 3.214c.446.166.855.497.925.968a.979.979 0 0 1-.276.837l-1.61 1.61a2.404 2.404 0 0 1-1.705.707 2.402 2.402 0 0 1-1.704-.706l-1.568-1.568a1.026 1.026 0 0 0-.877-.29c-.493.074-.84.504-1.02.968a2.5 2.5 0 1 1-3.237-3.237c.464-.18.894-.527.967-1.02a1.026 1.026 0 0 0-.289-.877l-1.568-1.568A2.402 2.402 0 0 1 1.998 12c0-.617.236-1.234.706-1.704L4.23 8.77c.24-.24.581-.353.917-.303.515.077.877.528 1.073 1.01a2.5 2.5 0 1 0 3.259-3.259c-.482-.196-.933-.558-1.01-1.073-.05-.336.062-.676.303-.917l1.525-1.525A2.402 2.402 0 0 1 12 1.998c.617 0 1.234.236 1.704.706l1.568 1.568c.23.23.556.338.877.29.493-.074.84-.504 1.02-.968a2.5 2.5 0 1 1 3.237 3.237c-.464.18-.894.527-.967 1.02Z"/>'
        "</svg>"
    ),
    "svg/icons/search.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<circle cx="11" cy="11" r="8"/>'
        '<line x1="21" y1="21" x2="16.65" y2="16.65"/>'
        "</svg>"
    ),
    "svg/icons/filter.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<polygon points="22 3 2 3 10 12.46 10 19 14 21 14 12.46 22 3"/>'
        "</svg>"
    ),
    "svg/icons/info.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<circle cx="12" cy="12" r="10"/>'
        '<line x1="12" y1="16" x2="12" y2="12"/>'
        '<line x1="12" y1="8" x2="12.01" y2="8"/>'
        "</svg>"
    ),
    "svg/icons/shield.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>'
        "</svg>"
    ),
    "svg/icons/refresh.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M21 12a9 9 0 0 0-9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/>'
        '<path d="M3 3v5h5"/>'
        '<path d="M3 12a9 9 0 0 0 9 9 9.75 9.75 0 0 0 6.74-2.74L21 16"/>'
        '<path d="M16 16h5v5"/>'
        "</svg>"
    ),
    "svg/icons/arrow_left.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<line x1="19" y1="12" x2="5" y2="12"/>'
        '<polyline points="12 19 5 12 12 5"/>'
        "</svg>"
    ),
    "svg/icons/hard_drive.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<line x1="22" y1="12" x2="2" y2="12"/>'
        '<path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/>'
        '<line x1="6" y1="16" x2="6.01" y2="16"/>'
        '<line x1="10" y1="16" x2="10.01" y2="16"/>'
        "</svg>"
    ),
    "svg/icons/package.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="m7.5 4.27 9 5.15"/>'
        '<path d="M21 8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16Z"/>'
        '<path d="m3.3 7 8.7 5 8.7-5"/>'
        '<path d="M12 22V12"/>'
        "</svg>"
    ),
    "svg/icons/file_text.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/>'
        '<polyline points="14 2 14 8 20 8"/>'
        '<line x1="16" y1="13" x2="8" y2="13"/>'
        '<line x1="16" y1="17" x2="8" y2="17"/>'
        '<line x1="10" y1="9" x2="8" y2="9"/>'
        "</svg>"
    ),
    "svg/icons/film.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<rect x="2" y="2" width="20" height="20" rx="2.18" ry="2.18"/>'
        '<line x1="7" y1="2" x2="7" y2="22"/>'
        '<line x1="17" y1="2" x2="17" y2="22"/>'
        '<line x1="2" y1="12" x2="22" y2="12"/>'
        '<line x1="2" y1="7" x2="7" y2="7"/>'
        '<line x1="2" y1="17" x2="7" y2="17"/>'
        '<line x1="17" y1="17" x2="22" y2="17"/>'
        '<line x1="17" y1="7" x2="22" y2="7"/>'
        "</svg>"
    ),
    "svg/icons/theme_moon.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" '
        'stroke="#9CA3AF" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/>'
        "</svg>"
    ),
    "svg/icons/theme_sun.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" '
        'stroke="#F59E0B" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<circle cx="12" cy="12" r="4"/>'
        '<path d="M12 2v2m0 16v2M4.93 4.93l1.41 1.41m11.32 11.32l1.41 1.41M2 12h2m16 0h2M4.93 19.07l1.41-1.41m11.32-11.32l1.41-1.41"/>'
        "</svg>"
    ),
    "svg/icons/theme_cloud.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" '
        'stroke="#94A3B8" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M17.5 19H9a7 7 0 1 1 6.71-9h1.79a4.5 4.5 0 1 1 0 9z"/>'
        "</svg>"
    ),
    "svg/icons/theme_mist.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" '
        'stroke="#CBD5E1" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M4 14h16"/><path d="M6 18h12"/><path d="M8 10a4 4 0 0 1 7.46-2A3 3 0 0 1 18 11"/>'
        "</svg>"
    ),
    "svg/icons/theme_orange.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none">'
        '<circle cx="12" cy="13.5" r="7.5" fill="#F97316"/>'
        '<path d="M12 6c1.2-2.4 3.4-3.2 5-2.6-.6 2-2.2 3-5 2.6z" fill="#22C55E"/>'
        '<circle cx="9.2" cy="11.5" r="1.2" fill="#FDBA74" opacity="0.6"/>'
        "</svg>"
    ),
    "svg/icons/theme_banana.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none">'
        '<path d="M4.5 17.5c4.2 3.8 12.2 1.6 14.8-5.8 1-2.9.5-5.8-.6-7.4-.5 3.7-2.9 7.3-6.8 9.4-2.6 1.4-5.2 1.8-7.4 3.8z" fill="#FACC15"/>'
        '<path d="M18.6 4.3l1.3-1.3" stroke="#A16207" stroke-width="2" stroke-linecap="round"/>'
        "</svg>"
    ),
    "svg/icons/theme_blueberry.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none">'
        '<circle cx="9.8" cy="14.2" r="5.6" fill="#3B82F6"/>'
        '<circle cx="15.8" cy="12" r="4.6" fill="#2563EB"/>'
        '<path d="M8.8 8.6l1-2 1.6 1.6" stroke="#1E3A8A" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>'
        '<circle cx="8" cy="12.5" r="1" fill="#93C5FD" opacity="0.65"/>'
        "</svg>"
    ),
    "svg/icons/theme_strawberry.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none">'
        '<path d="M12 20.5c-4.6-2-7.2-6.6-6.2-10.7C6.6 6.7 9.4 6.2 12 7.2c2.6-1 5.4-.5 6.2 2.6 1 4.1-1.6 8.7-6.2 10.7z" fill="#F472B6"/>'
        '<path d="M9.5 6.4L12 3.8l2.5 2.6" stroke="#22C55E" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>'
        '<circle cx="10" cy="11.5" r="0.7" fill="#FDE047"/><circle cx="14" cy="11.5" r="0.7" fill="#FDE047"/><circle cx="12" cy="15" r="0.7" fill="#FDE047"/>'
        "</svg>"
    ),
    "svg/icons/theme_grape.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none">'
        '<circle cx="9" cy="11" r="2.7" fill="#A855F7"/><circle cx="15" cy="11" r="2.7" fill="#A855F7"/>'
        '<circle cx="12" cy="14" r="2.7" fill="#9333EA"/><circle cx="9.4" cy="17.2" r="2.4" fill="#9333EA"/>'
        '<circle cx="14.6" cy="17.2" r="2.4" fill="#7E22CE"/><circle cx="12" cy="19.6" r="2.1" fill="#6B21A8"/>'
        '<path d="M12 8.2V4.5m0 0l2.6-1" stroke="#22C55E" stroke-width="1.8" stroke-linecap="round"/>'
        "</svg>"
    ),
    "svg/icons/theme_apple.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none">'
        '<path d="M12 7.6c-3.9-1-7.2 1.8-7.2 6.1 0 4.1 2.6 7.1 5.1 7.1 1 0 1.5-.5 2.1-.5s1.1.5 2.1.5c2.5 0 5.1-3 5.1-7.1 0-4.3-3.3-7.1-7.2-6.1z" fill="#4ADE80"/>'
        '<path d="M12 7.6c0-2 1.3-3.6 3.2-4.1" stroke="#15803D" stroke-width="1.8" stroke-linecap="round"/>'
        '<circle cx="9.2" cy="11.6" r="1.1" fill="#BBF7D0" opacity="0.65"/>'
        "</svg>"
    ),
    "svg/icons/theme_custom.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" '
        'stroke="#22D3EE" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<circle cx="12" cy="12" r="9"/>'
        '<circle cx="9" cy="10" r="1.1" fill="#F472B6" stroke="none"/>'
        '<circle cx="14" cy="9" r="1.1" fill="#FACC15" stroke="none"/>'
        '<circle cx="15" cy="14" r="1.1" fill="#4ADE80" stroke="none"/>'
        '<circle cx="9.5" cy="14.8" r="1.1" fill="#A855F7" stroke="none"/>'
        "</svg>"
    ),
}

THEME_ICON_KEYS: dict[str, str] = {
    "Dark": "theme_moon",
    "White": "theme_sun",
    "Grey": "theme_cloud",
    "Light Grey": "theme_mist",
    "Orange": "theme_orange",
    "Yellow": "theme_banana",
    "Midnight Blue": "theme_blueberry",
    "Soft Rose": "theme_strawberry",
    "Purple": "theme_grape",
    "Natural Green": "theme_apple",
    "Custom": "theme_custom",
}


_BRANDING_DIR_CACHE: dict[tuple[bool, str, str, str], Path] = {}


def _branding_dir_cache_key() -> tuple[bool, str, str, str]:
    frozen = bool(getattr(sys, "frozen", False))
    meipass = str(getattr(sys, "_MEIPASS", "") or "") if frozen else ""
    executable = str(sys.executable or "") if frozen else ""
    return (frozen, meipass, executable, str(get_app_dir()))


def get_branding_dir() -> Path:
    """Resolve ``assets/branding`` in both source and frozen PyInstaller modes."""
    key = _branding_dir_cache_key()
    cached = _BRANDING_DIR_CACHE.get(key)
    if cached is not None and cached.is_dir():
        return cached

    candidates: list[Path] = []
    if key[0]:
        if key[1]:
            candidates.append(Path(key[1]) / "assets" / "branding")
        exe_dir = Path(os.path.dirname(os.path.abspath(key[2])))
        candidates.append(exe_dir / "_internal" / "assets" / "branding")
        candidates.append(exe_dir / "assets" / "branding")

    candidates.append(Path(key[3]) / "assets" / "branding")
    candidates.append(Path(__file__).resolve().parents[4] / "assets" / "branding")

    for candidate in candidates:
        if candidate.is_dir():
            _BRANDING_DIR_CACHE[key] = candidate
            return candidate
    return candidates[0]


@lru_cache(maxsize=256)
def _get_asset_path_cached(branding_dir_str: str, segments: tuple[str, ...]) -> Path | None:
    candidate = Path(branding_dir_str).joinpath(*segments)
    return candidate if candidate.is_file() else None


def get_asset_path(*parts: str) -> Path | None:
    """Return an existing file under ``assets/branding`` or ``None`` if absent."""
    segments: list[str] = []
    for part in parts:
        cleaned = str(part or "").replace("\\", "/").strip("/")
        if not cleaned:
            continue
        for seg in cleaned.split("/"):
            if not seg or seg == ".":
                continue
            if seg == "..":
                return None
            segments.append(seg)
    if not segments:
        return None
    branding_dir = get_branding_dir()
    return _get_asset_path_cached(str(branding_dir), tuple(segments))


def is_os_light_taskbar() -> bool:
    """Return ``True`` when Windows reports a light taskbar/system theme."""
    if sys.platform != "win32":
        return False
    try:
        import winreg

        key_path = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            for value_name in ("SystemUsesLightTheme", "AppsUseLightTheme"):
                try:
                    value, _ = winreg.QueryValueEx(key, value_name)
                    return int(value) == 1
                except OSError:
                    continue
    except Exception:
        return False
    return False


def theme_svg_replacements(
    theme=None,
    *,
    color: str | None = None,
    light_taskbar: bool | None = None,
) -> dict[str, str]:
    """Return SVG placeholder and ``currentColor`` replacements for *theme*."""
    tokens = theme_palette_tokens(theme)
    resolved_light = is_os_light_taskbar() if light_taskbar is None else bool(light_taskbar)
    fg = "#1c2128" if resolved_light else "#f4f7fb"

    explicit_color = str(color).strip() if color is not None else ""
    if explicit_color:
        effective_color = explicit_color
    else:
        effective_color = tokens["text"]
        if _contrast_ratio(QColor(tokens["panel_background"]), QColor(effective_color)) < 3.0:
            effective_color = "#17191c" if tokens["is_light"] else "#f4f7fb"

    return {
        "{{BG}}": tokens["bg"],
        "{{SIDEBAR_BG}}": tokens["sidebar_bg"],
        "{{PANEL_BG}}": tokens["panel_background"],
        "{{SURFACE_2}}": tokens["surface_2"],
        "{{SURFACE_HOVER}}": tokens["surface_hover"],
        "{{MEDIA_BG}}": tokens["media_background"],
        "{{BORDER}}": tokens["border"],
        "{{BORDER_STRONG}}": tokens["border_strong"],
        "{{MUTED}}": tokens["muted"],
        "{{MUTED_TEXT}}": tokens["muted_text"],
        "{{SUBTLE}}": tokens["subtle"],
        "{{TEXT}}": tokens["text"],
        "{{ACCENT}}": tokens["accent"],
        "{{ACCENT_HOVER}}": tokens["accent_hover"],
        "{{ACCENT_FG}}": tokens["accent_fg"],
        "{{ACCENT_TEXT}}": tokens["accent_text"],
        "{{ACCENT_SOFT}}": tokens["accent_soft"],
        "{{CHECKBOX_FG}}": explicit_color or tokens["accent_fg"],
        "{{SUCCESS}}": tokens["success"],
        "{{DANGER}}": tokens["danger"],
        "{{WARN}}": tokens["warn"],
        "{{WARNING}}": tokens["warning"],
        "{{FG}}": fg,
        "currentColor": effective_color,
    }


class _SvgRenderFallback(Exception):
    """Internal signal to fall back to raster assets without caching errors."""


def _apply_svg_replacements(
    svg_text: str,
    replacements: dict[str, str] | tuple[tuple[str, str], ...],
) -> str:
    items = replacements.items() if isinstance(replacements, dict) else replacements
    for token, value in items:
        if token in svg_text:
            svg_text = svg_text.replace(token, value)
    return svg_text


@lru_cache(maxsize=256)
def _resolve_template_key_cached(branding_dir_str: str, norm_rel: str) -> str:
    asset_path = get_asset_path(norm_rel)
    if asset_path is not None:
        return str(asset_path)
    if norm_rel in _BUILTIN_SVG_TEMPLATES:
        return f"builtin://{norm_rel}"
    return ""


def _resolve_template_key(norm_rel: str) -> str:
    if not norm_rel:
        return ""
    return _resolve_template_key_cached(str(get_branding_dir()), norm_rel)


@lru_cache(maxsize=128)
def _read_svg_template_cached(path_str: str) -> str:
    if path_str.startswith("builtin://"):
        key = path_str[len("builtin://"):]
        return _BUILTIN_SVG_TEMPLATES[key]
    return Path(path_str).read_text(encoding="utf-8")


@lru_cache(maxsize=256)
def _template_used_tokens(path_str: str) -> tuple[str, ...]:
    """Return the exact replacement tokens referenced by the SVG template."""
    raw_svg = _read_svg_template_cached(path_str)
    tokens: list[str] = []
    if "currentColor" in raw_svg:
        tokens.append("currentColor")
    if "{{" in raw_svg:
        import re as _re

        for match in _re.findall(r"\{\{[A-Z0-9_]+\}\}", raw_svg):
            if match not in tokens:
                tokens.append(match)
    return tuple(sorted(tokens))


def _minimal_repl_key(
    path_str: str,
    replacements: dict[str, str],
) -> tuple[tuple[str, str], ...]:
    try:
        used = _template_used_tokens(path_str)
    except (OSError, UnicodeDecodeError):
        return tuple(sorted(replacements.items()))
    return tuple((tok, replacements[tok]) for tok in used if tok in replacements)


@lru_cache(maxsize=512)
def _render_svg_pixmap_cached(
    rel_path: str,
    asset_path_str: str,
    width: int,
    height: int,
    dpr_key: float,
    repl_key: tuple[tuple[str, str], ...],
) -> QPixmap:
    if QSvgRenderer is None:
        raise _SvgRenderFallback
    try:
        raw_svg = _read_svg_template_cached(asset_path_str)
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning("Failed to read SVG asset %s: %s", asset_path_str, exc)
        raise _SvgRenderFallback from exc

    svg_text = _apply_svg_replacements(raw_svg, repl_key)
    if not svg_text:
        raise _SvgRenderFallback

    renderer = QSvgRenderer(QByteArray(svg_text.encode("utf-8")))
    if not renderer.isValid():
        raise _SvgRenderFallback

    px_w = max(1, round(width * dpr_key))
    px_h = max(1, round(height * dpr_key))
    pixmap = QPixmap(px_w, px_h)
    if pixmap.isNull():
        raise _SvgRenderFallback
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    renderer.render(painter)
    painter.end()
    pixmap.setDevicePixelRatio(dpr_key)
    return pixmap


@lru_cache(maxsize=512)
def _themed_icon_cached(
    norm_rel: str,
    template_key: str,
    size: int,
    repl_key: tuple[tuple[str, str], ...],
) -> QIcon:
    icon = QIcon()
    for dpr in (1.0, 2.0):
        try:
            pm = _render_svg_pixmap_cached(
                norm_rel,
                template_key,
                size,
                size,
                dpr,
                repl_key,
            )
        except _SvgRenderFallback:
            pm = _load_raster_pixmap(_raster_fallback_candidates(norm_rel, False), size, size, dpr)
        if not pm.isNull():
            icon.addPixmap(pm)
    return icon


@lru_cache(maxsize=256)
def _themed_svg_qss_path_cached(
    template_key: str,
    stem: str,
    repl_key: tuple[tuple[str, str], ...],
) -> str:
    try:
        raw_svg = _read_svg_template_cached(template_key)
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning("Failed to read SVG asset %s: %s", template_key, exc)
        return ""
    svg_text = _apply_svg_replacements(raw_svg, repl_key)
    if not svg_text:
        return ""

    digest = hashlib.sha256(svg_text.encode("utf-8")).hexdigest()[:16]
    out_dir = Path(tempfile.gettempdir()) / "ggu_vdod_qss_icons"
    out_path = out_dir / f"{stem}_{digest}.svg"
    try:
        if not out_path.is_file():
            out_dir.mkdir(parents=True, exist_ok=True)
            out_path.write_text(svg_text, encoding="utf-8")
    except OSError as exc:
        logger.warning("Failed to write themed QSS SVG %s: %s", out_path, exc)
        return ""
    return out_path.as_posix()


_WINDOW_ICON_CACHE: dict[tuple[str, tuple[tuple[str, str], ...]], QIcon] = {}
_TRAY_ICON_CACHE: dict[tuple[str, str, bool, tuple[tuple[str, str], ...]], QIcon] = {}


def clear_icon_caches() -> None:
    """Clear cached branding paths, SVG templates, QSS paths, pixmaps, and icons."""
    _BRANDING_DIR_CACHE.clear()
    _get_asset_path_cached.cache_clear()
    _resolve_template_key_cached.cache_clear()
    _read_svg_template_cached.cache_clear()
    _template_used_tokens.cache_clear()
    _render_svg_pixmap_cached.cache_clear()
    _themed_icon_cached.cache_clear()
    _themed_svg_qss_path_cached.cache_clear()
    _WINDOW_ICON_CACHE.clear()
    _TRAY_ICON_CACHE.clear()


def render_svg_string(
    rel_path: str,
    *,
    theme=None,
    color: str | None = None,
    light_taskbar: bool | None = None,
) -> str:
    """Load an SVG under ``assets/branding`` and apply theme token replacements."""
    norm_rel = str(rel_path or "").replace("\\", "/").strip("/")
    template_key = _resolve_template_key(norm_rel)
    if not template_key:
        return ""
    try:
        svg_text = _read_svg_template_cached(template_key)
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning("Failed to read SVG asset %s: %s", template_key, exc)
        return ""

    replacements = theme_svg_replacements(theme, color=color, light_taskbar=light_taskbar)
    return _apply_svg_replacements(svg_text, replacements)


def _raster_fallback_candidates(rel_path: str, light_taskbar: bool) -> tuple[str, ...]:
    norm = rel_path.replace("\\", "/").lstrip("/")
    if norm == "svg/app_logo.svg":
        return ("logo.png", "app_icon_256.png", "app_icon_512.png", "icon.ico")
    if norm == "svg/tray_idle.svg":
        return ("tray_idle_light.png",) if light_taskbar else ("tray_idle_dark.png",)
    if norm == "svg/tray_downloading.svg":
        return ("tray_downloading.png",)
    if norm == "svg/tray_error.svg":
        return ("tray_error.png",)
    return ()


def _load_raster_pixmap(
    candidates: tuple[str, ...],
    width: int,
    height: int,
    dpr: float,
) -> QPixmap:
    px_w = max(1, round(width * dpr))
    px_h = max(1, round(height * dpr))
    for rel in candidates:
        path = get_asset_path(rel)
        if path is None:
            continue
        pm = QPixmap(str(path))
        if pm.isNull():
            continue
        scaled = pm.scaled(
            px_w,
            px_h,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        scaled.setDevicePixelRatio(dpr)
        return scaled
    return QPixmap()


def render_svg_pixmap(
    rel_path: str,
    width: int,
    height: int,
    *,
    theme=None,
    color: str | None = None,
    light_taskbar: bool | None = None,
    dpr: float = 1.0,
) -> QPixmap:
    """Render a themed SVG to a high-DPI ``QPixmap`` with raster fallback."""
    target_w = max(1, int(width))
    target_h = max(1, int(height))
    scale = max(1.0, float(dpr or 1.0))
    resolved_light = is_os_light_taskbar() if light_taskbar is None else bool(light_taskbar)

    if QSvgRenderer is not None:
        norm_rel = str(rel_path or "").replace("\\", "/").strip("/")
        template_key = _resolve_template_key(norm_rel)
        if template_key:
            replacements = theme_svg_replacements(
                theme,
                color=color,
                light_taskbar=resolved_light,
            )
            repl_key = _minimal_repl_key(template_key, replacements)
            try:
                cached = _render_svg_pixmap_cached(
                    norm_rel,
                    template_key,
                    target_w,
                    target_h,
                    round(scale, 4),
                    repl_key,
                )
                return QPixmap(cached)
            except _SvgRenderFallback:
                pass

    return _load_raster_pixmap(
        _raster_fallback_candidates(rel_path, resolved_light),
        target_w,
        target_h,
        scale,
    )


def _resolve_icon_rel_path(name: str) -> tuple[str, str]:
    raw = str(name or "").replace("\\", "/").strip()
    if not raw:
        return "", ""
    if "/" in raw:
        rel_path = raw
        stem = Path(raw).stem
    else:
        stem = raw[:-4] if raw.lower().endswith(".svg") else raw
        rel_path = f"svg/icons/{stem}.svg"
    safe_stem = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in stem).strip("_") or "icon"
    return rel_path, safe_stem


def themed_svg_qss_path(
    name: str,
    theme=None,
    color: str | None = None,
) -> str:
    """Write a theme-colored SVG for QSS ``url(...)`` into temp storage and return its POSIX path."""
    rel_path, stem = _resolve_icon_rel_path(name)
    if not rel_path:
        return ""
    norm_rel = rel_path.replace("\\", "/").strip("/")
    template_key = _resolve_template_key(norm_rel)
    if not template_key:
        return ""
    replacements = theme_svg_replacements(theme, color=color, light_taskbar=False)
    repl_key = _minimal_repl_key(template_key, replacements)
    return _themed_svg_qss_path_cached(template_key, stem, repl_key)


def themed_icon(
    icon_name: str,
    *,
    theme=None,
    color: str | None = None,
    size: int = 18,
) -> QIcon:
    """Return a crisp high-DPI ``QIcon`` for ``svg/icons/<icon_name>.svg``."""
    rel_path, _stem = _resolve_icon_rel_path(icon_name)
    if not rel_path:
        return QIcon()
    target_size = max(1, int(size))
    norm_rel = rel_path.replace("\\", "/").strip("/")
    if QSvgRenderer is not None:
        template_key = _resolve_template_key(norm_rel)
        if template_key:
            replacements = theme_svg_replacements(
                theme,
                color=color,
                light_taskbar=False,
            )
            repl_key = _minimal_repl_key(template_key, replacements)
            return QIcon(_themed_icon_cached(norm_rel, template_key, target_size, repl_key))

    icon = QIcon()
    for dpr in (1.0, 2.0):
        pm = render_svg_pixmap(
            rel_path,
            target_size,
            target_size,
            theme=theme,
            color=color,
            light_taskbar=False,
            dpr=dpr,
        )
        if not pm.isNull():
            icon.addPixmap(pm)
    return icon


def app_window_icon(theme=None) -> QIcon:
    """Return a multi-size application ``QIcon`` with ``icon.ico``/PNG fallbacks."""
    if QSvgRenderer is not None:
        template_key = _resolve_template_key("svg/app_logo.svg")
        if template_key and not template_key.startswith("builtin://"):
            replacements = theme_svg_replacements(theme, light_taskbar=False)
            repl_key = _minimal_repl_key(template_key, replacements)
            cache_key = (template_key, repl_key)
            cached = _WINDOW_ICON_CACHE.get(cache_key)
            if cached is not None:
                return QIcon(cached)
            icon = QIcon()
            for sz in _WINDOW_ICON_SIZES:
                try:
                    pm = _render_svg_pixmap_cached("svg/app_logo.svg", template_key, sz, sz, 1.0, repl_key)
                    if not pm.isNull():
                        icon.addPixmap(pm)
                except _SvgRenderFallback:
                    pass
            if not icon.isNull():
                if len(_WINDOW_ICON_CACHE) >= 32:
                    _WINDOW_ICON_CACHE.clear()
                _WINDOW_ICON_CACHE[cache_key] = icon
                return QIcon(icon)

    icon = QIcon()
    ico_path = get_asset_path("icon.ico")
    if ico_path is not None:
        ico_icon = QIcon(str(ico_path))
        if not ico_icon.isNull():
            return ico_icon

    for fallback in ("app_icon_256.png", "app_icon_512.png", "app_icon_1024.png", "logo.png"):
        path = get_asset_path(fallback)
        if path is not None:
            pm = QPixmap(str(path))
            if not pm.isNull():
                icon.addPixmap(pm)
                return icon
    return icon


def app_logo_pixmap(size: int = 64, *, theme=None, dpr: float = 1.0) -> QPixmap:
    """Return the themed application logo pixmap with ``logo.png`` fallback."""
    return render_svg_pixmap("svg/app_logo.svg", size, size, theme=theme, dpr=dpr)


def media_placeholder_pixmap(
    width: int = 320,
    height: int = 180,
    *,
    theme=None,
    dpr: float = 1.0,
) -> QPixmap:
    """Return the themed 16:9 media placeholder pixmap."""
    pm = render_svg_pixmap(
        "svg/media_placeholder.svg",
        width,
        height,
        theme=theme,
        dpr=dpr,
    )
    if not pm.isNull():
        return pm

    tokens = theme_palette_tokens(theme)
    target_w = max(1, int(width))
    target_h = max(1, int(height))
    scale = max(1.0, float(dpr or 1.0))
    pixmap = QPixmap(max(1, round(target_w * scale)), max(1, round(target_h * scale)))
    pixmap.fill(QColor(tokens["media_background"]))
    painter = QPainter(pixmap)
    painter.setPen(QPen(QColor(tokens["border"]), max(1.0, scale)))
    painter.drawRect(0, 0, pixmap.width() - 1, pixmap.height() - 1)
    painter.end()
    pixmap.setDevicePixelRatio(scale)
    return pixmap


def tray_status_icon(
    state: str = "idle",
    *,
    theme=None,
    light_taskbar: bool | None = None,
) -> QIcon:
    """Return a multi-size tray ``QIcon`` for ``idle``, ``downloading``, or ``error``."""
    normalized = str(state or "idle").strip().lower()
    if normalized not in _VALID_TRAY_STATES:
        normalized = "idle"

    resolved_light = is_os_light_taskbar() if light_taskbar is None else bool(light_taskbar)
    rel_path = f"svg/tray_{normalized}.svg"

    if QSvgRenderer is not None:
        template_key = _resolve_template_key(rel_path)
        if template_key and not template_key.startswith("builtin://"):
            replacements = theme_svg_replacements(theme, light_taskbar=resolved_light)
            repl_key = _minimal_repl_key(template_key, replacements)
            cache_key = (normalized, template_key, resolved_light, repl_key)
            cached = _TRAY_ICON_CACHE.get(cache_key)
            if cached is not None:
                return QIcon(cached)
            icon = QIcon()
            for sz in _TRAY_ICON_SIZES:
                try:
                    pm = _render_svg_pixmap_cached(rel_path, template_key, sz, sz, 1.0, repl_key)
                    if not pm.isNull():
                        icon.addPixmap(pm)
                except _SvgRenderFallback:
                    pass
            if not icon.isNull():
                if len(_TRAY_ICON_CACHE) >= 64:
                    _TRAY_ICON_CACHE.clear()
                _TRAY_ICON_CACHE[cache_key] = icon
                return QIcon(icon)

    icon = QIcon()
    candidates = _raster_fallback_candidates(rel_path, resolved_light)
    for sz in _TRAY_ICON_SIZES:
        pm = _load_raster_pixmap(candidates, sz, sz, 1.0)
        if not pm.isNull():
            icon.addPixmap(pm)
    return icon


def render_svg_file_icon(
    svg_path: Path | str | None,
    fallback_name: str = "puzzle",
    *,
    theme=None,
    color: str | None = None,
    size: int = 18,
) -> QIcon:
    """Render a theme-tinted ``QIcon`` from a local ``.svg`` file, falling back to a built-in icon."""
    if svg_path is not None and QSvgRenderer is not None:
        try:
            path = Path(svg_path)
            if path.is_file() and path.suffix.lower() == ".svg":
                raw = path.read_text(encoding="utf-8")
                tokens = theme_palette_tokens(theme)
                effective_color = color or tokens["text"]
                rendered = raw.replace("currentColor", effective_color)
                renderer = QSvgRenderer(QByteArray(rendered.encode("utf-8")))
                if renderer.isValid():
                    icon = QIcon()
                    for dpr in (1.0, 2.0):
                        px = max(1, round(size * dpr))
                        pm = QPixmap(px, px)
                        pm.fill(Qt.GlobalColor.transparent)
                        painter = QPainter(pm)
                        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                        renderer.render(painter)
                        painter.end()
                        pm.setDevicePixelRatio(dpr)
                        icon.addPixmap(pm)
                    if not icon.isNull():
                        return icon
        except Exception:
            pass
    return themed_icon(fallback_name, theme=theme, color=color, size=size)


__all__ = [
    "THEME_ICON_KEYS",
    "app_logo_pixmap",
    "app_window_icon",
    "clear_icon_caches",
    "get_asset_path",
    "get_branding_dir",
    "is_os_light_taskbar",
    "media_placeholder_pixmap",
    "render_svg_file_icon",
    "render_svg_pixmap",
    "render_svg_string",
    "theme_svg_replacements",
    "themed_icon",
    "themed_svg_qss_path",
    "tray_status_icon",
]
