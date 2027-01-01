pub mod cbz;
pub mod extra;
pub mod mupdf;
pub mod office;
pub mod pdfium;

use std::collections::{HashMap, VecDeque};
use std::fmt;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{mpsc, Arc, Mutex};

use serde::{Deserialize, Serialize};

use crate::buffer::PixelBuffer;
use crate::cache::TabId;
use crate::error::{Result, ViewerError};
use crate::ops::{apply_transforms, Rotation, TransformState};
use crate::sniff::DocumentFormat;

pub use cbz::{list_cbz_image_entries, natural_cmp, probe_cbz_document, render_cbz_page};
pub use extra::{
    discover_ddjvu_path, discover_ddjvu_path_in, discover_gs_path, discover_gs_path_in,
    probe_djvu_document, probe_ps_eps_document, render_djvu_page, render_ps_eps_page,
};
pub use mupdf::{
    discover_mutool_path, discover_mutool_path_in, extract_page_stext, parse_pam_frames,
    probe_mupdf_document, render_mupdf_page, render_mupdf_pages_batch, search_mupdf_document,
};
pub use office::{
    office_plain_text, parse_office_document, search_office_document, OfficeBlock, OfficeDocument,
};
pub use pdfium::{discover_pdfium_path, discover_pdfium_path_in, PdfiumWorker};

/// Default bounded byte budget for [`DocumentPageCache`] (128 MiB).
pub const DEFAULT_DOCUMENT_PAGE_CACHE_BYTES: usize = 128 * 1024 * 1024;

/// Zoom sizing policy for document canvases.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum DocumentZoomMode {
    #[default]
    FitWidth,
    FitPage,
    Actual,
    Custom,
}

/// Page layout mode for document canvases.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum DocumentLayoutMode {
    #[default]
    Continuous,
    Single,
    Spread,
}

/// Reading theme applied to rendered document pages / reflowable views.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum DocumentReadingTheme {
    #[default]
    Original,
    Dark,
    Sepia,
}

/// Active tab in the document navigation sidebar drawer.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum DocumentDrawerTab {
    #[default]
    Outline,
    Pages,
    SearchInfo,
}

/// Document-level metadata extracted from PDF/EPUB/Office/CBZ containers.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct DocumentMetadata {
    pub title: Option<String>,
    pub author: Option<String>,
    pub subject: Option<String>,
    pub creator: Option<String>,
    pub producer: Option<String>,
    pub format_version: Option<String>,
    pub encrypted: bool,
    pub page_count: usize,
}

/// Hierarchical table-of-contents / outline entry.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct OutlineItem {
    pub title: String,
    pub page_index: usize,
    pub level: u8,
    pub children: Vec<OutlineItem>,
}

/// User-saved page bookmark inside a document tab.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DocumentBookmark {
    pub page_index: usize,
    pub label: String,
}

/// Normalized `0.0..=1.0` page-space highlight box for a text search match.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct SearchMatchBox {
    pub x0: f32,
    pub y0: f32,
    pub x1: f32,
    pub y1: f32,
}

/// One full-document search hit (for both rasterized MuPDF pages and reflowable Office blocks).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SearchHit {
    pub page_index: usize,
    pub snippet: String,
    pub boxes: Vec<SearchMatchBox>,
    pub block_index: Option<usize>,
}

/// Rasterized RGBA8 page ready for GPU upload or canvas presentation.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RenderedDocPage {
    pub width: u32,
    pub height: u32,
    pub rgba: Vec<u8>,
}

impl RenderedDocPage {
    /// Approximate heap byte footprint used by [`DocumentPageCache`] LRU budgeting.
    pub fn byte_size(&self) -> usize {
        self.rgba.len() + std::mem::size_of::<Self>()
    }
}

/// One extracted line of text with normalized `0.0..=1.0` page bounds.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PageTextLine {
    pub text: String,
    pub x0: f32,
    pub y0: f32,
    pub x1: f32,
    pub y1: f32,
    /// Optional per-character normalized `(x0, y0, x1, y1)` bounds aligned with `text.chars()`.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub char_boxes: Vec<SearchMatchBox>,
}

/// Extracted plain text and structured lines for a single document page.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct PageTextData {
    pub plain_text: String,
    pub lines: Vec<PageTextLine>,
}

