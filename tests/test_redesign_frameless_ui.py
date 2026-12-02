"""Comprehensive tests for the frameless minimal desktop UI redesign (#103)."""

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

from PySide6.QtCore import QEvent, QPoint, QRect, QSize, Qt
from PySide6.QtGui import QImage, QKeyEvent, QMouseEvent, QPainter
from PySide6.QtWidgets import QStyleOptionViewItem, QSystemTrayIcon


EXPECTED_SETTINGS_KEYS = frozenset({
    "format",
    "quality",
    "output_format",
    "output_dir",
    "single_only",
    "ffmpeg_path",
    "cookies_browser",
    "cookies_file",
    "remember_cookie_file",
    "proxy",
    "embed_subtitles",
    "auto_subtitles",
    "subtitle_langs",
    "embed_metadata",
    "embed_thumbnail",
    "live_start_from_beginning",
    "exact_format_id",
    "video_codec",
    "video_bitrate",
    "conversion_resolution",
    "frame_rate",
    "sample_rate",
    "channels",
    "compression_level",
    "start_time",
    "end_time",
    "filename_pattern",
    "clean_sidecars",
    "key_bindings",
    "scroll_speed",
    "zoom_percent",
    "font_family",
    "font_size",
    "theme_name",
    "theme_colors",
    "language",
    "audio_alerts",
    "minimize_to_tray",
    "tray_notifications",
    "prevent_sleep",
    "last_update_check",
})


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


def _make_window(qt_app, extra_settings=None, *, persist_settings=False):
    from ggu_vdod.ui.qt.main_window import QtMainWindow

    settings = {"last_update_check": int(time.time())}
    if extra_settings:
        settings.update(extra_settings)
    with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False):
        win = QtMainWindow(settings=settings, persist_settings=persist_settings)
    return win


