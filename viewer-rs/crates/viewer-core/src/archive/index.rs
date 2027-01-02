use std::collections::{HashMap, VecDeque};
use std::sync::{Arc, Mutex};

use serde::{Deserialize, Serialize};

use crate::archive::safety::normalize_index_path;
use crate::sniff::{sniff_bytes, ContainerKind};

/// Sortable columns in the archive browser table.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Default, Serialize, Deserialize)]
pub enum ArchiveSortKey {
    #[default]
    Name,
    Size,
    Packed,
    Ratio,
    Modified,
    Method,
    Crc32,
}

/// Input entry descriptor produced by archive listing backends (`native.rs` / `sevenzip.rs`).
#[derive(Debug, Clone, Default)]
pub struct RawArchiveEntry {
    pub ordinal: usize,
    pub raw_path: String,
    pub is_dir: bool,
    pub uncompressed_size: Option<u64>,
    pub packed_size: Option<u64>,
    pub modified: Option<String>,
    pub modified_unix: Option<i64>,
    pub crc32: Option<u32>,
    pub method: Option<String>,
    pub encrypted: bool,
    pub is_link: bool,
    pub is_solid_shared: bool,
    pub unix_mode: Option<u32>,
    pub block_index: Option<u32>,
    pub header_bytes: Option<Vec<u8>>,
}

/// Materialized archive entry for inspector display, tests, and extraction selection.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ArchiveEntry {
    /// Entry ID inside [`ArchiveIndex`] (stable within that index snapshot).
    pub id: u32,
    /// Original ordinal inside the archive container (preserves duplicate paths cleanly).
    pub ordinal: usize,
    /// Normalized forward-slash path within the archive.
    pub path: String,
    /// Leaf filename (or directory name).
    pub name: String,
    /// Normalized parent directory (`""` for root entries).
    pub parent_dir: String,
    pub is_dir: bool,
    /// True if this folder row was synthesized as an implicit parent of nested members.
    pub is_synthetic_dir: bool,
    pub uncompressed_size: Option<u64>,
    /// Packed bytes (if `is_solid_shared` is true, individual bytes are shared across a solid block).
    pub packed_size: Option<u64>,
    pub modified: Option<String>,
    pub modified_unix: Option<i64>,
    pub crc32: Option<u32>,
    pub method: Option<String>,
    pub encrypted: bool,
    pub inferred_container: Option<ContainerKind>,
    pub is_link: bool,
    pub is_solid_shared: bool,
    pub is_unsafe_path: bool,
    pub unsafe_reason: Option<String>,
    pub block_index: Option<u32>,
}

impl ArchiveEntry {
    /// Savings ratio `0.0..=1.0` when both logical and packed sizes are known and non-solid.
    pub fn savings_ratio(&self) -> Option<f32> {
        if self.is_dir || self.is_solid_shared {
            return None;
        }
        let logical = self.uncompressed_size?;
        let packed = self.packed_size?;
        if logical == 0 {
            return None;
        }
        Some((1.0 - (packed as f64 / logical as f64)).clamp(-10.0, 1.0) as f32)
    }
}

/// Container category breakdown counts computed once when building [`ArchiveIndex`].
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct ContainerBreakdown {
    pub images: usize,
    pub video: usize,
    pub audio: usize,
    pub documents: usize,
    pub data_code: usize,
    pub model3d: usize,
    pub archives: usize,
    pub other: usize,
}

impl ContainerBreakdown {
    pub fn record(&mut self, kind: Option<ContainerKind>) {
        match kind {
            Some(ContainerKind::Image) => self.images += 1,
            Some(ContainerKind::Video) => self.video += 1,
            Some(ContainerKind::Audio) => self.audio += 1,
            Some(ContainerKind::Document) => self.documents += 1,
            Some(ContainerKind::DataCode) => self.data_code += 1,
            Some(ContainerKind::Model3D) => self.model3d += 1,
            Some(ContainerKind::Archive) => self.archives += 1,
            Some(ContainerKind::Font) | Some(ContainerKind::Photometric) | None => self.other += 1,
        }
    }
}

/// Precomputed summary statistics across an immutable [`ArchiveIndex`] snapshot.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct ArchiveStats {
    pub file_count: usize,
    pub folder_count: usize,
    pub total_logical_bytes: Option<u64>,
    pub total_packed_bytes: Option<u64>,
    pub is_solid: bool,
    pub encrypted_count: usize,
    pub unsafe_count: usize,
    pub link_count: usize,
    pub breakdown: ContainerBreakdown,
}

impl ArchiveStats {
    /// Savings ratio `0.0..=1.0` across totals when both logical and packed sizes are known.
    pub fn savings_ratio(&self) -> Option<f32> {
        let logical = self.total_logical_bytes?;
        let packed = self.total_packed_bytes?;
        if logical == 0 {
            return None;
        }
        Some((1.0 - (packed as f64 / logical as f64)).clamp(-10.0, 1.0) as f32)
    }
}

