"""Safe local validation helpers for user-selected Netscape cookies.txt files."""

import logging
import os
from pathlib import Path
import shutil
import time

logger = logging.getLogger(__name__)

MAX_COOKIE_FILE_SIZE = 10 * 1024 * 1024


class _DefaultCookieCachePolicy:
    @staticmethod
    def is_private() -> bool:
        return False

    @staticmethod
    def get_temp_dir(prefix: str = "ggu_") -> Path:
        from ..config.paths import get_config_dir

        d = Path(get_config_dir()) / "cache" / "tmp"
        d.mkdir(parents=True, exist_ok=True)
        return d


try:
    from ..core.cache_policy import get_cache_policy
except ImportError:
    def get_cache_policy():  # type: ignore[misc]
        try:
            from ..core.cache_policy import get_cache_policy as _real_get_cache_policy

            return _real_get_cache_policy()
        except ImportError:
            return _DefaultCookieCachePolicy()


def inspect_netscape_cookie_file(path):
    """Return a domain-only summary without retaining or exposing cookie values."""
    cookie_path = Path(path)
    if not cookie_path.is_file():
        raise ValueError("Choose an existing cookies.txt file.")
    if cookie_path.stat().st_size > MAX_COOKIE_FILE_SIZE:
        raise ValueError("Cookie file is too large to import safely.")

    try:
        contents = cookie_path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError as error:
        raise ValueError(f"Cookie file could not be read: {error}") from error

    now_ts = int(time.time())
    domains = set()
    valid_rows = 0
    expired_rows = 0
    invalid_rows = 0

    for raw_line in contents.splitlines():
        line = raw_line.strip()
        if not line or (line.startswith("#") and not line.startswith("#HttpOnly_")):
            continue
        fields = raw_line.split("\t")
        if len(fields) == 8 and fields[7] == "":
            fields = fields[:7]
        if len(fields) != 7:
            invalid_rows += 1
            continue

        # 0: domain, 1: tailmatch flag, 2: path, 3: secure, 4: expiry, 5: name, 6: value
        domain = fields[0].removeprefix("#HttpOnly_").lstrip(".").casefold()
        flag = fields[1].strip().upper()
        cookie_path_col = fields[2].strip()
        secure = fields[3].strip().upper()
        expiry_raw = fields[4].strip()
        name = fields[5].strip()

        if not domain or any(char.isspace() for char in domain):
            invalid_rows += 1
            continue
        if flag not in ("TRUE", "FALSE"):
            invalid_rows += 1
            continue
        if not cookie_path_col or not cookie_path_col.startswith("/") or any(char.isspace() for char in cookie_path_col):
            invalid_rows += 1
            continue
        if secure not in ("TRUE", "FALSE"):
            invalid_rows += 1
            continue
        try:
            expiry = int(expiry_raw)
        except ValueError:
            invalid_rows += 1
            continue
        if expiry < 0 or not name:
            invalid_rows += 1
            continue

        domains.add(domain)
        valid_rows += 1
        if 0 < expiry < now_ts:
            expired_rows += 1

    if not valid_rows:
        raise ValueError("This file does not contain valid Netscape-format cookie rows.")
    if invalid_rows > valid_rows:
        raise ValueError("Most entries are invalid; choose a standard Netscape-format cookies.txt file.")

    active_rows = valid_rows - expired_rows
    return {
        "cookie_count": valid_rows,
        "valid_count": active_rows,
        "expired_count": expired_rows,
        "invalid_count": invalid_rows,
        "domains": tuple(sorted(domains)),
    }


def _purge_dir_contents(target_dir: Path) -> int:
    """Remove all files and subdirectories directly inside ``target_dir``."""
    count = 0
    if not target_dir.exists():
        return 0
    for item in target_dir.iterdir():
        try:
            if item.is_file() or item.is_symlink():
                item.unlink()
                count += 1
            elif item.is_dir():
                shutil.rmtree(item)
                count += 1
        except OSError as exc:
            logger.warning("Failed to remove temporary cookie entry %s: %s", item, exc)
        except Exception as exc:
            logger.warning("Unexpected error removing temporary cookie entry %s: %s", item, exc)
    return count


def _resolve_temp_cookies_dir(*, create: bool = True) -> Path:
    """Resolve temp cookie storage directory according to active cache policy."""
    policy = get_cache_policy()
    if policy.is_private():
        tmp_dir = Path(policy.get_temp_dir("ggu_cookies_")) / "temp_cookies"
    else:
        from ..config.paths import get_config_dir

        tmp_dir = Path(get_config_dir()) / "temp_cookies"
    if create:
        tmp_dir.mkdir(parents=True, exist_ok=True)
    return tmp_dir


def get_temp_cookies_dir() -> Path:
    """Return path to temporary cookie database copy folder (mode-aware)."""
    return _resolve_temp_cookies_dir(create=True)


def get_process_temp_cookies_dir(pid: int | None = None) -> Path:
    """Return path to a PID-scoped temporary cookie folder inside ``temp_cookies``."""
    resolved_pid = os.getpid() if pid is None else int(pid)
    if resolved_pid < 0:
        raise ValueError("pid must be non-negative")
    pid_dir = get_temp_cookies_dir() / f"pid_{resolved_pid}"
    pid_dir.mkdir(parents=True, exist_ok=True)
    return pid_dir


def purge_process_temporary_cookie_files(pid: int | None = None) -> int:
    """Purge only the specified process's temporary cookie files and folder."""
    resolved_pid = os.getpid() if pid is None else int(pid)
    if resolved_pid < 0:
        raise ValueError("pid must be non-negative")
    pid_dir = _resolve_temp_cookies_dir(create=False) / f"pid_{resolved_pid}"
    if not pid_dir.exists():
        return 0
    count = _purge_dir_contents(pid_dir)
    try:
        if pid_dir.exists() and not any(pid_dir.iterdir()):
            pid_dir.rmdir()
    except OSError as exc:
        logger.warning("Failed to remove empty process cookie dir %s: %s", pid_dir, exc)
    return count


def purge_all_temporary_cookie_files() -> int:
    """Purge all temporary copied cookie files and database sidecars."""
    target_dir = _resolve_temp_cookies_dir(create=False)
    if not target_dir.exists():
        return 0
    return _purge_dir_contents(target_dir)
