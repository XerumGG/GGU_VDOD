"""Document format handler: PySide6 QTextDocument/QPdfWriter + pure-Python PDF/DOCX/ODT/EPUB/RTF/MD/HTML + PyMuPDF/pypdf/Pandoc/Typst/LibreOffice."""

from __future__ import annotations

from functools import lru_cache
import html as html_lib
from html.parser import HTMLParser
import importlib.util
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import xml.etree.ElementTree as ET
import zipfile
import zlib

from ggu_vdod.config.paths import get_default_pandoc_path, get_default_typst_path
from ggu_vdod.converter.handlers.base import BaseFormatHandler, run_cancellable_cli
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

_NATIVE_DOC_BIDI = ("docx", "odt", "epub", "rtf", "md", "html", "txt")
_NATIVE_MARKUP_SOURCES = ("rst", "adoc", "tex", "org", "log", "ans")
_SOFFICE_INPUTS = ("doc", "docx", "odt", "rtf", "html", "txt", "epub")
_SOFFICE_OUTPUTS = ("pdf", "docx", "odt", "rtf", "html", "txt")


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


def _run_cli(
    cmd: list[str],
    cancel_event=None,
    timeout: float = 120.0,
    options: dict | None = None,
) -> subprocess.CompletedProcess[str]:
    opts = options or {}
    return run_cancellable_cli(
        cmd,
        cancel_event=cancel_event,
        timeout=timeout,
        error_prefix=f"Command failed ({cmd[0]})",
        register_process=opts.get("_register_process"),
        unregister_process=opts.get("_unregister_process"),
    )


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


# ---------------------------------------------------------------------------
# HTML / Markdown / Markup Helpers
# ---------------------------------------------------------------------------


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


def _simple_md_to_html(md_text: str, title: str = "Document") -> str:
    """Markdown to styled HTML using markdown-it-py when available, else pure-Python fallback."""
    try:
        from markdown_it import MarkdownIt

        body = MarkdownIt("commonmark", {"html": True, "typographer": True}).enable(["table", "strikethrough"]).render(md_text)
        return _wrap_html(body, title=title)
    except Exception:
        pass

    lines = md_text.splitlines()
    html_parts: list[str] = []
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
    return _wrap_html("\n".join(html_parts), title=title)


def _wrap_html(body: str, title: str = "Document") -> str:
    return (
        "<!DOCTYPE html>\n<html>\n<head>\n<meta charset=\"utf-8\">\n"
        f"<title>{html_lib.escape(title)}</title>\n"
        "<style>"
        "body{font-family:Segoe UI,Arial,sans-serif;line-height:1.55;color:#18181b;margin:28px;max-width:860px;}"
        "h1,h2,h3,h4{margin-top:1.2em;margin-bottom:0.4em;}"
        "pre{background:#f4f4f5;padding:12px;border-radius:6px;white-space:pre-wrap;font-family:Consolas,monospace;}"
        "code{background:#f4f4f5;padding:1px 4px;border-radius:3px;font-family:Consolas,monospace;}"
        "table{border-collapse:collapse;width:100%;margin:12px 0;}"
        "th,td{border:1px solid #d4d4d8;padding:6px 10px;text-align:left;}th{background:#f4f4f5;}"
        "</style>\n</head>\n<body>\n"
        f"{body}\n"
        "</body>\n</html>\n"
    )


def _html_to_text(raw_html: str, *, as_markdown: bool = False) -> str:
    parser = _HTMLTextExtractor(as_markdown=as_markdown)
    parser.feed(raw_html)
    return parser.get_output()


# ---------------------------------------------------------------------------
# Pure-Python RTF, DOCX, ODT, EPUB, Markup & PDF Engines
# ---------------------------------------------------------------------------


