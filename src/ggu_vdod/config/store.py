"""Persistent user settings and download history with safe corrupt-file recovery."""

import hashlib
import json
import logging
import os
import shutil
import tempfile
import threading
import time

from ..storage.filelock import CrossProcessFileLock
from . import paths as _paths

logger = logging.getLogger(__name__)

_INITIAL_GET_CONFIG_DIR = _paths.get_config_dir
_INITIAL_CONFIG_DIR = _paths.CONFIG_DIR
_INITIAL_CONFIG_FILE = _paths.CONFIG_FILE
CONFIG_DIR = _INITIAL_CONFIG_DIR
CONFIG_FILE = _INITIAL_CONFIG_FILE
_INITIAL_HISTORY_FILE = os.path.join(_INITIAL_CONFIG_DIR, "history.json")
HISTORY_FILE = _INITIAL_HISTORY_FILE

# Settings that define a distinct output artifact. A re-download with the same
# values produces an identical file, so matching fingerprints mean duplicates.
_FINGERPRINT_KEYS = (
    "format", "output_format", "quality", "exact_format_id", "video_codec",
    "video_bitrate", "conversion_resolution", "frame_rate", "sample_rate",
    "channels", "start_time", "end_time", "filename_pattern",
    "embed_subtitles", "auto_subtitles", "subtitle_langs",
    "embed_metadata", "embed_thumbnail", "compression_level",
)

_HISTORY_LOCK = threading.RLock()


def _resolve_config_dir() -> str:
    if CONFIG_DIR != _INITIAL_CONFIG_DIR:
        return CONFIG_DIR
    if _paths.get_config_dir is not _INITIAL_GET_CONFIG_DIR:
        return _paths.get_config_dir()
    if _paths.CONFIG_DIR != _INITIAL_CONFIG_DIR:
        return _paths.CONFIG_DIR
    return _paths.get_config_dir()


def get_config_file() -> str:
    """Resolve the active config.json path while honoring test monkeypatches."""
    if CONFIG_FILE != _INITIAL_CONFIG_FILE:
        return CONFIG_FILE
    if CONFIG_DIR != _INITIAL_CONFIG_DIR:
        return os.path.join(CONFIG_DIR, "config.json")
    if _paths.get_config_dir is not _INITIAL_GET_CONFIG_DIR:
        return os.path.join(_paths.get_config_dir(), "config.json")
    if _paths.CONFIG_FILE != _INITIAL_CONFIG_FILE:
        return _paths.CONFIG_FILE
    return os.path.join(_resolve_config_dir(), "config.json")


def get_history_file() -> str:
    """Resolve the active history.json path while honoring test monkeypatches."""
    if HISTORY_FILE != _INITIAL_HISTORY_FILE:
        return HISTORY_FILE
    if CONFIG_DIR != _INITIAL_CONFIG_DIR:
        return os.path.join(CONFIG_DIR, "history.json")
    return os.path.join(_resolve_config_dir(), "history.json")


def _lock_path_for(target_path: str) -> str:
    """Map a target store file path to an advisory lock path in the OS temp dir."""
    norm = os.path.normcase(os.path.abspath(target_path))
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:24]
    return os.path.join(tempfile.gettempdir(), "ggu_vdod_locks", f"{digest}.lock")


def config_lock() -> CrossProcessFileLock:
    """Return a CrossProcessFileLock guarding the active config.json file."""
    return CrossProcessFileLock(_lock_path_for(get_config_file()))


def history_lock() -> CrossProcessFileLock:
    """Return a CrossProcessFileLock guarding the active history.json file."""
    return CrossProcessFileLock(_lock_path_for(get_history_file()))


def compute_settings_fingerprint(settings: dict) -> str:
    """Return a stable short hash of everything that shapes the output file."""
    payload = {}
    for key in _FINGERPRINT_KEYS:
        if key == "embed_subtitles":
            value = settings.get("embed_subtitles", settings.get("subtitles"))
        else:
            value = settings.get(key)
        payload[key] = str(value or "")
    raw = json.dumps(payload, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _atomic_write_json(path, data):
    """Write JSON via a unique temp file + os.replace so crashes never corrupt the file."""
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=parent,
            prefix=".tmp_",
            suffix=".json",
            delete=False,
        ) as f:
            tmp_path = f.name
            json.dump(data, f, indent=2)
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


def _timestamp_now():
    return time.strftime("%Y-%m-%d %H:%M")


def _backup_corrupt_file(path: str, reason) -> str | None:
    """Preserve a corrupt JSON file at ``<path>.corrupt.<timestamp>.bak`` before reset."""
    if not path or not os.path.exists(path):
        return None
    stamp = time.strftime("%Y%m%d_%H%M%S")
    bak_path = f"{path}.corrupt.{stamp}.bak"
    counter = 1
    while os.path.exists(bak_path):
        bak_path = f"{path}.corrupt.{stamp}_{counter}.bak"
        counter += 1
    try:
        os.replace(path, bak_path)
    except OSError:
        try:
            shutil.copy2(path, bak_path)
        except OSError as copy_exc:
            logger.warning("Failed to back up corrupt file %s: %s", path, copy_exc)
            return None
    logger.warning("Backed up corrupt file %s to %s (%s)", path, bak_path, reason)
    return bak_path


