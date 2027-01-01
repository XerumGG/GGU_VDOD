use std::io::Cursor;

use exr::prelude::{self as exr_p, ReadChannels as _, ReadLayers as _};
use image::codecs::hdr::HdrDecoder;
use image::ImageDecoder;

use crate::buffer::{DecodedImage, PixelBuffer};
use crate::error::{Result, ViewerError};
use crate::sniff::ImageFormat;

/// Decode OpenEXR (half/float, single-layer or multi-layer/AOV) into linear `PixelBuffer::Rgba32F`.
///
/// Enumerates all available layer names and decodes the requested `layer_name`
/// (or the primary/first layer when `layer_name` is `None`).
pub fn decode_exr(bytes: &[u8], requested_layer: Option<&str>) -> Result<DecodedImage> {
    let image = exr_p::read()
        .no_deep_data()
        .largest_resolution_level()
        .all_channels()
        .all_layers()
        .all_attributes()
        .from_buffered(Cursor::new(bytes))
        .map_err(|e| ViewerError::DecodeError(format!("OpenEXR decode error: {e}")))?;

    if image.layer_data.is_empty() {
        return Err(ViewerError::DecodeError("OpenEXR contains no layers".into()));
    }

    // Collect layer names (using "RGBA" / "Layer N" for unnamed default layers)
    let mut layer_names: Vec<String> = Vec::with_capacity(image.layer_data.len());
    for (idx, layer) in image.layer_data.iter().enumerate() {
        let name = layer
            .attributes
            .layer_name
            .as_ref()
            .map(|t| t.to_string())
            .unwrap_or_else(|| {
                if idx == 0 {
                    "RGBA".to_string()
                } else {
                    format!("Layer {}", idx + 1)
                }
            });
        layer_names.push(name);
    }

    let selected_idx = if let Some(req) = requested_layer {
        layer_names
            .iter()
            .position(|n| n == req)
            .ok_or_else(|| ViewerError::InvalidLayer(req.to_string()))?
    } else {
        0
    };

    let active_layer = layer_names[selected_idx].clone();
    let layer = &image.layer_data[selected_idx];
    let width = layer.size.width() as u32;
    let height = layer.size.height() as u32;
    let pixel_count = (width as usize) * (height as usize);

    let mut rgba = vec![0.0f32; pixel_count * 4];
    // Default alpha to 1.0 unless an 'A' channel is present
    for px in rgba.as_chunks_mut::<4>().0 {
        px[3] = 1.0;
    }

    // Map channels into R/G/B/A (also supporting Y luminance, Z depth, X/Y/Z normals)
    let channels = &layer.channel_data.list;
    let mut has_r = false;
    let mut has_g = false;
    let mut has_b = false;

    for ch in channels.iter() {
        let ch_name = ch.name.to_string();
        let target_slot = match ch_name.as_str() {
            "R" | "r" | "X" | "x" => {
                has_r = true;
                Some(0usize)
            }
            "G" | "g" | "Y" | "y" => {
                has_g = true;
                Some(1usize)
            }
            "B" | "b" | "Z" | "z" => {
                has_b = true;
                Some(2usize)
            }
            "A" | "a" => Some(3usize),
            _ => None,
        };

        if let Some(slot) = target_slot {
            write_exr_channel(&ch.sample_data, &mut rgba, slot);
        }
    }

    // Single-channel luminance or depth AOV (e.g., only Y or only Z): broadcast to RGB
    if !has_r && has_g && !has_b {
        for px in rgba.as_chunks_mut::<4>().0 {
            px[0] = px[1];
            px[2] = px[1];
        }
    } else if !has_r && !has_g && has_b {
        for px in rgba.as_chunks_mut::<4>().0 {
            px[0] = px[2];
            px[1] = px[2];
        }
    } else if !has_r && !has_g && !has_b {
        // Fallback: copy first up to 3 channels in order
        for (slot, ch) in channels.iter().take(4).enumerate() {
            write_exr_channel(&ch.sample_data, &mut rgba, slot);
        }
        if channels.len() == 1 {
            for px in rgba.as_chunks_mut::<4>().0 {
                px[1] = px[0];
                px[2] = px[0];
            }
        }
    }

    Ok(DecodedImage::static_image(
        ImageFormat::Exr,
        PixelBuffer::new_rgba32f(width, height, rgba, layer_names, active_layer),
        32,
        "Linear",
    ))
}

