use std::collections::HashMap;
use std::fs;
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

use crate::archive::index::{ArchiveIndex, RawArchiveEntry};
use crate::archive::safety::{
    create_safe_parent_dirs, is_unix_special_mode, make_staging_path, publish_no_clobber,
    reject_link_or_reparse, sanitize_archive_rel_path, ArchiveLimits, DestinationCollisionGuard,
    SourceFingerprint, TempPartGuard,
};
use crate::error::{Result, ViewerError};

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

const SEVENZ_LIST_TIMEOUT: Duration = Duration::from_secs(45);
const SEVENZ_EXTRACT_TIMEOUT: Duration = Duration::from_secs(300);
const SEVENZ_MAX_LIST_STDOUT: usize = 64 * 1024 * 1024;
const SEVENZ_MAX_STDERR: usize = 2 * 1024 * 1024;

/// Trusted discovery for `7z.exe` (Windows) / `7z` (Unix).
///
/// Search order (strictly NEVER searches cwd, the archive's directory, or the temp peek dir!):
/// 1. Explicit `--sevenz-path` (validated executable file)
/// 2. `deps_state.json` active version + depth-3 scan in `%LOCALAPPDATA%\AMEBA_Studio\deps\7zip`
/// 3. `C:\Program Files\7-Zip\7z.exe` (and `(x86)`) on Windows
/// 4. `exe_dir` + 4 ancestors (`deps/7zip` or direct `7z.exe`)
/// 5. Trusted absolute entries on `PATH` (skipping relative / `.` / temp peek entries)
pub fn discover_sevenz_path(explicit: Option<&Path>) -> Option<PathBuf> {
    let deps_dir = default_ameba_deps_dir();
    let mut search_dirs = Vec::new();
    #[cfg(windows)]
    {
        search_dirs.push(PathBuf::from(r"C:\Program Files\7-Zip"));
        search_dirs.push(PathBuf::from(r"C:\Program Files (x86)\7-Zip"));
    }
    if let Ok(exe) = std::env::current_exe() {
        let mut cur = exe.parent();
        for _ in 0..5 {
            let Some(dir) = cur else { break };
            search_dirs.push(dir.to_path_buf());
            search_dirs.push(dir.join("deps").join("7zip"));
            cur = dir.parent();
        }
    }
    discover_sevenz_path_in(deps_dir.as_deref(), explicit, &search_dirs)
}

/// Deterministic helper for testing trusted 7-Zip discovery without mutating global env vars.
pub fn discover_sevenz_path_in(
    deps_dir: Option<&Path>,
    explicit: Option<&Path>,
    extra_dirs: &[PathBuf],
) -> Option<PathBuf> {
    if let Some(p) = explicit {
        if is_valid_sevenz_executable(p) {
            return Some(p.to_path_buf());
        }
    }

    if let Some(deps) = deps_dir {
        if let Some(hit) = find_sevenz_in_deps_dir(deps) {
            return Some(hit);
        }
    }

    for dir in extra_dirs {
        if !dir.is_absolute() || is_untrusted_dir(dir) {
            continue;
        }
        if let Some(hit) = find_sevenz_recursive(dir, 3) {
            return Some(hit);
        }
    }

    if let Some(path_var) = std::env::var_os("PATH") {
        let cwd = std::env::current_dir().ok();
        for entry in std::env::split_paths(&path_var) {
            if entry.as_os_str().is_empty() || !entry.is_absolute() {
                continue;
            }
            if is_untrusted_dir(&entry) {
                continue;
            }
            if let Some(ref c) = cwd {
                if paths_equal_ci(&entry, c) {
                    continue;
                }
            }
            if let Some(hit) = candidate_sevenz_in_dir(&entry) {
                return Some(hit);
            }
        }
    }

    None
}

