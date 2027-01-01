use std::collections::{HashMap, HashSet};
use std::sync::{Arc, Mutex};

use bytemuck::{Pod, Zeroable};
use iced::advanced::Shell;
use iced::event;
use iced::mouse;
use iced::widget::shader::{self, wgpu, Viewport};
use iced::{Element, Length, Point, Rectangle};
use viewer_core::{
    apply_morph_targets, evaluate_pose, explode_offset_for_primitive, AlphaMode, EvaluatedPose,
    IblEnvironment, Model3DTabState, PrimitiveTopologyMode, Scene3D, SceneBounds, SceneTexture,
    ShadingMode, TabId, UpAxis, Vertex3D, IBL_MIP_COUNT, MAX_JOINTS,
};

use crate::message::{Message, Model3DCameraPreset, Model3DClipAxis, TurntableExportFormat};
use crate::state::Model3DStudioState;
use crate::theme::{color_to_vec4, rgb8, ViewerTheme};

pub const MODEL3D_WGSL: &str = include_str!("../../shaders/model3d.wgsl");

// =========================================================================
// Pure-Rust 4x4 Column-Major Matrix & OrbitCamera Math (zero extra crate!)
// =========================================================================

pub type Mat4f = [[f32; 4]; 4];

pub const MAT4_IDENTITY: Mat4f = [
    [1.0, 0.0, 0.0, 0.0],
    [0.0, 1.0, 0.0, 0.0],
    [0.0, 0.0, 1.0, 0.0],
    [0.0, 0.0, 0.0, 1.0],
];

#[inline]
fn v3_sub(a: [f32; 3], b: [f32; 3]) -> [f32; 3] {
    [a[0] - b[0], a[1] - b[1], a[2] - b[2]]
}

#[inline]
fn v3_add(a: [f32; 3], b: [f32; 3]) -> [f32; 3] {
    [a[0] + b[0], a[1] + b[1], a[2] + b[2]]
}

#[inline]
fn v3_scale(a: [f32; 3], s: f32) -> [f32; 3] {
    [a[0] * s, a[1] * s, a[2] * s]
}

#[inline]
fn v3_dot(a: [f32; 3], b: [f32; 3]) -> f32 {
    a[0] * b[0] + a[1] * b[1] + a[2] * b[2]
}

#[inline]
fn v3_cross(a: [f32; 3], b: [f32; 3]) -> [f32; 3] {
    [
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    ]
}

#[inline]
fn v3_norm(a: [f32; 3]) -> [f32; 3] {
    let l = v3_dot(a, a).sqrt();
    if l > 1e-6 {
        [a[0] / l, a[1] / l, a[2] / l]
    } else {
        [0.0, 1.0, 0.0]
    }
}

pub fn mat4_mul(a: Mat4f, b: Mat4f) -> Mat4f {
    let mut out = [[0.0; 4]; 4];
    for c in 0..4 {
        for r in 0..4 {
            out[c][r] = a[0][r] * b[c][0]
                + a[1][r] * b[c][1]
                + a[2][r] * b[c][2]
                + a[3][r] * b[c][3];
        }
    }
    out
}

pub fn mat4_look_at(eye: [f32; 3], target: [f32; 3], up: [f32; 3]) -> Mat4f {
    let f = v3_norm(v3_sub(target, eye));
    let s = v3_norm(v3_cross(f, up));
    let u = v3_cross(s, f);
    [
        [s[0], u[0], -f[0], 0.0],
        [s[1], u[1], -f[1], 0.0],
        [s[2], u[2], -f[2], 0.0],
        [-v3_dot(s, eye), -v3_dot(u, eye), v3_dot(f, eye), 1.0],
    ]
}

/// Right-handed perspective matrix mapping depth to `wgpu` NDC `[0, 1]`.
pub fn mat4_perspective_rh(fov_y_rad: f32, aspect: f32, near: f32, far: f32) -> Mat4f {
    let f = 1.0 / (fov_y_rad * 0.5).tan();
    let nf = 1.0 / (near - far);
    [
        [f / aspect.max(0.01), 0.0, 0.0, 0.0],
        [0.0, f, 0.0, 0.0],
        [0.0, 0.0, far * nf, -1.0],
        [0.0, 0.0, far * near * nf, 0.0],
    ]
}

/// Right-handed orthographic matrix mapping depth to `wgpu` NDC `[0, 1]`.
pub fn mat4_ortho_rh(left: f32, right: f32, bottom: f32, top: f32, near: f32, far: f32) -> Mat4f {
    let rml = (right - left).max(1e-4);
    let tmb = (top - bottom).max(1e-4);
    let fmn = (far - near).max(1e-4);
    [
        [2.0 / rml, 0.0, 0.0, 0.0],
        [0.0, 2.0 / tmb, 0.0, 0.0],
        [0.0, 0.0, -1.0 / fmn, 0.0],
        [-(right + left) / rml, -(top + bottom) / tmb, -near / fmn, 1.0],
    ]
}

/// Invert a general 4x4 column-major matrix (cofactor expansion; identity fallback if singular).
pub fn mat4_inverse(m: Mat4f) -> Mat4f {
    let mut s = [0.0f32; 16];
    for c in 0..4 {
        for r in 0..4 {
            s[c * 4 + r] = m[c][r];
        }
    }
    let mut inv = [0.0f32; 16];
    inv[0] = s[5] * s[10] * s[15] - s[5] * s[11] * s[14] - s[9] * s[6] * s[15]
        + s[9] * s[7] * s[14] + s[13] * s[6] * s[11] - s[13] * s[7] * s[10];
    inv[4] = -s[4] * s[10] * s[15] + s[4] * s[11] * s[14] + s[8] * s[6] * s[15]
        - s[8] * s[7] * s[14] - s[12] * s[6] * s[11] + s[12] * s[7] * s[10];
    inv[8] = s[4] * s[9] * s[15] - s[4] * s[11] * s[13] - s[8] * s[5] * s[15]
        + s[8] * s[7] * s[13] + s[12] * s[5] * s[11] - s[12] * s[7] * s[9];
    inv[12] = -s[4] * s[9] * s[14] + s[4] * s[10] * s[13] + s[8] * s[5] * s[14]
        - s[8] * s[6] * s[13] - s[12] * s[5] * s[10] + s[12] * s[6] * s[9];
    inv[1] = -s[1] * s[10] * s[15] + s[1] * s[11] * s[14] + s[9] * s[2] * s[15]
        - s[9] * s[3] * s[14] - s[13] * s[2] * s[11] + s[13] * s[3] * s[10];
    inv[5] = s[0] * s[10] * s[15] - s[0] * s[11] * s[14] - s[8] * s[2] * s[15]
        + s[8] * s[3] * s[14] + s[12] * s[2] * s[11] - s[12] * s[3] * s[10];
    inv[9] = -s[0] * s[9] * s[15] + s[0] * s[11] * s[13] + s[8] * s[1] * s[15]
        - s[8] * s[3] * s[13] - s[12] * s[1] * s[11] + s[12] * s[3] * s[9];
    inv[13] = s[0] * s[9] * s[14] - s[0] * s[10] * s[13] - s[8] * s[1] * s[14]
        + s[8] * s[2] * s[13] + s[12] * s[1] * s[10] - s[12] * s[2] * s[9];
    inv[2] = s[1] * s[6] * s[15] - s[1] * s[7] * s[14] - s[5] * s[2] * s[15]
        + s[5] * s[3] * s[14] + s[13] * s[2] * s[7] - s[13] * s[3] * s[6];
    inv[6] = -s[0] * s[6] * s[15] + s[0] * s[7] * s[14] + s[4] * s[2] * s[15]
        - s[4] * s[3] * s[14] - s[12] * s[2] * s[7] + s[12] * s[3] * s[6];
    inv[10] = s[0] * s[5] * s[15] - s[0] * s[7] * s[13] - s[4] * s[1] * s[15]
        + s[4] * s[3] * s[13] + s[12] * s[1] * s[7] - s[12] * s[3] * s[5];
    inv[14] = -s[0] * s[5] * s[14] + s[0] * s[6] * s[13] + s[4] * s[1] * s[14]
        - s[4] * s[2] * s[13] - s[12] * s[1] * s[6] + s[12] * s[2] * s[5];
    inv[3] = -s[1] * s[6] * s[11] + s[1] * s[7] * s[10] + s[5] * s[2] * s[11]
        - s[5] * s[3] * s[10] - s[9] * s[2] * s[7] + s[9] * s[3] * s[6];
    inv[7] = s[0] * s[6] * s[11] - s[0] * s[7] * s[10] - s[4] * s[2] * s[11]
        + s[4] * s[3] * s[10] + s[8] * s[2] * s[7] - s[8] * s[3] * s[6];
    inv[11] = -s[0] * s[5] * s[11] + s[0] * s[7] * s[9] + s[4] * s[1] * s[11]
        - s[4] * s[3] * s[9] - s[8] * s[1] * s[7] + s[8] * s[3] * s[5];
    inv[15] = s[0] * s[5] * s[10] - s[0] * s[6] * s[9] - s[4] * s[1] * s[10]
        + s[4] * s[2] * s[9] + s[8] * s[1] * s[6] - s[8] * s[2] * s[5];

    let det = s[0] * inv[0] + s[1] * inv[4] + s[2] * inv[8] + s[3] * inv[12];
    if det.abs() < 1e-12 || !det.is_finite() {
        return MAT4_IDENTITY;
    }
    let idet = 1.0 / det;
    let mut out = [[0.0; 4]; 4];
    for c in 0..4 {
        for r in 0..4 {
            out[c][r] = inv[c * 4 + r] * idet;
        }
    }
    out
}

/// Root rotation matrix mapping Z-Up scenes onto Y-Up (`-90 deg` around X) when toggled.
pub fn up_axis_root_matrix(axis: UpAxis) -> Mat4f {
    match axis {
        UpAxis::YUp => MAT4_IDENTITY,
        UpAxis::ZUp => [
            [1.0, 0.0, 0.0, 0.0],
            [0.0, 0.0, -1.0, 0.0],
            [0.0, 1.0, 0.0, 0.0],
            [0.0, 0.0, 0.0, 1.0],
        ],
    }
}

/// Transform a 3D point by a column-major 4x4 matrix.
pub fn mat4_transform_point(m: Mat4f, p: [f32; 3]) -> [f32; 3] {
    [
        m[0][0] * p[0] + m[1][0] * p[1] + m[2][0] * p[2] + m[3][0],
        m[0][1] * p[0] + m[1][1] * p[1] + m[2][1] * p[2] + m[3][1],
        m[0][2] * p[0] + m[1][2] * p[1] + m[2][2] * p[2] + m[3][2],
    ]
}

#[inline]
pub fn mat4_translate(t: [f32; 3]) -> Mat4f {
    [
        [1.0, 0.0, 0.0, 0.0],
        [0.0, 1.0, 0.0, 0.0],
        [0.0, 0.0, 1.0, 0.0],
        [t[0], t[1], t[2], 1.0],
    ]
}

fn mat4_transform_vec4(m: Mat4f, p: [f32; 4]) -> [f32; 4] {
    [
        m[0][0] * p[0] + m[1][0] * p[1] + m[2][0] * p[2] + m[3][0] * p[3],
        m[0][1] * p[0] + m[1][1] * p[1] + m[2][1] * p[2] + m[3][1] * p[3],
        m[0][2] * p[0] + m[1][2] * p[1] + m[2][2] * p[2] + m[3][2],
        m[0][3] * p[0] + m[1][3] * p[1] + m[2][3] * p[2] + m[3][3],
    ]
}

/// Unproject a normalized viewport click `(norm_x, norm_y in 0..1)` into a world-space ray
/// `(origin, normalized_dir)` matching `compute_view_proj` for both Perspective and Orthographic.
pub fn screen_to_world_ray(
    state: &Model3DTabState,
    bounds: &SceneBounds,
    norm_x: f32,
    norm_y: f32,
    aspect: f32,
) -> ([f32; 3], [f32; 3]) {
    let (vp, _, _, _, _) = compute_view_proj(state, bounds, aspect);
    let inv_vp = mat4_inverse(vp);
    let ndc_x = norm_x * 2.0 - 1.0;
    let ndc_y = 1.0 - norm_y * 2.0;
    let n4 = mat4_transform_vec4(inv_vp, [ndc_x, ndc_y, 0.0, 1.0]);
    let f4 = mat4_transform_vec4(inv_vp, [ndc_x, ndc_y, 1.0, 1.0]);
    let nw = if n4[3].abs() > 1e-6 { n4[3] } else { 1.0 };
    let fw = if f4[3].abs() > 1e-6 { f4[3] } else { 1.0 };
    let origin = [n4[0] / nw, n4[1] / nw, n4[2] / nw];
    let far = [f4[0] / fw, f4[1] / fw, f4[2] / fw];
    (origin, v3_norm(v3_sub(far, origin)))
}

/// Compute the world-space cross-section plane `vec4(nx, ny, nz, offset)` discarding fragments
/// where `dot(world_pos, n) > offset`. Returns `[0,0,0,0]` when `Model3DClipAxis::Off`.
pub fn compute_clip_plane(
    axis: Model3DClipAxis,
    flip: bool,
    offset: f32,
    bounds: SceneBounds,
    root_m: Mat4f,
) -> [f32; 4] {
    if axis == Model3DClipAxis::Off {
        return [0.0, 0.0, 0.0, 0.0];
    }
    let mut wmin = [f32::INFINITY; 3];
    let mut wmax = [f32::NEG_INFINITY; 3];
    for &x in &[bounds.min[0], bounds.max[0]] {
        for &y in &[bounds.min[1], bounds.max[1]] {
            for &z in &[bounds.min[2], bounds.max[2]] {
                let wp = mat4_transform_point(root_m, [x, y, z]);
                for c in 0..3 {
                    wmin[c] = wmin[c].min(wp[c]);
                    wmax[c] = wmax[c].max(wp[c]);
                }
            }
        }
    }
    let idx = match axis {
        Model3DClipAxis::Off => 0,
        Model3DClipAxis::X => 0,
        Model3DClipAxis::Y => 1,
        Model3DClipAxis::Z => 2,
    };
    let sign = if flip { -1.0f32 } else { 1.0f32 };
    let mut n = [0.0f32; 3];
    n[idx] = sign;
    let center = 0.5 * (wmin[idx] + wmax[idx]);
    let half = (0.5 * (wmax[idx] - wmin[idx])).max(1e-3);
    let p_axis = center + offset.clamp(-1.0, 1.0) * half * 1.05;
    [n[0], n[1], n[2], n[idx] * p_axis]
}

/// Pure orbit camera helper matching `Model3DTabState` fields (`cam_yaw`, `cam_pitch`,
/// `cam_distance`, `cam_target`, `orthographic`).
pub fn camera_eye_position(yaw: f32, pitch: f32, distance: f32, target: [f32; 3]) -> [f32; 3] {
    let p = pitch.clamp(-1.54, 1.54);
    let d = distance.max(0.05);
    let cp = p.cos();
    let offset = [d * cp * yaw.sin(), d * p.sin(), d * cp * yaw.cos()];
    v3_add(target, offset)
}

pub fn apply_orbit(state: &mut Model3DTabState, dyaw: f32, dpitch: f32) {
    state.cam_yaw += dyaw;
    state.cam_pitch = (state.cam_pitch + dpitch).clamp(-1.54, 1.54);
}

pub fn apply_pan(state: &mut Model3DTabState, dx_px: f32, dy_px: f32) {
    let eye = camera_eye_position(
        state.cam_yaw,
        state.cam_pitch,
        state.cam_distance,
        state.cam_target,
    );
    let forward = v3_norm(v3_sub(state.cam_target, eye));
    let right = v3_norm(v3_cross(forward, [0.0, 1.0, 0.0]));
    let up = v3_cross(right, forward);
    let speed = state.cam_distance.max(0.25) * 0.0018;
    let delta = v3_add(v3_scale(right, -dx_px * speed), v3_scale(up, dy_px * speed));
    state.cam_target = v3_add(state.cam_target, delta);
}

pub fn apply_dolly(state: &mut Model3DTabState, scroll_delta: f32, scene_radius: f32) {
    let r = scene_radius.max(0.05);
    let factor = (-scroll_delta * 0.14).exp();
    let min_d = (r * 0.18).max(0.05);
    let max_d = (r * 40.0).max(10.0);
    state.cam_distance = (state.cam_distance * factor).clamp(min_d, max_d);
}

