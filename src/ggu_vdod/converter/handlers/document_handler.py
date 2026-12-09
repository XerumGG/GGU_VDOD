"""Document format handler: PyMuPDF, Pandoc (dynamic), Typst, and zero-CLI fallbacks."""

from __future__ import annotations

from functools import lru_cache
import html as html_lib
from html.parser import HTMLParser
import importlib.util
from pathlib import Path
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile

from ggu_vdod.converter.handlers.base import BaseFormatHandler
from ggu_vdod.converter.models import ConversionContext, ConversionEdge

_PYMUPDF_INPUTS = ("pdf", "xps", "epub", "mobi", "fb2", "cbz", "svg", "hwpx", "pclm", "xhtml")
_PYMUPDF_OUTPUTS = ("pdf", "png", "jpg", "svg", "txt", "html")

_PANDOC_FORMAT_TO_EXT: dict[str, str] = {
    "asciidoc": "adoc",
    "commonmark": "md",
    "commonmark_x": "md",
    "context": "tex",
    "docbook": "xml",
    "docx": "docx",
    "dokuwiki": "txt",
    "epub": "epub",
    "epub2": "epub",
    "epub3": "epub",
    "fb2": "fb2",
    "gfm": "md",
    "haddock": "txt",
    "html": "html",
    "html4": "html",
    "html5": "html",
    "icml": "icml",
    "ipynb": "ipynb",
    "jira": "txt",
    "json": "json",
    "latex": "tex",
    "man": "man",
    "markdown": "md",
    "markdown_mmd": "md",
    "markdown_phpextra": "md",
    "markdown_strict": "md",
    "mediawiki": "wiki",
    "ms": "ms",
    "muse": "muse",
    "native": "hs",
    "odt": "odt",
    "opml": "opml",
    "org": "org",
    "plain": "txt",
    "pptx": "pptx",
    "rst": "rst",
    "rtf": "rtf",
    "texinfo": "texi",
    "textile": "textile",
    "typst": "typ",
    "xwiki": "wiki",
    "zimwiki": "txt",
}

_FALLBACK_TEXT_DOC_EXTS = ("docx", "md", "html", "txt")


def _norm(ext: str) -> str:
    return ext.strip().lstrip(".").lower()


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def _run_cli(cmd: list[str], cancel_event=None, timeout: float = 120.0) -> subprocess.CompletedProcess[str]:
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=creationflags,
    )
    try:
        if cancel_event is not None and cancel_event.is_set():
            proc.terminate()
            raise RuntimeError("Conversion cancelled")
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise RuntimeError(f"Command timed out: {' '.join(cmd)}")
    if proc.returncode != 0:
        detail = (stderr or stdout or f"exit code {proc.returncode}").strip()
        raise RuntimeError(f"Command failed ({cmd[0]}): {detail}")
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


@lru_cache(maxsize=4)
def _probe_pandoc(pandoc_exe: str) -> tuple[frozenset[str], frozenset[str]]:
    """Probe pandoc input and output formats dynamically."""
    try:
        in_res = _run_cli([pandoc_exe, "--list-input-formats"], timeout=10.0)
        out_res = _run_cli([pandoc_exe, "--list-output-formats"], timeout=10.0)
    except Exception:
        return frozenset(), frozenset()

    inputs = frozenset(
        _PANDOC_FORMAT_TO_EXT[line.strip()]
        for line in in_res.stdout.splitlines()
        if line.strip() in _PANDOC_FORMAT_TO_EXT
    )
    outputs = frozenset(
        _PANDOC_FORMAT_TO_EXT[line.strip()]
        for line in out_res.stdout.splitlines()
        if line.strip() in _PANDOC_FORMAT_TO_EXT
    )
    return inputs, outputs


