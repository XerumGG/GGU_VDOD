pub mod index;
pub mod native;
pub mod peek;
pub mod safety;
pub mod sevenzip;

use std::collections::{HashMap, HashSet};
use std::fmt;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{mpsc, Arc, Mutex};

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::cache::TabId;
use crate::error::{Result, ViewerError};
use crate::sniff::ArchiveFormat;

pub use index::{
    ArchiveEntry, ArchiveIndex, ArchiveSortKey, ArchiveStats, ContainerBreakdown, RawArchiveEntry,
};
pub use native::{
    decode_b64_bytes, decode_ihex_bytes, extract_native, list_native, peek_native_entry,
    single_stream_entry_name,
};
pub use peek::{
    cleanup_peek_cache, cleanup_stale_peek_sessions, default_peek_root_dir, global_peek_cache,
    release_peek_lease, resolve_archive_companion_path, write_peek_file, PeekCache, PeekKey,
    PeekLease,
};
pub use safety::{
    create_safe_parent_dirs, is_unix_special_mode, is_windows_reserved_name, make_staging_path,
    normalize_index_path, open_source_file, publish_no_clobber, read_bounded_bytes,
    reject_link_or_reparse, sanitize_archive_rel_path, sanitize_cache_suffix,
    stream_to_staged_file, ArchiveLimits, DestinationCollisionGuard, SourceFingerprint,
    StagedCopyStats, TempPartGuard, EXTRACT_MAX_TOTAL_BYTES, MAX_NESTED_DEPTH,
    PEEK_CACHE_MAX_BYTES, PEEK_MAX_BYTES,
};
pub use sevenzip::{
    discover_sevenz_path, discover_sevenz_path_in, extract_sevenz, format_unix_timestamp,
    list_sevenz, parse_iso_datetime_unix, parse_sevenz_slt, peek_sevenz_entry,
    validate_split_volumes,
};

/// Active engine backend that indexed/opened an archive tab.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum ArchiveEngine {
    #[default]
    Native,
    SevenZip,
}

/// Active tab inside the right-hand Archive inspector drawer.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum ArchiveDrawerTab {
    #[default]
    Summary,
    Entry,
    Info,
}

/// Operation class for `(tab_id, revision, op, gen)` stale-event guards and independent
/// cancellation scopes (so typing in search NEVER cancels extraction!).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum ArchiveOp {
    List,
    Query,
    Peek,
    Hash,
    Extract,
}

/// Visible column toggles for the archive browser table.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct ArchiveColumnVisibility {
    pub size: bool,
    pub packed: bool,
    pub ratio: bool,
    pub modified: bool,
    pub method: bool,
    pub crc32: bool,
}

impl Default for ArchiveColumnVisibility {
    fn default() -> Self {
        Self {
            size: true,
            packed: true,
            ratio: true,
            modified: true,
            method: false,
            crc32: false,
        }
    }
}

/// RAM-only runtime state for an Archive tab (`#[serde(skip)]` on `TabMeta` so unlocked passwords
/// and large indices never hit disk or restore files).
pub struct ArchiveTabState {
    pub format: ArchiveFormat,
    pub engine: ArchiveEngine,
    pub source_fingerprint: Option<SourceFingerprint>,
    pub source_size: Option<u64>,
    pub nested_depth: u8,
    pub lineage: Vec<usize>,
    /// Confidential unlocked password (RAM-only, redacted in `Debug`, zeroed on `clear_password`).
    password: Option<String>,
    pub index: Option<Arc<ArchiveIndex>>,
    /// Currently visible sorted/filtered entry IDs matching `current_dir` / `flat_mode` / `search_query`.
    pub visible_ids: Arc<[u32]>,
    pub current_dir: String,
    pub flat_mode: bool,
    pub search_query: String,
    pub sort_key: ArchiveSortKey,
    pub sort_ascending: bool,
    pub selected_ids: HashSet<u32>,
    pub active_entry_id: Option<u32>,
    pub scroll_anchor_id: Option<u32>,
    pub scroll_offset_y: f32,
    pub drawer_tab: ArchiveDrawerTab,
    pub columns: ArchiveColumnVisibility,
    pub sha256: Option<String>,
    pub is_hashing: bool,
    pub is_loading: bool,
    pub is_unlocking: bool,
    pub is_peeking: bool,
    pub is_extracting: bool,
    pub extract_done: usize,
    pub extract_total: usize,
    pub last_extract_summary: Option<(usize, usize, usize)>,
    pub password_required: bool,
    pub password_wrong: bool,
    pub backend_missing: bool,
    pub backend_banner_dismissed: bool,
    pub error_message: Option<String>,
    pub status_code: Option<ArchiveStatusCode>,
    pub revision: u64,
}

