"""Regression tests ensuring downloader reuses verified ffprobe metadata instead of probing twice."""

from __future__ import annotations

import os
import sys
import threading
import types
from pathlib import Path
from unittest import mock

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from ggu_vdod.download import engine as engine_module
from ggu_vdod.download.engine import DownloadEngine


def _make_media_file(path, size: int = 40 * 1024, payload: bytes = b"A"):
    path.write_bytes(payload * size)
    return str(path)


def _sample_probe(width: int = 1920, height: int = 1080, vcodec: str = "H264", acodec: str = "AAC") -> dict:
    return {
        "success": True,
        "is_healthy": True,
        "video_streams": [{"width": width, "height": height, "codec_name": vcodec}],
        "audio_streams": [{"codec_name": acodec}],
    }


def _sample_info() -> dict:
    return {
        "requested_formats": [
            {"format_id": "137", "height": 1080, "vcodec": "h264", "ext": "mp4"},
            {"format_id": "140", "acodec": "aac", "ext": "m4a"},
        ]
    }


def test_verify_and_report_reuse_single_ffprobe_call(tmp_path):
    final_file = _make_media_file(tmp_path / "video.mp4")
    logs: list[str] = []
    engine = DownloadEngine({}, log=logs.append)
    expected = _sample_probe(1280, 720, "H264", "AAC")

    with mock.patch("ggu_vdod.services.probe.get_ffprobe_binary_path", return_value="ffprobe.exe") as get_p, \
            mock.patch("ggu_vdod.services.probe.probe_media_file", return_value=expected) as probe_fn:
        returned = engine._verify_integrity(final_file)
        engine._report_selected_format(_sample_info(), {"quality": "720p"}, "mp4", final_file)

    assert returned == expected
    get_p.assert_called_once()
    probe_fn.assert_called_once()
    assert any("Verified output file on disk: 1280x720 (720p), video=H264, audio=AAC" in line for line in logs)


def test_report_consumes_cache_so_later_call_reprobes(tmp_path):
    final_file = _make_media_file(tmp_path / "video.mp4")
    engine = DownloadEngine({})

    with mock.patch("ggu_vdod.services.probe.get_ffprobe_binary_path", return_value="ffprobe.exe"), \
            mock.patch("ggu_vdod.services.probe.probe_media_file", return_value=_sample_probe()) as probe_fn:
        engine._verify_integrity(final_file)
        engine._report_selected_format(_sample_info(), {}, "mp4", final_file)
        assert probe_fn.call_count == 1

        engine._report_selected_format(_sample_info(), {}, "mp4", final_file)
        assert probe_fn.call_count == 2


def test_report_falls_back_when_verify_not_run(tmp_path):
    final_file = _make_media_file(tmp_path / "video.mp4")
    logs: list[str] = []
    engine = DownloadEngine({}, log=logs.append)

    with mock.patch("ggu_vdod.services.probe.get_ffprobe_binary_path", return_value="ffprobe.exe"), \
            mock.patch("ggu_vdod.services.probe.probe_media_file", return_value=_sample_probe(640, 360)) as probe_fn:
        engine._report_selected_format(_sample_info(), {}, "mp4", final_file)

    probe_fn.assert_called_once()
    assert any("640x360 (360p)" in line for line in logs)


def test_report_falls_back_when_verify_failed_or_returned_no_metadata(tmp_path):
    final_file = _make_media_file(tmp_path / "video.mp4")
    logs: list[str] = []
    engine = DownloadEngine({}, log=logs.append)

    with mock.patch("ggu_vdod.services.probe.get_ffprobe_binary_path", return_value="ffprobe.exe"), \
            mock.patch(
                "ggu_vdod.services.probe.probe_media_file",
                side_effect=[{"success": False, "error": "bad file"}, _sample_probe(854, 480)],
            ) as probe_fn:
        with pytest.raises(ValueError, match="bad file"):
            engine._verify_integrity(final_file)
        engine._report_selected_format(_sample_info(), {}, "mp4", final_file)

    assert probe_fn.call_count == 2
    assert any("854x480 (480p)" in line for line in logs)

    logs.clear()
    with mock.patch("ggu_vdod.services.probe.get_ffprobe_binary_path", side_effect=[None, "ffprobe.exe"]), \
            mock.patch("ggu_vdod.services.probe.probe_media_file", return_value=_sample_probe(640, 480)) as probe_fn:
        assert engine._verify_integrity(final_file) is None
        engine._report_selected_format(_sample_info(), {}, "mp4", final_file)

    probe_fn.assert_called_once()
    assert any("640x480 (480p)" in line for line in logs)