fn is_valid_sevenz_executable(path: &Path) -> bool {
    if !path.is_file() || is_untrusted_dir(path) {
        return false;
    }
    let Some(name) = path.file_name().and_then(|s| s.to_str()) else {
        return false;
    };
    let lower = name.to_ascii_lowercase();
    #[cfg(windows)]
    {
        lower == "7z.exe"
    }
    #[cfg(not(windows))]
    {
        lower == "7z" || lower == "7zz"
    }
}

fn is_untrusted_dir(path: &Path) -> bool {
    let lower = path.to_string_lossy().to_ascii_lowercase();
    lower.contains("ggu_viewer_archive_peek")
}

fn paths_equal_ci(a: &Path, b: &Path) -> bool {
    a.to_string_lossy()
        .trim_end_matches(['\\', '/'])
        .eq_ignore_ascii_case(b.to_string_lossy().trim_end_matches(['\\', '/']))
}

fn default_ameba_deps_dir() -> Option<PathBuf> {
    #[cfg(windows)]
    {
        std::env::var_os("LOCALAPPDATA")
            .map(|d| PathBuf::from(d).join("AMEBA_Studio").join("deps"))
            .or_else(|| {
                std::env::var_os("USERPROFILE").map(|h| {
                    PathBuf::from(h)
                        .join("AppData")
                        .join("Local")
                        .join("AMEBA_Studio")
                        .join("deps")
                })
            })
    }
    #[cfg(not(windows))]
    {
        std::env::var_os("HOME").map(|h| {
            PathBuf::from(h)
                .join(".local")
                .join("share")
                .join("AMEBA_Studio")
                .join("deps")
        })
    }
}

fn find_sevenz_in_deps_dir(deps_dir: &Path) -> Option<PathBuf> {
    let root = deps_dir.join("7zip");
    let state_path = deps_dir.join("deps_state.json");
    if let Ok(raw) = fs::read_to_string(&state_path) {
        if let Ok(val) = serde_json::from_str::<serde_json::Value>(&raw) {
            if let Some(ver) = val
                .get("deps")
                .and_then(|d| d.get("7zip"))
                .and_then(|m| m.get("active_version"))
                .and_then(serde_json::Value::as_str)
                .map(str::trim)
                .filter(|s| {
                    !s.is_empty() && !s.contains('/') && !s.contains('\\') && !s.contains("..")
                })
            {
                let vdir = root.join(ver);
                if vdir.is_dir() {
                    if let Some(hit) = find_sevenz_recursive(&vdir, 3) {
                        return Some(hit);
                    }
                }
            }
        }
    }
    if root.is_dir() {
        return find_sevenz_recursive(&root, 3);
    }
    None
}

fn candidate_sevenz_in_dir(dir: &Path) -> Option<PathBuf> {
    #[cfg(windows)]
    const NAMES: &[&str] = &["7z.exe"];
    #[cfg(not(windows))]
    const NAMES: &[&str] = &["7z", "7zz"];

    for name in NAMES {
        let direct = dir.join(name);
        if is_valid_sevenz_executable(&direct) {
            return Some(direct);
        }
        let bin = dir.join("bin").join(name);
        if is_valid_sevenz_executable(&bin) {
            return Some(bin);
        }
    }
    None
}

fn find_sevenz_recursive(dir: &Path, depth_left: usize) -> Option<PathBuf> {
    if let Some(hit) = candidate_sevenz_in_dir(dir) {
        return Some(hit);
    }
    if depth_left == 0 {
        return None;
    }
    let mut subdirs: Vec<PathBuf> = fs::read_dir(dir)
        .ok()?
        .flatten()
        .map(|e| e.path())
        .filter(|p| p.is_dir())
        .collect();
    subdirs.sort_by(|a, b| b.file_name().cmp(&a.file_name()));
    for sub in subdirs {
        if let Some(hit) = find_sevenz_recursive(&sub, depth_left - 1) {
            return Some(hit);
        }
    }
    None
}

