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
    "shorts_filter",
    "max_concurrent_downloads",
    "speed_limit_kbps",
    "post_queue_action",
    "ffmpeg_path",
    "cookies_browser",
    "cookies_file",
    "remember_cookie_file",
    "proxy",
    "embed_subtitles",
    "auto_subtitles",
    "subtitle_langs",
    "embed_metadata",
    "embed_chapters",
    "split_chapters",
    "embed_thumbnail",
    "live_start_from_beginning",
    "exact_format_id",
    "duplicate_policy",
    "sponsorblock_mode",
    "sponsorblock_categories",
    "force_reencode",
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
    "converter_device",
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
    "clipboard_watcher_enabled",
    "clipboard_auto_start",
    "developer_mode",
    "last_update_check",
    "custom_presets",
    "active_preset_id",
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
        _cleanup_window(win, qt_app)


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

        # Developer Mode defaults to False: hides inbox_btn and developer header
        assert win.developer_mode_act.isChecked() is False
        assert rail.is_developer_mode() is False
        assert rail.inbox_btn.isVisible() is False
        assert rail.developer_header.isVisible() is False

        # Toggling Developer Mode ON reveals Mailpit inbox button and lets it switch to Mailpit
        win.developer_mode_act.setChecked(True)
        qt_app.processEvents()
        assert rail.is_developer_mode() is True
        assert rail.inbox_btn.isVisible() is True
        assert rail.developer_header.isVisible() is True

        # Clicking rail pages switches stacked page
        rail.sessions_btn.click()
        assert win.page_stack.currentWidget() is win.account_widget
        rail.inbox_btn.click()
        assert win.page_stack.currentWidget() is win.test_inbox_widget

        # Toggling Developer Mode OFF hides inbox_btn and redirects Mailpit back to Downloader (index 0)
        win.developer_mode_act.setChecked(False)
        qt_app.processEvents()
        assert rail.is_developer_mode() is False
        assert rail.inbox_btn.isVisible() is False
        assert rail.developer_header.isVisible() is False
        assert win.page_stack.currentIndex() == 0
        assert win.page_stack.currentWidget() is win.content_scroll

        rail.sessions_btn.click()
        assert win.page_stack.currentWidget() is win.account_widget
        rail.downloader_btn.click()
        assert win.page_stack.currentWidget() is win.content_scroll
    finally:
        _cleanup_window(win, qt_app)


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
        win.resize(1280, 720)
        win.show()
        qt_app.processEvents()

        # Single-viewport guarantee at 1280x720 and 1280x760 when drawer is collapsed
        assert win.content_scroll.verticalScrollBar().maximum() == 0
        assert win.content_scroll.horizontalScrollBar().maximum() == 0

        # Top 2-column Bento layout: UrlInputCard above PreviewCard in left column,
        # OptionsCard in right column with flush bottom edges & 16:9 preview
        url_card = win.url_card
        preview_card = win.preview_card
        options_card = win.options_card
        assert url_card.objectName() == "UrlInputCard"
        assert preview_card.objectName() == "PreviewCard"
        assert options_card.objectName() == "OptionsCard"
        assert url_card.x() == preview_card.x()
        assert preview_card.y() > url_card.geometry().bottom()
        assert url_card.y() == options_card.y()
        assert preview_card.minimumWidth() >= 360
        assert preview_card.width() > options_card.width()
        assert preview_card.geometry().bottom() == options_card.geometry().bottom()
        assert win.preview_image.width() >= 280
        assert win.preview_image.height() >= 158
        assert win.preview_image.size() == QSize(280, 158)
        assert abs((win.preview_image.width() / win.preview_image.height()) - (16 / 9)) < 0.02

        # Uniform 36px form controls & dedicated Single video only row; no Re-Encode pill on OptionsCard
        for ctrl in (
            win.preset_combo,
            win._mode_switch_frame,
            win.quality_combo,
            win.output_format_combo,
            win.output_path,
            win.browse_button,
            win.open_folder_button,
            win.download_button,
            win.pause_resume_button,
            win.cancel_button,
            win.advanced_toggle,
        ):
            assert ctrl.height() == 36

        from PySide6.QtWidgets import QAbstractButton
        assert not hasattr(win, "plan_pill_btn")
        for btn in options_card.findChildren(QAbstractButton):
            assert "re-encode" not in btn.text().lower()
            assert "instant remux" not in btn.text().lower()

        single_top = win.single_only_check.mapTo(options_card, QPoint(0, 0)).y()
        save_as_bottom = (
            win.output_format_combo.mapTo(options_card, QPoint(0, 0)).y()
            + win.output_format_combo.height()
        )
        output_path_bottom = (
            win.output_path.mapTo(options_card, QPoint(0, 0)).y() + win.output_path.height()
        )
        download_top = win.download_button.mapTo(options_card, QPoint(0, 0)).y()
        assert single_top > save_as_bottom
        assert single_top > output_path_bottom
        assert single_top + win.single_only_check.height() < download_top

        # Resizing up to 1920x1080 enlarges 16:9 preview to >=300x169 while preserving flush edges
        win.resize(1920, 1080)
        qt_app.processEvents()
        assert win.preview_image.width() >= 300
        assert win.preview_image.height() >= 169
        assert win.preview_image.size() == QSize(300, 169)
        assert abs((win.preview_image.width() / win.preview_image.height()) - (16 / 9)) < 0.02
        assert preview_card.geometry().bottom() == options_card.geometry().bottom()

        win.resize(1280, 760)
        qt_app.processEvents()
        assert win.content_scroll.verticalScrollBar().maximum() == 0
        assert win.content_scroll.horizontalScrollBar().maximum() == 0
        assert win.preview_image.size() == QSize(280, 158)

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

        assert win.queue_retry_btn.objectName() == "QueueRetryBtn"
        assert win.queue_retry_btn.property("hasFailed") == "false"
        assert win.queue_retry_btn.isEnabled() is False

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

        # QueueRetryBtn turns warning (hasFailed="true") when >0 failures, returns to secondary on clear
        win._on_queue_item_finished("https://example.com/watch?v=delegate123", False, "video")
        win._on_queue_completed(0, 1)
        qt_app.processEvents()
        assert win.queue_retry_btn.property("hasFailed") == "true"
        assert win.queue_retry_btn.isEnabled() is True

        win._clear_queue_view()
        qt_app.processEvents()
        assert win.queue_retry_btn.property("hasFailed") == "false"
        assert win.queue_retry_btn.isEnabled() is False
    finally:
        _cleanup_window(win, qt_app)


def test_advanced_drawer_tabs_esc_reset_override_counter_and_42_keys(qt_app, isolated_env, tmp_path):
    win = _make_window(qt_app)
    try:
        win.resize(1280, 760)
        win.show()
        qt_app.processEvents()

        drawer = win.advanced_drawer
        assert drawer.is_open() is False
        assert drawer.stack.count() == 3

        # Preserve all 57 _settings_from_ui() keys
        snapshot = win._settings_from_ui()
        assert len(snapshot) == 57
        assert set(snapshot.keys()) == EXPECTED_SETTINGS_KEYS

        # Open drawer via advanced_toggle and verify geometry/sync
        drawer.open_drawer(animate=False)
        qt_app.processEvents()
        assert drawer.is_open() is True
        assert drawer.isVisible() is True
        assert win.advanced_toggle.isChecked() is True
        assert drawer.PANEL_WIDTH == 600
        assert drawer.panel.width() == 600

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
        _cleanup_window(win, qt_app)


def test_progress_updates_throttled_to_100ms_and_flushed_cleanly(qt_app, isolated_env):
    win = _make_window(qt_app)
    try:
        timer = win._progress_flush_timer
        assert timer.interval() == 100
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
        _cleanup_window(win, qt_app)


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
        _cleanup_window(win, qt_app)


