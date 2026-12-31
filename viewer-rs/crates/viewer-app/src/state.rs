use std::collections::HashSet;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::atomic::AtomicBool;
use std::sync::Arc;

use viewer_core::{
    ContainerKind, CropRect, DecodedImage, Histogram, ImageFormat, ImageMetadata, PaletteSwatch,
    PixelBuffer, PixelSample, Rotation, TabId, TabMeta, TransformState, VideoFormat,
    VideoMediaInfo,
};

/// Virtualized horizontal tab-strip layout window with guaranteed active-tab expansion
/// and strict width budgeting so right-pinned window controls are never clipped.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct TabStripWindow {
    pub start: usize,
    pub end: usize,
    pub visible_count: usize,
    pub active_tab_width: f32,
    pub inactive_tab_width: f32,
    pub total_used_width: f32,
    pub is_compact: bool,
    pub is_pip: bool,
    pub max_scroll: usize,
}

pub const MIN_INACTIVE_TAB_WIDTH: f32 = 30.0;
pub const MAX_TAB_WIDTH: f32 = 180.0;
pub const ACTIVE_MIN_TAB_WIDTH: f32 = 160.0;
pub const TAB_GAP_PX: f32 = 2.0;

/// Compute the available pixel width for the tab strip inside the 34px titlebar
/// after pinning left (search + count badge), `+` new tab button, and right window controls.
pub fn compute_tab_strip_available_width(window_width: f32, total_tabs: usize) -> f32 {
    let left_fixed = if total_tabs > 20 { 84.0 } else { 36.0 };
    let new_tab_fixed = 34.0;
    let right_controls_fixed = 122.0; // 3 x 38px + 2 x 2px spacing + 4px padding
    let outer_margins = 20.0;
    (window_width - left_fixed - new_tab_fixed - right_controls_fixed - outer_margins).max(0.0)
}

/// Compute the virtualized slice of visible tabs and exact active/inactive widths.
/// Guarantees `total_used_width <= available_width`, keeps the active tab inside `[start..end)`
/// with at least `160.0px` width (clamped to `available_width`), and compresses inactive tabs
/// smoothly down to `30.0px` icon pips for 1 to 1,000+ tabs.
pub fn compute_visible_tab_window(
    total_tabs: usize,
    available_width: f32,
    scroll_offset: usize,
    active_index: Option<usize>,
) -> TabStripWindow {
    let avail = available_width.max(0.0);
    if total_tabs == 0 || avail < 1.0 {
        return TabStripWindow {
            start: 0,
            end: 0,
            visible_count: 0,
            active_tab_width: 0.0,
            inactive_tab_width: 0.0,
            total_used_width: 0.0,
            is_compact: false,
            is_pip: false,
            max_scroll: 0,
        };
    }

    if total_tabs == 1 {
        let w = avail.min(MAX_TAB_WIDTH);
        return TabStripWindow {
            start: 0,
            end: 1,
            visible_count: 1,
            active_tab_width: w,
            inactive_tab_width: w,
            total_used_width: w,
            is_compact: w < 84.0,
            is_pip: w <= 46.0,
            max_scroll: 0,
        };
    }

    let has_active = active_index.is_some_and(|i| i < total_tabs);
    let (visible_count, active_tab_width, inactive_tab_width) = if has_active {
        let active_min = ACTIVE_MIN_TAB_WIDTH.min(avail);
        let rem = (avail - active_min).max(0.0);
        let max_inactive = (rem / (MIN_INACTIVE_TAB_WIDTH + TAB_GAP_PX)).floor() as usize;
        let visible_inactive = (total_tabs - 1).min(max_inactive);
        let visible_count = 1 + visible_inactive;
        let gaps = (visible_count.saturating_sub(1) as f32) * TAB_GAP_PX;
        let pure_avail = (avail - gaps).max(0.0);

        if visible_inactive == 0 {
            let w = pure_avail.min(MAX_TAB_WIDTH);
            (1, w, w)
        } else {
            let equal_w = (pure_avail / visible_count as f32).min(MAX_TAB_WIDTH);
            if equal_w >= ACTIVE_MIN_TAB_WIDTH {
                (visible_count, equal_w, equal_w)
            } else {
                let act_w = ACTIVE_MIN_TAB_WIDTH.min(pure_avail);
                let inact_w = ((pure_avail - act_w) / visible_inactive as f32)
                    .clamp(MIN_INACTIVE_TAB_WIDTH, MAX_TAB_WIDTH);
                (visible_count, act_w, inact_w)
            }
        }
    } else {
        let max_vis = ((avail + TAB_GAP_PX) / (MIN_INACTIVE_TAB_WIDTH + TAB_GAP_PX))
            .floor()
            .max(1.0) as usize;
        let visible_count = total_tabs.min(max_vis);
        let gaps = (visible_count.saturating_sub(1) as f32) * TAB_GAP_PX;
        let pure_avail = (avail - gaps).max(0.0);
        let w = (pure_avail / visible_count as f32).min(MAX_TAB_WIDTH);
        (visible_count, w, w)
    };

    let max_scroll = total_tabs.saturating_sub(visible_count);
    let mut start = scroll_offset.min(max_scroll);
    if let Some(ai) = active_index.filter(|&i| i < total_tabs) {
        if ai < start {
            start = ai;
        } else if ai >= start + visible_count {
            start = (ai + 1).saturating_sub(visible_count);
        }
    }
    start = start.min(max_scroll);
    let end = (start + visible_count).min(total_tabs);
    let actual_visible = end.saturating_sub(start);
    let gaps = (actual_visible.saturating_sub(1) as f32) * TAB_GAP_PX;
    let total_used_width = if has_active && actual_visible > 0 {
        active_tab_width + ((actual_visible - 1) as f32) * inactive_tab_width + gaps
    } else {
        (actual_visible as f32) * inactive_tab_width + gaps
    };

    let is_compact = inactive_tab_width < 84.0;
    let is_pip = inactive_tab_width <= 46.0;

    TabStripWindow {
        start,
        end,
        visible_count: actual_visible,
        active_tab_width,
        inactive_tab_width,
        total_used_width,
        is_compact,
        is_pip,
        max_scroll,
    }
}

