use std::fs::File;
use std::io::Read;
use std::path::Path;

use quick_xml::events::Event;
use quick_xml::Reader;
use serde::{Deserialize, Serialize};

use crate::document::cbz::natural_cmp;
use crate::document::{DocumentMetadata, OutlineItem, SearchHit};
use crate::error::{Result, ViewerError};
use crate::sniff::DocumentFormat;

/// Reflowable structural block extracted from `.docx`, `.odt`, or `.pptx` files.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub enum OfficeBlock {
    Heading {
        level: u8,
        text: String,
    },
    Paragraph(String),
    ListItem(String),
    Table(Vec<Vec<String>>),
    Slide {
        index: usize,
        title: String,
        blocks: Vec<OfficeBlock>,
        notes: Option<String>,
    },
}

/// Complete parsed Office document (pure Rust, zero external binaries).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct OfficeDocument {
    pub format: DocumentFormat,
    pub metadata: DocumentMetadata,
    pub blocks: Vec<OfficeBlock>,
    pub outline: Vec<OutlineItem>,
}

impl OfficeDocument {
    /// Page or slide count (slides for `.pptx`, `1` for reflowable `.docx`/`.odt` flow).
    pub fn page_count(&self) -> usize {
        if self.format == DocumentFormat::Pptx {
            self.blocks
                .iter()
                .filter(|b| matches!(b, OfficeBlock::Slide { .. }))
                .count()
                .max(1)
        } else {
            1
        }
    }
}

/// Parse a `.docx`, `.odt`, or `.pptx` ZIP+XML document into structured [`OfficeBlock`]s,
/// metadata, and an auto-generated [`OutlineItem`] tree (`WinError 32` safe: file handle is
/// dropped immediately after reading XML entries into memory).
pub fn parse_office_document(path: &Path, format: DocumentFormat) -> Result<OfficeDocument> {
    match format {
        DocumentFormat::Docx => parse_docx(path),
        DocumentFormat::Odt => parse_odt(path),
        DocumentFormat::Pptx => parse_pptx(path),
        other => Err(ViewerError::UnsupportedFormat(format!(
            "not an Office document format: {other:?}"
        ))),
    }
}

fn read_zip_entry_string<R: Read + std::io::Seek>(
    archive: &mut zip::ZipArchive<R>,
    name: &str,
) -> Option<String> {
    let mut entry = archive.by_name(name).ok()?;
    let mut s = String::new();
    entry.read_to_string(&mut s).ok()?;
    Some(s)
}

fn parse_core_props_xml(xml: &str, format_version: &str) -> DocumentMetadata {
    let mut meta = DocumentMetadata {
        format_version: Some(format_version.to_string()),
        ..Default::default()
    };
    let mut reader = Reader::from_str(xml);
    let mut buf = Vec::new();
    let mut active_tag: Option<Vec<u8>> = None;

    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref e)) => {
                active_tag = Some(e.local_name().as_ref().to_vec());
            }
            Ok(Event::Text(ref e)) => {
                if let Some(ref tag) = active_tag {
                    let val = e.unescape().unwrap_or_default().trim().to_string();
                    if !val.is_empty() {
                        match tag.as_slice() {
                            b"title" => meta.title = Some(val),
                            b"creator" => meta.author = Some(val),
                            b"subject" => meta.subject = Some(val),
                            b"generator" => meta.creator = Some(val),
                            _ => {}
                        }
                    }
                }
            }
            Ok(Event::End(_)) => active_tag = None,
            Ok(Event::Eof) | Err(_) => break,
            _ => {}
        }
        buf.clear();
    }
    meta
}

