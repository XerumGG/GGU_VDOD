use std::path::{Path, PathBuf};
use std::sync::atomic::AtomicBool;
use std::sync::Arc;

use viewer_core::{
    analyze_audio_file, deduplicate_and_format_tags, discover_ffmpeg_path_in, discover_mpv_path,
    format_tag_key, parse_lrc, read_audio_metadata, render_spectrogram_rgba,
    slice_spectrogram_rgba, sniff_bytes, spectrogram_palette_rgba, AudioAnalysis,
    AudioAnalysisCache, AudioAnalysisScheduler, AudioChannelMode, AudioEqPreset, AudioFormat,
    AudioTabState, AudioViewMode, ContainerKind, ImageFormat, MpvEngine, TabId, TabMeta,
    VideoFormat, VideoLoopMode, ViewerError, SPECTROGRAM_BINS, SPECTROGRAM_SLICES,
    WAVEFORM_BUCKETS,
};

fn build_pcm_wav_16bit_stereo(sample_rate: u32, freq_hz: f32, amplitude: f32, secs: f32) -> Vec<u8> {
    let frames = (sample_rate as f32 * secs) as usize;
    let data_bytes = frames * 4; // 2 channels * 2 bytes
    let mut out = Vec::with_capacity(44 + data_bytes);
    out.extend_from_slice(b"RIFF");
    out.extend_from_slice(&((36 + data_bytes) as u32).to_le_bytes());
    out.extend_from_slice(b"WAVE");
    out.extend_from_slice(b"fmt ");
    out.extend_from_slice(&16u32.to_le_bytes());
    out.extend_from_slice(&1u16.to_le_bytes()); // PCM
    out.extend_from_slice(&2u16.to_le_bytes()); // stereo
    out.extend_from_slice(&sample_rate.to_le_bytes());
    out.extend_from_slice(&(sample_rate * 4).to_le_bytes()); // byte rate
    out.extend_from_slice(&4u16.to_le_bytes()); // block align
    out.extend_from_slice(&16u16.to_le_bytes()); // bits per sample
    out.extend_from_slice(b"data");
    out.extend_from_slice(&(data_bytes as u32).to_le_bytes());

    for i in 0..frames {
        let t = i as f32 / sample_rate as f32;
        let sample = (2.0 * std::f32::consts::PI * freq_hz * t).sin() * amplitude;
        let s16 = (sample.clamp(-1.0, 1.0) * 32767.0).round() as i16;
        out.extend_from_slice(&s16.to_le_bytes()); // L
        out.extend_from_slice(&s16.to_le_bytes()); // R
    }
    out
}

fn build_wav_with_info_tags(wav_bytes: &[u8]) -> Vec<u8> {
    // Append a valid RIFF LIST/INFO chunk (`INAM` = title, `IART` = artist)
    let mut info = b"INFO".to_vec();
    let push_sub = |dst: &mut Vec<u8>, id: &[u8; 4], val: &str| {
        let mut s = val.as_bytes().to_vec();
        s.push(0); // NUL terminator
        dst.extend_from_slice(id);
        dst.extend_from_slice(&(s.len() as u32).to_le_bytes());
        dst.extend_from_slice(&s);
        if s.len() & 1 == 1 {
            dst.push(0);
        }
    };
    push_sub(&mut info, b"INAM", "Midnight Signal");
    push_sub(&mut info, b"IART", "AMEBA Synth");
    push_sub(&mut info, b"IPRD", "Test Album");

    let mut out = wav_bytes.to_vec();
    out.extend_from_slice(b"LIST");
    out.extend_from_slice(&(info.len() as u32).to_le_bytes());
    out.extend_from_slice(&info);
    // Patch RIFF size header
    let riff_size = (out.len() - 8) as u32;
    out[4..8].copy_from_slice(&riff_size.to_le_bytes());
    out
}

