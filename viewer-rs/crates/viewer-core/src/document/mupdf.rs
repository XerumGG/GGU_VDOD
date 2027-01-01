use std::ffi::OsStr;
use std::fs;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::mpsc;
use std::thread;
use std::time::{Duration, Instant};

use quick_xml::events::Event;
use quick_xml::Reader;
use rayon::prelude::*;

use crate::document::{
    finalize_rendered_rgba, DocumentMetadata, DocumentProbeResult, OutlineItem, PageTextData,
    PageTextLine, RenderedDocPage, SearchHit, SearchMatchBox,
};
use crate::error::{Result, ViewerError};

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

const MUTOOL_PROBE_TIMEOUT_MS: u64 = 20_000;
const MUTOOL_RENDER_TIMEOUT_MS: u64 = 30_000;
const MUTOOL_MAX_STDOUT_BYTES: usize = 128 * 1024 * 1024;
const MUTOOL_TEXT_MAX_BYTES: usize = 32 * 1024 * 1024;

static TEMP_SCRIPT_COUNTER: AtomicU64 = AtomicU64::new(0);

/// Auto-discover optional Layer B MuPDF (`mutool.exe` / `mutool`) binary.
///
/// Search priority:
/// 1. Explicit override (`--mutool-path`, file or dir with recursive depth-3 search).
/// 2. `%LOCALAPPDATA%\AMEBA_Studio\deps\mupdf\` (`deps_state.json` `deps.mupdf.active_version`,
///    then scanning subdirectories newest-first recursively up to depth 3).
/// 3. Executable directory and up to 4 ancestor directories (`mutool.exe`, `bin/mutool.exe`,
///    `mupdf/` recursively up to depth 3, and `deps/mupdf/`).
/// 4. System `PATH`.
pub fn discover_mutool_path(explicit: Option<&Path>) -> Option<PathBuf> {
    let deps_dir = default_ameba_deps_dir();
    let exe_dir = std::env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(Path::to_path_buf));
    let path_env = std::env::var_os("PATH");
    discover_mutool_path_in(
        explicit,
        deps_dir.as_deref(),
        exe_dir.as_deref(),
        path_env.as_deref(),
    )
}

/// Testable implementation of [`discover_mutool_path`].
pub fn discover_mutool_path_in(
    explicit: Option<&Path>,
    deps_dir: Option<&Path>,
    exe_dir: Option<&Path>,
    path_env: Option<&OsStr>,
) -> Option<PathBuf> {
    // 1. Explicit override (file or dir with recursive depth-3 search)
    if let Some(exp) = explicit {
        if exp.is_file() {
            return Some(exp.to_path_buf());
        }
        if exp.is_dir() {
            if let Some(found) = find_mutool_recursive(exp, 3) {
                return Some(found);
            }
        }
    }

    // 2. AMEBA Studio deps/mupdf/
    if let Some(deps) = deps_dir {
        if let Some(found) = find_mutool_in_deps_dir(deps) {
            return Some(found);
        }
    }

    // 3. Executable directory + up to 4 ancestors
    if let Some(dir) = exe_dir {
        for ancestor in dir.ancestors().take(5) {
            if let Some(found) = candidate_mutool_in_dir(ancestor) {
                return Some(found);
            }
            let mu_sub = ancestor.join("mupdf");
            if mu_sub.is_dir() {
                if let Some(found) = find_mutool_recursive(&mu_sub, 3) {
                    return Some(found);
                }
            }
            let deps_sub = ancestor.join("deps");
            if deps_sub.is_dir() {
                if let Some(found) = find_mutool_in_deps_dir(&deps_sub) {
                    return Some(found);
                }
            }
        }
    }

    // 4. System PATH
    if let Some(paths) = path_env {
        for dir in std::env::split_paths(paths) {
            if let Some(found) = candidate_mutool_in_dir(&dir) {
                return Some(found);
            }
        }
    }

    None
}

fn default_ameba_deps_dir() -> Option<PathBuf> {
    #[cfg(windows)]
    {
        if let Some(local_app_data) = std::env::var_os("LOCALAPPDATA") {
            return Some(
                PathBuf::from(local_app_data)
                    .join("AMEBA_Studio")
                    .join("deps"),
            );
        }
        std::env::var_os("USERPROFILE").map(|home| {
            PathBuf::from(home)
                .join("AppData")
                .join("Local")
                .join("AMEBA_Studio")
                .join("deps")
        })
    }
    #[cfg(not(windows))]
    {
        std::env::var_os("HOME").map(|home| {
            PathBuf::from(home)
                .join(".local")
                .join("share")
                .join("AMEBA_Studio")
                .join("deps")
        })
    }
}

fn find_mutool_in_deps_dir(deps_dir: &Path) -> Option<PathBuf> {
    let mu_root = deps_dir.join("mupdf");
    let state_path = deps_dir.join("deps_state.json");
    if let Ok(raw) = fs::read_to_string(&state_path) {
        if let Ok(val) = serde_json::from_str::<serde_json::Value>(&raw) {
            let active_ver = val
                .get("deps")
                .and_then(|d| d.get("mupdf"))
                .and_then(|m| m.get("active_version"))
                .and_then(serde_json::Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty());

            if let Some(ver) = active_ver {
                if !ver.contains('/') && !ver.contains('\\') && !ver.contains("..") {
                    let ver_dir = mu_root.join(ver);
                    if ver_dir.is_dir() {
                        if let Some(found) = find_mutool_recursive(&ver_dir, 3) {
                            return Some(found);
                        }
                    }
                }
            }
        }
    }

    if mu_root.is_dir() {
        if let Some(found) = find_mutool_recursive(&mu_root, 3) {
            return Some(found);
        }
    }

    None
}