pub fn apply_preset_view(state: &mut Model3DTabState, preset: Model3DCameraPreset, bounds: &SceneBounds) {
    state.cam_target = bounds.center;
    state.cam_distance = (bounds.radius * 2.75).max(0.25);
    match preset {
        Model3DCameraPreset::Front => {
            state.cam_yaw = 0.0;
            state.cam_pitch = 0.0;
        }
        Model3DCameraPreset::Right => {
            state.cam_yaw = std::f32::consts::FRAC_PI_2;
            state.cam_pitch = 0.0;
        }
        Model3DCameraPreset::Top => {
            state.cam_yaw = 0.0;
            state.cam_pitch = 1.54;
        }
    }
}

pub fn compute_view_proj(state: &Model3DTabState, bounds: &SceneBounds, aspect: f32) -> (Mat4f, Mat4f, [f32; 3], f32, f32) {
    let eye = camera_eye_position(
        state.cam_yaw,
        state.cam_pitch,
        state.cam_distance,
        state.cam_target,
    );
    let view = mat4_look_at(eye, state.cam_target, [0.0, 1.0, 0.0]);
    let radius = bounds.radius.max(0.1);
    let near = (state.cam_distance * 0.01).clamp(0.005, radius * 0.2).max(0.005);
    let far = (state.cam_distance + radius * 16.0).max(50.0);
    let proj = if state.orthographic {
        let half_h = (state.cam_distance * 0.45).max(0.05);
        let half_w = half_h * aspect.max(0.05);
        mat4_ortho_rh(-half_w, half_w, -half_h, half_h, near, far)
    } else {
        mat4_perspective_rh(45.0_f32.to_radians(), aspect, near, far)
    };
    (mat4_mul(proj, view), view, eye, near, far)
}

/// Returns `true` ONLY when a `Model3D` tab actively needs continuous animation frames.
pub fn should_request_anim_frames(active_is_3d: bool, anim_playing: bool, turntable: bool) -> bool {
    active_is_3d && (anim_playing || turntable)
}

// =========================================================================
// GPU Uniform Structs (strictly 16-byte aligned matching shaders/model3d.wgsl)
// =========================================================================

#[repr(C)]
#[derive(Debug, Clone, Copy, Pod, Zeroable)]
pub struct CameraUniforms {
    pub view_proj: Mat4f,
    pub light_view_proj: Mat4f,
    pub inv_view_proj: Mat4f,
    pub cam_pos: [f32; 4],
    pub grid_params: [f32; 4],
    pub bg_color: [f32; 4],
    pub accent_color: [f32; 4],
    pub border_color: [f32; 4],
    pub misc: [f32; 4],
    pub key_light_dir: [f32; 4],
    pub sh_irradiance: [[f32; 4]; 9],
    pub ibl_params: [f32; 4],
    pub clip_plane: [f32; 4],
    pub clip_cap_color: [f32; 4],
}

// Compile-time layout assertions matching shaders/model3d.wgsl
const _: () = assert!(std::mem::size_of::<CameraUniforms>() == 496);
const _: () = assert!(std::mem::size_of::<CameraUniforms>().is_multiple_of(16));

#[repr(C)]
#[derive(Debug, Clone, Copy, Pod, Zeroable)]
pub struct ObjectUniforms {
    pub model: Mat4f,
    pub base_color_factor: [f32; 4],
    pub emissive_factor: [f32; 4],
    pub pbr_params: [f32; 4],
    pub uv_params: [f32; 4],
    pub flags: [u32; 4],
    pub extra: [f32; 4],
}

#[repr(C)]
#[derive(Debug, Clone, Copy, Pod, Zeroable)]
struct LineVertex {
    position: [f32; 3],
    color: [f32; 4],
}

