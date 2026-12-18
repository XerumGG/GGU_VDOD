"""Stage 1: Exhaustive fixture bootstrapper and corpus harvester for all 583 registered formats."""

from __future__ import annotations

import base64
import bz2
import gzip
import io
import json
import lzma
import os
import plistlib
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ..core import ensure_src_on_path
from . import CATEGORY_SUITE_MAP

ensure_src_on_path()

from ggu_vdod.config.paths import get_default_ffmpeg_path
from ggu_vdod.converter.handlers.base import has_module, which_binary
from ggu_vdod.converter.handlers.model3d_handler import (
    _write_glb,
    _write_gltf,
    _write_obj,
    _write_off,
    _write_ply_ascii,
    _write_stl_binary,
)
from ggu_vdod.converter.models import FormatCategory
from ggu_vdod.converter.registry import FormatRegistry, get_default_registry

_CREATE_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


def _run_tool(cmd: list[str], *, timeout: float = 20.0) -> bool:
    try:
        res = subprocess.run(
            cmd,
            check=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=_CREATE_NO_WINDOW,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _resolve_ffmpeg() -> str | None:
    exe = get_default_ffmpeg_path()
    if exe and Path(exe).is_file():
        return str(exe)
    return shutil.which("ffmpeg")


def _scan_directory_for_fixtures(
    root: Path | None,
    registry: FormatRegistry,
    *,
    source_tag: str,
) -> dict[str, dict[str, Any]]:
    """Recursively scan *root* for files matching registered extensions."""
    found: dict[str, dict[str, Any]] = {}
    if root is None or not root.is_dir():
        return found

    reg_exts = set(registry.all_extensions())
    candidates: list[tuple[int, str, Path]] = []

    for entry in sorted(root.rglob("*")):
        if not entry.is_file():
            continue
        if entry.name.startswith(".") or entry.name.endswith((".part", ".tmp", ".ytdl")):
            continue
        ext = registry.resolve_path_ext(entry)
        if not ext and entry.name.lower() in reg_exts:
            ext = entry.name.lower()
        if ext not in reg_exts:
            continue
        # Rank canonical extension match & "sample" filename higher than random files
        raw_suffix = entry.suffix.lower().lstrip(".")
        exact_ext_score = 0 if raw_suffix == ext else 1
        sample_score = 0 if "sample" in entry.stem.lower() else 1
        candidates.append((exact_ext_score * 2 + sample_score, ext, entry.resolve()))

    candidates.sort(key=lambda item: (item[0], str(item[2])))
    for _, ext, path in candidates:
        if ext not in found:
            found[ext] = {
                "ext": ext,
                "fixture_source": source_tag,
                "path": str(path),
            }
    return found


def _make_sample_png_bytes() -> bytes:
    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (64, 64), (36, 99, 235, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle((8, 8, 56, 56), fill=(250, 204, 21, 255), outline=(255, 255, 255, 255), width=2)
    draw.ellipse((18, 18, 46, 46), fill=(220, 38, 38, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_sample_svg_text() -> str:
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<svg xmlns="http://www.w3.org/2000/svg" width="128" height="128" viewBox="0 0 128 128">\n'
        '  <rect x="8" y="8" width="112" height="112" rx="16" fill="#2563eb"/>\n'
        '  <circle cx="64" cy="64" r="34" fill="#facc15" stroke="#ffffff" stroke-width="4"/>\n'
        "</svg>\n"
    )


def _make_minimal_pptx(dst: Path) -> None:
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/ppt/presentation.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>'
        '<Override PartName="/ppt/slides/slide1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>'
        "</Types>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="ppt/presentation.xml"/>'
        "</Relationships>"
    )
    pres_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide1.xml"/>'
        "</Relationships>"
    )
    pres_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<p:sldIdLst><p:sldId id="256" r:id="rId1"/></p:sldIdLst>'
        '<p:sldSz cx="9144000" cy="6858000"/>'
        "</p:presentation>"
    )
    slide_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
        "<p:cSld><p:spTree>"
        "<p:sp><p:txBody><a:bodyPr/><a:p><a:r><a:t>GGU QA Sample Slide</a:t></a:r></a:p>"
        "<a:p><a:r><a:t>Converter QA Matrix Slide Body</a:t></a:r></a:p></p:txBody></p:sp>"
        "</p:spTree></p:cSld></p:sld>"
    )
    dst.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("ppt/presentation.xml", pres_xml)
        zf.writestr("ppt/_rels/presentation.xml.rels", pres_rels)
        zf.writestr("ppt/slides/slide1.xml", slide_xml)


def _make_minimal_odp(dst: Path) -> None:
    content_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" office:version="1.2">'
        '<office:body><office:presentation>'
        '<draw:page draw:name="Slide 1"><draw:frame><draw:text-box>'
        "<text:p>GGU QA ODP Title</text:p><text:p>ODP slide body text</text:p>"
        "</draw:text-box></draw:frame></draw:page>"
        "</office:presentation></office:body></office:document-content>"
    )
    manifest_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<manifest:manifest xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0" manifest:version="1.2">'
        '<manifest:file-entry manifest:full-path="/" manifest:media-type="application/vnd.oasis.opendocument.presentation"/>'
        '<manifest:file-entry manifest:full-path="content.xml" manifest:media-type="text/xml"/>'
        "</manifest:manifest>"
    )
    dst.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dst, "w") as zf:
        zf.writestr("mimetype", "application/vnd.oasis.opendocument.presentation", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/manifest.xml", manifest_xml, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("content.xml", content_xml, compress_type=zipfile.ZIP_DEFLATED)


def _make_minimal_3mf(dst: Path) -> None:
    model_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">\n'
        "  <resources><object id=\"1\" type=\"model\"><mesh>\n"
        "    <vertices>\n"
        '      <vertex x="0" y="0" z="0"/><vertex x="1" y="0" z="0"/>\n'
        '      <vertex x="0" y="1" z="0"/><vertex x="0" y="0" z="1"/>\n'
        "    </vertices>\n"
        "    <triangles>\n"
        '      <triangle v1="0" v2="1" v3="2"/><triangle v1="0" v2="1" v3="3"/>\n'
        '      <triangle v1="1" v2="2" v3="3"/><triangle v1="0" v2="2" v3="3"/>\n'
        "    </triangles>\n"
        "  </mesh></object></resources>\n"
        "  <build><item objectid=\"1\"/></build>\n"
        "</model>\n"
    )
    ct = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>'
        "</Types>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Target="/3D/3dmodel.model" Id="rel0" '
        'Type="http://schemas.microsoft.com/3dmanufacturing/2015/02/3dmodel"/>'
        "</Relationships>"
    )
    dst.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", ct)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("3D/3dmodel.model", model_xml)


def _make_minimal_dae(dst: Path) -> None:
    dae = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<COLLADA xmlns="http://www.collada.org/2005/11/COLLADASchema" version="1.4.1">\n'
        "  <asset><created>2026-01-01T00:00:00Z</created><modified>2026-01-01T00:00:00Z</modified></asset>\n"
        "  <library_geometries><geometry id=\"tri\" name=\"tri\"><mesh>\n"
        '    <source id="pos"><float_array id="pos-arr" count="9">0 0 0 1 0 0 0 1 0</float_array>'
        '<technique_common><accessor source="#pos-arr" count="3" stride="3">'
        '<param name="X" type="float"/><param name="Y" type="float"/><param name="Z" type="float"/>'
        "</accessor></technique_common></source>\n"
        '    <vertices id="verts"><input semantic="POSITION" source="#pos"/></vertices>\n'
        '    <triangles count="1"><input semantic="VERTEX" source="#verts" offset="0"/><p>0 1 2</p></triangles>\n'
        "  </mesh></geometry></library_geometries>\n"
        '  <library_visual_scenes><visual_scene id="Scene"><node id="Node">'
        '<instance_geometry url="#tri"/></node></visual_scene></library_visual_scenes>\n'
        '  <scene><instance_visual_scene url="#Scene"/></scene>\n'
        "</COLLADA>\n"
    )
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(dae, encoding="utf-8")


