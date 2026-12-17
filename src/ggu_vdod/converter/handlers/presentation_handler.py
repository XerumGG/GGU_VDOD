"""Presentation format handler: pure-Python PPTX/ODP slide extraction + optional python-pptx and LibreOffice headless."""

from __future__ import annotations

import html as html_lib
import importlib.util
from pathlib import Path
import re
import shutil
import xml.etree.ElementTree as ET
import zipfile

from ggu_vdod.converter.handlers.base import BaseFormatHandler, run_cancellable_cli
from ggu_vdod.converter.models import ConversionContext, ConversionEdge


def _norm(ext: str) -> str:
    return ext.strip().lstrip(".").lower()


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def _find_soffice(custom_path: str | None = None) -> str | None:
    if custom_path:
        return str(custom_path)
    return shutil.which("soffice") or shutil.which("libreoffice")


def _extract_pptx_slides(src_path: Path) -> list[dict[str, object]]:
    """Extract slide title, body lines, and speaker notes using python-pptx or stdlib XML."""
    if _has_module("pptx"):
        from pptx import Presentation

        prs = Presentation(str(src_path))
        slides: list[dict[str, object]] = []
        for idx, slide in enumerate(prs.slides, start=1):
            title = ""
            if slide.shapes.title is not None and slide.shapes.title.has_text_frame:
                title = slide.shapes.title.text_frame.text.strip()
            lines: list[str] = []
            for shape in slide.shapes:
                if shape == slide.shapes.title:
                    continue
                if shape.has_text_frame:
                    for para in shape.text_frame.paragraphs:
                        txt = para.text.strip()
                        if txt:
                            lines.append(txt)
                elif shape.has_table:
                    for row in shape.table.rows:
                        row_txt = " | ".join(cell.text.strip() for cell in row.cells)
                        if row_txt.strip(" |"):
                            lines.append(row_txt)
            notes = ""
            if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
                notes = slide.notes_slide.notes_text_frame.text.strip()
            slides.append({"index": idx, "title": title, "lines": lines, "notes": notes})
        return slides

    # Pure-Python stdlib PPTX XML parser
    with zipfile.ZipFile(src_path, "r") as zf:
        slide_files = [
            n for n in zf.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)
        ]
        slide_files.sort(key=lambda s: int(re.search(r"(\d+)\.xml$", s).group(1)))  # type: ignore[union-attr]
        slides = []
        for idx, sfile in enumerate(slide_files, start=1):
            root = ET.fromstring(zf.read(sfile))
            para_lines: list[str] = []
            for p in root.findall(".//{*}p"):
                txt = "".join(t.text or "" for t in p.findall(".//{*}t")).strip()
                if txt:
                    para_lines.append(txt)
            title = para_lines[0] if para_lines else ""
            body = para_lines[1:] if len(para_lines) > 1 else []
            slides.append({"index": idx, "title": title, "lines": body, "notes": ""})
        return slides


def _extract_odp_slides(src_path: Path) -> list[dict[str, object]]:
    """Extract slides from an OpenDocument Presentation (.odp) using Python stdlib."""
    with zipfile.ZipFile(src_path, "r") as zf:
        if "content.xml" not in zf.namelist():
            return []
        root = ET.fromstring(zf.read("content.xml"))
    draw_ns = "urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"
    text_ns = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"
    slides: list[dict[str, object]] = []
    for idx, page in enumerate(root.findall(f".//{{{draw_ns}}}page"), start=1):
        para_lines = [
            "".join(p.itertext()).strip()
            for p in page.findall(f".//{{{text_ns}}}p")
            if "".join(p.itertext()).strip()
        ]
        title = para_lines[0] if para_lines else page.attrib.get(f"{{{draw_ns}}}name", "")
        body = para_lines[1:] if len(para_lines) > 1 else []
        slides.append({"index": idx, "title": title, "lines": body, "notes": ""})
    return slides


