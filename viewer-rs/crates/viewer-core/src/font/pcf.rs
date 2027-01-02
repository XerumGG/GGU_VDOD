//! Pure-Rust PCF (X11 Portable Compiled Font) header, property, metrics, encoding & bitmap reader.
//!
//! Never panics on malformed or exotic PCF variants; falls back gracefully to metadata + warnings.

use std::collections::HashMap;
use std::sync::Arc;

use crate::error::{Result, ViewerError};
use crate::font::{BdfGlyphBitmap, FontDocument, FontFace, FontMetadata, FontMetrics, GlyphEntry};
use crate::sniff::FontFormat;

const PCF_PROPERTIES: u32 = 1 << 0;
const PCF_ACCELERATORS: u32 = 1 << 1;
const PCF_METRICS: u32 = 1 << 2;
const PCF_BITMAPS: u32 = 1 << 3;
const PCF_BDF_ENCODINGS: u32 = 1 << 5;
const PCF_BDF_ACCELERATORS: u32 = 1 << 8;

const PCF_COMPRESSED_METRICS: u32 = 0x0000_0100;
const PCF_BYTE_MASK: u32 = 1 << 2;
const PCF_BIT_MASK: u32 = 1 << 3;
const PCF_GLYPH_PAD_MASK: u32 = 3;

#[derive(Clone, Copy)]
struct TocEntry {
    table_type: u32,
    size: u32,
    offset: u32,
}

#[derive(Clone, Copy, Default)]
struct PcfMetric {
    left_bearing: i16,
    right_bearing: i16,
    char_width: i16,
    ascent: i16,
    descent: i16,
}

