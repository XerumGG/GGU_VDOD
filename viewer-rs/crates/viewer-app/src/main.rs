mod cli;
mod i18n;
mod icons;
mod ipc;
mod message;
mod state;
mod theme;
mod ui;

use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{mpsc, Arc};
use std::time::{Duration, Instant};

use iced::alignment::{Horizontal, Vertical};
use iced::event;
use iced::keyboard::{self, key::Named, Key, Modifiers};
use iced::mouse;
use iced::time;
use iced::widget::{column, container, row, scrollable, stack, text_input, Space};
use iced::window;
use iced::{Background, Border, Color, Element, Length, Padding, Size, Subscription, Task, Theme};
use viewer_core::{
    apply_transforms, build_ibl_from_hdri_path, build_procedural_ibl, cleanup_peek_cache,
    cleanup_stale_peek_sessions, collect_all_expandable_paths, compute_histogram, compute_sha256,
    decode_bytes, default_peek_root_dir, discover_assimp_path, discover_blender_path,
    discover_ffmpeg_path, discover_mpv_path, discover_mutool_path, discover_pdfium_path,
    discover_sevenz_path, encode_jpeg, encode_png, encode_webp, extract_glyph_outline,
    extract_metadata, extract_palette, filter_table_indices, flatten_visible_tree, format_row_csv,
    line_slice, office_plain_text, parse_lrc, pretty_format_json_or_xml, raycast_scene,
    render_spectrogram_rgba, search_markdown, search_tree_nodes, sniff_file, sort_table_indices,
    ArchiveDrawerTab, ArchiveEvent, ArchiveFormat, ArchiveLimits, ArchiveOp, ArchiveScheduler,
    ArchiveSortKey, ArchiveStatusCode, ArchiveTabState, AudioAnalysis, AudioAnalysisCache,
    AudioAnalysisScheduler, AudioMetadata, AudioTabState, BackdropMode, ContainerKind, CropRect,
    DataCodeDrawerTab, DataCodeEvent, DataCodeFormat, DataCodeLoadResult, DataCodeScheduler,
    DataCodeTabState, DataCodeViewMode, DecodeOptions, DecodeScheduler, DecodedImageCache,
    DocPageKey, DocumentDrawerTab, DocumentEvent, DocumentLayoutMode, DocumentPageCache,
    DocumentReadingTheme, DocumentScheduler, DocumentTabState, DocumentZoomMode, FlatTreeRow,
    FontDrawerTab, FontEvent, FontScheduler, FontTabState, FontViewMode, Histogram, IblEnvironment,
    ImageMetadata, MeshHealthAudit, Model3DDrawerTab, Model3DEvent, Model3DFormat,
    Model3DScheduler, Model3DTabState, MpvEngine, MpvEventKind, PaletteSwatch, PeekLease,
    PhotometricDrawerTab, PhotometricEvent, PhotometricScheduler, PhotometricTabState,
    PixelSample, RenderedDocPage, Scene3D, SortDir, StudioLightPreset, SyntaxHighlighter,
    SyntaxTokenKind, TabId, TabMeta, UpAxis, VideoLoopMode, VideoTabState, ViewerError,
    DEFAULT_SQLITE_WINDOW_LIMIT,
};

use crate::cli::CliArgs;
use crate::i18n::{ltr_isolate, I18n};
use crate::ipc::{
    current_user_pipe_name, send_open_in_converter_async, start_pipe_server,
    try_forward_to_existing, IpcMessage,
};
use crate::message::{
    AudioDrawerTab, CompareMode, Message, Model3DCameraPreset, PlaybackSpeed,
    TurntableExportFormat, VideoDrawerTab,
};
use crate::state::{
    active_pixel_buffer, apply_sepia_tint_rgba, build_doc_page_offsets, compute_doc_effective_zoom,
    compute_fit_zoom, compute_spread_pairs, compute_tab_strip_available_width,
    compute_visible_tab_window, data_code_line_height, effective_image_size,
    expand_input_paths_with_sniff, find_existing_peek_tab, flatten_outline_pages, format_timecode, fuzzy_match_tab,
    is_hdri_extension, is_lyrics_extension, is_path_inside_peek_root, model3d_dialog_extensions,
    parse_timecode, quantize_doc_dpi, resolve_global_find_target, slice_spectrogram_rgba,
    supported_media_extensions, visible_fixed_row_range, visible_page_range_from_scroll,
    GlobalFindTarget, Model3DStudioState, Sha256State, TabEntry, ARCHIVE_EXTENSIONS,
    AUDIO_EXTENSIONS, DATA_CODE_EXTENSIONS, DOCUMENT_EXTENSIONS, DOC_CONTINUOUS_PAD_TOP,
    DOC_PAGE_SLOT_EXTRA_H, FONT_EXTENSIONS, PHOTOMETRIC_EXTENSIONS, SUPPORTED_IMAGE_EXTENSIONS,
    VIDEO_EXTENSIONS,
};
use crate::theme::{rgb8, ui_text, with_alpha, ViewerTheme};
use crate::ui::archive_view::{
    archive_password_input_id, archive_scroll_id, fmt_loc, view_archive_canvas,
    ARCHIVE_ROW_HEIGHT, ARCHIVE_VIRTUAL_WINDOW_MAX_ROWS,
};
use crate::ui::audio_transport::view_audio_transport;
use crate::ui::audio_view::view_audio_canvas;
use crate::ui::context_bar::{
    view_animation_pill, view_archive_backend_banner, view_archive_context_bar,
    view_audio_context_bar, view_context_bar, view_data_code_context_bar, view_doc_backend_banner,
    view_document_context_bar, view_font_context_bar, view_libmpv_banner, view_magick_banner,
    view_model3d_backend_banner, view_model3d_context_bar, view_photometric_context_bar,
    view_video_context_bar, CONTEXT_BAR_HEIGHT,
};
use crate::ui::data_code_view::{
    data_code_goto_line_input_id, data_code_scroll_id, data_code_search_input_id,
    resolve_active_sheet, resolve_md_code_format, view_data_code_canvas, DC_TABLE_ROW_HEIGHT,
    DC_TREE_ROW_HEIGHT,
};
use crate::ui::document_view::{
    doc_page_input_id, doc_password_input_id, doc_scroll_id, doc_search_input_id,
    view_document_canvas,
};
use crate::ui::font_view::{font_glyph_scroll_id, view_font_canvas};
use crate::ui::gpu_canvas::{view_gpu_canvas, ViewportProgram};
use crate::ui::inspector::{
    archive_search_input_id, audio_tag_search_input_id, font_glyph_search_input_id,
    image_metadata_search_input_id, jump_to_time_input_id, model3d_scene_search_input_id,
    photometric_search_input_id, view_archive_drawer, view_audio_drawer, view_data_code_drawer,
    view_document_drawer, view_font_drawer, view_inspector, view_model3d_drawer,
    view_photometric_drawer, view_video_drawer, INSPECTOR_WIDTH,
};
use crate::ui::photometric_view::view_photometric_canvas;
use crate::ui::model3d_gpu::{
    apply_dolly, apply_orbit, apply_pan, apply_preset_view, screen_to_world_ray,
    should_request_anim_frames, spawn_turntable_export, SnapshotSlot, TurntableEvent,
    TurntableExportConfig,
};
use crate::ui::model3d_view::{should_request_loading_frames, view_model3d_canvas};
use crate::ui::native_menu::{
    apply_win32_menu_theme, show_audio_speed_menu, show_data_sheet_menu,
    show_model3d_channels_menu, show_model3d_clip_menu, show_model3d_export_menu,
    show_model3d_lighting_menu, show_video_native_menu, Model3DExportAction, Model3DLightingAction,
    NativeMenuAction, VideoMenuKind,
};
use crate::ui::tab_strip::{
    view_new_tab, view_tab_search_panel, view_tab_strip, TITLEBAR_HEIGHT,
};
use crate::ui::video_host::{
    compute_video_host_rect, is_subtitle_extension, should_show_video_host, VideoHostEvent,
    VideoHostWindow,
};
use crate::ui::video_transport::view_video_transport;

fn install_crash_log_hook() {
    std::panic::set_hook(Box::new(|info| {
        let base = std::env::var_os("LOCALAPPDATA")
            .map(PathBuf::from)
            .unwrap_or_else(std::env::temp_dir);
        let log_dir = base.join("AMEBA_Studio").join("logs");
        let _ = std::fs::create_dir_all(&log_dir);
        let log_path = log_dir.join("ggu_viewer_crash.log");
        let ts = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_secs())
            .unwrap_or(0);
        let loc = info
            .location()
            .map(|l| format!("{}:{}:{}", l.file(), l.line(), l.column()))
            .unwrap_or_else(|| "unknown".to_string());
        let payload = info
            .payload()
            .downcast_ref::<&str>()
            .copied()
            .or_else(|| info.payload().downcast_ref::<String>().map(String::as_str))
            .unwrap_or("non-string panic payload");
        let bt = std::backtrace::Backtrace::capture();
        let entry = format!(
            "[{ts}] PANIC at {loc}: {payload}\nBacktrace (set RUST_BACKTRACE=1 for full symbols):\n{bt}\n---\n"
        );
        use std::io::Write;
        if let Ok(mut f) = std::fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(log_path)
        {
            let _ = f.write_all(entry.as_bytes());
        }
    }));
}

fn main() -> iced::Result {
    install_crash_log_hook();
    let cli = CliArgs::parse_env();
    let pipe_name = current_user_pipe_name();

    // Single-instance check: forward to running GGU_Viewer if pipe accepts connection
    let forward_msg = IpcMessage::open_files_from_cli(&cli);
    if try_forward_to_existing(&pipe_name, &forward_msg) {
        return Ok(());
    }

    let ipc_rx = start_pipe_server(pipe_name);

    let init_box = std::sync::Mutex::new(Some((cli, ipc_rx)));

    let res = iced::application(
        ViewerApp::title,
        ViewerApp::update,
        ViewerApp::view,
    )
    .theme(ViewerApp::theme)
    .subscription(ViewerApp::subscription)
    .window(window::Settings {
        size: Size::new(1280.0, 820.0),
        min_size: Some(Size::new(640.0, 420.0)),
        decorations: false,
        transparent: false,
        resizable: true,
        ..Default::default()
    })
    .run_with(move || {
        let (cli, ipc_rx) = init_box
            .lock()
            .expect("init lock")
            .take()
            .expect("init runs once");
        ViewerApp::new(cli, ipc_rx)
    });
    cleanup_peek_cache();
    res
}

struct InspectOutput {
    tab_id: TabId,
    generation: u64,
    metadata: Option<ImageMetadata>,
    histogram: Option<Histogram>,
    palette: Option<Vec<PaletteSwatch>>,
}

struct Sha256Output {
    tab_id: TabId,
    result: Result<String, String>,
}

struct ViewerApp {
    window_id: Option<window::Id>,
    window_size: (f32, f32),
    scale_factor: f32,
    is_maximized: bool,
    last_drag_click: Option<Instant>,

    theme: ViewerTheme,
    i18n: I18n,
    magick_path: Option<PathBuf>,
    mpv_path: Option<PathBuf>,
    ffmpeg_path: Option<PathBuf>,
    mutool_path: Option<PathBuf>,
    pdfium_path: Option<PathBuf>,
    assimp_path: Option<PathBuf>,
    blender_path: Option<PathBuf>,
    sevenz_path: Option<PathBuf>,
    ameba_ipc: Option<String>,
    modifiers: Modifiers,

    tabs: Vec<TabEntry>,
    active_tab: Option<TabId>,
    hovered_tab: Option<TabId>,
    closed_stack: Vec<TabMeta>,
    recent_files: Vec<PathBuf>,
    next_tab_id: u64,
    tab_scroll_offset: usize,
    tab_search_open: bool,
    tab_search_query: String,

    cache: DecodedImageCache,
    active_decoded: Option<(TabId, Arc<viewer_core::DecodedImage>)>,
    ref_decoded: Option<(TabId, Arc<viewer_core::DecodedImage>)>,
    scheduler: DecodeScheduler,

    // Video / Audio shared engine & Win32 child HWND host (single shared engine for 1,000+ tab safety)
    parent_hwnd: Option<isize>,
    video_host: Option<VideoHostWindow>,
    video_host_rx: Option<mpsc::Receiver<VideoHostEvent>>,
    mpv_engine: Option<MpvEngine>,
    mpv_is_audio_only: bool,
    mpv_loaded_tab: Option<TabId>,
    mpv_banner_dismissed: bool,
    video_drawer_tab: VideoDrawerTab,
    jump_to_time_input: String,
    video_show_remaining: bool,
    video_timeline_hover: Option<(f64, String)>,
    last_mpv_poll: Instant,

    // Audio analysis cache (64 MiB LRU) & background scheduler
    audio_cache: AudioAnalysisCache,
    active_audio_analysis: Option<(TabId, Arc<AudioAnalysis>)>,
    active_spec_rgba: Option<(TabId, u32, u32, Vec<u8>)>,
    active_spec_slice_cache: Option<(TabId, u32, u32, iced::widget::image::Handle)>,
    audio_scheduler: AudioAnalysisScheduler,
    audio_drawer_tab: AudioDrawerTab,
    audio_show_remaining: bool,
    audio_canvas_hover: Option<(f64, Option<f32>)>,
    audio_transport_hover: Option<f64>,
    audio_tag_search: String,

    // Document page cache (128 MiB LRU) & async scheduler
    doc_cache: DocumentPageCache,
    doc_scheduler: DocumentScheduler,
    doc_page_handles: HashMap<DocPageKey, iced::widget::image::Handle>,
    doc_fallback_handles: HashMap<(TabId, usize), (bool, u16, iced::widget::image::Handle)>,
    doc_thumb_handles: HashMap<(TabId, usize), iced::widget::image::Handle>,
    doc_active_thumbs: HashMap<usize, iced::widget::image::Handle>,
    doc_pending_renders: HashSet<DocPageKey>,
    doc_pending_thumbs: HashSet<(TabId, usize)>,
    doc_page_offsets: Vec<f32>,
    doc_offsets_key: (TabId, usize, u32, u16),
    doc_scroll_y: f32,
    doc_viewport_h: f32,
    doc_visible_range: (usize, usize),
    doc_page_input: String,
    doc_password_input: String,
    doc_password_error: Option<String>,
    doc_banner_dismissed: bool,
    doc_collapsed_outline: HashSet<String>,
    doc_expanded_slide_notes: HashSet<usize>,

    // Data, Spreadsheet, Database & Code scheduler, lazy syntax highlighter & virtualized view state
    dc_scheduler: DataCodeScheduler,
    dc_cache: HashMap<TabId, Arc<DataCodeLoadResult>>,
    dc_cache_order: Vec<TabId>,
    dc_highlighter: SyntaxHighlighter,
    dc_highlights: HashMap<usize, Vec<(SyntaxTokenKind, String)>>,
    dc_md_highlights: HashMap<(usize, usize), Vec<(SyntaxTokenKind, String)>>,
    dc_flat_tree: Vec<FlatTreeRow>,
    dc_table_indices: Vec<usize>,
    dc_sqlite_offset: usize,
    dc_scroll_y: f32,
    dc_viewport_h: f32,

    // Native wgpu 3D Model scheduler, scene cache, Studio/IBL/CAD state, animation clock & exports
    m3d_scheduler: Model3DScheduler,
    m3d_scenes: HashMap<TabId, (u64, Arc<Scene3D>)>,
    m3d_active_req_id: HashMap<TabId, u64>,
    m3d_audits: HashMap<TabId, MeshHealthAudit>,
    m3d_studio: HashMap<TabId, Model3DStudioState>,
    m3d_default_studio: Model3DStudioState,
    m3d_ibls: HashMap<TabId, (u64, Arc<IblEnvironment>)>,
    m3d_default_ibls: HashMap<u8, (u64, Arc<IblEnvironment>)>,
    m3d_fallback_ibl: std::sync::OnceLock<(u64, Arc<IblEnvironment>)>,
    m3d_next_ibl_id: u64,
    m3d_banner_dismissed: bool,
    m3d_ibl_tx: mpsc::Sender<(TabId, Result<IblEnvironment, String>)>,
    m3d_ibl_rx: mpsc::Receiver<(TabId, Result<IblEnvironment, String>)>,
    m3d_turntable_tx: mpsc::Sender<TurntableEvent>,
    m3d_turntable_rx: mpsc::Receiver<TurntableEvent>,
    m3d_turntable_progress: Option<(u32, u32)>,
    m3d_next_gen: u64,
    m3d_morph_revision: u64,
    m3d_last_frame: Option<Instant>,
    m3d_loading_started: HashMap<TabId, Instant>,
    m3d_loading_now: Instant,
    m3d_snapshot_req_id: u64,
    m3d_snapshot_slot: SnapshotSlot,

    // Archive & Disk Image scheduler + RAM-only per-tab UI state
    archive_scheduler: ArchiveScheduler,
    archive_password_inputs: HashMap<TabId, String>,
    archive_loading_started: HashMap<TabId, Instant>,
    archive_busy_now: Instant,
    archive_segment_start: HashMap<TabId, usize>,
    archive_cancelling_extract: HashSet<TabId>,
    archive_columns_menu_open: bool,
    archive_more_menu_open: bool,
    archive_last_click: Option<(TabId, u32, Instant)>,
    archive_selection_anchor: HashMap<TabId, u32>,
    archive_pre_search_anchor: HashMap<TabId, Option<u32>>,
    archive_list_vp_h: f32,
    archive_pending_revisions: HashMap<(TabId, ArchiveOp), (u64, u64)>,

    // Font Studio & Photometric Studio schedulers + RAM-only UI state
    font_scheduler: FontScheduler,
    font_glyph_scroll_y: HashMap<TabId, f32>,
    font_glyph_segment_start: HashMap<TabId, usize>,
    font_last_glyph_click: Option<(TabId, u32, Instant)>,

    photometric_scheduler: PhotometricScheduler,
    photometric_log_scale: HashMap<TabId, bool>,
    photometric_search: HashMap<TabId, String>,
    photometric_table_scroll_y: HashMap<TabId, f32>,
    photometric_wall_wash_handles: HashMap<TabId, iced::widget::image::Handle>,
    photometric_file_sizes: HashMap<TabId, u64>,

    // UI toggles
    fullscreen_canvas: bool,
    inspector_open: bool,
    metadata_search: String,
    magick_banner_dismissed: bool,

    // A/B Compare
    reference_tab: Option<TabId>,
    compare_mode: CompareMode,
    split_pos: f32,
    blink_show_ref: bool,

    // Interactive Crop
    crop_mode: bool,
    draft_crop: Option<CropRect>,

    // Hover readout
    hover_sample: Option<PixelSample>,

    // Animation playback
    anim_playing: bool,
    anim_speed: PlaybackSpeed,
    last_anim_step: Instant,

    // Toast & swatch copy feedback
    toast: Option<(String, Instant)>,
    copied_swatch: Option<(usize, Instant)>,

    // Background channels
    ipc_rx: mpsc::Receiver<IpcMessage>,
    inspect_tx: mpsc::Sender<InspectOutput>,
    inspect_rx: mpsc::Receiver<InspectOutput>,
    sha_tx: mpsc::Sender<Sha256Output>,
    sha_rx: mpsc::Receiver<Sha256Output>,
}

impl ViewerApp {
    fn new(cli: CliArgs, ipc_rx: mpsc::Receiver<IpcMessage>) -> (Self, Task<Message>) {
        let theme = cli
            .theme_json
            .as_deref()
            .map(ViewerTheme::load_from_path)
            .unwrap_or_default();
        let i18n = cli
            .locale
            .as_deref()
            .map(I18n::new)
            .unwrap_or_default();

        let (inspect_tx, inspect_rx) = mpsc::channel();
        let (sha_tx, sha_rx) = mpsc::channel();

        let pdfium_path = cli.resolved_pdfium_path();
        let doc_scheduler = DocumentScheduler::new();
        doc_scheduler.set_pdfium_path(pdfium_path.clone());
        let assimp_path = cli.resolved_assimp_path();
        let blender_path = cli.resolved_blender_path();
        let m3d_scheduler = Model3DScheduler::new();
        m3d_scheduler.set_assimp_path(assimp_path.clone());
        m3d_scheduler.set_blender_path(blender_path.clone());
        let sevenz_path = cli.resolved_sevenz_path();
        let archive_scheduler = ArchiveScheduler::new();
        archive_scheduler.set_sevenz_path(sevenz_path.clone());
        cleanup_stale_peek_sessions(&default_peek_root_dir());
        let (m3d_ibl_tx, m3d_ibl_rx) = mpsc::channel();
        let (m3d_turntable_tx, m3d_turntable_rx) = mpsc::channel();

        let mut app = Self {
            window_id: None,
            window_size: (1280.0, 820.0),
            scale_factor: 1.0,
            is_maximized: false,
            last_drag_click: None,

            theme,
            i18n,
            magick_path: cli.resolved_magick_path(),
            mpv_path: cli.resolved_mpv_path(),
            ffmpeg_path: cli.resolved_ffmpeg_path(),
            mutool_path: cli.resolved_mutool_path(),
            pdfium_path,
            assimp_path,
            blender_path,
            sevenz_path,
            ameba_ipc: cli.ameba_ipc,
            modifiers: Modifiers::default(),

            tabs: Vec::new(),
            active_tab: None,
            hovered_tab: None,
            closed_stack: Vec::new(),
            recent_files: Vec::new(),
            next_tab_id: 1,
            tab_scroll_offset: 0,
            tab_search_open: false,
            tab_search_query: String::new(),

            cache: DecodedImageCache::with_default_budget(),
            active_decoded: None,
            ref_decoded: None,
            scheduler: DecodeScheduler::new(),

            parent_hwnd: None,
            video_host: None,
            video_host_rx: None,
            mpv_engine: None,
            mpv_is_audio_only: false,
            mpv_loaded_tab: None,
            mpv_banner_dismissed: false,
            video_drawer_tab: VideoDrawerTab::Info,
            jump_to_time_input: String::new(),
            video_show_remaining: false,
            video_timeline_hover: None,
            last_mpv_poll: Instant::now(),

            audio_cache: AudioAnalysisCache::with_default_budget(),
            active_audio_analysis: None,
            active_spec_rgba: None,
            active_spec_slice_cache: None,
            audio_scheduler: AudioAnalysisScheduler::new(),
            audio_drawer_tab: AudioDrawerTab::InfoTags,
            audio_show_remaining: false,
            audio_canvas_hover: None,
            audio_transport_hover: None,
            audio_tag_search: String::new(),

            doc_cache: DocumentPageCache::with_default_budget(),
            doc_scheduler,
            doc_page_handles: HashMap::new(),
            doc_fallback_handles: HashMap::new(),
            doc_thumb_handles: HashMap::new(),
            doc_active_thumbs: HashMap::new(),
            doc_pending_renders: HashSet::new(),
            doc_pending_thumbs: HashSet::new(),
            doc_page_offsets: Vec::new(),
            doc_offsets_key: (TabId(0), 0, 0, 0),
            doc_scroll_y: 0.0,
            doc_viewport_h: 720.0,
            doc_visible_range: (0, 0),
            doc_page_input: "1".to_string(),
            doc_password_input: String::new(),
            doc_password_error: None,
            doc_banner_dismissed: false,
            doc_collapsed_outline: HashSet::new(),
            doc_expanded_slide_notes: HashSet::new(),

            dc_scheduler: DataCodeScheduler::new(),
            dc_cache: HashMap::new(),
            dc_cache_order: Vec::new(),
            dc_highlighter: SyntaxHighlighter::new(),
            dc_highlights: HashMap::new(),
            dc_md_highlights: HashMap::new(),
            dc_flat_tree: Vec::new(),
            dc_table_indices: Vec::new(),
            dc_sqlite_offset: 0,
            dc_scroll_y: 0.0,
            dc_viewport_h: 720.0,

            m3d_scheduler,
            m3d_scenes: HashMap::new(),
            m3d_active_req_id: HashMap::new(),
            m3d_audits: HashMap::new(),
            m3d_studio: HashMap::new(),
            m3d_default_studio: Model3DStudioState::default(),
            m3d_ibls: HashMap::new(),
            m3d_default_ibls: HashMap::new(),
            m3d_fallback_ibl: std::sync::OnceLock::new(),
            m3d_next_ibl_id: 1,
            m3d_banner_dismissed: false,
            m3d_ibl_tx,
            m3d_ibl_rx,
            m3d_turntable_tx,
            m3d_turntable_rx,
            m3d_turntable_progress: None,
            m3d_next_gen: 1,
            m3d_morph_revision: 1,
            m3d_last_frame: None,
            m3d_loading_started: HashMap::new(),
            m3d_loading_now: Instant::now(),
            m3d_snapshot_req_id: 0,
            m3d_snapshot_slot: std::sync::Arc::new(std::sync::Mutex::new(None)),

            archive_scheduler,
            archive_password_inputs: HashMap::new(),
            archive_loading_started: HashMap::new(),
            archive_busy_now: Instant::now(),
            archive_segment_start: HashMap::new(),
            archive_cancelling_extract: HashSet::new(),
            archive_columns_menu_open: false,
            archive_more_menu_open: false,
            archive_last_click: None,
            archive_selection_anchor: HashMap::new(),
            archive_pre_search_anchor: HashMap::new(),
            archive_list_vp_h: 640.0,
            archive_pending_revisions: HashMap::new(),

            font_scheduler: FontScheduler::new(),
            font_glyph_scroll_y: HashMap::new(),
            font_glyph_segment_start: HashMap::new(),
            font_last_glyph_click: None,

            photometric_scheduler: PhotometricScheduler::new(),
            photometric_log_scale: HashMap::new(),
            photometric_search: HashMap::new(),
            photometric_table_scroll_y: HashMap::new(),
            photometric_wall_wash_handles: HashMap::new(),
            photometric_file_sizes: HashMap::new(),

            fullscreen_canvas: false,
            inspector_open: false,
            metadata_search: String::new(),
            magick_banner_dismissed: false,

            reference_tab: None,
            compare_mode: CompareMode::Off,
            split_pos: 0.5,
            blink_show_ref: false,

            crop_mode: false,
            draft_crop: None,

            hover_sample: None,

            anim_playing: true,
            anim_speed: PlaybackSpeed::Normal,
            last_anim_step: Instant::now(),

            toast: None,
            copied_swatch: None,

            ipc_rx,
            inspect_tx,
            inspect_rx,
            sha_tx,
            sha_rx,
        };

        if !cli.paths.is_empty() {
            app.open_paths(&cli.paths);
        }
        if app.tabs.is_empty() {
            app.open_new_empty_tab();
        }

        let init_task = window::get_latest().map(Message::WindowIdResolved);
        (app, init_task)
    }

    fn title(&self) -> String {
        if let Some(entry) = self.active_entry() {
            if !entry.is_new_tab {
                return format!("{} - {}", entry.meta.title, self.i18n.t("app_title"));
            }
        }
        self.i18n.t("app_title").to_string()
    }

    fn theme(&self) -> Theme {
        self.theme.to_iced_theme()
    }

    fn subscription(&self) -> Subscription<Message> {
        let tick = time::every(Duration::from_millis(16)).map(|_| Message::Tick);
        let events = event::listen_with(|ev, status, _id| match ev {
            iced::Event::Window(window::Event::Resized(size)) => {
                Some(Message::WindowResized(size.width, size.height))
            }
            iced::Event::Window(window::Event::FileDropped(path)) => {
                Some(Message::FileDropped(path))
            }
            iced::Event::Keyboard(keyboard::Event::ModifiersChanged(mods)) => {
                Some(Message::ModifiersChanged(mods))
            }
            iced::Event::Mouse(mouse::Event::WheelScrolled { delta }) => {
                let dy = match delta {
                    mouse::ScrollDelta::Lines { y, .. } => y,
                    mouse::ScrollDelta::Pixels { y, .. } => y / 40.0,
                };
                (dy.abs() > 0.001).then_some(Message::GlobalWheelScrolled(dy))
            }
            iced::Event::Keyboard(keyboard::Event::KeyPressed { key, modifiers, .. })
                if status == event::Status::Ignored || key == Key::Named(Named::Escape) =>
            {
                Some(Message::KeyPressed(key, modifiers))
            }
            iced::Event::Keyboard(keyboard::Event::KeyReleased { key, modifiers, .. }) => {
                Some(Message::KeyReleased(key, modifiers))
            }
            _ => None,
        });
        let mut subs = vec![tick, events];
        // Zero Idle GPU Drain: ONLY subscribe to display frames while active 3D tab loads, animates, or spins
        if let Some(entry) = self.active_entry() {
            if entry.is_model3d() {
                let has_scene = self.m3d_scenes.contains_key(&entry.meta.id);
                let loading_frames = should_request_loading_frames(
                    true,
                    entry.model3d_loading,
                    has_scene,
                    entry.error.is_some(),
                );
                let anim_frames = entry.meta.model3d_state().is_some_and(|ms| {
                    should_request_anim_frames(true, ms.anim_playing, ms.turntable)
                });
                if loading_frames || anim_frames {
                    subs.push(window::frames().map(Message::Model3DAnimFrame));
                }
            }
        }
        Subscription::batch(subs)
    }

    fn decode_options(&self) -> DecodeOptions {
        DecodeOptions {
            magick_path: self.magick_path.clone(),
            ..Default::default()
        }
    }

    fn alloc_tab_id(&mut self) -> TabId {
        let id = TabId(self.next_tab_id);
        self.next_tab_id += 1;
        id
    }

    fn active_index(&self) -> Option<usize> {
        let id = self.active_tab?;
        self.tabs.iter().position(|t| t.meta.id == id)
    }

    fn active_entry(&self) -> Option<&TabEntry> {
        self.active_index().and_then(|idx| self.tabs.get(idx))
    }

    fn active_entry_mut(&mut self) -> Option<&mut TabEntry> {
        let idx = self.active_index()?;
        self.tabs.get_mut(idx)
    }

    fn open_new_empty_tab(&mut self) {
        let id = self.alloc_tab_id();
        let entry = TabEntry::new_empty_tab(id, self.i18n.t("new_tab").to_string());
        self.tabs.push(entry);
        self.select_tab(id);
    }

    fn open_paths(&mut self, inputs: &[PathBuf]) {
        let expanded = expand_input_paths_with_sniff(inputs);
        if expanded.is_empty() {
            return;
        }

        // Remove an initial lone empty New Tab if replacing it
        if self.tabs.len() == 1 && self.tabs[0].is_new_tab {
            self.tabs.clear();
        }

        let mut first_opened: Option<TabId> = None;
        for (path, cached_sniff) in expanded {
            // Focus existing tab if already open
            if let Some(existing) = self
                .tabs
                .iter()
                .find(|t| !t.is_new_tab && !t.is_peeked() && t.meta.path == path)
            {
                if first_opened.is_none() {
                    first_opened = Some(existing.meta.id);
                }
                continue;
            }

            let id = self.alloc_tab_id();
            let entry = TabEntry::new_media_with_sniff(id, path.clone(), cached_sniff);
            self.tabs.push(entry);
            if !is_path_inside_peek_root(&path) {
                self.record_recent(path);
            }
            if first_opened.is_none() {
                first_opened = Some(id);
            }
        }

        if let Some(id) = first_opened {
            self.select_tab(id);
        }
    }

    fn record_recent(&mut self, path: PathBuf) {
        if is_path_inside_peek_root(&path) {
            return;
        }
        self.recent_files.retain(|p| p != &path);
        self.recent_files.insert(0, path);
        self.recent_files.truncate(12);
    }

    fn select_tab(&mut self, id: TabId) {
        let Some(idx) = self.tabs.iter().position(|t| t.meta.id == id) else {
            return;
        };
        self.snapshot_and_pause_current_video(Some(id));

        self.active_tab = Some(id);
        self.cache.set_active_tab(Some(id));
        self.audio_cache.set_active_tab(Some(id));
        self.active_decoded = self.cache.get(id).map(|img| (id, img));
        self.active_audio_analysis = self.audio_cache.get(id).map(|an| (id, an));
        self.hover_sample = None;
        self.crop_mode = false;
        self.draft_crop = None;
        self.magick_banner_dismissed = false;
        self.mpv_banner_dismissed = false;
        self.doc_banner_dismissed = false;
        self.m3d_banner_dismissed = false;
        self.archive_columns_menu_open = false;
        self.archive_more_menu_open = false;
        self.video_timeline_hover = None;
        self.audio_canvas_hover = None;
        self.audio_transport_hover = None;
        self.ensure_tab_visible_in_strip(idx);

        if self.tabs[idx].is_font() {
            self.activate_font_tab(id);
        } else if self.tabs[idx].is_photometric() {
            self.activate_photometric_tab(id);
        } else if self.tabs[idx].is_archive() {
            self.activate_archive_tab(id);
        } else if self.tabs[idx].is_video() {
            self.activate_video_tab(id);
        } else if self.tabs[idx].is_audio() {
            self.activate_audio_tab(id);
        } else if self.tabs[idx].is_document() {
            self.activate_document_tab(id);
        } else if self.tabs[idx].is_data_code() {
            self.activate_data_code_tab(id);
        } else if self.tabs[idx].is_model3d() {
            self.activate_model3d_tab(id);
        } else {
            self.schedule_active_window();
        }
        self.sync_video_host_layout();
    }

    fn snapshot_and_pause_current_video(&mut self, next_tab: Option<TabId>) {
        let Some(loaded_id) = self.mpv_loaded_tab else {
            return;
        };
        if next_tab == Some(loaded_id) {
            return;
        }
        if let Some(engine) = self.mpv_engine.as_ref() {
            if let Some(prev) = self.tabs.iter_mut().find(|t| t.meta.id == loaded_id) {
                if prev.is_video() {
                    let vstate = prev.meta.video_state_mut();
                    engine.snapshot_state(vstate);
                } else if prev.is_audio() {
                    let astate = prev.meta.audio_state_mut();
                    engine.snapshot_audio_state(astate);
                }
            }
            let _ = engine.stop_and_clear();
        }
        self.mpv_loaded_tab = None;
    }

    fn desired_video_host_rect(&self) -> crate::ui::video_host::PhysicalRect {
        let show_banner = self.active_entry().is_some_and(|e| {
            (e.needs_magick && !self.magick_banner_dismissed)
                || (e.needs_libmpv && !self.mpv_banner_dismissed)
        });
        let top_banner_h = if show_banner { 48.0 } else { 0.0 };
        compute_video_host_rect(
            self.window_size.0,
            self.window_size.1,
            self.scale_factor,
            self.fullscreen_canvas,
            !self.fullscreen_canvas,
            self.tab_search_open,
            self.inspector_open,
            self.i18n.is_rtl(),
            top_banner_h,
        )
    }

    fn ensure_video_host_and_engine(&mut self) -> Result<(), ViewerError> {
        let rect = self.desired_video_host_rect();
        if self.video_host.is_none() {
            let Some(parent) = self.parent_hwnd else {
                // Parent HWND will resolve shortly via run_with_handle; wait cleanly
                return Ok(());
            };
            match VideoHostWindow::create(parent) {
                Ok((mut host, rx)) => {
                    // Size & show child HWND at exact non-zero rect BEFORE libmpv creates its swapchain!
                    host.force_rect_and_show(rect);
                    self.video_host = Some(host);
                    self.video_host_rx = Some(rx);
                }
                Err(e) => {
                    return Err(ViewerError::DecodeError(e));
                }
            }
        } else if let Some(host) = self.video_host.as_mut() {
            host.force_rect_and_show(rect);
        }

        // If an audio tab opened first before parent_hwnd existed (audio-only vo=null engine),
        // recreate MpvEngine attached to the real Win32 child HWND for Video rendering!
        if self.mpv_is_audio_only {
            self.mpv_engine = None;
            self.mpv_loaded_tab = None;
            self.mpv_is_audio_only = false;
        }

        if self.mpv_engine.is_none() {
            let Some(host) = self.video_host.as_ref() else {
                return Ok(());
            };
            let engine = MpvEngine::open_discovered(
                self.mpv_path.as_deref(),
                Some(host.hwnd() as i64),
            )?;
            self.mpv_engine = Some(engine);
            self.mpv_is_audio_only = false;
        }
        Ok(())
    }

    fn activate_audio_tab(&mut self, id: TabId) {
        let Some(idx) = self.tabs.iter().position(|t| t.meta.id == id) else {
            return;
        };
        if !self.tabs[idx].is_audio() {
            return;
        }

        // 1. Restore cached waveform/spectrogram instantly, or schedule cancellable background analysis
        // (runs independently of libmpv so tags, cover art, waveform, and lyrics work even without libmpv!).
        if let Some(cached) = self.audio_cache.get(id) {
            let (sw, sh, rgba) = render_spectrogram_rgba(&cached);
            self.active_spec_rgba = Some((id, sw, sh, rgba));
            self.active_spec_slice_cache = None;
            if let Some(entry) = self.tabs.get_mut(idx) {
                entry.audio_analysis_loading = false;
                entry.audio_waveform_unavailable = None;
                if entry.meta.audio_state().is_some_and(|a| a.duration_sec <= 0.0)
                    && cached.duration_sec > 0.0
                {
                    entry.meta.audio_state_mut().duration_sec = cached.duration_sec;
                }
            }
            self.active_audio_analysis = Some((id, cached));
            self.refresh_active_spectrogram_slice(id);
        } else {
            let path = self.tabs[idx].meta.path.clone();
            if let Some(entry) = self.tabs.get_mut(idx) {
                entry.audio_analysis_loading = true;
                entry.audio_waveform_unavailable = None;
            }
            self.active_audio_analysis = None;
            self.active_spec_rgba = None;
            self.active_spec_slice_cache = None;
            self.audio_scheduler
                .schedule(id, path, self.ffmpeg_path.clone());
        }

        // 2. Initialize single shared MpvEngine if absent (use existing video HWND if available,
        // otherwise open audio-only engine with live speaker output).
        if self.mpv_engine.is_none() {
            let init_res = if let Some(host) = self.video_host.as_ref() {
                MpvEngine::open_discovered(self.mpv_path.as_deref(), Some(host.hwnd() as i64))
                    .map(|e| (e, false))
            } else {
                MpvEngine::open_audio_discovered(self.mpv_path.as_deref()).map(|e| (e, true))
            };
            match init_res {
                Ok((engine, audio_only)) => {
                    self.mpv_engine = Some(engine);
                    self.mpv_is_audio_only = audio_only;
                }
                Err(err) => {
                    if let Some(entry) = self.tabs.get_mut(idx) {
                        entry.needs_libmpv = matches!(
                            &err,
                            ViewerError::NeedsOptionalBackend(b) if b == "libmpv"
                        );
                        if !entry.needs_libmpv {
                            entry.error = Some(err.to_string());
                        }
                    }
                    self.sync_video_host_layout();
                    return;
                }
            }
        }

        // 3. Load audio file with `vid=no` so embedded cover art never opens a video surface
        let path = self.tabs[idx].meta.path.clone();
        let astate = self.tabs[idx]
            .meta
            .audio_state()
            .cloned()
            .unwrap_or_default();
        if let Some(engine) = self.mpv_engine.as_ref() {
            match engine.load_audio_file(&path, &astate) {
                Ok(()) => {
                    self.mpv_loaded_tab = Some(id);
                    if let Some(entry) = self.tabs.get_mut(idx) {
                        entry.error = None;
                        entry.needs_libmpv = false;
                    }
                }
                Err(err) => {
                    if let Some(entry) = self.tabs.get_mut(idx) {
                        entry.error = Some(err.to_string());
                    }
                }
            }
        }
        self.sync_video_host_layout();
    }