fn write_exr_channel(samples: &exr_p::FlatSamples, rgba: &mut [f32], slot: usize) {
    match samples {
        exr_p::FlatSamples::F16(vals) => {
            for (i, &v) in vals.iter().enumerate() {
                if i * 4 + slot < rgba.len() {
                    rgba[i * 4 + slot] = v.to_f32();
                }
            }
        }
        exr_p::FlatSamples::F32(vals) => {
            for (i, &v) in vals.iter().enumerate() {
                if i * 4 + slot < rgba.len() {
                    rgba[i * 4 + slot] = v;
                }
            }
        }
        exr_p::FlatSamples::U32(vals) => {
            for (i, &v) in vals.iter().enumerate() {
                if i * 4 + slot < rgba.len() {
                    rgba[i * 4 + slot] = v as f32;
                }
            }
        }
    }
}

/// Decode Radiance `.hdr` (RGBE) into linear `PixelBuffer::Rgba32F`.
pub fn decode_hdr(bytes: &[u8]) -> Result<DecodedImage> {
    let decoder = HdrDecoder::new(Cursor::new(bytes))
        .map_err(|e| ViewerError::DecodeError(format!("HDR header error: {e}")))?;
    let (w, h) = decoder.dimensions();
    let total_bytes = decoder.total_bytes() as usize;
    let mut raw = vec![0u8; total_bytes];
    decoder
        .read_image(&mut raw)
        .map_err(|e| ViewerError::DecodeError(format!("HDR pixel decode error: {e}")))?;

    // HdrDecoder outputs Rgb32F (3 * f32 per pixel, native endian)
    let mut rgba = Vec::with_capacity((w as usize) * (h as usize) * 4);
    for chunk in raw.as_chunks::<12>().0 {
        let r = f32::from_ne_bytes([chunk[0], chunk[1], chunk[2], chunk[3]]);
        let g = f32::from_ne_bytes([chunk[4], chunk[5], chunk[6], chunk[7]]);
        let b = f32::from_ne_bytes([chunk[8], chunk[9], chunk[10], chunk[11]]);
        rgba.extend_from_slice(&[r, g, b, 1.0]);
    }

    Ok(DecodedImage::static_image(
        ImageFormat::Hdr,
        PixelBuffer::new_rgba32f(w, h, rgba, vec!["RGBE".into()], "RGBE".into()),
        32,
        "Linear",
    ))
}

