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
    "parse_html_images",
    "postprocess_image",
    "resolve_best_image_url",
    "strip_image_metadata",
    "strip_svg_metadata",
    "upgrade_cdn_url",
    "verify_url_head",
]
