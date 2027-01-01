use std::f32::consts::{PI, TAU};
use std::path::Path;

use glam::Vec3;
use rayon::prelude::*;
use serde::{Deserialize, Serialize};

use crate::buffer::PixelBuffer;
use crate::decoders::{decode_file, DecodeOptions};
use crate::error::{Result, ViewerError};

/// Base equirectangular environment texture width.
pub const IBL_BASE_WIDTH: u32 = 512;
/// Base equirectangular environment texture height.
pub const IBL_BASE_HEIGHT: u32 = 256;
/// Number of prefiltered roughness mip levels (`512x256` down to `16x8`).
pub const IBL_MIP_COUNT: u32 = 6;
/// Linear HDR compression scale used when packing floats into filterable `Rgba8Unorm`.
pub const IBL_HDR_SCALE: f32 = 4.0;

/// Built-in procedural studio lighting environments.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum StudioLightPreset {
    #[default]
    StudioSoftbox,
    WarmSunset,
    NeutralLab,
}

impl StudioLightPreset {
    pub const ALL: &'static [StudioLightPreset] = &[
        Self::StudioSoftbox,
        Self::WarmSunset,
        Self::NeutralLab,
    ];

    pub fn display_name(self) -> &'static str {
        match self {
            Self::StudioSoftbox => "Studio Softbox",
            Self::WarmSunset => "Warm Sunset",
            Self::NeutralLab => "Neutral Lab",
        }
    }
}

/// CPU-prefiltered equirectangular IBL environment with L2 Spherical Harmonics diffuse irradiance
/// and 6 `Rgba8Unorm` roughness mip levels (packed as `linear_rgb / hdr_scale` so every
/// DX12/Vulkan/Intel adapter can bind it as `TextureSampleType::Float { filterable: true }`).
#[derive(Debug, Clone)]
pub struct IblEnvironment {
    pub name: String,
    pub preset: Option<StudioLightPreset>,
    /// L2 Spherical Harmonics diffuse irradiance coefficients (`[r, g, b, 0.0]`).
    pub sh_irradiance: [[f32; 4]; 9],
    pub mip_width: u32,
    pub mip_height: u32,
    pub mips_rgba8: Vec<Vec<u8>>,
    pub hdr_scale: f32,
}

/// Generate one of the 3 built-in procedural studio HDRI environments.
pub fn build_procedural_ibl(preset: StudioLightPreset) -> IblEnvironment {
    let w = IBL_BASE_WIDTH as usize;
    let h = IBL_BASE_HEIGHT as usize;
    let mut base_rgb = vec![[0.0f32; 3]; w * h];
    let key_dir = Vec3::new(0.55, 0.72, 0.42).normalize();
    let rim_dir = Vec3::new(-0.72, 0.45, -0.52).normalize();
    let fill_dir = Vec3::new(-0.35, 0.25, 0.90).normalize();

    base_rgb.par_chunks_mut(w).enumerate().for_each(|(y, row)| {
        let v = (y as f32 + 0.5) / h as f32;
        let theta = v * PI;
        let sin_t = theta.sin();
        let cos_t = theta.cos();
        for (x, px) in row.iter_mut().enumerate() {
            let u = (x as f32 + 0.5) / w as f32;
            let phi = (u - 0.5) * TAU;
            let dir = Vec3::new(sin_t * phi.sin(), cos_t, sin_t * phi.cos()).normalize();
            *px = eval_procedural_env(preset, dir, key_dir, rim_dir, fill_dir);
        }
    });

    build_ibl_from_linear_equirect(
        preset.display_name().to_string(),
        Some(preset),
        &base_rgb,
        IBL_BASE_WIDTH,
        IBL_BASE_HEIGHT,
    )
}