def _rtf_to_text(rtf_text: str) -> str:
    """Decode an RTF document into plain UTF-8 text."""
    # Remove header tables (fonttbl, colortbl, stylesheet, info)
    cleaned = re.sub(r"\{\\(?:fonttbl|colortbl|stylesheet|info|pict|\*\\[^}]+)[^{}]*(?:\{[^{}]*\}[^{}]*)*\}", "", rtf_text)
    out: list[str] = []
    i = 0
    n = len(cleaned)
    while i < n:
        ch = cleaned[i]
        if ch in "{}":
            i += 1
            continue
        if ch == "\\":
            i += 1
            if i >= n:
                break
            nxt = cleaned[i]
            if nxt in "\\{}":
                out.append(nxt)
                i += 1
            elif nxt == "'":
                hex_part = cleaned[i + 1 : i + 3]
                if len(hex_part) == 2 and all(c in "0123456789abcdefABCDEF" for c in hex_part):
                    out.append(bytes([int(hex_part, 16)]).decode("cp1252", errors="replace"))
                    i += 3
                else:
                    i += 1
            elif nxt == "~":
                out.append(" ")
                i += 1
            elif nxt in "\r\n":
                out.append("\n")
                i += 1
            else:
                m = re.match(r"([a-zA-Z]+)(-?\d+)? ?", cleaned[i:])
                if m:
                    word = m.group(1)
                    arg = m.group(2)
                    i += len(m.group(0))
                    if word in ("par", "line"):
                        out.append("\n")
                    elif word == "tab":
                        out.append("\t")
                    elif word == "u" and arg is not None:
                        code = int(arg)
                        if code < 0:
                            code += 65536
                        out.append(chr(code))
                        # Skip replacement character
                        if i < n and cleaned[i] == "?":
                            i += 1
                else:
                    i += 1
        elif ch in "\r\n":
            i += 1
        else:
            out.append(ch)
            i += 1
    text = "".join(out)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text + "\n"


def _lines_to_rtf(lines: list[tuple[int, str]]) -> str:
    """Encode (heading_level_or_0, text) pairs into a valid RTF 1.x document."""
    def _esc(s: str) -> str:
        parts: list[str] = []
        for ch in s:
            code = ord(ch)
            if ch in "\\{}":
                parts.append("\\" + ch)
            elif code < 128:
                parts.append(ch)
            else:
                signed = code if code < 32768 else code - 65536
                parts.append(f"\\u{signed}?")
        return "".join(parts)

    body: list[str] = [r"{\rtf1\ansi\deff0{\fonttbl{\f0 Segoe UI;}}\fs22"]
    for lvl, text in lines:
        escaped = _esc(text)
        if lvl > 0:
            sz = max(24, 38 - lvl * 3)
            body.append(rf"\pard\sa160\b\fs{sz} {escaped}\b0\fs22\par")
        else:
            body.append(rf"\pard\sa120 {escaped}\par")
    body.append("}")
    return "\n".join(body) + "\n"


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


def _read_odt_paragraphs(src_path: Path) -> list[tuple[int, str]]:
    """Read (heading_level_or_0, text) pairs from an ODT file using stdlib zipfile + XML."""
    with zipfile.ZipFile(src_path, "r") as zf:
        if "content.xml" not in zf.namelist():
            raise RuntimeError("Invalid ODT: missing content.xml")
        xml_bytes = zf.read("content.xml")
    root = ET.fromstring(xml_bytes)
    text_ns = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"
    result: list[tuple[int, str]] = []
    for elem in root.iter():
        tag = elem.tag
        if tag == f"{{{text_ns}}}h":
            lvl = int(elem.attrib.get(f"{{{text_ns}}}outline-level", "1") or "1")
            txt = "".join(elem.itertext()).strip()
            if txt:
                result.append((max(1, min(6, lvl)), txt))
        elif tag == f"{{{text_ns}}}p":
            txt = "".join(elem.itertext()).strip()
            if txt:
                result.append((0, txt))
    return result


