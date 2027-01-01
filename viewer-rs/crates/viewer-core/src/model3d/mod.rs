pub mod anim;
pub mod audit;
pub mod external;
pub mod fbx_loader;
pub mod gltf_loader;
pub mod ibl;
pub mod mesh_loaders;
pub mod raycast;

use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{mpsc, Arc, Mutex};

use bytemuck::{Pod, Zeroable};
use glam::{Mat4, Quat, Vec3};
use serde::{Deserialize, Serialize};

use crate::cache::TabId;
use crate::error::{Result, ViewerError};
use crate::sniff::Model3DFormat;

pub use anim::{apply_morph_targets, evaluate_pose, EvaluatedPose};
pub use audit::{compute_mesh_audit, MeshHealthAudit};
pub use external::{
    discover_assimp_path, discover_assimp_path_in, discover_blender_path,
    discover_blender_path_in, load_gltf_via_fallback, load_via_assimp, load_via_blender,
    MAX_3D_CONVERT_CACHE_BYTES,
};
pub use gltf_loader::is_unsupported_gltf_extension_error;
pub use ibl::{
    build_ibl_from_hdri_path, build_procedural_ibl, IblEnvironment, StudioLightPreset,
    IBL_BASE_HEIGHT, IBL_BASE_WIDTH, IBL_HDR_SCALE, IBL_MIP_COUNT,
};
pub use raycast::{explode_offset_for_primitive, raycast_scene, MeasurementReadout, RaycastHit};

/// Maximum 3D model file size accepted by [`load_model3d_file`] (256 MiB).
pub const MAX_MODEL3D_FILE_BYTES: u64 = 256 * 1024 * 1024;
/// Maximum texture edge dimension before automatic downscaling via `image` crate.
pub const MAX_TEXTURE_DIM: u32 = 4096;
/// Maximum joint matrix count per skin (`MAX_JOINTS = 256`).
pub const MAX_JOINTS: usize = 256;

/// Unified GPU-ready vertex layout (`bytemuck::Pod` / `Zeroable`, `#[repr(C)]`, 96 bytes).
#[repr(C)]
#[derive(Debug, Clone, Copy, PartialEq, Pod, Zeroable, Serialize, Deserialize)]
pub struct Vertex3D {
    pub position: [f32; 3],
    pub normal: [f32; 3],
    pub tangent: [f32; 4],
    pub uv0: [f32; 2],
    pub color: [f32; 4],
    pub joints: [u32; 4],
    pub weights: [f32; 4],
}

impl Default for Vertex3D {
    fn default() -> Self {
        Self {
            position: [0.0, 0.0, 0.0],
            normal: [0.0, 1.0, 0.0],
            tangent: [1.0, 0.0, 0.0, 1.0],
            uv0: [0.0, 0.0],
            color: [1.0, 1.0, 1.0, 1.0],
            joints: [0, 0, 0, 0],
            weights: [0.0, 0.0, 0.0, 0.0],
        }
    }
}

/// Primitive draw topology mode.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum PrimitiveTopologyMode {
    #[default]
    Triangles,
    Points,
}

/// Material alpha compositing mode.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum AlphaMode {
    #[default]
    Opaque,
    Mask,
    Blend,
}

/// PBR Metallic-Roughness material parameters (with optional texture indices into `Scene3D::textures`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PbrMaterial {
    pub name: String,
    pub base_color_factor: [f32; 4],
    pub metallic_factor: f32,
    pub roughness_factor: f32,
    pub emissive_factor: [f32; 3],
    pub normal_scale: f32,
    pub occlusion_strength: f32,
    pub alpha_mode: AlphaMode,
    pub alpha_cutoff: f32,
    pub double_sided: bool,
    pub unlit: bool,
    pub base_color_texture: Option<usize>,
    pub metallic_roughness_texture: Option<usize>,
    pub normal_texture: Option<usize>,
    pub emissive_texture: Option<usize>,
    pub occlusion_texture: Option<usize>,
    pub uv_offset: [f32; 2],
    pub uv_scale: [f32; 2],
    pub uv_rotation: f32,
}

impl Default for PbrMaterial {
    fn default() -> Self {
        Self {
            name: "Default".to_string(),
            base_color_factor: [0.82, 0.82, 0.84, 1.0],
            metallic_factor: 0.0,
            roughness_factor: 0.65,
            emissive_factor: [0.0, 0.0, 0.0],
            normal_scale: 1.0,
            occlusion_strength: 1.0,
            alpha_mode: AlphaMode::Opaque,
            alpha_cutoff: 0.5,
            double_sided: false,
            unlit: false,
            base_color_texture: None,
            metallic_roughness_texture: None,
            normal_texture: None,
            emissive_texture: None,
            occlusion_texture: None,
            uv_offset: [0.0, 0.0],
            uv_scale: [1.0, 1.0],
            uv_rotation: 0.0,
        }
    }
}

