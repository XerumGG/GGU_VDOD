"""Pure-Python data/config/encoding/subtitle/playlist/calendar/contact/code converter (<10ms) + Pygments Code->HTML."""

from __future__ import annotations

import base64
import configparser
import csv
import html as html_lib
from html.parser import HTMLParser
import importlib.util
import io
import json
import mimetypes
from pathlib import Path
import plistlib
import re
from typing import Any
from urllib.parse import quote, unquote
import xml.etree.ElementTree as ET

from ggu_vdod.converter.handlers.base import BaseFormatHandler, registry_exts
from ggu_vdod.converter.models import ConversionContext, ConversionEdge, FormatCategory

_STRUCTURED_FORMATS = (
    "json",
    "jsonl",
    "ndjson",
    "json5",
    "jsonc",
    "yaml",
    "toml",
    "xml",
    "csv",
    "tsv",
    "ini",
    "cfg",
    "conf",
    "env",
    "properties",
    "plist",
    "har",
)
_STRUCTURED_SET = frozenset(_STRUCTURED_FORMATS)
_CORE_FORMATS = _STRUCTURED_FORMATS + ("md", "html", "txt")
_ENCODING_FORMATS = ("b64", "hex", "url", "bin", "datauri")
_SUBTITLE_FORMATS = ("srt", "vtt", "ass", "ssa", "sbv", "lrc")
_PLAYLIST_FORMATS = ("m3u", "m3u8", "pls", "xspf")
_TEXT_TO_SOURCE_TARGETS = ("py", "js", "c", "cpp", "go", "rs", "cs", "sh", "bat")
_FALLBACK_CODE_EXTS = (
    "py", "js", "ts", "jsx", "tsx", "rs", "go", "c", "cpp", "h", "hpp",
    "java", "cs", "rb", "php", "sh", "ps1", "sql", "css", "scss", "lua", "swift", "kt", "bat",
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


def _strip_json_comments_and_trailing_commas(raw: str) -> str:
    """Clean JSONC / JSON5 comments, trailing commas, and unquoted keys for stdlib json.loads."""
    out: list[str] = []
    i = 0
    n = len(raw)
    in_str = False
    quote_ch = ""
    while i < n:
        ch = raw[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(raw[i + 1])
                i += 2
                continue
            if ch == quote_ch:
                in_str = False
            i += 1
            continue
        if ch in ('"', "'"):
            in_str = True
            quote_ch = ch
            out.append('"')
            i += 1
            continue
        if ch == "/" and i + 1 < n and raw[i + 1] == "/":
            i += 2
            while i < n and raw[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and raw[i + 1] == "*":
            i += 2
            while i + 1 < n and not (raw[i] == "*" and raw[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    cleaned = "".join(out)
    cleaned = re.sub(r",(\s*[}\]])", r"\1", cleaned)
    cleaned = re.sub(r"([{,]\s*)([A-Za-z_$][A-Za-z0-9_$-]*)(\s*:)", r'\1"\2"\3', cleaned)
    return cleaned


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
    if not isinstance(data, dict):
        data = {"data": data}

    def _fmt_val(v: Any) -> str:
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, (int, float)):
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


def _flatten_dict(data: Any, prefix: str = "") -> dict[str, str]:
    out: dict[str, str] = {}
    if isinstance(data, dict):
        for k, v in data.items():
            key = f"{prefix}.{k}" if prefix else str(k)
            if isinstance(v, dict):
                out.update(_flatten_dict(v, key))
            elif isinstance(v, list):
                out[key] = json.dumps(v, ensure_ascii=False)
            elif v is None:
                out[key] = ""
            else:
                out[key] = str(v)
    else:
        out[prefix or "VALUE"] = json.dumps(data, ensure_ascii=False) if isinstance(data, list) else str(data)
    return out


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
        rows = [
            {
                h: (
                    json.dumps(r[h], ensure_ascii=False)
                    if isinstance(r.get(h), (dict, list))
                    else ("" if r.get(h) is None else str(r.get(h, "")))
                )
                for h in headers
            }
            for r in items
        ]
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


def _load_structured(raw: str, ext: str, raw_bytes: bytes | None = None) -> Any:
    if ext in ("json", "har"):
        return json.loads(raw)
    if ext in ("json5", "jsonc"):
        return json.loads(_strip_json_comments_and_trailing_commas(raw))
    if ext in ("jsonl", "ndjson"):
        return [json.loads(ln) for ln in raw.splitlines() if ln.strip()]
    if ext == "yaml":
        try:
            import yaml

            return yaml.safe_load(raw)
        except ImportError:
            return _pure_yaml_load(raw)
    if ext == "toml":
        try:
            import tomllib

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
    if ext in ("ini", "cfg", "conf"):
        cp = configparser.ConfigParser()
        try:
            cp.read_string(raw)
        except configparser.MissingSectionHeaderError:
            cp.read_string("[DEFAULT]\n" + raw)
        out: dict[str, Any] = {}
        if cp.defaults():
            out["DEFAULT"] = dict(cp.defaults())
        for sec in cp.sections():
            out[sec] = dict(cp.items(sec, raw=True))
        return out
    if ext in ("env", "properties"):
        result: dict[str, str] = {}
        for ln in raw.splitlines():
            s = ln.strip()
            if not s or s.startswith(("#", ";", "!")):
                continue
            if s.startswith("export "):
                s = s[7:].strip()
            if "=" in s:
                k, v = s.split("=", 1)
            elif ":" in s and ext == "properties":
                k, v = s.split(":", 1)
            else:
                continue
            val = v.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                val = val[1:-1]
            result[k.strip()] = val
        return result
    if ext == "plist":
        payload = raw_bytes if raw_bytes is not None else raw.encode("utf-8")
        return plistlib.loads(payload)
    raise RuntimeError(f"Not a structured format: {ext}")


def _dump_structured(data: Any, ext: str) -> str:
    if ext in ("json", "har", "json5", "jsonc"):
        return json.dumps(data, indent=2, ensure_ascii=False, default=str) + "\n"
    if ext in ("jsonl", "ndjson"):
        items = data if isinstance(data, list) else [data]
        return "\n".join(json.dumps(item, ensure_ascii=False, default=str) for item in items) + "\n"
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
    if ext in ("ini", "cfg", "conf"):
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
            cp["data"] = {"value": json.dumps(data, ensure_ascii=False, default=str)}
        buf = io.StringIO()
        cp.write(buf)
        return buf.getvalue()
    if ext == "env":
        flat = _flatten_dict(data)
        lines = []
        for k, v in flat.items():
            env_key = re.sub(r"[^A-Za-z0-9_]", "_", k).upper()
            val = json.dumps(v, ensure_ascii=False) if (" " in v or "\n" in v or "#" in v) else v
            lines.append(f"{env_key}={val}")
        return "\n".join(lines) + "\n"
    if ext == "properties":
        flat = _flatten_dict(data)
        return "\n".join(f"{k}={v}" for k, v in flat.items()) + "\n"
    if ext == "plist":
        def _clean(o: Any) -> Any:
            if o is None:
                return ""
            if isinstance(o, dict):
                return {str(k): _clean(v) for k, v in o.items()}
            if isinstance(o, list):
                return [_clean(x) for x in o]
            if isinstance(o, (str, int, float, bool, bytes)):
                return o
            return str(o)
        return plistlib.dumps(_clean(data), fmt=plistlib.FMT_XML).decode("utf-8")
    raise RuntimeError(f"Not a structured format: {ext}")


# ---------------------------------------------------------------------------
# Subtitles (SRT / VTT / ASS / SSA / SBV / LRC)
# ---------------------------------------------------------------------------


def _parse_ts(ts: str) -> float:
    ts = ts.strip().replace(",", ".")
    parts = ts.split(":")
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    if len(parts) == 2:
        return int(parts[0]) * 60 + float(parts[1])
    return float(ts)


def _fmt_srt_ts(sec: float) -> str:
    ms = max(0, int(round(sec * 1000)))
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _fmt_vtt_ts(sec: float) -> str:
    return _fmt_srt_ts(sec).replace(",", ".")


def _fmt_ass_ts(sec: float) -> str:
    cs = max(0, int(round(sec * 100)))
    h, rem = divmod(cs, 360_000)
    m, rem = divmod(rem, 6_000)
    s, cs = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _fmt_lrc_ts(sec: float) -> str:
    cs = max(0, int(round(sec * 100)))
    m, rem = divmod(cs, 6_000)
    s, cs = divmod(rem, 100)
    return f"[{m:02d}:{s:02d}.{cs:02d}]"


def _parse_subtitles(raw: str, ext: str) -> list[dict[str, Any]]:
    cues: list[dict[str, Any]] = []
    text = raw.replace("\r\n", "\n").replace("\r", "\n")

    if ext in ("srt", "vtt"):
        body = re.sub(r"^WEBVTT[^\n]*\n+", "", text, flags=re.IGNORECASE)
        for block in re.split(r"\n{2,}", body.strip()):
            lines = [ln for ln in block.splitlines() if ln.strip()]
            if not lines:
                continue
            time_idx = next((i for i, ln in enumerate(lines) if "-->" in ln), -1)
            if time_idx < 0:
                continue
            m = re.match(r"([^\s]+)\s*-->\s*([^\s]+)", lines[time_idx].strip())
            if not m:
                continue
            cues.append(
                {
                    "start": _parse_ts(m.group(1)),
                    "end": _parse_ts(m.group(2)),
                    "text": "\n".join(lines[time_idx + 1 :]).strip(),
                }
            )
        return cues

    if ext == "sbv":
        for block in re.split(r"\n{2,}", text.strip()):
            lines = [ln for ln in block.splitlines() if ln.strip()]
            if len(lines) < 2 or "," not in lines[0]:
                continue
            s_ts, e_ts = lines[0].split(",", 1)
            cues.append({"start": _parse_ts(s_ts), "end": _parse_ts(e_ts), "text": "\n".join(lines[1:]).strip()})
        return cues

    if ext in ("ass", "ssa"):
        for ln in text.splitlines():
            if ln.startswith("Dialogue:"):
                parts = ln.split(",", 9)
                if len(parts) >= 10:
                    cue_txt = re.sub(r"\{[^}]*\}", "", parts[9]).replace("\\N", "\n").replace("\\n", "\n").strip()
                    cues.append({"start": _parse_ts(parts[1]), "end": _parse_ts(parts[2]), "text": cue_txt})
        return cues

    if ext == "lrc":
        entries: list[tuple[float, str]] = []
        for ln in text.splitlines():
            tags = re.findall(r"\[(\d+:\d+(?:\.\d+)?)\]", ln)
            lyric = re.sub(r"\[[^\]]+\]", "", ln).strip()
            for t in tags:
                entries.append((_parse_ts(t), lyric))
        entries.sort(key=lambda x: x[0])
        for i, (st, lyric) in enumerate(entries):
            end = entries[i + 1][0] if i + 1 < len(entries) else st + 3.0
            cues.append({"start": st, "end": max(end, st + 0.5), "text": lyric})
        return cues

    raise RuntimeError(f"Unsupported subtitle source: {ext}")


def _dump_subtitles(cues: list[dict[str, Any]], ext: str) -> str:
    if ext == "srt":
        blocks = [
            f"{i}\n{_fmt_srt_ts(c['start'])} --> {_fmt_srt_ts(c['end'])}\n{c['text']}"
            for i, c in enumerate(cues, start=1)
        ]
        return "\n\n".join(blocks) + "\n"
    if ext == "vtt":
        blocks = ["WEBVTT"] + [
            f"{_fmt_vtt_ts(c['start'])} --> {_fmt_vtt_ts(c['end'])}\n{c['text']}" for c in cues
        ]
        return "\n\n".join(blocks) + "\n"
    if ext == "sbv":
        blocks = [f"{_fmt_vtt_ts(c['start'])},{_fmt_vtt_ts(c['end'])}\n{c['text']}" for c in cues]
        return "\n\n".join(blocks) + "\n"
    if ext in ("ass", "ssa"):
        header = (
            "[Script Info]\nScriptType: v4.00+\n\n"
            "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, BackColour, Bold, Italic, Alignment\n"
            "Style: Default,Arial,20,&H00FFFFFF,&H00000000,0,0,2\n\n"
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        )
        ass_nl = "\\N"
        lines = [
            f"Dialogue: 0,{_fmt_ass_ts(c['start'])},{_fmt_ass_ts(c['end'])},Default,,0,0,0,,{c['text'].replace(chr(10), ass_nl)}"
            for c in cues
        ]
        return header + "\n".join(lines) + "\n"
    if ext == "lrc":
        return "\n".join(f"{_fmt_lrc_ts(c['start'])}{c['text'].replace(chr(10), ' ')}" for c in cues) + "\n"
    if ext == "txt":
        return "\n".join(c["text"] for c in cues) + "\n"
    if ext == "json":
        return json.dumps(cues, indent=2, ensure_ascii=False) + "\n"
    if ext == "csv":
        return _dump_structured(cues, "csv")
    raise RuntimeError(f"Unsupported subtitle target: {ext}")


# ---------------------------------------------------------------------------
# Playlists (M3U / M3U8 / PLS / XSPF), Calendar (ICS), Contacts (VCF)
# ---------------------------------------------------------------------------


def _parse_playlist(raw: str, ext: str) -> list[dict[str, str]]:
    tracks: list[dict[str, str]] = []
    if ext in ("m3u", "m3u8"):
        pending_title = ""
        for ln in raw.splitlines():
            s = ln.strip()
            if not s or s == "#EXTM3U":
                continue
            if s.startswith("#EXTINF:"):
                pending_title = s.split(",", 1)[1].strip() if "," in s else ""
            elif not s.startswith("#"):
                tracks.append({"title": pending_title or Path(s).stem, "location": s})
                pending_title = ""
        return tracks
    if ext == "pls":
        files: dict[str, str] = {}
        titles: dict[str, str] = {}
        for ln in raw.splitlines():
            s = ln.strip()
            m_f = re.match(r"^File(\d+)=(.+)$", s, flags=re.IGNORECASE)
            m_t = re.match(r"^Title(\d+)=(.+)$", s, flags=re.IGNORECASE)
            if m_f:
                files[m_f.group(1)] = m_f.group(2).strip()
            elif m_t:
                titles[m_t.group(1)] = m_t.group(2).strip()
        for idx in sorted(files.keys(), key=int):
            tracks.append({"title": titles.get(idx, Path(files[idx]).stem), "location": files[idx]})
        return tracks
    if ext == "xspf":
        root = ET.fromstring(raw)
        for tr in root.findall(".//{*}track"):
            loc = tr.findtext("{*}location", default="").strip()
            title = tr.findtext("{*}title", default="").strip()
            if loc:
                tracks.append({"title": title or Path(loc).stem, "location": loc})
        return tracks
    raise RuntimeError(f"Unsupported playlist source: {ext}")


def _dump_playlist(tracks: list[dict[str, str]], ext: str) -> str:
    if ext in ("m3u", "m3u8"):
        lines = ["#EXTM3U"]
        for t in tracks:
            lines.append(f"#EXTINF:-1,{t.get('title', '')}")
            lines.append(t.get("location", ""))
        return "\n".join(lines) + "\n"
    if ext == "pls":
        lines = ["[playlist]"]
        for idx, t in enumerate(tracks, start=1):
            lines.append(f"File{idx}={t.get('location', '')}")
            lines.append(f"Title{idx}={t.get('title', '')}")
        lines.append(f"NumberOfEntries={len(tracks)}")
        lines.append("Version=2")
        return "\n".join(lines) + "\n"
    if ext == "xspf":
        items = [
            f"    <track><title>{html_lib.escape(t.get('title', ''))}</title>"
            f"<location>{html_lib.escape(t.get('location', ''))}</location></track>"
            for t in tracks
        ]
        return (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<playlist version="1" xmlns="http://xspf.org/ns/0/">\n  <trackList>\n'
            + "\n".join(items)
            + "\n  </trackList>\n</playlist>\n"
        )
    if ext == "json":
        return json.dumps(tracks, indent=2, ensure_ascii=False) + "\n"
    if ext == "csv":
        return _dump_structured(tracks, "csv")
    if ext == "txt":
        return "\n".join(f"{t.get('title', '')} - {t.get('location', '')}" for t in tracks) + "\n"
    raise RuntimeError(f"Unsupported playlist target: {ext}")


def _parse_ics_or_vcf(raw: str, ext: str) -> list[dict[str, str]]:
    records: list[dict[str, str]] = []
    block_tag = "VEVENT" if ext == "ics" else "VCARD"
    current: dict[str, str] | None = None
    for ln in raw.replace("\r\n", "\n").splitlines():
        s = ln.strip()
        if s.upper() == f"BEGIN:{block_tag}":
            current = {}
        elif s.upper() == f"END:{block_tag}" and current is not None:
            records.append(current)
            current = None
        elif current is not None and ":" in s:
            k, v = s.split(":", 1)
            key = k.split(";", 1)[0].strip().upper()
            current[key] = v.strip()
    return records


def _text_to_source_code(text: str, dst_ext: str) -> str:
    """Wrap plain text as a runnable source program (ported from p2r3/convert textToSource.ts)."""
    if dst_ext == "py":
        return f"print({json.dumps(text, ensure_ascii=False)})\n"
    if dst_ext == "js":
        return f"console.log({json.dumps(text, ensure_ascii=False)});\n"
    if dst_ext == "c":
        esc = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t")
        return f'#include <stdio.h>\n\nint main(void) {{\n    printf("%s\\n", "{esc}");\n    return 0;\n}}\n'
    if dst_ext == "cpp":
        return f"#include <iostream>\n\nint main() {{\n    std::cout << {json.dumps(text, ensure_ascii=False)} << std::endl;\n    return 0;\n}}\n"
    if dst_ext == "go":
        return f'package main\n\nimport "fmt"\n\nfunc main() {{\n\tfmt.Println({json.dumps(text, ensure_ascii=False)})\n}}\n'
    if dst_ext == "rs":
        return f'fn main() {{\n    println!("{{}}", {json.dumps(text, ensure_ascii=False)});\n}}\n'
    if dst_ext == "cs":
        esc = text.replace('"', '""')
        return f'using System;\n\nConsole.WriteLine(@"{esc}");\n'
    if dst_ext == "sh":
        esc = text.replace("'", "'\"'\"'")
        return f"#!/bin/sh\nprintf '%s\\n' '{esc}'\n"
    if dst_ext == "bat":
        lines = [f"echo({ln}" for ln in text.splitlines()]
        return "@echo off\r\nchcp 65001 >nul\r\n" + "\r\n".join(lines) + "\r\n"
    raise RuntimeError(f"Unsupported textToSource target: {dst_ext}")


class DataTextHandler(BaseFormatHandler):
    """Fast pure-Python data/config/encoding/subtitle/playlist/calendar/contact/code converter + Pygments."""

    id: str = "data_text"
    priority: int = 40

    def is_available(self) -> bool:
        return True

    def _code_exts(self, registry) -> tuple[str, ...]:
        if registry is not None and hasattr(registry, "by_category"):
            try:
                fmts = registry.by_category(FormatCategory.CODE)
                if fmts:
                    return tuple(f.ext for f in fmts)
            except Exception:
                pass
        return _FALLBACK_CODE_EXTS

    def discover_edges(self, registry) -> list[ConversionEdge]:
        edges: list[ConversionEdge] = []
        seen: set[tuple[str, str]] = set()

        def _add(src: str, dst: str, cost: float, *, is_lossless: bool = False, is_wrapper: bool = False) -> None:
            if src == dst or (src, dst) in seen:
                return
            seen.add((src, dst))
            edges.append(
                ConversionEdge(
                    src=src,
                    dst=dst,
                    handler_id=self.id,
                    cost=cost,
                    is_lossless=is_lossless,
                    is_wrapper=is_wrapper,
                )
            )

        # 1. Structured data & text cross-conversion (defer md/html/txt <-> md/html/txt to DocumentHandler)
        _RICH_MARKUP = frozenset({"md", "html", "txt"})
        for src in _CORE_FORMATS:
            for dst in _CORE_FORMATS:
                if src in _RICH_MARKUP and dst in _RICH_MARKUP:
                    continue
                _add(src, dst, 0.9, is_lossless=(src in _STRUCTURED_SET and dst in _STRUCTURED_SET))
            for enc in _ENCODING_FORMATS:
                _add(src, enc, 0.85, is_lossless=True, is_wrapper=True)
                _add(enc, src, 0.85, is_lossless=True)

        # 2. Universal file -> b64 / hex / datauri (terminal wrapper edges only, never intermediate!)
        all_exts = registry_exts(registry)
        for src in sorted(all_exts):
            if src in _ENCODING_FORMATS:
                continue
            for enc in ("b64", "hex", "datauri"):
                _add(src, enc, 2.5, is_lossless=True, is_wrapper=True)

        # 3. Subtitles full cross-conversion matrix
        for src in _SUBTITLE_FORMATS:
            for dst in _SUBTITLE_FORMATS:
                _add(src, dst, 0.9, is_lossless=True)
            for dst in ("txt", "json", "csv"):
                _add(src, dst, 1.0)

        # 4. Playlists full cross-conversion matrix
        for src in _PLAYLIST_FORMATS:
            for dst in _PLAYLIST_FORMATS:
                _add(src, dst, 0.9, is_lossless=True)
            for dst in ("json", "csv", "txt"):
                _add(src, dst, 1.0)

        # 5. Calendar (ICS) & Contacts (VCF)
        for src in ("ics", "vcf"):
            for dst in ("json", "csv", "txt"):
                _add(src, dst, 1.0)

        # 6. Code -> HTML (Pygments syntax highlighting or <pre> fallback), MD, TXT + TXT -> Source Code
        for code_ext in self._code_exts(registry):
            if code_ext not in _CORE_FORMATS:
                _add(code_ext, "html", 1.0)
                _add(code_ext, "md", 1.1)
                _add(code_ext, "txt", 1.0)
        for dst in _TEXT_TO_SOURCE_TARGETS:
            _add("txt", dst, 1.8, is_wrapper=True)

        return edges

    def convert(self, ctx: ConversionContext) -> Path:
        src_ext = _norm(ctx.src_ext or ctx.src_path.suffix)
        dst_ext = _norm(ctx.dst_ext or ctx.dst_path.suffix)
        ctx.dst_path.parent.mkdir(parents=True, exist_ok=True)

        # 1. Encoding outputs (any file -> b64/hex/url/bin/datauri)
        if dst_ext == "b64":
            encoded = base64.b64encode(ctx.src_path.read_bytes()).decode("ascii")
            ctx.dst_path.write_text(encoded + "\n", encoding="utf-8")
            return ctx.dst_path
        if dst_ext == "hex":
            ctx.dst_path.write_text(ctx.src_path.read_bytes().hex() + "\n", encoding="utf-8")
            return ctx.dst_path
        if dst_ext == "bin":
            raw_b = ctx.src_path.read_bytes()
            ctx.dst_path.write_text(" ".join(f"{b:08b}" for b in raw_b) + "\n", encoding="utf-8")
            return ctx.dst_path
        if dst_ext == "url":
            ctx.dst_path.write_text(quote(ctx.src_path.read_text(encoding="utf-8-sig", errors="replace"), safe=""), encoding="utf-8")
            return ctx.dst_path
        if dst_ext == "datauri":
            mime, _ = mimetypes.guess_type(ctx.src_path.name)
            mime = mime or "application/octet-stream"
            b64 = base64.b64encode(ctx.src_path.read_bytes()).decode("ascii")
            ctx.dst_path.write_text(f"data:{mime};base64,{b64}\n", encoding="utf-8")
            return ctx.dst_path

        # 2. Decoding inputs (b64/hex/url/bin/datauri -> target)
        if src_ext == "b64":
            cleaned = "".join(ctx.src_path.read_text(encoding="utf-8", errors="replace").split())
            ctx.dst_path.write_bytes(base64.b64decode(cleaned.encode("ascii")))
            return ctx.dst_path
        if src_ext == "hex":
            cleaned = re.sub(r"\s+", "", ctx.src_path.read_text(encoding="utf-8", errors="replace"))
            ctx.dst_path.write_bytes(bytes.fromhex(cleaned))
            return ctx.dst_path
        if src_ext == "bin":
            bits = re.sub(r"[^01]", "", ctx.src_path.read_text(encoding="utf-8", errors="replace"))
            decoded = bytes(int(bits[i : i + 8], 2) for i in range(0, len(bits) - (len(bits) % 8), 8))
            ctx.dst_path.write_bytes(decoded)
            return ctx.dst_path
        if src_ext == "url":
            ctx.dst_path.write_text(unquote(ctx.src_path.read_text(encoding="utf-8", errors="replace")), encoding="utf-8")
            return ctx.dst_path
        if src_ext == "datauri":
            raw_uri = ctx.src_path.read_text(encoding="utf-8", errors="replace").strip()
            payload = raw_uri.split(",", 1)[1] if "," in raw_uri else raw_uri
            ctx.dst_path.write_bytes(base64.b64decode("".join(payload.split())))
            return ctx.dst_path

        # 3. Subtitles
        if src_ext in _SUBTITLE_FORMATS:
            raw = ctx.src_path.read_text(encoding="utf-8-sig", errors="replace")
            cues = _parse_subtitles(raw, src_ext)
            ctx.dst_path.write_text(_dump_subtitles(cues, dst_ext), encoding="utf-8")
            return ctx.dst_path

        # 4. Playlists
        if src_ext in _PLAYLIST_FORMATS:
            raw = ctx.src_path.read_text(encoding="utf-8-sig", errors="replace")
            tracks = _parse_playlist(raw, src_ext)
            ctx.dst_path.write_text(_dump_playlist(tracks, dst_ext), encoding="utf-8")
            return ctx.dst_path

        # 5. Calendar / Contacts
        if src_ext in ("ics", "vcf"):
            raw = ctx.src_path.read_text(encoding="utf-8-sig", errors="replace")
            recs = _parse_ics_or_vcf(raw, src_ext)
            if dst_ext == "txt":
                lines = ["\n".join(f"{k}: {v}" for k, v in r.items()) for r in recs]
                ctx.dst_path.write_text("\n\n".join(lines) + "\n", encoding="utf-8")
            else:
                ctx.dst_path.write_text(_dump_structured(recs, dst_ext), encoding="utf-8")
            return ctx.dst_path

        # 6. Text -> Source Code
        if src_ext == "txt" and dst_ext in _TEXT_TO_SOURCE_TARGETS:
            raw = ctx.src_path.read_text(encoding="utf-8-sig", errors="replace")
            ctx.dst_path.write_text(_text_to_source_code(raw, dst_ext), encoding="utf-8")
            return ctx.dst_path

        # 7. Code -> HTML / MD / TXT
        if src_ext not in _CORE_FORMATS and dst_ext in ("html", "md", "txt"):
            if dst_ext == "html" and _has_module("pygments"):
                return self._highlight_code_html(ctx)
            code = ctx.src_path.read_text(encoding="utf-8-sig", errors="replace")
            if dst_ext == "md":
                ctx.dst_path.write_text(f"```{src_ext}\n{code}\n```\n", encoding="utf-8")
            elif dst_ext == "html":
                ctx.dst_path.write_text(
                    f"<!DOCTYPE html><html><head><meta charset=\"utf-8\"><title>{html_lib.escape(ctx.src_path.name)}</title></head>"
                    f"<body><pre><code>{html_lib.escape(code)}</code></pre></body></html>\n",
                    encoding="utf-8",
                )
            else:
                ctx.dst_path.write_text(code, encoding="utf-8")
            return ctx.dst_path

        raw_bytes = ctx.src_path.read_bytes()
        raw = raw_bytes.decode("utf-8-sig", errors="replace")

        if src_ext in _STRUCTURED_SET and dst_ext in _STRUCTURED_SET:
            data = _load_structured(raw, src_ext, raw_bytes=raw_bytes)
            ctx.dst_path.write_text(_dump_structured(data, dst_ext), encoding="utf-8")
            return ctx.dst_path

        if src_ext in _STRUCTURED_SET and dst_ext in ("md", "html", "txt"):
            data = _load_structured(raw, src_ext, raw_bytes=raw_bytes)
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
            parts = ["<!DOCTYPE html><html><head><meta charset=\"utf-8\"><style>table{border-collapse:collapse}th,td{border:1px solid #ccc;padding:4px 8px}</style></head><body><table><tr>"]
            parts.extend(f"<th>{html_lib.escape(h)}</th>" for h in headers)
            parts.append("</tr>")
            for r in rows:
                parts.append("<tr>" + "".join(f"<td>{html_lib.escape(r[h])}</td>" for h in headers) + "</tr>")
            parts.append("</table></body></html>\n")
            ctx.dst_path.write_text("\n".join(parts), encoding="utf-8")
            return ctx.dst_path

        if src_ext in ("md", "html", "txt") and dst_ext in _STRUCTURED_SET:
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