def _write_odt_from_lines(dst_path: Path, lines: list[tuple[int, str]]) -> None:
    """Write a valid ODT archive using stdlib zipfile."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    body_parts: list[str] = []
    for lvl, text in lines:
        esc = html_lib.escape(text)
        if lvl > 0:
            body_parts.append(f'<text:h text:outline-level="{min(lvl, 6)}">{esc}</text:h>')
        else:
            body_parts.append(f"<text:p>{esc}</text:p>")
    content_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<office:document-content '
        'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" office:version="1.2">'
        f"<office:body><office:text>{''.join(body_parts)}</office:text></office:body>"
        "</office:document-content>"
    )
    manifest_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<manifest:manifest xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0" manifest:version="1.2">'
        '<manifest:file-entry manifest:full-path="/" manifest:media-type="application/vnd.oasis.opendocument.text"/>'
        '<manifest:file-entry manifest:full-path="content.xml" manifest:media-type="text/xml"/>'
        "</manifest:manifest>"
    )
    with zipfile.ZipFile(dst_path, "w") as zf:
        zf.writestr("mimetype", "application/vnd.oasis.opendocument.text", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/manifest.xml", manifest_xml, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("content.xml", content_xml, compress_type=zipfile.ZIP_DEFLATED)


def _read_epub_html(src_path: Path) -> str:
    """Extract combined HTML content from an EPUB archive using stdlib zipfile."""
    with zipfile.ZipFile(src_path, "r") as zf:
        names = zf.namelist()
        chapter_files: list[str] = []
        if "META-INF/container.xml" in names:
            try:
                c_root = ET.fromstring(zf.read("META-INF/container.xml"))
                rf = c_root.find(".//{*}rootfile")
                if rf is not None and rf.attrib.get("full-path"):
                    opf_path = rf.attrib["full-path"]
                    opf_dir = opf_path.rsplit("/", 1)[0] + "/" if "/" in opf_path else ""
                    if opf_path in names:
                        opf_root = ET.fromstring(zf.read(opf_path))
                        id_to_href = {
                            it.attrib["id"]: it.attrib["href"]
                            for it in opf_root.findall(".//{*}manifest/{*}item")
                            if "id" in it.attrib and "href" in it.attrib
                        }
                        for ref in opf_root.findall(".//{*}spine/{*}itemref"):
                            href = id_to_href.get(ref.attrib.get("idref", ""))
                            if href:
                                candidate = opf_dir + href
                                if candidate in names:
                                    chapter_files.append(candidate)
            except Exception:
                pass

        if not chapter_files:
            chapter_files = sorted(
                n for n in names if n.lower().endswith((".xhtml", ".html", ".htm")) and not n.lower().startswith("meta-inf/")
            )

        bodies: list[str] = []
        for ch in chapter_files:
            raw = zf.read(ch).decode("utf-8", errors="replace")
            m = re.search(r"<body[^>]*>(.*?)</body>", raw, flags=re.IGNORECASE | re.DOTALL)
            bodies.append(m.group(1) if m else raw)
        return _wrap_html("\n<hr>\n".join(bodies), title=src_path.stem)


def _write_epub_from_html(dst_path: Path, html_content: str, title: str = "Document") -> None:
    """Write a valid EPUB 3 archive from HTML content using stdlib zipfile."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    m = re.search(r"<body[^>]*>(.*?)</body>", html_content, flags=re.IGNORECASE | re.DOTALL)
    body_inner = m.group(1) if m else html_content
    safe_title = html_lib.escape(title)
    xhtml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE html>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml">\n'
        f"<head><meta charset=\"utf-8\"/><title>{safe_title}</title></head>\n"
        f"<body>\n{body_inner}\n</body>\n</html>\n"
    )
    container_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>'
        "</container>"
    )
    opf_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f"<dc:identifier id=\"uid\">urn:uuid:{abs(hash(title))}</dc:identifier>"
        f"<dc:title>{safe_title}</dc:title>"
        "<dc:language>en</dc:language>"
        "</metadata>"
        "<manifest>"
        '<item id="ch1" href="chapter1.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
        "</manifest>"
        '<spine><itemref idref="ch1"/></spine>'
        "</package>"
    )
    nav_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
        f"<head><title>{safe_title}</title></head>"
        f'<body><nav epub:type="toc"><ol><li><a href="chapter1.xhtml">{safe_title}</a></li></ol></nav></body>'
        "</html>"
    )
    with zipfile.ZipFile(dst_path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", container_xml, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/content.opf", opf_xml, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/nav.xhtml", nav_xml, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/chapter1.xhtml", xhtml, compress_type=zipfile.ZIP_DEFLATED)


