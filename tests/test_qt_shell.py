"""Headless safety checks for the parallel PySide6 interface."""

import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))


class QtShellTests(unittest.TestCase):
    def test_qt_shell_builds_and_switches_media_format_options(self):
        from ggu_vdod.config import manager
        from ggu_vdod.ui.qt.application import create_qt_application
        from ggu_vdod.ui.qt.main_window import QtMainWindow
        from ggu_vdod.core.version import DEVELOPMENT_BUILD_LABEL

        application = create_qt_application([])
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_dir:
            cfg_dir = os.path.join(tmp_dir, "GGU_VDOD")
            cfg_file = os.path.join(cfg_dir, "config.json")
            hist_file = os.path.join(cfg_dir, "history.json")
            with patch.dict(os.environ, {"LOCALAPPDATA": tmp_dir}), \
                    patch("ggu_vdod.config.paths.get_config_dir", return_value=cfg_dir), \
                    patch("ggu_vdod.config.paths.CONFIG_DIR", cfg_dir), \
                    patch("ggu_vdod.config.paths.CONFIG_FILE", cfg_file), \
                    patch("ggu_vdod.config.store.CONFIG_DIR", cfg_dir), \
                    patch("ggu_vdod.config.store.CONFIG_FILE", cfg_file), \
                    patch("ggu_vdod.config.store.HISTORY_FILE", hist_file):
                from PySide6.QtCore import QEvent
                from ggu_vdod.services.i18n import i18n

                prev_lang = i18n.get_active_language()
                i18n.set_language("en", save_pref=False)
                isolated_mgr = manager.SettingsManager()
                with patch("ggu_vdod.config.manager.settings_manager", isolated_mgr), \
                        patch("ggu_vdod.ui.qt.main_window.settings_manager", isolated_mgr), \
                        patch.object(QtMainWindow, "_run_scheduled_update_check", lambda _self: None):
                    window = QtMainWindow(
                        settings={"last_update_check": int(time.time())},
                        persist_settings=False,
                    )
                    try:
                        scheduled_timer = getattr(window, "_scheduled_update_timer", None)
                        if scheduled_timer is not None:
                            scheduled_timer.stop()
                        self.assertEqual(window.windowTitle(), "GGU_VDOD")
                        self.assertTrue(window.video_radio.isChecked())
                        self.assertEqual(window.output_format_combo.currentText(), "MP4")
                        self.assertEqual(window.transfer_status.version_label.text(), DEVELOPMENT_BUILD_LABEL)
                        window.audio_radio.setChecked(True)
                        self.assertEqual(window.output_format_combo.currentText(), "MP3")
                    finally:
                        scheduled_timer = getattr(window, "_scheduled_update_timer", None)
                        if scheduled_timer is not None:
                            scheduled_timer.stop()
                        application.removeEventFilter(window)
                        window.close()
                        window.deleteLater()
                        application.sendPostedEvents(None, int(QEvent.Type.DeferredDelete))
                        application.processEvents()
                        application.processEvents()
                        for thread in threading.enumerate():
                            if thread.name == "ggu-close-cleanup" and thread.is_alive():
                                thread.join(timeout=2.0)
                        i18n.set_language(prev_lang, save_pref=False)


if __name__ == "__main__":
    unittest.main()
