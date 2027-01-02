use std::collections::{HashMap, VecDeque};
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{mpsc, Arc};

use serde::{Deserialize, Serialize};

use crate::archive::ArchiveTabState;
use crate::audio::AudioTabState;
use crate::buffer::DecodedImage;
use crate::data_code::DataCodeTabState;
use crate::decoders::{decode_file, DecodeOptions};
use crate::document::DocumentTabState;
use crate::error::ViewerError;
use crate::font::FontTabState;
use crate::model3d::Model3DTabState;
use crate::ops::TransformState;
use crate::photometric::PhotometricTabState;
use crate::sniff::{
    ArchiveFormat, AudioFormat, ContainerKind, DataCodeFormat, DocumentFormat, FontFormat,
    ImageFormat, Model3DFormat, PhotometricFormat, VideoFormat,
};
use crate::video::VideoTabState;

/// Default decoded-image LRU memory budget: 512 MiB.
pub const DEFAULT_CACHE_BUDGET_BYTES: usize = 512 * 1024 * 1024;

/// Stable identifier for an open viewer tab.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct TabId(pub u64);

/// RGBA channel isolation view mode.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum ChannelMode {
    #[default]
    Rgba,
    Rgb,
    Red,
    Green,
    Blue,
    Alpha,
    Luminance,
}

/// HDR tonemapping operator for `Rgba32F` buffers.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum TonemapMode {
    #[default]
    Aces,
    Reinhard,
    AgX,
    LinearClamp,
}

/// Canvas backdrop pattern behind transparent images.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum BackdropMode {
    #[default]
    CheckerDark,
    CheckerLight,
    SolidBlack,
    SolidWhite,
    SolidGray,
}

/// Lightweight per-tab metadata (~240 bytes) allowing 1,000+ open tabs with negligible RAM.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TabMeta {
    pub id: TabId,
    pub path: PathBuf,
    pub title: String,
    pub container_kind: ContainerKind,
    pub format: ImageFormat,
    pub video_format: Option<VideoFormat>,
    pub audio_format: Option<AudioFormat>,
    pub document_format: Option<DocumentFormat>,
    pub data_code_format: Option<DataCodeFormat>,
    pub model3d_format: Option<Model3DFormat>,
    pub archive_format: Option<ArchiveFormat>,
    pub font_format: Option<FontFormat>,
    pub photometric_format: Option<PhotometricFormat>,
    pub zoom: f32,
    pub pan: [f32; 2],
    pub channel: ChannelMode,
    pub exposure: f32,
    pub gamma: f32,
    pub tonemap: TonemapMode,
    pub frame: usize,
    pub page: usize,
    pub active_layer: Option<String>,
    pub backdrop: BackdropMode,
    pub pixel_art_lock: bool,
    pub transform: TransformState,
    /// Boxed video state (only allocated for Video tabs — 8 bytes inline on `TabMeta`).
    pub video: Option<Box<VideoTabState>>,
    /// Boxed audio state (only allocated for Audio tabs — 8 bytes inline on `TabMeta`).
    pub audio: Option<Box<AudioTabState>>,
    /// Boxed document state (only allocated for Document tabs — 8 bytes inline on `TabMeta`).
    pub document: Option<Box<DocumentTabState>>,
    /// Boxed data/code state (only allocated for DataCode tabs — 8 bytes inline on `TabMeta`).
    pub data_code: Option<Box<DataCodeTabState>>,
    /// Boxed 3D model state (only allocated for Model3D tabs — 8 bytes inline on `TabMeta`).
    pub model3d: Option<Box<Model3DTabState>>,
    /// Boxed archive state (RAM-only, password redacted in `Debug`, never persisted).
    #[serde(skip)]
    pub archive: Option<Box<ArchiveTabState>>,
    /// Boxed font inspector state (RAM-only, never persisted).
    #[serde(skip)]
    pub font: Option<Box<FontTabState>>,
    /// Boxed photometric luminaire state (RAM-only, never persisted).
    #[serde(skip)]
    pub photometric: Option<Box<PhotometricTabState>>,
}