def _markup_to_html(raw: str, src_ext: str, title: str = "Document") -> str:
    """Convert RST/AsciiDoc/LaTeX/Org/Log/ANSI to styled HTML."""
    if src_ext == "ans":
        stripped = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", raw)
        return _wrap_html(f"<pre>{html_lib.escape(stripped)}</pre>", title=title)
    if src_ext == "log":
        return _wrap_html(f"<pre>{html_lib.escape(raw)}</pre>", title=title)
    if src_ext == "tex":
        body = raw
        m = re.search(r"\\begin\{document\}(.*?)\\end\{document\}", body, flags=re.DOTALL)
        if m:
            body = m.group(1)
        body = re.sub(r"\\section\*?\{([^}]+)\}", r"<h2>\1</h2>", body)
        body = re.sub(r"\\subsection\*?\{([^}]+)\}", r"<h3>\1</h3>", body)
        body = re.sub(r"\\textbf\{([^}]+)\}", r"<strong>\1</strong>", body)
        body = re.sub(r"\\textit\{([^}]+)\}", r"<em>\1</em>", body)
        body = re.sub(r"\\[a-zA-Z]+\*?(?:\[[^\]]*\])?(?:\{([^}]*)\})?", lambda m: m.group(1) or "", body)
        paras = [f"<p>{ln.strip()}</p>" if not ln.strip().startswith("<h") else ln.strip() for ln in body.splitlines() if ln.strip()]
        return _wrap_html("\n".join(paras), title=title)
    if src_ext in ("adoc", "org"):
        lines_out: list[str] = []
        for ln in raw.splitlines():
            s = ln.strip()
            if not s:
                continue
            m = re.match(r"^([=*]{1,6})\s+(.*)$", s)
            if m:
                lvl = min(6, len(m.group(1)))
                lines_out.append(f"<h{lvl}>{html_lib.escape(m.group(2))}</h{lvl}>")
            else:
                lines_out.append(f"<p>{html_lib.escape(s)}</p>")
        return _wrap_html("\n".join(lines_out), title=title)
    # RST / generic text
    lines_raw = raw.splitlines()
    out: list[str] = []
    i = 0
    while i < len(lines_raw):
        cur = lines_raw[i].strip()
        nxt = lines_raw[i + 1].strip() if i + 1 < len(lines_raw) else ""
        if cur and nxt and len(nxt) >= 3 and len(set(nxt)) == 1 and nxt[0] in "=-~^\"`#*+":
            lvl = 1 if nxt[0] == "=" else (2 if nxt[0] == "-" else 3)
            out.append(f"<h{lvl}>{html_lib.escape(cur)}</h{lvl}>")
            i += 2
            continue
        if cur:
            out.append(f"<p>{html_lib.escape(cur)}</p>")
        i += 1
    return _wrap_html("\n".join(out), title=title)


def _write_pure_python_pdf(dst_path: Path, text: str) -> Path:
    """Write a valid multi-page PDF 1.4 document with zero external dependencies."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    # Wrap long lines to ~86 chars per line at 10pt Courier on A4 (595x842pt)
    wrapped: list[str] = []
    for raw_ln in text.replace("\r\n", "\n").replace("\r", "\n").splitlines():
        if not raw_ln:
            wrapped.append("")
            continue
        while len(raw_ln) > 86:
            wrapped.append(raw_ln[:86])
            raw_ln = raw_ln[86:]
        wrapped.append(raw_ln)
    if not wrapped:
        wrapped = [""]

    lines_per_page = 52
    pages_lines = [wrapped[i : i + lines_per_page] for i in range(0, len(wrapped), lines_per_page)]

    def _pdf_escape(s: str) -> str:
        safe = s.encode("latin-1", errors="replace").decode("latin-1")
        return safe.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    objects: list[bytes] = []
    # Obj 1: Catalog, Obj 2: Pages, Obj 3: Font
    objects.append(b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")
    page_obj_nums: list[int] = []
    next_num = 4
    page_objs: list[bytes] = []
    for page_lines in pages_lines:
        page_num = next_num
        content_num = next_num + 1
        next_num += 2
        page_obj_nums.append(page_num)

        stream_cmds = ["BT", "/F1 10 Tf", "14 TL", "48 790 Td"]
        for idx, ln in enumerate(page_lines):
            if idx == 0:
                stream_cmds.append(f"({_pdf_escape(ln)}) Tj")
            else:
                stream_cmds.append(f"T* ({_pdf_escape(ln)}) Tj")
        stream_cmds.append("ET")
        stream_bytes = ("\n".join(stream_cmds) + "\n").encode("latin-1")
        page_objs.append(
            f"{page_num} 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_num} 0 R >>\nendobj\n".encode("ascii")
        )
        page_objs.append(
            f"{content_num} 0 obj\n<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
            + stream_bytes
            + b"endstream\nendobj\n"
        )

    kids = " ".join(f"{num} 0 R" for num in page_obj_nums)
    objects.append(f"2 0 obj\n<< /Type /Pages /Kids [{kids}] /Count {len(page_obj_nums)} >>\nendobj\n".encode("ascii"))
    objects.append(b"3 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>\nendobj\n")
    objects.extend(page_objs)

    buf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = [0]
    for obj in objects:
        offsets.append(len(buf))
        buf.extend(obj)

    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    dst_path.write_bytes(bytes(buf))
    return dst_path


def _html_to_pdf_qt_or_pure(html_str: str, plain_fallback: str, dst_path: Path) -> Path:
    """Render HTML to PDF via PySide6 QTextDocument + QPdfWriter, with pure-Python PDF fallback."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    if _has_module("PySide6.QtGui"):
        try:
            from PySide6.QtCore import QMarginsF
            from PySide6.QtGui import QGuiApplication, QPageLayout, QPageSize, QPdfWriter, QTextDocument

            can_qt = QGuiApplication.instance() is not None or threading.current_thread() is threading.main_thread()
            if can_qt:
                if QGuiApplication.instance() is None:
                    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
                    QGuiApplication([])
                doc = QTextDocument()
                doc.setHtml(html_str)
                writer = QPdfWriter(str(dst_path))
                writer.setPageLayout(
                    QPageLayout(
                        QPageSize(QPageSize.PageSizeId.A4),
                        QPageLayout.Orientation.Portrait,
                        QMarginsF(16, 16, 16, 16),
                        QPageLayout.Unit.Millimeter,
                    )
                )
                doc.print_(writer)
                if dst_path.is_file() and dst_path.stat().st_size > 0:
                    return dst_path
        except Exception:
            pass
    return _write_pure_python_pdf(dst_path, plain_fallback)