fn parse_docx(path: &Path) -> Result<OfficeDocument> {
    let (doc_xml, core_xml) = {
        let file = File::open(path)?;
        let mut archive = zip::ZipArchive::new(file)
            .map_err(|e| ViewerError::DecodeError(format!("invalid DOCX zip: {e}")))?;
        let doc = read_zip_entry_string(&mut archive, "word/document.xml").ok_or_else(|| {
            ViewerError::DecodeError("DOCX missing word/document.xml".into())
        })?;
        let core = read_zip_entry_string(&mut archive, "docProps/core.xml");
        (doc, core)
    };

    let mut metadata = core_xml
        .as_deref()
        .map(|x| parse_core_props_xml(x, "DOCX"))
        .unwrap_or_else(|| DocumentMetadata {
            format_version: Some("DOCX".to_string()),
            ..Default::default()
        });
    if metadata.title.is_none() {
        metadata.title = path
            .file_stem()
            .and_then(|s| s.to_str())
            .map(ToString::to_string);
    }

    let mut blocks: Vec<OfficeBlock> = Vec::new();
    let mut reader = Reader::from_str(&doc_xml);
    let mut buf = Vec::new();

    let mut in_table = false;
    let mut cur_table: Vec<Vec<String>> = Vec::new();
    let mut cur_row: Vec<String> = Vec::new();
    let mut in_cell = false;
    let mut cur_cell = String::new();

    let mut in_p = false;
    let mut cur_p_text = String::new();
    let mut cur_heading_level: Option<u8> = None;
    let mut cur_is_list = false;
    let mut in_text_run = false;

    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref e)) => match e.local_name().as_ref() {
                b"tbl" => {
                    in_table = true;
                    cur_table.clear();
                }
                b"tr" if in_table => {
                    cur_row.clear();
                }
                b"tc" if in_table => {
                    in_cell = true;
                    cur_cell.clear();
                }
                b"p" => {
                    in_p = true;
                    cur_p_text.clear();
                    cur_heading_level = None;
                    cur_is_list = false;
                }
                b"pStyle" if in_p => {
                    cur_heading_level = extract_docx_heading_level(e, reader.decoder());
                }
                b"numPr" if in_p => {
                    cur_is_list = true;
                }
                b"t" if in_p => {
                    in_text_run = true;
                }
                _ => {}
            },
            Ok(Event::Empty(ref e)) => match e.local_name().as_ref() {
                b"pStyle" if in_p => {
                    cur_heading_level = extract_docx_heading_level(e, reader.decoder());
                }
                b"numPr" if in_p => {
                    cur_is_list = true;
                }
                b"tab" if in_p => cur_p_text.push('\t'),
                b"br" | b"cr" if in_p => cur_p_text.push('\n'),
                _ => {}
            },
            Ok(Event::Text(ref e)) if in_text_run => {
                if let Ok(t) = e.unescape() {
                    cur_p_text.push_str(&t);
                }
            }
            Ok(Event::End(ref e)) => match e.local_name().as_ref() {
                b"t" => in_text_run = false,
                b"p" if in_p => {
                    in_p = false;
                    let text = cur_p_text.trim().to_string();
                    if !text.is_empty() {
                        if in_cell {
                            if !cur_cell.is_empty() {
                                cur_cell.push('\n');
                            }
                            cur_cell.push_str(&text);
                        } else if let Some(level) = cur_heading_level {
                            blocks.push(OfficeBlock::Heading { level, text });
                        } else if cur_is_list {
                            blocks.push(OfficeBlock::ListItem(text));
                        } else {
                            blocks.push(OfficeBlock::Paragraph(text));
                        }
                    }
                }
                b"tc" if in_table && in_cell => {
                    in_cell = false;
                    cur_row.push(cur_cell.trim().to_string());
                }
                b"tr" if in_table => {
                    if !cur_row.is_empty() {
                        cur_table.push(std::mem::take(&mut cur_row));
                    }
                }
                b"tbl" if in_table => {
                    in_table = false;
                    if !cur_table.is_empty() {
                        blocks.push(OfficeBlock::Table(std::mem::take(&mut cur_table)));
                    }
                }
                _ => {}
            },
            Ok(Event::Eof) | Err(_) => break,
            _ => {}
        }
        buf.clear();
    }

    let outline = build_outline_from_blocks(&blocks);
    metadata.page_count = 1;
    Ok(OfficeDocument {
        format: DocumentFormat::Docx,
        metadata,
        blocks,
        outline,
    })
}

