use std::fs;
use std::io::Cursor;
use std::path::Path;

use lofty::file::{AudioFile, FileType, TaggedFileExt};
use lofty::picture::PictureType;
use lofty::probe::Probe;
use lofty::tag::{Accessor, ItemKey};

use crate::audio::{AudioMetadata, LrcLine};
use crate::sniff::sniff_bytes;

/// Parse LRC synced lyrics supporting `[mm:ss]`, `[mm:ss.xx]`, `[mm:ss.xxx]`, multiple
/// timestamps per line, and `[offset:+/-ms]`. Returns cues sorted chronologically.
pub fn parse_lrc(text: &str) -> Vec<LrcLine> {
    let mut offset_sec = 0.0f64;
    let mut cues: Vec<LrcLine> = Vec::new();

    // First pass: collect global `[offset:+/-ms]` if present
    for raw_line in text.lines() {
        let line = raw_line.trim().trim_start_matches('\u{FEFF}');
        if let Some(inner) = line.strip_prefix("[offset:").and_then(|s| s.strip_suffix(']')) {
            if let Ok(ms) = inner.trim().parse::<f64>() {
                // Positive offset in LRC means lyrics are shifted earlier (subtract ms) or wait:
                // Per LRC specification: [offset:+/- overall timestamp adjustment in ms,
                // + shifts time up (earlier display), - shifts time down].
                offset_sec = ms / 1000.0;
            }
        }
    }

    for raw_line in text.lines() {
        let mut rest = raw_line.trim().trim_start_matches('\u{FEFF}');
        let mut timestamps: Vec<f64> = Vec::new();

        while let Some(after_open) = rest.strip_prefix('[') {
            let Some(close_idx) = after_open.find(']') else {
                break;
            };
            let tag = &after_open[..close_idx];
            if let Some(ts) = parse_lrc_timestamp(tag) {
                timestamps.push(ts);
                rest = &after_open[close_idx + 1..];
            } else {
                // Metadata tag like `[ar:Artist]`, `[ti:Title]`, `[offset:...]`
                break;
            }
        }

        if timestamps.is_empty() {
            continue;
        }

        let lyric_text = rest.trim().to_string();
        for ts in timestamps {
            let adjusted = (ts - offset_sec).max(0.0);
            cues.push(LrcLine {
                time_sec: adjusted,
                text: lyric_text.clone(),
            });
        }
    }

    cues.sort_by(|a, b| {
        a.time_sec
            .partial_cmp(&b.time_sec)
            .unwrap_or(std::cmp::Ordering::Equal)
    });
    cues
}

fn parse_lrc_timestamp(tag: &str) -> Option<f64> {
    let (min_str, sec_part) = tag.trim().split_once(':')?;
    if min_str.is_empty() || !min_str.chars().all(|c| c.is_ascii_digit()) {
        return None;
    }
    let minutes: f64 = min_str.parse().ok()?;
    let seconds: f64 = if let Some((whole, frac)) = sec_part.split_once('.') {
        if whole.is_empty()
            || !whole.chars().all(|c| c.is_ascii_digit())
            || (!frac.is_empty() && !frac.chars().all(|c| c.is_ascii_digit()))
        {
            return None;
        }
        let s: f64 = whole.parse().ok()?;
        let denom = 10f64.powi(frac.len() as i32);
        let f: f64 = if frac.is_empty() {
            0.0
        } else {
            frac.parse().ok()?
        };
        s + f / denom
    } else {
        if sec_part.is_empty() || !sec_part.chars().all(|c| c.is_ascii_digit()) {
            return None;
        }
        sec_part.parse().ok()?
    };

    if !(0.0..60.0).contains(&seconds) {
        return None;
    }
    Some(minutes * 60.0 + seconds)
}