#[test]
fn test_audio_magic_byte_sniffing_and_container_disambiguation() {
    let cases: &[(&str, Vec<u8>, AudioFormat)] = &[
        ("track.mp3", b"ID3\x04\x00\x00\x00\x00\x00\x00".to_vec(), AudioFormat::Mp3),
        ("raw.mp3", vec![0xFF, 0xFB, 0x90, 0x00, 0x00], AudioFormat::Mp3),
        ("sound.wav", b"RIFF\x24\x00\x00\x00WAVEfmt ".to_vec(), AudioFormat::Wav),
        ("song.flac", b"fLaC\x00\x00\x00\x22\x10\x00".to_vec(), AudioFormat::Flac),
        ("vorbis.ogg", b"OggS\x00\x02\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x01\x01\x1e\x01vorbis".to_vec(), AudioFormat::Ogg),
        ("voice.opus", b"OggS\x00\x02\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x01\x01\x13OpusHead".to_vec(), AudioFormat::Opus),
        ("oggflac.ogg", b"OggS\x00\x02\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x01\x01\x13\x7fFLAC".to_vec(), AudioFormat::Flac),
        ("song.m4a", b"\x00\x00\x00\x18ftypM4A \x00\x00\x00\x00isommp42".to_vec(), AudioFormat::M4a),
        ("lossless.alac", b"\x00\x00\x00\x18ftypM4A \x00\x00\x00\x00M4A isom".to_vec(), AudioFormat::Alac),
        ("adts.aac", vec![0xFF, 0xF1, 0x50, 0x80, 0x00, 0x1F, 0xFC], AudioFormat::Aac),
        ("studio.aiff", b"FORM\x00\x00\x00\x20AIFFCOMM".to_vec(), AudioFormat::Aiff),
        ("monkey.ape", b"MAC \x9E\x0F\x00\x00".to_vec(), AudioFormat::Ape),
        ("pack.wv", b"wvpk\x20\x00\x00\x00".to_vec(), AudioFormat::Wv),
        ("muse.mpc", b"MPCKSH\x00\x00".to_vec(), AudioFormat::Mpc),
        ("surround.ac3", vec![0x0B, 0x77, 0x00, 0x00, 0x18, 0x40], AudioFormat::Ac3),
        ("theater.dts", vec![0x7F, 0xFE, 0x80, 0x01, 0xFC, 0x3C], AudioFormat::Dts),
        ("memo.amr", b"#!AMR\n\x00\x00".to_vec(), AudioFormat::Amr),
        ("apple.caf", b"caff\x00\x01\x00\x00desc".to_vec(), AudioFormat::Caf),
        ("dsd.dsf", b"DSD \x1C\x00\x00\x00".to_vec(), AudioFormat::Dsf),
        ("dsdiff.dff", b"FRM8\x00\x00\x00\x00\x00\x00\x00\x40DSD ".to_vec(), AudioFormat::Dff),
        ("chiptune.xm", b"Extended Module: Test Track\x00".to_vec(), AudioFormat::Xm),
        ("tracker.it", b"IMPMTestModule\x00\x00".to_vec(), AudioFormat::It),
    ];

    for (name, bytes, expected) in cases {
        let res = sniff_bytes(bytes, Some(Path::new(name)));
        assert_eq!(
            res.container_kind,
            ContainerKind::Audio,
            "expected Audio container for {name}, got {:?}",
            res.container_kind
        );
        assert_eq!(
            res.audio_format,
            Some(*expected),
            "wrong AudioFormat for {name}"
        );
        assert_eq!(res.video_format, None);
    }

    // MOD signature at offset 1080
    let mut mod_bytes = vec![0u8; 1088];
    mod_bytes[1080..1084].copy_from_slice(b"M.K.");
    let r_mod = sniff_bytes(&mod_bytes, Some(Path::new("amiga.mod")));
    assert_eq!(r_mod.container_kind, ContainerKind::Audio);
    assert_eq!(r_mod.audio_format, Some(AudioFormat::Mod));

    // S3M signature at offset 44
    let mut s3m_bytes = vec![0u8; 64];
    s3m_bytes[44..48].copy_from_slice(b"SCRM");
    let r_s3m = sniff_bytes(&s3m_bytes, Some(Path::new("scream.s3m")));
    assert_eq!(r_s3m.container_kind, ContainerKind::Audio);
    assert_eq!(r_s3m.audio_format, Some(AudioFormat::S3m));

    // MKA vs MKV disambiguation
    let mut ebml_mkv = vec![0x1A, 0x45, 0xDF, 0xA3, 0x9F, 0x42, 0x82, 0x88];
    ebml_mkv.extend_from_slice(b"matroska");
    let r_mka = sniff_bytes(&ebml_mkv, Some(Path::new("album.mka")));
    assert_eq!(r_mka.container_kind, ContainerKind::Audio);
    assert_eq!(r_mka.audio_format, Some(AudioFormat::Mka));
    let r_mkv = sniff_bytes(&ebml_mkv, Some(Path::new("movie.mkv")));
    assert_eq!(r_mkv.container_kind, ContainerKind::Video);
    assert_eq!(r_mkv.video_format, Some(VideoFormat::Mkv));

    // WMA vs WMV disambiguation
    let asf_guid: [u8; 16] = [
        0x30, 0x26, 0xB2, 0x75, 0x8E, 0x66, 0xCF, 0x11, 0xA6, 0xD9, 0x00, 0xAA, 0x00, 0x62, 0xCE,
        0x6C,
    ];
    let r_wma = sniff_bytes(&asf_guid, Some(Path::new("audio.wma")));
    assert_eq!(r_wma.container_kind, ContainerKind::Audio);
    assert_eq!(r_wma.audio_format, Some(AudioFormat::Wma));
    let r_wmv = sniff_bytes(&asf_guid, Some(Path::new("video.wmv")));
    assert_eq!(r_wmv.container_kind, ContainerKind::Video);
    assert_eq!(r_wmv.video_format, Some(VideoFormat::Wmv));

    // OGV video, MP4 video, WebM video, AVIF/HEIC/CR3 images MUST remain unchanged!
    let mut ogv = b"OggS\x00\x02\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00".to_vec();
    ogv.extend_from_slice(b"\x80theora");
    assert_eq!(sniff_bytes(&ogv, Some(Path::new("clip.ogv"))).container_kind, ContainerKind::Video);
    assert_eq!(sniff_bytes(&ogv, Some(Path::new("clip.ogv"))).video_format, Some(VideoFormat::Ogv));

    let mp4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00isommp42";
    assert_eq!(sniff_bytes(mp4, Some(Path::new("clip.mp4"))).container_kind, ContainerKind::Video);
    let avif = b"\x00\x00\x00\x18ftypavif\x00\x00\x00\x00mif1avif";
    assert_eq!(sniff_bytes(avif, Some(Path::new("pic.avif"))).container_kind, ContainerKind::Image);
    assert_eq!(sniff_bytes(avif, Some(Path::new("pic.avif"))).format, ImageFormat::Avif);
    let heic = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic";
    assert_eq!(sniff_bytes(heic, Some(Path::new("pic.heic"))).container_kind, ContainerKind::Image);
    let cr3 = b"\x00\x00\x00\x18ftypcrx \x00\x00\x00\x01crx isom";
    assert_eq!(sniff_bytes(cr3, Some(Path::new("raw.cr3"))).container_kind, ContainerKind::Image);
}

