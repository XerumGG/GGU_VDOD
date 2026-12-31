use std::io::{Cursor, Read};

use base64::Engine;
use serde_json::Value;
use zip::ZipArchive;

use crate::buffer::{DecodedImage, FrameData, PixelBuffer};
use crate::decoders::standard::decode_png_or_apng;
use crate::error::{Result, ViewerError};
use crate::sniff::ImageFormat;

/// Canonical first 16 bytes of every valid PNG file (`\x89PNG\r\n\x1a\n` + 13-byte `IHDR` chunk header).
/// RPG Maker MV / MZ `.rpgmvp` / `.png_` files prepend a 16-byte `RPGMV` header and XOR-mask
/// only these exact 16 bytes with the project's encryption key.
const CANONICAL_PNG_IHDR_PREFIX: [u8; 16] = [
    0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A, 0x00, 0x00, 0x00, 0x0D, 0x49, 0x48, 0x44, 0x52,
];

/// Decode Krita (`.kra`) or OpenRaster (`.ora`) ZIP container by extracting `mergedimage.png`.
pub fn decode_kra_or_ora(bytes: &[u8], format: ImageFormat) -> Result<DecodedImage> {
    let mut archive = ZipArchive::new(Cursor::new(bytes))
        .map_err(|e| ViewerError::DecodeError(format!("{format:?} ZIP open error: {e}")))?;

    let candidates = ["mergedimage.png", "Thumbnails/thumbnail.png", "preview.png"];
    for name in candidates {
        if let Ok(mut entry) = archive.by_name(name) {
            let mut png_bytes = Vec::with_capacity(entry.size().min(128 * 1024 * 1024) as usize);
            entry
                .by_ref()
                .take(128 * 1024 * 1024)
                .read_to_end(&mut png_bytes)
                .map_err(|e| {
                    ViewerError::DecodeError(format!("{format:?} read {name} error: {e}"))
                })?;
            let mut img = decode_png_or_apng(&png_bytes, ImageFormat::Png)?;
            img.format = format;
            return Ok(img);
        }
    }

    Err(ViewerError::DecodeError(format!(
        "{format:?} archive does not contain mergedimage.png"
    )))
}

/// Decode RPG Maker MV / MZ `.rpgmvp` (or `.png_`) encrypted PNG:
/// strips 16-byte `RPGMV` header and unmasks the first 16 payload bytes back to the canonical
/// PNG + IHDR header.
pub fn decode_rpgmvp(bytes: &[u8]) -> Result<DecodedImage> {
    if bytes.len() < 32 {
        return Err(ViewerError::DecodeError(
            "RPGMVP file too short (< 32 bytes)".into(),
        ));
    }

    // Strip the 16-byte RPGMV container header
    let mut png_bytes = bytes[16..].to_vec();
    // Restore the canonical 16-byte PNG signature + IHDR length/type
    png_bytes[..16].copy_from_slice(&CANONICAL_PNG_IHDR_PREFIX);

    let mut img = decode_png_or_apng(&png_bytes, ImageFormat::Png)?;
    img.format = ImageFormat::Rpgmvp;
    Ok(img)
}

