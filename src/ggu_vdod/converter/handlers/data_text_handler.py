"""Pure-Python data/text/config converter (<10ms) + Base64 + optional Pygments Code->HTML."""

from __future__ import annotations

import base64
import configparser
import csv
import html as html_lib
from html.parser import HTMLParser
import importlib.util
import io
import json
from pathlib import Path
import re
from typing import Any
import xml.etree.ElementTree as ET

from ggu_vdod.converter.handlers.base import BaseFormatHandler
from ggu_vdod.converter.models import ConversionContext, ConversionEdge, FormatCategory

_CORE_FORMATS = ("json", "yaml", "toml", "xml", "csv", "tsv", "ini", "md", "html", "txt")
_STRUCTURED_FORMATS = frozenset({"json", "yaml", "toml", "xml", "csv", "tsv", "ini"})
_FALLBACK_CODE_EXTS = (
    "py", "js", "ts", "jsx", "tsx", "rs", "go", "c", "cpp", "h", "hpp",
    "java", "cs", "rb", "php", "sh", "ps1", "sql", "css", "scss", "lua", "swift", "kt",
)


def _norm(ext: str) -> str:
    return ext.strip().lstrip(".").lower()


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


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


def _xml_to_python(elem: ET.Element) -> Any:
    children = list(elem)
    if not children:
        text = (elem.text or "").strip()
        if elem.attrib:
            out: dict[str, Any] = {f"@{k}": v for k, v in elem.attrib.items()}
            if text:
                out["#text"] = text
            return out
        return text
    grouped: dict[str, list[Any]] = {}
    for ch in children:
        grouped.setdefault(ch.tag, []).append(_xml_to_python(ch))
    result: dict[str, Any] = {f"@{k}": v for k, v in elem.attrib.items()}
    for tag, vals in grouped.items():
        result[tag] = vals[0] if len(vals) == 1 else vals
    return result


def _parse_yaml_scalar(token: str) -> Any:
    t = token.strip()
    if t in ("", "null", "Null", "NULL", "~"):
        return None
    if t in ("true", "True", "TRUE"):
        return True
    if t in ("false", "False", "FALSE"):
        return False
    if (t.startswith('"') and t.endswith('"')) or (t.startswith("'") and t.endswith("'")):
        return t[1:-1]
    if re.fullmatch(r"-?\d+", t):
        return int(t)
    if re.fullmatch(r"-?\d+\.\d+", t):
        return float(t)
    if (t.startswith("[") and t.endswith("]")) or (t.startswith("{") and t.endswith("}")):
        try:
            return json.loads(t)
        except Exception:
            pass
    return t


def _pure_yaml_load(text: str) -> Any:
    """Lightweight pure-Python YAML subset parser for common mappings and lists."""
    lines = [
        ln.rstrip()
        for ln in text.splitlines()
        if ln.strip() and not ln.lstrip().startswith("#") and ln.strip() not in ("---", "...")
    ]
    if not lines:
        return {}

    def _parse_block(idx: int, min_indent: int) -> tuple[Any, int]:
        first = lines[idx]
        first_indent = len(first) - len(first.lstrip(" "))
        first_stripped = first.lstrip(" ")
        is_list = first_stripped == "-" or first_stripped.startswith("- ")
        if is_list:
            items: list[Any] = []
            while idx < len(lines):
                ln = lines[idx]
                ind = len(ln) - len(ln.lstrip(" "))
                if ind < min_indent:
                    break
                stripped = ln.lstrip(" ")
                if stripped != "-" and not stripped.startswith("- "):
                    break
                rest = "" if stripped == "-" else stripped[2:].strip()
                idx += 1
                if not rest:
                    if idx < len(lines) and (len(lines[idx]) - len(lines[idx].lstrip(" "))) > ind:
                        sub, idx = _parse_block(idx, ind + 1)
                        items.append(sub)
                    else:
                        items.append(None)
                elif ":" in rest and not rest.startswith(('"', "'")):
                    k, v = rest.split(":", 1)
                    obj: dict[str, Any] = {k.strip(): _parse_yaml_scalar(v) if v.strip() else None}
                    if idx < len(lines) and (len(lines[idx]) - len(lines[idx].lstrip(" "))) > ind:
                        sub, idx = _parse_block(idx, ind + 1)
                        if isinstance(sub, dict):
                            obj.update(sub)
                    items.append(obj)
                else:
                    items.append(_parse_yaml_scalar(rest))
            return items, idx

        mapping: dict[str, Any] = {}
        while idx < len(lines):
            ln = lines[idx]
            ind = len(ln) - len(ln.lstrip(" "))
            if ind < min_indent or ind < first_indent:
                break
            stripped = ln.lstrip(" ")
            if stripped == "-" or stripped.startswith("- ") or ":" not in stripped:
                break
            k, v = stripped.split(":", 1)
            key = k.strip().strip('"').strip("'")
            val_str = v.strip()
            idx += 1
            if val_str:
                mapping[key] = _parse_yaml_scalar(val_str)
            elif idx < len(lines) and (len(lines[idx]) - len(lines[idx].lstrip(" "))) > ind:
                sub, idx = _parse_block(idx, ind + 1)
                mapping[key] = sub
            else:
                mapping[key] = None
        return mapping, idx

    parsed, _ = _parse_block(0, 0)
    return parsed