impl TabMeta {
    pub fn new(id: TabId, path: PathBuf, format: ImageFormat) -> Self {
        let title = path
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("Untitled")
            .to_string();
        Self {
            id,
            path,
            title,
            container_kind: ContainerKind::Image,
            format,
            video_format: None,
            audio_format: None,
            document_format: None,
            data_code_format: None,
            model3d_format: None,
            archive_format: None,
            font_format: None,
            photometric_format: None,
            zoom: 1.0,
            pan: [0.0, 0.0],
            channel: ChannelMode::Rgba,
            exposure: 0.0,
            gamma: 2.2,
            tonemap: TonemapMode::Aces,
            frame: 0,
            page: 0,
            active_layer: None,
            backdrop: BackdropMode::CheckerDark,
            pixel_art_lock: false,
            transform: TransformState::default(),
            video: None,
            audio: None,
            document: None,
            data_code: None,
            model3d: None,
            archive: None,
            font: None,
            photometric: None,
        }
    }

    pub fn new_video(id: TabId, path: PathBuf, video_format: VideoFormat) -> Self {
        let title = path
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("Untitled")
            .to_string();
        Self {
            id,
            path,
            title,
            container_kind: ContainerKind::Video,
            format: ImageFormat::Unknown,
            video_format: Some(video_format),
            audio_format: None,
            document_format: None,
            data_code_format: None,
            model3d_format: None,
            archive_format: None,
            font_format: None,
            photometric_format: None,
            zoom: 1.0,
            pan: [0.0, 0.0],
            channel: ChannelMode::Rgba,
            exposure: 0.0,
            gamma: 2.2,
            tonemap: TonemapMode::Aces,
            frame: 0,
            page: 0,
            active_layer: None,
            backdrop: BackdropMode::SolidBlack,
            pixel_art_lock: false,
            transform: TransformState::default(),
            video: Some(Box::new(VideoTabState::default())),
            audio: None,
            document: None,
            data_code: None,
            model3d: None,
            archive: None,
            font: None,
            photometric: None,
        }
    }

    pub fn new_audio(id: TabId, path: PathBuf, audio_format: AudioFormat) -> Self {
        let title = path
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("Untitled")
            .to_string();
        Self {
            id,
            path,
            title,
            container_kind: ContainerKind::Audio,
            format: ImageFormat::Unknown,
            video_format: None,
            audio_format: Some(audio_format),
            document_format: None,
            data_code_format: None,
            model3d_format: None,
            archive_format: None,
            font_format: None,
            photometric_format: None,
            zoom: 1.0,
            pan: [0.0, 0.0],
            channel: ChannelMode::Rgba,
            exposure: 0.0,
            gamma: 2.2,
            tonemap: TonemapMode::Aces,
            frame: 0,
            page: 0,
            active_layer: None,
            backdrop: BackdropMode::SolidBlack,
            pixel_art_lock: false,
            transform: TransformState::default(),
            video: None,
            audio: Some(Box::new(AudioTabState::default())),
            document: None,
            data_code: None,
            model3d: None,
            archive: None,
            font: None,
            photometric: None,
        }
    }

    pub fn new_document(id: TabId, path: PathBuf, doc_format: DocumentFormat) -> Self {
        let title = path
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("Untitled")
            .to_string();
        Self {
            id,
            path,
            title,
            container_kind: ContainerKind::Document,
            format: ImageFormat::Unknown,
            video_format: None,
            audio_format: None,
            document_format: Some(doc_format),
            data_code_format: None,
            model3d_format: None,
            archive_format: None,
            font_format: None,
            photometric_format: None,
            zoom: 1.0,
            pan: [0.0, 0.0],
            channel: ChannelMode::Rgba,
            exposure: 0.0,
            gamma: 2.2,
            tonemap: TonemapMode::Aces,
            frame: 0,
            page: 0,
            active_layer: None,
            backdrop: BackdropMode::SolidGray,
            pixel_art_lock: false,
            transform: TransformState::default(),
            video: None,
            audio: None,
            document: Some(Box::new(DocumentTabState::new(doc_format))),
            data_code: None,
            model3d: None,
            archive: None,
            font: None,
            photometric: None,
        }
    }

