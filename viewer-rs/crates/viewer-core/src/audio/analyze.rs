use std::collections::{HashMap, VecDeque};
use std::ffi::OsStr;
use std::fs;
use std::io::{Cursor, Read};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{mpsc, Arc};
use std::thread;
use std::time::{Duration, Instant};

use rustfft::num_complex::Complex32;
use rustfft::FftPlanner;
use symphonia::core::audio::SampleBuffer;
use symphonia::core::codecs::{DecoderOptions, CODEC_TYPE_NULL};
use symphonia::core::formats::FormatOptions;
use symphonia::core::io::MediaSourceStream;
use symphonia::core::meta::MetadataOptions;
use symphonia::core::probe::Hint;

use crate::audio::tags::read_audio_metadata;
use crate::audio::{AudioAnalysis, AudioMetadata};
use crate::cache::TabId;
use crate::error::{Result, ViewerError};

/// Number of waveform `(min, max)` peak buckets computed per track.
pub const WAVEFORM_BUCKETS: usize = 2048;
/// Number of spectrogram time slices across the track duration.
pub const SPECTROGRAM_SLICES: usize = 512;
/// Number of log-spaced spectrogram frequency bins (`20 Hz .. 20 kHz`).
pub const SPECTROGRAM_BINS: usize = 128;
/// Default byte budget for [`AudioAnalysisCache`] (64 MiB).
pub const DEFAULT_AUDIO_ANALYSIS_CACHE_BYTES: usize = 64 * 1024 * 1024;

const FFT_SIZE: usize = 2048;
const MAX_FFMPEG_PCM_BYTES: usize = 256 * 1024 * 1024; // ~25 min stereo f32le @ 44.1 kHz
const FFMPEG_TIMEOUT_MS: u64 = 60_000;
const MAX_STREAM_PEAK_BUCKETS: usize = WAVEFORM_BUCKETS * 2;
const MAX_STREAM_SPEC_SLICES: usize = SPECTROGRAM_SLICES * 2;

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

/// Auto-discover an optional `ffmpeg` (`ffmpeg.exe` / `ffmpeg`) binary for fallback decoding
/// of exotic audio formats (`.ape`, `.wma`, `.dsf`, `.dff`, `.wv`, `.mpc`, `.mod`, `.xm`, `.it`,
/// `.s3m`, `.ac3`, `.dts`, `.amr`).
///
/// Priority order:
/// 1. Explicit override (`--ffmpeg-path`, file or dir with recursive depth-3 search).
/// 2. `%LOCALAPPDATA%\AMEBA_Studio\deps\ffmpeg\` (honoring `deps_state.json` `deps.ffmpeg.active_version`,
///    then scanning subdirectories newest-first recursively up to depth 3).
/// 3. Executable directory and up to 4 ancestor directories (checking `ffmpeg.exe`, `bin/ffmpeg.exe`,
///    `ffmpeg/` recursively up to depth 3, and `deps/ffmpeg/` — covers `D:\GGU_VDOD\ffmpeg\ffmpeg.exe`
///    when running from `viewer-rs\target\release\GGU_Viewer.exe`).
/// 4. System `PATH`.
pub fn discover_ffmpeg_path(explicit: Option<&Path>) -> Option<PathBuf> {
    let deps_dir = default_ameba_deps_dir();
    let exe_dir = std::env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(Path::to_path_buf));
    let path_env = std::env::var_os("PATH");
    discover_ffmpeg_path_in(
        explicit,
        deps_dir.as_deref(),
        exe_dir.as_deref(),
        path_env.as_deref(),
    )
}

