use pulldown_cmark::{CodeBlockKind, Event, Options, Parser, Tag, TagEnd};
use serde::{Deserialize, Serialize};

use crate::data_code::{DataCodeOutlineItem, DataSearchHit};

/// Structural GFM Markdown block parsed via `pulldown-cmark`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub enum MdBlock {
    Heading {
        level: u8,
        text: String,
    },
    Paragraph(String),
    ListItem {
        ordered: bool,
        index: usize,
        text: String,
    },
    Blockquote(String),
    CodeBlock {
        lang: Option<String>,
        code: String,
    },
    Table {
        headers: Vec<String>,
        rows: Vec<Vec<String>>,
    },
    Rule,
}

/// Complete parsed GFM Markdown document with heading outline.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct MdDocument {
    pub blocks: Vec<MdBlock>,
    pub outline: Vec<DataCodeOutlineItem>,
}

/// Parse GitHub-Flavored Markdown (tables, strikethrough, tasklists, fenced code blocks,
/// headings, lists, blockquotes, rules) into structured [`MdBlock`] items.
pub fn parse_markdown_gfm(input: &str) -> MdDocument {
    let mut opts = Options::empty();
    opts.insert(Options::ENABLE_TABLES);
    opts.insert(Options::ENABLE_STRIKETHROUGH);
    opts.insert(Options::ENABLE_TASKLISTS);

    let parser = Parser::new_ext(input, opts);
    let mut blocks = Vec::new();
    let mut outline = Vec::new();

    let mut cur_heading_level: Option<u8> = None;
    let mut cur_text = String::new();
    let mut in_paragraph = false;
    let mut in_blockquote = false;
    let mut in_code_block = false;
    let mut code_lang: Option<String> = None;
    let mut cur_code = String::new();

    let mut list_stack: Vec<(bool, usize)> = Vec::new(); // (is_ordered, next_index)
    let mut in_item = false;
    let mut item_ordered = false;
    let mut item_index = 1usize;

    let mut in_table = false;
    let mut in_table_head = false;
    let mut table_headers: Vec<String> = Vec::new();
    let mut table_rows: Vec<Vec<String>> = Vec::new();
    let mut cur_row: Vec<String> = Vec::new();
    let mut cur_cell = String::new();
    let mut in_cell = false;

    for event in parser {
        match event {
            Event::Start(tag) => match tag {
                Tag::Heading { level, .. } => {
                    cur_heading_level = Some(level as u8);
                    cur_text.clear();
                }
                Tag::Paragraph => {
                    if !in_item && !in_blockquote {
                        in_paragraph = true;
                        cur_text.clear();
                    }
                }
                Tag::BlockQuote(_) => {
                    in_blockquote = true;
                    cur_text.clear();
                }
                Tag::List(start_num) => {
                    let ordered = start_num.is_some();
                    let next_idx = start_num.unwrap_or(1) as usize;
                    list_stack.push((ordered, next_idx));
                }
                Tag::Item => {
                    in_item = true;
                    cur_text.clear();
                    if let Some((ordered, next_idx)) = list_stack.last_mut() {
                        item_ordered = *ordered;
                        item_index = *next_idx;
                        *next_idx += 1;
                    } else {
                        item_ordered = false;
                        item_index = 1;
                    }
                }
                Tag::CodeBlock(kind) => {
                    in_code_block = true;
                    cur_code.clear();
                    code_lang = match kind {
                        CodeBlockKind::Fenced(lang) => {
                            let l = lang.trim();
                            if l.is_empty() {
                                None
                            } else {
                                Some(l.to_string())
                            }
                        }
                        CodeBlockKind::Indented => None,
                    };
                }
                Tag::Table(_) => {
                    in_table = true;
                    table_headers.clear();
                    table_rows.clear();
                }
                Tag::TableHead => {
                    in_table_head = true;
                    cur_row.clear();
                }
                Tag::TableRow => {
                    cur_row.clear();
                }
                Tag::TableCell => {
                    in_cell = true;
                    cur_cell.clear();
                }
                _ => {}
            },
            Event::End(tag_end) => match tag_end {
                TagEnd::Heading(_) => {
                    if let Some(level) = cur_heading_level.take() {
                        let text = cur_text.trim().to_string();
                        if !text.is_empty() {
                            outline.push(DataCodeOutlineItem {
                                title: text.clone(),
                                line_index: Some(blocks.len()),
                                sheet_or_table: None,
                                tree_path: None,
                                level: level.saturating_sub(1),
                            });
                            blocks.push(MdBlock::Heading { level, text });
                        }
                    }
                }
                TagEnd::Paragraph => {
                    if in_paragraph {
                        in_paragraph = false;
                        let text = cur_text.trim().to_string();
                        if !text.is_empty() {
                            blocks.push(MdBlock::Paragraph(text));
                        }
                    } else if in_blockquote && !cur_text.is_empty() {
                        cur_text.push('\n');
                    }
                }
                TagEnd::BlockQuote(_) => {
                    in_blockquote = false;
                    let text = cur_text.trim().to_string();
                    if !text.is_empty() {
                        blocks.push(MdBlock::Blockquote(text));
                    }
                }
                TagEnd::Item => {
                    in_item = false;
                    let text = cur_text.trim().to_string();
                    if !text.is_empty() {
                        blocks.push(MdBlock::ListItem {
                            ordered: item_ordered,
                            index: item_index,
                            text,
                        });
                    }
                }
                TagEnd::List(_) => {
                    let _ = list_stack.pop();
                }
                TagEnd::CodeBlock => {
                    in_code_block = false;
                    let code = cur_code.trim_end_matches('\n').to_string();
                    blocks.push(MdBlock::CodeBlock {
                        lang: code_lang.take(),
                        code,
                    });
                }
                TagEnd::TableCell => {
                    in_cell = false;
                    cur_row.push(cur_cell.trim().to_string());
                }
                TagEnd::TableHead => {
                    in_table_head = false;
                    table_headers = std::mem::take(&mut cur_row);
                }
                TagEnd::TableRow => {
                    if !in_table_head && !cur_row.is_empty() {
                        table_rows.push(std::mem::take(&mut cur_row));
                    }
                }
                TagEnd::Table => {
                    in_table = false;
                    if !table_headers.is_empty() || !table_rows.is_empty() {
                        blocks.push(MdBlock::Table {
                            headers: std::mem::take(&mut table_headers),
                            rows: std::mem::take(&mut table_rows),
                        });
                    }
                }
                _ => {}
            },
            Event::Text(t) | Event::Code(t) => {
                if in_code_block {
                    cur_code.push_str(&t);
                } else if in_table && in_cell {
                    cur_cell.push_str(&t);
                } else if cur_heading_level.is_some() || in_paragraph || in_blockquote || in_item {
                    cur_text.push_str(&t);
                }
            }
            Event::SoftBreak | Event::HardBreak => {
                if in_code_block {
                    cur_code.push('\n');
                } else if in_table && in_cell {
                    cur_cell.push(' ');
                } else if in_paragraph || in_blockquote || in_item {
                    cur_text.push('\n');
                }
            }
            Event::TaskListMarker(checked) => {
                if in_item {
                    cur_text.push_str(if checked { "[x] " } else { "[ ] " });
                }
            }
            Event::Rule => {
                blocks.push(MdBlock::Rule);
            }
            _ => {}
        }
    }

    MdDocument { blocks, outline }
}

