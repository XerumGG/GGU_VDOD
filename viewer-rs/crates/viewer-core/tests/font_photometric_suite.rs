use std::collections::HashSet;
use std::path::{Path, PathBuf};
use std::time::Instant;

use viewer_core::{
    extract_glyph_outline, kelvin_to_rgb, load_font_bytes, load_font_document,
    load_photometric_document, parse_bdf_font, parse_ies, parse_ldt, render_wall_wash_rgba,
    search_glyphs, sniff_bytes, sniff_file, ArchiveFormat, AudioFormat, ContainerKind,
    DataCodeFormat, DecodeOptions, DecodeScheduler, DecodedImageCache, DocumentFormat, FontFormat,
    FontScheduler, FontTabState, ImageFormat, Model3DFormat, PhotometricEvent,
    PhotometricFormat, PhotometricScheduler, PhotometricSymmetry, PhotometricTabState, TabId,
    TabMeta, VideoFormat, ViewerError, ALL_ARCHIVE_EXTENSIONS, ALL_AUDIO_EXTENSIONS,
    ALL_DATA_CODE_EXTENSIONS, ALL_DOCUMENT_EXTENSIONS, ALL_FONT_EXTENSIONS,
    ALL_MODEL3D_EXTENSIONS, ALL_PHOTOMETRIC_EXTENSIONS, ALL_VIDEO_EXTENSIONS,
    EXCLUDED_MEDIA_EXTENSIONS,
};

fn first_file_with_ext(dir: &Path, target_ext: &str) -> Option<PathBuf> {
    let entries = std::fs::read_dir(dir).ok()?;
    let mut matches: Vec<PathBuf> = entries
        .flatten()
        .map(|e| e.path())
        .filter(|p| {
            p.is_file()
                && p.extension()
                    .and_then(|s| s.to_str())
                    .is_some_and(|ext| ext.eq_ignore_ascii_case(target_ext))
        })
        .collect();
    matches.sort();
    matches.into_iter().next()
}

/// Wrap raw SFNT bytes in a valid uncompressed WOFF 1.0 container (for hermetic `wuff` testing).
fn wrap_sfnt_as_uncompressed_woff1(sfnt: &[u8]) -> Vec<u8> {
    assert!(sfnt.len() >= 12);
    let flavor = &sfnt[0..4];
    let num_tables = u16::from_be_bytes([sfnt[4], sfnt[5]]) as usize;
    assert!(sfnt.len() >= 12 + num_tables * 16);

    let header_len = 44usize;
    let dir_len = num_tables * 20;
    let mut data_offset = header_len + dir_len;
    // 4-byte align start of table data
    while data_offset % 4 != 0 {
        data_offset += 1;
    }

    let mut table_entries = Vec::with_capacity(num_tables);
    let mut payload = Vec::new();
    for i in 0..num_tables {
        let rec = 12 + i * 16;
        let tag = [sfnt[rec], sfnt[rec + 1], sfnt[rec + 2], sfnt[rec + 3]];
        let checksum = u32::from_be_bytes([sfnt[rec + 4], sfnt[rec + 5], sfnt[rec + 6], sfnt[rec + 7]]);
        let src_off = u32::from_be_bytes([sfnt[rec + 8], sfnt[rec + 9], sfnt[rec + 10], sfnt[rec + 11]]) as usize;
        let src_len = u32::from_be_bytes([sfnt[rec + 12], sfnt[rec + 13], sfnt[rec + 14], sfnt[rec + 15]]) as usize;
        assert!(src_off + src_len <= sfnt.len());

        let woff_off = data_offset + payload.len();
        payload.extend_from_slice(&sfnt[src_off..src_off + src_len]);
        while payload.len() % 4 != 0 {
            payload.push(0);
        }
        table_entries.push((tag, woff_off as u32, src_len as u32, src_len as u32, checksum));
    }

    let total_len = (data_offset + payload.len()) as u32;
    let mut out = Vec::with_capacity(total_len as usize);
    out.extend_from_slice(b"wOFF");
    out.extend_from_slice(flavor);
    out.extend_from_slice(&total_len.to_be_bytes());
    out.extend_from_slice(&(num_tables as u16).to_be_bytes());
    out.extend_from_slice(&0u16.to_be_bytes()); // reserved
    out.extend_from_slice(&(sfnt.len() as u32).to_be_bytes()); // totalSfntSize
    out.extend_from_slice(&1u16.to_be_bytes()); // majorVersion
    out.extend_from_slice(&0u16.to_be_bytes()); // minorVersion
    out.extend_from_slice(&0u32.to_be_bytes()); // metaOffset
    out.extend_from_slice(&0u32.to_be_bytes()); // metaLength
    out.extend_from_slice(&0u32.to_be_bytes()); // metaOrigLength
    out.extend_from_slice(&0u32.to_be_bytes()); // privOffset
    out.extend_from_slice(&0u32.to_be_bytes()); // privLength
    assert_eq!(out.len(), header_len);

    for (tag, off, comp_len, orig_len, checksum) in table_entries {
        out.extend_from_slice(&tag);
        out.extend_from_slice(&off.to_be_bytes());
        out.extend_from_slice(&comp_len.to_be_bytes());
        out.extend_from_slice(&orig_len.to_be_bytes());
        out.extend_from_slice(&checksum.to_be_bytes());
    }
    while out.len() < data_offset {
        out.push(0);
    }
    out.extend_from_slice(&payload);
    assert_eq!(out.len(), total_len as usize);
    out
}

