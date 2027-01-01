use std::ffi::{c_char, c_double, c_int, c_void, CStr, CString, OsStr};
use std::fs;
use std::path::{Path, PathBuf};

use libloading::Library;

use crate::audio::{AudioChannelMode, AudioTabState};
use crate::error::{Result, ViewerError};
use crate::video::{
    build_audio_eq_lavfi_filter, DeinterlaceMode, VideoAspectMode, VideoChapter, VideoEqState,
    VideoLoopMode, VideoMediaInfo, VideoTabState, VideoTrackInfo,
};

// libmpv C API format tags
const MPV_FORMAT_STRING: c_int = 1;
const MPV_FORMAT_FLAG: c_int = 3;
const MPV_FORMAT_INT64: c_int = 4;
const MPV_FORMAT_DOUBLE: c_int = 5;

// libmpv C API event IDs
const MPV_EVENT_NONE: c_int = 0;
const MPV_EVENT_SHUTDOWN: c_int = 1;
const MPV_EVENT_START_FILE: c_int = 6;
const MPV_EVENT_END_FILE: c_int = 7;
const MPV_EVENT_FILE_LOADED: c_int = 8;
const MPV_EVENT_VIDEO_RECONFIG: c_int = 17;
const MPV_EVENT_SEEK: c_int = 20;
const MPV_EVENT_PLAYBACK_RESTART: c_int = 21;
const MPV_EVENT_PROPERTY_CHANGE: c_int = 22;

#[repr(C)]
struct MpvHandle {
    _private: [u8; 0],
}

#[repr(C)]
struct MpvEventRaw {
    event_id: c_int,
    error: c_int,
    reply_userdata: u64,
    data: *mut c_void,
}

/// High-level events drained from `libmpv`'s non-blocking event queue.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MpvEventKind {
    Shutdown,
    StartFile,
    EndFile,
    FileLoaded,
    VideoReconfig,
    Seek,
    PlaybackRestart,
    PropertyChange(u64),
    Other(i32),
}

type FnMpvCreate = unsafe extern "C" fn() -> *mut MpvHandle;
type FnMpvInitialize = unsafe extern "C" fn(*mut MpvHandle) -> c_int;
type FnMpvTerminateDestroy = unsafe extern "C" fn(*mut MpvHandle);
type FnMpvSetOptionString =
    unsafe extern "C" fn(*mut MpvHandle, *const c_char, *const c_char) -> c_int;
type FnMpvSetProperty =
    unsafe extern "C" fn(*mut MpvHandle, *const c_char, c_int, *mut c_void) -> c_int;
type FnMpvSetPropertyString =
    unsafe extern "C" fn(*mut MpvHandle, *const c_char, *const c_char) -> c_int;
type FnMpvGetProperty =
    unsafe extern "C" fn(*mut MpvHandle, *const c_char, c_int, *mut c_void) -> c_int;
type FnMpvGetPropertyString = unsafe extern "C" fn(*mut MpvHandle, *const c_char) -> *mut c_char;
type FnMpvCommand = unsafe extern "C" fn(*mut MpvHandle, *const *const c_char) -> c_int;
type FnMpvCommandAsync = unsafe extern "C" fn(*mut MpvHandle, u64, *const *const c_char) -> c_int;
type FnMpvObserveProperty =
    unsafe extern "C" fn(*mut MpvHandle, u64, *const c_char, c_int) -> c_int;
type FnMpvWaitEvent = unsafe extern "C" fn(*mut MpvHandle, c_double) -> *const MpvEventRaw;
type FnMpvFree = unsafe extern "C" fn(*mut c_void);
type FnMpvClientApiVersion = unsafe extern "C" fn() -> u64;

struct MpvApi {
    mpv_create: FnMpvCreate,
    mpv_initialize: FnMpvInitialize,
    mpv_terminate_destroy: FnMpvTerminateDestroy,
    mpv_set_option_string: FnMpvSetOptionString,
    mpv_set_property: FnMpvSetProperty,
    mpv_set_property_string: FnMpvSetPropertyString,
    mpv_get_property: FnMpvGetProperty,
    mpv_get_property_string: FnMpvGetPropertyString,
    mpv_command: FnMpvCommand,
    mpv_command_async: FnMpvCommandAsync,
    mpv_observe_property: FnMpvObserveProperty,
    mpv_wait_event: FnMpvWaitEvent,
    mpv_free: FnMpvFree,
    mpv_client_api_version: Option<FnMpvClientApiVersion>,
}

/// Auto-discover `libmpv-2.dll` (or platform equivalent) at runtime.
///
/// Priority order:
/// 1. Explicit `--mpv-path` override (DLL file path or directory containing `libmpv-2.dll`).
/// 2. `%LOCALAPPDATA%\AMEBA_Studio\deps\libmpv\` (honoring `deps_state.json` `deps.libmpv.active_version`,
///    then scanning newest subfolder for `libmpv-2.dll` / `bin/libmpv-2.dll`).
/// 3. Directory containing the current executable (`std::env::current_exe()`).
/// 4. System `PATH`.
pub fn discover_mpv_path(explicit: Option<&Path>) -> Option<PathBuf> {
    let deps_dir = default_ameba_deps_dir();
    let exe_dir = std::env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(Path::to_path_buf));
    let path_env = std::env::var_os("PATH");
    discover_mpv_path_in(
        explicit,
        deps_dir.as_deref(),
        exe_dir.as_deref(),
        path_env.as_deref(),
    )
}