/// Structured status/error classification for localized UI rendering.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ArchiveStatusCode {
    MissingVolume(String),
    SourceChanged,
    UnsupportedCodec(String),
    Corrupt,
    UnsafePath,
    NestedLimit,
    PeekTooLarge(u64),
    Cancelled,
    LoadFailed(String),
}

impl ArchiveTabState {
    pub fn new(format: ArchiveFormat) -> Self {
        Self {
            format,
            engine: if format.is_native_layer_a() {
                ArchiveEngine::Native
            } else {
                ArchiveEngine::SevenZip
            },
            source_fingerprint: None,
            source_size: None,
            nested_depth: 0,
            lineage: Vec::new(),
            password: None,
            index: None,
            visible_ids: Arc::from([] as [u32; 0]),
            current_dir: String::new(),
            flat_mode: false,
            search_query: String::new(),
            sort_key: ArchiveSortKey::Name,
            sort_ascending: true,
            selected_ids: HashSet::new(),
            active_entry_id: None,
            scroll_anchor_id: None,
            scroll_offset_y: 0.0,
            drawer_tab: ArchiveDrawerTab::Summary,
            columns: ArchiveColumnVisibility::default(),
            sha256: None,
            is_hashing: false,
            is_loading: false,
            is_unlocking: false,
            is_peeking: false,
            is_extracting: false,
            extract_done: 0,
            extract_total: 0,
            last_extract_summary: None,
            password_required: false,
            password_wrong: false,
            backend_missing: false,
            backend_banner_dismissed: false,
            error_message: None,
            status_code: None,
            revision: 0,
        }
    }

    pub fn set_password(&mut self, pw: String) {
        self.clear_password();
        self.password = Some(pw);
    }

    pub fn has_password(&self) -> bool {
        self.password.is_some()
    }

    pub fn password(&self) -> Option<&str> {
        self.password.as_deref()
    }

    /// Overwrite and clear any cached password in RAM immediately.
    pub fn clear_password(&mut self) {
        if let Some(mut pw) = self.password.take() {
            // SAFETY: Overwriting owned UTF-8 buffer with ASCII zero bytes before drop.
            let bytes = unsafe { pw.as_bytes_mut() };
            for b in bytes.iter_mut() {
                unsafe { std::ptr::write_volatile(b, 0) };
            }
            std::sync::atomic::compiler_fence(Ordering::SeqCst);
        }
    }

    /// Recompute `visible_ids` immediately from the loaded immutable `ArchiveIndex`.
    pub fn refresh_visible(&mut self) {
        if let Some(ref idx) = self.index {
            self.visible_ids = idx.filter_and_sort(
                &self.current_dir,
                self.flat_mode,
                &self.search_query,
                self.sort_key,
                self.sort_ascending,
            );
        } else {
            self.visible_ids = Arc::from([] as [u32; 0]);
        }
    }

    /// Helper returning the currently focused `ArchiveEntry` (if any).
    pub fn active_entry(&self) -> Option<ArchiveEntry> {
        let id = self.active_entry_id?;
        self.index.as_ref()?.get_entry(id)
    }

