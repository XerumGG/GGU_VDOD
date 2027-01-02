use std::collections::HashSet;
use std::fs;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::sync::atomic::AtomicBool;
use std::sync::Arc;

use viewer_core::{
    default_peek_root_dir, is_mpeg_ts_bytes, sniff_file, ArchiveFormat, AudioFormat,
    AudioMetadata, ContainerKind, CropRect, DataCodeFormat, DecodedImage, DocumentFormat,
    DocumentLayoutMode, DocumentZoomMode, FontFormat, Histogram, ImageFormat, ImageMetadata,
    LrcLine, Model3DFormat, OutlineItem, PaletteSwatch, PeekLease, PhotometricFormat, PixelBuffer,
    PixelSample, Rotation, SniffResult, StudioLightPreset, SyntaxTokenKind, TabId, TabMeta,
    TransformState, VideoFormat, VideoMediaInfo, ALL_ARCHIVE_EXTENSIONS, ALL_AUDIO_EXTENSIONS,
    ALL_DATA_CODE_EXTENSIONS, ALL_DOCUMENT_EXTENSIONS, ALL_FONT_EXTENSIONS,
    ALL_MODEL3D_EXTENSIONS, ALL_PHOTOMETRIC_EXTENSIONS, ALL_VIDEO_EXTENSIONS,
};
use crate::i18n::I18n;
use crate::icons;
use crate::message::Model3DClipAxis;
use crate::theme::{rgb8, ViewerTheme};

/// Per-tab Phase 6B Studio lighting, CAD cross-section, exploded view, and 3D ruler state.
#[derive(Debug, Clone)]
pub struct Model3DStudioState {
    pub light_preset: StudioLightPreset,
    pub custom_hdri_name: Option<String>,
    pub show_skybox: bool,
    pub env_rotation_deg: f32,
    pub env_exposure: f32,
    pub clip_axis: Model3DClipAxis,
    pub clip_flip: bool,
    pub clip_offset: f32,
    pub explode_factor: f32,
    pub measure_mode: bool,
    pub measure_points: Vec<[f32; 3]>,
    pub measure_snapped: bool,
    pub studio_section_open: bool,
    pub hdri_loading: bool,
}

impl Default for Model3DStudioState {
    fn default() -> Self {
        Self {
            light_preset: StudioLightPreset::StudioSoftbox,
            custom_hdri_name: None,
            show_skybox: false,
            env_rotation_deg: 0.0,
            env_exposure: 1.0,
            clip_axis: Model3DClipAxis::Off,
            clip_flip: false,
            clip_offset: 0.0,
            explode_factor: 0.0,
            measure_mode: false,
            measure_points: Vec::new(),
            measure_snapped: false,
            studio_section_open: true,
            hdri_loading: false,
        }
    }
}

/// True if `path` has an equirectangular HDRI extension (`.hdr` or `.exr`).
pub fn is_hdri_extension(path: &Path) -> bool {
    path.extension()
        .and_then(|e| e.to_str())
        .is_some_and(|e| e.eq_ignore_ascii_case("hdr") || e.eq_ignore_ascii_case("exr"))
}

/// Virtualized horizontal tab-strip layout window with guaranteed active-tab expansion
/// and strict width budgeting so right-pinned window controls are never clipped.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct TabStripWindow {
    pub start: usize,
    pub end: usize,
    pub visible_count: usize,
    pub active_tab_width: f32,
    pub inactive_tab_width: f32,
    pub total_used_width: f32,
    pub is_compact: bool,
    pub is_pip: bool,
    pub max_scroll: usize,
}

pub const MIN_INACTIVE_TAB_WIDTH: f32 = 30.0;
pub const MAX_TAB_WIDTH: f32 = 180.0;
pub const ACTIVE_MIN_TAB_WIDTH: f32 = 160.0;
pub const TAB_GAP_PX: f32 = 2.0;

/// Compute the available pixel width for the tab strip inside the 34px titlebar
/// after pinning left (search + count badge), `+` new tab button, and right window controls.
pub fn compute_tab_strip_available_width(window_width: f32, total_tabs: usize) -> f32 {
    let left_fixed = if total_tabs > 20 { 84.0 } else { 36.0 };
    let new_tab_fixed = 34.0;
    let right_controls_fixed = 122.0; // 3 x 38px + 2 x 2px spacing + 4px padding
    let outer_margins = 20.0;
    (window_width - left_fixed - new_tab_fixed - right_controls_fixed - outer_margins).max(0.0)
}

/// Compute the virtualized slice of visible tabs and exact active/inactive widths.
/// Guarantees `total_used_width <= available_width`, keeps the active tab inside `[start..end)`
/// with at least `160.0px` width (clamped to `available_width`), and compresses inactive tabs
/// smoothly down to `30.0px` icon pips for 1 to 1,000+ tabs.
pub fn compute_visible_tab_window(
    total_tabs: usize,
    available_width: f32,
    scroll_offset: usize,
    active_index: Option<usize>,
) -> TabStripWindow {
    let avail = available_width.max(0.0);
    if total_tabs == 0 || avail < 1.0 {
        return TabStripWindow {
            start: 0,
            end: 0,
            visible_count: 0,
            active_tab_width: 0.0,
            inactive_tab_width: 0.0,
            total_used_width: 0.0,
            is_compact: false,
            is_pip: false,
            max_scroll: 0,
        };
    }

    if total_tabs == 1 {
        let w = avail.min(MAX_TAB_WIDTH);
        return TabStripWindow {
            start: 0,
            end: 1,
            visible_count: 1,
            active_tab_width: w,
            inactive_tab_width: w,
            total_used_width: w,
            is_compact: w < 84.0,
            is_pip: w <= 46.0,
            max_scroll: 0,
        };
    }

    let has_active = active_index.is_some_and(|i| i < total_tabs);
    let (visible_count, active_tab_width, inactive_tab_width) = if has_active {
        let active_min = ACTIVE_MIN_TAB_WIDTH.min(avail);
        let rem = (avail - active_min).max(0.0);
        let max_inactive = (rem / (MIN_INACTIVE_TAB_WIDTH + TAB_GAP_PX)).floor() as usize;
        let visible_inactive = (total_tabs - 1).min(max_inactive);
        let visible_count = 1 + visible_inactive;
        let gaps = (visible_count.saturating_sub(1) as f32) * TAB_GAP_PX;
        let pure_avail = (avail - gaps).max(0.0);

        if visible_inactive == 0 {
            let w = pure_avail.min(MAX_TAB_WIDTH);
            (1, w, w)
        } else {
            let equal_w = (pure_avail / visible_count as f32).min(MAX_TAB_WIDTH);
            if equal_w >= ACTIVE_MIN_TAB_WIDTH {
                (visible_count, equal_w, equal_w)
            } else {
                let act_w = ACTIVE_MIN_TAB_WIDTH.min(pure_avail);
                let inact_w = ((pure_avail - act_w) / visible_inactive as f32)
                    .clamp(MIN_INACTIVE_TAB_WIDTH, MAX_TAB_WIDTH);
                (visible_count, act_w, inact_w)
            }
        }
    } else {
        let max_vis = ((avail + TAB_GAP_PX) / (MIN_INACTIVE_TAB_WIDTH + TAB_GAP_PX))
            .floor()
            .max(1.0) as usize;
        let visible_count = total_tabs.min(max_vis);
        let gaps = (visible_count.saturating_sub(1) as f32) * TAB_GAP_PX;
        let pure_avail = (avail - gaps).max(0.0);
        let w = (pure_avail / visible_count as f32).min(MAX_TAB_WIDTH);
        (visible_count, w, w)
    };

    let max_scroll = total_tabs.saturating_sub(visible_count);
    let mut start = scroll_offset.min(max_scroll);
    if let Some(ai) = active_index.filter(|&i| i < total_tabs) {
        if ai < start {
            start = ai;
        } else if ai >= start + visible_count {
            start = (ai + 1).saturating_sub(visible_count);
        }
    }
    start = start.min(max_scroll);
    let end = (start + visible_count).min(total_tabs);
    let actual_visible = end.saturating_sub(start);
    let gaps = (actual_visible.saturating_sub(1) as f32) * TAB_GAP_PX;
    let total_used_width = if has_active && actual_visible > 0 {
        active_tab_width + ((actual_visible - 1) as f32) * inactive_tab_width + gaps
    } else {
        (actual_visible as f32) * inactive_tab_width + gaps
    };

    let is_compact = inactive_tab_width < 84.0;
    let is_pip = inactive_tab_width <= 46.0;

    TabStripWindow {
        start,
        end,
        visible_count: actual_visible,
        active_tab_width,
        inactive_tab_width,
        total_used_width,
        is_compact,
        is_pip,
        max_scroll,
    }
}

/// On-demand SHA-256 computation state for a tab.
#[derive(Debug, Clone, Default)]
pub enum Sha256State {
    #[default]
    Idle,
    Computing(Arc<AtomicBool>),
    Done(String),
    Failed(String),
}

/// Per-tab UI + metadata entry (lightweight for 1,000+ open tabs).
#[derive(Debug, Clone)]
pub struct TabEntry {
    pub meta: TabMeta,
    pub is_new_tab: bool,
    pub loading: bool,
    pub error: Option<String>,
    pub needs_magick: bool,
    pub needs_libmpv: bool,
    pub dimensions: Option<(u32, u32)>,
    pub metadata: Option<ImageMetadata>,
    pub video_info: Option<VideoMediaInfo>,
    pub audio_metadata: Option<AudioMetadata>,
    pub audio_analysis_loading: bool,
    pub audio_waveform_unavailable: Option<String>,
    pub cover_art_handle: Option<iced::widget::image::Handle>,
    pub doc_loading: bool,
    pub doc_needs_backend: Option<String>,
    pub doc_searching: bool,
    pub doc_probed: bool,
    pub active_outline_index: Option<usize>,
    pub data_code_loading: bool,
    pub data_code_searching: bool,
    pub data_code_loaded: bool,
    pub data_code_parse_note: Option<String>,
    pub model3d_loading: bool,
    pub model3d_loaded: bool,
    pub model3d_needs_backend: Option<String>,
    /// Active lease keeping a peeked temp file alive independently of its parent archive tab.
    pub peek_lease: Option<Arc<PeekLease>>,
    pub histogram: Option<Histogram>,
    pub palette: Option<Vec<PaletteSwatch>>,
    pub sha256: Sha256State,
    pub generation: u64,
    pub auto_fit_pending: bool,
}

impl TabEntry {
    pub fn new_image(id: TabId, path: PathBuf) -> Self {
        let fmt = guess_format_from_extension(&path);
        let meta = TabMeta::new(id, path, fmt);
        Self {
            meta,
            is_new_tab: false,
            loading: true,
            error: None,
            needs_magick: false,
            needs_libmpv: false,
            dimensions: None,
            metadata: None,
            video_info: None,
            audio_metadata: None,
            audio_analysis_loading: false,
            audio_waveform_unavailable: None,
            cover_art_handle: None,
            doc_loading: false,
            doc_needs_backend: None,
            doc_searching: false,
            doc_probed: false,
            active_outline_index: None,
            data_code_loading: false,
            data_code_searching: false,
            data_code_loaded: false,
            data_code_parse_note: None,
            model3d_loading: false,
            model3d_loaded: false,
            model3d_needs_backend: None,
            peek_lease: None,
            histogram: None,
            palette: None,
            sha256: Sha256State::Idle,
            generation: 1,
            auto_fit_pending: true,
        }
    }

    pub fn new_video(id: TabId, path: PathBuf, vfmt: VideoFormat) -> Self {
        let meta = TabMeta::new_video(id, path, vfmt);
        Self {
            meta,
            is_new_tab: false,
            loading: false,
            error: None,
            needs_magick: false,
            needs_libmpv: false,
            dimensions: None,
            metadata: None,
            video_info: None,
            audio_metadata: None,
            audio_analysis_loading: false,
            audio_waveform_unavailable: None,
            cover_art_handle: None,
            doc_loading: false,
            doc_needs_backend: None,
            doc_searching: false,
            doc_probed: false,
            active_outline_index: None,
            data_code_loading: false,
            data_code_searching: false,
            data_code_loaded: false,
            data_code_parse_note: None,
            model3d_loading: false,
            model3d_loaded: false,
            model3d_needs_backend: None,
            peek_lease: None,
            histogram: None,
            palette: None,
            sha256: Sha256State::Idle,
            generation: 1,
            auto_fit_pending: false,
        }
    }

    pub fn new_audio(id: TabId, path: PathBuf, afmt: AudioFormat) -> Self {
        let meta = TabMeta::new_audio(id, path, afmt);
        Self {
            meta,
            is_new_tab: false,
            loading: false,
            error: None,
            needs_magick: false,
            needs_libmpv: false,
            dimensions: None,
            metadata: None,
            video_info: None,
            audio_metadata: None,
            audio_analysis_loading: true,
            audio_waveform_unavailable: None,
            cover_art_handle: None,
            doc_loading: false,
            doc_needs_backend: None,
            doc_searching: false,
            doc_probed: false,
            active_outline_index: None,
            data_code_loading: false,
            data_code_searching: false,
            data_code_loaded: false,
            data_code_parse_note: None,
            model3d_loading: false,
            model3d_loaded: false,
            model3d_needs_backend: None,
            peek_lease: None,
            histogram: None,
            palette: None,
            sha256: Sha256State::Idle,
            generation: 1,
            auto_fit_pending: false,
        }
    }

    pub fn new_document(id: TabId, path: PathBuf, doc_format: DocumentFormat) -> Self {
        let meta = TabMeta::new_document(id, path, doc_format);
        Self {
            meta,
            is_new_tab: false,
            loading: false,
            error: None,
            needs_magick: false,
            needs_libmpv: false,
            dimensions: None,
            metadata: None,
            video_info: None,
            audio_metadata: None,
            audio_analysis_loading: false,
            audio_waveform_unavailable: None,
            cover_art_handle: None,
            doc_loading: true,
            doc_needs_backend: None,
            doc_searching: false,
            doc_probed: false,
            active_outline_index: None,
            data_code_loading: false,
            data_code_searching: false,
            data_code_loaded: false,
            data_code_parse_note: None,
            model3d_loading: false,
            model3d_loaded: false,
            model3d_needs_backend: None,
            peek_lease: None,
            histogram: None,
            palette: None,
            sha256: Sha256State::Idle,
            generation: 1,
            auto_fit_pending: false,
        }
    }

    pub fn new_data_code(id: TabId, path: PathBuf, dc_format: DataCodeFormat) -> Self {
        let meta = TabMeta::new_data_code(id, path, dc_format);
        Self {
            meta,
            is_new_tab: false,
            loading: false,
            error: None,
            needs_magick: false,
            needs_libmpv: false,
            dimensions: None,
            metadata: None,
            video_info: None,
            audio_metadata: None,
            audio_analysis_loading: false,
            audio_waveform_unavailable: None,
            cover_art_handle: None,
            doc_loading: false,
            doc_needs_backend: None,
            doc_searching: false,
            doc_probed: false,
            active_outline_index: None,
            data_code_loading: true,
            data_code_searching: false,
            data_code_loaded: false,
            data_code_parse_note: None,
            model3d_loading: false,
            model3d_loaded: false,
            model3d_needs_backend: None,
            peek_lease: None,
            histogram: None,
            palette: None,
            sha256: Sha256State::Idle,
            generation: 1,
            auto_fit_pending: false,
        }
    }

