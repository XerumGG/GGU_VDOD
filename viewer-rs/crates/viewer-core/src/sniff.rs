use std::fs::File;
use std::io::Read;
use std::path::Path;

use flate2::read::GzDecoder;
use serde::{Deserialize, Serialize};

use crate::error::Result;

/// Maximum header bytes inspected during format sniffing.
pub const SNIFF_HEADER_BYTES: usize = 8192;

/// Every image format recognized by `viewer-core`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum ImageFormat {
    // Standard & Animated
    Png,
    Apng,
    Jpeg,
    WebP,
    Gif,
    Bmp,
    Dib,
    Tiff,
    Ico,
    Cur,
    Ani,
    Icns,
    Qoi,
    Tga,
    Pnm,
    Pcx,

    // VFX & Game Textures
    Exr,
    Hdr,
    Pfm,
    Dds,
    Ktx2,
    Vtf,
    Psd,

    // Pixel Art & Containers
    Kra,
    Ora,
    Piskel,
    Aseprite,
    Rpgmvp,

    // Vector
    Svg,
    Svgz,
    VectorDrawable,

    // Camera RAW (Fast Preview Path)
    Dng,
    Cr2,
    Cr3,
    Nef,
    Arw,
    Raf,
    Orf,
    Rw2,

    // Native next-gen (decoded via jxl-oxide) & Exotic / Layer B (ImageMagick optional fallback)
    Avif,
    Heic,
    Jxl,
    Jp2,
    Wmf,
    Emf,
    Eps,
    Ras,
    Sgi,
    Wbmp,
    Xbm,
    Xpm,
    Xcf,
    Dcm,
    Fits,
    Dpx,
    Jxr,
    Psb,

    Unknown,
}

