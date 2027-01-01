use std::collections::HashSet;
use std::io::{Cursor, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::AtomicBool;
use std::time::Instant;

use viewer_core::{
    build_line_starts, collect_all_expandable_paths, collect_paths_to_depth, decode_text_bytes,
    detect_csv_delimiter, filter_table_indices, flatten_visible_tree, format_row_csv, line_slice,
    load_data_code_file, load_spreadsheet_sheets, markdown_plain_text, parse_csv_sheet,
    parse_data_tree, parse_markdown_gfm, pretty_format_json_or_xml, probe_sqlite,
    query_sqlite_window, search_markdown, search_text_lines, search_tree_nodes, sniff_bytes,
    sniff_file, sort_table_indices, strip_rtf_to_plain_text, CodeLang, ContainerKind,
    DataCodeFormat, DataCodeScheduler, DataTreeNode, DecodeOptions, DecodeScheduler,
    DecodedImageCache, DocumentFormat, ImageFormat, MdBlock, SortDir, SyntaxHighlighter,
    SyntaxTokenKind, TabId, TabMeta, VideoFormat, ALL_AUDIO_EXTENSIONS, ALL_DATA_CODE_EXTENSIONS,
    ALL_DOCUMENT_EXTENSIONS, ALL_VIDEO_EXTENSIONS, EXCLUDED_MEDIA_EXTENSIONS,
    MINIFIED_LINE_CLAMP_CHARS,
};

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

fn make_minimal_xlsx() -> Vec<u8> {
    let content_types = br#"<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
</Types>"#;
    let rels = br#"<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>"#;
    let workbook = br#"<?xml version="1.0" encoding="UTF-8"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheets>
    <sheet name="Metrics" sheetId="1" r:id="rId1"/>
  </sheets>
</workbook>"#;
    let wb_rels = br#"<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
</Relationships>"#;
    let sheet1 = br#"<?xml version="1.0" encoding="UTF-8"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <sheetData>
    <row r="1">
      <c r="A1" t="inlineStr"><is><t>Name</t></is></c>
      <c r="B1" t="inlineStr"><is><t>Score</t></is></c>
    </row>
    <row r="2">
      <c r="A2" t="inlineStr"><is><t>Alpha</t></is></c>
      <c r="B2"><v>42</v></c>
    </row>
    <row r="3">
      <c r="A3" t="inlineStr"><is><t>Beta</t></is></c>
      <c r="B3"><v>9</v></c>
    </row>
  </sheetData>
</worksheet>"#;

    make_zip(&[
        ("[Content_Types].xml", content_types),
        ("_rels/.rels", rels),
        ("xl/workbook.xml", workbook),
        ("xl/_rels/workbook.xml.rels", wb_rels),
        ("xl/worksheets/sheet1.xml", sheet1),
    ])
}

#[test]
fn test_data_code_sniffing_dotfiles_and_five_container_isolation() {
    assert_eq!(EXCLUDED_MEDIA_EXTENSIONS.len(), 18);

    let dc_set: HashSet<&str> = ALL_DATA_CODE_EXTENSIONS.iter().copied().collect();
    let vid_set: HashSet<&str> = ALL_VIDEO_EXTENSIONS.iter().copied().collect();
    let aud_set: HashSet<&str> = ALL_AUDIO_EXTENSIONS.iter().copied().collect();
    let doc_set: HashSet<&str> = ALL_DOCUMENT_EXTENSIONS.iter().copied().collect();
    let excl_set: HashSet<&str> = EXCLUDED_MEDIA_EXTENSIONS.iter().copied().collect();

    assert_eq!(dc_set.len(), ALL_DATA_CODE_EXTENSIONS.len(), "dup in ALL_DATA_CODE_EXTENSIONS");
    assert!(dc_set.is_disjoint(&aud_set), "DataCode/Audio overlap");
    assert!(dc_set.is_disjoint(&doc_set), "DataCode/Document overlap");
    assert!(dc_set.is_disjoint(&excl_set), "DataCode/Excluded overlap");

    // Only `.ts` is intentionally dual magic-gated between Video (MPEG-TS) & DataCode (TypeScript)
    let vid_overlap: Vec<&str> = dc_set.intersection(&vid_set).copied().collect();
    assert_eq!(vid_overlap, vec!["ts"], "unexpected DataCode/Video overlap: {vid_overlap:?}");

    for &ext in ALL_DATA_CODE_EXTENSIONS {
        assert!(
            DataCodeFormat::from_extension(ext).is_some(),
            "missing DataCodeFormat::from_extension for .{ext}"
        );
    }

    // 1. `.ts`: MPEG-TS -> Video, UTF-8 TypeScript -> DataCode(TypeScript)
    let mut mpeg_ts = vec![0u8; 400];
    mpeg_ts[0] = 0x47;
    mpeg_ts[188] = 0x47;
    mpeg_ts[376] = 0x47;
    let r_ts_vid = sniff_bytes(&mpeg_ts, Some(Path::new("clip.ts")));
    assert_eq!(r_ts_vid.container_kind, ContainerKind::Video);
    assert_eq!(r_ts_vid.video_format, Some(VideoFormat::Ts));

    let r_ts_code = sniff_bytes(b"export const x: number = 1;\n", Some(Path::new("mod.ts")));
    assert_eq!(r_ts_code.container_kind, ContainerKind::DataCode);
    assert_eq!(r_ts_code.data_code_format, Some(DataCodeFormat::Code(CodeLang::TypeScript)));

    // 2. `.xml`: Android VectorDrawable -> Image, generic XML -> DataCode(Xml)
    let vec_xml = br#"<vector xmlns:android="http://schemas.android.com/apk/res/android" android:width="24dp"/>"#;
    let r_vec = sniff_bytes(vec_xml, Some(Path::new("icon.xml")));
    assert_eq!(r_vec.container_kind, ContainerKind::Image);
    assert_eq!(r_vec.format, ImageFormat::VectorDrawable);

    let cfg_xml = br#"<?xml version="1.0"?><config><item key="a"/></config>"#;
    let r_xml = sniff_bytes(cfg_xml, Some(Path::new("app.xml")));
    assert_eq!(r_xml.container_kind, ContainerKind::DataCode);
    assert_eq!(r_xml.data_code_format, Some(DataCodeFormat::Xml));

    // 3. ZIP disambiguation: XLSX / ODS -> DataCode, DOCX / PPTX / EPUB / CBZ -> Document, KRA / ORA -> Image
    let xlsx_zip = make_minimal_xlsx();
    let ods_zip = make_zip(&[
        ("mimetype", b"application/vnd.oasis.opendocument.spreadsheet"),
        ("content.xml", b"<office:document-content/>"),
    ]);
    let docx_zip = make_zip(&[("word/document.xml", b"<w:document/>")]);
    let kra_zip = make_zip(&[
        ("mimetype", b"application/x-krita"),
        ("mergedimage.png", b"png"),
    ]);

    assert_eq!(
        sniff_bytes(&xlsx_zip, Some(Path::new("data.xlsx"))).data_code_format,
        Some(DataCodeFormat::Xlsx)
    );
    assert_eq!(
        sniff_bytes(&ods_zip, Some(Path::new("sheet.ods"))).data_code_format,
        Some(DataCodeFormat::Ods)
    );
    assert_eq!(
        sniff_bytes(&docx_zip, Some(Path::new("doc.docx"))).document_format,
        Some(DocumentFormat::Docx)
    );
    assert_eq!(
        sniff_bytes(&kra_zip, Some(Path::new("art.kra"))).container_kind,
        ContainerKind::Image
    );

    // 4. SQLite magic header, RTF, OLE2 .xls, dotfiles (.env, .gitignore, .editorconfig)
    let r_sql = sniff_bytes(b"SQLite format 3\0\x10\x00", Some(Path::new("unknown.ext")));
    assert_eq!(r_sql.container_kind, ContainerKind::DataCode);
    assert_eq!(r_sql.data_code_format, Some(DataCodeFormat::Sqlite));

    let r_rtf = sniff_bytes(b"{\\rtf1\\ansi Hello}", Some(Path::new("note.rtf")));
    assert_eq!(r_rtf.data_code_format, Some(DataCodeFormat::Rtf));

    let r_xls = sniff_bytes(
        &[0xD0, 0xCF, 0x11, 0xE0, 0xA1, 0xB1, 0x1A, 0xE1],
        Some(Path::new("legacy.xls")),
    );
    assert_eq!(r_xls.data_code_format, Some(DataCodeFormat::Xls));

    for dot in [".env", ".gitignore", ".editorconfig"] {
        let r_dot = sniff_bytes(b"KEY=VALUE\n", Some(Path::new(dot)));
        assert_eq!(r_dot.container_kind, ContainerKind::DataCode, "dotfile {dot}");
        assert_eq!(r_dot.data_code_format, Some(DataCodeFormat::PlainText));
    }

    // 5. All 18 excluded binary/archive/font/pseudo/MIDI formats stay rejected
    for &ext in EXCLUDED_MEDIA_EXTENSIONS {
        let name = format!("bad.{ext}");
        let res = sniff_bytes(b"opaque bytes\x00\x01", Some(Path::new(&name)));
        assert_eq!(res.format, ImageFormat::Unknown, "leaked Image .{ext}");
        assert_eq!(res.video_format, None, "leaked Video .{ext}");
        assert_eq!(res.audio_format, None, "leaked Audio .{ext}");
        assert_eq!(res.document_format, None, "leaked Document .{ext}");
        assert_eq!(res.data_code_format, None, "leaked DataCode .{ext}");
    }

    // 6. TabMeta compact & DecodeScheduler skips DataCode tabs
    assert!(std::mem::size_of::<TabMeta>() <= 320);
    let dc_tab = TabMeta::new_data_code(
        TabId(42),
        PathBuf::from("main.rs"),
        DataCodeFormat::Code(CodeLang::Rust),
    );
    assert!(dc_tab.is_data_code());
    assert!(dc_tab.data_code_state().is_some());
    let img_sched = DecodeScheduler::new();
    let img_cache = DecodedImageCache::new(1024 * 1024);
    img_sched.schedule_window(&[dc_tab], 0, &img_cache, DecodeOptions::default());
    assert!(img_sched.drain_events().is_empty());
}

#[test]
fn test_encoding_detection_and_1m_line_index_performance() {
    // 1. Encodings: UTF-8, UTF-8 BOM, UTF-16 LE, Windows-1252
    let (s, e) = decode_text_bytes(b"hello world");
    assert_eq!((s.as_str(), e.as_str()), ("hello world", "UTF-8"));

    let (s, e) = decode_text_bytes(&[0xEF, 0xBB, 0xBF, b'o', b'k']);
    assert_eq!((s.as_str(), e.as_str()), ("ok", "UTF-8 BOM"));

    let mut utf16 = vec![0xFF, 0xFE];
    for cu in "Hi!".encode_utf16() {
        utf16.extend_from_slice(&cu.to_le_bytes());
    }
    let (s, e) = decode_text_bytes(&utf16);
    assert_eq!((s.as_str(), e.as_str()), ("Hi!", "UTF-16 LE"));

    let (s, e) = decode_text_bytes(&[b'C', b'a', b'f', 0xE9]); // Latin-1/Win1252 "Cafe" + e-acute
    assert_eq!(e, "Windows-1252");
    assert_eq!(s, "Caf\u{00E9}");

    // 2. 1,000,000-line buffer O(1) indexing + slice benchmark
    let line_count = 1_000_000usize;
    let mut big = String::with_capacity(line_count * 12);
    for i in 0..line_count {
        big.push_str("row ");
        big.push_str(&i.to_string());
        big.push('\n');
    }

    let t0 = Instant::now();
    let starts = build_line_starts(&big);
    let idx_ms = t0.elapsed().as_secs_f64() * 1000.0;
    assert!(starts.len() >= line_count);

    let max_idx_ms = if cfg!(debug_assertions) { 500.0 } else { 80.0 };
    assert!(
        idx_ms < max_idx_ms,
        "1M line index too slow: {idx_ms:.2}ms (limit {max_idx_ms:.0}ms)"
    );

    let t1 = Instant::now();
    let mut sample_lines = Vec::with_capacity(50);
    for i in 500_000..500_050 {
        sample_lines.push(line_slice(&big, &starts, i));
    }
    let slice_ms = t1.elapsed().as_secs_f64() * 1000.0;
    assert_eq!(sample_lines[0], "row 500000");
    assert_eq!(sample_lines[49], "row 500049");
    assert!(slice_ms < 5.0, "O(1) slice too slow: {slice_ms:.3}ms");

    let cancel = AtomicBool::new(false);
    let hits = search_text_lines(&big, &starts, "999999", false, &cancel);
    assert_eq!(hits.len(), 1);
    assert_eq!(hits[0].line_index, Some(999_999));

    println!("INDEX_1M_OK=build:{idx_ms:.2}ms slice50:{slice_ms:.4}ms");
}

#[test]
fn test_tree_parsing_pretty_format_and_flattening() {
    // JSON
    let json = r#"{"name":"AMEBA","nested":{"a":1,"b":[true,null]}}"#;
    let j_node = parse_data_tree(DataCodeFormat::Json, json).expect("parse json");
    let exp = collect_paths_to_depth(&j_node, 1);
    let rows = flatten_visible_tree(&j_node, &exp);
    assert!(rows.iter().any(|r| r.key == "name" && r.preview == "\"AMEBA\""));
    assert!(rows.iter().any(|r| r.key == "nested" && r.expanded));
    let all_exp = collect_all_expandable_paths(&j_node);
    assert!(all_exp.contains("$.nested.b"));
    assert!(!search_tree_nodes(&j_node, "ameba", false).is_empty());

    let pretty_json = pretty_format_json_or_xml(DataCodeFormat::Json, json).expect("pretty json");
    assert!(pretty_json.contains('\n') && pretty_json.contains("  \"name\": \"AMEBA\""));

    // JSONC (comments + trailing comma + comment marker inside string preserved!)
    let jsonc = "{\n  // line comment\n  \"url\": \"https://example.com\", /* block */\n  \"ok\": true,\n}\n";
    let jc_node = parse_data_tree(DataCodeFormat::Jsonc, jsonc).expect("parse jsonc");
    assert!(matches!(jc_node, DataTreeNode::Object(ref e) if e.len() == 2));

    // JSON5
    let json5_src = "{ /* c */ unquoted: 'hello', trailing: 42, }";
    let j5_node = parse_data_tree(DataCodeFormat::Json5, json5_src).expect("parse json5");
    assert!(matches!(j5_node, DataTreeNode::Object(ref e) if e.len() == 2));

    // JSONL
    let jsonl = "{\"id\":1}\n{\"id\":2}\n";
    let jl_node = parse_data_tree(DataCodeFormat::Jsonl, jsonl).expect("parse jsonl");
    assert!(matches!(jl_node, DataTreeNode::Array(ref a) if a.len() == 2));

    // YAML
    let yaml = "service: viewer\nports:\n  - 8080\n  - 9090\n";
    let y_node = parse_data_tree(DataCodeFormat::Yaml, yaml).expect("parse yaml");
    assert!(matches!(y_node, DataTreeNode::Object(ref e) if e.len() == 2));

    // TOML
    let toml_src = "[app]\nname = \"GGU\"\nfast = true\n";
    let t_node = parse_data_tree(DataCodeFormat::Toml, toml_src).expect("parse toml");
    assert!(matches!(t_node, DataTreeNode::Object(ref e) if e.len() == 1));

    // XML + pretty XML
    let xml = r#"<root><item id="1">hello</item></root>"#;
    let x_node = parse_data_tree(DataCodeFormat::Xml, xml).expect("parse xml");
    assert!(matches!(x_node, DataTreeNode::Object(_)));
    let pretty_xml = pretty_format_json_or_xml(DataCodeFormat::Xml, xml).expect("pretty xml");
    assert!(pretty_xml.contains('\n'));

    // BSON roundtrip via temp file
    let dir = tempfile::tempdir().expect("tempdir");
    let bson_path = dir.path().join("doc.bson");
    let bson_doc = bson::doc! { "title": "AMEBA", "count": 7 };
    let mut bson_bytes = Vec::new();
    bson_doc.to_writer(&mut bson_bytes).expect("encode bson");
    std::fs::write(&bson_path, &bson_bytes).expect("write bson");
    let cancel = AtomicBool::new(false);
    let loaded_bson = load_data_code_file(&bson_path, DataCodeFormat::Bson, &cancel)
        .expect("load bson");
    assert!(loaded_bson.tree.is_some());
    assert!(loaded_bson.text.contains("AMEBA"));
    std::fs::remove_file(&bson_path).expect("delete bson immediately");
}

#[test]
fn test_csv_tsv_xlsx_and_sqlite_windowed_winerror32_safety() {
    let dir = tempfile::tempdir().expect("tempdir");

    // 1. CSV delimiter auto-detect + numeric sort + filter + RFC-4180 escaping
    let semi_csv = "name;score\nBeta;9\nAlpha;42\nGamma;100\n";
    assert_eq!(detect_csv_delimiter(semi_csv), b';');
    let sheet = parse_csv_sheet(semi_csv, "data", None, 1000).expect("parse csv");
    assert_eq!(sheet.headers, vec!["name", "score"]);
    let sorted_asc = sort_table_indices(&sheet, 1, SortDir::Asc);
    assert_eq!(sorted_asc, vec![0, 1, 2]); // numeric 9 < 42 < 100, NOT string "100" < "42" < "9"
    let filtered = filter_table_indices(&sheet, "alp");
    assert_eq!(filtered, vec![1]);
    assert_eq!(
        format_row_csv(&["a,b".into(), "c\"d".into(), "plain".into()]),
        "\"a,b\",\"c\"\"d\",plain"
    );

    // TSV
    let tsv = "k\tv\nx\t1\ny\t2\n";
    let tsv_sheet = parse_csv_sheet(tsv, "tsv", Some(b'\t'), 1000).expect("parse tsv");
    assert_eq!(tsv_sheet.rows.len(), 2);

    // 2. Minimal OOXML XLSX via calamine (in-memory Cursor, WinError 32 safe)
    let xlsx_path = dir.path().join("metrics.xlsx");
    std::fs::write(&xlsx_path, make_minimal_xlsx()).expect("write xlsx");
    let sniff_xlsx = sniff_file(&xlsx_path).expect("sniff xlsx on disk");
    assert_eq!(sniff_xlsx.data_code_format, Some(DataCodeFormat::Xlsx));
    let sheets = load_spreadsheet_sheets(&xlsx_path).expect("load xlsx");
    assert_eq!(sheets.len(), 1);
    assert_eq!(sheets[0].name, "Metrics");
    assert_eq!(sheets[0].headers, vec!["Name", "Score"]);
    assert_eq!(sheets[0].rows.len(), 2);
    assert_eq!(sheets[0].rows[0], vec!["Alpha", "42"]);
    std::fs::remove_file(&xlsx_path).expect("delete xlsx immediately");

    // 3. SQLite: create DB via rusqlite, verify read-only probe, windowed query, sort, filter,
    //    immediate delete (WinError 32 safety!), and 100k-row virtualized slice benchmark
    let db_path = dir.path().join("sample.sqlite");
    {
        let conn = rusqlite::Connection::open(&db_path).expect("create sqlite");
        conn.execute(
            "CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT, score REAL)",
            [],
        )
        .unwrap();
        conn.execute("BEGIN TRANSACTION", []).unwrap();
        {
            let mut stmt = conn
                .prepare("INSERT INTO items (id, name, score) VALUES (?1, ?2, ?3)")
                .unwrap();
            for i in 0..1_000i64 {
                stmt.execute(rusqlite::params![
                    i,
                    format!("item_{i:04}"),
                    (i as f64) * 1.5
                ])
                .unwrap();
            }
        }
        conn.execute("COMMIT", []).unwrap();
    }

    let probe = probe_sqlite(&db_path).expect("probe sqlite");
    assert_eq!(probe.tables.len(), 1);
    assert_eq!(probe.tables[0].name, "items");
    assert_eq!(probe.tables[0].row_count, 1_000);

    let win = query_sqlite_window(&db_path, "items", 10, 25, None, Some(0), SortDir::Desc)
        .expect("query window");
    assert_eq!(win.total_rows, 1_000);
    assert_eq!(win.rows.len(), 25);
    assert_eq!(win.rows[0][0], "989");
    assert!(win.is_truncated);

    let filt = query_sqlite_window(
        &db_path,
        "items",
        0,
        50,
        Some("item_004"),
        Some(0),
        SortDir::Asc,
    )
    .expect("query filtered");
    assert_eq!(filt.total_rows, 10); // item_0040..item_0049

    // Windows WinError 32 safety: immediate delete must succeed!
    std::fs::remove_file(&db_path).expect("delete sqlite immediately after read-only queries");

    // 100k-row in-memory virtualized slice benchmark (<1 ms)
    let mut big_rows = Vec::with_capacity(100_000);
    for i in 0..100_000 {
        big_rows.push(vec![i.to_string(), format!("r{i}")]);
    }
    let big_sheet = viewer_core::TableSheet {
        name: "Big".into(),
        headers: vec!["id".into(), "label".into()],
        rows: big_rows,
        total_rows: 100_000,
        is_truncated: false,
    };
    let t0 = Instant::now();
    let slice = &big_sheet.rows[50_000..50_050];
    let slice_ms = t0.elapsed().as_secs_f64() * 1000.0;
    assert_eq!(slice.len(), 50);
    assert!(slice_ms < 1.0, "100k table slice too slow: {slice_ms:.4}ms");
}

#[test]
fn test_markdown_gfm_rtf_strip_and_lazy_syntect_highlighter() {
    // 1. Markdown GFM
    let md_src = "\
# Title

Intro paragraph.

- Alpha
- Beta

> Quoted text

```rust
fn main() { println!(\"hi\"); }
```

| Col A | Col B |
| ----- | ----- |
| 1 | 2 |

---
";
    let md = parse_markdown_gfm(md_src);
    assert_eq!(md.outline.len(), 1);
    assert!(md.blocks.iter().any(|b| matches!(b, MdBlock::Heading { level: 1, text } if text == "Title")));
    assert!(md.blocks.iter().any(|b| matches!(b, MdBlock::ListItem { .. })));
    assert!(md.blocks.iter().any(|b| matches!(b, MdBlock::Blockquote(s) if s.contains("Quoted"))));
    assert!(md.blocks.iter().any(|b| matches!(b, MdBlock::CodeBlock { lang: Some(l), .. } if l == "rust")));
    assert!(md.blocks.iter().any(|b| matches!(b, MdBlock::Table { headers, rows } if headers.len() == 2 && rows.len() == 1)));
    assert!(md.blocks.iter().any(|b| matches!(b, MdBlock::Rule)));
    assert!(markdown_plain_text(&md).contains("Intro paragraph."));
    assert_eq!(search_markdown(&md, "quoted", false).len(), 1);

    // 2. RTF stripping
    let rtf = r#"{\rtf1\ansi{\fonttbl{\f0 Arial;}}Hello {\b World}\par Second line}"#;
    let plain = strip_rtf_to_plain_text(rtf);
    assert!(plain.contains("Hello World") && plain.contains("Second line"), "got: {plain:?}");

    // 3. Lazy pure-Rust syntect highlighter + 1024-line LRU cap + minified clamp
    let mut hl = SyntaxHighlighter::new();
    let toks = hl.highlight_line(
        "doc1",
        DataCodeFormat::Code(CodeLang::Rust),
        0,
        "pub fn hello() { let x = 42; // hi }",
    );
    assert!(toks.iter().any(|(k, _)| *k == SyntaxTokenKind::Keyword));
    assert!(toks.iter().any(|(k, _)| *k == SyntaxTokenKind::NumberLit));
    assert!(toks.iter().any(|(k, _)| *k == SyntaxTokenKind::Comment));

    // Minified > 4000 char line clamp
    let minified = "a".repeat(MINIFIED_LINE_CLAMP_CHARS + 500);
    let min_toks = hl.highlight_line(
        "doc1",
        DataCodeFormat::Code(CodeLang::JavaScript),
        1,
        &minified,
    );
    assert_eq!(min_toks.len(), 1);
    assert!(min_toks[0].1.ends_with(" ..."));

    // LRU cap enforcement (1024 max)
    for line in 0..1200 {
        let _ = hl.highlight_line("doc_cap", DataCodeFormat::PlainText, line, "plain");
    }
    assert!(hl.cached_lines() <= viewer_core::MAX_HIGHLIGHT_CACHE_LINES);

    // 4. Async DataCodeScheduler end-to-end
    let dir = tempfile::tempdir().expect("tempdir");
    let rs_path = dir.path().join("demo.rs");
    std::fs::write(&rs_path, "pub fn answer() -> i32 {\n    42\n}\n").expect("write demo.rs");
    let mut sched = DataCodeScheduler::new();
    sched.schedule_load(
        TabId(99),
        rs_path.clone(),
        DataCodeFormat::Code(CodeLang::Rust),
    );
    let ev = sched.recv_event().expect("loaded event");
    match ev {
        viewer_core::DataCodeEvent::Loaded {
            tab_id: TabId(99),
            result: Ok(loaded),
            ..
        } => {
            assert_eq!(loaded.outline.len(), 1);
            assert!(loaded.metadata.line_count >= 3);
        }
        other => panic!("unexpected scheduler event: {other:?}"),
    }
    std::fs::remove_file(&rs_path).expect("delete demo.rs immediately");
}
