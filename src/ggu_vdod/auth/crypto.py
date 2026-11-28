"""DPAPI & PBKDF2 HMAC-SHA256 salted encryption for GGU_VDOD."""

import base64
import binascii
import ctypes
import hashlib
import hmac
import logging
import os
import secrets
import sys

logger = logging.getLogger(__name__)

if sys.platform == "win32":
    import ctypes.wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", ctypes.wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_byte)),
        ]

    _crypt32 = ctypes.windll.crypt32
    _kernel32 = ctypes.windll.kernel32

    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(DATA_BLOB),
        ctypes.wintypes.LPCWSTR,
        ctypes.POINTER(DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.wintypes.DWORD,
        ctypes.POINTER(DATA_BLOB),
    ]
    _crypt32.CryptProtectData.restype = ctypes.wintypes.BOOL

    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(DATA_BLOB),
        ctypes.POINTER(ctypes.wintypes.LPWSTR),
        ctypes.POINTER(DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.wintypes.DWORD,
        ctypes.POINTER(DATA_BLOB),
    ]
    _crypt32.CryptUnprotectData.restype = ctypes.wintypes.BOOL

    _kernel32.LocalFree.argtypes = [ctypes.wintypes.HLOCAL]
    _kernel32.LocalFree.restype = ctypes.wintypes.HLOCAL


class DPAPIError(Exception):
    """Raised when Windows DPAPI protection fails and secrets must not be written."""


def protect_bytes(raw_data: bytes, description: str = "GGU_VDOD_DPAPI") -> bytes:
    """Encrypt raw bytes using Windows DPAPI (CryptProtectData)."""
    if not raw_data:
        return b""
    if sys.platform == "win32":
        try:
            buffer = (ctypes.c_byte * len(raw_data))(*raw_data)
            in_blob = DATA_BLOB(len(raw_data), buffer)
            out_blob = DATA_BLOB()
            if ctypes.windll.crypt32.CryptProtectData(
                ctypes.byref(in_blob),
                description,
                None,
                None,
                None,
                0,
                ctypes.byref(out_blob),
            ):
                protected = bytes(ctypes.string_at(out_blob.pbData, out_blob.cbData))
                ctypes.windll.kernel32.LocalFree(out_blob.pbData)
                return protected
            last_err = ctypes.GetLastError()
            logger.error("Windows DPAPI CryptProtectData returned False (last_error=%s).", last_err)
        except Exception as exc:
            logger.error("Windows DPAPI CryptProtectData failed: %s", exc)
            raise DPAPIError("Windows DPAPI encryption failed; refusing to store secrets with a weak fallback.") from exc
        raise DPAPIError("Windows DPAPI encryption failed; refusing to store secrets with a weak fallback.")
    # Obfuscation-only fallback for non-Windows development platforms.
    salt = secrets.token_bytes(16)
    key = hashlib.pbkdf2_hmac("sha256", b"GGU_VDOD_LOCAL_SECRET", salt, 100000)
    cipher = bytes([b ^ key[i % len(key)] for i, b in enumerate(raw_data)])
    return salt + cipher


def unprotect_bytes(protected_data: bytes) -> bytes:
    """Decrypt bytes using Windows DPAPI (CryptUnprotectData)."""
    if not protected_data:
        return b""
    if sys.platform == "win32":
        try:
            buffer = (ctypes.c_byte * len(protected_data))(*protected_data)
            in_blob = DATA_BLOB(len(protected_data), buffer)
            out_blob = DATA_BLOB()
            if ctypes.windll.crypt32.CryptUnprotectData(
                ctypes.byref(in_blob),
                None,
                None,
                None,
                None,
                0,
                ctypes.byref(out_blob),
            ):
                unprotected = bytes(ctypes.string_at(out_blob.pbData, out_blob.cbData))
                ctypes.windll.kernel32.LocalFree(out_blob.pbData)
                return unprotected
            last_err = ctypes.GetLastError()
            logger.warning("Windows DPAPI CryptUnprotectData failed (last_error=%s).", last_err)
            raise DPAPIError(f"Windows DPAPI decryption failed (error={last_err}).")
        except DPAPIError:
            raise
        except Exception as exc:
            logger.warning("Windows DPAPI CryptUnprotectData raised an exception: %s", exc)
            raise DPAPIError(f"Windows DPAPI decryption failed: {exc}") from exc
    try:
        if len(protected_data) <= 16:
            logger.warning("Protected payload too short (%d bytes) to decrypt.", len(protected_data))
            raise DPAPIError("Protected payload is truncated or invalid.")
        salt = protected_data[:16]
        cipher = protected_data[16:]
        key = hashlib.pbkdf2_hmac("sha256", b"GGU_VDOD_LOCAL_SECRET", salt, 100000)
        return bytes([b ^ key[i % len(key)] for i, b in enumerate(cipher)])
    except DPAPIError:
        raise
    except Exception as exc:
        logger.warning("Local secret decryption failed: %s", exc)
        raise DPAPIError(f"Local secret decryption failed: {exc}") from exc


def encrypt_string(plaintext: str) -> str:
    """Encrypt a string and return base64 encoded ciphertext string."""
    if not plaintext:
        return ""
    encrypted_bytes = protect_bytes(plaintext.encode("utf-8"))
    return base64.b64encode(encrypted_bytes).decode("ascii")


def decrypt_string(ciphertext_b64: str) -> str:
    """Decrypt base64 encoded ciphertext string and return plaintext."""
    if not ciphertext_b64:
        return ""
    try:
        raw_encrypted = base64.b64decode(ciphertext_b64.encode("ascii"), validate=True)
    except (ValueError, UnicodeEncodeError, binascii.Error) as exc:
        logger.warning("Corrupt base64 ciphertext passed to decrypt_string: %s", exc)
        raise DPAPIError("Stored secret is not valid base64 ciphertext.") from exc
    decrypted_bytes = unprotect_bytes(raw_encrypted)
    try:
        return decrypted_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        logger.warning("Decrypted secret bytes are not valid UTF-8: %s", exc)
        raise DPAPIError("Decrypted secret payload is not valid UTF-8.") from exc


def derive_key(passphrase: str, salt: bytes) -> bytes:
    """Derive 256-bit key from passphrase using PBKDF2 HMAC-SHA256."""
    return hashlib.pbkdf2_hmac("sha256", passphrase.encode("utf-8"), salt, 100000)