#[repr(C)]
#[derive(Debug, Clone, Copy, Pod, Zeroable)]
struct JointUniforms {
    matrices: [Mat4f; MAX_JOINTS],
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
struct SceneCacheKey {
    tab_id: TabId,
    generation: u64,
}

struct GpuTexture {
    _tex: wgpu::Texture,
    view: wgpu::TextureView,
}

struct GpuPrimitive {
    node_index: usize,
    material_index: Option<usize>,
    skin_index: Option<usize>,
    topology: PrimitiveTopologyMode,
    vertex_buffer: wgpu::Buffer,
    index_buffer: Option<wgpu::Buffer>,
    index_count: u32,
    vertex_count: u32,
    wire_buffer: Option<wgpu::Buffer>,
    wire_vertex_count: u32,
    point_buffer: Option<wgpu::Buffer>,
    alpha_mode: AlphaMode,
    double_sided: bool,
    center: [f32; 3],
    obj_buffer: wgpu::Buffer,
    joint_buffer: wgpu::Buffer,
    bind_group: wgpu::BindGroup,
    morph_rev_uploaded: u64,
}

struct GpuScene {
    _textures: Vec<GpuTexture>,
    primitives: Vec<GpuPrimitive>,
    has_triangles: bool,
}

struct OffscreenTargets {
    width: u32,
    height: u32,
    format: wgpu::TextureFormat,
    msaa_color_view: Option<wgpu::TextureView>,
    _resolved_tex: wgpu::Texture,
    resolved_view: wgpu::TextureView,
    _depth_tex: wgpu::Texture,
    depth_view: wgpu::TextureView,
    blit_bind_group: wgpu::BindGroup,
}

/// Shared snapshot delivery slot populated inside `Primitive::prepare` when user clicks Snapshot.
pub type SnapshotSlot = Arc<Mutex<Option<(u32, u32, Vec<u8>)>>>;

struct Model3DRenderer {
    target_format: wgpu::TextureFormat,
    sample_count: u32,
    cam_bgl: wgpu::BindGroupLayout,
    mat_bgl: wgpu::BindGroupLayout,
    blit_bgl: wgpu::BindGroupLayout,
    cam_buffer: wgpu::Buffer,
    shadow_cam_bind_group: wgpu::BindGroup,
    cam_bind_group: Option<(u64, wgpu::BindGroup)>,
    _shadow_tex: wgpu::Texture,
    shadow_view: wgpu::TextureView,
    shadow_sampler: wgpu::Sampler,
    ibl_sampler: wgpu::Sampler,
    ibl_cache: HashMap<u64, GpuTexture>,
    ibl_order: Vec<u64>,
    mat_sampler: wgpu::Sampler,
    blit_sampler: wgpu::Sampler,
    _white_tex: GpuTexture,
    _flat_normal_tex: GpuTexture,
    shadow_pipeline: wgpu::RenderPipeline,
    opaque_cull_pipeline: wgpu::RenderPipeline,
    opaque_twoside_pipeline: wgpu::RenderPipeline,
    blend_pipeline: wgpu::RenderPipeline,
    skybox_pipeline: wgpu::RenderPipeline,
    grid_pipeline: wgpu::RenderPipeline,
    wire_pipeline: wgpu::RenderPipeline,
    line_pipeline: wgpu::RenderPipeline,
    xray_line_pipeline: wgpu::RenderPipeline,
    point_pipeline: wgpu::RenderPipeline,
    blit_pipeline: wgpu::RenderPipeline,
    targets: Option<OffscreenTargets>,
    scenes: HashMap<SceneCacheKey, GpuScene>,
    overlay_buf: Option<(wgpu::Buffer, u32)>,
    xray_buf: Option<(wgpu::Buffer, u32)>,
    last_snapshot_id: u64,
}

impl Model3DRenderer {
    fn new(device: &wgpu::Device, queue: &wgpu::Queue, format: wgpu::TextureFormat) -> Self {
        let shader = device.create_shader_module(wgpu::ShaderModuleDescriptor {
            label: Some("ggu_model3d_wgsl"),
            source: wgpu::ShaderSource::Wgsl(MODEL3D_WGSL.into()),
        });

        // Standard 4x MSAA for common 8-bit swapchain formats (guaranteed in wgpu 0.19 spec);
        // fallback cleanly to 1x on exotic formats.
        let sample_count = if matches!(
            format,
            wgpu::TextureFormat::Bgra8Unorm
                | wgpu::TextureFormat::Bgra8UnormSrgb
                | wgpu::TextureFormat::Rgba8Unorm
                | wgpu::TextureFormat::Rgba8UnormSrgb
        ) {
            4
        } else {
            1
        };

        let cam_bgl = device.create_bind_group_layout(&wgpu::BindGroupLayoutDescriptor {
            label: Some("ggu_m3d_cam_bgl"),
            entries: &[
                wgpu::BindGroupLayoutEntry {
                    binding: 0,
                    visibility: wgpu::ShaderStages::VERTEX_FRAGMENT,
                    ty: wgpu::BindingType::Buffer {
                        ty: wgpu::BufferBindingType::Uniform,
                        has_dynamic_offset: false,
                        min_binding_size: None,
                    },
                    count: None,
                },
                wgpu::BindGroupLayoutEntry {
                    binding: 1,
                    visibility: wgpu::ShaderStages::FRAGMENT,
                    ty: wgpu::BindingType::Texture {
                        sample_type: wgpu::TextureSampleType::Depth,
                        view_dimension: wgpu::TextureViewDimension::D2,
                        multisampled: false,
                    },
                    count: None,
                },
                wgpu::BindGroupLayoutEntry {
                    binding: 2,
                    visibility: wgpu::ShaderStages::FRAGMENT,
                    ty: wgpu::BindingType::Sampler(wgpu::SamplerBindingType::Comparison),
                    count: None,
                },
                wgpu::BindGroupLayoutEntry {
                    binding: 3,
                    visibility: wgpu::ShaderStages::FRAGMENT,
                    ty: wgpu::BindingType::Texture {
                        sample_type: wgpu::TextureSampleType::Float { filterable: true },
                        view_dimension: wgpu::TextureViewDimension::D2,
                        multisampled: false,
                    },
                    count: None,
                },
                wgpu::BindGroupLayoutEntry {
                    binding: 4,
                    visibility: wgpu::ShaderStages::FRAGMENT,
                    ty: wgpu::BindingType::Sampler(wgpu::SamplerBindingType::Filtering),
                    count: None,
                },
            ],
        });

        let tex_entry = |binding: u32| wgpu::BindGroupLayoutEntry {
            binding,
            visibility: wgpu::ShaderStages::FRAGMENT,
            ty: wgpu::BindingType::Texture {
                sample_type: wgpu::TextureSampleType::Float { filterable: true },
                view_dimension: wgpu::TextureViewDimension::D2,
                multisampled: false,
            },
            count: None,
        };
        let mat_bgl = device.create_bind_group_layout(&wgpu::BindGroupLayoutDescriptor {
            label: Some("ggu_m3d_mat_bgl"),
            entries: &[
                wgpu::BindGroupLayoutEntry {
                    binding: 0,
                    visibility: wgpu::ShaderStages::VERTEX_FRAGMENT,
                    ty: wgpu::BindingType::Buffer {
                        ty: wgpu::BufferBindingType::Uniform,
                        has_dynamic_offset: false,
                        min_binding_size: None,
                    },
                    count: None,
                },
                tex_entry(1),
                tex_entry(2),
                tex_entry(3),
                tex_entry(4),
                tex_entry(5),
                wgpu::BindGroupLayoutEntry {
                    binding: 6,
                    visibility: wgpu::ShaderStages::FRAGMENT,
                    ty: wgpu::BindingType::Sampler(wgpu::SamplerBindingType::Filtering),
                    count: None,
                },
                wgpu::BindGroupLayoutEntry {
                    binding: 7,
                    visibility: wgpu::ShaderStages::VERTEX,
                    ty: wgpu::BindingType::Buffer {
                        ty: wgpu::BufferBindingType::Uniform,
                        has_dynamic_offset: false,
                        min_binding_size: None,
                    },
                    count: None,
                },
            ],
        });

        let blit_bgl = device.create_bind_group_layout(&wgpu::BindGroupLayoutDescriptor {
            label: Some("ggu_m3d_blit_bgl"),
            entries: &[
                wgpu::BindGroupLayoutEntry {
                    binding: 0,
                    visibility: wgpu::ShaderStages::FRAGMENT,
                    ty: wgpu::BindingType::Texture {
                        sample_type: wgpu::TextureSampleType::Float { filterable: true },
                        view_dimension: wgpu::TextureViewDimension::D2,
                        multisampled: false,
                    },
                    count: None,
                },
                wgpu::BindGroupLayoutEntry {
                    binding: 1,
                    visibility: wgpu::ShaderStages::FRAGMENT,
                    ty: wgpu::BindingType::Sampler(wgpu::SamplerBindingType::Filtering),
                    count: None,
                },
            ],
        });

        let cam_buffer = device.create_buffer(&wgpu::BufferDescriptor {
            label: Some("ggu_m3d_cam_buf"),
            size: std::mem::size_of::<CameraUniforms>() as u64,
            usage: wgpu::BufferUsages::UNIFORM | wgpu::BufferUsages::COPY_DST,
            mapped_at_creation: false,
        });

        let shadow_tex = device.create_texture(&wgpu::TextureDescriptor {
            label: Some("ggu_m3d_shadow_map"),
            size: wgpu::Extent3d {
                width: 2048,
                height: 2048,
                depth_or_array_layers: 1,
            },
            mip_level_count: 1,
            sample_count: 1,
            dimension: wgpu::TextureDimension::D2,
            format: wgpu::TextureFormat::Depth32Float,
            usage: wgpu::TextureUsages::RENDER_ATTACHMENT | wgpu::TextureUsages::TEXTURE_BINDING,
            view_formats: &[],
        });
        let shadow_cam_bgl = device.create_bind_group_layout(&wgpu::BindGroupLayoutDescriptor {
            label: Some("ggu_m3d_shadow_cam_bgl"),
            entries: &[wgpu::BindGroupLayoutEntry {
                binding: 0,
                visibility: wgpu::ShaderStages::VERTEX_FRAGMENT,
                ty: wgpu::BindingType::Buffer {
                    ty: wgpu::BufferBindingType::Uniform,
                    has_dynamic_offset: false,
                    min_binding_size: None,
                },
                count: None,
            }],
        });

        let shadow_view = shadow_tex.create_view(&wgpu::TextureViewDescriptor {
            label: Some("ggu_m3d_shadow_view"),
            aspect: wgpu::TextureAspect::DepthOnly,
            ..Default::default()
        });
        let shadow_sampler = device.create_sampler(&wgpu::SamplerDescriptor {
            label: Some("ggu_m3d_shadow_cmp"),
            compare: Some(wgpu::CompareFunction::LessEqual),
            mag_filter: wgpu::FilterMode::Linear,
            min_filter: wgpu::FilterMode::Linear,
            address_mode_u: wgpu::AddressMode::ClampToEdge,
            address_mode_v: wgpu::AddressMode::ClampToEdge,
            ..Default::default()
        });
        let ibl_sampler = device.create_sampler(&wgpu::SamplerDescriptor {
            label: Some("ggu_m3d_ibl_samp"),
            mag_filter: wgpu::FilterMode::Linear,
            min_filter: wgpu::FilterMode::Linear,
            mipmap_filter: wgpu::FilterMode::Linear,
            address_mode_u: wgpu::AddressMode::Repeat,
            address_mode_v: wgpu::AddressMode::ClampToEdge,
            ..Default::default()
        });
        let shadow_cam_bind_group = device.create_bind_group(&wgpu::BindGroupDescriptor {
            label: Some("ggu_m3d_shadow_cam_bg"),
            layout: &shadow_cam_bgl,
            entries: &[wgpu::BindGroupEntry {
                binding: 0,
                resource: cam_buffer.as_entire_binding(),
            }],
        });

        let mat_sampler = device.create_sampler(&wgpu::SamplerDescriptor {
            label: Some("ggu_m3d_mat_samp"),
            mag_filter: wgpu::FilterMode::Linear,
            min_filter: wgpu::FilterMode::Linear,
            mipmap_filter: wgpu::FilterMode::Linear,
            address_mode_u: wgpu::AddressMode::Repeat,
            address_mode_v: wgpu::AddressMode::Repeat,
            ..Default::default()
        });
        let blit_sampler = device.create_sampler(&wgpu::SamplerDescriptor {
            label: Some("ggu_m3d_blit_samp"),
            mag_filter: wgpu::FilterMode::Linear,
            min_filter: wgpu::FilterMode::Linear,
            ..Default::default()
        });

        let white_tex = upload_solid_tex(device, queue, [255, 255, 255, 255], true, "ggu_m3d_white");
        let flat_normal_tex = upload_solid_tex(device, queue, [128, 128, 255, 255], false, "ggu_m3d_flat_nrm");

        let shadow_mesh_layout = device.create_pipeline_layout(&wgpu::PipelineLayoutDescriptor {
            label: Some("ggu_m3d_shadow_mesh_pl"),
            bind_group_layouts: &[&shadow_cam_bgl, &mat_bgl],
            push_constant_ranges: &[],
        });
        let mesh_layout = device.create_pipeline_layout(&wgpu::PipelineLayoutDescriptor {
            label: Some("ggu_m3d_mesh_pl"),
            bind_group_layouts: &[&cam_bgl, &mat_bgl],
            push_constant_ranges: &[],
        });
        let cam_only_layout = device.create_pipeline_layout(&wgpu::PipelineLayoutDescriptor {
            label: Some("ggu_m3d_cam_only_pl"),
            bind_group_layouts: &[&cam_bgl],
            push_constant_ranges: &[],
        });
        let blit_layout = device.create_pipeline_layout(&wgpu::PipelineLayoutDescriptor {
            label: Some("ggu_m3d_blit_pl"),
            bind_group_layouts: &[&blit_bgl],
            push_constant_ranges: &[],
        });

        let vtx_attrs = wgpu::vertex_attr_array![
            0 => Float32x3,
            1 => Float32x3,
            2 => Float32x4,
            3 => Float32x2,
            4 => Float32x4,
            5 => Uint32x4,
            6 => Float32x4,
        ];
        let vtx_layout = wgpu::VertexBufferLayout {
            array_stride: std::mem::size_of::<Vertex3D>() as u64,
            step_mode: wgpu::VertexStepMode::Vertex,
            attributes: &vtx_attrs,
        };

        let shadow_pipeline = device.create_render_pipeline(&wgpu::RenderPipelineDescriptor {
            label: Some("ggu_m3d_shadow_pipe"),
            layout: Some(&shadow_mesh_layout),
            vertex: wgpu::VertexState {
                module: &shader,
                entry_point: "vs_shadow",
                buffers: std::slice::from_ref(&vtx_layout),
            },
            fragment: Some(wgpu::FragmentState {
                module: &shader,
                entry_point: "fs_shadow",
                targets: &[],
            }),
            primitive: wgpu::PrimitiveState {
                topology: wgpu::PrimitiveTopology::TriangleList,
                cull_mode: Some(wgpu::Face::Back),
                ..Default::default()
            },
            depth_stencil: Some(wgpu::DepthStencilState {
                format: wgpu::TextureFormat::Depth32Float,
                depth_write_enabled: true,
                depth_compare: wgpu::CompareFunction::LessEqual,
                stencil: wgpu::StencilState::default(),
                bias: wgpu::DepthBiasState {
                    constant: 2,
                    slope_scale: 2.0,
                    clamp: 0.0,
                },
            }),
            multisample: wgpu::MultisampleState::default(),
            multiview: None,
        });

        let make_mesh_pipe = |label: &str, cull: Option<wgpu::Face>, blend: bool| {
            device.create_render_pipeline(&wgpu::RenderPipelineDescriptor {
                label: Some(label),
                layout: Some(&mesh_layout),
                vertex: wgpu::VertexState {
                    module: &shader,
                    entry_point: "vs_main",
                    buffers: std::slice::from_ref(&vtx_layout),
                },
                fragment: Some(wgpu::FragmentState {
                    module: &shader,
                    entry_point: "fs_main",
                    targets: &[Some(wgpu::ColorTargetState {
                        format,
                        blend: Some(if blend {
                            wgpu::BlendState::ALPHA_BLENDING
                        } else {
                            wgpu::BlendState::REPLACE
                        }),
                        write_mask: wgpu::ColorWrites::ALL,
                    })],
                }),
                primitive: wgpu::PrimitiveState {
                    topology: wgpu::PrimitiveTopology::TriangleList,
                    cull_mode: cull,
                    ..Default::default()
                },
                depth_stencil: Some(wgpu::DepthStencilState {
                    format: wgpu::TextureFormat::Depth32Float,
                    depth_write_enabled: !blend,
                    depth_compare: wgpu::CompareFunction::LessEqual,
                    stencil: wgpu::StencilState::default(),
                    bias: wgpu::DepthBiasState::default(),
                }),
                multisample: wgpu::MultisampleState {
                    count: sample_count,
                    mask: !0,
                    alpha_to_coverage_enabled: false,
                },
                multiview: None,
            })
        };

        let opaque_cull_pipeline = make_mesh_pipe("ggu_m3d_opaque_cull", Some(wgpu::Face::Back), false);
        let opaque_twoside_pipeline = make_mesh_pipe("ggu_m3d_opaque_2s", None, false);
        let blend_pipeline = make_mesh_pipe("ggu_m3d_blend", None, true);

        let skybox_pipeline = device.create_render_pipeline(&wgpu::RenderPipelineDescriptor {
            label: Some("ggu_m3d_skybox_pipe"),
            layout: Some(&cam_only_layout),
            vertex: wgpu::VertexState {
                module: &shader,
                entry_point: "vs_skybox",
                buffers: &[],
            },
            fragment: Some(wgpu::FragmentState {
                module: &shader,
                entry_point: "fs_skybox",
                targets: &[Some(wgpu::ColorTargetState {
                    format,
                    blend: Some(wgpu::BlendState::REPLACE),
                    write_mask: wgpu::ColorWrites::ALL,
                })],
            }),
            primitive: wgpu::PrimitiveState::default(),
            depth_stencil: Some(wgpu::DepthStencilState {
                format: wgpu::TextureFormat::Depth32Float,
                depth_write_enabled: false,
                depth_compare: wgpu::CompareFunction::LessEqual,
                stencil: wgpu::StencilState::default(),
                bias: wgpu::DepthBiasState::default(),
            }),
            multisample: wgpu::MultisampleState {
                count: sample_count,
                mask: !0,
                alpha_to_coverage_enabled: false,
            },
            multiview: None,
        });

        let grid_pipeline = device.create_render_pipeline(&wgpu::RenderPipelineDescriptor {
            label: Some("ggu_m3d_grid_pipe"),
            layout: Some(&cam_only_layout),
            vertex: wgpu::VertexState {
                module: &shader,
                entry_point: "vs_grid",
                buffers: &[],
            },
            fragment: Some(wgpu::FragmentState {
                module: &shader,
                entry_point: "fs_grid",
                targets: &[Some(wgpu::ColorTargetState {
                    format,
                    blend: Some(wgpu::BlendState::ALPHA_BLENDING),
                    write_mask: wgpu::ColorWrites::ALL,
                })],
            }),
            primitive: wgpu::PrimitiveState::default(),
            depth_stencil: Some(wgpu::DepthStencilState {
                format: wgpu::TextureFormat::Depth32Float,
                depth_write_enabled: false,
                depth_compare: wgpu::CompareFunction::LessEqual,
                stencil: wgpu::StencilState::default(),
                bias: wgpu::DepthBiasState::default(),
            }),
            multisample: wgpu::MultisampleState {
                count: sample_count,
                mask: !0,
                alpha_to_coverage_enabled: false,
            },
            multiview: None,
        });

        let line_attrs = wgpu::vertex_attr_array![0 => Float32x3, 1 => Float32x4];
        let line_layout = wgpu::VertexBufferLayout {
            array_stride: std::mem::size_of::<LineVertex>() as u64,
            step_mode: wgpu::VertexStepMode::Vertex,
            attributes: &line_attrs,
        };
        let make_line_pipe = |label: &str, depth_cmp: wgpu::CompareFunction, bias: i32| {
            device.create_render_pipeline(&wgpu::RenderPipelineDescriptor {
                label: Some(label),
                layout: Some(&cam_only_layout),
                vertex: wgpu::VertexState {
                    module: &shader,
                    entry_point: "vs_line",
                    buffers: std::slice::from_ref(&line_layout),
                },
                fragment: Some(wgpu::FragmentState {
                    module: &shader,
                    entry_point: "fs_line",
                    targets: &[Some(wgpu::ColorTargetState {
                        format,
                        blend: Some(wgpu::BlendState::ALPHA_BLENDING),
                        write_mask: wgpu::ColorWrites::ALL,
                    })],
                }),
                primitive: wgpu::PrimitiveState {
                    topology: wgpu::PrimitiveTopology::LineList,
                    ..Default::default()
                },
                depth_stencil: Some(wgpu::DepthStencilState {
                    format: wgpu::TextureFormat::Depth32Float,
                    depth_write_enabled: false,
                    depth_compare: depth_cmp,
                    stencil: wgpu::StencilState::default(),
                    bias: wgpu::DepthBiasState {
                        constant: bias,
                        slope_scale: 0.0,
                        clamp: 0.0,
                    },
                }),
                multisample: wgpu::MultisampleState {
                    count: sample_count,
                    mask: !0,
                    alpha_to_coverage_enabled: false,
                },
                multiview: None,
            })
        };
        let wire_pipeline = device.create_render_pipeline(&wgpu::RenderPipelineDescriptor {
            label: Some("ggu_m3d_wire_pipe"),
            layout: Some(&mesh_layout),
            vertex: wgpu::VertexState {
                module: &shader,
                entry_point: "vs_wire",
                buffers: std::slice::from_ref(&line_layout),
            },
            fragment: Some(wgpu::FragmentState {
                module: &shader,
                entry_point: "fs_wire",
                targets: &[Some(wgpu::ColorTargetState {
                    format,
                    blend: Some(wgpu::BlendState::ALPHA_BLENDING),
                    write_mask: wgpu::ColorWrites::ALL,
                })],
            }),
            primitive: wgpu::PrimitiveState {
                topology: wgpu::PrimitiveTopology::LineList,
                ..Default::default()
            },
            depth_stencil: Some(wgpu::DepthStencilState {
                format: wgpu::TextureFormat::Depth32Float,
                depth_write_enabled: false,
                depth_compare: wgpu::CompareFunction::LessEqual,
                stencil: wgpu::StencilState::default(),
                bias: wgpu::DepthBiasState {
                    constant: -1,
                    slope_scale: 0.0,
                    clamp: 0.0,
                },
            }),
            multisample: wgpu::MultisampleState {
                count: sample_count,
                mask: !0,
                alpha_to_coverage_enabled: false,
            },
            multiview: None,
        });
        let line_pipeline = make_line_pipe("ggu_m3d_line_pipe", wgpu::CompareFunction::LessEqual, -1);
        let xray_line_pipeline = make_line_pipe("ggu_m3d_xray_pipe", wgpu::CompareFunction::Always, 0);

        let pt_attrs = wgpu::vertex_attr_array![0 => Float32x3, 1 => Float32x4];
        let pt_layout = wgpu::VertexBufferLayout {
            array_stride: (std::mem::size_of::<[f32; 7]>()) as u64,
            step_mode: wgpu::VertexStepMode::Instance,
            attributes: &pt_attrs,
        };
        let point_pipeline = device.create_render_pipeline(&wgpu::RenderPipelineDescriptor {
            label: Some("ggu_m3d_point_pipe"),
            layout: Some(&mesh_layout),
            vertex: wgpu::VertexState {
                module: &shader,
                entry_point: "vs_point",
                buffers: &[pt_layout],
            },
            fragment: Some(wgpu::FragmentState {
                module: &shader,
                entry_point: "fs_point",
                targets: &[Some(wgpu::ColorTargetState {
                    format,
                    blend: Some(wgpu::BlendState::REPLACE),
                    write_mask: wgpu::ColorWrites::ALL,
                })],
            }),
            primitive: wgpu::PrimitiveState::default(),
            depth_stencil: Some(wgpu::DepthStencilState {
                format: wgpu::TextureFormat::Depth32Float,
                depth_write_enabled: true,
                depth_compare: wgpu::CompareFunction::LessEqual,
                stencil: wgpu::StencilState::default(),
                bias: wgpu::DepthBiasState::default(),
            }),
            multisample: wgpu::MultisampleState {
                count: sample_count,
                mask: !0,
                alpha_to_coverage_enabled: false,
            },
            multiview: None,
        });

        let blit_pipeline = device.create_render_pipeline(&wgpu::RenderPipelineDescriptor {
            label: Some("ggu_m3d_blit_pipe"),
            layout: Some(&blit_layout),
            vertex: wgpu::VertexState {
                module: &shader,
                entry_point: "vs_blit",
                buffers: &[],
            },
            fragment: Some(wgpu::FragmentState {
                module: &shader,
                entry_point: "fs_blit",
                targets: &[Some(wgpu::ColorTargetState {
                    format,
                    blend: Some(wgpu::BlendState::REPLACE),
                    write_mask: wgpu::ColorWrites::ALL,
                })],
            }),
            primitive: wgpu::PrimitiveState::default(),
            depth_stencil: None,
            multisample: wgpu::MultisampleState::default(),
            multiview: None,
        });

        Self {
            target_format: format,
            sample_count,
            cam_bgl,
            mat_bgl,
            blit_bgl,
            cam_buffer,
            shadow_cam_bind_group,
            cam_bind_group: None,
            _shadow_tex: shadow_tex,
            shadow_view,
            shadow_sampler,
            ibl_sampler,
            ibl_cache: HashMap::new(),
            ibl_order: Vec::new(),
            mat_sampler,
            blit_sampler,
            _white_tex: white_tex,
            _flat_normal_tex: flat_normal_tex,
            shadow_pipeline,
            opaque_cull_pipeline,
            opaque_twoside_pipeline,
            blend_pipeline,
            skybox_pipeline,
            grid_pipeline,
            wire_pipeline,
            line_pipeline,
            xray_line_pipeline,
            point_pipeline,
            blit_pipeline,
            targets: None,
            scenes: HashMap::new(),
            overlay_buf: None,
            xray_buf: None,
            last_snapshot_id: 0,
        }
    }

    fn ensure_ibl_bound(
        &mut self,
        device: &wgpu::Device,
        queue: &wgpu::Queue,
        ibl_id: u64,
        ibl: &IblEnvironment,
    ) {
        if let std::collections::hash_map::Entry::Vacant(e) = self.ibl_cache.entry(ibl_id) {
            let gpu_ibl = upload_ibl_texture(device, queue, ibl);
            e.insert(gpu_ibl);
            self.ibl_order.push(ibl_id);
            while self.ibl_order.len() > 6 {
                let victim = self.ibl_order.remove(0);
                if victim != ibl_id {
                    self.ibl_cache.remove(&victim);
                } else {
                    self.ibl_order.push(victim);
                    break;
                }
            }
        }
        let needs_bg = self
            .cam_bind_group
            .as_ref()
            .is_none_or(|(id, _)| *id != ibl_id);
        if needs_bg {
            if let Some(tex) = self.ibl_cache.get(&ibl_id) {
                let bg = device.create_bind_group(&wgpu::BindGroupDescriptor {
                    label: Some("ggu_m3d_cam_bg"),
                    layout: &self.cam_bgl,
                    entries: &[
                        wgpu::BindGroupEntry {
                            binding: 0,
                            resource: self.cam_buffer.as_entire_binding(),
                        },
                        wgpu::BindGroupEntry {
                            binding: 1,
                            resource: wgpu::BindingResource::TextureView(&self.shadow_view),
                        },
                        wgpu::BindGroupEntry {
                            binding: 2,
                            resource: wgpu::BindingResource::Sampler(&self.shadow_sampler),
                        },
                        wgpu::BindGroupEntry {
                            binding: 3,
                            resource: wgpu::BindingResource::TextureView(&tex.view),
                        },
                        wgpu::BindGroupEntry {
                            binding: 4,
                            resource: wgpu::BindingResource::Sampler(&self.ibl_sampler),
                        },
                    ],
                });
                self.cam_bind_group = Some((ibl_id, bg));
            }
        }
    }

