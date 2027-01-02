"""Comprehensive offline tests for the ameba.file_viewer (GGU Viewer) plugin bridge."""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import sys
import time
import types
from unittest.mock import MagicMock, patch
import zipfile

import httpx
import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QApplication

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SOURCE_ROOT = PROJECT_ROOT / "src"
PLUGINS_ROOT = PROJECT_ROOT / "plugins"
VIEWER_PLUGIN_DIR = PLUGINS_ROOT / "ameba.file_viewer"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from ggu_vdod.converter.worker import ConversionJob
from ggu_vdod.core.deps import DepCatalog, DependencyManager, DepSpec, satisfies
from ggu_vdod.core.plugins import (
    PluginCatalog,
    PluginHost,
    PluginStateStore,
    contains_emoji,
    load_manifest_file,
)
from ggu_vdod.services.i18n import LOCALES_DIR, i18n
from ggu_vdod.ui.qt.application import create_qt_application
from ggu_vdod.ui.qt.converter_widget import ConverterWorkspaceWidget
from ggu_vdod.ui.qt.images_widget import ImagesWorkspaceWidget
from ggu_vdod.ui.qt.main_window import QtMainWindow
from ggu_vdod.ui.qt.theme import THEME_PRESETS, apply_theme

HEX_COLOR_LITERAL_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")
PLACEHOLDER_RE = re.compile(r"\{[a-zA-Z0-9_]+\}")
BIDI_CONTROL_RE = re.compile(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069\ufeff]")
ALL_11_LOCALES = ("ar", "bn", "de", "en", "es", "fr", "hi", "ja", "pt", "ru", "zh")


