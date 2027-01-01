use std::collections::HashSet;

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
        }
    }

    // Build skeleton overlay segments strictly between true skin joints across all skins,
    // skipping non-joint helper/armature roots, zero-length joints, and extreme outlier spikes.
    if !scene.skins.is_empty() {
        let skin_joints: HashSet<usize> = scene
            .skins
            .iter()
            .flat_map(|s| s.joints.iter().copied())
            .collect();
        let max_seg_len = scene.bounds.radius.max(0.0) * 1.5;
        let mut emitted: HashSet<(usize, usize)> = HashSet::new();
        for skin in &scene.skins {
            for &j_node in &skin.joints {
                let Some(parent_idx) = scene.nodes.get(j_node).and_then(|nd| nd.parent) else {
                    continue;
                };
                if !skin_joints.contains(&parent_idx) || !skin_joints.contains(&j_node) {
                    continue;
                }
                if !emitted.insert((parent_idx, j_node)) {
                    continue;
                }
                if let (Some(pw), Some(cw)) = (
                    world_transforms.get(parent_idx),
                    world_transforms.get(j_node),
                ) {
                    let ppos = Vec3::new(pw[3][0], pw[3][1], pw[3][2]);
                    let cpos = Vec3::new(cw[3][0], cw[3][1], cw[3][2]);
                    let dist = ppos.distance(cpos);
                    if dist.is_finite() && dist >= 1e-5 && dist <= max_seg_len {
                        bone_segments.push((ppos.to_array(), cpos.to_array()));
                    }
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

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model3d::{Model3DFormat, SceneBounds, SceneNode, SkinData};

    fn make_node(name: &str, parent: Option<usize>, children: Vec<usize>, t: [f32; 3]) -> SceneNode {
        SceneNode {
            name: name.to_string(),
            parent,
            children,
            local_translation: t,
            ..Default::default()
        }
    }

    #[test]
    fn bone_segments_filter_non_joint_parents_zero_len_and_outliers() {
        let bounds = SceneBounds::from_positions([[-1.0, 0.0, -1.0], [1.0, 2.0, 1.0]]);
        // radius = sqrt(1 + 1 + 1) ~= 1.732 -> max_seg_len ~= 2.598
        let scene = Scene3D {
            format: Model3DFormat::Glb,
            title: "RigFilterTest".into(),
            nodes: vec![
                // 0: Armature root (NOT in skin.joints)
                make_node("Armature", None, vec![1, 5], [0.0, 0.0, 0.0]),
                // 1: Hips (in skin.joints, parent is non-joint Armature -> NO segment 0->1)
                make_node("Hips", Some(0), vec![2, 3, 4], [0.0, 1.0, 0.0]),
                // 2: Spine (in skin.joints, valid dist=0.5 -> EMIT 1->2)
                make_node("Spine", Some(1), vec![], [0.0, 0.5, 0.0]),
                // 3: Coincident helper joint (dist=0.0 < 1e-5 -> SKIP 1->3)
                make_node("ZeroJoint", Some(1), vec![], [0.0, 0.0, 0.0]),
                // 4: Far IK pole target (dist=10.0 > max_seg_len -> SKIP 1->4)
                make_node("ARM_POLE_IK.L", Some(1), vec![], [10.0, 0.0, 0.0]),
                // 5: Non-joint helper node (NOT in skin.joints)
                make_node("MCH_HELPER", Some(0), vec![6], [0.0, 0.2, 0.0]),
                // 6: Child of non-joint helper (parent 5 NOT in skin.joints -> SKIP 5->6)
                make_node("AMMO_CLIP", Some(5), vec![], [0.0, 0.3, 0.0]),
            ],
            roots: vec![0],
            primitives: vec![],
            materials: vec![],
            textures: vec![],
            skins: vec![
                SkinData {
                    name: "BodySkin".into(),
                    joints: vec![1, 2, 3, 4, 6],
                    inverse_bind_matrices: vec![],
                },
                // Duplicate pair (1, 2) across a second skin must only emit once
                SkinData {
                    name: "DupSkin".into(),
                    joints: vec![1, 2],
                    inverse_bind_matrices: vec![],
                },
            ],
            animations: vec![],
            bounds,
            stats: Default::default(),
            warnings: vec![],
        };

        let pose = evaluate_pose(&scene, None, 0.0);
        assert_eq!(pose.bone_segments.len(), 1);
        assert_eq!(pose.bone_segments[0], ([0.0, 1.0, 0.0], [0.0, 1.5, 0.0]));
    }

    #[test]
    fn bone_segments_empty_without_skins_and_includes_joints_past_max_joints() {
        let mut no_skin_scene = Scene3D {
            format: Model3DFormat::Glb,
            title: "Static".into(),
            nodes: vec![
                make_node("A", None, vec![1], [0.0, 0.0, 0.0]),
                make_node("B", Some(0), vec![], [0.0, 1.0, 0.0]),
            ],
            roots: vec![0],
            primitives: vec![],
            materials: vec![],
            textures: vec![],
            skins: vec![],
            animations: vec![],
            bounds: SceneBounds::default(),
            stats: Default::default(),
            warnings: vec![],
        };
        assert!(evaluate_pose(&no_skin_scene, None, 0.0).bone_segments.is_empty());

        // Rig with > MAX_JOINTS joints: last two joints form a valid segment past index 255
        let total = MAX_JOINTS + 2;
        let mut nodes = Vec::with_capacity(total);
        for i in 0..total {
            let parent = if i == 0 { None } else { Some(i - 1) };
            let children = if i + 1 < total { vec![i + 1] } else { vec![] };
            let ty = if i == total - 1 { 0.25 } else { 0.0 };
            nodes.push(make_node(&format!("J{i}"), parent, children, [0.0, ty, 0.0]));
        }
        no_skin_scene.nodes = nodes;
        no_skin_scene.skins = vec![SkinData {
            name: "BigRig".into(),
            joints: (0..total).collect(),
            inverse_bind_matrices: vec![],
        }];
        let pose = evaluate_pose(&no_skin_scene, None, 0.0);
        assert_eq!(pose.joint_matrices.len(), MAX_JOINTS);
        assert_eq!(pose.bone_segments.len(), 1);
        assert_eq!(pose.bone_segments[0], ([0.0, 0.0, 0.0], [0.0, 0.25, 0.0]));
    }
}
