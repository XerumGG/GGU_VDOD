"""Spreadsheet format handler: pure-Python XLSX/ODS/CSV/TSV/JSON/JSONL/HTML/MD/XML + optional openpyxl/odfpy/pyarrow/soffice."""

from __future__ import annotations

import csv
import html as html_lib
from html.parser import HTMLParser
import importlib.util
import io
import json
from pathlib import Path
import re
import shutil
from typing import Any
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


def _col_index_to_letters(idx: int) -> str:
    out: list[str] = []
    n = idx + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out.append(chr(65 + rem))
    return "".join(reversed(out))


def _col_letters_to_index(ref: str) -> int:
    m = re.match(r"^([A-Za-z]+)", ref or "")
    if not m:
        return 0
    acc = 0
    for ch in m.group(1).upper():
        acc = acc * 26 + (ord(ch) - 64)
    return max(0, acc - 1)


def _read_xlsx_stdlib(src_path: Path) -> list[list[Any]]:
    """Read first worksheet of an XLSX workbook using Python stdlib only."""
    with zipfile.ZipFile(src_path, "r") as zf:
        names = set(zf.namelist())
        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in ss_root.findall(".//{*}si"):
                shared_strings.append("".join(t.text or "" for t in si.findall(".//{*}t")))

        sheet_name = "xl/worksheets/sheet1.xml"
        if sheet_name not in names:
            sheets = sorted(n for n in names if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
            if not sheets:
                return []
            sheet_name = sheets[0]

        root = ET.fromstring(zf.read(sheet_name))
        rows: list[list[Any]] = []
        for row_el in root.findall(".//{*}sheetData/{*}row"):
            row_vals: list[str] = []
            for c_el in row_el.findall("{*}c"):
                ref = c_el.attrib.get("r", "")
                col_idx = _col_letters_to_index(ref) if ref else len(row_vals)
                while len(row_vals) < col_idx:
                    row_vals.append("")
                c_type = c_el.attrib.get("t", "")
                val = ""
                if c_type == "inlineStr":
                    val = "".join(t.text or "" for t in c_el.findall(".//{*}t"))
                else:
                    v_el = c_el.find("{*}v")
                    raw_v = v_el.text if v_el is not None and v_el.text is not None else ""
                    if c_type == "s" and raw_v.isdigit():
                        idx = int(raw_v)
                        val = shared_strings[idx] if 0 <= idx < len(shared_strings) else raw_v
                    elif c_type == "b":
                        val = "TRUE" if raw_v == "1" else "FALSE"
                    else:
                        val = raw_v
                row_vals.append(val)
            rows.append(row_vals)
        return rows


def _write_xlsx_stdlib(dst_path: Path, rows: list[list[Any]]) -> Path:
    """Write a valid single-sheet XLSX workbook using Python stdlib only."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    row_xml: list[str] = []
    for r_idx, row in enumerate(rows, start=1):
        cells: list[str] = []
        for c_idx, val in enumerate(row):
            ref = f"{_col_index_to_letters(c_idx)}{r_idx}"
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                cells.append(f'<c r="{ref}"><v>{val}</v></c>')
            else:
                s = html_lib.escape(_cell_str(val))
                cells.append(f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{s}</t></is></c>')
        row_xml.append(f'<row r="{r_idx}">{"".join(cells)}</row>')

    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"<sheetData>{''.join(row_xml)}</sheetData>"
        "</worksheet>"
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet1.xml"/></Relationships>'
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/></Relationships>'
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        "</Types>"
    )
    with zipfile.ZipFile(dst_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return dst_path


def _read_ods_stdlib(src_path: Path) -> list[list[Any]]:
    """Read first table of an ODS spreadsheet using Python stdlib only."""
    with zipfile.ZipFile(src_path, "r") as zf:
        if "content.xml" not in zf.namelist():
            return []
        root = ET.fromstring(zf.read("content.xml"))
    table_ns = "urn:oasis:names:tc:opendocument:xmlns:table:1.0"
    tables = root.findall(f".//{{{table_ns}}}table")
    if not tables:
        return []
    rows: list[list[Any]] = []
    for tr in tables[0].findall(f"{{{table_ns}}}table-row"):
        row_vals: list[str] = []
        for tc in tr.findall(f"{{{table_ns}}}table-cell"):
            rep = int(tc.attrib.get(f"{{{table_ns}}}number-columns-repeated", "1") or "1")
            text = "".join(tc.itertext()).strip()
            if not text and rep > 32:
                continue
            row_vals.extend([text] * min(rep, 256))
        while row_vals and row_vals[-1] == "":
            row_vals.pop()
        if row_vals:
            rows.append(row_vals)
    return rows


def _write_ods_stdlib(dst_path: Path, rows: list[list[Any]]) -> Path:
    """Write a valid ODS spreadsheet using Python stdlib only."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    row_xml: list[str] = []
    for row in rows:
        cells = "".join(
            f'<table:table-cell office:value-type="string"><text:p>{html_lib.escape(_cell_str(v))}</text:p></table:table-cell>'
            for v in row
        )
        row_xml.append(f"<table:table-row>{cells}</table:table-row>")
    content_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<office:document-content '
        'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" office:version="1.2">'
        f'<office:body><office:spreadsheet><table:table table:name="Sheet1">{"".join(row_xml)}</table:table></office:spreadsheet></office:body>'
        "</office:document-content>"
    )
    manifest_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<manifest:manifest xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0" manifest:version="1.2">'
        '<manifest:file-entry manifest:full-path="/" manifest:media-type="application/vnd.oasis.opendocument.spreadsheet"/>'
        '<manifest:file-entry manifest:full-path="content.xml" manifest:media-type="text/xml"/>'
        "</manifest:manifest>"
    )
    with zipfile.ZipFile(dst_path, "w") as zf:
        zf.writestr("mimetype", "application/vnd.oasis.opendocument.spreadsheet", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/manifest.xml", manifest_xml, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("content.xml", content_xml, compress_type=zipfile.ZIP_DEFLATED)
    return dst_path


class _HTMLTableParser(HTMLParser):
    """Extract rows from the first HTML <table>."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self._in_table = False
        self._done_table = False
        self._in_row = False
        self._in_cell = False
        self._row: list[str] = []
        self._cell: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._done_table:
            return
        t = tag.lower()
        if t == "table":
            self._in_table = True
        elif t == "tr" and self._in_table:
            self._in_row = True
            self._row = []
        elif t in ("td", "th") and self._in_row:
            self._in_cell = True
            self._cell = []

    def handle_endtag(self, tag: str) -> None:
        if self._done_table:
            return
        t = tag.lower()
        if t in ("td", "th") and self._in_cell:
            self._row.append("".join(self._cell).strip())
            self._in_cell = False
        elif t == "tr" and self._in_row:
            if self._row:
                self.rows.append(self._row)
            self._in_row = False
        elif t == "table" and self._in_table:
            self._in_table = False
            self._done_table = True

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._cell.append(data)


def _cell_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, (dict, list)):
        return json.dumps(val, ensure_ascii=False)
    return str(val)


def _read_rows(src_path: Path, src_ext: str) -> list[list[Any]]:
    if src_ext == "xlsx":
        if _has_module("openpyxl"):
            import openpyxl

            wb = openpyxl.load_workbook(str(src_path), read_only=True, data_only=True)
            try:
                ws = wb.active
                if ws is None:
                    return []
                return [list(row) for row in ws.iter_rows(values_only=True)]
            finally:
                wb.close()
        return _read_xlsx_stdlib(src_path)

    if src_ext == "ods":
        if _has_module("odf"):
            from odf.opendocument import load
            from odf.table import Table, TableCell, TableRow
            from odf.text import P

            doc = load(str(src_path))
            tables = doc.getElementsByType(Table)
            if not tables:
                return []
            rows: list[list[Any]] = []
            for tr in tables[0].getElementsByType(TableRow):
                row_vals: list[str] = []
                for tc in tr.getElementsByType(TableCell):
                    rep = int(tc.getAttribute("numbercolumnsrepeated") or 1)
                    ps = tc.getElementsByType(P)
                    text = "\n".join("".join(str(n) for n in p.childNodes) for p in ps).strip()
                    if not text and rep > 32:
                        continue
                    row_vals.extend([text] * min(rep, 256))
                while row_vals and row_vals[-1] == "":
                    row_vals.pop()
                if row_vals:
                    rows.append(row_vals)
            return rows
        return _read_ods_stdlib(src_path)

    if src_ext in ("csv", "tsv"):
        delim = "\t" if src_ext == "tsv" else ","
        raw = src_path.read_text(encoding="utf-8-sig", errors="replace")
        return [row for row in csv.reader(io.StringIO(raw), delimiter=delim)]

    if src_ext in ("json", "jsonl", "ndjson"):
        raw = src_path.read_text(encoding="utf-8-sig", errors="replace")
        if src_ext in ("jsonl", "ndjson"):
            data: Any = [json.loads(ln) for ln in raw.splitlines() if ln.strip()]
        else:
            data = json.loads(raw)
        if isinstance(data, list):
            if not data:
                return []
            if all(isinstance(item, dict) for item in data):
                headers: list[str] = []
                seen: set[str] = set()
                for item in data:
                    for k in item:
                        sk = str(k)
                        if sk not in seen:
                            seen.add(sk)
                            headers.append(sk)
                rows = [headers]
                for item in data:
                    rows.append([item.get(h, "") for h in headers])
                return rows
            if all(isinstance(item, list) for item in data):
                return data
            return [["value"], *[[item] for item in data]]
        if isinstance(data, dict):
            return [["key", "value"], *[[k, v] for k, v in data.items()]]
        return [["value"], [data]]

    if src_ext == "html":
        parser = _HTMLTableParser()
        parser.feed(src_path.read_text(encoding="utf-8-sig", errors="replace"))
        return parser.rows

    if src_ext == "md":
        lines = [ln.strip() for ln in src_path.read_text(encoding="utf-8-sig", errors="replace").splitlines()]
        rows = []
        for ln in lines:
            if not ln or "|" not in ln:
                continue
            cells = [c.strip() for c in ln.strip("|").split("|")]
            if all(set(c) <= set("-: ") for c in cells):
                continue
            rows.append(cells)
        return rows

    if src_ext == "parquet":
        import pyarrow.parquet as pq

        table = pq.read_table(str(src_path))
        cols = table.column_names
        data_dict = table.to_pydict()
        num_rows = table.num_rows
        rows = [cols]
        for idx in range(num_rows):
            rows.append([data_dict[c][idx] for c in cols])
        return rows

    raise RuntimeError(f"Unsupported spreadsheet input format: {src_ext}")


def _write_rows(dst_path: Path, dst_ext: str, rows: list[list[Any]]) -> Path:
    dst_path.parent.mkdir(parents=True, exist_ok=True)

    if dst_ext == "xlsx":
        if _has_module("openpyxl"):
            import openpyxl

            wb = openpyxl.Workbook(write_only=True)
            ws = wb.create_sheet("Sheet1")
            for row in rows:
                ws.append([v if not isinstance(v, (dict, list)) else json.dumps(v, ensure_ascii=False) for v in row])
            wb.save(str(dst_path))
            wb.close()
            return dst_path
        return _write_xlsx_stdlib(dst_path, rows)

    if dst_ext == "ods":
        if _has_module("odf"):
            from odf.opendocument import OpenDocumentSpreadsheet
            from odf.table import Table, TableCell, TableRow
            from odf.text import P

            doc = OpenDocumentSpreadsheet()
            table = Table(name="Sheet1")
            for row in rows:
                tr = TableRow()
                for val in row:
                    tc = TableCell(valuetype="string")
                    tc.addElement(P(text=_cell_str(val)))
                    tr.addElement(tc)
                table.addElement(tr)
            doc.spreadsheet.addElement(table)
            doc.save(str(dst_path))
            return dst_path
        return _write_ods_stdlib(dst_path, rows)

    if dst_ext in ("csv", "tsv"):
        delim = "\t" if dst_ext == "tsv" else ","
        buf = io.StringIO()
        writer = csv.writer(buf, delimiter=delim, lineterminator="\n")
        for row in rows:
            writer.writerow([_cell_str(v) for v in row])
        dst_path.write_text(buf.getvalue(), encoding="utf-8")
        return dst_path

    if dst_ext in ("json", "jsonl", "ndjson"):
        if not rows:
            dst_path.write_text("[]\n" if dst_ext == "json" else "", encoding="utf-8")
            return dst_path
        headers = [_cell_str(h) or f"col_{i + 1}" for i, h in enumerate(rows[0])]
        records = [
            {headers[i]: (row[i] if i < len(row) else "") for i in range(len(headers))}
            for row in rows[1:]
        ]
        if dst_ext == "json":
            dst_path.write_text(json.dumps(records, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        else:
            dst_path.write_text(
                "\n".join(json.dumps(rec, ensure_ascii=False) for rec in records) + "\n",
                encoding="utf-8",
            )
        return dst_path

    if dst_ext == "html":
        parts = [
            "<!DOCTYPE html><html><head><meta charset=\"utf-8\">",
            "<style>table{border-collapse:collapse}th,td{border:1px solid #ccc;padding:4px 8px}</style>",
            "</head><body><table>",
        ]
        for idx, row in enumerate(rows):
            tag = "th" if idx == 0 else "td"
            cells = "".join(f"<{tag}>{html_lib.escape(_cell_str(v))}</{tag}>" for v in row)
            parts.append(f"<tr>{cells}</tr>")
        parts.append("</table></body></html>\n")
        dst_path.write_text("\n".join(parts), encoding="utf-8")
        return dst_path

    if dst_ext == "md":
        if not rows:
            dst_path.write_text("", encoding="utf-8")
            return dst_path
        width = max(len(r) for r in rows)
        norm_rows = [[_cell_str(r[i] if i < len(r) else "").replace("|", "\\|") for i in range(width)] for r in rows]
        lines = ["| " + " | ".join(norm_rows[0]) + " |", "| " + " | ".join(["---"] * width) + " |"]
        for r in norm_rows[1:]:
            lines.append("| " + " | ".join(r) + " |")
        dst_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return dst_path

    if dst_ext == "parquet":
        import pyarrow as pa
        import pyarrow.parquet as pq

        if not rows:
            table = pa.table({})
        else:
            headers = [_cell_str(h) or f"col_{i + 1}" for i, h in enumerate(rows[0])]
            cols: dict[str, list[str]] = {h: [] for h in headers}
            for row in rows[1:]:
                for i, h in enumerate(headers):
                    cols[h].append(_cell_str(row[i] if i < len(row) else ""))
            table = pa.table(cols)
        pq.write_table(table, str(dst_path))
        return dst_path

    raise RuntimeError(f"Unsupported spreadsheet output format: {dst_ext}")


class SpreadsheetHandler(BaseFormatHandler):
    """Spreadsheet converter for XLSX, ODS, CSV, TSV, JSON, JSONL, HTML, MD, optional Parquet/LibreOffice."""

    id: str = "spreadsheet"
    priority: int = 50

    def is_available(self) -> bool:
        return True

    def _supported_formats(self) -> list[str]:
        # XLSX and ODS now work out of the box via stdlib XML/ZIP fallbacks!
        fmts = ["xlsx", "ods", "csv", "tsv", "json", "jsonl", "ndjson", "html", "md"]
        if _has_module("pyarrow"):
            fmts.append("parquet")
        return fmts

    def discover_edges(self, registry) -> list[ConversionEdge]:
        fmts = self._supported_formats()
        tabular_exts = frozenset({"xlsx", "ods", "csv", "tsv", "parquet"})
        edges: list[ConversionEdge] = []
        for src in fmts:
            for dst in fmts:
                if src == dst:
                    continue
                # Only handle tabular formats directly or bridge between a tabular format and json/html/md;
                # leave non-tabular md <-> html <-> json conversions to DocumentHandler / DataTextHandler.
                if src not in tabular_exts and dst not in tabular_exts:
                    continue
                cost = 1.0 if src in tabular_exts and dst in tabular_exts else 1.2
                edges.append(ConversionEdge(src=src, dst=dst, handler_id=self.id, cost=cost, is_lossless=True))
        if shutil.which("soffice") or shutil.which("libreoffice"):
            for src in ("xls", "xlsx", "ods"):
                for dst in ("pdf", "xlsx", "ods", "csv"):
                    if src != dst:
                        edges.append(ConversionEdge(src=src, dst=dst, handler_id=self.id, cost=1.5))
        return edges

    def convert(self, ctx: ConversionContext) -> Path:
        src_ext = _norm(ctx.src_ext or ctx.src_path.suffix)
        dst_ext = _norm(ctx.dst_ext or ctx.dst_path.suffix)
        if src_ext == "xls" or (dst_ext == "pdf" and src_ext in ("xls", "xlsx", "ods")):
            soffice = ctx.options.get("soffice_path") or shutil.which("soffice") or shutil.which("libreoffice")
            if not soffice:
                raise RuntimeError(f"LibreOffice (soffice) is required for {src_ext} -> {dst_ext}")
            out_dir = ctx.dst_path.parent
            out_dir.mkdir(parents=True, exist_ok=True)
            opts = ctx.options or {}
            run_cancellable_cli(
                [str(soffice), "--headless", "--convert-to", dst_ext, "--outdir", str(out_dir), str(ctx.src_path)],
                cancel_event=ctx.cancel_event,
                timeout=180.0,
                error_prefix="LibreOffice spreadsheet failed",
                register_process=opts.get("_register_process"),
                unregister_process=opts.get("_unregister_process"),
            )
            produced = out_dir / f"{ctx.src_path.stem}.{dst_ext}"
            if produced.is_file() and produced != ctx.dst_path:
                produced.replace(ctx.dst_path)
            if ctx.progress_cb is not None:
                ctx.progress_cb(100)
            return ctx.dst_path

        if ctx.progress_cb is not None:
            ctx.progress_cb(10)
        rows = _read_rows(ctx.src_path, src_ext)
        if ctx.cancel_event is not None and ctx.cancel_event.is_set():
            raise RuntimeError("Conversion cancelled")
        if ctx.progress_cb is not None:
            ctx.progress_cb(60)
        out = _write_rows(ctx.dst_path, dst_ext, rows)
        if ctx.progress_cb is not None:
            ctx.progress_cb(100)
        return out
