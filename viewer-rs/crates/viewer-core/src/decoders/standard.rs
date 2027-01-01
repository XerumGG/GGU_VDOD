use std::io::Cursor;

use image::codecs::webp::WebPDecoder;
use image::{AnimationDecoder, DynamicImage};

use crate::buffer::{DecodedImage, FrameData, PageMeta, PixelBuffer};
use crate::error::{Result, ViewerError};
use crate::sniff::ImageFormat;

/// Decode PNG or APNG into strictly unpremultiplied RGBA8 (preserving `A == 0` RGB payloads).
pub fn decode_png_or_apng(bytes: &[u8], sniffed: ImageFormat) -> Result<DecodedImage> {
    let mut decoder = png::Decoder::new(Cursor::new(bytes));
    decoder.set_transformations(png::Transformations::EXPAND | png::Transformations::STRIP_16);
    let mut reader = decoder
        .read_info()
        .map_err(|e| ViewerError::DecodeError(format!("PNG header error: {e}")))?;

    let info = reader.info();
    let canvas_w = info.width;
    let canvas_h = info.height;
    let raw_bit_depth = info.bit_depth as u16;
    let color_type = info.color_type;
    let anim_ctl = info.animation_control();

    let color_space = match color_type {
        png::ColorType::Grayscale | png::ColorType::GrayscaleAlpha => "Grayscale",
        _ => "sRGB",
    };

    // Animated PNG (APNG)
    if let Some(actl) = anim_ctl {
        if actl.num_frames > 1 {
            let num_frames = actl.num_frames;
            let has_initial_fctl = reader.info().frame_control().is_some();
            let buf_size = reader.output_buffer_size();
            let mut raw_buf = vec![0u8; buf_size];

            // Per APNG spec, if IDAT has no preceding fcTL, it is a default static fallback
            // image rather than frame 0 of the animation — skip it cleanly.
            if !has_initial_fctl {
                let _ = reader.next_frame(&mut raw_buf).map_err(|e| {
                    ViewerError::DecodeError(format!("APNG default frame skip error: {e}"))
                })?;
            }

            let mut frames = Vec::with_capacity(num_frames as usize);
            let mut canvas = vec![0u8; (canvas_w as usize) * (canvas_h as usize) * 4];
            let mut prev_canvas = canvas.clone();

            for frame_idx in 0..num_frames {
                // `png::Reader::next_frame` advances to the frame's `fcTL` + image data and
                // updates `reader.info().frame_control()` to match the frame just decoded!
                // Reading `frame_control()` BEFORE `next_frame()` would return the PREVIOUS
                // frame's dimensions/offsets, causing diagonal row shear on sub-rect frames.
                let out_info = reader.next_frame(&mut raw_buf).map_err(|e| {
                    ViewerError::DecodeError(format!("APNG frame {frame_idx} error: {e}"))
                })?;

                let fctl = reader.info().frame_control().copied();
                let (x_off, y_off, delay_ms, dispose_op, blend_op) = if let Some(fc) = fctl {
                    let den = if fc.delay_den == 0 { 100 } else { fc.delay_den };
                    let ms = ((fc.delay_num as u64) * 1000 / (den as u64)).max(10) as u32;
                    (fc.x_offset, fc.y_offset, ms, fc.dispose_op, fc.blend_op)
                } else {
                    (0, 0, 100, png::DisposeOp::None, png::BlendOp::Source)
                };

                // Use the actual decoded subframe width/height from `out_info` (never canvas_w!).
                let fw = out_info.width;
                let fh = out_info.height;
                let frame_rgba = convert_png_frame_to_rgba8_strided(
                    &raw_buf[..out_info.buffer_size()],
                    fw,
                    fh,
                    out_info.line_size,
                    out_info.color_type,
                )?;

                if dispose_op == png::DisposeOp::Previous {
                    prev_canvas.copy_from_slice(&canvas);
                }

                blit_apng_region(
                    &mut canvas,
                    canvas_w,
                    canvas_h,
                    &frame_rgba,
                    fw,
                    fh,
                    x_off,
                    y_off,
                    blend_op,
                );

                frames.push(FrameData {
                    buffer: PixelBuffer::new_rgba8(canvas_w, canvas_h, canvas.clone()),
                    delay_ms,
                });

                match dispose_op {
                    png::DisposeOp::None => {}
                    png::DisposeOp::Background => {
                        clear_rect(&mut canvas, canvas_w, canvas_h, x_off, y_off, fw, fh);
                    }
                    png::DisposeOp::Previous => {
                        // Per APNG spec, DisposeOp::Previous on frame 0 acts as Background (prev_canvas is already transparent).
                        canvas.copy_from_slice(&prev_canvas);
                    }
                }
            }

            let primary = frames
                .first()
                .map(|f| f.buffer.clone())
                .unwrap_or_else(|| PixelBuffer::new_rgba8(canvas_w, canvas_h, canvas));

            let mut img = DecodedImage::static_image(
                ImageFormat::Apng,
                primary,
                raw_bit_depth,
                color_space,
            );
            img.frames = frames;
            return Ok(img);
        }
    }

    // Static PNG
    let buf_size = reader.output_buffer_size();
    let mut raw_buf = vec![0u8; buf_size];
    let out_info = reader
        .next_frame(&mut raw_buf)
        .map_err(|e| ViewerError::DecodeError(format!("PNG frame error: {e}")))?;

    let rgba = convert_png_frame_to_rgba8(
        &raw_buf[..out_info.buffer_size()],
        out_info.color_type,
    )?;

    Ok(DecodedImage::static_image(
        sniffed,
        PixelBuffer::new_rgba8(out_info.width, out_info.height, rgba),
        raw_bit_depth,
        color_space,
    ))
}