    fn with_active_audio_mut(
        &mut self,
        f: impl FnOnce(&mut AudioTabState, Option<&MpvEngine>),
    ) {
        let Some(idx) = self.active_index() else {
            return;
        };
        if !self.tabs[idx].is_audio() {
            return;
        }
        let engine = self.mpv_engine.as_ref();
        let astate = self.tabs[idx].meta.audio_state_mut();
        f(astate, engine);
    }

    fn with_active_document_mut(&mut self, f: impl FnOnce(&mut DocumentTabState)) -> Option<TabId> {
        let idx = self.active_index()?;
        if !self.tabs[idx].is_document() {
            return None;
        }
        let id = self.tabs[idx].meta.id;
        let dstate = self.tabs[idx].meta.document_state_mut();
        f(dstate);
        Some(id)
    }

    fn with_active_data_code_mut(&mut self, f: impl FnOnce(&mut DataCodeTabState)) -> Option<TabId> {
        let idx = self.active_index()?;
        if !self.tabs[idx].is_data_code() {
            return None;
        }
        let id = self.tabs[idx].meta.id;
        let dstate = self.tabs[idx].meta.data_code_state_mut();
        f(dstate);
        Some(id)
    }

    fn store_dc_cache(&mut self, id: TabId, payload: Arc<DataCodeLoadResult>) {
        self.dc_cache_order.retain(|&tid| tid != id);
        self.dc_cache_order.push(id);
        self.dc_cache.insert(id, payload);
        while self.dc_cache_order.len() > 6 {
            let victim = self.dc_cache_order.remove(0);
            if Some(victim) != self.active_tab {
                self.dc_cache.remove(&victim);
            } else {
                self.dc_cache_order.push(victim);
                break;
            }
        }
    }

    fn activate_data_code_tab(&mut self, id: TabId) {
        let Some(idx) = self.tabs.iter().position(|t| t.meta.id == id) else {
            return;
        };
        if !self.tabs[idx].is_data_code() {
            return;
        }
        self.dc_scroll_y = 0.0;
        self.dc_sqlite_offset = 0;
        self.dc_highlights.clear();
        self.dc_md_highlights.clear();
        self.dc_flat_tree.clear();
        self.dc_table_indices.clear();

        if self.dc_cache.contains_key(&id) {
            self.refresh_dc_derived_state(id);
        } else {
            let path = self.tabs[idx].meta.path.clone();
            let fmt = self.tabs[idx]
                .meta
                .data_code_format
                .unwrap_or(DataCodeFormat::PlainText);
            if let Some(entry) = self.tabs.get_mut(idx) {
                entry.data_code_loading = true;
                entry.error = None;
            }
            self.dc_scheduler.schedule_load(id, path, fmt);
        }
        self.sync_video_host_layout();
    }

    fn refresh_dc_derived_state(&mut self, id: TabId) {
        let Some(data) = self.dc_cache.get(&id).cloned() else {
            self.dc_flat_tree.clear();
            self.dc_table_indices.clear();
            self.dc_highlights.clear();
            return;
        };
        let Some(entry) = self.tabs.iter().find(|t| t.meta.id == id) else {
            return;
        };
        let Some(ds) = entry.meta.data_code_state() else {
            return;
        };

        if let Some(tree) = data.tree.as_ref() {
            self.dc_flat_tree = flatten_visible_tree(tree, &ds.expanded_tree_paths);
        } else {
            self.dc_flat_tree.clear();
        }

        if !data.sheets.is_empty() {
            let sheet = resolve_active_sheet(&data, ds.selected_sheet_or_table.as_deref());
            if data.format.is_sqlite() {
                self.dc_table_indices = (0..sheet.rows.len()).collect();
            } else {
                let mut indices = sort_table_indices(
                    sheet,
                    ds.sort_col.unwrap_or(0),
                    ds.sort_dir,
                );
                if !ds.filter_query.trim().is_empty() {
                    let allowed: HashSet<usize> =
                        filter_table_indices(sheet, &ds.filter_query)
                            .into_iter()
                            .collect();
                    indices.retain(|i| allowed.contains(i));
                }
                self.dc_table_indices = indices;
            }
        } else {
            self.dc_table_indices.clear();
        }

        self.refresh_dc_visible_highlights(id);
    }

    fn refresh_dc_visible_highlights(&mut self, id: TabId) {
        let Some(data) = self.dc_cache.get(&id) else {
            self.dc_highlights.clear();
            self.dc_md_highlights.clear();
            return;
        };
        let Some(ds) = self
            .tabs
            .iter()
            .find(|t| t.meta.id == id)
            .and_then(|t| t.meta.data_code_state())
        else {
            return;
        };

        // Highlight Markdown fenced code blocks lazily (capped cleanly at 200 lines/block, 600 total)
        if ds.view_mode == DataCodeViewMode::Primary && data.format.is_markdown() {
            if self.dc_md_highlights.is_empty() {
                if let Some(md) = data.markdown.as_ref() {
                    let mut total_hl = 0usize;
                    for (b_idx, block) in md.blocks.iter().enumerate() {
                        if total_hl >= 600 {
                            break;
                        }
                        if let viewer_core::MdBlock::CodeBlock { lang, code } = block {
                            let fmt = resolve_md_code_format(lang.as_deref());
                            if fmt == DataCodeFormat::PlainText {
                                continue;
                            }
                            let doc_key = format!("dc_md_{}_{}_{:?}", id.0, b_idx, fmt);
                            for (l_idx, line) in code.lines().enumerate().take(200) {
                                if total_hl >= 600 {
                                    break;
                                }
                                let tokens = self
                                    .dc_highlighter
                                    .highlight_line(&doc_key, fmt, l_idx, line);
                                self.dc_md_highlights.insert((b_idx, l_idx), tokens);
                                total_hl += 1;
                            }
                        }
                    }
                }
            }
            return;
        }

        let should_highlight = ds.view_mode == DataCodeViewMode::Raw
            || (ds.view_mode == DataCodeViewMode::Schema && data.format.is_sqlite())
            || (ds.view_mode == DataCodeViewMode::Primary
                && !data.format.is_markdown()
                && data.format != DataCodeFormat::Rtf
                && !(data.format.is_tree_format() && data.tree.is_some())
                && !(data.format.is_tabular() && !data.sheets.is_empty()));
        if !should_highlight || data.line_starts.is_empty() {
            return;
        }

        let hl_format = if ds.view_mode == DataCodeViewMode::Schema && data.format.is_sqlite() {
            DataCodeFormat::Code(viewer_core::CodeLang::Sql)
        } else {
            data.format
        };

        let line_h = data_code_line_height(ds.font_scale);
        let vp_h = self.dc_viewport_h.max(self.canvas_viewport_size().1);
        let (start, end) =
            visible_fixed_row_range(data.line_starts.len(), line_h, self.dc_scroll_y, vp_h, 10);
        let doc_key = format!("dc_{}_{:?}", id.0, hl_format);

        for line_idx in start..end {
            if !self.dc_highlights.contains_key(&line_idx) {
                let raw = line_slice(&data.text, &data.line_starts, line_idx);
                let tokens = self
                    .dc_highlighter
                    .highlight_line(&doc_key, hl_format, line_idx, raw);
                self.dc_highlights.insert(line_idx, tokens);
            }
        }
        // Keep active rendered highlight map bounded strictly to nearby lines
        if self.dc_highlights.len() > 512 {
            self.dc_highlights
                .retain(|&idx, _| idx >= start.saturating_sub(128) && idx <= end.saturating_add(128));
        }
    }

    fn with_active_model3d_mut(&mut self, f: impl FnOnce(&mut Model3DTabState)) -> Option<TabId> {
        let idx = self.active_index()?;
        if !self.tabs[idx].is_model3d() {
            return None;
        }
        let id = self.tabs[idx].meta.id;
        let ms = self.tabs[idx].meta.model3d_state_mut();
        f(ms);
        Some(id)
    }

    fn light_preset_key(preset: StudioLightPreset) -> u8 {
        match preset {
            StudioLightPreset::StudioSoftbox => 0,
            StudioLightPreset::WarmSunset => 1,
            StudioLightPreset::NeutralLab => 2,
        }
    }

    fn active_m3d_ibl(&self, id: TabId) -> (u64, Arc<IblEnvironment>) {
        if let Some((ibl_id, env)) = self.m3d_ibls.get(&id) {
            return (*ibl_id, Arc::clone(env));
        }
        let preset = self
            .m3d_studio
            .get(&id)
            .map(|s| s.light_preset)
            .unwrap_or(StudioLightPreset::StudioSoftbox);
        if let Some((ibl_id, env)) = self.m3d_default_ibls.get(&Self::light_preset_key(preset)) {
            return (*ibl_id, Arc::clone(env));
        }
        let (fb_id, fb_env) = self
            .m3d_fallback_ibl
            .get_or_init(|| (0, Arc::new(build_procedural_ibl(StudioLightPreset::StudioSoftbox))));
        (*fb_id, Arc::clone(fb_env))
    }

    fn ensure_m3d_default_ibl(&mut self, preset: StudioLightPreset) -> (u64, Arc<IblEnvironment>) {
        let key = Self::light_preset_key(preset);
        if let Some((id, env)) = self.m3d_default_ibls.get(&key) {
            return (*id, Arc::clone(env));
        }
        let id = self.m3d_next_ibl_id;
        self.m3d_next_ibl_id = self.m3d_next_ibl_id.wrapping_add(1).max(1);
        let env = Arc::new(build_procedural_ibl(preset));
        self.m3d_default_ibls.insert(key, (id, Arc::clone(&env)));
        (id, env)
    }

    fn load_hdri_for_active_model3d(&mut self, path: PathBuf) {
        let Some(id) = self.active_tab else {
            return;
        };
        if !self.active_entry().is_some_and(TabEntry::is_model3d) {
            return;
        }
        self.m3d_studio.entry(id).or_default().hdri_loading = true;
        let tx = self.m3d_ibl_tx.clone();
        rayon::spawn(move || {
            let res = build_ibl_from_hdri_path(&path).map_err(|e| e.to_string());
            let _ = tx.send((id, res));
        });
    }

    fn activate_model3d_tab(&mut self, id: TabId) {
        let Some(idx) = self.tabs.iter().position(|t| t.meta.id == id) else {
            return;
        };
        if !self.tabs[idx].is_model3d() {
            return;
        }
        self.m3d_last_frame = None;
        self.m3d_studio.entry(id).or_default();
        if !self.m3d_scenes.contains_key(&id) {
            let path = self.tabs[idx].meta.path.clone();
            let fmt = self.tabs[idx]
                .meta
                .model3d_format
                .unwrap_or(Model3DFormat::Glb);
            if let Some(entry) = self.tabs.get_mut(idx) {
                entry.model3d_loading = true;
                entry.model3d_needs_backend = None;
                entry.error = None;
            }
            let now = Instant::now();
            self.m3d_loading_started.insert(id, now);
            self.m3d_loading_now = now;
            let req_id = self.m3d_scheduler.schedule_load(id, path, fmt);
            self.m3d_active_req_id.insert(id, req_id);
        }
        self.sync_video_host_layout();
    }

    fn handle_global_find(&mut self) -> Task<Message> {
        let Some(entry) = self.active_entry() else {
            return Task::none();
        };
        if entry.is_new_tab {
            return Task::none();
        }
        let target = resolve_global_find_target(entry.meta.container_kind);
        self.inspector_open = true;
        self.sync_video_host_layout();
        match target {
            GlobalFindTarget::ImageMetadata => text_input::focus(image_metadata_search_input_id()),
            GlobalFindTarget::VideoChapters => {
                self.video_drawer_tab = VideoDrawerTab::Chapters;
                text_input::focus(jump_to_time_input_id())
            }
            GlobalFindTarget::AudioTags => {
                self.audio_drawer_tab = AudioDrawerTab::InfoTags;
                text_input::focus(audio_tag_search_input_id())
            }
            GlobalFindTarget::DocumentSearch => {
                let _ = self.with_active_document_mut(|d| {
                    d.drawer_tab = DocumentDrawerTab::SearchInfo;
                });
                text_input::focus(doc_search_input_id())
            }
            GlobalFindTarget::DataCodeSearch => {
                let _ = self.with_active_data_code_mut(|d| {
                    d.drawer_tab = DataCodeDrawerTab::Search;
                });
                text_input::focus(data_code_search_input_id())
            }
            GlobalFindTarget::Model3DScene => {
                let _ = self.with_active_model3d_mut(|m| {
                    m.drawer_tab = Model3DDrawerTab::Scene;
                });
                text_input::focus(model3d_scene_search_input_id())
            }
            GlobalFindTarget::ArchiveSearch => {
                let _ = self.with_active_archive_mut(|a| {
                    a.drawer_tab = ArchiveDrawerTab::Summary;
                });
                text_input::focus(archive_search_input_id())
            }
            GlobalFindTarget::FontGlyphSearch => {
                let _ = self.with_active_font_mut(|f| {
                    f.drawer_tab = FontDrawerTab::Glyph;
                });
                text_input::focus(font_glyph_search_input_id())
            }
            GlobalFindTarget::PhotometricSearch => {
                let _ = self.with_active_photometric_mut(|p| {
                    p.drawer_tab = PhotometricDrawerTab::Table;
                });
                text_input::focus(photometric_search_input_id())
            }
        }
    }

    fn with_active_font_mut(&mut self, f: impl FnOnce(&mut FontTabState)) -> Option<TabId> {
        let idx = self.active_index()?;
        if !self.tabs[idx].is_font() {
            return None;
        }
        let id = self.tabs[idx].meta.id;
        let fstate = self.tabs[idx].meta.font_state_mut();
        f(fstate);
        Some(id)
    }

    fn with_active_photometric_mut(
        &mut self,
        f: impl FnOnce(&mut PhotometricTabState),
    ) -> Option<TabId> {
        let idx = self.active_index()?;
        if !self.tabs[idx].is_photometric() {
            return None;
        }
        let id = self.tabs[idx].meta.id;
        let pstate = self.tabs[idx].meta.photometric_state_mut();
        f(pstate);
        Some(id)
    }

    fn activate_font_tab(&mut self, id: TabId) {
        let Some(idx) = self.tabs.iter().position(|t| t.meta.id == id) else {
            return;
        };
        if !self.tabs[idx].is_font() {
            return;
        }
        let path = self.tabs[idx].meta.path.clone();
        let should_load = self.tabs[idx]
            .meta
            .font_state()
            .is_none_or(|f| f.doc.is_none() && !f.is_loading && f.error_message.is_none());
        if should_load {
            let rev = {
                let fstate = self.tabs[idx].meta.font_state_mut();
                fstate.revision = fstate.revision.wrapping_add(1);
                fstate.is_loading = true;
                fstate.error_message = None;
                fstate.revision
            };
            self.font_scheduler.schedule_load(id, rev, path);
        }
        self.sync_video_host_layout();
    }

    fn refresh_active_font_outline(&mut self) {
        let _ = self.with_active_font_mut(|f| {
            let Some(doc) = f.doc.as_ref() else {
                f.selected_outline = None;
                return;
            };
            let upm = doc
                .face(f.active_face_index)
                .map(|fc| fc.metrics.units_per_em.max(1) as f32)
                .unwrap_or(1000.0);
            f.selected_outline = extract_glyph_outline(
                doc,
                f.active_face_index,
                f.selected_glyph_id,
                upm,
                &f.axis_values,
            );
        });
    }

    fn activate_photometric_tab(&mut self, id: TabId) {
        let Some(idx) = self.tabs.iter().position(|t| t.meta.id == id) else {
            return;
        };
        if !self.tabs[idx].is_photometric() {
            return;
        }
        let path = self.tabs[idx].meta.path.clone();
        let sz = std::fs::metadata(&path).ok().map(|m| m.len());
        if let Some(bytes) = sz {
            self.photometric_file_sizes.insert(id, bytes);
        }
        let should_load = self.tabs[idx]
            .meta
            .photometric_state()
            .is_none_or(|p| p.doc.is_none() && !p.is_loading && p.error_message.is_none());
        if should_load {
            let rev = {
                let pstate = self.tabs[idx].meta.photometric_state_mut();
                pstate.revision = pstate.revision.wrapping_add(1);
                pstate.is_loading = true;
                pstate.error_message = None;
                pstate.revision
            };
            self.photometric_scheduler.schedule_load(id, rev, path);
        }
        self.sync_video_host_layout();
    }

    fn schedule_active_wall_wash(&mut self) {
        let Some(tab_id) = self.active_tab else {
            return;
        };
        let Some(tab) = self.tabs.iter().find(|t| t.meta.id == tab_id) else {
            return;
        };
        if !tab.is_photometric() {
            return;
        }
        let Some(pstate) = tab.meta.photometric_state() else {
            return;
        };
        let Some(doc) = pstate.doc.clone() else {
            return;
        };
        self.photometric_scheduler.schedule_wall_wash(
            tab_id,
            pstate.revision,
            doc,
            420,
            420,
            pstate.wall_dist_m,
            pstate.mount_height_m,
            pstate.exposure,
            pstate.kelvin_cct,
        );
    }

    fn with_active_archive_mut(&mut self, f: impl FnOnce(&mut ArchiveTabState)) -> Option<TabId> {
        let idx = self.active_index()?;
        if !self.tabs[idx].is_archive() {
            return None;
        }
        let id = self.tabs[idx].meta.id;
        let astate = self.tabs[idx].meta.archive_state_mut();
        f(astate);
        Some(id)
    }

    fn zeroize_password_draft(&mut self, tab_id: TabId) {
        if let Some(mut pw) = self.archive_password_inputs.remove(&tab_id) {
            // SAFETY: Zero owned UTF-8 draft bytes before deallocation.
            let bytes = unsafe { pw.as_bytes_mut() };
            for b in bytes.iter_mut() {
                unsafe { std::ptr::write_volatile(b, 0) };
            }
            std::sync::atomic::compiler_fence(Ordering::SeqCst);
        }
    }

    fn archive_action_flags(astate: &ArchiveTabState) -> (bool, bool, bool, bool) {
        let has_index = astate.index.is_some();
        let can_up = has_index && !astate.flat_mode && !astate.current_dir.is_empty();
        let can_peek = has_index
            && !astate.is_peeking
            && astate.selected_ids.len() <= 1
            && astate
                .active_entry()
                .is_some_and(|e| !e.is_dir && !e.is_link && !e.is_unsafe_path);
        let can_extract_selected = has_index && !astate.is_extracting && !astate.selected_ids.is_empty();
        let can_extract_all = has_index && !astate.is_extracting;
        (can_up, can_peek, can_extract_selected, can_extract_all)
    }

    fn activate_archive_tab(&mut self, id: TabId) {
        let Some(idx) = self.tabs.iter().position(|t| t.meta.id == id) else {
            return;
        };
        if !self.tabs[idx].is_archive() {
            return;
        }
        let should_list = self.tabs[idx]
            .meta
            .archive_state()
            .is_none_or(|a| a.index.is_none() && !a.is_loading && !a.is_unlocking && !a.password_required);
        if should_list {
            self.schedule_archive_list(id, false);
        }
        self.sync_video_host_layout();
    }

    fn schedule_archive_list(&mut self, tab_id: TabId, is_unlock: bool) {
        let Some(idx) = self.tabs.iter().position(|t| t.meta.id == tab_id) else {
            return;
        };
        if !self.tabs[idx].is_archive() {
            return;
        }
        let path = self.tabs[idx].meta.path.clone();
        let fmt = self.tabs[idx]
            .meta
            .archive_format
            .unwrap_or(ArchiveFormat::Zip);
        let source_size = std::fs::metadata(&path).ok().map(|m| m.len());
        let (rev, pw) = {
            let a = self.tabs[idx].meta.archive_state_mut();
            a.revision = a.revision.wrapping_add(1);
            a.source_size = source_size;
            a.is_loading = !is_unlock;
            a.is_unlocking = is_unlock;
            a.error_message = None;
            a.status_code = None;
            a.backend_missing = false;
            a.password_wrong = false;
            if !is_unlock {
                a.password_required = false;
            }
            (a.revision, a.password().map(str::to_string))
        };
        let now = Instant::now();
        self.archive_loading_started.insert(tab_id, now);
        self.archive_busy_now = now;
        let gen = self
            .archive_scheduler
            .schedule_list(tab_id, rev, path, fmt, pw);
        self.archive_pending_revisions
            .insert((tab_id, ArchiveOp::List), (rev, gen));
    }

    fn schedule_archive_query(&mut self, tab_id: TabId) {
        let Some(entry) = self.tabs.iter().find(|t| t.meta.id == tab_id) else {
            return;
        };
        let Some(a) = entry.meta.archive_state() else {
            return;
        };
        let Some(index) = a.index.clone() else {
            return;
        };
        let rev = a.revision;
        let cur_dir = a.current_dir.clone();
        let flat = a.flat_mode;
        let query = a.search_query.clone();
        let sort_key = a.sort_key;
        let sort_asc = a.sort_ascending;
        let gen = self.archive_scheduler.schedule_query(
            tab_id, rev, index, cur_dir, flat, query, sort_key, sort_asc,
        );
        self.archive_pending_revisions
            .insert((tab_id, ArchiveOp::Query), (rev, gen));
    }

    fn is_archive_event_current(
        &self,
        tab_id: TabId,
        op: ArchiveOp,
        revision: u64,
        generation: u64,
    ) -> bool {
        let expected = self.archive_pending_revisions.get(&(tab_id, op)).copied();
        expected == Some((revision, generation))
    }

    fn apply_archive_error(a: &mut ArchiveTabState, err: ViewerError) {
        match err {
            ViewerError::PasswordRequired => {
                a.password_required = true;
                a.password_wrong = false;
                a.error_message = None;
                a.status_code = None;
            }
            ViewerError::WrongPassword => {
                a.password_required = true;
                a.password_wrong = true;
                a.clear_password();
                a.error_message = None;
                a.status_code = None;
            }
            ViewerError::NeedsOptionalBackend(_) => {
                a.backend_missing = true;
                a.backend_banner_dismissed = false;
                a.error_message = Some(err.to_string());
                a.status_code = None;
            }
            ViewerError::MissingVolume(vol) => {
                a.status_code = Some(ArchiveStatusCode::MissingVolume(vol.clone()));
                a.error_message = Some(vol);
            }
            ViewerError::SourceChanged(msg) => {
                a.status_code = Some(ArchiveStatusCode::SourceChanged);
                a.error_message = Some(msg);
            }
            ViewerError::UnsupportedCodec(codec) => {
                a.status_code = Some(ArchiveStatusCode::UnsupportedCodec(codec.clone()));
                a.error_message = Some(codec);
            }
            ViewerError::UnsafeArchivePath(msg) => {
                a.status_code = Some(ArchiveStatusCode::UnsafePath);
                a.error_message = Some(msg);
            }
            ViewerError::CorruptArchive(msg) => {
                a.status_code = Some(ArchiveStatusCode::Corrupt);
                a.error_message = Some(msg);
            }
            ViewerError::LimitExceeded(msg) => {
                a.status_code = Some(ArchiveStatusCode::PeekTooLarge(ArchiveLimits::default().peek_max_bytes));
                a.error_message = Some(msg);
            }
            ViewerError::Cancelled => {
                a.status_code = Some(ArchiveStatusCode::Cancelled);
                a.error_message = None;
            }
            other => {
                let s = other.to_string();
                a.status_code = Some(ArchiveStatusCode::LoadFailed(s.clone()));
                a.error_message = Some(s);
            }
        }
    }

    fn trigger_archive_peek(&mut self, tab_id: TabId, entry_id: u32) {
        let limits = ArchiveLimits::default();
        let existing_id = {
            let Some(tab) = self.tabs.iter().find(|t| t.meta.id == tab_id) else {
                return;
            };
            let Some(a) = tab.meta.archive_state() else {
                return;
            };
            let Some(fp) = a.source_fingerprint else {
                return;
            };
            let Some(index) = a.index.as_ref() else {
                return;
            };
            let Some(member) = index.get_entry(entry_id) else {
                return;
            };
            if member.is_dir || member.is_link || member.is_unsafe_path {
                return;
            }
            let existing_key =
                viewer_core::PeekKey::new(&tab.meta.path, fp, a.lineage.clone(), member.ordinal);
            find_existing_peek_tab(&self.tabs, &existing_key)
        };
        if let Some(eid) = existing_id {
            self.select_tab(eid);
            return;
        }

        let Some(tab) = self.tabs.iter_mut().find(|t| t.meta.id == tab_id) else {
            return;
        };
        let path = tab.meta.path.clone();
        let archive_label = tab.meta.title.clone();
        let fmt = tab.meta.archive_format.unwrap_or(ArchiveFormat::Zip);
        let a = tab.meta.archive_state_mut();
        let Some(fp) = a.source_fingerprint else {
            return;
        };
        let Some(index) = a.index.as_ref() else {
            return;
        };
        let Some(member) = index.get_entry(entry_id) else {
            return;
        };
        let child_is_archive = member.inferred_container == Some(ContainerKind::Archive)
            || ArchiveFormat::from_path(Path::new(&member.name)).is_some();
        let next_depth = a.nested_depth.saturating_add(1);
        if child_is_archive && a.nested_depth >= limits.max_nested_depth {
            a.status_code = Some(ArchiveStatusCode::NestedLimit);
            return;
        }
        if member
            .uncompressed_size
            .is_some_and(|sz| sz > limits.peek_max_bytes)
        {
            a.status_code = Some(ArchiveStatusCode::PeekTooLarge(limits.peek_max_bytes));
            return;
        }

        let rev = a.revision;
        let lineage = a.lineage.clone();
        let encrypted_source = member.encrypted || a.has_password();
        let pw = a.password().map(str::to_string);
        a.is_peeking = true;
        a.status_code = None;
        let gen = self.archive_scheduler.schedule_peek(
            tab_id,
            rev,
            path,
            fmt,
            fp,
            lineage,
            next_depth,
            member.ordinal,
            member.path,
            member.name,
            archive_label,
            member.uncompressed_size,
            encrypted_source,
            pw,
            limits,
        );
        self.archive_pending_revisions
            .insert((tab_id, ArchiveOp::Peek), (rev, gen));
    }

    fn open_peeked_member(&mut self, lease: PeekLease) {
        // Deduplicate: pressing the same unchanged member twice focuses the existing tab.
        if let Some(existing_id) = find_existing_peek_tab(&self.tabs, &lease.key) {
            self.select_tab(existing_id);
            return;
        }

        let sniff = if lease.path.is_file() {
            sniff_file(&lease.path).ok()
        } else {
            None
        };
        let id = self.alloc_tab_id();
        let entry = TabEntry::new_media_with_peek(id, Arc::new(lease), sniff);
        // Never record peeked temp paths in Recents!
        self.tabs.push(entry);
        self.select_tab(id);
    }

    fn trigger_archive_extract(
        &mut self,
        tab_id: TabId,
        selected_ids: Option<Vec<u32>>,
    ) {
        let Some(dest_dir) = rfd::FileDialog::new().pick_folder() else {
            return;
        };
        let Some(tab) = self.tabs.iter_mut().find(|t| t.meta.id == tab_id) else {
            return;
        };
        let path = tab.meta.path.clone();
        let fmt = tab.meta.archive_format.unwrap_or(ArchiveFormat::Zip);
        let a = tab.meta.archive_state_mut();
        let Some(fp) = a.source_fingerprint else {
            return;
        };
        let Some(index) = a.index.as_ref() else {
            return;
        };
        let (sel_ordinals, sel_paths) = if let Some(ids) = selected_ids {
            let mut ords = HashSet::new();
            let mut paths = Vec::new();
            for id in ids {
                if index.is_dir(id) {
                    let prefix = index.path_of(id);
                    for child_id in index.collect_file_ids_under(prefix) {
                        if !index.is_unsafe(child_id) {
                            ords.insert(index.ordinal_of(child_id));
                            paths.push(index.path_of(child_id).to_string());
                        }
                    }
                } else if !index.is_unsafe(id) {
                    ords.insert(index.ordinal_of(id));
                    paths.push(index.path_of(id).to_string());
                }
            }
            if ords.is_empty() {
                a.status_code = Some(ArchiveStatusCode::UnsafePath);
                return;
            }
            let total = ords.len();
            a.extract_total = total;
            (Some(ords), Some(paths))
        } else {
            a.extract_total = index.stats().file_count;
            (None, None)
        };
        a.extract_done = 0;
        a.is_extracting = true;
        a.last_extract_summary = None;
        a.status_code = None;
        self.archive_cancelling_extract.remove(&tab_id);
        let rev = a.revision;
        let pw = a.password().map(str::to_string);
        let gen = self.archive_scheduler.schedule_extract(
            tab_id,
            rev,
            path,
            fmt,
            fp,
            dest_dir,
            sel_ordinals,
            sel_paths,
            pw,
            ArchiveLimits::default(),
        );
        self.archive_pending_revisions
            .insert((tab_id, ArchiveOp::Extract), (rev, gen));
    }

    fn move_archive_selection(&mut self, tab_id: TabId, delta: isize, jump_end: Option<bool>) -> Task<Message> {
        let Some(tab) = self.tabs.iter_mut().find(|t| t.meta.id == tab_id) else {
            return Task::none();
        };
        let a = tab.meta.archive_state_mut();
        let len = a.visible_ids.len();
        if len == 0 {
            return Task::none();
        }
        let cur_pos = a
            .active_entry_id
            .and_then(|aid| a.visible_ids.iter().position(|&id| id == aid))
            .unwrap_or(0);
        let next_pos = match jump_end {
            Some(false) => 0,
            Some(true) => len - 1,
            None => (cur_pos as isize + delta).clamp(0, (len - 1) as isize) as usize,
        };
        let next_id = a.visible_ids[next_pos];
        a.active_entry_id = Some(next_id);
        a.scroll_anchor_id = Some(next_id);
        a.selected_ids.clear();
        a.selected_ids.insert(next_id);
        self.archive_selection_anchor.insert(tab_id, next_id);

        let seg_start = if len > ARCHIVE_VIRTUAL_WINDOW_MAX_ROWS {
            let cur_seg = self.archive_segment_start.get(&tab_id).copied().unwrap_or(0);
            if next_pos < cur_seg || next_pos >= cur_seg + ARCHIVE_VIRTUAL_WINDOW_MAX_ROWS {
                let target = next_pos
                    .saturating_sub(ARCHIVE_VIRTUAL_WINDOW_MAX_ROWS / 2)
                    .min(len.saturating_sub(ARCHIVE_VIRTUAL_WINDOW_MAX_ROWS));
                self.archive_segment_start.insert(tab_id, target);
                target
            } else {
                cur_seg
            }
        } else {
            self.archive_segment_start.remove(&tab_id);
            0
        };
        let local_pos = next_pos.saturating_sub(seg_start);
        let target_y = (local_pos as f32) * ARCHIVE_ROW_HEIGHT;
        let vp_h = self.archive_list_vp_h.max(180.0);
        if target_y < a.scroll_offset_y || target_y + ARCHIVE_ROW_HEIGHT > a.scroll_offset_y + vp_h {
            let centered = (target_y - vp_h * 0.4).max(0.0);
            a.scroll_offset_y = centered;
            return scrollable::scroll_to(
                archive_scroll_id(tab_id),
                scrollable::AbsoluteOffset { x: 0.0, y: centered },
            );
        }
        Task::none()
    }

    fn active_doc_effective_zoom(&self, dstate: &DocumentTabState) -> f32 {
        let (pw, ph) = dstate
            .page_sizes_pt
            .get(dstate.current_page)
            .copied()
            .unwrap_or((612.0, 792.0));
        let (vw, vh) = self.canvas_viewport_size();
        compute_doc_effective_zoom(
            dstate.zoom_mode,
            dstate.zoom,
            pw,
            ph,
            vw,
            vh,
            dstate.layout_mode,
            dstate.rotation_deg,
        )
    }

    fn rebuild_active_doc_thumbs(&mut self, id: TabId) {
        self.doc_active_thumbs.clear();
        for (&(tid, page_idx), handle) in &self.doc_thumb_handles {
            if tid == id {
                self.doc_active_thumbs.insert(page_idx, handle.clone());
            }
        }
    }

    fn ensure_doc_page_offsets(&mut self, id: TabId) {
        let Some(entry) = self.tabs.iter().find(|t| t.meta.id == id) else {
            return;
        };
        if !entry.is_document() {
            return;
        }
        let Some(ds) = entry.meta.document_state() else {
            return;
        };
        if ds.format.is_office() || ds.page_count == 0 {
            self.doc_page_offsets.clear();
            self.doc_offsets_key = (id, 0, 0, 0);
            self.doc_visible_range = (0, 0);
            return;
        }
        let eff_zoom = self.active_doc_effective_zoom(ds);
        let key = (id, ds.page_count, eff_zoom.to_bits(), ds.rotation_deg);
        if self.doc_offsets_key != key || self.doc_page_offsets.len() != ds.page_count + 1 {
            self.doc_page_offsets = build_doc_page_offsets(
                &ds.page_sizes_pt,
                ds.page_count,
                eff_zoom,
                ds.rotation_deg,
                DOC_PAGE_SLOT_EXTRA_H,
                DOC_CONTINUOUS_PAD_TOP,
            );
            self.doc_offsets_key = key;
        }
        let vp_h = self.doc_viewport_h.max(self.canvas_viewport_size().1);
        let (first_vis, last_vis, _) =
            visible_page_range_from_scroll(&self.doc_page_offsets, self.doc_scroll_y, vp_h);
        self.doc_visible_range = (first_vis, last_vis);
    }

    fn scroll_doc_to_page(&mut self, id: TabId, page_idx: usize) -> Task<Message> {
        self.ensure_doc_page_offsets(id);
        let is_continuous = self
            .tabs
            .iter()
            .find(|t| t.meta.id == id)
            .and_then(|t| t.meta.document_state())
            .is_some_and(|d| !d.format.is_office() && d.layout_mode == DocumentLayoutMode::Continuous);
        let target_y = if page_idx < self.doc_page_offsets.len() {
            self.doc_page_offsets[page_idx]
        } else {
            0.0
        };
        if is_continuous {
            self.doc_scroll_y = target_y;
            let vp_h = self.doc_viewport_h.max(self.canvas_viewport_size().1);
            let (first_vis, last_vis, _) =
                visible_page_range_from_scroll(&self.doc_page_offsets, self.doc_scroll_y, vp_h);
            self.doc_visible_range = (first_vis, last_vis);
        }
        self.schedule_visible_doc_pages(id);
        if is_continuous {
            scrollable::scroll_to(
                doc_scroll_id(id),
                scrollable::AbsoluteOffset {
                    x: 0.0,
                    y: target_y,
                },
            )
        } else {
            Task::none()
        }
    }

    fn activate_document_tab(&mut self, id: TabId) {
        let Some(idx) = self.tabs.iter().position(|t| t.meta.id == id) else {
            return;
        };
        if !self.tabs[idx].is_document() {
            return;
        }

        self.doc_password_input.clear();
        self.doc_password_error = None;
        self.doc_collapsed_outline.clear();
        self.doc_expanded_slide_notes.clear();
        self.doc_scroll_y = 0.0;
        self.doc_offsets_key = (TabId(0), 0, 0, 0);
        self.rebuild_active_doc_thumbs(id);

        let (already_probed, cur_page, path, format, password) = {
            let entry = &self.tabs[idx];
            let ds = entry.meta.document_state();
            let cur = ds.map(|d| d.current_page).unwrap_or(0);
            let fmt = entry
                .meta
                .document_format
                .or_else(|| ds.map(|d| d.format))
                .unwrap_or(viewer_core::DocumentFormat::Pdf);
            let pwd = ds.and_then(|d| d.password.clone());
            (entry.doc_probed, cur, entry.meta.path.clone(), fmt, pwd)
        };
        self.doc_page_input = (cur_page + 1).to_string();
        self.doc_visible_range = (cur_page, cur_page);

        if !already_probed {
            if let Some(entry) = self.tabs.get_mut(idx) {
                entry.doc_loading = true;
                entry.error = None;
                entry.doc_needs_backend = None;
            }
            self.doc_scheduler
                .schedule_probe(id, path, format, self.mutool_path.clone(), password);
        } else {
            self.ensure_doc_page_offsets(id);
            if let Some(&y) = self.doc_page_offsets.get(cur_page) {
                self.doc_scroll_y = y;
                let vp_h = self.doc_viewport_h.max(self.canvas_viewport_size().1);
                let (first_vis, last_vis, _) =
                    visible_page_range_from_scroll(&self.doc_page_offsets, self.doc_scroll_y, vp_h);
                self.doc_visible_range = (first_vis, last_vis);
            }
            self.schedule_visible_doc_pages(id);
        }
        self.sync_video_host_layout();
    }

