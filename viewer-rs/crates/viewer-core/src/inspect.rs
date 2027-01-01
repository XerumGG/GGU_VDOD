use std::collections::BTreeMap;
use std::fs::{self, File};
use std::io::{Cursor, Read};
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::UNIX_EPOCH;

use flate2::read::ZlibDecoder;
use rayon::prelude::*;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::buffer::{DecodedImage, PixelBuffer};
use crate::error::{Result, ViewerError};
use crate::sniff::{sniff_bytes, ImageFormat};

/// Comprehensive metadata extracted from a file + its decoded image.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ImageMetadata {
    pub format: ImageFormat,
    pub mime: String,
    pub extension_mismatch: bool,
    pub width: u32,
    pub height: u32,
    pub aspect_ratio: f64,
    pub aspect_ratio_label: String,
    pub bit_depth: u16,
    pub color_space: String,
    pub file_size: u64,
    pub modified_unix_secs: Option<u64>,
    pub frame_count: usize,
    pub page_count: usize,
    pub layers: Vec<String>,
    pub exif: BTreeMap<String, String>,
    pub png_text_chunks: BTreeMap<String, String>,
    pub ai_prompts: BTreeMap<String, String>,
}

/// 256-bin R / G / B / Luma histogram.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Histogram {
    pub r: Vec<u32>,
    pub g: Vec<u32>,
    pub b: Vec<u32>,
    pub luma: Vec<u32>,
    pub pixel_count: u64,
}

/// One swatch in a dominant color palette.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PaletteSwatch {
    pub rgb: [u8; 3],
    pub hex: String,
    pub ratio: f32,
}

/// Extract metadata (EXIF, PNG `tEXt`/`iTXt`/`zTXt`, AI generation prompt chunks, file size,
/// mtime, dimensions, aspect ratio, color space).
/// Opens, reads, and immediately closes the file handle (strict Windows `WinError 32` safety).
pub fn extract_metadata(path: &Path, decoded: Option<&DecodedImage>) -> Result<ImageMetadata> {
    let (file_size, modified_unix_secs, bytes) = {
        let meta = fs::metadata(path)?;
        let modified = meta
            .modified()
            .ok()
            .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
            .map(|d| d.as_secs());
        let data = fs::read(path)?;
        (meta.len(), modified, data)
    };

    let sniff = sniff_bytes(&bytes, Some(path));
    let exif = parse_exif_from_bytes(&bytes);
    let png_text_chunks = if matches!(sniff.format, ImageFormat::Png | ImageFormat::Apng) {
        parse_png_text_chunks(&bytes)
    } else {
        BTreeMap::new()
    };

    let ai_prompts = extract_ai_prompt_fields(&png_text_chunks, &exif);

    let (width, height, bit_depth, color_space, frame_count, page_count, layers) =
        if let Some(img) = decoded {
            let layers = match &img.buffer {
                PixelBuffer::Rgba32F { layers, .. } => layers.clone(),
                PixelBuffer::Rgba8 { .. } => Vec::new(),
            };
            (
                img.width(),
                img.height(),
                img.bit_depth,
                img.color_space.clone(),
                img.frames.len().max(1),
                img.pages.len().max(1),
                layers,
            )
        } else {
            (0, 0, 8, "Unknown".to_string(), 1, 1, Vec::new())
        };

    let aspect_ratio = if height > 0 {
        width as f64 / height as f64
    } else {
        0.0
    };
    let aspect_ratio_label = format_aspect_ratio(width, height);

    Ok(ImageMetadata {
        format: sniff.format,
        mime: sniff.mime.to_string(),
        extension_mismatch: sniff.extension_mismatch,
        width,
        height,
        aspect_ratio,
        aspect_ratio_label,
        bit_depth,
        color_space,
        file_size,
        modified_unix_secs,
        frame_count,
        page_count,
        layers,
        exif,
        png_text_chunks,
        ai_prompts,
    })
}