#[test]
fn test_symphonia_rustfft_analysis_clean_and_clipped_wav() {
    let dir = tempfile::tempdir().expect("tempdir");
    let cancel = AtomicBool::new(false);

    // 1. Clean -6 dBFS 1 kHz stereo sine wave (1.0s @ 44.1 kHz)
    let amp_minus6 = 10f32.powf(-6.0 / 20.0); // ~0.5012
    let clean_path = dir.path().join("clean_1khz.wav");
    std::fs::write(&clean_path, build_pcm_wav_16bit_stereo(44_100, 1000.0, amp_minus6, 1.0))
        .expect("write clean wav");

    let clean = analyze_audio_file(&clean_path, None, &cancel).expect("analyze clean wav");
    assert!(!clean.used_ffmpeg_fallback);
    assert_eq!(clean.sample_rate, 44_100);
    assert_eq!(clean.channels, 2);
    assert_eq!(clean.left_peaks.len(), WAVEFORM_BUCKETS);
    assert_eq!(clean.right_peaks.len(), WAVEFORM_BUCKETS);
    assert_eq!(clean.mono_peaks.len(), WAVEFORM_BUCKETS);
    assert_eq!(clean.spectrogram.len(), SPECTROGRAM_SLICES * SPECTROGRAM_BINS);
    assert!((clean.peak_dbfs - (-6.0)).abs() < 0.3, "peak_dbfs={}", clean.peak_dbfs);
    // Sine wave RMS is peak - 3.01 dB (~ -9.0 dBFS), DR ~ 3.0 dB
    assert!((clean.rms_dbfs - (-9.0)).abs() < 0.5, "rms_dbfs={}", clean.rms_dbfs);
    assert!((clean.dynamic_range_db - 3.0).abs() < 0.5, "dr={}", clean.dynamic_range_db);
    assert_eq!(clean.clipped_samples, 0);
    assert!(
        clean.integrated_lufs > -20.0 && clean.integrated_lufs < 0.0,
        "unexpected LUFS: {}",
        clean.integrated_lufs
    );
    // Spectrogram energy should peak strongly near 1 kHz (middle log bin ~ 65..80)
    let mid_slice = &clean.spectrogram[(SPECTROGRAM_SLICES / 2) * SPECTROGRAM_BINS
        ..(SPECTROGRAM_SLICES / 2 + 1) * SPECTROGRAM_BINS];
    let peak_bin = mid_slice
        .iter()
        .enumerate()
        .max_by_key(|&(_, v)| *v)
        .map(|(i, _)| i)
        .unwrap();
    assert!(
        (60..=80).contains(&peak_bin),
        "expected 1 kHz peak around bin 72, got bin {peak_bin}"
    );
    assert!(mid_slice[peak_bin] > 200);

    // 2. Intentionally clipped waveform (amplitude 1.5 -> clamped to +-1.0)
    let clipped_path = dir.path().join("clipped.wav");
    std::fs::write(&clipped_path, build_pcm_wav_16bit_stereo(44_100, 440.0, 1.5, 0.5))
        .expect("write clipped wav");
    let clipped = analyze_audio_file(&clipped_path, None, &cancel).expect("analyze clipped wav");
    assert!(
        clipped.clipped_samples > 100,
        "expected clipped_samples > 100, got {}",
        clipped.clipped_samples
    );
    assert!(clipped.peak_dbfs > -0.1);

    // Windows WinError 32 safety: immediate delete must succeed
    std::fs::remove_file(&clean_path).expect("delete clean wav immediately");
    std::fs::remove_file(&clipped_path).expect("delete clipped wav immediately");
}

#[test]
fn test_lofty_tags_and_lrc_synced_lyrics_parser() {
    // 1. LRC parser: multi-timestamps, [offset:], millisecond variants, sorting
    let lrc = "\
[ar:AMEBA Artist]
[ti:Test Song]
[offset:+500]
[00:10.50][00:30.250]Chorus line
[00:05.00]Opening verse
[00:01.00]Intro line
";
    let cues = parse_lrc(lrc);
    assert_eq!(cues.len(), 4);
    assert!((cues[0].time_sec - 0.5).abs() < 1e-3);
    assert_eq!(cues[0].text, "Intro line");
    assert!((cues[1].time_sec - 4.5).abs() < 1e-3);
    assert_eq!(cues[1].text, "Opening verse");
    assert!((cues[2].time_sec - 10.0).abs() < 1e-3);
    assert_eq!(cues[2].text, "Chorus line");
    assert!((cues[3].time_sec - 29.75).abs() < 1e-3);
    assert_eq!(cues[3].text, "Chorus line");

    // 2. Lofty tag extraction + paired `.lrc` sidecar auto-detection
    let dir = tempfile::tempdir().expect("tempdir");
    let wav_path = dir.path().join("track.wav");
    let lrc_path = dir.path().join("track.lrc");
    let base_wav = build_pcm_wav_16bit_stereo(44_100, 440.0, 0.5, 0.5);
    std::fs::write(&wav_path, build_wav_with_info_tags(&base_wav)).expect("write tagged wav");
    std::fs::write(&lrc_path, "[00:00.50]First lyric\n[00:01.50]Second lyric\n")
        .expect("write sidecar lrc");

    let meta = read_audio_metadata(&wav_path);
    assert_eq!(meta.title.as_deref(), Some("Midnight Signal"));
    assert_eq!(meta.artist.as_deref(), Some("AMEBA Synth"));
    assert_eq!(meta.album.as_deref(), Some("Test Album"));
    assert_eq!(meta.sample_rate, 44_100);
    assert_eq!(meta.channels, 2);
    assert_eq!(meta.synced_lyrics.len(), 2);
    assert_eq!(meta.synced_lyrics[0].text, "First lyric");

    // Windows WinError 32 safety: immediate delete must succeed
    std::fs::remove_file(&wav_path).expect("delete wav immediately");
    std::fs::remove_file(&lrc_path).expect("delete lrc immediately");
}

