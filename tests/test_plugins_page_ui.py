"""Offscreen PySide6 tests for Windhawk-style PluginsPage UI, sidebar entry, and Storage & Dependencies."""

from __future__ import annotations

import ast
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import threading
import time
import zipfile
from unittest.mock import patch

import httpx
import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QApplication

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from ggu_vdod.core.deps import DepCatalog, DependencyManager, DepSpec
from ggu_vdod.core.plugins import (
    AmebaPlugin,
    PluginCatalog,
    PluginHost,
    PluginManifest,
    PluginStateStore,
    contains_emoji,
)
from ggu_vdod.services.i18n import LOCALES_DIR, i18n
from ggu_vdod.ui.qt.application import create_qt_application
from ggu_vdod.ui.qt.main_window import QtMainWindow
from ggu_vdod.ui.qt.plugins_page import PluginsPage, RemovePluginDialog, StorageDependenciesWidget
from ggu_vdod.ui.qt.theme import THEME_PRESETS, apply_theme


def _make_plugin_zip(plugin_id: str, manifest_dict: dict, plugin_py_source: str) -> tuple[bytes, str]:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("plugin.json", json.dumps(manifest_dict, indent=2))
        zf.writestr("plugin_mod.py", plugin_py_source)
    data = buf.getvalue()
    return data, hashlib.sha256(data).hexdigest()


def _make_dep_zip(binary_name: str, payload: bytes = b"fake-binary-bytes") -> tuple[bytes, str]:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(binary_name, payload)
    data = buf.getvalue()
    return data, hashlib.sha256(data).hexdigest()


class _FakeBuiltinPlugin(AmebaPlugin):
    def __init__(self) -> None:
        self.activated_count = 0
        self.deactivated_count = 0

    def on_activate(self, ctx) -> None:
        self.activated_count += 1

    def on_deactivate(self) -> None:
        self.deactivated_count += 1


class _CrashingBuiltinPlugin(AmebaPlugin):
    def on_activate(self, ctx) -> None:
        raise RuntimeError("Simulated plugin activation crash\nTraceback line 2")

    def on_deactivate(self) -> None:
        pass


def _wait_until(qt_app: QApplication, predicate, timeout_s: float = 5.0) -> bool:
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
    yield app
    app.setLayoutDirection(prev_dir)
    try:
        i18n.set_language(prev_lang, save_pref=False)
    except Exception:
        pass
    apply_theme(app, THEME_PRESETS["Dark"])