/// Pure-Rust Portable FloatMap (`.pfm`) decoder supporting `PF` (RGB) and `Pf` (grayscale),
/// little-endian (`scale < 0`) and big-endian (`scale > 0`), flipping bottom-to-top rows.
pub fn decode_pfm(bytes: &[u8]) -> Result<DecodedImage> {
    let mut pos = 0usize;
    let magic = next_pfm_token(bytes, &mut pos)?;
    let is_color = match magic.as_str() {
        "PF" => true,
        "Pf" => false,
        other => {
            return Err(ViewerError::DecodeError(format!(
                "invalid PFM magic: {other}"
            )))
        }
    };

    let width: u32 = next_pfm_token(bytes, &mut pos)?
        .parse()
        .map_err(|_| ViewerError::DecodeError("invalid PFM width".into()))?;
    let height: u32 = next_pfm_token(bytes, &mut pos)?
        .parse()
        .map_err(|_| ViewerError::DecodeError("invalid PFM height".into()))?;
    let scale: f32 = next_pfm_token(bytes, &mut pos)?
        .parse()
        .map_err(|_| ViewerError::DecodeError("invalid PFM scale".into()))?;

    if width == 0 || height == 0 || scale == 0.0 || !scale.is_finite() {
        return Err(ViewerError::DecodeError("invalid PFM header values".into()));
    }

    // Consume single trailing newline/whitespace byte after scale token
    if pos < bytes.len() && bytes[pos] == b'\r' {
        pos += 1;
    }
    if pos < bytes.len() && bytes[pos] == b'\n' {
        pos += 1;
    }

    let little_endian = scale < 0.0;
    let scale_abs = scale.abs();
    let channels = if is_color { 3usize } else { 1usize };
    let expected_bytes = (width as usize) * (height as usize) * channels * 4;
    let payload = bytes.get(pos..).unwrap_or(&[]);
    if payload.len() < expected_bytes {
        return Err(ViewerError::DecodeError(format!(
            "truncated PFM data: got {} bytes, need {}",
            payload.len(),
            expected_bytes
        )));
    }

    let read_f32 = |offset: usize| -> f32 {
        let b = [
            payload[offset],
            payload[offset + 1],
            payload[offset + 2],
            payload[offset + 3],
        ];
        let v = if little_endian {
            f32::from_le_bytes(b)
        } else {
            f32::from_be_bytes(b)
        };
        v * scale_abs
    };

    // PFM rows are stored bottom-to-top; flip vertically to standard top-to-bottom.
    let mut rgba = vec![0.0f32; (width as usize) * (height as usize) * 4];
    for src_y in 0..height as usize {
        let dst_y = (height as usize - 1) - src_y;
        for x in 0..width as usize {
            let src_off = (src_y * (width as usize) + x) * channels * 4;
            let dst_idx = (dst_y * (width as usize) + x) * 4;
            if is_color {
                rgba[dst_idx] = read_f32(src_off);
                rgba[dst_idx + 1] = read_f32(src_off + 4);
                rgba[dst_idx + 2] = read_f32(src_off + 8);
                rgba[dst_idx + 3] = 1.0;
            } else {
                let g = read_f32(src_off);
                rgba[dst_idx] = g;
                rgba[dst_idx + 1] = g;
                rgba[dst_idx + 2] = g;
                rgba[dst_idx + 3] = 1.0;
            }
        }
    }

    let layer = if is_color { "RGB" } else { "Gray" };
    Ok(DecodedImage::static_image(
        ImageFormat::Pfm,
        PixelBuffer::new_rgba32f(width, height, rgba, vec![layer.into()], layer.into()),
        32,
        "Linear",
    ))
}

fn next_pfm_token(bytes: &[u8], pos: &mut usize) -> Result<String> {
    while *pos < bytes.len() && bytes[*pos].is_ascii_whitespace() {
        *pos += 1;
    }
    let start = *pos;
    while *pos < bytes.len() && !bytes[*pos].is_ascii_whitespace() {
        *pos += 1;
    }
    if start == *pos {
        return Err(ViewerError::DecodeError("unexpected EOF in PFM header".into()));
    }
    std::str::from_utf8(&bytes[start..*pos])
        .map(|s| s.to_owned())
        .map_err(|_| ViewerError::DecodeError("non-UTF8 PFM header".into()))
}

/// Decode DirectDraw Surface (`.dds`) textures including BC1..BC7 compression via `ddsfile` + `image_dds`.
pub fn decode_dds(bytes: &[u8]) -> Result<DecodedImage> {
    let dds = ddsfile::Dds::read(Cursor::new(bytes))
        .map_err(|e| ViewerError::DecodeError(format!("DDS parse error: {e}")))?;

    let surface = image_dds::Surface::from_dds(&dds)
        .map_err(|e| ViewerError::DecodeError(format!("DDS surface error: {e}")))?;
    let rgba_surface = surface
        .decode_rgba8()
        .map_err(|e| ViewerError::DecodeError(format!("DDS decode error: {e}")))?;

    let w = rgba_surface.width;
    let h = rgba_surface.height;
    let mip0_len = (w as usize) * (h as usize) * 4;
    if rgba_surface.data.len() < mip0_len {
        return Err(ViewerError::DecodeError("DDS decoded buffer too small".into()));
    }

    Ok(DecodedImage::static_image(
        ImageFormat::Dds,
        PixelBuffer::new_rgba8(w, h, rgba_surface.data[..mip0_len].to_vec()),
        8,
        "sRGB",
    ))
}

