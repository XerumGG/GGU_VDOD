"""Regression coverage for native popup controls and package-update UI state."""

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))


class QtPopupAndUpdateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ggu_vdod.ui.qt.application import create_qt_application

        cls.application = create_qt_application([])

    def setUp(self):
        from ggu_vdod.config import manager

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

    def tearDown(self):
        from PySide6.QtCore import QEvent

        self.application.sendPostedEvents(None, int(QEvent.Type.DeferredDelete))
        self.application.processEvents()
        self.application.processEvents()
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _close_dialog(self, dialog):
        if dialog is None:
            return
        from PySide6.QtCore import QEvent

        try:
            dialog.close()
            dialog.deleteLater()
        except RuntimeError:
            pass
        self.application.sendPostedEvents(None, int(QEvent.Type.DeferredDelete))
        self.application.processEvents()
        self.application.processEvents()

    def test_custom_dialogs_receive_native_minimize_maximize_and_close_controls(self):
        from PySide6.QtCore import Qt
        from ggu_vdod.ui.qt.dialogs import KeyBindingsDialog

        dialog = KeyBindingsDialog()
        try:
            dialog.show()
            self.application.processEvents()
            flags = dialog.windowFlags()
            self.assertTrue(flags & Qt.WindowType.WindowMinimizeButtonHint)
            self.assertTrue(flags & Qt.WindowType.WindowMaximizeButtonHint)
            self.assertTrue(flags & Qt.WindowType.WindowCloseButtonHint)
            self.assertTrue(dialog.isSizeGripEnabled())
        finally:
            self._close_dialog(dialog)

    def test_update_button_enables_only_for_supported_available_updates(self):
        from ggu_vdod.ui.qt.dialogs import UpdateCheckDialog

        with patch.object(UpdateCheckDialog, "_check_versions"):
            dialog = UpdateCheckDialog()
        try:
            dialog._populate_results([
                ("curl_cffi", "dependency", "0.15.0", "0.16.0", "Update available"),
                ("FFmpeg", "binary", "Ready", "Latest Build", "Ready"),
            ])
            self.assertTrue(dialog.update_btn.isEnabled())
            self.assertIn("1 available", dialog.update_btn.text())
            self.assertFalse(hasattr(dialog, "worker"))
        finally:
            self._close_dialog(dialog)

    def test_frozen_app_prepends_bundled_qt_directory(self):
        import ggu_vdod.ui.qt.application as qt_application

        with tempfile.TemporaryDirectory() as temp_dir:
            exe_dir = Path(temp_dir)
            qt_dir = exe_dir / "_internal" / "PySide6"
            shiboken_dir = exe_dir / "_internal" / "shiboken6"
            qt_dir.mkdir(parents=True)
            shiboken_dir.mkdir(parents=True)
            for name in ("Qt6Core.dll", "pyside6.abi3.dll"):
                (qt_dir / name).write_bytes(b"placeholder")
            (shiboken_dir / "shiboken6.abi3.dll").write_bytes(b"placeholder")
            fake_handle = object()
            fake_native_handles = []
            with patch.object(qt_application.sys, "frozen", True, create=True), \
                    patch.object(qt_application.sys, "executable", str(exe_dir / "GGU_VDOD.exe")), \
                    patch.object(qt_application.os, "add_dll_directory", return_value=fake_handle) as add_dll, \
                    patch.object(qt_application, "_load_native_library", side_effect=lambda path: fake_native_handles.append(path) or path) as win_dll, \
                    patch.dict(qt_application.os.environ, {"PATH": "existing-path"}, clear=False):
                before = len(qt_application._QT_DLL_HANDLES)
                qt_application._prepare_bundled_qt_dll_search_path()
                self.assertEqual(len(qt_application._QT_DLL_HANDLES), before + 3)
                self.assertEqual([call.args[0] for call in add_dll.call_args_list], [
                    str(exe_dir / "_internal"), str(shiboken_dir), str(qt_dir),
                ])
                self.assertEqual([Path(item).name for item in fake_native_handles], [
                    "shiboken6.abi3.dll", "Qt6Core.dll", "pyside6.abi3.dll",
                ])
                self.assertTrue(win_dll.call_count == 3)
                self.assertTrue(qt_application.os.environ["PATH"].startswith(str(qt_dir)))

    def test_update_check_worker_reports_network_errors_instead_of_up_to_date(self):
        import urllib.error
        from ggu_vdod.ui.qt.dialogs import UpdateCheckDialog, UpdateCheckWorker

        worker = UpdateCheckWorker()
        results_seen = []
        failed_seen = []
        worker.results_ready.connect(results_seen.append)
        worker.failed.connect(failed_seen.append)

        with patch("ggu_vdod.ui.qt.dialogs.get_installed_component_version", return_value="2026.1.1"), \
                patch("urllib.request.urlopen", side_effect=urllib.error.URLError("offline")):
            worker.run()

        self.assertEqual(len(results_seen), 1)
        self.assertEqual(len(failed_seen), 1)
        pypi_rows = [row for row in results_seen[0] if row[0] not in ("FFmpeg", "FFprobe")]
        self.assertTrue(all(row[4].startswith("Check failed") for row in pypi_rows))
        self.assertFalse(any(row[4] == "Up to date" for row in pypi_rows))

        with patch.object(UpdateCheckDialog, "_check_versions"):
            dialog = UpdateCheckDialog()
        try:
            dialog._populate_results(results_seen[0])
            dialog._on_check_failed(failed_seen[0])
            self.assertFalse(dialog.update_btn.isEnabled())
            self.assertEqual(dialog.update_btn.text(), "Update check incomplete")
            self.assertIn("Update check warning", dialog.update_note.text())
        finally:
            self._close_dialog(dialog)

    def test_package_update_worker_failure_preserves_full_pip_details(self):
        from ggu_vdod.ui.qt.dialogs import UpdateCheckDialog

        with patch.object(UpdateCheckDialog, "_check_versions"):
            dialog = UpdateCheckDialog()
        try:
            dialog._populate_results([
                ("yt-dlp", "runtime dependency", "2025.1.1", "2026.1.1", "Update available"),
            ])
            full_output = "ERROR: ResolutionImpossible\nCould not find matching distribution\nExit code 1"
            dialog._on_package_updated("yt-dlp", False, full_output)
            self.assertIn("ERROR: ResolutionImpossible", dialog.update_note.text())
            self.assertIn("Exit code 1", dialog.update_note.text())
        finally:
            self._close_dialog(dialog)

    def test_probe_platforms_and_library_workers_emit_failed_and_update_ui(self):
        from ggu_vdod.ui.qt.dialogs import (
            DeepMediaInspectorDialog, LibraryDialog, LibraryScanWorker,
            MediaProbeWorker, SupportedPlatformsDialog, SupportedPlatformsWorker,
        )

        # MediaProbeWorker.failed -> DeepMediaInspectorDialog updates labels out of analyzing state
        probe_worker = MediaProbeWorker("C:/missing/video.mp4")
        probe_errs = []
        probe_worker.failed.connect(probe_errs.append)
        with patch("ggu_vdod.services.probe.probe_media_file", side_effect=RuntimeError("ffprobe crashed")):
            probe_worker.run()
        self.assertEqual(probe_errs, ["ffprobe crashed"])

        with patch.object(DeepMediaInspectorDialog, "_start_probe"):
            inspector = DeepMediaInspectorDialog("C:/missing/video.mp4")
        try:
            inspector._on_probe_failed("ffprobe crashed")
            self.assertNotIn("Inspecting", inspector.title_lbl.text())
            self.assertEqual(inspector.health_badge.text(), "PROBE FAILED")
        finally:
            self._close_dialog(inspector)

        # SupportedPlatformsWorker.failed -> SupportedPlatformsDialog updates count_label
        plat_worker = SupportedPlatformsWorker()
        plat_errs = []
        plat_worker.failed.connect(plat_errs.append)
        with patch("yt_dlp.list_extractors", side_effect=RuntimeError("extractor list broken")):
            plat_worker.run()
        self.assertEqual(plat_errs, ["extractor list broken"])

        with patch.object(SupportedPlatformsDialog, "_start_loading"):
            plat_dlg = SupportedPlatformsDialog()
        try:
            plat_dlg._on_extractors_failed("extractor list broken")
            self.assertIn("Failed to load extractors", plat_dlg.count_label.text())
        finally:
            self._close_dialog(plat_dlg)

        # LibraryScanWorker.failed -> LibraryDialog updates status_label
        missing_dir = str(Path(self._tmp.name) / "nonexistent_library")
        lib_worker = LibraryScanWorker(missing_dir)
        lib_errs = []
        lib_worker.failed.connect(lib_errs.append)
        lib_worker.run()
        self.assertEqual(len(lib_errs), 1)

        with patch.object(LibraryDialog, "_scan_files"):
            lib_dlg = LibraryDialog(output_dir=missing_dir)
        try:
            lib_dlg._on_library_scan_failed(lib_errs[0])
            self.assertIn("Scan failed", lib_dlg.status_label.text())
        finally:
            self._close_dialog(lib_dlg)

    def test_update_banner_word_wrap_details_button_and_main_window_guards(self):
        from PySide6.QtWidgets import QApplication
        from ggu_vdod.ui.qt.main_window import QtMainWindow
        from ggu_vdod.ui.qt.update_banner import UpdateBanner

        banner = UpdateBanner()
        try:
            self.assertTrue(banner.status_label.wordWrap())
            self.assertTrue(banner.details_btn.isHidden())

            banner.show_error(
                "Verification failed",
                raw_details="SHA256 mismatch for https://user:secret@example.com/setup.exe",
            )
            self.assertFalse(banner.details_btn.isHidden())
            self.assertNotIn("secret", banner._error_raw_details)
            self.assertIn("[REDACTED]", banner._error_raw_details)

            banner.show_available({"tag_name": "v9.9.9"})
            self.assertTrue(banner.details_btn.isHidden())
        finally:
            banner.close()
            banner.deleteLater()

        with patch.object(QtMainWindow, "_run_scheduled_update_check", lambda _self: None):
            window = QtMainWindow(settings={"last_update_check": 9999999999}, persist_settings=False)
        try:
            # Non-dict release must not crash
            window._on_update_check_done(None)
            self.assertEqual(window.update_banner._current_state, "error")

            # Launch update verification failure surfaces detailed reason on banner
            fake_exe = Path(self._tmp.name) / "bad_setup.exe"
            fake_exe.write_bytes(b"not an exe")
            window._launch_update(str(fake_exe))
            self.assertEqual(window.update_banner._current_state, "error")
            self.assertFalse(fake_exe.exists())
        finally:
            QApplication.instance().removeEventFilter(window)
            window.close()
            window.deleteLater()
            self.application.processEvents()


if __name__ == "__main__":
    unittest.main()