fn build_synthetic_bdf() -> Vec<u8> {
    let bdf = "\
STARTFONT 2.1
FONT -AMEBA-PixelMono-Medium-R-Normal--8-80-75-75-M-60-ISO10646-1
SIZE 8 75 75
FONTBOUNDINGBOX 6 7 0 0
STARTPROPERTIES 6
FAMILY_NAME \"PixelMono\"
WEIGHT_NAME \"Medium\"
SPACING \"M\"
FONT_ASCENT 7
FONT_DESCENT 1
COPYRIGHT \"AMEBA Test\"
ENDPROPERTIES
CHARS 1
STARTCHAR A
ENCODING 65
SWIDTH 500 0
DWIDTH 7 0
BBX 6 7 0 0
BITMAP
30
48
84
84
FC
84
84
ENDCHAR
ENDFONT
";
    bdf.as_bytes().to_vec()
}

fn build_synthetic_ies_2002() -> String {
    "\
IESNA:LM-63-2002
[TEST] LAB-2027-001
[TESTLAB] AMEBA Photometrics
[MANUFAC] AMEBA Lighting
[LUMCAT] ST-100
[LUMINAIRE] Studio Downlight 20W
[LAMP] LED Array 3500K
TILT=NONE
1 2000 1.0 6 1 1 2 0.20 0.20 0.10
1.0 1.0 20.0
0 15 30 45 60 90
0
1000 800 500 200 100 0
"
    .to_string()
}

fn build_synthetic_ies_1986_tilt_include() -> String {
    "\
Legacy 1986 Fixture Line 1
[MANUFAC] Legacy Lamps
TILT=INCLUDE
1
2
0 90
1.0 0.8
1 1000 2.0 3 2 1 1 0.5 0.5 0.25
1.0 1.0 10.0
0 45 90
0 90
250 125 0
200 100 0
"
    .to_string()
}

fn build_synthetic_ldt_euro() -> String {
    // Standard EULUMDAT line layout with European decimal commas and Isym = 1 (axial).
    let mut lines: Vec<&str> = vec![
        "AMEBA Lighting GmbH", // 0: company/MANUFAC
        "1",                   // 1: Ityp
        "1",                   // 2: Isym (1 = axial, 1 C-plane stored)
        "1",                   // 3: Mc
        "0,0",                 // 4: Dc
        "5",                   // 5: Ng
        "22,5",                // 6: Dg
        "TEST-2027-LDT",       // 7: report no.
        "Studio Spot 12W",     // 8: luminaire name
        "SP-12",               // 9: luminaire no.
        "spot.ldt",            // 10: filename
        "2027-01-02",          // 11: date/user
        "200,0",               // 12: length mm
        "100,0",               // 13: width mm
        "80,0",                // 14: height mm
        "180,0",               // 15: luminous length
        "80,0",                // 16: luminous width
        "0,0",                 // 17
        "0,0",                 // 18
        "0,0",                 // 19
        "0,0",                 // 20
        "100,0",               // 21: DFF
        "100,0",               // 22: LORL
        "1,0",                 // 23: conversion factor
        "0,0",                 // 24: tilt
        "1",                   // 25: n_lamp_sets
        // Lamp set 1 (6 lines)
        "1",                   // 26: num_lamps
        "LED 3500K",           // 27: lamp type
        "1000,0",              // 28: total flux (lm)
        "3500K",               // 29: color
        "90",                  // 30: CRI
        "12,5",                // 31: watts
    ];
    // 10 direct ratios (32..41)
    lines.extend(std::iter::repeat_n("0,5", 10));
    // Mc = 1 horizontal angle
    lines.push("0,0");
    // Ng = 5 vertical angles
    lines.extend(["0,0", "15,0", "30,0", "60,0", "90,0"]);
    // 1 * 5 candela values (cd/klm * 1000/1000 = cd)
    lines.extend(["800,0", "600,0", "400,0", "80,0", "0,0"]);
    lines.join("\r\n")
}

