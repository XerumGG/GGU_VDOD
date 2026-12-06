"""Offline unit tests for multi-format URL & browser bookmark ingestion."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from ggu_vdod.core.ingest import extract_urls_from_file, extract_urls_from_text  # noqa: E402


def test_extract_urls_from_txt_and_m3u_playlists(tmp_path):
    txt_file = tmp_path / "links.txt"
    txt_file.write_text(
        "# Saved links\n"
        "https://m.youtube.com/watch?v=alpha&si=111\n"
        "Watch this: https://www.youtube.com/watch?v=alpha&utm_source=txt\n"
        "https://vimeo.com/222333?fbclid=track\n",
        encoding="utf-8",
    )
    assert extract_urls_from_file(txt_file) == [
        "https://www.youtube.com/watch?v=alpha",
        "https://vimeo.com/222333",
    ]

    m3u_file = tmp_path / "playlist.m3u"
    m3u_file.write_text(
        "#EXTM3U\n"
        "#EXTINF:120,Clip One\n"
        "https://cdn.example.com/clip1.mp4?utm_medium=m3u\n"
        "#EXTINF:240,Clip Two\n"
        "https://cdn.example.com/clip2.mp4\n",
        encoding="utf-8",
    )
    assert extract_urls_from_file(m3u_file) == [
        "https://cdn.example.com/clip1.mp4",
        "https://cdn.example.com/clip2.mp4",
    ]

    m3u8_file = tmp_path / "streams.m3u8"
    m3u8_file.write_text(
        "#EXTM3U\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=800000\n"
        "https://stream.example.com/master/720p.m3u8?ref=hls\n",
        encoding="utf-8",
    )
    assert extract_urls_from_file(m3u8_file) == ["https://stream.example.com/master/720p.m3u8"]


def test_extract_urls_from_csv_and_url_shortcut(tmp_path):
    csv_file = tmp_path / "batch.csv"
    csv_file.write_text(
        "title,url,notes\n"
        "Video A,https://youtu.be/aaa?si=abc,first\n"
        "Video B,\"See https://mobile.twitter.com/u/status/55?s=20\",dup-free\n"
        "Video A dup,https://youtu.be/aaa?feature=share,dup\n",
        encoding="utf-8",
    )
    assert extract_urls_from_file(csv_file) == [
        "https://youtu.be/aaa",
        "https://x.com/u/status/55",
    ]

    shortcut = tmp_path / "watch.url"
    shortcut.write_text(
        "\ufeff[InternetShortcut]\n"
        "URL=https://m.youtube.com/watch?v=shortcut1&pp=test\n"
        "IconIndex=0\n",
        encoding="utf-8",
    )
    assert extract_urls_from_file(shortcut) == ["https://www.youtube.com/watch?v=shortcut1"]


def test_extract_urls_from_html_bookmarks_and_json(tmp_path):
    html_file = tmp_path / "bookmarks.html"
    html_file.write_text(
        "<!DOCTYPE NETSCAPE-Bookmark-file-1>\n"
        "<DL><p>\n"
        '  <DT><A HREF="https://m.youtube.com/watch?v=bm1&amp;si=track">BM 1</A>\n'
        '  <DT><A HREF="https://www.youtube.com/watch?v=bm1&amp;utm_source=chrome">BM 1 dup</A>\n'
        '  <DT><A HREF="javascript:void(0)">Ignore JS</A>\n'
        '  <DT><A HREF="place:sort=8">Ignore Place</A>\n'
        '  <DT><A HREF="https://vimeo.com/777888?gclid=g1">BM 2</A>\n'
        "</DL><p>\n",
        encoding="utf-8",
    )
    assert extract_urls_from_file(html_file) == [
        "https://www.youtube.com/watch?v=bm1",
        "https://vimeo.com/777888",
    ]

    htm_file = tmp_path / "bookmarks.htm"
    htm_file.write_text('<a href="https://example.org/watch?id=9&ref=bm">Link</a>', encoding="utf-8")
    assert extract_urls_from_file(htm_file) == ["https://example.org/watch?id=9"]

    json_file = tmp_path / "export.json"
    json_file.write_text(
        json.dumps({
            "items": [
                {"url": "https://www.youtube.com/watch?v=j1&si=track"},
                {"nested": ["Check https://x.com/post/1?s=20", "https://www.youtube.com/watch?v=j1"]},
            ]
        }),
        encoding="utf-8",
    )
    assert extract_urls_from_file(json_file) == [
        "https://www.youtube.com/watch?v=j1",
        "https://x.com/post/1",
    ]

    broken_json = tmp_path / "broken.json"
    broken_json.write_text("{bad json https://example.com/fallback?utm_source=1", encoding="utf-8")
    assert extract_urls_from_file(broken_json) == ["https://example.com/fallback"]


def test_extract_urls_from_mixed_text_and_bad_empty_inputs(tmp_path):
    mixed = (
        "Hey check (https://m.youtube.com/watch?v=mix1&si=foo). "
        "Also https://www.youtube.com/watch?v=mix1&utm_medium=bar and "
        "www.vimeo.com/555111; thanks!"
    )
    assert extract_urls_from_text(mixed) == [
        "https://www.youtube.com/watch?v=mix1",
        "https://www.vimeo.com/555111",
    ]

    assert extract_urls_from_text("") == []
    assert extract_urls_from_text("   \n# just comments\nnot-a-url\njavascript:alert(1)") == []
    assert extract_urls_from_text("www.youtube.com/watch?v=bare99&si=1") == [
        "https://www.youtube.com/watch?v=bare99"
    ]

    empty_file = tmp_path / "empty.txt"
    empty_file.write_text("# comment only\n   \n", encoding="utf-8")
    assert extract_urls_from_file(empty_file) == []

    missing = tmp_path / "does_not_exist.html"
    with pytest.raises(FileNotFoundError):
        extract_urls_from_file(missing)