/// Testable implementation of [`discover_ffmpeg_path`].
pub fn discover_ffmpeg_path_in(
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
            if let Some(found) = find_ffmpeg_recursive(exp, 3) {
                return Some(found);
            }
        }
    }

    // 2. AMEBA Studio deps/ffmpeg/
    if let Some(deps) = deps_dir {
        if let Some(found) = find_ffmpeg_in_deps_dir(deps) {
            return Some(found);
        }
    }

    // 3. Executable directory + up to 4 ancestors (covers repo/app ffmpeg/ and deps/ffmpeg/)
    if let Some(dir) = exe_dir {
        for ancestor in dir.ancestors().take(5) {
            if let Some(found) = candidate_ffmpeg_in_dir(ancestor) {
                return Some(found);
            }
            let ff_sub = ancestor.join("ffmpeg");
            if ff_sub.is_dir() {
                if let Some(found) = find_ffmpeg_recursive(&ff_sub, 3) {
                    return Some(found);
                }
            }
            let deps_sub = ancestor.join("deps");
            if deps_sub.is_dir() {
                if let Some(found) = find_ffmpeg_in_deps_dir(&deps_sub) {
                    return Some(found);
                }
            }
        }
    }

    // 4. System PATH
    if let Some(paths) = path_env {
        for dir in std::env::split_paths(paths) {
            if let Some(found) = candidate_ffmpeg_in_dir(&dir) {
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

fn find_ffmpeg_in_deps_dir(deps_dir: &Path) -> Option<PathBuf> {
    let ff_root = deps_dir.join("ffmpeg");
    let state_path = deps_dir.join("deps_state.json");
    if let Ok(raw) = fs::read_to_string(&state_path) {
        if let Ok(val) = serde_json::from_str::<serde_json::Value>(&raw) {
            let active_ver = val
                .get("deps")
                .and_then(|d| d.get("ffmpeg"))
                .and_then(|f| f.get("active_version"))
                .and_then(serde_json::Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty());

            if let Some(ver) = active_ver {
                if !ver.contains('/') && !ver.contains('\\') && !ver.contains("..") {
                    let ver_dir = ff_root.join(ver);
                    if ver_dir.is_dir() {
                        if let Some(found) = find_ffmpeg_recursive(&ver_dir, 3) {
                            return Some(found);
                        }
                    }
                }
            }
        }
    }

    if ff_root.is_dir() {
        if let Some(found) = find_ffmpeg_recursive(&ff_root, 3) {
            return Some(found);
        }
    }

    None
}

fn find_ffmpeg_recursive(dir: &Path, max_depth: usize) -> Option<PathBuf> {
    if let Some(direct) = candidate_ffmpeg_in_dir(dir) {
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
        if let Some(found) = find_ffmpeg_recursive(&subdir, max_depth - 1) {
            return Some(found);
        }
    }
    None
}

fn candidate_ffmpeg_in_dir(dir: &Path) -> Option<PathBuf> {
    const REL_CANDIDATES: &[&str] = &[
        "ffmpeg.exe",
        "bin/ffmpeg.exe",
        "ffmpeg",
        "bin/ffmpeg",
    ];
    for rel in REL_CANDIDATES {
        let candidate = dir.join(rel);
        if candidate.is_file() {
            return Some(candidate);
        }
    }
    None
}

/// Map a normalized spectrogram magnitude byte (`0..=255` representing `-96..0 dB`) to an
/// opaque RGBA8 color using a perceptual Spek/Magma ramp (void black -> indigo -> violet ->
/// magenta -> orange -> amber -> yellow-white).
pub fn spectrogram_palette_rgba(value: u8) -> [u8; 4] {
    // 7 perceptual control stops across [0.0, 1.0]
    const STOPS: &[(f32, [f32; 3])] = &[
        (0.00, [4.0, 3.0, 10.0]),
        (0.18, [26.0, 12.0, 68.0]),
        (0.38, [88.0, 22.0, 124.0]),
        (0.58, [168.0, 42.0, 114.0]),
        (0.76, [232.0, 96.0, 48.0]),
        (0.90, [252.0, 184.0, 62.0]),
        (1.00, [254.0, 250.0, 206.0]),
    ];

    let t = (value as f32) / 255.0;
    let mut lo = STOPS[0];
    let mut hi = STOPS[STOPS.len() - 1];
    for pair in STOPS.windows(2) {
        if t >= pair[0].0 && t <= pair[1].0 {
            lo = pair[0];
            hi = pair[1];
            break;
        }
    }
    let span = (hi.0 - lo.0).max(1e-6);
    let f = ((t - lo.0) / span).clamp(0.0, 1.0);
    let lerp = |a: f32, b: f32| -> u8 { (a + (b - a) * f).round().clamp(0.0, 255.0) as u8 };
    [
        lerp(lo.1[0], hi.1[0]),
        lerp(lo.1[1], hi.1[1]),
        lerp(lo.1[2], hi.1[2]),
        255,
    ]
}

/// Pre-bake an [`AudioAnalysis`] spectrogram matrix (`SPECTROGRAM_SLICES x SPECTROGRAM_BINS`)
/// into a row-major `Rgba8` pixel buffer `(width, height, rgba)`.
///
/// Orientation: **`y = 0` is the highest frequency bin (~20 kHz)** and
/// **`y = height - 1` is the lowest frequency bin (~20 Hz)**; `x` advances chronologically
/// from `0` to `width - 1`. Use [`slice_spectrogram_rgba`] to crop a horizontal column range
/// `[start_col..end_col)` cleanly when zoomed/panned.
pub fn render_spectrogram_rgba(analysis: &AudioAnalysis) -> (u32, u32, Vec<u8>) {
    let width = SPECTROGRAM_SLICES;
    let height = SPECTROGRAM_BINS;
    let mut rgba = vec![0u8; width * height * 4];
    let spec = &analysis.spectrogram;

    for col in 0..width {
        let src_col = col * height;
        for row in 0..height {
            // Flip Y so highest frequency bin sits at row 0 (top) and lowest sits at height - 1 (bottom).
            let bin = (height - 1) - row;
            let val = spec.get(src_col + bin).copied().unwrap_or(0);
            let px = spectrogram_palette_rgba(val);
            let dst = (row * width + col) * 4;
            rgba[dst..dst + 4].copy_from_slice(&px);
        }
    }

    (width as u32, height as u32, rgba)
}

/// Slice a horizontal column range `[start_col..end_col)` from a row-major RGBA8 spectrogram
/// buffer produced by [`render_spectrogram_rgba`], returning `(slice_width, height, rgba)`.
pub fn slice_spectrogram_rgba(
    width: u32,
    height: u32,
    rgba: &[u8],
    start_col: u32,
    end_col: u32,
) -> (u32, u32, Vec<u8>) {
    if width == 0 || height == 0 || rgba.len() < (width as usize) * (height as usize) * 4 {
        return (0, 0, Vec::new());
    }
    let s = start_col.min(width.saturating_sub(1));
    let e = end_col.clamp(s.saturating_add(1), width);
    let slice_w = e - s;
    let mut out = Vec::with_capacity((slice_w as usize) * (height as usize) * 4);
    let row_stride = (width as usize) * 4;
    let x0 = (s as usize) * 4;
    let x1 = (e as usize) * 4;
    for row in 0..height as usize {
        let base = row * row_stride;
        out.extend_from_slice(&rgba[base + x0..base + x1]);
    }
    (slice_w, height, out)
}

/// Analyze an audio file into waveform peaks (`2048` buckets), log-frequency spectrogram
/// (`512x128`), and loudness metrics (`peak_dbfs`, `rms_dbfs`, `integrated_lufs`,
/// `dynamic_range_db`, `clipped_samples`).
///
/// Uses pure-Rust `symphonia` + `rustfft` first, falling back to optional Layer B `ffmpeg`
/// (auto-discovered via [`discover_ffmpeg_path`]) if `symphonia` cannot decode the codec.
pub fn analyze_audio_file(
    path: &Path,
    ffmpeg_path: Option<&Path>,
    cancel: &AtomicBool,
) -> Result<AudioAnalysis> {
    if cancel.load(Ordering::Relaxed) {
        return Err(ViewerError::Cancelled);
    }

    match analyze_via_symphonia(path, cancel) {
        Ok(analysis) => Ok(analysis),
        Err(ViewerError::Cancelled) => Err(ViewerError::Cancelled),
        Err(_sym_err) => analyze_via_ffmpeg(path, ffmpeg_path, cancel),
    }
}

fn analyze_via_symphonia(path: &Path, cancel: &AtomicBool) -> Result<AudioAnalysis> {
    // Open, read all bytes into memory, and drop the Windows file handle immediately (`WinError 32` safe).
    let bytes = fs::read(path)?;
    if cancel.load(Ordering::Relaxed) {
        return Err(ViewerError::Cancelled);
    }

    let mss = MediaSourceStream::new(Box::new(Cursor::new(bytes)), Default::default());
    let mut hint = Hint::new();
    if let Some(ext) = path.extension().and_then(|e| e.to_str()) {
        hint.with_extension(ext);
    }

    let probed = symphonia::default::get_probe()
        .format(
            &hint,
            mss,
            &FormatOptions::default(),
            &MetadataOptions::default(),
        )
        .map_err(|e| ViewerError::DecodeError(format!("symphonia probe error: {e}")))?;

    let mut format = probed.format;
    let track = format
        .tracks()
        .iter()
        .find(|t| t.codec_params.codec != CODEC_TYPE_NULL)
        .ok_or_else(|| ViewerError::DecodeError("no supported audio track found".into()))?;

    let track_id = track.id;
    let sample_rate = track.codec_params.sample_rate.unwrap_or(44_100).max(1);
    let channels = track
        .codec_params
        .channels
        .map(|c| c.count() as u16)
        .unwrap_or(2)
        .max(1);
    let n_frames_hint = track.codec_params.n_frames;

    let mut decoder = symphonia::default::get_codecs()
        .make(&track.codec_params, &DecoderOptions::default())
        .map_err(|e| ViewerError::DecodeError(format!("symphonia decoder error: {e}")))?;

    let mut acc = AudioAccumulator::new(sample_rate, channels, n_frames_hint);
    let mut sample_buf: Option<SampleBuffer<f32>> = None;

    loop {
        if cancel.load(Ordering::Relaxed) {
            return Err(ViewerError::Cancelled);
        }

        let packet = match format.next_packet() {
            Ok(pkt) => pkt,
            Err(symphonia::core::errors::Error::IoError(ref io_err))
                if io_err.kind() == std::io::ErrorKind::UnexpectedEof =>
            {
                break;
            }
            Err(symphonia::core::errors::Error::ResetRequired) => break,
            Err(_) => break,
        };

        if packet.track_id() != track_id {
            continue;
        }

        let decoded = match decoder.decode(&packet) {
            Ok(buf) => buf,
            Err(symphonia::core::errors::Error::DecodeError(_)) => continue,
            Err(symphonia::core::errors::Error::IoError(_)) => break,
            Err(_) => break,
        };

        let spec = *decoded.spec();
        let ch = spec.channels.count().max(1);
        let frames = decoded.frames();
        if frames == 0 {
            continue;
        }

        let buf = sample_buf.get_or_insert_with(|| SampleBuffer::<f32>::new(decoded.capacity() as u64, spec));
        if buf.capacity() < decoded.capacity() {
            *buf = SampleBuffer::<f32>::new(decoded.capacity() as u64, spec);
        }
        buf.copy_interleaved_ref(decoded);
        let samples = buf.samples();
        acc.push_interleaved(&samples[..frames * ch], ch);
    }

    Ok(acc.finish(false))
}

fn analyze_via_ffmpeg(
    path: &Path,
    explicit_ffmpeg: Option<&Path>,
    cancel: &AtomicBool,
) -> Result<AudioAnalysis> {
    let ffmpeg_exe = discover_ffmpeg_path(explicit_ffmpeg)
        .ok_or_else(|| ViewerError::NeedsOptionalBackend("ffmpeg".to_string()))?;

    let mut cmd = Command::new(&ffmpeg_exe);
    cmd.arg("-v")
        .arg("error")
        .arg("-i")
        .arg(path)
        .arg("-f")
        .arg("f32le")
        .arg("-ac")
        .arg("2")
        .arg("-ar")
        .arg("44100")
        .arg("pipe:1")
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
            ViewerError::NeedsOptionalBackend("ffmpeg".to_string())
        } else {
            ViewerError::SubprocessFailed(format!("failed to spawn ffmpeg: {e}"))
        }
    })?;

    let mut stdout = child
        .stdout
        .take()
        .ok_or_else(|| ViewerError::SubprocessFailed("missing ffmpeg stdout pipe".into()))?;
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
                    if out.len().saturating_add(n) > MAX_FFMPEG_PCM_BYTES {
                        // Cap reached: finish gracefully with first ~25 minutes
                        let _ = tx.send(Ok(out));
                        return;
                    }
                    out.extend_from_slice(&chunk[..n]);
                }
                Err(e) => {
                    let _ = tx.send(Err(format!("ffmpeg stdout read error: {e}")));
                    return;
                }
            }
        }
    });

    let deadline = Instant::now() + Duration::from_millis(FFMPEG_TIMEOUT_MS);
    let pcm_bytes = loop {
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
                    "ffmpeg reader disconnected".into(),
                ));
            }
            Err(mpsc::TryRecvError::Empty) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    let _ = reader_handle.join();
                    return Err(ViewerError::SubprocessFailed(
                        "ffmpeg audio decode timed out".into(),
                    ));
                }
                thread::sleep(Duration::from_millis(10));
            }
        }
    };

    let status = child
        .wait()
        .map_err(|e| ViewerError::SubprocessFailed(format!("ffmpeg wait error: {e}")))?;
    let _ = reader_handle.join();

    if !status.success() && pcm_bytes.is_empty() {
        let mut err_text = String::new();
        if let Some(ref mut se) = stderr {
            let _ = se.take(4096).read_to_string(&mut err_text);
        }
        return Err(ViewerError::SubprocessFailed(format!(
            "ffmpeg exited with {status}: {}",
            err_text.trim()
        )));
    }

    let mut samples = Vec::with_capacity(pcm_bytes.len() / 4);
    for b in pcm_bytes.as_chunks::<4>().0 {
        samples.push(f32::from_le_bytes(*b));
    }
    let frames = (samples.len() / 2) as u64;
    let mut acc = AudioAccumulator::new(44_100, 2, Some(frames));
    acc.push_interleaved(&samples[..(frames as usize) * 2], 2);
    Ok(acc.finish(true))
}

