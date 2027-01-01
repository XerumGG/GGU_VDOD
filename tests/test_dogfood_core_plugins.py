"""Offscreen PySide6 tests for Step 4: modularized plugins/, dynamic sidebar, Ctrl+K, and Layer B lookup."""

from __future__ import annotations

import ast
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import time
import types
import zipfile
from unittest.mock import patch

import httpx
import pytest
from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QApplication

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
PLUGINS_ROOT = PROJECT_ROOT / "plugins"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from ggu_vdod.config import paths as config_paths
from ggu_vdod.core.command_search import search_commands
from ggu_vdod.core.deps import DepCatalog, DependencyManager, DepSpec
from ggu_vdod.core.plugins import (
    PluginCatalog,
    PluginHost,
    PluginStateStore,
    contains_emoji,
    load_manifest_file,
    resolve_default_bundled_plugins_dir,
)
from ggu_vdod.services.i18n import LOCALES_DIR, i18n
from ggu_vdod.ui.qt.application import create_qt_application
from ggu_vdod.ui.qt.converter_widget import ConverterWorkspaceWidget
from ggu_vdod.ui.qt.main_window import QtMainWindow
from ggu_vdod.ui.qt.theme import THEME_PRESETS, apply_theme


def _make_dep_zip(binaries: dict[str, bytes]) -> tuple[bytes, str]:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel_name, payload in binaries.items():
            zf.writestr(rel_name, payload)
    data = buf.getvalue()
    return data, hashlib.sha256(data).hexdigest()