def test_frameless_title_bar_drag_regions_theme_sync_and_snap_helpers(qt_app, isolated_env):
    from qframelesswindow.titlebar.title_bar_buttons import TitleBarButtonState

    win = _make_window(qt_app)
    try:
        win.show()
        qt_app.processEvents()

        tb = win.title_bar
        assert win.menuWidget() is tb
        assert tb.height() == 38
        assert win.update_btn is tb.update_btn
        assert tb.update_btn.text() == ""
        assert tb.update_btn.size() == QSize(28, 28)
        assert not tb.update_btn.icon().isNull()

        # Theme combo switching syncs window theme without leaving stale selection
        idx = tb.theme_combo.findText("Midnight Blue")
        assert idx >= 0
        tb.theme_combo.setCurrentIndex(idx)
        tb.theme_combo.activated.emit(idx)
        qt_app.processEvents()
        assert win._config["theme_name"] == "Midnight Blue"
        assert tb.theme_combo.currentText() == "Midnight Blue"

        # _isDragRegion returns True over empty spacer & title wordmark, False over interactive controls
        spacer_x = (tb.menu_bar.geometry().right() + tb.theme_combo.geometry().left()) // 2
        assert tb._isDragRegion(QPoint(spacer_x, tb.height() // 2)) is True
        assert tb._isDragRegion(tb.title_lbl.geometry().center()) is True
        assert tb._isDragRegion(tb.logo_lbl.geometry().center()) is True

        for interactive in (tb.menu_bar, tb.theme_combo, tb.update_btn, tb.minBtn, tb.maxBtn, tb.closeBtn):
            assert tb._isDragRegion(interactive.geometry().center()) is False
        assert tb._isDragRegion(QPoint(0, 10)) is False
        assert tb._isDragRegion(QPoint(-5, 10)) is False
        assert tb._isDragRegion(QPoint(tb.width(), 10)) is False

        # Win11 Snap HTMAXBUTTON helpers work cleanly even in offscreen mode
        max_center_global = tb.maxBtn.mapToGlobal(tb.maxBtn.rect().center())
        outside_global = tb.minBtn.mapToGlobal(tb.minBtn.rect().center())
        assert win._max_btn_contains_global(max_center_global) is True
        assert win._max_btn_contains_global(outside_global) is False

        win._set_max_btn_hovered(True)
        assert win._max_btn_hovered is True
        assert tb.maxBtn.testAttribute(Qt.WidgetAttribute.WA_UnderMouse) is True
        assert tb.maxBtn._state == TitleBarButtonState.HOVER

        win._set_max_btn_hovered(True, pressed=True)
        assert tb.maxBtn._state == TitleBarButtonState.PRESSED

        win._set_max_btn_hovered(False)
        assert win._max_btn_hovered is False
        assert tb.maxBtn.testAttribute(Qt.WidgetAttribute.WA_UnderMouse) is False
        assert tb.maxBtn._state == TitleBarButtonState.NORMAL
    finally:
        win.force_close()
        qt_app.processEvents()


def test_navigation_rail_collapse_badges_and_status_dots(qt_app, isolated_env):
    win = _make_window(qt_app)
    try:
        win.show()
        qt_app.processEvents()
        rail = win.nav_rail

        assert rail.EXPANDED_WIDTH == 200
        assert rail.COMPACT_WIDTH == 56
        assert rail.is_compact() is False
        assert rail.width() == 200

        # Badges hidden at 0, visible when >0 in expanded mode
        assert rail.queue_badge.isVisible() is False
        assert rail.session_badge.isVisible() is False
        assert rail.advanced_badge.isVisible() is False

        rail.set_queue_count(4)
        rail.set_session_count(2)
        rail.set_advanced_override_count(3)
        assert rail.queue_badge.isVisible() is True
        assert rail.queue_badge.text() == "4"
        assert rail.session_badge.isVisible() is True
        assert rail.session_badge.text() == "2"
        assert rail.advanced_badge.isVisible() is True
        assert rail.advanced_badge.text() == "3"

        # Mailpit & FFmpeg dots reflect live status
        rail.set_mailpit_online(False)
        offline_qss = rail.mailpit_dot.styleSheet()
        rail.set_mailpit_online(True)
        assert rail.mailpit_dot.styleSheet() != offline_qss

        rail.set_ffmpeg_ready(False)
        missing_qss = rail.ffmpeg_dot.styleSheet()
        assert "missing" in rail.ffmpeg_label.text().lower()
        rail.set_ffmpeg_ready(True)
        assert rail.ffmpeg_dot.styleSheet() != missing_qss
        assert "ready" in rail.ffmpeg_label.text().lower()

        # Compact toggle collapses width to 56px and hides text headers/badges; View action toggles back
        rail.set_compact(True, animate=False)
        qt_app.processEvents()
        assert rail.is_compact() is True
        assert rail.width() == 56
        assert rail.queue_badge.isVisible() is False
        assert rail.session_badge.isVisible() is False
        assert rail.advanced_badge.isVisible() is False
        assert rail.workspace_header.isVisible() is False

        win.toggle_sidebar_act.trigger()
        qt_app.processEvents()
        assert rail.is_compact() is False
        rail.set_compact(False, animate=False)
        qt_app.processEvents()
        assert rail.width() == 200
        assert rail.queue_badge.isVisible() is True

        # Clicking rail pages switches stacked page
        rail.sessions_btn.click()
        assert win.page_stack.currentWidget() is win.account_widget
        rail.inbox_btn.click()
        assert win.page_stack.currentWidget() is win.test_inbox_widget
        rail.downloader_btn.click()
        assert win.page_stack.currentWidget() is win.content_scroll
    finally:
        win.force_close()
        qt_app.processEvents()


def test_downloader_page_single_viewport_controls_dock_and_delegate(qt_app, isolated_env):
    from ggu_vdod.core.constants import (
        AUDIO_OUTPUT_FORMATS,
        AUDIO_QUALITIES,
        VIDEO_OUTPUT_FORMATS,
        VIDEO_QUALITIES,
    )
    from ggu_vdod.ui.qt.controls import AnimatedToggleSwitch, QueueItemDelegate

    win = _make_window(qt_app)
    try:
        win.resize(1280, 760)
        win.show()
        qt_app.processEvents()

        # Single-viewport guarantee at 1280x760 when drawer is collapsed
        assert win.content_scroll.verticalScrollBar().maximum() == 0
        assert win.content_scroll.horizontalScrollBar().maximum() == 0

        # 5:7 split between PreviewCard and OptionsCard
        preview_card = win.preview_title_lbl.parentWidget()
        options_card = win.download_button.parentWidget()
        assert preview_card.objectName() == "PreviewCard"
        assert options_card.objectName() == "OptionsCard"
        assert preview_card.y() == options_card.y()
        assert preview_card.width() < options_card.width()

        # Segmented Video | Audio mode toggle & dynamic format/quality combo switching
        assert win.video_radio.isChecked() is True
        assert [win.output_format_combo.itemText(i) for i in range(win.output_format_combo.count())] == VIDEO_OUTPUT_FORMATS
        assert [win.quality_combo.itemText(i) for i in range(win.quality_combo.count())] == VIDEO_QUALITIES

        win.audio_radio.click()
        qt_app.processEvents()
        assert win.audio_radio.isChecked() is True
        assert win.video_radio.isChecked() is False
        assert win.audio_radio.property("active") == "true"
        assert win.video_radio.property("active") == "false"
        assert [win.output_format_combo.itemText(i) for i in range(win.output_format_combo.count())] == AUDIO_OUTPUT_FORMATS
        assert [win.quality_combo.itemText(i) for i in range(win.quality_combo.count())] == AUDIO_QUALITIES

        win.video_radio.click()
        qt_app.processEvents()
        assert win.output_format_combo.currentText() in VIDEO_OUTPUT_FORMATS

        # AnimatedToggleSwitch behavior and paint check
        assert isinstance(win.single_only_check, AnimatedToggleSwitch)
        assert win.single_only_check.isChecked() is True
        assert win.single_only_check.sizeHint().width() > AnimatedToggleSwitch._TRACK_W
        win.single_only_check.setChecked(False)
        assert win._settings_from_ui()["single_only"] is False
        toggle_img = QImage(160, 28, QImage.Format.Format_ARGB32)
        toggle_img.fill(0)
        win.single_only_check.render(toggle_img)

        # LowerDock Queue <-> Logs contextual action swap
        assert win.dock_stack.currentIndex() == 0
        assert win.dock_actions_stack.currentWidget() is win.dock_actions_queue
        assert win.queue_empty_overlay.isVisible() is True

        win.dock_tab_logs.click()
        qt_app.processEvents()
        assert win.dock_stack.currentIndex() == 1
        assert win.dock_actions_stack.currentWidget() is win.dock_actions_logs

        win.dock_tab_queue.click()
        qt_app.processEvents()
        assert win.dock_stack.currentIndex() == 0
        assert win.dock_actions_stack.currentWidget() is win.dock_actions_queue

        # QueueItemDelegate rendering across all columns
        win._queue_reset([("Sample Video Title", "https://example.com/watch?v=delegate123")])
        win._on_queue_item_started("https://example.com/watch?v=delegate123", 1, 1)
        win._apply_queue_progress_payload({
            "url": "https://example.com/watch?v=delegate123",
            "progress": 64,
            "download_rate": "4.2 MiB/s",
            "eta": "00:12",
        })
        assert win.queue_empty_overlay.isVisible() is False

        delegate = win.queue_table.itemDelegate()
        assert isinstance(delegate, QueueItemDelegate)
        model = win.queue_table.model()
        img = QImage(820, 48, QImage.Format.Format_ARGB32)
        img.fill(0)
        painter = QPainter(img)
        try:
            col_widths = [36, 300, 160, 140, 95, 75]
            x = 0
            for col, w in enumerate(col_widths):
                idx = model.index(0, col)
                assert delegate.sizeHint(QStyleOptionViewItem(), idx).height() == QueueItemDelegate.ROW_HEIGHT
                opt = QStyleOptionViewItem()
                opt.rect = QRect(x, 0, w, QueueItemDelegate.ROW_HEIGHT)
                delegate.paint(painter, opt, idx)
                x += w
        finally:
            painter.end()
    finally:
        win.force_close()
        qt_app.processEvents()


def test_advanced_drawer_tabs_esc_reset_override_counter_and_41_keys(qt_app, isolated_env, tmp_path):
    win = _make_window(qt_app)
    try:
        win.resize(1280, 760)
        win.show()
        qt_app.processEvents()

        drawer = win.advanced_drawer
        assert drawer.is_open() is False
        assert drawer.stack.count() == 3

        # Preserve all 41 _settings_from_ui() keys
        snapshot = win._settings_from_ui()
        assert len(snapshot) == 41
        assert set(snapshot.keys()) == EXPECTED_SETTINGS_KEYS

        # Open drawer via advanced_toggle and verify geometry/sync
        drawer.open_drawer(animate=False)
        qt_app.processEvents()
        assert drawer.is_open() is True
        assert drawer.isVisible() is True
        assert win.advanced_toggle.isChecked() is True
        assert drawer.panel.width() == drawer.PANEL_WIDTH

        # Esc closes open drawer
        esc = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
        drawer.keyPressEvent(esc)
        drawer._anim_group.setCurrentTime(drawer._anim_group.duration())
        qt_app.processEvents()
        assert drawer.is_open() is False
        assert win.advanced_toggle.isChecked() is False

        # Scrim click closes open drawer
        drawer.open_drawer(tab_index=2, animate=False)
        qt_app.processEvents()
        assert drawer.current_tab() == 2
        click_ev = QMouseEvent(
            QEvent.Type.MouseButtonPress,
            QPoint(10, 10),
            QPoint(10, 10),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        assert drawer.eventFilter(drawer.scrim, click_ev) is True
        drawer._anim_group.setCurrentTime(drawer._anim_group.duration())
        qt_app.processEvents()
        assert drawer.is_open() is False

        # FFmpeg tab live status check
        fake_ffmpeg = tmp_path / "ffmpeg.exe"
        fake_ffmpeg.write_bytes(b"MZ")
        win.ffmpeg_path_input.setText(str(fake_ffmpeg))
        qt_app.processEvents()
        assert "Using FFmpeg" in win.ffmpeg_status_label.text()
        assert win.nav_rail._ffmpeg_ready is True

        missing_ffmpeg = tmp_path / "missing_ffmpeg.exe"
        win.ffmpeg_path_input.setText(str(missing_ffmpeg))
        qt_app.processEvents()
        assert "not detected" in win.ffmpeg_status_label.text()
        assert win.nav_rail._ffmpeg_ready is False

        # Live override counter syncs both NavigationRail badge and advanced_toggle text
        win.proxy_input.setText("http://127.0.0.1:8888")
        win.download_subs_check.setChecked(True)
        win.start_time_input.setText("00:00:10")
        qt_app.processEvents()
        count = win._count_advanced_overrides()
        assert count >= 4
        assert win.nav_rail.advanced_badge.text() == str(count)
        assert win.advanced_toggle.text() == f"Advanced ({count})"

        # Reset Defaults clears overrides and restores 0 badge count
        drawer.reset_btn.click()
        qt_app.processEvents()
        assert win._count_advanced_overrides() == 0
        assert win.nav_rail.advanced_badge.isVisible() is False
        assert win.advanced_toggle.text() == "Advanced"
        assert win.proxy_input.text() == ""
        assert win.download_subs_check.isChecked() is False
        assert win.start_time_input.text() == ""
        assert set(win._settings_from_ui().keys()) == EXPECTED_SETTINGS_KEYS
    finally:
        win.force_close()
        qt_app.processEvents()


def test_progress_updates_throttled_to_30hz_and_flushed_cleanly(qt_app, isolated_env):
    win = _make_window(qt_app)
    try:
        timer = win._progress_flush_timer
        assert timer.interval() >= 33
        assert timer.isSingleShot() is True

        url = "https://example.com/watch?v=throttle"
        win._queue_reset([("Throttle Test", url)])
        win._on_queue_item_started(url, 1, 1)

        with patch.object(win, "_apply_transfer_state_payload", wraps=win._apply_transfer_state_payload) as transfer_spy, \
                patch.object(win, "_apply_queue_progress_payload", wraps=win._apply_queue_progress_payload) as queue_spy:
            for pct in range(1, 51):
                payload = {
                    "url": url,
                    "item_index": 1,
                    "status": "Downloading...",
                    "progress": pct,
                    "download_rate": f"{pct} MiB/s",
                    "upload_rate": "0 B/s",
                    "transferred": f"{pct} MiB",
                    "eta": "00:05",
                }
                win._on_progress_update(payload)
                win._on_queue_progress(payload)

            # Leading update applied immediately, remaining 49 coalesced behind timer
            assert transfer_spy.call_count == 1
            assert queue_spy.call_count == 1
            assert timer.isActive() is True
            assert win._pending_transfer_state["progress"] == 50
            assert win._pending_queue_progress[url]["progress"] == 50

            # Trailing flush applies final coalesced 50% state without dropping data
            win._flush_pending_progress()
            assert transfer_spy.call_count == 2
            assert queue_spy.call_count == 2
            assert win.queue_table.item(0, 3).text() == "50%"
            assert win.queue_table.item(0, 4).text() == "50 MiB/s"
            assert timer.isActive() is False

        # Queue item finish clears/flushes without letting stale buffered progress overwrite 100%
        win._on_queue_progress({"url": url, "progress": 75, "download_rate": "1 MiB/s", "eta": "00:02"})
        win._on_queue_item_finished(url, True, "video")
        assert win.queue_table.item(0, 3).text() == "100%"
        assert win.queue_table.item(0, 2).text() == "Completed"
        assert url not in win._pending_queue_progress
    finally:
        win.force_close()
        assert win._progress_flush_timer.isActive() is False
        qt_app.processEvents()


def test_bundled_fonts_loaded_and_all_10_theme_presets_switch_cleanly(qt_app, isolated_env):
    from ggu_vdod.ui.qt.theme import (
        THEME_PRESETS,
        ensure_app_fonts_loaded,
        get_fonts_dir,
        get_mono_font_family,
        get_ui_font_family,
    )

    fonts_dir = get_fonts_dir()
    assert (fonts_dir / "Inter.ttf").is_file()
    assert (fonts_dir / "JetBrainsMono-Regular.ttf").is_file()
    assert (fonts_dir / "JetBrainsMono-Medium.ttf").is_file()

    families = ensure_app_fonts_loaded(qt_app)
    assert "Inter" in families
    assert "JetBrains Mono" in families
    assert get_ui_font_family() == "Inter"
    assert get_ui_font_family("Segoe UI") == "Inter"
    assert get_mono_font_family() == "JetBrains Mono"

    win = _make_window(qt_app)
    try:
        win.resize(1280, 760)
        win.show()
        qt_app.processEvents()
        assert len(THEME_PRESETS) == 10

        for preset_name in THEME_PRESETS:
            win._on_title_theme_selected(preset_name)
            qt_app.processEvents()

            assert win._config["theme_name"] == preset_name
            assert win.title_bar.theme_combo.currentText() == preset_name
            assert qt_app.property("ggu_theme")["accent"] == THEME_PRESETS[preset_name]["accent"].lower()

            # No clipped title bar controls or accidental overflow across all 10 presets
            tb = win.title_bar
            assert tb.height() == 38
            assert tb.theme_combo.width() >= tb.theme_combo.sizeHint().width()
            assert tb.update_btn.size() == QSize(28, 28)
            assert win.content_scroll.verticalScrollBar().maximum() == 0
            assert win.content_scroll.horizontalScrollBar().maximum() == 0
    finally:
        win.force_close()
        qt_app.processEvents()
