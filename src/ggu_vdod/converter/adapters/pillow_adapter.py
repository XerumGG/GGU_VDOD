"""Pillow raster image conversion adapter (PNG, JPG, WEBP, BMP, TIFF, ICO, GIF, PDF)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PIL import Image, ImageOps, ImageSequence

from ..graph import ConversionEdge, ConversionError, ConversionGraph, normalize_ext

_PILLOW_SOURCES = ("PNG", "JPG", "WEBP", "BMP", "TIFF", "ICO", "GIF")
_PILLOW_IMAGE_TARGETS = ("PNG", "JPG", "WEBP", "ICO", "GIF", "BMP", "TIFF")
_ICO_SIZES = [(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)]

_PILLOW_FORMATS: dict[str, str] = {
    "PNG": "PNG",
    "JPG": "JPEG",
    "WEBP": "WEBP",
    "BMP": "BMP",
    "TIFF": "TIFF",
    "ICO": "ICO",
    "GIF": "GIF",
    "PDF": "PDF",
}


def _composite_onto_white(frame: Image.Image) -> Image.Image:
    """Flatten alpha channels onto a crisp white RGB canvas for JPEG/PDF output."""
    if frame.mode == "RGB":
        return frame
    if frame.mode in ("RGBA", "LA") or (frame.mode == "P" and "transparency" in frame.info):
        rgba = frame.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        return bg
    return frame.convert("RGB")


def _extract_frames(img: Image.Image) -> tuple[list[Image.Image], list[int]]:
    frames: list[Image.Image] = []
    durations: list[int] = []
    is_animated = bool(getattr(img, "is_animated", False)) and getattr(img, "n_frames", 1) > 1
    if is_animated:
        for frame in ImageSequence.Iterator(img):
            transposed = ImageOps.exif_transpose(frame).copy()
            frames.append(transposed)
            durations.append(int(frame.info.get("duration", img.info.get("duration", 80)) or 80))
    else:
        frames.append(ImageOps.exif_transpose(img).copy())
        durations.append(int(img.info.get("duration", 80) or 80))
    return frames, durations


def _save_gif(frames: list[Image.Image], durations: list[int], dst_path: Path) -> None:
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


def _save_ico(frame: Image.Image, dst_path: Path) -> None:
    rgba = frame.convert("RGBA")
    w, h = rgba.size
    valid_sizes = [(sw, sh) for sw, sh in _ICO_SIZES if sw <= max(w, 256) and sh <= max(h, 256)]
    if not valid_sizes:
        valid_sizes = [(min(256, max(16, w)), min(256, max(16, h)))]
    rgba.save(dst_path, format="ICO", sizes=valid_sizes)


def _save_pdf(frames: list[Image.Image], dst_path: Path) -> None:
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


def _pillow_convert_handler(src_path: Path, dst_path: Path, options: dict[str, Any]) -> Path:
    dst_ext = normalize_ext(options.get("_dst_ext") or dst_path.suffix)
    pil_fmt = _PILLOW_FORMATS.get(dst_ext)
    if not pil_fmt:
        raise ConversionError(f"Unsupported Pillow output format: {dst_ext}")

    progress_cb = options.get("_progress_cb")
    quality = int(options.get("image_quality", 92))
    dst_path.parent.mkdir(parents=True, exist_ok=True)

    with Image.open(src_path) as img:
        frames, durations = _extract_frames(img)

    if progress_cb is not None:
        progress_cb(0.5)

    if dst_ext == "GIF":
        _save_gif(frames, durations, dst_path)
    elif dst_ext == "ICO":
        _save_ico(frames[0], dst_path)
    elif dst_ext == "PDF":
        _save_pdf(frames, dst_path)
    elif dst_ext == "JPG":
        rgb = _composite_onto_white(frames[0])
        rgb.save(dst_path, format="JPEG", quality=quality, optimize=True)
    elif dst_ext == "WEBP":
        if len(frames) > 1:
            rgba_frames = [f.convert("RGBA") for f in frames]
            rgba_frames[0].save(
                dst_path,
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
            frame.save(dst_path, format="WEBP", quality=quality)
    elif dst_ext == "BMP":
        _composite_onto_white(frames[0]).save(dst_path, format="BMP")
    else:
        frame = frames[0]
        if dst_ext == "PNG" and frame.mode == "P" and "transparency" in frame.info:
            frame = frame.convert("RGBA")
        elif frame.mode not in ("RGB", "RGBA", "L", "LA"):
            frame = frame.convert("RGBA" if "A" in frame.getbands() else "RGB")
        frame.save(dst_path, format=pil_fmt)

    if progress_cb is not None:
        progress_cb(1.0)
    return dst_path


def register_pillow_edges(graph: ConversionGraph) -> None:
    """Register raster image and image->PDF edges backed by Pillow."""
    lossless_exts = frozenset({"PNG", "BMP", "TIFF", "ICO"})
    for src in _PILLOW_SOURCES:
        for dst in _PILLOW_IMAGE_TARGETS:
            is_same = src == dst
            graph.add_edge(
                ConversionEdge(
                    src_ext=src,
                    dst_ext=dst,
                    cost=0.2 if is_same else 1.0,
                    engine="Pillow",
                    handler=_pillow_convert_handler,
                    is_lossless=(src in lossless_exts and dst in lossless_exts),
                )
            )
        # Image -> PDF document export
        graph.add_edge(
            ConversionEdge(
                src_ext=src,
                dst_ext="PDF",
                cost=1.1,
                engine="Pillow",
                handler=_pillow_convert_handler,
                is_lossless=False,
            )
        )


__all__ = ["register_pillow_edges"]
