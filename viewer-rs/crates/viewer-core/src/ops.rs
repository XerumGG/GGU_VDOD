use std::io::Cursor;

use image::codecs::jpeg::JpegEncoder;
use image::codecs::png::PngEncoder;
use image::codecs::webp::WebPEncoder;
use image::{ExtendedColorType, ImageEncoder};
use serde::{Deserialize, Serialize};

use crate::buffer::PixelBuffer;
use crate::error::{Result, ViewerError};

/// Clockwise 90-degree rotation increments.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum Rotation {
    #[default]
    Deg0,
    Deg90,
    Deg180,
    Deg270,
}

impl Rotation {
    pub fn rotate_cw(self) -> Self {
        match self {
            Self::Deg0 => Self::Deg90,
            Self::Deg90 => Self::Deg180,
            Self::Deg180 => Self::Deg270,
            Self::Deg270 => Self::Deg0,
        }
    }

    pub fn rotate_ccw(self) -> Self {
        match self {
            Self::Deg0 => Self::Deg270,
            Self::Deg90 => Self::Deg0,
            Self::Deg180 => Self::Deg90,
            Self::Deg270 => Self::Deg180,
        }
    }

    pub fn degrees(self) -> u16 {
        match self {
            Self::Deg0 => 0,
            Self::Deg90 => 90,
            Self::Deg180 => 180,
            Self::Deg270 => 270,
        }
    }
}

/// Rectangular crop region in post-rotation/post-flip pixel coordinates.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct CropRect {
    pub x: u32,
    pub y: u32,
    pub width: u32,
    pub height: u32,
}

/// Non-destructive transform pipeline state applied in order:
/// 1. Rotate (`rotation`)
/// 2. Flip horizontal (`flip_h`) / vertical (`flip_v`)
/// 3. Optional rectangular crop (`crop`)
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub struct TransformState {
    pub rotation: Rotation,
    pub flip_h: bool,
    pub flip_v: bool,
    pub crop: Option<CropRect>,
}

impl TransformState {
    pub fn is_identity(&self) -> bool {
        self.rotation == Rotation::Deg0 && !self.flip_h && !self.flip_v && self.crop.is_none()
    }

    pub fn rotate_cw(&mut self) {
        self.rotation = self.rotation.rotate_cw();
    }

    pub fn rotate_ccw(&mut self) {
        self.rotation = self.rotation.rotate_ccw();
    }

    pub fn toggle_flip_h(&mut self) {
        self.flip_h = !self.flip_h;
    }

    pub fn toggle_flip_v(&mut self) {
        self.flip_v = !self.flip_v;
    }

    pub fn set_crop(&mut self, crop: Option<CropRect>) {
        self.crop = crop;
    }

    pub fn reset(&mut self) {
        *self = Self::default();
    }
}

/// Apply non-destructive transforms (`rotate -> flip -> crop`) without mutating the source buffer.
/// Preserves exact unpremultiplied `Rgba8` bytes and linear `Rgba32F` values.
pub fn apply_transforms(src: &PixelBuffer, state: &TransformState) -> Result<PixelBuffer> {
    if state.is_identity() {
        return Ok(src.clone());
    }

    match src {
        PixelBuffer::Rgba8 {
            width,
            height,
            data,
        } => {
            let (w, h, transformed) =
                transform_pixels::<u8>(*width, *height, data, state)?;
            Ok(PixelBuffer::Rgba8 {
                width: w,
                height: h,
                data: transformed,
            })
        }
        PixelBuffer::Rgba32F {
            width,
            height,
            data,
            layers,
            active_layer,
        } => {
            let (w, h, transformed) =
                transform_pixels::<f32>(*width, *height, data, state)?;
            Ok(PixelBuffer::Rgba32F {
                width: w,
                height: h,
                data: transformed,
                layers: layers.clone(),
                active_layer: active_layer.clone(),
            })
        }
    }
}