#[test]
fn test_font_real_ttf_ttc_woff_woff2_outline_search_and_winerror32() {
    let win_fonts = Path::new(r"C:\Windows\Fonts");
    let tmp = tempfile::tempdir().expect("tempdir");

    // 1. Real system .ttf (prefer arial.ttf, fall back to any .ttf in C:\Windows\Fonts)
    let ttf_path = {
        let arial = win_fonts.join("arial.ttf");
        if arial.is_file() {
            Some(arial)
        } else {
            first_file_with_ext(win_fonts, "ttf")
        }
    };
    if let Some(ref p) = ttf_path {
        let sniff = sniff_file(p).expect("sniff ttf");
        assert_eq!(sniff.container_kind, ContainerKind::Font);
        assert_eq!(sniff.font_format, Some(FontFormat::Ttf));

        let t0 = Instant::now();
        let doc = load_font_document(p).expect("load system ttf");
        let load_ms = t0.elapsed().as_secs_f64() * 1000.0;
        let face = doc.active_face().expect("active face");
        assert_eq!(doc.format, FontFormat::Ttf);
        assert!(face.metrics.units_per_em > 0);
        assert!(face.metrics.glyph_count > 100);
        assert!(!face.metadata.family.is_empty());
        assert!(!face.tables.is_empty());

        // Glyph search by char, U+0041, 0041, and #gid
        let gid_a = doc.glyph_for_char(0, 'A').expect("glyph 'A'");
        for q in ["A", "U+0041", "0041", &format!("#{gid_a}")] {
            let hits = search_glyphs(&doc, 0, q);
            assert!(
                hits.iter().any(|&i| face.glyphs[i].glyph_id == gid_a),
                "query '{q}' failed to match 'A' (gid={gid_a}) in {}",
                p.display()
            );
        }

        // Vector outline extraction
        let t1 = Instant::now();
        let outline = extract_glyph_outline(&doc, 0, gid_a, 96.0, &[]).expect("outline 'A'");
        let out_us = t1.elapsed().as_secs_f64() * 1_000_000.0;
        assert!(!outline.commands.is_empty());
        assert!(outline.advance_width > 0.0 && outline.advance_width.is_finite());
        assert!(outline.bbox.is_some());

        // Synthetic WOFF1 round-trip wrapping real SFNT bytes
        let raw_ttf = std::fs::read(p).expect("read ttf");
        let woff1 = wrap_sfnt_as_uncompressed_woff1(&raw_ttf);
        assert_eq!(
            sniff_bytes(&woff1, Some(Path::new("synth.woff"))).font_format,
            Some(FontFormat::Woff)
        );
        let tw = Instant::now();
        let woff_doc = load_font_bytes(&woff1, FontFormat::Woff).expect("parse synthetic woff1");
        let woff_ms = tw.elapsed().as_secs_f64() * 1000.0;
        assert_eq!(
            woff_doc.active_face().unwrap().metrics.glyph_count,
            face.metrics.glyph_count
        );
        let w_gid_a = woff_doc.glyph_for_char(0, 'A').expect("woff 'A'");
        assert!(
            !extract_glyph_outline(&woff_doc, 0, w_gid_a, 64.0, &[])
                .expect("woff outline")
                .commands
                .is_empty()
        );

        // WinError 32: immediate delete after load_font_document
        let ephem_ttf = tmp.path().join("ephem.ttf");
        std::fs::write(&ephem_ttf, &raw_ttf).expect("write ephem ttf");
        let _ = load_font_document(&ephem_ttf).expect("load ephem ttf");
        std::fs::remove_file(&ephem_ttf).expect("WinError 32: delete .ttf immediately");

        println!(
            "BENCH_FONT_TTF file={} glyphs={} load_ms={load_ms:.2} outline_us={out_us:.1} synth_woff1_ms={woff_ms:.2}",
            p.file_name().unwrap().to_string_lossy(),
            face.metrics.glyph_count
        );
    } else {
        println!("SKIP_FONT_TTF: no .ttf in C:\\Windows\\Fonts");
    }

    // 2. Real .otf (if present in C:\Windows\Fonts)
    if let Some(otf_path) = first_file_with_ext(win_fonts, "otf") {
        let sniff = sniff_file(&otf_path).expect("sniff otf");
        assert_eq!(sniff.font_format, Some(FontFormat::Otf));
        let t0 = Instant::now();
        let doc = load_font_document(&otf_path).expect("load otf");
        let ms = t0.elapsed().as_secs_f64() * 1000.0;
        let gid = doc.glyph_for_char(0, 'A').unwrap_or(1);
        assert!(!extract_glyph_outline(&doc, 0, gid, 72.0, &[]).unwrap().commands.is_empty());
        println!(
            "BENCH_FONT_OTF file={} load_ms={ms:.2}",
            otf_path.file_name().unwrap().to_string_lossy()
        );
    } else {
        println!("SKIP_FONT_OTF: no .otf in C:\\Windows\\Fonts");
    }

    // 3. Real .ttc collection
    let ttc_path = {
        let cambria = win_fonts.join("cambria.ttc");
        if cambria.is_file() {
            Some(cambria)
        } else {
            first_file_with_ext(win_fonts, "ttc")
        }
    };
    if let Some(ref p) = ttc_path {
        let sniff = sniff_file(p).expect("sniff ttc");
        assert_eq!(sniff.container_kind, ContainerKind::Font);
        assert_eq!(sniff.font_format, Some(FontFormat::Ttc));

        let t0 = Instant::now();
        let doc = load_font_document(p).expect("load ttc");
        let ms = t0.elapsed().as_secs_f64() * 1000.0;
        assert!(doc.face_count >= 2, "expected >=2 faces in {}", p.display());
        assert_eq!(doc.face_names.len(), doc.face_count);

        let mut st = FontTabState::new(FontFormat::Ttc);
        st.doc = Some(std::sync::Arc::new(doc.clone()));
        st.set_active_face(1);
        assert_eq!(st.active_face_index, 1);
        let gid1 = doc.glyph_for_char(1, 'A').unwrap_or(1);
        assert!(!extract_glyph_outline(&doc, 1, gid1, 48.0, &[]).unwrap().commands.is_empty());
        println!(
            "BENCH_FONT_TTC file={} faces={} load_ms={ms:.2}",
            p.file_name().unwrap().to_string_lossy(),
            doc.face_count
        );
    } else {
        println!("SKIP_FONT_TTC: no .ttc in C:\\Windows\\Fonts");
    }

    // 4. Real .woff fixture in repo (if present)
    let repo_woff = Path::new(
        r"D:\GGU_VDOD\scripts\qa_output\converter\bootstrapped_fixtures\10_Font\sample.woff",
    );
    if repo_woff.is_file() {
        assert_eq!(
            sniff_file(repo_woff).expect("sniff repo woff").font_format,
            Some(FontFormat::Woff)
        );
        let t0 = Instant::now();
        let doc = load_font_document(repo_woff).expect("load repo woff");
        let ms = t0.elapsed().as_secs_f64() * 1000.0;
        let gid = doc.glyph_for_char(0, 'A').unwrap_or(1);
        assert!(!extract_glyph_outline(&doc, 0, gid, 48.0, &[]).unwrap().commands.is_empty());
        println!(
            "BENCH_FONT_WOFF_REAL file=sample.woff glyphs={} load_ms={ms:.2}",
            doc.active_face().unwrap().metrics.glyph_count
        );
    } else {
        println!("SKIP_FONT_WOFF_REAL: sample.woff absent");
    }

    // 5. Real variable .woff2 fixtures in repo (Inter / JetBrains Mono)
    let woff2_candidates = [
        r"D:\GGU_VDOD\ameba-studio-site\dist\assets\inter-latin-wght-normal-B-_oQOMI.woff2",
        r"D:\GGU_VDOD\ameba-studio-site\dist\assets\jetbrains-mono-latin-wght-normal-B9CIFXIH.woff2",
    ];
    let mut loaded_woff2 = 0usize;
    for raw_path in woff2_candidates {
        let p = Path::new(raw_path);
        if !p.is_file() {
            continue;
        }
        assert_eq!(
            sniff_file(p).expect("sniff woff2").font_format,
            Some(FontFormat::Woff2)
        );
        let t0 = Instant::now();
        let doc = load_font_document(p).expect("load real woff2");
        let ms = t0.elapsed().as_secs_f64() * 1000.0;
        let face = doc.active_face().expect("woff2 face");
        let gid = doc.glyph_for_char(0, 'A').expect("woff2 glyph 'A'");
        let out_thin = extract_glyph_outline(&doc, 0, gid, 64.0, &[(*b"wght", 400.0)])
            .expect("woff2 outline wght=400");
        assert!(!out_thin.commands.is_empty());
        if let Some(ax) = face.axes.iter().find(|a| a.tag == *b"wght") {
            let max_w = ax.max_value;
            let out_bold = extract_glyph_outline(&doc, 0, gid, 64.0, &[(*b"wght", max_w)])
                .expect("woff2 outline bold");
            assert_ne!(
                out_thin.commands, out_bold.commands,
                "variable font outline should respond to wght axis changes in {}",
                p.display()
            );
        }
        println!(
            "BENCH_FONT_WOFF2 file={} glyphs={} axes={} load_ms={ms:.2}",
            p.file_name().unwrap().to_string_lossy(),
            face.metrics.glyph_count,
            face.axes.len()
        );
        loaded_woff2 += 1;
    }
    if loaded_woff2 == 0 {
        println!("SKIP_FONT_WOFF2_REAL: no repo .woff2 fixtures present");
    }

    // Truncated/corrupt WOFF2 returns clean DecodeError (no panic)
    assert!(matches!(
        load_font_bytes(b"wOF2\x00\x01\x00\x00bad", FontFormat::Woff2),
        Err(ViewerError::DecodeError(_))
    ));
}

