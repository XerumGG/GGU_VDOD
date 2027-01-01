use std::ffi::OsStr;
use std::fs;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc;
use std::thread;
use std::time::{Duration, Instant};

use crate::buffer::PixelBuffer;
use crate::decoders::magick_fallback::discover_magick_path;
use crate::decoders::standard::decode_png_or_apng;
use crate::decoders::{decode_bytes, DecodeOptions};
use crate::document::{
    finalize_rendered_rgba, DocumentMetadata, DocumentProbeResult, RenderedDocPage,
};
use crate::error::{Result, ViewerError};
use crate::sniff::ImageFormat;

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

const EXTRA_RENDER_TIMEOUT_MS: u64 = 30_000;
const EXTRA_MAX_STDOUT_BYTES: usize = 128 * 1024 * 1024;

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

fn find_binary_recursive(dir: &Path, candidates: &[&str], max_depth: usize) -> Option<PathBuf> {
    for rel in candidates {
        let p = dir.join(rel);
        if p.is_file() {
            return Some(p);
        }
    }
    if max_depth == 0 {
        return None;
    }
    let entries = fs::read_dir(dir).ok()?;
    for entry in entries.flatten() {
        let p = entry.path();
        if p.is_dir() {
            if let Some(found) = find_binary_recursive(&p, candidates, max_depth - 1) {
                return Some(found);
            }
        }
    }
    None
}

/// Auto-discover optional DjVuLibre (`ddjvu.exe` / `ddjvu`) binary.
pub fn discover_ddjvu_path(explicit: Option<&Path>) -> Option<PathBuf> {
    let deps_dir = default_ameba_deps_dir();
    let path_env = std::env::var_os("PATH");
    discover_ddjvu_path_in(explicit, deps_dir.as_deref(), path_env.as_deref())
}

/// Testable implementation of [`discover_ddjvu_path`].
pub fn discover_ddjvu_path_in(
    explicit: Option<&Path>,
    deps_dir: Option<&Path>,
    path_env: Option<&OsStr>,
) -> Option<PathBuf> {
    const CANDIDATES: &[&str] = &["ddjvu.exe", "bin/ddjvu.exe", "ddjvu", "bin/ddjvu"];
    if let Some(exp) = explicit {
        if exp.is_file() {
            return Some(exp.to_path_buf());
        }
        if exp.is_dir() {
            if let Some(found) = find_binary_recursive(exp, CANDIDATES, 3) {
                return Some(found);
            }
        }
    }
    if let Some(deps) = deps_dir {
        let root = deps.join("djvulibre");
        if root.is_dir() {
            if let Some(found) = find_binary_recursive(&root, CANDIDATES, 3) {
                return Some(found);
            }
        }
    }
    if let Some(paths) = path_env {
        for dir in std::env::split_paths(paths) {
            for rel in CANDIDATES {
                let p = dir.join(rel);
                if p.is_file() {
                    return Some(p);
                }
            }
        }
    }
    None
}

/// Auto-discover optional Ghostscript (`gswin64c.exe` / `gswin32c.exe` / `gs`) binary.
pub fn discover_gs_path(explicit: Option<&Path>) -> Option<PathBuf> {
    let deps_dir = default_ameba_deps_dir();
    let path_env = std::env::var_os("PATH");
    discover_gs_path_in(explicit, deps_dir.as_deref(), path_env.as_deref())
}

/// Testable implementation of [`discover_gs_path`].
pub fn discover_gs_path_in(
    explicit: Option<&Path>,
    deps_dir: Option<&Path>,
    path_env: Option<&OsStr>,
) -> Option<PathBuf> {
    const CANDIDATES: &[&str] = &[
        "gswin64c.exe",
        "bin/gswin64c.exe",
        "gswin32c.exe",
        "bin/gswin32c.exe",
        "gs",
        "bin/gs",
    ];
    if let Some(exp) = explicit {
        if exp.is_file() {
            return Some(exp.to_path_buf());
        }
        if exp.is_dir() {
            if let Some(found) = find_binary_recursive(exp, CANDIDATES, 3) {
                return Some(found);
            }
        }
    }
    if let Some(deps) = deps_dir {
        let root = deps.join("ghostscript");
        if root.is_dir() {
            if let Some(found) = find_binary_recursive(&root, CANDIDATES, 3) {
                return Some(found);
            }
        }
    }
    if let Some(paths) = path_env {
        for dir in std::env::split_paths(paths) {
            for rel in CANDIDATES {
                let p = dir.join(rel);
                if p.is_file() {
                    return Some(p);
                }
            }
        }
    }
    None
}

