"""Tests for Step 2: QtMainWindow themed SVG assets, system tray mode, and sleep inhibition."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time
from unittest.mock import MagicMock, patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from PySide6.QtCore import QByteArray, QBuffer, QIODevice, Qt
from PySide6.QtGui import QColor, QImage, QPixmap
from PySide6.QtWidgets import QApplication, QSystemTrayIcon


@pytest.fixture
def qt_app():
    from ggu_vdod.ui.qt.application import create_qt_application

    app = create_qt_application([])
    prev_quit_on_last = app.quitOnLastWindowClosed()
    yield app
    app.setQuitOnLastWindowClosed(prev_quit_on_last)


@pytest.fixture
def isolated_env(tmp_path):
    """Isolate config/history/profiles under tmp_path so real %LOCALAPPDATA% is untouched."""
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

    try:
        with patch.dict(
            os.environ,
            {
                "LOCALAPPDATA": str(app_data_root),
                "XDG_CONFIG_HOME": str(app_data_root),
            },
        ), patch.object(paths, "CONFIG_DIR", cfg_dir), patch.object(
            paths, "CONFIG_FILE", cfg_file
        ), patch.object(
            store, "CONFIG_DIR", cfg_dir
        ), patch.object(
            store, "CONFIG_FILE", cfg_file
        ), patch.object(
            store, "HISTORY_FILE", hist_file
        ):
            isolated_mgr = manager.SettingsManager()
            with patch.object(manager, "settings_manager", isolated_mgr), patch(
                "ggu_vdod.ui.qt.main_window.settings_manager", isolated_mgr
            ):
                i18n.set_language("en", save_pref=False)
                yield {
                    "root": app_data_root,
                    "cfg_dir": Path(cfg_dir),
                    "cfg_file": Path(cfg_file),
                    "hist_file": Path(hist_file),
                    "manager": isolated_mgr,
                }
    finally:
        i18n.set_language(prev_lang, save_pref=False)
        if hasattr(paths, "set_active_config_dir"):
            paths.set_active_config_dir(prev_config_dir)
        if hasattr(paths, "set_active_profile"):
            paths.set_active_profile(prev_profile or None)


def _make_png_bytes(color: str = "#ff5500") -> bytes:
    img = QImage(32, 18, QImage.Format.Format_ARGB32)
    img.fill(QColor(color))
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")
    buf.close()
    return bytes(ba)


def _pixmap_bytes(pm: QPixmap) -> bytes:
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    pm.save(buf, "PNG")
    buf.close()
    return bytes(ba)


def _make_window(extra_settings=None, *, persist_settings=False):
    from ggu_vdod.ui.qt.main_window import QtMainWindow

    settings = {"last_update_check": int(time.time())}
    if extra_settings:
        settings.update(extra_settings)
    return QtMainWindow(settings=settings, persist_settings=persist_settings)


def test_themed_svg_icons_and_preview_placeholder_update_with_theme(qt_app, isolated_env):
    from ggu_vdod.ui.qt.theme import THEME_PRESETS

    with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True):
        window = _make_window({"theme_colors": THEME_PRESETS["Dark"]})
    try:
        assert not window.windowIcon().isNull()
        assert not qt_app.windowIcon().isNull()

        icon_widgets = (
            window.download_button,
            window.cancel_button,
            window.open_folder_button,
            window.browse_button,
            window.ffmpeg_browse_btn,
            window.cookie_browse_btn,
            window.download_thumbnail_btn,
            window.clear_log_btn,
            window.queue_clear_btn,
            window.queue_recovery_btn,
            window.queue_retry_btn,
            window.update_btn,
            window.uninstall_btn,
            window.check_library_btn,
            window.list_formats_btn,
            window.video_radio,
            window.audio_radio,
        )
        for widget in icon_widgets:
            assert not widget.icon().isNull(), f"Expected icon on {widget}"

        for idx in range(window.main_tab_widget.count()):
            assert not window.main_tab_widget.tabIcon(idx).isNull()
            assert "&" not in window.main_tab_widget.tabText(idx)

        icon_actions = (
            window.new_list_act,
            window.open_folder_act,
            window.import_file_act,
            window.import_clip_act,
            window.export_failed_act,
            window.history_act,
            window.paste_act,
            window.pref_theme_act,
            window.library_act,
            window.inspect_act,
            window.updates_act,
            window.about_act,
            window.minimize_to_tray_menu_act,
        )
        for act in icon_actions:
            assert not act.icon().isNull(), f"Expected icon on action {act.text()}"

        # Initial placeholder state
        assert window._showing_preview_placeholder is True
        assert window.preview_image.text() == ""
        assert "background" not in window.preview_image.styleSheet()
        dark_pm = window.preview_image.pixmap()
        assert dark_pm is not None and not dark_pm.isNull()
        dark_bytes = _pixmap_bytes(dark_pm)

        # Theme switch updates placeholder pixmap cleanly
        window._config["theme_colors"] = THEME_PRESETS["White"]
        window._apply_ui_theme()
        light_pm = window.preview_image.pixmap()
        assert light_pm is not None and not light_pm.isNull()
        assert _pixmap_bytes(light_pm) != dark_bytes
        assert "background" not in window.preview_image.styleSheet()

        # Loaded thumbnail clears placeholder flag and survives theme change
        window._preview_token = 1
        window._apply_preview(
            1,
            {
                "title": "Sample Video",
                "source": "youtube",
                "details": "01:00",
                "thumbnail_data": _make_png_bytes("#00aa44"),
            },
        )
        assert window._showing_preview_placeholder is False
        loaded_bytes = _pixmap_bytes(window.preview_image.pixmap())
        window._config["theme_colors"] = THEME_PRESETS["Dark"]
        window._apply_ui_theme()
        assert _pixmap_bytes(window.preview_image.pixmap()) == loaded_bytes

        # Absent thumbnail bytes in _apply_preview restores placeholder
        window._preview_token = 2
        window._apply_preview(
            2,
            {
                "title": "No Thumb Video",
                "source": "vimeo",
                "details": "02:00",
                "thumbnail_data": None,
            },
        )
        assert window._showing_preview_placeholder is True
        assert window.preview_image.text() == ""
        assert not window.preview_image.pixmap().isNull()

        # _clear_preview restores placeholder
        window._showing_preview_placeholder = False
        window._clear_preview()
        assert window._showing_preview_placeholder is True
        assert window.preview_image.text() == ""
        assert not window.preview_image.pixmap().isNull()
    finally:
        window.force_close()
        qt_app.processEvents()


def test_sleep_inhibition_acquire_release_and_dynamic_toggle(qt_app, isolated_env):
    class FakeWorker:
        def __init__(self, running=True):
            self._running = running
            self.urls = ["https://example.com/v1"]
            self.cancelled = False

        def isRunning(self):
            return self._running

        def cancel(self):
            self.cancelled = True
            self._running = False

    with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True):
        window = _make_window({"prevent_sleep": True})
    try:
        inhibitor = MagicMock()
        inhibitor.is_active = False

        def _acq(reason="Active download queue"):
            inhibitor.is_active = True
            return True

        def _rel(reason=None):
            inhibitor.is_active = False
            return True

        inhibitor.acquire.side_effect = _acq
        inhibitor.release.side_effect = _rel
        window._sleep_inhibitor = inhibitor

        window.url_text.setPlainText("https://example.com/watch?v=abc")
        with patch("ggu_vdod.ui.qt.main_window.QtDownloadWorker") as worker_cls:
            worker_inst = MagicMock()
            worker_inst.urls = ["https://example.com/watch?v=abc"]
            worker_inst.settings = {"format": "video"}
            worker_inst.isRunning.return_value = True
            worker_cls.return_value = worker_inst

            window._start_download()

        inhibitor.acquire.assert_called_once_with("Active download queue")
        assert window._tray_state == "downloading"

        # Dynamic toggle off while downloading releases sleep inhibitor
        window._download_worker = FakeWorker(running=True)
        window.prevent_sleep_act.setChecked(False)
        inhibitor.release.assert_called_with("Active download queue")

        # Dynamic toggle back on while downloading re-acquires sleep inhibitor
        window.prevent_sleep_act.setChecked(True)
        assert inhibitor.acquire.call_count == 2

        # Completion always releases sleep inhibitor
        window._download_worker = None
        window._on_download_complete(1, 0)
        assert inhibitor.release.call_count >= 2
        assert window._tray_state == "idle"

        # Starting download with prevent_sleep=False does not acquire
        inhibitor.reset_mock()
        inhibitor.is_active = False
        window.prevent_sleep_act.setChecked(False)
        with patch("ggu_vdod.ui.qt.main_window.QtDownloadWorker") as worker_cls:
            worker_inst = MagicMock()
            worker_inst.urls = ["https://example.com/watch?v=def"]
            worker_inst.settings = {"format": "video"}
            worker_cls.return_value = worker_inst
            window._start_download()
        inhibitor.acquire.assert_not_called()

        # Exception in _start_download releases and sets tray error state
        window.prevent_sleep_act.setChecked(True)
        with patch("ggu_vdod.ui.qt.main_window.QtDownloadWorker", side_effect=RuntimeError("boom")), \
                patch("ggu_vdod.ui.qt.main_window.ErrorAlertDialog") as err_dlg:
            window._start_download()
            err_dlg.return_value.exec.assert_called_once()
        assert window._tray_state == "error"
        inhibitor.release.assert_called()

        # Final force_close calls release_all
        window.force_close()
        inhibitor.release_all.assert_called_once()
    finally:
        window.force_close()
        qt_app.processEvents()


def test_minimize_to_tray_close_interception_notifications_and_force_close(qt_app, isolated_env):
    with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True), \
            patch.object(QSystemTrayIcon, "showMessage") as mock_show_msg:
        window = _make_window(
            {"minimize_to_tray": True, "tray_notifications": True},
            persist_settings=True,
        )
        try:
            assert window.can_hide_to_tray() is True
            assert window._tray_icon is not None
            assert window.minimize_to_tray_menu_act.isEnabled() is True

            window.show()
            qt_app.processEvents()
            assert window.isVisible() is True

            # Normal close hides to tray instead of quitting
            window.close()
            qt_app.processEvents()
            assert window.isVisible() is False
            assert qt_app.quitOnLastWindowClosed() is False
            assert mock_show_msg.call_count == 1
            first_title, first_body, *_ = mock_show_msg.call_args.args
            assert "Background" in first_title
            assert "tray" in first_body.lower()

            # Second hide_to_tray does not repeat first-time hidden hint
            window.hide_to_tray(show_message=True)
            assert mock_show_msg.call_count == 1

            # Completion notification when hidden in tray (success)
            window._on_download_complete(3, 0)
            assert mock_show_msg.call_count == 2
            ok_title, ok_body, *_ = mock_show_msg.call_args.args
            assert "Completed" in ok_title
            assert "3" in ok_body
            assert window._tray_state == "idle"

            # Completion notification when hidden in tray (failures -> error state)
            window._on_download_complete(1, 2)
            assert mock_show_msg.call_count == 3
            err_title, err_body, *_ = mock_show_msg.call_args.args
            assert "Errors" in err_title
            assert "1" in err_body and "2" in err_body
            assert window._tray_state == "error"

            # Tray activation restores window and resets idle error state
            window._on_tray_activated(QSystemTrayIcon.ActivationReason.DoubleClick)
            qt_app.processEvents()
            assert window.isVisible() is True
            assert qt_app.quitOnLastWindowClosed() is True
            assert window._tray_state == "idle"

            # Tray Trigger toggles back to hidden when visible, then restores
            window._on_tray_activated(QSystemTrayIcon.ActivationReason.Trigger)
            qt_app.processEvents()
            assert window.isVisible() is False
            window._on_tray_activated(QSystemTrayIcon.ActivationReason.Trigger)
            qt_app.processEvents()
            assert window.isVisible() is True

            # force_close() bypasses minimize_to_tray and hides tray icon
            with patch.object(window._tray_icon, "hide") as mock_tray_hide:
                assert window.force_close() is True
                mock_tray_hide.assert_called_once()
        finally:
            window.force_close()
            qt_app.processEvents()


def test_minimized_startup_bring_to_front_and_unavailable_tray_fallback(qt_app, isolated_env):
    # 1. With tray available: start_minimized_to_tray hides without balloon; bring_to_front restores
    with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True), \
            patch.object(QSystemTrayIcon, "showMessage") as mock_show_msg:
        win = _make_window({"minimize_to_tray": False, "tray_notifications": True})
        try:
            win.start_minimized_to_tray()
            qt_app.processEvents()
            assert win.isVisible() is False
            mock_show_msg.assert_not_called()

            win.bring_to_front()
            qt_app.processEvents()
            assert win.isVisible() is True
            assert qt_app.quitOnLastWindowClosed() is True
        finally:
            win.force_close()
            qt_app.processEvents()

    # 2. With tray unavailable: graceful fallback
    with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False):
        win_no_tray = _make_window({"minimize_to_tray": True})
        try:
            assert win_no_tray.can_hide_to_tray() is False
            assert win_no_tray._tray_icon is None
            assert win_no_tray.minimize_to_tray_menu_act.isEnabled() is False
            assert win_no_tray.hide_to_tray() is False

            with patch.object(win_no_tray, "showMinimized") as mock_min:
                win_no_tray.start_minimized_to_tray()
                mock_min.assert_called_once()

            # Closing with minimize_to_tray=True still closes normally when tray unavailable
            assert win_no_tray.close() is True
        finally:
            win_no_tray.force_close()
            qt_app.processEvents()


def test_tray_and_sleep_preferences_persist_in_isolated_config_without_leaking(qt_app, isolated_env):
    cfg_file = isolated_env["cfg_file"]
    with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True):
        window = _make_window(
            {
                "minimize_to_tray": False,
                "tray_notifications": True,
                "prevent_sleep": True,
            },
            persist_settings=True,
        )
        try:
            window.minimize_to_tray_act.setChecked(True)
            window.tray_notifications_act.setChecked(False)
            window.prevent_sleep_act.setChecked(False)

            snapshot = window._settings_from_ui()
            assert snapshot["minimize_to_tray"] is True
            assert snapshot["tray_notifications"] is False
            assert snapshot["prevent_sleep"] is False

            # Retranslate keeps all new menu & tray labels intact
            window._retranslate_ui()
            assert window.minimize_to_tray_menu_act.text()
            assert window.minimize_to_tray_act.text()
            assert window.tray_notifications_act.text()
            assert window.prevent_sleep_act.text()
            assert window._tray_quit_act.text()
        finally:
            window.force_close()
            qt_app.processEvents()

    assert cfg_file.is_file()
    persisted = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert persisted["minimize_to_tray"] is True
    assert persisted["tray_notifications"] is False
    assert persisted["prevent_sleep"] is False