impl ImageFormat {
    pub fn mime(self) -> &'static str {
        match self {
            Self::Png => "image/png",
            Self::Apng => "image/apng",
            Self::Jpeg => "image/jpeg",
            Self::WebP => "image/webp",
            Self::Gif => "image/gif",
            Self::Bmp => "image/bmp",
            Self::Dib => "image/bmp",
            Self::Tiff => "image/tiff",
            Self::Ico => "image/x-icon",
            Self::Cur => "image/x-win-bitmap",
            Self::Ani => "application/x-navi-animation",
            Self::Icns => "image/icns",
            Self::Qoi => "image/qoi",
            Self::Tga => "image/x-tga",
            Self::Pnm => "image/x-portable-anymap",
            Self::Pcx => "image/x-pcx",
            Self::Exr => "image/x-exr",
            Self::Hdr => "image/vnd.radiance",
            Self::Pfm => "image/x-portable-floatmap",
            Self::Dds => "image/vnd.ms-dds",
            Self::Ktx2 => "image/ktx2",
            Self::Vtf => "image/x-vtf",
            Self::Psd => "image/vnd.adobe.photoshop",
            Self::Kra => "application/x-krita",
            Self::Ora => "image/openraster",
            Self::Piskel => "application/x-piskel+json",
            Self::Aseprite => "image/x-aseprite",
            Self::Rpgmvp => "application/x-rpgmvp",
            Self::Svg => "image/svg+xml",
            Self::Svgz => "image/svg+xml",
            Self::VectorDrawable => "application/vnd.android.vectordrawable+xml",
            Self::Dng => "image/x-adobe-dng",
            Self::Cr2 => "image/x-canon-cr2",
            Self::Cr3 => "image/x-canon-cr3",
            Self::Nef => "image/x-nikon-nef",
            Self::Arw => "image/x-sony-arw",
            Self::Raf => "image/x-fuji-raf",
            Self::Orf => "image/x-olympus-orf",
            Self::Rw2 => "image/x-panasonic-rw2",
            Self::Avif => "image/avif",
            Self::Heic => "image/heic",
            Self::Jxl => "image/jxl",
            Self::Jp2 => "image/jp2",
            Self::Wmf => "image/wmf",
            Self::Emf => "image/emf",
            Self::Eps => "application/postscript",
            Self::Ras => "image/x-cmu-raster",
            Self::Sgi => "image/sgi",
            Self::Wbmp => "image/vnd.wap.wbmp",
            Self::Xbm => "image/x-xbitmap",
            Self::Xpm => "image/x-xpixmap",
            Self::Xcf => "image/x-xcf",
            Self::Dcm => "application/dicom",
            Self::Fits => "image/fits",
            Self::Dpx => "image/x-dpx",
            Self::Jxr => "image/jxr",
            Self::Psb => "image/vnd.adobe.photoshop.psb",
            Self::Unknown => "application/octet-stream",
        }
    }

    pub fn expected_extensions(self) -> &'static [&'static str] {
        match self {
            Self::Png => &["png"],
            Self::Apng => &["apng", "png"],
            Self::Jpeg => &["jpg", "jpeg", "jpe", "jfif"],
            Self::WebP => &["webp"],
            Self::Gif => &["gif"],
            Self::Bmp => &["bmp", "dib"],
            Self::Dib => &["dib"],
            Self::Tiff => &["tif", "tiff"],
            Self::Ico => &["ico"],
            Self::Cur => &["cur"],
            Self::Ani => &["ani"],
            Self::Icns => &["icns"],
            Self::Qoi => &["qoi"],
            Self::Tga => &["tga", "icb", "vda", "vst"],
            Self::Pnm => &["pnm", "pbm", "pgm", "ppm", "pam"],
            Self::Pcx => &["pcx"],
            Self::Exr => &["exr"],
            Self::Hdr => &["hdr", "pic", "rgbe"],
            Self::Pfm => &["pfm"],
            Self::Dds => &["dds"],
            Self::Ktx2 => &["ktx2"],
            Self::Vtf => &["vtf"],
            Self::Psd => &["psd"],
            Self::Kra => &["kra"],
            Self::Ora => &["ora"],
            Self::Piskel => &["piskel"],
            Self::Aseprite => &["ase", "aseprite"],
            Self::Rpgmvp => &["rpgmvp", "png_"],
            Self::Svg => &["svg"],
            Self::Svgz => &["svgz"],
            Self::VectorDrawable => &["xml"],
            Self::Dng => &["dng"],
            Self::Cr2 => &["cr2"],
            Self::Cr3 => &["cr3"],
            Self::Nef => &["nef"],
            Self::Arw => &["arw"],
            Self::Raf => &["raf"],
            Self::Orf => &["orf"],
            Self::Rw2 => &["rw2"],
            Self::Avif => &["avif"],
            Self::Heic => &["heic", "heif", "hif"],
            Self::Jxl => &["jxl"],
            Self::Jp2 => &["jp2", "j2k", "j2c", "jpc", "jpm"],
            Self::Wmf => &["wmf"],
            Self::Emf => &["emf"],
            Self::Eps => &["eps", "ps"],
            Self::Ras => &["ras", "sun"],
            Self::Sgi => &["sgi", "rgb", "rgba", "bw"],
            Self::Wbmp => &["wbmp"],
            Self::Xbm => &["xbm"],
            Self::Xpm => &["xpm"],
            Self::Xcf => &["xcf"],
            Self::Dcm => &["dcm", "dicom"],
            Self::Fits => &["fits", "fit", "fts"],
            Self::Dpx => &["dpx"],
            Self::Jxr => &["jxr", "wdp", "hdp"],
            Self::Psb => &["psb"],
            Self::Unknown => &[],
        }
    }

    /// True if this format requires the optional Layer B ImageMagick backend by default.
    pub fn is_layer_b_exotic(self) -> bool {
        matches!(
            self,
            Self::Avif
                | Self::Heic
                | Self::Jp2
                | Self::Wmf
                | Self::Emf
                | Self::Eps
                | Self::Ras
                | Self::Sgi
                | Self::Wbmp
                | Self::Xbm
                | Self::Xpm
                | Self::Xcf
                | Self::Dcm
                | Self::Fits
                | Self::Dpx
                | Self::Jxr
                | Self::Psb
        )
    }

    /// True if this format is a Camera RAW format.
    pub fn is_camera_raw(self) -> bool {
        matches!(
            self,
            Self::Dng
                | Self::Cr2
                | Self::Cr3
                | Self::Nef
                | Self::Arw
                | Self::Raf
                | Self::Orf
                | Self::Rw2
        )
    }

    /// True if this format is a vector image that supports resolution-independent scaling.
    pub fn is_vector(self) -> bool {
        matches!(self, Self::Svg | Self::Svgz | Self::VectorDrawable)
    }

    /// True if this format produces floating-point HDR pixel data natively.
    pub fn is_hdr_native(self) -> bool {
        matches!(self, Self::Exr | Self::Hdr | Self::Pfm)
    }
}