#[test]
fn test_font_bdf_bitmap_type1_sniff_pcf_error_and_scheduler() {
    // 1. Synthetic BDF bitmap font + WinError 32 delete-while-open
    let bdf_bytes = build_synthetic_bdf();
    let sniff = sniff_bytes(&bdf_bytes, Some(Path::new("pixel.bdf")));
    assert_eq!(sniff.container_kind, ContainerKind::Font);
    assert_eq!(sniff.font_format, Some(FontFormat::Bdf));

    let t0 = Instant::now();
    let doc = parse_bdf_font(&bdf_bytes).expect("parse bdf");
    let bdf_us = t0.elapsed().as_secs_f64() * 1_000_000.0;
    let face = doc.active_face().expect("bdf face");
    assert_eq!(doc.format, FontFormat::Bdf);
    assert_eq!(face.metadata.family, "PixelMono");
    assert_eq!(face.metadata.subfamily, "Medium");
    assert!(face.metrics.is_monospace);
    let gid_a = doc.glyph_for_char(0, 'A').expect("bdf 'A'");
    let bm = doc.bdf_bitmap(0, gid_a).expect("bdf bitmap");
    assert_eq!((bm.width, bm.height), (6, 7));
    assert!(bm.is_set(2, 0)); // row 0 = 0x30 = 0011_0000
    assert!(!bm.is_set(0, 0));

    let outline = extract_glyph_outline(&doc, 0, gid_a, 32.0, &[]).expect("bdf outline");
    assert!(!outline.commands.is_empty());
    for q in ["A", "U+0041", "0041", "#0"] {
        assert!(!search_glyphs(&doc, 0, q).is_empty(), "BDF search failed for '{q}'");
    }

    let tmp = tempfile::tempdir().expect("tempdir");
    let bdf_path = tmp.path().join("pixel.bdf");
    std::fs::write(&bdf_path, &bdf_bytes).expect("write bdf");
    let sched = FontScheduler::new();
    sched.schedule_load(TabId(501), 1, bdf_path.clone());
    let mut got_event = false;
    let deadline = Instant::now() + std::time::Duration::from_secs(5);
    while Instant::now() < deadline && !got_event {
        for ev in sched.drain_events() {
            if ev.tab_id == TabId(501) && ev.revision == 1 {
                assert_eq!(ev.result.expect("scheduler bdf").format, FontFormat::Bdf);
                got_event = true;
            }
        }
        if !got_event {
            std::thread::sleep(std::time::Duration::from_millis(5));
        }
    }
    assert!(got_event, "expected FontEvent::Loaded");
    std::fs::remove_file(&bdf_path).expect("WinError 32: delete .bdf immediately");

    // 2. Type 1 PFA/PFB magic sniffing (NOT Document::Ps/Eps) + panic-free truncated parse
    for (name, bytes, expected_fmt) in [
        ("font.pfa", b"%!PS-AdobeFont-1.0\n".as_slice(), FontFormat::Pfa),
        ("t1.pfa", b"%!FontType1-1.0\n".as_slice(), FontFormat::Pfa),
        (
            "font.pfb",
            &[0x80, 0x01, 0x06, 0x00, 0x00, 0x00, b'%', b'!', b'P', b'S'][..],
            FontFormat::Pfb,
        ),
    ] {
        let r = sniff_bytes(bytes, Some(Path::new(name)));
        assert_eq!(r.container_kind, ContainerKind::Font, "{name}");
        assert_eq!(r.font_format, Some(expected_fmt), "{name}");
        assert_eq!(r.document_format, None, "{name}");
        assert_eq!(r.format, ImageFormat::Unknown, "{name}");
        assert!(load_font_bytes(bytes, expected_fmt).is_err(), "truncated {name} must err cleanly");
    }

    // 3. PCF magic sniffing + panic-free truncated/empty handling
    let pcf_empty = b"\x01fcp\x00\x00\x00\x00";
    let r_pcf = sniff_bytes(pcf_empty, Some(Path::new("tiny.pcf")));
    assert_eq!(r_pcf.container_kind, ContainerKind::Font);
    assert_eq!(r_pcf.font_format, Some(FontFormat::Pcf));
    let empty_pcf_doc = load_font_bytes(pcf_empty, FontFormat::Pcf).expect("empty PCF must not panic");
    assert_eq!(empty_pcf_doc.format, FontFormat::Pcf);
    assert_eq!(empty_pcf_doc.active_face().unwrap().glyphs.len(), 0);
    // Truncated header & truncated table directory must return Err cleanly
    assert!(load_font_bytes(b"\x01fcp", FontFormat::Pcf).is_err());
    assert!(load_font_bytes(b"\x01fcp\x01\x00\x00\x00", FontFormat::Pcf).is_err());

    // 4. TabMeta isolation: DecodeScheduler skips Font tabs
    let font_tab = TabMeta::new_font(TabId(502), PathBuf::from("a.ttf"), FontFormat::Ttf);
    assert!(font_tab.is_font());
    assert!(font_tab.font_state().is_some());
    let img_sched = DecodeScheduler::new();
    let img_cache = DecodedImageCache::new(1024 * 1024);
    img_sched.schedule_window(&[font_tab], 0, &img_cache, DecodeOptions::default());
    assert!(img_sched.drain_events().is_empty());

    println!("BENCH_FONT_BDF parse_us={bdf_us:.1}");
}