def _wait_until(qt_app: QApplication, predicate, timeout_s: float = 6.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        qt_app.processEvents()
        if predicate():
            return True
        time.sleep(0.015)
    qt_app.processEvents()
    return bool(predicate())


def _cleanup_window(win: QtMainWindow, qt_app: QApplication) -> None:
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


@pytest.fixture
def qt_app():
    app = create_qt_application([])
    prev_lang = i18n.get_active_language()
    prev_dir = app.layoutDirection()
    prev_dep_mgr = config_paths.get_active_dep_manager()
    yield app
    config_paths.set_active_dep_manager(prev_dep_mgr)
    app.setLayoutDirection(prev_dir)
    try:
        i18n.set_language(prev_lang, save_pref=False)
    except Exception:
        pass
    apply_theme(app, THEME_PRESETS["Dark"])


# ---------------------------------------------------------------------------
# 1. Monorepo plugins/ discovery, SVG/manifest hygiene, real repo URLs & spec
# ---------------------------------------------------------------------------


def test_monorepo_plugins_structure_real_repo_urls_and_zero_pyside6_in_core() -> None:
    expected_core_ids = ("ameba.downloader", "ameba.images", "ameba.converter")
    assert resolve_default_bundled_plugins_dir().resolve() == PLUGINS_ROOT.resolve()

    for plugin_id in expected_core_ids:
        plugin_dir = PLUGINS_ROOT / plugin_id
        assert plugin_dir.is_dir(), f"Missing official plugin dir: {plugin_dir}"

        manifest_path = plugin_dir / "plugin.json"
        icon_path = plugin_dir / "icon.svg"
        main_path = plugin_dir / "main.py"
        assert manifest_path.is_file()
        assert icon_path.is_file()
        assert main_path.is_file()

        manifest = load_manifest_file(manifest_path)
        assert manifest.id == plugin_id
        assert manifest.builtin is True
        assert manifest.icon == "icon.svg"
        assert manifest.entry == "main:Plugin"
        assert manifest.repo_url.startswith("https://github.com/XerumGG/GGU_VDOD")
        assert not contains_emoji(manifest.name)
        assert not contains_emoji(manifest.description)

        svg_text = icon_path.read_text(encoding="utf-8")
        assert 'viewBox="0 0 24 24"' in svg_text
        assert 'stroke-width="2"' in svg_text
        assert "currentColor" in svg_text
        assert not contains_emoji(svg_text)

        # Ensure main.py has zero top-level PySide6 imports
        tree = ast.parse(main_path.read_text(encoding="utf-8"), filename=str(main_path))
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("PySide6")
            elif isinstance(node, ast.ImportFrom):
                assert not (node.module or "").startswith("PySide6")

    # Zero placeholder github.com/ameba-studio/ameba-plugins URLs anywhere in src/ or plugins/
    for root in (SOURCE_ROOT, PLUGINS_ROOT):
        for file_path in root.rglob("*"):
            if not file_path.is_file() or "__pycache__" in file_path.parts:
                continue
            if file_path.suffix.lower() not in {".py", ".json", ".svg", ".md", ".txt"}:
                continue
            content = file_path.read_text(encoding="utf-8", errors="ignore")
            assert "github.com/ameba-studio/ameba-plugins" not in content, (
                f"Stale placeholder URL found in {file_path}"
            )

    # Catalog URLs all point to real repo
    catalog = PluginCatalog().load()
    for m in catalog.values():
        assert m.repo_url.startswith("https://github.com/XerumGG/GGU_VDOD")
        if m.download_url:
            assert "github.com/ameba-studio/ameba-plugins" not in m.download_url

    # Recursive AST check: src/ggu_vdod/core/ has strictly 0 PySide6 imports
    core_root = SOURCE_ROOT / "ggu_vdod" / "core"
    for py_file in core_root.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("PySide6"), f"PySide6 import in {py_file}"
            elif isinstance(node, ast.ImportFrom):
                assert not (node.module or "").startswith("PySide6"), f"PySide6 import in {py_file}"

    # Verify GGU_VDOD.spec bundles plugins/ameba.* into datas
    spec_text = (PROJECT_ROOT / "GGU_VDOD.spec").read_text(encoding="utf-8")
    captured: dict[str, object] = {}

    class _StubAnalysis:
        def __init__(self, scripts, **kwargs):
            self.scripts = scripts
            self.pure = []
            self.binaries = list(kwargs.get("binaries", []))
            self.datas = list(kwargs.get("datas", []))
            captured["datas"] = self.datas

    fake_hooks = types.ModuleType("PyInstaller.utils.hooks")
    fake_hooks.collect_all = lambda _pkg: ([], [], [])
    fake_utils = types.ModuleType("PyInstaller.utils")
    fake_utils.hooks = fake_hooks
    fake_pi = types.ModuleType("PyInstaller")
    fake_pi.utils = fake_utils

    with patch.dict(
        sys.modules,
        {
            "PyInstaller": fake_pi,
            "PyInstaller.utils": fake_utils,
            "PyInstaller.utils.hooks": fake_hooks,
        },
    ):
        exec(
            compile(spec_text, str(PROJECT_ROOT / "GGU_VDOD.spec"), "exec"),
            {
                "__file__": str(PROJECT_ROOT / "GGU_VDOD.spec"),
                "SPECPATH": str(PROJECT_ROOT),
                "Analysis": _StubAnalysis,
                "PYZ": lambda *a, **kw: None,
                "EXE": lambda *a, **kw: None,
                "COLLECT": lambda *a, **kw: None,
            },
        )

    datas_list = captured["datas"]
    assert isinstance(datas_list, list)
    for plugin_id in expected_core_ids:
        for fname in ("plugin.json", "icon.svg", "main.py"):
            expected_dest = f"plugins/{plugin_id}"
            assert any(
                Path(str(src)).name == fname and dest == expected_dest
                for src, dest in datas_list
            ), f"GGU_VDOD.spec did not bundle plugins/{plugin_id}/{fname}"

    # Verify all 11 locales have 100% key parity for new keys and 0 emojis
    en_data = json.loads((LOCALES_DIR / "en.json").read_text(encoding="utf-8"))
    for locale_file in sorted(LOCALES_DIR.glob("*.json")):
        loc_data = json.loads(locale_file.read_text(encoding="utf-8"))
        assert loc_data["palette"]["category_plugin"]
        for conv_key in (
            "optional_dep_missing",
            "optional_dep_install_btn",
            "optional_dep_installing",
            "optional_dep_installed",
            "optional_dep_failed",
        ):
            assert conv_key in loc_data["converter"], f"Missing converter.{conv_key} in {locale_file.name}"
            assert not contains_emoji(loc_data["converter"][conv_key])
        assert "widget_crash_notice" in loc_data["plugins"]
        assert not contains_emoji(loc_data["plugins"]["widget_crash_notice"])
        assert loc_data["app"]["dev_build"] == en_data["app"]["dev_build"]


# ---------------------------------------------------------------------------
# 2. Built-in hot-toggle, active-tab fallback, Ctrl+K sync & restart persistence
# ---------------------------------------------------------------------------


def test_builtin_hot_toggle_active_tab_fallback_and_persistence(qt_app, tmp_path: Path) -> None:
    deps_dir = tmp_path / "deps"
    plugins_root = tmp_path / "plugins_root"

    win = QtMainWindow(
        settings={"last_update_check": int(time.time())},
        persist_settings=False,
        deps_base_dir=deps_dir,
        plugins_base_dir=plugins_root,
        bundled_plugins_dir=PLUGINS_ROOT,
    )
    win.show()
    qt_app.processEvents()
    try:
        # All 3 core plugins auto-registered & active on fresh install
        for pid in ("ameba.downloader", "ameba.images", "ameba.converter"):
            assert win.plugin_host.is_active(pid) is True
        assert not win.nav_rail.downloader_btn.isHidden()
        assert not win.nav_rail.images_btn.isHidden()
        assert not win.nav_rail.converter_btn.isHidden()

        # Ctrl+K includes active core plugin commands
        cmds_initial = {c.command_id for c in win._build_command_palette_items()}
        assert "plugin:ameba.converter:open_converter" in cmds_initial
        assert "plugin:ameba.images:open_images" in cmds_initial
        assert "plugin:ameba.downloader:open_downloader" in cmds_initial

        # Switch to Converter tab (index 3), then toggle OFF ameba.converter
        win.set_active_page(3)
        qt_app.processEvents()
        assert win.page_stack.currentIndex() == 3

        win.plugin_host.deactivate("ameba.converter")
        qt_app.processEvents()

        # Sidebar button hidden live, active tab fell back cleanly, Ctrl+K command removed immediately
        assert win.nav_rail.converter_btn.isHidden() is True
        assert win.page_stack.currentIndex() != 3
        assert win.page_stack.currentIndex() in (0, 4, 1, 5)
        cmds_no_conv = {c.command_id for c in win._build_command_palette_items()}
        assert "plugin:ameba.converter:open_converter" not in cmds_no_conv
        assert "action:open_converter" not in cmds_no_conv

        # Toggle OFF downloader and images too -> active tab falls back to Sessions (index 1)
        win.set_active_page(0)
        qt_app.processEvents()
        win.plugin_host.deactivate("ameba.downloader")
        qt_app.processEvents()
        assert win.nav_rail.downloader_btn.isHidden() is True
        assert win.page_stack.currentIndex() == 4  # next visible workspace_tab is Images

        win.plugin_host.deactivate("ameba.images")
        qt_app.processEvents()
        assert win.nav_rail.images_btn.isHidden() is True
        if win.plugin_host.is_active("ameba.file_viewer"):
            win.plugin_host.deactivate("ameba.file_viewer")
            qt_app.processEvents()
        assert win.page_stack.currentIndex() == 1  # Sessions fallback when no workspace_tab remains
    finally:
        _cleanup_window(win, qt_app)

    # Restart MainWindow with same plugins_root -> disabled state persists!
    win2 = QtMainWindow(
        settings={"last_update_check": int(time.time())},
        persist_settings=False,
        deps_base_dir=deps_dir,
        plugins_base_dir=plugins_root,
        bundled_plugins_dir=PLUGINS_ROOT,
    )
    win2.show()
    qt_app.processEvents()
    try:
        assert win2.plugin_host.is_active("ameba.downloader") is False
        assert win2.plugin_host.is_active("ameba.images") is False
        assert win2.plugin_host.is_active("ameba.converter") is False
        assert win2.nav_rail.downloader_btn.isHidden() is True
        assert win2.nav_rail.images_btn.isHidden() is True
        assert win2.nav_rail.converter_btn.isHidden() is True
        assert win2.page_stack.currentIndex() == 1  # fell back to Sessions on startup

        # Toggle ameba.converter back ON via PluginsPage UI toggle switch
        win2.nav_rail.plugins_btn.click()
        qt_app.processEvents()
        page = win2.plugins_page
        conv_card = page.installed_cards["ameba.converter"]
        assert conv_card.enable_toggle.isChecked() is False

        conv_card.enable_toggle.click()
        qt_app.processEvents()

        assert win2.plugin_host.is_active("ameba.converter") is True
        assert win2.nav_rail.converter_btn.isHidden() is False
        assert "plugin:ameba.converter:open_converter" in {
            c.command_id for c in win2._build_command_palette_items()
        }

        # Executing the restored plugin Ctrl+K command opens Converter tab
        cmd = next(
            c
            for c in win2._build_command_palette_items()
            if c.command_id == "plugin:ameba.converter:open_converter"
        )
        win2._execute_command_palette_item(cmd)
        qt_app.processEvents()
        assert win2.page_stack.currentIndex() == 3
    finally:
        _cleanup_window(win2, qt_app)


# ---------------------------------------------------------------------------
# 3. Local plugins/ folder plugin end-to-end (zero external plugin-zip HTTP)
# ---------------------------------------------------------------------------


def _write_mock_local_plugin(
    bundled_dir: Path,
    *,
    plugin_id: str = "ameba.mock_vpn",
    name: str = "Mock VPN Tunnel",
    required_deps: dict[str, str] | None = None,
    crash_widget: bool = False,
) -> Path:
    plugin_dir = bundled_dir / plugin_id
    plugin_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "id": plugin_id,
        "name": name,
        "version": "0.2.0",
        "author": "AMEBA Studio",
        "tier": "official",
        "category": "network",
        "surface": "workspace_tab",
        "description": "Local bundled mock VPN workspace plugin for testing.",
        "icon": "icon.svg",
        "runtime": "python_sdk",
        "entry": "main:Plugin",
        "min_host_version": "0.5.0",
        "required_deps": dict(required_deps or {}),
        "optional_deps": {},
        "capabilities": ["network"],
        "repo_url": f"https://github.com/XerumGG/GGU_VDOD/tree/GGU_MainBranch/plugins/{plugin_id}",
        "builtin": False,
        "i18n": {
            "en": {"name": name, "description": "Local bundled mock VPN workspace plugin."},
            "ar": {"name": "نفق تجريبي", "description": "إضافة نفق تجريبية محلية."},
        },
        "download_url": "https://forbidden.invalid/must-never-download-plugin.zip",
        "sha256": None,
        "size_bytes": 999999,
    }
    (plugin_dir / "plugin.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    (plugin_dir / "icon.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>'
        "</svg>\n",
        encoding="utf-8",
    )

    if crash_widget:
        main_source = (
            "from ggu_vdod.core.plugins import AmebaPlugin\n"
            "class Plugin(AmebaPlugin):\n"
            "    def on_activate(self, ctx):\n"
            "        self.ctx = ctx\n"
            "        ctx.commands.register('crash.cmd', 'Crash Command', lambda: None)\n"
            "    def create_widget(self, ctx):\n"
            "        raise RuntimeError('Simulated widget boom')\n"
            "    def on_deactivate(self):\n"
            "        pass\n"
        )
    else:
        main_source = (
            "from ggu_vdod.core.plugins import AmebaPlugin\n"
            "class Plugin(AmebaPlugin):\n"
            "    def on_activate(self, ctx):\n"
            "        self.ctx = ctx\n"
            "        self.cmd_marker = ctx.data_dir / 'cmd_ran.txt'\n"
            "        self.widget_marker = ctx.data_dir / 'widget_created.txt'\n"
            "        ctx.commands.register(\n"
            "            'toggle_tunnel',\n"
            "            'Toggle Mock VPN Tunnel',\n"
            "            lambda: self.cmd_marker.write_text('toggled', encoding='utf-8'),\n"
            "            subtitle='Start or stop mock WireGuard tunnel',\n"
            "            shortcut='Ctrl+Shift+V',\n"
            "        )\n"
            "    def create_widget(self, ctx):\n"
            "        from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget\n"
            "        self.widget_marker.write_text('created', encoding='utf-8')\n"
            "        w = QWidget()\n"
            "        w.setObjectName('MockVpnWidget')\n"
            "        lay = QVBoxLayout(w)\n"
            "        lbl = QLabel('Mock VPN Connected', w)\n"
            "        lbl.setObjectName('MockVpnStatusLabel')\n"
            "        lay.addWidget(lbl)\n"
            "        return w\n"
            "    def on_deactivate(self):\n"
            "        pass\n"
        )
    (plugin_dir / "main.py").write_text(main_source, encoding="utf-8")
    return plugin_dir