def _load_viewer_main_module():
    spec = importlib.util.spec_from_file_location(
        "_test_ameba_file_viewer_main",
        VIEWER_PLUGIN_DIR / "main.py",
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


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
    yield app
    app.setLayoutDirection(prev_dir)
    try:
        i18n.set_language(prev_lang, save_pref=False)
    except Exception:
        pass
    apply_theme(app, THEME_PRESETS["Dark"])


# ---------------------------------------------------------------------------
# 1. Manifest, SVG, Hygiene (0 PySide6 top-level/core, 0 hex, 0 emojis) & Dep Catalog
# ---------------------------------------------------------------------------


def test_manifest_svg_hygiene_and_imagemagick_dep_catalog() -> None:
    manifest_path = VIEWER_PLUGIN_DIR / "plugin.json"
    icon_path = VIEWER_PLUGIN_DIR / "icon.svg"
    main_path = VIEWER_PLUGIN_DIR / "main.py"

    assert manifest_path.is_file()
    assert icon_path.is_file()
    assert main_path.is_file()

    manifest = load_manifest_file(manifest_path)
    assert manifest.id == "ameba.file_viewer"
    assert manifest.name == "GGU Viewer"
    assert manifest.repo_url == "https://github.com/XerumGG/GGU_VDOD"
    assert manifest.builtin is True
    assert manifest.surface == "workspace_tab"
    assert manifest.entry == "main:Plugin"
    assert manifest.icon == "icon.svg"
    assert manifest.optional_deps == {
        "imagemagick": ">=7.0",
        "libmpv": ">=2026.0.0",
        "mupdf": ">=1.24.0",
        "pdfium": ">=1.0.0",
        "assimp": ">=5.0.0",
        "7zip": ">=24.0.0",
    }
    assert set(manifest.i18n.keys()) == set(ALL_11_LOCALES)
    en_keys = set(manifest.i18n["en"].keys())
    for loc in ALL_11_LOCALES:
        loc_tbl = manifest.i18n[loc]
        assert set(loc_tbl.keys()) == en_keys, f"Key parity mismatch in {loc}"
        for key in en_keys:
            val = loc_tbl[key]
            assert val.strip(), f"Empty {key} in {loc}"
            assert not BIDI_CONTROL_RE.search(val), f"Bidi control char in {loc}.{key}"
            assert PLACEHOLDER_RE.findall(val) != [] or PLACEHOLDER_RE.findall(manifest.i18n["en"][key]) == []
            assert set(PLACEHOLDER_RE.findall(val)) == set(PLACEHOLDER_RE.findall(manifest.i18n["en"][key])), (
                f"Placeholder mismatch in {loc}.{key}"
            )
        for key in (
            "mupdf_banner",
            "mupdf_install_btn",
            "mupdf_installing",
            "mupdf_installed",
            "mupdf_failed",
            "pdfium_banner",
            "pdfium_install_btn",
            "pdfium_installing",
            "pdfium_installed",
            "pdfium_failed",
            "assimp_banner",
            "assimp_install_btn",
            "assimp_installing",
            "assimp_installed",
            "assimp_failed",
            "sevenz_banner",
            "sevenz_install_btn",
            "sevenz_installing",
            "sevenz_installed",
            "sevenz_failed",
            "engines_status",
        ):
            assert key in loc_tbl and loc_tbl[key].strip(), f"Missing {key} in {loc}"
        assert "{mupdf}" in loc_tbl["engines_status"]
        assert "{pdfium}" in loc_tbl["engines_status"]
        assert "{assimp}" in loc_tbl["engines_status"]
        assert "{sevenz}" in loc_tbl["engines_status"]
    assert manifest.i18n["en"]["sevenz_install_btn"] == "Install Archive Engine (7-Zip)"

    svg_text = icon_path.read_text(encoding="utf-8")
    assert 'viewBox="0 0 24 24"' in svg_text
    assert 'stroke-width="2"' in svg_text
    assert "currentColor" in svg_text

    # Zero hardcoded hex colors and zero emojis across the entire plugins/ameba.file_viewer/ dir
    for file_path in VIEWER_PLUGIN_DIR.rglob("*"):
        if not file_path.is_file() or "__pycache__" in file_path.parts:
            continue
        text = file_path.read_text(encoding="utf-8")
        assert not contains_emoji(text), f"Emoji found in {file_path}"
        hex_hits = HEX_COLOR_LITERAL_RE.findall(text)
        assert hex_hits == [], f"Hardcoded hex colors {hex_hits} found in {file_path}"

    # Zero top-level PySide6 imports in plugins/ameba.file_viewer/main.py
    tree = ast.parse(main_path.read_text(encoding="utf-8"), filename=str(main_path))
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("PySide6")
        elif isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("PySide6")

    # Zero PySide6 imports anywhere under src/ggu_vdod/core/
    core_root = SOURCE_ROOT / "ggu_vdod" / "core"
    for py_file in core_root.rglob("*.py"):
        py_tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(py_tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("PySide6"), f"PySide6 import in {py_file}"
            elif isinstance(node, ast.ImportFrom):
                assert not (node.module or "").startswith("PySide6"), f"PySide6 import in {py_file}"

    # Layer B bundled_deps_catalog.json includes imagemagick (>=7.0) and libmpv (>=2026.0.0)
    dep_catalog = DepCatalog(cache_dir=None, catalog_url=None)
    im_spec = dep_catalog.get("imagemagick")
    assert im_spec is not None
    assert im_spec.id == "imagemagick"
    assert im_spec.name == "ImageMagick"
    assert satisfies(im_spec.version, ">=7.0")
    assert "magick" in im_spec.binaries
    assert im_spec.binaries["magick"].endswith(".exe")

    mpv_spec = dep_catalog.get("libmpv")
    assert mpv_spec is not None
    assert mpv_spec.id == "libmpv"
    assert mpv_spec.name == "libmpv"
    assert satisfies(mpv_spec.version, ">=2026.0.0")
    assert len(mpv_spec.sha256) == 64
    assert mpv_spec.size_bytes > 0
    assert mpv_spec.binaries.get("libmpv") == "libmpv-2.dll"

    mupdf_spec = dep_catalog.get("mupdf")
    assert mupdf_spec is not None
    assert mupdf_spec.id == "mupdf"
    assert mupdf_spec.name == "MuPDF"
    assert mupdf_spec.extract == "zip"
    assert satisfies(mupdf_spec.version, ">=1.24.0")
    assert len(mupdf_spec.sha256) == 64
    assert mupdf_spec.size_bytes > 0
    assert mupdf_spec.url.startswith("https://")
    assert mupdf_spec.binaries.get("mutool", "").endswith("mutool.exe")
    assert mupdf_spec.binaries.get("mupdf", "").endswith("mutool.exe")

    pdfium_spec = dep_catalog.get("pdfium")
    assert pdfium_spec is not None
    assert pdfium_spec.id == "pdfium"
    assert pdfium_spec.name == "PDFium"
    assert pdfium_spec.extract == "tar.gz"
    assert satisfies(pdfium_spec.version, ">=1.0.0")
    assert len(pdfium_spec.sha256) == 64
    assert pdfium_spec.size_bytes > 0
    assert pdfium_spec.url.startswith("https://github.com/bblanchon/pdfium-binaries/releases/download/")
    assert pdfium_spec.binaries.get("pdfium") == "bin/pdfium.dll"

    assimp_spec = dep_catalog.get("assimp")
    assert assimp_spec is not None
    assert assimp_spec.id == "assimp"
    assert assimp_spec.name == "Assimp"
    assert assimp_spec.extract == "zip"
    assert satisfies(assimp_spec.version, ">=5.0.0")
    assert len(assimp_spec.sha256) == 64
    assert assimp_spec.size_bytes > 0
    assert assimp_spec.url.startswith("https://github.com/assimp/assimp/releases/download/")
    assert assimp_spec.binaries.get("assimp") == "Release/assimp-vc145-mt.dll"

    sevenz_spec = dep_catalog.get("7zip")
    assert sevenz_spec is not None
    assert sevenz_spec.id == "7zip"
    assert sevenz_spec.name == "7-Zip"
    assert sevenz_spec.extract == "7z"
    assert sevenz_spec.version == "26.07"
    assert satisfies(sevenz_spec.version, ">=24.0.0")
    assert len(sevenz_spec.sha256) == 64
    assert sevenz_spec.sha256 == "8e060d5a418d7f546bfe731676c8eccf7955f529f17b15a33bf4059200c37e49"
    assert sevenz_spec.size_bytes == 1662272
    assert sevenz_spec.url == "https://github.com/ip7z/7zip/releases/download/26.07/7z2607-x64.exe"
    assert sevenz_spec.binaries.get("7zip") == "7z.exe"
    assert sevenz_spec.binaries.get("7z") == "7z.exe"


# ---------------------------------------------------------------------------
# 2. Theme JSON Export (10+1 Tokens), IPC Payload, Pipe Name & Binary Precedence
# ---------------------------------------------------------------------------


def test_theme_json_export_10_plus_1_tokens(tmp_path: Path) -> None:
    mod = _load_viewer_main_module()

    for preset_name in ("Dark", "White", "Soft Rose"):
        preset = THEME_PRESETS[preset_name]
        out_path = mod.export_theme_json(tmp_path / preset_name, preset)
        assert out_path == tmp_path / preset_name / "theme.json"
        data = json.loads(out_path.read_text(encoding="utf-8"))
        assert set(data.keys()) == set(mod.THEME_TOKEN_KEYS)
        assert len(data) == 11
        assert data["surface_bg"] == preset["window_background"]
        assert data["tab_strip_bg"] == preset["input_background"]
        assert data["tab_active_bg"] == preset["panel_background"]
        assert data["tab_inactive_bg"] == preset["log_background"]
        assert data["border"] == preset["border"]
        assert data["text_primary"] == preset["text"]
        assert data["text_muted"] == preset["muted_text"]
        assert data["accent"] == preset["accent"]
        assert data["danger"] == preset["warning"]
        assert data["checker_a"] == preset["media_background"]
        assert data["checker_b"] == preset["panel_background"]

    # Explicit 'danger' key in palette takes priority over 'warning'
    custom_palette = dict(THEME_PRESETS["Dark"])
    custom_palette["danger"] = "#ff1122"
    custom_out = mod.export_theme_json(tmp_path / "custom", custom_palette)
    custom_data = json.loads(custom_out.read_text(encoding="utf-8"))
    assert custom_data["danger"] == "#ff1122"


def test_ipc_payload_pipe_name_sanitization_and_cli_args(tmp_path: Path) -> None:
    mod = _load_viewer_main_module()

    assert mod.get_viewer_pipe_name("Alice.Smith-01") == r"\\.\pipe\ameba_ggu_viewer_alice_smith_01"
    assert mod.get_viewer_pipe_name("USER NAME!") == r"\\.\pipe\ameba_ggu_viewer_user_name_"
    assert mod.get_viewer_pipe_name("") == r"\\.\pipe\ameba_ggu_viewer_default"

    theme_json = tmp_path / "theme.json"
    sample_a = tmp_path / "a.png"
    sample_b = tmp_path / "b.mkv"
    magick_exe = tmp_path / "magick.exe"
    mpv_dll = tmp_path / "libmpv-2.dll"
    ffmpeg_exe = tmp_path / "ffmpeg.exe"
    mutool_exe = tmp_path / "mutool.exe"
    pdfium_dll = tmp_path / "pdfium.dll"
    assimp_dll = tmp_path / "assimp-vc145-mt.dll"
    blender_exe = tmp_path / "blender.exe"
    sevenz_exe = tmp_path / "7z.exe"

    payload = mod.build_ipc_payload(
        [sample_a, sample_b],
        theme_json=theme_json,
        locale="ar",
        magick_path=magick_exe,
        mpv_path=mpv_dll,
        ffmpeg_path=ffmpeg_exe,
        mutool_path=mutool_exe,
        pdfium_path=pdfium_dll,
        assimp_path=assimp_dll,
        blender_path=blender_exe,
        sevenz_path=sevenz_exe,
        ameba_ipc=r"\\.\pipe\ameba_main",
    )
    assert payload == {
        "op": "open_files",
        "paths": [str(sample_a), str(sample_b)],
        "theme_json": str(theme_json),
        "locale": "ar",
        "magick_path": str(magick_exe),
        "mpv_path": str(mpv_dll),
        "ffmpeg_path": str(ffmpeg_exe),
        "mutool_path": str(mutool_exe),
        "pdfium_path": str(pdfium_dll),
        "assimp_path": str(assimp_dll),
        "blender_path": str(blender_exe),
        "sevenz_path": str(sevenz_exe),
        "ameba_ipc": r"\\.\pipe\ameba_main",
    }

    wire = mod.encode_ipc_line(payload)
    assert wire.endswith(b"\n")
    assert b"\n" not in wire[:-1]
    assert json.loads(wire.decode("utf-8")) == payload

    # Backward-compatible omission: callers without sevenz_path still emit valid payload
    legacy_payload = mod.build_ipc_payload(
        [sample_a],
        theme_json=theme_json,
        locale="en",
    )
    assert legacy_payload["sevenz_path"] is None
    assert json.loads(mod.encode_ipc_line(legacy_payload).decode("utf-8"))["paths"] == [str(sample_a)]

    cli = mod.build_launch_command(
        tmp_path / "GGU_Viewer.exe",
        [sample_a, sample_b],
        theme_json=theme_json,
        locale="ja",
        magick_path=magick_exe,
        mpv_path=mpv_dll,
        ffmpeg_path=ffmpeg_exe,
        mutool_path=mutool_exe,
        pdfium_path=pdfium_dll,
        assimp_path=assimp_dll,
        blender_path=blender_exe,
        sevenz_path=sevenz_exe,
        ameba_ipc=r"\\.\pipe\ameba_main",
    )
    assert cli == [
        str(tmp_path / "GGU_Viewer.exe"),
        "--theme-json",
        str(theme_json),
        "--locale",
        "ja",
        "--magick-path",
        str(magick_exe),
        "--mpv-path",
        str(mpv_dll),
        "--ffmpeg-path",
        str(ffmpeg_exe),
        "--mutool-path",
        str(mutool_exe),
        "--pdfium-path",
        str(pdfium_dll),
        "--assimp-path",
        str(assimp_dll),
        "--blender-path",
        str(blender_exe),
        "--sevenz-path",
        str(sevenz_exe),
        "--ameba-ipc",
        r"\\.\pipe\ameba_main",
        str(sample_a),
        str(sample_b),
    ]

    # Optional flags omitted cleanly when None
    cli_minimal = mod.build_launch_command(
        tmp_path / "GGU_Viewer.exe",
        [],
        theme_json=theme_json,
        locale="en",
    )
    assert cli_minimal == [
        str(tmp_path / "GGU_Viewer.exe"),
        "--theme-json",
        str(theme_json),
        "--locale",
        "en",
    ]


def test_binary_lookup_precedence_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_viewer_main_module()

    repo = tmp_path / "repo"
    rel_exe = repo / "viewer-rs" / "target" / "release" / "GGU_Viewer.exe"
    dbg_exe = repo / "viewer-rs" / "target" / "debug" / "GGU_Viewer.exe"
    env_exe = tmp_path / "env_bin" / "GGU_Viewer.exe"
    mei_dir = tmp_path / "meipass"
    mei_exe = mei_dir / "GGU_Viewer.exe"
    app_dir = tmp_path / "frozen_app"
    internal_exe = app_dir / "_internal" / "GGU_Viewer.exe"
    root_exe = app_dir / "GGU_Viewer.exe"
    dep_exe = tmp_path / "dep_viewer" / "GGU_Viewer.exe"

    for p in (rel_exe, dbg_exe, env_exe, mei_exe, internal_exe, root_exe, dep_exe):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"MZ")

    fake_ctx = types.SimpleNamespace(
        deps=types.SimpleNamespace(get_binary=lambda dep_id: dep_exe if dep_id == "ggu-viewer" else None)
    )

    # 1. Env var wins
    monkeypatch.setenv("AMEBA_GGU_VIEWER_EXE", str(env_exe))
    assert mod.resolve_viewer_binary(fake_ctx, repo_root=repo) == env_exe

    # 2. Dev release beats debug
    monkeypatch.delenv("AMEBA_GGU_VIEWER_EXE", raising=False)
    assert mod.resolve_viewer_binary(fake_ctx, repo_root=repo) == rel_exe

    # 3. Dev debug when release absent
    rel_exe.unlink()
    assert mod.resolve_viewer_binary(fake_ctx, repo_root=repo) == dbg_exe

    # 4. Frozen _MEIPASS -> _internal -> app_dir
    dbg_exe.unlink()
    with patch.object(sys, "frozen", True, create=True), \
            patch.object(sys, "_MEIPASS", str(mei_dir), create=True), \
            patch.object(sys, "executable", str(app_dir / "GGU_VDOD.exe")):
        assert mod.resolve_viewer_binary(fake_ctx, repo_root=repo) == mei_exe
        mei_exe.unlink()
        assert mod.resolve_viewer_binary(fake_ctx, repo_root=repo) == internal_exe
        internal_exe.unlink()
        assert mod.resolve_viewer_binary(fake_ctx, repo_root=repo) == root_exe
        root_exe.unlink()
        # 5. Layer B dep fallback
        assert mod.resolve_viewer_binary(fake_ctx, repo_root=repo) == dep_exe


# ---------------------------------------------------------------------------
# 3. Non-Blocking Launch, Named Pipe Priority, 0-arg & Programmatic Commands
# ---------------------------------------------------------------------------


def test_plugin_commands_pipe_first_and_non_blocking_popen_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    viewer_exe = tmp_path / "GGU_Viewer.exe"
    viewer_exe.write_bytes(b"MZ")
    monkeypatch.setenv("AMEBA_GGU_VIEWER_EXE", str(viewer_exe))

    dep_mgr = DependencyManager(base_dir=tmp_path / "deps", catalog=DepCatalog.from_specs([]))
    plugins_root = tmp_path / "plugins_root"
    host = PluginHost(
        plugins_dir=plugins_root / "plugins",
        plugin_data_dir=plugins_root / "plugin_data",
        state_store=PluginStateStore.for_base_dir(plugins_root),
        catalog=PluginCatalog.from_manifests([]),
        dep_manager=dep_mgr,
        locale_getter=lambda: "de",
        bundled_plugins_dir=PLUGINS_ROOT,
    )
    try:
        assert host.is_active("ameba.file_viewer") is True
        cmds = {c.id: c for c in host.list_active_commands() if c.plugin_id == "ameba.file_viewer"}
        assert {"file_viewer.launch", "file_viewer.open_path", "file_viewer.open_paths"} <= set(cmds.keys())

        sample_img = tmp_path / "photo.png"
        sample_img.write_bytes(b"png")

        inst = host.get_active_instance("ameba.file_viewer")
        assert inst is not None
        inst.bind_host(theme_getter=lambda: THEME_PRESETS["Soft Rose"])

        # Case A: Named Pipe fails -> non-blocking subprocess.Popen called (never wait())
        fake_proc = MagicMock()
        with patch("subprocess.Popen", return_value=fake_proc) as mock_popen, \
                patch.object(sys.modules[inst.__class__.__module__], "send_named_pipe_message", return_value=False):
            # Programmatic single-path invocation
            assert cmds["file_viewer.open_path"].callback(str(sample_img)) is True
            assert mock_popen.call_count == 1
            fake_proc.wait.assert_not_called()
            fake_proc.communicate.assert_not_called()

            argv = mock_popen.call_args.args[0]
            assert argv[0] == str(viewer_exe)
            assert "--theme-json" in argv
            theme_idx = argv.index("--theme-json") + 1
            theme_path = Path(argv[theme_idx])
            assert theme_path.is_file()
            exported = json.loads(theme_path.read_text(encoding="utf-8"))
            assert exported["accent"] == THEME_PRESETS["Soft Rose"]["accent"]
            assert "--locale" in argv and argv[argv.index("--locale") + 1] == "de"
            assert argv[-1] == str(sample_img)

            # 0-arg Ctrl+K invocation works without raising TypeError
            assert cmds["file_viewer.open_path"].callback() is True
            assert cmds["file_viewer.open_paths"].callback() is True
            assert cmds["file_viewer.launch"].callback() is True
            assert mock_popen.call_count == 4

        # Case B: Named Pipe succeeds -> Popen is NOT spawned
        captured_pipe_payloads: list[dict] = []

        def _fake_pipe_send(pipe_name: str, payload: dict, **_kw) -> bool:
            captured_pipe_payloads.append({"pipe": pipe_name, "payload": payload})
            return True

        with patch("subprocess.Popen") as mock_popen, \
                patch.object(sys.modules[inst.__class__.__module__], "send_named_pipe_message", side_effect=_fake_pipe_send):
            assert cmds["file_viewer.open_paths"].callback([str(sample_img)]) is True
            mock_popen.assert_not_called()
            assert len(captured_pipe_payloads) == 1
            assert captured_pipe_payloads[0]["payload"]["op"] == "open_files"
            assert captured_pipe_payloads[0]["payload"]["paths"] == [str(sample_img)]
            assert captured_pipe_payloads[0]["payload"]["locale"] == "de"
    finally:
        host.close()
        dep_mgr.close()


# ---------------------------------------------------------------------------
# 4. Workspace Widget: 11 Locales + Arabic RTL + Optional ImageMagick Install
# ---------------------------------------------------------------------------


def test_workspace_widget_11_locales_rtl_and_optional_magick_install(
    qt_app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    viewer_exe = tmp_path / "GGU_Viewer.exe"
    viewer_exe.write_bytes(b"MZ")
    monkeypatch.setenv("AMEBA_GGU_VIEWER_EXE", str(viewer_exe))

    im_zip, im_sha = _make_dep_zip({"magick.exe": b"fake-magick"})
    im_spec = DepSpec(
        id="imagemagick",
        name="ImageMagick",
        version="7.1.1",
        update_policy="pinned",
        url="https://mock.local/deps/imagemagick.zip",
        sha256=im_sha,
        size_bytes=len(im_zip),
        extract="zip",
        binaries={"magick": "magick.exe", "imagemagick": "magick.exe"},
    )
    mpv_zip, mpv_sha = _make_dep_zip({"libmpv-2.dll": b"fake-libmpv"})
    mpv_spec = DepSpec(
        id="libmpv",
        name="libmpv",
        version="2026.12.31",
        update_policy="rolling",
        url="https://mock.local/deps/libmpv.zip",
        sha256=mpv_sha,
        size_bytes=len(mpv_zip),
        extract="zip",
        binaries={"libmpv": "libmpv-2.dll"},
    )
    mupdf_zip, mupdf_sha = _make_dep_zip({"mupdf-1.28.5-windows/mutool.exe": b"fake-mutool"})
    mupdf_spec = DepSpec(
        id="mupdf",
        name="MuPDF",
        version="1.28.5",
        update_policy="pinned",
        url="https://mock.local/deps/mupdf.zip",
        sha256=mupdf_sha,
        size_bytes=len(mupdf_zip),
        extract="zip",
        binaries={
            "mupdf": "mupdf-1.28.5-windows/mutool.exe",
            "mutool": "mupdf-1.28.5-windows/mutool.exe",
        },
    )
    pdfium_zip, pdfium_sha = _make_dep_zip({"bin/pdfium.dll": b"fake-pdfium"})
    pdfium_spec = DepSpec(
        id="pdfium",
        name="PDFium",
        version="162.0.8244",
        update_policy="rolling",
        url="https://mock.local/deps/pdfium.zip",
        sha256=pdfium_sha,
        size_bytes=len(pdfium_zip),
        extract="zip",
        binaries={"pdfium": "bin/pdfium.dll"},
    )
    assimp_zip, assimp_sha = _make_dep_zip({"Release/assimp-vc145-mt.dll": b"fake-assimp"})
    assimp_spec = DepSpec(
        id="assimp",
        name="Assimp",
        version="6.0.6",
        update_policy="pinned",
        url="https://mock.local/deps/assimp.zip",
        sha256=assimp_sha,
        size_bytes=len(assimp_zip),
        extract="zip",
        binaries={"assimp": "Release/assimp-vc145-mt.dll"},
    )
    sevenz_zip, sevenz_sha = _make_dep_zip({"7z.exe": b"fake-7z", "7z.dll": b"fake-7z-dll"})
    sevenz_spec = DepSpec(
        id="7zip",
        name="7-Zip",
        version="26.07",
        update_policy="pinned",
        url="https://mock.local/deps/7zip.zip",
        sha256=sevenz_sha,
        size_bytes=len(sevenz_zip),
        extract="zip",
        binaries={"7zip": "7z.exe", "7z": "7z.exe"},
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == im_spec.url:
            return httpx.Response(200, content=im_zip, headers={"Content-Length": str(len(im_zip))})
        if str(request.url) == mpv_spec.url:
            return httpx.Response(200, content=mpv_zip, headers={"Content-Length": str(len(mpv_zip))})
        if str(request.url) == mupdf_spec.url:
            return httpx.Response(200, content=mupdf_zip, headers={"Content-Length": str(len(mupdf_zip))})
        if str(request.url) == pdfium_spec.url:
            return httpx.Response(200, content=pdfium_zip, headers={"Content-Length": str(len(pdfium_zip))})
        if str(request.url) == assimp_spec.url:
            return httpx.Response(200, content=assimp_zip, headers={"Content-Length": str(len(assimp_zip))})
        if str(request.url) == sevenz_spec.url:
            return httpx.Response(200, content=sevenz_zip, headers={"Content-Length": str(len(sevenz_zip))})
        return httpx.Response(404)

    current_lang = {"code": "en"}
    dep_mgr = DependencyManager(
        base_dir=tmp_path / "deps",
        catalog=DepCatalog.from_specs([im_spec, mpv_spec, mupdf_spec, pdfium_spec, assimp_spec, sevenz_spec]),
        transport=httpx.MockTransport(_handler),
    )
    plugins_root = tmp_path / "plugins_root"
    host = PluginHost(
        plugins_dir=plugins_root / "plugins",
        plugin_data_dir=plugins_root / "plugin_data",
        state_store=PluginStateStore.for_base_dir(plugins_root),
        catalog=PluginCatalog.from_manifests([]),
        dep_manager=dep_mgr,
        locale_getter=lambda: current_lang["code"],
        bundled_plugins_dir=PLUGINS_ROOT,
    )
    try:
        # Isolate ProgramFiles, host C:\Program Files\7-Zip, and PATH so an installed host 7-Zip
        # does not hide the optional banner before the 1-click Layer B install.
        monkeypatch.setenv("ProgramFiles", str(tmp_path / "no_pf"))
        monkeypatch.setenv("ProgramW6432", str(tmp_path / "no_pf64"))
        monkeypatch.setenv("PATH", "")
        inst_for_patch = host.get_active_instance("ameba.file_viewer")
        assert inst_for_patch is not None
        fv_mod = sys.modules[inst_for_patch.__class__.__module__]
        real_pf_7z = Path(r"C:\Program Files\7-Zip\7z.exe")
        orig_valid_7z = fv_mod._is_valid_sevenz_executable

        def _block_host_sevenz(candidate: Path, **kw):
            try:
                if candidate.resolve() == real_pf_7z.resolve():
                    return None
            except OSError:
                pass
            return orig_valid_7z(candidate, **kw)

        with patch("shutil.which", return_value=None), \
                patch.object(fv_mod, "_is_valid_sevenz_executable", side_effect=_block_host_sevenz):
            widget = host.get_or_create_widget("ameba.file_viewer")
            assert widget is not None
            widget.show()
            qt_app.processEvents()

            # Status ready and ImageMagick, libmpv, MuPDF, PDFium, Assimp & 7-Zip optional banners visible
            assert str(viewer_exe) in widget.status_badge.text()
            assert not widget.magick_banner.isHidden()
            assert not widget.mpv_banner.isHidden()
            assert not widget.mupdf_banner.isHidden()
            assert not widget.pdfium_banner.isHidden()
            assert not widget.assimp_banner.isHidden()
            assert not widget.sevenz_banner.isHidden()

            # Verify all 11 locales render cleanly and Arabic enforces RTL
            for loc in ALL_11_LOCALES:
                current_lang["code"] = loc
                widget.retranslate_ui()
                qt_app.processEvents()
                assert widget.launch_btn.text().strip()
                assert widget.open_files_btn.text().strip()
                assert widget.mpv_install_btn.text().strip()
                assert widget.mupdf_install_btn.text().strip()
                assert widget.pdfium_install_btn.text().strip()
                assert widget.assimp_install_btn.text().strip()
                assert widget.sevenz_install_btn.text().strip()
                assert widget.engines_status_label.text().strip()
                if loc == "ar":
                    assert widget.layoutDirection() == Qt.LayoutDirection.RightToLeft
                else:
                    assert widget.layoutDirection() == Qt.LayoutDirection.LeftToRight

            # Trigger 1-click non-blocking optional ImageMagick Layer B install
            current_lang["code"] = "en"
            widget.retranslate_ui()
            widget.magick_install_btn.click()
            assert _wait_until(
                qt_app,
                lambda: dep_mgr.is_installed("imagemagick", ">=7.0")
                and widget.magick_banner.isHidden(),
                timeout_s=6.0,
            )

            # Trigger 1-click non-blocking optional Video Engine (libmpv) Layer B install
            widget.mpv_install_btn.click()
            assert _wait_until(
                qt_app,
                lambda: dep_mgr.is_installed("libmpv", ">=2026.0.0")
                and widget.mpv_banner.isHidden(),
                timeout_s=6.0,
            )

            # Trigger 1-click non-blocking optional Document Engine (MuPDF) Layer B install
            widget.mupdf_install_btn.click()
            assert _wait_until(
                qt_app,
                lambda: dep_mgr.is_installed("mupdf", ">=1.24.0")
                and widget.mupdf_banner.isHidden(),
                timeout_s=6.0,
            )

            # Trigger 1-click non-blocking optional PDF Fast Engine (PDFium) Layer B install
            widget.pdfium_install_btn.click()
            assert _wait_until(
                qt_app,
                lambda: dep_mgr.is_installed("pdfium", ">=1.0.0")
                and widget.pdfium_banner.isHidden(),
                timeout_s=6.0,
            )

            # Trigger 1-click non-blocking optional 3D Extended Engine (Assimp) Layer B install
            widget.assimp_install_btn.click()
            assert _wait_until(
                qt_app,
                lambda: dep_mgr.is_installed("assimp", ">=5.0.0")
                and widget.assimp_banner.isHidden(),
                timeout_s=6.0,
            )

            # Trigger 1-click non-blocking optional Archive Engine (7-Zip) Layer B install
            widget.sevenz_install_btn.click()
            assert _wait_until(
                qt_app,
                lambda: dep_mgr.is_installed("7zip", ">=24.0.0")
                and widget.sevenz_banner.isHidden(),
                timeout_s=6.0,
            )
            rec = host.get_record("ameba.file_viewer")
            assert rec is not None
            assert "imagemagick" in rec.active_optional_deps
            assert "libmpv" in rec.active_optional_deps
            assert "mupdf" in rec.active_optional_deps
            assert "pdfium" in rec.active_optional_deps
            assert "assimp" in rec.active_optional_deps
            assert "7zip" in rec.active_optional_deps

            # Launching after installs forwards --mpv-path/--mutool-path/--pdfium-path/--assimp-path/--sevenz-path on CLI & IPC
            inst = host.get_active_instance("ameba.file_viewer")
            assert inst is not None
            sample_vid = tmp_path / "demo.mkv"
            sample_vid.write_bytes(b"mkv")
            expected_mpv = dep_mgr.get_binary("libmpv", "libmpv")
            expected_mutool = dep_mgr.get_binary("mupdf", "mutool")
            expected_pdfium = dep_mgr.get_binary("pdfium")
            expected_assimp = dep_mgr.get_binary("assimp")
            expected_sevenz = dep_mgr.get_binary("7zip", "7z")
            assert expected_mpv is not None
            assert expected_mutool is not None
            assert expected_pdfium is not None
            assert expected_assimp is not None
            assert expected_sevenz is not None
            with patch("subprocess.Popen", return_value=MagicMock()) as mock_popen, \
                    patch.object(sys.modules[inst.__class__.__module__], "send_named_pipe_message", return_value=False):
                assert inst.open_path(sample_vid) is True
                argv = mock_popen.call_args.args[0]
                assert "--mpv-path" in argv
                assert argv[argv.index("--mpv-path") + 1] == str(expected_mpv)
                assert "--mutool-path" in argv
                assert argv[argv.index("--mutool-path") + 1] == str(expected_mutool)
                assert "--pdfium-path" in argv
                assert argv[argv.index("--pdfium-path") + 1] == str(expected_pdfium)
                assert "--assimp-path" in argv
                assert argv[argv.index("--assimp-path") + 1] == str(expected_assimp)
                assert "--sevenz-path" in argv
                assert argv[argv.index("--sevenz-path") + 1] == str(expected_sevenz)
                assert argv[-1] == str(sample_vid)

            captured_ipc: list[dict] = []
            with patch("subprocess.Popen") as mock_popen, \
                    patch.object(
                        sys.modules[inst.__class__.__module__],
                        "send_named_pipe_message",
                        side_effect=lambda _pipe, payload, **_kw: (captured_ipc.append(payload), True)[1],
                    ):
                assert inst.open_path(sample_vid) is True
                mock_popen.assert_not_called()
                assert captured_ipc[0]["mpv_path"] == str(expected_mpv)
                assert captured_ipc[0]["mutool_path"] == str(expected_mutool)
                assert captured_ipc[0]["pdfium_path"] == str(expected_pdfium)
                assert captured_ipc[0]["assimp_path"] == str(expected_assimp)
                assert captured_ipc[0]["sevenz_path"] == str(expected_sevenz)
                assert captured_ipc[0]["paths"] == [str(sample_vid)]

            widget.shutdown()
            widget.deleteLater()
            qt_app.processEvents()
    finally:
        host.close()
        dep_mgr.close()


# ---------------------------------------------------------------------------
# 5. Hot-Toggle Safety & Loose Ecosystem Integration (Converter, Images, Downloader)
# ---------------------------------------------------------------------------


def test_ecosystem_integration_and_hot_toggle_graceful_degradation(
    qt_app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    viewer_exe = tmp_path / "GGU_Viewer.exe"
    viewer_exe.write_bytes(b"MZ")
    monkeypatch.setenv("AMEBA_GGU_VIEWER_EXE", str(viewer_exe))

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
        assert win.plugin_host.is_active("ameba.file_viewer") is True
        assert win.nav_rail.plugin_tab_button("ameba.file_viewer") is not None

        # Create real sample output files (including video containers!) for all 3 plugins
        dl_out = tmp_path / "downloaded_clip.mp4"
        dl_out.write_bytes(b"video")
        dl_mkv = tmp_path / "downloaded_movie.mkv"
        dl_mkv.write_bytes(b"mkv")
        conv_src = tmp_path / "input.mov"
        conv_src.write_bytes(b"mov")
        conv_out = tmp_path / "converted.webm"
        conv_out.write_bytes(b"webm")
        img_out = tmp_path / "gallery_01.jpg"
        img_out.write_bytes(b"jpg")

        # 1. Downloader completed queue rows (MP4 & MKV video) context menu
        win._queue_reset([
            ("Clip", "https://example.com/clip", "job-1"),
            ("Movie", "https://example.com/movie", "job-2"),
        ])
        win._queue_set_status_by_row(0, "Completed", "completed")
        win._queue_set_status_by_row(1, "Completed", "completed")
        win._on_item_finished(
            "https://example.com/clip",
            True,
            "video",
            {"title": "Clip", "output_dir": str(tmp_path), "final_file": str(dl_out)},
        )
        win._on_item_finished(
            "https://example.com/movie",
            True,
            "video",
            {"title": "Movie", "output_dir": str(tmp_path), "final_file": str(dl_mkv)},
        )
        dl_menu_active = win._build_queue_context_menu(0)
        assert "open_in_viewer" in dl_menu_active._queue_actions
        assert dl_menu_active._queue_actions["open_in_viewer"].isEnabled() is True
        dl_menu_mkv = win._build_queue_context_menu(1)
        assert dl_menu_mkv._queue_actions["open_in_viewer"].isEnabled() is True

        # 2. Converter completed video output (.webm) toolbar button + context menu
        conv: ConverterWorkspaceWidget = win.converter_widget
        conv_job = ConversionJob(
            job_id="cjob-1",
            src_path=conv_src,
            dst_path=conv_out,
            src_ext="MOV",
            dst_ext="WEBM",
            status="completed",
        )
        conv._jobs_by_id[conv_job.job_id] = conv_job
        conv._append_job_row(conv_job)
        conv._on_job_finished(conv_job.job_id, True, "", "completed")
        qt_app.processEvents()

        assert not conv.open_in_viewer_btn.isHidden()
        assert conv.open_in_viewer_btn.isEnabled() is True
        conv_menu_active = conv._build_queue_context_menu(0)
        assert "open_in_viewer" in conv_menu_active._queue_actions
        assert conv_menu_active._queue_actions["open_in_viewer"].isEnabled() is True

        # 3. Images completed output toolbar button + context menu
        imgs: ImagesWorkspaceWidget = win.images_widget
        fake_asset = types.SimpleNamespace(
            url="https://example.com/gallery_01.jpg",
            filename="gallery_01.jpg",
            width=1920,
            height=1080,
            engine="smart_scrape",
        )
        imgs._upsert_queue_row(fake_asset)
        imgs._on_download_item_done(
            types.SimpleNamespace(
                asset=fake_asset,
                status="completed",
                output_path=str(img_out),
                width=1920,
                height=1080,
            )
        )
        qt_app.processEvents()

        assert not imgs.open_in_viewer_btn.isHidden()
        assert imgs.open_in_viewer_btn.isEnabled() is True
        img_menu_active = imgs._build_queue_context_menu(0)
        assert "open_in_viewer" in img_menu_active._queue_actions
        assert img_menu_active._queue_actions["open_in_viewer"].isEnabled() is True

        # Triggering Open in GGU Viewer from all 3 delegates cleanly to file_viewer.open_path
        fv_inst = win.plugin_host.get_active_instance("ameba.file_viewer")
        assert fv_inst is not None
        with patch("subprocess.Popen", return_value=MagicMock()) as mock_popen, \
                patch.object(sys.modules[fv_inst.__class__.__module__], "send_named_pipe_message", return_value=False):
            dl_menu_active._queue_actions["open_in_viewer"].trigger()
            conv.open_in_viewer_btn.click()
            imgs.open_in_viewer_btn.click()
            qt_app.processEvents()
            viewer_calls = [
                call for call in mock_popen.call_args_list
                if call.args and call.args[0] and str(call.args[0][0]) == str(viewer_exe)
            ]
            assert len(viewer_calls) == 3
            launched_targets = [call.args[0][-1] for call in viewer_calls]
            assert launched_targets == [str(dl_out), str(conv_out), str(img_out)]

        # Hot-toggle OFF ameba.file_viewer -> ALL 3 degrade cleanly with ZERO errors!
        win.plugin_host.deactivate("ameba.file_viewer")
        qt_app.processEvents()

        assert win.nav_rail.plugin_tab_button("ameba.file_viewer") is None
        assert not any(
            c.command_id.startswith("plugin:ameba.file_viewer:")
            for c in win._build_command_palette_items()
        )
        assert "open_in_viewer" not in win._build_queue_context_menu(0)._queue_actions
        assert win._open_queue_row_in_viewer(0) is False

        assert conv.open_in_viewer_btn.isHidden() is True
        assert "open_in_viewer" not in conv._build_queue_context_menu(0)._queue_actions
        assert conv._open_selected_job_in_viewer() is False

        assert imgs.open_in_viewer_btn.isHidden() is True
        assert "open_in_viewer" not in imgs._build_queue_context_menu(0)._queue_actions
        assert imgs._open_selected_output_in_viewer() is False

        # Hot-toggle ON again -> actions restore cleanly
        win.plugin_host.activate("ameba.file_viewer")
        qt_app.processEvents()
        assert not conv.open_in_viewer_btn.isHidden()
        assert not imgs.open_in_viewer_btn.isHidden()
        assert "open_in_viewer" in win._build_queue_context_menu(0)._queue_actions
    finally:
        _cleanup_window(win, qt_app)


# ---------------------------------------------------------------------------
# 6. Packaging (GGU_VDOD.spec bundles plugins/ameba.file_viewer + optional exe)
# ---------------------------------------------------------------------------


def test_spec_bundles_file_viewer_plugin_and_optional_viewer_exe(tmp_path: Path) -> None:
    spec_path = PROJECT_ROOT / "GGU_VDOD.spec"
    spec_text = spec_path.read_text(encoding="utf-8")

    def _run_spec(spec_root: Path) -> tuple[list, list]:
        captured: dict[str, list] = {}

        class _StubAnalysis:
            def __init__(self, scripts, **kwargs):
                self.scripts = scripts
                self.pure = []
                self.binaries = list(kwargs.get("binaries", []))
                self.datas = list(kwargs.get("datas", []))
                captured["datas"] = self.datas
                captured["binaries"] = self.binaries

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
                compile(spec_text, str(spec_path), "exec"),
                {
                    "__file__": str(spec_path),
                    "SPECPATH": str(spec_root),
                    "Analysis": _StubAnalysis,
                    "PYZ": lambda *a, **kw: None,
                    "EXE": lambda *a, **kw: None,
                    "COLLECT": lambda *a, **kw: None,
                },
            )
        return captured["datas"], captured["binaries"]

    # Real repo root bundles plugins/ameba.file_viewer/{plugin.json,icon.svg,main.py}
    datas, _binaries = _run_spec(PROJECT_ROOT)
    for fname in ("plugin.json", "icon.svg", "main.py"):
        assert any(
            Path(str(src)).name == fname and dest == "plugins/ameba.file_viewer"
            for src, dest in datas
        ), f"GGU_VDOD.spec missing plugins/ameba.file_viewer/{fname}"

    # Optional viewer-rs/target/release/GGU_Viewer.exe bundled into binaries when present
    fake_root = tmp_path / "spec_root"
    fake_exe = fake_root / "viewer-rs" / "target" / "release" / "GGU_Viewer.exe"
    fake_exe.parent.mkdir(parents=True, exist_ok=True)
    fake_exe.write_bytes(b"MZ")
    _d2, bins2 = _run_spec(fake_root)
    assert any(
        Path(str(src)).name == "GGU_Viewer.exe" and dest == "."
        for src, dest in bins2
    )

    # All 11 locale files have zero emojis in the new Open in GGU Viewer keys
    for loc_path in sorted(LOCALES_DIR.glob("*.json")):
        loc_data = json.loads(loc_path.read_text(encoding="utf-8"))
        for section, key in (
            ("converter", "open_in_viewer"),
            ("images", "open_in_viewer"),
            ("queue", "ctx_open_in_viewer"),
        ):
            val = loc_data[section][key]
            assert isinstance(val, str) and val.strip()
            assert not contains_emoji(val)


# ---------------------------------------------------------------------------
# 7. Inbound/Outbound ameba_ipc & open_in_converter Round-Trip Wiring
# ---------------------------------------------------------------------------


def test_ameba_ipc_and_open_in_converter_round_trip(
    qt_app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import uuid
    from PySide6.QtNetwork import QLocalSocket
    from ggu_vdod.ipc.single_instance import SingleInstanceGuard

    viewer_exe = tmp_path / "GGU_Viewer.exe"
    viewer_exe.write_bytes(b"MZ")
    monkeypatch.setenv("AMEBA_GGU_VIEWER_EXE", str(viewer_exe))

    sample_img = tmp_path / "roundtrip.png"
    sample_img.write_bytes(
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\x0bIDATx\x9cc``\x00"
        b"\x00\x00\x02\x00\x01\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82"
    )

    sock_name = f"ggu-fv-ipc-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    guard = SingleInstanceGuard(sock_name)
    assert guard.try_acquire_or_forward([], focus=False) is True

    win = QtMainWindow(
        settings={"last_update_check": int(time.time())},
        persist_settings=False,
        deps_base_dir=tmp_path / "deps",
        plugins_base_dir=tmp_path / "plugins_root",
        bundled_plugins_dir=PLUGINS_ROOT,
        ameba_ipc_pipe=guard.full_server_name,
    )
    win.show()
    qt_app.processEvents()
    try:
        # 1. Launching GGU Viewer passes --ameba-ipc <guard.full_server_name>
        fv_inst = win.plugin_host.get_active_instance("ameba.file_viewer")
        assert fv_inst is not None
        with patch("subprocess.Popen", return_value=MagicMock()) as mock_popen, \
                patch.object(sys.modules[fv_inst.__class__.__module__], "send_named_pipe_message", return_value=False):
            assert fv_inst.open_path(sample_img) is True
            argv = mock_popen.call_args.args[0]
            assert "--ameba-ipc" in argv
            assert argv[argv.index("--ameba-ipc") + 1] == guard.full_server_name

        # 2. Inbound {"op": "open_in_converter", "paths": [...]} over SingleInstanceGuard
        received_paths: list[list[str]] = []
        focus_hits: list[bool] = []
        guard.open_in_converter_requested.connect(
            lambda paths: (received_paths.append(list(paths)), win.open_paths_in_converter(paths))
        )
        guard.focus_requested.connect(lambda: focus_hits.append(True))

        client = QLocalSocket()
        client.connectToServer(sock_name)
        assert client.waitForConnected(2000) is True
        wire = (
            json.dumps({"op": "open_in_converter", "paths": [str(sample_img)]}) + "\n"
        ).encode("utf-8")
        client.write(wire)
        client.flush()
        assert _wait_until(qt_app, lambda: len(received_paths) == 1, timeout_s=4.0)
        client.disconnectFromServer()
        client.deleteLater()

        assert received_paths == [[str(sample_img)]]
        assert len(focus_hits) >= 1
        assert win.page_stack.currentIndex() == 3
        assert any(p.resolve() == sample_img.resolve() for p in win.converter_widget._staged_paths)

        # 3. Graceful degradation when ameba.converter is disabled
        win.set_active_page(0)
        win.plugin_host.deactivate("ameba.converter")
        qt_app.processEvents()
        assert win.open_paths_in_converter([str(sample_img)]) is False
        assert win.page_stack.currentIndex() != 3
    finally:
        guard.close()
        guard.deleteLater()
        _cleanup_window(win, qt_app)


# ---------------------------------------------------------------------------
# 8. Audio Container Bridge: resolve_ffmpeg_binary, --ffmpeg-path & Audio Handoff
# ---------------------------------------------------------------------------


def test_ffmpeg_binary_lookup_and_cli_ipc_forwarding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load_viewer_main_module()

    repo = tmp_path / "repo"
    repo_ffmpeg = repo / "ffmpeg" / "ffmpeg.exe"
    frozen_dir = tmp_path / "frozen_app"
    frozen_ffmpeg = frozen_dir / "ffmpeg" / "ffmpeg.exe"
    dep_ffmpeg = tmp_path / "dep_ffmpeg" / "ffmpeg.exe"
    path_ffmpeg = tmp_path / "path_bin" / "ffmpeg.exe"

    for p in (repo_ffmpeg, frozen_ffmpeg, dep_ffmpeg, path_ffmpeg):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"MZ")

    fake_ctx_with_dep = types.SimpleNamespace(
        deps=types.SimpleNamespace(
            get_binary=lambda dep_id, _bin=None: dep_ffmpeg if dep_id == "ffmpeg" else None
        )
    )
    fake_ctx_no_dep = types.SimpleNamespace(
        deps=types.SimpleNamespace(get_binary=lambda *_a, **_kw: None)
    )

    # 1. Layer B DependencyManager wins
    with patch("shutil.which", return_value=str(path_ffmpeg)):
        assert mod.resolve_ffmpeg_binary(fake_ctx_with_dep, repo_root=repo) == dep_ffmpeg

    # 2. Bundled frozen <app_dir>/ffmpeg/ffmpeg.exe beats repo & PATH
    with patch.object(sys, "frozen", True, create=True), \
            patch.object(sys, "executable", str(frozen_dir / "GGU_VDOD.exe")), \
            patch("shutil.which", return_value=str(path_ffmpeg)):
        assert mod.resolve_ffmpeg_binary(fake_ctx_no_dep, repo_root=repo) == frozen_ffmpeg

    # 3. Repo <repo_root>/ffmpeg/ffmpeg.exe beats PATH
    with patch("shutil.which", return_value=str(path_ffmpeg)):
        assert mod.resolve_ffmpeg_binary(fake_ctx_no_dep, repo_root=repo) == repo_ffmpeg

    # 4. PATH fallback when neither Layer B nor bundled exists
    repo_ffmpeg.unlink()
    with patch("shutil.which", return_value=str(path_ffmpeg)):
        assert mod.resolve_ffmpeg_binary(fake_ctx_no_dep, repo_root=repo) == path_ffmpeg

    # 5. Returns None when completely unavailable
    with patch("shutil.which", return_value=None):
        assert mod.resolve_ffmpeg_binary(fake_ctx_no_dep, repo_root=repo) is None

    # 6. Plugin.open_paths forwards --ffmpeg-path on CLI and ffmpeg_path in Named Pipe IPC
    viewer_exe = tmp_path / "GGU_Viewer.exe"
    viewer_exe.write_bytes(b"MZ")
    monkeypatch.setenv("AMEBA_GGU_VIEWER_EXE", str(viewer_exe))

    ff_zip, ff_sha = _make_dep_zip({"bin/ffmpeg.exe": b"fake-ffmpeg"})
    ff_spec = DepSpec(
        id="ffmpeg",
        name="FFmpeg",
        version="7.1.1",
        update_policy="pinned",
        url="https://mock.local/deps/ffmpeg.zip",
        sha256=ff_sha,
        size_bytes=len(ff_zip),
        extract="zip",
        binaries={"ffmpeg": "bin/ffmpeg.exe"},
    )
    dep_mgr = DependencyManager(
        base_dir=tmp_path / "deps",
        catalog=DepCatalog.from_specs([ff_spec]),
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, content=ff_zip, headers={"Content-Length": str(len(ff_zip))})
        ),
    )
    dep_mgr.acquire("ameba.converter", {"ffmpeg": ">=7.0"})
    expected_ff = dep_mgr.get_binary("ffmpeg", "ffmpeg")
    assert expected_ff is not None

    plugins_root = tmp_path / "plugins_root"
    host = PluginHost(
        plugins_dir=plugins_root / "plugins",
        plugin_data_dir=plugins_root / "plugin_data",
        state_store=PluginStateStore.for_base_dir(plugins_root),
        catalog=PluginCatalog.from_manifests([]),
        dep_manager=dep_mgr,
        bundled_plugins_dir=PLUGINS_ROOT,
    )
    try:
        inst = host.get_active_instance("ameba.file_viewer")
        assert inst is not None
        sample_flac = tmp_path / "track.flac"
        sample_flac.write_bytes(b"fLaC")

        with patch("subprocess.Popen", return_value=MagicMock()) as mock_popen, \
                patch.object(sys.modules[inst.__class__.__module__], "send_named_pipe_message", return_value=False):
            assert inst.open_path(sample_flac) is True
            argv = mock_popen.call_args.args[0]
            assert "--ffmpeg-path" in argv
            assert argv[argv.index("--ffmpeg-path") + 1] == str(expected_ff)
            assert argv[-1] == str(sample_flac)

        captured_ipc: list[dict] = []
        with patch("subprocess.Popen") as mock_popen, \
                patch.object(
                    sys.modules[inst.__class__.__module__],
                    "send_named_pipe_message",
                    side_effect=lambda _pipe, payload, **_kw: (captured_ipc.append(payload), True)[1],
                ):
            assert inst.open_path(sample_flac) is True
            mock_popen.assert_not_called()
            assert captured_ipc[0]["ffmpeg_path"] == str(expected_ff)
            assert captured_ipc[0]["paths"] == [str(sample_flac)]
    finally:
        host.close()
        dep_mgr.close()


def test_audio_file_handoff_converter_and_downloader_and_hot_toggle(
    qt_app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    viewer_exe = tmp_path / "GGU_Viewer.exe"
    viewer_exe.write_bytes(b"MZ")
    monkeypatch.setenv("AMEBA_GGU_VIEWER_EXE", str(viewer_exe))

    audio_files = {
        "mp3": tmp_path / "song.mp3",
        "flac": tmp_path / "lossless.flac",
        "wav": tmp_path / "master.wav",
        "m4a": tmp_path / "podcast.m4a",
    }
    for fpath in audio_files.values():
        fpath.write_bytes(b"audio-stub")

    win = QtMainWindow(
        settings={"last_update_check": int(time.time())},
        persist_settings=False,
        deps_base_dir=tmp_path / "deps",
        plugins_base_dir=tmp_path / "plugins_root",
        bundled_plugins_dir=PLUGINS_ROOT,
    )
    win.show()
    qt_app.processEvents()
    try:
        # 1. Downloader completed audio rows (.mp3, .m4a)
        win._queue_reset([
            ("Song", "https://example.com/song.mp3", "aud-1"),
            ("Podcast", "https://example.com/podcast.m4a", "aud-2"),
        ])
        for row_idx, (url, fpath) in enumerate((
            ("https://example.com/song.mp3", audio_files["mp3"]),
            ("https://example.com/podcast.m4a", audio_files["m4a"]),
        )):
            win._queue_set_status_by_row(row_idx, "Completed", "completed")
            win._on_item_finished(
                url,
                True,
                "audio",
                {"title": fpath.stem, "output_dir": str(tmp_path), "final_file": str(fpath)},
            )

        dl_menu_mp3 = win._build_queue_context_menu(0)
        dl_menu_m4a = win._build_queue_context_menu(1)
        assert dl_menu_mp3._queue_actions["open_in_viewer"].isEnabled() is True
        assert dl_menu_m4a._queue_actions["open_in_viewer"].isEnabled() is True

        # 2. Converter completed audio rows (.flac, .wav)
        conv: ConverterWorkspaceWidget = win.converter_widget
        for jid, src, dst, src_ext, dst_ext in (
            ("ac-1", audio_files["wav"], audio_files["flac"], "WAV", "FLAC"),
            ("ac-2", audio_files["mp3"], audio_files["wav"], "MP3", "WAV"),
        ):
            job = ConversionJob(
                job_id=jid,
                src_path=src,
                dst_path=dst,
                src_ext=src_ext,
                dst_ext=dst_ext,
                status="completed",
            )
            conv._jobs_by_id[jid] = job
            conv._append_job_row(job)
            conv._on_job_finished(jid, True, "", "completed")
        qt_app.processEvents()

        assert not conv.open_in_viewer_btn.isHidden()
        assert conv.open_in_viewer_btn.isEnabled() is True
        conv_menu_flac = conv._build_queue_context_menu(0)
        conv_menu_wav = conv._build_queue_context_menu(1)
        assert conv_menu_flac._queue_actions["open_in_viewer"].isEnabled() is True
        assert conv_menu_wav._queue_actions["open_in_viewer"].isEnabled() is True

        fv_inst = win.plugin_host.get_active_instance("ameba.file_viewer")
        assert fv_inst is not None
        with patch("subprocess.Popen", return_value=MagicMock()) as mock_popen, \
                patch.object(sys.modules[fv_inst.__class__.__module__], "send_named_pipe_message", return_value=False):
            dl_menu_mp3._queue_actions["open_in_viewer"].trigger()
            dl_menu_m4a._queue_actions["open_in_viewer"].trigger()
            conv_menu_flac._queue_actions["open_in_viewer"].trigger()
            conv_menu_wav._queue_actions["open_in_viewer"].trigger()
            qt_app.processEvents()
            viewer_calls = [
                call for call in mock_popen.call_args_list
                if call.args and call.args[0] and str(call.args[0][0]) == str(viewer_exe)
            ]
            assert [call.args[0][-1] for call in viewer_calls] == [
                str(audio_files["mp3"]),
                str(audio_files["m4a"]),
                str(audio_files["flac"]),
                str(audio_files["wav"]),
            ]

        # 3. Hot-toggle OFF -> graceful degradation
        win.plugin_host.deactivate("ameba.file_viewer")
        qt_app.processEvents()
        assert "open_in_viewer" not in win._build_queue_context_menu(0)._queue_actions
        assert conv.open_in_viewer_btn.isHidden() is True
        assert "open_in_viewer" not in conv._build_queue_context_menu(0)._queue_actions
        assert win._open_queue_row_in_viewer(0) is False
        assert conv._open_selected_job_in_viewer() is False

        # 4. Hot-toggle ON -> restores cleanly
        win.plugin_host.activate("ameba.file_viewer")
        qt_app.processEvents()
        assert "open_in_viewer" in win._build_queue_context_menu(0)._queue_actions
        assert not conv.open_in_viewer_btn.isHidden()
        assert "open_in_viewer" in conv._build_queue_context_menu(0)._queue_actions
    finally:
        _cleanup_window(win, qt_app)


# ---------------------------------------------------------------------------
# 9. Document Container Bridge: resolve_mutool_binary, --mutool-path & Doc Handoff
# ---------------------------------------------------------------------------


def test_mutool_binary_lookup_depth3_and_cli_ipc_forwarding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load_viewer_main_module()

    repo = tmp_path / "repo"
    repo_mutool = repo / "mupdf" / "mutool.exe"
    deps_base = tmp_path / "deps_root"
    nested_depth3 = deps_base / "mupdf" / "1.28.5" / "mupdf-1.28.5-windows" / "bin" / "mutool.exe"
    nested_depth2 = deps_base / "mupdf" / "1.28.5" / "mupdf-1.28.5-windows" / "mutool.exe"
    frozen_dir = tmp_path / "frozen_app"
    frozen_mutool = frozen_dir / "mupdf" / "mutool.exe"
    dep_mutool = tmp_path / "dep_mupdf" / "mutool.exe"
    path_mutool = tmp_path / "path_bin" / "mutool.exe"

    for p in (repo_mutool, nested_depth3, nested_depth2, frozen_mutool, dep_mutool, path_mutool):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"MZ")

    fake_ctx_with_dep = types.SimpleNamespace(
        deps=types.SimpleNamespace(
            get_binary=lambda dep_id, _bin=None: dep_mutool if dep_id == "mupdf" else None
        )
    )
    fake_ctx_no_dep = types.SimpleNamespace(
        deps=types.SimpleNamespace(get_binary=lambda *_a, **_kw: None)
    )

    # 1. Layer B DependencyManager.get_binary wins
    with patch("shutil.which", return_value=str(path_mutool)):
        assert (
            mod.resolve_mutool_binary(
                fake_ctx_with_dep, repo_root=repo, deps_base_dir=deps_base
            )
            == dep_mutool
        )

    # 2. Recursive depth-3 search inside <deps_base>/mupdf/ finds nested mutool.exe
    with patch("shutil.which", return_value=str(path_mutool)):
        assert (
            mod.resolve_mutool_binary(
                fake_ctx_no_dep, repo_root=repo, deps_base_dir=deps_base
            )
            == nested_depth2
        )
    nested_depth2.unlink()
    with patch("shutil.which", return_value=str(path_mutool)):
        assert (
            mod.resolve_mutool_binary(
                fake_ctx_no_dep, repo_root=repo, deps_base_dir=deps_base
            )
            == nested_depth3
        )
    nested_depth3.unlink()

    # 3. Frozen <app_dir>/mupdf/mutool.exe beats repo & PATH
    with patch.object(sys, "frozen", True, create=True), \
            patch.object(sys, "executable", str(frozen_dir / "GGU_VDOD.exe")), \
            patch("shutil.which", return_value=str(path_mutool)):
        assert (
            mod.resolve_mutool_binary(
                fake_ctx_no_dep, repo_root=repo, deps_base_dir=deps_base
            )
            == frozen_mutool
        )

    # 4. Repo <repo_root>/mupdf/mutool.exe beats PATH
    with patch("shutil.which", return_value=str(path_mutool)):
        assert (
            mod.resolve_mutool_binary(
                fake_ctx_no_dep, repo_root=repo, deps_base_dir=deps_base
            )
            == repo_mutool
        )

    # 5. PATH fallback when neither Layer B nor bundled exists
    repo_mutool.unlink()
    with patch("shutil.which", return_value=str(path_mutool)):
        assert (
            mod.resolve_mutool_binary(
                fake_ctx_no_dep, repo_root=repo, deps_base_dir=deps_base
            )
            == path_mutool
        )

    # 6. Returns None when completely unavailable
    with patch("shutil.which", return_value=None):
        assert (
            mod.resolve_mutool_binary(
                fake_ctx_no_dep, repo_root=repo, deps_base_dir=deps_base
            )
            is None
        )

    # 7. Plugin.open_path forwards --mutool-path on CLI and mutool_path in Named Pipe IPC
    viewer_exe = tmp_path / "GGU_Viewer.exe"
    viewer_exe.write_bytes(b"MZ")
    monkeypatch.setenv("AMEBA_GGU_VIEWER_EXE", str(viewer_exe))

    mupdf_zip, mupdf_sha = _make_dep_zip({"mupdf-1.28.5-windows/mutool.exe": b"fake-mutool"})
    mupdf_spec = DepSpec(
        id="mupdf",
        name="MuPDF",
        version="1.28.5",
        update_policy="pinned",
        url="https://mock.local/deps/mupdf.zip",
        sha256=mupdf_sha,
        size_bytes=len(mupdf_zip),
        extract="zip",
        binaries={
            "mupdf": "mupdf-1.28.5-windows/mutool.exe",
            "mutool": "mupdf-1.28.5-windows/mutool.exe",
        },
    )
    dep_mgr = DependencyManager(
        base_dir=tmp_path / "deps",
        catalog=DepCatalog.from_specs([mupdf_spec]),
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                200, content=mupdf_zip, headers={"Content-Length": str(len(mupdf_zip))}
            )
        ),
    )
    dep_mgr.acquire("ameba.file_viewer", {"mupdf": ">=1.24.0"})
    expected_mutool = dep_mgr.get_binary("mupdf", "mutool")
    assert expected_mutool is not None

    plugins_root = tmp_path / "plugins_root"
    host = PluginHost(
        plugins_dir=plugins_root / "plugins",
        plugin_data_dir=plugins_root / "plugin_data",
        state_store=PluginStateStore.for_base_dir(plugins_root),
        catalog=PluginCatalog.from_manifests([]),
        dep_manager=dep_mgr,
        bundled_plugins_dir=PLUGINS_ROOT,
    )
    try:
        inst = host.get_active_instance("ameba.file_viewer")
        assert inst is not None
        sample_pdf = tmp_path / "report.pdf"
        sample_pdf.write_bytes(b"%PDF-1.7\n")

        with patch("subprocess.Popen", return_value=MagicMock()) as mock_popen, \
                patch.object(
                    sys.modules[inst.__class__.__module__],
                    "send_named_pipe_message",
                    return_value=False,
                ):
            assert inst.open_path(sample_pdf) is True
            argv = mock_popen.call_args.args[0]
            assert "--mutool-path" in argv
            assert argv[argv.index("--mutool-path") + 1] == str(expected_mutool)
            assert argv[-1] == str(sample_pdf)

        captured_ipc: list[dict] = []
        with patch("subprocess.Popen") as mock_popen, \
                patch.object(
                    sys.modules[inst.__class__.__module__],
                    "send_named_pipe_message",
                    side_effect=lambda _pipe, payload, **_kw: (captured_ipc.append(payload), True)[1],
                ):
            assert inst.open_path(sample_pdf) is True
            mock_popen.assert_not_called()
            assert captured_ipc[0]["mutool_path"] == str(expected_mutool)
            assert captured_ipc[0]["paths"] == [str(sample_pdf)]
    finally:
        host.close()
        dep_mgr.close()


