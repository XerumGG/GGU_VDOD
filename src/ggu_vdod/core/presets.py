"""Pure-Python preset registry and custom preset CRUD helpers (zero PySide6 imports)."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass
import re
from typing import Any, Iterable, Literal
import uuid

from .constants import (
    AUDIO_OUTPUT_FORMATS,
    AUDIO_QUALITIES,
    CHANNEL_OPTIONS,
    COMPRESSION_OPTIONS,
    FRAME_RATE_OPTIONS,
    SAMPLE_RATE_OPTIONS,
    VIDEO_CODEC_OPTIONS,
    VIDEO_OUTPUT_FORMATS,
    VIDEO_QUALITIES,
    VIDEO_RESOLUTION_OPTIONS,
)

PresetCategory = Literal["smart", "creator", "custom"]
PresetMode = Literal["video", "audio"]

_VALID_CATEGORIES = frozenset({"smart", "creator", "custom"})
_VALID_MODES = frozenset({"video", "audio"})


@dataclass(frozen=True)
class DownloadPreset:
    """Canonical download & conversion preset definition."""

    preset_id: str
    name: str
    category: PresetCategory
    mode: PresetMode
    quality: str
    container: str
    video_codec: str = "Auto"
    audio_codec: str = "Auto"
    video_bitrate: str = ""
    resolution: str = "Source"
    fps: str = "Source"
    sample_rate: str = "Source"
    channels: str = "Source"
    compression: str = "Auto"
    embed_metadata: bool = True
    embed_thumbnail: bool = False
    embed_chapters: bool = True
    notes: str = ""
    force_reencode: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict representation of this preset."""
        return asdict(self)

    @classmethod
    def from_dict(
        cls,
        data: dict[str, Any],
        *,
        force_category: PresetCategory | None = None,
    ) -> "DownloadPreset":
        """Build a validated DownloadPreset from a raw dictionary."""
        return preset_from_dict(data, force_category=force_category)


# ---------------------------------------------------------------------------
# Built-in Smart Presets (6)
# ---------------------------------------------------------------------------

SMART_PRESETS: tuple[DownloadPreset, ...] = (
    DownloadPreset(
        preset_id="smart_best_mp4",
        name="Best MP4",
        category="smart",
        mode="video",
        quality=VIDEO_QUALITIES[0],  # "Best available"
        container="MP4",
        video_codec="Auto",
        audio_codec="Auto",
        embed_metadata=True,
        embed_thumbnail=False,
        embed_chapters=True,
        notes="Highest available quality remuxed into universal MP4",
        force_reencode=False,
    ),
    DownloadPreset(
        preset_id="smart_small",
        name="Small / Shareable",
        category="smart",
        mode="video",
        quality="720p",
        container="MP4",
        video_codec="H.264",
        audio_codec="Auto",
        compression="Small Size",
        embed_metadata=True,
        embed_thumbnail=False,
        embed_chapters=True,
        notes="Compact 720p H.264 MP4 tuned for fast sharing",
        force_reencode=True,
    ),
    DownloadPreset(
        preset_id="smart_mp3",
        name="MP3 Audio",
        category="smart",
        mode="audio",
        quality=AUDIO_QUALITIES[0],  # "320 kbps (Best)"
        container="MP3",
        video_codec="Auto",
        audio_codec="MP3",
        embed_metadata=True,
        embed_thumbnail=True,
        embed_chapters=True,
        notes="High-bitrate 320 kbps MP3 audio with cover art and tags",
        force_reencode=True,
    ),
    DownloadPreset(
        preset_id="smart_archive",
        name="Archival MKV",
        category="smart",
        mode="video",
        quality=VIDEO_QUALITIES[0],  # "Best available"
        container="MKV",
        video_codec="Auto",
        audio_codec="Auto",
        embed_metadata=True,
        embed_thumbnail=True,
        embed_chapters=True,
        notes="Best quality MKV container preserving source streams, thumbnail, and chapters",
        force_reencode=False,
    ),
    DownloadPreset(
        preset_id="smart_mobile",
        name="Mobile Ready",
        category="smart",
        mode="video",
        quality="1080p",
        container="MP4",
        video_codec="H.264",
        audio_codec="AAC",
        sample_rate="Source",
        channels="Stereo",
        embed_metadata=True,
        embed_thumbnail=False,
        embed_chapters=True,
        notes="1080p H.264 (yuv420p compatible) + Stereo 2.0 MP4 for mobile devices",
        force_reencode=True,
    ),
    DownloadPreset(
        preset_id="smart_editing",
        name="Editing Universal",
        category="smart",
        mode="video",
        quality=VIDEO_QUALITIES[0],  # "Best available"
        container="MP4",
        video_codec="H.264",
        audio_codec="AAC",
        sample_rate="48000",
        channels="Stereo",
        embed_metadata=True,
        embed_thumbnail=False,
        embed_chapters=True,
        notes="Best quality H.264 MP4 with 48000 Hz Stereo audio for editing timelines",
        force_reencode=True,
    ),
)