/// Validate that a split-volume archive (e.g., `foo.7z.001`, `foo.zip.001`) is not missing
/// contiguous trailing parts when `.002` exists or header references split volumes.
pub fn validate_split_volumes(path: &Path) -> Result<()> {
    let ext = path
        .extension()
        .and_then(|e| e.to_str())
        .unwrap_or("")
        .to_ascii_lowercase();
    if ext != "001" {
        return Ok(());
    }
    let stem = path.file_stem().and_then(|s| s.to_str()).unwrap_or("");
    let parent = path.parent().unwrap_or_else(|| Path::new("."));
    // Walk sequential part numbers `.002`, `.003`, ... and flag a gap if a later part exists
    // (e.g., `.001` and `.003` present with `.002` missing).
    let mut max_present = 1u32;
    let mut present_nums = Vec::new();
    if let Ok(rd) = fs::read_dir(parent) {
        for entry in rd.flatten() {
            let p = entry.path();
            if p.file_stem().and_then(|s| s.to_str()) != Some(stem) {
                continue;
            }
            if let Some(e) = p.extension().and_then(|e| e.to_str()) {
                if e.len() == 3 && e.bytes().all(|b| b.is_ascii_digit()) {
                    if let Ok(num) = e.parse::<u32>() {
                        if num >= 1 {
                            present_nums.push(num);
                            max_present = max_present.max(num);
                        }
                    }
                }
            }
        }
    }
    present_nums.sort_unstable();
    for expected in 1..=max_present {
        if present_nums.binary_search(&expected).is_err() {
            let missing_name = format!("{stem}.{expected:03}");
            return Err(ViewerError::MissingVolume(missing_name));
        }
    }
    Ok(())
}

/// List an archive or disk image using the optional `7z.exe` CLI backend (`-slt -ba -sccUTF-8`).
///
/// Passwords are fed strictly via redirected stdin (never `-p<secret>` on CLI) and never logged.
pub fn list_sevenz(
    sevenz_bin: &Path,
    archive_path: &Path,
    password: Option<&str>,
    cancel: &AtomicBool,
) -> Result<ArchiveIndex> {
    validate_split_volumes(archive_path)?;
    if cancel.load(Ordering::Relaxed) {
        return Err(ViewerError::Cancelled);
    }

    let mut args = vec![
        "l".to_string(),
        "-slt".to_string(),
        "-ba".to_string(),
        "-sccUTF-8".to_string(),
        "-spd".to_string(),
        "--".to_string(),
        archive_path.to_string_lossy().into_owned(),
    ];
    let _ = &mut args;

    let (ok, stdout, stderr) = run_sevenz_command(
        sevenz_bin,
        &args,
        password,
        SEVENZ_LIST_TIMEOUT,
        SEVENZ_MAX_LIST_STDOUT,
        cancel,
    )?;

    let out_str = String::from_utf8_lossy(&stdout);
    let err_str = String::from_utf8_lossy(&stderr);
    if !ok {
        return Err(classify_sevenz_error(&out_str, &err_str, password.is_some()));
    }

    let (raw_entries, is_solid, solid_packed_total) = parse_sevenz_slt(&out_str);
    Ok(ArchiveIndex::build(
        raw_entries,
        is_solid,
        solid_packed_total,
    ))
}

