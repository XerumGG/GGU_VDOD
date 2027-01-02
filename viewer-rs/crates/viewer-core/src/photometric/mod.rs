//! Pure-Rust Photometric luminaire parser (IESNA LM-63 `.ies` & EULUMDAT `.ldt`),
//! zonal spherical integration, bilinear symmetric candela sampling, Planckian CCT RGB tinting,
//! ACES filmic wall-wash simulation, and async `rayon` scheduler.

use std::collections::{BTreeMap, HashMap};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{mpsc, Arc, Mutex};

use serde::{Deserialize, Serialize};

use crate::cache::TabId;
use crate::error::{Result, ViewerError};
use crate::sniff::PhotometricFormat;

/// Active canvas mode for the Photometric viewer.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum PhotometricViewMode {
    #[default]
    Split,
    Polar,
    WallWash,
}

/// Active right-hand inspector drawer tab for Photometric files.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum PhotometricDrawerTab {
    #[default]
    Metrics,
    Table,
    Info,
}

/// Horizontal C-plane symmetry classification derived from `horizontal_angles`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum PhotometricSymmetry {
    #[default]
    Axial,
    Quadrant,
    Bilateral,
    Asymmetric,
}

impl PhotometricSymmetry {
    pub fn label(self) -> &'static str {
        match self {
            Self::Axial => "Axial (Rotationally Symmetric)",
            Self::Quadrant => "Quadrant (0°–90°)",
            Self::Bilateral => "Bilateral (0°–180°)",
            Self::Asymmetric => "Asymmetric (0°–360°)",
        }
    }
}

/// Parsed photometric luminaire distribution and derived optical metrics.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PhotometricDocument {
    pub format: PhotometricFormat,
    pub standard: String,
    pub metadata: BTreeMap<String, String>,
    pub num_lamps: i32,
    pub lumens_per_lamp: f32,
    pub candela_multiplier: f32,
    pub vertical_angles: Vec<f32>,
    pub horizontal_angles: Vec<f32>,
    /// Candela matrix scaled by `candela_multiplier`, indexed `[h_idx][v_idx]`.
    pub candela_grid: Vec<Vec<f32>>,
    /// Luminaire physical luminous opening `[width_m, length_m, height_m]`.
    pub luminaire_dims_m: [f32; 3],
    pub ballast_factor: f32,
    pub input_watts: f32,
    pub peak_candela: f32,
    pub peak_v_angle: f32,
    pub peak_h_angle: f32,
    /// Zonal spherical integration of candela grid when valid, otherwise nominal lumens.
    pub total_lumens: f32,
    /// `num_lamps * lumens_per_lamp` (when both are non-negative).
    pub nominal_lumens: f32,
    pub efficacy_lm_per_w: Option<f32>,
    /// Full beam angle (degrees) at 50% of peak candela.
    pub beam_angle_deg: f32,
    /// Full field angle (degrees) at 10% of peak candela.
    pub field_angle_deg: f32,
    pub symmetry: PhotometricSymmetry,
    pub warnings: Vec<String>,
}

impl PhotometricDocument {
    /// Sample candela intensity at vertical angle `v_deg` (`0°` = nadir, `180°` = zenith)
    /// and horizontal C-plane angle `h_deg` (`0°..360°`) using bilinear interpolation respecting
    /// the luminaire's horizontal symmetry.
    pub fn sample_candela(&self, v_deg: f32, h_deg: f32) -> f32 {
        if self.vertical_angles.is_empty()
            || self.horizontal_angles.is_empty()
            || self.candela_grid.is_empty()
        {
            return 0.0;
        }
        let v = v_deg.clamp(
            *self.vertical_angles.first().unwrap_or(&0.0),
            *self.vertical_angles.last().unwrap_or(&180.0),
        );
        let h_wrapped = h_deg.rem_euclid(360.0);
        let h_mapped = match self.symmetry {
            PhotometricSymmetry::Axial => self.horizontal_angles[0],
            PhotometricSymmetry::Quadrant => {
                if h_wrapped <= 90.0 {
                    h_wrapped
                } else if h_wrapped <= 180.0 {
                    180.0 - h_wrapped
                } else if h_wrapped <= 270.0 {
                    h_wrapped - 180.0
                } else {
                    360.0 - h_wrapped
                }
            }
            PhotometricSymmetry::Bilateral => {
                if h_wrapped <= 180.0 {
                    h_wrapped
                } else {
                    360.0 - h_wrapped
                }
            }
            PhotometricSymmetry::Asymmetric => h_wrapped,
        };

        let (v0, v1, tv) = bracket_angle(&self.vertical_angles, v);
        let (h0, h1, th) = bracket_angle_horizontal(&self.horizontal_angles, h_mapped, self.symmetry);

        let get = |hi: usize, vi: usize| -> f32 {
            self.candela_grid
                .get(hi)
                .and_then(|row| row.get(vi))
                .copied()
                .unwrap_or(0.0)
                .max(0.0)
        };

        let c00 = get(h0, v0);
        let c01 = get(h0, v1);
        let c10 = get(h1, v0);
        let c11 = get(h1, v1);
        let c0 = c00 + (c01 - c00) * tv;
        let c1 = c10 + (c11 - c10) * tv;
        (c0 + (c1 - c0) * th).max(0.0)
    }