def _pure_yaml_dump(data: Any, indent: int = 0) -> str:
    pad = "  " * indent
    if isinstance(data, dict):
        if not data:
            return f"{pad}{{}}"
        out: list[str] = []
        for k, v in data.items():
            if isinstance(v, (dict, list)) and v:
                out.append(f"{pad}{k}:")
                out.append(_pure_yaml_dump(v, indent + 1))
            else:
                out.append(f"{pad}{k}: {_format_yaml_scalar(v)}")
        return "\n".join(out)
    if isinstance(data, list):
        if not data:
            return f"{pad}[]"
        out = []
        for item in data:
            if isinstance(item, (dict, list)) and item:
                out.append(f"{pad}-")
                out.append(_pure_yaml_dump(item, indent + 1))
            else:
                out.append(f"{pad}- {_format_yaml_scalar(item)}")
        return "\n".join(out)
    return f"{pad}{_format_yaml_scalar(data)}"


def _format_yaml_scalar(val: Any) -> str:
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, (dict, list)):
        return json.dumps(val, ensure_ascii=False)
    s = str(val)
    if not s or any(c in s for c in (":", "#", "{", "}", "[", "]", "\n")) or s.lower() in ("true", "false", "null"):
        return json.dumps(s, ensure_ascii=False)
    return s


def _pure_toml_dump(data: Any) -> str:
    """Serialize Python dict (or wrapped value) to valid TOML."""
    if not isinstance(data, dict):
        data = {"data": data}

    def _fmt_val(v: Any) -> str:
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, int):
            return str(v)
        if isinstance(v, float):
            return str(v)
        if v is None:
            return '""'
        if isinstance(v, list):
            return "[" + ", ".join(_fmt_val(x) for x in v) + "]"
        if isinstance(v, dict):
            pairs = ", ".join(f"{_toml_key(k)} = {_fmt_val(val)}" for k, val in v.items())
            return "{ " + pairs + " }"
        return json.dumps(str(v), ensure_ascii=False)

    def _toml_key(k: Any) -> str:
        ks = str(k)
        return ks if re.fullmatch(r"[A-Za-z0-9_-]+", ks) else json.dumps(ks, ensure_ascii=False)

    top_lines: list[str] = []
    section_lines: list[str] = []
    for k, v in data.items():
        if isinstance(v, dict):
            section_lines.append(f"\n[{_toml_key(k)}]")
            for sk, sv in v.items():
                section_lines.append(f"{_toml_key(sk)} = {_fmt_val(sv)}")
        else:
            top_lines.append(f"{_toml_key(k)} = {_fmt_val(v)}")
    return "\n".join(top_lines + section_lines).strip() + "\n"


def _to_rows(data: Any) -> tuple[list[str], list[dict[str, str]]]:
    if isinstance(data, dict):
        items = [data]
    elif isinstance(data, list):
        items = data
    else:
        items = [{"value": data}]
    if not items:
        return ["value"], []
    if all(isinstance(r, dict) for r in items):
        headers: list[str] = []
        seen: set[str] = set()
        for r in items:
            for k in r:
                sk = str(k)
                if sk not in seen:
                    seen.add(sk)
                    headers.append(sk)
        rows = []
        for r in items:
            rows.append({
                h: (
                    json.dumps(r[h], ensure_ascii=False)
                    if isinstance(r.get(h), (dict, list))
                    else ("" if r.get(h) is None else str(r.get(h, "")))
                )
                for h in headers
            })
        return headers or ["value"], rows
    return ["value"], [{"value": json.dumps(x, ensure_ascii=False) if isinstance(x, (dict, list)) else str(x)} for x in items]