def test_polish_statusbar_smooth_progress_and_ema_smoothing(qt_app, isolated_env):
    from PySide6.QtCore import QEasingCurve, QPropertyAnimation
    from ggu_vdod.ui.qt.widgets import _EMA_ALPHA

    win = _make_window(qt_app)
    try:
        win.resize(1280, 760)
        win.show()
        qt_app.processEvents()

        bar = win.transfer_status
        assert bar.height() == 38
        assert bar.minimumHeight() == 38
        assert bar.maximumHeight() == 38

        # Fixed / min-width telemetry slots prevent horizontal jitter
        assert bar.download_rate_label.minimumWidth() >= 95
        assert bar.upload_rate_label.minimumWidth() >= 85
        assert bar.transferred_label.minimumWidth() >= 155
        assert bar.eta_label.minimumWidth() >= 80
        assert bar.pct_label.width() == 42
        assert bar.pct_label.minimumWidth() == 42
        assert bar.pct_label.maximumWidth() == 42

        # SmoothProgressBar: 220x8 content box (+1px theme border => 222x10 outer), 0..1000 range, 220ms OutCubic
        prog = bar.progress
        assert "min-width: 220px" in prog.styleSheet()
        assert "max-width: 220px" in prog.styleSheet()
        assert "min-height: 8px" in prog.styleSheet()
        assert "max-height: 8px" in prog.styleSheet()
        assert 220 <= prog.width() <= 222
        assert 8 <= prog.height() <= 10
        assert prog.minimum() == 0
        assert prog.maximum() == 1000
        assert prog._anim.duration() == 220
        assert prog._anim.easingCurve().type() == QEasingCurve.Type.OutCubic

        prog.set_target_progress(64.5)
        assert prog.target_progress == pytest.approx(64.5)
        assert prog._anim.endValue() == 645
        assert prog._anim.state() == QPropertyAnimation.State.Running

        prog.set_target_progress(0.0)
        assert prog.target_progress == 0.0
        assert prog.value() == 0
        assert prog._anim.state() == QPropertyAnimation.State.Stopped

        # EMA speed smoothing (alpha=0.25) & idle reset
        assert _EMA_ALPHA == pytest.approx(0.25)
        bar.set_transfer_state(
            status="Status: Downloading...",
            download_rate="10 MiB/s",
            upload_rate="2 MiB/s",
            transferred="10 MiB",
            eta="00:10",
            progress=25.0,
        )
        assert bar._ema_dl_bps == pytest.approx(10.0 * (1024 ** 2))
        assert bar._ema_ul_bps == pytest.approx(2.0 * (1024 ** 2))

        bar.set_transfer_state(
            status="Status: Downloading...",
            download_rate="2 MiB/s",
            upload_rate="0 B/s",
            transferred="12 MiB",
            eta="00:08",
            progress=40.0,
        )
        # 10 * 0.75 + 2 * 0.25 = 8.0 MB/s
        assert bar._ema_dl_bps == pytest.approx(8.0 * (1024 ** 2))
        assert bar._ema_ul_bps == 0.0
        assert "8.0 MB/s" in bar.download_rate_label.text()

        bar.set_transfer_state(
            status="Ready",
            download_rate="5 MiB/s",
            upload_rate="1 MiB/s",
            transferred="0 B",
            eta="—",
            progress=0.0,
        )
        assert bar._ema_dl_bps == 0.0
        assert bar._ema_ul_bps == 0.0
        assert bar.download_rate_label.text() == "↓ 0 B/s"
        assert bar.upload_rate_label.text() == "↑ 0 B/s"

        bar.set_transfer_state(
            status="Status: Downloading...",
            download_rate="4 MiB/s",
            upload_rate="0 B/s",
            transferred="4 MiB",
            eta="00:05",
            progress=50.0,
        )
        assert bar._ema_dl_bps > 0.0
        bar.set_transfer_state(
            status="Status: Completed",
            download_rate="4 MiB/s",
            upload_rate="0 B/s",
            transferred="8 MiB",
            eta="00:00",
            progress=100.0,
        )
        assert bar._ema_dl_bps == 0.0
        assert bar.download_rate_label.text() == "↓ 0 B/s"
        assert win._progress_flush_timer.interval() == 100
    finally:
        _cleanup_window(win, qt_app)


def test_polish_combobox_svg_arrows_and_zero_px_font_sizes(qt_app, isolated_env):
    import re
    from ggu_vdod.ui.qt.icons import themed_svg_qss_path
    from ggu_vdod.ui.qt.theme import THEME_PRESETS, apply_theme, theme_palette_tokens

    # Zero font-size: <N>px anywhere in src/ggu_vdod/ui/qt/*.py
    qt_dir = SOURCE_ROOT / "ggu_vdod" / "ui" / "qt"
    for py_file in sorted(qt_dir.glob("*.py")):
        src_text = py_file.read_text(encoding="utf-8")
        assert re.search(r"font-size\s*:\s*\d+px", src_text) is None, f"px font-size found in {py_file.name}"

    generated_paths: dict[str, str] = {}
    for theme_name in ("Dark", "White"):
        theme = THEME_PRESETS[theme_name]
        tokens = theme_palette_tokens(theme)
        apply_theme(qt_app, theme)
        qss = qt_app.styleSheet()

        drop_match = re.search(r"QComboBox::drop-down\s*\{([^}]*)\}", qss)
        assert drop_match is not None, f"Missing QComboBox::drop-down in {theme_name}"
        drop_block = drop_match.group(1)
        assert "border: none;" in drop_block
        assert "width: 28px;" in drop_block

        arrow_match = re.search(r"QComboBox::down-arrow\s*\{([^}]*)\}", qss)
        assert arrow_match is not None, f"Missing QComboBox::down-arrow in {theme_name}"
        arrow_block = arrow_match.group(1)
        url_match = re.search(r"image:\s*url\(([^)]+)\)", arrow_block)
        assert url_match is not None, f"Missing SVG url(...) on QComboBox::down-arrow in {theme_name}"

        svg_path = Path(url_match.group(1))
        assert svg_path.is_file()
        assert svg_path.suffix.lower() == ".svg"
        expected_path = themed_svg_qss_path("chevron_down", theme=theme, color=tokens["text"])
        assert svg_path.as_posix() == expected_path
        svg_text = svg_path.read_text(encoding="utf-8")
        assert "currentColor" not in svg_text
        assert tokens["text"].lower() in svg_text.lower()
        generated_paths[theme_name] = svg_path.as_posix()

    assert generated_paths["Dark"] != generated_paths["White"]


def test_polish_options_widths_batch_nav_and_drawer_icons(qt_app, isolated_env):
    from ggu_vdod.ui.qt.theme import THEME_PRESETS

    win = _make_window(qt_app)
    try:
        win.resize(1280, 760)
        win.show()
        qt_app.processEvents()

        # Section 3: Bento OptionsCard full-width rows, 50/50 splits, and uniform 36px heights
        assert win.preset_combo.height() == 36
        assert win._mode_switch_frame.height() == 36
        assert win._mode_switch_frame.width() == win.preset_combo.width()
        assert abs(win.video_radio.width() - win.audio_radio.width()) <= 2

        assert win.quality_combo.height() == 36
        assert win.output_format_combo.height() == 36
        assert abs(win.quality_combo.width() - win.output_format_combo.width()) <= 2
        assert win.preset_combo.width() >= win.quality_combo.width() + win.output_format_combo.width()

        assert win.output_path.height() == 36
        assert win.browse_button.height() == 36
        assert win.open_folder_button.size() == QSize(36, 36)
        assert win.download_button.height() == 36
        assert win.pause_resume_button.height() == 36
        assert win.cancel_button.height() == 36
        assert win.advanced_toggle.height() == 36
        assert abs(win.pause_resume_button.width() - win.cancel_button.width()) <= 2
        assert abs(win.cancel_button.width() - win.advanced_toggle.width()) <= 2

        # Section 4: Restored batch navigation & drawer close icons across Dark & White themes
        for theme_name in ("Dark", "White"):
            win._config["theme_name"] = theme_name
            win._config["theme_colors"] = THEME_PRESETS[theme_name]
            win._apply_ui_theme()
            qt_app.processEvents()

            for btn in (win.prev_batch_btn, win.next_batch_btn):
                assert btn.size() == QSize(30, 30)
                assert btn.text() == ""
                assert btn.iconSize() == QSize(16, 16)
                assert not btn.icon().isNull()

            close_btn = win.advanced_drawer.close_icon_btn
            assert close_btn.size() == QSize(32, 32)
            assert close_btn.iconSize() == QSize(16, 16)
            assert not close_btn.icon().isNull()
            assert close_btn.toolTip() == "Close (Esc)"
    finally:
        _cleanup_window(win, qt_app)


def test_polish_zero_horizontal_scrollbars_drawer_fit_and_amp_escaping(qt_app, isolated_env):
    import re
    from PySide6.QtWidgets import QCheckBox, QComboBox, QGroupBox, QLineEdit, QPushButton, QToolButton, QWidget

    win = _make_window(qt_app)
    try:
        win.resize(1280, 760)
        win.show()
        qt_app.processEvents()

        drawer = win.advanced_drawer
        for scroll_or_table in (
            win.content_scroll,
            drawer.scroll_area,
            win.queue_table,
            win.account_widget.table,
            win.test_inbox_widget.table,
        ):
            assert scroll_or_table.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff

        assert win.content_scroll.horizontalScrollBar().maximum() == 0
        assert win.queue_table.horizontalScrollBar().maximum() == 0

        drawer.open_drawer(animate=False)
        qt_app.processEvents()
        assert drawer.PANEL_WIDTH == 600
        assert drawer.panel.width() == 600

        # All 3 drawer tabs fit within viewport without horizontal scroll or clipped controls
        for tab_idx in range(3):
            drawer.set_current_tab(tab_idx)
            qt_app.processEvents()

            assert drawer.scroll_area.horizontalScrollBar().maximum() == 0
            viewport = drawer.scroll_area.viewport()
            vp_w = viewport.width()
            assert drawer.stack.width() <= vp_w

            page = drawer.stack.widget(tab_idx)
            for child in page.findChildren(QWidget):
                if not isinstance(child, (QPushButton, QToolButton, QLineEdit, QComboBox, QCheckBox)):
                    continue
                if not child.isVisible():
                    continue
                top_left = child.mapTo(viewport, QPoint(0, 0))
                assert top_left.x() >= 0, f"Tab {tab_idx} clipped left: {child.objectName() or type(child).__name__}"
                assert top_left.x() + child.width() <= vp_w + 1, (
                    f"Tab {tab_idx} overflowed right ({top_left.x() + child.width()} > {vp_w}): "
                    f"{child.text() if hasattr(child, 'text') else type(child).__name__}"
                )
                if isinstance(child, (QPushButton, QToolButton)):
                    assert child.width() >= child.minimumSizeHint().width()

        # && escaping on drawer tabs and groupboxes (no unescaped single '&')
        assert drawer.drawer_tab_auth.text() == "Auth && Media"
        assert drawer.drawer_tab_convert.text() == "Conversion && Trim"
        assert drawer.drawer_tab_ffmpeg.text() == "FFmpeg && Libraries"
        for btn in (drawer.drawer_tab_auth, drawer.drawer_tab_convert, drawer.drawer_tab_ffmpeg):
            assert re.search(r"(?<!&)&(?!&)", btn.text()) is None

        drawer_boxes = (
            win.auth_box,
            win.subtitles_box,
            win.meta_box,
            win.sponsorblock_box,
            win.conv_box,
            win.trim_box,
            win.ffmpeg_box,
            win.lib_box,
        )
        for box in drawer_boxes:
            assert isinstance(box, QGroupBox)
            title = box.title()
            if "&" in title:
                assert "&&" in title
                assert re.search(r"(?<!&)&(?!&)", title) is None
    finally:
        _cleanup_window(win, qt_app)


