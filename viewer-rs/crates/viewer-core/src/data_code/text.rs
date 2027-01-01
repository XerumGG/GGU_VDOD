use std::fs::File;
use std::io::Read;
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};

use crate::data_code::{DataCodeOutlineItem, DataSearchHit, LineEnding};
use crate::error::Result;

/// Maximum text file size read completely into memory (64 MiB).
pub const MAX_FULL_TEXT_BYTES: usize = 64 * 1024 * 1024;
/// Preview byte slice read when a text file exceeds [`MAX_FULL_TEXT_BYTES`] (16 MiB).
pub const HEAD_PREVIEW_BYTES: usize = 16 * 1024 * 1024;
/// Maximum character count passed to syntax highlighting per line (clamps minified bundles).
pub const MINIFIED_LINE_CLAMP_CHARS: usize = 4000;

/// Read a text file bounded by `max_full_bytes` (falling back to the leading `head_preview_bytes`
/// if larger), dropping the Windows file handle immediately (`WinError 32` safe).
///
/// Returns `(decoded_text, encoding_name, line_ending, total_file_bytes, is_truncated)`.
pub fn read_text_file_bounded(
    path: &Path,
    max_full_bytes: usize,
    head_preview_bytes: usize,
) -> Result<(String, String, LineEnding, u64, bool)> {
    let (bytes, total_bytes, is_truncated) = {
        let mut file = File::open(path)?;
        let total = file.metadata()?.len();
        let to_read = if total > max_full_bytes as u64 {
            head_preview_bytes
        } else {
            total as usize
        };
        let mut buf = Vec::with_capacity(to_read);
        (&mut file).take(to_read as u64).read_to_end(&mut buf)?;
        (buf, total, total > max_full_bytes as u64)
    };

    let (text, encoding) = decode_text_bytes(&bytes);
    let line_ending = detect_line_ending(&text);
    Ok((text, encoding, line_ending, total_bytes, is_truncated))
}

/// Auto-detect encoding from BOM (`UTF-8`, `UTF-16 LE/BE`, `UTF-32 LE/BE`), valid UTF-8, or
/// fall back to `Windows-1252` via `encoding_rs`.
pub fn decode_text_bytes(bytes: &[u8]) -> (String, String) {
    if bytes.is_empty() {
        return (String::new(), "UTF-8".to_string());
    }

    // UTF-8 BOM
    if let Some(rest) = bytes.strip_prefix(&[0xEF, 0xBB, 0xBF]) {
        let (cow, _, _) = encoding_rs::UTF_8.decode(rest);
        return (cow.into_owned(), "UTF-8 BOM".to_string());
    }
    // UTF-32 LE BOM (must precede UTF-16 LE check!)
    if let Some(rest) = bytes.strip_prefix(&[0xFF, 0xFE, 0x00, 0x00]) {
        return (decode_utf32(rest, true), "UTF-32 LE".to_string());
    }
    // UTF-32 BE BOM
    if let Some(rest) = bytes.strip_prefix(&[0x00, 0x00, 0xFE, 0xFF]) {
        return (decode_utf32(rest, false), "UTF-32 BE".to_string());
    }
    // UTF-16 LE BOM
    if let Some(rest) = bytes.strip_prefix(&[0xFF, 0xFE]) {
        let (cow, _, _) = encoding_rs::UTF_16LE.decode(rest);
        return (cow.into_owned(), "UTF-16 LE".to_string());
    }
    // UTF-16 BE BOM
    if let Some(rest) = bytes.strip_prefix(&[0xFE, 0xFF]) {
        let (cow, _, _) = encoding_rs::UTF_16BE.decode(rest);
        return (cow.into_owned(), "UTF-16 BE".to_string());
    }

    // Valid UTF-8
    if let Ok(utf8) = std::str::from_utf8(bytes) {
        return (utf8.to_string(), "UTF-8".to_string());
    }

    // Fallback: Windows-1252 (lossless for single-byte Western text)
    let (cow, _, _) = encoding_rs::WINDOWS_1252.decode(bytes);
    (cow.into_owned(), "Windows-1252".to_string())
}

fn decode_utf32(bytes: &[u8], little_endian: bool) -> String {
    let mut out = String::with_capacity(bytes.len() / 4);
    for chunk in bytes.as_chunks::<4>().0 {
        let cp = if little_endian {
            u32::from_le_bytes(*chunk)
        } else {
            u32::from_be_bytes(*chunk)
        };
        out.push(char::from_u32(cp).unwrap_or('\u{FFFD}'));
    }
    out
}

