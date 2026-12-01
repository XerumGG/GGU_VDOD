"""Tests for Step 1C: CLI profile parsing, single-instance IPC, window front/enqueue, and PID cleanup."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from unittest.mock import MagicMock, patch
import uuid

import pytest


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))


@pytest.fixture
def qt_app():
    from ggu_vdod.ui.qt.application import create_qt_application

    return create_qt_application([])


@pytest.fixture
def isolated_profile_env(tmp_path):
    """Isolate config/history/profiles under tmp_path and reset profile state afterward."""
    from ggu_vdod.config import manager, paths, store

    app_data_root = tmp_path / "localappdata"
    app_data_root.mkdir(parents=True, exist_ok=True)
    cfg_dir = str(app_data_root / "GGU_VDOD")
    cfg_file = os.path.join(cfg_dir, "config.json")
    hist_file = os.path.join(cfg_dir, "history.json")

    prev_profile = paths.get_active_profile() if hasattr(paths, "get_active_profile") else ""
    prev_config_dir = getattr(paths, "_ACTIVE_CONFIG_DIR", None)

    try:
        with patch.dict(
            os.environ,
            {
                "LOCALAPPDATA": str(app_data_root),
                "XDG_CONFIG_HOME": str(app_data_root),
            },
        ), patch.object(paths, "CONFIG_DIR", cfg_dir), patch.object(
            paths, "CONFIG_FILE", cfg_file
        ), patch.object(
            store, "CONFIG_DIR", cfg_dir
        ), patch.object(
            store, "CONFIG_FILE", cfg_file
        ), patch.object(
            store, "HISTORY_FILE", hist_file
        ):
            isolated_mgr = manager.SettingsManager()
            with patch.object(manager, "settings_manager", isolated_mgr), patch(
                "ggu_vdod.ui.qt.main_window.settings_manager", isolated_mgr
            ):
                yield app_data_root
    finally:
        if hasattr(paths, "set_active_config_dir"):
            paths.set_active_config_dir(prev_config_dir)
        if hasattr(paths, "set_active_profile"):
            paths.set_active_profile(prev_profile or None)


def _unique_socket_name(prefix: str = "ggu-test") -> str:
    return f"{prefix}-{os.getpid()}-{uuid.uuid4().hex[:12]}"


def test_cli_arg_parsing_and_headless_import():
    from ggu_vdod.app import parse_cli_args

    parsed, unknown = parse_cli_args([
        "--profile",
        "work",
        "--multi-instance",
        "--custom-qt-flag=1",
        "https://example.com/a",
        "https://example.com/b",
    ])
    assert parsed.profile == "work"
    assert parsed.config_dir is None
    assert parsed.multi_instance is True
    assert parsed.urls == ["https://example.com/a", "https://example.com/b"]
    assert unknown == ["--custom-qt-flag=1"]

    parsed_dir, unknown_dir = parse_cli_args(["--config-dir", "D:/custom/cfg"])
    assert parsed_dir.config_dir == "D:/custom/cfg"
    assert parsed_dir.profile is None
    assert parsed_dir.multi_instance is False
    assert parsed_dir.urls == []
    assert unknown_dir == []

    # Importing ggu_vdod.app and parsing CLI flags must remain headless (no PySide6).
    script = (
        "import sys; "
        f"sys.path.insert(0, {str(SOURCE_ROOT)!r}); "
        "from ggu_vdod.app import parse_cli_args; "
        "ns, _ = parse_cli_args(['--profile', 'work', 'https://example.com/v']); "
        "assert ns.profile == 'work'; "
        "loaded = [m for m in sys.modules if m == 'PySide6' or m.startswith('PySide6.')]; "
        "assert not loaded, f'Unexpected PySide6 import: {loaded}'"
    )
    res = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"


def test_app_main_applies_profile_before_settings_manager_loads(tmp_path):
    app_data = tmp_path / "appdata"
    app_data.mkdir()
    script = (
        "import os, sys; "
        f"sys.path.insert(0, {str(SOURCE_ROOT)!r}); "
        "os.environ['QT_QPA_PLATFORM'] = 'offscreen'; "
        f"os.environ['LOCALAPPDATA'] = {str(app_data)!r}; "
        f"os.environ['XDG_CONFIG_HOME'] = {str(app_data)!r}; "
        "import ggu_vdod.app as entry; "
        "assert 'PySide6' not in sys.modules; "
        "assert 'ggu_vdod.config.manager' not in sys.modules; "
        "parsed, _ = entry.parse_cli_args(['--profile', 'work', 'https://example.com/1']); "
        "entry.apply_cli_profile_args(parsed); "
        "assert 'ggu_vdod.config.manager' not in sys.modules; "
        "from ggu_vdod.config import paths; "
        "from ggu_vdod.config.manager import settings_manager; "
        "assert settings_manager is not None; "
        "assert paths.get_active_profile() == 'work'; "
        "assert paths.get_config_dir().endswith(os.path.join('GGU_VDOD', 'profiles', 'work')); "
        "assert 'profiles' in paths.CONFIG_DIR"
    )
    res = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"


def test_apply_cli_profile_args_and_distinct_socket_names(tmp_path):
    from ggu_vdod.app import apply_cli_profile_args, parse_cli_args
    from ggu_vdod.config import paths
    from ggu_vdod.ipc import compute_instance_socket_name

    app_data = tmp_path / "appdata"
    app_data.mkdir()

    prev_profile = paths.get_active_profile() if hasattr(paths, "get_active_profile") else ""
    prev_config_dir = getattr(paths, "_ACTIVE_CONFIG_DIR", None)
    try:
        with patch.dict(
            os.environ,
            {"LOCALAPPDATA": str(app_data), "XDG_CONFIG_HOME": str(app_data)},
        ):
            parsed_a, _ = parse_cli_args(["--profile", "alpha"])
            apply_cli_profile_args(parsed_a)
            dir_a = paths.get_config_dir()

            parsed_b, _ = parse_cli_args(["--profile", "beta"])
            apply_cli_profile_args(parsed_b)
            dir_b = paths.get_config_dir()

            custom_dir = str(tmp_path / "custom_profile_dir")
            parsed_c, _ = parse_cli_args(["--config-dir", custom_dir])
            apply_cli_profile_args(parsed_c)
            dir_c = paths.get_config_dir()

        assert dir_a != dir_b
        assert dir_c == os.path.abspath(custom_dir)

        sock_a = compute_instance_socket_name(dir_a)
        sock_b = compute_instance_socket_name(dir_b)
        sock_c = compute_instance_socket_name(dir_c)
        assert len({sock_a, sock_b, sock_c}) == 3
        expected_c = (
            "ggu-vdod-"
            + hashlib.sha256(os.path.abspath(custom_dir).encode("utf-8")).hexdigest()[:16]
        )
        assert sock_c == expected_c
        # Relative / unnormalized form of the same path must yield the exact same socket name.
        assert compute_instance_socket_name(os.path.join(custom_dir, ".", "sub", "..")) == sock_c
    finally:
        paths.set_active_config_dir(prev_config_dir)
        paths.set_active_profile(prev_profile or None)


def test_single_instance_guard_primary_and_secondary_forwarding(qt_app):
    from ggu_vdod.ipc.single_instance import SingleInstanceGuard

    sock_name = _unique_socket_name("ggu-fwd")
    primary = SingleInstanceGuard(sock_name)
    secondary1 = SingleInstanceGuard(sock_name)
    secondary2 = SingleInstanceGuard(sock_name)
    secondary3 = SingleInstanceGuard(sock_name)

    received_urls: list[list[str]] = []
    focus_hits: list[bool] = []
    primary.urls_received.connect(received_urls.append)
    primary.focus_requested.connect(lambda: focus_hits.append(True))

    try:
        assert primary.try_acquire_or_forward() is True
        assert primary.is_listening is True

        # Secondary forwarding URLs + focus=True
        assert (
            secondary1.try_acquire_or_forward(
                ["https://example.com/1", "  ", "https://example.com/2"], focus=True
            )
            is False
        )
        qt_app.processEvents()
        assert received_urls == [["https://example.com/1", "https://example.com/2"]]
        assert len(focus_hits) == 1

        # Secondary with no URLs sends focus request
        assert secondary2.try_acquire_or_forward(None, focus=True) is False
        qt_app.processEvents()
        assert received_urls == [["https://example.com/1", "https://example.com/2"]]
        assert len(focus_hits) == 2

        # Secondary forwarding URLs with focus=False emits urls_received only
        assert (
            secondary3.try_acquire_or_forward(["https://example.com/3"], focus=False)
            is False
        )
        qt_app.processEvents()
        assert received_urls == [
            ["https://example.com/1", "https://example.com/2"],
            ["https://example.com/3"],
        ]
        assert len(focus_hits) == 2
    finally:
        secondary3.close()
        secondary2.close()
        secondary1.close()
        primary.close()
        qt_app.processEvents()


def test_single_instance_guard_cross_process_forwarding(qt_app):
    from ggu_vdod.ipc.single_instance import SingleInstanceGuard

    sock_name = _unique_socket_name("ggu-xproc")
    primary = SingleInstanceGuard(sock_name)
    received_urls: list[list[str]] = []
    focus_hits: list[bool] = []
    primary.urls_received.connect(received_urls.append)
    primary.focus_requested.connect(lambda: focus_hits.append(True))

    child_script = (
        "import sys; "
        f"sys.path.insert(0, {str(SOURCE_ROOT)!r}); "
        "from PySide6.QtCore import QCoreApplication; "
        "from ggu_vdod.ipc.single_instance import SingleInstanceGuard; "
        "app = QCoreApplication([]); "
        f"g = SingleInstanceGuard({sock_name!r}, parent=app); "
        "acquired = g.try_acquire_or_forward(['https://example.com/xproc'], focus=True); "
        "g.close(); "
        "assert acquired is False, f'Expected False, got {acquired}'"
    )

    proc = None
    try:
        assert primary.try_acquire_or_forward() is True
        proc = subprocess.Popen(
            [sys.executable, "-c", child_script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            qt_app.processEvents()
            if proc.poll() is not None and received_urls:
                break
            time.sleep(0.02)

        stdout, stderr = proc.communicate(timeout=5)
        assert proc.returncode == 0, f"stdout={stdout}\nstderr={stderr}"
        qt_app.processEvents()
        assert received_urls == [["https://example.com/xproc"]]
        assert len(focus_hits) == 1
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)
        primary.close()
        qt_app.processEvents()


def test_stale_socket_recovery_calls_remove_server_only_on_connection_refused(qt_app):
    from PySide6.QtNetwork import QLocalServer, QLocalSocket
    import ggu_vdod.ipc.single_instance as ipc_mod

    sock_name = _unique_socket_name("ggu-stale")
    guard = ipc_mod.SingleInstanceGuard(sock_name)

    fake_refused_socket = MagicMock()
    fake_refused_socket.waitForConnected.return_value = False
    fake_refused_socket.error.return_value = QLocalSocket.LocalSocketError.ConnectionRefusedError
    fake_refused_socket.state.return_value = QLocalSocket.LocalSocketState.UnconnectedState

    try:
        with patch.object(ipc_mod, "QLocalSocket", return_value=fake_refused_socket), patch.object(
            QLocalServer, "removeServer", wraps=QLocalServer.removeServer
        ) as remove_spy:
            assert guard.try_acquire_or_forward() is True
            remove_spy.assert_called_once_with(sock_name)
            assert guard.is_listening is True
    finally:
        guard.close()
        qt_app.processEvents()

    # Non-refused failure (e.g. ServerNotFoundError) must NOT invoke removeServer before listen.
    sock_name2 = _unique_socket_name("ggu-notfound")
    guard2 = ipc_mod.SingleInstanceGuard(sock_name2)
    fake_missing_socket = MagicMock()
    fake_missing_socket.waitForConnected.return_value = False
    fake_missing_socket.error.return_value = QLocalSocket.LocalSocketError.ServerNotFoundError
    fake_missing_socket.state.return_value = QLocalSocket.LocalSocketState.UnconnectedState

    try:
        with patch.object(ipc_mod, "QLocalSocket", return_value=fake_missing_socket), patch.object(
            QLocalServer, "removeServer", wraps=QLocalServer.removeServer
        ) as remove_spy2:
            assert guard2.try_acquire_or_forward() is True
            remove_spy2.assert_not_called()
    finally:
        guard2.close()
        qt_app.processEvents()


def test_run_qt_application_forwards_secondary_and_respects_multi_instance(
    qt_app, tmp_path, isolated_profile_env
):
    from ggu_vdod.ipc.single_instance import SingleInstanceGuard, compute_instance_socket_name
    from ggu_vdod.ui.qt import application as app_mod

    cfg_dir = str(tmp_path / "run_cfg")
    os.makedirs(cfg_dir, exist_ok=True)
    socket_name = compute_instance_socket_name(cfg_dir)

    primary_guard = SingleInstanceGuard(socket_name)
    received: list[list[str]] = []
    focused: list[bool] = []
    primary_guard.urls_received.connect(received.append)
    primary_guard.focus_requested.connect(lambda: focused.append(True))

    try:
        assert primary_guard.try_acquire_or_forward() is True

        # Secondary run_qt_application must forward URLs and return 0 without creating QtMainWindow.
        with patch("ggu_vdod.ui.qt.main_window.QtMainWindow") as mock_win_cls:
            exit_code = app_mod.run_qt_application([
                "--config-dir",
                cfg_dir,
                "https://example.com/forwarded",
            ])
        assert exit_code == 0
        mock_win_cls.assert_not_called()
        qt_app.processEvents()
        assert received == [["https://example.com/forwarded"]]
        assert len(focused) == 1

        # --multi-instance bypasses SingleInstanceGuard and constructs QtMainWindow.
        fake_window = MagicMock()
        with patch("ggu_vdod.ui.qt.main_window.QtMainWindow", return_value=fake_window) as mock_win_cls, patch.object(
            qt_app, "exec", return_value=0
        ):
            exit_code = app_mod.run_qt_application([
                "--config-dir",
                cfg_dir,
                "--multi-instance",
                "https://example.com/multi",
            ])
        assert exit_code == 0
        mock_win_cls.assert_called_once_with()
        fake_window.show.assert_called_once_with()
        fake_window.enqueue_external_urls.assert_called_once_with(["https://example.com/multi"])
    finally:
        primary_guard.close()
        qt_app.processEvents()

    # Primary run_qt_application acquires guard, wires signals, and closes guard on exit.
    cfg_dir2 = str(tmp_path / "run_cfg_primary")
    os.makedirs(cfg_dir2, exist_ok=True)
    fake_primary_win = MagicMock()
    captured_guards: list[SingleInstanceGuard] = []

    def _capture_guard(name, parent=None):
        g = SingleInstanceGuard(name, parent=parent)
        captured_guards.append(g)
        return g

    def _fake_exec():
        assert len(captured_guards) == 1
        active_guard = captured_guards[0]
        assert active_guard.is_listening is True
        active_guard.urls_received.emit(["https://example.com/via-signal"])
        active_guard.focus_requested.emit()
        return 0

    with patch(
        "ggu_vdod.ipc.single_instance.SingleInstanceGuard", side_effect=_capture_guard
    ), patch(
        "ggu_vdod.ui.qt.main_window.QtMainWindow", return_value=fake_primary_win
    ), patch.object(
        qt_app, "exec", side_effect=_fake_exec
    ):
        exit_code2 = app_mod.run_qt_application([
            "--config-dir",
            cfg_dir2,
            "https://example.com/initial",
        ])
    assert exit_code2 == 0
    fake_primary_win.enqueue_external_urls.assert_any_call(["https://example.com/initial"])
    fake_primary_win.enqueue_external_urls.assert_any_call(["https://example.com/via-signal"])
    fake_primary_win.bring_to_front.assert_called_once_with()
    assert captured_guards[0].is_listening is False


def test_main_window_enqueue_external_urls_bring_to_front_and_pid_paths(
    qt_app, tmp_path, isolated_profile_env
):
    from PySide6.QtCore import QEvent
    from ggu_vdod.ui.qt.main_window import QtMainWindow

    with (
        patch.object(QtMainWindow, "_run_scheduled_update_check", lambda _self: None),
        patch.object(QtMainWindow, "_start_preview", lambda _self: None),
    ):
        window = QtMainWindow(
            settings={"last_update_check": int(time.time())},
            persist_settings=False,
        )
    try:
        scheduled_timer = getattr(window, "_scheduled_update_timer", None)
        if scheduled_timer is not None:
            scheduled_timer.stop()

        # Pre-existing URLs must be preserved and deduplicated; empty entries ignored.
        window.url_text.setPlainText("https://existing.example/0")
        window.main_tab_widget.setCurrentIndex(1)
        window.showMinimized()
        qt_app.processEvents()

        added = window.enqueue_external_urls([
            "https://new.example/1",
            "https://existing.example/0",
            "   ",
            "https://new.example/1",
            "https://new.example/2",
        ])
        assert window._preview_timer.isActive() is True
        qt_app.processEvents()

        assert added == ["https://new.example/1", "https://new.example/2"]
        assert window.url_text.toPlainText().splitlines() == [
            "https://existing.example/0",
            "https://new.example/1",
            "https://new.example/2",
        ]
        assert window.main_tab_widget.currentIndex() == 0
        assert window._batch_urls == [
            "https://existing.example/0",
            "https://new.example/1",
            "https://new.example/2",
        ]
        assert not window.isMinimized()
        assert window.isVisible()

        # bring_to_front also restores from hidden state.
        window.hide()
        qt_app.processEvents()
        assert not window.isVisible()
        window.bring_to_front()
        qt_app.processEvents()
        assert window.isVisible()

        # PID-scoped update installer destination.
        window.update_banner.release_info = {
            "tag_name": "v9.9.9",
            "installer_url": "https://example.com/setup.exe",
            "sha256": "0" * 64,
        }
        captured = {}

        class _FakeUpdateWorker:
            def __init__(self, url, dest, parent=None, expected_sha256=""):
                captured["url"] = url
                captured["dest"] = dest
                captured["sha256"] = expected_sha256
                self.progressed = MagicMock()
                self.finished_ok = MagicMock()
                self.failed = MagicMock()

            def start(self):
                captured["started"] = True

            def isRunning(self):
                return False

        with patch("ggu_vdod.ui.qt.main_window.UpdateDownloadWorker", _FakeUpdateWorker):
            window._start_update_download()

        expected_dest = os.path.join(
            tempfile.gettempdir(), f"GGU_VDOD-setup-v9.9.9-{os.getpid()}.exe"
        )
        assert captured["dest"] == expected_dest
        assert captured["started"] is True
        window._update_dl_worker = None
    finally:
        window._preview_timer.stop()
        qt_app.removeEventFilter(window)
        window.close()
        window.deleteLater()
        qt_app.sendPostedEvents(None, int(QEvent.Type.DeferredDelete))
        qt_app.processEvents()
        qt_app.processEvents()


def test_main_window_close_event_uses_process_scoped_cookie_purge(
    qt_app, isolated_profile_env
):
    from PySide6.QtCore import QEvent
    from ggu_vdod.services import cookies
    from ggu_vdod.ui.qt.main_window import QtMainWindow

    with patch.object(QtMainWindow, "_run_scheduled_update_check", lambda _self: None):
        window = QtMainWindow(
            settings={"last_update_check": int(time.time())},
            persist_settings=False,
        )

    purge_proc_mock = MagicMock(return_value=0)
    purge_all_mock = MagicMock(return_value=0)
    try:
        with patch.object(
            cookies, "purge_process_temporary_cookie_files", purge_proc_mock, create=True
        ), patch.object(
            cookies, "purge_all_temporary_cookie_files", purge_all_mock
        ), patch(
            "ggu_vdod.auth.manager.AuthManager.purge_expired_sessions"
        ), patch(
            "ggu_vdod.ui.qt.main_window._kill_own_ffmpeg_children"
        ):
            qt_app.removeEventFilter(window)
            window.close()
            window.deleteLater()
            qt_app.sendPostedEvents(None, int(QEvent.Type.DeferredDelete))
            qt_app.processEvents()
    finally:
        qt_app.processEvents()

    purge_proc_mock.assert_called_once_with()
    purge_all_mock.assert_not_called()