def test_verify_clears_stale_cache_when_next_verify_fails_or_skips_ffprobe(tmp_path):
    file_a = _make_media_file(tmp_path / "a.mp4")
    engine = DownloadEngine({})

    with mock.patch("ggu_vdod.services.probe.get_ffprobe_binary_path", return_value="ffprobe.exe"), \
            mock.patch("ggu_vdod.services.probe.probe_media_file", return_value=_sample_probe(1920, 1080)) as probe_fn:
        engine._verify_integrity(file_a)
        assert probe_fn.call_count == 1

    # Second verify skips ffprobe -> cache from file_a must be cleared
    with mock.patch("ggu_vdod.services.probe.get_ffprobe_binary_path", side_effect=[None, "ffprobe.exe"]), \
            mock.patch("ggu_vdod.services.probe.probe_media_file", return_value=_sample_probe(640, 360)) as probe_fn:
        assert engine._verify_integrity(file_a) is None
        engine._report_selected_format(_sample_info(), {}, "mp4", file_a)
        probe_fn.assert_called_once()


def test_report_reprobes_when_path_differs(tmp_path):
    file_a = _make_media_file(tmp_path / "a.mp4")
    file_b = _make_media_file(tmp_path / "b.mp4")
    logs: list[str] = []
    engine = DownloadEngine({}, log=logs.append)

    with mock.patch("ggu_vdod.services.probe.get_ffprobe_binary_path", return_value="ffprobe.exe"), \
            mock.patch(
                "ggu_vdod.services.probe.probe_media_file",
                side_effect=[_sample_probe(1920, 1080), _sample_probe(640, 360)],
            ) as probe_fn:
        engine._verify_integrity(file_a)
        engine._report_selected_format(_sample_info(), {}, "mp4", file_b)

    assert probe_fn.call_count == 2
    assert any("640x360 (360p)" in line for line in logs)
    assert not any("1920x1080" in line for line in logs)


def test_report_reprobes_when_file_size_changes(tmp_path):
    target = _make_media_file(tmp_path / "video.mp4", size=40 * 1024)
    logs: list[str] = []
    engine = DownloadEngine({}, log=logs.append)

    with mock.patch("ggu_vdod.services.probe.get_ffprobe_binary_path", return_value="ffprobe.exe"), \
            mock.patch(
                "ggu_vdod.services.probe.probe_media_file",
                side_effect=[_sample_probe(1920, 1080), _sample_probe(1280, 720)],
            ) as probe_fn:
        engine._verify_integrity(target)
        # Simulate post-process / remux changing file size
        with open(target, "ab") as handle:
            handle.write(b"EXTRA")
        engine._report_selected_format(_sample_info(), {}, "mp4", target)

    assert probe_fn.call_count == 2
    assert any("1280x720 (720p)" in line for line in logs)


def test_report_reprobes_when_mtime_changes_with_same_size(tmp_path):
    target = _make_media_file(tmp_path / "video.mp4", size=40 * 1024)
    logs: list[str] = []
    engine = DownloadEngine({}, log=logs.append)

    with mock.patch("ggu_vdod.services.probe.get_ffprobe_binary_path", return_value="ffprobe.exe"), \
            mock.patch(
                "ggu_vdod.services.probe.probe_media_file",
                side_effect=[_sample_probe(1920, 1080), _sample_probe(854, 480)],
            ) as probe_fn:
        engine._verify_integrity(target)
        st = os.stat(target)
        os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
        engine._report_selected_format(_sample_info(), {}, "mp4", target)

    assert probe_fn.call_count == 2
    assert any("854x480 (480p)" in line for line in logs)