fn format_aspect_ratio(w: u32, h: u32) -> String {
    if w == 0 || h == 0 {
        return "0:0".to_string();
    }
    let g = gcd(w, h);
    format!("{}:{}", w / g, h / g)
}

fn gcd(mut a: u32, mut b: u32) -> u32 {
    while b != 0 {
        let t = b;
        b = a % b;
        a = t;
    }
    a.max(1)
}

fn parse_exif_from_bytes(bytes: &[u8]) -> BTreeMap<String, String> {
    let mut map = BTreeMap::new();
    let mut cursor = Cursor::new(bytes);
    let Ok(exif_data) = exif::Reader::new().read_from_container(&mut cursor) else {
        return map;
    };
    for field in exif_data.fields() {
        let key = format!("{}", field.tag);
        let val = field.display_value().with_unit(&exif_data).to_string();
        map.entry(key).or_insert(val);
    }
    map
}

/// Parse PNG `tEXt`, `zTXt`, and `iTXt` chunks directly from raw PNG bytes so we capture
/// every metadata key including Stable Diffusion / ComfyUI / NovelAI prompt payloads.
pub fn parse_png_text_chunks(bytes: &[u8]) -> BTreeMap<String, String> {
    let mut out = BTreeMap::new();
    if bytes.len() < 8 || &bytes[0..8] != b"\x89PNG\r\n\x1a\n" {
        return out;
    }

    let mut pos = 8usize;
    while pos + 12 <= bytes.len() {
        let len = u32::from_be_bytes([bytes[pos], bytes[pos + 1], bytes[pos + 2], bytes[pos + 3]])
            as usize;
        let chunk_type = &bytes[pos + 4..pos + 8];
        let data_start = pos + 8;
        let Some(data_end) = data_start.checked_add(len) else {
            break;
        };
        if data_end + 4 > bytes.len() {
            break;
        }
        let data = &bytes[data_start..data_end];

        match chunk_type {
            b"tEXt" => {
                if let Some(nul) = data.iter().position(|&b| b == 0) {
                    let key = String::from_utf8_lossy(&data[..nul]).into_owned();
                    let val = latin1_or_utf8(&data[nul + 1..]);
                    out.insert(key, val);
                }
            }
            b"zTXt" => {
                if let Some(nul) = data.iter().position(|&b| b == 0) {
                    if nul + 2 <= data.len() && data[nul + 1] == 0 {
                        let key = String::from_utf8_lossy(&data[..nul]).into_owned();
                        if let Ok(decompressed) = inflate_zlib(&data[nul + 2..]) {
                            out.insert(key, latin1_or_utf8(&decompressed));
                        }
                    }
                }
            }
            b"iTXt" => {
                if let Some((key, val)) = parse_itxt_chunk(data) {
                    out.insert(key, val);
                }
            }
            b"IEND" => break,
            _ => {}
        }

        pos = data_end + 4;
    }
    out
}

fn parse_itxt_chunk(data: &[u8]) -> Option<(String, String)> {
    // Format: keyword\0 compression_flag(1) compression_method(1) lang\0 translated_kw\0 text
    let nul1 = data.iter().position(|&b| b == 0)?;
    let key = String::from_utf8_lossy(&data[..nul1]).into_owned();
    if nul1 + 3 > data.len() {
        return None;
    }
    let comp_flag = data[nul1 + 1];
    let comp_method = data[nul1 + 2];
    let rest = &data[nul1 + 3..];
    let nul2 = rest.iter().position(|&b| b == 0)?;
    let rest2 = &rest[nul2 + 1..];
    let nul3 = rest2.iter().position(|&b| b == 0)?;
    let text_bytes = &rest2[nul3 + 1..];

    let text = if comp_flag == 1 && comp_method == 0 {
        let decompressed = inflate_zlib(text_bytes).ok()?;
        String::from_utf8_lossy(&decompressed).into_owned()
    } else {
        String::from_utf8_lossy(text_bytes).into_owned()
    };
    Some((key, text))
}