# ---------------------------------------------------------------------------
# Built-in Creator Presets (5)
# ---------------------------------------------------------------------------

CREATOR_PRESETS: tuple[DownloadPreset, ...] = (
    DownloadPreset(
        preset_id="creator_premiere",
        name="Premiere Pro",
        category="creator",
        mode="video",
        quality=VIDEO_QUALITIES[0],  # "Best available"
        container="MP4",
        video_codec="H.264",
        audio_codec="AAC",
        sample_rate="48000",
        channels="Stereo",
        embed_metadata=True,
        embed_thumbnail=False,
        embed_chapters=True,
        notes="Universal H.264 + AAC 48kHz for Adobe Premiere Pro",
        force_reencode=True,
    ),
    DownloadPreset(
        preset_id="creator_davinci",
        name="DaVinci Resolve",
        category="creator",
        mode="video",
        quality=VIDEO_QUALITIES[0],  # "Best available"
        container="MKV",
        video_codec="H.264",
        audio_codec="PCM/FLAC",
        sample_rate="48000",
        channels="Stereo",
        embed_metadata=True,
        embed_thumbnail=False,
        embed_chapters=True,
        notes="Avoids Resolve Free VP9/Opus import issues",
        force_reencode=True,
    ),
    DownloadPreset(
        preset_id="creator_unreal",
        name="Unreal Engine",
        category="creator",
        mode="video",
        quality=VIDEO_QUALITIES[0],  # "Best available"
        container="MP4",
        video_codec="H.264",
        audio_codec="AAC",
        sample_rate="48000",
        channels="Stereo",
        embed_metadata=True,
        embed_thumbnail=False,
        embed_chapters=True,
        notes="Clean H.264 stream for Unreal MediaPlayer",
        force_reencode=True,
    ),
    DownloadPreset(
        preset_id="creator_blender",
        name="Blender VSE",
        category="creator",
        mode="video",
        quality=VIDEO_QUALITIES[0],  # "Best available"
        container="MP4",
        video_codec="H.264",
        audio_codec="AAC",
        sample_rate="48000",
        channels="Stereo",
        embed_metadata=True,
        embed_thumbnail=False,
        embed_chapters=True,
        notes="Smooth scrubbing in Blender Video Sequence Editor",
        force_reencode=True,
    ),
    DownloadPreset(
        preset_id="creator_flstudio",
        name="FL Studio Audio",
        category="creator",
        mode="audio",
        quality=AUDIO_QUALITIES[0],  # "320 kbps (Best)"
        container="WAV",
        video_codec="Auto",
        audio_codec="PCM",
        sample_rate="48000",
        channels="Stereo",
        embed_metadata=True,
        embed_thumbnail=False,
        embed_chapters=True,
        notes="Uncompressed 48kHz WAV ready for FL Studio timeline",
        force_reencode=True,
    ),
)

BUILTIN_PRESETS: tuple[DownloadPreset, ...] = SMART_PRESETS + CREATOR_PRESETS
_BUILTIN_PRESET_IDS: frozenset[str] = frozenset(p.preset_id for p in BUILTIN_PRESETS)


def is_builtin_preset_id(preset_id: str) -> bool:
    """Return True if *preset_id* belongs to a built-in Smart or Creator preset."""
    return str(preset_id or "").strip() in _BUILTIN_PRESET_IDS


def _coerce_bool(value: Any, default: bool) -> bool:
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


def _clean_str(value: Any, default: str = "") -> str:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else default
    return default


