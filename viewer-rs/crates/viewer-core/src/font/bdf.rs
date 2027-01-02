//! Pure-Rust BDF (Glyph Bitmap Distribution Format) bitmap font parser.

use std::collections::HashMap;
use std::sync::Arc;

use crate::error::{Result, ViewerError};
use crate::font::{
    BdfGlyphBitmap, FontDocument, FontFace, FontMetadata, FontMetrics, GlyphEntry, GlyphOutline,
    OutlineCmd,
};
use crate::sniff::FontFormat;

/// Parse a BDF (Adobe Glyph Bitmap Distribution Format 2.1/2.2) font file into a [`FontDocument`].
pub fn parse_bdf_font(bytes: &[u8]) -> Result<FontDocument> {
    let text = String::from_utf8_lossy(bytes);
    if !text.trim_start().starts_with("STARTFONT ") {
        return Err(ViewerError::DecodeError(
            "invalid BDF font: missing STARTFONT header".to_string(),
        ));
    }

    let mut meta = FontMetadata::default();
    let mut point_size = 16u16;
    let mut fbb_w = 0i32;
    let mut fbb_h = 0i32;
    let mut fbb_x = 0i32;
    let mut fbb_y = 0i32;
    let mut ascent: Option<i32> = None;
    let mut descent: Option<i32> = None;
    let mut x_height: Option<i32> = None;
    let mut cap_height: Option<i32> = None;
    let mut spacing = String::new();
    let mut warnings = Vec::new();

    let mut glyphs = Vec::new();
    let mut codepoint_to_glyph = HashMap::new();
    let mut bdf_bitmaps = HashMap::new();

    // Per-glyph parsing state
    let mut in_char = false;
    let mut in_bitmap = false;
    let mut cur_name = String::new();
    let mut cur_encoding: Option<i32> = None;
    let mut cur_dwidth_x: i32 = 0;
    let mut cur_bbx = (0u32, 0u32, 0i32, 0i32); // w, h, x_off, y_off
    let mut cur_rows: Vec<Vec<u8>> = Vec::new();
    let mut next_gid = 0u32;

    for raw_line in text.lines() {
        let line = raw_line.trim_end_matches('\r');
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }

        if in_bitmap {
            if trimmed == "ENDCHAR" {
                let gid = next_gid;
                next_gid += 1;
                let cp = cur_encoding.and_then(|e| {
                    if e >= 0 {
                        u32::try_from(e).ok()
                    } else {
                        None
                    }
                });
                let unicode_hex = cp.map(|c| format!("U+{c:04X}")).unwrap_or_default();
                if let Some(c) = cp {
                    codepoint_to_glyph.entry(c).or_insert(gid);
                }
                let advance = if cur_dwidth_x > 0 {
                    cur_dwidth_x as f32
                } else {
                    cur_bbx.0 as f32
                };
                let glyph_name = if cur_name.is_empty() {
                    None
                } else {
                    Some(std::mem::take(&mut cur_name))
                };
                glyphs.push(GlyphEntry {
                    glyph_id: gid,
                    codepoint: cp,
                    unicode_hex,
                    name: glyph_name,
                    advance_width: advance,
                });
                bdf_bitmaps.insert(
                    gid,
                    BdfGlyphBitmap {
                        width: cur_bbx.0,
                        height: cur_bbx.1,
                        x_offset: cur_bbx.2,
                        y_offset: cur_bbx.3,
                        dwidth_x: cur_dwidth_x,
                        rows: std::mem::take(&mut cur_rows),
                    },
                );
                in_char = false;
                in_bitmap = false;
                cur_encoding = None;
                cur_dwidth_x = 0;
                cur_bbx = (0, 0, 0, 0);
                continue;
            }
            cur_rows.push(parse_hex_row(trimmed));
            continue;
        }

        if in_char {
            if trimmed == "BITMAP" {
                in_bitmap = true;
                cur_rows.clear();
            } else if trimmed == "ENDCHAR" {
                in_char = false;
                cur_name.clear();
                cur_encoding = None;
                cur_dwidth_x = 0;
                cur_bbx = (0, 0, 0, 0);
            } else if let Some(rest) = trimmed.strip_prefix("ENCODING ") {
                cur_encoding = rest.split_whitespace().next().and_then(|s| s.parse().ok());
            } else if let Some(rest) = trimmed.strip_prefix("DWIDTH ") {
                cur_dwidth_x = rest
                    .split_whitespace()
                    .next()
                    .and_then(|s| s.parse().ok())
                    .unwrap_or(0);
            } else if let Some(rest) = trimmed.strip_prefix("BBX ") {
                let mut it = rest.split_whitespace().filter_map(|s| s.parse::<i32>().ok());
                let w = it.next().unwrap_or(0).max(0) as u32;
                let h = it.next().unwrap_or(0).max(0) as u32;
                let xo = it.next().unwrap_or(0);
                let yo = it.next().unwrap_or(0);
                cur_bbx = (w, h, xo, yo);
            }
            continue;
        }

        if let Some(rest) = trimmed.strip_prefix("STARTCHAR ") {
            in_char = true;
            cur_name = rest.trim().to_string();
            cur_encoding = None;
            cur_dwidth_x = 0;
            cur_bbx = (0, 0, 0, 0);
            cur_rows.clear();
        } else if trimmed == "STARTCHAR" {
            in_char = true;
            cur_name.clear();
        } else if let Some(rest) = trimmed.strip_prefix("FONT ") {
            let xlfd = rest.trim();
            if meta.full_name.is_empty() {
                meta.full_name = xlfd.to_string();
            }
            if meta.family.is_empty() {
                // Parse XLFD: -foundry-family-weight-slant-...
                let parts: Vec<&str> = xlfd.split('-').collect();
                if parts.len() >= 4 {
                    if !parts[1].is_empty() {
                        meta.manufacturer = parts[1].to_string();
                    }
                    if !parts[2].is_empty() {
                        meta.family = parts[2].to_string();
                    }
                    if !parts[3].is_empty() {
                        meta.subfamily = parts[3].to_string();
                    }
                }
            }
        } else if let Some(rest) = trimmed.strip_prefix("SIZE ") {
            if let Some(sz) = rest.split_whitespace().next().and_then(|s| s.parse::<u16>().ok()) {
                point_size = sz.max(1);
            }
        } else if let Some(rest) = trimmed.strip_prefix("FONTBOUNDINGBOX ") {
            let mut it = rest.split_whitespace().filter_map(|s| s.parse::<i32>().ok());
            fbb_w = it.next().unwrap_or(0);
            fbb_h = it.next().unwrap_or(0);
            fbb_x = it.next().unwrap_or(0);
            fbb_y = it.next().unwrap_or(0);
        } else if let Some(rest) = trimmed.strip_prefix("FAMILY_NAME ") {
            meta.family = unquote_bdf_str(rest);
        } else if let Some(rest) = trimmed.strip_prefix("WEIGHT_NAME ") {
            meta.subfamily = unquote_bdf_str(rest);
        } else if let Some(rest) = trimmed.strip_prefix("COPYRIGHT ") {
            meta.copyright = unquote_bdf_str(rest);
        } else if let Some(rest) = trimmed.strip_prefix("FOUNDRY ") {
            meta.manufacturer = unquote_bdf_str(rest);
        } else if let Some(rest) = trimmed.strip_prefix("SPACING ") {
            spacing = unquote_bdf_str(rest).to_ascii_uppercase();
        } else if let Some(rest) = trimmed.strip_prefix("FONT_ASCENT ") {
            ascent = rest.trim().parse().ok();
        } else if let Some(rest) = trimmed.strip_prefix("FONT_DESCENT ") {
            descent = rest.trim().parse().ok();
        } else if let Some(rest) = trimmed.strip_prefix("X_HEIGHT ") {
            x_height = rest.trim().parse().ok();
        } else if let Some(rest) = trimmed.strip_prefix("CAP_HEIGHT ") {
            cap_height = rest.trim().parse().ok();
        } else if let Some(rest) = trimmed.strip_prefix("COMMENT ") {
            if meta.description.is_empty() {
                meta.description = rest.trim().to_string();
            }
        }
    }

    if glyphs.is_empty() {
        warnings.push("BDF font contains no parsed glyphs.".to_string());
    }

    if meta.family.is_empty() {
        meta.family = if !meta.full_name.is_empty() {
            meta.full_name.clone()
        } else {
            "BDF Bitmap Font".to_string()
        };
    }
    if meta.subfamily.is_empty() {
        meta.subfamily = "Regular".to_string();
    }
    if meta.full_name.is_empty() {
        meta.full_name = format!("{} {}", meta.family, meta.subfamily);
    }

    // Sort glyphs cleanly: Unicode-mapped first (by codepoint), then unmapped (by glyph_id).
    glyphs.sort_by_key(|g| (g.codepoint.is_none(), g.codepoint.unwrap_or(u32::MAX), g.glyph_id));
    let glyph_id_to_entry: HashMap<u32, usize> = glyphs
        .iter()
        .enumerate()
        .map(|(i, g)| (g.glyph_id, i))
        .collect();

    let asc = ascent.unwrap_or((fbb_h + fbb_y).max(1)) as f32;
    let desc = -(descent.unwrap_or((-fbb_y).max(0)).abs() as f32);
    let em = (asc - desc).max(point_size as f32).max(1.0).round() as u16;
    let is_monospace = spacing == "M" || spacing == "C";
    let bbox = if fbb_w > 0 && fbb_h > 0 {
        Some([
            fbb_x as f32,
            fbb_y as f32,
            (fbb_x + fbb_w) as f32,
            (fbb_y + fbb_h) as f32,
        ])
    } else {
        None
    };

    let face_name = meta.full_name.clone();
    let face = FontFace {
        face_index: 0,
        metadata: meta,
        metrics: FontMetrics {
            units_per_em: em,
            ascender: asc,
            descender: desc,
            line_gap: 0.0,
            cap_height: cap_height.map(|v| v as f32),
            x_height: x_height.map(|v| v as f32),
            italic_angle: 0.0,
            is_monospace,
            weight_class: 400,
            glyph_count: glyphs.len() as u32,
            bbox,
        },
        axes: Vec::new(),
        named_instances: Vec::new(),
        tables: Vec::new(),
        glyphs,
        codepoint_to_glyph,
        glyph_id_to_entry,
        bdf_bitmaps,
        outline_source: "BDF".to_string(),
        skrifa_font: None,
    };

    Ok(FontDocument {
        format: FontFormat::Bdf,
        source_bytes_len: bytes.len() as u64,
        sfnt_bytes: Arc::new(Vec::new()),
        face_count: 1,
        active_face_index: 0,
        face_names: vec![face_name],
        faces: vec![face],
        warnings,
    })
}