#[test]
fn test_audio_state_1000_tabs_lru_cache_and_ffmpeg_discovery() {
    // 1. 1,000 audio TabMeta memory budget (< 1 MB)
    assert!(std::mem::size_of::<TabMeta>() <= 320);
    let tabs: Vec<TabMeta> = (0..1000u64)
        .map(|i| {
            TabMeta::new_audio(
                TabId(i),
                PathBuf::from(format!("D:/music/song_{i:04}.flac")),
                AudioFormat::Flac,
            )
        })
        .collect();
    assert!(tabs[0].is_audio());
    assert_eq!(tabs[0].container_kind, ContainerKind::Audio);
    let est_bytes = tabs.len() * (std::mem::size_of::<TabMeta>() + std::mem::size_of::<AudioTabState>());
    assert!(est_bytes < 1024 * 1024, "1000 audio tabs estimated {est_bytes} bytes");

    let mut st = AudioTabState::default();
    st.set_speed(9.0);
    st.set_volume(200.0);
    st.set_zoom(100.0);
    st.set_scroll_offset(5.0);
    st.set_audio_eq_band(0, 20.0);
    st.apply_audio_eq_preset(AudioEqPreset::BassBoost);
    st.view_mode = AudioViewMode::Split;
    st.channel_mode = AudioChannelMode::Mono;
    st.add_bookmark(12.0, "Bridge");
    st.clamp_all();
    assert_eq!(st.speed, 4.0);
    assert_eq!(st.volume, 150.0);
    assert_eq!(st.zoom, 64.0);
    assert_eq!(st.scroll_offset, 1.0);

    // 2. AudioAnalysisCache LRU eviction under byte budget
    let dummy = Arc::new(AudioAnalysis {
        sample_rate: 44_100,
        channels: 2,
        duration_sec: 1.0,
        left_peaks: vec![(0.0, 0.0); WAVEFORM_BUCKETS],
        right_peaks: vec![(0.0, 0.0); WAVEFORM_BUCKETS],
        mono_peaks: vec![(0.0, 0.0); WAVEFORM_BUCKETS],
        spectrogram: vec![0u8; SPECTROGRAM_SLICES * SPECTROGRAM_BINS],
        peak_dbfs: -6.0,
        rms_dbfs: -9.0,
        integrated_lufs: -10.0,
        dynamic_range_db: 3.0,
        clipped_samples: 0,
        used_ffmpeg_fallback: false,
    });
    let entry_bytes = dummy.byte_size();
    let mut cache = AudioAnalysisCache::new(entry_bytes * 2);
    cache.set_active_tab(Some(TabId(0)));
    cache.insert(TabId(0), Arc::clone(&dummy));
    cache.insert(TabId(1), Arc::clone(&dummy));
    cache.insert(TabId(2), Arc::clone(&dummy));
    assert!(cache.total_bytes() <= entry_bytes * 2);
    assert!(cache.contains(TabId(0)), "active audio tab must not be evicted");
    assert!(cache.contains(TabId(2)));
    assert!(!cache.contains(TabId(1)));

    // 3. Background AudioAnalysisScheduler delivers analysis + metadata
    let dir = tempfile::tempdir().expect("tempdir");
    let wav_path = dir.path().join("sched.wav");
    std::fs::write(&wav_path, build_pcm_wav_16bit_stereo(44_100, 880.0, 0.5, 0.3)).unwrap();
    let scheduler = AudioAnalysisScheduler::new();
    let req_id = scheduler.schedule(TabId(7), wav_path, None);
    let ev = scheduler.recv_event().expect("analysis event");
    assert_eq!(ev.tab_id, TabId(7));
    assert_eq!(ev.request_id, req_id);
    assert!(ev.metadata.is_some());
    assert!(ev.result.is_ok());

    // 4. `discover_ffmpeg_path_in` priority order
    let tmp = tempfile::tempdir().expect("tempdir");
    let exp_dir = tmp.path().join("exp");
    let deps_dir = tmp.path().join("deps");
    let dep_ver = deps_dir.join("ffmpeg").join("7.1").join("bin");
    let exe_dir = tmp.path().join("exe");
    let path_dir = tmp.path().join("sys");
    for d in [&exp_dir, &dep_ver, &exe_dir, &path_dir] {
        std::fs::create_dir_all(d).unwrap();
    }
    assert_eq!(
        discover_ffmpeg_path_in(None, Some(&deps_dir), Some(&exe_dir), Some(path_dir.as_os_str())),
        None
    );

    let sys_ff = path_dir.join("ffmpeg.exe");
    std::fs::write(&sys_ff, b"stub").unwrap();
    assert_eq!(
        discover_ffmpeg_path_in(None, Some(&deps_dir), Some(&exe_dir), Some(path_dir.as_os_str())),
        Some(sys_ff)
    );

    let exe_ff = exe_dir.join("ffmpeg").join("ffmpeg.exe");
    std::fs::create_dir_all(exe_ff.parent().unwrap()).unwrap();
    std::fs::write(&exe_ff, b"stub").unwrap();
    assert_eq!(
        discover_ffmpeg_path_in(None, Some(&deps_dir), Some(&exe_dir), Some(path_dir.as_os_str())),
        Some(exe_ff)
    );

    let dep_ff = dep_ver.join("ffmpeg.exe");
    std::fs::write(&dep_ff, b"stub").unwrap();
    let state = serde_json::json!({
        "schema_version": 1,
        "deps": { "ffmpeg": { "id": "ffmpeg", "active_version": "7.1" } }
    });
    std::fs::write(deps_dir.join("deps_state.json"), state.to_string()).unwrap();
    assert_eq!(
        discover_ffmpeg_path_in(None, Some(&deps_dir), Some(&exe_dir), Some(path_dir.as_os_str())),
        Some(dep_ff)
    );

    let exp_ff = exp_dir.join("ffmpeg.exe");
    std::fs::write(&exp_ff, b"stub").unwrap();
    assert_eq!(
        discover_ffmpeg_path_in(
            Some(&exp_dir),
            Some(&deps_dir),
            Some(&exe_dir),
            Some(path_dir.as_os_str())
        ),
        Some(exp_ff)
    );

    // Exotic audio without ffmpeg returns NeedsOptionalBackend("ffmpeg")
    let ape_path = tmp.path().join("track.ape");
    std::fs::write(&ape_path, b"MAC \x9E\x0F\x00\x00\x00\x00\x00\x00").unwrap();
    let cancel = AtomicBool::new(false);
    if viewer_core::discover_ffmpeg_path(None).is_none() {
        match analyze_audio_file(&ape_path, None, &cancel) {
            Err(ViewerError::NeedsOptionalBackend(b)) => assert_eq!(b, "ffmpeg"),
            other => panic!("expected NeedsOptionalBackend(ffmpeg), got {other:?}"),
        }
    }
}

