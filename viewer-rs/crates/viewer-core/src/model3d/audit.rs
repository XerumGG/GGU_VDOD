use std::collections::HashMap;

use glam::{Mat4, Vec3};
use serde::{Deserialize, Serialize};

use crate::model3d::anim::compute_rest_world_transforms;
use crate::model3d::{PrimitiveTopologyMode, Scene3D};

/// Grid quantization scale (`1e-5` units) so seam-duplicated vertices weld cleanly during audit.
const WELD_SCALE: f64 = 100_000.0;
const DEGENERATE_AREA_EPS: f64 = 1e-10;

/// Watertightness, manifold, degenerate-triangle, surface-area, and volume diagnostics for a
/// loaded [`Scene3D`].
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct MeshHealthAudit {
    pub open_boundary_edges: usize,
    pub non_manifold_edges: usize,
    pub is_watertight: bool,
    pub degenerate_triangles: usize,
    pub surface_area: f64,
    pub signed_volume: Option<f64>,
    pub has_uvs: bool,
    pub total_triangles: usize,
}

type GridKey = (i64, i64, i64);
type GridEdge = (GridKey, GridKey);

#[inline]
fn quantize_vertex(p: Vec3) -> GridKey {
    (
        (p.x as f64 * WELD_SCALE).round() as i64,
        (p.y as f64 * WELD_SCALE).round() as i64,
        (p.z as f64 * WELD_SCALE).round() as i64,
    )
}

#[inline]
fn canonical_edge(a: GridKey, b: GridKey) -> GridEdge {
    if a <= b {
        (a, b)
    } else {
        (b, a)
    }
}

/// Compute manifold, watertightness, degenerate-triangle, area, volume, and UV diagnostics
/// across all triangle primitives in `scene` (in rest-pose world space). `Points` primitives are
/// skipped.
pub fn compute_mesh_audit(scene: &Scene3D) -> MeshHealthAudit {
    let world_mats = compute_rest_world_transforms(scene);
    let mut edge_counts: HashMap<GridEdge, usize> = HashMap::new();
    let mut total_triangles = 0usize;
    let mut degenerate_triangles = 0usize;
    let mut surface_area = 0.0f64;
    let mut volume_accum = 0.0f64;
    let mut has_uvs = false;

    for prim in &scene.primitives {
        if prim.topology != PrimitiveTopologyMode::Triangles {
            continue;
        }
        if !has_uvs && prim.vertices.iter().any(|v| v.uv0[0] != 0.0 || v.uv0[1] != 0.0) {
            has_uvs = true;
        }
        let world = world_mats
            .get(prim.node_index)
            .map(Mat4::from_cols_array_2d)
            .unwrap_or(Mat4::IDENTITY);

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
            let p0 = world.transform_point3(Vec3::from_array(v0.position));
            let p1 = world.transform_point3(Vec3::from_array(v1.position));
            let p2 = world.transform_point3(Vec3::from_array(v2.position));
            if !p0.is_finite() || !p1.is_finite() || !p2.is_finite() {
                degenerate_triangles += 1;
                total_triangles += 1;
                continue;
            }
            total_triangles += 1;

            let p0d = p0.as_dvec3();
            let p1d = p1.as_dvec3();
            let p2d = p2.as_dvec3();
            let area = 0.5 * (p1d - p0d).cross(p2d - p0d).length();
            if area < DEGENERATE_AREA_EPS {
                degenerate_triangles += 1;
            } else {
                surface_area += area;
            }
            volume_accum += p0d.dot(p1d.cross(p2d)) / 6.0;

            let q0 = quantize_vertex(p0);
            let q1 = quantize_vertex(p1);
            let q2 = quantize_vertex(p2);
            if q0 != q1 {
                *edge_counts.entry(canonical_edge(q0, q1)).or_insert(0) += 1;
            }
            if q1 != q2 {
                *edge_counts.entry(canonical_edge(q1, q2)).or_insert(0) += 1;
            }
            if q2 != q0 {
                *edge_counts.entry(canonical_edge(q2, q0)).or_insert(0) += 1;
            }
        }
    }

    let mut open_boundary_edges = 0usize;
    let mut non_manifold_edges = 0usize;
    for &cnt in edge_counts.values() {
        if cnt == 1 {
            open_boundary_edges += 1;
        } else if cnt > 2 {
            non_manifold_edges += 1;
        }
    }
    let is_watertight =
        total_triangles > 0 && open_boundary_edges == 0 && non_manifold_edges == 0;
    let signed_volume = if is_watertight {
        Some(volume_accum.abs())
    } else {
        None
    };

    MeshHealthAudit {
        open_boundary_edges,
        non_manifold_edges,
        is_watertight,
        degenerate_triangles,
        surface_area,
        signed_volume,
        has_uvs,
        total_triangles,
    }
}