    /// Helper to navigate up one directory level when in tree view.
    pub fn navigate_up(&mut self) -> bool {
        if self.flat_mode || self.current_dir.is_empty() {
            return false;
        }
        self.current_dir = self
            .current_dir
            .rsplit_once('/')
            .map(|(parent, _)| parent.to_string())
            .unwrap_or_default();
        self.scroll_offset_y = 0.0;
        self.scroll_anchor_id = None;
        self.refresh_visible();
        true
    }
}

impl Drop for ArchiveTabState {
    fn drop(&mut self) {
        self.clear_password();
    }
}

impl fmt::Debug for ArchiveTabState {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("ArchiveTabState")
            .field("format", &self.format)
            .field("engine", &self.engine)
            .field("nested_depth", &self.nested_depth)
            .field("password", &self.password.as_ref().map(|_| "<redacted>"))
            .field("entries", &self.index.as_ref().map(|i| i.len()))
            .field("current_dir", &self.current_dir)
            .field("flat_mode", &self.flat_mode)
            .field("sort_key", &self.sort_key)
            .field("sort_ascending", &self.sort_ascending)
            .field("selected_count", &self.selected_ids.len())
            .field("revision", &self.revision)
            .finish()
    }
}

impl Clone for ArchiveTabState {
    fn clone(&self) -> Self {
        Self {
            format: self.format,
            engine: self.engine,
            source_fingerprint: self.source_fingerprint,
            source_size: self.source_size,
            nested_depth: self.nested_depth,
            lineage: self.lineage.clone(),
            password: self.password.clone(),
            index: self.index.clone(),
            visible_ids: Arc::clone(&self.visible_ids),
            current_dir: self.current_dir.clone(),
            flat_mode: self.flat_mode,
            search_query: self.search_query.clone(),
            sort_key: self.sort_key,
            sort_ascending: self.sort_ascending,
            selected_ids: self.selected_ids.clone(),
            active_entry_id: self.active_entry_id,
            scroll_anchor_id: self.scroll_anchor_id,
            scroll_offset_y: self.scroll_offset_y,
            drawer_tab: self.drawer_tab,
            columns: self.columns,
            sha256: self.sha256.clone(),
            is_hashing: self.is_hashing,
            is_loading: self.is_loading,
            is_unlocking: self.is_unlocking,
            is_peeking: self.is_peeking,
            is_extracting: self.is_extracting,
            extract_done: self.extract_done,
            extract_total: self.extract_total,
            last_extract_summary: self.last_extract_summary,
            password_required: self.password_required,
            password_wrong: self.password_wrong,
            backend_missing: self.backend_missing,
            backend_banner_dismissed: self.backend_banner_dismissed,
            error_message: self.error_message.clone(),
            status_code: self.status_code.clone(),
            revision: self.revision,
        }
    }
}

/// Completed or progress notification emitted by [`ArchiveScheduler`].
#[derive(Debug)]
pub enum ArchiveEvent {
    Listed {
        tab_id: TabId,
        revision: u64,
        generation: u64,
        result: std::result::Result<(Arc<ArchiveIndex>, SourceFingerprint, ArchiveEngine), ViewerError>,
    },
    Queried {
        tab_id: TabId,
        revision: u64,
        generation: u64,
        visible_ids: Arc<[u32]>,
    },
    PeekReady {
        tab_id: TabId,
        revision: u64,
        generation: u64,
        member_ordinal: usize,
        result: std::result::Result<PeekLease, ViewerError>,
    },
    ExtractProgress {
        tab_id: TabId,
        revision: u64,
        generation: u64,
        done: usize,
        total: usize,
    },
    ExtractFinished {
        tab_id: TabId,
        revision: u64,
        generation: u64,
        result: std::result::Result<(usize, usize, usize), ViewerError>,
    },
    HashReady {
        tab_id: TabId,
        revision: u64,
        generation: u64,
        result: std::result::Result<String, ViewerError>,
    },
}

