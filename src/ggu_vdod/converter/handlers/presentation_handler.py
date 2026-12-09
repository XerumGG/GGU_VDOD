"""Presentation format handler: python-pptx (PPTX -> MD/TXT/HTML) and LibreOffice headless (PPTX/ODP -> PDF)."""

from __future__ import annotations

import html as html_lib
import importlib.util
from pathlib import Path
import shutil
import subprocess
import sys

from ggu_vdod.converter.handlers.base import BaseFormatHandler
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
    """Extract slide title, body lines, and speaker notes using python-pptx."""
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


class PresentationHandler(BaseFormatHandler):
    """Handler for PPTX and ODP presentations."""

    id: str = "presentation"
    priority: int = 50

    def is_available(self) -> bool:
        return _has_module("pptx") or _find_soffice() is not None

    def discover_edges(self, registry) -> list[ConversionEdge]:
        edges: list[ConversionEdge] = []
        if _has_module("pptx"):
            for dst in ("md", "txt", "html"):
                edges.append(ConversionEdge(src="pptx", dst=dst, handler_id=self.id, cost=1.1))
        if _find_soffice() is not None:
            for src in ("pptx", "odp"):
                edges.append(ConversionEdge(src=src, dst="pdf", handler_id=self.id, cost=1.2))
        return edges

    def convert(self, ctx: ConversionContext) -> Path:
        src_ext = _norm(ctx.src_ext or ctx.src_path.suffix)
        dst_ext = _norm(ctx.dst_ext or ctx.dst_path.suffix)
        ctx.dst_path.parent.mkdir(parents=True, exist_ok=True)

        if dst_ext == "pdf" and src_ext in ("pptx", "odp"):
            return self._convert_soffice_pdf(ctx)

        if src_ext == "pptx" and dst_ext in ("md", "txt", "html"):
            if not _has_module("pptx"):
                raise RuntimeError("python-pptx is not installed")
            return self._convert_pptx_text(ctx, dst_ext)

        raise RuntimeError(f"Unsupported presentation conversion: {src_ext} -> {dst_ext}")

    def _convert_pptx_text(self, ctx: ConversionContext, dst_ext: str) -> Path:
        slides = _extract_pptx_slides(ctx.src_path)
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

        # html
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

    def _convert_soffice_pdf(self, ctx: ConversionContext) -> Path:
        soffice_exe = _find_soffice(ctx.options.get("soffice_path"))
        if not soffice_exe:
            raise RuntimeError("LibreOffice (soffice) is not available")
        out_dir = ctx.dst_path.parent
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        proc = subprocess.Popen(
            [
                soffice_exe,
                "--headless",
                "--convert-to",
                "pdf",
                "--outdir",
                str(out_dir),
                str(ctx.src_path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=creationflags,
        )
        stdout, stderr = proc.communicate(timeout=180.0)
        if proc.returncode != 0:
            detail = (stderr or stdout or f"exit code {proc.returncode}").strip()
            raise RuntimeError(f"LibreOffice failed: {detail}")
        produced = out_dir / f"{ctx.src_path.stem}.pdf"
        if produced.is_file() and produced != ctx.dst_path:
            if ctx.dst_path.exists():
                ctx.dst_path.unlink()
            produced.replace(ctx.dst_path)
        if ctx.progress_cb is not None:
            ctx.progress_cb(100)
        return ctx.dst_path