/// Testable implementation of [`discover_mpv_path`] accepting explicit override, `deps_dir`,
/// `exe_dir`, and `PATH`.
pub fn discover_mpv_path_in(
    explicit: Option<&Path>,
    deps_dir: Option<&Path>,
    exe_dir: Option<&Path>,
    path_env: Option<&OsStr>,
) -> Option<PathBuf> {
    // 1. Explicit override (file or directory)
    if let Some(exp) = explicit {
        if exp.is_file() {
            return Some(exp.to_path_buf());
        }
        if exp.is_dir() {
            if let Some(found) = candidate_mpv_in_dir(exp) {
                return Some(found);
            }
        }
    }

    // 2. AMEBA Studio Layer B deps directory (`deps/libmpv/`)
    if let Some(deps) = deps_dir {
        if let Some(found) = find_mpv_in_deps_dir(deps) {
            return Some(found);
        }
    }

    // 3. Same directory as current executable
    if let Some(dir) = exe_dir {
        if let Some(found) = candidate_mpv_in_dir(dir) {
            return Some(found);
        }
    }

    // 4. System PATH
    if let Some(paths) = path_env {
        for dir in std::env::split_paths(paths) {
            if let Some(found) = candidate_mpv_in_dir(&dir) {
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

fn find_mpv_in_deps_dir(deps_dir: &Path) -> Option<PathBuf> {
    let mpv_root = deps_dir.join("libmpv");

    // 1. Honor `deps_state.json` `deps.libmpv.active_version`
    let state_path = deps_dir.join("deps_state.json");
    if let Ok(raw) = fs::read_to_string(&state_path) {
        if let Ok(val) = serde_json::from_str::<serde_json::Value>(&raw) {
            let active_ver = val
                .get("deps")
                .and_then(|d| d.get("libmpv"))
                .and_then(|m| m.get("active_version"))
                .and_then(serde_json::Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty());

            if let Some(ver) = active_ver {
                if !ver.contains('/') && !ver.contains('\\') && !ver.contains("..") {
                    let ver_dir = mpv_root.join(ver);
                    if let Some(found) = candidate_mpv_in_dir(&ver_dir) {
                        return Some(found);
                    }
                }
            }
        }
    }

    // 2. Scan `<deps_dir>/libmpv/` subdirectories newest-first (mtime desc, then name desc)
    if let Ok(entries) = fs::read_dir(&mpv_root) {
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
            if let Some(found) = candidate_mpv_in_dir(&subdir) {
                return Some(found);
            }
        }
    }

    // 3. Direct install inside `<deps_dir>/libmpv/`
    candidate_mpv_in_dir(&mpv_root)
}

fn candidate_mpv_in_dir(dir: &Path) -> Option<PathBuf> {
    const REL_CANDIDATES: &[&str] = &[
        "libmpv-2.dll",
        "bin/libmpv-2.dll",
        "mpv-2.dll",
        "bin/mpv-2.dll",
        "libmpv.so.2",
        "libmpv.so",
        "libmpv.2.dylib",
        "libmpv.dylib",
    ];
    for rel in REL_CANDIDATES {
        let candidate = dir.join(rel);
        if candidate.is_file() {
            return Some(candidate);
        }
    }
    None
}

/// Ordered `(vo, Option<gpu-api>)` initialization attempts for [`MpvEngine::new`].
///
/// * Embedded Win32 child `HWND` (`wid.is_some()`): defaults to `vo=gpu` + `gpu-api=d3d11`
///   (stable across child-HWND swapchain resizes and tab switches on Intel/AMD/NVIDIA GPUs),
///   falling back to `vo=gpu` without an explicit `gpu-api` if `d3d11` initialization fails.
/// * Headless (`wid.is_none()`): uses `vo=null` (paired with `ao=null`) for smoke tests.
pub fn default_mpv_vo_attempts(wid: Option<i64>) -> &'static [(&'static str, Option<&'static str>)] {
    match wid {
        Some(_) => &[("gpu", Some("d3d11")), ("gpu", None)],
        None => &[("null", None)],
    }
}

/// Dynamically loaded single shared `libmpv-2.dll` engine.
///
/// Field declaration order is load-bearing: `handle` is explicitly destroyed in `Drop` BEFORE
/// `_library` is dropped so `libmpv-2.dll` is never unloaded while a handle is still alive.
pub struct MpvEngine {
    handle: *mut MpvHandle,
    api: MpvApi,
    dll_path: PathBuf,
    /// Must remain the LAST field so `Drop` terminates mpv before unloading the DLL.
    _library: Library,
}

// `libmpv` documents that `mpv_handle` is thread-safe across threads.
unsafe impl Send for MpvEngine {}

impl Drop for MpvEngine {
    fn drop(&mut self) {
        if !self.handle.is_null() {
            // SAFETY: `self.handle` was created by `mpv_create` from `self._library` which is still loaded.
            unsafe {
                (self.api.mpv_terminate_destroy)(self.handle);
            }
            self.handle = std::ptr::null_mut();
        }
    }
}

impl MpvEngine {
    /// Dynamically load `libmpv-2.dll` from `dll_path` and initialize an embedded (or headless)
    /// mpv instance.
    ///
    /// * When `wid` is `Some(hwnd)`, embeds rendering inside that Win32 child `HWND` using
    ///   `vo=gpu` + `gpu-api=d3d11` + `hwdec=auto-safe` (automatically falling back to `vo=gpu`
    ///   without an explicit `gpu-api` if `d3d11` fails to initialize).
    /// * When `wid` is `None`, initializes headlessly (`vo=null`, `ao=null`) — ideal for
    ///   automated smoke tests and probing without a window.
    pub fn new(dll_path: &Path, wid: Option<i64>) -> Result<Self> {
        if !dll_path.is_file() {
            return Err(ViewerError::NeedsOptionalBackend("libmpv".to_string()));
        }

        // SAFETY: Loading a validated DLL path dynamically via `libloading`.
        let library = unsafe { Library::new(dll_path) }.map_err(|e| {
            ViewerError::DecodeError(format!(
                "failed to load libmpv from {}: {e}",
                dll_path.display()
            ))
        })?;

        let api = load_mpv_api(&library)?;

        let mut last_err = None;
        let mut handle_opt = None;
        for &(vo, gpu_api) in default_mpv_vo_attempts(wid) {
            match create_and_init_handle(&api, wid, vo, gpu_api) {
                Ok(h) => {
                    handle_opt = Some(h);
                    break;
                }
                Err(e) => {
                    last_err = Some(e);
                }
            }
        }
        let handle = match handle_opt {
            Some(h) => h,
            None => {
                return Err(last_err.unwrap_or_else(|| {
                    ViewerError::DecodeError("mpv_initialize failed for all vo attempts".into())
                }));
            }
        };

        let engine = Self {
            handle,
            api,
            dll_path: dll_path.to_path_buf(),
            _library: library,
        };

        // Observe key playback properties so `drain_events` surfaces state changes immediately
        let _ = engine.observe_property(1, "time-pos", MPV_FORMAT_DOUBLE);
        let _ = engine.observe_property(2, "duration", MPV_FORMAT_DOUBLE);
        let _ = engine.observe_property(3, "pause", MPV_FORMAT_FLAG);
        let _ = engine.observe_property(4, "eof-reached", MPV_FORMAT_FLAG);

        Ok(engine)
    }

    /// Convenience constructor that auto-discovers `libmpv-2.dll` (via explicit override,
    /// `%LOCALAPPDATA%\AMEBA_Studio\deps\libmpv\`, exe directory, or `PATH`).
    pub fn open_discovered(explicit: Option<&Path>, wid: Option<i64>) -> Result<Self> {
        let dll = discover_mpv_path(explicit)
            .ok_or_else(|| ViewerError::NeedsOptionalBackend("libmpv".to_string()))?;
        Self::new(&dll, wid)
    }

    /// Initialize an audio-only `libmpv` instance (`vo=null`, `vid=no`, real default audio output).
    pub fn new_audio(dll_path: &Path) -> Result<Self> {
        if !dll_path.is_file() {
            return Err(ViewerError::NeedsOptionalBackend("libmpv".to_string()));
        }
        // SAFETY: Loading a validated DLL path dynamically via `libloading`.
        let library = unsafe { Library::new(dll_path) }.map_err(|e| {
            ViewerError::DecodeError(format!(
                "failed to load libmpv from {}: {e}",
                dll_path.display()
            ))
        })?;
        let api = load_mpv_api(&library)?;
        let handle = create_and_init_audio_handle(&api)?;
        let engine = Self {
            handle,
            api,
            dll_path: dll_path.to_path_buf(),
            _library: library,
        };
        let _ = engine.observe_property(1, "time-pos", MPV_FORMAT_DOUBLE);
        let _ = engine.observe_property(2, "duration", MPV_FORMAT_DOUBLE);
        let _ = engine.observe_property(3, "pause", MPV_FORMAT_FLAG);
        let _ = engine.observe_property(4, "eof-reached", MPV_FORMAT_FLAG);
        Ok(engine)
    }

    /// Convenience constructor for audio-only `libmpv` with auto-discovery.
    pub fn open_audio_discovered(explicit: Option<&Path>) -> Result<Self> {
        let dll = discover_mpv_path(explicit)
            .ok_or_else(|| ViewerError::NeedsOptionalBackend("libmpv".to_string()))?;
        Self::new_audio(&dll)
    }

    pub fn dll_path(&self) -> &Path {
        &self.dll_path
    }

    /// Returns the `libmpv` client API version integer (e.g. `(2 << 16) | minor`) if exported.
    pub fn api_version(&self) -> Option<u64> {
        self.api.mpv_client_api_version.map(|f| {
            // SAFETY: pure C getter with no arguments.
            unsafe { f() }
        })
    }

    /// Load a video file and apply the tab's persisted playback/processing state.
    /// Explicitly restores `vid=auto` and `audio-channels=auto` so switching from Audio -> Video
    /// always brings the video surface and stereo channels back cleanly.
    pub fn load_file(&self, path: &Path, state: &VideoTabState) -> Result<()> {
        let mut clamped = state.clone();
        clamped.clamp_all();

        let _ = self.set_property_string("vid", "auto");
        let _ = self.set_property_string("audio-channels", "auto");

        // Pre-apply start position and pause state before loading so playback resumes cleanly
        if clamped.position_sec > 0.05 {
            let start = format!("{:.3}", clamped.position_sec);
            let _ = self.set_property_string("start", &start);
        } else {
            let _ = self.set_property_string("start", "none");
        }
        let _ = self.set_paused(clamped.paused);

        let path_str = path.to_string_lossy();
        self.command(&["loadfile", &path_str, "replace"])?;

        // Apply remaining playback/video/audio state
        self.apply_state(&clamped)?;

        // Re-attach external subtitles associated with this tab
        for sub_path in &clamped.external_subs {
            if sub_path.is_file() {
                let _ = self.add_external_sub(sub_path);
            }
        }

        Ok(())
    }

    /// Load an audio file with `vid=no` so embedded cover art never opens a video window.
    pub fn load_audio_file(&self, path: &Path, state: &AudioTabState) -> Result<()> {
        let mut clamped = state.clone();
        clamped.clamp_all();

        let _ = self.set_property_string("vid", "no");

        if clamped.position_sec > 0.05 {
            let start = format!("{:.3}", clamped.position_sec);
            let _ = self.set_property_string("start", &start);
        } else {
            let _ = self.set_property_string("start", "none");
        }
        let _ = self.set_paused(clamped.paused);

        let path_str = path.to_string_lossy();
        self.command(&["loadfile", &path_str, "replace"])?;

        self.apply_audio_state(&clamped)?;
        Ok(())
    }

    /// Apply playback, channel downmix, loop/A-B, pitch-preserve, and 10-band EQ from `AudioTabState`.
    pub fn apply_audio_state(&self, state: &AudioTabState) -> Result<()> {
        let mut s = state.clone();
        s.clamp_all();

        let _ = self.set_property_string("vid", "no");
        let _ = self.set_paused(s.paused);
        let _ = self.set_speed(s.speed);
        let _ = self.set_volume(s.volume);
        let _ = self.set_muted(s.muted);
        let _ = self.set_loop_mode(s.loop_mode, s.ab_a, s.ab_b);
        let _ = self.set_audio_eq(&s.audio_eq_bands);
        let _ = self.set_pitch_correction(s.pitch_preserve);
        let ch = match s.channel_mode {
            AudioChannelMode::Stereo => "auto",
            AudioChannelMode::Mono => "mono",
        };
        let _ = self.set_property_string("audio-channels", ch);
        Ok(())
    }

    /// Snapshot live mpv playback state back into `AudioTabState`.
    pub fn snapshot_audio_state(&self, state: &mut AudioTabState) {
        let (pos, dur, paused, _eof) = self.poll_playback_snapshot();
        if pos.is_finite() && pos >= 0.0 {
            state.position_sec = pos;
        }
        if dur.is_finite() && dur > 0.0 {
            state.duration_sec = dur;
        }
        state.paused = paused;
        if let Some(spd) = self.get_property_f64("speed") {
            state.set_speed(spd);
        }
        if let Some(vol) = self.get_property_f64("volume") {
            state.set_volume(vol);
        }
        if let Some(muted) = self.get_property_flag("mute") {
            state.muted = muted;
        }
    }

    /// Apply all playback, geometry, EQ, subtitle, and audio settings from `state` to mpv.
    pub fn apply_state(&self, state: &VideoTabState) -> Result<()> {
        let mut s = state.clone();
        s.clamp_all();

        let _ = self.set_paused(s.paused);
        let _ = self.set_speed(s.speed);
        let _ = self.set_volume(s.volume);
        let _ = self.set_muted(s.muted);
        let _ = self.set_loop_mode(s.loop_mode, s.ab_a, s.ab_b);
        if s.audio_track.is_some() {
            let _ = self.set_audio_track(s.audio_track);
        }
        if s.sub_track.is_some() {
            let _ = self.set_sub_track(s.sub_track);
        }
        let _ = self.set_aspect(s.aspect_override);
        let _ = self.set_deinterlace(s.deinterlace);
        let _ = self.set_geometry(s.rotate_deg, s.flip_h, s.flip_v, s.video_zoom);
        let _ = self.set_video_eq(&s.eq);
        let _ = self.set_audio_delay_ms(s.audio_delay_ms);
        let _ = self.set_sub_delay_ms(s.sub_delay_ms);
        let _ = self.set_sub_scale(s.sub_scale);
        let _ = self.set_audio_eq(&s.audio_eq_bands);
        let _ = self.set_pitch_correction(s.pitch_correction);
        Ok(())
    }

    /// Snapshot live mpv playback state back into `state` (typically before switching tabs).
    pub fn snapshot_state(&self, state: &mut VideoTabState) {
        let (pos, dur, paused, _eof) = self.poll_playback_snapshot();
        if pos.is_finite() && pos >= 0.0 {
            state.position_sec = pos;
        }
        if dur.is_finite() && dur > 0.0 {
            state.duration_sec = dur;
        }
        state.paused = paused;
        if let Some(spd) = self.get_property_f64("speed") {
            state.set_speed(spd);
        }
        if let Some(vol) = self.get_property_f64("volume") {
            state.set_volume(vol);
        }
        if let Some(muted) = self.get_property_flag("mute") {
            state.muted = muted;
        }
        if let Some(aid) = self.get_property_i64("aid") {
            state.audio_track = Some(aid);
        }
        if let Some(sid) = self.get_property_i64("sid") {
            state.sub_track = Some(sid);
        }
    }

    /// Stop playback and clear the current playlist (used when switching to an Image tab).
    pub fn stop_and_clear(&self) -> Result<()> {
        let _ = self.command(&["stop"]);
        let _ = self.command(&["playlist-clear"]);
        Ok(())
    }

    pub fn set_paused(&self, paused: bool) -> Result<()> {
        self.set_property_flag("pause", paused)
    }

    pub fn toggle_pause(&self) -> Result<bool> {
        let next = !self.get_property_flag("pause").unwrap_or(false);
        self.set_paused(next)?;
        Ok(next)
    }

    pub fn seek_absolute(&self, seconds: f64) -> Result<()> {
        let sec = if seconds.is_finite() {
            seconds.max(0.0)
        } else {
            0.0
        };
        let s = format!("{sec:.3}");
        self.command(&["seek", &s, "absolute+exact"])
    }

    pub fn seek_relative(&self, delta_sec: f64) -> Result<()> {
        if !delta_sec.is_finite() {
            return Ok(());
        }
        let s = format!("{delta_sec:.3}");
        self.command(&["seek", &s, "relative"])
    }

    pub fn frame_step(&self) -> Result<()> {
        self.command(&["frame-step"])
    }

    pub fn frame_back_step(&self) -> Result<()> {
        self.command(&["frame-back-step"])
    }

    pub fn set_speed(&self, speed: f64) -> Result<()> {
        let clamped = if speed.is_finite() {
            speed.clamp(0.25, 4.0)
        } else {
            1.0
        };
        self.set_property_f64("speed", clamped)
    }

    pub fn set_volume(&self, volume: f64) -> Result<()> {
        let clamped = if volume.is_finite() {
            volume.clamp(0.0, 150.0)
        } else {
            100.0
        };
        self.set_property_f64("volume", clamped)
    }

    pub fn set_muted(&self, muted: bool) -> Result<()> {
        self.set_property_flag("mute", muted)
    }

    pub fn set_loop_mode(
        &self,
        mode: VideoLoopMode,
        ab_a: Option<f64>,
        ab_b: Option<f64>,
    ) -> Result<()> {
        match mode {
            VideoLoopMode::Off => {
                self.set_property_string("loop-file", "no")?;
                let _ = self.set_property_string("ab-loop-a", "no");
                let _ = self.set_property_string("ab-loop-b", "no");
            }
            VideoLoopMode::One => {
                self.set_property_string("loop-file", "inf")?;
                let _ = self.set_property_string("ab-loop-a", "no");
                let _ = self.set_property_string("ab-loop-b", "no");
            }
            VideoLoopMode::Ab => {
                self.set_property_string("loop-file", "no")?;
                match ab_a {
                    Some(a) if a.is_finite() && a >= 0.0 => {
                        let _ = self.set_property_f64("ab-loop-a", a);
                    }
                    _ => {
                        let _ = self.set_property_string("ab-loop-a", "no");
                    }
                }
                match ab_b {
                    Some(b) if b.is_finite() && b >= 0.0 => {
                        let _ = self.set_property_f64("ab-loop-b", b);
                    }
                    _ => {
                        let _ = self.set_property_string("ab-loop-b", "no");
                    }
                }
            }
        }
        Ok(())
    }

    pub fn set_audio_track(&self, track_id: Option<i64>) -> Result<()> {
        match track_id {
            Some(id) if id > 0 => self.set_property_string("aid", &id.to_string()),
            _ => self.set_property_string("aid", "no"),
        }
    }

    pub fn set_sub_track(&self, track_id: Option<i64>) -> Result<()> {
        match track_id {
            Some(id) if id > 0 => self.set_property_string("sid", &id.to_string()),
            _ => self.set_property_string("sid", "no"),
        }
    }

    pub fn add_external_sub(&self, path: &Path) -> Result<()> {
        let s = path.to_string_lossy();
        self.command(&["sub-add", &s, "select"])
    }

    pub fn set_aspect(&self, aspect: VideoAspectMode) -> Result<()> {
        self.set_property_string("video-aspect-override", aspect.as_mpv_arg())
    }

    pub fn set_deinterlace(&self, mode: DeinterlaceMode) -> Result<()> {
        self.set_property_string("deinterlace", mode.as_mpv_arg())
    }

    pub fn set_geometry(&self, rotate_deg: u16, flip_h: bool, flip_v: bool, zoom: f32) -> Result<()> {
        let norm_rot = match (rotate_deg / 90) % 4 {
            1 => 90,
            2 => 180,
            3 => 270,
            _ => 0,
        };
        self.set_property_i64("video-rotate", norm_rot as i64)?;

        let mut filters = Vec::new();
        if flip_h {
            filters.push("hflip");
        }
        if flip_v {
            filters.push("vflip");
        }
        let vf = filters.join(",");
        self.set_property_string("vf", &vf)?;

        let clamped_zoom = if zoom.is_finite() {
            zoom.clamp(0.5, 4.0)
        } else {
            1.0
        };
        self.set_property_f64("video-zoom", (clamped_zoom as f64).log2())
    }

    pub fn set_video_eq(&self, eq: &VideoEqState) -> Result<()> {
        let c = eq.clamped();
        self.set_property_i64("brightness", c.brightness as i64)?;
        self.set_property_i64("contrast", c.contrast as i64)?;
        self.set_property_i64("saturation", c.saturation as i64)?;
        self.set_property_i64("gamma", c.gamma as i64)?;
        self.set_property_i64("hue", c.hue as i64)?;
        Ok(())
    }

    pub fn set_audio_delay_ms(&self, delay_ms: i32) -> Result<()> {
        let sec = (delay_ms.clamp(-5000, 5000) as f64) / 1000.0;
        self.set_property_f64("audio-delay", sec)
    }

    pub fn set_sub_delay_ms(&self, delay_ms: i32) -> Result<()> {
        let sec = (delay_ms.clamp(-10_000, 10_000) as f64) / 1000.0;
        self.set_property_f64("sub-delay", sec)
    }

    pub fn set_sub_scale(&self, scale: f32) -> Result<()> {
        let clamped = if scale.is_finite() {
            scale.clamp(0.5, 2.0) as f64
        } else {
            1.0
        };
        self.set_property_f64("sub-scale", clamped)
    }

    pub fn set_audio_eq(&self, bands: &[f32; 10]) -> Result<()> {
        let filter = build_audio_eq_lavfi_filter(bands);
        self.set_property_string("af", &filter)
    }

    pub fn set_pitch_correction(&self, enabled: bool) -> Result<()> {
        self.set_property_flag("audio-pitch-correction", enabled)
    }

    pub fn screenshot_to_file(&self, out_path: &Path) -> Result<()> {
        let s = out_path.to_string_lossy();
        self.command(&["screenshot-to-file", &s, "subtitles"])
    }

    /// Poll rich container, codec, HDR, hwdec, track-list, and chapter-list metadata.
    pub fn poll_media_info(&self) -> VideoMediaInfo {
        let container = self.get_property_string("file-format").unwrap_or_default();
        let video_codec = self.get_property_string("video-codec").unwrap_or_default();
        let width = self.get_property_i64("width").unwrap_or(0).max(0) as u32;
        let height = self.get_property_i64("height").unwrap_or(0).max(0) as u32;
        let fps = self
            .get_property_f64("container-fps")
            .or_else(|| self.get_property_f64("estimated-vf-fps"))
            .filter(|v| v.is_finite() && *v > 0.0)
            .unwrap_or(0.0);
        let bitrate_bps = self.get_property_i64("video-bitrate").unwrap_or(0).max(0);
        let pixel_format = self
            .get_property_string("video-params/pixelformat")
            .unwrap_or_default();

        let primaries = self
            .get_property_string("video-params/primaries")
            .unwrap_or_default();
        let gamma = self
            .get_property_string("video-params/gamma")
            .unwrap_or_default();
        let hdr_transfer = match (primaries.is_empty(), gamma.is_empty()) {
            (true, true) => String::new(),
            (false, true) => primaries,
            (true, false) => gamma,
            (false, false) => format!("{primaries} / {gamma}"),
        };

        let hwdec_current = self
            .get_property_string("hwdec-current")
            .unwrap_or_else(|| "no".to_string());

        let (audio_tracks, sub_tracks) = self
            .get_property_string("track-list")
            .map(|raw| parse_track_list_json(&raw))
            .unwrap_or_default();

        let chapters = self
            .get_property_string("chapter-list")
            .map(|raw| parse_chapter_list_json(&raw))
            .unwrap_or_default();

        VideoMediaInfo {
            container,
            video_codec,
            width,
            height,
            fps,
            bitrate_bps,
            pixel_format,
            hdr_transfer,
            hwdec_current,
            audio_tracks,
            sub_tracks,
            chapters,
        }
    }

    /// Non-blocking snapshot of `(time_pos_sec, duration_sec, paused, eof_reached)`.
    pub fn poll_playback_snapshot(&self) -> (f64, f64, bool, bool) {
        let pos = self
            .get_property_f64("time-pos")
            .filter(|v| v.is_finite() && *v >= 0.0)
            .unwrap_or(0.0);
        let dur = self
            .get_property_f64("duration")
            .filter(|v| v.is_finite() && *v >= 0.0)
            .unwrap_or(0.0);
        let paused = self.get_property_flag("pause").unwrap_or(false);
        let eof = self.get_property_flag("eof-reached").unwrap_or(false);
        (pos, dur, paused, eof)
    }

    /// Non-blocking drain of pending `libmpv` events (capped at 64 per call).
    pub fn drain_events(&self) -> Vec<MpvEventKind> {
        let mut events = Vec::new();
        for _ in 0..64 {
            // SAFETY: `self.handle` is valid and `timeout = 0.0` performs a non-blocking poll.
            let raw_ptr = unsafe { (self.api.mpv_wait_event)(self.handle, 0.0) };
            if raw_ptr.is_null() {
                break;
            }
            // SAFETY: `mpv_wait_event` returns a valid pointer until the next `mpv_wait_event` call.
            let ev = unsafe { &*raw_ptr };
            if ev.event_id == MPV_EVENT_NONE {
                break;
            }
            let kind = match ev.event_id {
                MPV_EVENT_SHUTDOWN => MpvEventKind::Shutdown,
                MPV_EVENT_START_FILE => MpvEventKind::StartFile,
                MPV_EVENT_END_FILE => MpvEventKind::EndFile,
                MPV_EVENT_FILE_LOADED => MpvEventKind::FileLoaded,
                MPV_EVENT_VIDEO_RECONFIG => MpvEventKind::VideoReconfig,
                MPV_EVENT_SEEK => MpvEventKind::Seek,
                MPV_EVENT_PLAYBACK_RESTART => MpvEventKind::PlaybackRestart,
                MPV_EVENT_PROPERTY_CHANGE => MpvEventKind::PropertyChange(ev.reply_userdata),
                other => MpvEventKind::Other(other),
            };
            events.push(kind);
        }
        events
    }

    /// Issue an asynchronous mpv command (returns immediately).
    pub fn command_async(&self, reply_userdata: u64, args: &[&str]) -> Result<()> {
        let c_args: Vec<CString> = args
            .iter()
            .map(|a| {
                CString::new(*a)
                    .map_err(|_| ViewerError::DecodeError("interior NUL in mpv arg".into()))
            })
            .collect::<Result<Vec<_>>>()?;
        let mut ptrs: Vec<*const c_char> = c_args.iter().map(|s| s.as_ptr()).collect();
        ptrs.push(std::ptr::null());

        // SAFETY: `ptrs` is a NUL-terminated array of valid C string pointers alive for this call.
        let rc = unsafe { (self.api.mpv_command_async)(self.handle, reply_userdata, ptrs.as_ptr()) };
        check_mpv_rc(rc, "mpv_command_async")
    }

    pub fn get_property_string(&self, name: &str) -> Option<String> {
        let c_name = CString::new(name).ok()?;
        // SAFETY: `self.handle` and `c_name` are valid; returned string is freed via `mpv_free`.
        let ptr = unsafe { (self.api.mpv_get_property_string)(self.handle, c_name.as_ptr()) };
        if ptr.is_null() {
            return None;
        }
        // SAFETY: non-null pointer returned by libmpv is a valid NUL-terminated UTF-8/C string.
        let out = unsafe { CStr::from_ptr(ptr) }
            .to_string_lossy()
            .into_owned();
        unsafe {
            (self.api.mpv_free)(ptr.cast::<c_void>());
        }
        Some(out)
    }

    pub fn set_property_string(&self, name: &str, value: &str) -> Result<()> {
        let c_name = CString::new(name)
            .map_err(|_| ViewerError::DecodeError("interior NUL in mpv property name".into()))?;
        let c_val = CString::new(value)
            .map_err(|_| ViewerError::DecodeError("interior NUL in mpv property value".into()))?;
        // SAFETY: valid handle and valid C strings.
        let rc = unsafe {
            (self.api.mpv_set_property_string)(self.handle, c_name.as_ptr(), c_val.as_ptr())
        };
        check_mpv_rc(rc, name)
    }

    pub fn get_property_f64(&self, name: &str) -> Option<f64> {
        let c_name = CString::new(name).ok()?;
        let mut val: c_double = 0.0;
        // SAFETY: `val` matches `MPV_FORMAT_DOUBLE`.
        let rc = unsafe {
            (self.api.mpv_get_property)(
                self.handle,
                c_name.as_ptr(),
                MPV_FORMAT_DOUBLE,
                (&mut val as *mut c_double).cast::<c_void>(),
            )
        };
        (rc >= 0).then_some(val)
    }

    pub fn set_property_f64(&self, name: &str, mut value: f64) -> Result<()> {
        let c_name = CString::new(name)
            .map_err(|_| ViewerError::DecodeError("interior NUL in mpv property name".into()))?;
        // SAFETY: `value` matches `MPV_FORMAT_DOUBLE`.
        let rc = unsafe {
            (self.api.mpv_set_property)(
                self.handle,
                c_name.as_ptr(),
                MPV_FORMAT_DOUBLE,
                (&mut value as *mut c_double).cast::<c_void>(),
            )
        };
        check_mpv_rc(rc, name)
    }

    pub fn get_property_i64(&self, name: &str) -> Option<i64> {
        let c_name = CString::new(name).ok()?;
        let mut val: i64 = 0;
        // SAFETY: `val` matches `MPV_FORMAT_INT64`.
        let rc = unsafe {
            (self.api.mpv_get_property)(
                self.handle,
                c_name.as_ptr(),
                MPV_FORMAT_INT64,
                (&mut val as *mut i64).cast::<c_void>(),
            )
        };
        (rc >= 0).then_some(val)
    }

    pub fn set_property_i64(&self, name: &str, mut value: i64) -> Result<()> {
        let c_name = CString::new(name)
            .map_err(|_| ViewerError::DecodeError("interior NUL in mpv property name".into()))?;
        // SAFETY: `value` matches `MPV_FORMAT_INT64`.
        let rc = unsafe {
            (self.api.mpv_set_property)(
                self.handle,
                c_name.as_ptr(),
                MPV_FORMAT_INT64,
                (&mut value as *mut i64).cast::<c_void>(),
            )
        };
        check_mpv_rc(rc, name)
    }

    pub fn get_property_flag(&self, name: &str) -> Option<bool> {
        let c_name = CString::new(name).ok()?;
        let mut val: c_int = 0;
        // SAFETY: `val` matches `MPV_FORMAT_FLAG`.
        let rc = unsafe {
            (self.api.mpv_get_property)(
                self.handle,
                c_name.as_ptr(),
                MPV_FORMAT_FLAG,
                (&mut val as *mut c_int).cast::<c_void>(),
            )
        };
        (rc >= 0).then_some(val != 0)
    }

    pub fn set_property_flag(&self, name: &str, flag: bool) -> Result<()> {
        let c_name = CString::new(name)
            .map_err(|_| ViewerError::DecodeError("interior NUL in mpv property name".into()))?;
        let mut val: c_int = i32::from(flag);
        // SAFETY: `val` matches `MPV_FORMAT_FLAG`.
        let rc = unsafe {
            (self.api.mpv_set_property)(
                self.handle,
                c_name.as_ptr(),
                MPV_FORMAT_FLAG,
                (&mut val as *mut c_int).cast::<c_void>(),
            )
        };
        check_mpv_rc(rc, name)
    }

    fn observe_property(&self, userdata: u64, name: &str, format: c_int) -> Result<()> {
        let c_name = CString::new(name)
            .map_err(|_| ViewerError::DecodeError("interior NUL in mpv property name".into()))?;
        let rc = unsafe {
            (self.api.mpv_observe_property)(self.handle, userdata, c_name.as_ptr(), format)
        };
        check_mpv_rc(rc, name)
    }

    fn command(&self, args: &[&str]) -> Result<()> {
        let c_args: Vec<CString> = args
            .iter()
            .map(|a| {
                CString::new(*a)
                    .map_err(|_| ViewerError::DecodeError("interior NUL in mpv arg".into()))
            })
            .collect::<Result<Vec<_>>>()?;
        let mut ptrs: Vec<*const c_char> = c_args.iter().map(|s| s.as_ptr()).collect();
        ptrs.push(std::ptr::null());

        // SAFETY: `ptrs` is a NUL-terminated array of valid C string pointers alive for this call.
        let rc = unsafe { (self.api.mpv_command)(self.handle, ptrs.as_ptr()) };
        check_mpv_rc(rc, args.first().copied().unwrap_or("mpv_command"))
    }
}

fn load_mpv_api(lib: &Library) -> Result<MpvApi> {
    macro_rules! sym {
        ($name:literal, $ty:ty) => {{
            let s: libloading::Symbol<'_, $ty> = unsafe { lib.get($name) }.map_err(|e| {
                ViewerError::DecodeError(format!(
                    "libmpv missing required symbol {}: {e}",
                    String::from_utf8_lossy($name)
                ))
            })?;
            *s
        }};
    }

    let mpv_client_api_version = unsafe { lib.get::<FnMpvClientApiVersion>(b"mpv_client_api_version\0") }
        .ok()
        .map(|s| *s);

    Ok(MpvApi {
        mpv_create: sym!(b"mpv_create\0", FnMpvCreate),
        mpv_initialize: sym!(b"mpv_initialize\0", FnMpvInitialize),
        mpv_terminate_destroy: sym!(b"mpv_terminate_destroy\0", FnMpvTerminateDestroy),
        mpv_set_option_string: sym!(b"mpv_set_option_string\0", FnMpvSetOptionString),
        mpv_set_property: sym!(b"mpv_set_property\0", FnMpvSetProperty),
        mpv_set_property_string: sym!(b"mpv_set_property_string\0", FnMpvSetPropertyString),
        mpv_get_property: sym!(b"mpv_get_property\0", FnMpvGetProperty),
        mpv_get_property_string: sym!(b"mpv_get_property_string\0", FnMpvGetPropertyString),
        mpv_command: sym!(b"mpv_command\0", FnMpvCommand),
        mpv_command_async: sym!(b"mpv_command_async\0", FnMpvCommandAsync),
        mpv_observe_property: sym!(b"mpv_observe_property\0", FnMpvObserveProperty),
        mpv_wait_event: sym!(b"mpv_wait_event\0", FnMpvWaitEvent),
        mpv_free: sym!(b"mpv_free\0", FnMpvFree),
        mpv_client_api_version,
    })
}