/// Decode KTX2 texture header + level 0 uncompressed pixel payloads.
pub fn decode_ktx2(bytes: &[u8]) -> Result<DecodedImage> {
    let reader = ktx2::Reader::new(bytes)
        .map_err(|e| ViewerError::DecodeError(format!("KTX2 header error: {e:?}")))?;
    let header = reader.header();
    let width = header.pixel_width;
    let height = header.pixel_height.max(1);

    if header.supercompression_scheme.is_some() {
        return Err(ViewerError::DecodeError(format!(
            "KTX2 supercompression {:?} is not yet natively decoded",
            header.supercompression_scheme
        )));
    }

    let data = reader
        .levels()
        .next()
        .ok_or_else(|| ViewerError::DecodeError("KTX2 contains no mip levels".into()))?;
    let pixels = (width as usize) * (height as usize);

    let Some(vk_fmt) = header.format else {
        return Err(ViewerError::DecodeError(
            "KTX2 has undefined VkFormat (BasisU/UASTC)".into(),
        ));
    };

    match vk_fmt {
        ktx2::Format::R8G8B8A8_UNORM | ktx2::Format::R8G8B8A8_SRGB => {
            if data.len() < pixels * 4 {
                return Err(ViewerError::DecodeError("truncated KTX2 RGBA8 level".into()));
            }
            Ok(DecodedImage::static_image(
                ImageFormat::Ktx2,
                PixelBuffer::new_rgba8(width, height, data[..pixels * 4].to_vec()),
                8,
                "sRGB",
            ))
        }
        ktx2::Format::B8G8R8A8_UNORM | ktx2::Format::B8G8R8A8_SRGB => {
            if data.len() < pixels * 4 {
                return Err(ViewerError::DecodeError("truncated KTX2 BGRA8 level".into()));
            }
            let mut out = Vec::with_capacity(pixels * 4);
            for px in data[..pixels * 4].as_chunks::<4>().0 {
                out.extend_from_slice(&[px[2], px[1], px[0], px[3]]);
            }
            Ok(DecodedImage::static_image(
                ImageFormat::Ktx2,
                PixelBuffer::new_rgba8(width, height, out),
                8,
                "sRGB",
            ))
        }
        ktx2::Format::R8G8B8_UNORM | ktx2::Format::R8G8B8_SRGB => {
            if data.len() < pixels * 3 {
                return Err(ViewerError::DecodeError("truncated KTX2 RGB8 level".into()));
            }
            let mut out = Vec::with_capacity(pixels * 4);
            for px in data[..pixels * 3].as_chunks::<3>().0 {
                out.extend_from_slice(&[px[0], px[1], px[2], 255]);
            }
            Ok(DecodedImage::static_image(
                ImageFormat::Ktx2,
                PixelBuffer::new_rgba8(width, height, out),
                8,
                "sRGB",
            ))
        }
        ktx2::Format::R8_UNORM | ktx2::Format::R8_SRGB => {
            if data.len() < pixels {
                return Err(ViewerError::DecodeError("truncated KTX2 R8 level".into()));
            }
            let mut out = Vec::with_capacity(pixels * 4);
            for &v in &data[..pixels] {
                out.extend_from_slice(&[v, v, v, 255]);
            }
            Ok(DecodedImage::static_image(
                ImageFormat::Ktx2,
                PixelBuffer::new_rgba8(width, height, out),
                8,
                "Grayscale",
            ))
        }
        ktx2::Format::R32G32B32A32_SFLOAT => {
            if data.len() < pixels * 16 {
                return Err(ViewerError::DecodeError("truncated KTX2 RGBA32F level".into()));
            }
            let mut out = Vec::with_capacity(pixels * 4);
            for chunk in data[..pixels * 16].as_chunks::<4>().0 {
                out.push(f32::from_le_bytes([chunk[0], chunk[1], chunk[2], chunk[3]]));
            }
            Ok(DecodedImage::static_image(
                ImageFormat::Ktx2,
                PixelBuffer::new_rgba32f(width, height, out, vec!["Mip0".into()], "Mip0".into()),
                32,
                "Linear",
            ))
        }
        other => Err(ViewerError::DecodeError(format!(
            "unsupported KTX2 VkFormat: {other:?}"
        ))),
    }
}