    pub fn new_model3d(id: TabId, path: PathBuf, fmt: Model3DFormat) -> Self {
        let meta = TabMeta::new_model3d(id, path, fmt);
        Self {
            meta,
            is_new_tab: false,
            loading: false,
            error: None,
            needs_magick: false,
            needs_libmpv: false,
            dimensions: None,
            metadata: None,
            video_info: None,
            audio_metadata: None,
            audio_analysis_loading: false,
            audio_waveform_unavailable: None,
            cover_art_handle: None,
            doc_loading: false,
            doc_needs_backend: None,
            doc_searching: false,
            doc_probed: false,
            active_outline_index: None,
            data_code_loading: false,
            data_code_searching: false,
            data_code_loaded: false,
            data_code_parse_note: None,
            model3d_loading: true,
            model3d_loaded: false,
            model3d_needs_backend: None,
            peek_lease: None,
            histogram: None,
            palette: None,
            sha256: Sha256State::Idle,
            generation: 1,
            auto_fit_pending: false,
        }
    }

    pub fn new_archive(id: TabId, path: PathBuf, fmt: ArchiveFormat) -> Self {
        let meta = TabMeta::new_archive(id, path, fmt);
        Self {
            meta,
            is_new_tab: false,
            loading: false,
            error: None,
            needs_magick: false,
            needs_libmpv: false,
            dimensions: None,
            metadata: None,
            video_info: None,
            audio_metadata: None,
            audio_analysis_loading: false,
            audio_waveform_unavailable: None,
            cover_art_handle: None,
            doc_loading: false,
            doc_needs_backend: None,
            doc_searching: false,
            doc_probed: false,
            active_outline_index: None,
            data_code_loading: false,
            data_code_searching: false,
            data_code_loaded: false,
            data_code_parse_note: None,
            model3d_loading: false,
            model3d_loaded: false,
            model3d_needs_backend: None,
            peek_lease: None,
            histogram: None,
            palette: None,
            sha256: Sha256State::Idle,
            generation: 1,
            auto_fit_pending: false,
        }
    }

    pub fn new_font(id: TabId, path: PathBuf, fmt: FontFormat) -> Self {
        let meta = TabMeta::new_font(id, path, fmt);
        Self {
            meta,
            is_new_tab: false,
            loading: false,
            error: None,
            needs_magick: false,
            needs_libmpv: false,
            dimensions: None,
            metadata: None,
            video_info: None,
            audio_metadata: None,
            audio_analysis_loading: false,
            audio_waveform_unavailable: None,
            cover_art_handle: None,
            doc_loading: false,
            doc_needs_backend: None,
            doc_searching: false,
            doc_probed: false,
            active_outline_index: None,
            data_code_loading: false,
            data_code_searching: false,
            data_code_loaded: false,
            data_code_parse_note: None,
            model3d_loading: false,
            model3d_loaded: false,
            model3d_needs_backend: None,
            peek_lease: None,
            histogram: None,
            palette: None,
            sha256: Sha256State::Idle,
            generation: 1,
            auto_fit_pending: false,
        }
    }

    pub fn new_photometric(id: TabId, path: PathBuf, fmt: PhotometricFormat) -> Self {
        let meta = TabMeta::new_photometric(id, path, fmt);
        Self {
            meta,
            is_new_tab: false,
            loading: false,
            error: None,
            needs_magick: false,
            needs_libmpv: false,
            dimensions: None,
            metadata: None,
            video_info: None,
            audio_metadata: None,
            audio_analysis_loading: false,
            audio_waveform_unavailable: None,
            cover_art_handle: None,
            doc_loading: false,
            doc_needs_backend: None,
            doc_searching: false,
            doc_probed: false,
            active_outline_index: None,
            data_code_loading: false,
            data_code_searching: false,
            data_code_loaded: false,
            data_code_parse_note: None,
            model3d_loading: false,
            model3d_loaded: false,
            model3d_needs_backend: None,
            peek_lease: None,
            histogram: None,
            palette: None,
            sha256: Sha256State::Idle,
            generation: 1,
            auto_fit_pending: false,
        }
    }

    /// Create a Document, Audio, Video, DataCode, Model3D, Archive, Font, Photometric, or Image tab
    /// using magic-byte sniffing when the file exists (avoiding double-probing when `cached_sniff`
    /// is already supplied by `expand_input_paths_with_sniff`).
    #[cfg(test)]
    pub fn new_media(id: TabId, path: PathBuf) -> Self {
        Self::new_media_with_sniff(id, path, None)
    }

    pub fn new_media_with_sniff(
        id: TabId,
        path: PathBuf,
        cached_sniff: Option<SniffResult>,
    ) -> Self {
        let sniff = cached_sniff.or_else(|| {
            if path.is_file() {
                sniff_file(&path).ok()
            } else {
                None
            }
        });
        if let Some(sniff) = sniff {
            return match sniff.container_kind {
                ContainerKind::Font => {
                    let ffmt = sniff
                        .font_format
                        .or_else(|| guess_font_format_from_extension(&path))
                        .unwrap_or(FontFormat::Ttf);
                    Self::new_font(id, path, ffmt)
                }
                ContainerKind::Photometric => {
                    let pfmt = sniff
                        .photometric_format
                        .or_else(|| guess_photometric_format_from_extension(&path))
                        .unwrap_or(PhotometricFormat::Ies);
                    Self::new_photometric(id, path, pfmt)
                }
                ContainerKind::Archive => {
                    let afmt = sniff
                        .archive_format
                        .or_else(|| guess_archive_format_from_path(&path))
                        .unwrap_or(ArchiveFormat::Zip);
                    Self::new_archive(id, path, afmt)
                }
                ContainerKind::Model3D => {
                    let mfmt = sniff
                        .model3d_format
                        .or_else(|| guess_model3d_format_from_extension(&path))
                        .unwrap_or(Model3DFormat::Glb);
                    Self::new_model3d(id, path, mfmt)
                }
                ContainerKind::Document => {
                    let dfmt = sniff
                        .document_format
                        .or_else(|| guess_document_format_from_extension(&path))
                        .unwrap_or(DocumentFormat::Pdf);
                    Self::new_document(id, path, dfmt)
                }
                ContainerKind::Audio => {
                    let afmt = sniff
                        .audio_format
                        .or_else(|| guess_audio_format_from_extension(&path))
                        .unwrap_or(AudioFormat::Mp3);
                    Self::new_audio(id, path, afmt)
                }
                ContainerKind::Video => {
                    let vfmt = sniff
                        .video_format
                        .or_else(|| guess_video_format_from_extension(&path))
                        .unwrap_or(VideoFormat::Ts);
                    Self::new_video(id, path, vfmt)
                }
                ContainerKind::DataCode => {
                    let dcfmt = sniff
                        .data_code_format
                        .or_else(|| guess_data_code_format_from_extension(&path))
                        .unwrap_or(DataCodeFormat::PlainText);
                    Self::new_data_code(id, path, dcfmt)
                }
                ContainerKind::Image => {
                    let mut entry = Self::new_image(id, path);
                    if sniff.format != ImageFormat::Unknown {
                        entry.meta.format = sniff.format;
                    }
                    entry
                }
            };
        }

        if let Some(ffmt) = guess_font_format_from_extension(&path) {
            Self::new_font(id, path, ffmt)
        } else if let Some(pfmt) = guess_photometric_format_from_extension(&path) {
            Self::new_photometric(id, path, pfmt)
        } else if let Some(afmt) = guess_archive_format_from_path(&path) {
            Self::new_archive(id, path, afmt)
        } else if let Some(mfmt) = guess_model3d_format_from_extension(&path) {
            Self::new_model3d(id, path, mfmt)
        } else if let Some(dfmt) = guess_document_format_from_extension(&path) {
            Self::new_document(id, path, dfmt)
        } else if let Some(afmt) = guess_audio_format_from_extension(&path) {
            Self::new_audio(id, path, afmt)
        } else if let Some(vfmt) = guess_video_format_from_extension(&path) {
            Self::new_video(id, path, vfmt)
        } else if let Some(dcfmt) = guess_data_code_format_from_extension(&path) {
            Self::new_data_code(id, path, dcfmt)
        } else {
            Self::new_image(id, path)
        }
    }

    /// Create a tab backed by a [`PeekLease`], displaying the member's real container icon and
    /// filename while preserving archive provenance and nesting lineage.
    pub fn new_media_with_peek(
        id: TabId,
        lease: Arc<PeekLease>,
        cached_sniff: Option<SniffResult>,
    ) -> Self {
        let mut entry = Self::new_media_with_sniff(id, lease.path.clone(), cached_sniff);
        entry.meta.title = lease.display_name.clone();
        if entry.is_archive() {
            let astate = entry.meta.archive_state_mut();
            astate.nested_depth = lease.nested_depth;
            astate.lineage = lease.key.lineage.clone();
            astate.lineage.push(lease.key.member_ordinal);
        }
        entry.peek_lease = Some(lease);
        entry
    }

    pub fn is_video(&self) -> bool {
        !self.is_new_tab && self.meta.container_kind == ContainerKind::Video
    }

    pub fn is_audio(&self) -> bool {
        !self.is_new_tab && self.meta.container_kind == ContainerKind::Audio
    }

    pub fn is_document(&self) -> bool {
        !self.is_new_tab && self.meta.container_kind == ContainerKind::Document
    }

    pub fn is_data_code(&self) -> bool {
        !self.is_new_tab && self.meta.container_kind == ContainerKind::DataCode
    }

    pub fn is_model3d(&self) -> bool {
        !self.is_new_tab && self.meta.container_kind == ContainerKind::Model3D
    }

    pub fn is_archive(&self) -> bool {
        !self.is_new_tab && self.meta.container_kind == ContainerKind::Archive
    }

    pub fn is_font(&self) -> bool {
        !self.is_new_tab && self.meta.container_kind == ContainerKind::Font
    }

    pub fn is_photometric(&self) -> bool {
        !self.is_new_tab && self.meta.container_kind == ContainerKind::Photometric
    }

    pub fn is_peeked(&self) -> bool {
        self.peek_lease.is_some()
    }

    pub fn new_empty_tab(id: TabId, title: String) -> Self {
        let mut meta = TabMeta::new(id, PathBuf::new(), ImageFormat::Unknown);
        meta.title = title;
        Self {
            meta,
            is_new_tab: true,
            loading: false,
            error: None,
            needs_magick: false,
            needs_libmpv: false,
            dimensions: None,
            metadata: None,
            video_info: None,
            audio_metadata: None,
            audio_analysis_loading: false,
            audio_waveform_unavailable: None,
            cover_art_handle: None,
            doc_loading: false,
            doc_needs_backend: None,
            doc_searching: false,
            doc_probed: false,
            active_outline_index: None,
            data_code_loading: false,
            data_code_searching: false,
            data_code_loaded: false,
            data_code_parse_note: None,
            model3d_loading: false,
            model3d_loaded: false,
            model3d_needs_backend: None,
            peek_lease: None,
            histogram: None,
            palette: None,
            sha256: Sha256State::Idle,
            generation: 0,
            auto_fit_pending: false,
        }
    }

    pub fn from_restored_meta(meta: TabMeta) -> Self {
        let is_vid = meta.container_kind == ContainerKind::Video;
        let is_aud = meta.container_kind == ContainerKind::Audio;
        let is_doc = meta.container_kind == ContainerKind::Document;
        let is_dc = meta.container_kind == ContainerKind::DataCode;
        let is_m3d = meta.container_kind == ContainerKind::Model3D;
        let is_arc = meta.container_kind == ContainerKind::Archive;
        let is_font = meta.container_kind == ContainerKind::Font;
        let is_photo = meta.container_kind == ContainerKind::Photometric;
        Self {
            meta,
            is_new_tab: false,
            loading: !is_vid && !is_aud && !is_doc && !is_dc && !is_m3d && !is_arc && !is_font && !is_photo,
            error: None,
            needs_magick: false,
            needs_libmpv: false,
            dimensions: None,
            metadata: None,
            video_info: None,
            audio_metadata: None,
            audio_analysis_loading: is_aud,
            audio_waveform_unavailable: None,
            cover_art_handle: None,
            doc_loading: is_doc,
            doc_needs_backend: None,
            doc_searching: false,
            doc_probed: false,
            active_outline_index: None,
            data_code_loading: is_dc,
            data_code_searching: false,
            data_code_loaded: false,
            data_code_parse_note: None,
            model3d_loading: is_m3d,
            model3d_loaded: false,
            model3d_needs_backend: None,
            peek_lease: None,
            histogram: None,
            palette: None,
            sha256: Sha256State::Idle,
            generation: 1,
            auto_fit_pending: false,
        }
    }

    /// Tooltip string showing `filename (WxH)` when dimensions are known.
    pub fn tooltip_label(&self) -> String {
        if let Some((w, h)) = self.dimensions {
            format!("{} ({w}x{h})", self.meta.title)
        } else {
            self.meta.title.clone()
        }
    }

    /// Localized tooltip appending archive provenance (`arc_from_archive`) for peeked child tabs.
    pub fn tooltip_label_with_i18n(&self, i18n: &I18n) -> String {
        let base = self.tooltip_label();
        if let Some(lease) = self.peek_lease.as_ref() {
            let from = i18n
                .t("arc_from_archive")
                .replace("{archive}", &lease.archive_label);
            format!("{base} - {from}")
        } else {
            base
        }
    }

    /// Short uppercase extension badge for tab pip / search list.
    pub fn ext_badge(&self) -> String {
        if self.is_new_tab {
            return "+".to_string();
        }
        self.meta
            .path
            .extension()
            .and_then(|e| e.to_str())
            .map(|s| s.to_ascii_uppercase())
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| format!("{:?}", self.meta.format).to_ascii_uppercase())
    }
}

/// Compute effective image dimensions after rotation and optional crop.
pub fn effective_image_size(raw_w: u32, raw_h: u32, transform: &TransformState) -> (u32, u32) {
    let (rot_w, rot_h) = match transform.rotation {
        Rotation::Deg0 | Rotation::Deg180 => (raw_w, raw_h),
        Rotation::Deg90 | Rotation::Deg270 => (raw_h, raw_w),
    };
    if let Some(c) = transform.crop {
        let cw = c.width.min(rot_w.saturating_sub(c.x)).max(1);
        let ch = c.height.min(rot_h.saturating_sub(c.y)).max(1);
        (cw, ch)
    } else {
        (rot_w.max(1), rot_h.max(1))
    }
}

/// Compute rotated dimensions before crop.
pub fn rotated_image_size(raw_w: u32, raw_h: u32, rotation: Rotation) -> (u32, u32) {
    match rotation {
        Rotation::Deg0 | Rotation::Deg180 => (raw_w.max(1), raw_h.max(1)),
        Rotation::Deg90 | Rotation::Deg270 => (raw_h.max(1), raw_w.max(1)),
    }
}

/// Map a post-transform view pixel `(vx, vy)` back to raw source buffer `(rx, ry)`.
pub fn map_view_to_raw_pixel(
    vx: f32,
    vy: f32,
    raw_w: u32,
    raw_h: u32,
    transform: &TransformState,
) -> Option<(u32, u32)> {
    let (eff_w, eff_h) = effective_image_size(raw_w, raw_h, transform);
    if vx < 0.0 || vy < 0.0 || vx >= eff_w as f32 || vy >= eff_h as f32 {
        return None;
    }

    let (rot_w, rot_h) = rotated_image_size(raw_w, raw_h, transform.rotation);
    let mut px = vx;
    let mut py = vy;
    if let Some(crop) = transform.crop {
        px += crop.x as f32;
        py += crop.y as f32;
    }
    if transform.flip_h {
        px = rot_w as f32 - px;
    }
    if transform.flip_v {
        py = rot_h as f32 - py;
    }

    let (rx_f, ry_f) = match transform.rotation {
        Rotation::Deg0 => (px, py),
        Rotation::Deg90 => (py, raw_h as f32 - px),
        Rotation::Deg180 => (raw_w as f32 - px, raw_h as f32 - py),
        Rotation::Deg270 => (raw_w as f32 - py, px),
    };

    let rx = (rx_f.floor() as i64).clamp(0, raw_w.saturating_sub(1) as i64) as u32;
    let ry = (ry_f.floor() as i64).clamp(0, raw_h.saturating_sub(1) as i64) as u32;
    Some((rx, ry))
}