/// Peek a single archive member to `dest_path` using `7z.exe` without leaking passwords in argv
/// and while enforcing `limits.peek_max_bytes` on the actual streamed output.
#[allow(clippy::too_many_arguments)]
pub fn peek_sevenz_entry(
    sevenz_bin: &Path,
    archive_path: &Path,
    source_fp: &SourceFingerprint,
    member_path: &str,
    expected_size: Option<u64>,
    password: Option<&str>,
    dest_path: &Path,
    limits: ArchiveLimits,
    cancel: &AtomicBool,
) -> Result<u64> {
    source_fp.verify(archive_path)?;
    validate_split_volumes(archive_path)?;
    let _ = sanitize_archive_rel_path(member_path)?;
    if let Some(sz) = expected_size {
        if sz > limits.peek_max_bytes {
            return Err(ViewerError::LimitExceeded(format!(
                "member exceeds peek limit ({} bytes)",
                limits.peek_max_bytes
            )));
        }
    }

    // Verify the requested member path matches unambiguously (so `7z x -so` never concatenates
    // duplicate paths or wildcard expansions into one peek buffer).
    let index = list_sevenz(sevenz_bin, archive_path, password, cancel)?;
    let norm_member = member_path.trim_matches('/').replace('\\', "/");
    let mut match_count = 0usize;
    for id in 0..index.len() as u32 {
        if !index.is_dir(id) && index.path_of(id) == norm_member {
            match_count += 1;
        }
    }
    if match_count == 0 {
        return Err(ViewerError::CorruptArchive(format!(
            "member not found in archive: {norm_member}"
        )));
    }
    if match_count > 1 {
        return Err(ViewerError::CorruptArchive(format!(
            "ambiguous duplicate member path for 7-Zip peek: {norm_member}"
        )));
    }

    let win_member = norm_member.replace('/', "\\");
    let args = vec![
        "x".to_string(),
        "-so".to_string(),
        "-bd".to_string(),
        "-sccUTF-8".to_string(),
        "-spd".to_string(),
        "--".to_string(),
        archive_path.to_string_lossy().into_owned(),
        win_member,
    ];

    let max_out = usize::try_from(limits.peek_max_bytes)
        .unwrap_or(usize::MAX)
        .saturating_add(1);
    let (ok, stdout, stderr) = run_sevenz_command(
        sevenz_bin,
        &args,
        password,
        SEVENZ_EXTRACT_TIMEOUT,
        max_out,
        cancel,
    )?;

    if !ok {
        let out_str = String::from_utf8_lossy(&stdout);
        let err_str = String::from_utf8_lossy(&stderr);
        return Err(classify_sevenz_error(&out_str, &err_str, password.is_some()));
    }
    if stdout.len() as u64 > limits.peek_max_bytes {
        return Err(ViewerError::LimitExceeded(format!(
            "peeked member exceeded {} byte limit",
            limits.peek_max_bytes
        )));
    }
    if let Some(parent) = dest_path.parent() {
        fs::create_dir_all(parent)?;
    }
    let part = make_staging_path(
        dest_path.parent().unwrap_or_else(|| Path::new(".")),
        "szpeek",
    );
    let mut f = fs::File::create(&part)?;
    let guard = TempPartGuard::new(part);
    f.write_all(&stdout)?;
    f.flush()?;
    drop(f);
    let written = stdout.len() as u64;
    if dest_path.exists() {
        let _ = fs::remove_file(dest_path);
    }
    publish_no_clobber(guard, dest_path)?;
    Ok(written)
}