    /// Sample a full `-180°..=+180°` polar slice through C-plane `h_deg` and its opposite `h_deg + 180°`.
    pub fn polar_curve(&self, h_deg: f32, steps: usize) -> Vec<(f32, f32)> {
        let n = steps.max(36);
        let mut pts = Vec::with_capacity(n + 1);
        for i in 0..=n {
            let signed_deg = -180.0 + (360.0 * i as f32) / n as f32;
            let (v, h) = if signed_deg >= 0.0 {
                (signed_deg, h_deg)
            } else {
                (-signed_deg, h_deg + 180.0)
            };
            pts.push((signed_deg, self.sample_candela(v, h)));
        }
        pts
    }
}

/// Lightweight per-tab UI state for Photometric files (RAM-only).
#[derive(Debug, Clone)]
pub struct PhotometricTabState {
    pub format: PhotometricFormat,
    pub doc: Option<Arc<PhotometricDocument>>,
    pub view_mode: PhotometricViewMode,
    pub drawer_tab: PhotometricDrawerTab,
    pub drawer_open: bool,
    pub show_c0_c180: bool,
    pub show_c90_c270: bool,
    pub active_h_angle: f32,
    pub wall_dist_m: f32,
    pub mount_height_m: f32,
    pub exposure: f32,
    pub kelvin_cct: f32,
    pub wall_wash_rgba: Option<(u32, u32, Arc<Vec<u8>>)>,
    pub is_loading: bool,
    pub error_message: Option<String>,
    pub revision: u64,
}

impl PhotometricTabState {
    pub fn new(format: PhotometricFormat) -> Self {
        Self {
            format,
            doc: None,
            view_mode: PhotometricViewMode::Split,
            drawer_tab: PhotometricDrawerTab::Metrics,
            drawer_open: true,
            show_c0_c180: true,
            show_c90_c270: true,
            active_h_angle: 0.0,
            wall_dist_m: 1.2,
            mount_height_m: 2.6,
            exposure: 0.0,
            kelvin_cct: 3500.0,
            wall_wash_rgba: None,
            is_loading: false,
            error_message: None,
            revision: 0,
        }
    }
}

/// Background event emitted by [`PhotometricScheduler`].
#[derive(Debug)]
pub enum PhotometricEvent {
    Loaded {
        tab_id: TabId,
        revision: u64,
        generation: u64,
        result: Result<Arc<PhotometricDocument>>,
    },
    WallWashReady {
        tab_id: TabId,
        revision: u64,
        generation: u64,
        width: u32,
        height: u32,
        rgba: Arc<Vec<u8>>,
    },
}

/// Async `rayon` scheduler with monotonic generation cancellation for photometric parsing & wall-wash renders.
pub struct PhotometricScheduler {
    load_gens: Arc<Mutex<HashMap<TabId, Arc<AtomicU64>>>>,
    wash_gens: Arc<Mutex<HashMap<TabId, Arc<AtomicU64>>>>,
    tx: mpsc::Sender<PhotometricEvent>,
    rx: mpsc::Receiver<PhotometricEvent>,
}

impl Default for PhotometricScheduler {
    fn default() -> Self {
        Self::new()
    }
}

impl PhotometricScheduler {
    pub fn new() -> Self {
        let (tx, rx) = mpsc::channel();
        Self {
            load_gens: Arc::new(Mutex::new(HashMap::new())),
            wash_gens: Arc::new(Mutex::new(HashMap::new())),
            tx,
            rx,
        }
    }

    fn slot(map: &Arc<Mutex<HashMap<TabId, Arc<AtomicU64>>>>, tab_id: TabId) -> Arc<AtomicU64> {
        let mut guard = map.lock().unwrap_or_else(|e| e.into_inner());
        Arc::clone(
            guard
                .entry(tab_id)
                .or_insert_with(|| Arc::new(AtomicU64::new(0))),
        )
    }

    pub fn cancel_tab(&self, tab_id: TabId) {
        Self::slot(&self.load_gens, tab_id).fetch_add(1, Ordering::SeqCst);
        Self::slot(&self.wash_gens, tab_id).fetch_add(1, Ordering::SeqCst);
    }

