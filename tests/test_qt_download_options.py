"""Regression coverage for Qt settings restoration and yt-dlp option construction."""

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


class QtDownloadOptionTests(unittest.TestCase):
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
            patch("ggu_vdod.download.engine.DownloadEngine._resolve_ffprobe_path", return_value=None),
        ]
        for p in self._patches:
            p.start()

        isolated_mgr = manager.SettingsManager()
        mgr_patches = [
            patch("ggu_vdod.config.manager.settings_manager", isolated_mgr),
            patch("ggu_vdod.ui.qt.main_window.settings_manager", isolated_mgr),
            patch("ggu_vdod.ui.qt.main_window.QtMainWindow._run_scheduled_update_check", lambda _self: None),
        ]
        for p in mgr_patches:
            p.start()
            self._patches.append(p)
        from ggu_vdod.services.i18n import i18n

        self._prev_lang = i18n.get_active_language()
        i18n.set_language("en", save_pref=False)
        self._windows = []

    def tearDown(self):
        from ggu_vdod.services.i18n import i18n

        for window in self._windows:
            self._close_window(window)
        self._windows.clear()
        for thread in threading.enumerate():
            if thread.name == "ggu-close-cleanup" and thread.is_alive():
                thread.join(timeout=2.0)
        i18n.set_language(self._prev_lang, save_pref=False)
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _close_window(self, window):
        if window is None:
            return
        from PySide6.QtCore import QEvent

        try:
            scheduled_timer = getattr(window, "_scheduled_update_timer", None)
            if scheduled_timer is not None:
                scheduled_timer.stop()
            self.application.removeEventFilter(window)
            window.close()
            window.deleteLater()
        except RuntimeError:
            pass
        self.application.sendPostedEvents(None, int(QEvent.Type.DeferredDelete))
        self.application.processEvents()
        self.application.processEvents()

    def test_audio_preferences_restore_the_audio_controls(self):
        from ggu_vdod.ui.qt.main_window import QtMainWindow

        window = QtMainWindow(settings={
            "format": "audio",
            "quality": "320 kbps (Best)",
            "output_format": "MP3",
            "last_update_check": int(time.time()),
        }, persist_settings=False)
        self._windows.append(window)
        self.assertFalse(window.video_radio.isChecked())
        self.assertTrue(window.audio_radio.isChecked())
        self.assertEqual(window.quality_combo.currentText(), "320 kbps (Best)")
        self.assertEqual(window.output_format_combo.currentText(), "MP3")

    def test_saved_zoom_shortcut_and_scroll_speed_are_applied(self):
        from PySide6.QtGui import QAction
        from ggu_vdod.ui.qt.main_window import QtMainWindow

        window = QtMainWindow(settings={
            "key_bindings": {"zoom_in": "None", "zoom_out": "Ctrl + -", "zoom_reset": "Ctrl + 0"},
            "scroll_speed": 4,
            "last_update_check": int(time.time()),
        }, persist_settings=False)
        self._windows.append(window)
        actions = {action.text(): action for action in window.findChildren(QAction)}
        self.assertEqual(actions["Zoom in"].shortcuts(), [])
        self.assertEqual(window.content_scroll.verticalScrollBar().singleStep(), 48)

    def test_video_quality_requests_the_exact_height_before_fallback(self):
        import ggu_vdod.ui.qt.main_window as module

        captured = []

        class FakeYDL:
            def __init__(self, options):
                self.options = options
                self.params = options
                self.postprocessors = []
                captured.append(self)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def add_post_processor(self, postprocessor):
                self.postprocessors.append(postprocessor)

            def extract_info(self, _url, download=False):
                self.download = download
                # Simulate a finished merge so the engine's integrity gate passes.
                target = os.path.join(output_dir, "simulated_output.mp4")
                with open(target, "wb") as handle:
                    handle.write(os.urandom(64 * 1024))
                return {
                    "requested_formats": [{"format_id": "401", "height": 2160, "resolution": "3840x2160", "ext": "webm", "vcodec": "av01"}],
                    "filepath": target,
                }

        class FakeYTDLP:
            YoutubeDL = FakeYDL

        import ggu_vdod.download.engine as engine_module
        original_ytdlp = engine_module.yt_dlp
        engine_module.yt_dlp = FakeYTDLP
        try:
            with tempfile.TemporaryDirectory() as output_dir:
                settings = self._settings(output_dir, quality="2160p (4K)", output_format="MP4")
                worker = module.QtDownloadWorker(["https://example.invalid/video"], settings)
                worker._process_single_url("https://example.invalid/video", settings)
            self.assertIn("bestvideo[height=2160]", captured[0].options["format"])
            self.assertIn("bestvideo[height<=2160]", captured[0].options["format"])
            self.assertEqual(captured[0].options["format_sort"][0], "res:2160")
            self.assertTrue(captured[0].download)
        finally:
            engine_module.yt_dlp = original_ytdlp

    def test_audio_targets_use_the_generic_ffmpeg_converter(self):
        import ggu_vdod.ui.qt.main_window as module
        from ggu_vdod.conversion.options import FFmpegCustomAudioConvertPP

        captured = []

        class FakeYDL:
            def __init__(self, options):
                self.options = options
                self.params = options
                self.postprocessors = []
                captured.append(self)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def add_post_processor(self, postprocessor):
                self.postprocessors.append(postprocessor)

            def extract_info(self, _url, download=False):
                # Simulate a finished audio conversion so the integrity gate passes.
                target = os.path.join(output_dir, "simulated_audio.wma")
                with open(target, "wb") as handle:
                    handle.write(os.urandom(64 * 1024))
                return {
                    "requested_formats": [{"format_id": "251", "ext": "webm", "vcodec": "none", "acodec": "opus"}],
                    "filepath": target,
                }

        class FakeYTDLP:
            YoutubeDL = FakeYDL

        import ggu_vdod.download.engine as engine_module
        original_ytdlp = engine_module.yt_dlp
        engine_module.yt_dlp = FakeYTDLP
        try:
            with tempfile.TemporaryDirectory() as output_dir:
                settings = self._settings(output_dir, format_type="audio", quality="320 kbps (Best)", output_format="WMA")
                worker = module.QtDownloadWorker(["https://example.invalid/audio"], settings)
                worker._process_single_url("https://example.invalid/audio", settings)
            self.assertEqual(captured[0].options["format"], "bestaudio[protocol^=http]/bestaudio/best")
            self.assertTrue(any(isinstance(item, FFmpegCustomAudioConvertPP) for item in captured[0].postprocessors))
        finally:
            engine_module.yt_dlp = original_ytdlp

    @staticmethod
    def _settings(output_dir, format_type="video", quality="Best available", output_format="MP4"):
        return {
            "format": format_type,
            "quality": quality,
            "output_format": output_format,
            "output_dir": output_dir,
            "ffmpeg_path": "",
            "single_only": True,
            "filename_pattern": "",
            "cookies_browser": "None",
            "cookies_file": "",
            "proxy": "",
            "embed_subtitles": False,
            "auto_subtitles": False,
            "subtitle_langs": "en.*",
            "embed_metadata": False,
            "embed_thumbnail": False,
            "live_start_from_beginning": False,
            "exact_format_id": "",
            "video_codec": "Auto",
            "video_bitrate": "",
            "conversion_resolution": "Source",
            "frame_rate": "Source",
            "sample_rate": "Source",
            "channels": "Source",
            "compression_level": "Auto",
            "clean_sidecars": False,
        }

    def test_youtube_alt_clients_uses_visionos(self):
        import ggu_vdod.ui.qt.main_window as module
        captured = []

        class FakeYDL:
            def __init__(self, options):
                self.options = options
                self.params = options
                captured.append(self)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def extract_info(self, _url, download=False):
                target = os.path.join(output_dir, "simulated.mp4")
                with open(target, "wb") as f:
                    f.write(os.urandom(64 * 1024))
                return {"requested_formats": [{"format_id": "401", "height": 2160}], "filepath": target}

        class FakeYTDLP:
            YoutubeDL = FakeYDL

        import ggu_vdod.download.engine as engine_module
        original_ytdlp = engine_module.yt_dlp
        engine_module.yt_dlp = FakeYTDLP
        try:
            with tempfile.TemporaryDirectory() as output_dir:
                settings = self._settings(output_dir, quality="2160p (4K)")
                settings["youtube_alt_clients"] = True
                worker = module.QtDownloadWorker(["https://example.invalid/video"], settings)
                worker._process_single_url("https://example.invalid/video", settings)
            clients = captured[0].options.get("extractor_args", {}).get("youtube", {}).get("player_client", [])
            self.assertIn("visionos", clients)
            self.assertNotIn("android", clients)
        finally:
            engine_module.yt_dlp = original_ytdlp


if __name__ == "__main__":
    unittest.main()
