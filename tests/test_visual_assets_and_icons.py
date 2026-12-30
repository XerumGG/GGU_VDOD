"""Tests for migrated visual branding assets, themed SVG rendering, icons, and packaging."""

from __future__ import annotations

import os
from pathlib import Path
import re
import sys
import types
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

import pytest
from PySide6.QtCore import QSize
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QApplication

from ggu_vdod.core.version import PACKAGE_VERSION
from ggu_vdod.ui.qt import icons as icons_mod
from ggu_vdod.ui.qt.theme import THEME_PRESETS

BRANDING_DIR = PROJECT_ROOT / "assets" / "branding"
EXPECTED_ICON_NAMES = (
    "account",
    "alert",
    "arrow_left",
    "audio",
    "cancel",
    "check",
    "chevron_down",
    "chevron_left",
    "chevron_right",
    "close",
    "convert",
    "copy",
    "cut",
    "download",
    "exit",
    "external_link",
    "file_text",
    "film",
    "filter",
    "folder",
    "font",
    "globe",
    "hard_drive",
    "help",
    "history",
    "image",
    "info",
    "keyboard",
    "library",
    "mail",
    "package",
    "paste",
    "pause",
    "plus",
    "preview",
    "puzzle",
    "redo",
    "refresh",
    "restart",
    "search",
    "select_all",
    "settings",
    "shield",
    "theme",
    "trash",
    "undo",
    "update",
    "video",
    "zoom_in",
    "zoom_out",
    "zoom_reset",
)
EXPECTED_ROOT_ASSETS = (
    "app_icon_1024.png",
    "app_icon_256.png",
    "app_icon_512.png",
    "banner.png",
    "icon.ico",
    "logo.png",
    "tray_downloading.png",
    "tray_error.png",
    "tray_idle_dark.png",
    "tray_idle_light.png",
)
EXPECTED_SVG_ASSETS = (
    "app_logo.svg",
    "media_placeholder.svg",
    "tray_downloading.svg",
    "tray_error.svg",
    "tray_idle.svg",
)
EXPECTED_WEB_ASSETS = (
    "apple-touch-icon.png",
    "favicon.ico",
    "icon-192.png",
    "icon-512.png",
)


@pytest.fixture(scope="module", autouse=True)
def qt_app():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_all_58_branding_assets_present_and_pack_removed():
    assert not (PROJECT_ROOT / "GGU_VDOD_visual_asset_pack").exists()
    assert (BRANDING_DIR / "README.md").is_file()
    assert len(EXPECTED_ICON_NAMES) == 51

    for name in EXPECTED_ROOT_ASSETS:
        assert (BRANDING_DIR / name).is_file(), f"Missing root branding asset: {name}"
    for name in EXPECTED_SVG_ASSETS:
        assert (BRANDING_DIR / "svg" / name).is_file(), f"Missing SVG asset: {name}"
    for name in EXPECTED_ICON_NAMES:
        assert (BRANDING_DIR / "svg" / "icons" / f"{name}.svg").is_file(), f"Missing icon SVG: {name}"
    for name in EXPECTED_WEB_ASSETS:
        assert (BRANDING_DIR / "web" / name).is_file(), f"Missing web asset: {name}"

    non_readme = [p for p in BRANDING_DIR.rglob("*") if p.is_file() and p.name != "README.md"]
    assert len(non_readme) == 70


def test_branding_dir_resolution_source_and_frozen(tmp_path):
    assert icons_mod.get_branding_dir() == BRANDING_DIR
    assert icons_mod.get_asset_path("svg", "app_logo.svg") == BRANDING_DIR / "svg" / "app_logo.svg"
    assert icons_mod.get_asset_path("svg/app_logo.svg") == BRANDING_DIR / "svg" / "app_logo.svg"
    assert icons_mod.get_asset_path("..", "pyproject.toml") is None
    assert icons_mod.get_asset_path("does_not_exist.svg") is None

    # Frozen _MEIPASS mode
    meipass_root = tmp_path / "meipass"
    (meipass_root / "assets" / "branding").mkdir(parents=True)
    exe_file = tmp_path / "dist" / "GGU_VDOD.exe"
    exe_file.parent.mkdir(parents=True)
    exe_file.write_bytes(b"")

    with patch.object(sys, "frozen", True, create=True), \
            patch.object(sys, "_MEIPASS", str(meipass_root), create=True), \
            patch.object(sys, "executable", str(exe_file)):
        assert icons_mod.get_branding_dir() == meipass_root / "assets" / "branding"

    # Frozen _internal fallback when _MEIPASS has no assets
    internal_dir = exe_file.parent / "_internal" / "assets" / "branding"
    internal_dir.mkdir(parents=True)
    with patch.object(sys, "frozen", True, create=True), \
            patch.object(sys, "_MEIPASS", str(tmp_path / "empty_mei"), create=True), \
            patch.object(sys, "executable", str(exe_file)):
        assert icons_mod.get_branding_dir() == internal_dir

    # Frozen exe_dir/assets/branding fallback
    exe_assets_dir = exe_file.parent / "assets" / "branding"
    exe_assets_dir.mkdir(parents=True)
    with patch.object(sys, "frozen", True, create=True), \
            patch.object(sys, "_MEIPASS", str(tmp_path / "empty_mei"), create=True), \
            patch.object(sys, "executable", str(exe_file)):
        # Remove _internal branding dir to exercise exe_dir fallback
        internal_dir.rmdir()
        assert icons_mod.get_branding_dir() == exe_assets_dir


