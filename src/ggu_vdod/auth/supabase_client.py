"""Async-safe synchronous httpx REST client for Supabase GoTrue, Profiles, and Quotas.

Headless module: never imports PySide6.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx

from .entitlements import FREE_QUOTA_LIMITS
from .models import AuthSession, QuotaBucket, UserProfile, parse_quota_timestamp

_USAGE_COUNTER_KEYS = frozenset(
    {"used", "used_count", "count", "usage_count", "usage", "remaining", "remaining_count"}
)

logger = logging.getLogger(__name__)

_TRANSIENT_EXCEPTIONS = (
    httpx.ConnectError,
    httpx.ReadTimeout,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.RemoteProtocolError,
)


class SupabaseAuthError(Exception):
    """Structured error returned by Supabase GoTrue or PostgREST."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_code: str = "",
        is_auth_invalid: bool = False,
        is_transient: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.is_auth_invalid = is_auth_invalid
        self.is_transient = is_transient


def _extract_error_info(response: httpx.Response) -> tuple[str, str]:
    try:
        data = response.json()
    except Exception:
        data = None
    if isinstance(data, dict):
        code = str(
            data.get("error_code")
            or data.get("code")
            or data.get("error")
            or ""
        ).strip()
        msg = str(
            data.get("error_description")
            or data.get("msg")
            or data.get("message")
            or data.get("error")
            or ""
        ).strip()
        return code, msg or f"HTTP {response.status_code}"
    text = (response.text or "").strip()
    return "", text[:240] if text else f"HTTP {response.status_code}"


def _parse_session_response(data: dict[str, Any], *, fallback_provider: str = "email") -> AuthSession:
    access_token = str(data.get("access_token") or "")
    refresh_token = str(data.get("refresh_token") or "")
    now = int(time.time())
    expires_at = data.get("expires_at")
    if expires_at is not None:
        resolved_exp = int(expires_at)
    else:
        expires_in = int(data.get("expires_in") or 3600)
        resolved_exp = now + max(1, expires_in)

    user = data.get("user") if isinstance(data.get("user"), dict) else {}
    user_id = str(user.get("id") or data.get("user_id") or "")
    email = str(user.get("email") or data.get("email") or "")
    app_meta = user.get("app_metadata") if isinstance(user.get("app_metadata"), dict) else {}
    provider = str(app_meta.get("provider") or data.get("provider") or fallback_provider or "email")

    if not access_token or not user_id:
        raise SupabaseAuthError("Supabase response did not include an active session.")

    return AuthSession(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=resolved_exp,
        user_id=user_id,
        email=email,
        provider=provider,
        last_verified_at=now,
    )


