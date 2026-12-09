"""Spreadsheet format handler: streaming openpyxl, odfpy, stdlib CSV/TSV/JSON/HTML/MD, optional Parquet."""

from __future__ import annotations

import csv
import html as html_lib
from html.parser import HTMLParser
import importlib.util
import io
import json
from pathlib import Path
from typing import Any

from ggu_vdod.converter.handlers.base import BaseFormatHandler
from ggu_vdod.converter.models import ConversionContext, ConversionEdge


def _norm(ext: str) -> str:
    return ext.strip().lstrip(".").lower()


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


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
        import openpyxl

        wb = openpyxl.load_workbook(str(src_path), read_only=True, data_only=True)
        try:
            ws = wb.active
            if ws is None:
                return []
            return [list(row) for row in ws.iter_rows(values_only=True)]
        finally:
            wb.close()

    if src_ext == "ods":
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
                    # Skip trailing empty repeated cells common in Calc exports.
                    continue
                row_vals.extend([text] * min(rep, 256))
            while row_vals and row_vals[-1] == "":
                row_vals.pop()
            if row_vals:
                rows.append(row_vals)
        return rows

    if src_ext in ("csv", "tsv"):
        delim = "\t" if src_ext == "tsv" else ","
        raw = src_path.read_text(encoding="utf-8-sig", errors="replace")
        return [row for row in csv.reader(io.StringIO(raw), delimiter=delim)]

    if src_ext == "json":
        data = json.loads(src_path.read_text(encoding="utf-8-sig"))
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
        import openpyxl

        wb = openpyxl.Workbook(write_only=True)
        ws = wb.create_sheet("Sheet1")
        for row in rows:
            ws.append([v if not isinstance(v, (dict, list)) else json.dumps(v, ensure_ascii=False) for v in row])
        wb.save(str(dst_path))
        wb.close()
        return dst_path

    if dst_ext == "ods":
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

    if dst_ext in ("csv", "tsv"):
        delim = "\t" if dst_ext == "tsv" else ","
        buf = io.StringIO()
        writer = csv.writer(buf, delimiter=delim, lineterminator="\n")
        for row in rows:
            writer.writerow([_cell_str(v) for v in row])
        dst_path.write_text(buf.getvalue(), encoding="utf-8")
        return dst_path

    if dst_ext == "json":
        if not rows:
            dst_path.write_text("[]\n", encoding="utf-8")
            return dst_path
        headers = [_cell_str(h) or f"col_{i + 1}" for i, h in enumerate(rows[0])]
        records = []
        for row in rows[1:]:
            rec = {headers[i]: (row[i] if i < len(row) else "") for i in range(len(headers))}
            records.append(rec)
        dst_path.write_text(json.dumps(records, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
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
    """Streaming spreadsheet converter for XLSX, ODS, CSV, TSV, JSON, HTML, MD, and Parquet."""

    id: str = "spreadsheet"
    priority: int = 50

    def is_available(self) -> bool:
        return True  # Stdlib CSV/TSV/JSON/HTML/MD are always available.

    def _supported_formats(self) -> list[str]:
        fmts = ["csv", "tsv", "json", "html", "md"]
        if _has_module("openpyxl"):
            fmts.append("xlsx")
        if _has_module("odf"):
            fmts.append("ods")
        if _has_module("pyarrow"):
            fmts.append("parquet")
        return fmts

    def discover_edges(self, registry) -> list[ConversionEdge]:
        fmts = self._supported_formats()
        edges: list[ConversionEdge] = []
        for src in fmts:
            for dst in fmts:
                if src == dst:
                    continue
                cost = 1.0 if src in ("xlsx", "ods", "csv", "tsv") and dst in ("xlsx", "ods", "csv", "tsv") else 1.2
                edges.append(ConversionEdge(src=src, dst=dst, handler_id=self.id, cost=cost))
        return edges

    def convert(self, ctx: ConversionContext) -> Path:
        src_ext = _norm(ctx.src_ext or ctx.src_path.suffix)
        dst_ext = _norm(ctx.dst_ext or ctx.dst_path.suffix)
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