/// Convert a packed 1-bit bitmap glyph into pixel-square vector commands so Anatomy/Outline views
/// work uniformly for `.bdf` and `.pcf` bitmap fonts too.
pub(crate) fn bitmap_to_glyph_outline(
    bm: &BdfGlyphBitmap,
    units_per_em: u16,
    glyph_id: u32,
    size_px: f32,
) -> GlyphOutline {
    let scale = if size_px > 0.0 && units_per_em > 0 {
        size_px / units_per_em as f32
    } else {
        1.0
    };
    let mut commands = Vec::new();
    let mut on_curve_pts = Vec::new();
    let mut x_min = f32::INFINITY;
    let mut y_min = f32::INFINITY;
    let mut x_max = f32::NEG_INFINITY;
    let mut y_max = f32::NEG_INFINITY;

    let top_y = bm.y_offset + bm.height as i32;
    for y in 0..bm.height {
        let mut x = 0u32;
        while x < bm.width {
            if !bm.is_set(x, y) {
                x += 1;
                continue;
            }
            // Merge horizontal runs into single crisp rectangles to keep command count minimal.
            let x_start = x;
            while x < bm.width && bm.is_set(x, y) {
                x += 1;
            }
            let x0 = (bm.x_offset + x_start as i32) as f32 * scale;
            let x1 = (bm.x_offset + x as i32) as f32 * scale;
            let y1 = (top_y - y as i32) as f32 * scale;
            let y0 = (top_y - (y + 1) as i32) as f32 * scale;
            commands.push(OutlineCmd::MoveTo([x0, y0]));
            commands.push(OutlineCmd::LineTo([x1, y0]));
            commands.push(OutlineCmd::LineTo([x1, y1]));
            commands.push(OutlineCmd::LineTo([x0, y1]));
            commands.push(OutlineCmd::Close);
            on_curve_pts.push([x0, y0]);
            on_curve_pts.push([x1, y1]);
            x_min = x_min.min(x0);
            x_max = x_max.max(x1);
            y_min = y_min.min(y0);
            y_max = y_max.max(y1);
        }
    }

    let adv = bm.dwidth_x.max(bm.width as i32) as f32 * scale;
    let bbox = if x_min.is_finite() {
        Some([x_min, y_min, x_max, y_max])
    } else {
        None
    };
    let lsb = bbox.map_or(0.0, |b| b[0]);
    let rsb = bbox.map_or(adv, |b| adv - b[2]);

    GlyphOutline {
        glyph_id,
        size_px,
        commands,
        on_curve_pts,
        off_curve_pts: Vec::new(),
        advance_width: adv,
        lsb,
        rsb,
        bbox,
    }
}

fn unquote_bdf_str(s: &str) -> String {
    let t = s.trim();
    if t.starts_with('"') && t.ends_with('"') && t.len() >= 2 {
        t[1..t.len() - 1].replace("\"\"", "\"")
    } else {
        t.to_string()
    }
}

fn parse_hex_row(hex: &str) -> Vec<u8> {
    let bytes = hex.as_bytes();
    let mut out = Vec::with_capacity(bytes.len().div_ceil(2));
    let mut i = 0;
    while i < bytes.len() {
        let hi = hex_val(bytes[i]);
        let lo = if i + 1 < bytes.len() {
            hex_val(bytes[i + 1])
        } else {
            Some(0)
        };
        if let (Some(h), Some(l)) = (hi, lo) {
            out.push((h << 4) | l);
        }
        i += 2;
    }
    out
}

fn hex_val(b: u8) -> Option<u8> {
    match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'a'..=b'f' => Some(b - b'a' + 10),
        b'A'..=b'F' => Some(b - b'A' + 10),
        _ => None,
    }
}
