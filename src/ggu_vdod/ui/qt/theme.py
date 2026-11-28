"""Shared Qt theme and typography policy for GGU_VDOD.

The theme system is intentionally semantic: widgets consume roles such as
window/panel/input/text/accent instead of hard-coded colors.  This keeps every
page, dialog and control visually consistent when the user switches themes.
"""

from copy import deepcopy
import re

from PySide6.QtGui import QColor, QPalette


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


def theme_palette_tokens(theme=None):
    """Return normalized theme colors plus derived light/dark-aware status tokens."""
    colors = normalize_theme(theme)
    bg_qcolor = QColor(colors["window_background"])
    panel_qcolor = QColor(colors["panel_background"])
    accent_qcolor = QColor(colors["accent"])
    is_light = bg_qcolor.lightness() > 128

    if _contrast_ratio(panel_qcolor, accent_qcolor) >= 4.5:
        info = colors["accent"]
    else:
        info = "#0d47a1" if is_light else "#6cb4ff"

    return {
        **colors,
        "is_light": is_light,
        "danger": "#b71c1c" if is_light else "#ff6b6b",
        "danger_border": "#b71c1c" if is_light else "#e5484d",
        "danger_bg": "#fdecea" if is_light else "#4a1c1c",
        "danger_hover_bg": "rgba(183, 28, 28, 0.12)" if is_light else "rgba(229, 72, 77, 0.18)",
        "info": info,
        "info_hover_bg": "rgba(13, 71, 161, 0.12)" if is_light else "rgba(108, 180, 255, 0.18)",
        "link": "#0d47a1" if is_light else info,
    }


def app_font_tokens(application=None):
    """Return the active application font family and proportional point-size scale."""
    from PySide6.QtWidgets import QApplication

    app = application if application is not None else QApplication.instance()
    font = app.font() if app is not None else None
    family = (font.family() if font is not None else "") or "Segoe UI"
    raw_pt = font.pointSize() if font is not None and font.pointSize() > 0 else BASE_FONT_SIZE
    pt = max(MIN_FONT_SIZE, min(MAX_FONT_SIZE + 4, int(raw_pt)))
    return {
        "family": family,
        "pt": pt,
        "pt_sm": max(MIN_FONT_SIZE, pt - 1),
        "pt_md": pt + 1,
        "pt_lg": pt + 4,
        "pt_xl": pt + 8,
    }


