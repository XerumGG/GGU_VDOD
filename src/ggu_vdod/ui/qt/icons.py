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
    "svg/icons/account_badge.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<circle cx="12" cy="12" r="9"/>'
        '<circle cx="12" cy="9.5" r="2.8"/>'
        '<path d="M7.2 18.2a5.2 5.2 0 0 1 9.6 0"/>'
        "</svg>"
    ),
    "svg/icons/pro_star.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<polygon points="12 4.5 14.2 9.1 19.2 9.8 15.6 13.3 16.5 18.3 12 15.9 7.5 18.3 8.4 13.3 4.8 9.8 9.8 9.1 12 4.5"/>'
        '<path d="M4.5 17.5a9.5 9.5 0 0 1-1.5-6"/>'
        '<path d="M19.5 17.5a9.5 9.5 0 0 0 1.5-6"/>'
        "</svg>"
    ),
    "svg/icons/lock_badge.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<rect x="5" y="11" width="14" height="10" rx="2"/>'
        '<path d="M8 11V7a4 4 0 0 1 8 0v4"/>'
        "</svg>"
    ),
    "svg/icons/oauth_google.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M20.5 12.2a8.5 8.5 0 1 1-2.5-6.1"/>'
        '<path d="M20.5 12.2H12"/>'
        "</svg>"
    ),
    "svg/icons/oauth_github.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M9 19c-4.3 1.4-4.3-2.5-6-3"/>'
        '<path d="M15 22v-3.5c0-1 .1-1.4-.5-2 2.8-.3 5.5-1.4 5.5-6a4.6 4.6 0 0 0-1.3-3.2 4.2 4.2 0 0 0-.1-3.2s-1.1-.3-3.5 1.3a12.3 12.3 0 0 0-6.2 0C6.5 2.8 5.4 3.1 5.4 3.1a4.2 4.2 0 0 0-.1 3.2A4.6 4.6 0 0 0 4 9.5c0 4.6 2.7 5.7 5.5 6-.6.6-.6 1.2-.5 2V22"/>'
        "</svg>"
    ),
    "svg/icons/oauth_discord.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M7.5 6.5a12 12 0 0 1 9 0l2 3.5a11 11 0 0 1 0 7.5l-3.5 1.5-1.2-2a9 9 0 0 1-3.6 0l-1.2 2L5.5 17.5a11 11 0 0 1 0-7.5z"/>'
        '<circle cx="9.5" cy="12.5" r="1"/>'
        '<circle cx="14.5" cy="12.5" r="1"/>'
        "</svg>"
    ),
}


def get_branding_dir() -> Path:
    """Resolve ``assets/branding`` in both source and frozen PyInstaller modes."""
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "assets" / "branding")
        exe_dir = Path(os.path.dirname(os.path.abspath(sys.executable)))
        candidates.append(exe_dir / "_internal" / "assets" / "branding")
        candidates.append(exe_dir / "assets" / "branding")

    candidates.append(Path(get_app_dir()) / "assets" / "branding")
    candidates.append(Path(__file__).resolve().parents[4] / "assets" / "branding")

    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return candidates[0]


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
    candidate = get_branding_dir().joinpath(*segments)
    return candidate if candidate.is_file() else None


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


@lru_cache(maxsize=128)
def _read_svg_template_cached(path_str: str) -> str:
    if path_str.startswith("builtin://"):
        key = path_str[len("builtin://"):]
        return _BUILTIN_SVG_TEMPLATES[key]
    return Path(path_str).read_text(encoding="utf-8")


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


def clear_icon_caches() -> None:
    """Clear cached SVG templates and rendered pixmaps."""
    _read_svg_template_cached.cache_clear()
    _render_svg_pixmap_cached.cache_clear()


def render_svg_string(
    rel_path: str,
    *,
    theme=None,
    color: str | None = None,
    light_taskbar: bool | None = None,
) -> str:
    """Load an SVG under ``assets/branding`` and apply theme token replacements."""
    norm_rel = str(rel_path or "").replace("\\", "/").strip("/")
    asset_path = get_asset_path(rel_path)
    if asset_path is not None:
        try:
            svg_text = _read_svg_template_cached(str(asset_path))
        except (OSError, UnicodeDecodeError) as exc:
            logger.warning("Failed to read SVG asset %s: %s", asset_path, exc)
            return ""
    elif norm_rel in _BUILTIN_SVG_TEMPLATES:
        svg_text = _read_svg_template_cached(f"builtin://{norm_rel}")
    else:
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
        asset_path = get_asset_path(rel_path)
        template_key = (
            str(asset_path)
            if asset_path is not None
            else (f"builtin://{norm_rel}" if norm_rel in _BUILTIN_SVG_TEMPLATES else "")
        )
        if template_key:
            replacements = theme_svg_replacements(
                theme,
                color=color,
                light_taskbar=resolved_light,
            )
            repl_key = tuple(sorted(replacements.items()))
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
    svg_text = render_svg_string(rel_path, theme=theme, color=color)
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

    icon = QIcon()
    for dpr in (1.0, 2.0):
        pm = render_svg_pixmap(rel_path, size, size, theme=theme, color=color, dpr=dpr)
        if not pm.isNull():
            icon.addPixmap(pm)
    return icon


def app_window_icon(theme=None) -> QIcon:
    """Return a multi-size application ``QIcon`` with ``icon.ico``/PNG fallbacks."""
    icon = QIcon()
    if QSvgRenderer is not None and get_asset_path("svg", "app_logo.svg") is not None:
        for sz in _WINDOW_ICON_SIZES:
            pm = render_svg_pixmap("svg/app_logo.svg", sz, sz, theme=theme, dpr=1.0)
            if not pm.isNull():
                icon.addPixmap(pm)
    if not icon.isNull():
        return icon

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

    icon = QIcon()
    if QSvgRenderer is not None and get_asset_path(rel_path) is not None:
        for sz in _TRAY_ICON_SIZES:
            pm = render_svg_pixmap(
                rel_path,
                sz,
                sz,
                theme=theme,
                light_taskbar=resolved_light,
                dpr=1.0,
            )
            if not pm.isNull():
                icon.addPixmap(pm)
    if not icon.isNull():
        return icon

    candidates = _raster_fallback_candidates(rel_path, resolved_light)
    for sz in _TRAY_ICON_SIZES:
        pm = _load_raster_pixmap(candidates, sz, sz, 1.0)
        if not pm.isNull():
            icon.addPixmap(pm)
    return icon


__all__ = [
    "app_logo_pixmap",
    "app_window_icon",
    "clear_icon_caches",
    "get_asset_path",
    "get_branding_dir",
    "is_os_light_taskbar",
    "media_placeholder_pixmap",
    "render_svg_pixmap",
    "render_svg_string",
    "theme_svg_replacements",
    "themed_icon",
    "themed_svg_qss_path",
    "tray_status_icon",
]
