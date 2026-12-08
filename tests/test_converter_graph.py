"""Tests for Universal File Converter graph, adapters, workers, and Bento Qt workspace."""

from __future__ import annotations

import ast
import csv
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from unittest.mock import patch
import wave
import xml.etree.ElementTree as ET
import zipfile

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from PIL import Image
from PySide6.QtCore import QEvent
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QSystemTrayIcon

from ggu_vdod.config.paths import get_default_ffmpeg_path, get_default_ffprobe_path
from ggu_vdod.converter import (
    TARGET_CATALOG,
    ConversionCancelledError,
    ConversionEdge,
    ConversionError,
    ConversionGraph,
    build_default_conversion_graph,
    extract_video_keyframe_bytes,
    inspect_optional_capabilities,
    normalize_ext,
    probe_file,
)
from ggu_vdod.converter.adapters.ffmpeg_adapter import parse_ffmpeg_progress_line
from ggu_vdod.converter.worker import (
    ConversionJob,
    ConversionQueueManager,
    QuickPreviewCache,
    QuickPreviewRunnable,
    resolve_output_path,
)

REQUIRED_THEMES = ("White", "Yellow", "Dark", "Light Grey", "Midnight Blue")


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
        return QtMainWindow(settings=settings, persist_settings=persist_settings)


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


def _make_sample_wav(path: Path, duration_sec: float = 0.25, sample_rate: int = 8000) -> Path:
    n_frames = int(duration_sec * sample_rate)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x10\x00\xf0\xff" * (n_frames // 2))
    return path


def _make_sample_png(path: Path, size: tuple[int, int] = (48, 32), color=(255, 80, 40, 200)) -> Path:
    img = Image.new("RGBA", size, color)
    img.save(path, format="PNG")
    return path


def test_pure_python_core_has_zero_pyside6_imports():
    core_files = [
        SOURCE_ROOT / "ggu_vdod" / "converter" / "graph.py",
        SOURCE_ROOT / "ggu_vdod" / "converter" / "probe.py",
        SOURCE_ROOT / "ggu_vdod" / "converter" / "adapters" / "__init__.py",
        SOURCE_ROOT / "ggu_vdod" / "converter" / "adapters" / "ffmpeg_adapter.py",
        SOURCE_ROOT / "ggu_vdod" / "converter" / "adapters" / "pillow_adapter.py",
        SOURCE_ROOT / "ggu_vdod" / "converter" / "adapters" / "stdlib_adapter.py",
        SOURCE_ROOT / "ggu_vdod" / "converter" / "adapters" / "optional_adapters.py",
    ]
    for path in core_files:
        assert path.is_file(), f"Missing converter core module: {path}"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("PySide6"), f"Forbidden PySide6 import in {path}"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not mod.startswith("PySide6"), f"Forbidden PySide6 import in {path}"


def test_catalog_deduplication_and_extension_aliases():
    exts = [spec.ext for spec in TARGET_CATALOG]
    assert len(exts) == 23
    assert len(set(exts)) == len(exts), "TARGET_CATALOG must not contain duplicate extensions"

    assert normalize_ext(" .jpeg ") == "JPG"
    assert normalize_ext("jpe") == "JPG"
    assert normalize_ext(".tif") == "TIFF"
    assert normalize_ext("htm") == "HTML"
    assert normalize_ext("markdown") == "MD"
    assert normalize_ext("") == ""
    assert normalize_ext(None) == ""


