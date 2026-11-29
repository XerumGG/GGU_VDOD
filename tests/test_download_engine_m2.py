"""Milestone 2 tests for DownloadEngine and DownloadJob model fixes."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

import ggu_vdod.download.engine as engine_module  # noqa: E402
from ggu_vdod.download.engine import DownloadEngine, expand_playlist_urls, kill_own_ffmpeg_children  # noqa: E402
from ggu_vdod.download.model import DownloadJob, JobStatus, make_job  # noqa: E402


class _FakeYDLBase:
    def __init__(self, options):
        self.options = options
        self.params = options
        self.postprocessors = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def add_post_processor(self, postprocessor):
        self.postprocessors.append(postprocessor)


class JobModelAndCallbackTests(unittest.TestCase):
    def test_run_queue_populates_jobs_and_copies_result_per_item(self):
        delivered = []

        def on_finished(url, succeeded, format_type, result):
            delivered.append((url, succeeded, format_type, result))

        engine = DownloadEngine({"format": "video"}, on_item_finished=on_finished)
        results_by_url = {
            "https://example.com/1": {"title": "First Video", "output_dir": "/out/1", "final_file": "/out/1/a.mp4"},
            "https://example.com/2": {"title": "Second Video", "output_dir": "/out/2", "final_file": "/out/2/b.mp4"},
        }

        def fake_process(url, _settings):
            res = results_by_url[url]
            if engine.current_job is not None:
                engine.current_job.title = res["title"]
                engine.current_job.output_dir = res["output_dir"]
                engine.current_job.final_file = res["final_file"]
            engine.last_result = dict(res)

        with mock.patch("ggu_vdod.download.engine.load_yt_dlp", return_value=object()), \
                mock.patch.object(engine, "process_url", side_effect=fake_process):
            ok, fail = engine.run_queue(["https://example.com/1", "https://example.com/2"])

        self.assertEqual((ok, fail), (2, 0))
        self.assertEqual(len(delivered), 2)

        # Item 1 result must remain intact after item 2 ran
        self.assertEqual(delivered[0][0], "https://example.com/1")
        self.assertTrue(delivered[0][1])
        self.assertEqual(delivered[0][2], "video")
        self.assertEqual(delivered[0][3]["title"], "First Video")
        self.assertEqual(delivered[0][3]["final_file"], "/out/1/a.mp4")
        self.assertEqual(delivered[0][3]["job"]["status"], JobStatus.COMPLETED.value)

        self.assertEqual(delivered[1][3]["title"], "Second Video")
        self.assertEqual(delivered[1][3]["final_file"], "/out/2/b.mp4")
        self.assertEqual(engine.jobs["https://example.com/1"].status, JobStatus.COMPLETED)
        self.assertEqual(engine.jobs["https://example.com/2"].status, JobStatus.COMPLETED)

    def test_legacy_three_arg_on_item_finished_remains_supported(self):
        legacy_calls = []

        def on_finished_3(url, succeeded, format_type):
            legacy_calls.append((url, succeeded, format_type))

        engine = DownloadEngine({"format": "audio"}, on_item_finished=on_finished_3)
        with mock.patch("ggu_vdod.download.engine.load_yt_dlp", return_value=object()), \
                mock.patch.object(engine, "process_url", return_value=None):
            ok, fail = engine.run_queue(["https://example.com/audio"])

        self.assertEqual((ok, fail), (1, 0))
        self.assertEqual(legacy_calls, [("https://example.com/audio", True, "audio")])

    def test_failed_item_updates_job_error_and_clears_last_result(self):
        delivered = []
        engine = DownloadEngine(
            {"format": "video"},
            on_item_finished=lambda url, ok, fmt, res: delivered.append((url, ok, fmt, res)),
        )
        engine.last_result = {"title": "Stale", "output_dir": "x", "final_file": "x.mp4"}

        with mock.patch("ggu_vdod.download.engine.load_yt_dlp", return_value=object()), \
                mock.patch.object(engine, "process_url", side_effect=RuntimeError("HTTP Error 404: Not Found")):
            ok, fail = engine.run_queue(["https://example.com/missing"])

        self.assertEqual((ok, fail), (0, 1))
        self.assertEqual(engine.last_result, {})
        self.assertEqual(engine.jobs["https://example.com/missing"].status, JobStatus.FAILED)
        self.assertIn("404", engine.jobs["https://example.com/missing"].error)
        self.assertEqual(delivered[0][3]["job"]["status"], JobStatus.FAILED.value)
        self.assertIn("404", delivered[0][3]["error"])


class TimestampCutterTests(unittest.TestCase):
    def test_uses_download_ranges_when_available_without_global_postprocessor_args(self):
        captured = []

        class FakeYDL(_FakeYDLBase):
            def __init__(self, options):
                super().__init__(options)
                captured.append(self)

            def extract_info(self, _url, download=False):
                target = os.path.join(output_dir, "clip.mp4")
                with open(target, "wb") as handle:
                    handle.write(os.urandom(40 * 1024))
                return {"title": "Clip", "filepath": target}

        class FakeUtils:
            @staticmethod
            def download_range_func(chapters, ranges, from_info=False):
                return ("range_fn", chapters, ranges, from_info)

        class FakeYTDLP:
            YoutubeDL = FakeYDL
            utils = FakeUtils

        original_ytdlp = engine_module.yt_dlp
        engine_module.yt_dlp = FakeYTDLP
        try:
            with tempfile.TemporaryDirectory() as output_dir, \
                    mock.patch.object(DownloadEngine, "_resolve_ffprobe_path", return_value=None):
                engine = DownloadEngine({})
                settings = {
                    "format": "video",
                    "output_format": "MP4",
                    "output_dir": output_dir,
                    "embed_thumbnail": True,
                    "video_codec": "H.264",
                    "start_time": "00:10",
                    "end_time": "00:25",
                    "clean_sidecars": False,
                }
                engine.process_url("https://example.com/v", settings)
                opts = captured[0].options
                self.assertNotIn("postprocessor_args", opts)
                self.assertEqual(opts["download_ranges"], ("range_fn", None, [(10.0, 25.0)], False))
                self.assertTrue(opts["force_keyframes_at_cuts"])
                # Custom PP must not double-trim when download_ranges is active
                pp = captured[0].postprocessors[0]
                self.assertFalse(getattr(pp, "trim_args", None))
        finally:
            engine_module.yt_dlp = original_ytdlp

    def test_falls_back_to_pp_trim_args_without_download_range_func(self):
        captured = []
        created_pps = []

        class FakeYDL(_FakeYDLBase):
            def __init__(self, options):
                super().__init__(options)
                captured.append(self)

            def extract_info(self, _url, download=False):
                target = os.path.join(output_dir, "clip.mp4")
                with open(target, "wb") as handle:
                    handle.write(os.urandom(40 * 1024))
                return {"title": "Clip", "filepath": target}

        class FakeYTDLP:
            YoutubeDL = FakeYDL

        def fake_reencode_pp(ydl, target_ext, video_args, trim_args=None):
            obj = mock.Mock(ydl=ydl, target_ext=target_ext, video_args=video_args, trim_args=trim_args)
            created_pps.append(obj)
            return obj

        original_ytdlp = engine_module.yt_dlp
        engine_module.yt_dlp = FakeYTDLP
        try:
            with tempfile.TemporaryDirectory() as output_dir, \
                    mock.patch.object(DownloadEngine, "_resolve_ffprobe_path", return_value=None), \
                    mock.patch.object(engine_module, "FFmpegCustomReencodePP", side_effect=fake_reencode_pp):
                engine = DownloadEngine({})
                settings = {
                    "format": "video",
                    "output_format": "MP4",
                    "output_dir": output_dir,
                    "embed_thumbnail": True,
                    "start_time": "10s",
                    "end_time": "25s",
                    "clean_sidecars": False,
                }
                engine.process_url("https://example.com/v", settings)
                opts = captured[0].options
                self.assertNotIn("postprocessor_args", opts)
                self.assertNotIn("download_ranges", opts)
                self.assertNotIn("recode_video", opts)
                self.assertEqual(len(created_pps), 1)
                self.assertEqual(created_pps[0].trim_args, ["-ss", "10.0", "-to", "25.0"])
        finally:
            engine_module.yt_dlp = original_ytdlp


class FormatFallbackOrderTests(unittest.TestCase):
    def test_best_height_fallback_precedes_unconstrained_bestvideo(self):
        captured = []

        class FakeYDL(_FakeYDLBase):
            def __init__(self, options):
                super().__init__(options)
                captured.append(self)

            def extract_info(self, _url, download=False):
                target = os.path.join(output_dir, "video.mp4")
                with open(target, "wb") as handle:
                    handle.write(os.urandom(40 * 1024))
                return {"title": "Vid", "filepath": target}

        class FakeYTDLP:
            YoutubeDL = FakeYDL

        original_ytdlp = engine_module.yt_dlp
        engine_module.yt_dlp = FakeYTDLP
        try:
            with tempfile.TemporaryDirectory() as output_dir, \
                    mock.patch.object(DownloadEngine, "_resolve_ffprobe_path", return_value=None):
                engine = DownloadEngine({})
                engine.process_url("https://example.com/v", {
                    "format": "video",
                    "quality": "720p",
                    "output_format": "MP4",
                    "output_dir": output_dir,
                    "clean_sidecars": False,
                })
                fmt = captured[0].options["format"]
                idx_capped = fmt.index("/best[height<=720]")
                idx_unconstrained = fmt.index("/bestvideo+bestaudio")
                self.assertLess(idx_capped, idx_unconstrained)
        finally:
            engine_module.yt_dlp = original_ytdlp

    def test_warns_when_selected_height_exceeds_or_falls_below_requested(self):
        logs = []
        engine = DownloadEngine({}, log=logs.append)
        engine._report_selected_format(
            {"requested_formats": [{"format_id": "137", "height": 1080, "vcodec": "h264", "ext": "mp4"}]},
            {"quality": "720p"},
            "mp4",
        )
        self.assertTrue(any("[WARNING]" in line and "720p" in line and "1080p" in line for line in logs))

        logs.clear()
        engine._report_selected_format(
            {"requested_formats": [{"format_id": "135", "height": 480, "vcodec": "h264", "ext": "mp4"}]},
            {"quality": "720p"},
            "mp4",
        )
        self.assertTrue(any("[WARNING]" in line and "720p" in line and "480p" in line for line in logs))


class RetryAndBackoffTests(unittest.TestCase):
    def test_http_429_retries_with_exponential_backoff_and_preserves_error(self):
        sleeps = []
        errors = []
        engine = DownloadEngine({}, error=lambda u, m: errors.append((u, m)))
        with mock.patch.object(engine, "_sleep", side_effect=lambda s: sleeps.append(s) or True), \
                mock.patch.object(engine, "process_url", side_effect=RuntimeError("HTTP Error 429: Too Many Requests")):
            ok = engine._download_with_retries("https://example.com/429")

        self.assertFalse(ok)
        self.assertEqual(len(sleeps), engine_module.MAX_RETRIES - 1)
        self.assertEqual(sleeps, [5.0, 10.0, 20.0, 40.0])
        self.assertEqual(len(errors), 1)
        self.assertIn("429", errors[0][1])
        self.assertNotIn("all retry strategies exhausted", errors[0][1])

    def test_strategy_fallbacks_do_not_consume_retries_or_mask_real_error(self):
        errors = []
        attempts = []
        engine = DownloadEngine(
            {"cookies_browser": "Chrome", "embed_subtitles": True},
            error=lambda u, m: errors.append((u, m)),
        )

        def fail_with_stages(_url, settings):
            attempts.append((settings.get("cookies_browser"), settings.get("embed_subtitles")))
            if settings.get("cookies_browser") == "Chrome":
                raise RuntimeError("Could not copy Chrome cookie database")
            if settings.get("embed_subtitles"):
                raise RuntimeError("HTTP Error 429 when downloading subtitle")
            raise RuntimeError("Permanent extractor failure: video removed")

        with mock.patch.object(engine, "process_url", side_effect=fail_with_stages):
            ok = engine._download_with_retries("https://example.com/vid")

        self.assertFalse(ok)
        self.assertEqual(len(attempts), 3)
        self.assertEqual(errors, [("https://example.com/vid", "Permanent extractor failure: video removed")])


class PlaylistExpansionM2Tests(unittest.TestCase):
    def test_forwards_options_handles_generators_and_preserves_non_youtube_urls(self):
        captured_opts = []

        class FakeYDL(_FakeYDLBase):
            def __init__(self, options):
                super().__init__(options)
                captured_opts.append(options)

            def extract_info(self, url, download=False):
                def gen():
                    yield {"title": "Rel Path", "url": "/videos/watch/42"}
                    yield {"title": "Proto Rel", "url": "//cdn.example.org/v.mp4"}
                    yield {"title": "Rel Path", "url": "/videos/watch/42"}  # duplicate without #2 suffix
                    yield {"title": "Direct", "webpage_url": "https://vimeo.com/999"}

                return {"_type": "playlist", "entries": gen()}

        class FakeYTDLP:
            YoutubeDL = FakeYDL

        original_ytdlp = engine_module.yt_dlp
        engine_module.yt_dlp = FakeYTDLP
        try:
            with tempfile.NamedTemporaryFile(delete=False) as cf:
                cookie_path = cf.name
            with mock.patch("ggu_vdod.auth.manager.AuthManager.resolve_domain_session", return_value={
                "domain": "example.org",
                "account_label": "user1",
                "secret": "pass1",
                "auth_mode": "credentials",
            }):
                pairs = expand_playlist_urls(
                    ["https://example.org/playlist"],
                    settings={"cookies_file": cookie_path, "proxy": "http://127.0.0.1:8888"},
                )
        finally:
            engine_module.yt_dlp = original_ytdlp
            if os.path.exists(cookie_path):
                os.remove(cookie_path)

        self.assertEqual(
            pairs,
            [
                ("Rel Path", "https://example.org/videos/watch/42"),
                ("Proto Rel", "https://cdn.example.org/v.mp4"),
                ("Direct", "https://vimeo.com/999"),
            ],
        )
        opts = captured_opts[0]
        self.assertEqual(opts["cookiefile"], cookie_path)
        self.assertEqual(opts["proxy"], "http://127.0.0.1:8888")
        self.assertEqual(opts["username"], "user1")
        self.assertEqual(opts["password"], "pass1")
        self.assertEqual(opts["remote_components"], ["ejs:github"])


class EngineHardeningTests(unittest.TestCase):
    def test_verify_integrity_passes_custom_ffmpeg_path_and_fails_on_probe_failure(self):
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as handle:
            handle.write(os.urandom(40 * 1024))
            sample = handle.name
        try:
            engine = DownloadEngine({"ffmpeg_path": "C:/custom/ffmpeg.exe"})
            with mock.patch("ggu_vdod.services.probe.get_ffprobe_binary_path", return_value="C:/custom/ffprobe.exe") as get_p, \
                    mock.patch("ggu_vdod.services.probe.probe_media_file", return_value={"success": False, "error": "moov atom not found"}) as probe_fn:
                with self.assertRaises(ValueError) as ctx:
                    engine._verify_integrity(sample)
                self.assertIn("moov atom not found", str(ctx.exception))
                get_p.assert_called_once()
                probe_fn.assert_called_once()
        finally:
            os.remove(sample)

    def test_resolve_final_file_walks_subdirectories(self):
        engine = DownloadEngine({})
        with tempfile.TemporaryDirectory() as output_dir:
            sub = os.path.join(output_dir, "ChannelName")
            os.makedirs(sub, exist_ok=True)
            target = os.path.join(sub, "episode.mp4")
            with open(target, "wb") as handle:
                handle.write(os.urandom(40 * 1024))
            resolved = engine._resolve_final_file({}, output_dir, os.path.getmtime(target), "mp4")
        self.assertEqual(resolved, target)

    def test_auth_mode_and_subdomain_matching_and_no_path_mutation(self):
        captured = []

        class FakeYDL(_FakeYDLBase):
            def __init__(self, options):
                super().__init__(options)
                captured.append(self)

            def extract_info(self, _url, download=False):
                target = os.path.join(output_dir, "v.mp4")
                with open(target, "wb") as handle:
                    handle.write(os.urandom(40 * 1024))
                return {"title": "V", "filepath": target}

        class FakeYTDLP:
            YoutubeDL = FakeYDL

        original_ytdlp = engine_module.yt_dlp
        engine_module.yt_dlp = FakeYTDLP
        try:
            with tempfile.TemporaryDirectory() as output_dir, \
                    tempfile.TemporaryDirectory() as fake_ffmpeg_dir:
                fake_ffmpeg = os.path.join(fake_ffmpeg_dir, "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg")
                Path(fake_ffmpeg).write_bytes(b"")
                orig_path = os.environ.get("PATH", "")

                # 1. Cookie-only mode must NOT inject username/password even on subdomain match
                def resolve_cookie_session(domain):
                    if domain == "example.com":
                        return {
                            "domain": "example.com",
                            "account_label": "cookie_user",
                            "secret": "cookie_secret",
                            "auth_mode": "browser_cookie",
                        }
                    return None

                with mock.patch("ggu_vdod.auth.manager.AuthManager.resolve_domain_session", side_effect=resolve_cookie_session), \
                        mock.patch.object(DownloadEngine, "_resolve_ffprobe_path", return_value=None):
                    engine = DownloadEngine({})
                    engine.process_url("https://sub.example.com/watch/1", {
                        "format": "video",
                        "output_format": "MP4",
                        "output_dir": output_dir,
                        "ffmpeg_path": fake_ffmpeg,
                        "clean_sidecars": False,
                    })
                self.assertEqual(os.environ.get("PATH", ""), orig_path)
                self.assertEqual(captured[-1].options["ffmpeg_location"], fake_ffmpeg_dir)
                self.assertNotIn("username", captured[-1].options)
                self.assertNotIn("password", captured[-1].options)

                # 2. Credential mode on parent domain injects username/password for subdomain
                def resolve_cred_session(domain):
                    if domain == "example.com":
                        return {
                            "domain": "example.com",
                            "account_label": "real_user",
                            "secret": "real_pass",
                            "auth_mode": "credentials",
                        }
                    return None

                with mock.patch("ggu_vdod.auth.manager.AuthManager.resolve_domain_session", side_effect=resolve_cred_session), \
                        mock.patch.object(DownloadEngine, "_resolve_ffprobe_path", return_value=None):
                    engine = DownloadEngine({})
                    engine.process_url("https://media.sub.example.com/watch/2", {
                        "format": "video",
                        "output_format": "MP4",
                        "output_dir": output_dir,
                        "clean_sidecars": False,
                    })
                self.assertEqual(captured[-1].options["username"], "real_user")
                self.assertEqual(captured[-1].options["password"], "real_pass")
        finally:
            engine_module.yt_dlp = original_ytdlp

    def test_kill_own_ffmpeg_children_does_not_invoke_powershell_and_is_fast(self):
        import subprocess as _subprocess
        import time as _time
        t0 = _time.perf_counter()
        with mock.patch.object(_subprocess, "run", side_effect=AssertionError("subprocess.run must not be called")):
            kill_own_ffmpeg_children()
        elapsed = _time.perf_counter() - t0
        self.assertLess(elapsed, 2.0)


if __name__ == "__main__":
    unittest.main()
