"""Pure-Python URL cleaning, tracking-parameter stripping, and batch deduplication."""

from __future__ import annotations

from dataclasses import dataclass
import posixpath
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

MAX_MEDIA_URL_LENGTH: int = 2048

DIRECT_MEDIA_EXTENSIONS: frozenset[str] = frozenset({
    ".mp4",
    ".mkv",
    ".webm",
    ".m3u8",
    ".mpd",
    ".mp3",
    ".m4a",
    ".flac",
    ".wav",
    ".ogg",
    ".opus",
    ".aac",
    ".mov",
    ".avi",
    ".ts",
})

SUPPORTED_MEDIA_PLATFORM_HOSTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("YouTube", ("youtube.com", "youtu.be", "youtube-nocookie.com")),
    ("Vimeo", ("vimeo.com",)),
    ("Twitch", ("twitch.tv",)),
    ("TikTok", ("tiktok.com",)),
    ("Instagram", ("instagram.com", "instagr.am")),
    ("X / Twitter", ("x.com", "twitter.com", "fxtwitter.com", "vxtwitter.com")),
    ("Facebook", ("facebook.com", "fb.watch", "fb.com")),
    ("Reddit", ("reddit.com", "redd.it", "v.redd.it")),
    ("SoundCloud", ("soundcloud.com",)),
    ("Dailymotion", ("dailymotion.com", "dai.ly")),
    ("Bilibili", ("bilibili.com", "b23.tv")),
    ("Bandcamp", ("bandcamp.com",)),
    ("Rumble", ("rumble.com",)),
    ("Kick", ("kick.com",)),
    ("LinkedIn", ("linkedin.com",)),
    ("Pinterest", ("pinterest.com", "pin.it")),
    ("Threads", ("threads.net", "threads.com")),
    ("Streamable", ("streamable.com",)),
    ("Loom", ("loom.com",)),
    ("Odysee", ("odysee.com",)),
    ("BitChute", ("bitchute.com",)),
    ("Mixcloud", ("mixcloud.com",)),
    ("Audiomack", ("audiomack.com",)),
    ("Niconico", ("nicovideo.jp", "nico.ms")),
    ("VK", ("vk.com",)),
    ("OK.ru", ("ok.ru",)),
    ("TED", ("ted.com",)),
    ("Crunchyroll", ("crunchyroll.com",)),
)

TRACKING_QUERY_PARAMS: frozenset[str] = frozenset({
    "si",
    "pp",
    "feature",
    "fbclid",
    "gclid",
    "igshid",
    "ref",
    "ref_src",
    "s",
    "t_src",
})

ESSENTIAL_QUERY_PARAMS: frozenset[str] = frozenset({
    "v",
    "list",
    "index",
    "t",
    "start",
    "end",
    "id",
})

MOBILE_HOST_ALIASES: dict[str, str] = {
    "m.youtube.com": "www.youtube.com",
    "mobile.twitter.com": "x.com",
}

_BARE_HOST_RE = re.compile(r"^[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+(?::\d+)?(?:/.*)?$")


@dataclass(frozen=True)
class CleanResult:
    """Result returned by :func:`normalize_and_dedupe_urls`."""

    urls: list[str]
    removed_duplicates: int
    invalid_lines: list[str]


def _strip_wrapping_and_trailing(raw: str) -> str:
    text = str(raw or "").strip()
    while text and text[0] in "<\"'":
        text = text[1:].lstrip()
    while text and text[-1] in ">\"'":
        text = text[:-1].rstrip()

    # Strip trailing sentence punctuation cleanly while respecting balanced parens
    while text:
        last = text[-1]
        if last in ".,;":
            text = text[:-1].rstrip()
            continue
        if last == ")" and text.count(")") > text.count("("):
            text = text[:-1].rstrip()
            continue
        if last == ")" and text.endswith(")") and "(" not in text:
            text = text[:-1].rstrip()
            continue
        break
    return text


def _is_tracking_param(key: str) -> bool:
    lower = str(key or "").strip().lower()
    if lower in ESSENTIAL_QUERY_PARAMS:
        return False
    return lower in TRACKING_QUERY_PARAMS or lower.startswith("utm_")