/// Decoded RGBA8 texture (auto-downscaled to `<= MAX_TEXTURE_DIM` on either axis).
#[derive(Debug, Clone)]
pub struct SceneTexture {
    pub name: String,
    pub width: u32,
    pub height: u32,
    pub srgb: bool,
    pub rgba: Vec<u8>,
}

impl SceneTexture {
    /// Construct a `SceneTexture` from raw RGBA8 pixels, automatically downscaling if either
    /// dimension exceeds [`MAX_TEXTURE_DIM`].
    pub fn from_rgba8_clamped(name: String, width: u32, height: u32, srgb: bool, rgba: Vec<u8>) -> Self {
        if width <= MAX_TEXTURE_DIM && height <= MAX_TEXTURE_DIM {
            return Self {
                name,
                width,
                height,
                srgb,
                rgba,
            };
        }
        if let Some(img) = image::RgbaImage::from_raw(width, height, rgba.clone()) {
            let scale = (MAX_TEXTURE_DIM as f32 / width.max(height) as f32).min(1.0);
            let nw = ((width as f32 * scale).round() as u32).max(1);
            let nh = ((height as f32 * scale).round() as u32).max(1);
            let resized = image::imageops::resize(
                &img,
                nw,
                nh,
                image::imageops::FilterType::Triangle,
            );
            return Self {
                name,
                width: nw,
                height: nh,
                srgb,
                rgba: resized.into_raw(),
            };
        }
        Self {
            name,
            width,
            height,
            srgb,
            rgba,
        }
    }

    /// Decode an encoded image file buffer (PNG/JPEG/WebP/TGA/BMP/etc.) into a clamped `SceneTexture`.
    pub fn from_encoded_bytes(name: String, bytes: &[u8], srgb: bool) -> Result<Self> {
        let img = image::load_from_memory(bytes)
            .map_err(|e| ViewerError::DecodeError(format!("texture decode error ({name}): {e}")))?
            .to_rgba8();
        let (w, h) = img.dimensions();
        Ok(Self::from_rgba8_clamped(name, w, h, srgb, img.into_raw()))
    }
}

/// Morph target / blend shape position & normal deltas aligned with `MeshPrimitive::vertices`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct MorphTarget {
    pub name: String,
    pub position_deltas: Vec<[f32; 3]>,
    pub normal_deltas: Vec<[f32; 3]>,
}

/// Axis-aligned bounding box + bounding sphere.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct SceneBounds {
    pub min: [f32; 3],
    pub max: [f32; 3],
    pub center: [f32; 3],
    pub radius: f32,
}

impl Default for SceneBounds {
    fn default() -> Self {
        Self {
            min: [-0.5, -0.5, -0.5],
            max: [0.5, 0.5, 0.5],
            center: [0.0, 0.0, 0.0],
            radius: 0.866_025_4,
        }
    }
}

impl SceneBounds {
    pub fn from_positions(positions: impl IntoIterator<Item = [f32; 3]>) -> Self {
        let mut min = Vec3::splat(f32::INFINITY);
        let mut max = Vec3::splat(f32::NEG_INFINITY);
        let mut any = false;
        for p in positions {
            let v = Vec3::from_array(p);
            if v.is_finite() {
                min = min.min(v);
                max = max.max(v);
                any = true;
            }
        }
        if !any {
            return Self::default();
        }
        let center = (min + max) * 0.5;
        let radius = ((max - min) * 0.5).length().max(1e-4);
        Self {
            min: min.to_array(),
            max: max.to_array(),
            center: center.to_array(),
            radius,
        }
    }

    pub fn union_all(bounds: &[SceneBounds]) -> Self {
        let mut min = Vec3::splat(f32::INFINITY);
        let mut max = Vec3::splat(f32::NEG_INFINITY);
        let mut any = false;
        for b in bounds {
            let bmin = Vec3::from_array(b.min);
            let bmax = Vec3::from_array(b.max);
            if bmin.is_finite() && bmax.is_finite() {
                min = min.min(bmin);
                max = max.max(bmax);
                any = true;
            }
        }
        if !any {
            return Self::default();
        }
        let center = (min + max) * 0.5;
        let radius = ((max - min) * 0.5).length().max(1e-4);
        Self {
            min: min.to_array(),
            max: max.to_array(),
            center: center.to_array(),
            radius,
        }
    }
}