fn convert_png_frame_to_rgba8_strided(
    src: &[u8],
    width: u32,
    height: u32,
    line_size: usize,
    color_type: png::ColorType,
) -> Result<Vec<u8>> {
    let w = width as usize;
    let h = height as usize;
    let expected_row = match color_type {
        png::ColorType::Rgba => w * 4,
        png::ColorType::Rgb => w * 3,
        png::ColorType::Grayscale => w,
        png::ColorType::GrayscaleAlpha => w * 2,
        png::ColorType::Indexed => {
            return Err(ViewerError::DecodeError(
                "unexpected unexpanded indexed PNG".into(),
            ));
        }
    };
    if line_size == expected_row && src.len() == expected_row * h {
        return convert_png_frame_to_rgba8(src, color_type);
    }
    let mut out = Vec::with_capacity(w * h * 4);
    for row in 0..h {
        let start = row * line_size;
        let end = start + expected_row;
        let row_bytes = src.get(start..end).ok_or_else(|| {
            ViewerError::DecodeError(format!("APNG row {row} truncated (line_size={line_size})"))
        })?;
        out.extend_from_slice(&convert_png_frame_to_rgba8(row_bytes, color_type)?);
    }
    Ok(out)
}

fn convert_png_frame_to_rgba8(src: &[u8], color_type: png::ColorType) -> Result<Vec<u8>> {
    match color_type {
        png::ColorType::Rgba => Ok(src.to_vec()),
        png::ColorType::Rgb => {
            let mut out = Vec::with_capacity((src.len() / 3) * 4);
            for px in src.as_chunks::<3>().0 {
                out.extend_from_slice(&[px[0], px[1], px[2], 255]);
            }
            Ok(out)
        }
        png::ColorType::Grayscale => {
            let mut out = Vec::with_capacity(src.len() * 4);
            for &g in src {
                out.extend_from_slice(&[g, g, g, 255]);
            }
            Ok(out)
        }
        png::ColorType::GrayscaleAlpha => {
            let mut out = Vec::with_capacity((src.len() / 2) * 4);
            for px in src.as_chunks::<2>().0 {
                out.extend_from_slice(&[px[0], px[0], px[0], px[1]]);
            }
            Ok(out)
        }
        png::ColorType::Indexed => Err(ViewerError::DecodeError(
            "unexpected unexpanded indexed PNG".into(),
        )),
    }
}

#[allow(clippy::too_many_arguments)]
fn blit_apng_region(
    canvas: &mut [u8],
    canvas_w: u32,
    canvas_h: u32,
    src: &[u8],
    fw: u32,
    fh: u32,
    x_off: u32,
    y_off: u32,
    blend_op: png::BlendOp,
) {
    for y in 0..fh {
        let dy = y_off.saturating_add(y);
        if dy >= canvas_h {
            break;
        }
        for x in 0..fw {
            let dx = x_off.saturating_add(x);
            if dx >= canvas_w {
                break;
            }
            let s_idx = ((y as usize) * (fw as usize) + (x as usize)) * 4;
            let d_idx = ((dy as usize) * (canvas_w as usize) + (dx as usize)) * 4;
            if s_idx + 4 > src.len() || d_idx + 4 > canvas.len() {
                continue;
            }
            let sp = &src[s_idx..s_idx + 4];
            match blend_op {
                png::BlendOp::Source => {
                    canvas[d_idx..d_idx + 4].copy_from_slice(sp);
                }
                png::BlendOp::Over => {
                    blend_over_straight(&mut canvas[d_idx..d_idx + 4], sp);
                }
            }
        }
    }
}

fn blend_over_straight(dst: &mut [u8], src: &[u8]) {
    let sa = src[3] as u32;
    if sa == 255 {
        dst.copy_from_slice(src);
        return;
    }
    if sa == 0 {
        return;
    }
    let da = dst[3] as u32;
    let inv_sa = 255 - sa;
    let out_a = sa * 255 + da * inv_sa;
    if out_a == 0 {
        dst.copy_from_slice(&[0, 0, 0, 0]);
        return;
    }
    for ch in 0..3 {
        let c = (src[ch] as u32 * sa * 255 + dst[ch] as u32 * da * inv_sa) / out_a;
        dst[ch] = c.min(255) as u8;
    }
    dst[3] = ((out_a + 127) / 255).min(255) as u8;
}

fn clear_rect(
    canvas: &mut [u8],
    canvas_w: u32,
    canvas_h: u32,
    x_off: u32,
    y_off: u32,
    fw: u32,
    fh: u32,
) {
    for y in 0..fh {
        let dy = y_off.saturating_add(y);
        if dy >= canvas_h {
            break;
        }
        for x in 0..fw {
            let dx = x_off.saturating_add(x);
            if dx >= canvas_w {
                break;
            }
            let d_idx = ((dy as usize) * (canvas_w as usize) + (dx as usize)) * 4;
            if d_idx + 4 <= canvas.len() {
                canvas[d_idx..d_idx + 4].fill(0);
            }
        }
    }
}