const FLAG_IS_DIR: u16 = 1 << 0;
const FLAG_ENCRYPTED: u16 = 1 << 1;
const FLAG_IS_LINK: u16 = 1 << 2;
const FLAG_IS_SOLID_SHARED: u16 = 1 << 3;
const FLAG_IS_UNSAFE: u16 = 1 << 4;
const FLAG_HAS_CRC: u16 = 1 << 5;
const FLAG_SYNTH_DIR: u16 = 1 << 6;
const FLAG_HAS_SIZE: u16 = 1 << 7;
const FLAG_HAS_PACKED: u16 = 1 << 8;
const FLAG_HAS_MOD_UNIX: u16 = 1 << 9;
const FLAG_HAS_BLOCK: u16 = 1 << 10;

/// Compact per-entry record (~64 bytes, ZERO per-entry heap allocations) allowing 100k entries
/// averaging 80 UTF-8 path bytes to stay around ~25 MiB (well under the 64 MiB target).
#[derive(Debug, Clone, Copy)]
struct CompactEntry {
    ordinal: u32,
    path_off: u32,
    path_len: u32,
    name_off: u32,
    parent_dir_id: u32,
    uncompressed_size: u64,
    packed_size: u64,
    modified_unix: i64,
    crc32: u32,
    block_index: u32,
    method_id: u16,
    modified_str_id: u32,
    unsafe_reason_id: u16,
    flags: u16,
    container_tag: u8,
}

impl CompactEntry {
    #[inline]
    fn is_dir(&self) -> bool {
        self.flags & FLAG_IS_DIR != 0
    }
    #[inline]
    fn has_size(&self) -> bool {
        self.flags & FLAG_HAS_SIZE != 0
    }
    #[inline]
    fn has_packed(&self) -> bool {
        self.flags & FLAG_HAS_PACKED != 0
    }
    #[inline]
    fn has_mod_unix(&self) -> bool {
        self.flags & FLAG_HAS_MOD_UNIX != 0
    }
    #[inline]
    fn has_crc(&self) -> bool {
        self.flags & FLAG_HAS_CRC != 0
    }
    #[inline]
    fn is_solid_shared(&self) -> bool {
        self.flags & FLAG_IS_SOLID_SHARED != 0
    }
}

#[derive(Debug, Clone)]
struct DirNode {
    path_off: u32,
    path_len: u32,
    child_start: u32,
    child_len: u32,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
struct OrderCacheKey {
    /// `u32::MAX` denotes flat view across all entries; otherwise a `dir_id`.
    scope: u32,
    sort_key: ArchiveSortKey,
    ascending: bool,
}

const ORDER_CACHE_MAX_ENTRIES: usize = 16;

struct OrderLruCache {
    map: HashMap<OrderCacheKey, Arc<[u32]>>,
    order: VecDeque<OrderCacheKey>,
}

impl OrderLruCache {
    fn new() -> Self {
        Self {
            map: HashMap::new(),
            order: VecDeque::new(),
        }
    }

    fn get(&mut self, key: &OrderCacheKey) -> Option<Arc<[u32]>> {
        let val = self.map.get(key).cloned()?;
        if let Some(pos) = self.order.iter().position(|k| k == key) {
            self.order.remove(pos);
        }
        self.order.push_back(*key);
        Some(val)
    }

    fn insert(&mut self, key: OrderCacheKey, val: Arc<[u32]>) {
        if self.map.contains_key(&key) {
            if let Some(pos) = self.order.iter().position(|k| k == &key) {
                self.order.remove(pos);
            }
        } else if self.map.len() >= ORDER_CACHE_MAX_ENTRIES {
            if let Some(evicted) = self.order.pop_front() {
                self.map.remove(&evicted);
            }
        }
        self.order.push_back(key);
        self.map.insert(key, val);
    }
}

/// Immutable, memory-compact archive directory index with precomputed lowercase search keys,
/// synthesized implicit parent folders, duplicate-path preservation by ordinal, honest solid-block
/// totals, and bounded LRU sort caching (`p95 <= 25 ms` on 100k entries).
pub struct ArchiveIndex {
    paths_blob: String,
    search_blob: String,
    search_spans: Vec<(u32, u32)>,
    entries: Vec<CompactEntry>,
    dirs: Vec<DirNode>,
    dir_lookup: HashMap<String, u32>,
    dir_children: Vec<u32>,
    methods: Vec<String>,
    modified_strings: Vec<String>,
    unsafe_reasons: Vec<String>,
    stats: ArchiveStats,
    order_cache: Mutex<OrderLruCache>,
}

impl std::fmt::Debug for ArchiveIndex {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("ArchiveIndex")
            .field("entries", &self.entries.len())
            .field("dirs", &self.dirs.len())
            .field("files", &self.stats.file_count)
            .field("folders", &self.stats.folder_count)
            .finish()
    }
}