class _HTMLTextExtractor(HTMLParser):
    """Extract clean readable text or Markdown from HTML."""

    _BLOCK_TAGS = frozenset(
        {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "blockquote"}
    )
    _SKIP_TAGS = frozenset({"script", "style", "noscript", "head"})

    def __init__(self, as_markdown: bool = False) -> None:
        super().__init__(convert_charrefs=True)
        self._as_markdown = as_markdown
        self._skip_depth = 0
        self._parts: list[str] = []
        self._in_link_href: str | None = None
        self._link_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if self._as_markdown:
            if t in ("h1", "h2", "h3", "h4", "h5", "h6"):
                self._parts.append(f"\n{'#' * int(t[1])} ")
            elif t == "li":
                self._parts.append("\n- ")
            elif t in ("strong", "b"):
                self._parts.append("**")
            elif t in ("em", "i"):
                self._parts.append("*")
            elif t == "code":
                self._parts.append("`")
            elif t == "a":
                attr_map = dict(attrs)
                self._in_link_href = attr_map.get("href") or ""
                self._link_text = []
            elif t in self._BLOCK_TAGS:
                self._parts.append("\n")
        elif t in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if self._as_markdown:
            if t in ("strong", "b"):
                self._parts.append("**")
            elif t in ("em", "i"):
                self._parts.append("*")
            elif t == "code":
                self._parts.append("`")
            elif t == "a" and self._in_link_href is not None:
                label = "".join(self._link_text).strip() or self._in_link_href
                self._parts.append(f"[{label}]({self._in_link_href})")
                self._in_link_href = None
                self._link_text = []
            elif t in self._BLOCK_TAGS:
                self._parts.append("\n")
        elif t in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._as_markdown and self._in_link_href is not None:
            self._link_text.append(data)
        else:
            self._parts.append(data)

    def get_output(self) -> str:
        raw = "".join(self._parts)
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in raw.splitlines()]
        out: list[str] = []
        prev_blank = False
        for ln in lines:
            if not ln:
                if not prev_blank and out:
                    out.append("")
                prev_blank = True
            else:
                out.append(ln)
                prev_blank = False
        return "\n".join(out).strip() + "\n"


def _simple_md_to_html(md_text: str) -> str:
    """Pure-Python Markdown to HTML fallback when python-markdown is unavailable."""
    lines = md_text.splitlines()
    html_parts: list[str] = ["<!DOCTYPE html><html><head><meta charset=\"utf-8\"></head><body>"]
    in_code = False
    in_list = False

    def _inline(text: str) -> str:
        escaped = html_lib.escape(text)
        escaped = re.sub(r"`([^`]+)`", r"<code>\1</code>", escaped)
        escaped = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escaped)
        escaped = re.sub(r"\*([^*]+)\*", r"<em>\1</em>", escaped)
        escaped = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r'<a href="\2">\1</a>', escaped)
        return escaped

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            if in_list:
                html_parts.append("</ul>")
                in_list = False
            if in_code:
                html_parts.append("</code></pre>")
                in_code = False
            else:
                html_parts.append("<pre><code>")
                in_code = True
            continue
        if in_code:
            html_parts.append(html_lib.escape(line))
            continue
        if not stripped:
            if in_list:
                html_parts.append("</ul>")
                in_list = False
            continue
        heading = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if heading:
            if in_list:
                html_parts.append("</ul>")
                in_list = False
            lvl = len(heading.group(1))
            html_parts.append(f"<h{lvl}>{_inline(heading.group(2))}</h{lvl}>")
            continue
        if re.match(r"^[-*+]\s+", stripped):
            if not in_list:
                html_parts.append("<ul>")
                in_list = True
            item = re.sub(r"^[-*+]\s+", "", stripped)
            html_parts.append(f"<li>{_inline(item)}</li>")
            continue
        if in_list:
            html_parts.append("</ul>")
            in_list = False
        html_parts.append(f"<p>{_inline(stripped)}</p>")

    if in_list:
        html_parts.append("</ul>")
    if in_code:
        html_parts.append("</code></pre>")
    html_parts.append("</body></html>\n")
    return "\n".join(html_parts)


def _read_docx_paragraphs(src_path: Path) -> list[tuple[int, str]]:
    """Read (heading_level_or_0, text) pairs from DOCX via python-docx or stdlib XML."""
    try:
        import docx

        doc = docx.Document(str(src_path))
        result: list[tuple[int, str]] = []
        for para in doc.paragraphs:
            text = para.text.strip()
            if not text:
                continue
            style_name = (para.style.name or "") if para.style else ""
            lvl = 0
            if style_name.lower().startswith("heading"):
                m = re.search(r"(\d+)", style_name)
                lvl = min(6, int(m.group(1))) if m else 1
            result.append((lvl, text))
        return result
    except ImportError:
        pass

    with zipfile.ZipFile(src_path, "r") as zf:
        if "word/document.xml" not in zf.namelist():
            raise RuntimeError("Invalid DOCX: missing word/document.xml")
        xml_bytes = zf.read("word/document.xml")

    root = ET.fromstring(xml_bytes)
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    result = []
    for p in root.findall(".//w:body/w:p", ns):
        texts = [t.text for t in p.findall(".//w:t", ns) if t.text]
        joined = "".join(texts).strip()
        if not joined:
            continue
        pstyle = p.find("./w:pPr/w:pStyle", ns)
        lvl = 0
        if pstyle is not None:
            val = pstyle.attrib.get(f"{{{ns['w']}}}val", "")
            if "heading" in val.lower():
                m = re.search(r"(\d+)", val)
                lvl = min(6, int(m.group(1))) if m else 1
        result.append((lvl, joined))
    return result