/// Combined probe output returned when opening a document.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct DocumentProbeResult {
    pub page_count: usize,
    pub page_sizes_pt: Vec<(f32, f32)>,
    pub metadata: DocumentMetadata,
    pub outline: Vec<OutlineItem>,
    pub office_doc: Option<OfficeDocument>,
}

/// Per-tab document viewer state (boxed inside `TabMeta` so 1,000+ tabs stay lightweight).
///
/// NOTE: `password` is strictly RAM-only (`#[serde(skip)]`) and redacted in `Debug` output.
#[derive(Clone, PartialEq, Serialize, Deserialize)]
pub struct DocumentTabState {
    pub format: DocumentFormat,
    pub page_count: usize,
    pub current_page: usize,
    pub page_sizes_pt: Vec<(f32, f32)>,
    pub zoom: f32,
    pub zoom_mode: DocumentZoomMode,
    pub layout_mode: DocumentLayoutMode,
    pub cover_page_offset: bool,
    pub rtl_reading: bool,
    pub reading_theme: DocumentReadingTheme,
    pub rotation_deg: u16,
    pub font_scale: f32,
    pub metadata: DocumentMetadata,
    pub outline: Vec<OutlineItem>,
    pub bookmarks: Vec<DocumentBookmark>,
    pub search_query: String,
    pub search_hits: Vec<SearchHit>,
    pub active_hit: Option<usize>,
    pub password_required: bool,
    #[serde(skip)]
    pub password: Option<String>,
    pub office_doc: Option<OfficeDocument>,
    pub drawer_tab: DocumentDrawerTab,
}

impl fmt::Debug for DocumentTabState {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("DocumentTabState")
            .field("format", &self.format)
            .field("page_count", &self.page_count)
            .field("current_page", &self.current_page)
            .field("page_sizes_pt_len", &self.page_sizes_pt.len())
            .field("zoom", &self.zoom)
            .field("zoom_mode", &self.zoom_mode)
            .field("layout_mode", &self.layout_mode)
            .field("cover_page_offset", &self.cover_page_offset)
            .field("rtl_reading", &self.rtl_reading)
            .field("reading_theme", &self.reading_theme)
            .field("rotation_deg", &self.rotation_deg)
            .field("font_scale", &self.font_scale)
            .field("metadata", &self.metadata)
            .field("outline_len", &self.outline.len())
            .field("bookmarks_len", &self.bookmarks.len())
            .field("search_query", &self.search_query)
            .field("search_hits_len", &self.search_hits.len())
            .field("active_hit", &self.active_hit)
            .field("password_required", &self.password_required)
            .field(
                "password",
                &self.password.as_ref().map(|_| "<redacted>"),
            )
            .field("has_office_doc", &self.office_doc.is_some())
            .field("drawer_tab", &self.drawer_tab)
            .finish()
    }
}

impl Default for DocumentTabState {
    fn default() -> Self {
        Self::new(DocumentFormat::Pdf)
    }
}

impl DocumentTabState {
    pub fn new(format: DocumentFormat) -> Self {
        Self {
            format,
            page_count: 0,
            current_page: 0,
            page_sizes_pt: Vec::new(),
            zoom: 1.0,
            zoom_mode: DocumentZoomMode::FitWidth,
            layout_mode: DocumentLayoutMode::Continuous,
            cover_page_offset: false,
            rtl_reading: false,
            reading_theme: DocumentReadingTheme::Original,
            rotation_deg: 0,
            font_scale: 1.0,
            metadata: DocumentMetadata::default(),
            outline: Vec::new(),
            bookmarks: Vec::new(),
            search_query: String::new(),
            search_hits: Vec::new(),
            active_hit: None,
            password_required: false,
            password: None,
            office_doc: None,
            drawer_tab: DocumentDrawerTab::Outline,
        }
    }

    pub fn set_zoom(&mut self, zoom: f32) {
        self.zoom = if zoom.is_finite() {
            zoom.clamp(0.25, 4.0)
        } else {
            1.0
        };
    }

    pub fn set_font_scale(&mut self, scale: f32) {
        self.font_scale = if scale.is_finite() {
            scale.clamp(0.7, 2.0)
        } else {
            1.0
        };
    }

