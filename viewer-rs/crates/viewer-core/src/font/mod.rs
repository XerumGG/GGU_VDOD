//! Pure-Rust Font Inspection, Variable-Font Outline Scaling, Glyph Search & Bitmap Font Engine.
//!
//! Backed by `skrifa` (`type1` enabled: TTF, OTF, TTC/OTC, CFF/CFF2, Variable Fonts, Type 1 PFA/PFB),
//! `wuff` (pure-Rust WOFF1 & WOFF2 -> SFNT decompression), plus pure-Rust `.bdf` and `.pcf` parsers.
//! ZERO global `iced::font` registration, ZERO native C deps, `WinError 32` safe file reads.

pub mod bdf;
pub mod pcf;
pub mod scheduler;

use std::collections::HashMap;
use std::path::Path;
use std::sync::Arc;

use serde::{Deserialize, Serialize};
use skrifa::font::Blob;
use skrifa::raw::types::NameId;
use skrifa::raw::{FileRef, FontRef, TableProvider};
use skrifa::{DrawMemory, Font, GlyphId, PathSink, ScalerFont, Tag};

pub use bdf::parse_bdf_font;
pub use pcf::parse_pcf_font;
pub use scheduler::{FontEvent, FontScheduler};

use crate::error::{Result, ViewerError};
use crate::sniff::FontFormat;

/// Active canvas mode for the Font viewer.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum FontViewMode {
    #[default]
    Waterfall,
    Specimen,
    Glyphs,
    Anatomy,
}

/// Active right-hand inspector drawer tab for Font files.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum FontDrawerTab {
    #[default]
    Glyph,
    AxesTables,
    Info,
}

/// Built-in specimen text presets for waterfall and specimen views.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum FontSpecimenPreset {
    #[default]
    Pangram,
    Code,
    Numbers,
    Multilingual,
}

impl FontSpecimenPreset {
    pub fn label(self) -> &'static str {
        match self {
            Self::Pangram => "Pangram",
            Self::Code => "Code",
            Self::Numbers => "Numbers",
            Self::Multilingual => "Multilingual",
        }
    }

    pub fn sample_text(self) -> &'static str {
        match self {
            Self::Pangram => "The quick brown fox jumps over the lazy dog. 0123456789",
            Self::Code => "fn lerp(a: f32, b: f32, t: f32) -> f32 { a + (b - a) * t } // != <= >=",
            Self::Numbers => "0123456789  $1,234.56  €987.65  ½ ¾  3.14159265  +42%  −0.001",
            Self::Multilingual => "Café naïve résumé • Über Grüße • Łódź • Ελλάδα • Привет • 日本語",
        }
    }
}

/// Localized OpenType `name` table / Type 1 / BDF metadata.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct FontMetadata {
    pub family: String,
    pub subfamily: String,
    pub full_name: String,
    pub postscript_name: String,
    pub version: String,
    pub designer: String,
    pub manufacturer: String,
    pub license: String,
    pub copyright: String,
    pub vendor_url: String,
    pub description: String,
}

/// Font-wide design metrics (in font units).
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct FontMetrics {
    pub units_per_em: u16,
    pub ascender: f32,
    pub descender: f32,
    pub line_gap: f32,
    pub cap_height: Option<f32>,
    pub x_height: Option<f32>,
    pub italic_angle: f32,
    pub is_monospace: bool,
    pub weight_class: u16,
    pub glyph_count: u32,
    /// `[x_min, y_min, x_max, y_max]` in font units.
    pub bbox: Option<[f32; 4]>,
}

/// Variable-font variation axis (`fvar` or Type 1 Multiple Master).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct FontAxis {
    pub tag: [u8; 4],
    pub tag_str: String,
    pub name: String,
    pub min_value: f32,
    pub default_value: f32,
    pub max_value: f32,
    pub is_hidden: bool,
}

/// Named instance in a variable font's `fvar` table.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct FontNamedInstance {
    pub name: String,
    pub postscript_name: Option<String>,
    pub coords: Vec<([u8; 4], f32)>,
}

/// SFNT table directory record.
#[derive(Debug, Clone, Copy, Serialize, Deserialize)]
pub struct SfntTableEntry {
    pub tag: [u8; 4],
    pub offset: u32,
    pub length: u32,
}

