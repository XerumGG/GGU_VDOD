"""Comprehensive verification suite for the Universal File Converter pipeline, handlers, security, and Bento UI."""

from __future__ import annotations

import csv
import gzip
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from unittest.mock import patch
import xml.etree.ElementTree as ET
import zipfile

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from PIL import Image
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QPalette

from ggu_vdod.config.paths import get_default_ffmpeg_path
from ggu_vdod.converter import (
    FormatCategory,
    get_universal_converter,
)
from ggu_vdod.converter.graph import TraversionGraph
from ggu_vdod.converter.handlers import discover_handlers
from ggu_vdod.converter.handlers.archive_handler import safe_extract_zip
from ggu_vdod.converter.handlers.ffmpeg_handler import FFmpegHandler
from ggu_vdod.converter.hardware import ComputeDevice
from ggu_vdod.converter.models import (
    ConversionContext,
    ConversionEdge,
    ConversionRoute,
    SecurityError,
)
from ggu_vdod.converter.pipeline import ConversionPipeline
from ggu_vdod.converter.registry import FormatRegistry, get_default_registry, sniff_format
from ggu_vdod.converter.worker import ConversionJob


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _build_discovered_pipeline() -> tuple[TraversionGraph, ConversionPipeline]:
    """Build a TraversionGraph and ConversionPipeline wired with all available handlers."""
    registry = get_default_registry()
    graph = TraversionGraph(registry=registry)
    pipeline = ConversionPipeline(graph=graph, registry=registry)
    for handler in discover_handlers(only_available=True):
        pipeline.register_handler(handler.id, handler)
        graph.add_edges(handler.discover_edges(registry))
    return graph, pipeline


def _resolve_ffmpeg() -> str | None:
    candidate = get_default_ffmpeg_path()
    if candidate and Path(candidate).is_file():
        return candidate
    local = PROJECT_ROOT / "ffmpeg" / ("ffmpeg.exe" if sys.platform == "win32" else "ffmpeg")
    if local.is_file():
        return str(local)
    return None


@pytest.fixture
def qt_app():
    from ggu_vdod.ui.qt.application import create_qt_application
    from ggu_vdod.ui.qt.theme import THEME_PRESETS, apply_theme

    app = create_qt_application([])
    yield app
    apply_theme(app, THEME_PRESETS["Dark"])


# ---------------------------------------------------------------------------
# 1. Graph & Performance
# ---------------------------------------------------------------------------


def test_graph_700_node_2000_edge_benchmark_under_5ms():
    """700-node / 2,000-edge graph must resolve find_route() in < 5ms."""
    import gc

    graph = TraversionGraph(max_hops=4)
    nodes = [f"fmt{i:03d}" for i in range(700)]
    edges: list[ConversionEdge] = []

    # Ring + multi-stride shortcuts = 2,000 directed edges
    for i in range(700):
        edges.append(ConversionEdge(nodes[i], nodes[(i + 1) % 700], "h1", cost=1.0))
        edges.append(ConversionEdge(nodes[i], nodes[(i + 7) % 700], "h2", cost=2.0))
    for i in range(600):
        edges.append(ConversionEdge(nodes[i], nodes[(i + 23) % 700], "h3", cost=1.5))

    assert len(edges) == 2000
    graph.add_edges(edges)

    # Warm-up + uncached cold query timing across distinct pairs (without GC jitter)
    samples_ms: list[float] = []
    gc.collect()
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        for k in range(25):
            src = nodes[k * 13]
            dst = nodes[(k * 13 + 47) % 700]
            t0 = time.perf_counter()
            route = graph.find_route(src, dst)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            samples_ms.append(elapsed_ms)
            assert route is not None
    finally:
        if gc_was_enabled:
            gc.enable()

    avg_ms = sum(samples_ms) / len(samples_ms)
    max_ms = max(samples_ms)
    assert avg_ms < 5.0, f"Average find_route() too slow: {avg_ms:.3f}ms"
    assert max_ms < 5.0, f"Max find_route() too slow: {max_ms:.3f}ms"


def test_graph_prefers_remux_and_finds_multihop_and_prevents_cycles():
    """Verify 1-hop remux preference, 2-3 hop routes (cbr->pdf, svgz->png, json->xlsx), and cycle safety."""
    graph = TraversionGraph(max_hops=4)
    graph.add_edges(
        [
            # 1-hop remux vs 1-hop re-encode
            ConversionEdge("mp4", "mkv", "ffmpeg_remux", cost=0.1, is_remux=True, is_lossless=True),
            ConversionEdge("mp4", "mkv", "ffmpeg_encode", cost=5.0, is_remux=False, is_lossless=False),
            # 2-3 hop: cbr -> rar -> cbz -> pdf (or cbr -> cbz -> pdf)
            ConversionEdge("cbr", "rar", "archive", cost=1.0, is_lossless=True),
            ConversionEdge("rar", "cbz", "archive", cost=2.0, is_lossless=True),
            ConversionEdge("cbz", "pdf", "document", cost=2.5),
            # 2-hop: svgz -> svg -> png
            ConversionEdge("svgz", "svg", "vector", cost=0.5, is_lossless=True),
            ConversionEdge("svg", "png", "vector", cost=1.5),
            # 2-hop: json -> csv -> xlsx
            ConversionEdge("json", "csv", "data_text", cost=1.0, is_lossless=True),
            ConversionEdge("csv", "xlsx", "spreadsheet", cost=1.5, is_lossless=True),
            # Cycle trap: cyc_a <-> cyc_b
            ConversionEdge("cyc_a", "cyc_b", "dummy", cost=1.0),
            ConversionEdge("cyc_b", "cyc_a", "dummy", cost=1.0),
            # Destructive bridge trap: docx -> png -> pdf must be blocked
            ConversionEdge("docx", "png", "document", cost=0.5),
            ConversionEdge("png", "pdf", "image", cost=0.5),
        ]
    )

    remux_route = graph.find_route("mp4", "mkv")
    assert remux_route is not None
    assert remux_route.steps == 1
    assert remux_route.edges[0].is_remux is True
    assert remux_route.edges[0].handler_id == "ffmpeg_remux"

    cbr_pdf = graph.find_route("cbr", "pdf")
    assert cbr_pdf is not None
    assert cbr_pdf.hops == ("cbr", "rar", "cbz", "pdf")
    assert 2 <= cbr_pdf.steps <= 3

    svgz_png = graph.find_route("svgz", "png")
    assert svgz_png is not None
    assert svgz_png.hops == ("svgz", "svg", "png")

    json_xlsx = graph.find_route("json", "xlsx")
    assert json_xlsx is not None
    assert json_xlsx.hops == ("json", "csv", "xlsx")

    # Cycle must not loop infinitely; unreachable node returns None
    assert graph.find_route("cyc_a", "missing_fmt") is None

    # Destructive document->image->document bridge must be rejected
    assert graph.find_route("docx", "pdf") is None


