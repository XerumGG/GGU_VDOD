use std::collections::HashSet;

use glam::{Mat4, Vec3};
use serde::{Deserialize, Serialize};

use crate::model3d::anim::compute_rest_world_transforms;
use crate::model3d::{PrimitiveTopologyMode, Scene3D};

/// Nearest triangle raycast intersection in scene space (matching active `up_axis` & `explode_factor`).
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct RaycastHit {
    pub position: [f32; 3],
    pub normal: [f32; 3],
    pub distance: f32,
    pub mesh_index: usize,
    pub snapped: bool,
}

/// 2-point distance/delta or 3-point distance/delta/vertex-angle readout.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct MeasurementReadout {
    pub distance: f32,
    pub delta: [f32; 3],
    pub angle_deg: Option<f32>,
}

impl MeasurementReadout {
    /// Compute distance/delta for 2 points (`P1 -> P2`) or distance/delta/angle for 3 points
    /// (angle at vertex `P2` between `P1 - P2` and `P3 - P2`, in degrees `0..=180`).
    pub fn from_points(pts: &[[f32; 3]]) -> Option<Self> {
        match pts.len() {
            2 => {
                let p0 = Vec3::from_array(pts[0]);
                let p1 = Vec3::from_array(pts[1]);
                let diff = p1 - p0;
                Some(Self {
                    distance: diff.length(),
                    delta: [diff.x.abs(), diff.y.abs(), diff.z.abs()],
                    angle_deg: None,
                })
            }
            len if len >= 3 => {
                let p1 = Vec3::from_array(pts[0]);
                let p2 = Vec3::from_array(pts[1]);
                let p3 = Vec3::from_array(pts[2]);
                let seg12 = p2 - p1;
                let a = (p1 - p2).normalize_or_zero();
                let b = (p3 - p2).normalize_or_zero();
                let angle_deg = if a.length_squared() > 1e-8 && b.length_squared() > 1e-8 {
                    let cos_theta = a.dot(b).clamp(-1.0, 1.0);
                    Some(cos_theta.acos().to_degrees())
                } else {
                    Some(0.0)
                };
                Some(Self {
                    distance: seg12.length(),
                    delta: [seg12.x.abs(), seg12.y.abs(), seg12.z.abs()],
                    angle_deg,
                })
            }
            _ => None,
        }
    }
}

/// Compute radial exploded-view translation offset for a primitive center relative to the scene
/// center. Returns `[0, 0, 0]` when `explode_factor <= 0` or the primitive coincides with the
/// scene center.
pub fn explode_offset_for_primitive(
    prim_center: [f32; 3],
    scene_center: [f32; 3],
    scene_radius: f32,
    explode_factor: f32,
) -> [f32; 3] {
    if !explode_factor.is_finite() || explode_factor <= 0.0 {
        return [0.0, 0.0, 0.0];
    }
    let dir = Vec3::from_array(prim_center) - Vec3::from_array(scene_center);
    let len = dir.length();
    if len < 1e-6 {
        return [0.0, 0.0, 0.0];
    }
    ((dir / len) * explode_factor * scene_radius * 1.25).to_array()
}