def _cube_mesh() -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]]]:
    verts = [
        (0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (1.0, 1.0, 0.0), (0.0, 1.0, 0.0),
        (0.0, 0.0, 1.0), (1.0, 0.0, 1.0), (1.0, 1.0, 1.0), (0.0, 1.0, 1.0),
    ]
    tris = [
        (0, 1, 2), (0, 2, 3), (4, 5, 6), (4, 6, 7),
        (0, 1, 5), (0, 5, 4), (2, 3, 7), (2, 7, 6),
        (0, 3, 7), (0, 7, 4), (1, 2, 6), (1, 6, 5),
    ]
    return verts, tris


def _make_sample_sqlite(dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    conn = sqlite3.connect(str(dst))
    try:
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT, score REAL)")
        conn.executemany(
            "INSERT INTO items (id, name, score) VALUES (?, ?, ?)",
            [(1, "alpha", 9.5), (2, "beta", 8.2), (3, "gamma", 7.8)],
        )
        conn.commit()
    finally:
        conn.close()


def _synthesize_image_fixture(
    ext: str,
    dst: Path,
    png_seed: Path,
    magick_exe: str | None,
) -> str | None:
    from PIL import Image

    dst.parent.mkdir(parents=True, exist_ok=True)
    if ext == "png":
        shutil.copy2(png_seed, dst)
        return "bootstrapped:pillow"

    if ext == "rgb":
        with Image.open(png_seed) as im:
            dst.write_bytes(im.convert("RGB").tobytes())
        return "bootstrapped:pillow"
    if ext == "rgba":
        with Image.open(png_seed) as im:
            dst.write_bytes(im.convert("RGBA").tobytes())
        return "bootstrapped:pillow"
    if ext == "rpgmvp":
        raw_png = png_seed.read_bytes()
        dst.write_bytes(b"RPGMV\x00\x00\x00" + (b"\x00" * 24) + raw_png[16:])
        return "bootstrapped:python"
    if ext == "piskel":
        b64 = base64.b64encode(png_seed.read_bytes()).decode("ascii")
        layer = json.dumps({"name": "Layer 1", "opacity": 1, "frameCount": 1, "frames": [f"data:image/png;base64,{b64}"]})
        payload = {"modelVersion": 2, "piskel": {"name": "sample", "width": 64, "height": 64, "fps": 12, "layers": [layer]}}
        dst.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return "bootstrapped:python"

    # Try Pillow native / plugins
    pil_map = {
        "jpg": ("JPEG", "RGB"),
        "webp": ("WEBP", "RGBA"),
        "gif": ("GIF", "P"),
        "bmp": ("BMP", "RGB"),
        "dib": ("DIB", "RGB"),
        "tiff": ("TIFF", "RGBA"),
        "ico": ("ICO", "RGBA"),
        "cur": ("ICO", "RGBA"),
        "avif": ("AVIF", "RGBA"),
        "apng": ("PNG", "RGBA"),
        "tga": ("TGA", "RGBA"),
        "pcx": ("PCX", "RGB"),
        "dds": ("DDS", "RGBA"),
        "qoi": ("QOI", "RGBA"),
        "icns": ("ICNS", "RGBA"),
        "sgi": ("SGI", "RGB"),
        "xbm": ("XBM", "1"),
        "ppm": ("PPM", "RGB"),
        "pnm": ("PPM", "RGB"),
        "pgm": ("PPM", "L"),
        "pbm": ("PPM", "1"),
        "jp2": ("JPEG2000", "RGBA"),
        "j2k": ("JPEG2000", "RGBA"),
        "blp": ("BLP", "P"),
        "msp": ("MSP", "1"),
    }
    try:
        from ggu_vdod.converter.handlers.image_handler import _register_optional_pillow_plugins

        _register_optional_pillow_plugins()
    except ImportError:
        _ = None

    if ext in pil_map:
        pil_fmt, mode = pil_map[ext]
        try:
            with Image.open(png_seed) as im:
                if ext == "apng":
                    f1 = im.convert("RGBA")
                    f2 = f1.rotate(90)
                    f1.save(dst, format="PNG", save_all=True, append_images=[f2], duration=[100, 100], loop=0)
                elif ext == "ico":
                    im.convert("RGBA").save(dst, format="ICO", sizes=[(64, 64), (32, 32), (16, 16)])
                elif ext == "cur":
                    import struct

                    rgba = im.convert("RGBA").resize((32, 32))
                    w, h = rgba.size
                    pixels = rgba.tobytes("raw", "BGRA")
                    row_bytes = w * 4
                    dib_pixels = b"".join(pixels[y * row_bytes : (y + 1) * row_bytes] for y in range(h - 1, -1, -1))
                    and_row = ((w + 31) // 32) * 4
                    and_mask = b"\x00" * (and_row * h)
                    bih = struct.pack("<IIIHHIIIIII", 40, w, h * 2, 1, 32, 0, len(dib_pixels) + len(and_mask), 0, 0, 0, 0)
                    dib = bih + dib_pixels + and_mask
                    icondir = struct.pack("<HHH", 0, 2, 1)
                    dir_entry = struct.pack("<BBBBHHII", w, h, 0, 0, 0, 0, len(dib), 22)
                    dst.write_bytes(icondir + dir_entry + dib)
                elif ext == "icns":
                    im.convert("RGBA").resize((64, 64)).save(dst, format="ICNS")
                elif ext == "gif":
                    im.convert("RGBA").convert("P", palette=Image.Palette.ADAPTIVE, colors=255).save(dst, format="GIF")
                elif ext == "blp":
                    im.convert("RGB").convert("P", palette=Image.Palette.ADAPTIVE, colors=255).save(dst, format="BLP")
                else:
                    conv = im.convert(mode)
                    conv.save(dst, format=pil_fmt)
            if dst.is_file() and dst.stat().st_size > 0:
                return "bootstrapped:pillow"
        except (OSError, ValueError, RuntimeError):
            dst.unlink(missing_ok=True)

    # Fallback: ImageMagick if installed
    if (
        magick_exe
        and _run_tool([magick_exe, str(png_seed), str(dst)], timeout=20.0)
        and dst.is_file()
        and dst.stat().st_size > 0
    ):
        return "bootstrapped:magick"
    dst.unlink(missing_ok=True)

    return None


def _synthesize_vector_fixture(
    ext: str,
    dst: Path,
    svg_seed: Path,
    png_seed: Path,
    magick_exe: str | None,
) -> str | None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if ext == "svg":
        shutil.copy2(svg_seed, dst)
        return "bootstrapped:python"
    if ext == "svgz":
        dst.write_bytes(gzip.compress(svg_seed.read_bytes(), compresslevel=6))
        return "bootstrapped:python"
    if ext in {"eps", "wmf"}:
        try:
            from PIL import Image

            with Image.open(png_seed) as im:
                im.convert("RGB").save(dst, format="EPS" if ext == "eps" else "WMF")
            if dst.is_file() and dst.stat().st_size > 0:
                return "bootstrapped:pillow"
        except (OSError, ValueError, RuntimeError):
            dst.unlink(missing_ok=True)

    inkscape_exe = which_binary("inkscape")
    if (
        inkscape_exe
        and ext in {"eps", "ps", "emf", "wmf"}
        and _run_tool([inkscape_exe, str(svg_seed), f"--export-filename={dst}"], timeout=25.0)
        and dst.is_file()
        and dst.stat().st_size > 0
    ):
        return "bootstrapped:inkscape"
    if (
        magick_exe
        and ext in {"eps", "ps"}
        and _run_tool([magick_exe, str(png_seed), str(dst)], timeout=20.0)
        and dst.is_file()
        and dst.stat().st_size > 0
    ):
        return "bootstrapped:magick"
    return None


_FFMPEG_VIDEO_SYNTH_ARGS: dict[str, list[str]] = {
    "mp4": ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac"],
    "mkv": ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac"],
    "mov": ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac"],
    "m4v": ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac"],
    "f4v": ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac"],
    "flv": ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "44100"],
    "3gp": ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac"],
    "3g2": ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac"],
    "webm": ["-c:v", "libvpx-vp9", "-b:v", "200k", "-c:a", "libopus"],
    "avi": ["-c:v", "mpeg4", "-c:a", "libmp3lame"],
    "wmv": ["-c:v", "wmv2", "-c:a", "wmav2"],
    "asf": ["-c:v", "wmv2", "-c:a", "wmav2"],
    "ogv": ["-c:v", "libtheora", "-c:a", "libvorbis"],
    "ts": ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac"],
    "mts": ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-f", "mpegts"],
    "m2ts": ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-f", "mpegts"],
    "mpeg": ["-c:v", "mpeg2video", "-c:a", "mp2"],
    "vob": ["-c:v", "mpeg2video", "-c:a", "mp2", "-f", "vob"],
    "mxf": ["-c:v", "mpeg2video", "-pix_fmt", "yuv422p", "-c:a", "pcm_s16le", "-ar", "48000"],
    "nut": ["-c:v", "mpeg4", "-c:a", "pcm_s16le"],
    "swf": ["-c:v", "flv", "-c:a", "libmp3lame", "-ar", "44100"],
    "roq": ["-vf", "scale=128:128", "-r", "30", "-c:v", "roqvideo", "-c:a", "roq_dpcm", "-ar", "22050"],
    "y4m": ["-an", "-pix_fmt", "yuv420p"],
    "ivf": ["-an", "-c:v", "libvpx-vp9", "-b:v", "150k"],
    "h264": ["-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-f", "h264"],
    "h265": ["-an", "-c:v", "libx265", "-pix_fmt", "yuv420p", "-f", "hevc"],
    "hevc": ["-an", "-c:v", "libx265", "-pix_fmt", "yuv420p", "-f", "hevc"],
    "m2v": ["-an", "-c:v", "mpeg2video", "-f", "mpeg2video"],
    "mpv": ["-an", "-c:v", "mpeg2video", "-f", "mpeg2video"],
    "mjpeg": ["-an", "-c:v", "mjpeg", "-f", "mjpeg"],
    "mjpg": ["-an", "-c:v", "mjpeg", "-f", "mjpeg"],
    "rawvideo": ["-an", "-pix_fmt", "yuv420p", "-f", "rawvideo"],
    "dnxhd": ["-an", "-s", "1280x720", "-r", "30", "-c:v", "dnxhd", "-b:v", "36M", "-pix_fmt", "yuv422p", "-f", "dnxhd"],
    "amv": ["-vf", "scale=160:120", "-r", "16", "-c:v", "amv", "-c:a", "adpcm_ima_amv", "-ar", "22050", "-ac", "1", "-f", "amv"],
    "wtv": ["-c:v", "mpeg2video", "-c:a", "mp2", "-f", "wtv"],
}

_FFMPEG_AUDIO_SYNTH_ARGS: dict[str, list[str]] = {
    "wav": ["-vn", "-c:a", "pcm_s16le"],
    "mp3": ["-vn", "-c:a", "libmp3lame", "-b:a", "192k"],
    "flac": ["-vn", "-c:a", "flac"],
    "opus": ["-vn", "-c:a", "libopus", "-b:a", "96k"],
    "ogg": ["-vn", "-c:a", "libvorbis", "-q:a", "4"],
    "oga": ["-vn", "-c:a", "libvorbis", "-q:a", "4", "-f", "ogg"],
    "aac": ["-vn", "-c:a", "aac", "-b:a", "128k"],
    "m4a": ["-vn", "-c:a", "aac", "-b:a", "128k"],
    "m4b": ["-vn", "-c:a", "aac", "-b:a", "128k", "-f", "ipod"],
    "m4r": ["-vn", "-c:a", "aac", "-b:a", "128k", "-f", "ipod"],
    "alac": ["-vn", "-c:a", "alac", "-f", "ipod"],
    "wma": ["-vn", "-c:a", "wmav2", "-b:a", "128k"],
    "aiff": ["-vn", "-c:a", "pcm_s16be"],
    "aifc": ["-vn", "-c:a", "pcm_s16be", "-f", "aiff"],
    "mka": ["-vn", "-c:a", "flac", "-f", "matroska"],
    "ac3": ["-vn", "-c:a", "ac3", "-b:a", "192k"],
    "eac3": ["-vn", "-c:a", "eac3", "-b:a", "192k"],
    "dts": ["-vn", "-strict", "-2", "-c:a", "dca", "-b:a", "384k"],
    "amr": ["-vn", "-c:a", "libopencore_amrnb", "-ar", "8000", "-ac", "1", "-b:a", "12.2k"],
    "awb": ["-vn", "-c:a", "libvo_amrwbenc", "-ar", "16000", "-ac", "1", "-b:a", "15.85k", "-f", "amr"],
    "wv": ["-vn", "-c:a", "wavpack"],
    "tta": ["-vn", "-c:a", "tta"],
    "spx": ["-vn", "-c:a", "libspeex", "-ar", "16000", "-ac", "1", "-f", "ogg"],
    "gsm": ["-vn", "-c:a", "libgsm", "-ar", "8000", "-ac", "1", "-f", "gsm"],
    "au": ["-vn", "-c:a", "pcm_s16be", "-f", "au"],
    "snd": ["-vn", "-c:a", "pcm_s16be", "-f", "au"],
    "caf": ["-vn", "-c:a", "pcm_s16le", "-f", "caf"],
    "voc": ["-vn", "-c:a", "pcm_u8", "-ar", "22050", "-ac", "1", "-f", "voc"],
    "mp2": ["-vn", "-c:a", "mp2", "-b:a", "192k"],
    "mpa": ["-vn", "-c:a", "mp2", "-b:a", "192k", "-f", "mp2"],
    "s16le": ["-vn", "-c:a", "pcm_s16le", "-f", "s16le"],
    "f32le": ["-vn", "-c:a", "pcm_f32le", "-f", "f32le"],
    "pcm": ["-vn", "-c:a", "pcm_s16le", "-f", "s16le"],
    "ulaw": ["-vn", "-c:a", "pcm_mulaw", "-ar", "8000", "-ac", "1", "-f", "mulaw"],
    "alaw": ["-vn", "-c:a", "pcm_alaw", "-ar", "8000", "-ac", "1", "-f", "alaw"],
}


def _synthesize_video_fixture(ext: str, dst: Path, video_seed: Path, ffmpeg_exe: str | None) -> str | None:
    if not ffmpeg_exe or ext not in _FFMPEG_VIDEO_SYNTH_ARGS:
        return None
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [ffmpeg_exe, "-hide_banner", "-loglevel", "error", "-y", "-i", str(video_seed), "-t", "1.0", *_FFMPEG_VIDEO_SYNTH_ARGS[ext], str(dst)]
    if _run_tool(cmd, timeout=25.0) and dst.is_file() and dst.stat().st_size > 0:
        return "bootstrapped:ffmpeg"
    dst.unlink(missing_ok=True)
    return None


def _synthesize_audio_fixture(ext: str, dst: Path, audio_seed: Path, ffmpeg_exe: str | None) -> str | None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if ext in {"midi", "kar"}:
        # Minimal valid Standard MIDI File (Type 0, 1 track, 1 note)
        midi_bytes = (
            b"MThd\x00\x00\x00\x06\x00\x00\x00\x01\x01\xe0"
            b"MTrk\x00\x00\x00\x0b\x00\x90\x3c\x40\x83\x60\x80\x3c\x00\x00\xff\x2f\x00"
        )
        dst.write_bytes(midi_bytes)
        return "bootstrapped:python"
    if not ffmpeg_exe or ext not in _FFMPEG_AUDIO_SYNTH_ARGS:
        return None
    cmd = [ffmpeg_exe, "-hide_banner", "-loglevel", "error", "-y", "-i", str(audio_seed), "-t", "1.0", *_FFMPEG_AUDIO_SYNTH_ARGS[ext], str(dst)]
    if _run_tool(cmd, timeout=20.0) and dst.is_file() and dst.stat().st_size > 0:
        return "bootstrapped:ffmpeg"
    dst.unlink(missing_ok=True)
    return None


def _synthesize_document_fixture(
    ext: str,
    dst: Path,
    png_seed: Path,
    md_seed: Path,
) -> str | None:
    from ggu_vdod.converter.handlers.document_handler import (
        _lines_to_rtf,
        _simple_md_to_html,
        _write_docx_from_lines,
        _write_epub_from_html,
        _write_odt_from_lines,
        _write_pure_python_pdf,
    )

    dst.parent.mkdir(parents=True, exist_ok=True)
    md_text = md_seed.read_text(encoding="utf-8", errors="replace") if md_seed.is_file() else "# GGU QA Sample\n\nSample paragraph.\n"
    lines = [(1, "GGU QA Document"), (0, "Automated converter matrix fixture paragraph.")]

    if ext == "md":
        dst.write_text(md_text, encoding="utf-8")
        return "bootstrapped:python"
    if ext == "html":
        dst.write_text(_simple_md_to_html(md_text, title="GGU QA Sample"), encoding="utf-8")
        return "bootstrapped:python"
    if ext == "docx":
        _write_docx_from_lines(dst, lines)
        return "bootstrapped:python"
    if ext == "odt":
        _write_odt_from_lines(dst, lines)
        return "bootstrapped:python"
    if ext == "rtf":
        dst.write_text(_lines_to_rtf(lines), encoding="utf-8")
        return "bootstrapped:python"
    if ext == "epub":
        _write_epub_from_html(dst, _simple_md_to_html(md_text, title="GGU QA Sample"), title="GGU QA Sample")
        return "bootstrapped:python"
    if ext == "pdf":
        _write_pure_python_pdf(dst, "GGU QA Sample Document\n\nLine 1: Universal Converter QA.")
        return "bootstrapped:python"
    if ext == "cbz":
        with zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(png_seed, arcname="page_001.png")
        return "bootstrapped:zipfile"
    if ext == "cbt":
        with tarfile.open(dst, "w") as tf:
            tf.add(png_seed, arcname="page_001.png")
        return "bootstrapped:tarfile"
    if ext == "cb7":
        sevenzip = which_binary("7zz") or which_binary("7z")
        if sevenzip and _run_tool([sevenzip, "a", "-y", str(dst), str(png_seed)]):
            return "bootstrapped:7z"
        return None

    text_templates: dict[str, str] = {
        "rst": "GGU QA Document\n===============\n\nSample reStructuredText paragraph.\n",
        "adoc": "= GGU QA Document\n\nSample AsciiDoc paragraph.\n",
        "asciidoc": "= GGU QA Document\n\nSample AsciiDoc paragraph.\n",
        "tex": "\\documentclass{article}\n\\begin{document}\n\\section{GGU QA}\nSample LaTeX text.\n\\end{document}\n",
        "latex": "\\documentclass{article}\n\\begin{document}\n\\section{GGU QA}\nSample LaTeX text.\n\\end{document}\n",
        "org": "* GGU QA Document\nSample Org-mode paragraph.\n",
        "typ": "= GGU QA Document\n\nSample Typst paragraph.\n",
        "ans": "\x1b[32mGGU QA ANSI Document\x1b[0m\nLine 2\n",
        "man": ".TH QA 1 \"2026\"\n.SH NAME\nqa \\- sample man page\n",
        "textile": "h1. GGU QA Document\n\nSample textile paragraph.\n",
        "mediawiki": "== GGU QA Document ==\nSample MediaWiki paragraph.\n",
        "creole": "= GGU QA Document =\nSample Creole paragraph.\n",
    }
    if ext in text_templates:
        dst.write_text(text_templates[ext], encoding="utf-8")
        return "bootstrapped:python"

    soffice = which_binary("soffice") or which_binary("libreoffice")
    if soffice and ext in {"doc", "dotx", "docm", "fodt"}:
        tmp_docx = dst.parent / "_tmp_seed.docx"
        _write_docx_from_lines(tmp_docx, lines)
        try:
            if _run_tool([soffice, "--headless", "--convert-to", ext, "--outdir", str(dst.parent), str(tmp_docx)], timeout=30.0):
                produced = dst.parent / f"_tmp_seed.{ext}"
                if produced.is_file():
                    produced.replace(dst)
                    return "bootstrapped:soffice"
        finally:
            tmp_docx.unlink(missing_ok=True)
    return None


def _synthesize_spreadsheet_fixture(ext: str, dst: Path, xlsx_seed: Path) -> str | None:
    from ggu_vdod.converter.handlers.spreadsheet_handler import (
        _read_xlsx_stdlib,
        _write_ods_stdlib,
        _write_xlsx_stdlib,
    )

    dst.parent.mkdir(parents=True, exist_ok=True)
    rows = _read_xlsx_stdlib(xlsx_seed) if xlsx_seed.is_file() else [["id", "name", "score"], [1, "alpha", 9.5], [2, "beta", 8.2]]
    if not rows:
        rows = [["id", "name", "score"], [1, "alpha", 9.5]]

    if ext == "xlsx":
        _write_xlsx_stdlib(dst, rows)
        return "bootstrapped:python"
    if ext == "ods":
        _write_ods_stdlib(dst, rows)
        return "bootstrapped:python"
    if ext == "parquet" and has_module("pyarrow"):
        import pyarrow as pa
        import pyarrow.parquet as pq

        headers = [str(h) for h in rows[0]]
        cols = {h: [str(r[i] if i < len(r) else "") for r in rows[1:]] for i, h in enumerate(headers)}
        pq.write_table(pa.table(cols), str(dst))
        return "bootstrapped:pyarrow"

    soffice = which_binary("soffice") or which_binary("libreoffice")
    if soffice and ext in {"xls", "xlsm", "xltx", "xltm", "ots", "fods"}:
        src_for_lo = dst.parent / "_tmp_sheet.xlsx"
        _write_xlsx_stdlib(src_for_lo, rows)
        try:
            if _run_tool([soffice, "--headless", "--convert-to", ext, "--outdir", str(dst.parent), str(src_for_lo)], timeout=30.0):
                produced = dst.parent / f"_tmp_sheet.{ext}"
                if produced.is_file():
                    produced.replace(dst)
                    return "bootstrapped:soffice"
        finally:
            src_for_lo.unlink(missing_ok=True)
    return None


def _synthesize_presentation_fixture(ext: str, dst: Path, pptx_seed: Path) -> str | None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if ext == "pptx":
        if pptx_seed.is_file():
            shutil.copy2(pptx_seed, dst)
        else:
            _make_minimal_pptx(dst)
        return "bootstrapped:python"
    if ext == "odp":
        _make_minimal_odp(dst)
        return "bootstrapped:python"
    soffice = which_binary("soffice") or which_binary("libreoffice")
    if soffice and ext in {"ppt", "pps", "ppsx", "potx", "potm", "fodp", "otp"}:
        tmp_pptx = dst.parent / "_tmp_pres.pptx"
        _make_minimal_pptx(tmp_pptx)
        try:
            if _run_tool([soffice, "--headless", "--convert-to", ext, "--outdir", str(dst.parent), str(tmp_pptx)], timeout=30.0):
                produced = dst.parent / f"_tmp_pres.{ext}"
                if produced.is_file():
                    produced.replace(dst)
                    return "bootstrapped:soffice"
        finally:
            tmp_pptx.unlink(missing_ok=True)
    return None


def _synthesize_archive_fixture(ext: str, dst: Path, txt_seed: Path) -> str | None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    payload_name = txt_seed.name or "sample.txt"
    if ext in {"zip", "jar", "apk", "whl", "xpi", "ipa"}:
        with zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(txt_seed, arcname=payload_name)
        return "bootstrapped:zipfile"
    if ext in {"tar", "tgz", "tbz2", "txz"}:
        mode = {"tar": "w", "tgz": "w:gz", "tbz2": "w:bz2", "txz": "w:xz"}[ext]
        with tarfile.open(dst, mode) as tf:
            tf.add(txt_seed, arcname=payload_name)
        return "bootstrapped:tarfile"
    if ext == "gz":
        with open(txt_seed, "rb") as sf, gzip.open(dst, "wb") as df:
            shutil.copyfileobj(sf, df)
        return "bootstrapped:gzip"
    if ext == "bz2":
        with open(txt_seed, "rb") as sf, bz2.open(dst, "wb") as df:
            shutil.copyfileobj(sf, df)
        return "bootstrapped:bz2"
    if ext in {"xz", "lzma"}:
        fmt = lzma.FORMAT_XZ if ext == "xz" else lzma.FORMAT_ALONE
        with open(txt_seed, "rb") as sf, lzma.open(dst, "wb", format=fmt) as df:
            shutil.copyfileobj(sf, df)
        return "bootstrapped:lzma"

    sevenzip = which_binary("7zz") or which_binary("7z")
    if sevenzip and ext == "7z" and _run_tool([sevenzip, "a", "-y", str(dst), str(txt_seed)], timeout=20.0) and dst.is_file():
        return "bootstrapped:7z"
    return None


def _synthesize_data_fixture(ext: str, dst: Path, json_seed: Path) -> str | None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    raw_obj: dict[str, Any] = {"name": "ggu_qa", "version": 1, "active": True, "tags": ["qa", "matrix"]}
    if json_seed.is_file():
        try:
            loaded = json.loads(json_seed.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                raw_obj = loaded
            elif isinstance(loaded, list) and loaded:
                raw_obj = {"items": loaded}
        except (OSError, ValueError, json.JSONDecodeError):
            raw_obj = {"name": "ggu_qa", "version": 1, "active": True, "tags": ["qa", "matrix"]}

    rows = [{"id": 1, "name": "alpha", "score": 9.5}, {"id": 2, "name": "beta", "score": 8.2}]
    json_bytes = json.dumps(raw_obj, indent=2, ensure_ascii=False).encode("utf-8")

    if ext in {"json", "har"}:
        if ext == "har":
            har = {"log": {"version": "1.2", "creator": {"name": "ggu_qa", "version": "1.0"}, "entries": []}}
            dst.write_text(json.dumps(har, indent=2) + "\n", encoding="utf-8")
        else:
            dst.write_bytes(json_bytes + b"\n")
        return "bootstrapped:python"
    if ext in {"jsonl", "ndjson"}:
        dst.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        return "bootstrapped:python"
    if ext in {"json5", "jsonc"}:
        dst.write_text("// QA comment\n" + json.dumps(raw_obj, indent=2) + "\n", encoding="utf-8")
        return "bootstrapped:python"
    if ext == "yaml":
        from ggu_vdod.converter.handlers.data_text_handler import _dump_structured

        dst.write_text(_dump_structured(raw_obj, "yaml"), encoding="utf-8")
        return "bootstrapped:python"
    if ext == "toml":
        from ggu_vdod.converter.handlers.data_text_handler import _dump_structured

        dst.write_text(_dump_structured(raw_obj, "toml"), encoding="utf-8")
        return "bootstrapped:python"
    if ext == "xml":
        from ggu_vdod.converter.handlers.data_text_handler import _dump_structured

        dst.write_text(_dump_structured({"root": raw_obj}, "xml"), encoding="utf-8")
        return "bootstrapped:python"
    if ext in {"csv", "tsv"}:
        from ggu_vdod.converter.handlers.data_text_handler import _dump_structured

        dst.write_text(_dump_structured(rows, ext), encoding="utf-8")
        return "bootstrapped:python"
    if ext in {"ini", "cfg", "conf"}:
        dst.write_text("[app]\nname = ggu_qa\nversion = 1\n", encoding="utf-8")
        return "bootstrapped:python"
    if ext in {"env", "properties"}:
        dst.write_text("APP_NAME=ggu_qa\nAPP_VERSION=1\n", encoding="utf-8")
        return "bootstrapped:python"
    if ext == "plist":
        dst.write_bytes(plistlib.dumps({"name": "ggu_qa", "version": 1}, fmt=plistlib.FMT_XML))
        return "bootstrapped:python"
    if ext == "b64":
        dst.write_text(base64.b64encode(json_bytes).decode("ascii") + "\n", encoding="utf-8")
        return "bootstrapped:python"
    if ext == "hex":
        dst.write_text(json_bytes.hex() + "\n", encoding="utf-8")
        return "bootstrapped:python"
    if ext == "bin":
        dst.write_text(" ".join(f"{b:08b}" for b in json_bytes) + "\n", encoding="utf-8")
        return "bootstrapped:python"
    if ext == "url":
        dst.write_text(quote(json_bytes.decode("utf-8"), safe=""), encoding="utf-8")
        return "bootstrapped:python"
    if ext == "datauri":
        dst.write_text("data:application/json;base64," + base64.b64encode(json_bytes).decode("ascii") + "\n", encoding="utf-8")
        return "bootstrapped:python"
    if ext == "ics":
        dst.write_text(
            "BEGIN:VCALENDAR\nVERSION:2.0\nBEGIN:VEVENT\nSUMMARY:GGU QA Event\nDTSTART:20260101T090000Z\nEND:VEVENT\nEND:VCALENDAR\n",
            encoding="utf-8",
        )
        return "bootstrapped:python"
    if ext == "vcf":
        dst.write_text("BEGIN:VCARD\nVERSION:3.0\nFN:GGU QA\nEMAIL:qa@example.com\nEND:VCARD\n", encoding="utf-8")
        return "bootstrapped:python"
    if ext == "rss":
        dst.write_text('<?xml version="1.0"?><rss version="2.0"><channel><title>QA</title></channel></rss>\n', encoding="utf-8")
        return "bootstrapped:python"
    if ext == "atom":
        dst.write_text('<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><title>QA</title></feed>\n', encoding="utf-8")
        return "bootstrapped:python"
    if ext == "jsonld":
        dst.write_text(json.dumps({"@context": "https://schema.org", "@type": "Thing", "name": "QA"}) + "\n", encoding="utf-8")
        return "bootstrapped:python"
    if ext == "parquet" and has_module("pyarrow"):
        import pyarrow as pa
        import pyarrow.parquet as pq

        pq.write_table(pa.table({"id": [1, 2], "name": ["alpha", "beta"]}), str(dst))
        return "bootstrapped:pyarrow"
    return None


def _build_valid_woff1(sfnt_bytes: bytes) -> bytes:
    """Build a spec-compliant 44-byte-header WOFF 1.0 font from SFNT bytes."""
    import struct
    import zlib

    flavor, num_tables = struct.unpack(">4sH", sfnt_bytes[:6])
    entries: list[tuple[bytes, int, bytes, int]] = []
    total_sfnt_size = 12 + num_tables * 16
    for i in range(num_tables):
        off = 12 + i * 16
        tag, checksum, offset, length = struct.unpack(">4sIII", sfnt_bytes[off : off + 16])
        raw_table = sfnt_bytes[offset : offset + length]
        comp = zlib.compress(raw_table, level=6)
        payload = comp if len(comp) < len(raw_table) else raw_table
        entries.append((tag, checksum, payload, length))
        total_sfnt_size += (length + 3) & ~3

    data_offset = 44 + num_tables * 20
    table_dir = bytearray()
    data_blob = bytearray()
    cur_offset = data_offset
    for tag, checksum, payload, orig_len in entries:
        comp_len = len(payload)
        table_dir.extend(struct.pack(">4sIIII", tag, cur_offset, comp_len, orig_len, checksum))
        data_blob.extend(payload)
        pad = (-comp_len) & 3
        if pad:
            data_blob.extend(b"\x00" * pad)
        cur_offset += comp_len + pad

    total_woff_len = 44 + len(table_dir) + len(data_blob)
    header = struct.pack(
        ">4s4sIHHIHHIIIII",
        b"wOFF",
        flavor,
        total_woff_len,
        num_tables,
        0,
        total_sfnt_size,
        1,
        0,
        0,
        0,
        0,
        0,
        0,
    )
    return header + bytes(table_dir) + bytes(data_blob)


def _synthesize_font_fixture(ext: str, dst: Path, ttf_seed: Path | None) -> str | None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if ttf_seed is None or not ttf_seed.is_file():
        return None
    if ext == "ttf":
        shutil.copy2(ttf_seed, dst)
        return "bootstrapped:seed_copy"
    if ext == "woff":
        dst.write_bytes(_build_valid_woff1(ttf_seed.read_bytes()))
        return "bootstrapped:python"
    if ext == "woff2" and has_module("fontTools") and (has_module("brotli") or has_module("brotlicffi")):
        from fontTools.ttLib import TTFont

        with TTFont(str(ttf_seed)) as font:
            font.flavor = "woff2"
            font.save(str(dst))
        return "bootstrapped:fontTools"
    if ext == "otf" and has_module("fontTools"):
        from fontTools.ttLib import TTFont

        with TTFont(str(ttf_seed)) as font:
            font.flavor = None
            font.save(str(dst))
        return "bootstrapped:fontTools"
    return None


def _synthesize_3d_fixture(ext: str, dst: Path, obj_seed: Path | None) -> str | None:
    from ggu_vdod.converter.handlers.model3d_handler import _read_obj

    dst.parent.mkdir(parents=True, exist_ok=True)
    verts, tris = _read_obj(obj_seed) if (obj_seed and obj_seed.is_file()) else _cube_mesh()
    if not verts or not tris:
        verts, tris = _cube_mesh()

    if ext == "obj":
        _write_obj(dst, verts, tris)
        return "bootstrapped:python"
    if ext == "stl":
        _write_stl_binary(dst, verts, tris)
        return "bootstrapped:python"
    if ext == "ply":
        _write_ply_ascii(dst, verts, tris)
        return "bootstrapped:python"
    if ext == "off":
        _write_off(dst, verts, tris)
        return "bootstrapped:python"
    if ext == "gltf":
        _write_gltf(dst, verts, tris)
        return "bootstrapped:python"
    if ext == "glb":
        _write_glb(dst, verts, tris)
        return "bootstrapped:python"
    if ext == "xyz":
        dst.write_text("\n".join(f"{x:.6f} {y:.6f} {z:.6f}" for x, y, z in verts) + "\n", encoding="utf-8")
        return "bootstrapped:python"
    if ext == "bbmodel":
        bb = {
            "meta": {"format_version": "4.5", "model_format": "free"},
            "name": "cube",
            "elements": [{"name": "cube", "from": [0, 0, 0], "to": [1, 1, 1]}],
        }
        dst.write_text(json.dumps(bb, indent=2) + "\n", encoding="utf-8")
        return "bootstrapped:python"
    if ext == "3mf":
        _make_minimal_3mf(dst)
        return "bootstrapped:python"
    if ext == "dae":
        _make_minimal_dae(dst)
        return "bootstrapped:python"
    assimp = which_binary("assimp")
    if assimp and ext == "fbx":
        tmp_obj = dst.parent / "_tmp_cube.obj"
        _write_obj(tmp_obj, verts, tris)
        try:
            if _run_tool([assimp, "export", str(tmp_obj), str(dst)], timeout=20.0) and dst.is_file():
                return "bootstrapped:assimp"
        finally:
            tmp_obj.unlink(missing_ok=True)
    return None


def _synthesize_db_fixture(ext: str, dst: Path, sqlite_seed: Path | None) -> str | None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if ext in {"db", "sqlite", "itdb"}:
        if sqlite_seed and sqlite_seed.is_file():
            shutil.copy2(sqlite_seed, dst)
        else:
            _make_sample_sqlite(dst)
        return "bootstrapped:sqlite3"
    return None


def _synthesize_text_fixture(ext: str, dst: Path, txt_seed: Path) -> str | None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    base_txt = txt_seed.read_text(encoding="utf-8-sig", errors="replace") if txt_seed.is_file() else "GGU QA sample text line.\n"
    templates: dict[str, str] = {
        "txt": base_txt,
        "log": "2026-01-01 12:00:00 INFO GGU QA sample log entry\n",
        "srt": "1\n00:00:00,000 --> 00:00:02,000\nHello QA world\n\n2\n00:00:02,500 --> 00:00:04,500\nSecond cue\n",
        "vtt": "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nHello QA world\n\n00:00:02.500 --> 00:00:04.500\nSecond cue\n",
        "ass": "[Script Info]\nScriptType: v4.00+\n\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\nDialogue: 0,0:00:00.00,0:00:02.00,Default,,0,0,0,,Hello QA world\n",
        "ssa": "[Script Info]\nScriptType: v4.00\n\n[Events]\nFormat: Marked, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\nDialogue: Marked=0,0:00:00.00,0:00:02.00,Default,,0,0,0,,Hello QA world\n",
        "sbv": "0:00:00.000,0:00:02.000\nHello QA world\n",
        "lrc": "[00:00.00]Hello QA world\n[00:02.50]Second line\n",
        "m3u": "#EXTM3U\n#EXTINF:10,Sample Track\nsample_audio.mp3\n",
        "m3u8": "#EXTM3U\n#EXTINF:10,Sample Track\nsample_audio.mp3\n",
        "pls": "[playlist]\nFile1=sample_audio.mp3\nTitle1=Sample Track\nNumberOfEntries=1\nVersion=2\n",
        "xspf": '<?xml version="1.0" encoding="UTF-8"?>\n<playlist version="1" xmlns="http://xspf.org/ns/0/"><trackList><track><title>Sample Track</title><location>sample_audio.mp3</location></track></trackList></playlist>\n',
        "cue": 'FILE "sample.wav" WAVE\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n',
        "diff": "--- a/file.txt\n+++ b/file.txt\n@@ -1 +1 @@\n-old\n+new\n",
        "patch": "--- a/file.txt\n+++ b/file.txt\n@@ -1 +1 @@\n-old\n+new\n",
        "po": 'msgid "Hello"\nmsgstr "Hello"\n',
        "pot": 'msgid "Hello"\nmsgstr ""\n',
        "bib": "@article{qa2026,\n  title={GGU QA Matrix},\n  year={2026}\n}\n",
        "pgn": '[Event "QA"]\n1. e4 e5 2. Nf3 Nc6 *\n',
        "fen": "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1\n",
        "nfo": "GGU QA NFO\n",
        "readme": "# README\nGGU QA\n",
        "changelog": "# CHANGELOG\n- Initial QA\n",
        "license": "MIT License\n",
        "authors": "GGU QA Team\n",
        "todo": "- [x] Run converter QA\n",
    }
    if ext in templates:
        dst.write_text(templates[ext], encoding="utf-8")
        return "bootstrapped:python"
    return None


def _synthesize_code_fixture(ext: str, dst: Path) -> str:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if ext == "wasm":
        dst.write_bytes(b"\x00asm\x01\x00\x00\x00")
        return "bootstrapped:python"
    snippets: dict[str, str] = {
        "py": 'def greet(name: str) -> str:\n    return f"Hello, {name}"\n',
        "js": 'export function greet(name) { return `Hello, ${name}`; }\n',
        "ts": 'export function greet(name: string): string { return `Hello, ${name}`; }\n',
        "sql": "SELECT id, name FROM items ORDER BY id;\n",
        "css": "body { color: #18181b; font-family: sans-serif; }\n",
        "scss": "$fg: #18181b;\nbody { color: $fg; }\n",
        "html": "<!DOCTYPE html><html><body><p>QA</p></body></html>\n",
        "dockerfile": "FROM python:3.12-slim\nCMD [\"python\", \"--version\"]\n",
        "makefile": "all:\n\techo GGU_QA\n",
    }
    content = snippets.get(ext, f"// GGU QA sample .{ext} source file\n// line 2\n")
    dst.write_text(content, encoding="utf-8")
    return "bootstrapped:python"


def _ensure_fallback_golden_seeds(
    work_dir: Path,
    seed_hits: dict[str, dict[str, Any]],
    ffmpeg_exe: str | None,
) -> dict[str, Path]:
    """Ensure golden base seeds exist (preferring --seeds-dir, falling back to local synthesis)."""
    fallback_dir = work_dir / "_golden_fallbacks"
    fallback_dir.mkdir(parents=True, exist_ok=True)
    resolved: dict[str, Path] = {}

    def _pick(ext: str) -> Path | None:
        hit = seed_hits.get(ext)
        if hit and Path(hit["path"]).is_file():
            return Path(hit["path"])
        return None

    # PNG
    png = _pick("png")
    if png is None:
        png = fallback_dir / "sample_image.png"
        png.write_bytes(_make_sample_png_bytes())
    resolved["png"] = png

    # SVG
    svg = _pick("svg")
    if svg is None:
        svg = fallback_dir / "sample_vector.svg"
        svg.write_text(_make_sample_svg_text(), encoding="utf-8")
    resolved["svg"] = svg

    # MP4
    mp4 = _pick("mp4")
    if mp4 is None and ffmpeg_exe:
        mp4 = fallback_dir / "sample_video.mp4"
        if not mp4.is_file():
            ok = _run_tool(
                [
                    ffmpeg_exe,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc=size=320x240:rate=25:duration=1.2",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:duration=1.2",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    "-shortest",
                    str(mp4),
                ],
                timeout=20.0,
            )
            if not ok:
                mp4 = None
    if mp4 is not None:
        resolved["mp4"] = mp4

    # WAV
    wav = _pick("wav")
    if wav is None and ffmpeg_exe:
        wav = fallback_dir / "sample_audio.wav"
        if not wav.is_file():
            ok = _run_tool(
                [
                    ffmpeg_exe,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:duration=1.2",
                    "-c:a",
                    "pcm_s16le",
                    str(wav),
                ],
                timeout=15.0,
            )
            if not ok:
                wav = None
    if wav is not None:
        resolved["wav"] = wav

    # TXT / MD / JSON / XLSX / PPTX / OBJ / SQLITE / TTF
    txt = _pick("txt")
    if txt is None:
        txt = fallback_dir / "sample_text.txt"
        txt.write_text("GGU QA canonical sample text.\nSecond line of sample text.\n", encoding="utf-8")
    resolved["txt"] = txt

    md = _pick("md")
    if md is None:
        md = fallback_dir / "sample_doc.md"
        md.write_text("# GGU QA Sample Document\n\nThis is a canonical markdown document.\n\n- Item one\n- Item two\n", encoding="utf-8")
    resolved["md"] = md

    js = _pick("json")
    if js is None:
        js = fallback_dir / "sample_data.json"
        js.write_text(json.dumps({"name": "ggu_qa", "version": 1, "active": True}, indent=2) + "\n", encoding="utf-8")
    resolved["json"] = js

    xlsx = _pick("xlsx")
    if xlsx is None:
        from ggu_vdod.converter.handlers.spreadsheet_handler import _write_xlsx_stdlib

        xlsx = fallback_dir / "sample_sheet.xlsx"
        _write_xlsx_stdlib(xlsx, [["id", "name", "score"], [1, "alpha", 9.5], [2, "beta", 8.2]])
    resolved["xlsx"] = xlsx

    pptx = _pick("pptx")
    if pptx is None:
        pptx = fallback_dir / "sample_slides.pptx"
        _make_minimal_pptx(pptx)
    resolved["pptx"] = pptx

    obj = _pick("obj")
    if obj is None:
        obj = fallback_dir / "sample_mesh.obj"
        verts, tris = _cube_mesh()
        _write_obj(obj, verts, tris)
    resolved["obj"] = obj

    sq = _pick("sqlite") or _pick("db")
    if sq is None:
        sq = fallback_dir / "sample_db.sqlite"
        _make_sample_sqlite(sq)
    resolved["sqlite"] = sq

    ttf = _pick("ttf")
    if ttf is None and sys.platform == "win32":
        for win_font in (
            Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / "arial.ttf",
            Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / "consola.ttf",
            Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / "seguisym.ttf",
        ):
            if win_font.is_file():
                ttf = win_font
                break
    if ttf is not None:
        resolved["ttf"] = ttf

    return resolved


def run_bootstrap(
    *,
    seeds_dir: Path,
    extra_corpus_dir: Path | None = None,
    out_dir: Path = Path("scripts/qa_output/converter"),
    registry: FormatRegistry | None = None,
) -> dict[str, Any]:
    """Synthesize missing fixtures and write ``bootstrapped_manifest.json`` for all 583 extensions."""
    reg = registry or get_default_registry()
    out_dir = Path(out_dir)
    fixtures_root = out_dir / "bootstrapped_fixtures"
    fixtures_root.mkdir(parents=True, exist_ok=True)

    seed_hits = _scan_directory_for_fixtures(seeds_dir, reg, source_tag="seed")
    extra_hits = _scan_directory_for_fixtures(extra_corpus_dir, reg, source_tag="extra_corpus")

    ffmpeg_exe = _resolve_ffmpeg()
    magick_exe = which_binary("magick")
    golden = _ensure_fallback_golden_seeds(fixtures_root, seed_hits, ffmpeg_exe)

    entries: list[dict[str, Any]] = []
    manifest_map: dict[str, dict[str, Any]] = {}
    counts_by_source: dict[str, int] = {"seed": 0, "extra_corpus": 0, "bootstrapped": 0, "missing": 0}

    for fmt in reg.all_formats():
        ext = fmt.ext
        cat = fmt.category
        _, folder_name = CATEGORY_SUITE_MAP[cat]

        if ext in seed_hits:
            rec = {
                "ext": ext,
                "category": cat.value,
                "category_folder": folder_name,
                "fixture_source": "seed",
                "path": seed_hits[ext]["path"],
            }
            counts_by_source["seed"] += 1
        elif ext in extra_hits:
            rec = {
                "ext": ext,
                "category": cat.value,
                "category_folder": folder_name,
                "fixture_source": "extra_corpus",
                "path": extra_hits[ext]["path"],
            }
            counts_by_source["extra_corpus"] += 1
        else:
            target_path = fixtures_root / folder_name / f"sample.{ext}"
            synth_source: str | None = None

            if cat == FormatCategory.IMAGE:
                synth_source = _synthesize_image_fixture(ext, target_path, golden["png"], magick_exe)
            elif cat == FormatCategory.VECTOR:
                synth_source = _synthesize_vector_fixture(ext, target_path, golden["svg"], golden["png"], magick_exe)
            elif cat == FormatCategory.VIDEO:
                if "mp4" in golden:
                    synth_source = _synthesize_video_fixture(ext, target_path, golden["mp4"], ffmpeg_exe)
            elif cat == FormatCategory.AUDIO:
                synth_source = _synthesize_audio_fixture(ext, target_path, golden.get("wav", Path()), ffmpeg_exe)
            elif cat == FormatCategory.DOCUMENT:
                synth_source = _synthesize_document_fixture(ext, target_path, golden["png"], golden["md"])
            elif cat == FormatCategory.SPREADSHEET:
                synth_source = _synthesize_spreadsheet_fixture(ext, target_path, golden["xlsx"])
            elif cat == FormatCategory.PRESENTATION:
                synth_source = _synthesize_presentation_fixture(ext, target_path, golden["pptx"])
            elif cat == FormatCategory.ARCHIVE:
                synth_source = _synthesize_archive_fixture(ext, target_path, golden["txt"])
            elif cat == FormatCategory.DATA:
                synth_source = _synthesize_data_fixture(ext, target_path, golden["json"])
            elif cat == FormatCategory.FONT:
                synth_source = _synthesize_font_fixture(ext, target_path, golden.get("ttf"))
            elif cat == FormatCategory.MODEL_3D:
                synth_source = _synthesize_3d_fixture(ext, target_path, golden.get("obj"))
            elif cat == FormatCategory.DATABASE:
                synth_source = _synthesize_db_fixture(ext, target_path, golden.get("sqlite"))
            elif cat == FormatCategory.TEXT:
                synth_source = _synthesize_text_fixture(ext, target_path, golden["txt"])
            elif cat == FormatCategory.CODE:
                synth_source = _synthesize_code_fixture(ext, target_path)

            if synth_source and target_path.is_file() and target_path.stat().st_size > 0:
                rec = {
                    "ext": ext,
                    "category": cat.value,
                    "category_folder": folder_name,
                    "fixture_source": synth_source,
                    "path": str(target_path.resolve()),
                }
                counts_by_source["bootstrapped"] += 1
            else:
                rec = {
                    "ext": ext,
                    "category": cat.value,
                    "category_folder": folder_name,
                    "fixture_source": "missing",
                    "path": "",
                }
                counts_by_source["missing"] += 1

        entries.append(rec)
        manifest_map[ext] = rec

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total_extensions": len(entries),
        "seeds_dir": str(seeds_dir),
        "extra_corpus_dir": str(extra_corpus_dir) if extra_corpus_dir else None,
        "counts": counts_by_source,
        "entries": entries,
    }
    manifest_path = out_dir / "bootstrapped_manifest.json"
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return {"manifest_path": manifest_path, "payload": payload, "by_ext": manifest_map}


def load_or_scan_manifest(
    *,
    seeds_dir: Path,
    extra_corpus_dir: Path | None = None,
    out_dir: Path = Path("scripts/qa_output/converter"),
    registry: FormatRegistry | None = None,
) -> dict[str, dict[str, Any]]:
    """Load ``bootstrapped_manifest.json`` if available, overlaid with live seed/extra corpus scans."""
    reg = registry or get_default_registry()
    manifest_path = Path(out_dir) / "bootstrapped_manifest.json"
    by_ext: dict[str, dict[str, Any]] = {}

    if manifest_path.is_file():
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
            for item in raw.get("entries") or []:
                ext = str(item.get("ext") or "").strip().lower()
                if ext:
                    path_str = str(item.get("path") or "")
                    if path_str and Path(path_str).is_file():
                        by_ext[ext] = dict(item)
                    else:
                        by_ext[ext] = {
                            **item,
                            "fixture_source": "missing",
                            "path": "",
                        }
        except (OSError, ValueError, json.JSONDecodeError):
            by_ext = {}

    # Always ensure seeds_dir / extra_corpus_dir / bootstrapped_fixtures are reflected even without prior --bootstrap
    seed_hits = _scan_directory_for_fixtures(seeds_dir, reg, source_tag="seed")
    extra_hits = _scan_directory_for_fixtures(extra_corpus_dir, reg, source_tag="extra_corpus")
    boot_hits = _scan_directory_for_fixtures(Path(out_dir) / "bootstrapped_fixtures", reg, source_tag="bootstrapped:cached")

    for fmt in reg.all_formats():
        ext = fmt.ext
        _, folder_name = CATEGORY_SUITE_MAP[fmt.category]
        if ext in seed_hits:
            by_ext[ext] = {
                "ext": ext,
                "category": fmt.category.value,
                "category_folder": folder_name,
                "fixture_source": "seed",
                "path": seed_hits[ext]["path"],
            }
        elif ext in extra_hits and by_ext.get(ext, {}).get("fixture_source") != "seed":
            by_ext[ext] = {
                "ext": ext,
                "category": fmt.category.value,
                "category_folder": folder_name,
                "fixture_source": "extra_corpus",
                "path": extra_hits[ext]["path"],
            }
        elif ext not in by_ext:
            if ext in boot_hits:
                by_ext[ext] = {
                    "ext": ext,
                    "category": fmt.category.value,
                    "category_folder": folder_name,
                    "fixture_source": boot_hits[ext]["fixture_source"],
                    "path": boot_hits[ext]["path"],
                }
            else:
                by_ext[ext] = {
                    "ext": ext,
                    "category": fmt.category.value,
                    "category_folder": folder_name,
                    "fixture_source": "missing",
                    "path": "",
                }

    return by_ext


__all__ = ["load_or_scan_manifest", "run_bootstrap"]