def test_local_plugins_folder_end_to_end_zero_plugin_zip_http(qt_app, tmp_path: Path) -> None:
    bundled_dir = tmp_path / "bundled_plugins"
    bundled_dir.mkdir()
    _write_mock_local_plugin(
        bundled_dir,
        plugin_id="ameba.mock_vpn",
        name="Mock VPN Tunnel",
        required_deps={"mock-wg": ">=1.0.0"},
    )

    dep_zip, dep_sha = _make_dep_zip({"mock_wg.exe": b"fake-wireguard-binary"})
    dep_spec = DepSpec(
        id="mock-wg",
        name="Mock WireGuard",
        version="1.0.0",
        update_policy="pinned",
        url="https://mock.local/deps/mock-wg-1.0.0.zip",
        sha256=dep_sha,
        size_bytes=len(dep_zip),
        extract="zip",
        binaries={"mock-wg": "mock_wg.exe"},
    )

    requested_urls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested_urls.append(url)
        if url == dep_spec.url:
            return httpx.Response(200, content=dep_zip, headers={"Content-Length": str(len(dep_zip))})
        raise AssertionError(f"Unexpected HTTP request during local plugin install: {url}")

    dep_mgr = DependencyManager(
        base_dir=tmp_path / "deps",
        catalog=DepCatalog.from_specs([dep_spec]),
        transport=httpx.MockTransport(_handler),
    )
    plugins_root = tmp_path / "plugins_root"
    host = PluginHost(
        plugins_dir=plugins_root / "plugins",
        plugin_data_dir=plugins_root / "plugin_data",
        state_store=PluginStateStore.for_base_dir(plugins_root),
        catalog=PluginCatalog.from_manifests([]),
        dep_manager=dep_mgr,
        transport=httpx.MockTransport(_handler),
        bundled_plugins_dir=bundled_dir,
    )

    # Discovered in Explore with 0 plugin archive download bytes (only Layer B dep size)
    explore_ids = [m.id for m in host.list_explore()]
    assert "ameba.mock_vpn" in explore_ids
    assert host.get_net_install_size("ameba.mock_vpn") == len(dep_zip)

    win = QtMainWindow(
        settings={"last_update_check": int(time.time())},
        persist_settings=False,
        dep_manager=dep_mgr,
        plugin_host=host,
    )
    win.show()
    qt_app.processEvents()
    try:
        # Install from Explore tab in PluginsPage
        win.nav_rail.plugins_btn.click()
        qt_app.processEvents()
        page = win.plugins_page
        page.explore_tab_btn.click()
        qt_app.processEvents()

        assert "ameba.mock_vpn" in page.explore_cards
        page.explore_cards["ameba.mock_vpn"].install_btn.click()

        assert _wait_until(
            qt_app,
            lambda: host.is_active("ameba.mock_vpn") and page.active_install_count() == 0,
            timeout_s=6.0,
        )
        qt_app.processEvents()

        # Verify ONLY Layer B dep was downloaded; zero plugin-zip HTTP download occurred!
        assert requested_urls == [dep_spec.url]
        assert dep_mgr.is_installed("mock-wg", ">=1.0.0") is True

        # Dynamic sidebar button added with icon + title, and widget is LAZY until first click
        vpn_btn = win.nav_rail.plugin_tab_button("ameba.mock_vpn")
        assert vpn_btn is not None
        assert not vpn_btn.isHidden()
        assert not vpn_btn.icon().isNull()
        assert "Mock VPN Tunnel" in vpn_btn.text()

        widget_marker = plugins_root / "plugin_data" / "ameba.mock_vpn" / "widget_created.txt"
        assert not widget_marker.exists(), "create_widget() must be lazy until first click"

        # First click mounts the real QWidget into QStackedWidget
        vpn_btn.click()
        qt_app.processEvents()
        assert widget_marker.read_text(encoding="utf-8") == "created"
        current_w = win.page_stack.currentWidget()
        assert current_w is not None and current_w.objectName() == "MockVpnWidget"

        # Ctrl+K command palette merges & executes the plugin's command
        all_cmds = win._build_command_palette_items()
        matches = search_commands("Toggle Mock VPN", all_cmds)
        assert matches and matches[0].command_id == "plugin:ameba.mock_vpn:toggle_tunnel"
        win._execute_command_palette_item(matches[0])
        cmd_marker = plugins_root / "plugin_data" / "ameba.mock_vpn" / "cmd_ran.txt"
        assert cmd_marker.read_text(encoding="utf-8") == "toggled"

        # Deactivating while active cleans up sidebar button, stack widget, Ctrl+K command, and falls back
        host.deactivate("ameba.mock_vpn")
        qt_app.processEvents()
        assert win.nav_rail.plugin_tab_button("ameba.mock_vpn") is None
        assert win.page_stack.currentWidget() is not current_w
        assert not any(
            c.command_id == "plugin:ameba.mock_vpn:toggle_tunnel"
            for c in win._build_command_palette_items()
        )

        # Removing releases orphan dep and preserves source folder in bundled_dir so Explore shows it again
        removed_orphans = host.remove("ameba.mock_vpn", remove_orphan_deps=True)
        qt_app.processEvents()
        assert "mock-wg" in removed_orphans
        assert (bundled_dir / "ameba.mock_vpn" / "plugin.json").is_file()
        assert "ameba.mock_vpn" in {m.id for m in host.list_explore()}
    finally:
        _cleanup_window(win, qt_app)
        host.close()
        dep_mgr.close()


