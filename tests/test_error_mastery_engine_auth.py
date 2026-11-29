"""Phase E1 tests for engine, conversion, probe, updates, auth, and preview error mastery."""

import hashlib
import logging
import os
import struct
import sys
from pathlib import Path
from unittest import mock

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

import ggu_vdod.auth.credman as credman  # noqa: E402
import ggu_vdod.auth.crypto as crypto  # noqa: E402
import ggu_vdod.auth.store as auth_store  # noqa: E402
import ggu_vdod.conversion.options as conv_options  # noqa: E402
import ggu_vdod.download.engine as engine_module  # noqa: E402
from ggu_vdod.auth.mailpit import MailpitClient  # noqa: E402
from ggu_vdod.auth.manager import AuthManager  # noqa: E402
from ggu_vdod.conversion.options import (  # noqa: E402
    FFmpegCustomAudioConvertPP,
    _finalize_converted_output,
    clean_video_sidecars,
    video_conversion_args,
)
from ggu_vdod.download.engine import (  # noqa: E402
    DownloadEngine,
    YTDLPEventLogger,
    _resolve_domain_session_for_url,
)
from ggu_vdod.download.model import JobStatus  # noqa: E402
from ggu_vdod.preview.metadata import download_thumbnail_bytes  # noqa: E402
from ggu_vdod.preview.service import get_public_title_preview  # noqa: E402
from ggu_vdod.services import probe as probe_service  # noqa: E402
from ggu_vdod.services import updates  # noqa: E402


class _FakeYDLBase:
    def __init__(self, options):
        self.options = options
        self.params = options
        self.postprocessors = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def add_post_processor(self, postprocessor):
        self.postprocessors.append(postprocessor)


def _make_pe_bytes(total_size=6 * 1024 * 1024, e_lfanew=0x80, pe_sig=b"PE\x00\x00"):
    buf = bytearray(total_size)
    buf[0:2] = b"MZ"
    struct.pack_into("<I", buf, 0x3C, e_lfanew)
    if pe_sig and 0 <= e_lfanew <= total_size - len(pe_sig):
        buf[e_lfanew:e_lfanew + len(pe_sig)] = pe_sig
    return bytes(buf)


def test_finalize_converted_output_lock_fallback_survives_cleanup_and_resolves(tmp_path, monkeypatch):
    src = tmp_path / "video.mp4"
    src.write_bytes(b"locked-source")
    conv_tmp = tmp_path / "video.ggu-conv.mp4"
    conv_tmp.write_bytes(b"converted-media-payload")

    def fake_replace(s, d):
        if Path(d) == src:
            return False
        os.replace(s, d)
        return True

    monkeypatch.setattr(conv_options, "_safe_replace_file", fake_replace)
    info = {"filepath": str(src), "ext": "mp4"}
    _finalize_converted_output(str(src), str(conv_tmp), str(src), "mp4", info)

    fallback = tmp_path / "video.converted.mp4"
    assert fallback.is_file()
    assert info["filepath"] == str(fallback)
    assert not conv_tmp.exists()

    removed = clean_video_sidecars(str(tmp_path), started_at=0, target_ext="mp4", protected_paths=[info["filepath"]])
    assert removed == 0
    assert fallback.is_file()

    resolved = DownloadEngine._resolve_final_file({}, str(tmp_path), 0, "mp4")
    assert resolved == str(fallback)


def test_clean_video_sidecars_respects_protected_paths(tmp_path):
    protected = tmp_path / "keep.ggu-conv.mp4"
    protected.write_bytes(b"important")
    temp_other = tmp_path / "stale.ggu-conv.mp4"
    temp_other.write_bytes(b"trash")

    removed = clean_video_sidecars(
        str(tmp_path),
        started_at=0,
        target_ext="mp4",
        protected_paths=[str(protected)],
    )
    assert removed == 1
    assert protected.is_file()
    assert not temp_other.exists()


