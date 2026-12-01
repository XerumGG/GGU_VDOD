"""Native Windows Credential Manager (advapi32.dll) wrapper for GGU_VDOD."""

import ctypes
import logging
import sys

logger = logging.getLogger(__name__)

if sys.platform == "win32":
    from ctypes import wintypes

    class CREDENTIAL_ATTRIBUTE(ctypes.Structure):
        _fields_ = [
            ("Keyword", wintypes.LPWSTR),
            ("Flags", wintypes.DWORD),
            ("ValueSize", wintypes.DWORD),
            ("Value", ctypes.c_char_p),
        ]

    class CREDENTIAL(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR),
            ("Comment", wintypes.LPWSTR),
            ("LastWritten", wintypes.FILETIME),
            ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_byte)),
            ("Persist", wintypes.DWORD),
            ("AttributeCount", wintypes.DWORD),
            ("Attributes", ctypes.POINTER(CREDENTIAL_ATTRIBUTE)),
            ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        ]

    CRED_TYPE_GENERIC = 1
    CRED_PERSIST_LOCAL_MACHINE = 2


def get_credential_service_prefix(service_prefix: str = "") -> str:
    """Return explicit service prefix or derive profile-scoped GGU_VDOD prefix."""
    if service_prefix and service_prefix.strip():
        return service_prefix.strip()
    from ..config.paths import get_active_profile

    profile = get_active_profile()
    return f"GGU_VDOD[{profile}]" if profile else "GGU_VDOD"


def build_target_name(domain: str, service_prefix: str = "") -> str:
    """Format domain name into profile-scoped GGU_VDOD target key."""
    clean_domain = domain.strip().lower()
    prefix = get_credential_service_prefix(service_prefix)
    return f"{prefix}:{clean_domain}"


def write_windows_credential(
    domain: str,
    username: str,
    secret: str,
    service_prefix: str = "",
) -> bool:
    """Store domain credential in Windows Credential Manager."""
    if sys.platform != "win32" or not domain or not secret:
        return False
    try:
        target_name = build_target_name(domain, service_prefix=service_prefix)
        secret_bytes = secret.encode("utf-16le")
        blob = (ctypes.c_byte * len(secret_bytes)).from_buffer_copy(secret_bytes)

        cred = CREDENTIAL(
            Flags=0,
            Type=CRED_TYPE_GENERIC,
            TargetName=target_name,
            Comment="GGU_VDOD Domain Credential",
            CredentialBlobSize=len(secret_bytes),
            CredentialBlob=ctypes.cast(blob, ctypes.POINTER(ctypes.c_byte)),
            Persist=CRED_PERSIST_LOCAL_MACHINE,
            AttributeCount=0,
            Attributes=None,
            TargetAlias=None,
            UserName=username,
        )
        res = ctypes.windll.advapi32.CredWriteW(ctypes.byref(cred), 0)
        return bool(res)
    except Exception as exc:
        logger.warning("CredWriteW raised an exception for domain '%s': %s", domain, exc)
        return False


def read_windows_credential(domain: str, service_prefix: str = "") -> tuple[str, str] | None:
    """Retrieve username and secret from Windows Credential Manager."""
    if sys.platform != "win32" or not domain:
        return None
    try:
        target_name = build_target_name(domain, service_prefix=service_prefix)
        cred_ptr = ctypes.POINTER(CREDENTIAL)()
        res = ctypes.windll.advapi32.CredReadW(
            target_name, CRED_TYPE_GENERIC, 0, ctypes.byref(cred_ptr)
        )
        if not res or not cred_ptr:
            return None
        try:
            cred = cred_ptr.contents
            blob_bytes = bytes(ctypes.string_at(cred.CredentialBlob, cred.CredentialBlobSize))
            secret = blob_bytes.decode("utf-16le")
            username = cred.UserName or ""
            return username, secret
        finally:
            ctypes.windll.advapi32.CredFree(cred_ptr)
    except Exception as exc:
        logger.warning("CredReadW failed for domain '%s': %s", domain, exc)
    return None


def delete_windows_credential(domain: str, service_prefix: str = "") -> bool:
    """Delete domain credential from Windows Credential Manager."""
    if sys.platform != "win32" or not domain:
        return False
    try:
        target_name = build_target_name(domain, service_prefix=service_prefix)
        res = ctypes.windll.advapi32.CredDeleteW(target_name, CRED_TYPE_GENERIC, 0)
        return bool(res)
    except Exception as exc:
        logger.warning("CredDeleteW failed for domain '%s': %s", domain, exc)
        return False
