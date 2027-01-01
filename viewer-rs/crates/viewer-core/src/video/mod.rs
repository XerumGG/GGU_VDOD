pub mod mpv_engine;

use std::path::PathBuf;

use serde::{Deserialize, Serialize};

pub use mpv_engine::{
    default_mpv_vo_attempts, discover_mpv_path, discover_mpv_path_in, MpvEngine, MpvEventKind,
};

/// 10-band graphic equalizer center frequencies (Hz).
pub const AUDIO_EQ_FREQUENCIES: [u32; 10] = [
    31, 62, 125, 250, 500, 1000, 2000, 4000, 8000, 16000,
];

/// Loop mode for video playback.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum VideoLoopMode {
    #[default]
    Off,
    One,
    Ab,
}

/// Video aspect ratio override mode.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum VideoAspectMode {
    #[default]
    Auto,
    Ratio16x9,
    Ratio4x3,
    Ratio21x9,
    Ratio1x1,
}

impl VideoAspectMode {
    pub fn as_mpv_arg(self) -> &'static str {
        match self {
            Self::Auto => "-1",
            Self::Ratio16x9 => "16:9",
            Self::Ratio4x3 => "4:3",
            Self::Ratio21x9 => "21:9",
            Self::Ratio1x1 => "1:1",
        }
    }
}

/// Deinterlacing mode for interlaced video streams.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum DeinterlaceMode {
    Off,
    #[default]
    Auto,
    On,
}

impl DeinterlaceMode {
    pub fn as_mpv_arg(self) -> &'static str {
        match self {
            Self::Off => "no",
            Self::Auto => "auto",
            Self::On => "yes",
        }
    }
}

/// Real-time video color equalizer parameters (each clamped to `-100..=100`, default `0`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub struct VideoEqState {
    pub brightness: i32,
    pub contrast: i32,
    pub saturation: i32,
    pub gamma: i32,
    pub hue: i32,
}

impl VideoEqState {
    pub fn clamped(self) -> Self {
        Self {
            brightness: self.brightness.clamp(-100, 100),
            contrast: self.contrast.clamp(-100, 100),
            saturation: self.saturation.clamp(-100, 100),
            gamma: self.gamma.clamp(-100, 100),
            hue: self.hue.clamp(-100, 100),
        }
    }

    pub fn is_default(&self) -> bool {
        self.brightness == 0
            && self.contrast == 0
            && self.saturation == 0
            && self.gamma == 0
            && self.hue == 0
    }

    pub fn reset(&mut self) {
        *self = Self::default();
    }
}

/// Built-in 10-band audio equalizer presets (gains in dB, `-12.0..=12.0`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum AudioEqPreset {
    #[default]
    Flat,
    BassBoost,
    Vocal,
    Cinema,
    Headphones,
    Rock,
}

impl AudioEqPreset {
    pub fn bands(self) -> [f32; 10] {
        match self {
            Self::Flat => [0.0; 10],
            Self::BassBoost => [6.0, 5.0, 4.0, 2.0, 0.5, 0.0, 0.0, 0.5, 1.0, 1.0],
            Self::Vocal => [-2.0, -1.5, -1.0, 1.0, 3.0, 4.0, 3.5, 2.0, 0.5, -1.0],
            Self::Cinema => [4.0, 3.0, 1.5, 0.0, 1.0, 2.0, 1.5, 2.5, 3.0, 2.0],
            Self::Headphones => [3.0, 2.5, 1.0, -1.0, 0.0, 1.0, 2.5, 3.5, 4.0, 3.0],
            Self::Rock => [4.5, 3.0, 1.5, -1.0, -1.5, 0.5, 2.5, 3.5, 4.0, 3.5],
        }
    }
}

/// Build an mpv `lavfi` 10-band equalizer audio filter string.
///
/// Returns an empty string `""` when all 10 bands are effectively zero (`|g| < 0.05` dB),
/// so mpv cleanly bypasses audio filtering with zero overhead.
pub fn build_audio_eq_lavfi_filter(bands: &[f32; 10]) -> String {
    let mut clauses = Vec::new();
    for (&freq, &raw_gain) in AUDIO_EQ_FREQUENCIES.iter().zip(bands.iter()) {
        let gain = if raw_gain.is_finite() {
            raw_gain.clamp(-12.0, 12.0)
        } else {
            0.0
        };
        if gain.abs() >= 0.05 {
            clauses.push(format!("equalizer=f={freq}:t=q:w=1.41:g={gain:.2}"));
        }
    }
    if clauses.is_empty() {
        String::new()
    } else {
        format!("lavfi=[{}]", clauses.join(","))
    }
}

/// Lightweight per-tab video playback & processing state (~232 bytes when empty),
/// enabling 500+ open video tabs with < 1 MB RAM while sharing one active `MpvEngine`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct VideoTabState {
    pub position_sec: f64,
    pub duration_sec: f64,
    pub paused: bool,
    pub speed: f64,
    pub volume: f64,
    pub muted: bool,
    pub loop_mode: VideoLoopMode,
    pub ab_a: Option<f64>,
    pub ab_b: Option<f64>,
    pub audio_track: Option<i64>,
    pub sub_track: Option<i64>,
    pub external_subs: Vec<PathBuf>,
    pub aspect_override: VideoAspectMode,
    pub deinterlace: DeinterlaceMode,
    pub rotate_deg: u16,
    pub flip_h: bool,
    pub flip_v: bool,
    pub video_zoom: f32,
    pub eq: VideoEqState,
    pub audio_delay_ms: i32,
    pub sub_delay_ms: i32,
    pub sub_scale: f32,
    pub audio_eq_bands: [f32; 10],
    pub pitch_correction: bool,
    pub bookmarks: Vec<(f64, String)>,
}

