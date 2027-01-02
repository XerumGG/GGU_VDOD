use std::collections::HashSet;
use std::io::{Cursor, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::AtomicBool;
use std::sync::Arc;

use viewer_core::{
    discover_ddjvu_path_in, discover_gs_path_in, discover_mutool_path, discover_mutool_path_in,
    discover_pdfium_path, discover_pdfium_path_in, extract_page_stext, list_cbz_image_entries,
    natural_cmp, office_plain_text, parse_office_document, parse_pam_frames, probe_cbz_document,
    probe_mupdf_document, render_cbz_page, render_mupdf_page, render_mupdf_pages_batch,
    search_mupdf_document, search_office_document, sniff_bytes, sniff_file, ContainerKind,
    DecodeOptions, DecodeScheduler, DecodedImageCache, DocPageKey, DocumentEvent, DocumentFormat,
    DocumentPageCache, DocumentScheduler, DocumentTabState, ImageFormat, OfficeBlock, PdfiumWorker,
    RenderedDocPage, TabId, TabMeta, ViewerError, ALL_AUDIO_EXTENSIONS, ALL_DOCUMENT_EXTENSIONS,
    ALL_VIDEO_EXTENSIONS, EXCLUDED_MEDIA_EXTENSIONS,
};

fn make_rgba_png(width: u32, height: u32, rgba: &[u8]) -> Vec<u8> {
    let mut out = Vec::new();
    let mut enc = png::Encoder::new(&mut out, width, height);
    enc.set_color(png::ColorType::Rgba);
    enc.set_depth(png::BitDepth::Eight);
    let mut writer = enc.write_header().expect("png header");
    writer.write_image_data(rgba).expect("png data");
    drop(writer);
    out
}

fn make_zip(entries: &[(&str, &[u8])]) -> Vec<u8> {
    let mut buf = Cursor::new(Vec::new());
    {
        let mut zw = zip::ZipWriter::new(&mut buf);
        let opts = zip::write::SimpleFileOptions::default()
            .compression_method(zip::CompressionMethod::Stored);
        for (name, data) in entries {
            zw.start_file(*name, opts).expect("start_file");
            zw.write_all(data).expect("write_all");
        }
        zw.finish().expect("finish zip");
    }
    buf.into_inner()
}

/// Build a valid 2-page PDF 1.4 with real Helvetica text streams on page 1 and page 2.
fn build_minimal_two_page_pdf() -> Vec<u8> {
    let stream1 = b"BT /F1 18 Tf 72 720 Td (Hello MuPDF World) Tj ET";
    let stream2 = b"BT /F1 18 Tf 72 520 Td (Second Page Signal) Tj ET";

    let mut pdf = Vec::new();
    let mut offsets: Vec<usize> = vec![0]; // object 0
    pdf.extend_from_slice(b"%PDF-1.4\n");

    let push_obj = |dst: &mut Vec<u8>, offs: &mut Vec<usize>, id: usize, body: &[u8]| {
        offs.push(dst.len());
        dst.extend_from_slice(format!("{id} 0 obj\n").as_bytes());
        dst.extend_from_slice(body);
        dst.extend_from_slice(b"\nendobj\n");
    };

    push_obj(
        &mut pdf,
        &mut offsets,
        1,
        b"<< /Type /Catalog /Pages 2 0 R >>",
    );
    push_obj(
        &mut pdf,
        &mut offsets,
        2,
        b"<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>",
    );
    push_obj(
        &mut pdf,
        &mut offsets,
        3,
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 7 0 R >> >> /Contents 5 0 R >>",
    );
    push_obj(
        &mut pdf,
        &mut offsets,
        4,
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 400 600] /Resources << /Font << /F1 7 0 R >> >> /Contents 6 0 R >>",
    );
    let obj5 = format!(
        "<< /Length {} >>\nstream\n{}\nendstream",
        stream1.len(),
        std::str::from_utf8(stream1).unwrap()
    );
    push_obj(&mut pdf, &mut offsets, 5, obj5.as_bytes());
    let obj6 = format!(
        "<< /Length {} >>\nstream\n{}\nendstream",
        stream2.len(),
        std::str::from_utf8(stream2).unwrap()
    );
    push_obj(&mut pdf, &mut offsets, 6, obj6.as_bytes());
    push_obj(
        &mut pdf,
        &mut offsets,
        7,
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    );
    push_obj(
        &mut pdf,
        &mut offsets,
        8,
        b"<< /Title (AMEBA Test PDF) /Author (GGU Suite) >>",
    );

    let xref_pos = pdf.len();
    pdf.extend_from_slice(format!("xref\n0 {}\n", offsets.len()).as_bytes());
    pdf.extend_from_slice(b"0000000000 65535 f \n");
    for &off in &offsets[1..] {
        pdf.extend_from_slice(format!("{off:010} 00000 n \n").as_bytes());
    }
    pdf.extend_from_slice(
        format!(
            "trailer\n<< /Size {} /Root 1 0 R /Info 8 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n",
            offsets.len()
        )
        .as_bytes(),
    );
    pdf
}