def test_is_os_light_taskbar_registry_and_fallbacks():
    class _FakeKey:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    fake_winreg = types.SimpleNamespace(
        HKEY_CURRENT_USER=1,
        OpenKey=lambda root, path: _FakeKey(),
        QueryValueEx=lambda key, name: (1, 4) if name == "SystemUsesLightTheme" else (0, 4),
    )
    with patch.object(sys, "platform", "win32"), patch.dict(sys.modules, {"winreg": fake_winreg}):
        assert icons_mod.is_os_light_taskbar() is True

    # Falls back to AppsUseLightTheme when SystemUsesLightTheme is absent
    def _apps_only(key, name):
        if name == "SystemUsesLightTheme":
            raise FileNotFoundError("missing")
        return (1, 4)

    fake_winreg_apps = types.SimpleNamespace(
        HKEY_CURRENT_USER=1,
        OpenKey=lambda root, path: _FakeKey(),
        QueryValueEx=_apps_only,
    )
    with patch.object(sys, "platform", "win32"), patch.dict(sys.modules, {"winreg": fake_winreg_apps}):
        assert icons_mod.is_os_light_taskbar() is True

    # Error falls back safely to False
    def _fail_open(root, path):
        raise OSError("access denied")

    fake_winreg_err = types.SimpleNamespace(HKEY_CURRENT_USER=1, OpenKey=_fail_open)
    with patch.object(sys, "platform", "win32"), patch.dict(sys.modules, {"winreg": fake_winreg_err}):
        assert icons_mod.is_os_light_taskbar() is False

    # Non-Windows falls back to False
    with patch.object(sys, "platform", "linux"):
        assert icons_mod.is_os_light_taskbar() is False


@pytest.mark.parametrize(
    "theme_dict",
    [
        THEME_PRESETS["Dark"],
        THEME_PRESETS["White"],
        THEME_PRESETS["Soft Rose"],
        {
            "window_background": "#121318",
            "panel_background": "#1a1c24",
            "media_background": "#20232d",
            "border": "#394052",
            "text": "#eef2ff",
            "muted_text": "#98a2b8",
            "accent": "#ff6b35",
            "accent_hover": "#e05520",
            "accent_text": "#ffffff",
            "success": "#3ddc97",
            "warning": "#ffd166",
        },
    ],
    ids=["dark", "white", "soft_rose", "custom"],
)
def test_svg_placeholder_substitution_across_themes(theme_dict):
    repl_dark = icons_mod.theme_svg_replacements(theme_dict, light_taskbar=False)
    repl_light = icons_mod.theme_svg_replacements(theme_dict, light_taskbar=True)
    assert repl_dark["{{FG}}"] == "#f4f7fb"
    assert repl_light["{{FG}}"] == "#1c2128"
    assert repl_dark["{{ACCENT}}"] == theme_dict["accent"].lower()
    assert repl_dark["{{PANEL_BG}}"] == theme_dict["panel_background"].lower()

    for rel in (
        "svg/app_logo.svg",
        "svg/media_placeholder.svg",
        "svg/tray_idle.svg",
        "svg/tray_downloading.svg",
        "svg/tray_error.svg",
    ):
        rendered = icons_mod.render_svg_string(rel, theme=theme_dict, light_taskbar=True)
        assert "<svg" in rendered
        assert not re.search(r"\{\{[A-Z0-9_]+\}\}", rendered), f"Unreplaced token in {rel}"

    assert "#1c2128" in icons_mod.render_svg_string("svg/tray_idle.svg", theme=theme_dict, light_taskbar=True)
    assert "#f4f7fb" in icons_mod.render_svg_string("svg/tray_idle.svg", theme=theme_dict, light_taskbar=False)