#[derive(Clone, Copy)]
struct Biquad {
    b0: f64,
    b1: f64,
    b2: f64,
    a1: f64,
    a2: f64,
    z1: f64,
    z2: f64,
}

impl Biquad {
    /// ITU-R BS.1770-4 Stage 1 K-weighting high-shelf pre-filter for arbitrary sample rate.
    fn k_weight_pre_shelf(sample_rate: f64) -> Self {
        let f0 = 1_681.974_450_955_533;
        let g = 3.999_843_853_973_347;
        let q = 0.707_175_236_955_419_6;
        let k = (std::f64::consts::PI * f0 / sample_rate).tan();
        let vh = 10.0f64.powf(g / 20.0);
        let vb = vh.powf(0.499_666_774_154_541_6);
        let a0 = 1.0 + k / q + k * k;
        Self {
            b0: (vh + vb * k / q + k * k) / a0,
            b1: 2.0 * (k * k - vh) / a0,
            b2: (vh - vb * k / q + k * k) / a0,
            a1: 2.0 * (k * k - 1.0) / a0,
            a2: (1.0 - k / q + k * k) / a0,
            z1: 0.0,
            z2: 0.0,
        }
    }

    /// ITU-R BS.1770-4 Stage 2 RLB high-pass weighting filter for arbitrary sample rate.
    fn k_weight_rlb_hp(sample_rate: f64) -> Self {
        let f0 = 38.135_470_876_024_44;
        let q = 0.500_327_037_323_877_3;
        let k = (std::f64::consts::PI * f0 / sample_rate).tan();
        let a0 = 1.0 + k / q + k * k;
        Self {
            b0: 1.0 / a0,
            b1: -2.0 / a0,
            b2: 1.0 / a0,
            a1: 2.0 * (k * k - 1.0) / a0,
            a2: (1.0 - k / q + k * k) / a0,
            z1: 0.0,
            z2: 0.0,
        }
    }

