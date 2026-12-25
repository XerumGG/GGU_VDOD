"""Image post-processing: EXIF/GPS stripping, SVG comment removal, and ImageHandler conversion."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import re
import shutil
import struct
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

_JPEG_SOI = 0xD8
_JPEG_EOI = 0xD9
_JPEG_SOS = 0xDA
_JPEG_TEM = 0x01
_JPEG_APP1 = 0xE1
_JPEG_COM = 0xFE
_JPEG_STRIPPED_MARKERS = frozenset({_JPEG_APP1, _JPEG_COM})
_JPEG_EXIF_HEADER = b"Exif\x00\x00"
_JPEG_ORIENTATION_TAG = 0x0112


def _extract_exif_orientation(payload: bytes) -> int:
    """Return EXIF IFD0 Orientation (1..8) from an APP1 payload, or ``1`` if absent/invalid."""
    if not payload.startswith(_JPEG_EXIF_HEADER):
        return 1
    tiff = payload[len(_JPEG_EXIF_HEADER):]
    if len(tiff) < 8:
        return 1
    byte_order = tiff[:2]
    if byte_order == b"II":
        endian = "<"
    elif byte_order == b"MM":
        endian = ">"
    else:
        return 1
    magic, ifd0_offset = struct.unpack_from(f"{endian}HI", tiff, 2)
    if magic != 42 or ifd0_offset < 8 or ifd0_offset + 2 > len(tiff):
        return 1
    entry_count = struct.unpack_from(f"{endian}H", tiff, ifd0_offset)[0]
    for i in range(entry_count):
        entry_off = ifd0_offset + 2 + i * 12
        if entry_off + 12 > len(tiff):
            break
        tag, field_type, count = struct.unpack_from(f"{endian}HHI", tiff, entry_off)
        if tag == _JPEG_ORIENTATION_TAG:
            if field_type == 3 and count == 1:
                val = struct.unpack_from(f"{endian}H", tiff, entry_off + 8)[0]
                return val if 1 <= val <= 8 else 1
            return 1
    return 1


def _strip_jpeg_metadata_bytes(
    data: bytes,
    *,
    preserve_orientation: bool = False,
) -> bytes | None:
    """Strip APP1 (EXIF/XMP) and COM markers from a JPEG byte stream without re-encoding.

    Preserves APP0 (JFIF), APP2 (ICC), APP3-APP15, DQT, DHT, DRI, SOF, standalone
    markers (TEM, RST0-RST7), fill bytes on kept segments, and byte-exact SOS header
    plus entropy-coded scan data through EOI.

    Returns ``None`` if the input is not a valid/complete JPEG (or, when
    ``preserve_orientation=True``, carries a non-1 EXIF Orientation tag requiring
    pixel transposition), allowing callers to fall back safely to Pillow.
    """
    n = len(data)
    if n < 4 or data[0] != 0xFF or data[1] != _JPEG_SOI:
        return None

    chunks: list[bytes] = []
    keep_start = 0
    pos = 2

    while pos < n:
        if data[pos] != 0xFF:
            return None
        fill_start = pos
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            return None
        marker = data[pos]
        pos += 1

        # Byte stuffing (0xFF 0x00) or reserved markers without guaranteed 2-byte length
        if marker == _JPEG_TEM or 0xD0 <= marker <= 0xD7:
            continue
        if marker == _JPEG_SOI or marker == _JPEG_EOI or marker == 0xC8 or marker < 0xC0:
            return None

        if pos + 2 > n:
            return None
        seg_len = (data[pos] << 8) | data[pos + 1]
        if seg_len < 2:
            return None
        seg_end = pos + seg_len
        if seg_end > n:
            return None

        if marker == _JPEG_SOS:
            if data.rfind(b"\xff\xd9", seg_end) == -1:
                return None
            if not chunks:
                return data
            chunks.append(data[keep_start:])
            return b"".join(chunks)

        if marker in _JPEG_STRIPPED_MARKERS:
            if preserve_orientation and marker == _JPEG_APP1:
                if _extract_exif_orientation(data[pos + 2 : seg_end]) != 1:
                    return None
            if fill_start > keep_start:
                chunks.append(data[keep_start:fill_start])
            keep_start = seg_end

        pos = seg_end

    return None


def _atomic_write_bytes(dst: Path, data: bytes) -> None:
    """Atomically write *data* to *dst* via a same-directory ``.part`` file."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    part_dst = dst.with_name(f".{dst.name}.{uuid.uuid4().hex[:6]}.part")
    try:
        part_dst.write_bytes(data)
        os.replace(part_dst, dst)
        part_dst = None
    finally:
        if part_dst is not None:
            try:
                part_dst.unlink(missing_ok=True)
            except OSError:
                pass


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
    """Losslessly strip EXIF, GPS, XMP, and comment metadata from a raster/SVG image.

    For JPEG inputs without non-1 EXIF Orientation, strips APP1 (EXIF/XMP) and
    COM markers directly at the byte level without decoding or re-encoding DCT
    scan data. Falls back to Pillow for non-JPEG formats, rotated JPEGs needing
    ``exif_transpose``, or malformed byte streams.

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

    if src_ext in {"jpg", "jpeg"} and dst_ext in {"jpg", "jpeg"}:
        with src.open("rb") as fh:
            raw_bytes = b"\xff\xd8" + fh.read() if fh.read(2) == b"\xff\xd8" else None
        if raw_bytes is not None:
            stripped = _strip_jpeg_metadata_bytes(raw_bytes, preserve_orientation=True)
            if stripped is not None:
                if stripped is raw_bytes and src.resolve() == dst.resolve():
                    return dst
                _atomic_write_bytes(dst, stripped)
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