def test_document_file_handoff_converter_and_downloader_and_hot_toggle(
    qt_app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    viewer_exe = tmp_path / "GGU_Viewer.exe"
    viewer_exe.write_bytes(b"MZ")
    monkeypatch.setenv("AMEBA_GGU_VIEWER_EXE", str(viewer_exe))

    doc_files = {
        "pdf": tmp_path / "manual.pdf",
        "epub": tmp_path / "novel.epub",
        "cbz": tmp_path / "comic.cbz",
        "docx": tmp_path / "spec.docx",
        "pptx": tmp_path / "deck.pptx",
    }
    for fpath in doc_files.values():
        fpath.write_bytes(b"doc-stub")

    win = QtMainWindow(
        settings={"last_update_check": int(time.time())},
        persist_settings=False,
        deps_base_dir=tmp_path / "deps",
        plugins_base_dir=tmp_path / "plugins_root",
        bundled_plugins_dir=PLUGINS_ROOT,
    )
    win.show()
    qt_app.processEvents()
    try:
        # 1. Downloader completed document rows (.pdf, .epub)
        win._queue_reset([
            ("Manual", "https://example.com/manual.pdf", "doc-1"),
            ("Novel", "https://example.com/novel.epub", "doc-2"),
        ])
        for row_idx, (url, fpath) in enumerate((
            ("https://example.com/manual.pdf", doc_files["pdf"]),
            ("https://example.com/novel.epub", doc_files["epub"]),
        )):
            win._queue_set_status_by_row(row_idx, "Completed", "completed")
            win._on_item_finished(
                url,
                True,
                "document",
                {"title": fpath.stem, "output_dir": str(tmp_path), "final_file": str(fpath)},
            )

        dl_menu_pdf = win._build_queue_context_menu(0)
        dl_menu_epub = win._build_queue_context_menu(1)
        assert dl_menu_pdf._queue_actions["open_in_viewer"].isEnabled() is True
        assert dl_menu_epub._queue_actions["open_in_viewer"].isEnabled() is True

        # 2. Converter completed document rows (.cbz, .docx, .pptx)
        conv: ConverterWorkspaceWidget = win.converter_widget
        for jid, src, dst, src_ext, dst_ext in (
            ("dc-1", doc_files["pdf"], doc_files["cbz"], "PDF", "CBZ"),
            ("dc-2", doc_files["pdf"], doc_files["docx"], "PDF", "DOCX"),
            ("dc-3", doc_files["docx"], doc_files["pptx"], "DOCX", "PPTX"),
        ):
            job = ConversionJob(
                job_id=jid,
                src_path=src,
                dst_path=dst,
                src_ext=src_ext,
                dst_ext=dst_ext,
                status="completed",
            )
            conv._jobs_by_id[jid] = job
            conv._append_job_row(job)
            conv._on_job_finished(jid, True, "", "completed")
        qt_app.processEvents()

        assert not conv.open_in_viewer_btn.isHidden()
        assert conv.open_in_viewer_btn.isEnabled() is True
        conv_menu_cbz = conv._build_queue_context_menu(0)
        conv_menu_docx = conv._build_queue_context_menu(1)
        conv_menu_pptx = conv._build_queue_context_menu(2)
        assert conv_menu_cbz._queue_actions["open_in_viewer"].isEnabled() is True
        assert conv_menu_docx._queue_actions["open_in_viewer"].isEnabled() is True
        assert conv_menu_pptx._queue_actions["open_in_viewer"].isEnabled() is True

        fv_inst = win.plugin_host.get_active_instance("ameba.file_viewer")
        assert fv_inst is not None
        with patch("subprocess.Popen", return_value=MagicMock()) as mock_popen, \
                patch.object(
                    sys.modules[fv_inst.__class__.__module__],
                    "send_named_pipe_message",
                    return_value=False,
                ):
            dl_menu_pdf._queue_actions["open_in_viewer"].trigger()
            dl_menu_epub._queue_actions["open_in_viewer"].trigger()
            conv_menu_cbz._queue_actions["open_in_viewer"].trigger()
            conv_menu_docx._queue_actions["open_in_viewer"].trigger()
            conv_menu_pptx._queue_actions["open_in_viewer"].trigger()
            qt_app.processEvents()
            viewer_calls = [
                call for call in mock_popen.call_args_list
                if call.args and call.args[0] and str(call.args[0][0]) == str(viewer_exe)
            ]
            assert [call.args[0][-1] for call in viewer_calls] == [
                str(doc_files["pdf"]),
                str(doc_files["epub"]),
                str(doc_files["cbz"]),
                str(doc_files["docx"]),
                str(doc_files["pptx"]),
            ]

        # 3. Hot-toggle OFF -> graceful degradation
        win.plugin_host.deactivate("ameba.file_viewer")
        qt_app.processEvents()
        assert "open_in_viewer" not in win._build_queue_context_menu(0)._queue_actions
        assert conv.open_in_viewer_btn.isHidden() is True
        assert "open_in_viewer" not in conv._build_queue_context_menu(0)._queue_actions
        assert win._open_queue_row_in_viewer(0) is False
        assert conv._open_selected_job_in_viewer() is False

        # 4. Hot-toggle ON -> restores cleanly
        win.plugin_host.activate("ameba.file_viewer")
        qt_app.processEvents()
        assert "open_in_viewer" in win._build_queue_context_menu(0)._queue_actions
        assert not conv.open_in_viewer_btn.isHidden()
        assert "open_in_viewer" in conv._build_queue_context_menu(0)._queue_actions
    finally:
        _cleanup_window(win, qt_app)


def test_pdfium_binary_lookup_depth3_and_cli_ipc_forwarding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load_viewer_main_module()

    repo = tmp_path / "repo"
    repo_pdfium = repo / "pdfium" / "bin" / "pdfium.dll"
    deps_base = tmp_path / "deps_root"
    nested_depth3 = deps_base / "pdfium" / "162.0.8244" / "win-x64" / "bin" / "pdfium.dll"
    nested_depth2 = deps_base / "pdfium" / "162.0.8244" / "bin" / "pdfium.dll"
    frozen_dir = tmp_path / "frozen_app"
    frozen_pdfium = frozen_dir / "pdfium" / "bin" / "pdfium.dll"
    dep_pdfium = tmp_path / "dep_pdfium" / "pdfium.dll"
    path_pdfium = tmp_path / "path_bin" / "pdfium.dll"

    for p in (repo_pdfium, nested_depth3, nested_depth2, frozen_pdfium, dep_pdfium, path_pdfium):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"MZ")

    fake_ctx_with_dep = types.SimpleNamespace(
        deps=types.SimpleNamespace(
            get_binary=lambda dep_id, _bin=None: dep_pdfium if dep_id == "pdfium" else None
        )
    )
    fake_ctx_no_dep = types.SimpleNamespace(
        deps=types.SimpleNamespace(get_binary=lambda *_a, **_kw: None)
    )

    # 1. Layer B DependencyManager.get_binary wins
    with patch("shutil.which", return_value=str(path_pdfium)):
        assert (
            mod.resolve_pdfium_binary(
                fake_ctx_with_dep, repo_root=repo, deps_base_dir=deps_base
            )
            == dep_pdfium
        )

    # 2. Recursive depth-3 search inside <deps_base>/pdfium/ finds nested pdfium.dll
    with patch("shutil.which", return_value=str(path_pdfium)):
        assert (
            mod.resolve_pdfium_binary(
                fake_ctx_no_dep, repo_root=repo, deps_base_dir=deps_base
            )
            == nested_depth2
        )
    nested_depth2.unlink()
    with patch("shutil.which", return_value=str(path_pdfium)):
        assert (
            mod.resolve_pdfium_binary(
                fake_ctx_no_dep, repo_root=repo, deps_base_dir=deps_base
            )
            == nested_depth3
        )
    nested_depth3.unlink()

    # 3. Frozen <app_dir>/pdfium/bin/pdfium.dll beats repo & PATH
    with patch.object(sys, "frozen", True, create=True), \
            patch.object(sys, "executable", str(frozen_dir / "GGU_VDOD.exe")), \
            patch("shutil.which", return_value=str(path_pdfium)):
        assert (
            mod.resolve_pdfium_binary(
                fake_ctx_no_dep, repo_root=repo, deps_base_dir=deps_base
            )
            == frozen_pdfium
        )

    # 4. Repo <repo_root>/pdfium/bin/pdfium.dll beats PATH
    with patch("shutil.which", return_value=str(path_pdfium)):
        assert (
            mod.resolve_pdfium_binary(
                fake_ctx_no_dep, repo_root=repo, deps_base_dir=deps_base
            )
            == repo_pdfium
        )

    # 5. PATH fallback when neither Layer B nor bundled exists
    repo_pdfium.unlink()
    with patch("shutil.which", return_value=str(path_pdfium)):
        assert (
            mod.resolve_pdfium_binary(
                fake_ctx_no_dep, repo_root=repo, deps_base_dir=deps_base
            )
            == path_pdfium
        )

    # 6. Returns None when completely unavailable
    with patch("shutil.which", return_value=None):
        assert (
            mod.resolve_pdfium_binary(
                fake_ctx_no_dep, repo_root=repo, deps_base_dir=deps_base
            )
            is None
        )

    # 7. Plugin.open_path forwards --pdfium-path on CLI and pdfium_path in Named Pipe IPC
    viewer_exe = tmp_path / "GGU_Viewer.exe"
    viewer_exe.write_bytes(b"MZ")
    monkeypatch.setenv("AMEBA_GGU_VIEWER_EXE", str(viewer_exe))

    pdfium_zip, pdfium_sha = _make_dep_zip({"bin/pdfium.dll": b"fake-pdfium"})
    pdfium_spec = DepSpec(
        id="pdfium",
        name="PDFium",
        version="162.0.8244",
        update_policy="rolling",
        url="https://mock.local/deps/pdfium.zip",
        sha256=pdfium_sha,
        size_bytes=len(pdfium_zip),
        extract="zip",
        binaries={"pdfium": "bin/pdfium.dll"},
    )
    dep_mgr = DependencyManager(
        base_dir=tmp_path / "deps",
        catalog=DepCatalog.from_specs([pdfium_spec]),
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                200, content=pdfium_zip, headers={"Content-Length": str(len(pdfium_zip))}
            )
        ),
    )
    dep_mgr.acquire("ameba.file_viewer", {"pdfium": ">=1.0.0"})
    expected_pdfium = dep_mgr.get_binary("pdfium")
    assert expected_pdfium is not None

    plugins_root = tmp_path / "plugins_root"
    host = PluginHost(
        plugins_dir=plugins_root / "plugins",
        plugin_data_dir=plugins_root / "plugin_data",
        state_store=PluginStateStore.for_base_dir(plugins_root),
        catalog=PluginCatalog.from_manifests([]),
        dep_manager=dep_mgr,
        bundled_plugins_dir=PLUGINS_ROOT,
    )
    try:
        inst = host.get_active_instance("ameba.file_viewer")
        assert inst is not None
        sample_pdf = tmp_path / "fast.pdf"
        sample_pdf.write_bytes(b"%PDF-1.7\n")

        with patch("subprocess.Popen", return_value=MagicMock()) as mock_popen, \
                patch.object(
                    sys.modules[inst.__class__.__module__],
                    "send_named_pipe_message",
                    return_value=False,
                ):
            assert inst.open_path(sample_pdf) is True
            argv = mock_popen.call_args.args[0]
            assert "--pdfium-path" in argv
            assert argv[argv.index("--pdfium-path") + 1] == str(expected_pdfium)
            assert argv[-1] == str(sample_pdf)

        captured_ipc: list[dict] = []
        with patch("subprocess.Popen") as mock_popen, \
                patch.object(
                    sys.modules[inst.__class__.__module__],
                    "send_named_pipe_message",
                    side_effect=lambda _pipe, payload, **_kw: (captured_ipc.append(payload), True)[1],
                ):
            assert inst.open_path(sample_pdf) is True
            mock_popen.assert_not_called()
            assert captured_ipc[0]["pdfium_path"] == str(expected_pdfium)
            assert captured_ipc[0]["paths"] == [str(sample_pdf)]
    finally:
        host.close()
        dep_mgr.close()