    #[inline]
    fn process(&mut self, x: f64) -> f64 {
        let y = self.b0 * x + self.z1;
        self.z1 = self.b1 * x - self.a1 * y + self.z2;
        self.z2 = self.b2 * x - self.a2 * y;
        y
    }
}

struct AudioAccumulator {
    sample_rate: u32,
    channels: u16,
    total_frames: u64,
    // Peak tracking with bounded adaptive folding
    bucket_frames: u64,
    cur_bucket_count: u64,
    cur_l: (f32, f32),
    cur_r: (f32, f32),
    cur_m: (f32, f32),
    l_buckets: Vec<(f32, f32)>,
    r_buckets: Vec<(f32, f32)>,
    m_buckets: Vec<(f32, f32)>,
    // Loudness / dynamics
    max_abs: f32,
    sum_sq: f64,
    total_samples: u64,
    clipped_samples: u64,
    // EBU R128 K-weighting (L & R channels)
    kw_l1: Biquad,
    kw_l2: Biquad,
    kw_r1: Biquad,
    kw_r2: Biquad,
    hop_len: usize,
    hop_acc_sq: f64,
    hop_acc_count: usize,
    hop_energies: Vec<f64>,
    // Spectrogram via `rustfft`
    fft: Arc<dyn rustfft::Fft<f32>>,
    hann: Vec<f32>,
    bin_ranges: Vec<(usize, usize)>,
    fft_ring: Vec<f32>,
    spec_hop: u64,
    spec_counter: u64,
    spec_slices: Vec<[u8; SPECTROGRAM_BINS]>,
    scratch: Vec<Complex32>,
    fft_buf: Vec<Complex32>,
}

