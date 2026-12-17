"""Unit tests for Milestone 2 conversion, FFprobe, and network service fixes."""

import json
import os
from pathlib import Path
import sys
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from ggu_vdod.conversion.options import (  # noqa: E402
    CONTAINER_SUPPORTED_VIDEO_CODECS,
    FFmpegCustomAudioConvertPP,
    FFmpegCustomReencodePP,
    audio_conversion_args,
    clean_video_sidecars,
    output_template,
    video_conversion_args,
)
from ggu_vdod.services import network as network_service  # noqa: E402
from ggu_vdod.services import probe as probe_service  # noqa: E402


# ---------------------------------------------------------------------------
# Conversion & Sidecar Policy (conversion/options.py)
# ---------------------------------------------------------------------------


def test_audio_conversion_args_omits_bitrate_for_best_empty_and_lossless():
    for quality in ("Best available", "", None):
        args = audio_conversion_args({"quality": quality, "output_format": "MP3"}, "mp3")
        assert "-b:a" not in args

    for ext, fmt in (("flac", "FLAC"), ("wav", "WAV"), ("aiff", "AIFF"), ("m4a", "ALAC")):
        args = audio_conversion_args({"quality": "320 kbps (Best)", "output_format": fmt}, ext)
        assert "-b:a" not in args


def test_audio_conversion_args_blocks_video_quality_leak():
    for leaked in ("2160p (4K)", "1440p (2K)", "1080p", "720p"):
        args = audio_conversion_args({"quality": leaked, "output_format": "MP3"}, "mp3")
        assert "-b:a" not in args

    for valid, expected in (("256 kbps", "256k"), ("192", "192k"), ("128k", "128k")):
        args = audio_conversion_args({"quality": valid, "output_format": "MP3"}, "mp3")
        assert args[args.index("-b:a") + 1] == expected


def test_audio_passthrough_respects_default_quality_and_overrides(tmp_path):
    pp_empty = FFmpegCustomAudioConvertPP(None, "mp3", ["-vn", "-c:a", "libmp3lame"])
    pp_default = FFmpegCustomAudioConvertPP(None, "mp3", ["-vn", "-c:a", "libmp3lame", "-b:a", "320k"])
    pp_custom = FFmpegCustomAudioConvertPP(None, "mp3", ["-vn", "-c:a", "libmp3lame", "-b:a", "192k"])
    pp_alac = FFmpegCustomAudioConvertPP(None, "m4a", ["-vn", "-c:a", "alac"])
    pp_trimmed = FFmpegCustomAudioConvertPP(
        None, "mp3", ["-vn", "-c:a", "libmp3lame", "-b:a", "320k"], trim_args=["-ss", "5.0"]
    )

    assert pp_empty._is_passthrough("mp3") is True
    assert pp_default._is_passthrough("mp3") is True
    assert pp_custom._is_passthrough("mp3") is False
    assert pp_alac._is_passthrough("m4a") is False
    assert pp_trimmed._is_passthrough("mp3") is False

    src = tmp_path / "track.mp3"
    src.write_bytes(b"mp3data")
    called = []
    pp_default.run_ffmpeg = lambda *a, **kw: called.append(a)
    pp_default.to_screen = lambda *_a, **_kw: None
    _, info = pp_default.run({"filepath": str(src), "ext": "mp3"})
    assert called == []
    assert info["filepath"] == str(src)