/// Cast a ray against all visible triangle primitives in `scene`, accounting for optional
/// `Y-Up -> Z-Up` (`-90 deg` X root rotation) and radial `explode_factor`. Performs fast per-mesh
/// AABB slab culling, Möller-Trumbore triangle intersection, and vertex snapping within
/// `0.02 * scene.bounds.radius`.
pub fn raycast_scene(
    scene: &Scene3D,
    hidden_primitives: &HashSet<usize>,
    ray_origin: [f32; 3],
    ray_dir: [f32; 3],
    y_up_to_z_up: bool,
    explode_factor: f32,
) -> Option<RaycastHit> {
    let origin = Vec3::from_array(ray_origin);
    let dir_raw = Vec3::from_array(ray_dir);
    if !origin.is_finite() || !dir_raw.is_finite() || dir_raw.length_squared() < 1e-12 {
        return None;
    }
    let dir = dir_raw.normalize();
    let root_rot = if y_up_to_z_up {
        Mat4::from_rotation_x(-std::f32::consts::FRAC_PI_2)
    } else {
        Mat4::IDENTITY
    };
    let world_mats = compute_rest_world_transforms(scene);
    let snap_radius = (scene.bounds.radius * 0.02).max(1e-5);
    let snap_radius_sq = snap_radius * snap_radius;

    let mut best: Option<RaycastHit> = None;
    let mut best_t = f32::INFINITY;

    for (mesh_index, prim) in scene.primitives.iter().enumerate() {
        if hidden_primitives.contains(&mesh_index)
            || prim.topology != PrimitiveTopologyMode::Triangles
        {
            continue;
        }
        let node_world = world_mats
            .get(prim.node_index)
            .map(Mat4::from_cols_array_2d)
            .unwrap_or(Mat4::IDENTITY);
        let prim_world_center = node_world
            .transform_point3(Vec3::from_array(prim.bounds.center))
            .to_array();
        let explode = explode_offset_for_primitive(
            prim_world_center,
            scene.bounds.center,
            scene.bounds.radius,
            explode_factor,
        );
        let model = root_rot * Mat4::from_translation(Vec3::from_array(explode)) * node_world;

        // World-space AABB derived from the 8 corners of `prim.bounds`
        let mut aabb_min = Vec3::splat(f32::INFINITY);
        let mut aabb_max = Vec3::splat(f32::NEG_INFINITY);
        for &x in &[prim.bounds.min[0], prim.bounds.max[0]] {
            for &y in &[prim.bounds.min[1], prim.bounds.max[1]] {
                for &z in &[prim.bounds.min[2], prim.bounds.max[2]] {
                    let wp = model.transform_point3(Vec3::new(x, y, z));
                    aabb_min = aabb_min.min(wp);
                    aabb_max = aabb_max.max(wp);
                }
            }
        }
        if !ray_intersects_aabb(origin, dir, aabb_min, aabb_max, best_t) {
            continue;
        }

        let tri_count = if prim.indices.is_empty() {
            prim.vertices.len() / 3
        } else {
            prim.indices.len() / 3
        };
        for t in 0..tri_count {
            let (i0, i1, i2) = if prim.indices.is_empty() {
                (t * 3, t * 3 + 1, t * 3 + 2)
            } else {
                (
                    prim.indices[t * 3] as usize,
                    prim.indices[t * 3 + 1] as usize,
                    prim.indices[t * 3 + 2] as usize,
                )
            };
            let (Some(v0), Some(v1), Some(v2)) = (
                prim.vertices.get(i0),
                prim.vertices.get(i1),
                prim.vertices.get(i2),
            ) else {
                continue;
            };
            let p0 = model.transform_point3(Vec3::from_array(v0.position));
            let p1 = model.transform_point3(Vec3::from_array(v1.position));
            let p2 = model.transform_point3(Vec3::from_array(v2.position));

            if let Some(hit_t) = moller_trumbore(origin, dir, p0, p1, p2) {
                if hit_t > 1e-5 && hit_t < best_t {
                    best_t = hit_t;
                    let mut hit_pos = origin + dir * hit_t;
                    let mut snapped = false;
                    let mut nearest_sq = snap_radius_sq;
                    for &corner in &[p0, p1, p2] {
                        let d2 = corner.distance_squared(hit_pos);
                        if d2 <= nearest_sq {
                            nearest_sq = d2;
                            hit_pos = corner;
                            snapped = true;
                        }
                    }
                    let normal = (p1 - p0).cross(p2 - p0).normalize_or(Vec3::Y);
                    best = Some(RaycastHit {
                        position: hit_pos.to_array(),
                        normal: normal.to_array(),
                        distance: hit_t,
                        mesh_index,
                        snapped,
                    });
                }
            }
        }
    }

    best
}

#[inline]
fn ray_intersects_aabb(origin: Vec3, dir: Vec3, bmin: Vec3, bmax: Vec3, max_t: f32) -> bool {
    let mut tmin = 0.0f32;
    let mut tmax = max_t;
    for axis in 0..3 {
        let o = origin[axis];
        let d = dir[axis];
        if d.abs() < 1e-8 {
            if o < bmin[axis] || o > bmax[axis] {
                return false;
            }
        } else {
            let inv = 1.0 / d;
            let mut t0 = (bmin[axis] - o) * inv;
            let mut t1 = (bmax[axis] - o) * inv;
            if t0 > t1 {
                std::mem::swap(&mut t0, &mut t1);
            }
            tmin = tmin.max(t0);
            tmax = tmax.min(t1);
            if tmin > tmax {
                return false;
            }
        }
    }
    true
}

#[inline]
fn moller_trumbore(origin: Vec3, dir: Vec3, p0: Vec3, p1: Vec3, p2: Vec3) -> Option<f32> {
    let e1 = p1 - p0;
    let e2 = p2 - p0;
    let h = dir.cross(e2);
    let det = e1.dot(h);
    if det.abs() < 1e-8 {
        return None;
    }
    let inv_det = 1.0 / det;
    let s = origin - p0;
    let u = inv_det * s.dot(h);
    if !(0.0..=1.0).contains(&u) {
        return None;
    }
    let q = s.cross(e1);
    let v = inv_det * dir.dot(q);
    if v < 0.0 || u + v > 1.0 {
        return None;
    }
    let t = inv_det * e2.dot(q);
    (t > 1e-5).then_some(t)
}