/// Fast JPEG decode via `zune-jpeg` with fallback to `image` crate for exotic color spaces.
pub fn decode_jpeg(bytes: &[u8]) -> Result<DecodedImage> {
    let mut zdec = zune_jpeg::JpegDecoder::new(bytes);
    let options = zune_jpeg::zune_core::options::DecoderOptions::default()
        .jpeg_set_out_colorspace(zune_jpeg::zune_core::colorspace::ColorSpace::RGBA);
    zdec.set_options(options);

    if let Ok(pixels) = zdec.decode() {
        if let Some(info) = zdec.info() {
            let w = info.width as u32;
            let h = info.height as u32;
            if pixels.len() == (w as usize) * (h as usize) * 4 {
                return Ok(DecodedImage::static_image(
                    ImageFormat::Jpeg,
                    PixelBuffer::new_rgba8(w, h, pixels),
                    8,
                    "sRGB",
                ));
            }
        }
    }

    // Fallback to `image` crate (handles CMYK / Adobe YCCK etc.)
    decode_via_image_crate(bytes, image::ImageFormat::Jpeg, ImageFormat::Jpeg)
}

/// Decode static or animated WebP into unpremultiplied RGBA8.
pub fn decode_webp(bytes: &[u8]) -> Result<DecodedImage> {
    let decoder = WebPDecoder::new(Cursor::new(bytes))
        .map_err(|e| ViewerError::DecodeError(format!("WebP decode error: {e}")))?;

    if decoder.has_animation() {
        let frames_iter = decoder.into_frames();
        let mut frames = Vec::new();
        for frame_res in frames_iter {
            let frame = frame_res
                .map_err(|e| ViewerError::DecodeError(format!("WebP frame error: {e}")))?;
            let (num, den) = frame.delay().numer_denom_ms();
            let delay_ms = num.checked_div(den).map(|v| v.max(10)).unwrap_or(100);
            let img = frame.into_buffer();
            let (w, h) = img.dimensions();
            frames.push(FrameData {
                buffer: PixelBuffer::new_rgba8(w, h, img.into_raw()),
                delay_ms,
            });
        }
        if let Some(first) = frames.first() {
            let mut decoded = DecodedImage::static_image(
                ImageFormat::WebP,
                first.buffer.clone(),
                8,
                "sRGB",
            );
            decoded.frames = frames;
            return Ok(decoded);
        }
    }

    decode_via_image_crate(bytes, image::ImageFormat::WebP, ImageFormat::WebP)
}

/// Decode static or animated GIF with full frame disposal compositing.
pub fn decode_gif(bytes: &[u8]) -> Result<DecodedImage> {
    let mut opts = gif::DecodeOptions::new();
    opts.set_color_output(gif::ColorOutput::RGBA);
    let mut decoder = opts
        .read_info(Cursor::new(bytes))
        .map_err(|e| ViewerError::DecodeError(format!("GIF header error: {e}")))?;

    let canvas_w = decoder.width() as u32;
    let canvas_h = decoder.height() as u32;
    if canvas_w == 0 || canvas_h == 0 {
        return Err(ViewerError::DecodeError("GIF has zero dimensions".into()));
    }

    let mut canvas = vec![0u8; (canvas_w as usize) * (canvas_h as usize) * 4];
    let mut prev_canvas = canvas.clone();
    let mut frames = Vec::new();

    while let Some(frame) = decoder
        .read_next_frame()
        .map_err(|e| ViewerError::DecodeError(format!("GIF frame error: {e}")))?
    {
        if frame.dispose == gif::DisposalMethod::Previous {
            prev_canvas.copy_from_slice(&canvas);
        }

        let fw = frame.width as u32;
        let fh = frame.height as u32;
        let left = frame.left as u32;
        let top = frame.top as u32;
        let src = &frame.buffer;

        for y in 0..fh {
            let dy = top.saturating_add(y);
            if dy >= canvas_h {
                break;
            }
            for x in 0..fw {
                let dx = left.saturating_add(x);
                if dx >= canvas_w {
                    break;
                }
                let s_idx = ((y as usize) * (fw as usize) + (x as usize)) * 4;
                let d_idx = ((dy as usize) * (canvas_w as usize) + (dx as usize)) * 4;
                if s_idx + 4 <= src.len() && d_idx + 4 <= canvas.len() {
                    // GIF transparency is binary (0 or 255)
                    if src[s_idx + 3] != 0 {
                        canvas[d_idx..d_idx + 4].copy_from_slice(&src[s_idx..s_idx + 4]);
                    }
                }
            }
        }

        // GIF delay is in centiseconds (1/100 s)
        let delay_ms = (frame.delay as u32 * 10).max(20);
        frames.push(FrameData {
            buffer: PixelBuffer::new_rgba8(canvas_w, canvas_h, canvas.clone()),
            delay_ms,
        });

        match frame.dispose {
            gif::DisposalMethod::Background => {
                clear_rect(&mut canvas, canvas_w, canvas_h, left, top, fw, fh);
            }
            gif::DisposalMethod::Previous => {
                canvas.copy_from_slice(&prev_canvas);
            }
            gif::DisposalMethod::Keep | gif::DisposalMethod::Any => {}
        }
    }

    if frames.is_empty() {
        return Err(ViewerError::DecodeError("GIF contains no frames".into()));
    }

    let primary = frames[0].buffer.clone();
    let mut decoded = DecodedImage::static_image(ImageFormat::Gif, primary, 8, "sRGB");
    decoded.frames = frames;
    Ok(decoded)
}