def test_polish_preview_dimensions_card_symmetry_and_uniform_spacing(qt_app, isolated_env):
    win = _make_window(qt_app)
    try:
        win.resize(1280, 760)
        win.show()
        qt_app.processEvents()

        url_card = win.url_card
        preview_card = win.preview_card
        options_card = win.options_card

        assert win.preview_image.size() == QSize(280, 158)
        assert preview_card.minimumWidth() >= 360
        assert url_card.y() == options_card.y()
        assert preview_card.geometry().bottom() == options_card.geometry().bottom()

        scroll_layout = win.content_scroll.widget().layout()
        sm = scroll_layout.contentsMargins()
        assert (sm.left(), sm.top(), sm.right(), sm.bottom()) == (16, 16, 16, 16)
        assert scroll_layout.spacing() == 12

        top_bento_item = scroll_layout.itemAt(1)
        assert top_bento_item is not None and top_bento_item.layout() is not None
        assert top_bento_item.layout().spacing() == 12
        left_col_item = top_bento_item.layout().itemAt(0)
        assert left_col_item is not None and left_col_item.layout() is not None
        assert left_col_item.layout().spacing() == 12

        for card in (url_card, preview_card, options_card):
            m = card.layout().contentsMargins()
            assert (m.left(), m.top(), m.right(), m.bottom()) == (16, 16, 16, 16)
    finally:
        _cleanup_window(win, qt_app)


def test_duplicate_policy_drawer_control_persistence_and_skipped_rendering(qt_app, isolated_env):
    from ggu_vdod.ui.qt.controls import QueueItemDelegate

    win = _make_window(qt_app, persist_settings=True)
    reloaded = None
    try:
        win.resize(1280, 760)
        win.show()
        qt_app.processEvents()

        # Archive DB must stay isolated inside tmp cfg_dir (never %LOCALAPPDATA%\GGU_VDOD)
        assert win.archive_db.db_path == isolated_env["cfg_dir"] / "archive.db"

        combo = win.duplicate_policy_combo
        assert [combo.itemData(i) for i in range(combo.count())] == [
            "skip",
            "better_only",
            "rename",
            "overwrite",
        ]
        assert combo.currentData() == "skip"
        assert win._settings_from_ui()["duplicate_policy"] == "skip"

        # Selecting non-default policy updates override counter and persists to config.json
        idx = combo.findData("better_only")
        assert idx >= 0
        combo.setCurrentIndex(idx)
        qt_app.processEvents()
        assert win._count_advanced_overrides() >= 1
        assert win._settings_from_ui()["duplicate_policy"] == "better_only"
        win._save_settings()

        reloaded = _make_window(qt_app, persist_settings=False)
        reloaded._config = isolated_env["manager"].snapshot()
        reloaded._restore_settings()
        assert reloaded.duplicate_policy_combo.currentData() == "better_only"
        _cleanup_window(reloaded, qt_app)
        reloaded = None

        # Skipped job rendering: status_label, "skipped" role, and 100% progress
        url = "https://example.com/watch?v=dup-skip"
        win._queue_reset([("Duplicate Clip", url)])
        win._on_queue_item_finished(
            url,
            True,
            "video",
            {
                "skipped": True,
                "status_label": "Skipped (Already best quality)",
                "job": {"status": "skipped", "status_label": "Skipped (Already best quality)"},
            },
        )
        assert win.queue_table.item(0, 2).text() == "Skipped (Already best quality)"
        assert win.queue_table.item(0, 2).data(Qt.ItemDataRole.UserRole) == "skipped"
        assert win.queue_table.item(0, 3).text() == "100%"

        delegate = win.queue_table.itemDelegate()
        assert isinstance(delegate, QueueItemDelegate)
        img = QImage(640, 48, QImage.Format.Format_ARGB32)
        img.fill(0)
        painter = QPainter(img)
        try:
            opt = QStyleOptionViewItem()
            opt.rect = QRect(0, 0, 160, QueueItemDelegate.ROW_HEIGHT)
            delegate.paint(painter, opt, win.queue_table.model().index(0, 2))
        finally:
            painter.end()

        # Reset Defaults restores "skip"
        win.advanced_drawer.reset_btn.click()
        qt_app.processEvents()
        assert win.duplicate_policy_combo.currentData() == "skip"
    finally:
        if reloaded is not None:
            _cleanup_window(reloaded, qt_app)
        _cleanup_window(win, qt_app)
        assert win.archive_db._closed is True


def test_startup_queue_restore_banner_show_restore_and_dismiss(qt_app, isolated_env):
    from ggu_vdod.core.archive_db import ArchiveDB
    from ggu_vdod.download.model import DownloadJob, JobStatus
    from ggu_vdod.services.i18n import i18n

    db_path = isolated_env["cfg_dir"] / "archive.db"
    seed_jobs = [
        DownloadJob(url="https://example.com/done", title="Done", status=JobStatus.COMPLETED, progress=100.0),
        DownloadJob(url="https://example.com/one", title="Unfinished 1", status=JobStatus.DOWNLOADING, progress=42.0),
        DownloadJob(url="https://example.com/two", title="Unfinished 2", status=JobStatus.QUEUED),
    ]
    with ArchiveDB(db_path) as seed_db:
        seed_db.save_queue_snapshot(seed_jobs)

    # 1. Startup detects unfinished jobs, shows banner above UrlInputCard without adding scrollbars, and Restore loads queue
    win1 = _make_window(qt_app)
    try:
        win1.resize(1280, 760)
        win1.show()
        qt_app.processEvents()

        assert win1.archive_db.db_path == db_path
        banner = win1.queue_restore_banner
        assert banner.isVisible() is True
        assert "2" in banner.message_label.text()
        assert win1.content_scroll.verticalScrollBar().maximum() == 0
        assert win1.content_scroll.horizontalScrollBar().maximum() == 0

        # Arabic RTL retranslation preserves {n} placeholder cleanly
        i18n.set_language("ar", save_pref=False)
        qt_app.processEvents()
        assert "2" in banner.message_label.text()
        i18n.set_language("en", save_pref=False)
        qt_app.processEvents()

        banner.restore_btn.click()
        qt_app.processEvents()
        assert banner.isVisible() is False
        assert win1.queue_table.rowCount() == 2
        assert win1.url_text.toPlainText().splitlines() == [
            "https://example.com/one",
            "https://example.com/two",
        ]
        assert win1.queue_clear_btn.isEnabled() is True

        # Debounced 250ms timer schedules and persists progress updates, then completion clears snapshot
        win1._apply_queue_progress_payload({
            "url": "https://example.com/one",
            "progress": 65,
            "download_rate": "3 MiB/s",
            "eta": "00:08",
        })
        assert win1._queue_snapshot_timer.interval() == 250
        assert win1._queue_snapshot_timer.isActive() is True
        win1._persist_queue_snapshot_now()
        win1._queue_snapshot_timer.stop()
        assert len(win1.archive_db.load_unfinished_queue()) == 2

        win1._on_queue_item_finished("https://example.com/one", True, "video")
        win1._on_queue_item_finished("https://example.com/two", True, "video")
        win1._on_queue_completed(2, 0)
        assert win1.archive_db.load_unfinished_queue() == []
    finally:
        _cleanup_window(win1, qt_app)
        assert win1.archive_db._closed is True

    # 2. Dismiss clears persisted snapshot and hides banner
    with ArchiveDB(db_path) as seed_db:
        seed_db.save_queue_snapshot([
            DownloadJob(url="https://example.com/dismiss-me", title="Dismiss Me", status=JobStatus.QUEUED),
        ])

    win2 = _make_window(qt_app)
    try:
        win2.resize(1280, 760)
        win2.show()
        qt_app.processEvents()
        assert win2.queue_restore_banner.isVisible() is True

        win2.queue_restore_banner.dismiss_btn.click()
        qt_app.processEvents()
        assert win2.queue_restore_banner.isVisible() is False
        assert win2.archive_db.load_unfinished_queue() == []
    finally:
        _cleanup_window(win2, qt_app)
        assert win2.archive_db._closed is True