/// Flatten a parsed [`MdDocument`] into clean copyable plain text.
pub fn markdown_plain_text(doc: &MdDocument) -> String {
    let mut out = String::new();
    for (idx, block) in doc.blocks.iter().enumerate() {
        if idx > 0 {
            out.push_str("\n\n");
        }
        append_md_block_text(block, &mut out);
    }
    out
}

/// Case-insensitive/sensitive search across rendered [`MdDocument`] blocks.
pub fn search_markdown(doc: &MdDocument, query: &str, case_sensitive: bool) -> Vec<DataSearchHit> {
    if query.is_empty() {
        return Vec::new();
    }
    let needle = if case_sensitive {
        query.to_string()
    } else {
        query.to_lowercase()
    };
    let mut hits = Vec::new();
    for (block_idx, block) in doc.blocks.iter().enumerate() {
        let mut text = String::new();
        append_md_block_text(block, &mut text);
        let hay = if case_sensitive {
            text.clone()
        } else {
            text.to_lowercase()
        };
        if let Some(pos) = hay.find(&needle) {
            let char_off = hay[..pos].chars().count();
            let chars: Vec<char> = text.chars().collect();
            let s = char_off.saturating_sub(24);
            let e = (char_off + needle.chars().count() + 40).min(chars.len());
            let snippet = chars[s..e].iter().collect::<String>().trim().to_string();
            hits.push(DataSearchHit {
                line_index: Some(block_idx),
                row_index: None,
                col_index: None,
                char_offset: char_off,
                snippet,
            });
        }
    }
    hits
}

fn append_md_block_text(block: &MdBlock, out: &mut String) {
    match block {
        MdBlock::Heading { text, .. } | MdBlock::Paragraph(text) => out.push_str(text),
        MdBlock::ListItem {
            ordered,
            index,
            text,
        } => {
            if *ordered {
                out.push_str(&format!("{index}. {text}"));
            } else {
                out.push_str(&format!("- {text}"));
            }
        }
        MdBlock::Blockquote(text) => {
            out.push_str("> ");
            out.push_str(text);
        }
        MdBlock::CodeBlock { code, .. } => out.push_str(code),
        MdBlock::Table { headers, rows } => {
            if !headers.is_empty() {
                out.push_str(&headers.join("\t"));
            }
            for row in rows {
                out.push('\n');
                out.push_str(&row.join("\t"));
            }
        }
        MdBlock::Rule => out.push_str("---"),
    }
}
