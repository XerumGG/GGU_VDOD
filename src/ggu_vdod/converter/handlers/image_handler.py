"""Raster image handler: Tier 1 Pillow (+AVIF/APNG/QOI/JP2/CUR/RAW/ASCII/HTML/DataURI), Tier 2 ImageMagick, RPGMVP & Piskel."""

from __future__ import annotations

import base64
from functools import lru_cache
import html as html_lib
import io
import json
from pathlib import Path
import re
import struct
import subprocess
import sys
from typing import Any

from .base import (
    BaseFormatHandler,
    ConversionContext,
    ConversionEdge,
    FormatCategory,
    check_cancelled,
    has_module,
    lazy_import,
    normalize_ext,
    registry_exts,
    report_progress,
    run_cancellable_cli,
    which_binary,
)

_PILLOW_BASE_SOURCES: frozenset[str] = frozenset(
    {
        "png",
        "apng",
        "jpg",
        "jpeg",
        "webp",
        "bmp",
        "dib",
        "tiff",
        "tif",
        "ico",
        "cur",
        "gif",
        "tga",
        "ppm",
        "pgm",
        "pbm",
        "pnm",
        "pfm",
        "dds",
        "qoi",
        "pcx",
        "sgi",
        "xbm",
        "xpm",
        "icns",
        "jp2",
        "j2k",
        "jpf",
        "jpx",
        "psd",
        "ras",
        "fits",
        "blp",
        "msp",
    }
)

_PILLOW_BASE_TARGETS: frozenset[str] = frozenset(
    {
        "png",
        "apng",
        "jpg",
        "jpeg",
        "webp",
        "bmp",
        "dib",
        "tiff",
        "tif",
        "ico",
        "cur",
        "gif",
        "tga",
        "ppm",
        "pgm",
        "pbm",
        "pnm",
        "dds",
        "qoi",
        "pcx",
        "sgi",
        "xbm",
        "icns",
        "jp2",
        "j2k",
        "pdf",
        "eps",
    }
)

_PILLOW_FORMAT_MAP: dict[str, str] = {
    "png": "PNG",
    "apng": "PNG",
    "jpg": "JPEG",
    "jpeg": "JPEG",
    "webp": "WEBP",
    "bmp": "BMP",
    "dib": "DIB",
    "tiff": "TIFF",
    "tif": "TIFF",
    "ico": "ICO",
    "cur": "ICO",
    "gif": "GIF",
    "tga": "TGA",
    "ppm": "PPM",
    "pgm": "PPM",
    "pbm": "PPM",
    "pnm": "PPM",
    "qoi": "QOI",
    "dds": "DDS",
    "pcx": "PCX",
    "sgi": "SGI",
    "xbm": "XBM",
    "icns": "ICNS",
    "jp2": "JPEG2000",
    "j2k": "JPEG2000",
    "pdf": "PDF",
    "eps": "EPS",
    "heic": "HEIF",
    "heif": "HEIF",
    "avif": "AVIF",
    "jxl": "JXL",
}

_PILLOW_LOSSLESS_TARGETS: frozenset[str] = frozenset(
    {"png", "apng", "bmp", "dib", "tiff", "ico", "cur", "tga", "ppm", "pgm", "pbm", "pnm", "qoi", "icns", "sgi", "xbm"}
)

_ICO_SIZES = [(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)]
_PNG_IHDR_HEADER = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
_ASCII_RAMP = " .:-=+*#%@"

_MAGICK_LINE_RE = re.compile(r"^\s*([A-Za-z0-9_-]+)\*?\s+[A-Za-z0-9_-]*\s+([r-][w-][+-])\s+")
_MAGICK_SKIP_FORMATS: frozenset[str] = frozenset(
    {
        "pdf",
        "ps",
        "ps2",
        "ps3",
        "eps",
        "eps2",
        "eps3",
        "xps",
        "svg",
        "svgz",
        "txt",
        "text",
        "html",
        "htm",
        "json",
        "mvg",
        "mpeg",
        "mpg",
        "mp4",
        "avi",
        "mov",
        "wmv",
        "url",
        "http",
        "https",
        "ftp",
        "label",
        "caption",
        "pango",
        "vid",
        "xc",
        "null",
        "zero",
        "pattern",
        "tile",
        "gradient",
        "radial-gradient",
        "plasma",
        "canvas",
        "clip",
        "clipboard",
        "info",
        "histogram",
        "preview",
        "show",
        "win",
        "x",
    }
)


