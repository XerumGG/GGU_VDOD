"""Unit tests for Mailpit integration, auth manager/store hardening, and Inbox/Account widgets."""

from email.message import EmailMessage
import os
from pathlib import Path
import smtplib
import sys
import tempfile
import time
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from PySide6.QtCore import QEvent
from PySide6.QtGui import QShowEvent
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from ggu_vdod.auth import credman, store
from ggu_vdod.auth.mailpit import (
    EmbeddedMailpitServer, MailpitClient, _EmbeddedMailpitHandler, is_staging_domain,
)
from ggu_vdod.auth.manager import AuthManager, extract_domain
from ggu_vdod.ui.qt.account_panel import AccountSessionWidget
from ggu_vdod.ui.qt.mailpit_inbox import MailpitMessageDetailThread, MailpitTestInboxWidget
from ggu_vdod.ui.qt.main_window import QtMainWindow

app = QApplication.instance() or QApplication(sys.argv)


def _close_qt_widget(widget):
    if widget is None:
        return
    qt_app = QApplication.instance()
    try:
        scheduled_timer = getattr(widget, "_scheduled_update_timer", None)
        if scheduled_timer is not None:
            scheduled_timer.stop()
        if qt_app is not None:
            qt_app.removeEventFilter(widget)
        if hasattr(widget, "shutdown"):
            widget.shutdown()
        widget.close()
        widget.deleteLater()
    except RuntimeError:
        pass
    if qt_app is not None:
        qt_app.sendPostedEvents(None, int(QEvent.Type.DeferredDelete))
        qt_app.processEvents()
        qt_app.processEvents()


