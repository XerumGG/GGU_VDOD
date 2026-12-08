"""Native Python Universal File Converter package (pure-Python core + Qt worker)."""

from .adapters import (
    build_default_conversion_graph,
    extract_video_keyframe_bytes,
    inspect_optional_capabilities,
)
from .graph import (
    TARGET_CATALOG,
    ConversionCancelledError,
    ConversionEdge,
    ConversionError,
    ConversionGraph,
    ConversionRoute,
    FormatCategory,
    FormatSpec,
    normalize_ext,
)
from .probe import FileProbeInfo, detect_format_by_magic, get_format_category, probe_file

__all__ = [
    "ConversionCancelledError",
    "ConversionEdge",
    "ConversionError",
    "ConversionGraph",
    "ConversionRoute",
    "FileProbeInfo",
    "FormatCategory",
    "FormatSpec",
    "TARGET_CATALOG",
    "build_default_conversion_graph",
    "detect_format_by_magic",
    "extract_video_keyframe_bytes",
    "get_format_category",
    "inspect_optional_capabilities",
    "normalize_ext",
    "probe_file",
]