    pub fn schedule_load(&self, tab_id: TabId, revision: u64, path: PathBuf) -> u64 {
        let slot = Self::slot(&self.load_gens, tab_id);
        let generation = slot.fetch_add(1, Ordering::SeqCst) + 1;
        let tx = self.tx.clone();
        rayon::spawn(move || {
            if slot.load(Ordering::SeqCst) != generation {
                return;
            }
            let result = load_photometric_document(&path).map(Arc::new);
            if slot.load(Ordering::SeqCst) != generation {
                return;
            }
            let _ = tx.send(PhotometricEvent::Loaded {
                tab_id,
                revision,
                generation,
                result,
            });
        });
        generation
    }

    #[allow(clippy::too_many_arguments)]
    pub fn schedule_wall_wash(
        &self,
        tab_id: TabId,
        revision: u64,
        doc: Arc<PhotometricDocument>,
        width: u32,
        height: u32,
        wall_dist_m: f32,
        mount_height_m: f32,
        exposure: f32,
        kelvin_cct: f32,
    ) -> u64 {
        let slot = Self::slot(&self.wash_gens, tab_id);
        let generation = slot.fetch_add(1, Ordering::SeqCst) + 1;
        let tx = self.tx.clone();
        rayon::spawn(move || {
            if slot.load(Ordering::SeqCst) != generation {
                return;
            }
            let rgba = Arc::new(render_wall_wash_rgba(
                &doc,
                width,
                height,
                wall_dist_m,
                mount_height_m,
                exposure,
                kelvin_cct,
            ));
            if slot.load(Ordering::SeqCst) != generation {
                return;
            }
            let _ = tx.send(PhotometricEvent::WallWashReady {
                tab_id,
                revision,
                generation,
                width,
                height,
                rgba,
            });
        });
        generation
    }

    pub fn drain_events(&self) -> Vec<PhotometricEvent> {
        let mut out = Vec::new();
        while let Ok(ev) = self.rx.try_recv() {
            let current = match &ev {
                PhotometricEvent::Loaded {
                    tab_id, generation, ..
                } => Self::slot(&self.load_gens, *tab_id).load(Ordering::SeqCst) == *generation,
                PhotometricEvent::WallWashReady {
                    tab_id, generation, ..
                } => Self::slot(&self.wash_gens, *tab_id).load(Ordering::SeqCst) == *generation,
            };
            if current {
                out.push(ev);
            }
        }
        out
    }
}

/// Read a `.ies` or `.ldt` file from disk (`WinError 32` safe; handle dropped immediately).
pub fn load_photometric_document(path: &Path) -> Result<PhotometricDocument> {
    let bytes = std::fs::read(path)?;
    let ext = path
        .extension()
        .and_then(|e| e.to_str())
        .map(|s| s.to_ascii_lowercase());
    let text = String::from_utf8_lossy(&bytes);
    let trimmed = text.trim_start_matches('\u{FEFF}').trim_start();
    if ext.as_deref() == Some("ldt") {
        return parse_ldt(trimmed);
    }
    if ext.as_deref() == Some("ies")
        || trimmed.starts_with("IESNA")
        || trimmed
            .lines()
            .take(32)
            .any(|l| l.trim_start().starts_with("TILT="))
    {
        return parse_ies(trimmed);
    }
    parse_ldt(trimmed)
}