    fn ensure_targets(&mut self, device: &wgpu::Device, width: u32, height: u32) {
        let w = width.max(1);
        let h = height.max(1);
        if self
            .targets
            .as_ref()
            .is_some_and(|t| t.width == w && t.height == h && t.format == self.target_format)
        {
            return;
        }

        let size = wgpu::Extent3d {
            width: w,
            height: h,
            depth_or_array_layers: 1,
        };
        let msaa_color_view = if self.sample_count > 1 {
            let tex = device.create_texture(&wgpu::TextureDescriptor {
                label: Some("ggu_m3d_msaa_color"),
                size,
                mip_level_count: 1,
                sample_count: self.sample_count,
                dimension: wgpu::TextureDimension::D2,
                format: self.target_format,
                usage: wgpu::TextureUsages::RENDER_ATTACHMENT,
                view_formats: &[],
            });
            Some(tex.create_view(&wgpu::TextureViewDescriptor::default()))
        } else {
            None
        };

        let resolved_tex = device.create_texture(&wgpu::TextureDescriptor {
            label: Some("ggu_m3d_resolved_color"),
            size,
            mip_level_count: 1,
            sample_count: 1,
            dimension: wgpu::TextureDimension::D2,
            format: self.target_format,
            usage: wgpu::TextureUsages::RENDER_ATTACHMENT
                | wgpu::TextureUsages::TEXTURE_BINDING
                | wgpu::TextureUsages::COPY_SRC,
            view_formats: &[],
        });
        let resolved_view = resolved_tex.create_view(&wgpu::TextureViewDescriptor::default());

        let depth_tex = device.create_texture(&wgpu::TextureDescriptor {
            label: Some("ggu_m3d_depth"),
            size,
            mip_level_count: 1,
            sample_count: self.sample_count,
            dimension: wgpu::TextureDimension::D2,
            format: wgpu::TextureFormat::Depth32Float,
            usage: wgpu::TextureUsages::RENDER_ATTACHMENT,
            view_formats: &[],
        });
        let depth_view = depth_tex.create_view(&wgpu::TextureViewDescriptor::default());

        let blit_bind_group = device.create_bind_group(&wgpu::BindGroupDescriptor {
            label: Some("ggu_m3d_blit_bg"),
            layout: &self.blit_bgl,
            entries: &[
                wgpu::BindGroupEntry {
                    binding: 0,
                    resource: wgpu::BindingResource::TextureView(&resolved_view),
                },
                wgpu::BindGroupEntry {
                    binding: 1,
                    resource: wgpu::BindingResource::Sampler(&self.blit_sampler),
                },
            ],
        });

        self.targets = Some(OffscreenTargets {
            width: w,
            height: h,
            format: self.target_format,
            msaa_color_view,
            _resolved_tex: resolved_tex,
            resolved_view,
            _depth_tex: depth_tex,
            depth_view,
            blit_bind_group,
        });
    }

    fn ensure_scene_uploaded(
        &mut self,
        device: &wgpu::Device,
        queue: &wgpu::Queue,
        key: SceneCacheKey,
        scene: &Scene3D,
        live_tabs: &[TabId],
    ) {
        // Evict closed tabs from GPU memory cleanly
        self.scenes.retain(|k, _| live_tabs.contains(&k.tab_id));
        if self.scenes.contains_key(&key) {
            return;
        }

        let mut gpu_textures = Vec::with_capacity(scene.textures.len());
        for t in &scene.textures {
            gpu_textures.push(upload_scene_texture(device, queue, t));
        }

        let identity_joints = JointUniforms {
            matrices: [MAT4_IDENTITY; MAX_JOINTS],
        };
        let mut primitives = Vec::with_capacity(scene.primitives.len());
        let mut has_triangles = false;

        for prim in &scene.primitives {
            let vbuf = create_buf_init(
                device,
                "ggu_m3d_vtx",
                bytemuck::cast_slice(&prim.vertices),
                wgpu::BufferUsages::VERTEX | wgpu::BufferUsages::COPY_DST,
            );
            let (ibuf, icount) = if prim.topology == PrimitiveTopologyMode::Triangles
                && !prim.indices.is_empty()
            {
                has_triangles = true;
                (
                    Some(create_buf_init(
                        device,
                        "ggu_m3d_idx",
                        bytemuck::cast_slice(&prim.indices),
                        wgpu::BufferUsages::INDEX,
                    )),
                    prim.indices.len() as u32,
                )
            } else {
                if prim.topology == PrimitiveTopologyMode::Triangles && prim.vertices.len() >= 3 {
                    has_triangles = true;
                }
                (None, 0)
            };

            // Prebuild edge-line buffer (`LineList`) so Wireframe works with zero POLYGON_MODE_LINE feature!
            let (wire_buffer, wire_vertex_count) =
                if prim.topology == PrimitiveTopologyMode::Triangles {
                    let wire_verts = build_wireframe_lines(&prim.vertices, &prim.indices);
                    if !wire_verts.is_empty() {
                        (
                            Some(create_buf_init(
                                device,
                                "ggu_m3d_wire",
                                bytemuck::cast_slice(&wire_verts),
                                wgpu::BufferUsages::VERTEX,
                            )),
                            wire_verts.len() as u32,
                        )
                    } else {
                        (None, 0)
                    }
                } else {
                    (None, 0)
                };

            let point_buffer = if prim.topology == PrimitiveTopologyMode::Points {
                let mut pts: Vec<[f32; 7]> = Vec::with_capacity(prim.vertices.len());
                for v in &prim.vertices {
                    pts.push([
                        v.position[0],
                        v.position[1],
                        v.position[2],
                        v.color[0],
                        v.color[1],
                        v.color[2],
                        v.color[3],
                    ]);
                }
                Some(create_buf_init(
                    device,
                    "ggu_m3d_pts",
                    bytemuck::cast_slice(&pts),
                    wgpu::BufferUsages::VERTEX,
                ))
            } else {
                None
            };

            let mat = prim
                .material_index
                .and_then(|i| scene.materials.get(i))
                .cloned()
                .unwrap_or_default();
            let tex_mask = (mat.base_color_texture.is_some() as u32)
                | ((mat.metallic_roughness_texture.is_some() as u32) << 1)
                | ((mat.normal_texture.is_some() as u32) << 2)
                | ((mat.emissive_texture.is_some() as u32) << 3)
                | ((mat.occlusion_texture.is_some() as u32) << 4);
            let obj_u = ObjectUniforms {
                model: MAT4_IDENTITY,
                base_color_factor: mat.base_color_factor,
                emissive_factor: [
                    mat.emissive_factor[0],
                    mat.emissive_factor[1],
                    mat.emissive_factor[2],
                    mat.occlusion_strength,
                ],
                pbr_params: [
                    mat.metallic_factor,
                    mat.roughness_factor,
                    mat.normal_scale,
                    mat.alpha_cutoff,
                ],
                uv_params: [
                    mat.uv_offset[0],
                    mat.uv_offset[1],
                    mat.uv_scale[0],
                    mat.uv_scale[1],
                ],
                flags: [
                    match mat.alpha_mode {
                        AlphaMode::Opaque => 0,
                        AlphaMode::Mask => 1,
                        AlphaMode::Blend => 2,
                    },
                    mat.unlit as u32,
                    prim.skin_index.is_some() as u32,
                    tex_mask,
                ],
                extra: [mat.uv_rotation, mat.double_sided as u32 as f32, 0.0, 0.0],
            };
            let obj_buffer = create_buf_init(
                device,
                "ggu_m3d_obj",
                bytemuck::bytes_of(&obj_u),
                wgpu::BufferUsages::UNIFORM | wgpu::BufferUsages::COPY_DST,
            );
            let joint_buffer = create_buf_init(
                device,
                "ggu_m3d_joints",
                bytemuck::bytes_of(&identity_joints),
                wgpu::BufferUsages::UNIFORM | wgpu::BufferUsages::COPY_DST,
            );

            let base_view = mat
                .base_color_texture
                .and_then(|i| gpu_textures.get(i))
                .map(|t| &t.view)
                .unwrap_or(&self._white_tex.view);
            let mr_view = mat
                .metallic_roughness_texture
                .and_then(|i| gpu_textures.get(i))
                .map(|t| &t.view)
                .unwrap_or(&self._white_tex.view);
            let norm_view = mat
                .normal_texture
                .and_then(|i| gpu_textures.get(i))
                .map(|t| &t.view)
                .unwrap_or(&self._flat_normal_tex.view);
            let emis_view = mat
                .emissive_texture
                .and_then(|i| gpu_textures.get(i))
                .map(|t| &t.view)
                .unwrap_or(&self._white_tex.view);
            let occ_view = mat
                .occlusion_texture
                .and_then(|i| gpu_textures.get(i))
                .map(|t| &t.view)
                .unwrap_or(&self._white_tex.view);

            let bind_group = device.create_bind_group(&wgpu::BindGroupDescriptor {
                label: Some("ggu_m3d_mat_bg"),
                layout: &self.mat_bgl,
                entries: &[
                    wgpu::BindGroupEntry {
                        binding: 0,
                        resource: obj_buffer.as_entire_binding(),
                    },
                    wgpu::BindGroupEntry {
                        binding: 1,
                        resource: wgpu::BindingResource::TextureView(base_view),
                    },
                    wgpu::BindGroupEntry {
                        binding: 2,
                        resource: wgpu::BindingResource::TextureView(mr_view),
                    },
                    wgpu::BindGroupEntry {
                        binding: 3,
                        resource: wgpu::BindingResource::TextureView(norm_view),
                    },
                    wgpu::BindGroupEntry {
                        binding: 4,
                        resource: wgpu::BindingResource::TextureView(emis_view),
                    },
                    wgpu::BindGroupEntry {
                        binding: 5,
                        resource: wgpu::BindingResource::TextureView(occ_view),
                    },
                    wgpu::BindGroupEntry {
                        binding: 6,
                        resource: wgpu::BindingResource::Sampler(&self.mat_sampler),
                    },
                    wgpu::BindGroupEntry {
                        binding: 7,
                        resource: joint_buffer.as_entire_binding(),
                    },
                ],
            });

            primitives.push(GpuPrimitive {
                node_index: prim.node_index,
                material_index: prim.material_index,
                skin_index: prim.skin_index,
                topology: prim.topology,
                vertex_buffer: vbuf,
                index_buffer: ibuf,
                index_count: icount,
                vertex_count: prim.vertices.len() as u32,
                wire_buffer,
                wire_vertex_count,
                point_buffer,
                alpha_mode: mat.alpha_mode,
                double_sided: mat.double_sided,
                center: prim.bounds.center,
                obj_buffer,
                joint_buffer,
                bind_group,
                morph_rev_uploaded: 0,
            });
        }

        self.scenes.insert(
            key,
            GpuScene {
                _textures: gpu_textures,
                primitives,
                has_triangles,
            },
        );
    }