impl ArchiveIndex {
    /// Build an immutable `ArchiveIndex` from raw backend entries.
    ///
    /// - `explicit_total_packed`: when provided (e.g., sum of 7z solid block `pack_sizes`), used
    ///   instead of summing per-entry `packed_size` so solid blocks are never double-counted!
    /// - `is_solid`: marks archive as solid-compressed.
    pub fn build(
        raw_entries: Vec<RawArchiveEntry>,
        is_solid: bool,
        explicit_total_packed: Option<u64>,
    ) -> Self {
        let cap = raw_entries.len();
        let mut paths_blob = String::with_capacity(cap.saturating_mul(32));
        let mut search_blob = String::with_capacity(cap.saturating_mul(32));
        let mut search_spans: Vec<(u32, u32)> = Vec::with_capacity(cap);
        let mut entries: Vec<CompactEntry> = Vec::with_capacity(cap);
        let mut dirs: Vec<DirNode> = vec![DirNode {
            path_off: 0,
            path_len: 0,
            child_start: 0,
            child_len: 0,
        }];
        let mut dir_lookup: HashMap<String, u32> = HashMap::new();
        dir_lookup.insert(String::new(), 0);

        let mut methods: Vec<String> = vec![String::new()];
        let mut method_map: HashMap<String, u16> = HashMap::new();
        let mut modified_strings: Vec<String> = vec![String::new()];
        let mut modified_map: HashMap<String, u32> = HashMap::new();
        let mut unsafe_reasons: Vec<String> = vec![String::new()];
        let mut unsafe_map: HashMap<String, u16> = HashMap::new();

        // Track explicit directory entries already inserted so synthesized parents are emitted once.
        let mut explicit_dir_ids: HashMap<String, u32> = HashMap::new();
        let mut stats = ArchiveStats {
            is_solid,
            ..Default::default()
        };
        let mut logical_sum = 0u64;
        let mut logical_any = false;
        let mut logical_overflow = false;
        let mut packed_sum = 0u64;
        let mut packed_any = false;
        let mut packed_overflow = false;
        let mut seen_solid_blocks: HashMap<u32, u64> = HashMap::new();

        let ensure_dir_chain = |dir_path: &str,
                                paths_blob: &mut String,
                                search_blob: &mut String,
                                search_spans: &mut Vec<(u32, u32)>,
                                entries: &mut Vec<CompactEntry>,
                                dirs: &mut Vec<DirNode>,
                                dir_lookup: &mut HashMap<String, u32>,
                                explicit_dir_ids: &mut HashMap<String, u32>,
                                stats: &mut ArchiveStats|
         -> u32 {
            if dir_path.is_empty() {
                return 0;
            }
            if let Some(&id) = dir_lookup.get(dir_path) {
                return id;
            }
            let mut parent_id = 0u32;
            let mut acc = String::new();
            for seg in dir_path.split('/') {
                if seg.is_empty() {
                    continue;
                }
                if !acc.is_empty() {
                    acc.push('/');
                }
                acc.push_str(seg);
                if let Some(&existing) = dir_lookup.get(&acc) {
                    parent_id = existing;
                    continue;
                }
                let p_off = push_blob(paths_blob, &acc);
                let new_dir_id = dirs.len() as u32;
                dirs.push(DirNode {
                    path_off: p_off.0,
                    path_len: p_off.1,
                    child_start: 0,
                    child_len: 0,
                });
                dir_lookup.insert(acc.clone(), new_dir_id);

                // Synthesize one implicit folder entry for this directory if not already present.
                if !explicit_dir_ids.contains_key(&acc) {
                    let s_off = push_lower_blob(search_blob, &acc);
                    let name_off = acc.len() - seg.len();
                    let entry_id = entries.len() as u32;
                    entries.push(CompactEntry {
                        ordinal: u32::MAX,
                        path_off: p_off.0,
                        path_len: p_off.1,
                        name_off: name_off as u32,
                        parent_dir_id: parent_id,
                        uncompressed_size: 0,
                        packed_size: 0,
                        modified_unix: i64::MIN,
                        crc32: 0,
                        block_index: u32::MAX,
                        method_id: 0,
                        modified_str_id: 0,
                        unsafe_reason_id: 0,
                        flags: FLAG_IS_DIR | FLAG_SYNTH_DIR,
                        container_tag: 0,
                    });
                    search_spans.push(s_off);
                    explicit_dir_ids.insert(acc.clone(), entry_id);
                    stats.folder_count += 1;
                }
                parent_id = new_dir_id;
            }
            parent_id
        };

        for raw in raw_entries {
            let (norm_path, unsafe_reason) = normalize_index_path(&raw.raw_path, raw.is_dir);
            if raw.is_dir && norm_path.is_empty() {
                continue;
            }
            let (parent_str, name_str) = split_parent_name(&norm_path);
            let parent_dir_id = ensure_dir_chain(
                parent_str,
                &mut paths_blob,
                &mut search_blob,
                &mut search_spans,
                &mut entries,
                &mut dirs,
                &mut dir_lookup,
                &mut explicit_dir_ids,
                &mut stats,
            );

            // If this is an explicit directory whose implicit parent was already synthesized,
            // upgrade that entry in-place instead of creating a duplicate folder row.
            if raw.is_dir {
                if let Some(&existing_entry_id) = explicit_dir_ids.get(&norm_path) {
                    let e = &mut entries[existing_entry_id as usize];
                    if e.flags & FLAG_SYNTH_DIR != 0 {
                        e.flags &= !FLAG_SYNTH_DIR;
                        e.ordinal = raw.ordinal as u32;
                        if let Some(m) = raw.method.as_deref() {
                            e.method_id = intern_u16(&mut methods, &mut method_map, m);
                        }
                        if let Some(ms) = raw.modified.as_deref() {
                            e.modified_str_id =
                                intern_u32(&mut modified_strings, &mut modified_map, ms);
                        }
                        if let Some(mu) = raw.modified_unix {
                            e.modified_unix = mu;
                            e.flags |= FLAG_HAS_MOD_UNIX;
                        }
                        if raw.encrypted {
                            e.flags |= FLAG_ENCRYPTED;
                            stats.encrypted_count += 1;
                        }
                        if raw.is_link {
                            e.flags |= FLAG_IS_LINK;
                            stats.link_count += 1;
                        }
                        if let Some(reason) = unsafe_reason {
                            e.flags |= FLAG_IS_UNSAFE;
                            e.unsafe_reason_id =
                                intern_u16(&mut unsafe_reasons, &mut unsafe_map, &reason);
                            stats.unsafe_count += 1;
                        }
                        continue;
                    }
                }
            }

            let p_span = push_blob(&mut paths_blob, &norm_path);
            let s_span = push_lower_blob(&mut search_blob, &norm_path);
            let name_off = norm_path.len().saturating_sub(name_str.len()) as u32;

            if raw.is_dir && !dir_lookup.contains_key(&norm_path) {
                let id = dirs.len() as u32;
                dirs.push(DirNode {
                    path_off: p_span.0,
                    path_len: p_span.1,
                    child_start: 0,
                    child_len: 0,
                });
                dir_lookup.insert(norm_path.clone(), id);
            }

            let mut flags = 0u16;
            if raw.is_dir {
                flags |= FLAG_IS_DIR;
            }
            if raw.encrypted {
                flags |= FLAG_ENCRYPTED;
                stats.encrypted_count += 1;
            }
            if raw.is_link {
                flags |= FLAG_IS_LINK;
                stats.link_count += 1;
            }
            if raw.is_solid_shared {
                flags |= FLAG_IS_SOLID_SHARED;
            }
            let unsafe_reason_id = if let Some(reason) = unsafe_reason {
                flags |= FLAG_IS_UNSAFE;
                stats.unsafe_count += 1;
                intern_u16(&mut unsafe_reasons, &mut unsafe_map, &reason)
            } else {
                0
            };
            let uncompressed_size = match raw.uncompressed_size {
                Some(sz) => {
                    flags |= FLAG_HAS_SIZE;
                    sz
                }
                None => 0,
            };
            let packed_size = match raw.packed_size {
                Some(sz) => {
                    flags |= FLAG_HAS_PACKED;
                    sz
                }
                None => 0,
            };
            let modified_unix = match raw.modified_unix {
                Some(ts) => {
                    flags |= FLAG_HAS_MOD_UNIX;
                    ts
                }
                None => i64::MIN,
            };
            let crc32 = match raw.crc32 {
                Some(c) => {
                    flags |= FLAG_HAS_CRC;
                    c
                }
                None => 0,
            };
            let block_index = match raw.block_index {
                Some(b) => {
                    flags |= FLAG_HAS_BLOCK;
                    b
                }
                None => u32::MAX,
            };
            let method_id = raw
                .method
                .as_deref()
                .map(|m| intern_u16(&mut methods, &mut method_map, m))
                .unwrap_or(0);
            let modified_str_id = raw
                .modified
                .as_deref()
                .map(|ms| intern_u32(&mut modified_strings, &mut modified_map, ms))
                .unwrap_or(0);

            let container_tag = if raw.is_dir {
                0
            } else {
                let kind = infer_entry_container(name_str, raw.header_bytes.as_deref());
                stats.breakdown.record(kind);
                encode_container(kind)
            };

            let entry_id = entries.len() as u32;
            entries.push(CompactEntry {
                ordinal: raw.ordinal as u32,
                path_off: p_span.0,
                path_len: p_span.1,
                name_off,
                parent_dir_id,
                uncompressed_size,
                packed_size,
                modified_unix,
                crc32,
                block_index,
                method_id,
                modified_str_id,
                unsafe_reason_id,
                flags,
                container_tag,
            });
            search_spans.push(s_span);

            if raw.is_dir {
                explicit_dir_ids.entry(norm_path).or_insert(entry_id);
                stats.folder_count += 1;
            } else {
                stats.file_count += 1;
                if let Some(sz) = raw.uncompressed_size {
                    logical_any = true;
                    match logical_sum.checked_add(sz) {
                        Some(v) => logical_sum = v,
                        None => logical_overflow = true,
                    }
                }
                if explicit_total_packed.is_none() {
                    if let Some(pk) = raw.packed_size {
                        if raw.is_solid_shared {
                            if let Some(bi) = raw.block_index {
                                seen_solid_blocks.entry(bi).or_insert(pk);
                            }
                        } else {
                            packed_any = true;
                            match packed_sum.checked_add(pk) {
                                Some(v) => packed_sum = v,
                                None => packed_overflow = true,
                            }
                        }
                    }
                }
            }
        }

        stats.total_logical_bytes = if logical_any && !logical_overflow {
            Some(logical_sum)
        } else {
            None
        };
        if let Some(explicit_pk) = explicit_total_packed {
            stats.total_packed_bytes = Some(explicit_pk);
        } else {
            for pk in seen_solid_blocks.into_values() {
                packed_any = true;
                match packed_sum.checked_add(pk) {
                    Some(v) => packed_sum = v,
                    None => packed_overflow = true,
                }
            }
            stats.total_packed_bytes = if packed_any && !packed_overflow {
                Some(packed_sum)
            } else {
                None
            };
        }

        // Build contiguous CSR children array for O(1) folder lookups.
        let mut counts = vec![0u32; dirs.len()];
        for e in &entries {
            if let Some(c) = counts.get_mut(e.parent_dir_id as usize) {
                *c += 1;
            }
        }
        let mut offset = 0u32;
        for (i, d) in dirs.iter_mut().enumerate() {
            d.child_start = offset;
            d.child_len = counts[i];
            offset = offset.saturating_add(counts[i]);
        }
        let mut write_pos: Vec<u32> = dirs.iter().map(|d| d.child_start).collect();
        let mut dir_children = vec![0u32; offset as usize];
        for (entry_id, e) in entries.iter().enumerate() {
            if let Some(pos) = write_pos.get_mut(e.parent_dir_id as usize) {
                dir_children[*pos as usize] = entry_id as u32;
                *pos += 1;
            }
        }

        Self {
            paths_blob,
            search_blob,
            search_spans,
            entries,
            dirs,
            dir_lookup,
            dir_children,
            methods,
            modified_strings,
            unsafe_reasons,
            stats,
            order_cache: Mutex::new(OrderLruCache::new()),
        }
    }

