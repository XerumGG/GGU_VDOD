"""Database format handler: stdlib sqlite3 for .db/.sqlite/.itdb <-> .sql, .json, .jsonl, .csv(.zip), .tsv, .xlsx, .html, .md."""

from __future__ import annotations

import base64
import csv
import html as html_lib
import importlib.util
import io
import json
from pathlib import Path
import re
import sqlite3
from typing import Any, Iterable
import zipfile

from ggu_vdod.converter.handlers.base import BaseFormatHandler
from ggu_vdod.converter.handlers.spreadsheet_handler import _read_xlsx_stdlib, _write_xlsx_stdlib
from ggu_vdod.converter.models import ConversionContext, ConversionEdge

_SQLITE_EXTS = ("db", "sqlite", "itdb")
_BATCH_SIZE = 1000


def _norm(ext: str) -> str:
    return ext.strip().lstrip(".").lower()


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def _quote_ident(name: str) -> str:
    """Safely quote a SQLite identifier by doubling embedded double-quotes."""
    return '"' + str(name).replace('"', '""') + '"'


def _safe_table_name(name: str, fallback: str = "data") -> str:
    cleaned = re.sub(r"[^\w]", "_", str(name or "").strip())
    return cleaned or fallback


def _get_user_tables(conn: sqlite3.Connection) -> list[str]:
    cur = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY rowid"
    )
    return [row[0] for row in cur.fetchall()]


def _batch_insert(
    conn: sqlite3.Connection,
    table: str,
    columns: list[str],
    rows: Iterable[tuple[Any, ...]],
) -> None:
    if not columns:
        return
    quoted_table = _quote_ident(table)
    col_defs = ", ".join(f"{_quote_ident(c)} TEXT" for c in columns)
    col_list = ", ".join(_quote_ident(c) for c in columns)
    placeholders = ", ".join("?" for _ in columns)

    conn.execute(f"DROP TABLE IF EXISTS {quoted_table}")
    conn.execute(f"CREATE TABLE {quoted_table} ({col_defs})")
    insert_sql = f"INSERT INTO {quoted_table} ({col_list}) VALUES ({placeholders})"

    batch: list[tuple[Any, ...]] = []
    for row in rows:
        batch.append(row)
        if len(batch) >= _BATCH_SIZE:
            conn.executemany(insert_sql, batch)
            batch.clear()
    if batch:
        conn.executemany(insert_sql, batch)


def _cell_for_sqlite(val: Any) -> Any:
    if val is None or isinstance(val, (str, int, float, bytes)):
        return val
    return json.dumps(val, ensure_ascii=False)


