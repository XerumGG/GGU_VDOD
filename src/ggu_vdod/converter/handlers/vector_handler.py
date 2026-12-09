"""Vector graphics handler: SVGZ <-> SVG, SVG -> raster (QtSvg/resvg), SVG <-> VectorDrawable (.xml), optional vtracer/potrace."""

from __future__ import annotations

import gzip
from pathlib import Path
import re
from typing import Any
import xml.etree.ElementTree as ET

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

_ANDROID_NS = "http://schemas.android.com/apk/res/android"
_SVG_NS = "http://www.w3.org/2000/svg"
_RASTER_TARGETS: tuple[str, ...] = ("png", "jpg", "webp")
_RASTER_TRACE_SOURCES: tuple[str, ...] = ("png", "jpg", "jpeg", "webp", "bmp", "gif")


def _strip_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _parse_number(val: str | None, default: float = 0.0) -> float:
    if not val:
        return default
    match = re.search(r"[-+]?\d*\.?\d+", str(val).strip())
    if not match:
        return default
    try:
        return float(match.group(0))
    except ValueError:
        return default


def _format_num(val: float) -> str:
    if abs(val - round(val)) < 1e-6:
        return str(int(round(val)))
    return f"{val:.4f}".rstrip("0").rstrip(".")


def _shape_to_path_data(elem: ET.Element) -> str | None:
    tag = _strip_ns(elem.tag).lower()
    if tag == "path":
        return elem.get("d")
    if tag == "rect":
        x = _parse_number(elem.get("x"), 0.0)
        y = _parse_number(elem.get("y"), 0.0)
        w = _parse_number(elem.get("width"), 0.0)
        h = _parse_number(elem.get("height"), 0.0)
        if w <= 0 or h <= 0:
            return None
        return (
            f"M{_format_num(x)},{_format_num(y)} "
            f"h{_format_num(w)} v{_format_num(h)} h{_format_num(-w)} Z"
        )
    if tag == "circle":
        cx = _parse_number(elem.get("cx"), 0.0)
        cy = _parse_number(elem.get("cy"), 0.0)
        r = _parse_number(elem.get("r"), 0.0)
        if r <= 0:
            return None
        return (
            f"M{_format_num(cx - r)},{_format_num(cy)} "
            f"a{_format_num(r)},{_format_num(r)} 0 1,0 {_format_num(2 * r)},0 "
            f"a{_format_num(r)},{_format_num(r)} 0 1,0 {_format_num(-2 * r)},0 Z"
        )
    if tag == "ellipse":
        cx = _parse_number(elem.get("cx"), 0.0)
        cy = _parse_number(elem.get("cy"), 0.0)
        rx = _parse_number(elem.get("rx"), 0.0)
        ry = _parse_number(elem.get("ry"), 0.0)
        if rx <= 0 or ry <= 0:
            return None
        return (
            f"M{_format_num(cx - rx)},{_format_num(cy)} "
            f"a{_format_num(rx)},{_format_num(ry)} 0 1,0 {_format_num(2 * rx)},0 "
            f"a{_format_num(rx)},{_format_num(ry)} 0 1,0 {_format_num(-2 * rx)},0 Z"
        )
    if tag == "line":
        x1 = _parse_number(elem.get("x1"), 0.0)
        y1 = _parse_number(elem.get("y1"), 0.0)
        x2 = _parse_number(elem.get("x2"), 0.0)
        y2 = _parse_number(elem.get("y2"), 0.0)
        return f"M{_format_num(x1)},{_format_num(y1)} L{_format_num(x2)},{_format_num(y2)}"
    if tag in {"polygon", "polyline"}:
        pts_raw = (elem.get("points") or "").strip()
        nums = re.findall(r"[-+]?\d*\.?\d+", pts_raw)
        if len(nums) < 4:
            return None
        cmds = [f"M{nums[0]},{nums[1]}"]
        for i in range(2, len(nums) - 1, 2):
            cmds.append(f"L{nums[i]},{nums[i + 1]}")
        if tag == "polygon":
            cmds.append("Z")
        return " ".join(cmds)
    return None


