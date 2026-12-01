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

from ggu_vdod.services.errors import ErrorDetails
from ggu_vdod.ui.qt.application import create_qt_application
from ggu_vdod.ui.qt.icons import themed_icon
from ggu_vdod.ui.qt.theme import THEME_PRESETS, apply_theme, theme_palette_tokens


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
        assert not banner.release_link_btn.icon().isNull()
        assert banner.release_link_btn.iconSize() == QSize(14, 14)
        dark_link_color = banner._resolve_theme_tokens()["link"]
        dark_release_img = banner.release_link_btn.icon().pixmap(QSize(14, 14)).toImage()
        expected_dark_release = themed_icon(
            "external_link", theme=THEME_PRESETS["Dark"], color=dark_link_color, size=14
        ).pixmap(QSize(14, 14)).toImage()
        assert dark_release_img == expected_dark_release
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
        white_release_img = banner.release_link_btn.icon().pixmap(QSize(14, 14)).toImage()
        assert not white_release_img.isNull()
        assert white_release_img != dark_release_img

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
        FontPreferencesDialog,
        HelpCenterDialog,
        KeyBindingsDialog,
        LibraryDialog,
        LinkHistoryDialog,
        SupportedPlatformsDialog,
        ThemePreferencesDialog,
        UpdateCheckDialog,
    )

    soft_rose = THEME_PRESETS["Soft Rose"]
    soft_rose_tokens = theme_palette_tokens(soft_rose)
    apply_theme(qt_app, soft_rose)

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
        assert (
            err_dlg.copy_btn.icon().pixmap(QSize(16, 16)).toImage()
            == themed_icon("copy", theme=soft_rose, color=soft_rose_tokens["text"], size=16).pixmap(QSize(16, 16)).toImage()
        )
        assert err_dlg.action_btn is not None and not err_dlg.action_btn.icon().isNull()
        assert not err_dlg.close_btn.icon().isNull()
    finally:
        _cleanup_widget(qt_app, err_dlg)

    batch_dlg = BatchRecoveryDialog([("https://example.com/a", "HTTP Error 429: Too Many Requests")])
    try:
        assert not batch_dlg.alert_icon_lbl.pixmap().isNull()
        assert not batch_dlg.copy_btn.icon().isNull()
        assert (
            batch_dlg.copy_btn.icon().pixmap(QSize(16, 16)).toImage()
            == themed_icon("copy", theme=soft_rose, color=soft_rose_tokens["text"], size=16).pixmap(QSize(16, 16)).toImage()
        )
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
        assert (
            hist_dlg.clear_btn.icon().pixmap(QSize(16, 16)).toImage()
            == themed_icon("trash", theme=soft_rose, color=soft_rose_tokens["warning"], size=16).pixmap(QSize(16, 16)).toImage()
        )
        assert (
            hist_dlg.copy_btn.icon().pixmap(QSize(16, 16)).toImage()
            == themed_icon("copy", theme=soft_rose, color=soft_rose_tokens["text"], size=16).pixmap(QSize(16, 16)).toImage()
        )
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
        assert (
            insp_dlg.copy_json_btn.icon().pixmap(QSize(16, 16)).toImage()
            == themed_icon("copy", theme=soft_rose, color=soft_rose_tokens["text"], size=16).pixmap(QSize(16, 16)).toImage()
        )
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
        assert (
            plat_dlg.header_icon_lbl.pixmap().toImage()
            == themed_icon("globe", theme=soft_rose, color=soft_rose_tokens["info"], size=18).pixmap(18, 18).toImage()
        )
        assert not plat_dlg.close_btn.icon().isNull()
    finally:
        _cleanup_widget(qt_app, plat_dlg)

    help_dlg = HelpCenterDialog()
    try:
        assert not help_dlg.windowIcon().isNull()
        assert not help_dlg.header_icon_lbl.pixmap().isNull()
        assert (
            help_dlg.header_icon_lbl.pixmap().toImage()
            == themed_icon("help", theme=soft_rose, color=soft_rose_tokens["info"], size=22).pixmap(22, 22).toImage()
        )
        assert not help_dlg.close_btn.icon().isNull()
    finally:
        _cleanup_widget(qt_app, help_dlg)

    kb_dlg = KeyBindingsDialog()
    try:
        assert not kb_dlg.windowIcon().isNull()
        assert not kb_dlg.header_icon_lbl.pixmap().isNull()
        kb_rose_img = kb_dlg.header_icon_lbl.pixmap().toImage()
        assert kb_rose_img == themed_icon("keyboard", theme=soft_rose, color=soft_rose_tokens["info"], size=20).pixmap(20, 20).toImage()
        assert not kb_dlg.reset_btn.icon().isNull()
        assert not kb_dlg.save_btn.icon().isNull()
        assert not kb_dlg.cancel_btn.icon().isNull()

        apply_theme(qt_app, THEME_PRESETS["White"])
        qt_app.processEvents()
        kb_white_img = kb_dlg.header_icon_lbl.pixmap().toImage()
        assert not kb_white_img.isNull()
        assert kb_white_img != kb_rose_img
    finally:
        _cleanup_widget(qt_app, kb_dlg)

    apply_theme(qt_app, soft_rose)
    font_dlg = FontPreferencesDialog()
    try:
        assert not font_dlg.windowIcon().isNull()
        assert not font_dlg.header_icon_lbl.pixmap().isNull()
        font_rose_img = font_dlg.header_icon_lbl.pixmap().toImage()
        assert font_rose_img == themed_icon("font", theme=soft_rose, color=soft_rose_tokens["info"], size=20).pixmap(20, 20).toImage()
        assert not font_dlg.save_btn.icon().isNull()
        assert not font_dlg.cancel_btn.icon().isNull()

        apply_theme(qt_app, THEME_PRESETS["White"])
        qt_app.processEvents()
        font_white_img = font_dlg.header_icon_lbl.pixmap().toImage()
        assert not font_white_img.isNull()
        assert font_white_img != font_rose_img
    finally:
        _cleanup_widget(qt_app, font_dlg)