/// Decode multi-page TIFF, enumerating all pages and decoding `page_index`.
pub fn decode_tiff(bytes: &[u8], page_index: usize) -> Result<DecodedImage> {
    let mut decoder = tiff::decoder::Decoder::new(Cursor::new(bytes))
        .map_err(|e| ViewerError::DecodeError(format!("TIFF header error: {e}")))?;

    let mut pages = Vec::new();
    let mut idx = 0usize;
    loop {
        if let Ok((w, h)) = decoder.dimensions() {
            let bpp = match decoder.colortype() {
                Ok(ct) => match ct {
                    tiff::ColorType::Gray(b) => b as u16,
                    tiff::ColorType::GrayA(b) => (b as u16) * 2,
                    tiff::ColorType::RGB(b) => (b as u16) * 3,
                    tiff::ColorType::RGBA(b) | tiff::ColorType::CMYK(b) => (b as u16) * 4,
                    tiff::ColorType::Palette(b) => b as u16,
                    _ => 32,
                },
                Err(_) => 32,
            };
            pages.push(PageMeta {
                index: idx,
                width: w,
                height: h,
                bits_per_pixel: bpp,
                label: format!("Page {} ({w}x{h})", idx + 1),
            });
        }
        if !decoder.more_images() {
            break;
        }
        if decoder.next_image().is_err() {
            break;
        }
        idx += 1;
    }

    if pages.is_empty() {
        return Err(ViewerError::DecodeError("TIFF contains no readable pages".into()));
    }
    let target_page = if page_index < pages.len() {
        page_index
    } else {
        return Err(ViewerError::InvalidPage(page_index));
    };

    // Re-open on the target page and decode
    let mut decoder = tiff::decoder::Decoder::new(Cursor::new(bytes))
        .map_err(|e| ViewerError::DecodeError(format!("TIFF reopen error: {e}")))?;
    decoder
        .seek_to_image(target_page)
        .map_err(|e| ViewerError::DecodeError(format!("TIFF seek page {target_page} error: {e}")))?;

    let (w, h) = decoder
        .dimensions()
        .map_err(|e| ViewerError::DecodeError(format!("TIFF dimensions error: {e}")))?;
    let colortype = decoder
        .colortype()
        .map_err(|e| ViewerError::DecodeError(format!("TIFF colortype error: {e}")))?;
    let result = decoder
        .read_image()
        .map_err(|e| ViewerError::DecodeError(format!("TIFF decode error: {e}")))?;

    let (rgba, bit_depth, color_space) = tiff_result_to_rgba8(result, colortype, w, h)?;

    let mut decoded = DecodedImage::static_image(
        ImageFormat::Tiff,
        PixelBuffer::new_rgba8(w, h, rgba),
        bit_depth,
        color_space,
    );
    decoded.pages = pages;
    decoded.active_page = target_page;
    Ok(decoded)
}

fn tiff_result_to_rgba8(
    result: tiff::decoder::DecodingResult,
    colortype: tiff::ColorType,
    w: u32,
    h: u32,
) -> Result<(Vec<u8>, u16, &'static str)> {
    let pixel_count = (w as usize) * (h as usize);
    let samples_u8: Vec<u8> = match result {
        tiff::decoder::DecodingResult::U8(v) => v,
        tiff::decoder::DecodingResult::U16(v) => v.into_iter().map(|x| (x >> 8) as u8).collect(),
        tiff::decoder::DecodingResult::U32(v) => v.into_iter().map(|x| (x >> 24) as u8).collect(),
        tiff::decoder::DecodingResult::F32(v) => v
            .into_iter()
            .map(|x| (x.clamp(0.0, 1.0) * 255.0).round() as u8)
            .collect(),
        tiff::decoder::DecodingResult::F64(v) => v
            .into_iter()
            .map(|x| (x.clamp(0.0, 1.0) * 255.0).round() as u8)
            .collect(),
        tiff::decoder::DecodingResult::I8(v) => {
            v.into_iter().map(|x| (x as i16 + 128) as u8).collect()
        }
        tiff::decoder::DecodingResult::I16(v) => {
            v.into_iter().map(|x| ((x as i32 + 32768) >> 8) as u8).collect()
        }
        tiff::decoder::DecodingResult::I32(v) => v
            .into_iter()
            .map(|x| (((x as i64) + 2_147_483_648) >> 24) as u8)
            .collect(),
        tiff::decoder::DecodingResult::U64(v) => v.into_iter().map(|x| (x >> 56) as u8).collect(),
        tiff::decoder::DecodingResult::I64(v) => {
            v.into_iter().map(|x| ((x as u64 ^ (1 << 63)) >> 56) as u8).collect()
        }
    };

    let (rgba, bit_depth, cs) = match colortype {
        tiff::ColorType::RGBA(b) => (samples_u8, b as u16, "sRGB"),
        tiff::ColorType::RGB(b) => {
            let mut out = Vec::with_capacity(pixel_count * 4);
            for px in samples_u8.as_chunks::<3>().0 {
                out.extend_from_slice(&[px[0], px[1], px[2], 255]);
            }
            (out, b as u16, "sRGB")
        }
        tiff::ColorType::Gray(b) => {
            let mut out = Vec::with_capacity(pixel_count * 4);
            for &g in &samples_u8 {
                out.extend_from_slice(&[g, g, g, 255]);
            }
            (out, b as u16, "Grayscale")
        }
        tiff::ColorType::GrayA(b) => {
            let mut out = Vec::with_capacity(pixel_count * 4);
            for px in samples_u8.as_chunks::<2>().0 {
                out.extend_from_slice(&[px[0], px[0], px[0], px[1]]);
            }
            (out, b as u16, "Grayscale")
        }
        tiff::ColorType::CMYK(b) => {
            let mut out = Vec::with_capacity(pixel_count * 4);
            for px in samples_u8.as_chunks::<4>().0 {
                let c = px[0] as f32 / 255.0;
                let m = px[1] as f32 / 255.0;
                let y = px[2] as f32 / 255.0;
                let k = px[3] as f32 / 255.0;
                let r = ((1.0 - c) * (1.0 - k) * 255.0).round() as u8;
                let g = ((1.0 - m) * (1.0 - k) * 255.0).round() as u8;
                let bl = ((1.0 - y) * (1.0 - k) * 255.0).round() as u8;
                out.extend_from_slice(&[r, g, bl, 255]);
            }
            (out, b as u16, "CMYK->sRGB")
        }
        _ => {
            if samples_u8.len() == pixel_count * 4 {
                (samples_u8, 8, "sRGB")
            } else {
                return Err(ViewerError::DecodeError(format!(
                    "unsupported TIFF color type: {colortype:?}"
                )));
            }
        }
    };

    if rgba.len() != pixel_count * 4 {
        return Err(ViewerError::DecodeError(format!(
            "TIFF buffer size mismatch: got {}, expected {}",
            rgba.len(),
            pixel_count * 4
        )));
    }

    Ok((rgba, bit_depth, cs))
}