    pub fn len(&self) -> usize {
        self.entries.len()
    }

    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }

    pub fn stats(&self) -> &ArchiveStats {
        &self.stats
    }

    /// Approximate heap memory consumed by this index in bytes (for telemetry & budget tests).
    pub fn estimated_bytes(&self) -> usize {
        self.paths_blob.capacity()
            + self.search_blob.capacity()
            + self.search_spans.capacity() * std::mem::size_of::<(u32, u32)>()
            + self.entries.capacity() * std::mem::size_of::<CompactEntry>()
            + self.dirs.capacity() * std::mem::size_of::<DirNode>()
            + self.dir_children.capacity() * std::mem::size_of::<u32>()
            + self.methods.iter().map(|s| s.capacity() + 24).sum::<usize>()
            + self
                .modified_strings
                .iter()
                .map(|s| s.capacity() + 24)
                .sum::<usize>()
            + self
                .unsafe_reasons
                .iter()
                .map(|s| s.capacity() + 24)
                .sum::<usize>()
            + self
                .dir_lookup
                .keys()
                .map(|k| k.capacity() + 32)
                .sum::<usize>()
    }

    /// Zero-alloc slice helpers for virtualized table row rendering.
    #[inline]
    pub fn path_of(&self, id: u32) -> &str {
        let e = &self.entries[id as usize];
        let start = e.path_off as usize;
        &self.paths_blob[start..start + e.path_len as usize]
    }

    #[inline]
    pub fn name_of(&self, id: u32) -> &str {
        let e = &self.entries[id as usize];
        let start = (e.path_off + e.name_off) as usize;
        let end = (e.path_off + e.path_len) as usize;
        &self.paths_blob[start..end]
    }

    #[inline]
    pub fn parent_dir_of(&self, id: u32) -> &str {
        let pid = self.entries[id as usize].parent_dir_id as usize;
        let d = &self.dirs[pid];
        let start = d.path_off as usize;
        &self.paths_blob[start..start + d.path_len as usize]
    }

    #[inline]
    pub fn is_dir(&self, id: u32) -> bool {
        self.entries[id as usize].is_dir()
    }

    #[inline]
    pub fn is_encrypted(&self, id: u32) -> bool {
        self.entries[id as usize].flags & FLAG_ENCRYPTED != 0
    }

    #[inline]
    pub fn is_link(&self, id: u32) -> bool {
        self.entries[id as usize].flags & FLAG_IS_LINK != 0
    }

    #[inline]
    pub fn is_unsafe(&self, id: u32) -> bool {
        self.entries[id as usize].flags & FLAG_IS_UNSAFE != 0
    }

    #[inline]
    pub fn size_of(&self, id: u32) -> Option<u64> {
        let e = &self.entries[id as usize];
        e.has_size().then_some(e.uncompressed_size)
    }

    #[inline]
    pub fn packed_of(&self, id: u32) -> Option<u64> {
        let e = &self.entries[id as usize];
        e.has_packed().then_some(e.packed_size)
    }

    #[inline]
    pub fn modified_of(&self, id: u32) -> Option<&str> {
        let mid = self.entries[id as usize].modified_str_id as usize;
        (mid != 0).then(|| self.modified_strings[mid].as_str())
    }

    #[inline]
    pub fn method_of(&self, id: u32) -> Option<&str> {
        let mid = self.entries[id as usize].method_id as usize;
        (mid != 0).then(|| self.methods[mid].as_str())
    }

    #[inline]
    pub fn crc32_of(&self, id: u32) -> Option<u32> {
        let e = &self.entries[id as usize];
        e.has_crc().then_some(e.crc32)
    }

    #[inline]
    pub fn container_of(&self, id: u32) -> Option<ContainerKind> {
        decode_container(self.entries[id as usize].container_tag)
    }

    #[inline]
    pub fn ordinal_of(&self, id: u32) -> usize {
        self.entries[id as usize].ordinal as usize
    }

    /// Materialize a full [`ArchiveEntry`] for inspector/extraction/tests.
    pub fn get_entry(&self, id: u32) -> Option<ArchiveEntry> {
        let e = self.entries.get(id as usize)?;
        let path = self.path_of(id).to_string();
        let name = self.name_of(id).to_string();
        let parent_dir = self.parent_dir_of(id).to_string();
        Some(ArchiveEntry {
            id,
            ordinal: e.ordinal as usize,
            path,
            name,
            parent_dir,
            is_dir: e.is_dir(),
            is_synthetic_dir: e.flags & FLAG_SYNTH_DIR != 0,
            uncompressed_size: e.has_size().then_some(e.uncompressed_size),
            packed_size: e.has_packed().then_some(e.packed_size),
            modified: (e.modified_str_id != 0)
                .then(|| self.modified_strings[e.modified_str_id as usize].clone()),
            modified_unix: e.has_mod_unix().then_some(e.modified_unix),
            crc32: e.has_crc().then_some(e.crc32),
            method: (e.method_id != 0).then(|| self.methods[e.method_id as usize].clone()),
            encrypted: e.flags & FLAG_ENCRYPTED != 0,
            inferred_container: decode_container(e.container_tag),
            is_link: e.flags & FLAG_IS_LINK != 0,
            is_solid_shared: e.is_solid_shared(),
            is_unsafe_path: e.flags & FLAG_IS_UNSAFE != 0,
            unsafe_reason: (e.unsafe_reason_id != 0)
                .then(|| self.unsafe_reasons[e.unsafe_reason_id as usize].clone()),
            block_index: (e.flags & FLAG_HAS_BLOCK != 0).then_some(e.block_index),
        })
    }

    /// Look up all entry IDs residing strictly inside `folder_path` (normalized, `""` for root).
    pub fn list_folder_ids(&self, folder_path: &str) -> &[u32] {
        let key = folder_path.trim_matches('/');
        let Some(&dir_id) = self.dir_lookup.get(key) else {
            return &[];
        };
        let d = &self.dirs[dir_id as usize];
        let start = d.child_start as usize;
        &self.dir_children[start..start + d.child_len as usize]
    }

    /// Return entry IDs for all non-directory files under `folder_prefix` (or entire archive if `""`).
    pub fn collect_file_ids_under(&self, folder_prefix: &str) -> Vec<u32> {
        let prefix = folder_prefix.trim_matches('/');
        let mut out = Vec::new();
        for (idx, e) in self.entries.iter().enumerate() {
            if e.is_dir() {
                continue;
            }
            if prefix.is_empty() {
                out.push(idx as u32);
                continue;
            }
            let p = self.path_of(idx as u32);
            if p.starts_with(prefix) && p.as_bytes().get(prefix.len()) == Some(&b'/') {
                out.push(idx as u32);
            }
        }
        out
    }

    /// Filter (case-insensitive substring over precomputed lowercase keys) and deterministically
    /// sort entries (folders-first, stable ordinal tie-break), using a bounded LRU cache of sorted
    /// ID vectors per `(scope, sort_key, ascending)`.
    pub fn filter_and_sort(
        &self,
        folder_path: &str,
        flat: bool,
        query: &str,
        sort_key: ArchiveSortKey,
        ascending: bool,
    ) -> Arc<[u32]> {
        let norm_folder = folder_path.trim_matches('/');
        let scope = if flat {
            u32::MAX
        } else {
            match self.dir_lookup.get(norm_folder) {
                Some(&id) => id,
                None => return Arc::from([] as [u32; 0]),
            }
        };
        let cache_key = OrderCacheKey {
            scope,
            sort_key,
            ascending,
        };
        let sorted_all = {
            let mut guard = self.order_cache.lock().unwrap_or_else(|p| p.into_inner());
            if let Some(hit) = guard.get(&cache_key) {
                hit
            } else {
                let mut ids: Vec<u32> = if flat {
                    (0..self.entries.len() as u32).collect()
                } else {
                    let d = &self.dirs[scope as usize];
                    let start = d.child_start as usize;
                    self.dir_children[start..start + d.child_len as usize].to_vec()
                };
                ids.sort_unstable_by(|&a, &b| self.compare_entries(a, b, sort_key, ascending));
                let arc: Arc<[u32]> = Arc::from(ids.into_boxed_slice());
                guard.insert(cache_key, Arc::clone(&arc));
                arc
            }
        };

        let q = query.trim().to_ascii_lowercase();
        if q.is_empty() {
            return sorted_all;
        }
        let qb = q.as_bytes();
        let filtered: Vec<u32> = sorted_all
            .iter()
            .copied()
            .filter(|&id| {
                let (off, len) = self.search_spans[id as usize];
                let hay = &self.search_blob.as_bytes()[off as usize..(off + len) as usize];
                contains_bytes(hay, qb)
            })
            .collect();
        Arc::from(filtered.into_boxed_slice())
    }

    fn compare_entries(
        &self,
        a: u32,
        b: u32,
        key: ArchiveSortKey,
        ascending: bool,
    ) -> std::cmp::Ordering {
        let ea = &self.entries[a as usize];
        let eb = &self.entries[b as usize];

        // Folders always come first regardless of ascending/descending direction.
        match (ea.is_dir(), eb.is_dir()) {
            (true, false) => return std::cmp::Ordering::Less,
            (false, true) => return std::cmp::Ordering::Greater,
            _ => {}
        }

        let primary = match key {
            ArchiveSortKey::Name => self.compare_name_lower(a, b),
            ArchiveSortKey::Size => {
                cmp_opt_u64(ea.has_size().then_some(ea.uncompressed_size), eb.has_size().then_some(eb.uncompressed_size))
            }
            ArchiveSortKey::Packed => {
                cmp_opt_u64(ea.has_packed().then_some(ea.packed_size), eb.has_packed().then_some(eb.packed_size))
            }
            ArchiveSortKey::Ratio => {
                let ra = entry_ratio_key(ea);
                let rb = entry_ratio_key(eb);
                match (ra, rb) {
                    (Some(x), Some(y)) => x.total_cmp(&y),
                    (Some(_), None) => std::cmp::Ordering::Less,
                    (None, Some(_)) => std::cmp::Ordering::Greater,
                    (None, None) => std::cmp::Ordering::Equal,
                }
            }
            ArchiveSortKey::Modified => {
                let ma = ea.has_mod_unix().then_some(ea.modified_unix);
                let mb = eb.has_mod_unix().then_some(eb.modified_unix);
                match (ma, mb) {
                    (Some(x), Some(y)) => x.cmp(&y),
                    (Some(_), None) => std::cmp::Ordering::Less,
                    (None, Some(_)) => std::cmp::Ordering::Greater,
                    (None, None) => self.modified_strings[ea.modified_str_id as usize]
                        .cmp(&self.modified_strings[eb.modified_str_id as usize]),
                }
            }
            ArchiveSortKey::Method => {
                self.methods[ea.method_id as usize].cmp(&self.methods[eb.method_id as usize])
            }
            ArchiveSortKey::Crc32 => match (ea.has_crc(), eb.has_crc()) {
                (true, true) => ea.crc32.cmp(&eb.crc32),
                (true, false) => std::cmp::Ordering::Less,
                (false, true) => std::cmp::Ordering::Greater,
                (false, false) => std::cmp::Ordering::Equal,
            },
        };

        let ordered = if ascending {
            primary
        } else {
            primary.reverse()
        };
        ordered
            .then_with(|| self.compare_name_lower(a, b))
            .then_with(|| self.path_of(a).cmp(self.path_of(b)))
            .then_with(|| ea.ordinal.cmp(&eb.ordinal))
    }

    fn compare_name_lower(&self, a: u32, b: u32) -> std::cmp::Ordering {
        let ea = &self.entries[a as usize];
        let eb = &self.entries[b as usize];
        let (sa, la) = self.search_spans[a as usize];
        let (sb, lb) = self.search_spans[b as usize];
        let na_start = (sa + ea.name_off).min(sa + la) as usize;
        let nb_start = (sb + eb.name_off).min(sb + lb) as usize;
        let na = &self.search_blob.as_bytes()[na_start..(sa + la) as usize];
        let nb = &self.search_blob.as_bytes()[nb_start..(sb + lb) as usize];
        na.cmp(nb)
    }

    /// Look up the entry ID matching an exact archive-relative path (first match if duplicates).
    pub fn find_entry_by_path(&self, rel_path: &str) -> Option<u32> {
        let target = rel_path.trim_matches('/').replace('\\', "/");
        for (idx, _e) in self.entries.iter().enumerate() {
            if self.path_of(idx as u32) == target {
                return Some(idx as u32);
            }
        }
        None
    }

    /// Resolve an entry ID from a raw member ordinal.
    pub fn find_by_ordinal(&self, ordinal: usize) -> Option<u32> {
        let target = ordinal as u32;
        self.entries
            .iter()
            .position(|e| e.ordinal == target)
            .map(|i| i as u32)
    }

    /// Find immediate child folder ID if `folder_path` exists.
    pub fn has_folder(&self, folder_path: &str) -> bool {
        self.dir_lookup.contains_key(folder_path.trim_matches('/'))
    }
}

