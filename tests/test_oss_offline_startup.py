"""Regression tests verifying fully offline, unauthenticated OSS desktop startup and unlocked features."""

from __future__ import annotations

import ast
import os
from pathlib import Path
import socket
import sys
from unittest.mock import patch

import pytest
from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QDialog, QSystemTrayIcon

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))


@pytest.fixture
def qt_app():
    from ggu_vdod.ui.qt.application import create_qt_application
    from ggu_vdod.ui.qt.theme import THEME_PRESETS, apply_theme

    app = create_qt_application([])
    yield app
    apply_theme(app, THEME_PRESETS["Dark"])


def _cleanup_window(win, qt_app) -> None:
    try:
        qt_app.removeEventFilter(win)
    except Exception:
        pass
    try:
        win.force_close()
        win.deleteLater()
    except RuntimeError:
        pass
    qt_app.sendPostedEvents(None, int(QEvent.Type.DeferredDelete))
    qt_app.processEvents()
    qt_app.processEvents()


def test_core_modules_have_zero_pyside6_imports():
    """Every module under src/ggu_vdod/core/ must remain completely free of PySide6 imports."""
    core_dir = SOURCE_ROOT / "ggu_vdod" / "core"
    py_files = sorted(core_dir.rglob("*.py"))
    assert py_files, "Expected Python modules in src/ggu_vdod/core/"

    offenders: list[str] = []
    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "PySide6" or alias.name.startswith("PySide6."):
                        offenders.append(f"{path.relative_to(PROJECT_ROOT)}:{node.lineno} import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod == "PySide6" or mod.startswith("PySide6."):
                    offenders.append(f"{path.relative_to(PROJECT_ROOT)}:{node.lineno} from {mod} import ...")

    assert offenders == [], f"Forbidden PySide6 imports in core/: {offenders}"


def test_offline_startup_no_auth_overlay_and_all_features_unlocked(qt_app, monkeypatch, tmp_path):
    """Startup with zero .env, cleared AMEBA_SUPABASE_* env, and blocked sockets launches unlocked directly."""
    from ggu_vdod.config import manager
    from ggu_vdod.ui.qt import application as app_mod
    from ggu_vdod.ui.qt.dialogs import ThemePreferencesDialog
    from ggu_vdod.ui.qt.main_window import QtMainWindow

    empty_cwd = tmp_path / "empty_cwd"
    empty_cwd.mkdir(parents=True, exist_ok=True)
    cfg_dir = tmp_path / "oss_cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_file = cfg_dir / "config.json"
    hist_file = cfg_dir / "history.json"

    monkeypatch.chdir(empty_cwd)
    for key in list(os.environ):
        if key.startswith("AMEBA_SUPABASE_"):
            monkeypatch.delenv(key, raising=False)

    def _block_network(*_args, **_kwargs):
        raise AssertionError("network blocked")

    monkeypatch.setattr(socket, "create_connection", _block_network)

    isolated_mgr = manager.SettingsManager(defer_load=True)

    created_windows: list[QtMainWindow] = []
    orig_main_cls = QtMainWindow

    def _create_isolated_window(*_a, **_kw):
        w = orig_main_cls(
            settings={"clipboard_watcher_enabled": True, "last_update_check": 9999999999},
            persist_settings=False,
        )
        timer = getattr(w, "_scheduled_update_timer", None)
        if timer is not None:
            timer.stop()
        created_windows.append(w)
        return w

    def _inspect_and_exit() -> int:
        assert len(created_windows) == 1
        win = created_windows[0]
        qt_app.processEvents()

        # Launches directly with no auth blur overlay, no account button, no auth prompt
        assert win.isVisible() is True
        assert not hasattr(win, "_auth_blur_overlay")
        assert not hasattr(win, "_auth_overlay_gate")
        assert not hasattr(win.nav_rail, "account_btn")
        assert not hasattr(win, "account_pill_btn")
        assert win.centralWidget().graphicsEffect() is None
        assert win.title_bar.graphicsEffect() is None

        # 1. 11th "Custom" theme entry present and _show_theme_dialog() is not gated
        combo = win.title_bar.theme_combo
        assert combo.count() == 11
        assert combo.itemText(10) == "Custom"
        with patch.object(ThemePreferencesDialog, "exec", return_value=QDialog.DialogCode.Rejected) as mock_exec:
            win._show_theme_dialog()
            mock_exec.assert_called_once()

        # 2. max_concurrent_spin accepts 8 without clamping/prompting
        win.max_concurrent_spin.setValue(8)
        qt_app.processEvents()
        assert win.max_concurrent_spin.value() == 8

        # 3. single_only_check unchecked allowed without reverting/prompting
        win.single_only_check.setChecked(False)
        qt_app.processEvents()
        assert win.single_only_check.isChecked() is False

        # 4. ConverterWorkspaceWidget allows all categories and GPU/auto selection
        cw = win.converter_widget
        for cat_key, btn in cw._cat_buttons.items():
            assert btn.isEnabled(), f"Converter category {cat_key!r} should be enabled"
            cw._on_category_clicked(cat_key)
            qt_app.processEvents()
            assert cw._active_category == cat_key

        cw.set_selected_device_id("auto")
        idx_auto = cw.device_combo.findData("auto")
        assert idx_auto >= 0
        cw.device_combo.setCurrentIndex(idx_auto)
        cw._on_device_combo_changed(idx_auto)
        qt_app.processEvents()
        assert cw.selected_device_id() == "auto"
        assert cw.device_combo.currentData() == "auto"

        # 5. ImagesWorkspaceWidget allows strip_exif_toggle and dedupe_toggle without reverting/gating
        iw = win.images_widget
        iw.strip_exif_toggle.setChecked(True)
        qt_app.processEvents()
        assert iw.strip_exif_toggle.isChecked() is True

        iw.dedupe_toggle.setChecked(False)
        qt_app.processEvents()
        iw.dedupe_toggle.setChecked(True)
        qt_app.processEvents()
        assert iw.dedupe_toggle.isChecked() is True

        return 0

    try:
        with (
            patch.dict(os.environ, {"LOCALAPPDATA": str(tmp_path)}),
            patch("ggu_vdod.config.paths.get_config_dir", return_value=str(cfg_dir)),
            patch("ggu_vdod.config.paths.CONFIG_DIR", str(cfg_dir)),
            patch("ggu_vdod.config.paths.CONFIG_FILE", str(cfg_file)),
            patch("ggu_vdod.config.store.CONFIG_DIR", str(cfg_dir)),
            patch("ggu_vdod.config.store.CONFIG_FILE", str(cfg_file)),
            patch("ggu_vdod.config.store.HISTORY_FILE", str(hist_file)),
            patch("ggu_vdod.config.manager.settings_manager", isolated_mgr),
            patch("ggu_vdod.ui.qt.main_window.settings_manager", isolated_mgr),
            patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False),
            patch.object(QtMainWindow, "_run_scheduled_update_check", lambda _self: None),
            patch("ggu_vdod.ui.qt.main_window.QtMainWindow", side_effect=_create_isolated_window),
            patch.object(qt_app, "exec", side_effect=_inspect_and_exit),
        ):
            isolated_mgr.reload()
            assert isinstance(isolated_mgr.get("output_dir", ""), str)
            rc = app_mod.run_qt_application(["--config-dir", str(cfg_dir), "--multi-instance"])
        assert rc == 0
    finally:
        for w in created_windows:
            _cleanup_window(w, qt_app)