fn create_and_init_handle(
    api: &MpvApi,
    wid: Option<i64>,
    vo: &str,
    gpu_api: Option<&str>,
) -> Result<*mut MpvHandle> {
    // SAFETY: `mpv_create` takes no arguments and returns a fresh handle or null on OOM/error.
    let handle = unsafe { (api.mpv_create)() };
    if handle.is_null() {
        return Err(ViewerError::DecodeError("mpv_create returned null".into()));
    }

    let set_opt = |k: &str, v: &str| {
        if let (Ok(ck), Ok(cv)) = (CString::new(k), CString::new(v)) {
            unsafe {
                (api.mpv_set_option_string)(handle, ck.as_ptr(), cv.as_ptr());
            }
        }
    };

    if let Some(mut hwnd) = wid {
        if let Ok(ck) = CString::new("wid") {
            let rc = unsafe {
                (api.mpv_set_property)(
                    handle,
                    ck.as_ptr(),
                    MPV_FORMAT_INT64,
                    (&mut hwnd as *mut i64).cast::<c_void>(),
                )
            };
            if rc < 0 {
                set_opt("wid", &hwnd.to_string());
            }
        }
    } else {
        set_opt("ao", "null");
    }

    set_opt("vo", vo);
    if let Some(api_name) = gpu_api {
        set_opt("gpu-api", api_name);
    }
    set_opt("hwdec", "auto-safe");
    set_opt("keep-open", "yes");
    set_opt("osc", "no");
    set_opt("osd-level", "0");
    set_opt("audio-pitch-correction", "yes");
    set_opt("volume-max", "150");
    set_opt("sub-auto", "fuzzy");
    set_opt("terminal", "no");
    set_opt("idle", "yes");

    // SAFETY: `handle` is valid and uninitialized.
    let rc = unsafe { (api.mpv_initialize)(handle) };
    if rc < 0 {
        unsafe {
            (api.mpv_terminate_destroy)(handle);
        }
        return Err(ViewerError::DecodeError(format!(
            "mpv_initialize(vo={vo}, gpu-api={gpu_api:?}) failed with error code {rc}"
        )));
    }

    // Keep `MPV_FORMAT_STRING` referenced cleanly (also available for string property calls).
    let _ = MPV_FORMAT_STRING;
    Ok(handle)
}