/// Compute SHA-256 hex digest of an archive file cooperatively checking `cancel` (strict
/// `WinError 32` safe — opens, streams, and drops file handle immediately).
pub fn compute_archive_sha256_cancellable(path: &Path, cancel: &AtomicBool) -> Result<String> {
    let mut file = open_source_file(path)?;
    let mut hasher = Sha256::new();
    let mut buf = vec![0u8; 64 * 1024];
    loop {
        if cancel.load(Ordering::Relaxed) {
            return Err(ViewerError::Cancelled);
        }
        let n = file.read(&mut buf)?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
    }
    let digest = hasher.finalize();
    let mut hex = String::with_capacity(digest.len() * 2);
    for b in digest {
        use std::fmt::Write;
        let _ = write!(&mut hex, "{b:02x}");
    }
    Ok(hex)
}

#[derive(Default)]
struct OpSlot {
    generation: u64,
    cancel: Arc<AtomicBool>,
}

/// Background scheduler managing archive listing, querying, peeking, extraction, and SHA-256
/// hashing with independent per-`(tab_id, op)` cancellation tokens and `(tab_id, revision, op,
/// gen)` stale-result guards. Typing in search NEVER cancels extraction!
pub struct ArchiveScheduler {
    sevenz_path: Arc<Mutex<Option<PathBuf>>>,
    next_gen: Arc<AtomicU64>,
    slots: Arc<Mutex<HashMap<(TabId, ArchiveOp), OpSlot>>>,
    tx: mpsc::Sender<ArchiveEvent>,
    rx: mpsc::Receiver<ArchiveEvent>,
}

impl Default for ArchiveScheduler {
    fn default() -> Self {
        Self::new()
    }
}

impl ArchiveScheduler {
    pub fn new() -> Self {
        let (tx, rx) = mpsc::channel();
        Self {
            sevenz_path: Arc::new(Mutex::new(None)),
            next_gen: Arc::new(AtomicU64::new(1)),
            slots: Arc::new(Mutex::new(HashMap::new())),
            tx,
            rx,
        }
    }

    /// Configure or update the validated optional `7z.exe` binary path.
    pub fn set_sevenz_path(&self, path: Option<PathBuf>) {
        let mut guard = self.sevenz_path.lock().unwrap_or_else(|p| p.into_inner());
        *guard = path;
    }

    pub fn sevenz_path(&self) -> Option<PathBuf> {
        let guard = self.sevenz_path.lock().unwrap_or_else(|p| p.into_inner());
        guard.clone()
    }

    /// Check the currently active generation for `(tab_id, op)` to discard stale events cleanly.
    pub fn is_current(&self, tab_id: TabId, op: ArchiveOp, generation: u64) -> bool {
        let guard = self.slots.lock().unwrap_or_else(|p| p.into_inner());
        guard
            .get(&(tab_id, op))
            .is_some_and(|slot| slot.generation == generation)
    }

    /// Cancel one specific operation for `tab_id` (leaving other operations like Extract running!).
    pub fn cancel_op(&self, tab_id: TabId, op: ArchiveOp) {
        let mut guard = self.slots.lock().unwrap_or_else(|p| p.into_inner());
        if let Some(slot) = guard.remove(&(tab_id, op)) {
            slot.cancel.store(true, Ordering::Relaxed);
        }
    }

    /// Cancel ALL background operations for `tab_id` (called when closing a tab).
    pub fn cancel_tab(&self, tab_id: TabId) {
        let mut guard = self.slots.lock().unwrap_or_else(|p| p.into_inner());
        let keys: Vec<_> = guard
            .keys()
            .copied()
            .filter(|(tid, _)| *tid == tab_id)
            .collect();
        for k in keys {
            if let Some(slot) = guard.remove(&k) {
                slot.cancel.store(true, Ordering::Relaxed);
            }
        }
    }

    fn begin_op(&self, tab_id: TabId, op: ArchiveOp) -> (u64, Arc<AtomicBool>) {
        let generation = self.next_gen.fetch_add(1, Ordering::SeqCst);
        let cancel = Arc::new(AtomicBool::new(false));
        let mut guard = self.slots.lock().unwrap_or_else(|p| p.into_inner());
        if let Some(prev) = guard.insert(
            (tab_id, op),
            OpSlot {
                generation,
                cancel: Arc::clone(&cancel),
            },
        ) {
            prev.cancel.store(true, Ordering::Relaxed);
        }
        (generation, cancel)
    }