/// Result of inspecting file magic bytes (and comparing against its path extension).
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct SniffResult {
    pub format: ImageFormat,
    pub mime: &'static str,
    pub extension_mismatch: bool,
    pub declared_extension: Option<String>,
    pub expected_extensions: &'static [&'static str],
}

/// Sniff up to [`SNIFF_HEADER_BYTES`] from a file on disk, immediately closing the handle
/// (strict Windows `WinError 32` safety).
pub fn sniff_file(path: &Path) -> Result<SniffResult> {
    let buf = {
        let mut file = File::open(path)?;
        let mut buf = vec![0u8; SNIFF_HEADER_BYTES];
        let mut read_total = 0;
        while read_total < SNIFF_HEADER_BYTES {
            let n = file.read(&mut buf[read_total..])?;
            if n == 0 {
                break;
            }
            read_total += n;
        }
        buf.truncate(read_total);
        buf
    };
    Ok(sniff_bytes(&buf, Some(path)))
}

/// Classify an image format from its leading bytes (up to 8192 bytes inspected) and optional path.
pub fn sniff_bytes(bytes: &[u8], path: Option<&Path>) -> SniffResult {
    let head = &bytes[..bytes.len().min(SNIFF_HEADER_BYTES)];
    let declared_ext = path
        .and_then(|p| p.extension())
        .and_then(|e| e.to_str())
        .map(|s| s.to_ascii_lowercase());

    let format = detect_format(head, declared_ext.as_deref());
    let expected = format.expected_extensions();

    let extension_mismatch = match (&declared_ext, format) {
        (Some(ext), fmt) if fmt != ImageFormat::Unknown && !expected.is_empty() => {
            !expected.contains(&ext.as_str())
        }
        _ => false,
    };

    SniffResult {
        format,
        mime: format.mime(),
        extension_mismatch,
        declared_extension: declared_ext,
        expected_extensions: expected,
    }
}