fn extract_docx_heading_level(
    e: &quick_xml::events::BytesStart<'_>,
    decoder: quick_xml::Decoder,
) -> Option<u8> {
    for attr in e.attributes().flatten() {
        if attr.key.local_name().as_ref() == b"val" {
            let val = attr
                .decode_and_unescape_value(decoder)
                .unwrap_or_default()
                .to_ascii_lowercase();
            let compact: String = val.chars().filter(|c| !c.is_whitespace()).collect();
            if compact == "title" || compact == "heading1" || compact == "h1" {
                return Some(1);
            }
            if compact == "subtitle" || compact == "heading2" || compact == "h2" {
                return Some(2);
            }
            if compact == "heading3" || compact == "h3" {
                return Some(3);
            }
            if compact == "heading4" || compact == "h4" {
                return Some(4);
            }
            if let Some(rest) = compact.strip_prefix("heading") {
                if let Ok(n) = rest.parse::<u8>() {
                    return Some(n.clamp(1, 4));
                }
            }
        }
    }
    None
}

fn parse_odt(path: &Path) -> Result<OfficeDocument> {
    let (content_xml, meta_xml) = {
        let file = File::open(path)?;
        let mut archive = zip::ZipArchive::new(file)
            .map_err(|e| ViewerError::DecodeError(format!("invalid ODT zip: {e}")))?;
        let content = read_zip_entry_string(&mut archive, "content.xml")
            .ok_or_else(|| ViewerError::DecodeError("ODT missing content.xml".into()))?;
        let meta = read_zip_entry_string(&mut archive, "meta.xml");
        (content, meta)
    };

    let mut metadata = meta_xml
        .as_deref()
        .map(|x| parse_core_props_xml(x, "ODT"))
        .unwrap_or_else(|| DocumentMetadata {
            format_version: Some("ODT".to_string()),
            ..Default::default()
        });
    if metadata.title.is_none() {
        metadata.title = path
            .file_stem()
            .and_then(|s| s.to_str())
            .map(ToString::to_string);
    }

    let mut blocks: Vec<OfficeBlock> = Vec::new();
    let mut reader = Reader::from_str(&content_xml);
    let mut buf = Vec::new();

    let mut in_body = false;
    let mut in_table = false;
    let mut cur_table: Vec<Vec<String>> = Vec::new();
    let mut cur_row: Vec<String> = Vec::new();
    let mut in_cell = false;
    let mut cur_cell = String::new();
    let mut list_item_depth = 0usize;

    let mut in_text_elem = false;
    let mut cur_heading_level: Option<u8> = None;
    let mut cur_text = String::new();

    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref e)) => match e.local_name().as_ref() {
                b"text" => in_body = true,
                b"table" if in_body => {
                    in_table = true;
                    cur_table.clear();
                }
                b"table-row" if in_table => cur_row.clear(),
                b"table-cell" if in_table => {
                    in_cell = true;
                    cur_cell.clear();
                }
                b"list-item" if in_body => list_item_depth += 1,
                b"h" if in_body => {
                    in_text_elem = true;
                    cur_text.clear();
                    let mut lvl = 1u8;
                    for attr in e.attributes().flatten() {
                        if attr.key.local_name().as_ref() == b"outline-level" {
                            if let Ok(n) = attr
                                .decode_and_unescape_value(reader.decoder())
                                .unwrap_or_default()
                                .parse::<u8>()
                            {
                                lvl = n.clamp(1, 4);
                            }
                        }
                    }
                    cur_heading_level = Some(lvl);
                }
                b"p" if in_body => {
                    in_text_elem = true;
                    cur_text.clear();
                    cur_heading_level = None;
                }
                _ => {}
            },
            Ok(Event::Empty(ref e)) if in_text_elem => match e.local_name().as_ref() {
                b"s" => cur_text.push(' '),
                b"tab" => cur_text.push('\t'),
                b"line-break" => cur_text.push('\n'),
                _ => {}
            },
            Ok(Event::Text(ref e)) if in_text_elem => {
                if let Ok(t) = e.unescape() {
                    cur_text.push_str(&t);
                }
            }
            Ok(Event::End(ref e)) => match e.local_name().as_ref() {
                b"text" => in_body = false,
                b"list-item" => list_item_depth = list_item_depth.saturating_sub(1),
                b"h" | b"p" if in_text_elem => {
                    in_text_elem = false;
                    let text = cur_text.trim().to_string();
                    if !text.is_empty() {
                        if in_cell {
                            if !cur_cell.is_empty() {
                                cur_cell.push('\n');
                            }
                            cur_cell.push_str(&text);
                        } else if let Some(level) = cur_heading_level {
                            blocks.push(OfficeBlock::Heading { level, text });
                        } else if list_item_depth > 0 {
                            blocks.push(OfficeBlock::ListItem(text));
                        } else {
                            blocks.push(OfficeBlock::Paragraph(text));
                        }
                    }
                }
                b"table-cell" if in_table && in_cell => {
                    in_cell = false;
                    cur_row.push(cur_cell.trim().to_string());
                }
                b"table-row" if in_table => {
                    if !cur_row.is_empty() {
                        cur_table.push(std::mem::take(&mut cur_row));
                    }
                }
                b"table" if in_table => {
                    in_table = false;
                    if !cur_table.is_empty() {
                        blocks.push(OfficeBlock::Table(std::mem::take(&mut cur_table)));
                    }
                }
                _ => {}
            },
            Ok(Event::Eof) | Err(_) => break,
            _ => {}
        }
        buf.clear();
    }

    let outline = build_outline_from_blocks(&blocks);
    metadata.page_count = 1;
    Ok(OfficeDocument {
        format: DocumentFormat::Odt,
        metadata,
        blocks,
        outline,
    })
}