/// Decode Adobe Photoshop `.psd` composite image into unpremultiplied RGBA8.
pub fn decode_psd(bytes: &[u8]) -> Result<DecodedImage> {
    let psd = psd::Psd::from_bytes(bytes)
        .map_err(|e| ViewerError::DecodeError(format!("PSD parse error: {e}")))?;
    let w = psd.width();
    let h = psd.height();
    let rgba = psd.rgba();
    Ok(DecodedImage::static_image(
        ImageFormat::Psd,
        PixelBuffer::new_rgba8(w, h, rgba),
        8,
        "sRGB",
    ))
}

/// Decode JPEG XL (`.jxl`) natively in pure Rust via `jxl-oxide`.
/// Returns linear `PixelBuffer::Rgba32F` for HDR/wide-range files and unpremultiplied `Rgba8`
/// for standard SDR files. Multi-keyframe animated JXL files populate `frames`.
pub fn decode_jxl(bytes: &[u8]) -> Result<DecodedImage> {
    let image = jxl_oxide::JxlImage::builder()
        .read(Cursor::new(bytes))
        .map_err(|e| ViewerError::DecodeError(format!("JXL parse error: {e}")))?;

    let is_hdr = image.hdr_type().is_some();
    let pixel_format = image.pixel_format();
    let num_frames = image.num_loaded_keyframes().max(1);

    let mut frames = Vec::with_capacity(num_frames);
    let mut primary_is_hdr = is_hdr;

    for frame_idx in 0..num_frames {
        let render = image
            .render_frame(frame_idx)
            .map_err(|e| ViewerError::DecodeError(format!("JXL render error: {e}")))?;
        let delay_ms = if num_frames > 1 {
            // Tick duration approximation in ms (default ~100ms if duration==0)
            render.duration().max(16)
        } else {
            0
        };
        let fb = render.image_all_channels();
        let w = fb.width() as u32;
        let h = fb.height() as u32;
        let ch = fb.channels();
        let samples = fb.buf();
        let pixel_count = (w as usize) * (h as usize);

        if w == 0 || h == 0 || ch == 0 {
            return Err(ViewerError::DecodeError("JXL produced empty framebuffer".into()));
        }

        let mut rgba_f32 = Vec::with_capacity(pixel_count * 4);
        let mut saw_hdr_value = is_hdr;

        for p in 0..pixel_count {
            let base = p * ch;
            let (r, g, b, a) = match pixel_format {
                jxl_oxide::PixelFormat::Gray => {
                    let v = samples[base];
                    (v, v, v, 1.0)
                }
                jxl_oxide::PixelFormat::Graya => {
                    let v = samples[base];
                    let a = if ch >= 2 { samples[base + 1] } else { 1.0 };
                    (v, v, v, a)
                }
                jxl_oxide::PixelFormat::Rgb => (
                    samples[base],
                    if ch >= 2 { samples[base + 1] } else { samples[base] },
                    if ch >= 3 { samples[base + 2] } else { samples[base] },
                    1.0,
                ),
                jxl_oxide::PixelFormat::Rgba => (
                    samples[base],
                    if ch >= 2 { samples[base + 1] } else { samples[base] },
                    if ch >= 3 { samples[base + 2] } else { samples[base] },
                    if ch >= 4 { samples[base + 3] } else { 1.0 },
                ),
                jxl_oxide::PixelFormat::Cmyk | jxl_oxide::PixelFormat::Cmyka => {
                    let c = samples[base];
                    let m = if ch >= 2 { samples[base + 1] } else { 0.0 };
                    let y = if ch >= 3 { samples[base + 2] } else { 0.0 };
                    let k = if ch >= 4 { samples[base + 3] } else { 0.0 };
                    let a = if matches!(pixel_format, jxl_oxide::PixelFormat::Cmyka) && ch >= 5 {
                        samples[base + 4]
                    } else {
                        1.0
                    };
                    (
                        (1.0 - c) * (1.0 - k),
                        (1.0 - m) * (1.0 - k),
                        (1.0 - y) * (1.0 - k),
                        a,
                    )
                }
            };

            if r > 1.001 || g > 1.001 || b > 1.001 || r < -0.001 || g < -0.001 || b < -0.001 {
                saw_hdr_value = true;
            }
            rgba_f32.extend_from_slice(&[r, g, b, a]);
        }

        if frame_idx == 0 {
            primary_is_hdr = saw_hdr_value;
        }

        let buffer = if primary_is_hdr {
            PixelBuffer::new_rgba32f(w, h, rgba_f32, vec!["RGBA".into()], "RGBA".into())
        } else {
            let mut rgba8 = Vec::with_capacity(pixel_count * 4);
            for v in rgba_f32 {
                rgba8.push((v.clamp(0.0, 1.0) * 255.0).round() as u8);
            }
            PixelBuffer::new_rgba8(w, h, rgba8)
        };

        frames.push(crate::buffer::FrameData { buffer, delay_ms });
    }

    let primary = frames[0].buffer.clone();
    let (bit_depth, color_space) = if primary_is_hdr {
        (32, "Linear")
    } else {
        (8, "sRGB")
    };

    let mut decoded = DecodedImage::static_image(ImageFormat::Jxl, primary, bit_depth, color_space);
    if frames.len() > 1 {
        decoded.frames = frames;
    }
    Ok(decoded)
}