fn detect_format(head: &[u8], ext: Option<&str>) -> ImageFormat {
    if head.is_empty() {
        return ImageFormat::Unknown;
    }

    // 1. PNG / APNG
    if head.starts_with(&[0x89, b'P', b'N', b'G', 0x0D, 0x0A, 0x1A, 0x0A]) {
        if has_png_actl_chunk(head) {
            return ImageFormat::Apng;
        }
        return ImageFormat::Png;
    }

    // 2. JPEG
    if head.len() >= 3 && head[0] == 0xFF && head[1] == 0xD8 && head[2] == 0xFF {
        return ImageFormat::Jpeg;
    }

    // 3. WebP (RIFF....WEBP) / Windows Animated Cursor (RIFF....ACON)
    if head.len() >= 12 && &head[0..4] == b"RIFF" {
        if &head[8..12] == b"WEBP" {
            return ImageFormat::WebP;
        }
        if &head[8..12] == b"ACON" {
            return ImageFormat::Ani;
        }
    }

    // 4. GIF
    if head.starts_with(b"GIF87a") || head.starts_with(b"GIF89a") {
        return ImageFormat::Gif;
    }

    // 5. OpenEXR
    if head.starts_with(&[0x76, 0x2F, 0x31, 0x01]) {
        return ImageFormat::Exr;
    }

    // 6. Radiance HDR
    if head.starts_with(b"#?RADIANCE") || head.starts_with(b"#?RGBE") {
        return ImageFormat::Hdr;
    }

    // 7. KTX2
    if head.starts_with(&[0xAB, b'K', b'T', b'X', b' ', b'2', b'0', 0xBB, 0x0D, 0x0A, 0x1A, 0x0A]) {
        return ImageFormat::Ktx2;
    }

    // 8. DDS / VTF
    if head.starts_with(b"DDS ") {
        return ImageFormat::Dds;
    }
    if head.starts_with(b"VTF\0") {
        return ImageFormat::Vtf;
    }

    // 9. QOI
    if head.starts_with(b"qoif") {
        return ImageFormat::Qoi;
    }

    // 10. PSD / PSB
    if head.len() >= 6 && &head[0..4] == b"8BPS" {
        if head[4] == 0x00 && head[5] == 0x02 {
            return ImageFormat::Psb;
        }
        return ImageFormat::Psd;
    }

    // 11. ICNS
    if head.starts_with(b"icns") {
        return ImageFormat::Icns;
    }

    // 12. RPGMVP (RPG Maker MV / MZ encrypted PNG: 16-byte header starting with "RPGMV\0")
    if head.len() >= 16 && head.starts_with(b"RPGMV\0") {
        return ImageFormat::Rpgmvp;
    }

    // 13. Fuji RAF
    if head.starts_with(b"FUJIFILMCCD-RAW ") {
        return ImageFormat::Raf;
    }

    // 14. Olympus ORF (`IIRO` or `IIRS`)
    if head.starts_with(b"IIRO") || head.starts_with(b"IIRS") {
        return ImageFormat::Orf;
    }

    // 15. Panasonic RW2 (`II\x55\x00`)
    if head.starts_with(&[b'I', b'I', 0x55, 0x00]) {
        return ImageFormat::Rw2;
    }

    // 16. JPEG XR (`II\xBC\x01` or `II\xBC\x00`)
    if head.starts_with(&[0x49, 0x49, 0xBC, 0x01]) || head.starts_with(&[0x49, 0x49, 0xBC, 0x00]) {
        return ImageFormat::Jxr;
    }

    // 17. JPEG XL (codestream `FF 0A` or ISOBMFF container)
    if head.starts_with(&[0xFF, 0x0A])
        || head.starts_with(&[
            0x00, 0x00, 0x00, 0x0C, 0x4A, 0x58, 0x4C, 0x20, 0x0D, 0x0A, 0x87, 0x0A,
        ])
    {
        return ImageFormat::Jxl;
    }

    // 17b. JPEG 2000 (JP2 container or J2K/J2C codestream)
    if head.starts_with(&[
        0x00, 0x00, 0x00, 0x0C, 0x6A, 0x50, 0x20, 0x20, 0x0D, 0x0A, 0x87, 0x0A,
    ]) || head.starts_with(&[0xFF, 0x4F, 0xFF, 0x51])
    {
        return ImageFormat::Jp2;
    }

    // 17c. Aseprite (.ase / .aseprite): 128-byte header with magic 0xA5E0 LE at offset 4
    if is_likely_aseprite(head) {
        return ImageFormat::Aseprite;
    }

    // 17d. Sun Raster (.ras)
    if head.starts_with(&[0x59, 0xA6, 0x6A, 0x95]) {
        return ImageFormat::Ras;
    }

    // 17e. SGI RGB (.sgi)
    if head.len() >= 6
        && head[0] == 0x01
        && head[1] == 0xDA
        && matches!(head[2], 0 | 1)
        && matches!(head[3], 1 | 2)
        && matches!(u16::from_be_bytes([head[4], head[5]]), 1..=3)
    {
        return ImageFormat::Sgi;
    }

    // 17f. WMF (Aldus placeable or standard WMF) / EMF / EPS / PS
    if head.starts_with(&[0xD7, 0xCD, 0xC6, 0x9A])
        || (head.len() >= 6
            && matches!(head[0], 0x01 | 0x02)
            && head[1] == 0x00
            && head[2] == 0x09
            && head[3] == 0x00
            && head[4] == 0x00
            && matches!(head[5], 0x01 | 0x03))
    {
        return ImageFormat::Wmf;
    }
    if head.len() >= 44
        && head.starts_with(&[0x01, 0x00, 0x00, 0x00])
        && &head[40..44] == b" EMF"
    {
        return ImageFormat::Emf;
    }
    if head.starts_with(b"%!PS") || head.starts_with(&[0xC5, 0xD0, 0xD3, 0xC6]) {
        return ImageFormat::Eps;
    }

    // 18. GIMP XCF
    if head.starts_with(b"gimp xcf ") {
        return ImageFormat::Xcf;
    }

    // 19. DICOM (`DICM` at offset 128)
    if head.len() >= 132 && &head[128..132] == b"DICM" {
        return ImageFormat::Dcm;
    }

    // 20. FITS (`SIMPLE  =`)
    if head.starts_with(b"SIMPLE  =") {
        return ImageFormat::Fits;
    }

    // 21. DPX (`SDPX` big-endian or `XPDS` little-endian)
    if head.starts_with(b"SDPX") || head.starts_with(b"XPDS") {
        return ImageFormat::Dpx;
    }

    // 22. ISOBMFF (`ftyp` box at offset 4): CR3 / JP2 / AVIF / HEIC
    if head.len() >= 12 && &head[4..8] == b"ftyp" {
        let box_len = u32::from_be_bytes([head[0], head[1], head[2], head[3]]) as usize;
        let scan_end = box_len.clamp(12, head.len());
        let brands = &head[8..scan_end];
        if contains_brand(brands, b"crx ") {
            return ImageFormat::Cr3;
        }
        if contains_brand(brands, b"jp2 ")
            || contains_brand(brands, b"jpx ")
            || contains_brand(brands, b"jpm ")
            || contains_brand(brands, b"j2is")
        {
            return ImageFormat::Jp2;
        }
        if contains_brand(brands, b"avif") || contains_brand(brands, b"avis") {
            return ImageFormat::Avif;
        }
        if contains_brand(brands, b"heic")
            || contains_brand(brands, b"heix")
            || contains_brand(brands, b"hevc")
            || contains_brand(brands, b"hevx")
            || contains_brand(brands, b"heim")
            || contains_brand(brands, b"heis")
            || contains_brand(brands, b"mif1")
            || contains_brand(brands, b"msf1")
        {
            return ImageFormat::Heic;
        }
    }

    // 23. TIFF and TIFF-based Camera RAWs (CR2, DNG, NEF, ARW)
    if head.starts_with(&[b'I', b'I', 0x2A, 0x00]) || head.starts_with(&[b'M', b'M', 0x00, 0x2A]) {
        // Canon CR2 has `CR\x02` at offset 8..11
        if head.len() >= 11 && &head[8..10] == b"CR" && head[10] == 0x02 {
            return ImageFormat::Cr2;
        }
        // Check extension hint for TIFF-based RAW formats
        match ext {
            Some("dng") => return ImageFormat::Dng,
            Some("nef") => return ImageFormat::Nef,
            Some("arw") => return ImageFormat::Arw,
            Some("cr2") => return ImageFormat::Cr2,
            _ => {}
        }
        // Detect DNGVersion tag (0xC612) in IFD0 even if extension is wrong
        if has_tiff_tag_in_header(head, 0xC612) {
            return ImageFormat::Dng;
        }
        return ImageFormat::Tiff;
    }

    // 24. BMP / Headerless DIB
    if head.len() >= 14 && head.starts_with(b"BM") {
        let dib_size = u32::from_le_bytes([head[14.min(head.len() - 1)], 0, 0, 0]);
        let _ = dib_size;
        if head.len() >= 18 {
            let hdr_size = u32::from_le_bytes([head[14], head[15], head[16], head[17]]);
            if matches!(hdr_size, 12 | 40 | 52 | 56 | 64 | 108 | 124) {
                return ImageFormat::Bmp;
            }
        } else {
            return ImageFormat::Bmp;
        }
    }
    if is_likely_dib(head) {
        return ImageFormat::Dib;
    }

    // 25. ICO / CUR
    if head.len() >= 6 && head[0] == 0x00 && head[1] == 0x00 {
        let count = u16::from_le_bytes([head[4], head[5]]);
        if count > 0 {
            if head[2] == 0x01 && head[3] == 0x00 {
                return ImageFormat::Ico;
            }
            if head[2] == 0x02 && head[3] == 0x00 {
                return ImageFormat::Cur;
            }
        }
    }

    // 26. ZIP-based layered containers (.kra / .ora)
    if head.starts_with(&[b'P', b'K', 0x03, 0x04]) {
        if find_subslice(head, b"application/x-krita").is_some()
            || find_subslice(head, b"maindoc.xml").is_some()
        {
            return ImageFormat::Kra;
        }
        if find_subslice(head, b"image/openraster").is_some()
            || find_subslice(head, b"stack.xml").is_some()
        {
            return ImageFormat::Ora;
        }
        if find_subslice(head, b"mergedimage.png").is_some() {
            return match ext {
                Some("ora") => ImageFormat::Ora,
                _ => ImageFormat::Kra,
            };
        }
        match ext {
            Some("kra") => return ImageFormat::Kra,
            Some("ora") => return ImageFormat::Ora,
            _ => {}
        }
    }

    // 27. Gzipped SVG (.svgz)
    if head.len() >= 2
        && head[0] == 0x1F
        && head[1] == 0x8B
        && (is_gzipped_svg(head) || ext == Some("svgz"))
    {
        return ImageFormat::Svgz;
    }

    // 28. PFM (`PF` or `Pf` followed by whitespace)
    if head.len() >= 3
        && head[0] == b'P'
        && (head[1] == b'F' || head[1] == b'f')
        && head[2].is_ascii_whitespace()
    {
        return ImageFormat::Pfm;
    }

    // 29. PNM (`P1`..`P7` followed by whitespace)
    if head.len() >= 3
        && head[0] == b'P'
        && (b'1'..=b'7').contains(&head[1])
        && head[2].is_ascii_whitespace()
    {
        return ImageFormat::Pnm;
    }

    // 30. Text/XML/JSON formats: SVG, Android VectorDrawable XML, Piskel JSON
    if let Some(text_fmt) = detect_text_format(head) {
        return text_fmt;
    }

    // 31. PCX (128-byte header starting with 0x0A, valid version & encoding)
    if is_likely_pcx(head, ext) {
        return ImageFormat::Pcx;
    }

    // 32. TGA (header validation + optional footer check)
    if is_likely_tga(head, ext) {
        return ImageFormat::Tga;
    }

    // 33. Extension fallback for formats that couldn't be uniquely identified from header alone
    if let Some(e) = ext {
        return match e {
            "dng" => ImageFormat::Dng,
            "cr2" => ImageFormat::Cr2,
            "cr3" => ImageFormat::Cr3,
            "nef" => ImageFormat::Nef,
            "arw" => ImageFormat::Arw,
            "raf" => ImageFormat::Raf,
            "orf" => ImageFormat::Orf,
            "rw2" => ImageFormat::Rw2,
            "dib" => ImageFormat::Dib,
            "ase" | "aseprite" => ImageFormat::Aseprite,
            "ani" => ImageFormat::Ani,
            "vtf" => ImageFormat::Vtf,
            "avif" => ImageFormat::Avif,
            "heic" | "heif" | "hif" => ImageFormat::Heic,
            "jxl" => ImageFormat::Jxl,
            "jp2" | "j2k" | "j2c" | "jpc" | "jpm" => ImageFormat::Jp2,
            "wmf" => ImageFormat::Wmf,
            "emf" => ImageFormat::Emf,
            "eps" | "ps" => ImageFormat::Eps,
            "ras" | "sun" => ImageFormat::Ras,
            "sgi" | "rgb" | "rgba" | "bw" => ImageFormat::Sgi,
            "wbmp" => ImageFormat::Wbmp,
            "xbm" => ImageFormat::Xbm,
            "xpm" => ImageFormat::Xpm,
            "xcf" => ImageFormat::Xcf,
            "dcm" | "dicom" => ImageFormat::Dcm,
            "fits" | "fit" | "fts" => ImageFormat::Fits,
            "dpx" => ImageFormat::Dpx,
            "jxr" | "wdp" | "hdp" => ImageFormat::Jxr,
            "psb" => ImageFormat::Psb,
            "rpgmvp" | "png_" => ImageFormat::Rpgmvp,
            _ => ImageFormat::Unknown,
        };
    }

    ImageFormat::Unknown
}