    fn schedule_visible_doc_pages(&mut self, id: TabId) {
        self.ensure_doc_page_offsets(id);

        let Some(idx) = self.tabs.iter().position(|t| t.meta.id == id) else {
            return;
        };
        if !self.tabs[idx].is_document() {
            return;
        }

        let (path, format, page_count, cur, layout, cover, rtl, rtheme, rot, password, eff_zoom, drawer_tab, pwd_req) = {
            let entry = &self.tabs[idx];
            let Some(ds) = entry.meta.document_state() else {
                return;
            };
            if ds.format.is_office() || ds.page_count == 0 || ds.password_required {
                return;
            }
            let z = self.active_doc_effective_zoom(ds);
            (
                entry.meta.path.clone(),
                ds.format,
                ds.page_count,
                ds.current_page,
                ds.layout_mode,
                ds.cover_page_offset,
                ds.rtl_reading,
                ds.reading_theme,
                ds.rotation_deg,
                ds.password.clone(),
                z,
                ds.drawer_tab,
                ds.password_required,
            )
        };
        if pwd_req || page_count == 0 {
            return;
        }

        let dpi_bucket = quantize_doc_dpi(eff_zoom, self.scale_factor);
        let invert = rtheme == DocumentReadingTheme::Dark;
        let is_sepia = rtheme == DocumentReadingTheme::Sepia;

        // Determine visible pages FIRST, then +/-2 prefetch pages so PDFium streams visible pages first!
        let mut target_pages: Vec<usize> = Vec::new();
        match layout {
            DocumentLayoutMode::Single => {
                target_pages.push(cur);
                if cur + 1 < page_count {
                    target_pages.push(cur + 1);
                }
                if cur > 0 {
                    target_pages.push(cur - 1);
                }
            }
            DocumentLayoutMode::Spread => {
                let pairs = compute_spread_pairs(page_count, cover, rtl);
                let pos = pairs
                    .iter()
                    .position(|(l, r)| *l == Some(cur) || *r == Some(cur))
                    .unwrap_or(0);
                for spread_idx in [pos, pos + 1, pos.saturating_sub(1)] {
                    if let Some(&(l, r)) = pairs.get(spread_idx) {
                        if let Some(p) = l {
                            if !target_pages.contains(&p) {
                                target_pages.push(p);
                            }
                        }
                        if let Some(p) = r {
                            if !target_pages.contains(&p) {
                                target_pages.push(p);
                            }
                        }
                    }
                }
            }
            DocumentLayoutMode::Continuous => {
                let (first_vis, last_vis) = self.doc_visible_range;
                let first_vis = first_vis.min(page_count - 1);
                let last_vis = last_vis.min(page_count - 1).max(first_vis);
                for p in first_vis..=last_vis {
                    target_pages.push(p);
                }
                let after_end = (last_vis + 2).min(page_count - 1);
                for p in (last_vis + 1)..=after_end {
                    target_pages.push(p);
                }
                let before_start = first_vis.saturating_sub(2);
                for p in (before_start..first_vis).rev() {
                    target_pages.push(p);
                }
            }
        }

        let target_set: HashSet<usize> = target_pages.iter().copied().collect();
        let has_stale_pending = self.doc_pending_renders.iter().any(|k| {
            k.tab_id == id
                && (k.dpi_bucket != dpi_bucket
                    || k.invert != invert
                    || k.rotation_deg != rot
                    || !target_set.contains(&k.page_index))
        });
        if has_stale_pending {
            self.doc_scheduler.cancel_renders();
            self.doc_pending_renders.clear();
            self.doc_pending_thumbs.clear();
        }

        let mut batch_keys: Vec<DocPageKey> = Vec::new();
        for page_index in target_pages {
            let key = DocPageKey {
                tab_id: id,
                page_index,
                dpi_bucket,
                invert,
                rotation_deg: rot,
            };
            if let Some(cached) = self.doc_cache.get(&key) {
                let handle = self
                    .doc_page_handles
                    .entry(key)
                    .or_insert_with(|| build_doc_page_handle(&cached, is_sepia))
                    .clone();
                self.doc_fallback_handles
                    .insert((id, page_index), (invert, rot, handle));
            } else if self.doc_pending_renders.insert(key) {
                batch_keys.push(key);
            }
        }
        if !batch_keys.is_empty() {
            self.doc_scheduler.schedule_render_pages(
                batch_keys,
                path.clone(),
                format,
                false,
                self.mutool_path.clone(),
                password.clone(),
            );
        }

        // Lazy thumbnails when Pages drawer is visible (single batched dispatch)
        if self.inspector_open && drawer_tab == DocumentDrawerTab::Pages {
            let t_start = cur.saturating_sub(4);
            let t_end = (t_start + 12).min(page_count);
            let mut thumb_keys: Vec<DocPageKey> = Vec::new();
            for p_idx in t_start..t_end {
                if !self.doc_thumb_handles.contains_key(&(id, p_idx))
                    && self.doc_pending_thumbs.insert((id, p_idx))
                {
                    thumb_keys.push(DocPageKey {
                        tab_id: id,
                        page_index: p_idx,
                        dpi_bucket: 36,
                        invert: false,
                        rotation_deg: 0,
                    });
                }
            }
            if !thumb_keys.is_empty() {
                self.doc_scheduler.schedule_render_pages(
                    thumb_keys,
                    path,
                    format,
                    true,
                    self.mutool_path.clone(),
                    password,
                );
            }
        }
    }

    fn activate_video_tab(&mut self, id: TabId) {
        let Some(idx) = self.tabs.iter().position(|t| t.meta.id == id) else {
            return;
        };
        if !self.tabs[idx].is_video() {
            return;
        }

        if let Err(err) = self.ensure_video_host_and_engine() {
            if let Some(entry) = self.tabs.get_mut(idx) {
                entry.needs_libmpv = matches!(
                    &err,
                    ViewerError::NeedsOptionalBackend(b) if b == "libmpv"
                );
                entry.error = Some(err.to_string());
            }
            self.sync_video_host_layout();
            return;
        }

        // Force exact non-zero child HWND size & SW_SHOWNA BEFORE load_file on every video tab switch!
        let rect = self.desired_video_host_rect();
        if let Some(host) = self.video_host.as_mut() {
            host.force_rect_and_show(rect);
        }

        let Some(engine) = self.mpv_engine.as_ref() else {
            // Parent HWND not ready yet; ParentHwndResolved will call activate_video_tab
            return;
        };

        let path = self.tabs[idx].meta.path.clone();
        let vstate = self.tabs[idx]
            .meta
            .video_state()
            .cloned()
            .unwrap_or_default();

        match engine.load_file(&path, &vstate) {
            Ok(()) => {
                self.mpv_loaded_tab = Some(id);
                let info = engine.poll_media_info();
                if let Some(entry) = self.tabs.get_mut(idx) {
                    entry.error = None;
                    entry.needs_libmpv = false;
                    if info.width > 0 && info.height > 0 {
                        entry.dimensions = Some((info.width, info.height));
                    }
                    entry.video_info = Some(info);
                }
            }
            Err(err) => {
                if let Some(entry) = self.tabs.get_mut(idx) {
                    entry.error = Some(err.to_string());
                }
            }
        }
        self.sync_video_host_layout();
    }

    fn sync_video_host_layout(&mut self) {
        let (active_is_video, needs_libmpv, has_error) = match self.active_entry() {
            Some(e) => (e.is_video(), e.needs_libmpv, e.error.is_some()),
            None => (false, false, false),
        };

        let engine_ready = self.mpv_engine.is_some() && self.mpv_loaded_tab == self.active_tab;
        let visible = should_show_video_host(active_is_video, engine_ready, needs_libmpv, has_error);
        let rect = self.desired_video_host_rect();

        if let Some(host) = self.video_host.as_mut() {
            host.set_rect(rect);
            host.set_visible(visible);
        }
    }

    fn apply_native_menu_action(&mut self, action: NativeMenuAction) -> Task<Message> {
        match action {
            NativeMenuAction::TogglePause => self.update(Message::VideoTogglePause),
            NativeMenuAction::PrevTab => self.update(Message::CycleTab(-1)),
            NativeMenuAction::NextTab => self.update(Message::CycleTab(1)),
            NativeMenuAction::SetSpeed(spd) => self.update(Message::VideoSetSpeed(spd)),
            NativeMenuAction::SelectAudioTrack(tr) => {
                self.update(Message::VideoSelectAudioTrack(tr))
            }
            NativeMenuAction::SelectSubTrack(tr) => self.update(Message::VideoSelectSubTrack(tr)),
            NativeMenuAction::LoadExternalSub => self.update(Message::VideoLoadExternalSub),
            NativeMenuAction::SetAspect(mode) => self.update(Message::VideoSetAspect(mode)),
            NativeMenuAction::SetDeinterlace(mode) => {
                self.update(Message::VideoSetDeinterlace(mode))
            }
            NativeMenuAction::RotateCw => self.update(Message::VideoRotateCw),
            NativeMenuAction::FlipH => self.update(Message::VideoFlipH),
            NativeMenuAction::FlipV => self.update(Message::VideoFlipV),
            NativeMenuAction::TakeSnapshot => self.update(Message::VideoSnapshot),
            NativeMenuAction::AbSetA => {
                self.with_active_video_mut(|v, eng| {
                    v.ab_a = Some(v.position_sec);
                    if let Some(b) = v.ab_b {
                        if b > v.position_sec + 0.05 {
                            v.loop_mode = VideoLoopMode::Ab;
                        } else {
                            v.ab_b = None;
                        }
                    }
                    if let Some(e) = eng {
                        let _ = e.set_loop_mode(v.loop_mode, v.ab_a, v.ab_b);
                    }
                });
                Task::none()
            }
            NativeMenuAction::AbSetB => {
                self.with_active_video_mut(|v, eng| {
                    let b = v.position_sec;
                    if let Some(a) = v.ab_a {
                        if b > a + 0.05 {
                            v.ab_b = Some(b);
                        } else {
                            v.ab_a = Some(b);
                            v.ab_b = Some(a);
                        }
                        v.loop_mode = VideoLoopMode::Ab;
                    } else {
                        v.ab_a = Some(0.0);
                        v.ab_b = Some(b);
                        v.loop_mode = VideoLoopMode::Ab;
                    }
                    if let Some(e) = eng {
                        let _ = e.set_loop_mode(v.loop_mode, v.ab_a, v.ab_b);
                    }
                });
                Task::none()
            }
            NativeMenuAction::AbClear => {
                self.with_active_video_mut(|v, eng| {
                    v.ab_a = None;
                    v.ab_b = None;
                    if v.loop_mode == VideoLoopMode::Ab {
                        v.loop_mode = VideoLoopMode::Off;
                    }
                    if let Some(e) = eng {
                        let _ = e.set_loop_mode(v.loop_mode, v.ab_a, v.ab_b);
                    }
                });
                Task::none()
            }
            NativeMenuAction::OpenEffects => self.update(Message::VideoOpenEffectsDrawer),
            NativeMenuAction::ToggleInspector => self.update(Message::VideoOpenInspectorDrawer),
            NativeMenuAction::ToggleFullscreen => self.update(Message::ToggleFullscreenCanvas),
        }
    }

    fn load_external_subtitle_path(&mut self, sub_path: PathBuf) {
        let Some(entry) = self.active_entry_mut() else {
            return;
        };
        if !entry.is_video() {
            return;
        }
        let vstate = entry.meta.video_state_mut();
        if !vstate.external_subs.contains(&sub_path) {
            vstate.external_subs.push(sub_path.clone());
        }
        if let Some(engine) = self.mpv_engine.as_ref() {
            if engine.add_external_sub(&sub_path).is_ok() {
                let info = engine.poll_media_info();
                if let Some(entry) = self.active_entry_mut() {
                    entry.video_info = Some(info);
                }
                self.show_toast(self.i18n.t("video_sub_loaded").to_string());
            }
        }
    }

    fn with_active_video_mut(
        &mut self,
        f: impl FnOnce(&mut VideoTabState, Option<&MpvEngine>),
    ) {
        let Some(idx) = self.active_index() else {
            return;
        };
        if !self.tabs[idx].is_video() {
            return;
        }
        let engine = self.mpv_engine.as_ref();
        let vstate = self.tabs[idx].meta.video_state_mut();
        f(vstate, engine);
    }

    fn ensure_tab_visible_in_strip(&mut self, idx: usize) {
        let strip_avail = compute_tab_strip_available_width(self.window_size.0, self.tabs.len());
        let win = compute_visible_tab_window(
            self.tabs.len(),
            strip_avail,
            self.tab_scroll_offset,
            Some(idx),
        );
        self.tab_scroll_offset = win.start;
    }

    fn schedule_active_window(&mut self) {
        let Some(active_idx) = self.active_index() else {
            return;
        };
        if self.tabs[active_idx].is_new_tab {
            return;
        }

        let image_metas: Vec<TabMeta> = self
            .tabs
            .iter()
            .filter(|t| !t.is_new_tab)
            .map(|t| t.meta.clone())
            .collect();
        let active_id = self.tabs[active_idx].meta.id;
        let Some(img_idx) = image_metas.iter().position(|m| m.id == active_id) else {
            return;
        };

        // Mark active tab loading if not yet in cache
        if !self.cache.contains(active_id) {
            self.tabs[active_idx].loading = true;
        }

        self.scheduler
            .schedule_window(&image_metas, img_idx, &self.cache, self.decode_options());
    }

    fn close_tab(&mut self, id: TabId) {
        let Some(idx) = self.tabs.iter().position(|t| t.meta.id == id) else {
            return;
        };
        if self.mpv_loaded_tab == Some(id) {
            self.snapshot_and_pause_current_video(None);
        }
        let removed = self.tabs.remove(idx);
        let is_peeked_temp = removed.is_peeked() || is_path_inside_peek_root(&removed.meta.path);
        if !removed.is_new_tab && !is_peeked_temp {
            self.closed_stack.push(removed.meta);
            if self.closed_stack.len() > 64 {
                self.closed_stack.remove(0);
            }
        }
        self.archive_scheduler.cancel_tab(id);
        self.font_scheduler.cancel_tab(id);
        self.font_glyph_scroll_y.remove(&id);
        self.font_glyph_segment_start.remove(&id);
        if self
            .font_last_glyph_click
            .is_some_and(|(tid, _, _)| tid == id)
        {
            self.font_last_glyph_click = None;
        }
        self.photometric_scheduler.cancel_tab(id);
        self.photometric_log_scale.remove(&id);
        self.photometric_search.remove(&id);
        self.photometric_table_scroll_y.remove(&id);
        self.photometric_wall_wash_handles.remove(&id);
        self.photometric_file_sizes.remove(&id);
        self.zeroize_password_draft(id);
        self.archive_loading_started.remove(&id);
        self.archive_segment_start.remove(&id);
        self.archive_cancelling_extract.remove(&id);
        self.archive_selection_anchor.remove(&id);
        self.archive_pre_search_anchor.remove(&id);
        self.archive_pending_revisions.retain(|(tid, _), _| *tid != id);
        if self
            .archive_last_click
            .is_some_and(|(tid, _, _)| tid == id)
        {
            self.archive_last_click = None;
        }
        self.cache.remove(id);
        self.audio_cache.remove(id);
        self.doc_cache.remove_tab(id);
        self.doc_scheduler.close_tab(id);
        self.doc_page_handles.retain(|k, _| k.tab_id != id);
        self.doc_fallback_handles.retain(|&(tid, _), _| tid != id);
        self.doc_thumb_handles.retain(|&(tid, _), _| tid != id);
        self.doc_pending_renders.retain(|k| k.tab_id != id);
        self.doc_pending_thumbs.retain(|&(tid, _)| tid != id);
        if self.doc_offsets_key.0 == id {
            self.doc_page_offsets.clear();
            self.doc_offsets_key = (TabId(0), 0, 0, 0);
            self.doc_visible_range = (0, 0);
            self.doc_scroll_y = 0.0;
        }
        self.dc_cache.remove(&id);
        self.dc_cache_order.retain(|&tid| tid != id);
        self.m3d_scenes.remove(&id);
        self.m3d_active_req_id.remove(&id);
        self.m3d_loading_started.remove(&id);
        self.m3d_audits.remove(&id);
        self.m3d_studio.remove(&id);
        self.m3d_ibls.remove(&id);
        if self.active_tab == Some(id) {
            self.dc_highlights.clear();
            self.dc_md_highlights.clear();
            self.dc_flat_tree.clear();
            self.dc_table_indices.clear();
            self.dc_highlighter.clear_cache();
        }
        if self.active_decoded.as_ref().is_some_and(|(tid, _)| *tid == id) {
            self.active_decoded = None;
        }
        if self
            .active_audio_analysis
            .as_ref()
            .is_some_and(|(tid, _)| *tid == id)
        {
            self.active_audio_analysis = None;
            self.active_spec_rgba = None;
            self.active_spec_slice_cache = None;
        }
        if self.reference_tab == Some(id) {
            self.reference_tab = None;
            self.ref_decoded = None;
            self.compare_mode = CompareMode::Off;
        }

        if self.tabs.is_empty() {
            self.open_new_empty_tab();
            return;
        }

        if self.active_tab == Some(id) {
            let next_idx = idx.min(self.tabs.len() - 1);
            let next_id = self.tabs[next_idx].meta.id;
            self.select_tab(next_id);
        }
    }

    fn reopen_closed_tab(&mut self) {
        let Some(mut meta) = self.closed_stack.pop() else {
            return;
        };
        meta.id = self.alloc_tab_id();
        let id = meta.id;
        if self.tabs.len() == 1 && self.tabs[0].is_new_tab {
            self.tabs.clear();
        }
        self.tabs.push(TabEntry::from_restored_meta(meta));
        self.select_tab(id);
    }

    fn canvas_viewport_size(&self) -> (f32, f32) {
        let chrome_h = TITLEBAR_HEIGHT
            + if self.fullscreen_canvas {
                0.0
            } else {
                CONTEXT_BAR_HEIGHT
            };
        let insp_w = if self.inspector_open {
            INSPECTOR_WIDTH
        } else {
            0.0
        };
        (
            (self.window_size.0 - insp_w).max(64.0),
            (self.window_size.1 - chrome_h).max(64.0),
        )
    }

    fn fit_active_tab(&mut self, vp_w: f32, vp_h: f32) {
        let Some(active_id) = self.active_tab else {
            return;
        };
        let Some(decoded) = self.cache.get(active_id) else {
            return;
        };
        if let Some(entry) = self.active_entry_mut() {
            let buf = active_pixel_buffer(&decoded, entry.meta.frame);
            let (ew, eh) = effective_image_size(buf.width(), buf.height(), &entry.meta.transform);
            entry.meta.zoom = compute_fit_zoom(ew, eh, vp_w, vp_h);
            entry.meta.pan = [0.0, 0.0];
            entry.auto_fit_pending = false;
        }
    }

    fn spawn_inspection(&self, tab_id: TabId, generation: u64, path: PathBuf, decoded: Arc<viewer_core::DecodedImage>) {
        let tx = self.inspect_tx.clone();
        rayon::spawn(move || {
            let metadata = extract_metadata(&path, Some(&decoded)).ok();
            let histogram = Some(compute_histogram(&decoded.buffer));
            let palette = Some(extract_palette(&decoded.buffer, 6));
            let _ = tx.send(InspectOutput {
                tab_id,
                generation,
                metadata,
                histogram,
                palette,
            });
        });
    }

    fn show_toast(&mut self, text: String) {
        self.toast = Some((text, Instant::now()));
    }

    fn copy_text_to_clipboard(&mut self, text: String) {
        if let Ok(mut cb) = arboard::Clipboard::new() {
            if cb.set_text(text).is_ok() {
                self.show_toast(self.i18n.t("copied_toast").to_string());
            }
        }
    }

    fn copy_active_image_to_clipboard(&mut self) {
        let Some(active_id) = self.active_tab else {
            return;
        };
        let Some(decoded) = self.cache.get(active_id) else {
            return;
        };
        let Some(entry) = self.active_entry() else {
            return;
        };
        let frame_buf = active_pixel_buffer(&decoded, entry.meta.frame);
        let Ok(transformed) = apply_transforms(frame_buf, &entry.meta.transform) else {
            return;
        };
        let (w, h, rgba) = transformed.to_rgba8_preview();
        if let Ok(mut cb) = arboard::Clipboard::new() {
            let img = arboard::ImageData {
                width: w as usize,
                height: h as usize,
                bytes: std::borrow::Cow::Owned(rgba),
            };
            if cb.set_image(img).is_ok() {
                self.show_toast(self.i18n.t("copied_toast").to_string());
            }
        }
    }

    fn save_active_copy_as(&mut self) {
        let Some(active_id) = self.active_tab else {
            return;
        };
        let Some(decoded) = self.cache.get(active_id) else {
            return;
        };
        let Some(entry) = self.active_entry() else {
            return;
        };

        let stem = entry
            .meta
            .path
            .file_stem()
            .and_then(|s| s.to_str())
            .unwrap_or("image");
        let suggested = format!("{stem}_copy.png");

        let Some(dest) = rfd::FileDialog::new()
            .set_file_name(&suggested)
            .add_filter("PNG Image", &["png"])
            .add_filter("JPEG Image", &["jpg", "jpeg"])
            .add_filter("WebP Image", &["webp"])
            .save_file()
        else {
            return;
        };

        let frame_buf = active_pixel_buffer(&decoded, entry.meta.frame);
        let Ok(transformed) = apply_transforms(frame_buf, &entry.meta.transform) else {
            return;
        };

        let ext = dest
            .extension()
            .and_then(|e| e.to_str())
            .unwrap_or("png")
            .to_ascii_lowercase();
        let encoded = match ext.as_str() {
            "jpg" | "jpeg" => encode_jpeg(&transformed, 92),
            "webp" => encode_webp(&transformed),
            _ => encode_png(&transformed),
        };

        if let Ok(bytes) = encoded {
            if std::fs::write(&dest, bytes).is_ok() {
                self.show_toast(self.i18n.t("saved_toast").to_string());
            }
        }
    }

    fn apply_ipc_message(&mut self, msg: IpcMessage) -> Task<Message> {
        if let Some(theme_path) = msg.theme_json.as_deref() {
            if !theme_path.is_empty() {
                self.theme = ViewerTheme::load_from_path(Path::new(theme_path));
                apply_win32_menu_theme(self.theme);
            }
        }
        if let Some(locale) = msg.locale.as_deref() {
            if !locale.is_empty() {
                self.i18n = I18n::new(locale);
            }
        }
        if let Some(magick) = msg.magick_path.as_deref() {
            if !magick.is_empty() {
                let p = PathBuf::from(magick);
                self.magick_path = if p.exists() {
                    Some(p)
                } else {
                    viewer_core::discover_magick_path()
                };
            }
        } else if !self.magick_path.as_ref().is_some_and(|p| p.exists()) {
            self.magick_path = viewer_core::discover_magick_path();
        }
        if let Some(mpv) = msg.mpv_path.as_deref() {
            if !mpv.is_empty() {
                self.mpv_path = discover_mpv_path(Some(Path::new(mpv)));
            }
        } else if !self.mpv_path.as_ref().is_some_and(|p| p.exists()) {
            self.mpv_path = discover_mpv_path(None);
        }
        if let Some(ff) = msg.ffmpeg_path.as_deref() {
            if !ff.is_empty() {
                self.ffmpeg_path = discover_ffmpeg_path(Some(Path::new(ff)));
            }
        } else if !self.ffmpeg_path.as_ref().is_some_and(|p| p.exists()) {
            self.ffmpeg_path = discover_ffmpeg_path(None);
        }
        if let Some(mt) = msg.mutool_path.as_deref() {
            if !mt.is_empty() {
                self.mutool_path = discover_mutool_path(Some(Path::new(mt)));
            }
        } else if !self.mutool_path.as_ref().is_some_and(|p| p.exists()) {
            self.mutool_path = discover_mutool_path(None);
        }
        if let Some(pdfium) = msg.pdfium_path.as_deref() {
            if !pdfium.is_empty() {
                self.pdfium_path = discover_pdfium_path(Some(Path::new(pdfium)));
                self.doc_scheduler.set_pdfium_path(self.pdfium_path.clone());
            }
        } else if !self.pdfium_path.as_ref().is_some_and(|p| p.exists()) {
            self.pdfium_path = discover_pdfium_path(None);
            self.doc_scheduler.set_pdfium_path(self.pdfium_path.clone());
        }
        if let Some(assimp) = msg.assimp_path.as_deref() {
            if !assimp.is_empty() {
                self.assimp_path = discover_assimp_path(Some(Path::new(assimp)));
                self.m3d_scheduler.set_assimp_path(self.assimp_path.clone());
            }
        } else if !self.assimp_path.as_ref().is_some_and(|p| p.exists()) {
            self.assimp_path = discover_assimp_path(None);
            self.m3d_scheduler.set_assimp_path(self.assimp_path.clone());
        }
        if let Some(blender) = msg.blender_path.as_deref() {
            if !blender.is_empty() {
                self.blender_path = discover_blender_path(Some(Path::new(blender)));
                self.m3d_scheduler
                    .set_blender_path(self.blender_path.clone());
            }
        } else if !self.blender_path.as_ref().is_some_and(|p| p.exists()) {
            self.blender_path = discover_blender_path(None);
            self.m3d_scheduler
                .set_blender_path(self.blender_path.clone());
        }
        if let Some(sevenz) = msg.sevenz_path.as_deref() {
            if !sevenz.is_empty() {
                self.sevenz_path = discover_sevenz_path(Some(Path::new(sevenz)));
                self.archive_scheduler
                    .set_sevenz_path(self.sevenz_path.clone());
            }
        } else if !self.sevenz_path.as_ref().is_some_and(|p| p.exists()) {
            self.sevenz_path = discover_sevenz_path(None);
            self.archive_scheduler
                .set_sevenz_path(self.sevenz_path.clone());
        }

        if let Some(ameba_pipe) = msg.ameba_ipc {
            if !ameba_pipe.is_empty() {
                self.ameba_ipc = Some(ameba_pipe);
            }
        }

        if msg.op == "open_files" && !msg.paths.is_empty() {
            let paths: Vec<PathBuf> = msg.paths.into_iter().map(PathBuf::from).collect();
            self.open_paths(&paths);
        }

        if let Some(wid) = self.window_id {
            window::gain_focus(wid)
        } else {
            window::get_latest().and_then(window::gain_focus)
        }
    }