/// Parse an IESNA LM-63 photometric document (`1986`, `IESNA91`, `1995`, `2002`, `2019`).
pub fn parse_ies(text: &str) -> Result<PhotometricDocument> {
    let cleaned = text.trim_start_matches('\u{FEFF}');
    let mut lines = cleaned.lines();
    let mut metadata: BTreeMap<String, String> = BTreeMap::new();
    let mut warnings = Vec::new();
    let mut standard = "IESNA:LM-63-1986".to_string();
    let mut tilt_line: Option<String> = None;

    for raw in lines.by_ref() {
        let line = raw.trim_end_matches('\r').trim();
        if line.is_empty() {
            continue;
        }
        if line.starts_with("IESNA") {
            standard = line.to_string();
            continue;
        }
        if line.starts_with("TILT=") {
            tilt_line = Some(line.to_string());
            break;
        }
        if let Some(rest) = line.strip_prefix('[') {
            if let Some((key, val)) = rest.split_once(']') {
                let k = key.trim().to_ascii_uppercase();
                let v = val.trim().to_string();
                if k == "MORE" {
                    if let Some((_, last_val)) = metadata.iter_mut().last() {
                        if !last_val.is_empty() {
                            last_val.push(' ');
                        }
                        last_val.push_str(&v);
                    }
                } else {
                    metadata.insert(k, v);
                }
                continue;
            }
        }
        // LM-63-1986 unlabeled header lines
        metadata
            .entry("DESCRIPTION".to_string())
            .and_modify(|s| {
                s.push('\n');
                s.push_str(line);
            })
            .or_insert_with(|| line.to_string());
    }

    let tilt = tilt_line.ok_or_else(|| {
        ViewerError::DecodeError("invalid IES file: missing TILT= directive".to_string())
    })?;

    // Collect remaining numeric tokens (skipping TILT=INCLUDE table if present).
    let mut tokens: Vec<f32> = Vec::new();
    let skip_tilt_nums = tilt
        .trim_start_matches("TILT=")
        .trim()
        .eq_ignore_ascii_case("INCLUDE");

    let mut raw_tokens = lines
        .flat_map(|l| l.split(|c: char| c.is_ascii_whitespace() || c == ','))
        .filter(|s| !s.is_empty());

    if skip_tilt_nums {
        // Consume: lamp-to-luminaire geometry (1), num_tilt (1), num_tilt angles, num_tilt multipliers
        let _geom = raw_tokens.next();
        if let Some(n_str) = raw_tokens.next() {
            let tilt_count = n_str.parse::<usize>().unwrap_or(0).min(1024);
            let mut tilt_remaining = tilt_count * 2;
            while tilt_remaining > 0 {
                if raw_tokens.next().is_none() {
                    break;
                }
                tilt_remaining -= 1;
            }
        }
    }

    for tok in raw_tokens {
        if let Ok(v) = tok.parse::<f32>() {
            tokens.push(v);
        }
    }

    // Header requires 13 numeric values:
    // 0: num_lamps, 1: lumens_per_lamp, 2: candela_mult, 3: num_v, 4: num_h,
    // 5: photometric_type, 6: units_type (1=feet, 2=meters), 7: width, 8: length, 9: height,
    // 10: ballast_factor, 11: future_use, 12: input_watts
    if tokens.len() < 13 {
        return Err(ViewerError::DecodeError(format!(
            "invalid IES file: expected at least 13 header values, found {}",
            tokens.len()
        )));
    }

    let num_lamps = tokens[0].round() as i32;
    let lumens_per_lamp = tokens[1];
    let candela_multiplier = tokens[2];
    let num_v = tokens[3].round().max(0.0) as usize;
    let num_h = tokens[4].round().max(0.0) as usize;
    let units_type = tokens[6].round() as i32;
    let unit_scale = if units_type == 1 { 0.3048_f32 } else { 1.0_f32 };
    let luminaire_dims_m = [
        tokens[7].abs() * unit_scale,
        tokens[8].abs() * unit_scale,
        tokens[9].abs() * unit_scale,
    ];
    let ballast_factor = tokens[10];
    let input_watts = tokens[12].max(0.0);

    if num_v == 0 || num_h == 0 || num_v > 4096 || num_h > 4096 {
        return Err(ViewerError::DecodeError(format!(
            "invalid IES grid dimensions: {num_v}x{num_h}"
        )));
    }

    let v_start = 13;
    let h_start = v_start + num_v;
    let c_start = h_start + num_h;
    if tokens.len() < c_start {
        return Err(ViewerError::DecodeError(
            "invalid IES file: truncated angle table".to_string(),
        ));
    }

    let vertical_angles = tokens[v_start..h_start].to_vec();
    let horizontal_angles = tokens[h_start..c_start].to_vec();
    let expected_cd = num_h * num_v;
    if tokens.len() < c_start + expected_cd {
        warnings.push(format!(
            "IES candela table truncated: expected {expected_cd} values, got {}",
            tokens.len() - c_start
        ));
    }

    let mut candela_grid = Vec::with_capacity(num_h);
    let mut cursor = c_start;
    for _h in 0..num_h {
        let mut row = Vec::with_capacity(num_v);
        for _v in 0..num_v {
            let val = tokens.get(cursor).copied().unwrap_or(0.0) * candela_multiplier;
            cursor += 1;
            row.push(if val.is_finite() { val.max(0.0) } else { 0.0 });
        }
        candela_grid.push(row);
    }

    Ok(build_photometric_doc(
        PhotometricFormat::Ies,
        standard,
        metadata,
        num_lamps,
        lumens_per_lamp,
        candela_multiplier,
        vertical_angles,
        horizontal_angles,
        candela_grid,
        luminaire_dims_m,
        ballast_factor,
        input_watts,
        warnings,
    ))
}