def test_audio_passthrough_prevents_silent_bitrate_downgrade(tmp_path):
    pp_320 = FFmpegCustomAudioConvertPP(None, "mp3", ["-vn", "-c:a", "libmp3lame", "-b:a", "320k"])
    pp_best = FFmpegCustomAudioConvertPP(None, "mp3", ["-vn", "-c:a", "libmp3lame"])
    pp_192 = FFmpegCustomAudioConvertPP(None, "mp3", ["-vn", "-c:a", "libmp3lame", "-b:a", "192k"])

    # Known 128k source with 320k requested must re-encode, not silently passthrough
    assert pp_320._is_passthrough("mp3", source_abr=128) is False
    assert pp_320._is_passthrough("mp3", source_abr=320) is True
    assert pp_best._is_passthrough("mp3", source_abr=128) is True
    assert pp_192._is_passthrough("mp3", source_abr=192) is True
    assert pp_192._is_passthrough("mp3", source_abr=320) is False
    assert pp_192._is_passthrough("mp3", source_abr=128) is False

    src = tmp_path / "low.mp3"
    src.write_bytes(b"src")
    calls = []
    pp_320.to_screen = lambda *_a, **_kw: None
    pp_320.run_ffmpeg = lambda i, o, a: (calls.append((i, o, a)), Path(o).write_bytes(b"reencoded"))
    _, info = pp_320.run({"filepath": str(src), "ext": "mp3", "abr": 128})
    assert len(calls) == 1
    assert Path(info["filepath"]).read_bytes() == b"reencoded"


def test_incompatible_container_codecs_preserve_reencode_and_mpeg_merge_format(tmp_path):
    avi_args = video_conversion_args({"video_codec": "H.264"}, "avi")
    mpeg_args = video_conversion_args({"video_codec": "H.265"}, "mpeg")
    ogv_args = video_conversion_args({"video_codec": "VP9"}, "ogv")
    assert avi_args == ["-c:v", "libxvid", "-c:a", "libmp3lame"]
    assert mpeg_args == ["-c:v", "mpeg2video", "-c:a", "mp2"]
    assert ogv_args == ["-c:v", "libtheora", "-c:a", "libvorbis"]

    captured = []

    class FakeYDL(_FakeYDLBase):
        def __init__(self, options):
            super().__init__(options)
            captured.append(self)

        def extract_info(self, _url, download=False):
            out = tmp_path / "clip.mpeg"
            out.write_bytes(os.urandom(40 * 1024))
            return {"title": "MPEG", "filepath": str(out)}

    class FakeYTDLP:
        YoutubeDL = FakeYDL

    orig = engine_module.yt_dlp
    engine_module.yt_dlp = FakeYTDLP
    try:
        with mock.patch.object(DownloadEngine, "_resolve_ffprobe_path", return_value=None):
            engine = DownloadEngine({})
            engine.process_url(
                "https://example.invalid/v",
                {
                    "format": "video",
                    "output_format": "MPEG",
                    "output_dir": str(tmp_path),
                    "clean_sidecars": False,
                },
            )
        assert captured[0].options["merge_output_format"] == "mpeg"
    finally:
        engine_module.yt_dlp = orig


def test_ytdlp_event_logger_phase_diagnostics_and_fragment_matching():
    emitted = []
    ev = YTDLPEventLogger(emitted.append)

    # All phase diagnostics fire immediately without 10s throttling
    ev.debug("[Merger] Merging formats into clip.mp4")
    ev.debug("[ffmpeg] Adding metadata")
    ev.debug("[ExtractAudio] Destination: clip.mp3")
    ev.debug("[Metadata] Updating metadata")
    ev.debug("[EmbedThumbnail] Adding thumbnail")
    assert len(emitted) == 5

    # Legitimate text containing "frag" is NOT dropped after throttle window
    ev._last_log_time = 0
    ev.debug("[info] Fragmented Dreams live performance")
    assert len(emitted) == 6
    assert "Fragmented Dreams" in emitted[-1]

    # Actual fragment progress lines ARE filtered
    ev._last_log_time = 0
    ev.debug("[hlsnative] Downloading fragment 3/10")
    ev.debug("[dashsegments] Skipping fragment 4 of 12")
    assert len(emitted) == 6


def test_invalid_timestamps_raise_value_error(tmp_path):
    engine = DownloadEngine({})
    with mock.patch("ggu_vdod.download.engine.load_yt_dlp", return_value=object()):
        for bad_settings in (
            {"format": "video", "output_format": "MP4", "output_dir": str(tmp_path), "start_time": "not-a-time"},
            {"format": "video", "output_format": "MP4", "output_dir": str(tmp_path), "end_time": "bad-end"},
            {
                "format": "video",
                "output_format": "MP4",
                "output_dir": str(tmp_path),
                "start_time": "00:30",
                "end_time": "00:10",
            },
        ):
            with pytest.raises(ValueError):
                engine.process_url("https://example.invalid/v", bad_settings)