/// On-demand SHA-256 computation state for a tab.
#[derive(Debug, Clone, Default)]
pub enum Sha256State {
    #[default]
    Idle,
    Computing(Arc<AtomicBool>),
    Done(String),
    Failed(String),
}

/// Per-tab UI + metadata entry (lightweight for 1,000+ open tabs).
#[derive(Debug, Clone)]
pub struct TabEntry {
    pub meta: TabMeta,
    pub is_new_tab: bool,
    pub loading: bool,
    pub error: Option<String>,
    pub needs_magick: bool,
    pub needs_libmpv: bool,
    pub dimensions: Option<(u32, u32)>,
    pub metadata: Option<ImageMetadata>,
    pub video_info: Option<VideoMediaInfo>,
    pub histogram: Option<Histogram>,
    pub palette: Option<Vec<PaletteSwatch>>,
    pub sha256: Sha256State,
    pub generation: u64,
    pub auto_fit_pending: bool,
}

impl TabEntry {
    pub fn new_image(id: TabId, path: PathBuf) -> Self {
        let fmt = guess_format_from_extension(&path);
        let meta = TabMeta::new(id, path, fmt);
        Self {
            meta,
            is_new_tab: false,
            loading: true,
            error: None,
            needs_magick: false,
            needs_libmpv: false,
            dimensions: None,
            metadata: None,
            video_info: None,
            histogram: None,
            palette: None,
            sha256: Sha256State::Idle,
            generation: 1,
            auto_fit_pending: true,
        }
    }

    pub fn new_video(id: TabId, path: PathBuf, vfmt: VideoFormat) -> Self {
        let meta = TabMeta::new_video(id, path, vfmt);
        Self {
            meta,
            is_new_tab: false,
            loading: false,
            error: None,
            needs_magick: false,
            needs_libmpv: false,
            dimensions: None,
            metadata: None,
            video_info: None,
            histogram: None,
            palette: None,
            sha256: Sha256State::Idle,
            generation: 1,
            auto_fit_pending: false,
        }
    }