/// Parse an EULUMDAT (`.ldt`) photometric file (tolerating European decimal commas!).
pub fn parse_ldt(text: &str) -> Result<PhotometricDocument> {
    let cleaned = text.trim_start_matches('\u{FEFF}');
    let lines: Vec<&str> = cleaned.lines().map(|l| l.trim_end_matches('\r').trim()).collect();
    if lines.len() < 42 {
        return Err(ViewerError::DecodeError(format!(
            "invalid LDT file: expected at least 42 lines, found {}",
            lines.len()
        )));
    }

    let mut metadata = BTreeMap::new();
    let warnings = Vec::new();
    let insert_meta = |m: &mut BTreeMap<String, String>, k: &str, v: &str| {
        if !v.is_empty() {
            m.insert(k.to_string(), v.to_string());
        }
    };

    // Standard EULUMDAT line map (1-indexed spec -> 0-indexed slice):
    // 0: identification/company, 1: Ityp, 2: Isym, 3: Mc (num C planes), 4: Dc,
    // 5: Ng (num gamma angles), 6: Dg, 7: report no., 8: luminaire name, 9: luminaire no.,
    // 10: filename, 11: date/user, 12..14: luminaire length/width/height (mm),
    // 15..20: luminous area dims (mm), 21: DFF, 22: LORL, 23: conversion factor, 24: tilt,
    // 25: n_lamp_sets (N)
    insert_meta(&mut metadata, "MANUFAC", lines[0]);
    let isym = parse_euro_i32(lines[2]).unwrap_or(0);
    let mc = parse_euro_usize(lines[3])
        .ok_or_else(|| ViewerError::DecodeError("invalid LDT Mc (horizontal angle count)".to_string()))?;
    let ng = parse_euro_usize(lines[5])
        .ok_or_else(|| ViewerError::DecodeError("invalid LDT Ng (vertical angle count)".to_string()))?;
    if mc == 0 || ng == 0 || mc > 4096 || ng > 4096 {
        return Err(ViewerError::DecodeError(format!(
            "invalid LDT grid dimensions: {ng}x{mc}"
        )));
    }

    insert_meta(&mut metadata, "TEST", lines[7]);
    insert_meta(&mut metadata, "LUMINAIRE", lines[8]);
    insert_meta(&mut metadata, "LUMCAT", lines[9]);
    insert_meta(&mut metadata, "ISSUEDATE", lines[11]);

    let len_mm = parse_euro_f32(lines[12]).unwrap_or(0.0);
    let wid_mm = parse_euro_f32(lines[13]).unwrap_or(0.0);
    let hgt_mm = parse_euro_f32(lines[14]).unwrap_or(0.0);
    let luminaire_dims_m = [wid_mm / 1000.0, len_mm / 1000.0, hgt_mm / 1000.0];
    let conv_factor = parse_euro_f32(lines[23]).unwrap_or(1.0).max(0.0);
    let n_sets = parse_euro_usize(lines[25]).unwrap_or(1).clamp(1, 20);

    let mut idx = 26usize;
    let mut total_lamps = 0i32;
    let mut total_lamp_lumens = 0.0f32;
    let mut total_watts = 0.0f32;
    let mut lamp_desc = String::new();
    for _ in 0..n_sets {
        if idx + 6 > lines.len() {
            return Err(ViewerError::DecodeError(
                "invalid LDT file: truncated lamp set block".to_string(),
            ));
        }
        let n_l = parse_euro_i32(lines[idx]).unwrap_or(0).abs();
        if lamp_desc.is_empty() && !lines[idx + 1].is_empty() {
            lamp_desc = lines[idx + 1].to_string();
        }
        let lm = parse_euro_f32(lines[idx + 2]).unwrap_or(0.0).max(0.0);
        let w = parse_euro_f32(lines[idx + 5]).unwrap_or(0.0).max(0.0);
        total_lamps += n_l;
        total_lamp_lumens += lm;
        total_watts += w;
        idx += 6;
    }
    insert_meta(&mut metadata, "LAMP", &lamp_desc);

    // Skip 10 direct ratio lines
    idx = idx.saturating_add(10);

    // Read Mc horizontal C-angles and Ng vertical gamma angles
    let mut horizontal_angles = Vec::with_capacity(mc);
    for _ in 0..mc {
        if idx >= lines.len() {
            return Err(ViewerError::DecodeError(
                "invalid LDT file: truncated C-plane angles".to_string(),
            ));
        }
        horizontal_angles.push(parse_euro_f32(lines[idx]).unwrap_or(0.0));
        idx += 1;
    }
    let mut vertical_angles = Vec::with_capacity(ng);
    for _ in 0..ng {
        if idx >= lines.len() {
            return Err(ViewerError::DecodeError(
                "invalid LDT file: truncated gamma angles".to_string(),
            ));
        }
        vertical_angles.push(parse_euro_f32(lines[idx]).unwrap_or(0.0));
        idx += 1;
    }

    // EULUMDAT stores luminous intensities in cd/klm; scale to cd when lamp flux is known.
    let effective_mult = if total_lamp_lumens > 0.0 {
        (total_lamp_lumens / 1000.0) * if conv_factor > 0.0 { conv_factor } else { 1.0 }
    } else if conv_factor > 0.0 {
        conv_factor
    } else {
        1.0
    };

    // Determine how many C-planes are actually stored in the file according to Isym:
    // 0 = none (Mc), 1 = axial (1), 2 = C0-C180 (Mc/2 + 1), 3 = C90-C270 (Mc/2 + 1), 4 = quad (Mc/4 + 1)
    let stored_mc = match isym {
        1 => 1,
        2 | 3 => mc / 2 + 1,
        4 => mc / 4 + 1,
        _ => mc,
    };
    let effective_h_angles: Vec<f32> = horizontal_angles.into_iter().take(stored_mc).collect();

    // Remaining numeric values (tolerate whitespace-separated numbers per line).
    let mut cd_vals = Vec::with_capacity(stored_mc * ng);
    for line in &lines[idx..] {
        for tok in line.split_whitespace() {
            if let Some(v) = parse_euro_f32(tok) {
                cd_vals.push(v);
            }
        }
    }

    let mut candela_grid = Vec::with_capacity(effective_h_angles.len());
    let mut cur = 0usize;
    for _h in 0..effective_h_angles.len() {
        let mut row = Vec::with_capacity(ng);
        for _v in 0..ng {
            let v = cd_vals.get(cur).copied().unwrap_or(0.0) * effective_mult;
            cur += 1;
            row.push(if v.is_finite() { v.max(0.0) } else { 0.0 });
        }
        candela_grid.push(row);
    }

    let lm_per_lamp = if total_lamps > 0 {
        total_lamp_lumens / total_lamps as f32
    } else {
        total_lamp_lumens
    };

    Ok(build_photometric_doc(
        PhotometricFormat::Ldt,
        "EULUMDAT".to_string(),
        metadata,
        total_lamps,
        lm_per_lamp,
        effective_mult,
        vertical_angles,
        effective_h_angles,
        candela_grid,
        luminaire_dims_m,
        1.0,
        total_watts,
        warnings,
    ))
}

