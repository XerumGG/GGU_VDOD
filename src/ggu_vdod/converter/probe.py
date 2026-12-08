"""Magic-byte format detector and lightweight file probe (FFprobe + text snippet)."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import subprocess
import sys
import zipfile

from ..core.formatting import format_bytes
from ..services.probe import format_duration_seconds, get_ffprobe_binary_path
from .graph import TARGET_CATALOG, normalize_ext, shorten_middle

_EXTRA_CATEGORIES: dict[str, str] = {
    "AVI": "Video",
    "FLV": "Video",
    "WMV": "Video",
    "TS": "Video",
    "M4V": "Video",
    "MPEG": "Video",
    "3GP": "Video",
    "OGV": "Video",
    "AAC": "Audio",
    "M4A": "Audio",
    "OGG": "Audio",
    "WMA": "Audio",
    "AIFF": "Audio",
    "ALAC": "Audio",
    "BMP": "Image",
    "TIFF": "Image",
    "TAR": "Archive",
    "GZ": "Archive",
}

_CATALOG_CATEGORIES: dict[str, str] = {spec.ext: spec.category for spec in TARGET_CATALOG}

_MEDIA_CATEGORIES = frozenset({"Video", "Audio"})
_TEXT_EXTS = frozenset({"MD", "JSON", "CSV", "XML", "HTML", "TXT", "SVG"})


@dataclass(frozen=True)
class FileProbeInfo:
    """Probed metadata and instant inspection summary for a staged input file."""

    path: Path
    filename: str
    ext: str
    category: str
    size_bytes: int
    size_text: str
    summary: str
    duration_sec: float = 0.0
    width: int = 0
    height: int = 0
    sample_rate: int = 0
    channels: int = 0
    codec: str = ""
    text_snippet: str = ""
    ffprobe_used: bool = False


def get_format_category(ext: str) -> str:
    """Return high-level format category for a normalized extension."""
    norm = normalize_ext(ext)
    if norm in _CATALOG_CATEGORIES:
        return _CATALOG_CATEGORIES[norm]
    if norm in _EXTRA_CATEGORIES:
        return _EXTRA_CATEGORIES[norm]
    return "Data" if norm in {"YAML", "YML", "TSV"} else "Document" if norm in {"RTF", "DOC"} else "Unknown"


def _inspect_zip_or_docx(path: Path, ext_hint: str) -> str:
    """Distinguish OOXML documents (.docx) from regular ZIP archives."""
    if ext_hint == "DOCX":
        return "DOCX"
    try:
        with zipfile.ZipFile(path, "r") as zf:
            names = set(zf.namelist())
            if "word/document.xml" in names or any(n.startswith("word/") for n in names):
                return "DOCX"
    except Exception:
        pass
    return "ZIP"


def _is_mostly_text(raw: bytes) -> bool:
    if not raw:
        return True
    if b"\x00" in raw:
        # Allow UTF-16 BOM text files.
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            return True
        return False
    try:
        raw.decode("utf-8")
        return True
    except UnicodeDecodeError:
        # Check printable ratio for legacy encodings.
        printable = sum(1 for b in raw if b in (9, 10, 13) or 32 <= b <= 126 or b >= 128)
        return (printable / max(1, len(raw))) > 0.85


def _detect_text_format(raw: bytes, ext_hint: str) -> str:
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    text = raw.decode("utf-8", errors="replace").lstrip()
    lower = text.lower()

    if lower.startswith("<svg") or (lower.startswith("<?xml") and "<svg" in lower[:1024]):
        return "SVG"
    if lower.startswith("<!doctype html") or lower.startswith("<html"):
        return "HTML"
    if lower.startswith("<?xml"):
        return "XML"

    if ext_hint in {"JSON", "CSV", "XML", "MD", "HTML", "SVG", "TXT"}:
        if ext_hint == "TXT" and text.startswith(("{", "[")):
            try:
                json.loads(text)
                return "JSON"
            except Exception:
                pass
        return ext_hint

    if text.startswith(("{", "[")):
        try:
            json.loads(text)
            return "JSON"
        except Exception:
            pass

    if text.startswith("<") and ">" in text[:256]:
        if "<html" in lower or "<body" in lower or "<div" in lower:
            return "HTML"
        return "XML"

    lines = [ln for ln in text.splitlines()[:6] if ln.strip()]
    if len(lines) >= 2 and all("," in ln for ln in lines[:3]):
        counts = {ln.count(",") for ln in lines[:3]}
        if len(counts) == 1 and next(iter(counts)) >= 1:
            return "CSV"

    if any(ln.lstrip().startswith(("# ", "## ", "### ", "```")) for ln in lines):
        return "MD"

    return ext_hint or "TXT"


def detect_format_by_magic(path: str | Path) -> str:
    """Detect canonical format extension using magic bytes and extension fallback."""
    p = Path(path)
    ext_hint = normalize_ext(p.suffix)
    if not p.is_file():
        return ext_hint

    try:
        with p.open("rb") as fh:
            head = fh.read(4096)
    except OSError:
        return ext_hint

    if not head:
        return ext_hint or "TXT"

    # Images
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if head.startswith(b"\xff\xd8\xff"):
        return "JPG"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "GIF"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "WEBP"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "WAV"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"AVI ":
        return "AVI"
    if head.startswith(b"BM") and len(head) >= 14:
        return "BMP"
    if head.startswith((b"\x00\x00\x01\x00", b"\x00\x00\x02\x00")) and len(head) >= 6:
        return "ICO"
    if head.startswith((b"II*\x00", b"MM\x00*")):
        return "TIFF"

    # Documents & Archives
    if head.startswith(b"%PDF-"):
        return "PDF"
    if head.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        return _inspect_zip_or_docx(p, ext_hint)
    if head.startswith(b"\x1f\x8b\x08"):
        return "GZ"
    if len(head) > 262 and head[257:262] == b"ustar":
        return "TAR"

    # Audio & Video containers
    if head.startswith(b"fLaC"):
        return "FLAC"
    if head.startswith(b"OggS"):
        if b"OpusHead" in head[:256]:
            return "OPUS"
        if ext_hint == "OPUS":
            return "OPUS"
        if b"theora" in head[:512] or ext_hint == "OGV":
            return "OGV"
        return "OGG"
    if head.startswith(b"ID3") or (len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0):
        return "MP3"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        lower_head = head.lower()
        if b"webm" in lower_head:
            return "WEBM"
        if b"matroska" in lower_head:
            return "MKV"
        return ext_hint if ext_hint in {"WEBM", "MKV"} else "MKV"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand == b"qt  " or ext_hint == "MOV":
            return "MOV"
        if brand == b"M4A " and ext_hint == "M4A":
            return "M4A"
        if ext_hint in {"MP4", "MOV", "M4V", "3GP"}:
            return ext_hint
        return "MP4"
    if len(head) >= 8 and head[4:8] in (b"moov", b"mdat", b"wide", b"free"):
        return "MOV" if ext_hint == "MOV" else "MP4"
    if head.startswith(b"FLV\x01"):
        return "FLV"

    # Text / structured formats
    if _is_mostly_text(head):
        return _detect_text_format(head, ext_hint)

    return ext_hint or "BIN"


def _read_text_snippet(path: Path, max_bytes: int = 1024) -> str:
    """Read at most 1024 bytes from a text/data file for instant preview."""
    try:
        with path.open("rb") as fh:
            chunk = fh.read(max_bytes)
    except OSError:
        return ""
    if chunk.startswith(b"\xef\xbb\xbf"):
        chunk = chunk[3:]
    text = chunk.decode("utf-8", errors="replace").strip()
    lines = [ln.rstrip() for ln in text.splitlines()]
    return "\n".join(lines[:12]).strip()


def _probe_image_dimensions(path: Path) -> tuple[int, int]:
    """Read image pixel dimensions from header only without decoding bitmap."""
    try:
        from PIL import Image

        with Image.open(path) as im:
            w, h = im.size
            return int(w), int(h)
    except Exception:
        return 0, 0


def _run_ffprobe_json(path: Path, *, custom_ffmpeg_path: str = "", timeout: int = 8) -> dict | None:
    ffprobe_exe = get_ffprobe_binary_path(custom_ffmpeg_path)
    if not ffprobe_exe:
        return None
    cmd = [
        ffprobe_exe,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=creationflags,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return None
        parsed = json.loads(res.stdout)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _build_summary(
    *,
    ext: str,
    category: str,
    size_text: str,
    duration_sec: float,
    width: int,
    height: int,
    sample_rate: int,
    channels: int,
    codec: str,
) -> str:
    parts: list[str] = []
    if width > 0 and height > 0:
        parts.append(f"{width}x{height}")
    if sample_rate > 0 and category == "Audio":
        parts.append(f"{sample_rate} Hz")
    if channels > 0 and category == "Audio":
        ch_label = "Stereo" if channels == 2 else ("Mono" if channels == 1 else f"{channels}ch")
        parts.append(ch_label)
    if codec:
        parts.append(codec.upper())
    if duration_sec > 0:
        dur_text = format_duration_seconds(duration_sec)
        if dur_text and dur_text != "—":
            parts.append(dur_text)
    if not parts:
        parts.append(ext)
        if category and category != "Unknown":
            parts.append(category)
    parts.append(size_text)
    return " · ".join(parts)


def probe_file(
    path: str | Path,
    *,
    run_ffprobe: bool = True,
    custom_ffmpeg_path: str = "",
    timeout: int = 8,
) -> FileProbeInfo:
    """Inspect a file using magic bytes, optional FFprobe, and 1KB text snippets."""
    p = Path(path)
    filename = p.name
    try:
        size_bytes = p.stat().st_size if p.is_file() else 0
    except OSError:
        size_bytes = 0
    size_text = format_bytes(size_bytes)

    ext = detect_format_by_magic(p)
    category = get_format_category(ext)

    duration_sec = 0.0
    width = 0
    height = 0
    sample_rate = 0
    channels = 0
    codec = ""
    text_snippet = ""
    ffprobe_used = False

    if p.is_file():
        if category == "Image":
            width, height = _probe_image_dimensions(p)
        elif ext in _TEXT_EXTS or category == "Data":
            text_snippet = _read_text_snippet(p, max_bytes=1024)

        if run_ffprobe and (category in _MEDIA_CATEGORIES or ext == "GIF"):
            raw = _run_ffprobe_json(p, custom_ffmpeg_path=custom_ffmpeg_path, timeout=timeout)
            if raw is not None:
                ffprobe_used = True
                fmt_obj = raw.get("format") if isinstance(raw.get("format"), dict) else {}
                try:
                    duration_sec = max(0.0, float(fmt_obj.get("duration") or 0.0))
                except (TypeError, ValueError):
                    duration_sec = 0.0

                streams = raw.get("streams") if isinstance(raw.get("streams"), list) else []
                for st in streams:
                    if not isinstance(st, dict):
                        continue
                    ctype = st.get("codec_type")
                    if ctype == "video" and not width:
                        disp = st.get("disposition") or {}
                        if isinstance(disp, dict) and disp.get("attached_pic"):
                            continue
                        try:
                            width = int(st.get("width") or 0)
                            height = int(st.get("height") or 0)
                        except (TypeError, ValueError):
                            width = height = 0
                        if not codec:
                            codec = str(st.get("codec_name") or "").upper()
                    elif ctype == "audio" and not sample_rate:
                        try:
                            sample_rate = int(st.get("sample_rate") or 0)
                        except (TypeError, ValueError):
                            sample_rate = 0
                        try:
                            channels = int(st.get("channels") or 0)
                        except (TypeError, ValueError):
                            channels = 0
                        if not codec:
                            codec = str(st.get("codec_name") or "").upper()
                        if duration_sec <= 0:
                            try:
                                duration_sec = max(0.0, float(st.get("duration") or 0.0))
                            except (TypeError, ValueError):
                                pass

    summary = _build_summary(
        ext=ext,
        category=category,
        size_text=size_text,
        duration_sec=duration_sec,
        width=width,
        height=height,
        sample_rate=sample_rate,
        channels=channels,
        codec=codec,
    )

    return FileProbeInfo(
        path=p,
        filename=filename,
        ext=ext,
        category=category,
        size_bytes=size_bytes,
        size_text=size_text,
        summary=summary,
        duration_sec=duration_sec,
        width=width,
        height=height,
        sample_rate=sample_rate,
        channels=channels,
        codec=codec,
        text_snippet=text_snippet,
        ffprobe_used=ffprobe_used,
    )


__all__ = [
    "FileProbeInfo",
    "detect_format_by_magic",
    "get_format_category",
    "probe_file",
    "shorten_middle",
]