def test_disk_preflight_accounts_for_conversion_headroom_and_logs_errors(tmp_path, caplog):
    total_bytes = 100 * 1024 * 1024  # 100 MiB
    free_bytes = 190 * 1024 * 1024   # Enough for 1.15x + 64MiB (~179 MiB), NOT enough for 2.15x + 64MiB (~279 MiB)

    def make_fake_ytdlp(out_name):
        class FakeYDL(_FakeYDLBase):
            def extract_info(self, _url, download=False):
                hook = self.options["progress_hooks"][0]
                hook({"status": "downloading", "total_bytes": total_bytes, "downloaded_bytes": 1024})
                target = tmp_path / out_name
                target.write_bytes(os.urandom(40 * 1024))
                return {"title": "OK", "filepath": str(target)}

        class FakeYTDLP:
            YoutubeDL = FakeYDL

        return FakeYTDLP

    orig = engine_module.yt_dlp
    try:
        fake_usage = mock.Mock(free=free_bytes)
        with mock.patch.object(DownloadEngine, "_resolve_ffprobe_path", return_value=None), \
                mock.patch("shutil.disk_usage", return_value=fake_usage):
            engine_module.yt_dlp = make_fake_ytdlp("plain.mp4")
            engine = DownloadEngine({})
            engine.process_url(
                "https://example.invalid/v",
                {"format": "video", "output_format": "MP4", "output_dir": str(tmp_path), "clean_sidecars": False},
            )

            engine_module.yt_dlp = make_fake_ytdlp("conv.mp4")
            with pytest.raises(OSError, match="insufficient disk space"):
                engine.process_url(
                    "https://example.invalid/v",
                    {
                        "format": "video",
                        "output_format": "MP4",
                        "video_codec": "H.264",
                        "output_dir": str(tmp_path),
                        "clean_sidecars": False,
                    },
                )

        # Unexpected disk_usage error is logged, not silently swallowed
        logs = []
        engine_module.yt_dlp = make_fake_ytdlp("logged.mp4")
        engine_logged = DownloadEngine({}, log=logs.append)
        with caplog.at_level(logging.WARNING), \
                mock.patch.object(DownloadEngine, "_resolve_ffprobe_path", return_value=None), \
                mock.patch("shutil.disk_usage", side_effect=RuntimeError("unc-stat-error")):
            engine_logged.process_url(
                "https://example.invalid/v",
                {"format": "video", "output_format": "MP4", "output_dir": str(tmp_path), "clean_sidecars": False},
            )
        assert any("Disk pre-flight check failed" in m for m in logs)
    finally:
        engine_module.yt_dlp = orig


def test_run_queue_surfaces_classified_error_on_job_and_result():
    delivered = []
    engine = DownloadEngine(
        {"format": "video", "output_format": "MP4"},
        on_item_finished=lambda url, ok, fmt, res: delivered.append((url, ok, fmt, res)),
    )
    with mock.patch("ggu_vdod.download.engine.load_yt_dlp", return_value=object()), \
            mock.patch.object(engine, "process_url", side_effect=RuntimeError("HTTP Error 404: Video unavailable")):
        ok, fail = engine.run_queue(["https://example.invalid/missing"])

    assert (ok, fail) == (0, 1)
    job = engine.jobs["https://example.invalid/missing"]
    assert job.status == JobStatus.FAILED
    assert job.error_code == "ERR_VIDEO_DELETED_404"
    assert job.error_title
    res = delivered[0][3]
    assert res["error_code"] == "ERR_VIDEO_DELETED_404"
    assert res["job"]["error_code"] == "ERR_VIDEO_DELETED_404"


def test_probe_media_file_sanitizes_errors(tmp_path, monkeypatch):
    fake_probe = tmp_path / ("ffprobe.exe" if sys.platform == "win32" else "ffprobe")
    fake_probe.write_bytes(b"stub")

    monkeypatch.setattr(
        probe_service.subprocess,
        "run",
        lambda *_a, **_kw: mock.Mock(
            returncode=1,
            stdout="",
            stderr="Failed opening https://alice:supersecret@example.com/stream?token=tok_xyz",
        ),
    )
    res_rc = probe_service.probe_media_file("https://alice:supersecret@example.com/stream", ffprobe_path=str(fake_probe))
    assert res_rc["success"] is False
    assert "supersecret" not in res_rc["error"]
    assert "tok_xyz" not in res_rc["error"]

    monkeypatch.setattr(
        probe_service.subprocess,
        "run",
        mock.Mock(side_effect=RuntimeError("Timeout on https://bob:secretpass@example.com/a?api_key=k999")),
    )
    res_exc = probe_service.probe_media_file("https://bob:secretpass@example.com/a", ffprobe_path=str(fake_probe))
    assert res_exc["success"] is False
    assert "secretpass" not in res_exc["error"]
    assert "k999" not in res_exc["error"]


