"""Unit tests for DownloadEngine Upgrades 1 (pacing), 3 (stream-select first), and 4 (MP4 year metadata)."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import threading
from unittest import mock

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

import yt_dlp as real_yt_dlp  # noqa: E402
from yt_dlp.postprocessor.ffmpeg import FFmpegMetadataPP  # noqa: E402

from ggu_vdod.conversion.options import FFmpegCustomReencodePP  # noqa: E402
from ggu_vdod.core.pacing import DomainPacer, reset_domain_pacer  # noqa: E402
import ggu_vdod.download.engine as engine_module  # noqa: E402
from ggu_vdod.download.engine import DownloadEngine  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_global_pacer():
    reset_domain_pacer()
    yield
    reset_domain_pacer()


class _FakeClock:
    """Thread-safe deterministic clock for DomainPacer tests."""

    def __init__(self, start: float = 1000.0) -> None:
        self._lock = threading.Lock()
        self.now = float(start)
        self.sleeps: list[float] = []

    def clock(self) -> float:
        with self._lock:
            return self.now

    def sleep(self, seconds: float) -> None:
        with self._lock:
            self.sleeps.append(float(seconds))
            self.now += float(seconds)


class _SimpleFakeYDL:
    def __init__(self, options):
        self.options = dict(options)
        self.params = dict(options)
        self.postprocessors = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def add_post_processor(self, postprocessor):
        self.postprocessors.append(postprocessor)


# ---------------------------------------------------------------------------
# Upgrade 1: Universal Anti-429 & Large-Batch Pacing in DownloadEngine
# ---------------------------------------------------------------------------


def test_engine_batch_pacing_auto_tiers_ytdlp_sleep_opts_and_jitter(tmp_path):
    # Tier 1: 1-5 items -> 0s jitter, no sleep opts
    clk1 = _FakeClock()
    pacer1 = DomainPacer(
        clock_fn=clk1.clock,
        sleep_fn=clk1.sleep,
        random_uniform_fn=lambda lo, hi: (lo + hi) / 2.0,
    )
    captured_t1: list[dict] = []

    def make_fake_ytdlp(out_dir: Path, sink: list[dict]):
        class FakeYDL(_SimpleFakeYDL):
            def extract_info(self, url, download=False):
                sink.append(dict(self.options))
                raw_name = url.rsplit("/", 1)[-1]
                name = "".join(ch if ch.isalnum() or ch in ("_", "-") else "_" for ch in raw_name)
                target = out_dir / f"{name}.mp4"
                target.write_bytes(os.urandom(40 * 1024))
                return {"_type": "video", "title": name, "filepath": str(target), "ext": "mp4"}

        class FakeYTDLP:
            YoutubeDL = FakeYDL

        return FakeYTDLP

    base_settings = {
        "format": "video",
        "output_format": "MP4",
        "output_dir": str(tmp_path),
        "clean_sidecars": False,
        "batch_pacing": "auto",
        "max_concurrent_downloads": 1,
    }

    with mock.patch.object(engine_module, "yt_dlp", make_fake_ytdlp(tmp_path, captured_t1)), \
            mock.patch.object(DownloadEngine, "_resolve_ffprobe_path", return_value=None):
        eng1 = DownloadEngine(base_settings, pacer=pacer1, archive_db_path=tmp_path / "a1.db")
        ok, fail = eng1.run_queue([f"https://www.youtube.com/watch?v=vid{i}" for i in range(4)])

    assert (ok, fail) == (4, 0)
    assert clk1.sleeps == []
    assert pacer1.get_domain_batch_count("youtube.com") == 0
    for opts in captured_t1:
        assert "sleep_interval_requests" not in opts
        assert "sleep_interval_subtitles" not in opts
        assert "max_sleep_interval" not in opts

    # Tier 2: 6-25 items (Instagram) -> 1.5-3.0s jitter + sleep_interval_requests=1.0, sleep_interval_subtitles=2.0
    clk2 = _FakeClock()
    pacer2 = DomainPacer(
        clock_fn=clk2.clock,
        sleep_fn=clk2.sleep,
        random_uniform_fn=lambda lo, hi: (lo + hi) / 2.0,  # 2.25s
    )
    captured_t2: list[dict] = []
    with mock.patch.object(engine_module, "yt_dlp", make_fake_ytdlp(tmp_path, captured_t2)), \
            mock.patch.object(DownloadEngine, "_resolve_ffprobe_path", return_value=None):
        eng2 = DownloadEngine(base_settings, pacer=pacer2, archive_db_path=tmp_path / "a2.db")
        ok, fail = eng2.run_queue([f"https://www.instagram.com/reel/r{i}" for i in range(7)])

    assert (ok, fail) == (7, 0)
    assert pacer2.get_domain_batch_count("instagram.com") == 0
    # 7 items -> 6 inter-job jitter gaps, each in [1.5, 3.0]
    assert len(clk2.sleeps) == 6
    assert all(1.5 <= s <= 3.0 for s in clk2.sleeps)
    for opts in captured_t2:
        assert opts.get("sleep_interval_requests") == 1.0
        assert opts.get("sleep_interval_subtitles") == 2.0
        assert "max_sleep_interval" not in opts

    # Tier 3: 26+ items (TikTok) -> 3.0-6.0s jitter + sleep_interval_requests=1.5, max_sleep_interval=6.0, subtitles=2.0
    clk3 = _FakeClock()
    pacer3 = DomainPacer(
        clock_fn=clk3.clock,
        sleep_fn=clk3.sleep,
        random_uniform_fn=lambda lo, hi: (lo + hi) / 2.0,  # 4.5s
    )
    captured_t3: list[dict] = []
    with mock.patch.object(engine_module, "yt_dlp", make_fake_ytdlp(tmp_path, captured_t3)), \
            mock.patch.object(DownloadEngine, "_resolve_ffprobe_path", return_value=None):
        eng3 = DownloadEngine(base_settings, pacer=pacer3, archive_db_path=tmp_path / "a3.db")
        ok, fail = eng3.run_queue([f"https://www.tiktok.com/@u/video/{i}" for i in range(28)])

    assert (ok, fail) == (28, 0)
    assert pacer3.get_domain_batch_count("tiktok.com") == 0
    assert len(clk3.sleeps) == 27
    assert all(3.0 <= s <= 6.0 for s in clk3.sleeps)
    for opts in captured_t3:
        assert opts.get("sleep_interval_requests") == 1.5
        assert opts.get("max_sleep_interval") == 6.0
        assert opts.get("sleep_interval_subtitles") == 2.0


def test_engine_batch_pacing_modes_off_and_gentle(tmp_path):
    # "off" disables proactive jitter and yt-dlp sleep opts even on 30 items
    clk_off = _FakeClock()
    pacer_off = DomainPacer(clock_fn=clk_off.clock, sleep_fn=clk_off.sleep, random_uniform_fn=lambda lo, hi: hi)
    eng_off = DownloadEngine(
        {"format": "video", "output_format": "MP4", "batch_pacing": "off"},
        pacer=pacer_off,
    )
    pacer_off.set_domain_batch_count("vimeo.com", 30)
    opts_off = eng_off.build_ytdlp_options("https://vimeo.com/12345")
    assert "sleep_interval_requests" not in opts_off
    assert "sleep_interval_subtitles" not in opts_off
    assert "max_sleep_interval" not in opts_off

    with mock.patch.object(engine_module, "load_yt_dlp", return_value=object()), \
            mock.patch.object(eng_off, "process_url", return_value=None):
        ok, fail = eng_off.run_queue([f"https://vimeo.com/{i}" for i in range(30)])
    assert (ok, fail) == (30, 0)
    assert clk_off.sleeps == []

    # "gentle" applies Tier 2 on 1-5 items and Tier 3 on 6+ items
    clk_gentle = _FakeClock()
    pacer_gentle = DomainPacer(
        clock_fn=clk_gentle.clock,
        sleep_fn=clk_gentle.sleep,
        random_uniform_fn=lambda lo, hi: (lo + hi) / 2.0,
    )
    eng_gentle = DownloadEngine(
        {"format": "video", "output_format": "MP4", "batch_pacing": "gentle"},
        pacer=pacer_gentle,
    )
    pacer_gentle.set_domain_batch_count("soundcloud.com", 2)
    opts_g_small = eng_gentle.build_ytdlp_options("https://soundcloud.com/a/1")
    assert opts_g_small.get("sleep_interval_requests") == 1.0
    assert opts_g_small.get("sleep_interval_subtitles") == 2.0

    pacer_gentle.set_domain_batch_count("soundcloud.com", 8)
    opts_g_med = eng_gentle.build_ytdlp_options("https://soundcloud.com/a/2")
    assert opts_g_med.get("sleep_interval_requests") == 1.5
    assert opts_g_med.get("max_sleep_interval") == 6.0
    assert opts_g_med.get("sleep_interval_subtitles") == 2.0


def test_engine_unexpanded_playlist_upgrades_ytdlp_sleep_opts(tmp_path):
    pacer = DomainPacer()
    download_params_seen: list[dict] = []

    class FakePlaylistYDL(_SimpleFakeYDL):
        def prepare_filename(self, info):
            return str(tmp_path / f"{info.get('title', 'pl')}.mp4")

        def extract_info(self, url, download=False):
            if not download:
                return {
                    "_type": "playlist",
                    "title": "Big Playlist",
                    "playlist_count": 120,
                    "entries": [],
                }
            download_params_seen.append(dict(self.params))
            target = tmp_path / "pl_item.mp4"
            target.write_bytes(os.urandom(40 * 1024))
            return {
                "_type": "playlist",
                "title": "Big Playlist",
                "entries": [{"title": "Ep1", "filepath": str(target), "ext": "mp4"}],
            }

    class FakeYTDLP:
        YoutubeDL = FakePlaylistYDL

    with mock.patch.object(engine_module, "yt_dlp", FakeYTDLP), \
            mock.patch.object(DownloadEngine, "_resolve_ffprobe_path", return_value=None):
        engine = DownloadEngine(
            {
                "format": "video",
                "output_format": "MP4",
                "output_dir": str(tmp_path),
                "single_only": False,
                "clean_sidecars": False,
                "batch_pacing": "auto",
            },
            pacer=pacer,
            archive_db_path=tmp_path / "pl.db",
        )
        engine.process_url("https://www.youtube.com/playlist?list=PLbig", dict(engine.settings))

    assert len(download_params_seen) == 1
    assert download_params_seen[0].get("sleep_interval_requests") == 1.5
    assert download_params_seen[0].get("max_sleep_interval") == 6.0
    assert download_params_seen[0].get("sleep_interval_subtitles") == 2.0


def test_engine_shared_429_cooldown_pauses_sibling_workers_and_decays_after_3_successes():
    clk = _FakeClock()
    pacer = DomainPacer(
        clock_fn=clk.clock,
        sleep_fn=clk.sleep,
        random_uniform_fn=lambda lo, hi: lo,
    )
    logs: list[str] = []
    statuses: list[str] = []
    engine = DownloadEngine(
        {
            "format": "video",
            "output_format": "MP4",
            "max_concurrent_downloads": 1,
            "batch_pacing": "auto",
        },
        log=logs.append,
        status=statuses.append,
        pacer=pacer,
    )

    fail_first = {"failed_once": False}

    def fake_process(url, _settings):
        if url == "https://vimeo.com/1" and not fail_first["failed_once"]:
            fail_first["failed_once"] = True
            raise RuntimeError("HTTP Error 429: Too Many Requests")
        return None

    with mock.patch.object(engine_module, "load_yt_dlp", return_value=object()), \
            mock.patch.object(engine, "_sleep", return_value=True), \
            mock.patch.object(engine, "process_url", side_effect=fake_process):
        # 1) First item hits 429 once -> sets 15s cooldown on vimeo.com, then succeeds on retry (success #1).
        # 2) Sibling item vimeo.com/2 starts -> must wait out the remaining 15s cooldown on vimeo.com!
        # 3) Unrelated soundcloud.com/1 must NOT wait for vimeo.com cooldown.
        # 4) After vimeo.com/1, /2, /3 all succeed (3 consecutive successes), escalation step decays back to 0!
        ok, fail = engine.run_queue([
            "https://vimeo.com/1",
            "https://soundcloud.com/1",
            "https://vimeo.com/2",
            "https://vimeo.com/3",
        ])

    assert (ok, fail) == (4, 0)
    expected_msg = "Pacing: cooling down vimeo.com for 15s (rate-limit protection)"
    assert any(expected_msg in line for line in logs)
    assert any(expected_msg == s for s in statuses)
    # Sibling worker on vimeo.com waited 15.0s; soundcloud.com did not add a cooldown wait
    assert clk.sleeps == [15.0]
    # 3 consecutive successes on vimeo.com (items 1, 2, 3) decayed escalation step from 1 -> 0
    assert pacer.get_escalation_step("vimeo.com") == 0


def test_engine_retry_after_bot_check_and_universal_aliases():
    clk = _FakeClock()
    pacer = DomainPacer(clock_fn=clk.clock, sleep_fn=clk.sleep)
    logs: list[str] = []
    retry_sleeps: list[float] = []
    engine = DownloadEngine(
        {"format": "video", "output_format": "MP4", "batch_pacing": "auto"},
        log=logs.append,
        pacer=pacer,
    )

    # Retry-After header/text on X/Twitter alias (twitter.com -> x.com)
    attempts = {"n": 0}

    def fake_retry_after(_url, _settings):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("HTTP Error 429: Too Many Requests; Retry-After: 45")
        return None

    with mock.patch.object(engine, "_sleep", side_effect=lambda s: retry_sleeps.append(s) or True), \
            mock.patch.object(engine, "process_url", side_effect=fake_retry_after):
        assert engine._download_with_retries("https://twitter.com/user/status/123") is True

    assert retry_sleeps == [45.0]
    assert pacer.get_cooldown_remaining("https://x.com/other/status/456") == pytest.approx(45.0)
    assert any("Pacing: cooling down x.com for 45s (rate-limit protection)" in m for m in logs)

    # Bot-check on youtu.be -> shared cooldown on youtube.com
    logs.clear()
    with mock.patch.object(
        engine,
        "process_url",
        side_effect=[RuntimeError("Sign in to confirm you're not a bot"), None],
    ):
        assert engine._download_with_retries("https://youtu.be/dQw4w9WgXcQ") is True

    assert pacer.get_cooldown_remaining("https://www.youtube.com/watch?v=abc") == pytest.approx(15.0)
    assert any("Pacing: cooling down youtube.com for 15s (rate-limit protection)" in m for m in logs)

    # ArtStation CDN subdomain shares artstation.com cooldown
    pacer.record_rate_limit("https://cdna.artstation.com/p/assets/1.jpg")
    assert pacer.get_cooldown_remaining("https://www.artstation.com/artwork/xyz") == pytest.approx(15.0)


def test_engine_concurrent_sibling_worker_pauses_on_shared_429_while_other_domain_proceeds():
    """Verify real multi-worker execution: sibling worker on same host pauses on 429; other host does not."""
    clk = _FakeClock()
    sibling_sleep_events: list[tuple[str, float]] = []
    sleep_lock = threading.Lock()
    first_429_recorded = threading.Event()
    other_host_done = threading.Event()

    def tracking_sleep(seconds: float) -> None:
        with sleep_lock:
            sibling_sleep_events.append((threading.current_thread().name, float(seconds)))
            clk.now += float(seconds)

    pacer = DomainPacer(
        clock_fn=clk.clock,
        sleep_fn=tracking_sleep,
        random_uniform_fn=lambda lo, hi: lo,
    )
    logs: list[str] = []
    engine = DownloadEngine(
        {
            "format": "video",
            "output_format": "MP4",
            "max_concurrent_downloads": 3,
            "batch_pacing": "auto",
        },
        log=logs.append,
        pacer=pacer,
    )
    # Limit to 1 active per domain so item 2 on instagram.com starts right after item 1 triggers 429
    engine._per_domain_limit = 1

    fail_once = {"hit": False}

    def fake_process(url, _settings):
        if url == "https://www.instagram.com/p/first":
            if not fail_once["hit"]:
                fail_once["hit"] = True
                raise RuntimeError("HTTP Error 429: Too Many Requests")
            first_429_recorded.set()
            return None
        if url == "https://www.artstation.com/artwork/fast":
            other_host_done.set()
            return None
        return None

    with mock.patch.object(engine_module, "load_yt_dlp", return_value=object()), \
            mock.patch.object(engine, "_sleep", return_value=True), \
            mock.patch.object(engine, "process_url", side_effect=fake_process):
        ok, fail = engine.run_queue([
            "https://www.instagram.com/p/first",
            "https://www.artstation.com/artwork/fast",
            "https://www.instagram.com/p/second",
        ])

    assert (ok, fail) == (3, 0)
    assert first_429_recorded.is_set()
    assert other_host_done.is_set()
    assert any(sec == pytest.approx(15.0) for _t, sec in sibling_sleep_events)
    assert any("Pacing: cooling down instagram.com for 15s (rate-limit protection)" in m for m in logs)


# ---------------------------------------------------------------------------
# Upgrade 3: Stream-Select First (-S codec:) & FFmpegCustomReencodePP Wiring
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("video_codec", "output_format", "quality", "expected_first"),
    [
        ("H.264", "MP4", "Best available", "codec:h264:vp9:av01"),
        ("H.264", "MP4", "1080p", "codec:h264:vp9:av01"),
        ("H.265", "MP4", "Best available", "codec:h265:h264:vp9:av01"),
        ("VP9", "WebM", "Best available", "codec:vp9:av01:h264"),
        ("AV1", "MKV", "720p", "codec:av01:vp9:h264"),
    ],
)
def test_stream_select_first_prepends_codec_when_no_overrides(
    tmp_path, video_codec, output_format, quality, expected_first
):
    captured: list[_SimpleFakeYDL] = []
    ext = output_format.lower()

    class FakeYDL(_SimpleFakeYDL):
        def __init__(self, options):
            super().__init__(options)
            captured.append(self)

        def extract_info(self, _url, download=False):
            target = tmp_path / f"vid.{ext}"
            target.write_bytes(os.urandom(40 * 1024))
            return {"title": "Vid", "filepath": str(target), "ext": ext}

    class FakeYTDLP:
        YoutubeDL = FakeYDL

    with mock.patch.object(engine_module, "yt_dlp", FakeYTDLP), \
            mock.patch.object(DownloadEngine, "_resolve_ffprobe_path", return_value=None):
        engine = DownloadEngine({}, pacer=DomainPacer(), archive_db_path=tmp_path / "u3.db")
        engine.process_url(
            "https://www.youtube.com/watch?v=codec1",
            {
                "format": "video",
                "output_format": output_format,
                "quality": quality,
                "video_codec": video_codec,
                "force_reencode": False,
                "output_dir": str(tmp_path),
                "clean_sidecars": False,
            },
        )

    fmt_sort = captured[0].options["format_sort"]
    assert fmt_sort[0] == expected_first
    # Superseded default codec:... entry must not remain duplicated
    assert sum(1 for entry in fmt_sort if str(entry).startswith("codec:")) == 1


@pytest.mark.parametrize(
    "overrides",
    [
        {"video_codec": "H.264", "force_reencode": True},
        {"video_codec": "H.264", "conversion_resolution": "1280x720"},
        {"video_codec": "H.264", "frame_rate": "30"},
        {"video_codec": "H.264", "video_bitrate": "5M"},
        {"video_codec": "Auto", "force_reencode": False},
        # VP9 is incompatible with MP4 container -> must not prepend codec:vp9
        {"video_codec": "VP9", "output_format": "MP4", "force_reencode": False},
    ],
)
def test_stream_select_first_not_prepended_when_forced_or_overridden(tmp_path, overrides):
    captured: list[_SimpleFakeYDL] = []

    class FakeYDL(_SimpleFakeYDL):
        def __init__(self, options):
            super().__init__(options)
            captured.append(self)

        def extract_info(self, _url, download=False):
            target = tmp_path / "vid.mp4"
            target.write_bytes(os.urandom(40 * 1024))
            return {"title": "Vid", "filepath": str(target), "ext": "mp4"}

    class FakeYTDLP:
        YoutubeDL = FakeYDL

    settings = {
        "format": "video",
        "output_format": "MP4",
        "quality": "1080p",
        "force_reencode": False,
        "output_dir": str(tmp_path),
        "clean_sidecars": False,
    }
    settings.update(overrides)

    with mock.patch.object(engine_module, "yt_dlp", FakeYTDLP), \
            mock.patch.object(DownloadEngine, "_resolve_ffprobe_path", return_value=None):
        engine = DownloadEngine({}, pacer=DomainPacer(), archive_db_path=tmp_path / "u3_no.db")
        engine.process_url("https://www.youtube.com/watch?v=codec2", settings)

    fmt_sort = captured[0].options["format_sort"]
    assert not fmt_sort[0].startswith("codec:")
    assert fmt_sort[0] == "res:1080"


def test_engine_wires_reencode_pp_context_for_passthrough_and_audio_only_copy(tmp_path):
    captured: list[_SimpleFakeYDL] = []

    class FakeYDL(_SimpleFakeYDL):
        def __init__(self, options):
            super().__init__(options)
            captured.append(self)

        def extract_info(self, _url, download=False):
            target = tmp_path / "clip.mp4"
            target.write_bytes(os.urandom(40 * 1024))
            return {"title": "Clip", "filepath": str(target), "ext": "mp4"}

    class FakeYTDLP:
        YoutubeDL = FakeYDL

    with mock.patch.object(engine_module, "yt_dlp", FakeYTDLP), \
            mock.patch.object(DownloadEngine, "_resolve_ffprobe_path", return_value=None):
        engine = DownloadEngine({}, pacer=DomainPacer(), archive_db_path=tmp_path / "u3_pp.db")

        # 1) Explicit video codec with force_reencode=False wires full context onto FFmpegCustomReencodePP
        engine.process_url(
            "https://www.youtube.com/watch?v=pp1",
            {
                "format": "video",
                "output_format": "MP4",
                "video_codec": "H.264",
                "force_reencode": False,
                "converter_device": "cpu",
                "output_dir": str(tmp_path),
                "clean_sidecars": False,
            },
        )
        assert len(captured[-1].postprocessors) == 1
        pp = captured[-1].postprocessors[0]
        assert isinstance(pp, FFmpegCustomReencodePP)
        assert pp.force_reencode is False
        assert pp.video_codec == "H.264"
        assert pp.device_id == "cpu"
        assert isinstance(pp.settings, dict) and pp.settings.get("video_codec") == "H.264"

        # 2) Audio-only override in video mode keeps -c:v copy in video_args passed to FFmpegCustomReencodePP
        engine.process_url(
            "https://www.youtube.com/watch?v=pp2",
            {
                "format": "video",
                "output_format": "MP4",
                "video_codec": "Auto",
                "sample_rate": "48000",
                "channels": "Stereo",
                "force_reencode": False,
                "output_dir": str(tmp_path),
                "clean_sidecars": False,
            },
        )
        assert len(captured[-1].postprocessors) == 1
        pp_audio_only = captured[-1].postprocessors[0]
        assert isinstance(pp_audio_only, FFmpegCustomReencodePP)
        assert pp_audio_only.ffmpeg_args[:2] == ["-c:v", "copy"]
        assert "-ar" in pp_audio_only.ffmpeg_args
        assert "-ac" in pp_audio_only.ffmpeg_args


# ---------------------------------------------------------------------------
# Upgrade 4: MP4 Year Metadata Overflow Fix (Year: 65431 -> 4-digit YYYY)
# ---------------------------------------------------------------------------


def _run_real_ytdlp_metadata_pipeline(
    tmp_path: Path,
    *,
    format_type: str,
    output_format: str,
    upload_date: str | None,
    embed_metadata: bool = True,
) -> tuple[list[list[str]], dict]:
    """Run DownloadEngine.process_url with a real yt_dlp.YoutubeDL subclass and capture FFmpegMetadataPP args."""
    ext = output_format.lower()
    captured_ffmpeg_opts: list[list[str]] = []
    final_info_holder: dict = {}

    class RealMetaYDL(real_yt_dlp.YoutubeDL):
        def prepare_filename(self, info, *args, **kwargs):
            return str(tmp_path / f"{info.get('title', 'sample')}.{ext}")

        def extract_info(self, url, download=False, *args, **kwargs):
            info = {
                "_type": "video",
                "extractor": "Youtube",
                "id": "meta123",
                "title": "YearMetadataTest",
                "ext": ext,
                "vcodec": "none" if format_type == "audio" else "avc1.640028",
                "acodec": "mp4a.40.2",
                "height": None if format_type == "audio" else 1080,
                "abr": 192,
            }
            if upload_date is not None:
                info["upload_date"] = upload_date
            if not download:
                return info

            target = tmp_path / f"YearMetadataTest.{ext}"
            target.write_bytes(os.urandom(40 * 1024))
            info["filepath"] = str(target)
            # Execute yt-dlp's real post_process chain (including MetadataParserPP + FFmpegMetadataPP)
            self.post_process(str(target), info)
            final_info_holder.update(info)
            return info

    class RealYTDLPFacade:
        YoutubeDL = RealMetaYDL
        utils = real_yt_dlp.utils

    def fake_run_ffmpeg_multiple_files(self_pp, input_paths, out_path, opts, **kwargs):
        captured_ffmpeg_opts.append(list(opts))
        Path(out_path).write_bytes(os.urandom(40 * 1024))

    def fake_audio_run(self_pp, info):
        return [], info

    with mock.patch.object(engine_module, "yt_dlp", RealYTDLPFacade), \
            mock.patch.object(DownloadEngine, "_resolve_ffprobe_path", return_value=None), \
            mock.patch.object(FFmpegMetadataPP, "run_ffmpeg_multiple_files", fake_run_ffmpeg_multiple_files), \
            mock.patch.object(engine_module.FFmpegCustomAudioConvertPP, "run", fake_audio_run):
        engine = DownloadEngine({}, pacer=DomainPacer(), archive_db_path=tmp_path / "meta.db")
        engine.process_url(
            "https://www.youtube.com/watch?v=meta123",
            {
                "format": format_type,
                "output_format": output_format,
                "output_dir": str(tmp_path),
                "embed_metadata": embed_metadata,
                "embed_chapters": False,
                "clean_sidecars": False,
            },
        )

    return captured_ffmpeg_opts, final_info_holder


def _extract_metadata_tags(ffmpeg_opts: list[str]) -> dict[str, str]:
    tags: dict[str, str] = {}
    for idx, token in enumerate(ffmpeg_opts):
        if token == "-metadata" and idx + 1 < len(ffmpeg_opts):
            raw = str(ffmpeg_opts[idx + 1])
            if "=" in raw:
                k, v = raw.split("=", 1)
                tags[k] = v
    return tags


@pytest.mark.parametrize(
    ("output_format", "upload_date", "expected_year"),
    [
        ("MP4", "20250423", "2025"),  # 20250423 & 0xFFFF == 65431 overflow case
        ("MP4", "20240519", "2024"),
        ("M4V", "20231108", "2023"),
        ("MOV", "2022-07-04", "2022"),
        ("MP4", "2021", "2021"),
    ],
)
def test_mp4_m4v_mov_year_metadata_normalizes_to_4_digit_year(
    tmp_path, output_format, upload_date, expected_year
):
    ffmpeg_calls, final_info = _run_real_ytdlp_metadata_pipeline(
        tmp_path,
        format_type="video",
        output_format=output_format,
        upload_date=upload_date,
        embed_metadata=True,
    )

    assert len(ffmpeg_calls) == 1
    tags = _extract_metadata_tags(ffmpeg_calls[0])
    assert tags.get("date") == expected_year
    assert len(tags["date"]) == 4 and tags["date"].isdigit()
    # Original upload_date remains intact for filename templates / archive metadata
    assert final_info.get("upload_date") == upload_date
    assert final_info.get("meta_date") == expected_year


def test_mp4_year_metadata_missing_upload_date_does_not_emit_invalid_date(tmp_path):
    ffmpeg_calls, final_info = _run_real_ytdlp_metadata_pipeline(
        tmp_path,
        format_type="video",
        output_format="MP4",
        upload_date=None,
        embed_metadata=True,
    )

    assert len(ffmpeg_calls) == 1
    tags = _extract_metadata_tags(ffmpeg_calls[0])
    assert "date" not in tags
    assert "meta_date" not in final_info


@pytest.mark.parametrize(
    ("format_type", "output_format"),
    [
        ("video", "MKV"),
        ("video", "WebM"),
        ("audio", "MP3"),
    ],
)
def test_non_mp4_outputs_preserve_full_upload_date_metadata(tmp_path, format_type, output_format):
    ffmpeg_calls, final_info = _run_real_ytdlp_metadata_pipeline(
        tmp_path,
        format_type=format_type,
        output_format=output_format,
        upload_date="20250423",
        embed_metadata=True,
    )

    assert len(ffmpeg_calls) == 1
    tags = _extract_metadata_tags(ffmpeg_calls[0])
    assert tags.get("date") == "20250423"
    assert "meta_date" not in final_info