    pub fn set_rotation_deg(&mut self, deg: u16) {
        self.rotation_deg = match (deg / 90) % 4 {
            1 => 90,
            2 => 180,
            3 => 270,
            _ => 0,
        };
    }

    pub fn rotate_cw(&mut self) {
        self.rotation_deg = (self.rotation_deg + 90) % 360;
    }

    pub fn rotate_ccw(&mut self) {
        self.rotation_deg = (self.rotation_deg + 270) % 360;
    }

    pub fn set_current_page(&mut self, page_index: usize) {
        if self.page_count == 0 {
            self.current_page = 0;
        } else {
            self.current_page = page_index.min(self.page_count - 1);
        }
    }

    pub fn add_bookmark(&mut self, page_index: usize, label: impl Into<String>) {
        let clamped = if self.page_count == 0 {
            page_index
        } else {
            page_index.min(self.page_count - 1)
        };
        self.bookmarks.push(DocumentBookmark {
            page_index: clamped,
            label: label.into(),
        });
        self.bookmarks.sort_by_key(|b| b.page_index);
    }

    pub fn remove_bookmark(&mut self, index: usize) {
        if index < self.bookmarks.len() {
            self.bookmarks.remove(index);
        }
    }

    pub fn apply_probe(&mut self, probe: DocumentProbeResult) {
        self.page_count = probe.page_count;
        self.page_sizes_pt = probe.page_sizes_pt;
        self.metadata = probe.metadata;
        self.outline = probe.outline;
        self.office_doc = probe.office_doc;
        self.password_required = false;
        self.set_current_page(self.current_page);
    }

    pub fn clamp_all(&mut self) {
        self.set_zoom(self.zoom);
        self.set_font_scale(self.font_scale);
        self.set_rotation_deg(self.rotation_deg);
        self.set_current_page(self.current_page);
    }
}

/// Composite cache key for rendered document pages.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub struct DocPageKey {
    pub tab_id: TabId,
    pub page_index: usize,
    pub dpi_bucket: u16,
    pub invert: bool,
    pub rotation_deg: u16,
}

struct DocCacheEntry {
    page: Arc<RenderedDocPage>,
    bytes: usize,
}

/// Bounded LRU cache for rasterized document pages (default 128 MiB).
pub struct DocumentPageCache {
    budget_bytes: usize,
    total_bytes: usize,
    entries: HashMap<DocPageKey, DocCacheEntry>,
    lru: VecDeque<DocPageKey>,
}

impl DocumentPageCache {
    pub fn new(budget_bytes: usize) -> Self {
        Self {
            budget_bytes,
            total_bytes: 0,
            entries: HashMap::new(),
            lru: VecDeque::new(),
        }
    }

