"""Central settings manager: one place owns defaults, access, and persistence.

Every consumer reads defaults from ``default_settings()`` instead of scattering
literals across the UI, so adding a new preference means touching this module
only. Dependencies point inward: config never imports UI code.
"""

from copy import deepcopy
import logging

from ..core.constants import (
    DEFAULT_KEY_BINDINGS,
    SCROLL_SPEED_DEFAULT,
    ZOOM_DEFAULT_PERCENT,
    clamp_scroll_speed,
    clamp_zoom_percent,
)
from .paths import get_default_output_dir
from .store import load_config, save_config

logger = logging.getLogger(__name__)


_BOOL_KEYS = frozenset({
    "single_only",
    "clean_sidecars",
    "remember_cookie_file",
    "embed_subtitles",
    "auto_subtitles",
    "embed_metadata",
    "embed_thumbnail",
    "live_start_from_beginning",
    "audio_alerts",
})

_NON_EMPTY_STR_KEYS = frozenset({
    "quality",
    "output_format",
    "cookies_browser",
    "subtitle_langs",
    "video_codec",
    "conversion_resolution",
    "frame_rate",
    "sample_rate",
    "channels",
    "compression_level",
    "font_family",
    "theme_name",
    "language",
})

_OPTIONAL_STR_KEYS = frozenset({
    "output_dir",
    "exact_format_id",
    "ffmpeg_path",
    "cookies_file",
    "proxy",
    "video_bitrate",
    "start_time",
    "end_time",
    "filename_pattern",
})


def _clamp_int(value, minimum: int, maximum: int, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _coerce_bool(value, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1", "yes", "on"}:
            return True
        if lowered in {"false", "0", "no", "off"}:
            return False
    return default


def _merge_key_bindings(raw_bindings) -> dict:
    merged = dict(DEFAULT_KEY_BINDINGS)
    if not isinstance(raw_bindings, dict):
        return merged
    for key, value in raw_bindings.items():
        if isinstance(key, str) and isinstance(value, str) and value.strip():
            merged[key] = value
    return merged


def _coerce_theme_colors(value):
    if not isinstance(value, dict):
        return None
    cleaned = {
        k: v for k, v in value.items()
        if isinstance(k, str) and isinstance(v, str)
    }
    return cleaned or None


def _normalize_settings(data) -> dict:
    """Merge incoming settings over canonical defaults with type validation & clamping."""
    merged = deepcopy(default_settings())
    if not isinstance(data, dict):
        return merged

    for key, value in data.items():
        if key == "key_bindings":
            merged["key_bindings"] = _merge_key_bindings(value)
        elif key == "zoom_percent":
            merged["zoom_percent"] = (
                ZOOM_DEFAULT_PERCENT if isinstance(value, bool) else clamp_zoom_percent(value)
            )
        elif key == "scroll_speed":
            merged["scroll_speed"] = (
                SCROLL_SPEED_DEFAULT if isinstance(value, bool) else clamp_scroll_speed(value)
            )
        elif key == "font_size":
            merged["font_size"] = _clamp_int(value, 8, 18, merged["font_size"])
        elif key == "last_update_check":
            merged["last_update_check"] = (
                0 if isinstance(value, bool)
                else max(0, _clamp_int(value, 0, 10**12, 0))
            )
        elif key == "format":
            merged["format"] = value if value in ("video", "audio") else merged["format"]
        elif key == "theme_colors":
            merged["theme_colors"] = _coerce_theme_colors(value)
        elif key in _BOOL_KEYS:
            merged[key] = _coerce_bool(value, merged[key])
        elif key in _NON_EMPTY_STR_KEYS:
            if isinstance(value, str) and value.strip():
                merged[key] = value
        elif key in _OPTIONAL_STR_KEYS:
            if isinstance(value, str):
                merged[key] = value
        else:
            merged[key] = deepcopy(value)

    return merged


def default_settings() -> dict:
    """Return a fresh copy of the canonical default settings."""
    return {
        # Download behavior
        "format": "video",
        "quality": "Best available",
        "output_format": "MP4",
        "output_dir": get_default_output_dir(),
        "single_only": True,
        "exact_format_id": "",
        "clean_sidecars": True,
        # Tools & network
        "ffmpeg_path": "",
        "cookies_browser": "None",
        "cookies_file": "",
        "remember_cookie_file": False,
        "proxy": "",
        # Media options
        "embed_subtitles": False,
        "auto_subtitles": False,
        "subtitle_langs": "en.*",
        "embed_metadata": True,
        "embed_thumbnail": False,
        "live_start_from_beginning": False,
        # Local conversion
        "video_codec": "Auto",
        "video_bitrate": "",
        "conversion_resolution": "Source",
        "frame_rate": "Source",
        "sample_rate": "Source",
        "channels": "Source",
        "compression_level": "Auto",
        "start_time": "",
        "end_time": "",
        "filename_pattern": "",
        # Appearance & input
        "zoom_percent": ZOOM_DEFAULT_PERCENT,
        "font_family": "Segoe UI",
        "font_size": 10,
        "theme_name": "Dark",
        "theme_colors": None,
        "key_bindings": dict(DEFAULT_KEY_BINDINGS),
        "scroll_speed": SCROLL_SPEED_DEFAULT,
        # App state
        "language": "en",
        "last_update_check": 0,
        "audio_alerts": True,
    }


class SettingsManager:
    """Loads user settings over the defaults and persists changes atomically."""

    def __init__(self):
        try:
            stored = load_config()
        except Exception as exc:
            logger.warning("Failed to load configuration; using defaults: %s", exc)
            stored = {}
        if not isinstance(stored, dict):
            logger.warning("Invalid configuration payload type %s; using defaults", type(stored).__name__)
            stored = {}
        self._data = _normalize_settings(stored)

    def get(self, key, default=None):
        """Return a setting value; falls back to the canonical default."""
        if key in self._data:
            value = self._data[key]
            return deepcopy(value) if isinstance(value, dict) else value
        return default_settings().get(key, default)

    def set(self, key, value):
        self._data = _normalize_settings({**self._data, key: value})

    def update(self, values: dict):
        if isinstance(values, dict):
            self._data = _normalize_settings({**self._data, **values})

    def snapshot(self) -> dict:
        """Deep copy safe to hand to UI code that mutates it."""
        return deepcopy(self._data)

    def replace(self, data: dict):
        """Adopt a full settings dict (merged/validated over defaults) and persist it."""
        self._data = _normalize_settings(data)
        self.save()

    def save(self):
        try:
            save_config(self._data)
        except Exception as exc:
            logger.warning("Failed to persist settings: %s", exc)


settings_manager = SettingsManager()
