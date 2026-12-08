"""Pure-Python conversion graph, format catalog, and multi-hop route executor."""

from __future__ import annotations

from dataclasses import dataclass
import heapq
import inspect
from pathlib import Path
import shutil
import tempfile
import threading
from typing import Any, Callable, Literal

FormatCategory = Literal[
    "Video",
    "Audio",
    "Image",
    "Vector",
    "Document",
    "Data",
    "Archive",
]

_EXT_ALIASES: dict[str, str] = {
    "JPEG": "JPG",
    "JPE": "JPG",
    "TIF": "TIFF",
    "HTM": "HTML",
    "MARKDOWN": "MD",
    "MK3D": "MKV",
    "MKA": "MKV",
    "GZIP": "GZ",
}


class ConversionError(RuntimeError):
    """Raised when a conversion route is unavailable or fails during execution."""


class ConversionCancelledError(ConversionError):
    """Raised when a conversion is cancelled via cancel_event."""


def normalize_ext(ext: str | None) -> str:
    """Normalize a file extension or format token to canonical uppercase without leading dots."""
    if not ext:
        return ""
    cleaned = str(ext).strip().lstrip(".").upper()
    if not cleaned:
        return ""
    return _EXT_ALIASES.get(cleaned, cleaned)


def shorten_middle(text: str, max_len: int = 28) -> str:
    """Shorten text in the middle using an ellipsis when longer than max_len."""
    raw = str(text or "")
    if max_len <= 0:
        return ""
    if len(raw) <= max_len:
        return raw
    if max_len == 1:
        return "…"
    if max_len == 2:
        return raw[0] + "…"
    keep = max_len - 1
    head = (keep + 1) // 2
    tail = keep // 2
    return f"{raw[:head]}…{raw[-tail:]}" if tail > 0 else f"{raw[:head]}…"


@dataclass(frozen=True)
class FormatSpec:
    """Target format metadata for the Universal Converter catalog."""

    ext: str
    category: FormatCategory
    engine: str
    description: str = ""


# Deduplicated target catalog: every format listed exactly once.
TARGET_CATALOG: tuple[FormatSpec, ...] = (
    FormatSpec("MP4", "Video", "FFmpeg", "MPEG-4 Part 14 video container"),
    FormatSpec("MKV", "Video", "FFmpeg", "Matroska multimedia container"),
    FormatSpec("WEBM", "Video", "FFmpeg", "WebM VP9/AV1 open video"),
    FormatSpec("MOV", "Video", "FFmpeg", "Apple QuickTime movie container"),
    FormatSpec("GIF", "Image", "Pillow", "Animated or static Graphics Interchange Format"),
    FormatSpec("MP3", "Audio", "FFmpeg", "MPEG-1/2 Audio Layer III"),
    FormatSpec("WAV", "Audio", "FFmpeg", "Uncompressed PCM waveform audio"),
    FormatSpec("FLAC", "Audio", "FFmpeg", "Free Lossless Audio Codec"),
    FormatSpec("OPUS", "Audio", "FFmpeg", "Low-latency Opus interactive audio"),
    FormatSpec("PNG", "Image", "Pillow", "Lossless Portable Network Graphics"),
    FormatSpec("JPG", "Image", "Pillow", "JPEG compressed raster image"),
    FormatSpec("WEBP", "Image", "Pillow", "Modern WebP raster image"),
    FormatSpec("ICO", "Image", "Pillow", "Windows multi-resolution icon"),
    FormatSpec("SVG", "Vector", "vtracer", "Scalable Vector Graphics"),
    FormatSpec("PDF", "Document", "Pillow", "Portable Document Format"),
    FormatSpec("DOCX", "Document", "Pandoc", "Microsoft Word OpenXML document"),
    FormatSpec("JSON", "Data", "Stdlib", "JavaScript Object Notation"),
    FormatSpec("CSV", "Data", "Stdlib", "Comma-separated tabular data"),
    FormatSpec("XML", "Data", "Stdlib", "Extensible Markup Language"),
    FormatSpec("MD", "Document", "Stdlib", "Markdown formatted text"),
    FormatSpec("HTML", "Document", "Stdlib", "HyperText Markup Language"),
    FormatSpec("TXT", "Document", "Stdlib", "Plain UTF-8 text"),
    FormatSpec("ZIP", "Archive", "Stdlib", "ZIP compressed archive"),
)