def load_config():
    """Load config JSON, backing up corrupt payloads instead of silently wiping."""
    config_file = get_config_file()
    with CrossProcessFileLock(_lock_path_for(config_file)):
        if not os.path.exists(config_file):
            return {}
        try:
            with open(config_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                logger.warning("Config file %s contained %s instead of JSON object", config_file, type(data).__name__)
                _backup_corrupt_file(config_file, f"expected dict, got {type(data).__name__}")
                return {}
            return data
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
            logger.warning("Corrupt config file %s (%s)", config_file, exc)
            _backup_corrupt_file(config_file, exc)
            return {}
        except OSError as exc:
            logger.warning("Failed to read config file %s: %s", config_file, exc)
            return {}


def save_config(data):
    """Persist config JSON atomically and log any write failures."""
    config_file = get_config_file()
    with CrossProcessFileLock(_lock_path_for(config_file)):
        try:
            os.makedirs(os.path.dirname(os.path.abspath(config_file)), exist_ok=True)
            _atomic_write_json(config_file, data)
        except Exception as exc:
            logger.warning("Failed to save config file %s: %s", config_file, exc)


def load_history():
    """Load download history list, backing up corrupt payloads instead of wiping."""
    history_file = get_history_file()
    with _HISTORY_LOCK, CrossProcessFileLock(_lock_path_for(history_file)):
        if not os.path.exists(history_file):
            return []
        try:
            with open(history_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, list):
                logger.warning("History file %s contained %s instead of JSON list", history_file, type(data).__name__)
                _backup_corrupt_file(history_file, f"expected list, got {type(data).__name__}")
                return []
            return data
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
            logger.warning("Corrupt history file %s (%s)", history_file, exc)
            _backup_corrupt_file(history_file, exc)
            return []
        except OSError as exc:
            logger.warning("Failed to read history file %s: %s", history_file, exc)
            return []


def save_history(history):
    """Persist download history list atomically and log any write failures."""
    history_file = get_history_file()
    with _HISTORY_LOCK, CrossProcessFileLock(_lock_path_for(history_file)):
        try:
            os.makedirs(os.path.dirname(os.path.abspath(history_file)), exist_ok=True)
            _atomic_write_json(history_file, list(history)[:500])
        except Exception as exc:
            logger.warning("Failed to save history file %s: %s", history_file, exc)


def add_history_entry(url, title="", format_type="", status="Completed", fingerprint="", output_dir="", final_file=""):
    history_file = get_history_file()
    with _HISTORY_LOCK, CrossProcessFileLock(_lock_path_for(history_file)):
        try:
            history = load_history()
            # Remove duplicate if exists
            history = [item for item in history if item.get("url") != url]
            history.insert(0, {
                "url": url,
                "title": title or url,
                "format": format_type,
                "status": status,
                "fingerprint": fingerprint,
                "output_dir": output_dir,
                "final_file": final_file,
                "timestamp": _timestamp_now(),
            })
            save_history(history[:500])
        except Exception as exc:
            logger.warning("Failed to add history entry for %s: %s", url, exc)


def update_history_entry(url, status, title="", format_type="", fingerprint="", output_dir="", final_file=""):
    """Update the status of an existing queue item without duplicating it."""
    history_file = get_history_file()
    with _HISTORY_LOCK, CrossProcessFileLock(_lock_path_for(history_file)):
        try:
            history = load_history()
            for item in history:
                if item.get("url") == url:
                    item["status"] = status
                    if title:
                        item["title"] = title
                    if format_type:
                        item["format"] = format_type
                    if fingerprint:
                        item["fingerprint"] = fingerprint
                    if output_dir:
                        item["output_dir"] = output_dir
                    if final_file:
                        item["final_file"] = final_file
                    break
            else:
                history.insert(0, {
                    "url": url,
                    "title": title or url,
                    "format": format_type,
                    "status": status,
                    "fingerprint": fingerprint,
                    "output_dir": output_dir,
                    "final_file": final_file,
                    "timestamp": _timestamp_now(),
                })
            save_history(history[:500])
        except Exception as exc:
            logger.warning("Failed to update history entry for %s: %s", url, exc)


def clear_history():
    history_file = get_history_file()
    with _HISTORY_LOCK, CrossProcessFileLock(_lock_path_for(history_file)):
        try:
            if os.path.exists(history_file):
                os.remove(history_file)
        except Exception as exc:
            logger.warning("Failed to clear history file %s: %s", history_file, exc)
