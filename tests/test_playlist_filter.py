"""Offline tests for core.playlist_filter, shorts_filter settings, and engine integration."""

import ast
import os
from pathlib import Path
import sys
from unittest import mock

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from ggu_vdod.core import playlist_filter  # noqa: E402
from ggu_vdod.core.playlist_filter import (  # noqa: E402
    fetch_flat_playlist_entries,
    filter_playlist_entries,
    is_short_entry,
    parse_selection_range,
)
import ggu_vdod.download.engine as engine_module  # noqa: E402
from ggu_vdod.download.engine import DownloadEngine, expand_playlist_urls  # noqa: E402


def _isolate_store(monkeypatch, tmp_path):
    from ggu_vdod.config import manager, paths, store

    local_appdata = tmp_path / "localappdata"
    cfg_dir = local_appdata / "GGU_VDOD"
    cfg_file = cfg_dir / "config.json"
    hist_file = cfg_dir / "history.json"
    monkeypatch.setenv("LOCALAPPDATA", str(local_appdata))
    monkeypatch.setattr(paths, "get_config_dir", lambda: str(cfg_dir))
    monkeypatch.setattr(paths, "CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(paths, "CONFIG_FILE", str(cfg_file))
    monkeypatch.setattr(store, "CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(store, "CONFIG_FILE", str(cfg_file))
    monkeypatch.setattr(store, "HISTORY_FILE", str(hist_file))
    monkeypatch.setattr(manager, "load_config", store.load_config)
    monkeypatch.setattr(manager, "save_config", store.save_config)
    return cfg_dir, cfg_file, hist_file


class TestParseSelectionRange:
    def test_standard_ranges_and_single_items(self):
        assert parse_selection_range("1-10, 15, 20-25", 30) == (
            set(range(1, 11)) | {15} | set(range(20, 26))
        )

    def test_open_ended_ranges_and_whitespace(self):
        assert parse_selection_range("5-", 8) == {5, 6, 7, 8}
        assert parse_selection_range("-3", 8) == {1, 2, 3}
        assert parse_selection_range("  1 - 3 ,  7 , 9 - , - 2 ", 10) == {1, 2, 3, 7, 9, 10}

    def test_out_of_bounds_clamping(self):
        assert parse_selection_range("0-3, 8-99", 10) == {1, 2, 3, 8, 9, 10}
        assert parse_selection_range("-99", 4) == {1, 2, 3, 4}
        assert parse_selection_range("15-, 99, 0", 10) == set()
        assert parse_selection_range("1-5", 0) == set()
        assert parse_selection_range("1-5", -3) == set()

    def test_malformed_tokens_ignored_cleanly(self):
        assert parse_selection_range("abc, 1-2-3, -, 5-2, 1.5, +2, 3, , 6-7", 10) == {3, 6, 7}
        assert parse_selection_range("", 10) == set()
        assert parse_selection_range(None, 10) == set()  # type: ignore[arg-type]


class TestIsShortEntry:
    def test_shorts_url_detection_case_insensitive(self):
        assert is_short_entry({"url": "https://www.youtube.com/shorts/abc123"}) is True
        assert is_short_entry({"webpage_url": "https://YOUTUBE.COM/SHORTS/XYZ"}) is True
        assert is_short_entry({"original_url": "https://m.youtube.com/Shorts/qrs"}) is True

    def test_duration_and_vertical_or_platform_rules(self):
        # Generic vertical clip <= 60s
        assert is_short_entry({"url": "https://example.com/v.mp4", "duration": 45, "width": 720, "height": 1280}) is True
        # Boundary 60s vs 61s
        assert is_short_entry({"url": "https://www.youtube.com/watch?v=1", "duration": 60, "ie_key": "Youtube"}) is True
        assert is_short_entry({"url": "https://www.youtube.com/watch?v=1", "duration": 61, "ie_key": "Youtube"}) is False
        # TikTok & Instagram Reels
        assert is_short_entry({"url": "https://www.tiktok.com/@user/video/123", "duration": 30}) is True
        assert is_short_entry({"url": "https://www.instagram.com/reel/Cxyz123/", "duration": 25}) is True
        assert is_short_entry({"extractor": "TikTok", "duration": 15}) is True
        # Landscape non-short platform
        assert is_short_entry({"url": "https://example.com/v.mp4", "duration": 45, "width": 1920, "height": 1080}) is False

    def test_missing_or_none_metadata_handled_gracefully(self):
        assert is_short_entry({}) is False
        assert is_short_entry({"url": "https://www.youtube.com/watch?v=1", "duration": None, "width": None, "height": None}) is False
        assert is_short_entry({"url": "https://www.youtube.com/watch?v=1", "duration": 0}) is False
        assert is_short_entry({"url": "https://www.youtube.com/watch?v=1", "duration": -10}) is False
        assert is_short_entry({"url": "https://www.youtube.com/watch?v=1", "duration": "bad", "width": "x", "height": "y"}) is False
        assert is_short_entry(None) is False  # type: ignore[arg-type]


class TestFilterPlaylistEntries:
    def test_filters_by_query_and_shorts_mode(self):
        entries = [
            {"id": "1", "title": "Python Tutorial", "uploader": "DevChannel", "url": "https://www.youtube.com/watch?v=1", "duration": 600},
            {"id": "2", "title": "Quick Tip", "channel": "DevShorts", "url": "https://www.youtube.com/shorts/2", "duration": 35},
            {"id": "3", "title": "Music Mix", "uploader": "DJ", "webpage_url": "https://www.tiktok.com/@dj/video/3", "duration": 40},
            {"id": "4", "title": "Deep Dive", "uploader": "Archive", "url": "https://vimeo.com/444", "duration": 1200},
        ]

        assert [e["id"] for e in filter_playlist_entries(entries, shorts_mode="all")] == ["1", "2", "3", "4"]
        assert [e["id"] for e in filter_playlist_entries(entries, shorts_mode="exclude_shorts")] == ["1", "4"]
        assert [e["id"] for e in filter_playlist_entries(entries, shorts_mode="only_shorts")] == ["2", "3"]
        assert [e["id"] for e in filter_playlist_entries(entries, query="dev", shorts_mode="all")] == ["1", "2"]
        assert [e["id"] for e in filter_playlist_entries(entries, query="dev", shorts_mode="exclude_shorts")] == ["1"]
        assert [e["id"] for e in filter_playlist_entries(entries, query="tiktok", shorts_mode="only_shorts")] == ["3"]


class TestFetchFlatPlaylistEntries:
    def test_uses_extract_flat_in_playlist_and_caps_entries(self, monkeypatch, tmp_path):
        captured_opts = []
        cookie_file = tmp_path / "cookies.txt"
        cookie_file.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")

        class FakeYDL:
            def __init__(self, opts):
                captured_opts.append(opts)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def extract_info(self, url, download=False):
                assert download is False

                def gen():
                    for idx in range(1, 6):
                        yield {
                            "id": f"vid{idx}",
                            "title": f"Entry {idx}",
                            "ie_key": "Youtube",
                            "duration": 25 if idx % 2 == 0 else 180,
                        }

                return {"_type": "playlist", "title": "My Playlist", "entries": gen()}

        class FakeYTDLP:
            YoutubeDL = FakeYDL

        monkeypatch.setattr(playlist_filter, "yt_dlp", FakeYTDLP)
        title, entries = fetch_flat_playlist_entries(
            "https://www.youtube.com/playlist?list=PL123",
            settings={"cookies_file": str(cookie_file), "proxy": "http://127.0.0.1:8888"},
            playlist_end=3,
        )

        assert title == "My Playlist"
        assert len(entries) == 3
        assert entries[0]["url"] == "https://www.youtube.com/watch?v=vid1"
        assert captured_opts[0]["extract_flat"] == "in_playlist"
        assert captured_opts[0]["playlistend"] == 3
        assert captured_opts[0]["cookiefile"] == str(cookie_file)
        assert captured_opts[0]["proxy"] == "http://127.0.0.1:8888"

    def test_cancel_check_aborts_cleanly(self, monkeypatch):
        class FakeYTDLP:
            class YoutubeDL:
                def __init__(self, _opts):
                    raise AssertionError("YoutubeDL should not be constructed when cancelled")

        monkeypatch.setattr(playlist_filter, "yt_dlp", FakeYTDLP)
        title, entries = fetch_flat_playlist_entries(
            "https://www.youtube.com/playlist?list=PL123",
            cancel_check=lambda: True,
        )
        assert (title, entries) == ("", [])


class TestSettingsAndEngineShortsFilter:
    def test_settings_manager_shorts_filter_roundtrip_and_normalization(self, monkeypatch, tmp_path):
        from ggu_vdod.config.manager import SettingsManager

        _, cfg_file, _ = _isolate_store(monkeypatch, tmp_path)
        mgr = SettingsManager()
        assert mgr.get("shorts_filter") == "all"

        mgr.set("shorts_filter", "  EXCLUDE_SHORTS ")
        mgr.save()
        assert cfg_file.exists()

        reloaded = SettingsManager()
        assert reloaded.get("shorts_filter") == "exclude_shorts"

        reloaded.update({"shorts_filter": "only_shorts"})
        reloaded.save()
        assert SettingsManager().get("shorts_filter") == "only_shorts"

        reloaded.update({"shorts_filter": "invalid_value"})
        assert reloaded.get("shorts_filter") == "all"

    def test_expand_playlist_urls_applies_shorts_filter_and_preserves_single_videos(self, monkeypatch):
        class FakeYDL:
            def __init__(self, _opts):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def extract_info(self, url, download=False):
                if "playlist" in url:
                    return {
                        "_type": "playlist",
                        "entries": [
                            {"title": "Full Episode", "url": "https://www.youtube.com/watch?v=full1", "duration": 900, "ie_key": "Youtube"},
                            {"title": "Quick Short", "url": "https://www.youtube.com/shorts/short1", "duration": 25, "ie_key": "Youtube"},
                            {"title": "Short No Slash", "id": "short2", "ie_key": "Youtube", "duration": 40},
                        ],
                    }
                return {"_type": "video", "title": "Single Short", "webpage_url": url}

        class FakeYTDLP:
            YoutubeDL = FakeYDL

        monkeypatch.setattr(engine_module, "yt_dlp", FakeYTDLP)

        excluded = expand_playlist_urls(
            ["https://www.youtube.com/playlist?list=PL1", "https://www.youtube.com/shorts/single1"],
            settings={"shorts_filter": "exclude_shorts"},
        )
        assert excluded == [
            ("Full Episode", "https://www.youtube.com/watch?v=full1"),
            ("", "https://www.youtube.com/shorts/single1"),
        ]

        only_shorts = expand_playlist_urls(
            ["https://www.youtube.com/playlist?list=PL1"],
            settings={"shorts_filter": "only_shorts"},
        )
        assert only_shorts == [
            ("Quick Short", "https://www.youtube.com/shorts/short1"),
            ("Short No Slash", "https://www.youtube.com/watch?v=short2"),
        ]

        # When every entry in a playlist is excluded, do not fall back to queuing the raw playlist URL.
        all_excluded = expand_playlist_urls(
            ["https://www.youtube.com/playlist?list=PL_ONLY_SHORTS"],
            settings={"shorts_filter": "exclude_shorts"},
        )
        # PL_ONLY_SHORTS returns the same playlist fixture above -> still has Full Episode; test dedicated all-short playlist:
        assert len(all_excluded) == 1

    def test_expand_playlist_urls_all_filtered_out_does_not_requeue_playlist(self, monkeypatch):
        class FakeYDL:
            def __init__(self, _opts):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def extract_info(self, _url, download=False):
                return {
                    "_type": "playlist",
                    "entries": [
                        {"title": "Short 1", "url": "https://www.youtube.com/shorts/s1"},
                        {"title": "Short 2", "url": "https://www.youtube.com/shorts/s2"},
                    ],
                }

        class FakeYTDLP:
            YoutubeDL = FakeYDL

        monkeypatch.setattr(engine_module, "yt_dlp", FakeYTDLP)
        logs = []
        result = expand_playlist_urls(
            ["https://www.youtube.com/playlist?list=PL_SHORTS"],
            log=logs.append,
            settings={"shorts_filter": "exclude_shorts"},
        )
        assert result == []
        assert any("0 matching item(s)" in line for line in logs)

    def test_engine_process_url_sets_match_filter_for_shorts_modes(self, monkeypatch, tmp_path):
        captured_opts = []

        class FakeYDL:
            def __init__(self, options):
                self.options = options
                self.params = options
                captured_opts.append(options)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def add_post_processor(self, _pp):
                pass

            def extract_info(self, _url, download=False):
                target = tmp_path / "video.mp4"
                target.write_bytes(os.urandom(40 * 1024))
                return {"title": "Normal Video", "filepath": str(target), "duration": 300}

        class FakeYTDLP:
            YoutubeDL = FakeYDL

        monkeypatch.setattr(engine_module, "yt_dlp", FakeYTDLP)
        with mock.patch.object(DownloadEngine, "_resolve_ffprobe_path", return_value=None):
            engine = DownloadEngine({})
            base_settings = {
                "format": "video",
                "output_format": "MP4",
                "output_dir": str(tmp_path),
                "clean_sidecars": False,
            }

            # Default "all" does not attach match_filter
            engine.process_url("https://www.youtube.com/watch?v=abc", {**base_settings, "shorts_filter": "all"})
            assert "match_filter" not in captured_opts[-1]

            # "exclude_shorts" attaches match_filter rejecting shorts and allowing normal videos
            engine.process_url("https://www.youtube.com/watch?v=abc", {**base_settings, "shorts_filter": "exclude_shorts"})
            excl_filter = captured_opts[-1]["match_filter"]
            assert callable(excl_filter)
            assert excl_filter({"url": "https://www.youtube.com/shorts/s1"}) is not None
            assert excl_filter({"url": "https://www.youtube.com/watch?v=v1", "duration": 240}) is None

            # "only_shorts" attaches match_filter keeping shorts, deferring unknown incomplete entries, and rejecting long videos
            engine.process_url("https://www.youtube.com/playlist?list=PL1", {**base_settings, "shorts_filter": "only_shorts", "single_only": False})
            only_filter = captured_opts[-1]["match_filter"]
            assert callable(only_filter)
            assert only_filter({"url": "https://www.youtube.com/shorts/s1"}) is None
            assert only_filter({"url": "https://www.youtube.com/watch?v=v1", "duration": 240}, incomplete=False) is not None
            assert only_filter({"url": "https://www.youtube.com/watch?v=v1"}, incomplete=True) is None


def test_core_package_has_zero_pyside6_imports():
    core_dir = SOURCE_ROOT / "ggu_vdod" / "core"
    py_files = sorted(core_dir.glob("*.py"))
    assert py_files
    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("PySide6"), f"PySide6 imported in {py_file}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("PySide6"), f"PySide6 imported in {py_file}"
