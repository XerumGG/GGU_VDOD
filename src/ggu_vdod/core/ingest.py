"""Multi-format URL & browser bookmark ingestion helpers (Qt-free)."""

from __future__ import annotations

import csv
from html.parser import HTMLParser
import io
import json
from pathlib import Path
import re

from .url_utils import clean_url, normalize_and_dedupe_urls

_INLINE_URL_RE = re.compile(r"https?://[^\s<>\"',;]+", re.IGNORECASE)
_TEXT_URL_RE = re.compile(r"(?:https?://|(?<![A-Za-z0-9.-])www\.)[^\s<>\"',;]+", re.IGNORECASE)


class _BookmarkHTMLParser(HTMLParser):
    """Extract HTTP(S) ``<a href="...">`` targets from browser bookmark exports."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.urls: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "a":
            return
        for key, value in attrs:
            if key and key.lower() == "href" and value:
                cleaned = clean_url(value)
                if cleaned:
                    self.urls.append(cleaned)


def _extract_from_html(content: str) -> list[str]:
    parser = _BookmarkHTMLParser()
    parser.feed(content)
    parser.close()
    return parser.urls


def _extract_from_url_shortcut(content: str) -> list[str]:
    urls: list[str] = []
    for raw_line in content.splitlines():
        line = raw_line.lstrip("\ufeff").strip()
        if line.lower().startswith("url="):
            candidate = clean_url(line.split("=", 1)[1])
            if candidate:
                urls.append(candidate)
    return urls


def _extract_from_csv(content: str) -> list[str]:
    urls: list[str] = []
    reader = csv.reader(io.StringIO(content))
    for row in reader:
        for cell in row:
            cell_str = str(cell or "").strip()
            if not cell_str:
                continue
            matches = _INLINE_URL_RE.findall(cell_str)
            if matches:
                for match in matches:
                    cleaned = clean_url(match)
                    if cleaned:
                        urls.append(cleaned)
            else:
                cleaned = clean_url(cell_str)
                if cleaned:
                    urls.append(cleaned)
    return urls


def _extract_from_json(content: str) -> list[str]:
    try:
        payload = json.loads(content)
    except Exception:
        return _INLINE_URL_RE.findall(content)

    collected: list[str] = []

    def _walk(node) -> None:
        if isinstance(node, str):
            for match in _INLINE_URL_RE.findall(node):
                collected.append(match)
        elif isinstance(node, dict):
            for val in node.values():
                _walk(val)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(payload)
    return collected


def _extract_from_line_list(content: str) -> list[str]:
    urls: list[str] = []
    for raw_line in content.splitlines():
        line = raw_line.lstrip("\ufeff").strip()
        if not line or line.startswith("#"):
            continue
        matches = _INLINE_URL_RE.findall(line)
        if matches:
            for match in matches:
                cleaned = clean_url(match)
                if cleaned:
                    urls.append(cleaned)
        else:
            cleaned = clean_url(line)
            if cleaned:
                urls.append(cleaned)
    return urls


def extract_urls_from_text(raw_text: str) -> list[str]:
    """Extract, clean, and deduplicate HTTP(S) URLs from arbitrary pasted text."""
    text = str(raw_text or "")
    matches = _TEXT_URL_RE.findall(text)
    if matches:
        return normalize_and_dedupe_urls("\n".join(matches)).urls
    return normalize_and_dedupe_urls(text).urls


def extract_urls_from_file(path: Path | str) -> list[str]:
    """Extract, clean, and deduplicate URLs from ``.txt``, ``.m3u(8)``, ``.csv``, ``.url``, ``.html``, or ``.json``."""
    target = Path(path)
    content = target.read_text(encoding="utf-8", errors="ignore")
    suffix = target.suffix.lower()

    if suffix in (".html", ".htm"):
        raw_urls = _extract_from_html(content)
    elif suffix == ".url":
        raw_urls = _extract_from_url_shortcut(content)
    elif suffix == ".csv":
        raw_urls = _extract_from_csv(content)
    elif suffix == ".json":
        raw_urls = _extract_from_json(content)
    else:
        raw_urls = _extract_from_line_list(content)

    return normalize_and_dedupe_urls("\n".join(raw_urls)).urls