fn has_png_actl_chunk(head: &[u8]) -> bool {
    // Walk PNG chunks within `head` until `IDAT` or end of buffer.
    let mut offset = 8usize;
    while offset + 8 <= head.len() {
        let len = u32::from_be_bytes([
            head[offset],
            head[offset + 1],
            head[offset + 2],
            head[offset + 3],
        ]) as usize;
        let chunk_type = &head[offset + 4..offset + 8];
        if chunk_type == b"acTL" {
            return true;
        }
        if chunk_type == b"IDAT" || chunk_type == b"IEND" {
            return false;
        }
        match offset.checked_add(12).and_then(|v| v.checked_add(len)) {
            Some(next) => offset = next,
            None => break,
        }
    }
    false
}

fn contains_brand(brands: &[u8], target: &[u8; 4]) -> bool {
    let mut i = 0;
    while i + 4 <= brands.len() {
        if &brands[i..i + 4] == target {
            return true;
        }
        i += 4;
    }
    false
}

fn has_tiff_tag_in_header(head: &[u8], tag_id: u16) -> bool {
    if head.len() < 8 {
        return false;
    }
    let little = head[0] == b'I';
    let read_u16 = |off: usize| -> Option<u16> {
        let b = head.get(off..off + 2)?;
        Some(if little {
            u16::from_le_bytes([b[0], b[1]])
        } else {
            u16::from_be_bytes([b[0], b[1]])
        })
    };
    let read_u32 = |off: usize| -> Option<u32> {
        let b = head.get(off..off + 4)?;
        Some(if little {
            u32::from_le_bytes([b[0], b[1], b[2], b[3]])
        } else {
            u32::from_be_bytes([b[0], b[1], b[2], b[3]])
        })
    };

    let Some(ifd0) = read_u32(4) else {
        return false;
    };
    let ifd0 = ifd0 as usize;
    let Some(count) = read_u16(ifd0) else {
        return false;
    };
    for i in 0..(count as usize).min(256) {
        let entry_off = ifd0 + 2 + i * 12;
        if let Some(tag) = read_u16(entry_off) {
            if tag == tag_id {
                return true;
            }
        } else {
            break;
        }
    }
    false
}

