pub mod containers;
pub mod magick_fallback;
pub mod raw_preview;
pub mod standard;
pub mod vector;
pub mod vfx;

use std::fs;
use std::path::{Path, PathBuf};

use crate::buffer::DecodedImage;
use crate::error::{Result, ViewerError};
use crate::sniff::{sniff_bytes, ImageFormat};

/// Default timeout for optional Layer B `magick` subprocess calls (15 seconds).
pub const DEFAULT_MAGICK_TIMEOUT_MS: u64 = 15_000;
/// Default stdout byte cap for optional Layer B `magick` subprocess calls (128 MiB).
pub const DEFAULT_MAGICK_MAX_STDOUT_BYTES: usize = 128 * 1024 * 1024;

/// Configuration options controlling how an image is decoded.
#[derive(Debug, Clone)]
pub struct DecodeOptions {
    /// Target rasterization scale for vector formats (`.svg`, `.svgz`, VectorDrawable `.xml`).
    pub vector_scale: f32,
    /// Selected 0-based page/sub-image index for multi-page formats (TIFF, ICO, CUR, ICNS).
    pub page_index: usize,
    /// Selected layer/AOV name for multi-layer formats (e.g., OpenEXR). `None` selects default RGBA/first layer.
    pub layer_name: Option<String>,
    /// Optional path to Layer B ImageMagick (`magick` / `magick.exe`) executable.
    pub magick_path: Option<PathBuf>,
    /// Timeout in milliseconds for optional `magick` subprocess decoding.
    pub magick_timeout_ms: u64,
    /// Maximum stdout bytes accepted from `magick` subprocess before aborting.
    pub magick_max_stdout_bytes: usize,
    /// If true and `magick_path` is provided, request full RAW demosaic via `magick` instead of embedded JPEG preview.
    pub prefer_full_raw_demosaic: bool,
}

impl Default for DecodeOptions {
    fn default() -> Self {
        Self {
            vector_scale: 1.0,
            page_index: 0,
            layer_name: None,
            magick_path: None,
            magick_timeout_ms: DEFAULT_MAGICK_TIMEOUT_MS,
            magick_max_stdout_bytes: DEFAULT_MAGICK_MAX_STDOUT_BYTES,
            prefer_full_raw_demosaic: false,
        }
    }
}

/// Decode an image file from disk.
///
/// Enforces strict Windows `WinError 32` safety: the file handle is opened, read into memory,
/// and closed immediately before decoding starts.
pub fn decode_file(path: &Path, options: &DecodeOptions) -> Result<DecodedImage> {
    // Open, read all bytes, and drop the file handle immediately.
    let bytes = fs::read(path)?;
    decode_bytes(&bytes, Some(path), options)
}