def test_discovered_graph_finds_svgz_to_png_and_json_to_xlsx():
    """Real discovered handlers must support multi-hop svgz->png and json->xlsx (when openpyxl is installed)."""
    from ggu_vdod.converter.handlers.base import has_module

    graph, _ = _build_discovered_pipeline()

    svgz_png = graph.find_route("svgz", "png")
    assert svgz_png is not None
    assert svgz_png.hops[0] == "svgz"
    assert svgz_png.hops[-1] == "png"

    if has_module("openpyxl"):
        json_xlsx = graph.find_route("json", "xlsx")
        assert json_xlsx is not None
        assert json_xlsx.hops[0] == "json"
        assert json_xlsx.hops[-1] == "xlsx"
    else:
        json_csv = graph.find_route("json", "csv")
        assert json_csv is not None
        assert json_csv.hops == ("json", "csv")


# ---------------------------------------------------------------------------
# 2. Magic-Byte & Deduplication
# ---------------------------------------------------------------------------


def test_magic_byte_sniffing_distinguishes_zip_containers_even_when_renamed(tmp_path: Path):
    """DOCX, XLSX, EPUB, and CBZ must be distinguished from generic ZIP even when renamed to .zip/.bin."""
    cases: list[tuple[str, dict[str, bytes]]] = [
        (
            "docx",
            {
                "[Content_Types].xml": b"<Types/>",
                "word/document.xml": b"<w:document/>",
            },
        ),
        (
            "xlsx",
            {
                "[Content_Types].xml": b"<Types/>",
                "xl/workbook.xml": b"<workbook/>",
            },
        ),
        (
            "epub",
            {
                "mimetype": b"application/epub+zip",
                "META-INF/container.xml": b"<container/>",
            },
        ),
        (
            "cbz",
            {
                "page001.png": b"\x89PNG\r\n\x1a\n",
                "ComicInfo.xml": b"<ComicInfo/>",
            },
        ),
        (
            "zip",
            {
                "readme.txt": b"plain archive",
            },
        ),
    ]

    for expected_ext, members in cases:
        renamed_zip = tmp_path / f"disguised_{expected_ext}.zip"
        with zipfile.ZipFile(renamed_zip, "w") as zf:
            for name, payload in members.items():
                zf.writestr(name, payload)
        assert sniff_format(renamed_zip, use_ffprobe=False) == expected_ext

        renamed_bin = tmp_path / f"disguised_{expected_ext}.bin"
        renamed_bin.write_bytes(renamed_zip.read_bytes())
        assert sniff_format(renamed_bin, use_ffprobe=False) == expected_ext


def test_format_registry_never_emits_duplicate_format_cards():
    """FormatRegistry must expose unique canonical extensions across all categories and popular lists."""
    registry = get_default_registry()
    all_fmts = registry.all_formats()
    assert len(all_fmts) >= 500

    all_exts = [fmt.ext for fmt in all_fmts]
    assert len(all_exts) == len(set(all_exts)), "Duplicate extensions found in FormatRegistry.all_formats()"

    popular_exts = [fmt.ext for fmt in registry.popular_formats()]
    assert len(popular_exts) == len(set(popular_exts)), "Duplicate extensions in popular_formats()"

    for category in FormatCategory:
        cat_exts = [fmt.ext for fmt in registry.by_category(category)]
        assert len(cat_exts) == len(set(cat_exts)), f"Duplicate extensions in category {category}"

    # Verify custom registration also deduplicates by canonical extension
    custom = FormatRegistry()
    before = len(custom)
    assert custom.get("jpeg") is not None
    assert custom.get("jpeg").ext == "jpg"
    assert len(custom) == before


# ---------------------------------------------------------------------------
# 3. Zip-Slip Security
# ---------------------------------------------------------------------------


def test_zip_slip_raises_security_error_and_writes_nothing_outside_sandbox(tmp_path: Path):
    """Malicious zip containing ../../evil.txt must raise SecurityError without escaping sandbox."""
    outside_target = tmp_path / "evil.txt"
    nested_root = tmp_path / "work" / "sandbox"
    nested_root.mkdir(parents=True, exist_ok=True)

    malicious_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(malicious_zip, "w") as zf:
        zf.writestr("../../evil.txt", "pwned")

    with pytest.raises(SecurityError):
        safe_extract_zip(malicious_zip, nested_root)

    assert not outside_target.exists()
    assert not (tmp_path / "work" / "evil.txt").exists()

    # Also verify through ConversionPipeline (zip -> tar)
    graph, pipeline = _build_discovered_pipeline()
    out_tar = tmp_path / "out.tar"
    with pytest.raises(SecurityError):
        pipeline.execute(malicious_zip, out_tar, src_ext="zip", dst_ext="tar")

    assert not outside_target.exists()
    assert not out_tar.exists()


# ---------------------------------------------------------------------------
# 4. GPU Fallback
# ---------------------------------------------------------------------------