#[test]
fn test_document_magic_byte_and_zip_sniffing_zero_collisions() {
    // 1. Canonical extension counts & zero cross-container collisions
    assert_eq!(ALL_DOCUMENT_EXTENSIONS.len(), 15);
    assert_eq!(EXCLUDED_MEDIA_EXTENSIONS.len(), 16);

    let doc_set: HashSet<&str> = ALL_DOCUMENT_EXTENSIONS.iter().copied().collect();
    let vid_set: HashSet<&str> = ALL_VIDEO_EXTENSIONS.iter().copied().collect();
    let aud_set: HashSet<&str> = ALL_AUDIO_EXTENSIONS.iter().copied().collect();
    let excl_set: HashSet<&str> = EXCLUDED_MEDIA_EXTENSIONS.iter().copied().collect();

    assert!(doc_set.is_disjoint(&vid_set), "Document/Video overlap");
    assert!(doc_set.is_disjoint(&aud_set), "Document/Audio overlap");
    assert!(doc_set.is_disjoint(&excl_set), "Document/Excluded overlap");

    for &ext in ALL_DOCUMENT_EXTENSIONS {
        assert!(
            DocumentFormat::from_extension(ext).is_some(),
            "missing DocumentFormat::from_extension for .{ext}"
        );
    }

    // 2. Deterministic magic-byte & ZIP-entry sniffing for all 15 extensions
    let mut mobi = vec![0u8; 80];
    mobi[60..68].copy_from_slice(b"BOOKMOBI");

    let epub_zip = make_zip(&[
        ("mimetype", b"application/epub+zip"),
        ("META-INF/container.xml", b"<container/>"),
    ]);
    let odt_zip = make_zip(&[
        ("mimetype", b"application/vnd.oasis.opendocument.text"),
        ("content.xml", b"<office:document-content/>"),
    ]);
    let docx_zip = make_zip(&[("word/document.xml", b"<w:document/>")]);
    let pptx_zip = make_zip(&[("ppt/presentation.xml", b"<p:presentation/>")]);
    let xps_zip = make_zip(&[("FixedDocumentSequence.fdseq", b"<FixedDocumentSequence/>")]);
    let oxps_zip = make_zip(&[("FixedDocSeq.fdseq", b"<FixedDocumentSequence/>")]);
    let sample_png = make_rgba_png(2, 2, &[255, 0, 0, 255].repeat(4));
    let cbz_zip = make_zip(&[("page1.png", &sample_png)]);

    let cases: &[(&str, Vec<u8>, DocumentFormat)] = &[
        ("doc.pdf", b"%PDF-1.7\n%test\n".to_vec(), DocumentFormat::Pdf),
        ("book.xps", xps_zip, DocumentFormat::Xps),
        ("book.oxps", oxps_zip, DocumentFormat::Oxps),
        ("novel.epub", epub_zip, DocumentFormat::Epub),
        (
            "story.fb2",
            b"<?xml version=\"1.0\"?><FictionBook><body/></FictionBook>".to_vec(),
            DocumentFormat::Fb2,
        ),
        ("ebook.mobi", mobi, DocumentFormat::Mobi),
        ("comic.cbz", cbz_zip, DocumentFormat::Cbz),
        (
            "page.xhtml",
            b"<!DOCTYPE html><html xmlns=\"http://www.w3.org/1999/xhtml\"><body/></html>"
                .to_vec(),
            DocumentFormat::Xhtml,
        ),
        ("scan.djvu", b"AT&TFORM\x00\x00\x00\x20DJVU".to_vec(), DocumentFormat::Djvu),
        ("scan.djv", b"AT&TFORM\x00\x00\x00\x20DJVM".to_vec(), DocumentFormat::Djvu),
        ("print.ps", b"%!PS-Adobe-3.0\n%%Pages: 1\n".to_vec(), DocumentFormat::Ps),
        (
            "figure.eps",
            b"%!PS-Adobe-3.0 EPSF-3.0\n%%BoundingBox: 0 0 10 10\n".to_vec(),
            DocumentFormat::Eps,
        ),
        (
            "dos.eps",
            vec![0xC5, 0xD0, 0xD3, 0xC6, 0x1E, 0x00, 0x00, 0x00],
            DocumentFormat::Eps,
        ),
        ("report.docx", docx_zip, DocumentFormat::Docx),
        ("memo.odt", odt_zip, DocumentFormat::Odt),
        ("deck.pptx", pptx_zip, DocumentFormat::Pptx),
    ];

    let dir = tempfile::tempdir().expect("tempdir");
    for (name, bytes, expected) in cases {
        let res_mem = sniff_bytes(bytes, Some(Path::new(name)));
        assert_eq!(res_mem.container_kind, ContainerKind::Document, "mem kind {name}");
        assert_eq!(res_mem.document_format, Some(*expected), "mem fmt {name}");
        assert!(!res_mem.extension_mismatch, "unexpected mismatch {name}");

        let p = dir.path().join(name);
        std::fs::write(&p, bytes).expect("write");
        let res_disk = sniff_file(&p).expect("sniff_file");
        assert_eq!(res_disk.container_kind, ContainerKind::Document, "disk kind {name}");
        assert_eq!(res_disk.document_format, Some(*expected), "disk fmt {name}");
        std::fs::remove_file(&p).expect("immediate delete WinError 32 check");
    }

    // 3. Krita (.kra) & OpenRaster (.ora) ZIPs MUST strictly remain ContainerKind::Image!
    let kra_zip = make_zip(&[
        ("mimetype", b"application/x-krita"),
        ("mergedimage.png", &sample_png),
    ]);
    let ora_zip = make_zip(&[
        ("mimetype", b"image/openraster"),
        ("mergedimage.png", &sample_png),
    ]);
    let r_kra = sniff_bytes(&kra_zip, Some(Path::new("art.kra")));
    assert_eq!(r_kra.container_kind, ContainerKind::Image);
    assert_eq!(r_kra.format, ImageFormat::Kra);
    assert_eq!(r_kra.document_format, None);

    let r_ora = sniff_bytes(&ora_zip, Some(Path::new("art.ora")));
    assert_eq!(r_ora.container_kind, ContainerKind::Image);
    assert_eq!(r_ora.format, ImageFormat::Ora);
    assert_eq!(r_ora.document_format, None);

    // 4. PostScript Type 1 font `.pfa` / `.pfb` graduated to ContainerKind::Font (NOT Document::Ps/Eps)
    let r_pfa = sniff_bytes(b"%!PS-AdobeFont-1.0\n", Some(Path::new("font.pfa")));
    assert_eq!(r_pfa.container_kind, ContainerKind::Font);
    assert_eq!(r_pfa.font_format, Some(viewer_core::FontFormat::Pfa));
    assert_eq!(r_pfa.document_format, None);
    assert_eq!(r_pfa.format, ImageFormat::Unknown);

    let r_pfb = sniff_bytes(
        &[0x80, 0x01, 0x06, 0x00, 0x00, 0x00, b'%', b'!', b'P', b'S'],
        Some(Path::new("font.pfb")),
    );
    assert_eq!(r_pfb.container_kind, ContainerKind::Font);
    assert_eq!(r_pfb.font_format, Some(viewer_core::FontFormat::Pfb));
    assert_eq!(r_pfb.document_format, None);
    assert_eq!(r_pfb.format, ImageFormat::Unknown);
}