impl SfntTableEntry {
    pub fn tag_str(&self) -> String {
        String::from_utf8_lossy(&self.tag).into_owned()
    }
}

/// Single searchable entry in a font face's glyph repertoire.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct GlyphEntry {
    pub glyph_id: u32,
    pub codepoint: Option<u32>,
    pub unicode_hex: String,
    pub name: Option<String>,
    pub advance_width: f32,
}

/// Scaled vector outline path command (Y-up font coordinates, baseline at `y = 0`).
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub enum OutlineCmd {
    MoveTo([f32; 2]),
    LineTo([f32; 2]),
    /// Quadratic Bézier (`ctrl`, `end`).
    QuadTo([f32; 2], [f32; 2]),
    /// Cubic Bézier (`ctrl0`, `ctrl1`, `end`).
    CurveTo([f32; 2], [f32; 2], [f32; 2]),
    Close,
}

/// Extracted glyph outline + horizontal metrics + Bézier control points for Anatomy & rendering.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct GlyphOutline {
    pub glyph_id: u32,
    pub size_px: f32,
    pub commands: Vec<OutlineCmd>,
    pub on_curve_pts: Vec<[f32; 2]>,
    pub off_curve_pts: Vec<[f32; 2]>,
    pub advance_width: f32,
    pub lsb: f32,
    pub rsb: f32,
    /// `[x_min, y_min, x_max, y_max]` in Y-up pixels at `size_px`.
    pub bbox: Option<[f32; 4]>,
}

/// Packed 1-bit MSB-first glyph bitmap for `.bdf` and `.pcf` bitmap fonts.
#[derive(Debug, Clone, Default)]
pub struct BdfGlyphBitmap {
    pub width: u32,
    pub height: u32,
    pub x_offset: i32,
    pub y_offset: i32,
    pub dwidth_x: i32,
    pub rows: Vec<Vec<u8>>,
}

impl BdfGlyphBitmap {
    /// Returns `true` if bitmap pixel `(x, y)` (top-down row order) is lit.
    pub fn is_set(&self, x: u32, y: u32) -> bool {
        let Some(row) = self.rows.get(y as usize) else {
            return false;
        };
        let byte_idx = (x / 8) as usize;
        let bit_idx = 7 - (x % 8);
        row.get(byte_idx)
            .is_some_and(|b| (b & (1u8 << bit_idx)) != 0)
    }
}

/// Parsed data for one font face inside a font file (single face or TTC/OTC collection member).
#[derive(Clone)]
pub struct FontFace {
    pub face_index: u32,
    pub metadata: FontMetadata,
    pub metrics: FontMetrics,
    pub axes: Vec<FontAxis>,
    pub named_instances: Vec<FontNamedInstance>,
    pub tables: Vec<SfntTableEntry>,
    pub glyphs: Vec<GlyphEntry>,
    pub codepoint_to_glyph: HashMap<u32, u32>,
    pub glyph_id_to_entry: HashMap<u32, usize>,
    pub bdf_bitmaps: HashMap<u32, BdfGlyphBitmap>,
    pub outline_source: String,
    pub(crate) skrifa_font: Option<Font>,
}

impl std::fmt::Debug for FontFace {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("FontFace")
            .field("face_index", &self.face_index)
            .field("metadata", &self.metadata)
            .field("metrics", &self.metrics)
            .field("axes_len", &self.axes.len())
            .field("named_instances_len", &self.named_instances.len())
            .field("tables_len", &self.tables.len())
            .field("glyphs_len", &self.glyphs.len())
            .field("outline_source", &self.outline_source)
            .finish()
    }
}

/// Full parsed font document across SFNT, WOFF1/2, Type 1 (PFA/PFB), BDF, and PCF.
#[derive(Clone)]
pub struct FontDocument {
    pub format: FontFormat,
    pub source_bytes_len: u64,
    /// Decompressed SFNT bytes for WOFF/WOFF2, raw font bytes for TTF/OTF/TTC/OTC/PFA/PFB,
    /// empty for bitmap `.bdf`/`.pcf`.
    pub sfnt_bytes: Arc<Vec<u8>>,
    pub face_count: usize,
    pub active_face_index: usize,
    pub face_names: Vec<String>,
    pub faces: Vec<FontFace>,
    pub warnings: Vec<String>,
}

