"""Central settings manager: one place owns defaults, access, and persistence.

Every consumer reads defaults from ``default_settings()`` instead of scattering
literals across the UI, so adding a new preference means touching this module
only. Dependencies point inward: config never imports UI code.
"""

from copy import deepcopy
import logging
import threading

from ..core.archive_db import DUPLICATE_POLICIES
from ..core.constants import (
    DEFAULT_KEY_BINDINGS,
    DEFAULT_SPONSORBLOCK_CATEGORIES,
    SCROLL_SPEED_DEFAULT,
    SPONSORBLOCK_CATEGORIES,
    SPONSORBLOCK_MODES,
    ZOOM_DEFAULT_PERCENT,
    clamp_scroll_speed,
    clamp_zoom_percent,
)
from ..core.pacing import BATCH_PACING_MODES as BATCH_PACING_MODES, normalize_batch_pacing
from ..core.presets import sanitize_custom_presets
from ..core.playlist_filter import normalize_shorts_filter
from ..core.power_actions import normalize_post_queue_action
from .paths import get_default_output_dir
from .store import config_lock, get_config_file, load_config, save_config

logger = logging.getLogger(__name__)


_BOOL_KEYS = frozenset({
    "single_only",
    "clean_sidecars",
    "remember_cookie_file",
    "embed_subtitles",
    "auto_subtitles",
    "embed_metadata",
    "embed_chapters",
    "split_chapters",
    "embed_thumbnail",
    "live_start_from_beginning",
    "clipboard_watcher_enabled",
    "clipboard_auto_start",
    "force_reencode",
    "audio_alerts",
    "minimize_to_tray",
    "tray_notifications",
    "prevent_sleep",
    "developer_mode",
})

_SPONSORBLOCK_CATEGORY_SET = frozenset(SPONSORBLOCK_CATEGORIES)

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
    "active_preset_id",
    "converter_device",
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


def normalize_sponsorblock_mode(value) -> str:
    """Validate *value* against canonical SponsorBlock modes, defaulting to ``'off'``."""
    if isinstance(value, str):
        candidate = value.strip().lower()
        if candidate in SPONSORBLOCK_MODES:
            return candidate
    return "off"


def normalize_sponsorblock_categories(value) -> list[str]:
    """Normalize SponsorBlock categories from list/tuple/comma-string to canonical lowercase."""
    if isinstance(value, (list, tuple)):
        if len(value) == 0:
            return []
        tokens = value
    elif isinstance(value, str):
        tokens = value.split(",")
    else:
        return list(DEFAULT_SPONSORBLOCK_CATEGORIES)

    cleaned: list[str] = []
    seen: set[str] = set()
    for item in tokens:
        if isinstance(item, str):
            cat = item.strip().lower()
            if cat in _SPONSORBLOCK_CATEGORY_SET and cat not in seen:
                seen.add(cat)
                cleaned.append(cat)
    return cleaned if cleaned else list(DEFAULT_SPONSORBLOCK_CATEGORIES)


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
        elif key == "max_concurrent_downloads":
            merged["max_concurrent_downloads"] = _clamp_int(
                value, 1, 8, merged["max_concurrent_downloads"]
            )
        elif key == "speed_limit_kbps":
            if isinstance(value, bool):
                merged["speed_limit_kbps"] = 0
            else:
                try:
                    merged["speed_limit_kbps"] = max(0, int(value))
                except (TypeError, ValueError):
                    merged["speed_limit_kbps"] = 0
        elif key == "post_queue_action":
            merged["post_queue_action"] = normalize_post_queue_action(value)
        elif key == "format":
            merged["format"] = value if value in ("video", "audio") else merged["format"]
        elif key == "duplicate_policy":
            if isinstance(value, str):
                candidate = value.strip().lower()
                if candidate in DUPLICATE_POLICIES:
                    merged["duplicate_policy"] = candidate
        elif key == "shorts_filter":
            merged["shorts_filter"] = normalize_shorts_filter(value)
        elif key == "batch_pacing":
            merged["batch_pacing"] = normalize_batch_pacing(value)
        elif key == "sponsorblock_mode":
            merged["sponsorblock_mode"] = normalize_sponsorblock_mode(value)
        elif key == "sponsorblock_categories":
            merged["sponsorblock_categories"] = normalize_sponsorblock_categories(value)
        elif key == "theme_colors":
            merged["theme_colors"] = _coerce_theme_colors(value)
        elif key == "custom_presets":
            merged["custom_presets"] = sanitize_custom_presets(value)
        elif key == "converter_device":
            if isinstance(value, str) and value.strip():
                merged["converter_device"] = value.strip()
            else:
                merged["converter_device"] = "auto"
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
        "shorts_filter": "all",
        "exact_format_id": "",
        "clean_sidecars": True,
        "duplicate_policy": "skip",
        "max_concurrent_downloads": 3,
        "batch_pacing": "auto",
        "speed_limit_kbps": 0,
        "post_queue_action": "none",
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
        "embed_chapters": True,
        "split_chapters": False,
        "embed_thumbnail": False,
        "live_start_from_beginning": False,
        # SponsorBlock & clipboard
        "sponsorblock_mode": "off",
        "sponsorblock_categories": list(DEFAULT_SPONSORBLOCK_CATEGORIES),
        "clipboard_watcher_enabled": False,
        "clipboard_auto_start": False,
        # Local conversion
        "converter_device": "auto",
        "force_reencode": False,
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
        # Presets
        "custom_presets": [],
        "active_preset_id": "",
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
        "minimize_to_tray": False,
        "tray_notifications": True,
        "prevent_sleep": True,
        "developer_mode": False,
    }