#[test]
fn test_document_state_password_redaction_cache_lru_and_scheduler_skip() {
    // 1. Password is NEVER serialized and NEVER leaked in Debug output
    let mut state = DocumentTabState::new(DocumentFormat::Pdf);
    state.password_required = true;
    state.password = Some("UltraSecretPassword123".to_string());
    let dbg_str = format!("{state:?}");
    assert!(
        !dbg_str.contains("UltraSecretPassword123"),
        "password leaked in Debug: {dbg_str}"
    );
    assert!(dbg_str.contains("<redacted>"));

    let json = serde_json::to_string(&state).expect("serialize DocumentTabState");
    assert!(
        !json.contains("UltraSecretPassword123"),
        "password leaked in JSON: {json}"
    );
    let roundtrip: DocumentTabState = serde_json::from_str(&json).expect("deserialize");
    assert_eq!(roundtrip.password, None);

    // Clamping & rotation helpers
    state.set_zoom(99.0);
    state.set_font_scale(0.1);
    state.rotate_cw();
    state.rotate_cw();
    assert_eq!(state.zoom, 4.0);
    assert_eq!(state.font_scale, 0.7);
    assert_eq!(state.rotation_deg, 180);

    // 2. TabMeta remains compact (<= 320 bytes) and DecodeScheduler skips Document tabs
    assert!(std::mem::size_of::<TabMeta>() <= 320);
    let doc_tab = TabMeta::new_document(TabId(1), PathBuf::from("book.pdf"), DocumentFormat::Pdf);
    assert!(doc_tab.is_document());
    assert_eq!(doc_tab.container_kind, ContainerKind::Document);
    assert!(doc_tab.document_state().is_some());

    let scheduler = DecodeScheduler::new();
    let img_cache = DecodedImageCache::new(1024 * 1024);
    let _req = scheduler.schedule_window(&[doc_tab], 0, &img_cache, DecodeOptions::default());
    assert!(scheduler.drain_events().is_empty());

    // 3. DocumentPageCache bounded LRU eviction
    let page_blob = Arc::new(RenderedDocPage {
        width: 100,
        height: 100,
        rgba: vec![255u8; 100 * 100 * 4],
    });
    let sz = page_blob.byte_size();
    let mut cache = DocumentPageCache::new(sz * 2);
    let k0 = DocPageKey {
        tab_id: TabId(1),
        page_index: 0,
        dpi_bucket: 150,
        invert: false,
        rotation_deg: 0,
    };
    let k1 = DocPageKey { page_index: 1, ..k0 };
    let k2 = DocPageKey { page_index: 2, ..k0 };

    cache.insert(k0, Arc::clone(&page_blob));
    cache.insert(k1, Arc::clone(&page_blob));
    let _ = cache.get(&k0); // touch k0 so k1 becomes LRU
    cache.insert(k2, Arc::clone(&page_blob));
    assert!(cache.total_bytes() <= sz * 2);
    assert!(cache.contains(&k0));
    assert!(cache.contains(&k2));
    assert!(!cache.contains(&k1));
}

#[test]
fn test_cbz_pure_rust_natural_sort_outline_and_page_decode() {
    assert_eq!(
        natural_cmp("ch1/page2.png", "ch1/page10.png"),
        std::cmp::Ordering::Less
    );
    assert_eq!(
        natural_cmp("ch2/page1.png", "ch10/page1.png"),
        std::cmp::Ordering::Less
    );

    let p1 = make_rgba_png(4, 2, &[255, 0, 0, 255].repeat(8)); // red 4x2
    let p2 = make_rgba_png(2, 4, &[0, 255, 0, 255].repeat(8)); // green 2x4
    let p10 = make_rgba_png(3, 3, &[0, 0, 255, 255].repeat(9)); // blue 3x3

    let cbz_bytes = make_zip(&[
        ("Chapter 1/page10.png", &p10),
        ("Chapter 1/page2.png", &p2),
        ("Chapter 1/page1.png", &p1),
        ("Chapter 2/page1.png", &p10),
        ("__MACOSX/._page1.png", b"junk"),
        ("readme.txt", b"ignored"),
    ]);

    let dir = tempfile::tempdir().expect("tempdir");
    let cbz_path = dir.path().join("manga.cbz");
    std::fs::write(&cbz_path, &cbz_bytes).expect("write cbz");

    let entries = list_cbz_image_entries(&cbz_path).expect("list entries");
    assert_eq!(
        entries,
        vec![
            "Chapter 1/page1.png",
            "Chapter 1/page2.png",
            "Chapter 1/page10.png",
            "Chapter 2/page1.png",
        ]
    );

    let probe = probe_cbz_document(&cbz_path).expect("probe cbz");
    assert_eq!(probe.page_count, 4);
    assert_eq!(probe.page_sizes_pt[0], (4.0, 2.0));
    assert_eq!(probe.page_sizes_pt[1], (2.0, 4.0));
    assert_eq!(probe.outline.len(), 2);
    assert_eq!(probe.outline[0].title, "Chapter 1");
    assert_eq!(probe.outline[0].page_index, 0);
    assert_eq!(probe.outline[1].title, "Chapter 2");
    assert_eq!(probe.outline[1].page_index, 3);

    // Render page 0 normal + rotated 90 deg + inverted
    let r0 = render_cbz_page(&cbz_path, 0, 0, false).expect("render page 0");
    assert_eq!((r0.width, r0.height), (4, 2));
    assert_eq!(&r0.rgba[0..4], &[255, 0, 0, 255]);

    let r0_rot = render_cbz_page(&cbz_path, 0, 90, true).expect("render page 0 rotated+inverted");
    assert_eq!((r0_rot.width, r0_rot.height), (2, 4));
    assert_eq!(&r0_rot.rgba[0..4], &[0, 255, 255, 255]);

    // Windows WinError 32 safety: immediate delete must succeed
    std::fs::remove_file(&cbz_path).expect("delete cbz immediately");
}