def test_account_panel_themed_icons_and_theme_refresh(qt_app):
    from ggu_vdod.ui.qt.account_panel import AccountSessionWidget, AddCredentialDialog

    dark = THEME_PRESETS["Dark"]
    dark_tokens = theme_palette_tokens(dark)
    apply_theme(qt_app, dark)
    with patch("ggu_vdod.auth.store.list_active_sessions", return_value=[]):
        widget = AccountSessionWidget()
    add_dlg = AddCredentialDialog()
    try:
        assert not widget.header_icon_lbl.pixmap().isNull()
        for btn in (widget.add_btn, widget.forget_btn, widget.purge_btn, widget.clear_btn):
            assert not btn.icon().isNull()
        assert not add_dlg.save_btn.icon().isNull()
        assert not add_dlg.cancel_btn.icon().isNull()

        assert (
            widget.forget_btn.icon().pixmap(QSize(16, 16)).toImage()
            == themed_icon("trash", theme=dark, color=dark_tokens["text"], size=16).pixmap(QSize(16, 16)).toImage()
        )
        assert (
            widget.clear_btn.icon().pixmap(QSize(16, 16)).toImage()
            == themed_icon("trash", theme=dark, color=dark["warning"], size=16).pixmap(QSize(16, 16)).toImage()
        )

        dark_add_img = widget.add_btn.icon().pixmap(QSize(16, 16)).toImage()
        dark_forget_img = widget.forget_btn.icon().pixmap(QSize(16, 16)).toImage()
        dark_clear_img = widget.clear_btn.icon().pixmap(QSize(16, 16)).toImage()
        apply_theme(qt_app, THEME_PRESETS["White"])
        qt_app.processEvents()
        white_add_img = widget.add_btn.icon().pixmap(QSize(16, 16)).toImage()
        white_forget_img = widget.forget_btn.icon().pixmap(QSize(16, 16)).toImage()
        white_clear_img = widget.clear_btn.icon().pixmap(QSize(16, 16)).toImage()
        assert not white_add_img.isNull()
        assert white_add_img != dark_add_img
        assert white_forget_img != dark_forget_img
        assert white_clear_img != dark_clear_img
    finally:
        _cleanup_widget(qt_app, add_dlg)
        _cleanup_widget(qt_app, widget)


