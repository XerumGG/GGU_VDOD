"""Shared Qt theme, bundled font loading, and typography policy for GGU_VDOD.

The theme system is intentionally semantic: widgets consume roles such as
bg/sidebar_bg/panel_bg/surface_2/text/accent instead of hard-coded colors.
This keeps every page, dialog, drawer, and control visually consistent when
the user switches themes.
"""

from copy import deepcopy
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
    "window_background": "#000000",
    "panel_background": "#000000",
    "input_background": "#08030356",
    "log_background": "#0f1116",
    "text": "#ffffff",
    "muted_text": "#939597",
    "border": "#303540",
    "accent": "#676767",
    "accent_hover": "#2b2a2aff",
    "accent_text": "#ffffff",
    "success": "#70d6a0",
    "warning": "#efc77c",
    "media_background": "#101014",
}

THEME_PRESETS = {
    # Balanced everyday dark theme.  This is the recommended default.
    "Dark": DEFAULT_THEME,
    # Clean light theme.  Slightly warm neutrals prevent the starkness of
    # pure white while retaining strong text contrast.
    "White": {
        **DEFAULT_THEME,
        "window_background": "#ffffff",
        "panel_background": "#ffffff",
        "input_background": "#eff5f5",
        "log_background": "#f5f5f699",
        "text": "#0F0E0E",
        "muted_text": "#333334",
        "border": "#abafb7",
        "accent": "#565758",
        "accent_hover": "#2a2a2b",
        "accent_text": "#ffffff",
        "success": "#1D2A24",
        "warning": "#9a6d00",
        "media_background": "#AEAEB0",
    },
    # Low-saturation dark grey for long sessions / reduced visual fatigue.
    "Grey": {
        **DEFAULT_THEME,
        "window_background": "#191a1d",
        "panel_background": "#191a1d",
        "input_background": "#282a2e",
        "log_background": "#151619",
        "text": "#c2c4cd",
        "muted_text": "#96989e",
        "border": "#36383d",
        "accent": "#a7a9ad",
        "accent_hover": "#e3e6eb",
        "accent_text": "#17181b",
        "success": "#56ce8c",
        "warning": "#efc77c",
    },
    # Softer light-grey theme with stronger surface separation and readability.
    "Light Grey": {
        **DEFAULT_THEME,
        "window_background": "#d6d6d7",
        "panel_background": "#d6d6d7",
        "input_background": "#e2e6eb",
        "log_background": "#e8ebef",
        "text": "#17191c",
        "muted_text": "#4f565f",
        "border": "#aeb5bd",
        "accent": "#4b5563",
        "accent_hover": "#303844",
        "accent_text": "#ffffff",
        "success": "#1b5e3a",
        "warning": "#8a5a00",
    },
    "Orange": {
        **DEFAULT_THEME,
        "accent": "#f2a35a",
        "accent_hover": "#dc8740",
        "accent_text": "#21170e",
    },
    "Yellow": {
        **DEFAULT_THEME,
        "window_background": "#171717",
        "panel_background": "#1e1e1e",
        "input_background": "#282820",
        "log_background": "#121212",
        "text": "#f2f2ee",
        "muted_text": "#b8b8a8",
        "border": "#4a4938",
        "accent": "#f6c945",
        "accent_hover": "#d9aa24",
        "accent_text": "#17130a",
        "success": "#72d39a",
        "warning": "#f0b429",
        "media_background": "#1a1a17",
    },
    "Midnight Blue": {
        **DEFAULT_THEME,
        "window_background": "#020B1C",
        "panel_background": "#020B1C",
        "input_background": "#202c43",
        "log_background": "#0c1220",
        "text": "#e7edf8",
        "muted_text": "#9ba8bc",
        "border": "#34425a",
        "accent": "#79a8ff",
        "accent_hover": "#456bb3",
        "accent_text": "#0d1628",
        "success": "#6ce8a8",
        "warning": "#8f81e8",
    },
    "Soft Rose": {
        **DEFAULT_THEME,
        "window_background": "#271D22",
        "panel_background": "#271D22",
        "input_background": "#513944",
        "log_background": "#301824",
        "text": "#f0e7ea",
        "muted_text": "#b39da4",
        "border": "#46343b",
        "accent": "#e7a0b5",
        "accent_hover": "#dc5983",
        "accent_text": "#26151c",
        "success": "#80e5a8",
        "warning": "#f79efa",
        "media_background": "#301128",
    },
    "Purple": {
        **DEFAULT_THEME,
        "window_background": "#1d1928",
        "panel_background": "#1d1928",
        "input_background": "#272033",
        "log_background": "#1c1129",
        "text": "#eeeaf7",
        "muted_text": "#9288ab",
        "border": "#393047",
        "accent": "#b79cff",
        "accent_hover": "#765bc1",
        "accent_text": "#17111f",
        "success": "#7ee8a7",
        "warning": "#be90f3",
        "media_background": "#210a2b",
    },
    "Natural Green": {
        **DEFAULT_THEME,
        "window_background": "#101613",
        "panel_background": "#101613",
        "input_background": "#1d2720",
        "log_background": "#04130a",
        "text": "#dcefe2",
        "muted_text": "#91ab98",
        "border": "#30483a",
        "accent": "#5bd48a",
        "accent_hover": "#2c814e",
        "accent_text": "#0c1a11",
        "success": "#7ee8a7",
        "warning": "#d8c17b",
        "media_background": "#0a1a0d",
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


def theme_palette_tokens(theme=None):
    """Return normalized theme colors plus derived surface, status, and uppercase tokens."""
    colors = normalize_theme(theme)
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

    if bg != panel_bg:
        sidebar_bg = _blend_hex(bg, panel_bg, 0.5)
    else:
        sidebar_bg = _blend_hex(bg, "#000000" if is_light else "#ffffff", 0.04)

    surface_hover = _blend_hex(surface_2, text, 0.07 if is_light else 0.10)
    border_strong = _blend_hex(border, text, 0.30 if is_light else 0.24)
    subtle = _blend_hex(muted, bg, 0.35)

    danger = "#b71c1c" if is_light else "#ff6b6b"
    danger_border = "#b71c1c" if is_light else "#e5484d"
    danger_bg = "#fdecea" if is_light else "#4a1c1c"
    danger_hover_bg = "rgba(183, 28, 28, 0.12)" if is_light else "rgba(229, 72, 77, 0.18)"

    accent_soft = _rgba_string(accent, 0.14)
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

    remux_bg = "rgba(16, 185, 129, 0.12)" if is_light else "rgba(16, 185, 129, 0.16)"
    remux_hover = "rgba(16, 185, 129, 0.22)" if is_light else "rgba(16, 185, 129, 0.26)"
    remux_border = "rgba(16, 185, 129, 0.45)"
    remux_fg = "#065f46" if is_light else "#34d399"
    transcode_bg = "rgba(245, 158, 11, 0.12)" if is_light else "rgba(245, 158, 11, 0.16)"
    transcode_hover = "rgba(245, 158, 11, 0.22)" if is_light else "rgba(245, 158, 11, 0.26)"
    transcode_border = "rgba(245, 158, 11, 0.45)"
    transcode_fg = "#92400e" if is_light else "#fbbf24"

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
        "info_hover_bg": "rgba(13, 71, 161, 0.12)" if is_light else "rgba(108, 180, 255, 0.18)",
        "link": "#0d47a1" if is_light else info,
        "bg": bg,
        "sidebar_bg": sidebar_bg,
        "panel_bg": panel_bg,
        "surface_2": surface_2,
        "surface_hover": surface_hover,
        "border_strong": border_strong,
        "muted": muted,
        "subtle": subtle,
        "accent_fg": accent_fg,
        "accent_soft": accent_soft,
        "accent_soft_hex": accent_soft_hex,
        "danger_soft": danger_soft,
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
            "ACCENT_SOFT_HEX": accent_soft_hex,
            "SUCCESS": success,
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


def sync_widget_tree_palettes(root, theme_data=None) -> None:
    """Propagate active theme palettes to hidden/popup widgets (combos, views, menus)."""
    if root is None:
        return

    from PySide6.QtWidgets import (
        QApplication,
        QComboBox,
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

    for widget in candidates:
        meta = widget.metaObject()
        class_name = meta.className() if meta is not None else ""
        if class_name == "QComboBoxPrivateContainer":
            widget.setPalette(popup_palette)

        if isinstance(widget, QComboBox):
            widget.setPalette(control_palette)
            line_edit = widget.lineEdit()
            if line_edit is not None:
                line_edit.setPalette(control_palette)
            view = widget.view()
            if view is not None:
                view.setPalette(popup_palette)
                synced_popup_views.add(id(view))
                viewport = view.viewport()
                if viewport is not None:
                    viewport.setPalette(popup_palette)
                    synced_popup_views.add(id(viewport))
                container = view.parentWidget()
                if container is not None and container is not widget:
                    container.setPalette(popup_palette)
        elif isinstance(widget, QMenu):
            widget.setPalette(popup_palette)
        elif isinstance(widget, QMenuBar):
            widget.setPalette(control_palette)
        elif isinstance(widget, (QListView, QListWidget)) and id(widget) not in synced_popup_views:
            parent = widget.parentWidget()
            parent_cls = parent.metaObject().className() if parent is not None and parent.metaObject() is not None else ""
            target_pal = (
                popup_palette
                if isinstance(parent, QComboBox) or parent_cls == "QComboBoxPrivateContainer"
                else control_palette
            )
            widget.setPalette(target_pal)
            viewport = widget.viewport()
            if viewport is not None:
                viewport.setPalette(target_pal)


class _ThemePopupSyncFilter(QObject):
    """Ensure dynamically opened combo popups, menus, and dialogs carry the active theme palette."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._syncing = False

    def eventFilter(self, watched, event):
        if self._syncing or event is None:
            return super().eventFilter(watched, event)

        etype = event.type()
        if etype in (QEvent.Type.Show, QEvent.Type.Polish, QEvent.Type.MouseButtonPress):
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

        return super().eventFilter(watched, event)


def _ensure_popup_sync_filter(application) -> None:
    if application is None:
        return
    if application.property("ggu_theme_popup_sync_filter") is None:
        filt = _ThemePopupSyncFilter(application)
        application.installEventFilter(filt)
        application.setProperty("ggu_theme_popup_sync_filter", filt)


def apply_theme(application, theme=None, base_font_size=BASE_FONT_SIZE):
    """Apply palette, flat minimal stylesheet, and bundled font policy."""
    ensure_app_fonts_loaded(application)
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
    success = tokens["success"]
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

    palette = _build_theme_palette(tokens)
    application.setPalette(palette)
    application.setProperty("ggu_theme", deepcopy(colors))
    _ensure_popup_sync_filter(application)

    fz = _font_size(base_font_size)
    fz_sm = max(MIN_FONT_SIZE, fz - 1)
    fz_md = min(MAX_FONT_SIZE + 2, fz + 2)
    fz_lg = min(MAX_FONT_SIZE + 4, fz + 6)

    font = application.font()
    ui_family = get_ui_font_family(font.family())
    mono_family = get_mono_font_family()
    font.setFamily(ui_family)
    font.setPointSize(fz)
    application.setFont(font)

    from .icons import themed_svg_qss_path

    chevron_down_url = themed_svg_qss_path("chevron_down", theme=colors, color=text)
    down_arrow_image_rule = f"image: url({chevron_down_url});" if chevron_down_url else ""
    checkbox_check_url = themed_svg_qss_path("checkbox_check", theme=colors, color=accent_fg)
    checkbox_check_image_rule = f"image: url({checkbox_check_url});" if checkbox_check_url else ""
    checkbox_disabled_url = themed_svg_qss_path("checkbox_check", theme=colors, color=muted)
    checkbox_disabled_image_rule = f"image: url({checkbox_disabled_url});" if checkbox_disabled_url else ""

    application.setStyleSheet(
        f"""
        QMainWindow, QWidget {{
            background: {bg};
            color: {text};
            font-family: "{ui_family}", "Segoe UI Variable", "Segoe UI", sans-serif;
            font-size: {fz}pt;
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
            border-radius: 12px;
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

        QLabel#ClipboardIndicator {{
            background: {accent_soft};
            color: {text};
            border: 1px solid {border_strong};
            border-radius: 6px;
            padding: 2px 8px;
            font-size: {fz_sm}pt;
            font-weight: 600;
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

        QLabel#success {{ color: {success}; background: transparent; }}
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
            font-family: "{mono_family}", "Cascadia Mono", Consolas, monospace;
            font-size: {fz}pt;
        }}

        QPlainTextEdit#mailContent {{
            background: {media};
            color: {text};
            border: 1px solid {border};
            border-radius: 8px;
            font-family: "{mono_family}", "Cascadia Mono", Consolas, monospace;
            font-size: {fz_sm}pt;
        }}

        QPlainTextEdit#logBox,
        QPlainTextEdit#LogStream,
        QPlainTextEdit#DownloadPlanCliBox {{
            background: {log_bg};
            color: {text};
            border: 1px solid {border};
            border-radius: 8px;
            font-family: "{mono_family}", "Cascadia Mono", Consolas, monospace;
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
            padding: 4px 28px 4px 10px;
        }}

        QFrame#LowerDock QComboBox#AfterQueueCombo::drop-down {{
            subcontrol-origin: padding;
            subcontrol-position: center right;
            width: 26px;
            border: none;
            background: transparent;
            margin: 0px;
        }}

        QFrame#LowerDock QComboBox#AfterQueueCombo::down-arrow {{
            {down_arrow_image_rule}
            width: 12px;
            height: 12px;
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
            border: 1px solid {border_strong};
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
            border: 1px solid {border_strong};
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
            border: 1px solid {border_strong};
            border-radius: 6px;
            padding: 2px 7px;
            font-family: "{mono_family}", "Cascadia Mono", Consolas, monospace;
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
            border: 1px solid {border_strong};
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
            font-family: "{mono_family}", "Cascadia Mono", Consolas, monospace;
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
            font-family: "{mono_family}", "Cascadia Mono", Consolas, monospace;
            font-size: {fz_sm}pt;
        }}
        """
    )

    for top_widget in application.topLevelWidgets():
        sync_widget_tree_palettes(top_widget, colors)


def apply_dark_theme(application, base_font_size=BASE_FONT_SIZE):
    """Backward-compatible entry point for the balanced dark default theme."""
    apply_theme(application, DEFAULT_THEME, base_font_size)
