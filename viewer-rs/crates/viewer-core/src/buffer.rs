use serde::{Deserialize, Serialize};

use crate::sniff::ImageFormat;

/// Core pixel storage.
///
/// * `Rgba8` is **strictly unpremultiplied (straight) RGBA** so pixels with `A == 0`
///   preserve packed RGB game-texture data verbatim.
/// * `Rgba32F` stores linear 32-bit float RGBA for HDR/VFX formats (`.exr`, `.hdr`, `.pfm`)
///   along with available layer/AOV names and the currently active layer name.
#[derive(Debug, Clone, PartialEq)]
pub enum PixelBuffer {
    Rgba8 {
        width: u32,
        height: u32,
        /// Strictly unpremultiplied RGBA bytes (`width * height * 4`).
        data: Vec<u8>,
    },
    Rgba32F {
        width: u32,
        height: u32,
        /// Linear RGBA f32 values (`width * height * 4`).
        data: Vec<f32>,
        /// Available EXR/HDR layer or AOV names.
        layers: Vec<String>,
        /// Currently decoded layer name.
        active_layer: String,
    },
}

/// Sampled pixel value returned by [`PixelBuffer::sample_pixel`].
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct PixelSample {
    pub x: u32,
    pub y: u32,
    /// 8-bit unpremultiplied RGBA (for HDR buffers, clamped/sRGB-converted preview value).
    pub rgba8: [u8; 4],
    /// Exact linear RGBA f32 values (for Rgba8 buffers, normalized `[0.0, 1.0]`).
    pub rgba32f: [f32; 4],
    /// True if the underlying buffer is floating-point HDR.
    pub is_hdr: bool,
}

impl PixelBuffer {
    /// Create a new unpremultiplied `Rgba8` buffer.
    pub fn new_rgba8(width: u32, height: u32, data: Vec<u8>) -> Self {
        debug_assert_eq!(data.len(), (width as usize) * (height as usize) * 4);
        Self::Rgba8 {
            width,
            height,
            data,
        }
    }

    /// Create a new linear `Rgba32F` buffer.
    pub fn new_rgba32f(
        width: u32,
        height: u32,
        data: Vec<f32>,
        layers: Vec<String>,
        active_layer: String,
    ) -> Self {
        debug_assert_eq!(data.len(), (width as usize) * (height as usize) * 4);
        Self::Rgba32F {
            width,
            height,
            data,
            layers,
            active_layer,
        }
    }

    pub fn width(&self) -> u32 {
        match self {
            Self::Rgba8 { width, .. } | Self::Rgba32F { width, .. } => *width,
        }
    }

    pub fn height(&self) -> u32 {
        match self {
            Self::Rgba8 { height, .. } | Self::Rgba32F { height, .. } => *height,
        }
    }

    pub fn is_hdr(&self) -> bool {
        matches!(self, Self::Rgba32F { .. })
    }

    /// Exact heap byte footprint of pixel data.
    pub fn byte_size(&self) -> usize {
        match self {
            Self::Rgba8 { data, .. } => data.len(),
            Self::Rgba32F { data, .. } => data.len() * std::mem::size_of::<f32>(),
        }
    }

    /// Sample exact pixel values at `(x, y)`. Returns `None` if out of bounds.
    pub fn sample_pixel(&self, x: u32, y: u32) -> Option<PixelSample> {
        let w = self.width();
        let h = self.height();
        if x >= w || y >= h {
            return None;
        }
        let idx = ((y as usize) * (w as usize) + (x as usize)) * 4;
        match self {
            Self::Rgba8 { data, .. } => {
                let r = data[idx];
                let g = data[idx + 1];
                let b = data[idx + 2];
                let a = data[idx + 3];
                Some(PixelSample {
                    x,
                    y,
                    rgba8: [r, g, b, a],
                    rgba32f: [
                        r as f32 / 255.0,
                        g as f32 / 255.0,
                        b as f32 / 255.0,
                        a as f32 / 255.0,
                    ],
                    is_hdr: false,
                })
            }
            Self::Rgba32F { data, .. } => {
                let r = data[idx];
                let g = data[idx + 1];
                let b = data[idx + 2];
                let a = data[idx + 3];
                let to_u8 = |v: f32| -> u8 {
                    if !v.is_finite() {
                        return 0;
                    }
                    (v.clamp(0.0, 1.0) * 255.0).round() as u8
                };
                Some(PixelSample {
                    x,
                    y,
                    rgba8: [to_u8(r), to_u8(g), to_u8(b), to_u8(a)],
                    rgba32f: [r, g, b, a],
                    is_hdr: true,
                })
            }
        }
    }

