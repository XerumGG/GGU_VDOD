"""Offline unit tests for DownloadPlan preview classification, CLI command builder, and secret redaction."""

from __future__ import annotations

from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))


def test_instant_remux_vs_transcode_classification(tmp_path):
    from ggu_vdod.core.plan_preview import DownloadPlan, build_download_plan
    from ggu_vdod.core.presets import apply_preset_to_settings, get_preset_by_id

    out_dir = str(tmp_path / "downloads")

    # 1. Default video settings -> instant_remux
    plan_default = build_download_plan({
        "format": "video",
        "quality": "Best available",
        "output_format": "MP4",
        "output_dir": out_dir,
    })
    assert isinstance(plan_default, DownloadPlan)
    assert plan_default.execution_mode == "instant_remux"
    assert "remux" in plan_default.reason.lower()
    assert "--remux-video mp4" in plan_default.cli_command
    assert plan_default.has_redacted_secrets is False

    # 2. Smart Best MP4 & Archival MKV -> instant_remux
    for pid in ("smart_best_mp4", "smart_archive"):
        cfg = apply_preset_to_settings(get_preset_by_id(pid), {"output_dir": out_dir})
        plan = build_download_plan(cfg)
        assert plan.execution_mode == "instant_remux", pid

    # 3. Video codec override -> transcode
    plan_h264 = build_download_plan({
        "format": "video",
        "quality": "Best available",
        "output_format": "MP4",
        "video_codec": "H.264",
        "output_dir": out_dir,
    })
    assert plan_h264.execution_mode == "transcode"
    assert "Video codec override: H.264" in plan_h264.reason
    assert "Video codec override: H.264" in plan_h264.active_overrides
    assert "--postprocessor-args" in plan_h264.cli_command
    assert "libx264" in plan_h264.cli_command

    # 4. Resolution override -> transcode
    plan_res = build_download_plan({
        "format": "video",
        "quality": "Best available",
        "output_format": "MP4",
        "conversion_resolution": "1280x720",
        "output_dir": out_dir,
    })
    assert plan_res.execution_mode == "transcode"
    assert "Resolution scaled to 720p" in plan_res.reason

    # 5. Trim override -> transcode
    plan_trim = build_download_plan({
        "format": "video",
        "output_format": "MP4",
        "start_time": "00:10",
        "end_time": "00:45",
        "output_dir": out_dir,
    })
    assert plan_trim.execution_mode == "transcode"
    assert "trim" in plan_trim.reason.lower()
    assert "--download-sections" in plan_trim.cli_command
    assert "--force-keyframes-at-cuts" in plan_trim.cli_command

    # 6. Audio MP3 conversion -> transcode
    plan_mp3 = build_download_plan(
        apply_preset_to_settings(get_preset_by_id("smart_mp3"), {"output_dir": out_dir})
    )
    assert plan_mp3.execution_mode == "transcode"
    assert "Audio conversion to MP3" in plan_mp3.reason
    assert "-x" in plan_mp3.cli_command
    assert "--audio-format mp3" in plan_mp3.cli_command
    assert "--audio-quality 320K" in plan_mp3.cli_command

    # 7. Audio passthrough check reused from FFmpegCustomAudioConvertPP
    plan_m4a_pass = build_download_plan(
        {
            "format": "audio",
            "quality": "128 kbps",
            "output_format": "M4A",
            "output_dir": out_dir,
        },
        preview_meta={"ext": "m4a", "abr": 128},
    )
    assert plan_m4a_pass.execution_mode == "instant_remux"
    assert "passthrough" in plan_m4a_pass.reason.lower()

    # 8. Lossless ALAC in M4A still requires transcode even if source is m4a
    plan_alac = build_download_plan(
        {
            "format": "audio",
            "quality": "320 kbps (Best)",
            "output_format": "ALAC",
            "output_dir": out_dir,
        },
        preview_meta={"ext": "m4a", "abr": 256},
    )
    assert plan_alac.execution_mode == "transcode"

    # 9. Creator presets all trigger transcode with appropriate codecs/rates
    for pid in (
        "creator_premiere",
        "creator_davinci",
        "creator_unreal",
        "creator_blender",
        "creator_flstudio",
    ):
        cfg = apply_preset_to_settings(get_preset_by_id(pid), {"output_dir": out_dir})
        plan = build_download_plan(cfg)
        assert plan.execution_mode == "transcode", pid