    /// Create either a Video or Image tab depending on extension / container classification.
    pub fn new_media(id: TabId, path: PathBuf) -> Self {
        if let Some(vfmt) = guess_video_format_from_extension(&path) {
            Self::new_video(id, path, vfmt)
        } else {
            Self::new_image(id, path)
        }
    }

    pub fn is_video(&self) -> bool {
        !self.is_new_tab && self.meta.container_kind == ContainerKind::Video
    }

    pub fn new_empty_tab(id: TabId, title: String) -> Self {
        let mut meta = TabMeta::new(id, PathBuf::new(), ImageFormat::Unknown);
        meta.title = title;
        Self {
            meta,
            is_new_tab: true,
            loading: false,
            error: None,
            needs_magick: false,
            needs_libmpv: false,
            dimensions: None,
            metadata: None,
            video_info: None,
            histogram: None,
            palette: None,
            sha256: Sha256State::Idle,
            generation: 0,
            auto_fit_pending: false,
        }
    }

    pub fn from_restored_meta(meta: TabMeta) -> Self {
        let is_vid = meta.container_kind == ContainerKind::Video;
        Self {
            meta,
            is_new_tab: false,
            loading: !is_vid,
            error: None,
            needs_magick: false,
            needs_libmpv: false,
            dimensions: None,
            metadata: None,
            video_info: None,
            histogram: None,
            palette: None,
            sha256: Sha256State::Idle,
            generation: 1,
            auto_fit_pending: false,
        }
    }

    /// Tooltip string showing `filename (WxH)` when dimensions are known.
    pub fn tooltip_label(&self) -> String {
        if let Some((w, h)) = self.dimensions {
            format!("{} ({w}x{h})", self.meta.title)
        } else {
            self.meta.title.clone()
        }
    }

    /// Short uppercase extension badge for tab pip / search list.
    pub fn ext_badge(&self) -> String {
        if self.is_new_tab {
            return "+".to_string();
        }
        self.meta
            .path
            .extension()
            .and_then(|e| e.to_str())
            .map(|s| s.to_ascii_uppercase())
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| format!("{:?}", self.meta.format).to_ascii_uppercase())
    }
}

/// Compute effective image dimensions after rotation and optional crop.
pub fn effective_image_size(raw_w: u32, raw_h: u32, transform: &TransformState) -> (u32, u32) {
    let (rot_w, rot_h) = match transform.rotation {
        Rotation::Deg0 | Rotation::Deg180 => (raw_w, raw_h),
        Rotation::Deg90 | Rotation::Deg270 => (raw_h, raw_w),
    };
    if let Some(c) = transform.crop {
        let cw = c.width.min(rot_w.saturating_sub(c.x)).max(1);
        let ch = c.height.min(rot_h.saturating_sub(c.y)).max(1);
        (cw, ch)
    } else {
        (rot_w.max(1), rot_h.max(1))
    }
}

/// Compute rotated dimensions before crop.
pub fn rotated_image_size(raw_w: u32, raw_h: u32, rotation: Rotation) -> (u32, u32) {
    match rotation {
        Rotation::Deg0 | Rotation::Deg180 => (raw_w.max(1), raw_h.max(1)),
        Rotation::Deg90 | Rotation::Deg270 => (raw_h.max(1), raw_w.max(1)),
    }
}

/// Map a post-transform view pixel `(vx, vy)` back to raw source buffer `(rx, ry)`.
pub fn map_view_to_raw_pixel(
    vx: f32,
    vy: f32,
    raw_w: u32,
    raw_h: u32,
    transform: &TransformState,
) -> Option<(u32, u32)> {
    let (eff_w, eff_h) = effective_image_size(raw_w, raw_h, transform);
    if vx < 0.0 || vy < 0.0 || vx >= eff_w as f32 || vy >= eff_h as f32 {
        return None;
    }

    let (rot_w, rot_h) = rotated_image_size(raw_w, raw_h, transform.rotation);
    let mut px = vx;
    let mut py = vy;
    if let Some(crop) = transform.crop {
        px += crop.x as f32;
        py += crop.y as f32;
    }
    if transform.flip_h {
        px = rot_w as f32 - px;
    }
    if transform.flip_v {
        py = rot_h as f32 - py;
    }

    let (rx_f, ry_f) = match transform.rotation {
        Rotation::Deg0 => (px, py),
        Rotation::Deg90 => (py, raw_h as f32 - px),
        Rotation::Deg180 => (raw_w as f32 - px, raw_h as f32 - py),
        Rotation::Deg270 => (raw_w as f32 - py, px),
    };

    let rx = (rx_f.floor() as i64).clamp(0, raw_w.saturating_sub(1) as i64) as u32;
    let ry = (ry_f.floor() as i64).clamp(0, raw_h.saturating_sub(1) as i64) as u32;
    Some((rx, ry))
}