#[test]
fn test_live_mpv_audio_vid_no_and_video_restore_when_installed() {
    let Some(dll) = discover_mpv_path(None) else {
        return;
    };
    let engine = MpvEngine::new(&dll, None).expect("init headless mpv");
    let audio_state = AudioTabState {
        paused: true,
        speed: 1.25,
        volume: 75.0,
        channel_mode: AudioChannelMode::Mono,
        loop_mode: VideoLoopMode::One,
        ..Default::default()
    };
    engine.apply_audio_state(&audio_state).expect("apply_audio_state");
    assert_eq!(engine.get_property_string("vid").as_deref(), Some("no"));
    assert_eq!(
        engine.get_property_string("audio-channels").as_deref(),
        Some("mono")
    );
    assert_eq!(engine.get_property_flag("pause"), Some(true));

    let mut snap = AudioTabState::default();
    engine.snapshot_audio_state(&mut snap);
    assert!(snap.paused);
    assert!((snap.speed - 1.25).abs() < 1e-3);
    assert!((snap.volume - 75.0).abs() < 1e-2);

    // Verify restoring vid=auto works cleanly for Audio -> Video transitions
    let tmp = tempfile::tempdir().expect("tempdir");
    let fake_video = tmp.path().join("dummy.mp4");
    std::fs::write(&fake_video, b"").unwrap();
    let _ = engine.load_file(&fake_video, &Default::default());
    assert_eq!(engine.get_property_string("vid").as_deref(), Some("auto"));
    assert_eq!(
        engine.get_property_string("audio-channels").as_deref(),
        Some("auto")
    );
    engine.stop_and_clear().expect("stop_and_clear");
}

#[test]
fn test_render_spectrogram_rgba_orientation_palette_and_slice() {
    let mut spec = vec![0u8; SPECTROGRAM_SLICES * SPECTROGRAM_BINS];
    // Column 0, highest bin (20 kHz) = 255 (brightest)
    spec[SPECTROGRAM_BINS - 1] = 255;
    // Column 10, lowest bin (20 Hz) = 128
    spec[10 * SPECTROGRAM_BINS] = 128;

    let analysis = AudioAnalysis {
        sample_rate: 44_100,
        channels: 2,
        duration_sec: 1.0,
        left_peaks: vec![(0.0, 0.0); WAVEFORM_BUCKETS],
        right_peaks: vec![(0.0, 0.0); WAVEFORM_BUCKETS],
        mono_peaks: vec![(0.0, 0.0); WAVEFORM_BUCKETS],
        spectrogram: spec,
        peak_dbfs: -6.0,
        rms_dbfs: -9.0,
        integrated_lufs: -10.0,
        dynamic_range_db: 3.0,
        clipped_samples: 0,
        used_ffmpeg_fallback: false,
    };

    let (w, h, rgba) = render_spectrogram_rgba(&analysis);
    assert_eq!(w, SPECTROGRAM_SLICES as u32);
    assert_eq!(h, SPECTROGRAM_BINS as u32);
    assert_eq!(rgba.len(), (w as usize) * (h as usize) * 4);

    // Top-left pixel (x=0, y=0) MUST correspond to highest frequency bin (20 kHz)
    let top_px = &rgba[0..4];
    assert_eq!(top_px, spectrogram_palette_rgba(255));
    assert_eq!(top_px[3], 255);

    // Bottom row at x=10 (y = h - 1) MUST correspond to lowest frequency bin (20 Hz)
    let bot_idx = (((h - 1) as usize) * (w as usize) + 10) * 4;
    assert_eq!(&rgba[bot_idx..bot_idx + 4], spectrogram_palette_rgba(128));

    // Unset pixel is palette(0)
    let zero_idx = 4; // x=1, y=0
    assert_eq!(&rgba[zero_idx..zero_idx + 4], spectrogram_palette_rgba(0));

    // Horizontal zoom slice [10..20)
    let (sw, sh, srgba) = slice_spectrogram_rgba(w, h, &rgba, 10, 20);
    assert_eq!(sw, 10);
    assert_eq!(sh, h);
    assert_eq!(srgba.len(), 10 * (h as usize) * 4);
    let sliced_bot = (((sh - 1) as usize) * (sw as usize)) * 4;
    assert_eq!(
        &srgba[sliced_bot..sliced_bot + 4],
        spectrogram_palette_rgba(128)
    );
}