/// Sample a pixel on the currently active frame of `decoded`, respecting non-destructive transforms.
pub fn sample_transformed_pixel(
    decoded: &DecodedImage,
    frame_idx: usize,
    vx: f32,
    vy: f32,
    transform: &TransformState,
) -> Option<PixelSample> {
    let buf = active_pixel_buffer(decoded, frame_idx);
    let (rx, ry) = map_view_to_raw_pixel(vx, vy, buf.width(), buf.height(), transform)?;
    let mut sample = buf.sample_pixel(rx, ry)?;
    sample.x = vx.floor().max(0.0) as u32;
    sample.y = vy.floor().max(0.0) as u32;
    Some(sample)
}

/// Return the currently displayed `PixelBuffer` (animation frame or primary buffer).
pub fn active_pixel_buffer(decoded: &DecodedImage, frame_idx: usize) -> &PixelBuffer {
    if decoded.frames.len() > 1 {
        let idx = frame_idx % decoded.frames.len();
        &decoded.frames[idx].buffer
    } else {
        &decoded.buffer
    }
}

/// Compute fit zoom factor for displaying `(img_w, img_h)` inside `(vp_w, vp_h)` with margin.
pub fn compute_fit_zoom(img_w: u32, img_h: u32, vp_w: f32, vp_h: f32) -> f32 {
    if img_w == 0 || img_h == 0 || vp_w <= 1.0 || vp_h <= 1.0 {
        return 1.0;
    }
    let pad_w = (vp_w - 24.0).max(32.0);
    let pad_h = (vp_h - 24.0).max(32.0);
    let zx = pad_w / img_w as f32;
    let zy = pad_h / img_h as f32;
    zx.min(zy).clamp(0.02, 64.0)
}

/// Fast fuzzy match for the Tab Search & Overview popup across 1,000+ open tabs.
pub fn fuzzy_match_tab(query: &str, entry: &TabEntry) -> bool {
    let q = query.trim().to_ascii_lowercase();
    if q.is_empty() {
        return true;
    }
    let haystack = format!(
        "{} {}",
        entry.meta.title.to_ascii_lowercase(),
        entry.ext_badge().to_ascii_lowercase()
    );
    if haystack.contains(&q) {
        return true;
    }
    // Subsequence match
    let mut chars = q.chars();
    let mut current = chars.next();
    for ch in haystack.chars() {
        if Some(ch) == current {
            current = chars.next();
            if current.is_none() {
                return true;
            }
        }
    }
    false
}

/// Expand mixed file & directory inputs into a flat list of supported media/data/code files:
/// - In mixed media folders or multi-file batches that contain Image/Video/Audio files, ignore
///   sidecar/text extensions (`.lrc`, `.srt`, `.ass`, `.ssa`, `.vtt`, `.sub`, `.sup`, `.txt`,
///   `.md`, `.nfo`, `.ini`, `.db`) so media folders never spawn dozens of readme/subtitle tabs.
/// - On standalone file opens or pure code/text/data folders (no Image/Video/Audio files), open
///   all supported `DataCode` files cleanly (including dotfiles like `.env`, `.gitignore`).
/// - For `.ts` files, inspect the first 512 bytes (`WinError 32` safe): MPEG-TS routes to Video,
///   UTF-8 non-NUL source routes to `DataCode(Code(TypeScript))`.
#[cfg(test)]
pub fn expand_input_paths(inputs: &[PathBuf]) -> Vec<PathBuf> {
    expand_input_paths_with_sniff(inputs)
        .into_iter()
        .map(|(p, _)| p)
        .collect()
}

/// Expand mixed file & directory inputs preserving order and reusing any `SniffResult` produced
/// during ZIP/magic disambiguation so `.zip` archives are never probed twice.
pub fn expand_input_paths_with_sniff(inputs: &[PathBuf]) -> Vec<(PathBuf, Option<SniffResult>)> {
    let mut out = Vec::new();
    let mut seen = HashSet::new();

    let mut direct_files: Vec<(PathBuf, Option<SniffResult>)> = Vec::new();
    for path in inputs {
        if path.is_dir() {
            let mut dir_candidates = Vec::new();
            collect_dir_media(path, 0, &mut dir_candidates);
            let has_av_image = dir_candidates
                .iter()
                .any(|(p, sn)| is_av_or_image_file_cached(p, sn.as_ref()));
            for (f, sn) in dir_candidates {
                if has_av_image && is_media_sidecar_extension(&f) {
                    continue;
                }
                if seen.insert(f.clone()) {
                    out.push((f, sn));
                }
            }
        } else if path.is_file() {
            let (accepted, sn) = accept_media_file_with_sniff(path);
            if accepted {
                direct_files.push((path.clone(), sn));
            }
        }
    }

    let batch_has_av_image = direct_files.len() > 1
        && direct_files
            .iter()
            .any(|(p, sn)| is_av_or_image_file_cached(p, sn.as_ref()));
    for (f, sn) in direct_files {
        if batch_has_av_image && is_media_sidecar_extension(&f) {
            continue;
        }
        if seen.insert(f.clone()) {
            out.push((f, sn));
        }
    }
    out
}

/// True if `path` is a sidecar/text extension ignored inside mixed Image/Video/Audio folders.
pub fn is_media_sidecar_extension(path: &Path) -> bool {
    let Some(ext) = path.extension().and_then(|e| e.to_str()) else {
        return false;
    };
    matches!(
        ext.to_ascii_lowercase().as_str(),
        "lrc"
            | "srt"
            | "ass"
            | "ssa"
            | "vtt"
            | "sub"
            | "sup"
            | "txt"
            | "md"
            | "nfo"
            | "ini"
            | "db"
    )
}

fn is_av_or_image_file_cached(path: &Path, cached_sniff: Option<&SniffResult>) -> bool {
    if let Some(sn) = cached_sniff {
        return matches!(
            sn.container_kind,
            ContainerKind::Image | ContainerKind::Video | ContainerKind::Audio
        );
    }
    let is_ts = path
        .extension()
        .and_then(|e| e.to_str())
        .is_some_and(|e| e.eq_ignore_ascii_case("ts"));
    if is_ts {
        return is_mpeg_ts_on_disk(path);
    }
    let is_xml = path
        .extension()
        .and_then(|e| e.to_str())
        .is_some_and(|e| e.eq_ignore_ascii_case("xml"));
    if is_xml {
        return sniff_file(path).is_ok_and(|s| s.container_kind == ContainerKind::Image);
    }
    let is_ase = path
        .extension()
        .and_then(|e| e.to_str())
        .is_some_and(|e| e.eq_ignore_ascii_case("ase"));
    if is_ase {
        return sniff_file(path).is_ok_and(|s| s.container_kind == ContainerKind::Image);
    }
    if guess_archive_format_from_path(path).is_some() {
        return false;
    }
    guess_audio_format_from_extension(path).is_some()
        || guess_video_format_from_extension(path).is_some()
        || is_known_image_extension(path)
}

fn accept_media_file_with_sniff(path: &Path) -> (bool, Option<SniffResult>) {
    let ext = path
        .extension()
        .and_then(|e| e.to_str())
        .map(|s| s.to_ascii_lowercase());
    if ext.as_deref() == Some("zip") {
        let sn = sniff_file(path).ok();
        return (true, sn);
    }
    if ext.as_deref() == Some("ts") {
        let Ok(file) = fs::File::open(path) else {
            return (false, None);
        };
        let mut head = Vec::with_capacity(512);
        if file.take(512).read_to_end(&mut head).is_err() {
            return (false, None);
        }
        if is_mpeg_ts_bytes(&head) {
            return (true, None);
        }
        return (!head.contains(&0) && std::str::from_utf8(&head).is_ok(), None);
    }
    if ext.as_deref() == Some("amf") {
        let sn = sniff_file(path).ok();
        let ok = sn
            .as_ref()
            .is_some_and(|s| s.container_kind == ContainerKind::Model3D);
        return (ok, sn);
    }
    if ext.as_deref() == Some("ase") {
        let sn = sniff_file(path).ok();
        let ok = sn.as_ref().is_some_and(|s| {
            matches!(
                s.container_kind,
                ContainerKind::Model3D | ContainerKind::Image
            )
        });
        return (ok, sn);
    }
    if guess_archive_format_from_path(path).is_some() {
        let sn = sniff_file(path).ok();
        return (true, sn);
    }
    (is_known_media_extension(path), None)
}

fn is_mpeg_ts_on_disk(path: &Path) -> bool {
    let Ok(file) = fs::File::open(path) else {
        return false;
    };
    let mut head = Vec::with_capacity(512);
    if file.take(512).read_to_end(&mut head).is_err() {
        return false;
    }
    is_mpeg_ts_bytes(&head)
}

/// True if an on-disk file should be accepted into viewer tabs across all 7 containers.
/// Magic-gates `.ts` (MPEG-TS Video vs UTF-8 TypeScript) and `.amf` (XML/ZIP 3D vs Audio).
#[cfg(test)]
pub fn is_accepted_media_file(path: &Path) -> bool {
    accept_media_file_with_sniff(path).0
}

/// Find an already-open tab holding a [`PeekLease`] for the exact same immutable archive member.
pub fn find_existing_peek_tab(tabs: &[TabEntry], key: &viewer_core::PeekKey) -> Option<TabId> {
    tabs.iter()
        .find(|t| t.peek_lease.as_ref().is_some_and(|l| &l.key == key))
        .map(|t| t.meta.id)
}

/// True if `path` resides inside the temporary Archive Peek cache root (`ggu_viewer_archive_peek`).
/// Used as defense-in-depth to prevent temp peek paths from ever entering Recents, history, or IPC.
pub fn is_path_inside_peek_root(path: &Path) -> bool {
    let root = default_peek_root_dir();
    let root_norm = root.to_string_lossy().to_ascii_lowercase().replace('/', "\\");
    let path_norm = path.to_string_lossy().to_ascii_lowercase().replace('/', "\\");
    let prefix = if root_norm.ends_with('\\') {
        root_norm
    } else {
        format!("{root_norm}\\")
    };
    path_norm == prefix.trim_end_matches('\\') || path_norm.starts_with(&prefix)
}

/// True if `path` is a synchronized lyrics sidecar file (`.lrc`).
pub fn is_lyrics_extension(path: &Path) -> bool {
    path.extension()
        .and_then(|e| e.to_str())
        .is_some_and(|e| e.eq_ignore_ascii_case("lrc"))
}

fn collect_dir_media(dir: &Path, depth: usize, out: &mut Vec<(PathBuf, Option<SniffResult>)>) {
    if depth > 6 {
        return;
    }
    let Ok(entries) = fs::read_dir(dir) else {
        return;
    };
    let mut files = Vec::new();
    let mut subdirs = Vec::new();
    for entry in entries.flatten() {
        let p = entry.path();
        if p.is_dir() {
            subdirs.push(p);
        } else {
            let (ok, sn) = accept_media_file_with_sniff(&p);
            if ok {
                files.push((p, sn));
            }
        }
    }
    files.sort_by(|a, b| a.0.cmp(&b.0));
    subdirs.sort();
    out.extend(files);
    for sub in subdirs {
        collect_dir_media(&sub, depth + 1, out);
    }
}

/// Canonical Font extensions synced directly with `viewer_core::ALL_FONT_EXTENSIONS` (10).
pub const FONT_EXTENSIONS: &[&str] = ALL_FONT_EXTENSIONS;

/// Canonical Photometric Lighting extensions synced directly with `viewer_core::ALL_PHOTOMETRIC_EXTENSIONS` (2).
pub const PHOTOMETRIC_EXTENSIONS: &[&str] = ALL_PHOTOMETRIC_EXTENSIONS;

/// Canonical Archive & Disk Image extensions synced directly with `viewer_core::ALL_ARCHIVE_EXTENSIONS` (62).
pub const ARCHIVE_EXTENSIONS: &[&str] = ALL_ARCHIVE_EXTENSIONS;

/// Canonical 3D Model extensions synced directly with `viewer_core::ALL_MODEL3D_EXTENSIONS` (31).
#[cfg_attr(not(test), allow(dead_code))]
pub const MODEL3D_EXTENSIONS: &[&str] = ALL_MODEL3D_EXTENSIONS;

/// All 33 3D Model extensions for the Open File dialog `"3D Models"` filter (`31` unique +
/// magic-gated `"amf"` and `"ase"`).
pub fn model3d_dialog_extensions() -> Vec<&'static str> {
    let mut out = Vec::with_capacity(ALL_MODEL3D_EXTENSIONS.len() + 2);
    out.extend_from_slice(ALL_MODEL3D_EXTENSIONS);
    for extra in ["amf", "ase"] {
        if !out.contains(&extra) {
            out.push(extra);
        }
    }
    out
}

/// Canonical Data, Spreadsheet, Database & Code extensions synced with `viewer_core` (132).
pub const DATA_CODE_EXTENSIONS: &[&str] = ALL_DATA_CODE_EXTENSIONS;

/// Canonical Document extensions synced directly with `viewer_core::ALL_DOCUMENT_EXTENSIONS` (15).
pub const DOCUMENT_EXTENSIONS: &[&str] = ALL_DOCUMENT_EXTENSIONS;

/// Canonical Audio extensions synced directly with `viewer_core::ALL_AUDIO_EXTENSIONS` (125).
pub const AUDIO_EXTENSIONS: &[&str] = ALL_AUDIO_EXTENSIONS;

/// Canonical Video extensions synced directly with `viewer_core::ALL_VIDEO_EXTENSIONS` (84).
pub const VIDEO_EXTENSIONS: &[&str] = ALL_VIDEO_EXTENSIONS;

/// All recognized image extensions (native + Camera RAW + optional Layer B ImageMagick).
/// Strictly excludes all 18 `viewer_core::EXCLUDED_MEDIA_EXTENSIONS`.
pub const SUPPORTED_IMAGE_EXTENSIONS: &[&str] = &[
    // Standard, Animated & Native Aliases
    "png", "apng", "jpg", "jpeg", "jpe", "jfif", "pjpeg", "jps", "mpo", "webp", "gif", "gif87",
    "bmp", "bmp2", "bmp3", "dib", "tif", "tiff", "ptif", "tiff64", "ico", "cur", "ani", "icns",
    "qoi", "tga", "icb", "vda", "pnm", "pbm", "pgm", "ppm", "pam", "pcx",
    // VFX, HDR & Game Textures
    "exr", "hdr", "pic", "rgbe", "pfm", "dds", "ktx2", "vtf",
    // Layered & Creative
    "psd", "psb", "kra", "ora", "piskel", "ase", "aseprite", "rpgmvp", "png_",
    // Vector
    "svg", "svgz", "xml",
    // Camera RAW
    "dng", "cr2", "cr3", "nef", "arw", "raf", "orf", "rw2", "dcr", "pef", "srw", "3fr", "mrw",
    "erf", "kdc", "mos", "x3f", "iiq",
    // Modern / Layer B ImageMagick
    "avif", "avci", "heic", "heif", "hif", "jxl", "jp2", "j2k", "j2c", "jpc", "jpm", "jpt", "jpx",
    "wmf", "emf", "ras", "sun", "sgi", "bw", "wbmp", "xbm", "xpm", "xcf", "dcm", "dicom", "fits",
    "fit", "fts", "dpx", "jxr", "wdp", "hdp", "jng", "jb2", "jbig2", "cin", "iff", "ilbm", "lbm",
    "pct", "pict", "g3", "group4", "fax", "otb", "pdb", "xwd", "miff", "viff", "cut", "tim",
    "rla", "palm",
];

