use std::path::{Path, PathBuf};

use viewer_core::{
    build_audio_eq_lavfi_filter, default_mpv_vo_attempts, discover_mpv_path,
    discover_mpv_path_in, sniff_bytes, AudioEqPreset, ContainerKind, DeinterlaceMode, ImageFormat,
    MpvEngine, TabId, TabMeta, VideoAspectMode, VideoEqState, VideoFormat, VideoLoopMode,
    VideoTabState, ViewerError, AUDIO_EQ_FREQUENCIES,
};

#[test]
fn test_video_magic_byte_sniffing_and_no_image_isobmff_collision() {
    // 1. ISO-BMFF Video containers
    let mp4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00isommp42";
    let res = sniff_bytes(mp4, Some(Path::new("clip.mp4")));
    assert_eq!(res.container_kind, ContainerKind::Video);
    assert_eq!(res.video_format, Some(VideoFormat::Mp4));
    assert_eq!(res.mime, "video/mp4");
    assert!(!res.extension_mismatch);

    let m4v = b"\x00\x00\x00\x18ftypM4V \x00\x00\x00\x00M4V mp42";
    let res = sniff_bytes(m4v, Some(Path::new("movie.m4v")));
    assert_eq!(res.container_kind, ContainerKind::Video);
    assert_eq!(res.video_format, Some(VideoFormat::M4v));
    assert!(!res.extension_mismatch);

    let mov = b"\x00\x00\x00\x14ftypqt  \x00\x00\x02\x00qt  ";
    let res = sniff_bytes(mov, Some(Path::new("camera.mov")));
    assert_eq!(res.container_kind, ContainerKind::Video);
    assert_eq!(res.video_format, Some(VideoFormat::Mov));
    assert!(!res.extension_mismatch);

    let three_gp = b"\x00\x00\x00\x14ftyp3gp5\x00\x00\x02\x003gp5";
    let res = sniff_bytes(three_gp, Some(Path::new("phone.3gp")));
    assert_eq!(res.container_kind, ContainerKind::Video);
    assert_eq!(res.video_format, Some(VideoFormat::ThreeGp));
    assert!(!res.extension_mismatch);

    // 2. Verify ISO-BMFF Image containers STILL sniff strictly as ContainerKind::Image!
    let avif = b"\x00\x00\x00\x18ftypavif\x00\x00\x00\x00mif1avif";
    let r_avif = sniff_bytes(avif, Some(Path::new("photo.avif")));
    assert_eq!(r_avif.container_kind, ContainerKind::Image);
    assert_eq!(r_avif.format, ImageFormat::Avif);
    assert_eq!(r_avif.video_format, None);

    let heic = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic";
    let r_heic = sniff_bytes(heic, Some(Path::new("photo.heic")));
    assert_eq!(r_heic.container_kind, ContainerKind::Image);
    assert_eq!(r_heic.format, ImageFormat::Heic);
    assert_eq!(r_heic.video_format, None);

    let cr3 = b"\x00\x00\x00\x18ftypcrx \x00\x00\x00\x01crx isom";
    let r_cr3 = sniff_bytes(cr3, Some(Path::new("raw.cr3")));
    assert_eq!(r_cr3.container_kind, ContainerKind::Image);
    assert_eq!(r_cr3.format, ImageFormat::Cr3);
    assert_eq!(r_cr3.video_format, None);

    // 3. EBML: Matroska (.mkv) vs WebM (.webm)
    let mut mkv = vec![0x1A, 0x45, 0xDF, 0xA3, 0x9F, 0x42, 0x82, 0x88];
    mkv.extend_from_slice(b"matroska");
    let r_mkv = sniff_bytes(&mkv, Some(Path::new("film.mkv")));
    assert_eq!(r_mkv.container_kind, ContainerKind::Video);
    assert_eq!(r_mkv.video_format, Some(VideoFormat::Mkv));
    assert!(!r_mkv.extension_mismatch);

    // Extension mismatch on video: MKV bytes named .mp4
    let r_mismatch = sniff_bytes(&mkv, Some(Path::new("disguised.mp4")));
    assert_eq!(r_mismatch.container_kind, ContainerKind::Video);
    assert_eq!(r_mismatch.video_format, Some(VideoFormat::Mkv));
    assert!(r_mismatch.extension_mismatch);

    let mut webm = vec![0x1A, 0x45, 0xDF, 0xA3, 0x9F, 0x42, 0x82, 0x84];
    webm.extend_from_slice(b"webm");
    let r_webm = sniff_bytes(&webm, Some(Path::new("stream.webm")));
    assert_eq!(r_webm.container_kind, ContainerKind::Video);
    assert_eq!(r_webm.video_format, Some(VideoFormat::Webm));

    // 4. RIFF AVI
    let avi = b"RIFF\x24\x00\x00\x00AVI LIST";
    let r_avi = sniff_bytes(avi, Some(Path::new("clip.avi")));
    assert_eq!(r_avi.container_kind, ContainerKind::Video);
    assert_eq!(r_avi.video_format, Some(VideoFormat::Avi));

    // 5. ASF / WMV GUID
    let asf_guid: [u8; 16] = [
        0x30, 0x26, 0xB2, 0x75, 0x8E, 0x66, 0xCF, 0x11, 0xA6, 0xD9, 0x00, 0xAA, 0x00, 0x62, 0xCE,
        0x6C,
    ];
    let r_wmv = sniff_bytes(&asf_guid, Some(Path::new("clip.wmv")));
    assert_eq!(r_wmv.container_kind, ContainerKind::Video);
    assert_eq!(r_wmv.video_format, Some(VideoFormat::Wmv));
    let r_asf = sniff_bytes(&asf_guid, Some(Path::new("clip.asf")));
    assert_eq!(r_asf.video_format, Some(VideoFormat::Asf));

    // 6. FLV
    let flv = [0x46, 0x4C, 0x56, 0x01, 0x05, 0x00, 0x00, 0x00, 0x09];
    let r_flv = sniff_bytes(&flv, Some(Path::new("flash.flv")));
    assert_eq!(r_flv.container_kind, ContainerKind::Video);
    assert_eq!(r_flv.video_format, Some(VideoFormat::Flv));

    // 7. MPEG-TS (0x47 at 0, 188, 376) and M2TS (0x47 at 4, 196, 388)
    let mut ts = vec![0u8; 400];
    ts[0] = 0x47;
    ts[188] = 0x47;
    ts[376] = 0x47;
    let r_ts = sniff_bytes(&ts, Some(Path::new("broadcast.ts")));
    assert_eq!(r_ts.container_kind, ContainerKind::Video);
    assert_eq!(r_ts.video_format, Some(VideoFormat::Ts));

    let mut m2ts = vec![0u8; 400];
    m2ts[4] = 0x47;
    m2ts[196] = 0x47;
    m2ts[388] = 0x47;
    let r_m2ts = sniff_bytes(&m2ts, Some(Path::new("bluray.m2ts")));
    assert_eq!(r_m2ts.container_kind, ContainerKind::Video);
    assert_eq!(r_m2ts.video_format, Some(VideoFormat::M2ts));
    let r_mts = sniff_bytes(&m2ts, Some(Path::new("avchd.mts")));
    assert_eq!(r_mts.video_format, Some(VideoFormat::M2ts));
    assert!(!r_mts.extension_mismatch);

    // 8. MPEG-PS / VOB
    let mpeg_ps = [0x00, 0x00, 0x01, 0xBA, 0x44, 0x00, 0x04, 0x00];
    let r_mpg = sniff_bytes(&mpeg_ps, Some(Path::new("clip.mpg")));
    assert_eq!(r_mpg.video_format, Some(VideoFormat::Mpeg));
    let r_vob = sniff_bytes(&mpeg_ps, Some(Path::new("VTS_01_1.vob")));
    assert_eq!(r_vob.video_format, Some(VideoFormat::Vob));

    // 9. Ogg Theora (.ogv)
    let mut ogv = b"OggS\x00\x02\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00".to_vec();
    ogv.extend_from_slice(b"\x80theora\x03\x02\x01");
    let r_ogv = sniff_bytes(&ogv, Some(Path::new("clip.ogv")));
    assert_eq!(r_ogv.container_kind, ContainerKind::Video);
    assert_eq!(r_ogv.video_format, Some(VideoFormat::Ogv));

    // 10. MXF SMPTE partition pack
    let mxf = [
        0x06, 0x0E, 0x2B, 0x34, 0x02, 0x05, 0x01, 0x01, 0x0D, 0x01, 0x02, 0x01, 0x01, 0x02, 0x04,
        0x00,
    ];
    let r_mxf = sniff_bytes(&mxf, Some(Path::new("master.mxf")));
    assert_eq!(r_mxf.container_kind, ContainerKind::Video);
    assert_eq!(r_mxf.video_format, Some(VideoFormat::Mxf));

    // 11. RMVB (".RMF")
    let rmvb = b".RMF\x00\x00\x00\x12\x00\x00";
    let r_rmvb = sniff_bytes(rmvb, Some(Path::new("legacy.rmvb")));
    assert_eq!(r_rmvb.container_kind, ContainerKind::Video);
    assert_eq!(r_rmvb.video_format, Some(VideoFormat::Rmvb));

    // 12. Y4M ("YUV4MPEG2 ")
    let y4m = b"YUV4MPEG2 W320 H240 F30:1 Ip A1:1\nFRAME\n";
    let r_y4m = sniff_bytes(y4m, Some(Path::new("raw.y4m")));
    assert_eq!(r_y4m.container_kind, ContainerKind::Video);
    assert_eq!(r_y4m.video_format, Some(VideoFormat::Y4m));
}