    pub fn with_default_budget() -> Self {
        Self::new(DEFAULT_DOCUMENT_PAGE_CACHE_BYTES)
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

    pub fn contains(&self, key: &DocPageKey) -> bool {
        self.entries.contains_key(key)
    }

    pub fn get(&mut self, key: &DocPageKey) -> Option<Arc<RenderedDocPage>> {
        if let Some(entry) = self.entries.get(key) {
            let page = Arc::clone(&entry.page);
            self.touch_lru(*key);
            Some(page)
        } else {
            None
        }
    }

    pub fn insert(&mut self, key: DocPageKey, page: Arc<RenderedDocPage>) {
        let bytes = page.byte_size();
        if let Some(old) = self.entries.remove(&key) {
            self.total_bytes = self.total_bytes.saturating_sub(old.bytes);
            self.remove_from_lru(&key);
        }
        self.entries.insert(key, DocCacheEntry { page, bytes });
        self.total_bytes = self.total_bytes.saturating_add(bytes);
        self.lru.push_back(key);
        self.evict_to_budget();
    }

    pub fn remove_tab(&mut self, tab_id: TabId) {
        let keys: Vec<DocPageKey> = self
            .entries
            .keys()
            .copied()
            .filter(|k| k.tab_id == tab_id)
            .collect();
        for key in keys {
            if let Some(entry) = self.entries.remove(&key) {
                self.total_bytes = self.total_bytes.saturating_sub(entry.bytes);
                self.remove_from_lru(&key);
            }
        }
    }

    pub fn clear(&mut self) {
        self.entries.clear();
        self.lru.clear();
        self.total_bytes = 0;
    }

    pub fn evict_to_budget(&mut self) -> Vec<DocPageKey> {
        let mut evicted = Vec::new();
        while self.total_bytes > self.budget_bytes {
            let Some(victim) = self.lru.pop_front() else {
                break;
            };
            if let Some(entry) = self.entries.remove(&victim) {
                self.total_bytes = self.total_bytes.saturating_sub(entry.bytes);
                evicted.push(victim);
            }
        }
        evicted
    }

    fn touch_lru(&mut self, key: DocPageKey) {
        self.remove_from_lru(&key);
        self.lru.push_back(key);
    }

    fn remove_from_lru(&mut self, key: &DocPageKey) {
        if let Some(pos) = self.lru.iter().position(|k| k == key) {
            self.lru.remove(pos);
        }
    }
}

/// Async event emitted by [`DocumentScheduler`].
#[derive(Debug)]
pub enum DocumentEvent {
    Probed {
        tab_id: TabId,
        request_id: u64,
        result: std::result::Result<Box<DocumentProbeResult>, ViewerError>,
    },
    PageRendered {
        key: DocPageKey,
        request_id: u64,
        is_thumbnail: bool,
        result: std::result::Result<Arc<RenderedDocPage>, ViewerError>,
    },
    SearchCompleted {
        tab_id: TabId,
        request_id: u64,
        query: String,
        result: std::result::Result<Vec<SearchHit>, ViewerError>,
    },
}

/// Background document probe, page render, thumbnail, and search scheduler with:
/// - In-process `pdfium.dll` fast-path ([`PdfiumWorker`]) for `DocumentFormat::Pdf` when available,
/// - Batched raw uncompressed `mutool draw -F pam` rendering for MuPDF formats / PDF fallback,
/// - Pure-Rust zero-dependency CBZ & Office rendering,
/// - Monotonic `AtomicU64` generation tracking and responsive `AtomicBool` cancellation.
pub struct DocumentScheduler {
    probe_gen: Arc<AtomicU64>,
    render_gen: Arc<AtomicU64>,
    search_gen: Arc<AtomicU64>,
    render_cancel: Arc<AtomicBool>,
    search_cancel: Arc<AtomicBool>,
    pdfium_path: Mutex<Option<PathBuf>>,
    pdfium: Mutex<Option<Arc<PdfiumWorker>>>,
    tx: mpsc::Sender<DocumentEvent>,
    rx: mpsc::Receiver<DocumentEvent>,
}

impl Default for DocumentScheduler {
    fn default() -> Self {
        Self::new()
    }
}

impl DocumentScheduler {
    pub fn new() -> Self {
        let (tx, rx) = mpsc::channel();
        Self {
            probe_gen: Arc::new(AtomicU64::new(0)),
            render_gen: Arc::new(AtomicU64::new(0)),
            search_gen: Arc::new(AtomicU64::new(0)),
            render_cancel: Arc::new(AtomicBool::new(false)),
            search_cancel: Arc::new(AtomicBool::new(false)),
            pdfium_path: Mutex::new(None),
            pdfium: Mutex::new(None),
            tx,
            rx,
        }
    }

    /// Configure an explicit `--pdfium-path` override (re-initializes the lazy [`PdfiumWorker`]
    /// if the resolved path changed).
    pub fn set_pdfium_path(&self, path: Option<PathBuf>) {
        if let Ok(mut slot) = self.pdfium_path.lock() {
            if *slot != path {
                *slot = path;
                if let Ok(mut worker) = self.pdfium.lock() {
                    *worker = None;
                }
            }
        }
    }

    /// Lazily load or return the active [`PdfiumWorker`] if `pdfium.dll` is installed.
    pub fn pdfium_worker(&self) -> Option<Arc<PdfiumWorker>> {
        let mut guard = self.pdfium.lock().ok()?;
        if let Some(ref w) = *guard {
            return Some(Arc::clone(w));
        }
        let explicit = self.pdfium_path.lock().ok().and_then(|p| p.clone());
        let dll = discover_pdfium_path(explicit.as_deref())?;
        let worker = Arc::new(PdfiumWorker::new(&dll).ok()?);
        *guard = Some(Arc::clone(&worker));
        Some(worker)
    }