def _parse_style_attr(style: str | None) -> dict[str, str]:
    out: dict[str, str] = {}
    if not style:
        return out
    for part in style.split(";"):
        if ":" in part:
            k, v = part.split(":", 1)
            out[k.strip().lower()] = v.strip()
    return out


def svg_to_vectordrawable(svg_text: str) -> str:
    """Convert an SVG XML string into an Android VectorDrawable XML string."""
    root = ET.fromstring(svg_text)
    if _strip_ns(root.tag).lower() != "svg":
        raise RuntimeError("Input XML is not an <svg> document")

    vb = (root.get("viewBox") or "").strip()
    vb_nums = [float(x) for x in re.findall(r"[-+]?\d*\.?\d+", vb)] if vb else []
    if len(vb_nums) >= 4:
        vw, vh = vb_nums[2], vb_nums[3]
    else:
        vw = _parse_number(root.get("width"), 24.0)
        vh = _parse_number(root.get("height"), 24.0)
    w_dp = _parse_number(root.get("width"), vw or 24.0)
    h_dp = _parse_number(root.get("height"), vh or 24.0)

    ET.register_namespace("android", _ANDROID_NS)
    vec = ET.Element(
        "vector",
        {
            f"{{{_ANDROID_NS}}}width": f"{_format_num(w_dp)}dp",
            f"{{{_ANDROID_NS}}}height": f"{_format_num(h_dp)}dp",
            f"{{{_ANDROID_NS}}}viewportWidth": _format_num(vw or 24.0),
            f"{{{_ANDROID_NS}}}viewportHeight": _format_num(vh or 24.0),
        },
    )

    for elem in root.iter():
        d = _shape_to_path_data(elem)
        if not d:
            continue
        style = _parse_style_attr(elem.get("style"))
        fill = elem.get("fill") or style.get("fill")
        stroke = elem.get("stroke") or style.get("stroke")
        stroke_w = elem.get("stroke-width") or style.get("stroke-width")
        fill_alpha = elem.get("fill-opacity") or style.get("fill-opacity") or elem.get("opacity")
        stroke_alpha = elem.get("stroke-opacity") or style.get("stroke-opacity") or elem.get("opacity")

        attrs: dict[str, str] = {f"{{{_ANDROID_NS}}}pathData": d}
        if fill and fill.lower() != "none":
            attrs[f"{{{_ANDROID_NS}}}fillColor"] = "#000000" if fill.lower() == "currentcolor" else fill
        elif not stroke or stroke.lower() == "none":
            attrs[f"{{{_ANDROID_NS}}}fillColor"] = "#000000"

        if stroke and stroke.lower() != "none":
            attrs[f"{{{_ANDROID_NS}}}strokeColor"] = "#000000" if stroke.lower() == "currentcolor" else stroke
        if stroke_w:
            attrs[f"{{{_ANDROID_NS}}}strokeWidth"] = _format_num(_parse_number(stroke_w, 1.0))
        if fill_alpha:
            attrs[f"{{{_ANDROID_NS}}}fillAlpha"] = _format_num(_parse_number(fill_alpha, 1.0))
        if stroke_alpha and stroke and stroke.lower() != "none":
            attrs[f"{{{_ANDROID_NS}}}strokeAlpha"] = _format_num(_parse_number(stroke_alpha, 1.0))

        ET.SubElement(vec, "path", attrs)

    ET.indent(vec, space="  ")
    return '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(vec, encoding="unicode") + "\n"