#[test]
fn test_discover_ffmpeg_recursive_nested_and_ancestor_layouts() {
    let tmp = tempfile::tempdir().expect("tempdir");
    let deps_dir = tmp.path().join("deps");
    // Simulate nested release archive: <deps>/ffmpeg/7.1/ffmpeg-7.1-essentials_build/bin/ffmpeg.exe
    let nested_bin = deps_dir
        .join("ffmpeg")
        .join("7.1")
        .join("ffmpeg-7.1-essentials_build")
        .join("bin");
    std::fs::create_dir_all(&nested_bin).unwrap();
    let nested_ff = nested_bin.join("ffmpeg.exe");
    std::fs::write(&nested_ff, b"stub").unwrap();

    // 1. Subdirectory scan (without deps_state.json) finds nested binary
    assert_eq!(
        discover_ffmpeg_path_in(None, Some(&deps_dir), None, None),
        Some(nested_ff.clone())
    );

    // 2. Active version in deps_state.json also finds nested binary
    let state = serde_json::json!({
        "schema_version": 1,
        "deps": { "ffmpeg": { "id": "ffmpeg", "active_version": "7.1" } }
    });
    std::fs::write(deps_dir.join("deps_state.json"), state.to_string()).unwrap();
    assert_eq!(
        discover_ffmpeg_path_in(None, Some(&deps_dir), None, None),
        Some(nested_ff)
    );

    // 3. Ancestor repo layout: <repo>/ffmpeg/ffmpeg.exe discovered from <repo>/viewer-rs/target/release
    let repo_root = tmp.path().join("repo");
    let release_dir = repo_root.join("viewer-rs").join("target").join("release");
    let repo_ff_dir = repo_root.join("ffmpeg");
    std::fs::create_dir_all(&release_dir).unwrap();
    std::fs::create_dir_all(&repo_ff_dir).unwrap();
    let repo_ff = repo_ff_dir.join("ffmpeg.exe");
    std::fs::write(&repo_ff, b"stub").unwrap();
    assert_eq!(
        discover_ffmpeg_path_in(None, None, Some(&release_dir), None),
        Some(repo_ff)
    );
}

#[test]
fn test_tag_key_formatting_and_canonical_deduplication() {
    assert_eq!(format_tag_key("TrackTitle"), "Title");
    assert_eq!(format_tag_key("TrackArtist"), "Artist");
    assert_eq!(format_tag_key("AlbumTitle"), "Album");
    assert_eq!(format_tag_key("RecordingDate"), "Year");
    assert_eq!(format_tag_key("TrackNumber"), "Track");
    assert_eq!(format_tag_key("EncoderSoftware"), "Encoder");
    assert_eq!(format_tag_key("EncoderSettings"), "Encoder");
    assert_eq!(format_tag_key("Unknown(\"encoder\")"), "Encoder");
    assert_eq!(
        format_tag_key("Unknown(\"replaygain_track_gain\")"),
        "ReplayGain Track Gain"
    );
    assert_eq!(format_tag_key("Unknown(\"foo_bar\")"), "Foo Bar");
    assert_eq!(format_tag_key("Unknown(\"isrc_code\")"), "ISRC Code");

    let deduped = deduplicate_and_format_tags(vec![
        ("TrackTitle".into(), "Midnight".into()),
        ("Title".into(), "Midnight".into()),
        ("TrackArtist".into(), "AMEBA".into()),
        ("Artist".into(), "AMEBA".into()),
        ("AlbumTitle".into(), "LP1".into()),
        ("Album".into(), "LP1".into()),
        ("RecordingDate".into(), "2026".into()),
        ("Year".into(), "2026".into()),
        ("TrackNumber".into(), "3".into()),
        ("Track".into(), "3".into()),
        ("Genre".into(), "Synthwave".into()),
        ("genre".into(), "Electronic".into()),
        ("EncoderSoftware".into(), "Lavf60".into()),
        ("EncoderSettings".into(), "LAME 3.100".into()),
        ("Unknown(\"encoder\")".into(), "ffmpeg".into()),
        ("Unknown(\"custom_field\")".into(), "hello".into()),
    ]);

    let keys: Vec<&str> = deduped.iter().map(|(k, _)| k.as_str()).collect();
    assert_eq!(
        keys,
        vec![
            "Title",
            "Artist",
            "Album",
            "Year",
            "Track",
            "Genre",
            "Encoder",
            "Custom Field"
        ]
    );
    assert!(
        deduped.iter().all(|(k, _)| !k.contains("Unknown(")),
        "no raw Unknown(...) key may remain: {deduped:?}"
    );
}