    fn update(&mut self, message: Message) -> Task<Message> {
        match message {
            Message::WindowIdResolved(id) => {
                self.window_id = id;
                if let Some(wid) = id {
                    return Task::batch([
                        window::get_maximized(wid).map(Message::WindowMaximizedChanged),
                        window::get_scale_factor(wid).map(Message::ScaleFactorChanged),
                        window::run_with_handle(wid, |handle| match handle.as_raw() {
                            window::raw_window_handle::RawWindowHandle::Win32(win32) => {
                                Some(win32.hwnd.get())
                            }
                            _ => None,
                        })
                        .map(Message::ParentHwndResolved),
                    ]);
                }
            }
            Message::WindowMaximizedChanged(max) => {
                self.is_maximized = max;
                self.sync_video_host_layout();
            }
            Message::ScaleFactorChanged(sf) => {
                if sf.is_finite() && sf > 0.25 {
                    self.scale_factor = sf;
                    self.sync_video_host_layout();
                    if let Some(id) = self.active_tab {
                        if self.active_entry().is_some_and(TabEntry::is_document) {
                            self.schedule_visible_doc_pages(id);
                        }
                    }
                }
            }
            Message::ParentHwndResolved(hwnd) => {
                self.parent_hwnd = hwnd;
                apply_win32_menu_theme(self.theme);
                if let Some(active_id) = self.active_tab {
                    if self.active_entry().is_some_and(TabEntry::is_video) {
                        self.activate_video_tab(active_id);
                    }
                }
                self.sync_video_host_layout();
            }
            Message::WindowResized(w, h) => {
                self.window_size = (w, h);
                self.sync_video_host_layout();
                if let Some(id) = self.active_tab {
                    if self.active_entry().is_some_and(TabEntry::is_document) {
                        self.schedule_visible_doc_pages(id);
                    }
                }
                if let Some(wid) = self.window_id {
                    return window::get_scale_factor(wid).map(Message::ScaleFactorChanged);
                }
            }
            Message::WindowDrag => {
                let now = Instant::now();
                let is_double = self
                    .last_drag_click
                    .is_some_and(|prev| now.duration_since(prev).as_millis() <= 320);
                if is_double {
                    self.last_drag_click = None;
                    return self.update(Message::WindowToggleMaximize);
                }
                self.last_drag_click = Some(now);
                if let Some(wid) = self.window_id {
                    return window::drag(wid);
                }
                return window::get_latest().and_then(window::drag);
            }
            Message::WindowMinimize => {
                if let Some(wid) = self.window_id {
                    return window::minimize(wid, true);
                }
                return window::get_latest().and_then(|id| window::minimize(id, true));
            }
            Message::WindowToggleMaximize => {
                self.is_maximized = !self.is_maximized;
                if let Some(wid) = self.window_id {
                    return window::toggle_maximize(wid);
                }
                return window::get_latest().and_then(window::toggle_maximize);
            }
            Message::WindowClose => {
                if let Some(wid) = self.window_id {
                    return window::close(wid);
                }
                return window::get_latest().and_then(window::close);
            }
            Message::FileDropped(path) => {
                if self.active_entry().is_some_and(TabEntry::is_model3d)
                    && is_hdri_extension(&path)
                {
                    self.load_hdri_for_active_model3d(path);
                } else if self.active_entry().is_some_and(TabEntry::is_audio)
                    && is_lyrics_extension(&path)
                {
                    self.load_lrc_sidecar_path(path);
                } else if self.active_entry().is_some_and(TabEntry::is_video)
                    && is_subtitle_extension(&path)
                {
                    self.load_external_subtitle_path(path);
                } else {
                    self.open_paths(&[path]);
                }
            }

            // Tab management
            Message::NewTab => {
                self.open_new_empty_tab();
            }
            Message::SelectTab(id) => {
                self.tab_search_open = false;
                self.select_tab(id);
                if let Some(cur) = self
                    .active_entry()
                    .filter(|e| e.is_document() && e.doc_probed)
                    .and_then(|e| e.meta.document_state())
                    .filter(|d| !d.format.is_office() && d.layout_mode == DocumentLayoutMode::Continuous)
                    .map(|d| d.current_page)
                {
                    return self.scroll_doc_to_page(id, cur);
                }
            }
            Message::CloseTab(id) => {
                self.close_tab(id);
            }
            Message::CloseOtherTabs(keep_id) => {
                let to_close: Vec<TabId> = self
                    .tabs
                    .iter()
                    .map(|t| t.meta.id)
                    .filter(|&id| id != keep_id)
                    .collect();
                for id in to_close {
                    self.close_tab(id);
                }
                self.tab_search_open = false;
            }
            Message::CloseAllTabs => {
                let all: Vec<TabId> = self.tabs.iter().map(|t| t.meta.id).collect();
                for id in all {
                    self.close_tab(id);
                }
                self.tab_search_open = false;
            }
            Message::CloseFilteredTabs => {
                let q = self.tab_search_query.clone();
                let to_close: Vec<TabId> = self
                    .tabs
                    .iter()
                    .filter(|t| fuzzy_match_tab(&q, t))
                    .map(|t| t.meta.id)
                    .collect();
                for id in to_close {
                    self.close_tab(id);
                }
            }
            Message::ReopenClosedTab => {
                self.reopen_closed_tab();
            }
            Message::CycleTab(delta) => {
                if self.tabs.len() > 1 {
                    let cur = self.active_index().unwrap_or(0) as isize;
                    let len = self.tabs.len() as isize;
                    let next = (cur + delta).rem_euclid(len) as usize;
                    let id = self.tabs[next].meta.id;
                    self.select_tab(id);
                    if let Some(cur_page) = self
                        .active_entry()
                        .filter(|e| e.is_document() && e.doc_probed)
                        .and_then(|e| e.meta.document_state())
                        .filter(|d| {
                            !d.format.is_office() && d.layout_mode == DocumentLayoutMode::Continuous
                        })
                        .map(|d| d.current_page)
                    {
                        return self.scroll_doc_to_page(id, cur_page);
                    }
                }
            }
            Message::HoverTab(id) => {
                self.hovered_tab = id;
            }
            Message::ScrollTabStrip(delta) => {
                let strip_avail =
                    compute_tab_strip_available_width(self.window_size.0, self.tabs.len());
                let win = compute_visible_tab_window(
                    self.tabs.len(),
                    strip_avail,
                    self.tab_scroll_offset,
                    None,
                );
                let next = (self.tab_scroll_offset as isize + delta)
                    .clamp(0, win.max_scroll as isize) as usize;
                self.tab_scroll_offset = next;
            }
            Message::ToggleTabSearch => {
                self.tab_search_open = !self.tab_search_open;
                if !self.tab_search_open {
                    self.tab_search_query.clear();
                }
                self.sync_video_host_layout();
            }
            Message::CloseTabSearch => {
                self.tab_search_open = false;
                self.tab_search_query.clear();
                self.sync_video_host_layout();
            }
            Message::TabSearchQueryChanged(q) => {
                self.tab_search_query = q;
            }

            // File dialogs
            Message::OpenFilesDialog => {
                let all_media = supported_media_extensions();
                let m3d_exts = model3d_dialog_extensions();
                if let Some(files) = rfd::FileDialog::new()
                    .add_filter("Supported Media", &all_media)
                    .add_filter("Archives & Disk Images", ARCHIVE_EXTENSIONS)
                    .add_filter("Images", SUPPORTED_IMAGE_EXTENSIONS)
                    .add_filter("3D Models", &m3d_exts)
                    .add_filter("Documents", DOCUMENT_EXTENSIONS)
                    .add_filter("Data, Spreadsheets & Code", DATA_CODE_EXTENSIONS)
                    .add_filter("Fonts", FONT_EXTENSIONS)
                    .add_filter("Photometric Lighting", PHOTOMETRIC_EXTENSIONS)
                    .add_filter("Videos", VIDEO_EXTENSIONS)
                    .add_filter("Audio", AUDIO_EXTENSIONS)
                    .add_filter("All Files", &["*"])
                    .pick_files()
                {
                    self.open_paths(&files);
                }
            }
            Message::OpenFolderDialog => {
                if let Some(folder) = rfd::FileDialog::new().pick_folder() {
                    self.open_paths(&[folder]);
                }
            }
            Message::OpenPaths(paths) => {
                self.open_paths(&paths);
            }

            // Camera & Canvas
            Message::CanvasZoom { new_zoom, new_pan } => {
                if let Some(entry) = self.active_entry_mut() {
                    entry.meta.zoom = new_zoom.clamp(0.02, 64.0);
                    entry.meta.pan = new_pan;
                    entry.auto_fit_pending = false;
                }
            }
            Message::CanvasPan(pan) => {
                if let Some(entry) = self.active_entry_mut() {
                    entry.meta.pan = pan;
                }
            }
            Message::CanvasFit => {
                let (vw, vh) = self.canvas_viewport_size();
                self.fit_active_tab(vw, vh);
            }
            Message::CanvasActualSize => {
                if let Some(entry) = self.active_entry_mut() {
                    entry.meta.zoom = 1.0;
                    entry.meta.pan = [0.0, 0.0];
                    entry.auto_fit_pending = false;
                }
            }
            Message::CanvasDoubleClick {
                viewport_w,
                viewport_h,
            } => {
                let is_actual = self
                    .active_entry()
                    .is_some_and(|e| (e.meta.zoom - 1.0).abs() < 0.02);
                if is_actual {
                    self.fit_active_tab(viewport_w, viewport_h);
                } else if let Some(entry) = self.active_entry_mut() {
                    entry.meta.zoom = 1.0;
                    entry.meta.pan = [0.0, 0.0];
                    entry.auto_fit_pending = false;
                }
            }
            Message::CanvasHoverPixel(sample) => {
                self.hover_sample = sample;
            }
            Message::TogglePixelArtLock => {
                if let Some(entry) = self.active_entry_mut() {
                    entry.meta.pixel_art_lock = !entry.meta.pixel_art_lock;
                }
            }
            Message::SetSplitPosition(pos) => {
                self.split_pos = pos.clamp(0.02, 0.98);
            }

            // Context bar view controls
            Message::CycleBackdrop => {
                if let Some(entry) = self.active_entry_mut() {
                    entry.meta.backdrop = match entry.meta.backdrop {
                        BackdropMode::CheckerDark => BackdropMode::CheckerLight,
                        BackdropMode::CheckerLight => BackdropMode::SolidBlack,
                        BackdropMode::SolidBlack => BackdropMode::SolidWhite,
                        BackdropMode::SolidWhite => BackdropMode::SolidGray,
                        BackdropMode::SolidGray => BackdropMode::CheckerDark,
                    };
                }
            }
            Message::SetChannel(ch) => {
                if let Some(entry) = self.active_entry_mut() {
                    entry.meta.channel = ch;
                }
            }
            Message::ToggleFullscreenCanvas => {
                self.fullscreen_canvas = !self.fullscreen_canvas;
                self.sync_video_host_layout();
            }
            Message::ToggleInspector => {
                self.inspector_open = !self.inspector_open;
                self.sync_video_host_layout();
                if let Some(id) = self.active_tab {
                    if self.active_entry().is_some_and(TabEntry::is_document) {
                        self.schedule_visible_doc_pages(id);
                    }
                }
            }

            // A/B Compare
            Message::PinReferenceTab => {
                if let Some(entry) = self.active_entry() {
                    if !entry.is_new_tab {
                        let id = entry.meta.id;
                        self.reference_tab = Some(id);
                        self.ref_decoded = self
                            .cache
                            .get(id)
                            .or_else(|| {
                                self.active_decoded
                                    .as_ref()
                                    .filter(|(tid, _)| *tid == id)
                                    .map(|(_, img)| Arc::clone(img))
                            })
                            .map(|img| (id, img));
                    }
                }
            }
            Message::ClearReferenceTab => {
                self.reference_tab = None;
                self.ref_decoded = None;
                self.compare_mode = CompareMode::Off;
                self.blink_show_ref = false;
            }
            Message::SetCompareMode(mode) => {
                if self.reference_tab.is_some() {
                    self.compare_mode = mode;
                    self.blink_show_ref = false;
                }
            }

            // HDR controls
            Message::SetExposure(ev) => {
                if let Some(entry) = self.active_entry_mut() {
                    entry.meta.exposure = ev.clamp(-10.0, 10.0);
                }
            }
            Message::SetGamma(g) => {
                if let Some(entry) = self.active_entry_mut() {
                    entry.meta.gamma = g.clamp(0.1, 4.0);
                }
            }
            Message::SetTonemap(tm) => {
                if let Some(entry) = self.active_entry_mut() {
                    entry.meta.tonemap = tm;
                }
            }
            Message::SelectHdrLayer(layer) => {
                if let Some(active_id) = self.active_tab {
                    if let Some(entry) = self.active_entry_mut() {
                        entry.meta.active_layer = Some(layer);
                        entry.generation += 1;
                    }
                    self.cache.remove(active_id);
                    if self.active_decoded.as_ref().is_some_and(|(tid, _)| *tid == active_id) {
                        self.active_decoded = None;
                    }
                    self.schedule_active_window();
                }
            }

            // Animation & Multi-Page
            Message::ToggleAnimationPlay => {
                self.anim_playing = !self.anim_playing;
                self.last_anim_step = Instant::now();
            }
            Message::StepFrame(delta) => {
                if let Some(active_id) = self.active_tab {
                    if let Some(decoded) = self.cache.get(active_id) {
                        let total = decoded.frames.len();
                        if total > 1 {
                            if let Some(entry) = self.active_entry_mut() {
                                let next = (entry.meta.frame as isize + delta)
                                    .rem_euclid(total as isize)
                                    as usize;
                                entry.meta.frame = next;
                            }
                            self.anim_playing = false;
                        }
                    }
                }
            }
            Message::StepPage(delta) => {
                if let Some(active_id) = self.active_tab {
                    if let Some(decoded) = self.cache.get(active_id) {
                        let total = decoded.pages.len();
                        if total > 1 {
                            if let Some(entry) = self.active_entry_mut() {
                                let next = (entry.meta.page as isize + delta)
                                    .rem_euclid(total as isize)
                                    as usize;
                                entry.meta.page = next;
                                entry.generation += 1;
                            }
                            self.cache.remove(active_id);
                            self.schedule_active_window();
                        }
                    }
                }
            }
            Message::CyclePlaybackSpeed => {
                self.anim_speed = self.anim_speed.cycle();
            }

            // Quick Edits
            Message::RotateLeft => {
                if let Some(entry) = self.active_entry_mut() {
                    entry.meta.transform.rotate_ccw();
                    entry.meta.transform.crop = None;
                }
            }
            Message::RotateRight => {
                if let Some(entry) = self.active_entry_mut() {
                    entry.meta.transform.rotate_cw();
                    entry.meta.transform.crop = None;
                }
            }
            Message::FlipHorizontal => {
                if let Some(entry) = self.active_entry_mut() {
                    entry.meta.transform.toggle_flip_h();
                }
            }
            Message::FlipVertical => {
                if let Some(entry) = self.active_entry_mut() {
                    entry.meta.transform.toggle_flip_v();
                }
            }
            Message::ToggleCropMode => {
                self.crop_mode = !self.crop_mode;
                self.draft_crop = None;
            }
            Message::UpdateDraftCrop(rect) => {
                self.draft_crop = rect;
            }
            Message::ApplyDraftCrop => {
                if let Some(draft) = self.draft_crop.take() {
                    if let Some(entry) = self.active_entry_mut() {
                        // Compose draft crop relative to any existing crop
                        let merged = if let Some(prev) = entry.meta.transform.crop {
                            CropRect {
                                x: prev.x + draft.x,
                                y: prev.y + draft.y,
                                width: draft.width,
                                height: draft.height,
                            }
                        } else {
                            draft
                        };
                        entry.meta.transform.set_crop(Some(merged));
                    }
                    self.crop_mode = false;
                    let (vw, vh) = self.canvas_viewport_size();
                    self.fit_active_tab(vw, vh);
                }
            }
            Message::ClearCrop => {
                if let Some(entry) = self.active_entry_mut() {
                    entry.meta.transform.set_crop(None);
                }
                self.crop_mode = false;
                self.draft_crop = None;
            }
            Message::ResetEdits => {
                if let Some(entry) = self.active_entry_mut() {
                    entry.meta.transform.reset();
                }
                self.crop_mode = false;
                self.draft_crop = None;
            }
            Message::CopyImageToClipboard => {
                self.copy_active_image_to_clipboard();
            }
            Message::SaveCopyAs => {
                self.save_active_copy_as();
            }

            // Inspector & Metadata
            Message::CopyText(s) => {
                self.copy_text_to_clipboard(s);
            }
            Message::CopyPaletteSwatch(idx, hex) => {
                self.copy_text_to_clipboard(hex);
                self.copied_swatch = Some((idx, Instant::now()));
            }
            Message::MetadataSearchChanged(q) => {
                self.metadata_search = q;
            }
            Message::StartSha256 => {
                if let Some(entry) = self.active_entry_mut() {
                    if !entry.is_new_tab {
                        let cancel = Arc::new(AtomicBool::new(false));
                        let tab_id = entry.meta.id;
                        let path = entry.meta.path.clone();
                        entry.sha256 = Sha256State::Computing(Arc::clone(&cancel));
                        let tx = self.sha_tx.clone();
                        rayon::spawn(move || {
                            let res = compute_sha256(&path, &cancel).map_err(|e| e.to_string());
                            let _ = tx.send(Sha256Output {
                                tab_id,
                                result: res,
                            });
                        });
                    }
                }
            }
            Message::CancelSha256 => {
                if let Some(entry) = self.active_entry_mut() {
                    if let Sha256State::Computing(flag) = &entry.sha256 {
                        flag.store(true, Ordering::Relaxed);
                    }
                    entry.sha256 = Sha256State::Idle;
                }
            }
            Message::RetryActiveTabMagick => {
                self.magick_path = self
                    .magick_path
                    .as_ref()
                    .filter(|p| p.exists())
                    .cloned()
                    .or_else(viewer_core::discover_magick_path);
                self.magick_banner_dismissed = false;
                if let Some(active_id) = self.active_tab {
                    self.cache.remove(active_id);
                    if self
                        .active_decoded
                        .as_ref()
                        .is_some_and(|(tid, _)| *tid == active_id)
                    {
                        self.active_decoded = None;
                    }
                    if let Some(entry) = self.active_entry_mut() {
                        if !entry.is_new_tab {
                            entry.error = None;
                            entry.needs_magick = false;
                            entry.loading = true;
                            entry.generation += 1;
                        }
                    }
                    self.schedule_active_window();
                }
            }
            Message::DismissMagickBanner => {
                self.magick_banner_dismissed = true;
                self.sync_video_host_layout();
            }
            Message::RetryActiveTabMpv => {
                self.mpv_path = discover_mpv_path(self.mpv_path.as_deref());
                self.mpv_banner_dismissed = false;
                self.mpv_engine = None;
                self.mpv_is_audio_only = false;
                self.mpv_loaded_tab = None;
                if let Some(active_id) = self.active_tab {
                    let is_aud = self.active_entry().is_some_and(TabEntry::is_audio);
                    if let Some(entry) = self.active_entry_mut() {
                        entry.error = None;
                        entry.needs_libmpv = false;
                    }
                    if is_aud {
                        self.activate_audio_tab(active_id);
                    } else {
                        self.activate_video_tab(active_id);
                    }
                }
                self.sync_video_host_layout();
            }
            Message::DismissMpvBanner => {
                self.mpv_banner_dismissed = true;
                self.sync_video_host_layout();
            }

            // Video playback & VLC-parity controls
            Message::VideoTogglePause => {
                self.with_active_video_mut(|v, eng| {
                    v.paused = !v.paused;
                    if let Some(e) = eng {
                        let _ = e.set_paused(v.paused);
                    }
                });
            }
            Message::VideoSeekAbsolute(sec) => {
                self.with_active_video_mut(|v, eng| {
                    let target = if v.duration_sec > 0.0 {
                        sec.clamp(0.0, v.duration_sec)
                    } else {
                        sec.max(0.0)
                    };
                    v.position_sec = target;
                    if let Some(e) = eng {
                        let _ = e.seek_absolute(target);
                    }
                });
            }
            Message::VideoSeekRelative(delta) => {
                self.with_active_video_mut(|v, eng| {
                    let target = (v.position_sec + delta).max(0.0);
                    v.position_sec = if v.duration_sec > 0.0 {
                        target.min(v.duration_sec)
                    } else {
                        target
                    };
                    if let Some(e) = eng {
                        let _ = e.seek_relative(delta);
                    }
                });
            }
            Message::VideoFrameStep => {
                self.with_active_video_mut(|v, eng| {
                    v.paused = true;
                    if let Some(e) = eng {
                        let _ = e.frame_step();
                    }
                });
            }
            Message::VideoFrameBackStep => {
                self.with_active_video_mut(|v, eng| {
                    v.paused = true;
                    if let Some(e) = eng {
                        let _ = e.frame_back_step();
                    }
                });
            }
            Message::VideoSetSpeed(spd) => {
                self.with_active_video_mut(|v, eng| {
                    v.set_speed(spd);
                    if let Some(e) = eng {
                        let _ = e.set_speed(v.speed);
                    }
                });
            }
            Message::VideoSetVolume(vol) => {
                self.with_active_video_mut(|v, eng| {
                    v.set_volume(vol);
                    if v.volume > 0.0 && v.muted {
                        v.muted = false;
                        if let Some(e) = eng {
                            let _ = e.set_muted(false);
                        }
                    }
                    if let Some(e) = eng {
                        let _ = e.set_volume(v.volume);
                    }
                });
            }
            Message::VideoAdjustVolume(delta) => {
                self.with_active_video_mut(|v, eng| {
                    v.set_volume(v.volume + delta);
                    if let Some(e) = eng {
                        let _ = e.set_volume(v.volume);
                    }
                });
            }
            Message::VideoToggleMute => {
                self.with_active_video_mut(|v, eng| {
                    v.muted = !v.muted;
                    if let Some(e) = eng {
                        let _ = e.set_muted(v.muted);
                    }
                });
            }
            Message::VideoCycleLoop => {
                self.with_active_video_mut(|v, eng| {
                    v.loop_mode = match v.loop_mode {
                        VideoLoopMode::Off => VideoLoopMode::One,
                        VideoLoopMode::One => {
                            if v.ab_a.is_some() && v.ab_b.is_some() {
                                VideoLoopMode::Ab
                            } else {
                                VideoLoopMode::Off
                            }
                        }
                        VideoLoopMode::Ab => VideoLoopMode::Off,
                    };
                    if let Some(e) = eng {
                        let _ = e.set_loop_mode(v.loop_mode, v.ab_a, v.ab_b);
                    }
                });
            }
            Message::VideoToggleAbLoop => {
                self.with_active_video_mut(|v, eng| {
                    match (v.ab_a, v.ab_b) {
                        (None, _) => {
                            v.ab_a = Some(v.position_sec);
                            v.ab_b = None;
                        }
                        (Some(a), None) => {
                            let b = v.position_sec;
                            if b > a + 0.05 {
                                v.ab_b = Some(b);
                                v.loop_mode = VideoLoopMode::Ab;
                            } else {
                                v.ab_a = Some(b);
                                v.ab_b = Some(a);
                                v.loop_mode = VideoLoopMode::Ab;
                            }
                        }
                        (Some(_), Some(_)) => {
                            v.ab_a = None;
                            v.ab_b = None;
                            if v.loop_mode == VideoLoopMode::Ab {
                                v.loop_mode = VideoLoopMode::Off;
                            }
                        }
                    }
                    if let Some(e) = eng {
                        let _ = e.set_loop_mode(v.loop_mode, v.ab_a, v.ab_b);
                    }
                });
            }
            Message::VideoSelectAudioTrack(track) => {
                self.with_active_video_mut(|v, eng| {
                    v.audio_track = track;
                    if let Some(e) = eng {
                        let _ = e.set_audio_track(track);
                    }
                });
            }
            Message::VideoSelectSubTrack(track) => {
                self.with_active_video_mut(|v, eng| {
                    v.sub_track = track;
                    if let Some(e) = eng {
                        let _ = e.set_sub_track(track);
                    }
                });
            }
            Message::VideoLoadExternalSub => {
                if let Some(path) = rfd::FileDialog::new()
                    .add_filter("Subtitles", &["srt", "ass", "ssa", "vtt", "sub", "sup"])
                    .pick_file()
                {
                    self.load_external_subtitle_path(path);
                }
            }
            Message::VideoSetAspect(mode) => {
                self.with_active_video_mut(|v, eng| {
                    v.aspect_override = mode;
                    if let Some(e) = eng {
                        let _ = e.set_aspect(mode);
                    }
                });
            }
            Message::VideoSetDeinterlace(mode) => {
                self.with_active_video_mut(|v, eng| {
                    v.deinterlace = mode;
                    if let Some(e) = eng {
                        let _ = e.set_deinterlace(mode);
                    }
                });
            }
            Message::VideoRotateCw => {
                self.with_active_video_mut(|v, eng| {
                    v.rotate_cw();
                    if let Some(e) = eng {
                        let _ = e.set_geometry(v.rotate_deg, v.flip_h, v.flip_v, v.video_zoom);
                    }
                });
            }
            Message::VideoRotateCcw => {
                self.with_active_video_mut(|v, eng| {
                    v.rotate_ccw();
                    if let Some(e) = eng {
                        let _ = e.set_geometry(v.rotate_deg, v.flip_h, v.flip_v, v.video_zoom);
                    }
                });
            }
            Message::VideoFlipH => {
                self.with_active_video_mut(|v, eng| {
                    v.flip_h = !v.flip_h;
                    if let Some(e) = eng {
                        let _ = e.set_geometry(v.rotate_deg, v.flip_h, v.flip_v, v.video_zoom);
                    }
                });
            }
            Message::VideoFlipV => {
                self.with_active_video_mut(|v, eng| {
                    v.flip_v = !v.flip_v;
                    if let Some(e) = eng {
                        let _ = e.set_geometry(v.rotate_deg, v.flip_h, v.flip_v, v.video_zoom);
                    }
                });
            }
            Message::VideoSetZoom(z) => {
                self.with_active_video_mut(|v, eng| {
                    v.set_video_zoom(z);
                    if let Some(e) = eng {
                        let _ = e.set_geometry(v.rotate_deg, v.flip_h, v.flip_v, v.video_zoom);
                    }
                });
            }
            Message::VideoResetGeometry => {
                self.with_active_video_mut(|v, eng| {
                    v.rotate_deg = 0;
                    v.flip_h = false;
                    v.flip_v = false;
                    v.video_zoom = 1.0;
                    v.aspect_override = viewer_core::VideoAspectMode::Auto;
                    if let Some(e) = eng {
                        let _ = e.set_aspect(v.aspect_override);
                        let _ = e.set_geometry(0, false, false, 1.0);
                    }
                });
            }
            Message::VideoSetEqBrightness(val) => {
                self.with_active_video_mut(|v, eng| {
                    v.eq.brightness = val.clamp(-100, 100);
                    if let Some(e) = eng {
                        let _ = e.set_video_eq(&v.eq);
                    }
                });
            }
            Message::VideoSetEqContrast(val) => {
                self.with_active_video_mut(|v, eng| {
                    v.eq.contrast = val.clamp(-100, 100);
                    if let Some(e) = eng {
                        let _ = e.set_video_eq(&v.eq);
                    }
                });
            }
            Message::VideoSetEqSaturation(val) => {
                self.with_active_video_mut(|v, eng| {
                    v.eq.saturation = val.clamp(-100, 100);
                    if let Some(e) = eng {
                        let _ = e.set_video_eq(&v.eq);
                    }
                });
            }
            Message::VideoSetEqGamma(val) => {
                self.with_active_video_mut(|v, eng| {
                    v.eq.gamma = val.clamp(-100, 100);
                    if let Some(e) = eng {
                        let _ = e.set_video_eq(&v.eq);
                    }
                });
            }
            Message::VideoSetEqHue(val) => {
                self.with_active_video_mut(|v, eng| {
                    v.eq.hue = val.clamp(-100, 100);
                    if let Some(e) = eng {
                        let _ = e.set_video_eq(&v.eq);
                    }
                });
            }
            Message::VideoResetEq => {
                self.with_active_video_mut(|v, eng| {
                    v.eq.reset();
                    if let Some(e) = eng {
                        let _ = e.set_video_eq(&v.eq);
                    }
                });
            }
            Message::VideoAdjustAudioDelay(delta_ms) => {
                self.with_active_video_mut(|v, eng| {
                    v.set_audio_delay_ms(v.audio_delay_ms + delta_ms);
                    if let Some(e) = eng {
                        let _ = e.set_audio_delay_ms(v.audio_delay_ms);
                    }
                });
            }
            Message::VideoResetAudioDelay => {
                self.with_active_video_mut(|v, eng| {
                    v.set_audio_delay_ms(0);
                    if let Some(e) = eng {
                        let _ = e.set_audio_delay_ms(0);
                    }
                });
            }
            Message::VideoAdjustSubDelay(delta_ms) => {
                self.with_active_video_mut(|v, eng| {
                    v.set_sub_delay_ms(v.sub_delay_ms + delta_ms);
                    if let Some(e) = eng {
                        let _ = e.set_sub_delay_ms(v.sub_delay_ms);
                    }
                });
            }
            Message::VideoResetSubDelay => {
                self.with_active_video_mut(|v, eng| {
                    v.set_sub_delay_ms(0);
                    if let Some(e) = eng {
                        let _ = e.set_sub_delay_ms(0);
                    }
                });
            }
            Message::VideoSetSubScale(scale) => {
                self.with_active_video_mut(|v, eng| {
                    v.set_sub_scale(scale);
                    if let Some(e) = eng {
                        let _ = e.set_sub_scale(v.sub_scale);
                    }
                });
            }
            Message::VideoSetAudioEqBand(idx, db) => {
                self.with_active_video_mut(|v, eng| {
                    v.set_audio_eq_band(idx, db);
                    if let Some(e) = eng {
                        let _ = e.set_audio_eq(&v.audio_eq_bands);
                    }
                });
            }
            Message::VideoApplyAudioEqPreset(preset) => {
                self.with_active_video_mut(|v, eng| {
                    v.apply_audio_eq_preset(preset);
                    if let Some(e) = eng {
                        let _ = e.set_audio_eq(&v.audio_eq_bands);
                    }
                });
            }
            Message::VideoTogglePitchCorrection => {
                self.with_active_video_mut(|v, eng| {
                    v.pitch_correction = !v.pitch_correction;
                    if let Some(e) = eng {
                        let _ = e.set_pitch_correction(v.pitch_correction);
                    }
                });
            }
            Message::VideoSnapshot => {
                if let (Some(entry), Some(engine)) = (self.active_entry(), self.mpv_engine.as_ref())
                {
                    if entry.is_video() {
                        let stem = entry
                            .meta
                            .path
                            .file_stem()
                            .and_then(|s| s.to_str())
                            .unwrap_or("snapshot");
                        let ts = entry
                            .meta
                            .video_state()
                            .map(|v| format_timecode(v.position_sec).replace(':', "-"))
                            .unwrap_or_else(|| "00-00-00".to_string());
                        let suggested = format!("{stem}_{ts}.png");
                        if let Some(dest) = rfd::FileDialog::new()
                            .set_file_name(&suggested)
                            .add_filter("PNG Image", &["png"])
                            .save_file()
                        {
                            if engine.screenshot_to_file(&dest).is_ok() {
                                self.show_toast(self.i18n.t("video_snapshot_saved").to_string());
                            }
                        }
                    }
                }
            }
            Message::VideoSelectDrawerTab(tab) => {
                self.video_drawer_tab = tab;
            }
            Message::VideoOpenEffectsDrawer => {
                if self.inspector_open && self.video_drawer_tab == VideoDrawerTab::EffectsSync {
                    self.inspector_open = false;
                } else {
                    self.video_drawer_tab = VideoDrawerTab::EffectsSync;
                    self.inspector_open = true;
                }
                self.sync_video_host_layout();
            }
            Message::VideoOpenInspectorDrawer => {
                if self.inspector_open
                    && matches!(
                        self.video_drawer_tab,
                        VideoDrawerTab::Info | VideoDrawerTab::Chapters
                    )
                {
                    self.inspector_open = false;
                } else {
                    self.video_drawer_tab = VideoDrawerTab::Info;
                    self.inspector_open = true;
                }
                self.sync_video_host_layout();
            }
            Message::VideoOpenMenu(kind) => {
                if let (Some(parent), Some(entry)) = (self.parent_hwnd, self.active_entry()) {
                    if let Some(vstate) = entry.meta.video_state().cloned() {
                        let info = entry.video_info.clone();
                        if let Some(action) = show_video_native_menu(
                            kind,
                            parent,
                            &vstate,
                            info.as_ref(),
                            self.theme,
                            &self.i18n,
                        ) {
                            return self.apply_native_menu_action(action);
                        }
                    }
                }
            }
            Message::VideoToggleRemainingTime => {
                self.video_show_remaining = !self.video_show_remaining;
            }
            Message::VideoJumpChapter(idx) => {
                let target = self
                    .active_entry()
                    .and_then(|e| e.video_info.as_ref())
                    .and_then(|m| m.chapters.get(idx))
                    .map(|c| c.time_sec);
                if let Some(ts) = target {
                    return self.update(Message::VideoSeekAbsolute(ts));
                }
            }
            Message::VideoStepChapter(delta) => {
                let target = self.active_entry().and_then(|e| {
                    let chapters = &e.video_info.as_ref()?.chapters;
                    if chapters.is_empty() {
                        return None;
                    }
                    let pos = e.meta.video_state()?.position_sec;
                    let cur_idx = chapters
                        .iter()
                        .rposition(|c| c.time_sec <= pos + 1.0)
                        .unwrap_or(0);
                    let next_idx = (cur_idx as isize + delta)
                        .clamp(0, chapters.len().saturating_sub(1) as isize)
                        as usize;
                    Some(chapters[next_idx].time_sec)
                });
                if let Some(ts) = target {
                    return self.update(Message::VideoSeekAbsolute(ts));
                }
            }
            Message::VideoAddBookmark => {
                self.with_active_video_mut(|v, _eng| {
                    let label = format!("Bookmark {}", v.bookmarks.len() + 1);
                    v.add_bookmark(v.position_sec, label);
                });
            }
            Message::VideoDeleteBookmark(idx) => {
                self.with_active_video_mut(|v, _eng| {
                    if idx < v.bookmarks.len() {
                        v.bookmarks.remove(idx);
                    }
                });
            }
            Message::VideoFocusJumpToTime => {
                self.video_drawer_tab = VideoDrawerTab::Chapters;
                self.inspector_open = true;
                self.jump_to_time_input = self
                    .active_entry()
                    .and_then(|e| e.meta.video_state())
                    .map(|v| format_timecode(v.position_sec))
                    .unwrap_or_default();
                self.sync_video_host_layout();
                return text_input::focus(jump_to_time_input_id());
            }
            Message::VideoJumpInputChanged(s) => {
                self.jump_to_time_input = s;
            }
            Message::VideoJumpSubmit => {
                if let Some(sec) = parse_timecode(&self.jump_to_time_input) {
                    return self.update(Message::VideoSeekAbsolute(sec));
                }
            }
            Message::VideoTimelineHover(hover) => {
                self.video_timeline_hover = hover;
            }

            // Audio playback, visualization & drawer controls
            Message::AudioTogglePause => {
                self.with_active_audio_mut(|a, eng| {
                    a.paused = !a.paused;
                    if let Some(e) = eng {
                        let _ = e.set_paused(a.paused);
                    }
                });
            }
            Message::AudioSeekAbsolute(sec) => {
                self.with_active_audio_mut(|a, eng| {
                    let target = if a.duration_sec > 0.0 {
                        sec.clamp(0.0, a.duration_sec)
                    } else {
                        sec.max(0.0)
                    };
                    a.position_sec = target;
                    if let Some(e) = eng {
                        let _ = e.seek_absolute(target);
                    }
                });
            }
            Message::AudioSeekRelative(delta) => {
                self.with_active_audio_mut(|a, eng| {
                    let target = (a.position_sec + delta).max(0.0);
                    a.position_sec = if a.duration_sec > 0.0 {
                        target.min(a.duration_sec)
                    } else {
                        target
                    };
                    if let Some(e) = eng {
                        let _ = e.seek_relative(delta);
                    }
                });
            }
            Message::AudioSetSpeed(spd) => {
                self.with_active_audio_mut(|a, eng| {
                    a.set_speed(spd);
                    if let Some(e) = eng {
                        let _ = e.set_speed(a.speed);
                    }
                });
            }
            Message::AudioOpenSpeedMenu => {
                if let (Some(parent), Some(entry)) = (self.parent_hwnd, self.active_entry()) {
                    if let Some(astate) = entry.meta.audio_state() {
                        if let Some(spd) =
                            show_audio_speed_menu(parent, astate.speed, self.theme)
                        {
                            return self.update(Message::AudioSetSpeed(spd));
                        }
                    }
                }
            }
            Message::AudioSetVolume(vol) => {
                self.with_active_audio_mut(|a, eng| {
                    a.set_volume(vol);
                    if a.volume > 0.0 && a.muted {
                        a.muted = false;
                        if let Some(e) = eng {
                            let _ = e.set_muted(false);
                        }
                    }
                    if let Some(e) = eng {
                        let _ = e.set_volume(a.volume);
                    }
                });
            }
            Message::AudioAdjustVolume(delta) => {
                self.with_active_audio_mut(|a, eng| {
                    a.set_volume(a.volume + delta);
                    if let Some(e) = eng {
                        let _ = e.set_volume(a.volume);
                    }
                });
            }
            Message::AudioToggleMute => {
                self.with_active_audio_mut(|a, eng| {
                    a.muted = !a.muted;
                    if let Some(e) = eng {
                        let _ = e.set_muted(a.muted);
                    }
                });
            }
            Message::AudioCycleLoop => {
                self.with_active_audio_mut(|a, eng| {
                    a.loop_mode = match a.loop_mode {
                        VideoLoopMode::Off => VideoLoopMode::One,
                        VideoLoopMode::One => {
                            if a.ab_a.is_some() && a.ab_b.is_some() {
                                VideoLoopMode::Ab
                            } else {
                                VideoLoopMode::Off
                            }
                        }
                        VideoLoopMode::Ab => VideoLoopMode::Off,
                    };
                    if let Some(e) = eng {
                        let _ = e.set_loop_mode(a.loop_mode, a.ab_a, a.ab_b);
                    }
                });
            }
            Message::AudioToggleAbLoop => {
                self.with_active_audio_mut(|a, eng| {
                    match (a.ab_a, a.ab_b) {
                        (None, _) => {
                            a.ab_a = Some(a.position_sec);
                            a.ab_b = None;
                        }
                        (Some(p_a), None) => {
                            let p_b = a.position_sec;
                            if p_b > p_a + 0.05 {
                                a.ab_b = Some(p_b);
                            } else {
                                a.ab_a = Some(p_b);
                                a.ab_b = Some(p_a);
                            }
                            a.loop_mode = VideoLoopMode::Ab;
                        }
                        (Some(_), Some(_)) => {
                            a.ab_a = None;
                            a.ab_b = None;
                            if a.loop_mode == VideoLoopMode::Ab {
                                a.loop_mode = VideoLoopMode::Off;
                            }
                        }
                    }
                    if let Some(e) = eng {
                        let _ = e.set_loop_mode(a.loop_mode, a.ab_a, a.ab_b);
                    }
                });
            }
            Message::AudioSetViewMode(mode) => {
                self.with_active_audio_mut(|a, _eng| {
                    a.view_mode = mode;
                });
            }
            Message::AudioSetChannelMode(ch_mode) => {
                self.with_active_audio_mut(|a, eng| {
                    a.channel_mode = ch_mode;
                    if let Some(e) = eng {
                        let _ = e.apply_audio_state(a);
                    }
                });
            }
            Message::AudioSetEqBand(idx, db) => {
                self.with_active_audio_mut(|a, eng| {
                    a.set_audio_eq_band(idx, db);
                    if let Some(e) = eng {
                        let _ = e.set_audio_eq(&a.audio_eq_bands);
                    }
                });
            }
            Message::AudioApplyEqPreset(preset) => {
                self.with_active_audio_mut(|a, eng| {
                    a.apply_audio_eq_preset(preset);
                    if let Some(e) = eng {
                        let _ = e.set_audio_eq(&a.audio_eq_bands);
                    }
                });
            }
            Message::AudioTogglePitchPreserve => {
                self.with_active_audio_mut(|a, eng| {
                    a.pitch_preserve = !a.pitch_preserve;
                    if let Some(e) = eng {
                        let _ = e.set_pitch_correction(a.pitch_preserve);
                    }
                });
            }
            Message::AudioSelectDrawerTab(tab) => {
                self.audio_drawer_tab = tab;
            }
            Message::AudioOpenEffectsDrawer => {
                if self.inspector_open && self.audio_drawer_tab == AudioDrawerTab::EqLoudness {
                    self.inspector_open = false;
                } else {
                    self.audio_drawer_tab = AudioDrawerTab::EqLoudness;
                    self.inspector_open = true;
                }
            }
            Message::AudioOpenInspectorDrawer => {
                if self.inspector_open
                    && matches!(
                        self.audio_drawer_tab,
                        AudioDrawerTab::InfoTags | AudioDrawerTab::LyricsCues
                    )
                {
                    self.inspector_open = false;
                } else {
                    self.audio_drawer_tab = AudioDrawerTab::InfoTags;
                    self.inspector_open = true;
                }
            }
            Message::AudioToggleRemainingTime => {
                self.audio_show_remaining = !self.audio_show_remaining;
            }
            Message::AudioZoomAt {
                cursor_norm,
                factor,
            } => {
                self.with_active_audio_mut(|a, _eng| {
                    let (nz, ns) =
                        crate::state::zoom_audio_at(a.zoom, a.scroll_offset, cursor_norm, factor);
                    a.set_zoom(nz);
                    a.set_scroll_offset(ns);
                });
                if let Some(id) = self.active_tab {
                    self.refresh_active_spectrogram_slice(id);
                }
            }
            Message::AudioPan(scroll) => {
                self.with_active_audio_mut(|a, _eng| {
                    let max_s = (1.0 - 1.0 / a.zoom.max(1.0)).max(0.0);
                    a.set_scroll_offset(scroll.clamp(0.0, max_s));
                });
                if let Some(id) = self.active_tab {
                    self.refresh_active_spectrogram_slice(id);
                }
            }
            Message::AudioResetZoom => {
                self.with_active_audio_mut(|a, _eng| {
                    a.set_zoom(1.0);
                    a.set_scroll_offset(0.0);
                });
                if let Some(id) = self.active_tab {
                    self.refresh_active_spectrogram_slice(id);
                }
            }
            Message::AudioCanvasHover(hover) => {
                self.audio_canvas_hover = hover;
            }
            Message::AudioTransportHover(hover) => {
                self.audio_transport_hover = hover;
            }
            Message::AudioAddBookmark => {
                self.with_active_audio_mut(|a, _eng| {
                    let label = format!("Cue {}", a.bookmarks.len() + 1);
                    a.add_bookmark(a.position_sec, label);
                });
            }
            Message::AudioDeleteBookmark(idx) => {
                self.with_active_audio_mut(|a, _eng| {
                    if idx < a.bookmarks.len() {
                        a.bookmarks.remove(idx);
                    }
                });
            }
            Message::AudioTagSearchChanged(q) => {
                self.audio_tag_search = q;
            }

            // Document playback, navigation, search & drawer controls
            Message::DocGotoPage(page_idx) => {
                if let Some(entry) = self.active_entry_mut() {
                    if entry.is_document() {
                        let id = entry.meta.id;
                        let d = entry.meta.document_state_mut();
                        d.set_current_page(page_idx);
                        let clamped = d.current_page;
                        if let Some(oi) = entry.active_outline_index {
                            let flat = flatten_outline_pages(&d.outline);
                            if flat.get(oi).copied() != Some(clamped) {
                                entry.active_outline_index = None;
                            }
                        }
                        self.doc_page_input = (clamped + 1).to_string();
                        return self.scroll_doc_to_page(id, clamped);
                    }
                }
            }
            Message::DocOutlineJump {
                flat_index,
                page_index,
            } => {
                if let Some(entry) = self.active_entry_mut() {
                    if entry.is_document() {
                        let id = entry.meta.id;
                        entry.active_outline_index = Some(flat_index);
                        let d = entry.meta.document_state_mut();
                        d.set_current_page(page_index);
                        let clamped = d.current_page;
                        self.doc_page_input = (clamped + 1).to_string();
                        return self.scroll_doc_to_page(id, clamped);
                    }
                }
            }
            Message::DocScrolled(scroll_y, viewport_h) => {
                self.doc_scroll_y = scroll_y.max(0.0);
                if viewport_h.is_finite() && viewport_h > 32.0 {
                    self.doc_viewport_h = viewport_h;
                }
                if let Some(id) = self.active_tab {
                    if self.active_entry().is_some_and(TabEntry::is_document) {
                        self.ensure_doc_page_offsets(id);
                        let (first_vis, last_vis, centered) = visible_page_range_from_scroll(
                            &self.doc_page_offsets,
                            self.doc_scroll_y,
                            self.doc_viewport_h.max(self.canvas_viewport_size().1),
                        );
                        self.doc_visible_range = (first_vis, last_vis);
                        if let Some(entry) = self.active_entry_mut() {
                            if let Some(ds) = entry.meta.document_state() {
                                if ds.current_page != centered {
                                    let outline_target = entry.active_outline_index.and_then(|oi| {
                                        flatten_outline_pages(&ds.outline).get(oi).copied()
                                    });
                                    let d = entry.meta.document_state_mut();
                                    d.set_current_page(centered);
                                    let new_cur = d.current_page;
                                    if outline_target != Some(new_cur) {
                                        entry.active_outline_index = None;
                                    }
                                    self.doc_page_input = (new_cur + 1).to_string();
                                }
                            }
                        }
                        self.schedule_visible_doc_pages(id);
                    }
                }
            }
            Message::DocStepPage(delta) => {
                let next_page = self.active_entry().and_then(|e| {
                    let d = e.meta.document_state()?;
                    if d.page_count == 0 {
                        return None;
                    }
                    let step = if d.layout_mode == DocumentLayoutMode::Spread {
                        delta * 2
                    } else {
                        delta
                    };
                    let next = (d.current_page as isize + step)
                        .clamp(0, d.page_count.saturating_sub(1) as isize)
                        as usize;
                    Some(next)
                });
                if let Some(target) = next_page {
                    return self.update(Message::DocGotoPage(target));
                }
            }
            Message::DocPageInputChanged(s) => {
                self.doc_page_input = s;
            }
            Message::DocPageInputSubmit => {
                if let Ok(one_based) = self.doc_page_input.trim().parse::<usize>() {
                    if one_based >= 1 {
                        return self.update(Message::DocGotoPage(one_based - 1));
                    }
                }
            }
            Message::DocFocusPageInput => {
                if self.active_entry().is_some_and(TabEntry::is_document) {
                    return text_input::focus(doc_page_input_id());
                }
            }
            Message::DocSetZoomMode(mode) => {
                let mut cur_page = 0usize;
                if let Some(id) = self.with_active_document_mut(|d| {
                    d.zoom_mode = mode;
                    if mode == DocumentZoomMode::Actual {
                        d.set_zoom(1.0);
                    }
                    cur_page = d.current_page;
                }) {
                    return self.scroll_doc_to_page(id, cur_page);
                }
            }
            Message::DocZoomStep(delta) => {
                let eff = self
                    .active_entry()
                    .and_then(|e| e.meta.document_state())
                    .map(|d| self.active_doc_effective_zoom(d))
                    .unwrap_or(1.0);
                let mut cur_page = 0usize;
                if let Some(id) = self.with_active_document_mut(|d| {
                    d.zoom_mode = DocumentZoomMode::Custom;
                    d.set_zoom(eff + delta);
                    cur_page = d.current_page;
                }) {
                    return self.scroll_doc_to_page(id, cur_page);
                }
            }
            Message::DocSetLayoutMode(mode) => {
                let mut cur_page = 0usize;
                if let Some(id) = self.with_active_document_mut(|d| {
                    d.layout_mode = mode;
                    cur_page = d.current_page;
                }) {
                    return self.scroll_doc_to_page(id, cur_page);
                }
            }
            Message::DocToggleCoverOffset => {
                if let Some(id) = self.with_active_document_mut(|d| {
                    d.cover_page_offset = !d.cover_page_offset;
                }) {
                    self.schedule_visible_doc_pages(id);
                }
            }
            Message::DocToggleRtlReading => {
                if let Some(id) = self.with_active_document_mut(|d| {
                    d.rtl_reading = !d.rtl_reading;
                }) {
                    self.schedule_visible_doc_pages(id);
                }
            }
            Message::DocSetReadingTheme(rtheme) => {
                if let Some(id) = self.with_active_document_mut(|d| {
                    d.reading_theme = rtheme;
                }) {
                    // Rebuild handle tints for active tab without re-running backend when cached
                    self.doc_page_handles.retain(|k, _| k.tab_id != id);
                    self.doc_fallback_handles.retain(|&(tid, _), _| tid != id);
                    self.schedule_visible_doc_pages(id);
                }
            }
            Message::DocRotateCw => {
                let mut cur_page = 0usize;
                if let Some(id) = self.with_active_document_mut(|d| {
                    d.rotate_cw();
                    cur_page = d.current_page;
                }) {
                    return self.scroll_doc_to_page(id, cur_page);
                }
            }
            Message::DocFontScaleStep(delta) => {
                let _ = self.with_active_document_mut(|d| {
                    d.set_font_scale(d.font_scale + delta);
                });
            }
            Message::DocCopyPageText => {
                let extracted = self.active_entry().and_then(|entry| {
                    if !entry.is_document() {
                        return None;
                    }
                    let ds = entry.meta.document_state()?;
                    if ds.format.is_office() {
                        if let Some(office) = ds.office_doc.as_ref() {
                            return Some(office_plain_text(office));
                        }
                    }
                    self.doc_scheduler
                        .extract_page_text(
                            entry.meta.id,
                            &entry.meta.path,
                            ds.format,
                            ds.current_page,
                            ds.office_doc.as_ref(),
                            self.mutool_path.as_deref(),
                            ds.password.as_deref(),
                        )
                        .ok()
                        .map(|p| p.plain_text)
                });
                if let Some(txt) = extracted.filter(|s| !s.trim().is_empty()) {
                    self.copy_text_to_clipboard(txt);
                } else {
                    self.show_toast(self.i18n.t("doc_no_text_to_copy").to_string());
                }
            }
            Message::DocSelectDrawerTab(tab) => {
                if let Some(id) = self.with_active_document_mut(|d| {
                    d.drawer_tab = tab;
                }) {
                    if tab == DocumentDrawerTab::Pages {
                        self.schedule_visible_doc_pages(id);
                    }
                }
            }
            Message::DocToggleOutlineNode(key) => {
                if !self.doc_collapsed_outline.remove(&key) {
                    self.doc_collapsed_outline.insert(key);
                }
            }
            Message::DocAddBookmark => {
                let page_word = self.i18n.t("anim_page").to_string();
                let _ = self.with_active_document_mut(|d| {
                    let lbl = format!("{page_word} {}", d.current_page + 1);
                    d.add_bookmark(d.current_page, lbl);
                });
            }
            Message::DocDeleteBookmark(idx) => {
                let _ = self.with_active_document_mut(|d| {
                    d.remove_bookmark(idx);
                });
            }
            Message::DocSearchQueryChanged(q) => {
                let _ = self.with_active_document_mut(|d| {
                    if d.search_query != q {
                        d.search_query = q;
                        d.search_hits.clear();
                        d.active_hit = None;
                    }
                });
            }
            Message::DocSearchSubmit => {
                // If hits are already present for the current query, Enter / Shift+Enter cycles hits!
                let has_existing_hits = self.active_entry().is_some_and(|e| {
                    e.is_document()
                        && !e.doc_searching
                        && e.meta
                            .document_state()
                            .is_some_and(|d| !d.search_hits.is_empty() && !d.search_query.trim().is_empty())
                });
                if has_existing_hits {
                    if self.modifiers.shift() {
                        return self.update(Message::DocSearchPrevHit);
                    }
                    return self.update(Message::DocSearchNextHit);
                }

                let job = self.active_entry().and_then(|entry| {
                    if !entry.is_document() {
                        return None;
                    }
                    let ds = entry.meta.document_state()?;
                    let q = ds.search_query.trim().to_string();
                    if q.is_empty() {
                        return None;
                    }
                    Some((
                        entry.meta.id,
                        entry.meta.path.clone(),
                        ds.format,
                        q,
                        ds.page_count,
                        ds.office_doc.clone(),
                        ds.password.clone(),
                    ))
                });
                if let Some((tab_id, path, format, query, page_count, office_doc, password)) = job {
                    if let Some(entry) = self.active_entry_mut() {
                        entry.doc_searching = true;
                        let ds = entry.meta.document_state_mut();
                        ds.search_hits.clear();
                        ds.active_hit = None;
                    }
                    self.doc_scheduler.schedule_search(
                        tab_id,
                        path,
                        format,
                        query,
                        page_count,
                        office_doc,
                        self.mutool_path.clone(),
                        password,
                    );
                } else {
                    let _ = self.with_active_document_mut(|d| {
                        d.search_hits.clear();
                        d.active_hit = None;
                    });
                }
            }
            Message::DocSearchCancel => {
                let _ = self.doc_scheduler.cancel_search();
                if let Some(entry) = self.active_entry_mut() {
                    entry.doc_searching = false;
                }
            }
            Message::DocSearchNextHit => {
                let target = self.active_entry().and_then(|e| {
                    let ds = e.meta.document_state()?;
                    let len = ds.search_hits.len();
                    if len == 0 {
                        return None;
                    }
                    let next = ds.active_hit.map(|i| (i + 1) % len).unwrap_or(0);
                    Some(next)
                });
                if let Some(idx) = target {
                    return self.update(Message::DocSearchJumpHit(idx));
                }
            }
            Message::DocSearchPrevHit => {
                let target = self.active_entry().and_then(|e| {
                    let ds = e.meta.document_state()?;
                    let len = ds.search_hits.len();
                    if len == 0 {
                        return None;
                    }
                    let prev = ds
                        .active_hit
                        .map(|i| (i + len - 1) % len)
                        .unwrap_or(len - 1);
                    Some(prev)
                });
                if let Some(idx) = target {
                    return self.update(Message::DocSearchJumpHit(idx));
                }
            }
            Message::DocSearchJumpHit(hit_idx) => {
                let mut page_target: Option<usize> = None;
                let tab_id = if let Some(entry) = self.active_entry_mut() {
                    if entry.is_document() {
                        let id = entry.meta.id;
                        let d = entry.meta.document_state_mut();
                        if let Some(hit) = d.search_hits.get(hit_idx) {
                            d.active_hit = Some(hit_idx);
                            d.set_current_page(hit.page_index);
                            page_target = Some(d.current_page);
                        }
                        if let (Some(p), Some(oi)) = (page_target, entry.active_outline_index) {
                            if flatten_outline_pages(&d.outline).get(oi).copied() != Some(p) {
                                entry.active_outline_index = None;
                            }
                        }
                        Some(id)
                    } else {
                        None
                    }
                } else {
                    None
                };
                if let (Some(id), Some(p)) = (tab_id, page_target) {
                    self.doc_page_input = (p + 1).to_string();
                    return self.scroll_doc_to_page(id, p);
                }
            }
            Message::DocFocusSearch => {
                if self.active_entry().is_some_and(TabEntry::is_document) {
                    self.inspector_open = true;
                    let _ = self.with_active_document_mut(|d| {
                        d.drawer_tab = DocumentDrawerTab::SearchInfo;
                    });
                    return text_input::focus(doc_search_input_id());
                }
            }
            Message::DocPasswordInputChanged(s) => {
                self.doc_password_input = s;
                self.doc_password_error = None;
            }
            Message::DocPasswordSubmit => {
                let pwd = self.doc_password_input.clone();
                if pwd.is_empty() {
                    return Task::none();
                }
                let probe_job = self.active_entry_mut().and_then(|entry| {
                    if !entry.is_document() {
                        return None;
                    }
                    entry.doc_loading = true;
                    entry.error = None;
                    let ds = entry.meta.document_state_mut();
                    ds.password = Some(pwd.clone());
                    let fmt = ds.format;
                    Some((entry.meta.id, entry.meta.path.clone(), fmt))
                });
                if let Some((tab_id, path, format)) = probe_job {
                    self.doc_scheduler.schedule_probe(
                        tab_id,
                        path,
                        format,
                        self.mutool_path.clone(),
                        Some(pwd),
                    );
                }
            }
            Message::DocToggleSlideNotes(slide_idx) => {
                if !self.doc_expanded_slide_notes.remove(&slide_idx) {
                    self.doc_expanded_slide_notes.insert(slide_idx);
                }
            }
            Message::RetryActiveTabDocBackend => {
                self.mutool_path = discover_mutool_path(self.mutool_path.as_deref());
                self.pdfium_path = discover_pdfium_path(self.pdfium_path.as_deref());
                self.doc_scheduler.set_pdfium_path(self.pdfium_path.clone());
                self.doc_banner_dismissed = false;
                if let Some(active_id) = self.active_tab {
                    if let Some(entry) = self.active_entry_mut() {
                        entry.doc_probed = false;
                        entry.doc_needs_backend = None;
                        entry.error = None;
                    }
                    self.activate_document_tab(active_id);
                }
            }
            Message::DismissDocBanner => {
                self.doc_banner_dismissed = true;
            }
            // 3D Model viewport, shading, overlay, animation & snapshot controls
            Message::Model3DSetShadingMode(mode) => {
                let _ = self.with_active_model3d_mut(|m| m.shading_mode = mode);
            }
            Message::Model3DOpenChannelsMenu => {
                if let (Some(parent), Some(cur)) = (
                    self.parent_hwnd,
                    self.active_entry()
                        .and_then(|e| e.meta.model3d_state())
                        .map(|m| m.shading_mode),
                ) {
                    if let Some(chosen) =
                        show_model3d_channels_menu(parent, cur, self.theme, &self.i18n)
                    {
                        return self.update(Message::Model3DSetShadingMode(chosen));
                    }
                }
            }
            Message::Model3DToggleWireframe => {
                let _ = self.with_active_model3d_mut(|m| m.wireframe = !m.wireframe);
            }
            Message::Model3DToggleGrid => {
                let _ = self.with_active_model3d_mut(|m| m.show_grid = !m.show_grid);
            }
            Message::Model3DToggleBbox => {
                let _ = self.with_active_model3d_mut(|m| m.show_bbox = !m.show_bbox);
            }
            Message::Model3DToggleSkeleton => {
                let _ = self.with_active_model3d_mut(|m| m.show_skeleton = !m.show_skeleton);
            }
            Message::Model3DToggleOrtho => {
                let _ = self.with_active_model3d_mut(|m| m.orthographic = !m.orthographic);
            }
            Message::Model3DToggleUpAxis => {
                let _ = self.with_active_model3d_mut(|m| {
                    m.up_axis = match m.up_axis {
                        UpAxis::YUp => UpAxis::ZUp,
                        UpAxis::ZUp => UpAxis::YUp,
                    };
                });
            }
            Message::Model3DToggleTurntable => {
                self.m3d_last_frame = Some(Instant::now());
                let _ = self.with_active_model3d_mut(|m| m.turntable = !m.turntable);
            }
            Message::Model3DResetCamera => {
                let bounds = self
                    .active_tab
                    .and_then(|id| self.m3d_scenes.get(&id))
                    .map(|(_, s)| s.bounds);
                if let Some(b) = bounds {
                    let _ = self.with_active_model3d_mut(|m| m.frame_bounds(&b));
                }
            }
            Message::Model3DSetPresetView(preset) => {
                let bounds = self
                    .active_tab
                    .and_then(|id| self.m3d_scenes.get(&id))
                    .map(|(_, s)| s.bounds);
                if let Some(b) = bounds {
                    let _ = self.with_active_model3d_mut(|m| apply_preset_view(m, preset, &b));
                }
            }
            Message::Model3DCameraOrbit { dyaw, dpitch } => {
                let _ = self.with_active_model3d_mut(|m| apply_orbit(m, dyaw, dpitch));
            }
            Message::Model3DCameraPan { dx, dy } => {
                let _ = self.with_active_model3d_mut(|m| apply_pan(m, dx, dy));
            }
            Message::Model3DCameraDolly(delta) => {
                let radius = self
                    .active_tab
                    .and_then(|id| self.m3d_scenes.get(&id))
                    .map(|(_, s)| s.bounds.radius)
                    .unwrap_or(1.0);
                let _ = self.with_active_model3d_mut(|m| apply_dolly(m, delta, radius));
            }
            Message::Model3DToggleAnimPlay => {
                self.m3d_last_frame = Some(Instant::now());
                let _ = self.with_active_model3d_mut(|m| m.anim_playing = !m.anim_playing);
            }
            Message::Model3DStepAnim(dt) => {
                let dur = self.active_tab.and_then(|id| {
                    let sc = &self.m3d_scenes.get(&id)?.1;
                    let idx = self.active_entry()?.meta.model3d_state()?.anim_clip.unwrap_or(0);
                    Some(sc.animations.get(idx)?.duration_sec.max(0.001))
                });
                if let Some(d) = dur {
                    let _ = self.with_active_model3d_mut(|m| {
                        m.anim_playing = false;
                        m.anim_time = (m.anim_time + dt).rem_euclid(d);
                    });
                }
            }
            Message::Model3DSeekAnim(t) => {
                let _ = self.with_active_model3d_mut(|m| m.anim_time = t.max(0.0));
            }
            Message::Model3DSelectClip(clip) => {
                let _ = self.with_active_model3d_mut(|m| {
                    m.anim_clip = clip;
                    m.anim_time = 0.0;
                });
            }
            Message::Model3DOpenClipMenu => {
                if let (Some(parent), Some(id)) = (self.parent_hwnd, self.active_tab) {
                    let names: Vec<String> = self
                        .m3d_scenes
                        .get(&id)
                        .map(|(_, s)| s.animations.iter().map(|c| c.name.clone()).collect())
                        .unwrap_or_default();
                    let active_idx = self
                        .active_entry()
                        .and_then(|e| e.meta.model3d_state())
                        .and_then(|m| m.anim_clip)
                        .or(Some(0));
                    if let Some(chosen) =
                        show_model3d_clip_menu(parent, &names, active_idx, self.theme)
                    {
                        return self.update(Message::Model3DSelectClip(Some(chosen)));
                    }
                }
            }
            Message::Model3DToggleAnimLoop => {
                let _ = self.with_active_model3d_mut(|m| m.anim_loop = !m.anim_loop);
            }
            Message::Model3DCycleAnimSpeed => {
                let _ = self.with_active_model3d_mut(|m| {
                    m.anim_speed = if m.anim_speed < 0.4 {
                        0.5
                    } else if m.anim_speed < 0.9 {
                        1.0
                    } else if m.anim_speed < 1.9 {
                        2.0
                    } else {
                        0.25
                    };
                });
            }
            Message::Model3DTogglePrimitiveVisible(p_idx) => {
                let _ = self.with_active_model3d_mut(|m| {
                    if !m.hidden_primitives.remove(&p_idx) {
                        m.hidden_primitives.insert(p_idx);
                    }
                });
            }
            Message::Model3DSetMorphWeight {
                primitive_index,
                morph_index,
                weight,
            } => {
                let morph_count = self
                    .active_tab
                    .and_then(|id| self.m3d_scenes.get(&id))
                    .and_then(|(_, s)| s.primitives.get(primitive_index))
                    .map(|p| p.morph_targets.len())
                    .unwrap_or(0);
                if morph_count > 0 {
                    self.m3d_morph_revision = self.m3d_morph_revision.wrapping_add(1);
                    let _ = self.with_active_model3d_mut(|m| {
                        let vec = m
                            .morph_weights
                            .entry(primitive_index)
                            .or_insert_with(|| vec![0.0; morph_count]);
                        if vec.len() < morph_count {
                            vec.resize(morph_count, 0.0);
                        }
                        vec[morph_index] = weight.clamp(0.0, 1.0);
                    });
                }
            }
            Message::Model3DSceneSearchChanged(q) => {
                let _ = self.with_active_model3d_mut(|m| m.scene_search = q);
            }
            Message::Model3DSelectDrawerTab(tab) => {
                let _ = self.with_active_model3d_mut(|m| m.drawer_tab = tab);
            }
            Message::Model3DRequestSnapshot => {
                self.m3d_snapshot_req_id = self.m3d_snapshot_req_id.wrapping_add(1);
            }
            Message::Model3DSnapshotReady { width, height, rgba } => {
                let stem = self
                    .active_entry()
                    .and_then(|e| e.meta.path.file_stem())
                    .and_then(|s| s.to_str())
                    .unwrap_or("model");
                let suggested = format!("{stem}_snapshot.png");
                if let Some(dest) = rfd::FileDialog::new()
                    .set_file_name(&suggested)
                    .add_filter("PNG Image", &["png"])
                    .save_file()
                {
                    let buf = viewer_core::PixelBuffer::new_rgba8(width, height, rgba);
                    match encode_png(&buf) {
                        Ok(bytes) if std::fs::write(&dest, &bytes).is_ok() => {
                            self.show_toast(self.i18n.t("m3d_snapshot_saved").to_string());
                        }
                        _ => {
                            self.show_toast(self.i18n.t("m3d_snapshot_failed").to_string());
                        }
                    }
                }
            }
            Message::Model3DAnimFrame(now) => {
                self.m3d_loading_now = now;
                let dt = self
                    .m3d_last_frame
                    .replace(now)
                    .map(|prev| now.duration_since(prev).as_secs_f32().clamp(0.0, 0.1))
                    .unwrap_or(0.016);
                let has_active_scene = self
                    .active_tab
                    .is_some_and(|id| self.m3d_scenes.contains_key(&id));
                let active_dur = self.active_tab.and_then(|id| {
                    let sc = &self.m3d_scenes.get(&id)?.1;
                    let idx = self.active_entry()?.meta.model3d_state()?.anim_clip.unwrap_or(0);
                    Some(sc.animations.get(idx)?.duration_sec)
                });
                if has_active_scene {
                    let _ = self.with_active_model3d_mut(|m| {
                        if m.turntable {
                            m.cam_yaw += dt * 0.65;
                        }
                        if m.anim_playing {
                            if let Some(dur) = active_dur.filter(|&d| d > 0.001) {
                                let next = m.anim_time + dt * m.anim_speed;
                                if next >= dur {
                                    if m.anim_loop {
                                        m.anim_time = next % dur;
                                    } else {
                                        m.anim_time = dur;
                                        m.anim_playing = false;
                                    }
                                } else {
                                    m.anim_time = next;
                                }
                            }
                        }
                    });
                }
            }
            Message::Model3DOpenLightingMenu => {
                if let (Some(parent), Some(id)) = (self.parent_hwnd, self.active_tab) {
                    let st = self.m3d_studio.get(&id);
                    let active_preset = if st.is_some_and(|s| s.custom_hdri_name.is_some()) {
                        None
                    } else {
                        Some(
                            st.map(|s| s.light_preset)
                                .unwrap_or(StudioLightPreset::StudioSoftbox),
                        )
                    };
                    let show_sky = st.is_some_and(|s| s.show_skybox);
                    if let Some(action) = show_model3d_lighting_menu(
                        parent,
                        active_preset,
                        show_sky,
                        self.theme,
                        &self.i18n,
                    ) {
                        return match action {
                            Model3DLightingAction::Preset(p) => {
                                self.update(Message::Model3DSetLightPreset(p))
                            }
                            Model3DLightingAction::LoadHdri => {
                                self.update(Message::Model3DLoadHdriDialog)
                            }
                            Model3DLightingAction::ToggleSkybox => {
                                self.update(Message::Model3DToggleSkybox)
                            }
                        };
                    }
                }
            }
            Message::Model3DSetLightPreset(preset) => {
                if let Some(id) = self.active_tab {
                    let _ = self.ensure_m3d_default_ibl(preset);
                    self.m3d_ibls.remove(&id);
                    let st = self.m3d_studio.entry(id).or_default();
                    st.light_preset = preset;
                    st.custom_hdri_name = None;
                }
            }
            Message::Model3DLoadHdriDialog => {
                if let Some(file) = rfd::FileDialog::new()
                    .add_filter("HDRI Environment", &["hdr", "exr"])
                    .pick_file()
                {
                    self.load_hdri_for_active_model3d(file);
                }
            }
            Message::Model3DToggleSkybox => {
                if let Some(id) = self.active_tab {
                    let st = self.m3d_studio.entry(id).or_default();
                    st.show_skybox = !st.show_skybox;
                }
            }
            Message::Model3DSetEnvRotation(deg) => {
                if let Some(id) = self.active_tab {
                    self.m3d_studio.entry(id).or_default().env_rotation_deg =
                        deg.clamp(0.0, 360.0);
                }
            }
            Message::Model3DSetEnvExposure(exp) => {
                if let Some(id) = self.active_tab {
                    self.m3d_studio.entry(id).or_default().env_exposure = exp.clamp(0.25, 3.0);
                }
            }
            Message::Model3DToggleStudioSection => {
                if let Some(id) = self.active_tab {
                    let st = self.m3d_studio.entry(id).or_default();
                    st.studio_section_open = !st.studio_section_open;
                }
            }
            Message::Model3DSetClipAxis(axis) => {
                if let Some(id) = self.active_tab {
                    self.m3d_studio.entry(id).or_default().clip_axis = axis;
                }
            }
            Message::Model3DToggleClipFlip => {
                if let Some(id) = self.active_tab {
                    let st = self.m3d_studio.entry(id).or_default();
                    st.clip_flip = !st.clip_flip;
                }
            }
            Message::Model3DSetClipOffset(off) => {
                if let Some(id) = self.active_tab {
                    self.m3d_studio.entry(id).or_default().clip_offset = off.clamp(-1.0, 1.0);
                }
            }
            Message::Model3DSetExplodeFactor(val) => {
                if let Some(id) = self.active_tab {
                    self.m3d_studio.entry(id).or_default().explode_factor = val.clamp(0.0, 1.0);
                }
            }
            Message::Model3DToggleMeasureMode => {
                if let Some(id) = self.active_tab {
                    let st = self.m3d_studio.entry(id).or_default();
                    st.measure_mode = !st.measure_mode;
                }
            }
            Message::Model3DMeasureClick {
                norm_x,
                norm_y,
                aspect,
            } => {
                if let Some(id) = self.active_tab {
                    let hit_opt = (|| {
                        let (_, scene) = self.m3d_scenes.get(&id)?;
                        let entry = self.tabs.iter().find(|t| t.meta.id == id)?;
                        let ms = entry.meta.model3d_state()?;
                        let explode = self
                            .m3d_studio
                            .get(&id)
                            .map(|s| s.explode_factor)
                            .unwrap_or(0.0);
                        let (origin, dir) =
                            screen_to_world_ray(ms, &scene.bounds, norm_x, norm_y, aspect);
                        raycast_scene(
                            scene,
                            &ms.hidden_primitives,
                            origin,
                            dir,
                            ms.up_axis == UpAxis::ZUp,
                            explode,
                        )
                    })();
                    if let Some(hit) = hit_opt {
                        let st = self.m3d_studio.entry(id).or_default();
                        if st.measure_points.len() >= 3 {
                            st.measure_points.clear();
                        }
                        st.measure_points.push(hit.position);
                        st.measure_snapped = hit.snapped;
                    }
                }
            }
            Message::Model3DClearMeasurement => {
                if let Some(id) = self.active_tab {
                    let st = self.m3d_studio.entry(id).or_default();
                    st.measure_points.clear();
                    st.measure_snapped = false;
                }
            }
            Message::Model3DOpenExportMenu => {
                if let Some(parent) = self.parent_hwnd {
                    if let Some(action) =
                        show_model3d_export_menu(parent, self.theme, &self.i18n)
                    {
                        return match action {
                            Model3DExportAction::SnapshotPng => {
                                self.update(Message::Model3DRequestSnapshot)
                            }
                            Model3DExportAction::TurntableMp4 => {
                                self.update(Message::Model3DExportTurntable(
                                    TurntableExportFormat::Mp4,
                                ))
                            }
                            Model3DExportAction::TurntableGif => {
                                self.update(Message::Model3DExportTurntable(
                                    TurntableExportFormat::Gif,
                                ))
                            }
                        };
                    }
                }
            }
            Message::Model3DExportTurntable(format) => {
                if self.m3d_turntable_progress.is_some() {
                    return Task::none();
                }
                let ff = self
                    .ffmpeg_path
                    .clone()
                    .filter(|p| p.exists())
                    .or_else(|| discover_ffmpeg_path(None));
                let Some(ffmpeg_path) = ff else {
                    self.show_toast(self.i18n.t("m3d_ffmpeg_missing").to_string());
                    return Task::none();
                };
                self.ffmpeg_path = Some(ffmpeg_path.clone());
                let Some(id) = self.active_tab else {
                    return Task::none();
                };
                let Some((_, scene)) = self.m3d_scenes.get(&id).cloned() else {
                    return Task::none();
                };
                let Some(mstate) = self
                    .active_entry()
                    .and_then(|e| e.meta.model3d_state())
                    .cloned()
                else {
                    return Task::none();
                };
                let stem = self
                    .active_entry()
                    .and_then(|e| e.meta.path.file_stem())
                    .and_then(|s| s.to_str())
                    .unwrap_or("model");
                let (ext, filter_name) = match format {
                    TurntableExportFormat::Mp4 => ("mp4", "MP4 Video"),
                    TurntableExportFormat::Gif => ("gif", "Animated GIF"),
                };
                let suggested = format!("{stem}_turntable.{ext}");
                if let Some(output_path) = rfd::FileDialog::new()
                    .set_file_name(&suggested)
                    .add_filter(filter_name, &[ext])
                    .save_file()
                {
                    let (ibl_id, ibl) = self.active_m3d_ibl(id);
                    let studio = self.m3d_studio.get(&id).cloned().unwrap_or_default();
                    let cfg = TurntableExportConfig {
                        width: 1280,
                        height: 720,
                        fps: 30,
                        frames: 120,
                        format,
                        output_path,
                        ffmpeg_path,
                        scene,
                        state: mstate,
                        studio,
                        ibl_id,
                        ibl,
                        theme: self.theme,
                    };
                    self.m3d_turntable_progress = Some((0, 120));
                    spawn_turntable_export(cfg, self.m3d_turntable_tx.clone());
                }
            }
            Message::RetryActiveTabModel3DBackend => {
                self.assimp_path = discover_assimp_path(self.assimp_path.as_deref());
                self.blender_path = discover_blender_path(self.blender_path.as_deref());
                self.m3d_scheduler.set_assimp_path(self.assimp_path.clone());
                self.m3d_scheduler
                    .set_blender_path(self.blender_path.clone());
                self.m3d_banner_dismissed = false;
                if let Some(id) = self.active_tab {
                    if let Some(entry) = self.tabs.iter_mut().find(|t| t.meta.id == id) {
                        if entry.is_model3d() {
                            entry.model3d_needs_backend = None;
                            entry.error = None;
                            entry.model3d_loading = true;
                            let now = Instant::now();
                            self.m3d_loading_started.insert(id, now);
                            self.m3d_loading_now = now;
                            let path = entry.meta.path.clone();
                            let fmt = entry.meta.model3d_format.unwrap_or(Model3DFormat::Glb);
                            let req_id = self.m3d_scheduler.schedule_load(id, path, fmt);
                            self.m3d_active_req_id.insert(id, req_id);
                        }
                    }
                }
            }
            Message::DismissModel3DBanner => {
                self.m3d_banner_dismissed = true;
            }
            Message::GlobalFind => {
                return self.handle_global_find();
            }
            Message::DataCodeSetViewMode(mode) => {
                if let Some(id) = self.with_active_data_code_mut(|d| {
                    d.view_mode = mode;
                }) {
                    self.dc_scroll_y = 0.0;
                    self.dc_highlights.clear();
                    self.dc_md_highlights.clear();
                    self.refresh_dc_derived_state(id);
                }
            }
            Message::DataCodeToggleWrap => {
                let _ = self.with_active_data_code_mut(|d| {
                    d.wrap_lines = !d.wrap_lines;
                });
            }
            Message::DataCodeFontScaleStep(delta) => {
                if let Some(id) = self.with_active_data_code_mut(|d| {
                    d.set_font_scale(d.font_scale + delta);
                }) {
                    self.refresh_dc_visible_highlights(id);
                }
            }
            Message::DataCodeFormatPretty => {
                let Some(id) = self.active_tab else {
                    return Task::none();
                };
                if let Some(data) = self.dc_cache.get(&id).cloned() {
                    match pretty_format_json_or_xml(data.format, &data.text) {
                        Ok(formatted) => {
                            let mut updated = (*data).clone();
                            updated.line_starts = viewer_core::build_line_starts(&formatted);
                            updated.text = formatted;
                            updated.metadata.line_count = updated.line_starts.len();
                            self.store_dc_cache(id, Arc::new(updated));
                            self.dc_highlights.clear();
                            self.refresh_dc_visible_highlights(id);
                            self.show_toast(self.i18n.t("dc_formatted_toast").to_string());
                        }
                        Err(_) => {
                            self.show_toast(self.i18n.t("dc_format_error_toast").to_string());
                        }
                    }
                }
            }
            Message::DataCodeCopyAll => {
                if let Some(id) = self.active_tab {
                    if let Some(txt) = self.dc_cache.get(&id).map(|d| d.text.clone()) {
                        self.copy_text_to_clipboard(txt);
                    }
                }
            }
            Message::DataCodeCopyPretty => {
                if let Some(id) = self.active_tab {
                    if let Some(data) = self.dc_cache.get(&id) {
                        let txt = pretty_format_json_or_xml(data.format, &data.text)
                            .unwrap_or_else(|_| data.text.clone());
                        self.copy_text_to_clipboard(txt);
                    }
                }
            }
            Message::DataCodeOpenSheetMenu => {
                if let (Some(parent), Some(id)) = (self.parent_hwnd, self.active_tab) {
                    let names: Vec<String> = self
                        .dc_cache
                        .get(&id)
                        .map(|d| {
                            if d.format.is_sqlite() {
                                d.sqlite_info
                                    .as_ref()
                                    .map(|s| s.tables.iter().map(|t| t.name.clone()).collect())
                                    .unwrap_or_default()
                            } else {
                                d.sheets.iter().map(|s| s.name.clone()).collect()
                            }
                        })
                        .unwrap_or_default();
                    let active_name = self
                        .active_entry()
                        .and_then(|e| e.meta.data_code_state())
                        .and_then(|d| d.selected_sheet_or_table.clone())
                        .or_else(|| names.first().cloned());
                    if let Some(chosen) = show_data_sheet_menu(
                        parent,
                        &names,
                        active_name.as_deref(),
                        self.theme,
                    ) {
                        return self.update(Message::DataCodeSelectSheet(chosen));
                    }
                }
            }
            Message::DataCodeSelectSheet(name) => {
                let mut sqlite_req: Option<(TabId, PathBuf, String)> = None;
                if let Some(id) = self.with_active_data_code_mut(|d| {
                    d.selected_sheet_or_table = Some(name.clone());
                    d.selected_cell = None;
                    d.sort_col = None;
                    d.sort_dir = SortDir::None;
                }) {
                    self.dc_sqlite_offset = 0;
                    self.dc_scroll_y = 0.0;
                    if let Some(entry) = self.tabs.iter().find(|t| t.meta.id == id) {
                        if self.dc_cache.get(&id).is_some_and(|d| d.format.is_sqlite()) {
                            sqlite_req = Some((id, entry.meta.path.clone(), name.clone()));
                        }
                    }
                    if let Some((tid, path, tbl)) = sqlite_req {
                        self.dc_scheduler.schedule_sqlite_window(
                            tid,
                            path,
                            tbl,
                            0,
                            DEFAULT_SQLITE_WINDOW_LIMIT,
                            None,
                            None,
                            SortDir::None,
                        );
                    } else {
                        self.refresh_dc_derived_state(id);
                    }
                }
            }
            Message::DataCodeFilterChanged(q) => {
                let mut sqlite_req: Option<(TabId, PathBuf, String, Option<usize>, SortDir)> = None;
                if let Some(id) = self.with_active_data_code_mut(|d| {
                    d.filter_query = q.clone();
                    d.selected_cell = None;
                }) {
                    self.dc_sqlite_offset = 0;
                    self.dc_scroll_y = 0.0;
                    if let Some(entry) = self.tabs.iter().find(|t| t.meta.id == id) {
                        if self.dc_cache.get(&id).is_some_and(|d| d.format.is_sqlite()) {
                            let tbl = entry
                                .meta
                                .data_code_state()
                                .and_then(|d| d.selected_sheet_or_table.clone())
                                .or_else(|| {
                                    self.dc_cache
                                        .get(&id)
                                        .and_then(|d| d.outline.first().map(|o| o.title.clone()))
                                });
                            if let (Some(tbl_name), Some(ds)) = (tbl, entry.meta.data_code_state())
                            {
                                sqlite_req = Some((
                                    id,
                                    entry.meta.path.clone(),
                                    tbl_name,
                                    ds.sort_col,
                                    ds.sort_dir,
                                ));
                            }
                        }
                    }
                    if let Some((tid, path, tbl, sc, sd)) = sqlite_req {
                        let filt = (!q.trim().is_empty()).then_some(q);
                        self.dc_scheduler.schedule_sqlite_window(
                            tid,
                            path,
                            tbl,
                            0,
                            DEFAULT_SQLITE_WINDOW_LIMIT,
                            filt,
                            sc,
                            sd,
                        );
                    } else {
                        self.refresh_dc_derived_state(id);
                    }
                }
            }
            Message::DataCodeSortColumn(col) => {
                struct SqliteWindowReq {
                    tab_id: TabId,
                    path: PathBuf,
                    table: String,
                    filter: Option<String>,
                    sort_col: Option<usize>,
                    sort_dir: SortDir,
                }
                let mut sqlite_req: Option<SqliteWindowReq> = None;
                if let Some(id) = self.with_active_data_code_mut(|d| {
                    d.toggle_sort(col);
                }) {
                    self.dc_sqlite_offset = 0;
                    if let Some(entry) = self.tabs.iter().find(|t| t.meta.id == id) {
                        if self.dc_cache.get(&id).is_some_and(|d| d.format.is_sqlite()) {
                            let tbl = entry
                                .meta
                                .data_code_state()
                                .and_then(|d| d.selected_sheet_or_table.clone())
                                .or_else(|| {
                                    self.dc_cache
                                        .get(&id)
                                        .and_then(|d| d.outline.first().map(|o| o.title.clone()))
                                });
                            if let (Some(tbl_name), Some(ds)) = (tbl, entry.meta.data_code_state())
                            {
                                let filt = (!ds.filter_query.trim().is_empty())
                                    .then(|| ds.filter_query.clone());
                                sqlite_req = Some(SqliteWindowReq {
                                    tab_id: id,
                                    path: entry.meta.path.clone(),
                                    table: tbl_name,
                                    filter: filt,
                                    sort_col: ds.sort_col,
                                    sort_dir: ds.sort_dir,
                                });
                            }
                        }
                    }
                    if let Some(req) = sqlite_req {
                        self.dc_scheduler.schedule_sqlite_window(
                            req.tab_id,
                            req.path,
                            req.table,
                            0,
                            DEFAULT_SQLITE_WINDOW_LIMIT,
                            req.filter,
                            req.sort_col,
                            req.sort_dir,
                        );
                    } else {
                        self.refresh_dc_derived_state(id);
                    }
                }
            }
            Message::DataCodeSelectCell(cell) => {
                let _ = self.with_active_data_code_mut(|d| {
                    d.selected_cell = cell;
                });
            }
            Message::DataCodeCopyCell => {
                let val = self.active_tab.and_then(|id| {
                    let data = self.dc_cache.get(&id)?;
                    let ds = self.active_entry()?.meta.data_code_state()?;
                    let (r, c) = ds.selected_cell?;
                    let sh = resolve_active_sheet(data, ds.selected_sheet_or_table.as_deref());
                    sh.rows.get(r)?.get(c).cloned()
                });
                if let Some(txt) = val {
                    self.copy_text_to_clipboard(txt);
                }
            }
            Message::DataCodeCopyRow => {
                let csv_line = self.active_tab.and_then(|id| {
                    let data = self.dc_cache.get(&id)?;
                    let ds = self.active_entry()?.meta.data_code_state()?;
                    let (r, _) = ds.selected_cell?;
                    let sh = resolve_active_sheet(data, ds.selected_sheet_or_table.as_deref());
                    let row_cells = sh.rows.get(r)?;
                    Some(format_row_csv(row_cells))
                });
                if let Some(txt) = csv_line {
                    self.copy_text_to_clipboard(txt);
                }
            }
            Message::DataCodeExpandAll => {
                if let Some(id) = self.active_tab {
                    let all_paths = self
                        .dc_cache
                        .get(&id)
                        .and_then(|d| d.tree.as_ref())
                        .map(collect_all_expandable_paths)
                        .unwrap_or_default();
                    let _ = self.with_active_data_code_mut(|d| {
                        d.expanded_tree_paths = all_paths;
                        d.expanded_tree_paths.insert("$".to_string());
                    });
                    self.refresh_dc_derived_state(id);
                }
            }
            Message::DataCodeCollapseAll => {
                if let Some(id) = self.with_active_data_code_mut(|d| {
                    d.expanded_tree_paths.clear();
                    d.expanded_tree_paths.insert("$".to_string());
                }) {
                    self.dc_scroll_y = 0.0;
                    self.refresh_dc_derived_state(id);
                }
            }
            Message::DataCodeToggleTreePath(path) => {
                if let Some(id) = self.with_active_data_code_mut(|d| {
                    if !d.expanded_tree_paths.remove(&path) {
                        d.expanded_tree_paths.insert(path);
                    }
                }) {
                    self.refresh_dc_derived_state(id);
                }
            }
            Message::DataCodeScrolled(scroll_y, viewport_h) => {
                self.dc_scroll_y = scroll_y.max(0.0);
                if viewport_h.is_finite() && viewport_h > 32.0 {
                    self.dc_viewport_h = viewport_h;
                }
                if let Some(id) = self.active_tab {
                    if self.active_entry().is_some_and(TabEntry::is_data_code) {
                        self.refresh_dc_visible_highlights(id);
                    }
                }
            }
            Message::DataCodeGoToLineChanged(s) => {
                let _ = self.with_active_data_code_mut(|d| {
                    d.go_to_line_input = s;
                });
            }
            Message::DataCodeGoToLineSubmit => {
                let Some(id) = self.active_tab else {
                    return Task::none();
                };
                let parsed = self
                    .active_entry()
                    .and_then(|e| e.meta.data_code_state())
                    .and_then(|d| d.go_to_line_input.trim().parse::<usize>().ok());
                if let Some(one_based) = parsed.filter(|&n| n >= 1) {
                    let target_line = one_based - 1;
                    let line_h = self
                        .active_entry()
                        .and_then(|e| e.meta.data_code_state())
                        .map(|d| data_code_line_height(d.font_scale))
                        .unwrap_or(20.0);
                    let y = (target_line as f32) * line_h;
                    self.dc_scroll_y = y;
                    self.refresh_dc_visible_highlights(id);
                    return scrollable::scroll_to(
                        data_code_scroll_id(id),
                        scrollable::AbsoluteOffset { x: 0.0, y },
                    );
                }
            }
            Message::DataCodeFocusGoToLine => {
                if self.active_entry().is_some_and(TabEntry::is_data_code) {
                    return text_input::focus(data_code_goto_line_input_id());
                }
            }
            Message::DataCodeSelectDrawerTab(tab) => {
                let _ = self.with_active_data_code_mut(|d| {
                    d.drawer_tab = tab;
                });
            }
            Message::DataCodeSearchQueryChanged(q) => {
                let _ = self.with_active_data_code_mut(|d| {
                    if d.search_query != q {
                        d.search_query = q;
                        d.search_hits.clear();
                        d.active_hit = 0;
                    }
                });
            }
            Message::DataCodeToggleCaseSensitive => {
                let _ = self.with_active_data_code_mut(|d| {
                    d.case_sensitive = !d.case_sensitive;
                    d.search_hits.clear();
                    d.active_hit = 0;
                });
            }
            Message::DataCodeSearchCancel => {
                let _ = self.dc_scheduler.cancel_search();
                if let Some(entry) = self.active_entry_mut() {
                    entry.data_code_searching = false;
                }
            }
            Message::DataCodeSearchSubmit => {
                let Some(id) = self.active_tab else {
                    return Task::none();
                };
                let has_existing_hits = self.active_entry().is_some_and(|e| {
                    e.is_data_code()
                        && !e.data_code_searching
                        && e.meta.data_code_state().is_some_and(|d| {
                            !d.search_hits.is_empty() && !d.search_query.trim().is_empty()
                        })
                });
                if has_existing_hits {
                    if self.modifiers.shift() {
                        return self.update(Message::DataCodeSearchPrevHit);
                    }
                    return self.update(Message::DataCodeSearchNextHit);
                }
                let Some(data) = self.dc_cache.get(&id).cloned() else {
                    return Task::none();
                };
                let (query, case_sens, view_mode, active_sheet_name) = {
                    let Some(ds) = self.active_entry().and_then(|e| e.meta.data_code_state())
                    else {
                        return Task::none();
                    };
                    (
                        ds.search_query.clone(),
                        ds.case_sensitive,
                        ds.view_mode,
                        ds.selected_sheet_or_table.clone(),
                    )
                };
                if query.trim().is_empty() {
                    return Task::none();
                }

                // Inline search for Markdown / Tree / Table; background rayon search for large text/code
                if view_mode == DataCodeViewMode::Primary && data.format.is_markdown() {
                    if let Some(md) = data.markdown.as_ref() {
                        let hits = search_markdown(md, &query, case_sens);
                        let _ = self.with_active_data_code_mut(|d| {
                            d.search_hits = hits;
                            d.active_hit = 0;
                        });
                    }
                } else if view_mode == DataCodeViewMode::Primary
                    && data.format.is_tree_format()
                    && data.tree.is_some()
                {
                    if let Some(tree) = data.tree.as_ref() {
                        let hits = search_tree_nodes(tree, &query, case_sens);
                        let _ = self.with_active_data_code_mut(|d| {
                            d.search_hits = hits;
                            d.active_hit = 0;
                        });
                    }
                } else if view_mode == DataCodeViewMode::Primary
                    && data.format.is_tabular()
                    && !data.sheets.is_empty()
                {
                    let sheet = resolve_active_sheet(&data, active_sheet_name.as_deref());
                    let needle = if case_sens {
                        query.clone()
                    } else {
                        query.to_lowercase()
                    };
                    let mut hits = Vec::new();
                    for (r_i, row_cells) in sheet.rows.iter().enumerate() {
                        for (c_i, cell) in row_cells.iter().enumerate() {
                            let hay = if case_sens {
                                cell.clone()
                            } else {
                                cell.to_lowercase()
                            };
                            if hay.contains(&needle) {
                                hits.push(viewer_core::DataSearchHit {
                                    line_index: None,
                                    row_index: Some(r_i),
                                    col_index: Some(c_i),
                                    char_offset: 0,
                                    snippet: cell.chars().take(80).collect(),
                                });
                                if hits.len() >= 1000 {
                                    break;
                                }
                            }
                        }
                        if hits.len() >= 1000 {
                            break;
                        }
                    }
                    let has_hit = !hits.is_empty();
                    let _ = self.with_active_data_code_mut(|d| {
                        d.search_hits = hits;
                        d.active_hit = 0;
                    });
                    if has_hit {
                        return self.update(Message::DataCodeSearchJumpHit(0));
                    }
                } else {
                    if let Some(entry) = self.active_entry_mut() {
                        entry.data_code_searching = true;
                        let ds = entry.meta.data_code_state_mut();
                        ds.search_hits.clear();
                        ds.active_hit = 0;
                    }
                    self.dc_scheduler.schedule_text_search(
                        id,
                        Arc::new(data.text.clone()),
                        Arc::new(data.line_starts.clone()),
                        query,
                        case_sens,
                    );
                }
            }
            Message::DataCodeSearchNextHit => {
                let target = self.active_entry().and_then(|e| {
                    let ds = e.meta.data_code_state()?;
                    (!ds.search_hits.is_empty()).then(|| (ds.active_hit + 1) % ds.search_hits.len())
                });
                if let Some(idx) = target {
                    return self.update(Message::DataCodeSearchJumpHit(idx));
                }
            }
            Message::DataCodeSearchPrevHit => {
                let target = self.active_entry().and_then(|e| {
                    let ds = e.meta.data_code_state()?;
                    let len = ds.search_hits.len();
                    (len > 0).then(|| (ds.active_hit + len - 1) % len)
                });
                if let Some(idx) = target {
                    return self.update(Message::DataCodeSearchJumpHit(idx));
                }
            }
            Message::DataCodeSearchJumpHit(hit_idx) => {
                let Some(id) = self.active_tab else {
                    return Task::none();
                };
                let mut scroll_target: Option<f32> = None;
                let mut hit_row_idx: Option<usize> = None;
                if let Some(ds) = self.active_entry_mut().map(|e| e.meta.data_code_state_mut()) {
                    if let Some(hit) = ds.search_hits.get(hit_idx) {
                        ds.active_hit = hit_idx;
                        if let (Some(ri), Some(ci)) = (hit.row_index, hit.col_index) {
                            hit_row_idx = Some(ri);
                            ds.selected_cell = Some((ri, ci));
                        } else if let Some(li) = hit.line_index {
                            let row_h = if ds.view_mode == DataCodeViewMode::Primary
                                && ds.format.is_tree_format()
                            {
                                DC_TREE_ROW_HEIGHT
                            } else {
                                data_code_line_height(ds.font_scale)
                            };
                            scroll_target = Some((li as f32) * row_h);
                        }
                    }
                }
                if let Some(ri) = hit_row_idx {
                    let pos = self
                        .dc_table_indices
                        .iter()
                        .position(|&r| r == ri)
                        .unwrap_or(0);
                    scroll_target = Some((pos as f32) * DC_TABLE_ROW_HEIGHT);
                }
                if let Some(y) = scroll_target {
                    self.dc_scroll_y = y;
                    self.refresh_dc_visible_highlights(id);
                    return scrollable::scroll_to(
                        data_code_scroll_id(id),
                        scrollable::AbsoluteOffset { x: 0.0, y },
                    );
                }
            }
            Message::DataCodeOutlineJump {
                line_index,
                sheet_or_table,
                tree_path,
            } => {
                if let Some(sheet) = sheet_or_table {
                    return self.update(Message::DataCodeSelectSheet(sheet));
                }
                let Some(id) = self.active_tab else {
                    return Task::none();
                };
                if let Some(path) = tree_path {
                    if let Some(pos) = self.dc_flat_tree.iter().position(|r| r.path == path) {
                        let y = (pos as f32) * DC_TREE_ROW_HEIGHT;
                        self.dc_scroll_y = y;
                        return scrollable::scroll_to(
                            data_code_scroll_id(id),
                            scrollable::AbsoluteOffset { x: 0.0, y },
                        );
                    }
                }
                if let Some(li) = line_index {
                    let line_h = self
                        .active_entry()
                        .and_then(|e| e.meta.data_code_state())
                        .map(|d| data_code_line_height(d.font_scale))
                        .unwrap_or(20.0);
                    let y = (li as f32) * line_h;
                    self.dc_scroll_y = y;
                    self.refresh_dc_visible_highlights(id);
                    return scrollable::scroll_to(
                        data_code_scroll_id(id),
                        scrollable::AbsoluteOffset { x: 0.0, y },
                    );
                }
            }
            Message::DataCodeSqlitePage(delta) => {
                let Some(id) = self.active_tab else {
                    return Task::none();
                };
                let Some(entry) = self.tabs.iter().find(|t| t.meta.id == id) else {
                    return Task::none();
                };
                let Some(data) = self.dc_cache.get(&id) else {
                    return Task::none();
                };
                let Some(ds) = entry.meta.data_code_state() else {
                    return Task::none();
                };
                if !data.format.is_sqlite() || data.sheets.is_empty() {
                    return Task::none();
                }
                let sheet = resolve_active_sheet(data, ds.selected_sheet_or_table.as_deref());
                let max_offset = sheet.total_rows.saturating_sub(1);
                let step = DEFAULT_SQLITE_WINDOW_LIMIT as isize;
                let next_off = (self.dc_sqlite_offset as isize + delta * step)
                    .clamp(0, max_offset as isize) as usize;
                let tbl = sheet.name.clone();
                let filt = (!ds.filter_query.trim().is_empty()).then(|| ds.filter_query.clone());
                self.dc_sqlite_offset = next_off;
                self.dc_scroll_y = 0.0;
                self.dc_scheduler.schedule_sqlite_window(
                    id,
                    entry.meta.path.clone(),
                    tbl,
                    next_off,
                    DEFAULT_SQLITE_WINDOW_LIMIT,
                    filt,
                    ds.sort_col,
                    ds.sort_dir,
                );
            }
            Message::ModifiersChanged(mods) => {
                self.modifiers = mods;
            }
            Message::GlobalWheelScrolled(dy) => {
                if self.modifiers.command() {
                    if self.active_entry().is_some_and(TabEntry::is_document) {
                        let is_office = self
                            .active_entry()
                            .and_then(|e| e.meta.document_state())
                            .is_some_and(|d| d.format.is_office());
                        if is_office {
                            return self.update(Message::DocFontScaleStep(if dy > 0.0 {
                                0.1
                            } else {
                                -0.1
                            }));
                        }
                        return self.update(Message::DocZoomStep(if dy > 0.0 {
                            0.15
                        } else {
                            -0.15
                        }));
                    } else if self.active_entry().is_some_and(TabEntry::is_data_code) {
                        return self.update(Message::DataCodeFontScaleStep(if dy > 0.0 {
                            0.1
                        } else {
                            -0.1
                        }));
                    }
                }
            }

            // Archive & Disk Image controls
            Message::ArchiveNavigateDir(dir) => {
                self.archive_columns_menu_open = false;
                self.archive_more_menu_open = false;
                if let Some(id) = self.with_active_archive_mut(|a| {
                    a.flat_mode = false;
                    a.current_dir = dir;
                    a.scroll_offset_y = 0.0;
                    a.scroll_anchor_id = None;
                    a.selected_ids.clear();
                    a.active_entry_id = None;
                }) {
                    self.archive_segment_start.remove(&id);
                    self.schedule_archive_query(id);
                    return scrollable::scroll_to(
                        archive_scroll_id(id),
                        scrollable::AbsoluteOffset { x: 0.0, y: 0.0 },
                    );
                }
            }
            Message::ArchiveNavigateUp => {
                self.archive_columns_menu_open = false;
                self.archive_more_menu_open = false;
                if let Some(id) = self.with_active_archive_mut(|a| {
                    if a.navigate_up() {
                        a.selected_ids.clear();
                        a.active_entry_id = None;
                    }
                }) {
                    self.archive_segment_start.remove(&id);
                    self.schedule_archive_query(id);
                    return scrollable::scroll_to(
                        archive_scroll_id(id),
                        scrollable::AbsoluteOffset { x: 0.0, y: 0.0 },
                    );
                }
            }
            Message::ArchiveToggleFlatMode => {
                self.archive_more_menu_open = false;
                if let Some(id) = self.with_active_archive_mut(|a| {
                    a.flat_mode = !a.flat_mode;
                    a.scroll_offset_y = 0.0;
                    a.scroll_anchor_id = None;
                }) {
                    self.archive_segment_start.remove(&id);
                    self.schedule_archive_query(id);
                    return scrollable::scroll_to(
                        archive_scroll_id(id),
                        scrollable::AbsoluteOffset { x: 0.0, y: 0.0 },
                    );
                }
            }
            Message::ArchiveSortBy(key) => {
                if let Some(id) = self.with_active_archive_mut(|a| {
                    if a.sort_key == key {
                        a.sort_ascending = !a.sort_ascending;
                    } else {
                        a.sort_key = key;
                        a.sort_ascending = matches!(key, ArchiveSortKey::Name | ArchiveSortKey::Method);
                    }
                    a.scroll_offset_y = 0.0;
                }) {
                    self.archive_segment_start.remove(&id);
                    self.schedule_archive_query(id);
                    return scrollable::scroll_to(
                        archive_scroll_id(id),
                        scrollable::AbsoluteOffset { x: 0.0, y: 0.0 },
                    );
                }
            }
            Message::ArchiveRowClick(entry_id) => {
                self.archive_columns_menu_open = false;
                self.archive_more_menu_open = false;
                let Some(tab_id) = self.active_tab else {
                    return Task::none();
                };
                let now = Instant::now();
                let is_double = self.archive_last_click.is_some_and(|(tid, prev_id, ts)| {
                    tid == tab_id && prev_id == entry_id && now.duration_since(ts).as_millis() <= 400
                });
                self.archive_last_click = if is_double {
                    None
                } else {
                    Some((tab_id, entry_id, now))
                };

                let ctrl = self.modifiers.command();
                let shift = self.modifiers.shift();
                let mut open_dir: Option<String> = None;
                let mut peek_file = false;
                if let Some(tab) = self.tabs.iter_mut().find(|t| t.meta.id == tab_id) {
                    if tab.is_archive() {
                        let a = tab.meta.archive_state_mut();
                        if is_double {
                            if let Some(idx) = a.index.as_ref() {
                                if idx.is_dir(entry_id) {
                                    open_dir = Some(idx.path_of(entry_id).to_string());
                                } else {
                                    peek_file = true;
                                }
                            }
                        } else if shift {
                            let anchor = self
                                .archive_selection_anchor
                                .get(&tab_id)
                                .copied()
                                .unwrap_or(entry_id);
                            let p0 = a.visible_ids.iter().position(|&id| id == anchor);
                            let p1 = a.visible_ids.iter().position(|&id| id == entry_id);
                            if let (Some(i0), Some(i1)) = (p0, p1) {
                                let (lo, hi) = if i0 <= i1 { (i0, i1) } else { (i1, i0) };
                                a.selected_ids.clear();
                                for &id in &a.visible_ids[lo..=hi] {
                                    a.selected_ids.insert(id);
                                }
                            } else {
                                a.selected_ids.insert(entry_id);
                            }
                            a.active_entry_id = Some(entry_id);
                            a.scroll_anchor_id = Some(entry_id);
                        } else if ctrl {
                            if !a.selected_ids.remove(&entry_id) {
                                a.selected_ids.insert(entry_id);
                            }
                            a.active_entry_id = Some(entry_id);
                            a.scroll_anchor_id = Some(entry_id);
                            self.archive_selection_anchor.insert(tab_id, entry_id);
                        } else {
                            a.selected_ids.clear();
                            a.selected_ids.insert(entry_id);
                            a.active_entry_id = Some(entry_id);
                            a.scroll_anchor_id = Some(entry_id);
                            self.archive_selection_anchor.insert(tab_id, entry_id);
                        }
                    }
                }
                if let Some(dir) = open_dir {
                    return self.update(Message::ArchiveNavigateDir(dir));
                }
                if peek_file {
                    self.trigger_archive_peek(tab_id, entry_id);
                }
            }
            Message::ArchiveScrolled(scroll_y, viewport_h) => {
                self.archive_list_vp_h = viewport_h.max(64.0);
                let _ = self.with_active_archive_mut(|a| {
                    a.scroll_offset_y = scroll_y.max(0.0);
                });
            }
            Message::ArchiveJumpSegment(seg_start) => {
                if let Some(tab_id) = self.active_tab {
                    self.archive_segment_start.insert(tab_id, seg_start);
                    let _ = self.with_active_archive_mut(|a| {
                        a.scroll_offset_y = 0.0;
                    });
                    return scrollable::scroll_to(
                        archive_scroll_id(tab_id),
                        scrollable::AbsoluteOffset { x: 0.0, y: 0.0 },
                    );
                }
            }
            Message::ArchiveSearchQueryChanged(q) => {
                if let Some(tab_id) = self.active_tab {
                    let was_empty = self
                        .tabs
                        .iter()
                        .find(|t| t.meta.id == tab_id)
                        .and_then(|t| t.meta.archive_state())
                        .is_some_and(|a| a.search_query.is_empty());
                    if was_empty && !q.is_empty() {
                        let prior = self
                            .tabs
                            .iter()
                            .find(|t| t.meta.id == tab_id)
                            .and_then(|t| t.meta.archive_state())
                            .and_then(|a| a.scroll_anchor_id);
                        self.archive_pre_search_anchor.insert(tab_id, prior);
                    }
                    let cleared = q.is_empty();
                    let restored_anchor = if cleared {
                        self.archive_pre_search_anchor.remove(&tab_id).flatten()
                    } else {
                        None
                    };
                    let _ = self.with_active_archive_mut(|a| {
                        a.search_query = q;
                        if cleared {
                            a.active_entry_id = restored_anchor.or(a.active_entry_id);
                            a.scroll_anchor_id = restored_anchor.or(a.scroll_anchor_id);
                        } else {
                            a.scroll_offset_y = 0.0;
                        }
                    });
                    self.archive_segment_start.remove(&tab_id);
                    // Typing NEVER cancels extraction — schedule_query uses ArchiveOp::Query only!
                    self.schedule_archive_query(tab_id);
                }
            }
            Message::ArchiveClearSearch => {
                return self.update(Message::ArchiveSearchQueryChanged(String::new()));
            }
            Message::ArchiveSelectDrawerTab(tab) => {
                let _ = self.with_active_archive_mut(|a| {
                    a.drawer_tab = tab;
                });
            }
            Message::ArchiveToggleColumnsMenu => {
                self.archive_more_menu_open = false;
                self.archive_columns_menu_open = !self.archive_columns_menu_open;
            }
            Message::ArchiveToggleColumn(key) => {
                let _ = self.with_active_archive_mut(|a| match key {
                    ArchiveSortKey::Size => a.columns.size = !a.columns.size,
                    ArchiveSortKey::Packed => a.columns.packed = !a.columns.packed,
                    ArchiveSortKey::Ratio => a.columns.ratio = !a.columns.ratio,
                    ArchiveSortKey::Modified => a.columns.modified = !a.columns.modified,
                    ArchiveSortKey::Method => a.columns.method = !a.columns.method,
                    ArchiveSortKey::Crc32 => a.columns.crc32 = !a.columns.crc32,
                    ArchiveSortKey::Name => {}
                });
            }
            Message::ArchiveToggleMoreMenu => {
                self.archive_columns_menu_open = false;
                self.archive_more_menu_open = !self.archive_more_menu_open;
            }
            Message::ArchiveClosePopovers => {
                self.archive_columns_menu_open = false;
                self.archive_more_menu_open = false;
            }
            Message::ArchivePeekActive => {
                self.archive_more_menu_open = false;
                if let Some(tab_id) = self.active_tab {
                    let active_id = self
                        .tabs
                        .iter()
                        .find(|t| t.meta.id == tab_id)
                        .and_then(|t| t.meta.archive_state())
                        .and_then(|a| a.active_entry_id);
                    if let Some(eid) = active_id {
                        self.trigger_archive_peek(tab_id, eid);
                    }
                }
            }
            Message::ArchivePeekEntry(entry_id) => {
                if let Some(tab_id) = self.active_tab {
                    self.trigger_archive_peek(tab_id, entry_id);
                }
            }
            Message::ArchiveCancelPeek => {
                if let Some(tab_id) = self.active_tab {
                    self.archive_scheduler.cancel_op(tab_id, ArchiveOp::Peek);
                    let _ = self.with_active_archive_mut(|a| {
                        a.is_peeking = false;
                    });
                }
            }
            Message::ArchiveExtractSelected => {
                self.archive_more_menu_open = false;
                if let Some(tab_id) = self.active_tab {
                    let ids = self
                        .tabs
                        .iter()
                        .find(|t| t.meta.id == tab_id)
                        .and_then(|t| t.meta.archive_state())
                        .map(|a| a.selected_ids.iter().copied().collect::<Vec<_>>())
                        .unwrap_or_default();
                    if !ids.is_empty() {
                        self.trigger_archive_extract(tab_id, Some(ids));
                    }
                }
            }
            Message::ArchiveExtractAll => {
                self.archive_more_menu_open = false;
                if let Some(tab_id) = self.active_tab {
                    self.trigger_archive_extract(tab_id, None);
                }
            }
            Message::ArchiveExtractEntry(entry_id) => {
                if let Some(tab_id) = self.active_tab {
                    self.trigger_archive_extract(tab_id, Some(vec![entry_id]));
                }
            }
            Message::ArchiveCancelExtract => {
                if let Some(tab_id) = self.active_tab {
                    self.archive_cancelling_extract.insert(tab_id);
                    self.archive_scheduler.cancel_op(tab_id, ArchiveOp::Extract);
                }
            }
            Message::ArchivePasswordInputChanged(pw) => {
                if let Some(tab_id) = self.active_tab {
                    self.archive_password_inputs.insert(tab_id, pw);
                }
            }
            Message::ArchivePasswordSubmit => {
                if let Some(tab_id) = self.active_tab {
                    let pw = self.archive_password_inputs.remove(&tab_id).unwrap_or_default();
                    if let Some(tab) = self.tabs.iter_mut().find(|t| t.meta.id == tab_id) {
                        if tab.is_archive() {
                            let a = tab.meta.archive_state_mut();
                            a.set_password(pw);
                        }
                    }
                    self.schedule_archive_list(tab_id, true);
                }
            }
            Message::ArchivePasswordCancel => {
                if let Some(tab_id) = self.active_tab {
                    self.zeroize_password_draft(tab_id);
                    let _ = self.with_active_archive_mut(|a| {
                        a.clear_password();
                        a.is_unlocking = false;
                        a.password_required = false;
                        a.password_wrong = false;
                        a.status_code = Some(ArchiveStatusCode::Cancelled);
                    });
                }
            }
            Message::ArchiveCancelLoading => {
                if let Some(tab_id) = self.active_tab {
                    self.archive_scheduler.cancel_op(tab_id, ArchiveOp::List);
                    self.archive_loading_started.remove(&tab_id);
                    let _ = self.with_active_archive_mut(|a| {
                        a.is_loading = false;
                        a.is_unlocking = false;
                        a.status_code = Some(ArchiveStatusCode::Cancelled);
                    });
                }
            }
            Message::ArchiveRefresh => {
                if let Some(tab_id) = self.active_tab {
                    self.archive_segment_start.remove(&tab_id);
                    self.schedule_archive_list(tab_id, false);
                }
            }
            Message::ArchiveDismissNotice => {
                let _ = self.with_active_archive_mut(|a| {
                    a.last_extract_summary = None;
                    if a.index.is_some() {
                        a.status_code = None;
                    }
                });
            }
            Message::ArchiveRetryBackend => {
                self.sevenz_path = discover_sevenz_path(self.sevenz_path.as_deref());
                self.archive_scheduler
                    .set_sevenz_path(self.sevenz_path.clone());
                if let Some(tab_id) = self.active_tab {
                    self.schedule_archive_list(tab_id, false);
                }
            }
            Message::ArchiveDismissBackendBanner => {
                let _ = self.with_active_archive_mut(|a| {
                    a.backend_banner_dismissed = true;
                });
            }
            Message::ArchiveStartSha256 => {
                if let Some(tab_id) = self.active_tab {
                    let Some(tab) = self.tabs.iter_mut().find(|t| t.meta.id == tab_id) else {
                        return Task::none();
                    };
                    if tab.is_archive() {
                        let path = tab.meta.path.clone();
                        let rev = {
                            let a = tab.meta.archive_state_mut();
                            a.is_hashing = true;
                            a.sha256 = None;
                            a.revision
                        };
                        let gen = self.archive_scheduler.schedule_sha256(tab_id, rev, path);
                        self.archive_pending_revisions
                            .insert((tab_id, ArchiveOp::Hash), (rev, gen));
                    }
                }
            }
            Message::ArchiveCancelSha256 => {
                if let Some(tab_id) = self.active_tab {
                    self.archive_scheduler.cancel_op(tab_id, ArchiveOp::Hash);
                    let _ = self.with_active_archive_mut(|a| {
                        a.is_hashing = false;
                    });
                }
            }

            // Font Studio controls
            Message::FontSetViewMode(mode) => {
                let _ = self.with_active_font_mut(|f| {
                    f.view_mode = mode;
                });
                if mode == FontViewMode::Anatomy {
                    self.refresh_active_font_outline();
                }
            }
            Message::FontSelectDrawerTab(tab) => {
                self.inspector_open = true;
                let _ = self.with_active_font_mut(|f| {
                    f.drawer_tab = tab;
                });
                self.sync_video_host_layout();
            }
            Message::FontSelectFace(idx) => {
                let _ = self.with_active_font_mut(|f| {
                    f.set_active_face(idx);
                });
                if let Some(tab_id) = self.active_tab {
                    self.font_glyph_scroll_y.insert(tab_id, 0.0);
                    self.font_glyph_segment_start.insert(tab_id, 0);
                }
                self.refresh_active_font_outline();
            }
            Message::FontSampleTextChanged(txt) => {
                let _ = self.with_active_font_mut(|f| {
                    f.sample_text = txt;
                });
            }
            Message::FontSelectPreset(preset) => {
                let _ = self.with_active_font_mut(|f| {
                    f.specimen_preset = preset;
                    f.sample_text = preset.sample_text().to_string();
                });
            }
            Message::FontSetSpecimenSize(px) => {
                let _ = self.with_active_font_mut(|f| {
                    f.specimen_size_px = px.clamp(12.0, 192.0);
                });
            }
            Message::FontStepSpecimenSize(delta) => {
                let _ = self.with_active_font_mut(|f| {
                    f.specimen_size_px = (f.specimen_size_px + delta).clamp(12.0, 192.0);
                });
            }
            Message::FontSetTracking(t) => {
                let _ = self.with_active_font_mut(|f| {
                    f.tracking = t.clamp(-4.0, 24.0);
                });
            }
            Message::FontToggleGuides => {
                let _ = self.with_active_font_mut(|f| {
                    f.show_metrics = !f.show_metrics;
                });
            }
            Message::FontToggleControlPoints => {
                let _ = self.with_active_font_mut(|f| {
                    f.show_control_points = !f.show_control_points;
                });
            }
            Message::FontSetAxisValue(tag, val) => {
                let _ = self.with_active_font_mut(|f| {
                    if let Some((_, v)) = f.axis_values.iter_mut().find(|(t, _)| *t == tag) {
                        *v = val;
                    } else {
                        f.axis_values.push((tag, val));
                    }
                });
                self.refresh_active_font_outline();
            }
            Message::FontSelectNamedInstance(inst_idx) => {
                let _ = self.with_active_font_mut(|f| {
                    let Some(doc) = f.doc.as_ref() else {
                        return;
                    };
                    let Some(face) = doc.face(f.active_face_index) else {
                        return;
                    };
                    let Some(inst) = face.named_instances.get(inst_idx) else {
                        return;
                    };
                    for &(tag, val) in &inst.coords {
                        if let Some((_, cur)) = f.axis_values.iter_mut().find(|(t, _)| *t == tag) {
                            *cur = val;
                        } else {
                            f.axis_values.push((tag, val));
                        }
                    }
                });
                self.refresh_active_font_outline();
            }
            Message::FontResetAxes => {
                let _ = self.with_active_font_mut(|f| {
                    let Some(doc) = f.doc.as_ref() else {
                        return;
                    };
                    let Some(face) = doc.face(f.active_face_index) else {
                        return;
                    };
                    f.axis_values = face
                        .axes
                        .iter()
                        .map(|a| (a.tag, a.default_value))
                        .collect();
                });
                self.refresh_active_font_outline();
            }
            Message::FontGlyphSearchChanged(q) => {
                let _ = self.with_active_font_mut(|f| {
                    f.glyph_search = q;
                    f.refresh_filtered_glyphs();
                });
                if let Some(tab_id) = self.active_tab {
                    self.font_glyph_scroll_y.insert(tab_id, 0.0);
                    self.font_glyph_segment_start.insert(tab_id, 0);
                }
            }
            Message::FontGlyphTileClicked(gid) => {
                let now = Instant::now();
                let is_double = self.active_tab.is_some_and(|tid| {
                    self.font_last_glyph_click.is_some_and(|(lt, lg, ts)| {
                        lt == tid && lg == gid && now.duration_since(ts).as_millis() <= 450
                    })
                });
                if let Some(tid) = self.active_tab {
                    self.font_last_glyph_click = Some((tid, gid, now));
                }
                self.inspector_open = true;
                let _ = self.with_active_font_mut(|f| {
                    f.selected_glyph_id = gid;
                    f.drawer_tab = FontDrawerTab::Glyph;
                    if is_double {
                        f.view_mode = FontViewMode::Anatomy;
                    }
                });
                self.refresh_active_font_outline();
                self.sync_video_host_layout();
            }
            Message::FontGlyphGridScrolled(y, _vp_h) => {
                if let Some(tab_id) = self.active_tab {
                    self.font_glyph_scroll_y.insert(tab_id, y.max(0.0));
                }
            }
            Message::FontGlyphSegmentJump(row_idx) => {
                if let Some(tab_id) = self.active_tab {
                    self.font_glyph_segment_start.insert(tab_id, row_idx);
                    self.font_glyph_scroll_y.insert(tab_id, 0.0);
                    return scrollable::scroll_to(
                        font_glyph_scroll_id(tab_id),
                        scrollable::AbsoluteOffset { x: 0.0, y: 0.0 },
                    );
                }
            }

            // Photometric Studio controls
            Message::PhotometricSetViewMode(mode) => {
                let _ = self.with_active_photometric_mut(|p| {
                    p.view_mode = mode;
                });
            }
            Message::PhotometricSelectDrawerTab(tab) => {
                self.inspector_open = true;
                let _ = self.with_active_photometric_mut(|p| {
                    p.drawer_tab = tab;
                });
                self.sync_video_host_layout();
            }
            Message::PhotometricToggleLogScale => {
                if let Some(tab_id) = self.active_tab {
                    let cur = self.photometric_log_scale.get(&tab_id).copied().unwrap_or(false);
                    self.photometric_log_scale.insert(tab_id, !cur);
                }
            }
            Message::PhotometricToggleC0 => {
                let _ = self.with_active_photometric_mut(|p| {
                    p.show_c0_c180 = !p.show_c0_c180;
                });
            }
            Message::PhotometricToggleC90 => {
                let _ = self.with_active_photometric_mut(|p| {
                    p.show_c90_c270 = !p.show_c90_c270;
                });
            }
            Message::PhotometricStepCPlane(delta) => {
                let _ = self.with_active_photometric_mut(|p| {
                    p.active_h_angle = (p.active_h_angle + delta).rem_euclid(360.0);
                });
            }
            Message::PhotometricSetCPlane(deg) => {
                let _ = self.with_active_photometric_mut(|p| {
                    p.active_h_angle = deg.rem_euclid(360.0);
                });
            }
            Message::PhotometricSetWallDistance(dist) => {
                let _ = self.with_active_photometric_mut(|p| {
                    p.wall_dist_m = dist.clamp(0.5, 4.0);
                });
                self.schedule_active_wall_wash();
            }
            Message::PhotometricSetExposureMult(mult) => {
                let clamped = mult.clamp(0.25, 4.0);
                let _ = self.with_active_photometric_mut(|p| {
                    p.exposure = clamped.log2();
                });
                self.schedule_active_wall_wash();
            }
            Message::PhotometricSetCct(cct) => {
                let _ = self.with_active_photometric_mut(|p| {
                    p.kelvin_cct = cct.clamp(2700.0, 6500.0);
                });
                self.schedule_active_wall_wash();
            }
            Message::PhotometricSearchChanged(q) => {
                if let Some(tab_id) = self.active_tab {
                    self.photometric_search.insert(tab_id, q);
                    self.photometric_table_scroll_y.insert(tab_id, 0.0);
                }
            }
            Message::PhotometricTableScrolled(y, _vp_h) => {
                if let Some(tab_id) = self.active_tab {
                    self.photometric_table_scroll_y.insert(tab_id, y.max(0.0));
                }
            }

            // Outbound AMEBA IPC
            Message::OpenInConverter => {
                if let (Some(pipe), Some(entry)) =
                    (self.ameba_ipc.clone(), self.active_entry())
                {
                    if !entry.is_new_tab
                        && !entry.is_peeked()
                        && !is_path_inside_peek_root(&entry.meta.path)
                    {
                        send_open_in_converter_async(pipe, entry.meta.path.clone());
                    }
                }
            }

            // Background tick & channel drain
            Message::Tick => {
                // Clear expired toast & swatch copy feedback
                if let Some((_, ts)) = &self.toast {
                    if ts.elapsed() > Duration::from_secs(2) {
                        self.toast = None;
                    }
                }
                if let Some((_, ts)) = &self.copied_swatch {
                    if ts.elapsed() > Duration::from_millis(1500) {
                        self.copied_swatch = None;
                    }
                }

                // 1. Drain IPC messages
                let mut focus_task: Option<Task<Message>> = None;
                while let Ok(ipc_msg) = self.ipc_rx.try_recv() {
                    focus_task = Some(self.apply_ipc_message(ipc_msg));
                }

                // 2. Drain DecodeScheduler events
                let decode_events = self.scheduler.drain_events();
                let mut pending_inspects = Vec::new();
                let mut need_fit_active = false;

                for ev in decode_events {
                    match ev.result {
                        Ok(decoded) => {
                            self.cache.insert(ev.tab_id, Arc::clone(&decoded));
                            if Some(ev.tab_id) == self.active_tab {
                                self.active_decoded = Some((ev.tab_id, Arc::clone(&decoded)));
                            }
                            if Some(ev.tab_id) == self.reference_tab {
                                self.ref_decoded = Some((ev.tab_id, Arc::clone(&decoded)));
                            }
                            if let Some(entry) =
                                self.tabs.iter_mut().find(|t| t.meta.id == ev.tab_id)
                            {
                                entry.loading = false;
                                entry.error = None;
                                entry.needs_magick = false;
                                entry.dimensions = Some((decoded.width(), decoded.height()));
                                entry.meta.format = decoded.format;
                                entry.generation += 1;
                                if Some(ev.tab_id) == self.active_tab && entry.auto_fit_pending {
                                    need_fit_active = true;
                                }
                                pending_inspects.push((
                                    ev.tab_id,
                                    entry.generation,
                                    entry.meta.path.clone(),
                                    decoded,
                                ));
                            }
                        }
                        Err(err) => {
                            if let Some(entry) =
                                self.tabs.iter_mut().find(|t| t.meta.id == ev.tab_id)
                            {
                                entry.loading = false;
                                entry.needs_magick = matches!(
                                    &err,
                                    ViewerError::NeedsOptionalBackend(b) if b == "imagemagick"
                                );
                                entry.error = Some(err.to_string());
                            }
                        }
                    }
                }

                for (tid, gen, path, img) in pending_inspects {
                    self.spawn_inspection(tid, gen, path, img);
                }

                if need_fit_active {
                    let (vw, vh) = self.canvas_viewport_size();
                    self.fit_active_tab(vw, vh);
                }

                // 3. Drain inspection results
                while let Ok(out) = self.inspect_rx.try_recv() {
                    if let Some(entry) = self.tabs.iter_mut().find(|t| t.meta.id == out.tab_id) {
                        if entry.generation == out.generation {
                            entry.metadata = out.metadata;
                            entry.histogram = out.histogram;
                            entry.palette = out.palette;
                        }
                    }
                }

                // 4. Drain SHA-256 results
                while let Ok(sha) = self.sha_rx.try_recv() {
                    if let Some(entry) = self.tabs.iter_mut().find(|t| t.meta.id == sha.tab_id) {
                        if matches!(entry.sha256, Sha256State::Computing(_)) {
                            entry.sha256 = match sha.result {
                                Ok(hex) => Sha256State::Done(hex),
                                Err(e) => Sha256State::Failed(e),
                            };
                        }
                    }
                }

                // 4b. Drain background AudioAnalysisScheduler events
                for ev in self.audio_scheduler.drain_events() {
                    let cover_handle = ev
                        .metadata
                        .as_ref()
                        .and_then(|m| m.cover_art.as_deref())
                        .and_then(decode_cover_art_handle);

                    match ev.result {
                        Ok(analysis) => {
                            self.audio_cache.insert(ev.tab_id, Arc::clone(&analysis));
                            let is_active = Some(ev.tab_id) == self.active_tab;
                            if is_active {
                                let (sw, sh, rgba) = render_spectrogram_rgba(&analysis);
                                self.active_audio_analysis = Some((ev.tab_id, Arc::clone(&analysis)));
                                self.active_spec_rgba = Some((ev.tab_id, sw, sh, rgba));
                                self.active_spec_slice_cache = None;
                            }
                            if let Some(entry) =
                                self.tabs.iter_mut().find(|t| t.meta.id == ev.tab_id)
                            {
                                entry.audio_analysis_loading = false;
                                entry.audio_waveform_unavailable = None;
                                if let Some(meta) = ev.metadata {
                                    if entry
                                        .meta
                                        .audio_state()
                                        .is_some_and(|a| a.duration_sec <= 0.0)
                                        && meta.duration_sec > 0.0
                                    {
                                        entry.meta.audio_state_mut().duration_sec =
                                            meta.duration_sec;
                                    }
                                    entry.audio_metadata = Some(meta);
                                }
                                if entry
                                    .meta
                                    .audio_state()
                                    .is_some_and(|a| a.duration_sec <= 0.0)
                                    && analysis.duration_sec > 0.0
                                {
                                    entry.meta.audio_state_mut().duration_sec =
                                        analysis.duration_sec;
                                }
                                if cover_handle.is_some() {
                                    entry.cover_art_handle = cover_handle;
                                }
                            }
                            if is_active {
                                self.refresh_active_spectrogram_slice(ev.tab_id);
                            }
                        }
                        Err(err) => {
                            if let Some(entry) =
                                self.tabs.iter_mut().find(|t| t.meta.id == ev.tab_id)
                            {
                                entry.audio_analysis_loading = false;
                                let msg = if matches!(
                                    &err,
                                    ViewerError::NeedsOptionalBackend(b) if b == "ffmpeg"
                                ) {
                                    self.i18n.t("audio_waveform_unavailable_hint").to_string()
                                } else {
                                    err.to_string()
                                };
                                entry.audio_waveform_unavailable = Some(msg);
                                if let Some(meta) = ev.metadata {
                                    if entry
                                        .meta
                                        .audio_state()
                                        .is_some_and(|a| a.duration_sec <= 0.0)
                                        && meta.duration_sec > 0.0
                                    {
                                        entry.meta.audio_state_mut().duration_sec =
                                            meta.duration_sec;
                                    }
                                    entry.audio_metadata = Some(meta);
                                }
                                if cover_handle.is_some() {
                                    entry.cover_art_handle = cover_handle;
                                }
                            }
                        }
                    }
                }

                // 4c. Drain background DocumentScheduler events
                let doc_events = self.doc_scheduler.drain_events();
                let mut doc_tabs_to_render: Vec<TabId> = Vec::new();
                let mut doc_scroll_target: Option<(TabId, usize)> = None;
                let mut focus_pwd_input = false;

                for ev in doc_events {
                    match ev {
                        DocumentEvent::Probed { tab_id, result, .. } => match result {
                            Ok(probe) => {
                                let is_active = Some(tab_id) == self.active_tab;
                                let mut cur_p = 0usize;
                                if let Some(entry) =
                                    self.tabs.iter_mut().find(|t| t.meta.id == tab_id)
                                {
                                    entry.doc_loading = false;
                                    entry.doc_probed = true;
                                    entry.error = None;
                                    entry.doc_needs_backend = None;
                                    let ds = entry.meta.document_state_mut();
                                    ds.apply_probe(*probe);
                                    cur_p = ds.current_page;
                                }
                                if is_active {
                                    self.doc_page_input = (cur_p + 1).to_string();
                                    self.doc_password_input.clear();
                                    self.doc_password_error = None;
                                    doc_tabs_to_render.push(tab_id);
                                }
                            }
                            Err(ViewerError::PasswordRequired) => {
                                let is_active = Some(tab_id) == self.active_tab;
                                let attempted_pwd = is_active && !self.doc_password_input.is_empty();
                                if let Some(entry) =
                                    self.tabs.iter_mut().find(|t| t.meta.id == tab_id)
                                {
                                    entry.doc_loading = false;
                                    entry.error = None;
                                    entry.doc_needs_backend = None;
                                    let ds = entry.meta.document_state_mut();
                                    ds.password_required = true;
                                    ds.metadata.encrypted = true;
                                    ds.password = None;
                                }
                                if is_active {
                                    if attempted_pwd {
                                        self.doc_password_error =
                                            Some(self.i18n.t("doc_wrong_password").to_string());
                                    }
                                    focus_pwd_input = true;
                                }
                            }
                            Err(ViewerError::NeedsOptionalBackend(backend)) => {
                                if let Some(entry) =
                                    self.tabs.iter_mut().find(|t| t.meta.id == tab_id)
                                {
                                    entry.doc_loading = false;
                                    entry.doc_needs_backend = Some(backend.clone());
                                    entry.error = Some(
                                        ViewerError::NeedsOptionalBackend(backend).to_string(),
                                    );
                                }
                            }
                            Err(err) => {
                                if let Some(entry) =
                                    self.tabs.iter_mut().find(|t| t.meta.id == tab_id)
                                {
                                    entry.doc_loading = false;
                                    entry.error = Some(err.to_string());
                                }
                            }
                        },
                        DocumentEvent::PageRendered {
                            key,
                            is_thumbnail,
                            result,
                            ..
                        } => {
                            if is_thumbnail {
                                self.doc_pending_thumbs.remove(&(key.tab_id, key.page_index));
                                if let Ok(page) = result {
                                    let handle = iced::widget::image::Handle::from_rgba(
                                        page.width,
                                        page.height,
                                        page.rgba.clone(),
                                    );
                                    self.doc_thumb_handles
                                        .insert((key.tab_id, key.page_index), handle.clone());
                                    if Some(key.tab_id) == self.active_tab {
                                        self.doc_active_thumbs
                                            .insert(key.page_index, handle.clone());
                                    }
                                    self.doc_fallback_handles
                                        .entry((key.tab_id, key.page_index))
                                        .or_insert((false, 0, handle));
                                }
                            } else {
                                self.doc_pending_renders.remove(&key);
                                if let Ok(page) = result {
                                    let is_sepia = self
                                        .tabs
                                        .iter()
                                        .find(|t| t.meta.id == key.tab_id)
                                        .and_then(|t| t.meta.document_state())
                                        .is_some_and(|d| {
                                            d.reading_theme == DocumentReadingTheme::Sepia
                                        });
                                    let handle = build_doc_page_handle(&page, is_sepia);
                                    self.doc_cache.insert(key, page);
                                    self.doc_page_handles.insert(key, handle.clone());
                                    self.doc_fallback_handles.insert(
                                        (key.tab_id, key.page_index),
                                        (key.invert, key.rotation_deg, handle),
                                    );
                                    // Keep fallback handles bounded for 100,000-page RAM safety
                                    if self.doc_fallback_handles.len() > 256 {
                                        let active_tid = self.active_tab;
                                        let (v0, v1) = self.doc_visible_range;
                                        self.doc_fallback_handles.retain(|&(tid, pidx), _| {
                                            Some(tid) == active_tid
                                                && pidx >= v0.saturating_sub(32)
                                                && pidx <= v1.saturating_add(32)
                                        });
                                    }
                                    // Keep GPU handle map strictly bounded to live LRU entries
                                    let cache_ref = &self.doc_cache;
                                    self.doc_page_handles.retain(|k, _| cache_ref.contains(k));
                                }
                            }
                        }
                        DocumentEvent::SearchCompleted {
                            tab_id,
                            query,
                            result,
                            ..
                        } => {
                            let mut jump_page: Option<usize> = None;
                            if let Some(entry) = self.tabs.iter_mut().find(|t| t.meta.id == tab_id)
                            {
                                entry.doc_searching = false;
                                if let Ok(hits) = result {
                                    let ds = entry.meta.document_state_mut();
                                    if ds.search_query.trim() == query.trim() {
                                        ds.search_hits = hits;
                                        if let Some(first) = ds.search_hits.first() {
                                            ds.active_hit = Some(0);
                                            ds.set_current_page(first.page_index);
                                            jump_page = Some(ds.current_page);
                                        } else {
                                            ds.active_hit = None;
                                        }
                                    }
                                }
                            }
                            if Some(tab_id) == self.active_tab {
                                if let Some(p) = jump_page {
                                    self.doc_page_input = (p + 1).to_string();
                                    doc_scroll_target = Some((tab_id, p));
                                }
                            }
                        }
                    }
                }
                for tid in doc_tabs_to_render {
                    self.schedule_visible_doc_pages(tid);
                }
                let mut tick_tasks: Vec<Task<Message>> = Vec::new();
                if let Some((tid, p)) = doc_scroll_target {
                    tick_tasks.push(self.scroll_doc_to_page(tid, p));
                }
                if let Some(t) = focus_task.take() {
                    tick_tasks.push(t);
                }
                if focus_pwd_input {
                    tick_tasks.push(text_input::focus(doc_password_input_id()));
                }
                if !tick_tasks.is_empty() {
                    focus_task = Some(Task::batch(tick_tasks));
                }

                // 4d. Drain background DataCodeScheduler events
                let dc_events = self.dc_scheduler.drain_events();
                let mut dc_scroll_task: Option<Task<Message>> = None;
                for ev in dc_events {
                    match ev {
                        DataCodeEvent::Loaded { tab_id, result, .. } => match result {
                            Ok(payload) => {
                                let is_active = Some(tab_id) == self.active_tab;
                                let first_sheet = payload.outline.first().and_then(|o| {
                                    o.sheet_or_table.clone()
                                });
                                let parse_note = payload.parse_note.clone();
                                if let Some(entry) =
                                    self.tabs.iter_mut().find(|t| t.meta.id == tab_id)
                                {
                                    entry.data_code_loading = false;
                                    entry.data_code_loaded = true;
                                    entry.data_code_parse_note = parse_note;
                                    entry.error = None;
                                    let ds = entry.meta.data_code_state_mut();
                                    if ds.selected_sheet_or_table.is_none() {
                                        ds.selected_sheet_or_table = first_sheet;
                                    }
                                    if let Some(ref tree) = payload.tree {
                                        let initial = viewer_core::collect_paths_to_depth(tree, 1);
                                        ds.expanded_tree_paths.extend(initial);
                                    }
                                }
                                self.store_dc_cache(tab_id, Arc::from(*payload));
                                if is_active {
                                    self.dc_highlights.clear();
                                    self.dc_md_highlights.clear();
                                    self.refresh_dc_derived_state(tab_id);
                                }
                            }
                            Err(err) => {
                                if let Some(entry) =
                                    self.tabs.iter_mut().find(|t| t.meta.id == tab_id)
                                {
                                    entry.data_code_loading = false;
                                    entry.error = Some(err.to_string());
                                }
                            }
                        },
                        DataCodeEvent::SqliteWindowLoaded {
                            tab_id,
                            table_name,
                            result,
                            ..
                        } => {
                            if let Ok(sheet) = result {
                                if let Some(existing) = self.dc_cache.get(&tab_id).cloned() {
                                    let mut updated = (*existing).clone();
                                    if let Some(slot) = updated
                                        .sheets
                                        .iter_mut()
                                        .find(|s| s.name == table_name)
                                    {
                                        *slot = sheet.clone();
                                    } else {
                                        updated.sheets.push(sheet.clone());
                                    }
                                    updated.metadata.row_count = Some(sheet.total_rows);
                                    updated.metadata.col_count = Some(sheet.headers.len());
                                    self.store_dc_cache(tab_id, Arc::new(updated));
                                    if Some(tab_id) == self.active_tab {
                                        self.refresh_dc_derived_state(tab_id);
                                    }
                                }
                            }
                        }
                        DataCodeEvent::SearchCompleted {
                            tab_id,
                            query,
                            result,
                            ..
                        } => {
                            let mut has_hit = false;
                            if let Some(entry) =
                                self.tabs.iter_mut().find(|t| t.meta.id == tab_id)
                            {
                                entry.data_code_searching = false;
                                if let Ok(hits) = result {
                                    let ds = entry.meta.data_code_state_mut();
                                    if ds.search_query == query {
                                        has_hit = !hits.is_empty();
                                        ds.search_hits = hits;
                                        ds.active_hit = 0;
                                    }
                                }
                            }
                            if Some(tab_id) == self.active_tab && has_hit {
                                dc_scroll_task =
                                    Some(self.update(Message::DataCodeSearchJumpHit(0)));
                            }
                        }
                    }
                }
                if let Some(t) = dc_scroll_task {
                    focus_task = match focus_task.take() {
                        Some(prev) => Some(Task::batch([prev, t])),
                        None => Some(t),
                    };
                }

                // 4f. Drain background ArchiveScheduler events with strict (tab_id, revision, op, gen) guards
                if !self.archive_loading_started.is_empty() {
                    self.archive_busy_now = Instant::now();
                }
                let mut archive_focus_pw = false;
                let mut pending_peeks: Vec<PeekLease> = Vec::new();
                for ev in self.archive_scheduler.drain_events() {
                    match ev {
                        ArchiveEvent::Listed {
                            tab_id,
                            revision,
                            generation,
                            result,
                        } => {
                            if !self.is_archive_event_current(
                                tab_id,
                                ArchiveOp::List,
                                revision,
                                generation,
                            ) {
                                continue;
                            }
                            self.archive_loading_started.remove(&tab_id);
                            if let Some(tab) = self.tabs.iter_mut().find(|t| t.meta.id == tab_id) {
                                if !tab.is_archive() {
                                    continue;
                                }
                                let a = tab.meta.archive_state_mut();
                                if a.revision != revision {
                                    continue;
                                }
                                a.is_loading = false;
                                a.is_unlocking = false;
                                match result {
                                    Ok((idx, fp, engine)) => {
                                        a.index = Some(idx);
                                        a.source_fingerprint = Some(fp);
                                        a.engine = engine;
                                        a.password_required = false;
                                        a.password_wrong = false;
                                        a.backend_missing = false;
                                        a.error_message = None;
                                        a.status_code = None;
                                        a.refresh_visible();
                                        if let Some(cur_dir_ok) =
                                            a.index.as_ref().map(|i| i.has_folder(&a.current_dir))
                                        {
                                            if !cur_dir_ok {
                                                a.current_dir.clear();
                                                a.refresh_visible();
                                            }
                                        }
                                    }
                                    Err(err) => {
                                        let was_pw = matches!(
                                            err,
                                            ViewerError::PasswordRequired
                                                | ViewerError::WrongPassword
                                        );
                                        Self::apply_archive_error(a, err);
                                        if was_pw && Some(tab_id) == self.active_tab {
                                            archive_focus_pw = true;
                                        }
                                    }
                                }
                            }
                        }
                        ArchiveEvent::Queried {
                            tab_id,
                            revision,
                            generation,
                            visible_ids,
                        } => {
                            if !self.is_archive_event_current(
                                tab_id,
                                ArchiveOp::Query,
                                revision,
                                generation,
                            ) {
                                continue;
                            }
                            if let Some(tab) = self.tabs.iter_mut().find(|t| t.meta.id == tab_id) {
                                if tab.is_archive() {
                                    let a = tab.meta.archive_state_mut();
                                    if a.revision == revision {
                                        a.visible_ids = visible_ids;
                                        a.selected_ids.retain(|id| a.visible_ids.contains(id));
                                        if a.active_entry_id
                                            .is_some_and(|aid| !a.visible_ids.contains(&aid))
                                        {
                                            a.active_entry_id = a.visible_ids.first().copied();
                                        }
                                    }
                                }
                            }
                        }
                        ArchiveEvent::PeekReady {
                            tab_id,
                            revision,
                            generation,
                            member_ordinal: _,
                            result,
                        } => {
                            if !self.is_archive_event_current(
                                tab_id,
                                ArchiveOp::Peek,
                                revision,
                                generation,
                            ) {
                                continue;
                            }
                            if let Some(tab) = self.tabs.iter_mut().find(|t| t.meta.id == tab_id) {
                                if tab.is_archive() {
                                    let a = tab.meta.archive_state_mut();
                                    a.is_peeking = false;
                                    match result {
                                        Ok(lease) => {
                                            if lease.encrypted_source {
                                                self.show_toast(
                                                    self.i18n
                                                        .t("arc_encrypted_staging_note")
                                                        .to_string(),
                                                );
                                            }
                                            pending_peeks.push(lease);
                                        }
                                        Err(err) => Self::apply_archive_error(a, err),
                                    }
                                }
                            }
                        }
                        ArchiveEvent::ExtractProgress {
                            tab_id,
                            revision,
                            generation,
                            done,
                            total,
                        } => {
                            if !self.is_archive_event_current(
                                tab_id,
                                ArchiveOp::Extract,
                                revision,
                                generation,
                            ) {
                                continue;
                            }
                            if let Some(tab) = self.tabs.iter_mut().find(|t| t.meta.id == tab_id) {
                                if tab.is_archive() {
                                    let a = tab.meta.archive_state_mut();
                                    a.extract_done = done;
                                    a.extract_total = total;
                                }
                            }
                        }
                        ArchiveEvent::ExtractFinished {
                            tab_id,
                            revision,
                            generation,
                            result,
                        } => {
                            if !self.is_archive_event_current(
                                tab_id,
                                ArchiveOp::Extract,
                                revision,
                                generation,
                            ) {
                                continue;
                            }
                            self.archive_cancelling_extract.remove(&tab_id);
                            let mut toast_msg: Option<String> = None;
                            if let Some(tab) = self.tabs.iter_mut().find(|t| t.meta.id == tab_id) {
                                if tab.is_archive() {
                                    let a = tab.meta.archive_state_mut();
                                    a.is_extracting = false;
                                    match result {
                                        Ok((done, skipped, failed)) => {
                                            a.last_extract_summary = Some((done, skipped, failed));
                                            toast_msg = Some(fmt_loc(
                                                self.i18n.t("arc_extract_done"),
                                                &[
                                                    ("done", done.to_string()),
                                                    ("skipped", skipped.to_string()),
                                                    ("failed", failed.to_string()),
                                                ],
                                            ));
                                        }
                                        Err(ViewerError::Cancelled) => {
                                            a.status_code = Some(ArchiveStatusCode::Cancelled);
                                            toast_msg = Some(
                                                self.i18n.t("arc_extract_cancelled").to_string(),
                                            );
                                        }
                                        Err(err) => Self::apply_archive_error(a, err),
                                    }
                                }
                            }
                            if let Some(msg) = toast_msg {
                                self.show_toast(msg);
                            }
                        }
                        ArchiveEvent::HashReady {
                            tab_id,
                            revision,
                            generation,
                            result,
                        } => {
                            if !self.is_archive_event_current(
                                tab_id,
                                ArchiveOp::Hash,
                                revision,
                                generation,
                            ) {
                                continue;
                            }
                            if let Some(tab) = self.tabs.iter_mut().find(|t| t.meta.id == tab_id) {
                                if tab.is_archive() {
                                    let a = tab.meta.archive_state_mut();
                                    a.is_hashing = false;
                                    if let Ok(hex) = result {
                                        a.sha256 = Some(hex);
                                    }
                                }
                            }
                        }
                    }
                }
                for lease in pending_peeks {
                    self.open_peeked_member(lease);
                }
                if archive_focus_pw {
                    let ft = text_input::focus(archive_password_input_id());
                    focus_task = match focus_task.take() {
                        Some(prev) => Some(Task::batch([prev, ft])),
                        None => Some(ft),
                    };
                }

                // 4e. Drain background Model3DScheduler events (Loaded + AuditComputed),
                // async HDRI builds, turntable export progress, and ready PNG snapshots
                for ev in self.m3d_scheduler.drain_events() {
                    match ev {
                        Model3DEvent::Loaded {
                            tab_id,
                            request_id,
                            result,
                        } => {
                            if self.m3d_active_req_id.get(&tab_id) != Some(&request_id) {
                                continue;
                            }
                            self.m3d_loading_started.remove(&tab_id);
                            match result {
                                Ok(scene) => {
                                    let gen = self.m3d_next_gen;
                                    self.m3d_next_gen = self.m3d_next_gen.wrapping_add(1);
                                    let bounds = scene.bounds;
                                    let has_anim = !scene.animations.is_empty();
                                    self.m3d_scenes.insert(tab_id, (gen, scene));
                                    self.m3d_audits.remove(&tab_id);
                                    if let Some(entry) =
                                        self.tabs.iter_mut().find(|t| t.meta.id == tab_id)
                                    {
                                        entry.model3d_loading = false;
                                        entry.model3d_loaded = true;
                                        entry.model3d_needs_backend = None;
                                        entry.error = None;
                                        let ms = entry.meta.model3d_state_mut();
                                        ms.frame_bounds(&bounds);
                                        if has_anim && ms.anim_clip.is_none() {
                                            ms.anim_clip = Some(0);
                                        }
                                    }
                                }
                                Err(err) => {
                                    if let Some(entry) =
                                        self.tabs.iter_mut().find(|t| t.meta.id == tab_id)
                                    {
                                        entry.model3d_loading = false;
                                        entry.model3d_needs_backend = match &err {
                                            ViewerError::NeedsOptionalBackend(b) => {
                                                Some(b.clone())
                                            }
                                            _ => None,
                                        };
                                        entry.error = Some(err.to_string());
                                    }
                                }
                            }
                        }
                        Model3DEvent::AuditComputed {
                            tab_id,
                            request_id,
                            audit,
                        } => {
                            if self.m3d_active_req_id.get(&tab_id) == Some(&request_id) {
                                self.m3d_audits.insert(tab_id, audit);
                            }
                        }
                    }
                }
                while let Ok((tab_id, res)) = self.m3d_ibl_rx.try_recv() {
                    if let Some(st) = self.m3d_studio.get_mut(&tab_id) {
                        st.hdri_loading = false;
                    }
                    match res {
                        Ok(env) => {
                            let name = env.name.clone();
                            let ibl_id = self.m3d_next_ibl_id;
                            self.m3d_next_ibl_id = self.m3d_next_ibl_id.wrapping_add(1).max(1);
                            self.m3d_ibls.insert(tab_id, (ibl_id, Arc::new(env)));
                            let st = self.m3d_studio.entry(tab_id).or_default();
                            st.custom_hdri_name = Some(name);
                            self.show_toast(self.i18n.t("m3d_hdri_loaded").to_string());
                        }
                        Err(e) => {
                            self.show_toast(format!("{}: {e}", self.i18n.t("m3d_hdri_failed")));
                        }
                    }
                }
                while let Ok(tev) = self.m3d_turntable_rx.try_recv() {
                    match tev {
                        TurntableEvent::Progress { done, total } => {
                            self.m3d_turntable_progress = Some((done, total));
                        }
                        TurntableEvent::Done { path } => {
                            self.m3d_turntable_progress = None;
                            let name = path
                                .file_name()
                                .and_then(|s| s.to_str())
                                .unwrap_or("turntable");
                            self.show_toast(format!(
                                "{}: {}",
                                self.i18n.t("m3d_turntable_saved"),
                                ltr_isolate(name)
                            ));
                        }
                        TurntableEvent::Failed { error } => {
                            self.m3d_turntable_progress = None;
                            self.show_toast(format!(
                                "{}: {error}",
                                self.i18n.t("m3d_turntable_failed")
                            ));
                        }
                    }
                }
                let ready_snap = self
                    .m3d_snapshot_slot
                    .lock()
                    .ok()
                    .and_then(|mut s| s.take());
                if let Some((width, height, rgba)) = ready_snap {
                    return self.update(Message::Model3DSnapshotReady {
                        width,
                        height,
                        rgba,
                    });
                }

                // 5. Drain Win32 VideoHostWindow events & poll MpvEngine (~80ms)
                let host_events: Vec<VideoHostEvent> = self
                    .video_host_rx
                    .as_ref()
                    .map(|rx| rx.try_iter().collect())
                    .unwrap_or_default();
                for hev in host_events {
                    match hev {
                        VideoHostEvent::TogglePause => {
                            let _ = self.update(Message::VideoTogglePause);
                        }
                        VideoHostEvent::ToggleFullscreen => {
                            let _ = self.update(Message::ToggleFullscreenCanvas);
                        }
                        VideoHostEvent::AdjustVolume(delta) => {
                            let _ = self.update(Message::VideoAdjustVolume(delta));
                        }
                        VideoHostEvent::ContextMenu => {
                            let _ = self.update(Message::VideoOpenMenu(VideoMenuKind::Context));
                        }
                        VideoHostEvent::FilesDropped(paths) => {
                            let mut media_paths = Vec::new();
                            for p in paths {
                                if is_subtitle_extension(&p) {
                                    self.load_external_subtitle_path(p);
                                } else {
                                    media_paths.push(p);
                                }
                            }
                            if !media_paths.is_empty() {
                                self.open_paths(&media_paths);
                            }
                        }
                    }
                }

                if self.last_mpv_poll.elapsed() >= Duration::from_millis(80) {
                    self.last_mpv_poll = Instant::now();
                    if let (Some(loaded_id), Some(engine)) =
                        (self.mpv_loaded_tab, self.mpv_engine.as_ref())
                    {
                        let events = engine.drain_events();
                        let mut refresh_info = events.iter().any(|ev| {
                            matches!(ev, MpvEventKind::FileLoaded | MpvEventKind::VideoReconfig)
                        });
                        let (pos, dur, paused, _eof) = engine.poll_playback_snapshot();
                        if let Some(entry) = self.tabs.iter_mut().find(|t| t.meta.id == loaded_id) {
                            if entry.is_video() {
                                let vstate = entry.meta.video_state_mut();
                                vstate.position_sec = pos;
                                if dur > 0.0 {
                                    vstate.duration_sec = dur;
                                }
                                vstate.paused = paused;
                                if entry.video_info.as_ref().is_none_or(|m| m.width == 0)
                                    && dur > 0.0
                                {
                                    refresh_info = true;
                                }
                            } else if entry.is_audio() {
                                let astate = entry.meta.audio_state_mut();
                                astate.position_sec = pos;
                                if dur > 0.0 {
                                    astate.duration_sec = dur;
                                }
                                astate.paused = paused;
                                refresh_info = false;
                            }
                        }
                        if refresh_info {
                            let info = engine.poll_media_info();
                            if let Some(entry) =
                                self.tabs.iter_mut().find(|t| t.meta.id == loaded_id)
                            {
                                if entry.is_video() {
                                    if info.width > 0 && info.height > 0 {
                                        entry.dimensions = Some((info.width, info.height));
                                    }
                                    entry.video_info = Some(info);
                                }
                            }
                        }
                    }
                }

                // 4f. Drain background FontScheduler events
                for ev in self.font_scheduler.drain_events() {
                    let FontEvent {
                        tab_id,
                        revision,
                        generation: _,
                        result,
                    } = ev;
                    if let Some(entry) = self.tabs.iter_mut().find(|t| t.meta.id == tab_id) {
                        if !entry.is_font() {
                            continue;
                        }
                        let fstate = entry.meta.font_state_mut();
                        if fstate.revision != revision {
                            continue;
                        }
                        fstate.is_loading = false;
                        match result {
                            Ok(doc) => {
                                fstate.error_message = None;
                                fstate.doc = Some(doc);
                                fstate.set_active_face(0);
                                if let Some(d) = fstate.doc.as_ref() {
                                    let upm = d
                                        .face(fstate.active_face_index)
                                        .map(|fc| fc.metrics.units_per_em.max(1) as f32)
                                        .unwrap_or(1000.0);
                                    fstate.selected_outline = extract_glyph_outline(
                                        d,
                                        fstate.active_face_index,
                                        fstate.selected_glyph_id,
                                        upm,
                                        &fstate.axis_values,
                                    );
                                }
                            }
                            Err(err) => {
                                fstate.error_message = Some(err.to_string());
                            }
                        }
                    }
                }

                // 4g. Drain background PhotometricScheduler events
                let mut wall_wash_to_schedule: Vec<TabId> = Vec::new();
                for ev in self.photometric_scheduler.drain_events() {
                    match ev {
                        PhotometricEvent::Loaded {
                            tab_id,
                            revision,
                            generation: _,
                            result,
                        } => {
                            if let Some(entry) = self.tabs.iter_mut().find(|t| t.meta.id == tab_id) {
                                if !entry.is_photometric() {
                                    continue;
                                }
                                let pstate = entry.meta.photometric_state_mut();
                                if pstate.revision != revision {
                                    continue;
                                }
                                pstate.is_loading = false;
                                match result {
                                    Ok(doc) => {
                                        pstate.error_message = None;
                                        pstate.doc = Some(doc);
                                        wall_wash_to_schedule.push(tab_id);
                                    }
                                    Err(err) => {
                                        pstate.error_message = Some(err.to_string());
                                    }
                                }
                            }
                        }
                        PhotometricEvent::WallWashReady {
                            tab_id,
                            revision,
                            generation: _,
                            width,
                            height,
                            rgba,
                        } => {
                            if let Some(entry) = self.tabs.iter_mut().find(|t| t.meta.id == tab_id) {
                                if !entry.is_photometric() {
                                    continue;
                                }
                                let pstate = entry.meta.photometric_state_mut();
                                if pstate.revision != revision {
                                    continue;
                                }
                                let bytes = rgba.as_ref().clone();
                                pstate.wall_wash_rgba = Some((width, height, rgba));
                                self.photometric_wall_wash_handles.insert(
                                    tab_id,
                                    iced::widget::image::Handle::from_rgba(width, height, bytes),
                                );
                            }
                        }
                    }
                }
                for tid in wall_wash_to_schedule {
                    if let Some(entry) = self.tabs.iter().find(|t| t.meta.id == tid) {
                        if let Some(pstate) = entry.meta.photometric_state() {
                            if let Some(doc) = pstate.doc.clone() {
                                self.photometric_scheduler.schedule_wall_wash(
                                    tid,
                                    pstate.revision,
                                    doc,
                                    420,
                                    420,
                                    pstate.wall_dist_m,
                                    pstate.mount_height_m,
                                    pstate.exposure,
                                    pstate.kelvin_cct,
                                );
                            }
                        }
                    }
                }

                // 6. Advance animated image playback frame
                if self.anim_playing {
                    if let Some(active_id) = self.active_tab {
                        if let Some(decoded) = self.cache.get(active_id) {
                            if decoded.frames.len() > 1 {
                                let speed_factor = self.anim_speed.factor();
                                let elapsed_ms = self.last_anim_step.elapsed().as_millis() as f32;
                                let mut stepped = false;
                                if let Some(entry) = self.active_entry_mut() {
                                    let idx = entry.meta.frame % decoded.frames.len();
                                    let base_ms = decoded.frames[idx].delay_ms.max(16) as f32;
                                    let scaled_ms = (base_ms / speed_factor).max(10.0);
                                    if elapsed_ms >= scaled_ms {
                                        entry.meta.frame = (idx + 1) % decoded.frames.len();
                                        stepped = true;
                                    }
                                }
                                if stepped {
                                    self.last_anim_step = Instant::now();
                                }
                            }
                        }
                    }
                }

                if let Some(t) = focus_task {
                    return t;
                }
            }

            // Keyboard shortcuts
            Message::KeyPressed(key, mods) => {
                return self.handle_key_pressed(key, mods);
            }
            Message::KeyReleased(key, _mods) => {
                if key == Key::Named(Named::Space) && self.compare_mode == CompareMode::Blink {
                    self.blink_show_ref = false;
                }
            }
        }

        Task::none()
    }