def test_graph_routing_multihop_prefer_engine_and_anti_waterfalls(tmp_path):
    graph = build_default_conversion_graph(which_fn=lambda _: None, find_spec_fn=lambda _: None)

    # Direct & alias resolution
    direct = graph.find_route(".jpeg", "png")
    assert direct is not None
    assert direct.src_ext == "JPG"
    assert direct.dst_ext == "PNG"
    assert direct.steps == 1
    assert direct.engines == ("Pillow",)

    # prefer_engine weighting on PNG -> WEBP (Pillow vs FFmpeg)
    route_auto = graph.find_route("PNG", "WEBP", prefer_engine="auto")
    route_pillow = graph.find_route("PNG", "WEBP", prefer_engine="pillow")
    route_ffmpeg = graph.find_route("PNG", "WEBP", prefer_engine="ffmpeg")
    assert route_auto is not None and route_auto.engines == ("Pillow",)
    assert route_pillow is not None and route_pillow.engines == ("Pillow",)
    assert route_ffmpeg is not None and route_ffmpeg.engines == ("FFmpeg",)

    # prefer_engine Pandoc when pandoc binary is discovered
    graph_pandoc = build_default_conversion_graph(
        which_fn=lambda name: "/usr/bin/pandoc" if name == "pandoc" else None,
        find_spec_fn=lambda _: None,
    )
    route_pandoc = graph_pandoc.find_route("MD", "HTML", prefer_engine="pandoc")
    assert route_pandoc is not None
    assert route_pandoc.engines == ("Pandoc",)

    # Multi-hop custom graph path resolution (A -> B -> C where A -> C has no direct edge)
    custom = ConversionGraph(catalog=())
    custom.add_edge(ConversionEdge("FMT_A", "FMT_B", 1.0, "Alpha", lambda s, d: d))
    custom.add_edge(ConversionEdge("FMT_B", "FMT_C", 1.5, "Beta", lambda s, d: d))
    multi = custom.find_route("FMT_A", "FMT_C")
    assert multi is not None
    assert multi.hops == ("FMT_A", "FMT_B", "FMT_C")
    assert multi.steps == 2
    assert multi.engines == ("Alpha", "Beta")
    assert multi.total_cost == pytest.approx(2.5)

    # Anti-waterfalls guarantee & unreachable formats
    for impossible_src, impossible_dst in (
        ("TXT", "MP4"),
        ("MP3", "DOCX"),
        ("ZIP", "MP4"),
        ("JSON", "WAV"),
        ("UNKNOWN", "PNG"),
    ):
        assert graph.find_route(impossible_src, impossible_dst) is None

    dummy_src = tmp_path / "sample.txt"
    dummy_src.write_text("hello", encoding="utf-8")
    with pytest.raises(ConversionError, match="No conversion route available"):
        graph.execute_route(dummy_src, tmp_path / "out.mp4")


def test_optional_adapters_graceful_registration():
    caps_none = inspect_optional_capabilities(which_fn=lambda _: None, find_spec_fn=lambda _: None)
    assert caps_none == {
        "pandoc": False,
        "soffice": False,
        "vtracer": False,
        "pypdf": False,
        "cairosvg": False,
        "weasyprint": False,
    }
    graph_none = build_default_conversion_graph(which_fn=lambda _: None, find_spec_fn=lambda _: None)
    assert graph_none.find_route("MD", "DOCX") is None
    assert graph_none.find_route("DOCX", "PDF") is None
    assert graph_none.find_route("PNG", "SVG") is None
    assert graph_none.find_route("PDF", "TXT") is None

    caps_all = inspect_optional_capabilities(
        which_fn=lambda name: f"/mock/bin/{name}" if name in {"pandoc", "soffice", "vtracer"} else None,
        find_spec_fn=lambda mod: object() if mod in {"vtracer", "pypdf", "cairosvg", "weasyprint"} else None,
    )
    assert all(caps_all.values())

    graph_all = build_default_conversion_graph(
        which_fn=lambda name: f"/mock/bin/{name}" if name in {"pandoc", "soffice", "vtracer"} else None,
        find_spec_fn=lambda mod: object() if mod in {"vtracer", "pypdf", "cairosvg", "weasyprint"} else None,
    )
    assert graph_all.find_route("MD", "DOCX") is not None
    assert graph_all.find_route("DOCX", "PDF") is not None
    assert graph_all.find_route("PNG", "SVG") is not None
    assert graph_all.find_route("PDF", "TXT") is not None


