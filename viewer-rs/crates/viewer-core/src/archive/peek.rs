use std::collections::{HashMap, VecDeque};
use std::fs::{self, File};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Condvar, Mutex, OnceLock};
use std::time::{SystemTime, UNIX_EPOCH};

use crate::archive::safety::{
    sanitize_archive_rel_path, sanitize_cache_suffix, ArchiveLimits, SourceFingerprint,
    PEEK_CACHE_MAX_BYTES,
};
use crate::error::{Result, ViewerError};

const PEEK_ROOT_DIR_NAME: &str = "ggu_viewer_archive_peek";
const SESSION_MARKER_FILE: &str = ".ggu_session_meta.json";

static PEEK_FILE_SEQ: AtomicU64 = AtomicU64::new(1);

/// Stable cache key identifying one member inside one immutable archive revision & nesting lineage.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct PeekKey {
    pub source_id: String,
    pub source_revision: SourceFingerprint,
    /// Empty for top-level archives; parent member ordinals for nested peeked archives.
    pub lineage: Vec<usize>,
    pub member_ordinal: usize,
}

impl PeekKey {
    pub fn new(
        source_path: &Path,
        source_revision: SourceFingerprint,
        lineage: Vec<usize>,
        member_ordinal: usize,
    ) -> Self {
        let canon = fs::canonicalize(source_path).unwrap_or_else(|_| source_path.to_path_buf());
        Self {
            source_id: canon.to_string_lossy().to_ascii_lowercase(),
            source_revision,
            lineage,
            member_ordinal,
        }
    }
}

/// Active lease keeping a peeked temp file (and its companion directory, if any) alive while a
/// child viewer tab is open — even after the parent archive tab closes or LRU eviction runs!
pub struct PeekLease {
    pub key: PeekKey,
    pub path: PathBuf,
    pub display_name: String,
    pub archive_label: String,
    pub bytes: u64,
    pub encrypted_source: bool,
    pub nested_depth: u8,
    pub companions: Vec<PathBuf>,
    cache: Arc<PeekCacheInner>,
    released: AtomicBool,
}

impl std::fmt::Debug for PeekLease {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("PeekLease")
            .field("path", &self.path)
            .field("display_name", &self.display_name)
            .field("archive_label", &self.archive_label)
            .field("bytes", &self.bytes)
            .field("encrypted_source", &self.encrypted_source)
            .field("nested_depth", &self.nested_depth)
            .field("companions", &self.companions.len())
            .finish()
    }
}

impl PeekLease {
    /// Explicitly release this lease (also happens automatically on `Drop`).
    pub fn release(&self) {
        if !self.released.swap(true, Ordering::AcqRel) {
            self.cache.release_key(&self.key);
        }
    }
}

impl Clone for PeekLease {
    fn clone(&self) -> Self {
        self.cache.add_ref(&self.key);
        Self {
            key: self.key.clone(),
            path: self.path.clone(),
            display_name: self.display_name.clone(),
            archive_label: self.archive_label.clone(),
            bytes: self.bytes,
            encrypted_source: self.encrypted_source,
            nested_depth: self.nested_depth,
            companions: self.companions.clone(),
            cache: Arc::clone(&self.cache),
            released: AtomicBool::new(false),
        }
    }
}

impl Drop for PeekLease {
    fn drop(&mut self) {
        self.release();
    }
}

struct CachedPeekEntry {
    path: PathBuf,
    display_name: String,
    archive_label: String,
    bytes: u64,
    encrypted_source: bool,
    nested_depth: u8,
    companions: Vec<PathBuf>,
    refcount: usize,
}

type InflightWaiter = Arc<(Mutex<Option<std::result::Result<(), String>>>, Condvar)>;

struct PeekCacheState {
    budget_bytes: u64,
    total_bytes: u64,
    reserved_bytes: u64,
    entries: HashMap<PeekKey, CachedPeekEntry>,
    lru: VecDeque<PeekKey>,
    inflight: HashMap<PeekKey, InflightWaiter>,
}

struct PeekCacheInner {
    session_dir: PathBuf,
    state: Mutex<PeekCacheState>,
}

impl PeekCacheInner {
    fn add_ref(&self, key: &PeekKey) {
        let mut guard = self.state.lock().unwrap_or_else(|p| p.into_inner());
        if let Some(entry) = guard.entries.get_mut(key) {
            entry.refcount += 1;
            touch_lru(&mut guard.lru, key);
        }
    }