def test_ffmpeg_gpu_failure_triggers_automatic_cpu_fallback(tmp_path: Path):
    """Non-zero GPU FFmpeg exit must automatically retry on CPU and succeed."""
    src_mp4 = tmp_path / "input.mp4"
    src_mp4.write_bytes(b"fake-mp4")
    dst_mp4 = tmp_path / "output.mp4"

    nvenc_device = ComputeDevice(
        device_id="cuda:0",
        gpu_index=0,
        name="NVIDIA Test GPU",
        vendor="nvidia",
        backend="cuda",
        encoders={"h264": "h264_nvenc", "hevc": "hevc_nvenc"},
        hwaccel_args=("-hwaccel", "cuda"),
        display_label="NVIDIA Test GPU (NVENC)",
        short_tag="NVENC",
        encoder_args=("-preset", "p4"),
    )

    commands_seen: list[list[str]] = []

    def _fake_run_ffmpeg(cmd, *, duration_sec=0.0, cancel_event=None, progress_cb=None):
        commands_seen.append(list(cmd))
        if "h264_nvenc" in cmd:
            raise RuntimeError("FFmpeg exited with code 1: NVENC init failed")
        Path(cmd[-1]).write_bytes(b"cpu-encoded-mp4")

    handler = FFmpegHandler()
    ctx = ConversionContext(
        src_path=src_mp4,
        dst_path=dst_mp4,
        src_ext="mp4",
        dst_ext="mp4",
        sandbox_dir=tmp_path,
        accelerator="cuda:0",
        options={
            "force_reencode": True,
            "device": nvenc_device,
            "ffmpeg_path": "ffmpeg",
        },
    )

    with (
        patch("ggu_vdod.converter.handlers.ffmpeg_handler._resolve_ffmpeg_exe", return_value="ffmpeg"),
        patch(
            "ggu_vdod.converter.handlers.ffmpeg_handler._probe_codecs_and_duration",
            return_value=(1.0, "H264", "AAC"),
        ),
        patch("ggu_vdod.converter.handlers.ffmpeg_handler._run_ffmpeg_command", side_effect=_fake_run_ffmpeg),
    ):
        out = handler.convert(ctx)

    assert out == dst_mp4
    assert dst_mp4.read_bytes() == b"cpu-encoded-mp4"
    assert len(commands_seen) == 2
    assert "h264_nvenc" in commands_seen[0]
    assert "libx264" in commands_seen[1]


# ---------------------------------------------------------------------------
# 5. Real End-to-End Conversions in tmp_path
# ---------------------------------------------------------------------------


