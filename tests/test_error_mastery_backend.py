"""Comprehensive Phase E1 backend tests (errors, audio, cookies, crash, config/store)."""

import json
import logging
import os
from pathlib import Path
import shutil
import sys
import time
from types import SimpleNamespace
from unittest import mock

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))


def _isolate_config_dir(monkeypatch, tmp_path):
    from ggu_vdod.config import manager, paths, store

    cfg_dir = tmp_path / "GGU_VDOD"
    cfg_file = cfg_dir / "config.json"
    hist_file = cfg_dir / "history.json"
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(paths, "get_config_dir", lambda: str(cfg_dir))
    monkeypatch.setattr(paths, "CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(paths, "CONFIG_FILE", str(cfg_file))
    monkeypatch.setattr(store, "CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(store, "CONFIG_FILE", str(cfg_file))
    monkeypatch.setattr(store, "HISTORY_FILE", str(hist_file))
    monkeypatch.setattr(manager, "load_config", store.load_config)
    monkeypatch.setattr(manager, "save_config", store.save_config)
    return cfg_dir, cfg_file, hist_file


# ---------------------------------------------------------------------------
# 1. Error classifier, URL false positives, geo-block precedence, i18n, batch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("code", ["401", "403", "404", "407", "410", "429", "451", "500", "502", "503", "504"])
def test_url_status_codes_in_context_or_error_url_do_not_false_match(code):
    from ggu_vdod.services.errors import classify_error

    d1 = classify_error(RuntimeError("unexpected failure"), context=f"https://example.com/{code}/video?item={code}")
    assert d1.code == "ERR_UNHANDLED_EXCEPTION"

    d2 = classify_error(f"Operation aborted at https://cdn.example.com/v/{code}?retry={code}")
    assert d2.code == "ERR_UNHANDLED_EXCEPTION"


def test_youtube_context_still_distinguishes_youtube_403():
    from ggu_vdod.services.errors import classify_error

    details = classify_error("HTTP Error 403: Forbidden", context="https://www.youtube.com/watch?v=404")
    assert details.code == "ERR_YOUTUBE_403"


def test_geoblock_phrases_win_over_video_unavailable_404():
    from ggu_vdod.services.errors import classify_error
    from ggu_vdod.services.network import _GEO_BLOCK_PHRASES, explain_download_error

    for phrase in _GEO_BLOCK_PHRASES:
        msg = f"ERROR: [youtube] Video unavailable. This video is {phrase}"
        assert classify_error(msg).code == "ERR_GEOBLOCKED"
        assert "region-restricted" in explain_download_error(msg).lower()


def test_new_e1_error_categories_and_precedence():
    from ggu_vdod.services.errors import classify_error

    # File lock MUST win over PermissionError -> ERR_PERMISSION_DENIED
    lock_err = PermissionError("[WinError 32] The process cannot access the file because it is being used by another process")
    assert classify_error(lock_err).code == "ERR_FILE_LOCKED"
    assert classify_error(lock_err).action_type == "retry"

    # SSL wrapped inside URLError MUST win over ERR_NET_DISCONNECTED
    ssl_err = "URLError: <urlopen error [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed (_ssl.c:1000)>"
    assert classify_error(ssl_err).code == "ERR_SSL_ERROR"
    assert classify_error("SSLCertVerificationError: self-signed certificate").code == "ERR_SSL_ERROR"

    # HTTP 401 / 410 / 5xx
    assert classify_error("HTTP Error 401: Unauthorized").code == "ERR_UNAUTHORIZED"
    assert classify_error("HTTP Error 401: Unauthorized").action_type == "auth_setup"
    assert classify_error("HTTP Error 410: Gone - Video unavailable").code == "ERR_VIDEO_GONE_410"
    for status in ("500 Internal Server Error", "502 Bad Gateway", "503 Service Unavailable", "504 Gateway Timeout"):
        d = classify_error(f"HTTP Error {status}")
        assert d.code == "ERR_SERVER_5XX"
        assert d.action_type == "retry"

    # Fragment 503 stays ERR_FRAGMENT_FAILED
    assert classify_error("ERROR: Fragment download failed (HTTP Error 503: Service Unavailable)").code == "ERR_FRAGMENT_FAILED"

    # Unsupported URL vs Extractor/JSON/IncompleteRead
    assert classify_error("UnsupportedError: Unsupported URL: https://foo.invalid/abc").code == "ERR_UNSUPPORTED_URL"
    assert classify_error("ExtractorError: Unable to extract initial data").code == "ERR_EXTRACTOR_FAILED"
    assert classify_error("json.decoder.JSONDecodeError: Expecting value: line 1 column 1").code == "ERR_EXTRACTOR_FAILED"
    assert classify_error("http.client.IncompleteRead: IncompleteRead(0 bytes read)").code == "ERR_EXTRACTOR_FAILED"

    # Specific extractor errors still win over generic ExtractorError
    assert classify_error("ExtractorError: Sign in to confirm your age. This video is age-restricted").code == "ERR_AGE_RESTRICTED"

    # DRM & live offline
    assert classify_error("ERROR: This video is DRM protected via Widevine").code == "ERR_DRM_PROTECTED"
    assert classify_error("ERROR: This live event will begin in 45 minutes").code == "ERR_LIVE_OFFLINE"
    assert classify_error("ERROR: Live stream is offline").code == "ERR_LIVE_OFFLINE"

    # FFmpeg codec/mux/format errors
    for ff_err in (
        "Unknown encoder 'libx265_bad'",
        "Could not write header for output file #0",
        "moov atom not found",
        "Unsupported audio output format: xyz",
    ):
        assert classify_error(ff_err).code == "ERR_POSTPROCESS_FAILED"


def test_errors_optional_i18n_lookup_and_fallback(monkeypatch):
    from ggu_vdod.services import errors, i18n as i18n_mod

    # Default English works without errors.* keys in en.json
    plain = errors.classify_error("No space left on device")
    assert plain.title == "Disk Space Full"

    # When i18n provides errors.<code>.* keys, classify_error uses them
    fake_translations = {
        "errors.ERR_DISK_FULL.title": "Disco Lleno",
        "errors.ERR_DISK_FULL.simple_message": "No hay espacio libre.",
        "errors.ERR_DISK_FULL.recommendation": "Libera espacio.",
    }
    monkeypatch.setattr(
        i18n_mod.i18n,
        "translate",
        lambda key, default=None, **kw: fake_translations.get(key, default if default is not None else key),
    )
    localized = errors.classify_error("No space left on device")
    assert localized.title == "Disco Lleno"
    assert localized.simple_message == "No hay espacio libre."
    assert localized.recommendation == "Libera espacio."

    # If i18n raises, safely fall back to English defaults
    monkeypatch.setattr(i18n_mod.i18n, "translate", mock.Mock(side_effect=RuntimeError("i18n broken")))
    fallback = errors.classify_error("No space left on device")
    assert fallback.title == "Disk Space Full"


def test_batch_recovery_report_and_text_formatting():
    from ggu_vdod.services.errors import build_batch_recovery_report, format_batch_recovery_text

    empty_report = build_batch_recovery_report([])
    assert empty_report == {
        "total_failed": 0,
        "by_code": {},
        "items": [],
        "summary": "No failed items.",
    }

    job_obj = SimpleNamespace(
        url="https://user:secret@example.com/v?token=tok_123",
        error="HTTP Error 401: Unauthorized",
    )
    preclassified_dict = {
        "url": "https://example.org/geo",
        "code": "ERR_GEOBLOCKED",
        "title": "Country / Regional Block",
        "message": "Blocked in region.",
        "recommendation": "Use proxy.",
        "action_type": None,
        "raw_log": "Authorization: Bearer super_secret_token_999",
    }
    failures = [
        ("https://www.youtube.com/watch?v=1", "HTTP Error 429: Too Many Requests"),
        ("https://www.youtube.com/watch?v=2", "HTTP Error 429: Too Many Requests"),
        job_obj,
        preclassified_dict,
    ]
    report = build_batch_recovery_report(failures)
    assert report["total_failed"] == 4
    assert report["by_code"] == {"ERR_RATE_LIMITED_429": 2, "ERR_UNAUTHORIZED": 1, "ERR_GEOBLOCKED": 1}
    assert "4 item(s) failed" in report["summary"]
    assert len(report["items"]) == 4

    for item in report["items"]:
        assert set(item.keys()) == {"url", "code", "title", "message", "recommendation", "action_type", "raw_log"}
        assert "super_secret_token_999" not in item["raw_log"]
        assert "secret" not in item["raw_log"]

    formatted = format_batch_recovery_text(report)
    assert "Batch Recovery Report" in formatted
    assert "ERR_RATE_LIMITED_429" in formatted
    assert "ERR_UNAUTHORIZED" in formatted
    assert "secret" not in formatted
    assert "tok_123" not in formatted
    assert "[REDACTED]@" in formatted


# ---------------------------------------------------------------------------
# 2. Audio alerts setting, pattern coverage, lock serialization, logging
# ---------------------------------------------------------------------------


def test_audio_patterns_cover_all_error_codes_and_are_distinct():
    from ggu_vdod.services.audio import _ERROR_SOUND_PATTERNS

    expected_codes = {
        "ERR_DISK_FULL", "ERR_NET_DISCONNECTED", "ERR_SSL_ERROR", "ERR_CLOUDFLARE_403",
        "ERR_GITHUB_RATE_LIMIT", "ERR_RATE_LIMITED_429", "ERR_AGE_RESTRICTED",
        "ERR_PRIVATE_VIDEO", "ERR_BOT_CHECK", "ERR_YOUTUBE_403", "ERR_HTTP_FORBIDDEN",
        "ERR_UNAUTHORIZED", "ERR_VIDEO_DELETED_404", "ERR_VIDEO_GONE_410",
        "ERR_GEOBLOCKED", "ERR_DRM_PROTECTED", "ERR_LIVE_OFFLINE",
        "ERR_FFMPEG_MISSING", "ERR_FORMAT_UNAVAILABLE", "ERR_FILE_LOCKED",
        "ERR_PERMISSION_DENIED", "ERR_DPAPI_COOKIE_LOCK", "ERR_PROXY_FAILED",
        "ERR_POSTPROCESS_FAILED", "ERR_CORRUPT_STREAM", "ERR_FRAGMENT_FAILED",
        "ERR_SERVER_5XX", "ERR_UNSUPPORTED_URL", "ERR_EXTRACTOR_FAILED",
        "ERR_UNHANDLED_EXCEPTION",
    }
    assert expected_codes.issubset(set(_ERROR_SOUND_PATTERNS.keys()))
    patterns = [_ERROR_SOUND_PATTERNS[c] for c in expected_codes]
    assert len(patterns) == len(set(patterns))
    for pat in patterns:
        for freq, dur in pat:
            assert 37 <= freq <= 32767
            assert dur > 0


def test_audio_honors_enabled_flag_and_settings_and_logs_failures(monkeypatch, tmp_path, caplog):
    from ggu_vdod.config import manager
    from ggu_vdod.services import audio

    _isolate_config_dir(monkeypatch, tmp_path)
    mgr = manager.SettingsManager()
    assert mgr.get("audio_alerts") is True
    monkeypatch.setattr(manager, "settings_manager", mgr)

    played = []
    monkeypatch.setattr(audio, "HAS_WINSOUND", True)
    fake_winsound = SimpleNamespace(
        Beep=lambda f, d: played.append((f, d)),
        MessageBeep=lambda t: played.append(("msg", t)),
        MB_ICONEXCLAMATION=0x30,
        MB_ICONASTERISK=0x40,
    )
    monkeypatch.setattr(audio, "winsound", fake_winsound, raising=False)

    # Run _play_pattern_async synchronously in test
    class SyncThread:
        def __init__(self, target, daemon=True):
            self._target = target

        def start(self):
            self._target()

    monkeypatch.setattr(audio.threading, "Thread", SyncThread)

    # Explicit enabled=False suppresses sound even if setting is True
    audio.play_error_sound("ERR_POSTPROCESS_FAILED", enabled=False)
    audio.play_success_sound(enabled=False)
    assert played == []

    # Setting audio_alerts=False suppresses sound when enabled is None
    mgr.set("audio_alerts", False)
    audio.play_error_sound("ERR_YOUTUBE_403")
    audio.play_success_sound()
    assert played == []

    # Setting audio_alerts=True plays distinct pattern
    mgr.set("audio_alerts", True)
    audio.play_error_sound("ERR_YOUTUBE_403")
    audio.play_success_sound()
    assert len(played) >= 2

    # Beep failure logs warning and falls back to MessageBeep
    def failing_beep(_f, _d):
        raise RuntimeError("beep driver error")

    fake_winsound.Beep = failing_beep
    with caplog.at_level(logging.WARNING, logger=audio.__name__):
        audio.play_error_sound("ERR_BOT_CHECK", enabled=True)
    assert any("winsound.Beep failed" in r.message for r in caplog.records)
    assert ("msg", 0x30) in played


# ---------------------------------------------------------------------------
# 3. Config & history corrupt backup & write error logging
# ---------------------------------------------------------------------------


def test_corrupt_config_and_history_are_backed_up_not_wiped(monkeypatch, tmp_path, caplog):
    from ggu_vdod.config import manager, store

    cfg_dir, cfg_file, hist_file = _isolate_config_dir(monkeypatch, tmp_path)
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text("{corrupt config json", encoding="utf-8")
    hist_file.write_text("[corrupt history", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger=store.__name__):
        loaded_cfg = store.load_config()
        loaded_hist = store.load_history()

    assert loaded_cfg == {}
    assert loaded_hist == []
    assert any("Corrupt config file" in r.message for r in caplog.records)
    assert any("Corrupt history file" in r.message for r in caplog.records)

    cfg_baks = list(cfg_dir.glob("config.json.corrupt.*.bak"))
    hist_baks = list(cfg_dir.glob("history.json.corrupt.*.bak"))
    assert len(cfg_baks) == 1
    assert cfg_baks[0].read_text(encoding="utf-8") == "{corrupt config json"
    assert len(hist_baks) == 1
    assert hist_baks[0].read_text(encoding="utf-8") == "[corrupt history"

    # SettingsManager coerces audio_alerts bool cleanly
    cfg_file.write_text(json.dumps({"audio_alerts": "false"}), encoding="utf-8")
    mgr = manager.SettingsManager()
    assert mgr.get("audio_alerts") is False


def test_save_config_and_save_history_log_write_failures(monkeypatch, tmp_path, caplog):
    from ggu_vdod.config import store

    _isolate_config_dir(monkeypatch, tmp_path)
    monkeypatch.setattr(store, "_atomic_write_json", mock.Mock(side_effect=OSError("disk read-only")))

    with caplog.at_level(logging.WARNING, logger=store.__name__):
        store.save_config({"a": 1})
        store.save_history([{"url": "https://example.com"}])

    messages = [r.message for r in caplog.records]
    assert any("Failed to save config file" in m for m in messages)
    assert any("Failed to save history file" in m for m in messages)


# ---------------------------------------------------------------------------
# 4. Cookies Netscape 7-column validation, expiry counts & purge logging
# ---------------------------------------------------------------------------


def test_cookies_7_column_validation_and_expired_counts(tmp_path):
    from ggu_vdod.services.cookies import inspect_netscape_cookie_file

    future_ts = int(time.time()) + 3600
    past_ts = 1_000_000  # 1970-01-12
    cookie_file = tmp_path / "cookies.txt"
    cookie_file.write_text(
        "# Netscape HTTP Cookie File\n"
        f".youtube.com\tTRUE\t/\tTRUE\t{future_ts}\tSID\tsecret1\n"
        f".example.com\tFALSE\t/app\tFALSE\t0\tSESSION\tsecret2\n"
        f".expired.org\tTRUE\t/\tFALSE\t{past_ts}\tOLD\tsecret3\n",
        encoding="utf-8",
    )
    summary = inspect_netscape_cookie_file(cookie_file)
    assert summary["cookie_count"] == 3
    assert summary["valid_count"] == 2
    assert summary["expired_count"] == 1
    assert summary["invalid_count"] == 0
    assert summary["domains"] == ("example.com", "expired.org", "youtube.com")
    assert "secret1" not in repr(summary)

    # Invalid column values (bad flag, bad path, bad secure, non-int expiry, empty name)
    bad_rows = [
        f".a.com\tMAYBE\t/\tTRUE\t{future_ts}\tSID\tval",
        f".a.com\tTRUE\trelative\tTRUE\t{future_ts}\tSID\tval",
        f".a.com\tTRUE\t/\tYES\t{future_ts}\tSID\tval",
        ".a.com\tTRUE\t/\tTRUE\tnotanint\tSID\tval",
        ".a.com\tTRUE\t/\tTRUE\t-5\tSID\tval",
        f".a.com\tTRUE\t/\tTRUE\t{future_ts}\t\tval",
    ]
    for idx, row in enumerate(bad_rows):
        bad_file = tmp_path / f"bad_{idx}.txt"
        bad_file.write_text(row + "\n", encoding="utf-8")
        with pytest.raises(ValueError):
            inspect_netscape_cookie_file(bad_file)


def test_purge_temp_cookies_handles_and_logs_rmtree_failure(monkeypatch, tmp_path, caplog):
    from ggu_vdod.config import paths
    from ggu_vdod.services import cookies

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(paths, "get_config_dir", lambda: str(tmp_path))

    tmp_dir = cookies.get_temp_cookies_dir()
    (tmp_dir / "file1.sqlite").write_text("x", encoding="utf-8")
    locked_dir = tmp_dir / "locked_dir"
    locked_dir.mkdir()
    (locked_dir / "inner.db").write_text("y", encoding="utf-8")

    orig_rmtree = shutil.rmtree

    def flaky_rmtree(target, *args, **kwargs):
        if Path(target) == locked_dir:
            raise PermissionError("locked by browser")
        return orig_rmtree(target, *args, **kwargs)

    monkeypatch.setattr(cookies.shutil, "rmtree", flaky_rmtree)
    with caplog.at_level(logging.WARNING, logger=cookies.__name__):
        purged = cookies.purge_all_temporary_cookie_files()

    # Only file1.sqlite succeeded; locked_dir failed so count must NOT increment for it
    assert purged == 1
    assert locked_dir.exists()
    assert any("Failed to remove temporary cookie entry" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# 5. Crash report microsecond uniqueness & sanitize_dict
# ---------------------------------------------------------------------------


def test_crash_report_unique_filenames_and_sanitized_settings(monkeypatch, tmp_path):
    from ggu_vdod.config import manager, paths
    from ggu_vdod.services import crash

    _isolate_config_dir(monkeypatch, tmp_path)
    monkeypatch.setattr(paths, "get_config_dir", lambda: str(tmp_path))
    mgr = manager.SettingsManager()
    mgr.update({
        "proxy": "http://alice:hunter2@proxy.local:8080",
        "cookies_file": r"C:\Users\alice\cookies.txt",
        "theme_name": "Dark",
    })
    monkeypatch.setattr(manager, "settings_manager", mgr)

    paths_written = []
    for i in range(3):
        try:
            raise RuntimeError(f"boom {i}")
        except RuntimeError:
            p = crash.write_crash_report(*sys.exc_info())
            paths_written.append(p)

    assert len(set(paths_written)) == 3
    for p in paths_written:
        name = Path(p).name
        assert name.startswith("crash_") and name.endswith(".txt")
        content = Path(p).read_text(encoding="utf-8")
        assert "hunter2" not in content
        assert "alice" not in content
        assert r"C:\Users\alice\cookies.txt" not in content
        assert "http://[REDACTED]@proxy.local:8080" in content
        assert "***REDACTED***" in content
        assert "Dark" in content