/// Extract selected (or all) entries via `7z.exe` into a safe destination-local staging directory,
/// validating every path, rejecting collisions/links/reparse points, enforcing total extracted byte
/// budget, and publishing with no-clobber semantics.
#[allow(clippy::too_many_arguments)]
pub fn extract_sevenz(
    sevenz_bin: &Path,
    archive_path: &Path,
    source_fp: &SourceFingerprint,
    dest_dir: &Path,
    selected_paths: Option<&[String]>,
    password: Option<&str>,
    limits: ArchiveLimits,
    cancel: &AtomicBool,
    on_progress: &dyn Fn(usize, usize),
) -> Result<(usize, usize, usize)> {
    source_fp.verify(archive_path)?;
    validate_split_volumes(archive_path)?;
    reject_link_or_reparse(dest_dir)?;
    fs::create_dir_all(dest_dir)?;

    let index = list_sevenz(sevenz_bin, archive_path, password, cancel)?;
    let mut collision = DestinationCollisionGuard::new();
    let mut safe_targets: Vec<(String, PathBuf, bool)> = Vec::new();
    let mut skipped = 0usize;

    let mut include_set: Option<std::collections::HashSet<String>> = None;
    if let Some(sel) = selected_paths {
        let mut set = std::collections::HashSet::with_capacity(sel.len());
        for s in sel {
            set.insert(s.trim_matches('/').replace('\\', "/"));
        }
        include_set = Some(set);
    }

    for id in 0..index.len() as u32 {
        let Some(entry) = index.get_entry(id) else {
            continue;
        };
        if let Some(ref set) = include_set {
            if !set.contains(&entry.path) {
                continue;
            }
        }
        if entry.is_link {
            skipped += 1;
            continue;
        }
        let rel = match sanitize_archive_rel_path(&entry.path) {
            Ok(r) => r,
            Err(_) => {
                skipped += 1;
                continue;
            }
        };
        collision.register(&rel, entry.is_dir)?;
        safe_targets.push((entry.path, rel, entry.is_dir));
    }

    let stage_root = dest_dir.join(format!(".ggu_7z_stage_{}", std::process::id()));
    let _ = fs::remove_dir_all(&stage_root);
    fs::create_dir_all(&stage_root)?;
    let _cleanup = StageDirGuard(stage_root.clone());

    let mut args = vec![
        "x".to_string(),
        "-y".to_string(),
        "-bd".to_string(),
        "-sccUTF-8".to_string(),
        "-spd".to_string(),
        format!("-o{}", stage_root.display()),
        "--".to_string(),
        archive_path.to_string_lossy().into_owned(),
    ];
    if selected_paths.is_some() {
        for (raw_p, _, _) in &safe_targets {
            args.push(raw_p.replace('/', "\\"));
        }
    }

    let (ok, stdout, stderr) = run_sevenz_command(
        sevenz_bin,
        &args,
        password,
        SEVENZ_EXTRACT_TIMEOUT,
        SEVENZ_MAX_STDERR,
        cancel,
    )?;
    if !ok {
        let out_str = String::from_utf8_lossy(&stdout);
        let err_str = String::from_utf8_lossy(&stderr);
        return Err(classify_sevenz_error(&out_str, &err_str, password.is_some()));
    }

    let total = safe_targets.len();
    let mut done = 0usize;
    let mut failed = 0usize;
    let mut total_bytes = 0u64;

    for (idx, (_, rel, is_dir)) in safe_targets.iter().enumerate() {
        if cancel.load(Ordering::Relaxed) {
            return Err(ViewerError::Cancelled);
        }
        let staged = stage_root.join(rel);
        if *is_dir {
            let final_dir = dest_dir.join(rel);
            reject_link_or_reparse(&final_dir)?;
            if fs::create_dir_all(&final_dir).is_ok() {
                done += 1;
            } else {
                failed += 1;
            }
        } else if staged.exists() {
            if reject_link_or_reparse(&staged).is_err() {
                skipped += 1;
                continue;
            }
            let sz = fs::metadata(&staged).map(|m| m.len()).unwrap_or(0);
            total_bytes = total_bytes
                .checked_add(sz)
                .ok_or_else(|| ViewerError::LimitExceeded("extracted byte overflow".into()))?;
            if total_bytes > limits.extract_max_total_bytes {
                return Err(ViewerError::LimitExceeded(format!(
                    "extraction exceeded {} byte limit",
                    limits.extract_max_total_bytes
                )));
            }
            let final_path = create_safe_parent_dirs(dest_dir, rel)?;
            let guard = TempPartGuard::new(staged);
            match publish_no_clobber(guard, &final_path) {
                Ok(()) => done += 1,
                Err(_) => failed += 1,
            }
        } else {
            failed += 1;
        }
        on_progress(idx + 1, total);
    }

    Ok((done, skipped, failed))
}