def test_temporary_directory_cleanup_on_success_error_and_cancel(tmp_path):
    captured_dirs: list[Path] = []

    def _step1(src: Path, dst: Path, opts: dict) -> Path:
        captured_dirs.append(Path(opts["_temp_dir"]))
        dst.write_text(src.read_text(encoding="utf-8") + "|s1", encoding="utf-8")
        return dst

    def _step2_ok(src: Path, dst: Path, opts: dict) -> Path:
        captured_dirs.append(Path(opts["_temp_dir"]))
        dst.write_text(src.read_text(encoding="utf-8") + "|s2", encoding="utf-8")
        return dst

    def _step2_fail(src: Path, dst: Path, opts: dict) -> Path:
        captured_dirs.append(Path(opts["_temp_dir"]))
        raise RuntimeError("boom during step 2")

    def _step1_cancel(src: Path, dst: Path, opts: dict) -> Path:
        captured_dirs.append(Path(opts["_temp_dir"]))
        opts["_cancel_event"].set()
        dst.write_text("partial", encoding="utf-8")
        return dst

    src_file = tmp_path / "input.a"
    src_file.write_text("seed", encoding="utf-8")

    # 1. Success cleanup
    g_ok = ConversionGraph(catalog=())
    g_ok.add_edge(ConversionEdge("A", "B", 1.0, "T1", _step1))
    g_ok.add_edge(ConversionEdge("B", "C", 1.0, "T2", _step2_ok))
    out_ok = g_ok.execute_route(src_file, tmp_path / "ok.c")
    assert out_ok.is_file()
    assert out_ok.read_text(encoding="utf-8") == "seed|s1|s2"
    assert captured_dirs and all(not d.exists() for d in captured_dirs)

    # 2. Error cleanup
    captured_dirs.clear()
    g_err = ConversionGraph(catalog=())
    g_err.add_edge(ConversionEdge("A", "B", 1.0, "T1", _step1))
    g_err.add_edge(ConversionEdge("B", "C", 1.0, "T2", _step2_fail))
    with pytest.raises(RuntimeError, match="boom during step 2"):
        g_err.execute_route(src_file, tmp_path / "fail.c")
    assert captured_dirs and all(not d.exists() for d in captured_dirs)
    assert not (tmp_path / "fail.c").exists()

    # 3. Mid-conversion cancel_event cleanup
    captured_dirs.clear()
    cancel_ev = threading.Event()
    g_cancel = ConversionGraph(catalog=())
    g_cancel.add_edge(ConversionEdge("A", "B", 1.0, "T1", _step1_cancel))
    g_cancel.add_edge(ConversionEdge("B", "C", 1.0, "T2", _step2_ok))
    with pytest.raises(ConversionCancelledError):
        g_cancel.execute_route(src_file, tmp_path / "cancel.c", cancel_event=cancel_ev)
    assert captured_dirs and all(not d.exists() for d in captured_dirs)
    assert not (tmp_path / "cancel.c").exists()


def test_real_pillow_smoke_conversions(tmp_path):
    graph = build_default_conversion_graph(which_fn=lambda _: None, find_spec_fn=lambda _: None)

    png_path = _make_sample_png(tmp_path / "sample.png")
    jpg_path = graph.execute_route(png_path, tmp_path / "sample.jpg")
    webp_path = graph.execute_route(jpg_path, tmp_path / "sample.webp")
    ico_path = graph.execute_route(webp_path, tmp_path / "sample.ico")
    pdf_path = graph.execute_route(ico_path, tmp_path / "sample.pdf")

    for p in (jpg_path, webp_path, ico_path, pdf_path):
        assert p.is_file() and p.stat().st_size > 0
    assert pdf_path.read_bytes().startswith(b"%PDF-")

    with Image.open(jpg_path) as im:
        assert im.format == "JPEG"
    with Image.open(webp_path) as im:
        assert im.format == "WEBP"
    with Image.open(ico_path) as im:
        assert im.format == "ICO"

    # Animated GIF -> animated WEBP preservation
    f1 = Image.new("RGBA", (32, 32), (255, 0, 0, 255))
    f2 = Image.new("RGBA", (32, 32), (0, 128, 255, 255))
    anim_gif = tmp_path / "anim.gif"
    f1.save(anim_gif, format="GIF", save_all=True, append_images=[f2], duration=[80, 80], loop=0)
    anim_webp = graph.execute_route(anim_gif, tmp_path / "anim.webp")
    assert anim_webp.is_file()
    with Image.open(anim_webp) as im:
        assert getattr(im, "n_frames", 1) >= 2


