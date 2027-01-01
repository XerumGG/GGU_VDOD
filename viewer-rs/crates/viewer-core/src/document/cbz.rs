use std::cmp::Ordering;
use std::collections::HashSet;
use std::fs::File;
use std::io::{Cursor, Read};
use std::path::Path;

use crate::buffer::PixelBuffer;
use crate::decoders::{decode_bytes, DecodeOptions};
use crate::document::{
    finalize_rendered_rgba, DocumentMetadata, DocumentProbeResult, OutlineItem, RenderedDocPage,
};
use crate::error::{Result, ViewerError};

/// Natural numeric string comparison (`page2.jpg` < `page10.jpg`, case-insensitive ASCII).
pub fn natural_cmp(a: &str, b: &str) -> Ordering {
    let ab = a.as_bytes();
    let bb = b.as_bytes();
    let mut i = 0usize;
    let mut j = 0usize;

    while i < ab.len() && j < bb.len() {
        let ca = ab[i];
        let cb = bb[j];
        if ca.is_ascii_digit() && cb.is_ascii_digit() {
            let a_start = i;
            while i < ab.len() && ab[i].is_ascii_digit() {
                i += 1;
            }
            let b_start = j;
            while j < bb.len() && bb[j].is_ascii_digit() {
                j += 1;
            }
            let a_digits = &ab[a_start..i];
            let b_digits = &bb[b_start..j];
            let a_trimmed = strip_leading_zeros(a_digits);
            let b_trimmed = strip_leading_zeros(b_digits);
            let ord = a_trimmed
                .len()
                .cmp(&b_trimmed.len())
                .then_with(|| a_trimmed.cmp(b_trimmed))
                .then_with(|| a_digits.len().cmp(&b_digits.len()));
            if ord != Ordering::Equal {
                return ord;
            }
        } else {
            let ord = ca.to_ascii_lowercase().cmp(&cb.to_ascii_lowercase());
            if ord != Ordering::Equal {
                return ord;
            }
            i += 1;
            j += 1;
        }
    }
    ab.len().cmp(&bb.len()).then_with(|| a.cmp(b))
}

fn strip_leading_zeros(digits: &[u8]) -> &[u8] {
    let first_nonzero = digits.iter().position(|&b| b != b'0').unwrap_or(digits.len());
    &digits[first_nonzero..]
}

fn is_supported_cbz_image(name: &str) -> bool {
    let norm = name.replace('\\', "/");
    if norm.ends_with('/') || norm.starts_with("__MACOSX/") || norm.contains("/__MACOSX/") {
        return false;
    }
    let file_part = norm.rsplit('/').next().unwrap_or(&norm);
    if file_part.is_empty() || file_part.starts_with("._") || file_part.starts_with('.') {
        return false;
    }
    let Some(ext) = file_part.rsplit('.').next() else {
        return false;
    };
    matches!(
        ext.to_ascii_lowercase().as_str(),
        "png" | "apng" | "jpg" | "jpeg" | "jpe" | "jfif" | "webp" | "gif" | "bmp" | "dib" | "tif"
            | "tiff" | "qoi" | "tga" | "jxl" | "avif" | "heic" | "pnm" | "ppm" | "pgm" | "pbm"
    )
}

/// List all supported image entries inside a `.cbz` archive in natural numeric order,
/// immediately dropping the Windows file handle (`WinError 32` safe).
pub fn list_cbz_image_entries(path: &Path) -> Result<Vec<String>> {
    let mut entries = {
        let file = File::open(path)?;
        let mut archive = zip::ZipArchive::new(file)
            .map_err(|e| ViewerError::DecodeError(format!("invalid CBZ zip archive: {e}")))?;
        let mut names = Vec::new();
        for i in 0..archive.len() {
            if let Ok(entry) = archive.by_index_raw(i) {
                let name = entry.name().to_string();
                if is_supported_cbz_image(&name) {
                    names.push(name);
                }
            }
        }
        names
    };
    entries.sort_by(|a, b| natural_cmp(a, b));
    Ok(entries)
}

