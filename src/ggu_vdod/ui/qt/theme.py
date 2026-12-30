"""Shared Qt theme, bundled font loading, and typography policy for AMEBA Studio.

The theme system is intentionally semantic: widgets consume roles such as
bg/sidebar_bg/panel_bg/surface_2/text/accent instead of hard-coded colors.
This keeps every page, dialog, drawer, and control visually consistent when
the user switches themes.
"""

from copy import deepcopy
from functools import lru_cache
import os
from pathlib import Path
import re
import sys

from PySide6.QtCore import QEvent, QObject
from PySide6.QtGui import QColor, QFontDatabase, QPalette

from ...config.paths import get_app_dir


# ---------------------------------------------------------------------------
# Theme presets
# ---------------------------------------------------------------------------
#   Light themes use dark text and dark-theme presets use soft-white
# text instead of pure white.

DEFAULT_THEME = {
    "window_background": "#050506",
    "panel_background": "#0e0e10",
    "input_background": "#161618",
    "log_background": "#09090b",
    "media_background": "#141416",
    "text": "#f4f4f5",
    "muted_text": "#8e8e93",
    "border": "#242428",
    "accent": "#e4e4e7",
    "accent_hover": "#ffffff",
    "accent_text": "#09090b",
    "success": "#4ade80",
    "warning": "#f59e0b",
}

INCOGNITO_THEME = {
    "window_background": "#050508",
    "panel_background": "#0b0c11",
    "input_background": "#040407",
    "log_background": "#030306",
    "media_background": "#12131c",
    "text": "#ede9fe",
    "muted_text": "#847ea1",
    "border": "#252138",
    "accent": "#9b7bff",
    "accent_hover": "#b197ff",
    "accent_text": "#090614",
    "success": "#9b7bff",
    "warning": "#f59e0b",
}

THEME_PRESETS = {
    # Monochrome studio obsidian dark theme with zero blue/indigo/purple tint.
    "Dark": DEFAULT_THEME,
    # Pure neutral light theme.
    "White": {
        **DEFAULT_THEME,
        "window_background": "#ffffff",
        "panel_background": "#f7f7f8",
        "input_background": "#efeff1",
        "log_background": "#f2f2f4",
        "media_background": "#e8e8ec",
        "text": "#111113",
        "muted_text": "#66666d",
        "border": "#dcdce0",
        "accent": "#1c1c1f",
        "accent_hover": "#323238",
        "accent_text": "#ffffff",
        "success": "#16a34a",
        "warning": "#d97706",
    },
    # Low-saturation neutral slate grey for long sessions.
    "Grey": {
        **DEFAULT_THEME,
        "window_background": "#161719",
        "panel_background": "#1e2023",
        "input_background": "#282a2e",
        "log_background": "#18191c",
        "media_background": "#232529",
        "text": "#e8eaed",
        "muted_text": "#989ca3",
        "border": "#36393f",
        "accent": "#b8bdc4",
        "accent_hover": "#cfd4db",
        "accent_text": "#111214",
        "success": "#4ade80",
        "warning": "#f59e0b",
    },
    # Neutral light-grey theme with clean surface separation and readability.
    "Light Grey": {
        **DEFAULT_THEME,
        "window_background": "#e2e3e6",
        "panel_background": "#efeff1",
        "input_background": "#f8f8f9",
        "log_background": "#e8e9ec",
        "media_background": "#d6d8dc",
        "text": "#18191b",
        "muted_text": "#5c5f66",
        "border": "#c7c9ce",
        "accent": "#3f4248",
        "accent_hover": "#2b2d31",
        "accent_text": "#ffffff",
        "success": "#15803d",
        "warning": "#b45309",
    },
    "Orange": {
        **DEFAULT_THEME,
        "window_background": "#111010",
        "panel_background": "#1a1817",
        "input_background": "#0c0b0b",
        "log_background": "#0e0d0c",
        "media_background": "#24211f",
        "text": "#faf7f5",
        "muted_text": "#a39993",
        "border": "#2e2926",
        "accent": "#f97316",
        "accent_hover": "#fb8c3c",
        "accent_text": "#120a04",
        "success": "#22c55e",
        "warning": "#fbbf24",
    },
    "Yellow": {
        **DEFAULT_THEME,
        "window_background": "#111110",
        "panel_background": "#1a1a18",
        "input_background": "#0c0c0b",
        "log_background": "#0e0e0d",
        "media_background": "#242420",
        "text": "#fafaf7",
        "muted_text": "#a1a094",
        "border": "#2e2e28",
        "accent": "#facc15",
        "accent_hover": "#fde047",
        "accent_text": "#111008",
        "success": "#22c55e",
        "warning": "#f97316",
    },
    "Midnight Blue": {
        **DEFAULT_THEME,
        "window_background": "#08101d",
        "panel_background": "#0f1a2d",
        "input_background": "#060c17",
        "log_background": "#070e1a",
        "media_background": "#162540",
        "text": "#f0f6ff",
        "muted_text": "#849cc2",
        "border": "#1e304f",
        "accent": "#3b82f6",
        "accent_hover": "#60a5fa",
        "accent_text": "#ffffff",
        "success": "#34d399",
        "warning": "#fbbf24",
    },
    "Soft Rose": {
        **DEFAULT_THEME,
        "window_background": "#120f13",
        "panel_background": "#1b161d",
        "input_background": "#0d0b0e",
        "log_background": "#0f0c10",
        "media_background": "#261f29",
        "text": "#faf5f8",
        "muted_text": "#a695a1",
        "border": "#302633",
        "accent": "#f43f5e",
        "accent_hover": "#fb7185",
        "accent_text": "#ffffff",
        "success": "#34d399",
        "warning": "#fbbf24",
    },
    "Purple": {
        **DEFAULT_THEME,
        "window_background": "#0f0d17",
        "panel_background": "#171424",
        "input_background": "#0b0912",
        "log_background": "#0c0a14",
        "media_background": "#221d34",
        "text": "#f5f3ff",
        "muted_text": "#988fb8",
        "border": "#2b2542",
        "accent": "#a855f7",
        "accent_hover": "#c084fc",
        "accent_text": "#ffffff",
        "success": "#34d399",
        "warning": "#fbbf24",
    },
    "Natural Green": {
        **DEFAULT_THEME,
        "window_background": "#0b120f",
        "panel_background": "#121d18",
        "input_background": "#080d0b",
        "log_background": "#090f0d",
        "media_background": "#192922",
        "text": "#ecfdf5",
        "muted_text": "#85a697",
        "border": "#20332a",
        "accent": "#10b981",
        "accent_hover": "#34d399",
        "accent_text": "#041a12",
        "success": "#4ade80",
        "warning": "#fbbf24",
    },
}


THEME_COLOR_FIELDS = (
    ("window_background", "Window background"),
    ("panel_background", "Panel background"),
    ("input_background", "Input background"),
    ("log_background", "Log background"),
    ("text", "Main text"),
    ("muted_text", "Muted text"),
    ("border", "Borders"),
    ("accent", "Accent"),
    ("accent_hover", "Accent hover"),
    ("accent_text", "Accent text"),
    ("success", "Success text"),
    ("warning", "Warning text"),
    ("media_background", "Media surfaces"),
)

HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
HEX_COLOR_ALPHA_RE = re.compile(r"^#[0-9a-fA-F]{8}$")


# Typography and spacing are deliberately stable. Zoom changes the base size,
# while these ratios keep labels, fields and headings proportional.
BASE_FONT_SIZE = 10
MIN_FONT_SIZE = 8
MAX_FONT_SIZE = 18
BASE_SPACING = 10
BASE_MARGIN = 16

_DEFAULT_FONT_SENTINELS = frozenset(
    {"", "segoe ui", "inter", "ms shell dlg 2", "sans serif", "sans-serif", "system"}
)
_LOADED_FONT_CACHE: dict[str, tuple[str, ...]] = {}


def get_fonts_dir() -> Path:
    """Resolve ``assets/fonts`` in both source and frozen PyInstaller modes."""
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "assets" / "fonts")
        exe_dir = Path(os.path.dirname(os.path.abspath(sys.executable)))
        candidates.append(exe_dir / "_internal" / "assets" / "fonts")
        candidates.append(exe_dir / "assets" / "fonts")

    candidates.append(Path(get_app_dir()) / "assets" / "fonts")
    candidates.append(Path(__file__).resolve().parents[4] / "assets" / "fonts")

    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return candidates[0]


def ensure_app_fonts_loaded(application=None) -> list[str]:
    """Load bundled ``assets/fonts/*.ttf`` once per directory and return family names."""
    from PySide6.QtWidgets import QApplication

    app = application if application is not None else QApplication.instance()
    if app is None:
        return []

    fonts_dir = get_fonts_dir()
    cache_key = str(fonts_dir)
    if cache_key in _LOADED_FONT_CACHE:
        return list(_LOADED_FONT_CACHE[cache_key])

    if not fonts_dir.is_dir():
        return []

    loaded_families: list[str] = []
    seen: set[str] = set()
    for font_path in sorted(fonts_dir.glob("*.ttf")):
        if not font_path.is_file():
            continue
        font_id = QFontDatabase.addApplicationFont(str(font_path))
        if font_id < 0:
            continue
        for family in QFontDatabase.applicationFontFamilies(font_id):
            if family and family not in seen:
                seen.add(family)
                loaded_families.append(family)

    _LOADED_FONT_CACHE[cache_key] = tuple(loaded_families)
    return loaded_families


def _available_font_families() -> set[str]:
    from PySide6.QtWidgets import QApplication

    if QApplication.instance() is None:
        return set()
    return set(QFontDatabase.families())


def get_ui_font_family(preferred: str | None = None) -> str:
    """Return the active UI font family, honoring non-default user preferences."""
    custom = str(preferred or "").strip()
    if custom.lower() not in _DEFAULT_FONT_SENTINELS:
        return custom

    loaded = set(ensure_app_fonts_loaded())
    available = loaded | _available_font_families()
    for candidate in ("Inter", "Segoe UI Variable", "Segoe UI"):
        if candidate in available:
            return candidate
    return "Segoe UI"