def test_real_end_to_end_image_vector_data_archive_database(tmp_path: Path):
    """Run real conversions across Image, Vector, Data, Archive, and Database handlers."""
    _, pipeline = _build_discovered_pipeline()

    # --- Image: PNG <-> WEBP / JPG ---
    src_png = tmp_path / "sample.png"
    Image.new("RGBA", (32, 24), (20, 120, 220, 255)).save(src_png, format="PNG")

    out_webp = pipeline.execute(src_png, tmp_path / "sample.webp")
    assert out_webp.is_file() and out_webp.stat().st_size > 0
    out_png_from_webp = pipeline.execute(out_webp, tmp_path / "from_webp.png")
    assert out_png_from_webp.is_file()
    with Image.open(out_png_from_webp) as im:
        assert im.size == (32, 24)

    out_jpg = pipeline.execute(src_png, tmp_path / "sample.jpg")
    assert out_jpg.is_file() and out_jpg.stat().st_size > 0
    out_png_from_jpg = pipeline.execute(out_jpg, tmp_path / "from_jpg.png")
    assert out_png_from_jpg.is_file()

    # --- Vector: SVG <-> SVGZ / XML ---
    src_svg = tmp_path / "icon.svg"
    src_svg.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24">'
        '<rect x="2" y="2" width="20" height="20" fill="#22aa66"/></svg>',
        encoding="utf-8",
    )
    out_svgz = pipeline.execute(src_svg, tmp_path / "icon.svgz")
    assert out_svgz.is_file()
    assert b"<svg" in gzip.decompress(out_svgz.read_bytes())

    out_svg_back = pipeline.execute(out_svgz, tmp_path / "icon_back.svg")
    assert out_svg_back.is_file()
    assert "<svg" in out_svg_back.read_text(encoding="utf-8")

    out_xml_vd = pipeline.execute(src_svg, tmp_path / "icon_vd.xml", src_ext="svg", dst_ext="xml")
    assert out_xml_vd.is_file()
    root_vd = ET.fromstring(out_xml_vd.read_text(encoding="utf-8"))
    assert root_vd.tag == "vector"

    # --- Data: JSON <-> YAML / CSV / XML ---
    src_json = tmp_path / "records.json"
    records = [{"id": 1, "name": "Alpha"}, {"id": 2, "name": "Beta"}]
    src_json.write_text(json.dumps(records), encoding="utf-8")

    out_yaml = pipeline.execute(src_json, tmp_path / "records.yaml")
    assert out_yaml.is_file() and "Alpha" in out_yaml.read_text(encoding="utf-8")
    out_json_from_yaml = pipeline.execute(out_yaml, tmp_path / "records_from_yaml.json")
    assert json.loads(out_json_from_yaml.read_text(encoding="utf-8"))[0]["name"] == "Alpha"

    out_csv = pipeline.execute(src_json, tmp_path / "records.csv")
    assert out_csv.is_file()
    with out_csv.open("r", encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 2 and rows[1]["name"] == "Beta"
    out_json_from_csv = pipeline.execute(out_csv, tmp_path / "records_from_csv.json")
    assert len(json.loads(out_json_from_csv.read_text(encoding="utf-8"))) == 2

    out_data_xml = pipeline.execute(src_json, tmp_path / "records.xml", src_ext="json", dst_ext="xml")
    assert out_data_xml.is_file()
    ET.fromstring(out_data_xml.read_text(encoding="utf-8"))

    # --- Archive: ZIP <-> TAR / CBZ ---
    src_zip = tmp_path / "bundle.zip"
    with zipfile.ZipFile(src_zip, "w") as zf:
        zf.writestr("hello.txt", "hello world")

    out_tar = pipeline.execute(src_zip, tmp_path / "bundle.tar")
    assert out_tar.is_file() and out_tar.stat().st_size > 0
    out_zip_from_tar = pipeline.execute(out_tar, tmp_path / "bundle_from_tar.zip")
    with zipfile.ZipFile(out_zip_from_tar, "r") as zf:
        assert zf.read("hello.txt") == b"hello world"

    out_cbz = pipeline.execute(src_zip, tmp_path / "comic.cbz")
    assert out_cbz.is_file()
    out_zip_from_cbz = pipeline.execute(out_cbz, tmp_path / "comic_back.zip")
    with zipfile.ZipFile(out_zip_from_cbz, "r") as zf:
        assert zf.read("hello.txt") == b"hello world"

    # --- Database: SQLite <-> JSON / CSV ---
    src_db = tmp_path / "items.sqlite"
    conn = sqlite3.connect(str(src_db))
    try:
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, label TEXT)")
        conn.execute("INSERT INTO items (id, label) VALUES (1, 'One'), (2, 'Two')")
        conn.commit()
    finally:
        conn.close()

    out_db_json = pipeline.execute(src_db, tmp_path / "items_db.json", src_ext="sqlite", dst_ext="json")
    db_json_payload = json.loads(out_db_json.read_text(encoding="utf-8"))
    assert "items" in db_json_payload
    assert len(db_json_payload["items"]) == 2

    out_db_csv = pipeline.execute(src_db, tmp_path / "items_db.csv", src_ext="sqlite", dst_ext="csv")
    assert out_db_csv.is_file() and "One" in out_db_csv.read_text(encoding="utf-8")

    out_sqlite_from_json = pipeline.execute(
        out_db_json, tmp_path / "rebuilt_from_json.sqlite", src_ext="json", dst_ext="sqlite"
    )
    conn2 = sqlite3.connect(str(out_sqlite_from_json))
    try:
        count = conn2.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        assert count == 2
    finally:
        conn2.close()

    out_sqlite_from_csv = pipeline.execute(
        out_db_csv, tmp_path / "rebuilt_from_csv.sqlite", src_ext="csv", dst_ext="sqlite"
    )
    conn3 = sqlite3.connect(str(out_sqlite_from_csv))
    try:
        tables = [r[0] for r in conn3.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        assert len(tables) >= 1
        assert conn3.execute(f'SELECT COUNT(*) FROM "{tables[0]}"').fetchone()[0] == 2
    finally:
        conn3.close()


def test_real_ffmpeg_synthetic_testsrc_remux_and_audio_extract(tmp_path: Path):
    """Generate a 1s synthetic MP4 (testsrc + sine) and verify MP4->MKV remux and MP4->MP3."""
    ffmpeg_exe = _resolve_ffmpeg()
    if not ffmpeg_exe:
        pytest.skip("FFmpeg binary not available")

    src_mp4 = tmp_path / "synth.mp4"
    gen_cmd = [
        ffmpeg_exe,
        "-y",
        "-f",
        "lavfi",
        "-i",
        "testsrc=duration=1:size=160x120:rate=15",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=1",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-shortest",
        str(src_mp4),
    ]
    proc = subprocess.run(gen_cmd, capture_output=True, text=True, timeout=30)
    if proc.returncode != 0 or not src_mp4.is_file():
        pytest.skip(f"Could not generate synthetic MP4: {proc.stderr[-300:]}")

    _, pipeline = _build_discovered_pipeline()

    out_mkv = pipeline.execute(
        src_mp4,
        tmp_path / "synth_remux.mkv",
        options={"ffmpeg_path": ffmpeg_exe},
    )
    assert out_mkv.is_file() and out_mkv.stat().st_size > 0

    out_mp3 = pipeline.execute(
        src_mp4,
        tmp_path / "synth_audio.mp3",
        options={"ffmpeg_path": ffmpeg_exe},
    )
    assert out_mp3.is_file() and out_mp3.stat().st_size > 0


# ---------------------------------------------------------------------------
# 6. UI Smoke Tests
# ---------------------------------------------------------------------------


def test_converter_ui_mounts_dark_and_white_reveals_on_stage_and_elides_queue_filenames(
    qt_app, tmp_path: Path
):
    """Converter mounts cleanly in Dark & White themes, Convert To reveals on stage, and queue names elide."""
    from ggu_vdod.ui.qt.converter_widget import ConverterWorkspaceWidget
    from ggu_vdod.ui.qt.theme import THEME_PRESETS, apply_theme

    sample_png = tmp_path / "sample.png"
    Image.new("RGBA", (32, 32), (80, 140, 220, 255)).save(sample_png, format="PNG")

    for theme_name in ("Dark", "White"):
        apply_theme(qt_app, THEME_PRESETS[theme_name])
        widget = ConverterWorkspaceWidget()
        try:
            widget.resize(1280, 800)
            widget.show()
            qt_app.processEvents()

            win_bg = widget.palette().color(QPalette.ColorRole.Window)
            if theme_name == "Dark":
                assert win_bg.lightness() < 128
            else:
                assert win_bg.lightness() > 200

            # Convert To starts hidden
            assert widget.is_convert_panel_revealed() is False

            # Staging a file reveals Convert To
            widget.stage_files([sample_png])
            qt_app.processEvents()
            assert widget.is_convert_panel_revealed() is True

            # Long queue filename is middle-elided with full name preserved in ToolTipRole/UserRole
            long_name = "very_long_project_recording_archive_2026_12_09_final_master_cut_v12.mp4"
            long_src = tmp_path / long_name
            long_src.write_bytes(b"x")
            job = ConversionJob(
                job_id="smoke-1",
                src_path=long_src,
                dst_path=tmp_path / "out.mkv",
                src_ext="MP4",
                dst_ext="MKV",
            )
            widget._append_job_row(job)
            qt_app.processEvents()

            file_item = widget.queue_table.item(0, 1)
            assert file_item is not None
            assert "…" in file_item.text()
            assert len(file_item.text()) < len(long_name)
            assert file_item.toolTip() == long_name
            assert file_item.data(Qt.ItemDataRole.UserRole) == long_name
        finally:
            widget.close()
            widget.deleteLater()
            qt_app.sendPostedEvents(None, int(QEvent.Type.DeferredDelete))
            qt_app.processEvents()


# ---------------------------------------------------------------------------
# 7. Wholesome p2r3/convert Universal Converter & Multi-Hop Suite
# ---------------------------------------------------------------------------


def test_universal_converter_registry_search_routes_and_dead_ends():
    """Verify UniversalConverter APIs, all 14 categories, compound extensions, search ranking, and dead-end bypass."""
    conv = get_universal_converter()
    assert len(conv.registry.all_formats()) >= 550
    assert len(conv.all_reachable_formats()) >= 400
    assert set(conv.registry.categories()) == set(FormatCategory)
    assert conv.registry.resolve_path_ext("bundle.tar.gz") == "tgz"
    assert conv.registry.resolve_path_ext("bundle.tar.bz2") == "tbz2"
    assert conv.registry.resolve_path_ext("bundle.tar.xz") == "txz"

    # search_targets ranks direct non-wrapper targets before wrappers and surfaces multi-hop routes
    py_pdf_opts = conv.search_targets("py", query="pdf")
    assert len(py_pdf_opts) == 1
    opt = py_pdf_opts[0]
    assert opt.ext == "pdf"
    assert opt.steps == 2
    assert opt.is_direct is False
    assert opt.route.hops == ("py", "html", "pdf")
    assert opt.label == "2 steps: PY → HTML → PDF"

    png_img_opts = conv.search_targets("png", category=FormatCategory.IMAGE)
    assert png_img_opts
    assert all(o.category == FormatCategory.IMAGE.value for o in png_img_opts)
    first_wrapper_idx = next((i for i, o in enumerate(png_img_opts) if o.is_wrapper), len(png_img_opts))
    assert first_wrapper_idx > 0
    assert all(not o.is_wrapper for o in png_img_opts[:first_wrapper_idx])

    info = conv.route_info("svgz", "ico")
    assert info is not None
    assert info["steps"] == 2
    assert info["hops"] == ("svgz", "svg", "ico")
    assert "SVGZ → SVG → ICO" in info["label"]

    # Dead-end hop blocking temporarily bypasses failed edges and restores cleanly
    g = TraversionGraph(registry=conv.registry, max_hops=4)
    g.add_edges(
        [
            ConversionEdge("md", "pdf", "doc_primary", cost=1.0),
            ConversionEdge("md", "html", "doc_alt", cost=1.2),
            ConversionEdge("html", "pdf", "doc_alt", cost=1.2),
        ]
    )
    assert g.find_path("md", "pdf").hops == ("md", "pdf")
    g.add_dead_end("md", "pdf", "doc_primary")
    bypass = g.find_path("md", "pdf")
    assert bypass is not None and bypass.hops == ("md", "html", "pdf")
    g.clear_dead_ends()
    assert g.find_path("md", "pdf").hops == ("md", "pdf")


def test_wholesome_raster_svg_qt_and_raster_to_svg_conversions(qt_app, tmp_path: Path):
    """Verify extended raster formats (BMP/TGA/TIFF/QOI/AVIF/APNG/ICO/PDF) and SVG rendering via Qt."""
    conv = get_universal_converter()

    # 1. Raster matrix via UniversalConverter
    src_png = tmp_path / "sprite.png"
    Image.new("RGBA", (36, 36), (30, 180, 240, 255)).save(src_png, format="PNG")

    for target_ext in ("bmp", "tga", "tiff", "qoi", "avif", "ico", "pdf", "apng"):
        out_path = conv.execute(src_png, tmp_path / f"sprite.{target_ext}")
        assert out_path.is_file() and out_path.stat().st_size > 0
        if target_ext == "pdf":
            assert out_path.read_bytes().startswith(b"%PDF-")
        else:
            with Image.open(out_path) as im:
                assert im.size[0] > 0 and im.size[1] > 0

    # ASCII & ANSI art + raster -> SVG out-of-the-box
    ascii_txt = conv.execute(src_png, tmp_path / "sprite_ascii.txt")
    assert ascii_txt.is_file() and len(ascii_txt.read_text(encoding="utf-8").strip()) > 0
    ans_out = conv.execute(src_png, tmp_path / "sprite.ans")
    assert ans_out.is_file() and "\x1b[" in ans_out.read_text(encoding="utf-8", errors="replace")
    traced_svg = conv.execute(src_png, tmp_path / "sprite_traced.svg")
    assert traced_svg.is_file() and "<svg" in traced_svg.read_text(encoding="utf-8").lower()

    # 2. Vector SVG via PySide6 QtSvg -> PNG, WEBP, ICO, PDF, VectorDrawable XML
    src_svg = tmp_path / "badge.svg"
    src_svg.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="48" height="48" viewBox="0 0 48 48">'
        '<circle cx="24" cy="24" r="20" fill="#ff5522"/></svg>',
        encoding="utf-8",
    )
    svg_png = conv.execute(src_svg, tmp_path / "badge.png")
    svg_webp = conv.execute(src_svg, tmp_path / "badge.webp")
    svg_ico = conv.execute(src_svg, tmp_path / "badge.ico")
    svg_pdf = conv.execute(src_svg, tmp_path / "badge.pdf")
    for p in (svg_png, svg_webp, svg_ico, svg_pdf):
        assert p.is_file() and p.stat().st_size > 0
    assert svg_pdf.read_bytes().startswith(b"%PDF-")
    with Image.open(svg_png) as im:
        assert im.format == "PNG"
    with Image.open(svg_ico) as im:
        assert im.format == "ICO"