/// Decode multi-page ICO / CUR containers.
pub fn decode_ico_or_cur(
    bytes: &[u8],
    format: ImageFormat,
    page_index: usize,
) -> Result<DecodedImage> {
    let icon_dir = ico::IconDir::read(Cursor::new(bytes))
        .map_err(|e| ViewerError::DecodeError(format!("ICO/CUR read error: {e}")))?;

    let entries = icon_dir.entries();
    if entries.is_empty() {
        return Err(ViewerError::DecodeError("ICO/CUR has no entries".into()));
    }
    if page_index >= entries.len() {
        return Err(ViewerError::InvalidPage(page_index));
    }

    let pages: Vec<PageMeta> = entries
        .iter()
        .enumerate()
        .map(|(i, e)| PageMeta {
            index: i,
            width: e.width(),
            height: e.height(),
            bits_per_pixel: e.bits_per_pixel(),
            label: format!("{}x{} ({} bpp)", e.width(), e.height(), e.bits_per_pixel()),
        })
        .collect();

    let decoded_entry = entries[page_index]
        .decode()
        .map_err(|e| ViewerError::DecodeError(format!("ICO/CUR entry {page_index} error: {e}")))?;

    let w = decoded_entry.width();
    let h = decoded_entry.height();
    let rgba = decoded_entry.rgba_data().to_vec();

    let mut img = DecodedImage::static_image(format, PixelBuffer::new_rgba8(w, h, rgba), 8, "sRGB");
    img.pages = pages;
    img.active_page = page_index;
    Ok(img)
}

/// Decode multi-page macOS ICNS containers.
pub fn decode_icns(bytes: &[u8], page_index: usize) -> Result<DecodedImage> {
    let family = icns::IconFamily::read(Cursor::new(bytes))
        .map_err(|e| ViewerError::DecodeError(format!("ICNS read error: {e}")))?;

    let types = family.available_icons();
    if types.is_empty() {
        return Err(ViewerError::DecodeError("ICNS contains no icons".into()));
    }
    if page_index >= types.len() {
        return Err(ViewerError::InvalidPage(page_index));
    }

    let pages: Vec<PageMeta> = types
        .iter()
        .enumerate()
        .map(|(i, t)| PageMeta {
            index: i,
            width: t.pixel_width(),
            height: t.pixel_height(),
            bits_per_pixel: 32,
            label: format!("{}x{}", t.pixel_width(), t.pixel_height()),
        })
        .collect();

    let icon = family
        .get_icon_with_type(types[page_index])
        .map_err(|e| ViewerError::DecodeError(format!("ICNS decode error: {e}")))?;
    let icon_rgba = icon.convert_to(icns::PixelFormat::RGBA);

    let mut img = DecodedImage::static_image(
        ImageFormat::Icns,
        PixelBuffer::new_rgba8(icon_rgba.width(), icon_rgba.height(), icon_rgba.data().to_vec()),
        8,
        "sRGB",
    );
    img.pages = pages;
    img.active_page = page_index;
    Ok(img)
}

