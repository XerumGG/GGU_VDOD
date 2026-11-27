"""Regression coverage for the Qt download-error alert queue and MainWindow lifecycle."""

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


class QtErrorAlertTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ggu_vdod.ui.qt.application import create_qt_application

        cls.application = create_qt_application([])

    def _make_window(self, extra_settings=None):
        from ggu_vdod.ui.qt.main_window import QtMainWindow

        settings = {"last_update_check": int(time.time())}
        if extra_settings:
            settings.update(extra_settings)
        return QtMainWindow(settings=settings, persist_settings=False)

    def test_worker_failure_is_turned_into_a_visible_specific_alert(self):
        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(os.environ, {"LOCALAPPDATA": tmpdir}):
            window = self._make_window()
            try:
                window._queue_error_alert(
                    "https://www.youtube.com/watch?v=example",
                    "HTTP Error 429: Too Many Requests",
                )
                self.application.processEvents()

                dialog = window._active_error_alert
                self.assertIsNotNone(dialog)
                self.assertTrue(dialog.isVisible())
                self.assertEqual(dialog.details.code, "ERR_RATE_LIMITED_429")
                self.assertIn("Rate Limited", dialog.windowTitle())

                dialog.accept()
                self.application.processEvents()
            finally:
                window.close()
                self.application.processEvents()

    def test_error_alert_dialog_renders_recommendation_sanitized_log_copy_and_actions(self):
        from PySide6.QtWidgets import QApplication
        from ggu_vdod.services.errors import ErrorDetails
        from ggu_vdod.ui.qt.dialogs import ErrorAlertDialog

        cases = [
            ("retry", ErrorAlertDialog.RESULT_RETRY),
            ("close_browser", ErrorAlertDialog.RESULT_RETRY),
            ("change_dir", ErrorAlertDialog.RESULT_CHANGE_DIR),
            ("auth_setup", ErrorAlertDialog.RESULT_AUTH_SETUP),
            ("ffmpeg_browse", ErrorAlertDialog.RESULT_FFMPEG_BROWSE),
            ("change_quality", ErrorAlertDialog.RESULT_CHANGE_QUALITY),
        ]
        for action_type, expected_code in cases:
            details = ErrorDetails(
                code="ERR_TEST",
                title="Test Failure",
                simple_message="Download failed.",
                recommendation="Try the suggested remediation.",
                severity="WARNING",
                sound_type="MB_ICONEXCLAMATION",
                raw_log="Failed fetching https://user:supersecret@example.com/v?token=secret123456",
                action_type=action_type,
            )
            dlg = ErrorAlertDialog(details)
            try:
                self.assertIsNotNone(dlg.recommendation_lbl)
                self.assertEqual(dlg.recommendation_lbl.text(), "Try the suggested remediation.")
                self.assertFalse(dlg.raw_log_box.isVisible())
                self.assertNotIn("supersecret", dlg.raw_log_box.toPlainText())
                self.assertNotIn("secret123456", dlg.raw_log_box.toPlainText())
                self.assertIn("[REDACTED]", dlg.raw_log_box.toPlainText())

                dlg.details_toggle_btn.setChecked(True)
                self.assertTrue(dlg.raw_log_box.isVisibleTo(dlg))
                self.assertEqual(dlg.details_toggle_btn.text(), "Hide Technical Details")

                dlg.copy_btn.click()
                copied = QApplication.clipboard().text()
                self.assertIn("[ERR_TEST] Test Failure", copied)
                self.assertIn("Try the suggested remediation.", copied)
                self.assertNotIn("supersecret", copied)

                self.assertIsNotNone(dlg.action_btn)
                dlg.action_btn.click()
                self.assertEqual(dlg.result(), expected_code)
            finally:
                dlg.close()

    def test_main_window_error_alert_action_codes_and_update_retry(self):
        from ggu_vdod.ui.qt.dialogs import ErrorAlertDialog

        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(os.environ, {"LOCALAPPDATA": tmpdir}):
            window = self._make_window()
            try:
                window.url_text.setPlainText("https://example.com/watch?v=1")
                with patch.object(window, "_start_download") as start_dl:
                    window._on_error_alert_closed(ErrorAlertDialog.RESULT_RETRY)
                    start_dl.assert_called_once()

                with patch.object(window, "_choose_output_folder") as choose_dir:
                    window._on_error_alert_closed(ErrorAlertDialog.RESULT_CHANGE_DIR)
                    choose_dir.assert_called_once()

                window._on_error_alert_closed(ErrorAlertDialog.RESULT_AUTH_SETUP)
                self.assertIs(window.main_tab_widget.currentWidget(), window.account_widget)

                window.advanced_toggle.setChecked(False)
                with patch.object(window, "_choose_ffmpeg_file") as choose_ffmpeg:
                    window._on_error_alert_closed(ErrorAlertDialog.RESULT_FFMPEG_BROWSE)
                    self.assertTrue(window.advanced_toggle.isChecked())
                    choose_ffmpeg.assert_called_once()

                window._on_error_alert_closed(ErrorAlertDialog.RESULT_CHANGE_QUALITY)
                self.assertIs(window.main_tab_widget.currentWidget(), window.content_scroll)

                with patch.object(ErrorAlertDialog, "exec", return_value=ErrorAlertDialog.RESULT_RETRY), \
                        patch.object(window, "_check_for_updates_clicked") as recheck:
                    window._on_update_check_failed("HTTP Error 429: rate limit")
                    recheck.assert_called_once()
            finally:
                window.close()
                self.application.processEvents()

    def test_close_event_stops_scheduled_timer_detaches_workers_and_leaves_no_daemon(self):
        from PySide6.QtCore import QThread

        class DummyRunningWorker(QThread):
            def __init__(self, parent=None):
                super().__init__(parent)
                self.cancelled = False
                self._stop_event = threading.Event()

            def cancel(self):
                self.cancelled = True
                self._stop_event.set()

            def run(self):
                self._stop_event.wait(0.2)

        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(os.environ, {"LOCALAPPDATA": tmpdir}):
            window = self._make_window({"last_update_check": 0})
            self.assertTrue(window._scheduled_update_timer.isActive())

            fetch_worker = DummyRunningWorker(window)
            dl_worker = DummyRunningWorker(window)
            window._update_fetch_worker = fetch_worker
            window._update_dl_worker = dl_worker
            fetch_worker.start()
            dl_worker.start()

            window.close()
            self.application.processEvents()

            self.assertFalse(window._scheduled_update_timer.isActive())
            self.assertTrue(dl_worker.cancelled)
            fetch_worker.cancel()
            fetch_worker.wait(500)
            dl_worker.wait(500)
            self.assertFalse(any(t.name == "ggu-close-cleanup" and t.is_alive() for t in threading.enumerate()))

    def test_scheduled_update_guards_empty_installer_and_logs_failures_quietly(self):
        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(os.environ, {"LOCALAPPDATA": tmpdir}):
            window = self._make_window()
            try:
                with patch("ggu_vdod.services.updates.is_newer", return_value=True), \
                        patch.object(window.update_banner, "show_available") as show_banner:
                    window._on_scheduled_app_update_check_done({
                        "tag_name": "v9.9.9",
                        "version_tuple": (9, 9, 9),
                        "installer_url": "",
                    })
                    show_banner.assert_not_called()

                window._on_scheduled_app_update_check_failed("network offline")
                self.assertIn("Scheduled app update check skipped", window.log_box.toPlainText())

                # _retranslate_ui must be safe even when preview_image is absent
                delattr(window, "preview_image")
                window._retranslate_ui()
            finally:
                window.close()
                self.application.processEvents()


if __name__ == "__main__":
    unittest.main()
