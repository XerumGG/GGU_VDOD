"""Image post-processing: EXIF/GPS stripping, SVG comment removal, and ImageHandler conversion."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import re
import shutil
import threading
import uuid

from ..core.cache_policy import get_cache_policy
from .models import (
    RAW_IMAGE_EXTENSIONS,
    normalize_image_ext,
    normalize_save_as,
)

logger = logging.getLogger(__name__)

_SVG_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_SVG_METADATA_RE = re.compile(r"<metadata\b[^>]*>.*?</metadata>", re.IGNORECASE | re.DOTALL)


def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("Image post-processing cancelled")


def strip_svg_metadata(src_path: str | Path, dst_path: str | Path | None = None) -> Path:
    """Strip XML comments and ``<metadata>`` blocks from an SVG file atomically."""
    src = Path(src_path)
    dst = Path(dst_path) if dst_path is not None else src
    dst.parent.mkdir(parents=True, exist_ok=True)

    text = src.read_text(encoding="utf-8", errors="replace")
    cleaned = _SVG_COMMENT_RE.sub("", text)
    cleaned = _SVG_METADATA_RE.sub("", cleaned)

    tmp_dir = get_cache_policy().get_temp_dir("ggu_img_svg_")
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp_file = tmp_dir / f"{dst.stem}_{uuid.uuid4().hex[:8]}.svg"
    part_dst = dst.with_name(f".{dst.name}.{uuid.uuid4().hex[:6]}.part")
    try:
        tmp_file.write_text(cleaned, encoding="utf-8")
        shutil.copyfile(tmp_file, part_dst)
        os.replace(part_dst, dst)
        part_dst = None
    finally:
        try:
            tmp_file.unlink(missing_ok=True)
        except OSError:
            pass
        if part_dst is not None:
            try:
                part_dst.unlink(missing_ok=True)
            except OSError:
                pass
    return dst


def strip_image_metadata(
    src_path: str | Path,
    dst_path: str | Path | None = None,
    *,
    quality: int = 95,
) -> Path:
    """Losslessly re-save a raster/SVG image without EXIF, GPS, XMP, or comment metadata.

    Intermediates are staged inside ``get_cache_policy().get_temp_dir()`` so
    Private Mode leaves no trace in the persistent app cache directory.
    """
    src = Path(src_path)
    dst = Path(dst_path) if dst_path is not None else src
    src_ext = normalize_image_ext(src.suffix)
    dst_ext = normalize_image_ext(dst.suffix) or src_ext

    if src_ext == "svg" and dst_ext == "svg":
        return strip_svg_metadata(src, dst)

    if src_ext in RAW_IMAGE_EXTENSIONS and dst_ext in RAW_IMAGE_EXTENSIONS:
        # Never corrupt camera RAW files by re-encoding them as RAW
        if src.resolve() != dst.resolve():
            dst.parent.mkdir(parents=True, exist_ok=True)
            part = dst.with_name(f".{dst.name}.{uuid.uuid4().hex[:6]}.part")
            shutil.copy2(src, part)
            os.replace(part, dst)
        return dst

    from PIL import Image, ImageOps, ImageSequence

    try:
        from ..converter.handlers.image_handler import _PILLOW_FORMAT_MAP, _register_optional_pillow_plugins

        _register_optional_pillow_plugins()
        pil_fmt = _PILLOW_FORMAT_MAP.get(dst_ext)
    except Exception:
        pil_fmt = None

    if not pil_fmt:
        fallback_map = {
            "jpg": "JPEG",
            "jpeg": "JPEG",
            "png": "PNG",
            "webp": "WEBP",
            "bmp": "BMP",
            "tiff": "TIFF",
            "gif": "GIF",
            "ico": "ICO",
            "avif": "AVIF",
            "heic": "HEIF",
            "heif": "HEIF",
            "jxl": "JXL",
        }
        pil_fmt = fallback_map.get(dst_ext)

    if not pil_fmt:
        raise RuntimeError(f"Unsupported format for metadata stripping: {dst_ext or src_ext}")

    dst.parent.mkdir(parents=True, exist_ok=True)
    temp_dir = get_cache_policy().get_temp_dir("ggu_img_exif_")
    temp_dir.mkdir(parents=True, exist_ok=True)
    staged_out = temp_dir / f"{dst.stem}_{uuid.uuid4().hex[:8]}.{dst_ext}"
    part_dst: Path | None = None
    try:
        with Image.open(src) as img:
            is_animated = bool(getattr(img, "is_animated", False)) and getattr(img, "n_frames", 1) > 1
            if is_animated and pil_fmt in {"GIF", "WEBP"}:
                frames: list[Image.Image] = []
                durations: list[int] = []
                for frame in ImageSequence.Iterator(img):
                    clean_frame = ImageOps.exif_transpose(frame).copy()
                    clean_frame.info.clear()
                    frames.append(clean_frame)
                    durations.append(int(frame.info.get("duration", img.info.get("duration", 80)) or 80))
                frames[0].save(
                    staged_out,
                    format=pil_fmt,
                    save_all=True,
                    append_images=frames[1:],
                    duration=durations,
                    loop=0,
                )
            else:
                # Check orientation before transposing so `quality="keep"` can work on JPEG when unrotated
                try:
                    orientation = int(img.getexif().get(0x0112, 1) or 1)
                except Exception:
                    orientation = 1

                if orientation != 1:
                    clean = ImageOps.exif_transpose(img)
                else:
                    clean = img

                if clean.mode == "P" and "transparency" in clean.info:
                    clean = clean.convert("RGBA")

                icc_profile = clean.info.get("icc_profile")

                # Strip all EXIF, GPS, XMP, and text chunks while keeping pixel data and ICC profile intact
                clean.info.clear()

                icc_kwargs = {"icc_profile": icc_profile} if isinstance(icc_profile, (bytes, bytearray)) and icc_profile else {}

                if pil_fmt == "JPEG":
                    if clean.mode not in {"RGB", "L"}:
                        if "A" in clean.getbands():
                            rgba = clean.convert("RGBA")
                            bg = Image.new("RGB", rgba.size, (255, 255, 255))
                            bg.paste(rgba, mask=rgba.split()[3])
                            clean = bg
                        else:
                            clean = clean.convert("RGB")
                    if src_ext in {"jpg", "jpeg"} and orientation == 1:
                        try:
                            clean.save(staged_out, format="JPEG", quality="keep", **icc_kwargs)
                        except (ValueError, OSError):
                            clean.save(staged_out, format="JPEG", quality=int(quality), optimize=True, **icc_kwargs)
                    else:
                        clean.save(staged_out, format="JPEG", quality=int(quality), optimize=True, **icc_kwargs)
                elif pil_fmt == "PNG":
                    clean.save(staged_out, format="PNG", optimize=True, **icc_kwargs)
                elif pil_fmt == "WEBP":
                    clean.save(staged_out, format="WEBP", lossless=True, quality=100, **icc_kwargs)
                elif pil_fmt in {"TIFF"}:
                    clean.save(staged_out, format="TIFF", compression="tiff_deflate", **icc_kwargs)
                else:
                    try:
                        clean.save(staged_out, format=pil_fmt, **icc_kwargs)
                    except TypeError:
                        clean.save(staged_out, format=pil_fmt)

        part_dst = dst.with_name(f".{dst.name}.{uuid.uuid4().hex[:6]}.part")
        shutil.copyfile(staged_out, part_dst)
        os.replace(part_dst, dst)
        part_dst = None
    finally:
        try:
            staged_out.unlink(missing_ok=True)
        except OSError:
            pass
        if part_dst is not None:
            try:
                part_dst.unlink(missing_ok=True)
            except OSError:
                pass
    return dst


def postprocess_image(
    src_path: str | Path,
    dst_path: str | Path | None = None,
    *,
    target_format: str = "original",
    strip_exif: bool = False,
    quality: int = 92,
    cancel_event: threading.Event | None = None,
) -> Path:
    """Convert image format via :class:`ImageHandler` and/or strip EXIF/GPS metadata.

    All intermediate files are placed in ``get_cache_policy().get_temp_dir()``.
    """
    _check_cancelled(cancel_event)
    src = Path(src_path)
    if not src.is_file():
        raise FileNotFoundError(f"Source image does not exist: {src}")

    src_ext = normalize_image_ext(src.suffix)
    norm_target = normalize_save_as(target_format)
    needs_convert = norm_target != "original" and norm_target != src_ext

    if dst_path is None:
        final_ext = src_ext if norm_target == "original" else norm_target
        dst = src.with_suffix(f".{final_ext}") if final_ext else src
    else:
        dst = Path(dst_path)

    if not needs_convert and not strip_exif:
        if src.resolve() != dst.resolve():
            dst.parent.mkdir(parents=True, exist_ok=True)
            part = dst.with_name(f".{dst.name}.{uuid.uuid4().hex[:6]}.part")
            shutil.copy2(src, part)
            os.replace(part, dst)
        return dst

    temp_root = get_cache_policy().get_temp_dir("ggu_img_post_")
    temp_root.mkdir(parents=True, exist_ok=True)

    if needs_convert:
        from ..converter.handlers.image_handler import ImageHandler
        from ..converter.models import ConversionContext

        _check_cancelled(cancel_event)
        handler = ImageHandler()
        staged_converted = temp_root / f"{dst.stem}_{uuid.uuid4().hex[:8]}.{norm_target}"
        ctx = ConversionContext(
            src_path=src,
            dst_path=staged_converted,
            src_ext=src_ext,
            dst_ext=norm_target,
            sandbox_dir=temp_root,
            cancel_event=cancel_event,
            options={"image_quality": int(quality)},
        )
        part_dst: Path | None = None
        try:
            handler.convert(ctx)

            _check_cancelled(cancel_event)
            if strip_exif:
                strip_image_metadata(staged_converted, dst, quality=quality)
                return dst

            dst.parent.mkdir(parents=True, exist_ok=True)
            part_dst = dst.with_name(f".{dst.name}.{uuid.uuid4().hex[:6]}.part")
            shutil.copyfile(staged_converted, part_dst)
            os.replace(part_dst, dst)
            part_dst = None
            return dst
        finally:
            try:
                staged_converted.unlink(missing_ok=True)
            except OSError:
                pass
            if part_dst is not None:
                try:
                    part_dst.unlink(missing_ok=True)
                except OSError:
                    pass

    # Same format, strip_exif=True
    _check_cancelled(cancel_event)
    return strip_image_metadata(src, dst, quality=quality)
