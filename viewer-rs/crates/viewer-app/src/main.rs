mod cli;
mod i18n;
mod icons;
mod ipc;
mod message;
mod state;
mod theme;
mod ui;

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{mpsc, Arc};
use std::time::{Duration, Instant};

use iced::alignment::{Horizontal, Vertical};
use iced::event;
use iced::keyboard::{self, key::Named, Key, Modifiers};
use iced::time;
use iced::widget::{column, container, row, stack, text_input, Space};
use iced::window;
use iced::{Background, Border, Color, Element, Length, Padding, Size, Subscription, Task, Theme};
use viewer_core::{
    apply_transforms, compute_histogram, compute_sha256, decode_bytes, discover_ffmpeg_path,
    discover_mpv_path, encode_jpeg, encode_png, encode_webp, extract_metadata, extract_palette,
    parse_lrc, render_spectrogram_rgba, AudioAnalysis, AudioAnalysisCache, AudioAnalysisScheduler,
    AudioMetadata, AudioTabState, BackdropMode, CropRect, DecodeOptions, DecodeScheduler,
    DecodedImageCache, Histogram, ImageMetadata, MpvEngine, MpvEventKind, PaletteSwatch,
    PixelSample, TabId, TabMeta, VideoLoopMode, VideoTabState, ViewerError,
};

use crate::cli::CliArgs;
use crate::i18n::{ltr_isolate, I18n};
use crate::ipc::{
    current_user_pipe_name, send_open_in_converter_async, start_pipe_server,
    try_forward_to_existing, IpcMessage,
};
use crate::message::{AudioDrawerTab, CompareMode, Message, PlaybackSpeed, VideoDrawerTab};
use crate::state::{
    active_pixel_buffer, compute_fit_zoom, compute_tab_strip_available_width,
    compute_visible_tab_window, effective_image_size, expand_input_paths, format_timecode,
    fuzzy_match_tab, is_lyrics_extension, parse_timecode, slice_spectrogram_rgba, Sha256State,
    TabEntry, AUDIO_EXTENSIONS, SUPPORTED_IMAGE_EXTENSIONS, VIDEO_EXTENSIONS,
    supported_media_extensions,
};
use crate::theme::{rgb8, ui_text, with_alpha, ViewerTheme};
use crate::ui::audio_transport::view_audio_transport;
use crate::ui::audio_view::view_audio_canvas;
use crate::ui::context_bar::{
    view_animation_pill, view_audio_context_bar, view_context_bar, view_libmpv_banner,
    view_magick_banner, view_video_context_bar, CONTEXT_BAR_HEIGHT,
};
use crate::ui::gpu_canvas::{view_gpu_canvas, ViewportProgram};
use crate::ui::inspector::{
    jump_to_time_input_id, view_audio_drawer, view_inspector, view_video_drawer, INSPECTOR_WIDTH,
};
use crate::ui::native_menu::{
    apply_win32_menu_theme, show_audio_speed_menu, show_video_native_menu, NativeMenuAction,
    VideoMenuKind,
};
use crate::ui::tab_strip::{
    view_new_tab, view_tab_search_panel, view_tab_strip, TITLEBAR_HEIGHT,
};
use crate::ui::video_host::{
    compute_video_host_rect, is_subtitle_extension, should_show_video_host, VideoHostEvent,
    VideoHostWindow,
};
use crate::ui::video_transport::view_video_transport;

