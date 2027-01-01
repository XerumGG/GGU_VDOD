use glam::{Mat4, Quat, Vec3};

use crate::model3d::{
    AnimationChannelTarget, AnimationInterpolation, MorphTarget, Scene3D, Vertex3D, MAX_JOINTS,
};

/// Evaluated scene-graph world transforms, GPU skinning matrices (`world_joint * IBM`), and
/// X-Ray skeleton bone segments `(parent_world_pos, child_world_pos)`.
#[derive(Debug, Clone, Default)]
pub struct EvaluatedPose {
    pub world_transforms: Vec<[[f32; 4]; 4]>,
    pub joint_matrices: Vec<[[f32; 4]; 4]>,
    pub bone_segments: Vec<([f32; 3], [f32; 3])>,
}

/// Compute rest-pose column-major world matrices for every node in `scene`.
pub(crate) fn compute_rest_world_transforms(scene: &Scene3D) -> Vec<[[f32; 4]; 4]> {
    let mut locals: Vec<Mat4> = scene.nodes.iter().map(|n| n.local_matrix()).collect();
    propagate_world_transforms(scene, &mut locals)
}

fn propagate_world_transforms(scene: &Scene3D, locals: &mut [Mat4]) -> Vec<[[f32; 4]; 4]> {
    let n = scene.nodes.len();
    let mut worlds = vec![Mat4::IDENTITY; n];
    let mut stack: Vec<(usize, Mat4)> = Vec::with_capacity(n);

    if scene.roots.is_empty() {
        for (idx, node) in scene.nodes.iter().enumerate() {
            if node.parent.is_none() {
                stack.push((idx, Mat4::IDENTITY));
            }
        }
    } else {
        for &r in &scene.roots {
            if r < n {
                stack.push((r, Mat4::IDENTITY));
            }
        }
    }

    let mut visited = vec![false; n];
    while let Some((idx, parent_m)) = stack.pop() {
        if idx >= n || visited[idx] {
            continue;
        }
        visited[idx] = true;
        let w = parent_m * locals[idx];
        worlds[idx] = w;
        for &child in &scene.nodes[idx].children {
            if child < n {
                stack.push((child, w));
            }
        }
    }

    worlds.into_iter().map(|m| m.to_cols_array_2d()).collect()
}

/// Evaluate hierarchical TRS world transforms, skinning joint matrices (capped at [`MAX_JOINTS`]),
/// and skeleton bone segments for `clip_idx` at `time_sec`.
pub fn evaluate_pose(scene: &Scene3D, clip_idx: Option<usize>, time_sec: f32) -> EvaluatedPose {
    let n = scene.nodes.len();
    let mut trs_t: Vec<Vec3> = scene
        .nodes
        .iter()
        .map(|node| Vec3::from_array(node.local_translation))
        .collect();
    let mut trs_r: Vec<Quat> = scene
        .nodes
        .iter()
        .map(|node| {
            Quat::from_xyzw(
                node.local_rotation[0],
                node.local_rotation[1],
                node.local_rotation[2],
                node.local_rotation[3],
            )
            .normalize()
        })
        .collect();
    let mut trs_s: Vec<Vec3> = scene
        .nodes
        .iter()
        .map(|node| Vec3::from_array(node.local_scale))
        .collect();

    if let Some(clip) = clip_idx.and_then(|i| scene.animations.get(i)) {
        let t = if clip.duration_sec > 0.0 {
            time_sec.clamp(0.0, clip.duration_sec)
        } else {
            0.0
        };
        for ch in &clip.channels {
            if ch.node_index >= n || ch.timestamps.is_empty() {
                continue;
            }
            match &ch.target {
                AnimationChannelTarget::Translation(vals) => {
                    trs_t[ch.node_index] =
                        sample_vec3(&ch.timestamps, vals, t, ch.interpolation);
                }
                AnimationChannelTarget::Rotation(vals) => {
                    trs_r[ch.node_index] =
                        sample_quat(&ch.timestamps, vals, t, ch.interpolation);
                }
                AnimationChannelTarget::Scale(vals) => {
                    trs_s[ch.node_index] =
                        sample_vec3(&ch.timestamps, vals, t, ch.interpolation);
                }
                AnimationChannelTarget::Weights { .. } => {}
            }
        }
    }

    let mut locals: Vec<Mat4> = (0..n)
        .map(|i| Mat4::from_scale_rotation_translation(trs_s[i], trs_r[i], trs_t[i]))
        .collect();
    let world_transforms = propagate_world_transforms(scene, &mut locals);

    // Build GPU skinning joint matrices (`world_joint * IBM`) from the first skin (up to MAX_JOINTS)
    let mut joint_matrices = Vec::new();
    let mut bone_segments = Vec::new();
    if let Some(skin) = scene.skins.first() {
        let count = skin.joints.len().min(MAX_JOINTS);
        joint_matrices.reserve(count);
        for i in 0..count {
            let j_node = skin.joints[i];
            let world_j = world_transforms
                .get(j_node)
                .map(Mat4::from_cols_array_2d)
                .unwrap_or(Mat4::IDENTITY);
            let ibm = skin
                .inverse_bind_matrices
                .get(i)
                .map(Mat4::from_cols_array_2d)
                .unwrap_or(Mat4::IDENTITY);
            joint_matrices.push((world_j * ibm).to_cols_array_2d());

            // Bone segment to parent node if parent is also in `nodes`
            if let Some(parent_idx) = scene.nodes.get(j_node).and_then(|nd| nd.parent) {
                if let (Some(pw), Some(cw)) = (
                    world_transforms.get(parent_idx),
                    world_transforms.get(j_node),
                ) {
                    let ppos = [pw[3][0], pw[3][1], pw[3][2]];
                    let cpos = [cw[3][0], cw[3][1], cw[3][2]];
                    bone_segments.push((ppos, cpos));
                }
            }
        }
    }

    EvaluatedPose {
        world_transforms,
        joint_matrices,
        bone_segments,
    }
}