fn parse_pptx(path: &Path) -> Result<OfficeDocument> {
    let (slide_xmls, core_xml) = {
        let file = File::open(path)?;
        let mut archive = zip::ZipArchive::new(file)
            .map_err(|e| ViewerError::DecodeError(format!("invalid PPTX zip: {e}")))?;
        let core = read_zip_entry_string(&mut archive, "docProps/core.xml");

        let mut slide_names: Vec<String> = Vec::new();
        for i in 0..archive.len() {
            if let Ok(entry) = archive.by_index_raw(i) {
                let name = entry.name().to_string();
                let lower = name.to_ascii_lowercase();
                if lower.starts_with("ppt/slides/slide") && lower.ends_with(".xml") {
                    slide_names.push(name);
                }
            }
        }
        slide_names.sort_by(|a, b| natural_cmp(a, b));

        let mut slides_raw = Vec::with_capacity(slide_names.len());
        for slide_name in slide_names {
            if let Some(sxml) = read_zip_entry_string(&mut archive, &slide_name) {
                // Match paired speaker notes: `ppt/slides/slideN.xml` -> `ppt/notesSlides/notesSlideN.xml`
                let stem_num = slide_name
                    .rsplit('/')
                    .next()
                    .and_then(|f| f.strip_prefix("slide"))
                    .and_then(|r| r.strip_suffix(".xml"))
                    .unwrap_or("");
                let notes_name = format!("ppt/notesSlides/notesSlide{stem_num}.xml");
                let nxml = read_zip_entry_string(&mut archive, &notes_name);
                slides_raw.push((sxml, nxml));
            }
        }
        (slides_raw, core)
    };

    let mut metadata = core_xml
        .as_deref()
        .map(|x| parse_core_props_xml(x, "PPTX"))
        .unwrap_or_else(|| DocumentMetadata {
            format_version: Some("PPTX".to_string()),
            ..Default::default()
        });
    if metadata.title.is_none() {
        metadata.title = path
            .file_stem()
            .and_then(|s| s.to_str())
            .map(ToString::to_string);
    }

    let mut blocks = Vec::with_capacity(slide_xmls.len());
    let mut outline = Vec::with_capacity(slide_xmls.len());

    for (idx, (sxml, nxml)) in slide_xmls.iter().enumerate() {
        let (title, slide_blocks) = parse_pptx_slide_xml(sxml, idx);
        let notes = nxml.as_deref().and_then(parse_pptx_notes_xml);
        outline.push(OutlineItem {
            title: title.clone(),
            page_index: idx,
            level: 0,
            children: Vec::new(),
        });
        blocks.push(OfficeBlock::Slide {
            index: idx,
            title,
            blocks: slide_blocks,
            notes,
        });
    }

    metadata.page_count = blocks.len().max(1);
    Ok(OfficeDocument {
        format: DocumentFormat::Pptx,
        metadata,
        blocks,
        outline,
    })
}

