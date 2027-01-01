use std::collections::HashMap;
use std::path::{Path, PathBuf};

use base64::Engine;
use glam::{Mat4, Quat, Vec3};

use crate::error::{Result, ViewerError};
use crate::model3d::{
    compute_missing_normals_and_tangents, AlphaMode, AnimationChannel, AnimationChannelTarget,
    AnimationClip, AnimationInterpolation, MeshPrimitive, MorphTarget, PbrMaterial,
    PrimitiveTopologyMode, Scene3D, SceneBounds, SceneNode, SceneTexture, SkinData, Vertex3D,
};
use crate::sniff::Model3DFormat;

/// Returns `true` when a `gltf` crate parse error indicates an unsupported extension (such as
/// `KHR_mesh_quantization`, `EXT_meshopt_compression`, or `KHR_draco_mesh_compression`) that can
/// be decoded via Layer B fallback (Blender headless or Assimp).
pub fn is_unsupported_gltf_extension_error(err: &str) -> bool {
    let lower = err.to_ascii_lowercase();
    lower.contains("unsupported extension")
        || lower.contains("khr_mesh_quantization")
        || lower.contains("ext_meshopt_compression")
        || lower.contains("khr_draco_mesh_compression")
        || lower.contains("mesh_quantization")
        || lower.contains("meshopt")
        || lower.contains("draco")
}