#[test]
fn test_video_tab_state_clamping_persistence_and_500_tabs_memory_budget() {
    // Verify VideoTabState and TabMeta remain ultra-lightweight for 500+ tabs (< 1 MB total)
    let tab_meta_size = std::mem::size_of::<TabMeta>();
    let video_state_size = std::mem::size_of::<VideoTabState>();
    assert!(
        tab_meta_size <= 320,
        "TabMeta must stay <= 320 bytes, got {tab_meta_size}"
    );
    assert!(
        video_state_size <= 320,
        "VideoTabState must stay <= 320 bytes, got {video_state_size}"
    );

    let tabs: Vec<TabMeta> = (0..600u64)
        .map(|i| {
            TabMeta::new_video(
                TabId(i),
                PathBuf::from(format!("D:/videos/clip_{i:04}.mkv")),
                VideoFormat::Mkv,
            )
        })
        .collect();
    assert_eq!(tabs.len(), 600);
    assert!(tabs[0].is_video());
    assert_eq!(tabs[0].container_kind, ContainerKind::Video);
    let approx_ram_bytes = tabs.len() * (tab_meta_size + video_state_size);
    assert!(
        approx_ram_bytes < 1024 * 1024,
        "600 video tabs must use < 1 MB RAM, estimated {approx_ram_bytes} bytes"
    );

    // Clamping & persistence round-trip
    let mut st = VideoTabState {
        position_sec: -15.0,
        duration_sec: 120.5,
        paused: true,
        speed: 9.5,
        volume: 250.0,
        muted: false,
        loop_mode: VideoLoopMode::Ab,
        ab_a: Some(10.0),
        ab_b: Some(30.0),
        audio_track: Some(2),
        sub_track: Some(1),
        external_subs: vec![PathBuf::from("sub.srt")],
        aspect_override: VideoAspectMode::Ratio21x9,
        deinterlace: DeinterlaceMode::On,
        rotate_deg: 270,
        flip_h: true,
        flip_v: false,
        video_zoom: 12.0,
        eq: VideoEqState {
            brightness: 200,
            contrast: -200,
            saturation: 50,
            gamma: 10,
            hue: -150,
        },
        audio_delay_ms: 99_999,
        sub_delay_ms: -99_999,
        sub_scale: 5.0,
        audio_eq_bands: [20.0, -20.0, 3.5, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        pitch_correction: false,
        bookmarks: Vec::new(),
    };
    st.add_bookmark(42.0, "Drop");
    st.add_bookmark(12.5, "Intro");
    st.clamp_all();

    assert_eq!(st.position_sec, 0.0);
    assert_eq!(st.speed, 4.0);
    assert_eq!(st.volume, 150.0);
    assert_eq!(st.video_zoom, 4.0);
    assert_eq!(st.eq.brightness, 100);
    assert_eq!(st.eq.contrast, -100);
    assert_eq!(st.eq.hue, -100);
    assert_eq!(st.audio_delay_ms, 5000);
    assert_eq!(st.sub_delay_ms, -10_000);
    assert_eq!(st.sub_scale, 2.0);
    assert_eq!(st.audio_eq_bands[0], 12.0);
    assert_eq!(st.audio_eq_bands[1], -12.0);
    // Bookmarks sorted chronologically
    assert_eq!(st.bookmarks[0].1, "Intro");
    assert_eq!(st.bookmarks[1].1, "Drop");

    let json = serde_json::to_string(&st).expect("serialize VideoTabState");
    let roundtrip: VideoTabState = serde_json::from_str(&json).expect("deserialize VideoTabState");
    assert_eq!(roundtrip, st);
}

#[test]
fn test_audio_eq_presets_and_lavfi_filter_builder() {
    assert_eq!(AUDIO_EQ_FREQUENCIES.len(), 10);

    // Flat preset produces empty string (zero-overhead bypass)
    assert_eq!(build_audio_eq_lavfi_filter(&AudioEqPreset::Flat.bands()), "");

    // All non-flat presets produce valid mpv `lavfi=[equalizer=...]` filters
    for preset in [
        AudioEqPreset::BassBoost,
        AudioEqPreset::Vocal,
        AudioEqPreset::Cinema,
        AudioEqPreset::Headphones,
        AudioEqPreset::Rock,
    ] {
        let bands = preset.bands();
        for &b in &bands {
            assert!((-12.0..=12.0).contains(&b));
        }
        let filter = build_audio_eq_lavfi_filter(&bands);
        assert!(
            filter.starts_with("lavfi=[") && filter.ends_with(']'),
            "invalid lavfi filter for {preset:?}: {filter}"
        );
        assert!(filter.contains("equalizer=f="));
        assert!(filter.contains(":t=q:w=1.41:g="));
    }

    // Single band exact formatting
    let mut single = [0.0f32; 10];
    single[5] = 4.5; // 1000 Hz
    assert_eq!(
        build_audio_eq_lavfi_filter(&single),
        "lavfi=[equalizer=f=1000:t=q:w=1.41:g=4.50]"
    );
}

#[test]
fn test_discover_mpv_path_in_priority_order_and_missing_backend_error() {
    let tmp = tempfile::tempdir().expect("tempdir");
    let explicit_dir = tmp.path().join("explicit");
    let deps_dir = tmp.path().join("deps");
    let v1_dir = deps_dir.join("libmpv").join("2026.01.01");
    let v2_dir = deps_dir.join("libmpv").join("2026.06.01").join("bin");
    let exe_dir = tmp.path().join("exe");
    let sys_dir = tmp.path().join("sys");

    for d in [&explicit_dir, &v1_dir, &v2_dir, &exe_dir, &sys_dir] {
        std::fs::create_dir_all(d).unwrap();
    }

    // Missing everywhere -> None, and MpvEngine::new returns NeedsOptionalBackend("libmpv")
    assert_eq!(
        discover_mpv_path_in(None, Some(&deps_dir), Some(&exe_dir), Some(sys_dir.as_os_str())),
        None
    );
    match MpvEngine::new(&tmp.path().join("nonexistent_libmpv-2.dll"), None) {
        Err(ViewerError::NeedsOptionalBackend(b)) => assert_eq!(b, "libmpv"),
        Ok(_) => panic!("expected NeedsOptionalBackend(libmpv), got Ok"),
        Err(other) => panic!("expected NeedsOptionalBackend(libmpv), got {other:?}"),
    }

    // 4. PATH fallback
    let sys_dll = sys_dir.join("libmpv-2.dll");
    std::fs::write(&sys_dll, b"stub").unwrap();
    assert_eq!(
        discover_mpv_path_in(None, Some(&deps_dir), Some(&exe_dir), Some(sys_dir.as_os_str())),
        Some(sys_dll)
    );

    // 3. Executable directory beats PATH
    let exe_dll = exe_dir.join("libmpv-2.dll");
    std::fs::write(&exe_dll, b"stub").unwrap();
    assert_eq!(
        discover_mpv_path_in(None, Some(&deps_dir), Some(&exe_dir), Some(sys_dir.as_os_str())),
        Some(exe_dll)
    );

    // 2. deps/libmpv/ subfolder beats exe_dir; deps_state.json active_version picks exact version
    let v1_dll = v1_dir.join("libmpv-2.dll");
    let v2_dll = v2_dir.join("libmpv-2.dll");
    std::fs::write(&v1_dll, b"stub").unwrap();
    std::fs::write(&v2_dll, b"stub").unwrap();
    let state_json = serde_json::json!({
        "schema_version": 1,
        "deps": {
            "libmpv": {
                "id": "libmpv",
                "active_version": "2026.01.01"
            }
        }
    });
    std::fs::write(deps_dir.join("deps_state.json"), state_json.to_string()).unwrap();
    assert_eq!(
        discover_mpv_path_in(None, Some(&deps_dir), Some(&exe_dir), Some(sys_dir.as_os_str())),
        Some(v1_dll)
    );

    // 1. Explicit override (directory or file) beats everything
    let exp_dll = explicit_dir.join("libmpv-2.dll");
    std::fs::write(&exp_dll, b"stub").unwrap();
    assert_eq!(
        discover_mpv_path_in(
            Some(&explicit_dir),
            Some(&deps_dir),
            Some(&exe_dir),
            Some(sys_dir.as_os_str())
        ),
        Some(exp_dll.clone())
    );
    assert_eq!(
        discover_mpv_path_in(
            Some(&exp_dll),
            Some(&deps_dir),
            Some(&exe_dir),
            Some(sys_dir.as_os_str())
        ),
        Some(exp_dll)
    );
}

#[test]
fn test_mpv_renderer_defaults_use_gpu_d3d11_for_wid_and_null_headless() {
    assert_eq!(
        default_mpv_vo_attempts(Some(0x0012_3456)),
        &[("gpu", Some("d3d11")), ("gpu", None)]
    );
    assert_eq!(default_mpv_vo_attempts(None), &[("null", None)]);
}

#[test]
fn test_live_libmpv_headless_smoke_when_installed() {
    let Some(dll) = discover_mpv_path(None) else {
        // libmpv-2.dll not yet installed on this host; dynamic discovery/missing-backend tests above still cover it.
        return;
    };

    let engine = MpvEngine::new(&dll, None).expect("initialize headless libmpv engine");
    assert_eq!(engine.get_property_string("vo").as_deref(), Some("null"));
    assert_eq!(
        engine.get_property_string("hwdec").as_deref(),
        Some("auto-safe")
    );
    if let Some(ver) = engine.api_version() {
        assert!(ver > 0, "expected valid mpv client API version");
    }

    // Exercise core property get/set + EQ + geometry + loop + clean shutdown
    engine.set_paused(true).expect("set_paused");
    assert_eq!(engine.get_property_flag("pause"), Some(true));

    engine.set_speed(1.5).expect("set_speed");
    let spd = engine.get_property_f64("speed").expect("get speed");
    assert!((spd - 1.5).abs() < 1e-3);

    engine.set_volume(80.0).expect("set_volume");
    let vol = engine.get_property_f64("volume").expect("get volume");
    assert!((vol - 80.0).abs() < 1e-2);

    engine
        .set_loop_mode(VideoLoopMode::One, None, None)
        .expect("set_loop_mode");
    engine
        .set_video_eq(&VideoEqState {
            brightness: 5,
            contrast: 10,
            saturation: -5,
            gamma: 0,
            hue: 0,
        })
        .expect("set_video_eq");
    engine.set_geometry(90, true, false, 1.5).expect("set_geometry");
    engine
        .set_audio_eq(&AudioEqPreset::BassBoost.bands())
        .expect("set_audio_eq");
    engine.set_audio_eq(&AudioEqPreset::Flat.bands()).expect("clear audio_eq");

    let mut snap = VideoTabState::default();
    engine.snapshot_state(&mut snap);
    assert!(snap.paused);
    assert!((snap.speed - 1.5).abs() < 1e-3);

    let _info = engine.poll_media_info();
    let _events = engine.drain_events();
    engine.stop_and_clear().expect("stop_and_clear");
    drop(engine);
}

#[test]
fn test_universal_video_formats_sniffing_and_ts_guard() {
    // 1. Every registered extension in ALL_VIDEO_EXTENSIONS (except `.ts`, which requires sync bytes)
    //    must classify cleanly as ContainerKind::Video without extension mismatch.
    for &ext in viewer_core::ALL_VIDEO_EXTENSIONS {
        if ext == "ts" {
            continue;
        }
        let name = format!("clip.{ext}");
        let res = sniff_bytes(&[0u8; 32], Some(Path::new(&name)));
        assert_eq!(
            res.container_kind,
            ContainerKind::Video,
            "expected Video for .{ext}, got {res:?}"
        );
        assert!(res.video_format.is_some(), "missing video_format for .{ext}");
        assert!(!res.extension_mismatch, "unexpected mismatch for .{ext}: {res:?}");
    }

    // 2. Deterministic magic-byte sniffing for new broadcast, DVR, raw, cinema & game video formats
    let wtv_guid: Vec<u8> = vec![
        0xB7, 0xD8, 0x00, 0x20, 0x37, 0x49, 0xDA, 0x11, 0xA6, 0x4E, 0x00, 0x07, 0xE9, 0x5E, 0xAD,
        0x8D,
    ];
    let cases: &[(&str, Vec<u8>, VideoFormat)] = &[
        ("phone.3g2", b"\x00\x00\x00\x14ftyp3g2a\x00\x00\x02\x003g2a".to_vec(), VideoFormat::ThreeGp),
        ("flash.f4v", b"\x00\x00\x00\x14ftypf4v \x00\x00\x02\x00isom".to_vec(), VideoFormat::F4v),
        ("mj2.mj2", b"\x00\x00\x00\x14ftypmjp2\x00\x00\x00\x00mjp2".to_vec(), VideoFormat::Mj2),
        ("dvr.wtv", wtv_guid, VideoFormat::Wtv),
        ("dv.dv", vec![0x1F, 0x07, 0x00, 0x00, 0x00, 0x00], VideoFormat::Dv),
        ("raw.h264", vec![0x00, 0x00, 0x00, 0x01, 0x67, 0x42, 0x00, 0x1E], VideoFormat::RawBitstream),
        ("raw.h265", vec![0x00, 0x00, 0x00, 0x01, 0x40, 0x01, 0x0C, 0x01], VideoFormat::RawBitstream),
        ("raw.hevc", vec![0x00, 0x00, 0x01, 0x40, 0x01, 0x0C, 0x01, 0xFF], VideoFormat::RawBitstream),
        ("cam.mjpg", vec![0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10], VideoFormat::RawBitstream),
        ("vp9.ivf", b"DKIF\x00\x00\x20\x00VP90".to_vec(), VideoFormat::Ivf),
        ("intro.bik", b"BIKi\x00\x01\x00\x00".to_vec(), VideoFormat::Bink),
        ("intro.bk2", b"KB2j\x00\x01\x00\x00".to_vec(), VideoFormat::Bink),
        ("game.smk", b"SMK2\x00\x01\x00\x00".to_vec(), VideoFormat::Smacker),
        ("cine.r3d", b"\x00\x00\x01\x00RED1\x00\x00".to_vec(), VideoFormat::R3d),
        ("anim.swf", b"CWS\x09\x00\x01\x00\x00".to_vec(), VideoFormat::Swf),
        ("quake.roq", vec![0x84, 0x10, 0xFF, 0xFF, 0xFF, 0xFF, 0x1E, 0x00], VideoFormat::Roq),
        ("open.nut", b"nut/multimedia container\0\x01".to_vec(), VideoFormat::Nut),
        ("null.nsv", b"NSVf\x00\x00\x00\x00".to_vec(), VideoFormat::Nsv),
        ("myth.nuv", b"MythTVVideo\0\x00".to_vec(), VideoFormat::Nuv),
        ("smpte.gxf", vec![0x00, 0x00, 0x00, 0x00, 0x01, 0xBC, 0x00, 0x00], VideoFormat::Gxf),
        ("cri.usm", b"CRID\x00\x00\x00\x20".to_vec(), VideoFormat::Usm),
        ("gc.thp", b"THP\0\x00\x01\x00\x00".to_vec(), VideoFormat::Thp),
        ("astro.ser", b"LUCAM-RECORDER\x00".to_vec(), VideoFormat::Ser),
        ("real.rm", b".RMF\x00\x00\x00\x12".to_vec(), VideoFormat::Rmvb),
        ("cctv.dav", b"DHAV\xF0\x00\x00\x00".to_vec(), VideoFormat::Dav),
        ("flic.fli", vec![0x00, 0x01, 0x00, 0x00, 0x11, 0xAF, 0x02, 0x00], VideoFormat::Flic),
        ("flic.flc", vec![0x00, 0x01, 0x00, 0x00, 0x12, 0xAF, 0x02, 0x00], VideoFormat::Flic),
    ];

    for (name, bytes, expected) in cases {
        let res = sniff_bytes(bytes, Some(Path::new(name)));
        assert_eq!(res.container_kind, ContainerKind::Video, "expected Video for {name}");
        assert_eq!(res.video_format, Some(*expected), "wrong VideoFormat for {name}");
        assert!(!res.extension_mismatch, "unexpected mismatch for {name}: {res:?}");
    }

    // 3. CRITICAL `.ts` collision guard: TypeScript `.ts` routes to DataCode (NOT Video),
    //    and MPEG-TS `.ts` with repeating 0x47 sync bytes routes to VideoFormat::Ts!
    let dir = tempfile::tempdir().expect("tempdir");
    let ts_src = dir.path().join("app.ts");
    std::fs::write(&ts_src, b"export const answer: number = 42;\n").expect("write app.ts");
    assert!(!viewer_core::is_mpeg_ts_bytes(b"export const answer: number = 42;\n"));
    let src_sniff = sniff_bytes(b"export const answer: number = 42;\n", Some(&ts_src));
    assert_eq!(src_sniff.container_kind, ContainerKind::DataCode);
    assert_eq!(
        src_sniff.data_code_format,
        Some(viewer_core::DataCodeFormat::Code(viewer_core::CodeLang::TypeScript))
    );
    assert_eq!(src_sniff.video_format, None);
    assert_eq!(src_sniff.format, ImageFormat::Unknown);
    let disk_src_sniff = viewer_core::sniff_file(&ts_src).expect("sniff TypeScript .ts");
    assert_eq!(disk_src_sniff.container_kind, ContainerKind::DataCode);
    assert_eq!(disk_src_sniff.video_format, None);
    match viewer_core::decode_file(&ts_src, &viewer_core::DecodeOptions::default()) {
        Err(ViewerError::UnsupportedFormat(_)) => {}
        other => panic!("decode_file must reject TypeScript app.ts, got {other:?}"),
    }

    // Short text starting with ASCII 'G' (0x47) must NOT trigger MPEG-TS detection!
    let g_src = dir.path().join("global.ts");
    std::fs::write(&g_src, b"GlobalConfig = { debug: true };\n").expect("write global.ts");
    assert!(!viewer_core::is_mpeg_ts_bytes(b"GlobalConfig = { debug: true };\n"));
    let g_sniff = viewer_core::sniff_file(&g_src).expect("sniff global.ts as DataCode");
    assert_eq!(g_sniff.container_kind, ContainerKind::DataCode);
    assert_eq!(g_sniff.video_format, None);

    // Valid MPEG-TS with repeating 0x47 sync bytes at 0, 188, 376 MUST classify as VideoFormat::Ts!
    let ts_vid = dir.path().join("stream.ts");
    let mut ts_bytes = vec![0u8; 400];
    ts_bytes[0] = 0x47;
    ts_bytes[188] = 0x47;
    ts_bytes[376] = 0x47;
    std::fs::write(&ts_vid, &ts_bytes).expect("write stream.ts");
    assert!(viewer_core::is_mpeg_ts_bytes(&ts_bytes));
    let vid_sniff = viewer_core::sniff_file(&ts_vid).expect("sniff valid MPEG-TS");
    assert_eq!(vid_sniff.container_kind, ContainerKind::Video);
    assert_eq!(vid_sniff.video_format, Some(VideoFormat::Ts));
}
