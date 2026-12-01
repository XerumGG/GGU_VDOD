"""Unit and concurrency tests for Step 1A: profiles, file locks, safe stores, and cookie isolation."""

import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest import mock

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))


@pytest.fixture(autouse=True)
def _reset_active_profile_and_dir():
    from ggu_vdod.config import paths

    prev_dir = paths._ACTIVE_CONFIG_DIR
    prev_profile = paths._ACTIVE_PROFILE
    try:
        paths.set_active_config_dir(None)
        paths.set_active_profile(None)
        yield
    finally:
        paths._ACTIVE_CONFIG_DIR = prev_dir
        paths._ACTIVE_PROFILE = prev_profile
        paths._sync_config_globals()


# ---------------------------------------------------------------------------
# 1. Dynamic profile and config-dir paths
# ---------------------------------------------------------------------------


def test_profile_and_config_dir_resolution_and_sanitization(monkeypatch, tmp_path):
    from ggu_vdod.config import paths
    from ggu_vdod.core.constants import APP_NAME

    local_appdata = tmp_path / "localappdata"
    monkeypatch.setenv("LOCALAPPDATA", str(local_appdata))
    monkeypatch.setattr(paths.sys, "platform", "win32")

    # Default profile
    paths.set_active_config_dir(None)
    paths.set_active_profile(None)
    expected_default = os.path.join(str(local_appdata), APP_NAME)
    assert paths.get_active_profile() == ""
    assert paths.get_config_dir() == expected_default
    assert paths.CONFIG_DIR == expected_default
    assert paths.CONFIG_FILE == os.path.join(expected_default, "config.json")

    # Named profile + sanitization
    sanitized = paths.set_active_profile("../Work Space!@#")
    assert sanitized == "Work_Space"
    assert paths.get_active_profile() == "Work_Space"
    expected_work = os.path.join(str(local_appdata), APP_NAME, "profiles", "Work_Space")
    assert paths.get_config_dir() == expected_work
    assert paths.CONFIG_DIR == expected_work
    assert paths.CONFIG_FILE == os.path.join(expected_work, "config.json")
    assert Path(paths.get_config_dir()).parent == Path(expected_default) / "profiles"

    # Alphanumeric + hyphen + underscore preserved
    assert paths.set_active_profile("alpha-1_beta") == "alpha-1_beta"
    assert paths.get_config_dir() == os.path.join(expected_default, "profiles", "alpha-1_beta")

    # Pure traversal/punctuation falls back safely to default
    assert paths.set_active_profile("../../..") == ""
    assert paths.get_config_dir() == expected_default

    # Explicit --config-dir overrides --profile and clears cleanly
    paths.set_active_profile("work")
    custom_dir = tmp_path / "portable_cfg"
    returned = paths.set_active_config_dir(str(custom_dir))
    assert returned == str(custom_dir)
    assert paths.get_config_dir() == str(custom_dir)
    assert paths.CONFIG_DIR == str(custom_dir)
    assert paths.CONFIG_FILE == os.path.join(str(custom_dir), "config.json")

    paths.set_active_config_dir(None)
    assert paths.get_config_dir() == os.path.join(expected_default, "profiles", "work")


# ---------------------------------------------------------------------------
# 2. Dynamic config/history store + test monkeypatch compatibility
# ---------------------------------------------------------------------------


def test_store_resolves_profiles_dynamically_and_honors_monkeypatches(monkeypatch, tmp_path):
    from ggu_vdod.config import paths, store

    local_appdata = tmp_path / "localappdata"
    monkeypatch.setenv("LOCALAPPDATA", str(local_appdata))
    monkeypatch.setattr(paths.sys, "platform", "win32")

    # Profile A
    paths.set_active_profile("work")
    store.save_config({"theme_name": "Ocean", "zoom_percent": 115})
    store.add_history_entry("https://example.com/work1", title="Work 1")

    work_cfg = Path(paths.get_config_dir()) / "config.json"
    work_hist = Path(paths.get_config_dir()) / "history.json"
    assert work_cfg.is_file()
    assert work_hist.is_file()
    assert store.load_config()["theme_name"] == "Ocean"
    assert len(store.load_history()) == 1

    # Profile B is isolated
    paths.set_active_profile("personal")
    assert store.load_config() == {}
    assert store.load_history() == []
    store.save_config({"theme_name": "Forest"})
    assert store.load_config()["theme_name"] == "Forest"

    # Switching back to Profile A keeps Profile A intact
    paths.set_active_profile("work")
    assert store.load_config()["theme_name"] == "Ocean"

    # Explicit monkeypatch of store.HISTORY_FILE & store.CONFIG_FILE still wins
    custom_cfg = tmp_path / "patched" / "nested" / "config.json"
    custom_hist = tmp_path / "patched" / "nested" / "history.json"
    monkeypatch.setattr(store, "CONFIG_FILE", str(custom_cfg))
    monkeypatch.setattr(store, "HISTORY_FILE", str(custom_hist))
    store.save_config({"patched": True})
    store.add_history_entry("https://example.com/patched", title="Patched")
    assert custom_cfg.is_file()
    assert custom_hist.is_file()
    assert store.load_config() == {"patched": True}
    assert store.load_history()[0]["url"] == "https://example.com/patched"


