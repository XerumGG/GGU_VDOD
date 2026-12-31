use crate::buffer::DecodedImage;
use crate::decoders::standard::decode_jpeg;
use crate::error::{Result, ViewerError};
use crate::sniff::ImageFormat;

/// Pure-Rust Camera RAW fast preview extractor for `.dng`, `.cr2`, `.nef`, `.arw`, `.raf`,
/// `.orf`, and `.rw2`.
///
/// Extracts the largest embedded JPEG preview (preferring full-resolution preview over small
/// EXIF thumbnails) via RAF header offsets, TIFF/SubIFD/EXIF tag walking, and an embedded
/// JPEG stream fallback scanner.
pub fn decode_raw_preview(bytes: &[u8], format: ImageFormat) -> Result<DecodedImage> {
    let mut candidates: Vec<&[u8]> = Vec::new();

    // 1. Fujifilm RAF direct header JPEG offset (bytes 84..88 = offset BE, 88..92 = length BE)
    if format == ImageFormat::Raf && bytes.len() >= 92 && bytes.starts_with(b"FUJIFILMCCD-RAW ") {
        let offset = u32::from_be_bytes([bytes[84], bytes[85], bytes[86], bytes[87]]) as usize;
        let len = u32::from_be_bytes([bytes[88], bytes[89], bytes[90], bytes[91]]) as usize;
        if let Some(end) = offset.checked_add(len) {
            if end <= bytes.len() && bytes[offset..end].starts_with(&[0xFF, 0xD8, 0xFF]) {
                candidates.push(&bytes[offset..end]);
            }
        }
    }

    // 1b. Canon CR3 ISO-BMFF container (`PRVW` / `THMB` preview boxes inside `moov`/`uuid`/top-level)
    if format == ImageFormat::Cr3 {
        collect_cr3_jpeg_candidates(bytes, &mut candidates, 0);
    }

    // 2. TIFF / IFD / SubIFD / EXIF JPEG preview tags
    collect_tiff_jpeg_candidates(bytes, &mut candidates);

    // 3. Fallback: scan for embedded JPEG SOI..EOI streams
    if candidates.is_empty() {
        scan_embedded_jpegs(bytes, &mut candidates);
    }

    // Sort candidates largest-first so we select the full-resolution embedded preview over tiny thumbnails
    candidates.sort_by_key(|c| std::cmp::Reverse(c.len()));

    let mut last_err = None;
    for jpeg_slice in candidates {
        match decode_jpeg(jpeg_slice) {
            Ok(mut img) => {
                img.format = format;
                img.is_raw_preview = true;
                return Ok(img);
            }
            Err(e) => {
                last_err = Some(e);
            }
        }
    }

    Err(last_err.unwrap_or_else(|| {
        ViewerError::DecodeError(format!("no embedded JPEG preview found in {format:?} file"))
    }))
}

/// Walk ISO-BMFF boxes in a Canon `.cr3` container collecting `PRVW` / `THMB` JPEG payloads.
fn collect_cr3_jpeg_candidates<'a>(bytes: &'a [u8], out: &mut Vec<&'a [u8]>, depth: usize) {
    if depth > 6 {
        return;
    }
    let mut pos = 0usize;
    while pos + 8 <= bytes.len() {
        let raw_size = u32::from_be_bytes([bytes[pos], bytes[pos + 1], bytes[pos + 2], bytes[pos + 3]]) as usize;
        let box_type = &bytes[pos + 4..pos + 8];
        let (hdr_len, box_size) = if raw_size == 1 {
            if pos + 16 > bytes.len() {
                break;
            }
            let ext_size = u64::from_be_bytes([
                bytes[pos + 8],
                bytes[pos + 9],
                bytes[pos + 10],
                bytes[pos + 11],
                bytes[pos + 12],
                bytes[pos + 13],
                bytes[pos + 14],
                bytes[pos + 15],
            ]) as usize;
            (16usize, ext_size)
        } else if raw_size == 0 {
            (8usize, bytes.len() - pos)
        } else {
            (8usize, raw_size)
        };

        if box_size < hdr_len {
            break;
        }
        let Some(end) = pos.checked_add(box_size) else {
            break;
        };
        if end > bytes.len() {
            break;
        }
        let payload = &bytes[pos + hdr_len..end];

        match box_type {
            b"PRVW" | b"THMB" => {
                // Locate SOI (`FF D8 FF`) within the PRVW/THMB payload (after its 16-byte header)
                if let Some(rel) = payload
                    .windows(3)
                    .position(|w| w == [0xFF, 0xD8, 0xFF])
                {
                    let jpeg_start = &payload[rel..];
                    if let Some(eoi_end) = find_jpeg_eoi(jpeg_start, 2) {
                        out.push(&jpeg_start[..eoi_end]);
                    } else if jpeg_start.len() >= 64 {
                        out.push(jpeg_start);
                    }
                }
            }
            b"moov" | b"trak" | b"mdia" | b"minf" | b"stbl" | b"dinf" => {
                collect_cr3_jpeg_candidates(payload, out, depth + 1);
            }
            b"uuid" if payload.len() > 16 => {
                // Canon CR3 nests PRVW inside a UUID box after the 16-byte UUID identifier
                collect_cr3_jpeg_candidates(&payload[16..], out, depth + 1);
            }
            _ => {}
        }

        pos = end;
    }
}