def test_custom_pps_remove_source_only_when_replaced_with_nonempty_output(tmp_path):
    # Video: webm -> mp4 removes original webm
    vid_src = tmp_path / "clip.webm"
    vid_src.write_bytes(b"source-webm")
    pp_vid = FFmpegCustomReencodePP(None, "mp4", ["-c:v", "libx264", "-c:a", "aac"])
    pp_vid.to_screen = lambda *_a, **_kw: None
    pp_vid.run_ffmpeg = lambda _in, out, _args: Path(out).write_bytes(b"encoded-mp4")

    _, info = pp_vid.run({"filepath": str(vid_src), "ext": "webm"})
    expected_vid = tmp_path / "clip.mp4"
    assert info["filepath"] == str(expected_vid)
    assert info["ext"] == "mp4"
    assert expected_vid.is_file()
    assert not vid_src.exists()

    # Audio: webm -> mp3 removes original webm
    aud_src = tmp_path / "song.webm"
    aud_src.write_bytes(b"source-opus")
    pp_aud = FFmpegCustomAudioConvertPP(None, "mp3", ["-vn", "-c:a", "libmp3lame"])
    pp_aud.to_screen = lambda *_a, **_kw: None
    pp_aud.run_ffmpeg = lambda _in, out, _args: Path(out).write_bytes(b"encoded-mp3")

    _, info_aud = pp_aud.run({"filepath": str(aud_src), "ext": "webm"})
    expected_aud = tmp_path / "song.mp3"
    assert info_aud["filepath"] == str(expected_aud)
    assert expected_aud.is_file()
    assert not aud_src.exists()

    # Same-extension re-encode keeps the replaced final path
    same_src = tmp_path / "same.mp4"
    same_src.write_bytes(b"old-mp4")
    pp_same = FFmpegCustomReencodePP(None, "mp4", ["-c:v", "libx264", "-c:a", "aac"])
    pp_same.to_screen = lambda *_a, **_kw: None
    pp_same.run_ffmpeg = lambda _in, out, _args: Path(out).write_bytes(b"new-mp4")
    _, info_same = pp_same.run({"filepath": str(same_src), "ext": "mp4"})
    assert info_same["filepath"] == str(same_src)
    assert same_src.read_bytes() == b"new-mp4"

    # Empty (0-byte) converted output must NOT delete source file
    empty_src = tmp_path / "keep.webm"
    empty_src.write_bytes(b"keep-me")
    pp_empty_out = FFmpegCustomAudioConvertPP(None, "mp3", ["-vn", "-c:a", "libmp3lame"])
    pp_empty_out.to_screen = lambda *_a, **_kw: None
    pp_empty_out.run_ffmpeg = lambda _in, out, _args: Path(out).write_bytes(b"")
    pp_empty_out.run({"filepath": str(empty_src), "ext": "webm"})
    assert empty_src.exists()


def test_clean_video_sidecars_recursive_markers_and_mtime(tmp_path):
    sub = tmp_path / "Channel"
    sub.mkdir()
    now = 1_700_000_000.0
    old = now - 500.0

    final_file = sub / "My Video.mp4"
    conv_tmp = sub / "My Video.ggu-conv.mp4"
    converted_tmp = sub / "My Video.ggu-converted.mp4"
    recent_frag = sub / "My Video.f251.webm"
    old_frag = sub / "My Video.f137.mp4"
    old_temp = tmp_path / "unrelated.temp.mp4"

    for p in (final_file, conv_tmp, converted_tmp, recent_frag, old_frag, old_temp):
        p.write_bytes(b"data")

    for p in (final_file, conv_tmp, converted_tmp, recent_frag):
        os.utime(p, (now, now))
    for p in (old_frag, old_temp):
        os.utime(p, (old, old))

    removed = clean_video_sidecars(str(tmp_path), started_at=now, target_ext="mp4")
    assert removed == 3
    assert final_file.exists()
    assert not conv_tmp.exists()
    assert not converted_tmp.exists()
    assert not recent_frag.exists()
    assert old_frag.exists()
    assert old_temp.exists()


def test_output_template_avoids_192kbps_on_lossless_best_and_video_quality(tmp_path):
    tmpl_best = output_template({"format": "audio", "quality": "Best available"}, str(tmp_path), "mp3")
    tmpl_flac = output_template({"format": "audio", "quality": "320 kbps (Best)", "output_format": "FLAC"}, str(tmp_path), "flac")
    tmpl_alac = output_template({"format": "audio", "quality": "320 kbps (Best)", "output_format": "ALAC"}, str(tmp_path), "m4a")
    tmpl_leak = output_template({"format": "audio", "quality": "2160p (4K)"}, str(tmp_path), "mp3")
    tmpl_192 = output_template({"format": "audio", "quality": "192 kbps"}, str(tmp_path), "mp3")

    assert "kbps" not in tmpl_best
    assert "kbps" not in tmpl_flac
    assert "kbps" not in tmpl_alac
    assert "kbps" not in tmpl_leak
    assert "[192kbps]" in tmpl_192