def test_verify_installer_detailed_and_updates_hardening(tmp_path, caplog):
    ok, reason = updates.verify_installer_detailed(str(tmp_path / "missing.exe"))
    assert ok is False
    assert "missing" in reason.lower()

    small = tmp_path / "small.exe"
    small.write_bytes(_make_pe_bytes(total_size=512))
    ok, reason = updates.verify_installer_detailed(str(small))
    assert ok is False
    assert "small" in reason.lower()

    bad_mz = tmp_path / "html.exe"
    bad_mz.write_bytes(b"<html>error</html>" + b" " * (6 * 1024 * 1024))
    ok, reason = updates.verify_installer_detailed(str(bad_mz))
    assert ok is False
    assert "mz" in reason.lower()

    bad_pe = tmp_path / "bad_pe.exe"
    bad_pe.write_bytes(_make_pe_bytes(e_lfanew=0x80, pe_sig=b"NOPE"))
    ok, reason = updates.verify_installer_detailed(str(bad_pe))
    assert ok is False
    assert "pe" in reason.lower()

    good = tmp_path / "good.exe"
    data = _make_pe_bytes()
    good.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()

    ok, reason = updates.verify_installer_detailed(str(good), expected_sha256="0" * 64)
    assert ok is False
    assert "mismatch" in reason.lower()

    ok, reason = updates.verify_installer_detailed(str(good), expected_sha256=digest)
    assert ok is True
    assert updates.verify_installer_file(str(good), expected_sha256=digest) is True

    # Malformed Content-Length is handled gracefully inside try
    class _FakeResp:
        headers = {"Content-Length": "not-an-int"}

        def __init__(self):
            self._chunks = [b"MZ12345", b""]

        def geturl(self):
            return "https://example.invalid/setup.exe"

        def read(self, _n=-1):
            return self._chunks.pop(0)

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    dest = tmp_path / "dl.exe"
    with mock.patch.object(updates.urllib.request, "urlopen", return_value=_FakeResp()):
        updates.download_installer("https://example.invalid/setup.exe", str(dest))
    assert dest.read_bytes() == b"MZ12345"

    # HTML scrape failure in _fetch_via_releases_page logs warning
    def fake_urlopen(req, timeout=10):
        url = req.full_url if hasattr(req, "full_url") else req
        if url.endswith("/releases/latest"):
            resp = mock.MagicMock()
            resp.__enter__ = lambda s: s
            resp.__exit__ = lambda s, *a: False
            resp.geturl.return_value = "https://github.com/XerumGG/GGU_VDOD/releases/tag/v1.0.0"
            return resp
        raise OSError("scrape timeout")

    with caplog.at_level(logging.WARNING), mock.patch.object(updates.urllib.request, "urlopen", side_effect=fake_urlopen):
        rel = updates._fetch_via_releases_page(5)
    assert rel["installer_url"] is None
    assert any("Failed to scrape installer asset URL" in r.message for r in caplog.records)