impl std::fmt::Debug for FontDocument {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("FontDocument")
            .field("format", &self.format)
            .field("source_bytes_len", &self.source_bytes_len)
            .field("face_count", &self.face_count)
            .field("active_face_index", &self.active_face_index)
            .field("face_names", &self.face_names)
            .field("warnings", &self.warnings)
            .finish()
    }
}

impl FontDocument {
    pub fn active_face(&self) -> Option<&FontFace> {
        self.faces.get(self.active_face_index)
    }

    pub fn face(&self, idx: usize) -> Option<&FontFace> {
        self.faces.get(idx)
    }

    pub fn glyph_for_char(&self, face_idx: usize, ch: char) -> Option<u32> {
        self.faces
            .get(face_idx)?
            .codepoint_to_glyph
            .get(&(ch as u32))
            .copied()
    }

    pub fn bdf_bitmap(&self, face_idx: usize, glyph_id: u32) -> Option<&BdfGlyphBitmap> {
        self.faces.get(face_idx)?.bdf_bitmaps.get(&glyph_id)
    }
}

/// Lightweight per-tab UI state for Font tabs (RAM-only).
#[derive(Debug, Clone)]
pub struct FontTabState {
    pub format: FontFormat,
    pub doc: Option<Arc<FontDocument>>,
    pub active_face_index: usize,
    pub view_mode: FontViewMode,
    pub drawer_tab: FontDrawerTab,
    pub drawer_open: bool,
    pub sample_text: String,
    pub specimen_preset: FontSpecimenPreset,
    pub specimen_size_px: f32,
    pub tracking: f32,
    pub line_height: f32,
    pub axis_values: Vec<([u8; 4], f32)>,
    pub selected_glyph_id: u32,
    pub glyph_search: String,
    pub filtered_glyph_indices: Vec<usize>,
    pub show_metrics: bool,
    pub show_control_points: bool,
    pub show_fill: bool,
    pub selected_outline: Option<GlyphOutline>,
    pub is_loading: bool,
    pub error_message: Option<String>,
    pub revision: u64,
}

impl FontTabState {
    pub fn new(format: FontFormat) -> Self {
        let preset = FontSpecimenPreset::Pangram;
        Self {
            format,
            doc: None,
            active_face_index: 0,
            view_mode: FontViewMode::Waterfall,
            drawer_tab: FontDrawerTab::Glyph,
            drawer_open: true,
            sample_text: preset.sample_text().to_string(),
            specimen_preset: preset,
            specimen_size_px: 48.0,
            tracking: 0.0,
            line_height: 1.35,
            axis_values: Vec::new(),
            selected_glyph_id: 0,
            glyph_search: String::new(),
            filtered_glyph_indices: Vec::new(),
            show_metrics: true,
            show_control_points: true,
            show_fill: true,
            selected_outline: None,
            is_loading: false,
            error_message: None,
            revision: 0,
        }
    }

    /// Recompute `filtered_glyph_indices` from `doc`, `active_face_index`, and `glyph_search`.
    pub fn refresh_filtered_glyphs(&mut self) {
        if let Some(doc) = &self.doc {
            self.filtered_glyph_indices =
                search_glyphs(doc, self.active_face_index, &self.glyph_search);
        } else {
            self.filtered_glyph_indices.clear();
        }
    }

    /// Switch the active face in a `.ttc`/`.otc` collection and reset per-face selections.
    pub fn set_active_face(&mut self, face_idx: usize) {
        let Some(doc) = self.doc.clone() else {
            return;
        };
        if face_idx >= doc.faces.len() {
            return;
        }
        self.active_face_index = face_idx;
        let face = &doc.faces[face_idx];
        self.axis_values = face
            .axes
            .iter()
            .map(|a| (a.tag, a.default_value))
            .collect();
        self.selected_glyph_id = face
            .codepoint_to_glyph
            .get(&('A' as u32))
            .or_else(|| face.codepoint_to_glyph.get(&('a' as u32)))
            .copied()
            .or_else(|| face.glyphs.first().map(|g| g.glyph_id))
            .unwrap_or(0);
        self.selected_outline = None;
        self.refresh_filtered_glyphs();
    }
}

