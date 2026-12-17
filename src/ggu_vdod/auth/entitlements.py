"""3-Tier feature and rolling-quota policy engine for AMEBA Studio.

Headless module: never imports PySide6.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime

from .models import (
    AccountTier,
    GateDecision,
    GateReason,
    QuotaBucket,
    _resolve_now_utc,
    parse_quota_timestamp,
)

FREE_QUOTA_LIMITS: dict[str, int] = {
    "videos": 10,
    "images": 30,
    "conversions": 15,
}

ANONYMOUS_QUOTA_LIMITS: dict[str, int] = {
    "videos": 5,
    "images": 5,
    "conversions": 1,
}

PRO_QUOTA_LIMITS: dict[str, int] = {
    "videos": -1,
    "images": -1,
    "conversions": -1,
}

_ANONYMOUS_ALLOWED_THEMES: frozenset[str] = frozenset({"dark", "white"})
_ANONYMOUS_COMMON_CONVERTER_CATEGORIES: frozenset[str] = frozenset(
    {"all", "image", "video", "audio", "document"}
)
_QUALITY_HEIGHT_RE = re.compile(r"(\d{3,4})\s*p", re.IGNORECASE)


def parse_video_height(quality: str) -> int | None:
    """Extract numeric vertical resolution (e.g. 1080, 2160) from a quality label, or None for 'Best available'."""
    text = str(quality or "").strip().lower()
    if not text or "best" in text:
        return None
    if "8k" in text:
        return 4320
    if "4k" in text:
        return 2160
    if "2k" in text:
        return 1440
    match = _QUALITY_HEIGHT_RE.search(text)
    if match:
        return int(match.group(1))
    return None


def is_hd_or_higher_quality(quality: str) -> bool:
    """Return True if *quality* targets > 720p (1080p, 2K, 4K, 8K, or Best available)."""
    height = parse_video_height(quality)
    if height is None:
        return True
    return height > 720


def format_reset_countdown(
    resets_at: str | None,
    *,
    now: datetime | float | int | None = None,
) -> str:
    """Format an ISO-8601 reset timestamp into a concise ``Xh Ym`` countdown string.

    Never fabricates ``24h 0m`` when *resets_at* is missing or unparseable.
    """
    if not resets_at:
        return "up to 24h"
    dt = parse_quota_timestamp(resets_at)
    if dt is None:
        return "up to 24h"
    delta_s = int((dt - _resolve_now_utc(now)).total_seconds())
    if delta_s <= 0:
        return "soon"
    hours, rem = divmod(delta_s, 3600)
    mins = rem // 60
    if hours > 0:
        return f"{hours}h {mins}m"
    return f"{max(1, mins)}m"


def default_quota_buckets_for_tier(
    tier: AccountTier,
    existing: Mapping[str, QuotaBucket] | None = None,
    *,
    anon_used: Mapping[str, int] | None = None,
    anon_resets_at: Mapping[str, str | None] | None = None,
    now: datetime | float | int | None = None,
) -> dict[str, QuotaBucket]:
    """Return normalized, expiry-aware quota buckets for *tier*, filling defaults for missing rows."""
    if tier == AccountTier.PRO:
        return {
            name: QuotaBucket(bucket=name, used=0, limit=-1, remaining=-1, resets_at=None)
            for name in ("videos", "images", "conversions")
        }

    if tier == AccountTier.ANONYMOUS:
        used_map = anon_used or {}
        resets_map = anon_resets_at or {}
        out: dict[str, QuotaBucket] = {}
        for name, limit in ANONYMOUS_QUOTA_LIMITS.items():
            used = max(0, int(used_map.get(name, 0)))
            resets_at = resets_map.get(name) if used > 0 else None
            qb = QuotaBucket(
                bucket=name,
                used=used,
                limit=limit,
                remaining=max(0, limit - used),
                resets_at=resets_at,
            )
            out[name] = qb.normalized(default_limit=limit, now=now)
        return out

    out = {}
    src = existing or {}
    for name, limit in FREE_QUOTA_LIMITS.items():
        if name in src and src[name] is not None:
            qb = src[name].normalized(default_limit=limit, now=now)
            out[name] = QuotaBucket(
                bucket=name,
                used=qb.used,
                limit=qb.limit if qb.limit != 0 else limit,
                remaining=qb.remaining,
                resets_at=qb.resets_at,
            )
        else:
            out[name] = QuotaBucket(
                bucket=name,
                used=0,
                limit=limit,
                remaining=limit,
                resets_at=None,
            )
    return out


class EntitlementEngine:
    """Pure-Python evaluator for AMEBA Studio's 3-tier feature and rolling-quota policy."""

    def __init__(
        self,
        tier: AccountTier = AccountTier.ANONYMOUS,
        quotas: Mapping[str, QuotaBucket] | None = None,
        *,
        anon_used: Mapping[str, int] | None = None,
        anon_resets_at: Mapping[str, str | None] | None = None,
        now: datetime | float | int | None = None,
    ) -> None:
        self.tier = tier
        self.quotas = default_quota_buckets_for_tier(
            tier,
            quotas,
            anon_used=anon_used,
            anon_resets_at=anon_resets_at,
            now=now,
        )

    def effective_limits(self) -> dict[str, int]:
        """Return effective numeric caps for the active tier."""
        if self.tier == AccountTier.PRO:
            return {
                "max_concurrent_workers": 8,
                "max_saved_sessions": -1,
                "max_images_per_scan": -1,
                "max_video_height": -1,
                "max_converter_files": -1,
                "videos_limit": -1,
                "images_limit": -1,
                "conversions_limit": -1,
            }
        if self.tier == AccountTier.FREE:
            return {
                "max_concurrent_workers": 3,
                "max_saved_sessions": 2,
                "max_images_per_scan": -1,
                "max_video_height": -1,
                "max_converter_files": -1,
                "videos_limit": FREE_QUOTA_LIMITS["videos"],
                "images_limit": FREE_QUOTA_LIMITS["images"],
                "conversions_limit": FREE_QUOTA_LIMITS["conversions"],
            }
        return {
            "max_concurrent_workers": 1,
            "max_saved_sessions": 0,
            "max_images_per_scan": 5,
            "max_video_height": 720,
            "max_converter_files": 1,
            "videos_limit": ANONYMOUS_QUOTA_LIMITS["videos"],
            "images_limit": ANONYMOUS_QUOTA_LIMITS["images"],
            "conversions_limit": ANONYMOUS_QUOTA_LIMITS["conversions"],
        }

    def check_quota(
        self,
        bucket: str,
        amount: int = 1,
        *,
        now: datetime | float | int | None = None,
    ) -> GateDecision:
        """Check whether *amount* units can be consumed from *bucket*."""
        if self.tier == AccountTier.PRO:
            return GateDecision(allowed=True, reason=GateReason.ALLOWED, badge="")

        raw_qb = self.quotas.get(bucket)
        if raw_qb is None:
            return GateDecision(allowed=True, reason=GateReason.ALLOWED, badge="")
        default_limit = (
            ANONYMOUS_QUOTA_LIMITS.get(bucket)
            if self.tier == AccountTier.ANONYMOUS
            else FREE_QUOTA_LIMITS.get(bucket)
        )
        qb = raw_qb.normalized(default_limit=default_limit, now=now)
        self.quotas[bucket] = qb
        if qb.is_unlimited:
            return GateDecision(allowed=True, reason=GateReason.ALLOWED, badge="")

        needed = max(1, int(amount))
        if qb.remaining < needed:
            if self.tier == AccountTier.ANONYMOUS:
                return GateDecision(
                    allowed=False,
                    reason=GateReason.ACCOUNT_REQUIRED,
                    badge="account",
                    message=(
                        f"Guest limit of {qb.limit} {bucket}/24h reached. "
                        "Sign in with a free account to unlock higher daily quotas."
                    ),
                    resets_at=qb.resets_at,
                )
            countdown = format_reset_countdown(qb.resets_at, now=now)
            reset_phrase = f"Resets in {countdown}" if qb.resets_at else "Resets within 24h"
            if qb.remaining > 0:
                msg = (
                    f"Only {qb.remaining} of {qb.limit} daily {bucket} remaining (requested {needed}). "
                    f"{reset_phrase}, or upgrade to Pro for unlimited access."
                )
            else:
                msg = (
                    f"Free daily {bucket} quota ({qb.limit}/24h) reached. "
                    f"{reset_phrase}, or upgrade to Pro for unlimited access."
                )
            return GateDecision(
                allowed=False,
                reason=GateReason.QUOTA_EXHAUSTED,
                badge="lock",
                message=msg,
                resets_at=qb.resets_at,
            )
        return GateDecision(allowed=True, reason=GateReason.ALLOWED, badge="")

    def check_video_quality(self, quality: str) -> GateDecision:
        """Check whether *quality* (e.g. '720p', '1080p', '2160p (4K)', '4320p (8K)') is allowed."""
        if self.tier == AccountTier.PRO:
            return GateDecision(allowed=True, reason=GateReason.ALLOWED, badge="")

        if self.tier == AccountTier.ANONYMOUS:
            if is_hd_or_higher_quality(quality):
                return GateDecision(
                    allowed=False,
                    reason=GateReason.ACCOUNT_REQUIRED,
                    badge="account",
                    message="Sign in free to unlock 1080p, 2K, 4K, and 8K video downloads.",
                )
            return GateDecision(allowed=True, reason=GateReason.ALLOWED, badge="")

        # FREE tier: all resolutions allowed while video quota > 0; QUOTA_EXHAUSTED + "lock" when 0.
        quota_decision = self.check_quota("videos", 1)
        if not quota_decision.allowed:
            return quota_decision
        return GateDecision(allowed=True, reason=GateReason.ALLOWED, badge="")

    def check_concurrent_workers(self, workers: int) -> GateDecision:
        count = max(1, int(workers))
        if self.tier == AccountTier.PRO:
            return GateDecision(allowed=True, reason=GateReason.ALLOWED, badge="")
        if self.tier == AccountTier.ANONYMOUS:
            if count > 1:
                return GateDecision(
                    allowed=False,
                    reason=GateReason.ACCOUNT_REQUIRED,
                    badge="account",
                    message="Guest mode is limited to 1 concurrent worker. Sign in free for up to 3 workers.",
                )
            return GateDecision(allowed=True, reason=GateReason.ALLOWED, badge="")
        if count > 3:
            return GateDecision(
                allowed=False,
                reason=GateReason.PRO_REQUIRED,
                badge="pro",
                message="Free accounts support up to 3 concurrent workers. Upgrade to Pro for up to 8.",
            )
        return GateDecision(allowed=True, reason=GateReason.ALLOWED, badge="")

    def check_playlist_mode(self, single_only: bool, item_count: int = 1) -> GateDecision:
        if self.tier == AccountTier.PRO:
            return GateDecision(allowed=True, reason=GateReason.ALLOWED, badge="")
        if self.tier == AccountTier.ANONYMOUS and (not single_only or int(item_count) > 1):
            return GateDecision(
                allowed=False,
                reason=GateReason.ACCOUNT_REQUIRED,
                badge="account",
                message="Guest mode supports single videos only. Sign in free to download playlists.",
            )
        return GateDecision(allowed=True, reason=GateReason.ALLOWED, badge="")

    def check_video_download(
        self,
        quality: str,
        *,
        item_count: int = 1,
        single_only: bool = True,
        max_concurrent: int = 1,
    ) -> GateDecision:
        for check in (
            self.check_video_quality(quality),
            self.check_playlist_mode(single_only, item_count),
            self.check_concurrent_workers(max_concurrent),
            self.check_quota("videos", max(1, int(item_count))),
        ):
            if not check.allowed:
                return check
        return GateDecision(allowed=True, reason=GateReason.ALLOWED, badge="")

    def check_image_scan(self, min_resolution: str = "any") -> GateDecision:
        if self.tier == AccountTier.PRO:
            return GateDecision(allowed=True, reason=GateReason.ALLOWED, badge="")
        if self.tier == AccountTier.ANONYMOUS:
            try:
                min_px = int(str(min_resolution or "0").strip())
            except ValueError:
                min_px = 0
            if min_px > 1080:
                return GateDecision(
                    allowed=False,
                    reason=GateReason.ACCOUNT_REQUIRED,
                    badge="account",
                    message="Sign in free to scan and download raw images above 1080p.",
                )
            return GateDecision(allowed=True, reason=GateReason.ALLOWED, badge="")
        return self.check_quota("images", 1)

    def check_image_download(
        self,
        *,
        count: int = 1,
        strip_exif: bool = False,
        dedupe_sha256: bool = False,
        min_resolution: str = "any",
    ) -> GateDecision:
        if self.tier == AccountTier.PRO:
            return GateDecision(allowed=True, reason=GateReason.ALLOWED, badge="")
        if self.tier == AccountTier.ANONYMOUS:
            if strip_exif or dedupe_sha256:
                return GateDecision(
                    allowed=False,
                    reason=GateReason.ACCOUNT_REQUIRED,
                    badge="account",
                    message="Sign in free to unlock EXIF metadata stripping and SHA-256 deduplication.",
                )
            if int(count) > 5:
                return GateDecision(
                    allowed=False,
                    reason=GateReason.ACCOUNT_REQUIRED,
                    badge="account",
                    message="Guest mode is capped at 5 images per scan. Sign in free for 30/24h.",
                )
            scan_dec = self.check_image_scan(min_resolution)
            if not scan_dec.allowed:
                return scan_dec
            return self.check_quota("images", max(1, int(count)))
        return self.check_quota("images", max(1, int(count)))

    def check_converter(
        self,
        *,
        file_count: int = 1,
        category: str = "Image",
        device_id: str = "cpu",
    ) -> GateDecision:
        if self.tier == AccountTier.PRO:
            return GateDecision(allowed=True, reason=GateReason.ALLOWED, badge="")
        if self.tier == AccountTier.ANONYMOUS:
            if int(file_count) > 1:
                return GateDecision(
                    allowed=False,
                    reason=GateReason.ACCOUNT_REQUIRED,
                    badge="account",
                    message="Guest mode converts 1 file at a time. Sign in free for batch conversion.",
                )
            clean_dev = str(device_id or "cpu").strip().lower()
            if clean_dev not in ("cpu", "auto", ""):
                return GateDecision(
                    allowed=False,
                    reason=GateReason.ACCOUNT_REQUIRED,
                    badge="account",
                    message="GPU-accelerated conversion requires a free account.",
                )
            clean_cat = str(category or "all").strip().lower()
            if clean_cat not in _ANONYMOUS_COMMON_CONVERTER_CATEGORIES:
                return GateDecision(
                    allowed=False,
                    reason=GateReason.ACCOUNT_REQUIRED,
                    badge="account",
                    message="Full 14-category format conversion requires a free account.",
                )
            return self.check_quota("conversions", 1)
        return self.check_quota("conversions", max(1, int(file_count)))

    def check_saved_session_create(self, existing_count: int) -> GateDecision:
        if self.tier == AccountTier.PRO:
            return GateDecision(allowed=True, reason=GateReason.ALLOWED, badge="")
        if self.tier == AccountTier.ANONYMOUS:
            return GateDecision(
                allowed=False,
                reason=GateReason.ACCOUNT_REQUIRED,
                badge="account",
                message="Sign in free to save authenticated site sessions (up to 2 on Free, unlimited on Pro).",
            )
        if int(existing_count) >= 2:
            return GateDecision(
                allowed=False,
                reason=GateReason.PRO_REQUIRED,
                badge="pro",
                message="Free accounts can store up to 2 site sessions. Upgrade to Pro for unlimited sessions.",
            )
        return GateDecision(allowed=True, reason=GateReason.ALLOWED, badge="")

    def check_theme(self, theme_name_or_custom: str) -> GateDecision:
        if self.tier == AccountTier.PRO:
            return GateDecision(allowed=True, reason=GateReason.ALLOWED, badge="")
        clean = str(theme_name_or_custom or "").strip().lower()
        if clean == "custom":
            return GateDecision(
                allowed=False,
                reason=GateReason.PRO_REQUIRED,
                badge="pro",
                message="The Custom Theme Editor is a Pro feature. Upgrade to Pro to customize every color token.",
            )
        if self.tier == AccountTier.ANONYMOUS and clean not in _ANONYMOUS_ALLOWED_THEMES:
            return GateDecision(
                allowed=False,
                reason=GateReason.ACCOUNT_REQUIRED,
                badge="account",
                message="Sign in free to unlock all 10 built-in themes.",
            )
        return GateDecision(allowed=True, reason=GateReason.ALLOWED, badge="")

    def check_feature(self, feature_name: str, *, count: int = 0) -> GateDecision:
        """Evaluate named feature gates such as sessions, creator_presets, sponsorblock, trimming, recovery_report."""
        name = str(feature_name or "").strip().lower()
        if name == "private_mode":
            return GateDecision(allowed=True, reason=GateReason.ALLOWED, badge="")
        if name.startswith("theme:"):
            return self.check_theme(name.split(":", 1)[1])
        if name == "custom_theme":
            return self.check_theme("custom")
        if name == "sessions":
            return self.check_saved_session_create(count)
        if name in ("unlimited_sessions", "unlimited_playlists"):
            if self.tier == AccountTier.PRO:
                return GateDecision(allowed=True, reason=GateReason.ALLOWED, badge="")
            label = (
                "Unlimited site sessions"
                if name == "unlimited_sessions"
                else "Unlimited playlists"
            )
            return GateDecision(
                allowed=False,
                reason=GateReason.PRO_REQUIRED,
                badge="pro",
                message=f"{label} require Pro.",
            )
        if self.tier == AccountTier.PRO:
            return GateDecision(allowed=True, reason=GateReason.ALLOWED, badge="")
        if self.tier == AccountTier.ANONYMOUS:
            labels = {
                "creator_presets": "Creator Presets",
                "sponsorblock": "SponsorBlock chapter marking and segment removal",
                "trimming": "Video timestamp trimming",
                "recovery_report": "Batch Recovery Report",
                "exif_strip": "EXIF & GPS metadata stripping",
                "sha256_dedupe": "SHA-256 deduplication",
                "gpu_converter": "GPU-accelerated conversion",
                "full_converter_graph": "Full 14-category conversion graph",
                "playlist": "Playlist & batch downloading",
            }
            desc = labels.get(name, name.replace("_", " ").title())
            return GateDecision(
                allowed=False,
                reason=GateReason.ACCOUNT_REQUIRED,
                badge="account",
                message=f"Sign in free to unlock {desc}.",
            )
        return GateDecision(allowed=True, reason=GateReason.ALLOWED, badge="")


__all__ = [
    "ANONYMOUS_QUOTA_LIMITS",
    "FREE_QUOTA_LIMITS",
    "PRO_QUOTA_LIMITS",
    "EntitlementEngine",
    "default_quota_buckets_for_tier",
    "format_reset_countdown",
    "is_hd_or_higher_quality",
    "parse_video_height",
]
