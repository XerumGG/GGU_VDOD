"""Regression tests for Item 6: true lossless byte-level JPEG EXIF stripping."""

from __future__ import annotations

from fractions import Fraction
import io
from pathlib import Path
import struct
import sys
import time
from unittest.mock import patch

from PIL import Image, ImageCms
import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from ggu_vdod.image_downloader.postprocess import (  # noqa: E402
    _extract_exif_orientation,
    _strip_jpeg_metadata_bytes,
    strip_image_metadata,
)


def _segment(marker: int, payload: bytes) -> bytes:
    """Build a JPEG marker segment ``FF <marker> <len> <payload>``."""
    return bytes((0xFF, marker)) + struct.pack(">H", len(payload) + 2) + payload


def _parse_pre_sos_markers(data: bytes) -> list[tuple[int, bytes]]:
    """Parse JPEG markers from SOI through SOS (returning (marker, payload) pairs)."""
    assert data[:2] == b"\xff\xd8"
    pos = 2
    n = len(data)
    markers: list[tuple[int, bytes]] = []
    while pos < n:
        assert data[pos] == 0xFF, f"Expected 0xFF at offset {pos}, got 0x{data[pos]:02X}"
        while pos < n and data[pos] == 0xFF:
            pos += 1
        marker = data[pos]
        pos += 1
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:
            markers.append((marker, b""))
            continue
        seg_len = struct.unpack_from(">H", data, pos)[0]
        payload = data[pos + 2 : pos + seg_len]
        markers.append((marker, payload))
        pos += seg_len
        if marker == 0xDA:  # SOS
            break
    return markers


def _sos_and_tail(data: bytes) -> bytes:
    """Return exact bytes from the first SOS marker through EOF."""
    assert data[:2] == b"\xff\xd8"
    pos = 2
    n = len(data)
    while pos < n:
        assert data[pos] == 0xFF
        while pos < n and data[pos] == 0xFF:
            pos += 1
        marker = data[pos]
        pos += 1
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:
            continue
        if marker == 0xDA:
            # Find start of the 0xFF 0xDA marker (excluding any preceding fill bytes)
            return data[pos - 2 :]
        seg_len = struct.unpack_from(">H", data, pos)[0]
        pos += seg_len
    raise AssertionError("SOS marker not found")


def _make_base_jpeg(width: int = 128, height: int = 96, *, orientation: int = 1, include_icc: bool = True) -> tuple[bytes, bytes]:
    """Create a real Pillow-encoded JPEG with EXIF+GPS and optional sRGB ICC profile."""
    img = Image.effect_noise((width, height), 48).convert("RGB")
    exif = Image.Exif()
    exif[0x010F] = "Leica"
    exif[0x0110] = "Q3"
    exif[0x0131] = "GGU Lossless Test"
    if orientation != 1:
        exif[0x0112] = orientation
    gps = exif.get_ifd(0x8825)
    gps[1] = "N"
    gps[2] = (Fraction(50, 1), Fraction(33, 1), Fraction(21, 1))
    gps[3] = "E"
    gps[4] = (Fraction(8, 1), Fraction(30, 1), Fraction(5, 1))
    icc = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes() if include_icc else b""
    buf = io.BytesIO()
    save_kwargs = {"format": "JPEG", "exif": exif.tobytes(), "quality": 92}
    if icc:
        save_kwargs["icc_profile"] = icc
    img.save(buf, **save_kwargs)
    return buf.getvalue(), icc


def _inject_segments_before_dqt(jpeg_bytes: bytes, extra_segments: bytes) -> bytes:
    """Insert raw marker segments immediately after SOI (+ APP0 if present)."""
    pos = 2
    if jpeg_bytes[pos : pos + 2] == b"\xff\xe0":
        seg_len = struct.unpack_from(">H", jpeg_bytes, pos + 2)[0]
        pos += 2 + seg_len
    return jpeg_bytes[:pos] + extra_segments + jpeg_bytes[pos:]