struct StageDirGuard(PathBuf);
impl Drop for StageDirGuard {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

/// Spawn `7z.exe` with `CREATE_NO_WINDOW`, direct argv array, optional stdin password (never CLI
/// `-p<secret>`!), concurrent bounded stdout/stderr draining, timeout, and cancel kill+reap.
fn run_sevenz_command(
    bin: &Path,
    args: &[String],
    password: Option<&str>,
    timeout: Duration,
    max_stdout: usize,
    cancel: &AtomicBool,
) -> Result<(bool, Vec<u8>, Vec<u8>)> {
    if let Some(pw) = password {
        if pw.bytes().any(|b| b == b'\r' || b == b'\n' || b == 0) {
            return Err(ViewerError::DecodeError(
                "7-Zip stdin password cannot contain CR, LF, or NUL control characters".into(),
            ));
        }
    }

    let mut cmd = Command::new(bin);
    cmd.args(args)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    if password.is_some() {
        cmd.stdin(Stdio::piped());
    } else {
        cmd.stdin(Stdio::null());
    }
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }

    let mut child = cmd
        .spawn()
        .map_err(|e| ViewerError::SubprocessFailed(format!("failed to launch 7z: {e}")))?;

    if let Some(pw) = password {
        if let Some(mut stdin) = child.stdin.take() {
            let _ = stdin.write_all(pw.as_bytes());
            let _ = stdin.write_all(b"\n");
            let _ = stdin.flush();
            drop(stdin);
        }
    }

    let stdout_pipe = child.stdout.take();
    let stderr_pipe = child.stderr.take();

    let out_handle = std::thread::spawn(move || read_pipe_bounded(stdout_pipe, max_stdout));
    let err_handle = std::thread::spawn(move || read_pipe_bounded(stderr_pipe, SEVENZ_MAX_STDERR));

    let start = Instant::now();
    let status = loop {
        if cancel.load(Ordering::Relaxed) {
            let _ = child.kill();
            let _ = child.wait();
            let _ = out_handle.join();
            let _ = err_handle.join();
            return Err(ViewerError::Cancelled);
        }
        match child.try_wait() {
            Ok(Some(st)) => break st,
            Ok(None) => {
                if start.elapsed() >= timeout {
                    let _ = child.kill();
                    let _ = child.wait();
                    let _ = out_handle.join();
                    let _ = err_handle.join();
                    return Err(ViewerError::SubprocessFailed(format!(
                        "7z timed out after {}s",
                        timeout.as_secs()
                    )));
                }
                std::thread::sleep(Duration::from_millis(20));
            }
            Err(e) => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(ViewerError::SubprocessFailed(format!("7z wait error: {e}")));
            }
        }
    };

    let (stdout, out_truncated) = out_handle.join().unwrap_or_default();
    let (stderr, _) = err_handle.join().unwrap_or_default();
    if out_truncated {
        return Err(ViewerError::LimitExceeded(format!(
            "7z output exceeded {max_stdout} byte limit"
        )));
    }
    Ok((status.success(), stdout, stderr))
}

fn read_pipe_bounded<R: Read>(pipe: Option<R>, max_bytes: usize) -> (Vec<u8>, bool) {
    let Some(mut r) = pipe else {
        return (Vec::new(), false);
    };
    let mut out = Vec::new();
    let mut buf = [0u8; 32 * 1024];
    let mut truncated = false;
    loop {
        match r.read(&mut buf) {
            Ok(0) => break,
            Ok(n) => {
                let remain = max_bytes.saturating_sub(out.len());
                if remain == 0 {
                    truncated = true;
                    // Drain remaining bytes without storing so child never deadlocks on full pipe.
                    continue;
                }
                let take = n.min(remain);
                out.extend_from_slice(&buf[..take]);
                if take < n {
                    truncated = true;
                }
            }
            Err(_) => break,
        }
    }
    (out, truncated)
}