def test_settings_manager_merges_concurrent_unrelated_keys_and_reloads_on_profile_change(monkeypatch, tmp_path):
    from ggu_vdod.config import manager, paths, store

    local_appdata = tmp_path / "localappdata"
    monkeypatch.setenv("LOCALAPPDATA", str(local_appdata))
    monkeypatch.setattr(paths.sys, "platform", "win32")

    paths.set_active_profile("shared")
    store.save_config({
        "theme_name": "Dark",
        "language": "en",
        "zoom_percent": 100,
        "custom_external_key": "keep-me",
    })

    mgr_a = manager.SettingsManager()
    mgr_b = manager.SettingsManager()

    # Instance B updates language and persists
    mgr_b.set("language", "fr")
    mgr_b.save()

    # Instance A only changes zoom_percent via replace(snapshot), must NOT clobber language or custom key
    snap_a = mgr_a.snapshot()
    snap_a["zoom_percent"] = 130
    mgr_a.replace(snap_a)

    on_disk = store.load_config()
    assert on_disk["language"] == "fr"
    assert on_disk["zoom_percent"] == 130
    assert on_disk["custom_external_key"] == "keep-me"

    # Deferred / clean SettingsManager picks up profile switch automatically
    deferred = manager.SettingsManager(defer_load=True)
    assert deferred.get("zoom_percent") == 130
    paths.set_active_profile("other_clean_profile")
    store.save_config({"zoom_percent": 90})
    assert deferred.get("zoom_percent") == 90


# ---------------------------------------------------------------------------
# 3. CrossProcessFileLock (re-entrancy, threads, subprocesses & timeout)
# ---------------------------------------------------------------------------


def test_cross_process_file_lock_reentrant_and_thread_safe(tmp_path):
    from ggu_vdod.storage.filelock import CrossProcessFileLock

    lock_path = tmp_path / "nested" / "locks" / "counter.lock"
    counter_file = tmp_path / "counter.txt"
    counter_file.write_text("0", encoding="utf-8")

    with pytest.raises(RuntimeError):
        CrossProcessFileLock(lock_path, timeout=0.5).release()

    # Re-entrant same-thread acquisition works cleanly
    outer = CrossProcessFileLock(lock_path, timeout=2.0)
    inner = CrossProcessFileLock(lock_path, timeout=2.0)
    with outer:
        with inner:
            assert lock_path.exists()

    errors: list[Exception] = []

    def worker():
        try:
            for _ in range(25):
                with CrossProcessFileLock(lock_path, timeout=5.0):
                    val = int(counter_file.read_text(encoding="utf-8"))
                    time.sleep(0.001)
                    counter_file.write_text(str(val + 1), encoding="utf-8")
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert int(counter_file.read_text(encoding="utf-8")) == 100


