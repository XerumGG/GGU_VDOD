"""Offline unit tests for SponsorBlock, chapter options, Checkpoint 3 settings, and media URL detection."""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import sys
from unittest import mock

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

import ggu_vdod.download.engine as engine_module  # noqa: E402
from ggu_vdod.config import manager as cfg_manager  # noqa: E402
from ggu_vdod.config import paths as cfg_paths  # noqa: E402
from ggu_vdod.config import store as cfg_store  # noqa: E402
from ggu_vdod.core.constants import (  # noqa: E402
    CHAPTER_OUTPUT_TEMPLATE,
    DEFAULT_SPONSORBLOCK_CATEGORIES,
    SPONSORBLOCK_CATEGORIES,
    SPONSORBLOCK_MODES,
)
from ggu_vdod.core.url_utils import (  # noqa: E402
    detect_platform_label,
    is_supported_media_url,
)
from ggu_vdod.download.engine import (  # noqa: E402
    DownloadEngine,
    apply_sponsorblock_and_chapter_opts,
)


def _isolate_settings_store(monkeypatch, tmp_path: Path):
    local_appdata = tmp_path / "localappdata"
    cfg_dir = local_appdata / "GGU_VDOD"
    cfg_file = cfg_dir / "config.json"
    hist_file = cfg_dir / "history.json"
    monkeypatch.setenv("LOCALAPPDATA", str(local_appdata))
    monkeypatch.setattr(cfg_paths, "get_config_dir", lambda: str(cfg_dir))
    monkeypatch.setattr(cfg_paths, "CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(cfg_paths, "CONFIG_FILE", str(cfg_file))
    monkeypatch.setattr(cfg_store, "CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(cfg_store, "CONFIG_FILE", str(cfg_file))
    monkeypatch.setattr(cfg_store, "HISTORY_FILE", str(hist_file))
    monkeypatch.setattr(cfg_manager, "load_config", cfg_store.load_config)
    monkeypatch.setattr(cfg_manager, "save_config", cfg_store.save_config)
    return cfg_dir, cfg_file


def test_core_modules_have_zero_pyside6_imports():
    core_dir = SOURCE_ROOT / "ggu_vdod" / "core"
    for py_file in sorted(core_dir.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("PySide6"), f"PySide6 imported in {py_file}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("PySide6"), f"PySide6 imported in {py_file}"


@pytest.mark.parametrize(
    ("url", "expected_label"),
    [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "YouTube"),
        ("https://youtu.be/dQw4w9WgXcQ?si=abc", "YouTube"),
        ("https://www.twitch.tv/videos/123456", "Twitch"),
        ("https://www.tiktok.com/@user/video/7000000000", "TikTok"),
        ("https://vimeo.com/987654", "Vimeo"),
        ("https://www.instagram.com/reel/Cxyz123/", "Instagram"),
        ("https://x.com/user/status/12345", "X / Twitter"),
        ("https://twitter.com/user/status/12345", "X / Twitter"),
        ("https://www.facebook.com/watch/?v=12345", "Facebook"),
        ("https://www.reddit.com/r/videos/comments/abc123/test/", "Reddit"),
        ("https://soundcloud.com/artist/track", "SoundCloud"),
        ("https://www.dailymotion.com/video/x8abcde", "Dailymotion"),
        ("https://www.bilibili.com/video/BV1xx411c7mD", "Bilibili"),
        ("https://artist.bandcamp.com/track/demo", "Bandcamp"),
        ("https://rumble.com/v12345-sample.html", "Rumble"),
        ("https://kick.com/channel", "Kick"),
        ("https://www.linkedin.com/posts/user-activity-123", "LinkedIn"),
        ("https://www.pinterest.com/pin/123456/", "Pinterest"),
        ("https://www.threads.net/@user/post/123", "Threads"),
        ("https://cdn.example.com/media/video.mp4", "Direct Media"),
        ("https://cdn.example.com/media/CLIP.MKV?token=1#t=5", "Direct Media"),
        ("http://cdn.example.com/stream/live.m3u8?auth=ok", "Direct Media"),
        ("https://cdn.example.com/audio/song.flac", "Direct Media"),
        ("https://cdn.example.com/audio/stream.mpd", "Direct Media"),
        ("https://cdn.example.com/audio/track.webm", "Direct Media"),
        ("https://cdn.example.com/audio/track.mp3", "Direct Media"),
        ("https://cdn.example.com/audio/track.m4a", "Direct Media"),
        ("https://cdn.example.com/audio/track.wav", "Direct Media"),
        ("  https://youtu.be/dQw4w9WgXcQ  ", "YouTube"),
    ],
)
def test_is_supported_media_url_positive_cases(url: str, expected_label: str):
    assert is_supported_media_url(url) is True
    assert detect_platform_label(url) == expected_label


@pytest.mark.parametrize(
    "bad_input",
    [
        "",
        "   \t\n ",
        "https://example.com/about",
        "https://example.com/article.html",
        "https://notyoutube.com/watch?v=123",
        "ftp://www.youtube.com/watch?v=123",
        "file:///C:/videos/clip.mp4",
        "javascript:alert(1)",
        r"C:\Users\demo\Videos\clip.mp4",
        "/home/demo/videos/clip.mp4",
        "www.youtube.com/watch?v=123",
        "https://www.youtube.com/watch?v=123 extra text",
        "https://www.youtube.com/watch?v=" + ("a" * 2040),
        "https://example.com/folder.mp4/",
    ],
)
def test_is_supported_media_url_negative_cases(bad_input: str):
    assert is_supported_media_url(bad_input) is False
    assert detect_platform_label(bad_input) == ""


def test_settings_manager_roundtrip_and_normalization_for_checkpoint3_keys(monkeypatch, tmp_path):
    _cfg_dir, cfg_file = _isolate_settings_store(monkeypatch, tmp_path)

    defaults_a = cfg_manager.default_settings()
    defaults_b = cfg_manager.default_settings()
    assert defaults_a["clipboard_watcher_enabled"] is False
    assert defaults_a["clipboard_auto_start"] is False
    assert defaults_a["sponsorblock_mode"] == "off"
    assert defaults_a["sponsorblock_categories"] == ["sponsor", "selfpromo", "interaction"]
    assert defaults_a["embed_chapters"] is True
    assert defaults_a["split_chapters"] is False
    defaults_a["sponsorblock_categories"].append("filler")
    assert defaults_b["sponsorblock_categories"] == ["sponsor", "selfpromo", "interaction"]

    mgr = cfg_manager.SettingsManager()
    snapshot = mgr.snapshot()
    snapshot.update({
        "clipboard_watcher_enabled": True,
        "clipboard_auto_start": True,
        "sponsorblock_mode": "REMOVE",
        "sponsorblock_categories": ["SPONSOR", "sponsor", "Intro", "invalid_cat", "filler"],
        "embed_chapters": False,
        "split_chapters": True,
    })
    mgr.replace(snapshot)
    assert cfg_file.exists()

    reloaded = cfg_manager.SettingsManager()
    assert reloaded.get("clipboard_watcher_enabled") is True
    assert reloaded.get("clipboard_auto_start") is True
    assert reloaded.get("sponsorblock_mode") == "remove"
    assert reloaded.get("sponsorblock_categories") == ["sponsor", "intro", "filler"]
    assert reloaded.get("embed_chapters") is False
    assert reloaded.get("split_chapters") is True

    # Mutating list returned by get() must not mutate internal manager state
    returned_cats = reloaded.get("sponsorblock_categories")
    returned_cats.append("outro")
    assert reloaded.get("sponsorblock_categories") == ["sponsor", "intro", "filler"]

    # Explicit empty list [] is preserved as []
    reloaded.set("sponsorblock_categories", [])
    reloaded.save()
    reloaded_empty = cfg_manager.SettingsManager()
    assert reloaded_empty.get("sponsorblock_categories") == []

    # Invalid values and comma strings normalize cleanly
    cfg_file.write_text(
        json.dumps({
            "clipboard_watcher_enabled": "true",
            "clipboard_auto_start": "0",
            "sponsorblock_mode": "invalid_mode",
            "sponsorblock_categories": "outro, MUSIC_OFFTOPIC, outro, unknown",
            "embed_chapters": "false",
            "split_chapters": "1",
        }),
        encoding="utf-8",
    )
    from_disk = cfg_manager.SettingsManager()
    assert from_disk.get("clipboard_watcher_enabled") is True
    assert from_disk.get("clipboard_auto_start") is False
    assert from_disk.get("sponsorblock_mode") == "off"
    assert from_disk.get("sponsorblock_categories") == ["outro", "music_offtopic"]
    assert from_disk.get("embed_chapters") is False
    assert from_disk.get("split_chapters") is True

    for invalid_cats in (None, 123, True, {}, "", "bogus_only", ["bogus_only"]):
        from_disk.set("sponsorblock_categories", invalid_cats)
        assert from_disk.get("sponsorblock_categories") == list(DEFAULT_SPONSORBLOCK_CATEGORIES)

    assert SPONSORBLOCK_MODES == ("off", "mark", "remove")
    assert SPONSORBLOCK_CATEGORIES == (
        "sponsor", "intro", "outro", "selfpromo", "interaction", "music_offtopic", "preview", "filler",
    )


def test_apply_sponsorblock_modes_and_empty_categories():
    # Mode "off": no SponsorBlock / ModifyChapters
    opts_off = {"outtmpl": "/out/%(title)s.%(ext)s", "postprocessors": []}
    apply_sponsorblock_and_chapter_opts(
        opts_off,
        {
            "sponsorblock_mode": "off",
            "sponsorblock_categories": ["sponsor"],
            "embed_chapters": False,
            "split_chapters": False,
        },
    )
    assert opts_off["postprocessors"] == []
    assert opts_off["outtmpl"] == "/out/%(title)s.%(ext)s"

    # Mode "mark"
    opts_mark = {"outtmpl": "/out/%(title)s.%(ext)s", "postprocessors": []}
    apply_sponsorblock_and_chapter_opts(
        opts_mark,
        {
            "sponsorblock_mode": "mark",
            "sponsorblock_categories": ["sponsor", "selfpromo"],
            "embed_chapters": False,
            "split_chapters": False,
        },
    )
    assert opts_mark["postprocessors"] == [
        {"key": "SponsorBlock", "categories": ["sponsor", "selfpromo"], "when": "after_filter"},
        {"key": "ModifyChapters", "sponsorblock_chapter_title": "[SponsorBlock]: %(category_names)l"},
    ]

    # Mode "remove"
    opts_remove = {"outtmpl": "/out/%(title)s.%(ext)s", "postprocessors": []}
    apply_sponsorblock_and_chapter_opts(
        opts_remove,
        {
            "sponsorblock_mode": "remove",
            "sponsorblock_categories": ["sponsor", "interaction"],
            "embed_chapters": False,
            "split_chapters": False,
        },
    )
    assert opts_remove["postprocessors"] == [
        {"key": "SponsorBlock", "categories": ["sponsor", "interaction"], "when": "after_filter"},
        {"key": "ModifyChapters", "remove_sponsor_segments": {"sponsor", "interaction"}},
    ]

    # Empty categories disables SponsorBlock even when mode != "off"
    opts_empty = {"outtmpl": "/out/%(title)s.%(ext)s", "postprocessors": []}
    apply_sponsorblock_and_chapter_opts(
        opts_empty,
        {
            "sponsorblock_mode": "remove",
            "sponsorblock_categories": [],
            "embed_chapters": False,
            "split_chapters": False,
        },
    )
    assert opts_empty["postprocessors"] == []


def test_apply_embed_chapters_and_split_chapters():
    # embed_chapters=True appends FFmpegMetadata when absent
    opts_new = {"outtmpl": "/out/%(title)s.%(ext)s", "postprocessors": []}
    apply_sponsorblock_and_chapter_opts(
        opts_new,
        {"sponsorblock_mode": "off", "embed_chapters": True, "split_chapters": False},
    )
    assert opts_new["postprocessors"] == [{"key": "FFmpegMetadata", "add_chapters": True}]
    assert opts_new["outtmpl"] == "/out/%(title)s.%(ext)s"

    # embed_chapters=True merges cleanly into existing FFmpegMetadata without duplicating
    opts_merge = {
        "outtmpl": "/out/%(title)s.%(ext)s",
        "postprocessors": [{"key": "FFmpegMetadata", "add_metadata": True}],
    }
    apply_sponsorblock_and_chapter_opts(
        opts_merge,
        {"sponsorblock_mode": "mark", "sponsorblock_categories": ["sponsor"], "embed_chapters": True},
    )
    meta_pps = [pp for pp in opts_merge["postprocessors"] if pp.get("key") == "FFmpegMetadata"]
    assert meta_pps == [{"key": "FFmpegMetadata", "add_metadata": True, "add_chapters": True}]
    keys = [pp["key"] for pp in opts_merge["postprocessors"]]
    assert keys.index("ModifyChapters") < keys.index("FFmpegMetadata")

    # split_chapters=True converts string outtmpl to dict preserving default
    opts_split_str = {"outtmpl": "/out/%(title)s.%(ext)s", "postprocessors": []}
    apply_sponsorblock_and_chapter_opts(
        opts_split_str,
        {"sponsorblock_mode": "off", "embed_chapters": False, "split_chapters": True},
    )
    assert opts_split_str["postprocessors"] == [{"key": "FFmpegSplitChapters", "force_keyframes": False}]
    assert opts_split_str["outtmpl"] == {
        "default": "/out/%(title)s.%(ext)s",
        "chapter": CHAPTER_OUTPUT_TEMPLATE,
    }

    # split_chapters=True preserves existing dict outtmpl["default"]
    opts_split_dict = {"outtmpl": {"default": "/custom/%(id)s.%(ext)s"}, "postprocessors": []}
    apply_sponsorblock_and_chapter_opts(
        opts_split_dict,
        {"sponsorblock_mode": "off", "embed_chapters": True, "split_chapters": True},
    )
    assert opts_split_dict["outtmpl"] == {
        "default": "/custom/%(id)s.%(ext)s",
        "chapter": CHAPTER_OUTPUT_TEMPLATE,
    }
    assert opts_split_dict["postprocessors"] == [
        {"key": "FFmpegMetadata", "add_chapters": True},
        {"key": "FFmpegSplitChapters", "force_keyframes": False},
    ]


def test_download_engine_wires_sponsorblock_chapters_for_video_and_audio(tmp_path):
    captured_opts: list[dict] = []
    added_pps: list[object] = []

    class FakeYDL:
        def __init__(self, options):
            self.options = options
            self.params = options
            captured_opts.append(options)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def add_post_processor(self, postprocessor):
            added_pps.append(postprocessor)

        def prepare_filename(self, info):
            tmpl = self.options["outtmpl"]
            if isinstance(tmpl, dict):
                tmpl = tmpl["default"]
            return str(tmpl).replace("%(title)s", info["title"]).replace("%(height)s", "1080").replace("%(ext)s", info["ext"])

        def extract_info(self, _url, download=False):
            info = {"extractor": "Youtube", "id": "vid1", "title": "Sample", "ext": "mp4", "height": 1080}
            if not download:
                return info
            target = tmp_path / "Sample [1080p].mp4"
            target.write_bytes(os.urandom(40 * 1024))
            info["filepath"] = str(target)
            info["chapters"] = [{"filepath": str(tmp_path / "Sample" / "01 - Intro.mp4")}]
            return info

    class FakeYTDLP:
        YoutubeDL = FakeYDL

    orig_ytdlp = engine_module.yt_dlp
    engine_module.yt_dlp = FakeYTDLP
    try:
        with mock.patch.object(DownloadEngine, "_resolve_ffprobe_path", return_value=None):
            engine = DownloadEngine({}, archive_db_path=tmp_path / "archive.db")
            engine.process_url(
                "https://www.youtube.com/watch?v=vid1",
                {
                    "format": "video",
                    "output_format": "MP4",
                    "output_dir": str(tmp_path),
                    "embed_metadata": True,
                    "embed_chapters": True,
                    "split_chapters": True,
                    "sponsorblock_mode": "remove",
                    "sponsorblock_categories": ["sponsor", "outro"],
                    "clean_sidecars": False,
                },
            )
            video_opts = captured_opts[-1]
            assert video_opts["outtmpl"]["chapter"] == CHAPTER_OUTPUT_TEMPLATE
            assert video_opts["outtmpl"]["default"].endswith("%(title)s [%(height)sp].%(ext)s")
            assert video_opts["postprocessors"] == [
                {"key": "ModifyChapters", "remove_sponsor_segments": {"sponsor", "outro"}},
                {"key": "FFmpegMetadata", "add_chapters": True, "add_metadata": True},
                {"key": "SponsorBlock", "categories": ["sponsor", "outro"], "when": "after_filter"},
                {"key": "FFmpegSplitChapters", "force_keyframes": False},
            ]

            # Audio path with embed_metadata=False, embed_chapters=True, sponsorblock_mode="mark"
            engine.process_url(
                "https://www.youtube.com/watch?v=vid2",
                {
                    "format": "audio",
                    "output_format": "MP3",
                    "output_dir": str(tmp_path),
                    "embed_metadata": False,
                    "embed_chapters": True,
                    "split_chapters": False,
                    "sponsorblock_mode": "mark",
                    "sponsorblock_categories": ["sponsor"],
                    "clean_sidecars": False,
                },
            )
            audio_opts = captured_opts[-1]
            assert isinstance(audio_opts["outtmpl"], str)
            assert audio_opts["postprocessors"] == [
                {"key": "SponsorBlock", "categories": ["sponsor"], "when": "after_filter"},
                {"key": "ModifyChapters", "sponsorblock_chapter_title": "[SponsorBlock]: %(category_names)l"},
                {"key": "FFmpegMetadata", "add_chapters": True},
            ]
            assert len(added_pps) == 1
    finally:
        engine_module.yt_dlp = orig_ytdlp