#[allow(clippy::too_many_arguments)]
fn build_photometric_doc(
    format: PhotometricFormat,
    standard: String,
    metadata: BTreeMap<String, String>,
    num_lamps: i32,
    lumens_per_lamp: f32,
    candela_multiplier: f32,
    vertical_angles: Vec<f32>,
    horizontal_angles: Vec<f32>,
    candela_grid: Vec<Vec<f32>>,
    luminaire_dims_m: [f32; 3],
    ballast_factor: f32,
    input_watts: f32,
    warnings: Vec<String>,
) -> PhotometricDocument {
    let symmetry = detect_symmetry(&horizontal_angles);

    let mut peak_candela = 0.0f32;
    let mut peak_v_angle = 0.0f32;
    let mut peak_h_angle = 0.0f32;
    for (hi, row) in candela_grid.iter().enumerate() {
        for (vi, &cd) in row.iter().enumerate() {
            if cd > peak_candela {
                peak_candela = cd;
                peak_h_angle = horizontal_angles.get(hi).copied().unwrap_or(0.0);
                peak_v_angle = vertical_angles.get(vi).copied().unwrap_or(0.0);
            }
        }
    }

    let nominal_lumens = if num_lamps > 0 && lumens_per_lamp > 0.0 {
        num_lamps as f32 * lumens_per_lamp
    } else {
        0.0
    };

    let mut doc = PhotometricDocument {
        format,
        standard,
        metadata,
        num_lamps,
        lumens_per_lamp,
        candela_multiplier,
        vertical_angles,
        horizontal_angles,
        candela_grid,
        luminaire_dims_m,
        ballast_factor,
        input_watts,
        peak_candela,
        peak_v_angle,
        peak_h_angle,
        total_lumens: 0.0,
        nominal_lumens,
        efficacy_lm_per_w: None,
        beam_angle_deg: 0.0,
        field_angle_deg: 0.0,
        symmetry,
        warnings,
    };

    // Zonal spherical integration over full sphere using symmetry-aware `sample_candela`.
    let zonal = integrate_total_lumens(&doc);
    doc.total_lumens = if zonal > 0.0 && zonal.is_finite() {
        zonal
    } else {
        nominal_lumens
    };
    doc.efficacy_lm_per_w = if input_watts > 0.0 {
        Some(doc.total_lumens / input_watts)
    } else {
        None
    };

    if peak_candela > 0.0 {
        doc.beam_angle_deg = compute_full_spread_angle(&doc, peak_h_angle, peak_candela * 0.5);
        doc.field_angle_deg = compute_full_spread_angle(&doc, peak_h_angle, peak_candela * 0.1);
    }

    doc
}

fn detect_symmetry(h_angles: &[f32]) -> PhotometricSymmetry {
    if h_angles.len() <= 1 {
        return PhotometricSymmetry::Axial;
    }
    let last = *h_angles.last().unwrap_or(&0.0);
    if last <= 90.0 + 1e-3 {
        PhotometricSymmetry::Quadrant
    } else if last <= 180.0 + 1e-3 {
        PhotometricSymmetry::Bilateral
    } else {
        PhotometricSymmetry::Asymmetric
    }
}