/// Sample a pixel on the currently active frame of `decoded`, respecting non-destructive transforms.
pub fn sample_transformed_pixel(
    decoded: &DecodedImage,
    frame_idx: usize,
    vx: f32,
    vy: f32,
    transform: &TransformState,
) -> Option<PixelSample> {
    let buf = active_pixel_buffer(decoded, frame_idx);
    let (rx, ry) = map_view_to_raw_pixel(vx, vy, buf.width(), buf.height(), transform)?;
    let mut sample = buf.sample_pixel(rx, ry)?;
    sample.x = vx.floor().max(0.0) as u32;
    sample.y = vy.floor().max(0.0) as u32;
    Some(sample)
}

/// Return the currently displayed `PixelBuffer` (animation frame or primary buffer).
pub fn active_pixel_buffer(decoded: &DecodedImage, frame_idx: usize) -> &PixelBuffer {
    if decoded.frames.len() > 1 {
        let idx = frame_idx % decoded.frames.len();
        &decoded.frames[idx].buffer
    } else {
        &decoded.buffer
    }
}

/// Compute fit zoom factor for displaying `(img_w, img_h)` inside `(vp_w, vp_h)` with margin.
pub fn compute_fit_zoom(img_w: u32, img_h: u32, vp_w: f32, vp_h: f32) -> f32 {
    if img_w == 0 || img_h == 0 || vp_w <= 1.0 || vp_h <= 1.0 {
        return 1.0;
    }
    let pad_w = (vp_w - 24.0).max(32.0);
    let pad_h = (vp_h - 24.0).max(32.0);
    let zx = pad_w / img_w as f32;
    let zy = pad_h / img_h as f32;
    zx.min(zy).clamp(0.02, 64.0)
}

/// Fast fuzzy match for the Tab Search & Overview popup across 1,000+ open tabs.
pub fn fuzzy_match_tab(query: &str, entry: &TabEntry) -> bool {
    let q = query.trim().to_ascii_lowercase();
    if q.is_empty() {
        return true;
    }
    let haystack = format!(
        "{} {}",
        entry.meta.title.to_ascii_lowercase(),
        entry.ext_badge().to_ascii_lowercase()
    );
    if haystack.contains(&q) {
        return true;
    }
    // Subsequence match
    let mut chars = q.chars();
    let mut current = chars.next();
    for ch in haystack.chars() {
        if Some(ch) == current {
            current = chars.next();
            if current.is_none() {
                return true;
            }
        }
    }
    false
}

/// Expand mixed file & directory inputs into a flat list of image files without reading contents.
pub fn expand_input_paths(inputs: &[PathBuf]) -> Vec<PathBuf> {
    let mut out = Vec::new();
    let mut seen = HashSet::new();
    for path in inputs {
        if path.is_dir() {
            collect_dir_images(path, 0, &mut seen, &mut out);
        } else if path.is_file() && seen.insert(path.clone()) {
            out.push(path.clone());
        }
    }
    out
}

fn collect_dir_images(dir: &Path, depth: usize, seen: &mut HashSet<PathBuf>, out: &mut Vec<PathBuf>) {
    if depth > 6 {
        return;
    }
    let Ok(entries) = fs::read_dir(dir) else {
        return;
    };
    let mut files = Vec::new();
    let mut subdirs = Vec::new();
    for entry in entries.flatten() {
        let p = entry.path();
        if p.is_dir() {
            subdirs.push(p);
        } else if is_known_media_extension(&p) {
            files.push(p);
        }
    }
    files.sort();
    subdirs.sort();
    for f in files {
        if seen.insert(f.clone()) {
            out.push(f);
        }
    }
    for sub in subdirs {
        collect_dir_images(&sub, depth + 1, seen, out);
    }
}