@dataclass(frozen=True)
class ConversionEdge:
    """Directed transformation edge between two normalized format extensions."""

    src_ext: str
    dst_ext: str
    cost: float
    engine: str
    handler: Callable[..., Any]
    is_lossless: bool = False


@dataclass(frozen=True)
class ConversionRoute:
    """Resolved single-hop or multi-hop path from source to target extension."""

    src_ext: str
    dst_ext: str
    edges: tuple[ConversionEdge, ...]
    hops: tuple[str, ...]
    engines: tuple[str, ...]
    total_cost: float
    steps: int


def _direct_copy_handler(src_path: Path, dst_path: Path, options: dict[str, Any]) -> Path:
    """Copy a file directly when source and target formats match without transcoding."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_path, dst_path)
    return dst_path


def _invoke_handler(
    handler: Callable[..., Any],
    src_path: Path,
    dst_path: Path,
    step_options: dict[str, Any],
) -> Path:
    """Invoke a 2-arg or 3-arg edge handler and verify output creation."""
    try:
        sig = inspect.signature(handler)
        params = [
            p
            for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        accepts_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
    except (TypeError, ValueError):
        params = []
        accepts_varargs = True

    if accepts_varargs or len(params) >= 3:
        result = handler(src_path, dst_path, step_options)
    else:
        result = handler(src_path, dst_path)

    out_path = Path(result) if result is not None else dst_path
    if not out_path.is_file():
        raise ConversionError(f"Conversion handler did not produce output file: {out_path}")
    return out_path


class ConversionGraph:
    """Directed weighted format conversion graph supporting Dijkstra routing."""

    def __init__(self, catalog: tuple[FormatSpec, ...] = TARGET_CATALOG) -> None:
        self._formats: dict[str, FormatSpec] = {}
        self._edges: dict[str, list[ConversionEdge]] = {}
        for spec in catalog:
            self.register_format(spec)

    def register_format(self, spec: FormatSpec) -> None:
        """Register or replace a deduplicated format spec in the graph catalog."""
        ext = normalize_ext(spec.ext)
        if not ext:
            raise ValueError("FormatSpec.ext must be non-empty")
        normalized = FormatSpec(
            ext=ext,
            category=spec.category,
            engine=spec.engine,
            description=spec.description,
        )
        self._formats[ext] = normalized

    def formats(self) -> tuple[FormatSpec, ...]:
        """Return all registered catalog formats in insertion order."""
        return tuple(self._formats.values())

    def get_format(self, ext: str) -> FormatSpec | None:
        """Return the FormatSpec for an extension, or None if not in catalog."""
        return self._formats.get(normalize_ext(ext))

    def add_edge(self, edge: ConversionEdge) -> None:
        """Register a directed conversion edge with normalized extensions."""
        src = normalize_ext(edge.src_ext)
        dst = normalize_ext(edge.dst_ext)
        if not src or not dst:
            raise ValueError("ConversionEdge src_ext and dst_ext must be non-empty")
        normalized_edge = ConversionEdge(
            src_ext=src,
            dst_ext=dst,
            cost=float(edge.cost),
            engine=edge.engine,
            handler=edge.handler,
            is_lossless=bool(edge.is_lossless),
        )
        self._edges.setdefault(src, []).append(normalized_edge)

    def edges_from(self, src_ext: str) -> tuple[ConversionEdge, ...]:
        """Return all outgoing edges from a source extension."""
        return tuple(self._edges.get(normalize_ext(src_ext), ()))

    def all_edges(self) -> tuple[ConversionEdge, ...]:
        """Return all registered edges in the graph."""
        out: list[ConversionEdge] = []
        for edges in self._edges.values():
            out.extend(edges)
        return tuple(out)

    def _is_known_format(self, ext: str) -> bool:
        if ext in self._formats or ext in self._edges:
            return True
        return any(e.dst_ext == ext for edges in self._edges.values() for e in edges)

    @staticmethod
    def _effective_edge_cost(edge: ConversionEdge, pref: str) -> float:
        if not pref or pref == "auto":
            return edge.cost
        engine_lower = edge.engine.strip().lower()
        if engine_lower == pref or pref in engine_lower:
            return edge.cost
        # Strongly penalize non-preferred engines while preserving graceful fallback
        # when the preferred engine cannot complete a step.
        return edge.cost + 100.0

    def find_route(
        self,
        src_ext: str,
        dst_ext: str,
        *,
        prefer_engine: str = "auto",
    ) -> ConversionRoute | None:
        """Find the shortest conversion route via Dijkstra, honoring prefer_engine."""
        src = normalize_ext(src_ext)
        dst = normalize_ext(dst_ext)
        if not src or not dst:
            return None

        pref = (prefer_engine or "auto").strip().lower()

        if src == dst:
            self_edges = [e for e in self._edges.get(src, ()) if e.dst_ext == dst]
            if self_edges:
                best = min(
                    self_edges,
                    key=lambda e: (self._effective_edge_cost(e, pref), e.cost, e.engine),
                )
                return ConversionRoute(
                    src_ext=src,
                    dst_ext=dst,
                    edges=(best,),
                    hops=(src, dst),
                    engines=(best.engine,),
                    total_cost=best.cost,
                    steps=1,
                )
            if self._is_known_format(src):
                copy_edge = ConversionEdge(
                    src_ext=src,
                    dst_ext=dst,
                    cost=0.1,
                    engine="Copy",
                    handler=_direct_copy_handler,
                    is_lossless=True,
                )
                return ConversionRoute(
                    src_ext=src,
                    dst_ext=dst,
                    edges=(copy_edge,),
                    hops=(src, dst),
                    engines=(copy_edge.engine,),
                    total_cost=copy_edge.cost,
                    steps=1,
                )
            return None

        # Dijkstra shortest path: priority key is (effective_cost, steps, real_cost, seq, node, path_edges)
        seq = 0
        heap: list[tuple[float, int, float, int, str, tuple[ConversionEdge, ...]]] = [
            (0.0, 0, 0.0, seq, src, ())
        ]
        best_state: dict[str, tuple[float, int, float]] = {src: (0.0, 0, 0.0)}

        while heap:
            eff_cost, steps, real_cost, _, node, path_edges = heapq.heappop(heap)
            if node == dst and path_edges:
                hops = (src,) + tuple(e.dst_ext for e in path_edges)
                engines = tuple(e.engine for e in path_edges)
                return ConversionRoute(
                    src_ext=src,
                    dst_ext=dst,
                    edges=path_edges,
                    hops=hops,
                    engines=engines,
                    total_cost=round(real_cost, 6),
                    steps=len(path_edges),
                )

            recorded = best_state.get(node)
            if recorded is not None and (eff_cost, steps, real_cost) > recorded:
                continue

            for edge in self._edges.get(node, ()):
                if edge.dst_ext == node:
                    continue
                next_eff = eff_cost + self._effective_edge_cost(edge, pref)
                next_steps = steps + 1
                next_real = real_cost + edge.cost
                state = (next_eff, next_steps, next_real)
                prev = best_state.get(edge.dst_ext)
                if prev is None or state < prev:
                    best_state[edge.dst_ext] = state
                    seq += 1
                    heapq.heappush(
                        heap,
                        (next_eff, next_steps, next_real, seq, edge.dst_ext, path_edges + (edge,)),
                    )

        return None

    def reachable_targets(
        self,
        src_ext: str,
        *,
        prefer_engine: str = "auto",
    ) -> set[str]:
        """Return all catalog formats reachable from src_ext (including valid same-ext)."""
        src = normalize_ext(src_ext)
        if not src:
            return set()
        reachable: set[str] = set()
        for fmt in self._formats:
            if self.find_route(src, fmt, prefer_engine=prefer_engine) is not None:
                reachable.add(fmt)
        return reachable

    @staticmethod
    def _wait_if_paused(
        pause_event: threading.Event | None,
        cancel_event: threading.Event | None,
    ) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise ConversionCancelledError("Conversion cancelled")
        while pause_event is not None and pause_event.is_set():
            if cancel_event is not None and cancel_event.is_set():
                raise ConversionCancelledError("Conversion cancelled")
            threading.Event().wait(0.1)
        if cancel_event is not None and cancel_event.is_set():
            raise ConversionCancelledError("Conversion cancelled")

    def execute_route(
        self,
        src_path: Path | str,
        dst_path: Path | str,
        *,
        prefer_engine: str = "auto",
        options: dict[str, Any] | None = None,
        cancel_event: threading.Event | None = None,
        pause_event: threading.Event | None = None,
        progress_cb: Callable[[float, str], None] | None = None,
        log_cb: Callable[[str], None] | None = None,
    ) -> Path:
        """Execute a 1-hop or multi-hop conversion inside an isolated temporary directory."""
        src = Path(src_path)
        dst = Path(dst_path)
        opts = dict(options or {})

        if not src.is_file():
            raise ConversionError(f"Source file does not exist: {src}")

        self._wait_if_paused(pause_event, cancel_event)

        src_ext = normalize_ext(opts.get("src_ext") or src.suffix)
        if not src_ext:
            from .probe import detect_format_by_magic

            src_ext = normalize_ext(detect_format_by_magic(src))
        dst_ext = normalize_ext(opts.get("dst_ext") or dst.suffix)
        if not src_ext or not dst_ext:
            raise ConversionError(f"Unable to resolve source/target extension ({src_ext!r} -> {dst_ext!r})")

        route = self.find_route(src_ext, dst_ext, prefer_engine=prefer_engine)
        if route is None:
            raise ConversionError(f"No conversion route available from {src_ext} to {dst_ext}")

        dst.parent.mkdir(parents=True, exist_ok=True)
        if log_cb is not None:
            log_cb(
                f"[Graph] Route {' -> '.join(route.hops)} "
                f"({route.steps} step{'s' if route.steps != 1 else ''}, "
                f"engines: {', '.join(route.engines)})"
            )

        tmp_ctx = tempfile.TemporaryDirectory(prefix="ggu_conv_")
        try:
            tmp_dir = Path(tmp_ctx.name)
            current_input = src
            total_steps = len(route.edges)

            for idx, edge in enumerate(route.edges):
                self._wait_if_paused(pause_event, cancel_event)
                is_last = idx == total_steps - 1
                step_target = (
                    tmp_dir / f"step_{idx + 1}_final.{edge.dst_ext.lower()}"
                    if is_last
                    else tmp_dir / f"step_{idx + 1}.{edge.dst_ext.lower()}"
                )

                def _step_progress(frac: float, detail: str = "") -> None:
                    if progress_cb is None:
                        return
                    clamped = max(0.0, min(1.0, float(frac)))
                    overall = ((idx + clamped) / total_steps) * 100.0
                    label = detail or f"{edge.engine}: {edge.src_ext} -> {edge.dst_ext}"
                    progress_cb(overall, label)

                if progress_cb is not None:
                    _step_progress(0.0, f"{edge.engine}: {edge.src_ext} -> {edge.dst_ext}")
                if log_cb is not None:
                    log_cb(f"[Step {idx + 1}/{total_steps}] {edge.src_ext} -> {edge.dst_ext} via {edge.engine}")

                step_options = dict(opts)
                step_options.update(
                    {
                        "_cancel_event": cancel_event,
                        "_pause_event": pause_event,
                        "_progress_cb": _step_progress,
                        "_log_cb": log_cb,
                        "_step_index": idx,
                        "_total_steps": total_steps,
                        "_src_ext": edge.src_ext,
                        "_dst_ext": edge.dst_ext,
                        "_engine": edge.engine,
                        "_temp_dir": tmp_dir,
                    }
                )

                produced = _invoke_handler(edge.handler, current_input, step_target, step_options)
                self._wait_if_paused(pause_event, cancel_event)
                current_input = produced

                if progress_cb is not None:
                    _step_progress(1.0, f"{edge.engine}: {edge.src_ext} -> {edge.dst_ext}")

            if os_samefile_safe(src, dst):
                raise ConversionError(f"Refusing to overwrite source file: {dst}")

            # Move/copy final output out of temporary workspace atomically where possible.
            if dst.exists():
                dst.unlink()
            try:
                shutil.move(str(current_input), str(dst))
            except OSError:
                shutil.copy2(current_input, dst)

            if not dst.is_file():
                raise ConversionError(f"Failed to materialize output file: {dst}")

            if log_cb is not None:
                log_cb(f"[Done] Saved {dst}")
            return dst
        finally:
            try:
                tmp_ctx.cleanup()
            except OSError:
                shutil.rmtree(tmp_ctx.name, ignore_errors=True)


def os_samefile_safe(path_a: Path, path_b: Path) -> bool:
    """Return True when two paths resolve to the exact same existing file."""
    try:
        return path_a.exists() and path_b.exists() and path_a.resolve() == path_b.resolve()
    except OSError:
        return False


__all__ = [
    "ConversionCancelledError",
    "ConversionEdge",
    "ConversionError",
    "ConversionGraph",
    "ConversionRoute",
    "FormatCategory",
    "FormatSpec",
    "TARGET_CATALOG",
    "normalize_ext",
    "shorten_middle",
]