def apply_theme(application, theme=None, base_font_size=BASE_FONT_SIZE):
    """Apply palette, stylesheet, and the shared application font policy."""
    colors = normalize_theme(theme)

    window = colors["window_background"]
    panel = colors["panel_background"]
    input_bg = colors["input_background"]
    log_bg = colors["log_background"]
    text = colors["text"]
    muted = colors["muted_text"]
    border = colors["border"]
    accent = colors["accent"]
    accent_hover = colors["accent_hover"]
    accent_text = colors["accent_text"]
    success = colors["success"]
    warning = colors["warning"]
    media = colors["media_background"]

    palette = QPalette()
    palette.setColor(QPalette.ColorRole.Window, QColor(window))
    palette.setColor(QPalette.ColorRole.WindowText, QColor(text))
    palette.setColor(QPalette.ColorRole.Base, QColor(input_bg))
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor(panel))
    palette.setColor(QPalette.ColorRole.Text, QColor(text))
    palette.setColor(QPalette.ColorRole.Button, QColor(panel))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor(text))
    palette.setColor(QPalette.ColorRole.Highlight, QColor(accent))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor(accent_text))

    disabled = QColor(muted)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText, disabled)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, disabled)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, disabled)

    application.setPalette(palette)
    application.setProperty("ggu_theme", deepcopy(colors))

    fz = _font_size(base_font_size)
    fz_sm = max(MIN_FONT_SIZE, fz - 1)
    fz_lg = min(MAX_FONT_SIZE + 4, fz + 6)

    font = application.font()
    font.setPointSize(fz)
    application.setFont(font)

    application.setStyleSheet(
        f"""
        QMainWindow, QWidget {{
            background: {window};
            color: {text};
            font-size: {fz}pt;
        }}

        QFrame#panel {{
            background: {panel};
            border: 1px solid {border};
            border-radius: 8px;
        }}

        QLabel#muted {{
            color: {muted};
            font-size: {fz_sm}pt;
        }}

        QLabel#pageTitle {{
            color: {text};
            font-size: {fz_lg}pt;
            font-weight: 700;
        }}

        QLabel#sectionTitle {{
            color: {text};
            font-size: {min(MAX_FONT_SIZE + 2, fz + 2)}pt;
            font-weight: 600;
        }}

        QLabel#version {{
            color: {accent};
            font-size: {fz_sm}pt;
            font-weight: 700;
            padding-left: 10px;
        }}

        QLabel#success {{ color: {success}; }}
        QLabel#warning {{ color: {warning}; }}

        QLineEdit, QPlainTextEdit, QTextEdit, QComboBox {{
            background: {input_bg};
            color: {text};
            border: 1px solid {border};
            border-radius: 6px;
            padding: 6px 8px;
            font-size: {fz}pt;
            selection-background-color: {accent};
            selection-color: {accent_text};
        }}

        QLineEdit:hover, QPlainTextEdit:hover, QTextEdit:hover, QComboBox:hover {{
            border-color: {accent_hover};
        }}

        QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus, QComboBox:focus {{
            border-color: {accent};
        }}

        QComboBox:hover {{
            border-color: {accent};
        }}

        QLabel#previewImage {{
            background: {media};
            border: 1px solid {border};
            border-radius: 6px;
        }}

        QPlainTextEdit#mailContent {{
            background: {media};
            color: {text};
            font-family: Consolas, monospace;
            font-size: {fz_sm}pt;
        }}

        QPlainTextEdit#logBox {{
            background: {log_bg};
            color: {text};
            border-color: {border};
            font-family: Consolas, "Cascadia Mono", monospace;
            font-size: {fz_sm}pt;
        }}

        QPushButton, QToolButton {{
            background: {panel};
            color: {text};
            border: 1px solid {border};
            border-radius: 6px;
            padding: 6px 14px;
            font-size: {fz}pt;
            font-weight: 500;
            min-height: 24px;
        }}

        QPushButton:hover, QToolButton:hover {{
            border-color: {accent};
            background: {input_bg};
        }}

        QPushButton:pressed, QToolButton:pressed {{
            background: {accent_hover};
            color: {accent_text};
            border-color: {accent_hover};
        }}

        QPushButton#primary, QToolButton#primary {{
            background: {accent};
            border-color: {accent};
            color: {accent_text};
            font-weight: 600;
        }}

        QPushButton#primary:hover, QToolButton#primary:hover {{
            background: {accent_hover};
            border-color: {accent_hover};
            color: {accent_text};
        }}

        QPushButton:disabled, QToolButton:disabled {{
            background: {window};
            color: {muted};
            border-color: {border};
        }}

        QProgressBar {{
            background: {input_bg};
            color: {text};
            border: 1px solid {border};
            border-radius: 4px;
            text-align: center;
            min-height: 16px;
            font-size: {fz_sm}pt;
        }}

        QProgressBar::chunk {{
            background: {accent};
            border-radius: 3px;
        }}

        QMenuBar {{
            background: {panel};
            color: {text};
            font-size: {fz}pt;
            border-bottom: 1px solid {border};
        }}

        QMenuBar::item {{
            background: transparent;
            padding: 5px 9px;
        }}

        QMenuBar::item:selected {{
            background: {input_bg};
            color: {text};
        }}

        QMenu {{
            background: {panel};
            color: {text};
            border: 1px solid {border};
            padding: 4px;
            font-size: {fz}pt;
        }}

        QMenu::item {{
            padding: 6px 24px 6px 10px;
            border-radius: 4px;
        }}

        QMenu::item:selected {{
            background: {accent};
            color: {accent_text};
        }}

        QMenu::separator {{
            height: 1px;
            background: {border};
            margin: 4px 8px;
        }}

        QGroupBox {{
            background: {panel};
            border: 1px solid {border};
            border-radius: 6px;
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

        QTabWidget::pane {{
            border: 1px solid {border};
            border-radius: 6px;
            background: {window};
            top: -1px;
        }}

        QTabBar::tab {{
            background: {input_bg};
            color: {muted};
            border: 1px solid {border};
            padding: 8px 18px;
            font-weight: 500;
            border-top-left-radius: 6px;
            border-top-right-radius: 6px;
            margin-right: 4px;
            font-size: {fz}pt;
        }}

        QTabBar::tab:selected {{
            background: {panel};
            color: {text};
            border-bottom: 2px solid {accent};
            font-weight: 600;
        }}

        QTabBar::tab:hover {{
            color: {text};
            background: {input_bg};
            border-color: {accent_hover};
        }}

        QTableWidget {{
            gridline-color: {border};
            border: 1px solid {border};
            background: {log_bg};
            color: {text};
            selection-background-color: {accent};
            selection-color: {accent_text};
            font-size: {fz}pt;
        }}

        QTableWidget::item:hover {{
            background: {input_bg};
        }}

        QHeaderView::section {{
            background: {panel};
            color: {muted};
            padding: 6px;
            border: 1px solid {border};
            font-weight: 600;
            font-size: {fz_sm}pt;
        }}

        QScrollBar:vertical, QScrollBar:horizontal {{
            background: {window};
            border: none;
        }}

        QScrollBar:vertical {{
            width: 12px;
            margin: 2px;
        }}

        QScrollBar:horizontal {{
            height: 12px;
            margin: 2px;
        }}

        QScrollBar::handle:vertical, QScrollBar::handle:horizontal {{
            background: {border};
            border-radius: 5px;
            min-height: 28px;
            min-width: 28px;
        }}

        QScrollBar::handle:hover {{
            background: {accent_hover};
        }}

        QScrollBar::add-line, QScrollBar::sub-line,
        QScrollBar::add-page, QScrollBar::sub-page {{
            background: transparent;
            border: none;
        }}

        QToolTip {{
            background: {panel};
            color: {text};
            border: 1px solid {accent};
            border-radius: 4px;
            padding: 6px;
            font-size: {fz_sm}pt;
        }}

        QComboBox QAbstractItemView {{
            background: {panel};
            color: {text};
            border: 1px solid {border};
            selection-background-color: {accent};
            selection-color: {accent_text};
            outline: none;
        }}
        """
    )


def apply_dark_theme(application, base_font_size=BASE_FONT_SIZE):
    """Backward-compatible entry point for the balanced dark default theme."""
    apply_theme(application, DEFAULT_THEME, base_font_size)