def _slugify_preset_name(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")
    return slug[:32] or "preset"


def _generate_custom_preset_id(name: str) -> str:
    return f"custom_{_slugify_preset_name(name)}_{uuid.uuid4().hex[:6]}"


def _normalize_container(container: Any, mode: PresetMode) -> str:
    raw = _clean_str(container)
    valid = AUDIO_OUTPUT_FORMATS if mode == "audio" else VIDEO_OUTPUT_FORMATS
    lookup = {item.casefold(): item for item in valid}
    if raw.casefold() in lookup:
        return lookup[raw.casefold()]
    return "MP3" if mode == "audio" else "MP4"


def _normalize_quality(quality: Any, mode: PresetMode) -> str:
    raw = _clean_str(quality)
    if mode == "audio":
        lookup = {item.casefold(): item for item in AUDIO_QUALITIES}
        if raw.casefold() in lookup:
            return lookup[raw.casefold()]
        if raw.casefold() in {"best", "best available"}:
            return AUDIO_QUALITIES[0]
        return raw or AUDIO_QUALITIES[0]
    lookup = {item.casefold(): item for item in VIDEO_QUALITIES}
    if raw.casefold() in lookup:
        return lookup[raw.casefold()]
    return raw or VIDEO_QUALITIES[0]


_AUDIO_TRANSCODE_CONTAINERS = frozenset({"MP3", "WAV", "FLAC", "WMA", "AIFF", "ALAC"})


def _preset_requires_reencode(
    *,
    mode: PresetMode,
    container: str,
    video_codec: str,
    video_bitrate: str,
    resolution: str,
    fps: str,
    sample_rate: str,
    channels: str,
    compression: str,
) -> bool:
    """Return True when preset options require transcoding rather than passthrough remux."""
    if mode == "audio":
        if container.upper() in _AUDIO_TRANSCODE_CONTAINERS:
            return True
    else:
        if video_codec != "Auto" or bool(str(video_bitrate or "").strip()):
            return True
        if resolution != "Source" or fps != "Source":
            return True
    if sample_rate != "Source" or channels != "Source" or compression != "Auto":
        return True
    return False


def _normalize_choice(value: Any, choices: Iterable[str], default: str) -> str:
    raw = _clean_str(value)
    lookup = {item.casefold(): item for item in choices}
    if raw.casefold() in lookup:
        return lookup[raw.casefold()]
    return default


def preset_to_dict(preset: DownloadPreset) -> dict[str, Any]:
    """Serialize a DownloadPreset into a plain dict."""
    return preset.to_dict()


def preset_from_dict(
    data: dict[str, Any],
    *,
    force_category: PresetCategory | None = None,
) -> DownloadPreset:
    """Deserialize and validate a dict into a DownloadPreset."""
    if not isinstance(data, dict):
        raise ValueError("Preset payload must be a dictionary.")

    name = _clean_str(data.get("name"))
    if not name:
        raise ValueError("Preset name must be a non-empty string.")

    raw_mode = _clean_str(data.get("mode") or data.get("format"), "video").lower()
    mode: PresetMode = "audio" if raw_mode == "audio" else "video"

    if force_category in _VALID_CATEGORIES:
        category: PresetCategory = force_category
    else:
        raw_cat = _clean_str(data.get("category"), "custom").lower()
        category = raw_cat if raw_cat in _VALID_CATEGORIES else "custom"  # type: ignore[assignment]

    preset_id = _clean_str(data.get("preset_id"))
    if not preset_id:
        preset_id = _generate_custom_preset_id(name)

    container = _normalize_container(data.get("container") or data.get("output_format"), mode)
    quality = _normalize_quality(data.get("quality"), mode)
    video_codec = _normalize_choice(data.get("video_codec"), VIDEO_CODEC_OPTIONS, "Auto")
    audio_codec = _clean_str(data.get("audio_codec"), "Auto")
    video_bitrate = _clean_str(data.get("video_bitrate"), "")
    resolution = _normalize_choice(
        data.get("resolution") if "resolution" in data else data.get("conversion_resolution"),
        VIDEO_RESOLUTION_OPTIONS,
        "Source",
    )
    fps = _normalize_choice(
        data.get("fps") if "fps" in data else data.get("frame_rate"),
        FRAME_RATE_OPTIONS,
        "Source",
    )
    sample_rate = _normalize_choice(data.get("sample_rate"), SAMPLE_RATE_OPTIONS, "Source")
    channels = _normalize_choice(data.get("channels"), CHANNEL_OPTIONS, "Source")
    raw_comp = _clean_str(
        data.get("compression") if "compression" in data else data.get("compression_level"),
        "Auto",
    )
    compression = (
        _normalize_choice(raw_comp, COMPRESSION_OPTIONS, raw_comp)
        if raw_comp.casefold() in {c.casefold() for c in COMPRESSION_OPTIONS}
        else (raw_comp or "Auto")
    )

    force_reencode = (
        _coerce_bool(data.get("force_reencode"), False)
        if "force_reencode" in data
        else _preset_requires_reencode(
            mode=mode,
            container=container,
            video_codec=video_codec,
            video_bitrate=video_bitrate,
            resolution=resolution,
            fps=fps,
            sample_rate=sample_rate,
            channels=channels,
            compression=compression,
        )
    )

    return DownloadPreset(
        preset_id=preset_id,
        name=name,
        category=category,
        mode=mode,
        quality=quality,
        container=container,
        video_codec=video_codec,
        audio_codec=audio_codec,
        video_bitrate=video_bitrate,
        resolution=resolution,
        fps=fps,
        sample_rate=sample_rate,
        channels=channels,
        compression=compression,
        embed_metadata=_coerce_bool(data.get("embed_metadata"), True),
        embed_thumbnail=_coerce_bool(data.get("embed_thumbnail"), False),
        embed_chapters=_coerce_bool(data.get("embed_chapters"), True),
        notes=_clean_str(data.get("notes"), ""),
        force_reencode=force_reencode,
    )


def sanitize_custom_presets(raw_list: Any) -> list[dict[str, Any]]:
    """Validate and normalize a sequence of custom preset dicts (deep-copied)."""
    if not isinstance(raw_list, (list, tuple)):
        return []
    cleaned: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in raw_list:
        raw_item = item.to_dict() if isinstance(item, DownloadPreset) else item
        if not isinstance(raw_item, dict):
            continue
        try:
            preset = preset_from_dict(deepcopy(raw_item), force_category="custom")
        except ValueError:
            continue
        if is_builtin_preset_id(preset.preset_id) or preset.preset_id in seen_ids:
            continue
        seen_ids.add(preset.preset_id)
        cleaned.append(preset.to_dict())
    return cleaned


def list_all_presets(custom_list: Iterable[DownloadPreset | dict[str, Any]] | None = None) -> list[DownloadPreset]:
    """Return all built-in Smart & Creator presets followed by valid custom presets."""
    presets: list[DownloadPreset] = list(BUILTIN_PRESETS)
    if not custom_list:
        return presets
    seen_ids = {p.preset_id for p in presets}
    for item in custom_list:
        raw = item.to_dict() if isinstance(item, DownloadPreset) else item
        if not isinstance(raw, dict):
            continue
        try:
            parsed = preset_from_dict(raw, force_category="custom")
        except ValueError:
            continue
        if parsed.preset_id in seen_ids:
            continue
        seen_ids.add(parsed.preset_id)
        presets.append(parsed)
    return presets


def get_preset_by_id(
    preset_id: str,
    custom_list: Iterable[DownloadPreset | dict[str, Any]] | None = None,
) -> DownloadPreset | None:
    """Look up a built-in or custom preset by *preset_id*."""
    target = _clean_str(preset_id)
    if not target:
        return None
    for preset in list_all_presets(custom_list):
        if preset.preset_id == target:
            return preset
    return None


def apply_preset_to_settings(
    preset: DownloadPreset,
    settings_dict: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a new settings dict updated with all options from *preset*.

    Does not mutate *settings_dict* in place. Clears ``exact_format_id`` so
    manual stream overrides do not mask the selected preset.
    """
    if not isinstance(preset, DownloadPreset):
        raise TypeError("preset must be a DownloadPreset instance.")
    updated = deepcopy(dict(settings_dict or {}))
    effective_force_reencode = bool(
        preset.force_reencode
        or _preset_requires_reencode(
            mode=preset.mode,
            container=preset.container,
            video_codec=preset.video_codec,
            video_bitrate=preset.video_bitrate,
            resolution=preset.resolution,
            fps=preset.fps,
            sample_rate=preset.sample_rate,
            channels=preset.channels,
            compression=preset.compression,
        )
    )
    updated.update({
        "format": preset.mode,
        "quality": preset.quality,
        "output_format": preset.container,
        "force_reencode": effective_force_reencode,
        "video_codec": preset.video_codec,
        "video_bitrate": preset.video_bitrate,
        "conversion_resolution": preset.resolution,
        "frame_rate": preset.fps,
        "sample_rate": preset.sample_rate,
        "channels": preset.channels,
        "compression_level": preset.compression,
        "embed_metadata": bool(preset.embed_metadata),
        "embed_thumbnail": bool(preset.embed_thumbnail),
        "embed_chapters": bool(preset.embed_chapters),
        "exact_format_id": "",
        "active_preset_id": preset.preset_id,
    })
    return updated


def build_preset_from_settings(
    name: str,
    settings_dict: dict[str, Any],
    *,
    preset_id: str = "",
    notes: str = "",
    audio_codec: str = "Auto",
) -> DownloadPreset:
    """Create a custom ``DownloadPreset`` snapshot from a flat settings dictionary."""
    clean_name = _clean_str(name)
    if not clean_name:
        raise ValueError("Preset name cannot be empty.")
    cfg = settings_dict if isinstance(settings_dict, dict) else {}
    resolved_id = _clean_str(preset_id) or _generate_custom_preset_id(clean_name)
    if is_builtin_preset_id(resolved_id):
        raise ValueError(f"Cannot reuse built-in preset id '{resolved_id}'.")

    mode: PresetMode = "audio" if _clean_str(cfg.get("format"), "video").lower() == "audio" else "video"
    quality = _normalize_quality(cfg.get("quality"), mode)
    container = _normalize_container(cfg.get("output_format"), mode)
    video_codec = _normalize_choice(cfg.get("video_codec"), VIDEO_CODEC_OPTIONS, "Auto")
    video_bitrate = _clean_str(cfg.get("video_bitrate"), "")
    resolution = _normalize_choice(cfg.get("conversion_resolution"), VIDEO_RESOLUTION_OPTIONS, "Source")
    fps = _normalize_choice(cfg.get("frame_rate"), FRAME_RATE_OPTIONS, "Source")
    sample_rate = _normalize_choice(cfg.get("sample_rate"), SAMPLE_RATE_OPTIONS, "Source")
    channels = _normalize_choice(cfg.get("channels"), CHANNEL_OPTIONS, "Source")
    compression = _clean_str(cfg.get("compression_level"), "Auto")
    force_reencode = (
        _coerce_bool(cfg.get("force_reencode"), False)
        if "force_reencode" in cfg
        else _preset_requires_reencode(
            mode=mode,
            container=container,
            video_codec=video_codec,
            video_bitrate=video_bitrate,
            resolution=resolution,
            fps=fps,
            sample_rate=sample_rate,
            channels=channels,
            compression=compression,
        )
    )
    return DownloadPreset(
        preset_id=resolved_id,
        name=clean_name,
        category="custom",
        mode=mode,
        quality=quality,
        container=container,
        video_codec=video_codec,
        audio_codec=_clean_str(audio_codec, "Auto"),
        video_bitrate=video_bitrate,
        resolution=resolution,
        fps=fps,
        sample_rate=sample_rate,
        channels=channels,
        compression=compression,
        embed_metadata=_coerce_bool(cfg.get("embed_metadata"), True),
        embed_thumbnail=_coerce_bool(cfg.get("embed_thumbnail"), False),
        embed_chapters=_coerce_bool(cfg.get("embed_chapters"), True),
        notes=_clean_str(notes, ""),
        force_reencode=force_reencode,
    )


def save_custom_preset(
    custom_list: Iterable[DownloadPreset | dict[str, Any]] | None,
    preset: DownloadPreset | dict[str, Any],
) -> list[dict[str, Any]]:
    """Insert or update a custom preset in *custom_list*, returning normalized dicts."""
    raw_preset = preset.to_dict() if isinstance(preset, DownloadPreset) else preset
    if not isinstance(raw_preset, dict):
        raise TypeError("preset must be a DownloadPreset or dict.")
    candidate = preset_from_dict(deepcopy(raw_preset), force_category="custom")
    if is_builtin_preset_id(candidate.preset_id):
        raise ValueError(f"Cannot overwrite built-in preset '{candidate.preset_id}'.")

    existing = sanitize_custom_presets(list(custom_list or []))
    result: list[dict[str, Any]] = []
    replaced = False
    for entry in existing:
        if entry["preset_id"] == candidate.preset_id:
            result.append(candidate.to_dict())
            replaced = True
        else:
            result.append(entry)
    if not replaced:
        result.append(candidate.to_dict())
    return result


def delete_custom_preset(
    custom_list: Iterable[DownloadPreset | dict[str, Any]] | None,
    preset_id: str,
) -> list[dict[str, Any]]:
    """Remove the custom preset matching *preset_id*, returning normalized dicts."""
    target = _clean_str(preset_id)
    if is_builtin_preset_id(target):
        raise ValueError(f"Cannot delete built-in preset '{target}'.")
    existing = sanitize_custom_presets(list(custom_list or []))
    if not target:
        return existing
    return [entry for entry in existing if entry["preset_id"] != target]
