use std::collections::{HashMap, HashSet};
use std::fs::{self, File, OpenOptions};
use std::io::{Read, Write};
use std::path::{Component, Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

use crate::error::{Result, ViewerError};

/// Default max size for peeking a single archive member (128 MiB).
pub const PEEK_MAX_BYTES: u64 = 128 * 1024 * 1024;
/// Default max total size for the per-session Peek disk cache (256 MiB).
pub const PEEK_CACHE_MAX_BYTES: u64 = 256 * 1024 * 1024;
/// Default max total extracted bytes for a single extraction job (4 GiB).
pub const EXTRACT_MAX_TOTAL_BYTES: u64 = 4 * 1024 * 1024 * 1024;
/// Default maximum nested archive depth (e.g., archive inside archive).
pub const MAX_NESTED_DEPTH: u8 = 3;

static TEMP_COUNTER: AtomicU64 = AtomicU64::new(1);

/// Injectable safety limits for peek and extraction operations.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ArchiveLimits {
    pub peek_max_bytes: u64,
    pub peek_cache_max_bytes: u64,
    pub extract_max_total_bytes: u64,
    pub max_nested_depth: u8,
    pub max_entries: usize,
}

impl Default for ArchiveLimits {
    fn default() -> Self {
        Self {
            peek_max_bytes: PEEK_MAX_BYTES,
            peek_cache_max_bytes: PEEK_CACHE_MAX_BYTES,
            extract_max_total_bytes: EXTRACT_MAX_TOTAL_BYTES,
            max_nested_depth: MAX_NESTED_DEPTH,
            max_entries: 1_000_000,
        }
    }
}

/// Snapshot of an archive source file's revision metadata so stale handles or replaced files are
/// caught before offset-based reads, peeks, or extractions.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub struct SourceFingerprint {
    pub size: u64,
    pub modified_nanos: Option<u128>,
    pub file_time_id: Option<(u64, u64)>,
}

impl SourceFingerprint {
    /// Capture the current on-disk fingerprint of `path` and immediately drop the metadata handle.
    pub fn capture(path: &Path) -> Result<Self> {
        let meta = fs::metadata(path)
            .map_err(|e| ViewerError::SourceChanged(format!("{}: {e}", path.display())))?;
        if !meta.is_file() {
            return Err(ViewerError::SourceChanged(format!(
                "source is no longer a regular file: {}",
                path.display()
            )));
        }
        Ok(Self::from_metadata(&meta))
    }

    pub fn from_metadata(meta: &fs::Metadata) -> Self {
        let modified_nanos = meta
            .modified()
            .ok()
            .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
            .map(|d| d.as_nanos());
        #[cfg(windows)]
        let file_time_id = {
            use std::os::windows::fs::MetadataExt;
            Some((meta.creation_time(), meta.last_write_time()))
        };
        #[cfg(not(windows))]
        let file_time_id = None;
        Self {
            size: meta.len(),
            modified_nanos,
            file_time_id,
        }
    }

    /// Return `Err(ViewerError::SourceChanged)` if `path` has been deleted, replaced, or modified.
    pub fn verify(&self, path: &Path) -> Result<()> {
        let current = Self::capture(path)?;
        if current != *self {
            return Err(ViewerError::SourceChanged(format!(
                "source file changed on disk: {}",
                path.display()
            )));
        }
        Ok(())
    }

    /// Compute a stable 64-bit hash key component for cache keying.
    pub fn cache_tag(&self) -> u64 {
        use std::hash::{Hash, Hasher};
        let mut h = std::collections::hash_map::DefaultHasher::new();
        self.hash(&mut h);
        h.finish()
    }
}

/// Returns `true` if `name` is a Windows reserved device name (with or without extension,
/// case-insensitive, stripping trailing dots/spaces).
pub fn is_windows_reserved_name(name: &str) -> bool {
    let trimmed = name.trim_end_matches(['.', ' ']);
    let stem = trimmed.split('.').next().unwrap_or(trimmed);
    let upper = stem.to_ascii_uppercase();
    matches!(
        upper.as_str(),
        "CON"
            | "PRN"
            | "AUX"
            | "NUL"
            | "CONIN$"
            | "CONOUT$"
            | "CLOCK$"
            | "COM1"
            | "COM2"
            | "COM3"
            | "COM4"
            | "COM5"
            | "COM6"
            | "COM7"
            | "COM8"
            | "COM9"
            | "LPT1"
            | "LPT2"
            | "LPT3"
            | "LPT4"
            | "LPT5"
            | "LPT6"
            | "LPT7"
            | "LPT8"
            | "LPT9"
    )
}