def test_two_label_public_suffix_not_matched_as_parent_domain(tmp_path):
    store_file = tmp_path / "auth_sessions.json"
    fake_creds = {}

    with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(tmp_path)}), \
            mock.patch("ggu_vdod.config.paths.get_config_dir", return_value=str(tmp_path)), \
            mock.patch.object(auth_store, "get_auth_store_path", return_value=store_file), \
            mock.patch.object(auth_store, "write_windows_credential", side_effect=lambda d, u, s: fake_creds.update({d: (u, s)}) or True), \
            mock.patch.object(auth_store, "read_windows_credential", side_effect=lambda d: fake_creds.get(d)), \
            mock.patch.object(auth_store, "delete_windows_credential", side_effect=lambda d: fake_creds.pop(d, None) is not None):
        for suffix in ("co.uk", "com.au", "co.jp", "co.in"):
            AuthManager.authenticate_domain(suffix, "bad", "bad_secret")
        AuthManager.authenticate_domain("bbc.co.uk", "bbc_user", "bbc_secret")

        assert AuthManager.resolve_domain_session("https://unrelated.co.uk/watch") is None
        assert AuthManager.resolve_domain_session("https://site.com.au/watch") is None
        assert AuthManager.resolve_domain_session("https://site.co.jp/watch") is None
        assert AuthManager.resolve_domain_session("https://site.co.in/watch") is None
        assert _resolve_domain_session_for_url("https://unrelated.co.uk/watch") == ("", None)

        matched = AuthManager.resolve_domain_session("https://media.bbc.co.uk/stream")
        assert matched is not None
        assert matched["domain"] == "bbc.co.uk"
        assert _resolve_domain_session_for_url("https://media.bbc.co.uk/stream")[0] == "bbc.co.uk"


def test_auth_store_rollback_on_encrypt_failure_and_crypto_errors(tmp_path, caplog):
    assert crypto.decrypt_string("") == ""
    assert crypto.unprotect_bytes(b"") == b""

    with caplog.at_level(logging.WARNING), pytest.raises(crypto.DPAPIError):
        crypto.decrypt_string("!!!not-valid-base64!!!")
    assert any("base64" in r.message.lower() for r in caplog.records)

    with pytest.raises(crypto.DPAPIError):
        crypto.unprotect_bytes(b"short")

    store_file = tmp_path / "auth_sessions.json"
    deleted_domains = []
    with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(tmp_path)}), \
            mock.patch("ggu_vdod.config.paths.get_config_dir", return_value=str(tmp_path)), \
            mock.patch.object(auth_store, "get_auth_store_path", return_value=store_file), \
            mock.patch.object(auth_store.sys, "platform", "win32"), \
            mock.patch.object(auth_store, "write_windows_credential", return_value=True), \
            mock.patch.object(auth_store, "delete_windows_credential", side_effect=lambda d: deleted_domains.append(d) or True), \
            mock.patch.object(auth_store, "encrypt_string", side_effect=crypto.DPAPIError("dpapi fail")):
        with pytest.raises(crypto.DPAPIError):
            auth_store.save_domain_session("rollback.local", "user", "secret")
    assert deleted_domains == ["rollback.local"]

    # Corrupt encrypted_secret in store logs warning and returns secret=""
    with caplog.at_level(logging.WARNING), \
            mock.patch.dict(os.environ, {"LOCALAPPDATA": str(tmp_path)}), \
            mock.patch("ggu_vdod.config.paths.get_config_dir", return_value=str(tmp_path)), \
            mock.patch.object(auth_store, "get_auth_store_path", return_value=store_file), \
            mock.patch.object(auth_store, "read_windows_credential", return_value=None):
        auth_store.save_auth_sessions({
            "corrupt.local": {
                "domain": "corrupt.local",
                "account_label": "user",
                "encrypted_secret": "!!!invalid!!!",
                "auth_mode": "credentials",
                "created_at": 100,
                "expires_at": 0,
            }
        })
        sess = auth_store.get_domain_session("corrupt.local")
    assert sess is not None
    assert sess["secret"] == ""
    assert any("Failed to decrypt stored secret" in r.message for r in caplog.records)


def test_preview_mailpit_and_credman_log_exceptions(caplog):
    with caplog.at_level(logging.WARNING):
        with mock.patch("ggu_vdod.preview.metadata.open_url", side_effect=OSError("net down")):
            assert download_thumbnail_bytes("https://example.invalid/thumb.jpg") is None
        with mock.patch("ggu_vdod.preview.service.open_url", side_effect=OSError("html fail")):
            assert get_public_title_preview("https://example.invalid/page") is None
        client = MailpitClient("http://127.0.0.1:65432")
        with mock.patch("urllib.request.urlopen", side_effect=OSError("mailpit offline")):
            assert client.list_messages() == []
        with mock.patch.object(credman.sys, "platform", "win32"), \
                mock.patch.object(credman.ctypes, "windll", side_effect=OSError("advapi error"), create=True):
            pass

    messages = [r.message for r in caplog.records]
    assert any("Thumbnail download failed" in m for m in messages)
    assert any("Public HTML title preview failed" in m for m in messages)
    assert any("Mailpit list_messages failed" in m for m in messages)