def clean_url(raw: str) -> str:
    """Normalize *raw* URL, strip tracking params, and normalize mobile hosts.

    Returns ``""`` when *raw* does not represent an HTTP(S) URL.
    """
    text = _strip_wrapping_and_trailing(raw)
    if not text or any(ch.isspace() for ch in text):
        return ""

    if not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", text):
        if _BARE_HOST_RE.match(text):
            text = f"https://{text}"
        else:
            return ""

    try:
        parts = urlsplit(text)
    except ValueError:
        return ""

    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.netloc:
        return ""

    hostname = (parts.hostname or "").lower()
    if not hostname or ("." not in hostname and hostname != "localhost"):
        return ""

    mapped_host = MOBILE_HOST_ALIASES.get(hostname, hostname)
    if parts.port is not None:
        netloc = f"{mapped_host}:{parts.port}"
    else:
        netloc = mapped_host
    if parts.username is not None:
        auth = parts.username
        if parts.password is not None:
            auth = f"{auth}:{parts.password}"
        netloc = f"{auth}@{netloc}"

    path = parts.path
    if path == "/" and not parts.query and not parts.fragment:
        path = "/"
    elif path == "" and parts.query:
        path = ""

    kept_params = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not _is_tracking_param(k)
    ]
    clean_query = urlencode(kept_params, doseq=True)
    return urlunsplit((scheme, netloc, path, clean_query, parts.fragment))


def is_valid_media_url(raw: str) -> bool:
    """Return True when *raw* cleans to a valid HTTP(S) URL."""
    return bool(clean_url(raw))


def detect_platform_label(url: str) -> str:
    """Return a platform label (or ``'Direct Media'``) for supported media URLs, else ``''``."""
    if not isinstance(url, str):
        return ""
    candidate = url.strip()
    if not candidate or len(candidate) > MAX_MEDIA_URL_LENGTH or any(ch.isspace() for ch in candidate):
        return ""

    try:
        parts = urlsplit(candidate)
    except ValueError:
        return ""

    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.netloc:
        return ""

    hostname = (parts.hostname or "").lower().rstrip(".")
    if not hostname or ("." not in hostname and hostname != "localhost"):
        return ""

    for label, domains in SUPPORTED_MEDIA_PLATFORM_HOSTS:
        if any(hostname == domain or hostname.endswith(f".{domain}") for domain in domains):
            return label

    _, ext = posixpath.splitext((parts.path or "").lower())
    if ext in DIRECT_MEDIA_EXTENSIONS:
        return "Direct Media"

    return ""


def is_supported_media_url(text: str) -> bool:
    """Return True when *text* is an HTTP(S) URL for a known media host or direct media file."""
    return bool(detect_platform_label(text))


def normalize_and_dedupe_urls(raw_text: str) -> CleanResult:
    """Extract, clean, and order-preservingly deduplicate URLs from raw text."""
    text = str(raw_text or "")
    cleaned_urls: list[str] = []
    seen: set[str] = set()
    removed_duplicates = 0
    invalid_lines: list[str] = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue

        # Allow comma/whitespace-separated URL tokens within one pasted line
        tokens = [tok for tok in re.split(r"[\s,]+", line) if tok.strip()]
        if len(tokens) > 1 and any("://" in tok or tok.startswith("www.") for tok in tokens):
            for tok in tokens:
                cleaned = clean_url(tok)
                if not cleaned:
                    invalid_lines.append(tok)
                    continue
                if cleaned in seen:
                    removed_duplicates += 1
                else:
                    seen.add(cleaned)
                    cleaned_urls.append(cleaned)
            continue

        cleaned = clean_url(line)
        if not cleaned:
            invalid_lines.append(line)
            continue
        if cleaned in seen:
            removed_duplicates += 1
        else:
            seen.add(cleaned)
            cleaned_urls.append(cleaned)

    return CleanResult(
        urls=cleaned_urls,
        removed_duplicates=removed_duplicates,
        invalid_lines=invalid_lines,
    )