/// Pure-Rust Valve Texture Format (`.vtf` 7.1–7.5) decoder.
///
/// Properly handles 7.1/7.2 low-res thumbnail skipping and 7.3+ resource directories (tag
/// `0x30 0x00 0x00`), locates the highest-resolution mipmap (VTF stores mips smallest -> largest),
/// and decodes `RGBA8888`, `ABGR8888`, `ARGB8888`, `RGB888`, `BGR888`, `BGRA8888`, `BGRX8888`,
/// `I8`, `IA88`, `A8`, `DXT1`, `DXT1_ONEBITALPHA`, `DXT3`, and `DXT5`.
pub fn decode_vtf(bytes: &[u8]) -> Result<DecodedImage> {
    if bytes.len() < 64 || &bytes[0..4] != b"VTF\0" {
        return Err(ViewerError::DecodeError("invalid VTF header".into()));
    }

    let major = u32::from_le_bytes([bytes[4], bytes[5], bytes[6], bytes[7]]);
    let minor = u32::from_le_bytes([bytes[8], bytes[9], bytes[10], bytes[11]]);
    let header_size = u32::from_le_bytes([bytes[12], bytes[13], bytes[14], bytes[15]]) as usize;
    let width = u16::from_le_bytes([bytes[16], bytes[17]]) as u32;
    let height = u16::from_le_bytes([bytes[18], bytes[19]]) as u32;
    let flags = u32::from_le_bytes([bytes[20], bytes[21], bytes[22], bytes[23]]);
    let frames = u16::from_le_bytes([bytes[24], bytes[25]]).max(1) as usize;
    let first_frame = u16::from_le_bytes([bytes[26], bytes[27]]);
    let high_res_fmt = i32::from_le_bytes([bytes[52], bytes[53], bytes[54], bytes[55]]);
    let mipmap_count = bytes[56].max(1) as usize;
    let low_res_fmt = i32::from_le_bytes([bytes[57], bytes[58], bytes[59], bytes[60]]);
    let low_res_w = bytes[61] as u32;
    let low_res_h = bytes[62] as u32;

    if major != 7 || width == 0 || height == 0 || header_size > bytes.len() {
        return Err(ViewerError::DecodeError(format!(
            "unsupported VTF version {major}.{minor} or dimensions {width}x{height}"
        )));
    }

    let depth = if minor >= 2 && bytes.len() >= 65 {
        u16::from_le_bytes([bytes[63], bytes[64]]).max(1) as usize
    } else {
        1
    };

    // Locate high-res image data start offset:
    // - VTF 7.3+: scan resource directory for tag [0x30, 0x00, 0x00] (High-Res Image Data)
    // - VTF 7.0-7.2 (or fallback): header_size + low_res thumbnail byte size
    let mut high_res_offset: Option<usize> = None;
    if minor >= 3 && bytes.len() >= 80 && header_size >= 80 {
        let num_resources = u32::from_le_bytes([bytes[68], bytes[69], bytes[70], bytes[71]]) as usize;
        for i in 0..num_resources.min(64) {
            let entry = 80 + i * 8;
            if entry + 8 > bytes.len() {
                break;
            }
            let tag = [bytes[entry], bytes[entry + 1], bytes[entry + 2]];
            let rflags = bytes[entry + 3];
            let roff = u32::from_le_bytes([
                bytes[entry + 4],
                bytes[entry + 5],
                bytes[entry + 6],
                bytes[entry + 7],
            ]) as usize;
            if tag == [0x30, 0x00, 0x00] && (rflags & 0x02) == 0 && roff <= bytes.len() {
                high_res_offset = Some(roff);
                break;
            }
        }
    }

    let data_start = match high_res_offset {
        Some(off) => off,
        None => {
            let low_res_bytes = if low_res_fmt >= 0 && low_res_w > 0 && low_res_h > 0 {
                vtf_image_size(low_res_fmt, low_res_w, low_res_h).unwrap_or(0)
            } else {
                0
            };
            header_size.saturating_add(low_res_bytes)
        }
    };

    if data_start >= bytes.len() {
        return Err(ViewerError::DecodeError("VTF high-res data offset out of bounds".into()));
    }

    let mip0_size = vtf_image_size(high_res_fmt, width, height).ok_or_else(|| {
        ViewerError::DecodeError(format!("unsupported VTF image format id {high_res_fmt}"))
    })?;

    // Faces: 1 for standard 2D texture, 6 (or 7 for <7.5 spheremap) for cubemaps (TEXTUREFLAGS_ENVMAP = 0x4000)
    let faces = if (flags & 0x0000_4000) != 0 {
        if minor < 5 && first_frame != 0xFFFF {
            7
        } else {
            6
        }
    } else {
        1
    };

    // VTF stores mipmaps from smallest (mipmap_count - 1) to largest (0).
    let mut smaller_mips_bytes = 0usize;
    for mip in (1..mipmap_count).rev() {
        let mw = (width >> mip).max(1);
        let mh = (height >> mip).max(1);
        let mz = (depth >> mip).max(1);
        let mip_slice = vtf_image_size(high_res_fmt, mw, mh).unwrap_or(0);
        smaller_mips_bytes =
            smaller_mips_bytes.saturating_add(mip_slice.saturating_mul(frames * faces * mz));
    }

    let mip0_offset = data_start.saturating_add(smaller_mips_bytes);
    let mip0_end = mip0_offset.saturating_add(mip0_size);
    let mip0_data = bytes.get(mip0_offset..mip0_end).ok_or_else(|| {
        // Fallback: some tools omit cubemap spheremap face or extra mips; try reading last mip0_size bytes
        ViewerError::DecodeError(format!(
            "VTF mip0 slice ({mip0_offset}..{mip0_end}) exceeds file length {}",
            bytes.len()
        ))
    })?;

    let rgba = decode_vtf_mip_to_rgba8(high_res_fmt, width, height, mip0_data)?;

    Ok(DecodedImage::static_image(
        ImageFormat::Vtf,
        PixelBuffer::new_rgba8(width, height, rgba),
        8,
        "sRGB",
    ))
}