fn classify_sevenz_error(stdout: &str, stderr: &str, password_supplied: bool) -> ViewerError {
    let combined = format!("{stdout}\n{stderr}");
    let lower = combined.to_ascii_lowercase();
    if lower.contains("wrong password")
        || lower.contains("cannot open encrypted archive")
        || lower.contains("data error in encrypted file")
    {
        return if password_supplied {
            ViewerError::WrongPassword
        } else {
            ViewerError::PasswordRequired
        };
    }
    if lower.contains("missing volume") || lower.contains("unavailable start of archive") {
        return ViewerError::MissingVolume("missing split archive volume".into());
    }
    if lower.contains("unsupported method") {
        return ViewerError::UnsupportedCodec("7-Zip reported unsupported compression method".into());
    }
    if lower.contains("can't open as archive") || lower.contains("headers error") || lower.contains("unexpected end of archive") {
        return ViewerError::CorruptArchive(
            stderr
                .lines()
                .find(|l| !l.trim().is_empty())
                .unwrap_or("7-Zip failed to open archive")
                .trim()
                .to_string(),
        );
    }
    ViewerError::SubprocessFailed(
        stderr
            .lines()
            .chain(stdout.lines())
            .find(|l| !l.trim().is_empty())
            .unwrap_or("7z exited with an error")
            .trim()
            .to_string(),
    )
}

/// Parse `7z l -slt -ba -sccUTF-8` key-value blocks into [`RawArchiveEntry`] records plus
/// solid-block metadata so solid archives never double-count packed block sizes.
pub fn parse_sevenz_slt(output: &str) -> (Vec<RawArchiveEntry>, bool, Option<u64>) {
    let mut entries = Vec::new();
    let mut cur: HashMap<&str, &str> = HashMap::new();
    let mut block_counts: HashMap<u32, usize> = HashMap::new();
    let mut block_packed: HashMap<u32, u64> = HashMap::new();
    let mut ordinal = 0usize;

    let flush = |map: &mut HashMap<&str, &str>,
                 entries: &mut Vec<RawArchiveEntry>,
                 block_counts: &mut HashMap<u32, usize>,
                 block_packed: &mut HashMap<u32, u64>,
                 ordinal: &mut usize| {
        if map.is_empty() {
            return;
        }
        let Some(raw_path) = map.get("Path").copied() else {
            map.clear();
            return;
        };
        let folder_flag = map.get("Folder").copied().unwrap_or("-");
        let attrs = map.get("Attributes").copied().unwrap_or("");
        let is_dir = folder_flag == "+" || attrs.starts_with('D');
        let is_link = map
            .get("Symbolic Link")
            .is_some_and(|v| !v.trim().is_empty())
            || map
                .get("Hard Link")
                .is_some_and(|v| !v.trim().is_empty())
            || attrs.contains('l');
        let size = map
            .get("Size")
            .and_then(|s| s.trim().parse::<u64>().ok())
            .filter(|_| !is_dir);
        let packed = map
            .get("Packed Size")
            .and_then(|s| s.trim().parse::<u64>().ok())
            .filter(|_| !is_dir);
        let block_index = map.get("Block").and_then(|s| s.trim().parse::<u32>().ok());
        if let Some(bi) = block_index {
            *block_counts.entry(bi).or_insert(0) += 1;
            if let Some(pk) = packed {
                block_packed.entry(bi).or_insert(pk);
            }
        }
        let modified = map
            .get("Modified")
            .map(|s| s.trim())
            .filter(|s| !s.is_empty())
            .map(|s| s.split('.').next().unwrap_or(s).to_string());
        let modified_unix = modified.as_deref().and_then(parse_iso_datetime_unix);
        let crc32 = map
            .get("CRC")
            .map(|s| s.trim())
            .filter(|s| !s.is_empty())
            .and_then(|s| u32::from_str_radix(s, 16).ok());
        let method = map
            .get("Method")
            .map(|s| s.trim())
            .filter(|s| !s.is_empty())
            .map(ToOwned::to_owned);
        let encrypted = map.get("Encrypted").copied() == Some("+");
        let unix_mode = attrs
            .split_whitespace()
            .find(|tok| tok.len() == 6 && tok.chars().all(|c| c.is_ascii_digit()))
            .and_then(|s| u32::from_str_radix(s, 8).ok());
        let is_unix_link = unix_mode.is_some_and(is_unix_special_mode);

        entries.push(RawArchiveEntry {
            ordinal: *ordinal,
            raw_path: raw_path.to_string(),
            is_dir,
            uncompressed_size: size,
            packed_size: packed,
            modified,
            modified_unix,
            crc32,
            method,
            encrypted,
            is_link: is_link || is_unix_link,
            is_solid_shared: false,
            unix_mode,
            block_index,
            header_bytes: None,
        });
        *ordinal += 1;
        map.clear();
    };

    for line in output.lines() {
        let trimmed = line.trim_end_matches('\r');
        if trimmed.is_empty() {
            flush(
                &mut cur,
                &mut entries,
                &mut block_counts,
                &mut block_packed,
                &mut ordinal,
            );
            continue;
        }
        if let Some((k, v)) = trimmed.split_once(" = ") {
            cur.insert(k.trim(), v);
        } else if let Some((k, v)) = trimmed.split_once('=') {
            cur.insert(k.trim(), v.trim_start());
        }
    }
    flush(
        &mut cur,
        &mut entries,
        &mut block_counts,
        &mut block_packed,
        &mut ordinal,
    );

    let is_solid = block_counts.values().any(|&c| c > 1);
    let solid_packed_total = if is_solid {
        for e in &mut entries {
            if let Some(bi) = e.block_index {
                if block_counts.get(&bi).copied().unwrap_or(0) > 1 {
                    e.is_solid_shared = true;
                }
            }
        }
        let mut sum = 0u64;
        let mut ok = true;
        for pk in block_packed.values() {
            match sum.checked_add(*pk) {
                Some(v) => sum = v,
                None => {
                    ok = false;
                    break;
                }
            }
        }
        ok.then_some(sum)
    } else {
        None
    };

    (entries, is_solid, solid_packed_total)
}