# ---------------------------------------------------------------------------
# 10. Phase 6B 3D Studio Bridge: Assimp Layer B & Blender Discovery/Forwarding
# ---------------------------------------------------------------------------


def test_assimp_and_blender_lookup_and_cli_ipc_forwarding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load_viewer_main_module()

    repo = tmp_path / "repo"
    repo_assimp = repo / "assimp" / "Release" / "assimp-vc145-mt.dll"
    deps_base = tmp_path / "deps_root"
    nested_depth2 = deps_base / "assimp" / "6.0.6" / "Release" / "assimp-vc145-mt.dll"
    nested_depth3 = deps_base / "assimp" / "6.0.6" / "win-x64" / "Release" / "assimp.dll"
    frozen_dir = tmp_path / "frozen_app"
    frozen_assimp = frozen_dir / "assimp" / "Release" / "assimp-vc145-mt.dll"
    dep_assimp = tmp_path / "dep_assimp" / "assimp-vc145-mt.dll"
    path_assimp = tmp_path / "path_bin" / "assimp.exe"

    for p in (repo_assimp, nested_depth2, nested_depth3, frozen_assimp, dep_assimp, path_assimp):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"MZ")

    fake_ctx_with_dep = types.SimpleNamespace(
        deps=types.SimpleNamespace(
            get_binary=lambda dep_id, _bin=None: dep_assimp if dep_id == "assimp" else None
        )
    )
    fake_ctx_no_dep = types.SimpleNamespace(
        deps=types.SimpleNamespace(get_binary=lambda *_a, **_kw: None)
    )

    # 1. Layer B DependencyManager.get_binary wins
    with patch("shutil.which", return_value=str(path_assimp)):
        assert (
            mod.resolve_assimp_binary(
                fake_ctx_with_dep, repo_root=repo, deps_base_dir=deps_base
            )
            == dep_assimp
        )

    # 2. BFS depth-3 search under <deps_base>/assimp/ picks shallowest match first
    with patch("shutil.which", return_value=str(path_assimp)):
        assert (
            mod.resolve_assimp_binary(
                fake_ctx_no_dep, repo_root=repo, deps_base_dir=deps_base
            )
            == nested_depth2
        )
    nested_depth2.unlink()
    with patch("shutil.which", return_value=str(path_assimp)):
        assert (
            mod.resolve_assimp_binary(
                fake_ctx_no_dep, repo_root=repo, deps_base_dir=deps_base
            )
            == nested_depth3
        )
    nested_depth3.unlink()

    # 3. Frozen dir beats repo & PATH
    with patch.object(sys, "frozen", True, create=True), \
            patch.object(sys, "executable", str(frozen_dir / "GGU_VDOD.exe")), \
            patch("shutil.which", return_value=str(path_assimp)):
        assert (
            mod.resolve_assimp_binary(
                fake_ctx_no_dep, repo_root=repo, deps_base_dir=deps_base
            )
            == frozen_assimp
        )

    # 4. Repo dir beats PATH
    with patch("shutil.which", return_value=str(path_assimp)):
        assert (
            mod.resolve_assimp_binary(
                fake_ctx_no_dep, repo_root=repo, deps_base_dir=deps_base
            )
            == repo_assimp
        )

    # 5. PATH fallback & None when completely absent
    repo_assimp.unlink()
    with patch("shutil.which", side_effect=lambda name: str(path_assimp) if name == "assimp.exe" else None):
        assert (
            mod.resolve_assimp_binary(
                fake_ctx_no_dep, repo_root=repo, deps_base_dir=deps_base
            )
            == path_assimp
        )
    with patch("shutil.which", return_value=None):
        assert (
            mod.resolve_assimp_binary(
                fake_ctx_no_dep, repo_root=repo, deps_base_dir=deps_base
            )
            is None
        )

    # 6. resolve_blender_binary picks highest numeric version (10.1 > 5.3 > 4.5), then PATH
    blender_root = tmp_path / "Blender Foundation"
    b45 = blender_root / "Blender 4.5" / "blender.exe"
    b53 = blender_root / "Blender 5.3" / "blender.exe"
    b101 = blender_root / "Blender 10.1" / "blender.exe"
    b_path = tmp_path / "path_blender" / "blender.exe"
    for p in (b45, b53, b101, b_path):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"MZ")
    assert mod.resolve_blender_binary(blender_root=blender_root) == b101
    b101.unlink()
    assert mod.resolve_blender_binary(blender_root=blender_root) == b53
    b53.unlink()
    b45.unlink()
    with patch("shutil.which", return_value=str(b_path)):
        assert mod.resolve_blender_binary(blender_root=blender_root) == b_path
    with patch("shutil.which", return_value=None):
        assert mod.resolve_blender_binary(blender_root=blender_root) is None

    # 7. Plugin.open_path forwards --assimp-path + --blender-path on CLI and IPC
    viewer_exe = tmp_path / "GGU_Viewer.exe"
    viewer_exe.write_bytes(b"MZ")
    monkeypatch.setenv("AMEBA_GGU_VIEWER_EXE", str(viewer_exe))

    assimp_zip, assimp_sha = _make_dep_zip({"Release/assimp-vc145-mt.dll": b"fake-assimp"})
    assimp_spec = DepSpec(
        id="assimp",
        name="Assimp",
        version="6.0.6",
        update_policy="pinned",
        url="https://mock.local/deps/assimp.zip",
        sha256=assimp_sha,
        size_bytes=len(assimp_zip),
        extract="zip",
        binaries={"assimp": "Release/assimp-vc145-mt.dll"},
    )
    dep_mgr = DependencyManager(
        base_dir=tmp_path / "deps",
        catalog=DepCatalog.from_specs([assimp_spec]),
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                200, content=assimp_zip, headers={"Content-Length": str(len(assimp_zip))}
            )
        ),
    )
    dep_mgr.acquire("ameba.file_viewer", {"assimp": ">=5.0.0"})
    expected_assimp = dep_mgr.get_binary("assimp")
    assert expected_assimp is not None

    plugins_root = tmp_path / "plugins_root"
    host = PluginHost(
        plugins_dir=plugins_root / "plugins",
        plugin_data_dir=plugins_root / "plugin_data",
        state_store=PluginStateStore.for_base_dir(plugins_root),
        catalog=PluginCatalog.from_manifests([]),
        dep_manager=dep_mgr,
        bundled_plugins_dir=PLUGINS_ROOT,
    )
    try:
        inst = host.get_active_instance("ameba.file_viewer")
        assert inst is not None
        sample_dae = tmp_path / "model.dae"
        sample_dae.write_bytes(b"<COLLADA/>")
        fv_mod = sys.modules[inst.__class__.__module__]

        with patch("subprocess.Popen", return_value=MagicMock()) as mock_popen, \
                patch.object(fv_mod, "resolve_blender_binary", return_value=b_path), \
                patch.object(fv_mod, "send_named_pipe_message", return_value=False):
            assert inst.open_path(sample_dae) is True
            argv = mock_popen.call_args.args[0]
            assert "--assimp-path" in argv
            assert argv[argv.index("--assimp-path") + 1] == str(expected_assimp)
            assert "--blender-path" in argv
            assert argv[argv.index("--blender-path") + 1] == str(b_path)
            assert argv[-1] == str(sample_dae)

        captured_ipc: list[dict] = []
        with patch("subprocess.Popen") as mock_popen, \
                patch.object(fv_mod, "resolve_blender_binary", return_value=b_path), \
                patch.object(
                    fv_mod,
                    "send_named_pipe_message",
                    side_effect=lambda _pipe, payload, **_kw: (captured_ipc.append(payload), True)[1],
                ):
            assert inst.open_path(sample_dae) is True
            mock_popen.assert_not_called()
            assert captured_ipc[0]["assimp_path"] == str(expected_assimp)
            assert captured_ipc[0]["blender_path"] == str(b_path)
            assert captured_ipc[0]["paths"] == [str(sample_dae)]
    finally:
        host.close()
        dep_mgr.close()


