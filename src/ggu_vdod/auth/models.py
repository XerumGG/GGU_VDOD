"""Data models for AMEBA Studio user authentication, profiles, quotas, and tier gates.

This module is strictly headless and never imports PySide6.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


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

    @property
    def is_exhausted(self) -> bool:
        return not self.is_unlimited and int(self.remaining) <= 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "bucket": self.bucket,
            "used": int(self.used),
            "limit": int(self.limit),
            "remaining": int(self.remaining),
            "resets_at": self.resets_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, default_bucket: str = "") -> QuotaBucket:
        bucket = str(data.get("bucket") or data.get("bucket_name") or default_bucket)
        used = max(0, int(data.get("used") if data.get("used") is not None else data.get("used_count", 0) or 0))
        raw_limit = data.get("limit") if data.get("limit") is not None else data.get("quota_limit", 0)
        limit = int(raw_limit if raw_limit is not None else 0)
        if limit < 0:
            remaining = -1
        else:
            raw_rem = data.get("remaining")
            if raw_rem is None:
                remaining = max(0, limit - used)
            else:
                remaining = max(0, int(raw_rem))
        resets_at = data.get("resets_at") or data.get("reset_at") or data.get("window_end")
        return cls(
            bucket=bucket,
            used=used,
            limit=limit,
            remaining=remaining,
            resets_at=str(resets_at) if resets_at else None,
        )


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
]
