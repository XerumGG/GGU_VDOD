"""Encrypted local session vault (Windows DPAPI / keyring / 0o600) with Private Mode gate.

Never imports PySide6 and never uses ``ctypes.windll`` (uses isolated ``ctypes.WinDLL``).
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

from ..config.paths import get_config_dir
from .models import AuthSession, QuotaBucket, UserProfile

logger = logging.getLogger(__name__)

_VAULT_FILENAME = "auth_session.dpapi"
_KEYRING_SERVICE = "AMEBA_Studio_Auth"
_KEYRING_USERNAME = "active_session"
_DPAPI_DESCRIPTION = "AMEBA_Studio_Session_Vault"


class TokenStoreError(Exception):
    """Raised when the encrypted token vault cannot protect or read session data."""


def _is_private_mode() -> bool:
    try:
        from ..core.cache_policy import get_cache_policy

        return bool(get_cache_policy().is_private())
    except Exception:
        return False


def _dpapi_protect(raw_bytes: bytes) -> bytes:
    """Encrypt *raw_bytes* using Windows DPAPI via isolated ``ctypes.WinDLL``."""
    if not raw_bytes:
        return b""
    from ctypes import wintypes

    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
        ]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL

    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL

    buf = (ctypes.c_ubyte * len(raw_bytes)).from_buffer_copy(raw_bytes)
    in_blob = _DATA_BLOB(len(raw_bytes), buf)
    out_blob = _DATA_BLOB()

    if not crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        _DPAPI_DESCRIPTION,
        None,
        None,
        None,
        0,
        ctypes.byref(out_blob),
    ):
        err = ctypes.get_last_error()
        raise TokenStoreError(f"DPAPI CryptProtectData failed (error={err})")

    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(cipher_bytes: bytes) -> bytes:
    """Decrypt *cipher_bytes* using Windows DPAPI via isolated ``ctypes.WinDLL``."""
    if not cipher_bytes:
        return b""
    from ctypes import wintypes

    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
        ]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL

    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL

    buf = (ctypes.c_ubyte * len(cipher_bytes)).from_buffer_copy(cipher_bytes)
    in_blob = _DATA_BLOB(len(cipher_bytes), buf)
    out_blob = _DATA_BLOB()

    if not crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        0,
        ctypes.byref(out_blob),
    ):
        err = ctypes.get_last_error()
        raise TokenStoreError(f"DPAPI CryptUnprotectData failed (error={err})")

    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def _atomic_write_bytes(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.tmp_",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "nt":
            try:
                os.chmod(tmp_path, mode)
            except OSError:
                pass
        os.replace(tmp_path, path)
        if os.name != "nt":
            try:
                os.chmod(path, mode)
            except OSError:
                pass
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def _secure_delete_file(path: Path) -> None:
    if not path.is_file():
        return
    try:
        size = path.stat().st_size
        if size > 0:
            with open(path, "r+b") as handle:
                handle.write(b"\x00" * size)
                handle.flush()
                os.fsync(handle.fileno())
    except OSError:
        pass
    try:
        path.unlink()
    except OSError as exc:
        logger.warning("Failed to delete auth vault %s: %s", path, exc)


def _try_import_keyring() -> Any | None:
    try:
        import keyring  # type: ignore[import-not-found]

        return keyring
    except Exception:
        return None


class TokenStore:
    """Encrypted local session vault supporting Windows DPAPI, keyring/0o600, and Private Mode RAM-only isolation."""

    def __init__(self, vault_path: str | Path | None = None) -> None:
        self._lock = threading.RLock()
        self._vault_path_override: Path | None = Path(vault_path) if vault_path is not None else None
        self._private_ram_payload: dict[str, Any] | None = None

    def get_vault_path(self) -> Path:
        if self._vault_path_override is not None:
            return self._vault_path_override
        return Path(get_config_dir()) / _VAULT_FILENAME

    def clear_private_session_state(self) -> None:
        """Wipe any in-memory session/profile stored during Private Mode without touching disk."""
        with self._lock:
            self._private_ram_payload = None

    def has_private_session(self) -> bool:
        with self._lock:
            return self._private_ram_payload is not None

    def save(
        self,
        session: AuthSession,
        profile: UserProfile | None = None,
        quotas: dict[str, QuotaBucket] | None = None,
    ) -> None:
        """Persist *session* and cached *profile* (strictly RAM-only when Private Mode is active)."""
        payload: dict[str, Any] = {
            "version": 1,
            "session": session.to_dict(),
            "profile": profile.to_dict() if profile is not None else None,
            "quotas": {k: v.to_dict() for k, v in (quotas or {}).items()},
        }
        with self._lock:
            if _is_private_mode():
                self._private_ram_payload = payload
                return

            self._private_ram_payload = None
            raw_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
            vault_path = self.get_vault_path()

            if sys.platform == "win32":
                protected = _dpapi_protect(raw_bytes)
                _atomic_write_bytes(vault_path, protected)
                return

            kr = _try_import_keyring()
            if kr is not None and self._vault_path_override is None:
                try:
                    kr.set_password(_KEYRING_SERVICE, _KEYRING_USERNAME, raw_bytes.decode("utf-8"))
                    return
                except Exception as exc:
                    logger.debug("Keyring save failed; falling back to 0o600 file: %s", exc)

            _atomic_write_bytes(vault_path, raw_bytes, mode=0o600)

    def load(self) -> tuple[AuthSession, UserProfile | None, dict[str, QuotaBucket]] | None:
        """Load the stored session + cached profile/quotas, returning None if absent or unreadable."""
        with self._lock:
            if _is_private_mode():
                if self._private_ram_payload is None:
                    return None
                return self._parse_payload(self._private_ram_payload)

            vault_path = self.get_vault_path()
            raw_bytes: bytes | None = None

            if sys.platform == "win32":
                if not vault_path.is_file():
                    return None
                try:
                    cipher = vault_path.read_bytes()
                    if not cipher:
                        return None
                    raw_bytes = _dpapi_unprotect(cipher)
                except Exception as exc:
                    logger.warning("Failed to decrypt auth vault %s: %s", vault_path, exc)
                    return None
            else:
                kr = _try_import_keyring()
                if kr is not None and self._vault_path_override is None:
                    try:
                        stored = kr.get_password(_KEYRING_SERVICE, _KEYRING_USERNAME)
                        if stored:
                            raw_bytes = stored.encode("utf-8")
                    except Exception as exc:
                        logger.debug("Keyring read failed: %s", exc)

                if raw_bytes is None:
                    if not vault_path.is_file():
                        return None
                    try:
                        raw_bytes = vault_path.read_bytes()
                    except OSError as exc:
                        logger.warning("Failed to read auth vault %s: %s", vault_path, exc)
                        return None

            try:
                payload = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                logger.warning("Corrupt auth vault JSON: %s", exc)
                return None
            if not isinstance(payload, dict) or not isinstance(payload.get("session"), dict):
                return None
            return self._parse_payload(payload)

    @staticmethod
    def _parse_payload(
        payload: dict[str, Any],
    ) -> tuple[AuthSession, UserProfile | None, dict[str, QuotaBucket]] | None:
        raw_session = payload.get("session")
        if not isinstance(raw_session, dict):
            return None
        session = AuthSession.from_dict(raw_session)
        if not session.access_token or not session.user_id:
            return None

        raw_profile = payload.get("profile")
        profile = UserProfile.from_dict(raw_profile) if isinstance(raw_profile, dict) else None

        quotas: dict[str, QuotaBucket] = {}
        raw_quotas = payload.get("quotas")
        if isinstance(raw_quotas, dict):
            for k, v in raw_quotas.items():
                if isinstance(v, dict):
                    quotas[str(k)] = QuotaBucket.from_dict(v, default_bucket=str(k))
        return session, profile, quotas

    def delete(self) -> None:
        """Securely delete any persisted vault file and clear RAM state."""
        with self._lock:
            self._private_ram_payload = None
            vault_path = self.get_vault_path()
            _secure_delete_file(vault_path)
            if sys.platform != "win32" and self._vault_path_override is None:
                kr = _try_import_keyring()
                if kr is not None:
                    try:
                        kr.delete_password(_KEYRING_SERVICE, _KEYRING_USERNAME)
                    except Exception:
                        pass


__all__ = ["TokenStore", "TokenStoreError"]
