"""Data models for AMEBA Studio user authentication, profiles, quotas, and tier gates.

This module is strictly headless and never imports PySide6.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any

_SHORT_TZ_OFFSET_RE = re.compile(r"([+-]\d{2})$")
_COMPACT_TZ_OFFSET_RE = re.compile(r"([+-]\d{2})(\d{2})$")


def _resolve_now_utc(now: datetime | float | int | None = None) -> datetime:
    """Resolve *now* into a timezone-aware UTC :class:`datetime`."""
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)
    return datetime.fromtimestamp(float(now), tz=timezone.utc)


def parse_quota_timestamp(value: Any) -> datetime | None:
    """Parse an ISO-8601 / Postgres timestamptz string, datetime, or epoch seconds to UTC."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    raw = str(value).strip()
    if not raw:
        return None
    normalized = raw.replace(" ", "T")
    if normalized.endswith(("Z", "z")):
        normalized = normalized[:-1] + "+00:00"
    elif _SHORT_TZ_OFFSET_RE.search(normalized):
        normalized = _SHORT_TZ_OFFSET_RE.sub(r"\1:00", normalized)
    elif _COMPACT_TZ_OFFSET_RE.search(normalized) and not normalized[-6:-3].endswith(":"):
        normalized = _COMPACT_TZ_OFFSET_RE.sub(r"\1:\2", normalized)
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_quota_timestamp(dt: datetime) -> str:
    """Format a :class:`datetime` as an ISO-8601 UTC timestamp string (``...Z``)."""
    utc_dt = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    return utc_dt.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _first_present(data: dict[str, Any], *keys: str) -> tuple[bool, Any]:
    for key in keys:
        if key in data and data[key] is not None:
            return True, data[key]
    return False, None


def _coerce_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return default


class AccountTier(str, Enum):
    """Subscription / access tier governing feature access and quotas."""

    ANONYMOUS = "anonymous"
    FREE = "free"
    PRO = "pro"


class AuthState(str, Enum):
    """Lifecycle state of the desktop user's authentication session."""

    SIGNED_OUT = "signed_out"
    SIGNING_IN = "signing_in"
    SIGNED_IN = "signed_in"
    OFFLINE_GRACE = "offline_grace"
    GUEST = "guest"


class GateReason(str, Enum):
    """Structured reason explaining why a feature or quota check was allowed or denied."""

    ALLOWED = "allowed"
    ACCOUNT_REQUIRED = "account_required"
    QUOTA_EXHAUSTED = "quota_exhausted"
    PRO_REQUIRED = "pro_required"