/// Read a font file from disk (`WinError 32` safe; handle closed immediately) and parse it.
pub fn load_font_document(path: &Path) -> Result<FontDocument> {
    let bytes = std::fs::read(path)?;
    let sniffed = crate::sniff::sniff_bytes(&bytes, Some(path));
    let fmt = sniffed.font_format.unwrap_or_else(|| {
        path.extension()
            .and_then(|e| e.to_str())
            .and_then(FontFormat::from_extension)
            .unwrap_or(FontFormat::Ttf)
    });
    load_font_bytes(&bytes, fmt)
}

/// Parse an in-memory font byte buffer according to `format`.
pub fn load_font_bytes(bytes: &[u8], format: FontFormat) -> Result<FontDocument> {
    if bytes.is_empty() {
        return Err(ViewerError::DecodeError("empty font file".to_string()));
    }

    match format {
        FontFormat::Bdf => return parse_bdf_font(bytes),
        FontFormat::Pcf => return parse_pcf_font(bytes),
        _ => {}
    }

    let source_bytes_len = bytes.len() as u64;
    let decoded_vec: Vec<u8> = match format {
        FontFormat::Woff => wuff::decompress_woff1(bytes)
            .map_err(|e| ViewerError::DecodeError(format!("WOFF1 decompression failed: {e:?}")))?,
        FontFormat::Woff2 => wuff::decompress_woff2(bytes)
            .map_err(|e| ViewerError::DecodeError(format!("WOFF2 decompression failed: {e:?}")))?,
        _ => bytes.to_vec(),
    };

    // Share one allocation across `FontDocument::sfnt_bytes` and every `skrifa::Font` face!
    let sfnt_bytes = Arc::new(decoded_vec);
    let shared_blob_src: Arc<dyn AsRef<[u8]> + Send + Sync> = sfnt_bytes.clone();
    let blob = Blob::Shared(shared_blob_src);

    let face_count = match FileRef::new(sfnt_bytes.as_slice()) {
        Ok(FileRef::Collection(col)) => col.len() as usize,
        Ok(FileRef::Font(_)) => 1,
        Err(_) => 1,
    };

    let mut faces = Vec::with_capacity(face_count.max(1));
    let mut face_names = Vec::with_capacity(face_count.max(1));
    let mut warnings = Vec::new();

    for idx in 0..face_count.max(1) {
        let Some(skrifa_font) = Font::new(blob.clone(), idx as u32) else {
            if idx == 0 {
                return Err(ViewerError::DecodeError(format!(
                    "failed to parse {} font face 0",
                    format.display_name()
                )));
            }
            warnings.push(format!("Skipped unreadable collection face #{idx}."));
            continue;
        };

        let face = build_skrifa_face(skrifa_font, &sfnt_bytes, idx as u32);
        let label = if !face.metadata.full_name.is_empty() {
            face.metadata.full_name.clone()
        } else if !face.metadata.family.is_empty() {
            format!("{} {}", face.metadata.family, face.metadata.subfamily)
        } else {
            format!("Face #{}", idx + 1)
        };
        face_names.push(label);
        faces.push(face);
    }

    if faces.is_empty() {
        return Err(ViewerError::DecodeError(
            "no readable font faces found".to_string(),
        ));
    }

    Ok(FontDocument {
        format,
        source_bytes_len,
        sfnt_bytes,
        face_count: faces.len(),
        active_face_index: 0,
        face_names,
        faces,
        warnings,
    })
}