impl Default for VideoTabState {
    fn default() -> Self {
        Self {
            position_sec: 0.0,
            duration_sec: 0.0,
            paused: false,
            speed: 1.0,
            volume: 100.0,
            muted: false,
            loop_mode: VideoLoopMode::Off,
            ab_a: None,
            ab_b: None,
            audio_track: None,
            sub_track: None,
            external_subs: Vec::new(),
            aspect_override: VideoAspectMode::Auto,
            deinterlace: DeinterlaceMode::Auto,
            rotate_deg: 0,
            flip_h: false,
            flip_v: false,
            video_zoom: 1.0,
            eq: VideoEqState::default(),
            audio_delay_ms: 0,
            sub_delay_ms: 0,
            sub_scale: 1.0,
            audio_eq_bands: [0.0; 10],
            pitch_correction: true,
            bookmarks: Vec::new(),
        }
    }
}

impl VideoTabState {
    pub fn set_speed(&mut self, speed: f64) {
        self.speed = if speed.is_finite() {
            speed.clamp(0.25, 4.0)
        } else {
            1.0
        };
    }

    pub fn set_volume(&mut self, volume: f64) {
        self.volume = if volume.is_finite() {
            volume.clamp(0.0, 150.0)
        } else {
            100.0
        };
    }

    pub fn set_rotate_deg(&mut self, deg: u16) {
        self.rotate_deg = match (deg / 90) % 4 {
            1 => 90,
            2 => 180,
            3 => 270,
            _ => 0,
        };
    }

    pub fn rotate_cw(&mut self) {
        self.rotate_deg = (self.rotate_deg + 90) % 360;
    }

    pub fn rotate_ccw(&mut self) {
        self.rotate_deg = (self.rotate_deg + 270) % 360;
    }

    pub fn set_video_zoom(&mut self, zoom: f32) {
        self.video_zoom = if zoom.is_finite() {
            zoom.clamp(0.5, 4.0)
        } else {
            1.0
        };
    }

    pub fn set_audio_delay_ms(&mut self, delay_ms: i32) {
        self.audio_delay_ms = delay_ms.clamp(-5000, 5000);
    }

    pub fn set_sub_delay_ms(&mut self, delay_ms: i32) {
        self.sub_delay_ms = delay_ms.clamp(-10_000, 10_000);
    }

    pub fn set_sub_scale(&mut self, scale: f32) {
        self.sub_scale = if scale.is_finite() {
            scale.clamp(0.5, 2.0)
        } else {
            1.0
        };
    }

    pub fn set_audio_eq_band(&mut self, band_index: usize, db: f32) {
        if let Some(slot) = self.audio_eq_bands.get_mut(band_index) {
            *slot = if db.is_finite() {
                db.clamp(-12.0, 12.0)
            } else {
                0.0
            };
        }
    }

    pub fn apply_audio_eq_preset(&mut self, preset: AudioEqPreset) {
        self.audio_eq_bands = preset.bands();
    }

    pub fn add_bookmark(&mut self, time_sec: f64, label: impl Into<String>) {
        if time_sec.is_finite() && time_sec >= 0.0 {
            self.bookmarks.push((time_sec, label.into()));
            self.bookmarks
                .sort_by(|a, b| a.0.partial_cmp(&b.0).unwrap_or(std::cmp::Ordering::Equal));
        }
    }

    pub fn clamp_all(&mut self) {
        self.position_sec = if self.position_sec.is_finite() {
            self.position_sec.max(0.0)
        } else {
            0.0
        };
        self.duration_sec = if self.duration_sec.is_finite() {
            self.duration_sec.max(0.0)
        } else {
            0.0
        };
        self.set_speed(self.speed);
        self.set_volume(self.volume);
        self.set_rotate_deg(self.rotate_deg);
        self.set_video_zoom(self.video_zoom);
        self.eq = self.eq.clamped();
        self.set_audio_delay_ms(self.audio_delay_ms);
        self.set_sub_delay_ms(self.sub_delay_ms);
        self.set_sub_scale(self.sub_scale);
        for band in &mut self.audio_eq_bands {
            *band = if band.is_finite() {
                band.clamp(-12.0, 12.0)
            } else {
                0.0
            };
        }
    }
}

/// Metadata for an audio, subtitle, or video track reported by `libmpv`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct VideoTrackInfo {
    pub id: i64,
    pub track_type: String,
    pub title: Option<String>,
    pub lang: Option<String>,
    pub codec: Option<String>,
    pub selected: bool,
    pub external: bool,
}

/// Metadata for a chapter marker in a video container.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct VideoChapter {
    pub index: usize,
    pub title: String,
    pub time_sec: f64,
}

/// Rich container, stream, hardware-decode, track, and chapter info for the active video.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct VideoMediaInfo {
    pub container: String,
    pub video_codec: String,
    pub width: u32,
    pub height: u32,
    pub fps: f64,
    pub bitrate_bps: i64,
    pub pixel_format: String,
    pub hdr_transfer: String,
    pub hwdec_current: String,
    pub audio_tracks: Vec<VideoTrackInfo>,
    pub sub_tracks: Vec<VideoTrackInfo>,
    pub chapters: Vec<VideoChapter>,
}