fn find_mutool_recursive(dir: &Path, max_depth: usize) -> Option<PathBuf> {
    if let Some(direct) = candidate_mutool_in_dir(dir) {
        return Some(direct);
    }
    if max_depth == 0 {
        return None;
    }
    let entries = fs::read_dir(dir).ok()?;
    let mut subdirs: Vec<(Option<std::time::SystemTime>, String, PathBuf)> = entries
        .flatten()
        .filter_map(|e| {
            let path = e.path();
            if !path.is_dir() {
                return None;
            }
            let name = e.file_name().to_string_lossy().into_owned();
            let modified = e.metadata().ok().and_then(|m| m.modified().ok());
            Some((modified, name, path))
        })
        .collect();
    subdirs.sort_by(|a, b| b.0.cmp(&a.0).then_with(|| b.1.cmp(&a.1)));

    for (_, _, subdir) in subdirs {
        if let Some(found) = find_mutool_recursive(&subdir, max_depth - 1) {
            return Some(found);
        }
    }
    None
}

fn candidate_mutool_in_dir(dir: &Path) -> Option<PathBuf> {
    const REL_CANDIDATES: &[&str] = &["mutool.exe", "bin/mutool.exe", "mutool", "bin/mutool"];
    for rel in REL_CANDIDATES {
        let candidate = dir.join(rel);
        if candidate.is_file() {
            return Some(candidate);
        }
    }
    None
}

fn resolve_mutool_exe(explicit: Option<&Path>) -> Result<PathBuf> {
    discover_mutool_path(explicit)
        .ok_or_else(|| ViewerError::NeedsOptionalBackend("mupdf".to_string()))
}

struct SubprocessOutput {
    status_ok: bool,
    stdout: Vec<u8>,
    stderr: String,
}

fn run_mutool_subprocess(
    mutool_exe: &Path,
    args: &[String],
    timeout_ms: u64,
    max_stdout_bytes: usize,
    cancel: &AtomicBool,
) -> Result<SubprocessOutput> {
    let mut cmd = Command::new(mutool_exe);
    cmd.args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }

    let mut child = cmd.spawn().map_err(|e| {
        if e.kind() == std::io::ErrorKind::NotFound {
            ViewerError::NeedsOptionalBackend("mupdf".to_string())
        } else {
            ViewerError::SubprocessFailed(format!("failed to spawn mutool: {e}"))
        }
    })?;

    let mut stdout = child
        .stdout
        .take()
        .ok_or_else(|| ViewerError::SubprocessFailed("missing mutool stdout pipe".into()))?;
    let mut stderr = child.stderr.take();

    let (tx, rx) = mpsc::channel::<std::result::Result<Vec<u8>, String>>();
    let reader_handle = thread::spawn(move || {
        let mut out = Vec::new();
        let mut chunk = [0u8; 64 * 1024];
        loop {
            match stdout.read(&mut chunk) {
                Ok(0) => {
                    let _ = tx.send(Ok(out));
                    return;
                }
                Ok(n) => {
                    if out.len().saturating_add(n) > max_stdout_bytes {
                        let _ = tx.send(Err(format!(
                            "mutool stdout exceeded cap ({max_stdout_bytes} bytes)"
                        )));
                        return;
                    }
                    out.extend_from_slice(&chunk[..n]);
                }
                Err(e) => {
                    let _ = tx.send(Err(format!("mutool stdout read error: {e}")));
                    return;
                }
            }
        }
    });

    let deadline = Instant::now() + Duration::from_millis(timeout_ms);
    let stdout_bytes = loop {
        if cancel.load(Ordering::Relaxed) {
            let _ = child.kill();
            let _ = child.wait();
            let _ = reader_handle.join();
            return Err(ViewerError::Cancelled);
        }
        match rx.try_recv() {
            Ok(Ok(data)) => break data,
            Ok(Err(msg)) => {
                let _ = child.kill();
                let _ = child.wait();
                let _ = reader_handle.join();
                return Err(ViewerError::SubprocessFailed(msg));
            }
            Err(mpsc::TryRecvError::Disconnected) => {
                let _ = child.kill();
                let _ = child.wait();
                let _ = reader_handle.join();
                return Err(ViewerError::SubprocessFailed(
                    "mutool reader disconnected".into(),
                ));
            }
            Err(mpsc::TryRecvError::Empty) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    let _ = reader_handle.join();
                    return Err(ViewerError::SubprocessFailed(format!(
                        "mutool timed out after {timeout_ms} ms"
                    )));
                }
                thread::sleep(Duration::from_millis(5));
            }
        }
    };

    let status = child
        .wait()
        .map_err(|e| ViewerError::SubprocessFailed(format!("mutool wait error: {e}")))?;
    let _ = reader_handle.join();

    let mut err_text = String::new();
    if let Some(ref mut se) = stderr {
        let _ = se.take(8192).read_to_string(&mut err_text);
    }

    Ok(SubprocessOutput {
        status_ok: status.success(),
        stdout: stdout_bytes,
        stderr: err_text,
    })
}