fn build_skrifa_face(font: Font, sfnt_bytes: &[u8], face_index: u32) -> FontFace {
    let names = font.names();
    let get_name = |id: NameId| -> String {
        names
            .get(id)
            .and_then(|n| n.english_or_first())
            .map(|loc| loc.name().to_string())
            .unwrap_or_default()
    };

    let family = {
        let typo = get_name(NameId::TYPOGRAPHIC_FAMILY_NAME);
        if !typo.is_empty() {
            typo
        } else {
            get_name(NameId::FAMILY_NAME)
        }
    };
    let subfamily = {
        let typo = get_name(NameId::TYPOGRAPHIC_SUBFAMILY_NAME);
        if !typo.is_empty() {
            typo
        } else {
            get_name(NameId::SUBFAMILY_NAME)
        }
    };
    let metadata = FontMetadata {
        family,
        subfamily,
        full_name: get_name(NameId::FULL_NAME),
        postscript_name: get_name(NameId::POSTSCRIPT_NAME),
        version: get_name(NameId::VERSION_STRING),
        designer: get_name(NameId::DESIGNER),
        manufacturer: get_name(NameId::MANUFACTURER),
        license: get_name(NameId::LICENSE_DESCRIPTION),
        copyright: get_name(NameId::COPYRIGHT_NOTICE),
        vendor_url: get_name(NameId::VENDOR_URL),
        description: get_name(NameId::DESCRIPTION),
    };

    let m = font.metrics();
    let style = font.style_metrics();
    let attrs = font.default_attributes();
    let line_box = m
        .typo_line
        .filter(|_| m.use_typo_metrics)
        .or(m.hhea_line)
        .or(m.typo_line)
        .unwrap_or_default();

    let weight_class = font
        .tables()
        .os2()
        .map(|os2| os2.us_weight_class())
        .unwrap_or_else(|_| attrs.weight.value().round().clamp(1.0, 1000.0) as u16);

    let italic_angle = style.italic_angle.map(|v| v.to_f32()).unwrap_or(0.0);
    let is_monospace = style.is_fixed_pitch.unwrap_or(false);
    let glyph_count = font.num_glyphs();
    let bbox = Some([
        m.bounds.x_min.to_f32(),
        m.bounds.y_min.to_f32(),
        m.bounds.x_max.to_f32(),
        m.bounds.y_max.to_f32(),
    ]);

    let metrics = FontMetrics {
        units_per_em: m.units_per_em,
        ascender: line_box.ascender.to_f32(),
        descender: line_box.descender.to_f32(),
        line_gap: line_box.line_gap.to_f32(),
        cap_height: m.cap_height.map(|v| v.to_f32()),
        x_height: m.x_height.map(|v| v.to_f32()),
        italic_angle,
        is_monospace,
        weight_class,
        glyph_count,
        bbox,
    };

    // Variation axes (`fvar` or Type 1 Multiple Master)
    let axes: Vec<FontAxis> = font
        .axes()
        .iter()
        .map(|ax| {
            let tag_bytes = ax.tag().to_be_bytes();
            let tag_str = String::from_utf8_lossy(&tag_bytes).into_owned();
            let ax_name = get_name(ax.name());
            FontAxis {
                tag: tag_bytes,
                name: if ax_name.is_empty() {
                    tag_str.clone()
                } else {
                    ax_name
                },
                tag_str,
                min_value: ax.min_value(),
                default_value: ax.default_value(),
                max_value: ax.max_value(),
                is_hidden: ax.is_hidden(),
            }
        })
        .collect();

    let named_instances: Vec<FontNamedInstance> = font
        .named_instances()
        .iter()
        .map(|inst| {
            let name = get_name(inst.subfamily_name());
            let postscript_name = inst.postscript_name().map(get_name).filter(|s| !s.is_empty());
            let coords = inst
                .variations()
                .map(|v| (v.tag.to_be_bytes(), v.value))
                .collect();
            FontNamedInstance {
                name: if name.is_empty() {
                    format!("Instance #{}", inst.index() + 1)
                } else {
                    name
                },
                postscript_name,
                coords,
            }
        })
        .collect();

    // OpenType table directory (empty for non-SFNT Type 1 fonts)
    let tables: Vec<SfntTableEntry> = FontRef::from_index(sfnt_bytes, face_index)
        .map(|fref| {
            fref.table_directory()
                .table_records()
                .iter()
                .map(|rec| SfntTableEntry {
                    tag: rec.tag().to_be_bytes(),
                    offset: rec.offset(),
                    length: rec.length(),
                })
                .collect()
        })
        .unwrap_or_default();

    // Build reverse Unicode map (keep smallest codepoint per glyph ID for stable primary label).
    let charmap = font.charmap();
    let mut codepoint_to_glyph: HashMap<u32, u32> = HashMap::new();
    let mut glyph_to_codepoint: HashMap<u32, u32> = HashMap::new();
    for (cp, gid) in charmap.unicodes() {
        let g = gid.to_u32();
        codepoint_to_glyph.entry(cp).or_insert(g);
        glyph_to_codepoint
            .entry(g)
            .and_modify(|existing| {
                if cp < *existing {
                    *existing = cp;
                }
            })
            .or_insert(cp);
    }

    // Build glyph names & advances across the entire repertoire (capped safely at 131,072).
    let count = glyph_count.min(131_072);
    let gmetrics = font.glyph_metrics();
    let mut glyphs = Vec::with_capacity(count as usize);
    for gid_u32 in 0..count {
        let gid = GlyphId::new(gid_u32);
        let cp = glyph_to_codepoint.get(&gid_u32).copied();
        let unicode_hex = cp.map(|c| format!("U+{c:04X}")).unwrap_or_default();
        let name = font
            .glyph_name(gid)
            .map(|n| n.as_str().to_string())
            .filter(|s| !s.is_empty() && !s.starts_with("gid"));
        let advance_width = gmetrics.h_advance_exact(gid).to_f32();
        glyphs.push(GlyphEntry {
            glyph_id: gid_u32,
            codepoint: cp,
            unicode_hex,
            name,
            advance_width,
        });
    }

    glyphs.sort_by_key(|g| (g.codepoint.is_none(), g.codepoint.unwrap_or(u32::MAX), g.glyph_id));
    let glyph_id_to_entry: HashMap<u32, usize> = glyphs
        .iter()
        .enumerate()
        .map(|(i, g)| (g.glyph_id, i))
        .collect();

    let scaler = ScalerFont::unhinted(font.clone(), None);
    let outline_source = scaler
        .outline_source()
        .map(|s| format!("{s:?}"))
        .unwrap_or_else(|| "None".to_string());

    FontFace {
        face_index,
        metadata,
        metrics,
        axes,
        named_instances,
        tables,
        glyphs,
        codepoint_to_glyph,
        glyph_id_to_entry,
        bdf_bitmaps: HashMap::new(),
        outline_source,
        skrifa_font: Some(font),
    }
}