def get_mono_font_family() -> str:
    """Return the preferred monospace font family for code, URLs, and logs."""
    loaded = set(ensure_app_fonts_loaded())
    available = loaded | _available_font_families()
    for candidate in ("JetBrains Mono", "Cascadia Mono", "Consolas"):
        if candidate in available:
            return candidate
    return "Consolas"


def is_valid_theme_color(value):
    """Return whether *value* is a six- or eight-digit hex color.

    Eight-digit values use trailing-alpha form (#RRGGBBAA); QSS cannot parse
    them, so normalize_theme() folds them down to opaque #RRGGBB.
    """
    text = str(value or "").strip()
    return bool(HEX_COLOR_RE.fullmatch(text) or HEX_COLOR_ALPHA_RE.fullmatch(text))


def _fold_alpha(text):
    """Drop the trailing alpha byte from #RRGGBBAA so QSS can parse it."""
    text = str(text or "").strip()
    if HEX_COLOR_ALPHA_RE.fullmatch(text):
        return ("#" + text[1:7]).lower()
    return text.strip().lower()


def normalize_theme(theme=None):
    """Return a safe complete theme, falling back to Dark per invalid field."""
    source = theme if isinstance(theme, dict) else {}
    result = deepcopy(DEFAULT_THEME)
    for key in result:
        result[key] = _fold_alpha(result[key])
    for key, _label in THEME_COLOR_FIELDS:
        value = source.get(key)
        if is_valid_theme_color(value):
            result[key] = _fold_alpha(value)
    return result


def theme_name(theme):
    """Return a matching preset name or ``Custom`` for edited colors."""
    normalized = normalize_theme(theme)
    for name, preset in THEME_PRESETS.items():
        if normalized == normalize_theme(preset):
            return name
    return "Custom"


def _font_size(value):
    try:
        value = int(value)
    except (TypeError, ValueError):
        value = BASE_FONT_SIZE
    return max(MIN_FONT_SIZE, min(MAX_FONT_SIZE, value))


def _relative_luminance(color: QColor) -> float:
    def _channel(val: float) -> float:
        return val / 12.92 if val <= 0.03928 else ((val + 0.055) / 1.055) ** 2.4

    return (
        0.2126 * _channel(color.redF())
        + 0.7152 * _channel(color.greenF())
        + 0.0722 * _channel(color.blueF())
    )


def _contrast_ratio(c1: QColor, c2: QColor) -> float:
    l1 = _relative_luminance(c1)
    l2 = _relative_luminance(c2)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def _blend_hex(hex_a: str, hex_b: str, weight_b: float) -> str:
    """Linearly interpolate between two hex colors and return opaque ``#rrggbb``."""
    ratio = max(0.0, min(1.0, float(weight_b)))
    ca = QColor(hex_a)
    cb = QColor(hex_b)
    r = round(ca.red() * (1.0 - ratio) + cb.red() * ratio)
    g = round(ca.green() * (1.0 - ratio) + cb.green() * ratio)
    b = round(ca.blue() * (1.0 - ratio) + cb.blue() * ratio)
    return f"#{r:02x}{g:02x}{b:02x}"


def _rgba_string(hex_color: str, alpha: float) -> str:
    c = QColor(hex_color)
    return f"rgba({c.red()}, {c.green()}, {c.blue()}, {alpha:.2f})"


def build_incognito_theme(base_theme=None) -> dict[str, str]:
    """Return a clean copy of the dedicated Stealth OLED Obsidian ``INCOGNITO_THEME``."""
    return normalize_theme(INCOGNITO_THEME)


@lru_cache(maxsize=64)
def _compute_theme_palette_tokens_cached(
    color_items: tuple[tuple[str, str], ...],
) -> dict:
    colors = dict(color_items)
    bg = colors["window_background"]
    panel_bg = colors["panel_background"]
    surface_2 = colors["input_background"]
    border = colors["border"]
    text = colors["text"]
    muted = colors["muted_text"]
    accent = colors["accent"]
    accent_hover = colors["accent_hover"]
    accent_fg = colors["accent_text"]
    success = colors["success"]
    warn = colors["warning"]

    bg_qcolor = QColor(bg)
    panel_qcolor = QColor(panel_bg)
    accent_qcolor = QColor(accent)
    is_light = bg_qcolor.lightness() > 128

    bg_shell = colors.get("log_background", bg)
    if bg_shell != bg:
        sidebar_bg = bg_shell
    elif bg != panel_bg:
        sidebar_bg = _blend_hex(bg, panel_bg, 0.5)
    else:
        sidebar_bg = _blend_hex(bg, "#000000" if is_light else "#ffffff", 0.04)

    surface_hover = _blend_hex(surface_2, text, 0.07 if is_light else 0.10)
    border_strong = _blend_hex(border, text, 0.30 if is_light else 0.24)
    subtle = _blend_hex(muted, bg, 0.35)

    danger = "#b71c1c" if is_light else "#ff6b6b"
    danger_border = "#b71c1c" if is_light else "#e5484d"
    danger_bg = "#fdecea" if is_light else "#4a1c1c"
    danger_hover_bg = _rgba_string(danger_border, 0.12 if is_light else 0.18)

    accent_soft = _rgba_string(accent, 0.14)
    accent_border = _rgba_string(accent, 0.45)
    accent_soft_hex = _blend_hex(panel_bg, accent, 0.14)
    danger_soft = _rgba_string(danger, 0.14)
    warn_soft = _rgba_string(warn, 0.14)
    warn_fg = (
        "#121212"
        if _contrast_ratio(QColor("#121212"), QColor(warn))
        >= _contrast_ratio(QColor("#ffffff"), QColor(warn))
        else "#ffffff"
    )
    warn_hover = _blend_hex(warn, "#000000" if is_light else "#ffffff", 0.14)

    success_fg = success
    if min(_contrast_ratio(QColor(success), QColor(s)) for s in (bg, panel_bg, surface_2)) < 4.5:
        target = "#000000" if is_light else "#ffffff"
        candidate = _blend_hex(success, target, 0.42)
        if min(_contrast_ratio(QColor(candidate), QColor(s)) for s in (bg, panel_bg, surface_2)) < 4.5:
            candidate = _blend_hex(success, target, 0.56)
        success_fg = candidate

    remux_bg = _rgba_string(success, 0.12 if is_light else 0.16)
    remux_hover = _rgba_string(success, 0.22 if is_light else 0.26)
    remux_border = _rgba_string(success, 0.45)
    remux_fg = success_fg
    transcode_bg = _rgba_string(warn, 0.12 if is_light else 0.16)
    transcode_hover = _rgba_string(warn, 0.22 if is_light else 0.26)
    transcode_border = _rgba_string(warn, 0.45)
    transcode_fg = _blend_hex(warn, "#000000", 0.38) if is_light else warn

    route_fill = _blend_hex(panel_bg, accent, 0.22 if is_light else 0.24)
    route_stripe = _blend_hex(panel_bg, accent, 0.32 if is_light else 0.36)
    route_glow = _blend_hex(accent, "#000000" if is_light else "#ffffff", 0.18)

    if _contrast_ratio(panel_qcolor, accent_qcolor) >= 4.5:
        info = accent
    else:
        info = "#0d47a1" if is_light else "#6cb4ff"

    tokens = {
        **colors,
        "is_light": is_light,
        "danger": danger,
        "danger_border": danger_border,
        "danger_bg": danger_bg,
        "danger_hover_bg": danger_hover_bg,
        "info": info,
        "info_hover_bg": _rgba_string(info, 0.12 if is_light else 0.18),
        "link": "#0d47a1" if is_light else info,
        "bg": bg,
        "bg_shell": sidebar_bg,
        "bg_canvas": bg,
        "bg_card": panel_bg,
        "bg_elevated": colors["media_background"],
        "bg_input": surface_2,
        "sidebar_bg": sidebar_bg,
        "panel_bg": panel_bg,
        "surface_2": surface_2,
        "surface_hover": surface_hover,
        "border_strong": border_strong,
        "muted": muted,
        "subtle": subtle,
        "accent_fg": accent_fg,
        "accent_soft": accent_soft,
        "accent_border": accent_border,
        "accent_soft_hex": accent_soft_hex,
        "danger_soft": danger_soft,
        "success_fg": success_fg,
        "warn": warn,
        "warn_fg": warn_fg,
        "warn_hover": warn_hover,
        "warn_soft": warn_soft,
        "remux_bg": remux_bg,
        "remux_hover": remux_hover,
        "remux_border": remux_border,
        "remux_fg": remux_fg,
        "transcode_bg": transcode_bg,
        "transcode_hover": transcode_hover,
        "transcode_border": transcode_border,
        "transcode_fg": transcode_fg,
        "route_fill": route_fill,
        "route_stripe": route_stripe,
        "route_glow": route_glow,
    }
    tokens.update(
        {
            "BG": bg,
            "SIDEBAR_BG": sidebar_bg,
            "PANEL_BG": panel_bg,
            "SURFACE_2": surface_2,
            "SURFACE_HOVER": surface_hover,
            "BORDER": border,
            "BORDER_STRONG": border_strong,
            "TEXT": text,
            "MUTED": muted,
            "SUBTLE": subtle,
            "ACCENT": accent,
            "ACCENT_HOVER": accent_hover,
            "ACCENT_FG": accent_fg,
            "ACCENT_SOFT": accent_soft,
            "ACCENT_BORDER": accent_border,
            "ACCENT_SOFT_HEX": accent_soft_hex,
            "SUCCESS": success,
            "SUCCESS_FG": success_fg,
            "DANGER": danger,
            "DANGER_SOFT": danger_soft,
            "WARN": warn,
            "WARN_FG": warn_fg,
            "WARN_HOVER": warn_hover,
            "WARN_SOFT": warn_soft,
            "ROUTE_FILL": route_fill,
            "ROUTE_STRIPE": route_stripe,
            "ROUTE_GLOW": route_glow,
        }
    )
    return tokens


