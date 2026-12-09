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
from ggu_vdod.converter.graph import TraversionGraph
from ggu_vdod.converter.handlers import discover_handlers
from ggu_vdod.converter.handlers.archive_handler import safe_extract_zip
from ggu_vdod.converter.handlers.ffmpeg_handler import FFmpegHandler
from ggu_vdod.converter.hardware import ComputeDevice
from ggu_vdod.converter.models import (
    ConversionContext,
    ConversionEdge,
    FormatCategory,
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

    # Warm-up + uncached cold query timing across distinct pairs
    samples_ms: list[float] = []
    for k in range(25):
        src = nodes[k * 13]
        dst = nodes[(k * 13 + 47) % 700]
        t0 = time.perf_counter()
        route = graph.find_route(src, dst)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        samples_ms.append(elapsed_ms)
        assert route is not None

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
