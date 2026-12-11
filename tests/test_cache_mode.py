"""Verification tests for Mode-Based Caching (Normal Mode vs Private Mode)."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from unittest.mock import patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))


def _snapshot_tree(root: Path) -> dict[str, tuple[int, int, bytes]]:
    """Capture relative path -> (size, mtime_ns, content) for every file under *root*."""
    if not root.exists():
        return {}
    snap: dict[str, tuple[int, int, bytes]] = {}
    for item in sorted(root.rglob("*")):
        if item.is_file():
            rel = item.relative_to(root).as_posix()
            st = item.stat()
            snap[rel] = (st.st_size, st.st_mtime_ns, item.read_bytes())
    return snap


@pytest.fixture
def isolated_cache_env(tmp_path, monkeypatch):
    """Isolate config dir, app cache dir, and CachePolicyManager singleton per test."""
    from ggu_vdod.config import manager, paths, store
    from ggu_vdod.core.cache_policy import reset_cache_policy_for_tests
    from ggu_vdod.services.crash import clear_in_memory_crash_reports
    from ggu_vdod.services.i18n import i18n

    app_data_root = tmp_path / "localappdata"
    app_data_root.mkdir(parents=True, exist_ok=True)
    cfg_dir = app_data_root / "GGU_VDOD"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    app_cache_dir = cfg_dir / "cache"
    cfg_file = cfg_dir / "config.json"
    hist_file = cfg_dir / "history.json"

    prev_profile = paths.get_active_profile() if hasattr(paths, "get_active_profile") else ""
    prev_config_dir = getattr(paths, "_ACTIVE_CONFIG_DIR", None)
    prev_lang = i18n.get_active_language()

    monkeypatch.setenv("LOCALAPPDATA", str(app_data_root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(app_data_root))
    monkeypatch.setenv("GGU_VDOD_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(paths, "CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(paths, "CONFIG_FILE", str(cfg_file))
    monkeypatch.setattr(store, "CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(store, "CONFIG_FILE", str(cfg_file))
    monkeypatch.setattr(store, "HISTORY_FILE", str(hist_file))
    monkeypatch.setattr(manager, "load_config", store.load_config)
    monkeypatch.setattr(manager, "save_config", store.save_config)
    if hasattr(paths, "set_active_config_dir"):
        paths.set_active_config_dir(str(cfg_dir))

    isolated_mgr = manager.SettingsManager()
    monkeypatch.setattr(manager, "settings_manager", isolated_mgr)
    i18n.set_language("en", save_pref=False)
    clear_in_memory_crash_reports()

    policy = reset_cache_policy_for_tests(app_cache_dir=app_cache_dir)
    try:
        yield {
            "tmp_path": tmp_path,
            "cfg_dir": cfg_dir,
            "app_cache_dir": app_cache_dir,
            "downloads_dir": tmp_path / "Downloads",
            "policy": policy,
            "settings_manager": isolated_mgr,
        }
    finally:
        reset_cache_policy_for_tests(app_cache_dir=None)
        clear_in_memory_crash_reports()
        i18n.set_language(prev_lang, save_pref=False)
        if hasattr(paths, "set_active_config_dir"):
            paths.set_active_config_dir(prev_config_dir)
        if hasattr(paths, "set_active_profile"):
            paths.set_active_profile(prev_profile or None)


def test_normal_mode_persistence(isolated_cache_env):
    """Normal Mode writes thumbnails, metadata, logs, crash reports, capabilities, and archive DB to disk."""
    from ggu_vdod.converter.registry import CapabilityCache
    from ggu_vdod.core.archive_db import ArchiveDB, ArchivedRecord
    from ggu_vdod.core.cache_policy import CacheMode
    from ggu_vdod.core.log_buffer import LogBuffer, PolicyLogFileController
    from ggu_vdod.preview.service import (
        cache_preview_metadata,
        cache_thumbnail_bytes,
        get_cached_preview_metadata,
        get_cached_thumbnail_bytes,
    )
    from ggu_vdod.services.crash import write_crash_report

    policy = isolated_cache_env["policy"]
    app_cache_dir = isolated_cache_env["app_cache_dir"]
    cfg_dir = isolated_cache_env["cfg_dir"]

    assert policy.mode == CacheMode.NORMAL
    assert not policy.is_private()
    assert policy.should_persist_history() is True
    assert policy.should_persist_logs() is True

    thumb_dir = policy.get_thumbnail_dir()
    assert thumb_dir == app_cache_dir / "thumbnails"
    assert thumb_dir.is_dir()

    meta_path = policy.get_metadata_cache_path("preview_metadata")
    assert meta_path == app_cache_dir / "preview_metadata.json"

    # Preview thumbnail + metadata persistence
    thumb_url = "https://example.invalid/thumb.jpg"
    thumb_bytes = b"\x89PNG\r\n\x1a\nnormal-thumb"
    saved_thumb = cache_thumbnail_bytes(thumb_url, thumb_bytes)
    assert saved_thumb is not None and saved_thumb.parent == thumb_dir and saved_thumb.is_file()
    assert get_cached_thumbnail_bytes(thumb_url) == thumb_bytes

    preview_url = "https://www.youtube.com/watch?v=normal123"
    saved_meta = cache_preview_metadata(preview_url, {"title": "Normal Video", "source": "YouTube"})
    assert saved_meta == meta_path and meta_path.is_file()
    loaded_meta = get_cached_preview_metadata(preview_url)
    assert loaded_meta is not None and loaded_meta["title"] == "Normal Video"

    # Capability cache persistence
    fake_bin = isolated_cache_env["tmp_path"] / "ffmpeg.exe"
    fake_bin.write_bytes(b"fake-ffmpeg-binary")
    cap_cache = CapabilityCache()
    cap_cache.put_cached("ffmpeg", str(fake_bin), {"available": True, "version": "7.0"})
    cap_disk = app_cache_dir / "converter_capabilities_v2.json"
    assert cap_disk.is_file()
    assert "ffmpeg" in json.loads(cap_disk.read_text(encoding="utf-8"))

    # LogBuffer + PolicyLogFileController + crash report persistence
    buf_log_file = app_cache_dir / "logs" / "buffer.log"
    buf = LogBuffer(log_file=buf_log_file)
    buf.append("[INFO] Normal log line")
    assert buf_log_file.is_file()
    assert "Normal log line" in buf_log_file.read_text(encoding="utf-8")

    test_logger = logging.getLogger("ggu_vdod.test.normal_mode")
    test_logger.setLevel(logging.INFO)
    controller = PolicyLogFileController(target_logger=test_logger, policy=policy)
    try:
        assert controller.is_attached is True
        test_logger.info("Normal controller log event")
        controller.handler.flush()
        default_log = app_cache_dir / "logs" / "ggu_vdod.log"
        assert default_log.is_file()
        assert "Normal controller log event" in default_log.read_text(encoding="utf-8")
    finally:
        controller.close()

    try:
        raise RuntimeError("Normal crash smoke")
    except RuntimeError as exc:
        crash_file = write_crash_report(type(exc), exc, exc.__traceback__, last_action="normal_smoke")
    assert crash_file is not None and Path(crash_file).is_file()
    assert Path(crash_file).parent == cfg_dir / "crashes"

    # ArchiveDB persistence
    db_path = cfg_dir / "archive.db"
    db = ArchiveDB(db_path=db_path)
    try:
        db.record_download(
            ArchivedRecord(
                media_key="youtube:normal123",
                extractor="youtube",
                video_id="normal123",
                url=preview_url,
                title="Normal Video",
                file_path=str(isolated_cache_env["downloads_dir"] / "normal.mp4"),
                height=1080,
                ext="mp4",
            )
        )
        assert db_path.is_file()
        rec = db.lookup("youtube:normal123")
        assert rec is not None and rec.title == "Normal Video"
    finally:
        db.close()


def test_private_mode_zero_trace_guarantee(isolated_cache_env):
    """Private Mode writes zero files in <tmp_app_cache> across preview, converter, logs, crash, and archive DB."""
    from ggu_vdod.app import apply_cli_profile_args, parse_cli_args
    from ggu_vdod.converter.models import ConversionEdge, ConversionRoute
    from ggu_vdod.converter.pipeline import ConversionPipeline
    from ggu_vdod.converter.probe import probe_file
    from ggu_vdod.converter.registry import CapabilityCache
    from ggu_vdod.core.archive_db import ArchiveDB, ArchivedRecord
    from ggu_vdod.core.cache_policy import CacheMode
    from ggu_vdod.core.log_buffer import LogBuffer, PolicyLogFileController
    from ggu_vdod.download.model import DownloadJob
    from ggu_vdod.preview.service import (
        cache_preview_metadata,
        cache_thumbnail_bytes,
        get_cached_preview_metadata,
        get_cached_thumbnail_bytes,
    )
    from ggu_vdod.services.crash import get_in_memory_crash_reports, write_crash_report

    policy = isolated_cache_env["policy"]
    app_cache_dir = isolated_cache_env["app_cache_dir"]
    cfg_dir = isolated_cache_env["cfg_dir"]
    tmp_path = isolated_cache_env["tmp_path"]

    # Seed pre-existing app_cache artifacts BEFORE switching to Private Mode
    app_cache_dir.mkdir(parents=True, exist_ok=True)
    sentinel_file = app_cache_dir / "sentinel.txt"
    sentinel_file.write_text("do-not-touch", encoding="utf-8")

    existing_bin = tmp_path / "existing_tool.exe"
    existing_bin.write_bytes(b"existing-tool-bytes")
    st_existing = existing_bin.stat()
    preexisting_caps = app_cache_dir / "converter_capabilities_v2.json"
    preexisting_caps.write_text(
        json.dumps(
            {
                "existing_tool": {
                    "binary_path": str(existing_bin),
                    "file_size": int(st_existing.st_size),
                    "mtime_ns": int(st_existing.st_mtime_ns),
                    "data": {"available": True, "readonly_ok": True},
                }
            }
        ),
        encoding="utf-8",
    )

    before_snapshot = _snapshot_tree(app_cache_dir)

    # Verify CLI --private switches the policy to PRIVATE
    parsed, _unknown = parse_cli_args(["--private"])
    apply_cli_profile_args(parsed)
    assert policy.mode == CacheMode.PRIVATE
    assert policy.is_private() is True
    assert policy.get_thumbnail_dir() is None
    assert policy.get_metadata_cache_path("preview_metadata") is None
    assert policy.should_persist_history() is False
    assert policy.should_persist_logs() is False

    # 1) Preview thumbnail & metadata stay in RAM LRU
    thumb_url = "https://example.invalid/private_thumb.jpg"
    thumb_data = b"\x89PNG\r\n\x1a\nprivate-thumb"
    assert cache_thumbnail_bytes(thumb_url, thumb_data) is None
    assert get_cached_thumbnail_bytes(thumb_url) == thumb_data

    priv_url = "https://www.youtube.com/watch?v=priv999"
    assert cache_preview_metadata(priv_url, {"title": "Secret Video", "source": "YouTube"}) is None
    cached_meta = get_cached_preview_metadata(priv_url)
    assert cached_meta is not None and cached_meta["title"] == "Secret Video"

    # 2) CapabilityCache reads pre-existing JSON read-only, never writes new entries to disk
    cap_cache = CapabilityCache()
    assert cap_cache.cache_path is None
    assert cap_cache.get_cached("existing_tool", str(existing_bin)) == {
        "available": True,
        "readonly_ok": True,
    }
    new_bin = tmp_path / "new_tool.exe"
    new_bin.write_bytes(b"new-tool-bytes")
    cap_cache.put_cached("new_tool", str(new_bin), {"available": True, "version": "1.2"})
    assert cap_cache.get_cached("new_tool", str(new_bin)) == {"available": True, "version": "1.2"}

    # 3) File probe caches in RAM without touching app_cache
    sample_txt = tmp_path / "sample.txt"
    sample_txt.write_text("private probe snippet", encoding="utf-8")
    probed = probe_file(sample_txt, run_ffprobe=False)
    assert probed.ext == "TXT"

    # 4) Converter pipeline routes TemporaryDirectory into ggu_private_* temp dir
    observed_sandboxes: list[Path] = []

    def _mock_handler(ctx):
        observed_sandboxes.append(ctx.sandbox_dir)
        ctx.dst_path.write_bytes(b"converted-private-payload")
        return ctx.dst_path

    pipeline = ConversionPipeline(handlers={"mock_txt": _mock_handler})
    try:
        route = ConversionRoute(
            src="txt",
            dst="md",
            edges=(ConversionEdge(src="txt", dst="md", handler_id="mock_txt", cost=1.0),),
            total_cost=1.0,
        )
        out_md = isolated_cache_env["downloads_dir"] / "converted.md"
        result_path = pipeline.execute(sample_txt, out_md, src_ext="txt", dst_ext="md", route=route)
        assert result_path == out_md and out_md.read_bytes() == b"converted-private-payload"
        assert len(observed_sandboxes) == 1
        assert any(part.startswith("ggu_private_") for part in observed_sandboxes[0].parts)
    finally:
        pipeline.shutdown()

    # 5) LogBuffer, PolicyLogFileController, and crash reports never write to disk
    private_log_file = app_cache_dir / "logs" / "private_buffer.log"
    buf = LogBuffer(log_file=private_log_file)
    entries = buf.append("[INFO] Ephemeral RAM log entry")
    assert len(entries) == 1
    assert not private_log_file.exists()

    priv_logger = logging.getLogger("ggu_vdod.test.private_mode")
    priv_logger.setLevel(logging.INFO)
    controller = PolicyLogFileController(target_logger=priv_logger, policy=policy)
    try:
        assert controller.is_attached is False
        priv_logger.info("Should stay out of disk logs")
    finally:
        controller.close()

    try:
        raise ValueError("Private crash smoke")
    except ValueError as exc:
        crash_res = write_crash_report(type(exc), exc, exc.__traceback__, last_action="private_action")
    assert crash_res is None
    assert not (cfg_dir / "crashes").exists()
    assert len(get_in_memory_crash_reports()) == 1

    # 6) ArchiveDB does not create or write SQLite file on disk in Private Mode
    priv_db_path = cfg_dir / "archive.db"
    db = ArchiveDB(db_path=priv_db_path)
    try:
        db.record_download(
            ArchivedRecord(
                media_key="youtube:priv999",
                extractor="youtube",
                video_id="priv999",
                url=priv_url,
                title="Secret Video",
                file_path=str(isolated_cache_env["downloads_dir"] / "secret.mp4"),
            )
        )
        db.save_queue_snapshot([DownloadJob(url=priv_url, title="Secret Video")])
        assert db.lookup("youtube:priv999") is not None
        assert len(db.load_unfinished_queue()) == 1
        assert not priv_db_path.exists()
    finally:
        db.close()

    # Assert ZERO files created, removed, or modified inside <tmp_app_cache>
    after_snapshot = _snapshot_tree(app_cache_dir)
    assert after_snapshot == before_snapshot


def test_cleanup_on_toggle_exit_and_orphan_sweep(isolated_cache_env, monkeypatch):
    """Toggling PRIVATE -> NORMAL, cleanup(), and orphan sweep delete private dirs while keeping Downloads outputs."""
    from ggu_vdod.core import cache_policy as cp_mod
    from ggu_vdod.core.cache_policy import CacheMode, CachePolicyManager
    from ggu_vdod.preview.service import (
        cache_preview_metadata,
        cache_thumbnail_bytes,
        get_cached_preview_metadata,
        get_cached_thumbnail_bytes,
    )
    from ggu_vdod.services.crash import get_in_memory_crash_reports, write_crash_report

    policy = isolated_cache_env["policy"]
    downloads_dir = isolated_cache_env["downloads_dir"]
    downloads_dir.mkdir(parents=True, exist_ok=True)
    user_output = downloads_dir / "completed_video.mp4"
    user_output.write_bytes(b"user-output-deliverable")

    # Enter Private Mode, create session temp files and RAM entries
    policy.set_mode(CacheMode.PRIVATE)
    priv_tmp = policy.get_temp_dir("ggu_test_")
    priv_root = priv_tmp.parent
    assert priv_root.name.startswith("ggu_private_")
    assert priv_root.is_dir()
    temp_artifact = priv_tmp / "ephemeral_part.tmp"
    temp_artifact.write_bytes(b"temp-cache-data")

    policy.set_cached_metadata("custom:key", {"secret": 123})
    cache_thumbnail_bytes("https://example.invalid/t.jpg", b"thumb-bytes")
    cache_preview_metadata("https://example.invalid/v", {"title": "Temp Title"})
    try:
        raise RuntimeError("Private error")
    except RuntimeError as exc:
        write_crash_report(type(exc), exc, exc.__traceback__)
    assert len(get_in_memory_crash_reports()) == 1

    # Switch PRIVATE -> NORMAL
    policy.set_mode(CacheMode.NORMAL)
    assert policy.mode == CacheMode.NORMAL
    assert not priv_root.exists()
    assert policy.get_cached_metadata("custom:key") is None
    assert get_cached_thumbnail_bytes("https://example.invalid/t.jpg") is None
    assert get_cached_preview_metadata("https://example.invalid/v") is None
    assert get_in_memory_crash_reports() == []
    assert user_output.is_file() and user_output.read_bytes() == b"user-output-deliverable"

    # Re-enter Private Mode and verify explicit cleanup() removes temp dir & RAM caches
    policy.set_mode(CacheMode.PRIVATE)
    priv_tmp2 = policy.get_temp_dir("ggu_exit_")
    priv_root2 = priv_tmp2.parent
    (priv_tmp2 / "scratch.bin").write_bytes(b"scratch")
    policy.set_cached_metadata("exit:key", {"val": True})
    assert priv_root2.is_dir()

    policy.cleanup()
    assert not priv_root2.exists()
    assert policy.get_cached_metadata("exit:key") is None
    assert user_output.is_file() and user_output.read_bytes() == b"user-output-deliverable"

    # Verify sweep_orphan_private_dirs() cleans dead-PID & markerless dirs, spares active PID
    fake_temp_root = isolated_cache_env["tmp_path"] / "sys_temp_root"
    fake_temp_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(fake_temp_root))
    monkeypatch.setattr(cp_mod, "_is_pid_alive", lambda pid: pid == os.getpid())

    orphan_dead = fake_temp_root / "ggu_private_dead_001"
    orphan_dead.mkdir()
    (orphan_dead / ".pid").write_text("99999999", encoding="utf-8")
    (orphan_dead / "stale.tmp").write_bytes(b"stale")

    orphan_nopid = fake_temp_root / "ggu_private_nopid_002"
    orphan_nopid.mkdir()
    (orphan_nopid / "stale2.tmp").write_bytes(b"stale2")

    active_dir = fake_temp_root / "ggu_private_alive_003"
    active_dir.mkdir()
    (active_dir / ".pid").write_text(str(os.getpid()), encoding="utf-8")

    unrelated_dir = fake_temp_root / "other_app_temp"
    unrelated_dir.mkdir()

    removed = CachePolicyManager.sweep_orphan_private_dirs()
    assert removed == 2
    assert not orphan_dead.exists()
    assert not orphan_nopid.exists()
    assert active_dir.is_dir()
    assert unrelated_dir.is_dir()


def test_ytdlp_flags_and_options_check(isolated_cache_env):
    """yt-dlp options and CLI flags include cachedir=False / --no-cache-dir only in Private Mode."""
    from ggu_vdod.core.cache_policy import CacheMode
    from ggu_vdod.download.engine import (
        DownloadEngine,
        apply_cache_policy_ytdlp_opts,
        build_ytdlp_cli_flags,
    )

    policy = isolated_cache_env["policy"]
    downloads_dir = isolated_cache_env["downloads_dir"]
    downloads_dir.mkdir(parents=True, exist_ok=True)

    settings = {
        "output_dir": str(downloads_dir),
        "format": "video",
        "output_format": "MP4",
    }
    engine = DownloadEngine(settings=settings)

    # Normal Mode: no --no-cache-dir and no forced cachedir=False
    assert "--no-cache-dir" not in build_ytdlp_cli_flags()
    assert "--no-cache-dir" not in engine.get_ytdlp_flags()
    normal_opts = engine.build_ytdlp_options("https://example.invalid/watch?v=abc", settings=settings)
    assert normal_opts.get("cachedir") is not False

    # Private Mode: --no-cache-dir and cachedir=False + temp path inside ggu_private_*
    policy.set_mode(CacheMode.PRIVATE)
    assert "--no-cache-dir" in build_ytdlp_cli_flags()
    assert "--no-cache-dir" in engine.get_ytdlp_flags()

    helper_opts: dict = {}
    apply_cache_policy_ytdlp_opts(helper_opts)
    assert helper_opts.get("cachedir") is False

    private_opts = engine.build_ytdlp_options("https://example.invalid/watch?v=abc", settings=settings)
    assert private_opts.get("cachedir") is False
    temp_path = Path(private_opts["paths"]["temp"])
    assert any(part.startswith("ggu_private_") for part in temp_path.parts)


def test_ui_smoke_dark_and_white_themes(isolated_cache_env, monkeypatch):
    """Toggle Private Mode in both Dark and White themes on QtMainWindow/ConverterWidget without crashes."""
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QSystemTrayIcon

    from ggu_vdod.core.cache_policy import CacheMode
    from ggu_vdod.ui.qt.application import create_qt_application
    from ggu_vdod.ui.qt.main_window import QtMainWindow
    from ggu_vdod.ui.qt.theme import THEME_PRESETS, apply_theme

    app = create_qt_application([])
    policy = isolated_cache_env["policy"]
    isolated_mgr = isolated_cache_env["settings_manager"]
    monkeypatch.setattr("ggu_vdod.ui.qt.main_window.settings_manager", isolated_mgr)

    with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False), \
            patch.object(QtMainWindow, "_run_scheduled_update_check", lambda _self: None):
        win = QtMainWindow(
            settings={"last_update_check": int(time.time()), "theme_name": "Dark"},
            persist_settings=False,
        )
        try:
            scheduled_timer = getattr(win, "_scheduled_update_timer", None)
            if scheduled_timer is not None:
                scheduled_timer.stop()

            win.show()
            app.processEvents()

            assert hasattr(win, "private_mode_btn")
            assert hasattr(win, "private_mode_indicator")
            assert hasattr(win, "converter_widget")
            assert win.private_mode_btn.objectName() == "PrivateModePillBtn"
            assert win.private_mode_indicator.objectName() == "PrivateModeIndicator"
            assert win.private_mode_btn.isChecked() is False
            assert win.private_mode_indicator.isVisible() is False

            for theme_name in ("Dark", "White"):
                win._on_title_theme_selected(theme_name)
                app.processEvents()

                # Turn Private Mode ON via header pill toggle
                win.private_mode_btn.setChecked(True)
                app.processEvents()

                assert policy.mode == CacheMode.PRIVATE
                assert win.private_mode_btn.isChecked() is True
                assert win.private_mode_indicator.isVisible() is True
                assert win.private_mode_indicator.text() == "Private · No cache saved"
                assert "PrivateModePillBtn" in win.private_mode_btn.styleSheet()
                assert "PrivateModeIndicator" in win.private_mode_indicator.styleSheet()
                assert "Private Mode (On)" in win.private_mode_btn.toolTip()

                conv_tmp = win.converter_widget.get_preview_temp_dir()
                assert any(part.startswith("ggu_private_") for part in conv_tmp.parts)
                win.converter_widget.refresh_theme()
                app.processEvents()

                # Turn Private Mode OFF via header pill toggle
                win.private_mode_btn.setChecked(False)
                app.processEvents()

                assert policy.mode == CacheMode.NORMAL
                assert win.private_mode_btn.isChecked() is False
                assert win.private_mode_indicator.isVisible() is False
                assert "Private Mode (Off)" in win.private_mode_btn.toolTip()
                assert "PrivateModePillBtn" in win.private_mode_btn.styleSheet()

            # Re-enable Private Mode right before closing and verify close cleanup removes private dir
            win.private_mode_btn.setChecked(True)
            app.processEvents()
            priv_root = policy.get_temp_dir("ggu_ui_close_").parent
            assert priv_root.is_dir()
        finally:
            scheduled_timer = getattr(win, "_scheduled_update_timer", None)
            if scheduled_timer is not None:
                scheduled_timer.stop()
            app.removeEventFilter(win)
            win.force_close()
            win.deleteLater()
            app.sendPostedEvents(None, int(QEvent.Type.DeferredDelete))
            app.processEvents()
            app.processEvents()
            for thread in threading.enumerate():
                if thread.name == "ggu-close-cleanup" and thread.is_alive():
                    thread.join(timeout=2.0)
            apply_theme(app, THEME_PRESETS["Dark"])

        assert not priv_root.exists()
