"""100%-offline unit tests for the headless Layer A PluginHost and ameba_sdk contract."""

from __future__ import annotations

import ast
import hashlib
import io
import json
import stat
import sys
import threading
import zipfile
from collections import Counter
from pathlib import Path
from typing import Any

import httpx
import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from ggu_vdod.core.deps import (  # noqa: E402
    DepCancelledError,
    DepCatalog,
    DepNotFoundError,
    DepSpec,
    DependencyManager,
)
from ggu_vdod.core.plugins import (  # noqa: E402
    AmebaPlugin,
    CATALOG_CACHE_FILENAME,
    CATALOG_ETAG_FILENAME,
    CommandEntry,
    InstalledPluginRecord,
    PluginCancelledError,
    PluginCatalog,
    PluginChecksumError,
    PluginConstraintError,
    PluginContext,
    PluginError,
    PluginHost,
    PluginInstallProgress,
    PluginManifest,
    PluginManifestError,
    PluginNotFoundError,
    PluginRuntimeUnsupportedError,
    PluginStateStore,
    contains_emoji,
    load_manifest_file,
    parse_manifest,
)

BASE_URL = "https://plugins.invalid"
DEPS_URL = "https://deps.invalid"
EXPECTED_BUNDLED_PLUGIN_IDS = {
    "ameba.downloader",
    "ameba.images",
    "ameba.converter",
    "ameba.pdf_toolkit",
    "ameba.lossless_cutter",
    "ameba.gif_studio",
    "ameba.ggu_vpn",
}


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_zip(
    entries: dict[str, bytes | str],
    symlinks: dict[str, str] | None = None,
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            raw = content.encode("utf-8") if isinstance(content, str) else content
            zf.writestr(name, raw)
        if symlinks:
            for name, target in symlinks.items():
                info = zipfile.ZipInfo(name)
                info.create_system = 3
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
                zf.writestr(info, target)
    return buf.getvalue()


def _base_manifest_dict(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": "acme.sample",
        "name": "Sample Plugin",
        "version": "1.0.0",
        "author": "AMEBA Test",
        "tier": "community",
        "category": "tools",
        "surface": "workspace_tab",
        "description": "A clean headless test plugin.",
        "icon": "icon.svg",
        "runtime": "python_sdk",
        "entry": "plugin:SamplePlugin",
        "min_host_version": "0.5.0",
        "required_deps": {},
        "optional_deps": {},
        "capabilities": ["filesystem"],
        "repo_url": "https://example.invalid/acme/sample",
        "builtin": False,
        "i18n": {
            "en": {"greeting": "Hello", "only_en": "English Only"},
            "ar": {"greeting": "مرحباً"},
        },
        "download_url": None,
        "sha256": None,
        "size_bytes": 0,
    }
    data.update(overrides)
    return data


def _make_dep_spec(
    dep_id: str,
    version: str = "1.0.0",
    *,
    payload_size_pad: int = 0,
) -> tuple[DepSpec, bytes]:
    exe_name = f"{dep_id}.exe"
    body = f"binary-{dep_id}-{version}".encode() + (b"x" * payload_size_pad)
    archive = _make_zip({exe_name: body})
    spec = DepSpec(
        id=dep_id,
        name=dep_id.upper(),
        version=version,
        update_policy="pinned",
        url=f"{DEPS_URL}/{dep_id}-{version}.zip",
        sha256=_sha256(archive),
        size_bytes=len(archive),
        extract="zip",
        binaries={dep_id: exe_name},
    )
    return spec, archive


def _make_plugin_package(
    plugin_id: str,
    code: str,
    *,
    version: str = "1.0.0",
    entry: str = "plugin:TestPlugin",
    surface: str = "workspace_tab",
    required_deps: dict[str, str] | None = None,
    optional_deps: dict[str, str] | None = None,
    min_host_version: str = "0.5.0",
    runtime: str = "python_sdk",
    i18n: dict[str, dict[str, str]] | None = None,
    extra_files: dict[str, bytes | str] | None = None,
    symlinks: dict[str, str] | None = None,
    include_manifest_in_zip: bool = True,
    override_sha256: str | None = None,
) -> tuple[PluginManifest, bytes]:
    manifest_dict = _base_manifest_dict(
        id=plugin_id,
        name=f"Plugin {plugin_id}",
        version=version,
        surface=surface,
        runtime=runtime,
        entry=entry,
        min_host_version=min_host_version,
        required_deps=required_deps or {},
        optional_deps=optional_deps or {},
        i18n=i18n if i18n is not None else {"en": {"title": plugin_id}},
    )
    entries: dict[str, bytes | str] = {
        "plugin.py": code,
        "icon.svg": "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'></svg>",
    }
    if include_manifest_in_zip:
        entries["plugin.json"] = json.dumps(manifest_dict, indent=2)
    if extra_files:
        entries.update(extra_files)
    archive = _make_zip(entries, symlinks=symlinks)
    manifest_dict["download_url"] = f"{BASE_URL}/{plugin_id}-{version}.zip"
    manifest_dict["sha256"] = override_sha256 if override_sha256 is not None else _sha256(archive)
    manifest_dict["size_bytes"] = len(archive)
    return parse_manifest(manifest_dict), archive


def _build_mock_transport(
    url_map: dict[str, bytes],
    hits: Counter[str],
) -> httpx.MockTransport:
    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        hits[url] += 1
        if url in url_map:
            data = url_map[url]
            return httpx.Response(
                200,
                content=data,
                headers={"Content-Length": str(len(data))},
            )
        return httpx.Response(404, text="not found")

    return httpx.MockTransport(_handler)


def _make_host(
    tmp_path: Path,
    *,
    plugin_manifests: list[PluginManifest] | None = None,
    dep_specs: list[DepSpec] | None = None,
    url_map: dict[str, bytes] | None = None,
    hits: Counter[str] | None = None,
    host_version: str = "0.5.0",
    locale_getter: Any = None,
) -> tuple[PluginHost, DependencyManager, Counter[str]]:
    counter = hits if hits is not None else Counter()
    transport = _build_mock_transport(url_map or {}, counter)
    dep_catalog = (
        DepCatalog.from_specs(dep_specs)
        if dep_specs is not None
        else DepCatalog(cache_dir=tmp_path / "cache")
    )
    dep_manager = DependencyManager(
        base_dir=tmp_path / "deps",
        catalog=dep_catalog,
        transport=transport,
    )
    plugin_catalog = (
        PluginCatalog.from_manifests(plugin_manifests)
        if plugin_manifests is not None
        else PluginCatalog(cache_dir=tmp_path / "cache")
    )
    state_store = PluginStateStore.for_base_dir(tmp_path / "state")
    host = PluginHost(
        plugins_dir=tmp_path / "plugins",
        plugin_data_dir=tmp_path / "plugin_data",
        state_store=state_store,
        catalog=plugin_catalog,
        dep_manager=dep_manager,
        host_version=host_version,
        locale_getter=locale_getter,
        transport=transport,
    )
    return host, dep_manager, counter


# ---------------------------------------------------------------------------
# 1. Manifest Validation, Zero-Emoji Policy, min_host_version & stdio_rpc
# ---------------------------------------------------------------------------


def test_manifest_valid_parse_and_roundtrip() -> None:
    raw = _base_manifest_dict(
        id="ameba.pdf_toolkit",
        name="PDF Toolkit — Offline",
        description="Merge & split PDFs locally (supports Arabic / العربية and CJK / 日本語).",
        icon="assets/pdf_toolkit.svg",
        required_deps={"ffmpeg": ">=7.0,<8.0"},
        optional_deps={"pandoc": ">=3.0", "typst": "0.13.*"},
        sha256="a" * 64,
        size_bytes=4096,
    )
    manifest = parse_manifest(raw)
    assert manifest.id == "ameba.pdf_toolkit"
    assert manifest.icon == "assets/pdf_toolkit.svg"
    assert manifest.required_deps == {"ffmpeg": ">=7.0,<8.0"}
    assert manifest.optional_deps == {"pandoc": ">=3.0", "typst": "0.13.*"}
    assert PluginManifest.from_dict(manifest.to_dict()) == manifest


@pytest.mark.parametrize(
    "bad_id",
    [
        "",
        "a",
        "UpperCase",
        "-leading-dash",
        ".leading-dot",
        "has space",
        "bad/slash",
        "bad\\slash",
        "a..b",
        "x" * 65,
    ],
)
def test_manifest_rejects_invalid_ids(bad_id: str) -> None:
    with pytest.raises(PluginManifestError):
        parse_manifest(_base_manifest_dict(id=bad_id))


@pytest.mark.parametrize(
    "bad_icon",
    [
        "",
        "icon.png",
        ".svg",
        "assets/.svg",
        "../escape.svg",
        "assets/../../escape.svg",
        "/etc/icon.svg",
        "\\windows\\icon.svg",
        "C:\\icon.svg",
        "dir:evil.svg",
        "icon.svg\x00",
        " ./icon.svg",
    ],
)
def test_manifest_rejects_svg_traversal_and_non_svg(bad_icon: str) -> None:
    with pytest.raises(PluginManifestError):
        parse_manifest(_base_manifest_dict(icon=bad_icon))


@pytest.mark.parametrize(
    "emoji_text",
    [
        "Fast Downloader 🚀",
        "Sparkles ✨ Tool",
        "Hot 🔥 Plugin",
        "Heart ❤️ Pack",
        "Check ✅ Ready",
        "Flag 🇺🇸 Pack",
        "Keycap 1️⃣ Pack",
        "Gear ⚙️ Settings",
    ],
)
def test_manifest_rejects_emojis_in_name_description_and_i18n(emoji_text: str) -> None:
    assert contains_emoji(emoji_text) is True
    with pytest.raises(PluginManifestError, match="emoji"):
        parse_manifest(_base_manifest_dict(name=emoji_text))
    with pytest.raises(PluginManifestError, match="emoji"):
        parse_manifest(_base_manifest_dict(description=emoji_text))
    with pytest.raises(PluginManifestError, match="emoji"):
        parse_manifest(_base_manifest_dict(i18n={"en": {"name": emoji_text}}))


def test_manifest_rejects_bad_entry_runtime_surface_and_dep_constraints() -> None:
    for bad_entry in ("nocolon", "mod:cls:extra", "123mod:Cls", "mod:123Cls", "import:Cls", "mod:def"):
        with pytest.raises(PluginManifestError):
            parse_manifest(_base_manifest_dict(entry=bad_entry))

    with pytest.raises(PluginManifestError):
        parse_manifest(_base_manifest_dict(surface="floating_panel"))
    with pytest.raises(PluginManifestError):
        parse_manifest(_base_manifest_dict(tier="untrusted"))
    with pytest.raises(PluginManifestError):
        parse_manifest(_base_manifest_dict(runtime="wasm"))
    with pytest.raises(PluginManifestError):
        parse_manifest(_base_manifest_dict(required_deps={"ffmpeg": ">=not_a_ver"}))
    with pytest.raises(PluginManifestError):
        parse_manifest(_base_manifest_dict(optional_deps={"../evil": "*"}))
    with pytest.raises(PluginManifestError):
        parse_manifest(_base_manifest_dict(sha256="not-a-hex-digest"))
    with pytest.raises(PluginManifestError):
        parse_manifest(_base_manifest_dict(size_bytes=-10))


def test_min_host_version_and_stdio_rpc_rejected_cleanly(tmp_path: Path) -> None:
    code = (
        "from ggu_vdod.core.plugins import AmebaPlugin\n"
        "class TestPlugin(AmebaPlugin):\n"
        "    def on_activate(self, ctx): pass\n"
        "    def on_deactivate(self): pass\n"
    )
    future_manifest, future_zip = _make_plugin_package(
        "acme.future", code, min_host_version="9.0.0"
    )
    rpc_manifest, rpc_zip = _make_plugin_package(
        "acme.rpc", code, runtime="stdio_rpc"
    )
    url_map = {
        future_manifest.download_url: future_zip,
        rpc_manifest.download_url: rpc_zip,
    }
    host, _, hits = _make_host(
        tmp_path,
        plugin_manifests=[future_manifest, rpc_manifest],
        url_map=url_map,
        host_version="0.5.0",
    )

    with pytest.raises(PluginConstraintError, match="9.0.0"):
        host.install("acme.future")

    with pytest.raises(PluginRuntimeUnsupportedError, match="stdio_rpc"):
        host.install("acme.rpc")

    # Neither plugin should even have been downloaded.
    assert sum(hits.values()) == 0

    # Also verify activate() raises PluginRuntimeUnsupportedError if a stdio_rpc
    # plugin record exists on disk/state.
    rpc_dir = tmp_path / "plugins" / "acme.rpc"
    rpc_dir.mkdir(parents=True)
    (rpc_dir / "plugin.json").write_text(json.dumps(rpc_manifest.to_dict()), encoding="utf-8")
    host._state.upsert(
        InstalledPluginRecord(
            id="acme.rpc",
            version="1.0.0",
            enabled=False,
            install_path=str(rpc_dir),
        )
    )
    with pytest.raises(PluginRuntimeUnsupportedError, match="stdio_rpc"):
        host.activate("acme.rpc")


# ---------------------------------------------------------------------------
# 2. Bundled Catalog & ETag Caching Offline Fallback
# ---------------------------------------------------------------------------


def test_bundled_plugins_catalog_and_etag_caching(tmp_path: Path) -> None:
    bundled = PluginCatalog(cache_dir=tmp_path / "cache_bundled")
    manifests = bundled.load()
    assert set(manifests.keys()) == EXPECTED_BUNDLED_PLUGIN_IDS
    builtins = {m.id for m in manifests.values() if m.builtin}
    assert builtins == {"ameba.downloader", "ameba.images", "ameba.converter"}
    for m in manifests.values():
        assert not contains_emoji(m.name)
        assert not contains_emoji(m.description)

    # ETag 200 -> 304 -> offline fallback
    remote_payload = {
        "schema_version": 1,
        "plugins": {
            "acme.remote": _base_manifest_dict(
                id="acme.remote",
                name="Remote Pack",
                description="Served from mock ETag endpoint.",
            )
        },
    }
    mode = {"state": "200"}
    seen_if_none_match: list[str | None] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_if_none_match.append(request.headers.get("If-None-Match"))
        if mode["state"] == "200":
            return httpx.Response(200, json=remote_payload, headers={"ETag": '"v1-etag"'})
        if mode["state"] == "304":
            return httpx.Response(304)
        raise httpx.ConnectError("offline")

    cache_dir = tmp_path / "cache_remote"
    with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
        catalog = PluginCatalog(
            cache_dir=cache_dir,
            catalog_url=f"{BASE_URL}/catalog.json",
            http_client=client,
        )
        first = catalog.load()
        assert "acme.remote" in first
        assert (cache_dir / CATALOG_CACHE_FILENAME).is_file()
        assert (cache_dir / CATALOG_ETAG_FILENAME).read_text(encoding="utf-8") == '"v1-etag"'

        mode["state"] = "304"
        second = catalog.refresh()
        assert "acme.remote" in second
        assert seen_if_none_match[-1] == '"v1-etag"'

        mode["state"] = "offline"
        third = catalog.refresh()
        assert "acme.remote" in third

        # Corrupt cache falls back to bundled catalog cleanly
        (cache_dir / CATALOG_CACHE_FILENAME).write_text("{corrupt json", encoding="utf-8")
        fourth = catalog.refresh()
        assert set(fourth.keys()) == EXPECTED_BUNDLED_PLUGIN_IDS


# ---------------------------------------------------------------------------
# 3. End-to-End A->B Install, Deduplication, Net Size & Security
# ---------------------------------------------------------------------------


def test_end_to_end_install_dep_deduplication_and_net_size(tmp_path: Path) -> None:
    b1_spec, b1_zip = _make_dep_spec("dep-b1", "1.0.0", payload_size_pad=5000)
    b2_spec, b2_zip = _make_dep_spec("dep-b2", "1.0.0", payload_size_pad=3000)
    b3_spec, b3_zip = _make_dep_spec("dep-b3", "1.0.0", payload_size_pad=7000)

    plugin_code = (
        "from ggu_vdod.core.plugins import AmebaPlugin\n"
        "class TestPlugin(AmebaPlugin):\n"
        "    def on_activate(self, ctx):\n"
        "        self.ctx = ctx\n"
        "    def on_deactivate(self):\n"
        "        pass\n"
    )
    a1_manifest, a1_zip = _make_plugin_package(
        "acme.a1",
        plugin_code,
        required_deps={"dep-b1": ">=1.0.0", "dep-b2": ">=1.0.0"},
    )
    a2_manifest, a2_zip = _make_plugin_package(
        "acme.a2",
        plugin_code,
        required_deps={"dep-b1": ">=1.0.0", "dep-b3": ">=1.0.0"},
    )

    url_map = {
        b1_spec.url: b1_zip,
        b2_spec.url: b2_zip,
        b3_spec.url: b3_zip,
        a1_manifest.download_url: a1_zip,
        a2_manifest.download_url: a2_zip,
    }
    host, dep_mgr, hits = _make_host(
        tmp_path,
        plugin_manifests=[a1_manifest, a2_manifest],
        dep_specs=[b1_spec, b2_spec, b3_spec],
        url_map=url_map,
    )

    # Before installing anything, net size for A2 includes A2 + B1 + B3
    assert host.get_net_install_size("acme.a2") == (
        a2_manifest.size_bytes + b1_spec.size_bytes + b3_spec.size_bytes
    )

    progress_events: list[PluginInstallProgress] = []
    rec_a1 = host.install(
        "acme.a1",
        progress_cb=progress_events.append,
    )
    progress_stages = [p.stage for p in progress_events]
    assert all(isinstance(p, PluginInstallProgress) for p in progress_events)
    assert rec_a1.enabled is True
    assert host.is_active("acme.a1")
    assert "resolving" in progress_stages
    assert "downloading_plugin" in progress_stages
    assert "verifying_plugin" in progress_stages
    assert "downloading_deps" in progress_stages
    assert "activating" in progress_stages
    assert progress_stages[-1] == "ready"

    # After A1 installed, B1 is already present -> net size for A2 MUST exclude B1!
    assert host.get_net_install_size("acme.a2") == a2_manifest.size_bytes + b3_spec.size_bytes

    rec_a2 = host.install("acme.a2")
    assert rec_a2.enabled is True
    assert host.is_active("acme.a2")

    # B1 must have been downloaded strictly ONCE across A1 and A2!
    assert hits[b1_spec.url] == 1
    assert hits[b2_spec.url] == 1
    assert hits[b3_spec.url] == 1
    assert dep_mgr.is_installed("dep-b1")
    assert dep_mgr.is_installed("dep-b2")
    assert dep_mgr.is_installed("dep-b3")

    # Removing A1 cleans orphan B2, keeps shared B1
    orphans_1 = host.remove("acme.a1", remove_orphan_deps=True)
    assert orphans_1 == ["dep-b2"]
    assert dep_mgr.is_installed("dep-b1")
    assert not dep_mgr.is_installed("dep-b2")
    assert dep_mgr.is_installed("dep-b3")

    # Removing A2 cleans now-orphaned B1 and B3
    orphans_2 = host.remove("acme.a2", remove_orphan_deps=True)
    assert set(orphans_2) == {"dep-b1", "dep-b3"}
    assert not dep_mgr.is_installed("dep-b1")
    assert not dep_mgr.is_installed("dep-b3")


def test_checksum_mismatch_missing_sha_zip_slip_and_symlink_rejected(tmp_path: Path) -> None:
    code = (
        "from ggu_vdod.core.plugins import AmebaPlugin\n"
        "class TestPlugin(AmebaPlugin):\n"
        "    def on_activate(self, ctx): pass\n"
        "    def on_deactivate(self): pass\n"
    )
    bad_sha_manifest, good_zip = _make_plugin_package(
        "acme.badsha", code, override_sha256="0" * 64
    )
    no_sha_manifest, no_sha_zip = _make_plugin_package(
        "acme.nosha", code, override_sha256=""
    )
    slip_manifest, slip_zip = _make_plugin_package(
        "acme.slip",
        code,
        extra_files={"../escaped.txt": "pwned"},
    )
    sym_manifest, sym_zip = _make_plugin_package(
        "acme.sym",
        code,
        symlinks={"evil_link": "/etc/passwd"},
    )

    url_map = {
        bad_sha_manifest.download_url: good_zip,
        no_sha_manifest.download_url: no_sha_zip,
        slip_manifest.download_url: slip_zip,
        sym_manifest.download_url: sym_zip,
    }
    host, _, _ = _make_host(
        tmp_path,
        plugin_manifests=[bad_sha_manifest, no_sha_manifest, slip_manifest, sym_manifest],
        url_map=url_map,
    )

    with pytest.raises(PluginChecksumError):
        host.install("acme.badsha")

    with pytest.raises(PluginChecksumError):
        host.install("acme.nosha")

    with pytest.raises(PluginError, match="Path traversal"):
        host.install("acme.slip")
    assert not (tmp_path / "plugins" / "escaped.txt").exists()

    with pytest.raises(PluginError, match="Symlink"):
        host.install("acme.sym")

    assert host.list_installed() == []


# ---------------------------------------------------------------------------
# 4. Lazy optional_deps + Undeclared Rejection + Uninstall Cleanup
# ---------------------------------------------------------------------------


def test_lazy_optional_deps_acquire_reject_undeclared_and_release(tmp_path: Path) -> None:
    req_spec, req_zip = _make_dep_spec("core-bin", "1.0.0")
    pandoc_spec, pandoc_zip = _make_dep_spec("pandoc", "3.6.4")
    typst_spec, typst_zip = _make_dep_spec("typst", "0.13.1")

    code = (
        "from ggu_vdod.core.plugins import AmebaPlugin\n"
        "class TestPlugin(AmebaPlugin):\n"
        "    def on_activate(self, ctx):\n"
        "        self.ctx = ctx\n"
        "    def create_widget(self, ctx):\n"
        "        return {'ctx': ctx}\n"
        "    def on_deactivate(self):\n"
        "        pass\n"
    )
    manifest, plugin_zip = _make_plugin_package(
        "acme.docs",
        code,
        required_deps={"core-bin": ">=1.0.0"},
        optional_deps={"pandoc": ">=3.0"},
    )

    url_map = {
        req_spec.url: req_zip,
        pandoc_spec.url: pandoc_zip,
        typst_spec.url: typst_zip,
        manifest.download_url: plugin_zip,
    }
    host, dep_mgr, hits = _make_host(
        tmp_path,
        plugin_manifests=[manifest],
        dep_specs=[req_spec, pandoc_spec, typst_spec],
        url_map=url_map,
    )

    host.install("acme.docs")
    assert dep_mgr.is_installed("core-bin")
    assert not dep_mgr.is_installed("pandoc")
    assert hits[pandoc_spec.url] == 0

    widget = host.get_or_create_widget("acme.docs")
    ctx: PluginContext = widget["ctx"]

    # Undeclared optional dep must raise PluginConstraintError
    with pytest.raises(PluginConstraintError, match="typst"):
        ctx.deps.ensure_optional("typst")
    assert hits[typst_spec.url] == 0

    # Declared optional dep downloads on demand and is persisted in active_optional_deps
    pandoc_dir = ctx.deps.ensure_optional("pandoc")
    assert pandoc_dir.is_dir()
    assert hits[pandoc_spec.url] == 1
    assert ctx.deps.is_installed("pandoc")
    pandoc_bin = ctx.deps.get_binary("pandoc")
    assert pandoc_bin is not None and pandoc_bin.is_file()

    rec = host.get_record("acme.docs")
    assert rec is not None
    assert rec.active_optional_deps == ["pandoc"]

    # Removing the plugin releases BOTH required and acquired optional deps
    removed_orphans = host.remove("acme.docs", remove_orphan_deps=True)
    assert set(removed_orphans) == {"core-bin", "pandoc"}
    assert not dep_mgr.is_installed("core-bin")
    assert not dep_mgr.is_installed("pandoc")


# ---------------------------------------------------------------------------
# 5. Hot-Toggle Lifecycle, Teardown Guarantees, Lazy Widget & Namespace Isolation
# ---------------------------------------------------------------------------


def test_hot_toggle_lifecycle_cleanup_commands_and_namespace_isolation(tmp_path: Path) -> None:
    events: list[tuple[str, str, dict[str, Any]]] = []
    plugin_a_code = (
        "from ggu_vdod.core.plugins import AmebaPlugin\n"
        "EVENTS = []\n"
        "class TestPlugin(AmebaPlugin):\n"
        "    def on_activate(self, ctx):\n"
        "        self.ctx = ctx\n"
        "        self.widget_creations = 0\n"
        "        ctx.commands.register('alpha.run', 'Run Alpha', lambda: 'alpha-ran', subtitle='Alpha tool', shortcut='Ctrl+Shift+A')\n"
        "        ctx.on_cleanup(lambda: EVENTS.append(('cleanup_1', ctx.cancel_event.is_set())))\n"
        "        ctx.on_cleanup(lambda: EVENTS.append(('cleanup_2', ctx.cancel_event.is_set())))\n"
        "        self._events = EVENTS\n"
        "    def create_widget(self, ctx):\n"
        "        self.widget_creations += 1\n"
        "        return {'plugin': 'alpha', 'count': self.widget_creations, 'events': self._events, 'cancel': ctx.cancel_event}\n"
        "    def on_deactivate(self):\n"
        "        EVENTS.append(('deactivate_raises', self.ctx.cancel_event.is_set()))\n"
        "        raise RuntimeError('simulated deactivate failure')\n"
    )
    plugin_b_code = (
        "from ggu_vdod.core.plugins import AmebaPlugin\n"
        "class TestPlugin(AmebaPlugin):\n"
        "    def on_activate(self, ctx):\n"
        "        ctx.commands.register('beta.run', 'Run Beta', lambda: 'beta-ran')\n"
        "    def on_deactivate(self):\n"
        "        pass\n"
    )
    m_a, z_a = _make_plugin_package("acme.alpha", plugin_a_code, entry="plugin:TestPlugin")
    m_b, z_b = _make_plugin_package(
        "acme.beta", plugin_b_code, entry="plugin:TestPlugin", surface="background_service"
    )

    host, _, _ = _make_host(
        tmp_path,
        plugin_manifests=[m_a, m_b],
        url_map={m_a.download_url: z_a, m_b.download_url: z_b},
    )
    host.subscribe(lambda ev, pid, data: events.append((ev, pid, data)))

    host.install("acme.alpha")
    host.install("acme.beta")

    # Both use module name "plugin:TestPlugin" — isolated namespaces mean both work cleanly
    active_cmds = {c.id: c for c in host.list_active_commands()}
    assert all(isinstance(c, CommandEntry) for c in active_cmds.values())
    assert set(active_cmds.keys()) == {"alpha.run", "beta.run"}
    assert active_cmds["alpha.run"].callback() == "alpha-ran"
    assert active_cmds["beta.run"].callback() == "beta-ran"

    # Non-workspace_tab plugin returns None from get_or_create_widget
    assert host.get_or_create_widget("acme.beta") is None

    # Lazy widget instantiation + caching
    w1 = host.get_or_create_widget("acme.alpha")
    w2 = host.get_or_create_widget("acme.alpha")
    assert w1 is w2
    assert w1["count"] == 1
    cancel_ev: threading.Event = w1["cancel"]
    plugin_events: list[tuple[str, bool]] = w1["events"]
    assert not cancel_ev.is_set()

    # Deactivate: cancel_event set BEFORE on_deactivate, on_cleanup hooks run EVEN IF on_deactivate raises!
    host.deactivate("acme.alpha")
    assert cancel_ev.is_set()
    assert ("deactivate_raises", True) in plugin_events
    assert ("cleanup_1", True) in plugin_events
    assert ("cleanup_2", True) in plugin_events
    # All commands for alpha removed, beta untouched
    remaining_cmds = {c.id for c in host.list_active_commands()}
    assert remaining_cmds == {"beta.run"}
    assert not host.is_active("acme.alpha")
    assert host.get_or_create_widget("acme.alpha") is None
    assert any(ev == "deactivated" and pid == "acme.alpha" for ev, pid, _ in events)

    # Re-activating creates a fresh widget on demand
    assert host.activate("acme.alpha") is True
    w3 = host.get_or_create_widget("acme.alpha")
    assert w3 is not None and w3 is not w1


# ---------------------------------------------------------------------------
# 6. Crash Containment (on_activate & create_widget)
# ---------------------------------------------------------------------------


def test_crash_containment_on_activate_and_create_widget(tmp_path: Path) -> None:
    broken_code = (
        "from ggu_vdod.core.plugins import AmebaPlugin\n"
        "class TestPlugin(AmebaPlugin):\n"
        "    def on_activate(self, ctx):\n"
        "        marker = ctx.data_dir / 'cleanup_ran.txt'\n"
        "        ctx.commands.register('broken.cmd', 'Should Be Rolled Back', lambda: None)\n"
        "        ctx.on_cleanup(lambda: marker.write_text('cleaned', encoding='utf-8'))\n"
        "        raise ValueError('kaboom during activation')\n"
        "    def on_deactivate(self):\n"
        "        pass\n"
    )
    widget_crash_code = (
        "from ggu_vdod.core.plugins import AmebaPlugin\n"
        "class TestPlugin(AmebaPlugin):\n"
        "    def on_activate(self, ctx):\n"
        "        ctx.commands.register('wcrash.cmd', 'Still Alive', lambda: 'ok')\n"
        "    def create_widget(self, ctx):\n"
        "        raise RuntimeError('widget explosion')\n"
        "    def on_deactivate(self):\n"
        "        pass\n"
    )
    healthy_code = (
        "from ggu_vdod.core.plugins import AmebaPlugin\n"
        "class TestPlugin(AmebaPlugin):\n"
        "    def on_activate(self, ctx):\n"
        "        ctx.commands.register('healthy.cmd', 'Healthy', lambda: 'healthy-ok')\n"
        "    def on_deactivate(self):\n"
        "        pass\n"
    )

    m_broken, z_broken = _make_plugin_package("acme.broken", broken_code)
    m_wcrash, z_wcrash = _make_plugin_package("acme.wcrash", widget_crash_code)
    m_healthy, z_healthy = _make_plugin_package("acme.healthy", healthy_code)

    host, _, _ = _make_host(
        tmp_path,
        plugin_manifests=[m_broken, m_wcrash, m_healthy],
        url_map={
            m_broken.download_url: z_broken,
            m_wcrash.download_url: z_wcrash,
            m_healthy.download_url: z_healthy,
        },
    )
    errors_emitted: list[tuple[str, dict[str, Any]]] = []
    host.subscribe(lambda ev, pid, data: errors_emitted.append((pid, data)) if ev == "error" else None)

    rec_broken = host.install("acme.broken")
    assert rec_broken.enabled is False
    assert rec_broken.last_error is not None
    assert "kaboom during activation" in rec_broken.last_error
    assert not host.is_active("acme.broken")
    # Cleanup ran and partial command registration was rolled back
    assert (tmp_path / "plugin_data" / "acme.broken" / "cleanup_ran.txt").read_text(encoding="utf-8") == "cleaned"
    assert host.list_active_commands() == []
    assert any(pid == "acme.broken" and d.get("phase") == "activate" for pid, d in errors_emitted)

    # Healthy plugin installs and works seamlessly despite broken plugin
    rec_healthy = host.install("acme.healthy")
    assert rec_healthy.enabled is True
    assert host.is_active("acme.healthy")
    assert [c.id for c in host.list_active_commands()] == ["healthy.cmd"]

    # Widget creation crash is also contained
    host.install("acme.wcrash")
    assert host.get_or_create_widget("acme.wcrash") is None
    wrec = host.get_record("acme.wcrash")
    assert wrec is not None and wrec.last_error is not None
    assert "widget explosion" in wrec.last_error
    assert any(pid == "acme.wcrash" and d.get("phase") == "create_widget" for pid, d in errors_emitted)


# ---------------------------------------------------------------------------
# 7. Data Preservation Across Update/Reinstall & Code Hot-Reload
# ---------------------------------------------------------------------------


def test_data_dir_preserved_across_update_reinstall_and_delete_flag(tmp_path: Path) -> None:
    code_v1 = (
        "from ggu_vdod.core.plugins import AmebaPlugin\n"
        "class TestPlugin(AmebaPlugin):\n"
        "    def on_activate(self, ctx):\n"
        "        self.ctx = ctx\n"
        "        (ctx.data_dir / 'user_prefs.json').write_text('{\"theme\":\"obsidian\"}', encoding='utf-8')\n"
        "        ctx.commands.register('ver', 'Version', lambda: 'v1')\n"
        "    def on_deactivate(self):\n"
        "        pass\n"
    )
    code_v2 = (
        "from ggu_vdod.core.plugins import AmebaPlugin\n"
        "class TestPlugin(AmebaPlugin):\n"
        "    def on_activate(self, ctx):\n"
        "        self.ctx = ctx\n"
        "        ctx.commands.register('ver', 'Version', lambda: 'v2')\n"
        "    def on_deactivate(self):\n"
        "        pass\n"
    )

    m_v1, z_v1 = _make_plugin_package("acme.notes", code_v1, version="1.0.0")
    m_v2, z_v2 = _make_plugin_package("acme.notes", code_v2, version="2.0.0")

    url_map = {m_v1.download_url: z_v1, m_v2.download_url: z_v2}
    host, _, _ = _make_host(
        tmp_path,
        plugin_manifests=[m_v1],
        url_map=url_map,
    )

    host.install("acme.notes")
    data_file = tmp_path / "plugin_data" / "acme.notes" / "user_prefs.json"
    assert data_file.is_file()
    assert host.list_active_commands()[0].callback() == "v1"

    # Update catalog to v2.0.0 and reinstall/update
    host._catalog = PluginCatalog.from_manifests([m_v2])
    rec_v2 = host.install("acme.notes")
    assert rec_v2.version == "2.0.0"
    assert data_file.read_text(encoding="utf-8") == '{"theme":"obsidian"}'
    # New v2 code must have replaced v1 in isolated namespace
    assert host.list_active_commands()[0].callback() == "v2"

    # remove(delete_user_data=False) preserves user data
    host.remove("acme.notes", delete_user_data=False)
    assert data_file.is_file()

    # Reinstall and remove(delete_user_data=True) removes user data
    host.install("acme.notes")
    host.remove("acme.notes", delete_user_data=True)
    assert not data_file.parent.exists()


# ---------------------------------------------------------------------------
# 8. Dev Sideload, Built-in Protection & UI Query Helpers
# ---------------------------------------------------------------------------


def test_sideload_builtin_protection_and_ui_query_helpers(tmp_path: Path) -> None:
    # Prepare a local unpacked plugin folder outside plugins_dir
    dev_folder = tmp_path / "dev_workspace" / "my_local_plugin"
    dev_folder.mkdir(parents=True)
    dev_manifest_dict = _base_manifest_dict(
        id="dev.local_tool",
        name="Local Dev Tool",
        surface="workspace_tab",
        entry="local_mod:DevPlugin",
    )
    (dev_folder / "plugin.json").write_text(json.dumps(dev_manifest_dict), encoding="utf-8")
    (dev_folder / "icon.svg").write_text("<svg/>", encoding="utf-8")
    (dev_folder / "local_mod.py").write_text(
        "from ggu_vdod.core.plugins import AmebaPlugin\n"
        "class DevPlugin(AmebaPlugin):\n"
        "    def on_activate(self, ctx):\n"
        "        ctx.commands.register('dev.ping', 'Ping Dev', lambda: 'pong')\n"
        "    def on_deactivate(self):\n"
        "        pass\n",
        encoding="utf-8",
    )

    builtin_events: list[str] = []

    class FakeBuiltinPlugin(AmebaPlugin):
        def on_activate(self, ctx: PluginContext) -> None:
            builtin_events.append("activate")
            ctx.commands.register("builtin.open", "Open Downloader", lambda: "opened")

        def create_widget(self, ctx: PluginContext) -> Any:
            return {"builtin_widget": True}

        def on_deactivate(self) -> None:
            builtin_events.append("deactivate")

    host, _, _ = _make_host(tmp_path)  # Uses bundled offline catalog (7 entries)
    dl_manifest = host._catalog.get("ameba.downloader")
    assert dl_manifest is not None

    rec_builtin = host.register_builtin(dl_manifest, FakeBuiltinPlugin)
    assert rec_builtin.builtin is True
    assert rec_builtin.enabled is True
    assert host.is_active("ameba.downloader")
    assert builtin_events == ["activate"]

    # Built-in is excluded from list_explore() by default, included when include_installed=True
    explore_ids = {m.id for m in host.list_explore()}
    assert "ameba.downloader" not in explore_ids
    assert "ameba.pdf_toolkit" in explore_ids
    assert "ameba.downloader" in {m.id for m in host.list_explore(include_installed=True)}

    # Sideload local developer folder
    rec_dev = host.sideload(dev_folder)
    assert rec_dev.sideloaded is True
    assert rec_dev.builtin is False
    assert rec_dev.enabled is True
    assert host.is_active("dev.local_tool")
    assert {c.id for c in host.list_active_commands()} == {"builtin.open", "dev.ping"}

    # Sidebar tab order
    assert [m.id for m in host.get_sidebar_tabs()] == ["ameba.downloader", "dev.local_tool"]
    host.set_tab_order(["dev.local_tool", "ameba.downloader"])
    assert [m.id for m in host.get_sidebar_tabs()] == ["dev.local_tool", "ameba.downloader"]

    # Toggle built-in off and back on without zip download
    host.deactivate("ameba.downloader")
    assert not host.is_active("ameba.downloader")
    assert [m.id for m in host.get_sidebar_tabs()] == ["dev.local_tool"]
    assert builtin_events == ["activate", "deactivate"]

    # Built-in rejects remove()
    with pytest.raises(PluginError, match="Built-in"):
        host.remove("ameba.downloader")

    # Toggle built-in back on
    assert host.activate("ameba.downloader") is True
    assert [m.id for m in host.get_sidebar_tabs()] == ["dev.local_tool", "ameba.downloader"]
    assert builtin_events == ["activate", "deactivate", "activate"]

    # Removing sideloaded plugin unregisters it WITHOUT deleting the developer's source folder!
    host.remove("dev.local_tool")
    assert dev_folder.is_dir()
    assert (dev_folder / "local_mod.py").is_file()
    assert host.get_record("dev.local_tool") is None


# ---------------------------------------------------------------------------
# 9. i18n Fallback (ar -> en -> default)
# ---------------------------------------------------------------------------


def test_i18n_fallback_ar_to_en_to_default(tmp_path: Path) -> None:
    current_locale = {"value": "ar-SA"}
    captured_ctx: list[PluginContext] = []

    class I18nPlugin(AmebaPlugin):
        def on_activate(self, ctx: PluginContext) -> None:
            captured_ctx.append(ctx)

        def on_deactivate(self) -> None:
            pass

    manifest = parse_manifest(
        _base_manifest_dict(
            id="ameba.i18n_test",
            builtin=True,
            i18n={
                "en": {"title": "English Title", "only_en": "Fallback English"},
                "ar": {"title": "عنوان عربي"},
            },
        )
    )
    host, _, _ = _make_host(
        tmp_path,
        locale_getter=lambda: current_locale["value"],
    )
    host.register_builtin(manifest, I18nPlugin)
    ctx = captured_ctx[0]

    # ar-SA resolves base "ar"
    assert ctx.i18n.t("title", "Default") == "عنوان عربي"
    # Missing in "ar" falls back to "en"
    assert ctx.i18n.t("only_en", "Default") == "Fallback English"
    # Missing in both "ar" and "en" falls back to default
    assert ctx.i18n.t("missing_key", "My Default") == "My Default"

    # Switching locale dynamically updates translation
    current_locale["value"] = "fr"
    assert ctx.i18n.t("title", "Default") == "English Title"
    current_locale["value"] = "en"
    assert ctx.i18n.t("title", "Default") == "English Title"


# ---------------------------------------------------------------------------
# 10. Cancellation & Zero PySide6 Imports Guard
# ---------------------------------------------------------------------------


def test_install_cancellation_leaves_no_artifacts(tmp_path: Path) -> None:
    code = (
        "from ggu_vdod.core.plugins import AmebaPlugin\n"
        "class TestPlugin(AmebaPlugin):\n"
        "    def on_activate(self, ctx): pass\n"
        "    def on_deactivate(self): pass\n"
    )
    manifest, plugin_zip = _make_plugin_package("acme.cancel_me", code)
    host, _, hits = _make_host(
        tmp_path,
        plugin_manifests=[manifest],
        url_map={manifest.download_url: plugin_zip},
    )
    cancel = threading.Event()
    cancel.set()
    stages: list[str] = []

    with pytest.raises(PluginCancelledError):
        host.install(
            "acme.cancel_me",
            progress_cb=lambda p: stages.append(p.stage),
            cancel_event=cancel,
        )

    assert "cancelled" in stages
    assert hits[manifest.download_url] == 0
    assert host.list_installed() == []


def test_archive_spoofing_wrapped_root_nested_package_and_update_rollback(tmp_path: Path) -> None:
    # 1. Single top-level wrapper folder + nested package with relative import
    nested_manifest_dict = _base_manifest_dict(
        id="acme.nested",
        name="Nested Package Plugin",
        entry="my_pkg.entry:NestedPlugin",
    )
    wrapped_zip = _make_zip(
        {
            "acme.nested-1.0.0/plugin.json": json.dumps(nested_manifest_dict),
            "acme.nested-1.0.0/icon.svg": "<svg/>",
            "acme.nested-1.0.0/my_pkg/__init__.py": "",
            "acme.nested-1.0.0/my_pkg/helper.py": "TOKEN = 'from-relative-helper'\n",
            "acme.nested-1.0.0/my_pkg/entry.py": (
                "from ggu_vdod.core.plugins import AmebaPlugin\n"
                "from .helper import TOKEN\n"
                "class NestedPlugin(AmebaPlugin):\n"
                "    def on_activate(self, ctx):\n"
                "        self.ctx = ctx\n"
                "        ctx.commands.register('nested.token', 'Token', lambda: TOKEN)\n"
                "    def on_deactivate(self):\n"
                "        pass\n"
                "    def on_uninstall(self):\n"
                "        (self.ctx.data_dir / 'uninstalled.flag').write_text('yes', encoding='utf-8')\n"
            ),
        }
    )
    nested_manifest_dict["download_url"] = f"{BASE_URL}/nested.zip"
    nested_manifest_dict["sha256"] = _sha256(wrapped_zip)
    nested_manifest_dict["size_bytes"] = len(wrapped_zip)
    nested_manifest = parse_manifest(nested_manifest_dict)

    # 2. Archive claiming mismatched plugin.json id
    spoof_inner = _base_manifest_dict(id="acme.other_id")
    spoof_zip = _make_zip({"plugin.json": json.dumps(spoof_inner), "plugin.py": ""})
    spoof_manifest = parse_manifest(
        _base_manifest_dict(
            id="acme.expected_id",
            download_url=f"{BASE_URL}/spoof.zip",
            sha256=_sha256(spoof_zip),
            size_bytes=len(spoof_zip),
        )
    )

    # 3. Archive claiming builtin=true
    escalate_inner = _base_manifest_dict(id="acme.escalate", builtin=True)
    escalate_zip = _make_zip({"plugin.json": json.dumps(escalate_inner), "plugin.py": ""})
    escalate_manifest = parse_manifest(
        _base_manifest_dict(
            id="acme.escalate",
            download_url=f"{BASE_URL}/escalate.zip",
            sha256=_sha256(escalate_zip),
            size_bytes=len(escalate_zip),
        )
    )

    # 4. Update rollback when v2 adds dep-good + dep-missing
    dep_good, dep_good_zip = _make_dep_spec("dep-good", "1.0.0")
    v2_bad_manifest, v2_bad_zip = _make_plugin_package(
        "acme.nested",
        "from ggu_vdod.core.plugins import AmebaPlugin\nclass NestedPlugin(AmebaPlugin):\n    def on_activate(self, ctx): pass\n    def on_deactivate(self): pass\n",
        version="2.0.0",
        entry="plugin:NestedPlugin",
        required_deps={"dep-good": ">=1.0.0", "dep-missing": ">=1.0.0"},
    )

    url_map = {
        nested_manifest.download_url: wrapped_zip,
        spoof_manifest.download_url: spoof_zip,
        escalate_manifest.download_url: escalate_zip,
        dep_good.url: dep_good_zip,
        v2_bad_manifest.download_url: v2_bad_zip,
    }
    host, dep_mgr, _ = _make_host(
        tmp_path,
        plugin_manifests=[nested_manifest, spoof_manifest, escalate_manifest],
        dep_specs=[dep_good],
        url_map=url_map,
    )

    with pytest.raises(PluginManifestError, match="does not match"):
        host.install("acme.expected_id")

    with pytest.raises(PluginManifestError, match="builtin=true"):
        host.install("acme.escalate")

    host.install("acme.nested")
    assert host.list_active_commands()[0].callback() == "from-relative-helper"

    # Attempt update to v2 with missing dep -> must rollback dep-good AND keep v1 intact
    host._catalog = PluginCatalog.from_manifests([v2_bad_manifest])
    with pytest.raises(DepNotFoundError):
        host.install("acme.nested")

    assert load_manifest_file(tmp_path / "plugins" / "acme.nested" / "plugin.json").version == "1.0.0"

    assert not dep_mgr.is_installed("dep-good")
    assert host.get_record("acme.nested").version == "1.0.0"
    assert host.list_active_commands()[0].callback() == "from-relative-helper"

    # Removing triggers on_uninstall()
    host.remove("acme.nested", delete_user_data=False)
    assert (tmp_path / "plugin_data" / "acme.nested" / "uninstalled.flag").read_text(encoding="utf-8") == "yes"


def test_restart_persistence_sideload_errors_and_observer_isolation(tmp_path: Path) -> None:
    code = (
        "from ggu_vdod.core.plugins import AmebaPlugin\n"
        "class TestPlugin(AmebaPlugin):\n"
        "    def on_activate(self, ctx):\n"
        "        ctx.commands.register('persist.cmd', 'Persist', lambda: 'alive')\n"
        "    def on_deactivate(self):\n"
        "        pass\n"
    )
    m_p, z_p = _make_plugin_package("acme.persist", code)
    host1, _, _ = _make_host(
        tmp_path,
        plugin_manifests=[m_p],
        url_map={m_p.download_url: z_p},
    )

    class DummyBuiltin(AmebaPlugin):
        def on_activate(self, ctx: PluginContext) -> None:
            pass

        def on_deactivate(self) -> None:
            pass

    dl_manifest = PluginCatalog().get("ameba.downloader")
    assert dl_manifest is not None
    host1.register_builtin(dl_manifest, DummyBuiltin)
    host1.deactivate("ameba.downloader")
    host1.install("acme.persist")
    host1.set_tab_order(["acme.persist", "ameba.downloader"])

    # Verify sideload error paths and observer isolation + unsubscribe
    with pytest.raises(PluginNotFoundError):
        host1.sideload(tmp_path / "does_not_exist")

    empty_dir = tmp_path / "empty_plugin"
    empty_dir.mkdir()
    with pytest.raises(PluginManifestError):
        host1.sideload(empty_dir)

    seen_events: list[str] = []

    def _bad_listener(_ev: str, _pid: str, _data: dict[str, Any]) -> None:
        raise RuntimeError("listener bug")

    def _good_listener(ev: str, _pid: str, _data: dict[str, Any]) -> None:
        seen_events.append(ev)

    host1.subscribe(_bad_listener)
    host1.subscribe(_good_listener)
    host1.deactivate("acme.persist")
    assert "deactivated" in seen_events
    host1.unsubscribe(_good_listener)
    prev_len = len(seen_events)
    host1.activate("acme.persist")
    assert len(seen_events) == prev_len

    # Simulate fresh process restart with a brand new PluginHost on the same state/dirs
    host2, _, _ = _make_host(tmp_path, plugin_manifests=[m_p])
    rec_dl = host2.register_builtin(dl_manifest, DummyBuiltin)
    # Persisted disabled state of built-in MUST be respected on restart!
    assert rec_dl.enabled is False
    assert not host2.is_active("ameba.downloader")

    activation_results = host2.activate_enabled()
    assert activation_results == {"acme.persist": True}
    assert host2.is_active("acme.persist")
    assert [m.id for m in host2.get_sidebar_tabs()] == ["acme.persist"]


def test_manifest_rejects_trailing_newlines_dots_and_invalid_multi_clause_deps() -> None:
    for bad_id in ("acme.foo\n", "acme.foo.", "acme.bar\r\n"):
        with pytest.raises(PluginManifestError):
            parse_manifest(_base_manifest_dict(id=bad_id))

    for bad_entry in ("plugin:TestPlugin\n", "plugin\n:TestPlugin"):
        with pytest.raises(PluginManifestError):
            parse_manifest(_base_manifest_dict(entry=bad_entry))

    # Multi-clause constraints must validate EVERY clause (no short-circuit bypass).
    for bad_constraint in (
        ">=2.0.0,totally_invalid_junk",
        ">=2.0.0,",
        ",>=2.0.0",
        "==9.9.9,<=not_a_ver",
    ):
        with pytest.raises(PluginManifestError):
            parse_manifest(_base_manifest_dict(required_deps={"ffmpeg": bad_constraint}))
        with pytest.raises(PluginManifestError):
            parse_manifest(_base_manifest_dict(optional_deps={"pandoc": bad_constraint}))


def test_on_uninstall_lazy_relative_import_and_namespace_module_spec(tmp_path: Path) -> None:
    manifest_dict = _base_manifest_dict(
        id="acme.spec_uninst",
        name="Spec and Uninstall Test",
        entry="pkg.main:SpecPlugin",
    )
    archive = _make_zip(
        {
            "plugin.json": json.dumps(manifest_dict),
            "icon.svg": "<svg xmlns='http://www.w3.org/2000/svg'/>",
            "pkg/__init__.py": "",
            "pkg/helper.py": "VALUE = 'helper-ok'\n",
            "pkg/cleanup_helper.py": (
                "def mark_uninstalled(data_dir):\n"
                "    (data_dir / 'lazy_uninstalled.txt').write_text('done', encoding='utf-8')\n"
            ),
            "pkg/main.py": (
                "import importlib.resources\n"
                "import importlib.util\n"
                "from ggu_vdod.core.plugins import AmebaPlugin\n"
                "class SpecPlugin(AmebaPlugin):\n"
                "    def on_activate(self, ctx):\n"
                "        self.ctx = ctx\n"
                "        top_pkg = __package__.split('.', 1)[0]\n"
                "        svg = (importlib.resources.files(top_pkg) / 'icon.svg').read_text(encoding='utf-8')\n"
                "        assert '<svg' in svg\n"
                "        assert importlib.util.find_spec(__package__ + '.helper') is not None\n"
                "    def on_deactivate(self):\n"
                "        pass\n"
                "    def on_uninstall(self):\n"
                "        from .cleanup_helper import mark_uninstalled\n"
                "        mark_uninstalled(self.ctx.data_dir)\n"
            ),
        }
    )
    manifest_dict["download_url"] = f"{BASE_URL}/spec_uninst.zip"
    manifest_dict["sha256"] = _sha256(archive)
    manifest_dict["size_bytes"] = len(archive)
    manifest = parse_manifest(manifest_dict)

    host, _, _ = _make_host(
        tmp_path,
        plugin_manifests=[manifest],
        url_map={manifest.download_url: archive},
    )
    errors: list[tuple[str, dict[str, Any]]] = []
    host.subscribe(lambda ev, pid, data: errors.append((pid, data)) if ev == "error" else None)

    rec = host.install("acme.spec_uninst")
    assert rec.enabled is True
    assert rec.last_error is None

    # Removing an active plugin keeps its package namespace intact through on_uninstall()
    # and purges it immediately afterwards.
    host.remove("acme.spec_uninst", delete_user_data=False)
    assert errors == []
    assert (
        tmp_path / "plugin_data" / "acme.spec_uninst" / "lazy_uninstalled.txt"
    ).read_text(encoding="utf-8") == "done"
    assert not any(
        mod.startswith("_ameba_plugin_acme_spec_uninst_") for mod in sys.modules
    )


def test_locked_file_update_is_non_destructive_and_wraps_plugin_error(tmp_path: Path) -> None:
    if sys.platform != "win32":
        pytest.skip("Win32 mandatory file lock behavior is Windows-specific")

    code = (
        "from ggu_vdod.core.plugins import AmebaPlugin\n"
        "class TestPlugin(AmebaPlugin):\n"
        "    def on_activate(self, ctx): pass\n"
        "    def on_deactivate(self): pass\n"
    )
    m_v1, z_v1 = _make_plugin_package(
        "acme.locked",
        code,
        version="1.0.0",
        extra_files={"z_locked.bin": b"v1-payload"},
    )
    m_v2, z_v2 = _make_plugin_package(
        "acme.locked",
        code,
        version="2.0.0",
        extra_files={"z_locked.bin": b"v2-payload"},
    )
    host, _, _ = _make_host(
        tmp_path,
        plugin_manifests=[m_v1],
        url_map={m_v1.download_url: z_v1, m_v2.download_url: z_v2},
    )
    host.install("acme.locked")
    plugin_dir = tmp_path / "plugins" / "acme.locked"
    host._catalog = PluginCatalog.from_manifests([m_v2])

    with open(plugin_dir / "z_locked.bin", "rb"):
        with pytest.raises(PluginError, match="Failed to prepare"):
            host.install("acme.locked")

    # v1 files must remain completely intact and .staging must not leak backup dirs.
    assert (plugin_dir / "plugin.json").is_file()
    assert (plugin_dir / "plugin.py").is_file()
    assert (plugin_dir / "icon.svg").is_file()
    assert (plugin_dir / "z_locked.bin").read_bytes() == b"v1-payload"
    staging_dir = tmp_path / "plugins" / ".staging"
    assert list(staging_dir.iterdir()) == []


def test_concurrent_same_plugin_install_and_remove_serialized(tmp_path: Path) -> None:
    code = (
        "from ggu_vdod.core.plugins import AmebaPlugin\n"
        "class TestPlugin(AmebaPlugin):\n"
        "    def on_activate(self, ctx):\n"
        "        ctx.commands.register('race.cmd', 'Race', lambda: 'ok')\n"
        "    def on_deactivate(self): pass\n"
    )
    m_race, z_race = _make_plugin_package("acme.race", code)
    host, _, _ = _make_host(
        tmp_path,
        plugin_manifests=[m_race],
        url_map={m_race.download_url: z_race},
    )

    in_swap = 0
    max_concurrent_swaps = 0
    swap_guard = threading.Lock()
    orig_swap = host._swap_into_place

    def _instrumented_swap(src: Path, dst: Path) -> None:
        nonlocal in_swap, max_concurrent_swaps
        with swap_guard:
            in_swap += 1
            max_concurrent_swaps = max(max_concurrent_swaps, in_swap)
        try:
            orig_swap(src, dst)
        finally:
            with swap_guard:
                in_swap -= 1

    host._swap_into_place = _instrumented_swap  # type: ignore[method-assign]

    errors: list[Exception] = []

    def _worker() -> None:
        try:
            for _ in range(3):
                host.install("acme.race")
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert max_concurrent_swaps == 1
    assert host.is_active("acme.race")


def test_sideload_rollback_on_dep_failure_and_obsolete_dep_cleanup(tmp_path: Path) -> None:
    dep_a, dep_a_zip = _make_dep_spec("dep-a", "1.0.0")
    dep_b, dep_b_zip = _make_dep_spec("dep-b", "1.0.0")

    host, dep_mgr, _ = _make_host(
        tmp_path,
        dep_specs=[dep_a, dep_b],
        url_map={dep_a.url: dep_a_zip, dep_b.url: dep_b_zip},
    )

    dev_dir = tmp_path / "dev_plugin"
    dev_dir.mkdir()
    (dev_dir / "icon.svg").write_text("<svg/>", encoding="utf-8")
    (dev_dir / "plugin.py").write_text(
        "from ggu_vdod.core.plugins import AmebaPlugin\n"
        "class DevP(AmebaPlugin):\n"
        "    def on_activate(self, ctx): pass\n"
        "    def on_deactivate(self): pass\n",
        encoding="utf-8",
    )

    # 1. Partial dep failure rolls back newly acquired dep-a
    (dev_dir / "plugin.json").write_text(
        json.dumps(
            _base_manifest_dict(
                id="dev.rollback",
                entry="plugin:DevP",
                required_deps={"dep-a": ">=1.0.0", "dep-missing": ">=1.0.0"},
            )
        ),
        encoding="utf-8",
    )
    with pytest.raises(DepNotFoundError):
        host.sideload(dev_dir)
    assert not dep_mgr.is_installed("dep-a")
    assert host.get_record("dev.rollback") is None

    # 2. Successful sideload with dep-a, then re-sideload switching to dep-b releases dep-a
    (dev_dir / "plugin.json").write_text(
        json.dumps(
            _base_manifest_dict(
                id="dev.rollback",
                version="1.0.0",
                entry="plugin:DevP",
                required_deps={"dep-a": ">=1.0.0"},
            )
        ),
        encoding="utf-8",
    )
    host.sideload(dev_dir)
    assert dep_mgr.is_installed("dep-a")

    (dev_dir / "plugin.json").write_text(
        json.dumps(
            _base_manifest_dict(
                id="dev.rollback",
                version="2.0.0",
                entry="plugin:DevP",
                required_deps={"dep-b": ">=1.0.0"},
            )
        ),
        encoding="utf-8",
    )
    host.sideload(dev_dir)
    assert not dep_mgr.is_installed("dep-a")
    assert dep_mgr.is_installed("dep-b")


def test_builtin_install_outside_catalog_rollback_and_failed_activation_stage(tmp_path: Path) -> None:
    dep_ok, dep_ok_zip = _make_dep_spec("dep-ok", "1.0.0")
    host, dep_mgr, _ = _make_host(
        tmp_path,
        plugin_manifests=[],
        dep_specs=[dep_ok],
        url_map={dep_ok.url: dep_ok_zip},
    )

    class BrokenBuiltin(AmebaPlugin):
        def on_activate(self, ctx: PluginContext) -> None:
            raise RuntimeError("broken builtin init")

        def on_deactivate(self) -> None:
            pass

    # Built-in registered outside catalog still installs via host.install()
    bm = parse_manifest(
        _base_manifest_dict(
            id="ameba.custom_builtin",
            builtin=True,
            required_deps={"dep-ok": ">=1.0.0"},
        )
    )
    host.register_builtin(bm, BrokenBuiltin, auto_enable=False)
    stages: list[tuple[str, str | None]] = []
    rec = host.install(
        "ameba.custom_builtin",
        progress_cb=lambda p: stages.append((p.stage, p.error)),
    )
    assert dep_mgr.is_installed("dep-ok")
    assert rec.enabled is False
    assert rec.last_error is not None and "broken builtin init" in rec.last_error
    assert stages[-1][0] == "failed"
    assert stages[-1][1] is not None and "broken builtin init" in stages[-1][1]

    # Built-in dep acquisition failure rolls back partial deps
    bm_fail = parse_manifest(
        _base_manifest_dict(
            id="ameba.partial_builtin",
            builtin=True,
            required_deps={"dep-ok": ">=1.0.0", "dep-missing": ">=1.0.0"},
        )
    )
    dep_mgr.release("ameba.custom_builtin", remove_orphans=True)
    assert not dep_mgr.is_installed("dep-ok")
    host.register_builtin(bm_fail, BrokenBuiltin, auto_enable=False)
    with pytest.raises(DepNotFoundError):
        host.install("ameba.partial_builtin")
    assert not dep_mgr.is_installed("dep-ok")

    # Catalog built-in not registered via register_builtin() gives a clear PluginError
    bundled_host, _, _ = _make_host(tmp_path / "bundled_check")
    with pytest.raises(PluginError, match="not registered"):
        bundled_host.install("ameba.downloader")


def test_stale_context_guards_and_corrupt_local_manifest_not_masked(tmp_path: Path) -> None:
    pandoc_spec, pandoc_zip = _make_dep_spec("pandoc", "3.6.4")
    captured: list[PluginContext] = []

    class CtxPlugin(AmebaPlugin):
        def on_activate(self, ctx: PluginContext) -> None:
            captured.append(ctx)

        def on_deactivate(self) -> None:
            pass

    manifest = parse_manifest(
        _base_manifest_dict(
            id="ameba.stale_ctx",
            builtin=True,
            optional_deps={"pandoc": ">=3.0"},
        )
    )
    host, dep_mgr, _ = _make_host(
        tmp_path,
        plugin_manifests=[manifest],
        dep_specs=[pandoc_spec],
        url_map={pandoc_spec.url: pandoc_zip},
    )
    host.register_builtin(manifest, CtxPlugin)
    stale_ctx = captured[0]

    host.deactivate("ameba.stale_ctx")

    # Stale context cannot inject ghost commands after deactivation
    with pytest.raises(PluginError, match="deactivated"):
        stale_ctx.commands.register("ghost.cmd", "Ghost", lambda: None)
    assert host.list_active_commands() == []

    # Stale context cannot bypass ctx.cancel_event by passing a fresh cancel_event
    with pytest.raises(DepCancelledError):
        stale_ctx.deps.ensure_optional("pandoc", cancel_event=threading.Event())
    assert not dep_mgr.is_installed("pandoc")

    # Late on_cleanup() hook registered after deactivation executes immediately
    late_ran = []
    stale_ctx.on_cleanup(lambda: late_ran.append(True))
    assert late_ran == [True]

    # Corrupt local plugin.json is NOT silently masked by catalog fallback
    code = (
        "from ggu_vdod.core.plugins import AmebaPlugin\n"
        "class TestPlugin(AmebaPlugin):\n"
        "    def on_activate(self, ctx): pass\n"
        "    def on_deactivate(self): pass\n"
    )
    m_local, z_local = _make_plugin_package("acme.corrupt_local", code)
    host2, _, _ = _make_host(
        tmp_path / "corrupt_case",
        plugin_manifests=[m_local],
        url_map={m_local.download_url: z_local},
    )
    host2.install("acme.corrupt_local")
    host2.deactivate("acme.corrupt_local")
    host2._loaded_manifests.pop("acme.corrupt_local", None)
    (tmp_path / "corrupt_case" / "plugins" / "acme.corrupt_local" / "plugin.json").write_text(
        "{not valid json",
        encoding="utf-8",
    )
    assert host2.get_manifest("acme.corrupt_local") is None
    assert host2.activate("acme.corrupt_local") is False


def test_core_package_has_zero_pyside6_imports() -> None:
    core_root = SOURCE_ROOT / "ggu_vdod" / "core"
    offenders: list[str] = []
    for py_file in sorted(core_root.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "PySide6" or alias.name.startswith("PySide6."):
                        offenders.append(f"{py_file}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod == "PySide6" or mod.startswith("PySide6."):
                    offenders.append(f"{py_file}: from {mod} import ...")
    assert offenders == [], f"Unexpected PySide6 imports in core/: {offenders}"