fn parse_pptx_slide_xml(xml: &str, slide_index: usize) -> (String, Vec<OfficeBlock>) {
    let mut reader = Reader::from_str(xml);
    let mut buf = Vec::new();

    let mut title: Option<String> = None;
    let mut blocks: Vec<OfficeBlock> = Vec::new();

    let mut in_sp = false;
    let mut sp_is_title = false;
    let mut sp_paras: Vec<String> = Vec::new();

    let mut in_table = false;
    let mut cur_table: Vec<Vec<String>> = Vec::new();
    let mut cur_row: Vec<String> = Vec::new();
    let mut in_cell = false;
    let mut cur_cell = String::new();

    let mut in_p = false;
    let mut cur_p = String::new();
    let mut in_t = false;

    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref e)) => match e.local_name().as_ref() {
                b"sp" => {
                    in_sp = true;
                    sp_is_title = false;
                    sp_paras.clear();
                }
                b"ph" if in_sp => {
                    if is_pptx_title_placeholder(e, reader.decoder()) {
                        sp_is_title = true;
                    }
                }
                b"tbl" => {
                    in_table = true;
                    cur_table.clear();
                }
                b"tr" if in_table => cur_row.clear(),
                b"tc" if in_table => {
                    in_cell = true;
                    cur_cell.clear();
                }
                b"p" => {
                    in_p = true;
                    cur_p.clear();
                }
                b"t" if in_p => in_t = true,
                _ => {}
            },
            Ok(Event::Empty(ref e)) => match e.local_name().as_ref() {
                b"ph" if in_sp => {
                    if is_pptx_title_placeholder(e, reader.decoder()) {
                        sp_is_title = true;
                    }
                }
                b"br" if in_p => cur_p.push('\n'),
                b"tab" if in_p => cur_p.push('\t'),
                _ => {}
            },
            Ok(Event::Text(ref e)) if in_t => {
                if let Ok(t) = e.unescape() {
                    cur_p.push_str(&t);
                }
            }
            Ok(Event::End(ref e)) => match e.local_name().as_ref() {
                b"t" => in_t = false,
                b"p" if in_p => {
                    in_p = false;
                    let text = cur_p.trim().to_string();
                    if !text.is_empty() {
                        if in_cell {
                            if !cur_cell.is_empty() {
                                cur_cell.push('\n');
                            }
                            cur_cell.push_str(&text);
                        } else if in_sp {
                            sp_paras.push(text);
                        }
                    }
                }
                b"sp" if in_sp => {
                    in_sp = false;
                    if sp_is_title && !sp_paras.is_empty() && title.is_none() {
                        title = Some(sp_paras.join(" "));
                    } else {
                        for line in sp_paras.drain(..) {
                            blocks.push(OfficeBlock::ListItem(line));
                        }
                    }
                }
                b"tc" if in_table && in_cell => {
                    in_cell = false;
                    cur_row.push(cur_cell.trim().to_string());
                }
                b"tr" if in_table => {
                    if !cur_row.is_empty() {
                        cur_table.push(std::mem::take(&mut cur_row));
                    }
                }
                b"tbl" if in_table => {
                    in_table = false;
                    if !cur_table.is_empty() {
                        blocks.push(OfficeBlock::Table(std::mem::take(&mut cur_table)));
                    }
                }
                _ => {}
            },
            Ok(Event::Eof) | Err(_) => break,
            _ => {}
        }
        buf.clear();
    }

    let final_title = title.unwrap_or_else(|| format!("Slide {}", slide_index + 1));
    (final_title, blocks)
}