/// All 20 supported video container extensions.
pub const VIDEO_EXTENSIONS: &[&str] = &[
    "mp4", "m4v", "mkv", "webm", "mov", "avi", "wmv", "asf", "flv", "ts", "m2ts", "mts", "vob",
    "mpg", "mpeg", "ogv", "3gp", "mxf", "rmvb", "y4m",
];

/// All recognized image + video extensions for file-open dialogs and mixed folder drops.
pub const SUPPORTED_MEDIA_EXTENSIONS: &[&str] = &[
    // Images
    "png", "apng", "jpg", "jpeg", "jpe", "jfif", "webp", "gif", "bmp", "dib", "tif", "tiff",
    "ico", "cur", "ani", "icns", "qoi", "tga", "icb", "vda", "vst", "pnm", "pbm", "pgm", "ppm",
    "pam", "pcx", "exr", "hdr", "pic", "rgbe", "pfm", "dds", "ktx2", "vtf", "psd", "psb", "kra",
    "ora", "piskel", "ase", "aseprite", "rpgmvp", "png_", "svg", "svgz", "xml", "dng", "cr2",
    "cr3", "nef", "arw", "raf", "orf", "rw2", "avif", "heic", "heif", "hif", "jxl", "jp2", "j2k",
    "j2c", "jpc", "jpm", "wmf", "emf", "eps", "ps", "ras", "sun", "sgi", "rgb", "rgba", "bw",
    "wbmp", "xbm", "xpm", "xcf", "dcm", "dicom", "fits", "fit", "fts", "dpx", "jxr", "wdp", "hdp",
    // Videos
    "mp4", "m4v", "mkv", "webm", "mov", "avi", "wmv", "asf", "flv", "ts", "m2ts", "mts", "vob",
    "mpg", "mpeg", "ogv", "3gp", "mxf", "rmvb", "y4m",
];

/// Supported image extensions matching `viewer-core`'s 50+ image formats.
pub fn is_known_image_extension(path: &Path) -> bool {
    guess_format_from_extension(path) != ImageFormat::Unknown
}

/// True if `path` has a recognized image OR video container extension.
pub fn is_known_media_extension(path: &Path) -> bool {
    guess_video_format_from_extension(path).is_some() || is_known_image_extension(path)
}

/// O(1) extension-only video container classification for all 20 supported video extensions.
pub fn guess_video_format_from_extension(path: &Path) -> Option<VideoFormat> {
    let ext = path.extension().and_then(|e| e.to_str())?;
    match ext.to_ascii_lowercase().as_str() {
        "mp4" => Some(VideoFormat::Mp4),
        "m4v" => Some(VideoFormat::M4v),
        "mkv" => Some(VideoFormat::Mkv),
        "webm" => Some(VideoFormat::Webm),
        "mov" => Some(VideoFormat::Mov),
        "avi" => Some(VideoFormat::Avi),
        "wmv" => Some(VideoFormat::Wmv),
        "asf" => Some(VideoFormat::Asf),
        "flv" => Some(VideoFormat::Flv),
        "ts" => Some(VideoFormat::Ts),
        "m2ts" | "mts" => Some(VideoFormat::M2ts),
        "vob" => Some(VideoFormat::Vob),
        "mpg" | "mpeg" => Some(VideoFormat::Mpeg),
        "ogv" => Some(VideoFormat::Ogv),
        "3gp" => Some(VideoFormat::ThreeGp),
        "mxf" => Some(VideoFormat::Mxf),
        "rmvb" => Some(VideoFormat::Rmvb),
        "y4m" => Some(VideoFormat::Y4m),
        _ => None,
    }
}

/// Format seconds into `HH:MM:SS` (handles negative remaining time cleanly if `show_minus` is true).
pub fn format_timecode(secs: f64) -> String {
    let clamped = if secs.is_finite() {
        secs.max(0.0)
    } else {
        0.0
    };
    let total = clamped.floor() as u64;
    let hh = total / 3600;
    let mm = (total % 3600) / 60;
    let ss = total % 60;
    format!("{hh:02}:{mm:02}:{ss:02}")
}

