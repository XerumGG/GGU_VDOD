//! `viewer-core`: Pure-Rust image decoding, magic-byte sniffing, metadata/EXIF/histogram/palette
//! inspection, LRU caching with `rayon` background scheduling, and non-destructive transforms
//! for GGU Viewer.
//!
//! ZERO UI or windowing imports — strictly pure Rust core logic with Windows `WinError 32`
//! file-handle safety (every disk read opens, reads, and immediately drops the file handle).

pub mod archive;
pub mod audio;
pub mod buffer;
pub mod cache;
pub mod data_code;
pub mod decoders;
pub mod document;
pub mod error;
pub mod font;
pub mod inspect;
pub mod model3d;
pub mod ops;
pub mod photometric;
pub mod sniff;
pub mod video;

pub use archive::{
    cleanup_peek_cache, cleanup_stale_peek_sessions, compute_archive_sha256_cancellable,
    create_safe_parent_dirs, decode_b64_bytes, decode_ihex_bytes, default_peek_root_dir,
    discover_sevenz_path, discover_sevenz_path_in, extract_archive_auto, extract_native,
    extract_sevenz, format_unix_timestamp, global_peek_cache, is_unix_special_mode,
    is_windows_reserved_name, list_archive_auto, list_native, list_sevenz, make_staging_path,
    normalize_index_path, open_source_file, parse_iso_datetime_unix, parse_sevenz_slt,
    peek_member_auto, peek_native_entry, peek_sevenz_entry, publish_no_clobber,
    read_bounded_bytes, reject_link_or_reparse, release_peek_lease,
    resolve_archive_companion_path, sanitize_archive_rel_path, sanitize_cache_suffix,
    single_stream_entry_name, stream_to_staged_file, validate_split_volumes, write_peek_file,
    ArchiveColumnVisibility, ArchiveDrawerTab, ArchiveEngine, ArchiveEntry, ArchiveEvent,
    ArchiveIndex, ArchiveLimits, ArchiveOp, ArchiveScheduler, ArchiveSortKey, ArchiveStats,
    ArchiveStatusCode, ArchiveTabState, ContainerBreakdown, DestinationCollisionGuard, PeekCache,
    PeekKey, PeekLease, RawArchiveEntry, SourceFingerprint, StagedCopyStats, TempPartGuard,
    EXTRACT_MAX_TOTAL_BYTES, MAX_NESTED_DEPTH, PEEK_CACHE_MAX_BYTES, PEEK_MAX_BYTES,
};
pub use audio::{
    analyze_audio_file, deduplicate_and_format_tags, discover_ffmpeg_path,
    discover_ffmpeg_path_in, format_tag_key, parse_lrc, read_audio_metadata,
    render_spectrogram_rgba, slice_spectrogram_rgba, spectrogram_palette_rgba, AudioAnalysis,
    AudioAnalysisCache, AudioAnalysisEvent, AudioAnalysisScheduler, AudioChannelMode,
    AudioMetadata, AudioTabState, AudioViewMode, LrcLine, DEFAULT_AUDIO_ANALYSIS_CACHE_BYTES,
    SPECTROGRAM_BINS, SPECTROGRAM_SLICES, WAVEFORM_BUCKETS,
};
pub use buffer::{DecodedImage, FrameData, PageMeta, PixelBuffer, PixelSample};
pub use cache::{
    BackdropMode, ChannelMode, DecodeEvent, DecodeScheduler, DecodedImageCache, TabId, TabMeta,
    TonemapMode, DEFAULT_CACHE_BUDGET_BYTES,
};
pub use data_code::{
    build_line_starts, collect_all_expandable_paths, collect_paths_to_depth, decode_text_bytes,
    detect_csv_delimiter, extract_text_outline, filter_table_indices, flatten_visible_tree,
    format_row_csv, line_slice, load_data_code_file, load_spreadsheet_sheets, markdown_plain_text,
    parse_csv_sheet, parse_data_tree, parse_markdown_gfm, pretty_format_json_or_xml, probe_sqlite,
    query_sqlite_window, read_text_file_bounded, search_markdown, search_text_lines,
    search_tree_nodes, sort_table_indices, strip_rtf_to_plain_text, DataCodeDrawerTab,
    DataCodeEvent, DataCodeLoadResult, DataCodeMetadata, DataCodeOutlineItem, DataCodeScheduler,
    DataCodeTabState, DataCodeViewMode, DataSearchHit, DataTreeNode, FlatTreeRow, LineEnding,
    MdBlock, MdDocument, SortDir, SqliteProbeResult, SqliteTableMeta, SyntaxHighlighter,
    SyntaxTokenKind, TableSheet, DEFAULT_SQLITE_WINDOW_LIMIT, HEAD_PREVIEW_BYTES,
    MAX_CSV_ROWS, MAX_FULL_TEXT_BYTES, MAX_HIGHLIGHT_CACHE_LINES, MINIFIED_LINE_CLAMP_CHARS,
};
pub use decoders::{
    decode_bytes, decode_file, magick_fallback::build_magick_args,
    magick_fallback::discover_magick_path, magick_fallback::discover_magick_path_in, DecodeOptions,
    DEFAULT_MAGICK_MAX_STDOUT_BYTES, DEFAULT_MAGICK_TIMEOUT_MS,
};
pub use document::{
    discover_ddjvu_path, discover_ddjvu_path_in, discover_gs_path, discover_gs_path_in,
    discover_mutool_path, discover_mutool_path_in, discover_pdfium_path, discover_pdfium_path_in,
    extract_document_page_text, extract_page_stext, list_cbz_image_entries, natural_cmp,
    office_plain_text, parse_office_document, parse_pam_frames, probe_cbz_document,
    probe_djvu_document, probe_document, probe_mupdf_document, probe_ps_eps_document,
    render_cbz_page, render_djvu_page, render_document_page, render_mupdf_page,
    render_mupdf_pages_batch, render_ps_eps_page, search_document, search_mupdf_document,
    search_office_document, DocPageKey, DocumentBookmark, DocumentDrawerTab, DocumentEvent,
    DocumentLayoutMode, DocumentMetadata, DocumentPageCache, DocumentProbeResult,
    DocumentReadingTheme, DocumentScheduler, DocumentTabState, DocumentZoomMode, OfficeBlock,
    OfficeDocument, OutlineItem, PageTextData, PageTextLine, PdfiumWorker, RenderedDocPage,
    SearchHit, SearchMatchBox, DEFAULT_DOCUMENT_PAGE_CACHE_BYTES,
};
pub use error::{Result, ViewerError};
pub use font::{
    extract_glyph_outline, load_font_bytes, load_font_document, parse_bdf_font, parse_pcf_font,
    search_glyphs, BdfGlyphBitmap, FontAxis, FontDocument, FontDrawerTab, FontEvent, FontFace,
    FontMetadata, FontMetrics, FontNamedInstance, FontScheduler, FontSpecimenPreset, FontTabState,
    FontViewMode, GlyphEntry, GlyphOutline, OutlineCmd, SfntTableEntry,
};
pub use inspect::{
    compute_histogram, compute_sha256, extract_metadata, extract_palette, parse_png_text_chunks,
    Histogram, ImageMetadata, PaletteSwatch,
};
pub use model3d::{
    apply_morph_targets, build_ibl_from_hdri_path, build_procedural_ibl, compute_mesh_audit,
    compute_missing_normals_and_tangents, discover_assimp_path, discover_assimp_path_in,
    discover_blender_path, discover_blender_path_in, evaluate_pose, explode_offset_for_primitive,
    load_model3d_file, load_model3d_file_with_backends, load_via_assimp, load_via_blender,
    raycast_scene, AlphaMode, AnimationChannel, AnimationChannelTarget, AnimationClip,
    AnimationInterpolation, EvaluatedPose, IblEnvironment, MeasurementReadout, MeshHealthAudit,
    MeshPrimitive, Model3DDrawerTab, Model3DEvent, Model3DScheduler, Model3DTabState, MorphTarget,
    PbrMaterial, PrimitiveTopologyMode, RaycastHit, Scene3D, SceneBounds, SceneNode, SceneStats,
    SceneTexture, ShadingMode, SkinData, StudioLightPreset, UpAxis, Vertex3D, IBL_BASE_HEIGHT,
    IBL_BASE_WIDTH, IBL_HDR_SCALE, IBL_MIP_COUNT, MAX_3D_CONVERT_CACHE_BYTES, MAX_JOINTS,
    MAX_MODEL3D_FILE_BYTES, MAX_TEXTURE_DIM,
};
pub use ops::{
    apply_transforms, encode_jpeg, encode_png, encode_webp, CropRect, Rotation, TransformState,
};
pub use photometric::{
    kelvin_to_rgb, load_photometric_document, parse_ies, parse_ldt, render_wall_wash_rgba,
    PhotometricDocument, PhotometricDrawerTab, PhotometricEvent, PhotometricScheduler,
    PhotometricSymmetry, PhotometricTabState, PhotometricViewMode,
};
pub use sniff::{
    is_mpeg_ts_bytes, sniff_bytes, sniff_file, ArchiveFormat, AudioFormat, CodeLang, ContainerKind,
    DataCodeFormat, DocumentFormat, FontFormat, ImageFormat, Model3DFormat, PhotometricFormat,
    SniffResult, VideoFormat, ALL_ARCHIVE_EXTENSIONS, ALL_AUDIO_EXTENSIONS,
    ALL_DATA_CODE_EXTENSIONS, ALL_DOCUMENT_EXTENSIONS, ALL_FONT_EXTENSIONS, ALL_MODEL3D_EXTENSIONS,
    ALL_PHOTOMETRIC_EXTENSIONS, ALL_VIDEO_EXTENSIONS, EXCLUDED_MEDIA_EXTENSIONS,
    SNIFF_HEADER_BYTES,
};
pub use video::{
    build_audio_eq_lavfi_filter, default_mpv_vo_attempts, discover_mpv_path,
    discover_mpv_path_in, AudioEqPreset, DeinterlaceMode, MpvEngine, MpvEventKind,
    VideoAspectMode, VideoChapter, VideoEqState, VideoLoopMode, VideoMediaInfo, VideoTabState,
    VideoTrackInfo, AUDIO_EQ_FREQUENCIES,
};