    pub fn new_data_code(id: TabId, path: PathBuf, fmt: DataCodeFormat) -> Self {
        let title = path
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("Untitled")
            .to_string();
        Self {
            id,
            path,
            title,
            container_kind: ContainerKind::DataCode,
            format: ImageFormat::Unknown,
            video_format: None,
            audio_format: None,
            document_format: None,
            data_code_format: Some(fmt),
            model3d_format: None,
            archive_format: None,
            font_format: None,
            photometric_format: None,
            zoom: 1.0,
            pan: [0.0, 0.0],
            channel: ChannelMode::Rgba,
            exposure: 0.0,
            gamma: 2.2,
            tonemap: TonemapMode::Aces,
            frame: 0,
            page: 0,
            active_layer: None,
            backdrop: BackdropMode::SolidBlack,
            pixel_art_lock: false,
            transform: TransformState::default(),
            video: None,
            audio: None,
            document: None,
            data_code: Some(Box::new(DataCodeTabState::new(fmt))),
            model3d: None,
            archive: None,
            font: None,
            photometric: None,
        }
    }

    pub fn new_model3d(id: TabId, path: PathBuf, fmt: Model3DFormat) -> Self {
        let title = path
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("Untitled")
            .to_string();
        Self {
            id,
            path,
            title,
            container_kind: ContainerKind::Model3D,
            format: ImageFormat::Unknown,
            video_format: None,
            audio_format: None,
            document_format: None,
            data_code_format: None,
            model3d_format: Some(fmt),
            archive_format: None,
            font_format: None,
            photometric_format: None,
            zoom: 1.0,
            pan: [0.0, 0.0],
            channel: ChannelMode::Rgba,
            exposure: 0.0,
            gamma: 2.2,
            tonemap: TonemapMode::Aces,
            frame: 0,
            page: 0,
            active_layer: None,
            backdrop: BackdropMode::SolidGray,
            pixel_art_lock: false,
            transform: TransformState::default(),
            video: None,
            audio: None,
            document: None,
            data_code: None,
            model3d: Some(Box::new(Model3DTabState::new(fmt))),
            archive: None,
            font: None,
            photometric: None,
        }
    }

    pub fn new_archive(id: TabId, path: PathBuf, fmt: ArchiveFormat) -> Self {
        let title = path
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("Untitled")
            .to_string();
        Self {
            id,
            path,
            title,
            container_kind: ContainerKind::Archive,
            format: ImageFormat::Unknown,
            video_format: None,
            audio_format: None,
            document_format: None,
            data_code_format: None,
            model3d_format: None,
            archive_format: Some(fmt),
            font_format: None,
            photometric_format: None,
            zoom: 1.0,
            pan: [0.0, 0.0],
            channel: ChannelMode::Rgba,
            exposure: 0.0,
            gamma: 2.2,
            tonemap: TonemapMode::Aces,
            frame: 0,
            page: 0,
            active_layer: None,
            backdrop: BackdropMode::SolidGray,
            pixel_art_lock: false,
            transform: TransformState::default(),
            video: None,
            audio: None,
            document: None,
            data_code: None,
            model3d: None,
            archive: Some(Box::new(ArchiveTabState::new(fmt))),
            font: None,
            photometric: None,
        }
    }

    pub fn new_font(id: TabId, path: PathBuf, fmt: FontFormat) -> Self {
        let title = path
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("Untitled")
            .to_string();
        Self {
            id,
            path,
            title,
            container_kind: ContainerKind::Font,
            format: ImageFormat::Unknown,
            video_format: None,
            audio_format: None,
            document_format: None,
            data_code_format: None,
            model3d_format: None,
            archive_format: None,
            font_format: Some(fmt),
            photometric_format: None,
            zoom: 1.0,
            pan: [0.0, 0.0],
            channel: ChannelMode::Rgba,
            exposure: 0.0,
            gamma: 2.2,
            tonemap: TonemapMode::Aces,
            frame: 0,
            page: 0,
            active_layer: None,
            backdrop: BackdropMode::SolidBlack,
            pixel_art_lock: false,
            transform: TransformState::default(),
            video: None,
            audio: None,
            document: None,
            data_code: None,
            model3d: None,
            archive: None,
            font: Some(Box::new(FontTabState::new(fmt))),
            photometric: None,
        }
    }

    pub fn new_photometric(id: TabId, path: PathBuf, fmt: PhotometricFormat) -> Self {
        let title = path
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("Untitled")
            .to_string();
        Self {
            id,
            path,
            title,
            container_kind: ContainerKind::Photometric,
            format: ImageFormat::Unknown,
            video_format: None,
            audio_format: None,
            document_format: None,
            data_code_format: None,
            model3d_format: None,
            archive_format: None,
            font_format: None,
            photometric_format: Some(fmt),
            zoom: 1.0,
            pan: [0.0, 0.0],
            channel: ChannelMode::Rgba,
            exposure: 0.0,
            gamma: 2.2,
            tonemap: TonemapMode::Aces,
            frame: 0,
            page: 0,
            active_layer: None,
            backdrop: BackdropMode::SolidBlack,
            pixel_art_lock: false,
            transform: TransformState::default(),
            video: None,
            audio: None,
            document: None,
            data_code: None,
            model3d: None,
            archive: None,
            font: None,
            photometric: Some(Box::new(PhotometricTabState::new(fmt))),
        }
    }