def test_mailpit_inbox_themed_icons_and_theme_refresh(qt_app):
    from ggu_vdod.ui.qt.mailpit_inbox import MailpitTestInboxWidget

    dark = THEME_PRESETS["Dark"]
    dark_tokens = theme_palette_tokens(dark)
    apply_theme(qt_app, dark)
    with patch.object(MailpitTestInboxWidget, "trigger_poll"):
        widget = MailpitTestInboxWidget()
    try:
        assert not widget.header_icon_lbl.pixmap().isNull()
        for btn in (widget.open_link_btn, widget.refresh_btn, widget.open_webui_btn, widget.clear_btn):
            assert not btn.icon().isNull()

        expected_ext = themed_icon("external_link", theme=dark, color=dark_tokens["text"], size=16).pixmap(QSize(16, 16)).toImage()
        assert widget.open_link_btn.icon().pixmap(QSize(16, 16)).toImage() == expected_ext
        assert widget.open_webui_btn.icon().pixmap(QSize(16, 16)).toImage() == expected_ext
        assert (
            widget.clear_btn.icon().pixmap(QSize(16, 16)).toImage()
            == themed_icon("trash", theme=dark, color=dark["warning"], size=16).pixmap(QSize(16, 16)).toImage()
        )

        dark_refresh_img = widget.refresh_btn.icon().pixmap(QSize(16, 16)).toImage()
        dark_open_link_img = widget.open_link_btn.icon().pixmap(QSize(16, 16)).toImage()
        apply_theme(qt_app, THEME_PRESETS["White"])
        qt_app.processEvents()
        white_refresh_img = widget.refresh_btn.icon().pixmap(QSize(16, 16)).toImage()
        white_open_link_img = widget.open_link_btn.icon().pixmap(QSize(16, 16)).toImage()
        assert not white_refresh_img.isNull()
        assert white_refresh_img != dark_refresh_img
        assert white_open_link_img != dark_open_link_img
    finally:
        _cleanup_widget(qt_app, widget)


def test_style_change_events_do_not_cascade_theme_reapply(qt_app):
    from ggu_vdod.ui.qt.account_panel import AccountSessionWidget, AddCredentialDialog
    from ggu_vdod.ui.qt.dialogs import _is_theme_change_event
    from ggu_vdod.ui.qt.mailpit_inbox import MailpitTestInboxWidget
    from ggu_vdod.ui.qt.update_banner import UpdateBanner

    assert not _is_theme_change_event(QEvent(QEvent.Type.StyleChange))
    assert _is_theme_change_event(QEvent(QEvent.Type.PaletteChange))
    assert _is_theme_change_event(QEvent(QEvent.Type.ApplicationPaletteChange))

    with patch("ggu_vdod.auth.store.list_active_sessions", return_value=[]):
        acct = AccountSessionWidget()
    add_dlg = AddCredentialDialog()
    with patch.object(MailpitTestInboxWidget, "trigger_poll"):
        mailpit = MailpitTestInboxWidget()
    banner = UpdateBanner()
    try:
        for obj in (acct, add_dlg, mailpit, banner):
            with patch.object(obj, "_apply_theme_styles") as mock_apply:
                obj.changeEvent(QEvent(QEvent.Type.StyleChange))
                assert mock_apply.call_count == 0
                obj.changeEvent(QEvent(QEvent.Type.PaletteChange))
                assert mock_apply.call_count == 1
    finally:
        _cleanup_widget(qt_app, banner)
        _cleanup_widget(qt_app, mailpit)
        _cleanup_widget(qt_app, add_dlg)
        _cleanup_widget(qt_app, acct)