class DatabaseHandler(BaseFormatHandler):
    """Converter for SQLite databases (.db, .sqlite, .itdb) and SQL/JSON/JSONL/CSV/TSV/XLSX/HTML/MD."""

    id: str = "database"
    priority: int = 50

    def is_available(self) -> bool:
        return True

    def discover_edges(self, registry) -> list[ConversionEdge]:
        edges: list[ConversionEdge] = []
        bidi_targets = ("sql", "json", "jsonl", "csv", "tsv", "xlsx")
        export_only = ("html", "md")

        for db_ext in _SQLITE_EXTS:
            for other in bidi_targets:
                edges.append(ConversionEdge(src=db_ext, dst=other, handler_id=self.id, cost=1.0, is_lossless=True))
                edges.append(ConversionEdge(src=other, dst=db_ext, handler_id=self.id, cost=1.0, is_lossless=True))
            for other in export_only:
                edges.append(ConversionEdge(src=db_ext, dst=other, handler_id=self.id, cost=1.2))
            for other_db in _SQLITE_EXTS:
                if db_ext != other_db:
                    edges.append(ConversionEdge(src=db_ext, dst=other_db, handler_id=self.id, cost=0.5, is_remux=True, is_lossless=True))
        return edges

    def convert(self, ctx: ConversionContext) -> Path:
        src_ext = _norm(ctx.src_ext or ctx.src_path.suffix)
        dst_ext = _norm(ctx.dst_ext or ctx.dst_path.suffix)
        ctx.dst_path.parent.mkdir(parents=True, exist_ok=True)

        if src_ext in _SQLITE_EXTS and dst_ext in _SQLITE_EXTS:
            import shutil

            shutil.copy2(ctx.src_path, ctx.dst_path)
            if ctx.progress_cb is not None:
                ctx.progress_cb(100)
            return ctx.dst_path

        if src_ext in _SQLITE_EXTS:
            return self._export_sqlite(ctx, dst_ext)
        if dst_ext in _SQLITE_EXTS:
            return self._import_sqlite(ctx, src_ext)
        raise RuntimeError(f"Unsupported database conversion: {src_ext} -> {dst_ext}")

    def _export_sqlite(self, ctx: ConversionContext, dst_ext: str) -> Path:
        conn = sqlite3.connect(str(ctx.src_path))
        try:
            if dst_ext == "sql":
                with ctx.dst_path.open("w", encoding="utf-8") as f:
                    for line in conn.iterdump():
                        f.write(f"{line}\n")
                if ctx.progress_cb is not None:
                    ctx.progress_cb(100)
                return ctx.dst_path

            tables = _get_user_tables(conn)

            if dst_ext in ("json", "jsonl"):
                payload: dict[str, list[dict[str, Any]]] = {}
                for table in tables:
                    if ctx.cancel_event is not None and ctx.cancel_event.is_set():
                        raise RuntimeError("Conversion cancelled")
                    cur = conn.execute(f"SELECT * FROM {_quote_ident(table)}")
                    cols = [desc[0] for desc in (cur.description or ())]
                    payload[table] = [dict(zip(cols, row, strict=False)) for row in cur.fetchall()]
                default_enc = lambda o: base64.b64encode(o).decode("ascii") if isinstance(o, (bytes, bytearray, memoryview)) else str(o)
                if dst_ext == "json":
                    ctx.dst_path.write_text(
                        json.dumps(payload, indent=2, ensure_ascii=False, default=default_enc) + "\n",
                        encoding="utf-8",
                    )
                else:
                    lines: list[str] = []
                    for tbl, rows in payload.items():
                        for r in rows:
                            lines.append(json.dumps({"_table": tbl, **r}, ensure_ascii=False, default=default_enc))
                    ctx.dst_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
                if ctx.progress_cb is not None:
                    ctx.progress_cb(100)
                return ctx.dst_path

            if dst_ext in ("csv", "tsv"):
                delim = "\t" if dst_ext == "tsv" else ","
                if len(tables) <= 1:
                    buf = io.StringIO()
                    if tables:
                        cur = conn.execute(f"SELECT * FROM {_quote_ident(tables[0])}")
                        cols = [desc[0] for desc in (cur.description or ())]
                        writer = csv.writer(buf, delimiter=delim, lineterminator="\n")
                        writer.writerow(cols)
                        writer.writerows(cur.fetchall())
                    ctx.dst_path.write_text(buf.getvalue(), encoding="utf-8")
                    if ctx.progress_cb is not None:
                        ctx.progress_cb(100)
                    return ctx.dst_path

                zip_path = ctx.dst_path if ctx.dst_path.suffix.lower() == ".zip" else ctx.dst_path.with_suffix(".zip")
                with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    for table in tables:
                        if ctx.cancel_event is not None and ctx.cancel_event.is_set():
                            raise RuntimeError("Conversion cancelled")
                        cur = conn.execute(f"SELECT * FROM {_quote_ident(table)}")
                        cols = [desc[0] for desc in (cur.description or ())]
                        buf = io.StringIO()
                        writer = csv.writer(buf, delimiter=delim, lineterminator="\n")
                        writer.writerow(cols)
                        writer.writerows(cur.fetchall())
                        zf.writestr(f"{table}.{dst_ext}", buf.getvalue())
                if ctx.progress_cb is not None:
                    ctx.progress_cb(100)
                return zip_path

            if dst_ext == "xlsx":
                if _has_module("openpyxl"):
                    import openpyxl

                    wb = openpyxl.Workbook(write_only=True)
                    used_names: set[str] = set()
                    for idx, table in enumerate(tables):
                        if ctx.cancel_event is not None and ctx.cancel_event.is_set():
                            raise RuntimeError("Conversion cancelled")
                        title = re.sub(r"[\[\]:*?/\\]", "_", table)[:31] or f"Table_{idx + 1}"
                        if title in used_names:
                            title = f"{title[:27]}_{idx + 1}"
                        used_names.add(title)
                        ws = wb.create_sheet(title=title)
                        cur = conn.execute(f"SELECT * FROM {_quote_ident(table)}")
                        cols = [desc[0] for desc in (cur.description or ())]
                        if cols:
                            ws.append(cols)
                        while True:
                            chunk = cur.fetchmany(_BATCH_SIZE)
                            if not chunk:
                                break
                            for row in chunk:
                                ws.append(list(row))
                    if not tables:
                        wb.create_sheet(title="Empty")
                    wb.save(str(ctx.dst_path))
                    wb.close()
                else:
                    rows_out: list[list[Any]] = []
                    if tables:
                        cur = conn.execute(f"SELECT * FROM {_quote_ident(tables[0])}")
                        cols = [desc[0] for desc in (cur.description or ())]
                        if cols:
                            rows_out.append(cols)
                        rows_out.extend(list(r) for r in cur.fetchall())
                    _write_xlsx_stdlib(ctx.dst_path, rows_out)
                if ctx.progress_cb is not None:
                    ctx.progress_cb(100)
                return ctx.dst_path

            if dst_ext in ("html", "md"):
                parts: list[str] = []
                if dst_ext == "html":
                    parts.append(
                        '<!DOCTYPE html><html><head><meta charset="utf-8">'
                        "<style>table{border-collapse:collapse;margin:12px 0}th,td{border:1px solid #ccc;padding:4px 8px}</style>"
                        "</head><body>"
                    )
                for table in tables:
                    cur = conn.execute(f"SELECT * FROM {_quote_ident(table)}")
                    cols = [desc[0] for desc in (cur.description or ())]
                    rows = cur.fetchall()
                    if dst_ext == "html":
                        parts.append(f"<h2>{html_lib.escape(table)}</h2><table><tr>")
                        parts.extend(f"<th>{html_lib.escape(c)}</th>" for c in cols)
                        parts.append("</tr>")
                        for r in rows:
                            parts.append("<tr>" + "".join(f"<td>{html_lib.escape(str(v if v is not None else ''))}</td>" for v in r) + "</tr>")
                        parts.append("</table>")
                    else:
                        parts.append(f"## {table}\n")
                        if cols:
                            parts.append("| " + " | ".join(cols) + " |")
                            parts.append("| " + " | ".join(["---"] * len(cols)) + " |")
                            for r in rows:
                                parts.append("| " + " | ".join(str(v if v is not None else "").replace("|", "\\|") for v in r) + " |")
                        parts.append("")
                if dst_ext == "html":
                    parts.append("</body></html>\n")
                ctx.dst_path.write_text("\n".join(parts) + "\n", encoding="utf-8")
                if ctx.progress_cb is not None:
                    ctx.progress_cb(100)
                return ctx.dst_path

            raise RuntimeError(f"Unsupported SQLite export target: {dst_ext}")
        finally:
            conn.close()

    def _import_sqlite(self, ctx: ConversionContext, src_ext: str) -> Path:
        if ctx.dst_path.exists():
            ctx.dst_path.unlink()
        conn = sqlite3.connect(str(ctx.dst_path))
        try:
            if src_ext == "sql":
                script = ctx.src_path.read_text(encoding="utf-8-sig", errors="replace")
                conn.executescript(script)
                conn.commit()
                if ctx.progress_cb is not None:
                    ctx.progress_cb(100)
                return ctx.dst_path

            if src_ext in ("json", "jsonl"):
                raw = ctx.src_path.read_text(encoding="utf-8-sig")
                data = [json.loads(ln) for ln in raw.splitlines() if ln.strip()] if src_ext == "jsonl" else json.loads(raw)
                with conn:
                    if isinstance(data, dict) and data and all(isinstance(v, list) for v in data.values()):
                        for tbl, records in data.items():
                            self._insert_json_records(conn, _safe_table_name(tbl), records)
                    elif isinstance(data, list):
                        self._insert_json_records(conn, _safe_table_name(ctx.src_path.stem), data)
                    elif isinstance(data, dict):
                        _batch_insert(
                            conn,
                            _safe_table_name(ctx.src_path.stem),
                            ["key", "value"],
                            [(str(k), _cell_for_sqlite(v)) for k, v in data.items()],
                        )
                    else:
                        _batch_insert(conn, "data", ["value"], [(_cell_for_sqlite(data),)])
                if ctx.progress_cb is not None:
                    ctx.progress_cb(100)
                return ctx.dst_path

            if src_ext in ("csv", "tsv"):
                delim = "\t" if src_ext == "tsv" else ","
                raw = ctx.src_path.read_text(encoding="utf-8-sig", errors="replace")
                reader = csv.reader(io.StringIO(raw), delimiter=delim)
                headers = next(reader, None)
                if headers:
                    cols = [h or f"col_{i + 1}" for i, h in enumerate(headers)]
                    width = len(cols)
                    with conn:
                        _batch_insert(
                            conn,
                            _safe_table_name(ctx.src_path.stem),
                            cols,
                            (tuple((r[i] if i < len(r) else "") for i in range(width)) for r in reader),
                        )
                if ctx.progress_cb is not None:
                    ctx.progress_cb(100)
                return ctx.dst_path

            if src_ext == "xlsx":
                if _has_module("openpyxl"):
                    import openpyxl

                    wb = openpyxl.load_workbook(str(ctx.src_path), read_only=True, data_only=True)
                    try:
                        with conn:
                            for sheet_name in wb.sheetnames:
                                ws = wb[sheet_name]
                                row_iter = ws.iter_rows(values_only=True)
                                headers = next(row_iter, None)
                                if not headers:
                                    continue
                                cols = [str(h) if h is not None else f"col_{i + 1}" for i, h in enumerate(headers)]
                                width = len(cols)
                                _batch_insert(
                                    conn,
                                    _safe_table_name(sheet_name),
                                    cols,
                                    (
                                        tuple(_cell_for_sqlite(r[i] if i < len(r) else None) for i in range(width))
                                        for r in row_iter
                                    ),
                                )
                    finally:
                        wb.close()
                else:
                    rows = _read_xlsx_stdlib(ctx.src_path)
                    if rows:
                        cols = [str(h) if h else f"col_{i + 1}" for i, h in enumerate(rows[0])]
                        width = len(cols)
                        with conn:
                            _batch_insert(
                                conn,
                                _safe_table_name(ctx.src_path.stem),
                                cols,
                                (tuple(_cell_for_sqlite(r[i] if i < len(r) else None) for i in range(width)) for r in rows[1:]),
                            )
                if ctx.progress_cb is not None:
                    ctx.progress_cb(100)
                return ctx.dst_path

            raise RuntimeError(f"Unsupported SQLite import source: {src_ext}")
        finally:
            conn.close()

    def _insert_json_records(
        self, conn: sqlite3.Connection, table: str, records: list[Any]
    ) -> None:
        if not records:
            _batch_insert(conn, table, ["value"], [])
            return
        if all(isinstance(r, dict) for r in records):
            cols: list[str] = []
            seen: set[str] = set()
            for r in records:
                for k in r:
                    sk = str(k)
                    if sk not in seen:
                        seen.add(sk)
                        cols.append(sk)
            _batch_insert(
                conn,
                table,
                cols,
                (tuple(_cell_for_sqlite(r.get(c)) for c in cols) for r in records),
            )
        else:
            _batch_insert(
                conn,
                table,
                ["value"],
                ((_cell_for_sqlite(r),) for r in records),
            )
