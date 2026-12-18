"""Font format handler: pure-Python WOFF<->TTF/OTF + Pillow PNG specimen + HTML specimen + optional fontTools."""

from __future__ import annotations

import base64
import html as html_lib
import importlib.util
import io
import os
from pathlib import Path
import struct
import tempfile
import zipfile
import zlib

from ggu_vdod.converter.handlers.base import BaseFormatHandler
from ggu_vdod.converter.models import ConversionContext, ConversionEdge

_SFNT_FORMATS = ("ttf", "otf", "woff")


def _norm(ext: str) -> str:
    return ext.strip().lstrip(".").lower()


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def _flavor_for_ext(ext: str) -> str | None:
    if ext in ("woff", "woff2"):
        return ext
    return None


def _sfnt_to_woff(sfnt_bytes: bytes) -> bytes:
    """Pure-Python SFNT (TTF/OTF) -> WOFF 1.0 converter (RFC/W3C WOFF 1.0)."""
    if len(sfnt_bytes) < 12:
        raise RuntimeError("Invalid SFNT font file (too short)")
    flavor, num_tables = struct.unpack(">4sH", sfnt_bytes[:6])
    if len(sfnt_bytes) < 12 + num_tables * 16:
        raise RuntimeError("Truncated SFNT table directory")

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
    out = bytes(header) + bytes(table_dir) + bytes(data_blob)
    if len(out) != total_woff_len:
        raise RuntimeError(f"WOFF 1.0 serialization length mismatch: {len(out)} != {total_woff_len}")
    return out


def _woff_to_sfnt(woff_bytes: bytes) -> bytes:
    """Pure-Python WOFF 1.0 -> SFNT (TTF/OTF) converter."""
    if len(woff_bytes) < 44 or woff_bytes[:4] != b"wOFF":
        raise RuntimeError("Invalid WOFF 1.0 header")
    _, flavor, _length, num_tables = struct.unpack(">4s4sIH", woff_bytes[:14])
    if len(woff_bytes) < 44 + num_tables * 20:
        raise RuntimeError("Truncated WOFF table directory")

    # Compute SFNT header searchRange / entrySelector / rangeShift
    entry_selector = 0
    max_pow2 = 1
    while max_pow2 * 2 <= max(1, num_tables):
        max_pow2 *= 2
        entry_selector += 1
    search_range = max_pow2 * 16
    range_shift = max(0, num_tables * 16 - search_range)

    sfnt_header = struct.pack(">4sHHHH", flavor, num_tables, search_range, entry_selector, range_shift)
    data_offset = 12 + num_tables * 16
    table_dir = bytearray()
    data_blob = bytearray()
    cur_offset = data_offset

    for i in range(num_tables):
        off = 44 + i * 20
        tag, offset, comp_len, orig_len, checksum = struct.unpack(">4sIIII", woff_bytes[off : off + 20])
        chunk = woff_bytes[offset : offset + comp_len]
        raw_table = zlib.decompress(chunk) if comp_len < orig_len else chunk
        table_dir.extend(struct.pack(">4sIII", tag, checksum, cur_offset, orig_len))
        data_blob.extend(raw_table)
        pad = (-len(raw_table)) & 3
        if pad:
            data_blob.extend(b"\x00" * pad)
        cur_offset += len(raw_table) + pad

    return sfnt_header + bytes(table_dir) + bytes(data_blob)