fn create_and_init_audio_handle(api: &MpvApi) -> Result<*mut MpvHandle> {
    let handle = unsafe { (api.mpv_create)() };
    if handle.is_null() {
        return Err(ViewerError::DecodeError("mpv_create returned null".into()));
    }
    let set_opt = |k: &str, v: &str| {
        if let (Ok(ck), Ok(cv)) = (CString::new(k), CString::new(v)) {
            unsafe {
                (api.mpv_set_option_string)(handle, ck.as_ptr(), cv.as_ptr());
            }
        }
    };
    set_opt("vo", "null");
    set_opt("vid", "no");
    set_opt("keep-open", "yes");
    set_opt("osc", "no");
    set_opt("osd-level", "0");
    set_opt("audio-pitch-correction", "yes");
    set_opt("volume-max", "150");
    set_opt("terminal", "no");
    set_opt("idle", "yes");
    let rc = unsafe { (api.mpv_initialize)(handle) };
    if rc < 0 {
        unsafe {
            (api.mpv_terminate_destroy)(handle);
        }
        return Err(ViewerError::DecodeError(format!(
            "mpv_initialize(audio-only) failed with error code {rc}"
        )));
    }
    Ok(handle)
}

fn check_mpv_rc(rc: c_int, context: &str) -> Result<()> {
    if rc >= 0 {
        Ok(())
    } else {
        Err(ViewerError::DecodeError(format!(
            "libmpv `{context}` failed with error code {rc}"
        )))
    }
}