fn vtf_image_size(fmt: i32, width: u32, height: u32) -> Option<usize> {
    let pixels = (width as usize).checked_mul(height as usize)?;
    let blocks_x = (width as usize).div_ceil(4);
    let blocks_y = (height as usize).div_ceil(4);
    match fmt {
        0 | 1 | 11 | 12 | 16 => pixels.checked_mul(4), // RGBA/ABGR/ARGB/BGRA/BGRX 8888
        2 | 3 => pixels.checked_mul(3),                // RGB888 / BGR888
        6 => pixels.checked_mul(2),                    // IA88
        5 | 8 => Some(pixels),                         // I8 / A8
        13 | 20 => blocks_x.checked_mul(blocks_y)?.checked_mul(8), // DXT1 / DXT1_ONEBITALPHA
        14 | 15 => blocks_x.checked_mul(blocks_y)?.checked_mul(16), // DXT3 / DXT5
        _ => None,
    }
}

fn decode_vtf_mip_to_rgba8(fmt: i32, width: u32, height: u32, data: &[u8]) -> Result<Vec<u8>> {
    let pixels = (width as usize) * (height as usize);
    match fmt {
        // RGBA8888
        0 => Ok(data[..pixels * 4].to_vec()),
        // ABGR8888
        1 => {
            let mut out = Vec::with_capacity(pixels * 4);
            for px in data[..pixels * 4].as_chunks::<4>().0 {
                out.extend_from_slice(&[px[3], px[2], px[1], px[0]]);
            }
            Ok(out)
        }
        // RGB888
        2 => {
            let mut out = Vec::with_capacity(pixels * 4);
            for px in data[..pixels * 3].as_chunks::<3>().0 {
                out.extend_from_slice(&[px[0], px[1], px[2], 255]);
            }
            Ok(out)
        }
        // BGR888
        3 => {
            let mut out = Vec::with_capacity(pixels * 4);
            for px in data[..pixels * 3].as_chunks::<3>().0 {
                out.extend_from_slice(&[px[2], px[1], px[0], 255]);
            }
            Ok(out)
        }
        // I8
        5 => {
            let mut out = Vec::with_capacity(pixels * 4);
            for &g in &data[..pixels] {
                out.extend_from_slice(&[g, g, g, 255]);
            }
            Ok(out)
        }
        // IA88
        6 => {
            let mut out = Vec::with_capacity(pixels * 4);
            for px in data[..pixels * 2].as_chunks::<2>().0 {
                out.extend_from_slice(&[px[0], px[0], px[0], px[1]]);
            }
            Ok(out)
        }
        // A8
        8 => {
            let mut out = Vec::with_capacity(pixels * 4);
            for &a in &data[..pixels] {
                out.extend_from_slice(&[255, 255, 255, a]);
            }
            Ok(out)
        }
        // ARGB8888
        11 => {
            let mut out = Vec::with_capacity(pixels * 4);
            for px in data[..pixels * 4].as_chunks::<4>().0 {
                out.extend_from_slice(&[px[1], px[2], px[3], px[0]]);
            }
            Ok(out)
        }
        // BGRA8888
        12 => {
            let mut out = Vec::with_capacity(pixels * 4);
            for px in data[..pixels * 4].as_chunks::<4>().0 {
                out.extend_from_slice(&[px[2], px[1], px[0], px[3]]);
            }
            Ok(out)
        }
        // BGRX8888
        16 => {
            let mut out = Vec::with_capacity(pixels * 4);
            for px in data[..pixels * 4].as_chunks::<4>().0 {
                out.extend_from_slice(&[px[2], px[1], px[0], 255]);
            }
            Ok(out)
        }
        // DXT1 / DXT1_ONEBITALPHA / DXT3 / DXT5 via existing `image_dds` BCn decoder
        13 | 14 | 15 | 20 => {
            let img_fmt = match fmt {
                13 | 20 => image_dds::ImageFormat::BC1RgbaUnorm,
                14 => image_dds::ImageFormat::BC2RgbaUnorm,
                15 => image_dds::ImageFormat::BC3RgbaUnorm,
                _ => unreachable!(),
            };
            let surface = image_dds::Surface {
                width,
                height,
                depth: 1,
                layers: 1,
                mipmaps: 1,
                image_format: img_fmt,
                data,
            };
            let rgba_surface = surface
                .decode_rgba8()
                .map_err(|e| ViewerError::DecodeError(format!("VTF BCn decode error: {e}")))?;
            Ok(rgba_surface.data[..pixels * 4].to_vec())
        }
        other => Err(ViewerError::DecodeError(format!(
            "unsupported VTF image format id {other}"
        ))),
    }
}
