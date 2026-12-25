"""Regression tests for Item 2 (cold startup) and Item 3 (theme-switch freeze)."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

import pytest
from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import QApplication, QWidget

import ggu_vdod.ui as ui_pkg
from ggu_vdod.services.i18n import i18n
from ggu_vdod.ui.qt import icons as icons_mod
from ggu_vdod.ui.qt import theme as theme_mod
from ggu_vdod.ui.qt.theme import THEME_PRESETS, apply_theme, set_stylesheet_if_changed


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    yield app
    apply_theme(app, THEME_PRESETS["Dark"])


def test_lazy_ui_init_and_deferred_imports_subprocess():
    """Importing ggu_vdod.ui and creating QtMainWindow must defer yt_dlp and converter.registry."""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(SOURCE_ROOT)
    env["QT_QPA_PLATFORM"] = "offscreen"

    script = (
        "import sys, ggu_vdod.ui as ui\n"
        "assert 'ggu_vdod.ui.qt.main_window' not in sys.modules\n"
        "assert 'yt_dlp' not in sys.modules\n"
        "assert 'ggu_vdod.converter.registry' not in sys.modules\n"
        "import ggu_vdod.ui.qt as ui_qt\n"
        "assert 'ggu_vdod.ui.qt.application' not in sys.modules\n"
        "app = ui.create_qt_application(['perf-test'])\n"
        "assert 'yt_dlp' not in sys.modules\n"
        "assert 'ggu_vdod.converter.registry' not in sys.modules\n"
        "win = ui.QtMainWindow(persist_settings=False)\n"
        "try:\n"
        "    assert 'yt_dlp' not in sys.modules\n"
        "    assert 'ggu_vdod.converter.registry' not in sys.modules\n"
        "    assert win._account_widget is None\n"
        "    assert win._test_inbox_widget is None\n"
        "    assert win._converter_widget is None\n"
        "    assert win._images_widget is None\n"
        "finally:\n"
        "    win.close()\n"
        "assert 'yt_dlp' not in sys.modules\n"
        "assert 'ggu_vdod.converter.registry' not in sys.modules\n"
        "assert win._account_widget is None\n"
        "assert win._test_inbox_widget is None\n"
        "assert win._converter_widget is None\n"
        "assert win._images_widget is None\n"
        "print('OK')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    assert "OK" in proc.stdout


def test_ui_lazy_exports_contract():
    assert "create_qt_application" in ui_pkg.__all__
    assert "run_qt_application" in ui_pkg.__all__
    assert "QtMainWindow" in ui_pkg.__all__
    assert "QtMainWindow" in dir(ui_pkg)
    with pytest.raises(AttributeError):
        _ = ui_pkg.nonexistent_ui_symbol


def test_lazy_tabs_inherit_theme_locale_rtl_private_mode_and_command_palette(qt_app):
    """Unmounted lazy tabs stay unbuilt until visited and inherit live app state on mount."""
    from ggu_vdod.core.command_search import CommandItem
    from ggu_vdod.ui.qt.main_window import QtMainWindow

    prev_lang = i18n.current_language() if hasattr(i18n, "current_language") else "en"
    prev_dir = qt_app.layoutDirection()
    win = QtMainWindow(persist_settings=False)
    try:
        # Initially only page 0 is mounted; indices 1..4 are lightweight placeholders.
        assert win.page_stack.currentIndex() == 0
        assert win._account_widget is None
        assert win._test_inbox_widget is None
        assert win._converter_widget is None
        assert win._images_widget is None
        for idx in (1, 2, 3, 4):
            assert win.page_stack.widget(idx).objectName() == f"LazyPagePlaceholder_{idx}"

        # Apply theme, RTL locale, and Private Mode while tabs 1..4 remain unmounted.
        win._config["theme_name"] = "White"
        win._config["theme_colors"] = dict(THEME_PRESETS["White"])
        win._apply_ui_theme()
        qt_app.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        win._private_mode_active = True
        with patch.object(win, "_is_private_mode", return_value=True):
            win._retranslate_ui()
            assert win._account_widget is None
            assert win._test_inbox_widget is None
            assert win._converter_widget is None
            assert win._images_widget is None

            # Trigger Converter mount via Ctrl+K command palette dispatch.
            win._execute_command_palette_item(
                CommandItem(
                    command_id="action:open_converter",
                    title="Open Universal Converter",
                    category="Action",
                )
            )
            assert win.page_stack.currentIndex() == 3
            assert win._converter_widget is not None
            assert win.page_stack.currentWidget() is win._converter_widget
            assert win._converter_widget.property("privateMode") == "true"
            assert win._converter_widget.layoutDirection() == Qt.LayoutDirection.RightToLeft

            # Mount remaining tabs and verify Private Mode & RTL propagation.
            win.set_active_page(4)
            assert win._images_widget is not None
            assert win.page_stack.currentWidget() is win._images_widget
            assert win._images_widget.property("privateMode") == "true"
            assert win._images_widget.layoutDirection() == Qt.LayoutDirection.RightToLeft

            win.set_active_page(1)
            assert win._account_widget is not None
            assert win.page_stack.currentWidget() is win._account_widget
            assert win._account_widget.property("privateMode") == "true"
            assert win._account_widget.layoutDirection() == Qt.LayoutDirection.RightToLeft

            win.set_active_page(2)
            assert win._test_inbox_widget is not None
            assert win.page_stack.currentWidget() is win._test_inbox_widget
            assert win._test_inbox_widget.property("privateMode") == "true"
            assert win._test_inbox_widget.layoutDirection() == Qt.LayoutDirection.RightToLeft
    finally:
        win.close()
        qt_app.setLayoutDirection(prev_dir)
        try:
            i18n.set_language(prev_lang, save_pref=False)
        except Exception:
            pass
        apply_theme(qt_app, THEME_PRESETS["Dark"])


def test_hidden_mounted_lazy_tab_defers_theme_refresh_until_shown(qt_app):
    """Switching themes while a mounted lazy tab is hidden marks it dirty instead of restyling."""
    from ggu_vdod.ui.qt.main_window import QtMainWindow

    win = QtMainWindow(persist_settings=False)
    try:
        win.set_active_page(3)
        conv = win._converter_widget
        assert conv is not None
        win.set_active_page(0)

        with patch.object(conv, "refresh_theme", wraps=conv.refresh_theme) as spy_refresh:
            win._config["theme_name"] = "Purple"
            win._config["theme_colors"] = dict(THEME_PRESETS["Purple"])
            win._apply_ui_theme()
            assert spy_refresh.call_count == 0
            assert 3 in win._dirty_theme_pages

            win.set_active_page(3)
            assert spy_refresh.call_count == 1
            assert 3 not in win._dirty_theme_pages
    finally:
        win.close()
        apply_theme(qt_app, THEME_PRESETS["Dark"])


def test_icon_and_asset_caches_eliminate_repeated_path_resolution(qt_app):
    """Repeated icon/pixmap/QSS renders hit caches without re-resolving asset paths."""
    icons_mod.clear_icon_caches()
    calls = 0
    orig_get_asset_path = icons_mod.get_asset_path

    def spy_get_asset_path(*args, **kwargs):
        nonlocal calls
        calls += 1
        return orig_get_asset_path(*args, **kwargs)

    with patch.object(icons_mod, "get_asset_path", side_effect=spy_get_asset_path):
        ic_dark = icons_mod.themed_icon("copy", theme=THEME_PRESETS["Dark"], color="#e6edf3", size=18)
        ic_same_fg = icons_mod.themed_icon("copy", theme=THEME_PRESETS["Purple"], color="#e6edf3", size=18)
        assert not ic_dark.isNull()
        assert ic_dark.pixmap(QSize(18, 18)).toImage() == ic_same_fg.pixmap(QSize(18, 18)).toImage()

        ic_distinct = icons_mod.themed_icon("copy", theme=THEME_PRESETS["White"], color="#111827", size=18)
        assert ic_distinct.pixmap(QSize(18, 18)).toImage() != ic_dark.pixmap(QSize(18, 18)).toImage()

        _ = icons_mod.themed_svg_qss_path("chevron_down", theme=THEME_PRESETS["Dark"], color="#e6edf3")
        _ = icons_mod.app_window_icon(theme=THEME_PRESETS["Dark"])
        _ = icons_mod.tray_status_icon("idle", theme=THEME_PRESETS["Dark"], light_taskbar=False)
        first_pass_calls = calls
        assert first_pass_calls > 0

        # Second pass across identical requests must perform ZERO get_asset_path calls.
        for _ in range(5):
            _ = icons_mod.themed_icon("copy", theme=THEME_PRESETS["Dark"], color="#e6edf3", size=18)
            _ = icons_mod.themed_icon("copy", theme=THEME_PRESETS["White"], color="#111827", size=18)
            _ = icons_mod.themed_svg_qss_path("chevron_down", theme=THEME_PRESETS["Dark"], color="#e6edf3")
            _ = icons_mod.app_window_icon(theme=THEME_PRESETS["Dark"])
            _ = icons_mod.tray_status_icon("idle", theme=THEME_PRESETS["Dark"], light_taskbar=False)
        assert calls == first_pass_calls


def test_stylesheet_dedup_and_coalesced_updates_enabled_restore(qt_app):
    """set_stylesheet_if_changed skips identical QSS and apply_theme restores updatesEnabled safely."""
    widget = QWidget()
    disabled_widget = QWidget()
    disabled_widget.setUpdatesEnabled(False)
    try:
        with patch.object(widget, "setStyleSheet", wraps=widget.setStyleSheet) as spy_qss:
            assert set_stylesheet_if_changed(widget, "QWidget { color: #ffffff; }") is True
            assert set_stylesheet_if_changed(widget, "QWidget { color: #ffffff; }") is False
            assert spy_qss.call_count == 1
            assert set_stylesheet_if_changed(widget, "QWidget { color: #000000; }") is True
            assert spy_qss.call_count == 2

        # Repeated apply_theme with the exact same theme & font skips application.setStyleSheet.
        apply_theme(qt_app, THEME_PRESETS["Dark"], base_font_size=10)
        with patch.object(qt_app, "setStyleSheet", wraps=qt_app.setStyleSheet) as spy_app_qss:
            apply_theme(qt_app, THEME_PRESETS["Dark"], base_font_size=10)
            assert spy_app_qss.call_count == 0

        # If build_stylesheet raises, updatesEnabled and _APPLYING_THEME_DEPTH are always restored.
        widget.show()
        disabled_widget.show()
        with patch.object(theme_mod, "build_stylesheet", side_effect=RuntimeError("boom")):
            with pytest.raises(RuntimeError, match="boom"):
                apply_theme(qt_app, THEME_PRESETS["White"], base_font_size=10)
        assert theme_mod.is_applying_theme() is False
        assert widget.updatesEnabled() is True
        assert disabled_widget.updatesEnabled() is False
    finally:
        widget.close()
        disabled_widget.close()
        apply_theme(qt_app, THEME_PRESETS["Dark"], base_font_size=10)


def test_themed_icon_raster_fallback_when_svg_missing(qt_app):
    """When QSvgRenderer is enabled and the SVG is absent, themed_icon still tries raster fallback."""
    from PySide6.QtGui import QPixmap

    icons_mod.clear_icon_caches()
    fallback_pm = QPixmap(18, 18)
    fallback_pm.fill(Qt.GlobalColor.red)
    with patch.object(icons_mod, "_resolve_template_key", return_value=""), \
            patch.object(icons_mod, "_load_raster_pixmap", return_value=fallback_pm) as spy_raster:
        icon = icons_mod.themed_icon("missing_svg_icon", theme=THEME_PRESETS["Dark"], size=18)
        assert not icon.isNull()
        assert spy_raster.call_count >= 1


def test_apply_ui_theme_refreshes_update_banner_and_open_dialogs(qt_app):
    """win._apply_ui_theme() must refresh update_banner and secondary top-level dialogs."""
    from ggu_vdod.ui.qt.main_window import QtMainWindow

    class _StyleOnlyDialog(QWidget):
        def __init__(self):
            super().__init__()
            self.refresh_calls = 0

        def _apply_theme_styles(self):
            self.refresh_calls += 1

    win = QtMainWindow(persist_settings=False)
    dlg = _StyleOnlyDialog()
    dlg.setWindowFlag(Qt.WindowType.Window, True)
    try:
        with patch.object(win.update_banner, "refresh_theme", wraps=win.update_banner.refresh_theme) as spy_banner:
            win._config["theme_name"] = "White"
            win._config["theme_colors"] = dict(THEME_PRESETS["White"])
            win._apply_ui_theme()
            assert spy_banner.call_count == 1
            assert dlg.refresh_calls == 1
    finally:
        dlg.close()
        win.close()
        apply_theme(qt_app, THEME_PRESETS["Dark"], base_font_size=10)