    fn release_key(&self, key: &PeekKey) {
        let mut guard = self.state.lock().unwrap_or_else(|p| p.into_inner());
        if let Some(entry) = guard.entries.get_mut(key) {
            entry.refcount = entry.refcount.saturating_sub(1);
        }
        evict_unleased_locked(&mut guard);
    }
}

/// Per-session bounded Peek cache stored under `%TEMP%\ggu_viewer_archive_peek\<session_id>\`.
#[derive(Clone)]
pub struct PeekCache {
    inner: Arc<PeekCacheInner>,
}

impl PeekCache {
    /// Create a new isolated session peek cache under `root_dir`.
    pub fn new_in(root_dir: &Path, budget_bytes: u64) -> Result<Self> {
        fs::create_dir_all(root_dir)?;
        let pid = std::process::id();
        let ts = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let session_id = format!("sess_{pid}_{ts:x}");
        let session_dir = root_dir.join(&session_id);
        fs::create_dir_all(&session_dir)?;
        let marker = serde_json::json!({
            "app": "ggu_viewer",
            "kind": "archive_peek_session",
            "pid": pid,
            "created_unix": ts / 1_000_000_000,
        });
        let _ = fs::write(
            session_dir.join(SESSION_MARKER_FILE),
            marker.to_string().as_bytes(),
        );
        Ok(Self {
            inner: Arc::new(PeekCacheInner {
                session_dir,
                state: Mutex::new(PeekCacheState {
                    budget_bytes,
                    total_bytes: 0,
                    reserved_bytes: 0,
                    entries: HashMap::new(),
                    lru: VecDeque::new(),
                    inflight: HashMap::new(),
                }),
            }),
        })
    }

    /// Create a session cache inside `%TEMP%\ggu_viewer_archive_peek\`.
    pub fn with_default_budget() -> Result<Self> {
        Self::new_in(&default_peek_root_dir(), PEEK_CACHE_MAX_BYTES)
    }

    pub fn session_dir(&self) -> &Path {
        &self.inner.session_dir
    }

    pub fn total_bytes(&self) -> u64 {
        let guard = self.inner.state.lock().unwrap_or_else(|p| p.into_inner());
        guard.total_bytes
    }

    pub fn set_budget_bytes(&self, budget_bytes: u64) {
        let mut guard = self.inner.state.lock().unwrap_or_else(|p| p.into_inner());
        guard.budget_bytes = budget_bytes;
        evict_unleased_locked(&mut guard);
    }

    /// Look up an already cached entry without extracting; if present, returns a new [`PeekLease`].
    pub fn get_lease(&self, key: &PeekKey) -> Option<PeekLease> {
        let mut guard = self.inner.state.lock().unwrap_or_else(|p| p.into_inner());
        let entry = guard.entries.get_mut(key)?;
        if !entry.path.is_file() {
            return None;
        }
        entry.refcount += 1;
        let lease = PeekLease {
            key: key.clone(),
            path: entry.path.clone(),
            display_name: entry.display_name.clone(),
            archive_label: entry.archive_label.clone(),
            bytes: entry.bytes,
            encrypted_source: entry.encrypted_source,
            nested_depth: entry.nested_depth,
            companions: entry.companions.clone(),
            cache: Arc::clone(&self.inner),
            released: AtomicBool::new(false),
        };
        touch_lru(&mut guard.lru, key);
        Some(lease)
    }

