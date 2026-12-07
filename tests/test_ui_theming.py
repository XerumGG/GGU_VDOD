"""Regression coverage: theme-driven surfaces, mnemonic-free tabs, dialog fixes, layout guards."""

import os
from pathlib import Path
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


class ThemeSurfaceTests(unittest.TestCase):
    def test_media_background_present_in_defaults_and_presets(self):
        from ggu_vdod.ui.qt.theme import THEME_PRESETS, normalize_theme

        self.assertIn("media_background", normalize_theme(None))
        for name, preset in THEME_PRESETS.items():
            normalized = normalize_theme(preset)
            self.assertRegex(normalized["media_background"], r"^#[0-9a-f]{6}$", name)

    def test_eight_digit_hex_folds_to_qss_safe_six_digits(self):
        import re
        from ggu_vdod.ui.qt.theme import is_valid_theme_color, normalize_theme

        self.assertTrue(is_valid_theme_color("#f5f5f699"))
        self.assertTrue(is_valid_theme_color("#f5f5f6"))
        self.assertFalse(is_valid_theme_color("not-a-color"))
        colors = normalize_theme({"log_background": "#f5f5f699"})
        self.assertEqual(colors["log_background"], "#f5f5f6")
        for key, value in normalize_theme(None).items():
            self.assertRegex(value, r"^#[0-9a-f]{6}$", key)


class MainWindowThemingTests(unittest.TestCase):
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

    def _make_window(self):
        from ggu_vdod.ui.qt.main_window import QtMainWindow

        return QtMainWindow(settings={"last_update_check": int(time.time())}, persist_settings=False)

    def test_tab_titles_have_no_mnemonic_markers(self):
        import re

        window = self._make_window()
        try:
            for index in range(window.main_tab_widget.count()):
                text = window.main_tab_widget.tabText(index)
                self.assertIsNone(re.search(r"(?<!&)&(?!&)", text), text)
                self.assertNotIn("  ", text)
            self.assertEqual(window.main_tab_widget.tabText(0), "Downloader && Queue")
            self.assertEqual(window.main_tab_widget.tabText(1), "Account && Sessions")
        finally:
            window.close()

    def test_preview_surface_uses_theme_object_name(self):
        window = self._make_window()
        try:
            self.assertEqual(window.preview_image.objectName(), "previewImage")
            self.assertNotIn("background", window.preview_image.styleSheet())
            self.assertTrue(window.subtitle_lbl.wordWrap())
            self.assertTrue(window.preview_title.wordWrap())
            self.assertGreaterEqual(window.batch_counter_lbl.minimumWidth(), 60)
        finally:
            window.close()

    def test_corner_buttons_cannot_clip_their_text(self):
        window = self._make_window()
        try:
            window.show()
            self.application.processEvents()
            tb = window.title_bar
            self.assertEqual(tb.height(), 38)

            # Icon-only update button fits cleanly inside the 38px CustomTitleBar
            self.assertEqual(tb.update_btn.text(), "")
            self.assertEqual(tb.update_btn.width(), 28)
            self.assertEqual(tb.update_btn.height(), 28)
            self.assertTrue(tb.update_btn.toolTip())

            # Theme preset selector does not clip its label and fits inside 38px title bar
            self.assertGreaterEqual(tb.theme_combo.width(), tb.theme_combo.sizeHint().width())
            self.assertLessEqual(tb.theme_combo.height(), tb.height())

            # Caption controls and title/menu controls stay within the 38px CustomTitleBar bounds
            for ctrl in (tb.logo_lbl, tb.title_lbl, tb.menu_bar, tb.theme_combo, tb.update_btn, tb.minBtn, tb.maxBtn, tb.closeBtn):
                geom = ctrl.geometry()
                self.assertGreaterEqual(geom.y(), 0, ctrl.objectName() or type(ctrl).__name__)
                self.assertLessEqual(geom.y() + geom.height(), tb.height(), ctrl.objectName() or type(ctrl).__name__)

            # Uninstall moved cleanly into Help menu without clipping
            self.assertIs(window.about_menu, window.help_menu)
            self.assertIn(window.uninstall_act, window.help_menu.actions())
            self.assertTrue(window.uninstall_act.text())
        finally:
            window.force_close()

    def test_mailpit_preview_box_uses_theme_object_name(self):
        window = self._make_window()
        try:
            box = window.test_inbox_widget.preview_box
            self.assertEqual(box.objectName(), "mailContent")
            self.assertNotIn("#111", box.styleSheet())
        finally:
            window.close()


class DialogContentAndThemingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ggu_vdod.ui.qt.application import create_qt_application

        cls.application = create_qt_application([])

    def test_help_surfaces_follow_live_theme_and_accurate_docs(self):
        from PySide6.QtWidgets import QTextBrowser
        from ggu_vdod.auth.mailpit import DEFAULT_TEST_DOMAIN_ALLOWLIST
        from ggu_vdod.ui.qt.dialogs import HelpCenterDialog

        dialog = HelpCenterDialog()
        try:
            palette = HelpCenterDialog._doc_palette()
            self.assertIn(palette["accent"], dialog.tabs.styleSheet())
            browsers = dialog.findChildren(QTextBrowser)
            for browser in browsers:
                html_doc = browser.toHtml()
                for dead in ("#141414", "#0a0a0a", "#e2e2e2", "#a7a7a7", "#cccccc"):
                    self.assertNotIn(dead, html_doc)
            first = dialog.tabs.widget(0).toHtml()
            self.assertIn(palette["accent"].lower(), first.lower())
            self.assertIn("Option 4", first)
            self.assertEqual(first.count("Option 3"), 1)
            self.assertNotIn("happyadults.com", first)
            self.assertNotIn("Verify Session", first)
            self.assertIn("Open Verification Link in Browser", first)
            for domain in DEFAULT_TEST_DOMAIN_ALLOWLIST:
                self.assertIn(domain, first)
        finally:
            dialog.close()

    def test_common_subtitle_languages_have_clean_utf8_names(self):
        from ggu_vdod.ui.qt.dialogs import COMMON_SUBTITLE_LANGUAGES

        by_code = dict((code, name) for code, name, _region in COMMON_SUBTITLE_LANGUAGES)
        self.assertEqual(by_code["es"], "Spanish (Español)")
        self.assertEqual(by_code["fr"], "French (Français)")
        self.assertEqual(by_code["ja"], "Japanese (日本語)")
        self.assertEqual(by_code["zh-Hans"], "Chinese Simplified (简体中文)")
        self.assertEqual(by_code["zh-Hant"], "Chinese Traditional (繁體中文)")
        self.assertEqual(by_code["hi"], "Hindi (हिन्दी)")
        self.assertEqual(by_code["ru"], "Russian (Русский)")
        self.assertEqual(by_code["pt"], "Portuguese (Português)")
        self.assertEqual(by_code["ar"], "Arabic (العربية)")
        self.assertEqual(by_code["ko"], "Korean (한국어)")
        self.assertEqual(by_code["tr"], "Turkish (Türkçe)")
        self.assertEqual(by_code["uk"], "Ukrainian (Українська)")
        self.assertEqual(by_code["vi"], "Vietnamese (Tiếng Việt)")
        self.assertEqual(by_code["th"], "Thai (ไทย)")

    def test_supported_platforms_dialog_renders_two_columns(self):
        from ggu_vdod.ui.qt.dialogs import SupportedPlatformsDialog

        with patch.object(SupportedPlatformsDialog, "_start_loading"):
            dlg = SupportedPlatformsDialog()
        try:
            self.assertEqual(dlg.table.columnCount(), 2)
            dlg._on_extractors_loaded([("youtube", "YouTube extractor"), ("vimeo", "Vimeo extractor")])
            self.assertEqual(dlg.table.rowCount(), 2)
            self.assertEqual(dlg.table.item(0, 0).text(), "youtube")
            self.assertEqual(dlg.table.item(0, 1).text(), "YouTube extractor")
        finally:
            dlg.close()

    def test_deep_media_inspector_and_link_history_adapt_to_light_theme_and_multi_retry(self):
        from PySide6.QtWidgets import QPlainTextEdit
        from ggu_vdod.ui.qt.dialogs import DeepMediaInspectorDialog, LinkHistoryDialog
        from ggu_vdod.ui.qt.theme import THEME_PRESETS, apply_theme

        apply_theme(self.application, THEME_PRESETS["White"])
        try:
            with patch.object(DeepMediaInspectorDialog, "_start_probe"):
                inspector = DeepMediaInspectorDialog("sample.mp4")
            try:
                inspector._on_probe_completed({
                    "success": True,
                    "is_healthy": True,
                    "filename": "sample.mp4",
                    "format_name": "mp4",
                    "duration_formatted": "00:10",
                    "size": 1024,
                    "video_streams": [],
                    "audio_streams": [],
                    "raw_json": {},
                })
                summary_html = inspector.summary_text.toHtml()
                self.assertNotIn("#ffffff", summary_html.lower())
                self.assertNotIn("#d0d0d0", summary_html.lower())
            finally:
                inspector.close()

            class DummyParent(QPlainTextEdit):
                def __init__(self):
                    super().__init__()
                    self.url_text = QPlainTextEdit()

            sample_history = [
                {"title": "Item 1", "url": "https://example.com/1", "status": "Failed", "format": "mp4", "timestamp": "2026-01-01"},
                {"title": "Item 2", "url": "https://example.com/2", "status": "Completed", "format": "mp4", "timestamp": "2026-01-02"},
            ]
            parent = DummyParent()
            with tempfile.TemporaryDirectory() as tmpdir, patch.dict(os.environ, {"LOCALAPPDATA": tmpdir}), \
                    patch("ggu_vdod.config.store.load_history", return_value=sample_history):
                hist_dlg = LinkHistoryDialog(parent)
                try:
                    self.assertNotEqual(hist_dlg.table.item(0, 1).foreground().color().name().lower(), "#ff6b6b")
                    self.assertNotEqual(hist_dlg.table.item(1, 1).foreground().color().name().lower(), "#57c26a")
                    hist_dlg.table.selectAll()
                    hist_dlg._retry_to_queue(only_failed=False)
                    self.assertEqual(
                        parent.url_text.toPlainText().splitlines(),
                        ["https://example.com/1", "https://example.com/2"],
                    )
                finally:
                    hist_dlg.close()
        finally:
            apply_theme(self.application, THEME_PRESETS["Dark"])

    def test_key_bindings_dialog_prevents_duplicate_non_none_shortcuts(self):
        from PySide6.QtWidgets import QMessageBox
        from ggu_vdod.ui.qt.dialogs import KeyBindingsDialog

        dlg = KeyBindingsDialog({"zoom_in": "Ctrl + 0", "zoom_out": "Ctrl + 0", "zoom_reset": "None"})
        try:
            with patch.object(QMessageBox, "warning") as warn:
                dlg._accept_bindings()
                warn.assert_called_once()
                self.assertEqual(dlg.result(), 0)

            dlg.combos["zoom_in"].setCurrentText("None")
            dlg.combos["zoom_out"].setCurrentText("None")
            dlg.combos["zoom_reset"].setCurrentText("None")
            with patch.object(QMessageBox, "warning") as warn:
                dlg._accept_bindings()
                warn.assert_not_called()
                self.assertEqual(dlg.result(), 1)
        finally:
            dlg.close()


if __name__ == "__main__":
    unittest.main()