/// Pure-Rust PCX decoder supporting 1-bit, 4-bit (EGA 16-color), 8-bit (VGA 256-color), and 24-bit planar RGB.
pub fn decode_pcx(bytes: &[u8]) -> Result<DecodedImage> {
    if bytes.len() < 128 || bytes[0] != 0x0A {
        return Err(ViewerError::DecodeError("invalid PCX header".into()));
    }
    let version = bytes[1];
    let encoding = bytes[2];
    let bpp = bytes[3];
    let xmin = u16::from_le_bytes([bytes[4], bytes[5]]);
    let ymin = u16::from_le_bytes([bytes[6], bytes[7]]);
    let xmax = u16::from_le_bytes([bytes[8], bytes[9]]);
    let ymax = u16::from_le_bytes([bytes[10], bytes[11]]);
    let planes = bytes[65] as usize;
    let bytes_per_line = u16::from_le_bytes([bytes[66], bytes[67]]) as usize;

    if encoding != 1 || xmax < xmin || ymax < ymin || planes == 0 || bytes_per_line == 0 {
        return Err(ViewerError::DecodeError("invalid PCX parameters".into()));
    }

    let width = (xmax - xmin) as usize + 1;
    let height = (ymax - ymin) as usize + 1;
    let scanline_bytes = bytes_per_line * planes;

    // Decode RLE stream starting at offset 128
    let mut pos = 128usize;
    let mut scanlines = vec![0u8; height * scanline_bytes];
    for row in 0..height {
        let mut out_col = 0usize;
        let row_base = row * scanline_bytes;
        while out_col < scanline_bytes {
            if pos >= bytes.len() {
                return Err(ViewerError::DecodeError("truncated PCX RLE data".into()));
            }
            let b = bytes[pos];
            pos += 1;
            if b & 0xC0 == 0xC0 {
                let run = (b & 0x3F) as usize;
                if pos >= bytes.len() {
                    return Err(ViewerError::DecodeError("truncated PCX RLE value".into()));
                }
                let val = bytes[pos];
                pos += 1;
                for _ in 0..run {
                    if out_col < scanline_bytes {
                        scanlines[row_base + out_col] = val;
                        out_col += 1;
                    }
                }
            } else {
                scanlines[row_base + out_col] = b;
                out_col += 1;
            }
        }
    }

    let mut rgba = vec![0u8; width * height * 4];

    match (bpp, planes) {
        (8, 3) | (8, 4) => {
            for y in 0..height {
                let row = &scanlines[y * scanline_bytes..(y + 1) * scanline_bytes];
                for x in 0..width {
                    let r = row[x];
                    let g = row[bytes_per_line + x];
                    let b = row[2 * bytes_per_line + x];
                    let a = if planes == 4 {
                        row[3 * bytes_per_line + x]
                    } else {
                        255
                    };
                    let idx = (y * width + x) * 4;
                    rgba[idx..idx + 4].copy_from_slice(&[r, g, b, a]);
                }
            }
        }
        (8, 1) => {
            // 256-color VGA palette at EOF preceded by 0x0C marker (version 5)
            let palette: &[[u8; 3]] = if version == 5
                && bytes.len() >= 769
                && bytes[bytes.len() - 769] == 0x0C
            {
                let pal_bytes = &bytes[bytes.len() - 768..];
                // Convert inline below
                let mut pal = [[0u8; 3]; 256];
                for i in 0..256 {
                    pal[i] = [pal_bytes[i * 3], pal_bytes[i * 3 + 1], pal_bytes[i * 3 + 2]];
                }
                for y in 0..height {
                    let row = &scanlines[y * scanline_bytes..(y + 1) * scanline_bytes];
                    for x in 0..width {
                        let c = pal[row[x] as usize];
                        let idx = (y * width + x) * 4;
                        rgba[idx..idx + 4].copy_from_slice(&[c[0], c[1], c[2], 255]);
                    }
                }
                return Ok(DecodedImage::static_image(
                    ImageFormat::Pcx,
                    PixelBuffer::new_rgba8(width as u32, height as u32, rgba),
                    8,
                    "sRGB",
                ));
            } else {
                &[]
            };
            let _ = palette;
            // Grayscale fallback
            for y in 0..height {
                let row = &scanlines[y * scanline_bytes..(y + 1) * scanline_bytes];
                for (x, &g) in row.iter().enumerate().take(width) {
                    let idx = (y * width + x) * 4;
                    rgba[idx..idx + 4].copy_from_slice(&[g, g, g, 255]);
                }
            }
        }
        (1, 1) => {
            for y in 0..height {
                let row = &scanlines[y * scanline_bytes..(y + 1) * scanline_bytes];
                for x in 0..width {
                    let bit = (row[x / 8] >> (7 - (x % 8))) & 1;
                    let v = if bit != 0 { 255 } else { 0 };
                    let idx = (y * width + x) * 4;
                    rgba[idx..idx + 4].copy_from_slice(&[v, v, v, 255]);
                }
            }
        }
        (1, 4) => {
            // 16-color planar EGA using 48-byte header palette at bytes[16..64]
            let pal = &bytes[16..64];
            for y in 0..height {
                let row = &scanlines[y * scanline_bytes..(y + 1) * scanline_bytes];
                for x in 0..width {
                    let mut color_idx = 0usize;
                    for p in 0..4 {
                        let bit = (row[p * bytes_per_line + (x / 8)] >> (7 - (x % 8))) & 1;
                        color_idx |= (bit as usize) << p;
                    }
                    let r = pal[color_idx * 3];
                    let g = pal[color_idx * 3 + 1];
                    let b = pal[color_idx * 3 + 2];
                    let idx = (y * width + x) * 4;
                    rgba[idx..idx + 4].copy_from_slice(&[r, g, b, 255]);
                }
            }
        }
        (4, 1) => {
            let pal = &bytes[16..64];
            for y in 0..height {
                let row = &scanlines[y * scanline_bytes..(y + 1) * scanline_bytes];
                for x in 0..width {
                    let byte = row[x / 2];
                    let color_idx = if x % 2 == 0 {
                        (byte >> 4) as usize
                    } else {
                        (byte & 0x0F) as usize
                    };
                    let r = pal[color_idx * 3];
                    let g = pal[color_idx * 3 + 1];
                    let b = pal[color_idx * 3 + 2];
                    let idx = (y * width + x) * 4;
                    rgba[idx..idx + 4].copy_from_slice(&[r, g, b, 255]);
                }
            }
        }
        _ => {
            return Err(ViewerError::DecodeError(format!(
                "unsupported PCX format: bpp={bpp}, planes={planes}"
            )));
        }
    }

    Ok(DecodedImage::static_image(
        ImageFormat::Pcx,
        PixelBuffer::new_rgba8(width as u32, height as u32, rgba),
        bpp as u16,
        "sRGB",
    ))
}