def test_current_color_replacement_on_all_ui_icons():
    for name in EXPECTED_ICON_NAMES:
        rendered_default = icons_mod.render_svg_string(
            f"svg/icons/{name}.svg",
            theme=THEME_PRESETS["White"],
        )
        assert "currentColor" not in rendered_default
        assert THEME_PRESETS["White"]["text"].lower() in rendered_default

        rendered_custom = icons_mod.render_svg_string(
            f"svg/icons/{name}.svg",
            theme=THEME_PRESETS["Dark"],
            color="#42a5f5",
        )
        assert "currentColor" not in rendered_custom
        assert "#42a5f5" in rendered_custom


def test_pixmap_and_icon_rendering_and_fallbacks():
    pm_hidpi = icons_mod.render_svg_pixmap("svg/app_logo.svg", 32, 32, theme=THEME_PRESETS["Soft Rose"], dpr=2.0)
    assert not pm_hidpi.isNull()
    assert pm_hidpi.width() == 64
    assert pm_hidpi.height() == 64
    assert pm_hidpi.devicePixelRatio() == pytest.approx(2.0)

    for name in EXPECTED_ICON_NAMES:
        ic = icons_mod.themed_icon(name, theme=THEME_PRESETS["Dark"], size=18)
        assert not ic.isNull(), f"themed_icon failed for {name}"
        assert not ic.pixmap(QSize(18, 18)).isNull()

    assert icons_mod.themed_icon("nonexistent_icon").isNull()

    for theme_name in ("Dark", "White", "Soft Rose"):
        win_icon = icons_mod.app_window_icon(theme=THEME_PRESETS[theme_name])
        assert not win_icon.isNull()
        for sz in (16, 32, 64, 128, 256):
            assert not win_icon.pixmap(QSize(sz, sz)).isNull()

        logo_pm = icons_mod.app_logo_pixmap(size=64, theme=THEME_PRESETS[theme_name])
        assert not logo_pm.isNull()
        assert logo_pm.size() == QSize(64, 64)

        ph_pm = icons_mod.media_placeholder_pixmap(width=320, height=180, theme=THEME_PRESETS[theme_name])
        assert not ph_pm.isNull()
        assert ph_pm.size() == QSize(320, 180)

    for state in ("idle", "downloading", "error"):
        dark_tb = icons_mod.tray_status_icon(state, theme=THEME_PRESETS["Dark"], light_taskbar=False)
        light_tb = icons_mod.tray_status_icon(state, theme=THEME_PRESETS["White"], light_taskbar=True)
        assert not dark_tb.isNull()
        assert not light_tb.isNull()
        assert dark_tb.pixmap(16, 16).toImage() != light_tb.pixmap(16, 16).toImage()

    # Verify raster / painted fallbacks when QtSvg is unavailable
    with patch.object(icons_mod, "QSvgRenderer", None):
        assert not icons_mod.app_window_icon().isNull()
        assert not icons_mod.app_logo_pixmap(64).isNull()
        assert not icons_mod.media_placeholder_pixmap(320, 180, theme=THEME_PRESETS["Soft Rose"]).isNull()
        for state in ("idle", "downloading", "error"):
            assert not icons_mod.tray_status_icon(state, light_taskbar=False).isNull()
            assert not icons_mod.tray_status_icon(state, light_taskbar=True).isNull()