def vectordrawable_to_svg(xml_text: str) -> str:
    """Convert an Android VectorDrawable `.xml` string into an SVG XML string."""
    root = ET.fromstring(xml_text)
    if _strip_ns(root.tag).lower() != "vector":
        raise RuntimeError("Input XML is not an Android <vector> VectorDrawable")

    def _aget(elem: ET.Element, name: str) -> str | None:
        return elem.get(f"{{{_ANDROID_NS}}}{name}") or elem.get(name)

    vw = _parse_number(_aget(root, "viewportWidth"), 24.0)
    vh = _parse_number(_aget(root, "viewportHeight"), 24.0)
    w = _parse_number(_aget(root, "width"), vw)
    h = _parse_number(_aget(root, "height"), vh)

    ET.register_namespace("", _SVG_NS)
    svg = ET.Element(
        f"{{{_SVG_NS}}}svg",
        {
            "viewBox": f"0 0 {_format_num(vw)} {_format_num(vh)}",
            "width": _format_num(w),
            "height": _format_num(h),
        },
    )

    for elem in root.iter():
        if _strip_ns(elem.tag).lower() != "path":
            continue
        d = _aget(elem, "pathData")
        if not d:
            continue
        attrs: dict[str, str] = {"d": d}
        fill = _aget(elem, "fillColor")
        stroke = _aget(elem, "strokeColor")
        stroke_w = _aget(elem, "strokeWidth")
        fill_alpha = _aget(elem, "fillAlpha")
        stroke_alpha = _aget(elem, "strokeAlpha")

        attrs["fill"] = fill if fill else "none"
        if stroke:
            attrs["stroke"] = stroke
        if stroke_w:
            attrs["stroke-width"] = _format_num(_parse_number(stroke_w, 1.0))
        if fill_alpha:
            attrs["fill-opacity"] = _format_num(_parse_number(fill_alpha, 1.0))
        if stroke_alpha:
            attrs["stroke-opacity"] = _format_num(_parse_number(stroke_alpha, 1.0))

        ET.SubElement(svg, f"{{{_SVG_NS}}}path", attrs)

    ET.indent(svg, space="  ")
    return '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(svg, encoding="unicode") + "\n"


def _render_svg_with_qt(svg_bytes: bytes, dst_path: Path, dst_ext: str, options: dict[str, Any]) -> Path:
    from PySide6.QtCore import QByteArray, Qt
    from PySide6.QtGui import QImage, QPainter
    from PySide6.QtSvg import QSvgRenderer

    renderer = QSvgRenderer(QByteArray(svg_bytes))
    if not renderer.isValid():
        raise RuntimeError("Invalid SVG input for QSvgRenderer")

    default_size = renderer.defaultSize()
    scale = float(options.get("svg_scale", 1.0) or 1.0)
    width = int(options.get("width") or max(1, round((default_size.width() or 512) * scale)))
    height = int(options.get("height") or max(1, round((default_size.height() or 512) * scale)))

    image = QImage(width, height, QImage.Format.Format_RGBA8888)
    if dst_ext in {"jpg", "jpeg"}:
        image.fill(Qt.GlobalColor.white)
    else:
        image.fill(Qt.GlobalColor.transparent)

    painter = QPainter(image)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        renderer.render(painter)
    finally:
        painter.end()

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    pil_mod = lazy_import("PIL.Image")
    if pil_mod is not None:
        buf = bytes(image.constBits())
        pil_img = pil_mod.frombytes("RGBA", (width, height), buf)
        if dst_ext in {"jpg", "jpeg"}:
            pil_img.convert("RGB").save(dst_path, format="JPEG", quality=int(options.get("image_quality", 92)))
        elif dst_ext == "webp":
            pil_img.save(dst_path, format="WEBP", quality=int(options.get("image_quality", 92)))
        else:
            pil_img.save(dst_path, format="PNG")
        return dst_path

    fmt = "JPG" if dst_ext in {"jpg", "jpeg"} else dst_ext.upper()
    if not image.save(str(dst_path), fmt):
        raise RuntimeError(f"QImage failed to save {dst_ext} output")
    return dst_path


