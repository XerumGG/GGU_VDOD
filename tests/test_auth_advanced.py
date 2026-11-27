"""Advanced test suite for Phase 1 Authentication Manager components."""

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
from ggu_vdod.auth.crypto import decrypt_string, derive_key, encrypt_string
from ggu_vdod.auth.manager import AuthManager, extract_domain
from ggu_vdod.auth.sanitizer import sanitize_headers, sanitize_log_text
from ggu_vdod.auth.store import clear_all_sessions


class AdvancedAuthTests(unittest.TestCase):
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

    def test_windows_credential_manager_api(self):
        domain = "test-windows-cred.local"
        user = "admin@test.local"
        secret = "SecretPass_999!"

        written = credman.write_windows_credential(domain, user, secret)
        self.assertTrue(written)
        read_res = credman.read_windows_credential(domain)
        self.assertIsNotNone(read_res)
        self.assertEqual(read_res[0], user)
        self.assertEqual(read_res[1], secret)
        deleted = credman.delete_windows_credential(domain)
        self.assertTrue(deleted)
        self.assertIsNone(credman.read_windows_credential(domain))

    def test_pbkdf2_key_derivation(self):
        passphrase = "master_password_key"
        salt = b"0123456789abcdef"
        key1 = derive_key(passphrase, salt)
        key2 = derive_key(passphrase, salt)
        self.assertEqual(len(key1), 32)
        self.assertEqual(key1, key2)

    def test_auth_manager_domain_extraction_and_lifecycle(self):
        url = "https://subdomain.staging.local:8080/path/to/media?v=123"
        self.assertEqual(extract_domain(url), "subdomain.staging.local")

        AuthManager.authenticate_domain(url, "user@staging.local", "secret_pass_123", auth_mode="local_test")
        self.assertTrue((Path(self._tmp_dir.name) / "auth_sessions.json").is_file())
        self.assertTrue(AuthManager.is_domain_authorized("subdomain.staging.local"))

        session = AuthManager.resolve_domain_session("https://subdomain.staging.local/video")
        self.assertIsNotNone(session)
        self.assertEqual(session["account_label"], "user@staging.local")
        self.assertEqual(session["secret"], "secret_pass_123")

        forgot = AuthManager.forget_session("subdomain.staging.local")
        self.assertTrue(forgot)
        self.assertFalse(AuthManager.is_domain_authorized("subdomain.staging.local"))

    def test_auth_manager_allowlist_validation(self):
        allowlist = ["localhost", "127.0.0.1", "*.local", "*.staging.dev"]
        self.assertTrue(AuthManager.validate_allowlist("http://localhost:8025/test", allowlist))
        self.assertTrue(AuthManager.validate_allowlist("https://api.staging.dev/auth", allowlist))
        self.assertTrue(AuthManager.validate_allowlist("http://app.test.local/media", allowlist))
        self.assertFalse(AuthManager.validate_allowlist("https://untrusted-public-site.com", allowlist))

    def test_advanced_header_and_log_sanitizer(self):
        headers = {
            "Authorization": "Bearer eyJhbGciOiJIUzI1NiJ9.test",
            "Cookie": "session_id=abcdef123456",
            "User-Agent": "GGU_VDOD/0.1.0",
        }
        clean = sanitize_headers(headers)
        self.assertEqual(clean["Authorization"], "***REDACTED***")
        self.assertEqual(clean["Cookie"], "***REDACTED***")
        self.assertEqual(clean["User-Agent"], "GGU_VDOD/0.1.0")

        log = "Connecting to https://api.site.com/get?access_token=secret_tok_123&api_key=key_999"
        sanitized_log = sanitize_log_text(log)
        self.assertNotIn("secret_tok_123", sanitized_log)
        self.assertNotIn("key_999", sanitized_log)


if __name__ == "__main__":
    unittest.main()