/// Read audio tags, technical properties, embedded cover art, embedded lyrics, and paired
/// `<stem>.lrc` sidecar file.
///
/// Strict Windows `WinError 32` safety: reads bytes into memory and closes all file handles
/// immediately before parsing.
pub fn read_audio_metadata(path: &Path) -> AudioMetadata {
    let mut meta = AudioMetadata::default();

    let Ok(bytes) = fs::read(path) else {
        return meta;
    };

    let sniff = sniff_bytes(&bytes, Some(path));
    if let Some(afmt) = sniff.audio_format {
        meta.container = format!("{afmt:?}").to_ascii_uppercase();
        meta.codec = meta.container.clone();
    }

    let ext_hint = path
        .extension()
        .and_then(|e| e.to_str())
        .map(|s| s.to_ascii_lowercase());

    let probe_res = Probe::new(Cursor::new(&bytes))
        .guess_file_type()
        .ok()
        .and_then(|p| {
            let p = if p.file_type().is_none() {
                if let Some(ft) = ext_hint.as_deref().and_then(file_type_from_ext) {
                    p.set_file_type(ft)
                } else {
                    p
                }
            } else {
                p
            };
            p.read().ok()
        });

    if let Some(tagged) = probe_res {
        let props = tagged.properties();
        meta.duration_sec = props.duration().as_secs_f64();
        meta.sample_rate = props.sample_rate().unwrap_or(0);
        meta.bit_depth = props.bit_depth().unwrap_or(0) as u16;
        meta.channels = props.channels().unwrap_or(0) as u16;
        meta.bitrate_kbps = props.audio_bitrate().unwrap_or(0);
        let ft = tagged.file_type();
        if meta.container.is_empty() {
            meta.container = format!("{ft:?}");
        }
        meta.codec = format!("{ft:?}");

        if let Some(tag) = tagged.primary_tag().or_else(|| tagged.first_tag()) {
            meta.title = tag.title().map(|s| s.into_owned()).filter(|s| !s.is_empty());
            meta.artist = tag.artist().map(|s| s.into_owned()).filter(|s| !s.is_empty());
            meta.album = tag.album().map(|s| s.into_owned()).filter(|s| !s.is_empty());
            meta.track_number = tag.track();
            meta.year = tag.year();
            meta.genre = tag.genre().map(|s| s.into_owned()).filter(|s| !s.is_empty());
            meta.comment = tag.comment().map(|s| s.into_owned()).filter(|s| !s.is_empty());

            meta.album_artist = tag
                .get_string(&ItemKey::AlbumArtist)
                .map(str::to_string)
                .filter(|s| !s.is_empty());
            meta.composer = tag
                .get_string(&ItemKey::Composer)
                .map(str::to_string)
                .filter(|s| !s.is_empty());
            meta.bpm = tag
                .get_string(&ItemKey::Bpm)
                .or_else(|| tag.get_string(&ItemKey::IntegerBpm))
                .map(str::to_string)
                .filter(|s| !s.is_empty());
            meta.key = tag
                .get_string(&ItemKey::InitialKey)
                .map(str::to_string)
                .filter(|s| !s.is_empty());
            meta.replay_gain = tag
                .get_string(&ItemKey::ReplayGainTrackGain)
                .or_else(|| tag.get_string(&ItemKey::ReplayGainAlbumGain))
                .map(str::to_string)
                .filter(|s| !s.is_empty());
            meta.embedded_lyrics = tag
                .get_string(&ItemKey::Lyrics)
                .map(str::to_string)
                .filter(|s| !s.is_empty());

            let mut raw_tags = Vec::new();
            for item in tag.items() {
                if let Some(val) = item.value().text() {
                    let key_name = format!("{:?}", item.key());
                    let trimmed = val.trim();
                    if !trimmed.is_empty() {
                        raw_tags.push((key_name, trimmed.to_string()));
                    }
                }
            }
            meta.extra_tags = deduplicate_and_format_tags(raw_tags);
            meta.extra_tags.truncate(64);

            // Cover art (prefer CoverFront, fallback first picture)
            let pictures = tag.pictures();
            let chosen = pictures
                .iter()
                .find(|p| p.pic_type() == PictureType::CoverFront)
                .or_else(|| pictures.first());
            if let Some(pic) = chosen {
                let data = pic.data().to_vec();
                meta.cover_art_dims = probe_image_dimensions(&data);
                meta.cover_art = Some(data);
            }
        }
    }

    // Check paired `<stem>.lrc` sidecar file next to audio file
    let sidecar_lrc = path.with_extension("lrc");
    if sidecar_lrc.is_file() {
        if let Ok(lrc_text) = fs::read_to_string(&sidecar_lrc) {
            let parsed = parse_lrc(&lrc_text);
            if !parsed.is_empty() {
                meta.synced_lyrics = parsed;
            }
        }
    }

    // Fallback: parse embedded lyrics if they contain `[mm:ss` timestamps
    if meta.synced_lyrics.is_empty() {
        if let Some(ref embedded) = meta.embedded_lyrics {
            if embedded.contains('[') && embedded.contains(':') {
                let parsed = parse_lrc(embedded);
                if !parsed.is_empty() {
                    meta.synced_lyrics = parsed;
                }
            }
        }
    }

    meta
}

