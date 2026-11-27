"""Persistent user settings with deliberately forgiving failure handling."""

import hashlib
import json
import os
import tempfile
import threading
import time

from .paths import CONFIG_DIR, CONFIG_FILE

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


def load_config():
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as config_file:
            return json.load(config_file)
    except Exception:
        return {}


def save_config(data):
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        _atomic_write_json(CONFIG_FILE, data)
    except Exception:
        pass


HISTORY_FILE = os.path.join(CONFIG_DIR, "history.json")


def load_history():
    with _HISTORY_LOCK:
        try:
            if os.path.exists(HISTORY_FILE):
                with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    return data if isinstance(data, list) else []
        except Exception:
            pass
        return []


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
            # Keep latest 500 entries
            history = history[:500]
            os.makedirs(CONFIG_DIR, exist_ok=True)
            _atomic_write_json(HISTORY_FILE, history)
        except Exception:
            pass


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
            os.makedirs(CONFIG_DIR, exist_ok=True)
            _atomic_write_json(HISTORY_FILE, history[:500])
        except Exception:
            pass


def clear_history():
    with _HISTORY_LOCK:
        try:
            if os.path.exists(HISTORY_FILE):
                os.remove(HISTORY_FILE)
        except Exception:
            pass