/// Strictly validate and convert a raw archive member path into a safe relative `PathBuf`.
///
/// Rejects:
/// - empty paths / `.`-only paths
/// - NUL bytes or ASCII control chars
/// - leading `/` or `\`
/// - drive letters (`C:`, `c:/foo`)
/// - UNC (`\\server\share`) and device paths (`\\?\`, `\\.\`, `//?/`, `//./`)
/// - parent directory escapes (`..`) including mixed separators (`foo\..\..\bar`)
/// - NTFS Alternate Data Streams (any `:` in any component)
/// - Windows reserved names (`CON`, `PRN`, `AUX`, `NUL`, `COM1`..`COM9`, `LPT1`..`LPT9`, with or
///   without extensions)
/// - trailing dot or trailing space aliases (`foo.`, `foo `)
pub fn sanitize_archive_rel_path(raw: &str) -> Result<PathBuf> {
    if raw.is_empty() {
        return Err(ViewerError::UnsafeArchivePath("empty entry path".into()));
    }
    if raw.bytes().any(|b| b == 0 || b < 0x20) {
        return Err(ViewerError::UnsafeArchivePath(format!(
            "control character in path: {raw:?}"
        )));
    }
    if raw.starts_with('/') || raw.starts_with('\\') {
        return Err(ViewerError::UnsafeArchivePath(format!(
            "absolute or UNC/device path rejected: {raw}"
        )));
    }
    if raw.starts_with("//?/")
        || raw.starts_with("//./")
        || raw.starts_with(r"\\?\")
        || raw.starts_with(r"\\.\")
    {
        return Err(ViewerError::UnsafeArchivePath(format!(
            "device path rejected: {raw}"
        )));
    }
    let bytes = raw.as_bytes();
    if bytes.len() >= 2 && bytes[0].is_ascii_alphabetic() && bytes[1] == b':' {
        return Err(ViewerError::UnsafeArchivePath(format!(
            "drive-prefixed path rejected: {raw}"
        )));
    }
    if raw.contains(':') {
        return Err(ViewerError::UnsafeArchivePath(format!(
            "colon / NTFS ADS path rejected: {raw}"
        )));
    }

    let mut out = PathBuf::new();
    for seg in raw.split(['/', '\\']) {
        if seg.is_empty() || seg == "." {
            continue;
        }
        if seg == ".." {
            return Err(ViewerError::UnsafeArchivePath(format!(
                "parent directory escape rejected: {raw}"
            )));
        }
        if seg.ends_with('.') || seg.ends_with(' ') {
            return Err(ViewerError::UnsafeArchivePath(format!(
                "trailing dot/space alias rejected: {raw}"
            )));
        }
        if is_windows_reserved_name(seg) {
            return Err(ViewerError::UnsafeArchivePath(format!(
                "Windows reserved device name rejected: {raw}"
            )));
        }
        if seg.chars().any(|c| matches!(c, '<' | '>' | '"' | '|' | '?' | '*')) {
            return Err(ViewerError::UnsafeArchivePath(format!(
                "invalid Windows filename character rejected: {raw}"
            )));
        }
        out.push(seg);
    }

    if out.as_os_str().is_empty() {
        return Err(ViewerError::UnsafeArchivePath(format!(
            "path resolves to empty root: {raw}"
        )));
    }

    // Final std::path::Component sanity check.
    for comp in out.components() {
        if !matches!(comp, Component::Normal(_)) {
            return Err(ViewerError::UnsafeArchivePath(format!(
                "non-normal path component rejected: {raw}"
            )));
        }
    }

    Ok(out)
}

/// Normalize an archive member path for safe in-UI display and indexing (forward slashes, no
/// leading `./` or duplicate slashes), returning `(display_path, unsafe_reason)`.
/// Unsafe paths are NOT dropped from listing; they are marked so the UI displays a warning and
/// extraction refuses them.
pub fn normalize_index_path(raw: &str, is_dir: bool) -> (String, Option<String>) {
    let trimmed = raw.trim_end_matches(['/', '\\']);
    let mut parts: Vec<&str> = Vec::new();
    for seg in trimmed.split(['/', '\\']) {
        if seg.is_empty() || seg == "." {
            continue;
        }
        parts.push(seg);
    }
    let display = if parts.is_empty() {
        if is_dir {
            String::new()
        } else {
            raw.replace('\\', "/")
        }
    } else {
        parts.join("/")
    };

    let check_target = if is_dir && display.is_empty() {
        return (String::new(), None);
    } else {
        raw.trim_end_matches(['/', '\\'])
    };

    match sanitize_archive_rel_path(check_target) {
        Ok(_) => (display, None),
        Err(ViewerError::UnsafeArchivePath(reason)) => (display, Some(reason)),
        Err(e) => (display, Some(e.to_string())),
    }
}

/// Validate a file extension suffix for generated peek cache filenames (ASCII alphanumeric only,
/// max 16 chars).
pub fn sanitize_cache_suffix(name: &str) -> String {
    let ext = Path::new(name)
        .extension()
        .and_then(|e| e.to_str())
        .unwrap_or("");
    let clean: String = ext
        .chars()
        .filter(|c| c.is_ascii_alphanumeric())
        .take(16)
        .collect::<String>()
        .to_ascii_lowercase();
    if clean.is_empty() {
        "bin".to_string()
    } else {
        clean
    }
}

/// Tracks case-insensitive destination paths and file-vs-folder conflicts within an extraction
/// operation so collisions (e.g., `Readme.txt` vs `readme.txt` or `foo` file vs `foo/bar.txt`)
/// are deterministically rejected before overwriting or corrupting the target tree.
#[derive(Debug, Default)]
pub struct DestinationCollisionGuard {
    files_lower: HashSet<String>,
    dirs_lower: HashSet<String>,
    canonical_map: HashMap<String, String>,
}

impl DestinationCollisionGuard {
    pub fn new() -> Self {
        Self::default()
    }

    /// Register a sanitized relative path as either a file or directory.
    /// Returns `Err` if a case-insensitive duplicate file or file-vs-folder conflict occurs.
    pub fn register(&mut self, rel: &Path, is_dir: bool) -> Result<()> {
        let mut prefix = String::new();
        let comps: Vec<String> = rel
            .components()
            .map(|c| c.as_os_str().to_string_lossy().into_owned())
            .collect();
        if comps.is_empty() {
            return Err(ViewerError::UnsafeArchivePath("empty destination path".into()));
        }

        // Every ancestor segment must be a directory (not an already-registered file).
        for (idx, seg) in comps.iter().enumerate() {
            if idx > 0 {
                prefix.push('/');
            }
            prefix.push_str(seg);
            let lower = prefix.to_ascii_lowercase();
            let is_last = idx + 1 == comps.len();

            if !is_last || is_dir {
                if self.files_lower.contains(&lower) {
                    return Err(ViewerError::UnsafeArchivePath(format!(
                        "file/folder conflict: '{prefix}' conflicts with existing file"
                    )));
                }
                self.dirs_lower.insert(lower);
            } else {
                if self.dirs_lower.contains(&lower) {
                    return Err(ViewerError::UnsafeArchivePath(format!(
                        "file/folder conflict: '{prefix}' conflicts with existing directory"
                    )));
                }
                if self.files_lower.contains(&lower) {
                    let prev = self
                        .canonical_map
                        .get(&lower)
                        .map(String::as_str)
                        .unwrap_or("?");
                    return Err(ViewerError::UnsafeArchivePath(format!(
                        "case-insensitive collision: '{prefix}' conflicts with '{prev}'"
                    )));
                }
                self.files_lower.insert(lower.clone());
                self.canonical_map.insert(lower, prefix.clone());
            }
        }
        Ok(())
    }
}

/// Verify that `path` (if it already exists) is NOT a symlink or Windows reparse point.
pub fn reject_link_or_reparse(path: &Path) -> Result<()> {
    let Ok(meta) = fs::symlink_metadata(path) else {
        return Ok(());
    };
    if meta.file_type().is_symlink() {
        return Err(ViewerError::UnsafeArchivePath(format!(
            "refusing to traverse symlink: {}",
            path.display()
        )));
    }
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x0400;
        if meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0 {
            return Err(ViewerError::UnsafeArchivePath(format!(
                "refusing to traverse reparse point/junction: {}",
                path.display()
            )));
        }
    }
    Ok(())
}

/// Ensure every directory component between `root` and `dest` exists and contains no symlinks or
/// Windows reparse points.
pub fn create_safe_parent_dirs(root: &Path, rel: &Path) -> Result<PathBuf> {
    reject_link_or_reparse(root)?;
    fs::create_dir_all(root)?;
    let mut cur = root.to_path_buf();
    let comps: Vec<_> = rel.components().collect();
    for comp in comps.iter().take(comps.len().saturating_sub(1)) {
        cur.push(comp);
        reject_link_or_reparse(&cur)?;
        if cur.exists() {
            if !cur.is_dir() {
                return Err(ViewerError::UnsafeArchivePath(format!(
                    "parent component is not a directory: {}",
                    cur.display()
                )));
            }
        } else {
            fs::create_dir(&cur)?;
        }
    }
    if let Some(last) = comps.last() {
        cur.push(last);
    }
    Ok(cur)
}

/// Reject extraction entries whose Unix mode bits mark a symlink, FIFO, socket, or device node.
pub fn is_unix_special_mode(unix_mode: u32) -> bool {
    let file_type = unix_mode & 0o170000;
    matches!(
        file_type,
        0o120000 | 0o010000 | 0o020000 | 0o060000 | 0o140000
    )
}

/// RAII guard for a staged partial temp file; removes the file unless `disarm()` is called.
pub struct TempPartGuard {
    path: Option<PathBuf>,
}

impl TempPartGuard {
    pub fn new(path: PathBuf) -> Self {
        Self { path: Some(path) }
    }

    pub fn path(&self) -> &Path {
        self.path.as_deref().unwrap_or_else(|| Path::new(""))
    }

    pub fn disarm(&mut self) -> Option<PathBuf> {
        self.path.take()
    }
}

impl Drop for TempPartGuard {
    fn drop(&mut self) {
        if let Some(p) = self.path.take() {
            let _ = fs::remove_file(p);
        }
    }
}

/// Build a unique temp filename inside `dir` so staging stays on the destination filesystem.
pub fn make_staging_path(dir: &Path, tag: &str) -> PathBuf {
    let n = TEMP_COUNTER.fetch_add(1, Ordering::Relaxed);
    let ts = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    dir.join(format!(".ggu_{tag}_{}_{n}_{ts:x}.part", std::process::id()))
}

/// Result of safely streaming a single archive entry into a staged temp file.
#[derive(Debug, Clone, Copy)]
pub struct StagedCopyStats {
    pub bytes_written: u64,
    pub crc32: u32,
}

/// Stream bytes from `reader` into a newly created temp file inside `stage_dir`, enforcing:
/// - `max_file_bytes` (actual streamed bytes, NEVER trusting archive-declared sizes alone)
/// - `total_written` checked addition against `max_total_bytes`
/// - cooperative cancellation via `cancel`
/// - optional CRC32 / exact-size verification
///
/// On success returns `(TempPartGuard, StagedCopyStats)` — caller calls `publish_no_clobber` or
/// moves it into place. On any error/cancel the partial file is automatically deleted.
#[allow(clippy::too_many_arguments)]
pub fn stream_to_staged_file(
    reader: &mut dyn Read,
    stage_dir: &Path,
    max_file_bytes: u64,
    total_written: &mut u64,
    max_total_bytes: u64,
    expected_crc32: Option<u32>,
    expected_size: Option<u64>,
    cancel: &AtomicBool,
) -> Result<(TempPartGuard, StagedCopyStats)> {
    fs::create_dir_all(stage_dir)?;
    let part_path = make_staging_path(stage_dir, "stage");
    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&part_path)?;
    let guard = TempPartGuard::new(part_path);

    let mut hasher = crc32fast::Hasher::new();
    let mut buf = vec![0u8; 64 * 1024];
    let mut file_bytes = 0u64;

    loop {
        if cancel.load(Ordering::Relaxed) {
            drop(file);
            return Err(ViewerError::Cancelled);
        }
        let n = reader.read(&mut buf)?;
        if n == 0 {
            break;
        }
        let chunk_len = n as u64;
        file_bytes = file_bytes
            .checked_add(chunk_len)
            .ok_or_else(|| ViewerError::LimitExceeded("file size overflow".into()))?;
        if file_bytes > max_file_bytes {
            drop(file);
            return Err(ViewerError::LimitExceeded(format!(
                "entry exceeded byte limit ({max_file_bytes} bytes)"
            )));
        }
        let next_total = total_written
            .checked_add(chunk_len)
            .ok_or_else(|| ViewerError::LimitExceeded("total extracted size overflow".into()))?;
        if next_total > max_total_bytes {
            drop(file);
            return Err(ViewerError::LimitExceeded(format!(
                "extraction exceeded total byte limit ({max_total_bytes} bytes)"
            )));
        }
        file.write_all(&buf[..n])?;
        hasher.update(&buf[..n]);
        *total_written = next_total;
    }
    file.flush()?;
    drop(file);

    let actual_crc = hasher.finalize();
    if let Some(exp_sz) = expected_size {
        if file_bytes != exp_sz {
            return Err(ViewerError::CorruptArchive(format!(
                "entry size mismatch: expected {exp_sz} bytes, got {file_bytes}"
            )));
        }
    }
    if let Some(exp_crc) = expected_crc32 {
        if actual_crc != exp_crc {
            return Err(ViewerError::CorruptArchive(format!(
                "entry CRC32 mismatch: expected {exp_crc:08X}, got {actual_crc:08X}"
            )));
        }
    }

    Ok((
        guard,
        StagedCopyStats {
            bytes_written: file_bytes,
            crc32: actual_crc,
        },
    ))
}