/// One drawable mesh primitive (triangles or point cloud).
#[derive(Debug, Clone)]
pub struct MeshPrimitive {
    pub name: String,
    pub node_index: usize,
    pub material_index: Option<usize>,
    pub topology: PrimitiveTopologyMode,
    pub vertices: Vec<Vertex3D>,
    pub indices: Vec<u32>,
    pub morph_targets: Vec<MorphTarget>,
    pub skin_index: Option<usize>,
    pub bounds: SceneBounds,
}

/// Scene-graph node storing TRS transform and references to child nodes / mesh primitives.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SceneNode {
    pub name: String,
    pub parent: Option<usize>,
    pub children: Vec<usize>,
    pub local_translation: [f32; 3],
    /// Unit quaternion `(x, y, z, w)`.
    pub local_rotation: [f32; 4],
    pub local_scale: [f32; 3],
    pub mesh_primitives: Vec<usize>,
    pub skin_index: Option<usize>,
}

impl Default for SceneNode {
    fn default() -> Self {
        Self {
            name: "Node".to_string(),
            parent: None,
            children: Vec::new(),
            local_translation: [0.0, 0.0, 0.0],
            local_rotation: [0.0, 0.0, 0.0, 1.0],
            local_scale: [1.0, 1.0, 1.0],
            mesh_primitives: Vec::new(),
            skin_index: None,
        }
    }
}

impl SceneNode {
    pub fn local_matrix(&self) -> Mat4 {
        let t = Vec3::from_array(self.local_translation);
        let q = Quat::from_xyzw(
            self.local_rotation[0],
            self.local_rotation[1],
            self.local_rotation[2],
            self.local_rotation[3],
        )
        .normalize();
        let s = Vec3::from_array(self.local_scale);
        Mat4::from_scale_rotation_translation(s, q, t)
    }
}

/// Skeletal skin mapping joint indices to `Scene3D::nodes` + column-major inverse bind matrices.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SkinData {
    pub name: String,
    pub joints: Vec<usize>,
    pub inverse_bind_matrices: Vec<[[f32; 4]; 4]>,
}

/// Animation keyframe interpolation mode.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum AnimationInterpolation {
    Step,
    #[default]
    Linear,
    CubicSpline,
}

/// Animated property values stored per keyframe channel.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub enum AnimationChannelTarget {
    Translation(Vec<[f32; 3]>),
    Rotation(Vec<[f32; 4]>),
    Scale(Vec<[f32; 3]>),
    Weights {
        morph_count: usize,
        values: Vec<f32>,
    },
}

/// Single keyframed animation channel targeting one scene node.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct AnimationChannel {
    pub node_index: usize,
    pub interpolation: AnimationInterpolation,
    pub timestamps: Vec<f32>,
    pub target: AnimationChannelTarget,
}

/// Named animation clip containing one or more keyframe channels.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct AnimationClip {
    pub name: String,
    pub duration_sec: f32,
    pub channels: Vec<AnimationChannel>,
}

/// Summary geometry & resource counts for the Info inspector and status bar.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct SceneStats {
    pub vertices: usize,
    pub triangles: usize,
    pub points: usize,
    pub meshes: usize,
    pub materials: usize,
    pub textures: usize,
    pub bones: usize,
    pub animations: usize,
    pub bounds: SceneBounds,
}

/// Unified loaded 3D scene IR shared across all 14 3D formats.
#[derive(Debug, Clone)]
pub struct Scene3D {
    pub format: Model3DFormat,
    pub title: String,
    pub nodes: Vec<SceneNode>,
    pub roots: Vec<usize>,
    pub primitives: Vec<MeshPrimitive>,
    pub materials: Vec<PbrMaterial>,
    pub textures: Vec<SceneTexture>,
    pub skins: Vec<SkinData>,
    pub animations: Vec<AnimationClip>,
    pub bounds: SceneBounds,
    pub stats: SceneStats,
    pub warnings: Vec<String>,
}