impl AudioAccumulator {
    fn new(sample_rate: u32, channels: u16, n_frames_hint: Option<u64>) -> Self {
        let sr = sample_rate.max(1) as f64;
        let bucket_frames = n_frames_hint
            .map(|n| (n / WAVEFORM_BUCKETS as u64).max(1))
            .unwrap_or(1);
        let spec_hop = n_frames_hint
            .map(|n| {
                if n > FFT_SIZE as u64 {
                    ((n - FFT_SIZE as u64) / (SPECTROGRAM_SLICES.saturating_sub(1) as u64)).max(1)
                } else {
                    (n / SPECTROGRAM_SLICES as u64).max(1)
                }
            })
            .unwrap_or(FFT_SIZE as u64);

        let mut planner = FftPlanner::<f32>::new();
        let fft = planner.plan_fft_forward(FFT_SIZE);
        let scratch = vec![Complex32::new(0.0, 0.0); fft.get_inplace_scratch_len()];

        let hann: Vec<f32> = (0..FFT_SIZE)
            .map(|i| {
                0.5 * (1.0 - (2.0 * std::f32::consts::PI * i as f32 / (FFT_SIZE - 1) as f32).cos())
            })
            .collect();

        let nyquist = (sr * 0.5).max(20.0);
        let max_freq = 20_000.0f64.min(nyquist);
        let min_freq = 20.0f64.min(max_freq * 0.5).max(1.0);
        let log_min = min_freq.ln();
        let log_max = max_freq.ln();
        let half_fft = FFT_SIZE / 2;

        let bin_ranges: Vec<(usize, usize)> = (0..SPECTROGRAM_BINS)
            .map(|b| {
                let t0 = b as f64 / SPECTROGRAM_BINS as f64;
                let t1 = (b + 1) as f64 / SPECTROGRAM_BINS as f64;
                let f0 = (log_min + (log_max - log_min) * t0).exp();
                let f1 = (log_min + (log_max - log_min) * t1).exp();
                let i0 = ((f0 * FFT_SIZE as f64 / sr).floor() as usize).clamp(1, half_fft);
                let i1 = ((f1 * FFT_SIZE as f64 / sr).ceil() as usize).clamp(i0, half_fft);
                (i0, i1)
            })
            .collect();

        let hop_len = ((sr * 0.1).round() as usize).max(1); // 100 ms EBU R128 hop

        Self {
            sample_rate,
            channels,
            total_frames: 0,
            bucket_frames,
            cur_bucket_count: 0,
            cur_l: (f32::INFINITY, f32::NEG_INFINITY),
            cur_r: (f32::INFINITY, f32::NEG_INFINITY),
            cur_m: (f32::INFINITY, f32::NEG_INFINITY),
            l_buckets: Vec::with_capacity(WAVEFORM_BUCKETS),
            r_buckets: Vec::with_capacity(WAVEFORM_BUCKETS),
            m_buckets: Vec::with_capacity(WAVEFORM_BUCKETS),
            max_abs: 0.0,
            sum_sq: 0.0,
            total_samples: 0,
            clipped_samples: 0,
            kw_l1: Biquad::k_weight_pre_shelf(sr),
            kw_l2: Biquad::k_weight_rlb_hp(sr),
            kw_r1: Biquad::k_weight_pre_shelf(sr),
            kw_r2: Biquad::k_weight_rlb_hp(sr),
            hop_len,
            hop_acc_sq: 0.0,
            hop_acc_count: 0,
            hop_energies: Vec::new(),
            fft,
            hann,
            bin_ranges,
            fft_ring: Vec::with_capacity(FFT_SIZE),
            spec_hop,
            spec_counter: 0,
            spec_slices: Vec::with_capacity(SPECTROGRAM_SLICES),
            scratch,
            fft_buf: vec![Complex32::new(0.0, 0.0); FFT_SIZE],
        }
    }