/// Decode headerless Windows `.dib` bitmap by prepending a valid 14-byte `BITMAPFILEHEADER`
/// (computing `bfOffBits` accurately for OS/2 core headers, palettes, and `BI_BITFIELDS` masks).
pub fn decode_dib(bytes: &[u8]) -> Result<DecodedImage> {
    if bytes.len() < 12 {
        return Err(ViewerError::DecodeError("DIB file too short".into()));
    }
    let hdr_size = u32::from_le_bytes([bytes[0], bytes[1], bytes[2], bytes[3]]);
    if !matches!(hdr_size, 12 | 40 | 52 | 56 | 64 | 108 | 124) || bytes.len() < hdr_size as usize {
        return Err(ViewerError::DecodeError(format!(
            "invalid DIB header size: {hdr_size}"
        )));
    }

    let (bpp, compression, clr_used, palette_entry_size) = if hdr_size == 12 {
        // BITMAPCOREHEADER (OS/2): 3-byte RGBTRIPLE entries, uncompressed
        let bpp = u16::from_le_bytes([bytes[10], bytes[11]]);
        (bpp, 0u32, 0u32, 3usize)
    } else {
        // BITMAPINFOHEADER and V2/V3/V4/V5 extensions: 4-byte RGBQUAD entries
        let bpp = u16::from_le_bytes([bytes[14], bytes[15]]);
        let compression = u32::from_le_bytes([bytes[16], bytes[17], bytes[18], bytes[19]]);
        let clr_used = if hdr_size >= 36 && bytes.len() >= 36 {
            u32::from_le_bytes([bytes[32], bytes[33], bytes[34], bytes[35]])
        } else {
            0
        };
        (bpp, compression, clr_used, 4usize)
    };

    let mask_bytes: usize = if hdr_size == 40 {
        match compression {
            3 => 12, // BI_BITFIELDS (R, G, B masks)
            6 => 16, // BI_ALPHABITFIELDS (R, G, B, A masks)
            _ => 0,
        }
    } else {
        0
    };

    let palette_entries = if clr_used > 0 {
        clr_used as usize
    } else if bpp <= 8 {
        1usize << (bpp as usize)
    } else {
        0
    };
    let palette_bytes = palette_entries.saturating_mul(palette_entry_size);
    let file_size = 14usize.saturating_add(bytes.len());
    let off_bits = 14usize
        .saturating_add(hdr_size as usize)
        .saturating_add(mask_bytes)
        .saturating_add(palette_bytes)
        .min(file_size);

    let mut bmp = Vec::with_capacity(file_size);
    bmp.extend_from_slice(b"BM");
    bmp.extend_from_slice(&(file_size as u32).to_le_bytes());
    bmp.extend_from_slice(&0u16.to_le_bytes()); // reserved1
    bmp.extend_from_slice(&0u16.to_le_bytes()); // reserved2
    bmp.extend_from_slice(&(off_bits as u32).to_le_bytes());
    bmp.extend_from_slice(bytes);

    let mut img = decode_via_image_crate(&bmp, image::ImageFormat::Bmp, ImageFormat::Dib)?;
    img.format = ImageFormat::Dib;
    Ok(img)
}