/// Fast pure-Rust glyph search matching:
/// - single character (`"A"`)
/// - hex codepoint (`"U+0041"` or `"0041"`)
/// - glyph ID (`"#36"`)
/// - substring of glyph name (`"ampersand"`)
///
/// Returns indices into `doc.faces[face_idx].glyphs`.
pub fn search_glyphs(doc: &FontDocument, face_idx: usize, query: &str) -> Vec<usize> {
    let Some(face) = doc.faces.get(face_idx) else {
        return Vec::new();
    };
    let q = query.trim();
    if q.is_empty() {
        return (0..face.glyphs.len()).collect();
    }

    // Glyph ID prefix `#36`
    if let Some(id_str) = q.strip_prefix('#') {
        if let Ok(target_gid) = id_str.trim().parse::<u32>() {
            return face
                .glyph_id_to_entry
                .get(&target_gid)
                .copied()
                .into_iter()
                .collect();
        }
    }

    let q_upper = q.to_ascii_uppercase();
    let q_lower = q.to_ascii_lowercase();
    let hex_candidate = q_upper
        .strip_prefix("U+")
        .or_else(|| q_upper.strip_prefix("0X"))
        .unwrap_or(q_upper.as_str());
    let parsed_hex = if (1..=6).contains(&hex_candidate.len())
        && hex_candidate.bytes().all(|b| b.is_ascii_hexdigit())
    {
        u32::from_str_radix(hex_candidate, 16).ok()
    } else {
        None
    };

    let single_char_cp = {
        let mut chars = q.chars();
        match (chars.next(), chars.next()) {
            (Some(c), None) => Some(c as u32),
            _ => None,
        }
    };

    let mut out = Vec::new();
    for (idx, g) in face.glyphs.iter().enumerate() {
        if single_char_cp.is_some() && g.codepoint == single_char_cp {
            out.push(idx);
            continue;
        }
        if let Some(hex_cp) = parsed_hex {
            if g.codepoint == Some(hex_cp) {
                out.push(idx);
                continue;
            }
        }
        if !g.unicode_hex.is_empty() && g.unicode_hex.contains(hex_candidate) && q_upper.starts_with("U+")
        {
            out.push(idx);
            continue;
        }
        if let Some(name) = &g.name {
            if name.to_ascii_lowercase().contains(&q_lower) {
                out.push(idx);
                continue;
            }
        }
    }
    out
}

