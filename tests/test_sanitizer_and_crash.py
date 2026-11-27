"""Tests for URL/key sanitization and crash report sanitization/isolation."""

import json
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from ggu_vdod.auth.sanitizer import sanitize_dict, sanitize_log_text
from ggu_vdod.config import paths as config_paths
from ggu_vdod.services import crash


def test_url_credentials_redacted():
    raw = "Proxy connect failed for https://alice:s3cr3tPass@proxy.example.com:8080/watch?v=1"
    sanitized = sanitize_log_text(raw)
    assert "alice" not in sanitized
    assert "s3cr3tPass" not in sanitized
    assert "https://[REDACTED]@proxy.example.com:8080/watch?v=1" in sanitized

    socks = "Using socks5://user1:p%40ss@127.0.0.1:1080"
    assert "socks5://[REDACTED]@127.0.0.1:1080" in sanitize_log_text(socks)


def test_url_non_credential_at_signs_preserved():
    handle_url = "Fetching https://example.com/@creator/videos"
    assert sanitize_log_text(handle_url) == handle_url

    query_email = "Lookup https://example.com?email=user@domain.com"
    assert sanitize_log_text(query_email) == query_email


def test_sensitive_json_and_dict_keys_redacted():
    payload = {
        "proxy": "http://proxy_user:proxy_pass@10.0.0.2:3128",
        "cookies_file": r"C:\Users\alice\secret_cookies.txt",
        "encrypted_secret": "QUJDREVGR0hJSktMTU5PUA==",
        "refresh_token": "rt_very_secret_token_999",
        "theme_name": "Dark",
    }
    sanitized_json = sanitize_log_text(json.dumps(payload))
    assert "proxy_user" not in sanitized_json
    assert "proxy_pass" not in sanitized_json
    assert "http://[REDACTED]@10.0.0.2:3128" in sanitized_json
    assert "secret_cookies.txt" not in sanitized_json
    assert "QUJDREVGR0hJSktMTU5PUA==" not in sanitized_json
    assert "rt_very_secret_token_999" not in sanitized_json
    assert "Dark" in sanitized_json

    # Scheme-less proxy credentials and Python dict repr (single quotes)
    repr_str = repr({"proxy": "u1:p1@proxy.local:8080", "refresh_token": "rt_abc"})
    sanitized_repr = sanitize_log_text(repr_str)
    assert "u1" not in sanitized_repr
    assert "p1" not in sanitized_repr
    assert "[REDACTED]@proxy.local:8080" in sanitized_repr
    assert "rt_abc" not in sanitized_repr

    cleaned_dict = sanitize_dict(payload)
    assert cleaned_dict["proxy"] == "http://[REDACTED]@10.0.0.2:3128"
    assert cleaned_dict["cookies_file"] == "***REDACTED***"
    assert cleaned_dict["encrypted_secret"] == "***REDACTED***"
    assert cleaned_dict["refresh_token"] == "***REDACTED***"


def test_write_crash_report_sanitizes_traceback_and_last_action(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(config_paths, "get_config_dir", lambda: str(tmp_path))

    try:
        raise RuntimeError(
            "Failed via http://bob:hunter2@proxy.internal:8080 "
            "with access_token=tok_leak_123 and refresh_token=rt_leak_456"
        )
    except RuntimeError:
        report_path = crash.write_crash_report(
            *sys.exc_info(),
            last_action="Downloading https://carol:pass99@media.local/stream.mp4",
        )

    assert report_path is not None
    report_file = Path(report_path)
    assert report_file.is_file()
    assert report_file.parent == tmp_path / "crashes"

    content = report_file.read_text(encoding="utf-8")
    assert "bob" not in content
    assert "hunter2" not in content
    assert "tok_leak_123" not in content
    assert "rt_leak_456" not in content
    assert "carol" not in content
    assert "pass99" not in content
    assert "http://[REDACTED]@proxy.internal:8080" in content
    assert "https://[REDACTED]@media.local/stream.mp4" in content
    assert "last_action:" in content


def test_crash_set_last_action_context(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(config_paths, "get_config_dir", lambda: str(tmp_path))

    crash.set_last_action("Converting clip")
    try:
        try:
            raise ValueError("boom")
        except ValueError:
            report_path = crash.write_crash_report(*sys.exc_info())
    finally:
        crash.set_last_action("")

    content = Path(report_path).read_text(encoding="utf-8")
    assert "last_action: Converting clip" in content
