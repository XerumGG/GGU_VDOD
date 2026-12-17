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
from .registry import get_default_registry, sniff_format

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
_TEXT_EXTS = frozenset({"MD", "JSON", "CSV", "XML", "HTML", "TXT", "SVG", "YAML", "TOML", "INI", "SRT", "VTT", "ASS", "LRC", "RTF", "SQL", "ICS", "VCF"})


class _DefaultProbeCachePolicy:
    @staticmethod
    def is_private() -> bool:
        return False

    @staticmethod
    def get_cached_metadata(_key: str):
        return None

    @staticmethod
    def set_cached_metadata(_key: str, _val) -> None:
        pass


def _get_cache_policy():
    """Resolve active CachePolicyManager lazily without importing PySide6 at module load."""
    try:
        from ..core.cache_policy import get_cache_policy

        return get_cache_policy()
    except ImportError:
        return _DefaultProbeCachePolicy()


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
    fmt = get_default_registry().get(ext)
    if fmt is not None:
        return fmt.category.value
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
    detected = sniff_format(path, use_ffprobe=False)
    return normalize_ext(detected) or "BIN"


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
    mtime_ns = 0
    try:
        if p.is_file():
            st = p.stat()
            size_bytes = st.st_size
            mtime_ns = st.st_mtime_ns
        else:
            size_bytes = 0
    except OSError:
        size_bytes = 0

    policy = _get_cache_policy()
    cache_key = ""
    if policy.is_private() and mtime_ns:
        cache_key = f"probe:{p.resolve()}:{size_bytes}:{mtime_ns}:{bool(run_ffprobe)}:{custom_ffmpeg_path}"
        cached = policy.get_cached_metadata(cache_key)
        if isinstance(cached, FileProbeInfo):
            return cached
        if isinstance(cached, dict):
            try:
                return FileProbeInfo(**cached)
            except TypeError:
                pass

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
        elif ext in _TEXT_EXTS or category in {"Data", "Text", "Code"}:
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

    info = FileProbeInfo(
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
    if cache_key and policy.is_private():
        policy.set_cached_metadata(cache_key, info)
    return info


__all__ = [
    "FileProbeInfo",
    "detect_format_by_magic",
    "get_format_category",
    "probe_file",
    "shorten_middle",
]