def theme_palette_tokens(theme=None):
    """Return normalized theme colors plus derived surface, status, and uppercase tokens."""
    colors = normalize_theme(theme)
    key = tuple((k, colors[k]) for k, _label in THEME_COLOR_FIELDS)
    return dict(_compute_theme_palette_tokens_cached(key))


def app_font_tokens(application=None):
    """Return active UI/mono font families and proportional point-size scale."""
    from PySide6.QtWidgets import QApplication

    app = application if application is not None else QApplication.instance()
    ensure_app_fonts_loaded(app)
    font = app.font() if app is not None else None
    raw_family = (font.family() if font is not None else "") or ""
    family = get_ui_font_family(raw_family)
    mono_family = get_mono_font_family()
    raw_pt = font.pointSize() if font is not None and font.pointSize() > 0 else BASE_FONT_SIZE
    pt = max(MIN_FONT_SIZE, min(MAX_FONT_SIZE + 4, int(raw_pt)))
    return {
        "family": family,
        "mono_family": mono_family,
        "pt": pt,
        "pt_sm": max(MIN_FONT_SIZE, pt - 1),
        "pt_md": pt + 1,
        "pt_lg": pt + 4,
        "pt_xl": pt + 8,
    }


def _build_theme_palette(tokens, *, base_color=None, window_color=None) -> QPalette:
    """Build a complete ``QPalette`` from semantic *tokens*."""
    palette = QPalette()
    bg_qcolor = QColor(window_color or tokens["bg"])
    panel_qcolor = QColor(tokens["panel_bg"])
    base_qcolor = QColor(base_color or tokens["surface_2"])
    text_qcolor = QColor(tokens["text"])
    muted_qcolor = QColor(tokens["muted"])
    border_qcolor = QColor(tokens["border"])
    border_strong_qcolor = QColor(tokens["border_strong"])
    accent_qcolor = QColor(tokens["accent"])
    accent_fg_qcolor = QColor(tokens["accent_fg"])
    link_qcolor = QColor(tokens["link"])

    palette.setColor(QPalette.ColorRole.Window, bg_qcolor)
    palette.setColor(QPalette.ColorRole.WindowText, text_qcolor)
    palette.setColor(QPalette.ColorRole.Base, base_qcolor)
    palette.setColor(QPalette.ColorRole.AlternateBase, panel_qcolor)
    palette.setColor(QPalette.ColorRole.Text, text_qcolor)
    palette.setColor(QPalette.ColorRole.Button, panel_qcolor)
    palette.setColor(QPalette.ColorRole.ButtonText, text_qcolor)
    palette.setColor(QPalette.ColorRole.Highlight, accent_qcolor)
    palette.setColor(QPalette.ColorRole.HighlightedText, accent_fg_qcolor)
    palette.setColor(QPalette.ColorRole.ToolTipBase, panel_qcolor)
    palette.setColor(QPalette.ColorRole.ToolTipText, text_qcolor)
    palette.setColor(QPalette.ColorRole.Mid, border_qcolor)
    palette.setColor(QPalette.ColorRole.Midlight, border_strong_qcolor)
    palette.setColor(QPalette.ColorRole.Dark, border_strong_qcolor)
    palette.setColor(QPalette.ColorRole.PlaceholderText, muted_qcolor)
    palette.setColor(QPalette.ColorRole.Link, link_qcolor)

    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText, muted_qcolor)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, muted_qcolor)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, muted_qcolor)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.PlaceholderText, muted_qcolor)
    return palette


def sync_native_dialog_titlebar(widget, theme_data=None) -> None:
    """Apply active theme caption/border/dark-mode colors to native Windows QDialog titlebars."""
    if sys.platform != "win32" or widget is None:
        return
    try:
        from PySide6.QtWidgets import QApplication, QDialog

        app = QApplication.instance()
        if app is not None and app.platformName().strip().lower() == "offscreen":
            return
        if os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen":
            return
        if not isinstance(widget, QDialog) or not widget.isWindow():
            return
        hwnd = int(widget.winId() or 0)
        if not hwnd:
            return

        resolved = theme_data
        if not isinstance(resolved, dict) and app is not None:
            raw_prop = app.property("ggu_theme")
            if isinstance(raw_prop, dict):
                resolved = raw_prop
        tokens = theme_palette_tokens(resolved)

        import ctypes
        from ctypes import wintypes

        dwmapi = ctypes.WinDLL("dwmapi")

        def _colorref(hex_str: str) -> int:
            c = QColor(hex_str)
            return (c.blue() << 16) | (c.green() << 8) | c.red()

        use_dark = wintypes.BOOL(0 if tokens["is_light"] else 1)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (Win11 / Win10 1903+)
            dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(use_dark), ctypes.sizeof(use_dark))

        caption_ref = wintypes.DWORD(_colorref(tokens["bg_card"]))
        text_ref = wintypes.DWORD(_colorref(tokens["text"]))
        border_ref = wintypes.DWORD(_colorref(tokens["border_strong"]))
        dwmapi.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(caption_ref), ctypes.sizeof(caption_ref))
        dwmapi.DwmSetWindowAttribute(hwnd, 36, ctypes.byref(text_ref), ctypes.sizeof(text_ref))
        dwmapi.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(border_ref), ctypes.sizeof(border_ref))
    except Exception:
        pass


_APPLYING_THEME_DEPTH = 0
_THEME_APPLY_GENERATION = 0


def is_applying_theme() -> bool:
    """Return ``True`` while ``apply_theme`` is actively batching Qt theme updates."""
    return _APPLYING_THEME_DEPTH > 0


def set_stylesheet_if_changed(target, stylesheet: str) -> bool:
    """Apply *stylesheet* to a QApplication or QWidget only when it actually differs."""
    if target is None:
        return False
    try:
        from shiboken6 import isValid as _is_qt_valid

        if not _is_qt_valid(target):
            return False
    except Exception:
        pass
    qss = str(stylesheet or "")
    current = target.property("_ggu_applied_qss")
    if current == qss and target.styleSheet() == qss:
        return False
    target.setProperty("_ggu_applied_qss", qss)
    target.setStyleSheet(qss)
    return True


def _theme_palette_signature(tokens: dict) -> str:
    return (
        f"{_THEME_APPLY_GENERATION}|{tokens['bg']}|{tokens['panel_bg']}|{tokens['surface_2']}|"
        f"{tokens['text']}|{tokens['muted']}|{tokens['border']}|{tokens['accent']}"
    )


def _set_palette_if_needed(widget, palette: QPalette, sig: str) -> None:
    if widget is None:
        return
    if widget.property("_ggu_palette_sig") == sig:
        return
    widget.setProperty("_ggu_palette_sig", sig)
    widget.setPalette(palette)


def sync_widget_tree_palettes(root, theme_data=None, *, _force: bool = False) -> None:
    """Propagate active theme palettes to hidden/popup widgets (combos, views, menus)."""
    if root is None or (_APPLYING_THEME_DEPTH > 0 and not _force):
        return

    from PySide6.QtWidgets import (
        QApplication,
        QComboBox,
        QDialog,
        QListView,
        QListWidget,
        QMenu,
        QMenuBar,
        QWidget,
    )

    app = QApplication.instance()
    resolved = theme_data
    if not isinstance(resolved, dict) and app is not None:
        raw_prop = app.property("ggu_theme")
        if isinstance(raw_prop, dict):
            resolved = raw_prop

    tokens = theme_palette_tokens(resolved)
    sig = _theme_palette_signature(tokens)
    control_sig = f"c:{sig}"
    popup_sig = f"p:{sig}"
    control_palette = _build_theme_palette(tokens)
    popup_palette = _build_theme_palette(
        tokens,
        base_color=tokens["panel_bg"],
        window_color=tokens["panel_bg"],
    )

    if isinstance(root, QApplication):
        for top in root.topLevelWidgets():
            sync_widget_tree_palettes(top, tokens)
        return

    if not isinstance(root, QWidget):
        return

    candidates = [root, *root.findChildren(QWidget)]
    synced_popup_views: set[int] = set()

    if isinstance(root, QDialog):
        _set_palette_if_needed(root, popup_palette, popup_sig)
        sync_native_dialog_titlebar(root, tokens)

    for widget in candidates:
        meta = widget.metaObject()
        class_name = meta.className() if meta is not None else ""
        if class_name == "QComboBoxPrivateContainer":
            _set_palette_if_needed(widget, popup_palette, popup_sig)

        if isinstance(widget, QComboBox):
            _set_palette_if_needed(widget, control_palette, control_sig)
            line_edit = widget.lineEdit()
            if line_edit is not None:
                _set_palette_if_needed(line_edit, control_palette, control_sig)
            view = widget.view()
            if view is not None:
                _set_palette_if_needed(view, popup_palette, popup_sig)
                synced_popup_views.add(id(view))
                viewport = view.viewport()
                if viewport is not None:
                    _set_palette_if_needed(viewport, popup_palette, popup_sig)
                    synced_popup_views.add(id(viewport))
                container = view.parentWidget()
                if container is not None and container is not widget:
                    _set_palette_if_needed(container, popup_palette, popup_sig)
        elif isinstance(widget, QMenu):
            _set_palette_if_needed(widget, popup_palette, popup_sig)
        elif isinstance(widget, QMenuBar):
            _set_palette_if_needed(widget, control_palette, control_sig)
        elif isinstance(widget, (QListView, QListWidget)) and id(widget) not in synced_popup_views:
            parent = widget.parentWidget()
            parent_cls = parent.metaObject().className() if parent is not None and parent.metaObject() is not None else ""
            use_popup = isinstance(parent, QComboBox) or parent_cls == "QComboBoxPrivateContainer"
            target_pal = popup_palette if use_popup else control_palette
            target_sig = popup_sig if use_popup else control_sig
            _set_palette_if_needed(widget, target_pal, target_sig)
            viewport = widget.viewport()
            if viewport is not None:
                _set_palette_if_needed(viewport, target_pal, target_sig)


