"""Universal domain-scoped adaptive pacing and shared HTTP 429 cooldown engine.

Provides automatic batch-aware jittered gapping, yt-dlp sleep interval presets,
and thread-safe per-domain rate-limit cooldown coordination across all download
engines (YouTube, Instagram, TikTok, Vimeo, X, SoundCloud, ArtStation,
gallery-dl, direct HTTP, and any other host).

Modes for ``batch_pacing``:
- ``"auto"`` (default):
  - 1-5 items for a domain: 0s proactive jitter, no extra yt-dlp sleep opts.
  - 6-25 items for a domain: 1.5-3.0s randomized jitter gap between job starts
    + ``sleep_interval_requests=1.0``, ``sleep_interval_subtitles=2.0``.
  - 26+ items for a domain: 3.0-6.0s randomized jitter gap between job starts
    + ``sleep_interval_requests=1.5``, ``max_sleep_interval=6.0``,
    ``sleep_interval_subtitles=2.0``.
- ``"gentle"``:
  - Always applies protective pacing: 1-5 items use Tier 2 (1.5-3.0s jitter +
    ``sleep_interval_requests=1.0``, ``sleep_interval_subtitles=2.0``); 6+ items
    use Tier 3 (3.0-6.0s jitter + ``sleep_interval_requests=1.5``,
    ``max_sleep_interval=6.0``, ``sleep_interval_subtitles=2.0``).
- ``"off"``:
  - Disables proactive jittered gapping and yt-dlp sleep intervals (0s proactive
    delay, empty sleep opts). Reactive shared per-domain cooldowns triggered by
    explicit HTTP 429 / ``Retry-After`` / bot-check signals still remain active
    by default to protect the user's IP (pass ``honor_cooldown=False`` to
    bypass even reactive cooldowns).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import logging
import math
import random
import re
import threading
import time
from typing import Any
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

BATCH_PACING_MODES: tuple[str, ...] = ("auto", "gentle", "off")
DEFAULT_BATCH_PACING_MODE: str = "auto"

COOLDOWN_STEPS_SECONDS: tuple[float, ...] = (15.0, 30.0, 60.0, 120.0)
SUCCESS_DECAY_THRESHOLD: int = 3
MAX_RETRY_AFTER_SECONDS: float = 3600.0

_STRIPPABLE_SUBDOMAINS: tuple[str, ...] = (
    "www.",
    "www2.",
    "m.",
    "mobile.",
    "touch.",
    "amp.",
    "old.",
)

_EXACT_HOST_ALIASES: dict[str, str] = {
    "youtu.be": "youtube.com",
    "youtube-nocookie.com": "youtube.com",
    "music.youtube.com": "youtube.com",
    "studio.youtube.com": "youtube.com",
    "shorts.youtube.com": "youtube.com",
    "gaming.youtube.com": "youtube.com",
    "twitter.com": "x.com",
    "fxtwitter.com": "x.com",
    "vxtwitter.com": "x.com",
    "fixupx.com": "x.com",
    "fixvx.com": "x.com",
    "t.co": "x.com",
    "instagr.am": "instagram.com",
    "vm.tiktok.com": "tiktok.com",
    "vt.tiktok.com": "tiktok.com",
    "player.vimeo.com": "vimeo.com",
    "on.soundcloud.com": "soundcloud.com",
    "snd.sc": "soundcloud.com",
    "redd.it": "reddit.com",
    "v.redd.it": "reddit.com",
    "i.redd.it": "reddit.com",
    "np.reddit.com": "reddit.com",
    "fb.watch": "facebook.com",
    "fb.com": "facebook.com",
    "pin.it": "pinterest.com",
    "dai.ly": "dailymotion.com",
    "b23.tv": "bilibili.com",
    "nico.ms": "nicovideo.jp",
}

_SUFFIX_HOST_ALIASES: tuple[tuple[str, str], ...] = (
    (".youtube.com", "youtube.com"),
    (".youtube-nocookie.com", "youtube.com"),
    (".twitter.com", "x.com"),
    (".x.com", "x.com"),
    (".instagram.com", "instagram.com"),
    (".tiktok.com", "tiktok.com"),
    (".vimeo.com", "vimeo.com"),
    (".soundcloud.com", "soundcloud.com"),
    (".artstation.com", "artstation.com"),
    (".reddit.com", "reddit.com"),
)

_URL_STRIP_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
_HTTP_429_RE = re.compile(
    r"(?:^|\b(?:http|status|code|error|response)(?:\s+error)?\s*[:=]?\s*)429\b|\b429\s+too\s+many\s+requests\b",
    re.IGNORECASE,
)
_RETRY_AFTER_TEXT_RE = re.compile(
    r"retry[-_\s]?after\s*[:=]\s*([^\r\n;\]}\)]+)",
    re.IGNORECASE,
)

_RATE_LIMIT_PHRASES: tuple[str, ...] = (
    "too many requests",
    "rate limit",
    "rate-limit",
    "ratelimit",
    "rate_limit",
    "retry-after",
    "retry after",
    "throttled",
    "request throttled",
    "too many connections",
    "please wait a few minutes before you try again",
    "temporarily blocked",
    "temporarily rate limited",
)

_BOT_CHECK_PHRASES: tuple[str, ...] = (
    "confirm you're not a bot",
    "confirm you are not a bot",
    "not a bot",
    "sign in to confirm",
    "unusual traffic",
    "bot detection",
    "bot check",
    "bot-check",
    "cloudflare anti-bot",
    "automated requests",
    "captcha",
)

_LOCAL_QUOTA_EXCLUSIONS: tuple[str, ...] = (
    "quota_exhausted",
    "rolling 24h quota",
    "24h quota",
)


@dataclass(frozen=True, slots=True)
class PacingPlan:
    """Resolved batch-aware pacing parameters for a single domain."""

    host: str
    mode: str
    batch_count: int
    tier: int
    min_jitter_seconds: float
    max_jitter_seconds: float
    ytdlp_sleep_opts: dict[str, float]


@dataclass(frozen=True, slots=True)
class CooldownEvent:
    """Outcome emitted when a domain enters or extends rate-limit cooldown."""

    host: str
    seconds: float
    until: float
    step: int
    from_retry_after: bool
    message: str


def normalize_batch_pacing(value: Any) -> str:
    """Normalize *value* to a canonical batch pacing mode (``auto``, ``gentle``, ``off``)."""
    if isinstance(value, str):
        candidate = value.strip().lower()
        if candidate in BATCH_PACING_MODES:
            return candidate
    return DEFAULT_BATCH_PACING_MODE


def normalize_domain(url_or_host: str | None) -> str:
    """Normalize a URL or hostname into a canonical domain key for pacing.

    Strips leading ``www.``/``m.``/``mobile.`` prefixes and collapses common
    platform aliases (e.g. ``youtu.be`` -> ``youtube.com``,
    ``twitter.com`` -> ``x.com``, ``cdna.artstation.com`` -> ``artstation.com``)
    while preserving unknown domains cleanly.
    """
    raw = str(url_or_host or "").strip()
    if not raw:
        return "unknown"

    host = ""
    try:
        if "://" in raw:
            host = (urlsplit(raw).hostname or "").strip().lower()
        elif raw.startswith("//"):
            host = (urlsplit(f"https:{raw}").hostname or "").strip().lower()
        else:
            host = (urlsplit(f"https://{raw}").hostname or "").strip().lower()
    except ValueError:
        host = ""

    host = host.strip().rstrip(".")
    if not host:
        return "unknown"

    # Strip common mobile/www prefixes repeatedly while keeping at least two labels.
    changed = True
    while changed:
        changed = False
        for prefix in _STRIPPABLE_SUBDOMAINS:
            if host.startswith(prefix):
                remainder = host[len(prefix):]
                if "." in remainder:
                    host = remainder
                    changed = True
                    break

    if host in _EXACT_HOST_ALIASES:
        return _EXACT_HOST_ALIASES[host]

    for suffix, canonical in _SUFFIX_HOST_ALIASES:
        if host.endswith(suffix):
            return canonical

    return host


def format_cooldown_message(host: str, seconds: float) -> str:
    """Return the clear, non-alarming status/log line for a domain cooldown."""
    clean_host = normalize_domain(host) if "://" in str(host or "") else (str(host or "").strip() or "unknown")
    secs = max(1, int(math.ceil(max(0.0, float(seconds)))))
    return f"Pacing: cooling down {clean_host} for {secs}s (rate-limit protection)"


def _parse_retry_after_token(raw_token: str, now_utc: datetime) -> float | None:
    token = str(raw_token or "").strip().strip("\"'")
    if not token:
        return None
    # Numeric delta-seconds (e.g. "45", "12.5", "30s")
    numeric_candidate = token[:-1].strip() if token.lower().endswith("s") else token
    try:
        secs = float(numeric_candidate)
        if math.isfinite(secs) and secs > 0.0:
            return min(MAX_RETRY_AFTER_SECONDS, secs)
        return None
    except ValueError:
        pass

    # HTTP-date (RFC 7231 / IMF-fixdate, e.g. "Wed, 21 Oct 2026 07:28:00 GMT")
    try:
        dt = parsedate_to_datetime(token)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            delta = (dt - now_utc).total_seconds()
            if math.isfinite(delta) and delta > 0.0:
                return min(MAX_RETRY_AFTER_SECONDS, delta)
    except (TypeError, ValueError, OverflowError):
        pass

    return None


def _lookup_retry_after_header(headers: Mapping[str, Any] | None) -> Any:
    if not isinstance(headers, Mapping):
        return None
    for key, val in headers.items():
        if str(key).strip().lower() == "retry-after":
            return val
    return None


def parse_retry_after(
    value: Any = None,
    *,
    headers: Mapping[str, Any] | None = None,
    now_utc: datetime | None = None,
) -> float | None:
    """Parse an HTTP ``Retry-After`` delay (seconds or HTTP-date) into seconds.

    Accepts raw header values, numeric seconds, header mappings, HTTP exceptions
    (``urllib.error.HTTPError``, ``httpx.HTTPStatusError``, etc.), or error text
    containing ``Retry-After: ...``. Returns ``None`` if absent or invalid.
    """
    ref_now = now_utc if now_utc is not None else datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)

    if headers is not None:
        hdr_val = _lookup_retry_after_header(headers)
        if hdr_val is not None:
            parsed = parse_retry_after(hdr_val, now_utc=ref_now)
            if parsed is not None:
                return parsed

    if value is None or isinstance(value, bool):
        return None

    if isinstance(value, (int, float)):
        if math.isfinite(value) and value > 0.0:
            return min(MAX_RETRY_AFTER_SECONDS, float(value))
        return None

    if isinstance(value, Mapping):
        hdr_val = _lookup_retry_after_header(value)
        if hdr_val is not None:
            return parse_retry_after(hdr_val, now_utc=ref_now)
        return None

    if isinstance(value, BaseException):
        for container in (
            getattr(value, "headers", None),
            getattr(getattr(value, "response", None), "headers", None),
        ):
            if container is not None:
                # Some header objects (like http.client.HTTPMessage) expose .get()
                if isinstance(container, Mapping):
                    hdr_val = _lookup_retry_after_header(container)
                elif hasattr(container, "get"):
                    hdr_val = container.get("Retry-After") or container.get("retry-after")
                else:
                    hdr_val = None
                if hdr_val is not None:
                    parsed = parse_retry_after(hdr_val, now_utc=ref_now)
                    if parsed is not None:
                        return parsed
        return parse_retry_after(str(value), now_utc=ref_now)

    text = str(value).strip()
    if not text:
        return None

    direct = _parse_retry_after_token(text, ref_now)
    if direct is not None:
        return direct

    match = _RETRY_AFTER_TEXT_RE.search(text)
    if match:
        candidate = match.group(1).strip()
        parsed = _parse_retry_after_token(candidate, ref_now)
        if parsed is not None:
            return parsed
        # Fallback: extract leading number if trailing commentary exists (e.g. "30 seconds")
        num_match = re.match(r"^(\d+(?:\.\d+)?)\b", candidate)
        if num_match:
            return _parse_retry_after_token(num_match.group(1), ref_now)

    return None


def is_rate_limit_error(
    error: Any,
    *,
    status_code: int | None = None,
    headers: Mapping[str, Any] | None = None,
) -> bool:
    """Return True when *error* signals HTTP 429, Retry-After, rate limiting, or bot-check."""
    if status_code == 429:
        return True

    if isinstance(error, BaseException):
        for attr in ("status_code", "code"):
            code = getattr(error, attr, None)
            if code == 429:
                return True
        resp = getattr(error, "response", None)
        if resp is not None and getattr(resp, "status_code", None) == 429:
            return True

    if headers is not None and parse_retry_after(headers=headers) is not None:
        if status_code in (None, 429, 503):
            return True

    text = str(error or "")
    if not text.strip():
        return False

    lower_no_urls = _URL_STRIP_RE.sub(" ", text).lower()

    if any(excl in lower_no_urls for excl in _LOCAL_QUOTA_EXCLUSIONS):
        return False

    if _HTTP_429_RE.search(lower_no_urls):
        return True

    if any(phrase in lower_no_urls for phrase in _RATE_LIMIT_PHRASES):
        return True

    if any(phrase in lower_no_urls for phrase in _BOT_CHECK_PHRASES):
        return True

    return False


def _safe_invoke_log(on_log: Callable[[str], None] | None, message: str) -> None:
    if on_log is None or not message:
        return
    try:
        on_log(message)
    except Exception:
        logger.debug("Pacing log callback failed for message: %s", message)


class DomainPacer:
    """Thread-safe universal per-domain adaptive pacer and shared cooldown table."""

    def __init__(
        self,
        *,
        clock_fn: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        random_uniform_fn: Callable[[float, float], float] | None = None,
    ) -> None:
        self._clock: Callable[[], float] = clock_fn or time.monotonic
        self._sleep: Callable[[float], None] = sleep_fn or time.sleep
        self._uses_custom_sleep: bool = sleep_fn is not None
        self._uniform: Callable[[float, float], float] = random_uniform_fn or random.uniform

        self._lock = threading.RLock()
        self._domain_cooldown_until: dict[str, float] = {}
        self._domain_next_start: dict[str, float] = {}
        self._domain_batch_counts: dict[str, int] = {}
        self._domain_escalation_step: dict[str, int] = {}
        self._domain_consecutive_successes: dict[str, int] = {}

    def reset(self, url_or_host: str | None = None) -> None:
        """Reset pacing state for a specific host, or for all hosts if ``None``."""
        with self._lock:
            if url_or_host is None:
                self._domain_cooldown_until.clear()
                self._domain_next_start.clear()
                self._domain_batch_counts.clear()
                self._domain_escalation_step.clear()
                self._domain_consecutive_successes.clear()
                return
            host = normalize_domain(url_or_host)
            self._domain_cooldown_until.pop(host, None)
            self._domain_next_start.pop(host, None)
            self._domain_batch_counts.pop(host, None)
            self._domain_escalation_step.pop(host, None)
            self._domain_consecutive_successes.pop(host, None)

    def register_batch(self, urls_or_hosts: Iterable[str]) -> dict[str, int]:
        """Increment per-domain queued batch counts for *urls_or_hosts*.

        Returns a mapping of normalized host -> current total batch count for
        each host present in *urls_or_hosts*.
        """
        counts: dict[str, int] = {}
        for item in urls_or_hosts:
            host = normalize_domain(item)
            counts[host] = counts.get(host, 0) + 1
        if not counts:
            return {}
        with self._lock:
            result: dict[str, int] = {}
            for host, delta in counts.items():
                updated = self._domain_batch_counts.get(host, 0) + delta
                self._domain_batch_counts[host] = updated
                result[host] = updated
            return result

    def release_batch(self, urls_or_hosts: Iterable[str]) -> None:
        """Decrement per-domain queued batch counts for completed/cancelled items."""
        counts: dict[str, int] = {}
        for item in urls_or_hosts:
            host = normalize_domain(item)
            counts[host] = counts.get(host, 0) + 1
        if not counts:
            return
        with self._lock:
            for host, delta in counts.items():
                remaining = max(0, self._domain_batch_counts.get(host, 0) - delta)
                if remaining == 0:
                    self._domain_batch_counts.pop(host, None)
                else:
                    self._domain_batch_counts[host] = remaining

    def set_domain_batch_count(self, url_or_host: str, count: int) -> int:
        """Set the active batch count for *url_or_host*'s normalized domain."""
        host = normalize_domain(url_or_host)
        clamped = max(0, int(count))
        with self._lock:
            if clamped == 0:
                self._domain_batch_counts.pop(host, None)
            else:
                self._domain_batch_counts[host] = clamped
            return clamped

    def increment_domain_batch_count(self, url_or_host: str, delta: int = 1) -> int:
        """Adjust the active batch count for *url_or_host* (e.g. after playlist expansion)."""
        host = normalize_domain(url_or_host)
        with self._lock:
            updated = max(0, self._domain_batch_counts.get(host, 0) + int(delta))
            if updated == 0:
                self._domain_batch_counts.pop(host, None)
            else:
                self._domain_batch_counts[host] = updated
            return updated

    def get_domain_batch_count(self, url_or_host: str) -> int:
        """Return the tracked batch count for *url_or_host*'s normalized domain."""
        host = normalize_domain(url_or_host)
        with self._lock:
            return self._domain_batch_counts.get(host, 0)

    def get_plan(
        self,
        url_or_host: str,
        *,
        batch_count: int | None = None,
        mode: str = DEFAULT_BATCH_PACING_MODE,
    ) -> PacingPlan:
        """Compute the pacing tier, jitter range, and yt-dlp sleep opts for a domain."""
        host = normalize_domain(url_or_host)
        norm_mode = normalize_batch_pacing(mode)
        if batch_count is None:
            resolved_count = max(1, self.get_domain_batch_count(host))
        else:
            resolved_count = max(1, int(batch_count))

        if norm_mode == "off":
            return PacingPlan(
                host=host,
                mode=norm_mode,
                batch_count=resolved_count,
                tier=0,
                min_jitter_seconds=0.0,
                max_jitter_seconds=0.0,
                ytdlp_sleep_opts={},
            )

        if norm_mode == "gentle":
            if resolved_count <= 5:
                return PacingPlan(
                    host=host,
                    mode=norm_mode,
                    batch_count=resolved_count,
                    tier=2,
                    min_jitter_seconds=1.5,
                    max_jitter_seconds=3.0,
                    ytdlp_sleep_opts={
                        "sleep_interval_requests": 1.0,
                        "sleep_interval_subtitles": 2.0,
                    },
                )
            return PacingPlan(
                host=host,
                mode=norm_mode,
                batch_count=resolved_count,
                tier=3,
                min_jitter_seconds=3.0,
                max_jitter_seconds=6.0,
                ytdlp_sleep_opts={
                    "sleep_interval_requests": 1.5,
                    "max_sleep_interval": 6.0,
                    "sleep_interval_subtitles": 2.0,
                },
            )

        # Default "auto" mode
        if resolved_count <= 5:
            return PacingPlan(
                host=host,
                mode=norm_mode,
                batch_count=resolved_count,
                tier=1,
                min_jitter_seconds=0.0,
                max_jitter_seconds=0.0,
                ytdlp_sleep_opts={},
            )
        if resolved_count <= 25:
            return PacingPlan(
                host=host,
                mode=norm_mode,
                batch_count=resolved_count,
                tier=2,
                min_jitter_seconds=1.5,
                max_jitter_seconds=3.0,
                ytdlp_sleep_opts={
                    "sleep_interval_requests": 1.0,
                    "sleep_interval_subtitles": 2.0,
                },
            )
        return PacingPlan(
            host=host,
            mode=norm_mode,
            batch_count=resolved_count,
            tier=3,
            min_jitter_seconds=3.0,
            max_jitter_seconds=6.0,
            ytdlp_sleep_opts={
                "sleep_interval_requests": 1.5,
                "max_sleep_interval": 6.0,
                "sleep_interval_subtitles": 2.0,
            },
        )

    def get_ytdlp_sleep_opts(
        self,
        url_or_host: str,
        *,
        batch_count: int | None = None,
        mode: str = DEFAULT_BATCH_PACING_MODE,
    ) -> dict[str, float]:
        """Return the yt-dlp sleep option dict for the resolved batch pacing tier."""
        plan = self.get_plan(url_or_host, batch_count=batch_count, mode=mode)
        return dict(plan.ytdlp_sleep_opts)

    def apply_ytdlp_sleep_opts(
        self,
        ydl_opts: dict[str, Any],
        url_or_host: str,
        *,
        batch_count: int | None = None,
        mode: str = DEFAULT_BATCH_PACING_MODE,
    ) -> dict[str, Any]:
        """Merge tier-appropriate yt-dlp sleep options into *ydl_opts* and return it."""
        sleep_opts = self.get_ytdlp_sleep_opts(url_or_host, batch_count=batch_count, mode=mode)
        if sleep_opts:
            ydl_opts.update(sleep_opts)
        return ydl_opts

    def get_cooldown_remaining(self, url_or_host: str) -> float:
        """Return remaining cooldown seconds for *url_or_host* (0.0 when clear)."""
        host = normalize_domain(url_or_host)
        with self._lock:
            until = self._domain_cooldown_until.get(host, 0.0)
            return max(0.0, until - self._clock())

    def get_cooldown_until(self, url_or_host: str) -> float:
        """Return the monotonic timestamp until which *url_or_host* is cooling down."""
        host = normalize_domain(url_or_host)
        with self._lock:
            return self._domain_cooldown_until.get(host, 0.0)

    def get_escalation_step(self, url_or_host: str) -> int:
        """Return the current 0-based escalation step (0..3) for *url_or_host*."""
        host = normalize_domain(url_or_host)
        with self._lock:
            return self._domain_escalation_step.get(host, 0)

    def record_rate_limit(
        self,
        url_or_host: str,
        *,
        retry_after: Any = None,
        error: Any = None,
        headers: Mapping[str, Any] | None = None,
        on_log: Callable[[str], None] | None = None,
        now_utc: datetime | None = None,
    ) -> CooldownEvent:
        """Record a 429 / Retry-After / bot-check signal and set shared domain cooldown."""
        host = normalize_domain(url_or_host)
        parsed_ra = parse_retry_after(retry_after, headers=headers, now_utc=now_utc)
        if parsed_ra is None and error is not None:
            parsed_ra = parse_retry_after(error, headers=headers, now_utc=now_utc)

        with self._lock:
            now = self._clock()
            step_idx = self._domain_escalation_step.get(host, 0)
            max_idx = len(COOLDOWN_STEPS_SECONDS) - 1
            if parsed_ra is not None and parsed_ra > 0.0:
                duration = float(parsed_ra)
                from_ra = True
            else:
                duration = COOLDOWN_STEPS_SECONDS[min(step_idx, max_idx)]
                from_ra = False

            self._domain_escalation_step[host] = min(max_idx, step_idx + 1)
            self._domain_consecutive_successes[host] = 0

            new_until = max(self._domain_cooldown_until.get(host, 0.0), now + duration)
            self._domain_cooldown_until[host] = new_until
            self._domain_next_start[host] = max(self._domain_next_start.get(host, 0.0), new_until)

            event = CooldownEvent(
                host=host,
                seconds=duration,
                until=new_until,
                step=min(step_idx + 1, len(COOLDOWN_STEPS_SECONDS)),
                from_retry_after=from_ra,
                message=format_cooldown_message(host, duration),
            )

        _safe_invoke_log(on_log, event.message)
        return event

    def record_success(self, url_or_host: str) -> int:
        """Record a successful item on *url_or_host*, decaying cooldown step after 3 successes."""
        host = normalize_domain(url_or_host)
        with self._lock:
            step = self._domain_escalation_step.get(host, 0)
            if step <= 0:
                self._domain_consecutive_successes[host] = 0
                return 0
            streak = self._domain_consecutive_successes.get(host, 0) + 1
            if streak >= SUCCESS_DECAY_THRESHOLD:
                step = max(0, step - 1)
                self._domain_escalation_step[host] = step
                self._domain_consecutive_successes[host] = 0
            else:
                self._domain_consecutive_successes[host] = streak
            return step

    @staticmethod
    def _cancelled(
        cancel_event: threading.Event | None,
        is_cancelled: Callable[[], bool] | None,
    ) -> bool:
        if cancel_event is not None and cancel_event.is_set():
            return True
        if is_cancelled is not None:
            try:
                return bool(is_cancelled())
            except Exception:
                return False
        return False

    def _sleep_cancelable(
        self,
        seconds: float,
        cancel_event: threading.Event | None,
        is_cancelled: Callable[[], bool] | None,
    ) -> float:
        remaining = max(0.0, float(seconds))
        if remaining <= 0.0 or self._cancelled(cancel_event, is_cancelled):
            return 0.0

        if self._uses_custom_sleep:
            self._sleep(remaining)
            return remaining

        slept = 0.0
        deadline = self._clock() + remaining
        while True:
            if self._cancelled(cancel_event, is_cancelled):
                break
            now = self._clock()
            left = deadline - now
            if left <= 0.0:
                break
            chunk = min(left, 0.25)
            if cancel_event is not None:
                cancel_event.wait(chunk)
            else:
                self._sleep(chunk)
            slept += chunk
        return min(remaining, slept)

    def wait_before_start(
        self,
        url_or_host: str,
        *,
        batch_count: int | None = None,
        mode: str = DEFAULT_BATCH_PACING_MODE,
        cancel_event: threading.Event | None = None,
        is_cancelled: Callable[[], bool] | None = None,
        on_log: Callable[[str], None] | None = None,
        honor_cooldown: bool = True,
    ) -> float:
        """Wait for any shared domain cooldown and proactive jitter gap before starting a job.

        Returns total seconds waited. Exits early without raising if cancelled.
        """
        host = normalize_domain(url_or_host)
        plan = self.get_plan(host, batch_count=batch_count, mode=mode)
        total_slept = 0.0
        logged_cooldown_until = 0.0

        while True:
            if self._cancelled(cancel_event, is_cancelled):
                return total_slept

            cooldown_wait = 0.0
            cooldown_msg = ""
            cooldown_target = 0.0
            jitter_wait = 0.0

            with self._lock:
                now = self._clock()
                cooldown_until = self._domain_cooldown_until.get(host, 0.0) if honor_cooldown else 0.0
                if cooldown_until > now:
                    cooldown_wait = cooldown_until - now
                    cooldown_target = cooldown_until
                    if cooldown_until > logged_cooldown_until:
                        cooldown_msg = format_cooldown_message(host, cooldown_wait)
                        logged_cooldown_until = cooldown_until
                elif plan.max_jitter_seconds > 0.0:
                    next_allowed = self._domain_next_start.get(host, 0.0)
                    slot_start = max(now, next_allowed)
                    jitter_gap = float(self._uniform(plan.min_jitter_seconds, plan.max_jitter_seconds))
                    self._domain_next_start[host] = slot_start + max(0.0, jitter_gap)
                    jitter_wait = max(0.0, slot_start - now)

            if cooldown_wait > 0.0:
                if cooldown_msg:
                    _safe_invoke_log(on_log, cooldown_msg)
                before_sleep = self._clock()
                slept = self._sleep_cancelable(cooldown_wait, cancel_event, is_cancelled)
                total_slept += slept
                after_sleep = self._clock()
                # Guard against frozen unit-test clocks that do not advance on sleep_fn
                with self._lock:
                    latest_until = self._domain_cooldown_until.get(host, 0.0)
                if after_sleep <= before_sleep and latest_until <= cooldown_target:
                    return total_slept
                continue

            if jitter_wait > 0.0:
                before_sleep = self._clock()
                slept = self._sleep_cancelable(jitter_wait, cancel_event, is_cancelled)
                total_slept += slept
                after_sleep = self._clock()
                if honor_cooldown and not self._cancelled(cancel_event, is_cancelled):
                    with self._lock:
                        latest_until = self._domain_cooldown_until.get(host, 0.0)
                    if latest_until > after_sleep and (after_sleep > before_sleep or latest_until > logged_cooldown_until):
                        continue

            return total_slept

    async def async_wait_before_start(
        self,
        url_or_host: str,
        *,
        batch_count: int | None = None,
        mode: str = DEFAULT_BATCH_PACING_MODE,
        cancel_event: threading.Event | None = None,
        is_cancelled: Callable[[], bool] | None = None,
        on_log: Callable[[str], None] | None = None,
        honor_cooldown: bool = True,
        async_sleep_fn: Callable[[float], Any] | None = None,
    ) -> float:
        """Async cancel-aware equivalent of :meth:`wait_before_start`."""
        host = normalize_domain(url_or_host)
        plan = self.get_plan(host, batch_count=batch_count, mode=mode)
        total_slept = 0.0
        logged_cooldown_until = 0.0

        async def _async_sleep(delay: float) -> float:
            remaining = max(0.0, float(delay))
            if remaining <= 0.0 or self._cancelled(cancel_event, is_cancelled):
                return 0.0
            if async_sleep_fn is not None:
                await async_sleep_fn(remaining)
                return remaining
            if self._uses_custom_sleep:
                self._sleep(remaining)
                return remaining
            slept = 0.0
            deadline = self._clock() + remaining
            while True:
                if self._cancelled(cancel_event, is_cancelled):
                    break
                left = deadline - self._clock()
                if left <= 0.0:
                    break
                chunk = min(left, 0.25)
                await asyncio.sleep(chunk)
                slept += chunk
            return min(remaining, slept)

        while True:
            if self._cancelled(cancel_event, is_cancelled):
                return total_slept

            cooldown_wait = 0.0
            cooldown_msg = ""
            cooldown_target = 0.0
            jitter_wait = 0.0

            with self._lock:
                now = self._clock()
                cooldown_until = self._domain_cooldown_until.get(host, 0.0) if honor_cooldown else 0.0
                if cooldown_until > now:
                    cooldown_wait = cooldown_until - now
                    cooldown_target = cooldown_until
                    if cooldown_until > logged_cooldown_until:
                        cooldown_msg = format_cooldown_message(host, cooldown_wait)
                        logged_cooldown_until = cooldown_until
                elif plan.max_jitter_seconds > 0.0:
                    next_allowed = self._domain_next_start.get(host, 0.0)
                    slot_start = max(now, next_allowed)
                    jitter_gap = float(self._uniform(plan.min_jitter_seconds, plan.max_jitter_seconds))
                    self._domain_next_start[host] = slot_start + max(0.0, jitter_gap)
                    jitter_wait = max(0.0, slot_start - now)

            if cooldown_wait > 0.0:
                if cooldown_msg:
                    _safe_invoke_log(on_log, cooldown_msg)
                before_sleep = self._clock()
                slept = await _async_sleep(cooldown_wait)
                total_slept += slept
                after_sleep = self._clock()
                with self._lock:
                    latest_until = self._domain_cooldown_until.get(host, 0.0)
                if after_sleep <= before_sleep and latest_until <= cooldown_target:
                    return total_slept
                continue

            if jitter_wait > 0.0:
                before_sleep = self._clock()
                slept = await _async_sleep(jitter_wait)
                total_slept += slept
                after_sleep = self._clock()
                if honor_cooldown and not self._cancelled(cancel_event, is_cancelled):
                    with self._lock:
                        latest_until = self._domain_cooldown_until.get(host, 0.0)
                    if latest_until > after_sleep and (after_sleep > before_sleep or latest_until > logged_cooldown_until):
                        continue

            return total_slept


_DEFAULT_DOMAIN_PACER = DomainPacer()


def get_domain_pacer() -> DomainPacer:
    """Return the process-wide shared :class:`DomainPacer` singleton."""
    return _DEFAULT_DOMAIN_PACER


def reset_domain_pacer(url_or_host: str | None = None) -> None:
    """Reset the shared :class:`DomainPacer` state (for tests or fresh sessions)."""
    _DEFAULT_DOMAIN_PACER.reset(url_or_host)


__all__ = [
    "BATCH_PACING_MODES",
    "COOLDOWN_STEPS_SECONDS",
    "DEFAULT_BATCH_PACING_MODE",
    "MAX_RETRY_AFTER_SECONDS",
    "SUCCESS_DECAY_THRESHOLD",
    "CooldownEvent",
    "DomainPacer",
    "PacingPlan",
    "format_cooldown_message",
    "get_domain_pacer",
    "is_rate_limit_error",
    "normalize_batch_pacing",
    "normalize_domain",
    "parse_retry_after",
    "reset_domain_pacer",
]