/// Decode an `.hdr` or `.exr` equirectangular panorama via `viewer_core::decode_file` and build
/// its L2 Spherical Harmonics + 6 roughness-blurred `Rgba8Unorm` mip levels.
pub fn build_ibl_from_hdri_path(path: &Path) -> Result<IblEnvironment> {
    let decoded = decode_file(path, &DecodeOptions::default())?;
    let (src_w, src_h) = (decoded.buffer.width(), decoded.buffer.height());
    if src_w == 0 || src_h == 0 {
        return Err(ViewerError::DecodeError("HDRI image is empty".to_string()));
    }

    let base_w = IBL_BASE_WIDTH;
    let base_h = IBL_BASE_HEIGHT;
    let mut base_rgb = vec![[0.0f32; 3]; (base_w * base_h) as usize];

    match &decoded.buffer {
        PixelBuffer::Rgba32F {
            width,
            height,
            data,
            ..
        } => {
            let sw = *width as usize;
            let sh = *height as usize;
            base_rgb
                .par_chunks_mut(base_w as usize)
                .enumerate()
                .for_each(|(y, row)| {
                    let sy = ((y as f32 + 0.5) / base_h as f32 * sh as f32) as usize;
                    let sy = sy.min(sh - 1);
                    for (x, px) in row.iter_mut().enumerate() {
                        let sx = ((x as f32 + 0.5) / base_w as f32 * sw as f32) as usize;
                        let sx = sx.min(sw - 1);
                        let i = (sy * sw + sx) * 4;
                        let r = sanitize_hdr(data[i]);
                        let g = sanitize_hdr(data[i + 1]);
                        let b = sanitize_hdr(data[i + 2]);
                        *px = [r, g, b];
                    }
                });
        }
        PixelBuffer::Rgba8 {
            width,
            height,
            data,
        } => {
            let sw = *width as usize;
            let sh = *height as usize;
            base_rgb
                .par_chunks_mut(base_w as usize)
                .enumerate()
                .for_each(|(y, row)| {
                    let sy = ((y as f32 + 0.5) / base_h as f32 * sh as f32) as usize;
                    let sy = sy.min(sh - 1);
                    for (x, px) in row.iter_mut().enumerate() {
                        let sx = ((x as f32 + 0.5) / base_w as f32 * sw as f32) as usize;
                        let sx = sx.min(sw - 1);
                        let i = (sy * sw + sx) * 4;
                        *px = [
                            srgb_to_linear(data[i] as f32 / 255.0),
                            srgb_to_linear(data[i + 1] as f32 / 255.0),
                            srgb_to_linear(data[i + 2] as f32 / 255.0),
                        ];
                    }
                });
        }
    }

    let name = path
        .file_stem()
        .and_then(|s| s.to_str())
        .unwrap_or("Custom HDRI")
        .to_string();
    Ok(build_ibl_from_linear_equirect(
        name, None, &base_rgb, base_w, base_h,
    ))
}

fn eval_procedural_env(
    preset: StudioLightPreset,
    dir: Vec3,
    key_dir: Vec3,
    rim_dir: Vec3,
    fill_dir: Vec3,
) -> [f32; 3] {
    let up = (dir.y * 0.5 + 0.5).clamp(0.0, 1.0);
    let key_lobe = dir.dot(key_dir).max(0.0);
    let rim_lobe = dir.dot(rim_dir).max(0.0);
    let fill_lobe = dir.dot(fill_dir).max(0.0);

    let (sky, ground, key_col, rim_col, fill_col) = match preset {
        StudioLightPreset::StudioSoftbox => {
            let sky = Vec3::new(0.42, 0.46, 0.54);
            let ground = Vec3::new(0.09, 0.09, 0.11);
            let key_col = Vec3::new(2.8, 2.75, 2.65) * key_lobe.powf(18.0)
                + Vec3::new(0.55, 0.55, 0.58) * key_lobe.powf(3.0);
            let rim_col = Vec3::new(1.5, 1.75, 2.15) * rim_lobe.powf(14.0);
            let fill_col = Vec3::new(0.38, 0.42, 0.50) * fill_lobe.powf(4.0);
            (sky, ground, key_col, rim_col, fill_col)
        }
        StudioLightPreset::WarmSunset => {
            let sky = Vec3::new(0.28, 0.24, 0.42);
            let horizon = Vec3::new(1.35, 0.58, 0.26) * (1.0 - dir.y.abs()).powf(4.0);
            let ground = Vec3::new(0.10, 0.06, 0.04);
            let sun_dir = Vec3::new(0.75, 0.18, 0.63).normalize();
            let sun = Vec3::new(3.6, 1.85, 0.85) * dir.dot(sun_dir).max(0.0).powf(28.0);
            let rim_col = Vec3::new(0.45, 0.52, 0.95) * rim_lobe.powf(8.0);
            let base = ground.lerp(sky, up) + horizon + sun + rim_col;
            return base.to_array();
        }
        StudioLightPreset::NeutralLab => {
            let sky = Vec3::new(0.55, 0.56, 0.57);
            let ground = Vec3::new(0.22, 0.22, 0.23);
            let key_col = Vec3::new(1.65, 1.65, 1.65) * key_lobe.powf(8.0);
            let rim_col = Vec3::new(1.10, 1.10, 1.12) * rim_lobe.powf(8.0);
            let fill_col = Vec3::new(0.65, 0.65, 0.66) * fill_lobe.powf(2.0);
            (sky, ground, key_col, rim_col, fill_col)
        }
    };

    (ground.lerp(sky, up) + key_col + rim_col + fill_col).to_array()
}