#[test]
fn test_pure_rust_office_docx_odt_pptx_parsing_search_and_plain_text() {
    let dir = tempfile::tempdir().expect("tempdir");

    // 1. DOCX
    let docx_xml = r#"<?xml version="1.0" encoding="UTF-8"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body>
    <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Architecture Overview</w:t></w:r></w:p>
    <w:p><w:r><w:t>AMEBA Studio runs natively on Windows.</w:t></w:r></w:p>
    <w:p><w:pPr><w:numPr><w:ilvl w:val="0"/></w:numPr></w:pPr><w:r><w:t>Zero temp files</w:t></w:r></w:p>
    <w:tbl>
      <w:tr><w:tc><w:p><w:r><w:t>Engine</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>Status</w:t></w:r></w:p></w:tc></w:tr>
      <w:tr><w:tc><w:p><w:r><w:t>Office</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>Pure Rust</w:t></w:r></w:p></w:tc></w:tr>
    </w:tbl>
  </w:body>
</w:document>"#;
    let core_xml = r#"<?xml version="1.0" encoding="UTF-8"?>
<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" xmlns:dc="http://purl.org/dc/elements/1.1/">
  <dc:title>Design Spec</dc:title>
  <dc:creator>AMEBA Core</dc:creator>
  <dc:subject>Documents</dc:subject>
</cp:coreProperties>"#;
    let docx_path = dir.path().join("spec.docx");
    std::fs::write(
        &docx_path,
        make_zip(&[
            ("word/document.xml", docx_xml.as_bytes()),
            ("docProps/core.xml", core_xml.as_bytes()),
        ]),
    )
    .expect("write docx");

    let docx = parse_office_document(&docx_path, DocumentFormat::Docx).expect("parse docx");
    assert_eq!(docx.metadata.title.as_deref(), Some("Design Spec"));
    assert_eq!(docx.metadata.author.as_deref(), Some("AMEBA Core"));
    assert_eq!(docx.outline.len(), 1);
    assert_eq!(docx.outline[0].title, "Architecture Overview");
    assert_eq!(docx.blocks.len(), 4);
    assert!(matches!(
        &docx.blocks[0],
        OfficeBlock::Heading { level: 1, text } if text == "Architecture Overview"
    ));
    assert!(matches!(&docx.blocks[2], OfficeBlock::ListItem(s) if s == "Zero temp files"));
    assert!(matches!(&docx.blocks[3], OfficeBlock::Table(rows) if rows.len() == 2 && rows[1][1] == "Pure Rust"));

    let hits = search_office_document(&docx, "pure rust");
    assert_eq!(hits.len(), 1);
    assert_eq!(hits[0].block_index, Some(3));
    let plain = office_plain_text(&docx);
    assert!(plain.contains("Architecture Overview") && plain.contains("Pure Rust"));
    std::fs::remove_file(&docx_path).expect("delete docx immediately");

    // 2. ODT
    let odt_content = r#"<?xml version="1.0" encoding="UTF-8"?>
<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0">
  <office:body><office:text>
    <text:h text:outline-level="2">Release Notes</text:h>
    <text:p>OpenDocument parsed cleanly.</text:p>
    <text:list><text:list-item><text:p>Item Alpha</text:p></text:list-item></text:list>
    <table:table><table:table-row><table:table-cell><text:p>Col1</text:p></table:table-cell><table:table-cell><text:p>Col2</text:p></table:table-cell></table:table-row></table:table>
  </office:text></office:body>
</office:document-content>"#;
    let odt_meta = r#"<?xml version="1.0" encoding="UTF-8"?>
<office:document-meta xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" xmlns:dc="http://purl.org/dc/elements/1.1/">
  <office:meta><dc:title>ODT Memo</dc:title><dc:creator>Writer</dc:creator></office:meta>
</office:document-meta>"#;
    let odt_path = dir.path().join("memo.odt");
    std::fs::write(
        &odt_path,
        make_zip(&[
            ("mimetype", b"application/vnd.oasis.opendocument.text"),
            ("content.xml", odt_content.as_bytes()),
            ("meta.xml", odt_meta.as_bytes()),
        ]),
    )
    .expect("write odt");

    let odt = parse_office_document(&odt_path, DocumentFormat::Odt).expect("parse odt");
    assert_eq!(odt.metadata.title.as_deref(), Some("ODT Memo"));
    assert_eq!(odt.outline.len(), 1);
    assert!(matches!(&odt.blocks[0], OfficeBlock::Heading { level: 2, text } if text == "Release Notes"));
    assert!(matches!(&odt.blocks[2], OfficeBlock::ListItem(s) if s == "Item Alpha"));
    assert!(matches!(&odt.blocks[3], OfficeBlock::Table(rows) if rows[0] == vec!["Col1", "Col2"]));
    assert_eq!(search_office_document(&odt, "alpha").len(), 1);
    std::fs::remove_file(&odt_path).expect("delete odt immediately");

    // 3. PPTX (2 slides in non-lexicographic numbering: slide2 + slide10)
    let slide1 = r#"<?xml version="1.0" encoding="UTF-8"?>
<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">
  <p:cSld><p:spTree>
    <p:sp><p:nvSpPr><p:nvPr><p:ph type="ctrTitle"/></p:nvPr></p:nvSpPr><p:txBody><a:p><a:r><a:t>Kickoff Deck</a:t></a:r></a:p></p:txBody></p:sp>
    <p:sp><p:nvSpPr><p:nvPr/></p:nvSpPr><p:txBody><a:p><a:r><a:t>Bullet One</a:t></a:r></a:p></p:txBody></p:sp>
  </p:spTree></p:cSld>
</p:sld>"#;
    let notes1 = r#"<?xml version="1.0" encoding="UTF-8"?>
<p:notes xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">
  <p:cSld><p:spTree>
    <p:sp><p:nvSpPr><p:nvPr><p:ph type="body"/></p:nvPr></p:nvSpPr><p:txBody><a:p><a:r><a:t>Remember to demo Ctrl+F search.</a:t></a:r></a:p></p:txBody></p:sp>
  </p:spTree></p:cSld>
</p:notes>"#;
    let slide10 = r#"<?xml version="1.0" encoding="UTF-8"?>
<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">
  <p:cSld><p:spTree>
    <p:sp><p:nvSpPr><p:nvPr><p:ph type="title"/></p:nvPr></p:nvSpPr><p:txBody><a:p><a:r><a:t>Closing Summary</a:t></a:r></a:p></p:txBody></p:sp>
  </p:spTree></p:cSld>
</p:sld>"#;
    let pptx_path = dir.path().join("deck.pptx");
    std::fs::write(
        &pptx_path,
        make_zip(&[
            ("ppt/presentation.xml", b"<p:presentation/>"),
            ("ppt/slides/slide10.xml", slide10.as_bytes()),
            ("ppt/slides/slide2.xml", slide1.as_bytes()),
            ("ppt/notesSlides/notesSlide2.xml", notes1.as_bytes()),
            ("docProps/core.xml", core_xml.as_bytes()),
        ]),
    )
    .expect("write pptx");

    let pptx = parse_office_document(&pptx_path, DocumentFormat::Pptx).expect("parse pptx");
    assert_eq!(pptx.page_count(), 2);
    assert_eq!(pptx.outline.len(), 2);
    assert_eq!(pptx.outline[0].title, "Kickoff Deck");
    assert_eq!(pptx.outline[1].title, "Closing Summary");
    match &pptx.blocks[0] {
        OfficeBlock::Slide {
            index,
            title,
            blocks,
            notes,
        } => {
            assert_eq!(*index, 0);
            assert_eq!(title, "Kickoff Deck");
            assert_eq!(blocks.len(), 1);
            assert_eq!(notes.as_deref(), Some("Remember to demo Ctrl+F search."));
        }
        other => panic!("expected Slide block, got {other:?}"),
    }
    let ppt_hits = search_office_document(&pptx, "ctrl+f");
    assert_eq!(ppt_hits.len(), 1);
    assert_eq!(ppt_hits[0].page_index, 0);
    std::fs::remove_file(&pptx_path).expect("delete pptx immediately");
}