fn is_password_error_text(stderr: &str) -> bool {
    let lower = stderr.to_ascii_lowercase();
    lower.contains("password")
        || lower.contains("encrypted")
        || lower.contains("cannot authenticate")
}

/// RAII temporary file guard for the tiny `mutool run` JS probe script.
struct TempScriptFile(PathBuf);

impl Drop for TempScriptFile {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.0);
    }
}

const MUTOOL_PROBE_JS: &str = r#"
var path = scriptArgs[0];
var pwd = scriptArgs.length > 1 ? scriptArgs[1] : "";
var doc = (typeof mupdf !== "undefined" && mupdf.Document && mupdf.Document.openDocument)
    ? mupdf.Document.openDocument(path)
    : Document.openDocument(path);
var encrypted = false;
if (doc.needsPassword()) {
    encrypted = true;
    if (!doc.authenticatePassword(pwd)) {
        print(JSON.stringify({ password_required: true }));
        quit();
    }
}
var count = doc.countPages();
var sizes = [];
for (var i = 0; i < count; i++) {
    var b = doc.loadPage(i).getBounds();
    var w = Math.abs(b[2] - b[0]);
    var h = Math.abs(b[3] - b[1]);
    sizes.push([w > 0 ? w : 612, h > 0 ? h : 792]);
}
function cleanMeta(k) {
    try {
        var v = doc.getMetaData(k);
        if (v && String(v).trim().length > 0) return String(v).trim();
    } catch (e) {}
    return null;
}
function mapOutline(items, level) {
    if (!items || !items.length) return [];
    var out = [];
    for (var i = 0; i < items.length; i++) {
        var it = items[i];
        var page = 0;
        if (typeof it.page === "number" && it.page >= 0) {
            page = it.page;
        } else if (it.uri) {
            try {
                var loc = doc.resolveLink(it.uri);
                if (typeof loc === "number" && loc >= 0) page = loc;
                else if (loc && typeof loc.page === "number" && loc.page >= 0) page = loc.page;
            } catch (e) {}
        }
        out.push({
            title: String(it.title || ""),
            page_index: page,
            level: level,
            children: mapOutline(it.down, level + 1)
        });
    }
    return out;
}
var outline = [];
try { outline = mapOutline(doc.loadOutline(), 0); } catch (e) {}
print(JSON.stringify({
    password_required: false,
    page_count: count,
    page_sizes_pt: sizes,
    metadata: {
        title: cleanMeta("info:Title"),
        author: cleanMeta("info:Author"),
        subject: cleanMeta("info:Subject"),
        creator: cleanMeta("info:Creator"),
        producer: cleanMeta("info:Producer"),
        format_version: cleanMeta("format"),
        encrypted: encrypted,
        page_count: count
    },
    outline: outline
}));
"#;

/// Probe page count, per-page `(width_pt, height_pt)`, metadata, and hierarchical outline tree
/// for any MuPDF-supported document (`.pdf`, `.xps`, `.oxps`, `.epub`, `.fb2`, `.mobi`, `.xhtml`).
///
/// Uses a single fast `mutool run` invocation (falling back to `mutool info` + `mutool pages`
/// if `mutool run` is unavailable). Returns `Err(ViewerError::PasswordRequired)` for encrypted
/// documents when `password` is missing or incorrect.
pub fn probe_mupdf_document(
    path: &Path,
    mutool_path: Option<&Path>,
    password: Option<&str>,
) -> Result<DocumentProbeResult> {
    let mutool_exe = resolve_mutool_exe(mutool_path)?;
    let cancel = AtomicBool::new(false);

    // 1. Primary path: single `mutool run` JS invocation
    let seq = TEMP_SCRIPT_COUNTER.fetch_add(1, Ordering::Relaxed);
    let script_path = std::env::temp_dir().join(format!(
        "ggu_mutool_probe_{}_{}.js",
        std::process::id(),
        seq
    ));
    if fs::write(&script_path, MUTOOL_PROBE_JS).is_ok() {
        let _guard = TempScriptFile(script_path.clone());
        let mut args = vec![
            "run".to_string(),
            script_path.to_string_lossy().into_owned(),
            path.to_string_lossy().into_owned(),
        ];
        if let Some(pwd) = password {
            args.push(pwd.to_string());
        }

        if let Ok(out) = run_mutool_subprocess(
            &mutool_exe,
            &args,
            MUTOOL_PROBE_TIMEOUT_MS,
            MUTOOL_TEXT_MAX_BYTES,
            &cancel,
        ) {
            if is_password_error_text(&out.stderr) {
                return Err(ViewerError::PasswordRequired);
            }
            if out.status_ok {
                let raw_json = String::from_utf8_lossy(&out.stdout);
                if let Some(parsed) = parse_probe_json(raw_json.trim())? {
                    return Ok(parsed);
                }
            }
        }
    }

    // 2. Fallback path: `mutool info` + `mutool pages`
    probe_mupdf_via_info_pages(&mutool_exe, path, password, &cancel)
}