    /// Schedule archive listing on `rayon` (trying native Layer A first, falling back to `7z.exe`
    /// for unsupported codecs or Layer B formats).
    pub fn schedule_list(
        &self,
        tab_id: TabId,
        revision: u64,
        path: PathBuf,
        format: ArchiveFormat,
        password: Option<String>,
    ) -> u64 {
        let (generation, cancel) = self.begin_op(tab_id, ArchiveOp::List);
        let sevenz_bin = self.sevenz_path();
        let tx = self.tx.clone();
        rayon::spawn(move || {
            let res = list_archive_auto(&path, format, password.as_deref(), sevenz_bin.as_deref(), &cancel);
            if !cancel.load(Ordering::Relaxed) {
                let _ = tx.send(ArchiveEvent::Listed {
                    tab_id,
                    revision,
                    generation,
                    result: res,
                });
            }
        });
        generation
    }

    /// Schedule non-blocking search/sort query over an immutable `ArchiveIndex`.
    /// Never cancels `Extract`, `Peek`, or `Hash`!
    #[allow(clippy::too_many_arguments)]
    pub fn schedule_query(
        &self,
        tab_id: TabId,
        revision: u64,
        index: Arc<ArchiveIndex>,
        current_dir: String,
        flat_mode: bool,
        query: String,
        sort_key: ArchiveSortKey,
        sort_ascending: bool,
    ) -> u64 {
        let (generation, cancel) = self.begin_op(tab_id, ArchiveOp::Query);
        let tx = self.tx.clone();
        rayon::spawn(move || {
            if cancel.load(Ordering::Relaxed) {
                return;
            }
            let ids = index.filter_and_sort(&current_dir, flat_mode, &query, sort_key, sort_ascending);
            if !cancel.load(Ordering::Relaxed) {
                let _ = tx.send(ArchiveEvent::Queried {
                    tab_id,
                    revision,
                    generation,
                    visible_ids: ids,
                });
            }
        });
        generation
    }

    /// Schedule high-priority Peek extraction into the global session [`PeekCache`].
    #[allow(clippy::too_many_arguments)]
    pub fn schedule_peek(
        &self,
        tab_id: TabId,
        revision: u64,
        path: PathBuf,
        format: ArchiveFormat,
        source_fp: SourceFingerprint,
        lineage: Vec<usize>,
        nested_depth: u8,
        member_ordinal: usize,
        member_path: String,
        display_name: String,
        archive_label: String,
        estimated_bytes: Option<u64>,
        encrypted_source: bool,
        password: Option<String>,
        limits: ArchiveLimits,
    ) -> u64 {
        let (generation, cancel) = self.begin_op(tab_id, ArchiveOp::Peek);
        let sevenz_bin = self.sevenz_path();
        let tx = self.tx.clone();
        rayon::spawn(move || {
            let res = (|| -> Result<PeekLease> {
                let cache = global_peek_cache()?;
                let key = PeekKey::new(&path, source_fp, lineage, member_ordinal);
                cache.get_or_insert_with(
                    key,
                    &display_name,
                    &archive_label,
                    estimated_bytes,
                    encrypted_source,
                    nested_depth,
                    limits,
                    |target| {
                        let written = peek_member_auto(
                            &path,
                            format,
                            &source_fp,
                            member_ordinal,
                            &member_path,
                            estimated_bytes,
                            password.as_deref(),
                            sevenz_bin.as_deref(),
                            target,
                            limits,
                            &cancel,
                        )?;
                        Ok((written, Vec::new()))
                    },
                )
            })();
            if !cancel.load(Ordering::Relaxed) {
                let _ = tx.send(ArchiveEvent::PeekReady {
                    tab_id,
                    revision,
                    generation,
                    member_ordinal,
                    result: res,
                });
            }
        });
        generation
    }