#[test]
fn test_discover_mutool_ddjvu_gs_nested_depth3_and_missing_backend() {
    let tmp = tempfile::tempdir().expect("tempdir");
    let exp_dir = tmp.path().join("explicit");
    let deps_dir = tmp.path().join("deps");
    let mu_nested = deps_dir
        .join("mupdf")
        .join("1.28.0")
        .join("mupdf-1.28.0-windows")
        .join("bin");
    let repo_root = tmp.path().join("repo");
    let exe_dir = repo_root.join("viewer-rs").join("target").join("release");
    let sys_dir = tmp.path().join("sys");

    for d in [&exp_dir, &mu_nested, &exe_dir, &sys_dir] {
        std::fs::create_dir_all(d).unwrap();
    }

    assert_eq!(
        discover_mutool_path_in(None, Some(&deps_dir), Some(&exe_dir), Some(sys_dir.as_os_str())),
        None
    );

    // 4. PATH fallback
    let sys_mu = sys_dir.join("mutool.exe");
    std::fs::write(&sys_mu, b"stub").unwrap();
    assert_eq!(
        discover_mutool_path_in(None, Some(&deps_dir), Some(&exe_dir), Some(sys_dir.as_os_str())),
        Some(sys_mu)
    );

    // 3. Ancestor `mupdf/` nested folder beats PATH
    let anc_mu = repo_root.join("mupdf").join("nested").join("mutool.exe");
    std::fs::create_dir_all(anc_mu.parent().unwrap()).unwrap();
    std::fs::write(&anc_mu, b"stub").unwrap();
    assert_eq!(
        discover_mutool_path_in(None, Some(&deps_dir), Some(&exe_dir), Some(sys_dir.as_os_str())),
        Some(anc_mu)
    );

    // 2. deps/mupdf/ with deps_state.json active_version & depth-3 nested folder beats ancestor
    let dep_mu = mu_nested.join("mutool.exe");
    std::fs::write(&dep_mu, b"stub").unwrap();
    let state = serde_json::json!({
        "schema_version": 1,
        "deps": { "mupdf": { "id": "mupdf", "active_version": "1.28.0" } }
    });
    std::fs::write(deps_dir.join("deps_state.json"), state.to_string()).unwrap();
    assert_eq!(
        discover_mutool_path_in(None, Some(&deps_dir), Some(&exe_dir), Some(sys_dir.as_os_str())),
        Some(dep_mu)
    );

    // 1. Explicit override directory (nested) beats everything
    let exp_mu = exp_dir.join("lvl1").join("lvl2").join("mutool.exe");
    std::fs::create_dir_all(exp_mu.parent().unwrap()).unwrap();
    std::fs::write(&exp_mu, b"stub").unwrap();
    assert_eq!(
        discover_mutool_path_in(
            Some(&exp_dir),
            Some(&deps_dir),
            Some(&exe_dir),
            Some(sys_dir.as_os_str())
        ),
        Some(exp_mu)
    );

    // DjVuLibre & Ghostscript nested discovery
    let djvu_exe = deps_dir.join("djvulibre").join("3.5").join("ddjvu.exe");
    std::fs::create_dir_all(djvu_exe.parent().unwrap()).unwrap();
    std::fs::write(&djvu_exe, b"stub").unwrap();
    assert_eq!(
        discover_ddjvu_path_in(None, Some(&deps_dir), Some(sys_dir.as_os_str())),
        Some(djvu_exe)
    );

    let gs_exe = deps_dir.join("ghostscript").join("10.0").join("bin").join("gswin64c.exe");
    std::fs::create_dir_all(gs_exe.parent().unwrap()).unwrap();
    std::fs::write(&gs_exe, b"stub").unwrap();
    assert_eq!(
        discover_gs_path_in(None, Some(&deps_dir), Some(sys_dir.as_os_str())),
        Some(gs_exe)
    );
}

