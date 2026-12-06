"""Offline unit tests for core preset registry, custom CRUD, and SettingsManager integration."""

from __future__ import annotations

import ast
import json
from pathlib import Path
import sys

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))


def _isolate_store(monkeypatch, tmp_path):
    from ggu_vdod.config import manager, paths, store

    local_appdata = tmp_path / "localappdata"
    cfg_dir = local_appdata / "GGU_VDOD"
    cfg_file = cfg_dir / "config.json"
    hist_file = cfg_dir / "history.json"
    monkeypatch.setenv("LOCALAPPDATA", str(local_appdata))
    monkeypatch.setattr(paths, "get_config_dir", lambda: str(cfg_dir))
    monkeypatch.setattr(paths, "CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(paths, "CONFIG_FILE", str(cfg_file))
    monkeypatch.setattr(store, "CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(store, "CONFIG_FILE", str(cfg_file))
    monkeypatch.setattr(store, "HISTORY_FILE", str(hist_file))
    monkeypatch.setattr(manager, "load_config", store.load_config)
    monkeypatch.setattr(manager, "save_config", store.save_config)
    return cfg_dir, cfg_file, hist_file


def test_zero_pyside6_imports_in_core_package():
    core_dir = SOURCE_ROOT / "ggu_vdod" / "core"
    for py_file in sorted(core_dir.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("PySide6"), f"PySide6 import found in {py_file}"
            elif isinstance(node, ast.ImportFrom):
                module_name = node.module or ""
                assert not module_name.startswith("PySide6"), f"PySide6 import found in {py_file}"


def test_builtin_smart_and_creator_presets_catalog():
    from ggu_vdod.core.constants import (
        AUDIO_OUTPUT_FORMATS,
        AUDIO_QUALITIES,
        CHANNEL_OPTIONS,
        SAMPLE_RATE_OPTIONS,
        VIDEO_CODEC_OPTIONS,
        VIDEO_OUTPUT_FORMATS,
        VIDEO_QUALITIES,
    )
    from ggu_vdod.core.presets import (
        BUILTIN_PRESETS,
        CREATOR_PRESETS,
        SMART_PRESETS,
        DownloadPreset,
        list_all_presets,
    )

    assert len(SMART_PRESETS) == 6
    assert len(CREATOR_PRESETS) == 5
    assert len(BUILTIN_PRESETS) == 11
    assert list_all_presets() == list(BUILTIN_PRESETS)

    smart_by_id = {p.preset_id: p for p in SMART_PRESETS}
    assert set(smart_by_id) == {
        "smart_best_mp4",
        "smart_small",
        "smart_mp3",
        "smart_archive",
        "smart_mobile",
        "smart_editing",
    }

    creator_by_id = {p.preset_id: p for p in CREATOR_PRESETS}
    assert set(creator_by_id) == {
        "creator_premiere",
        "creator_davinci",
        "creator_unreal",
        "creator_blender",
        "creator_flstudio",
    }

    # Check key properties of Smart Presets
    assert smart_by_id["smart_best_mp4"].mode == "video"
    assert smart_by_id["smart_best_mp4"].container == "MP4"
    assert smart_by_id["smart_best_mp4"].quality == "Best available"
    assert smart_by_id["smart_best_mp4"].embed_metadata is True
    assert smart_by_id["smart_best_mp4"].embed_chapters is True

    assert smart_by_id["smart_small"].quality == "720p"
    assert smart_by_id["smart_small"].video_codec == "H.264"
    assert smart_by_id["smart_small"].compression == "Small Size"

    assert smart_by_id["smart_mp3"].mode == "audio"
    assert smart_by_id["smart_mp3"].container == "MP3"
    assert smart_by_id["smart_mp3"].embed_metadata is True
    assert smart_by_id["smart_mp3"].embed_thumbnail is True

    assert smart_by_id["smart_archive"].container == "MKV"
    assert smart_by_id["smart_archive"].embed_metadata is True
    assert smart_by_id["smart_archive"].embed_thumbnail is True
    assert smart_by_id["smart_archive"].embed_chapters is True

    assert smart_by_id["smart_mobile"].quality == "1080p"
    assert smart_by_id["smart_mobile"].video_codec == "H.264"
    assert smart_by_id["smart_mobile"].channels == "Stereo"
    assert "yuv420p" in smart_by_id["smart_mobile"].notes.lower()

    assert smart_by_id["smart_editing"].video_codec == "H.264"
    assert smart_by_id["smart_editing"].sample_rate == "48000"
    assert smart_by_id["smart_editing"].channels == "Stereo"

    # Check key properties of Creator Presets
    assert creator_by_id["creator_premiere"].container == "MP4"
    assert creator_by_id["creator_premiere"].video_codec == "H.264"
    assert creator_by_id["creator_premiere"].sample_rate == "48000"
    assert creator_by_id["creator_premiere"].channels == "Stereo"

    assert creator_by_id["creator_davinci"].video_codec == "H.264"
    assert creator_by_id["creator_davinci"].sample_rate == "48000"
    assert "resolve" in creator_by_id["creator_davinci"].notes.lower()

    assert creator_by_id["creator_unreal"].container == "MP4"
    assert creator_by_id["creator_blender"].container == "MP4"

    assert creator_by_id["creator_flstudio"].mode == "audio"
    assert creator_by_id["creator_flstudio"].container == "WAV"
    assert creator_by_id["creator_flstudio"].sample_rate == "48000"
    assert creator_by_id["creator_flstudio"].channels == "Stereo"

    # Every preset must align with constants.py options
    for preset in BUILTIN_PRESETS:
        assert isinstance(preset, DownloadPreset)
        assert preset.video_codec in VIDEO_CODEC_OPTIONS
        assert preset.sample_rate in SAMPLE_RATE_OPTIONS
        assert preset.channels in CHANNEL_OPTIONS
        if preset.mode == "video":
            assert preset.quality in VIDEO_QUALITIES
            assert preset.container in VIDEO_OUTPUT_FORMATS
        else:
            assert preset.quality in AUDIO_QUALITIES
            assert preset.container in AUDIO_OUTPUT_FORMATS


def test_apply_preset_and_custom_crud_helpers():
    from ggu_vdod.core.presets import (
        apply_preset_to_settings,
        build_preset_from_settings,
        delete_custom_preset,
        get_preset_by_id,
        list_all_presets,
        preset_from_dict,
        preset_to_dict,
        save_custom_preset,
    )

    base = {
        "format": "video",
        "quality": "Best available",
        "output_format": "MP4",
        "exact_format_id": "137+140",
        "proxy": "http://127.0.0.1:8888",
    }
    mp3_preset = get_preset_by_id("smart_mp3")
    assert mp3_preset is not None

    applied = apply_preset_to_settings(mp3_preset, base)
    # Input dictionary is not mutated
    assert base["format"] == "video"
    assert base["exact_format_id"] == "137+140"

    assert applied["format"] == "audio"
    assert applied["output_format"] == "MP3"
    assert applied["quality"] == "320 kbps (Best)"
    assert applied["embed_metadata"] is True
    assert applied["embed_thumbnail"] is True
    assert applied["exact_format_id"] == ""
    assert applied["active_preset_id"] == "smart_mp3"
    # Non-preset settings are preserved
    assert applied["proxy"] == "http://127.0.0.1:8888"

    custom = build_preset_from_settings(
        "My Podcast",
        {
            "format": "audio",
            "quality": "192 kbps",
            "output_format": "M4A",
            "sample_rate": "44100",
            "channels": "Mono",
            "embed_metadata": True,
            "embed_thumbnail": True,
            "embed_chapters": False,
        },
        notes="Voice podcast export",
    )
    assert custom.category == "custom"
    assert custom.preset_id.startswith("custom_my_podcast_")

    roundtrip = preset_from_dict(preset_to_dict(custom))
    assert roundtrip == custom

    custom_list = save_custom_preset([], custom)
    assert len(custom_list) == 1
    assert len(list_all_presets(custom_list)) == 12
    assert get_preset_by_id(custom.preset_id, custom_list) == custom

    # Update existing custom preset in place by preset_id
    updated_custom = build_preset_from_settings(
        "My Podcast HD",
        {
            "format": "audio",
            "quality": "320 kbps (Best)",
            "output_format": "M4A",
            "sample_rate": "48000",
            "channels": "Stereo",
        },
        preset_id=custom.preset_id,
    )
    custom_list = save_custom_preset(custom_list, updated_custom)
    assert len(custom_list) == 1
    assert get_preset_by_id(custom.preset_id, custom_list).name == "My Podcast HD"

    # Built-ins cannot be overwritten or deleted
    with pytest.raises(ValueError):
        save_custom_preset(custom_list, {**preset_to_dict(custom), "preset_id": "smart_mp3"})
    with pytest.raises(ValueError):
        delete_custom_preset(custom_list, "smart_mp3")

    after_delete = delete_custom_preset(custom_list, custom.preset_id)
    assert after_delete == []


def test_settings_manager_custom_presets_roundtrip_and_sanitization(monkeypatch, tmp_path):
    from ggu_vdod.config.manager import SettingsManager, default_settings
    from ggu_vdod.core.presets import build_preset_from_settings, save_custom_preset

    cfg_dir, cfg_file, _ = _isolate_store(monkeypatch, tmp_path)

    defaults = default_settings()
    assert defaults["custom_presets"] == []
    assert defaults["active_preset_id"] == ""

    mgr = SettingsManager()
    assert mgr.get("custom_presets") == []
    assert mgr.get("active_preset_id") == ""

    custom = build_preset_from_settings(
        "Client Delivery",
        {
            "format": "video",
            "quality": "1080p",
            "output_format": "MOV",
            "video_codec": "H.264",
            "sample_rate": "48000",
            "channels": "Stereo",
        },
    )
    stored_list = save_custom_preset([], custom)
    mgr.update({
        "custom_presets": stored_list,
        "active_preset_id": custom.preset_id,
    })
    mgr.save()

    assert cfg_file.exists()
    reloaded = SettingsManager()
    assert reloaded.get("active_preset_id") == custom.preset_id
    loaded_presets = reloaded.get("custom_presets")
    assert len(loaded_presets) == 1
    assert loaded_presets[0]["preset_id"] == custom.preset_id
    assert loaded_presets[0]["category"] == "custom"

    # Mutating returned snapshot/get list must not mutate SettingsManager internal state
    loaded_presets[0]["name"] = "MUTATED"
    assert reloaded.get("custom_presets")[0]["name"] == "Client Delivery"
    snap = reloaded.snapshot()
    snap["custom_presets"][0]["name"] = "MUTATED_SNAPSHOT"
    assert reloaded.get("custom_presets")[0]["name"] == "Client Delivery"

    # Corrupt payloads on disk are sanitized safely
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text(
        json.dumps({
            "active_preset_id": 12345,
            "custom_presets": [
                "not-a-dict",
                {"name": ""},
                {"preset_id": "smart_mp3", "name": "Spoofed Builtin", "category": "smart"},
                {
                    "preset_id": "custom_valid_1",
                    "name": "Valid Custom",
                    "category": "smart",  # forced to custom
                    "mode": "video",
                    "quality": "1080p",
                    "container": "MP4",
                },
            ],
        }),
        encoding="utf-8",
    )
    sanitized = SettingsManager()
    assert sanitized.get("active_preset_id") == ""
    assert len(sanitized.get("custom_presets")) == 1
    assert sanitized.get("custom_presets")[0]["preset_id"] == "custom_valid_1"
    assert sanitized.get("custom_presets")[0]["category"] == "custom"