#[derive(serde::Deserialize)]
struct RawProbeJson {
    #[serde(default)]
    password_required: bool,
    #[serde(default)]
    page_count: usize,
    #[serde(default)]
    page_sizes_pt: Vec<[f32; 2]>,
    #[serde(default)]
    metadata: DocumentMetadata,
    #[serde(default)]
    outline: Vec<OutlineItem>,
}

fn parse_probe_json(raw: &str) -> Result<Option<DocumentProbeResult>> {
    // Take the last JSON object line in case MuPDF emitted warnings on stdout.
    let json_line = raw
        .lines()
        .rev()
        .find(|line| line.trim_start().starts_with('{'))
        .unwrap_or(raw);
    let Ok(val) = serde_json::from_str::<RawProbeJson>(json_line) else {
        return Ok(None);
    };
    if val.password_required {
        return Err(ViewerError::PasswordRequired);
    }
    let page_sizes_pt: Vec<(f32, f32)> = val
        .page_sizes_pt
        .into_iter()
        .map(|[w, h]| (if w > 0.0 { w } else { 612.0 }, if h > 0.0 { h } else { 792.0 }))
        .collect();
    let mut metadata = val.metadata;
    metadata.page_count = val.page_count;
    Ok(Some(DocumentProbeResult {
        page_count: val.page_count,
        page_sizes_pt,
        metadata,
        outline: val.outline,
        office_doc: None,
    }))
}

fn probe_mupdf_via_info_pages(
    mutool_exe: &Path,
    path: &Path,
    password: Option<&str>,
    cancel: &AtomicBool,
) -> Result<DocumentProbeResult> {
    let mut args = vec!["pages".to_string()];
    if let Some(pwd) = password {
        args.push("-p".to_string());
        args.push(pwd.to_string());
    }
    args.push(path.to_string_lossy().into_owned());

    let out = run_mutool_subprocess(
        mutool_exe,
        &args,
        MUTOOL_PROBE_TIMEOUT_MS,
        MUTOOL_TEXT_MAX_BYTES,
        cancel,
    )?;
    if is_password_error_text(&out.stderr) {
        return Err(ViewerError::PasswordRequired);
    }
    if !out.status_ok {
        return Err(ViewerError::SubprocessFailed(format!(
            "mutool pages failed: {}",
            out.stderr.trim()
        )));
    }

    let text = String::from_utf8_lossy(&out.stdout);
    let mut sizes = Vec::new();
    for line in text.lines() {
        if let Some(pos) = line.find("MediaBox") {
            let tail = &line[pos..];
            if let (Some(l), Some(r)) = (tail.find('['), tail.find(']')) {
                let nums: Vec<f32> = tail[l + 1..r]
                    .split_whitespace()
                    .filter_map(|s| s.parse::<f32>().ok())
                    .collect();
                if nums.len() >= 4 {
                    let w = (nums[2] - nums[0]).abs().max(1.0);
                    let h = (nums[3] - nums[1]).abs().max(1.0);
                    sizes.push((w, h));
                }
            } else if tail.contains("l=") && tail.contains("r=") {
                // MuPDF 1.24+ XML format: `<MediaBox l="0" b="0" r="612" t="792" />`
                let extract_attr = |key: &str| -> Option<f32> {
                    let needle = format!("{key}=\"");
                    let start = tail.find(&needle)? + needle.len();
                    let end = tail[start..].find('"')? + start;
                    tail[start..end].parse::<f32>().ok()
                };
                if let (Some(l), Some(b), Some(r), Some(t)) = (
                    extract_attr("l"),
                    extract_attr("b"),
                    extract_attr("r"),
                    extract_attr("t"),
                ) {
                    sizes.push(((r - l).abs().max(1.0), (t - b).abs().max(1.0)));
                }
            }
        }
    }
    let page_count = sizes.len();
    let metadata = DocumentMetadata {
        page_count,
        ..Default::default()
    };
    Ok(DocumentProbeResult {
        page_count,
        page_sizes_pt: sizes,
        metadata,
        outline: Vec::new(),
        office_doc: None,
    })
}