fn inflate_zlib(compressed: &[u8]) -> std::io::Result<Vec<u8>> {
    let mut decoder = ZlibDecoder::new(compressed);
    let mut out = Vec::new();
    // Cap decompressed metadata chunk at 16 MiB to guard against zip bombs
    decoder.by_ref().take(16 * 1024 * 1024).read_to_end(&mut out)?;
    Ok(out)
}

fn latin1_or_utf8(bytes: &[u8]) -> String {
    match std::str::from_utf8(bytes) {
        Ok(s) => s.to_owned(),
        Err(_) => bytes.iter().map(|&b| b as char).collect(),
    }
}

fn extract_ai_prompt_fields(
    png_chunks: &BTreeMap<String, String>,
    exif: &BTreeMap<String, String>,
) -> BTreeMap<String, String> {
    const AI_KEYS: &[&str] = &[
        "parameters",
        "prompt",
        "workflow",
        "comment",
        "description",
        "source",
        "generation_data",
        "sd-metadata",
        "usercomment",
        "imagedescription",
    ];
    let mut ai = BTreeMap::new();
    for (k, v) in png_chunks {
        let lower = k.to_ascii_lowercase();
        if AI_KEYS.iter().any(|&ak| ak == lower) {
            ai.insert(k.clone(), v.clone());
        }
    }
    for (k, v) in exif {
        let lower = k.to_ascii_lowercase();
        if AI_KEYS.iter().any(|&ak| ak == lower) && !ai.contains_key(k) {
            ai.insert(k.clone(), v.clone());
        }
    }
    ai
}

/// Compute a 256-bin R / G / B / Luma histogram in parallel using `rayon`.
pub fn compute_histogram(buffer: &PixelBuffer) -> Histogram {
    match buffer {
        PixelBuffer::Rgba8 { data, .. } => {
            let chunk_pixels = 16_384 * 4;
            let (r, g, b, luma, count) = data
                .par_chunks(chunk_pixels)
                .map(|chunk| {
                    let mut lr = [0u32; 256];
                    let mut lg = [0u32; 256];
                    let mut lb = [0u32; 256];
                    let mut ll = [0u32; 256];
                    let mut cnt = 0u64;
                    for px in chunk.as_chunks::<4>().0 {
                        let r_v = px[0];
                        let g_v = px[1];
                        let b_v = px[2];
                        // Rec.709 integer luma approximation
                        let lum =
                            ((r_v as u32 * 54 + g_v as u32 * 183 + b_v as u32 * 19) >> 8) as usize;
                        lr[r_v as usize] += 1;
                        lg[g_v as usize] += 1;
                        lb[b_v as usize] += 1;
                        ll[lum.min(255)] += 1;
                        cnt += 1;
                    }
                    (lr, lg, lb, ll, cnt)
                })
                .reduce(
                    || ([0u32; 256], [0u32; 256], [0u32; 256], [0u32; 256], 0u64),
                    |mut acc, cur| {
                        for i in 0..256 {
                            acc.0[i] += cur.0[i];
                            acc.1[i] += cur.1[i];
                            acc.2[i] += cur.2[i];
                            acc.3[i] += cur.3[i];
                        }
                        acc.4 += cur.4;
                        acc
                    },
                );
            Histogram {
                r: r.to_vec(),
                g: g.to_vec(),
                b: b.to_vec(),
                luma: luma.to_vec(),
                pixel_count: count,
            }
        }
        PixelBuffer::Rgba32F { data, .. } => {
            let chunk_pixels = 16_384 * 4;
            let to_bin = |v: f32| -> usize {
                if !v.is_finite() || v <= 0.0 {
                    0
                } else {
                    ((v.clamp(0.0, 1.0) * 255.0).round() as usize).min(255)
                }
            };
            let (r, g, b, luma, count) = data
                .par_chunks(chunk_pixels)
                .map(|chunk| {
                    let mut lr = [0u32; 256];
                    let mut lg = [0u32; 256];
                    let mut lb = [0u32; 256];
                    let mut ll = [0u32; 256];
                    let mut cnt = 0u64;
                    for px in chunk.as_chunks::<4>().0 {
                        let rb = to_bin(px[0]);
                        let gb = to_bin(px[1]);
                        let bb = to_bin(px[2]);
                        let lum = to_bin(0.2126 * px[0] + 0.7152 * px[1] + 0.0722 * px[2]);
                        lr[rb] += 1;
                        lg[gb] += 1;
                        lb[bb] += 1;
                        ll[lum] += 1;
                        cnt += 1;
                    }
                    (lr, lg, lb, ll, cnt)
                })
                .reduce(
                    || ([0u32; 256], [0u32; 256], [0u32; 256], [0u32; 256], 0u64),
                    |mut acc, cur| {
                        for i in 0..256 {
                            acc.0[i] += cur.0[i];
                            acc.1[i] += cur.1[i];
                            acc.2[i] += cur.2[i];
                            acc.3[i] += cur.3[i];
                        }
                        acc.4 += cur.4;
                        acc
                    },
                );
            Histogram {
                r: r.to_vec(),
                g: g.to_vec(),
                b: b.to_vec(),
                luma: luma.to_vec(),
                pixel_count: count,
            }
        }
    }
}