def test_sponsorblock_chapters_drawer_roundtrip_badge_and_retranslation(qt_app, isolated_env):
    from ggu_vdod.core.constants import DEFAULT_SPONSORBLOCK_CATEGORIES, SPONSORBLOCK_CATEGORIES
    from ggu_vdod.services.i18n import i18n

    win = _make_window(qt_app, persist_settings=True)
    reloaded = None
    try:
        win.resize(1280, 760)
        win.show()
        qt_app.processEvents()

        # Defaults: mode="off", categories disabled while mode=="off", embed_chapters=True, split_chapters=False
        assert win.sponsorblock_mode_combo.currentData() == "off"
        assert len(win.sponsorblock_category_checks) == 8
        assert list(win.sponsorblock_category_checks.keys()) == list(SPONSORBLOCK_CATEGORIES)
        for cat, cb in win.sponsorblock_category_checks.items():
            assert cb.isEnabled() is False
            assert cb.isChecked() is (cat in DEFAULT_SPONSORBLOCK_CATEGORIES)
        assert win.embed_chapters_check.isChecked() is True
        assert win.split_chapters_check.isChecked() is False
        assert win._count_advanced_overrides() == 0

        # Switching SponsorBlock mode enables all 8 category checkboxes and increments override badge
        mark_idx = win.sponsorblock_mode_combo.findData("mark")
        assert mark_idx >= 0
        win.sponsorblock_mode_combo.setCurrentIndex(mark_idx)
        qt_app.processEvents()
        assert all(cb.isEnabled() for cb in win.sponsorblock_category_checks.values())
        assert win._count_advanced_overrides() == 1

        # Customize categories & chapters
        win.sponsorblock_category_checks["intro"].setChecked(True)
        win.sponsorblock_category_checks["selfpromo"].setChecked(False)
        win.embed_chapters_check.setChecked(False)
        win.split_chapters_check.setChecked(True)
        qt_app.processEvents()
        # 3 overrides: sponsorblock_mode != "off", embed_chapters == False, split_chapters == True
        assert win._count_advanced_overrides() == 3
        assert win.nav_rail.advanced_badge.text() == "3"
        assert win.advanced_toggle.text() == "Advanced (3)"

        snap = win._settings_from_ui()
        assert snap["sponsorblock_mode"] == "mark"
        assert snap["sponsorblock_categories"] == ["sponsor", "intro", "interaction"]
        assert snap["embed_chapters"] is False
        assert snap["split_chapters"] is True
        win._save_settings()

        # Reload into fresh window from isolated config.json
        reloaded = _make_window(qt_app, persist_settings=False)
        reloaded._config = isolated_env["manager"].snapshot()
        reloaded._restore_settings()
        assert reloaded.sponsorblock_mode_combo.currentData() == "mark"
        assert reloaded.sponsorblock_category_checks["intro"].isEnabled() is True
        assert reloaded.sponsorblock_category_checks["intro"].isChecked() is True
        assert reloaded.sponsorblock_category_checks["selfpromo"].isChecked() is False
        assert reloaded.embed_chapters_check.isChecked() is False
        assert reloaded.split_chapters_check.isChecked() is True
        assert reloaded._count_advanced_overrides() == 3

        # Arabic RTL retranslation updates SponsorBlock & Chapter controls cleanly
        i18n.set_language("ar", save_pref=False)
        qt_app.processEvents()
        assert win.sponsorblock_mode_combo.itemText(0) != "Off"
        assert win.split_chapters_check.text() != "Split into separate files by chapter"
        i18n.set_language("en", save_pref=False)
        qt_app.processEvents()

        # Reset Defaults restores SponsorBlock & Chapters back to defaults (0 overrides)
        win.advanced_drawer.reset_btn.click()
        qt_app.processEvents()
        assert win.sponsorblock_mode_combo.currentData() == "off"
        assert all(not cb.isEnabled() for cb in win.sponsorblock_category_checks.values())
        assert win.embed_chapters_check.isChecked() is True
        assert win.split_chapters_check.isChecked() is False
        assert win._count_advanced_overrides() == 0
    finally:
        if reloaded is not None:
            _cleanup_window(reloaded, qt_app)
        _cleanup_window(win, qt_app)


def test_smart_clipboard_watcher_menu_toggle_statusbar_and_self_copy(qt_app, isolated_env):
    win = _make_window(qt_app, persist_settings=True)
    try:
        win.resize(1280, 760)
        win.show()
        qt_app.processEvents()

        act = win.clipboard_watcher_act
        assert act.isCheckable() is True
        assert act.isChecked() is False
        assert act.icon().isNull() is True
        assert win.clipboard_watcher.is_enabled() is False
        assert win.transfer_status.clipboard_indicator.isVisible() is False

        # Toggling ON enables watcher, persists setting, and reveals status bar tooltip indicator
        act.setChecked(True)
        qt_app.processEvents()
        assert win.clipboard_watcher.is_enabled() is True
        assert win._settings_from_ui()["clipboard_watcher_enabled"] is True
        assert isolated_env["manager"].get("clipboard_watcher_enabled") is True
        assert win.transfer_status.clipboard_indicator.isVisible() is True
        assert "clipboard" in win.transfer_status.clipboard_indicator.toolTip().lower()

        # Programmatic Copy Log calls suppress_next_change() before writing clipboard
        win.log_box.appendPlainText("[INFO] Sample log line")
        with patch.object(win.clipboard_watcher, "suppress_next_change", wraps=win.clipboard_watcher.suppress_next_change) as sup_spy:
            win._copy_log_text()
        assert sup_spy.call_count == 1
        assert win.clipboard_watcher._suppress_next_change is False or sup_spy.called

        # Close stops watcher cleanly
        with patch.object(win.clipboard_watcher, "stop", wraps=win.clipboard_watcher.stop) as stop_spy:
            _cleanup_window(win, qt_app)
        assert stop_spy.call_count >= 1
    except Exception:
        _cleanup_window(win, qt_app)
        raise


