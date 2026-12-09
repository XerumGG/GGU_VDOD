"""Font format handler: fontTools (TTF/OTF/WOFF/WOFF2, TTC unpack) + Pillow PNG specimen."""

from __future__ import annotations

import importlib.util
import io
from pathlib import Path
import tempfile
import zipfile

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


class FontHandler(BaseFormatHandler):
    """Converter for TTF, OTF, WOFF, WOFF2, TTC unpack, and PNG font specimen."""

    id: str = "font"
    priority: int = 50

    def is_available(self) -> bool:
        return _has_module("fontTools") or _has_module("PIL")

    def discover_edges(self, registry) -> list[ConversionEdge]:
        edges: list[ConversionEdge] = []
        has_ft = _has_module("fontTools")
        has_brotli = _has_module("brotli") or _has_module("brotlicffi")
        has_pil = _has_module("PIL")

        sfnt = list(_SFNT_FORMATS)
        if has_brotli:
            sfnt.append("woff2")

        if has_ft:
            for src in sfnt:
                for dst in sfnt:
                    if src != dst:
                        edges.append(ConversionEdge(src=src, dst=dst, handler_id=self.id, cost=1.0))
            for dst in sfnt:
                edges.append(ConversionEdge(src="ttc", dst=dst, handler_id=self.id, cost=1.1))
            edges.append(ConversionEdge(src="ttc", dst="zip", handler_id=self.id, cost=1.1))

        if has_pil:
            specimen_srcs = ["ttf", "otf", "ttc"]
            if has_ft:
                specimen_srcs.append("woff")
                if has_brotli:
                    specimen_srcs.append("woff2")
            for src in specimen_srcs:
                edges.append(ConversionEdge(src=src, dst="png", handler_id=self.id, cost=1.2))

        return edges

    def convert(self, ctx: ConversionContext) -> Path:
        src_ext = _norm(ctx.src_ext or ctx.src_path.suffix)
        dst_ext = _norm(ctx.dst_ext or ctx.dst_path.suffix)
        ctx.dst_path.parent.mkdir(parents=True, exist_ok=True)

        if dst_ext == "png":
            return self._render_specimen_png(ctx, src_ext)

        if src_ext == "ttc":
            return self._unpack_ttc(ctx, dst_ext)

        return self._convert_sfnt(ctx, dst_ext)

    def _convert_sfnt(self, ctx: ConversionContext, dst_ext: str) -> Path:
        from fontTools.ttLib import TTFont

        font = TTFont(str(ctx.src_path))
        try:
            font.flavor = _flavor_for_ext(dst_ext)
            font.save(str(ctx.dst_path))
        finally:
            font.close()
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

    def _render_specimen_png(self, ctx: ConversionContext, src_ext: str) -> Path:
        from PIL import Image, ImageDraw, ImageFont

        tmp_font: Path | None = None
        font_path = ctx.src_path
        try:
            if src_ext in ("woff", "woff2") and _has_module("fontTools"):
                from fontTools.ttLib import TTFont

                tt = TTFont(str(ctx.src_path))
                try:
                    tt.flavor = None
                    fd, tmp_name = tempfile.mkstemp(suffix=".ttf", dir=str(ctx.sandbox_dir) if ctx.sandbox_dir else None)
                    import os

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
            draw.text(
                (36, 272),
                "The quick brown fox jumps over the lazy dog.",
                fill=(24, 28, 36),
                font=f_med,
            )
            draw.text(
                (36, 336),
                "Sphinx of black quartz, judge my vow. 0123456789",
                fill=(90, 98, 110),
                font=f_small,
            )
            img.save(str(ctx.dst_path), format="PNG")
        finally:
            if tmp_font is not None:
                tmp_font.unlink(missing_ok=True)

        if ctx.progress_cb is not None:
            ctx.progress_cb(100)
        return ctx.dst_path