def parse_magick_formats(output: str) -> tuple[set[str], set[str]]:
    """Parse `magick -list format` output into (read_exts, write_exts)."""
    read_exts: set[str] = set()
    write_exts: set[str] = set()
    for line in (output or "").splitlines():
        match = _MAGICK_LINE_RE.match(line)
        if not match:
            continue
        fmt = match.group(1).strip().lower()
        mode = match.group(2).lower()
        if not fmt or fmt in _MAGICK_SKIP_FORMATS:
            continue
        if len(fmt) > 8 or not fmt.isalnum():
            continue
        if mode[0] == "r":
            read_exts.add(fmt)
        if mode[1] == "w":
            write_exts.add(fmt)
    return read_exts, write_exts


@lru_cache(maxsize=4)
def _probe_magick_formats_cached(magick_exe: str) -> tuple[frozenset[str], frozenset[str]]:
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        res = subprocess.run(
            [magick_exe, "-list", "format"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=6,
            creationflags=creationflags,
        )
        if res.returncode != 0:
            return frozenset(), frozenset()
        r_exts, w_exts = parse_magick_formats(res.stdout)
        return frozenset(r_exts), frozenset(w_exts)
    except Exception:
        return frozenset(), frozenset()


@lru_cache(maxsize=2)
def _detect_pillow_capabilities() -> tuple[frozenset[str], frozenset[str]]:
    """Probe Pillow native + optional plugin read/write formats once."""
    if not has_module("PIL"):
        return frozenset(), frozenset()

    from PIL import Image

    extra_read: set[str] = set()
    extra_write: set[str] = set()

    pillow_heif = lazy_import("pillow_heif")
    if pillow_heif is not None:
        try:
            pillow_heif.register_heif_opener()
            extra_read.update({"heic", "heif", "avif"})
            extra_write.update({"heic", "heif", "avif"})
        except Exception:
            pass

    if "avif" not in extra_read:
        pillow_avif = lazy_import("pillow_avif")
        if pillow_avif is not None:
            extra_read.add("avif")
            extra_write.add("avif")

    pillow_jxl = lazy_import("pillow_jxl")
    if pillow_jxl is not None:
        extra_read.add("jxl")
        extra_write.add("jxl")

    try:
        Image.init()
        open_fmts = set(Image.OPEN.keys())
        save_fmts = set(Image.SAVE.keys())
    except Exception:
        open_fmts = set()
        save_fmts = set()

    if "AVIF" in open_fmts:
        extra_read.add("avif")
    if "AVIF" in save_fmts:
        extra_write.add("avif")

    read_set = set(extra_read)
    for ext in _PILLOW_BASE_SOURCES:
        pil_name = _PILLOW_FORMAT_MAP.get(ext, ext.upper())
        if not open_fmts or pil_name in open_fmts or ext in {"png", "jpg", "jpeg", "webp", "bmp", "tiff", "tif", "ico", "gif", "cur", "apng", "ppm", "pgm", "pbm", "pnm", "tga", "qoi"}:
            read_set.add(ext)

    write_set = set(extra_write)
    for ext in _PILLOW_BASE_TARGETS:
        pil_name = _PILLOW_FORMAT_MAP.get(ext, ext.upper())
        if not save_fmts or pil_name in save_fmts or ext in {"png", "jpg", "jpeg", "webp", "bmp", "tiff", "tif", "ico", "cur", "gif", "apng", "pdf"}:
            write_set.add(ext)

    return frozenset(read_set), frozenset(write_set)


def _register_optional_pillow_plugins() -> set[str]:
    """Lazily register optional HEIF/AVIF/JXL Pillow plugins and return enabled extensions."""
    r_set, _ = _detect_pillow_capabilities()
    return {e for e in ("heic", "heif", "avif", "jxl") if e in r_set}


def _composite_onto_white(frame: Any) -> Any:
    """Flatten alpha channels onto a white RGB canvas for JPEG/BMP/PDF."""
    from PIL import Image

    if frame.mode == "RGB":
        return frame
    if frame.mode in ("RGBA", "LA") or (frame.mode == "P" and "transparency" in frame.info):
        rgba = frame.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        return bg
    return frame.convert("RGB")


def _extract_frames(img: Any) -> tuple[list[Any], list[int]]:
    from PIL import ImageOps, ImageSequence

    frames: list[Any] = []
    durations: list[int] = []
    is_animated = bool(getattr(img, "is_animated", False)) and getattr(img, "n_frames", 1) > 1
    if is_animated:
        for frame in ImageSequence.Iterator(img):
            frames.append(ImageOps.exif_transpose(frame).copy())
            durations.append(int(frame.info.get("duration", img.info.get("duration", 80)) or 80))
    else:
        frames.append(ImageOps.exif_transpose(img).copy())
        durations.append(int(img.info.get("duration", 80) or 80))
    return frames, durations


def _save_gif(frames: list[Any], durations: list[int], dst_path: Path) -> None:
    from PIL import Image

    paletted = [f.convert("RGBA").convert("P", palette=Image.Palette.ADAPTIVE, colors=255) for f in frames]
    if len(paletted) > 1:
        paletted[0].save(
            dst_path,
            format="GIF",
            save_all=True,
            append_images=paletted[1:],
            duration=durations,
            loop=0,
            optimize=True,
        )
    else:
        paletted[0].save(dst_path, format="GIF", optimize=True)


def _save_apng(frames: list[Any], durations: list[int], dst_path: Path) -> None:
    rgba_frames = [f.convert("RGBA") for f in frames]
    if len(rgba_frames) > 1:
        rgba_frames[0].save(
            dst_path,
            format="PNG",
            save_all=True,
            append_images=rgba_frames[1:],
            duration=durations,
            loop=0,
        )
    else:
        rgba_frames[0].save(dst_path, format="PNG")


def _save_cur(frame: Any, dst_path: Path, *, hotspot_x: int = 0, hotspot_y: int = 0) -> None:
    """Write a spec-valid Windows CUR file with a 32-bit BGRA BITMAPINFOHEADER DIB."""
    from PIL import Image

    rgba = frame.convert("RGBA")
    if rgba.width > 256 or rgba.height > 256:
        rgba = rgba.copy()
        rgba.thumbnail((256, 256), Image.Resampling.LANCZOS)
    w, h = max(1, rgba.width), max(1, rgba.height)
    hx = max(0, min(w - 1, int(hotspot_x)))
    hy = max(0, min(h - 1, int(hotspot_y)))

    pixels = rgba.tobytes()  # top-down RGBA
    xor_buf = bytearray(w * h * 4)
    mask_stride = ((w + 31) // 32) * 4
    and_buf = bytearray(mask_stride * h)

    # Bottom-up BGRA XOR bitmap + 1-bit AND mask
    for dst_row in range(h):
        src_row = h - 1 - dst_row
        src_row_off = src_row * w * 4
        dst_xor_off = dst_row * w * 4
        dst_and_off = dst_row * mask_stride
        for col in range(w):
            si = src_row_off + col * 4
            di = dst_xor_off + col * 4
            r, g, b, a = pixels[si], pixels[si + 1], pixels[si + 2], pixels[si + 3]
            xor_buf[di] = b
            xor_buf[di + 1] = g
            xor_buf[di + 2] = r
            xor_buf[di + 3] = a
            if a == 0:
                and_buf[dst_and_off + (col >> 3)] |= 0x80 >> (col & 7)

    dib_header = struct.pack(
        "<IIIHHIIIIII",
        40,          # biSize
        w,           # biWidth
        h * 2,       # biHeight (XOR + AND)
        1,           # biPlanes
        32,          # biBitCount
        0,           # biCompression (BI_RGB)
        len(xor_buf),  # biSizeImage
        0,           # biXPelsPerMeter
        0,           # biYPelsPerMeter
        0,           # biClrUsed
        0,           # biClrImportant
    )
    dib_bytes = dib_header + bytes(xor_buf) + bytes(and_buf)

    w_byte = 0 if w >= 256 else w
    h_byte = 0 if h >= 256 else h
    icondir = struct.pack("<HHH", 0, 2, 1)
    entry = struct.pack("<BBBBHHII", w_byte, h_byte, 0, 0, hx, hy, len(dib_bytes), 22)
    dst_path.write_bytes(icondir + entry + dib_bytes)


def _save_ico(frame: Any, dst_path: Path, *, as_cur: bool = False) -> None:
    if as_cur:
        _save_cur(frame, dst_path)
        return
    rgba = frame.convert("RGBA")
    w, h = rgba.size
    valid_sizes = [(sw, sh) for sw, sh in _ICO_SIZES if sw <= max(w, 256) and sh <= max(h, 256)]
    if not valid_sizes:
        valid_sizes = [(min(256, max(16, w)), min(256, max(16, h)))]
    buf = io.BytesIO()
    rgba.save(buf, format="ICO", sizes=valid_sizes)
    dst_path.write_bytes(buf.getvalue())


def _save_icns(frame: Any, dst_path: Path) -> None:
    from PIL import Image

    rgba = frame.convert("RGBA")
    side = max(rgba.width, rgba.height)
    target = 16
    for s in (16, 32, 64, 128, 256, 512, 1024):
        target = s
        if s >= side:
            break
    if rgba.size != (target, target):
        rgba = rgba.resize((target, target), Image.Resampling.LANCZOS)
    rgba.save(dst_path, format="ICNS")


def _save_pdf(frames: list[Any], dst_path: Path) -> None:
    rgb_pages = [_composite_onto_white(f) for f in frames]
    if len(rgb_pages) > 1:
        rgb_pages[0].save(
            dst_path,
            format="PDF",
            save_all=True,
            append_images=rgb_pages[1:],
            resolution=100.0,
        )
    else:
        rgb_pages[0].save(dst_path, format="PDF", resolution=100.0)


def _image_to_ascii_text(frame: Any, *, max_width: int = 100) -> str:
    from PIL import Image

    gray = _composite_onto_white(frame).convert("L")
    w, h = gray.size
    cols = max(1, min(max_width, w))
    rows = max(1, int(round((h / max(1, w)) * cols * 0.5)))
    resized = gray.resize((cols, rows), Image.Resampling.BILINEAR)
    px = list(resized.get_flattened_data()) if hasattr(resized, "get_flattened_data") else list(resized.getdata())
    ramp_len = len(_ASCII_RAMP) - 1
    lines: list[str] = []
    for y in range(rows):
        row_chars = [_ASCII_RAMP[(px[y * cols + x] * ramp_len) // 255] for x in range(cols)]
        lines.append("".join(row_chars))
    return "\n".join(lines) + "\n"


def _image_to_ansi_art(frame: Any, *, max_width: int = 80) -> str:
    from PIL import Image

    rgb = _composite_onto_white(frame)
    w, h = rgb.size
    cols = max(1, min(max_width, w))
    rows = max(2, int(round((h / max(1, w)) * cols)))
    if rows % 2 == 1:
        rows += 1
    resized = rgb.resize((cols, rows), Image.Resampling.BILINEAR)
    px = list(resized.get_flattened_data()) if hasattr(resized, "get_flattened_data") else list(resized.getdata())
    lines: list[str] = []
    for y in range(0, rows, 2):
        parts: list[str] = []
        for x in range(cols):
            tr, tg, tb = px[y * cols + x]
            br, bg, bb = px[(y + 1) * cols + x]
            parts.append(f"\x1b[38;2;{tr};{tg};{tb};48;2;{br};{bg};{bb}m\u2580")
        lines.append("".join(parts) + "\x1b[0m")
    return "\n".join(lines) + "\n"


def _image_to_html_embed(src_path: Path, frame: Any) -> str:
    buf = io.BytesIO()
    frame.convert("RGBA").save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    title = html_lib.escape(src_path.stem)
    return (
        f'<!DOCTYPE html>\n<html>\n<head><meta charset="utf-8"><title>{title}</title>'
        "<style>body{margin:0;display:grid;place-items:center;min-height:100vh;background:#111;}"
        "img{max-width:100%;height:auto;}</style></head>\n"
        f'<body><img alt="{title}" src="data:image/png;base64,{b64}"></body>\n</html>\n'
    )


def _image_to_datauri(frame: Any) -> str:
    buf = io.BytesIO()
    frame.convert("RGBA").save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{b64}\n"


def _convert_rpgmvp_to_png(src_path: Path, dst_path: Path) -> Path:
    """Decode RPG Maker MV/MZ `.rpgmvp` (16-byte RPGMV header + XORed PNG header) to PNG."""
    raw = src_path.read_bytes()
    if len(raw) <= 32:
        raise RuntimeError(f"Invalid RPGMVP file (too small): {src_path}")
    payload = _PNG_IHDR_HEADER + raw[32:]
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    dst_path.write_bytes(payload)
    return dst_path


def _decode_data_uri_image(data_uri: str) -> Any:
    from PIL import Image

    if "," in data_uri:
        _, b64_part = data_uri.split(",", 1)
    else:
        b64_part = data_uri
    raw = base64.b64decode(b64_part)
    return Image.open(io.BytesIO(raw)).convert("RGBA")


def _convert_piskel(src_path: Path, dst_path: Path, dst_ext: str) -> Path:
    """Extract frames from a Piskel `.piskel` JSON file to PNG or animated GIF."""
    from PIL import Image

    data = json.loads(src_path.read_text(encoding="utf-8"))
    piskel = data.get("piskel") if isinstance(data, dict) else None
    if not isinstance(piskel, dict):
        raise RuntimeError(f"Invalid .piskel JSON: {src_path}")

    width = max(1, int(piskel.get("width") or 32))
    height = max(1, int(piskel.get("height") or 32))
    fps = max(1, int(piskel.get("fps") or 12))
    duration_ms = max(20, int(1000 / fps))

    raw_layers = piskel.get("layers") or []
    parsed_layers: list[dict[str, Any]] = []
    max_frames = 1

    for entry in raw_layers:
        layer = json.loads(entry) if isinstance(entry, str) else entry
        if not isinstance(layer, dict):
            continue
        if float(layer.get("opacity", 1.0)) <= 0.0:
            continue
        parsed_layers.append(layer)
        max_frames = max(max_frames, int(layer.get("frameCount") or 1))

    if not parsed_layers:
        raise RuntimeError(f"No visible layers found in .piskel: {src_path}")

    composited_frames = [Image.new("RGBA", (width, height), (0, 0, 0, 0)) for _ in range(max_frames)]

    for layer in parsed_layers:
        chunks = layer.get("chunks") or []
        simple_frames = layer.get("frames") or []

        if chunks:
            for chunk in chunks:
                if not isinstance(chunk, dict):
                    continue
                b64 = chunk.get("base64PNG")
                if not b64:
                    continue
                sheet = _decode_data_uri_image(b64)
                layout = chunk.get("layout") or []
                cols = max(1, sheet.width // width)
                for idx, item in enumerate(layout):
                    if isinstance(item, list) and item:
                        frame_idx = int(item[0]) if isinstance(item[0], int) else idx
                    elif isinstance(item, int):
                        frame_idx = item
                    else:
                        frame_idx = idx
                    if not (0 <= frame_idx < max_frames):
                        continue
                    col = idx % cols
                    row = idx // cols
                    tile = sheet.crop((col * width, row * height, (col + 1) * width, (row + 1) * height))
                    composited_frames[frame_idx] = Image.alpha_composite(composited_frames[frame_idx], tile)
        elif simple_frames:
            for frame_idx, b64 in enumerate(simple_frames[:max_frames]):
                if not b64:
                    continue
                tile = _decode_data_uri_image(b64).resize((width, height), Image.Resampling.NEAREST)
                composited_frames[frame_idx] = Image.alpha_composite(composited_frames[frame_idx], tile)

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    if dst_ext == "gif":
        _save_gif(composited_frames, [duration_ms] * len(composited_frames), dst_path)
    else:
        composited_frames[0].save(dst_path, format="PNG")
    return dst_path


class ImageHandler(BaseFormatHandler):
    """Tier 1 Pillow (+AVIF/APNG/QOI/JP2/CUR/RAW/ASCII/HTML/DataURI), Tier 2 ImageMagick, RPGMVP & Piskel."""

    id = "image"
    priority = 15

    def is_available(self) -> bool:
        return has_module("PIL") or bool(which_binary("magick"))

    def _pillow_sets(self) -> tuple[set[str], set[str]]:
        r_set, w_set = _detect_pillow_capabilities()
        return set(r_set), set(w_set)

    def discover_edges(self, registry: Any) -> list[ConversionEdge]:
        edges: list[ConversionEdge] = []
        seen: set[tuple[str, str]] = set()
        reg_images = registry_exts(registry, FormatCategory.IMAGE)
        reg_all = registry_exts(registry)

        p_src, p_dst = self._pillow_sets()
        if reg_images:
            p_src_filtered = p_src & reg_images
            p_dst_filtered = (p_dst & reg_images) | ({e for e in ("pdf", "eps") if e in p_dst and (not reg_all or e in reg_all)})
        else:
            p_src_filtered = p_src
            p_dst_filtered = p_dst

        for src in sorted(p_src_filtered):
            for dst in sorted(p_dst_filtered):
                if src == dst:
                    continue
                seen.add((src, dst))
                edges.append(
                    ConversionEdge(
                        src=src,
                        dst=dst,
                        handler_id=self.id,
                        cost=1.0 if dst not in {"pdf", "eps"} else 1.5,
                        supports_gpu=False,
                        is_remux=False,
                        is_lossless=(src in _PILLOW_LOSSLESS_TARGETS and dst in _PILLOW_LOSSLESS_TARGETS),
                    )
                )

        # Raw pixel export + ASCII / ANSI / HTML embed / DataURI terminal exports (from Pillow sources)
        if p_src_filtered:
            for src in sorted(p_src_filtered):
                for raw_dst in ("rgb", "rgba"):
                    if (not reg_images or raw_dst in reg_images) and (src, raw_dst) not in seen and src != raw_dst:
                        seen.add((src, raw_dst))
                        edges.append(
                            ConversionEdge(
                                src=src,
                                dst=raw_dst,
                                handler_id=self.id,
                                cost=1.4,
                                is_lossless=True,
                                is_wrapper=True,
                            )
                        )
                for sink_dst, sink_cost in (("txt", 2.2), ("ans", 2.0), ("html", 1.8), ("datauri", 1.8)):
                    if (not reg_all or sink_dst in reg_all) and (src, sink_dst) not in seen:
                        seen.add((src, sink_dst))
                        edges.append(
                            ConversionEdge(
                                src=src,
                                dst=sink_dst,
                                handler_id=self.id,
                                cost=sink_cost,
                                is_wrapper=True,
                            )
                        )

        # Pure-Python retro formats (always available)
        if not reg_images or "rpgmvp" in reg_images:
            if ("rpgmvp", "png") not in seen:
                seen.add(("rpgmvp", "png"))
                edges.append(ConversionEdge(src="rpgmvp", dst="png", handler_id=self.id, cost=1.0, is_lossless=True))

        if not reg_images or "piskel" in reg_images:
            for dst in ("png", "gif"):
                if ("piskel", dst) not in seen:
                    seen.add(("piskel", dst))
                    edges.append(ConversionEdge(src="piskel", dst=dst, handler_id=self.id, cost=1.1, is_lossless=(dst == "png")))

        # Tier 2: ImageMagick CLI for formats not covered by Pillow (HDR/EXR/HEIC/JXL/XCF/KRA/RAW...)
        magick_exe = which_binary("magick")
        if magick_exe:
            m_read, m_write = _probe_magick_formats_cached(magick_exe)
            m_src = (m_read & reg_images) if reg_images else m_read
            m_dst = (m_write & reg_images) if reg_images else m_write
            for src in sorted(m_src):
                for dst in sorted(m_dst):
                    if src == dst or (src, dst) in seen:
                        continue
                    seen.add((src, dst))
                    edges.append(
                        ConversionEdge(
                            src=src,
                            dst=dst,
                            handler_id=self.id,
                            cost=3.0,
                            supports_gpu=False,
                            is_remux=False,
                        )
                    )

        return edges

    def convert(self, ctx: ConversionContext) -> Path:
        check_cancelled(ctx)
        src_ext = normalize_ext(ctx.src_ext or ctx.src_path.suffix)
        dst_ext = normalize_ext(ctx.dst_ext or ctx.dst_path.suffix)
        options = ctx.options or {}

        report_progress(ctx, 0.1)

        if src_ext == "rpgmvp":
            if dst_ext != "png":
                raise RuntimeError(f"RPGMVP only converts directly to PNG, got {dst_ext}")
            out = _convert_rpgmvp_to_png(ctx.src_path, ctx.dst_path)
            report_progress(ctx, 1.0)
            return out

        if src_ext == "piskel":
            if dst_ext not in {"png", "gif"}:
                raise RuntimeError(f"Piskel only converts directly to PNG or GIF, got {dst_ext}")
            out = _convert_piskel(ctx.src_path, ctx.dst_path, dst_ext)
            report_progress(ctx, 1.0)
            return out

        p_src, p_dst = self._pillow_sets()
        if src_ext in p_src and dst_ext in {"rgb", "rgba", "txt", "ans", "html", "datauri"}:
            return self._convert_pillow_special(ctx, dst_ext, options)

        if src_ext in p_src and dst_ext in p_dst:
            return self._convert_pillow(ctx, dst_ext, options)

        magick_exe = which_binary("magick", str(options.get("magick_path") or ""))
        if magick_exe:
            ctx.dst_path.parent.mkdir(parents=True, exist_ok=True)
            run_cancellable_cli(
                [magick_exe, str(ctx.src_path), str(ctx.dst_path)],
                cancel_event=ctx.cancel_event,
                timeout=120.0,
                error_prefix="ImageMagick failed",
                register_process=options.get("_register_process"),
                unregister_process=options.get("_unregister_process"),
            )
            report_progress(ctx, 1.0)
            return ctx.dst_path

        raise RuntimeError(f"No available image backend for {src_ext} -> {dst_ext}")

    def _convert_pillow_special(self, ctx: ConversionContext, dst_ext: str, options: dict[str, Any]) -> Path:
        from PIL import Image

        ctx.dst_path.parent.mkdir(parents=True, exist_ok=True)
        with Image.open(ctx.src_path) as img:
            frames, _ = _extract_frames(img)
        frame = frames[0]
        check_cancelled(ctx)
        report_progress(ctx, 0.5)

        if dst_ext == "rgb":
            ctx.dst_path.write_bytes(_composite_onto_white(frame).tobytes())
        elif dst_ext == "rgba":
            ctx.dst_path.write_bytes(frame.convert("RGBA").tobytes())
        elif dst_ext == "txt":
            max_w = int(options.get("ascii_width", 100) or 100)
            ctx.dst_path.write_text(_image_to_ascii_text(frame, max_width=max_w), encoding="utf-8")
        elif dst_ext == "ans":
            max_w = int(options.get("ansi_width", 80) or 80)
            ctx.dst_path.write_text(_image_to_ansi_art(frame, max_width=max_w), encoding="utf-8")
        elif dst_ext == "html":
            ctx.dst_path.write_text(_image_to_html_embed(ctx.src_path, frame), encoding="utf-8")
        elif dst_ext == "datauri":
            ctx.dst_path.write_text(_image_to_datauri(frame), encoding="utf-8")
        else:
            raise RuntimeError(f"Unsupported special image target: {dst_ext}")

        report_progress(ctx, 1.0)
        return ctx.dst_path

    def _convert_pillow(self, ctx: ConversionContext, dst_ext: str, options: dict[str, Any]) -> Path:
        from PIL import Image

        pil_fmt = _PILLOW_FORMAT_MAP.get(dst_ext)
        if not pil_fmt:
            raise RuntimeError(f"Unsupported Pillow output format: {dst_ext}")

        quality = int(options.get("image_quality", 92))
        ctx.dst_path.parent.mkdir(parents=True, exist_ok=True)

        with Image.open(ctx.src_path) as img:
            frames, durations = _extract_frames(img)

        check_cancelled(ctx)
        report_progress(ctx, 0.5)

        if dst_ext == "gif":
            _save_gif(frames, durations, ctx.dst_path)
        elif dst_ext == "apng":
            _save_apng(frames, durations, ctx.dst_path)
        elif dst_ext == "ico":
            _save_ico(frames[0], ctx.dst_path, as_cur=False)
        elif dst_ext == "cur":
            _save_cur(
                frames[0],
                ctx.dst_path,
                hotspot_x=int(options.get("hotspot_x", 0) or 0),
                hotspot_y=int(options.get("hotspot_y", 0) or 0),
            )
        elif dst_ext == "icns":
            _save_icns(frames[0], ctx.dst_path)
        elif dst_ext == "pdf":
            _save_pdf(frames, ctx.dst_path)
        elif dst_ext in {"jpg", "jpeg"}:
            _composite_onto_white(frames[0]).save(ctx.dst_path, format="JPEG", quality=quality, optimize=True)
        elif dst_ext in {"bmp", "dib", "eps"}:
            _composite_onto_white(frames[0]).save(ctx.dst_path, format=pil_fmt)
        elif dst_ext == "pbm" or dst_ext == "xbm":
            _composite_onto_white(frames[0]).convert("1").save(ctx.dst_path, format=pil_fmt)
        elif dst_ext == "pgm":
            _composite_onto_white(frames[0]).convert("L").save(ctx.dst_path, format="PPM")
        elif dst_ext in {"ppm", "pnm"}:
            _composite_onto_white(frames[0]).save(ctx.dst_path, format="PPM")
        elif dst_ext == "dds":
            frames[0].convert("RGBA").save(ctx.dst_path, format="DDS")
        elif dst_ext == "pcx":
            _composite_onto_white(frames[0]).save(ctx.dst_path, format="PCX")
        elif dst_ext in {"jp2", "j2k"}:
            frame = frames[0]
            if frame.mode not in ("RGB", "RGBA", "L"):
                frame = frame.convert("RGBA" if "A" in frame.getbands() else "RGB")
            frame.save(ctx.dst_path, format="JPEG2000")
        elif dst_ext == "webp":
            if len(frames) > 1:
                rgba_frames = [f.convert("RGBA") for f in frames]
                rgba_frames[0].save(
                    ctx.dst_path,
                    format="WEBP",
                    save_all=True,
                    append_images=rgba_frames[1:],
                    duration=durations,
                    loop=0,
                    quality=quality,
                )
            else:
                frame = frames[0]
                if frame.mode not in ("RGB", "RGBA"):
                    frame = frame.convert("RGBA" if "A" in frame.getbands() else "RGB")
                frame.save(ctx.dst_path, format="WEBP", quality=quality)
        elif dst_ext in {"heic", "heif", "avif", "jxl"}:
            frame = frames[0]
            if frame.mode not in ("RGB", "RGBA"):
                frame = frame.convert("RGBA" if "A" in frame.getbands() else "RGB")
            frame.save(ctx.dst_path, format=pil_fmt, quality=quality)
        else:
            frame = frames[0]
            if dst_ext == "png" and frame.mode == "P" and "transparency" in frame.info:
                frame = frame.convert("RGBA")
            elif frame.mode not in ("RGB", "RGBA", "L", "LA"):
                frame = frame.convert("RGBA" if "A" in frame.getbands() else "RGB")
            frame.save(ctx.dst_path, format=pil_fmt)

        report_progress(ctx, 1.0)
        return ctx.dst_path