fn is_gzipped_svg(head: &[u8]) -> bool {
    let mut decoder = GzDecoder::new(head);
    let mut out = [0u8; 1024];
    let mut total = 0;
    while total < out.len() {
        match decoder.read(&mut out[total..]) {
            Ok(0) => break,
            Ok(n) => total += n,
            Err(_) => break,
        }
    }
    if total == 0 {
        return false;
    }
    if let Ok(text) = std::str::from_utf8(&out[..total]) {
        let lower = text.to_ascii_lowercase();
        return lower.contains("<svg");
    }
    false
}

fn detect_text_format(head: &[u8]) -> Option<ImageFormat> {
    // Strip UTF-8 BOM if present
    let slice = head.strip_prefix(&[0xEF, 0xBB, 0xBF]).unwrap_or(head);
    // Must be valid UTF-8 prefix (tolerate trailing partial multi-byte char)
    let text = match std::str::from_utf8(slice) {
        Ok(s) => s,
        Err(e) => std::str::from_utf8(&slice[..e.valid_up_to()]).ok()?,
    };
    let trimmed = text.trim_start();
    if trimmed.is_empty() {
        return None;
    }

    if trimmed.starts_with('{') {
        if trimmed.contains("\"piskel\"") && trimmed.contains("\"modelVersion\"") {
            return Some(ImageFormat::Piskel);
        }
        if trimmed.contains("\"piskel\"") && trimmed.contains("\"layers\"") {
            return Some(ImageFormat::Piskel);
        }
        return None;
    }

    if trimmed.starts_with('<') {
        let lower = trimmed.to_ascii_lowercase();
        if lower.contains("<svg") {
            return Some(ImageFormat::Svg);
        }
        if lower.contains("<vector")
            && (lower.contains("android:")
                || lower.contains("schemas.android.com")
                || lower.contains("viewportwidth"))
        {
            return Some(ImageFormat::VectorDrawable);
        }
    }

    if trimmed.starts_with("/*") && trimmed.contains("XPM") && trimmed.contains("static char") {
        return Some(ImageFormat::Xpm);
    }

    if trimmed.starts_with("#define ")
        && trimmed.contains("_width ")
        && trimmed.contains("_height ")
    {
        return Some(ImageFormat::Xbm);
    }

    None
}