/// Decode an image from in-memory bytes using magic-byte sniffing (ignoring misleading extensions).
pub fn decode_bytes(
    bytes: &[u8],
    path: Option<&Path>,
    options: &DecodeOptions,
) -> Result<DecodedImage> {
    let sniff = sniff_bytes(bytes, path);
    let format = sniff.format;

    if format == ImageFormat::Unknown {
        // Non-Image containers (Document, Video, Audio), non-MPEG-TS `.ts`, and excluded extensions
        // must never fall back to `magick`.
        if sniff.container_kind != crate::sniff::ContainerKind::Image {
            return Err(ViewerError::UnsupportedFormat(
                path.map(|p| p.display().to_string())
                    .unwrap_or_else(|| format!("non-image container {:?}", sniff.container_kind)),
            ));
        }
        if let Some(ext) = sniff.declared_extension.as_deref() {
            if ext == "ts" || crate::sniff::EXCLUDED_MEDIA_EXTENSIONS.contains(&ext) {
                return Err(ViewerError::UnsupportedFormat(
                    path.map(|p| p.display().to_string())
                        .unwrap_or_else(|| format!("excluded format .{ext}")),
                ));
            }
        }
        if let Some(p) = path {
            if options.magick_path.is_some() || magick_fallback::discover_magick_path().is_some() {
                return magick_fallback::decode_with_magick(p, format, options);
            }
        }
        return Err(ViewerError::UnsupportedFormat(
            path.map(|p| p.display().to_string())
                .unwrap_or_else(|| "unknown byte stream".to_string()),
        ));
    }

    // Exotic Layer B formats route directly to optional ImageMagick backend (auto-discovers magick.exe).
    if format.is_layer_b_exotic() {
        return match path {
            Some(p) => magick_fallback::decode_with_magick(p, format, options),
            None => Err(ViewerError::NeedsOptionalBackend("imagemagick".into())),
        };
    }

    // Camera RAW: optionally demosaic via ImageMagick, otherwise pure-Rust fast preview path.
    if format.is_camera_raw() {
        let has_magick =
            options.magick_path.is_some() || magick_fallback::discover_magick_path().is_some();
        if options.prefer_full_raw_demosaic && has_magick {
            if let Some(p) = path {
                if let Ok(img) = magick_fallback::decode_with_magick(p, format, options) {
                    return Ok(img);
                }
            }
        }
        return match raw_preview::decode_raw_preview(bytes, format) {
            Ok(img) => Ok(img),
            Err(native_err) => {
                if let Some(p) = path {
                    if has_magick {
                        return magick_fallback::decode_with_magick(p, format, options);
                    }
                }
                Err(native_err)
            }
        };
    }

    let native_result = match format {
        ImageFormat::Png | ImageFormat::Apng => standard::decode_png_or_apng(bytes, format),
        ImageFormat::Jpeg => standard::decode_jpeg(bytes),
        ImageFormat::WebP => standard::decode_webp(bytes),
        ImageFormat::Gif => standard::decode_gif(bytes),
        ImageFormat::Bmp => standard::decode_via_image_crate(bytes, image::ImageFormat::Bmp, format),
        ImageFormat::Dib => standard::decode_dib(bytes),
        ImageFormat::Qoi => standard::decode_via_image_crate(bytes, image::ImageFormat::Qoi, format),
        ImageFormat::Tga => standard::decode_via_image_crate(bytes, image::ImageFormat::Tga, format),
        ImageFormat::Pnm => standard::decode_via_image_crate(bytes, image::ImageFormat::Pnm, format),
        ImageFormat::Tiff => standard::decode_tiff(bytes, options.page_index),
        ImageFormat::Ico | ImageFormat::Cur => {
            standard::decode_ico_or_cur(bytes, format, options.page_index)
        }
        ImageFormat::Ani => standard::decode_ani(bytes),
        ImageFormat::Icns => standard::decode_icns(bytes, options.page_index),
        ImageFormat::Pcx => standard::decode_pcx(bytes),

        ImageFormat::Exr => vfx::decode_exr(bytes, options.layer_name.as_deref()),
        ImageFormat::Hdr => vfx::decode_hdr(bytes),
        ImageFormat::Pfm => vfx::decode_pfm(bytes),
        ImageFormat::Dds => vfx::decode_dds(bytes),
        ImageFormat::Ktx2 => vfx::decode_ktx2(bytes),
        ImageFormat::Vtf => vfx::decode_vtf(bytes),
        ImageFormat::Psd => vfx::decode_psd(bytes),
        ImageFormat::Jxl => vfx::decode_jxl(bytes),

        ImageFormat::Kra | ImageFormat::Ora => containers::decode_kra_or_ora(bytes, format),
        ImageFormat::Piskel => containers::decode_piskel(bytes),
        ImageFormat::Aseprite => containers::decode_aseprite(bytes),
        ImageFormat::Rpgmvp => containers::decode_rpgmvp(bytes),

        ImageFormat::Svg => vector::decode_svg(bytes, options.vector_scale),
        ImageFormat::Svgz => vector::decode_svgz(bytes, options.vector_scale),
        ImageFormat::VectorDrawable => {
            vector::decode_vector_drawable(bytes, options.vector_scale)
        }

        // Already handled above
        ImageFormat::Dng
        | ImageFormat::Cr2
        | ImageFormat::Cr3
        | ImageFormat::Nef
        | ImageFormat::Arw
        | ImageFormat::Raf
        | ImageFormat::Orf
        | ImageFormat::Rw2
        | ImageFormat::Raw
        | ImageFormat::Avif
        | ImageFormat::Heic
        | ImageFormat::Jp2
        | ImageFormat::Jng
        | ImageFormat::Jbig2
        | ImageFormat::Cin
        | ImageFormat::Ilbm
        | ImageFormat::Pict
        | ImageFormat::Fax
        | ImageFormat::Otb
        | ImageFormat::Pdb
        | ImageFormat::Xwd
        | ImageFormat::Miff
        | ImageFormat::Viff
        | ImageFormat::Cut
        | ImageFormat::Tim
        | ImageFormat::Rla
        | ImageFormat::Palm
        | ImageFormat::Wmf
        | ImageFormat::Emf
        | ImageFormat::Eps
        | ImageFormat::Ras
        | ImageFormat::Sgi
        | ImageFormat::Wbmp
        | ImageFormat::Xbm
        | ImageFormat::Xpm
        | ImageFormat::Xcf
        | ImageFormat::Dcm
        | ImageFormat::Fits
        | ImageFormat::Dpx
        | ImageFormat::Jxr
        | ImageFormat::Psb
        | ImageFormat::Unknown => unreachable!(),
    };

    match native_result {
        Ok(img) => Ok(img),
        Err(native_err) => {
            if let Some(p) = path {
                if options.magick_path.is_some() || magick_fallback::discover_magick_path().is_some() {
                    if let Ok(img) = magick_fallback::decode_with_magick(p, format, options) {
                        return Ok(img);
                    }
                }
            }
            Err(native_err)
        }
    }
}