/// Build the deduplicated union of all 9 containers' extensions.
pub fn supported_media_extensions() -> Vec<&'static str> {
    let mut out = Vec::with_capacity(
        SUPPORTED_IMAGE_EXTENSIONS.len()
            + ALL_VIDEO_EXTENSIONS.len()
            + ALL_AUDIO_EXTENSIONS.len()
            + ALL_DOCUMENT_EXTENSIONS.len()
            + ALL_DATA_CODE_EXTENSIONS.len()
            + ALL_MODEL3D_EXTENSIONS.len()
            + ALL_ARCHIVE_EXTENSIONS.len()
            + ALL_FONT_EXTENSIONS.len()
            + ALL_PHOTOMETRIC_EXTENSIONS.len(),
    );
    let mut seen = HashSet::new();
    for &ext in SUPPORTED_IMAGE_EXTENSIONS
        .iter()
        .chain(ALL_VIDEO_EXTENSIONS.iter())
        .chain(ALL_AUDIO_EXTENSIONS.iter())
        .chain(ALL_DOCUMENT_EXTENSIONS.iter())
        .chain(ALL_DATA_CODE_EXTENSIONS.iter())
        .chain(ALL_MODEL3D_EXTENSIONS.iter())
        .chain(ALL_ARCHIVE_EXTENSIONS.iter())
        .chain(ALL_FONT_EXTENSIONS.iter())
        .chain(ALL_PHOTOMETRIC_EXTENSIONS.iter())
    {
        if seen.insert(ext) {
            out.push(ext);
        }
    }
    out
}

/// Supported image extensions matching `viewer-core`'s 125+ image formats.
pub fn is_known_image_extension(path: &Path) -> bool {
    guess_format_from_extension(path) != ImageFormat::Unknown
}

/// True if `path` has a recognized image, video, audio, document, data/code, 3D model, archive,
/// font, OR photometric lighting extension (including dotfiles and compound suffixes like `.tar.gz`).
pub fn is_known_media_extension(path: &Path) -> bool {
    guess_font_format_from_extension(path).is_some()
        || guess_photometric_format_from_extension(path).is_some()
        || guess_archive_format_from_path(path).is_some()
        || guess_model3d_format_from_extension(path).is_some()
        || guess_document_format_from_extension(path).is_some()
        || guess_audio_format_from_extension(path).is_some()
        || guess_video_format_from_extension(path).is_some()
        || guess_data_code_format_from_extension(path).is_some()
        || is_known_image_extension(path)
}

/// O(1) extension-only Font container classification delegating directly to `viewer_core`.
pub fn guess_font_format_from_extension(path: &Path) -> Option<FontFormat> {
    let ext = path.extension().and_then(|e| e.to_str())?;
    FontFormat::from_extension(ext)
}

/// O(1) extension-only Photometric container classification delegating directly to `viewer_core`.
pub fn guess_photometric_format_from_extension(path: &Path) -> Option<PhotometricFormat> {
    let ext = path.extension().and_then(|e| e.to_str())?;
    PhotometricFormat::from_extension(ext)
}

/// O(1) extension/compound-suffix Archive classification delegating directly to `viewer_core`.
pub fn guess_archive_format_from_path(path: &Path) -> Option<ArchiveFormat> {
    ArchiveFormat::from_path(path)
}

/// O(1) extension-only 3D model container classification delegating directly to `viewer_core`.
pub fn guess_model3d_format_from_extension(path: &Path) -> Option<Model3DFormat> {
    let ext = path.extension().and_then(|e| e.to_str())?;
    Model3DFormat::from_extension(ext)
}

/// O(1) extension/filename classification for Data, Spreadsheet, Database & Code files
/// (delegates to `DataCodeFormat::from_path` so dotfiles like `.env` and `.gitignore` work).
pub fn guess_data_code_format_from_extension(path: &Path) -> Option<DataCodeFormat> {
    DataCodeFormat::from_path(path)
}

/// Semantic SVG icon bytes for a `DataCodeFormat` tab or Recent File row.
pub fn data_code_icon_bytes(format: DataCodeFormat) -> &'static [u8] {
    match format {
        DataCodeFormat::Sqlite => icons::DATABASE,
        DataCodeFormat::Csv
        | DataCodeFormat::Tsv
        | DataCodeFormat::Xlsx
        | DataCodeFormat::Xlsb
        | DataCodeFormat::Xls
        | DataCodeFormat::Ods => icons::TABLE,
        DataCodeFormat::Json
        | DataCodeFormat::Jsonc
        | DataCodeFormat::Json5
        | DataCodeFormat::Jsonl
        | DataCodeFormat::Yaml
        | DataCodeFormat::Toml
        | DataCodeFormat::Xml
        | DataCodeFormat::Ini
        | DataCodeFormat::Bson => icons::TREE,
        DataCodeFormat::Markdown | DataCodeFormat::Rtf => icons::MARKDOWN,
        DataCodeFormat::PlainText
        | DataCodeFormat::RestructuredText
        | DataCodeFormat::Subtitle
        | DataCodeFormat::Code(_) => icons::CODE,
    }
}

/// Target search drawer/input resolved by global `Ctrl+F` across all 9 containers.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum GlobalFindTarget {
    ImageMetadata,
    VideoChapters,
    AudioTags,
    DocumentSearch,
    DataCodeSearch,
    Model3DScene,
    ArchiveSearch,
    FontGlyphSearch,
    PhotometricSearch,
}

/// Pure routing helper mapping every `ContainerKind` to its `Ctrl+F` search target.
pub fn resolve_global_find_target(container: ContainerKind) -> GlobalFindTarget {
    match container {
        ContainerKind::Image => GlobalFindTarget::ImageMetadata,
        ContainerKind::Video => GlobalFindTarget::VideoChapters,
        ContainerKind::Audio => GlobalFindTarget::AudioTags,
        ContainerKind::Document => GlobalFindTarget::DocumentSearch,
        ContainerKind::DataCode => GlobalFindTarget::DataCodeSearch,
        ContainerKind::Model3D => GlobalFindTarget::Model3DScene,
        ContainerKind::Archive => GlobalFindTarget::ArchiveSearch,
        ContainerKind::Font => GlobalFindTarget::FontGlyphSearch,
        ContainerKind::Photometric => GlobalFindTarget::PhotometricSearch,
    }
}

/// Fixed line height in logical pixels for virtualized Code / Text viewports.
pub fn data_code_line_height(font_scale: f32) -> f32 {
    let s = if font_scale.is_finite() {
        font_scale.clamp(0.7, 2.0)
    } else {
        1.0
    };
    20.0 * s
}

/// O(1) visible row slice `(start, end_exclusive)` for fixed-height virtualized views
/// (Code lines, Tree rows, Table rows).
pub fn visible_fixed_row_range(
    total_rows: usize,
    row_height: f32,
    scroll_y: f32,
    viewport_h: f32,
    overscan: usize,
) -> (usize, usize) {
    if total_rows == 0 {
        return (0, 0);
    }
    let rh = if row_height.is_finite() && row_height > 1.0 {
        row_height
    } else {
        20.0
    };
    let y = if scroll_y.is_finite() {
        scroll_y.max(0.0)
    } else {
        0.0
    };
    let vh = if viewport_h.is_finite() && viewport_h > 1.0 {
        viewport_h
    } else {
        640.0
    };
    let first = (y / rh).floor().max(0.0) as usize;
    let visible = (vh / rh).ceil().max(1.0) as usize + 1;
    let start = first.saturating_sub(overscan).min(total_rows);
    let end = first
        .saturating_add(visible)
        .saturating_add(overscan)
        .min(total_rows);
    (start, end.max(start))
}

/// Map a semantic `SyntaxTokenKind` to an accessible color derived dynamically from `ViewerTheme`
/// surface luminance (dark vs. light themes, zero hardcoded hex strings).
pub fn syntax_token_color(kind: SyntaxTokenKind, theme: ViewerTheme) -> iced::Color {
    let lum =
        0.2126 * theme.surface_bg.r + 0.7152 * theme.surface_bg.g + 0.0722 * theme.surface_bg.b;
    let is_dark = lum < 0.5;
    if is_dark {
        match kind {
            SyntaxTokenKind::Plain => theme.text_primary,
            SyntaxTokenKind::Keyword => rgb8(244, 114, 182),
            SyntaxTokenKind::Type => rgb8(103, 232, 249),
            SyntaxTokenKind::StringLit => rgb8(134, 239, 172),
            SyntaxTokenKind::NumberLit => rgb8(253, 186, 116),
            SyntaxTokenKind::Comment => theme.text_muted,
            SyntaxTokenKind::Function => rgb8(147, 197, 253),
            SyntaxTokenKind::Operator => theme.accent,
            SyntaxTokenKind::Punctuation => rgb8(196, 181, 200),
            SyntaxTokenKind::Tag => rgb8(251, 146, 60),
            SyntaxTokenKind::Attribute => rgb8(196, 181, 253),
        }
    } else {
        match kind {
            SyntaxTokenKind::Plain => theme.text_primary,
            SyntaxTokenKind::Keyword => rgb8(157, 23, 77),
            SyntaxTokenKind::Type => rgb8(14, 116, 144),
            SyntaxTokenKind::StringLit => rgb8(21, 128, 61),
            SyntaxTokenKind::NumberLit => rgb8(180, 83, 9),
            SyntaxTokenKind::Comment => theme.text_muted,
            SyntaxTokenKind::Function => rgb8(29, 78, 216),
            SyntaxTokenKind::Operator => theme.accent,
            SyntaxTokenKind::Punctuation => rgb8(82, 82, 91),
            SyntaxTokenKind::Tag => rgb8(194, 65, 12),
            SyntaxTokenKind::Attribute => rgb8(109, 40, 217),
        }
    }
}

/// O(1) extension-only document container classification delegating directly to `viewer_core`.
pub fn guess_document_format_from_extension(path: &Path) -> Option<DocumentFormat> {
    let ext = path.extension().and_then(|e| e.to_str())?;
    DocumentFormat::from_extension(ext)
}

/// Quantize target document render DPI (`(72.0 * zoom * scale_factor).clamp(36.0, 300.0)`)
/// to clean multiples of `12` DPI (`36..=300`) to maximize `DocumentPageCache` hit rates.
pub fn quantize_doc_dpi(zoom: f32, scale_factor: f32) -> u16 {
    let z = if zoom.is_finite() {
        zoom.clamp(0.25, 4.0)
    } else {
        1.0
    };
    let sf = if scale_factor.is_finite() && scale_factor > 0.25 {
        scale_factor.clamp(0.5, 4.0)
    } else {
        1.0
    };
    let raw = (72.0 * z * sf).clamp(36.0, 300.0);
    let bucket = ((raw / 12.0).round() as u16) * 12;
    bucket.clamp(36, 300)
}

/// Compute effective display zoom (`0.25..=4.0`) for a document page given the zoom mode,
/// page size in points, viewport logical size, layout mode, and rotation.
#[allow(clippy::too_many_arguments)]
pub fn compute_doc_effective_zoom(
    zoom_mode: DocumentZoomMode,
    custom_zoom: f32,
    page_w_pt: f32,
    page_h_pt: f32,
    viewport_w: f32,
    viewport_h: f32,
    layout: DocumentLayoutMode,
    rotation_deg: u16,
) -> f32 {
    let (rw, rh) = match (rotation_deg / 90) % 4 {
        1 | 3 => (page_h_pt.max(1.0), page_w_pt.max(1.0)),
        _ => (page_w_pt.max(1.0), page_h_pt.max(1.0)),
    };
    // 1 CSS logical pixel at 100% = 96/72 pt -> 1.0 zoom renders 72pt as 72px (classic PDF 1:1 pt)
    let avail_w = (viewport_w - 48.0).max(120.0);
    let avail_h = (viewport_h - 48.0).max(120.0);
    let spread_w = if layout == DocumentLayoutMode::Spread {
        rw * 2.0 + 16.0
    } else {
        rw
    };

    let z = match zoom_mode {
        DocumentZoomMode::FitWidth => avail_w / spread_w,
        DocumentZoomMode::FitPage => (avail_w / spread_w).min(avail_h / rh),
        DocumentZoomMode::Actual => 1.0,
        DocumentZoomMode::Custom => custom_zoom,
    };
    if z.is_finite() {
        z.clamp(0.25, 4.0)
    } else {
        1.0
    }
}

/// Compute visual `(left_page, right_page)` spread pairs for a document of `page_count` pages,
/// honoring `cover_page_offset` (page 0 solo) and `rtl_reading` (manga right-to-left page order).
pub fn compute_spread_pairs(
    page_count: usize,
    cover_page_offset: bool,
    rtl_reading: bool,
) -> Vec<(Option<usize>, Option<usize>)> {
    if page_count == 0 {
        return Vec::new();
    }
    let mut pairs = Vec::new();
    let mut idx = 0usize;
    if cover_page_offset {
        if rtl_reading {
            pairs.push((Some(0), None));
        } else {
            pairs.push((None, Some(0)));
        }
        idx = 1;
    }
    while idx < page_count {
        let p0 = idx;
        let p1 = (idx + 1 < page_count).then_some(idx + 1);
        if rtl_reading {
            pairs.push((p1, Some(p0)));
        } else {
            pairs.push((Some(p0), p1));
        }
        idx += 2;
    }
    pairs
}

/// Vertical caption + gap height allocated per page slot in Continuous virtualized scroll.
pub const DOC_PAGE_CAPTION_H: f32 = 18.0;
pub const DOC_PAGE_GAP_PX: f32 = 14.0;
pub const DOC_CONTINUOUS_PAD_TOP: f32 = 16.0;
pub const DOC_PAGE_SLOT_EXTRA_H: f32 = DOC_PAGE_CAPTION_H + DOC_PAGE_GAP_PX;

/// Compute rendered display dimensions `(width, height)` in logical pixels for a single page.
pub fn doc_page_display_size(
    page_sizes_pt: &[(f32, f32)],
    page_index: usize,
    effective_zoom: f32,
    rotation_deg: u16,
) -> (f32, f32) {
    let (pw_pt, ph_pt) = page_sizes_pt
        .get(page_index)
        .copied()
        .unwrap_or((612.0, 792.0));
    let (rw_pt, rh_pt) = match (rotation_deg / 90) % 4 {
        1 | 3 => (ph_pt.max(1.0), pw_pt.max(1.0)),
        _ => (pw_pt.max(1.0), ph_pt.max(1.0)),
    };
    let z = if effective_zoom.is_finite() {
        effective_zoom.clamp(0.25, 4.0)
    } else {
        1.0
    };
    let disp_w = (rw_pt * z).clamp(64.0, 3200.0);
    let disp_h = (rh_pt * z).clamp(64.0, 4200.0);
    (disp_w, disp_h)
}

/// Build an O(N) prefix-sum Y-offset table (`len = page_count + 1`) for virtualized Continuous
/// scrolling (~400 KB for 100,000 pages). `offsets[i]` is the top Y of page `i`;
/// `offsets[page_count]` is the total scrollable content height.
pub fn build_doc_page_offsets(
    page_sizes_pt: &[(f32, f32)],
    page_count: usize,
    effective_zoom: f32,
    rotation_deg: u16,
    page_gap: f32,
    pad_top: f32,
) -> Vec<f32> {
    let mut offsets = Vec::with_capacity(page_count.saturating_add(1));
    let mut y = pad_top.max(0.0);
    let gap = page_gap.max(0.0);
    offsets.push(y);
    for i in 0..page_count {
        let (_, disp_h) = doc_page_display_size(page_sizes_pt, i, effective_zoom, rotation_deg);
        y += disp_h + gap;
        offsets.push(y);
    }
    offsets
}

