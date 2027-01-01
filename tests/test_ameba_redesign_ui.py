"""Verification gate UI tests for the AMEBA Studio minimal redesign."""

from __future__ import annotations

import os
from pathlib import Path
import sys
from unittest.mock import patch

import pytest
from PySide6.QtCore import QEvent, QTimer
from PySide6.QtWidgets import QSystemTrayIcon

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from ggu_vdod.core.version import STATUS_BUILD_LABEL
from ggu_vdod.ui.qt.application import create_qt_application
from ggu_vdod.ui.qt.main_window import QtMainWindow
from ggu_vdod.ui.qt.theme import THEME_PRESETS


@pytest.fixture
def qt_app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    return create_qt_application([])


def _make_window(qt_app, tmp_path):
    from ggu_vdod.config import manager

    cfg_dir = tmp_path / "GGU_VDOD"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_file = cfg_dir / "config.json"
    hist_file = cfg_dir / "history.json"
    isolated_mgr = manager.SettingsManager()
    with patch.dict(os.environ, {"LOCALAPPDATA": str(tmp_path)}), \
            patch("ggu_vdod.config.paths.get_config_dir", return_value=str(cfg_dir)), \
            patch("ggu_vdod.config.paths.CONFIG_DIR", str(cfg_dir)), \
            patch("ggu_vdod.config.paths.CONFIG_FILE", str(cfg_file)), \
            patch("ggu_vdod.config.store.CONFIG_DIR", str(cfg_dir)), \
            patch("ggu_vdod.config.store.CONFIG_FILE", str(cfg_file)), \
            patch("ggu_vdod.config.store.HISTORY_FILE", str(hist_file)), \
            patch("ggu_vdod.config.manager.settings_manager", isolated_mgr), \
            patch("ggu_vdod.ui.qt.main_window.settings_manager", isolated_mgr), \
            patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False), \
            patch.object(QtMainWindow, "_run_scheduled_update_check", lambda _self: None):
        win = QtMainWindow(settings={"last_update_check": 9999999999}, persist_settings=False)
        timer = getattr(win, "_scheduled_update_timer", None)
        if timer is not None:
            timer.stop()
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


def test_theme_combobox_text_only_for_all_11_entries(qt_app, tmp_path):
    win = _make_window(qt_app, tmp_path)
    try:
        win.resize(1280, 760)
        win.show()
        qt_app.processEvents()
        combo = win.title_bar.theme_combo
        assert combo.count() == 11
        expected = [*THEME_PRESETS.keys(), "Custom"]
        assert [combo.itemText(i) for i in range(combo.count())] == expected
        for idx in range(combo.count()):
            icon = combo.itemIcon(idx)
            assert icon.isNull(), f"Expected text-only theme combo entry at {idx} ({combo.itemText(idx)})"
        assert combo.width() >= combo.sizeHint().width()
        fm = combo.fontMetrics()
        for label in ("Natural Green", "Midnight Blue"):
            assert combo.width() >= fm.horizontalAdvance(label) + 32
    finally:
        _cleanup_window(win, qt_app)


def test_images_tab_zero_manual_buttons_and_debounced_autoscan(qt_app, tmp_path):
    win = _make_window(qt_app, tmp_path)
    try:
        iw = win.images_widget
        assert not hasattr(iw, "load_sample_btn")
        assert not hasattr(iw, "scan_btn")
        assert isinstance(iw._scan_debounce_timer, QTimer)
        assert iw._scan_debounce_timer.isSingleShot()
        assert iw._scan_debounce_timer.interval() == 450

        with patch.object(iw, "scan_media") as mock_scan:
            qt_app.processEvents()
            iw.url_input.setPlainText("https://example.com/gallery/1")
            assert iw._scan_debounce_timer.isActive()
            # Trigger timeout immediately to verify debounce -> scan_media wiring
            iw._on_scan_debounce_timeout()
            mock_scan.assert_called_once()

            # Clearing URLs cancels timer and resets tier pill to Idle
            iw.url_input.setPlainText("")
            assert not iw._scan_debounce_timer.isActive()
            assert iw._tier_badge_key == "idle"
    finally:
        _cleanup_window(win, qt_app)


def test_388px_right_inspector_incognito_and_status_footer(qt_app, tmp_path):
    win = _make_window(qt_app, tmp_path)
    try:
        win.resize(1280, 760)
        win.show()
        qt_app.processEvents()

        # 388px right inspector width across Downloader, Images, Sessions
        assert win.options_card.width() == 388
        assert win.images_widget.options_card.width() == 388
        assert win.account_widget.options_card.width() == 388

        # Icon-only Incognito top-bar toggle & hidden dev sidebar in production
        assert win.private_mode_btn.text() == ""
        assert win.private_mode_btn.width() == 32
        assert win.private_mode_btn.height() == 28
        assert not win.private_mode_btn.icon().isNull()
        assert "Incognito mode" in win.private_mode_btn.toolTip()
        assert win.nav_rail.inbox_btn.isVisible() is False
        assert win.title_bar.title_lbl.text() == "AMEBA Studio"

        # 32px status footer with #154 dev build v0.5.0 and >= 240px progress bar
        bar = win.transfer_status
        assert bar.height() == 32
        assert bar.version_label.text() == STATUS_BUILD_LABEL
        assert bar.progress.minimumWidth() >= 240
        assert bar.upload_rate_label.isHidden()
        assert bar.transferred_label.isHidden()
        assert bar.eta_label.isHidden()
        assert not bar._progress_group.isHidden()

        # CLI --incognito alias backward-compatible with --private
        from ggu_vdod.app import parse_cli_args
        ns_priv, _ = parse_cli_args(["--private"])
        ns_incog, _ = parse_cli_args(["--incognito"])
        assert ns_priv.private is True
        assert ns_incog.private is True
    finally:
        _cleanup_window(win, qt_app)