/// Decode Piskel (`.piskel`) JSON sprite project into static or animated RGBA8 frames.
pub fn decode_piskel(bytes: &[u8]) -> Result<DecodedImage> {
    let root: Value = serde_json::from_slice(bytes)
        .map_err(|e| ViewerError::DecodeError(format!("Piskel JSON error: {e}")))?;

    let piskel = root
        .get("piskel")
        .ok_or_else(|| ViewerError::DecodeError("Piskel JSON missing 'piskel' object".into()))?;

    let frame_w = piskel
        .get("width")
        .and_then(Value::as_u64)
        .ok_or_else(|| ViewerError::DecodeError("Piskel missing width".into()))?
        as u32;
    let frame_h = piskel
        .get("height")
        .and_then(Value::as_u64)
        .ok_or_else(|| ViewerError::DecodeError("Piskel missing height".into()))?
        as u32;
    if frame_w == 0 || frame_h == 0 {
        return Err(ViewerError::DecodeError(
            "Piskel has zero frame dimensions".into(),
        ));
    }

    let fps = piskel.get("fps").and_then(Value::as_f64).unwrap_or(12.0);
    let delay_ms = if fps > 0.0 {
        (1000.0 / fps).round().clamp(16.0, 10_000.0) as u32
    } else {
        100
    };

    let layers_val = piskel
        .get("layers")
        .and_then(Value::as_array)
        .ok_or_else(|| ViewerError::DecodeError("Piskel missing 'layers' array".into()))?;

    // Parse each layer (may be stringified JSON or inline JSON object)
    let mut parsed_layers = Vec::with_capacity(layers_val.len());
    let mut total_frames = 1usize;

    for lv in layers_val {
        let layer_obj: Value = match lv {
            Value::String(s) => serde_json::from_str(s)
                .map_err(|e| ViewerError::DecodeError(format!("Piskel layer JSON error: {e}")))?,
            Value::Object(_) => lv.clone(),
            _ => continue,
        };
        if let Some(fc) = layer_obj.get("frameCount").and_then(Value::as_u64) {
            total_frames = total_frames.max(fc as usize);
        }
        parsed_layers.push(layer_obj);
    }

    let mut canvases: Vec<Vec<u8>> = (0..total_frames)
        .map(|_| vec![0u8; (frame_w as usize) * (frame_h as usize) * 4])
        .collect();

    for layer_obj in &parsed_layers {
        let opacity = layer_obj
            .get("opacity")
            .and_then(Value::as_f64)
            .unwrap_or(1.0)
            .clamp(0.0, 1.0) as f32;
        if opacity <= 0.0 {
            continue;
        }

        let Some(chunks) = layer_obj.get("chunks").and_then(Value::as_array) else {
            continue;
        };

        for chunk in chunks {
            let Some(b64_raw) = chunk.get("base64PNG").and_then(Value::as_str) else {
                continue;
            };
            let b64_clean = b64_raw
                .split_once("base64,")
                .map(|(_, rest)| rest)
                .unwrap_or(b64_raw)
                .trim();
            if b64_clean.is_empty() {
                continue;
            }
            let png_bytes = base64::engine::general_purpose::STANDARD
                .decode(b64_clean)
                .map_err(|e| {
                    ViewerError::DecodeError(format!("Piskel base64PNG decode error: {e}"))
                })?;

            let sheet = decode_png_or_apng(&png_bytes, ImageFormat::Png)?;
            let (sheet_w, sheet_h, sheet_rgba) = match sheet.buffer {
                PixelBuffer::Rgba8 {
                    width,
                    height,
                    data,
                } => (width, height, data),
                PixelBuffer::Rgba32F { .. } => continue,
            };

            if let Some(layout) = chunk.get("layout").and_then(Value::as_array) {
                // Piskel layout is column-major: layout[col][row] = frame_index
                for (col_idx, col_val) in layout.iter().enumerate() {
                    let Some(rows) = col_val.as_array() else {
                        continue;
                    };
                    for (row_idx, cell) in rows.iter().enumerate() {
                        let Some(frame_idx) = cell.as_i64() else {
                            continue;
                        };
                        if frame_idx < 0 {
                            continue;
                        }
                        let f_idx = frame_idx as usize;
                        if f_idx >= canvases.len() {
                            canvases.resize(
                                f_idx + 1,
                                vec![0u8; (frame_w as usize) * (frame_h as usize) * 4],
                            );
                        }
                        composite_tile(
                            &mut canvases[f_idx],
                            frame_w,
                            frame_h,
                            &sheet_rgba,
                            sheet_w,
                            sheet_h,
                            (col_idx as u32) * frame_w,
                            (row_idx as u32) * frame_h,
                            opacity,
                        );
                    }
                }
            } else {
                // Fallback: horizontal sprite strip
                let cols = (sheet_w / frame_w).max(1) as usize;
                for f_idx in 0..cols.min(canvases.len()) {
                    composite_tile(
                        &mut canvases[f_idx],
                        frame_w,
                        frame_h,
                        &sheet_rgba,
                        sheet_w,
                        sheet_h,
                        (f_idx as u32) * frame_w,
                        0,
                        opacity,
                    );
                }
            }
        }
    }

    let frames: Vec<FrameData> = canvases
        .into_iter()
        .map(|buf| FrameData {
            buffer: PixelBuffer::new_rgba8(frame_w, frame_h, buf),
            delay_ms,
        })
        .collect();

    let primary = frames
        .first()
        .map(|f| f.buffer.clone())
        .ok_or_else(|| ViewerError::DecodeError("Piskel produced zero frames".into()))?;

    let mut img = DecodedImage::static_image(ImageFormat::Piskel, primary, 8, "sRGB");
    img.frames = frames;
    Ok(img)
}

