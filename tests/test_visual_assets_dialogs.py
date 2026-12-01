"""Tests for themed SVG integration across Qt dialogs, UpdateBanner, AccountPanel, and MailpitInbox."""

from __future__ import annotations

import os
from pathlib import Path
import sys
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

import pytest
from PySide6.QtCore import QEvent, QSize
from PySide6.QtWidgets import QApplication

from ggu_vdod.services.errors import ErrorDetails
from ggu_vdod.ui.qt.application import create_qt_application
from ggu_vdod.ui.qt.theme import THEME_PRESETS, apply_theme


@pytest.fixture(scope="module")
def qt_app():
    app = create_qt_application([])
    apply_theme(app, THEME_PRESETS["Dark"])
    return app


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, qt_app):
    cfg_dir = str(tmp_path / "GGU_VDOD")
    cfg_file = os.path.join(cfg_dir, "config.json")
    hist_file = os.path.join(cfg_dir, "history.json")
    patches = [
        patch.dict(os.environ, {"LOCALAPPDATA": str(tmp_path)}),
        patch("ggu_vdod.config.paths.get_config_dir", return_value=cfg_dir),
        patch("ggu_vdod.config.paths.CONFIG_DIR", cfg_dir),
        patch("ggu_vdod.config.paths.CONFIG_FILE", cfg_file),
        patch("ggu_vdod.config.store.CONFIG_DIR", cfg_dir),
        patch("ggu_vdod.config.store.CONFIG_FILE", cfg_file),
        patch("ggu_vdod.config.store.HISTORY_FILE", hist_file),
    ]
    for p in patches:
        p.start()
    try:
        yield tmp_path
    finally:
        apply_theme(qt_app, THEME_PRESETS["Dark"])
        qt_app.sendPostedEvents(None, int(QEvent.Type.DeferredDelete))
        qt_app.processEvents()
        for p in reversed(patches):
            p.stop()


def _cleanup_widget(qt_app, widget):
    if widget is None:
        return
    if hasattr(widget, "shutdown"):
        widget.shutdown()
    widget.close()
    widget.deleteLater()
    qt_app.sendPostedEvents(None, int(QEvent.Type.DeferredDelete))
    qt_app.processEvents()


@pytest.mark.parametrize("preset_name", ["Dark", "White", "Soft Rose"])
def test_about_dialog_renders_logo_across_themes(qt_app, preset_name):
    from ggu_vdod.ui.qt.dialogs import AboutDialog

    apply_theme(qt_app, THEME_PRESETS[preset_name])
    qt_app.processEvents()
    dlg = AboutDialog()
    try:
        pm = dlg.logo_label.pixmap()
        assert not pm.isNull()
        assert pm.deviceIndependentSize().toSize() == QSize(64, 64)
        assert not dlg.windowIcon().isNull()
        assert not dlg.close_btn.icon().isNull()
        assert dlg.hdr_frame.objectName() == "panel"
    finally:
        _cleanup_widget(qt_app, dlg)


def test_about_dialog_refreshes_logo_on_theme_change(qt_app):
    from ggu_vdod.ui.qt.dialogs import AboutDialog

    apply_theme(qt_app, THEME_PRESETS["Dark"])
    dlg = AboutDialog()
    try:
        dark_img = dlg.logo_label.pixmap().toImage()
        assert not dark_img.isNull()

        apply_theme(qt_app, THEME_PRESETS["White"])
        qt_app.processEvents()
        white_img = dlg.logo_label.pixmap().toImage()
        assert not white_img.isNull()
        assert white_img != dark_img
    finally:
        _cleanup_widget(qt_app, dlg)