def _write_docx_from_lines(dst_path: Path, lines: list[tuple[int, str]]) -> None:
    """Write a valid DOCX from (heading_level_or_0, text) pairs via python-docx or stdlib."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        import docx

        doc = docx.Document()
        for lvl, text in lines:
            if lvl > 0:
                doc.add_heading(text, level=min(lvl, 6))
            else:
                doc.add_paragraph(text)
        doc.save(str(dst_path))
        return
    except ImportError:
        pass

    body_xml_parts: list[str] = []
    for lvl, text in lines:
        escaped = html_lib.escape(text)
        if lvl > 0:
            body_xml_parts.append(
                f'<w:p><w:pPr><w:pStyle w:val="Heading{min(lvl, 6)}"/></w:pPr>'
                f'<w:r><w:t xml:space="preserve">{escaped}</w:t></w:r></w:p>'
            )
        else:
            body_xml_parts.append(
                f'<w:p><w:r><w:t xml:space="preserve">{escaped}</w:t></w:r></w:p>'
            )

    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="word/document.xml"/>'
        "</Relationships>"
    )
    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{''.join(body_xml_parts)}<w:sectPr/></w:body></w:document>"
    )
    with zipfile.ZipFile(dst_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("word/document.xml", document_xml)


class DocumentHandler(BaseFormatHandler):
    """Handler for documents using PyMuPDF, Pandoc, Typst, and zero-CLI fallbacks."""

    id: str = "document"
    priority: int = 50

    def is_available(self) -> bool:
        return True  # Zero-CLI fallback is always available.

    def discover_edges(self, registry) -> list[ConversionEdge]:
        edges: list[ConversionEdge] = []
        seen: set[tuple[str, str]] = set()

        def _add(src: str, dst: str, cost: float) -> None:
            if src == dst or (src, dst) in seen:
                return
            seen.add((src, dst))
            edges.append(ConversionEdge(src=src, dst=dst, handler_id=self.id, cost=cost))

        if _has_module("fitz"):
            for src in _PYMUPDF_INPUTS:
                for dst in _PYMUPDF_OUTPUTS:
                    _add(src, dst, 1.0 if dst == "pdf" else 1.3)

        pandoc_exe = shutil.which("pandoc")
        if pandoc_exe:
            in_fmts, out_fmts = _probe_pandoc(pandoc_exe)
            for src in sorted(in_fmts):
                for dst in sorted(out_fmts):
                    _add(src, dst, 1.1)

        if shutil.which("typst"):
            for dst in ("pdf", "png", "svg"):
                _add("typ", dst, 1.0)

        for src in _FALLBACK_TEXT_DOC_EXTS:
            for dst in _FALLBACK_TEXT_DOC_EXTS:
                _add(src, dst, 1.4)

        return edges

    def convert(self, ctx: ConversionContext) -> Path:
        src_ext = _norm(ctx.src_ext or ctx.src_path.suffix)
        dst_ext = _norm(ctx.dst_ext or ctx.dst_path.suffix)
        ctx.dst_path.parent.mkdir(parents=True, exist_ok=True)

        if src_ext in _FALLBACK_TEXT_DOC_EXTS and dst_ext in _FALLBACK_TEXT_DOC_EXTS:
            pandoc_exe = ctx.options.get("pandoc_path") or shutil.which("pandoc")
            if pandoc_exe and (src_ext == "docx" or dst_ext == "docx"):
                try:
                    return self._convert_pandoc(str(pandoc_exe), ctx)
                except Exception:
                    pass
            return self._convert_fallback_text_doc(ctx, src_ext, dst_ext)

        if src_ext == "typ" and dst_ext in ("pdf", "png", "svg"):
            typst_exe = ctx.options.get("typst_path") or shutil.which("typst")
            if typst_exe:
                return self._convert_typst(str(typst_exe), ctx, dst_ext)

        if src_ext in _PYMUPDF_INPUTS and dst_ext in _PYMUPDF_OUTPUTS and _has_module("fitz"):
            return self._convert_pymupdf(ctx, dst_ext)

        pandoc_exe = ctx.options.get("pandoc_path") or shutil.which("pandoc")
        if pandoc_exe:
            return self._convert_pandoc(str(pandoc_exe), ctx)

        raise RuntimeError(f"No available document backend for {src_ext} -> {dst_ext}")

    def _convert_pymupdf(self, ctx: ConversionContext, dst_ext: str) -> Path:
        import fitz

        dpi = int(ctx.options.get("dpi", 150))
        doc = fitz.open(str(ctx.src_path))
        try:
            total = len(doc)
            if total == 0:
                raise RuntimeError("Document contains 0 pages")

            if dst_ext == "pdf":
                if doc.is_pdf:
                    doc.save(str(ctx.dst_path))
                else:
                    pdf_bytes = doc.convert_to_pdf()
                    pdf_doc = fitz.open("pdf", pdf_bytes)
                    try:
                        pdf_doc.save(str(ctx.dst_path))
                    finally:
                        pdf_doc.close()
                return ctx.dst_path

            if dst_ext in ("txt", "html"):
                mode = "text" if dst_ext == "txt" else "html"
                chunks: list[str] = []
                for idx, page in enumerate(doc):
                    if ctx.cancel_event is not None and ctx.cancel_event.is_set():
                        raise RuntimeError("Conversion cancelled")
                    chunks.append(page.get_text(mode))
                    if ctx.progress_cb is not None:
                        ctx.progress_cb(int(((idx + 1) / total) * 100))
                ctx.dst_path.write_text("\n\n".join(chunks), encoding="utf-8")
                return ctx.dst_path

            if dst_ext == "svg":
                if total == 1:
                    ctx.dst_path.write_text(doc[0].get_svg_image(), encoding="utf-8")
                    return ctx.dst_path
                zip_path = ctx.dst_path.with_suffix(".zip")
                with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    for idx, page in enumerate(doc):
                        if ctx.cancel_event is not None and ctx.cancel_event.is_set():
                            raise RuntimeError("Conversion cancelled")
                        zf.writestr(f"page_{idx + 1:03d}.svg", page.get_svg_image())
                        if ctx.progress_cb is not None:
                            ctx.progress_cb(int(((idx + 1) / total) * 100))
                return zip_path

            # Raster outputs: png / jpg
            img_fmt = "jpeg" if dst_ext == "jpg" else "png"
            if total == 1:
                pix = doc[0].get_pixmap(dpi=dpi, alpha=(dst_ext == "png"))
                pix.save(str(ctx.dst_path))
                if ctx.progress_cb is not None:
                    ctx.progress_cb(100)
                return ctx.dst_path

            zip_path = ctx.dst_path.with_suffix(".zip")
            with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for idx, page in enumerate(doc):
                    if ctx.cancel_event is not None and ctx.cancel_event.is_set():
                        raise RuntimeError("Conversion cancelled")
                    pix = page.get_pixmap(dpi=dpi, alpha=(dst_ext == "png"))
                    zf.writestr(f"page_{idx + 1:03d}.{dst_ext}", pix.tobytes(img_fmt))
                    if ctx.progress_cb is not None:
                        ctx.progress_cb(int(((idx + 1) / total) * 100))
            return zip_path
        finally:
            doc.close()

    def _convert_pandoc(self, pandoc_exe: str, ctx: ConversionContext) -> Path:
        _run_cli(
            [pandoc_exe, str(ctx.src_path), "-o", str(ctx.dst_path)],
            cancel_event=ctx.cancel_event,
        )
        if ctx.progress_cb is not None:
            ctx.progress_cb(100)
        return ctx.dst_path

    def _convert_typst(self, typst_exe: str, ctx: ConversionContext, dst_ext: str) -> Path:
        if dst_ext in ("png", "svg"):
            pattern = ctx.dst_path.with_name(f"{ctx.dst_path.stem}_{{p}}.{dst_ext}")
            _run_cli([typst_exe, "compile", str(ctx.src_path), str(pattern)], cancel_event=ctx.cancel_event)
            produced = sorted(ctx.dst_path.parent.glob(f"{ctx.dst_path.stem}_*.{dst_ext}"))
            if len(produced) == 1:
                produced[0].replace(ctx.dst_path)
                return ctx.dst_path
            if len(produced) > 1:
                zip_path = ctx.dst_path.with_suffix(".zip")
                with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    for p in produced:
                        zf.write(p, arcname=p.name)
                        p.unlink(missing_ok=True)
                return zip_path
        _run_cli([typst_exe, "compile", str(ctx.src_path), str(ctx.dst_path)], cancel_event=ctx.cancel_event)
        if ctx.progress_cb is not None:
            ctx.progress_cb(100)
        return ctx.dst_path

    def _convert_fallback_text_doc(
        self, ctx: ConversionContext, src_ext: str, dst_ext: str
    ) -> Path:
        if src_ext == "docx":
            paras = _read_docx_paragraphs(ctx.src_path)
            if dst_ext == "txt":
                ctx.dst_path.write_text("\n\n".join(t for _, t in paras) + "\n", encoding="utf-8")
            elif dst_ext == "md":
                md_lines = [f"{'#' * lvl} {t}" if lvl > 0 else t for lvl, t in paras]
                ctx.dst_path.write_text("\n\n".join(md_lines) + "\n", encoding="utf-8")
            elif dst_ext == "html":
                parts = ["<!DOCTYPE html><html><head><meta charset=\"utf-8\"></head><body>"]
                for lvl, t in paras:
                    esc = html_lib.escape(t)
                    parts.append(f"<h{lvl}>{esc}</h{lvl}>" if lvl > 0 else f"<p>{esc}</p>")
                parts.append("</body></html>\n")
                ctx.dst_path.write_text("\n".join(parts), encoding="utf-8")
            return ctx.dst_path

        raw = ctx.src_path.read_text(encoding="utf-8", errors="replace")

        if dst_ext == "docx":
            if src_ext == "html":
                parser = _HTMLTextExtractor(as_markdown=False)
                parser.feed(raw)
                raw = parser.get_output()
            lines: list[tuple[int, str]] = []
            for ln in raw.splitlines():
                s = ln.strip()
                if not s:
                    continue
                m = re.match(r"^(#{1,6})\s+(.*)$", s)
                if src_ext == "md" and m:
                    lines.append((len(m.group(1)), m.group(2)))
                else:
                    lines.append((0, s))
            _write_docx_from_lines(ctx.dst_path, lines or [(0, "")])
            return ctx.dst_path

        if src_ext == "md" and dst_ext == "html":
            try:
                import markdown

                body = markdown.markdown(raw, extensions=["tables", "fenced_code"])
                out = f"<!DOCTYPE html><html><head><meta charset=\"utf-8\"></head><body>\n{body}\n</body></html>\n"
            except ImportError:
                out = _simple_md_to_html(raw)
            ctx.dst_path.write_text(out, encoding="utf-8")
        elif src_ext == "md" and dst_ext == "txt":
            stripped = re.sub(r"^#{1,6}\s+", "", raw, flags=re.MULTILINE)
            stripped = re.sub(r"\*\*([^*]+)\*\*", r"\1", stripped)
            stripped = re.sub(r"\*([^*]+)\*", r"\1", stripped)
            stripped = re.sub(r"`([^`]+)`", r"\1", stripped)
            stripped = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1 (\2)", stripped)
            ctx.dst_path.write_text(stripped, encoding="utf-8")
        elif src_ext == "html" and dst_ext == "md":
            try:
                import html2text

                h = html2text.HTML2Text()
                h.ignore_links = False
                out = h.handle(raw)
            except ImportError:
                parser = _HTMLTextExtractor(as_markdown=True)
                parser.feed(raw)
                out = parser.get_output()
            ctx.dst_path.write_text(out, encoding="utf-8")
        elif src_ext == "html" and dst_ext == "txt":
            parser = _HTMLTextExtractor(as_markdown=False)
            parser.feed(raw)
            ctx.dst_path.write_text(parser.get_output(), encoding="utf-8")
        elif src_ext == "txt" and dst_ext == "html":
            paras = [f"<p>{html_lib.escape(ln)}</p>" for ln in raw.splitlines() if ln.strip()]
            out = (
                "<!DOCTYPE html><html><head><meta charset=\"utf-8\"></head><body>\n"
                + "\n".join(paras)
                + "\n</body></html>\n"
            )
            ctx.dst_path.write_text(out, encoding="utf-8")
        elif src_ext == "txt" and dst_ext == "md":
            ctx.dst_path.write_text(raw, encoding="utf-8")
        else:
            raise RuntimeError(f"Unsupported fallback document conversion: {src_ext} -> {dst_ext}")

        if ctx.progress_cb is not None:
            ctx.progress_cb(100)
        return ctx.dst_path