class MailpitIntegrationTests(unittest.TestCase):
    def setUp(self):
        EmbeddedMailpitServer.stop()
        with _EmbeddedMailpitHandler._messages_lock:
            _EmbeddedMailpitHandler.captured_messages.clear()

    def tearDown(self):
        EmbeddedMailpitServer.stop()
        with _EmbeddedMailpitHandler._messages_lock:
            _EmbeddedMailpitHandler.captured_messages.clear()

    def test_staging_domain_allowlist_validation(self):
        self.assertTrue(is_staging_domain("localhost"))
        self.assertTrue(is_staging_domain("127.0.0.1"))
        self.assertTrue(is_staging_domain("app.staging.local"))
        self.assertTrue(is_staging_domain("api.test"))
        self.assertTrue(is_staging_domain("server.dev"))
        self.assertFalse(is_staging_domain("untrusted-public-site.com"))

    def test_mailpit_client_instantiation(self):
        client = MailpitClient("http://localhost:8025")
        self.assertEqual(client.base_url, "http://localhost:8025")

    def test_embedded_mailpit_http_send_smtp_ingest_and_encoded_ids(self):
        started = EmbeddedMailpitServer.start_if_needed(port=0, smtp_port=0)
        self.assertTrue(started)
        self.assertIsNotNone(EmbeddedMailpitServer.http_port)
        self.assertIsNotNone(EmbeddedMailpitServer.smtp_port)

        base_url = f"http://127.0.0.1:{EmbeddedMailpitServer.http_port}"
        client = MailpitClient(base_url)
        self.assertTrue(client.is_server_running())
        self.assertEqual(client.smtp_port, EmbeddedMailpitServer.smtp_port)

        # HTTP POST /api/v1/send with special-character message ID
        special_id = "msg/1+2?x=y"
        resp = client.send_message(
            from_addr="noreply@staging.local",
            to_addr="qa@staging.local",
            subject="HTTP Ingest Test",
            text="Verify at https://staging.local/verify?token=http_tok_1",
        )
        self.assertIsNotNone(resp)

        # Also test direct ID with URL-unsafe characters via /api/v1/send
        import json
        import urllib.request
        req = urllib.request.Request(
            f"{base_url}/api/v1/send",
            data=json.dumps({
                "ID": special_id,
                "From": "auth@staging.local",
                "To": "user@staging.local",
                "Subject": "Encoded ID Test",
                "Text": "Click https://staging.local/confirm?token=encoded_id_tok",
            }).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=3) as r:
            self.assertEqual(r.status, 200)

        fetched = client.get_message(special_id)
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched["ID"], special_id)
        self.assertEqual(fetched["From"]["Address"], "auth@staging.local")
        links = client.extract_links_from_message(fetched)
        self.assertEqual(links, ["https://staging.local/confirm?token=encoded_id_tok"])

        # Local SMTP ingest
        email_msg = EmailMessage()
        email_msg["From"] = "smtp@staging.local"
        email_msg["To"] = "tester@staging.local"
        email_msg["Subject"] = "SMTP Ingest Test"
        email_msg.set_content("Activate: https://app.test/activate?token=smtp_tok_99")
        with smtplib.SMTP("127.0.0.1", EmbeddedMailpitServer.smtp_port, timeout=3) as smtp:
            smtp.send_message(email_msg)

        messages = client.list_messages()
        subjects = [m["Subject"] for m in messages]
        self.assertIn("SMTP Ingest Test", subjects)
        self.assertIn("HTTP Ingest Test", subjects)
        self.assertIn("Encoded ID Test", subjects)

        self.assertTrue(client.delete_message(special_id))
        self.assertIsNone(client.get_message(special_id))
        self.assertTrue(client.delete_all_messages())
        self.assertEqual(client.list_messages(), [])

    def test_non_localhost_base_url_does_not_autostart_local_8025(self):
        client = MailpitClient("http://remote-mailpit.internal:8025")
        with mock.patch("urllib.request.urlopen", side_effect=OSError("unreachable")), \
                mock.patch.object(EmbeddedMailpitServer, "start_if_needed") as start_mock:
            running = client.is_server_running()
        self.assertFalse(running)
        start_mock.assert_not_called()

    def test_mailpit_test_inbox_widget_instantiation_and_behaviors(self):
        widget = MailpitTestInboxWidget()
        try:
            self.assertIsNotNone(widget.table)
            self.assertEqual(widget.table.columnCount(), 4)

            # showEvent triggers poll
            with mock.patch.object(widget, "trigger_poll") as poll_mock:
                widget.showEvent(QShowEvent())
                poll_mock.assert_called_once()

            # Preserve row selection across refresh
            msgs_v1 = [
                {"ID": "id-1", "From": {"Address": "a@staging.local"}, "To": [{"Address": "u@local"}], "Subject": "First", "Created": "2026-01-01T00:00:00Z"},
                {"ID": "id-2", "From": {"Address": "b@staging.local"}, "To": [{"Address": "u@local"}], "Subject": "Second", "Created": "2026-01-01T00:01:00Z"},
            ]
            widget._on_poll_completed(True, msgs_v1)
            with mock.patch.object(widget, "_start_detail_fetch"):
                widget.table.selectRow(1)
            self.assertEqual(widget._selected_message_id(), "id-2")

            msgs_v2 = [
                {"ID": "id-3", "From": {"Address": "c@staging.local"}, "To": [{"Address": "u@local"}], "Subject": "Newest", "Created": "2026-01-01T00:02:00Z"},
                *msgs_v1,
            ]
            widget._on_poll_completed(True, msgs_v2)
            self.assertEqual(widget._selected_message_id(), "id-2")

            # Flag non-staging verification links without redundant get_message call
            fake_client = mock.MagicMock()
            fake_client.get_message.return_value = {
                "ID": "id-2",
                "Subject": "Verify",
                "From": {"Address": "a@staging.local"},
                "Created": "2026-01-01T00:01:00Z",
                "Text": "Local: https://staging.local/verify?t=1 External: https://evil.example.com/verify?t=2",
                "HTML": "",
            }
            fake_client.extract_links_from_message.side_effect = MailpitClient.extract_links_from_message
            thread = MailpitMessageDetailThread(fake_client, "id-2")
            captured = []
            thread.detail_ready.connect(lambda mid, det, lnk: captured.append((mid, det, lnk)))
            thread.run()
            fake_client.get_message.assert_called_once_with("id-2")
            self.assertEqual(len(captured), 1)
            widget._current_message_id = "id-2"
            widget._on_message_detail(*captured[0])
            preview_text = widget.preview_box.toPlainText()
            self.assertIn("[STAGING]", preview_text)
            self.assertIn("NON-STAGING", preview_text)

            # Queue rapid clicks while detail thread is running
            fake_running = mock.MagicMock()
            fake_running.isRunning.return_value = True
            widget._active_detail_thread = fake_running
            widget._start_detail_fetch("id-3")
            self.assertEqual(widget._pending_detail_id, "id-3")
            with mock.patch.object(widget, "_start_detail_fetch") as start_detail_mock:
                widget._on_detail_thread_finished()
                start_detail_mock.assert_called_once_with("id-3")

            # _clear_mailbox runs delete off UI thread
            with mock.patch("ggu_vdod.ui.qt.mailpit_inbox.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes), \
                    mock.patch("ggu_vdod.ui.qt.mailpit_inbox.MailpitClearThread") as clear_cls:
                clear_inst = mock.MagicMock()
                clear_inst.isRunning.return_value = False
                clear_cls.return_value = clear_inst
                widget._clear_mailbox()
                clear_inst.start.assert_called_once()
        finally:
            _close_qt_widget(widget)

    def test_main_window_has_four_tabs(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_dir, \
                mock.patch.dict(os.environ, {"LOCALAPPDATA": tmp_dir}):
            window = QtMainWindow(
                settings={"last_update_check": int(time.time())},
                persist_settings=False,
            )
            try:
                self.assertTrue(hasattr(window, "test_inbox_widget"))
                self.assertTrue(hasattr(window, "converter_widget"))
                self.assertTrue(hasattr(window, "images_widget"))
                self.assertTrue(hasattr(window, "plugins_widget"))
                self.assertEqual(window.main_tab_widget.count(), 7)
            finally:
                _close_qt_widget(window)

    def test_mailpit_inbox_and_account_panel_teardown_disconnects_i18n_and_detaches_threads(self):
        import threading
        from ggu_vdod.services.i18n import i18n

        gate = threading.Event()
        inbox_calls = []
        acc_calls = []
        orig_inbox_retranslate = MailpitTestInboxWidget._retranslate_ui
        orig_acc_retranslate = AccountSessionWidget._retranslate_ui

        def _spy_inbox(widget_self):
            inbox_calls.append(widget_self)
            return orig_inbox_retranslate(widget_self)

        def _spy_acc(widget_self):
            acc_calls.append(widget_self)
            return orig_acc_retranslate(widget_self)

        prev_lang = i18n.get_active_language()
        inbox = None
        account = None
        try:
            with mock.patch.object(MailpitTestInboxWidget, "_retranslate_ui", _spy_inbox), \
                    mock.patch.object(AccountSessionWidget, "_retranslate_ui", _spy_acc):
                inbox = MailpitTestInboxWidget()
                account = AccountSessionWidget()

                inbox.client = mock.MagicMock()
                inbox.client.get_message.side_effect = lambda _mid: (gate.wait(0.25), {})[1]
                inbox.client.extract_links_from_message.return_value = []
                inbox._start_detail_fetch("id-orphan")
                # Simulate a replaced thread pointer leaving a running QThread child on the widget
                inbox._active_detail_thread = None

                _close_qt_widget(inbox)
                _close_qt_widget(account)
                self.assertFalse(inbox._i18n_connected)
                self.assertFalse(account._i18n_connected)

                i18n.set_language("fr" if prev_lang != "fr" else "es", save_pref=False)
                self.assertEqual(inbox_calls, [])
                self.assertEqual(acc_calls, [])

                # Direct call on a destroyed/shut-down widget stays a safe no-op via shiboken6.isValid guard
                orig_inbox_retranslate(inbox)
                orig_acc_retranslate(account)
        finally:
            gate.set()
            i18n.set_language(prev_lang, save_pref=False)
            _close_qt_widget(inbox)
            _close_qt_widget(account)


class AuthHardeningTests(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp_dir.cleanup)
        self._fake_creds: dict[str, tuple[str, str]] = {}

        def _fake_write(domain: str, username: str, secret: str) -> bool:
            if not domain or not secret:
                return False
            self._fake_creds[credman.build_target_name(domain)] = (username, secret)
            return True

        def _fake_read(domain: str):
            return self._fake_creds.get(credman.build_target_name(domain))

        def _fake_delete(domain: str) -> bool:
            return self._fake_creds.pop(credman.build_target_name(domain), None) is not None

        store_file = Path(self._tmp_dir.name) / "auth_sessions.json"
        for p in (
            mock.patch.dict(os.environ, {"LOCALAPPDATA": self._tmp_dir.name}),
            mock.patch("ggu_vdod.config.paths.get_config_dir", return_value=self._tmp_dir.name),
            mock.patch.object(store, "get_auth_store_path", return_value=store_file),
            mock.patch.object(store, "write_windows_credential", side_effect=_fake_write),
            mock.patch.object(store, "read_windows_credential", side_effect=_fake_read),
            mock.patch.object(store, "delete_windows_credential", side_effect=_fake_delete),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_extract_domain_userinfo_and_ipv6(self):
        self.assertEqual(extract_domain("user:pass@staging.local:8080/path"), "staging.local")
        self.assertEqual(extract_domain("user:pass@example.com"), "example.com")
        self.assertEqual(extract_domain("[::1]:8025"), "::1")
        self.assertEqual(extract_domain("http://[::1]:8025/api"), "::1")
        self.assertEqual(extract_domain("user:pass@[::1]:8025/x"), "::1")
        self.assertEqual(extract_domain("::1"), "::1")
        self.assertEqual(extract_domain("https://"), "")

    def test_parent_domain_fallback_in_resolve_domain_session(self):
        AuthManager.authenticate_domain("staging.local", "user@staging.local", "tok_parent")
        resolved = AuthManager.resolve_domain_session("https://media.app.staging.local/video")
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved["domain"], "staging.local")
        self.assertEqual(resolved["secret"], "tok_parent")
        self.assertIsNone(AuthManager.resolve_domain_session("127.0.0.1"))

    def test_purge_expired_sessions_saves_once(self):
        sessions = {
            "expired1.local": {"domain": "expired1.local", "account_label": "a", "encrypted_secret": "", "auth_mode": "credentials", "created_at": 100, "expires_at": 200},
            "expired2.local": {"domain": "expired2.local", "account_label": "b", "encrypted_secret": "", "auth_mode": "credentials", "created_at": 100, "expires_at": 200},
            "active.local": {"domain": "active.local", "account_label": "c", "encrypted_secret": "", "auth_mode": "credentials", "created_at": 100, "expires_at": 0},
        }
        store.save_auth_sessions(sessions)
        with mock.patch.object(store, "save_auth_sessions", wraps=store.save_auth_sessions) as save_spy:
            purged = AuthManager.purge_expired_sessions()
        self.assertEqual(purged, 2)
        self.assertEqual(save_spy.call_count, 1)
        remaining = [s["domain"] for s in store.list_active_sessions()]
        self.assertEqual(remaining, ["active.local"])

    def test_credwrite_failure_is_logged(self):
        if sys.platform != "win32":
            self.skipTest("CredWriteW logging applies on win32")
        with mock.patch.object(store, "write_windows_credential", return_value=False), \
                self.assertLogs(store.logger, level="WARNING") as cm:
            store.save_domain_session("cred-fail.local", "user", "secret123")
        self.assertTrue(any("CredWriteW failed" in msg for msg in cm.output))

    def test_account_panel_handles_invalid_input_and_show_event(self):
        widget = AccountSessionWidget()
        try:
            with mock.patch("ggu_vdod.ui.qt.account_panel.AddCredentialDialog") as dlg_cls, \
                    mock.patch("ggu_vdod.ui.qt.account_panel.QMessageBox.warning") as warn_mock:
                dlg_inst = dlg_cls.return_value
                dlg_inst.exec.return_value = QDialog.DialogCode.Accepted
                dlg_inst.get_data.return_value = ("https://", "user", "secret", "credentials")
                widget._add_session()
                warn_mock.assert_called_once()

            AuthManager.authenticate_domain("panel.staging.local", "tester", "tok")
            widget.showEvent(QShowEvent())
            self.assertEqual(widget.table.rowCount(), 1)
            self.assertEqual(widget.table.item(0, 0).text(), "panel.staging.local")
        finally:
            _close_qt_widget(widget)


if __name__ == "__main__":
    unittest.main()