impl Scene3D {
    /// Recompute `bounds` (transforming primitive bounds by node world matrices) and `stats`.
    pub fn recompute_bounds_and_stats(&mut self) {
        let world = anim::compute_rest_world_transforms(self);
        let mut all_bounds = Vec::with_capacity(self.primitives.len());
        let mut total_verts = 0usize;
        let mut total_tris = 0usize;
        let mut total_pts = 0usize;

        for prim in &mut self.primitives {
            total_verts += prim.vertices.len();
            match prim.topology {
                PrimitiveTopologyMode::Triangles => {
                    let count = if prim.indices.is_empty() {
                        prim.vertices.len()
                    } else {
                        prim.indices.len()
                    };
                    total_tris += count / 3;
                }
                PrimitiveTopologyMode::Points => {
                    total_pts += prim.vertices.len();
                }
            }
            if let Some(&wmat) = world.get(prim.node_index) {
                let m = Mat4::from_cols_array_2d(&wmat);
                let mut corners = Vec::with_capacity(8);
                let b = prim.bounds;
                for &x in &[b.min[0], b.max[0]] {
                    for &y in &[b.min[1], b.max[1]] {
                        for &z in &[b.min[2], b.max[2]] {
                            corners.push(m.transform_point3(Vec3::new(x, y, z)).to_array());
                        }
                    }
                }
                all_bounds.push(SceneBounds::from_positions(corners));
            } else {
                all_bounds.push(prim.bounds);
            }
        }

        let bounds = SceneBounds::union_all(&all_bounds);
        let bones: usize = self.skins.iter().map(|s| s.joints.len()).sum();
        self.bounds = bounds;
        self.stats = SceneStats {
            vertices: total_verts,
            triangles: total_tris,
            points: total_pts,
            meshes: self.primitives.len(),
            materials: self.materials.len(),
            textures: self.textures.len(),
            bones,
            animations: self.animations.len(),
            bounds,
        };
    }
}

/// Real-time 3D viewport shading/inspection mode (`0..=8`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum ShadingMode {
    #[default]
    Pbr,
    MatCap,
    Normals,
    UvChecker,
    Albedo,
    Metallic,
    Roughness,
    Backface,
    Depth,
}

impl ShadingMode {
    pub fn as_u32(self) -> u32 {
        match self {
            Self::Pbr => 0,
            Self::MatCap => 1,
            Self::Normals => 2,
            Self::UvChecker => 3,
            Self::Albedo => 4,
            Self::Metallic => 5,
            Self::Roughness => 6,
            Self::Backface => 7,
            Self::Depth => 8,
        }
    }

    pub fn from_u32(v: u32) -> Self {
        match v {
            1 => Self::MatCap,
            2 => Self::Normals,
            3 => Self::UvChecker,
            4 => Self::Albedo,
            5 => Self::Metallic,
            6 => Self::Roughness,
            7 => Self::Backface,
            8 => Self::Depth,
            _ => Self::Pbr,
        }
    }

    pub const ALL: &'static [ShadingMode] = &[
        Self::Pbr,
        Self::MatCap,
        Self::Normals,
        Self::UvChecker,
        Self::Albedo,
        Self::Metallic,
        Self::Roughness,
        Self::Backface,
        Self::Depth,
    ];
}

/// Active tab inside the right-hand 3D Inspector drawer.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum Model3DDrawerTab {
    #[default]
    Scene,
    Materials,
    Info,
}

/// Coordinate-system up-axis convention.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum UpAxis {
    #[default]
    YUp,
    ZUp,
}

/// Per-tab 3D viewport state (boxed inside `TabMeta` so 1,000+ open tabs stay tiny).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Model3DTabState {
    pub format: Model3DFormat,
    pub shading_mode: ShadingMode,
    pub wireframe: bool,
    pub show_grid: bool,
    pub show_bbox: bool,
    pub show_skeleton: bool,
    pub orthographic: bool,
    pub up_axis: UpAxis,
    pub turntable: bool,
    pub anim_playing: bool,
    pub anim_clip: Option<usize>,
    pub anim_time: f32,
    pub anim_loop: bool,
    pub anim_speed: f32,
    pub hidden_primitives: HashSet<usize>,
    pub morph_weights: HashMap<usize, Vec<f32>>,
    pub cam_yaw: f32,
    pub cam_pitch: f32,
    pub cam_distance: f32,
    pub cam_target: [f32; 3],
    pub scene_search: String,
    pub drawer_tab: Model3DDrawerTab,
    pub point_size: f32,
}

impl Default for Model3DTabState {
    fn default() -> Self {
        Self::new(Model3DFormat::Glb)
    }
}

impl Model3DTabState {
    pub fn new(format: Model3DFormat) -> Self {
        Self {
            format,
            shading_mode: ShadingMode::Pbr,
            wireframe: false,
            show_grid: true,
            show_bbox: false,
            show_skeleton: false,
            orthographic: false,
            up_axis: UpAxis::YUp,
            turntable: false,
            anim_playing: false,
            anim_clip: None,
            anim_time: 0.0,
            anim_loop: true,
            anim_speed: 1.0,
            hidden_primitives: HashSet::new(),
            morph_weights: HashMap::new(),
            cam_yaw: 0.65,
            cam_pitch: 0.42,
            cam_distance: 3.0,
            cam_target: [0.0, 0.0, 0.0],
            scene_search: String::new(),
            drawer_tab: Model3DDrawerTab::Scene,
            point_size: 2.5,
        }
    }

