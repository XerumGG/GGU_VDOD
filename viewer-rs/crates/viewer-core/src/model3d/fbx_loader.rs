use std::collections::HashMap;
use std::path::Path;

use glam::{Mat4, Quat, Vec3};

use crate::error::{Result, ViewerError};
use crate::model3d::{
    compute_missing_normals_and_tangents, AlphaMode, AnimationChannel, AnimationChannelTarget,
    AnimationClip, AnimationInterpolation, MeshPrimitive, PbrMaterial, PrimitiveTopologyMode,
    Scene3D, SceneBounds, SceneNode, SceneTexture, SkinData, Vertex3D,
};
use crate::sniff::Model3DFormat;

/// Load a binary or ASCII FBX 3.0-7.7 scene from in-memory bytes via `ufbx` (static C99, zero
/// external DLLs, zero persistent file locks).
pub fn load_fbx(bytes: &[u8], path: &Path, title: &str) -> Result<Scene3D> {
    let base_dir = path.parent().unwrap_or_else(|| Path::new("."));
    let mut warnings = Vec::new();

    let opts = ufbx::LoadOpts {
        load_external_files: false,
        ignore_missing_external_files: true,
        generate_missing_normals: true,
        target_axes: ufbx::CoordinateAxes {
            right: ufbx::CoordinateAxis::PositiveX,
            up: ufbx::CoordinateAxis::PositiveY,
            front: ufbx::CoordinateAxis::PositiveZ,
        },
        target_unit_meters: 1.0,
        space_conversion: ufbx::SpaceConversion::ModifyGeometry,
        ..ufbx::LoadOpts::default()
    };

    let scene = ufbx::load_memory(bytes, opts)
        .map_err(|e| ViewerError::DecodeError(format!("FBX parse error: {}", e.description)))?;

    // Map ufbx node element_id -> Scene3D node index
    let mut node_id_map: HashMap<u32, usize> = HashMap::with_capacity(scene.nodes.len());
    let mut nodes: Vec<SceneNode> = Vec::with_capacity(scene.nodes.len());
    for (idx, nd) in scene.nodes.iter().enumerate() {
        node_id_map.insert(nd.element.element_id, idx);
        let lt = &nd.local_transform;
        let q = Quat::from_xyzw(
            lt.rotation.x as f32,
            lt.rotation.y as f32,
            lt.rotation.z as f32,
            lt.rotation.w as f32,
        )
        .normalize();
        nodes.push(SceneNode {
            name: if nd.element.name.is_empty() {
                format!("Node_{idx}")
            } else {
                nd.element.name.to_string()
            },
            parent: None,
            children: Vec::new(),
            local_translation: [
                lt.translation.x as f32,
                lt.translation.y as f32,
                lt.translation.z as f32,
            ],
            local_rotation: q.to_array(),
            local_scale: [lt.scale.x as f32, lt.scale.y as f32, lt.scale.z as f32],
            mesh_primitives: Vec::new(),
            skin_index: None,
        });
    }

    let mut roots: Vec<usize> = Vec::new();
    for (idx, nd) in scene.nodes.iter().enumerate() {
        if let Some(parent) = &nd.parent {
            if let Some(&p_idx) = node_id_map.get(&parent.element.element_id) {
                nodes[idx].parent = Some(p_idx);
                nodes[p_idx].children.push(idx);
            } else {
                roots.push(idx);
            }
        } else {
            roots.push(idx);
        }
    }

    // Textures (embedded blob first, then texture_files table, then fs::read next to FBX)
    let mut tex_cache: HashMap<(u32, bool), usize> = HashMap::new();
    let mut textures: Vec<SceneTexture> = Vec::new();

    let mut resolve_fbx_tex = |tex: &ufbx::Texture, srgb: bool| -> Option<usize> {
        let tid = tex.element.element_id;
        if let Some(&cached) = tex_cache.get(&(tid, srgb)) {
            return Some(cached);
        }
        let tex_bytes: Option<Vec<u8>> = if !tex.content.is_empty() {
            Some(tex.content.to_vec())
        } else if tex.has_file {
            let fi = tex.file_index as usize;
            scene
                .texture_files
                .get(fi)
                .filter(|tf| !tf.content.is_empty())
                .map(|tf| tf.content.to_vec())
                .or_else(|| read_external_fbx_texture(base_dir, tex, &mut warnings))
        } else {
            read_external_fbx_texture(base_dir, tex, &mut warnings)
        };
        let bytes = tex_bytes?;
        let name = if tex.element.name.is_empty() {
            format!("Texture_{tid}")
        } else {
            tex.element.name.to_string()
        };
        match SceneTexture::from_encoded_bytes(name, &bytes, srgb) {
            Ok(st) => {
                let out_idx = textures.len();
                textures.push(st);
                tex_cache.insert((tid, srgb), out_idx);
                Some(out_idx)
            }
            Err(e) => {
                warnings.push(e.to_string());
                None
            }
        }
    };

    // Materials (PBR when available, else FBX Lambert/Phong mapping)
    let mut mat_id_map: HashMap<u32, usize> = HashMap::with_capacity(scene.materials.len());
    let mut materials: Vec<PbrMaterial> = Vec::with_capacity(scene.materials.len());
    for (m_idx, mat) in scene.materials.iter().enumerate() {
        mat_id_map.insert(mat.element.element_id, m_idx);
        let mut pbr = PbrMaterial {
            name: if mat.element.name.is_empty() {
                format!("Material_{m_idx}")
            } else {
                mat.element.name.to_string()
            },
            double_sided: mat.features.double_sided.enabled,
            unlit: mat.features.unlit.enabled,
            ..PbrMaterial::default()
        };

        if mat.features.pbr.enabled {
            let bc = &mat.pbr.base_color;
            let bf = if mat.pbr.base_factor.has_value {
                mat.pbr.base_factor.value_vec4.x as f32
            } else {
                1.0
            };
            if bc.has_value {
                pbr.base_color_factor = [
                    bc.value_vec4.x as f32 * bf,
                    bc.value_vec4.y as f32 * bf,
                    bc.value_vec4.z as f32 * bf,
                    1.0,
                ];
            }
            if let Some(tex) = &bc.texture {
                pbr.base_color_texture = resolve_fbx_tex(tex, true);
            }
            if mat.pbr.metalness.has_value {
                pbr.metallic_factor = mat.pbr.metalness.value_vec4.x as f32;
            }
            if mat.pbr.roughness.has_value {
                let r = mat.pbr.roughness.value_vec4.x as f32;
                pbr.roughness_factor = if mat.features.roughness_as_glossiness.enabled {
                    (1.0 - r).clamp(0.04, 1.0)
                } else {
                    r.clamp(0.04, 1.0)
                };
            }
            if mat.pbr.opacity.has_value {
                let a = mat.pbr.opacity.value_vec4.x as f32;
                pbr.base_color_factor[3] = a.clamp(0.0, 1.0);
                if a < 0.999 {
                    pbr.alpha_mode = AlphaMode::Blend;
                }
            }
            if mat.pbr.emission_color.has_value {
                let ef = if mat.pbr.emission_factor.has_value {
                    mat.pbr.emission_factor.value_vec4.x as f32
                } else {
                    1.0
                };
                pbr.emissive_factor = [
                    mat.pbr.emission_color.value_vec4.x as f32 * ef,
                    mat.pbr.emission_color.value_vec4.y as f32 * ef,
                    mat.pbr.emission_color.value_vec4.z as f32 * ef,
                ];
            }
            if let Some(tex) = &mat.pbr.normal_map.texture {
                pbr.normal_texture = resolve_fbx_tex(tex, false);
            }
            if let Some(tex) = &mat.pbr.ambient_occlusion.texture {
                pbr.occlusion_texture = resolve_fbx_tex(tex, false);
            }
            if let Some(tex) = &mat.pbr.emission_color.texture {
                pbr.emissive_texture = resolve_fbx_tex(tex, true);
            }
        } else {
            let dc = &mat.fbx.diffuse_color;
            let df = if mat.fbx.diffuse_factor.has_value {
                mat.fbx.diffuse_factor.value_vec4.x as f32
            } else {
                1.0
            };
            if dc.has_value {
                pbr.base_color_factor = [
                    (dc.value_vec4.x as f32 * df).clamp(0.0, 1.0),
                    (dc.value_vec4.y as f32 * df).clamp(0.0, 1.0),
                    (dc.value_vec4.z as f32 * df).clamp(0.0, 1.0),
                    1.0,
                ];
            }
            if let Some(tex) = &dc.texture {
                pbr.base_color_texture = resolve_fbx_tex(tex, true);
            }
            if mat.fbx.specular_exponent.has_value {
                let exp = mat.fbx.specular_exponent.value_vec4.x as f32;
                pbr.roughness_factor = (2.0 / (exp.max(0.0) + 2.0)).sqrt().clamp(0.04, 1.0);
            }
            if mat.fbx.transparency_factor.has_value {
                let alpha = (1.0 - mat.fbx.transparency_factor.value_vec4.x as f32).clamp(0.0, 1.0);
                pbr.base_color_factor[3] = alpha;
                if alpha < 0.999 {
                    pbr.alpha_mode = AlphaMode::Blend;
                }
            }
            if mat.fbx.emission_color.has_value {
                let ef = if mat.fbx.emission_factor.has_value {
                    mat.fbx.emission_factor.value_vec4.x as f32
                } else {
                    1.0
                };
                pbr.emissive_factor = [
                    mat.fbx.emission_color.value_vec4.x as f32 * ef,
                    mat.fbx.emission_color.value_vec4.y as f32 * ef,
                    mat.fbx.emission_color.value_vec4.z as f32 * ef,
                ];
            }
            if let Some(tex) = mat
                .fbx
                .normal_map
                .texture
                .as_ref()
                .or(mat.fbx.bump.texture.as_ref())
            {
                pbr.normal_texture = resolve_fbx_tex(tex, false);
            }
            if let Some(tex) = &mat.fbx.emission_color.texture {
                pbr.emissive_texture = resolve_fbx_tex(tex, true);
            }
        }

        materials.push(pbr);
    }

    if materials.is_empty() {
        materials.push(PbrMaterial::default());
    }

    // Skins + primitives
    let mut skins: Vec<SkinData> = Vec::new();
    let mut skin_id_map: HashMap<u32, usize> = HashMap::new();
    let mut primitives: Vec<MeshPrimitive> = Vec::new();

    for (n_idx, nd) in scene.nodes.iter().enumerate() {
        let Some(mesh) = &nd.mesh else {
            continue;
        };

        // Build SkinData if this mesh has a skin deformer
        let skin_deformer = mesh.skin_deformers.first();
        let skin_index = skin_deformer.map(|sd| {
            if let Some(&existing) = skin_id_map.get(&sd.element.element_id) {
                return existing;
            }
            let mut joints = Vec::with_capacity(sd.clusters.len());
            let mut ibms = Vec::with_capacity(sd.clusters.len());
            for cl in &sd.clusters {
                let bone_node_idx = cl
                    .bone_node
                    .as_ref()
                    .and_then(|bn| node_id_map.get(&bn.element.element_id).copied())
                    .unwrap_or(0);
                joints.push(bone_node_idx);
                ibms.push(ufbx_mat_to_cols(&cl.geometry_to_bone));
            }
            let idx = skins.len();
            skins.push(SkinData {
                name: if sd.element.name.is_empty() {
                    format!("Skin_{idx}")
                } else {
                    sd.element.name.to_string()
                },
                joints,
                inverse_bind_matrices: ibms,
            });
            skin_id_map.insert(sd.element.element_id, idx);
            idx
        });
        nodes[n_idx].skin_index = skin_index;

        let mesh_name = if mesh.element.name.is_empty() {
            nodes[n_idx].name.clone()
        } else {
            mesh.element.name.to_string()
        };

        let mut tri_idx_buf = vec![0u32; (mesh.max_face_triangles * 3).max(3)];
        let has_parts = !mesh.material_parts.is_empty();
        let part_count = if has_parts {
            mesh.material_parts.len()
        } else {
            1
        };

        for p_i in 0..part_count {
            let (face_indices_vec, mat_idx) = if has_parts {
                let part = &mesh.material_parts[p_i];
                let mi = mesh
                    .materials
                    .get(part.index as usize)
                    .and_then(|m| mat_id_map.get(&m.element.element_id).copied())
                    .or_else(|| {
                        nd.materials
                            .get(part.index as usize)
                            .and_then(|m| mat_id_map.get(&m.element.element_id).copied())
                    });
                (part.face_indices.as_ref(), mi)
            } else {
                (&[][..], nd.materials.first().and_then(|m| mat_id_map.get(&m.element.element_id).copied()))
            };

            let mut vertices: Vec<Vertex3D> = Vec::new();
            let mut indices: Vec<u32> = Vec::new();

            let iter_len = if has_parts {
                face_indices_vec.len()
            } else {
                mesh.faces.len()
            };

            for fi_pos in 0..iter_len {
                let face_i = if has_parts {
                    face_indices_vec.get(fi_pos).copied().unwrap_or(0) as usize
                } else {
                    fi_pos
                };
                let Some(&face) = mesh.faces.get(face_i) else {
                    continue;
                };
                let ntris = ufbx::triangulate_face(&mut tri_idx_buf, mesh, face) as usize;
                let ncorners = ntris * 3;
                for &corner_u32 in &tri_idx_buf[..ncorners] {
                    let corner = corner_u32 as usize;
                    let pos = if mesh.vertex_position.exists {
                        let v = mesh.vertex_position[corner];
                        [v.x as f32, v.y as f32, v.z as f32]
                    } else {
                        [0.0, 0.0, 0.0]
                    };
                    let normal = if mesh.vertex_normal.exists {
                        let v = mesh.vertex_normal[corner];
                        [v.x as f32, v.y as f32, v.z as f32]
                    } else {
                        [0.0, 0.0, 0.0]
                    };
                    let uv0 = if mesh.vertex_uv.exists {
                        let v = mesh.vertex_uv[corner];
                        [v.x as f32, 1.0 - v.y as f32]
                    } else {
                        [0.0, 0.0]
                    };
                    let tangent = if mesh.vertex_tangent.exists {
                        let t = mesh.vertex_tangent[corner];
                        let tv = Vec3::new(t.x as f32, t.y as f32, t.z as f32);
                        let w = if mesh.vertex_bitangent.exists {
                            let b = mesh.vertex_bitangent[corner];
                            let bv = Vec3::new(b.x as f32, b.y as f32, b.z as f32);
                            let nv = Vec3::from_array(normal);
                            if nv.cross(tv).dot(bv) < 0.0 {
                                -1.0
                            } else {
                                1.0
                            }
                        } else {
                            1.0
                        };
                        [tv.x, tv.y, tv.z, w]
                    } else {
                        [0.0, 0.0, 0.0, 0.0]
                    };
                    let color = if mesh.vertex_color.exists {
                        let c = mesh.vertex_color[corner];
                        [c.x as f32, c.y as f32, c.z as f32, c.w as f32]
                    } else {
                        [1.0, 1.0, 1.0, 1.0]
                    };

                    let mut joints = [0u32; 4];
                    let mut weights = [0.0f32; 4];
                    if let (Some(sd), Some(&ctrl_idx)) =
                        (skin_deformer, mesh.vertex_indices.get(corner))
                    {
                        if let Some(sv) = sd.vertices.get(ctrl_idx as usize) {
                            let begin = sv.weight_begin as usize;
                            let end = (begin + sv.num_weights as usize).min(sd.weights.len());
                            let mut sum = 0.0f32;
                            for (slot, sw) in sd.weights.as_ref()[begin..end].iter().take(4).enumerate() {
                                joints[slot] = sw.cluster_index;
                                weights[slot] = sw.weight as f32;
                                sum += sw.weight as f32;
                            }
                            if sum > 1e-6 {
                                for w in &mut weights {
                                    *w /= sum;
                                }
                            }
                        }
                    }

                    indices.push(vertices.len() as u32);
                    vertices.push(Vertex3D {
                        position: pos,
                        normal,
                        tangent,
                        uv0,
                        color,
                        joints,
                        weights,
                    });
                }
            }

            if vertices.is_empty() {
                continue;
            }
            compute_missing_normals_and_tangents(&mut vertices, &indices, false);
            let bounds = SceneBounds::from_positions(vertices.iter().map(|v| v.position));
            let prim_idx = primitives.len();
            let prim_name = if part_count == 1 {
                mesh_name.clone()
            } else {
                format!("{mesh_name}_{p_i}")
            };
            primitives.push(MeshPrimitive {
                name: prim_name,
                node_index: n_idx,
                material_index: mat_idx,
                topology: PrimitiveTopologyMode::Triangles,
                vertices,
                indices,
                morph_targets: Vec::new(),
                skin_index,
                bounds,
            });
            nodes[n_idx].mesh_primitives.push(prim_idx);
        }
    }

    // Bake animation stacks into AnimationClips
    let mut animations: Vec<AnimationClip> = Vec::with_capacity(scene.anim_stacks.len());
    for (a_idx, stack) in scene.anim_stacks.iter().enumerate() {
        let Ok(baked) = ufbx::bake_anim(&scene, &stack.anim, ufbx::BakeOpts::default()) else {
            warnings.push(format!("failed to bake FBX animation stack {a_idx}"));
            continue;
        };
        let t0 = baked.playback_time_begin;
        let duration_sec = baked.playback_duration.max(0.0) as f32;
        let mut channels = Vec::new();
        for bn in &baked.nodes {
            let Some(&node_index) = node_id_map.get(&bn.element_id) else {
                continue;
            };
            if !bn.constant_translation && !bn.translation_keys.is_empty() {
                let timestamps: Vec<f32> = bn
                    .translation_keys
                    .iter()
                    .map(|k| (k.time - t0).max(0.0) as f32)
                    .collect();
                let vals: Vec<[f32; 3]> = bn
                    .translation_keys
                    .iter()
                    .map(|k| [k.value.x as f32, k.value.y as f32, k.value.z as f32])
                    .collect();
                channels.push(AnimationChannel {
                    node_index,
                    interpolation: AnimationInterpolation::Linear,
                    timestamps,
                    target: AnimationChannelTarget::Translation(vals),
                });
            }
            if !bn.constant_rotation && !bn.rotation_keys.is_empty() {
                let timestamps: Vec<f32> = bn
                    .rotation_keys
                    .iter()
                    .map(|k| (k.time - t0).max(0.0) as f32)
                    .collect();
                let vals: Vec<[f32; 4]> = bn
                    .rotation_keys
                    .iter()
                    .map(|k| {
                        Quat::from_xyzw(
                            k.value.x as f32,
                            k.value.y as f32,
                            k.value.z as f32,
                            k.value.w as f32,
                        )
                        .normalize()
                        .to_array()
                    })
                    .collect();
                channels.push(AnimationChannel {
                    node_index,
                    interpolation: AnimationInterpolation::Linear,
                    timestamps,
                    target: AnimationChannelTarget::Rotation(vals),
                });
            }
            if !bn.constant_scale && !bn.scale_keys.is_empty() {
                let timestamps: Vec<f32> = bn
                    .scale_keys
                    .iter()
                    .map(|k| (k.time - t0).max(0.0) as f32)
                    .collect();
                let vals: Vec<[f32; 3]> = bn
                    .scale_keys
                    .iter()
                    .map(|k| [k.value.x as f32, k.value.y as f32, k.value.z as f32])
                    .collect();
                channels.push(AnimationChannel {
                    node_index,
                    interpolation: AnimationInterpolation::Linear,
                    timestamps,
                    target: AnimationChannelTarget::Scale(vals),
                });
            }
        }
        animations.push(AnimationClip {
            name: if stack.element.name.is_empty() {
                format!("Anim_{a_idx}")
            } else {
                stack.element.name.to_string()
            },
            duration_sec,
            channels,
        });
    }

    Ok(Scene3D {
        format: Model3DFormat::Fbx,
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

fn ufbx_mat_to_cols(m: &ufbx::Matrix) -> [[f32; 4]; 4] {
    Mat4::from_cols_array_2d(&[
        [m.m00 as f32, m.m10 as f32, m.m20 as f32, 0.0],
        [m.m01 as f32, m.m11 as f32, m.m21 as f32, 0.0],
        [m.m02 as f32, m.m12 as f32, m.m22 as f32, 0.0],
        [m.m03 as f32, m.m13 as f32, m.m23 as f32, 1.0],
    ])
    .to_cols_array_2d()
}

fn read_external_fbx_texture(
    base_dir: &Path,
    tex: &ufbx::Texture,
    warnings: &mut Vec<String>,
) -> Option<Vec<u8>> {
    let rel = tex.relative_filename.as_ref();
    let abs = tex.filename.as_ref();
    let mut candidates = Vec::new();
    if !rel.is_empty() {
        candidates.push(base_dir.join(rel.replace('\\', "/")));
        if let Some(fname) = Path::new(&rel.replace('\\', "/")).file_name() {
            candidates.push(base_dir.join(fname));
        }
    }
    if !abs.is_empty() {
        candidates.push(Path::new(abs).to_path_buf());
        if let Some(fname) = Path::new(&abs.replace('\\', "/")).file_name() {
            candidates.push(base_dir.join(fname));
        }
    }
    for cand in candidates {
        if let Ok(b) = std::fs::read(&cand) {
            return Some(b);
        }
    }
    if !rel.is_empty() || !abs.is_empty() {
        warnings.push(format!("missing external FBX texture '{rel}' / '{abs}'"));
    }
    None
}