    fn render_offscreen(
        &mut self,
        device: &wgpu::Device,
        queue: &wgpu::Queue,
        prim: &Model3DPrimitive,
        width: u32,
        height: u32,
        transparent_bg: bool,
    ) {
        let key = SceneCacheKey {
            tab_id: prim.tab_id,
            generation: prim.scene_generation,
        };
        self.ensure_scene_uploaded(device, queue, key, &prim.scene, &prim.live_tab_ids);
        self.ensure_targets(device, width, height);
        self.ensure_ibl_bound(device, queue, prim.ibl_id, &prim.ibl);

        let root_m = up_axis_root_matrix(prim.state.up_axis);
        let bounds = prim.scene.bounds;
        let aspect = (width.max(1) as f32) / (height.max(1) as f32);
        let (view_proj, _view, eye, near, far) = compute_view_proj(&prim.state, &bounds, aspect);
        let inv_vp = mat4_inverse(view_proj);

        // Tight directional light orthographic frustum around SceneBounds for 2048x2048 PCF shadow
        let key_dir = v3_norm([0.62, 0.85, 0.56]);
        let light_target = mat4_transform_point(root_m, bounds.center);
        let light_r = (bounds.radius * 1.65).max(0.5);
        let light_eye = v3_add(light_target, v3_scale(key_dir, light_r * 3.0));
        let light_view = mat4_look_at(light_eye, light_target, [0.0, 1.0, 0.0]);
        let light_proj = mat4_ortho_rh(-light_r, light_r, -light_r, light_r, 0.05, light_r * 8.0);
        let light_vp = mat4_mul(light_proj, light_view);

        let grid_step = if bounds.radius > 20.0 {
            5.0
        } else if bounds.radius > 4.0 {
            1.0
        } else if bounds.radius > 0.6 {
            0.25
        } else {
            0.1
        };
        let ground_y = mat4_transform_point(root_m, bounds.min)[1].min(bounds.min[1]);
        let bg = color_to_vec4(prim.theme.surface_bg);
        let accent = color_to_vec4(prim.theme.accent);
        let cap_base = color_to_vec4(prim.theme.tab_active_bg);
        let clip_cap_color = [
            accent[0] * 0.48 + cap_base[0] * 0.52,
            accent[1] * 0.48 + cap_base[1] * 0.52,
            accent[2] * 0.48 + cap_base[2] * 0.52,
            1.0,
        ];
        let clip_plane = compute_clip_plane(
            prim.studio.clip_axis,
            prim.studio.clip_flip,
            prim.studio.clip_offset,
            bounds,
            root_m,
        );
        let clear_a = if transparent_bg { 0.0 } else { 1.0 };

        let cam_u = CameraUniforms {
            view_proj,
            light_view_proj: light_vp,
            inv_view_proj: inv_vp,
            cam_pos: [eye[0], eye[1], eye[2], far],
            grid_params: [
                ground_y,
                grid_step,
                (bounds.radius * 9.0).max(6.0),
                if prim.state.show_grid && !transparent_bg { 1.0 } else { 0.0 },
            ],
            bg_color: [bg[0], bg[1], bg[2], clear_a],
            accent_color: accent,
            border_color: color_to_vec4(prim.theme.border),
            misc: [
                prim.state.shading_mode.as_u32() as f32,
                if !transparent_bg && prim.state.shading_mode == ShadingMode::Pbr { 1.0 } else { 0.0 },
                near,
                prim.state.point_size.clamp(1.0, 12.0),
            ],
            key_light_dir: [key_dir[0], key_dir[1], key_dir[2], 1.15],
            sh_irradiance: prim.ibl.sh_irradiance,
            ibl_params: [
                prim.studio.env_rotation_deg.to_radians(),
                prim.studio.env_exposure.clamp(0.1, 4.0),
                if prim.studio.show_skybox && !transparent_bg { 1.0 } else { 0.0 },
                prim.ibl.hdr_scale.max(0.01),
            ],
            clip_plane,
            clip_cap_color,
        };
        queue.write_buffer(&self.cam_buffer, 0, bytemuck::bytes_of(&cam_u));

        // Evaluate skeletal pose & update per-primitive model / skinning / morph buffers
        let pose: EvaluatedPose = evaluate_pose(
            &prim.scene,
            prim.state.anim_clip,
            prim.state.anim_time,
        );
        let mut joint_u = JointUniforms {
            matrices: [MAT4_IDENTITY; MAX_JOINTS],
        };
        for (i, &m) in pose.joint_matrices.iter().take(MAX_JOINTS).enumerate() {
            joint_u.matrices[i] = m;
        }

        let Some(gpu_scene) = self.scenes.get_mut(&key) else {
            return;
        };

        let mut opaque_idxs = Vec::new();
        let mut blend_idxs: Vec<(f32, usize)> = Vec::new();

        for (p_idx, gp) in gpu_scene.primitives.iter_mut().enumerate() {
            if prim.hidden_primitives.contains(&p_idx) {
                continue;
            }
            let src_prim = &prim.scene.primitives[p_idx];
            // CPU morph target blending only when revision changed (zero idle upload!)
            if !src_prim.morph_targets.is_empty() && gp.morph_rev_uploaded != prim.morph_revision {
                let weights = prim
                    .state
                    .morph_weights
                    .get(&p_idx)
                    .map(Vec::as_slice)
                    .unwrap_or(&[]);
                let morphed = apply_morph_targets(&src_prim.vertices, &src_prim.morph_targets, weights);
                queue.write_buffer(&gp.vertex_buffer, 0, bytemuck::cast_slice(&morphed));
                gp.morph_rev_uploaded = prim.morph_revision;
            }

            let nw = pose
                .world_transforms
                .get(gp.node_index)
                .copied()
                .unwrap_or(MAT4_IDENTITY);
            let prim_world_center = mat4_transform_point(nw, gp.center);
            let explode = explode_offset_for_primitive(
                prim_world_center,
                bounds.center,
                bounds.radius,
                prim.studio.explode_factor,
            );
            let explode_m = mat4_translate(explode);
            let world_m = if gp.skin_index.is_some() {
                mat4_mul(root_m, explode_m)
            } else {
                mat4_mul(root_m, mat4_mul(explode_m, nw))
            };

            let mat = gp
                .material_index
                .and_then(|i| prim.scene.materials.get(i))
                .cloned()
                .unwrap_or_default();
            let tex_mask = (mat.base_color_texture.is_some() as u32)
                | ((mat.metallic_roughness_texture.is_some() as u32) << 1)
                | ((mat.normal_texture.is_some() as u32) << 2)
                | ((mat.emissive_texture.is_some() as u32) << 3)
                | ((mat.occlusion_texture.is_some() as u32) << 4);
            let obj_u = ObjectUniforms {
                model: world_m,
                base_color_factor: mat.base_color_factor,
                emissive_factor: [
                    mat.emissive_factor[0],
                    mat.emissive_factor[1],
                    mat.emissive_factor[2],
                    mat.occlusion_strength,
                ],
                pbr_params: [
                    mat.metallic_factor,
                    mat.roughness_factor,
                    mat.normal_scale,
                    mat.alpha_cutoff,
                ],
                uv_params: [
                    mat.uv_offset[0],
                    mat.uv_offset[1],
                    mat.uv_scale[0],
                    mat.uv_scale[1],
                ],
                flags: [
                    match mat.alpha_mode {
                        AlphaMode::Opaque => 0,
                        AlphaMode::Mask => 1,
                        AlphaMode::Blend => 2,
                    },
                    mat.unlit as u32,
                    gp.skin_index.is_some() as u32,
                    tex_mask,
                ],
                extra: [mat.uv_rotation, mat.double_sided as u32 as f32, 0.0, 0.0],
            };
            queue.write_buffer(&gp.obj_buffer, 0, bytemuck::bytes_of(&obj_u));
            if gp.skin_index.is_some() {
                queue.write_buffer(&gp.joint_buffer, 0, bytemuck::bytes_of(&joint_u));
            }

            if gp.topology == PrimitiveTopologyMode::Triangles {
                if gp.alpha_mode == AlphaMode::Blend {
                    let c_w = mat4_transform_point(world_m, gp.center);
                    let d = v3_sub(eye, c_w);
                    blend_idxs.push((v3_dot(d, d), p_idx));
                } else {
                    opaque_idxs.push(p_idx);
                }
            }
        }
        blend_idxs.sort_by(|a, b| b.0.partial_cmp(&a.0).unwrap_or(std::cmp::Ordering::Equal));

        // Build optional Bounding Box + X-Ray Skeleton line buffers
        let mut bbox_lines: Vec<LineVertex> = Vec::new();
        if prim.state.show_bbox && !transparent_bg {
            push_bbox_lines(&mut bbox_lines, bounds, root_m, color_to_vec4(prim.theme.accent));
        }
        self.overlay_buf = if !bbox_lines.is_empty() {
            Some((
                create_buf_init(
                    device,
                    "ggu_m3d_bbox_lines",
                    bytemuck::cast_slice(&bbox_lines),
                    wgpu::BufferUsages::VERTEX,
                ),
                bbox_lines.len() as u32,
            ))
        } else {
            None
        };

        let mut xray_lines: Vec<LineVertex> = Vec::new();
        if prim.state.show_skeleton && !transparent_bg && !pose.bone_segments.is_empty() {
            let bone_col = color_to_vec4(rgb8(56, 189, 248));
            for &(p0, p1) in &pose.bone_segments {
                let w0 = mat4_transform_point(root_m, p0);
                let w1 = mat4_transform_point(root_m, p1);
                xray_lines.push(LineVertex {
                    position: w0,
                    color: bone_col,
                });
                xray_lines.push(LineVertex {
                    position: w1,
                    color: bone_col,
                });
            }
        }
        if !transparent_bg && !prim.studio.measure_points.is_empty() {
            push_ruler_lines(
                &mut xray_lines,
                &prim.studio.measure_points,
                bounds.radius,
                color_to_vec4(prim.theme.accent),
            );
        }
        self.xray_buf = if !xray_lines.is_empty() {
            Some((
                create_buf_init(
                    device,
                    "ggu_m3d_xray_lines",
                    bytemuck::cast_slice(&xray_lines),
                    wgpu::BufferUsages::VERTEX,
                ),
                xray_lines.len() as u32,
            ))
        } else {
            None
        };

        let mut encoder = device.create_command_encoder(&wgpu::CommandEncoderDescriptor {
            label: Some("ggu_m3d_encoder"),
        });

        // Pass 1: 2048x2048 Directional Shadow Map (uses shadow_cam_bind_group WITHOUT shadow_map!)
        if gpu_scene.has_triangles && !transparent_bg {
            let mut spass = encoder.begin_render_pass(&wgpu::RenderPassDescriptor {
                label: Some("ggu_m3d_shadow_pass"),
                color_attachments: &[],
                depth_stencil_attachment: Some(wgpu::RenderPassDepthStencilAttachment {
                    view: &self.shadow_view,
                    depth_ops: Some(wgpu::Operations {
                        load: wgpu::LoadOp::Clear(1.0),
                        store: wgpu::StoreOp::Store,
                    }),
                    stencil_ops: None,
                }),
                timestamp_writes: None,
                occlusion_query_set: None,
            });
            spass.set_pipeline(&self.shadow_pipeline);
            spass.set_bind_group(0, &self.shadow_cam_bind_group, &[]);
            for &p_idx in &opaque_idxs {
                let gp = &gpu_scene.primitives[p_idx];
                if gp.index_buffer.is_some() && gp.index_count == 0 {
                    continue;
                }
                if gp.index_buffer.is_none() && gp.vertex_count == 0 {
                    continue;
                }
                spass.set_bind_group(1, &gp.bind_group, &[]);
                spass.set_vertex_buffer(0, gp.vertex_buffer.slice(..));
                if let Some(ib) = gp.index_buffer.as_ref() {
                    spass.set_index_buffer(ib.slice(..), wgpu::IndexFormat::Uint32);
                    spass.draw_indexed(0..gp.index_count, 0, 0..1);
                } else {
                    spass.draw(0..gp.vertex_count, 0..1);
                }
            }
        }

        // Pass 2: Main Offscreen MSAA Color + Depth Pass
        let Some(targets) = self.targets.as_ref() else {
            return;
        };
        let Some((_, cam_bg)) = self.cam_bind_group.as_ref() else {
            return;
        };
        let (color_view, resolve_target) = if let Some(msaa) = targets.msaa_color_view.as_ref() {
            (msaa, Some(&targets.resolved_view))
        } else {
            (&targets.resolved_view, None)
        };
        let clear_color = wgpu::Color {
            r: bg[0] as f64,
            g: bg[1] as f64,
            b: bg[2] as f64,
            a: clear_a as f64,
        };

        {
            let mut rpass = encoder.begin_render_pass(&wgpu::RenderPassDescriptor {
                label: Some("ggu_m3d_main_pass"),
                color_attachments: &[Some(wgpu::RenderPassColorAttachment {
                    view: color_view,
                    resolve_target,
                    ops: wgpu::Operations {
                        load: wgpu::LoadOp::Clear(clear_color),
                        store: wgpu::StoreOp::Store,
                    },
                })],
                depth_stencil_attachment: Some(wgpu::RenderPassDepthStencilAttachment {
                    view: &targets.depth_view,
                    depth_ops: Some(wgpu::Operations {
                        load: wgpu::LoadOp::Clear(1.0),
                        store: wgpu::StoreOp::Store,
                    }),
                    stencil_ops: None,
                }),
                timestamp_writes: None,
                occlusion_query_set: None,
            });

            // Opaque & Alpha-Mask Meshes
            for &p_idx in &opaque_idxs {
                let gp = &gpu_scene.primitives[p_idx];
                if gp.index_buffer.is_some() && gp.index_count == 0 {
                    continue;
                }
                if gp.index_buffer.is_none() && gp.vertex_count == 0 {
                    continue;
                }
                let pipe = if gp.double_sided {
                    &self.opaque_twoside_pipeline
                } else {
                    &self.opaque_cull_pipeline
                };
                rpass.set_pipeline(pipe);
                rpass.set_bind_group(0, cam_bg, &[]);
                rpass.set_bind_group(1, &gp.bind_group, &[]);
                rpass.set_vertex_buffer(0, gp.vertex_buffer.slice(..));
                if let Some(ib) = gp.index_buffer.as_ref() {
                    rpass.set_index_buffer(ib.slice(..), wgpu::IndexFormat::Uint32);
                    rpass.draw_indexed(0..gp.index_count, 0, 0..1);
                } else {
                    rpass.draw(0..gp.vertex_count, 0..1);
                }
            }

            // Point Clouds
            rpass.set_pipeline(&self.point_pipeline);
            rpass.set_bind_group(0, cam_bg, &[]);
            for (p_idx, gp) in gpu_scene.primitives.iter().enumerate() {
                if prim.hidden_primitives.contains(&p_idx)
                    || gp.topology != PrimitiveTopologyMode::Points
                    || gp.vertex_count == 0
                {
                    continue;
                }
                if let Some(pb) = gp.point_buffer.as_ref() {
                    rpass.set_bind_group(1, &gp.bind_group, &[]);
                    rpass.set_vertex_buffer(0, pb.slice(..));
                    rpass.draw(0..6, 0..gp.vertex_count);
                }
            }

            // Fullscreen Environment Skybox (early-Z rejected behind opaque geometry, z = 1.0)
            if !transparent_bg && prim.studio.show_skybox {
                rpass.set_pipeline(&self.skybox_pipeline);
                rpass.set_bind_group(0, cam_bg, &[]);
                rpass.draw(0..3, 0..1);
            }

            // Infinite Anti-Aliased Ground Grid + Shadow Catcher
            if !transparent_bg && (prim.state.show_grid || gpu_scene.has_triangles) {
                rpass.set_pipeline(&self.grid_pipeline);
                rpass.set_bind_group(0, cam_bg, &[]);
                rpass.draw(0..3, 0..1);
            }

            // Alpha-Blend Meshes sorted back-to-front
            if !blend_idxs.is_empty() {
                rpass.set_pipeline(&self.blend_pipeline);
                rpass.set_bind_group(0, cam_bg, &[]);
                for &(_, p_idx) in &blend_idxs {
                    let gp = &gpu_scene.primitives[p_idx];
                    if gp.index_buffer.is_some() && gp.index_count == 0 {
                        continue;
                    }
                    if gp.index_buffer.is_none() && gp.vertex_count == 0 {
                        continue;
                    }
                    rpass.set_bind_group(1, &gp.bind_group, &[]);
                    rpass.set_vertex_buffer(0, gp.vertex_buffer.slice(..));
                    if let Some(ib) = gp.index_buffer.as_ref() {
                        rpass.set_index_buffer(ib.slice(..), wgpu::IndexFormat::Uint32);
                        rpass.draw_indexed(0..gp.index_count, 0, 0..1);
                    } else {
                        rpass.draw(0..gp.vertex_count, 0..1);
                    }
                }
            }

            // Wireframe Overlay (universal LineList, exploded + clip-plane aware, ZERO POLYGON_MODE_LINE!)
            if prim.state.wireframe && !transparent_bg {
                rpass.set_pipeline(&self.wire_pipeline);
                rpass.set_bind_group(0, cam_bg, &[]);
                for (p_idx, gp) in gpu_scene.primitives.iter().enumerate() {
                    if prim.hidden_primitives.contains(&p_idx) {
                        continue;
                    }
                    if let Some(wb) = gp.wire_buffer.as_ref() {
                        if gp.wire_vertex_count > 0 {
                            rpass.set_bind_group(1, &gp.bind_group, &[]);
                            rpass.set_vertex_buffer(0, wb.slice(..));
                            rpass.draw(0..gp.wire_vertex_count, 0..1);
                        }
                    }
                }
            }

            // Bounding Box Overlay
            if let Some((buf, count)) = self.overlay_buf.as_ref() {
                rpass.set_pipeline(&self.line_pipeline);
                rpass.set_bind_group(0, cam_bg, &[]);
                rpass.set_vertex_buffer(0, buf.slice(..));
                rpass.draw(0..*count, 0..1);
            }

            // X-Ray Skeleton & 3D Ruler Overlay (CompareFunction::Always, unclipped)
            if let Some((buf, count)) = self.xray_buf.as_ref() {
                rpass.set_pipeline(&self.xray_line_pipeline);
                rpass.set_bind_group(0, cam_bg, &[]);
                rpass.set_vertex_buffer(0, buf.slice(..));
                rpass.draw(0..*count, 0..1);
            }
        }

        queue.submit(std::iter::once(encoder.finish()));
    }