/// O(log N) binary-search over `offsets` returning `(first_visible, last_visible, centered_primary_page)`
/// for a Continuous viewport at `(scroll_y, viewport_h)`.
pub fn visible_page_range_from_scroll(
    offsets: &[f32],
    scroll_y: f32,
    viewport_h: f32,
) -> (usize, usize, usize) {
    if offsets.len() < 2 {
        return (0, 0, 0);
    }
    let page_count = offsets.len() - 1;
    let top = if scroll_y.is_finite() {
        scroll_y.max(0.0)
    } else {
        0.0
    };
    let vp_h = if viewport_h.is_finite() && viewport_h > 1.0 {
        viewport_h
    } else {
        600.0
    };
    let bottom = top + vp_h;
    let mid = top + vp_h * 0.5;

    let ends = &offsets[1..];
    let starts = &offsets[..page_count];

    let first_visible = ends
        .partition_point(|&end_y| end_y <= top)
        .min(page_count - 1);
    let last_visible = starts
        .partition_point(|&start_y| start_y < bottom)
        .saturating_sub(1)
        .min(page_count - 1)
        .max(first_visible);
    let centered = ends
        .partition_point(|&end_y| end_y <= mid)
        .min(page_count - 1);

    (first_visible, last_visible, centered)
}

/// Pre-order traversal flattening an `OutlineItem` tree into its list of target `page_index`es,
/// matching the exact flat row index order rendered in `inspector.rs`.
pub fn flatten_outline_pages(items: &[OutlineItem]) -> Vec<usize> {
    fn walk(items: &[OutlineItem], out: &mut Vec<usize>) {
        for item in items {
            out.push(item.page_index);
            walk(&item.children, out);
        }
    }
    let mut out = Vec::new();
    walk(items, &mut out);
    out
}

/// Resolve the SINGLE highlighted outline row index for `current_page`:
/// - If the user explicitly clicked `Some(idx)` and that outline entry targets `current_page`,
///   keep `Some(idx)` highlighted.
/// - Otherwise highlight ONLY the FIRST outline entry matching `current_page` (never multiple!).
pub fn resolve_active_outline_index(
    flat_pages: &[usize],
    current_page: usize,
    clicked: Option<usize>,
) -> Option<usize> {
    if let Some(idx) = clicked {
        if flat_pages.get(idx) == Some(&current_page) {
            return Some(idx);
        }
    }
    flat_pages.iter().position(|&p| p == current_page)
}

/// Apply a warm sepia parchment tint to an unpremultiplied RGBA8 page buffer while keeping
/// dark ink crisp and preserving the alpha channel verbatim.
pub fn apply_sepia_tint_rgba(rgba: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(rgba.len());
    for px in rgba.as_chunks::<4>().0 {
        let r = px[0] as f32;
        let g = px[1] as f32;
        let b = px[2] as f32;
        let sr = (24.0 + r * 0.87).round().clamp(0.0, 255.0) as u8;
        let sg = (18.0 + g * 0.84).round().clamp(0.0, 255.0) as u8;
        let sb = (12.0 + b * 0.75).round().clamp(0.0, 255.0) as u8;
        out.push(sr);
        out.push(sg);
        out.push(sb);
        out.push(px[3]);
    }
    out
}

/// O(1) extension-only audio container classification for all 25+ supported audio extensions.
pub fn guess_audio_format_from_extension(path: &Path) -> Option<AudioFormat> {
    let ext = path.extension().and_then(|e| e.to_str())?;
    AudioFormat::from_extension(ext)
}

/// Format seconds into `MM:SS.ms` (centiseconds), or `HH:MM:SS.ms` when `>= 1 hour`.
pub fn format_audio_timecode(secs: f64) -> String {
    let clamped = if secs.is_finite() {
        secs.max(0.0)
    } else {
        0.0
    };
    let total_cs = (clamped * 100.0).floor() as u64;
    let cs = total_cs % 100;
    let total_s = total_cs / 100;
    let ss = total_s % 60;
    let mm = (total_s / 60) % 60;
    let hh = total_s / 3600;
    if hh > 0 {
        format!("{hh:02}:{mm:02}:{ss:02}.{cs:02}")
    } else {
        format!("{mm:02}:{ss:02}.{cs:02}")
    }
}

/// Return the index of the active synchronized `.lrc` line for `position_sec`.
pub fn active_lrc_line_index(lines: &[LrcLine], position_sec: f64) -> Option<usize> {
    if lines.is_empty() || !position_sec.is_finite() {
        return None;
    }
    let pos = position_sec.max(0.0) + 0.05;
    lines.iter().rposition(|line| line.time_sec <= pos)
}

/// Compute the normalized visible time range `(start, end)` in `[0.0, 1.0]` for an audio
/// waveform/spectrogram viewport given `zoom` (`1.0..=64.0`) and `scroll_offset` (`0.0..=1.0`).
pub fn audio_view_window(zoom: f32, scroll_offset: f32) -> (f32, f32) {
    let z = if zoom.is_finite() {
        zoom.clamp(1.0, 64.0)
    } else {
        1.0
    };
    let span = 1.0 / z;
    let max_start = (1.0 - span).max(0.0);
    let raw_off = if scroll_offset.is_finite() {
        scroll_offset.clamp(0.0, 1.0)
    } else {
        0.0
    };
    let start = raw_off.min(max_start);
    (start, (start + span).min(1.0))
}

/// Zoom an audio waveform/spectrogram around normalized viewport cursor position `cursor_norm`.
pub fn zoom_audio_at(
    current_zoom: f32,
    current_scroll: f32,
    cursor_norm: f32,
    factor: f32,
) -> (f32, f32) {
    let (old_start, old_end) = audio_view_window(current_zoom, current_scroll);
    let old_span = old_end - old_start;
    let c = if cursor_norm.is_finite() {
        cursor_norm.clamp(0.0, 1.0)
    } else {
        0.5
    };
    let anchor = old_start + c * old_span;
    let f = if factor.is_finite() && factor > 0.0 {
        factor
    } else {
        1.0
    };
    let new_zoom = (current_zoom * f).clamp(1.0, 64.0);
    let new_span = 1.0 / new_zoom;
    let max_start = (1.0 - new_span).max(0.0);
    let new_scroll = (anchor - c * new_span).clamp(0.0, max_start);
    (new_zoom, new_scroll)
}

/// Pan an audio viewport by a delta fraction of the total track duration.
pub fn pan_audio(zoom: f32, current_scroll: f32, delta_track_norm: f32) -> f32 {
    let z = if zoom.is_finite() {
        zoom.clamp(1.0, 64.0)
    } else {
        1.0
    };
    let max_start = (1.0 - 1.0 / z).max(0.0);
    let base = if current_scroll.is_finite() {
        current_scroll
    } else {
        0.0
    };
    let delta = if delta_track_norm.is_finite() {
        delta_track_norm
    } else {
        0.0
    };
    (base + delta).clamp(0.0, max_start)
}

/// Map normalized `0.0..=1.0` vertical spectrogram coordinate (0 = top 20 kHz, 1 = bottom 20 Hz)
/// to frequency in Hz on the log scale matching `viewer-core::audio::analyze`.
pub fn spectrogram_y_to_hz(y_norm: f32, sample_rate: u32) -> f32 {
    let nyquist = (sample_rate.max(40) as f32 * 0.5).max(20.0);
    let max_freq = 20_000.0_f32.min(nyquist);
    let min_freq = 20.0_f32.min(max_freq * 0.5).max(1.0);
    let inv = 1.0 - y_norm.clamp(0.0, 1.0);
    (min_freq.ln() + (max_freq.ln() - min_freq.ln()) * inv).exp()
}

/// Strict non-overlapping gutter widths & heights for Waveform / Spectrogram / Split panes.
pub const AUDIO_GUTTER_LEFT_W: f32 = 44.0;
pub const AUDIO_GUTTER_RIGHT_W: f32 = 48.0;
pub const AUDIO_GUTTER_TOP_H: f32 = 12.0;
pub const AUDIO_GUTTER_BOTTOM_H: f32 = 24.0;

/// Non-overlapping layout rectangles inside an Audio visualization canvas pane.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct AudioPlotLayout {
    pub left_gutter: iced::Rectangle,
    pub plot_rect: iced::Rectangle,
    pub right_gutter: iced::Rectangle,
    pub bottom_gutter: iced::Rectangle,
}

/// Compute strictly non-overlapping left Y-axis, center plot, right colorbar, and bottom
/// time-axis rectangles so Waveform, Spectrogram, and Split panes share identical X-axes.
pub fn compute_audio_plot_layout(bounds_size: iced::Size) -> AudioPlotLayout {
    let w = bounds_size.width.max(AUDIO_GUTTER_LEFT_W + AUDIO_GUTTER_RIGHT_W + 16.0);
    let h = bounds_size.height.max(AUDIO_GUTTER_TOP_H + AUDIO_GUTTER_BOTTOM_H + 16.0);
    let plot_w = (w - AUDIO_GUTTER_LEFT_W - AUDIO_GUTTER_RIGHT_W).max(16.0);
    let plot_h = (h - AUDIO_GUTTER_TOP_H - AUDIO_GUTTER_BOTTOM_H).max(16.0);

    let plot_rect = iced::Rectangle {
        x: AUDIO_GUTTER_LEFT_W,
        y: AUDIO_GUTTER_TOP_H,
        width: plot_w,
        height: plot_h,
    };
    let left_gutter = iced::Rectangle {
        x: 0.0,
        y: plot_rect.y,
        width: AUDIO_GUTTER_LEFT_W,
        height: plot_rect.height,
    };
    let right_gutter = iced::Rectangle {
        x: plot_rect.x + plot_rect.width,
        y: plot_rect.y,
        width: AUDIO_GUTTER_RIGHT_W,
        height: plot_rect.height,
    };
    let bottom_gutter = iced::Rectangle {
        x: plot_rect.x,
        y: plot_rect.y + plot_rect.height,
        width: plot_rect.width,
        height: AUDIO_GUTTER_BOTTOM_H,
    };

    AudioPlotLayout {
        left_gutter,
        plot_rect,
        right_gutter,
        bottom_gutter,
    }
}

/// Slice a row-major pre-baked spectrogram RGBA buffer (`full_w x full_h`) to the visible
/// horizontal column range `[start_col..end_col]` for zoomed/panned rendering.
/// Returns `(start_col, end_col, slice_w, slice_h, rgba_bytes)`.
pub fn slice_spectrogram_rgba(
    full_rgba: &[u8],
    full_w: u32,
    full_h: u32,
    zoom: f32,
    scroll_offset: f32,
) -> (u32, u32, u32, u32, Vec<u8>) {
    if full_w == 0 || full_h == 0 || full_rgba.len() < (full_w as usize) * (full_h as usize) * 4 {
        return (0, 0, 0, 0, Vec::new());
    }
    let (ws, we) = audio_view_window(zoom, scroll_offset);
    let start_col = ((ws * full_w as f32).floor() as u32).min(full_w.saturating_sub(1));
    let end_col = ((we * full_w as f32).ceil() as u32).clamp(start_col + 1, full_w);
    let slice_w = end_col - start_col;

    if start_col == 0 && end_col == full_w {
        return (0, full_w, full_w, full_h, full_rgba.to_vec());
    }

    let mut out = vec![0u8; (slice_w as usize) * (full_h as usize) * 4];
    let src_row_bytes = (full_w as usize) * 4;
    let dst_row_bytes = (slice_w as usize) * 4;
    let col_byte_off = (start_col as usize) * 4;

    for y in 0..(full_h as usize) {
        let src_start = y * src_row_bytes + col_byte_off;
        let dst_start = y * dst_row_bytes;
        out[dst_start..dst_start + dst_row_bytes]
            .copy_from_slice(&full_rgba[src_start..src_start + dst_row_bytes]);
    }

    (start_col, end_col, slice_w, full_h, out)
}

/// Format an audio sample rate in kHz (`44100` -> `"44.1 kHz"`, `96000` -> `"96 kHz"`).
pub fn format_audio_sample_rate(hz: u32) -> String {
    if hz == 0 {
        return String::new();
    }
    if hz.is_multiple_of(1000) {
        format!("{} kHz", hz / 1000)
    } else {
        let khz = hz as f64 / 1000.0;
        let s = format!("{khz:.1}");
        format!("{} kHz", s.trim_end_matches('0').trim_end_matches('.'))
    }
}

/// Format an audio bitrate in kbps with thousands separator (`1411` -> `"1,411 kbps"`).
pub fn format_audio_kbps(kbps: u32) -> String {
    if kbps == 0 {
        return String::new();
    }
    if kbps >= 1000 {
        format!("{},{:03} kbps", kbps / 1000, kbps % 1000)
    } else {
        format!("{kbps} kbps")
    }
}

/// Build the compact technical specification pill for an audio header
/// (e.g. `FLAC • 24-bit / 96 kHz • Stereo • 1,411 kbps`), omitting unknown fields cleanly.
pub fn format_audio_tech_pill(entry: &TabEntry, meta: Option<&AudioMetadata>) -> String {
    let mut parts: Vec<String> = Vec::new();
    let container = meta
        .map(|m| m.container.as_str())
        .filter(|s| !s.is_empty())
        .map(str::to_string)
        .unwrap_or_else(|| entry.ext_badge());
    if !container.is_empty() {
        parts.push(container.to_ascii_uppercase());
    }
    if let Some(m) = meta {
        let sr = format_audio_sample_rate(m.sample_rate);
        if m.bit_depth > 0 && !sr.is_empty() {
            parts.push(format!("{}-bit / {sr}", m.bit_depth));
        } else if !sr.is_empty() {
            parts.push(sr);
        } else if m.bit_depth > 0 {
            parts.push(format!("{}-bit", m.bit_depth));
        }
        match m.channels {
            0 => {}
            1 => parts.push("Mono".to_string()),
            2 => parts.push("Stereo".to_string()),
            n => parts.push(format!("{n} ch")),
        }
        let br = format_audio_kbps(m.bitrate_kbps);
        if !br.is_empty() {
            parts.push(br);
        }
    }
    parts.join(" \u{2022} ")
}

/// O(1) extension-only video container classification delegating directly to `viewer_core`.
/// Note: returns `None` for `.ts` because `.ts` requires MPEG-TS sync byte sniffing.
pub fn guess_video_format_from_extension(path: &Path) -> Option<VideoFormat> {
    let ext = path.extension().and_then(|e| e.to_str())?;
    VideoFormat::from_extension(ext)
}

/// Format seconds into `HH:MM:SS` (handles negative remaining time cleanly if `show_minus` is true).
pub fn format_timecode(secs: f64) -> String {
    let clamped = if secs.is_finite() {
        secs.max(0.0)
    } else {
        0.0
    };
    let total = clamped.floor() as u64;
    let hh = total / 3600;
    let mm = (total % 3600) / 60;
    let ss = total % 60;
    format!("{hh:02}:{mm:02}:{ss:02}")
}

/// Parse a user-entered timecode (`HH:MM:SS`, `MM:SS`, or `SS`, with optional `.ms`) into seconds.
pub fn parse_timecode(raw: &str) -> Option<f64> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return None;
    }
    let parts: Vec<&str> = trimmed.split(':').collect();
    match parts.len() {
        1 => {
            let s: f64 = parts[0].trim().parse().ok()?;
            (s.is_finite() && s >= 0.0).then_some(s)
        }
        2 => {
            let m: u64 = parts[0].trim().parse().ok()?;
            let s: f64 = parts[1].trim().parse().ok()?;
            (s.is_finite() && (0.0..60.0).contains(&s)).then_some(m as f64 * 60.0 + s)
        }
        3 => {
            let h: u64 = parts[0].trim().parse().ok()?;
            let m: u64 = parts[1].trim().parse().ok()?;
            let s: f64 = parts[2].trim().parse().ok()?;
            (m < 60 && s.is_finite() && (0.0..60.0).contains(&s))
                .then_some(h as f64 * 3600.0 + m as f64 * 60.0 + s)
        }
        _ => None,
    }
}

