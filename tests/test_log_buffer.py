"""Offline unit & Qt UI tests for LogBuffer, filter pills, drag-drop, bookmark import, and toast."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import time
from unittest.mock import patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from PySide6.QtCore import QEvent, QMimeData, QPoint, Qt, QUrl  # noqa: E402
from PySide6.QtGui import QDragEnterEvent, QDragLeaveEvent, QDropEvent  # noqa: E402
from PySide6.QtWidgets import QFileDialog, QMessageBox, QSystemTrayIcon  # noqa: E402

from ggu_vdod.core.log_buffer import (  # noqa: E402
    LogBuffer,
    LogEntry,
    classify_log_level,
    matches_filter_mode,
)


@pytest.fixture
def qt_app():
    from ggu_vdod.ui.qt.application import create_qt_application
    from ggu_vdod.ui.qt.theme import THEME_PRESETS, apply_theme

    app = create_qt_application([])
    yield app
    apply_theme(app, THEME_PRESETS["Dark"])


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    """Isolate LOCALAPPDATA and GGU_VDOD_CONFIG_DIR so %LOCALAPPDATA%\\GGU_VDOD is untouched."""
    from ggu_vdod.config import manager, paths, store
    from ggu_vdod.services.i18n import i18n

    app_data_root = tmp_path / "localappdata"
    app_data_root.mkdir(parents=True, exist_ok=True)
    cfg_dir = str(app_data_root / "GGU_VDOD")
    cfg_file = os.path.join(cfg_dir, "config.json")
    hist_file = os.path.join(cfg_dir, "history.json")

    prev_profile = paths.get_active_profile() if hasattr(paths, "get_active_profile") else ""
    prev_config_dir = getattr(paths, "_ACTIVE_CONFIG_DIR", None)
    prev_lang = i18n.get_active_language()

    monkeypatch.setenv("LOCALAPPDATA", str(app_data_root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(app_data_root))
    monkeypatch.setenv("GGU_VDOD_CONFIG_DIR", cfg_dir)
    monkeypatch.setattr(paths, "CONFIG_DIR", cfg_dir)
    monkeypatch.setattr(paths, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(store, "CONFIG_DIR", cfg_dir)
    monkeypatch.setattr(store, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(store, "HISTORY_FILE", hist_file)
    monkeypatch.setattr(manager, "load_config", store.load_config)
    monkeypatch.setattr(manager, "save_config", store.save_config)

    isolated_mgr = manager.SettingsManager()
    monkeypatch.setattr(manager, "settings_manager", isolated_mgr)
    monkeypatch.setattr("ggu_vdod.ui.qt.main_window.settings_manager", isolated_mgr)
    i18n.set_language("en", save_pref=False)

    try:
        yield {"root": app_data_root, "cfg_dir": Path(cfg_dir), "manager": isolated_mgr}
    finally:
        i18n.set_language(prev_lang, save_pref=False)
        if hasattr(paths, "set_active_config_dir"):
            paths.set_active_config_dir(prev_config_dir)
        if hasattr(paths, "set_active_profile"):
            paths.set_active_profile(prev_profile or None)


def _make_window(qt_app, extra_settings=None):
    from ggu_vdod.ui.qt.main_window import QtMainWindow

    settings = {"last_update_check": int(time.time())}
    if extra_settings:
        settings.update(extra_settings)
    with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False):
        return QtMainWindow(settings=settings, persist_settings=False)


def _cleanup_window(win, qt_app):
    try:
        qt_app.removeEventFilter(win)
    except Exception:
        pass
    try:
        win.force_close()
        win.deleteLater()
    except RuntimeError:
        pass
    qt_app.sendPostedEvents(None, int(QEvent.Type.DeferredDelete))
    qt_app.processEvents()
    qt_app.processEvents()


def test_classify_log_level_categories_and_explicit_override():
    assert classify_log_level("anything", explicit_level="ERROR") == "ERROR"
    assert classify_log_level("[ERROR] Failed to fetch metadata") == "ERROR"
    assert classify_log_level("ERROR: HTTP 403") == "ERROR"
    assert classify_log_level("[CRITICAL] Crash detected") == "ERROR"
    assert classify_log_level("Traceback (most recent call last):") == "ERROR"

    assert classify_log_level("[WARNING] Proxy unreachable") == "WARN"
    assert classify_log_level("[WARN] Retrying request") == "WARN"
    assert classify_log_level("warning: fallback format") == "WARN"

    assert classify_log_level("[DETAIL] Merging streams") == "DETAIL"
    assert classify_log_level("[DEBUG] Header dump") == "DETAIL"
    assert classify_log_level("[download]  42.0% of 10.0MiB") == "DETAIL"
    assert classify_log_level("[ffmpeg] Merging formats into output.mp4") == "DETAIL"
    assert classify_log_level("format_id | ext | resolution") == "DETAIL"
    assert classify_log_level("[INFO] Using FFmpeg at C:/ffmpeg.exe") == "DETAIL"

    assert classify_log_level("[INFO] Queue completed successfully.") == "INFO"
    assert classify_log_level("[INFO] Developer Mode enabled.") == "INFO"
    assert classify_log_level("=== Starting download ===") == "INFO"
    assert classify_log_level("Plain status message") == "INFO"


def test_log_buffer_ring_cap_2000_and_filter_modes():
    buf = LogBuffer()
    assert buf.maxlen == 2000

    # Append 2150 entries; oldest 150 must roll off while keeping latest 2000
    lines = [f"[INFO] Queue item #{i} started" for i in range(2150)]
    buf.append("\n".join(lines))
    assert len(buf) == 2000
    entries = buf.entries()
    assert entries[0].text == "[INFO] Queue item #150 started"
    assert entries[-1].text == "[INFO] Queue item #2149 started"

    buf.clear()
    assert len(buf) == 0

    buf.append(
        "[INFO] Imported 2 link(s) into the download box.\n"
        "[download] 15.0% of 50MiB\n"
        "[WARNING] Slow connection detected\n"
        "[ERROR] Download failed"
    )
    assert buf.count("all") == 4
    assert buf.count("simple") == 1
    assert buf.count("details") == 1
    assert buf.count("errors") == 2

    assert "Imported 2 link(s)" in buf.render("simple")
    assert "[download]" not in buf.render("simple")
    assert buf.render("details") == "[download] 15.0% of 50MiB"
    assert buf.render("errors") == "[WARNING] Slow connection detected\n[ERROR] Download failed"

    assert matches_filter_mode(LogEntry("12:00:00", "WARN", "w"), "errors") is True
    assert matches_filter_mode(LogEntry("12:00:00", "INFO", "i"), "errors") is False


def test_qt_log_filter_pills_and_scroll_position_preservation(qt_app, isolated_env):
    win = _make_window(qt_app)
    try:
        win.resize(1280, 760)
        win.show()
        win.dock_tab_logs.click()
        qt_app.processEvents()

        win.log_box.clear()
        assert len(win.log_buffer) == 0

        # Populate enough entries so the log box overflows vertically
        for i in range(60):
            win.log_box.appendPlainText(f"[INFO] Queue item #{i} completed")
            win.log_box.appendPlainText(f"[download] Fragment #{i} fetched")
        win.log_box.appendPlainText("[WARNING] Rate limit warning")
        win.log_box.appendPlainText("[ERROR] Network timeout error")
        qt_app.processEvents()

        assert len(win.log_buffer) == 122
        assert "(122)" in win.dock_tab_logs.text()

        # Filter pills update visible content while keeping total count in LogBuffer
        win.log_filter_simple_btn.click()
        qt_app.processEvents()
        assert win._active_log_filter == "simple"
        assert win.log_filter_simple_btn.property("active") == "true"
        assert "[download]" not in win.log_box.toPlainText()
        assert "[INFO] Queue item #0 completed" in win.log_box.toPlainText()

        win.log_filter_details_btn.click()
        qt_app.processEvents()
        assert win._active_log_filter == "details"
        assert "[download] Fragment #0 fetched" in win.log_box.toPlainText()
        assert "[ERROR]" not in win.log_box.toPlainText()

        win.log_filter_errors_btn.click()
        qt_app.processEvents()
        assert win._active_log_filter == "errors"
        assert win.log_box.toPlainText().splitlines() == [
            "[WARNING] Rate limit warning",
            "[ERROR] Network timeout error",
        ]

        # Back to All: scrolled at bottom follows new appends
        win.log_filter_all_btn.click()
        qt_app.processEvents()
        vbar = win.log_box.verticalScrollBar()
        assert vbar.maximum() > 0
        vbar.setValue(vbar.maximum())
        qt_app.processEvents()

        win.log_box.appendPlainText("[INFO] Queue item #60 completed")
        qt_app.processEvents()
        assert vbar.value() >= vbar.maximum() - 4

        # Scrolled up: new appends and filter switch preserve scrolled-up position
        vbar.setValue(0)
        qt_app.processEvents()
        assert vbar.value() == 0

        win.log_box.appendPlainText("[INFO] Queue item #61 completed")
        qt_app.processEvents()
        assert vbar.value() == 0

        win.log_filter_simple_btn.click()
        qt_app.processEvents()
        assert vbar.value() == 0
    finally:
        _cleanup_window(win, qt_app)


def test_qt_url_card_drag_drop_bookmark_import_and_duplicate_toast(qt_app, isolated_env, tmp_path):
    win = _make_window(qt_app)
    try:
        win.resize(1280, 760)
        win.show()
        qt_app.processEvents()

        # 1. Drag-and-drop highlight state & file/URL ingest
        drop_file = tmp_path / "dropped_links.txt"
        drop_file.write_text(
            "https://m.youtube.com/watch?v=drop1&si=track\n"
            "https://www.youtube.com/watch?v=drop1&utm_source=drop\n"
            "https://vimeo.com/333444?fbclid=xyz\n",
            encoding="utf-8",
        )
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(drop_file))])

        drag_enter = QDragEnterEvent(
            QPoint(20, 20),
            Qt.DropAction.CopyAction,
            mime,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        assert win.eventFilter(win.url_card, drag_enter) is True
        assert win.url_card.property("dragActive") == "true"

        drag_leave = QDragLeaveEvent()
        assert win.eventFilter(win.url_card, drag_leave) is True
        assert win.url_card.property("dragActive") == "false"

        assert win.eventFilter(win.url_card, drag_enter) is True
        assert win.url_card.property("dragActive") == "true"
        drop_ev = QDropEvent(
            QPoint(20, 20),
            Qt.DropAction.CopyAction,
            mime,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        assert win.eventFilter(win.url_card, drop_ev) is True
        assert win.url_card.property("dragActive") == "false"
        assert win.url_text.toPlainText().splitlines() == [
            "https://www.youtube.com/watch?v=drop1",
            "https://vimeo.com/333444",
        ]

        # 2. File -> Import browser bookmarks (.html)... action
        bm_file = tmp_path / "bookmarks.html"
        bm_file.write_text(
            '<DT><A HREF="https://www.youtube.com/watch?v=drop1&si=dupe">Existing Dup</A>\n'
            '<DT><A HREF="https://mobile.twitter.com/u/status/888?s=20">Twitter Clip</A>\n',
            encoding="utf-8",
        )
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(bm_file), "")), \
                patch.object(QMessageBox, "information") as info_mock:
            win.import_bookmarks_act.trigger()
            qt_app.processEvents()

        assert info_mock.called
        assert win.url_text.toPlainText().splitlines() == [
            "https://www.youtube.com/watch?v=drop1",
            "https://vimeo.com/333444",
            "https://x.com/u/status/888",
        ]
        # Overlapping bookmark triggered duplicate-removal inline toast
        assert win._inline_toast is not None
        assert win._inline_toast.isVisible() is True
        assert "1" in win._inline_toast.text()

        # 3. _start_download cleans raw pasted duplicates & displays inline toast offline
        win._hide_inline_toast()
        win.url_text.setPlainText(
            "https://m.youtube.com/watch?v=clean99&si=1\n"
            "https://www.youtube.com/watch?v=clean99&utm_source=paste\n"
            "https://www.youtube.com/watch?v=clean99\n"
        )
        with patch.object(win, "_ensure_cookie_file_consent", return_value=False):
            win._start_download()
            qt_app.processEvents()

        assert win.url_text.toPlainText() == "https://www.youtube.com/watch?v=clean99"
        assert win._inline_toast is not None
        assert win._inline_toast.isVisible() is True
        assert "2" in win._inline_toast.text()
    finally:
        _cleanup_window(win, qt_app)