fn build_ibl_from_linear_equirect(
    name: String,
    preset: Option<StudioLightPreset>,
    base_rgb: &[[f32; 3]],
    width: u32,
    height: u32,
) -> IblEnvironment {
    let sh_irradiance = project_sh_l2(base_rgb, width as usize, height as usize);

    let mut mips_rgba8: Vec<Vec<u8>> = Vec::with_capacity(IBL_MIP_COUNT as usize);
    let mut cur_w = width as usize;
    let mut cur_h = height as usize;
    let mut cur_rgb = base_rgb.to_vec();

    for level in 0..IBL_MIP_COUNT {
        if level > 0 {
            let nw = (cur_w / 2).max(1);
            let nh = (cur_h / 2).max(1);
            let mut next = vec![[0.0f32; 3]; nw * nh];
            let prev = &cur_rgb;
            let pw = cur_w;
            let ph = cur_h;
            next.par_chunks_mut(nw).enumerate().for_each(|(y, row)| {
                let sy0 = (y * 2).min(ph - 1);
                let sy1 = (y * 2 + 1).min(ph - 1);
                for (x, px) in row.iter_mut().enumerate() {
                    let sx0 = (x * 2).min(pw - 1);
                    let sx1 = (x * 2 + 1).min(pw - 1);
                    // Mild horizontal-wrapping Gaussian-like box kernel simulating increasing roughness
                    let mut sum = Vec3::ZERO;
                    let mut wsum = 0.0f32;
                    for dy in [sy0, sy1] {
                        for dx_off in -1i32..=2 {
                            let sx = ((sx0 as i32 + dx_off).rem_euclid(pw as i32)) as usize;
                            let wt = if sx == sx0 || sx == sx1 { 2.0 } else { 1.0 };
                            let p = prev[dy * pw + sx];
                            sum += Vec3::new(p[0], p[1], p[2]) * wt;
                            wsum += wt;
                        }
                    }
                    let avg = sum / wsum.max(1e-5);
                    *px = avg.to_array();
                }
            });
            cur_w = nw;
            cur_h = nh;
            cur_rgb = next;
        }
        mips_rgba8.push(pack_rgba8_hdr(&cur_rgb, IBL_HDR_SCALE));
    }

    IblEnvironment {
        name,
        preset,
        sh_irradiance,
        mip_width: width,
        mip_height: height,
        mips_rgba8,
        hdr_scale: IBL_HDR_SCALE,
    }
}

fn project_sh_l2(rgb: &[[f32; 3]], w: usize, h: usize) -> [[f32; 4]; 9] {
    let mut coeffs = [Vec3::ZERO; 9];
    // Stride-4 downsample for fast L2 SH integration (still >8,000 solid-angle samples)
    let step = 4usize;
    let dtheta = PI / (h as f32 / step as f32);
    let dphi = TAU / (w as f32 / step as f32);
    let mut total_weight = 0.0f32;

    let mut y = step / 2;
    while y < h {
        let v = (y as f32 + 0.5) / h as f32;
        let theta = v * PI;
        let sin_t = theta.sin().max(1e-4);
        let cos_t = theta.cos();
        let domega = sin_t * dtheta * dphi;

        let mut x = step / 2;
        while x < w {
            let u = (x as f32 + 0.5) / w as f32;
            let phi = (u - 0.5) * TAU;
            let dir = Vec3::new(sin_t * phi.sin(), cos_t, sin_t * phi.cos());
            let p = rgb[y * w + x];
            let rad = Vec3::new(p[0], p[1], p[2]) * domega;
            let (nx, ny, nz) = (dir.x, dir.y, dir.z);

            coeffs[0] += rad * 0.282_095;
            coeffs[1] += rad * (0.488_603 * ny);
            coeffs[2] += rad * (0.488_603 * nz);
            coeffs[3] += rad * (0.488_603 * nx);
            coeffs[4] += rad * (1.092_548 * nx * ny);
            coeffs[5] += rad * (1.092_548 * ny * nz);
            coeffs[6] += rad * (0.315_392 * (3.0 * nz * nz - 1.0));
            coeffs[7] += rad * (1.092_548 * nx * nz);
            coeffs[8] += rad * (0.546_274 * (nx * nx - ny * ny));
            total_weight += domega;
            x += step;
        }
        y += step;
    }

    // Normalize minor discretization drift relative to exact unit sphere solid angle `4*PI`.
    let norm = if total_weight > 1e-4 {
        (4.0 * PI) / total_weight
    } else {
        1.0
    };
    let mut out = [[0.0f32; 4]; 9];
    for (dst, c) in out.iter_mut().zip(coeffs.iter()) {
        let v = *c * norm;
        *dst = [v.x, v.y, v.z, 0.0];
    }
    out
}

fn pack_rgba8_hdr(rgb: &[[f32; 3]], hdr_scale: f32) -> Vec<u8> {
    let inv = 1.0 / hdr_scale.max(1e-4);
    let mut out = Vec::with_capacity(rgb.len() * 4);
    for p in rgb {
        out.push(((p[0] * inv).clamp(0.0, 1.0) * 255.0).round() as u8);
        out.push(((p[1] * inv).clamp(0.0, 1.0) * 255.0).round() as u8);
        out.push(((p[2] * inv).clamp(0.0, 1.0) * 255.0).round() as u8);
        out.push(255);
    }
    out
}

#[inline]
fn sanitize_hdr(v: f32) -> f32 {
    if v.is_finite() {
        v.clamp(0.0, 16.0)
    } else {
        0.0
    }
}

#[inline]
fn srgb_to_linear(c: f32) -> f32 {
    let c = c.clamp(0.0, 1.0);
    if c <= 0.04045 {
        c / 12.92
    } else {
        ((c + 0.055) / 1.055).powf(2.4)
    }
}