fn detect_line_ending(text: &str) -> LineEnding {
    let mut has_crlf = false;
    let mut has_lf = false;
    let bytes = text.as_bytes();
    let sample = &bytes[..bytes.len().min(65_536)];
    for (i, &b) in sample.iter().enumerate() {
        if b == b'\n' {
            if i > 0 && sample[i - 1] == b'\r' {
                has_crlf = true;
            } else {
                has_lf = true;
            }
            if has_crlf && has_lf {
                return LineEnding::Mixed;
            }
        }
    }
    if has_crlf {
        LineEnding::CrLf
    } else {
        LineEnding::Lf
    }
}

/// Build an O(1) line-start byte-offset index in a single linear pass over `text`.
/// Always starts with `[0]`.
pub fn build_line_starts(text: &str) -> Vec<usize> {
    let bytes = text.as_bytes();
    let mut starts = Vec::with_capacity((bytes.len() / 48).max(16));
    starts.push(0);
    for (i, &b) in bytes.iter().enumerate() {
        if b == b'\n' {
            starts.push(i + 1);
        }
    }
    starts
}

/// O(1) slice of the `line_idx`-th line (stripping trailing `\n` and `\r`).
pub fn line_slice<'a>(text: &'a str, line_starts: &[usize], line_idx: usize) -> &'a str {
    let Some(&start) = line_starts.get(line_idx) else {
        return "";
    };
    let end = line_starts
        .get(line_idx + 1)
        .copied()
        .unwrap_or(text.len())
        .min(text.len());
    if start >= end {
        return "";
    }
    let slice = &text[start..end];
    let no_nl = slice.strip_suffix('\n').unwrap_or(slice);
    no_nl.strip_suffix('\r').unwrap_or(no_nl)
}

/// Strip RTF control words and groups into readable plain text.
pub fn strip_rtf_to_plain_text(rtf: &str) -> String {
    let mut out = String::with_capacity(rtf.len() / 2);
    let bytes = rtf.as_bytes();
    let mut i = 0usize;
    let mut depth = 0i32;
    let mut skip_depth: Option<i32> = None;

    while i < bytes.len() {
        let b = bytes[i];
        match b {
            b'{' => {
                depth += 1;
                i += 1;
                // Detect ignorable destination groups (`{\*\...`, `{\fonttbl`, `{\colortbl`, `{\stylesheet`, `{\info`)
                let rest = &bytes[i..bytes.len().min(i + 20)];
                if skip_depth.is_none()
                    && (rest.starts_with(b"\\*")
                        || rest.starts_with(b"\\fonttbl")
                        || rest.starts_with(b"\\colortbl")
                        || rest.starts_with(b"\\stylesheet")
                        || rest.starts_with(b"\\info"))
                {
                    skip_depth = Some(depth);
                }
            }
            b'}' => {
                if skip_depth == Some(depth) {
                    skip_depth = None;
                }
                depth = (depth - 1).max(0);
                i += 1;
            }
            b'\\' => {
                i += 1;
                if i >= bytes.len() {
                    break;
                }
                let next = bytes[i];
                if matches!(next, b'\\' | b'{' | b'}') {
                    if skip_depth.is_none() {
                        out.push(next as char);
                    }
                    i += 1;
                } else if next == b'\'' && i + 2 < bytes.len() {
                    if skip_depth.is_none() {
                        if let Ok(hex_str) = std::str::from_utf8(&bytes[i + 1..i + 3]) {
                            if let Ok(code) = u8::from_str_radix(hex_str, 16) {
                                let single = [code];
                                let (cow, _, _) = encoding_rs::WINDOWS_1252.decode(&single);
                                out.push_str(&cow);
                            }
                        }
                    }
                    i += 3;
                } else if next == b'\n' || next == b'\r' {
                    if skip_depth.is_none() {
                        out.push('\n');
                    }
                    i += 1;
                } else if next.is_ascii_alphabetic() {
                    let word_start = i;
                    while i < bytes.len() && bytes[i].is_ascii_alphabetic() {
                        i += 1;
                    }
                    let word = &bytes[word_start..i];
                    // Optional numeric parameter (including leading '-')
                    let num_start = i;
                    if i < bytes.len() && bytes[i] == b'-' {
                        i += 1;
                    }
                    while i < bytes.len() && bytes[i].is_ascii_digit() {
                        i += 1;
                    }
                    let num_slice = &bytes[num_start..i];
                    // Single space delimiter after control word is consumed
                    if i < bytes.len() && bytes[i] == b' ' {
                        i += 1;
                    }
                    if skip_depth.is_none() {
                        match word {
                            b"par" | b"line" => out.push('\n'),
                            b"tab" => out.push('\t'),
                            b"u" => {
                                if let Ok(s) = std::str::from_utf8(num_slice) {
                                    if let Ok(val) = s.parse::<i32>() {
                                        let uval = if val < 0 {
                                            (val + 65536) as u32
                                        } else {
                                            val as u32
                                        };
                                        if let Some(ch) = char::from_u32(uval) {
                                            out.push(ch);
                                        }
                                        // Skip single fallback ANSI replacement char if present
                                        if i < bytes.len() && bytes[i] == b'?' {
                                            i += 1;
                                        }
                                    }
                                }
                            }
                            _ => {}
                        }
                    }
                } else {
                    i += 1;
                }
            }
            b'\r' | b'\n' => {
                i += 1;
            }
            _ => {
                if skip_depth.is_none() {
                    out.push(b as char);
                }
                i += 1;
            }
        }
    }

    out.trim().to_string()
}