    /// Frame the orbit camera neatly around `bounds`.
    pub fn frame_bounds(&mut self, bounds: &SceneBounds) {
        self.cam_target = bounds.center;
        self.cam_distance = (bounds.radius * 2.75).max(0.25);
        self.cam_yaw = 0.65;
        self.cam_pitch = 0.42;
    }

    pub fn clamp_all(&mut self) {
        self.cam_pitch = self.cam_pitch.clamp(-1.54, 1.54);
        self.cam_distance = if self.cam_distance.is_finite() {
            self.cam_distance.clamp(0.05, 100_000.0)
        } else {
            3.0
        };
        self.anim_speed = if self.anim_speed.is_finite() {
            self.anim_speed.clamp(0.1, 4.0)
        } else {
            1.0
        };
        self.point_size = if self.point_size.is_finite() {
            self.point_size.clamp(1.0, 12.0)
        } else {
            2.5
        };
    }
}

/// Active backend stage reported while loading a 3D model asynchronously.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum Model3DLoadStage {
    #[default]
    Loading,
    ConvertingBlend,
    ConvertingAssimp,
    DecompressingGltf,
}

/// Async event emitted by [`Model3DScheduler`].
#[derive(Debug)]
pub enum Model3DEvent {
    Loaded {
        tab_id: TabId,
        request_id: u64,
        result: std::result::Result<Arc<Scene3D>, ViewerError>,
    },
    AuditComputed {
        tab_id: TabId,
        request_id: u64,
        audit: MeshHealthAudit,
    },
}

/// Background worker scheduler for asynchronous 3D scene parsing with monotonic generation
/// cancellation and optional Layer B Assimp / Blender backend overrides.
pub struct Model3DScheduler {
    generation: Arc<AtomicU64>,
    assimp_path: Arc<Mutex<Option<PathBuf>>>,
    blender_path: Arc<Mutex<Option<PathBuf>>>,
    stages: Arc<Mutex<HashMap<TabId, (u64, Model3DLoadStage)>>>,
    tx: mpsc::Sender<Model3DEvent>,
    rx: mpsc::Receiver<Model3DEvent>,
}

impl Default for Model3DScheduler {
    fn default() -> Self {
        Self::new()
    }
}

impl Model3DScheduler {
    pub fn new() -> Self {
        let (tx, rx) = mpsc::channel();
        Self {
            generation: Arc::new(AtomicU64::new(0)),
            assimp_path: Arc::new(Mutex::new(None)),
            blender_path: Arc::new(Mutex::new(None)),
            stages: Arc::new(Mutex::new(HashMap::new())),
            tx,
            rx,
        }
    }

    pub fn set_assimp_path(&self, path: Option<PathBuf>) {
        if let Ok(mut guard) = self.assimp_path.lock() {
            *guard = path;
        }
    }

    pub fn set_blender_path(&self, path: Option<PathBuf>) {
        if let Ok(mut guard) = self.blender_path.lock() {
            *guard = path;
        }
    }

    /// Return the active [`Model3DLoadStage`] for `tab_id` if a current load is in flight.
    pub fn current_stage(&self, tab_id: TabId) -> Option<Model3DLoadStage> {
        let current = self.generation.load(Ordering::SeqCst);
        let guard = self.stages.lock().ok()?;
        let &(req_id, stage) = guard.get(&tab_id)?;
        (req_id == current).then_some(stage)
    }

    pub fn cancel_pending(&self) -> u64 {
        let next = self.generation.fetch_add(1, Ordering::SeqCst) + 1;
        if let Ok(mut guard) = self.stages.lock() {
            guard.clear();
        }
        next
    }