fn is_pptx_title_placeholder(
    e: &quick_xml::events::BytesStart<'_>,
    decoder: quick_xml::Decoder,
) -> bool {
    for attr in e.attributes().flatten() {
        if attr.key.local_name().as_ref() == b"type" {
            let val = attr
                .decode_and_unescape_value(decoder)
                .unwrap_or_default()
                .to_ascii_lowercase();
            if val == "title" || val == "ctrtitle" {
                return true;
            }
        }
    }
    false
}

fn parse_pptx_notes_xml(xml: &str) -> Option<String> {
    let mut reader = Reader::from_str(xml);
    let mut buf = Vec::new();
    let mut lines: Vec<String> = Vec::new();
    let mut cur = String::new();
    let mut in_p = false;
    let mut in_t = false;
    let mut skip_shape = false;

    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref e)) => match e.local_name().as_ref() {
                b"sp" => skip_shape = false,
                b"ph" => {
                    for attr in e.attributes().flatten() {
                        if attr.key.local_name().as_ref() == b"type" {
                            let v = attr
                                .decode_and_unescape_value(reader.decoder())
                                .unwrap_or_default()
                                .to_ascii_lowercase();
                            if v == "sldnum" || v == "sldimg" {
                                skip_shape = true;
                            }
                        }
                    }
                }
                b"p" if !skip_shape => {
                    in_p = true;
                    cur.clear();
                }
                b"t" if in_p => in_t = true,
                _ => {}
            },
            Ok(Event::Empty(ref e)) if e.local_name().as_ref() == b"ph" => {
                for attr in e.attributes().flatten() {
                    if attr.key.local_name().as_ref() == b"type" {
                        let v = attr
                            .decode_and_unescape_value(reader.decoder())
                            .unwrap_or_default()
                            .to_ascii_lowercase();
                        if v == "sldnum" || v == "sldimg" {
                            skip_shape = true;
                        }
                    }
                }
            }
            Ok(Event::Text(ref e)) if in_t => {
                if let Ok(t) = e.unescape() {
                    cur.push_str(&t);
                }
            }
            Ok(Event::End(ref e)) => match e.local_name().as_ref() {
                b"t" => in_t = false,
                b"p" if in_p => {
                    in_p = false;
                    let trimmed = cur.trim().to_string();
                    if !trimmed.is_empty() {
                        lines.push(trimmed);
                    }
                }
                _ => {}
            },
            Ok(Event::Eof) | Err(_) => break,
            _ => {}
        }
        buf.clear();
    }

    if lines.is_empty() {
        None
    } else {
        Some(lines.join("\n"))
    }
}

fn build_outline_from_blocks(blocks: &[OfficeBlock]) -> Vec<OutlineItem> {
    let mut out = Vec::new();
    for (idx, block) in blocks.iter().enumerate() {
        if let OfficeBlock::Heading { level, text } = block {
            out.push(OutlineItem {
                title: text.clone(),
                page_index: idx,
                level: level.saturating_sub(1),
                children: Vec::new(),
            });
        }
    }
    out
}