def test_v044_preset_dropdown_custom_crud_and_live_plan_pill(qt_app, isolated_env):
    from PySide6.QtWidgets import QInputDialog, QMessageBox
    from ggu_vdod.core.plan_preview import build_download_plan
    from ggu_vdod.services.i18n import i18n
    from ggu_vdod.ui.qt.theme import THEME_PRESETS

    win = _make_window(qt_app, persist_settings=True)
    reloaded = None
    try:
        win.resize(1280, 760)
        win.show()
        qt_app.processEvents()

        # Full-width Preset QComboBox in Bento OptionsCard, and plan_pill_btn removed from Main UI
        assert win.preset_combo.height() == 36
        assert win.preset_combo.width() >= 300
        assert not hasattr(win, "plan_pill_btn")

        # Group headers exist and are non-selectable
        combo = win.preset_combo
        model = combo.model()
        headers = {}
        for idx in range(combo.count()):
            data = str(combo.itemData(idx) or "")
            if data.startswith("header:"):
                headers[data.split(":", 1)[1]] = model.item(idx)
        assert {"Smart Presets", "Creator Presets", "Custom Profiles"}.issubset(set(headers))
        for header_item in headers.values():
            assert header_item.flags() == Qt.ItemFlag.NoItemFlags

        # Default Video MP4 -> Instant Remux plan, force_reencode=False, live options summary
        assert win.force_reencode_check.isChecked() is False
        assert win._settings_from_ui()["force_reencode"] is False
        assert build_download_plan(win._settings_from_ui()).execution_mode == "instant_remux"
        assert win.options_summary_lbl.text() == "Best available · MP4"

        # Selecting creator_premiere updates Mode/Quality/Save As/Drawer + force_reencode + persists + toast
        premiere_idx = combo.findData("preset:creator_premiere")
        assert premiere_idx >= 0
        combo.setCurrentIndex(premiere_idx)
        qt_app.processEvents()

        assert win.video_radio.isChecked() is True
        assert win.quality_combo.currentText() == "Best available"
        assert win.output_format_combo.currentText() == "MP4"
        assert win.video_codec_combo.currentText() == "H.264"
        assert win.sample_rate_combo.currentText() == "48000"
        assert win.channel_combo.currentText() == "Stereo"
        assert win.force_reencode_check.isChecked() is True
        assert win._settings_from_ui()["force_reencode"] is True
        assert win._settings_from_ui()["active_preset_id"] == "creator_premiere"
        assert isolated_env["manager"].get("active_preset_id") == "creator_premiere"
        assert build_download_plan(win._settings_from_ui()).execution_mode == "transcode"
        assert win._inline_toast is not None
        assert win._inline_toast.isVisible() is True
        assert "Premiere Pro" in win._inline_toast.text()

        # Selecting smart_mp3 switches to Audio MP3 320 kbps + thumbnail embed + force_reencode
        mp3_idx = combo.findData("preset:smart_mp3")
        assert mp3_idx >= 0
        combo.setCurrentIndex(mp3_idx)
        qt_app.processEvents()

        assert win.audio_radio.isChecked() is True
        assert win.quality_combo.currentText() == "320 kbps (Best)"
        assert win.output_format_combo.currentText() == "MP3"
        assert win.options_summary_lbl.text() == "320 kbps (Best) · MP3"
        assert win.embed_thumb_check.isChecked() is True
        assert win.force_reencode_check.isChecked() is True
        assert win._settings_from_ui()["active_preset_id"] == "smart_mp3"
        assert build_download_plan(win._settings_from_ui()).execution_mode == "transcode"

        # Save Current as Preset... -> creates custom preset, persists, and enables Delete
        save_idx = combo.findData("action:save_custom")
        assert save_idx >= 0
        with patch.object(QInputDialog, "getText", return_value=("Studio MP3 320", True)):
            combo.setCurrentIndex(save_idx)
        qt_app.processEvents()

        custom_list = isolated_env["manager"].get("custom_presets")
        assert len(custom_list) == 1
        saved_id = custom_list[0]["preset_id"]
        assert custom_list[0]["name"] == "Studio MP3 320"
        assert custom_list[0]["force_reencode"] is True
        assert win._settings_from_ui()["active_preset_id"] == saved_id
        assert combo.findData(f"preset:{saved_id}") >= 0
        del_idx = combo.findData("action:delete_custom")
        assert del_idx >= 0
        assert model.item(del_idx).isEnabled() is True

        # Reload into fresh window verifies custom preset + active_preset_id + force_reencode restore
        reloaded = _make_window(qt_app, persist_settings=False)
        reloaded._config = isolated_env["manager"].snapshot()
        reloaded._restore_settings()
        assert reloaded._settings_from_ui()["active_preset_id"] == saved_id
        assert reloaded.preset_combo.currentData() == f"preset:{saved_id}"
        assert reloaded.force_reencode_check.isChecked() is True

        # Delete Active Custom Preset... removes custom profile and resets active_preset_id
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            combo.setCurrentIndex(del_idx)
        qt_app.processEvents()

        assert isolated_env["manager"].get("custom_presets") == []
        assert isolated_env["manager"].get("active_preset_id") == ""
        assert combo.findData(f"preset:{saved_id}") == -1
        del_idx_after = combo.findData("action:delete_custom")
        assert model.item(del_idx_after).isEnabled() is False

        # Live plan transitions: Video MP4 Auto -> instant_remux; resolution/force_reencode -> transcode; M4A passthrough -> instant_remux
        win.video_radio.click()
        qt_app.processEvents()
        win.force_reencode_check.setChecked(False)
        win._set_combo_value(win.output_format_combo, "MP4")
        win._set_combo_value(win.video_codec_combo, "Auto")
        win._set_combo_value(win.sample_rate_combo, "Source")
        win._set_combo_value(win.channel_combo, "Source")
        qt_app.processEvents()
        assert build_download_plan(win._settings_from_ui()).execution_mode == "instant_remux"

        win._set_combo_value(win.resolution_combo, "1280x720")
        qt_app.processEvents()
        assert build_download_plan(win._settings_from_ui()).execution_mode == "transcode"

        win._set_combo_value(win.resolution_combo, "Source")
        qt_app.processEvents()
        assert build_download_plan(win._settings_from_ui()).execution_mode == "instant_remux"

        win.force_reencode_check.setChecked(True)
        qt_app.processEvents()
        assert build_download_plan(win._settings_from_ui()).execution_mode == "transcode"
        win.force_reencode_check.setChecked(False)

        # Preview metadata passthrough check for M4A audio
        win.audio_radio.click()
        win._set_combo_value(win.output_format_combo, "M4A")
        win._set_combo_value(win.quality_combo, "128 kbps")
        win._apply_preview(
            win._preview_token,
            {
                "title": "Sample Audio",
                "details": "Creator • 3:00",
                "source": "YouTube",
                "ext": "m4a",
                "abr": 128,
            },
        )
        qt_app.processEvents()
        assert build_download_plan(
            win._settings_from_ui(),
            preview_meta=win._current_preview_meta(),
        ).execution_mode == "instant_remux"

        # Theme & Arabic RTL retranslation (colon-free home labels & clean drawer plan CTA)
        win._config["theme_name"] = "White"
        win._config["theme_colors"] = THEME_PRESETS["White"]
        win._apply_ui_theme()
        i18n.set_language("ar", save_pref=False)
        qt_app.processEvents()
        assert win.preset_lbl_widget.text() != "Preset"
        assert not win.preset_lbl_widget.text().endswith((":", "："))
        assert win.open_plan_cli_btn.text() != "Download Plan && Raw CLI..."
        assert qt_app.layoutDirection() == Qt.LayoutDirection.RightToLeft
        i18n.set_language("en", save_pref=False)
        qt_app.processEvents()
        assert win.preset_lbl_widget.text() == "Preset"
        assert qt_app.layoutDirection() == Qt.LayoutDirection.LeftToRight
    finally:
        if reloaded is not None:
            _cleanup_window(reloaded, qt_app)
        _cleanup_window(win, qt_app)