def test_cross_process_file_lock_blocks_and_times_out_across_subprocesses(tmp_path):
    from ggu_vdod.storage.filelock import CrossProcessFileLock

    lock_path = tmp_path / "sub" / "cross.lock"
    holder_script = (
        "import sys, time; "
        f"sys.path.insert(0, {str(SOURCE_ROOT)!r}); "
        "from ggu_vdod.storage.filelock import CrossProcessFileLock; "
        f"lock = CrossProcessFileLock({str(lock_path)!r}, timeout=5.0); "
        "lock.acquire(); "
        "print('LOCKED', flush=True); "
        "time.sleep(0.45); "
        "lock.release(); "
        "print('RELEASED', flush=True)"
    )

    proc = subprocess.Popen(
        [sys.executable, "-c", holder_script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        ready = proc.stdout.readline().strip()
        assert ready == "LOCKED", f"stderr={proc.stderr.read()}"

        with pytest.raises(TimeoutError):
            CrossProcessFileLock(lock_path, timeout=0.08).acquire()

        # Once holder releases, parent acquires cleanly
        with CrossProcessFileLock(lock_path, timeout=3.0):
            assert True
    finally:
        out, err = proc.communicate(timeout=5)
        assert proc.returncode == 0, f"out={out}\nerr={err}"


def test_multiprocess_history_and_settings_serialization(monkeypatch, tmp_path):
    local_appdata = tmp_path / "localappdata"
    worker_script = "\n".join([
        "import sys",
        f"sys.path.insert(0, {str(SOURCE_ROOT)!r})",
        "from ggu_vdod.config import paths, store",
        "from ggu_vdod.config.manager import SettingsManager",
        "paths.set_active_profile('concurrent')",
        "wid = int(sys.argv[1])",
        "mgr = SettingsManager()",
        "mgr.set(f'worker_{wid}_flag', True)",
        "mgr.save()",
        "for i in range(10):",
        "    url = f'https://example.invalid/{wid}/{i}'",
        "    store.add_history_entry(url, title=f'T-{wid}-{i}', status='Queued')",
        "    store.update_history_entry(url, status='Completed')",
    ])

    env = os.environ.copy()
    env["LOCALAPPDATA"] = str(local_appdata)
    env["XDG_CONFIG_HOME"] = str(local_appdata)

    procs = [
        subprocess.Popen(
            [sys.executable, "-c", worker_script, str(wid)],
            cwd=str(PROJECT_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for wid in range(4)
    ]
    for proc in procs:
        out, err = proc.communicate(timeout=15)
        assert proc.returncode == 0, f"out={out}\nerr={err}"

    # Verify history and merged config in parent
    from ggu_vdod.config import paths, store

    monkeypatch.setenv("LOCALAPPDATA", str(local_appdata))
    monkeypatch.setattr(paths.sys, "platform", "win32")
    paths.set_active_profile("concurrent")
    history = store.load_history()
    assert len(history) == 40
    assert all(item["status"] == "Completed" for item in history)

    cfg = store.load_config()
    for wid in range(4):
        assert cfg.get(f"worker_{wid}_flag") is True

    cfg_dir = Path(paths.get_config_dir())
    assert not list(cfg_dir.glob(".tmp_*"))
    assert not list(cfg_dir.glob("*.corrupt.*.bak"))


# ---------------------------------------------------------------------------
# 4. Auth store unique temp files, cross-process locking, & CredMan scoping
# ---------------------------------------------------------------------------


def test_credman_scopes_targets_by_active_profile_and_prefix(monkeypatch, tmp_path):
    from ggu_vdod.auth import credman, store as auth_store
    from ggu_vdod.config import paths

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setattr(paths.sys, "platform", "win32")

    assert credman.build_target_name("Example.COM") == "GGU_VDOD:example.com"
    assert credman.build_target_name("Example.COM", service_prefix="GGU_VDOD[custom]") == "GGU_VDOD[custom]:example.com"

    paths.set_active_profile("work")
    assert credman.build_target_name("Example.COM") == "GGU_VDOD[work]:example.com"
    assert credman.build_target_name("Example.COM", service_prefix="GGU_VDOD") == "GGU_VDOD:example.com"

    # Mocked advapi32 verifies clear_all_sessions in 'work' never deletes default CredMan entries
    fake_credman: dict[str, tuple[str, str]] = {}

    def _cred_write(cred_ptr, _flags):
        cred = cred_ptr._obj
        blob = bytes(cred.CredentialBlob[: cred.CredentialBlobSize]).decode("utf-16le")
        fake_credman[cred.TargetName] = (cred.UserName, blob)
        return 1

    def _cred_read(target_name, _cred_type, _flags, _out_ptr):
        return 0

    def _cred_delete(target_name, _cred_type, _flags):
        return 1 if fake_credman.pop(target_name, None) is not None else 0

    fake_advapi = SimpleNamespace(
        CredWriteW=_cred_write,
        CredDeleteW=_cred_delete,
        CredReadW=_cred_read,
        CredFree=lambda *a: None,
    )
    fake_windll = SimpleNamespace(advapi32=fake_advapi)

    with mock.patch.object(credman.sys, "platform", "win32"), \
            mock.patch.object(credman.ctypes, "windll", fake_windll, create=True), \
            mock.patch.object(auth_store.sys, "platform", "win32"), \
            mock.patch.object(auth_store, "encrypt_string", side_effect=lambda s: f"enc:{s}"), \
            mock.patch.object(auth_store, "decrypt_string", side_effect=lambda s: s.removeprefix("enc:")):
        paths.set_active_profile(None)
        auth_store.save_domain_session("site.local", "default_user", "default_sec")
        paths.set_active_profile("work")
        auth_store.save_domain_session("site.local", "work_user", "work_sec")

        assert fake_credman["GGU_VDOD:site.local"] == ("default_user", "default_sec")
        assert fake_credman["GGU_VDOD[work]:site.local"] == ("work_user", "work_sec")

        # Clearing 'work' sessions leaves default CredMan & default store untouched
        assert auth_store.clear_all_sessions() == 1
        assert "GGU_VDOD[work]:site.local" not in fake_credman
        assert "GGU_VDOD:site.local" in fake_credman
        paths.set_active_profile(None)
        default_sess = auth_store.get_domain_session("site.local")
        assert default_sess is not None and default_sess["secret"] == "default_sec"


def test_auth_store_unique_temp_write_and_multiprocess_serialization(monkeypatch, tmp_path):
    from ggu_vdod.auth import store as auth_store

    store_file = tmp_path / "nested_auth" / "auth_sessions.json"
    auth_store._atomic_write_text(store_file, '{"ok": true}')
    assert json.loads(store_file.read_text(encoding="utf-8")) == {"ok": True}
    assert not (store_file.parent / "auth_sessions.json.tmp").exists()
    assert not list(store_file.parent.glob("*.tmp"))

    # Failed os.replace cleans up unique temp file
    with mock.patch.object(auth_store.os, "replace", side_effect=OSError("replace failed")):
        with pytest.raises(OSError):
            auth_store._atomic_write_text(store_file, '{"bad": true}')
    assert not list(store_file.parent.glob("*.tmp"))

    # Concurrent subprocesses writing to auth_sessions.json (never touching real CredMan!)
    local_appdata = tmp_path / "auth_appdata"
    auth_worker = "\n".join([
        "import sys",
        f"sys.path.insert(0, {str(SOURCE_ROOT)!r})",
        "from ggu_vdod.auth import store",
        "from ggu_vdod.config import paths",
        "store.write_windows_credential = lambda d, u, s: True",
        "store.read_windows_credential = lambda d: None",
        "store.delete_windows_credential = lambda d: True",
        "store.encrypt_string = lambda s: 'enc:' + s",
        "store.decrypt_string = lambda s: s.removeprefix('enc:')",
        "paths.set_active_profile('authpool')",
        "wid = int(sys.argv[1])",
        "for i in range(5):",
        "    store.save_domain_session(f'd{wid}-{i}.local', f'user{wid}', f'sec{wid}-{i}')",
    ])

    env = os.environ.copy()
    env["LOCALAPPDATA"] = str(local_appdata)
    env["XDG_CONFIG_HOME"] = str(local_appdata)

    procs = [
        subprocess.Popen(
            [sys.executable, "-c", auth_worker, str(wid)],
            cwd=str(PROJECT_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for wid in range(4)
    ]
    for proc in procs:
        out, err = proc.communicate(timeout=15)
        assert proc.returncode == 0, f"out={out}\nerr={err}"

    monkeypatch.setenv("LOCALAPPDATA", str(local_appdata))
    monkeypatch.setattr(auth_store.sys, "platform", "linux")
    from ggu_vdod.config import paths

    monkeypatch.setattr(paths.sys, "platform", "win32")
    paths.set_active_profile("authpool")
    sessions = auth_store.load_auth_sessions()
    assert len(sessions) == 20
    auth_dir = Path(paths.get_config_dir())
    assert not list(auth_dir.glob("*.tmp"))


# ---------------------------------------------------------------------------
# 5. Process-scoped temporary cookies
# ---------------------------------------------------------------------------


def test_process_scoped_temp_cookie_dirs_isolate_sibling_pids(monkeypatch, tmp_path):
    from ggu_vdod.config import paths
    from ggu_vdod.services import cookies

    monkeypatch.setattr(paths, "get_config_dir", lambda: str(tmp_path))

    # Purging nonexistent PID does not create directories
    assert cookies.purge_process_temporary_cookie_files(pid=99999) == 0
    assert not (tmp_path / "temp_cookies").exists()

    pid_a_dir = cookies.get_process_temp_cookies_dir(pid=1111)
    pid_b_dir = cookies.get_process_temp_cookies_dir(pid=2222)
    assert pid_a_dir == tmp_path / "temp_cookies" / "pid_1111"
    assert pid_b_dir == tmp_path / "temp_cookies" / "pid_2222"

    (pid_a_dir / "cookies_a.sqlite").write_text("a", encoding="utf-8")
    (pid_a_dir / "cookies_a.sqlite-wal").write_text("wal", encoding="utf-8")
    (pid_b_dir / "cookies_b.sqlite").write_text("b", encoding="utf-8")

    # Normal window close purges only PID 1111, leaving PID 2222 intact
    removed_a = cookies.purge_process_temporary_cookie_files(pid=1111)
    assert removed_a == 2
    assert not pid_a_dir.exists()
    assert (pid_b_dir / "cookies_b.sqlite").is_file()

    # Full privacy wipe still clears everything
    removed_all = cookies.purge_all_temporary_cookie_files()
    assert removed_all == 1
    assert not pid_b_dir.exists()
