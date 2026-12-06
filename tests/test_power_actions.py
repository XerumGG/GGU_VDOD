"""Offline unit tests for core.power_actions, new settings keys, and core PySide6 isolation."""

from __future__ import annotations

import ast
import os
from pathlib import Path
import subprocess
import sys

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
CORE_DIR = SOURCE_ROOT / "ggu_vdod" / "core"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from ggu_vdod.config import manager as config_manager  # noqa: E402
from ggu_vdod.config import paths as config_paths  # noqa: E402
from ggu_vdod.config import store as config_store  # noqa: E402
from ggu_vdod.core.power_actions import (  # noqa: E402
    POST_QUEUE_ACTIONS,
    build_power_command,
    execute_power_action,
    is_power_transition_action,
    should_trigger_post_queue_action,
)


def _isolate_settings_store(monkeypatch, tmp_path: Path):
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_file = cfg_dir / "config.json"
    hist_file = cfg_dir / "history.json"
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setattr(config_paths, "get_config_dir", lambda: str(cfg_dir))
    monkeypatch.setattr(config_paths, "CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(config_paths, "CONFIG_FILE", str(cfg_file))
    monkeypatch.setattr(config_store, "CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(config_store, "CONFIG_FILE", str(cfg_file))
    monkeypatch.setattr(config_store, "HISTORY_FILE", str(hist_file))
    monkeypatch.setattr(config_manager, "load_config", config_store.load_config)
    monkeypatch.setattr(config_manager, "save_config", config_store.save_config)
    return cfg_dir, cfg_file


def test_core_package_ast_has_zero_pyside6_imports():
    offenders: list[tuple[str, str]] = []
    for py_file in sorted(CORE_DIR.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "PySide6" or alias.name.startswith("PySide6."):
                        offenders.append((py_file.name, alias.name))
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod == "PySide6" or mod.startswith("PySide6."):
                    offenders.append((py_file.name, mod))
    assert offenders == []


def test_power_actions_runtime_import_has_zero_pyside6_modules(tmp_path):
    script = (
        "import sys; "
        f"sys.path.insert(0, {str(SOURCE_ROOT)!r}); "
        "import ggu_vdod.core.power_actions; "
        "loaded = [m for m in sys.modules if m == 'PySide6' or m.startswith('PySide6.')]; "
        "assert not loaded, f'Unexpected PySide6 imports: {loaded}'"
    )
    env = os.environ.copy()
    env["LOCALAPPDATA"] = str(tmp_path)
    res = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"


def test_should_trigger_and_power_transition_predicates():
    assert POST_QUEUE_ACTIONS == ("none", "open_folder", "sleep", "hibernate", "shutdown")

    assert not should_trigger_post_queue_action("none", cancelled=False, completed_count=3)
    assert not should_trigger_post_queue_action("invalid", cancelled=False, completed_count=3)
    assert not should_trigger_post_queue_action("shutdown", cancelled=True, completed_count=3)
    assert not should_trigger_post_queue_action("shutdown", cancelled=False, completed_count=0)
    assert not should_trigger_post_queue_action("open_folder", cancelled=False, completed_count=-1)

    for action in ("open_folder", "sleep", "hibernate", "shutdown"):
        assert should_trigger_post_queue_action(action, cancelled=False, completed_count=1)
        assert should_trigger_post_queue_action(f" {action.upper()} ", cancelled=False, completed_count=2)

    assert not is_power_transition_action("none")
    assert not is_power_transition_action("open_folder")
    assert not is_power_transition_action("unknown")
    assert is_power_transition_action("sleep")
    assert is_power_transition_action("hibernate")
    assert is_power_transition_action("shutdown")


def test_build_power_command_and_mocked_execution(tmp_path):
    assert build_power_command("shutdown") == ["shutdown", "/s", "/t", "0"]
    assert build_power_command("hibernate") == ["shutdown", "/h"]
    assert build_power_command("sleep") == ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"]
    assert build_power_command("open_folder") is None
    assert build_power_command("none") is None
    assert build_power_command("bogus") is None

    ran_cmds: list[list[str]] = []

    def fake_runner(cmd):
        ran_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0)

    assert not execute_power_action("none", runner=fake_runner)
    assert ran_cmds == []

    assert execute_power_action("shutdown", runner=fake_runner)
    assert execute_power_action("hibernate", runner=fake_runner)
    assert execute_power_action("sleep", runner=fake_runner)
    assert ran_cmds == [
        ["shutdown", "/s", "/t", "0"],
        ["shutdown", "/h"],
        ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"],
    ]

    # Non-zero exit code or OSError reports False safely
    assert not execute_power_action("shutdown", runner=lambda cmd: subprocess.CompletedProcess(cmd, 1))

    def broken_runner(_cmd):
        raise OSError("access denied")

    assert not execute_power_action("sleep", runner=broken_runner)

    # open_folder uses folder_opener without executing power commands
    opened: list[str] = []
    out_dir = tmp_path / "downloads"
    out_dir.mkdir()
    assert not execute_power_action("open_folder", folder_path=None, folder_opener=opened.append)
    assert execute_power_action("open_folder", folder_path=out_dir, folder_opener=opened.append)
    assert opened == [str(out_dir)]


def test_settings_manager_validates_concurrency_speed_and_post_queue_keys(monkeypatch, tmp_path):
    _, cfg_file = _isolate_settings_store(monkeypatch, tmp_path)
    mgr = config_manager.SettingsManager()

    assert mgr.get("max_concurrent_downloads") == 3
    assert mgr.get("speed_limit_kbps") == 0
    assert mgr.get("post_queue_action") == "none"

    mgr.update({
        "max_concurrent_downloads": 0,
        "speed_limit_kbps": -500,
        "post_queue_action": "bogus",
    })
    assert mgr.get("max_concurrent_downloads") == 1
    assert mgr.get("speed_limit_kbps") == 0
    assert mgr.get("post_queue_action") == "none"

    mgr.update({
        "max_concurrent_downloads": 99,
        "speed_limit_kbps": 2048,
        "post_queue_action": "  SHUTDOWN ",
    })
    assert mgr.get("max_concurrent_downloads") == 8
    assert mgr.get("speed_limit_kbps") == 2048
    assert mgr.get("post_queue_action") == "shutdown"

    # Booleans and non-ints fall back safely
    mgr.update({
        "max_concurrent_downloads": True,
        "speed_limit_kbps": False,
        "post_queue_action": 123,
    })
    assert mgr.get("max_concurrent_downloads") == 3
    assert mgr.get("speed_limit_kbps") == 0
    assert mgr.get("post_queue_action") == "none"

    mgr.update({"max_concurrent_downloads": "not-an-int", "speed_limit_kbps": "bad"})
    assert mgr.get("max_concurrent_downloads") == 3
    assert mgr.get("speed_limit_kbps") == 0

    mgr.update({"max_concurrent_downloads": 4, "speed_limit_kbps": 1500, "post_queue_action": "open_folder"})
    mgr.save()
    assert cfg_file.exists()

    reloaded = config_manager.SettingsManager()
    assert reloaded.get("max_concurrent_downloads") == 4
    assert reloaded.get("speed_limit_kbps") == 1500
    assert reloaded.get("post_queue_action") == "open_folder"