    pub fn is_video(&self) -> bool {
        self.container_kind == ContainerKind::Video
    }

    pub fn is_audio(&self) -> bool {
        self.container_kind == ContainerKind::Audio
    }

    pub fn is_document(&self) -> bool {
        self.container_kind == ContainerKind::Document
    }

    pub fn is_data_code(&self) -> bool {
        self.container_kind == ContainerKind::DataCode
    }

    pub fn is_model3d(&self) -> bool {
        self.container_kind == ContainerKind::Model3D
    }

    pub fn is_archive(&self) -> bool {
        self.container_kind == ContainerKind::Archive
    }

    pub fn is_font(&self) -> bool {
        self.container_kind == ContainerKind::Font
    }

    pub fn is_photometric(&self) -> bool {
        self.container_kind == ContainerKind::Photometric
    }

    pub fn video_state(&self) -> Option<&VideoTabState> {
        self.video.as_deref()
    }

    pub fn video_state_mut(&mut self) -> &mut VideoTabState {
        self.video
            .get_or_insert_with(|| Box::new(VideoTabState::default()))
    }

    pub fn audio_state(&self) -> Option<&AudioTabState> {
        self.audio.as_deref()
    }

    pub fn audio_state_mut(&mut self) -> &mut AudioTabState {
        self.audio
            .get_or_insert_with(|| Box::new(AudioTabState::default()))
    }

    pub fn document_state(&self) -> Option<&DocumentTabState> {
        self.document.as_deref()
    }

    pub fn document_state_mut(&mut self) -> &mut DocumentTabState {
        let fmt = self.document_format.unwrap_or(DocumentFormat::Pdf);
        self.document
            .get_or_insert_with(|| Box::new(DocumentTabState::new(fmt)))
    }

    pub fn data_code_state(&self) -> Option<&DataCodeTabState> {
        self.data_code.as_deref()
    }

    pub fn data_code_state_mut(&mut self) -> &mut DataCodeTabState {
        let fmt = self.data_code_format.unwrap_or(DataCodeFormat::PlainText);
        self.data_code
            .get_or_insert_with(|| Box::new(DataCodeTabState::new(fmt)))
    }

    pub fn model3d_state(&self) -> Option<&Model3DTabState> {
        self.model3d.as_deref()
    }

    pub fn model3d_state_mut(&mut self) -> &mut Model3DTabState {
        let fmt = self.model3d_format.unwrap_or(Model3DFormat::Glb);
        self.model3d
            .get_or_insert_with(|| Box::new(Model3DTabState::new(fmt)))
    }

    pub fn archive_state(&self) -> Option<&ArchiveTabState> {
        self.archive.as_deref()
    }

    pub fn archive_state_mut(&mut self) -> &mut ArchiveTabState {
        let fmt = self.archive_format.unwrap_or(ArchiveFormat::Zip);
        self.archive
            .get_or_insert_with(|| Box::new(ArchiveTabState::new(fmt)))
    }

    pub fn font_state(&self) -> Option<&FontTabState> {
        self.font.as_deref()
    }

    pub fn font_state_mut(&mut self) -> &mut FontTabState {
        let fmt = self.font_format.unwrap_or(FontFormat::Ttf);
        self.font
            .get_or_insert_with(|| Box::new(FontTabState::new(fmt)))
    }

    pub fn photometric_state(&self) -> Option<&PhotometricTabState> {
        self.photometric.as_deref()
    }

    pub fn photometric_state_mut(&mut self) -> &mut PhotometricTabState {
        let fmt = self.photometric_format.unwrap_or(PhotometricFormat::Ies);
        self.photometric
            .get_or_insert_with(|| Box::new(PhotometricTabState::new(fmt)))
    }
}

struct CacheEntry {
    image: Arc<DecodedImage>,
    bytes: usize,
}