    fn handle_key_pressed(&mut self, key: Key, mods: Modifiers) -> Task<Message> {
        let ctrl = mods.command();
        let shift = mods.shift();
        let is_video = self.active_entry().is_some_and(TabEntry::is_video);
        let is_audio = self.active_entry().is_some_and(TabEntry::is_audio);
        let is_doc = self.active_entry().is_some_and(TabEntry::is_document);
        let is_dc = self.active_entry().is_some_and(TabEntry::is_data_code);
        let is_m3d = self.active_entry().is_some_and(TabEntry::is_model3d);
        let is_arc = self.active_entry().is_some_and(TabEntry::is_archive);
        let is_font = self.active_entry().is_some_and(TabEntry::is_font);
        let is_ies = self.active_entry().is_some_and(TabEntry::is_photometric);
        let doc_rtl = self
            .active_entry()
            .and_then(|e| e.meta.document_state())
            .is_some_and(|d| d.rtl_reading);

        match key {
            Key::Named(Named::Tab) => {
                if ctrl {
                    return self.update(Message::CycleTab(if shift { -1 } else { 1 }));
                }
                return self.update(Message::ToggleFullscreenCanvas);
            }
            Key::Named(Named::Escape) => {
                if self.tab_search_open {
                    return self.update(Message::CloseTabSearch);
                } else if is_arc {
                    let has_popovers =
                        self.archive_columns_menu_open || self.archive_more_menu_open;
                    let has_search = self
                        .active_entry()
                        .and_then(|e| e.meta.archive_state())
                        .is_some_and(|a| !a.search_query.is_empty());
                    if has_popovers {
                        return self.update(Message::ArchiveClosePopovers);
                    } else if has_search {
                        return self.update(Message::ArchiveClearSearch);
                    } else if self.fullscreen_canvas {
                        return self.update(Message::ToggleFullscreenCanvas);
                    }
                } else if is_m3d {
                    let has_measure = self
                        .active_tab
                        .and_then(|id| self.m3d_studio.get(&id))
                        .is_some_and(|s| s.measure_mode || !s.measure_points.is_empty());
                    if has_measure {
                        if let Some(id) = self.active_tab {
                            let st = self.m3d_studio.entry(id).or_default();
                            st.measure_mode = false;
                            st.measure_points.clear();
                            st.measure_snapped = false;
                        }
                    } else if self.fullscreen_canvas {
                        return self.update(Message::ToggleFullscreenCanvas);
                    }
                } else if self.crop_mode {
                    self.crop_mode = false;
                    self.draft_crop = None;
                } else if self.fullscreen_canvas {
                    return self.update(Message::ToggleFullscreenCanvas);
                }
            }
            Key::Named(Named::PageDown) if is_arc => {
                if let Some(id) = self.active_tab {
                    let step = ((self.archive_list_vp_h / ARCHIVE_ROW_HEIGHT).floor() as isize)
                        .max(5);
                    return self.move_archive_selection(id, step, None);
                }
            }
            Key::Named(Named::PageUp) if is_arc => {
                if let Some(id) = self.active_tab {
                    let step = ((self.archive_list_vp_h / ARCHIVE_ROW_HEIGHT).floor() as isize)
                        .max(5);
                    return self.move_archive_selection(id, -step, None);
                }
            }
            Key::Named(Named::Home) if is_arc => {
                if let Some(id) = self.active_tab {
                    return self.move_archive_selection(id, 0, Some(false));
                }
            }
            Key::Named(Named::End) if is_arc => {
                if let Some(id) = self.active_tab {
                    return self.move_archive_selection(id, 0, Some(true));
                }
            }
            Key::Named(Named::Enter) if is_arc => {
                if let Some(tab_id) = self.active_tab {
                    let action = self
                        .tabs
                        .iter()
                        .find(|t| t.meta.id == tab_id)
                        .and_then(|t| t.meta.archive_state())
                        .and_then(|a| {
                            let aid = a.active_entry_id?;
                            let idx = a.index.as_ref()?;
                            if idx.is_dir(aid) {
                                Some(Ok(idx.path_of(aid).to_string()))
                            } else {
                                Some(Err(aid))
                            }
                        });
                    match action {
                        Some(Ok(dir)) => return self.update(Message::ArchiveNavigateDir(dir)),
                        Some(Err(eid)) => self.trigger_archive_peek(tab_id, eid),
                        None => {}
                    }
                }
            }
            Key::Named(Named::Backspace) if is_arc => {
                return self.update(Message::ArchiveNavigateUp);
            }
            Key::Named(Named::ArrowUp) if is_arc => {
                if let Some(id) = self.active_tab {
                    return self.move_archive_selection(id, -1, None);
                }
            }
            Key::Named(Named::ArrowDown) if is_arc => {
                if let Some(id) = self.active_tab {
                    return self.move_archive_selection(id, 1, None);
                }
            }
            Key::Named(Named::PageDown) if is_doc => {
                return self.update(Message::DocStepPage(1));
            }
            Key::Named(Named::PageUp) if is_doc => {
                return self.update(Message::DocStepPage(-1));
            }
            Key::Named(Named::Home) if is_doc => {
                return self.update(Message::DocGotoPage(0));
            }
            Key::Named(Named::End) if is_doc => {
                if let Some(last) = self
                    .active_entry()
                    .and_then(|e| e.meta.document_state())
                    .map(|d| d.page_count.saturating_sub(1))
                {
                    return self.update(Message::DocGotoPage(last));
                }
            }
            Key::Named(Named::Space) if !is_doc && !is_dc && !is_arc && !is_font && !is_ies => {
                if is_m3d {
                    return self.update(Message::Model3DToggleAnimPlay);
                } else if is_video {
                    return self.update(Message::VideoTogglePause);
                } else if is_audio {
                    return self.update(Message::AudioTogglePause);
                } else if self.compare_mode == CompareMode::Blink {
                    self.blink_show_ref = true;
                } else {
                    return self.update(Message::ToggleAnimationPlay);
                }
            }
            Key::Named(Named::ArrowLeft) if !is_dc && !is_arc && !is_font && !is_ies => {
                if is_doc {
                    return self.update(Message::DocStepPage(if doc_rtl { 1 } else { -1 }));
                } else if is_video {
                    return self.update(Message::VideoSeekRelative(-5.0));
                } else if is_audio {
                    return self.update(Message::AudioSeekRelative(-5.0));
                }
                return self.update(Message::StepFrame(-1));
            }
            Key::Named(Named::ArrowRight) if !is_dc && !is_arc && !is_font && !is_ies => {
                if is_doc {
                    return self.update(Message::DocStepPage(if doc_rtl { -1 } else { 1 }));
                } else if is_video {
                    return self.update(Message::VideoSeekRelative(5.0));
                } else if is_audio {
                    return self.update(Message::AudioSeekRelative(5.0));
                }
                return self.update(Message::StepFrame(1));
            }
            Key::Named(Named::ArrowUp) if is_video => {
                return self.update(Message::VideoAdjustVolume(5.0));
            }
            Key::Named(Named::ArrowDown) if is_video => {
                return self.update(Message::VideoAdjustVolume(-5.0));
            }
            Key::Named(Named::ArrowUp) if is_audio => {
                return self.update(Message::AudioAdjustVolume(5.0));
            }
            Key::Named(Named::ArrowDown) if is_audio => {
                return self.update(Message::AudioAdjustVolume(-5.0));
            }
            Key::Character(ref ch) => match ch.as_str().to_ascii_lowercase().as_str() {
                "w" if ctrl => {
                    if let Some(id) = self.active_tab {
                        return self.update(Message::CloseTab(id));
                    }
                }
                "t" if ctrl && shift => {
                    return self.update(Message::ReopenClosedTab);
                }
                "t" if ctrl => {
                    return self.update(Message::NewTab);
                }
                "o" if ctrl => {
                    return self.update(Message::OpenFilesDialog);
                }
                "a" if ctrl && is_arc => {
                    let _ = self.with_active_archive_mut(|a| {
                        a.selected_ids.clear();
                        for &id in a.visible_ids.iter() {
                            a.selected_ids.insert(id);
                        }
                    });
                }
                "f" if ctrl => {
                    return self.update(Message::GlobalFind);
                }
                "g" if ctrl && is_doc => {
                    return self.update(Message::DocFocusPageInput);
                }
                "g" if ctrl && is_dc => {
                    return self.update(Message::DataCodeFocusGoToLine);
                }
                "s" if ctrl && !is_audio && !is_doc && !is_dc && !is_arc && !is_font && !is_ies => {
                    if is_video {
                        return self.update(Message::VideoSnapshot);
                    }
                    return self.update(Message::SaveCopyAs);
                }
                "c" if ctrl && !is_video && !is_audio && !is_doc && !is_dc && !is_arc && !is_font && !is_ies => {
                    return self.update(Message::CopyImageToClipboard);
                }
                "k" if ctrl => {
                    return self.update(Message::ToggleTabSearch);
                }
                "g" if ctrl && is_video => {
                    return self.update(Message::VideoFocusJumpToTime);
                }
                "f" if !ctrl => {
                    if is_m3d {
                        return self.update(Message::Model3DResetCamera);
                    }
                    return self.update(Message::ToggleFullscreenCanvas);
                }
                "i" if !ctrl => {
                    return self.update(Message::ToggleInspector);
                }
                "r" if !ctrl && is_m3d => {
                    return self.update(Message::Model3DResetCamera);
                }
                "1" if !ctrl && is_m3d => {
                    return self.update(Message::Model3DSetPresetView(Model3DCameraPreset::Front));
                }
                "3" if !ctrl && is_m3d => {
                    return self.update(Message::Model3DSetPresetView(Model3DCameraPreset::Right));
                }
                "7" if !ctrl && is_m3d => {
                    return self.update(Message::Model3DSetPresetView(Model3DCameraPreset::Top));
                }
                "5" if !ctrl && is_m3d => {
                    return self.update(Message::Model3DToggleOrtho);
                }
                "g" if !ctrl && is_m3d => {
                    return self.update(Message::Model3DToggleGrid);
                }
                "b" if !ctrl && is_m3d => {
                    return self.update(Message::Model3DToggleBbox);
                }
                "w" if !ctrl && is_m3d => {
                    return self.update(Message::Model3DToggleWireframe);
                }
                "t" if !ctrl && is_m3d => {
                    return self.update(Message::Model3DToggleTurntable);
                }
                "," if !ctrl && is_m3d => {
                    return self.update(Message::Model3DStepAnim(-1.0 / 30.0));
                }
                "." if !ctrl && is_m3d => {
                    return self.update(Message::Model3DStepAnim(1.0 / 30.0));
                }
                "m" if !ctrl && is_m3d => {
                    return self.update(Message::Model3DToggleMeasureMode);
                }
                "m" if !ctrl && is_video => {
                    return self.update(Message::VideoToggleMute);
                }
                "m" if !ctrl && is_audio => {
                    return self.update(Message::AudioToggleMute);
                }
                "r" if !ctrl && is_doc => {
                    return self.update(Message::DocRotateCw);
                }
                "," if !ctrl && is_video => {
                    return self.update(Message::VideoFrameBackStep);
                }
                "." if !ctrl && is_video => {
                    return self.update(Message::VideoFrameStep);
                }
                "j" if !ctrl && is_video => {
                    return self.update(Message::VideoAdjustAudioDelay(-50));
                }
                "k" if !ctrl && is_video => {
                    return self.update(Message::VideoAdjustAudioDelay(50));
                }
                "g" if !ctrl && is_video => {
                    return self.update(Message::VideoAdjustSubDelay(-50));
                }
                "h" if !ctrl && is_video => {
                    return self.update(Message::VideoAdjustSubDelay(50));
                }
                "r" if !ctrl && !is_video && !is_audio && !is_doc && !is_dc && !is_m3d && !is_arc && !is_font && !is_ies => {
                    return self.update(Message::PinReferenceTab);
                }
                "0" if !is_video && !is_audio && !is_doc && !is_dc && !is_m3d && !is_arc && !is_font && !is_ies => {
                    return self.update(Message::CanvasFit);
                }
                "1" if !is_video && !is_audio && !is_doc && !is_dc && !is_m3d && !is_arc && !is_font && !is_ies => {
                    return self.update(Message::CanvasActualSize);
                }
                _ => {}
            },
            _ => {}
        }

        Task::none()
    }

