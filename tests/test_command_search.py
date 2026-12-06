"""Offline unit tests for core.command_search."""

import ast
from pathlib import Path
import sys

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from ggu_vdod.core.command_search import CommandItem, search_commands  # noqa: E402


SAMPLE_COMMANDS = [
    CommandItem(
        command_id="open_settings",
        title="Open Settings",
        category="Application",
        keywords=("preferences", "config", "options"),
        shortcut="Ctrl+,",
    ),
    CommandItem(
        command_id="start_download",
        title="Start Download",
        category="Queue",
        keywords=("run", "fetch", "go"),
        shortcut="Ctrl+Return",
    ),
    CommandItem(
        command_id="pause_download",
        title="Pause Download",
        category="Queue",
        keywords=("hold", "wait"),
    ),
    CommandItem(
        command_id="audio_mp3",
        title="Audio Mode",
        category="Format",
        keywords=("mp3", "music", "extract"),
        payload="audio",
    ),
    CommandItem(
        command_id="playlist_picker",
        title="Open Playlist Picker",
        category="Playlist",
        keywords=("batch", "shorts", "select"),
    ),
    CommandItem(
        command_id="toggle_theme",
        title="Switch Theme",
        category="Appearance",
        keywords=("dark", "light", "colors"),
    ),
]


def test_command_item_defaults_and_frozen():
    item = CommandItem(command_id="id1", title="Test", category="General")
    assert item.keywords == ()
    assert item.shortcut == ""
    assert item.payload == ""
    with pytest.raises(AttributeError):
        item.title = "Changed"  # type: ignore[misc]


def test_empty_query_returns_commands_in_order_up_to_limit():
    assert search_commands("", SAMPLE_COMMANDS) == SAMPLE_COMMANDS
    assert search_commands("   ", SAMPLE_COMMANDS, limit=3) == SAMPLE_COMMANDS[:3]
    assert search_commands("settings", SAMPLE_COMMANDS, limit=0) == []


def test_prefix_substring_and_word_prefix_ranking():
    commands = [
        CommandItem("sub", "My Download Helper", "Tools"),
        CommandItem("word", "Pause Download", "Queue"),
        CommandItem("prefix", "Download Now", "Queue"),
        CommandItem("exact", "Download", "Queue"),
    ]
    results = search_commands("download", commands)
    assert [c.command_id for c in results] == ["exact", "prefix", "word", "sub"]


def test_keyword_and_category_matching():
    by_kw = search_commands("mp3", SAMPLE_COMMANDS)
    assert by_kw and by_kw[0].command_id == "audio_mp3"

    by_cat = search_commands("appearance", SAMPLE_COMMANDS)
    assert by_cat and by_cat[0].command_id == "toggle_theme"


def test_ordered_fuzzy_subsequence_and_multi_token_matching():
    # Ordered fuzzy match ("opset" -> "Open Settings")
    fuzzy_res = search_commands("opset", SAMPLE_COMMANDS)
    assert fuzzy_res and fuzzy_res[0].command_id == "open_settings"

    # Multi-token across category and keywords ("appearance dark")
    multi_res = search_commands("appearance dark", SAMPLE_COMMANDS)
    assert multi_res and multi_res[0].command_id == "toggle_theme"

    # Unmatched query returns empty list
    assert search_commands("zzzzqqqq", SAMPLE_COMMANDS) == []


def test_command_search_has_zero_pyside6_imports():
    target = SOURCE_ROOT / "ggu_vdod" / "core" / "command_search.py"
    tree = ast.parse(target.read_text(encoding="utf-8"), filename=str(target))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("PySide6")
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("PySide6")