/// Byte-budgeted LRU cache for decoded images across open tabs.
/// Evicts the least-recently-used *inactive* tabs whenever total bytes exceed `budget_bytes`.
pub struct DecodedImageCache {
    budget_bytes: usize,
    total_bytes: usize,
    active_tab: Option<TabId>,
    entries: HashMap<TabId, CacheEntry>,
    /// Front = least recently used, Back = most recently used.
    lru: VecDeque<TabId>,
}

impl DecodedImageCache {
    pub fn new(budget_bytes: usize) -> Self {
        Self {
            budget_bytes,
            total_bytes: 0,
            active_tab: None,
            entries: HashMap::new(),
            lru: VecDeque::new(),
        }
    }

    pub fn with_default_budget() -> Self {
        Self::new(DEFAULT_CACHE_BUDGET_BYTES)
    }

    pub fn budget_bytes(&self) -> usize {
        self.budget_bytes
    }

    pub fn set_budget_bytes(&mut self, budget_bytes: usize) {
        self.budget_bytes = budget_bytes;
        self.evict_to_budget();
    }

    pub fn total_bytes(&self) -> usize {
        self.total_bytes
    }

    pub fn len(&self) -> usize {
        self.entries.len()
    }

    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }

    pub fn set_active_tab(&mut self, tab: Option<TabId>) {
        self.active_tab = tab;
        if let Some(id) = tab {
            if self.entries.contains_key(&id) {
                self.touch_lru(id);
            }
        }
    }

    pub fn active_tab(&self) -> Option<TabId> {
        self.active_tab
    }

    pub fn contains(&self, id: TabId) -> bool {
        self.entries.contains_key(&id)
    }

    pub fn get(&mut self, id: TabId) -> Option<Arc<DecodedImage>> {
        if let Some(entry) = self.entries.get(&id) {
            let img = Arc::clone(&entry.image);
            self.touch_lru(id);
            Some(img)
        } else {
            None
        }
    }

    pub fn insert(&mut self, id: TabId, image: Arc<DecodedImage>) {
        let bytes = image.byte_size();
        if let Some(old) = self.entries.remove(&id) {
            self.total_bytes = self.total_bytes.saturating_sub(old.bytes);
            self.remove_from_lru(id);
        }
        self.entries.insert(id, CacheEntry { image, bytes });
        self.total_bytes = self.total_bytes.saturating_add(bytes);
        self.lru.push_back(id);
        self.evict_to_budget();
    }

    pub fn remove(&mut self, id: TabId) -> Option<Arc<DecodedImage>> {
        let entry = self.entries.remove(&id)?;
        self.total_bytes = self.total_bytes.saturating_sub(entry.bytes);
        self.remove_from_lru(id);
        Some(entry.image)
    }

    pub fn clear(&mut self) {
        self.entries.clear();
        self.lru.clear();
        self.total_bytes = 0;
    }

    /// Evict least-recently-used inactive tabs until `total_bytes <= budget_bytes`
    /// (or only the active tab remains).
    pub fn evict_to_budget(&mut self) -> Vec<TabId> {
        let mut evicted = Vec::new();
        while self.total_bytes > self.budget_bytes {
            let victim_pos = self.lru.iter().position(|&id| Some(id) != self.active_tab);
            let Some(pos) = victim_pos else {
                break;
            };
            if let Some(victim_id) = self.lru.remove(pos) {
                if let Some(entry) = self.entries.remove(&victim_id) {
                    self.total_bytes = self.total_bytes.saturating_sub(entry.bytes);
                    evicted.push(victim_id);
                }
            }
        }
        evicted
    }

    fn touch_lru(&mut self, id: TabId) {
        self.remove_from_lru(id);
        self.lru.push_back(id);
    }

    fn remove_from_lru(&mut self, id: TabId) {
        if let Some(pos) = self.lru.iter().position(|&x| x == id) {
            self.lru.remove(pos);
        }
    }
}

/// Completed background decode notification from [`DecodeScheduler`].
#[derive(Debug)]
pub struct DecodeEvent {
    pub tab_id: TabId,
    pub request_id: u64,
    pub is_prefetch: bool,
    pub result: std::result::Result<Arc<DecodedImage>, ViewerError>,
}