fn is_likely_aseprite(head: &[u8]) -> bool {
    if head.len() < 128 {
        return false;
    }
    let file_size = u32::from_le_bytes([head[0], head[1], head[2], head[3]]);
    let magic = u16::from_le_bytes([head[4], head[5]]);
    let frames = u16::from_le_bytes([head[6], head[7]]);
    let width = u16::from_le_bytes([head[8], head[9]]);
    let height = u16::from_le_bytes([head[10], head[11]]);
    let color_depth = u16::from_le_bytes([head[12], head[13]]);
    magic == 0xA5E0
        && file_size >= 128
        && frames >= 1
        && width > 0
        && height > 0
        && matches!(color_depth, 8 | 16 | 32)
}

fn is_likely_dib(head: &[u8]) -> bool {
    if head.len() < 12 {
        return false;
    }
    let hdr_size = u32::from_le_bytes([head[0], head[1], head[2], head[3]]);
    if hdr_size == 12 {
        let width = u16::from_le_bytes([head[4], head[5]]);
        let height = u16::from_le_bytes([head[6], head[7]]);
        let planes = u16::from_le_bytes([head[8], head[9]]);
        let bpp = u16::from_le_bytes([head[10], head[11]]);
        return width > 0 && height > 0 && planes == 1 && matches!(bpp, 1 | 4 | 8 | 24);
    }
    if matches!(hdr_size, 40 | 52 | 56 | 108 | 124) && head.len() >= hdr_size as usize {
        let width = i32::from_le_bytes([head[4], head[5], head[6], head[7]]);
        let height = i32::from_le_bytes([head[8], head[9], head[10], head[11]]);
        let planes = u16::from_le_bytes([head[12], head[13]]);
        let bpp = u16::from_le_bytes([head[14], head[15]]);
        let compression = u32::from_le_bytes([head[16], head[17], head[18], head[19]]);
        return width > 0
            && width <= 65_535
            && height != 0
            && height.unsigned_abs() <= 65_535
            && planes == 1
            && matches!(bpp, 1 | 4 | 8 | 16 | 24 | 32)
            && matches!(compression, 0..=6);
    }
    false
}

