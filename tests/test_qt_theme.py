"""Regression coverage for the centralized Qt theme, tooltip, and zoom shortcut policy."""

import os
from pathlib import Path
import re
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))


def _relative_luminance(hex_color: str) -> float:
    raw = hex_color.lstrip("#")[:6]
    r, g, b = [int(raw[i:i + 2], 16) / 255.0 for i in (0, 2, 4)]

    def _chan(val: float) -> float:
        return val / 12.92 if val <= 0.03928 else ((val + 0.055) / 1.055) ** 2.4

    return 0.2126 * _chan(r) + 0.7152 * _chan(g) + 0.0722 * _chan(b)


def _contrast_ratio(fg: str, bg: str) -> float:
    l1, l2 = sorted([_relative_luminance(fg), _relative_luminance(bg)], reverse=True)
    return (l1 + 0.05) / (l2 + 0.05)


class QtThemeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ggu_vdod.ui.qt.application import create_qt_application

        cls.application = create_qt_application([])

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._env_patch = patch.dict(os.environ, {"LOCALAPPDATA": self._tmpdir.name})
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()
        self._tmpdir.cleanup()

    def test_invalid_theme_fields_fall_back_to_safe_dark_values(self):
        from ggu_vdod.ui.qt.theme import DEFAULT_THEME, normalize_theme

        colors = normalize_theme({"accent": "not-a-color", "text": "#ABCDEF"})
        self.assertEqual(colors["accent"], DEFAULT_THEME["accent"])
        self.assertEqual(colors["text"], "#abcdef")
        self.assertEqual(colors["panel_background"], DEFAULT_THEME["panel_background"])

    def test_theme_dialog_reset_restores_dark_defaults(self):
        from ggu_vdod.ui.qt.dialogs import ThemePreferencesDialog
        from ggu_vdod.ui.qt.theme import normalize_theme

        dialog = ThemePreferencesDialog({"accent": "#123456"})
        dialog._reset_theme()
        name, colors = dialog.get_theme_settings()
        self.assertEqual(name, "Dark")
        self.assertEqual(colors, normalize_theme(None))
        dialog.close()

    def test_window_applies_saved_theme_and_proportional_font_scale(self):
        from ggu_vdod.ui.qt.main_window import QtMainWindow

        window = QtMainWindow(
            settings={
                "theme_colors": {"accent": "#123456", "window_background": "#050505"},
                "font_family": "Segoe UI",
                "font_size": 12,
                "zoom_percent": 120,
                "last_update_check": int(time.time()),
            },
            persist_settings=False,
        )
        try:
            colors = self.application.property("ggu_theme")
            self.assertEqual(colors["accent"], "#123456")
            self.assertEqual(colors["window_background"], "#050505")
            self.assertEqual(self.application.font().pointSize(), 14)
            self.assertEqual(window.log_box.objectName(), "logBox")
        finally:
            window.close()

    def test_max_font_size_aligned_and_no_hardcoded_px_font_sizes_in_qss(self):
        from ggu_vdod.ui.qt.main_window import QtMainWindow
        from ggu_vdod.ui.qt.theme import MAX_FONT_SIZE, THEME_PRESETS, apply_theme

        self.assertEqual(MAX_FONT_SIZE, 18)
        self.assertEqual(QtMainWindow._clamp_font_size(18), 18)
        apply_theme(self.application, THEME_PRESETS["Dark"], base_font_size=18)
        self.assertEqual(self.application.font().pointSize(), 18)
        self.assertIsNone(re.search(r"font-size\s*:\s*\d+px", self.application.styleSheet()))

    def test_presets_have_accessible_success_and_text_contrast(self):
        from ggu_vdod.ui.qt.theme import THEME_PRESETS, normalize_theme, theme_palette_tokens

        for name in ("Purple", "Midnight Blue", "Soft Rose", "White", "Light Grey"):
            colors = normalize_theme(THEME_PRESETS[name])
            tokens = theme_palette_tokens(colors)
            for surface in ("window_background", "panel_background", "input_background"):
                self.assertGreaterEqual(
                    _contrast_ratio(tokens["success_fg"], colors[surface]),
                    4.5,
                    f"{name} success_fg vs {surface}",
                )
                self.assertGreaterEqual(
                    _contrast_ratio(colors["text"], colors[surface]),
                    7.0,
                    f"{name} text vs {surface}",
                )

    def test_tooltip_fade_disconnect_and_theme_aware_colors(self):
        from PySide6.QtCore import QPoint
        from ggu_vdod.ui.qt.theme import THEME_PRESETS, apply_theme
        from ggu_vdod.ui.qt.tooltip import SmoothAnimatedToolTip

        apply_theme(self.application, THEME_PRESETS["White"])
        tooltip = SmoothAnimatedToolTip.get_instance()
        try:
            tooltip.show_tooltip("First tip", QPoint(40, 40))
            tooltip.hide_tooltip()
            # Interrupt fade-out by showing again before fade-out completes
            tooltip.show_tooltip("Second tip", QPoint(50, 50))
            tooltip._fade_anim.setCurrentTime(tooltip._fade_anim.duration())
            self.application.processEvents()
            self.assertTrue(tooltip.isVisible())
            self.assertIn(THEME_PRESETS["White"]["panel_background"], tooltip.styleSheet().lower())
            self.assertIn(THEME_PRESETS["White"]["text"], tooltip.styleSheet().lower())
        finally:
            tooltip.hide()
            apply_theme(self.application, THEME_PRESETS["Dark"])

    def test_zoom_in_eq_act_is_updated_by_key_binding_preferences(self):
        from ggu_vdod.ui.qt.main_window import QtMainWindow

        window = QtMainWindow(
            settings={
                "key_bindings": {"zoom_in": "None", "zoom_out": "Ctrl + -", "zoom_reset": "Ctrl + 0"},
                "last_update_check": int(time.time()),
            },
            persist_settings=False,
        )
        try:
            self.assertIn("zoom_in", window._zoom_actions)
            self.assertEqual(window.zoom_in_act.shortcuts(), [])
            self.assertEqual(window.zoom_in_eq_act.shortcuts(), [])
        finally:
            window.close()


if __name__ == "__main__":
    unittest.main()