/// Case-insensitive full-document search over parsed [`OfficeDocument`] blocks.
pub fn search_office_document(doc: &OfficeDocument, query: &str) -> Vec<SearchHit> {
    let trimmed = query.trim();
    if trimmed.is_empty() {
        return Vec::new();
    }
    let needle = trimmed.to_lowercase();
    let mut hits = Vec::new();

    for (idx, block) in doc.blocks.iter().enumerate() {
        match block {
            OfficeBlock::Slide {
                index,
                title,
                blocks,
                notes,
            } => {
                let mut combined = String::new();
                combined.push_str(title);
                for b in blocks {
                    combined.push('\n');
                    append_block_plain_text(b, &mut combined);
                }
                if let Some(n) = notes {
                    combined.push('\n');
                    combined.push_str(n);
                }
                collect_office_text_hits(&combined, &needle, *index, idx, &mut hits);
            }
            other => {
                let mut text = String::new();
                append_block_plain_text(other, &mut text);
                collect_office_text_hits(&text, &needle, 0, idx, &mut hits);
            }
        }
    }

    hits
}

fn collect_office_text_hits(
    text: &str,
    needle_lower: &str,
    page_index: usize,
    block_index: usize,
    out: &mut Vec<SearchHit>,
) {
    let orig_chars: Vec<char> = text.chars().collect();
    let needle_chars: Vec<char> = needle_lower.chars().collect();
    let nlen = needle_chars.len();
    if nlen == 0 {
        return;
    }

    let mut lower_chars = Vec::with_capacity(orig_chars.len());
    let mut orig_map = Vec::with_capacity(orig_chars.len());
    for (idx, &ch) in orig_chars.iter().enumerate() {
        for lc in ch.to_lowercase() {
            lower_chars.push(lc);
            orig_map.push(idx);
        }
    }

    let mut i = 0usize;
    while i + nlen <= lower_chars.len() {
        if lower_chars[i..i + nlen] == needle_chars[..] {
            let start = orig_map[i].saturating_sub(24);
            let end = (orig_map[i + nlen - 1] + 25).min(orig_chars.len());
            let snippet: String = orig_chars[start..end].iter().collect();
            out.push(SearchHit {
                page_index,
                snippet: snippet.trim().to_string(),
                boxes: Vec::new(),
                block_index: Some(block_index),
            });
            i += nlen;
        } else {
            i += 1;
        }
    }
}

/// Flatten an [`OfficeDocument`] into clean copyable plain text.
pub fn office_plain_text(doc: &OfficeDocument) -> String {
    let mut out = String::new();
    for (idx, block) in doc.blocks.iter().enumerate() {
        if idx > 0 {
            out.push_str("\n\n");
        }
        append_block_plain_text(block, &mut out);
    }
    out
}

fn append_block_plain_text(block: &OfficeBlock, out: &mut String) {
    match block {
        OfficeBlock::Heading { text, .. } | OfficeBlock::Paragraph(text) => {
            out.push_str(text);
        }
        OfficeBlock::ListItem(text) => {
            out.push_str("- ");
            out.push_str(text);
        }
        OfficeBlock::Table(rows) => {
            for (r_idx, row) in rows.iter().enumerate() {
                if r_idx > 0 {
                    out.push('\n');
                }
                out.push_str(&row.join("\t"));
            }
        }
        OfficeBlock::Slide {
            index,
            title,
            blocks,
            notes,
        } => {
            out.push_str(&format!("Slide {}: {}", index + 1, title));
            for b in blocks {
                out.push('\n');
                append_block_plain_text(b, out);
            }
            if let Some(n) = notes {
                out.push_str("\nNotes: ");
                out.push_str(n);
            }
        }
    }
}