fn is_likely_pcx(head: &[u8], ext: Option<&str>) -> bool {
    if head.len() < 128 {
        return false;
    }
    let manufacturer = head[0];
    let version = head[1];
    let encoding = head[2];
    let bpp = head[3];
    let xmin = u16::from_le_bytes([head[4], head[5]]);
    let ymin = u16::from_le_bytes([head[6], head[7]]);
    let xmax = u16::from_le_bytes([head[8], head[9]]);
    let ymax = u16::from_le_bytes([head[10], head[11]]);
    let reserved = head[64];
    let planes = head[65];

    let valid_hdr = manufacturer == 0x0A
        && matches!(version, 0 | 2 | 3 | 4 | 5)
        && encoding == 1
        && matches!(bpp, 1 | 2 | 4 | 8)
        && xmax >= xmin
        && ymax >= ymin
        && reserved == 0
        && matches!(planes, 1 | 3 | 4);

    if !valid_hdr {
        return false;
    }
    // Require either `.pcx` extension or non-zero dimensions with valid bytes_per_line
    let bpl = u16::from_le_bytes([head[66], head[67]]);
    let width = (xmax - xmin) as u32 + 1;
    let min_bpl = (width * (bpp as u32)).div_ceil(8);
    ext == Some("pcx") || (bpl > 0 && (bpl as u32) >= min_bpl)
}

fn is_likely_tga(head: &[u8], ext: Option<&str>) -> bool {
    if head.len() < 18 {
        return false;
    }
    let color_map_type = head[1];
    let image_type = head[2];
    let width = u16::from_le_bytes([head[12], head[13]]);
    let height = u16::from_le_bytes([head[14], head[15]]);
    let pixel_depth = head[16];

    let valid_cm = color_map_type <= 1;
    let valid_type = matches!(image_type, 1 | 2 | 3 | 9 | 10 | 11);
    let valid_depth = matches!(pixel_depth, 8 | 15 | 16 | 24 | 32);
    let valid_dims = width > 0 && height > 0;

    if !(valid_cm && valid_type && valid_depth && valid_dims) {
        return false;
    }

    // Strong footer check if entire small file fits in header buffer
    if head.len() >= 26 && &head[head.len() - 18..] == b"TRUEVISION-XFILE.\0" {
        return true;
    }

    // Otherwise check extension or strict zero colormap fields when color_map_type == 0
    if matches!(ext, Some("tga" | "icb" | "vda" | "vst")) {
        return true;
    }
    color_map_type == 0
        && head[3..8] == [0, 0, 0, 0, 0]
        && matches!(image_type, 2 | 3 | 10 | 11)
        && matches!(pixel_depth, 24 | 32)
}

fn find_subslice(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    if needle.is_empty() || needle.len() > haystack.len() {
        return None;
    }
    haystack.windows(needle.len()).position(|w| w == needle)
}
