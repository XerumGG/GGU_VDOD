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
    shorten_middle,
)
from .hardware import (
    ComputeDevice,
    detect_compute_devices,
    get_cached_compute_devices,
    resolve_compute_device,
)
from .probe import FileProbeInfo, detect_format_by_magic, get_format_category, probe_file

__all__ = [
    "ComputeDevice",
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
    "detect_compute_devices",
    "detect_format_by_magic",
    "extract_video_keyframe_bytes",
    "get_cached_compute_devices",
    "get_format_category",
    "inspect_optional_capabilities",
    "normalize_ext",
    "probe_file",
    "resolve_compute_device",
    "shorten_middle",
]