/// Parse an X11 PCF bitmap font into a [`FontDocument`].
pub fn parse_pcf_font(bytes: &[u8]) -> Result<FontDocument> {
    if bytes.len() < 8 || &bytes[0..4] != b"\x01fcp" {
        return Err(ViewerError::DecodeError(
            "invalid PCF font: missing \\x01fcp header".to_string(),
        ));
    }
    let table_count = read_u32_le(bytes, 4).unwrap_or(0) as usize;
    if table_count > 128 || 8 + table_count * 16 > bytes.len() {
        return Err(ViewerError::DecodeError(
            "invalid PCF font: truncated table directory".to_string(),
        ));
    }

    let mut toc = Vec::with_capacity(table_count);
    for i in 0..table_count {
        let off = 8 + i * 16;
        let Some(table_type) = read_u32_le(bytes, off) else {
            break;
        };
        let Some(size) = read_u32_le(bytes, off + 8) else {
            break;
        };
        let Some(offset) = read_u32_le(bytes, off + 12) else {
            break;
        };
        toc.push(TocEntry {
            table_type,
            size,
            offset,
        });
    }

    let find_table = |ty: u32| toc.iter().copied().find(|e| e.table_type == ty);
    let table_slice = |e: TocEntry| -> Option<&[u8]> {
        let start = e.offset as usize;
        let end = start.checked_add(e.size as usize)?;
        bytes.get(start..end)
    };

    let mut meta = FontMetadata::default();
    let mut warnings = Vec::new();
    let mut ascent = 12i32;
    let mut descent = -4i32;
    let mut is_monospace = false;

    if let Some(entry) = find_table(PCF_PROPERTIES) {
        if let Some(data) = table_slice(entry) {
            let props = parse_properties(data);
            if let Some(v) = props.get("FAMILY_NAME") {
                meta.family = v.clone();
            }
            if let Some(v) = props.get("WEIGHT_NAME") {
                meta.subfamily = v.clone();
            }
            if let Some(v) = props.get("FOUNDRY") {
                meta.manufacturer = v.clone();
            }
            if let Some(v) = props.get("COPYRIGHT") {
                meta.copyright = v.clone();
            }
            if let Some(v) = props.get("FONT") {
                meta.full_name = v.clone();
            }
            if let Some(v) = props.get("SPACING") {
                let sp = v.to_ascii_uppercase();
                is_monospace = sp == "M" || sp == "C";
            }
        }
    }

    if let Some(entry) = find_table(PCF_BDF_ACCELERATORS).or_else(|| find_table(PCF_ACCELERATORS))
    {
        if let Some(data) = table_slice(entry) {
            if let Some(fmt) = read_u32_le(data, 0) {
                let be = (fmt & PCF_BYTE_MASK) != 0;
                if let (Some(asc), Some(desc)) = (read_i32(data, 12, be), read_i32(data, 16, be)) {
                    ascent = asc;
                    descent = -(desc.abs());
                }
            }
        }
    }

    let metrics = find_table(PCF_METRICS)
        .and_then(table_slice)
        .map(parse_metrics)
        .unwrap_or_default();

    let encodings = find_table(PCF_BDF_ENCODINGS)
        .and_then(table_slice)
        .map(parse_encodings)
        .unwrap_or_default();

    let bitmaps = find_table(PCF_BITMAPS)
        .and_then(table_slice)
        .map(parse_bitmaps)
        .unwrap_or_default();

    if metrics.is_empty() && bitmaps.is_empty() {
        warnings.push("PCF font contains no readable metrics or bitmap table; showing metadata only.".to_string());
    }

    let count = metrics.len().max(bitmaps.len());
    let mut glyph_to_cp: HashMap<u32, u32> = HashMap::new();
    let mut codepoint_to_glyph: HashMap<u32, u32> = HashMap::new();
    for (cp, gid) in encodings {
        if (gid as usize) < count || count == 0 {
            codepoint_to_glyph.entry(cp).or_insert(gid);
            glyph_to_cp.entry(gid).or_insert(cp);
        }
    }

    let mut glyphs = Vec::with_capacity(count);
    let mut bdf_bitmaps = HashMap::new();
    for gid in 0..count as u32 {
        let cp = glyph_to_cp.get(&gid).copied();
        let unicode_hex = cp.map(|c| format!("U+{c:04X}")).unwrap_or_default();
        let m = metrics.get(gid as usize).copied().unwrap_or_default();
        let adv = m.char_width.max(0) as f32;
        glyphs.push(GlyphEntry {
            glyph_id: gid,
            codepoint: cp,
            unicode_hex,
            name: None,
            advance_width: adv,
        });
        if let Some((pad, msb_bits, raw_bm)) = bitmaps.get(gid as usize) {
            let w = (m.right_bearing - m.left_bearing).max(0) as u32;
            let h = (m.ascent + m.descent).max(0) as u32;
            if w > 0 && h > 0 {
                let row_bytes = (*pad).max(1);
                let natural_stride = (w as usize).div_ceil(8);
                let stride = natural_stride.div_ceil(row_bytes) * row_bytes;
                let mut rows = Vec::with_capacity(h as usize);
                for y in 0..h as usize {
                    let start = y * stride;
                    let end = (start + natural_stride).min(raw_bm.len());
                    if start < raw_bm.len() {
                        let mut row = raw_bm[start..end].to_vec();
                        if !*msb_bits {
                            for b in &mut row {
                                *b = b.reverse_bits();
                            }
                        }
                        rows.push(row);
                    }
                }
                bdf_bitmaps.insert(
                    gid,
                    BdfGlyphBitmap {
                        width: w,
                        height: h,
                        x_offset: m.left_bearing as i32,
                        y_offset: -(m.descent as i32),
                        dwidth_x: m.char_width as i32,
                        rows,
                    },
                );
            }
        }
    }

    glyphs.sort_by_key(|g| (g.codepoint.is_none(), g.codepoint.unwrap_or(u32::MAX), g.glyph_id));
    let glyph_id_to_entry = glyphs
        .iter()
        .enumerate()
        .map(|(i, g)| (g.glyph_id, i))
        .collect();

    if meta.family.is_empty() {
        meta.family = if !meta.full_name.is_empty() {
            meta.full_name.clone()
        } else {
            "PCF Bitmap Font".to_string()
        };
    }
    if meta.subfamily.is_empty() {
        meta.subfamily = "Regular".to_string();
    }
    if meta.full_name.is_empty() {
        meta.full_name = format!("{} {}", meta.family, meta.subfamily);
    }

    let em = (ascent - descent).max(8) as u16;
    let face_name = meta.full_name.clone();
    let face = FontFace {
        face_index: 0,
        metadata: meta,
        metrics: FontMetrics {
            units_per_em: em,
            ascender: ascent as f32,
            descender: descent as f32,
            line_gap: 0.0,
            cap_height: None,
            x_height: None,
            italic_angle: 0.0,
            is_monospace,
            weight_class: 400,
            glyph_count: glyphs.len() as u32,
            bbox: None,
        },
        axes: Vec::new(),
        named_instances: Vec::new(),
        tables: Vec::new(),
        glyphs,
        codepoint_to_glyph,
        glyph_id_to_entry,
        bdf_bitmaps,
        outline_source: "PCF".to_string(),
        skrifa_font: None,
    };

    Ok(FontDocument {
        format: FontFormat::Pcf,
        source_bytes_len: bytes.len() as u64,
        sfnt_bytes: Arc::new(Vec::new()),
        face_count: 1,
        active_face_index: 0,
        face_names: vec![face_name],
        faces: vec![face],
        warnings,
    })
}