def test_real_stdlib_smoke_conversions(tmp_path):
    graph = build_default_conversion_graph(which_fn=lambda _: None, find_spec_fn=lambda _: None)

    json_src = tmp_path / "records.json"
    json_src.write_text(
        json.dumps([{"name": "Alpha", "score": 10}, {"name": "Beta", "score": 25}]),
        encoding="utf-8",
    )
    csv_out = graph.execute_route(json_src, tmp_path / "records.csv")
    xml_out = graph.execute_route(csv_out, tmp_path / "records.xml")
    html_out = graph.execute_route(xml_out, tmp_path / "records.html")
    txt_out = graph.execute_route(html_out, tmp_path / "records.txt")

    for p in (csv_out, xml_out, html_out, txt_out):
        assert p.is_file() and p.stat().st_size > 0

    with csv_out.open("r", encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 2 and rows[0]["name"] == "Alpha"
    ET.parse(xml_out)
    assert "<html" in html_out.read_text(encoding="utf-8").lower()
    assert "Alpha" in txt_out.read_text(encoding="utf-8")

    # MD -> HTML -> TXT
    md_src = tmp_path / "notes.md"
    md_src.write_text("# Heading\n\n- **Item One**\n- Item Two\n", encoding="utf-8")
    md_html = graph.execute_route(md_src, tmp_path / "notes.html")
    md_txt = graph.execute_route(md_html, tmp_path / "notes.txt")
    assert "<h1>Heading</h1>" in md_html.read_text(encoding="utf-8")
    assert "Item One" in md_txt.read_text(encoding="utf-8")

    # TXT -> ZIP archive
    zip_out = graph.execute_route(md_txt, tmp_path / "notes.zip")
    assert zipfile.is_zipfile(zip_out)
    with zipfile.ZipFile(zip_out, "r") as zf:
        assert "notes.txt" in zf.namelist()


def test_real_ffmpeg_and_ffprobe_smoke_conversions(tmp_path):
    ffmpeg_exe = get_default_ffmpeg_path()
    if not ffmpeg_exe or not Path(ffmpeg_exe).is_file():
        pytest.skip("FFmpeg binary not available in test environment")

    assert parse_ffmpeg_progress_line("out_time_us=1000000", 2.0) == (pytest.approx(0.5), False)
    assert parse_ffmpeg_progress_line("progress=end", 2.0) == (pytest.approx(1.0), True)

    graph = build_default_conversion_graph(
        ffmpeg_path=ffmpeg_exe,
        which_fn=lambda _: None,
        find_spec_fn=lambda _: None,
    )

    wav_src = _make_sample_wav(tmp_path / "tone.wav")
    mp3_out = graph.execute_route(wav_src, tmp_path / "tone.mp3")
    flac_out = graph.execute_route(wav_src, tmp_path / "tone.flac")
    assert mp3_out.is_file() and mp3_out.stat().st_size > 0
    assert flac_out.is_file() and flac_out.stat().st_size > 0
    assert flac_out.read_bytes().startswith(b"fLaC")

    # Generate synthetic MP4 clip and test probe_file + keyframe extraction + MP4 -> MP3
    mp4_src = tmp_path / "clip.mp4"
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    gen = subprocess.run(
        [
            ffmpeg_exe,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=96x64:d=0.6:r=10",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=0.6",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(mp4_src),
        ],
        capture_output=True,
        creationflags=creationflags,
        timeout=20,
    )
    if gen.returncode != 0 or not mp4_src.is_file():
        pytest.skip(f"Synthetic MP4 generation failed in environment: {gen.stderr[:200]}")

    info = probe_file(mp4_src, run_ffprobe=True, custom_ffmpeg_path=ffmpeg_exe)
    assert info.ext == "MP4"
    assert info.category == "Video"
    if get_default_ffprobe_path():
        assert info.ffprobe_used is True
        assert info.width == 96 and info.height == 64

    frame_bytes = extract_video_keyframe_bytes(mp4_src, ffmpeg_path=ffmpeg_exe)
    assert len(frame_bytes) > 64
    assert frame_bytes.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff"))

    extracted_mp3 = graph.execute_route(mp4_src, tmp_path / "clip.mp3")
    assert extracted_mp3.is_file() and extracted_mp3.stat().st_size > 0


def test_resolve_output_path_avoids_overwrite(tmp_path):
    src = tmp_path / "photo.png"
    src.write_bytes(b"png")
    same_ext_out = resolve_output_path(src, "PNG", dest_mode="source")
    assert same_ext_out.name == "photo (converted).png"

    same_ext_out.write_bytes(b"converted")
    next_out = resolve_output_path(src, "PNG", dest_mode="source")
    assert next_out.name == "photo (converted 2).png"


def test_converter_ui_themes_contrast_navigation_cache_and_queue(qt_app, isolated_env, tmp_path):
    from ggu_vdod.ui.qt.theme import THEME_PRESETS, _contrast_ratio, theme_palette_tokens

    win = _make_window(qt_app)
    try:
        win.resize(1440, 900)
        win.show()
        qt_app.processEvents()

        # 1. NavigationRail placement & page_stack index 3
        rail = win.nav_rail
        rail_layout = rail.layout()
        assert rail_layout.indexOf(rail.sessions_btn) < rail_layout.indexOf(rail.converter_btn)
        assert rail_layout.indexOf(rail.converter_btn) < rail_layout.indexOf(rail.inbox_btn)
        win.developer_mode_act.setChecked(True)
        qt_app.processEvents()
        assert rail.converter_btn.geometry().bottom() < rail.developer_header.y()
        assert rail.developer_header.geometry().bottom() < rail.inbox_btn.y()
        win.developer_mode_act.setChecked(False)
        qt_app.processEvents()
        assert win.main_tab_widget.count() == 4
        rail.converter_btn.click()
        qt_app.processEvents()
        assert win.page_stack.currentIndex() == 3
        assert win.page_stack.currentWidget() is win.converter_widget

        cw = win.converter_widget

        # 2. BubbleProgressBanner idle == False (0% idle timer CPU)
        assert cw.route_banner.is_animating() is False
        cw.route_banner.set_running(True)
        assert cw.route_banner.is_animating() is True
        cw.route_banner.set_state("completed")
        assert cw.route_banner.is_animating() is False
        cw.route_banner.set_state("idle")
        assert cw.route_banner.is_animating() is False

        # 3. Responsive Bento card alignment across 1280x720..1920x1080
        for w, h in ((1280, 720), (1440, 900), (1920, 1080)):
            win.resize(w, h)
            qt_app.processEvents()
            in_geo = cw.input_card.geometry()
            tgt_geo = cw.target_card.geometry()
            bot_geo = cw.bottom_card.geometry()
            assert in_geo.y() == tgt_geo.y()
            assert abs(in_geo.bottom() - tgt_geo.bottom()) <= 1
            assert bot_geo.y() > in_geo.bottom()
            assert cw.convert_btn.height() >= 24 and cw.convert_btn.width() >= 100

        # 4. All 5 required themes: popup palettes never black-on-black, contrast >= 4.5
        for theme_name in REQUIRED_THEMES:
            win._on_title_theme_selected(theme_name)
            qt_app.processEvents()
            tokens = theme_palette_tokens(THEME_PRESETS[theme_name])

            for combo in (cw.engine_combo, cw.dest_combo):
                view_pal = combo.view().palette()
                base_col = view_pal.color(QPalette.ColorRole.Base)
                text_col = view_pal.color(QPalette.ColorRole.Text)
                if tokens["is_light"]:
                    assert base_col.name().lower() != "#000000", f"{theme_name} combo popup leaked #000000"
                assert _contrast_ratio(text_col, base_col) >= 4.5, f"{theme_name} combo popup low contrast"

        # 5. Stage files -> NavigationRail badge count + QuickPreviewCache hit on repeat selection
        sample_png = _make_sample_png(tmp_path / "preview.png")
        sample_json = tmp_path / "data.json"
        sample_json.write_text('[{"id": 1, "name": "Test"}]', encoding="utf-8")

        cw.stage_files([sample_png, sample_json])
        qt_app.processEvents()
        assert rail.converter_badge.text() == "2"

        # Wait for initial quick preview runnable to populate QuickPreviewCache
        deadline = time.monotonic() + 5.0
        png_key = QuickPreviewCache.make_key(sample_png)
        cw.select_staged_file(os.path.normcase(os.path.abspath(str(sample_png))))
        while cw._preview_cache.get(png_key) is None and time.monotonic() < deadline:
            qt_app.processEvents()
            time.sleep(0.02)
        assert cw._preview_cache.get(png_key) is not None

        # Switch away and back -> instant cache hit
        cw.select_staged_file(os.path.normcase(os.path.abspath(str(sample_json))))
        qt_app.processEvents()
        cw.select_staged_file(os.path.normcase(os.path.abspath(str(sample_png))))
        qt_app.processEvents()
        assert "Cached" in cw.qp_latency_badge.text()

        # 6. End-to-end async ConversionQueueManager conversion via ConverterWorkspaceWidget
        cw.remove_staged_file(os.path.normcase(os.path.abspath(str(sample_json))))
        cw._on_format_selected("WEBP")
        qt_app.processEvents()
        jobs = cw.start_conversion()
        assert len(jobs) == 1
        assert cw.route_banner.is_animating() is True

        assert cw._queue_manager.wait_for_done(10_000) is True
        qt_app.processEvents()
        assert cw.route_banner.is_animating() is False
        assert jobs[0].status == "completed"
        assert jobs[0].dst_path.is_file()
        assert cw.queue_table.rowCount() == 1
        reveal_btn = cw.queue_table.cellWidget(0, 5)
        assert reveal_btn is not None and reveal_btn.isEnabled() is True
    finally:
        _cleanup_window(win, qt_app)