@dataclass(slots=True)
class AuthSession:
    """Persisted Supabase GoTrue session tokens and verification metadata."""

    access_token: str
    refresh_token: str
    expires_at: int
    user_id: str
    email: str
    provider: str
    last_verified_at: int

    def is_expired(self, *, now: int | None = None, leeway_seconds: int = 30) -> bool:
        """Return True if the access token is expired or within *leeway_seconds* of expiry."""
        current = int(time.time()) if now is None else int(now)
        if self.expires_at <= 0:
            return True
        return current >= (int(self.expires_at) - max(0, int(leeway_seconds)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_at": int(self.expires_at),
            "user_id": self.user_id,
            "email": self.email,
            "provider": self.provider,
            "last_verified_at": int(self.last_verified_at),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AuthSession:
        return cls(
            access_token=str(data.get("access_token") or ""),
            refresh_token=str(data.get("refresh_token") or ""),
            expires_at=int(data.get("expires_at") or 0),
            user_id=str(data.get("user_id") or ""),
            email=str(data.get("email") or ""),
            provider=str(data.get("provider") or "email"),
            last_verified_at=int(data.get("last_verified_at") or 0),
        )


@dataclass(slots=True)
class UserProfile:
    """User account profile and subscription metadata from Supabase ``profiles``."""

    id: str
    email: str
    display_name: str
    avatar_url: str | None = None
    plan_tier: str = "free"
    subscription_status: str = "inactive"

    def resolved_tier(self) -> AccountTier:
        """Map profile plan/subscription fields onto :class:`AccountTier`."""
        tier = str(self.plan_tier or "free").strip().lower()
        status = str(self.subscription_status or "").strip().lower()
        if tier == "pro" and status in ("", "active", "trialing", "past_due"):
            return AccountTier.PRO
        return AccountTier.FREE

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "email": self.email,
            "display_name": self.display_name,
            "avatar_url": self.avatar_url,
            "plan_tier": self.plan_tier,
            "subscription_status": self.subscription_status,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> UserProfile:
        email = str(data.get("email") or "")
        raw_name = data.get("display_name") or data.get("full_name") or data.get("name") or ""
        display_name = str(raw_name).strip() or (email.split("@", 1)[0] if "@" in email else "AMEBA User")
        plan = str(data.get("plan_tier") or "free").strip().lower()
        if plan not in ("free", "pro"):
            plan = "free"
        avatar = data.get("avatar_url")
        return cls(
            id=str(data.get("id") or ""),
            email=email,
            display_name=display_name,
            avatar_url=str(avatar) if avatar else None,
            plan_tier=plan,
            subscription_status=str(data.get("subscription_status") or "inactive").strip().lower(),
        )


@dataclass(slots=True)
class QuotaBucket:
    """Rolling-window quota usage state for a single feature bucket."""

    bucket: str
    used: int
    limit: int
    remaining: int
    resets_at: str | None = None

    @property
    def is_unlimited(self) -> bool:
        return int(self.limit) < 0

    def is_expired(self, *, now: datetime | float | int | None = None) -> bool:
        """Return True if this finite rolling window has already elapsed."""
        if self.is_unlimited or not self.resets_at:
            return False
        reset_dt = parse_quota_timestamp(self.resets_at)
        if reset_dt is None:
            return False
        return reset_dt <= _resolve_now_utc(now)

    @property
    def is_exhausted(self) -> bool:
        if self.is_unlimited or self.is_expired():
            return False
        limit = int(self.limit)
        if limit > 0:
            return max(0, limit - max(0, int(self.used))) <= 0
        return int(self.remaining) <= 0

    def normalized(
        self,
        *,
        default_limit: int | None = None,
        now: datetime | float | int | None = None,
    ) -> QuotaBucket:
        """Return a consistent, expiry-aware copy of this bucket.

        - Unlimited buckets (``limit < 0``) always normalize to ``used=0, remaining=-1``.
        - Missing/zero ``limit`` falls back to *default_limit* when provided.
        - Expired rolling windows (``resets_at <= now``) reset to ``used=0, remaining=limit, resets_at=None``.
        - Active finite buckets always compute ``remaining = max(0, limit - used)``.
        """
        raw_limit = int(self.limit)
        if raw_limit == 0 and default_limit is not None:
            resolved_limit = int(default_limit)
        else:
            resolved_limit = raw_limit

        if resolved_limit < 0:
            return QuotaBucket(
                bucket=self.bucket,
                used=0,
                limit=-1,
                remaining=-1,
                resets_at=None,
            )

        if self.is_expired(now=now):
            return QuotaBucket(
                bucket=self.bucket,
                used=0,
                limit=resolved_limit,
                remaining=resolved_limit,
                resets_at=None,
            )

        used = max(0, int(self.used))
        if resolved_limit > 0:
            remaining = max(0, resolved_limit - used)
        else:
            remaining = max(0, int(self.remaining))
        return QuotaBucket(
            bucket=self.bucket,
            used=used,
            limit=resolved_limit,
            remaining=remaining,
            resets_at=self.resets_at,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "bucket": self.bucket,
            "used": int(self.used),
            "limit": int(self.limit),
            "remaining": int(self.remaining),
            "resets_at": self.resets_at,
        }

    @classmethod
    def from_dict(
        cls,
        data: dict[str, Any],
        *,
        default_bucket: str = "",
        default_limit: int | None = None,
        window_hours: int = 24,
        now: datetime | float | int | None = None,
        expire_if_past: bool = False,
    ) -> QuotaBucket:
        bucket = str(
            data.get("bucket")
            or data.get("bucket_name")
            or data.get("quota_bucket")
            or data.get("name")
            or default_bucket
            or ""
        ).strip()

        used_present, raw_used = _first_present(
            data, "used", "used_count", "count", "usage_count", "usage"
        )
        used = max(0, _coerce_int(raw_used, 0)) if used_present else 0

        limit_present, raw_limit = _first_present(
            data, "limit", "quota_limit", "max_limit", "daily_limit"
        )
        if limit_present:
            limit = _coerce_int(raw_limit, 0)
            if limit == 0 and default_limit is not None:
                limit = int(default_limit)
        elif default_limit is not None:
            limit = int(default_limit)
        else:
            limit = 0

        rem_present, raw_rem = _first_present(data, "remaining", "remaining_count")
        if limit < 0:
            used = 0
            remaining = -1
        elif limit > 0:
            if not used_present and rem_present:
                remaining = max(0, min(limit, _coerce_int(raw_rem, limit)))
                used = max(0, limit - remaining)
            else:
                remaining = max(0, limit - used)
        else:
            remaining = max(0, _coerce_int(raw_rem, 0)) if rem_present else 0

        resets_at_str: str | None = None
        for end_key in (
            "resets_at",
            "reset_at",
            "window_ends_at",
            "window_end",
            "expires_at",
            "period_ends_at",
            "period_end",
        ):
            raw_end = data.get(end_key)
            if raw_end is None:
                continue
            parsed_end = parse_quota_timestamp(raw_end)
            if parsed_end is not None:
                resets_at_str = (
                    str(raw_end).strip()
                    if isinstance(raw_end, str) and str(raw_end).strip()
                    else format_quota_timestamp(parsed_end)
                )
                break

        if resets_at_str is None:
            for start_key in (
                "window_start",
                "window_started_at",
                "period_start",
                "period_started_at",
                "started_at",
            ):
                raw_start = data.get(start_key)
                if raw_start is None:
                    continue
                parsed_start = parse_quota_timestamp(raw_start)
                if parsed_start is not None:
                    win_secs_present, raw_win_secs = _first_present(data, "window_seconds")
                    win_hrs_present, raw_win_hrs = _first_present(data, "window_hours")
                    if win_secs_present:
                        delta = timedelta(seconds=max(1, _coerce_int(raw_win_secs, window_hours * 3600)))
                    elif win_hrs_present:
                        delta = timedelta(hours=max(1, _coerce_int(raw_win_hrs, window_hours)))
                    else:
                        delta = timedelta(hours=max(1, int(window_hours)))
                    resets_at_str = format_quota_timestamp(parsed_start + delta)
                    break

        qb = cls(
            bucket=bucket,
            used=used,
            limit=limit,
            remaining=remaining,
            resets_at=resets_at_str,
        )
        if expire_if_past:
            return qb.normalized(default_limit=default_limit, now=now)
        return qb


@dataclass(slots=True)
class QuotaSnapshot:
    """Aggregated snapshot of all rolling quota buckets for the active user."""

    buckets: dict[str, QuotaBucket] = field(default_factory=dict)
    fetched_at: int = 0

    def get(self, bucket: str) -> QuotaBucket | None:
        return self.buckets.get(bucket)

    def to_dict(self) -> dict[str, Any]:
        return {
            "fetched_at": int(self.fetched_at),
            "buckets": {k: v.to_dict() for k, v in self.buckets.items()},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> QuotaSnapshot:
        raw_buckets = data.get("buckets") or {}
        parsed: dict[str, QuotaBucket] = {}
        if isinstance(raw_buckets, dict):
            for name, val in raw_buckets.items():
                if isinstance(val, dict):
                    parsed[str(name)] = QuotaBucket.from_dict(val, default_bucket=str(name))
        return cls(buckets=parsed, fetched_at=int(data.get("fetched_at") or 0))


@dataclass(slots=True)
class GateDecision:
    """Result of evaluating a feature or quota check against the active tier."""

    allowed: bool
    reason: GateReason
    badge: str = ""
    message: str = ""
    resets_at: str | None = None


__all__ = [
    "AccountTier",
    "AuthSession",
    "AuthState",
    "GateDecision",
    "GateReason",
    "QuotaBucket",
    "QuotaSnapshot",
    "UserProfile",
    "format_quota_timestamp",
    "parse_quota_timestamp",
]