def _render_svg_with_resvg(resvg_exe: str, svg_path: Path, dst_path: Path, dst_ext: str, options: dict[str, Any]) -> Path:
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    if dst_ext == "png":
        run_subprocess([resvg_exe, str(svg_path), str(dst_path)], error_prefix="resvg failed")
        return dst_path

    pil_mod = lazy_import("PIL.Image")
    if pil_mod is None:
        raise RuntimeError(f"Pillow is required to convert resvg PNG output to {dst_ext}")

    tmp_png = dst_path.with_suffix(".resvg_tmp.png")
    try:
        run_subprocess([resvg_exe, str(svg_path), str(tmp_png)], error_prefix="resvg failed")
        with pil_mod.open(tmp_png) as img:
            if dst_ext in {"jpg", "jpeg"}:
                rgba = img.convert("RGBA")
                bg = pil_mod.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[3])
                bg.save(dst_path, format="JPEG", quality=int(options.get("image_quality", 92)))
            else:
                img.save(dst_path, format=dst_ext.upper(), quality=int(options.get("image_quality", 92)))
    finally:
        tmp_png.unlink(missing_ok=True)
    return dst_path


def _trace_raster_to_svg(src_path: Path, dst_path: Path, sandbox_dir: Path) -> Path:
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    vtracer_mod = lazy_import("vtracer")
    if vtracer_mod is not None:
        vtracer_mod.convert_image_to_svg_py(str(src_path), str(dst_path))
        return dst_path

    vtracer_exe = which_binary("vtracer")
    if vtracer_exe:
        run_subprocess([vtracer_exe, "--input", str(src_path), "--output", str(dst_path)], error_prefix="vtracer failed")
        return dst_path

    potrace_exe = which_binary("potrace")
    if potrace_exe:
        pil_mod = lazy_import("PIL.Image")
        if pil_mod is None:
            raise RuntimeError("Pillow is required to prepare BMP input for potrace")
        sandbox_dir.mkdir(parents=True, exist_ok=True)
        tmp_bmp = sandbox_dir / f"{src_path.stem}_potrace.bmp"
        try:
            with pil_mod.open(src_path) as img:
                img.convert("L").save(tmp_bmp, format="BMP")
            run_subprocess([potrace_exe, "-s", "-o", str(dst_path), str(tmp_bmp)], error_prefix="potrace failed")
        finally:
            tmp_bmp.unlink(missing_ok=True)
        return dst_path

    raise RuntimeError("Neither vtracer nor potrace is available for raster -> SVG tracing")