def test_v044_download_plan_dialog_secrets_copy_theme_and_zero_hscroll(qt_app, isolated_env, tmp_path):
    import re
    from PySide6.QtWidgets import QApplication, QLabel
    from ggu_vdod.ui.qt.dialogs import DownloadPlanDialog
    from ggu_vdod.ui.qt.theme import THEME_PRESETS, apply_theme

    emoji_re = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF\u2300-\u23FF]")
    cookies_file = tmp_path / "secret_cookies.txt"
    cookies_file.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")

    win = _make_window(qt_app, persist_settings=False)
    try:
        win.resize(1280, 760)
        win.show()
        qt_app.processEvents()

        win.url_text.setPlainText("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        win.proxy_input.setText("http://alice:TopSecret123@proxy.local:8080")
        win.cookie_file_input.setText(str(cookies_file))
        win._set_combo_value(win.video_codec_combo, "H.264")
        win.download_subs_check.setChecked(True)
        qt_app.processEvents()

        # Verify View menu action, Advanced Drawer button, and Command Palette all launch DownloadPlanDialog
        launched = []
        plan_cmd = next(
            c for c in win._build_command_palette_items() if c.command_id == "action:open_download_plan"
        )
        with patch.object(
            DownloadPlanDialog,
            "exec",
            new=lambda dlg_self: (launched.append(dlg_self), 0)[1],
        ):
            win.download_plan_act.trigger()
            win.open_plan_cli_btn.click()
            win._execute_command_palette_item(plan_cmd)
            qt_app.processEvents()

        assert len(launched) == 3
        for extra_dlg in launched[1:]:
            extra_dlg.close()
            extra_dlg.deleteLater()
        dlg = launched[0]
        assert isinstance(dlg, DownloadPlanDialog)
        dlg.resize(680, 540)
        dlg.show()
        qt_app.processEvents()

        # Zero emojis anywhere inside DownloadPlanDialog
        for lbl in dlg.findChildren(QLabel):
            assert emoji_re.search(lbl.text()) is None, f"Emoji in label: {lbl.text()}"
        assert dlg.mode_badge_lbl.text() == "Re-Encode"

        # Zero horizontal scrollbars & redacted by default
        assert dlg.overrides_list.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        assert dlg.cli_box.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        assert dlg.overrides_list.horizontalScrollBar().maximum() == 0
        assert dlg.cli_box.horizontalScrollBar().maximum() == 0

        assert dlg.include_secrets_check.isChecked() is False
        assert dlg.redacted_badge.isVisible() is True
        redacted_cmd = dlg.cli_box.toPlainText()
        assert "TopSecret123" not in redacted_cmd
        assert "http://alice:***@proxy.local:8080" in redacted_cmd
        assert "secret_cookies.txt" not in redacted_cmd
        assert "<REDACTED_COOKIES_PATH>" in redacted_cmd
        assert "H.264" in dlg.format_summary_val.text()
        assert "Video codec override: H.264" in dlg.reason_val.text()

        # Toggle [Include Secrets] ON reveals credentials & path live
        dlg.include_secrets_check.setChecked(True)
        qt_app.processEvents()
        assert dlg.redacted_badge.isVisible() is False
        unredacted_cmd = dlg.cli_box.toPlainText()
        assert "http://alice:TopSecret123@proxy.local:8080" in unredacted_cmd
        assert str(cookies_file) in unredacted_cmd

        # [Copy Command] calls clipboard_watcher.suppress_next_change() and copies CLI text
        win.clipboard_watcher.set_enabled(True)
        with patch.object(
            win.clipboard_watcher,
            "suppress_next_change",
            wraps=win.clipboard_watcher.suppress_next_change,
        ) as sup_spy:
            dlg.copy_cmd_btn.click()
            qt_app.processEvents()
        assert sup_spy.call_count == 1
        assert QApplication.clipboard().text() == unredacted_cmd
        assert dlg.copy_cmd_btn.text() == "Copied!"

        # Theme-aware refresh across Dark & White themes
        for theme_name in ("Dark", "White"):
            apply_theme(qt_app, THEME_PRESETS[theme_name])
            qt_app.processEvents()
            assert "DownloadPlanModeBadge" in dlg.mode_badge_lbl.styleSheet()

        dlg.close()
        dlg.deleteLater()
    finally:
        _cleanup_window(win, qt_app)


def test_v045_shorts_filter_drawer_persistence_override_and_retranslate(qt_app, isolated_env):
    from ggu_vdod.services.i18n import i18n

    win = _make_window(qt_app, persist_settings=True)
    reloaded = None
    try:
        win.resize(1280, 760)
        win.show()
        qt_app.processEvents()

        # Default is "all" -> 0 overrides
        assert win.shorts_filter_combo.currentData() == "all"
        assert win._settings_from_ui()["shorts_filter"] == "all"
        assert win._count_advanced_overrides() == 0

        # Selecting "exclude_shorts" updates override counter and persists
        ex_idx = win.shorts_filter_combo.findData("exclude_shorts")
        assert ex_idx >= 0
        win.shorts_filter_combo.setCurrentIndex(ex_idx)
        qt_app.processEvents()
        win._save_settings()

        assert win._settings_from_ui()["shorts_filter"] == "exclude_shorts"
        assert isolated_env["manager"].get("shorts_filter") == "exclude_shorts"
        assert win._count_advanced_overrides() == 1

        # Reload into fresh window verifies persistence
        reloaded = _make_window(qt_app, persist_settings=False)
        reloaded._config = isolated_env["manager"].snapshot()
        reloaded._restore_settings()
        assert reloaded.shorts_filter_combo.currentData() == "exclude_shorts"
        assert reloaded._settings_from_ui()["shorts_filter"] == "exclude_shorts"
        assert reloaded._count_advanced_overrides() == 1

        # Arabic RTL retranslation + reset back to English
        i18n.set_language("ar", save_pref=False)
        qt_app.processEvents()
        assert win.shorts_filter_lbl.text() != "Shorts filter:"
        assert win.shorts_filter_combo.itemText(1) != "Exclude Shorts"
        i18n.set_language("en", save_pref=False)
        qt_app.processEvents()
        assert win.shorts_filter_lbl.text() == "Shorts filter:"
        assert win.shorts_filter_combo.itemText(1) == "Exclude Shorts"

        # Reset Defaults restores "all" and clears override count
        win.advanced_drawer.reset_btn.click()
        qt_app.processEvents()
        assert win.shorts_filter_combo.currentData() == "all"
        assert win._settings_from_ui()["shorts_filter"] == "all"
        assert win._count_advanced_overrides() == 0
    finally:
        if reloaded is not None:
            _cleanup_window(reloaded, qt_app)
        _cleanup_window(win, qt_app)


def test_v045_playlist_picker_dialog_fetch_filter_range_and_preview_card_wiring(qt_app, isolated_env):
    from PySide6.QtWidgets import QDialog, QLabel
    from ggu_vdod.ui.qt.playlist_picker_dialog import PlaylistPickerDialog
    from ggu_vdod.ui.qt.theme import THEME_PRESETS, apply_theme

    sample_entries = [
        {
            "id": "vid1",
            "title": "Deep Dive Tutorial",
            "duration": 620,
            "uploader": "Channel Alpha",
            "webpage_url": "https://www.youtube.com/watch?v=vid1",
        },
        {
            "id": "sh1",
            "title": "Quick Tip #shorts",
            "duration": 35,
            "uploader": "Channel Alpha",
            "webpage_url": "https://www.youtube.com/shorts/sh1",
        },
        {
            "id": "vid2",
            "title": "Architecture Walkthrough",
            "duration": 905,
            "uploader": "Channel Beta",
            "webpage_url": "https://www.youtube.com/watch?v=vid2",
        },
        {
            "id": "sh2",
            "title": "Behind the Scenes",
            "duration": 45,
            "uploader": "Channel Beta",
            "ie_key": "Youtube",
            "webpage_url": "https://www.youtube.com/watch?v=sh2",
        },
    ]

    # 1. Standalone PlaylistPickerDialog with off-UI-thread custom fetcher
    def fake_fetcher(url, *, settings=None, playlist_end=500, cancel_check=None):
        assert playlist_end == 500
        return "Sample Playlist", list(sample_entries)

    dlg = PlaylistPickerDialog(
        "https://www.youtube.com/playlist?list=PLTEST123",
        fetcher=fake_fetcher,
    )
    try:
        dlg.show()
        deadline = time.monotonic() + 3.0
        while dlg.table.rowCount() == 0 and time.monotonic() < deadline:
            qt_app.processEvents()
            time.sleep(0.01)

        assert dlg.width() == 740
        assert dlg.height() == 520
        assert dlg.table.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        assert dlg.table.horizontalScrollBar().maximum() == 0
        assert dlg.table.rowCount() == 4
        assert "Selected 0 / 4 items" in dlg.selection_count_lbl.text()
        assert dlg.add_selected_btn.isEnabled() is False

        # Short pill badges appear on Short rows (rows 1 and 3)
        short_badges = dlg.table.findChildren(QLabel, "ShortPillBadge")
        assert len(short_badges) == 2

        # Range apply selects 1-based indices "1, 3"
        dlg.range_input.setText("1, 3")
        dlg.apply_range_btn.click()
        qt_app.processEvents()
        assert "Selected 2 / 4 items" in dlg.selection_count_lbl.text()
        assert dlg.add_selected_btn.isEnabled() is True
        assert dlg.selected_urls() == [
            "https://www.youtube.com/watch?v=vid1",
            "https://www.youtube.com/watch?v=vid2",
        ]

        # Shorts filter dropdown filters rows cleanly
        excl_idx = dlg.shorts_filter_combo.findData("exclude_shorts")
        dlg.shorts_filter_combo.setCurrentIndex(excl_idx)
        qt_app.processEvents()
        assert dlg.table.rowCount() == 2

        only_idx = dlg.shorts_filter_combo.findData("only_shorts")
        dlg.shorts_filter_combo.setCurrentIndex(only_idx)
        qt_app.processEvents()
        assert dlg.table.rowCount() == 2

        # [None] clears visible, [Invert] selects visible Shorts, [All] selects visible
        dlg.select_none_btn.click()
        qt_app.processEvents()
        assert dlg.selected_urls() == []
        dlg.invert_btn.click()
        qt_app.processEvents()
        assert len(dlg.selected_urls()) == 2

        # Show All + search filter
        all_idx = dlg.shorts_filter_combo.findData("all")
        dlg.shorts_filter_combo.setCurrentIndex(all_idx)
        dlg.search_input.setText("Walkthrough")
        qt_app.processEvents()
        assert dlg.table.rowCount() == 1
        assert dlg.table.item(0, 2).text() == "Architecture Walkthrough"

        # Theme-aware refresh across Dark & White
        for theme_name in ("Dark", "White"):
            apply_theme(qt_app, THEME_PRESETS[theme_name])
            qt_app.processEvents()
            assert "PlaylistPickerTable" in dlg.table.styleSheet()
    finally:
        dlg.close()
        dlg.deleteLater()
        qt_app.processEvents()

    # 2. PreviewCard Pick Items... visibility + appending selected URLs to UrlInput
    win = _make_window(qt_app)
    try:
        win.resize(1280, 760)
        win.show()
        qt_app.processEvents()

        # Hidden on non-playlist single video
        win.url_text.setPlainText("https://www.youtube.com/watch?v=single1")
        win._apply_preview(
            win._preview_token,
            {"title": "Single", "details": "Creator • 2:00", "source": "YouTube"},
        )
        qt_app.processEvents()
        assert win.pick_playlist_btn.isVisible() is False
        assert win.pick_playlist_btn.isEnabled() is False

        # Shown & enabled when playlist metadata arrives
        win._apply_preview(
            win._preview_token,
            {
                "title": "Mix Item 1",
                "details": "Creator • 4:00",
                "source": "YouTube",
                "is_playlist": True,
                "playlist_count": 4,
            },
        )
        qt_app.processEvents()
        assert win.pick_playlist_btn.isVisible() is True
        assert win.pick_playlist_btn.isEnabled() is True

        # Clicking Pick Items... appends selected URLs into UrlInput
        with patch("ggu_vdod.ui.qt.main_window.PlaylistPickerDialog") as picker_cls:
            inst = picker_cls.return_value
            inst.exec.return_value = QDialog.DialogCode.Accepted
            inst.selected_urls.return_value = [
                "https://www.youtube.com/watch?v=vid1",
                "https://www.youtube.com/watch?v=vid2",
            ]
            win.pick_playlist_btn.click()
            qt_app.processEvents()

        lines = [line.strip() for line in win.url_text.toPlainText().splitlines() if line.strip()]
        assert "https://www.youtube.com/watch?v=vid1" in lines
        assert "https://www.youtube.com/watch?v=vid2" in lines
    finally:
        _cleanup_window(win, qt_app)


def test_v045_command_palette_ctrl_k_navigation_and_instant_actions(qt_app, isolated_env):
    from PySide6.QtGui import QKeySequence
    from ggu_vdod.ui.qt.command_palette import CommandPalette
    from ggu_vdod.ui.qt.theme import THEME_PRESETS

    win = _make_window(qt_app, persist_settings=False)
    try:
        win.resize(1280, 760)
        win.show()
        qt_app.processEvents()

        # Ctrl+K action & Ctrl+P fallback bound with zero conflicts
        assert win.command_palette_act.shortcut() == QKeySequence("Ctrl+K")
        assert hasattr(win, "_command_palette_fallback_shortcut")
        assert win._command_palette_fallback_shortcut.key() == QKeySequence("Ctrl+P")

        commands = win._build_command_palette_items()
        titles = [c.title for c in commands]
        for expected_title in (
            "Preset: Best MP4",
            "Preset: Premiere Pro",
            "Paste & Start Queue",
            "Open Download Plan / CLI",
            "Open Advanced Options",
            "Pick Playlist Items...",
            "Open Save Folder",
            "Retry Failed",
            "Clear Queue",
            "Check for Updates",
            "Toggle Compact Sidebar",
            "Toggle Developer Mode",
            "Toggle Smart Clipboard Watcher",
        ):
            assert expected_title in titles
        for theme_label in THEME_PRESETS:
            assert f"Switch Theme: {theme_label}" in titles

        # Test CommandPalette spotlight UI, keyboard navigation, and execution
        executed = []
        palette = CommandPalette(
            commands,
            on_execute=lambda cmd: (executed.append(cmd), win._execute_command_palette_item(cmd)),
            parent=win,
        )
        try:
            palette.show()
            qt_app.processEvents()

            assert palette.width() == 520
            assert bool(palette.windowFlags() & Qt.WindowType.Popup)
            assert bool(palette.windowFlags() & Qt.WindowType.FramelessWindowHint)
            assert "border-radius: 12px" in palette.frame.styleSheet()
            assert palette.results_list.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff

            # Down / Up navigation
            first_cmd = palette.current_highlighted_command()
            assert first_cmd is not None
            down_ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Down, Qt.KeyboardModifier.NoModifier)
            palette.eventFilter(palette.search_input, down_ev)
            second_cmd = palette.current_highlighted_command()
            assert second_cmd is not None and second_cmd != first_cmd
            up_ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Up, Qt.KeyboardModifier.NoModifier)
            palette.eventFilter(palette.search_input, up_ev)
            assert palette.current_highlighted_command() == first_cmd

            # Esc closes palette cleanly
            esc_ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
            assert palette.eventFilter(palette.search_input, esc_ev) is True
            assert palette.result() == 0

            # Search & Enter executes "Switch Theme: Midnight Blue"
            palette.show()
            palette.search_input.setText("Midnight Blue")
            qt_app.processEvents()
            assert palette.current_highlighted_command().command_id == "theme:Midnight Blue"
            enter_ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
            palette.eventFilter(palette.search_input, enter_ev)
            qt_app.processEvents()
            assert win._config["theme_name"] == "Midnight Blue"
            assert executed[-1].command_id == "theme:Midnight Blue"

            # Search & execute "Open Advanced Options"
            palette.show()
            palette.search_input.setText("Open Advanced")
            qt_app.processEvents()
            palette.trigger_current()
            qt_app.processEvents()
            assert win.advanced_drawer.is_open() is True

            # Search & execute "Toggle Developer Mode"
            assert win._is_developer_mode_enabled() is False
            palette.show()
            palette.search_input.setText("Developer Mode")
            qt_app.processEvents()
            palette.trigger_current()
            qt_app.processEvents()
            assert win._is_developer_mode_enabled() is True
        finally:
            palette.close()
            palette.deleteLater()
            qt_app.processEvents()
    finally:
        _cleanup_window(win, qt_app)