    fn capture_transparent_snapshot(
        &mut self,
        device: &wgpu::Device,
        queue: &wgpu::Queue,
        prim: &Model3DPrimitive,
        width: u32,
        height: u32,
    ) {
        self.render_offscreen(device, queue, prim, width, height, true);
        let Some(targets) = self.targets.as_ref() else {
            return;
        };
        let bpp = 4u32;
        let unpadded = width * bpp;
        let align = wgpu::COPY_BYTES_PER_ROW_ALIGNMENT;
        let padded = unpadded.div_ceil(align) * align;
        let buf_size = (padded as u64) * (height as u64);

        let staging = device.create_buffer(&wgpu::BufferDescriptor {
            label: Some("ggu_m3d_snapshot_staging"),
            size: buf_size,
            usage: wgpu::BufferUsages::MAP_READ | wgpu::BufferUsages::COPY_DST,
            mapped_at_creation: false,
        });
        let mut enc = device.create_command_encoder(&wgpu::CommandEncoderDescriptor {
            label: Some("ggu_m3d_snapshot_copy"),
        });
        enc.copy_texture_to_buffer(
            wgpu::ImageCopyTexture {
                texture: &targets._resolved_tex,
                mip_level: 0,
                origin: wgpu::Origin3d::ZERO,
                aspect: wgpu::TextureAspect::All,
            },
            wgpu::ImageCopyBuffer {
                buffer: &staging,
                layout: wgpu::ImageDataLayout {
                    offset: 0,
                    bytes_per_row: Some(padded),
                    rows_per_image: Some(height),
                },
            },
            wgpu::Extent3d {
                width,
                height,
                depth_or_array_layers: 1,
            },
        );
        queue.submit(std::iter::once(enc.finish()));

        let slice = staging.slice(..);
        let (tx, rx) = std::sync::mpsc::channel();
        slice.map_async(wgpu::MapMode::Read, move |res| {
            let _ = tx.send(res);
        });
        device.poll(wgpu::Maintain::Wait);
        if rx.recv().ok().and_then(|r| r.ok()).is_some() {
            let data = slice.get_mapped_range();
            let is_bgra = matches!(
                targets.format,
                wgpu::TextureFormat::Bgra8Unorm | wgpu::TextureFormat::Bgra8UnormSrgb
            );
            let mut rgba = Vec::with_capacity((width * height * 4) as usize);
            for y in 0..height {
                let row_start = (y * padded) as usize;
                let row_end = row_start + (unpadded as usize);
                if is_bgra {
                    for px in data[row_start..row_end].as_chunks::<4>().0 {
                        rgba.extend_from_slice(&[px[2], px[1], px[0], px[3]]);
                    }
                } else {
                    rgba.extend_from_slice(&data[row_start..row_end]);
                }
            }
            drop(data);
            staging.unmap();
            if let Ok(mut slot) = prim.snapshot_slot.lock() {
                *slot = Some((width, height, rgba));
            }
        }
    }
}

fn create_buf_init(
    device: &wgpu::Device,
    label: &str,
    data: &[u8],
    usage: wgpu::BufferUsages,
) -> wgpu::Buffer {
    let size = (data.len() as u64).max(16).div_ceil(4) * 4;
    let buf = device.create_buffer(&wgpu::BufferDescriptor {
        label: Some(label),
        size,
        usage,
        mapped_at_creation: true,
    });
    buf.slice(..data.len() as u64).get_mapped_range_mut().copy_from_slice(data);
    buf.unmap();
    buf
}

fn upload_solid_tex(
    device: &wgpu::Device,
    queue: &wgpu::Queue,
    rgba: [u8; 4],
    srgb: bool,
    label: &str,
) -> GpuTexture {
    let fmt = if srgb {
        wgpu::TextureFormat::Rgba8UnormSrgb
    } else {
        wgpu::TextureFormat::Rgba8Unorm
    };
    let tex = device.create_texture(&wgpu::TextureDescriptor {
        label: Some(label),
        size: wgpu::Extent3d {
            width: 1,
            height: 1,
            depth_or_array_layers: 1,
        },
        mip_level_count: 1,
        sample_count: 1,
        dimension: wgpu::TextureDimension::D2,
        format: fmt,
        usage: wgpu::TextureUsages::TEXTURE_BINDING | wgpu::TextureUsages::COPY_DST,
        view_formats: &[],
    });
    queue.write_texture(
        wgpu::ImageCopyTexture {
            texture: &tex,
            mip_level: 0,
            origin: wgpu::Origin3d::ZERO,
            aspect: wgpu::TextureAspect::All,
        },
        &rgba,
        wgpu::ImageDataLayout {
            offset: 0,
            bytes_per_row: Some(4),
            rows_per_image: Some(1),
        },
        wgpu::Extent3d {
            width: 1,
            height: 1,
            depth_or_array_layers: 1,
        },
    );
    let view = tex.create_view(&wgpu::TextureViewDescriptor::default());
    GpuTexture { _tex: tex, view }
}

fn upload_scene_texture(
    device: &wgpu::Device,
    queue: &wgpu::Queue,
    t: &SceneTexture,
) -> GpuTexture {
    let fmt = if t.srgb {
        wgpu::TextureFormat::Rgba8UnormSrgb
    } else {
        wgpu::TextureFormat::Rgba8Unorm
    };
    let w = t.width.max(1);
    let h = t.height.max(1);
    let tex = device.create_texture(&wgpu::TextureDescriptor {
        label: Some("ggu_m3d_scene_tex"),
        size: wgpu::Extent3d {
            width: w,
            height: h,
            depth_or_array_layers: 1,
        },
        mip_level_count: 1,
        sample_count: 1,
        dimension: wgpu::TextureDimension::D2,
        format: fmt,
        usage: wgpu::TextureUsages::TEXTURE_BINDING | wgpu::TextureUsages::COPY_DST,
        view_formats: &[],
    });
    let expected = (w as usize) * (h as usize) * 4;
    if t.rgba.len() >= expected {
        queue.write_texture(
            wgpu::ImageCopyTexture {
                texture: &tex,
                mip_level: 0,
                origin: wgpu::Origin3d::ZERO,
                aspect: wgpu::TextureAspect::All,
            },
            &t.rgba[..expected],
            wgpu::ImageDataLayout {
                offset: 0,
                bytes_per_row: Some(w * 4),
                rows_per_image: Some(h),
            },
            wgpu::Extent3d {
                width: w,
                height: h,
                depth_or_array_layers: 1,
            },
        );
    }
    let view = tex.create_view(&wgpu::TextureViewDescriptor::default());
    GpuTexture { _tex: tex, view }
}

fn build_wireframe_lines(verts: &[Vertex3D], indices: &[u32]) -> Vec<LineVertex> {
    let color = [0.10, 0.10, 0.14, 0.72];
    let tri_count = if indices.is_empty() {
        verts.len() / 3
    } else {
        indices.len() / 3
    };
    // Cap edge count smoothly on ultra-dense meshes so DX12/Vulkan stays responsive
    let step = (tri_count / 60_000).max(1);
    let mut out = Vec::with_capacity((tri_count / step).min(60_000) * 6);
    for t in (0..tri_count).step_by(step) {
        let (i0, i1, i2) = if indices.is_empty() {
            (t * 3, t * 3 + 1, t * 3 + 2)
        } else {
            (
                indices[t * 3] as usize,
                indices[t * 3 + 1] as usize,
                indices[t * 3 + 2] as usize,
            )
        };
        if i0 >= verts.len() || i1 >= verts.len() || i2 >= verts.len() {
            continue;
        }
        let (p0, p1, p2) = (verts[i0].position, verts[i1].position, verts[i2].position);
        out.extend_from_slice(&[
            LineVertex { position: p0, color },
            LineVertex { position: p1, color },
            LineVertex { position: p1, color },
            LineVertex { position: p2, color },
            LineVertex { position: p2, color },
            LineVertex { position: p0, color },
        ]);
    }
    out
}

fn upload_ibl_texture(
    device: &wgpu::Device,
    queue: &wgpu::Queue,
    ibl: &IblEnvironment,
) -> GpuTexture {
    let base_w = ibl.mip_width.max(1);
    let base_h = ibl.mip_height.max(1);
    let mip_count = (ibl.mips_rgba8.len() as u32).clamp(1, IBL_MIP_COUNT);
    let tex = device.create_texture(&wgpu::TextureDescriptor {
        label: Some("ggu_m3d_ibl_tex"),
        size: wgpu::Extent3d {
            width: base_w,
            height: base_h,
            depth_or_array_layers: 1,
        },
        mip_level_count: mip_count,
        sample_count: 1,
        dimension: wgpu::TextureDimension::D2,
        format: wgpu::TextureFormat::Rgba8Unorm,
        usage: wgpu::TextureUsages::TEXTURE_BINDING | wgpu::TextureUsages::COPY_DST,
        view_formats: &[],
    });

    for (level, bytes) in ibl.mips_rgba8.iter().take(mip_count as usize).enumerate() {
        let lw = (base_w >> level).max(1);
        let lh = (base_h >> level).max(1);
        let expected = (lw as usize) * (lh as usize) * 4;
        if bytes.len() < expected {
            continue;
        }
        queue.write_texture(
            wgpu::ImageCopyTexture {
                texture: &tex,
                mip_level: level as u32,
                origin: wgpu::Origin3d::ZERO,
                aspect: wgpu::TextureAspect::All,
            },
            &bytes[..expected],
            wgpu::ImageDataLayout {
                offset: 0,
                bytes_per_row: Some(lw * 4),
                rows_per_image: Some(lh),
            },
            wgpu::Extent3d {
                width: lw,
                height: lh,
                depth_or_array_layers: 1,
            },
        );
    }

    let view = tex.create_view(&wgpu::TextureViewDescriptor::default());
    GpuTexture { _tex: tex, view }
}

fn push_ruler_lines(
    out: &mut Vec<LineVertex>,
    points: &[[f32; 3]],
    scene_radius: f32,
    accent: [f32; 4],
) {
    let r = (scene_radius * 0.025).max(0.015);
    // Segments P1 -> P2 and P2 -> P3
    for pair in points.windows(2) {
        out.push(LineVertex {
            position: pair[0],
            color: accent,
        });
        out.push(LineVertex {
            position: pair[1],
            color: accent,
        });
    }
    // 3D diamond (octahedron) marker at each pinned point
    for &p in points {
        let px_p = [p[0] + r, p[1], p[2]];
        let px_n = [p[0] - r, p[1], p[2]];
        let py_p = [p[0], p[1] + r, p[2]];
        let py_n = [p[0], p[1] - r, p[2]];
        let pz_p = [p[0], p[1], p[2] + r];
        let pz_n = [p[0], p[1], p[2] - r];
        let edges = [
            (py_p, px_p), (py_p, px_n), (py_p, pz_p), (py_p, pz_n),
            (py_n, px_p), (py_n, px_n), (py_n, pz_p), (py_n, pz_n),
            (px_p, pz_p), (pz_p, px_n), (px_n, pz_n), (pz_n, px_p),
        ];
        for (a, b) in edges {
            out.push(LineVertex {
                position: a,
                color: accent,
            });
            out.push(LineVertex {
                position: b,
                color: accent,
            });
        }
    }
}

fn push_bbox_lines(out: &mut Vec<LineVertex>, b: SceneBounds, root_m: Mat4f, color: [f32; 4]) {
    let (mn, mx) = (b.min, b.max);
    let corners = [
        mat4_transform_point(root_m, [mn[0], mn[1], mn[2]]),
        mat4_transform_point(root_m, [mx[0], mn[1], mn[2]]),
        mat4_transform_point(root_m, [mx[0], mx[1], mn[2]]),
        mat4_transform_point(root_m, [mn[0], mx[1], mn[2]]),
        mat4_transform_point(root_m, [mn[0], mn[1], mx[2]]),
        mat4_transform_point(root_m, [mx[0], mn[1], mx[2]]),
        mat4_transform_point(root_m, [mx[0], mx[1], mx[2]]),
        mat4_transform_point(root_m, [mn[0], mx[1], mx[2]]),
    ];
    let edges: [(usize, usize); 12] = [
        (0, 1), (1, 2), (2, 3), (3, 0),
        (4, 5), (5, 6), (6, 7), (7, 4),
        (0, 4), (1, 5), (2, 6), (3, 7),
    ];
    for (a, b_i) in edges {
        out.push(LineVertex { position: corners[a], color });
        out.push(LineVertex { position: corners[b_i], color });
    }
}

// =========================================================================
// Parameterized 360° Turntable Video Export (raw RGBA -> ffmpeg stdin pipe)
// =========================================================================

/// Progress/completion event emitted by background turntable export thread.
#[derive(Debug, Clone)]
pub enum TurntableEvent {
    Progress { done: u32, total: u32 },
    Done { path: std::path::PathBuf },
    Failed { error: String },
}

/// Configuration for headless 360° turntable export (`1280x720`, `30 fps`, `120` frames default).
#[derive(Debug, Clone)]
pub struct TurntableExportConfig {
    pub width: u32,
    pub height: u32,
    pub fps: u32,
    pub frames: u32,
    pub format: TurntableExportFormat,
    pub output_path: std::path::PathBuf,
    pub ffmpeg_path: std::path::PathBuf,
    pub scene: Arc<Scene3D>,
    pub state: Model3DTabState,
    pub studio: Model3DStudioState,
    pub ibl_id: u64,
    pub ibl: Arc<IblEnvironment>,
    pub theme: ViewerTheme,
}

fn readback_offscreen_rgba(
    device: &wgpu::Device,
    queue: &wgpu::Queue,
    targets: &OffscreenTargets,
    staging: &wgpu::Buffer,
    padded: u32,
    out_rgba: &mut Vec<u8>,
) -> bool {
    let width = targets.width;
    let height = targets.height;
    let unpadded = width * 4;
    let mut enc = device.create_command_encoder(&wgpu::CommandEncoderDescriptor {
        label: Some("ggu_m3d_turntable_copy"),
    });
    enc.copy_texture_to_buffer(
        wgpu::ImageCopyTexture {
            texture: &targets._resolved_tex,
            mip_level: 0,
            origin: wgpu::Origin3d::ZERO,
            aspect: wgpu::TextureAspect::All,
        },
        wgpu::ImageCopyBuffer {
            buffer: staging,
            layout: wgpu::ImageDataLayout {
                offset: 0,
                bytes_per_row: Some(padded),
                rows_per_image: Some(height),
            },
        },
        wgpu::Extent3d {
            width,
            height,
            depth_or_array_layers: 1,
        },
    );
    queue.submit(std::iter::once(enc.finish()));

    let slice = staging.slice(..);
    let (tx, rx) = std::sync::mpsc::channel();
    slice.map_async(wgpu::MapMode::Read, move |res| {
        let _ = tx.send(res);
    });
    device.poll(wgpu::Maintain::Wait);
    if rx.recv().ok().and_then(|r| r.ok()).is_none() {
        return false;
    }
    let data = slice.get_mapped_range();
    let is_bgra = matches!(
        targets.format,
        wgpu::TextureFormat::Bgra8Unorm | wgpu::TextureFormat::Bgra8UnormSrgb
    );
    out_rgba.clear();
    out_rgba.reserve((width * height * 4) as usize);
    for y in 0..height {
        let row_start = (y * padded) as usize;
        let row_end = row_start + (unpadded as usize);
        if is_bgra {
            for px in data[row_start..row_end].as_chunks::<4>().0 {
                out_rgba.extend_from_slice(&[px[2], px[1], px[0], px[3]]);
            }
        } else {
            out_rgba.extend_from_slice(&data[row_start..row_end]);
        }
    }
    drop(data);
    staging.unmap();
    true
}

/// Spawn a non-blocking background thread rendering `cfg.frames` 360° turntable frames directly
/// into `ffmpeg.exe` stdin with zero temporary image files.
pub fn spawn_turntable_export(
    cfg: TurntableExportConfig,
    tx: std::sync::mpsc::Sender<TurntableEvent>,
) {
    std::thread::spawn(move || {
        if let Err(err) = run_turntable_export(&cfg, &tx) {
            let _ = tx.send(TurntableEvent::Failed { error: err });
        }
    });
}

fn block_on_wgpu<F: std::future::Future>(fut: F) -> F::Output {
    use std::task::{Context, Poll, RawWaker, RawWakerVTable, Waker};
    fn noop(_: *const ()) {}
    fn clone(p: *const ()) -> RawWaker {
        RawWaker::new(p, &VTABLE)
    }
    static VTABLE: RawWakerVTable = RawWakerVTable::new(clone, noop, noop, noop);
    let waker = unsafe { Waker::from_raw(RawWaker::new(std::ptr::null(), &VTABLE)) };
    let mut cx = Context::from_waker(&waker);
    let mut fut = std::pin::pin!(fut);
    loop {
        match fut.as_mut().poll(&mut cx) {
            Poll::Ready(val) => return val,
            Poll::Pending => std::thread::yield_now(),
        }
    }
}

fn run_turntable_export(
    cfg: &TurntableExportConfig,
    tx: &std::sync::mpsc::Sender<TurntableEvent>,
) -> Result<(), String> {
    use std::io::Write;
    use std::process::{Command, Stdio};

    let width = cfg.width.max(64) & !1;
    let height = cfg.height.max(64) & !1;
    let fps = cfg.fps.clamp(1, 60);
    let frames = cfg.frames.max(1);

    let instance = wgpu::Instance::new(wgpu::InstanceDescriptor {
        backends: wgpu::Backends::all(),
        ..Default::default()
    });
    let adapter = block_on_wgpu(instance.request_adapter(&wgpu::RequestAdapterOptions {
        power_preference: wgpu::PowerPreference::HighPerformance,
        compatible_surface: None,
        force_fallback_adapter: false,
    }))
    .ok_or_else(|| "No GPU adapter available for turntable export".to_string())?;
    let (device, queue) = block_on_wgpu(adapter.request_device(
        &wgpu::DeviceDescriptor {
            label: Some("ggu_m3d_turntable_dev"),
            required_features: wgpu::Features::empty(),
            required_limits: wgpu::Limits::downlevel_defaults().using_resolution(adapter.limits()),
        },
        None,
    ))
    .map_err(|e| format!("Failed to open GPU device: {e}"))?;

    let mut renderer = Model3DRenderer::new(&device, &queue, wgpu::TextureFormat::Rgba8UnormSrgb);
    let unpadded = width * 4;
    let align = wgpu::COPY_BYTES_PER_ROW_ALIGNMENT;
    let padded = unpadded.div_ceil(align) * align;
    let staging = device.create_buffer(&wgpu::BufferDescriptor {
        label: Some("ggu_m3d_turntable_staging"),
        size: (padded as u64) * (height as u64),
        usage: wgpu::BufferUsages::MAP_READ | wgpu::BufferUsages::COPY_DST,
        mapped_at_creation: false,
    });

    let mut cmd = Command::new(&cfg.ffmpeg_path);
    cmd.arg("-y")
        .arg("-f")
        .arg("rawvideo")
        .arg("-pix_fmt")
        .arg("rgba")
        .arg("-s")
        .arg(format!("{width}x{height}"))
        .arg("-r")
        .arg(fps.to_string())
        .arg("-i")
        .arg("pipe:0");
    match cfg.format {
        TurntableExportFormat::Mp4 => {
            cmd.args([
                "-c:v",
                "libx264",
                "-preset",
                "medium",
                "-crf",
                "18",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
            ]);
        }
        TurntableExportFormat::Gif => {
            cmd.args([
                "-vf",
                "split[s0][s1];[s0]palettegen=max_colors=256:stats_mode=diff[p];[s1][p]paletteuse=dither=bayer:bayer_scale=3",
                "-loop",
                "0",
            ]);
        }
    }
    cmd.arg(&cfg.output_path)
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::piped());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
    }

    let mut child = cmd
        .spawn()
        .map_err(|e| format!("Failed to spawn ffmpeg: {e}"))?;
    let mut stdin = child
        .stdin
        .take()
        .ok_or_else(|| "Failed to open ffmpeg stdin pipe".to_string())?;

    let base_yaw = cfg.state.cam_yaw;
    let mut rgba = Vec::with_capacity((width * height * 4) as usize);
    let dummy_slot: SnapshotSlot = Arc::new(Mutex::new(None));

    for i in 0..frames {
        let mut frame_state = cfg.state.clone();
        frame_state.cam_yaw = base_yaw + (i as f32 / frames as f32) * std::f32::consts::TAU;
        let prim = Model3DPrimitive {
            tab_id: TabId(u64::MAX - 1),
            scene_generation: 1,
            scene: Arc::clone(&cfg.scene),
            state: frame_state,
            hidden_primitives: cfg.state.hidden_primitives.clone(),
            morph_revision: 0,
            live_tab_ids: vec![TabId(u64::MAX - 1)],
            theme: cfg.theme,
            studio: cfg.studio.clone(),
            ibl_id: cfg.ibl_id,
            ibl: Arc::clone(&cfg.ibl),
            snapshot_request_id: 0,
            snapshot_slot: Arc::clone(&dummy_slot),
        };
        renderer.render_offscreen(&device, &queue, &prim, width, height, false);
        let Some(targets) = renderer.targets.as_ref() else {
            return Err("Offscreen target missing".to_string());
        };
        if !readback_offscreen_rgba(
            &device,
            &queue,
            targets,
            &staging,
            padded,
            &mut rgba,
        ) {
            return Err("GPU frame readback failed".to_string());
        }
        if let Err(e) = stdin.write_all(&rgba) {
            drop(stdin);
            let output = child.wait_with_output().ok();
            let detail = output
                .map(|o| String::from_utf8_lossy(&o.stderr).trim().to_string())
                .unwrap_or_default();
            return Err(format!("ffmpeg pipe write failed: {e} {detail}"));
        }
        let _ = tx.send(TurntableEvent::Progress {
            done: i + 1,
            total: frames,
        });
    }
    drop(stdin);
    let out = child
        .wait_with_output()
        .map_err(|e| format!("ffmpeg wait failed: {e}"))?;
    if !out.status.success() {
        let stderr = String::from_utf8_lossy(&out.stderr);
        let tail = stderr.lines().rev().take(3).collect::<Vec<_>>().join(" ");
        return Err(format!("ffmpeg exited with error: {tail}"));
    }
    let _ = tx.send(TurntableEvent::Done {
        path: cfg.output_path.clone(),
    });
    Ok(())
}