/// Parse `"YYYY-MM-DD HH:MM:SS"` into Unix seconds (UTC, Howard Hinnant civil-from-days formula).
pub fn parse_iso_datetime_unix(s: &str) -> Option<i64> {
    let s = s.trim();
    if s.len() < 10 {
        return None;
    }
    let y: i64 = s.get(0..4)?.parse().ok()?;
    let m: u32 = s.get(5..7)?.parse().ok()?;
    let d: u32 = s.get(8..10)?.parse().ok()?;
    let (hh, mm, ss) = if s.len() >= 19 {
        (
            s.get(11..13)?.parse::<i64>().ok()?,
            s.get(14..16)?.parse::<i64>().ok()?,
            s.get(17..19)?.parse::<i64>().ok()?,
        )
    } else {
        (0, 0, 0)
    };
    if !(1..=12).contains(&m) || !(1..=31).contains(&d) {
        return None;
    }
    let days = days_from_civil(y, m, d);
    Some(days * 86_400 + hh * 3_600 + mm * 60 + ss)
}

pub fn days_from_civil(y: i64, m: u32, d: u32) -> i64 {
    let y = y - i64::from(m <= 2);
    let era = y.div_euclid(400);
    let yoe = y.rem_euclid(400);
    let mp = i64::from(m) + if m > 2 { -3 } else { 9 };
    let doy = (153 * mp + 2) / 5 + i64::from(d) - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

/// Format a Unix timestamp (UTC seconds) as `"YYYY-MM-DD HH:MM:SS"`.
pub fn format_unix_timestamp(secs: i64) -> String {
    let days = secs.div_euclid(86_400);
    let rem = secs.rem_euclid(86_400);
    let hh = rem / 3_600;
    let mm = (rem % 3_600) / 60;
    let ss = rem % 60;

    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let mut y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = mp + if mp < 10 { 3 } else { -9 };
    if m <= 2 {
        y += 1;
    }
    format!("{y:04}-{m:02}-{d:02} {hh:02}:{mm:02}:{ss:02}")
}
