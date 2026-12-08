"""Conversion adapters package and default graph builder."""

from __future__ import annotations

from typing import Any, Callable

from ..graph import TARGET_CATALOG, ConversionGraph
from .ffmpeg_adapter import extract_video_keyframe_bytes, register_ffmpeg_edges
from .optional_adapters import inspect_optional_capabilities, register_optional_edges
from .pillow_adapter import register_pillow_edges
from .stdlib_adapter import register_stdlib_edges


def build_default_conversion_graph(
    *,
    ffmpeg_path: str = "",
    which_fn: Callable[[str], str | None] | None = None,
    find_spec_fn: Callable[[str], Any] | None = None,
) -> ConversionGraph:
    """Build the default ConversionGraph with FFmpeg, Pillow, Stdlib, and detected optional edges."""
    graph = ConversionGraph(catalog=TARGET_CATALOG)
    register_ffmpeg_edges(graph, ffmpeg_path=ffmpeg_path)
    register_pillow_edges(graph)
    register_stdlib_edges(graph)
    register_optional_edges(graph, which_fn=which_fn, find_spec_fn=find_spec_fn)
    return graph


__all__ = [
    "build_default_conversion_graph",
    "extract_video_keyframe_bytes",
    "inspect_optional_capabilities",
    "register_ffmpeg_edges",
    "register_optional_edges",
    "register_pillow_edges",
    "register_stdlib_edges",
]