fn spawn_pipe_stdout(
    exe: &Path,
    args: &[String],
    backend_name: &str,
    cancel: &AtomicBool,
) -> Result<Vec<u8>> {
    if cancel.load(Ordering::Relaxed) {
        return Err(ViewerError::Cancelled);
    }

    let mut cmd = Command::new(exe);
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
            ViewerError::NeedsOptionalBackend(backend_name.to_string())
        } else {
            ViewerError::SubprocessFailed(format!("failed to spawn {backend_name}: {e}"))
        }
    })?;

    let mut stdout = child
        .stdout
        .take()
        .ok_or_else(|| ViewerError::SubprocessFailed(format!("missing {backend_name} stdout")))?;
    let mut stderr = child.stderr.take();

    let (tx, rx) = mpsc::channel::<std::result::Result<Vec<u8>, String>>();
    let reader = thread::spawn(move || {
        let mut out = Vec::new();
        let mut chunk = [0u8; 64 * 1024];
        loop {
            match stdout.read(&mut chunk) {
                Ok(0) => {
                    let _ = tx.send(Ok(out));
                    return;
                }
                Ok(n) => {
                    if out.len().saturating_add(n) > EXTRA_MAX_STDOUT_BYTES {
                        let _ = tx.send(Err("subprocess stdout exceeded byte cap".into()));
                        return;
                    }
                    out.extend_from_slice(&chunk[..n]);
                }
                Err(e) => {
                    let _ = tx.send(Err(format!("stdout read error: {e}")));
                    return;
                }
            }
        }
    });

    let deadline = Instant::now() + Duration::from_millis(EXTRA_RENDER_TIMEOUT_MS);
    let data = loop {
        if cancel.load(Ordering::Relaxed) {
            let _ = child.kill();
            let _ = child.wait();
            let _ = reader.join();
            return Err(ViewerError::Cancelled);
        }
        match rx.try_recv() {
            Ok(Ok(bytes)) => break bytes,
            Ok(Err(msg)) => {
                let _ = child.kill();
                let _ = child.wait();
                let _ = reader.join();
                return Err(ViewerError::SubprocessFailed(msg));
            }
            Err(mpsc::TryRecvError::Disconnected) => {
                let _ = child.kill();
                let _ = child.wait();
                let _ = reader.join();
                return Err(ViewerError::SubprocessFailed(
                    "subprocess reader disconnected".into(),
                ));
            }
            Err(mpsc::TryRecvError::Empty) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    let _ = reader.join();
                    return Err(ViewerError::SubprocessFailed(format!(
                        "{backend_name} timed out"
                    )));
                }
                thread::sleep(Duration::from_millis(5));
            }
        }
    };

    let status = child
        .wait()
        .map_err(|e| ViewerError::SubprocessFailed(format!("{backend_name} wait error: {e}")))?;
    let _ = reader.join();

    if !status.success() || data.is_empty() {
        let mut err = String::new();
        if let Some(ref mut se) = stderr {
            let _ = se.take(4096).read_to_string(&mut err);
        }
        return Err(ViewerError::SubprocessFailed(format!(
            "{backend_name} failed: {}",
            err.trim()
        )));
    }
    Ok(data)
}

/// Probe a `.djvu`/`.djv` document. Returns `NeedsOptionalBackend("djvulibre")` if `ddjvu` is absent.
pub fn probe_djvu_document(path: &Path) -> Result<DocumentProbeResult> {
    let ddjvu = discover_ddjvu_path(None)
        .ok_or_else(|| ViewerError::NeedsOptionalBackend("djvulibre".to_string()))?;

    let mut page_count = 1usize;
    if let Some(parent) = ddjvu.parent() {
        for cand in ["djvused.exe", "djvused"] {
            let djvused = parent.join(cand);
            if djvused.is_file() {
                let cancel = AtomicBool::new(false);
                if let Ok(out) = spawn_pipe_stdout(
                    &djvused,
                    &[
                        path.to_string_lossy().into_owned(),
                        "-e".to_string(),
                        "n".to_string(),
                    ],
                    "djvulibre",
                    &cancel,
                ) {
                    if let Ok(n) = String::from_utf8_lossy(&out).trim().parse::<usize>() {
                        page_count = n.max(1);
                    }
                }
                break;
            }
        }
    }

    let metadata = DocumentMetadata {
        title: path
            .file_stem()
            .and_then(|s| s.to_str())
            .map(ToString::to_string),
        format_version: Some("DjVu".to_string()),
        page_count,
        ..Default::default()
    };

    Ok(DocumentProbeResult {
        page_count,
        page_sizes_pt: vec![(612.0, 792.0); page_count],
        metadata,
        outline: Vec::new(),
        office_doc: None,
    })
}