/// Atomically publish a staged temp file to `dest` without ever overwriting an existing file.
pub fn publish_no_clobber(mut guard: TempPartGuard, dest: &Path) -> Result<()> {
    reject_link_or_reparse(dest)?;
    if dest.exists() {
        return Err(ViewerError::UnsafeArchivePath(format!(
            "destination already exists (no-clobber): {}",
            dest.display()
        )));
    }
    let src = guard.path().to_path_buf();
    // `hard_link` fails on all platforms (including POSIX & Windows NTFS) if `dest` already exists.
    match fs::hard_link(&src, dest) {
        Ok(()) => {
            let _ = fs::remove_file(&src);
            guard.disarm();
            Ok(())
        }
        Err(_) => {
            // Fallback for filesystems without hard links (e.g., exFAT/FAT32): re-check then rename.
            if dest.exists() {
                return Err(ViewerError::UnsafeArchivePath(format!(
                    "destination already exists (no-clobber): {}",
                    dest.display()
                )));
            }
            fs::rename(&src, dest)?;
            guard.disarm();
            Ok(())
        }
    }
}

/// Stream a `Read` into memory up to `max_bytes`, checking cancellation and overflow.
pub fn read_bounded_bytes(
    reader: &mut dyn Read,
    max_bytes: u64,
    cancel: &AtomicBool,
) -> Result<Vec<u8>> {
    let mut out = Vec::new();
    let mut buf = [0u8; 32 * 1024];
    let mut total = 0u64;
    loop {
        if cancel.load(Ordering::Relaxed) {
            return Err(ViewerError::Cancelled);
        }
        let n = reader.read(&mut buf)?;
        if n == 0 {
            break;
        }
        total = total
            .checked_add(n as u64)
            .ok_or_else(|| ViewerError::LimitExceeded("read size overflow".into()))?;
        if total > max_bytes {
            return Err(ViewerError::LimitExceeded(format!(
                "stream exceeded {max_bytes} bytes"
            )));
        }
        out.extend_from_slice(&buf[..n]);
    }
    Ok(out)
}

/// Helper to create a clean `File` handle or return `SourceChanged` if disappeared.
pub fn open_source_file(path: &Path) -> Result<File> {
    File::open(path).map_err(|e| {
        if e.kind() == std::io::ErrorKind::NotFound {
            ViewerError::SourceChanged(format!("source file removed: {}", path.display()))
        } else {
            ViewerError::Io(e)
        }
    })
}