def test_spec_and_iss_bundle_visual_assets_and_version():
    spec_text = (PROJECT_ROOT / "GGU_VDOD.spec").read_text(encoding="utf-8")
    assert "ggu_vdod.ui.qt.icons" in spec_text

    # Execute spec against the actual repository root using lightweight stubs
    captured: dict[str, object] = {}

    class _StubAnalysis:
        def __init__(self, scripts, **kwargs):
            self.scripts = scripts
            self.pure = []
            self.binaries = kwargs.get("binaries", [])
            self.datas = kwargs.get("datas", [])
            captured["datas"] = self.datas

    fake_hooks = types.ModuleType("PyInstaller.utils.hooks")
    fake_hooks.collect_all = lambda pkg: ([], [], [])
    fake_utils = types.ModuleType("PyInstaller.utils")
    fake_utils.hooks = fake_hooks
    fake_pyinstaller = types.ModuleType("PyInstaller")
    fake_pyinstaller.utils = fake_utils

    with patch.dict(
        sys.modules,
        {
            "PyInstaller": fake_pyinstaller,
            "PyInstaller.utils": fake_utils,
            "PyInstaller.utils.hooks": fake_hooks,
        },
    ):
        ns = {
            "SPECPATH": str(PROJECT_ROOT),
            "Analysis": _StubAnalysis,
            "PYZ": lambda *a, **kw: ("PYZ", a, kw),
            "EXE": lambda *a, **kw: captured.setdefault("exe_kwargs", kw),
            "COLLECT": lambda *a, **kw: ("COLLECT", a, kw),
        }
        exec(compile(spec_text, str(PROJECT_ROOT / "GGU_VDOD.spec"), "exec"), ns)

    dest_dirs = {dest for _src, dest in captured["datas"]}
    for expected_dir in (
        "assets/branding",
        "assets/branding/svg",
        "assets/branding/svg/icons",
        "assets/branding/web",
    ):
        assert expected_dir in dest_dirs, f"GGU_VDOD.spec missing bundled dir: {expected_dir}"

    iss_text = (PROJECT_ROOT / "installer" / "GGU_VDOD.iss").read_text(encoding="utf-8")
    assert f'#define AppVersion "{PACKAGE_VERSION}"' in iss_text
    assert r"SetupIconFile=..\assets\branding\icon.ico" in iss_text


def test_svg_template_and_pixmap_caching_theme_switch_and_copy_safety():
    icons_mod.clear_icon_caches()
    assert icons_mod._render_svg_pixmap_cached.cache_info().maxsize == 512
    assert icons_mod._read_svg_template_cached.cache_info().maxsize == 128

    # First render populates template & pixmap caches; second render hits both
    pm1 = icons_mod.render_svg_pixmap("svg/icons/copy.svg", 20, 20, theme=THEME_PRESETS["Dark"], dpr=2.0)
    info_after_first = icons_mod._render_svg_pixmap_cached.cache_info()
    assert info_after_first.misses == 1
    assert info_after_first.currsize == 1

    pm2 = icons_mod.render_svg_pixmap("svg/icons/copy.svg", 20, 20, theme=THEME_PRESETS["Dark"], dpr=2.0)
    info_after_second = icons_mod._render_svg_pixmap_cached.cache_info()
    assert info_after_second.hits == 1
    assert pm1.toImage() == pm2.toImage()

    # Mutating a returned QPixmap must never corrupt cached entries
    orig_img = pm1.toImage()
    pm1.setDevicePixelRatio(1.0)
    painter = QPainter(pm1)
    painter.fillRect(0, 0, pm1.width(), pm1.height(), QColor("#ff00ff"))
    painter.end()
    pm3 = icons_mod.render_svg_pixmap("svg/icons/copy.svg", 20, 20, theme=THEME_PRESETS["Dark"], dpr=2.0)
    assert pm3.devicePixelRatio() == pytest.approx(2.0)
    assert pm3.toImage() == orig_img

    # Switching theme or explicit color must produce distinct pixmaps (zero stale colors)
    pm_white = icons_mod.render_svg_pixmap("svg/icons/copy.svg", 20, 20, theme=THEME_PRESETS["White"], dpr=2.0)
    pm_custom = icons_mod.render_svg_pixmap(
        "svg/icons/copy.svg",
        20,
        20,
        theme=THEME_PRESETS["Dark"],
        color="#42a5f5",
        dpr=2.0,
    )
    assert pm_white.toImage() != orig_img
    assert pm_custom.toImage() != orig_img
    assert pm_custom.toImage() != pm_white.toImage()

    logo_dark = icons_mod.app_logo_pixmap(48, theme=THEME_PRESETS["Dark"])
    logo_rose = icons_mod.app_logo_pixmap(48, theme=THEME_PRESETS["Soft Rose"])
    assert logo_dark.toImage() != logo_rose.toImage()

    # Fallback errors (e.g. invalid SVG) must skip caching and fall back cleanly
    before_err = icons_mod._render_svg_pixmap_cached.cache_info().currsize

    class _InvalidRenderer:
        def __init__(self, *_args, **_kwargs):
            pass

        def isValid(self):
            return False

    with patch.object(icons_mod, "QSvgRenderer", _InvalidRenderer):
        fallback_tray = icons_mod.render_svg_pixmap("svg/tray_idle.svg", 16, 16, light_taskbar=False)
        assert not fallback_tray.isNull()
    assert icons_mod._render_svg_pixmap_cached.cache_info().currsize == before_err