fn push_blob(blob: &mut String, s: &str) -> (u32, u32) {
    let start = blob.len() as u32;
    blob.push_str(s);
    (start, s.len() as u32)
}

fn push_lower_blob(blob: &mut String, s: &str) -> (u32, u32) {
    let start = blob.len() as u32;
    if s.is_ascii() {
        blob.push_str(s);
        // SAFETY: ASCII lowercase preserves UTF-8 validity and byte length.
        let tail = unsafe { blob.as_bytes_mut() };
        tail[start as usize..].make_ascii_lowercase();
    } else {
        for ch in s.chars() {
            for lc in ch.to_lowercase() {
                blob.push(lc);
            }
        }
    }
    let len = blob.len() as u32 - start;
    (start, len)
}

fn intern_u16(pool: &mut Vec<String>, map: &mut HashMap<String, u16>, val: &str) -> u16 {
    if val.is_empty() {
        return 0;
    }
    if let Some(&id) = map.get(val) {
        return id;
    }
    if pool.len() >= u16::MAX as usize {
        return 0;
    }
    let id = pool.len() as u16;
    pool.push(val.to_string());
    map.insert(val.to_string(), id);
    id
}

fn intern_u32(pool: &mut Vec<String>, map: &mut HashMap<String, u32>, val: &str) -> u32 {
    if val.is_empty() {
        return 0;
    }
    if let Some(&id) = map.get(val) {
        return id;
    }
    let id = pool.len() as u32;
    pool.push(val.to_string());
    map.insert(val.to_string(), id);
    id
}