def test_wholesome_data_markup_subtitles_encodings_archives_and_3d(qt_app, tmp_path: Path):
    """Verify JSON/YAML/TOML/XML/CSV/SQLite, MD/HTML/TXT/RTF/PDF, SRT/VTT/ASS, Base64/Hex, Archives, and 3D."""
    import bz2
    import lzma
    import tarfile

    conv = get_universal_converter()

    # 1. Data: JSON <-> YAML <-> TOML <-> XML <-> CSV <-> INI + SQLite
    data_src = tmp_path / "config.json"
    data_src.write_text(json.dumps({"app": {"name": "Ameba", "port": 8080}}), encoding="utf-8")
    yaml_out = conv.execute(data_src, tmp_path / "config.yaml")
    toml_out = conv.execute(yaml_out, tmp_path / "config.toml")
    xml_out = conv.execute(toml_out, tmp_path / "config.xml")
    json_back = conv.execute(xml_out, tmp_path / "config_back.json")
    assert "Ameba" in yaml_out.read_text(encoding="utf-8")
    assert "Ameba" in toml_out.read_text(encoding="utf-8")
    ET.parse(xml_out)
    assert "Ameba" in json_back.read_text(encoding="utf-8")

    csv_src = tmp_path / "table.csv"
    csv_src.write_text("id,title\n1,Alpha\n2,Beta\n", encoding="utf-8")
    xlsx_out = conv.execute(csv_src, tmp_path / "table.xlsx")
    ods_out = conv.execute(xlsx_out, tmp_path / "table.ods")
    assert zipfile.is_zipfile(xlsx_out)
    assert zipfile.is_zipfile(ods_out)

    db_src = tmp_path / "catalog.sqlite"
    c = sqlite3.connect(str(db_src))
    try:
        c.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, label TEXT)")
        c.execute("INSERT INTO items VALUES (1, 'Widget'), (2, 'Gadget')")
        c.commit()
    finally:
        c.close()
    sql_dump = conv.execute(db_src, tmp_path / "catalog.sql")
    assert "CREATE TABLE" in sql_dump.read_text(encoding="utf-8")

    # 2. Markup & Documents: MD -> HTML -> RTF -> TXT -> DOCX -> ODT -> EPUB -> PDF -> TXT
    md_src = tmp_path / "readme.md"
    md_src.write_text("# Studio Notes\n\nHello **World**!\n", encoding="utf-8")
    html_out = conv.execute(md_src, tmp_path / "readme.html")
    rtf_out = conv.execute(md_src, tmp_path / "readme.rtf")
    docx_out = conv.execute(md_src, tmp_path / "readme.docx")
    odt_out = conv.execute(md_src, tmp_path / "readme.odt")
    epub_out = conv.execute(md_src, tmp_path / "readme.epub")
    pdf_out = conv.execute(html_out, tmp_path / "readme.pdf")
    txt_out = conv.execute(rtf_out, tmp_path / "readme_from_rtf.txt")

    assert "<h1" in html_out.read_text(encoding="utf-8").lower()
    assert rtf_out.read_text(encoding="utf-8").startswith(r"{\rtf1")
    assert zipfile.is_zipfile(docx_out)
    assert zipfile.is_zipfile(odt_out)
    assert zipfile.is_zipfile(epub_out)
    assert pdf_out.read_bytes().startswith(b"%PDF-")
    assert "World" in txt_out.read_text(encoding="utf-8")

    pdf_to_txt = conv.execute(pdf_out, tmp_path / "pdf_extracted.txt")
    assert pdf_to_txt.is_file() and pdf_to_txt.stat().st_size > 0

    # 3. Subtitles: SRT <-> VTT <-> ASS <-> LRC
    srt_src = tmp_path / "subs.srt"
    srt_src.write_text(
        "1\n00:00:01,000 --> 00:00:03,500\nFirst line\n\n"
        "2\n00:00:04,000 --> 00:00:06,000\nSecond line\n",
        encoding="utf-8",
    )
    vtt_out = conv.execute(srt_src, tmp_path / "subs.vtt")
    ass_out = conv.execute(vtt_out, tmp_path / "subs.ass")
    lrc_out = conv.execute(ass_out, tmp_path / "subs.lrc")
    srt_back = conv.execute(ass_out, tmp_path / "subs_back.srt")
    assert vtt_out.read_text(encoding="utf-8").startswith("WEBVTT")
    assert "[Events]" in ass_out.read_text(encoding="utf-8")
    assert "[00:01." in lrc_out.read_text(encoding="utf-8")
    assert "First line" in srt_back.read_text(encoding="utf-8")

    # 4. Encodings: TXT <-> Base64 <-> Hex (round-trip)
    plain_src = tmp_path / "secret.txt"
    plain_src.write_text("AMEBA-42", encoding="utf-8")
    b64_out = conv.execute(plain_src, tmp_path / "secret.b64")
    hex_out = conv.execute(plain_src, tmp_path / "secret.hex")
    txt_from_b64 = conv.execute(b64_out, tmp_path / "decoded_b64.txt")
    txt_from_hex = conv.execute(hex_out, tmp_path / "decoded_hex.txt")
    assert b64_out.read_text(encoding="utf-8").strip() == "QU1FQkEtNDI="
    assert hex_out.read_text(encoding="utf-8").strip().lower() == "414d4542412d3432"
    assert txt_from_b64.read_text(encoding="utf-8") == "AMEBA-42"
    assert txt_from_hex.read_text(encoding="utf-8") == "AMEBA-42"

    # 5. Archives: ZIP <-> TAR <-> TGZ <-> TBZ2 <-> TXZ + universal file -> GZ/BZ2/XZ
    arch_zip = tmp_path / "pack.zip"
    with zipfile.ZipFile(arch_zip, "w") as zf:
        zf.writestr("note.txt", "packed-payload")
    arch_tar = conv.execute(arch_zip, tmp_path / "pack.tar")
    arch_tgz = conv.execute(arch_tar, tmp_path / "pack.tar.gz")
    arch_tbz2 = conv.execute(arch_tgz, tmp_path / "pack.tar.bz2")
    arch_txz = conv.execute(arch_tbz2, tmp_path / "pack.tar.xz")
    assert tarfile.is_tarfile(arch_tar)
    for tpath in (arch_tgz, arch_tbz2, arch_txz):
        with tarfile.open(tpath, "r:*") as tf:
            assert tf.extractfile("note.txt").read() == b"packed-payload"

    gz_wrapped = conv.execute(plain_src, tmp_path / "secret.txt.gz", src_ext="txt", dst_ext="gz")
    bz2_wrapped = conv.execute(plain_src, tmp_path / "secret.txt.bz2", src_ext="txt", dst_ext="bz2")
    xz_wrapped = conv.execute(plain_src, tmp_path / "secret.txt.xz", src_ext="txt", dst_ext="xz")
    assert gzip.decompress(gz_wrapped.read_bytes()) == b"AMEBA-42"
    assert bz2.decompress(bz2_wrapped.read_bytes()) == b"AMEBA-42"
    assert lzma.decompress(xz_wrapped.read_bytes()) == b"AMEBA-42"

    # 6. 3D Models: OBJ -> STL -> PLY -> OFF -> GLTF -> GLB -> OBJ
    obj_src = tmp_path / "tri.obj"
    obj_src.write_text(
        "v 0 0 0\nv 1 0 0\nv 0 1 0\nv 0 0 1\n"
        "f 1 2 3\nf 1 2 4\nf 2 3 4\nf 1 3 4\n",
        encoding="utf-8",
    )
    stl_out = conv.execute(obj_src, tmp_path / "tri.stl")
    ply_out = conv.execute(stl_out, tmp_path / "tri.ply")
    off_out = conv.execute(ply_out, tmp_path / "tri.off")
    gltf_out = conv.execute(off_out, tmp_path / "tri.gltf")
    glb_out = conv.execute(gltf_out, tmp_path / "tri.glb")
    obj_back = conv.execute(glb_out, tmp_path / "tri_back.obj")

    assert stl_out.stat().st_size >= 84 + 4 * 50
    assert ply_out.read_text(encoding="utf-8").startswith("ply")
    assert off_out.read_text(encoding="utf-8").startswith("OFF")
    assert "asset" in json.loads(gltf_out.read_text(encoding="utf-8"))
    assert glb_out.read_bytes()[:4] == b"glTF"
    obj_back_text = obj_back.read_text(encoding="utf-8")
    assert "\nv " in f"\n{obj_back_text}" and "\nf " in f"\n{obj_back_text}"


