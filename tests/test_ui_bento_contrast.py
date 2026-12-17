"""Regression tests for Bento layout responsiveness, theme contrast, popup palettes,
visible checkboxes, Force Re-Encode drawer wiring, and emoji-free UI/locales."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
import time
from unittest.mock import patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from PySide6.QtCore import QEvent, QPoint
from PySide6.QtGui import QColor, QImage, QPalette
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QLineEdit,
    QMenu,
    QPushButton,
    QSystemTrayIcon,
    QToolButton,
    QWidget,
)


REQUIRED_THEMES = ("White", "Light Grey", "Dark", "Yellow", "Midnight Blue")
EMOJI_OR_ARROW_RE = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF\u2300-\u23FF\u2190-\u21FF\u25B2-\u25BC\uFE0F]")
EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF\u2300-\u23FF\uFE0F]")


@pytest.fixture
def qt_app():
    from ggu_vdod.ui.qt.application import create_qt_application
    from ggu_vdod.ui.qt.theme import THEME_PRESETS, apply_theme

    app = create_qt_application([])
    yield app
    apply_theme(app, THEME_PRESETS["Dark"])


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    """Isolate LOCALAPPDATA and GGU_VDOD_CONFIG_DIR so %LOCALAPPDATA%\\GGU_VDOD is untouched."""
    from ggu_vdod.config import manager, paths, store
    from ggu_vdod.services.i18n import i18n

    app_data_root = tmp_path / "localappdata"
    app_data_root.mkdir(parents=True, exist_ok=True)
    cfg_dir = str(app_data_root / "GGU_VDOD")
    cfg_file = os.path.join(cfg_dir, "config.json")
    hist_file = os.path.join(cfg_dir, "history.json")

    prev_profile = paths.get_active_profile() if hasattr(paths, "get_active_profile") else ""
    prev_config_dir = getattr(paths, "_ACTIVE_CONFIG_DIR", None)
    prev_lang = i18n.get_active_language()

    monkeypatch.setenv("LOCALAPPDATA", str(app_data_root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(app_data_root))
    monkeypatch.setenv("GGU_VDOD_CONFIG_DIR", cfg_dir)
    monkeypatch.setattr(paths, "CONFIG_DIR", cfg_dir)
    monkeypatch.setattr(paths, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(store, "CONFIG_DIR", cfg_dir)
    monkeypatch.setattr(store, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(store, "HISTORY_FILE", hist_file)
    monkeypatch.setattr(manager, "load_config", store.load_config)
    monkeypatch.setattr(manager, "save_config", store.save_config)

    isolated_mgr = manager.SettingsManager()
    monkeypatch.setattr(manager, "settings_manager", isolated_mgr)
    monkeypatch.setattr("ggu_vdod.ui.qt.main_window.settings_manager", isolated_mgr)
    i18n.set_language("en", save_pref=False)

    try:
        yield {"root": app_data_root, "cfg_dir": Path(cfg_dir), "manager": isolated_mgr}
    finally:
        i18n.set_language(prev_lang, save_pref=False)
        if hasattr(paths, "set_active_config_dir"):
            paths.set_active_config_dir(prev_config_dir)
        if hasattr(paths, "set_active_profile"):
            paths.set_active_profile(prev_profile or None)


def _make_window(qt_app, extra_settings=None, *, persist_settings=False):
    from ggu_vdod.ui.qt.main_window import QtMainWindow

    settings = {"last_update_check": int(time.time())}
    if extra_settings:
        settings.update(extra_settings)
    with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False):
        win = QtMainWindow(settings=settings, persist_settings=persist_settings)
    return win


def _cleanup_window(win, qt_app):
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


def test_all_10_themes_popup_palettes_and_visible_checkboxes(qt_app, isolated_env):
    from ggu_vdod.ui.qt.theme import (
        THEME_PRESETS,
        _contrast_ratio,
        theme_palette_tokens,
    )

    for required in REQUIRED_THEMES:
        assert required in THEME_PRESETS

    win = _make_window(qt_app)
    try:
        win.resize(1280, 760)
        win.show()
        win.advanced_drawer.open_drawer(tab_index=0, animate=False)
        qt_app.processEvents()

        for preset_name in THEME_PRESETS:
            win._on_title_theme_selected(preset_name)
            qt_app.processEvents()

            tokens = theme_palette_tokens(THEME_PRESETS[preset_name])
            qss = qt_app.styleSheet()

            # Checkboxes must have a 1.5px border and contrasting unchecked/checked rules
            assert "QCheckBox::indicator:unchecked" in qss
            assert "border: 1.5px solid" in qss
            assert tokens["border_strong"].lower() in qss.lower()
            if tokens["is_light"]:
                assert _contrast_ratio(QColor(tokens["border_strong"]), QColor(tokens["surface_2"])) >= 1.5
            assert _contrast_ratio(QColor(tokens["accent_fg"]), QColor(tokens["accent"])) >= 3.0
            assert _contrast_ratio(QColor(tokens["warn_fg"]), QColor(tokens["warn"])) >= 4.5

            # Render unchecked and checked QCheckBox to verify border pixels on White / Light Grey
            if preset_name in REQUIRED_THEMES:
                cb = win.download_subs_check
                cb.setChecked(False)
                qt_app.processEvents()
                img_unchecked = QImage(cb.size(), QImage.Format.Format_ARGB32)
                img_unchecked.fill(QColor(tokens["panel_bg"]))
                cb.render(img_unchecked)
                bg_rgb = QColor(tokens["panel_bg"]).rgb()
                non_bg = sum(
                    1
                    for x in range(min(22, img_unchecked.width()))
                    for y in range(img_unchecked.height())
                    if img_unchecked.pixel(x, y) != bg_rgb
                )
                assert non_bg >= 12, f"{preset_name}: unchecked checkbox indicator invisible"

                cb.setChecked(True)
                qt_app.processEvents()
                img_checked = QImage(cb.size(), QImage.Format.Format_ARGB32)
                img_checked.fill(QColor(tokens["panel_bg"]))
                cb.render(img_checked)
                assert img_checked != img_unchecked, f"{preset_name}: checked checkbox unchanged"
                cb.setChecked(False)

            # Inspect every QComboBox, its view/viewport/container, and QMenu in the window
            for combo in win.findChildren(QComboBox):
                pal = combo.palette()
                if tokens["is_light"]:
                    assert pal.color(QPalette.ColorRole.Base).name().lower() != "#000000"
                    assert pal.color(QPalette.ColorRole.Window).name().lower() != "#000000"
                view = combo.view()
                if view is not None:
                    vpal = view.palette()
                    assert vpal.color(QPalette.ColorRole.Base).name().lower() == tokens["panel_bg"].lower()
                    if tokens["is_light"]:
                        assert vpal.color(QPalette.ColorRole.Base).name().lower() != "#000000"
                        assert vpal.color(QPalette.ColorRole.Window).name().lower() != "#000000"
                    vp = view.viewport()
                    if vp is not None:
                        assert vp.palette().color(QPalette.ColorRole.Base).name().lower() == tokens["panel_bg"].lower()
                    container = view.parentWidget()
                    if container is not None and container is not combo:
                        cpal = container.palette()
                        assert cpal.color(QPalette.ColorRole.Window).name().lower() == tokens["panel_bg"].lower()
                        if tokens["is_light"]:
                            assert cpal.color(QPalette.ColorRole.Window).name().lower() != "#000000"

            for menu in win.findChildren(QMenu):
                mpal = menu.palette()
                assert mpal.color(QPalette.ColorRole.Window).name().lower() == tokens["panel_bg"].lower()
                if tokens["is_light"]:
                    assert mpal.color(QPalette.ColorRole.Base).name().lower() != "#000000"
                    assert mpal.color(QPalette.ColorRole.Window).name().lower() != "#000000"

            # Open and close live combo popup on White / Light Grey and verify rendered popup surface
            if preset_name in ("White", "Light Grey"):
                for combo in (win.title_bar.theme_combo, win.preset_combo, win.duplicate_policy_combo):
                    combo.showPopup()
                    qt_app.processEvents()
                    popup = combo.view().parentWidget()
                    if popup is not None:
                        snap = QImage(popup.size(), QImage.Format.Format_ARGB32)
                        snap.fill(0)
                        popup.render(snap)
                        center_color = snap.pixelColor(max(1, snap.width() // 2), max(1, snap.height() // 2))
                        assert center_color.name().lower() != "#000000", (
                            f"{preset_name} {combo.objectName()} popup rendered black"
                        )
                    combo.hidePopup()
                    qt_app.processEvents()
    finally:
        _cleanup_window(win, qt_app)


def test_bento_resize_1280x720_to_1920x1080_and_drawer_bottom_fit(qt_app, isolated_env):
    win = _make_window(qt_app)
    try:
        win.show()
        sizes = [(1280, 720), (1280, 760), (1440, 900), (1920, 1080)]
        prev_preview_area = 0

        for width, height in sizes:
            win.advanced_drawer.close_drawer(animate=False)
            win.resize(width, height)
            qt_app.processEvents()

            assert win.content_scroll.verticalScrollBar().maximum() == 0, f"vscroll at {width}x{height}"
            assert win.content_scroll.horizontalScrollBar().maximum() == 0, f"hscroll at {width}x{height}"

            url_card = win.url_card
            preview_card = win.preview_card
            options_card = win.options_card
            dock = win.queue_log_panel.parentWidget()

            assert url_card.x() == preview_card.x()
            assert url_card.y() == options_card.y()
            assert dock.geometry().bottom() == options_card.geometry().bottom()
            assert dock.x() == url_card.x()
            assert dock.width() == url_card.width()

            pw, ph = win.preview_image.width(), win.preview_image.height()
            assert abs((pw / ph) - (16 / 9)) < 0.02
            if width >= 1600:
                assert (pw, ph) == (264, 148)
                assert pw * ph > prev_preview_area
            else:
                assert (pw, ph) == (240, 135)
            prev_preview_area = max(prev_preview_area, pw * ph)

            # Zero clipped controls inside Bento cards
            for card in (url_card, preview_card, options_card):
                for child in card.findChildren(QWidget):
                    if not isinstance(child, (QPushButton, QToolButton, QLineEdit, QComboBox)):
                        continue
                    if not child.isVisible():
                        continue
                    tl = child.mapTo(card, QPoint(0, 0))
                    assert tl.x() >= 0
                    assert tl.x() + child.width() <= card.width() + 1
                    assert tl.y() >= 0
                    assert tl.y() + child.height() <= card.height() + 1
                    if isinstance(child, (QPushButton, QToolButton)):
                        assert child.width() >= child.minimumSizeHint().width()

        # Verify all 3 AdvancedOptionsDrawer tabs & bottom Exact format ID(s) / List formats row at 1280x720 and 1920x1080
        for width, height in ((1280, 720), (1920, 1080)):
            win.resize(width, height)
            win.advanced_drawer.open_drawer(tab_index=0, animate=False)
            qt_app.processEvents()

            drawer = win.advanced_drawer
            for tab_idx in range(3):
                drawer.set_current_tab(tab_idx)
                qt_app.processEvents()

                assert drawer.scroll_area.horizontalScrollBar().maximum() == 0
                viewport = drawer.scroll_area.viewport()
                vp_w = viewport.width()
                assert drawer.stack.width() <= vp_w

                page = drawer.stack.widget(tab_idx)
                for child in page.findChildren(QWidget):
                    if not isinstance(child, (QPushButton, QToolButton, QLineEdit, QComboBox, QCheckBox)):
                        continue
                    if not child.isVisible():
                        continue
                    tl = child.mapTo(viewport, QPoint(0, 0))
                    assert tl.x() >= 0
                    assert tl.x() + child.width() <= vp_w + 1
                    if isinstance(child, (QPushButton, QToolButton)):
                        assert child.width() >= child.minimumSizeHint().width()

            # Explicit check on Auth & Media bottom Exact format ID(s) / List formats row
            drawer.set_current_tab(0)
            qt_app.processEvents()
            assert win.format_id_input.height() == 36
            assert win.list_formats_btn.height() == 36
            assert win.list_formats_btn.width() >= win.list_formats_btn.minimumSizeHint().width()
            btn_tl = win.list_formats_btn.mapTo(win.meta_box, QPoint(0, 0))
            assert btn_tl.x() + win.list_formats_btn.width() <= win.meta_box.width()
    finally:
        _cleanup_window(win, qt_app)


def test_force_reencode_in_drawer_persists_increments_badge_and_resets(qt_app, isolated_env):
    from ggu_vdod.core.plan_preview import build_download_plan

    win = _make_window(qt_app, persist_settings=True)
    reloaded = None
    try:
        win.resize(1280, 760)
        win.show()
        qt_app.processEvents()

        # Force Re-Encode lives in Advanced Options -> Conversion & Trim (conv_box)
        assert win.force_reencode_check.parentWidget() is win.conv_box
        assert win.force_reencode_check.isChecked() is False
        assert win._count_advanced_overrides() == 0
        assert win.advanced_toggle.text() == "Advanced"
        assert win.nav_rail.advanced_badge.isVisible() is False

        # Toggling ON increments Advanced (N) badge count, updates plan, and persists
        win.force_reencode_check.setChecked(True)
        qt_app.processEvents()
        assert win._count_advanced_overrides() == 1
        assert win.advanced_toggle.text() == "Advanced (1)"
        assert win.nav_rail.advanced_badge.isVisible() is True
        assert win.nav_rail.advanced_badge.text() == "1"
        snap = win._settings_from_ui()
        assert snap["force_reencode"] is True
        assert build_download_plan(snap).execution_mode == "transcode"
        win._save_settings()

        # Reload into fresh window verifies persistence
        reloaded = _make_window(qt_app, persist_settings=False)
        reloaded._config = isolated_env["manager"].snapshot()
        reloaded._restore_settings()
        assert reloaded.force_reencode_check.isChecked() is True
        assert reloaded._count_advanced_overrides() == 1
        assert reloaded.advanced_toggle.text() == "Advanced (1)"

        # Reset Defaults clears Force Re-Encode and restores 0 badge count
        win.advanced_drawer.reset_btn.click()
        qt_app.processEvents()
        assert win.force_reencode_check.isChecked() is False
        assert win._count_advanced_overrides() == 0
        assert win.advanced_toggle.text() == "Advanced"
        assert win.nav_rail.advanced_badge.isVisible() is False
    finally:
        if reloaded is not None:
            _cleanup_window(reloaded, qt_app)
        _cleanup_window(win, qt_app)


def test_zero_unicode_emojis_across_ui_and_all_11_locales():
    ui_root = SOURCE_ROOT / "ggu_vdod" / "ui"
    for py_path in sorted(ui_root.rglob("*.py")):
        text = py_path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), 1):
            assert EMOJI_RE.search(line) is None, f"Emoji in {py_path.name}:{lineno}: {line.strip()}"
            if EMOJI_OR_ARROW_RE.search(line):
                # Only transfer-rate arrows in widgets.py and conversion-route arrows in converter_widget.py are allowed
                if py_path.name == "widgets.py":
                    assert ("↓ " in line) or ("↑ " in line), f"Disallowed symbol in {py_path.name}:{lineno}"
                elif py_path.name == "converter_widget.py":
                    assert "→" in line, f"Disallowed symbol in {py_path.name}:{lineno}"
                else:
                    raise AssertionError(f"Disallowed arrow/symbol in {py_path.name}:{lineno}: {line.strip()}")

    locales_dir = SOURCE_ROOT / "ggu_vdod" / "locales"
    locale_files = sorted(locales_dir.glob("*.json"))
    assert len(locale_files) == 11
    for locale_path in locale_files:
        raw = locale_path.read_text(encoding="utf-8")
        assert EMOJI_OR_ARROW_RE.search(raw) is None, f"Emoji/arrow found in {locale_path.name}"
        data = json.loads(raw)
        assert isinstance(data, dict)