    fn push_interleaved(&mut self, samples: &[f32], ch: usize) {
        for frame in samples.chunks_exact(ch) {
            let l = if frame[0].is_finite() { frame[0] } else { 0.0 };
            let r = if ch >= 2 {
                if frame[1].is_finite() {
                    frame[1]
                } else {
                    0.0
                }
            } else {
                l
            };
            let mut sum = 0.0f32;
            for &s in frame {
                let v = if s.is_finite() { s } else { 0.0 };
                let a = v.abs();
                if a > self.max_abs {
                    self.max_abs = a;
                }
                if a >= 0.9999 {
                    self.clipped_samples += 1;
                }
                self.sum_sq += (v as f64) * (v as f64);
                self.total_samples += 1;
                sum += v;
            }
            let mono = sum / (ch as f32);

            // Peak bucket accumulation
            self.cur_l.0 = self.cur_l.0.min(l);
            self.cur_l.1 = self.cur_l.1.max(l);
            self.cur_r.0 = self.cur_r.0.min(r);
            self.cur_r.1 = self.cur_r.1.max(r);
            self.cur_m.0 = self.cur_m.0.min(mono);
            self.cur_m.1 = self.cur_m.1.max(mono);
            self.cur_bucket_count += 1;

            if self.cur_bucket_count >= self.bucket_frames {
                self.flush_bucket();
            }

            // EBU R128 K-weighted 100 ms energy accumulator
            let kl = self.kw_l2.process(self.kw_l1.process(l as f64));
            let kr = self.kw_r2.process(self.kw_r1.process(r as f64));
            let frame_e = if ch == 1 {
                kl * kl
            } else {
                kl * kl + kr * kr
            };
            self.hop_acc_sq += frame_e;
            self.hop_acc_count += 1;
            if self.hop_acc_count >= self.hop_len {
                self.hop_energies.push(self.hop_acc_sq / self.hop_acc_count as f64);
                self.hop_acc_sq = 0.0;
                self.hop_acc_count = 0;
            }

            // Spectrogram rolling buffer
            if self.fft_ring.len() < FFT_SIZE {
                self.fft_ring.push(mono);
                if self.fft_ring.len() == FFT_SIZE {
                    self.emit_fft_slice();
                    self.spec_counter = 0;
                }
            } else {
                self.fft_ring.remove(0);
                self.fft_ring.push(mono);
                self.spec_counter += 1;
                if self.spec_counter >= self.spec_hop {
                    self.emit_fft_slice();
                    self.spec_counter = 0;
                }
            }

            self.total_frames += 1;
        }
    }

    fn flush_bucket(&mut self) {
        if self.cur_bucket_count == 0 {
            return;
        }
        self.l_buckets.push(self.cur_l);
        self.r_buckets.push(self.cur_r);
        self.m_buckets.push(self.cur_m);
        self.cur_l = (f32::INFINITY, f32::NEG_INFINITY);
        self.cur_r = (f32::INFINITY, f32::NEG_INFINITY);
        self.cur_m = (f32::INFINITY, f32::NEG_INFINITY);
        self.cur_bucket_count = 0;

        if self.l_buckets.len() >= MAX_STREAM_PEAK_BUCKETS {
            fold_peak_pairs(&mut self.l_buckets);
            fold_peak_pairs(&mut self.r_buckets);
            fold_peak_pairs(&mut self.m_buckets);
            self.bucket_frames = self.bucket_frames.saturating_mul(2);
        }
    }

    fn emit_fft_slice(&mut self) {
        for (i, (&s, &w)) in self.fft_ring.iter().zip(self.hann.iter()).enumerate() {
            self.fft_buf[i] = Complex32::new(s * w, 0.0);
        }
        self.fft
            .process_with_scratch(&mut self.fft_buf, &mut self.scratch);

        let scale = 2.0 / (FFT_SIZE as f32);
        let mut slice = [0u8; SPECTROGRAM_BINS];
        for (bin, &(i0, i1)) in self.bin_ranges.iter().enumerate() {
            let mut max_mag = 0.0f32;
            let hi = i1.min(FFT_SIZE / 2 - 1);
            for sample in &self.fft_buf[i0..=hi] {
                let m = sample.norm() * scale;
                if m > max_mag {
                    max_mag = m;
                }
            }
            let db = if max_mag > 1e-6 {
                20.0 * max_mag.log10()
            } else {
                -96.0
            };
            let norm = ((db + 96.0) / 96.0).clamp(0.0, 1.0);
            slice[bin] = (norm * 255.0).round() as u8;
        }
        self.spec_slices.push(slice);

        if self.spec_slices.len() >= MAX_STREAM_SPEC_SLICES {
            let mut folded = Vec::with_capacity(self.spec_slices.len() / 2);
            for pair in self.spec_slices.as_chunks::<2>().0 {
                let mut merged = [0u8; SPECTROGRAM_BINS];
                for b in 0..SPECTROGRAM_BINS {
                    merged[b] = pair[0][b].max(pair[1][b]);
                }
                folded.push(merged);
            }
            self.spec_slices = folded;
            self.spec_hop = self.spec_hop.saturating_mul(2);
        }
    }

    fn finish(mut self, used_ffmpeg_fallback: bool) -> AudioAnalysis {
        if self.cur_bucket_count > 0 {
            self.flush_bucket();
        }
        if self.hop_acc_count > 0 {
            self.hop_energies
                .push(self.hop_acc_sq / self.hop_acc_count as f64);
        }
        // If audio was shorter than 1 full FFT window, zero-pad and emit at least 1 slice
        if self.spec_slices.is_empty() && !self.fft_ring.is_empty() {
            let mut padded = vec![0.0f32; FFT_SIZE];
            let copy_len = self.fft_ring.len().min(FFT_SIZE);
            padded[..copy_len].copy_from_slice(&self.fft_ring[..copy_len]);
            self.fft_ring = padded;
            self.emit_fft_slice();
        }

        let left_peaks = resample_peaks(&self.l_buckets, WAVEFORM_BUCKETS);
        let right_peaks = resample_peaks(&self.r_buckets, WAVEFORM_BUCKETS);
        let mono_peaks = resample_peaks(&self.m_buckets, WAVEFORM_BUCKETS);
        let spectrogram = resample_spectrogram(&self.spec_slices, SPECTROGRAM_SLICES);

        let peak_dbfs = if self.max_abs > 1e-6 {
            20.0 * self.max_abs.log10()
        } else {
            -96.0
        };
        let rms = if self.total_samples > 0 {
            (self.sum_sq / self.total_samples as f64).sqrt() as f32
        } else {
            0.0
        };
        let rms_dbfs = if rms > 1e-6 {
            20.0 * rms.log10()
        } else {
            -96.0
        };
        let dynamic_range_db = (peak_dbfs - rms_dbfs).max(0.0);
        let integrated_lufs = compute_integrated_lufs(&self.hop_energies);
        let duration_sec = self.total_frames as f64 / self.sample_rate.max(1) as f64;

        AudioAnalysis {
            sample_rate: self.sample_rate,
            channels: self.channels,
            duration_sec,
            left_peaks,
            right_peaks,
            mono_peaks,
            spectrogram,
            peak_dbfs,
            rms_dbfs,
            integrated_lufs,
            dynamic_range_db,
            clipped_samples: self.clipped_samples,
            used_ffmpeg_fallback,
        }
    }
}