class _ThemePopupSyncFilter(QObject):
    """Ensure dynamically opened combo popups, menus, and dialogs carry the active theme palette."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._syncing = False

    def eventFilter(self, watched, event):
        if self._syncing or _APPLYING_THEME_DEPTH > 0 or event is None:
            return False

        etype = event.type()
        if etype not in (QEvent.Type.Show, QEvent.Type.Polish, QEvent.Type.MouseButtonPress):
            return False

        from PySide6.QtWidgets import QAbstractItemView, QApplication, QComboBox, QDialog, QMenu

        cls_name = watched.metaObject().className() if hasattr(watched, "metaObject") and watched.metaObject() else ""
        should_sync = False
        if etype == QEvent.Type.MouseButtonPress:
            should_sync = isinstance(watched, QComboBox)
        elif isinstance(watched, (QComboBox, QMenu, QDialog)) or cls_name == "QComboBoxPrivateContainer":
            should_sync = True
        elif isinstance(watched, QAbstractItemView):
            win = watched.window()
            win_cls = win.metaObject().className() if win is not None and win.metaObject() is not None else ""
            should_sync = win_cls == "QComboBoxPrivateContainer"

        if should_sync:
            app = QApplication.instance()
            theme_data = app.property("ggu_theme") if app is not None else None
            self._syncing = True
            try:
                sync_widget_tree_palettes(watched, theme_data)
            finally:
                self._syncing = False

        return False


def _ensure_popup_sync_filter(application) -> None:
    if application is None:
        return
    if application.property("ggu_theme_popup_sync_filter") is None:
        filt = _ThemePopupSyncFilter(application)
        application.installEventFilter(filt)
        application.setProperty("ggu_theme_popup_sync_filter", filt)


def build_stylesheet(
    theme=None,
    base_font_size=BASE_FONT_SIZE,
    *,
    ui_family: str | None = None,
    mono_family: str | None = None,
) -> str:
    """Build the complete application QSS stylesheet from *theme*'s 13-token palette."""
    tokens = theme_palette_tokens(theme)
    colors = {key: tokens[key] for key, _label in THEME_COLOR_FIELDS}

    bg = tokens["bg"]
    sidebar_bg = tokens["sidebar_bg"]
    panel_bg = tokens["panel_bg"]
    surface_2 = tokens["surface_2"]
    input_bg = tokens["input_background"]
    surface_hover = tokens["surface_hover"]
    log_bg = tokens["log_background"]
    text = tokens["text"]
    muted = tokens["muted"]
    subtle = tokens["subtle"]
    border = tokens["border"]
    border_strong = tokens["border_strong"]
    accent = tokens["accent"]
    accent_hover = tokens["accent_hover"]
    accent_fg = tokens["accent_fg"]
    accent_soft = tokens["accent_soft"]
    accent_border = tokens["accent_border"]
    success_fg = tokens["success_fg"]
    warn = tokens["warn"]
    warning = warn
    warn_fg = tokens["warn_fg"]
    warn_hover = tokens["warn_hover"]
    danger = tokens["danger"]
    danger_border = tokens["danger_border"]
    danger_bg = tokens["danger_bg"]
    danger_hover_bg = tokens["danger_hover_bg"]
    media = tokens["media_background"]
    remux_bg = tokens["remux_bg"]
    remux_hover = tokens["remux_hover"]
    remux_border = tokens["remux_border"]
    remux_fg = tokens["remux_fg"]
    transcode_bg = tokens["transcode_bg"]
    transcode_hover = tokens["transcode_hover"]
    transcode_border = tokens["transcode_border"]
    transcode_fg = tokens["transcode_fg"]
    route_fill = tokens["route_fill"]

    fz = _font_size(base_font_size)
    fz_sm = max(MIN_FONT_SIZE, fz - 1)
    fz_md = min(MAX_FONT_SIZE + 2, fz + 2)
    fz_lg = min(MAX_FONT_SIZE + 4, fz + 6)

    resolved_ui_family = ui_family or get_ui_font_family()
    resolved_mono_family = mono_family or get_mono_font_family()

    from .icons import themed_svg_qss_path

    chevron_down_url = themed_svg_qss_path("chevron_down", theme=colors, color=text)
    down_arrow_image_rule = f"image: url({chevron_down_url});" if chevron_down_url else ""
    chevron_down_disabled_url = themed_svg_qss_path("chevron_down", theme=colors, color=muted)
    down_arrow_disabled_rule = f"image: url({chevron_down_disabled_url});" if chevron_down_disabled_url else ""
    checkbox_check_url = themed_svg_qss_path("checkbox_check", theme=colors, color=accent_fg)
    checkbox_check_image_rule = f"image: url({checkbox_check_url});" if checkbox_check_url else ""
    checkbox_disabled_url = themed_svg_qss_path("checkbox_check", theme=colors, color=muted)
    checkbox_disabled_image_rule = f"image: url({checkbox_disabled_url});" if checkbox_disabled_url else ""

    return f"""
        QMainWindow, QWidget {{
            background: {bg};
            color: {text};
            font-family: "{resolved_ui_family}", "Segoe UI Variable", "Segoe UI", sans-serif;
            font-size: {fz}pt;
        }}

        QWidget#RootShell[privateMode="true"] {{
            border: 1px solid rgba(155, 123, 255, 0.32);
        }}

        QFrame#PrivateTopHairline,
        QWidget#PrivateTopHairline {{
            background: qlineargradient(
                x1:0, y1:0, x2:1, y2:0,
                stop:0 rgba(155, 123, 255, 0.20),
                stop:0.5 #9b7bff,
                stop:1 rgba(155, 123, 255, 0.20)
            );
            border: none;
            min-height: 2px;
            max-height: 2px;
        }}

        QLabel {{
            background: transparent;
            color: {text};
        }}

        QFrame#panel,
        QFrame#UrlInputCard,
        QFrame#PreviewCard,
        QFrame#OptionsCard,
        QFrame#LowerDock {{
            background: {panel_bg};
            border: 1px solid {border};
            border-radius: 10px;
        }}

        QFrame#UrlInputCard[privateMode="true"],
        QFrame#PreviewCard[privateMode="true"],
        QFrame#LowerDock[privateMode="true"] {{
            border: 1px dashed #252138;
        }}

        QDialog {{
            background-color: {panel_bg};
            color: {text};
        }}

        QFrame#QueueLogDivider {{
            background: {border};
            border: none;
        }}

        QFrame#UrlInputCard[dragActive="true"] {{
            border: 1px solid {accent};
        }}

        QFrame#DrawerPanel {{
            background: {panel_bg};
            border-left: 1px solid {border_strong};
            border-radius: 0px;
        }}

        NavigationRail,
        QFrame#NavigationRail {{
            background: {sidebar_bg};
            border-right: 1px solid {border};
        }}

        TitleBar,
        QWidget#TitleBar,
        QFrame#TitleBar {{
            background: {sidebar_bg};
            border-bottom: 1px solid {border};
        }}

        QWidget#AppStatusBar,
        QFrame#AppStatusBar {{
            background: {sidebar_bg};
            border-top: 1px solid {border};
        }}

        QFrame#StatusReadyDot[privateMode="true"] {{
            background-color: #9b7bff;
            border-radius: 4px;
            border: none;
        }}

        QLabel#ClipboardIndicator {{
            background: {accent_soft};
            color: {text};
            border: 1px solid {accent_border};
            border-radius: 6px;
            padding: 2px 8px;
            font-size: {fz_sm}pt;
            font-weight: 600;
        }}

        QLabel#AdvancedCountPill,
        QLabel#BadgePill {{
            background: {accent};
            color: {accent_fg};
            border: none;
            border-radius: 8px;
            padding: 0 5px;
            font-size: {fz_sm}pt;
            font-weight: 700;
        }}

        QFrame#ClipboardToast {{
            background: {panel_bg};
            color: {text};
            border: 1px solid {border_strong};
            border-radius: 10px;
        }}

        QLabel#muted {{
            color: {muted};
            font-size: {fz_sm}pt;
            background: transparent;
        }}

        QLabel#subtle {{
            color: {subtle};
            font-size: {fz_sm}pt;
            background: transparent;
        }}

        QLabel#pageTitle {{
            color: {text};
            font-size: {fz_lg}pt;
            font-weight: 700;
            background: transparent;
        }}

        QLabel#sectionTitle {{
            color: {text};
            font-size: {fz_md}pt;
            font-weight: 600;
            background: transparent;
        }}

        QLabel#version {{
            color: {accent};
            font-size: {fz_sm}pt;
            font-weight: 700;
            padding-left: 10px;
            background: transparent;
        }}

        QLabel#success {{ color: {success_fg}; background: transparent; }}
        QLabel#warning {{ color: {warning}; background: transparent; }}
        QLabel#danger {{ color: {danger}; background: transparent; }}

        QLineEdit, QPlainTextEdit, QTextEdit, QSpinBox {{
            background: {surface_2};
            color: {text};
            border: 1px solid {border};
            border-radius: 8px;
            padding: 6px 10px;
            font-size: {fz}pt;
            selection-background-color: {accent};
            selection-color: {accent_fg};
        }}

        QComboBox {{
            background-color: {surface_2};
            color: {text};
            border: 1px solid {border};
            border-radius: 8px;
            padding: 6px 30px 6px 10px;
            min-height: 20px;
            font-size: {fz}pt;
            selection-background-color: {accent};
            selection-color: {accent_fg};
        }}

        QComboBox::drop-down {{
            subcontrol-origin: padding;
            subcontrol-position: center right;
            width: 28px;
            border: none;
            border-left: none;
            background: transparent;
            margin: 0px;
        }}

        QComboBox::down-arrow {{
            {down_arrow_image_rule}
            width: 12px;
            height: 12px;
            margin-right: 4px;
        }}

        TitleBar QComboBox#titleThemeCombo,
        QWidget#TitleBar QComboBox#titleThemeCombo,
        QComboBox#titleThemeCombo {{
            background-color: {surface_2};
            color: {text};
            border: 1px solid {border};
            border-radius: 6px;
            padding: 2px 28px 2px 10px;
            min-height: 20px;
            font-size: {fz_sm}pt;
        }}

        TitleBar QComboBox#titleThemeCombo:hover,
        QWidget#TitleBar QComboBox#titleThemeCombo:hover,
        QComboBox#titleThemeCombo:hover {{
            background-color: {surface_hover};
            border-color: {border_strong};
        }}

        TitleBar QComboBox#titleThemeCombo::drop-down,
        QWidget#TitleBar QComboBox#titleThemeCombo::drop-down,
        QComboBox#titleThemeCombo::drop-down {{
            subcontrol-origin: padding;
            subcontrol-position: center right;
            width: 28px;
            border: none;
            background: transparent;
            margin: 0px;
        }}

        TitleBar QComboBox#titleThemeCombo::down-arrow,
        QWidget#TitleBar QComboBox#titleThemeCombo::down-arrow,
        QComboBox#titleThemeCombo::down-arrow {{
            {down_arrow_image_rule}
            width: 12px;
            height: 12px;
            margin: 0px;
        }}

        QLineEdit:hover, QPlainTextEdit:hover, QTextEdit:hover, QComboBox:hover, QSpinBox:hover {{
            border-color: {border_strong};
        }}

        QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus, QComboBox:focus, QSpinBox:focus {{
            border-color: {accent};
        }}

        QLineEdit:disabled, QPlainTextEdit:disabled, QTextEdit:disabled, QComboBox:disabled, QSpinBox:disabled {{
            background-color: {bg};
            color: {muted};
            border-color: {border};
        }}

        QComboBox::down-arrow:disabled {{
            {down_arrow_disabled_rule}
        }}

        QLabel#previewImage {{
            background: {media};
            border: 1px solid {border};
            border-radius: 8px;
        }}

        QPlainTextEdit#UrlInput {{
            background: {surface_2};
            color: {text};
            border: 1px solid {border};
            border-radius: 8px;
            font-family: "{resolved_mono_family}", "Cascadia Mono", Consolas, monospace;
            font-size: {fz}pt;
        }}

        QPlainTextEdit#mailContent {{
            background: {media};
            color: {text};
            border: 1px solid {border};
            border-radius: 8px;
            font-family: "{resolved_mono_family}", "Cascadia Mono", Consolas, monospace;
            font-size: {fz_sm}pt;
        }}

        QPlainTextEdit#logBox,
        QPlainTextEdit#LogStream,
        QPlainTextEdit#DownloadPlanCliBox {{
            background: {log_bg};
            color: {text};
            border: 1px solid {border};
            border-radius: 8px;
            font-family: "{resolved_mono_family}", "Cascadia Mono", Consolas, monospace;
            font-size: {fz_sm}pt;
        }}

        QListWidget#DownloadPlanOverrides {{
            background: {surface_2};
            color: {text};
            border: 1px solid {border};
            border-radius: 8px;
            padding: 4px;
            font-size: {fz_sm}pt;
        }}

        QFrame#CommandPaletteFrame {{
            background: {panel_bg};
            border: 1px solid {border_strong};
            border-radius: 12px;
        }}

        QLineEdit#CommandPaletteSearch {{
            background: {surface_2};
            color: {text};
            border: 1px solid {border};
            border-radius: 8px;
            padding: 8px 10px;
            font-size: {fz_md}pt;
        }}

        QLineEdit#CommandPaletteSearch:focus {{
            border-color: {accent};
        }}

        QListWidget#CommandPaletteList {{
            background: {panel_bg};
            color: {text};
            border: none;
            outline: none;
        }}

        QTableWidget#PlaylistPickerTable {{
            background: {log_bg};
            color: {text};
            border: 1px solid {border};
            border-radius: 8px;
        }}

        QPushButton#PickPlaylistBtn {{
            padding: 4px 10px;
            min-height: 22px;
            font-size: {fz_sm}pt;
        }}

        QPushButton#DownloadPlanPill {{
            border-radius: 14px;
            padding: 4px 12px;
            font-size: {fz_sm}pt;
            font-weight: 600;
            min-height: 18px;
        }}

        QFrame#ModeSwitch,
        QFrame#ModeSwitchFrame,
        QFrame#DockTabBar,
        QFrame#DrawerTabBar {{
            background: {surface_2};
            border: 1px solid {border};
            border-radius: 8px;
        }}

        QLabel#PreviewSpecChip {{
            background-color: {surface_2};
            color: {text};
            border: 1px solid {border};
            border-radius: 6px;
            padding: 2px 8px;
            font-size: {fz_sm}pt;
            font-weight: 600;
        }}

        QFrame#OptionsCard QPushButton,
        QFrame#OptionsCard QToolButton {{
            min-height: 18px;
            padding: 4px 12px;
        }}

        QFrame#OptionsCard QPushButton#pillTab,
        QFrame#OptionsCard QToolButton#pillTab {{
            min-height: 18px;
            padding: 4px 8px;
        }}

        QFrame#OptionsCard QComboBox#PresetCombo {{
            min-height: 18px;
            padding: 4px 30px 4px 10px;
        }}

        QFrame#LowerDock QComboBox#AfterQueueCombo {{
            min-height: 18px;
            padding: 2px 18px 2px 6px;
        }}

        QFrame#LowerDock QComboBox#AfterQueueCombo::drop-down {{
            subcontrol-origin: padding;
            subcontrol-position: center right;
            width: 18px;
            border: none;
            background: transparent;
            margin: 0px;
        }}

        QFrame#LowerDock QComboBox#AfterQueueCombo::down-arrow {{
            {down_arrow_image_rule}
            width: 10px;
            height: 10px;
            margin: 0px;
        }}

        QPushButton#DownloadPlanPill[planMode="instant_remux"] {{
            background: {remux_bg};
            color: {remux_fg};
            border: 1px solid {remux_border};
        }}

        QPushButton#DownloadPlanPill[planMode="instant_remux"]:hover {{
            background: {remux_hover};
            color: {remux_fg};
            border: 1px solid {remux_border};
        }}

        QPushButton#DownloadPlanPill[planMode="transcode"] {{
            background: {transcode_bg};
            color: {transcode_fg};
            border: 1px solid {transcode_border};
        }}

        QPushButton#DownloadPlanPill[planMode="transcode"]:hover {{
            background: {transcode_hover};
            color: {transcode_fg};
            border: 1px solid {transcode_border};
        }}

        QPushButton, QToolButton {{
            background: {surface_2};
            color: {text};
            border: 1px solid {border};
            border-radius: 8px;
            padding: 6px 14px;
            font-size: {fz}pt;
            font-weight: 500;
            min-height: 24px;
        }}

        QPushButton:hover, QToolButton:hover {{
            background: {surface_hover};
            border-color: {border_strong};
        }}

        QPushButton:pressed, QToolButton:pressed {{
            background: {accent_hover};
            color: {accent_fg};
            border-color: {accent_hover};
        }}

        QPushButton#primary, QToolButton#primary {{
            background: {accent};
            border-color: {accent};
            color: {accent_fg};
            font-weight: 600;
        }}

        QPushButton#primary:hover, QToolButton#primary:hover {{
            background: {accent_hover};
            border-color: {accent_hover};
            color: {accent_fg};
        }}

        QPushButton#primary:disabled, QToolButton#primary:disabled {{
            background: {surface_2};
            color: {muted};
            border-color: {border};
        }}

        QPushButton#QueueRetryBtn[hasFailed="true"] {{
            background-color: {warn};
            color: {warn_fg};
            border: 1px solid {warn};
            font-weight: 600;
        }}

        QPushButton#QueueRetryBtn[hasFailed="true"]:hover {{
            background-color: {warn_hover};
            color: {warn_fg};
            border-color: {warn_hover};
        }}

        QPushButton#danger, QToolButton#danger {{
            background: {danger_bg};
            color: {danger};
            border: 1px solid {danger_border};
            border-radius: 8px;
            font-weight: 600;
        }}

        QPushButton#danger:hover, QToolButton#danger:hover {{
            background: {danger_hover_bg};
            border-color: {danger};
            color: {danger};
        }}

        QPushButton#pillTab, QToolButton#pillTab {{
            background: transparent;
            color: {muted};
            border: 1px solid transparent;
            border-radius: 8px;
            padding: 5px 12px;
            font-weight: 500;
        }}

        QPushButton#pillTab:hover, QToolButton#pillTab:hover {{
            background: {surface_hover};
            color: {text};
            border-color: {border};
        }}

        QPushButton#pillTab[active="true"],
        QToolButton#pillTab[active="true"],
        QPushButton#pillTab:checked,
        QToolButton#pillTab:checked {{
            background: {accent_soft};
            color: {text};
            border: 1px solid {accent_border};
            font-weight: 600;
        }}

        NavigationRail QPushButton,
        NavigationRail QToolButton,
        QFrame#NavigationRail QPushButton,
        QFrame#NavigationRail QToolButton {{
            background: transparent;
            color: {muted};
            border: 1px solid transparent;
            border-radius: 8px;
            padding: 7px 10px;
            text-align: left;
            font-weight: 500;
        }}

        NavigationRail QPushButton:hover,
        NavigationRail QToolButton:hover,
        QFrame#NavigationRail QPushButton:hover,
        QFrame#NavigationRail QToolButton:hover {{
            background: {surface_hover};
            color: {text};
        }}

        NavigationRail QPushButton[active="true"],
        NavigationRail QToolButton[active="true"],
        NavigationRail QPushButton:checked,
        NavigationRail QToolButton:checked,
        QFrame#NavigationRail QPushButton[active="true"],
        QFrame#NavigationRail QToolButton[active="true"],
        QFrame#NavigationRail QPushButton:checked,
        QFrame#NavigationRail QToolButton:checked {{
            background: {accent_soft};
            color: {text};
            border: 1px solid {accent_border};
            font-weight: 600;
        }}

        TitleBar QPushButton,
        TitleBar QToolButton,
        QWidget#TitleBar QPushButton,
        QWidget#TitleBar QToolButton {{
            background: transparent;
            color: {text};
            border: 1px solid transparent;
            border-radius: 6px;
            padding: 4px 8px;
            min-height: 20px;
        }}

        TitleBar QPushButton:hover,
        TitleBar QToolButton:hover,
        QWidget#TitleBar QPushButton:hover,
        QWidget#TitleBar QToolButton:hover {{
            background: {surface_hover};
            border-color: {border};
        }}

        TitleBar QToolButton#PrivateModePillBtn,
        QWidget#TitleBar QToolButton#PrivateModePillBtn,
        QToolButton#PrivateModePillBtn {{
            background: {surface_2};
            color: {muted};
            border: 1px solid {border};
            border-radius: 7px;
            padding: 0px 8px;
            min-height: 26px;
            max-height: 26px;
        }}

        TitleBar QToolButton#PrivateModePillBtn:hover,
        QWidget#TitleBar QToolButton#PrivateModePillBtn:hover,
        QToolButton#PrivateModePillBtn:hover {{
            background: {surface_hover};
            border-color: {border_strong};
            color: {text};
        }}

        TitleBar QToolButton#PrivateModePillBtn[privateMode="true"],
        QWidget#TitleBar QToolButton#PrivateModePillBtn[privateMode="true"],
        QToolButton#PrivateModePillBtn[privateMode="true"],
        QToolButton#PrivateModePillBtn:checked {{
            background: rgba(155, 123, 255, 0.22);
            border: 1px solid #9b7bff;
            color: #f3e8ff;
            font-weight: 600;
        }}

        TitleBar QToolButton#PrivateModePillBtn[privateMode="true"]:hover,
        QWidget#TitleBar QToolButton#PrivateModePillBtn[privateMode="true"]:hover,
        QToolButton#PrivateModePillBtn[privateMode="true"]:hover,
        QToolButton#PrivateModePillBtn:checked:hover {{
            background: rgba(155, 123, 255, 0.30);
            border-color: #b197ff;
            color: #f3e8ff;
        }}

        QPushButton:disabled, QToolButton:disabled {{
            background: {bg};
            color: {muted};
            border-color: {border};
        }}

        QProgressBar {{
            background: {surface_2};
            color: {text};
            border: 1px solid {border};
            border-radius: 6px;
            text-align: center;
            min-height: 14px;
            font-size: {fz_sm}pt;
        }}

        QProgressBar::chunk {{
            background: {accent};
            border-radius: 5px;
        }}

        QMenuBar {{
            background-color: {sidebar_bg};
            color: {text};
            font-size: {fz}pt;
            border-bottom: 1px solid {border};
        }}

        QMenuBar::item {{
            background-color: transparent;
            color: {text};
            padding: 5px 9px;
            border-radius: 6px;
        }}

        QMenuBar::item:selected,
        QMenuBar::item:pressed {{
            background-color: {surface_hover};
            color: {text};
        }}

        QMenu {{
            background-color: {panel_bg};
            color: {text};
            border: 1px solid {border_strong};
            border-radius: 8px;
            padding: 4px;
            font-size: {fz}pt;
        }}

        QMenu::item {{
            background-color: transparent;
            color: {text};
            padding: 6px 24px 6px 10px;
            border-radius: 6px;
        }}

        QMenu::item:selected {{
            background-color: {accent};
            color: {accent_fg};
        }}

        QMenu::item:disabled {{
            color: {muted};
            background-color: transparent;
        }}

        QMenu::separator {{
            height: 1px;
            background: {border};
            margin: 4px 8px;
        }}

        QGroupBox {{
            background: transparent;
            border: 1px solid {border};
            border-radius: 8px;
            margin-top: 12px;
            padding-top: 14px;
            font-weight: 600;
            color: {text};
            font-size: {fz}pt;
        }}

        QGroupBox::title {{
            subcontrol-origin: margin;
            subcontrol-position: top left;
            padding: 0 6px;
            color: {muted};
            font-size: {fz_sm}pt;
        }}

        QCheckBox, QRadioButton {{
            color: {text};
            spacing: 8px;
            background: transparent;
            padding: 4px 0;
            font-size: {fz}pt;
        }}

        QCheckBox:hover, QRadioButton:hover {{
            color: {accent};
        }}

        QCheckBox:disabled, QRadioButton:disabled {{
            color: {muted};
        }}

        QCheckBox::indicator {{
            width: 16px;
            height: 16px;
            border-radius: 4px;
        }}

        QCheckBox::indicator:unchecked {{
            border: 1.5px solid {border_strong};
            background-color: {surface_2};
        }}

        QCheckBox::indicator:unchecked:hover {{
            border: 1.5px solid {accent};
            background-color: {surface_hover};
        }}

        QCheckBox::indicator:checked {{
            border: 1.5px solid {accent};
            background-color: {accent};
            {checkbox_check_image_rule}
        }}

        QCheckBox::indicator:checked:hover {{
            border: 1.5px solid {accent_hover};
            background-color: {accent_hover};
            {checkbox_check_image_rule}
        }}

        QCheckBox::indicator:disabled {{
            border: 1.5px solid {border};
            background-color: {bg};
        }}

        QCheckBox::indicator:checked:disabled {{
            border: 1.5px solid {border};
            background-color: {border_strong};
            {checkbox_disabled_image_rule}
        }}

        QRadioButton::indicator {{
            width: 16px;
            height: 16px;
            border-radius: 8px;
        }}

        QRadioButton::indicator:unchecked {{
            border: 1.5px solid {border_strong};
            background-color: {surface_2};
        }}

        QRadioButton::indicator:unchecked:hover {{
            border: 1.5px solid {accent};
            background-color: {surface_hover};
        }}

        QRadioButton::indicator:checked {{
            border: 4.5px solid {accent};
            background-color: {accent_fg};
        }}

        QRadioButton::indicator:disabled {{
            border: 1.5px solid {border};
            background-color: {bg};
        }}

        QTabWidget::pane {{
            border: 1px solid {border};
            border-radius: 8px;
            background: {bg};
            top: -1px;
        }}

        QTabBar::tab {{
            background: {surface_2};
            color: {muted};
            border: 1px solid {border};
            padding: 7px 16px;
            font-weight: 500;
            border-top-left-radius: 8px;
            border-top-right-radius: 8px;
            margin-right: 4px;
            font-size: {fz}pt;
        }}

        QTabBar::tab:selected {{
            background: {panel_bg};
            color: {text};
            border-bottom: 2px solid {accent};
            font-weight: 600;
        }}

        QTabBar::tab:hover {{
            color: {text};
            background: {surface_hover};
            border-color: {border_strong};
        }}

        QTableWidget {{
            gridline-color: {border};
            border: 1px solid {border};
            border-radius: 8px;
            background: {log_bg};
            color: {text};
            selection-background-color: {accent};
            selection-color: {accent_fg};
            font-size: {fz}pt;
        }}

        QTableWidget::item:hover {{
            background: {surface_hover};
        }}

        QTableWidget QTableCornerButton::section {{
            background: {panel_bg};
            border: none;
            border-bottom: 1px solid {border};
            border-right: 1px solid {border};
        }}

        QHeaderView::section {{
            background: {panel_bg};
            color: {muted};
            padding: 6px;
            border: none;
            border-bottom: 1px solid {border};
            border-right: 1px solid {border};
            font-weight: 600;
            font-size: {fz_sm}pt;
        }}

        QScrollBar:vertical, QScrollBar:horizontal {{
            background: transparent;
            border: none;
        }}

        QScrollBar:vertical {{
            width: 7px;
            margin: 2px 0;
        }}

        QScrollBar:horizontal {{
            height: 7px;
            margin: 0 2px;
        }}

        QScrollBar::handle:vertical, QScrollBar::handle:horizontal {{
            background: {border_strong};
            border-radius: 3px;
            min-height: 24px;
            min-width: 24px;
        }}

        QScrollBar::handle:hover {{
            background: {muted};
        }}

        QScrollBar::add-line, QScrollBar::sub-line,
        QScrollBar::add-page, QScrollBar::sub-page {{
            background: transparent;
            border: none;
        }}

        QToolTip {{
            background: {panel_bg};
            color: {text};
            border: 1px solid {border_strong};
            border-radius: 6px;
            padding: 6px;
            font-size: {fz_sm}pt;
        }}

        QComboBoxPrivateContainer,
        QComboBox QAbstractItemView,
        QComboBox QListView {{
            background-color: {panel_bg};
            color: {text};
            border: 1px solid {border_strong};
            border-radius: 8px;
            padding: 4px;
            outline: none;
            selection-background-color: {accent};
            selection-color: {accent_fg};
        }}

        QComboBox QAbstractItemView::item,
        QComboBox QListView::item {{
            min-height: 28px;
            padding: 5px 10px;
            border-radius: 6px;
            color: {text};
            background: transparent;
        }}

        QComboBox QAbstractItemView::item:hover,
        QComboBox QListView::item:hover {{
            background-color: {surface_hover};
            color: {text};
        }}

        QComboBox QAbstractItemView::item:selected,
        QComboBox QListView::item:selected {{
            background-color: {accent};
            color: {accent_fg};
        }}

        QComboBox QAbstractItemView::item:disabled,
        QComboBox QListView::item:disabled {{
            color: {muted};
            background: transparent;
        }}

        QFrame#ConverterInputCard,
        QFrame#ConverterTargetCard,
        QFrame#QuickPreviewCard,
        QFrame#ConverterBottomCard {{
            background: {panel_bg};
            border: 1px solid {border};
            border-radius: 12px;
        }}

        QFrame#ConverterInputCard[privateMode="true"],
        QFrame#ConverterTargetCard[privateMode="true"],
        QFrame#QuickPreviewCard[privateMode="true"],
        QFrame#ConverterBottomCard[privateMode="true"] {{
            border: 1px dashed #252138;
        }}

        QFrame#ConverterDropZone {{
            background: {input_bg};
            border: 1.5px dashed {border_strong};
            border-radius: 10px;
        }}

        QFrame#ConverterDropZone:hover {{
            border-color: {accent};
            background-color: {surface_hover};
        }}

        QFrame#ConverterDropZone[dragActive="true"] {{
            border: 1.5px dashed {accent};
            background-color: {accent_soft};
        }}

        QFrame#ConverterFileRow {{
            background: {surface_2};
            border: 1px solid {border};
            border-radius: 9px;
        }}

        QFrame#ConverterFileRow:hover {{
            background: {surface_hover};
            border-color: {border_strong};
        }}

        QFrame#ConverterFileRow[selected="true"] {{
            border: 1px solid {accent};
            background-color: {accent_soft};
        }}

        QLabel#ConverterExtPill {{
            background-color: {accent_soft};
            color: {text};
            border: 1px solid {accent_border};
            border-radius: 6px;
            padding: 2px 7px;
            font-family: "{resolved_mono_family}", "Cascadia Mono", Consolas, monospace;
            font-size: {fz_sm}pt;
            font-weight: 700;
        }}

        QFrame#QuickPreviewBox {{
            background: {input_bg};
            border: 1px solid {border};
            border-radius: 10px;
        }}

        QFrame#QuickPreviewHeader {{
            background: transparent;
            border: none;
            border-bottom: 1px solid {border};
        }}

        QFrame#QuickPreviewVisual {{
            background: {surface_2};
            border: 1px solid {border};
            border-radius: 8px;
        }}

        QLabel#ConverterPreviewChip {{
            background-color: {panel_bg};
            color: {text};
            border: 1px solid {border};
            border-radius: 6px;
            padding: 2px 8px;
            font-size: {fz_sm}pt;
            font-weight: 600;
        }}

        QLabel#QuickPreviewLatencyBadge {{
            background-color: {remux_bg};
            color: {remux_fg};
            border: 1px solid {remux_border};
            border-radius: 6px;
            padding: 2px 8px;
            font-size: {fz_sm}pt;
            font-weight: 600;
        }}

        QLabel#QuickPreviewLatencyBadge[state="idle"] {{
            background-color: {panel_bg};
            color: {muted};
            border: 1px solid {border};
        }}

        QLabel#ConverterDeviceBadge {{
            background-color: {accent_soft};
            color: {text};
            border: 1px solid {accent_border};
            border-radius: 6px;
            padding: 2px 8px;
            font-size: {fz_sm}pt;
            font-weight: 600;
        }}

        QLabel#ConverterDeviceBadge[hw="true"] {{
            background-color: {remux_bg};
            color: {remux_fg};
            border: 1px solid {remux_border};
        }}

        QFrame#ConverterRouteBanner {{
            background: {route_fill};
            border: 1px solid {border_strong};
            border-radius: 10px;
        }}

        QFrame#ConverterCatTabBar {{
            background: {surface_2};
            border: 1px solid {border};
            border-radius: 8px;
            padding: 2px;
        }}

        QPushButton#ConverterCatPill,
        QToolButton#ConverterCatPill {{
            background: {surface_2};
            color: {muted};
            border: 1px solid {border};
            border-radius: 11px;
            padding: 2px 9px;
            font-size: {fz_sm}pt;
            font-weight: 500;
            min-height: 18px;
        }}

        QFrame#ConverterCatTabBar QPushButton#ConverterCatPill,
        QFrame#ConverterCatTabBar QToolButton#ConverterCatPill {{
            background: transparent;
            color: {muted};
            border: 1px solid transparent;
            border-radius: 6px;
            padding: 2px 9px;
            font-size: {fz_sm}pt;
            font-weight: 500;
            min-height: 18px;
        }}

        QPushButton#ConverterCatPill:hover,
        QToolButton#ConverterCatPill:hover,
        QFrame#ConverterCatTabBar QPushButton#ConverterCatPill:hover,
        QFrame#ConverterCatTabBar QToolButton#ConverterCatPill:hover {{
            background: {surface_hover};
            color: {text};
            border-color: {border};
        }}

        QPushButton#ConverterCatPill[active="true"],
        QToolButton#ConverterCatPill[active="true"],
        QPushButton#ConverterCatPill:checked,
        QToolButton#ConverterCatPill:checked,
        QFrame#ConverterCatTabBar QPushButton#ConverterCatPill[active="true"],
        QFrame#ConverterCatTabBar QToolButton#ConverterCatPill[active="true"],
        QFrame#ConverterCatTabBar QPushButton#ConverterCatPill:checked,
        QFrame#ConverterCatTabBar QToolButton#ConverterCatPill:checked {{
            background: {accent};
            color: {accent_fg};
            border: 1px solid {accent};
            font-weight: 600;
        }}

        QPushButton#ConverterCatPill[active="true"]:hover,
        QToolButton#ConverterCatPill[active="true"]:hover,
        QPushButton#ConverterCatPill:checked:hover,
        QToolButton#ConverterCatPill:checked:hover,
        QFrame#ConverterCatTabBar QPushButton#ConverterCatPill[active="true"]:hover,
        QFrame#ConverterCatTabBar QToolButton#ConverterCatPill[active="true"]:hover,
        QFrame#ConverterCatTabBar QPushButton#ConverterCatPill:checked:hover,
        QFrame#ConverterCatTabBar QToolButton#ConverterCatPill:checked:hover {{
            background: {accent_hover};
            color: {accent_fg};
            border-color: {accent_hover};
        }}

        QToolButton#ConverterFormatTile,
        QPushButton#ConverterFormatTile {{
            background: {surface_2};
            color: {text};
            border: 1px solid {border};
            border-radius: 7px;
            padding: 4px 6px;
            font-family: "{resolved_mono_family}", "Cascadia Mono", Consolas, monospace;
            font-size: {fz_sm}pt;
            font-weight: 600;
            min-height: 20px;
            text-align: center;
        }}

        QToolButton#ConverterFormatTile:hover,
        QPushButton#ConverterFormatTile:hover {{
            background: {surface_hover};
            border-color: {border_strong};
            color: {text};
        }}

        QToolButton#ConverterFormatTile[selected="true"],
        QPushButton#ConverterFormatTile[selected="true"],
        QToolButton#ConverterFormatTile:checked,
        QPushButton#ConverterFormatTile:checked {{
            background-color: {accent_soft};
            color: {text};
            border: 1.5px solid {accent};
            font-weight: 700;
        }}

        QToolButton#ConverterFormatTile:disabled,
        QPushButton#ConverterFormatTile:disabled {{
            background: {bg};
            color: {subtle};
            border-color: {border};
        }}

        QLineEdit#ConverterFormatSearch {{
            background: {surface_2};
            color: {text};
            border: 1px solid {border};
            border-radius: 7px;
            padding: 3px 10px;
            min-height: 20px;
            font-size: {fz_sm}pt;
        }}

        QLineEdit#ConverterFormatSearch:hover {{
            border-color: {border_strong};
        }}

        QLineEdit#ConverterFormatSearch:focus {{
            border-color: {accent};
        }}

        QPushButton#ConverterCompactBtn,
        QToolButton#ConverterCompactBtn {{
            background: {surface_2};
            color: {text};
            border: 1px solid {border};
            border-radius: 7px;
            padding: 3px 10px;
            min-height: 20px;
            font-size: {fz_sm}pt;
            font-weight: 500;
        }}

        QPushButton#ConverterCompactBtn:hover,
        QToolButton#ConverterCompactBtn:hover {{
            background: {surface_hover};
            border-color: {border_strong};
        }}

        QFrame#ConverterInputCard QListView,
        QFrame#ConverterInputCard QListWidget,
        QFrame#QuickPreviewCard QListView,
        QFrame#QuickPreviewCard QListWidget,
        QFrame#ConverterBottomCard QListView,
        QFrame#ConverterBottomCard QListWidget {{
            background: {surface_2};
            color: {text};
            border: 1px solid {border};
            border-radius: 8px;
            padding: 4px;
            outline: none;
        }}

        QFrame#ConverterInputCard QListView::item,
        QFrame#ConverterInputCard QListWidget::item,
        QFrame#QuickPreviewCard QListView::item,
        QFrame#QuickPreviewCard QListWidget::item,
        QFrame#ConverterBottomCard QListView::item,
        QFrame#ConverterBottomCard QListWidget::item {{
            border-radius: 6px;
            padding: 4px 8px;
            color: {text};
            background: transparent;
        }}

        QFrame#ConverterInputCard QListView::item:hover,
        QFrame#ConverterInputCard QListWidget::item:hover,
        QFrame#QuickPreviewCard QListView::item:hover,
        QFrame#QuickPreviewCard QListWidget::item:hover,
        QFrame#ConverterBottomCard QListView::item:hover,
        QFrame#ConverterBottomCard QListWidget::item:hover {{
            background: {surface_hover};
            color: {text};
        }}

        QFrame#ConverterInputCard QListView::item:selected,
        QFrame#ConverterInputCard QListWidget::item:selected,
        QFrame#QuickPreviewCard QListView::item:selected,
        QFrame#QuickPreviewCard QListWidget::item:selected,
        QFrame#ConverterBottomCard QListView::item:selected,
        QFrame#ConverterBottomCard QListWidget::item:selected {{
            background-color: {accent_soft};
            color: {text};
        }}

        QFrame#ConverterInputCard QComboBox,
        QFrame#ConverterTargetCard QComboBox,
        QFrame#QuickPreviewCard QComboBox,
        QFrame#ConverterBottomCard QComboBox,
        QComboBox#ConverterDeviceCombo,
        QComboBox#ConverterEngineCombo,
        QComboBox#ConverterDestCombo {{
            background-color: {surface_2};
            color: {text};
            border: 1px solid {border};
            border-radius: 8px;
            min-height: 18px;
            padding: 4px 28px 4px 10px;
            font-size: {fz_sm}pt;
        }}

        QFrame#ConverterInputCard QComboBox:hover,
        QFrame#ConverterTargetCard QComboBox:hover,
        QFrame#QuickPreviewCard QComboBox:hover,
        QFrame#ConverterBottomCard QComboBox:hover,
        QComboBox#ConverterDeviceCombo:hover,
        QComboBox#ConverterEngineCombo:hover,
        QComboBox#ConverterDestCombo:hover {{
            border-color: {border_strong};
        }}

        QFrame#ConverterInputCard QComboBox:focus,
        QFrame#ConverterTargetCard QComboBox:focus,
        QFrame#QuickPreviewCard QComboBox:focus,
        QFrame#ConverterBottomCard QComboBox:focus,
        QComboBox#ConverterDeviceCombo:focus,
        QComboBox#ConverterEngineCombo:focus,
        QComboBox#ConverterDestCombo:focus {{
            border-color: {accent};
        }}

        QFrame#ConverterInputCard QComboBox::drop-down,
        QFrame#ConverterTargetCard QComboBox::drop-down,
        QFrame#QuickPreviewCard QComboBox::drop-down,
        QFrame#ConverterBottomCard QComboBox::drop-down,
        QComboBox#ConverterDeviceCombo::drop-down,
        QComboBox#ConverterEngineCombo::drop-down,
        QComboBox#ConverterDestCombo::drop-down {{
            subcontrol-origin: padding;
            subcontrol-position: center right;
            width: 26px;
            border: none;
            background: transparent;
            margin: 0px;
        }}

        QFrame#ConverterInputCard QComboBox::down-arrow,
        QFrame#ConverterTargetCard QComboBox::down-arrow,
        QFrame#QuickPreviewCard QComboBox::down-arrow,
        QFrame#ConverterBottomCard QComboBox::down-arrow,
        QComboBox#ConverterDeviceCombo::down-arrow,
        QComboBox#ConverterEngineCombo::down-arrow,
        QComboBox#ConverterDestCombo::down-arrow {{
            {down_arrow_image_rule}
            width: 12px;
            height: 12px;
            margin: 0px;
        }}

        QFrame#ConverterBottomCard QTableWidget#ConverterQueueTable {{
            background: {log_bg};
            color: {text};
            border: 1px solid {border};
            border-radius: 8px;
            gridline-color: {border};
        }}

        QFrame#ConverterBottomCard QPlainTextEdit#ConverterLogBox {{
            background: {log_bg};
            color: {text};
            border: 1px solid {border};
            border-radius: 8px;
            font-family: "{resolved_mono_family}", "Cascadia Mono", Consolas, monospace;
            font-size: {fz_sm}pt;
        }}

        /* --- Plugins Page (Windhawk-style) & Storage/Dependencies --- */
        QFrame#PluginsHeaderBar {{
            background: {panel_bg};
            border: 1px solid {border};
            border-radius: 10px;
        }}

        QFrame#PluginsTabBar {{
            background: {surface_2};
            border: 1px solid {border};
            border-radius: 8px;
            padding: 2px;
        }}

        QFrame#PluginCard {{
            background: {panel_bg};
            border: 1px solid {border};
            border-radius: 10px;
        }}

        QFrame#PluginCard:hover {{
            border-color: {border_strong};
        }}

        QFrame#PluginDetailsCard {{
            background: {panel_bg};
            border: 1px solid {border};
            border-radius: 10px;
        }}

        QLabel#PluginCardTitle {{
            color: {text};
            font-weight: 700;
            font-size: {fz_md}pt;
            background: transparent;
        }}

        QLabel#PluginCardMeta {{
            color: {muted};
            font-size: {fz_sm}pt;
            background: transparent;
        }}

        QLabel#PluginCardDesc {{
            color: {text};
            font-size: {fz_sm}pt;
            background: transparent;
        }}

        QLabel#PluginPill {{
            border-radius: 9px;
            padding: 2px 8px;
            font-size: {fz_sm}pt;
            font-weight: 600;
            border: 1px solid {border};
            background: {surface_2};
            color: {text};
        }}

        QLabel#PluginPill[pillKind="official"] {{
            background: {accent_soft};
            border: 1px solid {accent_border};
            color: {text};
        }}

        QLabel#PluginPill[pillKind="community"] {{
            background: {surface_2};
            border: 1px solid {border_strong};
            color: {muted};
        }}

        QLabel#PluginPill[pillKind="builtin"] {{
            background: {surface_2};
            border: 1px solid {border};
            color: {text};
        }}

        QLabel#PluginPill[pillKind="installed"] {{
            background: {remux_bg};
            border: 1px solid {remux_border};
            color: {remux_fg};
        }}

        QLabel#PluginPill[pillKind="danger"] {{
            background: {danger_bg};
            border: 1px solid {danger_border};
            color: {danger};
        }}

        QLabel#PluginPill[pillKind="warning"] {{
            background: {transcode_bg};
            border: 1px solid {transcode_border};
            color: {transcode_fg};
        }}

        QLabel#CapabilityPill {{
            background: {surface_2};
            border: 1px solid {border};
            border-radius: 6px;
            padding: 3px 8px;
            color: {text};
            font-size: {fz_sm}pt;
            font-weight: 500;
        }}

        QFrame#PluginErrorBanner {{
            background: {danger_bg};
            border: 1px solid {danger_border};
            border-radius: 8px;
        }}

        QLabel#PluginErrorTitle {{
            color: {danger};
            font-weight: 700;
            background: transparent;
        }}

        QPlainTextEdit#PluginErrorTrace {{
            background: {log_bg};
            color: {text};
            border: 1px solid {danger_border};
            border-radius: 6px;
            font-family: "{resolved_mono_family}", "Cascadia Mono", Consolas, monospace;
            font-size: {fz_sm}pt;
        }}

        QProgressBar#PluginInstallProgress {{
            background: {surface_2};
            border: 1px solid {border};
            border-radius: 3px;
            min-height: 6px;
            max-height: 6px;
        }}

        QProgressBar#PluginInstallProgress::chunk {{
            background: {accent};
            border-radius: 3px;
        }}

        QPushButton#PluginDangerBtn {{
            background: {danger_bg};
            color: {danger};
            border: 1px solid {danger_border};
            border-radius: 8px;
            padding: 5px 12px;
            font-weight: 600;
        }}

        QPushButton#PluginDangerBtn:hover {{
            background: {danger_hover_bg};
        }}

        QTableWidget#StorageDepsTable {{
            background: {log_bg};
            color: {text};
            border: 1px solid {border};
            border-radius: 8px;
            gridline-color: {border};
            font-size: {fz_sm}pt;
        }}
        """