def test_real_multihop_graph_executions(qt_app, tmp_path: Path):
    """Execute genuine multi-hop routes (>= 2 hops) end-to-end through UniversalConverter & ConversionPipeline."""
    conv = get_universal_converter()

    # 1. Code -> HTML -> PDF (2-hop auto-discovered route)
    py_src = tmp_path / "hello.py"
    py_src.write_text("def greet(name: str) -> str:\n    return f'Hello, {name}!'\n", encoding="utf-8")
    py_route = conv.find_route("py", "pdf")
    assert py_route is not None and py_route.steps == 2 and py_route.hops == ("py", "html", "pdf")
    py_pdf = conv.execute(py_src, tmp_path / "hello.pdf")
    assert py_pdf.is_file() and py_pdf.read_bytes().startswith(b"%PDF-")

    # 2. SVGZ -> SVG -> ICO (2-hop auto-discovered route via QtSvg)
    svg_payload = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32" viewBox="0 0 32 32">'
        '<rect width="32" height="32" fill="#0099ff"/></svg>'
    ).encode("utf-8")
    svgz_src = tmp_path / "mark.svgz"
    svgz_src.write_bytes(gzip.compress(svg_payload))
    svgz_route = conv.find_route("svgz", "ico")
    assert svgz_route is not None and svgz_route.steps == 2 and svgz_route.hops == ("svgz", "svg", "ico")
    svgz_ico = conv.execute(svgz_src, tmp_path / "mark.ico")
    assert svgz_ico.is_file()
    with Image.open(svgz_ico) as im:
        assert im.format == "ICO"

    # 3. SQLite -> JSON -> YAML and SQLite -> XLSX -> ODS (2-hop auto-discovered routes)
    db_src = tmp_path / "ledger.sqlite"
    c = sqlite3.connect(str(db_src))
    try:
        c.execute("CREATE TABLE entries (id INTEGER, label TEXT)")
        c.execute("INSERT INTO entries VALUES (1, 'Deposit'), (2, 'Withdraw')")
        c.commit()
    finally:
        c.close()

    sqlite_yaml_route = conv.find_route("sqlite", "yaml")
    assert sqlite_yaml_route is not None and sqlite_yaml_route.steps == 2
    assert sqlite_yaml_route.hops == ("sqlite", "json", "yaml")
    sqlite_yaml = conv.execute(db_src, tmp_path / "ledger.yaml")
    assert "Deposit" in sqlite_yaml.read_text(encoding="utf-8")

    sqlite_ods_route = conv.find_route("sqlite", "ods")
    assert sqlite_ods_route is not None and sqlite_ods_route.steps == 2
    assert sqlite_ods_route.hops == ("sqlite", "xlsx", "ods")
    sqlite_ods = conv.execute(db_src, tmp_path / "ledger.ods")
    assert zipfile.is_zipfile(sqlite_ods)

    # 4. Explicit multi-hop ConversionRoutes: MD -> HTML -> PDF, CSV -> JSON -> YAML, BMP -> PNG -> PDF
    def _explicit_route(*hops_pairs: tuple[str, str]) -> ConversionRoute:
        edges = []
        for s, d in hops_pairs:
            r = conv.find_route(s, d)
            assert r is not None and r.steps == 1, f"Missing direct hop {s}->{d}"
            edges.append(r.edges[0])
        return ConversionRoute(
            src=hops_pairs[0][0],
            dst=hops_pairs[-1][1],
            edges=tuple(edges),
            total_cost=sum(e.cost for e in edges),
        )

    md_src = tmp_path / "chained.md"
    md_src.write_text("# Chained Route\n\nMulti-hop test.\n", encoding="utf-8")
    md_pdf_out = conv.execute(
        md_src,
        tmp_path / "chained_md.pdf",
        route=_explicit_route(("md", "html"), ("html", "pdf")),
    )
    assert md_pdf_out.read_bytes().startswith(b"%PDF-")

    csv_src = tmp_path / "chained.csv"
    csv_src.write_text("k,v\na,1\nb,2\n", encoding="utf-8")
    csv_yaml_out = conv.execute(
        csv_src,
        tmp_path / "chained_csv.yaml",
        route=_explicit_route(("csv", "json"), ("json", "yaml")),
    )
    assert "a" in csv_yaml_out.read_text(encoding="utf-8")

    bmp_src = tmp_path / "chained.bmp"
    Image.new("RGB", (24, 24), (10, 200, 120)).save(bmp_src, format="BMP")
    bmp_pdf_out = conv.execute(
        bmp_src,
        tmp_path / "chained_bmp.pdf",
        route=_explicit_route(("bmp", "png"), ("png", "pdf")),
    )
    assert bmp_pdf_out.read_bytes().startswith(b"%PDF-")