/// Extract a scaled vector glyph outline (Y-up pixels, baseline at `y = 0`) using `skrifa`'s
/// unified outline scaler (supporting `glyf`, `CFF`, `CFF2`, `VARC`, Variable Fonts, and Type 1),
/// or pixel-square vector rectangles for `.bdf`/`.pcf` bitmap fonts.
pub fn extract_glyph_outline(
    doc: &FontDocument,
    face_idx: usize,
    glyph_id: u32,
    size_px: f32,
    axis_coords: &[([u8; 4], f32)],
) -> Option<GlyphOutline> {
    let face = doc.faces.get(face_idx)?;
    let clamped_size = size_px.max(1.0);

    // Bitmap `.bdf`/`.pcf` fallback
    if let Some(bm) = face.bdf_bitmaps.get(&glyph_id) {
        return Some(bdf::bitmap_to_glyph_outline(
            bm,
            face.metrics.units_per_em,
            glyph_id,
            clamped_size,
        ));
    }

    let base_font = face.skrifa_font.as_ref()?;
    let font = if !axis_coords.is_empty() && !face.axes.is_empty() {
        let vars = axis_coords
            .iter()
            .map(|&(tag, val)| (Tag::from_be_bytes(tag), val));
        base_font.instance_builder().variations(vars).build()
    } else {
        base_font.clone()
    };

    let gid = GlyphId::new(glyph_id);
    let scaler = ScalerFont::unhinted(font.clone(), Some(clamped_size));
    let linear_metrics = scaler.linear_glyph_metrics();
    let mut advance_width = linear_metrics.h_advance(gid);
    let mut sink = OutlineCollector::default();

    if let Some(outline) = scaler.outline(gid) {
        if let Ok(drawn) = outline.draw(DrawMemory::Scratch, &mut sink) {
            if let Some(adv) = drawn.h_advance {
                advance_width = adv;
            }
        }
    }

    let bbox = sink.bbox();
    let lsb = bbox.map_or(0.0, |b| b[0]);
    let rsb = bbox.map_or(advance_width, |b| advance_width - b[2]);

    Some(GlyphOutline {
        glyph_id,
        size_px: clamped_size,
        commands: sink.commands,
        on_curve_pts: sink.on_curve_pts,
        off_curve_pts: sink.off_curve_pts,
        advance_width,
        lsb,
        rsb,
        bbox,
    })
}

#[derive(Default)]
struct OutlineCollector {
    commands: Vec<OutlineCmd>,
    on_curve_pts: Vec<[f32; 2]>,
    off_curve_pts: Vec<[f32; 2]>,
    x_min: Option<f32>,
    y_min: Option<f32>,
    x_max: Option<f32>,
    y_max: Option<f32>,
}

impl OutlineCollector {
    fn include(&mut self, x: f32, y: f32) {
        if !x.is_finite() || !y.is_finite() {
            return;
        }
        self.x_min = Some(self.x_min.map_or(x, |m| m.min(x)));
        self.y_min = Some(self.y_min.map_or(y, |m| m.min(y)));
        self.x_max = Some(self.x_max.map_or(x, |m| m.max(x)));
        self.y_max = Some(self.y_max.map_or(y, |m| m.max(y)));
    }

    fn bbox(&self) -> Option<[f32; 4]> {
        Some([self.x_min?, self.y_min?, self.x_max?, self.y_max?])
    }
}

impl PathSink for OutlineCollector {
    fn move_to(&mut self, x: f32, y: f32) {
        self.commands.push(OutlineCmd::MoveTo([x, y]));
        self.on_curve_pts.push([x, y]);
        self.include(x, y);
    }

    fn line_to(&mut self, x: f32, y: f32) {
        self.commands.push(OutlineCmd::LineTo([x, y]));
        self.on_curve_pts.push([x, y]);
        self.include(x, y);
    }

    fn quad_to(&mut self, cx0: f32, cy0: f32, x: f32, y: f32) {
        self.commands.push(OutlineCmd::QuadTo([cx0, cy0], [x, y]));
        self.off_curve_pts.push([cx0, cy0]);
        self.on_curve_pts.push([x, y]);
        self.include(cx0, cy0);
        self.include(x, y);
    }

    fn curve_to(&mut self, cx0: f32, cy0: f32, cx1: f32, cy1: f32, x: f32, y: f32) {
        self.commands
            .push(OutlineCmd::CurveTo([cx0, cy0], [cx1, cy1], [x, y]));
        self.off_curve_pts.push([cx0, cy0]);
        self.off_curve_pts.push([cx1, cy1]);
        self.on_curve_pts.push([x, y]);
        self.include(cx0, cy0);
        self.include(cx1, cy1);
        self.include(x, y);
    }

    fn close(&mut self) {
        self.commands.push(OutlineCmd::Close);
    }
}