fn parse_properties(data: &[u8]) -> HashMap<String, String> {
    let mut map = HashMap::new();
    let Some(fmt) = read_u32_le(data, 0) else {
        return map;
    };
    let be = (fmt & PCF_BYTE_MASK) != 0;
    let Some(nprops) = read_u32(data, 4, be).map(|v| v as usize) else {
        return map;
    };
    if nprops > 1024 {
        return map;
    }
    let props_start = 8usize;
    let props_end = match props_start.checked_add(nprops * 9) {
        Some(v) if v <= data.len() => v,
        _ => return map,
    };
    let padded = (props_end + 3) & !3;
    let Some(str_len) = read_u32(data, padded, be).map(|v| v as usize) else {
        return map;
    };
    let str_start = padded + 4;
    let Some(strings) = data.get(str_start..str_start.saturating_add(str_len).min(data.len()))
    else {
        return map;
    };

    for i in 0..nprops {
        let off = props_start + i * 9;
        let Some(name_off) = read_u32(data, off, be).map(|v| v as usize) else {
            break;
        };
        let is_str = data[off + 4] != 0;
        let Some(val) = read_u32(data, off + 5, be) else {
            break;
        };
        if is_str {
            if let (Some(k), Some(v)) = (cstr_at(strings, name_off), cstr_at(strings, val as usize)) {
                map.insert(k, v);
            }
        }
    }
    map
}

fn parse_metrics(data: &[u8]) -> Vec<PcfMetric> {
    let Some(fmt) = read_u32_le(data, 0) else {
        return Vec::new();
    };
    let be = (fmt & PCF_BYTE_MASK) != 0;
    if (fmt & PCF_COMPRESSED_METRICS) != 0 {
        let Some(count) = read_u16(data, 4, be).map(|v| v as usize) else {
            return Vec::new();
        };
        let mut out = Vec::with_capacity(count.min(65536));
        for i in 0..count.min(65536) {
            let off = 6 + i * 5;
            if off + 5 > data.len() {
                break;
            }
            out.push(PcfMetric {
                left_bearing: data[off] as i16 - 0x80,
                right_bearing: data[off + 1] as i16 - 0x80,
                char_width: data[off + 2] as i16 - 0x80,
                ascent: data[off + 3] as i16 - 0x80,
                descent: data[off + 4] as i16 - 0x80,
            });
        }
        out
    } else {
        let Some(count) = read_u32(data, 4, be).map(|v| v as usize) else {
            return Vec::new();
        };
        let mut out = Vec::with_capacity(count.min(65536));
        for i in 0..count.min(65536) {
            let off = 8 + i * 12;
            if off + 12 > data.len() {
                break;
            }
            out.push(PcfMetric {
                left_bearing: read_i16(data, off, be).unwrap_or(0),
                right_bearing: read_i16(data, off + 2, be).unwrap_or(0),
                char_width: read_i16(data, off + 4, be).unwrap_or(0),
                ascent: read_i16(data, off + 6, be).unwrap_or(0),
                descent: read_i16(data, off + 8, be).unwrap_or(0),
            });
        }
        out
    }
}