fn split_parent_name(norm_path: &str) -> (&str, &str) {
    match norm_path.rfind('/') {
        Some(idx) => (&norm_path[..idx], &norm_path[idx + 1..]),
        None => ("", norm_path),
    }
}

fn cmp_opt_u64(a: Option<u64>, b: Option<u64>) -> std::cmp::Ordering {
    match (a, b) {
        (Some(x), Some(y)) => x.cmp(&y),
        (Some(_), None) => std::cmp::Ordering::Less,
        (None, Some(_)) => std::cmp::Ordering::Greater,
        (None, None) => std::cmp::Ordering::Equal,
    }
}

fn entry_ratio_key(e: &CompactEntry) -> Option<f32> {
    if e.is_dir() || e.is_solid_shared() || !e.has_size() || !e.has_packed() {
        return None;
    }
    if e.uncompressed_size == 0 {
        return None;
    }
    Some((1.0 - (e.packed_size as f64 / e.uncompressed_size as f64)) as f32)
}

#[inline]
fn contains_bytes(haystack: &[u8], needle: &[u8]) -> bool {
    if needle.is_empty() {
        return true;
    }
    if needle.len() > haystack.len() {
        return false;
    }
    let first = needle[0];
    let limit = haystack.len() - needle.len();
    let mut i = 0;
    while i <= limit {
        if haystack[i] == first && &haystack[i..i + needle.len()] == needle {
            return true;
        }
        i += 1;
    }
    false
}