    /// Return a cached lease or coalesce simultaneous requests for `key`, reserving capacity
    /// before invoking `producer(target_path)`. Failed/cancelled producers leave zero residue.
    #[allow(clippy::too_many_arguments)]
    pub fn get_or_insert_with<F>(
        &self,
        key: PeekKey,
        display_name: &str,
        archive_label: &str,
        estimated_bytes: Option<u64>,
        encrypted_source: bool,
        nested_depth: u8,
        limits: ArchiveLimits,
        producer: F,
    ) -> Result<PeekLease>
    where
        F: FnOnce(&Path) -> Result<(u64, Vec<PathBuf>)>,
    {
        if nested_depth > limits.max_nested_depth {
            return Err(ViewerError::LimitExceeded(format!(
                "nested archive depth limit ({}) exceeded",
                limits.max_nested_depth
            )));
        }
        if let Some(est) = estimated_bytes {
            if est > limits.peek_max_bytes {
                return Err(ViewerError::LimitExceeded(format!(
                    "member exceeds peek size limit ({} bytes)",
                    limits.peek_max_bytes
                )));
            }
        }

        // Wait if another thread is already extracting this exact `key`.
        let reserve_hint = estimated_bytes.unwrap_or(0).min(limits.peek_max_bytes);
        let inflight_pair = loop {
            let mut guard = self.inner.state.lock().unwrap_or_else(|p| p.into_inner());
            if let Some(entry) = guard.entries.get_mut(&key) {
                if entry.path.is_file() {
                    entry.refcount += 1;
                    let lease = PeekLease {
                        key: key.clone(),
                        path: entry.path.clone(),
                        display_name: entry.display_name.clone(),
                        archive_label: entry.archive_label.clone(),
                        bytes: entry.bytes,
                        encrypted_source: entry.encrypted_source,
                        nested_depth: entry.nested_depth,
                        companions: entry.companions.clone(),
                        cache: Arc::clone(&self.inner),
                        released: AtomicBool::new(false),
                    };
                    touch_lru(&mut guard.lru, &key);
                    return Ok(lease);
                }
                guard.entries.remove(&key);
            }
            if let Some(waiter) = guard.inflight.get(&key).cloned() {
                drop(guard);
                let (lock, cv) = &*waiter;
                let mut done = lock.lock().unwrap_or_else(|p| p.into_inner());
                while done.is_none() {
                    done = cv.wait(done).unwrap_or_else(|p| p.into_inner());
                }
                if let Some(Err(msg)) = done.as_ref() {
                    return Err(ViewerError::DecodeError(msg.clone()));
                }
                continue;
            }

            // Reserve capacity before writing (evicting unleased LRU entries as needed).
            evict_for_need_locked(&mut guard, reserve_hint);
            guard.reserved_bytes = guard.reserved_bytes.saturating_add(reserve_hint);
            let pair = Arc::new((Mutex::new(None), Condvar::new()));
            guard.inflight.insert(key.clone(), Arc::clone(&pair));
            break pair;
        };

        let seq = PEEK_FILE_SEQ.fetch_add(1, Ordering::Relaxed);
        let suffix = sanitize_cache_suffix(display_name);
        let target_path = self.inner.session_dir.join(format!("p_{seq:06}.{suffix}"));

        let res = producer(&target_path);

        let mut guard = self.inner.state.lock().unwrap_or_else(|p| p.into_inner());
        guard.reserved_bytes = guard.reserved_bytes.saturating_sub(reserve_hint);
        guard.inflight.remove(&key);

        let (lock, cv) = &*inflight_pair;
        match res {
            Ok((actual_bytes, companions)) => {
                if actual_bytes > limits.peek_max_bytes {
                    let _ = fs::remove_file(&target_path);
                    for c in &companions {
                        let _ = fs::remove_file(c);
                    }
                    let err_msg = format!(
                        "peeked member exceeded {} byte limit",
                        limits.peek_max_bytes
                    );
                    *lock.lock().unwrap_or_else(|p| p.into_inner()) = Some(Err(err_msg.clone()));
                    cv.notify_all();
                    return Err(ViewerError::LimitExceeded(err_msg));
                }
                let budget_cap = guard.budget_bytes;
                evict_for_need_locked(&mut guard, actual_bytes);
                if guard.total_bytes.saturating_add(actual_bytes) > budget_cap && actual_bytes > budget_cap {
                    let _ = fs::remove_file(&target_path);
                    for c in &companions {
                        let _ = fs::remove_file(c);
                    }
                    let err_msg = format!(
                        "peek cache budget ({budget_cap} bytes) too small for {actual_bytes}-byte item"
                    );
                    *lock.lock().unwrap_or_else(|p| p.into_inner()) = Some(Err(err_msg.clone()));
                    cv.notify_all();
                    return Err(ViewerError::LimitExceeded(err_msg));
                }

                guard.total_bytes = guard.total_bytes.saturating_add(actual_bytes);
                guard.entries.insert(
                    key.clone(),
                    CachedPeekEntry {
                        path: target_path.clone(),
                        display_name: display_name.to_string(),
                        archive_label: archive_label.to_string(),
                        bytes: actual_bytes,
                        encrypted_source,
                        nested_depth,
                        companions: companions.clone(),
                        refcount: 1,
                    },
                );
                guard.lru.push_back(key.clone());
                *lock.lock().unwrap_or_else(|p| p.into_inner()) = Some(Ok(()));
                cv.notify_all();
                Ok(PeekLease {
                    key,
                    path: target_path,
                    display_name: display_name.to_string(),
                    archive_label: archive_label.to_string(),
                    bytes: actual_bytes,
                    encrypted_source,
                    nested_depth,
                    companions,
                    cache: Arc::clone(&self.inner),
                    released: AtomicBool::new(false),
                })
            }
            Err(e) => {
                let _ = fs::remove_file(&target_path);
                *lock.lock().unwrap_or_else(|p| p.into_inner()) = Some(Err(e.to_string()));
                cv.notify_all();
                Err(e)
            }
        }
    }