def test_real_ffmpeg_extended_audio_and_video_conversions(tmp_path: Path):
    """When FFmpeg is available, verify expanded audio/video containers (OGG/OPUS/M4A/WEBM/GIF)."""
    ffmpeg_exe = _resolve_ffmpeg()
    if not ffmpeg_exe:
        pytest.skip("FFmpeg binary not available")

    conv = get_universal_converter()
    wav_src = tmp_path / "tone.wav"
    import wave

    with wave.open(str(wav_src), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x10\x00\xf0\xff" * 2000)

    for audio_ext in ("mp3", "flac", "ogg", "opus", "m4a"):
        out = conv.execute(wav_src, tmp_path / f"tone.{audio_ext}", options={"ffmpeg_path": ffmpeg_exe})
        assert out.is_file() and out.stat().st_size > 0

    mp4_src = tmp_path / "mini.mp4"
    proc = subprocess.run(
        [
            ffmpeg_exe,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=0.5:size=96x64:rate=10",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=0.5",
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
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0 and mp4_src.is_file()

    for vid_ext in ("mkv", "mov", "gif", "wav"):
        out = conv.execute(mp4_src, tmp_path / f"mini.{vid_ext}", options={"ffmpeg_path": ffmpeg_exe})
        assert out.is_file() and out.stat().st_size > 0


def test_converter_ui_searchable_multihop_picker_route_preview_and_free_quota(qt_app, tmp_path: Path):
    """Verify searchable target picker, multi-hop badges & route preview, mixed-batch readiness, and Free 1/15 quota."""
    import httpx

    from ggu_vdod.auth.models import AuthSession, AuthState, QuotaBucket, UserProfile
    from ggu_vdod.auth.service import reset_auth_service_for_tests
    from ggu_vdod.auth.supabase_client import SupabaseClient
    from ggu_vdod.auth.token_store import TokenStore
    from ggu_vdod.config.ameba import AmebaSupabaseConfig
    from ggu_vdod.ui.qt.converter_widget import ConverterWorkspaceWidget

    future_reset = "2099-01-01T00:00:00Z"

    def _quota_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rest/v1/rpc/consume_quota":
            return httpx.Response(
                200,
                json={"bucket": "conversions", "used": 2, "limit": 15, "remaining": 13, "resets_at": future_reset},
            )
        return httpx.Response(200, json=[])

    cfg = AmebaSupabaseConfig(url="https://example.supabase.co", anon_key="anon")
    client = SupabaseClient(
        cfg.url,
        cfg.anon_key,
        client=httpx.Client(transport=httpx.MockTransport(_quota_handler)),
        retry_backoff=0.0,
    )
    store = TokenStore(vault_path=tmp_path / "conv_quota.dpapi")
    now_ts = int(time.time())
    store.save(
        AuthSession("tok-conv", "ref-conv", now_ts + 3600, "u-conv", "conv@example.com", "email", now_ts),
        UserProfile("u-conv", "conv@example.com", "XerumGG", plan_tier="free"),
        {"conversions": QuotaBucket("conversions", used=1, limit=15, remaining=14, resets_at=future_reset)},
    )
    svc = reset_auth_service_for_tests(unlocked=False, config=cfg, client=client, token_store=store)
    assert svc.try_restore_session(now=now_ts, refresh_in_background=False) == AuthState.SIGNED_IN

    py_file = tmp_path / "script.py"
    py_file.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    unknown_text = tmp_path / "notes.custom_ext"
    unknown_text.write_text("Plain UTF-8 content without standard extension\n", encoding="utf-8")

    obj_file = tmp_path / "mesh.obj"
    obj_file.write_text("v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n", encoding="utf-8")

    widget = ConverterWorkspaceWidget()
    try:
        widget.resize(1360, 860)
        widget.show()
        qt_app.processEvents()

        # All + 14 FormatCategory pills exist
        for expected_cat in ("All", "Image", "Vector", "Video", "Audio", "Document", "Spreadsheet", "Presentation", "Archive", "Data", "Font", "3D", "Database", "Text", "Code"):
            assert expected_cat in widget._cat_buttons

        # 1. Stage .py -> exposes 2-hop .PDF ·2 tile, searchable picker, and route preview
        widget.stage_files([py_file])
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            qt_app.processEvents()
            if widget._reveal_anim.state() == widget._reveal_anim.State.Stopped and widget.reveal_progress() >= 0.999:
                break
            time.sleep(0.015)
        qt_app.processEvents()
        assert widget.is_convert_panel_revealed() is True
        assert "formats" in widget.reachable_count_lbl.text()

        widget.format_search.setText("pdf")
        qt_app.processEvents()
        assert "/" in widget.reachable_count_lbl.text()
        assert "PDF" in widget._format_tiles
        pdf_tile = widget._format_tiles["PDF"][4]
        assert pdf_tile.isVisible() is True
        assert pdf_tile.text() == ".PDF ·2"
        assert pdf_tile.property("routeKind") == "multihop"

        widget._on_format_selected("PDF")
        qt_app.processEvents()
        assert "2 steps: PY → HTML → PDF" in widget._route_preview_full
        assert "2 steps: PY → HTML → PDF" in widget.route_preview_lbl.toolTip()

        # Free user at 1/15 conversions is ALLOWED and completes 2-hop PY -> HTML -> PDF conversion
        with patch.object(widget, "_prompt_gate_decision") as gate_spy:
            jobs = widget.start_conversion()
        gate_spy.assert_not_called()
        assert len(jobs) == 1
        assert widget._queue_manager.wait_for_done(10_000) is True
        qt_app.processEvents()
        assert jobs[0].status == "completed"
        assert jobs[0].dst_path.is_file() and jobs[0].dst_path.read_bytes().startswith(b"%PDF-")
        assert widget.queue_table.item(0, 2).text() == "PY → HTML → PDF"
        assert svc.quotas["conversions"].used == 2
        assert svc.quotas["conversions"].remaining == 13

        # 2. Unknown extension UTF-8 fallback + mixed-file batch partial readiness
        widget.clear_staged_files()
        widget.format_search.clear()
        qt_app.processEvents()
        widget.stage_files([unknown_text, obj_file])
        qt_app.processEvents()
        unknown_key = os.path.normcase(os.path.abspath(str(unknown_text)))
        assert widget._staged_probes[unknown_key].ext == "TXT"

        widget._on_format_selected("STL")
        qt_app.processEvents()
        assert "1/2" in widget._route_preview_full or "1 of 2" in widget.convert_btn.text()
    finally:
        reset_auth_service_for_tests(unlocked=False)
        widget.shutdown()
        widget.close()
        widget.deleteLater()
        qt_app.sendPostedEvents(None, int(QEvent.Type.DeferredDelete))
        qt_app.processEvents()