    /// Evict and close any open in-process `FPDF_DOCUMENT` handle owned by `tab_id`.
    pub fn close_tab(&self, tab_id: TabId) {
        if let Ok(guard) = self.pdfium.lock() {
            if let Some(ref w) = *guard {
                w.close_tab(tab_id);
            }
        }
    }

    pub fn cancel_renders(&mut self) -> u64 {
        self.render_cancel.store(true, Ordering::SeqCst);
        self.render_cancel = Arc::new(AtomicBool::new(false));
        self.render_gen.fetch_add(1, Ordering::SeqCst) + 1
    }

    pub fn cancel_search(&mut self) -> u64 {
        self.search_cancel.store(true, Ordering::SeqCst);
        self.search_cancel = Arc::new(AtomicBool::new(false));
        self.search_gen.fetch_add(1, Ordering::SeqCst) + 1
    }

    pub fn cancel_all(&mut self) {
        self.probe_gen.fetch_add(1, Ordering::SeqCst);
        let _ = self.cancel_renders();
        let _ = self.cancel_search();
    }

    pub fn schedule_probe(
        &self,
        tab_id: TabId,
        path: PathBuf,
        format: DocumentFormat,
        mutool_path: Option<PathBuf>,
        password: Option<String>,
    ) -> u64 {
        let req_id = self.probe_gen.fetch_add(1, Ordering::SeqCst) + 1;
        let tx = self.tx.clone();
        let pdfium = if format == DocumentFormat::Pdf {
            self.pdfium_worker()
        } else {
            None
        };
        rayon::spawn(move || {
            let result = if let Some(worker) = pdfium {
                match worker.probe(tab_id, &path, password.as_deref()) {
                    Ok(p) => Ok(Box::new(p)),
                    Err(ViewerError::PasswordRequired) => Err(ViewerError::PasswordRequired),
                    Err(_) => {
                        probe_document(&path, format, mutool_path.as_deref(), password.as_deref())
                            .map(Box::new)
                    }
                }
            } else {
                probe_document(&path, format, mutool_path.as_deref(), password.as_deref())
                    .map(Box::new)
            };
            let _ = tx.send(DocumentEvent::Probed {
                tab_id,
                request_id: req_id,
                result,
            });
        });
        req_id
    }

    #[allow(clippy::too_many_arguments)]
    pub fn schedule_render_page(
        &self,
        key: DocPageKey,
        path: PathBuf,
        format: DocumentFormat,
        is_thumbnail: bool,
        mutool_path: Option<PathBuf>,
        password: Option<String>,
    ) -> u64 {
        self.schedule_render_pages(
            vec![key],
            path,
            format,
            is_thumbnail,
            mutool_path,
            password,
        )
    }