class _HTMLTextParser(HTMLParser):
    _SKIP = frozenset({"script", "style", "noscript"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in self._SKIP:
            self._skip += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in self._SKIP and self._skip > 0:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if self._skip == 0:
            self._parts.append(data)

    def text(self) -> str:
        return re.sub(r"\n{3,}", "\n\n", "".join(self._parts)).strip() + "\n"


def _load_structured(raw: str, ext: str) -> Any:
    if ext == "json":
        return json.loads(raw)
    if ext == "yaml":
        try:
            import yaml

            return yaml.safe_load(raw)
        except ImportError:
            return _pure_yaml_load(raw)
    if ext == "toml":
        try:
            import tomllib  # Python 3.11+

            return tomllib.loads(raw)
        except ImportError:
            import tomli

            return tomli.loads(raw)
    if ext == "xml":
        root = ET.fromstring(raw)
        return {root.tag: _xml_to_python(root)}
    if ext in ("csv", "tsv"):
        delim = "\t" if ext == "tsv" else ","
        return list(csv.DictReader(io.StringIO(raw), delimiter=delim))
    if ext == "ini":
        cp = configparser.ConfigParser()
        cp.read_string(raw)
        out: dict[str, Any] = {}
        if cp.defaults():
            out["DEFAULT"] = dict(cp.defaults())
        for sec in cp.sections():
            out[sec] = dict(cp.items(sec, raw=True))
        return out
    raise RuntimeError(f"Not a structured format: {ext}")


def _dump_structured(data: Any, ext: str) -> str:
    if ext == "json":
        return json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    if ext == "yaml":
        try:
            import yaml

            return yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
        except ImportError:
            return _pure_yaml_dump(data) + "\n"
    if ext == "toml":
        try:
            import tomli_w

            payload = data if isinstance(data, dict) else {"data": data}
            return tomli_w.dumps(payload)
        except ImportError:
            return _pure_toml_dump(data)
    if ext == "xml":
        root = ET.Element("root")
        if isinstance(data, dict) and len(data) == 1:
            k, v = next(iter(data.items()))
            root = ET.Element(_sanitize_xml_tag(str(k)))
            _value_to_xml(root, v)
        else:
            _value_to_xml(root, data)
        if hasattr(ET, "indent"):
            ET.indent(root, space="  ")
        return '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"
    if ext in ("csv", "tsv"):
        delim = "\t" if ext == "tsv" else ","
        headers, rows = _to_rows(data)
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=headers, delimiter=delim, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
        return buf.getvalue()
    if ext == "ini":
        cp = configparser.ConfigParser()
        if isinstance(data, dict):
            for k, v in data.items():
                if isinstance(v, dict):
                    cp[str(k)] = {str(sk): "" if sv is None else str(sv) for sk, sv in v.items()}
                else:
                    if "DEFAULT" not in cp:
                        cp["DEFAULT"] = {}
                    cp["DEFAULT"][str(k)] = "" if v is None else str(v)
        else:
            cp["data"] = {"value": json.dumps(data, ensure_ascii=False)}
        buf = io.StringIO()
        cp.write(buf)
        return buf.getvalue()
    raise RuntimeError(f"Not a structured format: {ext}")


class DataTextHandler(BaseFormatHandler):
    """Fast pure-Python data/text/config converter with Base64 and optional Pygments Code->HTML."""

    id: str = "data_text"
    priority: int = 40

    def is_available(self) -> bool:
        return True

    def _code_exts(self, registry) -> tuple[str, ...]:
        if registry is not None and hasattr(registry, "formats_in_category"):
            try:
                fmts = registry.formats_in_category(FormatCategory.CODE)
                if fmts:
                    return tuple(f.ext for f in fmts)
            except Exception:
                pass
        return _FALLBACK_CODE_EXTS

    def discover_edges(self, registry) -> list[ConversionEdge]:
        edges: list[ConversionEdge] = []
        for src in _CORE_FORMATS:
            for dst in _CORE_FORMATS:
                if src != dst:
                    edges.append(ConversionEdge(src=src, dst=dst, handler_id=self.id, cost=0.9))
            edges.append(ConversionEdge(src=src, dst="b64", handler_id=self.id, cost=0.8))
            edges.append(ConversionEdge(src="b64", dst=src, handler_id=self.id, cost=0.8))

        if _has_module("pygments"):
            for code_ext in self._code_exts(registry):
                if code_ext not in _CORE_FORMATS:
                    edges.append(ConversionEdge(src=code_ext, dst="html", handler_id=self.id, cost=1.0))
        return edges

    def convert(self, ctx: ConversionContext) -> Path:
        src_ext = _norm(ctx.src_ext or ctx.src_path.suffix)
        dst_ext = _norm(ctx.dst_ext or ctx.dst_path.suffix)
        ctx.dst_path.parent.mkdir(parents=True, exist_ok=True)

        if dst_ext == "b64":
            encoded = base64.b64encode(ctx.src_path.read_bytes()).decode("ascii")
            ctx.dst_path.write_text(encoded + "\n", encoding="utf-8")
            return ctx.dst_path

        if src_ext == "b64":
            cleaned = "".join(ctx.src_path.read_text(encoding="utf-8", errors="replace").split())
            decoded = base64.b64decode(cleaned.encode("ascii"))
            ctx.dst_path.write_bytes(decoded)
            return ctx.dst_path

        if dst_ext == "html" and src_ext not in _CORE_FORMATS and _has_module("pygments"):
            return self._highlight_code_html(ctx)

        raw = ctx.src_path.read_text(encoding="utf-8-sig", errors="replace")

        if src_ext in _STRUCTURED_FORMATS and dst_ext in _STRUCTURED_FORMATS:
            data = _load_structured(raw, src_ext)
            ctx.dst_path.write_text(_dump_structured(data, dst_ext), encoding="utf-8")
            return ctx.dst_path

        if src_ext in _STRUCTURED_FORMATS and dst_ext in ("md", "html", "txt"):
            data = _load_structured(raw, src_ext)
            if dst_ext == "txt":
                ctx.dst_path.write_text(_dump_structured(data, "json"), encoding="utf-8")
                return ctx.dst_path
            headers, rows = _to_rows(data)
            if dst_ext == "md":
                lines = [
                    "| " + " | ".join(headers) + " |",
                    "| " + " | ".join(["---"] * len(headers)) + " |",
                ]
                for r in rows:
                    lines.append("| " + " | ".join(r[h].replace("|", "\\|") for h in headers) + " |")
                ctx.dst_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
                return ctx.dst_path
            parts = ["<!DOCTYPE html><html><head><meta charset=\"utf-8\"></head><body><table><tr>"]
            parts.extend(f"<th>{html_lib.escape(h)}</th>" for h in headers)
            parts.append("</tr>")
            for r in rows:
                parts.append("<tr>" + "".join(f"<td>{html_lib.escape(r[h])}</td>" for h in headers) + "</tr>")
            parts.append("</table></body></html>\n")
            ctx.dst_path.write_text("\n".join(parts), encoding="utf-8")
            return ctx.dst_path

        if src_ext in ("md", "html", "txt") and dst_ext in _STRUCTURED_FORMATS:
            text_val = raw
            if src_ext == "html":
                p = _HTMLTextParser()
                p.feed(raw)
                text_val = p.text()
            lines = [ln for ln in text_val.splitlines() if ln.strip()]
            payload: Any = [{"line": i + 1, "text": ln} for i, ln in enumerate(lines)]
            ctx.dst_path.write_text(_dump_structured(payload, dst_ext), encoding="utf-8")
            return ctx.dst_path

        if src_ext in ("md", "html", "txt") and dst_ext in ("md", "html", "txt"):
            if dst_ext == "html":
                escaped = html_lib.escape(raw)
                ctx.dst_path.write_text(
                    f"<!DOCTYPE html><html><head><meta charset=\"utf-8\"></head><body><pre>{escaped}</pre></body></html>\n",
                    encoding="utf-8",
                )
            elif src_ext == "html" and dst_ext in ("txt", "md"):
                p = _HTMLTextParser()
                p.feed(raw)
                ctx.dst_path.write_text(p.text(), encoding="utf-8")
            else:
                ctx.dst_path.write_text(raw, encoding="utf-8")
            return ctx.dst_path

        raise RuntimeError(f"Unsupported data/text conversion: {src_ext} -> {dst_ext}")

    def _highlight_code_html(self, ctx: ConversionContext) -> Path:
        from pygments import highlight
        from pygments.formatters import HtmlFormatter
        from pygments.lexers import TextLexer, get_lexer_for_filename

        code = ctx.src_path.read_text(encoding="utf-8-sig", errors="replace")
        try:
            lexer = get_lexer_for_filename(ctx.src_path.name)
        except Exception:
            lexer = TextLexer()
        formatter = HtmlFormatter(full=True, title=ctx.src_path.name)
        ctx.dst_path.write_text(highlight(code, lexer, formatter), encoding="utf-8")
        return ctx.dst_path
