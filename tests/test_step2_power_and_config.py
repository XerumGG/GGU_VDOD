"""Tests for Step 2 backend infrastructure: SleepInhibitor, tray/power settings, and CLI/Qt --minimized."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))


# ---------------------------------------------------------------------------
# 1. SleepInhibitor tests
# ---------------------------------------------------------------------------


def _patch_win32_exec_state(monkeypatch, mock_fn):
    import ggu_vdod.services.power as power_mod

    monkeypatch.setattr(power_mod.sys, "platform", "win32")
    fake_kernel32 = SimpleNamespace(SetThreadExecutionState=mock_fn)
    fake_windll = SimpleNamespace(kernel32=fake_kernel32)
    monkeypatch.setattr(power_mod.ctypes, "windll", fake_windll, raising=False)
    return power_mod


def test_sleep_inhibitor_windows_acquire_nested_release_and_release_all(monkeypatch):
    from ggu_vdod.services.power import (
        ES_CONTINUOUS,
        ES_SYSTEM_REQUIRED,
        SleepInhibitor,
    )

    calls: list[int] = []

    def fake_set_state(flags: int) -> int:
        calls.append(flags)
        return ES_CONTINUOUS

    _patch_win32_exec_state(monkeypatch, fake_set_state)

    inhibitor = SleepInhibitor()
    assert inhibitor.is_active is False
    assert inhibitor.active_reasons == ()
    assert inhibitor.release() is False
    assert calls == []

    # 0 -> >0 activates Windows sleep inhibition once
    assert inhibitor.acquire("job-1") is True
    assert inhibitor.is_active is True
    assert inhibitor.active_reasons == ("job-1",)
    assert calls == [ES_CONTINUOUS | ES_SYSTEM_REQUIRED]

    # Nested same-reason and distinct-reason acquires do not re-trigger OS call
    assert inhibitor.acquire("job-1") is True
    assert inhibitor.acquire("job-2") is True
    assert inhibitor.active_reasons == ("job-1", "job-2")
    assert calls == [ES_CONTINUOUS | ES_SYSTEM_REQUIRED]

    # Releasing one nested ref of job-1 keeps inhibition active
    assert inhibitor.release("job-1") is True
    assert inhibitor.is_active is True
    assert inhibitor.active_reasons == ("job-1", "job-2")
    assert calls == [ES_CONTINUOUS | ES_SYSTEM_REQUIRED]

    # Releasing missing reason is a safe no-op
    assert inhibitor.release("does-not-exist") is False
    assert calls == [ES_CONTINUOUS | ES_SYSTEM_REQUIRED]

    # Releasing remaining job-1 keeps job-2 active
    assert inhibitor.release("job-1") is True
    assert inhibitor.is_active is True
    assert inhibitor.active_reasons == ("job-2",)
    assert calls == [ES_CONTINUOUS | ES_SYSTEM_REQUIRED]

    # Releasing last reason via release(None) drops count to 0 -> resets ES_CONTINUOUS
    assert inhibitor.release() is True
    assert inhibitor.is_active is False
    assert inhibitor.active_reasons == ()
    assert calls == [ES_CONTINUOUS | ES_SYSTEM_REQUIRED, ES_CONTINUOUS]

    # Extra release / release_all is idempotent
    assert inhibitor.release() is False
    inhibitor.release_all()
    assert calls == [ES_CONTINUOUS | ES_SYSTEM_REQUIRED, ES_CONTINUOUS]

    # release_all resets multiple active reasons with a single OS call
    assert inhibitor.acquire("a") is True
    assert inhibitor.acquire("b") is True
    inhibitor.release_all()
    assert inhibitor.is_active is False
    assert inhibitor.active_reasons == ()
    assert calls == [
        ES_CONTINUOUS | ES_SYSTEM_REQUIRED,
        ES_CONTINUOUS,
        ES_CONTINUOUS | ES_SYSTEM_REQUIRED,
        ES_CONTINUOUS,
    ]
    inhibitor.close()


def test_sleep_inhibitor_context_manager_and_no_leak_on_exception(monkeypatch):
    from ggu_vdod.services.power import (
        ES_CONTINUOUS,
        ES_SYSTEM_REQUIRED,
        SleepInhibitor,
    )

    calls: list[int] = []
    _patch_win32_exec_state(monkeypatch, lambda flags: calls.append(flags) or ES_CONTINUOUS)

    inhibitor = SleepInhibitor()
    with inhibitor.inhibit("download-batch"):
        assert inhibitor.is_active is True
        assert inhibitor.active_reasons == ("download-batch",)
    assert inhibitor.is_active is False
    assert calls == [ES_CONTINUOUS | ES_SYSTEM_REQUIRED, ES_CONTINUOUS]

    with pytest.raises(RuntimeError, match="boom"):
        with inhibitor.inhibit("convert-batch"):
            assert inhibitor.is_active is True
            raise RuntimeError("boom")

    assert inhibitor.is_active is False
    assert inhibitor.active_reasons == ()
    assert calls == [
        ES_CONTINUOUS | ES_SYSTEM_REQUIRED,
        ES_CONTINUOUS,
        ES_CONTINUOUS | ES_SYSTEM_REQUIRED,
        ES_CONTINUOUS,
    ]


def test_sleep_inhibitor_windows_error_tolerance(monkeypatch, caplog):
    from ggu_vdod.services.power import ES_CONTINUOUS, SleepInhibitor

    # Case 1: SetThreadExecutionState returns 0 -> logs warning, returns False, never raises
    zero_mock = MagicMock(return_value=0)
    _patch_win32_exec_state(monkeypatch, zero_mock)

    inhibitor = SleepInhibitor()
    with caplog.at_level(logging.WARNING):
        assert inhibitor.acquire("dl") is False
    assert inhibitor.is_active is False
    assert zero_mock.call_count == 1
    assert any("returned 0" in rec.message for rec in caplog.records)

    # Case 2: SetThreadExecutionState raises OSError -> logs warning, never raises
    err_mock = MagicMock(side_effect=OSError("win32 failure"))
    _patch_win32_exec_state(monkeypatch, err_mock)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        with inhibitor.inhibit("dl") as acquired:
            assert acquired is False
    assert inhibitor.is_active is False
    assert any("failed" in rec.message for rec in caplog.records)

    # Case 3: Failure on release still clears internal state so it never gets stuck
    state = {"count": 0}

    def fail_on_second(flags: int) -> int:
        state["count"] += 1
        if state["count"] == 1:
            return ES_CONTINUOUS
        return 0

    _patch_win32_exec_state(monkeypatch, fail_on_second)
    assert inhibitor.acquire("dl") is True
    assert inhibitor.is_active is True
    assert inhibitor.release("dl") is False
    assert inhibitor.is_active is False


def test_sleep_inhibitor_macos_and_linux(monkeypatch):
    import ggu_vdod.services.power as power_mod
    from ggu_vdod.services.power import SleepInhibitor

    # macOS: spawns caffeinate -i -w <pid> and terminates cleanly on 0
    fake_proc = MagicMock()
    fake_proc.poll.return_value = None
    popen_mock = MagicMock(return_value=fake_proc)
    monkeypatch.setattr(power_mod.sys, "platform", "darwin")
    monkeypatch.setattr(power_mod.subprocess, "Popen", popen_mock)

    mac_inh = SleepInhibitor()
    assert mac_inh.acquire("mac-dl") is True
    popen_mock.assert_called_once_with(
        ["caffeinate", "-i", "-w", str(os.getpid())],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    assert mac_inh.acquire("mac-dl-2") is True
    assert popen_mock.call_count == 1
    assert mac_inh.release("mac-dl") is True
    fake_proc.terminate.assert_not_called()
    assert mac_inh.release("mac-dl-2") is True
    fake_proc.terminate.assert_called_once_with()
    fake_proc.wait.assert_called_once()

    # macOS missing caffeinate binary swallows OSError
    monkeypatch.setattr(
        power_mod.subprocess,
        "Popen",
        MagicMock(side_effect=FileNotFoundError("caffeinate not found")),
    )
    mac_missing = SleepInhibitor()
    assert mac_missing.acquire("mac-dl") is False
    assert mac_missing.is_active is False

    # Linux/other: safe no-op
    monkeypatch.setattr(power_mod.sys, "platform", "linux")
    linux_inh = SleepInhibitor()
    with linux_inh.inhibit("linux-dl") as acquired:
        assert acquired is True
        assert linux_inh.is_active is True
    assert linux_inh.is_active is False


def test_sleep_inhibitor_thread_safety(monkeypatch):
    from ggu_vdod.services.power import (
        ES_CONTINUOUS,
        ES_SYSTEM_REQUIRED,
        SleepInhibitor,
    )

    calls: list[int] = []
    call_lock = threading.Lock()

    def thread_safe_set_state(flags: int) -> int:
        with call_lock:
            calls.append(flags)
        return ES_CONTINUOUS

    _patch_win32_exec_state(monkeypatch, thread_safe_set_state)

    inhibitor = SleepInhibitor()
    errors: list[Exception] = []

    def worker(idx: int) -> None:
        try:
            for round_idx in range(25):
                with inhibitor.inhibit(f"worker-{idx}-{round_idx}"):
                    assert inhibitor.is_active is True
        except Exception as exc:  # pragma: no cover - failure path
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert not errors
    assert inhibitor.is_active is False
    assert inhibitor.active_reasons == ()
    assert calls.count(ES_CONTINUOUS | ES_SYSTEM_REQUIRED) == calls.count(ES_CONTINUOUS)
    assert len(calls) >= 2


# ---------------------------------------------------------------------------
# 2. SettingsManager tray & sleep defaults / coercion / isolated persistence
# ---------------------------------------------------------------------------


@pytest.fixture
def isolated_config_dir(tmp_path):
    from ggu_vdod.config import paths, store

    cfg_dir = tmp_path / "isolated_cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    prev_config_dir = getattr(paths, "_ACTIVE_CONFIG_DIR", None)
    prev_profile = paths.get_active_profile()
    prev_store_dir = store.CONFIG_DIR
    prev_store_file = store.CONFIG_FILE

    paths.set_active_profile(None)
    paths.set_active_config_dir(str(cfg_dir))
    store.CONFIG_DIR = str(cfg_dir)
    store.CONFIG_FILE = str(cfg_dir / "config.json")
    try:
        assert Path(paths.get_config_dir()).resolve() == cfg_dir.resolve()
        yield cfg_dir
    finally:
        store.CONFIG_DIR = prev_store_dir
        store.CONFIG_FILE = prev_store_file
        paths.set_active_config_dir(prev_config_dir)
        paths.set_active_profile(prev_profile or None)


def test_settings_manager_step2_defaults_bool_coercion_and_persistence(isolated_config_dir):
    from ggu_vdod.config.manager import SettingsManager, default_settings

    defaults = default_settings()
    assert defaults["minimize_to_tray"] is False
    assert defaults["tray_notifications"] is True
    assert defaults["prevent_sleep"] is True

    cfg_file = isolated_config_dir / "config.json"
    cfg_file.write_text(
        json.dumps({
            "minimize_to_tray": "yes",
            "tray_notifications": "0",
            "prevent_sleep": "off",
        }),
        encoding="utf-8",
    )

    mgr = SettingsManager()
    assert mgr.get("minimize_to_tray") is True
    assert mgr.get("tray_notifications") is False
    assert mgr.get("prevent_sleep") is False

    mgr.update({
        "minimize_to_tray": "false",
        "tray_notifications": 1,
        "prevent_sleep": "true",
    })
    mgr.save()

    persisted = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert persisted["minimize_to_tray"] is False
    assert persisted["tray_notifications"] is True
    assert persisted["prevent_sleep"] is True

    reloaded = SettingsManager()
    assert reloaded.get("minimize_to_tray") is False
    assert reloaded.get("tray_notifications") is True
    assert reloaded.get("prevent_sleep") is True


# ---------------------------------------------------------------------------
# 3. CLI --minimized / --tray & run_qt_application behavior
# ---------------------------------------------------------------------------


def test_cli_parser_minimized_and_tray_alias():
    from ggu_vdod.app import build_cli_parser, parse_cli_args

    parser = build_cli_parser()
    ns_default = parser.parse_args([])
    assert ns_default.minimized is False

    ns_min, unknown_min = parse_cli_args(["--minimized", "--profile", "work", "https://example.com/1"])
    assert ns_min.minimized is True
    assert ns_min.profile == "work"
    assert ns_min.urls == ["https://example.com/1"]
    assert unknown_min == []

    ns_tray, unknown_tray = parse_cli_args(["--tray", "--multi-instance"])
    assert ns_tray.minimized is True
    assert ns_tray.multi_instance is True
    assert unknown_tray == []

    # Parsing CLI flags must remain headless (no PySide6 import).
    script = (
        "import sys; "
        f"sys.path.insert(0, {str(SOURCE_ROOT)!r}); "
        "from ggu_vdod.app import parse_cli_args; "
        "ns, _ = parse_cli_args(['--tray']); "
        "assert ns.minimized is True; "
        "loaded = [m for m in sys.modules if m == 'PySide6' or m.startswith('PySide6.')]; "
        "assert not loaded, f'Unexpected PySide6 import: {loaded}'"
    )
    res = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"


def test_run_qt_application_minimized_and_fallbacks(tmp_path, isolated_config_dir):
    from ggu_vdod.ui.qt import application as app_mod

    qt_app = app_mod.create_qt_application([])
    cfg_dir = str(isolated_config_dir)

    # 1. Primary window with start_minimized_to_tray()
    class WinWithStartMinimized:
        def __init__(self):
            self.calls = []
            self.enqueue_external_urls = MagicMock()
            self.bring_to_front = MagicMock()

        def start_minimized_to_tray(self):
            self.calls.append("start_minimized_to_tray")

        def show(self):
            self.calls.append("show")

    win1 = WinWithStartMinimized()
    with (
        patch("ggu_vdod.ui.qt.main_window.QtMainWindow", return_value=win1),
        patch.object(qt_app, "exec", return_value=0),
    ):
        rc1 = app_mod.run_qt_application(["--config-dir", cfg_dir, "--multi-instance", "--minimized"])
    assert rc1 == 0
    assert win1.calls == ["start_minimized_to_tray"]

    # 2. Fallback to hide_to_tray(show_message=False) via --tray alias when can_hide_to_tray() is True
    class WinWithCanHideToTray:
        def __init__(self):
            self.calls = []
            self.enqueue_external_urls = MagicMock()
            self.bring_to_front = MagicMock()

        def can_hide_to_tray(self):
            return True

        def hide_to_tray(self, *, show_message=True):
            self.calls.append(("hide_to_tray", show_message))

        def showMinimized(self):
            self.calls.append("showMinimized")

        def show(self):
            self.calls.append("show")

    win2 = WinWithCanHideToTray()
    with (
        patch("ggu_vdod.ui.qt.main_window.QtMainWindow", return_value=win2),
        patch.object(qt_app, "exec", return_value=0),
    ):
        rc2 = app_mod.run_qt_application(["--config-dir", cfg_dir, "--multi-instance", "--tray"])
    assert rc2 == 0
    assert win2.calls == [("hide_to_tray", False)]

    # 3. Fallback to showMinimized() when tray hiding is unavailable
    class WinWithoutTray:
        def __init__(self):
            self.calls = []
            self.enqueue_external_urls = MagicMock()
            self.bring_to_front = MagicMock()

        def can_hide_to_tray(self):
            return False

        def hide_to_tray(self, *, show_message=True):
            self.calls.append(("hide_to_tray", show_message))

        def showMinimized(self):
            self.calls.append("showMinimized")

        def show(self):
            self.calls.append("show")

    win3 = WinWithoutTray()
    with (
        patch("ggu_vdod.ui.qt.main_window.QtMainWindow", return_value=win3),
        patch.object(qt_app, "exec", return_value=0),
    ):
        rc3 = app_mod.run_qt_application(["--config-dir", cfg_dir, "--multi-instance", "--minimized"])
    assert rc3 == 0
    assert win3.calls == ["showMinimized"]

    # 4. Normal launch without --minimized calls show()
    win4 = WinWithStartMinimized()
    with (
        patch("ggu_vdod.ui.qt.main_window.QtMainWindow", return_value=win4),
        patch.object(qt_app, "exec", return_value=0),
    ):
        rc4 = app_mod.run_qt_application(["--config-dir", cfg_dir, "--multi-instance"])
    assert rc4 == 0
    assert win4.calls == ["show"]


def test_apply_initial_window_icon_handles_available_and_missing_icons():
    from PySide6.QtGui import QIcon, QPixmap
    from ggu_vdod.ui.qt import application as app_mod

    fake_app = MagicMock()
    pix = QPixmap(16, 16)
    pix.fill()
    real_icon = QIcon(pix)

    fake_icons_mod = SimpleNamespace(app_window_icon=lambda: real_icon)
    with patch.dict(sys.modules, {"ggu_vdod.ui.qt.icons": fake_icons_mod}):
        app_mod._apply_initial_window_icon(fake_app)
    fake_app.setWindowIcon.assert_called_once_with(real_icon)

    # Error inside app_window_icon() must never crash startup
    fake_app2 = MagicMock()
    broken_icons_mod = SimpleNamespace(app_window_icon=MagicMock(side_effect=RuntimeError("icon error")))
    with patch.dict(sys.modules, {"ggu_vdod.ui.qt.icons": broken_icons_mod}):
        app_mod._apply_initial_window_icon(fake_app2)
    fake_app2.setWindowIcon.assert_not_called()