def test_ogv_codec_support_falls_back_to_libtheora():
    assert "VP9" not in CONTAINER_SUPPORTED_VIDEO_CODECS["ogv"]
    args = video_conversion_args(
        {"video_codec": "VP9", "conversion_resolution": "1280x720"},
        "ogv",
    )
    assert "libvpx-vp9" not in args
    assert "libtheora" in args


def test_custom_pps_apply_trim_args_locally_only(tmp_path):
    class FakeYDL:
        params = {}

        def evaluate_outtmpl(self, *_args, **_kwargs):
            return ""

        def to_console_title(self, *_args, **_kwargs):
            return None

    ydl = FakeYDL()
    base_vid = ["-c:v", "libx264", "-c:a", "aac"]
    pp_vid = FFmpegCustomReencodePP(ydl, "mp4", base_vid, trim_args=["-ss", "10.0", "-to", "20.0"], device_id="cpu")
    pp_vid.to_screen = lambda *_a, **_kw: None
    captured_vid = []
    pp_vid.run_ffmpeg = lambda _in, out, args: (captured_vid.append(list(args)), Path(out).write_bytes(b"ok"))

    vfile = tmp_path / "v.mkv"
    vfile.write_bytes(b"v")
    pp_vid.run({"filepath": str(vfile)})
    assert captured_vid[0] == ["-c:v", "libx264", "-c:a", "aac", "-ss", "10.0", "-to", "20.0"]
    assert base_vid == ["-c:v", "libx264", "-c:a", "aac"]
    assert ydl.params == {}

    base_aud = ["-vn", "-c:a", "libmp3lame"]
    pp_aud = FFmpegCustomAudioConvertPP(ydl, "mp3", base_aud, trim_args=["-ss", "5.0"])
    pp_aud.to_screen = lambda *_a, **_kw: None
    captured_aud = []
    pp_aud.run_ffmpeg = lambda _in, out, args: (captured_aud.append(list(args)), Path(out).write_bytes(b"ok"))

    afile = tmp_path / "a.mp3"
    afile.write_bytes(b"a")
    pp_aud.run({"filepath": str(afile)})
    assert captured_aud[0] == ["-vn", "-c:a", "libmp3lame", "-ss", "5.0"]
    assert base_aud == ["-vn", "-c:a", "libmp3lame"]
    assert ydl.params == {}


# ---------------------------------------------------------------------------
# FFprobe Service (services/probe.py)
# ---------------------------------------------------------------------------


def test_get_ffprobe_binary_path_prefers_custom_ffmpeg_dir(tmp_path, monkeypatch):
    default_dir = tmp_path / "default"
    custom_dir = tmp_path / "custom"
    default_dir.mkdir()
    custom_dir.mkdir()

    ffprobe_name = "ffprobe.exe" if sys.platform == "win32" else "ffprobe"
    ffmpeg_name = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"

    default_probe = default_dir / ffprobe_name
    default_probe.write_bytes(b"default")
    monkeypatch.setattr(probe_service, "get_default_ffprobe_path", lambda: str(default_probe))

    custom_ffmpeg = custom_dir / ffmpeg_name
    custom_ffmpeg.write_bytes(b"ffmpeg")
    # No ffprobe beside custom_ffmpeg yet -> falls back to default
    assert probe_service.get_ffprobe_binary_path(str(custom_ffmpeg)) == str(default_probe)

    custom_probe = custom_dir / ffprobe_name
    custom_probe.write_bytes(b"custom")
    assert probe_service.get_ffprobe_binary_path(str(custom_ffmpeg)) == str(custom_probe)


