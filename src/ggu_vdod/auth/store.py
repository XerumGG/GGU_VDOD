"""Domain session registry with Windows Credential Manager & DPAPI integration."""

import hashlib
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
import threading
import time

from ..config.paths import get_app_dir
from ..storage.filelock import CrossProcessFileLock
from .credman import (
    delete_windows_credential, read_windows_credential, write_windows_credential,
)
from .crypto import decrypt_string, encrypt_string, unprotect_bytes

logger = logging.getLogger(__name__)
_STORE_LOCK = threading.RLock()
_EPHEMERAL_SESSIONS: dict[str, dict] = {}


class _DefaultAuthCachePolicy:
    @staticmethod
    def is_private() -> bool:
        return False


try:
    from ..core.cache_policy import get_cache_policy
except ImportError:
    def get_cache_policy():  # type: ignore[misc]
        try:
            from ..core.cache_policy import get_cache_policy as _real_get_cache_policy

            return _real_get_cache_policy()
        except ImportError:
            return _DefaultAuthCachePolicy()


def _is_private_mode() -> bool:
    try:
        private = bool(get_cache_policy().is_private())
    except Exception:
        private = False
    if not private and _EPHEMERAL_SESSIONS:
        _EPHEMERAL_SESSIONS.clear()
    return private


def clear_ephemeral_auth_sessions() -> None:
    """Clear session-only in-memory auth entries created during Private Mode."""
    with _STORE_LOCK:
        _EPHEMERAL_SESSIONS.clear()


def _lock_path_for(store_path: Path) -> Path:
    norm = os.path.normcase(os.path.abspath(os.fspath(store_path)))
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:24]
    return Path(tempfile.gettempdir()) / "ggu_vdod_locks" / f"{digest}.lock"


def _auth_lock(store_path: Path | None = None) -> CrossProcessFileLock:
    target = store_path if store_path is not None else get_auth_store_path()
    return CrossProcessFileLock(_lock_path_for(target))


def get_auth_store_path() -> Path:
    """Return path to auth_sessions.json inside the per-user config directory.

    Writable data lives outside the install directory so the app works when
    installed to Program Files; legacy files next to the exe are migrated once.
    """
    from ..config.paths import get_config_dir

    with _STORE_LOCK:
        config_dir = Path(get_config_dir())
        store_path = config_dir / "auth_sessions.json"
        if not store_path.is_file() and not _is_private_mode():
            legacy = _legacy_store_path()
            legacy_dat = Path(get_app_dir()) / "auth_sessions.dat"
            if legacy.is_file() or legacy_dat.is_file():
                with _auth_lock(store_path):
                    if not store_path.is_file():
                        _migrate_legacy_store(config_dir)
        return store_path


def _legacy_store_path() -> Path:
    return Path(get_app_dir()) / "auth_sessions.json"