// =========================================================================
// `iced::widget::shader::Primitive` & `Program`
// =========================================================================

#[derive(Debug)]
pub struct Model3DPrimitive {
    pub tab_id: TabId,
    pub scene_generation: u64,
    pub scene: Arc<Scene3D>,
    pub state: Model3DTabState,
    pub hidden_primitives: HashSet<usize>,
    pub morph_revision: u64,
    pub live_tab_ids: Vec<TabId>,
    pub theme: ViewerTheme,
    pub studio: Model3DStudioState,
    pub ibl_id: u64,
    pub ibl: Arc<IblEnvironment>,
    pub snapshot_request_id: u64,
    pub snapshot_slot: SnapshotSlot,
}

impl shader::Primitive for Model3DPrimitive {
    fn prepare(
        &self,
        device: &wgpu::Device,
        queue: &wgpu::Queue,
        format: wgpu::TextureFormat,
        storage: &mut shader::Storage,
        bounds: &Rectangle,
        viewport: &Viewport,
    ) {
        if !bounds.width.is_finite()
            || !bounds.height.is_finite()
            || bounds.width <= 0.5
            || bounds.height <= 0.5
        {
            return;
        }
        let scale = (viewport.scale_factor() as f32).max(0.25);
        let phys_w = (bounds.width * scale).round().max(1.0) as u32;
        let phys_h = (bounds.height * scale).round().max(1.0) as u32;
        if phys_w == 0 || phys_h == 0 {
            return;
        }

        if !storage.has::<Model3DRenderer>() {
            storage.store(Model3DRenderer::new(device, queue, format));
        }
        let Some(renderer) = storage.get_mut::<Model3DRenderer>() else {
            return;
        };
        if renderer.target_format != format {
            *renderer = Model3DRenderer::new(device, queue, format);
        }

        if self.snapshot_request_id > renderer.last_snapshot_id {
            renderer.last_snapshot_id = self.snapshot_request_id;
            renderer.capture_transparent_snapshot(device, queue, self, phys_w, phys_h);
        }
        renderer.render_offscreen(device, queue, self, phys_w, phys_h, false);
    }

    fn render(
        &self,
        encoder: &mut wgpu::CommandEncoder,
        storage: &shader::Storage,
        target: &wgpu::TextureView,
        clip_bounds: &Rectangle<u32>,
    ) {
        let Some(renderer) = storage.get::<Model3DRenderer>() else {
            return;
        };
        let Some(targets) = renderer.targets.as_ref() else {
            return;
        };
        if clip_bounds.width == 0 || clip_bounds.height == 0 {
            return;
        }
        let mut rpass = encoder.begin_render_pass(&wgpu::RenderPassDescriptor {
            label: Some("ggu_m3d_blit_pass"),
            color_attachments: &[Some(wgpu::RenderPassColorAttachment {
                view: target,
                resolve_target: None,
                ops: wgpu::Operations {
                    load: wgpu::LoadOp::Load,
                    store: wgpu::StoreOp::Store,
                },
            })],
            depth_stencil_attachment: None,
            timestamp_writes: None,
            occlusion_query_set: None,
        });
        rpass.set_viewport(
            clip_bounds.x as f32,
            clip_bounds.y as f32,
            clip_bounds.width as f32,
            clip_bounds.height as f32,
            0.0,
            1.0,
        );
        rpass.set_scissor_rect(
            clip_bounds.x,
            clip_bounds.y,
            clip_bounds.width,
            clip_bounds.height,
        );
        rpass.set_pipeline(&renderer.blit_pipeline);
        rpass.set_bind_group(0, &targets.blit_bind_group, &[]);
        rpass.draw(0..3, 0..1);
    }
}

#[derive(Default)]
pub struct OrbitDragState {
    dragging_orbit: bool,
    dragging_pan: bool,
    press_pos: Option<Point>,
    last_cursor: Option<Point>,
    shift_down: bool,
}

pub struct Model3DProgram {
    pub tab_id: TabId,
    pub scene_generation: u64,
    pub scene: Arc<Scene3D>,
    pub state: Model3DTabState,
    pub studio: Model3DStudioState,
    pub ibl_id: u64,
    pub ibl: Arc<IblEnvironment>,
    pub morph_revision: u64,
    pub live_tab_ids: Vec<TabId>,
    pub theme: ViewerTheme,
    pub snapshot_request_id: u64,
    pub snapshot_slot: SnapshotSlot,
}

impl shader::Program<Message> for Model3DProgram {
    type State = OrbitDragState;
    type Primitive = Model3DPrimitive;

    fn update(
        &self,
        state: &mut Self::State,
        event: shader::Event,
        bounds: Rectangle,
        cursor: mouse::Cursor,
        _shell: &mut Shell<'_, Message>,
    ) -> (event::Status, Option<Message>) {
        match event {
            shader::Event::Keyboard(iced::keyboard::Event::ModifiersChanged(mods)) => {
                state.shift_down = mods.shift();
            }
            shader::Event::Mouse(mouse::Event::ButtonPressed(btn)) => {
                if let Some(pos) = cursor.position_in(bounds) {
                    state.last_cursor = Some(pos);
                    state.press_pos = Some(pos);
                    match btn {
                        mouse::Button::Left if state.shift_down => {
                            state.dragging_pan = true;
                            return (event::Status::Captured, None);
                        }
                        mouse::Button::Left => {
                            state.dragging_orbit = true;
                            return (event::Status::Captured, None);
                        }
                        mouse::Button::Right | mouse::Button::Middle => {
                            state.dragging_pan = true;
                            return (event::Status::Captured, None);
                        }
                        _ => {}
                    }
                }
            }
            shader::Event::Mouse(mouse::Event::ButtonReleased(btn)) => match btn {
                mouse::Button::Left => {
                    let click_msg = if self.studio.measure_mode {
                        if let (Some(start), Some(end)) =
                            (state.press_pos, cursor.position_in(bounds))
                        {
                            let dist = ((end.x - start.x).powi(2) + (end.y - start.y).powi(2)).sqrt();
                            if dist < 4.5 && bounds.width > 1.0 && bounds.height > 1.0 {
                                Some(Message::Model3DMeasureClick {
                                    norm_x: (end.x / bounds.width).clamp(0.0, 1.0),
                                    norm_y: (end.y / bounds.height).clamp(0.0, 1.0),
                                    aspect: bounds.width / bounds.height.max(1.0),
                                })
                            } else {
                                None
                            }
                        } else {
                            None
                        }
                    } else {
                        None
                    };
                    state.dragging_orbit = false;
                    state.dragging_pan = false;
                    state.last_cursor = None;
                    state.press_pos = None;
                    if let Some(m) = click_msg {
                        return (event::Status::Captured, Some(m));
                    }
                }
                mouse::Button::Right | mouse::Button::Middle => {
                    state.dragging_pan = false;
                    state.last_cursor = None;
                    state.press_pos = None;
                }
                _ => {}
            },
            shader::Event::Mouse(mouse::Event::CursorMoved { .. }) => {
                if (state.dragging_orbit || state.dragging_pan) && state.last_cursor.is_some() {
                    if let Some(pos) = cursor.position_in(bounds).or_else(|| cursor.position().map(|p| Point::new(p.x - bounds.x, p.y - bounds.y))) {
                        let prev = state.last_cursor.replace(pos).unwrap_or(pos);
                        let dx = pos.x - prev.x;
                        let dy = pos.y - prev.y;
                        if dx.abs() > 0.01 || dy.abs() > 0.01 {
                            if state.dragging_pan {
                                return (
                                    event::Status::Captured,
                                    Some(Message::Model3DCameraPan { dx, dy }),
                                );
                            }
                            return (
                                event::Status::Captured,
                                Some(Message::Model3DCameraOrbit {
                                    dyaw: -dx * 0.0085,
                                    dpitch: dy * 0.0085,
                                }),
                            );
                        }
                    }
                }
            }
            shader::Event::Mouse(mouse::Event::WheelScrolled { delta })
                if cursor.is_over(bounds) =>
            {
                let dy = match delta {
                    mouse::ScrollDelta::Lines { y, .. } => y,
                    mouse::ScrollDelta::Pixels { y, .. } => y / 40.0,
                };
                if dy.abs() > 0.001 {
                    return (
                        event::Status::Captured,
                        Some(Message::Model3DCameraDolly(dy)),
                    );
                }
            }
            _ => {}
        }
        (event::Status::Ignored, None)
    }

    fn draw(
        &self,
        _state: &Self::State,
        _cursor: mouse::Cursor,
        _bounds: Rectangle,
    ) -> Self::Primitive {
        Model3DPrimitive {
            tab_id: self.tab_id,
            scene_generation: self.scene_generation,
            scene: Arc::clone(&self.scene),
            state: self.state.clone(),
            hidden_primitives: self.state.hidden_primitives.clone(),
            morph_revision: self.morph_revision,
            live_tab_ids: self.live_tab_ids.clone(),
            theme: self.theme,
            studio: self.studio.clone(),
            ibl_id: self.ibl_id,
            ibl: Arc::clone(&self.ibl),
            snapshot_request_id: self.snapshot_request_id,
            snapshot_slot: Arc::clone(&self.snapshot_slot),
        }
    }
}

