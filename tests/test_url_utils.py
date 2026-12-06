"""Offline unit tests for pure-Python URL cleaning, normalization, and deduplication."""

from __future__ import annotations

from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from ggu_vdod.core.url_utils import (  # noqa: E402
    ESSENTIAL_QUERY_PARAMS,
    MOBILE_HOST_ALIASES,
    TRACKING_QUERY_PARAMS,
    clean_url,
    is_valid_media_url,
    normalize_and_dedupe_urls,
)


def test_clean_url_strips_all_tracking_params_and_utm_prefix():
    for param in sorted(TRACKING_QUERY_PARAMS):
        cleaned = clean_url(f"https://www.youtube.com/watch?v=dQw4w9WgXcQ&{param}=track123")
        assert cleaned == "https://www.youtube.com/watch?v=dQw4w9WgXcQ", f"Failed to strip {param}"

    utm_cleaned = clean_url(
        "https://example.com/video?id=42&utm_source=x&UTM_MEDIUM=social&utm_campaign=launch&utm_term=abc&utm_content=1"
    )
    assert utm_cleaned == "https://example.com/video?id=42"


def test_clean_url_preserves_essential_and_non_tracking_params():
    raw = (
        "https://www.youtube.com/watch"
        "?v=abc123&list=PL999&index=3&t=45s&start=10&end=90&id=item7&quality=best&si=stripme"
    )
    cleaned = clean_url(raw)
    assert cleaned == (
        "https://www.youtube.com/watch"
        "?v=abc123&list=PL999&index=3&t=45s&start=10&end=90&id=item7&quality=best"
    )
    assert ESSENTIAL_QUERY_PARAMS == frozenset({"v", "list", "index", "t", "start", "end", "id"})


def test_clean_url_normalizes_mobile_hosts_bare_hosts_and_wrappers():
    assert MOBILE_HOST_ALIASES == {
        "m.youtube.com": "www.youtube.com",
        "mobile.twitter.com": "x.com",
    }
    assert clean_url("https://m.youtube.com/watch?v=abc123&pp=ygU") == "https://www.youtube.com/watch?v=abc123"
    assert clean_url("https://mobile.twitter.com/user/status/99?s=20&t_src=share") == "https://x.com/user/status/99"
    assert clean_url("www.youtube.com/watch?v=bare1&fbclid=xyz") == "https://www.youtube.com/watch?v=bare1"
    assert clean_url("<\"https://youtu.be/xyz?si=abc\"),") == "https://youtu.be/xyz"
    assert clean_url("https://en.wikipedia.org/wiki/Test_(media)") == "https://en.wikipedia.org/wiki/Test_(media)"


def test_clean_url_rejects_invalid_and_non_http_inputs():
    for bad in ("", "   ", "not a url", "ftp://example.com/file.mp4", "javascript:alert(1)", "https://invalidhost"):
        assert clean_url(bad) == ""
        assert is_valid_media_url(bad) is False

    assert is_valid_media_url("https://localhost:8080/video?id=1&utm_source=local") is True


def test_normalize_and_dedupe_urls_preserves_order_counts_dupes_and_skips_invalid():
    raw_text = "\n".join([
        "# Comment header should be ignored",
        "",
        "https://m.youtube.com/watch?v=vid1&si=one",
        "https://www.youtube.com/watch?v=vid1&feature=share",
        "not a valid link",
        "https://x.com/user/status/123?s=20, https://mobile.twitter.com/user/status/123?ref_src=tw",
        "www.vimeo.com/987654?utm_source=feed",
        "https://www.vimeo.com/987654?utm_campaign=promo",
        "ftp://files.example.com/video.mp4",
    ])

    result = normalize_and_dedupe_urls(raw_text)
    assert result.urls == [
        "https://www.youtube.com/watch?v=vid1",
        "https://x.com/user/status/123",
        "https://www.vimeo.com/987654",
    ]
    assert result.removed_duplicates == 3
    assert result.invalid_lines == [
        "not a valid link",
        "ftp://files.example.com/video.mp4",
    ]