# ---------------------------------------------------------------------------
# 4. Crash containment when create_widget() raises
# ---------------------------------------------------------------------------


def test_crash_containment_on_create_widget_auto_disables_and_surfaces_banner(
    qt_app,
    tmp_path: Path,
) -> None:
    bundled_dir = tmp_path / "bundled_plugins"
    bundled_dir.mkdir()
    _write_mock_local_plugin(
        bundled_dir,
        plugin_id="ameba.crash_widget",
        name="Crashing Tab Plugin",
        crash_widget=True,
    )

    dep_mgr = DependencyManager(base_dir=tmp_path / "deps", catalog=DepCatalog.from_specs([]))
    plugins_root = tmp_path / "plugins_root"
    host = PluginHost(
        plugins_dir=plugins_root / "plugins",
        plugin_data_dir=plugins_root / "plugin_data",
        state_store=PluginStateStore.for_base_dir(plugins_root),
        catalog=PluginCatalog.from_manifests([]),
        dep_manager=dep_mgr,
        bundled_plugins_dir=bundled_dir,
    )
    host.install("ameba.crash_widget")
    assert host.is_active("ameba.crash_widget") is True

    win = QtMainWindow(
        settings={"last_update_check": int(time.time())},
        persist_settings=False,
        dep_manager=dep_mgr,
        plugin_host=host,
    )
    win.show()
    qt_app.processEvents()
    try:
        crash_btn = win.nav_rail.plugin_tab_button("ameba.crash_widget")
        assert crash_btn is not None

        # Clicking the crashing plugin tab must NOT crash MainWindow
        crash_btn.click()
        qt_app.processEvents()

        # Plugin is auto-disabled with last_error populated, sidebar button removed, canvas healthy
        rec = host.get_record("ameba.crash_widget")
        assert rec is not None
        assert rec.enabled is False
        assert rec.last_error is not None and "Simulated widget boom" in rec.last_error
        assert host.is_active("ameba.crash_widget") is False
        assert win.nav_rail.plugin_tab_button("ameba.crash_widget") is None
        assert win.page_stack.currentWidget() is not None
        assert not any(
            c.command_id == "plugin:ameba.crash_widget:crash.cmd"
            for c in win._build_command_palette_items()
        )

        # PluginsPage surfaces the error status pill and Details error banner cleanly
        win.nav_rail.plugins_btn.click()
        qt_app.processEvents()
        card = win.plugins_page.installed_cards["ameba.crash_widget"]
        assert card.status_pill.property("pillKind") == "danger"
        card.details_btn.click()
        qt_app.processEvents()
        assert not win.plugins_page.details_error_banner.isHidden()
        assert "Simulated widget boom" in win.plugins_page.details_error_summary.text()
    finally:
        _cleanup_window(win, qt_app)
        host.close()
        dep_mgr.close()


# ---------------------------------------------------------------------------
# 5. DependencyManager-first binary lookup & Converter optional_dep 1-click install
# ---------------------------------------------------------------------------