    /// Convert to unpremultiplied 8-bit RGBA (applying simple Reinhard + sRGB gamma for HDR).
    pub fn to_rgba8_preview(&self) -> (u32, u32, Vec<u8>) {
        match self {
            Self::Rgba8 {
                width,
                height,
                data,
            } => (*width, *height, data.clone()),
            Self::Rgba32F {
                width,
                height,
                data,
                ..
            } => {
                let mut out = Vec::with_capacity(data.len());
                for px in data.as_chunks::<4>().0 {
                    for &c in &px[..3] {
                        let mapped = if c.is_finite() && c > 0.0 {
                            let reinhard = c / (1.0 + c);
                            reinhard.powf(1.0 / 2.2)
                        } else {
                            0.0
                        };
                        out.push((mapped.clamp(0.0, 1.0) * 255.0).round() as u8);
                    }
                    let a = if px[3].is_finite() {
                        (px[3].clamp(0.0, 1.0) * 255.0).round() as u8
                    } else {
                        255
                    };
                    out.push(a);
                }
                (*width, *height, out)
            }
        }
    }
}

/// One frame in an animated image (APNG, GIF, animated WebP, Piskel).
#[derive(Debug, Clone, PartialEq)]
pub struct FrameData {
    pub buffer: PixelBuffer,
    /// Display delay in milliseconds.
    pub delay_ms: u32,
}

/// Metadata for a page / sub-image in a multi-page container (TIFF, ICO, CUR, ICNS).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PageMeta {
    pub index: usize,
    pub width: u32,
    pub height: u32,
    pub bits_per_pixel: u16,
    pub label: String,
}

/// Complete decoded image payload returned by `viewer-core` decoders.
#[derive(Debug, Clone)]
pub struct DecodedImage {
    pub format: ImageFormat,
    /// Primary (or currently active frame/page) pixel buffer.
    pub buffer: PixelBuffer,
    /// Animation frames (empty or single-element for static images; `len() > 1` for animated).
    pub frames: Vec<FrameData>,
    /// Multi-page / sub-image descriptors (e.g., TIFF pages, ICO sizes, ICNS icons).
    pub pages: Vec<PageMeta>,
    /// Active page index (0-based).
    pub active_page: usize,
    /// Original bit depth per channel (e.g., 8, 16, 32).
    pub bit_depth: u16,
    /// Color space description (e.g., "sRGB", "Linear", "Grayscale", "CMYK->sRGB").
    pub color_space: String,
    /// True when decoded from a RAW embedded preview rather than full demosaic.
    pub is_raw_preview: bool,
    /// Optional non-fatal warnings encountered during decode.
    pub warnings: Vec<String>,
}

impl DecodedImage {
    pub fn static_image(
        format: ImageFormat,
        buffer: PixelBuffer,
        bit_depth: u16,
        color_space: impl Into<String>,
    ) -> Self {
        let w = buffer.width();
        let h = buffer.height();
        let pages = vec![PageMeta {
            index: 0,
            width: w,
            height: h,
            bits_per_pixel: bit_depth.saturating_mul(4),
            label: format!("Page 1 ({w}x{h})"),
        }];
        Self {
            format,
            buffer,
            frames: Vec::new(),
            pages,
            active_page: 0,
            bit_depth,
            color_space: color_space.into(),
            is_raw_preview: false,
            warnings: Vec::new(),
        }
    }

    pub fn width(&self) -> u32 {
        self.buffer.width()
    }

    pub fn height(&self) -> u32 {
        self.buffer.height()
    }

    pub fn is_animated(&self) -> bool {
        self.frames.len() > 1
    }

    /// Total heap bytes consumed by pixel buffers across primary buffer and frames.
    pub fn byte_size(&self) -> usize {
        let frames_bytes: usize = self.frames.iter().map(|f| f.buffer.byte_size()).sum();
        self.buffer.byte_size() + frames_bytes
    }

    /// Sample a pixel on the primary buffer.
    pub fn sample_pixel(&self, x: u32, y: u32) -> Option<PixelSample> {
        self.buffer.sample_pixel(x, y)
    }

    /// Sample a pixel on a specific animation frame (falls back to primary buffer if static).
    pub fn sample_frame_pixel(&self, frame_idx: usize, x: u32, y: u32) -> Option<PixelSample> {
        if let Some(frame) = self.frames.get(frame_idx) {
            frame.buffer.sample_pixel(x, y)
        } else if frame_idx == 0 {
            self.buffer.sample_pixel(x, y)
        } else {
            None
        }
    }
}