    /// Schedule selective or full archive extraction to `dest_dir`.
    #[allow(clippy::too_many_arguments)]
    pub fn schedule_extract(
        &self,
        tab_id: TabId,
        revision: u64,
        path: PathBuf,
        format: ArchiveFormat,
        source_fp: SourceFingerprint,
        dest_dir: PathBuf,
        selected_ordinals: Option<HashSet<usize>>,
        selected_paths: Option<Vec<String>>,
        password: Option<String>,
        limits: ArchiveLimits,
    ) -> u64 {
        let (generation, cancel) = self.begin_op(tab_id, ArchiveOp::Extract);
        let sevenz_bin = self.sevenz_path();
        let tx = self.tx.clone();
        rayon::spawn(move || {
            let tx_prog = tx.clone();
            let progress = move |done: usize, total: usize| {
                let _ = tx_prog.send(ArchiveEvent::ExtractProgress {
                    tab_id,
                    revision,
                    generation,
                    done,
                    total,
                });
            };
            let res = extract_archive_auto(
                &path,
                format,
                &source_fp,
                &dest_dir,
                selected_ordinals.as_ref(),
                selected_paths.as_deref(),
                password.as_deref(),
                sevenz_bin.as_deref(),
                limits,
                &cancel,
                &progress,
            );
            let _ = tx.send(ArchiveEvent::ExtractFinished {
                tab_id,
                revision,
                generation,
                result: res,
            });
        });
        generation
    }

    /// Schedule lower-priority cancellable SHA-256 hashing on a dedicated worker thread so heavy
    /// archives never starve Peek or Query jobs on the main `rayon` pool.
    pub fn schedule_sha256(&self, tab_id: TabId, revision: u64, path: PathBuf) -> u64 {
        let (generation, cancel) = self.begin_op(tab_id, ArchiveOp::Hash);
        let tx = self.tx.clone();
        std::thread::Builder::new()
            .name("ggu-archive-sha256".into())
            .spawn(move || {
                let res = compute_archive_sha256_cancellable(&path, &cancel);
                if !cancel.load(Ordering::Relaxed) {
                    let _ = tx.send(ArchiveEvent::HashReady {
                        tab_id,
                        revision,
                        generation,
                        result: res,
                    });
                }
            })
            .ok();
        generation
    }

    /// Non-blocking drain of pending events (stale generations filtered out).
    pub fn drain_events(&self) -> Vec<ArchiveEvent> {
        let mut out = Vec::new();
        while let Ok(ev) = self.rx.try_recv() {
            let keep = match &ev {
                ArchiveEvent::Listed { tab_id, generation, .. } => {
                    self.is_current(*tab_id, ArchiveOp::List, *generation)
                }
                ArchiveEvent::Queried { tab_id, generation, .. } => {
                    self.is_current(*tab_id, ArchiveOp::Query, *generation)
                }
                ArchiveEvent::PeekReady { tab_id, generation, .. } => {
                    self.is_current(*tab_id, ArchiveOp::Peek, *generation)
                }
                ArchiveEvent::ExtractProgress { tab_id, generation, .. }
                | ArchiveEvent::ExtractFinished { tab_id, generation, .. } => {
                    self.is_current(*tab_id, ArchiveOp::Extract, *generation)
                }
                ArchiveEvent::HashReady { tab_id, generation, .. } => {
                    self.is_current(*tab_id, ArchiveOp::Hash, *generation)
                }
            };
            if keep {
                out.push(ev);
            }
        }
        out
    }

    pub fn recv_event(&self) -> Option<ArchiveEvent> {
        self.rx.recv().ok()
    }
}

