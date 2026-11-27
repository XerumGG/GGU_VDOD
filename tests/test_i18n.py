"""Unit tests for I18nService and multi-language translation engine."""

import os
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from src.ggu_vdod.services.i18n import (
    I18nService,
    SUPPORTED_LANGUAGES,
    apply_layout_direction,
    i18n,
    t,
)


class TestI18nService(unittest.TestCase):

    def setUp(self):
        self.service = I18nService()
        self.service.set_language("en", save_pref=False)

    def test_default_english_translation(self):
        self.assertEqual(t("home.download_btn"), "Start Download Queue")
        self.assertEqual(t("converter.title"), "Local FFmpeg Media Converter")

    def test_fallback_on_missing_key(self):
        self.assertEqual(t("nonexistent.key", default="Fallback"), "Fallback")
        self.assertEqual(t("nonexistent.key"), "nonexistent.key")

    def test_language_switching_hindi(self):
        self.service.set_language("hi", save_pref=False)
        self.assertEqual(t("home.download_btn"), "डाउनलोड शुरू करें")
        self.assertEqual(t("settings.save_btn"), "प्राथमिकताएं सहेजें")

    def test_language_switching_spanish(self):
        self.service.set_language("es", save_pref=False)
        self.assertEqual(t("home.download_btn"), "Iniciar Cola de Descarga")
        self.assertEqual(t("converter.title"), "Convertidor de Medios Local FFmpeg")

    def test_language_switching_arabic(self):
        self.service.set_language("ar", save_pref=False)
        self.assertEqual(t("home.download_btn"), "بدء قائمة التنزيل")

    def test_language_switching_all_supported(self):
        for code in ["fr", "de", "bn", "zh", "ja", "ru", "pt"]:
            self.service.set_language(code, save_pref=False)
            translated = t("home.download_btn")
            self.assertNotEqual(translated, "", f"Empty translation for {code}")
            self.assertNotEqual(translated, "home.download_btn", f"Missing translation key for {code}")

    def test_apply_layout_direction_rtl_and_ltr(self):
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance() or QApplication([])
        previous_direction = app.layoutDirection()
        try:
            self.service.set_language("ar", save_pref=False)
            applied = self.service.apply_layout_direction(app)
            self.assertEqual(applied, Qt.LayoutDirection.RightToLeft)
            self.assertEqual(app.layoutDirection(), Qt.LayoutDirection.RightToLeft)

            self.service.set_language("en", save_pref=False)
            self.assertEqual(app.layoutDirection(), Qt.LayoutDirection.LeftToRight)

            self.service.set_language("ar", save_pref=False)
            self.assertEqual(apply_layout_direction(app), Qt.LayoutDirection.RightToLeft)
            self.assertEqual(app.layoutDirection(), Qt.LayoutDirection.RightToLeft)
        finally:
            app.setLayoutDirection(previous_direction)

    def test_language_changed_signal_emits_with_qt(self):
        received = []

        def on_changed(code):
            received.append(code)

        self.service.language_changed.connect(on_changed)
        try:
            self.service.set_language("fr", save_pref=False)
            self.assertEqual(received, ["fr"])
        finally:
            self.service.language_changed.disconnect(on_changed)

    def test_language_changed_fallback_when_pyside6_unavailable(self):
        received = []
        original_bridge = self.service._qt_bridge
        original_fallback = self.service._fallback_signal
        try:
            self.service._qt_bridge = None
            self.service._fallback_signal = None
            with patch(
                "src.ggu_vdod.services.i18n._create_qt_signal_bridge",
                side_effect=ImportError("PySide6 unavailable"),
            ):
                self.service.language_changed.connect(received.append)
                self.service.set_language("de", save_pref=False)
            self.assertEqual(received, ["de"])
        finally:
            self.service._qt_bridge = original_bridge
            self.service._fallback_signal = original_fallback

    def test_translate_logs_warning_on_broken_placeholders(self):
        with self.assertLogs(i18n.__class__.__module__, level="WARNING") as cm:
            missing_key_res = t("preview.item_counter", wrong_name=1)
            bad_spec_res = t("nonexistent.broken", default="Value {x!z}", x=1)

        self.assertEqual(missing_key_res, "Item {current} / {total}")
        self.assertEqual(bad_spec_res, "Value {x!z}")
        self.assertEqual(len(cm.output), 2)

    def tearDown(self):
        self.service.set_language("en", save_pref=False)


if __name__ == "__main__":
    unittest.main()