/// Background `rayon`-powered decode scheduler with monotonic `request_id` cancellation
/// and priority ordering (`active` first, then `active ± 1`, `active ± 2`).
pub struct DecodeScheduler {
    generation: Arc<AtomicU64>,
    tx: mpsc::Sender<DecodeEvent>,
    rx: mpsc::Receiver<DecodeEvent>,
}

impl Default for DecodeScheduler {
    fn default() -> Self {
        Self::new()
    }
}

impl DecodeScheduler {
    pub fn new() -> Self {
        let (tx, rx) = mpsc::channel();
        Self {
            generation: Arc::new(AtomicU64::new(0)),
            tx,
            rx,
        }
    }

    /// Current monotonic request generation ID.
    pub fn current_request_id(&self) -> u64 {
        self.generation.load(Ordering::SeqCst)
    }

    /// Cancel all in-flight jobs from previous generations.
    pub fn cancel_pending(&self) -> u64 {
        self.generation.fetch_add(1, Ordering::SeqCst) + 1
    }

    /// Schedule decoding for the active tab (highest priority) plus up to `active ± 2` neighbors
    /// from `tabs` that are not already cached. Any older pending batch is cancelled via monotonic
    /// `request_id`.
    pub fn schedule_window(
        &self,
        tabs: &[TabMeta],
        active_index: usize,
        cache: &DecodedImageCache,
        base_options: DecodeOptions,
    ) -> u64 {
        let req_id = self.generation.fetch_add(1, Ordering::SeqCst) + 1;
        if active_index >= tabs.len() {
            return req_id;
        }

        // Build priority order: active, +1, -1, +2, -2
        let mut order: Vec<(usize, bool)> = Vec::with_capacity(5);
        order.push((active_index, false));
        for delta in [1isize, -1, 2, -2] {
            let idx = active_index as isize + delta;
            if idx >= 0 && (idx as usize) < tabs.len() {
                order.push((idx as usize, true));
            }
        }

        let jobs: Vec<(TabId, PathBuf, DecodeOptions, bool)> = order
            .into_iter()
            .filter_map(|(idx, is_prefetch)| {
                let meta = &tabs[idx];
                if meta.container_kind != ContainerKind::Image || cache.contains(meta.id) {
                    return None;
                }
                let mut opts = base_options.clone();
                opts.page_index = meta.page;
                opts.layer_name = meta.active_layer.clone();
                Some((meta.id, meta.path.clone(), opts, is_prefetch))
            })
            .collect();

        if jobs.is_empty() {
            return req_id;
        }

        let gen_ref = Arc::clone(&self.generation);
        let tx = self.tx.clone();

        // Spawn active tab immediately on rayon; spawn prefetch neighbors after checking cancellation.
        let mut iter = jobs.into_iter();
        if let Some((tab_id, path, opts, is_prefetch)) = iter.next() {
            let gen_active = Arc::clone(&gen_ref);
            let tx_active = tx.clone();
            rayon::spawn(move || {
                if gen_active.load(Ordering::SeqCst) != req_id {
                    return;
                }
                let res = decode_file(&path, &opts).map(Arc::new);
                if gen_active.load(Ordering::SeqCst) != req_id {
                    return;
                }
                let _ = tx_active.send(DecodeEvent {
                    tab_id,
                    request_id: req_id,
                    is_prefetch,
                    result: res,
                });
            });
        }

        let remaining: Vec<_> = iter.collect();
        if !remaining.is_empty() {
            rayon::spawn(move || {
                for (tab_id, path, opts, is_prefetch) in remaining {
                    if gen_ref.load(Ordering::SeqCst) != req_id {
                        return;
                    }
                    let res = decode_file(&path, &opts).map(Arc::new);
                    if gen_ref.load(Ordering::SeqCst) != req_id {
                        return;
                    }
                    let _ = tx.send(DecodeEvent {
                        tab_id,
                        request_id: req_id,
                        is_prefetch,
                        result: res,
                    });
                }
            });
        }

        req_id
    }

    /// Non-blocking drain of all completed decode events (discarding stale `request_id` events).
    pub fn drain_events(&self) -> Vec<DecodeEvent> {
        let current = self.current_request_id();
        let mut out = Vec::new();
        while let Ok(ev) = self.rx.try_recv() {
            if ev.request_id == current {
                out.push(ev);
            }
        }
        out
    }

    /// Blocking receive of the next decode event (useful in tests or synchronous callers).
    pub fn recv_event(&self) -> Option<DecodeEvent> {
        self.rx.recv().ok()
    }
}