/// Parse one or more concatenated P7 PAM frames (as emitted by `mutool draw -q -F pam -c rgba`)
/// into [`RenderedDocPage`] RGBA8 buffers with zero PNG/zlib decompression overhead.
///
/// Supports `DEPTH 4` (RGBA), `DEPTH 3` (RGB -> RGBA8), `DEPTH 2` (Gray+Alpha -> RGBA8),
/// and `DEPTH 1` (Gray -> RGBA8), with both 8-bit (`MAXVAL <= 255`) and 16-bit (`MAXVAL > 255`)
/// sample depths.
pub fn parse_pam_frames(bytes: &[u8]) -> Result<Vec<RenderedDocPage>> {
    let mut frames = Vec::new();
    let mut cursor = 0usize;

    while cursor < bytes.len() {
        while cursor < bytes.len() && bytes[cursor].is_ascii_whitespace() {
            cursor += 1;
        }
        if cursor >= bytes.len() {
            break;
        }

        if !bytes[cursor..].starts_with(b"P7") {
            return Err(ViewerError::DecodeError(format!(
                "invalid PAM magic at byte offset {cursor}"
            )));
        }

        // Locate `ENDHDR\n` (or `ENDHDR\r\n`)
        let rest = &bytes[cursor..];
        let mut line_pos = 0usize;
        let mut width: Option<u32> = None;
        let mut height: Option<u32> = None;
        let mut depth: Option<u32> = None;
        let mut maxval: u32 = 255;
        let mut found_endhdr = false;

        while line_pos < rest.len() {
            let nl_rel = rest[line_pos..]
                .iter()
                .position(|&b| b == b'\n')
                .ok_or_else(|| ViewerError::DecodeError("unterminated PAM header".into()))?;
            let line_bytes = &rest[line_pos..line_pos + nl_rel];
            line_pos += nl_rel + 1;

            let line = std::str::from_utf8(line_bytes)
                .map_err(|_| ViewerError::DecodeError("non-UTF8 PAM header".into()))?
                .trim();
            if line.is_empty() || line.starts_with('#') || line == "P7" {
                continue;
            }
            if line == "ENDHDR" {
                found_endhdr = true;
                break;
            }
            let mut parts = line.split_whitespace();
            let Some(key) = parts.next() else {
                continue;
            };
            let Some(val) = parts.next() else {
                continue;
            };
            match key {
                "WIDTH" => width = val.parse::<u32>().ok(),
                "HEIGHT" => height = val.parse::<u32>().ok(),
                "DEPTH" => depth = val.parse::<u32>().ok(),
                "MAXVAL" => {
                    if let Ok(m) = val.parse::<u32>() {
                        maxval = m;
                    }
                }
                _ => {}
            }
        }

        if !found_endhdr {
            return Err(ViewerError::DecodeError(
                "PAM header missing ENDHDR".into(),
            ));
        }

        let w = width.filter(|&v| v > 0).ok_or_else(|| {
            ViewerError::DecodeError("PAM header missing valid WIDTH".into())
        })?;
        let h = height.filter(|&v| v > 0).ok_or_else(|| {
            ViewerError::DecodeError("PAM header missing valid HEIGHT".into())
        })?;
        let d = depth.filter(|&v| matches!(v, 1..=4)).ok_or_else(|| {
            ViewerError::DecodeError("PAM header missing valid DEPTH (1..=4)".into())
        })?;

        let sample_bytes = if maxval > 255 { 2usize } else { 1usize };
        let pixel_count = (w as usize)
            .checked_mul(h as usize)
            .ok_or_else(|| ViewerError::DecodeError("PAM dimensions overflow".into()))?;
        let payload_len = pixel_count
            .checked_mul(d as usize)
            .and_then(|v| v.checked_mul(sample_bytes))
            .ok_or_else(|| ViewerError::DecodeError("PAM payload size overflow".into()))?;

        let payload_start = cursor + line_pos;
        let payload_end = payload_start
            .checked_add(payload_len)
            .ok_or_else(|| ViewerError::DecodeError("PAM offset overflow".into()))?;
        if payload_end > bytes.len() {
            return Err(ViewerError::DecodeError(format!(
                "truncated PAM payload: need {payload_len} bytes, only {} remaining",
                bytes.len().saturating_sub(payload_start)
            )));
        }
        let payload = &bytes[payload_start..payload_end];
        cursor = payload_end;

        let rgba = if sample_bytes == 1 {
            match d {
                4 => payload.to_vec(),
                3 => {
                    let mut out = Vec::with_capacity(pixel_count * 4);
                    for rgb in payload.as_chunks::<3>().0 {
                        out.extend_from_slice(&[rgb[0], rgb[1], rgb[2], 255]);
                    }
                    out
                }
                2 => {
                    let mut out = Vec::with_capacity(pixel_count * 4);
                    for ga in payload.as_chunks::<2>().0 {
                        out.extend_from_slice(&[ga[0], ga[0], ga[0], ga[1]]);
                    }
                    out
                }
                1 => {
                    let mut out = Vec::with_capacity(pixel_count * 4);
                    for &g in payload {
                        out.extend_from_slice(&[g, g, g, 255]);
                    }
                    out
                }
                _ => unreachable!(),
            }
        } else {
            // 16-bit big-endian samples -> MSB 8-bit RGBA
            let mut out = Vec::with_capacity(pixel_count * 4);
            let stride = (d as usize) * 2;
            for px in payload.chunks_exact(stride) {
                match d {
                    4 => out.extend_from_slice(&[px[0], px[2], px[4], px[6]]),
                    3 => out.extend_from_slice(&[px[0], px[2], px[4], 255]),
                    2 => out.extend_from_slice(&[px[0], px[0], px[0], px[2]]),
                    1 => out.extend_from_slice(&[px[0], px[0], px[0], 255]),
                    _ => unreachable!(),
                }
            }
            out
        };

        frames.push(RenderedDocPage {
            width: w,
            height: h,
            rgba,
        });
    }

    if frames.is_empty() {
        return Err(ViewerError::DecodeError(
            "empty PAM stream from mutool".into(),
        ));
    }

    Ok(frames)
}