    fn view(&self) -> Element<'_, Message> {
        let tab_bar = view_tab_strip(
            &self.tabs,
            self.active_tab,
            self.hovered_tab,
            self.tab_scroll_offset,
            self.window_size.0,
            self.is_maximized,
            self.tab_search_open,
            self.theme,
            &self.i18n,
        );

        let active_entry = self.active_entry();
        let active_decoded = self.active_tab.and_then(|id| self.cache_peek(id));

        let mut root_col: Vec<Element<'_, Message>> = vec![tab_bar];

        // Context-sensitive bar (morphs between Image, Video, Audio, Document, DataCode, Model3D, Archive, Font, and Photometric modes; hidden in fullscreen)
        if let Some(entry) = active_entry {
            let allow_converter_ipc = self.ameba_ipc.is_some()
                && !entry.is_peeked()
                && !is_path_inside_peek_root(&entry.meta.path);
            if !entry.is_new_tab && !self.fullscreen_canvas {
                if entry.is_font() {
                    if let Some(fstate) = entry.meta.font_state() {
                        root_col.push(view_font_context_bar(
                            fstate,
                            self.inspector_open,
                            self.theme,
                            &self.i18n,
                        ));
                    }
                } else if entry.is_photometric() {
                    if let Some(pstate) = entry.meta.photometric_state() {
                        let log_scale = self
                            .photometric_log_scale
                            .get(&entry.meta.id)
                            .copied()
                            .unwrap_or(false);
                        root_col.push(view_photometric_context_bar(
                            pstate,
                            log_scale,
                            self.inspector_open,
                            self.theme,
                            &self.i18n,
                        ));
                    }
                } else if entry.is_archive() {
                    if let Some(astate) = entry.meta.archive_state() {
                        let (can_up, can_peek, can_extract_sel, can_extract_all) =
                            Self::archive_action_flags(astate);
                        root_col.push(view_archive_context_bar(
                            astate,
                            self.window_size.0,
                            can_up,
                            can_peek,
                            can_extract_sel,
                            can_extract_all,
                            self.archive_more_menu_open,
                            self.inspector_open,
                            self.theme,
                            &self.i18n,
                        ));
                    }
                } else if entry.is_model3d() {
                    if let Some(mstate) = entry.meta.model3d_state() {
                        let scene_ref = self.m3d_scenes.get(&entry.meta.id).map(|(_, s)| s.as_ref());
                        let studio = self
                            .m3d_studio
                            .get(&entry.meta.id)
                            .unwrap_or(&self.m3d_default_studio);
                        root_col.push(view_model3d_context_bar(
                            mstate,
                            studio,
                            scene_ref,
                            self.m3d_turntable_progress,
                            self.inspector_open,
                            allow_converter_ipc,
                            self.theme,
                            &self.i18n,
                        ));
                    }
                } else if entry.is_data_code() {
                    if let Some(dstate) = entry.meta.data_code_state() {
                        let loaded = self.dc_cache.get(&entry.meta.id).map(|a| a.as_ref());
                        root_col.push(view_data_code_context_bar(
                            dstate,
                            loaded,
                            self.inspector_open,
                            allow_converter_ipc,
                            self.theme,
                            &self.i18n,
                        ));
                    }
                } else if entry.is_document() {
                    if let Some(dstate) = entry.meta.document_state() {
                        let eff_zoom = self.active_doc_effective_zoom(dstate);
                        root_col.push(view_document_context_bar(
                            dstate,
                            eff_zoom,
                            &self.doc_page_input,
                            self.inspector_open,
                            allow_converter_ipc,
                            self.theme,
                            &self.i18n,
                        ));
                    }
                } else if entry.is_audio() {
                    if let Some(astate) = entry.meta.audio_state() {
                        root_col.push(view_audio_context_bar(
                            astate,
                            self.inspector_open,
                            self.audio_drawer_tab,
                            allow_converter_ipc,
                            self.theme,
                            &self.i18n,
                        ));
                    }
                } else if entry.is_video() {
                    if let Some(vstate) = entry.meta.video_state() {
                        root_col.push(view_video_context_bar(
                            vstate,
                            self.inspector_open,
                            self.video_drawer_tab,
                            allow_converter_ipc,
                            self.theme,
                            &self.i18n,
                        ));
                    }
                } else {
                    let bar = view_context_bar(
                        entry,
                        active_decoded.map(|a| a.as_ref()),
                        self.reference_tab.is_some(),
                        self.reference_tab == Some(entry.meta.id),
                        self.compare_mode,
                        self.crop_mode,
                        self.draft_crop,
                        self.inspector_open,
                        allow_converter_ipc,
                        self.theme,
                        &self.i18n,
                    );
                    root_col.push(bar);
                }
            }

            // Optional Layer B engine banners (ImageMagick / libmpv / Document / Model3D / 7-Zip)
            if entry.needs_magick && !self.magick_banner_dismissed {
                root_col.push(view_magick_banner(self.theme, &self.i18n));
            }
            if entry.needs_libmpv && !self.mpv_banner_dismissed {
                root_col.push(view_libmpv_banner(self.theme, &self.i18n));
            }
            if let Some(backend) = entry.doc_needs_backend.as_deref() {
                if !self.doc_banner_dismissed {
                    root_col.push(view_doc_backend_banner(backend, self.theme, &self.i18n));
                }
            }
            if let Some(backend) = entry.model3d_needs_backend.as_deref() {
                if !self.m3d_banner_dismissed {
                    root_col.push(view_model3d_backend_banner(backend, self.theme, &self.i18n));
                }
            }
            if let Some(astate) = entry.meta.archive_state() {
                if astate.backend_missing && !astate.backend_banner_dismissed {
                    root_col.push(view_archive_backend_banner(self.theme, &self.i18n));
                }
            }
        }