class FontHandler(BaseFormatHandler):
    """Converter for TTF, OTF, WOFF, WOFF2, TTC unpack, PNG specimen, and HTML @font-face specimen."""

    id: str = "font"
    priority: int = 50

    def is_available(self) -> bool:
        return True

    def discover_edges(self, registry) -> list[ConversionEdge]:
        edges: list[ConversionEdge] = []
        seen: set[tuple[str, str]] = set()
        has_ft = _has_module("fontTools")
        has_brotli = _has_module("brotli") or _has_module("brotlicffi")
        has_pil = _has_module("PIL")

        def _add(src: str, dst: str, cost: float, *, is_lossless: bool = False, is_wrapper: bool = False) -> None:
            if src == dst or (src, dst) in seen:
                return
            seen.add((src, dst))
            edges.append(
                ConversionEdge(
                    src=src,
                    dst=dst,
                    handler_id=self.id,
                    cost=cost,
                    is_lossless=is_lossless,
                    is_wrapper=is_wrapper,
                )
            )

        # Pure-Python WOFF 1.0 <-> SFNT (never claim TTF <-> OTF without outline converter)
        _add("ttf", "woff", 1.0, is_lossless=True)
        _add("woff", "ttf", 1.0, is_lossless=True)
        _add("otf", "woff", 1.0, is_lossless=True)

        if has_ft:
            has_cu2qu = _has_module("fontTools.cu2qu")
            if has_cu2qu:
                _add("ttf", "otf", 1.2)
                _add("woff", "otf", 1.2)
            sfnt = list(_SFNT_FORMATS)
            if has_brotli:
                sfnt.append("woff2")
                for other in ("ttf", "woff"):
                    _add("woff2", other, 1.0, is_lossless=True)
                    _add(other, "woff2", 1.0, is_lossless=True)
                _add("otf", "woff2", 1.0, is_lossless=True)
                if has_cu2qu:
                    _add("woff2", "otf", 1.2)
            for dst in sfnt:
                _add("ttc", dst, 1.1, is_lossless=True)
            _add("ttc", "zip", 1.1, is_lossless=True)

        if has_pil:
            specimen_srcs = ["ttf", "otf", "ttc", "woff"]
            if has_ft and has_brotli:
                specimen_srcs.append("woff2")
            for src in specimen_srcs:
                _add(src, "png", 1.3, is_wrapper=True)

        # HTML interactive specimen (pure Python, works for all web fonts)
        for src in ("ttf", "otf", "woff", "woff2"):
            _add(src, "html", 1.5, is_wrapper=True)

        return edges

    def convert(self, ctx: ConversionContext) -> Path:
        src_ext = _norm(ctx.src_ext or ctx.src_path.suffix)
        dst_ext = _norm(ctx.dst_ext or ctx.dst_path.suffix)
        ctx.dst_path.parent.mkdir(parents=True, exist_ok=True)

        if dst_ext == "png":
            return self._render_specimen_png(ctx, src_ext)
        if dst_ext == "html":
            return self._render_specimen_html(ctx, src_ext)
        if src_ext == "ttc":
            return self._unpack_ttc(ctx, dst_ext)
        return self._convert_sfnt(ctx, src_ext, dst_ext)

    def _convert_sfnt(self, ctx: ConversionContext, src_ext: str, dst_ext: str) -> Path:
        if _has_module("fontTools"):
            from fontTools.ttLib import TTFont

            font = TTFont(str(ctx.src_path))
            try:
                if dst_ext == "otf" and font.sfntVersion != "OTTO":
                    raise RuntimeError(
                        "TrueType-to-OTF outline conversion (glyf -> CFF) is not supported without a quadratic-to-cubic CFF builder"
                    )
                if dst_ext == "ttf" and font.sfntVersion == "OTTO":
                    raise RuntimeError(
                        "CFF/OTF-to-TTF outline conversion (CFF -> glyf) is not supported"
                    )
                font.flavor = _flavor_for_ext(dst_ext)
                font.save(str(ctx.dst_path))
            finally:
                font.close()
        else:
            raw = ctx.src_path.read_bytes()
            if src_ext in ("ttf", "otf") and dst_ext == "woff":
                ctx.dst_path.write_bytes(_sfnt_to_woff(raw))
            elif src_ext == "woff" and dst_ext in ("ttf", "otf"):
                sfnt_bytes = _woff_to_sfnt(raw)
                is_otto = sfnt_bytes[:4] == b"OTTO"
                if dst_ext == "otf" and not is_otto:
                    raise RuntimeError("fontTools is required to convert TrueType WOFF to OTF")
                if dst_ext == "ttf" and is_otto:
                    raise RuntimeError("fontTools is required to convert CFF OTF WOFF to TTF")
                ctx.dst_path.write_bytes(sfnt_bytes)
            else:
                raise RuntimeError(f"fontTools is required for {src_ext} -> {dst_ext}")

        if ctx.progress_cb is not None:
            ctx.progress_cb(100)
        return ctx.dst_path

    def _unpack_ttc(self, ctx: ConversionContext, dst_ext: str) -> Path:
        from fontTools.ttLib import TTCollection

        ttc = TTCollection(str(ctx.src_path))
        if not ttc.fonts:
            raise RuntimeError("TTC collection contains no fonts")

        if dst_ext == "zip":
            with zipfile.ZipFile(ctx.dst_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for idx, font in enumerate(ttc.fonts):
                    ext = "otf" if "CFF " in font else "ttf"
                    buf = io.BytesIO()
                    font.flavor = None
                    font.save(buf)
                    zf.writestr(f"{ctx.src_path.stem}_{idx}.{ext}", buf.getvalue())
            if ctx.progress_cb is not None:
                ctx.progress_cb(100)
            return ctx.dst_path

        font_index = int(ctx.options.get("font_index", 0))
        if font_index < 0 or font_index >= len(ttc.fonts):
            raise RuntimeError(f"font_index {font_index} out of range (0..{len(ttc.fonts) - 1})")
        font = ttc.fonts[font_index]
        font.flavor = _flavor_for_ext(dst_ext)
        font.save(str(ctx.dst_path))
        if ctx.progress_cb is not None:
            ctx.progress_cb(100)
        return ctx.dst_path

    def _render_specimen_html(self, ctx: ConversionContext, src_ext: str) -> Path:
        mime_map = {"ttf": "font/ttf", "otf": "font/otf", "woff": "font/woff", "woff2": "font/woff2"}
        fmt_map = {"ttf": "truetype", "otf": "opentype", "woff": "woff", "woff2": "woff2"}
        b64 = base64.b64encode(ctx.src_path.read_bytes()).decode("ascii")
        name = html_lib.escape(ctx.src_path.stem)
        page = (
            f'<!DOCTYPE html><html><head><meta charset="utf-8"><title>{name}</title><style>'
            f'@font-face{{font-family:"SpecimenFont";src:url("data:{mime_map.get(src_ext, "font/ttf")};base64,{b64}") format("{fmt_map.get(src_ext, "truetype")}");}}'
            'body{font-family:"SpecimenFont",sans-serif;padding:40px;line-height:1.5;color:#111;}'
            "</style></head><body>"
            f"<h1>{name}</h1>"
            "<p style='font-size:28px'>ABCDEFGHIJKLMNOPQRSTUVWXYZ<br>abcdefghijklmnopqrstuvwxyz<br>0123456789 !@#$%^&amp;*()</p>"
            "<p style='font-size:22px'>The quick brown fox jumps over the lazy dog.</p>"
            "</body></html>\n"
        )
        ctx.dst_path.write_text(page, encoding="utf-8")
        if ctx.progress_cb is not None:
            ctx.progress_cb(100)
        return ctx.dst_path

    def _render_specimen_png(self, ctx: ConversionContext, src_ext: str) -> Path:
        from PIL import Image, ImageDraw, ImageFont

        tmp_font: Path | None = None
        font_path = ctx.src_path
        try:
            if src_ext == "woff":
                fd, tmp_name = tempfile.mkstemp(suffix=".ttf", dir=str(ctx.sandbox_dir) if ctx.sandbox_dir else None)
                os.close(fd)
                tmp_font = Path(tmp_name)
                tmp_font.write_bytes(_woff_to_sfnt(ctx.src_path.read_bytes()))
                font_path = tmp_font
            elif src_ext == "woff2" and _has_module("fontTools"):
                from fontTools.ttLib import TTFont

                tt = TTFont(str(ctx.src_path))
                try:
                    tt.flavor = None
                    fd, tmp_name = tempfile.mkstemp(suffix=".ttf", dir=str(ctx.sandbox_dir) if ctx.sandbox_dir else None)
                    os.close(fd)
                    tmp_font = Path(tmp_name)
                    tt.save(str(tmp_font))
                    font_path = tmp_font
                finally:
                    tt.close()

            width, height = 1000, 420
            img = Image.new("RGB", (width, height), color=(255, 255, 255))
            draw = ImageDraw.Draw(img)

            f_title = ImageFont.truetype(str(font_path), 44)
            f_med = ImageFont.truetype(str(font_path), 28)
            f_small = ImageFont.truetype(str(font_path), 20)

            draw.text((36, 28), ctx.src_path.stem, fill=(18, 22, 28), font=f_title)
            draw.text((36, 102), "ABCDEFGHIJKLMNOPQRSTUVWXYZ", fill=(40, 48, 58), font=f_med)
            draw.text((36, 152), "abcdefghijklmnopqrstuvwxyz", fill=(40, 48, 58), font=f_med)
            draw.text((36, 202), "0123456789 !@#$%^&*()-_=+[]{}", fill=(60, 68, 78), font=f_med)
            draw.text((36, 272), "The quick brown fox jumps over the lazy dog.", fill=(24, 28, 36), font=f_med)
            draw.text((36, 336), "Sphinx of black quartz, judge my vow. 0123456789", fill=(90, 98, 110), font=f_small)
            img.save(str(ctx.dst_path), format="PNG")
        finally:
            if tmp_font is not None:
                tmp_font.unlink(missing_ok=True)

        if ctx.progress_cb is not None:
            ctx.progress_cb(100)
        return ctx.dst_path
