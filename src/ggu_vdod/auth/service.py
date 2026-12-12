"""High-level AuthService orchestrating startup restore, silent refresh, 7-day offline grace, and Qt signal bridge.

Headless module: never imports PySide6 at module load.
"""

from __future__ import annotations

import json
import logging
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..config.ameba import AmebaSupabaseConfig, get_supabase_config
from ..config.paths import get_config_dir
from .entitlements import (
    ANONYMOUS_QUOTA_LIMITS,
    FREE_QUOTA_LIMITS,
    EntitlementEngine,
    default_quota_buckets_for_tier,
)
from .models import (
    AccountTier,
    AuthSession,
    AuthState,
    QuotaBucket,
    QuotaSnapshot,
    UserProfile,
)
from .pkce_loopback import run_pkce_oauth_flow
from .supabase_client import SupabaseAuthError, SupabaseClient
from .token_store import TokenStore

logger = logging.getLogger(__name__)

OFFLINE_GRACE_SECONDS = 7 * 86400
_ANON_QUOTA_FILENAME = "anon_quota.json"


class _SignalFallback:
    """Pure-Python thread-safe signal fallback when PySide6.QtCore is not loaded."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._callbacks: list[Any] = []

    def connect(self, callback: Any) -> None:
        with self._lock:
            if callback not in self._callbacks:
                self._callbacks.append(callback)

    def disconnect(self, callback: Any = None) -> None:
        with self._lock:
            if callback is None:
                self._callbacks.clear()
            elif callback in self._callbacks:
                self._callbacks.remove(callback)

    def emit(self, *args: Any) -> None:
        with self._lock:
            callbacks = list(self._callbacks)
        for cb in callbacks:
            try:
                cb(*args)
            except TypeError:
                cb()

    def drain_callbacks(self) -> list[Any]:
        with self._lock:
            callbacks = list(self._callbacks)
            self._callbacks.clear()
            return callbacks


_QT_BRIDGE_CLS: type | None = None


def _create_qt_signal_bridge(qt_core: Any) -> Any:
    global _QT_BRIDGE_CLS
    if _QT_BRIDGE_CLS is None:
        qobject_cls = qt_core.QObject
        signal_fn = qt_core.Signal

        class _AuthSignalBridge(qobject_cls):
            auth_state_changed = signal_fn(object)
            profile_updated = signal_fn(object)
            quotas_updated = signal_fn(object)
            session_expired = signal_fn(str)

        _QT_BRIDGE_CLS = _AuthSignalBridge
    return _QT_BRIDGE_CLS()


def _is_private_mode() -> bool:
    try:
        from ..core.cache_policy import get_cache_policy

        return bool(get_cache_policy().is_private())
    except Exception:
        return False


class AuthService:
    """Central authority for AMEBA Studio authentication, 7-day offline grace, and entitlements."""

    def __init__(
        self,
        *,
        config: AmebaSupabaseConfig | None = None,
        client: SupabaseClient | None = None,
        token_store: TokenStore | None = None,
        unlocked_test_mode: bool = False,
    ) -> None:
        self._lock = threading.RLock()
        self._config_override = config
        self._client_override = client
        self._token_store = token_store or TokenStore()
        self._unlocked_test_mode = bool(unlocked_test_mode)

        self._state: AuthState = (
            AuthState.SIGNED_IN if self._unlocked_test_mode else AuthState.SIGNED_OUT
        )
        self._session: AuthSession | None = None
        self._profile: UserProfile | None = (
            UserProfile(
                id="test-user",
                email="test@ameba.local",
                display_name="User",
                plan_tier="pro",
                subscription_status="active",
            )
            if self._unlocked_test_mode
            else None
        )
        self._quotas: dict[str, QuotaBucket] = {}
        self._anon_timestamps: dict[str, list[int]] = {}
        self._refresh_thread: threading.Thread | None = None
        self._session_created_in_private: bool = False

        self._fallback_signals = {
            "auth_state_changed": _SignalFallback(),
            "profile_updated": _SignalFallback(),
            "quotas_updated": _SignalFallback(),
            "session_expired": _SignalFallback(),
        }
        self._qt_bridge: Any = None
        self._cache_policy_hooked = False
        self._hook_cache_policy()

    def _hook_cache_policy(self) -> None:
        if self._cache_policy_hooked:
            return
        try:
            from ..core.cache_policy import CacheMode, get_cache_policy

            policy = get_cache_policy()
            policy.mode_changed.connect(self._on_cache_mode_changed)
            self._cache_policy_hooked = True
            self._cache_mode_enum = CacheMode
        except Exception:
            self._cache_mode_enum = None

    def _on_cache_mode_changed(self, mode: Any) -> None:
        is_private = (
            mode == self._cache_mode_enum.PRIVATE
            if self._cache_mode_enum is not None
            else str(mode).strip().lower().endswith("private")
        )
        if not is_private:
            self.clear_private_session_state()

    def _get_bridge(self) -> Any | None:
        with self._lock:
            if self._qt_bridge is not None:
                return self._qt_bridge
            qt_core = sys.modules.get("PySide6.QtCore")
            if qt_core is not None:
                try:
                    bridge = _create_qt_signal_bridge(qt_core)
                    for name, fb in self._fallback_signals.items():
                        sig = getattr(bridge, name)
                        for cb in fb.drain_callbacks():
                            sig.connect(cb)
                    self._qt_bridge = bridge
                    return bridge
                except Exception:
                    return None
            return None

    def _signal(self, name: str) -> Any:
        bridge = self._get_bridge()
        if bridge is not None:
            return getattr(bridge, name)
        return self._fallback_signals[name]

    @property
    def auth_state_changed(self) -> Any:
        return self._signal("auth_state_changed")

    @property
    def profile_updated(self) -> Any:
        return self._signal("profile_updated")

    @property
    def quotas_updated(self) -> Any:
        return self._signal("quotas_updated")

    @property
    def session_expired(self) -> Any:
        return self._signal("session_expired")

    def _emit(self, name: str, arg: Any) -> None:
        with self._lock:
            qt_bridge = self._qt_bridge
            fallback = self._fallback_signals[name]
        if qt_bridge is not None:
            try:
                getattr(qt_bridge, name).emit(arg)
            except RuntimeError:
                pass
        fallback.emit(arg)

    def _resolve_client(self) -> SupabaseClient | None:
        if self._client_override is not None:
            return self._client_override
        cfg = self._config_override if self._config_override is not None else get_supabase_config()
        if cfg is None:
            return None
        return SupabaseClient(cfg.url, cfg.anon_key)

    def _resolve_supabase_url(self) -> str:
        if self._config_override is not None:
            return self._config_override.url
        cfg = get_supabase_config()
        return cfg.url if cfg is not None else ""

    @property
    def state(self) -> AuthState:
        with self._lock:
            return self._state

    @property
    def session(self) -> AuthSession | None:
        with self._lock:
            return self._session

    @property
    def profile(self) -> UserProfile | None:
        with self._lock:
            return self._profile

    @property
    def tier(self) -> AccountTier:
        with self._lock:
            if self._unlocked_test_mode:
                return AccountTier.PRO
            if self._state in (AuthState.SIGNED_OUT, AuthState.SIGNING_IN, AuthState.GUEST):
                return AccountTier.ANONYMOUS
            if self._profile is not None:
                return self._profile.resolved_tier()
            if self._session is not None:
                return AccountTier.FREE
            return AccountTier.ANONYMOUS

    @property
    def quotas(self) -> dict[str, QuotaBucket]:
        with self._lock:
            return default_quota_buckets_for_tier(
                self.tier,
                self._quotas,
                anon_used=self._anon_used_counts(),
            )

    @property
    def quota_snapshot(self) -> QuotaSnapshot:
        return QuotaSnapshot(buckets=self.quotas, fetched_at=int(time.time()))

    @property
    def entitlements(self) -> EntitlementEngine:
        with self._lock:
            return EntitlementEngine(
                tier=self.tier,
                quotas=self._quotas,
                anon_used=self._anon_used_counts(),
            )

    def _anon_quota_path(self) -> Path:
        return Path(get_config_dir()) / _ANON_QUOTA_FILENAME

    def _load_anon_timestamps(self) -> None:
        if _is_private_mode():
            return
        path = self._anon_quota_path()
        if not path.is_file():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cutoff = int(time.time()) - 86400
                for k, v in data.items():
                    if isinstance(v, list):
                        self._anon_timestamps[str(k)] = [
                            int(ts) for ts in v if isinstance(ts, (int, float)) and int(ts) > cutoff
                        ]
        except Exception:
            pass

    def _save_anon_timestamps(self) -> None:
        if _is_private_mode():
            return
        path = self._anon_quota_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(self._anon_timestamps), encoding="utf-8")
        except OSError:
            pass

    def _anon_used_counts(self, *, now: int | None = None) -> dict[str, int]:
        cutoff = (int(time.time()) if now is None else int(now)) - 86400
        counts: dict[str, int] = {}
        for bucket in ANONYMOUS_QUOTA_LIMITS:
            raw = self._anon_timestamps.get(bucket, [])
            active = [ts for ts in raw if ts > cutoff]
            self._anon_timestamps[bucket] = active
            counts[bucket] = len(active)
        return counts

    def try_restore_session(
        self,
        *,
        now: int | None = None,
        refresh_in_background: bool = True,
    ) -> AuthState:
        """Synchronously inspect encrypted DPAPI vault (<150ms) and determine initial AuthState."""
        with self._lock:
            if self._unlocked_test_mode:
                self._state = AuthState.SIGNED_IN
                return self._state

            self._load_anon_timestamps()
            loaded = self._token_store.load()
            if loaded is None:
                self._session = None
                self._profile = None
                self._quotas = {}
                self._state = AuthState.SIGNED_OUT
                return self._state

            session, profile, quotas = loaded
            current = int(time.time()) if now is None else int(now)

            if not session.is_expired(now=current):
                self._session = session
                self._profile = profile or UserProfile.from_dict(
                    {"id": session.user_id, "email": session.email}
                )
                self._quotas = dict(quotas or {})
                self._session_created_in_private = _is_private_mode() and not self._token_store.get_vault_path().is_file()
                self._state = AuthState.SIGNED_IN
                if refresh_in_background:
                    self._start_background_refresh(refresh_token_first=False)
                return self._state

            # Access token expired: check 7-day offline grace window.
            age_since_verified = current - int(session.last_verified_at or 0)
            if session.refresh_token and 0 <= age_since_verified <= OFFLINE_GRACE_SECONDS:
                self._session = session
                self._profile = profile or UserProfile.from_dict(
                    {"id": session.user_id, "email": session.email}
                )
                self._quotas = dict(quotas or {})
                self._session_created_in_private = _is_private_mode() and not self._token_store.get_vault_path().is_file()
                self._state = AuthState.OFFLINE_GRACE
                if refresh_in_background:
                    self._start_background_refresh(refresh_token_first=True)
                return self._state

            # Grace period exceeded or no refresh token.
            self._token_store.delete()
            self._session = None
            self._profile = None
            self._quotas = {}
            self._session_created_in_private = False
            self._state = AuthState.SIGNED_OUT
            return self._state

    def _start_background_refresh(self, *, refresh_token_first: bool) -> None:
        thread = threading.Thread(
            target=self._background_refresh_worker,
            kwargs={"refresh_token_first": refresh_token_first},
            name="ameba-auth-refresh",
            daemon=True,
        )
        self._refresh_thread = thread
        thread.start()

    def _background_refresh_worker(self, *, refresh_token_first: bool) -> None:
        try:
            self.perform_silent_refresh(refresh_token_first=refresh_token_first)
        except Exception as exc:
            logger.debug("Background auth refresh error: %s", exc)

    def perform_silent_refresh(self, *, refresh_token_first: bool = True) -> AuthState:
        """Synchronously attempt silent token refresh + profile/quota sync.

        Returns the resulting :class:`AuthState`. If refresh fails with 401/invalid_grant,
        clears local vault, moves to ``SIGNED_OUT``, and emits ``session_expired``.
        """
        client = self._resolve_client()
        if client is None:
            return self.state

        with self._lock:
            current_session = self._session
        if current_session is None:
            return AuthState.SIGNED_OUT

        try:
            active_session = current_session
            if refresh_token_first or current_session.is_expired():
                if not current_session.refresh_token:
                    raise SupabaseAuthError(
                        "Missing refresh token.", status_code=401, is_auth_invalid=True
                    )
                active_session = client.refresh_session(current_session.refresh_token)
                if not active_session.refresh_token:
                    active_session.refresh_token = current_session.refresh_token

            profile: UserProfile | None = self._profile
            quotas: dict[str, QuotaBucket] = dict(self._quotas)
            try:
                profile = client.fetch_profile(active_session)
            except SupabaseAuthError as exc:
                if exc.is_auth_invalid:
                    raise
                logger.debug("Profile sync skipped during refresh: %s", exc)
            try:
                quotas = client.fetch_quotas(active_session)
            except SupabaseAuthError as exc:
                if exc.is_auth_invalid:
                    raise
                logger.debug("Quota sync skipped during refresh: %s", exc)

            with self._lock:
                self._session = active_session
                if profile is not None:
                    self._profile = profile
                self._quotas = quotas
                self._state = AuthState.SIGNED_IN
                self._token_store.save(active_session, self._profile, self._quotas)

            self._emit("auth_state_changed", AuthState.SIGNED_IN)
            self._emit("profile_updated", self._profile)
            self._emit("quotas_updated", self.quotas)
            return AuthState.SIGNED_IN
        except SupabaseAuthError as exc:
            if exc.is_auth_invalid:
                logger.info("Stored session revoked or expired (%s); returning to sign-in.", exc)
                with self._lock:
                    self._token_store.delete()
                    self._session = None
                    self._profile = None
                    self._quotas = {}
                    self._session_created_in_private = False
                    self._state = AuthState.SIGNED_OUT
                self._emit("session_expired", str(exc))
                self._emit("auth_state_changed", AuthState.SIGNED_OUT)
                return AuthState.SIGNED_OUT
            logger.debug("Silent refresh deferred due to transient error: %s", exc)
            return self.state
        finally:
            if self._client_override is None:
                client.close()

    def enter_guest_mode(self) -> AuthState:
        """Enter Desktop Anonymous / Guest mode (<=720p, 5 videos/24h)."""
        with self._lock:
            self._unlocked_test_mode = False
            self._session = None
            self._profile = None
            self._quotas = {}
            self._session_created_in_private = False
            self._load_anon_timestamps()
            self._state = AuthState.GUEST
        self._emit("auth_state_changed", AuthState.GUEST)
        self._emit("profile_updated", None)
        self._emit("quotas_updated", self.quotas)
        return AuthState.GUEST

    def _complete_login(self, session: AuthSession, client: SupabaseClient) -> AuthState:
        profile: UserProfile | None = None
        quotas: dict[str, QuotaBucket] = {}
        try:
            profile = client.fetch_profile(session)
        except Exception as exc:
            logger.debug("Post-login profile fetch fallback: %s", exc)
            profile = UserProfile.from_dict({"id": session.user_id, "email": session.email})
        try:
            quotas = client.fetch_quotas(session)
        except Exception as exc:
            logger.debug("Post-login quota fetch fallback: %s", exc)

        with self._lock:
            self._unlocked_test_mode = False
            self._session = session
            self._profile = profile
            self._quotas = quotas
            self._session_created_in_private = _is_private_mode()
            self._state = AuthState.SIGNED_IN
            self._token_store.save(session, profile, quotas)

        self._emit("auth_state_changed", AuthState.SIGNED_IN)
        self._emit("profile_updated", profile)
        self._emit("quotas_updated", self.quotas)
        return AuthState.SIGNED_IN

    def start_oauth_pkce(
        self,
        provider: str,
        *,
        timeout: float = 120.0,
        cancel_event: threading.Event | None = None,
        open_browser_fn: Callable[[str], bool] | None = None,
    ) -> AuthState:
        """Run RFC 8252 browser PKCE flow and exchange the code for a verified Supabase session."""
        supabase_url = self._resolve_supabase_url()
        client = self._resolve_client()
        if not supabase_url or client is None:
            raise SupabaseAuthError(
                "Supabase credentials are not configured (AMEBA_SUPABASE_URL / AMEBA_SUPABASE_ANON_KEY)."
            )

        with self._lock:
            prev_state = self._state
            self._state = AuthState.SIGNING_IN
        self._emit("auth_state_changed", AuthState.SIGNING_IN)

        try:
            auth_code, verifier = run_pkce_oauth_flow(
                supabase_url=supabase_url,
                provider=provider,
                timeout=timeout,
                cancel_event=cancel_event,
                open_browser_fn=open_browser_fn,
            )
            session = client.exchange_pkce_code(auth_code, verifier)
            if not session.provider or session.provider == "oauth":
                session.provider = str(provider).strip().lower()
            return self._complete_login(session, client)
        except Exception:
            with self._lock:
                self._state = prev_state
            self._emit("auth_state_changed", prev_state)
            raise
        finally:
            if self._client_override is None:
                client.close()

    def send_email_otp(self, email: str) -> None:
        client = self._resolve_client()
        if client is None:
            raise SupabaseAuthError("Supabase credentials are not configured.")
        try:
            client.send_email_otp(email)
        finally:
            if self._client_override is None:
                client.close()

    def verify_email_otp(self, email: str, token: str) -> AuthState:
        client = self._resolve_client()
        if client is None:
            raise SupabaseAuthError("Supabase credentials are not configured.")
        with self._lock:
            prev_state = self._state
            self._state = AuthState.SIGNING_IN
        self._emit("auth_state_changed", AuthState.SIGNING_IN)
        try:
            session = client.verify_email_otp(email, token)
            return self._complete_login(session, client)
        except Exception:
            with self._lock:
                self._state = prev_state
            self._emit("auth_state_changed", prev_state)
            raise
        finally:
            if self._client_override is None:
                client.close()

    def refresh_account_data(self) -> tuple[UserProfile | None, dict[str, QuotaBucket]]:
        """Refresh profile and rolling quotas from Supabase."""
        with self._lock:
            session = self._session
        if session is None:
            return None, self.quotas
        client = self._resolve_client()
        if client is None:
            return self._profile, self.quotas
        try:
            if session.is_expired() and session.refresh_token:
                session = client.refresh_session(session.refresh_token)
            profile = client.fetch_profile(session)
            quotas = client.fetch_quotas(session)
            with self._lock:
                self._session = session
                self._profile = profile
                self._quotas = quotas
                self._state = AuthState.SIGNED_IN
                self._token_store.save(session, profile, quotas)
            self._emit("profile_updated", profile)
            self._emit("quotas_updated", self.quotas)
            return profile, self.quotas
        finally:
            if self._client_override is None:
                client.close()

    def update_display_name(self, display_name: str) -> UserProfile:
        with self._lock:
            session = self._session
        if session is None:
            raise SupabaseAuthError("Sign in to update your display name.")
        client = self._resolve_client()
        if client is None:
            raise SupabaseAuthError("Supabase credentials are not configured.")
        try:
            profile = client.update_display_name(session, display_name)
            with self._lock:
                self._profile = profile
                self._token_store.save(session, profile, self._quotas)
            self._emit("profile_updated", profile)
            return profile
        finally:
            if self._client_override is None:
                client.close()

    def consume_quota(self, bucket: str, amount: int = 1) -> QuotaBucket:
        """Consume *amount* units from *bucket* (server RPC on Free, local cap on Anonymous, no-op on Pro)."""
        tier = self.tier
        amt = max(1, int(amount))
        if tier == AccountTier.PRO:
            return QuotaBucket(bucket=bucket, used=0, limit=-1, remaining=-1, resets_at=None)

        if tier == AccountTier.ANONYMOUS:
            now = int(time.time())
            with self._lock:
                self._anon_used_counts(now=now)
                arr = self._anon_timestamps.setdefault(bucket, [])
                arr.extend([now] * amt)
                self._save_anon_timestamps()
                limit = ANONYMOUS_QUOTA_LIMITS.get(bucket, 5)
                used = len(arr)
                qb = QuotaBucket(
                    bucket=bucket,
                    used=used,
                    limit=limit,
                    remaining=max(0, limit - used),
                    resets_at=None,
                )
            self._emit("quotas_updated", self.quotas)
            return qb

        # FREE tier
        limit = FREE_QUOTA_LIMITS.get(bucket, 10)
        with self._lock:
            session = self._session
        client = self._resolve_client()
        if session is not None and client is not None:
            try:
                active_session = session
                if active_session.is_expired() and active_session.refresh_token:
                    refreshed = client.refresh_session(active_session.refresh_token)
                    if not refreshed.refresh_token:
                        refreshed.refresh_token = active_session.refresh_token
                    active_session = refreshed
                qb = client.consume_quota(active_session, bucket, amount=amt, limit=limit, window_hours=24)
                with self._lock:
                    self._session = active_session
                    self._quotas[bucket] = qb
                    self._token_store.save(active_session, self._profile, self._quotas)
                self._emit("quotas_updated", self.quotas)
                return qb
            except SupabaseAuthError as exc:
                if exc.is_auth_invalid:
                    with self._lock:
                        self._token_store.delete()
                        self._session = None
                        self._profile = None
                        self._quotas = {}
                        self._session_created_in_private = False
                        self._state = AuthState.SIGNED_OUT
                    self._emit("session_expired", str(exc))
                    self._emit("auth_state_changed", AuthState.SIGNED_OUT)
                else:
                    logger.debug("Server consume_quota deferred locally: %s", exc)
            except Exception as exc:
                logger.debug("Server consume_quota deferred locally: %s", exc)
            finally:
                if self._client_override is None:
                    client.close()

        # Optimistic local update if offline grace or transient error
        with self._lock:
            cur = self.quotas.get(bucket) or QuotaBucket(bucket=bucket, used=0, limit=limit, remaining=limit)
            new_used = cur.used + amt
            qb = QuotaBucket(
                bucket=bucket,
                used=new_used,
                limit=cur.limit,
                remaining=max(0, cur.limit - new_used),
                resets_at=cur.resets_at,
            )
            self._quotas[bucket] = qb
            if self._session is not None:
                self._token_store.save(self._session, self._profile, self._quotas)
        self._emit("quotas_updated", self.quotas)
        return qb

    def sign_out(self) -> AuthState:
        """Best-effort remote sign out, secure vault wipe, and transition to SIGNED_OUT."""
        with self._lock:
            token = self._session.access_token if self._session is not None else ""
        if token:
            client = self._resolve_client()
            if client is not None:
                try:
                    client.sign_out(token)
                finally:
                    if self._client_override is None:
                        client.close()

        with self._lock:
            self._unlocked_test_mode = False
            self._token_store.delete()
            self._session = None
            self._profile = None
            self._quotas = {}
            self._session_created_in_private = False
            self._state = AuthState.SIGNED_OUT
        self._emit("auth_state_changed", AuthState.SIGNED_OUT)
        self._emit("profile_updated", None)
        self._emit("quotas_updated", self.quotas)
        return AuthState.SIGNED_OUT

    def clear_private_session_state(self) -> None:
        """Clear any RAM-only auth session created while Private Mode was active."""
        with self._lock:
            had_private = self._session_created_in_private
            self._token_store.clear_private_session_state()
            if had_private:
                self._session_created_in_private = False
                self._session = None
                self._profile = None
                self._quotas = {}
                self._state = AuthState.SIGNED_OUT
        if had_private:
            self._emit("auth_state_changed", AuthState.SIGNED_OUT)
            self._emit("profile_updated", None)
            self._emit("quotas_updated", self.quotas)


_AUTH_SERVICE_LOCK = threading.Lock()
_AUTH_SERVICE_SINGLETON: AuthService | None = None


def get_auth_service() -> AuthService:
    """Return the process-wide :class:`AuthService` singleton."""
    global _AUTH_SERVICE_SINGLETON
    with _AUTH_SERVICE_LOCK:
        if _AUTH_SERVICE_SINGLETON is None:
            _AUTH_SERVICE_SINGLETON = AuthService()
        return _AUTH_SERVICE_SINGLETON


def reset_auth_service_for_tests(
    *,
    unlocked: bool = False,
    config: AmebaSupabaseConfig | None = None,
    client: SupabaseClient | None = None,
    token_store: TokenStore | None = None,
) -> AuthService:
    """Replace the singleton AuthService for isolated unit and UI tests."""
    global _AUTH_SERVICE_SINGLETON
    with _AUTH_SERVICE_LOCK:
        _AUTH_SERVICE_SINGLETON = AuthService(
            config=config,
            client=client,
            token_store=token_store,
            unlocked_test_mode=unlocked,
        )
        return _AUTH_SERVICE_SINGLETON


__all__ = [
    "OFFLINE_GRACE_SECONDS",
    "AuthService",
    "get_auth_service",
    "reset_auth_service_for_tests",
]