    /// Remove unleased entries and delete this session's directory when no leases remain.
    pub fn cleanup_session(&self) {
        let mut guard = self.inner.state.lock().unwrap_or_else(|p| p.into_inner());
        evict_all_unleased_locked(&mut guard);
        if guard.entries.is_empty() {
            let _ = fs::remove_dir_all(&self.inner.session_dir);
        }
    }
}

fn touch_lru(lru: &mut VecDeque<PeekKey>, key: &PeekKey) {
    if let Some(pos) = lru.iter().position(|k| k == key) {
        lru.remove(pos);
    }
    lru.push_back(key.clone());
}

fn evict_for_need_locked(state: &mut PeekCacheState, needed: u64) {
    let budget = state.budget_bytes;
    let mut i = 0;
    while state
        .total_bytes
        .saturating_add(state.reserved_bytes)
        .saturating_add(needed)
        > budget
        && i < state.lru.len()
    {
        let key = state.lru[i].clone();
        let can_evict = state
            .entries
            .get(&key)
            .is_some_and(|e| e.refcount == 0);
        if can_evict {
            state.lru.remove(i);
            if let Some(entry) = state.entries.remove(&key) {
                remove_entry_files(&entry);
                state.total_bytes = state.total_bytes.saturating_sub(entry.bytes);
            }
        } else {
            i += 1;
        }
    }
}

fn evict_unleased_locked(state: &mut PeekCacheState) {
    evict_for_need_locked(state, 0);
}

fn evict_all_unleased_locked(state: &mut PeekCacheState) {
    let mut i = 0;
    while i < state.lru.len() {
        let key = state.lru[i].clone();
        let can_evict = state
            .entries
            .get(&key)
            .is_some_and(|e| e.refcount == 0);
        if can_evict {
            state.lru.remove(i);
            if let Some(entry) = state.entries.remove(&key) {
                remove_entry_files(&entry);
                state.total_bytes = state.total_bytes.saturating_sub(entry.bytes);
            }
        } else {
            i += 1;
        }
    }
}

fn remove_entry_files(entry: &CachedPeekEntry) {
    let _ = fs::remove_file(&entry.path);
    for c in &entry.companions {
        let _ = fs::remove_file(c);
    }
    if let Some(parent) = entry.path.parent() {
        if parent.file_name().and_then(|s| s.to_str()).is_some_and(|n| n.starts_with("comp_")) {
            let _ = fs::remove_dir_all(parent);
        }
    }
}

/// Default global peek root directory under `%TEMP%\ggu_viewer_archive_peek`.
pub fn default_peek_root_dir() -> PathBuf {
    std::env::temp_dir().join(PEEK_ROOT_DIR_NAME)
}

static GLOBAL_PEEK_CACHE: OnceLock<Mutex<Option<PeekCache>>> = OnceLock::new();

/// Access the process-wide session [`PeekCache`], initializing it lazily and opportunistically
/// sweeping positively identified abandoned prior sessions on first creation.
pub fn global_peek_cache() -> Result<PeekCache> {
    let lock = GLOBAL_PEEK_CACHE.get_or_init(|| Mutex::new(None));
    let mut guard = lock.lock().unwrap_or_else(|p| p.into_inner());
    if let Some(cache) = guard.as_ref() {
        return Ok(cache.clone());
    }
    let root = default_peek_root_dir();
    cleanup_stale_peek_sessions(&root);
    let cache = PeekCache::new_in(&root, PEEK_CACHE_MAX_BYTES)?;
    *guard = Some(cache.clone());
    Ok(cache)
}

/// Clean up the active process's peek session cache on clean application exit.
pub fn cleanup_peek_cache() {
    if let Some(lock) = GLOBAL_PEEK_CACHE.get() {
        let mut guard = lock.lock().unwrap_or_else(|p| p.into_inner());
        if let Some(cache) = guard.take() {
            cache.cleanup_session();
        }
    }
}

/// Release a [`PeekLease`] (convenience helper mirroring `lease.release()`).
pub fn release_peek_lease(lease: &PeekLease) {
    lease.release();
}