    /// Schedule a batch of visible/prefetch pages.
    ///
    /// - For `DocumentFormat::Pdf` with `pdfium.dll` available: renders sequentially on the
    ///   dedicated [`PdfiumWorker`] thread (`<15 ms/page`), streaming each `PageRendered` event
    ///   immediately as it finishes.
    /// - For MuPDF formats (or PDF fallback when `pdfium.dll` is absent): groups keys sharing
    ///   `(dpi_bucket, invert, rotation_deg)` into a SINGLE batched `mutool draw -F pam` call.
    /// - For CBZ / DjVu / PS+EPS: renders pages on `rayon` honoring cancellation.
    #[allow(clippy::too_many_arguments)]
    pub fn schedule_render_pages(
        &self,
        keys: Vec<DocPageKey>,
        path: PathBuf,
        format: DocumentFormat,
        is_thumbnail: bool,
        mutool_path: Option<PathBuf>,
        password: Option<String>,
    ) -> u64 {
        let req_id = self.render_gen.load(Ordering::SeqCst);
        if keys.is_empty() {
            return req_id;
        }
        let cancel = Arc::clone(&self.render_cancel);
        let tx = self.tx.clone();
        let pdfium = if format == DocumentFormat::Pdf {
            self.pdfium_worker()
        } else {
            None
        };

        rayon::spawn(move || {
            if cancel.load(Ordering::Relaxed) {
                return;
            }

            // 1. In-process PDFium fast-path
            if let Some(worker) = pdfium {
                for key in keys {
                    if cancel.load(Ordering::Relaxed) {
                        return;
                    }
                    let res = worker
                        .render_page(
                            key.tab_id,
                            &path,
                            key.page_index,
                            key.dpi_bucket,
                            key.invert,
                            key.rotation_deg,
                            password.as_deref(),
                        )
                        .map(Arc::new);
                    if cancel.load(Ordering::Relaxed) {
                        return;
                    }
                    let _ = tx.send(DocumentEvent::PageRendered {
                        key,
                        request_id: req_id,
                        is_thumbnail,
                        result: res,
                    });
                }
                return;
            }

            // 2. Batched raw uncompressed `mutool draw -F pam` path
            if format.is_mupdf_supported() && keys.len() > 1 {
                // Partition keys by `(dpi_bucket, invert, rotation_deg)` while preserving order.
                let mut groups: Vec<((u16, bool, u16), Vec<DocPageKey>)> = Vec::new();
                for key in keys {
                    let sig = (key.dpi_bucket, key.invert, key.rotation_deg);
                    if let Some((_, list)) = groups.iter_mut().find(|(s, _)| *s == sig) {
                        list.push(key);
                    } else {
                        groups.push((sig, vec![key]));
                    }
                }
                for ((dpi, invert, rot), group_keys) in groups {
                    if cancel.load(Ordering::Relaxed) {
                        return;
                    }
                    let page_indices: Vec<usize> =
                        group_keys.iter().map(|k| k.page_index).collect();
                    match render_mupdf_pages_batch(
                        &path,
                        &page_indices,
                        dpi,
                        invert,
                        rot,
                        mutool_path.as_deref(),
                        password.as_deref(),
                        &cancel,
                    ) {
                        Ok(rendered_pairs) => {
                            let mut by_page: HashMap<usize, RenderedDocPage> =
                                rendered_pairs.into_iter().collect();
                            for key in group_keys {
                                if cancel.load(Ordering::Relaxed) {
                                    return;
                                }
                                let res = by_page
                                    .remove(&key.page_index)
                                    .map(Arc::new)
                                    .ok_or_else(|| {
                                        ViewerError::DecodeError(format!(
                                            "missing page {} in mutool batch output",
                                            key.page_index
                                        ))
                                    });
                                let _ = tx.send(DocumentEvent::PageRendered {
                                    key,
                                    request_id: req_id,
                                    is_thumbnail,
                                    result: res,
                                });
                            }
                        }
                        Err(e) => {
                            if cancel.load(Ordering::Relaxed) {
                                return;
                            }
                            let msg = e.to_string();
                            let is_pwd = matches!(e, ViewerError::PasswordRequired);
                            let missing_backend = match &e {
                                ViewerError::NeedsOptionalBackend(b) => Some(b.clone()),
                                _ => None,
                            };
                            for key in group_keys {
                                let err = if is_pwd {
                                    ViewerError::PasswordRequired
                                } else if let Some(ref b) = missing_backend {
                                    ViewerError::NeedsOptionalBackend(b.clone())
                                } else {
                                    ViewerError::SubprocessFailed(msg.clone())
                                };
                                let _ = tx.send(DocumentEvent::PageRendered {
                                    key,
                                    request_id: req_id,
                                    is_thumbnail,
                                    result: Err(err),
                                });
                            }
                        }
                    }
                }
                return;
            }

            // 3. Single-page MuPDF / CBZ / DjVu / PS+EPS fallback
            for key in keys {
                if cancel.load(Ordering::Relaxed) {
                    return;
                }
                let res = render_document_page(
                    &path,
                    format,
                    key.page_index,
                    key.dpi_bucket,
                    key.invert,
                    key.rotation_deg,
                    mutool_path.as_deref(),
                    password.as_deref(),
                    &cancel,
                )
                .map(Arc::new);
                if cancel.load(Ordering::Relaxed) {
                    return;
                }
                let _ = tx.send(DocumentEvent::PageRendered {
                    key,
                    request_id: req_id,
                    is_thumbnail,
                    result: res,
                });
            }
        });
        req_id
    }

