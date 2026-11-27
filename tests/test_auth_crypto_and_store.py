"""Unit tests for DPAPI encryption, domain session store, and log sanitizer."""

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from ggu_vdod.auth import credman, store
from ggu_vdod.auth.crypto import decrypt_string, encrypt_string, protect_bytes, unprotect_bytes
from ggu_vdod.auth.sanitizer import sanitize_log_text
from ggu_vdod.auth.store import (
    clear_all_sessions, forget_domain_session, get_domain_session,
    list_active_sessions, save_domain_session,
)


class AuthCryptoAndStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp_dir.cleanup)

        self._fake_creds: dict[str, tuple[str, str]] = {}

        def _fake_write(domain: str, username: str, secret: str) -> bool:
            if not domain or not secret:
                return False
            self._fake_creds[credman.build_target_name(domain)] = (username, secret)
            return True

        def _fake_read(domain: str) -> tuple[str, str] | None:
            if not domain:
                return None
            return self._fake_creds.get(credman.build_target_name(domain))

        def _fake_delete(domain: str) -> bool:
            if not domain:
                return False
            return self._fake_creds.pop(credman.build_target_name(domain), None) is not None

        store_file = Path(self._tmp_dir.name) / "auth_sessions.json"
        patchers = [
            mock.patch.dict(os.environ, {"LOCALAPPDATA": self._tmp_dir.name}),
            mock.patch("ggu_vdod.config.paths.get_config_dir", return_value=self._tmp_dir.name),
            mock.patch.object(store, "get_auth_store_path", return_value=store_file),
            mock.patch.object(credman, "write_windows_credential", side_effect=_fake_write),
            mock.patch.object(credman, "read_windows_credential", side_effect=_fake_read),
            mock.patch.object(credman, "delete_windows_credential", side_effect=_fake_delete),
            mock.patch.object(store, "write_windows_credential", side_effect=_fake_write),
            mock.patch.object(store, "read_windows_credential", side_effect=_fake_read),
            mock.patch.object(store, "delete_windows_credential", side_effect=_fake_delete),
        ]
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)

        clear_all_sessions()

    def tearDown(self):
        clear_all_sessions()

    def test_dpapi_string_encryption_decryption(self):
        raw_text = "super_secret_password_123!@#"
        ciphertext = encrypt_string(raw_text)
        self.assertNotEqual(raw_text, ciphertext)
        decrypted = decrypt_string(ciphertext)
        self.assertEqual(raw_text, decrypted)

    def test_domain_session_store_save_get_and_forget(self):
        domain = "test-staging.local"
        label = "test_user@staging.local"
        secret = "secret_auth_token_999"

        save_domain_session(domain, label, secret, auth_mode="local_test", expires_in_days=7)
        self.assertTrue((Path(self._tmp_dir.name) / "auth_sessions.json").is_file())
        session = get_domain_session(domain)

        self.assertIsNotNone(session)
        self.assertEqual(session["domain"], domain)
        self.assertEqual(session["account_label"], label)
        self.assertEqual(session["secret"], secret)
        self.assertEqual(session["auth_mode"], "local_test")
        self.assertFalse(session["is_expired"])

        sessions_list = list_active_sessions()
        self.assertEqual(len(sessions_list), 1)
        self.assertEqual(sessions_list[0]["domain"], domain)
        # Secret should not be present in summary listing
        self.assertNotIn("secret", sessions_list[0])

        forget_success = forget_domain_session(domain)
        self.assertTrue(forget_success)
        self.assertIsNone(get_domain_session(domain))

    def test_log_sanitizer_masks_credentials(self):
        raw_log = "Error connecting with password=MySecretPassword123 and Authorization: Bearer eyJhbGciOiJIUzI1NiJ9"
        sanitized = sanitize_log_text(raw_log)
        self.assertNotIn("MySecretPassword123", sanitized)
        self.assertIn("***REDACTED***", sanitized)


if __name__ == "__main__":
    unittest.main()