/// Format a raw `lofty` `ItemKey` Debug name (e.g. `TrackTitle`, `EncoderSoftware`,
/// `Unknown("encoder")`, `Unknown("replaygain_track_gain")`) into a clean human-readable label.
/// Never returns `Unknown(...)` verbatim.
pub fn format_tag_key(raw_key: &str) -> String {
    let trimmed = raw_key.trim();
    let unwrapped = if let Some(inner) = trimmed
        .strip_prefix("Unknown(\"")
        .and_then(|s| s.strip_suffix("\")"))
    {
        inner.trim()
    } else if let Some(inner) = trimmed
        .strip_prefix("Unknown(")
        .and_then(|s| s.strip_suffix(')'))
    {
        inner.trim().trim_matches('"')
    } else {
        trimmed
    };

    let lower = unwrapped.to_ascii_lowercase().replace('-', "_");
    let canonical = match lower.as_str() {
        "title" | "tracktitle" | "track_title" | "tit2" | "inam" => return "Title".to_string(),
        "artist" | "trackartist" | "track_artist" | "tpe1" | "iart" => return "Artist".to_string(),
        "album" | "albumtitle" | "album_title" | "talb" | "iprd" => return "Album".to_string(),
        "albumartist" | "album_artist" | "tpe2" => return "Album Artist".to_string(),
        "year" | "recordingdate" | "recording_date" | "originalreleasedate"
        | "original_release_date" | "date" | "tyer" | "tdrc" => return "Year".to_string(),
        "track" | "tracknumber" | "track_number" | "trck" => return "Track".to_string(),
        "disc" | "discnumber" | "disc_number" | "tpos" => return "Disc".to_string(),
        "genre" | "tcon" | "ignr" => return "Genre".to_string(),
        "composer" | "tcom" => return "Composer".to_string(),
        "comment" | "comm" | "icmt" => return "Comment".to_string(),
        "encoder" | "encodersoftware" | "encoder_software" | "encodersettings"
        | "encoder_settings" | "encodedby" | "encoded_by" | "tsse" | "isft" => {
            return "Encoder".to_string()
        }
        "bpm" | "integerbpm" | "integer_bpm" | "tbpm" => return "BPM".to_string(),
        "initialkey" | "initial_key" | "key" | "tkey" => return "Key".to_string(),
        "lyrics" | "uslt" => return "Lyrics".to_string(),
        "replaygaintrackgain" | "replaygain_track_gain" => {
            return "ReplayGain Track Gain".to_string()
        }
        "replaygainalbumgain" | "replaygain_album_gain" => {
            return "ReplayGain Album Gain".to_string()
        }
        "replaygaintrackpeak" | "replaygain_track_peak" => {
            return "ReplayGain Track Peak".to_string()
        }
        "replaygainalbumpeak" | "replaygain_album_peak" => {
            return "ReplayGain Album Peak".to_string()
        }
        _ => unwrapped,
    };

    // Split underscores/hyphens/dots and CamelCase boundaries into clean Title Case words.
    let mut words: Vec<String> = Vec::new();
    for segment in canonical.split(['_', '-', '.', ' ']) {
        if segment.is_empty() {
            continue;
        }
        let mut cur = String::new();
        let chars: Vec<char> = segment.chars().collect();
        for (i, &ch) in chars.iter().enumerate() {
            let prev_lower = i > 0 && chars[i - 1].is_ascii_lowercase();
            let next_lower = i + 1 < chars.len() && chars[i + 1].is_ascii_lowercase();
            if ch.is_ascii_uppercase() && !cur.is_empty() && (prev_lower || next_lower) {
                words.push(cur);
                cur = String::new();
            }
            cur.push(ch);
        }
        if !cur.is_empty() {
            words.push(cur);
        }
    }

    if words.is_empty() {
        return "Tag".to_string();
    }

    words
        .into_iter()
        .map(|w| {
            let wl = w.to_ascii_lowercase();
            match wl.as_str() {
                "replaygain" => "ReplayGain".to_string(),
                "bpm" | "isrc" | "url" | "id" | "uuid" | "mbid" | "ufid" | "cd" | "dj" | "eq"
                | "lufs" | "dr" | "asin" | "upc" => wl.to_ascii_uppercase(),
                _ => {
                    let mut chars = wl.chars();
                    match chars.next() {
                        Some(first) => {
                            let mut out = first.to_uppercase().to_string();
                            out.push_str(chars.as_str());
                            out
                        }
                        None => String::new(),
                    }
                }
            }
        })
        .collect::<Vec<_>>()
        .join(" ")
}