fn transform_pixels<T: Copy + Default>(
    src_w: u32,
    src_h: u32,
    src_data: &[T],
    state: &TransformState,
) -> Result<(u32, u32, Vec<T>)> {
    // Step 1 & 2: Rotate + Flip
    let (rot_w, rot_h) = match state.rotation {
        Rotation::Deg0 | Rotation::Deg180 => (src_w, src_h),
        Rotation::Deg90 | Rotation::Deg270 => (src_h, src_w),
    };

    let mut stage = vec![T::default(); (rot_w as usize) * (rot_h as usize) * 4];
    for sy in 0..src_h {
        for sx in 0..src_w {
            let (mut dx, mut dy) = match state.rotation {
                Rotation::Deg0 => (sx, sy),
                Rotation::Deg90 => (src_h - 1 - sy, sx),
                Rotation::Deg180 => (src_w - 1 - sx, src_h - 1 - sy),
                Rotation::Deg270 => (sy, src_w - 1 - sx),
            };
            if state.flip_h {
                dx = rot_w - 1 - dx;
            }
            if state.flip_v {
                dy = rot_h - 1 - dy;
            }
            let src_idx = ((sy as usize) * (src_w as usize) + (sx as usize)) * 4;
            let dst_idx = ((dy as usize) * (rot_w as usize) + (dx as usize)) * 4;
            stage[dst_idx..dst_idx + 4].copy_from_slice(&src_data[src_idx..src_idx + 4]);
        }
    }

    // Step 3: Optional Crop
    let Some(crop) = state.crop else {
        return Ok((rot_w, rot_h, stage));
    };

    if crop.width == 0 || crop.height == 0 {
        return Err(ViewerError::InvalidCrop(
            "crop width and height must be > 0".into(),
        ));
    }
    let end_x = crop
        .x
        .checked_add(crop.width)
        .ok_or_else(|| ViewerError::InvalidCrop("crop x + width overflow".into()))?;
    let end_y = crop
        .y
        .checked_add(crop.height)
        .ok_or_else(|| ViewerError::InvalidCrop("crop y + height overflow".into()))?;

    if end_x > rot_w || end_y > rot_h {
        return Err(ViewerError::InvalidCrop(format!(
            "crop ({}, {}, {}x{}) exceeds transformed bounds ({}x{})",
            crop.x, crop.y, crop.width, crop.height, rot_w, rot_h
        )));
    }

    let mut cropped = Vec::with_capacity((crop.width as usize) * (crop.height as usize) * 4);
    for row in crop.y..end_y {
        let row_start = ((row as usize) * (rot_w as usize) + (crop.x as usize)) * 4;
        let row_end = row_start + (crop.width as usize) * 4;
        cropped.extend_from_slice(&stage[row_start..row_end]);
    }

    Ok((crop.width, crop.height, cropped))
}

/// Encode a `PixelBuffer` into in-memory PNG bytes (strictly preserving unpremultiplied RGBA8).
pub fn encode_png(buffer: &PixelBuffer) -> Result<Vec<u8>> {
    let (w, h, rgba) = buffer.to_rgba8_preview();
    let mut out = Vec::new();
    let encoder = PngEncoder::new(&mut out);
    encoder
        .write_image(&rgba, w, h, ExtendedColorType::Rgba8)
        .map_err(|e| ViewerError::EncodeError(format!("PNG encode failed: {e}")))?;
    Ok(out)
}

/// Encode a `PixelBuffer` into in-memory JPEG bytes (`quality` clamped to 1..=100).
/// Transparent pixels are composited onto opaque black (JPEG has no alpha channel).
pub fn encode_jpeg(buffer: &PixelBuffer, quality: u8) -> Result<Vec<u8>> {
    let (w, h, rgba) = buffer.to_rgba8_preview();
    let mut rgb = Vec::with_capacity((w as usize) * (h as usize) * 3);
    for px in rgba.as_chunks::<4>().0 {
        rgb.push(px[0]);
        rgb.push(px[1]);
        rgb.push(px[2]);
    }
    let mut out = Cursor::new(Vec::new());
    let encoder = JpegEncoder::new_with_quality(&mut out, quality.clamp(1, 100));
    encoder
        .write_image(&rgb, w, h, ExtendedColorType::Rgb8)
        .map_err(|e| ViewerError::EncodeError(format!("JPEG encode failed: {e}")))?;
    Ok(out.into_inner())
}

/// Encode a `PixelBuffer` into in-memory lossless WebP bytes (preserving unpremultiplied RGBA8).
pub fn encode_webp(buffer: &PixelBuffer) -> Result<Vec<u8>> {
    let (w, h, rgba) = buffer.to_rgba8_preview();
    let mut out = Vec::new();
    let encoder = WebPEncoder::new_lossless(&mut out);
    encoder
        .write_image(&rgba, w, h, ExtendedColorType::Rgba8)
        .map_err(|e| ViewerError::EncodeError(format!("WebP encode failed: {e}")))?;
    Ok(out)
}