        // Main workspace body (New Tab drop-zone OR Video host + transport OR Image GPU canvas)
        let body: Element<'_, Message> = match active_entry {
            None => view_new_tab(&self.recent_files, self.theme, &self.i18n),
            Some(entry) if entry.is_new_tab => {
                view_new_tab(&self.recent_files, self.theme, &self.i18n)
            }
            Some(entry) if entry.is_font() => {
                let fstate = entry.meta.font_state();
                let (vp_w, vp_h) = self.canvas_viewport_size();
                let font_surface: Element<'_, Message> = if let Some(fs) = fstate {
                    let sy = self
                        .font_glyph_scroll_y
                        .get(&entry.meta.id)
                        .copied()
                        .unwrap_or(0.0);
                    let seg = self
                        .font_glyph_segment_start
                        .get(&entry.meta.id)
                        .copied()
                        .unwrap_or(0);
                    view_font_canvas(
                        entry.meta.id,
                        fs,
                        sy,
                        seg,
                        vp_w,
                        vp_h,
                        self.theme,
                        &self.i18n,
                    )
                } else {
                    container(Space::new(Length::Fill, Length::Fill))
                        .width(Length::Fill)
                        .height(Length::Fill)
                        .style(|_t| self.theme.surface_style())
                        .into()
                };