#[test]
fn test_photometric_ies_2002_legacy_1986_tilt_ldt_euro_and_winerror32() {
    let tmp = tempfile::tempdir().expect("tempdir");

    // 1. IESNA:LM-63-2002
    let ies_text = build_synthetic_ies_2002();
    let r_ies = sniff_bytes(ies_text.as_bytes(), Some(Path::new("spot.ies")));
    assert_eq!(r_ies.container_kind, ContainerKind::Photometric);
    assert_eq!(r_ies.photometric_format, Some(PhotometricFormat::Ies));

    let t0 = Instant::now();
    let ies = parse_ies(&ies_text).expect("parse IES 2002");
    let ies_us = t0.elapsed().as_secs_f64() * 1_000_000.0;
    assert_eq!(ies.format, PhotometricFormat::Ies);
    assert_eq!(ies.standard, "IESNA:LM-63-2002");
    assert_eq!(ies.symmetry, PhotometricSymmetry::Axial);
    assert!((ies.peak_candela - 1000.0).abs() < 1e-3);
    assert!((ies.beam_angle_deg - 60.0).abs() < 1.1, "beam={}", ies.beam_angle_deg);
    assert!((ies.field_angle_deg - 120.0).abs() < 1.1, "field={}", ies.field_angle_deg);
    assert!((ies.sample_candela(7.5, 45.0) - 900.0).abs() < 1e-2);
    assert!(ies.total_lumens > 0.0);
    assert!(ies.efficacy_lm_per_w.is_some());
    assert_eq!(ies.metadata.get("MANUFAC").map(String::as_str), Some("AMEBA Lighting"));
    assert_eq!(ies.metadata.get("LUMCAT").map(String::as_str), Some("ST-100"));
    assert_eq!(ies.polar_curve(0.0, 72).len(), 73);

    // Wall-wash RGBA rendering + CCT warmth sanity
    let tw = Instant::now();
    let wash = render_wall_wash_rgba(&ies, 64, 64, 1.2, 2.6, 0.0, 3500.0);
    let wash_ms = tw.elapsed().as_secs_f64() * 1000.0;
    assert_eq!(wash.len(), 64 * 64 * 4);
    assert!(wash.as_chunks::<4>().0.iter().any(|px| px[0] > 20 || px[1] > 20 || px[2] > 20));
    assert!(wash.as_chunks::<4>().0.iter().all(|px| px[3] == 255));

    let warm = kelvin_to_rgb(2700.0);
    let cool = kelvin_to_rgb(6500.0);
    assert!(warm[0] > warm[2], "2700K must be warmer (R > B)");
    assert!(cool[2] > warm[2], "6500K must contain more blue than 2700K");

    // 2. Legacy 1986 IES with TILT=INCLUDE
    let ies_1986_text = build_synthetic_ies_1986_tilt_include();
    let r_86 = sniff_bytes(ies_1986_text.as_bytes(), Some(Path::new("legacy.ies")));
    assert_eq!(r_86.container_kind, ContainerKind::Photometric);
    assert_eq!(r_86.photometric_format, Some(PhotometricFormat::Ies));
    let ies_86 = parse_ies(&ies_1986_text).expect("parse legacy IES 1986 TILT=INCLUDE");
    assert_eq!(ies_86.symmetry, PhotometricSymmetry::Quadrant);
    assert!((ies_86.peak_candela - 500.0).abs() < 1e-3); // 250 * candela_mult 2.0
    assert!((ies_86.sample_candela(0.0, 270.0) - 400.0).abs() < 1e-2); // quadrant mirrors 270° -> 90°

    // 3. EULUMDAT .ldt with European decimal commas
    let ldt_text = build_synthetic_ldt_euro();
    let r_ldt = sniff_bytes(ldt_text.as_bytes(), Some(Path::new("spot.ldt")));
    assert_eq!(r_ldt.container_kind, ContainerKind::Photometric);
    assert_eq!(r_ldt.photometric_format, Some(PhotometricFormat::Ldt));

    let t_ldt = Instant::now();
    let ldt = parse_ldt(&ldt_text).expect("parse LDT with European commas");
    let ldt_us = t_ldt.elapsed().as_secs_f64() * 1_000_000.0;
    assert_eq!(ldt.format, PhotometricFormat::Ldt);
    assert_eq!(ldt.symmetry, PhotometricSymmetry::Axial);
    assert!((ldt.peak_candela - 800.0).abs() < 1e-2);
    assert!((ldt.beam_angle_deg - 60.0).abs() < 1.1, "ldt beam={}", ldt.beam_angle_deg);
    assert!((ldt.field_angle_deg - 120.0).abs() < 1.1, "ldt field={}", ldt.field_angle_deg);
    assert!((ldt.input_watts - 12.5).abs() < 1e-3);
    assert!((ldt.luminaire_dims_m[0] - 0.1).abs() < 1e-3);
    assert!((ldt.luminaire_dims_m[1] - 0.2).abs() < 1e-3);
    assert!((ldt.luminaire_dims_m[2] - 0.08).abs() < 1e-3);
    assert_eq!(
        ldt.metadata.get("MANUFAC").map(String::as_str),
        Some("AMEBA Lighting GmbH")
    );
    let ldt_wash = render_wall_wash_rgba(&ldt, 32, 32, 1.0, 2.4, 0.0, 4000.0);
    assert!(ldt_wash.as_chunks::<4>().0.iter().any(|px| px[0] > 15));

    // 4. WinError 32 delete-while-open on disk + PhotometricScheduler end-to-end
    let ies_path = tmp.path().join("spot.ies");
    let ldt_path = tmp.path().join("spot.ldt");
    std::fs::write(&ies_path, &ies_text).expect("write ies");
    std::fs::write(&ldt_path, &ldt_text).expect("write ldt");
    assert_eq!(load_photometric_document(&ies_path).unwrap().format, PhotometricFormat::Ies);
    assert_eq!(load_photometric_document(&ldt_path).unwrap().format, PhotometricFormat::Ldt);

    let sched = PhotometricScheduler::new();
    sched.schedule_load(TabId(601), 1, ies_path.clone());
    let mut loaded = None;
    let deadline = Instant::now() + std::time::Duration::from_secs(5);
    while Instant::now() < deadline && loaded.is_none() {
        for ev in sched.drain_events() {
            if let PhotometricEvent::Loaded {
                tab_id: TabId(601),
                result,
                ..
            } = ev
            {
                loaded = Some(result.expect("scheduler ies load"));
            }
        }
        if loaded.is_none() {
            std::thread::sleep(std::time::Duration::from_millis(5));
        }
    }
    let doc_arc = loaded.expect("expected PhotometricEvent::Loaded");
    sched.schedule_wall_wash(TabId(601), 1, doc_arc, 32, 32, 1.2, 2.6, 0.0, 3500.0);
    let mut wash_ok = false;
    let deadline2 = Instant::now() + std::time::Duration::from_secs(5);
    while Instant::now() < deadline2 && !wash_ok {
        for ev in sched.drain_events() {
            if let PhotometricEvent::WallWashReady {
                tab_id: TabId(601),
                width: 32,
                height: 32,
                rgba,
                ..
            } = ev
            {
                assert_eq!(rgba.len(), 32 * 32 * 4);
                wash_ok = true;
            }
        }
        if !wash_ok {
            std::thread::sleep(std::time::Duration::from_millis(5));
        }
    }
    assert!(wash_ok, "expected PhotometricEvent::WallWashReady");

    std::fs::remove_file(&ies_path).expect("WinError 32: delete .ies immediately");
    std::fs::remove_file(&ldt_path).expect("WinError 32: delete .ldt immediately");

    // 5. TabMeta isolation: DecodeScheduler skips Photometric tabs
    let photo_tab = TabMeta::new_photometric(TabId(602), PathBuf::from("spot.ies"), PhotometricFormat::Ies);
    assert!(photo_tab.is_photometric());
    assert!(photo_tab.photometric_state().is_some());
    let mut st = PhotometricTabState::new(PhotometricFormat::Ies);
    st.doc = Some(std::sync::Arc::new(ies));
    assert!(st.doc.is_some());
    let img_sched = DecodeScheduler::new();
    let img_cache = DecodedImageCache::new(1024 * 1024);
    img_sched.schedule_window(&[photo_tab], 0, &img_cache, DecodeOptions::default());
    assert!(img_sched.drain_events().is_empty());

    println!("BENCH_PHOTOMETRIC ies_us={ies_us:.1} ldt_us={ldt_us:.1} wall_wash_64x64_ms={wash_ms:.2}");
}