fn fold_peak_pairs(buckets: &mut Vec<(f32, f32)>) {
    let mut out = Vec::with_capacity(buckets.len().div_ceil(2));
    let mut i = 0usize;
    while i < buckets.len() {
        if i + 1 < buckets.len() {
            out.push((
                buckets[i].0.min(buckets[i + 1].0),
                buckets[i].1.max(buckets[i + 1].1),
            ));
        } else {
            out.push(buckets[i]);
        }
        i += 2;
    }
    *buckets = out;
}

fn resample_peaks(src: &[(f32, f32)], target_len: usize) -> Vec<(f32, f32)> {
    if src.is_empty() {
        return vec![(0.0, 0.0); target_len];
    }
    let mut out = Vec::with_capacity(target_len);
    let n = src.len();
    for i in 0..target_len {
        let start = i * n / target_len;
        let end = ((i + 1) * n / target_len).max(start + 1).min(n);
        let mut mn = f32::INFINITY;
        let mut mx = f32::NEG_INFINITY;
        for &(lo, hi) in &src[start..end] {
            if lo < mn {
                mn = lo;
            }
            if hi > mx {
                mx = hi;
            }
        }
        if !mn.is_finite() {
            mn = 0.0;
        }
        if !mx.is_finite() {
            mx = 0.0;
        }
        out.push((mn.clamp(-1.0, 1.0), mx.clamp(-1.0, 1.0)));
    }
    out
}

fn resample_spectrogram(src: &[[u8; SPECTROGRAM_BINS]], target_slices: usize) -> Vec<u8> {
    let mut out = vec![0u8; target_slices * SPECTROGRAM_BINS];
    if src.is_empty() {
        return out;
    }
    let n = src.len();
    for i in 0..target_slices {
        let start = i * n / target_slices;
        let end = ((i + 1) * n / target_slices).max(start + 1).min(n);
        let dst_off = i * SPECTROGRAM_BINS;
        for bin in 0..SPECTROGRAM_BINS {
            let mut max_v = 0u8;
            for slice in &src[start..end] {
                if slice[bin] > max_v {
                    max_v = slice[bin];
                }
            }
            out[dst_off + bin] = max_v;
        }
    }
    out
}

/// EBU R128 / ITU-R BS.1770-4 gated integrated loudness over 400 ms overlapping blocks (100 ms hop).
fn compute_integrated_lufs(hop_energies: &[f64]) -> f32 {
    if hop_energies.is_empty() {
        return -70.0;
    }

    let blocks: Vec<f64> = if hop_energies.len() >= 4 {
        hop_energies
            .windows(4)
            .map(|w| (w[0] + w[1] + w[2] + w[3]) * 0.25)
            .collect()
    } else {
        vec![hop_energies.iter().sum::<f64>() / hop_energies.len() as f64]
    };

    let lufs_from_energy = |e: f64| -> f64 {
        if e <= 1e-12 {
            -120.0
        } else {
            -0.691 + 10.0 * e.log10()
        }
    };

    // Absolute gate at -70 LUFS
    let abs_gated: Vec<f64> = blocks
        .iter()
        .copied()
        .filter(|&e| lufs_from_energy(e) >= -70.0)
        .collect();
    if abs_gated.is_empty() {
        return -70.0;
    }

    let ungated_mean = abs_gated.iter().sum::<f64>() / abs_gated.len() as f64;
    let rel_threshold_lufs = lufs_from_energy(ungated_mean) - 10.0;

    // Relative gate at -10 LU below ungated mean
    let rel_gated: Vec<f64> = abs_gated
        .into_iter()
        .filter(|&e| lufs_from_energy(e) >= rel_threshold_lufs)
        .collect();
    if rel_gated.is_empty() {
        return lufs_from_energy(ungated_mean).max(-70.0) as f32;
    }

    let final_mean = rel_gated.iter().sum::<f64>() / rel_gated.len() as f64;
    lufs_from_energy(final_mean).max(-70.0) as f32
}

struct AnalysisCacheEntry {
    analysis: Arc<AudioAnalysis>,
    bytes: usize,
}

/// Bounded LRU byte cache for computed [`AudioAnalysis`] payloads (default 64 MiB).
pub struct AudioAnalysisCache {
    budget_bytes: usize,
    total_bytes: usize,
    active_tab: Option<TabId>,
    entries: HashMap<TabId, AnalysisCacheEntry>,
    lru: VecDeque<TabId>,
}