def _refresh_widget_tree_theme(widget, colors: dict[str, str]) -> None:
    """Invoke ``refresh_theme`` (or ``_apply_theme_styles``) once per theme-aware subtree."""
    if widget is None:
        return
    refresh = getattr(widget, "refresh_theme", None)
    if callable(refresh):
        try:
            refresh(colors)
        except TypeError:
            refresh()
        return
    apply_styles = getattr(widget, "_apply_theme_styles", None)
    if callable(apply_styles):
        try:
            apply_styles(colors)
        except TypeError:
            apply_styles()
        return
    for child in widget.children():
        if hasattr(child, "findChildren"):
            _refresh_widget_tree_theme(child, colors)


def apply_theme(
    application,
    theme=None,
    base_font_size=BASE_FONT_SIZE,
    *,
    ui_family: str | None = None,
    _refresh_widgets: bool = True,
    _skip_refresh_widgets=(),
):
    """Apply palette, flat minimal stylesheet, and bundled font policy."""
    ensure_app_fonts_loaded(application)
    tokens = theme_palette_tokens(theme)
    colors = {key: tokens[key] for key, _label in THEME_COLOR_FIELDS}

    global _APPLYING_THEME_DEPTH, _THEME_APPLY_GENERATION
    palette = _build_theme_palette(tokens)
    _THEME_APPLY_GENERATION += 1

    try:
        from shiboken6 import isValid as _is_qt_valid
    except Exception:
        def _is_qt_valid(_obj) -> bool:
            return True

    top_widgets = [w for w in application.topLevelWidgets() if _is_qt_valid(w)]
    saved_updates: list[tuple[object, bool]] = []
    for top_widget in top_widgets:
        if hasattr(top_widget, "updatesEnabled") and hasattr(top_widget, "setUpdatesEnabled"):
            try:
                was_enabled = bool(top_widget.updatesEnabled())
                saved_updates.append((top_widget, was_enabled))
                if was_enabled:
                    top_widget.setUpdatesEnabled(False)
            except RuntimeError:
                pass

    _APPLYING_THEME_DEPTH += 1
    try:
        app_pal_sig = _theme_palette_signature(tokens).split("|", 1)[1]
        if application.property("_ggu_app_palette_sig") != app_pal_sig:
            application.setProperty("_ggu_app_palette_sig", app_pal_sig)
            application.setPalette(palette)
        application.setProperty("ggu_theme", deepcopy(colors))
        _ensure_popup_sync_filter(application)

        fz = _font_size(base_font_size)
        font = application.font()
        resolved_ui_family = ui_family or get_ui_font_family(font.family())
        mono_family = get_mono_font_family()
        if font.family() != resolved_ui_family or font.pointSize() != fz:
            font.setFamily(resolved_ui_family)
            font.setPointSize(fz)
            application.setFont(font)

        qss = build_stylesheet(
            colors,
            base_font_size=fz,
            ui_family=resolved_ui_family,
            mono_family=mono_family,
        )
        set_stylesheet_if_changed(application, qss)

        for top_widget in top_widgets:
            if _is_qt_valid(top_widget):
                sync_widget_tree_palettes(top_widget, colors, _force=True)
    finally:
        _APPLYING_THEME_DEPTH = max(0, _APPLYING_THEME_DEPTH - 1)
        try:
            if _refresh_widgets:
                skip_ids = {id(w) for w in _skip_refresh_widgets}
                for top_widget in top_widgets:
                    if _is_qt_valid(top_widget) and id(top_widget) not in skip_ids:
                        _refresh_widget_tree_theme(top_widget, colors)
        finally:
            for top_widget, was_enabled in saved_updates:
                if was_enabled and _is_qt_valid(top_widget):
                    try:
                        top_widget.setUpdatesEnabled(True)
                    except RuntimeError:
                        pass


def apply_dark_theme(application, base_font_size=BASE_FONT_SIZE):
    """Backward-compatible entry point for the balanced dark default theme."""
    apply_theme(application, DEFAULT_THEME, base_font_size)