fn parse_encodings(data: &[u8]) -> Vec<(u32, u32)> {
    let Some(fmt) = read_u32_le(data, 0) else {
        return Vec::new();
    };
    let be = (fmt & PCF_BYTE_MASK) != 0;
    let (Some(min_b2), Some(max_b2), Some(min_b1), Some(max_b1)) = (
        read_u16(data, 4, be),
        read_u16(data, 6, be),
        read_u16(data, 8, be),
        read_u16(data, 10, be),
    ) else {
        return Vec::new();
    };
    if max_b2 < min_b2 || max_b1 < min_b1 {
        return Vec::new();
    }
    let cols = (max_b2 - min_b2 + 1) as u32;
    let rows = (max_b1 - min_b1 + 1) as u32;
    let total = cols.saturating_mul(rows).min(65536);
    let mut out = Vec::new();
    for i in 0..total {
        let off = 14 + (i as usize) * 2;
        let Some(gid) = read_u16(data, off, be) else {
            break;
        };
        if gid == 0xFFFF {
            continue;
        }
        let b1 = min_b1 as u32 + (i / cols);
        let b2 = min_b2 as u32 + (i % cols);
        let cp = (b1 << 8) | b2;
        out.push((cp, gid as u32));
    }
    out
}

fn parse_bitmaps(data: &[u8]) -> Vec<(usize, bool, Vec<u8>)> {
    let Some(fmt) = read_u32_le(data, 0) else {
        return Vec::new();
    };
    let be = (fmt & PCF_BYTE_MASK) != 0;
    let msb_bits = (fmt & PCF_BIT_MASK) != 0;
    let pad = 1usize << (fmt & PCF_GLYPH_PAD_MASK).min(3);
    let Some(glyph_count) = read_u32(data, 4, be).map(|v| v as usize) else {
        return Vec::new();
    };
    if glyph_count > 65536 {
        return Vec::new();
    }
    let offsets_start = 8usize;
    let sizes_start = match offsets_start.checked_add(glyph_count * 4) {
        Some(v) if v + 16 <= data.len() => v,
        _ => return Vec::new(),
    };
    let bitmap_start = sizes_start + 16;
    let bitmap_data = &data[bitmap_start..];
    let mut out = Vec::with_capacity(glyph_count);
    for i in 0..glyph_count {
        let start = read_u32(data, offsets_start + i * 4, be).unwrap_or(0) as usize;
        let end = if i + 1 < glyph_count {
            read_u32(data, offsets_start + (i + 1) * 4, be).unwrap_or(start as u32) as usize
        } else {
            bitmap_data.len()
        };
        if start <= end && end <= bitmap_data.len() {
            out.push((pad, msb_bits, bitmap_data[start..end].to_vec()));
        } else {
            out.push((pad, msb_bits, Vec::new()));
        }
    }
    out
}

fn cstr_at(buf: &[u8], off: usize) -> Option<String> {
    let slice = buf.get(off..)?;
    let end = slice.iter().position(|&b| b == 0).unwrap_or(slice.len());
    Some(String::from_utf8_lossy(&slice[..end]).into_owned())
}

fn read_u16(buf: &[u8], off: usize, be: bool) -> Option<u16> {
    let b = buf.get(off..off + 2)?;
    Some(if be {
        u16::from_be_bytes([b[0], b[1]])
    } else {
        u16::from_le_bytes([b[0], b[1]])
    })
}

fn read_i16(buf: &[u8], off: usize, be: bool) -> Option<i16> {
    read_u16(buf, off, be).map(|v| v as i16)
}

fn read_u32_le(buf: &[u8], off: usize) -> Option<u32> {
    read_u32(buf, off, false)
}

fn read_u32(buf: &[u8], off: usize, be: bool) -> Option<u32> {
    let b = buf.get(off..off + 4)?;
    Some(if be {
        u32::from_be_bytes([b[0], b[1], b[2], b[3]])
    } else {
        u32::from_le_bytes([b[0], b[1], b[2], b[3]])
    })
}

fn read_i32(buf: &[u8], off: usize, be: bool) -> Option<i32> {
    read_u32(buf, off, be).map(|v| v as i32)
}
