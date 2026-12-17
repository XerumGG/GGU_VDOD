"""Native Python Universal File Converter package (pure-Python core + Qt worker)."""

from .adapters import (
    build_default_conversion_graph,
    extract_video_keyframe_bytes,
    inspect_optional_capabilities,
)
from .engine import (
    TargetOption,
    UniversalConverter,
    build_universal_converter,
    get_universal_converter,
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
    TraversionGraph,
    normalize_ext,
    shorten_middle,
)
from .hardware import (
    ComputeDevice,
    detect_compute_devices,
    get_cached_compute_devices,
    resolve_compute_device,
    verify_encoder_self_test,
)
from .models import (
    ConversionContext,
    ConversionEdge as EdgeSpec,
    ConversionRoute as RouteSpec,
    FileFormat,
    SecurityError,
)
from .pipeline import ConversionPipeline
from .probe import FileProbeInfo, detect_format_by_magic, get_format_category, probe_file
from .registry import (
    CapabilityCache,
    FormatRegistry,
    canon_ext,
    get_app_cache_dir,
    get_capability_cache_path,
    get_default_registry,
    sniff_format,
)

__all__ = [
    "CapabilityCache",
    "ComputeDevice",
    "ConversionCancelledError",
    "ConversionContext",
    "ConversionEdge",
    "ConversionError",
    "ConversionGraph",
    "ConversionPipeline",
    "ConversionRoute",
    "EdgeSpec",
    "FileFormat",
    "FileProbeInfo",
    "FormatCategory",
    "FormatRegistry",
    "FormatSpec",
    "RouteSpec",
    "SecurityError",
    "TARGET_CATALOG",
    "TargetOption",
    "TraversionGraph",
    "UniversalConverter",
    "build_default_conversion_graph",
    "build_universal_converter",
    "canon_ext",
    "detect_compute_devices",
    "detect_format_by_magic",
    "extract_video_keyframe_bytes",
    "get_app_cache_dir",
    "get_cached_compute_devices",
    "get_capability_cache_path",
    "get_default_registry",
    "get_format_category",
    "get_universal_converter",
    "inspect_optional_capabilities",
    "normalize_ext",
    "probe_file",
    "resolve_compute_device",
    "shorten_middle",
    "sniff_format",
    "verify_encoder_self_test",
]