def test_dependency_manager_first_binary_lookup_and_converter_optional_dep_install(
    qt_app,
    tmp_path: Path,
) -> None:
    ffmpeg_zip, ffmpeg_sha = _make_dep_zip({
        "bin/ffmpeg.exe": b"managed-ffmpeg",
        "bin/ffprobe.exe": b"managed-ffprobe",
    })
    qjs_zip, qjs_sha = _make_dep_zip({"qjs.exe": b"managed-qjs"})
    gdl_zip, gdl_sha = _make_dep_zip({"gallery-dl.exe": b"managed-gallery-dl"})
    yt_zip, yt_sha = _make_dep_zip({"yt-dlp.exe": b"managed-yt-dlp"})
    pandoc_zip, pandoc_sha = _make_dep_zip({"pandoc.exe": b"managed-pandoc"})
    typst_zip, typst_sha = _make_dep_zip({"typst.exe": b"managed-typst"})

    specs = [
        DepSpec(
            id="ffmpeg",
            name="FFmpeg",
            version="7.1.1",
            update_policy="pinned",
            url="https://mock.local/deps/ffmpeg.zip",
            sha256=ffmpeg_sha,
            size_bytes=len(ffmpeg_zip),
            extract="zip",
            binaries={"ffmpeg": "bin/ffmpeg.exe", "ffprobe": "bin/ffprobe.exe"},
        ),
        DepSpec(
            id="qjs",
            name="QuickJS",
            version="2025.04.26",
            update_policy="pinned",
            url="https://mock.local/deps/qjs.zip",
            sha256=qjs_sha,
            size_bytes=len(qjs_zip),
            extract="zip",
            binaries={"qjs": "qjs.exe"},
        ),
        DepSpec(
            id="gallery-dl",
            name="gallery-dl",
            version="1.28.0",
            update_policy="rolling",
            url="https://mock.local/deps/gallery-dl.zip",
            sha256=gdl_sha,
            size_bytes=len(gdl_zip),
            extract="zip",
            binaries={"gallery-dl": "gallery-dl.exe"},
        ),
        DepSpec(
            id="yt-dlp",
            name="yt-dlp",
            version="2026.08.19",
            update_policy="rolling",
            url="https://mock.local/deps/yt-dlp.zip",
            sha256=yt_sha,
            size_bytes=len(yt_zip),
            extract="zip",
            binaries={"yt-dlp": "yt-dlp.exe"},
        ),
        DepSpec(
            id="pandoc",
            name="Pandoc",
            version="3.6.4",
            update_policy="pinned",
            url="https://mock.local/deps/pandoc.zip",
            sha256=pandoc_sha,
            size_bytes=len(pandoc_zip),
            extract="zip",
            binaries={"pandoc": "pandoc.exe"},
        ),
        DepSpec(
            id="typst",
            name="Typst",
            version="0.13.1",
            update_policy="pinned",
            url="https://mock.local/deps/typst.zip",
            sha256=typst_sha,
            size_bytes=len(typst_zip),
            extract="zip",
            binaries={"typst": "typst.exe"},
        ),
    ]
    payloads = {
        "https://mock.local/deps/ffmpeg.zip": ffmpeg_zip,
        "https://mock.local/deps/qjs.zip": qjs_zip,
        "https://mock.local/deps/gallery-dl.zip": gdl_zip,
        "https://mock.local/deps/yt-dlp.zip": yt_zip,
        "https://mock.local/deps/pandoc.zip": pandoc_zip,
        "https://mock.local/deps/typst.zip": typst_zip,
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        data = payloads[str(request.url)]
        return httpx.Response(200, content=data, headers={"Content-Length": str(len(data))})

    dep_mgr = DependencyManager(
        base_dir=tmp_path / "deps",
        catalog=DepCatalog.from_specs(specs),
        transport=httpx.MockTransport(_handler),
    )
    dep_mgr.acquire(
        "test.consumer",
        {
            "ffmpeg": ">=7.0",
            "qjs": ">=2025.0.0",
            "gallery-dl": ">=1.27.0",
            "yt-dlp": ">=2026.0.0",
            "pandoc": ">=3.0",
        },
    )

    # Managed binaries take priority over PATH / bundled fallbacks
    fake_path_dir = tmp_path / "fake_path"
    fake_path_dir.mkdir()
    for tool in ("ffmpeg.exe", "ffprobe.exe", "qjs.exe", "gallery-dl.exe", "yt-dlp.exe", "pandoc.exe", "typst.exe"):
        (fake_path_dir / tool).write_bytes(b"system-path-binary")

    config_paths.set_active_dep_manager(dep_mgr)
    try:
        with patch("ggu_vdod.config.paths.shutil.which", side_effect=lambda name: str(fake_path_dir / f"{name}.exe")):
            managed_ffmpeg = Path(config_paths.get_default_ffmpeg_path())
            managed_ffprobe = Path(config_paths.get_default_ffprobe_path())
            managed_qjs = Path(config_paths.get_default_qjs_path() or "")
            managed_gdl = Path(config_paths.get_default_gallery_dl_path() or "")
            managed_yt = Path(config_paths.get_default_yt_dlp_path() or "")
            managed_pandoc = Path(config_paths.get_default_pandoc_path() or "")

            assert managed_ffmpeg == dep_mgr.get_binary("ffmpeg", "ffmpeg")
            assert managed_ffprobe == dep_mgr.get_binary("ffmpeg", "ffprobe")
            assert Path(config_paths.get_default_ffmpeg_dir()) == managed_ffmpeg.parent
            assert managed_qjs == dep_mgr.get_binary("qjs", "qjs")
            assert managed_gdl == dep_mgr.get_binary("gallery-dl", "gallery-dl")
            assert managed_yt == dep_mgr.get_binary("yt-dlp", "yt-dlp")
            assert managed_pandoc == dep_mgr.get_binary("pandoc", "pandoc")
            # typst not installed yet in DependencyManager -> falls back cleanly to PATH
            assert Path(config_paths.get_default_typst_path() or "") == fake_path_dir / "typst.exe"

        # Converter 1-click optional_dep install trigger for missing typst
        plugins_root = tmp_path / "plugins_root"
        host = PluginHost(
            plugins_dir=plugins_root / "plugins",
            plugin_data_dir=plugins_root / "plugin_data",
            state_store=PluginStateStore.for_base_dir(plugins_root),
            catalog=PluginCatalog(cache_dir=plugins_root),
            dep_manager=dep_mgr,
            bundled_plugins_dir=PLUGINS_ROOT,
        )
        conv_ctx = host.get_active_context("ameba.converter")
        assert conv_ctx is not None

        sample_typ = tmp_path / "sample.typ"
        sample_typ.write_text("= Hello Typst\n", encoding="utf-8")

        with patch("ggu_vdod.config.paths.shutil.which", return_value=None):
            assert config_paths.get_default_typst_path() is None
            conv = ConverterWorkspaceWidget(plugin_ctx=conv_ctx)
            conv.show()
            qt_app.processEvents()
            try:
                conv.stage_files([sample_typ])
                conv._on_format_selected("PDF")
                qt_app.processEvents()

                assert not conv.optional_dep_banner.isHidden()
                assert conv.optional_dep_install_btn.isEnabled() is True
                assert "Typst" in conv.optional_dep_install_btn.text()

                # Trigger non-blocking 1-click install via ctx.deps.ensure_optional("typst")
                conv.optional_dep_install_btn.click()
                assert _wait_until(
                    qt_app,
                    lambda: dep_mgr.is_installed("typst", ">=0.12")
                    and conv.optional_dep_banner.isHidden(),
                    timeout_s=6.0,
                )
                assert Path(config_paths.get_default_typst_path() or "") == dep_mgr.get_binary("typst", "typst")
                conv_rec = host.get_record("ameba.converter")
                assert conv_rec is not None and "typst" in conv_rec.active_optional_deps
            finally:
                conv.shutdown()
                conv.deleteLater()
                qt_app.processEvents()
        host.close()
    finally:
        config_paths.set_active_dep_manager(None)
        dep_mgr.close()


# ---------------------------------------------------------------------------
# 6. Edge Cases: Multi-dynamic-tab index resync & non-QWidget crash containment
# ---------------------------------------------------------------------------


def test_multiple_dynamic_tabs_index_resync_and_non_qwidget_containment(
    qt_app,
    tmp_path: Path,
) -> None:
    bundled_dir = tmp_path / "bundled_plugins"
    bundled_dir.mkdir()
    _write_mock_local_plugin(bundled_dir, plugin_id="ameba.tab_alpha", name="Tab Alpha")
    _write_mock_local_plugin(bundled_dir, plugin_id="ameba.tab_beta", name="Tab Beta")

    bad_dir = bundled_dir / "ameba.bad_return"
    bad_dir.mkdir()
    (bad_dir / "plugin.json").write_text(
        json.dumps(
            {
                "id": "ameba.bad_return",
                "name": "Bad Return Plugin",
                "version": "0.1.0",
                "author": "AMEBA Studio",
                "tier": "official",
                "category": "tools",
                "surface": "workspace_tab",
                "description": "Returns non-QWidget from create_widget.",
                "icon": "icon.svg",
                "runtime": "python_sdk",
                "entry": "main:Plugin",
                "min_host_version": "0.5.0",
                "repo_url": "https://github.com/XerumGG/GGU_VDOD/tree/GGU_MainBranch/plugins/ameba.bad_return",
                "builtin": False,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (bad_dir / "icon.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="9"/></svg>\n',
        encoding="utf-8",
    )
    (bad_dir / "main.py").write_text(
        "from ggu_vdod.core.plugins import AmebaPlugin\n"
        "class Plugin(AmebaPlugin):\n"
        "    def on_activate(self, ctx): pass\n"
        "    def create_widget(self, ctx): return 'not-a-qwidget'\n"
        "    def on_deactivate(self): pass\n",
        encoding="utf-8",
    )

    dep_mgr = DependencyManager(base_dir=tmp_path / "deps", catalog=DepCatalog.from_specs([]))
    plugins_root = tmp_path / "plugins_root"
    host = PluginHost(
        plugins_dir=plugins_root / "plugins",
        plugin_data_dir=plugins_root / "plugin_data",
        state_store=PluginStateStore.for_base_dir(plugins_root),
        catalog=PluginCatalog.from_manifests([]),
        dep_manager=dep_mgr,
        bundled_plugins_dir=bundled_dir,
    )
    host.install("ameba.tab_alpha")
    host.install("ameba.tab_beta")
    host.install("ameba.bad_return")

    win = QtMainWindow(
        settings={"last_update_check": int(time.time())},
        persist_settings=False,
        dep_manager=dep_mgr,
        plugin_host=host,
    )
    win.show()
    qt_app.processEvents()
    try:
        # Remove first dynamic tab (tab_alpha) -> tab_beta must re-sync its stacked index cleanly
        host.deactivate("ameba.tab_alpha")
        qt_app.processEvents()
        assert win.nav_rail.plugin_tab_button("ameba.tab_alpha") is None

        beta_btn = win.nav_rail.plugin_tab_button("ameba.tab_beta")
        assert beta_btn is not None
        beta_btn.click()
        qt_app.processEvents()
        assert win.page_stack.currentWidget() is not None
        assert win.page_stack.currentWidget().objectName() == "MockVpnWidget"

        # Clicking bad_return (returns str instead of QWidget) must NOT crash and auto-disables
        bad_btn = win.nav_rail.plugin_tab_button("ameba.bad_return")
        assert bad_btn is not None
        bad_btn.click()
        qt_app.processEvents()
        assert host.is_active("ameba.bad_return") is False
        bad_rec = host.get_record("ameba.bad_return")
        assert bad_rec is not None and bad_rec.enabled is False
        assert bad_rec.last_error is not None and "expected QWidget" in bad_rec.last_error
        assert win.nav_rail.plugin_tab_button("ameba.bad_return") is None
    finally:
        _cleanup_window(win, qt_app)
        host.close()
        dep_mgr.close()


# ---------------------------------------------------------------------------
# 7. Hardening regressions: None-widget recursion guard, crash event ordering,
#    stale Ctrl+K guard, qjs runtime precedence, config isolation, tab reorder,
#    and Converter Pandoc .rst->PDF optional-dep retry
# ---------------------------------------------------------------------------


def test_none_widget_with_all_builtins_disabled_no_recursion_and_crash_notice(
    qt_app,
    tmp_path: Path,
) -> None:
    import shutil

    bundled_dir = tmp_path / "bundled_plugins"
    shutil.copytree(PLUGINS_ROOT, bundled_dir)

    null_dir = bundled_dir / "ameba.null_tab"
    null_dir.mkdir()
    (null_dir / "plugin.json").write_text(
        json.dumps(
            {
                "id": "ameba.null_tab",
                "name": "Null Tab Plugin",
                "version": "0.1.0",
                "author": "AMEBA Studio",
                "tier": "official",
                "category": "tools",
                "surface": "workspace_tab",
                "description": "Returns None from create_widget.",
                "icon": "icon.svg",
                "runtime": "python_sdk",
                "entry": "main:Plugin",
                "min_host_version": "0.5.0",
                "repo_url": "https://github.com/XerumGG/GGU_VDOD/tree/GGU_MainBranch/plugins/ameba.null_tab",
                "builtin": False,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (null_dir / "icon.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="9"/></svg>\n',
        encoding="utf-8",
    )
    (null_dir / "main.py").write_text(
        "from ggu_vdod.core.plugins import AmebaPlugin\n"
        "class Plugin(AmebaPlugin):\n"
        "    def on_activate(self, ctx): pass\n"
        "    def create_widget(self, ctx): return None\n"
        "    def on_deactivate(self): pass\n",
        encoding="utf-8",
    )

    dep_mgr = DependencyManager(base_dir=tmp_path / "deps", catalog=DepCatalog.from_specs([]))
    plugins_root = tmp_path / "plugins_root"
    host = PluginHost(
        plugins_dir=plugins_root / "plugins",
        plugin_data_dir=plugins_root / "plugin_data",
        state_store=PluginStateStore.for_base_dir(plugins_root),
        catalog=PluginCatalog.from_manifests([]),
        dep_manager=dep_mgr,
        bundled_plugins_dir=bundled_dir,
    )
    host.install("ameba.null_tab")
    host.deactivate("ameba.downloader")
    host.deactivate("ameba.images")
    host.deactivate("ameba.converter")
    if host.is_active("ameba.file_viewer"):
        host.deactivate("ameba.file_viewer")

    # Startup fallback must NOT raise RecursionError; auto-disables null_tab and falls back to Sessions (1)
    win = QtMainWindow(
        settings={"last_update_check": int(time.time())},
        persist_settings=False,
        dep_manager=dep_mgr,
        plugin_host=host,
    )
    win.show()
    qt_app.processEvents()
    try:
        assert host.is_active("ameba.null_tab") is False
        rec = host.get_record("ameba.null_tab")
        assert rec is not None and rec.enabled is False
        assert rec.last_error is not None and "expected QWidget" in rec.last_error
        assert win.nav_rail.plugin_tab_button("ameba.null_tab") is None
        assert win.page_stack.currentIndex() == 1  # Sessions fallback

        # Opening PluginsPage surfaces the pending widget crash notice in its feedback banner
        win.nav_rail.plugins_btn.click()
        qt_app.processEvents()
        assert not win.plugins_page.feedback_label.isHidden()
        assert "Null Tab Plugin" in win.plugins_page.feedback_label.text()
    finally:
        _cleanup_window(win, qt_app)
        host.close()
        dep_mgr.close()


def test_crash_event_ordering_stay_on_current_page_stale_cmd_and_tab_reorder(
    qt_app,
    tmp_path: Path,
) -> None:
    bundled_dir = tmp_path / "bundled_plugins"
    bundled_dir.mkdir()
    _write_mock_local_plugin(bundled_dir, plugin_id="ameba.tab_alpha", name="Tab Alpha")
    _write_mock_local_plugin(bundled_dir, plugin_id="ameba.tab_beta", name="Tab Beta")

    # Plugin that raises in BOTH create_widget() AND on_deactivate()
    double_boom = bundled_dir / "ameba.double_boom"
    double_boom.mkdir()
    (double_boom / "plugin.json").write_text(
        json.dumps(
            {
                "id": "ameba.double_boom",
                "name": "Double Boom",
                "version": "0.1.0",
                "author": "AMEBA Studio",
                "tier": "official",
                "category": "tools",
                "surface": "workspace_tab",
                "description": "Raises in create_widget and on_deactivate.",
                "icon": "icon.svg",
                "runtime": "python_sdk",
                "entry": "main:Plugin",
                "min_host_version": "0.5.0",
                "repo_url": "https://github.com/XerumGG/GGU_VDOD/tree/GGU_MainBranch/plugins/ameba.double_boom",
                "builtin": False,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (double_boom / "icon.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="9"/></svg>\n',
        encoding="utf-8",
    )
    (double_boom / "main.py").write_text(
        "from ggu_vdod.core.plugins import AmebaPlugin\n"
        "class Plugin(AmebaPlugin):\n"
        "    def on_activate(self, ctx):\n"
        "        ctx.commands.register('boom_cmd', 'Boom Cmd', lambda: None)\n"
        "    def create_widget(self, ctx):\n"
        "        raise RuntimeError('primary create_widget boom')\n"
        "    def on_deactivate(self):\n"
        "        raise RuntimeError('secondary deactivate boom')\n",
        encoding="utf-8",
    )

    dep_mgr = DependencyManager(base_dir=tmp_path / "deps", catalog=DepCatalog.from_specs([]))
    plugins_root = tmp_path / "plugins_root"
    host = PluginHost(
        plugins_dir=plugins_root / "plugins",
        plugin_data_dir=plugins_root / "plugin_data",
        state_store=PluginStateStore.for_base_dir(plugins_root),
        catalog=PluginCatalog.from_manifests([]),
        dep_manager=dep_mgr,
        bundled_plugins_dir=bundled_dir,
    )
    host.install("ameba.tab_alpha")
    host.install("ameba.tab_beta")
    host.install("ameba.double_boom")

    observed_create_errors: list[tuple[bool, int, str | None]] = []

    def _observer(event: str, plugin_id: str, details: dict) -> None:
        if event == "error" and plugin_id == "ameba.double_boom" and details.get("phase") == "create_widget":
            rec = host.get_record(plugin_id)
            boom_cmds = [c for c in host.list_active_commands() if c.plugin_id == plugin_id]
            observed_create_errors.append(
                (host.is_active(plugin_id), len(boom_cmds), rec.last_error if rec else None)
            )

    host.subscribe(_observer)

    win = QtMainWindow(
        settings={"last_update_check": int(time.time())},
        persist_settings=False,
        dep_manager=dep_mgr,
        plugin_host=host,
    )
    win.show()
    qt_app.processEvents()
    try:
        # 1. Dynamic tab reorder via host.set_tab_order() updates NavigationRail layout live
        host.set_tab_order(["ameba.tab_beta", "ameba.tab_alpha", "ameba.double_boom"])
        qt_app.processEvents()
        layout_ids = [
            win.nav_rail._dynamic_plugins_layout.itemAt(i).widget().property("plugin_id")
            for i in range(win.nav_rail._dynamic_plugins_layout.count())
        ]
        assert layout_ids[:2] == ["ameba.tab_beta", "ameba.tab_alpha"]

        # 2. Stale Ctrl+K plugin command is NOT executed after plugin deactivation
        alpha_cmds = [
            c
            for c in win._build_command_palette_items()
            if c.command_id == "plugin:ameba.tab_alpha:toggle_tunnel"
        ]
        assert len(alpha_cmds) == 1
        host.deactivate("ameba.tab_alpha")
        qt_app.processEvents()
        win._execute_command_palette_item(alpha_cmds[0])
        assert not (plugins_root / "plugin_data" / "ameba.tab_alpha" / "cmd_ran.txt").exists()

        # 3. Clicking crashing tab from Images (4) keeps user on Images (4), emits error AFTER deactivation,
        #    and preserves primary create_widget error even when on_deactivate also raises
        win.set_active_page(4)
        qt_app.processEvents()
        assert win.page_stack.currentIndex() == 4

        boom_btn = win.nav_rail.plugin_tab_button("ameba.double_boom")
        assert boom_btn is not None
        boom_btn.click()
        qt_app.processEvents()

        assert observed_create_errors == [
            (False, 0, "RuntimeError: primary create_widget boom")
        ]
        assert win.page_stack.currentIndex() == 4  # stayed on Images instead of jumping to Downloader
        assert win.nav_rail.images_btn.isChecked() is True
    finally:
        _cleanup_window(win, qt_app)
        host.close()
        dep_mgr.close()


def test_qjs_runtime_precedence_config_isolation_and_pandoc_rst_retry(
    qt_app,
    tmp_path: Path,
) -> None:
    from ggu_vdod.download.engine import _collect_js_runtimes

    # 1. _collect_js_runtimes() must prefer DependencyManager qjs over PATH qjs
    managed_qjs = tmp_path / "managed_qjs.exe"
    path_qjs = tmp_path / "path_qjs.exe"
    managed_qjs.write_bytes(b"managed")
    path_qjs.write_bytes(b"system")
    with patch("ggu_vdod.download.engine.get_default_qjs_path", return_value=str(managed_qjs)), patch(
        "shutil.which",
        side_effect=lambda name: str(path_qjs) if name == "qjs" else None,
    ):
        runtimes = _collect_js_runtimes()
        assert runtimes["quickjs"]["path"] == str(managed_qjs)

    # 2. _ACTIVE_CONFIG_DIR isolation: must NOT fall through to real %LOCALAPPDATA% deps
    prev_cfg_override = config_paths.get_active_config_dir_override()
    prev_dep_mgr = config_paths.get_active_dep_manager()
    try:
        config_paths.set_active_dep_manager(None)
        config_paths.set_active_config_dir(str(tmp_path / "isolated_cfg"))
        with patch.dict(os.environ, {"AMEBA_DEPS_DIR": ""}, clear=False):
            assert config_paths._resolve_dep_manager_for_lookup() is None
    finally:
        config_paths.set_active_config_dir(prev_cfg_override)
        config_paths.set_active_dep_manager(prev_dep_mgr)

    # 3. Converter Pandoc optional_dep banner for .rst -> PDF with failure + retry recovery
    pandoc_zip, pandoc_sha = _make_dep_zip({"pandoc.exe": b"managed-pandoc"})
    pandoc_spec = DepSpec(
        id="pandoc",
        name="Pandoc",
        version="3.6.4",
        update_policy="pinned",
        url="https://mock.local/deps/pandoc.zip",
        sha256=pandoc_sha,
        size_bytes=len(pandoc_zip),
        extract="zip",
        binaries={"pandoc": "pandoc.exe"},
    )
    attempts = {"count": 0}

    def _flaky_handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            return httpx.Response(200, content=b"corrupted-payload", headers={"Content-Length": "17"})
        return httpx.Response(200, content=pandoc_zip, headers={"Content-Length": str(len(pandoc_zip))})

    dep_mgr = DependencyManager(
        base_dir=tmp_path / "deps_retry",
        catalog=DepCatalog.from_specs([pandoc_spec]),
        transport=httpx.MockTransport(_flaky_handler),
    )
    plugins_root = tmp_path / "plugins_retry"
    host = PluginHost(
        plugins_dir=plugins_root / "plugins",
        plugin_data_dir=plugins_root / "plugin_data",
        state_store=PluginStateStore.for_base_dir(plugins_root),
        catalog=PluginCatalog(cache_dir=plugins_root),
        dep_manager=dep_mgr,
        bundled_plugins_dir=PLUGINS_ROOT,
    )
    conv_ctx = host.get_active_context("ameba.converter")
    assert conv_ctx is not None

    sample_ipynb = tmp_path / "notebook.ipynb"
    sample_ipynb.write_text('{"cells": [], "metadata": {}, "nbformat": 4, "nbformat_minor": 5}\n', encoding="utf-8")

    config_paths.set_active_dep_manager(dep_mgr)
    try:
        with patch("ggu_vdod.config.paths.shutil.which", return_value=None):
            conv = ConverterWorkspaceWidget(plugin_ctx=conv_ctx)
            conv.show()
            qt_app.processEvents()
            try:
                conv.stage_files([sample_ipynb])
                conv._on_format_selected("PDF")
                qt_app.processEvents()

                assert not conv.optional_dep_banner.isHidden()
                assert "Pandoc" in conv.optional_dep_install_btn.text()

                # Attempt 1 fails SHA-256 -> banner shows error and re-enables button for retry
                conv.optional_dep_install_btn.click()
                assert _wait_until(
                    qt_app,
                    lambda: attempts["count"] == 1
                    and conv.optional_dep_install_btn.isEnabled()
                    and not conv.optional_dep_banner.isHidden(),
                    timeout_s=6.0,
                )
                assert "Pandoc" in conv.optional_dep_label.text()

                # Attempt 2 succeeds -> banner hides and Pandoc is installed
                conv.optional_dep_install_btn.click()
                assert _wait_until(
                    qt_app,
                    lambda: dep_mgr.is_installed("pandoc", ">=3.0")
                    and conv.optional_dep_banner.isHidden(),
                    timeout_s=6.0,
                )
            finally:
                conv.shutdown()
                conv.deleteLater()
                qt_app.processEvents()
    finally:
        config_paths.set_active_dep_manager(None)
        host.close()
        dep_mgr.close()