/// Render one or more 0-based pages from a MuPDF document in a SINGLE `mutool draw -F pam`
/// subprocess call using raw uncompressed RGBA PAM output (zero PNG/zlib encode/decode overhead,
/// zero temp files!), applying optional dark-mode RGB inversion and `rotation_deg` (`0/90/180/270`).
#[allow(clippy::too_many_arguments)]
pub fn render_mupdf_pages_batch(
    path: &Path,
    pages_0based: &[usize],
    dpi: u16,
    invert: bool,
    rotation_deg: u16,
    mutool_path: Option<&Path>,
    password: Option<&str>,
    cancel: &AtomicBool,
) -> Result<Vec<(usize, RenderedDocPage)>> {
    if pages_0based.is_empty() {
        return Ok(Vec::new());
    }
    if cancel.load(Ordering::Relaxed) {
        return Err(ViewerError::Cancelled);
    }
    let mutool_exe = resolve_mutool_exe(mutool_path)?;
    let clamped_dpi = dpi.clamp(18, 600);
    let pages_csv = pages_0based
        .iter()
        .map(|p| p.saturating_add(1).to_string())
        .collect::<Vec<_>>()
        .join(",");

    let mut args = vec![
        "draw".to_string(),
        "-q".to_string(),
        "-F".to_string(),
        "pam".to_string(),
        "-c".to_string(),
        "rgb".to_string(),
        "-r".to_string(),
        clamped_dpi.to_string(),
    ];
    if let Some(pwd) = password {
        args.push("-p".to_string());
        args.push(pwd.to_string());
    }
    args.push("-o".to_string());
    args.push("-".to_string());
    args.push(path.to_string_lossy().into_owned());
    args.push(pages_csv);

    let out = run_mutool_subprocess(
        &mutool_exe,
        &args,
        MUTOOL_RENDER_TIMEOUT_MS,
        MUTOOL_MAX_STDOUT_BYTES,
        cancel,
    )?;

    if is_password_error_text(&out.stderr) {
        return Err(ViewerError::PasswordRequired);
    }
    if !out.status_ok || out.stdout.is_empty() {
        return Err(ViewerError::SubprocessFailed(format!(
            "mutool draw failed: {}",
            out.stderr.trim()
        )));
    }

    let raw_frames = parse_pam_frames(&out.stdout)?;
    let mut results = Vec::with_capacity(raw_frames.len());
    for (page_idx, frame) in pages_0based.iter().copied().zip(raw_frames) {
        let finalized =
            finalize_rendered_rgba(frame.width, frame.height, frame.rgba, rotation_deg, invert)?;
        results.push((page_idx, finalized));
    }
    Ok(results)
}

/// Render a single 0-based page from a MuPDF document directly from `mutool draw -F pam -o -`
/// (zero temp files, zero PNG compression), applying optional `invert` and `rotation_deg`.
#[allow(clippy::too_many_arguments)]
pub fn render_mupdf_page(
    path: &Path,
    page_index_0based: usize,
    dpi: u16,
    invert: bool,
    rotation_deg: u16,
    mutool_path: Option<&Path>,
    password: Option<&str>,
    cancel: &AtomicBool,
) -> Result<RenderedDocPage> {
    let mut batch = render_mupdf_pages_batch(
        path,
        &[page_index_0based],
        dpi,
        invert,
        rotation_deg,
        mutool_path,
        password,
        cancel,
    )?;
    batch
        .pop()
        .map(|(_, page)| page)
        .ok_or_else(|| ViewerError::DecodeError("mutool draw returned no PAM frames".into()))
}

/// Extract structured text and normalized `0.0..=1.0` line/character bounding boxes via
/// `mutool draw -q -F stext`.
pub fn extract_page_stext(
    path: &Path,
    page_index_0based: usize,
    mutool_path: Option<&Path>,
    password: Option<&str>,
) -> Result<PageTextData> {
    let mutool_exe = resolve_mutool_exe(mutool_path)?;
    let cancel = AtomicBool::new(false);
    extract_page_stext_with_exe(&mutool_exe, path, page_index_0based, password, &cancel)
}

fn extract_page_stext_with_exe(
    mutool_exe: &Path,
    path: &Path,
    page_index_0based: usize,
    password: Option<&str>,
    cancel: &AtomicBool,
) -> Result<PageTextData> {
    if cancel.load(Ordering::Relaxed) {
        return Err(ViewerError::Cancelled);
    }
    let page_1based = page_index_0based.saturating_add(1);
    let mut args = vec![
        "draw".to_string(),
        "-q".to_string(),
        "-F".to_string(),
        "stext".to_string(),
    ];
    if let Some(pwd) = password {
        args.push("-p".to_string());
        args.push(pwd.to_string());
    }
    args.push("-o".to_string());
    args.push("-".to_string());
    args.push(path.to_string_lossy().into_owned());
    args.push(page_1based.to_string());

    let out = run_mutool_subprocess(
        mutool_exe,
        &args,
        MUTOOL_PROBE_TIMEOUT_MS,
        MUTOOL_TEXT_MAX_BYTES,
        cancel,
    )?;

    if is_password_error_text(&out.stderr) {
        return Err(ViewerError::PasswordRequired);
    }
    if !out.status_ok {
        return Err(ViewerError::SubprocessFailed(format!(
            "mutool stext failed: {}",
            out.stderr.trim()
        )));
    }

    let xml = String::from_utf8_lossy(&out.stdout);
    Ok(parse_stext_xml(&xml))
}

