"""Phase E2 regression tests: PopupWindowPolicy, full _retranslate_ui, dialog fixes, theme tokens, and perf."""

import inspect
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))


class E2UiPolishAndPerfTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ggu_vdod.ui.qt.application import create_qt_application

        cls.application = create_qt_application([])

    def setUp(self):
        from ggu_vdod.config import manager, store
        from ggu_vdod.services.i18n import i18n

        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self._cfg_dir = os.path.join(self._tmp.name, "GGU_VDOD")
        cfg_file = os.path.join(self._cfg_dir, "config.json")
        hist_file = os.path.join(self._cfg_dir, "history.json")
        self._patches = [
            patch.dict(os.environ, {"LOCALAPPDATA": self._tmp.name}),
            patch("ggu_vdod.config.paths.get_config_dir", return_value=self._cfg_dir),
            patch("ggu_vdod.config.paths.CONFIG_DIR", self._cfg_dir),
            patch("ggu_vdod.config.paths.CONFIG_FILE", cfg_file),
            patch("ggu_vdod.config.store.CONFIG_DIR", self._cfg_dir),
            patch("ggu_vdod.config.store.CONFIG_FILE", cfg_file),
            patch("ggu_vdod.config.store.HISTORY_FILE", hist_file),
            patch("ggu_vdod.config.manager.load_config", store.load_config),
            patch("ggu_vdod.config.manager.save_config", store.save_config),
        ]
        for p in self._patches:
            p.start()

        isolated_mgr = manager.SettingsManager()
        for p in (
            patch("ggu_vdod.config.manager.settings_manager", isolated_mgr),
            patch("ggu_vdod.ui.qt.main_window.settings_manager", isolated_mgr),
        ):
            p.start()
            self._patches.append(p)

        self._prev_lang = i18n.get_active_language()
        i18n.set_language("en", save_pref=False)

    def tearDown(self):
        from PySide6.QtCore import QEvent
        from ggu_vdod.services.i18n import i18n
        from ggu_vdod.ui.qt.theme import THEME_PRESETS, apply_theme

        apply_theme(self.application, THEME_PRESETS["Dark"])
        i18n.set_language(self._prev_lang, save_pref=False)
        self.application.sendPostedEvents(None, int(QEvent.Type.DeferredDelete))
        self.application.processEvents()
        self.application.processEvents()
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _make_window(self, extra_settings=None):
        from ggu_vdod.ui.qt.main_window import QtMainWindow

        settings = {"last_update_check": int(time.time())}
        if extra_settings:
            settings.update(extra_settings)
        return QtMainWindow(settings=settings, persist_settings=False)

    def _close_widget(self, widget):
        from PySide6.QtCore import QEvent

        if widget is None:
            return
        try:
            self.application.removeEventFilter(widget)
        except Exception:
            pass
        try:
            widget.close()
            widget.deleteLater()
        except RuntimeError:
            pass
        self.application.sendPostedEvents(None, int(QEvent.Type.DeferredDelete))
        self.application.processEvents()
        self.application.processEvents()

    # 1. PopupWindowPolicy & run_qt_application docstring
    def test_popup_policy_skips_compact_dialogs_and_preserves_full_dialogs(self):
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QColorDialog, QFileDialog, QMessageBox
        from ggu_vdod.services.errors import ErrorDetails
        from ggu_vdod.ui.qt.account_panel import AddCredentialDialog
        from ggu_vdod.ui.qt.application import run_qt_application
        from ggu_vdod.ui.qt.dialogs import ErrorAlertDialog, KeyBindingsDialog

        self.assertNotIn("Not the production entry point", inspect.getdoc(run_qt_application) or "")

        details = ErrorDetails(
            code="ERR_TEST",
            title="Compact Error",
            simple_message="Something failed.",
            recommendation="Try again.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            raw_log="raw",
            action_type="retry",
        )
        compact_dialogs = [
            QMessageBox(QMessageBox.Icon.Information, "Info", "Hello"),
            QColorDialog(),
            QFileDialog(),
            ErrorAlertDialog(details),
            AddCredentialDialog(),
        ]
        for dlg in compact_dialogs:
            try:
                grip_before = dlg.isSizeGripEnabled()
                dlg.show()
                self.application.processEvents()
                flags = dlg.windowFlags()
                self.assertFalse(flags & Qt.WindowType.WindowMinimizeButtonHint, type(dlg).__name__)
                self.assertFalse(flags & Qt.WindowType.WindowMaximizeButtonHint, type(dlg).__name__)
                self.assertEqual(dlg.isSizeGripEnabled(), grip_before, type(dlg).__name__)
            finally:
                self._close_widget(dlg)

        full_dlg = KeyBindingsDialog()
        try:
            full_dlg.show()
            self.application.processEvents()
            flags = full_dlg.windowFlags()
            self.assertTrue(flags & Qt.WindowType.WindowMinimizeButtonHint)
            self.assertTrue(flags & Qt.WindowType.WindowMaximizeButtonHint)
            self.assertTrue(full_dlg.isSizeGripEnabled())
        finally:
            self._close_widget(full_dlg)

    # 2. _retranslate_ui startup consistency & full coverage
    def test_main_window_retranslates_on_en_startup_and_language_switch(self):
        from ggu_vdod.services.i18n import i18n

        window = self._make_window()
        try:
            # Startup even on "en" uses en.json strings via _retranslate_ui()
            self.assertEqual(window.windowTitle(), "GGU_VDOD")
            self.assertEqual(window.download_button.text(), "Start Download Queue")
            self.assertEqual(window.cancel_button.text(), "Cancel")
            self.assertEqual(window.preview_title_lbl.text(), "Video preview")
            self.assertIn(window.uninstall_act, window.help_menu.actions())
            self.assertEqual(window.uninstall_act.text(), "Uninstall AMEBA Studio...")
            self.assertEqual(window.update_btn.text(), "")
            self.assertEqual(window.update_btn.toolTip(), "Check for Updates")
            self.assertEqual(window.update_btn.accessibleName(), "Check for Updates")
            self.assertEqual(window.advanced_toggle.text(), "Advanced")
            self.assertEqual(window.advanced_toggle.toolTip(), "Advanced download & conversion options")
            self.assertEqual(window.dock_tab_queue.text(), "Download Queue (0)")
            self.assertEqual(window.queue_retry_btn.text(), "Retry Failed")
            self.assertEqual(window.queue_clear_btn.text(), "Clear Queue")
            self.assertEqual(window.queue_recovery_btn.text(), "Recovery Report")

            # Simulated translation dictionary to verify every retranslated widget/action updates
            fake_translations = {
                "app": {"title": "TITULO_ES", "subtitle": "SUB_ES"},
                "menu": {
                    "import_file": "IMP_FILE_ES",
                    "import_clip": "IMP_CLIP_ES",
                    "export_failed": "EXP_FAIL_ES",
                    "zoom_in": "ACERCAR_ES",
                    "uninstall_app": "DESINSTALAR_ES",
                },
                "home": {
                    "update_btn": "BUSCAR_ACT_ES",
                    "preview_title": "VISTA_PREVIA_ES",
                    "advanced_btn": "AVANZADO_ES",
                    "advanced_options": "OPCIONES_AV_ES",
                    "queue_title": "COLA_ES",
                    "queue_retry_btn": "REINTENTAR_ES",
                    "queue_clear_btn": "LIMPIAR_ES",
                    "queue_recovery_btn": "REPORTE_ES",
                    "queue_col_title": "TITULO_URL_ES",
                    "queue_col_status": "ESTADO_ES",
                    "queue_col_progress": "PROGRESO_ES",
                    "queue_col_speed": "VELOCIDAD_ES",
                    "queue_col_eta": "ETA_ES",
                },
                "preview": {"item_counter": "ELEMENTO {current} / {total}"},
                "settings": {"audio_alerts": "ALERTAS_AUDIO_ES"},
            }
            with patch.object(i18n, "_translations", fake_translations):
                window._retranslate_ui()
                self.assertEqual(window.import_file_act.text(), "IMP_FILE_ES")
                self.assertEqual(window.import_clip_act.text(), "IMP_CLIP_ES")
                self.assertEqual(window.export_failed_act.text(), "EXP_FAIL_ES")
                self.assertEqual(window.zoom_in_eq_act.text(), "ACERCAR_ES (=)")
                self.assertEqual(window.uninstall_act.text(), "DESINSTALAR_ES")
                self.assertEqual(window.update_btn.text(), "")
                self.assertEqual(window.update_btn.toolTip(), "BUSCAR_ACT_ES")
                self.assertEqual(window.update_btn.accessibleName(), "BUSCAR_ACT_ES")
                self.assertEqual(window.preview_title_lbl.text(), "VISTA_PREVIA_ES")
                self.assertEqual(window.batch_counter_lbl.text(), "ELEMENTO 0 / 0")
                self.assertEqual(window.advanced_toggle.text(), "AVANZADO_ES")
                self.assertEqual(window.advanced_toggle.toolTip(), "OPCIONES_AV_ES")
                window.advanced_toggle.setChecked(True)
                window._retranslate_ui()
                self.assertEqual(window.advanced_toggle.text(), "AVANZADO_ES")
                self.assertEqual(window.dock_tab_queue.text(), "COLA_ES (0)")
                self.assertEqual(window.queue_retry_btn.text(), "REINTENTAR_ES")
                self.assertEqual(window.queue_clear_btn.text(), "LIMPIAR_ES")
                self.assertEqual(window.queue_recovery_btn.text(), "REPORTE_ES")
                self.assertEqual(window.audio_alerts_act.text(), "ALERTAS_AUDIO_ES")
                headers = [window.queue_table.horizontalHeaderItem(i).text() for i in range(6)]
                self.assertEqual(
                    headers,
                    ["#", "TITULO_URL_ES", "ESTADO_ES", "PROGRESO_ES", "VELOCIDAD_ES", "ETA_ES"],
                )
        finally:
            self._close_widget(window)

    # 3. Theme tokens & zero px font sizes
    def test_theme_tokens_drive_main_window_and_no_px_font_sizes_remain(self):
        from PySide6.QtCore import QByteArray, QBuffer, QIODevice
        from ggu_vdod.ui.qt.theme import THEME_PRESETS

        for name in (
            "theme.py",
            "main_window.py",
            "dialogs.py",
            "frameless.py",
            "controls.py",
            "widgets.py",
            "account_panel.py",
            "mailpit_inbox.py",
            "update_banner.py",
        ):
            src = (SOURCE_ROOT / "ggu_vdod" / "ui" / "qt" / name).read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"font-size\s*:\s*\d+px", src), f"{name} still has px font-size")

        def _icon_png(icon):
            ba = QByteArray()
            buf = QBuffer(ba)
            buf.open(QIODevice.OpenModeFlag.WriteOnly)
            icon.pixmap(16, 16).save(buf, "PNG")
            buf.close()
            return bytes(ba)

        window = self._make_window({"theme_name": "Dark", "theme_colors": THEME_PRESETS["Dark"]})
        try:
            dark_uninstall_bytes = _icon_png(window.uninstall_act.icon())
            window._config["theme_name"] = "White"
            window._config["theme_colors"] = THEME_PRESETS["White"]
            window._apply_ui_theme()

            # Light-theme title bar, uninstall action icon, & queue colors adapt instead of using hardcoded dark hexes
            self.assertIn(THEME_PRESETS["White"]["text"], window.title_bar.title_lbl.styleSheet().lower())
            self.assertNotEqual(_icon_png(window.uninstall_act.icon()), dark_uninstall_bytes)
            window._queue_reset([("A", "https://example.com/a")])
            window._on_queue_item_finished("https://example.com/a", False, "video")
            self.assertEqual(window.queue_table.item(0, 2).foreground().color().name().lower(), "#b71c1c")
        finally:
            self._close_widget(window)

    # 4. Batched history writes, off-UI-thread update/uninstall/restart, and logging
    def test_batched_history_writes_and_background_lifecycle_helpers(self):
        from ggu_vdod.config import store
        from ggu_vdod.ui.qt import main_window as mw_mod
        from ggu_vdod.ui.qt.widgets import detach_running_worker

        window = self._make_window()
        try:
            urls = [f"https://example.com/v/{i}" for i in range(5)]
            window.url_text.setPlainText("\n".join(urls))

            fake_worker = MagicMock()
            fake_worker.isRunning.return_value = False
            with patch("ggu_vdod.ui.qt.main_window.save_history", wraps=store.save_history) as save_spy, \
                    patch("ggu_vdod.ui.qt.main_window.QtDownloadWorker", return_value=fake_worker):
                window._start_download()
                self.assertEqual(save_spy.call_count, 1)

            history = store.load_history()
            self.assertEqual(len(history), 5)

            window._download_worker = MagicMock()
            window._download_worker.settings = {"format": "video"}
            pairs = [(f"Title {i}", f"https://example.com/pl/{i}") for i in range(4)]
            with patch("ggu_vdod.ui.qt.main_window.save_history", wraps=store.save_history) as save_spy:
                window._on_queue_items_planned(pairs)
                self.assertEqual(save_spy.call_count, 1)

            # _launch_update fast-fails invalid PE synchronously, and dispatches background verify worker for valid PE + sha256
            pe_file = Path(self._tmp.name) / "valid_pe.exe"
            pe_bytes = bytearray(b"MZ" + b"\x00" * 0x3A + b"\x80\x00\x00\x00" + b"\x00" * 0x40 + b"PE\x00\x00")
            pe_bytes.extend(b"\x00" * 1024)
            pe_file.write_bytes(bytes(pe_bytes))

            window._pending_update_sha256 = "a" * 64
            with patch("ggu_vdod.services.updates.verify_installer_detailed", return_value=(True, "")), \
                    patch("ggu_vdod.ui.qt.main_window.InstallerVerifyWorker") as verify_cls:
                verify_inst = MagicMock()
                verify_inst.isRunning.return_value = False
                verify_cls.return_value = verify_inst
                window._launch_update(str(pe_file))
                verify_cls.assert_called_once()
                verify_inst.start.assert_called_once()

            # detach_running_worker logs instead of silent pass if setParent fails
            bad_worker = MagicMock()
            bad_worker.isRunning.return_value = True
            bad_worker.setParent.side_effect = RuntimeError("cannot reparent")
            with self.assertLogs("ggu_vdod.ui.qt.widgets", level="DEBUG") as cm:
                detach_running_worker(bad_worker, grace_ms=0)
            self.assertTrue(any("Could not clear parent" in m for m in cm.output))
            # Clear reference so teardown stays tidy
            from ggu_vdod.ui.qt.widgets import _detached_workers
            if bad_worker in _detached_workers:
                _detached_workers.remove(bad_worker)

            self.assertIsNotNone(mw_mod.UninstallWipeWorker)
            self.assertIsNotNone(mw_mod.RestartCleanupWorker)
        finally:
            window._download_worker = None
            self._close_widget(window)

    # 5. KeyBindingsDialog collision & unrecognized binding preservation
    def test_key_bindings_dialog_preserves_unknown_binding_and_blocks_menu_collisions(self):
        from PySide6.QtWidgets import QMessageBox
        from ggu_vdod.ui.qt.dialogs import KeyBindingsDialog

        window = self._make_window()
        try:
            dlg = KeyBindingsDialog(
                {"zoom_in": "Ctrl+Shift+K", "zoom_out": "Ctrl+H", "zoom_reset": "None"},
                parent=window,
            )
            try:
                self.assertEqual(dlg.combos["zoom_in"].currentText(), "Ctrl+Shift+K")
                self.assertEqual(dlg.combos["zoom_out"].currentText(), "Ctrl+H")
                with patch.object(QMessageBox, "warning") as warn:
                    dlg._accept_bindings()
                    warn.assert_called_once()
                    self.assertIn("Link history", warn.call_args[0][2])
                    self.assertEqual(dlg.result(), 0)

                dlg.combos["zoom_out"].setCurrentText("Ctrl + -")
                with patch.object(QMessageBox, "warning") as warn:
                    dlg._accept_bindings()
                    warn.assert_not_called()
                    self.assertEqual(dlg.result(), 1)
            finally:
                self._close_widget(dlg)
        finally:
            self._close_widget(window)

    # 6. LinkHistoryDialog confirmation, multi-row, Failed vs Cancelled, duplicate skip
    def test_link_history_dialog_behaviors(self):
        from PySide6.QtWidgets import QApplication, QMessageBox, QPlainTextEdit, QWidget
        from ggu_vdod.config import store
        from ggu_vdod.ui.qt.dialogs import LinkHistoryDialog

        sample_history = [
            {"title": "Fail1", "url": "https://example.com/fail1", "status": "Failed", "format": "mp4", "timestamp": "2026-01-01"},
            {"title": "Cancel1", "url": "https://example.com/cancel1", "status": "Cancelled", "format": "mp4", "timestamp": "2026-01-02"},
            {"title": "Done1", "url": "https://example.com/done1", "status": "Completed", "format": "mp4", "timestamp": "2026-01-03"},
        ]
        store.save_history(sample_history)

        class DummyParent(QWidget):
            def __init__(self):
                super().__init__()
                self.url_text = QPlainTextEdit(self)

        parent = DummyParent()
        dlg = LinkHistoryDialog(parent)
        try:
            # Confirmation required before clearing history
            with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No):
                dlg._clear_history()
            self.assertEqual(dlg.table.rowCount(), 3)

            # Multi-row selection copy
            dlg.table.selectAll()
            self.assertEqual(len(dlg._selected_urls()), 3)
            with patch.object(QMessageBox, "information"):
                dlg._copy_selected()
            self.assertEqual(len(QApplication.clipboard().text().splitlines()), 3)

            # Retry All Failed excludes Cancelled, and skips URLs already in url_text
            parent.url_text.setPlainText("https://example.com/already")
            dlg._retry_to_queue(only_failed=True)
            lines = parent.url_text.toPlainText().splitlines()
            self.assertEqual(lines, ["https://example.com/already", "https://example.com/fail1"])

            # Retry All Failed again skips fail1 since it is now already present
            with patch.object(QMessageBox, "information") as info_mock:
                dlg._retry_to_queue(only_failed=True)
                info_mock.assert_called_once()

            # Retry Cancelled only queues Cancelled
            dlg._retry_to_queue(only_failed=False, only_cancelled=True)
            lines = parent.url_text.toPlainText().splitlines()
            self.assertIn("https://example.com/cancel1", lines)

            # Confirmation Yes clears history
            with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
                dlg._clear_history()
            self.assertEqual(dlg.table.rowCount(), 0)
        finally:
            self._close_widget(dlg)
            self._close_widget(parent)

    # 7. LibraryDialog guards & warnings
    def test_library_dialog_guards_missing_selection_and_missing_files(self):
        from PySide6.QtWidgets import QMessageBox
        from ggu_vdod.ui.qt.dialogs import LibraryDialog

        with patch.object(LibraryDialog, "_scan_files"):
            dlg = LibraryDialog(output_dir=self._tmp.name)
        try:
            with patch.object(dlg.tabs, "currentIndex", return_value=-1):
                self.assertIsNone(dlg._get_active_table())
                with patch.object(QMessageBox, "information") as info_mock:
                    dlg._open_selected_file()
                    info_mock.assert_called_once()

            dlg._populate_table(dlg.video_table, [("gone.mp4", "1.0 KB", "MP4", str(Path(self._tmp.name) / "gone.mp4"))])
            dlg.video_table.selectRow(0)
            with patch.object(QMessageBox, "warning") as warn_mock:
                dlg._open_selected_file()
                warn_mock.assert_called_once()

            with patch("ggu_vdod.ui.qt.dialogs.QDesktopServices.openUrl", return_value=True), \
                    patch.object(QMessageBox, "warning") as warn_mock:
                dlg._show_in_folder()
                warn_mock.assert_not_called()

            with patch("ggu_vdod.ui.qt.dialogs.QDesktopServices.openUrl", return_value=False), \
                    patch.object(QMessageBox, "warning") as warn_mock:
                dlg._show_in_folder()
                warn_mock.assert_called_once()
        finally:
            self._close_widget(dlg)

    # 8. DeepMediaInspectorDialog refresh, bitrate, subtitles/chapters, empty JSON warning
    def test_deep_media_inspector_refresh_bitrate_subtitles_chapters_and_empty_warn(self):
        from PySide6.QtWidgets import QMessageBox
        from ggu_vdod.ui.qt.dialogs import DeepMediaInspectorDialog

        with patch.object(DeepMediaInspectorDialog, "_start_probe"):
            dlg = DeepMediaInspectorDialog("sample.mkv")
        try:
            self.assertTrue(hasattr(dlg, "refresh_btn"))
            with patch.object(QMessageBox, "warning") as warn_mock:
                dlg._copy_json()
                dlg._save_json()
                self.assertEqual(warn_mock.call_count, 2)

            dlg._on_probe_completed({
                "success": True,
                "is_healthy": True,
                "filename": "sample.mkv",
                "format_name": "Matroska",
                "duration_formatted": "00:05:00",
                "size": 10485760,
                "overall_bitrate": "2500000",
                "video_streams": [{"index": 0, "codec_name": "H264", "bit_rate": "2300000"}],
                "audio_streams": [{"index": 1, "codec_name": "AAC", "bit_rate": "192000", "language": "eng"}],
                "subtitle_streams": [{"index": 2, "codec_name": "SRT", "language": "eng"}],
                "chapters_count": 4,
                "raw_json": {"format": {"filename": "sample.mkv"}},
            })
            summary = dlg.summary_text.toPlainText()
            self.assertIn("2.50 Mbps", summary)
            self.assertIn("1 track(s)", summary)
            self.assertIn("Chapters:", summary)
            self.assertIn("4", summary)
            self.assertEqual(dlg.video_table.item(0, 6).text(), "2.30 Mbps")
            self.assertEqual(dlg.audio_table.item(0, 5).text(), "192 kbps")
            self.assertEqual(dlg.subtitle_table.rowCount(), 1)
            self.assertEqual(dlg.subtitle_table.item(0, 1).text(), "SRT")
        finally:
            self._close_widget(dlg)

    # 9. mailpit_inbox & account_panel _retranslate_ui coverage
    def test_mailpit_and_account_panel_retranslate_ui(self):
        from ggu_vdod.services.i18n import i18n
        from ggu_vdod.ui.qt.account_panel import AccountSessionWidget, AddCredentialDialog
        from ggu_vdod.ui.qt.mailpit_inbox import MailpitTestInboxWidget

        inbox = MailpitTestInboxWidget()
        try:
            inbox._on_poll_completed(False, [])
            with patch.object(i18n, "_translations", {
                "mailpit": {"status_offline": "MAILPIT_DESCONECTADO ({endpoint})"}
            }):
                inbox._retranslate_ui()
                self.assertIn("MAILPIT_DESCONECTADO", inbox.status_label.text())
        finally:
            self._close_widget(inbox)

        with patch("ggu_vdod.auth.store.list_active_sessions", return_value=[
            {"domain": "a.local", "account_label": "", "auth_mode": "credentials", "expires_at": 0, "is_expired": False},
            {"domain": "b.local", "account_label": "bob", "auth_mode": "credentials", "expires_at": 0, "is_expired": True},
        ]):
            acc = AccountSessionWidget()
            acc.refresh_sessions(force=True)
        try:
            with patch.object(i18n, "_translations", {
                "auth": {
                    "anonymous": "ANONIMO",
                    "never": "NUNCA",
                    "status_active": "ACTIVO",
                    "status_expired": "EXPIRADO",
                }
            }):
                acc._retranslate_ui()
                self.assertEqual(acc.table.item(0, 1).text(), "ANONIMO")
                self.assertEqual(acc.table.item(0, 3).text(), "NUNCA")
                self.assertEqual(acc.table.item(0, 4).text(), "ACTIVO")
                self.assertEqual(acc.table.item(1, 4).text(), "EXPIRADO")
        finally:
            self._close_widget(acc)

        add_dlg = AddCredentialDialog()
        try:
            with patch.object(i18n, "_translations", {
                "auth": {
                    "add_dialog_title": "TITULO_CRED",
                    "field_domain": "DOMINIO:",
                    "save_session_btn": "GUARDAR",
                },
                "dialogs": {"cancel": "CANCELAR"},
            }):
                add_dlg._retranslate_ui()
                self.assertEqual(add_dlg.windowTitle(), "TITULO_CRED")
                self.assertEqual(add_dlg.domain_lbl.text(), "DOMINIO:")
                self.assertEqual(add_dlg.save_btn.text(), "GUARDAR")
                self.assertEqual(add_dlg.cancel_btn.text(), "CANCELAR")
        finally:
            self._close_widget(add_dlg)

    def test_transfer_status_bar_teardown_disconnects_i18n_safely(self):
        from PySide6.QtCore import QEvent
        from ggu_vdod.services.i18n import i18n
        from ggu_vdod.ui.qt.widgets import TransferStatusBar

        bar = TransferStatusBar()
        self.assertTrue(bar._i18n_connected)
        bar.close()
        bar.deleteLater()
        self.application.sendPostedEvents(None, int(QEvent.Type.DeferredDelete))
        self.application.processEvents()
        self.assertFalse(bar._i18n_connected)

        prev_lang = i18n.get_active_language()
        try:
            i18n.set_language("fr", save_pref=False)
        finally:
            i18n.set_language(prev_lang, save_pref=False)


if __name__ == "__main__":
    unittest.main()
