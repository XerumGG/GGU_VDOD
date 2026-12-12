"""Authentication, encrypted credential storage, AMEBA Studio user auth, and tier entitlements."""

from __future__ import annotations

from .entitlements import EntitlementEngine
from .models import (
    AccountTier,
    AuthSession,
    AuthState,
    GateDecision,
    GateReason,
    QuotaBucket,
    QuotaSnapshot,
    UserProfile,
)
from .service import AuthService, get_auth_service, reset_auth_service_for_tests

__all__ = [
    "AccountTier",
    "AuthService",
    "AuthSession",
    "AuthState",
    "EntitlementEngine",
    "GateDecision",
    "GateReason",
    "QuotaBucket",
    "QuotaSnapshot",
    "UserProfile",
    "get_auth_service",
    "reset_auth_service_for_tests",
]
