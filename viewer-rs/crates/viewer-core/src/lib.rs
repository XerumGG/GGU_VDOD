//! `viewer-core`: Pure-Rust image decoding, magic-byte sniffing, metadata/EXIF/histogram/palette
//! inspection, LRU caching with `rayon` background scheduling, and non-destructive transforms
//! for GGU Viewer.
//!
//! ZERO UI or windowing imports — strictly pure Rust core logic with Windows `WinError 32`
//! file-handle safety (every disk read opens, reads, and immediately drops the file handle).

pub mod buffer;
pub mod cache;
pub mod decoders;
pub mod error;
pub mod inspect;
pub mod ops;
pub mod sniff;
pub mod video;

pub use buffer::{DecodedImage, FrameData, PageMeta, PixelBuffer, PixelSample};
pub use cache::{
    BackdropMode, ChannelMode, DecodeEvent, DecodeScheduler, DecodedImageCache, TabId, TabMeta,
    TonemapMode, DEFAULT_CACHE_BUDGET_BYTES,
};
pub use decoders::{
    decode_bytes, decode_file, magick_fallback::discover_magick_path,
    magick_fallback::discover_magick_path_in, DecodeOptions, DEFAULT_MAGICK_MAX_STDOUT_BYTES,
    DEFAULT_MAGICK_TIMEOUT_MS,
};
pub use error::{Result, ViewerError};
pub use inspect::{
    compute_histogram, compute_sha256, extract_metadata, extract_palette, parse_png_text_chunks,
    Histogram, ImageMetadata, PaletteSwatch,
};
pub use ops::{
    apply_transforms, encode_jpeg, encode_png, encode_webp, CropRect, Rotation, TransformState,
};
pub use sniff::{
    sniff_bytes, sniff_file, ContainerKind, ImageFormat, SniffResult, VideoFormat,
    SNIFF_HEADER_BYTES,
};
pub use video::{
    build_audio_eq_lavfi_filter, default_mpv_vo_attempts, discover_mpv_path,
    discover_mpv_path_in, AudioEqPreset, DeinterlaceMode, MpvEngine, MpvEventKind,
    VideoAspectMode, VideoChapter, VideoEqState, VideoLoopMode, VideoMediaInfo, VideoTabState,
    VideoTrackInfo, AUDIO_EQ_FREQUENCIES,
};