pub fn view_model3d_shader<'a>(program: Model3DProgram) -> Element<'a, Message> {
    shader::Shader::new(program)
        .width(Length::Fill)
        .height(Length::Fill)
        .into()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn model3d_wgsl_parses_and_validates_cleanly() {
        let module = naga::front::wgsl::parse_str(MODEL3D_WGSL)
            .expect("model3d.wgsl failed to parse");
        let mut validator = naga::valid::Validator::new(
            naga::valid::ValidationFlags::all(),
            naga::valid::Capabilities::empty(),
        );
        validator
            .validate(&module)
            .expect("model3d.wgsl failed naga validation");

        assert_eq!(std::mem::size_of::<CameraUniforms>() % 16, 0);
        assert_eq!(std::mem::size_of::<ObjectUniforms>() % 16, 0);
        assert_eq!(std::mem::size_of::<JointUniforms>(), 16_384);
        assert_eq!(std::mem::size_of::<Vertex3D>(), 96);
    }

    #[test]
    fn orbit_camera_clamp_pan_dolly_presets_and_idle_frames() {
        let bounds = SceneBounds::default();
        let mut st = Model3DTabState::new(viewer_core::Model3DFormat::Glb);
        st.frame_bounds(&bounds);
        assert!((st.cam_distance - bounds.radius * 2.75).abs() < 1e-4);

        // Orbit pitch clamps to +-89 deg (1.54 rad)
        apply_orbit(&mut st, 1.0, 10.0);
        assert!((st.cam_pitch - 1.54).abs() < 1e-4);
        apply_orbit(&mut st, -0.5, -20.0);
        assert!((st.cam_pitch + 1.54).abs() < 1e-4);

        // Pan shifts target cleanly
        let old_target = st.cam_target;
        apply_pan(&mut st, 40.0, -25.0);
        assert_ne!(st.cam_target, old_target);

        // Dolly zooms in/out clamped relative to scene radius
        let d0 = st.cam_distance;
        apply_dolly(&mut st, 3.0, bounds.radius);
        assert!(st.cam_distance < d0);
        apply_dolly(&mut st, -500.0, bounds.radius);
        assert!(st.cam_distance <= bounds.radius * 40.0 + 0.01);

        // Presets
        apply_preset_view(&mut st, Model3DCameraPreset::Front, &bounds);
        assert_eq!((st.cam_yaw, st.cam_pitch), (0.0, 0.0));
        apply_preset_view(&mut st, Model3DCameraPreset::Right, &bounds);
        assert!((st.cam_yaw - std::f32::consts::FRAC_PI_2).abs() < 1e-4);
        apply_preset_view(&mut st, Model3DCameraPreset::Top, &bounds);
        assert!((st.cam_pitch - 1.54).abs() < 1e-4);

        // Perspective & Orthographic produce finite invertible matrices
        let (vp_p, _, _, _, _) = compute_view_proj(&st, &bounds, 16.0 / 9.0);
        let inv_p = mat4_inverse(vp_p);
        assert!(inv_p[0][0].is_finite() && inv_p[3][3].is_finite());
        st.orthographic = true;
        let (vp_o, _, _, _, _) = compute_view_proj(&st, &bounds, 16.0 / 9.0);
        assert!(vp_o[0][0].is_finite() && vp_o[3][3].is_finite());

        // Zero idle GPU drain invariant
        assert!(!should_request_anim_frames(false, true, true));
        assert!(!should_request_anim_frames(true, false, false));
        assert!(should_request_anim_frames(true, true, false));
        assert!(should_request_anim_frames(true, false, true));
    }

    #[test]
    fn skeleton_root_transform_matches_mesh_up_axis() {
        let p = [0.25f32, 1.5, -0.75];
        for axis in [UpAxis::YUp, UpAxis::ZUp] {
            let root_m = up_axis_root_matrix(axis);
            let mesh_world_m = mat4_mul(root_m, mat4_translate([0.0, 0.0, 0.0]));
            let bone_pos = mat4_transform_point(root_m, p);
            let mesh_pos = mat4_transform_point(mesh_world_m, p);
            for i in 0..3 {
                assert!((bone_pos[i] - mesh_pos[i]).abs() < 1e-6);
            }
        }
        // ZUp maps +Z to +Y and +Y to -Z (-90 deg around X)
        let zup = up_axis_root_matrix(UpAxis::ZUp);
        let mapped = mat4_transform_point(zup, [0.0, 1.0, 2.0]);
        assert!((mapped[0] - 0.0).abs() < 1e-6);
        assert!((mapped[1] - 2.0).abs() < 1e-6);
        assert!((mapped[2] + 1.0).abs() < 1e-6);
    }

    fn block_on_future<F: std::future::Future>(fut: F) -> F::Output {
        use std::task::{Context, Poll, RawWaker, RawWakerVTable, Waker};
        fn noop(_: *const ()) {}
        fn clone(p: *const ()) -> RawWaker {
            RawWaker::new(p, &VTABLE)
        }
        static VTABLE: RawWakerVTable = RawWakerVTable::new(clone, noop, noop, noop);
        let waker = unsafe { Waker::from_raw(RawWaker::new(std::ptr::null(), &VTABLE)) };
        let mut cx = Context::from_waker(&waker);
        let mut fut = std::pin::pin!(fut);
        loop {
            match fut.as_mut().poll(&mut cx) {
                Poll::Ready(val) => return val,
                Poll::Pending => std::thread::yield_now(),
            }
        }
    }

    fn build_synthetic_triangle_scene() -> Scene3D {
        use viewer_core::{MeshPrimitive, Model3DFormat, PbrMaterial, SceneNode, SkinData};
        let verts = vec![
            Vertex3D {
                position: [-0.5, 0.0, 0.0],
                normal: [0.0, 0.0, 1.0],
                tangent: [1.0, 0.0, 0.0, 1.0],
                uv0: [0.0, 0.0],
                color: [1.0, 0.5, 0.2, 1.0],
                joints: [0, 0, 0, 0],
                weights: [1.0, 0.0, 0.0, 0.0],
            },
            Vertex3D {
                position: [0.5, 0.0, 0.0],
                normal: [0.0, 0.0, 1.0],
                tangent: [1.0, 0.0, 0.0, 1.0],
                uv0: [1.0, 0.0],
                color: [0.2, 0.8, 0.5, 1.0],
                joints: [0, 0, 0, 0],
                weights: [1.0, 0.0, 0.0, 0.0],
            },
            Vertex3D {
                position: [0.0, 0.8, 0.0],
                normal: [0.0, 0.0, 1.0],
                tangent: [1.0, 0.0, 0.0, 1.0],
                uv0: [0.5, 1.0],
                color: [0.3, 0.5, 1.0, 1.0],
                joints: [0, 0, 0, 0],
                weights: [1.0, 0.0, 0.0, 0.0],
            },
        ];
        let tex = SceneTexture::from_rgba8_clamped(
            "albedo".into(),
            2,
            2,
            true,
            vec![255, 0, 0, 255, 0, 255, 0, 255, 0, 0, 255, 255, 255, 255, 255, 255],
        );
        let mat_opaque = PbrMaterial {
            name: "Opaque".into(),
            base_color_texture: Some(0),
            alpha_mode: AlphaMode::Opaque,
            ..Default::default()
        };
        let mat_mask = PbrMaterial {
            name: "Mask".into(),
            alpha_mode: AlphaMode::Mask,
            double_sided: true,
            ..Default::default()
        };
        let mat_blend = PbrMaterial {
            name: "Blend".into(),
            base_color_factor: [1.0, 1.0, 1.0, 0.5],
            alpha_mode: AlphaMode::Blend,
            ..Default::default()
        };
        let prim_a = MeshPrimitive {
            name: "OpaqueTri".into(),
            node_index: 0,
            material_index: Some(0),
            topology: PrimitiveTopologyMode::Triangles,
            vertices: verts.clone(),
            indices: vec![0, 1, 2],
            morph_targets: Vec::new(),
            skin_index: Some(0),
            bounds: SceneBounds::default(),
        };
        let prim_b = MeshPrimitive {
            name: "MaskTri".into(),
            node_index: 0,
            material_index: Some(1),
            topology: PrimitiveTopologyMode::Triangles,
            vertices: verts.clone(),
            indices: vec![0, 1, 2],
            morph_targets: Vec::new(),
            skin_index: None,
            bounds: SceneBounds::default(),
        };
        let prim_c = MeshPrimitive {
            name: "BlendTri".into(),
            node_index: 0,
            material_index: Some(2),
            topology: PrimitiveTopologyMode::Triangles,
            vertices: verts,
            indices: vec![0, 1, 2],
            morph_targets: Vec::new(),
            skin_index: None,
            bounds: SceneBounds::default(),
        };
        let mut sc = Scene3D {
            format: Model3DFormat::Glb,
            title: "Synth".into(),
            nodes: vec![SceneNode {
                name: "Root".into(),
                mesh_primitives: vec![0, 1, 2],
                ..Default::default()
            }],
            roots: vec![0],
            primitives: vec![prim_a, prim_b, prim_c],
            materials: vec![mat_opaque, mat_mask, mat_blend],
            textures: vec![tex],
            skins: vec![SkinData {
                name: "Arm".into(),
                joints: vec![0],
                inverse_bind_matrices: vec![MAT4_IDENTITY],
            }],
            animations: Vec::new(),
            bounds: SceneBounds::default(),
            stats: Default::default(),
            warnings: Vec::new(),
        };
        sc.recompute_bounds_and_stats();
        sc
    }

    #[test]
    fn model3d_gpu_headless_smoke_all_mesh_and_point_cases() {
        let instance = wgpu::Instance::new(wgpu::InstanceDescriptor {
            backends: wgpu::Backends::all(),
            ..Default::default()
        });
        let Some(adapter) = block_on_future(instance.request_adapter(&wgpu::RequestAdapterOptions {
            power_preference: wgpu::PowerPreference::LowPower,
            compatible_surface: None,
            force_fallback_adapter: false,
        })) else {
            println!("HEADLESS_WGPU_SKIP=no adapter");
            return;
        };
        let info = adapter.get_info();
        println!("HEADLESS_WGPU_ADAPTER={} backend={:?} type={:?}", info.name, info.backend, info.device_type);

        // Request default limits (matching iced_wgpu)
        let (device, queue) = block_on_future(adapter.request_device(
            &wgpu::DeviceDescriptor {
                label: Some("m3d_smoke_device"),
                required_features: wgpu::Features::empty(),
                required_limits: wgpu::Limits::downlevel_defaults().using_resolution(adapter.limits()),
            },
            None,
        ))
        .expect("request_device");
        println!(
            "HEADLESS_WGPU_LIMITS max_uniform_buffer_binding_size={}",
            device.limits().max_uniform_buffer_binding_size
        );

        let format = wgpu::TextureFormat::Bgra8UnormSrgb;
        let mut renderer = Model3DRenderer::new(&device, &queue, format);
        let blit_target = device.create_texture(&wgpu::TextureDescriptor {
            label: Some("smoke_blit_target"),
            size: wgpu::Extent3d {
                width: 640,
                height: 480,
                depth_or_array_layers: 1,
            },
            mip_level_count: 1,
            sample_count: 1,
            dimension: wgpu::TextureDimension::D2,
            format,
            usage: wgpu::TextureUsages::RENDER_ATTACHMENT,
            view_formats: &[],
        });
        let blit_view = blit_target.create_view(&wgpu::TextureViewDescriptor::default());

        let mut cases: Vec<(String, Arc<Scene3D>)> = vec![
            ("synthetic_multi_mesh".into(), Arc::new(build_synthetic_triangle_scene())),
        ];
        let suite_dir = std::path::Path::new(r"C:\Users\insta\Downloads\ggu_viewer_model3d_test_suite");
        for file in [
            "01_pbr_animated_orbiter.glb",
            "02_textured_tower.obj",
            "03_gear_binary.stl",
            "04_pyramid_ascii.stl",
            "05_twisted_torus_mesh.ply",
            "06_galaxy_spiral_pointcloud.ply",
            "07_ascii_crystal.fbx",
            "08_print_bracket.3mf",
            "09_additive_prism.amf",
            "10_magicavoxel_robot.vox",
            "11_quake_morph_crystal.md2",
            "12_lidar_terrain.pcd",
            "13_helix_points.xyz",
            "14_blockbench_chest.bbmodel",
            "15_icosahedron_colored.off",
        ] {
            let p = suite_dir.join(file);
            if p.is_file() {
                let sniff = viewer_core::sniff_file(&p).expect("sniff");
                let fmt = sniff.model3d_format.expect("model3d format");
                let sc = viewer_core::load_model3d_file(&p, fmt).expect("load scene");
                cases.push((file.to_string(), Arc::new(sc)));
            }
        }

        let default_ibl = Arc::new(viewer_core::build_procedural_ibl(
            viewer_core::StudioLightPreset::StudioSoftbox,
        ));
        let mut errors = Vec::new();
        for (idx, (label, scene)) in cases.iter().enumerate() {
            let mut st = Model3DTabState::new(scene.format);
            st.frame_bounds(&scene.bounds);
            st.wireframe = true;
            st.show_bbox = true;
            st.show_skeleton = !scene.skins.is_empty();
            let tab_id = TabId(100 + idx as u64);
            let prim = Model3DPrimitive {
                tab_id,
                scene_generation: 1,
                scene: Arc::clone(scene),
                state: st,
                hidden_primitives: HashSet::new(),
                morph_revision: 0,
                live_tab_ids: vec![tab_id],
                theme: ViewerTheme::soft_rose_dark(),
                studio: Model3DStudioState::default(),
                ibl_id: 1,
                ibl: Arc::clone(&default_ibl),
                snapshot_request_id: 0,
                snapshot_slot: Arc::new(Mutex::new(None)),
            };

            device.push_error_scope(wgpu::ErrorFilter::Validation);
            renderer.render_offscreen(&device, &queue, &prim, 640, 480, false);
            if let Some(targets) = renderer.targets.as_ref() {
                let mut enc = device.create_command_encoder(&wgpu::CommandEncoderDescriptor {
                    label: Some("smoke_blit"),
                });
                {
                    let mut rp = enc.begin_render_pass(&wgpu::RenderPassDescriptor {
                        label: Some("smoke_blit_pass"),
                        color_attachments: &[Some(wgpu::RenderPassColorAttachment {
                            view: &blit_view,
                            resolve_target: None,
                            ops: wgpu::Operations {
                                load: wgpu::LoadOp::Clear(wgpu::Color::BLACK),
                                store: wgpu::StoreOp::Store,
                            },
                        })],
                        depth_stencil_attachment: None,
                        timestamp_writes: None,
                        occlusion_query_set: None,
                    });
                    rp.set_pipeline(&renderer.blit_pipeline);
                    rp.set_bind_group(0, &targets.blit_bind_group, &[]);
                    rp.draw(0..3, 0..1);
                }
                queue.submit(std::iter::once(enc.finish()));
            }
            let val_err = block_on_future(device.pop_error_scope());
            device.poll(wgpu::Maintain::Wait);
            if let Some(err) = val_err {
                println!("CASE_FAIL {label}: {err}");
                errors.push(format!("{label}: {err}"));
            } else {
                println!("CASE_OK {label} (tris={} pts={})", scene.stats.triangles, scene.stats.points);
            }
        }
        // Verify transparent snapshot readback on synthetic multi-mesh scene
        let snap_slot: SnapshotSlot = Arc::new(Mutex::new(None));
        let mut snap_st = Model3DTabState::new(viewer_core::Model3DFormat::Glb);
        snap_st.frame_bounds(&cases[0].1.bounds);
        let snap_prim = Model3DPrimitive {
            tab_id: TabId(100),
            scene_generation: 1,
            scene: Arc::clone(&cases[0].1),
            state: snap_st,
            hidden_primitives: HashSet::new(),
            morph_revision: 0,
            live_tab_ids: vec![TabId(100)],
            theme: ViewerTheme::soft_rose_dark(),
            studio: Model3DStudioState::default(),
            ibl_id: 1,
            ibl: Arc::clone(&default_ibl),
            snapshot_request_id: 1,
            snapshot_slot: Arc::clone(&snap_slot),
        };
        device.push_error_scope(wgpu::ErrorFilter::Validation);
        renderer.capture_transparent_snapshot(&device, &queue, &snap_prim, 320, 240);
        if let Some(err) = block_on_future(device.pop_error_scope()) {
            errors.push(format!("snapshot_readback: {err}"));
        }
        let snapped = snap_slot.lock().ok().and_then(|mut s| s.take());
        assert!(snapped.is_some_and(|(w, h, px)| w == 320 && h == 240 && px.len() == 320 * 240 * 4));
        println!("SNAPSHOT_READBACK_OK=320x240");

        // Phase 6B Smoke: synthetic Radiance .hdr IBL, Skybox ON/OFF, X/Y/Z Clip Planes,
        // Explode = 0.5, 3-point Ruler overlay, and turntable offscreen frame readback (320x240).
        let hdr_dir = tempfile::tempdir().expect("hdr tempdir");
        let hdr_path = hdr_dir.path().join("synth_env.hdr");
        let mut hdr_bytes = b"#?RADIANCE\nFORMAT=32-bit_rle_rgbe\n\n-Y 4 +X 8\n".to_vec();
        for _ in 0..(4 * 8) {
            // Uncompressed RGBE warm bright pixel
            hdr_bytes.extend_from_slice(&[200, 170, 130, 130]);
        }
        std::fs::write(&hdr_path, &hdr_bytes).expect("write synth hdr");
        let hdri_ibl = Arc::new(
            viewer_core::build_ibl_from_hdri_path(&hdr_path).expect("build_ibl_from_hdri_path"),
        );

        let feature_cases = [
            ("ibl_proc_skybox_on", &default_ibl, 10u64, true, Model3DClipAxis::Off, 0.0f32, 0usize),
            ("ibl_hdri_skybox_off", &hdri_ibl, 11u64, false, Model3DClipAxis::Off, 0.0, 0),
            ("clip_x_pass1_pass2", &default_ibl, 10u64, false, Model3DClipAxis::X, 0.0, 0),
            ("clip_y_pass1_pass2", &default_ibl, 10u64, false, Model3DClipAxis::Y, 0.0, 0),
            ("clip_z_pass1_pass2", &default_ibl, 10u64, true, Model3DClipAxis::Z, 0.0, 0),
            ("explode_and_ruler3", &hdri_ibl, 11u64, true, Model3DClipAxis::X, 0.5, 3),
        ];
        for (lbl, ibl_arc, ibl_id, skybox, clip_axis, explode, pts) in feature_cases {
            let mut st = Model3DTabState::new(viewer_core::Model3DFormat::Glb);
            st.frame_bounds(&cases[0].1.bounds);
            st.wireframe = true;
            let studio = Model3DStudioState {
                show_skybox: skybox,
                clip_axis,
                clip_offset: 0.0,
                explode_factor: explode,
                measure_mode: pts > 0,
                measure_points: if pts == 3 {
                    vec![[-0.3, 0.1, 0.0], [0.0, 0.5, 0.0], [0.3, 0.1, 0.0]]
                } else {
                    Vec::new()
                },
                ..Default::default()
            };
            let p = Model3DPrimitive {
                tab_id: TabId(100),
                scene_generation: 1,
                scene: Arc::clone(&cases[0].1),
                state: st,
                hidden_primitives: HashSet::new(),
                morph_revision: 0,
                live_tab_ids: vec![TabId(100)],
                theme: ViewerTheme::soft_rose_dark(),
                studio,
                ibl_id,
                ibl: Arc::clone(ibl_arc),
                snapshot_request_id: 0,
                snapshot_slot: Arc::new(Mutex::new(None)),
            };
            device.push_error_scope(wgpu::ErrorFilter::Validation);
            renderer.render_offscreen(&device, &queue, &p, 320, 240, false);
            if let Some(err) = block_on_future(device.pop_error_scope()) {
                errors.push(format!("{lbl}: {err}"));
            } else {
                println!("PHASE6B_CASE_OK {lbl}");
            }
        }

        // Turntable offscreen RGBA frame readback verification (`320x240`)
        let padded = (320u32 * 4).div_ceil(wgpu::COPY_BYTES_PER_ROW_ALIGNMENT)
            * wgpu::COPY_BYTES_PER_ROW_ALIGNMENT;
        let tt_staging = device.create_buffer(&wgpu::BufferDescriptor {
            label: Some("smoke_tt_staging"),
            size: (padded as u64) * 240u64,
            usage: wgpu::BufferUsages::MAP_READ | wgpu::BufferUsages::COPY_DST,
            mapped_at_creation: false,
        });
        let mut tt_st = Model3DTabState::new(viewer_core::Model3DFormat::Glb);
        tt_st.frame_bounds(&cases[0].1.bounds);
        tt_st.cam_yaw += 0.75;
        let tt_prim = Model3DPrimitive {
            tab_id: TabId(100),
            scene_generation: 1,
            scene: Arc::clone(&cases[0].1),
            state: tt_st,
            hidden_primitives: HashSet::new(),
            morph_revision: 0,
            live_tab_ids: vec![TabId(100)],
            theme: ViewerTheme::soft_rose_dark(),
            studio: Model3DStudioState {
                show_skybox: true,
                explode_factor: 0.25,
                ..Default::default()
            },
            ibl_id: 11,
            ibl: Arc::clone(&hdri_ibl),
            snapshot_request_id: 0,
            snapshot_slot: Arc::new(Mutex::new(None)),
        };
        let mut tt_rgba = Vec::new();
        device.push_error_scope(wgpu::ErrorFilter::Validation);
        renderer.render_offscreen(&device, &queue, &tt_prim, 320, 240, false);
        let ok = renderer.targets.as_ref().is_some_and(|t| {
            readback_offscreen_rgba(&device, &queue, t, &tt_staging, padded, &mut tt_rgba)
        });
        if let Some(err) = block_on_future(device.pop_error_scope()) {
            errors.push(format!("turntable_readback: {err}"));
        }
        assert!(ok && tt_rgba.len() == 320 * 240 * 4);
        assert!(tt_rgba.iter().any(|&b| b > 0), "turntable RGBA buffer must be non-empty");
        println!("TURNTABLE_READBACK_OK=320x240 bytes={}", tt_rgba.len());

        assert!(errors.is_empty(), "wgpu validation errors:\n{}", errors.join("\n"));
    }
}