/// Extract up to `max_colors` (typically 6) dominant RGB colors via fast median-cut quantization
/// over a uniformly downsampled pixel set.
pub fn extract_palette(buffer: &PixelBuffer, max_colors: usize) -> Vec<PaletteSwatch> {
    if max_colors == 0 {
        return Vec::new();
    }
    let (w, h, rgba) = buffer.to_rgba8_preview();
    let total_pixels = (w as usize).saturating_mul(h as usize);
    if total_pixels == 0 {
        return Vec::new();
    }

    // Downsample to at most ~16,384 samples for sub-millisecond palette extraction
    let target_samples = 16_384usize;
    let stride = (total_pixels / target_samples).max(1);

    let mut samples: Vec<[u8; 3]> = Vec::with_capacity(total_pixels.min(target_samples));
    let mut i = 0usize;
    while i < total_pixels {
        let base = i * 4;
        // Skip fully transparent pixels unless all pixels are transparent
        if rgba[base + 3] > 0 {
            samples.push([rgba[base], rgba[base + 1], rgba[base + 2]]);
        }
        i += stride;
    }

    // Fallback: if every sampled pixel had A==0 (e.g. packed game mask), sample RGB directly
    if samples.is_empty() {
        let mut j = 0usize;
        while j < total_pixels {
            let base = j * 4;
            samples.push([rgba[base], rgba[base + 1], rgba[base + 2]]);
            j += stride;
        }
    }

    if samples.is_empty() {
        return Vec::new();
    }

    let sample_count = samples.len() as f32;
    let mut boxes: Vec<Vec<[u8; 3]>> = vec![samples];
    // Over-partition slightly so smaller distinct accent colors survive deduplication of
    // large near-black / near-white regions.
    let candidate_limit = max_colors.saturating_mul(4).clamp(max_colors, 32);

    while boxes.len() < candidate_limit {
        // Pick the box with the largest color range * population
        let split_idx = boxes
            .iter()
            .enumerate()
            .filter(|(_, b)| b.len() >= 2 && color_range(b).1 > 0)
            .max_by_key(|(_, b)| {
                let (_, range) = color_range(b);
                (range as u64) * (b.len() as u64)
            })
            .map(|(idx, _)| idx);

        let Some(idx) = split_idx else {
            break;
        };

        let mut bucket = boxes.swap_remove(idx);
        let (channel, _) = color_range(&bucket);
        bucket.sort_unstable_by_key(|c| c[channel]);
        let mid = bucket.len() / 2;
        let right = bucket.split_off(mid);
        if !bucket.is_empty() {
            boxes.push(bucket);
        }
        if !right.is_empty() {
            boxes.push(right);
        }
    }

    let mut candidates: Vec<(usize, [u8; 3])> = boxes
        .into_iter()
        .filter(|b| !b.is_empty())
        .map(|b| {
            let len = b.len();
            let (mut sr, mut sg, mut sb) = (0u64, 0u64, 0u64);
            for px in &b {
                sr += px[0] as u64;
                sg += px[1] as u64;
                sb += px[2] as u64;
            }
            let avg = [
                (sr / len as u64) as u8,
                (sg / len as u64) as u8,
                (sb / len as u64) as u8,
            ];
            (len, avg)
        })
        .collect();

    candidates.sort_by_key(|a| std::cmp::Reverse(a.0));

    // Minimum squared RGB Euclidean distance (24^2 = 576) to prevent duplicate near-identical swatches.
    const MIN_RGB_DIST_SQ: i32 = 24 * 24;
    let mut selected: Vec<(usize, [u8; 3])> = Vec::with_capacity(max_colors);

    for (count, rgb) in candidates {
        // Check if this candidate is within < 24 RGB Euclidean distance of any already-selected swatch
        let nearest_close = selected
            .iter()
            .enumerate()
            .filter_map(|(idx, &(_, existing))| {
                let d2 = rgb_dist_sq(rgb, existing);
                (d2 < MIN_RGB_DIST_SQ).then_some((idx, d2))
            })
            .min_by_key(|&(_, d2)| d2);

        if let Some((idx, _)) = nearest_close {
            // Merge near-duplicate population into its closest already-selected swatch
            selected[idx].0 += count;
        } else if selected.len() < max_colors {
            selected.push((count, rgb));
        }
    }

    selected.sort_by_key(|a| std::cmp::Reverse(a.0));

    selected
        .into_iter()
        .map(|(count, rgb)| PaletteSwatch {
            rgb,
            hex: format!("#{:02X}{:02X}{:02X}", rgb[0], rgb[1], rgb[2]),
            ratio: count as f32 / sample_count,
        })
        .collect()
}