# ---------------------------------------------------------------------------
# 11. Phase 7 Archive Bridge: 7-Zip Discovery, Security, CLI/IPC & Extensions
# ---------------------------------------------------------------------------


def test_sevenz_binary_lookup_security_and_cli_ipc_forwarding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tempfile

    mod = _load_viewer_main_module()

    deps_base = tmp_path / "deps_root"
    nested_depth2 = deps_base / "7zip" / "26.07" / "7z.exe"
    nested_depth3 = deps_base / "7zip" / "26.07" / "win-x64" / "7z.exe"
    pf_root = tmp_path / "ProgramFiles"
    pf_7z = pf_root / "7-Zip" / "7z.exe"
    repo_root = tmp_path / "repo"
    viewer_dir = repo_root / "viewer-rs" / "target" / "release"
    viewer_exe = viewer_dir / "GGU_Viewer.exe"
    app_rel_7z = repo_root / "7zip" / "7z.exe"
    dep_7z = tmp_path / "dep_7z" / "7z.exe"
    path_dir = tmp_path / "trusted_path"
    path_7z = path_dir / "7z.exe"
    cwd_dir = tmp_path / "untrusted_cwd"
    cwd_7z = cwd_dir / "7z.exe"
    archive_dir = tmp_path / "archive_folder"
    archive_7z = archive_dir / "7z.exe"
    peek_dir = Path(tempfile.gettempdir()) / "ggu_viewer_archive_peek" / "test_bridge_session"
    peek_7z = peek_dir / "7z.exe"

    for p in (
        nested_depth2,
        nested_depth3,
        pf_7z,
        viewer_exe,
        app_rel_7z,
        dep_7z,
        path_7z,
        cwd_7z,
        archive_7z,
        peek_7z,
    ):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"MZ")

    # Also place a decoy 7zr.exe in PATH — must never be selected
    (path_dir / "7zr.exe").write_bytes(b"MZ")

    fake_ctx_with_dep = types.SimpleNamespace(
        deps=types.SimpleNamespace(
            get_binary=lambda dep_id, _bin=None: dep_7z if dep_id == "7zip" else None
        )
    )
    fake_ctx_no_dep = types.SimpleNamespace(
        deps=types.SimpleNamespace(get_binary=lambda *_a, **_kw: None)
    )
    fake_ctx_peek_dep = types.SimpleNamespace(
        deps=types.SimpleNamespace(
            get_binary=lambda dep_id, _bin=None: peek_7z if dep_id == "7zip" else None
        )
    )

    monkeypatch.chdir(cwd_dir)
    monkeypatch.setenv("ProgramFiles", str(pf_root))
    monkeypatch.setenv("ProgramW6432", str(tmp_path / "no_pf64"))
    monkeypatch.setenv("AMEBA_GGU_VIEWER_EXE", str(viewer_exe))
    monkeypatch.setenv("PATH", str(path_dir))

    try:
        # 1. Layer B get_binary wins (and rejects peek dir)
        assert (
            mod.resolve_sevenz_binary(
                fake_ctx_with_dep, repo_root=repo_root, deps_base_dir=deps_base
            )
            == dep_7z.resolve()
        )

        # 2. BFS depth-3 in deps/7zip wins over Program Files
        assert (
            mod.resolve_sevenz_binary(
                fake_ctx_no_dep, repo_root=repo_root, deps_base_dir=deps_base
            )
            == nested_depth2.resolve()
        )
        nested_depth2.unlink()
        assert (
            mod.resolve_sevenz_binary(
                fake_ctx_no_dep, repo_root=repo_root, deps_base_dir=deps_base
            )
            == nested_depth3.resolve()
        )
        nested_depth3.unlink()

        # 3. Program Files beats app-relative and PATH
        assert (
            mod.resolve_sevenz_binary(
                fake_ctx_no_dep, repo_root=repo_root, deps_base_dir=deps_base
            )
            == pf_7z.resolve()
        )
        # Skip C:\Program Files\7-Zip fallback when testing steps 4-5 on a dev box with 7-Zip installed
        with patch.object(sys, "platform", "win32"):
            pf_7z.unlink()
            # Wait: also ensure real host C:\Program Files\7-Zip\7z.exe doesn't shadow steps 4-5
            real_pf = Path(r"C:\Program Files\7-Zip\7z.exe")
            orig_is_valid = mod._is_valid_sevenz_executable

            def _block_host_pf(candidate: Path, **kw):
                try:
                    if candidate.resolve() == real_pf.resolve():
                        return None
                except OSError:
                    pass
                return orig_is_valid(candidate, **kw)

            with patch.object(mod, "_is_valid_sevenz_executable", side_effect=_block_host_pf):
                # 4. Validated app-relative ancestor (3 levels up from release/) beats PATH
                assert (
                    mod.resolve_sevenz_binary(
                        fake_ctx_no_dep, repo_root=repo_root, deps_base_dir=deps_base
                    )
                    == app_rel_7z.resolve()
                )
                app_rel_7z.unlink()

                # 5. Trusted absolute PATH beats nothing else and skips 7zr.exe
                assert (
                    mod.resolve_sevenz_binary(
                        fake_ctx_no_dep, repo_root=repo_root, deps_base_dir=deps_base
                    )
                    == path_7z.resolve()
                )
                path_7z.unlink()

                # 6. Untrusted cwd, relative PATH, archive_dir, and temp peek dir are ALL rejected
                monkeypatch.setenv("PATH", f".{os.pathsep}{cwd_dir}{os.pathsep}{archive_dir}{os.pathsep}{peek_dir}")
                assert (
                    mod.resolve_sevenz_binary(
                        fake_ctx_no_dep,
                        repo_root=repo_root,
                        deps_base_dir=deps_base,
                        archive_dir=archive_dir,
                    )
                    is None
                )
                assert (
                    mod.resolve_sevenz_binary(
                        fake_ctx_peek_dep,
                        repo_root=repo_root,
                        deps_base_dir=deps_base,
                        archive_dir=archive_dir,
                    )
                    is None
                )
                # Layer B returning archive_dir/7z.exe is also rejected
                fake_ctx_archive_dep = types.SimpleNamespace(
                    deps=types.SimpleNamespace(
                        get_binary=lambda dep_id, _bin=None: archive_7z if dep_id == "7zip" else None
                    )
                )
                assert (
                    mod.resolve_sevenz_binary(
                        fake_ctx_archive_dep,
                        repo_root=repo_root,
                        deps_base_dir=deps_base,
                        archive_dir=archive_dir,
                    )
                    is None
                )
    finally:
        import shutil as _shutil

        _shutil.rmtree(peek_dir, ignore_errors=True)

    # 7. Plugin.open_path forwards --sevenz-path on CLI and sevenz_path in IPC
    sevenz_zip, sevenz_sha = _make_dep_zip({"7z.exe": b"fake-7z", "7z.dll": b"fake-7z-dll"})
    sevenz_spec = DepSpec(
        id="7zip",
        name="7-Zip",
        version="26.07",
        update_policy="pinned",
        url="https://mock.local/deps/7zip.zip",
        sha256=sevenz_sha,
        size_bytes=len(sevenz_zip),
        extract="zip",
        binaries={"7zip": "7z.exe", "7z": "7z.exe"},
    )
    dep_mgr = DependencyManager(
        base_dir=tmp_path / "deps_live",
        catalog=DepCatalog.from_specs([sevenz_spec]),
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                200, content=sevenz_zip, headers={"Content-Length": str(len(sevenz_zip))}
            )
        ),
    )
    dep_mgr.acquire("ameba.file_viewer", {"7zip": ">=24.0.0"})
    expected_sevenz = dep_mgr.get_binary("7zip", "7z")
    assert expected_sevenz is not None

    plugins_root = tmp_path / "plugins_root_7z"
    host = PluginHost(
        plugins_dir=plugins_root / "plugins",
        plugin_data_dir=plugins_root / "plugin_data",
        state_store=PluginStateStore.for_base_dir(plugins_root),
        catalog=PluginCatalog.from_manifests([]),
        dep_manager=dep_mgr,
        bundled_plugins_dir=PLUGINS_ROOT,
    )
    try:
        inst = host.get_active_instance("ameba.file_viewer")
        assert inst is not None
        sample_rar = tmp_path / "bundle.rar"
        sample_rar.write_bytes(b"Rar!\x1a\x07\x01\x00")
        fv_mod = sys.modules[inst.__class__.__module__]

        with patch("subprocess.Popen", return_value=MagicMock()) as mock_popen, \
                patch.object(fv_mod, "send_named_pipe_message", return_value=False):
            assert inst.open_path(sample_rar) is True
            argv = mock_popen.call_args.args[0]
            assert "--sevenz-path" in argv
            assert argv[argv.index("--sevenz-path") + 1] == str(expected_sevenz.resolve())
            assert argv[-1] == str(sample_rar)

        captured_ipc: list[dict] = []
        with patch("subprocess.Popen") as mock_popen, \
                patch.object(
                    fv_mod,
                    "send_named_pipe_message",
                    side_effect=lambda _pipe, payload, **_kw: (captured_ipc.append(payload), True)[1],
                ):
            assert inst.open_path(sample_rar) is True
            mock_popen.assert_not_called()
            assert captured_ipc[0]["sevenz_path"] == str(expected_sevenz.resolve())
            assert captured_ipc[0]["paths"] == [str(sample_rar)]
    finally:
        host.close()
        dep_mgr.close()