/// Auto-route listing: native pure-Rust Layer A first, falling back to `7z.exe` for Layer B or
/// unsupported native codecs (e.g., Deflate64 ZIP or Zstd-compressed `.7z`).
pub fn list_archive_auto(
    path: &Path,
    format: ArchiveFormat,
    password: Option<&str>,
    sevenz_bin: Option<&Path>,
    cancel: &AtomicBool,
) -> Result<(Arc<ArchiveIndex>, SourceFingerprint, ArchiveEngine)> {
    let fp = SourceFingerprint::capture(path)?;
    if format.is_native_layer_a() {
        match list_native(path, format, password, cancel) {
            Ok((idx, fp)) => return Ok((Arc::new(idx), fp, ArchiveEngine::Native)),
            Err(ViewerError::UnsupportedCodec(msg)) => {
                if let Some(bin) = sevenz_bin {
                    let idx = list_sevenz(bin, path, password, cancel)?;
                    return Ok((Arc::new(idx), fp, ArchiveEngine::SevenZip));
                }
                return Err(ViewerError::UnsupportedCodec(msg));
            }
            Err(e) => return Err(e),
        }
    }
    let Some(bin) = sevenz_bin else {
        return Err(ViewerError::NeedsOptionalBackend("7zip".into()));
    };
    let idx = list_sevenz(bin, path, password, cancel)?;
    Ok((Arc::new(idx), fp, ArchiveEngine::SevenZip))
}

#[allow(clippy::too_many_arguments)]
pub fn peek_member_auto(
    path: &Path,
    format: ArchiveFormat,
    source_fp: &SourceFingerprint,
    member_ordinal: usize,
    member_path: &str,
    expected_size: Option<u64>,
    password: Option<&str>,
    sevenz_bin: Option<&Path>,
    dest_path: &Path,
    limits: ArchiveLimits,
    cancel: &AtomicBool,
) -> Result<u64> {
    if format.is_native_layer_a() {
        match peek_native_entry(
            path,
            format,
            source_fp,
            member_ordinal,
            password,
            dest_path,
            limits,
            cancel,
        ) {
            Ok(n) => return Ok(n),
            Err(ViewerError::UnsupportedCodec(msg)) => {
                if let Some(bin) = sevenz_bin {
                    return peek_sevenz_entry(
                        bin,
                        path,
                        source_fp,
                        member_path,
                        expected_size,
                        password,
                        dest_path,
                        limits,
                        cancel,
                    );
                }
                return Err(ViewerError::UnsupportedCodec(msg));
            }
            Err(e) => return Err(e),
        }
    }
    let Some(bin) = sevenz_bin else {
        return Err(ViewerError::NeedsOptionalBackend("7zip".into()));
    };
    peek_sevenz_entry(
        bin,
        path,
        source_fp,
        member_path,
        expected_size,
        password,
        dest_path,
        limits,
        cancel,
    )
}

#[allow(clippy::too_many_arguments)]
pub fn extract_archive_auto(
    path: &Path,
    format: ArchiveFormat,
    source_fp: &SourceFingerprint,
    dest_dir: &Path,
    selected_ordinals: Option<&HashSet<usize>>,
    selected_paths: Option<&[String]>,
    password: Option<&str>,
    sevenz_bin: Option<&Path>,
    limits: ArchiveLimits,
    cancel: &AtomicBool,
    on_progress: &dyn Fn(usize, usize),
) -> Result<(usize, usize, usize)> {
    if format.is_native_layer_a() {
        match extract_native(
            path,
            format,
            source_fp,
            dest_dir,
            selected_ordinals,
            password,
            limits,
            cancel,
            on_progress,
        ) {
            Ok(res) => return Ok(res),
            Err(ViewerError::UnsupportedCodec(msg)) => {
                if let Some(bin) = sevenz_bin {
                    return extract_sevenz(
                        bin,
                        path,
                        source_fp,
                        dest_dir,
                        selected_paths,
                        password,
                        limits,
                        cancel,
                        on_progress,
                    );
                }
                return Err(ViewerError::UnsupportedCodec(msg));
            }
            Err(e) => return Err(e),
        }
    }
    let Some(bin) = sevenz_bin else {
        return Err(ViewerError::NeedsOptionalBackend("7zip".into()));
    };
    extract_sevenz(
        bin,
        path,
        source_fp,
        dest_dir,
        selected_paths,
        password,
        limits,
        cancel,
        on_progress,
    )
}