    pub fn schedule_load(
        &self,
        tab_id: TabId,
        path: std::path::PathBuf,
        format: Model3DFormat,
    ) -> u64 {
        let req_id = self.generation.fetch_add(1, Ordering::SeqCst) + 1;
        let initial_stage = if format.is_blender_backend() {
            Model3DLoadStage::ConvertingBlend
        } else if format == Model3DFormat::Wrl {
            Model3DLoadStage::Loading
        } else if format.is_assimp_backend() {
            Model3DLoadStage::ConvertingAssimp
        } else {
            Model3DLoadStage::Loading
        };
        if let Ok(mut guard) = self.stages.lock() {
            guard.insert(tab_id, (req_id, initial_stage));
        }
        let gen_ref = Arc::clone(&self.generation);
        let assimp = self.assimp_path.lock().ok().and_then(|g| g.clone());
        let blender = self.blender_path.lock().ok().and_then(|g| g.clone());
        let stages_ref = Arc::clone(&self.stages);
        let tx = self.tx.clone();
        rayon::spawn(move || {
            if gen_ref.load(Ordering::SeqCst) != req_id {
                return;
            }
            let on_stage = |stage: Model3DLoadStage| {
                if gen_ref.load(Ordering::SeqCst) == req_id {
                    if let Ok(mut guard) = stages_ref.lock() {
                        guard.insert(tab_id, (req_id, stage));
                    }
                }
            };
            let result = load_model3d_file_with_backends_and_progress(
                &path,
                format,
                assimp.as_deref(),
                blender.as_deref(),
                Some(&on_stage),
            )
            .map(Arc::new);
            if let Ok(mut guard) = stages_ref.lock() {
                if matches!(guard.get(&tab_id), Some(&(id, _)) if id == req_id) {
                    guard.remove(&tab_id);
                }
            }
            if gen_ref.load(Ordering::SeqCst) != req_id {
                return;
            }
            let ok_scene = result.as_ref().ok().cloned();
            let _ = tx.send(Model3DEvent::Loaded {
                tab_id,
                request_id: req_id,
                result,
            });
            if let Some(scene) = ok_scene {
                if gen_ref.load(Ordering::SeqCst) != req_id {
                    return;
                }
                let audit = compute_mesh_audit(&scene);
                if gen_ref.load(Ordering::SeqCst) != req_id {
                    return;
                }
                let _ = tx.send(Model3DEvent::AuditComputed {
                    tab_id,
                    request_id: req_id,
                    audit,
                });
            }
        });
        req_id
    }

    pub fn drain_events(&self) -> Vec<Model3DEvent> {
        let current = self.generation.load(Ordering::SeqCst);
        let mut out = Vec::new();
        while let Ok(ev) = self.rx.try_recv() {
            match ev {
                Model3DEvent::Loaded { request_id, .. }
                | Model3DEvent::AuditComputed { request_id, .. }
                    if request_id == current =>
                {
                    out.push(ev);
                }
                _ => {}
            }
        }
        out
    }

    pub fn recv_event(&self) -> Option<Model3DEvent> {
        self.rx.recv().ok()
    }
}

/// Unified entry point loading any supported 3D format into a [`Scene3D`] using auto-discovered
/// Layer B backends (Assimp / Blender) when needed.
pub fn load_model3d_file(path: &Path, format: Model3DFormat) -> Result<Scene3D> {
    load_model3d_file_with_backends(path, format, None, None)
}

/// Unified entry point loading any of the 33 supported 3D formats (14 native + 13 Assimp Layer B
/// and 6 Blender headless bridge) into a [`Scene3D`]. Enforces strict `WinError 32` safety (all
/// disk reads close handles immediately) and the 256 MiB file-size guard.
pub fn load_model3d_file_with_backends(
    path: &Path,
    format: Model3DFormat,
    assimp_path: Option<&Path>,
    blender_path: Option<&Path>,
) -> Result<Scene3D> {
    load_model3d_file_with_backends_and_progress(path, format, assimp_path, blender_path, None)
}