fn parse_track_list_json(raw: &str) -> (Vec<VideoTrackInfo>, Vec<VideoTrackInfo>) {
    let mut audio = Vec::new();
    let mut subs = Vec::new();
    let Ok(serde_json::Value::Array(items)) = serde_json::from_str::<serde_json::Value>(raw) else {
        return (audio, subs);
    };
    for item in items {
        let Some(obj) = item.as_object() else {
            continue;
        };
        let track_type = obj
            .get("type")
            .and_then(serde_json::Value::as_str)
            .unwrap_or("")
            .to_string();
        let id = obj.get("id").and_then(serde_json::Value::as_i64).unwrap_or(0);
        let info = VideoTrackInfo {
            id,
            track_type: track_type.clone(),
            title: obj
                .get("title")
                .and_then(serde_json::Value::as_str)
                .map(str::to_string),
            lang: obj
                .get("lang")
                .and_then(serde_json::Value::as_str)
                .map(str::to_string),
            codec: obj
                .get("codec")
                .and_then(serde_json::Value::as_str)
                .map(str::to_string),
            selected: obj
                .get("selected")
                .and_then(serde_json::Value::as_bool)
                .unwrap_or(false),
            external: obj
                .get("external")
                .and_then(serde_json::Value::as_bool)
                .unwrap_or(false),
        };
        match track_type.as_str() {
            "audio" => audio.push(info),
            "sub" => subs.push(info),
            _ => {}
        }
    }
    (audio, subs)
}

fn parse_chapter_list_json(raw: &str) -> Vec<VideoChapter> {
    let Ok(serde_json::Value::Array(items)) = serde_json::from_str::<serde_json::Value>(raw) else {
        return Vec::new();
    };
    items
        .into_iter()
        .enumerate()
        .filter_map(|(index, item)| {
            let obj = item.as_object()?;
            let time_sec = obj.get("time").and_then(serde_json::Value::as_f64)?;
            let title = obj
                .get("title")
                .and_then(serde_json::Value::as_str)
                .filter(|s| !s.is_empty())
                .map(str::to_string)
                .unwrap_or_else(|| format!("Chapter {}", index + 1));
            Some(VideoChapter {
                index,
                title,
                time_sec,
            })
        })
        .collect()
}
