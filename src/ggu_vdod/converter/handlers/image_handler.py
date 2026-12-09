"""Raster image handler: Tier 1 Pillow (+heif/avif/jxl), Tier 2 ImageMagick, plus RPGMVP and Piskel."""

from __future__ import annotations

import base64
from functools import lru_cache
import io
import json
from pathlib import Path
import re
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
    run_subprocess,
    which_binary,
)

_PILLOW_BASE_SOURCES: frozenset[str] = frozenset(
    {
        "png",
        "jpg",
        "jpeg",
        "webp",
        "bmp",
        "tiff",
        "tif",
        "ico",
        "gif",
        "tga",
        "ppm",
        "pgm",
        "pbm",
        "dds",
        "qoi",
        "pcx",
        "sgi",
        "xbm",
        "icns",
    }
)

_PILLOW_BASE_TARGETS: frozenset[str] = frozenset(
    {
        "png",
        "jpg",
        "jpeg",
        "webp",
        "bmp",
        "tiff",
        "tif",
        "ico",
        "gif",
        "tga",
        "ppm",
        "qoi",
        "icns",
        "pdf",
    }
)

_PILLOW_FORMAT_MAP: dict[str, str] = {
    "png": "PNG",
    "jpg": "JPEG",
    "jpeg": "JPEG",
    "webp": "WEBP",
    "bmp": "BMP",
    "tiff": "TIFF",
    "tif": "TIFF",
    "ico": "ICO",
    "gif": "GIF",
    "tga": "TGA",
    "ppm": "PPM",
    "qoi": "QOI",
    "icns": "ICNS",
    "pdf": "PDF",
    "heic": "HEIF",
    "heif": "HEIF",
    "avif": "AVIF",
    "jxl": "JXL",
}

_ICO_SIZES = [(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)]
_PNG_IHDR_HEADER = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"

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


def _register_optional_pillow_plugins() -> set[str]:
    """Lazily register optional HEIF/AVIF/JXL Pillow plugins and return enabled extensions."""
    extra: set[str] = set()

    pillow_heif = lazy_import("pillow_heif")
    if pillow_heif is not None:
        try:
            pillow_heif.register_heif_opener()
            extra.update({"heic", "heif", "avif"})
        except Exception:
            pass

    if "avif" not in extra:
        pillow_avif = lazy_import("pillow_avif")
        if pillow_avif is not None:
            extra.add("avif")

    pillow_jxl = lazy_import("pillow_jxl")
    if pillow_jxl is not None:
        extra.add("jxl")

    return extra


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


def _save_ico(frame: Any, dst_path: Path) -> None:
    rgba = frame.convert("RGBA")
    w, h = rgba.size
    valid_sizes = [(sw, sh) for sw, sh in _ICO_SIZES if sw <= max(w, 256) and sh <= max(h, 256)]
    if not valid_sizes:
        valid_sizes = [(min(256, max(16, w)), min(256, max(16, h)))]
    rgba.save(dst_path, format="ICO", sizes=valid_sizes)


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


def _convert_rpgmvp_to_png(src_path: Path, dst_path: Path) -> Path:
    """Decode RPG Maker MV/MZ `.rpgmvp` (16-byte RPGMV header + XORed PNG header) to PNG."""
    raw = src_path.read_bytes()
    if len(raw) <= 32:
        raise RuntimeError(f"Invalid RPGMVP file (too small): {src_path}")
    # Strip 16-byte RPGMV fake header and restore canonical 16-byte PNG+IHDR header.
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
    """Tier 1 Pillow (+heif/avif/jxl), Tier 2 ImageMagick, plus RPGMVP and Piskel."""

    id = "image"
    priority = 15

    def is_available(self) -> bool:
        return has_module("PIL") or bool(which_binary("magick"))

    def _pillow_sets(self) -> tuple[set[str], set[str]]:
        if not has_module("PIL"):
            return set(), set()
        extra = _register_optional_pillow_plugins()
        return set(_PILLOW_BASE_SOURCES) | extra, set(_PILLOW_BASE_TARGETS) | extra

    def discover_edges(self, registry: Any) -> list[ConversionEdge]:
        edges: list[ConversionEdge] = []
        seen: set[tuple[str, str]] = set()
        reg_images = registry_exts(registry, FormatCategory.IMAGE)

        p_src, p_dst = self._pillow_sets()
        if reg_images:
            p_src_filtered = p_src & reg_images
            p_dst_filtered = (p_dst & reg_images) | ({"pdf"} if "pdf" in p_dst else set())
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
                        cost=1.0 if dst != "pdf" else 1.5,
                        supports_gpu=False,
                        is_remux=False,
                    )
                )

        # Pure-Python retro formats (always available)
        if not reg_images or "rpgmvp" in reg_images:
            if ("rpgmvp", "png") not in seen:
                seen.add(("rpgmvp", "png"))
                edges.append(ConversionEdge(src="rpgmvp", dst="png", handler_id=self.id, cost=1.0))

        if not reg_images or "piskel" in reg_images:
            for dst in ("png", "gif"):
                if ("piskel", dst) not in seen:
                    seen.add(("piskel", dst))
                    edges.append(ConversionEdge(src="piskel", dst=dst, handler_id=self.id, cost=1.1))

        # Tier 2: ImageMagick CLI for formats not covered by Pillow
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
        if src_ext in p_src and dst_ext in p_dst:
            return self._convert_pillow(ctx, dst_ext, options)

        magick_exe = which_binary("magick", str(options.get("magick_path") or ""))
        if magick_exe:
            ctx.dst_path.parent.mkdir(parents=True, exist_ok=True)
            run_subprocess(
                [magick_exe, str(ctx.src_path), str(ctx.dst_path)],
                error_prefix="ImageMagick failed",
            )
            report_progress(ctx, 1.0)
            return ctx.dst_path

        raise RuntimeError(f"No available image backend for {src_ext} -> {dst_ext}")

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
        elif dst_ext == "ico":
            _save_ico(frames[0], ctx.dst_path)
        elif dst_ext == "pdf":
            _save_pdf(frames, ctx.dst_path)
        elif dst_ext in {"jpg", "jpeg"}:
            _composite_onto_white(frames[0]).save(ctx.dst_path, format="JPEG", quality=quality, optimize=True)
        elif dst_ext == "bmp":
            _composite_onto_white(frames[0]).save(ctx.dst_path, format="BMP")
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
