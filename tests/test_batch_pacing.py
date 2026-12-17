"""Unit & integration tests for Upgrade 1: Universal Anti-429 & Large-Batch Pacing."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import email.message
import io
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from unittest.mock import patch
import urllib.error

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from ggu_vdod.config import manager as config_manager
from ggu_vdod.config import paths as config_paths
from ggu_vdod.config import store as config_store
from ggu_vdod.core.pacing import (
    DomainPacer,
    get_domain_pacer,
    is_rate_limit_error,
    normalize_batch_pacing,
    normalize_domain,
    parse_retry_after,
    reset_domain_pacer,
)
from ggu_vdod.image_downloader.downloader import (
    ImageDownloader,
    build_gallery_dl_pacing_args,
)
from ggu_vdod.image_downloader.models import ImageAsset


class _FakeClock:
    """Deterministic virtual clock paired with an advancing sleep function."""

    def __init__(self, start: float = 1000.0) -> None:
        self._lock = threading.Lock()
        self.now = float(start)
        self.sleeps: list[float] = []

    def clock(self) -> float:
        with self._lock:
            return self.now

    def sleep(self, seconds: float) -> None:
        with self._lock:
            self.sleeps.append(float(seconds))
            self.now += float(seconds)

    def advance(self, seconds: float) -> None:
        with self._lock:
            self.now += float(seconds)


# ---------------------------------------------------------------------------
# 1. Domain normalization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "youtube.com"),
        ("https://m.youtube.com/shorts/abc123", "youtube.com"),
        ("https://youtu.be/dQw4w9WgXcQ", "youtube.com"),
        ("https://music.youtube.com/watch?v=xyz", "youtube.com"),
        ("https://www.youtube-nocookie.com/embed/xyz", "youtube.com"),
        ("https://twitter.com/user/status/123", "x.com"),
        ("https://mobile.twitter.com/user/status/123", "x.com"),
        ("https://www.x.com/user/status/123", "x.com"),
        ("https://fxtwitter.com/user/status/123", "x.com"),
        ("https://www.instagram.com/p/ABC/", "instagram.com"),
        ("https://m.instagram.com/reel/XYZ/", "instagram.com"),
        ("https://instagr.am/p/ABC/", "instagram.com"),
        ("https://www.tiktok.com/@creator/video/1", "tiktok.com"),
        ("https://vm.tiktok.com/ZM123/", "tiktok.com"),
        ("https://vt.tiktok.com/ZS456/", "tiktok.com"),
        ("https://vimeo.com/123456", "vimeo.com"),
        ("https://player.vimeo.com/video/123456", "vimeo.com"),
        ("https://soundcloud.com/artist/track", "soundcloud.com"),
        ("https://m.soundcloud.com/artist/track", "soundcloud.com"),
        ("https://on.soundcloud.com/abc", "soundcloud.com"),
        ("https://www.artstation.com/artwork/abc", "artstation.com"),
        ("https://cdna.artstation.com/p/assets/images/001.jpg", "artstation.com"),
        ("https://artist.artstation.com/projects/abc", "artstation.com"),
        ("https://www.pixiv.net/artworks/123", "pixiv.net"),
        ("https://cdn.example.org:8443/gallery/img.png", "cdn.example.org"),
        ("files.myblog.net/photo.jpg", "files.myblog.net"),
        ("https://m.com/page", "m.com"),
        ("http://localhost:8000/img.png", "localhost"),
        ("", "unknown"),
    ],
)
def test_normalize_domain_universal_and_unknown_hosts(raw: str, expected: str):
    assert normalize_domain(raw) == expected


# ---------------------------------------------------------------------------
# 2. Batch-aware jitter tiers & yt-dlp sleep opts across modes
# ---------------------------------------------------------------------------


def test_auto_mode_tiers_and_ytdlp_sleep_opts():
    pacer = DomainPacer()

    # Tier 1: 1-5 items -> 0s delay, empty yt-dlp sleep opts
    for count in (1, 3, 5):
        plan = pacer.get_plan("https://www.youtube.com/watch?v=1", batch_count=count, mode="auto")
        assert plan.host == "youtube.com"
        assert plan.tier == 1
        assert (plan.min_jitter_seconds, plan.max_jitter_seconds) == (0.0, 0.0)
        assert plan.ytdlp_sleep_opts == {}

    # Tier 2: 6-25 items -> 1.5-3.0s jitter + sleep_interval_requests=1.0, sleep_interval_subtitles=2.0
    for count in (6, 15, 25):
        plan = pacer.get_plan("https://instagram.com/p/1", batch_count=count, mode="auto")
        assert plan.tier == 2
        assert (plan.min_jitter_seconds, plan.max_jitter_seconds) == (1.5, 3.0)
        assert plan.ytdlp_sleep_opts == {
            "sleep_interval_requests": 1.0,
            "sleep_interval_subtitles": 2.0,
        }

    # Tier 3: 26+ items (e.g. 500-video playlist) -> 3.0-6.0s jitter + sleep_interval_requests=1.5, max_sleep_interval=6.0
    for count in (26, 100, 500):
        plan = pacer.get_plan("https://tiktok.com/@u/video/1", batch_count=count, mode="auto")
        assert plan.tier == 3
        assert (plan.min_jitter_seconds, plan.max_jitter_seconds) == (3.0, 6.0)
        assert plan.ytdlp_sleep_opts == {
            "sleep_interval_requests": 1.5,
            "max_sleep_interval": 6.0,
            "sleep_interval_subtitles": 2.0,
        }


def test_gentle_and_off_modes_plans_and_apply_ytdlp_opts():
    pacer = DomainPacer()

    # Gentle mode protects even 1-5 item batches
    plan_small = pacer.get_plan("vimeo.com", batch_count=2, mode="gentle")
    assert plan_small.tier == 2
    assert (plan_small.min_jitter_seconds, plan_small.max_jitter_seconds) == (1.5, 3.0)
    assert plan_small.ytdlp_sleep_opts == {
        "sleep_interval_requests": 1.0,
        "sleep_interval_subtitles": 2.0,
    }

    plan_med = pacer.get_plan("vimeo.com", batch_count=6, mode="gentle")
    assert plan_med.tier == 3
    assert (plan_med.min_jitter_seconds, plan_med.max_jitter_seconds) == (3.0, 6.0)
    assert plan_med.ytdlp_sleep_opts == {
        "sleep_interval_requests": 1.5,
        "max_sleep_interval": 6.0,
        "sleep_interval_subtitles": 2.0,
    }

    # Off mode disables proactive jitter and sleep opts even for 500 items
    plan_off = pacer.get_plan("youtube.com", batch_count=500, mode="off")
    assert plan_off.tier == 0
    assert (plan_off.min_jitter_seconds, plan_off.max_jitter_seconds) == (0.0, 0.0)
    assert plan_off.ytdlp_sleep_opts == {}

    # apply_ytdlp_sleep_opts merges cleanly onto existing ydl_opts
    ydl_opts = {"quiet": True}
    pacer.apply_ytdlp_sleep_opts(ydl_opts, "https://youtu.be/abc", batch_count=40, mode="auto")
    assert ydl_opts == {
        "quiet": True,
        "sleep_interval_requests": 1.5,
        "max_sleep_interval": 6.0,
        "sleep_interval_subtitles": 2.0,
    }


def test_jittered_gapping_between_job_starts_per_domain():
    fc = _FakeClock(start=100.0)
    pacer = DomainPacer(
        clock_fn=fc.clock,
        sleep_fn=fc.sleep,
        random_uniform_fn=lambda lo, hi: (lo + hi) / 2.0,
    )

    # Small batch (3 items) -> instant start, zero sleeps
    for _ in range(3):
        waited = pacer.wait_before_start("https://youtube.com/watch?v=1", batch_count=3, mode="auto")
        assert waited == 0.0
    assert fc.sleeps == []

    # Medium batch (10 items) -> first starts immediately, subsequent gapped by 2.25s (midpoint of 1.5..3.0)
    w1 = pacer.wait_before_start("https://instagram.com/p/1", batch_count=10, mode="auto")
    w2 = pacer.wait_before_start("https://instagram.com/p/2", batch_count=10, mode="auto")
    w3 = pacer.wait_before_start("https://instagram.com/p/3", batch_count=10, mode="auto")
    assert w1 == 0.0
    assert w2 == pytest.approx(2.25)
    assert w3 == pytest.approx(2.25)

    # Unrelated host (vimeo.com) is completely unaffected by instagram.com's jitter slots
    w_vimeo = pacer.wait_before_start("https://vimeo.com/1", batch_count=1, mode="auto")
    assert w_vimeo == 0.0

    # Large batch (30 items) -> gapped by 4.5s (midpoint of 3.0..6.0)
    w_big1 = pacer.wait_before_start("https://soundcloud.com/a/1", batch_count=30, mode="auto")
    w_big2 = pacer.wait_before_start("https://soundcloud.com/a/2", batch_count=30, mode="auto")
    assert w_big1 == 0.0
    assert w_big2 == pytest.approx(4.5)


def test_batch_registration_and_playlist_expansion_counts():
    pacer = DomainPacer()
    counts = pacer.register_batch(
        [
            "https://youtu.be/1",
            "https://www.youtube.com/watch?v=2",
            "https://vimeo.com/1",
        ]
    )
    assert counts == {"youtube.com": 2, "vimeo.com": 1}
    assert pacer.get_plan("youtube.com").tier == 1

    # Playlist expands from 1 URL to 50 entries (+49)
    updated = pacer.increment_domain_batch_count("https://m.youtube.com/playlist?list=PL1", 49)
    assert updated == 51
    assert pacer.get_plan("youtube.com").tier == 3

    pacer.release_batch(["https://youtu.be/1", "https://vimeo.com/1"])
    assert pacer.get_domain_batch_count("youtube.com") == 50
    assert pacer.get_domain_batch_count("vimeo.com") == 0


# ---------------------------------------------------------------------------
# 3. 429 / Retry-After / Bot-Check Detection, Escalation, Decay & Thread Safety
# ---------------------------------------------------------------------------


def test_is_rate_limit_error_and_parse_retry_after():
    assert is_rate_limit_error("HTTP Error 429: Too Many Requests")
    assert is_rate_limit_error("rate limit exceeded for host")
    assert is_rate_limit_error("Sign in to confirm you're not a bot")
    assert is_rate_limit_error("Please wait a few minutes before you try again")
    assert is_rate_limit_error("Cloudflare anti-bot challenge")
    assert is_rate_limit_error("generic failure", status_code=429)

    # Non-rate-limit errors & URLs containing 429 must NOT false-positive
    assert not is_rate_limit_error("HTTP Error 404: Not Found for https://example.com/item?id=429")
    assert not is_rate_limit_error("quota_exhausted: rolling 24h quota reached")

    # Numeric Retry-After
    assert parse_retry_after("45") == pytest.approx(45.0)
    assert parse_retry_after(12.5) == pytest.approx(12.5)
    assert parse_retry_after({"Retry-After": "30"}) == pytest.approx(30.0)
    assert parse_retry_after("HTTP 429; Retry-After: 42 seconds") == pytest.approx(42.0)

    # HTTP-date Retry-After
    now_utc = datetime(2026, 10, 21, 7, 27, 0, tzinfo=timezone.utc)
    http_date = "Wed, 21 Oct 2026 07:28:00 GMT"
    assert parse_retry_after(http_date, now_utc=now_utc) == pytest.approx(60.0)
    assert parse_retry_after({"retry-after": http_date}, now_utc=now_utc) == pytest.approx(60.0)

    # HTTPError with Retry-After header
    hdrs = email.message.Message()
    hdrs["Retry-After"] = "27"
    http_err = urllib.error.HTTPError(
        "https://artstation.com/img.png", 429, "Too Many Requests", hdrs, None
    )
    assert is_rate_limit_error(http_err)
    assert parse_retry_after(http_err) == pytest.approx(27.0)


def test_cooldown_escalation_decay_and_log_message_format():
    fc = _FakeClock(start=500.0)
    pacer = DomainPacer(clock_fn=fc.clock, sleep_fn=fc.sleep)
    logs: list[str] = []

    # Escalating schedule: 15 -> 30 -> 60 -> 120 -> 120 (capped)
    expected_steps = (15.0, 30.0, 60.0, 120.0, 120.0)
    for expected in expected_steps:
        event = pacer.record_rate_limit("https://www.youtube.com/watch?v=abc", on_log=logs.append)
        assert event.host == "youtube.com"
        assert event.seconds == expected
        assert event.message == f"Pacing: cooling down youtube.com for {int(expected)}s (rate-limit protection)"
        assert pacer._domain_cooldown_until["youtube.com"] == pytest.approx(fc.clock() + expected)

    assert logs[0] == "Pacing: cooling down youtube.com for 15s (rate-limit protection)"
    assert logs[3] == "Pacing: cooling down youtube.com for 120s (rate-limit protection)"

    # Current escalation step is capped at index 3 (next 429 would be 120s)
    assert pacer.get_escalation_step("youtube.com") == 3

    # 1 or 2 successes do NOT decay yet
    assert pacer.record_success("youtube.com") == 3
    assert pacer.record_success("youtu.be") == 3
    # 3rd consecutive success decays step 3 -> 2 (60s)
    assert pacer.record_success("m.youtube.com") == 2

    ev_after_decay = pacer.record_rate_limit("youtube.com")
    assert ev_after_decay.seconds == 60.0

    # 6 more consecutive successes decay step 3 -> 2 -> 1 (30s)
    for _ in range(6):
        pacer.record_success("youtube.com")
    assert pacer.get_escalation_step("youtube.com") == 1
    ev_30 = pacer.record_rate_limit("youtube.com")
    assert ev_30.seconds == 30.0

    # Retry-After overrides schedule
    ev_ra = pacer.record_rate_limit("instagram.com", headers={"Retry-After": "45"})
    assert ev_ra.from_retry_after is True
    assert ev_ra.seconds == 45.0
    assert ev_ra.message == "Pacing: cooling down instagram.com for 45s (rate-limit protection)"


def test_shared_cooldown_across_concurrent_threads_and_isolation():
    fc = _FakeClock(start=200.0)
    pacer = DomainPacer(clock_fn=fc.clock, sleep_fn=fc.sleep)
    logs: list[str] = []

    # Worker 1 hits 429 on x.com -> sets shared cooldown
    pacer.record_rate_limit("https://twitter.com/u/status/1", on_log=logs.append)
    assert pacer.get_cooldown_remaining("x.com") == pytest.approx(15.0)

    barrier = threading.Barrier(4)
    results: dict[str, float] = {}
    res_lock = threading.Lock()

    def _worker(name: str, url: str) -> None:
        barrier.wait()
        waited = pacer.wait_before_start(url, batch_count=1, mode="auto", on_log=logs.append)
        with res_lock:
            results[name] = waited

    threads = [
        threading.Thread(target=_worker, args=("x_sibling_1", "https://x.com/u/status/2")),
        threading.Thread(target=_worker, args=("x_sibling_2", "https://mobile.twitter.com/u/status/3")),
        threading.Thread(target=_worker, args=("x_sibling_3", "https://fxtwitter.com/u/status/4")),
        threading.Thread(target=_worker, args=("other_host", "https://vimeo.com/999")),
    ]
    for t_obj in threads:
        t_obj.start()
    for t_obj in threads:
        t_obj.join(timeout=5.0)

    # Other domain is never blocked by x.com's cooldown
    assert results["other_host"] == 0.0
    # At least one sibling waited out the shared cooldown and clock advanced past cooldown_until
    assert fc.clock() >= 215.0
    assert any(results[k] > 0.0 for k in ("x_sibling_1", "x_sibling_2", "x_sibling_3"))
    assert any("Pacing: cooling down x.com for" in line for line in logs)


def test_cancel_event_interrupts_cooldown_wait_promptly():
    pacer = DomainPacer()
    pacer.record_rate_limit("example.org", retry_after=120)
    cancel_ev = threading.Event()

    def _trigger_cancel() -> None:
        time.sleep(0.08)
        cancel_ev.set()

    canceller = threading.Thread(target=_trigger_cancel, daemon=True)
    canceller.start()
    t0 = time.monotonic()
    pacer.wait_before_start("example.org", cancel_event=cancel_ev)
    elapsed = time.monotonic() - t0
    canceller.join(timeout=1.0)
    assert elapsed < 1.0


def test_off_mode_disables_proactive_jitter_but_honors_429_cooldown_by_default():
    fc = _FakeClock(start=10.0)
    pacer = DomainPacer(clock_fn=fc.clock, sleep_fn=fc.sleep)

    # No 429 -> off mode has zero proactive wait even for 100 items
    assert pacer.wait_before_start("youtube.com", batch_count=100, mode="off") == 0.0
    assert pacer.wait_before_start("youtube.com", batch_count=100, mode="off") == 0.0
    assert fc.sleeps == []

    # Explicit 429 -> reactive cooldown still protects by default
    pacer.record_rate_limit("youtube.com", retry_after=15)
    waited = pacer.wait_before_start("youtube.com", batch_count=100, mode="off")
    assert waited == pytest.approx(15.0)

    # honor_cooldown=False allows explicit bypass
    pacer.record_rate_limit("youtube.com", retry_after=30)
    assert pacer.wait_before_start("youtube.com", batch_count=100, mode="off", honor_cooldown=False) == 0.0


# ---------------------------------------------------------------------------
# 4. Config persistence & normalization
# ---------------------------------------------------------------------------


def test_config_batch_pacing_defaults_normalization_and_persistence(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_file = cfg_dir / "config.json"

    monkeypatch.setattr(config_paths, "CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(config_paths, "CONFIG_FILE", str(cfg_file))
    monkeypatch.setattr(config_store, "CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(config_store, "CONFIG_FILE", str(cfg_file))
    monkeypatch.setattr(config_manager, "load_config", config_store.load_config)
    monkeypatch.setattr(config_manager, "save_config", config_store.save_config)
    if hasattr(config_paths, "set_active_config_dir"):
        prev = getattr(config_paths, "_ACTIVE_CONFIG_DIR", None)
        config_paths.set_active_config_dir(str(cfg_dir))
    else:
        prev = None

    try:
        assert config_manager.default_settings()["batch_pacing"] == "auto"
        assert normalize_batch_pacing("GENTLE") == "gentle"
        assert normalize_batch_pacing("off") == "off"
        assert normalize_batch_pacing("bogus") == "auto"
        assert normalize_batch_pacing(None) == "auto"

        mgr = config_manager.SettingsManager()
        assert mgr.get("batch_pacing") == "auto"
        mgr.set("batch_pacing", "GENTLE")
        assert mgr.get("batch_pacing") == "gentle"
        mgr.save()

        reloaded = config_manager.SettingsManager()
        assert reloaded.get("batch_pacing") == "gentle"

        reloaded.set("batch_pacing", "invalid-value")
        assert reloaded.get("batch_pacing") == "auto"
    finally:
        if hasattr(config_paths, "set_active_config_dir"):
            config_paths.set_active_config_dir(prev)


# ---------------------------------------------------------------------------
# 5. Advanced drawer Qt UI control
# ---------------------------------------------------------------------------


def test_qt_advanced_drawer_batch_pacing_control():
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QSystemTrayIcon
    from ggu_vdod.services.i18n import i18n
    from ggu_vdod.ui.qt.application import create_qt_application
    from ggu_vdod.ui.qt.main_window import QtMainWindow

    app = create_qt_application([])
    prev_lang = i18n.get_active_language()
    i18n.set_language("en", save_pref=False)

    with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False), \
            patch.object(QtMainWindow, "_run_scheduled_update_check", lambda _self: None):
        win = QtMainWindow(
            settings={"last_update_check": int(time.time()), "batch_pacing": "gentle"},
            persist_settings=False,
        )
        timer = getattr(win, "_scheduled_update_timer", None)
        if timer is not None:
            timer.stop()

    try:
        assert hasattr(win, "batch_pacing_combo")
        items = [win.batch_pacing_combo.itemData(i) for i in range(win.batch_pacing_combo.count())]
        assert items == ["auto", "gentle", "off"]
        assert win.batch_pacing_combo.currentData() == "gentle"
        assert win._settings_from_ui()["batch_pacing"] == "gentle"

        # Non-default batch_pacing counts as an Advanced override
        count_gentle = win._count_advanced_overrides()
        assert count_gentle >= 1

        # Switch to off
        off_idx = win.batch_pacing_combo.findData("off")
        win.batch_pacing_combo.setCurrentIndex(off_idx)
        assert win._settings_from_ui()["batch_pacing"] == "off"

        # Reset restores default "auto" and drops the override count
        win._reset_advanced_defaults()
        assert win.batch_pacing_combo.currentData() == "auto"
        assert win._settings_from_ui()["batch_pacing"] == "auto"

        # Retranslation updates labels cleanly
        i18n.set_language("es", save_pref=False)
        win._retranslate_ui()
        assert win.batch_pacing_lbl.text() != ""
        assert win.batch_pacing_combo.itemText(0) != ""
    finally:
        i18n.set_language(prev_lang, save_pref=False)
        try:
            app.removeEventFilter(win)
        except Exception:
            pass
        try:
            win.force_close()
            win.deleteLater()
        except RuntimeError:
            pass
        app.sendPostedEvents(None, int(QEvent.Type.DeferredDelete))
        app.processEvents()


# ---------------------------------------------------------------------------
# 6. ImageDownloader integration (direct HTTP + gallery-dl)
# ---------------------------------------------------------------------------


def _fake_png_bytes() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (24, 24), (20, 140, 220)).save(buf, format="PNG")
    return buf.getvalue()


def test_image_downloader_batch_jitter_and_429_recovery(tmp_path, monkeypatch):
    fc = _FakeClock(start=1000.0)
    pacer = DomainPacer(
        clock_fn=fc.clock,
        sleep_fn=fc.sleep,
        random_uniform_fn=lambda lo, hi: (lo + hi) / 2.0,
    )
    png_data = _fake_png_bytes()
    logs: list[str] = []

    # Force urllib backend so we can mock deterministically without httpx/curl_cffi network
    monkeypatch.setattr(
        "ggu_vdod.image_downloader.downloader._has_module",
        lambda name: name == "PIL",
    )

    call_counts: dict[str, int] = {}

    def _fake_stream(self_dl, url, headers, part_path, asset, timeout, verify_ssl):
        call_counts[url] = call_counts.get(url, 0) + 1
        if url.endswith("/img_0.png") and call_counts[url] == 1:
            hdrs = email.message.Message()
            hdrs["Retry-After"] = "18"
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", hdrs, None)
        part_path.write_bytes(png_data)
        import hashlib

        return hashlib.sha256(png_data).hexdigest(), "image/png", len(png_data)

    monkeypatch.setattr(ImageDownloader, "_stream_to_part_urllib_sync", _fake_stream)

    # 6 items on cdna.artstation.com -> normalized to artstation.com -> tier 2 (1.5-3.0s jitter)
    assets = [
        ImageAsset(
            url=f"https://cdna.artstation.com/p/assets/img_{i}.png",
            source_url="https://www.artstation.com/artwork/xyz",
            filename=f"img_{i}.png",
            engine="gallery-dl",
        )
        for i in range(6)
    ]

    dl = ImageDownloader(
        {"output_dir": str(tmp_path), "parallel_streams": 2, "dedupe_sha256": False},
        on_log=logs.append,
        pacer=pacer,
        batch_pacing="auto",
        rate_limit_retries=1,
    )
    results = asyncio.run(dl.download_all(assets))

    assert len(results) == 6
    assert all(r.status == "completed" for r in results)
    # 429 on img_0 triggered Retry-After=18s cooldown and logged the pacing line
    assert any(
        "Pacing: cooling down artstation.com for 18s (rate-limit protection)" in line
        for line in logs
    )
    # Cooldown (18s) + tier 2 jitter gaps (2.25s) occurred
    assert any(s == pytest.approx(18.0) for s in fc.sleeps)
    assert any(1.5 <= s <= 3.0 for s in fc.sleeps)
    # 6 successful downloads decayed the escalation step back to 0!
    assert pacer.get_escalation_step("artstation.com") == 0
    # Batch counts released cleanly after download_all finished
    assert pacer.get_domain_batch_count("artstation.com") == 0


def test_image_downloader_off_mode_skips_proactive_jitter(tmp_path, monkeypatch):
    fc = _FakeClock(start=500.0)
    pacer = DomainPacer(
        clock_fn=fc.clock,
        sleep_fn=fc.sleep,
        random_uniform_fn=lambda lo, hi: (lo + hi) / 2.0,
    )
    png_data = _fake_png_bytes()

    monkeypatch.setattr(
        "ggu_vdod.image_downloader.downloader._has_module",
        lambda name: name == "PIL",
    )

    def _fake_stream(self_dl, url, headers, part_path, asset, timeout, verify_ssl):
        part_path.write_bytes(png_data)
        import hashlib

        return hashlib.sha256(png_data).hexdigest(), "image/png", len(png_data)

    monkeypatch.setattr(ImageDownloader, "_stream_to_part_urllib_sync", _fake_stream)

    assets = [
        ImageAsset(url=f"https://example.org/p_{i}.png", filename=f"p_{i}.png")
        for i in range(8)
    ]
    dl = ImageDownloader(
        {"output_dir": str(tmp_path), "dedupe_sha256": False, "batch_pacing": "off"},
        pacer=pacer,
    )
    results = asyncio.run(dl.download_all(assets))
    assert all(r.status == "completed" for r in results)
    assert fc.sleeps == []


def test_gallery_dl_pacing_args_and_run_gallery_dl_429_cooldown(tmp_path, monkeypatch):
    fc = _FakeClock(start=300.0)
    pacer = DomainPacer(
        clock_fn=fc.clock,
        sleep_fn=fc.sleep,
        random_uniform_fn=lambda lo, hi: (lo + hi) / 2.0,
    )

    assert build_gallery_dl_pacing_args("artstation.com", batch_count=3, mode="auto", pacer=pacer) == []
    assert build_gallery_dl_pacing_args("artstation.com", batch_count=10, mode="auto", pacer=pacer) == [
        "--sleep", "1.5-3", "--sleep-request", "1",
    ]
    assert build_gallery_dl_pacing_args("artstation.com", batch_count=30, mode="auto", pacer=pacer) == [
        "--sleep", "3-6", "--sleep-request", "1.5",
    ]
    assert build_gallery_dl_pacing_args("artstation.com", batch_count=30, mode="off", pacer=pacer) == []

    monkeypatch.setattr("ggu_vdod.image_downloader.downloader.shutil.which", lambda name: "gallery-dl")

    captured_cmds: list[list[str]] = []
    attempts = {"count": 0}

    def _fake_run(cmd, **kwargs):
        captured_cmds.append(list(cmd))
        attempts["count"] += 1
        if attempts["count"] == 1:
            return subprocess.CompletedProcess(
                cmd, returncode=1, stdout="", stderr="HttpError: '429 Too Many Requests' for instagram.com"
            )
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr("ggu_vdod.image_downloader.downloader.subprocess.run", _fake_run)

    logs: list[str] = []
    urls = [f"https://www.instagram.com/p/post_{i}/" for i in range(6)]
    dl = ImageDownloader(
        {"output_dir": str(tmp_path)},
        on_log=logs.append,
        pacer=pacer,
        batch_pacing="auto",
        rate_limit_retries=1,
    )
    results = dl.run_gallery_dl(urls)

    assert len(results) == 6
    assert all(r.status == "completed" for r in results)
    # 6 items -> tier 2 gallery-dl pacing flags passed
    assert "--sleep" in captured_cmds[0]
    assert "1.5-3" in captured_cmds[0]
    assert "--sleep-request" in captured_cmds[0]
    # First 429 triggered 15s cooldown with exact log line
    assert any(
        "Pacing: cooling down instagram.com for 15s (rate-limit protection)" in line
        for line in logs
    )
    assert any(s == pytest.approx(15.0) for s in fc.sleeps)
    # Consecutive successes decayed escalation back down to 0
    assert pacer.get_escalation_step("instagram.com") == 0


def test_singleton_get_and_reset_domain_pacer():
    p = get_domain_pacer()
    reset_domain_pacer()
    p.record_rate_limit("soundcloud.com", retry_after=20)
    assert p.get_cooldown_remaining("soundcloud.com") > 0.0
    reset_domain_pacer("soundcloud.com")
    assert p.get_cooldown_remaining("soundcloud.com") == 0.0
