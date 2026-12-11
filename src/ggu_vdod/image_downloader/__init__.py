"""Raw & High-Resolution Image Downloader backend package."""

from .cdn_unresizer import (
    HeadCheckResult,
    async_verify_url_head,
    get_upgrade_candidates,
    resolve_best_image_url,
    upgrade_cdn_url,
    verify_url_head,
)
from .downloader import ImageDownloader, clear_private_session_state
from .extractors import detect_image_engines, extract_images, parse_html_images
from .models import (
    IMAGE_EXTENSIONS,
    RAW_IMAGE_EXTENSIONS,
    ImageAsset,
    ImageDownloadOptions,
    ImageJobResult,
    coerce_options,
    meets_min_resolution,
    parse_min_resolution,
    sanitize_filename,
)
from .postprocess import postprocess_image, strip_image_metadata, strip_svg_metadata

__all__ = [
    "IMAGE_EXTENSIONS",
    "RAW_IMAGE_EXTENSIONS",
    "HeadCheckResult",
    "ImageAsset",
    "ImageDownloadOptions",
    "ImageDownloader",
    "ImageJobResult",
    "async_verify_url_head",
    "clear_private_session_state",
    "coerce_options",
    "detect_image_engines",
    "extract_images",
    "get_upgrade_candidates",
    "meets_min_resolution",
    "parse_html_images",
    "parse_min_resolution",
    "postprocess_image",
    "resolve_best_image_url",
    "sanitize_filename",
    "strip_image_metadata",
    "strip_svg_metadata",
    "upgrade_cdn_url",
    "verify_url_head",
]