/// Parse MuPDF `stext` XML into normalized `PageTextData`.
pub(crate) fn parse_stext_xml(xml: &str) -> PageTextData {
    let mut reader = Reader::from_str(xml);
    reader.config_mut().trim_text(false);

    let mut page_w = 612.0f32;
    let mut page_h = 792.0f32;
    let mut lines: Vec<PageTextLine> = Vec::new();
    let mut cur_line: Option<PageTextLine> = None;

    let mut buf = Vec::new();
    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref e)) => {
                let local = e.local_name();
                match local.as_ref() {
                    b"page" => {
                        let decoder = reader.decoder();
                        for attr in e.attributes().flatten() {
                            let val = attr
                                .decode_and_unescape_value(decoder)
                                .unwrap_or_default();
                            match attr.key.local_name().as_ref() {
                                b"width" => {
                                    if let Ok(w) = val.parse::<f32>() {
                                        if w > 0.0 {
                                            page_w = w;
                                        }
                                    }
                                }
                                b"height" => {
                                    if let Ok(h) = val.parse::<f32>() {
                                        if h > 0.0 {
                                            page_h = h;
                                        }
                                    }
                                }
                                _ => {}
                            }
                        }
                    }
                    b"line" => {
                        let mut bbox = SearchMatchBox {
                            x0: 0.0,
                            y0: 0.0,
                            x1: 0.0,
                            y1: 0.0,
                        };
                        for attr in e.attributes().flatten() {
                            if attr.key.local_name().as_ref() == b"bbox" {
                                let val = attr
                                    .decode_and_unescape_value(reader.decoder())
                                    .unwrap_or_default();
                                if let Some(b) = parse_bbox_norm(&val, page_w, page_h) {
                                    bbox = b;
                                }
                            }
                        }
                        cur_line = Some(PageTextLine {
                            text: String::new(),
                            x0: bbox.x0,
                            y0: bbox.y0,
                            x1: bbox.x1,
                            y1: bbox.y1,
                            char_boxes: Vec::new(),
                        });
                    }
                    b"char" => {
                        if let Some(ref mut line) = cur_line {
                            push_stext_char(line, e, reader.decoder(), page_w, page_h);
                        }
                    }
                    _ => {}
                }
            }
            Ok(Event::Empty(ref e)) => {
                if e.local_name().as_ref() == b"char" {
                    if let Some(ref mut line) = cur_line {
                        push_stext_char(line, e, reader.decoder(), page_w, page_h);
                    }
                }
            }
            Ok(Event::End(ref e)) => {
                if e.local_name().as_ref() == b"line" {
                    if let Some(line) = cur_line.take() {
                        if !line.text.is_empty() {
                            lines.push(line);
                        }
                    }
                }
            }
            Ok(Event::Eof) | Err(_) => break,
            _ => {}
        }
        buf.clear();
    }

    let plain_text = lines
        .iter()
        .map(|l| l.text.as_str())
        .collect::<Vec<_>>()
        .join("\n");

    PageTextData { plain_text, lines }
}

fn push_stext_char(
    line: &mut PageTextLine,
    e: &quick_xml::events::BytesStart<'_>,
    decoder: quick_xml::Decoder,
    page_w: f32,
    page_h: f32,
) {
    let mut ch_str: Option<String> = None;
    let mut cbox: Option<SearchMatchBox> = None;

    for attr in e.attributes().flatten() {
        let val = attr
            .decode_and_unescape_value(decoder)
            .unwrap_or_default();
        match attr.key.local_name().as_ref() {
            b"c" => ch_str = Some(val.into_owned()),
            b"quad" => cbox = parse_quad_norm(&val, page_w, page_h),
            b"bbox" if cbox.is_none() => {
                cbox = parse_bbox_norm(&val, page_w, page_h);
            }
            _ => {}
        }
    }

    if let Some(s) = ch_str {
        let fallback_box = SearchMatchBox {
            x0: line.x0,
            y0: line.y0,
            x1: line.x1,
            y1: line.y1,
        };
        let b = cbox.unwrap_or(fallback_box);
        for c in s.chars() {
            line.text.push(c);
            line.char_boxes.push(b);
        }
    }
}

fn parse_bbox_norm(s: &str, page_w: f32, page_h: f32) -> Option<SearchMatchBox> {
    let nums: Vec<f32> = s
        .split_whitespace()
        .filter_map(|p| p.parse::<f32>().ok())
        .collect();
    if nums.len() < 4 {
        return None;
    }
    let x0 = (nums[0].min(nums[2]) / page_w).clamp(0.0, 1.0);
    let y0 = (nums[1].min(nums[3]) / page_h).clamp(0.0, 1.0);
    let x1 = (nums[0].max(nums[2]) / page_w).clamp(0.0, 1.0);
    let y1 = (nums[1].max(nums[3]) / page_h).clamp(0.0, 1.0);
    Some(SearchMatchBox { x0, y0, x1, y1 })
}

fn parse_quad_norm(s: &str, page_w: f32, page_h: f32) -> Option<SearchMatchBox> {
    let nums: Vec<f32> = s
        .split_whitespace()
        .filter_map(|p| p.parse::<f32>().ok())
        .collect();
    if nums.len() < 8 {
        return None;
    }
    let xs = [nums[0], nums[2], nums[4], nums[6]];
    let ys = [nums[1], nums[3], nums[5], nums[7]];
    let x0 = xs.into_iter().fold(f32::INFINITY, f32::min);
    let x1 = xs.into_iter().fold(f32::NEG_INFINITY, f32::max);
    let y0 = ys.into_iter().fold(f32::INFINITY, f32::min);
    let y1 = ys.into_iter().fold(f32::NEG_INFINITY, f32::max);
    Some(SearchMatchBox {
        x0: (x0 / page_w).clamp(0.0, 1.0),
        y0: (y0 / page_h).clamp(0.0, 1.0),
        x1: (x1 / page_w).clamp(0.0, 1.0),
        y1: (y1 / page_h).clamp(0.0, 1.0),
    })
}