#[test]
fn test_real_audio_qa_suite_exotic_formats_when_present() {
    let suite_root = Path::new(r"C:\Users\insta\Downloads\ggu_viewer_audio_test_suite");
    if !suite_root.is_dir() {
        return;
    }

    // Verify ancestor discovery from the release binary directory finds `D:\GGU_VDOD\ffmpeg\ffmpeg.exe`
    let release_dir = Path::new(r"D:\GGU_VDOD\viewer-rs\target\release");
    let discovered_ff = discover_ffmpeg_path_in(None, None, Some(release_dir), None);
    assert!(
        discovered_ff.is_some(),
        "expected discover_ffmpeg_path_in from release dir to find D:\\GGU_VDOD\\ffmpeg\\ffmpeg.exe"
    );
    let ff_path = discovered_ff.unwrap();

    let cancel = AtomicBool::new(false);
    let mut audio_files = Vec::new();
    for entry in std::fs::read_dir(suite_root).expect("read_dir").flatten() {
        let p = entry.path();
        if !p.is_file() {
            continue;
        }
        let ext = p
            .extension()
            .and_then(|e| e.to_str())
            .map(|s| s.to_ascii_lowercase())
            .unwrap_or_default();
        if matches!(ext.as_str(), "txt" | "lrc") {
            continue;
        }
        audio_files.push(p);
    }
    audio_files.sort();
    assert_eq!(audio_files.len(), 22, "expected 22 audio files in QA suite");

    let required_exotic = ["opus", "mka", "wma", "wv", "ac3", "dts", "caf"];
    let mut verified_exotic = Vec::new();
    let mut failures = Vec::new();

    for path in &audio_files {
        let name = path.file_name().unwrap().to_string_lossy().into_owned();
        let ext = path
            .extension()
            .and_then(|e| e.to_str())
            .unwrap_or("")
            .to_ascii_lowercase();
        let meta = read_audio_metadata(path);
        assert!(
            meta.extra_tags.iter().all(|(k, _)| !k.contains("Unknown(")),
            "raw Unknown(...) tag leaked in {name}: {:?}",
            meta.extra_tags
        );
        match analyze_audio_file(path, Some(&ff_path), &cancel) {
            Ok(analysis) => {
                assert_eq!(analysis.mono_peaks.len(), WAVEFORM_BUCKETS);
                assert_eq!(
                    analysis.spectrogram.len(),
                    SPECTROGRAM_SLICES * SPECTROGRAM_BINS
                );
                assert!(analysis.duration_sec > 0.0, "zero duration on {name}");
                assert!(analysis.peak_dbfs.is_finite() && analysis.integrated_lufs.is_finite());
                if required_exotic.contains(&ext.as_str()) {
                    verified_exotic.push(format!(
                        "{ext}({:.2}s, peak={:.1}dB, lufs={:.1}, ff={})",
                        analysis.duration_sec,
                        analysis.peak_dbfs,
                        analysis.integrated_lufs,
                        analysis.used_ffmpeg_fallback
                    ));
                }
            }
            Err(e) => failures.push(format!("{name}: {e}")),
        }
    }

    println!("AUDIO_QA_FFMPEG={}", ff_path.display());
    println!("AUDIO_QA_EXOTIC={}", verified_exotic.join(", "));
    assert!(
        failures.is_empty(),
        "Audio QA suite failures ({}/22 failed):\n{}",
        failures.len(),
        failures.join("\n")
    );
    assert_eq!(verified_exotic.len(), required_exotic.len());
}

#[test]
fn test_universal_audio_formats_sniffing_and_collisions() {
    // 1. Every registered extension in ALL_AUDIO_EXTENSIONS must classify cleanly as Audio
    for &ext in viewer_core::ALL_AUDIO_EXTENSIONS {
        let name = format!("track.{ext}");
        let res = sniff_bytes(&[0u8; 32], Some(Path::new(&name)));
        assert_eq!(
            res.container_kind,
            ContainerKind::Audio,
            "expected Audio for .{ext}, got {res:?}"
        );
        assert!(res.audio_format.is_some(), "missing audio_format for .{ext}");
        assert!(!res.extension_mismatch, "unexpected mismatch for .{ext}: {res:?}");
    }

    // 2. Deterministic magic-byte sniffing for new everyday, pro, game & tracker formats
    let w64_guid: Vec<u8> = vec![
        0x72, 0x69, 0x66, 0x66, 0x2E, 0x91, 0xCF, 0x11, 0xA5, 0xD6, 0x28, 0xDB, 0x04, 0xC1, 0x00,
        0x00,
    ];
    let cases: &[(&str, Vec<u8>, AudioFormat)] = &[
        ("studio.aif", b"FORM\x00\x00\x00\x20AIFFCOMM".to_vec(), AudioFormat::Aiff),
        ("book.m4b", b"\x00\x00\x00\x18ftypM4B \x00\x00\x00\x00isom".to_vec(), AudioFormat::M4a),
        ("ring.m4r", b"\x00\x00\x00\x18ftypM4R \x00\x00\x00\x00isom".to_vec(), AudioFormat::M4a),
        ("voice.spx", b"OggS\x00\x02\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x01\x01\x13Speex   ".to_vec(), AudioFormat::Spx),
        ("stream.weba", b"\x1A\x45\xDF\xA3\x9F\x42\x82\x84webm".to_vec(), AudioFormat::Weba),
        ("layer2.mp2", vec![0xFF, 0xFD, 0x90, 0x00], AudioFormat::Mp3),
        ("ddp.eac3", vec![0x0B, 0x77, 0x00, 0x00, 0x18, 0x80], AudioFormat::Eac3), // bsid = 16
        ("lossless.tta", b"TTA1\x01\x00\x02\x00".to_vec(), AudioFormat::Tta),
        ("sun.au", b".snd\x00\x00\x00\x18".to_vec(), AudioFormat::Au),
        ("sun.snd", b".snd\x00\x00\x00\x18".to_vec(), AudioFormat::Au),
        ("sb.voc", b"Creative Voice File\x1A\x1A\x00".to_vec(), AudioFormat::Voc),
        ("sfx.qoa", b"qoaf\x00\x00\x00\x10".to_vec(), AudioFormat::Qoa),
        ("wii.brstm", b"RSTM\xFE\xFF\x00\x00".to_vec(), AudioFormat::Brstm),
        ("wiiu.bfstm", b"FSTM\xFE\xFF\x00\x00".to_vec(), AudioFormat::Bfstm),
        ("sony.oma", b"ea3\x03\x00\x00\x00\x00".to_vec(), AudioFormat::Oma),
        ("tom.tak", b"tBaK\x00\x00\x00\x00".to_vec(), AudioFormat::Tak),
        ("short.shn", b"ajkg\x02\x00\x00\x00".to_vec(), AudioFormat::Shn),
        ("atmos.truehd", vec![0x00, 0x00, 0x00, 0x00, 0xF8, 0x72, 0x6F, 0xBA], AudioFormat::TrueHd),
        ("lossless.mlp", vec![0x00, 0x00, 0x00, 0x00, 0xF8, 0x72, 0x6F, 0xBB], AudioFormat::Mlp),
        ("big.w64", w64_guid, AudioFormat::W64),
        ("pipe.sox", b".SoX\x00\x00\x00\x00".to_vec(), AudioFormat::Sox),
        ("fmod.fsb", b"FSB5\x01\x00\x00\x00".to_vec(), AudioFormat::Fsb),
        ("xbox.xwma", b"RIFF\x24\x00\x00\x00XWMAfmt ".to_vec(), AudioFormat::Xwma),
        ("ps1.vag", b"VAGp\x00\x00\x00\x03".to_vec(), AudioFormat::Vag),
        ("ps3.xvag", b"XVAG\x00\x00\x00\x00".to_vec(), AudioFormat::Xvag),
        ("gc.ast", b"STRM\x00\x00\x00\x00".to_vec(), AudioFormat::Ast),
        ("open.mptm", b"IMPMTestModule\x00\x00".to_vec(), AudioFormat::Tracker),
        ("amiga.med", b"MMD0\x00\x00\x00\x00".to_vec(), AudioFormat::Tracker),
        ("multi.mtm", b"MTM\x10Test".to_vec(), AudioFormat::Tracker),
        ("far.far", b"FAR\xFETest".to_vec(), AudioFormat::Tracker),
        ("ultra.ult", b"MAS_UTrack_V001".to_vec(), AudioFormat::Tracker),
        ("okta.okt", b"OKTASONG".to_vec(), AudioFormat::Tracker),
        ("digi.dbm", b"DBM0\x00\x00\x00\x00".to_vec(), AudioFormat::Tracker),
        ("delus.dmf", b"DDMF\x00\x00\x00\x00".to_vec(), AudioFormat::Tracker),
        ("dsi.dsm", b"DSMF\x00\x00\x00\x00".to_vec(), AudioFormat::Tracker),
        ("dt.dtm", b"D.T.\x00\x00\x00\x00".to_vec(), AudioFormat::Tracker),
        ("pro.psm", b"PSM \x00\x00\x00\x00".to_vec(), AudioFormat::Tracker),
        ("poly.ptm", b"PTMF\x00\x00\x00\x00".to_vec(), AudioFormat::Tracker),
        ("packed.mo3", b"MO3\x05\x00\x00\x00\x00".to_vec(), AudioFormat::Tracker),
        ("comp.669", b"ifTestSong".to_vec(), AudioFormat::Tracker),
        ("pack.xpk", b"XPKF\x00\x00\x00\x00".to_vec(), AudioFormat::Tracker),
        ("mm.mmcmp", b"ziRCONia".to_vec(), AudioFormat::Tracker),
    ];

    for (name, bytes, expected) in cases {
        let res = sniff_bytes(bytes, Some(Path::new(name)));
        assert_eq!(res.container_kind, ContainerKind::Audio, "expected Audio for {name}");
        assert_eq!(res.audio_format, Some(*expected), "wrong AudioFormat for {name}");
        assert!(!res.extension_mismatch, "unexpected mismatch for {name}: {res:?}");
    }
}