/// Format video bitrate in human-readable Kbps / Mbps.
pub fn format_bitrate(bps: i64) -> String {
    if bps <= 0 {
        return "N/A".to_string();
    }
    let kbps = bps as f64 / 1000.0;
    if kbps >= 1000.0 {
        format!("{:.2} Mbps", kbps / 1000.0)
    } else {
        format!("{:.0} kbps", kbps)
    }
}

/// O(1) extension-only format guess used when creating lightweight `TabMeta` entries for 1,000+ tabs.
pub fn guess_format_from_extension(path: &Path) -> ImageFormat {
    let Some(ext) = path.extension().and_then(|e| e.to_str()) else {
        return ImageFormat::Unknown;
    };
    match ext.to_ascii_lowercase().as_str() {
        "png" => ImageFormat::Png,
        "apng" => ImageFormat::Apng,
        "jpg" | "jpeg" | "jpe" | "jfif" | "pjpeg" | "jps" | "mpo" => ImageFormat::Jpeg,
        "webp" => ImageFormat::WebP,
        "gif" | "gif87" => ImageFormat::Gif,
        "bmp" | "bmp2" | "bmp3" => ImageFormat::Bmp,
        "dib" => ImageFormat::Dib,
        "tif" | "tiff" | "ptif" | "tiff64" => ImageFormat::Tiff,
        "ico" => ImageFormat::Ico,
        "cur" => ImageFormat::Cur,
        "ani" => ImageFormat::Ani,
        "icns" => ImageFormat::Icns,
        "qoi" => ImageFormat::Qoi,
        "tga" | "icb" | "vda" => ImageFormat::Tga,
        "pnm" | "pbm" | "pgm" | "ppm" | "pam" => ImageFormat::Pnm,
        "pcx" => ImageFormat::Pcx,
        "exr" => ImageFormat::Exr,
        "hdr" | "pic" | "rgbe" => ImageFormat::Hdr,
        "pfm" => ImageFormat::Pfm,
        "dds" => ImageFormat::Dds,
        "ktx2" => ImageFormat::Ktx2,
        "vtf" => ImageFormat::Vtf,
        "psd" => ImageFormat::Psd,
        "kra" => ImageFormat::Kra,
        "ora" => ImageFormat::Ora,
        "piskel" => ImageFormat::Piskel,
        "ase" | "aseprite" => ImageFormat::Aseprite,
        "rpgmvp" | "png_" => ImageFormat::Rpgmvp,
        "svg" => ImageFormat::Svg,
        "svgz" => ImageFormat::Svgz,
        "xml" => ImageFormat::VectorDrawable,
        "dng" => ImageFormat::Dng,
        "cr2" => ImageFormat::Cr2,
        "cr3" => ImageFormat::Cr3,
        "nef" => ImageFormat::Nef,
        "arw" => ImageFormat::Arw,
        "raf" => ImageFormat::Raf,
        "orf" => ImageFormat::Orf,
        "rw2" => ImageFormat::Rw2,
        "dcr" | "pef" | "srw" | "3fr" | "mrw" | "erf" | "kdc" | "mos" | "x3f" | "iiq" => {
            ImageFormat::Raw
        }
        "avif" | "avci" => ImageFormat::Avif,
        "heic" | "heif" | "hif" => ImageFormat::Heic,
        "jxl" => ImageFormat::Jxl,
        "jp2" | "j2k" | "j2c" | "jpc" | "jpm" | "jpt" | "jpx" => ImageFormat::Jp2,
        "wmf" => ImageFormat::Wmf,
        "emf" => ImageFormat::Emf,
        "ras" | "sun" => ImageFormat::Ras,
        "sgi" | "bw" => ImageFormat::Sgi,
        "wbmp" => ImageFormat::Wbmp,
        "xbm" => ImageFormat::Xbm,
        "xpm" => ImageFormat::Xpm,
        "xcf" => ImageFormat::Xcf,
        "dcm" | "dicom" => ImageFormat::Dcm,
        "fits" | "fit" | "fts" => ImageFormat::Fits,
        "dpx" => ImageFormat::Dpx,
        "jxr" | "wdp" | "hdp" => ImageFormat::Jxr,
        "psb" => ImageFormat::Psb,
        "jng" => ImageFormat::Jng,
        "jb2" | "jbig2" => ImageFormat::Jbig2,
        "cin" => ImageFormat::Cin,
        "iff" | "ilbm" | "lbm" => ImageFormat::Ilbm,
        "pct" | "pict" => ImageFormat::Pict,
        "g3" | "group4" | "fax" => ImageFormat::Fax,
        "otb" => ImageFormat::Otb,
        "pdb" => ImageFormat::Pdb,
        "xwd" => ImageFormat::Xwd,
        "miff" => ImageFormat::Miff,
        "viff" => ImageFormat::Viff,
        "cut" => ImageFormat::Cut,
        "tim" => ImageFormat::Tim,
        "rla" => ImageFormat::Rla,
        "palm" => ImageFormat::Palm,
        _ => ImageFormat::Unknown,
    }
}

/// Format byte size in human-readable units.
pub fn format_file_size(bytes: u64) -> String {
    const KIB: f64 = 1024.0;
    const MIB: f64 = 1024.0 * 1024.0;
    const GIB: f64 = 1024.0 * 1024.0 * 1024.0;
    let b = bytes as f64;
    if b >= GIB {
        format!("{:.2} GiB", b / GIB)
    } else if b >= MIB {
        format!("{:.2} MiB", b / MIB)
    } else if b >= KIB {
        format!("{:.1} KiB", b / KIB)
    } else {
        format!("{bytes} B")
    }
}

/// Format a Unix timestamp in UTC `YYYY-MM-DD HH:MM:SS` without external date crate dependencies.
pub fn format_unix_timestamp(secs: u64) -> String {
    let days = (secs / 86_400) as i64;
    let rem = secs % 86_400;
    let hh = rem / 3_600;
    let mm = (rem % 3_600) / 60;
    let ss = rem % 60;

    // Civil-from-days algorithm (Howard Hinnant)
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1_460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe as i64 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = if m <= 2 { y + 1 } else { y };
    format!("{year:04}-{m:02}-{d:02} {hh:02}:{mm:02}:{ss:02}")
}

