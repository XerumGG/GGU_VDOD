pub mod analyze;
pub mod tags;

use serde::{Deserialize, Serialize};

use crate::video::{AudioEqPreset, VideoLoopMode};

pub use analyze::{
    analyze_audio_file, discover_ffmpeg_path, discover_ffmpeg_path_in, render_spectrogram_rgba,
    slice_spectrogram_rgba, spectrogram_palette_rgba, AudioAnalysisCache, AudioAnalysisEvent,
    AudioAnalysisScheduler, DEFAULT_AUDIO_ANALYSIS_CACHE_BYTES, SPECTROGRAM_BINS,
    SPECTROGRAM_SLICES, WAVEFORM_BUCKETS,
};
pub use tags::{deduplicate_and_format_tags, format_tag_key, parse_lrc, read_audio_metadata};

/// Visualization layout for the audio canvas.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum AudioViewMode {
    #[default]
    Waveform,
    Spectrogram,
    Split,
}

/// Output channel routing mode for audio playback.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum AudioChannelMode {
    #[default]
    Stereo,
    Mono,
}

/// One synchronized lyric cue parsed from an `.lrc` sidecar or embedded lyrics tag.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct LrcLine {
    pub time_sec: f64,
    pub text: String,
}

/// Complete tag, technical property, cover-art, and lyric metadata for an audio file.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct AudioMetadata {
    pub title: Option<String>,
    pub artist: Option<String>,
    pub album: Option<String>,
    pub album_artist: Option<String>,
    pub track_number: Option<u32>,
    pub year: Option<u32>,
    pub genre: Option<String>,
    pub composer: Option<String>,
    pub bpm: Option<String>,
    pub key: Option<String>,
    pub replay_gain: Option<String>,
    pub comment: Option<String>,
    pub codec: String,
    pub container: String,
    pub sample_rate: u32,
    pub bit_depth: u16,
    pub channels: u16,
    pub bitrate_kbps: u32,
    pub duration_sec: f64,
    pub extra_tags: Vec<(String, String)>,
    pub cover_art: Option<Vec<u8>>,
    pub cover_art_dims: Option<(u32, u32)>,
    pub embedded_lyrics: Option<String>,
    pub synced_lyrics: Vec<LrcLine>,
}

/// Precomputed waveform peaks, log-frequency spectrogram, and loudness metrics for an audio file.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct AudioAnalysis {
    pub sample_rate: u32,
    pub channels: u16,
    pub duration_sec: f64,
    /// `WAVEFORM_BUCKETS` `(min, max)` normalized peak pairs for the left channel.
    pub left_peaks: Vec<(f32, f32)>,
    /// `WAVEFORM_BUCKETS` `(min, max)` normalized peak pairs for the right channel.
    pub right_peaks: Vec<(f32, f32)>,
    /// `WAVEFORM_BUCKETS` `(min, max)` normalized peak pairs for the mono sum.
    pub mono_peaks: Vec<(f32, f32)>,
    /// Flattened `SPECTROGRAM_SLICES * SPECTROGRAM_BINS` magnitudes mapped `-96..0 dB` -> `0..=255`.
    pub spectrogram: Vec<u8>,
    pub peak_dbfs: f32,
    pub rms_dbfs: f32,
    pub integrated_lufs: f32,
    pub dynamic_range_db: f32,
    pub clipped_samples: u64,
    pub used_ffmpeg_fallback: bool,
}

impl AudioAnalysis {
    /// Approximate heap byte footprint used by [`AudioAnalysisCache`] LRU budgeting.
    pub fn byte_size(&self) -> usize {
        self.left_peaks.len() * std::mem::size_of::<(f32, f32)>()
            + self.right_peaks.len() * std::mem::size_of::<(f32, f32)>()
            + self.mono_peaks.len() * std::mem::size_of::<(f32, f32)>()
            + self.spectrogram.len()
            + std::mem::size_of::<Self>()
    }
}

/// Lightweight per-tab audio playback & visualization state (boxed inside `TabMeta` so 1,000+
/// open audio tabs stay under 1 MB RAM).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct AudioTabState {
    pub position_sec: f64,
    pub duration_sec: f64,
    pub paused: bool,
    pub speed: f64,
    pub volume: f64,
    pub muted: bool,
    pub loop_mode: VideoLoopMode,
    pub ab_a: Option<f64>,
    pub ab_b: Option<f64>,
    pub view_mode: AudioViewMode,
    pub channel_mode: AudioChannelMode,
    pub zoom: f32,
    pub scroll_offset: f32,
    pub audio_eq_bands: [f32; 10],
    pub pitch_preserve: bool,
    pub bookmarks: Vec<(f64, String)>,
}

impl Default for AudioTabState {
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
            view_mode: AudioViewMode::Waveform,
            channel_mode: AudioChannelMode::Stereo,
            zoom: 1.0,
            scroll_offset: 0.0,
            audio_eq_bands: [0.0; 10],
            pitch_preserve: true,
            bookmarks: Vec::new(),
        }
    }
}

impl AudioTabState {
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

    pub fn set_zoom(&mut self, zoom: f32) {
        self.zoom = if zoom.is_finite() {
            zoom.clamp(1.0, 64.0)
        } else {
            1.0
        };
    }

    pub fn set_scroll_offset(&mut self, offset: f32) {
        self.scroll_offset = if offset.is_finite() {
            offset.clamp(0.0, 1.0)
        } else {
            0.0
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
        self.set_zoom(self.zoom);
        self.set_scroll_offset(self.scroll_offset);
        for band in &mut self.audio_eq_bands {
            *band = if band.is_finite() {
                band.clamp(-12.0, 12.0)
            } else {
                0.0
            };
        }
    }
}