/// Pure-Rust zero-dependency `.cbz` probe: extracts naturally-sorted page count, page dimensions,
/// and folder/chapter `OutlineItem`s without holding any file handle open.
pub fn probe_cbz_document(path: &Path) -> Result<DocumentProbeResult> {
    let entries = list_cbz_image_entries(path)?;
    if entries.is_empty() {
        return Err(ViewerError::DecodeError(
            "CBZ archive contains no supported image pages".into(),
        ));
    }

    // Build chapter outline from subdirectories if present
    let mut outline = Vec::new();
    let mut seen_folders: HashSet<String> = HashSet::new();
    for (idx, name) in entries.iter().enumerate() {
        let norm = name.replace('\\', "/");
        if let Some((folder, _)) = norm.rsplit_once('/') {
            if !folder.is_empty() && seen_folders.insert(folder.to_string()) {
                let label = folder.rsplit('/').next().unwrap_or(folder).to_string();
                let level = folder.matches('/').count().min(3) as u8;
                outline.push(OutlineItem {
                    title: label,
                    page_index: idx,
                    level,
                    children: Vec::new(),
                });
            }
        }
    }

    // Probe image dimensions quickly via header read (dropping file handle immediately)
    let page_sizes_pt = {
        let file = File::open(path)?;
        let mut archive = zip::ZipArchive::new(file)
            .map_err(|e| ViewerError::DecodeError(format!("invalid CBZ zip archive: {e}")))?;
        let mut sizes = Vec::with_capacity(entries.len());
        for name in &entries {
            let mut dims = (800.0f32, 1100.0f32);
            if let Ok(mut entry) = archive.by_name(name) {
                // Header read up to 64 KiB suffices for PNG/JPEG/WebP/GIF/BMP/QOI/TIFF headers
                let mut head = Vec::with_capacity(65_536);
                if entry.by_ref().take(65_536).read_to_end(&mut head).is_ok() {
                    if let Ok(reader) =
                        image::ImageReader::new(Cursor::new(&head)).with_guessed_format()
                    {
                        if let Ok((w, h)) = reader.into_dimensions() {
                            if w > 0 && h > 0 {
                                dims = (w as f32, h as f32);
                            }
                        }
                    }
                }
            }
            sizes.push(dims);
        }
        sizes
    };

    let title = path
        .file_stem()
        .and_then(|s| s.to_str())
        .map(ToString::to_string);
    let page_count = entries.len();
    let metadata = DocumentMetadata {
        title,
        format_version: Some("CBZ".to_string()),
        page_count,
        ..Default::default()
    };

    Ok(DocumentProbeResult {
        page_count,
        page_sizes_pt,
        metadata,
        outline,
        office_doc: None,
    })
}

/// Pure-Rust zero-dependency `.cbz` page renderer: extracts a single page by 0-based index,
/// immediately drops the ZIP handle, and decodes via `viewer-core`'s existing image decoders.
pub fn render_cbz_page(
    path: &Path,
    page_index_0based: usize,
    rotation_deg: u16,
    invert: bool,
) -> Result<RenderedDocPage> {
    let entries = list_cbz_image_entries(path)?;
    let entry_name = entries
        .get(page_index_0based)
        .ok_or(ViewerError::InvalidPage(page_index_0based))?;

    let raw_bytes = {
        let file = File::open(path)?;
        let mut archive = zip::ZipArchive::new(file)
            .map_err(|e| ViewerError::DecodeError(format!("invalid CBZ zip archive: {e}")))?;
        let mut entry = archive
            .by_name(entry_name)
            .map_err(|e| ViewerError::DecodeError(format!("CBZ entry read error: {e}")))?;
        let mut buf = Vec::with_capacity(entry.size().min(64 * 1024 * 1024) as usize);
        entry.read_to_end(&mut buf)?;
        buf
    };

    let decoded = decode_bytes(&raw_bytes, Some(Path::new(entry_name)), &DecodeOptions::default())?;
    let (width, height, rgba) = match decoded.buffer {
        PixelBuffer::Rgba8 {
            width,
            height,
            data,
        } => (width, height, data),
        PixelBuffer::Rgba32F {
            width,
            height,
            data,
            ..
        } => {
            let mut out = Vec::with_capacity((width as usize) * (height as usize) * 4);
            for px in data.as_chunks::<4>().0 {
                out.push((px[0].clamp(0.0, 1.0) * 255.0).round() as u8);
                out.push((px[1].clamp(0.0, 1.0) * 255.0).round() as u8);
                out.push((px[2].clamp(0.0, 1.0) * 255.0).round() as u8);
                out.push((px[3].clamp(0.0, 1.0) * 255.0).round() as u8);
            }
            (width, height, out)
        }
    };

    finalize_rendered_rgba(width, height, rgba, rotation_deg, invert)
}