    #[allow(clippy::too_many_arguments)]
    pub fn schedule_search(
        &mut self,
        tab_id: TabId,
        path: PathBuf,
        format: DocumentFormat,
        query: String,
        page_count: usize,
        office_doc: Option<OfficeDocument>,
        mutool_path: Option<PathBuf>,
        password: Option<String>,
    ) -> u64 {
        let req_id = self.cancel_search();
        let cancel = Arc::clone(&self.search_cancel);
        let tx = self.tx.clone();
        let pdfium = if format == DocumentFormat::Pdf {
            self.pdfium_worker()
        } else {
            None
        };
        rayon::spawn(move || {
            let result = if let Some(worker) = pdfium {
                match worker.search(tab_id, &path, &query, password.as_deref(), Arc::clone(&cancel)) {
                    Ok(hits) => Ok(hits),
                    Err(ViewerError::Cancelled) => Err(ViewerError::Cancelled),
                    Err(ViewerError::PasswordRequired) => Err(ViewerError::PasswordRequired),
                    Err(_) => search_document(
                        &path,
                        format,
                        &query,
                        page_count,
                        office_doc.as_ref(),
                        mutool_path.as_deref(),
                        password.as_deref(),
                        &cancel,
                    ),
                }
            } else {
                search_document(
                    &path,
                    format,
                    &query,
                    page_count,
                    office_doc.as_ref(),
                    mutool_path.as_deref(),
                    password.as_deref(),
                    &cancel,
                )
            };
            if cancel.load(Ordering::Relaxed) {
                return;
            }
            let _ = tx.send(DocumentEvent::SearchCompleted {
                tab_id,
                request_id: req_id,
                query,
                result,
            });
        });
        req_id
    }

    /// Extract selectable page text using the in-process `pdfium.dll` worker when available for
    /// PDFs, falling back to `extract_document_page_text` for all other formats.
    #[allow(clippy::too_many_arguments)]
    pub fn extract_page_text(
        &self,
        tab_id: TabId,
        path: &Path,
        format: DocumentFormat,
        page_index_0based: usize,
        office_doc: Option<&OfficeDocument>,
        mutool_path: Option<&Path>,
        password: Option<&str>,
    ) -> Result<PageTextData> {
        if format == DocumentFormat::Pdf {
            if let Some(worker) = self.pdfium_worker() {
                if let Ok(text) = worker.extract_text(tab_id, path, page_index_0based, password) {
                    return Ok(text);
                }
            }
        }
        extract_document_page_text(
            path,
            format,
            page_index_0based,
            office_doc,
            mutool_path,
            password,
        )
    }

    pub fn drain_events(&self) -> Vec<DocumentEvent> {
        let mut out = Vec::new();
        while let Ok(ev) = self.rx.try_recv() {
            out.push(ev);
        }
        out
    }