fn integrate_total_lumens(doc: &PhotometricDocument) -> f32 {
    if doc.vertical_angles.len() < 2 {
        return 0.0;
    }
    let h_steps = match doc.symmetry {
        PhotometricSymmetry::Axial => 1,
        _ => 36,
    };
    let dphi = std::f32::consts::TAU / h_steps as f32;
    let mut total = 0.0f32;
    for w in doc.vertical_angles.windows(2) {
        let t0 = w[0].clamp(0.0, 180.0).to_radians();
        let t1 = w[1].clamp(0.0, 180.0).to_radians();
        if t1 <= t0 {
            continue;
        }
        let tm = 0.5 * (t0 + t1);
        let solid_ring = (t0.cos() - t1.cos()).abs() * dphi;
        let v_mid_deg = tm.to_degrees();
        for hi in 0..h_steps {
            let h_deg = hi as f32 * (360.0 / h_steps as f32);
            total += doc.sample_candela(v_mid_deg, h_deg) * solid_ring;
        }
    }
    total
}

fn compute_full_spread_angle(doc: &PhotometricDocument, h_deg: f32, threshold: f32) -> f32 {
    // Sample vertical slice from -180..=+180 in 0.5° steps and find outermost crossing >= threshold.
    let mut min_ang = f32::INFINITY;
    let mut max_ang = f32::NEG_INFINITY;
    let steps = 720usize;
    for i in 0..=steps {
        let ang = -180.0 + 0.5 * i as f32;
        let (v, h) = if ang >= 0.0 {
            (ang, h_deg)
        } else {
            (-ang, h_deg + 180.0)
        };
        if doc.sample_candela(v, h) >= threshold {
            min_ang = min_ang.min(ang);
            max_ang = max_ang.max(ang);
        }
    }
    if min_ang.is_finite() && max_ang.is_finite() && max_ang > min_ang {
        (max_ang - min_ang).min(360.0)
    } else {
        0.0
    }
}

/// Convert correlated color temperature (`1000K..12000K`, typically `2700K..6500K`)
/// into normalized linear RGB using Tanner Helland's smooth Planckian blackbody approximation.
pub fn kelvin_to_rgb(kelvin: f32) -> [f32; 3] {
    let temp = (kelvin.clamp(1000.0, 12000.0)) / 100.0;
    let r = if temp <= 66.0 {
        255.0
    } else {
        (329.698_73 * (temp - 60.0).powf(-0.133_204_76)).clamp(0.0, 255.0)
    };
    let g = if temp <= 66.0 {
        (99.470_8 * temp.ln() - 161.119_57).clamp(0.0, 255.0)
    } else {
        (288.122_16 * (temp - 60.0).powf(-0.075_514_85)).clamp(0.0, 255.0)
    };
    let b = if temp >= 66.0 {
        255.0
    } else if temp <= 19.0 {
        0.0
    } else {
        (138.517_73 * (temp - 10.0).ln() - 305.044_8).clamp(0.0, 255.0)
    };
    let srgb_to_lin = |c: f32| {
        let s = c / 255.0;
        if s <= 0.04045 {
            s / 12.92
        } else {
            ((s + 0.055) / 1.055).powf(2.4)
        }
    };
    [srgb_to_lin(r), srgb_to_lin(g), srgb_to_lin(b)]
}