def test_v046_drawer_concurrency_speed_limit_and_override_badge(qt_app, isolated_env):
    from ggu_vdod.ui.qt.main_window import QtMainWindow

    win = _make_window(qt_app, persist_settings=True)
    reloaded = None
    try:
        win.resize(1280, 760)
        win.show()
        qt_app.processEvents()

        # Defaults
        assert win.max_concurrent_spin.minimum() == 1
        assert win.max_concurrent_spin.maximum() == 8
        assert win.max_concurrent_spin.value() == 3
        assert win.speed_limit_combo.currentData() == 0
        assert win.speed_limit_custom_spin.isVisible() is False
        assert win._count_advanced_overrides() == 0

        # Open Auth & Media tab in drawer and select non-defaults + Custom KB/s
        win.advanced_drawer.open_drawer(tab_index=0, animate=False)
        qt_app.processEvents()

        win.max_concurrent_spin.setValue(6)
        custom_idx = win.speed_limit_combo.findData("custom")
        assert custom_idx >= 0
        win.speed_limit_combo.setCurrentIndex(custom_idx)
        win.speed_limit_custom_spin.setValue(750)
        qt_app.processEvents()

        assert win.speed_limit_custom_spin.isVisible() is True
        assert win._current_speed_limit_kbps() == 750
        assert win._count_advanced_overrides() == 2
        assert win.nav_rail.advanced_badge.text() == "2"
        assert win.advanced_toggle.text() == "Advanced (2)"
        assert win.advanced_drawer.scroll_area.horizontalScrollBar().maximum() == 0

        # Persist & reload via SettingsManager
        win._save_settings()
        reloaded = QtMainWindow(persist_settings=False)
        assert reloaded.max_concurrent_spin.value() == 6
        assert reloaded.speed_limit_combo.currentData() == "custom"
        assert reloaded.speed_limit_custom_spin.value() == 750
        assert reloaded._count_advanced_overrides() == 2

        # Preset speed (2 MB/s -> 2048 KB/s) hides custom spinbox
        idx_2m = win.speed_limit_combo.findData(2048)
        assert idx_2m >= 0
        win.speed_limit_combo.setCurrentIndex(idx_2m)
        qt_app.processEvents()
        assert win.speed_limit_custom_spin.isVisible() is False
        assert win._current_speed_limit_kbps() == 2048

        # Reset Defaults clears concurrency, speed limit, and post-queue action
        pq_idx = win.post_queue_action_combo.findData("sleep")
        win.post_queue_action_combo.setCurrentIndex(pq_idx)
        win.advanced_drawer.reset_btn.click()
        qt_app.processEvents()
        assert win.max_concurrent_spin.value() == 3
        assert win.speed_limit_combo.currentData() == 0
        assert win.speed_limit_custom_spin.isVisible() is False
        assert win.post_queue_action_combo.currentData() == "none"
        assert win._count_advanced_overrides() == 0
    finally:
        if reloaded is not None:
            _cleanup_window(reloaded, qt_app)
        _cleanup_window(win, qt_app)