/// Lightweight heuristic outline extractor for source code, markup, and INI/TOML files
/// (`fn`, `def`, `class`, `struct`, `impl`, `enum`, `function`, `# Heading`, `[section]`).
pub fn extract_text_outline(text: &str, line_starts: &[usize]) -> Vec<DataCodeOutlineItem> {
    let mut items = Vec::new();
    let max_scan = line_starts.len().min(50_000);
    for line_idx in 0..max_scan {
        if items.len() >= 512 {
            break;
        }
        let raw = line_slice(text, line_starts, line_idx);
        let trimmed = raw.trim();
        if trimmed.is_empty() || trimmed.len() > 200 {
            continue;
        }
        let is_match = (trimmed.starts_with('[') && trimmed.ends_with(']') && trimmed.len() > 2)
            || trimmed.starts_with("fn ")
            || trimmed.starts_with("pub fn ")
            || trimmed.starts_with("pub(crate) fn ")
            || trimmed.starts_with("async fn ")
            || trimmed.starts_with("pub async fn ")
            || trimmed.starts_with("struct ")
            || trimmed.starts_with("pub struct ")
            || trimmed.starts_with("enum ")
            || trimmed.starts_with("pub enum ")
            || trimmed.starts_with("impl ")
            || trimmed.starts_with("trait ")
            || trimmed.starts_with("pub trait ")
            || trimmed.starts_with("def ")
            || trimmed.starts_with("async def ")
            || trimmed.starts_with("class ")
            || trimmed.starts_with("export class ")
            || trimmed.starts_with("function ")
            || trimmed.starts_with("export function ")
            || trimmed.starts_with("export async function ")
            || trimmed.starts_with("func ")
            || trimmed.starts_with("sub ")
            || trimmed.starts_with("interface ")
            || trimmed.starts_with("export interface ");

        if is_match {
            let level = if raw.starts_with("    ") || raw.starts_with('\t') {
                1
            } else {
                0
            };
            let title = trimmed
                .trim_end_matches('{')
                .trim_end_matches(':')
                .trim()
                .chars()
                .take(80)
                .collect::<String>();
            items.push(DataCodeOutlineItem {
                title,
                line_index: Some(line_idx),
                sheet_or_table: None,
                tree_path: None,
                level,
            });
        }
    }
    items
}

/// Cancellable substring search over an indexed text buffer.
pub fn search_text_lines(
    text: &str,
    line_starts: &[usize],
    query: &str,
    case_sensitive: bool,
    cancel: &AtomicBool,
) -> Vec<DataSearchHit> {
    let trimmed = query;
    if trimmed.is_empty() {
        return Vec::new();
    }
    const MAX_HITS: usize = 5_000;
    let needle = if case_sensitive {
        trimmed.to_string()
    } else {
        trimmed.to_lowercase()
    };
    let mut hits = Vec::new();

    for line_idx in 0..line_starts.len() {
        if (line_idx & 0x3FF) == 0 && cancel.load(Ordering::Relaxed) {
            break;
        }
        let line = line_slice(text, line_starts, line_idx);
        if line.is_empty() {
            continue;
        }
        let haystack = if case_sensitive {
            line.to_string()
        } else {
            line.to_lowercase()
        };
        let mut search_from = 0usize;
        while let Some(rel) = haystack[search_from..].find(&needle) {
            let byte_pos = search_from + rel;
            let char_off = haystack[..byte_pos].chars().count();
            let snippet = truncate_snippet(line, char_off, needle.chars().count());
            hits.push(DataSearchHit {
                line_index: Some(line_idx),
                row_index: None,
                col_index: None,
                char_offset: char_off,
                snippet,
            });
            if hits.len() >= MAX_HITS {
                return hits;
            }
            search_from = byte_pos + needle.len().max(1);
            if search_from >= haystack.len() {
                break;
            }
        }
    }

    hits
}

fn truncate_snippet(line: &str, match_char_start: usize, match_char_len: usize) -> String {
    let chars: Vec<char> = line.chars().collect();
    let start = match_char_start.saturating_sub(28);
    let end = (match_char_start + match_char_len + 44).min(chars.len());
    chars[start..end].iter().collect::<String>().trim().to_string()
}