def test_accepted_archive_extensions_62_and_owner_safety() -> None:
    mod = _load_viewer_main_module()

    assert len(mod.ACCEPTED_ARCHIVE_LAYER_A_EXTENSIONS) == 24
    assert len(mod.ACCEPTED_ARCHIVE_LAYER_B_EXTENSIONS) == 38
    assert mod.ACCEPTED_ARCHIVE_LAYER_A_EXTENSIONS.isdisjoint(mod.ACCEPTED_ARCHIVE_LAYER_B_EXTENSIONS)
    assert len(mod.ACCEPTED_ARCHIVE_EXTENSIONS) == 62
    assert all(ext == ext.lower() and not ext.startswith(".") for ext in mod.ACCEPTED_ARCHIVE_EXTENSIONS)

    # Compound tar suffixes & representative Layer A/B extensions
    for sample in (
        "backup.tar.gz",
        "backup.tar.bz2",
        "backup.tar.xz",
        "backup.tar.zst",
        "project.sb3",
        "mod.gmd2",
        "pack.brarchive",
        "doom.wad",
        "disk.vhdx",
        "linux.squashfs",
        "split.001",
        "firmware.scap",
        "ARCHIVE.RAR",
    ):
        assert mod.is_accepted_archive_path(sample) is True, sample

    # Existing non-archive owners must never be claimed as archive candidates
    for non_archive in (
        "cbz",
        "flv",
        "swf",
        "svgz",
        "kra",
        "ora",
        "krz",
        "har",
        "apm",
        "docx",
        "xlsx",
        "pptx",
        "epub",
        "3mf",
        "kmz",
        "usdz",
    ):
        assert non_archive not in mod.ACCEPTED_ARCHIVE_EXTENSIONS, non_archive
        assert mod.is_accepted_archive_path(f"sample.{non_archive}") is False

    # Cross-check exact set parity if viewer-core sniff.rs defines ALL_ARCHIVE_EXTENSIONS
    sniff_rs = PROJECT_ROOT / "viewer-rs" / "crates" / "viewer-core" / "src" / "sniff.rs"
    sniff_text = sniff_rs.read_text(encoding="utf-8")
    match = re.search(
        r"ALL_ARCHIVE_EXTENSIONS\s*:\s*&\[&str\]\s*=\s*&\[(.*?)\];",
        sniff_text,
        flags=re.DOTALL,
    )
    if match is not None:
        rust_exts = set(re.findall(r'"([^"]+)"', match.group(1)))
        assert rust_exts == set(mod.ACCEPTED_ARCHIVE_EXTENSIONS)