def test_update_banner_icons_update_across_states_and_themes(qt_app):
    from ggu_vdod.ui.qt.update_banner import UpdateBanner

    apply_theme(qt_app, THEME_PRESETS["Dark"])
    banner = UpdateBanner()
    try:
        banner.show_available({"tag_name": "v2.1.0"})
        avail_pm = banner.icon_label.pixmap()
        assert not avail_pm.isNull()
        assert avail_pm.deviceIndependentSize().toSize() == QSize(20, 20)
        assert not banner.primary_btn.icon().isNull()
        assert not banner.secondary_btn.icon().isNull()
        avail_img = avail_pm.toImage()

        banner.show_downloading()
        dl_pm = banner.icon_label.pixmap()
        assert not dl_pm.isNull()
        assert not banner.primary_btn.icon().isNull()

        banner.show_ready("C:/temp/installer.exe")
        ready_pm = banner.icon_label.pixmap()
        assert not ready_pm.isNull()
        ready_img = ready_pm.toImage()
        assert ready_img != avail_img

        banner.show_error("Verification failed", raw_details="Checksum mismatch")
        err_pm = banner.icon_label.pixmap()
        assert not err_pm.isNull()
        assert not banner.details_btn.icon().isNull()
        err_img = err_pm.toImage()
        assert err_img != ready_img
        assert err_img != avail_img

        # Switching to White updates icon tint cleanly
        apply_theme(qt_app, THEME_PRESETS["White"])
        qt_app.processEvents()
        err_white_img = banner.icon_label.pixmap().toImage()
        assert not err_white_img.isNull()
        assert err_white_img != err_img

        # Switching to Soft Rose keeps icon crisp and non-null
        apply_theme(qt_app, THEME_PRESETS["Soft Rose"])
        qt_app.processEvents()
        assert not banner.icon_label.pixmap().isNull()
    finally:
        _cleanup_widget(qt_app, banner)


def test_dialogs_expose_non_null_themed_icons_and_clean_up(qt_app, tmp_path):
    from ggu_vdod.ui.qt.dialogs import (
        BatchRecoveryDialog,
        DeepMediaInspectorDialog,
        ErrorAlertDialog,
        HelpCenterDialog,
        LibraryDialog,
        LinkHistoryDialog,
        SupportedPlatformsDialog,
        ThemePreferencesDialog,
        UpdateCheckDialog,
    )

    apply_theme(qt_app, THEME_PRESETS["Soft Rose"])

    details = ErrorDetails(
        code="ERR_TEST",
        title="Network Error",
        simple_message="Connection failed.",
        recommendation="Retry download.",
        severity="WARNING",
        sound_type="MB_ICONEXCLAMATION",
        raw_log="HTTP 503",
        action_type="retry",
    )
    with patch("ggu_vdod.ui.qt.dialogs._should_play_audio_alerts", return_value=False):
        err_dlg = ErrorAlertDialog(details)
    try:
        assert not err_dlg.alert_icon_lbl.pixmap().isNull()
        assert not err_dlg.details_toggle_btn.icon().isNull()
        assert not err_dlg.copy_btn.icon().isNull()
        assert err_dlg.action_btn is not None and not err_dlg.action_btn.icon().isNull()
        assert not err_dlg.close_btn.icon().isNull()
    finally:
        _cleanup_widget(qt_app, err_dlg)

    batch_dlg = BatchRecoveryDialog([("https://example.com/a", "HTTP Error 429: Too Many Requests")])
    try:
        assert not batch_dlg.alert_icon_lbl.pixmap().isNull()
        assert not batch_dlg.copy_btn.icon().isNull()
        assert not batch_dlg.export_btn.icon().isNull()
        assert not batch_dlg.retry_btn.icon().isNull()
        assert not batch_dlg.close_btn.icon().isNull()
    finally:
        _cleanup_widget(qt_app, batch_dlg)

    with patch("ggu_vdod.config.store.load_history", return_value=[]):
        hist_dlg = LinkHistoryDialog()
    try:
        assert not hist_dlg.header_icon_lbl.pixmap().isNull()
        assert not hist_dlg.clear_btn.icon().isNull()
        assert not hist_dlg.open_folder_btn.icon().isNull()
        assert not hist_dlg.retry_sel_btn.icon().isNull()
        assert not hist_dlg.close_btn.icon().isNull()
    finally:
        _cleanup_widget(qt_app, hist_dlg)

    with patch.object(LibraryDialog, "_scan_files"):
        lib_dlg = LibraryDialog(output_dir=str(tmp_path))
    try:
        assert not lib_dlg.header_icon_lbl.pixmap().isNull()
        assert not lib_dlg.refresh_btn.icon().isNull()
        assert not lib_dlg.play_btn.icon().isNull()
        assert not lib_dlg.folder_btn.icon().isNull()
        assert not lib_dlg.probe_btn.icon().isNull()
        assert not lib_dlg.close_btn.icon().isNull()
    finally:
        _cleanup_widget(qt_app, lib_dlg)

    with patch.object(DeepMediaInspectorDialog, "_start_probe"):
        insp_dlg = DeepMediaInspectorDialog("sample.mp4")
    try:
        assert not insp_dlg.header_icon_lbl.pixmap().isNull()
        assert not insp_dlg.refresh_btn.icon().isNull()
        assert not insp_dlg.copy_json_btn.icon().isNull()
        assert not insp_dlg.save_json_btn.icon().isNull()
        assert not insp_dlg.close_btn.icon().isNull()
    finally:
        _cleanup_widget(qt_app, insp_dlg)

    with patch.object(UpdateCheckDialog, "_check_versions"):
        upd_dlg = UpdateCheckDialog()
    try:
        assert not upd_dlg.header_icon_lbl.pixmap().isNull()
        assert not upd_dlg.update_btn.icon().isNull()
        assert not upd_dlg.refresh_btn.icon().isNull()
        assert not upd_dlg.close_btn.icon().isNull()
    finally:
        _cleanup_widget(qt_app, upd_dlg)

    theme_dlg = ThemePreferencesDialog(THEME_PRESETS["White"])
    try:
        assert not theme_dlg.header_icon_lbl.pixmap().isNull()
        assert not theme_dlg.reset_btn.icon().isNull()
        assert not theme_dlg.cancel_btn.icon().isNull()
        assert not theme_dlg.apply_btn.icon().isNull()
    finally:
        _cleanup_widget(qt_app, theme_dlg)

    with patch.object(SupportedPlatformsDialog, "_start_loading"):
        plat_dlg = SupportedPlatformsDialog()
    try:
        assert not plat_dlg.header_icon_lbl.pixmap().isNull()
        assert not plat_dlg.close_btn.icon().isNull()
    finally:
        _cleanup_widget(qt_app, plat_dlg)

    help_dlg = HelpCenterDialog()
    try:
        assert not help_dlg.windowIcon().isNull()
        assert not help_dlg.header_icon_lbl.pixmap().isNull()
        assert not help_dlg.close_btn.icon().isNull()
    finally:
        _cleanup_widget(qt_app, help_dlg)