/// Cancellable `rayon`-parallelized full-document text search returning contextual snippets
/// and normalized `0.0..=1.0` [`SearchMatchBox`] highlight rectangles.
pub fn search_mupdf_document(
    path: &Path,
    query: &str,
    page_count: usize,
    mutool_path: Option<&Path>,
    password: Option<&str>,
    cancel: &AtomicBool,
) -> Result<Vec<SearchHit>> {
    let trimmed = query.trim();
    if trimmed.is_empty() || page_count == 0 {
        return Ok(Vec::new());
    }
    let mutool_exe = resolve_mutool_exe(mutool_path)?;
    let needle: Vec<char> = trimmed.to_lowercase().chars().collect();
    if needle.is_empty() {
        return Ok(Vec::new());
    }

    let results: std::result::Result<Vec<Vec<SearchHit>>, ViewerError> = (0..page_count)
        .into_par_iter()
        .map(|page_idx| {
            if cancel.load(Ordering::Relaxed) {
                return Err(ViewerError::Cancelled);
            }
            let text_data =
                extract_page_stext_with_exe(&mutool_exe, path, page_idx, password, cancel)?;
            Ok(find_hits_in_page(page_idx, &text_data, &needle))
        })
        .collect();

    if cancel.load(Ordering::Relaxed) {
        return Err(ViewerError::Cancelled);
    }

    let mut all_hits: Vec<SearchHit> = results?.into_iter().flatten().collect();
    all_hits.sort_by_key(|h| h.page_index);
    Ok(all_hits)
}

fn find_hits_in_page(page_index: usize, data: &PageTextData, needle: &[char]) -> Vec<SearchHit> {
    let mut hits = Vec::new();
    let nlen = needle.len();
    if nlen == 0 {
        return hits;
    }

    for line in &data.lines {
        let orig_chars: Vec<char> = line.text.chars().collect();
        // Map each lowercased char back to its original character index so Unicode expansion never panics.
        let mut lower_chars: Vec<char> = Vec::with_capacity(orig_chars.len());
        let mut orig_map: Vec<usize> = Vec::with_capacity(orig_chars.len());
        for (idx, &ch) in orig_chars.iter().enumerate() {
            for lc in ch.to_lowercase() {
                lower_chars.push(lc);
                orig_map.push(idx);
            }
        }

        if lower_chars.len() < nlen {
            continue;
        }

        let mut i = 0usize;
        while i + nlen <= lower_chars.len() {
            if lower_chars[i..i + nlen] == *needle {
                let start_orig = orig_map[i];
                let end_orig = orig_map[i + nlen - 1] + 1;
                let snippet_start = start_orig.saturating_sub(24);
                let snippet_end = (end_orig + 24).min(orig_chars.len());
                let snippet: String = orig_chars[snippet_start..snippet_end].iter().collect();

                let mbox = compute_span_box(line, orig_chars.len(), start_orig, end_orig);
                hits.push(SearchHit {
                    page_index,
                    snippet: snippet.trim().to_string(),
                    boxes: vec![mbox],
                    block_index: None,
                });
                i += nlen;
            } else {
                i += 1;
            }
        }
    }

    hits
}

fn compute_span_box(
    line: &PageTextLine,
    total_chars: usize,
    start_char: usize,
    end_char: usize,
) -> SearchMatchBox {
    if line.char_boxes.len() == total_chars && start_char < end_char && end_char <= total_chars {
        let mut x0 = f32::INFINITY;
        let mut y0 = f32::INFINITY;
        let mut x1 = f32::NEG_INFINITY;
        let mut y1 = f32::NEG_INFINITY;
        for b in &line.char_boxes[start_char..end_char] {
            x0 = x0.min(b.x0);
            y0 = y0.min(b.y0);
            x1 = x1.max(b.x1);
            y1 = y1.max(b.y1);
        }
        if x0.is_finite() && y0.is_finite() && x1.is_finite() && y1.is_finite() {
            return SearchMatchBox {
                x0: x0.clamp(0.0, 1.0),
                y0: y0.clamp(0.0, 1.0),
                x1: x1.clamp(0.0, 1.0),
                y1: y1.clamp(0.0, 1.0),
            };
        }
    }

    // Fallback: proportional horizontal interpolation across line bbox
    let denom = total_chars.max(1) as f32;
    let f0 = (start_char as f32 / denom).clamp(0.0, 1.0);
    let f1 = (end_char as f32 / denom).clamp(f0, 1.0);
    let span_w = (line.x1 - line.x0).max(0.0);
    SearchMatchBox {
        x0: (line.x0 + span_w * f0).clamp(0.0, 1.0),
        y0: line.y0.clamp(0.0, 1.0),
        x1: (line.x0 + span_w * f1).clamp(0.0, 1.0),
        y1: line.y1.clamp(0.0, 1.0),
    }
}