def _build_isolated_host_and_deps(
    tmp_path: Path,
    *,
    download_gate: threading.Event | None = None,
    slow_chunk_delay_s: float = 0.0,
) -> tuple[DependencyManager, PluginHost, dict]:
    """Create isolated DependencyManager + PluginHost with httpx.MockTransport (zero real network)."""
    dep_zip, dep_sha = _make_dep_zip("demo_tool.exe", b"D" * 4096)
    dep_spec = DepSpec(
        id="demo-tool",
        name="Demo Tool",
        version="2.0.0",
        update_policy="rolling",
        url="https://mock.local/deps/demo-tool-2.0.0.zip",
        sha256=dep_sha,
        size_bytes=len(dep_zip),
        extract="zip",
        binaries={"demo-tool": "demo_tool.exe"},
    )
    opt_dep_spec = DepSpec(
        id="opt-helper",
        name="Optional Helper",
        version="1.2.0",
        update_policy="pinned",
        url="https://mock.local/deps/opt-helper-1.2.0.zip",
        sha256="0" * 64,
        size_bytes=2048,
        extract="zip",
        binaries={"opt-helper": "opt_helper.exe"},
    )

    plugin_source = (
        "from ggu_vdod.core.plugins.sdk import AmebaPlugin\n"
        "class MockPlugin(AmebaPlugin):\n"
        "    def on_activate(self, ctx):\n"
        "        self.ctx = ctx\n"
        "    def on_deactivate(self):\n"
        "        pass\n"
    )

    explore_manifest_dict = {
        "id": "community.alpha_tools",
        "name": "Alpha Media Helper",
        "version": "1.3.0",
        "author": "Community Dev",
        "tier": "community",
        "category": "documents",
        "surface": "extension",
        "description": "Community extension for batch document metadata inspection and tagging.",
        "icon": "pdf_toolkit.svg",
        "runtime": "python_sdk",
        "entry": "plugin_mod:MockPlugin",
        "min_host_version": "0.5.0",
        "required_deps": {"demo-tool": ">=1.0.0"},
        "optional_deps": {"opt-helper": ">=1.0.0"},
        "capabilities": ["filesystem", "network", "global_hotkey", "elevated_helper"],
        "repo_url": "https://github.com/ameba-studio/alpha-media-helper",
        "builtin": False,
        "i18n": {
            "en": {
                "name": "Alpha Media Helper",
                "description": "Community extension for batch document metadata inspection and tagging.",
            },
            "ar": {
                "name": "مساعد الوسائط ألفا",
                "description": "امتداد مجتمعي لفحص بيانات المستندات محلياً.",
            },
        },
    }
    plugin_zip, plugin_sha = _make_plugin_zip("community.alpha_tools", explore_manifest_dict, plugin_source)
    explore_manifest_dict["download_url"] = "https://mock.local/plugins/community.alpha_tools-1.3.0.zip"
    explore_manifest_dict["sha256"] = plugin_sha
    explore_manifest_dict["size_bytes"] = len(plugin_zip)

    explore_manifest = PluginManifest.from_dict(explore_manifest_dict)

    second_explore_manifest = PluginManifest(
        id="ameba.bg_watcher",
        name="Clipboard Relay Service",
        version="0.9.0",
        author="AMEBA Studio",
        tier="official",
        category="network",
        surface="background_service",
        description="Official background service for local LAN media relay.",
        icon="ggu_vpn.svg",
        runtime="python_sdk",
        entry="plugin_mod:MockPlugin",
        min_host_version="0.5.0",
        required_deps={},
        optional_deps={},
        capabilities=["network"],
        repo_url="https://github.com/ameba-studio/ameba-plugins",
        builtin=False,
        download_url="https://mock.local/plugins/ameba.bg_watcher-0.9.0.zip",
        sha256=plugin_sha,
        size_bytes=128 * 1024,
    )

    builtin_manifest = PluginManifest(
        id="ameba.mock_builtin",
        name="Built-in Media Pack",
        version="1.0.0",
        author="AMEBA Studio",
        tier="official",
        category="media",
        surface="workspace_tab",
        description="Core built-in media workspace plugin.",
        icon="downloader.svg",
        runtime="python_sdk",
        entry="ggu_vdod.plugins.mock:MockBuiltin",
        min_host_version="0.5.0",
        required_deps={},
        optional_deps={},
        capabilities=["filesystem"],
        repo_url="https://github.com/ameba-studio/ameba-studio",
        builtin=True,
    )

    crash_manifest = PluginManifest(
        id="ameba.crashing_pack",
        name="Broken Diagnostic Pack",
        version="0.2.0",
        author="AMEBA Studio",
        tier="official",
        category="network",
        surface="background_service",
        description="Plugin that fails during activation to test error banner rendering.",
        icon="puzzle.svg",
        runtime="python_sdk",
        entry="ggu_vdod.plugins.crash:CrashPlugin",
        min_host_version="0.5.0",
        required_deps={"demo-tool": ">=1.0.0"},
        optional_deps={"opt-helper": ">=1.0.0"},
        capabilities=["filesystem", "network", "global_hotkey", "elevated_helper"],
        repo_url="https://github.com/ameba-studio/ameba-studio",
        builtin=True,
    )

    class _ChunkedStream(httpx.SyncByteStream):
        def __init__(self, payload: bytes) -> None:
            self._payload = payload

        def __iter__(self):
            chunk_sz = 512
            for start in range(0, len(self._payload), chunk_sz):
                if download_gate is not None:
                    download_gate.wait(timeout=5.0)
                if slow_chunk_delay_s > 0:
                    time.sleep(slow_chunk_delay_s)
                yield self._payload[start : start + chunk_sz]

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == dep_spec.url:
            return httpx.Response(
                200,
                headers={"Content-Length": str(len(dep_zip))},
                stream=_ChunkedStream(dep_zip),
            )
        if url == explore_manifest.download_url:
            return httpx.Response(
                200,
                headers={"Content-Length": str(len(plugin_zip))},
                stream=_ChunkedStream(plugin_zip),
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(_handler)
    deps_dir = tmp_path / "deps"
    plugins_root = tmp_path / "plugins_root"

    dep_catalog = DepCatalog.from_specs([dep_spec, opt_dep_spec], cache_dir=deps_dir)
    dep_manager = DependencyManager(
        base_dir=deps_dir,
        catalog=dep_catalog,
        transport=transport,
        chunk_size=512,
    )

    plugin_catalog = PluginCatalog.from_manifests(
        [builtin_manifest, explore_manifest, second_explore_manifest],
        cache_dir=plugins_root,
    )
    plugin_host = PluginHost(
        plugins_dir=plugins_root / "plugins",
        plugin_data_dir=plugins_root / "plugin_data",
        state_store=PluginStateStore.for_base_dir(plugins_root),
        catalog=plugin_catalog,
        dep_manager=dep_manager,
        transport=transport,
        chunk_size=512,
    )

    builtin_instance = _FakeBuiltinPlugin()
    plugin_host.register_builtin(builtin_manifest, lambda: builtin_instance, auto_enable=True)

    meta = {
        "builtin_instance": builtin_instance,
        "builtin_manifest": builtin_manifest,
        "explore_manifest": explore_manifest,
        "second_explore_manifest": second_explore_manifest,
        "crash_manifest": crash_manifest,
        "dep_spec": dep_spec,
        "plugin_zip": plugin_zip,
        "plugin_sha": plugin_sha,
    }
    return dep_manager, plugin_host, meta


def test_sidebar_plugins_button_navigation_and_startup_sweep(qt_app, tmp_path):
    """1. Clicking + Plugins in MainWindow swaps canvas to PluginsPage and back to Converter cleanly."""
    deps_dir = tmp_path / "deps"
    staging_dir = deps_dir / ".staging"
    staging_dir.mkdir(parents=True, exist_ok=True)
    stale_part = staging_dir / "old-engine-1.0.part"
    stale_part.write_bytes(b"stale")

    win = QtMainWindow(
        settings={"last_update_check": int(time.time())},
        persist_settings=False,
        deps_base_dir=deps_dir,
        plugins_base_dir=tmp_path / "plugins_root",
    )
    win.show()
    qt_app.processEvents()
    try:
        # Startup swept stale staging file in injected deps dir without touching real %LOCALAPPDATA%
        assert not stale_part.exists()
        assert win.dep_manager._base_dir == deps_dir

        rail = win.nav_rail
        rail_layout = rail.layout()
        # + Plugins is pinned directly above the footer divider and Advanced button
        assert rail_layout.indexOf(rail.plugins_btn) < rail_layout.indexOf(rail._footer_sep)
        assert rail_layout.indexOf(rail._footer_sep) < rail_layout.indexOf(rail.advanced_btn)
        assert not rail.plugins_btn.icon().isNull()
        assert rail.plugins_badge.isVisible() is False

        # Clicking + Plugins switches stacked canvas to PluginsPage (index 5)
        rail.plugins_btn.click()
        qt_app.processEvents()
        assert win.page_stack.currentIndex() == 5
        assert isinstance(win.page_stack.currentWidget(), PluginsPage)
        assert win.page_stack.currentWidget() is win.plugins_page
        assert rail.plugins_btn.isChecked() is True

        # Switching to Converter and back works cleanly
        rail.converter_btn.click()
        qt_app.processEvents()
        assert win.page_stack.currentIndex() == 3
        assert win.page_stack.currentWidget() is win.converter_widget
        assert rail.plugins_btn.isChecked() is False

        rail.plugins_btn.click()
        qt_app.processEvents()
        assert win.page_stack.currentIndex() == 5
        assert win.page_stack.currentWidget() is win.plugins_page
    finally:
        _cleanup_window(win, qt_app)


def test_installed_explore_tabs_live_filters_caching_and_sort(qt_app, tmp_path):
    """2. Installed & Explore populate from PluginHost; search, category, surface, and sort toggle visibility."""
    dep_mgr, host, _meta = _build_isolated_host_and_deps(tmp_path)
    page = PluginsPage(host, dep_mgr)
    page.resize(1100, 720)
    page.show()
    qt_app.processEvents()

    try:
        # Initially on Installed tab with 1 built-in plugin
        assert page.active_tab == "installed"
        assert "1" in page.installed_tab_btn.text()
        assert "ameba.mock_builtin" in page.installed_cards
        builtin_card = page.installed_cards["ameba.mock_builtin"]
        assert builtin_card.isVisible() is True
        assert builtin_card.remove_btn.isVisible() is False
        assert builtin_card.status_pill.text() == "Built-in"

        # Switch to Explore tab
        page.explore_tab_btn.click()
        qt_app.processEvents()
        assert page.active_tab == "explore"
        assert set(page.explore_cards.keys()) == {
            "ameba.mock_builtin",
            "community.alpha_tools",
            "ameba.bg_watcher",
        }
        alpha_card = page.explore_cards["community.alpha_tools"]
        watcher_card = page.explore_cards["ameba.bg_watcher"]
        builtin_explore_card = page.explore_cards["ameba.mock_builtin"]
        assert builtin_explore_card.status_pill.text() == "Installed"
        assert alpha_card.status_pill.text() == "Community"
        assert watcher_card.status_pill.text() == "Official"

        # Snapshot card object identities to verify filtering toggles visibility without recreating widgets
        card_ids_before = {k: id(v) for k, v in page.explore_cards.items()}

        # Live search filter
        page.search_input.setText("alpha")
        qt_app.processEvents()
        assert alpha_card.isVisible() is True
        assert watcher_card.isVisible() is False
        assert builtin_explore_card.isVisible() is False
        assert {k: id(v) for k, v in page.explore_cards.items()} == card_ids_before

        # Clear search, filter by category = network
        page.search_input.clear()
        net_idx = page.category_combo.findData("network")
        assert net_idx >= 0
        page.category_combo.setCurrentIndex(net_idx)
        qt_app.processEvents()
        assert watcher_card.isVisible() is True
        assert alpha_card.isVisible() is False

        # Reset category, filter by surface = extension
        page.category_combo.setCurrentIndex(0)
        ext_idx = page.surface_combo.findData("extension")
        assert ext_idx >= 0
        page.surface_combo.setCurrentIndex(ext_idx)
        qt_app.processEvents()
        assert alpha_card.isVisible() is True
        assert watcher_card.isVisible() is False

        # Reset surface and verify sort Official First places official before community
        page.surface_combo.setCurrentIndex(0)
        off_idx = page.sort_combo.findData("official_first")
        assert off_idx >= 0
        page.sort_combo.setCurrentIndex(off_idx)
        qt_app.processEvents()
        ordered_widgets = [
            page._grid_layout.itemAt(i).widget()
            for i in range(page._grid_layout.count())
            if page._grid_layout.itemAt(i) is not None
        ]
        ordered_ids = [w.plugin_id for w in ordered_widgets if w is not None]
        assert ordered_ids.index("ameba.bg_watcher") < ordered_ids.index("community.alpha_tools")

        # Empty search match displays empty state cleanly
        page.search_input.setText("nonexistent_plugin_xyz")
        qt_app.processEvents()
        assert page.empty_state_label.isVisible() is True
    finally:
        page.shutdown()
        page.close()
        host.close()
        dep_mgr.close()


def test_installed_toggle_activates_and_deactivates_live(qt_app, tmp_path):
    """3. Toggle switch on an installed card calls activate()/deactivate() and updates UI state live."""
    dep_mgr, host, meta = _build_isolated_host_and_deps(tmp_path)
    builtin_inst = meta["builtin_instance"]
    page = PluginsPage(host, dep_mgr)
    page.show()
    qt_app.processEvents()

    try:
        card = page.installed_cards["ameba.mock_builtin"]
        assert card.enable_toggle.isChecked() is True
        assert host.is_active("ameba.mock_builtin") is True

        # Toggle OFF -> deactivate()
        card.enable_toggle.click()
        qt_app.processEvents()
        assert host.is_active("ameba.mock_builtin") is False
        assert host.get_record("ameba.mock_builtin").enabled is False
        assert builtin_inst.deactivated_count == 1
        assert page.installed_cards["ameba.mock_builtin"].enable_toggle.isChecked() is False

        # Toggle ON -> activate()
        page.installed_cards["ameba.mock_builtin"].enable_toggle.click()
        qt_app.processEvents()
        assert host.is_active("ameba.mock_builtin") is True
        assert host.get_record("ameba.mock_builtin").enabled is True
        assert builtin_inst.activated_count == 2
        assert page.installed_cards["ameba.mock_builtin"].enable_toggle.isChecked() is True
    finally:
        page.shutdown()
        page.close()
        host.close()
        dep_mgr.close()


def test_async_install_progress_status_mirror_and_remove(qt_app, tmp_path):
    """4a. Clicking Install runs async worker, updates card + status bar + sidebar badge, moves into Installed."""
    dep_mgr, host, _meta = _build_isolated_host_and_deps(tmp_path, slow_chunk_delay_s=0.005)
    win = QtMainWindow(
        settings={"last_update_check": int(time.time())},
        persist_settings=False,
        dep_manager=dep_mgr,
        plugin_host=host,
    )
    win.show()
    qt_app.processEvents()
    try:
        win.nav_rail.plugins_btn.click()
        qt_app.processEvents()
        page = win.plugins_page
        page.explore_tab_btn.click()
        qt_app.processEvents()

        alpha_card = page.explore_cards["community.alpha_tools"]
        assert alpha_card.install_btn.isEnabled() is True

        status_updates: list[tuple[str, float, bool]] = []
        page.install_status_changed.connect(lambda s, p, a: status_updates.append((s, p, a)))

        # Start async install and immediately switch to Converter — install must NOT cancel
        alpha_card.install_btn.click()
        qt_app.processEvents()
        assert alpha_card.footer_stack.currentIndex() == 1
        assert win.nav_rail.plugins_badge.isVisible() is True
        assert win.nav_rail.plugins_badge.text() == "1"
        assert "Alpha Media Helper" in win.transfer_status.status_label.text()

        win.nav_rail.converter_btn.click()
        qt_app.processEvents()
        assert win.page_stack.currentIndex() == 3

        assert _wait_until(
            qt_app,
            lambda: host.get_record("community.alpha_tools") is not None and page.active_install_count() == 0,
            timeout_s=6.0,
        )
        assert any(active for _, _, active in status_updates)
        assert host.is_active("community.alpha_tools") is True
        assert dep_mgr.is_installed("demo-tool", ">=1.0.0") is True
        assert win.nav_rail.plugins_badge.isVisible() is False

        # Switch back to Plugins -> Installed tab now includes community.alpha_tools with Remove button
        win.nav_rail.plugins_btn.click()
        qt_app.processEvents()
        page.installed_tab_btn.click()
        qt_app.processEvents()
        assert "community.alpha_tools" in page.installed_cards
        installed_alpha = page.installed_cards["community.alpha_tools"]
        assert installed_alpha.remove_btn.isVisible() is True

        # Remove dialog defaults to "Also remove unused dependencies" checked
        dlg = RemovePluginDialog("Alpha Media Helper")
        assert dlg.remove_unused_deps() is True
        dlg.close()

        with patch.object(page, "_confirm_remove_plugin", return_value=(True, True)):
            installed_alpha.remove_btn.click()
            qt_app.processEvents()

        assert host.get_record("community.alpha_tools") is None
        assert "community.alpha_tools" not in page.installed_cards
        assert dep_mgr.is_installed("demo-tool") is False
    finally:
        _cleanup_window(win, qt_app)
        host.close()
        dep_mgr.close()


def test_async_install_cancellation(qt_app, tmp_path):
    """4b. Clicking Cancel aborts in-flight mocked plugin installation cleanly."""
    gate = threading.Event()
    dep_mgr, host, _meta = _build_isolated_host_and_deps(tmp_path, download_gate=gate)
    page = PluginsPage(host, dep_mgr)
    page.show()
    qt_app.processEvents()

    try:
        page.explore_tab_btn.click()
        qt_app.processEvents()
        alpha_card = page.explore_cards["community.alpha_tools"]

        cancelled_events: list[str] = []
        page.install_status_changed.connect(
            lambda s, _p, active: cancelled_events.append(s) if not active else None
        )

        alpha_card.install_btn.click()
        qt_app.processEvents()
        assert page.active_install_count() == 1
        assert alpha_card.footer_stack.currentIndex() == 1

        # Click Cancel, then release gate so blocked stream chunk observes cancel_event
        alpha_card.cancel_install_btn.click()
        gate.set()

        assert _wait_until(qt_app, lambda: page.active_install_count() == 0, timeout_s=5.0)
        assert host.get_record("community.alpha_tools") is None
        assert alpha_card.footer_stack.currentIndex() == 0
        assert alpha_card.install_btn.isEnabled() is True
        assert any("cancelled" in msg.lower() for msg in cancelled_events)
    finally:
        gate.set()
        page.shutdown()
        page.close()
        host.close()
        dep_mgr.close()


def test_details_view_capabilities_deps_error_banner_and_back(qt_app, tmp_path):
    """5. Opening Details renders capabilities, dependency breakdown, and last_error banner; Back returns."""
    dep_mgr, host, meta = _build_isolated_host_and_deps(tmp_path)
    # Register a crashing built-in plugin so record.last_error is populated cleanly
    host.register_builtin(meta["crash_manifest"], _CrashingBuiltinPlugin, auto_enable=True)
    rec = host.get_record("ameba.crashing_pack")
    assert rec is not None and rec.last_error

    # Pre-acquire demo-tool for another plugin so Details shows Installed vs Will download side by side
    dep_mgr.acquire("ameba.mock_builtin", {"demo-tool": ">=1.0.0"})

    page = PluginsPage(host, dep_mgr)
    page.show()
    qt_app.processEvents()

    try:
        crash_card = page.installed_cards["ameba.crashing_pack"]
        assert crash_card.status_pill.text() == "Error"

        crash_card.details_btn.click()
        qt_app.processEvents()
        assert page.view_stack.currentIndex() == 1
        assert page.current_details_plugin_id == "ameba.crashing_pack"

        # Capabilities rendered
        cap_texts = [
            page.details_caps_layout.itemAt(i).widget().text()
            for i in range(page.details_caps_layout.count())
            if page.details_caps_layout.itemAt(i).widget() is not None
        ]
        assert "Filesystem" in cap_texts
        assert "Network" in cap_texts
        assert "Global Hotkey" in cap_texts
        assert "Elevated Helper" in cap_texts

        # Dependencies breakdown rendered with Installed vs Will download
        dep_texts = []
        for i in range(page.details_deps_layout.count()):
            w = page.details_deps_layout.itemAt(i).widget()
            if w is not None:
                dep_texts.append(" ".join(lbl.text() for lbl in w.findChildren(type(page.details_title_label))))
        joined_deps = " | ".join(dep_texts)
        assert "demo-tool" in joined_deps and "Installed" in joined_deps
        assert "opt-helper" in joined_deps and "Will download" in joined_deps

        # Error banner visible and traceback expands/collapses
        assert page.details_error_banner.isVisible() is True
        assert "Simulated plugin activation crash" in page.details_error_summary.text()
        assert page.details_error_trace.isVisible() is False
        page.details_error_toggle_btn.click()
        qt_app.processEvents()
        assert page.details_error_trace.isVisible() is True
        assert "Traceback line 2" in page.details_error_trace.toPlainText()

        # Back returns to grid
        page.back_btn.click()
        qt_app.processEvents()
        assert page.view_stack.currentIndex() == 0
        assert page.current_details_plugin_id is None
    finally:
        page.shutdown()
        page.close()
        host.close()
        dep_mgr.close()


def test_storage_and_dependencies_panel_in_advanced_drawer(qt_app, tmp_path):
    """6. Storage & Dependencies inside Advanced lists deps, disk usage, Check Updates, and Clean Unused."""
    dep_mgr, host, _meta = _build_isolated_host_and_deps(tmp_path)
    dep_mgr.acquire("ameba.mock_builtin", {"demo-tool": ">=1.0.0"})

    # Add a stale staging artifact for Clean Unused to sweep
    stale = dep_mgr._base_dir / ".staging" / "stale-test.part"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_bytes(b"stale-bytes")

    win = QtMainWindow(
        settings={"last_update_check": int(time.time())},
        persist_settings=False,
        dep_manager=dep_mgr,
        plugin_host=host,
    )
    try:
        # Note: startup swept stale before we added one; re-create stale to test Clean Unused button
        stale.write_bytes(b"stale-bytes")
        panel: StorageDependenciesWidget = win.storage_deps_widget
        panel.refresh()
        qt_app.processEvents()

        assert panel.deps_table.rowCount() == 1
        assert panel.deps_table.item(0, 0).text() == "demo-tool"
        assert panel.deps_table.item(0, 1).text() == "2.0.0"
        assert "ameba.mock_builtin" in panel.deps_table.item(0, 3).text()
        assert "Total dependency disk usage" in panel.disk_usage_lbl.text()

        # Check Updates reports up to date
        panel.check_updates_btn.click()
        qt_app.processEvents()
        assert "up to date" in panel.status_lbl.text().lower()

        # Clean Unused invokes sweep_stale() and cleans the stale part file
        panel.clean_unused_btn.click()
        qt_app.processEvents()
        assert not stale.exists()
        assert "1" in panel.status_lbl.text()
    finally:
        _cleanup_window(win, qt_app)
        host.close()
        dep_mgr.close()


def test_sideload_folder_via_plugins_page(qt_app, tmp_path):
    """Developer sideload helper loads an unpacked local plugin directory into Installed."""
    dep_mgr, host, _meta = _build_isolated_host_and_deps(tmp_path)
    sideload_dir = tmp_path / "local_dev_plugin"
    sideload_dir.mkdir(parents=True, exist_ok=True)
    (sideload_dir / "plugin.json").write_text(
        json.dumps(
            {
                "id": "dev.local_tool",
                "name": "Local Dev Tool",
                "version": "0.1.0",
                "author": "Local Dev",
                "tier": "community",
                "category": "tools",
                "surface": "extension",
                "description": "Unpacked local developer plugin.",
                "icon": "puzzle.svg",
                "runtime": "python_sdk",
                "entry": "entry_mod:LocalPlugin",
                "min_host_version": "0.5.0",
                "capabilities": ["filesystem"],
            }
        ),
        encoding="utf-8",
    )
    (sideload_dir / "entry_mod.py").write_text(
        "from ggu_vdod.core.plugins.sdk import AmebaPlugin\n"
        "class LocalPlugin(AmebaPlugin):\n"
        "    def on_activate(self, ctx): pass\n"
        "    def on_deactivate(self): pass\n",
        encoding="utf-8",
    )

    page = PluginsPage(host, dep_mgr)
    try:
        assert page.sideload_folder(sideload_dir) is True
        assert "dev.local_tool" in page.installed_cards
        assert host.is_active("dev.local_tool") is True
    finally:
        page.shutdown()
        page.close()
        host.close()
        dep_mgr.close()


@pytest.mark.parametrize("theme_key", ["Dark", "Soft Rose", "White", "Light Grey"])
def test_theme_parity_and_arabic_rtl_render_cleanly(qt_app, tmp_path, theme_key):
    """6/7. Theme parity across Dark, Soft Rose, White, Light Grey and Arabic RTL with 0 exceptions."""
    dep_mgr, host, _meta = _build_isolated_host_and_deps(tmp_path)
    apply_theme(qt_app, THEME_PRESETS[theme_key])
    page = PluginsPage(host, dep_mgr)
    page.resize(1024, 700)
    page.show()
    qt_app.processEvents()

    try:
        page.refresh_theme(THEME_PRESETS[theme_key])
        page.explore_tab_btn.click()
        qt_app.processEvents()
        page.open_details("community.alpha_tools")
        qt_app.processEvents()

        # Switch to Arabic + RTL
        i18n.set_language("ar", save_pref=False)
        qt_app.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        page.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        page.retranslate_ui()
        qt_app.processEvents()

        assert page.layoutDirection() == Qt.LayoutDirection.RightToLeft
        assert page.details_title_label.text() == "مساعد الوسائط ألفا"
        page.back_btn.click()
        qt_app.processEvents()
        assert page.view_stack.currentIndex() == 0
    finally:
        i18n.set_language("en", save_pref=False)
        qt_app.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
        page.shutdown()
        page.close()
        host.close()
        dep_mgr.close()


def test_zero_emojis_in_plugins_ui_and_all_11_locales():
    """7. Strict zero-emoji check across plugins_page.py and all 11 locale files' plugins section."""
    plugins_ui_src = (SOURCE_ROOT / "ggu_vdod" / "ui" / "qt" / "plugins_page.py").read_text(encoding="utf-8")
    tree = ast.parse(plugins_ui_src)
    emoji_strings: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if contains_emoji(node.value):
                emoji_strings.append((node.lineno, node.value))
    assert emoji_strings == [], f"Found forbidden emoji string literals in plugins_page.py: {emoji_strings}"

    locale_files = sorted(LOCALES_DIR.glob("*.json"))
    assert len(locale_files) == 11
    en_plugins = json.loads((LOCALES_DIR / "en.json").read_text(encoding="utf-8"))["plugins"]
    for loc_path in locale_files:
        data = json.loads(loc_path.read_text(encoding="utf-8"))
        assert "plugins" in data, f"Missing 'plugins' section in {loc_path.name}"
        assert set(data["plugins"].keys()) == set(en_plugins.keys()), f"Key mismatch in {loc_path.name}"
        for k, val in data["plugins"].items():
            assert not contains_emoji(val), f"Emoji found in {loc_path.name}: plugins.{k} = {val!r}"


def test_concurrent_multi_plugin_installs_preserve_active_status_bar(qt_app, tmp_path):
    """Concurrent installs must keep status bar active and badge accurate until ALL installs complete."""
    gate_second = threading.Event()
    plugin_source = (
        "from ggu_vdod.core.plugins.sdk import AmebaPlugin\n"
        "class MockPlugin(AmebaPlugin):\n"
        "    def on_activate(self, ctx): pass\n"
        "    def on_deactivate(self): pass\n"
    )
    m1_dict = {
        "id": "community.fast_one",
        "name": "Fast Plugin",
        "version": "1.0.0",
        "author": "Dev",
        "tier": "community",
        "category": "tools",
        "surface": "extension",
        "description": "Installs immediately.",
        "icon": "puzzle.svg",
        "runtime": "python_sdk",
        "entry": "plugin_mod:MockPlugin",
        "min_host_version": "0.5.0",
    }
    m2_dict = {
        "id": "ameba.slow_two",
        "name": "Slow Plugin",
        "version": "1.0.0",
        "author": "AMEBA Studio",
        "tier": "official",
        "category": "network",
        "surface": "background_service",
        "description": "Blocks on second gate so fast plugin completes first.",
        "icon": "ggu_vpn.svg",
        "runtime": "python_sdk",
        "entry": "plugin_mod:MockPlugin",
        "min_host_version": "0.5.0",
    }
    z1, sha1 = _make_plugin_zip("community.fast_one", m1_dict, plugin_source)
    z2, sha2 = _make_plugin_zip("ameba.slow_two", m2_dict, plugin_source)
    m1_dict.update({"download_url": "https://mock.local/fast.zip", "sha256": sha1, "size_bytes": len(z1)})
    m2_dict.update({"download_url": "https://mock.local/slow.zip", "sha256": sha2, "size_bytes": len(z2)})

    class _GatedStream(httpx.SyncByteStream):
        def __init__(self, payload: bytes, gate: threading.Event | None = None) -> None:
            self._payload = payload
            self._gate = gate

        def __iter__(self):
            if self._gate is not None:
                self._gate.wait(timeout=5.0)
            yield self._payload

    def _handler(req: httpx.Request) -> httpx.Response:
        if str(req.url) == m1_dict["download_url"]:
            return httpx.Response(200, headers={"Content-Length": str(len(z1))}, stream=_GatedStream(z1))
        if str(req.url) == m2_dict["download_url"]:
            return httpx.Response(200, headers={"Content-Length": str(len(z2))}, stream=_GatedStream(z2, gate_second))
        return httpx.Response(404)

    transport = httpx.MockTransport(_handler)
    deps_dir = tmp_path / "deps"
    plugins_root = tmp_path / "plugins_root"
    dep_mgr = DependencyManager(base_dir=deps_dir, catalog=DepCatalog.from_specs([], cache_dir=deps_dir), transport=transport)
    host = PluginHost(
        plugins_dir=plugins_root / "plugins",
        plugin_data_dir=plugins_root / "plugin_data",
        state_store=PluginStateStore.for_base_dir(plugins_root),
        catalog=PluginCatalog.from_manifests([PluginManifest.from_dict(m1_dict), PluginManifest.from_dict(m2_dict)], cache_dir=plugins_root),
        dep_manager=dep_mgr,
        transport=transport,
    )
    win = QtMainWindow(
        settings={"last_update_check": int(time.time())},
        persist_settings=False,
        dep_manager=dep_mgr,
        plugin_host=host,
    )
    win.show()
    qt_app.processEvents()
    try:
        win.nav_rail.plugins_btn.click()
        qt_app.processEvents()
        page = win.plugins_page
        page.explore_tab_btn.click()
        qt_app.processEvents()

        status_log: list[tuple[str, float, bool]] = []
        page.install_status_changed.connect(lambda s, p, a: status_log.append((s, p, a)))

        # Start slow plugin first (blocks on gate_second), then fast plugin (finishes immediately)
        page.start_install("ameba.slow_two")
        page.start_install("community.fast_one")
        qt_app.processEvents()
        assert win.nav_rail.plugins_badge.isVisible() is True
        assert win.nav_rail.plugins_badge.text() == "2"

        # Wait for fast plugin to finish while slow plugin is still running
        assert _wait_until(
            qt_app,
            lambda: host.get_record("community.fast_one") is not None and page.active_install_count() == 1,
            timeout_s=5.0,
        )
        # Status bar must NOT have flipped to active=False while slow_two is still installing!
        assert status_log[-1][2] is True
        assert "Slow Plugin" in status_log[-1][0]
        assert win.nav_rail.plugins_badge.isVisible() is True
        assert win.nav_rail.plugins_badge.text() == "1"

        # Release second plugin and wait for complete finish
        gate_second.set()
        assert _wait_until(
            qt_app,
            lambda: host.get_record("ameba.slow_two") is not None and page.active_install_count() == 0,
            timeout_s=5.0,
        )
        assert status_log[-1][2] is False
        assert win.nav_rail.plugins_badge.isVisible() is False
    finally:
        gate_second.set()
        _cleanup_window(win, qt_app)
        host.close()
        dep_mgr.close()


def test_failed_dep_install_surfaces_error_on_details_and_resets_cleanly(qt_app, tmp_path):
    """HTTP 500 on required_deps during install from Details shows error banner and resets UI."""
    dep_spec = DepSpec(
        id="broken-dep",
        name="Broken Dep",
        version="1.0.0",
        update_policy="rolling",
        url="https://mock.local/deps/broken-dep.zip",
        sha256="0" * 64,
        size_bytes=1024,
        extract="zip",
        binaries={"broken-dep": "broken.exe"},
    )
    plugin_source = (
        "from ggu_vdod.core.plugins.sdk import AmebaPlugin\n"
        "class MockPlugin(AmebaPlugin):\n"
        "    def on_activate(self, ctx): pass\n"
        "    def on_deactivate(self): pass\n"
    )
    manifest_dict = {
        "id": "community.needs_broken_dep",
        "name": "Dep Dependent Plugin",
        "version": "1.0.0",
        "author": "Dev",
        "tier": "community",
        "category": "tools",
        "surface": "extension",
        "description": "Requires a dependency that returns HTTP 500.",
        "icon": "puzzle.svg",
        "runtime": "python_sdk",
        "entry": "plugin_mod:MockPlugin",
        "min_host_version": "0.5.0",
        "required_deps": {"broken-dep": ">=1.0.0"},
    }
    pzip, psha = _make_plugin_zip("community.needs_broken_dep", manifest_dict, plugin_source)
    manifest_dict.update({"download_url": "https://mock.local/p.zip", "sha256": psha, "size_bytes": len(pzip)})

    def _handler(req: httpx.Request) -> httpx.Response:
        if str(req.url) == manifest_dict["download_url"]:
            return httpx.Response(200, headers={"Content-Length": str(len(pzip))}, content=pzip)
        if str(req.url) == dep_spec.url:
            return httpx.Response(500)
        return httpx.Response(404)

    transport = httpx.MockTransport(_handler)
    deps_dir = tmp_path / "deps"
    plugins_root = tmp_path / "plugins_root"
    dep_mgr = DependencyManager(base_dir=deps_dir, catalog=DepCatalog.from_specs([dep_spec], cache_dir=deps_dir), transport=transport)
    host = PluginHost(
        plugins_dir=plugins_root / "plugins",
        plugin_data_dir=plugins_root / "plugin_data",
        state_store=PluginStateStore.for_base_dir(plugins_root),
        catalog=PluginCatalog.from_manifests([PluginManifest.from_dict(manifest_dict)], cache_dir=plugins_root),
        dep_manager=dep_mgr,
        transport=transport,
    )
    page = PluginsPage(host, dep_mgr)
    page.show()
    qt_app.processEvents()
    try:
        page.set_active_tab("explore")
        page.open_details("community.needs_broken_dep")
        qt_app.processEvents()
        assert page.details_error_banner.isVisible() is False

        page.details_install_btn.click()
        assert _wait_until(qt_app, lambda: page.active_install_count() == 0 and page.details_error_banner.isVisible(), timeout_s=5.0)
        assert host.get_record("community.needs_broken_dep") is None
        assert page.details_install_btn.isVisible() is True
        assert page.details_cancel_btn.isVisible() is False
        assert page.details_error_banner.isVisible() is True
        assert "500" in page.details_error_trace.toPlainText() or "failed" in page.details_error_trace.toPlainText().lower()

        # Explore card also cleanly reset out of progress footer
        card = page.explore_cards["community.needs_broken_dep"]
        assert card.footer_stack.currentIndex() == 0
        assert card.install_btn.isEnabled() is True
    finally:
        page.shutdown()
        page.close()
        host.close()
        dep_mgr.close()


def test_narrow_window_long_titles_and_wrapping_capabilities_no_overflow(qt_app, tmp_path):
    """Long titles/descriptions/URLs and 5 capability pills must not push Details Install button off-screen."""
    deps_dir = tmp_path / "deps"
    plugins_root = tmp_path / "plugins_root"
    dep_mgr = DependencyManager(base_dir=deps_dir, catalog=DepCatalog.from_specs([], cache_dir=deps_dir))
    long_manifest = PluginManifest(
        id="community.ultra_long",
        name="Ultra Super Mega Extremely Long Plugin Title That Never Ends In Any Language",
        version="1.0.0",
        author="Community Developer",
        tier="community",
        category="documents",
        surface="background_service",
        description="Line one\nLine two with a very long description that should wrap cleanly to two lines and never blow up minimumSizeHint.",
        icon="pdf_toolkit.svg",
        runtime="python_sdk",
        entry="mod:Plugin",
        min_host_version="0.5.0",
        capabilities=["filesystem", "network", "subprocess", "global_hotkey", "elevated_helper"],
        repo_url="https://github.com/ameba-studio/very-long-repository-name-for-narrow-window-eliding-check",
    )
    host = PluginHost(
        plugins_dir=plugins_root / "plugins",
        plugin_data_dir=plugins_root / "plugin_data",
        state_store=PluginStateStore.for_base_dir(plugins_root),
        catalog=PluginCatalog.from_manifests([long_manifest], cache_dir=plugins_root),
        dep_manager=dep_mgr,
    )
    page = PluginsPage(host, dep_mgr)
    page.resize(580, 700)
    page.show()
    page.set_active_tab("explore")
    qt_app.processEvents()
    try:
        card = page.explore_cards["community.ultra_long"]
        assert card.minimumSizeHint().width() <= 350

        page.open_details("community.ultra_long")
        qt_app.processEvents()
        # Tier must always appear in Details metadata
        assert "Tier:" in page.details_meta_label.text()
        # Details Install button must stay strictly inside page width (never pushed off-screen!)
        install_right = page.details_install_btn.mapTo(page, page.details_install_btn.rect().bottomRight()).x()
        assert install_right <= page.width()
        # Resize wider while in Details, then go Back — grid must reflow columns cleanly
        page.resize(1100, 700)
        qt_app.processEvents()
        page.back_btn.click()
        qt_app.processEvents()
        assert page._grid_columns == 3
    finally:
        page.shutdown()
        page.close()
        host.close()
        dep_mgr.close()


def test_storage_clean_unused_removes_orphaned_deps_and_refreshes_plugins_page(qt_app, tmp_path):
    """Clean Unused removes zero-dependent orphan deps (not just staging files) and refreshes PluginsPage."""
    dep_mgr, host, _meta = _build_isolated_host_and_deps(tmp_path)
    win = QtMainWindow(
        settings={"last_update_check": int(time.time())},
        persist_settings=False,
        dep_manager=dep_mgr,
        plugin_host=host,
    )
    win.show()
    qt_app.processEvents()
    try:
        # Install alpha_tools (acquires demo-tool), then remove it WITHOUT removing orphan deps
        host.install("community.alpha_tools", auto_enable=True)
        assert dep_mgr.is_installed("demo-tool", ">=1.0.0") is True
        host.remove("community.alpha_tools", remove_orphan_deps=False)
        assert dep_mgr.is_installed("demo-tool", ">=1.0.0") is True

        # Open PluginsPage Details for alpha_tools — demo-tool is currently Installed
        win.nav_rail.plugins_btn.click()
        qt_app.processEvents()
        page = win.plugins_page
        page.open_details("community.alpha_tools")
        qt_app.processEvents()

        panel: StorageDependenciesWidget = win.storage_deps_widget
        panel.refresh()
        qt_app.processEvents()
        assert panel.deps_table.rowCount() == 1
        assert panel.deps_table.item(0, 3).text() == "Unused"

        # Click Clean Unused -> removes orphan demo-tool, drops disk usage to 0 B, refreshes PluginsPage
        panel.clean_unused_btn.click()
        qt_app.processEvents()
        assert dep_mgr.is_installed("demo-tool") is False
        assert panel.deps_table.rowCount() == 0
        assert "0 B" in panel.disk_usage_lbl.text()

        # Details view on PluginsPage refreshed automatically: demo-tool now shows "Will download"
        dep_texts = []
        for i in range(page.details_deps_layout.count()):
            w = page.details_deps_layout.itemAt(i).widget()
            if w is not None:
                dep_texts.append(" ".join(lbl.text() for lbl in w.findChildren(type(page.details_title_label))))
        joined = " | ".join(dep_texts)
        assert "demo-tool" in joined and "Will download" in joined
    finally:
        _cleanup_window(win, qt_app)
        host.close()
        dep_mgr.close()


def test_installed_tab_sort_by_size_and_localized_categories(qt_app, tmp_path):
    """Sort: Size orders Installed plugins by size and category labels localize cleanly in Arabic."""
    deps_dir = tmp_path / "deps"
    plugins_root = tmp_path / "plugins_root"
    dep_mgr = DependencyManager(base_dir=deps_dir, catalog=DepCatalog.from_specs([], cache_dir=deps_dir))

    big_manifest = PluginManifest(
        id="ameba.alpha_big",
        name="Alpha Big",
        version="1.0.0",
        author="AMEBA Studio",
        tier="official",
        category="documents",
        surface="workspace_tab",
        description="Large plugin.",
        icon="file_text.svg",
        runtime="python_sdk",
        entry="m:Big",
        min_host_version="0.5.0",
        size_bytes=50 * 1024 * 1024,
        builtin=True,
    )
    small_manifest = PluginManifest(
        id="ameba.zeta_small",
        name="Zeta Small",
        version="1.0.0",
        author="AMEBA Studio",
        tier="official",
        category="network",
        surface="extension",
        description="Tiny plugin.",
        icon="shield.svg",
        runtime="python_sdk",
        entry="m:Small",
        min_host_version="0.5.0",
        size_bytes=128 * 1024,
        builtin=True,
    )
    host = PluginHost(
        plugins_dir=plugins_root / "plugins",
        plugin_data_dir=plugins_root / "plugin_data",
        state_store=PluginStateStore.for_base_dir(plugins_root),
        catalog=PluginCatalog.from_manifests([big_manifest, small_manifest], cache_dir=plugins_root),
        dep_manager=dep_mgr,
    )
    host.register_builtin(big_manifest, _FakeBuiltinPlugin, auto_enable=True)
    host.register_builtin(small_manifest, _FakeBuiltinPlugin, auto_enable=True)

    page = PluginsPage(host, dep_mgr)
    page.show()
    qt_app.processEvents()
    try:
        size_idx = page.sort_combo.findData("size")
        assert size_idx >= 0
        page.sort_combo.setCurrentIndex(size_idx)
        qt_app.processEvents()
        ordered_ids = [
            page._grid_layout.itemAt(i).widget().plugin_id
            for i in range(page._grid_layout.count())
            if page._grid_layout.itemAt(i) is not None and page._grid_layout.itemAt(i).widget() is not None
        ]
        # Zeta Small (128 KB) must sort before Alpha Big (50 MB) when sorted by Size
        assert ordered_ids.index("ameba.zeta_small") < ordered_ids.index("ameba.alpha_big")

        # Switch to Arabic and confirm category labels localize
        i18n.set_language("ar", save_pref=False)
        page.retranslate_ui()
        qt_app.processEvents()
        doc_idx = page.category_combo.findData("documents")
        assert doc_idx >= 0
        assert page.category_combo.itemText(doc_idx) == "المستندات"
    finally:
        i18n.set_language("en", save_pref=False)
        page.shutdown()
        page.close()
        host.close()
        dep_mgr.close()


def test_close_window_mid_blocked_install_shuts_down_cleanly(qt_app, tmp_path):
    """Closing MainWindow while an install worker is blocked on I/O detaches safely without crashing."""
    gate = threading.Event()
    dep_mgr, host, _meta = _build_isolated_host_and_deps(tmp_path, download_gate=gate)
    win = QtMainWindow(
        settings={"last_update_check": int(time.time())},
        persist_settings=False,
        dep_manager=dep_mgr,
        plugin_host=host,
    )
    win.show()
    qt_app.processEvents()
    try:
        win.nav_rail.plugins_btn.click()
        qt_app.processEvents()
        page = win.plugins_page
        page.explore_tab_btn.click()
        qt_app.processEvents()

        page.start_install("community.alpha_tools")
        qt_app.processEvents()
        assert page.active_install_count() == 1

        # Close MainWindow while worker is blocked on gate (unblock gate shortly after so thread exits)
        threading.Timer(0.15, gate.set).start()
        _cleanup_window(win, qt_app)
        assert page.active_install_count() == 0
    finally:
        gate.set()
        host.close()
        dep_mgr.close()