/// Render a 0-based `.djvu`/`.djv` page via `ddjvu -format=ppm -page=<N>`, returning
/// `ViewerError::NeedsOptionalBackend("djvulibre")` cleanly when `ddjvu` is absent.
pub fn render_djvu_page(
    path: &Path,
    page_index_0based: usize,
    rotation_deg: u16,
    invert: bool,
    cancel: &AtomicBool,
) -> Result<RenderedDocPage> {
    let ddjvu = discover_ddjvu_path(None)
        .ok_or_else(|| ViewerError::NeedsOptionalBackend("djvulibre".to_string()))?;
    let page_1based = page_index_0based.saturating_add(1);
    let args = vec![
        "-format=ppm".to_string(),
        format!("-page={page_1based}"),
        path.to_string_lossy().into_owned(),
    ];
    let ppm = spawn_pipe_stdout(&ddjvu, &args, "djvulibre", cancel)?;
    let decoded = decode_bytes(&ppm, Some(Path::new("page.ppm")), &DecodeOptions::default())?;
    match decoded.buffer {
        PixelBuffer::Rgba8 {
            width,
            height,
            data,
        } => finalize_rendered_rgba(width, height, data, rotation_deg, invert),
        PixelBuffer::Rgba32F { .. } => Err(ViewerError::DecodeError(
            "unexpected float PPM output from ddjvu".into(),
        )),
    }
}

/// Probe a `.ps`/`.eps` document. Requires Ghostscript (`gswin64c.exe`/`gswin32c.exe`/`gs`),
/// otherwise returns `ViewerError::NeedsOptionalBackend("ghostscript")`.
pub fn probe_ps_eps_document(path: &Path) -> Result<DocumentProbeResult> {
    let _gs = discover_gs_path(None)
        .ok_or_else(|| ViewerError::NeedsOptionalBackend("ghostscript".to_string()))?;

    let metadata = DocumentMetadata {
        title: path
            .file_stem()
            .and_then(|s| s.to_str())
            .map(ToString::to_string),
        format_version: Some("PostScript".to_string()),
        page_count: 1,
        ..Default::default()
    };

    Ok(DocumentProbeResult {
        page_count: 1,
        page_sizes_pt: vec![(612.0, 792.0)],
        metadata,
        outline: Vec::new(),
        office_doc: None,
    })
}

/// Render a 0-based `.ps`/`.eps` page via Ghostscript (falling back to `magick` if GS is installed),
/// returning `ViewerError::NeedsOptionalBackend("ghostscript")` cleanly when Ghostscript is absent.
pub fn render_ps_eps_page(
    path: &Path,
    page_index_0based: usize,
    dpi: u16,
    rotation_deg: u16,
    invert: bool,
    cancel: &AtomicBool,
) -> Result<RenderedDocPage> {
    let gs = discover_gs_path(None)
        .ok_or_else(|| ViewerError::NeedsOptionalBackend("ghostscript".to_string()))?;
    let clamped_dpi = dpi.clamp(18, 600);
    let page_1based = page_index_0based.saturating_add(1);

    let gs_args = vec![
        "-q".to_string(),
        "-dNOPAUSE".to_string(),
        "-dBATCH".to_string(),
        "-dSAFER".to_string(),
        "-sDEVICE=png16m".to_string(),
        format!("-r{clamped_dpi}"),
        format!("-dFirstPage={page_1based}"),
        format!("-dLastPage={page_1based}"),
        "-sOutputFile=-".to_string(),
        path.to_string_lossy().into_owned(),
    ];

    let png_bytes = match spawn_pipe_stdout(&gs, &gs_args, "ghostscript", cancel) {
        Ok(bytes) => bytes,
        Err(gs_err) => {
            if let Some(magick) = discover_magick_path() {
                let raw = path.to_string_lossy().into_owned();
                let m_args = vec![
                    "-density".to_string(),
                    clamped_dpi.to_string(),
                    format!("{raw}[{page_index_0based}]"),
                    "png:-".to_string(),
                ];
                spawn_pipe_stdout(&magick, &m_args, "imagemagick", cancel).map_err(|_| gs_err)?
            } else {
                return Err(gs_err);
            }
        }
    };

    let decoded = decode_png_or_apng(&png_bytes, ImageFormat::Png)?;
    match decoded.buffer {
        PixelBuffer::Rgba8 {
            width,
            height,
            data,
        } => finalize_rendered_rgba(width, height, data, rotation_deg, invert),
        PixelBuffer::Rgba32F { .. } => Err(ViewerError::DecodeError(
            "unexpected float PNG output from ghostscript".into(),
        )),
    }
}