#[test]
fn test_nine_container_overlap_audit_and_excluded_16() {
    assert_eq!(ALL_FONT_EXTENSIONS.len(), 10);
    assert_eq!(ALL_PHOTOMETRIC_EXTENSIONS.len(), 2);
    assert_eq!(EXCLUDED_MEDIA_EXTENSIONS.len(), 16);

    let vid: HashSet<&str> = ALL_VIDEO_EXTENSIONS.iter().copied().collect();
    let aud: HashSet<&str> = ALL_AUDIO_EXTENSIONS.iter().copied().collect();
    let doc: HashSet<&str> = ALL_DOCUMENT_EXTENSIONS.iter().copied().collect();
    let dc: HashSet<&str> = ALL_DATA_CODE_EXTENSIONS.iter().copied().collect();
    let m3d: HashSet<&str> = ALL_MODEL3D_EXTENSIONS.iter().copied().collect();
    let arc: HashSet<&str> = ALL_ARCHIVE_EXTENSIONS.iter().copied().collect();
    let fnt: HashSet<&str> = ALL_FONT_EXTENSIONS.iter().copied().collect();
    let pho: HashSet<&str> = ALL_PHOTOMETRIC_EXTENSIONS.iter().copied().collect();
    let excl: HashSet<&str> = EXCLUDED_MEDIA_EXTENSIONS.iter().copied().collect();

    assert!(!excl.contains("pfa") && !excl.contains("pfb"));
    assert!(fnt.contains("pfa") && fnt.contains("pfb"));

    let lists: [(&str, &[&str], &HashSet<&str>); 8] = [
        ("Video", ALL_VIDEO_EXTENSIONS, &vid),
        ("Audio", ALL_AUDIO_EXTENSIONS, &aud),
        ("Document", ALL_DOCUMENT_EXTENSIONS, &doc),
        ("DataCode", ALL_DATA_CODE_EXTENSIONS, &dc),
        ("Model3D", ALL_MODEL3D_EXTENSIONS, &m3d),
        ("Archive", ALL_ARCHIVE_EXTENSIONS, &arc),
        ("Font", ALL_FONT_EXTENSIONS, &fnt),
        ("Photometric", ALL_PHOTOMETRIC_EXTENSIONS, &pho),
    ];

    for (name, slice, set) in lists {
        assert_eq!(slice.len(), set.len(), "duplicate in {name}");
        assert!(set.is_disjoint(&excl), "{name} overlaps EXCLUDED_MEDIA_EXTENSIONS");
    }

    // Only intentional dual-gated `ts` (Video/DataCode) and `xml` (Image/DataCode) may overlap
    let allowed: HashSet<&str> = ["ts", "xml"].into_iter().collect();
    for i in 0..lists.len() {
        for j in (i + 1)..lists.len() {
            for ext in lists[i].2.intersection(lists[j].2) {
                assert!(
                    allowed.contains(ext),
                    "unexpected overlap '{ext}' between {} and {}",
                    lists[i].0,
                    lists[j].0
                );
            }
        }
    }

    // Verify Font & Photometric never collide with Image sniff or other container `from_extension`
    for &ext in ALL_FONT_EXTENSIONS {
        assert!(FontFormat::from_extension(ext).is_some());
        assert!(VideoFormat::from_extension(ext).is_none());
        assert!(AudioFormat::from_extension(ext).is_none());
        assert!(DocumentFormat::from_extension(ext).is_none());
        assert!(DataCodeFormat::from_extension(ext).is_none());
        assert!(Model3DFormat::from_extension(ext).is_none());
        assert!(ArchiveFormat::from_extension(ext).is_none());
        assert!(PhotometricFormat::from_extension(ext).is_none());
        let r = sniff_bytes(&[], Some(Path::new(&format!("probe.{ext}"))));
        assert_eq!(r.format, ImageFormat::Unknown, "Font/Image overlap: {ext}");
    }
    for &ext in ALL_PHOTOMETRIC_EXTENSIONS {
        assert!(PhotometricFormat::from_extension(ext).is_some());
        assert!(VideoFormat::from_extension(ext).is_none());
        assert!(AudioFormat::from_extension(ext).is_none());
        assert!(DocumentFormat::from_extension(ext).is_none());
        assert!(DataCodeFormat::from_extension(ext).is_none());
        assert!(Model3DFormat::from_extension(ext).is_none());
        assert!(ArchiveFormat::from_extension(ext).is_none());
        assert!(FontFormat::from_extension(ext).is_none());
        let r = sniff_bytes(&[], Some(Path::new(&format!("probe.{ext}"))));
        assert_eq!(r.format, ImageFormat::Unknown, "Photometric/Image overlap: {ext}");
    }

    // Verify all 16 excluded extensions stay rejected across all 9 containers
    for &ext in EXCLUDED_MEDIA_EXTENSIONS {
        let r = sniff_bytes(b"opaque\x00\x01", Some(Path::new(&format!("bad.{ext}"))));
        assert_eq!(r.format, ImageFormat::Unknown, "Excluded leaked Image: {ext}");
        assert_eq!(r.video_format, None, "Excluded leaked Video: {ext}");
        assert_eq!(r.audio_format, None, "Excluded leaked Audio: {ext}");
        assert_eq!(r.document_format, None, "Excluded leaked Document: {ext}");
        assert_eq!(r.data_code_format, None, "Excluded leaked DataCode: {ext}");
        assert_eq!(r.model3d_format, None, "Excluded leaked Model3D: {ext}");
        assert_eq!(r.archive_format, None, "Excluded leaked Archive: {ext}");
        assert_eq!(r.font_format, None, "Excluded leaked Font: {ext}");
        assert_eq!(r.photometric_format, None, "Excluded leaked Photometric: {ext}");
    }

    let mut union_8: HashSet<&str> = HashSet::new();
    for (_, _, set) in lists {
        union_8.extend(set.iter().copied());
    }
    println!(
        "NINE_CONTAINER_AUDIT_OK video={} audio={} doc={} data_code={} model3d={} archive={} font={} photometric={} unique_union_8={} excluded={}",
        vid.len(),
        aud.len(),
        doc.len(),
        dc.len(),
        m3d.len(),
        arc.len(),
        fnt.len(),
        pho.len(),
        union_8.len(),
        excl.len()
    );
}