/// Walk TIFF IFD chain (IFD0, next IFDs, SubIFDs `0x014A`, EXIF IFD `0x8769`) collecting
/// JPEG interchange (`0x0201`/`0x0202`) and JPEG strip (`0x0111`/`0x0117`) slices.
fn collect_tiff_jpeg_candidates<'a>(bytes: &'a [u8], out: &mut Vec<&'a [u8]>) {
    if bytes.len() < 8 {
        return;
    }

    // Check standard TIFF (`II\x2A\x00` / `MM\x00\x2A`), Olympus (`IIRO`/`IIRS`), Panasonic (`II\x55\x00`)
    let (little, ifd0_offset) = if bytes.starts_with(&[b'I', b'I', 0x2A, 0x00])
        || bytes.starts_with(b"IIRO")
        || bytes.starts_with(b"IIRS")
        || bytes.starts_with(&[b'I', b'I', 0x55, 0x00])
    {
        (
            true,
            u32::from_le_bytes([bytes[4], bytes[5], bytes[6], bytes[7]]) as usize,
        )
    } else if bytes.starts_with(&[b'M', b'M', 0x00, 0x2A]) {
        (
            false,
            u32::from_be_bytes([bytes[4], bytes[5], bytes[6], bytes[7]]) as usize,
        )
    } else {
        return;
    };

    let mut visited = Vec::new();
    let mut stack = vec![ifd0_offset];

    while let Some(ifd_off) = stack.pop() {
        if ifd_off == 0 || ifd_off >= bytes.len() || visited.contains(&ifd_off) || visited.len() > 32
        {
            continue;
        }
        visited.push(ifd_off);

        let Some(entry_count) = read_u16(bytes, ifd_off, little) else {
            continue;
        };

        let mut jpeg_interchange_off: Option<usize> = None;
        let mut jpeg_interchange_len: Option<usize> = None;
        let mut strip_off: Option<usize> = None;
        let mut strip_len: Option<usize> = None;
        let mut compression: Option<u32> = None;

        for i in 0..(entry_count as usize).min(512) {
            let e = ifd_off + 2 + i * 12;
            if e + 12 > bytes.len() {
                break;
            }
            let Some(tag) = read_u16(bytes, e, little) else {
                break;
            };
            let Some(field_type) = read_u16(bytes, e + 2, little) else {
                break;
            };
            let Some(count) = read_u32(bytes, e + 4, little) else {
                break;
            };

            let single_val = read_tiff_scalar(bytes, e + 8, field_type, little);

            match tag {
                0x0103 => compression = single_val,
                0x0111 => {
                    if count == 1 {
                        strip_off = single_val.map(|v| v as usize);
                    }
                }
                0x0117 => {
                    if count == 1 {
                        strip_len = single_val.map(|v| v as usize);
                    }
                }
                0x0201 => jpeg_interchange_off = single_val.map(|v| v as usize),
                0x0202 => jpeg_interchange_len = single_val.map(|v| v as usize),
                0x014A => {
                    // SubIFDs: may be 1 inline offset or array of offsets
                    if count == 1 {
                        if let Some(sub) = single_val {
                            stack.push(sub as usize);
                        }
                    } else if count <= 16 {
                        if let Some(arr_off) = read_u32(bytes, e + 8, little) {
                            for k in 0..count as usize {
                                if let Some(sub) =
                                    read_u32(bytes, arr_off as usize + k * 4, little)
                                {
                                    stack.push(sub as usize);
                                }
                            }
                        }
                    }
                }
                0x8769 => {
                    // ExifIFD
                    if let Some(sub) = single_val {
                        stack.push(sub as usize);
                    }
                }
                _ => {}
            }
        }

        // Next IFD in chain
        let next_ifd_pos = ifd_off + 2 + (entry_count as usize) * 12;
        if let Some(next_off) = read_u32(bytes, next_ifd_pos, little) {
            if next_off > 0 {
                stack.push(next_off as usize);
            }
        }

        if let (Some(off), Some(len)) = (jpeg_interchange_off, jpeg_interchange_len) {
            push_if_jpeg(bytes, off, len, out);
        }
        if let (Some(off), Some(len)) = (strip_off, strip_len) {
            // Compression 6 = old JPEG, 7 = JPEG, or simply check SOI magic
            if matches!(compression, Some(6 | 7) | None) {
                push_if_jpeg(bytes, off, len, out);
            }
        }
    }
}

