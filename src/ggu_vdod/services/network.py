"""Connectivity checks and user-facing download error explanations."""

import re
import socket

from ..core.constants import CONNECTIVITY_ENDPOINTS


def is_internet_up(timeout=3):
    for host, port in CONNECTIVITY_ENDPOINTS:
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            continue
    return False


class ConnectionLostError(Exception):
    """Raised when the network drops during a download."""


CONNECTION_ERROR_HINTS = (
    "urlopen error", "timed out", "connection reset", "connection aborted",
    "connectionreseterror", "connectionabortederror", "connection refused",
    "network is unreachable", "networkunreachable", "temporary failure in name resolution",
    "failed to establish a new connection", "remote end closed connection",
    "getaddrinfo failed", "nameresolutionerror", "dnslookuperror", "socket.timeout",
    "10054", "10060", "10061",
)

RATE_LIMIT_HINTS = (
    "too many requests",
    "rate limit",
    "rate-limit",
    "ratelimit",
)

_HTTP_429_RE = re.compile(r"(?:^|\b(?:http|status|code|error)(?:\s+error)?\s*:?\s*)429\b")

_GEO_BLOCK_PHRASES = (
    "not made this video available in your country",
    "has not made this video available in your country",
    "not available in your country",
    "unavailable in your country",
    "blocked in your country",
    "not available in your region",
    "unavailable in your region",
    "blocked in your region",
    "not available from your location",
    "geo-restricted",
    "geo restricted",
    "georestricted",
    "geo-blocked",
    "geo blocked",
    "geoblocked",
    "geo restriction",
    "geographic restriction",
    "region-restricted",
    "region restricted",
    "region-locked",
    "region locked",
    "region-blocked",
    "region blocked",
    "country restriction",
)

_DRM_PHRASES = (
    "drm protected",
    "drm-protected",
    "protected by drm",
    "widevine",
    "playready",
    "fairplay",
    "encrypted media",
    "encrypted stream",
)

_AGE_RESTRICTED_PHRASES = (
    "agerestricted",
    "age-restricted",
    "age restricted",
    "confirm your age",
    "sign in to confirm your age",
    "adult content",
    "age-verification required",
)

_PRIVATE_CONTENT_PHRASES = (
    "private video",
    "sign in if you have been granted access",
    "members-only content",
    "members only",
    "member only",
    "channel members",
)

_BOT_CHECK_CORE_PHRASES = (
    "confirm you're not a bot",
    "not a bot",
    "sign in to confirm",
    "--cookies-from-browser",
    "use --cookies",
)

_BOT_CHECK_PHRASES = _BOT_CHECK_CORE_PHRASES + (
    "unable to download video data",
    "player response",
    "nsig extraction failed",
    "po token",
    "sabr streaming",
)

_LIVE_OFFLINE_PHRASES = (
    "this live event will begin in",
    "live stream recording is not available",
    "premieres in",
    "live stream is offline",
    "stream is offline",
    "broadcast is offline",
    "live event has ended",
    "live stream has ended",
    "not currently live",
    "channel is not live",
)

_SSL_ERROR_PHRASES = (
    "sslcertverificationerror",
    "certificate verify failed",
    "certificate_verify_failed",
    "sslerror",
    "certificate has expired",
    "self-signed certificate",
    "self signed certificate",
    "unable to get local issuer certificate",
    "ssl handshake",
)

_COOKIE_DB_ERROR_PHRASES = (
    "failed to decrypt with dpapi",
    "cookie database locked",
    "could not copy chrome cookie database",
    "could not copy edge cookie database",
)


def looks_like_drm_error(error) -> bool:
    """Return True when error indicates DRM or encrypted stream protection."""
    lower = str(error).lower()
    return bool(re.search(r"\bdrm\b", lower)) or any(p in lower for p in _DRM_PHRASES)


def looks_like_live_offline(error) -> bool:
    """Return True when error indicates an offline, ended, or upcoming live stream."""
    lower = str(error).lower()
    return ("live" in lower and "not currently available" in lower) or any(
        p in lower for p in _LIVE_OFFLINE_PHRASES
    )


def looks_like_connection_error(error):
    lower = str(error).lower()
    return (
        any(hint in lower for hint in CONNECTION_ERROR_HINTS)
        or any(hint in lower for hint in RATE_LIMIT_HINTS)
        or bool(_HTTP_429_RE.search(lower))
    )


def looks_like_retryable_error(error):
    """Return True when an error is transient (network drop or HTTP 429 rate limit)."""
    return looks_like_connection_error(error)


def explain_download_error(error):
    """Turn common extractor failures into actionable messages."""
    text = str(error)
    lower = text.lower()
    if looks_like_drm_error(lower) or "encrypted" in lower:
        return "DRM-protected content cannot be downloaded by this app."
    if any(phrase in lower for phrase in _PRIVATE_CONTENT_PHRASES):
        return "This content requires account access. Select browser cookies or a cookies.txt file."
    if "sign in" in lower or "login" in lower or any(p in lower for p in _AGE_RESTRICTED_PHRASES):
        return "This content requires sign-in or age verification. Select valid browser cookies or a cookies.txt file."
    if any(phrase in lower for phrase in _GEO_BLOCK_PHRASES):
        return "This content is region-restricted. Configure an appropriate proxy if you are authorized to access it."
    if any(p in lower for p in _BOT_CHECK_CORE_PHRASES[:3]) or "captcha" in lower or "robot" in lower:
        return "The site requested bot verification. Try again later with valid browser cookies and an updated yt-dlp."
    if looks_like_live_offline(lower):
        return "This live stream is not currently available to the extractor."
    return text


def looks_like_bot_check(error):
    """Detect platform sign-in/bot verification walls (YouTube and similar)."""
    text = str(error).lower()
    return any(hint in text for hint in _BOT_CHECK_PHRASES)


def looks_like_cookie_database_error(error):
    text = str(error).lower()
    return (
        ("could not copy" in text and "cookie" in text)
        or "cookie database" in text
        or any(phrase in text for phrase in _COOKIE_DB_ERROR_PHRASES)
        or "dpapi" in text
    )


def looks_like_subtitle_rate_limit(error):
    text = str(error).lower()
    return "subtitle" in text and ("429" in text or "too many requests" in text)