                let mut main_row: Vec<Element<'_, Message>> = Vec::with_capacity(3);
                if self.i18n.is_rtl() {
                    if let (true, Some(fs)) = (self.inspector_open, fstate) {
                        main_row.push(view_font_drawer(entry, fs, self.theme, &self.i18n));
                    }
                    main_row.push(font_surface);
                    if self.tab_search_open {
                        main_row.push(view_tab_search_panel(
                            &self.tabs,
                            self.active_tab,
                            &self.tab_search_query,
                            !self.closed_stack.is_empty(),
                            self.theme,
                            &self.i18n,
                        ));
                    }
                } else {
                    if self.tab_search_open {
                        main_row.push(view_tab_search_panel(
                            &self.tabs,
                            self.active_tab,
                            &self.tab_search_query,
                            !self.closed_stack.is_empty(),
                            self.theme,
                            &self.i18n,
                        ));
                    }
                    main_row.push(font_surface);
                    if let (true, Some(fs)) = (self.inspector_open, fstate) {
                        main_row.push(view_font_drawer(entry, fs, self.theme, &self.i18n));
                    }
                }
                row(main_row)
                    .width(Length::Fill)
                    .height(Length::Fill)
                    .into()
            }
            Some(entry) if entry.is_photometric() => {
                let pstate = entry.meta.photometric_state();
                let (_vp_w, vp_h) = self.canvas_viewport_size();
                let log_scale = self
                    .photometric_log_scale
                    .get(&entry.meta.id)
                    .copied()
                    .unwrap_or(false);
                let wall_handle = self.photometric_wall_wash_handles.get(&entry.meta.id);
                let ies_surface: Element<'_, Message> = if let Some(ps) = pstate {
                    view_photometric_canvas(ps, wall_handle, log_scale, self.theme, &self.i18n)
                } else {
                    container(Space::new(Length::Fill, Length::Fill))
                        .width(Length::Fill)
                        .height(Length::Fill)
                        .style(|_t| self.theme.surface_style())
                        .into()
                };

                let search_q = self
                    .photometric_search
                    .get(&entry.meta.id)
                    .map(String::as_str)
                    .unwrap_or("");
                let tbl_scroll = self
                    .photometric_table_scroll_y
                    .get(&entry.meta.id)
                    .copied()
                    .unwrap_or(0.0);
                let fsz = self.photometric_file_sizes.get(&entry.meta.id).copied();

                let mut main_row: Vec<Element<'_, Message>> = Vec::with_capacity(3);
                if self.i18n.is_rtl() {
                    if let (true, Some(ps)) = (self.inspector_open, pstate) {
                        main_row.push(view_photometric_drawer(
                            entry,
                            ps,
                            search_q,
                            tbl_scroll,
                            vp_h,
                            fsz,
                            self.theme,
                            &self.i18n,
                        ));
                    }
                    main_row.push(ies_surface);
                    if self.tab_search_open {
                        main_row.push(view_tab_search_panel(
                            &self.tabs,
                            self.active_tab,
                            &self.tab_search_query,
                            !self.closed_stack.is_empty(),
                            self.theme,
                            &self.i18n,
                        ));
                    }
                } else {
                    if self.tab_search_open {
                        main_row.push(view_tab_search_panel(
                            &self.tabs,
                            self.active_tab,
                            &self.tab_search_query,
                            !self.closed_stack.is_empty(),
                            self.theme,
                            &self.i18n,
                        ));
                    }
                    main_row.push(ies_surface);
                    if let (true, Some(ps)) = (self.inspector_open, pstate) {
                        main_row.push(view_photometric_drawer(
                            entry,
                            ps,
                            search_q,
                            tbl_scroll,
                            vp_h,
                            fsz,
                            self.theme,
                            &self.i18n,
                        ));
                    }
                }
                row(main_row)
                    .width(Length::Fill)
                    .height(Length::Fill)
                    .into()
            }
            Some(entry) if entry.is_archive() => {
                let astate = entry.meta.archive_state();
                let (vp_w, vp_h) = self.canvas_viewport_size();
                let arc_surface: Element<'_, Message> = if let Some(a) = astate {
                    let (can_up, can_peek, can_extract_sel, can_extract_all) =
                        Self::archive_action_flags(a);
                    let pw_draft = self
                        .archive_password_inputs
                        .get(&entry.meta.id)
                        .map(String::as_str)
                        .unwrap_or("");
                    let loading_started = self.archive_loading_started.get(&entry.meta.id).copied();
                    let seg_start = self
                        .archive_segment_start
                        .get(&entry.meta.id)
                        .copied()
                        .unwrap_or(0);
                    let cancelling_extract =
                        self.archive_cancelling_extract.contains(&entry.meta.id);
                    view_archive_canvas(
                        entry,
                        a,
                        pw_draft,
                        self.archive_busy_now,
                        loading_started,
                        seg_start,
                        vp_w,
                        vp_h,
                        cancelling_extract,
                        self.archive_columns_menu_open,
                        self.archive_more_menu_open,
                        can_up,
                        can_peek,
                        can_extract_sel,
                        can_extract_all,
                        self.theme,
                        &self.i18n,
                    )
                } else {
                    container(Space::new(Length::Fill, Length::Fill))
                        .width(Length::Fill)
                        .height(Length::Fill)
                        .style(|_t| self.theme.surface_style())
                        .into()
                };

                let mut main_row: Vec<Element<'_, Message>> = Vec::with_capacity(3);
                if self.i18n.is_rtl() {
                    if let (true, Some(a)) = (self.inspector_open, astate) {
                        main_row.push(view_archive_drawer(entry, a, self.theme, &self.i18n));
                    }
                    main_row.push(arc_surface);
                    if self.tab_search_open {
                        main_row.push(view_tab_search_panel(
                            &self.tabs,
                            self.active_tab,
                            &self.tab_search_query,
                            !self.closed_stack.is_empty(),
                            self.theme,
                            &self.i18n,
                        ));
                    }
                } else {
                    if self.tab_search_open {
                        main_row.push(view_tab_search_panel(
                            &self.tabs,
                            self.active_tab,
                            &self.tab_search_query,
                            !self.closed_stack.is_empty(),
                            self.theme,
                            &self.i18n,
                        ));
                    }
                    main_row.push(arc_surface);
                    if let (true, Some(a)) = (self.inspector_open, astate) {
                        main_row.push(view_archive_drawer(entry, a, self.theme, &self.i18n));
                    }
                }
                row(main_row)
                    .width(Length::Fill)
                    .height(Length::Fill)
                    .into()
            }
            Some(entry) if entry.is_model3d() => {
                let mstate = entry.meta.model3d_state();
                let scene_pair = self.m3d_scenes.get(&entry.meta.id);
                let studio = self
                    .m3d_studio
                    .get(&entry.meta.id)
                    .unwrap_or(&self.m3d_default_studio);
                let audit = self.m3d_audits.get(&entry.meta.id);
                let (ibl_id, ibl) = self.active_m3d_ibl(entry.meta.id);
                let live_ids: Vec<TabId> = self.tabs.iter().map(|t| t.meta.id).collect();
                let m3d_surface: Element<'_, Message> = if let Some(ms) = mstate {
                    let is_loading = entry.model3d_loading && scene_pair.is_none();
                    let loading_stage = if is_loading {
                        self.m3d_scheduler.current_stage(entry.meta.id)
                    } else {
                        None
                    };
                    let loading_elapsed_secs = if is_loading {
                        self.m3d_loading_started
                            .get(&entry.meta.id)
                            .map(|&started| {
                                self.m3d_loading_now
                                    .saturating_duration_since(started)
                                    .as_secs_f32()
                            })
                            .unwrap_or(0.0)
                    } else {
                        0.0
                    };
                    view_model3d_canvas(
                        entry,
                        ms,
                        studio,
                        ibl_id,
                        ibl,
                        scene_pair.map(|(_, s)| s),
                        scene_pair.map(|(g, _)| *g).unwrap_or(0),
                        self.m3d_morph_revision,
                        live_ids,
                        self.m3d_snapshot_req_id,
                        std::sync::Arc::clone(&self.m3d_snapshot_slot),
                        loading_stage,
                        loading_elapsed_secs,
                        self.theme,
                        &self.i18n,
                    )
                } else {
                    container(Space::new(Length::Fill, Length::Fill))
                        .width(Length::Fill)
                        .height(Length::Fill)
                        .style(|_t| self.theme.surface_style())
                        .into()
                };

                let mut main_row: Vec<Element<'_, Message>> = Vec::with_capacity(3);
                if self.i18n.is_rtl() {
                    if let (true, Some(ms)) = (self.inspector_open, mstate) {
                        main_row.push(view_model3d_drawer(
                            entry,
                            ms,
                            studio,
                            scene_pair.map(|(_, s)| s.as_ref()),
                            audit,
                            self.theme,
                            &self.i18n,
                        ));
                    }
                    main_row.push(m3d_surface);
                    if self.tab_search_open {
                        main_row.push(view_tab_search_panel(
                            &self.tabs,
                            self.active_tab,
                            &self.tab_search_query,
                            !self.closed_stack.is_empty(),
                            self.theme,
                            &self.i18n,
                        ));
                    }
                } else {
                    if self.tab_search_open {
                        main_row.push(view_tab_search_panel(
                            &self.tabs,
                            self.active_tab,
                            &self.tab_search_query,
                            !self.closed_stack.is_empty(),
                            self.theme,
                            &self.i18n,
                        ));
                    }
                    main_row.push(m3d_surface);
                    if let (true, Some(ms)) = (self.inspector_open, mstate) {
                        main_row.push(view_model3d_drawer(
                            entry,
                            ms,
                            studio,
                            scene_pair.map(|(_, s)| s.as_ref()),
                            audit,
                            self.theme,
                            &self.i18n,
                        ));
                    }
                }
                row(main_row)
                    .width(Length::Fill)
                    .height(Length::Fill)
                    .into()
            }
            Some(entry) if entry.is_data_code() => {
                let dstate = entry.meta.data_code_state();
                let loaded = self.dc_cache.get(&entry.meta.id).map(|a| a.as_ref());
                let dc_surface: Element<'_, Message> = if let Some(ds) = dstate {
                    view_data_code_canvas(
                        entry,
                        ds,
                        loaded,
                        &self.dc_highlights,
                        &self.dc_md_highlights,
                        &self.dc_flat_tree,
                        &self.dc_table_indices,
                        self.dc_sqlite_offset,
                        self.dc_scroll_y,
                        self.dc_viewport_h.max(self.canvas_viewport_size().1),
                        self.theme,
                        &self.i18n,
                    )
                } else {
                    container(Space::new(Length::Fill, Length::Fill))
                        .width(Length::Fill)
                        .height(Length::Fill)
                        .style(|_t| self.theme.surface_style())
                        .into()
                };

                let mut main_row: Vec<Element<'_, Message>> = Vec::with_capacity(3);
                if self.i18n.is_rtl() {
                    if let (true, Some(ds)) = (self.inspector_open, dstate) {
                        main_row.push(view_data_code_drawer(
                            entry,
                            ds,
                            loaded,
                            self.theme,
                            &self.i18n,
                        ));
                    }
                    main_row.push(dc_surface);
                    if self.tab_search_open {
                        main_row.push(view_tab_search_panel(
                            &self.tabs,
                            self.active_tab,
                            &self.tab_search_query,
                            !self.closed_stack.is_empty(),
                            self.theme,
                            &self.i18n,
                        ));
                    }
                } else {
                    if self.tab_search_open {
                        main_row.push(view_tab_search_panel(
                            &self.tabs,
                            self.active_tab,
                            &self.tab_search_query,
                            !self.closed_stack.is_empty(),
                            self.theme,
                            &self.i18n,
                        ));
                    }
                    main_row.push(dc_surface);
                    if let (true, Some(ds)) = (self.inspector_open, dstate) {
                        main_row.push(view_data_code_drawer(
                            entry,
                            ds,
                            loaded,
                            self.theme,
                            &self.i18n,
                        ));
                    }
                }
                row(main_row)
                    .width(Length::Fill)
                    .height(Length::Fill)
                    .into()
            }
            Some(entry) if entry.is_document() => {
                let dstate = entry.meta.document_state();
                let doc_surface: Element<'_, Message> = if let Some(ds) = dstate {
                    let eff_zoom = self.active_doc_effective_zoom(ds);
                    let dpi = quantize_doc_dpi(eff_zoom, self.scale_factor);
                    view_document_canvas(
                        entry,
                        ds,
                        &self.doc_page_handles,
                        &self.doc_fallback_handles,
                        &self.doc_active_thumbs,
                        &self.doc_page_offsets,
                        self.doc_visible_range,
                        dpi,
                        self.canvas_viewport_size(),
                        &self.doc_password_input,
                        self.doc_password_error.as_deref(),
                        &self.doc_expanded_slide_notes,
                        self.theme,
                        &self.i18n,
                    )
                } else {
                    container(Space::new(Length::Fill, Length::Fill))
                        .width(Length::Fill)
                        .height(Length::Fill)
                        .style(|_t| self.theme.surface_style())
                        .into()
                };

                let mut main_row: Vec<Element<'_, Message>> = Vec::with_capacity(3);
                if self.i18n.is_rtl() {
                    if let (true, Some(ds)) = (self.inspector_open, dstate) {
                        main_row.push(view_document_drawer(
                            entry,
                            ds,
                            &self.doc_active_thumbs,
                            &self.doc_collapsed_outline,
                            self.theme,
                            &self.i18n,
                        ));
                    }
                    main_row.push(doc_surface);
                    if self.tab_search_open {
                        main_row.push(view_tab_search_panel(
                            &self.tabs,
                            self.active_tab,
                            &self.tab_search_query,
                            !self.closed_stack.is_empty(),
                            self.theme,
                            &self.i18n,
                        ));
                    }
                } else {
                    if self.tab_search_open {
                        main_row.push(view_tab_search_panel(
                            &self.tabs,
                            self.active_tab,
                            &self.tab_search_query,
                            !self.closed_stack.is_empty(),
                            self.theme,
                            &self.i18n,
                        ));
                    }
                    main_row.push(doc_surface);
                    if let (true, Some(ds)) = (self.inspector_open, dstate) {
                        main_row.push(view_document_drawer(
                            entry,
                            ds,
                            &self.doc_active_thumbs,
                            &self.doc_collapsed_outline,
                            self.theme,
                            &self.i18n,
                        ));
                    }
                }
                row(main_row)
                    .width(Length::Fill)
                    .height(Length::Fill)
                    .into()
            }
            Some(entry) if entry.is_audio() => {
                let astate = entry.meta.audio_state();
                let analysis_ref = self
                    .active_audio_analysis
                    .as_ref()
                    .filter(|(tid, _)| *tid == entry.meta.id)
                    .map(|(_, an)| an);
                let sliced_spec = self
                    .active_spec_slice_cache
                    .as_ref()
                    .filter(|(tid, _, _, _)| *tid == entry.meta.id)
                    .map(|(_, _, _, h)| h);
                let audio_surface: Element<'_, Message> = if let Some(ast) = astate {
                    view_audio_canvas(
                        entry,
                        ast,
                        analysis_ref,
                        sliced_spec,
                        self.audio_canvas_hover,
                        self.theme,
                        &self.i18n,
                    )
                } else {
                    container(Space::new(Length::Fill, Length::Fill))
                        .width(Length::Fill)
                        .height(Length::Fill)
                        .style(|_t| self.theme.surface_style())
                        .into()
                };

                let mut main_row: Vec<Element<'_, Message>> = Vec::with_capacity(3);
                if self.i18n.is_rtl() {
                    if let (true, Some(ast)) = (self.inspector_open, astate) {
                        main_row.push(view_audio_drawer(
                            entry,
                            ast,
                            entry.audio_metadata.as_ref(),
                            analysis_ref.map(|a| a.as_ref()),
                            self.audio_drawer_tab,
                            &self.audio_tag_search,
                            self.theme,
                            &self.i18n,
                        ));
                    }
                    main_row.push(audio_surface);
                    if self.tab_search_open {
                        main_row.push(view_tab_search_panel(
                            &self.tabs,
                            self.active_tab,
                            &self.tab_search_query,
                            !self.closed_stack.is_empty(),
                            self.theme,
                            &self.i18n,
                        ));
                    }
                } else {
                    if self.tab_search_open {
                        main_row.push(view_tab_search_panel(
                            &self.tabs,
                            self.active_tab,
                            &self.tab_search_query,
                            !self.closed_stack.is_empty(),
                            self.theme,
                            &self.i18n,
                        ));
                    }
                    main_row.push(audio_surface);
                    if let (true, Some(ast)) = (self.inspector_open, astate) {
                        main_row.push(view_audio_drawer(
                            entry,
                            ast,
                            entry.audio_metadata.as_ref(),
                            analysis_ref.map(|a| a.as_ref()),
                            self.audio_drawer_tab,
                            &self.audio_tag_search,
                            self.theme,
                            &self.i18n,
                        ));
                    }
                }

                let audio_with_panels: Element<'_, Message> = row(main_row)
                    .width(Length::Fill)
                    .height(Length::Fill)
                    .into();

                if !self.fullscreen_canvas {
                    if let Some(ast) = astate {
                        let transport = view_audio_transport(
                            ast,
                            self.audio_show_remaining,
                            self.audio_transport_hover,
                            self.theme,
                            &self.i18n,
                        );
                        column![audio_with_panels, transport]
                            .width(Length::Fill)
                            .height(Length::Fill)
                            .into()
                    } else {
                        audio_with_panels
                    }
                } else {
                    audio_with_panels
                }
            }
            Some(entry) if entry.is_video() => {
                let vstate = entry.meta.video_state();
                let video_surface: Element<'_, Message> = if let Some(err) = entry.error.as_deref() {
                    container(
                        column![
                            icons::icon(icons::ALERT, 32.0, self.theme.danger),
                            ui_text(self.i18n.t("decode_failed"))
                                .size(16)
                                .color(self.theme.text_primary),
                            ui_text(ltr_isolate(err))
                                .size(12)
                                .color(self.theme.text_muted),
                        ]
                        .spacing(8)
                        .align_x(Horizontal::Center),
                    )
                    .width(Length::Fill)
                    .height(Length::Fill)
                    .center_x(Length::Fill)
                    .center_y(Length::Fill)
                    .style(|_t| self.theme.surface_style())
                    .into()
                } else {
                    // Live zero-copy Win32 child HWND sits cleanly over this exact region
                    container(Space::new(Length::Fill, Length::Fill))
                        .width(Length::Fill)
                        .height(Length::Fill)
                        .style(|_t| container::Style {
                            background: Some(Background::Color(rgb8(0, 0, 0))),
                            ..Default::default()
                        })
                        .into()
                };

                // Assemble side-docked Tab Search (300px) + live video + optional Right Drawer (320px)
                let mut main_row: Vec<Element<'_, Message>> = Vec::with_capacity(3);
                if self.i18n.is_rtl() {
                    if let (true, Some(vs)) = (self.inspector_open, vstate) {
                        main_row.push(view_video_drawer(
                            entry,
                            vs,
                            entry.video_info.as_ref(),
                            self.video_drawer_tab,
                            &self.jump_to_time_input,
                            self.theme,
                            &self.i18n,
                        ));
                    }
                    main_row.push(video_surface);
                    if self.tab_search_open {
                        main_row.push(view_tab_search_panel(
                            &self.tabs,
                            self.active_tab,
                            &self.tab_search_query,
                            !self.closed_stack.is_empty(),
                            self.theme,
                            &self.i18n,
                        ));
                    }
                } else {
                    if self.tab_search_open {
                        main_row.push(view_tab_search_panel(
                            &self.tabs,
                            self.active_tab,
                            &self.tab_search_query,
                            !self.closed_stack.is_empty(),
                            self.theme,
                            &self.i18n,
                        ));
                    }
                    main_row.push(video_surface);
                    if let (true, Some(vs)) = (self.inspector_open, vstate) {
                        main_row.push(view_video_drawer(
                            entry,
                            vs,
                            entry.video_info.as_ref(),
                            self.video_drawer_tab,
                            &self.jump_to_time_input,
                            self.theme,
                            &self.i18n,
                        ));
                    }
                }

                let video_with_panels: Element<'_, Message> = row(main_row)
                    .width(Length::Fill)
                    .height(Length::Fill)
                    .into();

                if !self.fullscreen_canvas {
                    if let Some(vs) = vstate {
                        let chapters = entry
                            .video_info
                            .as_ref()
                            .map(|m| m.chapters.as_slice())
                            .unwrap_or(&[]);
                        let transport = view_video_transport(
                            vs,
                            chapters,
                            self.video_show_remaining,
                            self.video_timeline_hover.as_ref(),
                            self.theme,
                            &self.i18n,
                        );
                        column![video_with_panels, transport]
                            .width(Length::Fill)
                            .height(Length::Fill)
                            .into()
                    } else {
                        video_with_panels
                    }
                } else {
                    video_with_panels
                }
            }
            Some(entry) => {
                let canvas_area: Element<'_, Message> = if let Some(decoded) = active_decoded {
                    let reference_pair = self.reference_tab.and_then(|ref_id| {
                        let ref_img = self.cache_peek(ref_id)?;
                        let ref_entry = self.tabs.iter().find(|t| t.meta.id == ref_id)?;
                        Some((ref_id, ref_entry.generation, ref_entry.meta.frame, Arc::clone(ref_img)))
                    });

                    let program = ViewportProgram {
                        tab_id: entry.meta.id,
                        generation: entry.generation,
                        frame_idx: entry.meta.frame,
                        primary_image: Arc::clone(decoded),
                        reference: reference_pair,
                        pan: entry.meta.pan,
                        zoom: entry.meta.zoom,
                        channel: entry.meta.channel,
                        exposure: entry.meta.exposure,
                        gamma: entry.meta.gamma,
                        tonemap: entry.meta.tonemap,
                        backdrop: entry.meta.backdrop,
                        pixel_art_lock: entry.meta.pixel_art_lock,
                        transform: entry.meta.transform,
                        compare_mode: self.compare_mode,
                        split_pos: self.split_pos,
                        blink_show_ref: self.blink_show_ref,
                        crop_mode: self.crop_mode,
                        draft_crop: self.draft_crop,
                        theme: self.theme,
                    };

                    let mut layers: Vec<Element<'_, Message>> = vec![view_gpu_canvas(program)];

                    if let Some(pill) = view_animation_pill(
                        decoded,
                        entry.meta.frame,
                        entry.meta.page,
                        self.anim_playing,
                        self.anim_speed,
                        self.theme,
                        &self.i18n,
                    ) {
                        layers.push(pill);
                    }

                    stack(layers).width(Length::Fill).height(Length::Fill).into()
                } else if entry.loading {
                    container(
                        ui_text(self.i18n.t("loading_image"))
                            .size(14)
                            .color(self.theme.text_muted),
                    )
                    .width(Length::Fill)
                    .height(Length::Fill)
                    .center_x(Length::Fill)
                    .center_y(Length::Fill)
                    .style(|_t| self.theme.surface_style())
                    .into()
                } else {
                    let err_msg = entry
                        .error
                        .as_deref()
                        .unwrap_or(self.i18n.t("decode_failed"));
                    container(
                        column![
                            icons::icon(icons::ALERT, 32.0, self.theme.danger),
                            ui_text(self.i18n.t("decode_failed"))
                                .size(16)
                                .color(self.theme.text_primary),
                            ui_text(ltr_isolate(err_msg))
                                .size(12)
                                .color(self.theme.text_muted),
                        ]
                        .spacing(8)
                        .align_x(Horizontal::Center),
                    )
                    .width(Length::Fill)
                    .height(Length::Fill)
                    .center_x(Length::Fill)
                    .center_y(Length::Fill)
                    .style(|_t| self.theme.surface_style())
                    .into()
                };

                let mut img_row: Vec<Element<'_, Message>> = Vec::with_capacity(3);
                if self.i18n.is_rtl() {
                    if self.inspector_open {
                        img_row.push(view_inspector(
                            entry,
                            self.hover_sample,
                            self.copied_swatch.map(|(i, _)| i),
                            &self.metadata_search,
                            self.theme,
                            &self.i18n,
                        ));
                    }
                    img_row.push(canvas_area);
                    if self.tab_search_open {
                        img_row.push(view_tab_search_panel(
                            &self.tabs,
                            self.active_tab,
                            &self.tab_search_query,
                            !self.closed_stack.is_empty(),
                            self.theme,
                            &self.i18n,
                        ));
                    }
                } else {
                    if self.tab_search_open {
                        img_row.push(view_tab_search_panel(
                            &self.tabs,
                            self.active_tab,
                            &self.tab_search_query,
                            !self.closed_stack.is_empty(),
                            self.theme,
                            &self.i18n,
                        ));
                    }
                    img_row.push(canvas_area);
                    if self.inspector_open {
                        img_row.push(view_inspector(
                            entry,
                            self.hover_sample,
                            self.copied_swatch.map(|(i, _)| i),
                            &self.metadata_search,
                            self.theme,
                            &self.i18n,
                        ));
                    }
                }
                row(img_row)
                    .width(Length::Fill)
                    .height(Length::Fill)
                    .into()
            }
        };

        // Overlay stack for New Tab side-docked Tab Search and Toast notification
        let body_with_new_tab_search: Element<'_, Message> = if self.tab_search_open
            && active_entry.is_none_or(|e| e.is_new_tab)
        {
            let search_panel = view_tab_search_panel(
                &self.tabs,
                self.active_tab,
                &self.tab_search_query,
                !self.closed_stack.is_empty(),
                self.theme,
                &self.i18n,
            );
            if self.i18n.is_rtl() {
                row![body, search_panel]
                    .width(Length::Fill)
                    .height(Length::Fill)
                    .into()
            } else {
                row![search_panel, body]
                    .width(Length::Fill)
                    .height(Length::Fill)
                    .into()
            }
        } else {
            body
        };

        let mut body_stack: Vec<Element<'_, Message>> = vec![body_with_new_tab_search];

        if let Some((toast_text, _)) = &self.toast {
            let theme = self.theme;
            let toast_el = container(
                container(ui_text(toast_text).size(12).color(rgb8(255, 255, 255)))
                    .padding([7, 14])
                    .style(move |_t| container::Style {
                        background: Some(Background::Color(with_alpha(theme.accent, 0.92))),
                        border: Border {
                            color: Color::TRANSPARENT,
                            width: 0.0,
                            radius: 8.0.into(),
                        },
                        ..Default::default()
                    }),
            )
            .width(Length::Fill)
            .height(Length::Fill)
            .align_x(Horizontal::Center)
            .align_y(Vertical::Top)
            .padding(Padding {
                top: 12.0,
                right: 0.0,
                bottom: 0.0,
                left: 0.0,
            });
            body_stack.push(toast_el.into());
        }

        root_col.push(
            stack(body_stack)
                .width(Length::Fill)
                .height(Length::Fill)
                .into(),
        );

        container(column(root_col).width(Length::Fill).height(Length::Fill))
            .width(Length::Fill)
            .height(Length::Fill)
            .style(|_t| self.theme.surface_style())
            .into()
    }

    /// Read-only snapshot lookup for active or pinned reference decoded image during `view(&self)`.
    fn cache_peek(&self, id: TabId) -> Option<&Arc<viewer_core::DecodedImage>> {
        if let Some((tid, img)) = &self.active_decoded {
            if *tid == id {
                return Some(img);
            }
        }
        if let Some((tid, img)) = &self.ref_decoded {
            if *tid == id {
                return Some(img);
            }
        }
        None
    }

    fn load_lrc_sidecar_path(&mut self, lrc_path: PathBuf) {
        let Ok(raw_text) = std::fs::read_to_string(&lrc_path) else {
            return;
        };
        let cues = parse_lrc(&raw_text);
        if cues.is_empty() {
            return;
        }
        if let Some(entry) = self.active_entry_mut() {
            if entry.is_audio() {
                let meta = entry
                    .audio_metadata
                    .get_or_insert_with(AudioMetadata::default);
                meta.synced_lyrics = cues;
                self.audio_drawer_tab = AudioDrawerTab::LyricsCues;
                self.show_toast(self.i18n.t("audio_section_lyrics").to_string());
            }
        }
    }

    fn refresh_active_spectrogram_slice(&mut self, id: TabId) {
        let Some((spec_tid, full_w, full_h, ref rgba)) = self.active_spec_rgba else {
            self.active_spec_slice_cache = None;
            return;
        };
        if spec_tid != id {
            return;
        }
        let (zoom, scroll) = self
            .tabs
            .iter()
            .find(|t| t.meta.id == id)
            .and_then(|t| t.meta.audio_state())
            .map(|a| (a.zoom, a.scroll_offset))
            .unwrap_or((1.0, 0.0));
        let (start_col, end_col, slice_w, slice_h, slice_bytes) =
            slice_spectrogram_rgba(rgba, full_w, full_h, zoom, scroll);
        if slice_w == 0 || slice_h == 0 {
            self.active_spec_slice_cache = None;
            return;
        }
        let already_cached = self
            .active_spec_slice_cache
            .as_ref()
            .is_some_and(|(tid, sc, ec, _)| *tid == id && *sc == start_col && *ec == end_col);
        if already_cached {
            return;
        }
        let handle = iced::widget::image::Handle::from_rgba(slice_w, slice_h, slice_bytes);
        self.active_spec_slice_cache = Some((id, start_col, end_col, handle));
    }
}

fn build_doc_page_handle(
    page: &RenderedDocPage,
    sepia: bool,
) -> iced::widget::image::Handle {
    let pixels = if sepia {
        apply_sepia_tint_rgba(&page.rgba)
    } else {
        page.rgba.clone()
    };
    iced::widget::image::Handle::from_rgba(page.width, page.height, pixels)
}

fn decode_cover_art_handle(bytes: &[u8]) -> Option<iced::widget::image::Handle> {
    let decoded = decode_bytes(bytes, None, &DecodeOptions::default()).ok()?;
    let (w, h, rgba) = decoded.buffer.to_rgba8_preview();
    if w == 0 || h == 0 {
        return None;
    }
    let max_dim = 192u32;
    if w <= max_dim && h <= max_dim {
        return Some(iced::widget::image::Handle::from_rgba(w, h, rgba));
    }
    let scale = (w.max(h) as f32) / (max_dim as f32);
    let dw = ((w as f32 / scale).round() as u32).max(1);
    let dh = ((h as f32 / scale).round() as u32).max(1);
    let mut small = vec![0u8; (dw * dh * 4) as usize];
    for y in 0..dh {
        let sy = ((y as f32 * h as f32 / dh as f32).floor() as u32).min(h - 1);
        for x in 0..dw {
            let sx = ((x as f32 * w as f32 / dw as f32).floor() as u32).min(w - 1);
            let s_idx = ((sy * w + sx) * 4) as usize;
            let d_idx = ((y * dw + x) * 4) as usize;
            small[d_idx..d_idx + 4].copy_from_slice(&rgba[s_idx..s_idx + 4]);
        }
    }
    Some(iced::widget::image::Handle::from_rgba(dw, dh, small))
}