#[test]
fn test_live_mutool_pdf_probe_render_stext_search_and_password_when_installed() {
    let Some(mutool_exe) = discover_mutool_path(None) else {
        println!("SKIP_LIVE_MUTOOL: mutool.exe not installed yet");
        return;
    };

    let dir = tempfile::tempdir().expect("tempdir");
    let pdf_path = dir.path().join("sample_2pages.pdf");
    std::fs::write(&pdf_path, build_minimal_two_page_pdf()).expect("write sample pdf");

    // 1. Probe unencrypted 2-page PDF
    let probe = probe_mupdf_document(&pdf_path, Some(&mutool_exe), None)
        .expect("probe_mupdf_document");
    assert_eq!(probe.page_count, 2);
    assert_eq!(probe.page_sizes_pt.len(), 2);
    assert!((probe.page_sizes_pt[0].0 - 612.0).abs() < 2.0);
    assert!((probe.page_sizes_pt[1].0 - 400.0).abs() < 2.0);
    assert_eq!(probe.metadata.title.as_deref(), Some("AMEBA Test PDF"));
    assert_eq!(probe.metadata.author.as_deref(), Some("GGU Suite"));
    assert!(!probe.metadata.encrypted);

    // 2. Render page 0 normal + rotated 90 deg (zero temp files; PNG piped from stdout)
    let cancel = AtomicBool::new(false);
    let rendered = render_mupdf_page(
        &pdf_path,
        0,
        72,
        false,
        0,
        Some(&mutool_exe),
        None,
        &cancel,
    )
    .expect("render page 0");
    assert!(rendered.width > 500 && rendered.height > 700);
    assert_eq!(
        rendered.rgba.len(),
        (rendered.width as usize) * (rendered.height as usize) * 4
    );

    let rotated = render_mupdf_page(
        &pdf_path,
        0,
        72,
        true,
        90,
        Some(&mutool_exe),
        None,
        &cancel,
    )
    .expect("render page 0 rotated+inverted");
    assert_eq!(rotated.width, rendered.height);
    assert_eq!(rotated.height, rendered.width);

    // 3. Structured text extraction (`mutool draw -F stext`)
    let stext = extract_page_stext(&pdf_path, 0, Some(&mutool_exe), None)
        .expect("extract_page_stext");
    assert!(
        stext.plain_text.contains("Hello MuPDF World"),
        "expected 'Hello MuPDF World' in stext, got: {:?}",
        stext.plain_text
    );
    assert!(!stext.lines.is_empty());

    // 4. Full-document `rayon` search with normalized bounding boxes
    let hits = search_mupdf_document(
        &pdf_path,
        "signal",
        probe.page_count,
        Some(&mutool_exe),
        None,
        &cancel,
    )
    .expect("search_mupdf_document");
    assert_eq!(hits.len(), 1, "expected 1 hit for 'signal', got {hits:?}");
    assert_eq!(hits[0].page_index, 1);
    assert!(!hits[0].boxes.is_empty());
    let b = hits[0].boxes[0];
    assert!(
        (0.0..=1.0).contains(&b.x0)
            && (0.0..=1.0).contains(&b.y0)
            && b.x1 > b.x0
            && b.y1 > b.y0,
        "invalid normalized match box: {b:?}"
    );

    // 5. Encrypted PDF test (`mutool clean -E aes-128 -U secret123 -O owner456 ...`)
    let enc_path = dir.path().join("encrypted.pdf");
    let enc_out = std::process::Command::new(&mutool_exe)
        .args([
            "clean",
            "-E",
            "aes-128",
            "-U",
            "secret123",
            "-O",
            "owner456",
        ])
        .arg(&pdf_path)
        .arg(&enc_path)
        .output()
        .expect("run mutool clean to create encrypted pdf");
    assert!(
        enc_out.status.success() && enc_path.is_file(),
        "mutool clean failed to encrypt PDF: {}",
        String::from_utf8_lossy(&enc_out.stderr)
    );
    // Without password -> PasswordRequired
    match probe_mupdf_document(&enc_path, Some(&mutool_exe), None) {
        Err(ViewerError::PasswordRequired) => {}
        other => panic!("expected PasswordRequired on encrypted PDF, got {other:?}"),
    }
    // Wrong password -> PasswordRequired
    match probe_mupdf_document(&enc_path, Some(&mutool_exe), Some("wrong")) {
        Err(ViewerError::PasswordRequired) => {}
        other => panic!("expected PasswordRequired on wrong password, got {other:?}"),
    }
    // Correct password -> unlocks cleanly!
    let enc_probe = probe_mupdf_document(&enc_path, Some(&mutool_exe), Some("secret123"))
        .expect("unlock encrypted pdf");
    assert_eq!(enc_probe.page_count, 2);
    assert!(enc_probe.metadata.encrypted);

    let enc_page = render_mupdf_page(
        &enc_path,
        0,
        72,
        false,
        0,
        Some(&mutool_exe),
        Some("secret123"),
        &cancel,
    )
    .expect("render unlocked encrypted pdf");
    assert!(enc_page.width > 500 && enc_page.height > 700);
    println!(
        "LIVE_MUTOOL_OK=probe(2p)+render({}x{})+stext+search+encrypted_unlock",
        rendered.width, rendered.height
    );

    // Windows WinError 32 safety: immediate delete must succeed
    std::fs::remove_file(&pdf_path).expect("delete sample pdf immediately");
    if enc_path.exists() {
        std::fs::remove_file(&enc_path).expect("delete encrypted pdf immediately");
    }
}

#[test]
fn test_discover_pdfium_path_in_nested_depth3() {
    let tmp = tempfile::tempdir().expect("tempdir");
    let exp_dir = tmp.path().join("explicit");
    let deps_dir = tmp.path().join("deps");
    let pd_nested = deps_dir
        .join("pdfium")
        .join("162.0.8244")
        .join("bin");
    let repo_root = tmp.path().join("repo");
    let exe_dir = repo_root.join("viewer-rs").join("target").join("release");
    let sys_dir = tmp.path().join("sys");

    for d in [&exp_dir, &pd_nested, &exe_dir, &sys_dir] {
        std::fs::create_dir_all(d).unwrap();
    }

    assert_eq!(
        discover_pdfium_path_in(None, Some(&deps_dir), Some(&exe_dir), Some(sys_dir.as_os_str())),
        None
    );

    // 4. PATH fallback
    let sys_dll = sys_dir.join("pdfium.dll");
    std::fs::write(&sys_dll, b"stub").unwrap();
    assert_eq!(
        discover_pdfium_path_in(None, Some(&deps_dir), Some(&exe_dir), Some(sys_dir.as_os_str())),
        Some(sys_dll)
    );

    // 3. Ancestor `pdfium/` nested depth-3 beats PATH
    let anc_dll = repo_root.join("pdfium").join("x64").join("bin").join("pdfium.dll");
    std::fs::create_dir_all(anc_dll.parent().unwrap()).unwrap();
    std::fs::write(&anc_dll, b"stub").unwrap();
    assert_eq!(
        discover_pdfium_path_in(None, Some(&deps_dir), Some(&exe_dir), Some(sys_dir.as_os_str())),
        Some(anc_dll)
    );

    // 2. deps/pdfium/ with deps_state.json active_version beats ancestor
    let dep_dll = pd_nested.join("pdfium.dll");
    std::fs::write(&dep_dll, b"stub").unwrap();
    let state = serde_json::json!({
        "schema_version": 1,
        "deps": { "pdfium": { "id": "pdfium", "active_version": "162.0.8244" } }
    });
    std::fs::write(deps_dir.join("deps_state.json"), state.to_string()).unwrap();
    assert_eq!(
        discover_pdfium_path_in(None, Some(&deps_dir), Some(&exe_dir), Some(sys_dir.as_os_str())),
        Some(dep_dll)
    );

    // 1. Explicit override (nested dir) beats everything
    let exp_dll = exp_dir.join("lvl1").join("lvl2").join("pdfium.dll");
    std::fs::create_dir_all(exp_dll.parent().unwrap()).unwrap();
    std::fs::write(&exp_dll, b"stub").unwrap();
    assert_eq!(
        discover_pdfium_path_in(
            Some(&exp_dir),
            Some(&deps_dir),
            Some(&exe_dir),
            Some(sys_dir.as_os_str())
        ),
        Some(exp_dll)
    );
}

