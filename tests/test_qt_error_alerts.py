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

    def setUp(self):
        from ggu_vdod.config import manager, store
        from ggu_vdod.services.i18n import i18n

        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cfg_dir = os.path.join(self._tmp.name, "GGU_VDOD")
        cfg_file = os.path.join(cfg_dir, "config.json")
        hist_file = os.path.join(cfg_dir, "history.json")
        self._patches = [
            patch.dict(os.environ, {"LOCALAPPDATA": self._tmp.name}),
            patch("ggu_vdod.config.paths.get_config_dir", return_value=cfg_dir),
            patch("ggu_vdod.config.paths.CONFIG_DIR", cfg_dir),
            patch("ggu_vdod.config.paths.CONFIG_FILE", cfg_file),
            patch("ggu_vdod.config.store.CONFIG_DIR", cfg_dir),
            patch("ggu_vdod.config.store.CONFIG_FILE", cfg_file),
            patch("ggu_vdod.config.store.HISTORY_FILE", hist_file),
            patch("ggu_vdod.config.manager.load_config", store.load_config),
            patch("ggu_vdod.config.manager.save_config", store.save_config),
        ]
        for p in self._patches:
            p.start()

        isolated_mgr = manager.SettingsManager()
        mgr_patches = [
            patch("ggu_vdod.config.manager.settings_manager", isolated_mgr),
            patch("ggu_vdod.ui.qt.main_window.settings_manager", isolated_mgr),
        ]
        for p in mgr_patches:
            p.start()
            self._patches.append(p)

        self._prev_lang = i18n.get_active_language()
        i18n.set_language("en", save_pref=False)

    def tearDown(self):
        from PySide6.QtCore import QEvent
        from ggu_vdod.services.i18n import i18n

        i18n.set_language(self._prev_lang, save_pref=False)
        self.application.sendPostedEvents(None, int(QEvent.Type.DeferredDelete))
        self.application.processEvents()
        self.application.processEvents()
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _make_window(self, extra_settings=None):
        from ggu_vdod.ui.qt.main_window import QtMainWindow

        settings = {"last_update_check": int(time.time())}
        if extra_settings:
            settings.update(extra_settings)
        return QtMainWindow(settings=settings, persist_settings=False)

    def test_worker_failure_is_turned_into_a_visible_specific_alert(self):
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

    def test_queue_error_cap_preserves_all_30_failures_and_updates_queue_status(self):
        window = self._make_window()
        try:
            urls = [f"https://example.com/video/{i}" for i in range(30)]
            window._queue_reset([("", u) for u in urls])
            with patch("ggu_vdod.ui.qt.dialogs._should_play_audio_alerts", return_value=False):
                for idx, u in enumerate(urls):
                    msg = "HTTP Error 429: Too Many Requests" if idx % 2 == 0 else "HTTP Error 404: Video unavailable"
                    window._queue_error_alert(u, msg)
                    window._on_queue_item_finished(u, False, "video")
            self.application.processEvents()

            # 1 active modal + 25 pending = 26 modals max; 4 suppressed in overflow
            self.assertEqual(len(window._failed_this_run), 30)
            self.assertEqual(len(window._pending_error_alerts), 25)
            self.assertGreaterEqual(window._suppressed_error_alerts, 4)
            self.assertIn("More than 25 errors occurred", window.log_box.toPlainText())

            # Active alert displays failing URL
            dialog = window._active_error_alert
            self.assertIsNotNone(dialog)
            self.assertIsNotNone(dialog.url_lbl)
            self.assertIn("https://example.com/video/0", dialog.url_lbl.text())

            # Queue table row shows concise error code/reason instead of bare "Failed"
            status_text = window.queue_table.item(0, 2).text()
            self.assertTrue(status_text.startswith("Failed [ERR_RATE_LIMITED_429]"))
            self.assertIn("ERR_RATE_LIMITED_429", window.queue_table.item(0, 2).toolTip())

            # Download complete with failures enables recovery UI cleanly
            window._on_download_complete(0, 30)
            self.assertTrue(window.queue_recovery_btn.isEnabled())
            self.assertTrue(window.recovery_banner.isVisibleTo(window))
            self.assertIn("30 item(s) failed", window.recovery_banner_lbl.text())

            # _retry_queue_after_alert clears stale _pending_error_alerts
            with patch.object(window, "_start_download"):
                window._retry_queue_after_alert()
            self.assertEqual(len(window._pending_error_alerts), 0)
        finally:
            window.close()
            self.application.processEvents()

    def test_batch_recovery_dialog_renders_copies_exports_and_retries(self):
        import json
        from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox
        from ggu_vdod.ui.qt.dialogs import BatchRecoveryDialog

        failures = [
            ("https://example.com/a", "HTTP Error 429: Too Many Requests"),
            ("https://example.com/b", "HTTP Error 404: Video unavailable"),
        ]
        dlg = BatchRecoveryDialog(failures, suppressed_count=2)
        try:
            self.assertEqual(dlg.table.rowCount(), 2)
            self.assertEqual(dlg.table.item(0, 0).text(), "https://example.com/a")
            self.assertEqual(dlg.table.item(0, 1).text(), "ERR_RATE_LIMITED_429")
            self.assertIn("429", dlg.table.item(0, 2).text())
            self.assertTrue(bool(dlg.table.item(0, 3).text()))
            self.assertIn("2 modal alert(s) suppressed", dlg.summary_lbl.text())

            dlg.copy_btn.click()
            copied = QApplication.clipboard().text()
            self.assertIn("ERR_RATE_LIMITED_429", copied)
            self.assertIn("https://example.com/b", copied)

            with tempfile.TemporaryDirectory() as tmpdir:
                json_out = Path(tmpdir) / "report.json"
                txt_out = Path(tmpdir) / "report.txt"
                with patch.object(QFileDialog, "getSaveFileName", return_value=(str(json_out), "JSON Recovery Report (*.json)")), \
                        patch.object(QMessageBox, "information"):
                    dlg._export_report()
                parsed = json.loads(json_out.read_text(encoding="utf-8"))
                self.assertEqual(parsed["total_failed"], 2)
                self.assertEqual(len(parsed["items"]), 2)

                with patch.object(QFileDialog, "getSaveFileName", return_value=(str(txt_out), "Recovery Report (*.txt)")), \
                        patch.object(QMessageBox, "information"):
                    dlg._export_report()
                txt_content = txt_out.read_text(encoding="utf-8")
                self.assertIn("ERR_RATE_LIMITED_429", txt_content)
                self.assertIn("https://example.com/a", txt_content)

            dlg.retry_btn.click()
            self.assertEqual(dlg.result(), BatchRecoveryDialog.RESULT_RETRY_FAILED)
            self.assertEqual(dlg.retry_urls, ["https://example.com/a", "https://example.com/b"])
        finally:
            dlg.close()
            self.application.processEvents()

    def test_audio_alerts_preference_persistence_and_single_item_no_double_beep(self):
        from ggu_vdod.services.errors import ErrorDetails
        from ggu_vdod.ui.qt.dialogs import ErrorAlertDialog

        window = self._make_window({"audio_alerts": False})
        try:
            self.assertFalse(window.audio_alerts_act.isChecked())
            self.assertFalse(window._settings_from_ui()["audio_alerts"])

            # Disabled audio_alerts suppresses error & success sounds
            details = ErrorDetails(
                code="ERR_TEST",
                title="Test",
                simple_message="Failed",
                recommendation="Retry",
                severity="WARNING",
                sound_type="MB_ICONEXCLAMATION",
                raw_log="raw",
                action_type="retry",
            )
            with patch("ggu_vdod.services.audio.play_error_sound") as play_err:
                dlg = ErrorAlertDialog(details, window, url="https://example.com/x")
                dlg.close()
                play_err.assert_not_called()

            with patch("ggu_vdod.services.audio.play_success_sound") as play_ok:
                window._queue_reset([("One", "https://example.com/1")])
                window._on_item_finished("https://example.com/1", True, "video")
                window._on_download_complete(1, 0)
                play_ok.assert_not_called()

            # Enabled audio_alerts plays ONCE on single-item completion (no double beep)
            window.audio_alerts_act.setChecked(True)
            self.assertTrue(window._settings_from_ui()["audio_alerts"])
            with patch("ggu_vdod.services.audio.play_success_sound") as play_ok:
                window._queue_reset([("One", "https://example.com/1")])
                window._on_item_finished("https://example.com/1", True, "video")
                window._on_download_complete(1, 0)
                play_ok.assert_called_once()
        finally:
            window.close()
            self.application.processEvents()

    def test_format_list_worker_none_extract_info_and_preview_error_classification(self):
        from ggu_vdod.ui.qt.main_window import FormatListWorker

        fake_ydl_inst = unittest.mock.MagicMock()
        fake_ydl_inst.__enter__.return_value = fake_ydl_inst
        fake_ydl_inst.__exit__.return_value = False
        fake_ydl_inst.extract_info.return_value = None
        fake_yt_dlp = unittest.mock.MagicMock()
        fake_yt_dlp.YoutubeDL.return_value = fake_ydl_inst

        worker = FormatListWorker("https://example.com/v", "None", "", "")
        failures = []
        worker.formats_failed.connect(failures.append)
        with patch("ggu_vdod.ui.qt.main_window._load_yt_dlp", return_value=fake_yt_dlp):
            worker.run()
        self.assertEqual(len(failures), 1)
        self.assertIn("no format metadata", failures[0])

        window = self._make_window()
        try:
            window._preview_token = 7
            window._batch_urls = ["https://example.com/v"]
            window._apply_preview_error(7, "HTTP Error 429: Too Many Requests")
            self.assertIn("ERR_RATE_LIMITED_429", window.preview_status.text())
        finally:
            window.close()
            self.application.processEvents()


if __name__ == "__main__":
    unittest.main()