/// Parse a user-entered timecode (`HH:MM:SS`, `MM:SS`, or `SS`, with optional `.ms`) into seconds.
pub fn parse_timecode(raw: &str) -> Option<f64> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return None;
    }
    let parts: Vec<&str> = trimmed.split(':').collect();
    match parts.len() {
        1 => {
            let s: f64 = parts[0].trim().parse().ok()?;
            (s.is_finite() && s >= 0.0).then_some(s)
        }
        2 => {
            let m: u64 = parts[0].trim().parse().ok()?;
            let s: f64 = parts[1].trim().parse().ok()?;
            (s.is_finite() && (0.0..60.0).contains(&s)).then_some(m as f64 * 60.0 + s)
        }
        3 => {
            let h: u64 = parts[0].trim().parse().ok()?;
            let m: u64 = parts[1].trim().parse().ok()?;
            let s: f64 = parts[2].trim().parse().ok()?;
            (m < 60 && s.is_finite() && (0.0..60.0).contains(&s))
                .then_some(h as f64 * 3600.0 + m as f64 * 60.0 + s)
        }
        _ => None,
    }
}

/// Format video bitrate in human-readable Kbps / Mbps.
pub fn format_bitrate(bps: i64) -> String {
    if bps <= 0 {
        return "N/A".to_string();
    }
    let kbps = bps as f64 / 1000.0;
    if kbps >= 1000.0 {
        format!("{:.2} Mbps", kbps / 1000.0)
    } else {
        format!("{:.0} kbps", kbps)
    }
}

/// O(1) extension-only format guess used when creating lightweight `TabMeta` entries for 1,000+ tabs.
pub fn guess_format_from_extension(path: &Path) -> ImageFormat {
    let Some(ext) = path.extension().and_then(|e| e.to_str()) else {
        return ImageFormat::Unknown;
    };
    match ext.to_ascii_lowercase().as_str() {
        "png" => ImageFormat::Png,
        "apng" => ImageFormat::Apng,
        "jpg" | "jpeg" | "jpe" | "jfif" => ImageFormat::Jpeg,
        "webp" => ImageFormat::WebP,
        "gif" => ImageFormat::Gif,
        "bmp" => ImageFormat::Bmp,
        "dib" => ImageFormat::Dib,
        "tif" | "tiff" => ImageFormat::Tiff,
        "ico" => ImageFormat::Ico,
        "cur" => ImageFormat::Cur,
        "ani" => ImageFormat::Ani,
        "icns" => ImageFormat::Icns,
        "qoi" => ImageFormat::Qoi,
        "tga" | "icb" | "vda" | "vst" => ImageFormat::Tga,
        "pnm" | "pbm" | "pgm" | "ppm" | "pam" => ImageFormat::Pnm,
        "pcx" => ImageFormat::Pcx,
        "exr" => ImageFormat::Exr,
        "hdr" | "pic" | "rgbe" => ImageFormat::Hdr,
        "pfm" => ImageFormat::Pfm,
        "dds" => ImageFormat::Dds,
        "ktx2" => ImageFormat::Ktx2,
        "vtf" => ImageFormat::Vtf,
        "psd" => ImageFormat::Psd,
        "kra" => ImageFormat::Kra,
        "ora" => ImageFormat::Ora,
        "piskel" => ImageFormat::Piskel,
        "ase" | "aseprite" => ImageFormat::Aseprite,
        "rpgmvp" | "png_" => ImageFormat::Rpgmvp,
        "svg" => ImageFormat::Svg,
        "svgz" => ImageFormat::Svgz,
        "xml" => ImageFormat::VectorDrawable,
        "dng" => ImageFormat::Dng,
        "cr2" => ImageFormat::Cr2,
        "cr3" => ImageFormat::Cr3,
        "nef" => ImageFormat::Nef,
        "arw" => ImageFormat::Arw,
        "raf" => ImageFormat::Raf,
        "orf" => ImageFormat::Orf,
        "rw2" => ImageFormat::Rw2,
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
        _ => ImageFormat::Unknown,
    }
}