/// Format and deduplicate audio tag pairs so canonical aliases (`Title`/`TrackTitle`,
/// `Artist`/`TrackArtist`, `Album`/`AlbumTitle`, `Year`/`RecordingDate`, `Track`/`TrackNumber`,
/// `Genre`, `Encoder`/`EncoderSoftware`/`EncoderSettings`/`Unknown("encoder")`) appear at most once.
pub fn deduplicate_and_format_tags(raw_tags: Vec<(String, String)>) -> Vec<(String, String)> {
    let mut seen = std::collections::HashSet::<String>::new();
    let mut out = Vec::new();
    for (raw_key, raw_val) in raw_tags {
        let val = raw_val.trim();
        if val.is_empty() {
            continue;
        }
        let key = format_tag_key(&raw_key);
        let dedup_id = key.to_ascii_lowercase();
        if seen.insert(dedup_id) {
            out.push((key, val.to_string()));
        }
    }
    out
}

fn file_type_from_ext(ext: &str) -> Option<FileType> {
    match ext {
        "mp3" => Some(FileType::Mpeg),
        "wav" => Some(FileType::Wav),
        "flac" => Some(FileType::Flac),
        "ogg" | "oga" => Some(FileType::Vorbis),
        "opus" => Some(FileType::Opus),
        "m4a" | "m4b" | "m4p" | "alac" => Some(FileType::Mp4),
        "aac" => Some(FileType::Aac),
        "aiff" | "aif" | "aifc" => Some(FileType::Aiff),
        "ape" => Some(FileType::Ape),
        "wv" => Some(FileType::WavPack),
        "mpc" => Some(FileType::Mpc),
        _ => None,
    }
}

fn probe_image_dimensions(bytes: &[u8]) -> Option<(u32, u32)> {
    image::ImageReader::new(Cursor::new(bytes))
        .with_guessed_format()
        .ok()?
        .into_dimensions()
        .ok()
}