/// Clamp and normalize two drag points into a valid `CropRect` within `(max_w, max_h)`.
pub fn make_crop_rect(p0: [f32; 2], p1: [f32; 2], max_w: u32, max_h: u32) -> Option<CropRect> {
    if max_w == 0 || max_h == 0 {
        return None;
    }
    let x0 = p0[0].min(p1[0]).clamp(0.0, max_w as f32).floor() as u32;
    let y0 = p0[1].min(p1[1]).clamp(0.0, max_h as f32).floor() as u32;
    let x1 = p0[0].max(p1[0]).clamp(0.0, max_w as f32).ceil() as u32;
    let y1 = p0[1].max(p1[1]).clamp(0.0, max_h as f32).ceil() as u32;
    let w = x1.saturating_sub(x0);
    let h = y1.saturating_sub(y0);
    if w >= 2 && h >= 2 {
        Some(CropRect {
            x: x0,
            y: y0,
            width: w,
            height: h,
        })
    } else {
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn virtualized_tab_windowing_never_overflows_across_widths_and_counts() {
        let counts = [1usize, 10, 50, 181, 1000];
        let widths = [640.0f32, 1024.0, 1280.0, 1920.0];

        for &win_w in &widths {
            for &count in &counts {
                let avail = compute_tab_strip_available_width(win_w, count);
                for active_idx in [0usize, count / 2, count - 1] {
                    let win = compute_visible_tab_window(count, avail, 0, Some(active_idx));
                    assert!(
                        win.total_used_width <= avail + 0.05,
                        "overflow for count={count} win_w={win_w}: used={} > avail={avail}",
                        win.total_used_width
                    );
                    assert!(
                        active_idx >= win.start && active_idx < win.end,
                        "active tab {active_idx} missing from visible window {}..{}",
                        win.start,
                        win.end
                    );
                    assert!(
                        win.active_tab_width >= ACTIVE_MIN_TAB_WIDTH.min(avail) - 0.1,
                        "active tab width {} < min for count={count} win_w={win_w}",
                        win.active_tab_width
                    );
                    if count >= 50 {
                        assert!(win.is_compact);
                        assert!(win.inactive_tab_width >= MIN_INACTIVE_TAB_WIDTH - 0.01);
                    }
                }
            }
        }

        // Few tabs (3 tabs in 1,000px) expand smoothly up to MAX_TAB_WIDTH
        let few = compute_visible_tab_window(3, 1000.0, 0, Some(1));
        assert_eq!(few.start, 0);
        assert_eq!(few.end, 3);
        assert_eq!(few.active_tab_width, MAX_TAB_WIDTH);
        assert_eq!(few.inactive_tab_width, MAX_TAB_WIDTH);
        assert!(!few.is_compact);
        assert!(!few.is_pip);
    }

    #[test]
    fn fuzzy_matches_tabs_by_filename_and_extension() {
        let entry = TabEntry::new_image(TabId(1), PathBuf::from("hero_diffuse_4k.exr"));
        assert!(fuzzy_match_tab("exr", &entry));
        assert!(fuzzy_match_tab("hero", &entry));
        assert!(fuzzy_match_tab("hd4k", &entry));
        assert!(!fuzzy_match_tab("zzzyyy", &entry));
    }

    #[test]
    fn maps_rotated_view_coords_back_to_raw_pixels() {
        let mut tf = TransformState::default();
        tf.rotate_cw();
        let (eff_w, eff_h) = effective_image_size(4, 2, &tf);
        assert_eq!((eff_w, eff_h), (2, 4));
        // Top-left of 90deg CW rotated image comes from bottom-left of raw (0, 1)
        let raw = map_view_to_raw_pixel(0.5, 0.5, 4, 2, &tf);
        assert_eq!(raw, Some((0, 1)));
    }

    #[test]
    fn recognizes_all_new_extensions_and_matches_dialog_filter() {
        let expected = [
            ("a.dib", ImageFormat::Dib),
            ("a.jxl", ImageFormat::Jxl),
            ("a.jp2", ImageFormat::Jp2),
            ("a.j2k", ImageFormat::Jp2),
            ("a.j2c", ImageFormat::Jp2),
            ("a.jpc", ImageFormat::Jp2),
            ("a.jpm", ImageFormat::Jp2),
            ("a.wmf", ImageFormat::Wmf),
            ("a.emf", ImageFormat::Emf),
            ("a.ras", ImageFormat::Ras),
            ("a.sun", ImageFormat::Ras),
            ("a.sgi", ImageFormat::Sgi),
            ("a.bw", ImageFormat::Sgi),
            ("a.wbmp", ImageFormat::Wbmp),
            ("a.xbm", ImageFormat::Xbm),
            ("a.xpm", ImageFormat::Xpm),
            ("a.ase", ImageFormat::Aseprite),
            ("a.aseprite", ImageFormat::Aseprite),
            ("a.ani", ImageFormat::Ani),
            ("a.cr3", ImageFormat::Cr3),
            ("a.vtf", ImageFormat::Vtf),
            // Expanded native aliases
            ("a.jpe", ImageFormat::Jpeg),
            ("a.jfif", ImageFormat::Jpeg),
            ("a.pjpeg", ImageFormat::Jpeg),
            ("a.jps", ImageFormat::Jpeg),
            ("a.mpo", ImageFormat::Jpeg),
            ("a.gif87", ImageFormat::Gif),
            ("a.bmp2", ImageFormat::Bmp),
            ("a.bmp3", ImageFormat::Bmp),
            ("a.ptif", ImageFormat::Tiff),
            ("a.tiff64", ImageFormat::Tiff),
            // Expanded Camera RAW
            ("a.dcr", ImageFormat::Raw),
            ("a.pef", ImageFormat::Raw),
            ("a.srw", ImageFormat::Raw),
            ("a.3fr", ImageFormat::Raw),
            ("a.mrw", ImageFormat::Raw),
            ("a.erf", ImageFormat::Raw),
            ("a.kdc", ImageFormat::Raw),
            ("a.mos", ImageFormat::Raw),
            ("a.x3f", ImageFormat::Raw),
            ("a.iiq", ImageFormat::Raw),
            // Expanded Layer B ImageMagick
            ("a.avci", ImageFormat::Avif),
            ("a.jpt", ImageFormat::Jp2),
            ("a.jpx", ImageFormat::Jp2),
            ("a.jng", ImageFormat::Jng),
            ("a.jb2", ImageFormat::Jbig2),
            ("a.jbig2", ImageFormat::Jbig2),
            ("a.cin", ImageFormat::Cin),
            ("a.iff", ImageFormat::Ilbm),
            ("a.ilbm", ImageFormat::Ilbm),
            ("a.lbm", ImageFormat::Ilbm),
            ("a.pct", ImageFormat::Pict),
            ("a.pict", ImageFormat::Pict),
            ("a.g3", ImageFormat::Fax),
            ("a.group4", ImageFormat::Fax),
            ("a.fax", ImageFormat::Fax),
            ("a.otb", ImageFormat::Otb),
            ("a.pdb", ImageFormat::Pdb),
            ("a.xwd", ImageFormat::Xwd),
            ("a.miff", ImageFormat::Miff),
            ("a.viff", ImageFormat::Viff),
            ("a.cut", ImageFormat::Cut),
            ("a.tim", ImageFormat::Tim),
            ("a.rla", ImageFormat::Rla),
            ("a.palm", ImageFormat::Palm),
            ("a.xcf", ImageFormat::Xcf),
            ("a.psb", ImageFormat::Psb),
            ("a.dcm", ImageFormat::Dcm),
            ("a.dicom", ImageFormat::Dcm),
            ("a.heif", ImageFormat::Heic),
            ("a.hif", ImageFormat::Heic),
            ("a.jxr", ImageFormat::Jxr),
            ("a.wdp", ImageFormat::Jxr),
            ("a.hdp", ImageFormat::Jxr),
        ];

        for (file, fmt) in expected {
            let p = Path::new(file);
            assert!(is_known_image_extension(p), "{file} must be recognized");
            assert_eq!(guess_format_from_extension(p), fmt, "wrong format for {file}");
        }

        // Verify SUPPORTED_IMAGE_EXTENSIONS matches supported_media_extensions()
        let all_media = supported_media_extensions();
        for &ext in SUPPORTED_IMAGE_EXTENSIONS {
            let p = PathBuf::from(format!("sample.{ext}"));
            assert!(
                is_known_image_extension(&p),
                "image filter extension .{ext} not mapped in guess_format_from_extension"
            );
            assert!(
                all_media.contains(&ext),
                "image filter extension .{ext} missing from supported_media_extensions()"
            );
        }

        // Exact parity with viewer-core canonical lists & ZERO overlap with all 18 exclusions
        assert_eq!(VIDEO_EXTENSIONS, ALL_VIDEO_EXTENSIONS);
        assert_eq!(AUDIO_EXTENSIONS, ALL_AUDIO_EXTENSIONS);
        assert_eq!(DOCUMENT_EXTENSIONS, ALL_DOCUMENT_EXTENSIONS);
        assert_eq!(DATA_CODE_EXTENSIONS, ALL_DATA_CODE_EXTENSIONS);
        assert_eq!(MODEL3D_EXTENSIONS, ALL_MODEL3D_EXTENSIONS);
        assert_eq!(VIDEO_EXTENSIONS.len(), 84);
        assert_eq!(AUDIO_EXTENSIONS.len(), 125);
        assert_eq!(DOCUMENT_EXTENSIONS.len(), 15);
        assert_eq!(DATA_CODE_EXTENSIONS.len(), 132);
        assert_eq!(MODEL3D_EXTENSIONS.len(), 31);
        assert_eq!(model3d_dialog_extensions().len(), 33);
        assert_eq!(viewer_core::EXCLUDED_MEDIA_EXTENSIONS.len(), 16);

        for &ext in MODEL3D_EXTENSIONS {
            let p = PathBuf::from(format!("mesh.{ext}"));
            assert!(
                guess_model3d_format_from_extension(&p).is_some(),
                "model3d extension .{ext} not mapped"
            );
            assert!(all_media.contains(&ext), ".{ext} missing from supported_media_extensions");
            let entry = TabEntry::new_media(TabId(50), p);
            assert!(entry.is_model3d(), ".{ext} must classify as Model3D");
        }

        for &ext in DOCUMENT_EXTENSIONS {
            let p = PathBuf::from(format!("doc.{ext}"));
            assert!(
                guess_document_format_from_extension(&p).is_some(),
                "document extension .{ext} not mapped"
            );
            assert!(all_media.contains(&ext), ".{ext} missing from supported_media_extensions");
            let entry = TabEntry::new_media(TabId(30), p);
            assert!(entry.is_document(), ".{ext} must classify as Document");
            assert!(!entry.is_video() && !entry.is_audio() && !entry.is_data_code());
        }

        for &ext in DATA_CODE_EXTENSIONS {
            let name = if ext.starts_with('.') {
                ext.to_string()
            } else {
                format!("file.{ext}")
            };
            let p = PathBuf::from(&name);
            assert!(
                guess_data_code_format_from_extension(&p).is_some(),
                "data/code extension {name} not mapped"
            );
            assert!(all_media.contains(&ext), "{ext} missing from supported_media_extensions");
            if ext == "ts" {
                continue; // `.ts` sniffed on disk as MPEG-TS Video vs TypeScript DataCode
            }
            let entry = TabEntry::new_media(TabId(40), p);
            assert!(entry.is_data_code(), "{name} must classify as DataCode");
        }

        for &ext in viewer_core::EXCLUDED_MEDIA_EXTENSIONS {
            let p = PathBuf::from(format!("skip.{ext}"));
            assert!(!is_known_image_extension(&p), ".{ext} must NOT be Image");
            assert!(
                !SUPPORTED_IMAGE_EXTENSIONS.contains(&ext),
                ".{ext} must NOT be in SUPPORTED_IMAGE_EXTENSIONS"
            );
            assert!(!is_known_media_extension(&p), ".{ext} must NOT be media");
            assert!(
                !all_media.contains(&ext),
                ".{ext} must NOT be in supported_media_extensions()"
            );
        }

        for &ext in &all_media {
            if ext == "ts" {
                continue; // `.ts` requires MPEG-TS sync byte sniffing
            }
            let p = PathBuf::from(format!("sample.{ext}"));
            assert!(
                is_known_media_extension(&p),
                "dialog extension .{ext} not mapped in media extension classifier"
            );
        }
    }

    #[test]
    fn enforces_mpeg_ts_magic_guard_and_collision_rules() {
        let dir = tempfile::tempdir().expect("tempdir");

        // Plain UTF-8 TypeScript `.ts` routes cleanly to DataCode(Code(TypeScript))
        let ts_code = dir.path().join("app.ts");
        std::fs::write(&ts_code, b"export const answer: number = 42;\n").expect("write ts");
        assert!(is_accepted_media_file(&ts_code));
        let ts_code_entry = TabEntry::new_media(TabId(4), ts_code.clone());
        assert!(ts_code_entry.is_data_code());
        assert_eq!(
            ts_code_entry.meta.data_code_format,
            Some(DataCodeFormat::Code(viewer_core::CodeLang::TypeScript))
        );

        // Synthetic MPEG-TS `.ts` (`0x47` sync byte at 0, 188, 376) routes to Video(Ts)
        let mpeg_ts = dir.path().join("stream.ts");
        let mut ts_bytes = vec![0u8; 564];
        ts_bytes[0] = 0x47;
        ts_bytes[188] = 0x47;
        ts_bytes[376] = 0x47;
        std::fs::write(&mpeg_ts, &ts_bytes).expect("write mpeg-ts");
        assert!(is_accepted_media_file(&mpeg_ts));

        let ts_entry = TabEntry::new_media(TabId(5), mpeg_ts.clone());
        assert!(ts_entry.is_video());

        // Android VectorDrawable `.xml` -> Image; generic `.xml` -> DataCode(Xml)
        let vd_xml = dir.path().join("icon.xml");
        std::fs::write(
            &vd_xml,
            b"<vector xmlns:android=\"http://schemas.android.com/apk/res/android\"></vector>",
        )
        .expect("write vector xml");
        let vd_entry = TabEntry::new_media(TabId(6), vd_xml);
        assert_eq!(vd_entry.meta.container_kind, ContainerKind::Image);

        let data_xml = dir.path().join("config.xml");
        std::fs::write(&data_xml, b"<?xml version=\"1.0\"?><root><item/></root>")
            .expect("write data xml");
        let xml_entry = TabEntry::new_media(TabId(7), data_xml);
        assert!(xml_entry.is_data_code());
        assert_eq!(xml_entry.meta.data_code_format, Some(DataCodeFormat::Xml));

        // Both valid `.ts` files stay distinct when passed directly
        let both = expand_input_paths(&[ts_code, mpeg_ts]);
        assert_eq!(both.len(), 2);

        // Strict collision rules
        assert!(TabEntry::new_media(TabId(1), PathBuf::from("img.ppm")).meta.container_kind == ContainerKind::Image);
        assert!(TabEntry::new_media(TabId(2), PathBuf::from("aud.mpc")).is_audio());
        assert!(TabEntry::new_media(TabId(3), PathBuf::from("img.iff")).meta.container_kind == ContainerKind::Image);
        assert!(TabEntry::new_media(TabId(4), PathBuf::from("img.qoi")).meta.container_kind == ContainerKind::Image);
        assert!(TabEntry::new_media(TabId(5), PathBuf::from("aud.qoa")).is_audio());
    }

    #[test]
    fn classifies_all_video_extensions_and_parses_timecodes() {
        assert_eq!(VIDEO_EXTENSIONS.len(), 84);
        for &ext in VIDEO_EXTENSIONS {
            if ext == "ts" {
                continue; // magic-only guard tested above
            }
            let p = PathBuf::from(format!("clip.{ext}"));
            assert!(
                guess_video_format_from_extension(&p).is_some(),
                "video extension .{ext} not recognized"
            );
            let entry = TabEntry::new_media(TabId(1), p);
            assert!(entry.is_video(), "entry for .{ext} should be Video");
        }

        assert_eq!(format_timecode(0.0), "00:00:00");
        assert_eq!(format_timecode(65.9), "00:01:05");
        assert_eq!(format_timecode(3661.0), "01:01:01");

        assert_eq!(parse_timecode("01:02:03"), Some(3723.0));
        assert_eq!(parse_timecode("01:02:03.5"), Some(3723.5));
        assert_eq!(parse_timecode("04:30"), Some(270.0));
        assert_eq!(parse_timecode("45"), Some(45.0));
        assert_eq!(parse_timecode("invalid"), None);
        assert_eq!(parse_timecode("01:75:00"), None);
    }

    #[test]
    fn classifies_all_audio_extensions_and_disambiguates_containers() {
        assert_eq!(AUDIO_EXTENSIONS.len(), 125);
        for &ext in AUDIO_EXTENSIONS {
            let p = PathBuf::from(format!("track.{ext}"));
            assert!(
                guess_audio_format_from_extension(&p).is_some(),
                "audio extension .{ext} not recognized"
            );
            assert!(is_known_media_extension(&p));
            let entry = TabEntry::new_media(TabId(10), p);
            assert!(entry.is_audio(), "entry for .{ext} must be Audio");
            assert!(!entry.is_video(), "entry for .{ext} must not be Video");
        }

        // Strict container disambiguation
        for aud in ["a.m4a", "a.opus", "a.ogg", "a.mka", "a.wma", "a.alac"] {
            let entry = TabEntry::new_media(TabId(11), PathBuf::from(aud));
            assert!(entry.is_audio(), "{aud} must classify as Audio");
        }
        for vid in ["v.mp4", "v.mkv", "v.webm", "v.ogv", "v.wmv"] {
            let entry = TabEntry::new_media(TabId(12), PathBuf::from(vid));
            assert!(entry.is_video(), "{vid} must classify as Video");
            assert!(!entry.is_audio(), "{vid} must not classify as Audio");
        }
    }

    #[test]
    fn formats_audio_timecodes_and_matches_active_lrc_line() {
        assert_eq!(format_audio_timecode(0.0), "00:00.00");
        assert_eq!(format_audio_timecode(83.459), "01:23.45");
        assert_eq!(format_audio_timecode(3665.2), "01:01:05.20");
        assert_eq!(format_audio_timecode(-5.0), "00:00.00");

        let cues = vec![
            LrcLine {
                time_sec: 1.5,
                text: "Line one".into(),
            },
            LrcLine {
                time_sec: 4.0,
                text: "Line two".into(),
            },
            LrcLine {
                time_sec: 9.25,
                text: "Line three".into(),
            },
        ];
        assert_eq!(active_lrc_line_index(&cues, 0.5), None);
        assert_eq!(active_lrc_line_index(&cues, 1.48), Some(0));
        assert_eq!(active_lrc_line_index(&cues, 3.8), Some(0));
        assert_eq!(active_lrc_line_index(&cues, 4.0), Some(1));
        assert_eq!(active_lrc_line_index(&cues, 12.0), Some(2));
        assert_eq!(active_lrc_line_index(&[], 5.0), None);
    }

    #[test]
    fn computes_audio_zoom_scroll_and_builds_spectrogram_rgba() {
        assert_eq!(audio_view_window(1.0, 0.0), (0.0, 1.0));
        assert_eq!(audio_view_window(4.0, 0.9), (0.75, 1.0));

        let (z, s) = zoom_audio_at(1.0, 0.0, 0.5, 2.0);
        assert!((z - 2.0).abs() < 1e-4);
        assert!((s - 0.25).abs() < 1e-4);
        let panned = pan_audio(z, s, 10.0);
        assert!((panned - 0.5).abs() < 1e-4);

        let mut spec = vec![0u8; viewer_core::SPECTROGRAM_SLICES * viewer_core::SPECTROGRAM_BINS];
        // Bright peak at slice 0, highest frequency bin (top row y=0)
        spec[viewer_core::SPECTROGRAM_BINS - 1] = 255;
        let analysis = viewer_core::AudioAnalysis {
            sample_rate: 48_000,
            channels: 2,
            duration_sec: 10.0,
            left_peaks: vec![(0.0, 0.0); viewer_core::WAVEFORM_BUCKETS],
            right_peaks: vec![(0.0, 0.0); viewer_core::WAVEFORM_BUCKETS],
            mono_peaks: vec![(0.0, 0.0); viewer_core::WAVEFORM_BUCKETS],
            spectrogram: spec,
            peak_dbfs: -3.0,
            rms_dbfs: -14.0,
            integrated_lufs: -12.5,
            dynamic_range_db: 11.0,
            clipped_samples: 0,
            used_ffmpeg_fallback: false,
        };
        let (sw, sh, rgba) = viewer_core::render_spectrogram_rgba(&analysis);
        assert_eq!(sw, viewer_core::SPECTROGRAM_SLICES as u32);
        assert_eq!(sh, viewer_core::SPECTROGRAM_BINS as u32);
        assert_eq!(rgba.len(), (sw * sh * 4) as usize);
        // Pixel (0, 0) should be hot peak (brighter than pixel (0, 127) silent)
        assert!(rgba[0] > 230 && rgba[3] == 255);
        let bot = ((sh - 1) * sw * 4) as usize;
        assert!(rgba[bot] < 40 && rgba[bot + 3] == 255);
    }

    #[test]
    fn formats_audio_tech_pill_omitting_missing_fields() {
        let entry = TabEntry::new_media(TabId(1), PathBuf::from("master.flac"));
        let meta = AudioMetadata {
            container: "FLAC".into(),
            sample_rate: 96_000,
            bit_depth: 24,
            channels: 2,
            bitrate_kbps: 1411,
            ..Default::default()
        };
        assert_eq!(
            format_audio_tech_pill(&entry, Some(&meta)),
            "FLAC \u{2022} 24-bit / 96 kHz \u{2022} Stereo \u{2022} 1,411 kbps"
        );
        assert_eq!(format_audio_tech_pill(&entry, None), "FLAC");
    }

    #[test]
    fn audio_plot_layout_gutters_never_overlap_and_split_shares_x_range() {
        for &(w, h) in &[(640.0_f32, 240.0_f32), (1280.0, 320.0), (1920.0, 480.0)] {
            let top = compute_audio_plot_layout(iced::Size::new(w, h * 0.5));
            let bot = compute_audio_plot_layout(iced::Size::new(w, h * 0.5));
            assert_eq!(top.left_gutter.width, AUDIO_GUTTER_LEFT_W);
            assert_eq!(top.right_gutter.width, AUDIO_GUTTER_RIGHT_W);
            assert_eq!(top.bottom_gutter.height, AUDIO_GUTTER_BOTTOM_H);
            // Zero horizontal overlap
            assert!(top.left_gutter.x + top.left_gutter.width <= top.plot_rect.x + 0.001);
            assert!(top.plot_rect.x + top.plot_rect.width <= top.right_gutter.x + 0.001);
            // Zero vertical overlap
            assert!(top.plot_rect.y + top.plot_rect.height <= top.bottom_gutter.y + 0.001);
            // Split mode top and bottom share pixel-exact X bounds
            assert_eq!(top.plot_rect.x, bot.plot_rect.x);
            assert_eq!(top.plot_rect.width, bot.plot_rect.width);
        }
    }

    #[test]
    fn slices_spectrogram_rgba_columns_for_zoom_and_pan() {
        let w = 8u32;
        let h = 4u32;
        let mut buf = vec![0u8; (w * h * 4) as usize];
        for y in 0..h {
            for x in 0..w {
                let i = ((y * w + x) * 4) as usize;
                buf[i] = x as u8;
                buf[i + 1] = y as u8;
                buf[i + 2] = 0;
                buf[i + 3] = 255;
            }
        }
        let (s0, e0, sw0, sh0, full) = slice_spectrogram_rgba(&buf, w, h, 1.0, 0.0);
        assert_eq!((s0, e0, sw0, sh0), (0, 8, 8, 4));
        assert_eq!(full.len(), buf.len());

        // 2x zoom scrolled to 0.25 -> columns 2..6
        let (s1, e1, sw1, sh1, cropped) = slice_spectrogram_rgba(&buf, w, h, 2.0, 0.25);
        assert_eq!((s1, e1, sw1, sh1), (2, 6, 4, 4));
        assert_eq!(cropped.len(), (4 * 4 * 4));
        // Top-left pixel of slice must be source col 2, row 0
        assert_eq!(&cropped[0..4], &[2, 0, 0, 255]);
        // Bottom-right pixel of slice must be source col 5, row 3
        let last = ((3 * 4 + 3) * 4) as usize;
        assert_eq!(&cropped[last..last + 4], &[5, 3, 0, 255]);
    }

    #[test]
    fn filters_sidecar_and_unsupported_files_from_folder_and_batch_inputs() {
        let dir = tempfile::tempdir().expect("tempdir");
        let valid_files = ["song.flac", "clip.mp4", "art.png"];
        let sidecars = [
            "song.lrc", "clip.srt", "clip.ass", "clip.ssa", "clip.vtt", "clip.sub", "clip.sup",
            "readme.txt", "notes.md", "album.nfo", "config.ini", "Thumbs.db",
        ];
        let mut inputs = Vec::new();
        for name in valid_files.iter().chain(sidecars.iter()) {
            let p = dir.path().join(name);
            std::fs::write(&p, b"test").expect("write");
            inputs.push(p);
        }

        // Batch file drop filters out all sidecars/unsupported extensions
        let batch = expand_input_paths(&inputs);
        let batch_names: Vec<String> = batch
            .iter()
            .filter_map(|p| p.file_name().map(|n| n.to_string_lossy().into_owned()))
            .collect();
        assert_eq!(batch_names.len(), 3);
        for v in valid_files {
            assert!(batch_names.contains(&v.to_string()), "missing {v}");
        }

        // Folder scan filters out all sidecars/unsupported extensions
        let folder = expand_input_paths(&[dir.path().to_path_buf()]);
        assert_eq!(folder.len(), 3);
        assert!(is_lyrics_extension(Path::new("track.LRC")));
        assert!(!is_lyrics_extension(Path::new("track.srt")));
    }

    #[test]
    fn computes_document_spread_pairs_dpi_buckets_and_sepia_tint() {
        // LTR without cover offset: (0,1), (2,3), (4,None)
        assert_eq!(
            compute_spread_pairs(5, false, false),
            vec![(Some(0), Some(1)), (Some(2), Some(3)), (Some(4), None)]
        );
        // LTR with cover offset: (None,0), (1,2), (3,4)
        assert_eq!(
            compute_spread_pairs(5, true, false),
            vec![(None, Some(0)), (Some(1), Some(2)), (Some(3), Some(4))]
        );
        // RTL manga without cover offset: (1,0), (3,2), (None,4)
        assert_eq!(
            compute_spread_pairs(5, false, true),
            vec![(Some(1), Some(0)), (Some(3), Some(2)), (None, Some(4))]
        );
        // RTL manga with cover offset: (0,None), (2,1), (4,3)
        assert_eq!(
            compute_spread_pairs(5, true, true),
            vec![(Some(0), None), (Some(2), Some(1)), (Some(4), Some(3))]
        );
        assert_eq!(compute_spread_pairs(0, false, false), vec![]);

        // DPI quantization across 25%..=400% zoom and 1.0x..2.0x DPI scales
        assert_eq!(quantize_doc_dpi(0.25, 1.0), 36);
        assert_eq!(quantize_doc_dpi(1.0, 1.0), 72);
        assert_eq!(quantize_doc_dpi(1.5, 1.0), 108);
        assert_eq!(quantize_doc_dpi(1.0, 1.5), 108);
        assert_eq!(quantize_doc_dpi(4.0, 2.0), 300);
        for &z in &[0.25_f32, 0.5, 0.75, 1.0, 1.25, 1.75, 2.5, 4.0] {
            let d = quantize_doc_dpi(z, 1.25);
            assert!((36..=300).contains(&d) && d.is_multiple_of(12));
        }

        // Sepia tint transforms white -> warm parchment, black -> warm espresso, preserves alpha
        let pixels = [255u8, 255, 255, 255, 0, 0, 0, 128];
        let tinted = apply_sepia_tint_rgba(&pixels);
        assert_eq!(tinted.len(), 8);
        assert!(tinted[0] > tinted[1] && tinted[1] > tinted[2]); // warm R > G > B
        assert_eq!(tinted[3], 255);
        assert!(tinted[4] < 40 && tinted[5] < 30 && tinted[6] < 20);
        assert_eq!(tinted[7], 128);
    }

    #[test]
    fn virtualized_100k_page_offsets_and_binary_search_fast() {
        let page_count = 100_000usize;
        let sizes: Vec<(f32, f32)> = vec![(612.0, 792.0); page_count];

        let t0 = std::time::Instant::now();
        let offsets_100 = build_doc_page_offsets(
            &sizes,
            page_count,
            1.0,
            0,
            DOC_PAGE_SLOT_EXTRA_H,
            DOC_CONTINUOUS_PAD_TOP,
        );
        let mid_scroll = offsets_100[50_000];
        let (first_100, last_100, center_100) =
            visible_page_range_from_scroll(&offsets_100, mid_scroll, 900.0);
        let elapsed_ms = t0.elapsed().as_secs_f64() * 1000.0;
        println!(
            "VIRTUALIZED_100K_TIMING={elapsed_ms:.3}ms visible_100={first_100}..={last_100} center={center_100}"
        );

        assert_eq!(offsets_100.len(), page_count + 1);
        assert_eq!(first_100, 50_000);
        assert!(
            last_100 - first_100 < 12,
            "expected <= 12 visible pages at 100% zoom, got {}",
            last_100 - first_100 + 1
        );
        assert!(center_100 >= first_100 && center_100 <= last_100);
        assert!(
            elapsed_ms < 50.0,
            "100k page offset build + binary search too slow: {elapsed_ms:.2} ms"
        );

        // At 25% zoom in a 1080px viewport, 4-8 pages are visible simultaneously
        let offsets_25 = build_doc_page_offsets(
            &sizes,
            100,
            0.25,
            0,
            DOC_PAGE_SLOT_EXTRA_H,
            DOC_CONTINUOUS_PAD_TOP,
        );
        let (first_25, last_25, _) = visible_page_range_from_scroll(&offsets_25, 0.0, 1080.0);
        let vis_count_25 = last_25 - first_25 + 1;
        assert!(
            (4..=8).contains(&vis_count_25),
            "expected 4-8 visible pages at 25% zoom, got {vis_count_25}"
        );
    }

    #[test]
    fn outline_highlights_at_most_one_entry_when_multiple_share_page() {
        // 10 outline entries all targeting page 0, plus 2 on page 1
        let mut flat_pages = vec![0usize; 10];
        flat_pages.extend([1usize, 1usize]);

        // Default (no click): ONLY the first entry (index 0) is highlighted
        assert_eq!(resolve_active_outline_index(&flat_pages, 0, None), Some(0));

        // Clicking entry #6 on page 0 highlights ONLY entry #6
        assert_eq!(
            resolve_active_outline_index(&flat_pages, 0, Some(6)),
            Some(6)
        );

        // Scrolling to page 1 clears stale click #6 and highlights ONLY first entry on page 1 (#10)
        assert_eq!(
            resolve_active_outline_index(&flat_pages, 1, Some(6)),
            Some(10)
        );

        // Page with no outline entries highlights none
        assert_eq!(resolve_active_outline_index(&flat_pages, 5, Some(6)), None);
    }

    #[test]
    fn global_find_targets_all_5_containers_and_pure_code_folder_opens() {
        assert_eq!(resolve_global_find_target(ContainerKind::Image), GlobalFindTarget::ImageMetadata);
        assert_eq!(resolve_global_find_target(ContainerKind::Video), GlobalFindTarget::VideoChapters);
        assert_eq!(resolve_global_find_target(ContainerKind::Audio), GlobalFindTarget::AudioTags);
        assert_eq!(resolve_global_find_target(ContainerKind::Document), GlobalFindTarget::DocumentSearch);
        assert_eq!(resolve_global_find_target(ContainerKind::DataCode), GlobalFindTarget::DataCodeSearch);
        assert_eq!(resolve_global_find_target(ContainerKind::Model3D), GlobalFindTarget::Model3DScene);

        // Pure code/text/data folder opens all DataCode files including .md/.txt/.ini/.db/.env
        let dir = tempfile::tempdir().expect("tempdir");
        for (name, body) in [
            ("README.md", b"# Hello\n".as_slice()),
            ("notes.txt", b"plain text\n".as_slice()),
            ("app.ts", b"export const x = 1;\n".as_slice()),
            ("config.ini", b"[core]\na=1\n".as_slice()),
            (".env", b"FOO=bar\n".as_slice()),
        ] {
            std::fs::write(dir.path().join(name), body).expect("write");
        }
        let pure = expand_input_paths(&[dir.path().to_path_buf()]);
        assert_eq!(pure.len(), 5, "pure code folder must keep all 5 files: {pure:?}");

        // Virtualized fixed-row math for 1,000,000 lines and 100,000 rows (<1 ms)
        let t0 = std::time::Instant::now();
        let (c0, c1) = visible_fixed_row_range(1_000_000, data_code_line_height(1.0), 10_000_000.0, 800.0, 6);
        let (r0, r1) = visible_fixed_row_range(100_000, 28.0, 1_400_000.0, 720.0, 4);
        let elapsed_ms = t0.elapsed().as_secs_f64() * 1000.0;
        assert!(c1 - c0 <= 60 && c0 > 499_900 && c1 < 500_100);
        assert!(r1 - r0 <= 40 && r0 > 49_990 && r1 < 50_050);
        assert!(elapsed_ms < 5.0, "O(1) range calc took {elapsed_ms:.3}ms");

        // Dark and light theme syntax colors remain distinct from surface_bg
        let dark = ViewerTheme::soft_rose_dark();
        let mut light = ViewerTheme::soft_rose_dark();
        light.surface_bg = rgb8(248, 248, 250);
        light.text_primary = rgb8(24, 24, 27);
        for kind in [
            SyntaxTokenKind::Keyword,
            SyntaxTokenKind::Type,
            SyntaxTokenKind::StringLit,
            SyntaxTokenKind::NumberLit,
            SyntaxTokenKind::Function,
        ] {
            let dc = syntax_token_color(kind, dark);
            let lc = syntax_token_color(kind, light);
            assert_ne!(dc, dark.surface_bg);
            assert_ne!(lc, light.surface_bg);
            assert_ne!(dc, lc);
        }

        // DataCode video host safety invariant
        assert!(!crate::ui::video_host::should_show_video_host(false, true, false, false));
    }

    #[test]
    fn archive_routing_global_find_peek_lease_survival_and_recent_exclusion() {
        assert_eq!(
            resolve_global_find_target(ContainerKind::Archive),
            GlobalFindTarget::ArchiveSearch
        );
        assert_eq!(ARCHIVE_EXTENSIONS, ALL_ARCHIVE_EXTENSIONS);
        assert_eq!(ARCHIVE_EXTENSIONS.len(), 62);
        let all_media = supported_media_extensions();
        for &ext in ARCHIVE_EXTENSIONS {
            assert!(
                all_media.contains(&ext),
                "archive ext .{ext} missing from supported_media_extensions"
            );
            assert!(
                !viewer_core::EXCLUDED_MEDIA_EXTENSIONS.contains(&ext),
                "archive ext .{ext} overlaps EXCLUDED_MEDIA_EXTENSIONS"
            );
        }

        // Archive tabs must NEVER show the video HWND host
        let arc_entry = TabEntry::new_media(TabId(90), PathBuf::from("bundle.tar.gz"));
        assert!(arc_entry.is_archive());
        assert!(!crate::ui::video_host::should_show_video_host(
            arc_entry.is_video(),
            true,
            false,
            false
        ));

        // Peek root exclusion check
        let fake_peek = default_peek_root_dir()
            .join("sess_1")
            .join("item_0.png");
        assert!(is_path_inside_peek_root(&fake_peek));
        assert!(!is_path_inside_peek_root(Path::new("C:\\photos\\item_0.png")));

        // PeekLease survives parent tab drop and keeps provenance tooltip + leaf filename
        let tmp = tempfile::tempdir().expect("tempdir");
        let cache = viewer_core::PeekCache::new_in(tmp.path(), 1024 * 1024).expect("peek cache");
        let fake_src = tmp.path().join("pack.zip");
        std::fs::write(&fake_src, b"PK").expect("write");
        let fp = viewer_core::SourceFingerprint::capture(&fake_src).expect("fp");
        let key = viewer_core::PeekKey::new(&fake_src, fp, Vec::new(), 0);
        let lease = cache
            .get_or_insert_with(
                key.clone(),
                "sprite.png",
                "pack.zip",
                Some(4),
                false,
                1,
                viewer_core::ArchiveLimits::default(),
                |target| {
                    std::fs::write(target, b"PNG!").expect("write peek");
                    Ok((4, Vec::new()))
                },
            )
            .expect("lease");
        let peek_path = lease.path.clone();
        assert!(peek_path.is_file());

        let parent = Some(TabEntry::new_archive(TabId(1), fake_src, ArchiveFormat::Zip));
        let child = TabEntry::new_media_with_peek(TabId(2), Arc::new(lease), None);
        assert!(child.is_peeked());
        assert_eq!(child.meta.title, "sprite.png");
        assert_eq!(child.meta.container_kind, ContainerKind::Image);
        let i18n = I18n::new("en");
        let tip = child.tooltip_label_with_i18n(&i18n);
        assert!(tip.contains("sprite.png"), "missing leaf name: {tip}");
        assert!(tip.contains("pack.zip"), "missing archive provenance: {tip}");

        // Duplicate peek request focuses existing tab with matching PeekKey
        let tabs = vec![child];
        assert_eq!(find_existing_peek_tab(&tabs, &key), Some(TabId(2)));
        let other_key = viewer_core::PeekKey::new(tmp.path().join("other.zip").as_path(), fp, Vec::new(), 1);
        assert_eq!(find_existing_peek_tab(&tabs, &other_key), None);

        drop(parent);
        assert!(
            peek_path.is_file(),
            "peeked temp file must stay alive after parent archive tab closes"
        );
        drop(tabs);
        // After dropping child, cache still holds the unleased entry until eviction/cleanup.
        assert!(cache.get_lease(&key).is_some());
    }

    #[test]
    fn font_and_photometric_routing_global_find_extensions_and_video_host_invariants() {
        assert_eq!(
            resolve_global_find_target(ContainerKind::Font),
            GlobalFindTarget::FontGlyphSearch
        );
        assert_eq!(
            resolve_global_find_target(ContainerKind::Photometric),
            GlobalFindTarget::PhotometricSearch
        );
        assert_eq!(FONT_EXTENSIONS, ALL_FONT_EXTENSIONS);
        assert_eq!(PHOTOMETRIC_EXTENSIONS, ALL_PHOTOMETRIC_EXTENSIONS);
        assert_eq!(FONT_EXTENSIONS.len(), 10);
        assert_eq!(PHOTOMETRIC_EXTENSIONS.len(), 2);

        let all_media = supported_media_extensions();
        for &ext in FONT_EXTENSIONS {
            let p = PathBuf::from(format!("typeface.{ext}"));
            assert!(guess_font_format_from_extension(&p).is_some(), "missing .{ext}");
            assert!(all_media.contains(&ext), ".{ext} missing from supported_media_extensions");
            assert!(
                !viewer_core::EXCLUDED_MEDIA_EXTENSIONS.contains(&ext),
                ".{ext} overlaps EXCLUDED_MEDIA_EXTENSIONS"
            );
            let entry = TabEntry::new_media(TabId(200), p);
            assert!(entry.is_font(), ".{ext} must classify as Font");
            assert!(!crate::ui::video_host::should_show_video_host(
                entry.is_video(),
                true,
                false,
                false
            ));
        }

        for &ext in PHOTOMETRIC_EXTENSIONS {
            let p = PathBuf::from(format!("fixture.{ext}"));
            assert!(guess_photometric_format_from_extension(&p).is_some(), "missing .{ext}");
            assert!(all_media.contains(&ext), ".{ext} missing from supported_media_extensions");
            assert!(
                !viewer_core::EXCLUDED_MEDIA_EXTENSIONS.contains(&ext),
                ".{ext} overlaps EXCLUDED_MEDIA_EXTENSIONS"
            );
            let entry = TabEntry::new_media(TabId(201), p);
            assert!(entry.is_photometric(), ".{ext} must classify as Photometric");
            assert!(!crate::ui::video_host::should_show_video_host(
                entry.is_video(),
                true,
                false,
                false
            ));
        }
    }
}