fn push_if_jpeg<'a>(bytes: &'a [u8], off: usize, len: usize, out: &mut Vec<&'a [u8]>) {
    if len < 32 {
        return;
    }
    if let Some(end) = off.checked_add(len) {
        if end <= bytes.len() && bytes[off..end].starts_with(&[0xFF, 0xD8, 0xFF]) {
            out.push(&bytes[off..end]);
        }
    }
}

/// Fallback scanner finding embedded JPEG SOI (`FF D8 FF`) .. EOI (`FF D9`) segments.
fn scan_embedded_jpegs<'a>(bytes: &'a [u8], out: &mut Vec<&'a [u8]>) {
    let mut i = 0usize;
    while i + 4 < bytes.len() && out.len() < 16 {
        if bytes[i] == 0xFF
            && bytes[i + 1] == 0xD8
            && bytes[i + 2] == 0xFF
            && matches!(bytes[i + 3], 0xDB | 0xE0..=0xEF | 0xC0..=0xC4)
        {
            if let Some(end) = find_jpeg_eoi(bytes, i + 2) {
                if end - i >= 64 {
                    out.push(&bytes[i..end]);
                }
                i = end;
                continue;
            }
        }
        i += 1;
    }
}

fn find_jpeg_eoi(bytes: &[u8], start: usize) -> Option<usize> {
    let mut j = start;
    while j + 1 < bytes.len() {
        if bytes[j] == 0xFF && bytes[j + 1] == 0xD9 {
            return Some(j + 2);
        }
        j += 1;
    }
    None
}

fn read_u16(bytes: &[u8], off: usize, little: bool) -> Option<u16> {
    let s = bytes.get(off..off + 2)?;
    Some(if little {
        u16::from_le_bytes([s[0], s[1]])
    } else {
        u16::from_be_bytes([s[0], s[1]])
    })
}

fn read_u32(bytes: &[u8], off: usize, little: bool) -> Option<u32> {
    let s = bytes.get(off..off + 4)?;
    Some(if little {
        u32::from_le_bytes([s[0], s[1], s[2], s[3]])
    } else {
        u32::from_be_bytes([s[0], s[1], s[2], s[3]])
    })
}

fn read_tiff_scalar(bytes: &[u8], off: usize, field_type: u16, little: bool) -> Option<u32> {
    match field_type {
        3 => read_u16(bytes, off, little).map(|v| v as u32), // SHORT
        4 | 13 => read_u32(bytes, off, little),              // LONG / IFD
        _ => read_u32(bytes, off, little),
    }
}