/// Decode Aseprite (`.ase` / `.aseprite`) multi-layer, multi-frame sprite project via `asefile`.
pub fn decode_aseprite(bytes: &[u8]) -> Result<DecodedImage> {
    let ase = asefile::AsepriteFile::read(Cursor::new(bytes))
        .map_err(|e| ViewerError::DecodeError(format!("Aseprite decode error: {e}")))?;

    let num_frames = ase.num_frames();
    if num_frames == 0 {
        return Err(ViewerError::DecodeError(
            "Aseprite file contains no frames".into(),
        ));
    }

    let mut frames = Vec::with_capacity(num_frames as usize);
    for idx in 0..num_frames {
        let frame = ase.frame(idx);
        let rgba_img = frame.image();
        let (w, h) = rgba_img.dimensions();
        let delay_ms = frame.duration().max(10);
        frames.push(FrameData {
            buffer: PixelBuffer::new_rgba8(w, h, rgba_img.into_raw()),
            delay_ms,
        });
    }

    let primary = frames[0].buffer.clone();
    let mut img = DecodedImage::static_image(ImageFormat::Aseprite, primary, 8, "sRGB");
    img.frames = frames;
    Ok(img)
}

#[allow(clippy::too_many_arguments)]
fn composite_tile(
    dst: &mut [u8],
    frame_w: u32,
    frame_h: u32,
    src: &[u8],
    sheet_w: u32,
    sheet_h: u32,
    src_x0: u32,
    src_y0: u32,
    opacity: f32,
) {
    for y in 0..frame_h {
        let sy = src_y0 + y;
        if sy >= sheet_h {
            break;
        }
        for x in 0..frame_w {
            let sx = src_x0 + x;
            if sx >= sheet_w {
                break;
            }
            let s_idx = ((sy as usize) * (sheet_w as usize) + (sx as usize)) * 4;
            let d_idx = ((y as usize) * (frame_w as usize) + (x as usize)) * 4;
            let sa = ((src[s_idx + 3] as f32) * opacity).round().clamp(0.0, 255.0) as u32;
            if sa == 0 {
                continue;
            }
            if sa == 255 {
                dst[d_idx] = src[s_idx];
                dst[d_idx + 1] = src[s_idx + 1];
                dst[d_idx + 2] = src[s_idx + 2];
                dst[d_idx + 3] = 255;
            } else {
                let da = dst[d_idx + 3] as u32;
                let inv_sa = 255 - sa;
                let out_a = sa * 255 + da * inv_sa;
                if out_a == 0 {
                    continue;
                }
                for ch in 0..3 {
                    let c = (src[s_idx + ch] as u32 * sa * 255 + dst[d_idx + ch] as u32 * da * inv_sa)
                        / out_a;
                    dst[d_idx + ch] = c.min(255) as u8;
                }
                dst[d_idx + 3] = ((out_a + 127) / 255).min(255) as u8;
            }
        }
    }
}