#[test]
fn test_parse_pam_frames_and_live_mutool_pam_batch() {
    // 1. Synthetic concatenated multi-frame PAM stream (RGBA + RGB + Gray)
    let mut stream = Vec::new();
    stream.extend_from_slice(
        b"P7\nWIDTH 2\nHEIGHT 1\nDEPTH 4\nMAXVAL 255\nTUPLTYPE RGB_ALPHA\nENDHDR\n",
    );
    stream.extend_from_slice(&[10, 20, 30, 255, 40, 50, 60, 128]);
    stream.extend_from_slice(b"P7\nWIDTH 1\nHEIGHT 2\nDEPTH 3\nMAXVAL 255\nTUPLTYPE RGB\nENDHDR\n");
    stream.extend_from_slice(&[200, 100, 50, 1, 2, 3]);
    stream.extend_from_slice(
        b"P7\nWIDTH 1\nHEIGHT 1\nDEPTH 1\nMAXVAL 255\nTUPLTYPE GRAYSCALE\nENDHDR\n",
    );
    stream.extend_from_slice(&[77]);

    let frames = parse_pam_frames(&stream).expect("parse 3 concatenated PAM frames");
    assert_eq!(frames.len(), 3);
    assert_eq!((frames[0].width, frames[0].height), (2, 1));
    assert_eq!(frames[0].rgba, vec![10, 20, 30, 255, 40, 50, 60, 128]);
    assert_eq!((frames[1].width, frames[1].height), (1, 2));
    assert_eq!(frames[1].rgba, vec![200, 100, 50, 255, 1, 2, 3, 255]);
    assert_eq!((frames[2].width, frames[2].height), (1, 1));
    assert_eq!(frames[2].rgba, vec![77, 77, 77, 255]);

    // 2. Live `mutool draw -F pam` multi-page batch decode (ONE subprocess call for 2 pages!)
    let Some(mutool_exe) = discover_mutool_path(None) else {
        return;
    };
    let dir = tempfile::tempdir().expect("tempdir");
    let pdf_path = dir.path().join("batch_2pages.pdf");
    std::fs::write(&pdf_path, build_minimal_two_page_pdf()).expect("write sample pdf");

    let cancel = AtomicBool::new(false);
    let batch = render_mupdf_pages_batch(
        &pdf_path,
        &[0, 1],
        72,
        false,
        0,
        Some(&mutool_exe),
        None,
        &cancel,
    )
    .expect("mutool PAM batch render 2 pages");
    assert_eq!(batch.len(), 2);
    assert_eq!(batch[0].0, 0);
    assert_eq!((batch[0].1.width, batch[0].1.height), (612, 792));
    assert_eq!(batch[1].0, 1);
    assert_eq!((batch[1].1.width, batch[1].1.height), (400, 600));

    // Verify dark-mode invert keeps alpha strictly opaque (255) on PAM output!
    let inv_batch = render_mupdf_pages_batch(
        &pdf_path,
        &[0],
        36,
        true,
        0,
        Some(&mutool_exe),
        None,
        &cancel,
    )
    .expect("mutool PAM inverted render");
    assert_eq!(inv_batch[0].1.rgba[3], 255, "dark-mode PAM must keep alpha=255");
    println!(
        "LIVE_MUTOOL_PAM_BATCH_OK=2p({}x{}, {}x{})",
        batch[0].1.width, batch[0].1.height, batch[1].1.width, batch[1].1.height
    );
    std::fs::remove_file(&pdf_path).expect("delete batch pdf immediately");
}