/// On startup, remove ONLY positively identified abandoned `ggu_viewer` archive peek session dirs
/// (must contain `.ggu_session_meta.json` with `"app": "ggu_viewer"`, `"kind":
/// "archive_peek_session"`, and a PID that is NOT our own and NOT currently alive).
pub fn cleanup_stale_peek_sessions(root: &Path) {
    let Ok(entries) = fs::read_dir(root) else {
        return;
    };
    let my_pid = std::process::id();
    for entry in entries.flatten() {
        let dir = entry.path();
        if !dir.is_dir() {
            continue;
        }
        let marker_path = dir.join(SESSION_MARKER_FILE);
        let Ok(raw) = fs::read_to_string(&marker_path) else {
            continue;
        };
        let Ok(val) = serde_json::from_str::<serde_json::Value>(&raw) else {
            continue;
        };
        let is_ours = val.get("app").and_then(|v| v.as_str()) == Some("ggu_viewer")
            && val.get("kind").and_then(|v| v.as_str()) == Some("archive_peek_session");
        if !is_ours {
            continue;
        }
        let Some(pid) = val.get("pid").and_then(|v| v.as_u64()).and_then(|v| u32::try_from(v).ok()) else {
            continue;
        };
        if pid == my_pid || is_process_alive(pid) {
            continue;
        }
        let _ = fs::remove_dir_all(&dir);
    }
}

#[cfg(windows)]
fn is_process_alive(pid: u32) -> bool {
    use std::os::windows::process::CommandExt;
    const CREATE_NO_WINDOW: u32 = 0x0800_0000;
    let filter = format!("PID eq {pid}");
    let out = std::process::Command::new("tasklist")
        .args(["/FI", &filter, "/NH", "/FO", "CSV"])
        .creation_flags(CREATE_NO_WINDOW)
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::null())
        .output();
    match out {
        Ok(o) => {
            let text = String::from_utf8_lossy(&o.stdout);
            text.contains(&format!("\"{pid}\""))
        }
        // Fail conservatively so we never delete a sibling live instance's cache!
        Err(_) => true,
    }
}

#[cfg(not(windows))]
fn is_process_alive(pid: u32) -> bool {
    PathBuf::from(format!("/proc/{pid}")).exists()
}

/// Safe archive-local relative companion resolver for multi-file assets (e.g., `.gltf` referencing
/// `.bin` + textures inside the same archive). Rejects absolute paths, URL schemes (`http://`,
/// `https://`, `data:`, `file://`), parent escapes outside the archive root, and Windows ADS.
pub fn resolve_archive_companion_path(base_entry_path: &str, raw_ref: &str) -> Result<String> {
    let trimmed = raw_ref.trim();
    if trimmed.is_empty() {
        return Err(ViewerError::UnsafeArchivePath("empty companion reference".into()));
    }
    let lower = trimmed.to_ascii_lowercase();
    if lower.contains("://") || lower.starts_with("data:") || lower.starts_with("file:") {
        return Err(ViewerError::UnsafeArchivePath(format!(
            "network/URI companion reference rejected: {trimmed}"
        )));
    }
    if trimmed.starts_with('/') || trimmed.starts_with('\\') {
        return Err(ViewerError::UnsafeArchivePath(format!(
            "absolute companion reference rejected: {trimmed}"
        )));
    }
    let base_dir = base_entry_path
        .replace('\\', "/")
        .rsplit_once('/')
        .map(|(d, _)| d.to_string())
        .unwrap_or_default();

    let mut stack: Vec<&str> = base_dir
        .split('/')
        .filter(|s| !s.is_empty())
        .collect();
    for seg in trimmed.split(['/', '\\']) {
        if seg.is_empty() || seg == "." {
            continue;
        }
        if seg == ".." {
            if stack.pop().is_none() {
                return Err(ViewerError::UnsafeArchivePath(format!(
                    "companion reference escapes archive root: {trimmed}"
                )));
            }
            continue;
        }
        stack.push(seg);
    }
    let joined = stack.join("/");
    let _ = sanitize_archive_rel_path(&joined)?;
    Ok(joined)
}

/// Write raw bytes atomically to a peek target path.
pub fn write_peek_file(target: &Path, data: &[u8]) -> Result<u64> {
    if let Some(parent) = target.parent() {
        fs::create_dir_all(parent)?;
    }
    let mut f = File::create(target)?;
    f.write_all(data)?;
    f.flush()?;
    Ok(data.len() as u64)
}