def test_jpeg_strips_app1_exif_xmp_and_com_while_preserving_app0_icc_and_scan_bytes(tmp_path):
    base_jpeg, srgb_icc = _make_base_jpeg(160, 120, include_icc=True)

    xmp_payload = (
        b"http://ns.adobe.com/xap/1.0/\x00"
        b'<x:xmpmeta xmlns:x="adobe:ns:meta/">secret author</x:xmpmeta>'
    )
    com_1 = b"Comment one: camera serial 12345"
    com_2 = b"Comment two: location note"
    app1_extra = b"Exif\x00\x00" + b"dummy-second-app1"

    # Include multiple APP1, multiple COM, 0xFF 0xFF fill padding, and standalone RST0 marker
    injected = (
        b"\xff\xff" + _segment(0xE1, xmp_payload)  # fill bytes + XMP APP1
        + _segment(0xFE, com_1)                    # COM #1
        + b"\xff\xff\xff" + _segment(0xE1, app1_extra)  # fill bytes + extra APP1
        + b"\xff\xd0"                              # standalone RST0 (no length)
        + _segment(0xFE, com_2)                    # COM #2
    )
    rich_jpeg = _inject_segments_before_dqt(base_jpeg, injected)
    orig_scan = _sos_and_tail(rich_jpeg)

    src = tmp_path / "rich.jpg"
    dst = tmp_path / "rich_clean.jpg"
    src.write_bytes(rich_jpeg)

    # Confirm fast path does not import or call Image.open at all
    with patch("PIL.Image.open", side_effect=AssertionError("Pillow must not be invoked for normal JPEG")):
        out = strip_image_metadata(src, dst)

    assert out == dst
    cleaned = dst.read_bytes()

    # Check raw markers: zero APP1 (0xE1) and zero COM (0xFE) remain
    pre_sos = _parse_pre_sos_markers(cleaned)
    marker_ids = [m for m, _ in pre_sos]
    assert 0xE1 not in marker_ids
    assert 0xFE not in marker_ids
    assert 0xE0 in marker_ids, "APP0 (JFIF) must be preserved"
    assert 0xE2 in marker_ids, "APP2 (ICC profile) must be preserved"
    assert 0xD0 in marker_ids, "Standalone RST0 marker must be preserved"

    # Verify byte-exact SOS header + entropy-coded DCT scan data through EOI
    assert _sos_and_tail(cleaned) == orig_scan
    assert cleaned.endswith(b"\xff\xd9")

    # Verify no secret metadata strings survived
    assert b"secret author" not in cleaned
    assert b"Comment one" not in cleaned
    assert b"Comment two" not in cleaned
    assert b"Leica" not in cleaned

    # Verify Pillow decodes cleanly with zero EXIF and intact ICC profile
    with Image.open(dst) as clean_img:
        assert clean_img.format == "JPEG"
        assert clean_img.size == (160, 120)
        assert len(clean_img.getexif()) == 0
        assert clean_img.getexif().get_ifd(0x8825) == {}
        assert "exif" not in clean_img.info
        assert "comment" not in clean_img.info
        assert clean_img.info.get("icc_profile") == srgb_icc


def test_jpeg_edge_cases_and_malformed_inputs(tmp_path):
    # Direct parser rejects non-JPEG, truncated, bad alignment, invalid length, missing EOI, EOI before SOS
    assert _strip_jpeg_metadata_bytes(b"") is None
    assert _strip_jpeg_metadata_bytes(b"\x89PNG\r\n\x1a\n") is None
    assert _strip_jpeg_metadata_bytes(b"\xff\xd8\xff") is None  # bare 0xFF at EOF
    assert _strip_jpeg_metadata_bytes(b"\xff\xd8\x00\x01\xff\xd9") is None  # missing 0xFF marker prefix
    assert _strip_jpeg_metadata_bytes(b"\xff\xd8\xff\x00\x00\x02\xff\xd9") is None  # 0xFF 0x00 byte stuffing
    assert _strip_jpeg_metadata_bytes(b"\xff\xd8\xff\xe1\x00") is None  # truncated length
    assert _strip_jpeg_metadata_bytes(b"\xff\xd8\xff\xe1\x00\x01") is None  # length < 2
    assert _strip_jpeg_metadata_bytes(b"\xff\xd8\xff\xe1\x00\x10abc") is None  # truncated payload
    assert _strip_jpeg_metadata_bytes(b"\xff\xd8\xff\xd9") is None  # EOI before SOS
    assert _strip_jpeg_metadata_bytes(b"\xff\xd8\xff\xda\x00\x04\x00\x00abc") is None  # SOS without EOI

    # Fill bytes and standalone TEM + RST0..RST7 markers are preserved without reading length fields
    # (tested directly on the parser since Pillow's JPEG header reader rejects TEM 0xFF01)
    standalone_markers = b"\xff\x01" + b"".join(bytes((0xFF, m)) for m in range(0xD0, 0xD8))
    minimal_valid = (
        b"\xff\xd8"
        + _segment(0xE1, b"Exif\x00\x00dropme")
        + standalone_markers
        + b"\xff\xff" + _segment(0xE2, b"ICC_PROFILE\x00kept")
        + _segment(0xDA, b"\x00\x00")
        + b"\x12\x34\xff\x00\x56\xff\xd9"
    )
    stripped = _strip_jpeg_metadata_bytes(minimal_valid)
    assert stripped is not None
    assert stripped == (
        b"\xff\xd8"
        + standalone_markers
        + b"\xff\xff" + _segment(0xE2, b"ICC_PROFILE\x00kept")
        + _segment(0xDA, b"\x00\x00")
        + b"\x12\x34\xff\x00\x56\xff\xd9"
    )

    # Already-clean JPEG returns exact same bytes object (no-op in-place write skipped)
    assert _strip_jpeg_metadata_bytes(stripped) is stripped

    # Non-JPEG formats (PNG, WebP) still use Pillow fallback cleanly
    png_src = tmp_path / "sample.png"
    png_dst = tmp_path / "sample_clean.png"
    Image.new("RGB", (24, 16), (10, 80, 160)).save(png_src, format="PNG")
    assert strip_image_metadata(png_src, png_dst) == png_dst
    with Image.open(png_dst) as im:
        assert im.format == "PNG"
        assert im.size == (24, 16)

    webp_src = tmp_path / "sample.webp"
    webp_dst = tmp_path / "sample_clean.webp"
    Image.new("RGB", (24, 16), (160, 80, 10)).save(webp_src, format="WEBP")
    assert strip_image_metadata(webp_src, webp_dst) == webp_dst
    with Image.open(webp_dst) as im:
        assert im.format == "WEBP"
        assert im.size == (24, 16)

    # PNG mislabeled with .jpg extension falls back to Pillow safely
    disguised_src = tmp_path / "actually_png.jpg"
    disguised_dst = tmp_path / "actually_png_clean.jpg"
    Image.new("RGB", (20, 14), (20, 140, 60)).save(disguised_src, format="PNG")
    assert strip_image_metadata(disguised_src, disguised_dst) == disguised_dst
    with Image.open(disguised_dst) as im:
        assert im.format == "JPEG"
        assert im.size == (20, 14)

    # Malformed JPEG raises cleanly via Pillow fallback (does not silently emit corrupt bytes)
    bad_jpg = tmp_path / "corrupt.jpg"
    bad_jpg.write_bytes(b"\xff\xd8\xff\xe1\x00\x20truncated")
    with pytest.raises(OSError):
        strip_image_metadata(bad_jpg, tmp_path / "corrupt_out.jpg")


