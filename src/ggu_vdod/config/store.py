"""Persistent user settings and download history with safe corrupt-file recovery."""

import hashlib
import json
import logging
import os
import shutil
import tempfile
import threading
import time

from .paths import CONFIG_DIR, CONFIG_FILE

logger = logging.getLogger(__name__)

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
    if not os.path.exists(CONFIG_FILE):
        return {}
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as config_file:
            data = json.load(config_file)
        if not isinstance(data, dict):
            logger.warning("Config file %s contained %s instead of JSON object", CONFIG_FILE, type(data).__name__)
            _backup_corrupt_file(CONFIG_FILE, f"expected dict, got {type(data).__name__}")
            return {}
        return data
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
        logger.warning("Corrupt config file %s (%s)", CONFIG_FILE, exc)
        _backup_corrupt_file(CONFIG_FILE, exc)
        return {}
    except OSError as exc:
        logger.warning("Failed to read config file %s: %s", CONFIG_FILE, exc)
        return {}


def save_config(data):
    """Persist config JSON atomically and log any write failures."""
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        _atomic_write_json(CONFIG_FILE, data)
    except Exception as exc:
        logger.warning("Failed to save config file %s: %s", CONFIG_FILE, exc)


HISTORY_FILE = os.path.join(CONFIG_DIR, "history.json")


def load_history():
    """Load download history list, backing up corrupt payloads instead of wiping."""
    with _HISTORY_LOCK:
        if not os.path.exists(HISTORY_FILE):
            return []
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, list):
                logger.warning("History file %s contained %s instead of JSON list", HISTORY_FILE, type(data).__name__)
                _backup_corrupt_file(HISTORY_FILE, f"expected list, got {type(data).__name__}")
                return []
            return data
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
            logger.warning("Corrupt history file %s (%s)", HISTORY_FILE, exc)
            _backup_corrupt_file(HISTORY_FILE, exc)
            return []
        except OSError as exc:
            logger.warning("Failed to read history file %s: %s", HISTORY_FILE, exc)
            return []


def save_history(history):
    """Persist download history list atomically and log any write failures."""
    with _HISTORY_LOCK:
        try:
            os.makedirs(CONFIG_DIR, exist_ok=True)
            _atomic_write_json(HISTORY_FILE, list(history)[:500])
        except Exception as exc:
            logger.warning("Failed to save history file %s: %s", HISTORY_FILE, exc)


def add_history_entry(url, title="", format_type="", status="Completed", fingerprint="", output_dir="", final_file=""):
    with _HISTORY_LOCK:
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
    with _HISTORY_LOCK:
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
    with _HISTORY_LOCK:
        try:
            if os.path.exists(HISTORY_FILE):
                os.remove(HISTORY_FILE)
        except Exception as exc:
            logger.warning("Failed to clear history file %s: %s", HISTORY_FILE, exc)