def test_v046_queue_job_id_aggregate_telemetry_pause_resume_and_context_menu(qt_app, isolated_env):
    from unittest.mock import MagicMock
    from PySide6.QtWidgets import QApplication

    win = _make_window(qt_app)
    try:
        win.resize(1280, 760)
        win.show()
        qt_app.processEvents()

        assert win.content_scroll.horizontalScrollBar().maximum() == 0
        assert win.pause_resume_button.isEnabled() is False
        assert win.pause_resume_button.text() == "Pause"

        u1 = "https://example.invalid/v1"
        u2 = "https://example.invalid/v2"
        u3 = "https://example.invalid/v3"
        win._queue_reset([("One", u1, "job-1"), ("Two", u2, "job-2"), ("Three", u3, "job-3")])
        assert win._row_job_id(0) == "job-1"
        assert win._queue_row_for_job("job-2", u2) == 1

        # Aggregate telemetry wiring into TransferStatusBar
        win._on_aggregate_progress({
            "status": "Downloading 2 / 3",
            "active": 2,
            "total": 3,
            "speed_bps": 2 * 1024 * 1024,
            "download_rate": "2.00 MiB/s",
            "downloaded_bytes": 1572864,
            "total_bytes": 4194304,
            "transferred": "1.50 MiB / 4.00 MiB",
            "pct": 37.5,
            "progress": 37.5,
        })
        win._flush_pending_progress()
        qt_app.processEvents()

        assert win.transfer_status.status_label.text() == "Downloading 2 / 3"
        assert win.transfer_status.download_rate_label.text().startswith("↓ ")
        assert "0 B/s" not in win.transfer_status.download_rate_label.text()
        assert win.transfer_status.transferred_label.text() == "1.50 MiB / 4.00 MiB"
        assert win.transfer_status.progress.target_progress == pytest.approx(37.5)

        # Fake active worker with engine pause/resume/move_job_to_top
        fake_engine = MagicMock()
        fake_engine.pause_job.return_value = True
        fake_engine.resume_job.return_value = True
        fake_engine.pause_all.return_value = 3
        fake_engine.resume_all.return_value = 3
        fake_engine.move_job_to_top.return_value = True

        fake_worker = MagicMock()
        fake_worker.engine = fake_engine
        fake_worker.isRunning.return_value = True
        fake_worker.pause_job.side_effect = fake_engine.pause_job
        fake_worker.resume_job.side_effect = fake_engine.resume_job
        fake_worker.pause_all.side_effect = fake_engine.pause_all
        fake_worker.resume_all.side_effect = fake_engine.resume_all
        fake_worker.move_job_to_top.side_effect = fake_engine.move_job_to_top
        win._download_worker = fake_worker

        win._sync_pause_resume_button()
        assert win.pause_resume_button.isEnabled() is True
        assert win.pause_resume_button.text() == "Pause"

        # Toggle Pause -> Resume -> Pause via OptionsCard button
        win.pause_resume_button.click()
        qt_app.processEvents()
        fake_engine.pause_all.assert_called_once()
        assert win.pause_resume_button.text() == "Resume"
        assert win.queue_table.item(0, 2).text() == "Paused"

        win.pause_resume_button.click()
        qt_app.processEvents()
        fake_engine.resume_all.assert_called_once()
        assert win.pause_resume_button.text() == "Pause"
        assert win.queue_table.item(0, 2).text() == "Queued"

        # Context menu on row 2: Move to Top, Pause, Resume, Copy URL, Remove from Queue, Open Save Folder
        menu = win._build_queue_context_menu(2)
        actions = menu._queue_actions
        assert actions["pause"].isEnabled() is True
        assert actions["resume"].isEnabled() is False
        assert actions["move_to_top"].isEnabled() is True
        assert actions["copy_url"].isEnabled() is True
        assert actions["remove"].isEnabled() is True
        assert actions["open_folder"].isEnabled() is True

        actions["move_to_top"].trigger()
        qt_app.processEvents()
        fake_engine.move_job_to_top.assert_called_once_with("job-3")
        assert win._row_job_id(0) == "job-3"
        assert win.queue_table.item(0, 0).text() == "1"

        # Pause row 0 then Resume row 0
        menu0 = win._build_queue_context_menu(0)
        menu0._queue_actions["pause"].trigger()
        qt_app.processEvents()
        fake_engine.pause_job.assert_called_once_with("job-3")
        assert win.queue_table.item(0, 2).text() == "Paused"

        menu0_paused = win._build_queue_context_menu(0)
        assert menu0_paused._queue_actions["resume"].isEnabled() is True
        menu0_paused._queue_actions["resume"].trigger()
        qt_app.processEvents()
        fake_engine.resume_job.assert_called_once_with("job-3")
        assert win.queue_table.item(0, 2).text() == "Queued"

        # Copy URL calls suppress_next_change() before writing clipboard
        with patch.object(
            win.clipboard_watcher,
            "suppress_next_change",
            wraps=win.clipboard_watcher.suppress_next_change,
        ) as sup_spy:
            menu0._queue_actions["copy_url"].trigger()
            qt_app.processEvents()
        sup_spy.assert_called_once()
        assert QApplication.clipboard().text() == u3

        # Open Save Folder invokes QDesktopServices.openUrl
        with patch("ggu_vdod.ui.qt.main_window.QDesktopServices.openUrl", return_value=True) as open_url_mock:
            menu0._queue_actions["open_folder"].trigger()
        open_url_mock.assert_called_once()

        # Remove from Queue removes row & renumbers
        menu0._queue_actions["remove"].trigger()
        qt_app.processEvents()
        assert win.queue_table.rowCount() == 2
        assert win._row_job_id(0) == "job-1"

        # Retry action when idle & row failed
        win._download_worker = None
        fake_worker.isRunning.return_value = False
        win._queue_set_status_by_row(1, "Failed", "failed")
        menu_failed = win._build_queue_context_menu(1)
        assert menu_failed._queue_actions["retry"].isEnabled() is True
        with patch.object(win, "_start_download") as start_mock:
            menu_failed._queue_actions["retry"].trigger()
        start_mock.assert_called_once()
        assert win.url_text.toPlainText().strip() == u2
    finally:
        win._download_worker = None
        _cleanup_window(win, qt_app)


def test_v046_after_queue_dropdown_auto_reset_and_power_countdown_dialog(qt_app, isolated_env):
    from PySide6.QtWidgets import QDialog
    from ggu_vdod.ui.qt.dialogs import PowerCountdownDialog
    from ggu_vdod.ui.qt.theme import THEME_PRESETS, apply_theme

    # 1. After-queue dropdown resets immediately in UI & SettingsManager before action
    win = _make_window(qt_app, persist_settings=True)
    try:
        win.resize(1280, 760)
        win.show()
        qt_app.processEvents()

        actions_present = [
            win.post_queue_action_combo.itemData(i)
            for i in range(win.post_queue_action_combo.count())
        ]
        assert actions_present == ["none", "open_folder", "sleep", "hibernate", "shutdown"]

        # Cancelled run does NOT trigger or reset
        win.post_queue_action_combo.setCurrentIndex(win.post_queue_action_combo.findData("open_folder"))
        win._last_run_cancelled = True
        with patch("ggu_vdod.ui.qt.main_window.execute_power_action") as exec_mock:
            win._on_download_complete(2, 0)
        exec_mock.assert_not_called()
        assert win.post_queue_action_combo.currentData() == "open_folder"

        # Zero completed items does NOT trigger
        win._last_run_cancelled = False
        with patch("ggu_vdod.ui.qt.main_window.execute_power_action") as exec_mock:
            win._on_download_complete(0, 1)
        exec_mock.assert_not_called()

        # open_folder resets UI & SettingsManager FIRST, then calls execute_power_action
        seen_state_during_exec = []

        def _capture_state(action, **kwargs):
            seen_state_during_exec.append((
                action,
                win.post_queue_action_combo.currentData(),
                win.settings_manager.get("post_queue_action"),
                kwargs.get("folder_path"),
            ))
            return True

        with patch("ggu_vdod.ui.qt.main_window.execute_power_action", side_effect=_capture_state) as exec_mock:
            win._on_download_complete(2, 0)
        exec_mock.assert_called_once()
        assert seen_state_during_exec[0][0] == "open_folder"
        assert seen_state_during_exec[0][1] == "none"
        assert seen_state_during_exec[0][2] == "none"

        # sleep/hibernate/shutdown resets UI & SettingsManager FIRST, then shows PowerCountdownDialog
        win.post_queue_action_combo.setCurrentIndex(win.post_queue_action_combo.findData("shutdown"))
        win._save_settings()
        with patch("ggu_vdod.ui.qt.main_window.PowerCountdownDialog") as dlg_cls:
            dlg_cls.return_value.exec.return_value = QDialog.DialogCode.Rejected
            win._on_download_complete(1, 0)
        assert win.post_queue_action_combo.currentData() == "none"
        assert win.settings_manager.get("post_queue_action") == "none"
        dlg_cls.assert_called_once_with("shutdown", parent=win)
    finally:
        _cleanup_window(win, qt_app)

    # 2. PowerCountdownDialog countdown, Cancel, Execute Now, and theme refresh
    exec_calls = []
    dlg_cancel = PowerCountdownDialog(
        "sleep",
        countdown_seconds=30,
        on_execute=exec_calls.append,
    )
    try:
        assert "30s" in dlg_cancel.message_label.text()
        assert "sleep" in dlg_cancel.message_label.text().lower()
        for theme_name in ("Dark", "White"):
            apply_theme(qt_app, THEME_PRESETS[theme_name])
            qt_app.processEvents()
            assert "PowerActionBadge" in dlg_cancel.action_badge_lbl.styleSheet()
        dlg_cancel.cancel_btn.click()
        qt_app.processEvents()
        assert dlg_cancel.result() == QDialog.DialogCode.Rejected
        assert exec_calls == []
    finally:
        dlg_cancel.close()
        dlg_cancel.deleteLater()
        qt_app.processEvents()

    exec_now_calls = []
    dlg_now = PowerCountdownDialog(
        "hibernate",
        countdown_seconds=30,
        on_execute=exec_now_calls.append,
    )
    try:
        assert "30s" in dlg_now.message_label.text()
        dlg_now.execute_now_btn.click()
        qt_app.processEvents()
        assert dlg_now.result() == QDialog.DialogCode.Accepted
        assert exec_now_calls == ["hibernate"]
    finally:
        dlg_now.close()
        dlg_now.deleteLater()
        qt_app.processEvents()

    tick_calls = []
    dlg_tick = PowerCountdownDialog(
        "shutdown",
        countdown_seconds=2,
        on_execute=tick_calls.append,
    )
    try:
        dlg_tick._on_tick()
        assert dlg_tick.remaining_seconds == 1
        assert tick_calls == []
        assert "1s" in dlg_tick.message_label.text()
        dlg_tick._on_tick()
        assert dlg_tick.remaining_seconds == 0
        assert tick_calls == ["shutdown"]
    finally:
        dlg_tick.close()
        dlg_tick.deleteLater()
        qt_app.processEvents()