#[test]
fn test_live_pdfium_render_speed_toc_search_and_encrypted_unlock() {
    let Some(pdfium_dll) = discover_pdfium_path(None) else {
        println!("SKIP_LIVE_PDFIUM: pdfium.dll not installed");
        return;
    };

    let worker = PdfiumWorker::new(&pdfium_dll).expect("initialize PdfiumWorker");
    let dir = tempfile::tempdir().expect("tempdir");

    // Prefer real user QA suite if present; otherwise fall back to synthetic 2-page PDF.
    let suite_dir = Path::new(r"C:\Users\insta\Downloads\ggu_viewer_document_test_suite");
    let real_multi = suite_dir.join("01_multipage_toc_search_vectors.pdf");
    let real_enc = suite_dir.join("02_encrypted_password_ameba2027.pdf");

    let (multi_path, is_real_multi) = if real_multi.is_file() {
        (real_multi, true)
    } else {
        let p = dir.path().join("synth_multi.pdf");
        std::fs::write(&p, build_minimal_two_page_pdf()).expect("write synth pdf");
        (p, false)
    };

    // 1. Probe (page count, page sizes, metadata, TOC outline)
    let probe = worker
        .probe(TabId(10), &multi_path, None)
        .expect("pdfium probe");
    assert!(probe.page_count >= 2, "expected >=2 pages, got {}", probe.page_count);
    assert_eq!(probe.page_sizes_pt.len(), probe.page_count);
    if is_real_multi {
        assert!(
            !probe.outline.is_empty(),
            "expected non-empty TOC outline on 01_multipage_toc_search_vectors.pdf"
        );
    }

    // 2. Warm up page 0 (excludes one-time font/document cold init), then benchmark steady-state
    //    per-page render speed (<50 ms/page release, <150 ms/page unoptimized debug under load).
    let warmup = worker
        .render_page(TabId(10), &multi_path, 0, 96, false, 0, None)
        .expect("pdfium warmup page 0");
    assert!(warmup.width > 100 && warmup.height > 100);
    let first_dims = (warmup.width, warmup.height);

    let bench_pages = probe.page_count.min(4);
    let t0 = std::time::Instant::now();
    for p in 0..bench_pages {
        let page = worker
            .render_page(TabId(10), &multi_path, p, 96, false, 0, None)
            .expect("pdfium render page");
        assert!(page.width > 100 && page.height > 100);
        assert_eq!(
            page.rgba.len(),
            (page.width as usize) * (page.height as usize) * 4
        );
    }
    let elapsed_ms = t0.elapsed().as_secs_f64() * 1000.0;
    let ms_per_page = elapsed_ms / (bench_pages as f64);
    let max_ms_per_page = if cfg!(debug_assertions) { 150.0 } else { 50.0 };
    assert!(
        ms_per_page < max_ms_per_page,
        "PDFium render too slow: {ms_per_page:.2} ms/page (expected <{max_ms_per_page:.0} ms/page)"
    );

    // Rotation 90° CW + dark-mode invert check
    let rot_inv = worker
        .render_page(TabId(10), &multi_path, 0, 96, true, 90, None)
        .expect("pdfium rotate+invert");
    assert_eq!((rot_inv.width, rot_inv.height), (first_dims.1, first_dims.0));
    assert_eq!(rot_inv.rgba[3], 255);

    // 3. Extract text & FPDFText search with normalized 0..=1 bounding boxes
    let text0 = worker
        .extract_text(TabId(10), &multi_path, 0, None)
        .expect("pdfium extract_text");
    assert!(
        !text0.plain_text.trim().is_empty(),
        "expected non-empty text on page 0"
    );

    let search_term = if is_real_multi {
        // Pick a real alphabetic word from page 0 text so the test is resilient to exact suite wording
        text0
            .plain_text
            .split(|c: char| !c.is_ascii_alphabetic())
            .find(|w| w.len() >= 4)
            .unwrap_or("page")
            .to_string()
    } else {
        "signal".to_string()
    };
    let cancel = Arc::new(AtomicBool::new(false));
    let hits = worker
        .search(TabId(10), &multi_path, &search_term, None, cancel)
        .expect("pdfium search");
    assert!(
        !hits.is_empty(),
        "expected >=1 PDFium search hit for '{search_term}'"
    );
    assert!(
        !hits[0].boxes.is_empty(),
        "expected normalized bounding boxes on PDFium search hit"
    );
    let b = hits[0].boxes[0];
    assert!(
        (0.0..=1.0).contains(&b.x0)
            && (0.0..=1.0).contains(&b.y0)
            && b.x1 > b.x0
            && b.y1 > b.y0,
        "invalid normalized PDFium search box: {b:?}"
    );

    // 4. Encrypted PDF: PasswordRequired without password -> unlocks cleanly with password
    let (enc_path, enc_pwd) = if real_enc.is_file() {
        (real_enc, "ameba2027")
    } else {
        let mutool_exe = discover_mutool_path(None).expect("mutool for synth encrypted pdf");
        let p = dir.path().join("synth_enc.pdf");
        let out = std::process::Command::new(&mutool_exe)
            .args(["clean", "-E", "aes-128", "-U", "ameba2027", "-O", "owner456"])
            .arg(&multi_path)
            .arg(&p)
            .output()
            .expect("encrypt synth pdf");
        assert!(out.status.success());
        (p, "ameba2027")
    };

    match worker.probe(TabId(11), &enc_path, None) {
        Err(ViewerError::PasswordRequired) => {}
        other => panic!("expected PasswordRequired without password, got {other:?}"),
    }
    match worker.probe(TabId(11), &enc_path, Some("wrong_pwd")) {
        Err(ViewerError::PasswordRequired) => {}
        other => panic!("expected PasswordRequired with wrong password, got {other:?}"),
    }
    let enc_probe = worker
        .probe(TabId(11), &enc_path, Some(enc_pwd))
        .expect("unlock encrypted pdf with pdfium");
    assert!(enc_probe.page_count >= 1);
    assert!(enc_probe.metadata.encrypted);
    let enc_img = worker
        .render_page(TabId(11), &enc_path, 0, 72, false, 0, Some(enc_pwd))
        .expect("render unlocked encrypted pdf with pdfium");
    assert!(enc_img.width > 100 && enc_img.height > 100);

    // 5. WinError 32 safety: deleting an open synthetic PDF on Windows MUST succeed even while
    //    PdfiumWorker holds the document open in RAM via FPDF_LoadMemDocument!
    let ephem_path = dir.path().join("ephem_mem.pdf");
    std::fs::write(&ephem_path, build_minimal_two_page_pdf()).expect("write ephem pdf");
    let _ = worker.probe(TabId(12), &ephem_path, None).expect("probe ephem");
    std::fs::remove_file(&ephem_path)
        .expect("WinError 32: FPDF_LoadMemDocument must NOT lock file on disk");
    worker.close_tab(TabId(12));

    // 6. DocumentScheduler end-to-end with PdfiumWorker + schedule_render_pages + close_tab
    let sched = DocumentScheduler::new();
    sched.set_pdfium_path(Some(pdfium_dll.clone()));
    sched.schedule_probe(TabId(20), multi_path.clone(), DocumentFormat::Pdf, None, None);
    let ev_probe = sched.recv_event().expect("probe event");
    assert!(matches!(
        ev_probe,
        DocumentEvent::Probed {
            tab_id: TabId(20),
            result: Ok(_),
            ..
        }
    ));
    let keys = vec![
        DocPageKey {
            tab_id: TabId(20),
            page_index: 0,
            dpi_bucket: 72,
            invert: false,
            rotation_deg: 0,
        },
        DocPageKey {
            tab_id: TabId(20),
            page_index: 1,
            dpi_bucket: 72,
            invert: false,
            rotation_deg: 0,
        },
    ];
    sched.schedule_render_pages(keys, multi_path.clone(), DocumentFormat::Pdf, false, None, None);
    let r1 = sched.recv_event().expect("render event 1");
    let r2 = sched.recv_event().expect("render event 2");
    assert!(matches!(r1, DocumentEvent::PageRendered { result: Ok(_), .. }));
    assert!(matches!(r2, DocumentEvent::PageRendered { result: Ok(_), .. }));
    sched.close_tab(TabId(20));

    worker.close_tab(TabId(10));
    worker.close_tab(TabId(11));

    println!(
        "LIVE_PDFIUM_OK=real_suite({}) pages={} outline={} avg={:.2}ms/page hits({})={}",
        is_real_multi,
        probe.page_count,
        probe.outline.len(),
        ms_per_page,
        search_term,
        hits.len()
    );
}