fn infer_entry_container(name: &str, header_bytes: Option<&[u8]>) -> Option<ContainerKind> {
    let bytes = header_bytes.unwrap_or(&[]);
    let res = sniff_bytes(bytes, Some(std::path::Path::new(name)));
    if res.container_kind != ContainerKind::Image
        || res.format != crate::sniff::ImageFormat::Unknown
    {
        return Some(res.container_kind);
    }
    None
}

fn encode_container(kind: Option<ContainerKind>) -> u8 {
    match kind {
        None => 0,
        Some(ContainerKind::Image) => 1,
        Some(ContainerKind::Video) => 2,
        Some(ContainerKind::Audio) => 3,
        Some(ContainerKind::Document) => 4,
        Some(ContainerKind::DataCode) => 5,
        Some(ContainerKind::Model3D) => 6,
        Some(ContainerKind::Archive) => 7,
        Some(ContainerKind::Font) => 8,
        Some(ContainerKind::Photometric) => 9,
    }
}

fn decode_container(tag: u8) -> Option<ContainerKind> {
    match tag {
        1 => Some(ContainerKind::Image),
        2 => Some(ContainerKind::Video),
        3 => Some(ContainerKind::Audio),
        4 => Some(ContainerKind::Document),
        5 => Some(ContainerKind::DataCode),
        6 => Some(ContainerKind::Model3D),
        7 => Some(ContainerKind::Archive),
        8 => Some(ContainerKind::Font),
        9 => Some(ContainerKind::Photometric),
        _ => None,
    }
}