def test_cli_command_flags_for_subtitles_sponsorblock_chapters_and_template(tmp_path):
    from ggu_vdod.core.plan_preview import build_download_plan

    out_dir = str(tmp_path / "media")
    plan = build_download_plan(
        {
            "format": "video",
            "quality": "1080p",
            "output_format": "MKV",
            "output_dir": out_dir,
            "filename_pattern": "%(uploader)s - %(title)s",
            "embed_subtitles": True,
            "auto_subtitles": True,
            "subtitle_langs": "en.*,es",
            "embed_metadata": True,
            "embed_chapters": True,
            "split_chapters": True,
            "embed_thumbnail": True,
            "sponsorblock_mode": "remove",
            "sponsorblock_categories": ["sponsor", "intro"],
            "live_start_from_beginning": True,
            "cookies_browser": "Firefox",
        },
        preview_meta={"webpage_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
    )

    cmd = plan.cli_command
    assert cmd.startswith("yt-dlp ")
    assert "--no-playlist" in cmd
    assert "height=1080" in cmd
    assert "--merge-output-format mkv" in cmd
    assert "%(uploader)s - %(title)s.%(ext)s" in cmd
    assert "--write-subs" in cmd
    assert "--embed-subs" in cmd
    assert "--write-auto-subs" in cmd
    assert "--sub-langs" in cmd
    assert "en.*,es" in cmd
    assert "--embed-metadata" in cmd
    assert "--embed-chapters" in cmd
    assert "--split-chapters" in cmd
    assert "--embed-thumbnail" in cmd
    assert "--sponsorblock-remove sponsor,intro" in cmd
    assert "--live-from-start" in cmd
    assert "--cookies-from-browser firefox" in cmd
    assert "https://www.youtube.com/watch?v=dQw4w9WgXcQ" in cmd
    assert plan.has_redacted_secrets is False


def test_secret_redaction_default_and_include_secrets_opt_in(tmp_path):
    from ggu_vdod.core.plan_preview import REDACTED_COOKIES_PLACEHOLDER, build_download_plan

    cookies_path = str(tmp_path / "private" / "my_secret_cookies.txt")
    cfg = {
        "format": "video",
        "output_format": "MP4",
        "output_dir": str(tmp_path),
        "proxy": "http://alice:SuperSecretPass!@proxy.internal:8080",
        "cookies_file": cookies_path,
    }

    redacted_plan = build_download_plan(cfg)
    assert redacted_plan.has_redacted_secrets is True
    assert "SuperSecretPass!" not in redacted_plan.cli_command
    assert "http://alice:***@proxy.internal:8080" in redacted_plan.cli_command
    assert "my_secret_cookies.txt" not in redacted_plan.cli_command
    assert REDACTED_COOKIES_PLACEHOLDER in redacted_plan.cli_command

    raw_plan = build_download_plan(cfg, include_secrets=True)
    assert raw_plan.has_redacted_secrets is False
    assert "http://alice:SuperSecretPass!@proxy.internal:8080" in raw_plan.cli_command
    assert cookies_path in raw_plan.cli_command

    # Proxy without credentials should not mark has_redacted_secrets=True
    clean_proxy_plan = build_download_plan({
        "format": "video",
        "output_format": "MP4",
        "output_dir": str(tmp_path),
        "proxy": "http://127.0.0.1:8888",
    })
    assert clean_proxy_plan.has_redacted_secrets is False
    assert "http://127.0.0.1:8888" in clean_proxy_plan.cli_command