class VectorHandler(BaseFormatHandler):
    """Vector handler for SVG/SVGZ, QtSvg/resvg rasterization, VectorDrawable XML, and vtracer/potrace."""

    id = "vector"
    priority = 20

    def is_available(self) -> bool:
        # SVGZ <-> SVG and SVG <-> VectorDrawable XML are pure-Python stdlib.
        return True

    def discover_edges(self, registry: Any) -> list[ConversionEdge]:
        edges: list[ConversionEdge] = []
        reg_all = registry_exts(registry)

        def _has(ext: str) -> bool:
            return not reg_all or ext in reg_all

        # 1. SVGZ <-> SVG (always available via stdlib gzip)
        if _has("svg") and _has("svgz"):
            edges.append(ConversionEdge(src="svg", dst="svgz", handler_id=self.id, cost=1.0))
            edges.append(ConversionEdge(src="svgz", dst="svg", handler_id=self.id, cost=1.0))

        # 2. SVG <-> Android VectorDrawable (.xml)
        if _has("svg") and _has("xml"):
            edges.append(ConversionEdge(src="svg", dst="xml", handler_id=self.id, cost=1.5))
            edges.append(ConversionEdge(src="xml", dst="svg", handler_id=self.id, cost=1.5))

        # 3. SVG -> PNG/JPG/WEBP via PySide6 QSvgRenderer or resvg
        has_svg_render = has_module("PySide6.QtSvg") or bool(which_binary("resvg"))
        if has_svg_render and _has("svg"):
            for dst in _RASTER_TARGETS:
                if _has(dst):
                    edges.append(ConversionEdge(src="svg", dst=dst, handler_id=self.id, cost=1.3))

        # 4. Optional vtracer / potrace raster -> SVG
        has_tracer = has_module("vtracer") or bool(which_binary("vtracer")) or bool(which_binary("potrace"))
        if has_tracer and _has("svg"):
            reg_img = registry_exts(registry, FormatCategory.IMAGE)
            for src in _RASTER_TRACE_SOURCES:
                if (not reg_img and _has(src)) or src in reg_img:
                    edges.append(ConversionEdge(src=src, dst="svg", handler_id=self.id, cost=2.8))

        return edges

    def convert(self, ctx: ConversionContext) -> Path:
        check_cancelled(ctx)
        src_ext = normalize_ext(ctx.src_ext or ctx.src_path.suffix)
        dst_ext = normalize_ext(ctx.dst_ext or ctx.dst_path.suffix)
        options = ctx.options or {}

        report_progress(ctx, 0.1)
        ctx.dst_path.parent.mkdir(parents=True, exist_ok=True)

        # SVG <-> SVGZ
        if src_ext == "svg" and dst_ext == "svgz":
            compressed = gzip.compress(ctx.src_path.read_bytes(), compresslevel=6)
            ctx.dst_path.write_bytes(compressed)
            report_progress(ctx, 1.0)
            return ctx.dst_path

        if src_ext == "svgz" and dst_ext == "svg":
            ctx.dst_path.write_bytes(gzip.decompress(ctx.src_path.read_bytes()))
            report_progress(ctx, 1.0)
            return ctx.dst_path

        # SVG <-> Android VectorDrawable XML
        if src_ext == "svg" and dst_ext == "xml":
            svg_text = ctx.src_path.read_text(encoding="utf-8")
            ctx.dst_path.write_text(svg_to_vectordrawable(svg_text), encoding="utf-8")
            report_progress(ctx, 1.0)
            return ctx.dst_path

        if src_ext == "xml" and dst_ext == "svg":
            xml_text = ctx.src_path.read_text(encoding="utf-8")
            ctx.dst_path.write_text(vectordrawable_to_svg(xml_text), encoding="utf-8")
            report_progress(ctx, 1.0)
            return ctx.dst_path

        # SVG / SVGZ -> Raster (PNG/JPG/WEBP)
        if src_ext in {"svg", "svgz"} and dst_ext in _RASTER_TARGETS:
            svg_bytes = (
                gzip.decompress(ctx.src_path.read_bytes()) if src_ext == "svgz" else ctx.src_path.read_bytes()
            )
            if has_module("PySide6.QtSvg"):
                out = _render_svg_with_qt(svg_bytes, ctx.dst_path, dst_ext, options)
                report_progress(ctx, 1.0)
                return out
            resvg_exe = which_binary("resvg", str(options.get("resvg_path") or ""))
            if resvg_exe:
                sandbox = ctx.sandbox_dir or ctx.dst_path.parent
                tmp_svg = sandbox / f"{ctx.src_path.stem}_resvg.svg"
                try:
                    if src_ext == "svgz":
                        sandbox.mkdir(parents=True, exist_ok=True)
                        tmp_svg.write_bytes(svg_bytes)
                        svg_input = tmp_svg
                    else:
                        svg_input = ctx.src_path
                    out = _render_svg_with_resvg(resvg_exe, svg_input, ctx.dst_path, dst_ext, options)
                    report_progress(ctx, 1.0)
                    return out
                finally:
                    tmp_svg.unlink(missing_ok=True)
            raise RuntimeError("Neither PySide6.QtSvg nor resvg is available for SVG rasterization")

        # Raster -> SVG
        if dst_ext == "svg" and src_ext in _RASTER_TRACE_SOURCES:
            sandbox = ctx.sandbox_dir or ctx.dst_path.parent
            out = _trace_raster_to_svg(ctx.src_path, ctx.dst_path, sandbox)
            report_progress(ctx, 1.0)
            return out

        raise RuntimeError(f"Unsupported vector conversion: {src_ext} -> {dst_ext}")