fn main() -> iced::Result {
    let cli = CliArgs::parse_env();
    let pipe_name = current_user_pipe_name();

    // Single-instance check: forward to running GGU_Viewer if pipe accepts connection
    let forward_msg = IpcMessage::open_files_from_cli(&cli);
    if try_forward_to_existing(&pipe_name, &forward_msg) {
        return Ok(());
    }

    let ipc_rx = start_pipe_server(pipe_name);

    let init_box = std::sync::Mutex::new(Some((cli, ipc_rx)));

    iced::application(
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
    })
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
    ameba_ipc: Option<String>,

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
            ameba_ipc: cli.ameba_ipc,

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
        Subscription::batch([tick, events])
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
        let expanded = expand_input_paths(inputs);
        if expanded.is_empty() {
            return;
        }

        // Remove an initial lone empty New Tab if replacing it
        if self.tabs.len() == 1 && self.tabs[0].is_new_tab {
            self.tabs.clear();
        }

        let mut first_opened: Option<TabId> = None;
        for path in expanded {
            // Focus existing tab if already open
            if let Some(existing) = self
                .tabs
                .iter()
                .find(|t| !t.is_new_tab && t.meta.path == path)
            {
                if first_opened.is_none() {
                    first_opened = Some(existing.meta.id);
                }
                continue;
            }

            let id = self.alloc_tab_id();
            let entry = TabEntry::new_media(id, path.clone());
            self.tabs.push(entry);
            self.record_recent(path);
            if first_opened.is_none() {
                first_opened = Some(id);
            }
        }

        if let Some(id) = first_opened {
            self.select_tab(id);
        }
    }

    fn record_recent(&mut self, path: PathBuf) {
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
        self.video_timeline_hover = None;
        self.audio_canvas_hover = None;
        self.audio_transport_hover = None;
        self.ensure_tab_visible_in_strip(idx);

        if self.tabs[idx].is_video() {
            self.activate_video_tab(id);
        } else if self.tabs[idx].is_audio() {
            self.activate_audio_tab(id);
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
        if !removed.is_new_tab {
            self.closed_stack.push(removed.meta);
            if self.closed_stack.len() > 64 {
                self.closed_stack.remove(0);
            }
        }
        self.cache.remove(id);
        self.audio_cache.remove(id);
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
                if self.active_entry().is_some_and(TabEntry::is_audio)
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
                if let Some(files) = rfd::FileDialog::new()
                    .add_filter("Supported Media", &all_media)
                    .add_filter("Images", SUPPORTED_IMAGE_EXTENSIONS)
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

            // Outbound AMEBA IPC
            Message::OpenInConverter => {
                if let (Some(pipe), Some(entry)) =
                    (self.ameba_ipc.clone(), self.active_entry())
                {
                    if !entry.is_new_tab {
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
                } else if self.crop_mode {
                    self.crop_mode = false;
                    self.draft_crop = None;
                } else if self.fullscreen_canvas {
                    return self.update(Message::ToggleFullscreenCanvas);
                }
            }
            Key::Named(Named::Space) => {
                if is_video {
                    return self.update(Message::VideoTogglePause);
                } else if is_audio {
                    return self.update(Message::AudioTogglePause);
                } else if self.compare_mode == CompareMode::Blink {
                    self.blink_show_ref = true;
                } else {
                    return self.update(Message::ToggleAnimationPlay);
                }
            }
            Key::Named(Named::ArrowLeft) => {
                if is_video {
                    return self.update(Message::VideoSeekRelative(-5.0));
                } else if is_audio {
                    return self.update(Message::AudioSeekRelative(-5.0));
                }
                return self.update(Message::StepFrame(-1));
            }
            Key::Named(Named::ArrowRight) => {
                if is_video {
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
                "s" if ctrl && !is_audio => {
                    if is_video {
                        return self.update(Message::VideoSnapshot);
                    }
                    return self.update(Message::SaveCopyAs);
                }
                "c" if ctrl && !is_video && !is_audio => {
                    return self.update(Message::CopyImageToClipboard);
                }
                "k" if ctrl => {
                    return self.update(Message::ToggleTabSearch);
                }
                "g" if ctrl && is_video => {
                    return self.update(Message::VideoFocusJumpToTime);
                }
                "f" if !ctrl => {
                    return self.update(Message::ToggleFullscreenCanvas);
                }
                "i" if !ctrl => {
                    return self.update(Message::ToggleInspector);
                }
                "m" if !ctrl && is_video => {
                    return self.update(Message::VideoToggleMute);
                }
                "m" if !ctrl && is_audio => {
                    return self.update(Message::AudioToggleMute);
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
                "r" if !ctrl && !is_video && !is_audio => {
                    return self.update(Message::PinReferenceTab);
                }
                "0" if !is_video && !is_audio => {
                    return self.update(Message::CanvasFit);
                }
                "1" if !is_video && !is_audio => {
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

        // Context-sensitive bar (morphs between Image, Video, and Audio modes; hidden in fullscreen)
        if let Some(entry) = active_entry {
            if !entry.is_new_tab && !self.fullscreen_canvas {
                if entry.is_audio() {
                    if let Some(astate) = entry.meta.audio_state() {
                        root_col.push(view_audio_context_bar(
                            astate,
                            self.inspector_open,
                            self.audio_drawer_tab,
                            self.ameba_ipc.is_some(),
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
                            self.ameba_ipc.is_some(),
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
                        self.ameba_ipc.is_some(),
                        self.theme,
                        &self.i18n,
                    );
                    root_col.push(bar);
                }
            }

            // Optional Layer B engine banners (ImageMagick / libmpv)
            if entry.needs_magick && !self.magick_banner_dismissed {
                root_col.push(view_magick_banner(self.theme, &self.i18n));
            }
            if entry.needs_libmpv && !self.mpv_banner_dismissed {
                root_col.push(view_libmpv_banner(self.theme, &self.i18n));
            }
        }

        // Main workspace body (New Tab drop-zone OR Video host + transport OR Image GPU canvas)
        let body: Element<'_, Message> = match active_entry {
            None => view_new_tab(&self.recent_files, self.theme, &self.i18n),
            Some(entry) if entry.is_new_tab => {
                view_new_tab(&self.recent_files, self.theme, &self.i18n)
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
