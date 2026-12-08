"""Pure-stdlib structured data, Markdown/HTML/Text, and Archive conversion adapter."""

from __future__ import annotations

import csv
import gzip
import html
from html.parser import HTMLParser
import io
import json
from pathlib import Path
import re
import tarfile
from typing import Any
import xml.etree.ElementTree as ET
import zipfile

from ..graph import TARGET_CATALOG, ConversionEdge, ConversionError, ConversionGraph, normalize_ext

_DATA_TEXT_FORMATS = ("JSON", "CSV", "XML", "HTML", "TXT")
_ARCHIVE_TARGETS = ("ZIP", "TAR", "GZ")
_ARCHIVE_SOURCE_EXTS = tuple(
    dict.fromkeys(
        [spec.ext for spec in TARGET_CATALOG]
        + ["BMP", "TIFF", "AVI", "FLV", "WMV", "TS", "M4V", "M4A", "AAC", "OGG", "WMA", "AIFF", "TAR", "GZ"]
    )
)


class _HTMLTextExtractor(HTMLParser):
    """Strip HTML tags, scripts, and styles into clean readable text."""

    _BLOCK_TAGS = frozenset({"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "blockquote"})
    _SKIP_TAGS = frozenset({"script", "style", "noscript"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
        elif self._skip_depth == 0 and t in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif self._skip_depth == 0 and t in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self._parts)
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in raw.splitlines()]
        collapsed: list[str] = []
        prev_blank = False
        for ln in lines:
            if not ln:
                if not prev_blank and collapsed:
                    collapsed.append("")
                prev_blank = True
            else:
                collapsed.append(ln)
                prev_blank = False
        return "\n".join(collapsed).strip()


class _HTMLTableParser(HTMLParser):
    """Extract first HTML table (or list items/paragraphs) into tabular rows."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self._in_row = False
        self._in_cell = False
        self._current_row: list[str] = []
        self._current_cell: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "tr":
            self._in_row = True
            self._current_row = []
        elif t in ("td", "th") and self._in_row:
            self._in_cell = True
            self._current_cell = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("td", "th") and self._in_cell:
            self._current_row.append("".join(self._current_cell).strip())
            self._in_cell = False
        elif t == "tr" and self._in_row:
            if self._current_row:
                self.rows.append(self._current_row)
            self._in_row = False

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._current_cell.append(data)


def _read_utf8(path: Path) -> str:
    raw = path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    return raw.decode("utf-8", errors="replace")


def _write_utf8(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _json_to_rows(data: Any) -> tuple[list[str], list[dict[str, str]]]:
    if isinstance(data, dict):
        items = [data]
    elif isinstance(data, list):
        items = data
    else:
        items = [{"value": data}]

    if not items:
        return ["value"], []

    if all(isinstance(row, dict) for row in items):
        headers: list[str] = []
        seen: set[str] = set()
        for row in items:
            for key in row:
                skey = str(key)
                if skey not in seen:
                    seen.add(skey)
                    headers.append(skey)
        normalized_rows: list[dict[str, str]] = []
        for row in items:
            out: dict[str, str] = {}
            for key in headers:
                val = row.get(key, "")
                if isinstance(val, (dict, list)):
                    out[key] = json.dumps(val, ensure_ascii=False)
                elif val is None:
                    out[key] = ""
                else:
                    out[key] = str(val)
            normalized_rows.append(out)
        return headers or ["value"], normalized_rows

    return ["value"], [
        {"value": json.dumps(item, ensure_ascii=False) if isinstance(item, (dict, list)) else str(item)}
        for item in items
    ]


def _rows_to_csv_text(headers: list[str], rows: list[dict[str, str]]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=headers, lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    return buf.getvalue()


def _sanitize_xml_tag(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]", "_", str(name).strip() or "item")
    if not cleaned or not (cleaned[0].isalpha() or cleaned[0] == "_"):
        cleaned = f"item_{cleaned}"
    return cleaned


def _value_to_xml(parent: ET.Element, value: Any, item_tag: str = "item") -> None:
    if isinstance(value, dict):
        for k, v in value.items():
            child = ET.SubElement(parent, _sanitize_xml_tag(str(k)))
            _value_to_xml(child, v, item_tag="item")
    elif isinstance(value, list):
        for item in value:
            child = ET.SubElement(parent, item_tag)
            _value_to_xml(child, item, item_tag="item")
    elif value is None:
        parent.text = ""
    else:
        parent.text = str(value)


def _xml_element_to_python(elem: ET.Element) -> Any:
    children = list(elem)
    if not children:
        text = (elem.text or "").strip()
        if elem.attrib:
            out: dict[str, Any] = {f"@{k}": v for k, v in elem.attrib.items()}
            if text:
                out["#text"] = text
            return out
        return text

    result: dict[str, Any] = {f"@{k}": v for k, v in elem.attrib.items()}
    grouped: dict[str, list[Any]] = {}
    for child in children:
        grouped.setdefault(child.tag, []).append(_xml_element_to_python(child))
    for tag, vals in grouped.items():
        result[tag] = vals[0] if len(vals) == 1 else vals
    if len(result) == 1 and "item" in result and not elem.attrib:
        val = result["item"]
        return val if isinstance(val, list) else [val]
    return result


def _load_structured(src_path: Path, src_ext: str) -> Any:
    text = _read_utf8(src_path)
    if src_ext == "JSON":
        try:
            return json.loads(text) if text.strip() else {}
        except json.JSONDecodeError as exc:
            raise ConversionError(f"Invalid JSON input: {exc}") from exc
    if src_ext == "CSV":
        reader = csv.DictReader(io.StringIO(text))
        return [dict(row) for row in reader]
    if src_ext == "XML":
        try:
            root = ET.fromstring(text)
        except ET.ParseError as exc:
            raise ConversionError(f"Invalid XML input: {exc}") from exc
        parsed = _xml_element_to_python(root)
        return parsed if isinstance(parsed, (dict, list)) else {root.tag: parsed}
    if src_ext == "HTML":
        tbl = _HTMLTableParser()
        tbl.feed(text)
        if tbl.rows:
            headers = tbl.rows[0]
            if len(tbl.rows) > 1 and headers:
                return [
                    {headers[i]: (row[i] if i < len(row) else "") for i in range(len(headers))}
                    for row in tbl.rows[1:]
                ]
            return [{"column": cell} for row in tbl.rows for cell in row]
        extractor = _HTMLTextExtractor()
        extractor.feed(text)
        plain = extractor.get_text()
        return {"lines": [ln for ln in plain.splitlines() if ln]}
    if src_ext == "TXT":
        stripped = text.strip()
        if stripped.startswith(("{", "[")):
            try:
                return json.loads(stripped)
            except json.JSONDecodeError:
                pass
        lines = text.splitlines()
        return {"text": text, "lines": lines}
    raise ConversionError(f"Unsupported structured source format: {src_ext}")


def _markdown_inline_to_html(text: str) -> str:
    escaped = html.escape(text, quote=False)
    escaped = re.sub(r"`([^`]+)`", r"<code>\1</code>", escaped)
    escaped = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"\*([^*]+)\*", r"<em>\1</em>", escaped)
    escaped = re.sub(
        r"\[([^\]]+)\]\((https?://[^)\s]+)\)",
        lambda m: f'<a href="{html.escape(m.group(2), quote=True)}">{m.group(1)}</a>',
        escaped,
    )
    return escaped


def _markdown_to_html(md_text: str, title: str = "Document") -> str:
    lines = md_text.splitlines()
    body: list[str] = []
    in_code = False
    in_list = False

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            if in_list:
                body.append("</ul>")
                in_list = False
            if in_code:
                body.append("</code></pre>")
                in_code = False
            else:
                body.append("<pre><code>")
                in_code = True
            continue
        if in_code:
            body.append(html.escape(line))
            continue

        heading_match = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if heading_match:
            if in_list:
                body.append("</ul>")
                in_list = False
            lvl = len(heading_match.group(1))
            body.append(f"<h{lvl}>{_markdown_inline_to_html(heading_match.group(2))}</h{lvl}>")
            continue

        if re.match(r"^[-*+]\s+", stripped):
            if not in_list:
                body.append("<ul>")
                in_list = True
            item_txt = re.sub(r"^[-*+]\s+", "", stripped)
            body.append(f"<li>{_markdown_inline_to_html(item_txt)}</li>")
            continue

        if in_list:
            body.append("</ul>")
            in_list = False

        if not stripped:
            continue
        body.append(f"<p>{_markdown_inline_to_html(stripped)}</p>")

    if in_list:
        body.append("</ul>")
    if in_code:
        body.append("</code></pre>")

    return (
        "<!DOCTYPE html>\n"
        "<html>\n<head>\n<meta charset=\"utf-8\">\n"
        f"<title>{html.escape(title)}</title>\n"
        "<style>body{font-family:system-ui,sans-serif;max-width:860px;margin:2rem auto;padding:0 1rem;line-height:1.55;}"
        "pre{background:#f4f4f6;padding:0.9rem;border-radius:6px;overflow:auto;}</style>\n"
        "</head>\n<body>\n"
        + "\n".join(body)
        + "\n</body>\n</html>\n"
    )


def _rows_to_html_table(headers: list[str], rows: list[dict[str, str]], title: str) -> str:
    th_cells = "".join(f"<th>{html.escape(h)}</th>" for h in headers)
    tr_rows = []
    for row in rows:
        tds = "".join(f"<td>{html.escape(row.get(h, ''))}</td>" for h in headers)
        tr_rows.append(f"<tr>{tds}</tr>")
    return (
        "<!DOCTYPE html>\n"
        "<html>\n<head>\n<meta charset=\"utf-8\">\n"
        f"<title>{html.escape(title)}</title>\n"
        "<style>body{font-family:system-ui,sans-serif;margin:2rem;}table{border-collapse:collapse;width:100%;}"
        "th,td{border:1px solid #d0d7de;padding:6px 10px;text-align:left;}th{background:#f6f8fa;}</style>\n"
        "</head>\n<body>\n<table>\n"
        f"<thead><tr>{th_cells}</tr></thead>\n"
        f"<tbody>\n{''.join(tr_rows)}\n</tbody>\n"
        "</table>\n</body>\n</html>\n"
    )


def _stdlib_text_data_handler(src_path: Path, dst_path: Path, options: dict[str, Any]) -> Path:
    src_ext = normalize_ext(options.get("_src_ext") or src_path.suffix)
    dst_ext = normalize_ext(options.get("_dst_ext") or dst_path.suffix)
    progress_cb = options.get("_progress_cb")

    if src_ext == "MD" and dst_ext == "HTML":
        out_html = _markdown_to_html(_read_utf8(src_path), title=src_path.stem)
        _write_utf8(dst_path, out_html)
        if progress_cb:
            progress_cb(1.0)
        return dst_path

    if src_ext == "MD" and dst_ext == "TXT":
        out_html = _markdown_to_html(_read_utf8(src_path), title=src_path.stem)
        extractor = _HTMLTextExtractor()
        extractor.feed(out_html)
        _write_utf8(dst_path, extractor.get_text() + "\n")
        if progress_cb:
            progress_cb(1.0)
        return dst_path

    if src_ext == "HTML" and dst_ext == "TXT":
        extractor = _HTMLTextExtractor()
        extractor.feed(_read_utf8(src_path))
        _write_utf8(dst_path, extractor.get_text() + "\n")
        if progress_cb:
            progress_cb(1.0)
        return dst_path

    if src_ext == "TXT" and dst_ext == "HTML":
        text = _read_utf8(src_path)
        paragraphs = "".join(f"<p>{html.escape(p)}</p>\n" for p in text.splitlines() if p.strip())
        doc = (
            "<!DOCTYPE html>\n<html>\n<head>\n<meta charset=\"utf-8\">\n"
            f"<title>{html.escape(src_path.stem)}</title>\n</head>\n<body>\n"
            f"{paragraphs or f'<pre>{html.escape(text)}</pre>'}"
            "</body>\n</html>\n"
        )
        _write_utf8(dst_path, doc)
        if progress_cb:
            progress_cb(1.0)
        return dst_path

    if dst_ext == "TXT":
        if src_ext == "JSON":
            data = _load_structured(src_path, "JSON")
            _write_utf8(dst_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        elif src_ext == "CSV":
            headers, rows = _json_to_rows(_load_structured(src_path, "CSV"))
            lines = ["\t".join(headers)]
            for r in rows:
                lines.append("\t".join(r.get(h, "") for h in headers))
            _write_utf8(dst_path, "\n".join(lines) + "\n")
        elif src_ext == "XML":
            data = _load_structured(src_path, "XML")
            _write_utf8(dst_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        else:
            _write_utf8(dst_path, _read_utf8(src_path))
        if progress_cb:
            progress_cb(1.0)
        return dst_path

    data = _load_structured(src_path, src_ext)
    if progress_cb:
        progress_cb(0.5)

    if dst_ext == "JSON":
        _write_utf8(dst_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    elif dst_ext == "CSV":
        headers, rows = _json_to_rows(data)
        _write_utf8(dst_path, _rows_to_csv_text(headers, rows))
    elif dst_ext == "XML":
        root = ET.Element("root")
        _value_to_xml(root, data, item_tag="row" if isinstance(data, list) else "item")
        ET.indent(root, space="  ")
        xml_str = ET.tostring(root, encoding="unicode", xml_declaration=True)
        _write_utf8(dst_path, xml_str + "\n")
    elif dst_ext == "HTML":
        headers, rows = _json_to_rows(data)
        _write_utf8(dst_path, _rows_to_html_table(headers, rows, title=src_path.stem))
    else:
        raise ConversionError(f"Unsupported stdlib target format: {dst_ext}")

    if progress_cb:
        progress_cb(1.0)
    return dst_path


def _archive_pack_handler(src_path: Path, dst_path: Path, options: dict[str, Any]) -> Path:
    src_ext = normalize_ext(options.get("_src_ext") or src_path.suffix)
    dst_ext = normalize_ext(options.get("_dst_ext") or dst_path.suffix)
    progress_cb = options.get("_progress_cb")
    dst_path.parent.mkdir(parents=True, exist_ok=True)

    if src_ext == "TAR" and dst_ext == "ZIP":
        with tarfile.open(src_path, "r:*") as tf, zipfile.ZipFile(dst_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for member in tf.getmembers():
                if member.isfile():
                    f = tf.extractfile(member)
                    if f is not None:
                        zf.writestr(member.name, f.read())
    elif src_ext == "ZIP" and dst_ext == "TAR":
        with zipfile.ZipFile(src_path, "r") as zf, tarfile.open(dst_path, "w") as tf:
            for info in zf.infolist():
                if not info.is_dir():
                    payload = zf.read(info.filename)
                    ti = tarfile.TarInfo(name=info.filename)
                    ti.size = len(payload)
                    tf.addfile(ti, io.BytesIO(payload))
    elif dst_ext == "ZIP":
        with zipfile.ZipFile(dst_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(src_path, arcname=src_path.name)
    elif dst_ext == "TAR":
        with tarfile.open(dst_path, "w") as tf:
            tf.add(src_path, arcname=src_path.name)
    elif dst_ext == "GZ":
        with src_path.open("rb") as src_f, gzip.open(dst_path, "wb") as gz_f:
            while True:
                chunk = src_f.read(65536)
                if not chunk:
                    break
                gz_f.write(chunk)
    else:
        raise ConversionError(f"Unsupported archive target: {dst_ext}")

    if progress_cb:
        progress_cb(1.0)
    return dst_path


def register_stdlib_edges(graph: ConversionGraph) -> None:
    """Register pure-Python structured data, Markdown/HTML/TXT, and archive edges."""
    for src in _DATA_TEXT_FORMATS:
        for dst in _DATA_TEXT_FORMATS:
            if src == dst:
                continue
            graph.add_edge(
                ConversionEdge(
                    src_ext=src,
                    dst_ext=dst,
                    cost=1.0,
                    engine="Stdlib",
                    handler=_stdlib_text_data_handler,
                    is_lossless=(src in {"JSON", "CSV", "XML"} and dst == "JSON"),
                )
            )

    # Markdown -> HTML -> TXT pipeline
    graph.add_edge(
        ConversionEdge(
            src_ext="MD",
            dst_ext="HTML",
            cost=1.0,
            engine="Stdlib",
            handler=_stdlib_text_data_handler,
            is_lossless=False,
        )
    )
    graph.add_edge(
        ConversionEdge(
            src_ext="MD",
            dst_ext="TXT",
            cost=1.1,
            engine="Stdlib",
            handler=_stdlib_text_data_handler,
            is_lossless=False,
        )
    )

    # Archive packaging sinks (never add outgoing edges to non-archive formats).
    for src in _ARCHIVE_SOURCE_EXTS:
        for dst in _ARCHIVE_TARGETS:
            if src == dst:
                continue
            graph.add_edge(
                ConversionEdge(
                    src_ext=src,
                    dst_ext=dst,
                    cost=2.0,
                    engine="Stdlib",
                    handler=_archive_pack_handler,
                    is_lossless=True,
                )
            )


__all__ = ["register_stdlib_edges"]