class SettingsManager:
    """Loads user settings over the defaults and persists changes atomically."""

    def __init__(self, defer_load: bool = False):
        self._lock = threading.RLock()
        self._data: dict = {}
        self._baseline: dict = {}
        self._dirty_keys: set[str] = set()
        self._loaded_source: str | None = None
        self._loaded = False
        if not defer_load:
            self.reload()

    def reload(self) -> None:
        """Reload settings from disk and reset dirty key tracking."""
        with self._lock:
            source = get_config_file()
            try:
                stored = load_config()
            except Exception as exc:
                logger.warning("Failed to load configuration; using defaults: %s", exc)
                stored = {}
            if not isinstance(stored, dict):
                logger.warning("Invalid configuration payload type %s; using defaults", type(stored).__name__)
                stored = {}
            normalized = _normalize_settings(stored)
            self._data = normalized
            self._baseline = deepcopy(normalized)
            self._dirty_keys.clear()
            self._loaded_source = source
            self._loaded = True

    def _ensure_loaded(self) -> None:
        with self._lock:
            current_source = get_config_file()
            if not self._loaded:
                self.reload()
            elif not self._dirty_keys and current_source != self._loaded_source:
                self.reload()

    def get(self, key, default=None):
        """Return a setting value; falls back to the canonical default."""
        with self._lock:
            self._ensure_loaded()
            if key in self._data:
                value = self._data[key]
                return deepcopy(value) if isinstance(value, (dict, list)) else value
            return default_settings().get(key, default)

    def set(self, key, value):
        with self._lock:
            self._ensure_loaded()
            self._dirty_keys.add(key)
            self._data = _normalize_settings({**self._data, key: value})

    def update(self, values: dict):
        if isinstance(values, dict):
            with self._lock:
                self._ensure_loaded()
                self._dirty_keys.update(values.keys())
                self._data = _normalize_settings({**self._data, **values})

    def snapshot(self) -> dict:
        """Deep copy safe to hand to UI code that mutates it."""
        with self._lock:
            self._ensure_loaded()
            return deepcopy(self._data)

    def replace(self, data: dict):
        """Adopt a full settings dict (merged/validated over defaults) and persist it."""
        with self._lock:
            self._ensure_loaded()
            incoming = _normalize_settings(data)
            changed = {
                k
                for k in (set(incoming) | set(self._baseline))
                if incoming.get(k) != self._baseline.get(k)
            }
            self._dirty_keys.update(changed)
            self._data = incoming
            self.save()

    def save(self):
        with self._lock:
            self._ensure_loaded()
            try:
                with config_lock():
                    latest = load_config()
                    if isinstance(latest, dict) and latest:
                        merged = _normalize_settings(latest)
                        for key in self._dirty_keys:
                            if key in self._data:
                                merged[key] = deepcopy(self._data[key])
                    else:
                        merged = deepcopy(self._data)
                    save_config(merged)
                    self._data = merged
                    self._baseline = deepcopy(merged)
                    self._dirty_keys.clear()
                    self._loaded_source = get_config_file()
            except Exception as exc:
                logger.warning("Failed to persist settings: %s", exc)


settings_manager = SettingsManager(defer_load=True)