def _html_to_png_qt_or_pillow(html_str: str, plain_fallback: str, dst_path: Path) -> Path:
    """Render HTML/text document to PNG via PySide6 QTextDocument or Pillow fallback."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    if _has_module("PySide6.QtGui"):
        try:
            from PySide6.QtCore import Qt
            from PySide6.QtGui import QGuiApplication, QImage, QPainter, QTextDocument

            can_qt = QGuiApplication.instance() is not None or threading.current_thread() is threading.main_thread()
            if can_qt:
                if QGuiApplication.instance() is None:
                    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
                    QGuiApplication([])
                doc = QTextDocument()
                doc.setHtml(html_str)
                doc.setTextWidth(760.0)
                sz = doc.size()
                w = max(400, min(1600, int(sz.width()) + 48))
                h = max(240, min(4000, int(sz.height()) + 48))
                img = QImage(w, h, QImage.Format.Format_RGBA8888)
                img.fill(Qt.GlobalColor.white)
                painter = QPainter(img)
                try:
                    painter.translate(24, 24)
                    doc.drawContents(painter)
                finally:
                    painter.end()
                if img.save(str(dst_path), "PNG") and dst_path.is_file():
                    return dst_path
        except Exception:
            pass

    from PIL import Image, ImageDraw

    lines = plain_fallback.splitlines()[:120] or [""]
    img = Image.new("RGB", (800, max(200, len(lines) * 18 + 48)), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    y = 24
    for ln in lines:
        draw.text((24, y), ln[:110], fill=(24, 24, 27))
        y += 18
    img.save(dst_path, format="PNG")
    return dst_path


def _extract_pdf_text_pure_python(src_path: Path) -> str:
    """Extract text from PDF via pypdf if installed, else pure-Python stream parser."""
    if _has_module("pypdf"):
        from pypdf import PdfReader

        reader = PdfReader(str(src_path))
        pages = [(page.extract_text() or "").strip() for page in reader.pages]
        return "\n\n".join(p for p in pages if p) + "\n"

    raw = src_path.read_bytes()
    streams: list[bytes] = []
    for m in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", raw, flags=re.DOTALL):
        chunk = m.group(1)
        try:
            streams.append(zlib.decompress(chunk))
        except zlib.error:
            streams.append(chunk)

    extracted: list[str] = []
    for st in streams:
        text_s = st.decode("latin-1", errors="ignore")
        for bt in re.finditer(r"BT(.*?)ET", text_s, flags=re.DOTALL):
            block = bt.group(1)
            parts: list[str] = []
            for lit in re.finditer(r"\(([^()\\]*(?:\\.[^()\\]*)*)\)", block):
                s = lit.group(1)
                s = s.replace(r"\(", "(").replace(r"\)", ")").replace(r"\\", "\\")
                parts.append(s)
            if parts:
                extracted.append("".join(parts))

    return ("\n".join(extracted).strip() or "(No extractable text found in PDF)") + "\n"


def _lines_from_text(raw: str, is_md: bool = False) -> list[tuple[int, str]]:
    lines: list[tuple[int, str]] = []
    for ln in raw.splitlines():
        s = ln.strip()
        if not s:
            continue
        m = re.match(r"^(#{1,6})\s+(.*)$", s)
        if is_md and m:
            lines.append((len(m.group(1)), m.group(2)))
        else:
            lines.append((0, s))
    return lines or [(0, "")]


class DocumentHandler(BaseFormatHandler):
    """Handler for documents: Qt QPdfWriter + pure-Python PDF/DOCX/ODT/EPUB/RTF/MD/HTML + PyMuPDF/Pandoc/Typst/LibreOffice."""

    id: str = "document"
    priority: int = 50

    def is_available(self) -> bool:
        return True

    def discover_edges(self, registry) -> list[ConversionEdge]:
        edges: list[ConversionEdge] = []
        seen: set[tuple[str, str]] = set()

        def _add(src: str, dst: str, cost: float, *, is_lossless: bool = False) -> None:
            if src == dst or (src, dst) in seen:
                return
            seen.add((src, dst))
            edges.append(ConversionEdge(src=src, dst=dst, handler_id=self.id, cost=cost, is_lossless=is_lossless))

        if _has_module("fitz"):
            for src in _PYMUPDF_INPUTS:
                for dst in _PYMUPDF_OUTPUTS:
                    _add(src, dst, 1.0 if dst == "pdf" else 1.3)

        pandoc_exe = get_default_pandoc_path()
        if pandoc_exe:
            in_fmts, out_fmts = _probe_pandoc(pandoc_exe)
            for src in sorted(in_fmts):
                for dst in sorted(out_fmts):
                    _add(src, dst, 1.1)

        if get_default_typst_path():
            for dst in ("pdf", "png", "svg"):
                _add("typ", dst, 1.0)

        if _find_soffice():
            for src in _SOFFICE_INPUTS:
                for dst in _SOFFICE_OUTPUTS:
                    _add(src, dst, 1.2)

        # Native zero-CLI bidirectional rich documents: docx, odt, epub, rtf, md, html, txt
        for src in _NATIVE_DOC_BIDI:
            for dst in _NATIVE_DOC_BIDI:
                _add(src, dst, 1.35)
            # Rich document -> PDF (via PySide6 QTextDocument/QPdfWriter or pure-Python PDF)
            _add(src, "pdf", 1.3)

        # HTML / MD / TXT -> PNG snapshot (via QTextDocument or Pillow)
        for src in ("html", "md", "txt"):
            _add(src, "png", 1.8)

        # Markup sources (rst, adoc, tex, org, log, ans) -> html, md, txt, pdf, docx, rtf, odt, epub
        for src in _NATIVE_MARKUP_SOURCES:
            for dst in ("html", "md", "txt", "pdf", "docx", "rtf", "odt", "epub"):
                _add(src, dst, 1.4)

        # PDF -> txt / md / html (PyMuPDF / pypdf / pure-Python fallback)
        for dst in ("txt", "md", "html"):
            _add("pdf", dst, 1.5 if (_has_module("fitz") or _has_module("pypdf")) else 2.2)

        return edges

    def convert(self, ctx: ConversionContext) -> Path:
        src_ext = _norm(ctx.src_ext or ctx.src_path.suffix)
        dst_ext = _norm(ctx.dst_ext or ctx.dst_path.suffix)
        ctx.dst_path.parent.mkdir(parents=True, exist_ok=True)
        opts = ctx.options or {}

        # Typst CLI
        if src_ext == "typ" and dst_ext in ("pdf", "png", "svg"):
            typst_exe = opts.get("typst_path") or get_default_typst_path()
            if typst_exe:
                return self._convert_typst(str(typst_exe), ctx, dst_ext)

        # PyMuPDF (best fidelity for PDF/EPUB/XPS/MOBI/FB2/CBZ)
        if src_ext in _PYMUPDF_INPUTS and dst_ext in _PYMUPDF_OUTPUTS and _has_module("fitz"):
            return self._convert_pymupdf(ctx, dst_ext)

        # LibreOffice for legacy .doc or rich office -> PDF when installed
        soffice_exe = _find_soffice(opts.get("soffice_path"))
        if soffice_exe and src_ext == "doc" and dst_ext in _SOFFICE_OUTPUTS:
            return self._convert_soffice(soffice_exe, ctx, dst_ext)

        # Pandoc preferred for docx/odt/epub/rst/adoc/tex/rtf when installed
        pandoc_exe = opts.get("pandoc_path") or get_default_pandoc_path()
        if pandoc_exe and dst_ext != "pdf" and (src_ext in {"docx", "odt", "epub", "rtf", "rst", "adoc", "tex"} or dst_ext in {"docx", "odt", "epub", "rtf"}):
            try:
                return self._convert_pandoc(str(pandoc_exe), ctx)
            except Exception:
                pass

        # Native rich document conversions (works 100% out of the box!)
        if src_ext in _NATIVE_DOC_BIDI or src_ext in _NATIVE_MARKUP_SOURCES or src_ext == "pdf":
            if dst_ext in _NATIVE_DOC_BIDI or dst_ext in ("pdf", "png"):
                return self._convert_native(ctx, src_ext, dst_ext)

        if soffice_exe and src_ext in _SOFFICE_INPUTS and dst_ext in _SOFFICE_OUTPUTS:
            return self._convert_soffice(soffice_exe, ctx, dst_ext)

        if pandoc_exe:
            return self._convert_pandoc(str(pandoc_exe), ctx)

        raise RuntimeError(f"No available document backend for {src_ext} -> {dst_ext}")

    def _source_to_ir(self, src_path: Path, src_ext: str) -> tuple[str, str, list[tuple[int, str]]]:
        """Load any supported document into (html_doc, plain_text, structured_lines)."""
        title = src_path.stem
        if src_ext == "docx":
            paras = _read_docx_paragraphs(src_path)
            body = "\n".join(
                f"<h{lvl}>{html_lib.escape(t)}</h{lvl}>" if lvl > 0 else f"<p>{html_lib.escape(t)}</p>"
                for lvl, t in paras
            )
            plain = "\n\n".join(t for _, t in paras) + "\n"
            return _wrap_html(body, title=title), plain, paras

        if src_ext == "odt":
            paras = _read_odt_paragraphs(src_path)
            body = "\n".join(
                f"<h{lvl}>{html_lib.escape(t)}</h{lvl}>" if lvl > 0 else f"<p>{html_lib.escape(t)}</p>"
                for lvl, t in paras
            )
            plain = "\n\n".join(t for _, t in paras) + "\n"
            return _wrap_html(body, title=title), plain, paras

        if src_ext == "epub":
            html_doc = _read_epub_html(src_path)
            plain = _html_to_text(html_doc, as_markdown=False)
            return html_doc, plain, _lines_from_text(plain)

        if src_ext == "pdf":
            plain = _extract_pdf_text_pure_python(src_path)
            paras = _lines_from_text(plain)
            body = "\n".join(f"<p>{html_lib.escape(t)}</p>" for _, t in paras)
            return _wrap_html(body, title=title), plain, paras

        raw = src_path.read_text(encoding="utf-8-sig", errors="replace")

        if src_ext == "rtf":
            plain = _rtf_to_text(raw)
            paras = _lines_from_text(plain)
            body = "\n".join(f"<p>{html_lib.escape(t)}</p>" for _, t in paras)
            return _wrap_html(body, title=title), plain, paras

        if src_ext == "md":
            html_doc = _simple_md_to_html(raw, title=title)
            plain = _html_to_text(html_doc, as_markdown=False)
            return html_doc, plain, _lines_from_text(raw, is_md=True)

        if src_ext == "html":
            plain = _html_to_text(raw, as_markdown=False)
            md_view = _html_to_text(raw, as_markdown=True)
            return raw, plain, _lines_from_text(md_view, is_md=True)

        if src_ext in _NATIVE_MARKUP_SOURCES:
            html_doc = _markup_to_html(raw, src_ext, title=title)
            plain = _html_to_text(html_doc, as_markdown=False)
            return html_doc, plain, _lines_from_text(plain)

        # Plain text
        paras = _lines_from_text(raw)
        body = "\n".join(f"<p>{html_lib.escape(t)}</p>" for _, t in paras)
        return _wrap_html(body, title=title), raw, paras

    def _convert_native(self, ctx: ConversionContext, src_ext: str, dst_ext: str) -> Path:
        html_doc, plain, lines = self._source_to_ir(ctx.src_path, src_ext)
        title = ctx.src_path.stem

        if dst_ext == "html":
            ctx.dst_path.write_text(html_doc, encoding="utf-8")
        elif dst_ext == "txt":
            if src_ext == "md":
                stripped = re.sub(r"^#{1,6}\s+", "", ctx.src_path.read_text(encoding="utf-8-sig", errors="replace"), flags=re.MULTILINE)
                stripped = re.sub(r"\*\*([^*]+)\*\*", r"\1", stripped)
                stripped = re.sub(r"\*([^*]+)\*", r"\1", stripped)
                stripped = re.sub(r"`([^`]+)`", r"\1", stripped)
                stripped = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1 (\2)", stripped)
                ctx.dst_path.write_text(stripped, encoding="utf-8")
            else:
                ctx.dst_path.write_text(plain, encoding="utf-8")
        elif dst_ext == "md":
            if src_ext in ("html", "epub"):
                ctx.dst_path.write_text(_html_to_text(html_doc, as_markdown=True), encoding="utf-8")
            elif src_ext in ("docx", "odt"):
                md_lines = [f"{'#' * lvl} {t}" if lvl > 0 else t for lvl, t in lines]
                ctx.dst_path.write_text("\n\n".join(md_lines) + "\n", encoding="utf-8")
            else:
                ctx.dst_path.write_text(plain, encoding="utf-8")
        elif dst_ext == "docx":
            _write_docx_from_lines(ctx.dst_path, lines)
        elif dst_ext == "odt":
            _write_odt_from_lines(ctx.dst_path, lines)
        elif dst_ext == "rtf":
            ctx.dst_path.write_text(_lines_to_rtf(lines), encoding="utf-8")
        elif dst_ext == "epub":
            _write_epub_from_html(ctx.dst_path, html_doc, title=title)
        elif dst_ext == "pdf":
            _html_to_pdf_qt_or_pure(html_doc, plain, ctx.dst_path)
        elif dst_ext == "png":
            _html_to_png_qt_or_pillow(html_doc, plain, ctx.dst_path)
        else:
            raise RuntimeError(f"Unsupported native document conversion: {src_ext} -> {dst_ext}")

        if ctx.progress_cb is not None:
            ctx.progress_cb(100)
        return ctx.dst_path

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
            options=ctx.options,
        )
        if ctx.progress_cb is not None:
            ctx.progress_cb(100)
        return ctx.dst_path

    def _convert_soffice(self, soffice_exe: str, ctx: ConversionContext, dst_ext: str) -> Path:
        out_dir = ctx.dst_path.parent
        _run_cli(
            [soffice_exe, "--headless", "--convert-to", dst_ext, "--outdir", str(out_dir), str(ctx.src_path)],
            cancel_event=ctx.cancel_event,
            timeout=180.0,
            options=ctx.options,
        )
        produced = out_dir / f"{ctx.src_path.stem}.{dst_ext}"
        if produced.is_file() and produced != ctx.dst_path:
            if ctx.dst_path.exists():
                ctx.dst_path.unlink()
            produced.replace(ctx.dst_path)
        if ctx.progress_cb is not None:
            ctx.progress_cb(100)
        return ctx.dst_path

    def _convert_typst(self, typst_exe: str, ctx: ConversionContext, dst_ext: str) -> Path:
        if dst_ext in ("png", "svg"):
            pattern = ctx.dst_path.with_name(f"{ctx.dst_path.stem}_{{p}}.{dst_ext}")
            _run_cli(
                [typst_exe, "compile", str(ctx.src_path), str(pattern)],
                cancel_event=ctx.cancel_event,
                options=ctx.options,
            )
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
        _run_cli(
            [typst_exe, "compile", str(ctx.src_path), str(ctx.dst_path)],
            cancel_event=ctx.cancel_event,
            options=ctx.options,
        )
        if ctx.progress_cb is not None:
            ctx.progress_cb(100)
        return ctx.dst_path