/// Pure-Rust Windows Animated Cursor (`.ani` RIFF/ACON) parser.
///
/// Parses `anih` (default jiffy rate, 1 jiffy = 1/60s), optional `rate` and `seq` chunks,
/// and `LIST`/`fram`/`icon` sub-chunks, decoding each embedded `.ico`/`.cur` frame.
pub fn decode_ani(bytes: &[u8]) -> Result<DecodedImage> {
    if bytes.len() < 12 || &bytes[0..4] != b"RIFF" || &bytes[8..12] != b"ACON" {
        return Err(ViewerError::DecodeError("invalid ANI RIFF/ACON header".into()));
    }

    let mut default_jiffies: u32 = 1;
    let mut rates: Option<Vec<u32>> = None;
    let mut seq: Option<Vec<usize>> = None;
    let mut raw_icons: Vec<&[u8]> = Vec::new();

    parse_ani_chunks(&bytes[12..], &mut default_jiffies, &mut rates, &mut seq, &mut raw_icons);

    if raw_icons.is_empty() {
        return Err(ViewerError::DecodeError(
            "ANI container contains no icon/cursor frames".into(),
        ));
    }

    let mut decoded_icons: Vec<DecodedImage> = Vec::with_capacity(raw_icons.len());
    for (idx, icon_bytes) in raw_icons.iter().enumerate() {
        match decode_ico_or_cur(icon_bytes, ImageFormat::Cur, 0) {
            Ok(img) => decoded_icons.push(img),
            Err(e) => {
                // Fallback: try as ICO if CUR header differs
                match decode_ico_or_cur(icon_bytes, ImageFormat::Ico, 0) {
                    Ok(img) => decoded_icons.push(img),
                    Err(_) => {
                        return Err(ViewerError::DecodeError(format!(
                            "ANI frame {idx} decode error: {e}"
                        )));
                    }
                }
            }
        }
    }

    let step_count = seq.as_ref().map(|s| s.len()).unwrap_or(decoded_icons.len());
    let mut frames = Vec::with_capacity(step_count);
    for step in 0..step_count {
        let icon_idx = seq
            .as_ref()
            .and_then(|s| s.get(step).copied())
            .unwrap_or(step)
            .min(decoded_icons.len() - 1);
        let jiffies = rates
            .as_ref()
            .and_then(|r| r.get(step).copied())
            .unwrap_or(default_jiffies)
            .max(1);
        let delay_ms = ((jiffies as f64) * 1000.0 / 60.0).round().max(16.0) as u32;
        frames.push(FrameData {
            buffer: decoded_icons[icon_idx].buffer.clone(),
            delay_ms,
        });
    }

    let primary = frames[0].buffer.clone();
    let mut img = DecodedImage::static_image(ImageFormat::Ani, primary, 8, "sRGB");
    img.frames = frames;
    Ok(img)
}

fn parse_ani_chunks<'a>(
    mut data: &'a [u8],
    default_jiffies: &mut u32,
    rates: &mut Option<Vec<u32>>,
    seq: &mut Option<Vec<usize>>,
    raw_icons: &mut Vec<&'a [u8]>,
) {
    while data.len() >= 8 {
        let fourcc = &data[0..4];
        let size = u32::from_le_bytes([data[4], data[5], data[6], data[7]]) as usize;
        let payload_start = 8usize;
        let Some(payload_end) = payload_start.checked_add(size) else {
            break;
        };
        if payload_end > data.len() {
            break;
        }
        let payload = &data[payload_start..payload_end];

        match fourcc {
            b"anih" => {
                // ANIHEADER: cbSize(0), nFrames(4), nSteps(8), iWidth(12), iHeight(16),
                // iBitCount(20), nPlanes(24), iDispRate(28), bfAttributes(32)
                if payload.len() >= 32 {
                    let rate = u32::from_le_bytes([
                        payload[28],
                        payload[29],
                        payload[30],
                        payload[31],
                    ]);
                    if rate > 0 {
                        *default_jiffies = rate;
                    }
                }
            }
            b"rate" => {
                let mut r = Vec::with_capacity(payload.len() / 4);
                for c in payload.as_chunks::<4>().0 {
                    r.push(u32::from_le_bytes(*c));
                }
                *rates = Some(r);
            }
            b"seq " => {
                let mut s = Vec::with_capacity(payload.len() / 4);
                for c in payload.as_chunks::<4>().0 {
                    s.push(u32::from_le_bytes(*c) as usize);
                }
                *seq = Some(s);
            }
            b"LIST" => {
                if payload.len() >= 4 {
                    parse_ani_chunks(&payload[4..], default_jiffies, rates, seq, raw_icons);
                }
            }
            b"icon" => {
                raw_icons.push(payload);
            }
            _ => {}
        }

        // RIFF chunks are padded to an even byte boundary
        let padded_end = payload_end.saturating_add(size & 1).min(data.len());
        data = &data[padded_end..];
    }
}

/// Generic helper wrapping `image` crate formats into strictly unpremultiplied RGBA8.
pub fn decode_via_image_crate(
    bytes: &[u8],
    img_fmt: image::ImageFormat,
    viewer_fmt: ImageFormat,
) -> Result<DecodedImage> {
    let dyn_img = image::load_from_memory_with_format(bytes, img_fmt)
        .map_err(|e| ViewerError::DecodeError(format!("{viewer_fmt:?} decode error: {e}")))?;

    let (bit_depth, color_space) = match &dyn_img {
        DynamicImage::ImageLuma8(_) | DynamicImage::ImageLumaA8(_) => (8, "Grayscale"),
        DynamicImage::ImageLuma16(_) | DynamicImage::ImageLumaA16(_) => (16, "Grayscale"),
        DynamicImage::ImageRgb16(_) | DynamicImage::ImageRgba16(_) => (16, "sRGB"),
        DynamicImage::ImageRgb32F(_) | DynamicImage::ImageRgba32F(_) => (32, "Linear"),
        _ => (8, "sRGB"),
    };

    let rgba_img = dyn_img.to_rgba8();
    let (w, h) = rgba_img.dimensions();
    Ok(DecodedImage::static_image(
        viewer_fmt,
        PixelBuffer::new_rgba8(w, h, rgba_img.into_raw()),
        bit_depth,
        color_space,
    ))
}