/// Apply weighted CPU morph target / blend-shape deltas to `base_verts`.
pub fn apply_morph_targets(
    base_verts: &[Vertex3D],
    morph_targets: &[MorphTarget],
    weights: &[f32],
) -> Vec<Vertex3D> {
    let mut out = base_verts.to_vec();
    for (m_idx, target) in morph_targets.iter().enumerate() {
        let w = weights.get(m_idx).copied().unwrap_or(0.0);
        if w.abs() < 1e-6 {
            continue;
        }
        for (v_idx, v) in out.iter_mut().enumerate() {
            if let Some(dp) = target.position_deltas.get(v_idx) {
                v.position[0] += dp[0] * w;
                v.position[1] += dp[1] * w;
                v.position[2] += dp[2] * w;
            }
            if let Some(dn) = target.normal_deltas.get(v_idx) {
                v.normal[0] += dn[0] * w;
                v.normal[1] += dn[1] * w;
                v.normal[2] += dn[2] * w;
            }
        }
    }
    for v in &mut out {
        v.normal = Vec3::from_array(v.normal).normalize_or(Vec3::Y).to_array();
    }
    out
}

fn find_keyframe_segment(ts: &[f32], t: f32) -> (usize, usize, f32, f32) {
    if ts.len() == 1 || t <= ts[0] {
        return (0, 0, 0.0, 0.0);
    }
    let last = ts.len() - 1;
    if t >= ts[last] {
        return (last, last, 0.0, 0.0);
    }
    let i1 = ts.partition_point(|&k| k <= t).min(last);
    let i0 = i1.saturating_sub(1);
    let dt = (ts[i1] - ts[i0]).max(1e-6);
    let alpha = ((t - ts[i0]) / dt).clamp(0.0, 1.0);
    (i0, i1, alpha, dt)
}

fn sample_vec3(
    ts: &[f32],
    vals: &[[f32; 3]],
    t: f32,
    interp: AnimationInterpolation,
) -> Vec3 {
    if vals.is_empty() {
        return Vec3::ZERO;
    }
    let (i0, i1, alpha, dt) = find_keyframe_segment(ts, t);
    match interp {
        AnimationInterpolation::Step => Vec3::from_array(vals[i0.min(vals.len() - 1)]),
        AnimationInterpolation::Linear => {
            let v0 = Vec3::from_array(vals[i0.min(vals.len() - 1)]);
            let v1 = Vec3::from_array(vals[i1.min(vals.len() - 1)]);
            v0.lerp(v1, alpha)
        }
        AnimationInterpolation::CubicSpline => {
            // glTF CubicSpline packs `(in_tangent, value, out_tangent)` triplets per keyframe.
            if vals.len() >= ts.len() * 3 {
                let p0 = Vec3::from_array(vals[i0 * 3 + 1]);
                let m0 = Vec3::from_array(vals[i0 * 3 + 2]) * dt;
                let p1 = Vec3::from_array(vals[i1 * 3 + 1]);
                let m1 = Vec3::from_array(vals[i1 * 3]) * dt;
                hermite_vec3(p0, m0, p1, m1, alpha)
            } else {
                let v0 = Vec3::from_array(vals[i0.min(vals.len() - 1)]);
                let v1 = Vec3::from_array(vals[i1.min(vals.len() - 1)]);
                v0.lerp(v1, alpha)
            }
        }
    }
}

fn sample_quat(
    ts: &[f32],
    vals: &[[f32; 4]],
    t: f32,
    interp: AnimationInterpolation,
) -> Quat {
    if vals.is_empty() {
        return Quat::IDENTITY;
    }
    let (i0, i1, alpha, dt) = find_keyframe_segment(ts, t);
    let q_at = |idx: usize| -> Quat {
        let a = vals[idx.min(vals.len() - 1)];
        Quat::from_xyzw(a[0], a[1], a[2], a[3]).normalize()
    };
    match interp {
        AnimationInterpolation::Step => q_at(i0),
        AnimationInterpolation::Linear => q_at(i0).slerp(q_at(i1), alpha),
        AnimationInterpolation::CubicSpline => {
            if vals.len() >= ts.len() * 3 {
                let v4 = |idx: usize| glam::Vec4::from_array(vals[idx]);
                let p0 = v4(i0 * 3 + 1);
                let m0 = v4(i0 * 3 + 2) * dt;
                let p1 = v4(i1 * 3 + 1);
                let m1 = v4(i1 * 3) * dt;
                let t2 = alpha * alpha;
                let t3 = t2 * alpha;
                let res = (2.0 * t3 - 3.0 * t2 + 1.0) * p0
                    + (t3 - 2.0 * t2 + alpha) * m0
                    + (-2.0 * t3 + 3.0 * t2) * p1
                    + (t3 - t2) * m1;
                Quat::from_xyzw(res.x, res.y, res.z, res.w).normalize()
            } else {
                q_at(i0).slerp(q_at(i1), alpha)
            }
        }
    }
}

fn hermite_vec3(p0: Vec3, m0: Vec3, p1: Vec3, m1: Vec3, t: f32) -> Vec3 {
    let t2 = t * t;
    let t3 = t2 * t;
    (2.0 * t3 - 3.0 * t2 + 1.0) * p0
        + (t3 - 2.0 * t2 + t) * m0
        + (-2.0 * t3 + 3.0 * t2) * p1
        + (t3 - t2) * m1
}