impl AudioAnalysisCache {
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
        Self::new(DEFAULT_AUDIO_ANALYSIS_CACHE_BYTES)
    }

    pub fn budget_bytes(&self) -> usize {
        self.budget_bytes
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

    pub fn contains(&self, id: TabId) -> bool {
        self.entries.contains_key(&id)
    }

    pub fn get(&mut self, id: TabId) -> Option<Arc<AudioAnalysis>> {
        if let Some(entry) = self.entries.get(&id) {
            let analysis = Arc::clone(&entry.analysis);
            self.touch_lru(id);
            Some(analysis)
        } else {
            None
        }
    }

    pub fn insert(&mut self, id: TabId, analysis: Arc<AudioAnalysis>) {
        let bytes = analysis.byte_size();
        if let Some(old) = self.entries.remove(&id) {
            self.total_bytes = self.total_bytes.saturating_sub(old.bytes);
            self.remove_from_lru(id);
        }
        self.entries
            .insert(id, AnalysisCacheEntry { analysis, bytes });
        self.total_bytes = self.total_bytes.saturating_add(bytes);
        self.lru.push_back(id);
        self.evict_to_budget();
    }

    pub fn remove(&mut self, id: TabId) -> Option<Arc<AudioAnalysis>> {
        let entry = self.entries.remove(&id)?;
        self.total_bytes = self.total_bytes.saturating_sub(entry.bytes);
        self.remove_from_lru(id);
        Some(entry.analysis)
    }

    pub fn clear(&mut self) {
        self.entries.clear();
        self.lru.clear();
        self.total_bytes = 0;
    }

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

/// Completed background audio analysis + metadata notification from [`AudioAnalysisScheduler`].
#[derive(Debug)]
pub struct AudioAnalysisEvent {
    pub tab_id: TabId,
    pub request_id: u64,
    pub path: PathBuf,
    pub metadata: Option<AudioMetadata>,
    pub result: Result<Arc<AudioAnalysis>>,
}

/// Background `rayon`-powered audio analyzer with monotonic `AtomicU64` request cancellation.
pub struct AudioAnalysisScheduler {
    generation: Arc<AtomicU64>,
    active_cancel: Arc<std::sync::Mutex<Option<Arc<AtomicBool>>>>,
    tx: mpsc::Sender<AudioAnalysisEvent>,
    rx: mpsc::Receiver<AudioAnalysisEvent>,
}

impl Default for AudioAnalysisScheduler {
    fn default() -> Self {
        Self::new()
    }
}

impl AudioAnalysisScheduler {
    pub fn new() -> Self {
        let (tx, rx) = mpsc::channel();
        Self {
            generation: Arc::new(AtomicU64::new(0)),
            active_cancel: Arc::new(std::sync::Mutex::new(None)),
            tx,
            rx,
        }
    }

    pub fn current_request_id(&self) -> u64 {
        self.generation.load(Ordering::SeqCst)
    }

    /// Cancel any in-flight background audio analysis and bump the monotonic generation counter.
    pub fn cancel_pending(&self) -> u64 {
        if let Ok(mut guard) = self.active_cancel.lock() {
            if let Some(prev) = guard.take() {
                prev.store(true, Ordering::Relaxed);
            }
        }
        self.generation.fetch_add(1, Ordering::SeqCst) + 1
    }

    /// Cancel any previous job and schedule metadata extraction + waveform/spectrogram/LUFS
    /// analysis for `tab_id` on `rayon`.
    pub fn schedule(&self, tab_id: TabId, path: PathBuf, ffmpeg_path: Option<PathBuf>) -> u64 {
        let cancel_flag = Arc::new(AtomicBool::new(false));
        if let Ok(mut guard) = self.active_cancel.lock() {
            if let Some(prev) = guard.replace(Arc::clone(&cancel_flag)) {
                prev.store(true, Ordering::Relaxed);
            }
        }
        let req_id = self.generation.fetch_add(1, Ordering::SeqCst) + 1;
        let gen_ref = Arc::clone(&self.generation);
        let tx = self.tx.clone();

        rayon::spawn(move || {
            if cancel_flag.load(Ordering::Relaxed) || gen_ref.load(Ordering::SeqCst) != req_id {
                return;
            }
            let metadata = Some(read_audio_metadata(&path));
            if cancel_flag.load(Ordering::Relaxed) || gen_ref.load(Ordering::SeqCst) != req_id {
                return;
            }
            let result =
                analyze_audio_file(&path, ffmpeg_path.as_deref(), &cancel_flag).map(Arc::new);
            if gen_ref.load(Ordering::SeqCst) != req_id {
                return;
            }
            let _ = tx.send(AudioAnalysisEvent {
                tab_id,
                request_id: req_id,
                path,
                metadata,
                result,
            });
        });

        req_id
    }

    /// Non-blocking drain discarding stale `request_id` events.
    pub fn drain_events(&self) -> Vec<AudioAnalysisEvent> {
        let current = self.current_request_id();
        let mut out = Vec::new();
        while let Ok(ev) = self.rx.try_recv() {
            if ev.request_id == current {
                out.push(ev);
            }
        }
        out
    }

    /// Blocking receive for tests or synchronous consumers.
    pub fn recv_event(&self) -> Option<AudioAnalysisEvent> {
        self.rx.recv().ok()
    }
}