class SupabaseClient:
    """Thin httpx REST client for Supabase GoTrue OAuth/OTP, profiles, and rolling quotas."""

    def __init__(
        self,
        url: str,
        anon_key: str,
        *,
        client: httpx.Client | None = None,
        max_retries: int = 2,
        retry_backoff: float = 0.2,
    ) -> None:
        self.url = str(url or "").strip().rstrip("/")
        self.anon_key = str(anon_key or "").strip()
        if not self.url or not self.anon_key:
            raise ValueError("Supabase URL and anon key must be non-empty")
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=15.0)
        self._max_retries = max(0, int(max_retries))
        self._retry_backoff = max(0.0, float(retry_backoff))

    def close(self) -> None:
        if self._owns_client:
            try:
                self._client.close()
            except Exception:
                pass

    def _base_headers(
        self,
        *,
        access_token: str | None = None,
        extra: dict[str, str] | None = None,
    ) -> dict[str, str]:
        headers = {
            "apikey": self.anon_key,
            "Content-Type": "application/json",
        }
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"
        if extra:
            headers.update(extra)
        return headers

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        access_token: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        full_url = f"{self.url}{path}"
        headers = self._base_headers(access_token=access_token, extra=extra_headers)
        last_exc: Exception | None = None

        for attempt in range(self._max_retries + 1):
            try:
                response = self._client.request(
                    method,
                    full_url,
                    headers=headers,
                    json=json_body,
                )
                return response
            except _TRANSIENT_EXCEPTIONS as exc:
                last_exc = exc
                if attempt < self._max_retries and self._retry_backoff > 0:
                    time.sleep(self._retry_backoff * (attempt + 1))

        raise SupabaseAuthError(
            f"Network error contacting Supabase: {last_exc}",
            is_transient=True,
        ) from last_exc

    @staticmethod
    def _raise_for_response(response: httpx.Response, *, is_rest: bool = False) -> None:
        if 200 <= response.status_code < 300:
            return
        code, msg = _extract_error_info(response)
        lowered = f"{code} {msg}".lower()
        is_rls_permission_error = is_rest and response.status_code == 403 and (
            code == "42501"
            or "row-level security" in lowered
            or "permission denied" in lowered
            or "insufficient_privilege" in lowered
        )
        is_invalid = (
            response.status_code == 401
            or (response.status_code == 403 and not is_rls_permission_error)
            or (
                response.status_code == 400
                and any(tok in lowered for tok in ("invalid_grant", "refresh_token_not_found", "invalid token"))
            )
        )
        raise SupabaseAuthError(
            msg,
            status_code=response.status_code,
            error_code=code,
            is_auth_invalid=is_invalid,
        )

    def exchange_pkce_code(self, auth_code: str, code_verifier: str) -> AuthSession:
        response = self._request(
            "POST",
            "/auth/v1/token?grant_type=pkce",
            json_body={
                "auth_code": str(auth_code).strip(),
                "code_verifier": str(code_verifier).strip(),
            },
        )
        self._raise_for_response(response)
        return _parse_session_response(response.json(), fallback_provider="oauth")

    def send_email_otp(self, email: str) -> None:
        clean_email = str(email or "").strip()
        if not clean_email or "@" not in clean_email:
            raise SupabaseAuthError("Enter a valid email address.")
        response = self._request(
            "POST",
            "/auth/v1/otp",
            json_body={"email": clean_email, "create_user": True},
        )
        self._raise_for_response(response)

    def verify_email_otp(self, email: str, token: str) -> AuthSession:
        clean_email = str(email or "").strip()
        clean_token = str(token or "").strip()
        if not clean_email or not clean_token:
            raise SupabaseAuthError("Email and 6-digit verification code are required.")
        response = self._request(
            "POST",
            "/auth/v1/verify",
            json_body={"email": clean_email, "token": clean_token, "type": "email"},
        )
        self._raise_for_response(response)
        return _parse_session_response(response.json(), fallback_provider="email")

    def refresh_session(self, refresh_token: str) -> AuthSession:
        clean_refresh = str(refresh_token or "").strip()
        if not clean_refresh:
            raise SupabaseAuthError("Missing refresh token.", status_code=401, is_auth_invalid=True)
        response = self._request(
            "POST",
            "/auth/v1/token?grant_type=refresh_token",
            json_body={"refresh_token": clean_refresh},
        )
        self._raise_for_response(response)
        return _parse_session_response(response.json(), fallback_provider="refresh")

    def fetch_profile(self, session: AuthSession) -> UserProfile:
        response = self._request(
            "GET",
            f"/rest/v1/profiles?id=eq.{session.user_id}&select=*",
            access_token=session.access_token,
        )
        self._raise_for_response(response, is_rest=True)
        rows = response.json()
        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
            row = dict(rows[0])
            row.setdefault("id", session.user_id)
            row.setdefault("email", session.email)
            return UserProfile.from_dict(row)
        if isinstance(rows, dict):
            row = dict(rows)
            row.setdefault("id", session.user_id)
            row.setdefault("email", session.email)
            return UserProfile.from_dict(row)
        return UserProfile.from_dict({"id": session.user_id, "email": session.email})

    def update_display_name(self, session: AuthSession, display_name: str) -> UserProfile:
        clean_name = str(display_name or "").strip()
        if not clean_name:
            raise ValueError("Display name cannot be empty")
        response = self._request(
            "PATCH",
            f"/rest/v1/profiles?id=eq.{session.user_id}",
            access_token=session.access_token,
            extra_headers={"Prefer": "return=representation"},
            json_body={"display_name": clean_name},
        )
        self._raise_for_response(response, is_rest=True)
        rows = response.json()
        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
            row = dict(rows[0])
            row.setdefault("id", session.user_id)
            row.setdefault("email", session.email)
            return UserProfile.from_dict(row)
        return UserProfile.from_dict(
            {"id": session.user_id, "email": session.email, "display_name": clean_name}
        )

    def fetch_quotas(
        self,
        session: AuthSession,
        *,
        now: Any = None,
    ) -> dict[str, QuotaBucket]:
        response = self._request(
            "GET",
            f"/rest/v1/usage_quotas?user_id=eq.{session.user_id}&select=*",
            access_token=session.access_token,
        )
        self._raise_for_response(response, is_rest=True)
        rows = response.json()
        items: list[dict[str, Any]] = []
        if isinstance(rows, list):
            items = [item for item in rows if isinstance(item, dict)]
        elif isinstance(rows, dict):
            items = [rows]

        result: dict[str, QuotaBucket] = {}
        for item in items:
            raw_bucket = str(
                item.get("bucket")
                or item.get("bucket_name")
                or item.get("quota_bucket")
                or item.get("name")
                or ""
            ).strip()
            default_limit = FREE_QUOTA_LIMITS.get(raw_bucket)
            qb = QuotaBucket.from_dict(
                item,
                default_bucket=raw_bucket,
                default_limit=default_limit,
                now=now,
                expire_if_past=True,
            )
            if not qb.bucket:
                continue
            prev = result.get(qb.bucket)
            if prev is None:
                result[qb.bucket] = qb
            else:
                # Prefer an active rolling window over an expired one; among active rows prefer the newest window.
                prev_dt = parse_quota_timestamp(prev.resets_at)
                cur_dt = parse_quota_timestamp(qb.resets_at)
                if cur_dt is not None and (prev_dt is None or cur_dt > prev_dt):
                    result[qb.bucket] = qb
                elif prev_dt is None and cur_dt is None and qb.used > prev.used:
                    result[qb.bucket] = qb
        return result

    def consume_quota(
        self,
        session: AuthSession,
        bucket: str,
        amount: int = 1,
        limit: int = 10,
        window_hours: int = 24,
    ) -> QuotaBucket:
        bucket_name = str(bucket).strip()
        amt = max(1, int(amount))
        lim = int(limit)
        win_hrs = max(1, int(window_hours))

        candidate_payloads = (
            {
                "bucket": bucket_name,
                "amount": amt,
                "limit": lim,
                "window_hours": win_hrs,
            },
            {
                "p_bucket": bucket_name,
                "p_amount": amt,
                "p_limit": lim,
                "p_window_hours": win_hrs,
            },
            {
                "p_bucket": bucket_name,
                "p_amount": amt,
            },
            {
                "bucket": bucket_name,
                "amount": amt,
            },
        )

        response = self._request(
            "POST",
            "/rest/v1/rpc/consume_quota",
            access_token=session.access_token,
            json_body=candidate_payloads[0],
        )
        for fallback_payload in candidate_payloads[1:]:
            if response.status_code != 404:
                break
            code, msg = _extract_error_info(response)
            if code != "PGRST202" and "pgrst202" not in msg.lower():
                break
            response = self._request(
                "POST",
                "/rest/v1/rpc/consume_quota",
                access_token=session.access_token,
                json_body=fallback_payload,
            )

        self._raise_for_response(response, is_rest=True)
        data = response.json()

        row: dict[str, Any] = {}
        if isinstance(data, list):
            dict_rows = [item for item in data if isinstance(item, dict)]
            for candidate in dict_rows:
                cand_bucket = str(
                    candidate.get("bucket")
                    or candidate.get("bucket_name")
                    or candidate.get("quota_bucket")
                    or ""
                ).strip()
                if cand_bucket == bucket_name:
                    row = candidate
                    break
            if not row and dict_rows:
                row = dict_rows[0]
        elif isinstance(data, dict):
            row = data
            if not (_USAGE_COUNTER_KEYS & set(row.keys())) and isinstance(row.get("data"), dict):
                row = row["data"]

        has_counters = any(k in row and row[k] is not None for k in _USAGE_COUNTER_KEYS)
        if not has_counters:
            explicitly_denied = data is False or (isinstance(row, dict) and row.get("allowed") is False)
            if explicitly_denied:
                parsed_meta = QuotaBucket.from_dict(
                    row,
                    default_bucket=bucket_name,
                    default_limit=lim,
                    window_hours=win_hrs,
                )
                return QuotaBucket(
                    bucket=bucket_name,
                    used=max(0, lim),
                    limit=lim,
                    remaining=0,
                    resets_at=parsed_meta.resets_at,
                )
            raise SupabaseAuthError(
                "consume_quota RPC returned no usage counters.",
                error_code="INCOMPLETE_QUOTA_PAYLOAD",
                is_transient=True,
            )

        return QuotaBucket.from_dict(
            row,
            default_bucket=bucket_name,
            default_limit=lim,
            window_hours=win_hrs,
        )

    def sign_out(self, access_token: str) -> None:
        if not access_token:
            return
        try:
            self._request(
                "POST",
                "/auth/v1/logout",
                access_token=access_token,
            )
        except Exception as exc:
            logger.debug("Best-effort Supabase sign_out skipped: %s", exc)


__all__ = ["SupabaseAuthError", "SupabaseClient"]