def test_exif_orientation_extraction_and_transpose_fallback(tmp_path):
    # Little-endian & big-endian Orientation=6 APP1 payloads
    le_tiff = b"II" + struct.pack("<HIH", 42, 8, 1) + struct.pack("<HHII", 0x0112, 3, 1, 6)
    be_tiff = b"MM" + struct.pack(">HIH", 42, 8, 1) + struct.pack(">HHIH", 0x0112, 3, 1, 6) + b"\x00\x00"
    assert _extract_exif_orientation(b"Exif\x00\x00" + le_tiff) == 6
    assert _extract_exif_orientation(b"Exif\x00\x00" + be_tiff) == 6
    assert _extract_exif_orientation(b"Exif\x00\x00corrupt") == 1
    assert _extract_exif_orientation(b"http://ns.adobe.com/xap/1.0/\x00") == 1

    # Rotated JPEG (Orientation=6) preserves visual orientation via Pillow fallback and strips EXIF
    rotated_bytes, _ = _make_base_jpeg(64, 32, orientation=6, include_icc=False)
    assert _strip_jpeg_metadata_bytes(rotated_bytes, preserve_orientation=True) is None
    src = tmp_path / "rotated.jpg"
    dst = tmp_path / "rotated_clean.jpg"
    src.write_bytes(rotated_bytes)
    strip_image_metadata(src, dst)
    with Image.open(dst) as im:
        assert im.size == (32, 64)
        assert len(im.getexif()) == 0


def test_in_place_strip_leaves_no_part_files_and_skips_clean_rewrite(tmp_path):
    base_jpeg, _ = _make_base_jpeg(64, 48, include_icc=True)
    target = tmp_path / "inplace.jpg"
    target.write_bytes(base_jpeg)
    orig_scan = _sos_and_tail(base_jpeg)

    strip_image_metadata(target)
    assert not list(tmp_path.glob("*.part"))
    cleaned = target.read_bytes()
    assert _sos_and_tail(cleaned) == orig_scan
    assert 0xE1 not in [m for m, _ in _parse_pre_sos_markers(cleaned)]

    # Re-running on an already-clean JPEG is a no-op (exact same file bytes, no rewrite)
    with patch("ggu_vdod.image_downloader.postprocess._atomic_write_bytes", side_effect=AssertionError("Should not rewrite clean JPEG in place")):
        strip_image_metadata(target)


def test_benchmark_24_jpeg_strip_speed(tmp_path):
    jpg_bytes, _ = _make_base_jpeg(1920, 1080, include_icc=True)
    srcs = []
    for i in range(24):
        p = tmp_path / f"bench_{i:02d}.jpg"
        p.write_bytes(jpg_bytes)
        srcs.append(p)

    t0 = time.perf_counter()
    for i, src in enumerate(srcs):
        strip_image_metadata(src, tmp_path / f"out_{i:02d}.jpg")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    # Sanity bound: byte-level strip of 24 JPEGs must complete well under Pillow's 505-833 ms
    assert elapsed_ms < 500.0, f"Expected fast byte-level JPEG strip, got {elapsed_ms:.2f} ms"