def test_verify_does_not_cache_if_file_changes_during_probe(tmp_path):
    target = _make_media_file(tmp_path / "video.mp4", size=40 * 1024)
    logs: list[str] = []
    engine = DownloadEngine({}, log=logs.append)
    calls = 0

    def mutating_probe(path, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            with open(path, "ab") as handle:
                handle.write(b"MUTATED")
            return _sample_probe(1920, 1080)
        return _sample_probe(640, 360)

    with mock.patch("ggu_vdod.services.probe.get_ffprobe_binary_path", return_value="ffprobe.exe"), \
            mock.patch("ggu_vdod.services.probe.probe_media_file", side_effect=mutating_probe):
        engine._verify_integrity(target)
        engine._report_selected_format(_sample_info(), {}, "mp4", target)

    assert calls == 2
    assert any("640x360 (360p)" in line for line in logs)


def test_cached_probe_is_thread_local(tmp_path):
    file_a = _make_media_file(tmp_path / "a.mp4")
    engine = DownloadEngine({})
    other_thread_logs: list[str] = []
    engine._log = other_thread_logs.append
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def worker_b():
        try:
            barrier.wait(timeout=5)
            engine._report_selected_format(_sample_info(), {}, "mp4", file_a)
        except BaseException as exc:
            errors.append(exc)

    with mock.patch("ggu_vdod.services.probe.get_ffprobe_binary_path", return_value="ffprobe.exe"), \
            mock.patch(
                "ggu_vdod.services.probe.probe_media_file",
                side_effect=[_sample_probe(1920, 1080), _sample_probe(640, 360)],
            ) as probe_fn:
        t = threading.Thread(target=worker_b)
        t.start()
        engine._verify_integrity(file_a)
        barrier.wait(timeout=5)
        t.join(timeout=5)
        # Thread A still owns its own cached probe and consumes it without a 3rd call.
        engine._report_selected_format(_sample_info(), {}, "mp4", file_a)

    assert not errors
    assert probe_fn.call_count == 2
    assert any("640x360 (360p)" in line for line in other_thread_logs)
    assert any("1920x1080 (1080p)" in line for line in other_thread_logs)


def test_process_url_invokes_ffprobe_once(tmp_path):
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    final_file = _make_media_file(output_dir / "clip.mp4", size=40 * 1024)
    logs: list[str] = []

    class FakeYDL:
        def __init__(self, _opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def extract_info(self, _url, download=True):
            assert download is True
            return {
                "title": "Sample Clip",
                "extractor": "generic",
                "id": "clip1",
                "ext": "mp4",
                "filepath": final_file,
                "requested_formats": [
                    {"format_id": "137", "height": 1080, "vcodec": "h264", "ext": "mp4"},
                    {"format_id": "140", "acodec": "aac", "ext": "m4a"},
                ],
            }

    fake_yt_dlp = types.SimpleNamespace(YoutubeDL=FakeYDL)
    settings = {
        "output_dir": str(output_dir),
        "format": "video",
        "output_format": "mp4",
        "quality": "1080p",
        "write_archive": False,
        "clean_sidecars": False,
        "check_disk_space": False,
    }
    engine = DownloadEngine(settings, log=logs.append)

    with mock.patch.object(engine_module, "load_yt_dlp", return_value=fake_yt_dlp), \
            mock.patch("ggu_vdod.services.probe.get_ffprobe_binary_path", return_value="ffprobe.exe") as get_p, \
            mock.patch("ggu_vdod.services.probe.probe_media_file", return_value=_sample_probe(1920, 1080)) as probe_fn:
        engine.process_url("https://example.com/clip", settings)

    get_p.assert_called_once()
    probe_fn.assert_called_once()
    assert any("Verified output file on disk: 1920x1080 (1080p), video=H264, audio=AAC" in line for line in logs)
    assert getattr(engine._tls, "_verified_probe", None) is None


def test_audio_only_verified_probe_is_reused_without_second_call(tmp_path):
    target = _make_media_file(tmp_path / "track.mp3", size=40 * 1024)
    engine = DownloadEngine({})
    audio_probe = {
        "success": True,
        "is_healthy": True,
        "video_streams": [],
        "audio_streams": [{"codec_name": "MP3"}],
    }
    audio_info = {"requested_formats": [{"format_id": "ba", "acodec": "mp3", "ext": "mp3"}]}

    with mock.patch("ggu_vdod.services.probe.get_ffprobe_binary_path", return_value="ffprobe.exe") as get_p, \
            mock.patch("ggu_vdod.services.probe.probe_media_file", return_value=audio_probe) as probe_fn:
        engine._verify_integrity(target)
        engine._report_selected_format(audio_info, {"format": "audio"}, "mp3", target)

    get_p.assert_called_once()
    probe_fn.assert_called_once()


def test_report_reprobes_on_atomic_replace_with_same_size_and_mtime(tmp_path):
    target = tmp_path / "video.mp4"
    replacement = tmp_path / "video.new.mp4"
    target_path = _make_media_file(target, size=40 * 1024, payload=b"A")
    replacement_path = _make_media_file(replacement, size=40 * 1024, payload=b"B")
    orig_stat = os.stat(target_path)
    os.utime(replacement_path, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
    logs: list[str] = []
    engine = DownloadEngine({}, log=logs.append)

    with mock.patch("ggu_vdod.services.probe.get_ffprobe_binary_path", return_value="ffprobe.exe"), \
            mock.patch(
                "ggu_vdod.services.probe.probe_media_file",
                side_effect=[_sample_probe(1920, 1080), _sample_probe(1280, 720)],
            ) as probe_fn:
        engine._verify_integrity(target_path)
        os.replace(replacement_path, target_path)
        # Ensure mtime_ns and size match exactly across replacement so inode check is exercised
        os.utime(target_path, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
        engine._report_selected_format(_sample_info(), {}, "mp4", target_path)

    assert probe_fn.call_count == 2
    assert any("1280x720 (720p)" in line for line in logs)