def test_async_dialogs_detach_running_workers_on_reject_done_and_refresh(qt_app, tmp_path):
    from unittest.mock import MagicMock
    from PySide6.QtWidgets import QDialog
    from ggu_vdod.ui.qt.dialogs import (
        DeepMediaInspectorDialog,
        LibraryDialog,
        SupportedPlatformsDialog,
        UpdateCheckDialog,
    )

    def _make_mock_worker(*signal_names):
        w = MagicMock()
        w.isRunning.return_value = True
        for name in signal_names:
            setattr(w, name, MagicMock())
        return w

    # 1. SupportedPlatformsDialog: reject() detaches worker, refresh detaches prior running worker
    with patch.object(SupportedPlatformsDialog, "_start_loading"):
        plat_dlg = SupportedPlatformsDialog()
    try:
        running_w = _make_mock_worker("loaded", "failed")
        plat_dlg.worker = running_w
        with patch("ggu_vdod.ui.qt.dialogs.detach_running_worker") as detach_mock:
            plat_dlg.reject()
            detach_mock.assert_called_once_with(running_w)

        plat_dlg.worker = running_w
        with patch("ggu_vdod.ui.qt.dialogs.detach_running_worker") as detach_mock, \
                patch("ggu_vdod.ui.qt.dialogs.SupportedPlatformsWorker") as worker_cls:
            worker_cls.return_value = _make_mock_worker("loaded", "failed")
            plat_dlg._start_loading()
            detach_mock.assert_called_once_with(running_w, grace_ms=0)
    finally:
        plat_dlg.worker = None
        _cleanup_widget(qt_app, plat_dlg)

    # 2. UpdateCheckDialog: done(Rejected) detaches both workers, refresh detaches prior running worker
    with patch.object(UpdateCheckDialog, "_check_versions"):
        upd_dlg = UpdateCheckDialog()
    try:
        running_w = _make_mock_worker("results_ready", "failed")
        running_upd = _make_mock_worker("package_completed", "all_completed")
        upd_dlg.worker = running_w
        upd_dlg._update_worker = running_upd
        with patch("ggu_vdod.ui.qt.dialogs.detach_running_worker") as detach_mock:
            upd_dlg.done(QDialog.DialogCode.Rejected)
            assert [c.args[0] for c in detach_mock.call_args_list] == [running_w, running_upd]

        upd_dlg.worker = running_w
        with patch("ggu_vdod.ui.qt.dialogs.detach_running_worker") as detach_mock, \
                patch("ggu_vdod.ui.qt.dialogs.UpdateCheckWorker") as worker_cls:
            worker_cls.return_value = _make_mock_worker("results_ready", "failed")
            upd_dlg._check_versions()
            detach_mock.assert_called_once_with(running_w, grace_ms=0)
    finally:
        upd_dlg.worker = None
        upd_dlg._update_worker = None
        _cleanup_widget(qt_app, upd_dlg)

    # 3. DeepMediaInspectorDialog: reject() detaches worker, refresh detaches prior running worker
    with patch.object(DeepMediaInspectorDialog, "_start_probe"):
        insp_dlg = DeepMediaInspectorDialog("sample.mp4")
    try:
        running_w = _make_mock_worker("probe_completed", "failed", "finished")
        insp_dlg.worker = running_w
        with patch("ggu_vdod.ui.qt.dialogs.detach_running_worker") as detach_mock:
            insp_dlg.reject()
            detach_mock.assert_called_once_with(running_w)

        insp_dlg.worker = running_w
        with patch("ggu_vdod.ui.qt.dialogs.detach_running_worker") as detach_mock, \
                patch("ggu_vdod.ui.qt.dialogs.MediaProbeWorker") as worker_cls:
            worker_cls.return_value = _make_mock_worker("probe_completed", "failed", "finished")
            insp_dlg._start_probe()
            detach_mock.assert_called_once_with(running_w, grace_ms=0)
    finally:
        insp_dlg.worker = None
        _cleanup_widget(qt_app, insp_dlg)

    # 4. LibraryDialog: reject() detaches scan worker, refresh detaches prior running worker
    with patch.object(LibraryDialog, "_scan_files"):
        lib_dlg = LibraryDialog(output_dir=str(tmp_path))
    try:
        running_w = _make_mock_worker("scanned", "failed", "finished")
        lib_dlg._scan_worker = running_w
        with patch("ggu_vdod.ui.qt.dialogs.detach_running_worker") as detach_mock:
            lib_dlg.reject()
            detach_mock.assert_called_once_with(running_w)

        lib_dlg._scan_worker = running_w
        with patch("ggu_vdod.ui.qt.dialogs.detach_running_worker") as detach_mock, \
                patch("ggu_vdod.ui.qt.dialogs.LibraryScanWorker") as worker_cls:
            worker_cls.return_value = _make_mock_worker("scanned", "failed", "finished")
            lib_dlg._scan_files()
            detach_mock.assert_called_once_with(running_w, grace_ms=0)
    finally:
        lib_dlg._scan_worker = None
        _cleanup_widget(qt_app, lib_dlg)
