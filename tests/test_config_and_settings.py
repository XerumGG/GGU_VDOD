"""Tests for settings persistence, config validation/deep-merge, atomic store, and paths."""

import json
import os
from pathlib import Path
import shutil
import sys
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))


def _isolate_store(monkeypatch, tmp_path):
    from ggu_vdod.config import manager, paths, store

    local_appdata = tmp_path / "localappdata"
    cfg_dir = local_appdata / "GGU_VDOD"
    cfg_file = cfg_dir / "config.json"
    hist_file = cfg_dir / "history.json"
    monkeypatch.setenv("LOCALAPPDATA", str(local_appdata))
    monkeypatch.setattr(paths, "get_config_dir", lambda: str(cfg_dir))
    monkeypatch.setattr(paths, "CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(paths, "CONFIG_FILE", str(cfg_file))
    monkeypatch.setattr(store, "CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(store, "CONFIG_FILE", str(cfg_file))
    monkeypatch.setattr(store, "HISTORY_FILE", str(hist_file))
    monkeypatch.setattr(manager, "load_config", store.load_config)
    monkeypatch.setattr(manager, "save_config", store.save_config)
    return cfg_dir, cfg_file, hist_file


def test_settings_manager_round_trip_preserves_new_keys(monkeypatch, tmp_path):
    from ggu_vdod.config.manager import SettingsManager

    _, cfg_file, _ = _isolate_store(monkeypatch, tmp_path)
    mgr = SettingsManager()
    payload = mgr.snapshot()
    payload.update({
        "start_time": "00:01:15",
        "end_time": "00:03:45",
        "language": "es",
        "last_update_check": 1732752000,
    })
    mgr.replace(payload)

    assert cfg_file.exists()
    reloaded = SettingsManager()
    assert reloaded.get("start_time") == "00:01:15"
    assert reloaded.get("end_time") == "00:03:45"
    assert reloaded.get("language") == "es"
    assert reloaded.get("last_update_check") == 1732752000


def test_settings_manager_deep_merges_key_bindings_and_validates_types(monkeypatch, tmp_path):
    from ggu_vdod.config.manager import SettingsManager
    from ggu_vdod.core.constants import DEFAULT_KEY_BINDINGS, ZOOM_MAX_PERCENT, ZOOM_MIN_PERCENT

    cfg_dir, cfg_file, _ = _isolate_store(monkeypatch, tmp_path)
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text(
        json.dumps({
            "key_bindings": {"zoom_in": "None", "zoom_out": 123},
            "zoom_percent": 999,
            "scroll_speed": -5,
            "font_size": 42,
            "last_update_check": -10,
            "format": "invalid_format",
            "embed_metadata": "false",
            "language": 999,
            "theme_colors": "corrupted",
        }),
        encoding="utf-8",
    )

    mgr = SettingsManager()
    assert mgr.get("key_bindings") == {
        "zoom_in": "None",
        "zoom_out": DEFAULT_KEY_BINDINGS["zoom_out"],
        "zoom_reset": DEFAULT_KEY_BINDINGS["zoom_reset"],
    }
    assert mgr.get("zoom_percent") == ZOOM_MAX_PERCENT
    assert mgr.get("scroll_speed") == 1
    assert mgr.get("font_size") == 18
    assert mgr.get("last_update_check") == 0
    assert mgr.get("format") == "video"
    assert mgr.get("embed_metadata") is False
    assert mgr.get("language") == "en"
    assert mgr.get("theme_colors") is None

    mgr.update({"zoom_percent": 10, "font_size": 2, "key_bindings": "not-a-dict"})
    assert mgr.get("zoom_percent") == ZOOM_MIN_PERCENT
    assert mgr.get("font_size") == 8
    assert mgr.get("key_bindings") == DEFAULT_KEY_BINDINGS


def test_compute_settings_fingerprint_includes_media_and_compression_options():
    from ggu_vdod.config.store import compute_settings_fingerprint

    base = {
        "format": "video",
        "output_format": "MP4",
        "quality": "1080p",
        "embed_subtitles": False,
        "subtitle_langs": "en.*",
        "embed_metadata": True,
        "embed_thumbnail": False,
        "compression_level": "Auto",
    }
    base_fp = compute_settings_fingerprint(base)

    assert compute_settings_fingerprint({**base, "embed_subtitles": True}) != base_fp
    legacy_sub_settings = {k: v for k, v in base.items() if k != "embed_subtitles"}
    assert compute_settings_fingerprint({**legacy_sub_settings, "subtitles": True}) == compute_settings_fingerprint(
        {**base, "embed_subtitles": True}
    )
    assert compute_settings_fingerprint({**base, "subtitle_langs": "es,fr"}) != base_fp
    assert compute_settings_fingerprint({**base, "embed_metadata": False}) != base_fp
    assert compute_settings_fingerprint({**base, "embed_thumbnail": True}) != base_fp
    assert compute_settings_fingerprint({**base, "compression_level": "6"}) != base_fp


def test_atomic_write_json_and_thread_safe_history(monkeypatch, tmp_path):
    from ggu_vdod.config import store

    cfg_dir, _, hist_file = _isolate_store(monkeypatch, tmp_path)
    target = tmp_path / "data.json"

    store._atomic_write_json(str(target), {"alpha": 1})
    store._atomic_write_json(str(target), {"alpha": 2})
    assert json.loads(target.read_text(encoding="utf-8")) == {"alpha": 2}
    assert not list(tmp_path.glob(".tmp_*"))
    assert not (tmp_path / "data.json.tmp").exists()

    errors = []

    def writer(worker_id):
        try:
            for idx in range(15):
                url = f"https://example.invalid/{worker_id}/{idx}"
                store.add_history_entry(url, title=f"Title {worker_id}-{idx}", status="Queued")
                store.update_history_entry(url, status="Completed")
        except Exception as exc:  # pragma: no cover - failure path
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors
    history = store.load_history()
    assert len(history) == 60
    assert all(item["status"] == "Completed" for item in history)
    assert hist_file.exists()
    assert not list(cfg_dir.glob(".tmp_*"))

    store.clear_history()
    assert store.load_history() == []


def test_paths_avoid_exe_on_non_windows(monkeypatch, tmp_path):
    from ggu_vdod.config import paths

    monkeypatch.setattr(paths, "get_app_dir", lambda: str(tmp_path))
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    ffmpeg_dir = tmp_path / "ffmpeg"
    ffmpeg_dir.mkdir()

    # Non-Windows: bare binary names (no .exe)
    monkeypatch.setattr(paths.sys, "platform", "linux")
    (ffmpeg_dir / "ffmpeg").write_text("", encoding="utf-8")
    (ffmpeg_dir / "ffprobe").write_text("", encoding="utf-8")
    (ffmpeg_dir / "qjs").write_text("", encoding="utf-8")

    assert paths.get_default_ffmpeg_path() == str(ffmpeg_dir / "ffmpeg")
    assert paths.get_default_ffprobe_path() == str(ffmpeg_dir / "ffprobe")
    assert paths.get_default_qjs_path() == str(ffmpeg_dir / "qjs")

    # Windows: .exe binary names preserved
    monkeypatch.setattr(paths.sys, "platform", "win32")
    (ffmpeg_dir / "ffmpeg.exe").write_text("", encoding="utf-8")
    (ffmpeg_dir / "ffprobe.exe").write_text("", encoding="utf-8")
    (ffmpeg_dir / "qjs.exe").write_text("", encoding="utf-8")

    assert paths.get_default_ffmpeg_path() == str(ffmpeg_dir / "ffmpeg.exe")
    assert paths.get_default_ffprobe_path() == str(ffmpeg_dir / "ffprobe.exe")
    assert paths.get_default_qjs_path() == str(ffmpeg_dir / "qjs.exe")


def test_qt_main_window_settings_from_ui_preserves_fields_and_avoids_baking_default_ffmpeg(monkeypatch, tmp_path):
    from ggu_vdod.config import manager
    from ggu_vdod.ui.qt import main_window as mw_module
    from ggu_vdod.ui.qt.application import create_qt_application

    _, cfg_file, _ = _isolate_store(monkeypatch, tmp_path)
    default_ffmpeg = str(tmp_path / "bundled" / "ffmpeg.exe")
    monkeypatch.setattr(mw_module, "get_default_ffmpeg_path", lambda: default_ffmpeg)

    test_mgr = manager.SettingsManager()
    monkeypatch.setattr(manager, "settings_manager", test_mgr)
    monkeypatch.setattr(mw_module, "settings_manager", test_mgr)

    orig_single_shot = mw_module.QTimer.singleShot

    def _safe_single_shot(msec, callback, *args):
        if getattr(callback, "__name__", "") == "_run_scheduled_update_check":
            return None
        return orig_single_shot(msec, callback, *args)

    monkeypatch.setattr(mw_module.QTimer, "singleShot", staticmethod(_safe_single_shot))
    monkeypatch.setattr(mw_module.QtMainWindow, "_run_scheduled_update_check", lambda _self: None)

    recent_check = int(time.time()) - 60
    app = create_qt_application([])
    window = mw_module.QtMainWindow(
        settings={
            "start_time": "00:00:30",
            "end_time": "00:02:00",
            "language": "fr",
            "last_update_check": recent_check,
            "ffmpeg_path": "",
        },
        persist_settings=True,
    )
    try:
        scheduled_timer = getattr(window, "_scheduled_update_timer", None)
        if scheduled_timer is not None:
            scheduled_timer.stop()

        # UI shows auto-detected ffmpeg, but _settings_from_ui() must not bake it in.
        assert window.ffmpeg_path_input.text() == default_ffmpeg
        extracted = window._settings_from_ui()
        assert extracted["start_time"] == "00:00:30"
        assert extracted["end_time"] == "00:02:00"
        assert extracted["language"] == "fr"
        assert extracted["last_update_check"] == recent_check
        assert extracted["ffmpeg_path"] == ""

        # Saving (e.g. on zoom change) must keep those keys in config.json without baking ffmpeg_path.
        window._apply_zoom(110)
        saved = json.loads(cfg_file.read_text(encoding="utf-8"))
        assert saved["start_time"] == "00:00:30"
        assert saved["end_time"] == "00:02:00"
        assert saved["language"] == "fr"
        assert saved["last_update_check"] == recent_check
        assert saved["ffmpeg_path"] == ""
        assert saved["zoom_percent"] == 110

        # Choosing a custom ffmpeg path DOES persist it.
        custom_ffmpeg = str(tmp_path / "custom" / "ffmpeg.exe")
        window.ffmpeg_path_input.setText(custom_ffmpeg)
        window._save_settings()
        saved = json.loads(cfg_file.read_text(encoding="utf-8"))
        assert saved["ffmpeg_path"] == custom_ffmpeg
    finally:
        from PySide6.QtCore import QEvent

        scheduled_timer = getattr(window, "_scheduled_update_timer", None)
        if scheduled_timer is not None:
            scheduled_timer.stop()
        app.removeEventFilter(window)
        window.close()
        window.deleteLater()
        app.sendPostedEvents(None, int(QEvent.Type.DeferredDelete))
        app.processEvents()
        app.processEvents()
        for thread in threading.enumerate():
            if thread.name == "ggu-close-cleanup" and thread.is_alive():
                thread.join(timeout=2.0)
