"""Comprehensive tests for AMEBA Studio auth, PKCE loopback, DPAPI vault, quotas, and lazy AuthGateWindow."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch


def _future_iso(hours: float = 6.0) -> str:
    dt = datetime.now(timezone.utc) + timedelta(hours=hours)
    return dt.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _past_iso(hours: float = 2.0) -> str:
    dt = datetime.now(timezone.utc) - timedelta(hours=hours)
    return dt.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")

import httpx
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))


@pytest.fixture
def qt_app():
    from ggu_vdod.ui.qt.application import create_qt_application
    from ggu_vdod.ui.qt.theme import THEME_PRESETS, apply_theme

    app = create_qt_application([])
    yield app
    apply_theme(app, THEME_PRESETS["Dark"])


def test_auth_modules_import_headless_without_pyside6():
    script = (
        "import sys; "
        f"sys.path.insert(0, {str(SOURCE_ROOT)!r}); "
        "import ggu_vdod.auth; "
        "import ggu_vdod.auth.models; "
        "import ggu_vdod.auth.token_store; "
        "import ggu_vdod.auth.pkce_loopback; "
        "import ggu_vdod.auth.supabase_client; "
        "import ggu_vdod.auth.entitlements; "
        "import ggu_vdod.auth.service; "
        "loaded = [m for m in sys.modules if m == 'PySide6' or m.startswith('PySide6.')]; "
        "assert not loaded, f'Unexpected PySide6 imports: {loaded}'"
    )
    res = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"


def test_supabase_config_resolution_priority(monkeypatch, tmp_path):
    from ggu_vdod.config import ameba

    env_file = tmp_path / ".env"
    env_file.write_text(
        "AMEBA_SUPABASE_URL=https://dotenv.supabase.co\n"
        "AMEBA_SUPABASE_ANON_KEY=dotenv-key\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(ameba, "_env_file_path", lambda: env_file)
    monkeypatch.delenv("AMEBA_SUPABASE_URL", raising=False)
    monkeypatch.delenv("AMEBA_SUPABASE_ANON_KEY", raising=False)

    build_module = types.ModuleType("ggu_vdod.config._build_supabase")
    build_module.DEFAULT_SUPABASE_URL = "https://build.supabase.co"
    build_module.DEFAULT_SUPABASE_ANON_KEY = "build-key"
    monkeypatch.setitem(sys.modules, build_module.__name__, build_module)

    config = ameba.get_supabase_config()
    assert config == ameba.AmebaSupabaseConfig(
        url="https://dotenv.supabase.co",
        anon_key="dotenv-key",
    )

    monkeypatch.setenv("AMEBA_SUPABASE_URL", "https://process.supabase.co")
    config = ameba.get_supabase_config()
    assert config == ameba.AmebaSupabaseConfig(
        url="https://process.supabase.co",
        anon_key="dotenv-key",
    )

    monkeypatch.setenv("AMEBA_SUPABASE_ANON_KEY", "process-key")
    config = ameba.get_supabase_config()
    assert config == ameba.AmebaSupabaseConfig(
        url="https://process.supabase.co",
        anon_key="process-key",
    )

    monkeypatch.delenv("AMEBA_SUPABASE_URL")
    monkeypatch.delenv("AMEBA_SUPABASE_ANON_KEY")
    env_file.unlink()
    config = ameba.get_supabase_config()
    assert config == ameba.AmebaSupabaseConfig(
        url="https://build.supabase.co",
        anon_key="build-key",
    )


def test_ameba_environment_loader_ignores_secret_keys(monkeypatch, tmp_path):
    from ggu_vdod.config import ameba

    env_file = tmp_path / ".env"
    env_file.write_text(
        "AMEBA_SUPABASE_URL=https://public.supabase.co\n"
        "AMEBA_SUPABASE_ANON_KEY=public-key\n"
        "AMEBA_SUPABASE_SERVICE_ROLE_KEY=service-role-must-not-load\n"
        "AMEBA_GOOGLE_CLIENT_SECRET=oauth-secret-must-not-load\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(ameba, "_env_file_path", lambda: env_file)
    monkeypatch.delenv("AMEBA_SUPABASE_URL", raising=False)
    monkeypatch.delenv("AMEBA_SUPABASE_ANON_KEY", raising=False)
    monkeypatch.delenv("AMEBA_SUPABASE_SERVICE_ROLE_KEY", raising=False)
    monkeypatch.delenv("AMEBA_GOOGLE_CLIENT_SECRET", raising=False)

    ameba.load_ameba_environment()

    assert os.environ["AMEBA_SUPABASE_URL"] == "https://public.supabase.co"
    assert os.environ["AMEBA_SUPABASE_ANON_KEY"] == "public-key"
    assert "AMEBA_SUPABASE_SERVICE_ROLE_KEY" not in os.environ
    assert "AMEBA_GOOGLE_CLIENT_SECRET" not in os.environ


def test_pkce_s256_challenge_and_loopback_callback_success():
    from ggu_vdod.auth.pkce_loopback import (
        LoopbackAuthServer,
        build_authorize_url,
        generate_pkce_challenge,
    )

    ch = generate_pkce_challenge()
    expected = (
        base64.urlsafe_b64encode(hashlib.sha256(ch.code_verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    assert ch.code_challenge == expected
    assert len(ch.state) >= 32

    server = LoopbackAuthServer(expected_state=ch.state)
    port = server.start()
    try:
        assert server._server.server_address[0] == "127.0.0.1"
        auth_url = build_authorize_url(
            "https://example.supabase.co",
            "google",
            port,
            ch.code_challenge,
            ch.state,
        )
        assert "provider=google" in auth_url
        assert f"redirect_to=http%3A%2F%2F127.0.0.1%3A{port}%2Fcallback" in auth_url
        assert "code_challenge_method=s256" in auth_url

        results: dict[str, object] = {}

        def _hit():
            resp = httpx.get(
                f"http://127.0.0.1:{port}/callback",
                params={"code": "abc123", "state": ch.state},
                timeout=5.0,
            )
            results["status"] = resp.status_code
            results["body"] = resp.text

        t = threading.Thread(target=_hit, daemon=True)
        t.start()
        captured = server.wait_for_code(timeout=5.0)
        t.join(timeout=2.0)

        assert captured == "abc123"
        assert results["status"] == 200
        assert "Signed in to AMEBA Studio" in str(results["body"])
    finally:
        server.close()


def test_pkce_loopback_mismatched_state_cancel_and_timeout():
    from ggu_vdod.auth.pkce_loopback import (
        LoopbackAuthServer,
        PKCECancelledError,
        PKCEStateMismatchError,
        PKCETimeoutError,
    )

    # Mismatched state fails safely
    srv_bad = LoopbackAuthServer(expected_state="expected_state_token")
    port = srv_bad.start()
    try:
        resp_box: dict[str, int] = {}

        def _hit_bad():
            r = httpx.get(
                f"http://127.0.0.1:{port}/callback",
                params={"code": "abc123", "state": "tampered_state"},
                timeout=5.0,
            )
            resp_box["status"] = r.status_code

        th = threading.Thread(target=_hit_bad, daemon=True)
        th.start()
        with pytest.raises(PKCEStateMismatchError):
            srv_bad.wait_for_code(timeout=5.0)
        th.join(timeout=2.0)
        assert resp_box["status"] == 400
    finally:
        srv_bad.close()

    # Cancel event stops immediately
    srv_cancel = LoopbackAuthServer(expected_state="s")
    srv_cancel.start()
    ev = threading.Event()
    ev.set()
    with pytest.raises(PKCECancelledError):
        srv_cancel.wait_for_code(timeout=10.0, cancel_event=ev)

    # Timeout fails with clear recovery hint
    srv_to = LoopbackAuthServer(expected_state="s")
    srv_to.start()
    with pytest.raises(PKCETimeoutError, match="Email 6-digit code"):
        srv_to.wait_for_code(timeout=0.1)


def test_dpapi_vault_roundtrip_signout_and_private_mode(tmp_path):
    from ggu_vdod.auth.models import AuthSession, QuotaBucket, UserProfile
    from ggu_vdod.auth.token_store import TokenStore
    from ggu_vdod.core.cache_policy import CacheMode, reset_cache_policy_for_tests

    policy = reset_cache_policy_for_tests(app_cache_dir=tmp_path / "cache")
    vault_path = tmp_path / "cfg" / "auth_session.dpapi"
    store = TokenStore(vault_path=vault_path)

    session = AuthSession(
        access_token="access-tok-xyz",
        refresh_token="refresh-tok-123",
        expires_at=int(time.time()) + 3600,
        user_id="user-1",
        email="alex@example.com",
        provider="google",
        last_verified_at=int(time.time()),
    )
    profile = UserProfile(
        id="user-1",
        email="alex@example.com",
        display_name="Alex",
        plan_tier="free",
        subscription_status="inactive",
    )
    quotas = {
        "videos": QuotaBucket(bucket="videos", used=2, limit=10, remaining=8, resets_at=_future_iso(6))
    }

    try:
        # Normal Mode: encrypts to disk and round-trips cleanly
        store.save(session, profile, quotas)
        assert vault_path.is_file()
        raw_bytes = vault_path.read_bytes()
        assert b"access-tok-xyz" not in raw_bytes

        loaded = store.load()
        assert loaded is not None
        loaded_sess, loaded_prof, loaded_q = loaded
        assert loaded_sess.access_token == "access-tok-xyz"
        assert loaded_sess.refresh_token == "refresh-tok-123"
        assert loaded_prof is not None and loaded_prof.display_name == "Alex"
        assert loaded_q["videos"].remaining == 8

        # Sign Out securely deletes disk vault
        store.delete()
        assert not vault_path.exists()
        assert store.load() is None

        # Private Mode: zero disk writes, RAM-only session cleared on exit from Private Mode
        policy.set_mode(CacheMode.PRIVATE)
        store.save(session, profile, quotas)
        assert not vault_path.exists()
        assert store.has_private_session() is True
        ram_loaded = store.load()
        assert ram_loaded is not None and ram_loaded[0].email == "alex@example.com"

        store.clear_private_session_state()
        assert store.load() is None
    finally:
        reset_cache_policy_for_tests()


def test_supabase_client_retries_and_endpoints():
    from ggu_vdod.auth.supabase_client import SupabaseClient

    attempts = {"otp": 0, "rpc": 0}

    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/auth/v1/otp":
            attempts["otp"] += 1
            if attempts["otp"] == 1:
                raise httpx.ConnectError("transient network drop", request=request)
            return httpx.Response(200, json={})
        if path == "/auth/v1/verify":
            return httpx.Response(
                200,
                json={
                    "access_token": "jwt-1",
                    "refresh_token": "ref-1",
                    "expires_in": 3600,
                    "user": {"id": "u-42", "email": "u@example.com"},
                },
            )
        if path == "/rest/v1/profiles":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "u-42",
                        "email": "u@example.com",
                        "display_name": "Tester",
                        "plan_tier": "pro",
                        "subscription_status": "active",
                    }
                ],
            )
        if path == "/rest/v1/usage_quotas":
            return httpx.Response(
                200,
                json=[
                    {"bucket": "videos", "used": 3, "limit": 10, "remaining": 7, "resets_at": _future_iso(6)}
                ],
            )
        if path == "/rest/v1/rpc/consume_quota":
            attempts["rpc"] += 1
            body = json.loads(request.content.decode("utf-8"))
            if "bucket" in body:
                return httpx.Response(404, json={"code": "PGRST202", "message": "signature mismatch"})
            return httpx.Response(
                200,
                json={"bucket": "videos", "used": 4, "limit": 10, "remaining": 6, "resets_at": _future_iso(6)},
            )
        return httpx.Response(404, json={"message": "not found"})

    transport = httpx.MockTransport(_handler)
    client = SupabaseClient(
        "https://example.supabase.co",
        "anon-key",
        client=httpx.Client(transport=transport),
        max_retries=2,
        retry_backoff=0.0,
    )
    client.send_email_otp("u@example.com")
    assert attempts["otp"] == 2

    sess = client.verify_email_otp("u@example.com", "123456")
    assert sess.user_id == "u-42"

    prof = client.fetch_profile(sess)
    assert prof.plan_tier == "pro"

    quotas = client.fetch_quotas(sess)
    assert quotas["videos"].remaining == 7

    consumed = client.consume_quota(sess, "videos", amount=1, limit=10)
    assert attempts["rpc"] == 2
    assert consumed.used == 4
    assert consumed.remaining == 6


def test_offline_grace_and_refresh_transitions(tmp_path):
    from ggu_vdod.auth.models import AuthSession, AuthState, UserProfile
    from ggu_vdod.auth.service import OFFLINE_GRACE_SECONDS, reset_auth_service_for_tests
    from ggu_vdod.auth.supabase_client import SupabaseClient
    from ggu_vdod.auth.token_store import TokenStore
    from ggu_vdod.config.ameba import AmebaSupabaseConfig

    vault = tmp_path / "auth_session.dpapi"
    store = TokenStore(vault_path=vault)
    cfg = AmebaSupabaseConfig(url="https://example.supabase.co", anon_key="anon")
    now = 1_700_000_000

    # <= 7 days offline with expired access token -> OFFLINE_GRACE
    expired_recent = AuthSession(
        access_token="expired-jwt",
        refresh_token="ref-valid",
        expires_at=now - 60,
        user_id="u-1",
        email="grace@example.com",
        provider="email",
        last_verified_at=now - (OFFLINE_GRACE_SECONDS - 3600),
    )
    profile = UserProfile(id="u-1", email="grace@example.com", display_name="Grace", plan_tier="free")
    store.save(expired_recent, profile)

    svc = reset_auth_service_for_tests(unlocked=False, config=cfg, token_store=store)
    state = svc.try_restore_session(now=now, refresh_in_background=False)
    assert state == AuthState.OFFLINE_GRACE

    # Silent refresh succeeding upgrades OFFLINE_GRACE -> SIGNED_IN
    def _ok_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/auth/v1/token":
            return httpx.Response(
                200,
                json={
                    "access_token": "fresh-jwt",
                    "refresh_token": "ref-new",
                    "expires_in": 3600,
                    "user": {"id": "u-1", "email": "grace@example.com"},
                },
            )
        if request.url.path == "/rest/v1/profiles":
            return httpx.Response(200, json=[{"id": "u-1", "email": "grace@example.com", "display_name": "Grace", "plan_tier": "free"}])
        return httpx.Response(200, json=[])

    ok_client = SupabaseClient(
        cfg.url,
        cfg.anon_key,
        client=httpx.Client(transport=httpx.MockTransport(_ok_handler)),
        retry_backoff=0.0,
    )
    svc_ok = reset_auth_service_for_tests(unlocked=False, config=cfg, client=ok_client, token_store=store)
    assert svc_ok.try_restore_session(now=now, refresh_in_background=False) == AuthState.OFFLINE_GRACE
    assert svc_ok.perform_silent_refresh(refresh_token_first=True) == AuthState.SIGNED_IN

    # Silent refresh returning 401 wipes vault and moves to SIGNED_OUT
    def _invalid_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "invalid_grant", "error_description": "Revoked"})

    bad_client = SupabaseClient(
        cfg.url,
        cfg.anon_key,
        client=httpx.Client(transport=httpx.MockTransport(_invalid_handler)),
        retry_backoff=0.0,
    )
    store.save(expired_recent, profile)
    expired_events: list[str] = []
    svc_bad = reset_auth_service_for_tests(unlocked=False, config=cfg, client=bad_client, token_store=store)
    svc_bad.session_expired.connect(expired_events.append)
    assert svc_bad.try_restore_session(now=now, refresh_in_background=False) == AuthState.OFFLINE_GRACE
    assert svc_bad.perform_silent_refresh(refresh_token_first=True) == AuthState.SIGNED_OUT
    assert not vault.exists()
    assert len(expired_events) == 1

    # > 7 days offline -> immediately SIGNED_OUT and vault deleted
    stale_sess = AuthSession(
        access_token="expired-jwt",
        refresh_token="ref-stale",
        expires_at=now - 60,
        user_id="u-1",
        email="stale@example.com",
        provider="email",
        last_verified_at=now - (OFFLINE_GRACE_SECONDS + 10),
    )
    store.save(stale_sess, profile)
    svc_stale = reset_auth_service_for_tests(unlocked=False, config=cfg, token_store=store)
    assert svc_stale.try_restore_session(now=now, refresh_in_background=False) == AuthState.SIGNED_OUT
    assert not vault.exists()


def test_3_tier_entitlements_and_quotas():
    from ggu_vdod.auth.entitlements import EntitlementEngine
    from ggu_vdod.auth.models import AccountTier, GateReason, QuotaBucket

    # ANONYMOUS
    anon = EntitlementEngine(tier=AccountTier.ANONYMOUS)
    assert anon.check_video_quality("720p").allowed is True
    assert anon.check_video_quality("480p").allowed is True
    for res in ("1080p", "1440p (2K)", "2160p (4K)", "4320p (8K)", "Best available"):
        dec = anon.check_video_quality(res)
        assert dec.allowed is False
        assert dec.reason == GateReason.ACCOUNT_REQUIRED
        assert dec.badge == "account"
    assert anon.check_concurrent_workers(1).allowed is True
    assert anon.check_concurrent_workers(2).reason == GateReason.ACCOUNT_REQUIRED
    assert anon.check_playlist_mode(False, 2).reason == GateReason.ACCOUNT_REQUIRED
    assert anon.check_image_download(count=5, strip_exif=False, dedupe_sha256=False).allowed is True
    assert anon.check_image_download(count=1, strip_exif=True).reason == GateReason.ACCOUNT_REQUIRED
    assert anon.check_image_download(count=1, dedupe_sha256=True).reason == GateReason.ACCOUNT_REQUIRED
    assert anon.check_converter(file_count=1, category="Image", device_id="cpu").allowed is True
    assert anon.check_converter(file_count=1, category="Image", device_id="nvenc:0").reason == GateReason.ACCOUNT_REQUIRED
    assert anon.check_converter(file_count=1, category="Vector", device_id="cpu").reason == GateReason.ACCOUNT_REQUIRED
    for feat in ("sessions", "creator_presets", "sponsorblock", "trimming", "recovery_report"):
        assert anon.check_feature(feat).reason == GateReason.ACCOUNT_REQUIRED
    assert anon.check_feature("private_mode").allowed is True
    assert anon.check_theme("Dark").allowed is True
    assert anon.check_theme("White").allowed is True
    assert anon.check_theme("Midnight Blue").reason == GateReason.ACCOUNT_REQUIRED
    assert anon.check_feature("unlimited_playlists").reason == GateReason.PRO_REQUIRED
    assert anon.check_feature("unlimited_playlists").badge == "pro"

    # FREE with active quota
    free_ok = EntitlementEngine(
        tier=AccountTier.FREE,
        quotas={"videos": QuotaBucket("videos", used=2, limit=10, remaining=8)},
    )
    for res in ("720p", "1080p", "1440p (2K)", "2160p (4K)", "4320p (8K)"):
        assert free_ok.check_video_quality(res).allowed is True
    assert free_ok.check_concurrent_workers(3).allowed is True
    assert free_ok.check_concurrent_workers(4).reason == GateReason.PRO_REQUIRED
    assert free_ok.check_concurrent_workers(4).badge == "pro"
    assert free_ok.check_saved_session_create(1).allowed is True
    assert free_ok.check_saved_session_create(2).reason == GateReason.PRO_REQUIRED
    assert free_ok.check_feature("unlimited_sessions").reason == GateReason.PRO_REQUIRED
    assert free_ok.check_feature("unlimited_playlists").reason == GateReason.PRO_REQUIRED
    assert free_ok.check_feature("unlimited_playlists").badge == "pro"
    assert free_ok.check_theme("Custom").reason == GateReason.PRO_REQUIRED
    assert free_ok.check_theme("Midnight Blue").allowed is True

    # FREE with exhausted video quota
    future_reset = _future_iso(6)
    free_empty = EntitlementEngine(
        tier=AccountTier.FREE,
        quotas={
            "videos": QuotaBucket(
                "videos", used=10, limit=10, remaining=0, resets_at=future_reset
            )
        },
    )
    dec_q = free_empty.check_video_quality("2160p (4K)")
    assert dec_q.allowed is False
    assert dec_q.reason == GateReason.QUOTA_EXHAUSTED
    assert dec_q.badge == "lock"
    assert dec_q.resets_at == future_reset

    # PRO
    pro = EntitlementEngine(tier=AccountTier.PRO)
    assert pro.check_video_quality("4320p (8K)").allowed is True
    assert pro.check_concurrent_workers(8).allowed is True
    assert pro.check_saved_session_create(50).allowed is True
    assert pro.check_feature("unlimited_playlists").allowed is True
    assert pro.check_theme("Custom").allowed is True
    assert pro.quotas["videos"].limit == -1


def test_imagemagick_toolchain_never_matches_windows_system32_convert():
    from ggu_vdod.ui.qt.dialogs import _OPTIONAL_TOOLCHAINS, _probe_single_toolchain

    img_entry = next(row for row in _OPTIONAL_TOOLCHAINS if row[0] == "imagemagick")
    if sys.platform == "win32":
        assert "convert" not in img_entry[2]
        assert "magick.exe" in img_entry[2]

    def _fake_which(name: str):
        if name.lower() in ("convert", "convert.exe"):
            return r"C:\WINDOWS\system32\convert.EXE"
        return None

    with patch.object(sys, "platform", "win32"), patch("shutil.which", side_effect=_fake_which):
        key, avail, _ver, path = _probe_single_toolchain(
            "imagemagick", "ImageMagick", ("magick.exe", "magick", "convert"), "-version"
        )
    assert key == "imagemagick"
    assert avail is False
    assert path == ""

    from ggu_vdod.converter.handlers.base import which_binary

    with patch.object(sys, "platform", "win32"), patch("shutil.which", side_effect=_fake_which):
        assert which_binary("convert") is None
        assert which_binary("magick", r"C:\Windows\System32\convert.exe") is None


def test_lazy_auth_gate_ui_themes_and_transitions(qt_app, tmp_path):
    from ggu_vdod.auth.models import AuthState
    from ggu_vdod.auth.service import reset_auth_service_for_tests
    from ggu_vdod.auth.token_store import TokenStore
    from ggu_vdod.ui.qt import application as app_mod
    from ggu_vdod.ui.qt.auth_gate_window import AuthGateWindow
    from ggu_vdod.ui.qt.theme import THEME_PRESETS, apply_theme

    store = TokenStore(vault_path=tmp_path / "auth_session.dpapi")
    svc = reset_auth_service_for_tests(unlocked=False, token_store=store)

    # 1. AuthGateWindow mounts cleanly in Dark & White themes without constructing QtMainWindow
    with patch("ggu_vdod.ui.qt.main_window.QtMainWindow") as mock_main:
        for theme_name in ("Dark", "White"):
            apply_theme(qt_app, THEME_PRESETS[theme_name])
            gate = AuthGateWindow(auth_service=svc)
            gate.show()
            qt_app.processEvents()
            assert gate.size().width() == 430
            assert gate.size().height() == 540
            assert gate.guest_btn.text() == "Continue as Guest"
            gate.close()
            gate.deleteLater()
            qt_app.processEvents()
        mock_main.assert_not_called()

    # 2. run_qt_application opens centered QtMainWindow with full-window blur overlay when SIGNED_OUT,
    #    and clicking "Continue as Guest" dismisses the overlay & enters Guest mode.
    cfg_dir = str(tmp_path / "lazy_cfg")
    os.makedirs(cfg_dir, exist_ok=True)
    fake_main_win = MagicMock()
    captured_overlay_calls: list[dict] = []

    def _fake_show_overlay(*, auth_service=None):
        gate = AuthGateWindow(auth_service=auth_service, embedded_overlay=True)
        captured_overlay_calls.append({"gate": gate, "auth_service": auth_service})

    fake_main_win.show_auth_overlay.side_effect = _fake_show_overlay

    def _fake_exec():
        assert len(captured_overlay_calls) == 1
        mock_win_cls.assert_called_once_with()
        fake_main_win.center_on_screen.assert_called_once_with()
        fake_main_win.show.assert_called_once_with()
        gate = captured_overlay_calls[0]["gate"]
        assert gate.guest_btn.text() == "Continue as Guest"
        gate.guest_btn.click()
        qt_app.processEvents()
        gate.close()
        gate.deleteLater()
        return 0

    with patch(
        "ggu_vdod.ui.qt.main_window.QtMainWindow", return_value=fake_main_win
    ) as mock_win_cls, patch.object(qt_app, "exec", side_effect=_fake_exec):
        rc = app_mod.run_qt_application(["--config-dir", cfg_dir, "--multi-instance"])
    assert rc == 0
    assert svc.state == AuthState.GUEST


def test_main_window_header_pill_popover_and_quality_badges(qt_app, tmp_path):
    from ggu_vdod.auth.models import AuthSession, AuthState, QuotaBucket, UserProfile
    from ggu_vdod.auth.service import reset_auth_service_for_tests
    from ggu_vdod.auth.token_store import TokenStore
    from ggu_vdod.ui.qt.account_popover import AccountPopover, UpgradeOrSignInDialog
    from ggu_vdod.ui.qt.main_window import QtMainWindow, _QualityBadgeDelegate

    store = TokenStore(vault_path=tmp_path / "auth_session.dpapi")
    svc = reset_auth_service_for_tests(unlocked=False, token_store=store)
    svc.enter_guest_mode()

    with patch.object(QtMainWindow, "_run_scheduled_update_check", lambda _self: None):
        window = QtMainWindow(
            settings={"last_update_check": int(time.time()), "quality": "2160p (4K)"},
            persist_settings=False,
        )
    try:
        assert window.account_pill_btn is None
        assert window.nav_rail.account_btn.text().strip() == "Sign In"
        # Anonymous clamps saved >720p default to 720p and badges 1080p..4K via delegate only (no duplicate left icon)
        assert window.quality_combo.currentText() == "720p"
        idx_4k = window.quality_combo.findText("2160p (4K)")
        idx_720 = window.quality_combo.findText("720p")
        assert window.quality_combo.itemData(idx_4k, _QualityBadgeDelegate.BADGE_ROLE) == "account_badge"
        assert window.quality_combo.itemData(idx_720, _QualityBadgeDelegate.BADGE_ROLE) == ""
        assert window.quality_combo.itemIcon(idx_4k).isNull()
        assert window.quality_combo.view().minimumWidth() >= 220

        # Simulate Free account with exhausted video quota -> lock_badge
        sess = AuthSession(
            access_token="tok",
            refresh_token="ref",
            expires_at=int(time.time()) + 3600,
            user_id="u-free",
            email="free@example.com",
            provider="email",
            last_verified_at=int(time.time()),
        )
        prof = UserProfile(id="u-free", email="free@example.com", display_name="Maya", plan_tier="free")
        quotas = {
            "videos": QuotaBucket("videos", used=10, limit=10, remaining=0, resets_at=_future_iso(6))
        }
        store.save(sess, prof, quotas)
        assert svc.try_restore_session(refresh_in_background=False) == AuthState.SIGNED_IN
        window._sync_auth_ui()

        assert "Maya" in window.nav_rail.account_btn.text()
        assert "FREE" in window.nav_rail.account_btn.text()
        assert window.quality_combo.itemData(idx_4k, _QualityBadgeDelegate.BADGE_ROLE) == "lock_badge"

        pop = AccountPopover(svc, window)
        assert "10/10" in pop.videos_meter.value_lbl.text()
        pop.close()

        dlg = UpgradeOrSignInDialog(svc.entitlements.check_video_quality("2160p (4K)"), window)
        assert "Upgrade to Pro" in dlg.primary_btn.text()
        dlg.close()
    finally:
        window._force_quit = True
        window.close()
        window.deleteLater()
        qt_app.processEvents()


def test_auth_gate_email_otp_and_oauth_cancel_flows(qt_app, tmp_path):
    from ggu_vdod.auth.models import AuthState
    from ggu_vdod.auth.pkce_loopback import PKCECancelledError
    from ggu_vdod.auth.service import reset_auth_service_for_tests
    from ggu_vdod.auth.supabase_client import SupabaseClient
    from ggu_vdod.auth.token_store import TokenStore
    from ggu_vdod.config.ameba import AmebaSupabaseConfig
    from ggu_vdod.ui.qt.auth_gate_window import AuthGateWindow

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/auth/v1/otp":
            return httpx.Response(200, json={})
        if request.url.path == "/auth/v1/verify":
            return httpx.Response(
                200,
                json={
                    "access_token": "otp-jwt",
                    "refresh_token": "otp-ref",
                    "expires_in": 3600,
                    "user": {"id": "u-otp", "email": "otp@example.com"},
                },
            )
        if request.url.path == "/rest/v1/profiles":
            return httpx.Response(
                200,
                json=[{"id": "u-otp", "email": "otp@example.com", "display_name": "OtpUser", "plan_tier": "free"}],
            )
        return httpx.Response(200, json=[])

    cfg = AmebaSupabaseConfig(url="https://example.supabase.co", anon_key="anon")
    client = SupabaseClient(
        cfg.url,
        cfg.anon_key,
        client=httpx.Client(transport=httpx.MockTransport(_handler)),
        retry_backoff=0.0,
    )
    store = TokenStore(vault_path=tmp_path / "auth_session.dpapi")
    svc = reset_auth_service_for_tests(unlocked=False, config=cfg, client=client, token_store=store)

    gate = AuthGateWindow(auth_service=svc)
    authed: list[AuthState] = []
    gate.authenticated.connect(authed.append)
    try:
        # 1. Email OTP send -> inline transition to OTP page + 30s resend countdown -> verify
        gate.email_input.setText("otp@example.com")
        gate._send_otp_clicked()
        deadline = time.monotonic() + 3.0
        while gate.email_stack.currentIndex() != 1 and time.monotonic() < deadline:
            qt_app.processEvents()
            time.sleep(0.01)
        assert gate.email_stack.currentIndex() == 1
        assert "30s" in gate.resend_btn.text()

        gate.otp_input.setText("654321")
        gate._verify_otp_clicked()
        deadline = time.monotonic() + 3.0
        while not authed and time.monotonic() < deadline:
            qt_app.processEvents()
            time.sleep(0.01)
        assert authed == [AuthState.SIGNED_IN]
        assert svc.profile is not None and svc.profile.display_name == "OtpUser"
    finally:
        gate.close()
        gate.deleteLater()
        qt_app.processEvents()

    # 2. OAuth waiting panel + Cancel button
    svc2 = reset_auth_service_for_tests(unlocked=False, config=cfg, client=client, token_store=store)
    gate2 = AuthGateWindow(auth_service=svc2)

    def _blocking_oauth(provider, *, timeout=120.0, cancel_event=None, open_browser_fn=None):
        while cancel_event is not None and not cancel_event.is_set():
            time.sleep(0.01)
        raise PKCECancelledError("cancelled")

    try:
        with patch.object(svc2, "start_oauth_pkce", side_effect=_blocking_oauth):
            gate2._start_oauth("google")
            qt_app.processEvents()
            assert gate2.oauth_stack.currentIndex() == 1
            gate2.cancel_oauth_btn.click()
            deadline = time.monotonic() + 3.0
            while gate2.oauth_stack.currentIndex() != 0 and time.monotonic() < deadline:
                qt_app.processEvents()
                time.sleep(0.01)
            assert gate2.oauth_stack.currentIndex() == 0
    finally:
        gate2.close()
        gate2.deleteLater()
        qt_app.processEvents()


def test_anonymous_ui_gates_and_theme_reversion(qt_app, tmp_path):
    from ggu_vdod.auth.service import reset_auth_service_for_tests
    from ggu_vdod.auth.token_store import TokenStore
    from ggu_vdod.ui.qt.main_window import QtMainWindow

    store = TokenStore(vault_path=tmp_path / "auth_session.dpapi")
    svc = reset_auth_service_for_tests(unlocked=False, token_store=store)
    svc.enter_guest_mode()

    with patch.object(QtMainWindow, "_run_scheduled_update_check", lambda _self: None):
        window = QtMainWindow(
            settings={"last_update_check": int(time.time()), "theme_name": "Dark"},
            persist_settings=False,
        )
    try:
        scheduled_timer = getattr(window, "_scheduled_update_timer", None)
        if scheduled_timer is not None:
            scheduled_timer.stop()

        # Selecting 1080p as Anonymous prompts UpgradeOrSignInDialog and reverts to 720p
        idx_1080 = window.quality_combo.findText("1080p")
        with patch.object(window, "_check_gate_or_prompt", return_value=False) as gate_spy:
            window.quality_combo.setCurrentIndex(idx_1080)
            window._on_quality_combo_activated(idx_1080)
        gate_spy.assert_called_once()
        assert window.quality_combo.currentText() == "720p"

        # Selecting Custom theme as Anonymous prompts UpgradeOrSignInDialog
        with patch.object(window, "_check_gate_or_prompt", return_value=False) as theme_spy:
            window._on_title_theme_selected("Custom")
        theme_spy.assert_called_once()

        # Converter: selecting Vector category as Anonymous prompts and stays on All
        with patch.object(window.converter_widget, "_prompt_gate_decision", return_value=False) as conv_spy:
            window.converter_widget._on_category_clicked("Vector")
        conv_spy.assert_called_once()
        assert window.converter_widget._active_category == "All"

        # Images: toggling EXIF strip on as Anonymous prompts and stays unchecked
        with patch.object(window.images_widget, "_prompt_gate_decision", return_value=False) as img_spy:
            window.images_widget.strip_exif_toggle.setChecked(True)
        img_spy.assert_called_once()
        assert window.images_widget.strip_exif_toggle.isChecked() is False
    finally:
        window._force_quit = True
        window.close()
        window.deleteLater()
        qt_app.processEvents()


def test_auth_gate_geometry_and_oauth_mock_signin(qt_app, tmp_path):
    from ggu_vdod.auth.models import AuthState
    from ggu_vdod.auth.service import reset_auth_service_for_tests
    from ggu_vdod.auth.supabase_client import SupabaseClient
    from ggu_vdod.auth.token_store import TokenStore
    from ggu_vdod.config.ameba import AmebaSupabaseConfig
    from ggu_vdod.ui.qt.auth_gate_window import AuthGateWindow

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/auth/v1/token":
            return httpx.Response(
                200,
                json={
                    "access_token": "oauth-jwt",
                    "refresh_token": "oauth-ref",
                    "expires_in": 3600,
                    "user": {
                        "id": "u-oauth",
                        "email": "oauth@example.com",
                        "app_metadata": {"provider": "google"},
                    },
                },
            )
        if request.url.path == "/rest/v1/profiles":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "u-oauth",
                        "email": "oauth@example.com",
                        "display_name": "OAuthPro",
                        "plan_tier": "pro",
                        "subscription_status": "active",
                    }
                ],
            )
        return httpx.Response(200, json=[])

    cfg = AmebaSupabaseConfig(url="https://example.supabase.co", anon_key="anon")
    client = SupabaseClient(
        cfg.url,
        cfg.anon_key,
        client=httpx.Client(transport=httpx.MockTransport(_handler)),
        retry_backoff=0.0,
    )
    store = TokenStore(vault_path=tmp_path / "auth_session.dpapi")
    svc = reset_auth_service_for_tests(unlocked=False, config=cfg, client=client, token_store=store)

    gate = AuthGateWindow(auth_service=svc)
    authed: list[AuthState] = []
    gate.authenticated.connect(authed.append)
    try:
        gate.show()
        qt_app.processEvents()

        # Layout geometry invariant: zero clipping & zero overlap in both Page 0 & Page 1 + Error
        assert gate.close_btn.size().width() == 26
        assert gate.close_btn.size().height() == 26
        assert gate.layout().minimumSize().width() <= 430
        assert gate.layout().minimumSize().height() <= 540

        gate._on_otp_sent("long.email.address@example.com")
        gate._set_error("Invalid 6-digit verification code.")
        qt_app.processEvents()
        assert gate.layout().minimumSize().width() <= 430
        assert gate.layout().minimumSize().height() <= 540
        assert gate.verify_btn.geometry().bottom() < gate.resend_btn.geometry().top()

        # OAuth PKCE mock sign-in via loopback callback succeeds cleanly
        def _fake_pkce_flow(*, supabase_url, provider, timeout=120.0, cancel_event=None, open_browser_fn=None):
            return "pkce-code-123", "pkce-verifier-xyz"

        with patch("ggu_vdod.auth.service.run_pkce_oauth_flow", side_effect=_fake_pkce_flow):
            gate._start_oauth("google")
            deadline = time.monotonic() + 3.0
            while not authed and time.monotonic() < deadline:
                qt_app.processEvents()
                time.sleep(0.01)

        assert authed == [AuthState.SIGNED_IN]
        assert svc.profile is not None and svc.profile.display_name == "OAuthPro"
    finally:
        gate.close()
        gate.deleteLater()
        qt_app.processEvents()


def test_private_mode_preserves_normal_session_and_persists_offline_quota(tmp_path):
    from ggu_vdod.auth.models import AuthSession, AuthState, UserProfile
    from ggu_vdod.auth.service import reset_auth_service_for_tests
    from ggu_vdod.auth.supabase_client import SupabaseClient
    from ggu_vdod.auth.token_store import TokenStore
    from ggu_vdod.config.ameba import AmebaSupabaseConfig
    from ggu_vdod.core.cache_policy import CacheMode, reset_cache_policy_for_tests

    policy = reset_cache_policy_for_tests(app_cache_dir=tmp_path / "cache")
    vault = tmp_path / "auth_session.dpapi"
    store = TokenStore(vault_path=vault)
    cfg = AmebaSupabaseConfig(url="https://example.supabase.co", anon_key="anon")
    now = int(time.time())

    try:
        # 1. Pre-existing Normal Mode session is NOT wiped by toggling Private Mode ON->consume->OFF
        def _rpc_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/rest/v1/rpc/consume_quota":
                return httpx.Response(200, json={"bucket": "videos", "used": 1, "limit": 10, "remaining": 9})
            return httpx.Response(200, json=[])

        client = SupabaseClient(
            cfg.url,
            cfg.anon_key,
            client=httpx.Client(transport=httpx.MockTransport(_rpc_handler)),
            retry_backoff=0.0,
        )
        sess = AuthSession("tok-live", "ref-live", now + 3600, "u-1", "a@b.com", "email", now)
        prof = UserProfile("u-1", "a@b.com", "NormalUser", plan_tier="free")
        store.save(sess, prof)

        svc = reset_auth_service_for_tests(unlocked=False, config=cfg, client=client, token_store=store)
        assert svc.try_restore_session(refresh_in_background=False) == AuthState.SIGNED_IN
        policy.set_mode(CacheMode.PRIVATE)
        svc.consume_quota("videos", 1)
        policy.set_mode(CacheMode.NORMAL)
        assert svc.state == AuthState.SIGNED_IN

        # 2. Session signed in DURING Private Mode stays RAM-only and clears on exit from Private Mode
        store.delete()
        policy.set_mode(CacheMode.PRIVATE)
        svc_priv = reset_auth_service_for_tests(unlocked=False, config=cfg, client=client, token_store=store)
        with patch.object(
            client,
            "verify_email_otp",
            return_value=AuthSession("priv-tok", "priv-ref", now + 3600, "u-priv", "p@b.com", "email", now),
        ), patch.object(
            client,
            "fetch_profile",
            return_value=UserProfile("u-priv", "p@b.com", "PrivUser", plan_tier="free"),
        ), patch.object(client, "fetch_quotas", return_value={}):
            assert svc_priv.verify_email_otp("p@b.com", "123456") == AuthState.SIGNED_IN
        assert not vault.exists()
        policy.set_mode(CacheMode.NORMAL)
        assert svc_priv.state == AuthState.SIGNED_OUT
        assert svc_priv.session is None

        # 3. Offline Free quota consumption persists optimistically + expired token refreshes before RPC
        expired_sess = AuthSession("expired-tok", "ref-live", now - 60, "u-1", "a@b.com", "email", now - 100)
        store.save(expired_sess, prof)
        svc_off = reset_auth_service_for_tests(unlocked=False, config=None, client=None, token_store=store)
        assert svc_off.try_restore_session(now=now, refresh_in_background=False) == AuthState.OFFLINE_GRACE
        svc_off.consume_quota("videos", 2)

        svc_reload = reset_auth_service_for_tests(unlocked=False, config=None, client=None, token_store=store)
        assert svc_reload.try_restore_session(now=now, refresh_in_background=False) == AuthState.OFFLINE_GRACE
        assert svc_reload.quotas["videos"].remaining == 8
    finally:
        reset_cache_policy_for_tests()


def test_app_lifecycle_theme_guest_signin_signout_and_popover_actions(qt_app, tmp_path):
    from ggu_vdod.auth.models import AuthSession, AuthState, UserProfile
    from ggu_vdod.auth.service import reset_auth_service_for_tests
    from ggu_vdod.auth.supabase_client import SupabaseClient
    from ggu_vdod.auth.token_store import TokenStore
    from ggu_vdod.config.ameba import AmebaSupabaseConfig
    from ggu_vdod.config.manager import settings_manager
    from ggu_vdod.ui.qt import application as app_mod
    from ggu_vdod.ui.qt.account_popover import AccountPopover
    from ggu_vdod.ui.qt.auth_gate_window import AuthGateWindow
    from ggu_vdod.ui.qt.main_window import QtMainWindow
    from ggu_vdod.ui.qt.theme import THEME_PRESETS, normalize_theme

    # 1. AccountPopover refresh_btn size & display name / quota refresh via SupabaseClient
    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rest/v1/profiles" and request.method == "PATCH":
            return httpx.Response(
                200,
                json=[{"id": "u-1", "email": "u@b.com", "display_name": "UpdatedName", "plan_tier": "free"}],
            )
        if request.url.path == "/rest/v1/profiles":
            return httpx.Response(
                200,
                json=[{"id": "u-1", "email": "u@b.com", "display_name": "InitialName", "plan_tier": "free"}],
            )
        if request.url.path == "/rest/v1/usage_quotas":
            return httpx.Response(
                200,
                json=[{"bucket": "videos", "used": 4, "limit": 10, "remaining": 6}],
            )
        return httpx.Response(200, json={})

    cfg = AmebaSupabaseConfig(url="https://example.supabase.co", anon_key="anon")
    client = SupabaseClient(
        cfg.url,
        cfg.anon_key,
        client=httpx.Client(transport=httpx.MockTransport(_handler)),
        retry_backoff=0.0,
    )
    store = TokenStore(vault_path=tmp_path / "pop_vault.dpapi")
    now = int(time.time())
    store.save(
        AuthSession("tok", "ref", now + 3600, "u-1", "u@b.com", "email", now),
        UserProfile("u-1", "u@b.com", "InitialName", plan_tier="free"),
    )
    svc = reset_auth_service_for_tests(unlocked=False, config=cfg, client=client, token_store=store)
    assert svc.try_restore_session(refresh_in_background=False) == AuthState.SIGNED_IN

    pop = AccountPopover(svc)
    try:
        pop.show()
        qt_app.processEvents()
        assert pop.refresh_btn.size().width() == 24
        assert pop.refresh_btn.size().height() == 24

        pop.name_input.setText("UpdatedName")
        pop._save_display_name()
        deadline = time.monotonic() + 3.0
        while (svc.profile is None or svc.profile.display_name != "UpdatedName") and time.monotonic() < deadline:
            qt_app.processEvents()
            time.sleep(0.01)
        assert svc.profile is not None and svc.profile.display_name == "UpdatedName"

        pop._trigger_refresh()
        deadline = time.monotonic() + 3.0
        while "4/10" not in pop.videos_meter.value_lbl.text() and time.monotonic() < deadline:
            qt_app.processEvents()
            time.sleep(0.01)
        assert "4/10" in pop.videos_meter.value_lbl.text()
    finally:
        pop.close()
        pop.deleteLater()
        qt_app.processEvents()

    # 2. run_qt_application applies saved White theme on QtMainWindow + full-window blur overlay,
    #    and handles Guest -> SignIn -> Guest -> SignOut -> Blur Overlay transitions
    cfg_dir = tmp_path / "app_cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    store2 = TokenStore(vault_path=tmp_path / "app_vault.dpapi")
    svc2 = reset_auth_service_for_tests(unlocked=False, config=cfg, client=client, token_store=store2)

    gates: list[AuthGateWindow] = []
    fake_wins: list[MagicMock] = []

    def _make_fake_win(*_a, **_kw):
        m = MagicMock()

        def _fake_show_overlay(*, auth_service=None):
            g = AuthGateWindow(auth_service=auth_service, embedded_overlay=True)
            gates.append(g)

        m.show_auth_overlay.side_effect = _fake_show_overlay
        fake_wins.append(m)
        return m

    def _fake_exec():
        # MainWindow #1 opened in White theme with Blur Overlay Gate 0
        assert len(fake_wins) == 1
        assert len(gates) == 1
        assert normalize_theme(qt_app.property("ggu_theme")) == normalize_theme(THEME_PRESETS["White"])

        # Guest -> enters Guest mode on MainWindow #1
        gates[0].guest_btn.click()
        qt_app.processEvents()
        assert svc2.state == AuthState.GUEST

        # Trigger sign_in_requested from MainWindow #1 -> re-opens Blur Overlay Gate 1 on MainWindow #1
        sign_in_cb = fake_wins[0].sign_in_requested.connect.call_args[0][0]
        sign_in_cb()
        qt_app.processEvents()
        assert len(gates) == 2

        # Guest again on Gate 1 -> Sign Out -> clears session & opens Blur Overlay Gate 2
        gates[1].guest_btn.click()
        qt_app.processEvents()
        assert svc2.state == AuthState.GUEST

        sign_out_cb = fake_wins[0].sign_out_requested.connect.call_args[0][0]
        sign_out_cb()
        qt_app.processEvents()
        assert len(gates) == 3
        assert svc2.state == AuthState.SIGNED_OUT
        for g in gates:
            g.close()
            g.deleteLater()
        return 0

    with patch.object(settings_manager, "get", side_effect=lambda k, d=None: THEME_PRESETS["White"] if k == "theme_colors" else d), \
         patch("ggu_vdod.ui.qt.main_window.QtMainWindow", side_effect=_make_fake_win), \
         patch.object(qt_app, "exec", side_effect=_fake_exec):
        rc = app_mod.run_qt_application(["--config-dir", str(cfg_dir), "--multi-instance"])
    assert rc == 0

    # 3. _check_gate_or_prompt waits for UpgradeOrSignInDialog.exec() before emitting sign_in_requested
    with patch.object(QtMainWindow, "_run_scheduled_update_check", lambda _self: None):
        win = QtMainWindow(settings={"last_update_check": int(time.time())}, persist_settings=False)
    try:
        scheduled_timer = getattr(win, "_scheduled_update_timer", None)
        if scheduled_timer is not None:
            scheduled_timer.stop()
        sign_in_calls: list[bool] = []
        win.sign_in_requested.connect(lambda: sign_in_calls.append(True))
        with patch("ggu_vdod.ui.qt.main_window.UpgradeOrSignInDialog") as mock_dlg_cls:
            mock_dlg_cls.RESULT_SIGN_IN = 10
            mock_dlg_cls.return_value.exec.return_value = 10
            res = win._check_gate_or_prompt(svc2.entitlements.check_video_quality("1080p"))
        assert res is False
        assert sign_in_calls == [True]
    finally:
        win._force_quit = True
        win.close()
        win.deleteLater()
        qt_app.processEvents()


def test_quota_xerumgg_repro_two_of_ten_allowed_and_column_aliases(tmp_path):
    """Regression: Free user at 2/10 videos (with omitted limit/remaining/resets_at) is NEVER blocked."""
    from ggu_vdod.auth.entitlements import EntitlementEngine, format_reset_countdown
    from ggu_vdod.auth.models import (
        AccountTier,
        AuthSession,
        AuthState,
        GateReason,
        QuotaBucket,
        UserProfile,
    )
    from ggu_vdod.auth.service import reset_auth_service_for_tests
    from ggu_vdod.auth.supabase_client import SupabaseClient
    from ggu_vdod.auth.token_store import TokenStore
    from ggu_vdod.config.ameba import AmebaSupabaseConfig

    now_dt = datetime.now(timezone.utc).replace(microsecond=0)
    win_start_pg = (now_dt - timedelta(hours=5, minutes=15)).strftime("%Y-%m-%d %H:%M:%S+00")
    expired_start_pg = (now_dt - timedelta(hours=30)).strftime("%Y-%m-%d %H:%M:%S+00")

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rest/v1/usage_quotas":
            # Real PostgREST schema: omits limit/remaining/resets_at, uses used_count & window_start,
            # plus an older expired duplicate row for videos that must be ignored in favor of the active window.
            return httpx.Response(
                200,
                json=[
                    {"bucket": "videos", "used_count": 10, "window_start": expired_start_pg},
                    {"bucket": "videos", "used_count": 2, "window_start": win_start_pg},
                    {"bucket_name": "images", "count": 5, "window_started_at": win_start_pg},
                    {"quota_bucket": "conversions", "usage_count": 1, "window_start": win_start_pg},
                ],
            )
        if request.url.path == "/rest/v1/profiles":
            return httpx.Response(
                200,
                json=[{"id": "u-xerum", "email": "xerum@example.com", "display_name": "XerumGG", "plan_tier": "free"}],
            )
        return httpx.Response(200, json={})

    cfg = AmebaSupabaseConfig(url="https://example.supabase.co", anon_key="anon")
    client = SupabaseClient(
        cfg.url,
        cfg.anon_key,
        client=httpx.Client(transport=httpx.MockTransport(_handler)),
        retry_backoff=0.0,
    )
    now_ts = int(now_dt.timestamp())
    sess = AuthSession("tok-x", "ref-x", now_ts + 3600, "u-xerum", "xerum@example.com", "email", now_ts)
    prof = UserProfile("u-xerum", "xerum@example.com", "XerumGG", plan_tier="free")

    fetched = client.fetch_quotas(sess, now=now_dt)
    assert fetched["videos"].used == 2
    assert fetched["videos"].limit == 10
    assert fetched["videos"].remaining == 8
    assert fetched["videos"].resets_at is not None
    assert fetched["images"].used == 5 and fetched["images"].remaining == 25
    assert fetched["conversions"].used == 1 and fetched["conversions"].remaining == 14

    # 720p single video download MUST be allowed (never triggers QUOTA_EXHAUSTED / "24h 0m")
    eng = EntitlementEngine(tier=AccountTier.FREE, quotas=fetched, now=now_dt)
    dec_720 = eng.check_video_download("720p", item_count=1, single_only=True, max_concurrent=1)
    assert dec_720.allowed is True
    assert dec_720.reason == GateReason.ALLOWED

    # Corrupted cached vault with used=2, limit=10, remaining=0 self-heals on restore
    vault = tmp_path / "corrupt_vault.dpapi"
    store = TokenStore(vault_path=vault)
    store.save(
        sess,
        prof,
        {"videos": QuotaBucket("videos", used=2, limit=10, remaining=0, resets_at=_future_iso(12))},
    )
    svc = reset_auth_service_for_tests(unlocked=False, config=cfg, client=client, token_store=store)
    assert svc.try_restore_session(now=now_ts, refresh_in_background=False) == AuthState.SIGNED_IN
    assert svc.quotas["videos"].used == 2
    assert svc.quotas["videos"].remaining == 8
    assert svc.entitlements.check_video_download("720p").allowed is True

    # Real format_reset_countdown output: accurate remaining time, never falsely "24h 0m"
    assert format_reset_countdown(None, now=now_dt) == "up to 24h"
    assert format_reset_countdown("not-a-timestamp", now=now_dt) == "up to 24h"
    assert format_reset_countdown(_past_iso(1), now=now_dt) == "soon"
    future_5h30 = (now_dt + timedelta(hours=5, minutes=30, seconds=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert format_reset_countdown(future_5h30, now=now_dt) == "5h 30m"
    future_42m = (now_dt + timedelta(minutes=42, seconds=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert format_reset_countdown(future_42m, now=now_dt) == "42m"
    assert format_reset_countdown(fetched["videos"].resets_at, now=now_dt) == "18h 45m"


def test_quota_expired_window_auto_reset_and_rpc_shapes(tmp_path):
    """Expired 24h rolling windows auto-reset to 0/limit, and consume_quota parses dict/list/nested/denied shapes."""
    from ggu_vdod.auth.entitlements import EntitlementEngine
    from ggu_vdod.auth.models import AccountTier, AuthSession, AuthState, QuotaBucket, UserProfile
    from ggu_vdod.auth.service import reset_auth_service_for_tests
    from ggu_vdod.auth.supabase_client import SupabaseAuthError, SupabaseClient
    from ggu_vdod.auth.token_store import TokenStore

    now_dt = datetime.now(timezone.utc).replace(microsecond=0)
    past_reset = (now_dt - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    future_reset = (now_dt + timedelta(hours=8)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 1. Expired 10/10 bucket automatically resets to 0/10 and allows downloads
    expired_qb = QuotaBucket("videos", used=10, limit=10, remaining=0, resets_at=past_reset)
    assert expired_qb.is_expired(now=now_dt) is True
    assert expired_qb.is_exhausted is False
    norm = expired_qb.normalized(default_limit=10, now=now_dt)
    assert norm.used == 0 and norm.limit == 10 and norm.remaining == 10 and norm.resets_at is None

    eng = EntitlementEngine(tier=AccountTier.FREE, quotas={"videos": expired_qb}, now=now_dt)
    assert eng.check_quota("videos", 1, now=now_dt).allowed is True
    assert eng.quotas["videos"].used == 0 and eng.quotas["videos"].remaining == 10

    # 2. Vault syncs expired window automatically on AuthService.get_quotas()
    vault = tmp_path / "expired_vault.dpapi"
    store = TokenStore(vault_path=vault)
    now_ts = int(now_dt.timestamp())
    sess = AuthSession("tok", "ref", now_ts + 3600, "u-exp", "exp@example.com", "email", now_ts)
    prof = UserProfile("u-exp", "exp@example.com", "ExpUser", plan_tier="free")
    store.save(sess, prof, {"videos": expired_qb})
    svc = reset_auth_service_for_tests(unlocked=False, token_store=store)
    assert svc.try_restore_session(now=now_ts, refresh_in_background=False) == AuthState.SIGNED_IN
    q_now = svc.get_quotas(now=now_ts)
    assert q_now["videos"].used == 0 and q_now["videos"].remaining == 10

    # 3. consume_quota RPC response shapes: list, nested data dict, explicit allowed=False, incomplete payload
    rpc_responses: list[httpx.Response] = [
        # 1-element list with window_start instead of resets_at
        httpx.Response(
            200,
            json=[{"bucket": "videos", "used_count": 3, "window_start": now_dt.strftime("%Y-%m-%d %H:%M:%S+00")}],
        ),
        # Nested {"data": {...}} dict response
        httpx.Response(
            200,
            json={"ok": True, "data": {"bucket_name": "videos", "count": 4, "quota_limit": 10, "reset_at": future_reset}},
        ),
        # Explicit denial {"allowed": False}
        httpx.Response(200, json={"allowed": False, "window_ends_at": future_reset}),
        # Incomplete counter-less payload -> raises INCOMPLETE_QUOTA_PAYLOAD (is_transient=True)
        httpx.Response(200, json={"status": "ok"}),
    ]

    def _rpc_handler(_request: httpx.Request) -> httpx.Response:
        return rpc_responses.pop(0)

    client = SupabaseClient(
        "https://example.supabase.co",
        "anon",
        client=httpx.Client(transport=httpx.MockTransport(_rpc_handler)),
        retry_backoff=0.0,
    )
    qb_list = client.consume_quota(sess, "videos", amount=1, limit=10)
    assert qb_list.used == 3 and qb_list.limit == 10 and qb_list.remaining == 7 and qb_list.resets_at is not None

    qb_nested = client.consume_quota(sess, "videos", amount=1, limit=10)
    assert qb_nested.used == 4 and qb_nested.remaining == 6 and qb_nested.resets_at == future_reset

    qb_denied = client.consume_quota(sess, "videos", amount=1, limit=10)
    assert qb_denied.used == 10 and qb_denied.remaining == 0 and qb_denied.resets_at == future_reset

    with pytest.raises(SupabaseAuthError) as exc_info:
        client.consume_quota(sess, "videos", amount=1, limit=10)
    assert exc_info.value.error_code == "INCOMPLETE_QUOTA_PAYLOAD"
    assert exc_info.value.is_transient is True


def test_consume_quota_401_token_refresh_retry_and_transient_error_safety(tmp_path):
    """401 on consume_quota refreshes access_token and retries; transient/incomplete errors never exhaust 2/10."""
    from ggu_vdod.auth.models import AuthSession, AuthState, QuotaBucket, UserProfile
    from ggu_vdod.auth.service import reset_auth_service_for_tests
    from ggu_vdod.auth.supabase_client import SupabaseClient
    from ggu_vdod.auth.token_store import TokenStore
    from ggu_vdod.config.ameba import AmebaSupabaseConfig

    now_ts = int(time.time())
    future_reset = _future_iso(10)
    cfg = AmebaSupabaseConfig(url="https://example.supabase.co", anon_key="anon")
    prof = UserProfile("u-retry", "retry@example.com", "RetryUser", plan_tier="free")

    # Part A: 401 on first consume_quota -> refreshes token (preserving refresh_token) -> retries and succeeds
    calls = {"rpc_tokens": [], "refresh": 0}

    def _handler_401(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rest/v1/rpc/consume_quota":
            auth_hdr = request.headers.get("Authorization", "")
            calls["rpc_tokens"].append(auth_hdr)
            if auth_hdr == "Bearer stale-jwt":
                return httpx.Response(401, json={"message": "JWT expired"})
            return httpx.Response(
                200,
                json={"bucket": "videos", "used": 3, "limit": 10, "remaining": 7, "resets_at": future_reset},
            )
        if request.url.path == "/auth/v1/token":
            calls["refresh"] += 1
            return httpx.Response(
                200,
                json={
                    "access_token": "fresh-jwt",
                    "expires_in": 3600,
                    "user": {"id": "u-retry", "email": "retry@example.com"},
                },
            )
        return httpx.Response(200, json=[])

    store1 = TokenStore(vault_path=tmp_path / "vault_401.dpapi")
    store1.save(
        AuthSession("stale-jwt", "keep-refresh-tok", now_ts + 3600, "u-retry", "retry@example.com", "email", now_ts),
        prof,
        {"videos": QuotaBucket("videos", used=2, limit=10, remaining=8, resets_at=future_reset)},
    )
    client1 = SupabaseClient(
        cfg.url, cfg.anon_key, client=httpx.Client(transport=httpx.MockTransport(_handler_401)), retry_backoff=0.0
    )
    svc1 = reset_auth_service_for_tests(unlocked=False, config=cfg, client=client1, token_store=store1)
    assert svc1.try_restore_session(now=now_ts, refresh_in_background=False) == AuthState.SIGNED_IN

    updated = svc1.consume_quota("videos", 1)
    assert calls["refresh"] == 1
    assert calls["rpc_tokens"] == ["Bearer stale-jwt", "Bearer fresh-jwt"]
    assert updated.used == 3 and updated.remaining == 7
    assert svc1.session is not None
    assert svc1.session.access_token == "fresh-jwt"
    assert svc1.session.refresh_token == "keep-refresh-tok"

    # Part B: Transient 500 RPC error on 2/10 user does NOT falsely exhaust quota
    def _handler_500(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rest/v1/rpc/consume_quota":
            return httpx.Response(500, json={"message": "Internal server error"})
        return httpx.Response(200, json=[])

    store2 = TokenStore(vault_path=tmp_path / "vault_500.dpapi")
    store2.save(
        AuthSession("live-jwt", "ref-2", now_ts + 3600, "u-retry", "retry@example.com", "email", now_ts),
        prof,
        {"videos": QuotaBucket("videos", used=2, limit=10, remaining=8, resets_at=future_reset)},
    )
    client2 = SupabaseClient(
        cfg.url, cfg.anon_key, client=httpx.Client(transport=httpx.MockTransport(_handler_500)), retry_backoff=0.0
    )
    svc2 = reset_auth_service_for_tests(unlocked=False, config=cfg, client=client2, token_store=store2)
    assert svc2.try_restore_session(now=now_ts, refresh_in_background=False) == AuthState.SIGNED_IN

    optimistic = svc2.consume_quota("videos", 1)
    assert optimistic.used == 3
    assert optimistic.limit == 10
    assert optimistic.remaining == 7
    assert optimistic.resets_at == future_reset
    assert svc2.entitlements.check_video_download("720p").allowed is True


def test_account_popover_live_quota_countdown_and_refresh(qt_app, tmp_path):
    """AccountPopover shows real countdown for active buckets, hides at 0, and silently refreshes."""
    from ggu_vdod.auth.models import AuthSession, AuthState, QuotaBucket, UserProfile
    from ggu_vdod.auth.service import reset_auth_service_for_tests
    from ggu_vdod.auth.supabase_client import SupabaseClient
    from ggu_vdod.auth.token_store import TokenStore
    from ggu_vdod.config.ameba import AmebaSupabaseConfig
    from ggu_vdod.ui.qt.account_popover import AccountPopover

    future_7h = _future_iso(7.25)
    now_ts = int(time.time())
    fetch_count = {"quotas": 0}

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rest/v1/profiles":
            return httpx.Response(
                200,
                json=[{"id": "u-pop", "email": "pop@example.com", "display_name": "PopUser", "plan_tier": "free"}],
            )
        if request.url.path == "/rest/v1/usage_quotas":
            fetch_count["quotas"] += 1
            return httpx.Response(
                200,
                json=[
                    {"bucket": "videos", "used_count": 3, "resets_at": future_7h},
                    {"bucket": "images", "used_count": 0, "resets_at": None},
                ],
            )
        return httpx.Response(200, json={})

    cfg = AmebaSupabaseConfig(url="https://example.supabase.co", anon_key="anon")
    client = SupabaseClient(
        cfg.url, cfg.anon_key, client=httpx.Client(transport=httpx.MockTransport(_handler)), retry_backoff=0.0
    )
    store = TokenStore(vault_path=tmp_path / "pop_live.dpapi")
    store.save(
        AuthSession("tok-p", "ref-p", now_ts + 3600, "u-pop", "pop@example.com", "email", now_ts),
        UserProfile("u-pop", "pop@example.com", "PopUser", plan_tier="free"),
        {
            "videos": QuotaBucket("videos", used=2, limit=10, remaining=8, resets_at=future_7h),
            "images": QuotaBucket("images", used=0, limit=30, remaining=30, resets_at=None),
        },
    )
    svc = reset_auth_service_for_tests(unlocked=False, config=cfg, client=client, token_store=store)
    assert svc.try_restore_session(now=now_ts, refresh_in_background=False) == AuthState.SIGNED_IN

    pop = AccountPopover(svc)
    try:
        pop.show()
        qt_app.processEvents()
        assert pop.videos_meter.value_lbl.text() == "2/10"
        assert pop.videos_meter.reset_lbl.isHidden() is False
        assert "7h" in pop.videos_meter.reset_lbl.text()
        assert "24h 0m" not in pop.videos_meter.reset_lbl.text()
        assert pop.images_meter.value_lbl.text() == "0/30"
        assert pop.images_meter.reset_lbl.isHidden() is True

        # Silent refresh updates meter live from Supabase
        pop.trigger_silent_refresh(min_interval_seconds=0.0)
        deadline = time.monotonic() + 3.0
        while pop.videos_meter.value_lbl.text() != "3/10" and time.monotonic() < deadline:
            qt_app.processEvents()
            time.sleep(0.01)
        assert fetch_count["quotas"] == 1
        assert pop.videos_meter.value_lbl.text() == "3/10"
        assert "7h" in pop.videos_meter.reset_lbl.text()
    finally:
        pop.close()
        pop.deleteLater()
        qt_app.processEvents()


def test_main_window_free_two_of_ten_start_download_allowed_not_blocked(qt_app, tmp_path):
    """End-to-end QtMainWindow._start_download() for Free user at 2/10 videos allows 720p download & consumes once."""
    from types import SimpleNamespace

    from ggu_vdod.auth.models import AuthSession, AuthState, QuotaBucket, UserProfile
    from ggu_vdod.auth.service import reset_auth_service_for_tests
    from ggu_vdod.auth.supabase_client import SupabaseClient
    from ggu_vdod.auth.token_store import TokenStore
    from ggu_vdod.config.ameba import AmebaSupabaseConfig
    from ggu_vdod.ui.qt.main_window import QtMainWindow

    future_6h = _future_iso(6)
    now_ts = int(time.time())
    rpc_calls = {"count": 0}

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rest/v1/rpc/consume_quota":
            rpc_calls["count"] += 1
            return httpx.Response(
                200,
                json={"bucket": "videos", "used": 3, "limit": 10, "remaining": 7, "resets_at": future_6h},
            )
        return httpx.Response(200, json=[])

    cfg = AmebaSupabaseConfig(url="https://example.supabase.co", anon_key="anon")
    client = SupabaseClient(
        cfg.url, cfg.anon_key, client=httpx.Client(transport=httpx.MockTransport(_handler)), retry_backoff=0.0
    )
    store = TokenStore(vault_path=tmp_path / "mw_2_10.dpapi")
    store.save(
        AuthSession("tok-mw", "ref-mw", now_ts + 3600, "u-xerum-mw", "xerum@example.com", "email", now_ts),
        UserProfile("u-xerum-mw", "xerum@example.com", "XerumGG", plan_tier="free"),
        {
            "videos": QuotaBucket("videos", used=2, limit=10, remaining=8, resets_at=future_6h),
            "images": QuotaBucket("images", used=5, limit=30, remaining=25, resets_at=future_6h),
            "conversions": QuotaBucket("conversions", used=1, limit=15, remaining=14, resets_at=future_6h),
        },
    )
    svc = reset_auth_service_for_tests(unlocked=False, config=cfg, client=client, token_store=store)
    assert svc.try_restore_session(now=now_ts, refresh_in_background=False) == AuthState.SIGNED_IN

    with patch.object(QtMainWindow, "_run_scheduled_update_check", lambda _self: None):
        win = QtMainWindow(
            settings={
                "last_update_check": now_ts,
                "quality": "720p",
                "output_format": "mov",
                "output_dir": str(tmp_path),
            },
            persist_settings=False,
        )
    try:
        scheduled_timer = getattr(win, "_scheduled_update_timer", None)
        if scheduled_timer is not None:
            scheduled_timer.stop()
        win.url_text.setPlainText("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        win.video_radio.setChecked(True)
        win.quality_combo.setCurrentText("720p")

        fake_worker = MagicMock()
        fake_worker.isRunning.return_value = False
        with (
            patch.object(win, "_check_gate_or_prompt") as gate_spy,
            patch.object(win, "_ensure_cookie_file_consent", return_value=True),
            patch("shutil.disk_usage", return_value=SimpleNamespace(free=10 * 1024 * 1024 * 1024)),
            patch("ggu_vdod.ui.qt.main_window.QtDownloadWorker", return_value=fake_worker),
        ):
            win._start_download()

        gate_spy.assert_not_called()
        fake_worker.start.assert_called_once()
        assert rpc_calls["count"] == 1
        assert svc.quotas["videos"].used == 3
        assert svc.quotas["videos"].remaining == 7
    finally:
        win._download_worker = None
        win._force_quit = True
        win.close()
        win.deleteLater()
        qt_app.processEvents()