    pub fn recv_event(&self) -> Option<DocumentEvent> {
        self.rx.recv().ok()
    }
}

/// Probe any supported document format (dispatches across MuPDF, pure-Rust CBZ, pure-Rust Office,
/// DjVu, and PostScript/EPS).
pub fn probe_document(
    path: &Path,
    format: DocumentFormat,
    mutool_path: Option<&Path>,
    password: Option<&str>,
) -> Result<DocumentProbeResult> {
    if format.is_cbz() {
        return probe_cbz_document(path);
    }
    if format.is_office() {
        let doc = parse_office_document(path, format)?;
        let page_count = doc.page_count().max(1);
        let page_sizes_pt = vec![(612.0, 792.0); page_count];
        let metadata = doc.metadata.clone();
        let outline = doc.outline.clone();
        return Ok(DocumentProbeResult {
            page_count,
            page_sizes_pt,
            metadata,
            outline,
            office_doc: Some(doc),
        });
    }
    match format {
        DocumentFormat::Djvu => probe_djvu_document(path),
        DocumentFormat::Ps | DocumentFormat::Eps => probe_ps_eps_document(path),
        _ => probe_mupdf_document(path, mutool_path, password),
    }
}

/// Render a 0-based page for any rasterizable document format.
#[allow(clippy::too_many_arguments)]
pub fn render_document_page(
    path: &Path,
    format: DocumentFormat,
    page_index_0based: usize,
    dpi: u16,
    invert: bool,
    rotation_deg: u16,
    mutool_path: Option<&Path>,
    password: Option<&str>,
    cancel: &AtomicBool,
) -> Result<RenderedDocPage> {
    if format.is_cbz() {
        return render_cbz_page(path, page_index_0based, rotation_deg, invert);
    }
    if format.is_office() {
        return Err(ViewerError::DecodeError(
            "office documents use native reflowable block rendering".into(),
        ));
    }
    match format {
        DocumentFormat::Djvu => render_djvu_page(path, page_index_0based, rotation_deg, invert, cancel),
        DocumentFormat::Ps | DocumentFormat::Eps => {
            render_ps_eps_page(path, page_index_0based, dpi, rotation_deg, invert, cancel)
        }
        _ => render_mupdf_page(
            path,
            page_index_0based,
            dpi,
            invert,
            rotation_deg,
            mutool_path,
            password,
            cancel,
        ),
    }
}

/// Extract selectable text lines for a single document page.
pub fn extract_document_page_text(
    path: &Path,
    format: DocumentFormat,
    page_index_0based: usize,
    office_doc: Option<&OfficeDocument>,
    mutool_path: Option<&Path>,
    password: Option<&str>,
) -> Result<PageTextData> {
    if format.is_office() {
        let plain = if let Some(doc) = office_doc {
            office_plain_text(doc)
        } else {
            let parsed = parse_office_document(path, format)?;
            office_plain_text(&parsed)
        };
        return Ok(PageTextData {
            plain_text: plain,
            lines: Vec::new(),
        });
    }
    if format.is_mupdf_supported() {
        return extract_page_stext(path, page_index_0based, mutool_path, password);
    }
    Ok(PageTextData::default())
}

/// Run full-document text search (cancellable `rayon` search for MuPDF docs, in-memory search
/// for Office documents).
#[allow(clippy::too_many_arguments)]
pub fn search_document(
    path: &Path,
    format: DocumentFormat,
    query: &str,
    page_count: usize,
    office_doc: Option<&OfficeDocument>,
    mutool_path: Option<&Path>,
    password: Option<&str>,
    cancel: &AtomicBool,
) -> Result<Vec<SearchHit>> {
    if query.trim().is_empty() {
        return Ok(Vec::new());
    }
    if format.is_office() {
        return if let Some(doc) = office_doc {
            Ok(search_office_document(doc, query))
        } else {
            let parsed = parse_office_document(path, format)?;
            Ok(search_office_document(&parsed, query))
        };
    }
    if format.is_mupdf_supported() {
        return search_mupdf_document(path, query, page_count, mutool_path, password, cancel);
    }
    Ok(Vec::new())
}

/// Helper shared across document backends to apply `rotation_deg` (`0/90/180/270`) via
/// `viewer_core::ops::apply_transforms` and optional RGB inversion (for dark reading theme).
pub(crate) fn finalize_rendered_rgba(
    width: u32,
    height: u32,
    mut rgba: Vec<u8>,
    rotation_deg: u16,
    invert_rgb: bool,
) -> Result<RenderedDocPage> {
    if invert_rgb {
        for px in rgba.as_chunks_mut::<4>().0 {
            px[0] = 255 - px[0];
            px[1] = 255 - px[1];
            px[2] = 255 - px[2];
        }
    }

    let rot = match (rotation_deg / 90) % 4 {
        1 => Rotation::Deg90,
        2 => Rotation::Deg180,
        3 => Rotation::Deg270,
        _ => Rotation::Deg0,
    };

    if rot == Rotation::Deg0 {
        return Ok(RenderedDocPage {
            width,
            height,
            rgba,
        });
    }

    let buf = PixelBuffer::Rgba8 {
        width,
        height,
        data: rgba,
    };
    let state = TransformState {
        rotation: rot,
        flip_h: false,
        flip_v: false,
        crop: None,
    };
    let transformed = apply_transforms(&buf, &state)?;
    match transformed {
        PixelBuffer::Rgba8 {
            width,
            height,
            data,
        } => Ok(RenderedDocPage {
            width,
            height,
            rgba: data,
        }),
        PixelBuffer::Rgba32F { .. } => unreachable!("Rgba8 transform always returns Rgba8"),
    }
}