/// Render a physically plausible inverse-square architectural wall-wash RGBA8 preview:
/// `E(x, y) = (I(theta, phi) / d^2) * cos(alpha)` -> Planckian CCT RGB tint -> ACES filmic tonemap -> sRGB.
pub fn render_wall_wash_rgba(
    doc: &PhotometricDocument,
    width: u32,
    height: u32,
    wall_dist_m: f32,
    mount_height_m: f32,
    exposure: f32,
    kelvin_cct: f32,
) -> Vec<u8> {
    let w = width.max(1) as usize;
    let h = height.max(1) as usize;
    let mut out = vec![0u8; w * h * 4];

    let z_wall = wall_dist_m.clamp(0.15, 20.0);
    let h_mount = mount_height_m.clamp(0.5, 20.0);
    let wall_half_w = (h_mount * 1.15).max(z_wall * 1.8).max(1.5);
    let wall_h = h_mount * 1.12;
    let tint = kelvin_to_rgb(kelvin_cct);
    // Normalize exposure relative to luminaire peak so both dim bulbs and stadium spots read nicely!
    let auto_gain = if doc.peak_candela > 1.0 {
        (z_wall * z_wall * 2.4) / doc.peak_candela
    } else {
        1.0
    };
    let ev_gain = auto_gain * 2.0_f32.powf(exposure.clamp(-8.0, 8.0));
    let wall_albedo = 0.78_f32;
    let ambient = 0.008_f32;

    for py in 0..h {
        // Wall coordinate: top row slightly above luminaire (`y = wall_h`), bottom row is floor (`y = 0`).
        let v_frac = py as f32 / (h.max(2) - 1) as f32;
        let y_world = wall_h * (1.0 - v_frac);
        let dy = y_world - h_mount; // negative below luminaire

        for px in 0..w {
            let u_frac = px as f32 / (w.max(2) - 1) as f32;
            let x_world = (u_frac - 0.5) * 2.0 * wall_half_w;
            let dx = x_world;
            let d2 = dx * dx + dy * dy + z_wall * z_wall;
            let d = d2.sqrt().max(1e-3);

            // Polar angle from nadir (-Y axis): 0° = straight down, 90° = horizontal, 180° = straight up.
            let cos_nadir = (-dy / d).clamp(-1.0, 1.0);
            let v_deg = cos_nadir.acos().to_degrees();
            // Horizontal C-plane angle around luminaire vertical axis.
            let h_deg = z_wall.atan2(dx).to_degrees().rem_euclid(360.0);
            // Cosine incidence on wall whose inward normal points along -Z.
            let cos_alpha = (z_wall / d).clamp(0.0, 1.0);

            let intensity = doc.sample_candela(v_deg, h_deg);
            let illuminance = (intensity / d2) * cos_alpha * wall_albedo * ev_gain;

            // Subtle architectural plaster vignette near floor baseboard.
            let baseboard = if v_frac > 0.965 { 0.45 } else { 1.0 };
            let r_lin = (ambient + illuminance * tint[0]) * baseboard;
            let g_lin = (ambient + illuminance * tint[1]) * baseboard;
            let b_lin = (ambient + illuminance * tint[2]) * baseboard;

            let idx = (py * w + px) * 4;
            out[idx] = linear_to_srgb_u8(aces_filmic(r_lin));
            out[idx + 1] = linear_to_srgb_u8(aces_filmic(g_lin));
            out[idx + 2] = linear_to_srgb_u8(aces_filmic(b_lin));
            out[idx + 3] = 255;
        }
    }
    out
}

fn aces_filmic(x: f32) -> f32 {
    let v = x.max(0.0);
    ((v * (2.51 * v + 0.03)) / (v * (2.43 * v + 0.59) + 0.14)).clamp(0.0, 1.0)
}

fn linear_to_srgb_u8(c: f32) -> u8 {
    let v = c.clamp(0.0, 1.0);
    let s = if v <= 0.003_130_8 {
        v * 12.92
    } else {
        1.055 * v.powf(1.0 / 2.4) - 0.055
    };
    (s * 255.0 + 0.5).clamp(0.0, 255.0) as u8
}

fn bracket_angle(angles: &[f32], target: f32) -> (usize, usize, f32) {
    if angles.len() <= 1 || target <= angles[0] {
        return (0, 0, 0.0);
    }
    let last = angles.len() - 1;
    if target >= angles[last] {
        return (last, last, 0.0);
    }
    let pos = angles.partition_point(|&a| a < target);
    let i1 = pos.min(last);
    let i0 = i1.saturating_sub(1);
    let span = angles[i1] - angles[i0];
    let t = if span.abs() > 1e-6 {
        ((target - angles[i0]) / span).clamp(0.0, 1.0)
    } else {
        0.0
    };
    (i0, i1, t)
}

fn bracket_angle_horizontal(
    angles: &[f32],
    target: f32,
    symmetry: PhotometricSymmetry,
) -> (usize, usize, f32) {
    if angles.len() <= 1 {
        return (0, 0, 0.0);
    }
    let last = angles.len() - 1;
    // Wrap seamlessly between last angle and 360° for asymmetric distributions lacking explicit 360°.
    if symmetry == PhotometricSymmetry::Asymmetric && target > angles[last] && angles[last] < 360.0 {
        let span = (360.0 + angles[0]) - angles[last];
        let t = if span.abs() > 1e-6 {
            ((target - angles[last]) / span).clamp(0.0, 1.0)
        } else {
            0.0
        };
        return (last, 0, t);
    }
    bracket_angle(angles, target)
}

fn parse_euro_f32(s: &str) -> Option<f32> {
    let t = s.trim();
    if t.is_empty() {
        return None;
    }
    if t.contains(',') && !t.contains('.') {
        t.replace(',', ".").parse::<f32>().ok()
    } else {
        t.parse::<f32>().ok()
    }
}

fn parse_euro_i32(s: &str) -> Option<i32> {
    parse_euro_f32(s).map(|v| v.round() as i32)
}

fn parse_euro_usize(s: &str) -> Option<usize> {
    parse_euro_i32(s).and_then(|v| usize::try_from(v).ok())
}
