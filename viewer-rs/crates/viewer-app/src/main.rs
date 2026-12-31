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
use iced::widget::{column, container, row, stack, text};
use iced::window;
use iced::{Background, Border, Color, Element, Length, Padding, Size, Subscription, Task, Theme};
use viewer_core::{
    apply_transforms, compute_histogram, compute_sha256, encode_jpeg, encode_png, encode_webp,
    extract_metadata, extract_palette, BackdropMode, CropRect, DecodeOptions,
    DecodeScheduler, DecodedImageCache, Histogram, ImageMetadata, PaletteSwatch, PixelSample,
    TabId, TabMeta, ViewerError,
};

use crate::cli::CliArgs;
use crate::i18n::{ltr_isolate, I18n};
use crate::ipc::{
    current_user_pipe_name, send_open_in_converter_async, start_pipe_server,
    try_forward_to_existing, IpcMessage,
};
use crate::message::{CompareMode, Message, PlaybackSpeed};
use crate::state::{
    active_pixel_buffer, compute_fit_zoom, compute_tab_strip_available_width,
    compute_visible_tab_window, effective_image_size, expand_input_paths, fuzzy_match_tab,
    Sha256State, TabEntry, SUPPORTED_IMAGE_EXTENSIONS,
};
use crate::theme::{rgb8, with_alpha, ViewerTheme};
use crate::ui::context_bar::{
    view_animation_pill, view_context_bar, view_magick_banner, CONTEXT_BAR_HEIGHT,
};
use crate::ui::gpu_canvas::{view_gpu_canvas, ViewportProgram};
use crate::ui::inspector::{view_inspector, INSPECTOR_WIDTH};
use crate::ui::tab_strip::{
    view_new_tab, view_tab_search_popup, view_tab_strip, TITLEBAR_HEIGHT,
};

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
    is_maximized: bool,
    last_drag_click: Option<Instant>,

    theme: ViewerTheme,
    i18n: I18n,
    magick_path: Option<PathBuf>,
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
            is_maximized: false,
            last_drag_click: None,

            theme,
            i18n,
            magick_path: cli.resolved_magick_path(),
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
            let entry = TabEntry::new_image(id, path.clone());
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
        self.active_tab = Some(id);
        self.cache.set_active_tab(Some(id));
        self.active_decoded = self.cache.get(id).map(|img| (id, img));
        self.hover_sample = None;
        self.crop_mode = false;
        self.draft_crop = None;
        self.magick_banner_dismissed = false;
        self.ensure_tab_visible_in_strip(idx);
        self.schedule_active_window();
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
        let removed = self.tabs.remove(idx);
        if !removed.is_new_tab {
            self.closed_stack.push(removed.meta);
            if self.closed_stack.len() > 64 {
                self.closed_stack.remove(0);
            }
        }
        self.cache.remove(id);
        if self.active_decoded.as_ref().is_some_and(|(tid, _)| *tid == id) {
            self.active_decoded = None;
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
                    return window::get_maximized(wid).map(Message::WindowMaximizedChanged);
                }
            }
            Message::WindowMaximizedChanged(max) => {
                self.is_maximized = max;
            }
            Message::WindowResized(w, h) => {
                self.window_size = (w, h);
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
                self.open_paths(&[path]);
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
            }
            Message::CloseTabSearch => {
                self.tab_search_open = false;
                self.tab_search_query.clear();
            }
            Message::TabSearchQueryChanged(q) => {
                self.tab_search_query = q;
            }
            Message::Noop => {}

            // File dialogs
            Message::OpenFilesDialog => {
                if let Some(files) = rfd::FileDialog::new()
                    .add_filter("Images", SUPPORTED_IMAGE_EXTENSIONS)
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
            }
            Message::ToggleInspector => {
                self.inspector_open = !self.inspector_open;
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

                // 5. Advance animated playback frame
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

        match key {
            Key::Named(Named::Tab) => {
                if ctrl {
                    return self.update(Message::CycleTab(if shift { -1 } else { 1 }));
                }
                return self.update(Message::ToggleFullscreenCanvas);
            }
            Key::Named(Named::Escape) => {
                if self.tab_search_open {
                    self.tab_search_open = false;
                    self.tab_search_query.clear();
                } else if self.crop_mode {
                    self.crop_mode = false;
                    self.draft_crop = None;
                } else if self.fullscreen_canvas {
                    self.fullscreen_canvas = false;
                }
            }
            Key::Named(Named::Space) => {
                if self.compare_mode == CompareMode::Blink {
                    self.blink_show_ref = true;
                } else {
                    return self.update(Message::ToggleAnimationPlay);
                }
            }
            Key::Named(Named::ArrowLeft) => {
                return self.update(Message::StepFrame(-1));
            }
            Key::Named(Named::ArrowRight) => {
                return self.update(Message::StepFrame(1));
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
                "s" if ctrl => {
                    return self.update(Message::SaveCopyAs);
                }
                "c" if ctrl => {
                    return self.update(Message::CopyImageToClipboard);
                }
                "k" if ctrl => {
                    return self.update(Message::ToggleTabSearch);
                }
                "f" if !ctrl => {
                    return self.update(Message::ToggleFullscreenCanvas);
                }
                "i" if !ctrl => {
                    return self.update(Message::ToggleInspector);
                }
                "r" if !ctrl => {
                    return self.update(Message::PinReferenceTab);
                }
                "0" => {
                    return self.update(Message::CanvasFit);
                }
                "1" => {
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

        // Context-sensitive bar (hidden on New Tab or in edge-to-edge Canvas Focus mode)
        if let Some(entry) = active_entry {
            if !entry.is_new_tab && !self.fullscreen_canvas {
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

            // Optional ImageMagick Layer B notice banner
            if entry.needs_magick && !self.magick_banner_dismissed {
                root_col.push(view_magick_banner(self.theme, &self.i18n));
            }
        }

        // Main workspace body (New Tab drop-zone OR GPU canvas + optional Inspector)
        let body: Element<'_, Message> = match active_entry {
            None => view_new_tab(&self.recent_files, self.theme, &self.i18n),
            Some(entry) if entry.is_new_tab => {
                view_new_tab(&self.recent_files, self.theme, &self.i18n)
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
                        text(self.i18n.t("loading_image"))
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
                            text(self.i18n.t("decode_failed"))
                                .size(16)
                                .color(self.theme.text_primary),
                            text(ltr_isolate(err_msg))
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

                if self.inspector_open {
                    let drawer = view_inspector(
                        entry,
                        self.hover_sample,
                        self.copied_swatch.map(|(i, _)| i),
                        &self.metadata_search,
                        self.theme,
                        &self.i18n,
                    );
                    if self.i18n.is_rtl() {
                        row![drawer, canvas_area]
                            .width(Length::Fill)
                            .height(Length::Fill)
                            .into()
                    } else {
                        row![canvas_area, drawer]
                            .width(Length::Fill)
                            .height(Length::Fill)
                            .into()
                    }
                } else {
                    canvas_area
                }
            }
        };

        // Overlay stack for Tab Search popup and Toast notification
        let mut body_stack: Vec<Element<'_, Message>> = vec![body];

        if self.tab_search_open {
            body_stack.push(view_tab_search_popup(
                &self.tabs,
                self.active_tab,
                &self.tab_search_query,
                !self.closed_stack.is_empty(),
                self.theme,
                &self.i18n,
            ));
        }

        if let Some((toast_text, _)) = &self.toast {
            let theme = self.theme;
            let toast_el = container(
                container(text(toast_text).size(12).color(rgb8(255, 255, 255)))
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
}