class PresentationHandler(BaseFormatHandler):
    """Handler for PPTX, ODP, and PPT presentations (zero-CLI stdlib extraction + optional python-pptx/LibreOffice)."""

    id: str = "presentation"
    priority: int = 50

    def is_available(self) -> bool:
        return True

    def discover_edges(self, registry) -> list[ConversionEdge]:
        edges: list[ConversionEdge] = []
        for src in ("pptx", "odp"):
            for dst in ("md", "txt", "html"):
                edges.append(ConversionEdge(src=src, dst=dst, handler_id=self.id, cost=1.2))
        if _find_soffice() is not None:
            for src in ("pptx", "odp", "ppt"):
                edges.append(ConversionEdge(src=src, dst="pdf", handler_id=self.id, cost=1.1))
                if src == "ppt":
                    edges.append(ConversionEdge(src="ppt", dst="pptx", handler_id=self.id, cost=1.2))
        return edges

    def convert(self, ctx: ConversionContext) -> Path:
        src_ext = _norm(ctx.src_ext or ctx.src_path.suffix)
        dst_ext = _norm(ctx.dst_ext or ctx.dst_path.suffix)
        ctx.dst_path.parent.mkdir(parents=True, exist_ok=True)

        if (dst_ext == "pdf" and src_ext in ("pptx", "odp", "ppt")) or (src_ext == "ppt" and dst_ext == "pptx"):
            return self._convert_soffice(ctx, dst_ext)

        if src_ext in ("pptx", "odp") and dst_ext in ("md", "txt", "html"):
            slides = _extract_pptx_slides(ctx.src_path) if src_ext == "pptx" else _extract_odp_slides(ctx.src_path)
            return self._write_slides_text(ctx, slides, dst_ext)

        raise RuntimeError(f"Unsupported presentation conversion: {src_ext} -> {dst_ext}")

    def _write_slides_text(self, ctx: ConversionContext, slides: list[dict[str, object]], dst_ext: str) -> Path:
        total = max(1, len(slides))

        if dst_ext == "txt":
            blocks: list[str] = []
            for i, s in enumerate(slides, start=1):
                if ctx.cancel_event is not None and ctx.cancel_event.is_set():
                    raise RuntimeError("Conversion cancelled")
                heading = f"Slide {s['index']}: {s['title']}" if s["title"] else f"Slide {s['index']}"
                body = "\n".join(s["lines"])  # type: ignore[arg-type]
                part = f"{heading}\n{body}".strip()
                if s["notes"]:
                    part += f"\nNotes: {s['notes']}"
                blocks.append(part)
                if ctx.progress_cb is not None:
                    ctx.progress_cb(int((i / total) * 100))
            ctx.dst_path.write_text("\n\n---\n\n".join(blocks) + "\n", encoding="utf-8")
            return ctx.dst_path

        if dst_ext == "md":
            blocks = []
            for i, s in enumerate(slides, start=1):
                if ctx.cancel_event is not None and ctx.cancel_event.is_set():
                    raise RuntimeError("Conversion cancelled")
                heading = f"## Slide {s['index']}: {s['title']}" if s["title"] else f"## Slide {s['index']}"
                bullets = "\n".join(f"- {ln}" for ln in s["lines"])  # type: ignore[attr-defined]
                part = f"{heading}\n\n{bullets}".strip()
                if s["notes"]:
                    part += f"\n\n> Notes: {s['notes']}"
                blocks.append(part)
                if ctx.progress_cb is not None:
                    ctx.progress_cb(int((i / total) * 100))
            ctx.dst_path.write_text("\n\n".join(blocks) + "\n", encoding="utf-8")
            return ctx.dst_path

        parts = [
            "<!DOCTYPE html><html><head><meta charset=\"utf-8\">",
            "<style>section.slide{border:1px solid #ddd;padding:16px;margin:12px 0;border-radius:8px}</style>",
            "</head><body>",
        ]
        for i, s in enumerate(slides, start=1):
            if ctx.cancel_event is not None and ctx.cancel_event.is_set():
                raise RuntimeError("Conversion cancelled")
            title = html_lib.escape(str(s["title"] or f"Slide {s['index']}"))
            parts.append(f'<section class="slide"><h2>{title}</h2><ul>')
            for ln in s["lines"]:  # type: ignore[attr-defined]
                parts.append(f"<li>{html_lib.escape(str(ln))}</li>")
            parts.append("</ul>")
            if s["notes"]:
                parts.append(f"<p><em>Notes: {html_lib.escape(str(s['notes']))}</em></p>")
            parts.append("</section>")
            if ctx.progress_cb is not None:
                ctx.progress_cb(int((i / total) * 100))
        parts.append("</body></html>\n")
        ctx.dst_path.write_text("\n".join(parts), encoding="utf-8")
        return ctx.dst_path

    def _convert_soffice(self, ctx: ConversionContext, dst_ext: str) -> Path:
        soffice_exe = _find_soffice(ctx.options.get("soffice_path"))
        if not soffice_exe:
            raise RuntimeError("LibreOffice (soffice) is not available")
        out_dir = ctx.dst_path.parent
        opts = ctx.options or {}
        run_cancellable_cli(
            [
                soffice_exe,
                "--headless",
                "--convert-to",
                dst_ext,
                "--outdir",
                str(out_dir),
                str(ctx.src_path),
            ],
            cancel_event=ctx.cancel_event,
            timeout=180.0,
            error_prefix="LibreOffice failed",
            register_process=opts.get("_register_process"),
            unregister_process=opts.get("_unregister_process"),
        )
        produced = out_dir / f"{ctx.src_path.stem}.{dst_ext}"
        if produced.is_file() and produced != ctx.dst_path:
            if ctx.dst_path.exists():
                ctx.dst_path.unlink()
            produced.replace(ctx.dst_path)
        if ctx.progress_cb is not None:
            ctx.progress_cb(100)
        return ctx.dst_path