/// Load a glTF 2.0 (`.gltf`) or binary glTF (`.glb`) scene from bytes with zero persistent file
/// locks (`WinError 32` safe).
pub fn load_gltf_or_glb(
    bytes: &[u8],
    path: &Path,
    format: Model3DFormat,
    title: &str,
) -> Result<Scene3D> {
    let gltf = gltf::Gltf::from_slice(bytes)
        .map_err(|e| ViewerError::DecodeError(format!("glTF parse error: {e}")))?;
    let base_dir = path.parent().unwrap_or_else(|| Path::new("."));
    let mut warnings = Vec::new();

    // Load all buffers strictly into owned memory (embedded GLB bin, data URI, or fs::read).
    let mut buffers: Vec<Vec<u8>> = Vec::with_capacity(gltf.buffers().len());
    for buf in gltf.buffers() {
        let data = match buf.source() {
            gltf::buffer::Source::Bin => gltf.blob.clone().unwrap_or_default(),
            gltf::buffer::Source::Uri(uri) => load_uri_bytes(uri, base_dir, &mut warnings, "buffer"),
        };
        buffers.push(data);
    }

    // Cache decoded SceneTextures keyed by (gltf_texture_index, srgb).
    let mut tex_cache: HashMap<(usize, bool), usize> = HashMap::new();
    let mut textures: Vec<SceneTexture> = Vec::new();

    let mut resolve_tex = |tex_idx: usize, srgb: bool| -> Option<usize> {
        if let Some(&cached) = tex_cache.get(&(tex_idx, srgb)) {
            return Some(cached);
        }
        let tex = gltf.textures().nth(tex_idx)?;
        let img = tex.source();
        let name = tex
            .name()
            .or_else(|| img.name())
            .map(ToOwned::to_owned)
            .unwrap_or_else(|| format!("Texture_{tex_idx}"));
        let raw_bytes = match img.source() {
            gltf::image::Source::View { view, .. } => {
                let b = buffers.get(view.buffer().index())?;
                let start = view.offset();
                let end = start.checked_add(view.length())?;
                b.get(start..end)?.to_vec()
            }
            gltf::image::Source::Uri { uri, .. } => {
                let v = load_uri_bytes(uri, base_dir, &mut warnings, "image");
                if v.is_empty() {
                    return None;
                }
                v
            }
        };
        match SceneTexture::from_encoded_bytes(name, &raw_bytes, srgb) {
            Ok(st) => {
                let out_idx = textures.len();
                textures.push(st);
                tex_cache.insert((tex_idx, srgb), out_idx);
                Some(out_idx)
            }
            Err(e) => {
                warnings.push(e.to_string());
                None
            }
        }
    };

    // Materials (metallic-roughness, unlit, emissive strength, spec-gloss conversion, UV transform)
    let mut materials: Vec<PbrMaterial> = Vec::with_capacity(gltf.materials().len());
    for (m_idx, mat) in gltf.materials().enumerate() {
        let mut pbr = PbrMaterial {
            name: mat
                .name()
                .map(ToOwned::to_owned)
                .unwrap_or_else(|| format!("Material_{m_idx}")),
            alpha_mode: match mat.alpha_mode() {
                gltf::material::AlphaMode::Opaque => AlphaMode::Opaque,
                gltf::material::AlphaMode::Mask => AlphaMode::Mask,
                gltf::material::AlphaMode::Blend => AlphaMode::Blend,
            },
            alpha_cutoff: mat.alpha_cutoff().unwrap_or(0.5),
            double_sided: mat.double_sided(),
            unlit: mat.unlit(),
            ..PbrMaterial::default()
        };

        let mr = mat.pbr_metallic_roughness();
        pbr.base_color_factor = mr.base_color_factor();
        pbr.metallic_factor = mr.metallic_factor();
        pbr.roughness_factor = mr.roughness_factor();

        let mut uv_set_from_transform = false;
        if let Some(info) = mr.base_color_texture() {
            pbr.base_color_texture = resolve_tex(info.texture().index(), true);
            if let Some(xf) = info.texture_transform() {
                pbr.uv_offset = xf.offset();
                pbr.uv_scale = xf.scale();
                pbr.uv_rotation = xf.rotation();
                uv_set_from_transform = true;
            }
        }
        if let Some(info) = mr.metallic_roughness_texture() {
            pbr.metallic_roughness_texture = resolve_tex(info.texture().index(), false);
            if !uv_set_from_transform {
                if let Some(xf) = info.texture_transform() {
                    pbr.uv_offset = xf.offset();
                    pbr.uv_scale = xf.scale();
                    pbr.uv_rotation = xf.rotation();
                    uv_set_from_transform = true;
                }
            }
        }

        // Convert KHR_materials_pbrSpecularGlossiness into metallic-roughness approximation.
        if let Some(sg) = mat.pbr_specular_glossiness() {
            pbr.base_color_factor = sg.diffuse_factor();
            let spec = sg.specular_factor();
            let max_spec = spec[0].max(spec[1]).max(spec[2]);
            pbr.metallic_factor = max_spec.clamp(0.0, 1.0);
            pbr.roughness_factor = (1.0 - sg.glossiness_factor()).clamp(0.04, 1.0);
            if let Some(info) = sg.diffuse_texture() {
                pbr.base_color_texture = resolve_tex(info.texture().index(), true);
                if !uv_set_from_transform {
                    if let Some(xf) = info.texture_transform() {
                        pbr.uv_offset = xf.offset();
                        pbr.uv_scale = xf.scale();
                        pbr.uv_rotation = xf.rotation();
                    }
                }
            }
        }

        let emissive_strength = mat.emissive_strength().unwrap_or(1.0);
        let em = mat.emissive_factor();
        pbr.emissive_factor = [
            em[0] * emissive_strength,
            em[1] * emissive_strength,
            em[2] * emissive_strength,
        ];
        if let Some(info) = mat.emissive_texture() {
            pbr.emissive_texture = resolve_tex(info.texture().index(), true);
        }
        if let Some(info) = mat.normal_texture() {
            pbr.normal_texture = resolve_tex(info.texture().index(), false);
            pbr.normal_scale = info.scale();
        }
        if let Some(info) = mat.occlusion_texture() {
            pbr.occlusion_texture = resolve_tex(info.texture().index(), false);
            pbr.occlusion_strength = info.strength();
        }

        materials.push(pbr);
    }

    // Scene nodes
    let gltf_nodes: Vec<_> = gltf.nodes().collect();
    let mut nodes: Vec<SceneNode> = gltf_nodes
        .iter()
        .map(|n| {
            let (t, r, s) = n.transform().decomposed();
            SceneNode {
                name: n
                    .name()
                    .map(ToOwned::to_owned)
                    .unwrap_or_else(|| format!("Node_{}", n.index())),
                parent: None,
                children: n.children().map(|c| c.index()).collect(),
                local_translation: t,
                local_rotation: r,
                local_scale: s,
                mesh_primitives: Vec::new(),
                skin_index: n.skin().map(|sk| sk.index()),
            }
        })
        .collect();

    for n in &gltf_nodes {
        for c in n.children() {
            if let Some(child_node) = nodes.get_mut(c.index()) {
                child_node.parent = Some(n.index());
            }
        }
    }

    let roots: Vec<usize> = gltf
        .default_scene()
        .or_else(|| gltf.scenes().next())
        .map(|sc| sc.nodes().map(|n| n.index()).collect())
        .unwrap_or_else(|| {
            nodes
                .iter()
                .enumerate()
                .filter_map(|(i, n)| n.parent.is_none().then_some(i))
                .collect()
        });

    // Skins
    let mut skins: Vec<SkinData> = Vec::with_capacity(gltf.skins().len());
    for (s_idx, sk) in gltf.skins().enumerate() {
        let joints: Vec<usize> = sk.joints().map(|j| j.index()).collect();
        let reader = sk.reader(|b| buffers.get(b.index()).map(Vec::as_slice));
        let ibms: Vec<[[f32; 4]; 4]> = reader
            .read_inverse_bind_matrices()
            .map(|iter| iter.collect())
            .unwrap_or_else(|| vec![Mat4::IDENTITY.to_cols_array_2d(); joints.len()]);
        skins.push(SkinData {
            name: sk
                .name()
                .map(ToOwned::to_owned)
                .unwrap_or_else(|| format!("Skin_{s_idx}")),
            joints,
            inverse_bind_matrices: ibms,
        });
    }

    // Mesh primitives attached to each node
    let mut primitives: Vec<MeshPrimitive> = Vec::new();
    for n in &gltf_nodes {
        let Some(mesh) = n.mesh() else {
            continue;
        };
        let target_names = extract_target_names(mesh.extras());
        let mesh_name = mesh
            .name()
            .map(ToOwned::to_owned)
            .unwrap_or_else(|| format!("Mesh_{}", mesh.index()));

        for (p_idx, prim) in mesh.primitives().enumerate() {
            let topology = match prim.mode() {
                gltf::mesh::Mode::Triangles => PrimitiveTopologyMode::Triangles,
                gltf::mesh::Mode::Points => PrimitiveTopologyMode::Points,
                other => {
                    warnings.push(format!(
                        "mesh '{mesh_name}' primitive {p_idx} uses unsupported mode {other:?}; skipped"
                    ));
                    continue;
                }
            };
            let reader = prim.reader(|b| buffers.get(b.index()).map(Vec::as_slice));
            let Some(positions) = reader.read_positions() else {
                warnings.push(format!(
                    "mesh '{mesh_name}' primitive {p_idx} missing POSITION; skipped"
                ));
                continue;
            };
            let pos_vec: Vec<[f32; 3]> = positions.collect();
            let vcount = pos_vec.len();
            if vcount == 0 {
                continue;
            }

            let normals: Option<Vec<[f32; 3]>> = reader.read_normals().map(|it| it.collect());
            let tangents: Option<Vec<[f32; 4]>> = reader.read_tangents().map(|it| it.collect());
            let uvs: Option<Vec<[f32; 2]>> = reader
                .read_tex_coords(0)
                .map(|tc| tc.into_f32().collect());
            let colors: Option<Vec<[f32; 4]>> = reader
                .read_colors(0)
                .map(|c| c.into_rgba_f32().collect());
            let joints: Option<Vec<[u32; 4]>> = reader.read_joints(0).map(|j| {
                j.into_u16()
                    .map(|a| [a[0] as u32, a[1] as u32, a[2] as u32, a[3] as u32])
                    .collect()
            });
            let weights: Option<Vec<[f32; 4]>> = reader
                .read_weights(0)
                .map(|w| w.into_f32().collect());

            let mut vertices = Vec::with_capacity(vcount);
            for (i, &pos) in pos_vec.iter().enumerate() {
                vertices.push(Vertex3D {
                    position: pos,
                    normal: normals
                        .as_ref()
                        .and_then(|v| v.get(i).copied())
                        .unwrap_or([0.0, 0.0, 0.0]),
                    tangent: tangents
                        .as_ref()
                        .and_then(|v| v.get(i).copied())
                        .unwrap_or([0.0, 0.0, 0.0, 0.0]),
                    uv0: uvs
                        .as_ref()
                        .and_then(|v| v.get(i).copied())
                        .unwrap_or([0.0, 0.0]),
                    color: colors
                        .as_ref()
                        .and_then(|v| v.get(i).copied())
                        .unwrap_or([1.0, 1.0, 1.0, 1.0]),
                    joints: joints
                        .as_ref()
                        .and_then(|v| v.get(i).copied())
                        .unwrap_or([0, 0, 0, 0]),
                    weights: weights
                        .as_ref()
                        .and_then(|v| v.get(i).copied())
                        .unwrap_or([0.0, 0.0, 0.0, 0.0]),
                });
            }

            let indices: Vec<u32> = reader
                .read_indices()
                .map(|idx| idx.into_u32().collect())
                .unwrap_or_default();

            if topology == PrimitiveTopologyMode::Triangles {
                compute_missing_normals_and_tangents(&mut vertices, &indices, !indices.is_empty());
            } else {
                // Ensure point clouds keep normalized fallback normals
                for v in &mut vertices {
                    if Vec3::from_array(v.normal).length_squared() < 1e-8 {
                        v.normal = [0.0, 1.0, 0.0];
                    }
                }
            }

            // Morph targets
            let mut morph_targets = Vec::new();
            for (t_idx, (pos_d, norm_d, _tan_d)) in reader.read_morph_targets().enumerate() {
                let name = target_names
                    .get(t_idx)
                    .cloned()
                    .unwrap_or_else(|| format!("Target_{t_idx}"));
                let position_deltas: Vec<[f32; 3]> =
                    pos_d.map(|it| it.collect()).unwrap_or_default();
                let normal_deltas: Vec<[f32; 3]> =
                    norm_d.map(|it| it.collect()).unwrap_or_default();
                morph_targets.push(MorphTarget {
                    name,
                    position_deltas,
                    normal_deltas,
                });
            }

            let bounds = SceneBounds::from_positions(vertices.iter().map(|v| v.position));
            let prim_idx = primitives.len();
            let prim_name = if mesh.primitives().len() == 1 {
                mesh_name.clone()
            } else {
                format!("{mesh_name}_{p_idx}")
            };
            primitives.push(MeshPrimitive {
                name: prim_name,
                node_index: n.index(),
                material_index: prim.material().index(),
                topology,
                vertices,
                indices,
                morph_targets,
                skin_index: n.skin().map(|sk| sk.index()),
                bounds,
            });
            nodes[n.index()].mesh_primitives.push(prim_idx);
        }
    }

    // Animations
    let mut animations: Vec<AnimationClip> = Vec::with_capacity(gltf.animations().len());
    for (a_idx, anim) in gltf.animations().enumerate() {
        let mut duration_sec = 0.0f32;
        let mut channels = Vec::new();
        for ch in anim.channels() {
            let reader = ch.reader(|b| buffers.get(b.index()).map(Vec::as_slice));
            let Some(inputs) = reader.read_inputs() else {
                continue;
            };
            let timestamps: Vec<f32> = inputs.collect();
            if let Some(&last) = timestamps.last() {
                duration_sec = duration_sec.max(last);
            }
            if timestamps.is_empty() {
                continue;
            }
            let Some(outputs) = reader.read_outputs() else {
                continue;
            };
            let interpolation = match ch.sampler().interpolation() {
                gltf::animation::Interpolation::Step => AnimationInterpolation::Step,
                gltf::animation::Interpolation::Linear => AnimationInterpolation::Linear,
                gltf::animation::Interpolation::CubicSpline => AnimationInterpolation::CubicSpline,
            };
            let target_node = ch.target().node().index();
            let target = match outputs {
                gltf::animation::util::ReadOutputs::Translations(it) => {
                    AnimationChannelTarget::Translation(it.collect())
                }
                gltf::animation::util::ReadOutputs::Rotations(rot) => {
                    let vals: Vec<[f32; 4]> = rot
                        .into_f32()
                        .map(|q| Quat::from_xyzw(q[0], q[1], q[2], q[3]).normalize().to_array())
                        .collect();
                    AnimationChannelTarget::Rotation(vals)
                }
                gltf::animation::util::ReadOutputs::Scales(it) => {
                    AnimationChannelTarget::Scale(it.collect())
                }
                gltf::animation::util::ReadOutputs::MorphTargetWeights(w) => {
                    let values: Vec<f32> = w.into_f32().collect();
                    let denom = if interpolation == AnimationInterpolation::CubicSpline {
                        timestamps.len().saturating_mul(3)
                    } else {
                        timestamps.len()
                    };
                    let morph_count = values.len().checked_div(denom).unwrap_or(0);
                    AnimationChannelTarget::Weights {
                        morph_count,
                        values,
                    }
                }
            };
            channels.push(AnimationChannel {
                node_index: target_node,
                interpolation,
                timestamps,
                target,
            });
        }
        animations.push(AnimationClip {
            name: anim
                .name()
                .map(ToOwned::to_owned)
                .unwrap_or_else(|| format!("Animation_{a_idx}")),
            duration_sec,
            channels,
        });
    }

    if materials.is_empty() {
        materials.push(PbrMaterial::default());
    }

    Ok(Scene3D {
        format,
        title: title.to_string(),
        nodes,
        roots,
        primitives,
        materials,
        textures,
        skins,
        animations,
        bounds: SceneBounds::default(),
        stats: Default::default(),
        warnings,
    })
}