def test_accepted_font_and_photometric_extensions_and_plugin_locales() -> None:
    mod = _load_viewer_main_module()

    expected_fonts = ("ttf", "otf", "ttc", "otc", "woff", "woff2", "pfb", "pfa", "bdf", "pcf")
    expected_photo = ("ies", "ldt")
    assert mod.ACCEPTED_FONT_EXTENSIONS == expected_fonts
    assert len(mod.ACCEPTED_FONT_EXTENSIONS) == 10
    assert mod.ACCEPTED_PHOTOMETRIC_EXTENSIONS == expected_photo
    assert len(mod.ACCEPTED_PHOTOMETRIC_EXTENSIONS) == 2
    assert set(mod.ACCEPTED_FONT_EXTENSIONS).isdisjoint(set(mod.ACCEPTED_PHOTOMETRIC_EXTENSIONS))
    assert set(mod.ACCEPTED_FONT_EXTENSIONS).isdisjoint(mod.ACCEPTED_ARCHIVE_EXTENSIONS)
    assert set(mod.ACCEPTED_PHOTOMETRIC_EXTENSIONS).isdisjoint(mod.ACCEPTED_ARCHIVE_EXTENSIONS)
    assert all(
        ext == ext.lower() and not ext.startswith(".")
        for ext in (*mod.ACCEPTED_FONT_EXTENSIONS, *mod.ACCEPTED_PHOTOMETRIC_EXTENSIONS)
    )

    for sample in (
        "Inter.ttf",
        "SourceSerif.OTF",
        "Noto.ttc",
        "CJK.otc",
        "web.woff",
        "web.woff2",
        "legacy.pfb",
        "legacy.pfa",
        "term.bdf",
        "x11.pcf",
    ):
        assert mod.is_accepted_font_path(sample) is True, sample
        assert mod.is_accepted_photometric_path(sample) is False, sample

    for sample in ("downlight.ies", "flood.LDT"):
        assert mod.is_accepted_photometric_path(sample) is True, sample
        assert mod.is_accepted_font_path(sample) is False, sample

    # Cross-check exact Rust parity and pfa/pfb graduation from EXCLUDED_MEDIA_EXTENSIONS.
    sniff_rs = PROJECT_ROOT / "viewer-rs" / "crates" / "viewer-core" / "src" / "sniff.rs"
    sniff_text = sniff_rs.read_text(encoding="utf-8")
    font_match = re.search(
        r"ALL_FONT_EXTENSIONS\s*:\s*&\[&str\]\s*=\s*&\[(.*?)\];",
        sniff_text,
        flags=re.DOTALL,
    )
    photo_match = re.search(
        r"ALL_PHOTOMETRIC_EXTENSIONS\s*:\s*&\[&str\]\s*=\s*&\[(.*?)\];",
        sniff_text,
        flags=re.DOTALL,
    )
    excluded_match = re.search(
        r"EXCLUDED_MEDIA_EXTENSIONS\s*:\s*&\[&str\]\s*=\s*&\[(.*?)\];",
        sniff_text,
        flags=re.DOTALL,
    )
    if font_match is not None:
        assert set(re.findall(r'"([^"]+)"', font_match.group(1))) == set(
            mod.ACCEPTED_FONT_EXTENSIONS
        )
        if excluded_match is not None:
            excluded = set(re.findall(r'"([^"]+)"', excluded_match.group(1)))
            assert "pfa" not in excluded
            assert "pfb" not in excluded
            assert len(excluded) == 16
    if photo_match is not None:
        assert set(re.findall(r'"([^"]+)"', photo_match.group(1))) == set(
            mod.ACCEPTED_PHOTOMETRIC_EXTENSIONS
        )

    # Verify strict 11/11 plugin.json locale parity and updated descriptions mentioning fonts & photometric lighting.
    manifest = load_manifest_file(VIEWER_PLUGIN_DIR / "plugin.json")
    assert set(manifest.i18n.keys()) == set(ALL_11_LOCALES)
    en_keys = set(manifest.i18n["en"].keys())
    assert "font" in manifest.description.lower()
    assert "photometric" in manifest.description.lower()
    assert manifest.i18n["en"]["description"] == manifest.description
    for loc in ALL_11_LOCALES:
        tbl = manifest.i18n[loc]
        assert set(tbl.keys()) == en_keys
        assert tbl["description"].strip()
        assert not contains_emoji(tbl["description"])
        assert not BIDI_CONTROL_RE.search(tbl["description"])
    # Distinct localized descriptions (no untranslated English copies in non-English locales)
    for loc in ALL_11_LOCALES:
        if loc != "en":
            assert manifest.i18n[loc]["description"] != manifest.i18n["en"]["description"], loc
