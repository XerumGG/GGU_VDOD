"""No-network behavior checks for the shared media preview service and UI wiring."""

import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))


class _FakeYoutubeDL:
    received_options = None
    received_url = None

    def __init__(self, options):
        type(self).received_options = options

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def extract_info(self, url, download=False):
        type(self).received_url = url
        self.assertFalse(download)
        return {
            "title": "Example video",
            "uploader": "Example creator",
            "duration": 90,
            "height": 1080,
            "extractor_key": "Youtube",
            "thumbnails": [{"url": "https://example.invalid/thumb.jpg", "width": 1280, "height": 720}],
        }

    def assertFalse(self, value):
        if value:
            raise AssertionError("The preview service must not download media")


class PreviewServiceTests(unittest.TestCase):
    @patch("ggu_vdod.preview.service.download_thumbnail_bytes", return_value=b"thumbnail-bytes")
    @patch("ggu_vdod.preview.service.yt_dlp.YoutubeDL", _FakeYoutubeDL)
    def test_fetch_preview_uses_selected_playlist_video_without_download(self, _thumbnail):
        from ggu_vdod.preview.service import fetch_preview

        preview = fetch_preview(
            "https://www.youtube.com/watch?v=tI-GAeBx0YM&list=RDabc&index=13"
        )

        self.assertEqual(_FakeYoutubeDL.received_url, "https://www.youtube.com/watch?v=tI-GAeBx0YM")
        self.assertTrue(_FakeYoutubeDL.received_options["noplaylist"])
        self.assertEqual(preview["title"], "Example video")
        self.assertEqual(preview["details"], "Example creator  •  1:30  •  1080p")
        self.assertEqual(preview["source"], "YouTube")
        self.assertEqual(preview["thumbnail_data"], b"thumbnail-bytes")

    def test_youtube_video_id_supports_shorts_live_embed_and_nocookie(self):
        from ggu_vdod.preview.metadata import preview_target_url, youtube_video_id

        cases = [
            ("https://www.youtube.com/shorts/abcDEF12345?feature=share", "abcDEF12345"),
            ("https://youtube.com/live/liveID98765?si=xyz", "liveID98765"),
            ("https://www.youtube-nocookie.com/embed/embedID0011", "embedID0011"),
            ("https://youtube-nocookie.com/watch?v=watchID2233", "watchID2233"),
            ("https://youtu.be/shortBe999?t=12", "shortBe999"),
            ("https://www.youtube.com/@creator/live", ""),
        ]
        for url, expected in cases:
            with self.subTest(url=url):
                self.assertEqual(youtube_video_id(url), expected)
        self.assertEqual(
            preview_target_url("https://www.youtube-nocookie.com/embed/embedID0011"),
            "https://www.youtube.com/watch?v=embedID0011",
        )

    @patch("ggu_vdod.preview.service.download_thumbnail_bytes", return_value=b"")
    @patch("ggu_vdod.preview.service.yt_dlp.YoutubeDL", _FakeYoutubeDL)
    def test_cookies_file_and_custom_browser_label_guard(self, _thumbnail):
        from ggu_vdod.preview.service import fetch_preview

        fetch_preview(
            "https://example.invalid/video",
            browser="Custom cookies.txt file...",
            cookies_file="/tmp/my_cookies.txt",
        )
        opts = _FakeYoutubeDL.received_options
        self.assertEqual(opts.get("cookiefile"), "/tmp/my_cookies.txt")
        self.assertNotIn("cookiesfrombrowser", opts)

        fetch_preview(
            "https://example.invalid/video",
            browser="Custom cookies.txt file...",
            cookies_file=None,
        )
        opts_no_file = _FakeYoutubeDL.received_options
        self.assertNotIn("cookiefile", opts_no_file)
        self.assertNotIn("cookiesfrombrowser", opts_no_file)

    @patch("ggu_vdod.preview.service.yt_dlp.YoutubeDL")
    @patch("ggu_vdod.preview.service.get_public_title_preview", return_value=None)
    def test_fallback2_does_not_reenable_impersonate(self, _pub, ydl_cls):
        from ggu_vdod.preview.service import PreviewError, fetch_preview

        seen_options = []

        class FailingYDL:
            def __init__(self, opts):
                seen_options.append(dict(opts))

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def extract_info(self, _url, download=False):
                # Trigger Fallback 1 on first call, then bot-check on Fallback 1 so Fallback 2 runs.
                if len(seen_options) == 1:
                    raise RuntimeError("curl_cffi TLS connect error")
                raise RuntimeError("Sign in to confirm you're not a bot")

        ydl_cls.side_effect = FailingYDL
        with self.assertRaises(PreviewError):
            fetch_preview("https://www.youtube.com/watch?v=abc12345")

        self.assertGreaterEqual(len(seen_options), 3)
        self.assertIn("impersonate", seen_options[0])
        self.assertNotIn("impersonate", seen_options[1])
        # Fallback 2 must not re-enable impersonate or generic impersonate extractor_args.
        self.assertNotIn("impersonate", seen_options[2])
        self.assertNotIn("generic", seen_options[2].get("extractor_args", {}))
        self.assertEqual(
            seen_options[2].get("extractor_args", {}).get("youtube", {}).get("player_client"),
            ["visionos", "web"],
        )

    @patch("ggu_vdod.preview.service.best_thumbnail_url", return_value="https://example.invalid/thumb.jpg")
    @patch("ggu_vdod.preview.service.download_thumbnail_bytes", return_value=b"thumb")
    @patch("ggu_vdod.preview.service.yt_dlp.YoutubeDL")
    def test_proxy_forwarded_to_thumbnail_and_public_fallback(self, ydl_cls, dl_thumb, best_thumb):
        from ggu_vdod.preview.service import fetch_preview, get_public_title_preview

        class SuccessYDL:
            def __init__(self, opts):
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def extract_info(self, _url, download=False):
                return {"title": "Proxied", "thumbnails": [{"url": "https://example.invalid/thumb.jpg"}]}

        ydl_cls.side_effect = SuccessYDL
        fetch_preview("https://example.invalid/v", proxy="http://127.0.0.1:8888")
        best_thumb.assert_called_once()
        self.assertEqual(best_thumb.call_args.kwargs.get("proxy"), "http://127.0.0.1:8888")
        dl_thumb.assert_called_once_with("https://example.invalid/thumb.jpg", proxy="http://127.0.0.1:8888")

        # Also check proxy forwarding in get_public_title_preview and metadata.open_url
        fake_response = MagicMock()
        fake_response.__enter__ = lambda s: s
        fake_response.__exit__ = lambda s, *a: False
        fake_response.headers = {"Content-Type": "text/html; charset=utf-8"}
        fake_response.read.return_value = b"<html><title>Proxy Page</title></html>"
        with patch("ggu_vdod.preview.service.open_url", return_value=fake_response) as open_url_mock:
            dl_thumb.reset_mock()
            pub = get_public_title_preview("https://example.invalid/page", proxy="http://127.0.0.1:8888")
            self.assertEqual(pub["title"], "Proxy Page")
            self.assertEqual(open_url_mock.call_args.kwargs.get("proxy"), "http://127.0.0.1:8888")
            dl_thumb.assert_called_once_with("", proxy="http://127.0.0.1:8888")

    def test_public_preview_skips_non_html_content_type(self):
        from ggu_vdod.preview.service import get_public_title_preview

        fake_response = MagicMock()
        fake_response.__enter__ = lambda s: s
        fake_response.__exit__ = lambda s, *a: False
        fake_response.headers = {"Content-Type": "video/mp4"}
        with patch("ggu_vdod.preview.service.open_url", return_value=fake_response):
            result = get_public_title_preview("https://example.invalid/video.mp4")
        self.assertIsNone(result)
        fake_response.read.assert_not_called()

    @patch("ggu_vdod.preview.service.download_thumbnail_bytes", return_value=b"")
    @patch("ggu_vdod.preview.service.yt_dlp.YoutubeDL")
    def test_playlist_generator_not_exhausted_by_fallback_default(self, ydl_cls, _thumb):
        from ggu_vdod.preview.service import fetch_preview

        def entry_gen():
            yield {"id": "other1", "title": "First Entry"}
            yield {"id": "other2", "title": "Second Entry"}

        class GenYDL:
            def __init__(self, _opts):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def extract_info(self, _url, download=False):
                return {"_type": "playlist", "entries": entry_gen()}

        ydl_cls.side_effect = GenYDL
        # Selected video id "missingID" isn't in entries -> should fall back to First Entry, not raw playlist dict
        preview = fetch_preview("https://www.youtube.com/watch?v=missingID&list=PL123")
        self.assertEqual(preview["title"], "First Entry")

    @patch("ggu_vdod.preview.service.download_thumbnail_bytes", return_value=b"")
    @patch("ggu_vdod.preview.service.yt_dlp.YoutubeDL", _FakeYoutubeDL)
    def test_respects_auth_mode_for_domain_credentials(self, _thumb):
        from ggu_vdod.preview.service import fetch_preview

        with patch("ggu_vdod.auth.manager.AuthManager.resolve_domain_session", return_value={
            "account_label": "user",
            "secret": "pass123",
            "auth_mode": "browser_cookie",
        }):
            fetch_preview("https://example.invalid/video")
        self.assertNotIn("username", _FakeYoutubeDL.received_options)
        self.assertNotIn("password", _FakeYoutubeDL.received_options)

        with patch("ggu_vdod.auth.manager.AuthManager.resolve_domain_session", return_value={
            "account_label": "user",
            "secret": "pass123",
            "auth_mode": "credentials",
        }):
            fetch_preview("https://example.invalid/video")
        self.assertEqual(_FakeYoutubeDL.received_options.get("username"), "user")
        self.assertEqual(_FakeYoutubeDL.received_options.get("password"), "pass123")


class QtPreviewAndWiringTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ggu_vdod.ui.qt.application import create_qt_application

        cls.application = create_qt_application([])

    def setUp(self):
        from ggu_vdod.ui.qt.main_window import QtMainWindow

        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self._env_patch = patch.dict(os.environ, {"LOCALAPPDATA": self._tmp.name})
        self._env_patch.start()
        self.window = QtMainWindow(
            settings={"last_update_check": int(time.time())},
            persist_settings=False,
        )

    def tearDown(self):
        if self.window is not None:
            self.window.close()
            self.window.deleteLater()
            self.window = None
        self.application.processEvents()
        self.application.processEvents()
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_preview_cookie_args_maps_custom_cookies_label_to_none(self):
        self.window.cookie_browser_combo.setCurrentText("Custom cookies.txt file...")
        self.window._custom_cookies_file = "/tmp/custom_cookies.txt"
        browser, cookies_file = self.window._preview_cookie_args()
        self.assertEqual(browser, "None")
        self.assertEqual(cookies_file, "/tmp/custom_cookies.txt")

    def test_pending_preview_retriggers_when_active_worker_finishes(self):
        class FakeRunningWorker:
            def isRunning(self):
                return True

            def deleteLater(self):
                pass

        fake_worker = FakeRunningWorker()
        self.window._preview_workers.add(fake_worker)
        self.window.url_text.setPlainText("https://example.invalid/second")
        self.window._start_preview()
        self.assertEqual(self.window._pending_preview_url, "https://example.invalid/second")

        with patch.object(self.window, "_start_preview") as start_mock:
            self.window._on_preview_worker_finished(fake_worker)
        start_mock.assert_called_once()
        self.assertEqual(self.window._pending_preview_url, "")

    def test_on_queue_progress_uses_queue_rows_for_url(self):
        self.window._queue_reset([("", "https://a/1"), ("", "https://b/2")])
        self.window._on_queue_progress(
            {"url": "https://b/2", "item_index": 1, "progress": 75.0, "download_rate": "5 MB/s", "eta": "0:10"}
        )
        self.assertEqual(self.window.queue_table.item(0, 3).text(), "—")
        self.assertEqual(self.window.queue_table.item(1, 3).text(), "75%")

    def test_on_item_finished_uses_payload_without_reading_engine_last_result(self):
        fake_worker = MagicMock(settings={"format": "video"})
        fake_worker.isRunning.return_value = False
        self.window._download_worker = fake_worker
        # Deliberately poison engine.last_result to ensure it is never read.
        self.window._download_worker.engine.last_result = {
            "output_dir": "WRONG_DIR",
            "final_file": "WRONG_FILE",
        }
        with patch("ggu_vdod.ui.qt.main_window.update_history_entry") as update_mock, \
                patch.object(self.window, "_play_notification_sound"):
            self.window._on_item_finished(
                "https://example.invalid/v",
                True,
                "video",
                {"title": "Resolved Title", "output_dir": "/out", "final_file": "/out/vid.mp4"},
            )
        self.window._download_worker = None
        update_mock.assert_called_once()
        kwargs = update_mock.call_args.kwargs
        self.assertEqual(kwargs["title"], "Resolved Title")
        self.assertEqual(kwargs["output_dir"], "/out")
        self.assertEqual(kwargs["final_file"], "/out/vid.mp4")

    def test_cancel_download_does_not_block_ui_thread_for_ffmpeg_kill(self):
        fake_worker = MagicMock()
        fake_worker.isRunning.return_value = False
        self.window._download_worker = fake_worker
        with patch("ggu_vdod.ui.qt.main_window._kill_own_ffmpeg_children") as kill_mock, \
                patch("threading.Thread") as thread_cls:
            self.window._cancel_download()
        self.window._download_worker = None
        fake_worker.cancel.assert_called_once()
        kill_mock.assert_not_called()
        thread_cls.assert_called_once()
        self.assertEqual(thread_cls.call_args.kwargs.get("target"), kill_mock)
        thread_cls.return_value.start.assert_called_once()


class QtDownloadWorkerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ggu_vdod.ui.qt.application import create_qt_application

        cls.application = create_qt_application([])

    def test_qt_download_worker_emits_4arg_item_finished_payload(self):
        from ggu_vdod.ui.qt.main_window import QtDownloadWorker

        worker = QtDownloadWorker(["https://example.invalid/v"], {"format": "video", "single_only": True})
        received = []
        worker.item_finished.connect(lambda u, s, f, r: received.append((u, s, f, r)))

        def fake_process(url, _settings):
            worker.engine.last_result = {
                "title": "Video Title",
                "output_dir": "/tmp/out",
                "final_file": "/tmp/out/vid.mp4",
            }
            if worker.engine.current_job is not None:
                worker.engine.current_job.mark_completed(final_file="/tmp/out/vid.mp4", title="Video Title")

        with patch("ggu_vdod.download.engine.load_yt_dlp", return_value=object()), \
                patch.object(worker.engine, "process_url", side_effect=fake_process):
            worker.run()

        self.assertEqual(len(received), 1)
        url, succeeded, fmt, payload = received[0]
        self.assertEqual(url, "https://example.invalid/v")
        self.assertTrue(succeeded)
        self.assertEqual(fmt, "video")
        self.assertEqual(payload.get("title"), "Video Title")
        self.assertEqual(payload.get("output_dir"), "/tmp/out")
        self.assertEqual(payload.get("final_file"), "/tmp/out/vid.mp4")


if __name__ == "__main__":
    unittest.main()