def test_probe_media_file_flags_utf8_and_ignores_attached_pic(tmp_path, monkeypatch):
    ffprobe_name = "ffprobe.exe" if sys.platform == "win32" else "ffprobe"
    custom_dir = tmp_path / "bin"
    custom_dir.mkdir()
    custom_probe = custom_dir / ffprobe_name
    custom_probe.write_bytes(b"stub")

    payload = {
        "format": {"duration": "120.0", "size": "1024", "format_name": "mp3"},
        "streams": [
            {
                "index": 0,
                "codec_type": "audio",
                "codec_name": "mp3",
                "sample_rate": "44100",
                "channels": 2,
            },
            {
                "index": 1,
                "codec_type": "video",
                "codec_name": "mjpeg",
                "width": 500,
                "height": 500,
                "disposition": {"attached_pic": 1},
            },
        ],
        "chapters": [],
    }
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return mock.Mock(returncode=0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(probe_service.subprocess, "run", fake_run)

    res = probe_service.probe_media_file(str(tmp_path / "song.mp3"), ffprobe_path=str(custom_probe))
    assert res["success"] is True
    assert res["video_streams"] == []
    assert len(res["audio_streams"]) == 1
    assert res["is_healthy"] is True

    cmd, kwargs = calls[0]
    assert cmd[0] == str(custom_probe)
    assert "-v" in cmd and cmd[cmd.index("-v") + 1] == "error"
    assert kwargs["encoding"] == "utf-8"
    assert kwargs["errors"] == "replace"

    # Cover-art-only stream with no audio is unhealthy
    payload["streams"] = [payload["streams"][1]]
    res_cover_only = probe_service.probe_media_file(str(tmp_path / "cover.mp3"), ffprobe_path=str(custom_probe))
    assert res_cover_only["success"] is True
    assert res_cover_only["video_streams"] == []
    assert res_cover_only["is_healthy"] is False

    # Non-zero exit captures stderr error cleanly
    monkeypatch.setattr(
        probe_service.subprocess,
        "run",
        lambda *_a, **_kw: mock.Mock(returncode=1, stdout="", stderr="Invalid data found"),
    )
    res_err = probe_service.probe_media_file(str(tmp_path / "broken.mp4"), ffprobe_path=str(custom_probe))
    assert res_err == {"success": False, "error": "Invalid data found"}


def test_parse_time_str_to_seconds_rejects_negative_inputs():
    for bad in ("-30s", "-1:30", "-00:01:30", "-30", "-2.5m", "1:-30"):
        assert probe_service.parse_time_str_to_seconds(bad) is None


# ---------------------------------------------------------------------------
# Network Service (services/network.py)
# ---------------------------------------------------------------------------


def test_looks_like_connection_and_retryable_error_matches_429():
    for err in (
        "HTTP Error 429: Too Many Requests",
        "429",
        "Too many requests from this IP",
        "Rate limit exceeded",
    ):
        assert network_service.looks_like_connection_error(err) is True
        assert network_service.looks_like_retryable_error(err) is True

    assert network_service.looks_like_connection_error("HTTP Error 404: https://example.com/429") is False


def test_explain_download_error_avoids_geo_region_false_positives():
    benign = "HTTP Error 404: https://example.com/george-geography-region-tour"
    assert network_service.explain_download_error(benign) == benign

    for real_geo in (
        "Video unavailable: This video is not available in your country",
        "ERROR: This content is geo-restricted",
        "This stream is region-locked",
    ):
        assert "region-restricted" in network_service.explain_download_error(real_geo).lower()


def test_probe_media_file_falls_back_to_avg_frame_rate_when_r_frame_rate_is_zero(tmp_path, monkeypatch):
    ffprobe_name = "ffprobe.exe" if sys.platform == "win32" else "ffprobe"
    custom_probe = tmp_path / ffprobe_name
    custom_probe.write_bytes(b"stub")

    payload = {
        "format": {"duration": "15.0", "size": "2048", "format_name": "matroska,webm"},
        "streams": [
            {
                "index": 0,
                "codec_type": "video",
                "codec_name": "vp9",
                "width": 1280,
                "height": 720,
                "r_frame_rate": "0/0",
                "avg_frame_rate": "30000/1001",
            }
        ],
        "chapters": [],
    }
    monkeypatch.setattr(
        probe_service.subprocess,
        "run",
        lambda *_a, **_kw: mock.Mock(returncode=0, stdout=json.dumps(payload), stderr=""),
    )

    res = probe_service.probe_media_file(str(tmp_path / "clip.webm"), ffprobe_path=str(custom_probe))
    assert res["success"] is True
    assert res["video_streams"][0]["fps"] == "29.97"


def test_available_final_path_matches_source_case_insensitively(tmp_path):
    from ggu_vdod.conversion.options import _available_final_path

    source = tmp_path / "Sample.MP4"
    source.write_bytes(b"media")
    resolved = _available_final_path(str(tmp_path), "Sample", "mp4", str(source))
    if sys.platform == "win32":
        assert os.path.normcase(os.path.abspath(resolved)) == os.path.normcase(os.path.abspath(source))
    else:
        assert resolved == str(tmp_path / "Sample.mp4")