/// Variant of [`load_model3d_file_with_backends`] reporting active backend stage transitions via
/// `on_stage` (used by [`Model3DScheduler`] for live loading UI subtitles).
pub fn load_model3d_file_with_backends_and_progress(
    path: &Path,
    format: Model3DFormat,
    assimp_path: Option<&Path>,
    blender_path: Option<&Path>,
    on_stage: Option<&dyn Fn(Model3DLoadStage)>,
) -> Result<Scene3D> {
    let report = |stage: Model3DLoadStage| {
        if let Some(cb) = on_stage {
            cb(stage);
        }
    };

    let file_len = std::fs::metadata(path)?.len();
    if file_len > MAX_MODEL3D_FILE_BYTES {
        return Err(ViewerError::DecodeError(format!(
            "3D file exceeds 256 MiB limit ({file_len} bytes)"
        )));
    }
    let title = path
        .file_stem()
        .and_then(|s| s.to_str())
        .unwrap_or("Model")
        .to_string();

    if format == Model3DFormat::Wrl {
        report(Model3DLoadStage::Loading);
        let bytes = std::fs::read(path)?;
        match mesh_loaders::load_wrl(&bytes, &title) {
            Ok(mut scene) => {
                scene.recompute_bounds_and_stats();
                return Ok(scene);
            }
            Err(native_err) => {
                report(Model3DLoadStage::ConvertingAssimp);
                let mut scene = external::load_via_assimp(path, format, &title, assimp_path)
                    .map_err(|assimp_err| {
                        ViewerError::DecodeError(format!(
                            "VRML native parse failed ({native_err}); assimp fallback failed ({assimp_err})"
                        ))
                    })?;
                scene.recompute_bounds_and_stats();
                return Ok(scene);
            }
        }
    }

    if format.is_assimp_backend() {
        report(Model3DLoadStage::ConvertingAssimp);
        let mut scene = external::load_via_assimp(path, format, &title, assimp_path)?;
        scene.recompute_bounds_and_stats();
        return Ok(scene);
    }
    if format.is_blender_backend() {
        report(Model3DLoadStage::ConvertingBlend);
        let mut scene = external::load_via_blender(path, format, &title, blender_path)?;
        scene.recompute_bounds_and_stats();
        return Ok(scene);
    }

    report(Model3DLoadStage::Loading);
    let bytes = std::fs::read(path)?;
    let mut scene = match format {
        Model3DFormat::Glb | Model3DFormat::Gltf => {
            match gltf_loader::load_gltf_or_glb(&bytes, path, format, &title) {
                Ok(scene) => scene,
                Err(e) if gltf_loader::is_unsupported_gltf_extension_error(&e.to_string()) => {
                    report(Model3DLoadStage::DecompressingGltf);
                    external::load_gltf_via_fallback(
                        path,
                        format,
                        &title,
                        assimp_path,
                        blender_path,
                        &e,
                        on_stage,
                    )?
                }
                Err(e) => return Err(e),
            }
        }
        Model3DFormat::Fbx => fbx_loader::load_fbx(&bytes, path, &title)?,
        Model3DFormat::Obj => mesh_loaders::load_obj_with_backends(&bytes, path, &title, assimp_path)?,
        Model3DFormat::Stl => mesh_loaders::load_stl(&bytes, &title)?,
        Model3DFormat::Ply => mesh_loaders::load_ply(&bytes, &title)?,
        Model3DFormat::ThreeMf => mesh_loaders::load_3mf(&bytes, &title)?,
        Model3DFormat::Amf => mesh_loaders::load_amf(&bytes, &title)?,
        Model3DFormat::Vox => mesh_loaders::load_vox(&bytes, &title)?,
        Model3DFormat::Md2 => mesh_loaders::load_md2(&bytes, path, &title)?,
        Model3DFormat::Pcd => mesh_loaders::load_pcd(&bytes, &title)?,
        Model3DFormat::Xyz => mesh_loaders::load_xyz(&bytes, &title)?,
        Model3DFormat::Bbmodel => mesh_loaders::load_bbmodel(&bytes, &title)?,
        Model3DFormat::Off => mesh_loaders::load_off(&bytes, &title)?,
        other => {
            return Err(ViewerError::UnsupportedFormat(format!(
                "unhandled 3D format {other:?}"
            )));
        }
    };

    scene.recompute_bounds_and_stats();
    Ok(scene)
}