fn load_uri_bytes(uri: &str, base_dir: &Path, warnings: &mut Vec<String>, kind: &str) -> Vec<u8> {
    if let Some(rest) = uri.strip_prefix("data:") {
        if let Some((_meta, payload)) = rest.split_once(";base64,") {
            match base64::engine::general_purpose::STANDARD.decode(payload.trim()) {
                Ok(b) => return b,
                Err(e) => {
                    warnings.push(format!("failed to decode base64 {kind} data URI: {e}"));
                    return Vec::new();
                }
            }
        }
        warnings.push(format!("unsupported non-base64 {kind} data URI"));
        return Vec::new();
    }

    let decoded = percent_decode_path(uri);
    let full: PathBuf = base_dir.join(decoded);
    match std::fs::read(&full) {
        Ok(b) => b,
        Err(e) => {
            warnings.push(format!(
                "missing external {kind} '{}': {e}",
                full.display()
            ));
            Vec::new()
        }
    }
}

fn percent_decode_path(s: &str) -> String {
    let bytes = s.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' && i + 2 < bytes.len() {
            if let (Some(hi), Some(lo)) = (hex_val(bytes[i + 1]), hex_val(bytes[i + 2])) {
                out.push((hi << 4) | lo);
                i += 3;
                continue;
            }
        }
        out.push(bytes[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

fn hex_val(b: u8) -> Option<u8> {
    match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'a'..=b'f' => Some(b - b'a' + 10),
        b'A'..=b'F' => Some(b - b'A' + 10),
        _ => None,
    }
}

fn extract_target_names(extras: &Option<Box<serde_json::value::RawValue>>) -> Vec<String> {
    let Some(raw) = extras else {
        return Vec::new();
    };
    let Ok(val) = serde_json::from_str::<serde_json::Value>(raw.get()) else {
        return Vec::new();
    };
    val.get("targetNames")
        .and_then(|v| v.as_array())
        .map(|arr| {
            arr.iter()
                .filter_map(|x| x.as_str().map(ToOwned::to_owned))
                .collect()
        })
        .unwrap_or_default()
}