/// Format byte size in human-readable units.
pub fn format_file_size(bytes: u64) -> String {
    const KIB: f64 = 1024.0;
    const MIB: f64 = 1024.0 * 1024.0;
    const GIB: f64 = 1024.0 * 1024.0 * 1024.0;
    let b = bytes as f64;
    if b >= GIB {
        format!("{:.2} GiB", b / GIB)
    } else if b >= MIB {
        format!("{:.2} MiB", b / MIB)
    } else if b >= KIB {
        format!("{:.1} KiB", b / KIB)
    } else {
        format!("{bytes} B")
    }
}

/// Format a Unix timestamp in UTC `YYYY-MM-DD HH:MM:SS` without external date crate dependencies.
pub fn format_unix_timestamp(secs: u64) -> String {
    let days = (secs / 86_400) as i64;
    let rem = secs % 86_400;
    let hh = rem / 3_600;
    let mm = (rem % 3_600) / 60;
    let ss = rem % 60;

    // Civil-from-days algorithm (Howard Hinnant)
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1_460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe as i64 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = if m <= 2 { y + 1 } else { y };
    format!("{year:04}-{m:02}-{d:02} {hh:02}:{mm:02}:{ss:02}")
}

/// Clamp and normalize two drag points into a valid `CropRect` within `(max_w, max_h)`.
pub fn make_crop_rect(p0: [f32; 2], p1: [f32; 2], max_w: u32, max_h: u32) -> Option<CropRect> {
    if max_w == 0 || max_h == 0 {
        return None;
    }
    let x0 = p0[0].min(p1[0]).clamp(0.0, max_w as f32).floor() as u32;
    let y0 = p0[1].min(p1[1]).clamp(0.0, max_h as f32).floor() as u32;
    let x1 = p0[0].max(p1[0]).clamp(0.0, max_w as f32).ceil() as u32;
    let y1 = p0[1].max(p1[1]).clamp(0.0, max_h as f32).ceil() as u32;
    let w = x1.saturating_sub(x0);
    let h = y1.saturating_sub(y0);
    if w >= 2 && h >= 2 {
        Some(CropRect {
            x: x0,
            y: y0,
            width: w,
            height: h,
        })
    } else {
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn virtualized_tab_windowing_never_overflows_across_widths_and_counts() {
        let counts = [1usize, 10, 50, 181, 1000];
        let widths = [640.0f32, 1024.0, 1280.0, 1920.0];

        for &win_w in &widths {
            for &count in &counts {
                let avail = compute_tab_strip_available_width(win_w, count);
                for active_idx in [0usize, count / 2, count - 1] {
                    let win = compute_visible_tab_window(count, avail, 0, Some(active_idx));
                    assert!(
                        win.total_used_width <= avail + 0.05,
                        "overflow for count={count} win_w={win_w}: used={} > avail={avail}",
                        win.total_used_width
                    );
                    assert!(
                        active_idx >= win.start && active_idx < win.end,
                        "active tab {active_idx} missing from visible window {}..{}",
                        win.start,
                        win.end
                    );
                    assert!(
                        win.active_tab_width >= ACTIVE_MIN_TAB_WIDTH.min(avail) - 0.1,
                        "active tab width {} < min for count={count} win_w={win_w}",
                        win.active_tab_width
                    );
                    if count >= 50 {
                        assert!(win.is_compact);
                        assert!(win.inactive_tab_width >= MIN_INACTIVE_TAB_WIDTH - 0.01);
                    }
                }
            }
        }

        // Few tabs (3 tabs in 1,000px) expand smoothly up to MAX_TAB_WIDTH
        let few = compute_visible_tab_window(3, 1000.0, 0, Some(1));
        assert_eq!(few.start, 0);
        assert_eq!(few.end, 3);
        assert_eq!(few.active_tab_width, MAX_TAB_WIDTH);
        assert_eq!(few.inactive_tab_width, MAX_TAB_WIDTH);
        assert!(!few.is_compact);
        assert!(!few.is_pip);
    }

    #[test]
    fn fuzzy_matches_tabs_by_filename_and_extension() {
        let entry = TabEntry::new_image(TabId(1), PathBuf::from("hero_diffuse_4k.exr"));
        assert!(fuzzy_match_tab("exr", &entry));
        assert!(fuzzy_match_tab("hero", &entry));
        assert!(fuzzy_match_tab("hd4k", &entry));
        assert!(!fuzzy_match_tab("zzzyyy", &entry));
    }

    #[test]
    fn maps_rotated_view_coords_back_to_raw_pixels() {
        let mut tf = TransformState::default();
        tf.rotate_cw();
        let (eff_w, eff_h) = effective_image_size(4, 2, &tf);
        assert_eq!((eff_w, eff_h), (2, 4));
        // Top-left of 90deg CW rotated image comes from bottom-left of raw (0, 1)
        let raw = map_view_to_raw_pixel(0.5, 0.5, 4, 2, &tf);
        assert_eq!(raw, Some((0, 1)));
    }

    #[test]
    fn recognizes_all_new_extensions_and_matches_dialog_filter() {
        let expected = [
            ("a.dib", ImageFormat::Dib),
            ("a.jxl", ImageFormat::Jxl),
            ("a.jp2", ImageFormat::Jp2),
            ("a.j2k", ImageFormat::Jp2),
            ("a.j2c", ImageFormat::Jp2),
            ("a.jpc", ImageFormat::Jp2),
            ("a.jpm", ImageFormat::Jp2),
            ("a.wmf", ImageFormat::Wmf),
            ("a.emf", ImageFormat::Emf),
            ("a.eps", ImageFormat::Eps),
            ("a.ps", ImageFormat::Eps),
            ("a.ras", ImageFormat::Ras),
            ("a.sun", ImageFormat::Ras),
            ("a.sgi", ImageFormat::Sgi),
            ("a.rgb", ImageFormat::Sgi),
            ("a.rgba", ImageFormat::Sgi),
            ("a.bw", ImageFormat::Sgi),
            ("a.wbmp", ImageFormat::Wbmp),
            ("a.xbm", ImageFormat::Xbm),
            ("a.xpm", ImageFormat::Xpm),
            ("a.ase", ImageFormat::Aseprite),
            ("a.aseprite", ImageFormat::Aseprite),
            ("a.ani", ImageFormat::Ani),
            ("a.cr3", ImageFormat::Cr3),
            ("a.vtf", ImageFormat::Vtf),
        ];

        for (file, fmt) in expected {
            let p = Path::new(file);
            assert!(is_known_image_extension(p), "{file} must be recognized");
            assert_eq!(guess_format_from_extension(p), fmt, "wrong format for {file}");
        }

        for &ext in SUPPORTED_MEDIA_EXTENSIONS {
            let p = PathBuf::from(format!("sample.{ext}"));
            assert!(
                is_known_media_extension(&p),
                "dialog extension .{ext} not mapped in media extension classifier"
            );
        }
    }

    #[test]
    fn classifies_all_20_video_extensions_and_parses_timecodes() {
        assert_eq!(VIDEO_EXTENSIONS.len(), 20);
        for &ext in VIDEO_EXTENSIONS {
            let p = PathBuf::from(format!("clip.{ext}"));
            assert!(
                guess_video_format_from_extension(&p).is_some(),
                "video extension .{ext} not recognized"
            );
            let entry = TabEntry::new_media(TabId(1), p);
            assert!(entry.is_video(), "entry for .{ext} should be Video");
        }

        assert_eq!(format_timecode(0.0), "00:00:00");
        assert_eq!(format_timecode(65.9), "00:01:05");
        assert_eq!(format_timecode(3661.0), "01:01:01");

        assert_eq!(parse_timecode("01:02:03"), Some(3723.0));
        assert_eq!(parse_timecode("01:02:03.5"), Some(3723.5));
        assert_eq!(parse_timecode("04:30"), Some(270.0));
        assert_eq!(parse_timecode("45"), Some(45.0));
        assert_eq!(parse_timecode("invalid"), None);
        assert_eq!(parse_timecode("01:75:00"), None);
    }
}