/// Compute missing vertex normals (area-weighted smooth for indexed meshes, flat face normals
/// when `smooth == false`), UV-derivative tangents with handedness `.w` (safe orthonormal fallback
/// when UVs degenerate), and default opaque white vertex colors when all colors are zero.
pub fn compute_missing_normals_and_tangents(
    vertices: &mut [Vertex3D],
    indices: &[u32],
    smooth: bool,
) {
    if vertices.is_empty() {
        return;
    }

    // Default all-zero vertex colors to opaque white `[1,1,1,1]`.
    let all_zero_color = vertices
        .iter()
        .all(|v| v.color[0] == 0.0 && v.color[1] == 0.0 && v.color[2] == 0.0 && v.color[3] == 0.0);
    if all_zero_color {
        for v in vertices.iter_mut() {
            v.color = [1.0, 1.0, 1.0, 1.0];
        }
    }

    let tri_count = if indices.is_empty() {
        vertices.len() / 3
    } else {
        indices.len() / 3
    };

    let needs_normals = vertices.iter().any(|v| Vec3::from_array(v.normal).length_squared() < 1e-8);
    if needs_normals && tri_count > 0 {
        if smooth {
            let mut accum = vec![Vec3::ZERO; vertices.len()];
            for t in 0..tri_count {
                let (i0, i1, i2) = tri_indices(indices, t);
                if i0 >= vertices.len() || i1 >= vertices.len() || i2 >= vertices.len() {
                    continue;
                }
                let p0 = Vec3::from_array(vertices[i0].position);
                let p1 = Vec3::from_array(vertices[i1].position);
                let p2 = Vec3::from_array(vertices[i2].position);
                // Area-weighted unnormalized face normal
                let fn_w = (p1 - p0).cross(p2 - p0);
                accum[i0] += fn_w;
                accum[i1] += fn_w;
                accum[i2] += fn_w;
            }
            for (v, n) in vertices.iter_mut().zip(accum) {
                let cur = Vec3::from_array(v.normal);
                if cur.length_squared() < 1e-8 {
                    v.normal = n.normalize_or(Vec3::Y).to_array();
                }
            }
        } else {
            for t in 0..tri_count {
                let (i0, i1, i2) = tri_indices(indices, t);
                if i0 >= vertices.len() || i1 >= vertices.len() || i2 >= vertices.len() {
                    continue;
                }
                let p0 = Vec3::from_array(vertices[i0].position);
                let p1 = Vec3::from_array(vertices[i1].position);
                let p2 = Vec3::from_array(vertices[i2].position);
                let fn_n = (p1 - p0).cross(p2 - p0).normalize_or(Vec3::Y).to_array();
                vertices[i0].normal = fn_n;
                vertices[i1].normal = fn_n;
                vertices[i2].normal = fn_n;
            }
        }
    }

    // Tangents from UV derivatives (with safe orthonormal fallback)
    let needs_tangents = vertices
        .iter()
        .any(|v| Vec3::new(v.tangent[0], v.tangent[1], v.tangent[2]).length_squared() < 1e-8);
    if needs_tangents {
        let mut tan_accum = vec![Vec3::ZERO; vertices.len()];
        let mut bitan_accum = vec![Vec3::ZERO; vertices.len()];
        for t in 0..tri_count {
            let (i0, i1, i2) = tri_indices(indices, t);
            if i0 >= vertices.len() || i1 >= vertices.len() || i2 >= vertices.len() {
                continue;
            }
            let p0 = Vec3::from_array(vertices[i0].position);
            let p1 = Vec3::from_array(vertices[i1].position);
            let p2 = Vec3::from_array(vertices[i2].position);
            let uv0 = vertices[i0].uv0;
            let uv1 = vertices[i1].uv0;
            let uv2 = vertices[i2].uv0;
            let e1 = p1 - p0;
            let e2 = p2 - p0;
            let du1 = uv1[0] - uv0[0];
            let dv1 = uv1[1] - uv0[1];
            let du2 = uv2[0] - uv0[0];
            let dv2 = uv2[1] - uv0[1];
            let det = du1 * dv2 - du2 * dv1;
            if det.abs() > 1e-10 {
                let r = 1.0 / det;
                let tdir = (e1 * dv2 - e2 * dv1) * r;
                let bdir = (e2 * du1 - e1 * du2) * r;
                if tdir.is_finite() && bdir.is_finite() {
                    tan_accum[i0] += tdir;
                    tan_accum[i1] += tdir;
                    tan_accum[i2] += tdir;
                    bitan_accum[i0] += bdir;
                    bitan_accum[i1] += bdir;
                    bitan_accum[i2] += bdir;
                }
            }
        }
        for i in 0..vertices.len() {
            let cur_t = Vec3::new(
                vertices[i].tangent[0],
                vertices[i].tangent[1],
                vertices[i].tangent[2],
            );
            if cur_t.length_squared() >= 1e-8 {
                continue;
            }
            let n = Vec3::from_array(vertices[i].normal).normalize_or(Vec3::Y);
            let t_raw = tan_accum[i];
            let ortho = t_raw - n * n.dot(t_raw);
            if ortho.length_squared() > 1e-8 {
                let t_norm = ortho.normalize();
                let w = if n.cross(t_norm).dot(bitan_accum[i]) < 0.0 {
                    -1.0
                } else {
                    1.0
                };
                vertices[i].tangent = [t_norm.x, t_norm.y, t_norm.z, w];
            } else {
                // Safe orthonormal tangent fallback when UVs are absent/degenerate
                let helper = if n.y.abs() < 0.99 { Vec3::Y } else { Vec3::X };
                let t_norm = helper.cross(n).normalize_or(Vec3::X);
                vertices[i].tangent = [t_norm.x, t_norm.y, t_norm.z, 1.0];
            }
        }
    }
}

#[inline]
fn tri_indices(indices: &[u32], tri: usize) -> (usize, usize, usize) {
    if indices.is_empty() {
        let base = tri * 3;
        (base, base + 1, base + 2)
    } else {
        (
            indices[tri * 3] as usize,
            indices[tri * 3 + 1] as usize,
            indices[tri * 3 + 2] as usize,
        )
    }
}

/// Build a single-node identity `SceneNode` referencing primitives `0..prim_count`.
pub(crate) fn make_single_root_node(name: &str, prim_count: usize) -> Vec<SceneNode> {
    vec![SceneNode {
        name: name.to_string(),
        parent: None,
        children: Vec::new(),
        local_translation: [0.0, 0.0, 0.0],
        local_rotation: [0.0, 0.0, 0.0, 1.0],
        local_scale: [1.0, 1.0, 1.0],
        mesh_primitives: (0..prim_count).collect(),
        skin_index: None,
    }]
}