#[test]
fn test_live_ffmpeg_synthetic_au_w64_eac3_mp2_when_installed() {
    let ff_path = discover_ffmpeg_path_in(
        None,
        None,
        Some(Path::new(r"D:\GGU_VDOD\viewer-rs\target\release")),
        None,
    )
    .or_else(|| viewer_core::discover_ffmpeg_path(None));
    let Some(ff_path) = ff_path else {
        return;
    };

    let dir = tempfile::tempdir().expect("tempdir");
    let cancel = AtomicBool::new(false);
    let specs: &[(&str, &[&str])] = &[
        ("tone.au", &["-acodec", "pcm_s16be"]),
        ("tone.w64", &["-acodec", "pcm_s16le"]),
        ("tone.eac3", &["-acodec", "eac3", "-b:a", "192k"]),
        ("tone.mp2", &["-acodec", "mp2", "-b:a", "192k"]),
    ];

    let mut summary = Vec::new();
    for (filename, codec_args) in specs {
        let out_path = dir.path().join(filename);
        let gen = std::process::Command::new(&ff_path)
            .args([
                "-v",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=1",
            ])
            .args(*codec_args)
            .arg(&out_path)
            .output()
            .expect("spawn ffmpeg to generate synthetic audio");
        assert!(
            gen.status.success(),
            "ffmpeg failed generating {filename}: {}",
            String::from_utf8_lossy(&gen.stderr)
        );
        let analysis = analyze_audio_file(&out_path, Some(&ff_path), &cancel)
            .unwrap_or_else(|e| panic!("analyze_audio_file failed for {filename}: {e}"));
        assert_eq!(analysis.mono_peaks.len(), WAVEFORM_BUCKETS);
        assert!(analysis.mono_peaks.iter().any(|(lo, hi)| hi - lo > 0.01));
        assert_eq!(
            analysis.spectrogram.len(),
            SPECTROGRAM_SLICES * SPECTROGRAM_BINS
        );
        assert!(analysis.spectrogram.iter().any(|&v| v > 10));
        assert!(analysis.duration_sec > 0.5, "short duration on {filename}");
        assert!(
            analysis.peak_dbfs.is_finite()
                && analysis.rms_dbfs.is_finite()
                && analysis.integrated_lufs.is_finite()
                && analysis.dynamic_range_db.is_finite(),
            "non-finite loudness on {filename}: {analysis:?}"
        );
        summary.push(format!(
            "{filename}({:.2}s, peak={:.1}dB, lufs={:.1}, ff={})",
            analysis.duration_sec,
            analysis.peak_dbfs,
            analysis.integrated_lufs,
            analysis.used_ffmpeg_fallback
        ));
    }
    println!("FFMPEG_SYNTH_OK={}", summary.join(", "));
}