fn rgb_dist_sq(a: [u8; 3], b: [u8; 3]) -> i32 {
    let dr = a[0] as i32 - b[0] as i32;
    let dg = a[1] as i32 - b[1] as i32;
    let db = a[2] as i32 - b[2] as i32;
    dr * dr + dg * dg + db * db
}

fn color_range(pixels: &[[u8; 3]]) -> (usize, u8) {
    let mut min_c = [255u8; 3];
    let mut max_c = [0u8; 3];
    for p in pixels {
        for ch in 0..3 {
            min_c[ch] = min_c[ch].min(p[ch]);
            max_c[ch] = max_c[ch].max(p[ch]);
        }
    }
    let mut best_ch = 0usize;
    let mut best_range = 0u8;
    for ch in 0..3 {
        let range = max_c[ch].saturating_sub(min_c[ch]);
        if range > best_range {
            best_range = range;
            best_ch = ch;
        }
    }
    (best_ch, best_range)
}

/// Compute a lowercase hex SHA-256 hash of `path` in 64 KiB chunks.
/// Checks `cancel` before each chunk and closes the file handle immediately upon return or cancel.
pub fn compute_sha256(path: &Path, cancel: &AtomicBool) -> Result<String> {
    if cancel.load(Ordering::Relaxed) {
        return Err(ViewerError::Cancelled);
    }

    let digest = {
        let mut file = File::open(path)?;
        let mut hasher = Sha256::new();
        let mut buf = [0u8; 64 * 1024];

        loop {
            if cancel.load(Ordering::Relaxed) {
                return Err(ViewerError::Cancelled);
            }
            let n = file.read(&mut buf)?;
            if n == 0 {
                break;
            }
            hasher.update(&buf[..n]);
        }
        hasher.finalize()
    };

    let mut hex = String::with_capacity(64);
    for byte in digest {
        use std::fmt::Write as _;
        let _ = write!(&mut hex, "{byte:02x}");
    }
    Ok(hex)
}