def _migrate_legacy_store(config_dir: Path) -> None:
    """Copy pre-installer stores from the old app-dir location into config dir."""
    try:
        legacy = _legacy_store_path()
        target = config_dir / "auth_sessions.json"
        if legacy.is_file() and not target.is_file():
            config_dir.mkdir(parents=True, exist_ok=True)
            data = json.loads(legacy.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                _atomic_write_text(target, json.dumps(data, indent=2))
        legacy_dat = Path(get_app_dir()) / "auth_sessions.dat"
        target_dat = config_dir / "auth_sessions.dat"
        if legacy_dat.is_file() and not target_dat.is_file():
            config_dir.mkdir(parents=True, exist_ok=True)
            target_dat.write_bytes(legacy_dat.read_bytes())
    except Exception as exc:
        logger.warning("Failed to migrate legacy auth store: %s", exc)


def _load_persisted_sessions_readonly() -> dict:
    """Read existing on-disk domain sessions without mutating disk."""
    store_path = get_auth_store_path()
    dat_path = store_path.with_suffix(".dat")

    # Fallback to dat file if json doesn't exist yet
    if not store_path.is_file() and dat_path.is_file():
        try:
            raw_bytes = dat_path.read_bytes()
            if raw_bytes:
                decrypted_bytes = unprotect_bytes(raw_bytes)
                data = json.loads(decrypted_bytes.decode("utf-8"))
                if isinstance(data, dict):
                    if not _is_private_mode():
                        save_auth_sessions(data)
                    return data
        except Exception as exc:
            logger.warning("Failed to read legacy encrypted auth store %s: %s", dat_path, exc)

    if not store_path.is_file():
        return {}
    try:
        data = json.loads(store_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception as exc:
        logger.warning("Failed to load auth sessions from %s: %s", store_path, exc)
    return {}


def load_auth_sessions() -> dict:
    """Load all saved domain sessions from auth_sessions.json (read-only + RAM overlay in Private Mode)."""
    with _STORE_LOCK, _auth_lock():
        persisted = _load_persisted_sessions_readonly()
        if _is_private_mode() and _EPHEMERAL_SESSIONS:
            merged = dict(persisted)
            merged.update(_EPHEMERAL_SESSIONS)
            return merged
        return persisted


def _atomic_write_text(path: Path, text: str) -> None:
    """Write text via a unique temp file + os.replace so crashes never corrupt the store."""
    path = Path(path)
    os.makedirs(path.parent, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.tmp_",
            suffix=".tmp",
            delete=False,
        ) as f:
            tmp_path = f.name
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def save_auth_sessions(sessions: dict) -> None:
    """Persist domain sessions to auth_sessions.json (gated behind not is_private())."""
    with _STORE_LOCK, _auth_lock():
        if _is_private_mode():
            _EPHEMERAL_SESSIONS.clear()
            for k, v in dict(sessions or {}).items():
                if isinstance(v, dict):
                    _EPHEMERAL_SESSIONS[str(k)] = dict(v)
            return
        store_path = get_auth_store_path()
        try:
            os.makedirs(store_path.parent, exist_ok=True)
            _atomic_write_text(store_path, json.dumps(sessions, indent=2))
        except Exception as exc:
            logger.exception("Failed to save auth sessions to %s: %s", store_path, exc)
            raise


def save_domain_session(
    domain: str,
    account_label: str,
    secret: str = "",
    auth_mode: str = "credentials",
    expires_in_days: int = 30,
) -> dict:
    """Save session metadata and store secret in Windows Credential Manager & DPAPI."""
    domain_key = domain.strip().lower()
    if not domain_key:
        raise ValueError("Domain cannot be empty.")

    now = int(time.time())
    expires_at = now + (expires_in_days * 86400) if expires_in_days > 0 else 0

    with _STORE_LOCK, _auth_lock():
        if _is_private_mode():
            encrypted_secret = encrypt_string(secret) if secret else ""
            entry = {
                "domain": domain_key,
                "account_label": account_label.strip(),
                "encrypted_secret": encrypted_secret,
                "auth_mode": auth_mode,
                "created_at": now,
                "expires_at": expires_at,
            }
            _EPHEMERAL_SESSIONS[domain_key] = entry
            return dict(entry)

        cred_written = False
        # Store in Windows Credential Manager if available
        if secret and sys.platform == "win32":
            cred_written = bool(write_windows_credential(domain_key, account_label.strip(), secret))
            if not cred_written:
                logger.warning(
                    "CredWriteW failed for domain '%s'; falling back to DPAPI encrypted_secret.",
                    domain_key,
                )
        elif not secret and sys.platform == "win32":
            delete_windows_credential(domain_key)

        try:
            encrypted_secret = encrypt_string(secret) if secret else ""
            sessions = load_auth_sessions()
            sessions[domain_key] = {
                "domain": domain_key,
                "account_label": account_label.strip(),
                "encrypted_secret": encrypted_secret,
                "auth_mode": auth_mode,
                "created_at": now,
                "expires_at": expires_at,
            }
            save_auth_sessions(sessions)
            return sessions[domain_key]
        except Exception as exc:
            if cred_written and sys.platform == "win32":
                try:
                    delete_windows_credential(domain_key)
                    logger.warning(
                        "Rolled back CredMan credential for domain '%s' after save failure: %s",
                        domain_key,
                        exc,
                    )
                except Exception as rollback_exc:
                    logger.error(
                        "Failed rolling back CredMan credential for domain '%s': %s",
                        domain_key,
                        rollback_exc,
                    )
            raise


def get_domain_session(domain: str) -> dict | None:
    """Retrieve session metadata and secret from Windows Credential Manager / DPAPI."""
    domain_key = domain.strip().lower()
    is_ephemeral = False
    with _STORE_LOCK, _auth_lock():
        if _is_private_mode() and domain_key in _EPHEMERAL_SESSIONS:
            entry = dict(_EPHEMERAL_SESSIONS[domain_key])
            is_ephemeral = True
        else:
            sessions = load_auth_sessions()
            entry = sessions.get(domain_key)
    if not entry:
        return None

    now = int(time.time())
    expires_at = entry.get("expires_at", 0)
    is_expired = bool(expires_at and now > expires_at)

    secret = ""
    account_label = entry.get("account_label", "")

    # Try reading from Windows Credential Manager for persisted sessions
    if not is_ephemeral and sys.platform == "win32":
        cred_res = read_windows_credential(domain_key)
        if cred_res:
            account_label = cred_res[0] or account_label
            secret = cred_res[1]

    # Fallback to DPAPI decrypted string if Credential Manager did not return secret
    if not secret and entry.get("encrypted_secret"):
        try:
            secret = decrypt_string(entry.get("encrypted_secret", ""))
        except Exception as exc:
            logger.warning("Failed to decrypt stored secret for domain '%s': %s", domain_key, exc)
            secret = ""

    return {
        "domain": entry.get("domain", domain_key),
        "account_label": account_label,
        "secret": secret,
        "auth_mode": entry.get("auth_mode", "credentials"),
        "created_at": entry.get("created_at", 0),
        "expires_at": expires_at,
        "is_expired": is_expired,
    }


def list_active_sessions() -> list[dict]:
    """Return summary list of all stored domain sessions without decrypted secrets."""
    with _STORE_LOCK, _auth_lock():
        sessions = load_auth_sessions()
    now = int(time.time())
    result = []
    for domain, entry in sessions.items():
        expires_at = entry.get("expires_at", 0)
        result.append({
            "domain": domain,
            "account_label": entry.get("account_label", ""),
            "auth_mode": entry.get("auth_mode", "credentials"),
            "created_at": entry.get("created_at", 0),
            "expires_at": expires_at,
            "is_expired": bool(expires_at and now > expires_at),
        })
    return result


def forget_domain_session(domain: str) -> bool:
    """Delete session entry from Windows Credential Manager and local store."""
    domain_key = domain.strip().lower()
    with _STORE_LOCK, _auth_lock():
        if _is_private_mode():
            return _EPHEMERAL_SESSIONS.pop(domain_key, None) is not None

        if sys.platform == "win32":
            delete_windows_credential(domain_key)

        sessions = load_auth_sessions()
        if domain_key in sessions:
            del sessions[domain_key]
            save_auth_sessions(sessions)
            return True
        return False


def purge_expired_sessions() -> int:
    """Delete all expired domain sessions, persisting the store at most once."""
    with _STORE_LOCK, _auth_lock():
        now = int(time.time())
        if _is_private_mode():
            expired_ephemeral = [
                domain
                for domain, entry in _EPHEMERAL_SESSIONS.items()
                if entry.get("expires_at", 0) and now > entry.get("expires_at", 0)
            ]
            for domain in expired_ephemeral:
                _EPHEMERAL_SESSIONS.pop(domain, None)
            return len(expired_ephemeral)

        sessions = load_auth_sessions()
        expired_domains = [
            domain
            for domain, entry in sessions.items()
            if entry.get("expires_at", 0) and now > entry.get("expires_at", 0)
        ]
        if not expired_domains:
            return 0
        for domain in expired_domains:
            if sys.platform == "win32":
                delete_windows_credential(domain)
            del sessions[domain]
        save_auth_sessions(sessions)
        return len(expired_domains)


def clear_all_sessions() -> int:
    """Delete all stored domain sessions from Windows Credential Manager and store."""
    with _STORE_LOCK, _auth_lock():
        if _is_private_mode():
            count = len(_EPHEMERAL_SESSIONS)
            _EPHEMERAL_SESSIONS.clear()
            return count

        sessions = load_auth_sessions()
        count = len(sessions)
        if sys.platform == "win32":
            for domain in sessions:
                delete_windows_credential(domain)
        save_auth_sessions({})
        return count
