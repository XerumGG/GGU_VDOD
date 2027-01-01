use std::ffi::OsStr;
use std::fs;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::mpsc;
use std::thread;
use std::time::{Duration, Instant};

use crate::buffer::DecodedImage;
use crate::decoders::standard::decode_png_or_apng;
use crate::decoders::DecodeOptions;
use crate::error::{Result, ViewerError};
use crate::sniff::ImageFormat;

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

/// Discover an optional ImageMagick (`magick.exe` / `magick`) binary automatically.
///
/// Search order:
/// 1. `%LOCALAPPDATA%\AMEBA_Studio\deps\imagemagick\` (honoring `deps_state.json` `active_version`
///    first, then scanning subdirectories newest-first for `magick.exe` or `bin/magick.exe`).
/// 2. System `PATH` lookup for `magick.exe` / `magick`.
pub fn discover_magick_path() -> Option<PathBuf> {
    let deps_dir = default_ameba_deps_dir();
    let path_env = std::env::var_os("PATH");
    discover_magick_path_in(deps_dir.as_deref(), path_env.as_deref())
}

/// Testable implementation of [`discover_magick_path`] accepting explicit `deps_dir` and `PATH`.
pub fn discover_magick_path_in(deps_dir: Option<&Path>, path_env: Option<&OsStr>) -> Option<PathBuf> {
    if let Some(deps) = deps_dir {
        if let Some(found) = find_magick_in_deps_dir(deps) {
            return Some(found);
        }
    }

    if let Some(paths) = path_env {
        for dir in std::env::split_paths(paths) {
            if let Some(found) = candidate_magick_in_dir(&dir) {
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
            return Some(PathBuf::from(local_app_data).join("AMEBA_Studio").join("deps"));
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

fn find_magick_in_deps_dir(deps_dir: &Path) -> Option<PathBuf> {
    let im_root = deps_dir.join("imagemagick");

    // 1. Honor `deps_state.json` active_version matching AMEBA DependencyManager schema:
    //    { "schema_version": 1, "deps": { "imagemagick": { "active_version": "..." } } }
    let state_path = deps_dir.join("deps_state.json");
    if let Ok(raw) = fs::read_to_string(&state_path) {
        if let Ok(val) = serde_json::from_str::<serde_json::Value>(&raw) {
            let active_ver = val
                .get("deps")
                .and_then(|d| d.get("imagemagick"))
                .and_then(|im| im.get("active_version"))
                .and_then(serde_json::Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty());

            if let Some(ver) = active_ver {
                // Reject any traversal segments inside version name
                if !ver.contains('/') && !ver.contains('\\') && !ver.contains("..") {
                    let ver_dir = im_root.join(ver);
                    if let Some(found) = candidate_magick_in_dir(&ver_dir) {
                        return Some(found);
                    }
                }
            }
        }
    }

    // 2. Scan `<deps_dir>/imagemagick/` subdirectories newest-first (by mtime, then name desc)
    if let Ok(entries) = fs::read_dir(&im_root) {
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
            if let Some(found) = candidate_magick_in_dir(&subdir) {
                return Some(found);
            }
        }
    }

    // 3. Direct install inside `<deps_dir>/imagemagick/`
    candidate_magick_in_dir(&im_root)
}

fn candidate_magick_in_dir(dir: &Path) -> Option<PathBuf> {
    const REL_CANDIDATES: &[&str] = &[
        "magick.exe",
        "bin/magick.exe",
        "magick",
        "bin/magick",
    ];
    for rel in REL_CANDIDATES {
        let candidate = dir.join(rel);
        if candidate.is_file() {
            return Some(candidate);
        }
    }
    None
}

/// Build format-aware `magick.exe` CLI arguments.
///
/// * Layered containers (`.xcf`, `.psb`): passes `-layers merge` so multi-layer files flatten cleanly.
/// * Medical scans (`.dcm`, `.dicom`): passes `[0]` + `-auto-level` so 12/16-bit grayscale normalizes.
/// * Multi-page / pyramid / default (`.ptif`, `.tiff64`, `.mpo`, etc.): selects frame `[0]`.
pub fn build_magick_args(path: &Path, original_format: ImageFormat) -> Vec<String> {
    let raw = path.display().to_string();
    match original_format {
        ImageFormat::Xcf | ImageFormat::Psb => vec![
            "-background".into(),
            "none".into(),
            raw,
            "-layers".into(),
            "merge".into(),
            "-auto-orient".into(),
            "png:-".into(),
        ],
        ImageFormat::Dcm => vec![
            "-background".into(),
            "none".into(),
            format!("{raw}[0]"),
            "-auto-level".into(),
            "-auto-orient".into(),
            "png:-".into(),
        ],
        _ => vec![
            "-background".into(),
            "none".into(),
            format!("{raw}[0]"),
            "-auto-orient".into(),
            "png:-".into(),
        ],
    }
}

/// Optional Layer B ImageMagick subprocess fallback.
///
/// Uses `options.magick_path` if provided and existing, otherwise auto-discovers via
/// [`discover_magick_path`]. Uses [`build_magick_args`] for format-specific flags (`-layers merge`
/// for `.xcf`/`.psb`, `-auto-level` for `.dcm`/`.dicom`, `[0]` for `.ptif`/`.tiff64`/`.mpo`/etc.)
/// piping stdout with a strict timeout, maximum byte cap, and `CREATE_NO_WINDOW` on Windows.
/// Never crashes if `magick` is absent — returns
/// `ViewerError::NeedsOptionalBackend("imagemagick".into())`.
pub fn decode_with_magick(
    path: &Path,
    original_format: ImageFormat,
    options: &DecodeOptions,
) -> Result<DecodedImage> {
    let discovered;
    let magick_exe = match options.magick_path.as_deref().filter(|p| p.is_file()) {
        Some(explicit) => explicit,
        None => {
            discovered = discover_magick_path();
            match discovered.as_deref() {
                Some(auto) => auto,
                None => return Err(ViewerError::NeedsOptionalBackend("imagemagick".into())),
            }
        }
    };

    let args = build_magick_args(path, original_format);
    let mut cmd = Command::new(magick_exe);
    cmd.args(&args)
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
            ViewerError::NeedsOptionalBackend("imagemagick".into())
        } else {
            ViewerError::SubprocessFailed(format!("failed to spawn magick: {e}"))
        }
    })?;

    let mut stdout = child
        .stdout
        .take()
        .ok_or_else(|| ViewerError::SubprocessFailed("missing magick stdout pipe".into()))?;
    let mut stderr = child.stderr.take();

    let max_bytes = options.magick_max_stdout_bytes;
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
                    if out.len().saturating_add(n) > max_bytes {
                        let _ = tx.send(Err(format!(
                            "magick stdout exceeded safety cap ({max_bytes} bytes)"
                        )));
                        return;
                    }
                    out.extend_from_slice(&chunk[..n]);
                }
                Err(e) => {
                    let _ = tx.send(Err(format!("magick stdout read error: {e}")));
                    return;
                }
            }
        }
    });

    let deadline = Instant::now() + Duration::from_millis(options.magick_timeout_ms.max(500));

    let png_bytes = loop {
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
                    "magick reader disconnected unexpectedly".into(),
                ));
            }
            Err(mpsc::TryRecvError::Empty) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    let _ = reader_handle.join();
                    return Err(ViewerError::SubprocessFailed(format!(
                        "magick timed out after {} ms",
                        options.magick_timeout_ms
                    )));
                }
                thread::sleep(Duration::from_millis(10));
            }
        }
    };

    let status = child
        .wait()
        .map_err(|e| ViewerError::SubprocessFailed(format!("magick wait error: {e}")))?;
    let _ = reader_handle.join();

    if !status.success() {
        let mut err_text = String::new();
        if let Some(ref mut se) = stderr {
            let _ = se.take(4096).read_to_string(&mut err_text);
        }
        return Err(ViewerError::SubprocessFailed(format!(
            "magick exited with {status}: {}",
            err_text.trim()
        )));
    }

    let mut decoded = decode_png_or_apng(&png_bytes, ImageFormat::Png)?;
    decoded.format = original_format;
    Ok(decoded)
}