def test_account_panel_themed_icons_and_theme_refresh(qt_app):
    from ggu_vdod.ui.qt.account_panel import AccountSessionWidget, AddCredentialDialog

    apply_theme(qt_app, THEME_PRESETS["Dark"])
    with patch("ggu_vdod.auth.store.list_active_sessions", return_value=[]):
        widget = AccountSessionWidget()
    add_dlg = AddCredentialDialog()
    try:
        assert not widget.header_icon_lbl.pixmap().isNull()
        for btn in (widget.add_btn, widget.forget_btn, widget.purge_btn, widget.clear_btn):
            assert not btn.icon().isNull()
        assert not add_dlg.save_btn.icon().isNull()
        assert not add_dlg.cancel_btn.icon().isNull()

        dark_add_img = widget.add_btn.icon().pixmap(QSize(16, 16)).toImage()
        apply_theme(qt_app, THEME_PRESETS["White"])
        qt_app.processEvents()
        white_add_img = widget.add_btn.icon().pixmap(QSize(16, 16)).toImage()
        assert not white_add_img.isNull()
        assert white_add_img != dark_add_img
    finally:
        _cleanup_widget(qt_app, add_dlg)
        _cleanup_widget(qt_app, widget)


def test_mailpit_inbox_themed_icons_and_theme_refresh(qt_app):
    from ggu_vdod.ui.qt.mailpit_inbox import MailpitTestInboxWidget

    apply_theme(qt_app, THEME_PRESETS["Dark"])
    with patch.object(MailpitTestInboxWidget, "trigger_poll"):
        widget = MailpitTestInboxWidget()
    try:
        assert not widget.header_icon_lbl.pixmap().isNull()
        for btn in (widget.open_link_btn, widget.refresh_btn, widget.open_webui_btn, widget.clear_btn):
            assert not btn.icon().isNull()

        dark_refresh_img = widget.refresh_btn.icon().pixmap(QSize(16, 16)).toImage()
        apply_theme(qt_app, THEME_PRESETS["White"])
        qt_app.processEvents()
        white_refresh_img = widget.refresh_btn.icon().pixmap(QSize(16, 16)).toImage()
        assert not white_refresh_img.isNull()
        assert white_refresh_img != dark_refresh_img
    finally:
        _cleanup_widget(qt_app, widget)
