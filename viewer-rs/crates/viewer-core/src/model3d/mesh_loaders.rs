use std::collections::{HashMap, HashSet};
use std::io::{BufReader, Cursor, Read};
use std::path::Path;

use base64::Engine;
use glam::{EulerRot, Mat4, Quat, Vec3};
use quick_xml::events::Event;
use quick_xml::Reader as XmlReader;

use crate::error::{Result, ViewerError};
use crate::model3d::{
    compute_missing_normals_and_tangents, make_single_root_node, AlphaMode, AnimationChannel,
    AnimationChannelTarget, AnimationClip, AnimationInterpolation, MeshPrimitive, MorphTarget,
    PbrMaterial, PrimitiveTopologyMode, Scene3D, SceneBounds, SceneNode, SceneTexture, Vertex3D,
};
use crate::sniff::Model3DFormat;

// ---------------------------------------------------------------------------
// Wavefront OBJ + MTL (tolerant with MTL-skip retry, pure-Rust & Assimp fallbacks)
// ---------------------------------------------------------------------------

pub fn load_obj(bytes: &[u8], path: &Path, title: &str) -> Result<Scene3D> {
    load_obj_with_backends(bytes, path, title, None)
}

pub fn load_obj_with_backends(
    bytes: &[u8],
    path: &Path,
    title: &str,
    assimp_path: Option<&Path>,
) -> Result<Scene3D> {
    let base_dir = path.parent().unwrap_or_else(|| Path::new("."));
    let mut warnings = Vec::new();
    let opts = tobj::LoadOptions {
        triangulate: true,
        single_index: true,
        ignore_points: true,
        ignore_lines: true,
    };

    // Strip optional UTF-8 BOM and decode lossily only if non-UTF-8 bytes exist.
    let stripped = bytes.strip_prefix(&[0xEF, 0xBB, 0xBF]).unwrap_or(bytes);
    let owned_lossy: Option<String> = match std::str::from_utf8(stripped) {
        Ok(_) => None,
        Err(_) => {
            warnings.push("OBJ contains non-UTF-8 bytes; decoded lossily".to_string());
            Some(String::from_utf8_lossy(stripped).into_owned())
        }
    };
    let obj_bytes: &[u8] = owned_lossy
        .as_deref()
        .map(str::as_bytes)
        .unwrap_or(stripped);

    // Attempt 1: tobj with .mtl loading enabled (tolerant to path slashes & non-UTF-8 .mtl).
    let mut reader = BufReader::new(Cursor::new(obj_bytes));
    let attempt1 = tobj::load_obj_buf(&mut reader, &opts, |mtl_path| {
        load_obj_mtl_tolerant(base_dir, mtl_path)
    });

    match attempt1 {
        Ok((models, mtls_res)) => {
            let (materials, textures) = match mtls_res {
                Ok(mtl_list) => build_obj_materials(mtl_list, base_dir, &mut warnings),
                Err(e) => {
                    warnings.push(format!("OBJ material load skipped ({e}); using default material"));
                    (vec![PbrMaterial::default()], Vec::new())
                }
            };
            let scene = build_obj_scene_from_tobj(models, materials, textures, title, warnings.clone());
            if scene_has_vertices(&scene) {
                return Ok(scene);
            }
            warnings.push("OBJ parser returned no geometry; trying fallback".to_string());
        }
        Err(e) => {
            warnings.push(format!(
                "OBJ load with MTL failed ({e}); retrying without MTL"
            ));
        }
    }

    // Attempt 2: strip mtllib/usemtl directives and retry tobj ignoring .mtl completely.
    let text = owned_lossy
        .as_deref()
        .unwrap_or_else(|| std::str::from_utf8(stripped).unwrap_or(""));
    let sanitized = strip_obj_mtl_directives(text);
    let mut reader2 = BufReader::new(Cursor::new(sanitized.as_bytes()));
    let attempt2 = tobj::load_obj_buf(&mut reader2, &opts, |_mtl_path| {
        Ok((Vec::new(), Default::default()))
    });
    let tobj_err_msg = match attempt2 {
        Ok((models, _)) => {
            let scene = build_obj_scene_from_tobj(
                models,
                vec![PbrMaterial::default()],
                Vec::new(),
                title,
                warnings.clone(),
            );
            if scene_has_vertices(&scene) {
                return Ok(scene);
            }
            Some("tobj returned empty geometry".to_string())
        }
        Err(e) => Some(e.to_string()),
    };
    if let Some(msg) = &tobj_err_msg {
        warnings.push(format!(
            "OBJ retry without MTL failed ({msg}); trying tolerant fallback parser"
        ));
    }

    // Attempt 3: tolerant pure-Rust line-by-line OBJ fallback (negative/OOB indices, weird faces).
    if let Ok(scene) = load_obj_tolerant(text, title, warnings.clone()) {
        if scene_has_vertices(&scene) {
            return Ok(scene);
        }
    }

    // Attempt 4: Assimp Layer B fallback if file exists on disk and Assimp is installed.
    if path.is_file() && crate::model3d::external::discover_assimp_path(assimp_path).is_some() {
        if let Ok(mut scene) =
            crate::model3d::external::load_via_assimp(path, Model3DFormat::Obj, title, assimp_path)
        {
            if scene_has_vertices(&scene) {
                warnings.push("OBJ loaded via Assimp fallback".to_string());
                scene.warnings.extend(warnings);
                return Ok(scene);
            }
        }
    }

    let detail = tobj_err_msg.unwrap_or_else(|| "no valid geometry found".to_string());
    Err(ViewerError::DecodeError(format!("OBJ parse error: {detail}")))
}

fn scene_has_vertices(scene: &Scene3D) -> bool {
    scene.primitives.iter().any(|p| !p.vertices.is_empty())
}

fn load_obj_mtl_tolerant(base_dir: &Path, mtl_path: &Path) -> tobj::MTLLoadResult {
    let raw_str = mtl_path.to_string_lossy().replace('\\', "/");
    let norm = Path::new(&raw_str);
    let data = std::fs::read(base_dir.join(mtl_path))
        .or_else(|_| std::fs::read(base_dir.join(norm)))
        .or_else(|_| {
            norm.file_name()
                .map(|n| std::fs::read(base_dir.join(n)))
                .unwrap_or_else(|| Err(std::io::Error::from(std::io::ErrorKind::NotFound)))
        })
        .map_err(|_| tobj::LoadError::OpenFileFailed)?;
    let stripped = data.strip_prefix(&[0xEF, 0xBB, 0xBF]).unwrap_or(&data);
    let lossy = match std::str::from_utf8(stripped) {
        Ok(_) => None,
        Err(_) => Some(String::from_utf8_lossy(stripped).into_owned()),
    };
    let mtl_bytes: &[u8] = lossy.as_deref().map(str::as_bytes).unwrap_or(stripped);
    let mut r = BufReader::new(Cursor::new(mtl_bytes));
    tobj::load_mtl_buf(&mut r)
}

fn strip_obj_mtl_directives(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for line in text.lines() {
        let trimmed = line.trim_start();
        let lower_prefix_is_mtl = trimmed
            .split_whitespace()
            .next()
            .is_some_and(|kw| kw.eq_ignore_ascii_case("mtllib") || kw.eq_ignore_ascii_case("usemtl"));
        if !lower_prefix_is_mtl {
            out.push_str(line);
            out.push('\n');
        }
    }
    out
}

fn build_obj_materials(
    mtl_list: Vec<tobj::Material>,
    base_dir: &Path,
    warnings: &mut Vec<String>,
) -> (Vec<PbrMaterial>, Vec<SceneTexture>) {
    let mut textures: Vec<SceneTexture> = Vec::new();
    let mut tex_cache: HashMap<(String, bool), usize> = HashMap::new();
    let mut load_tex = |rel: &str, srgb: bool| -> Option<usize> {
        let key = (rel.to_string(), srgb);
        if let Some(&idx) = tex_cache.get(&key) {
            return Some(idx);
        }
        let cleaned = rel.trim().replace('\\', "/");
        let full = base_dir.join(&cleaned);
        let bytes = std::fs::read(&full).ok().or_else(|| {
            Path::new(&cleaned)
                .file_name()
                .and_then(|n| std::fs::read(base_dir.join(n)).ok())
        });
        let Some(data) = bytes else {
            warnings.push(format!("missing OBJ texture '{cleaned}'"));
            return None;
        };
        match SceneTexture::from_encoded_bytes(cleaned.clone(), &data, srgb) {
            Ok(st) => {
                let idx = textures.len();
                textures.push(st);
                tex_cache.insert(key, idx);
                Some(idx)
            }
            Err(e) => {
                warnings.push(e.to_string());
                None
            }
        }
    };

    let mut materials: Vec<PbrMaterial> = Vec::with_capacity(mtl_list.len().max(1));
    for mtl in mtl_list {
        let mut pbr = PbrMaterial {
            name: mtl.name,
            ..PbrMaterial::default()
        };
        if let Some(d) = mtl.diffuse {
            pbr.base_color_factor = [d[0], d[1], d[2], 1.0];
        }
        if let Some(alpha) = mtl.dissolve {
            pbr.base_color_factor[3] = alpha.clamp(0.0, 1.0);
            if alpha < 0.999 {
                pbr.alpha_mode = AlphaMode::Blend;
            }
        }
        if let Some(em) = mtl.emissive {
            pbr.emissive_factor = em;
        }
        if let Some(ns) = mtl.shininess {
            pbr.roughness_factor = (2.0 / (ns.max(0.0) + 2.0)).sqrt().clamp(0.04, 1.0);
        }
        if let Some(pm) = mtl.unknown_param.get("Pm").and_then(|v| v.parse::<f32>().ok()) {
            pbr.metallic_factor = pm.clamp(0.0, 1.0);
        }
        if let Some(pr) = mtl.unknown_param.get("Pr").and_then(|v| v.parse::<f32>().ok()) {
            pbr.roughness_factor = pr.clamp(0.04, 1.0);
        }
        if let Some(t) = &mtl.diffuse_texture {
            pbr.base_color_texture = load_tex(t, true);
        }
        if let Some(t) = &mtl.normal_texture {
            pbr.normal_texture = load_tex(t, false);
        } else if let Some(t) = mtl
            .unknown_param
            .get("map_Bump")
            .or_else(|| mtl.unknown_param.get("bump"))
        {
            pbr.normal_texture = load_tex(t, false);
        }
        if let Some(t) = &mtl.shininess_texture {
            pbr.metallic_roughness_texture = load_tex(t, false);
        } else if let Some(t) = mtl
            .unknown_param
            .get("map_Pr")
            .or_else(|| mtl.unknown_param.get("map_Pm"))
        {
            pbr.metallic_roughness_texture = load_tex(t, false);
        }
        materials.push(pbr);
    }
    if materials.is_empty() {
        materials.push(PbrMaterial::default());
    }
    (materials, textures)
}

fn build_obj_scene_from_tobj(
    models: Vec<tobj::Model>,
    materials: Vec<PbrMaterial>,
    textures: Vec<SceneTexture>,
    title: &str,
    warnings: Vec<String>,
) -> Scene3D {
    let mat_count = materials.len();
    let mut primitives = Vec::with_capacity(models.len());
    for model in models {
        let m = model.mesh;
        let vcount = m.positions.len() / 3;
        if vcount == 0 {
            continue;
        }
        let has_n = m.normals.len() >= vcount * 3;
        let has_uv = m.texcoords.len() >= vcount * 2;
        let has_col = m.vertex_color.len() >= vcount * 3;
        let mut vertices = Vec::with_capacity(vcount);
        for i in 0..vcount {
            vertices.push(Vertex3D {
                position: [m.positions[i * 3], m.positions[i * 3 + 1], m.positions[i * 3 + 2]],
                normal: if has_n {
                    [m.normals[i * 3], m.normals[i * 3 + 1], m.normals[i * 3 + 2]]
                } else {
                    [0.0, 0.0, 0.0]
                },
                uv0: if has_uv {
                    [m.texcoords[i * 2], 1.0 - m.texcoords[i * 2 + 1]]
                } else {
                    [0.0, 0.0]
                },
                color: if has_col {
                    [
                        m.vertex_color[i * 3],
                        m.vertex_color[i * 3 + 1],
                        m.vertex_color[i * 3 + 2],
                        1.0,
                    ]
                } else {
                    [1.0, 1.0, 1.0, 1.0]
                },
                ..Vertex3D::default()
            });
        }
        let indices = m.indices;
        compute_missing_normals_and_tangents(&mut vertices, &indices, true);
        let bounds = SceneBounds::from_positions(vertices.iter().map(|v| v.position));
        let material_index = m
            .material_id
            .filter(|&id| id < mat_count)
            .or(Some(0));
        primitives.push(MeshPrimitive {
            name: if model.name.is_empty() {
                format!("Object_{}", primitives.len())
            } else {
                model.name
            },
            node_index: 0,
            material_index,
            topology: PrimitiveTopologyMode::Triangles,
            vertices,
            indices,
            morph_targets: Vec::new(),
            skin_index: None,
            bounds,
        });
    }

    let nodes = make_single_root_node(title, primitives.len());
    Scene3D {
        format: Model3DFormat::Obj,
        title: title.to_string(),
        nodes,
        roots: vec![0],
        primitives,
        materials,
        textures,
        skins: Vec::new(),
        animations: Vec::new(),
        bounds: SceneBounds::default(),
        stats: Default::default(),
        warnings,
    }
}

/// Tolerant line-by-line pure-Rust OBJ parser handling negative/out-of-range indices,
/// malformed lines, trailing `//`, optional vertex colors, and missing `.mtl` files.
fn load_obj_tolerant(text: &str, title: &str, mut warnings: Vec<String>) -> Result<Scene3D> {
    let mut positions: Vec<[f32; 3]> = Vec::new();
    let mut colors: Vec<Option<[f32; 3]>> = Vec::new();
    let mut texcoords: Vec<[f32; 2]> = Vec::new();
    let mut normals: Vec<[f32; 3]> = Vec::new();

    let mut cur_name = String::new();
    let mut cur_verts: Vec<Vertex3D> = Vec::new();
    let mut cur_indices: Vec<u32> = Vec::new();
    let mut cur_dedup: HashMap<(usize, Option<usize>, Option<usize>), u32> = HashMap::new();
    let mut primitives: Vec<MeshPrimitive> = Vec::new();
    let mut skipped_faces = 0usize;

    let flush_group = |name: &mut String,
                       verts: &mut Vec<Vertex3D>,
                       idxs: &mut Vec<u32>,
                       dedup: &mut HashMap<(usize, Option<usize>, Option<usize>), u32>,
                       prims: &mut Vec<MeshPrimitive>| {
        if !verts.is_empty() && idxs.len() >= 3 {
            compute_missing_normals_and_tangents(verts, idxs, true);
            let bounds = SceneBounds::from_positions(verts.iter().map(|v| v.position));
            let pname = if name.is_empty() {
                format!("Object_{}", prims.len())
            } else {
                std::mem::take(name)
            };
            prims.push(MeshPrimitive {
                name: pname,
                node_index: 0,
                material_index: Some(0),
                topology: PrimitiveTopologyMode::Triangles,
                vertices: std::mem::take(verts),
                indices: std::mem::take(idxs),
                morph_targets: Vec::new(),
                skin_index: None,
                bounds,
            });
        } else {
            verts.clear();
            idxs.clear();
        }
        dedup.clear();
    };

    let resolve_idx = |raw: &str, len: usize| -> Option<usize> {
        let idx = raw.trim().parse::<isize>().ok()?;
        if idx > 0 {
            let i = (idx - 1) as usize;
            (i < len).then_some(i)
        } else if idx < 0 {
            let resolved = (len as isize).checked_add(idx)?;
            if resolved >= 0 && (resolved as usize) < len {
                Some(resolved as usize)
            } else {
                None
            }
        } else {
            None
        }
    };

    for line in text.lines() {
        let no_comment = line.split('#').next().unwrap_or("").trim();
        if no_comment.is_empty() {
            continue;
        }
        let mut parts = no_comment.split_whitespace();
        let Some(kw) = parts.next() else {
            continue;
        };
        match kw {
            "v" => {
                let vals: Vec<f32> = parts
                    .flat_map(|t| t.split(','))
                    .filter(|s| !s.is_empty())
                    .filter_map(|s| s.parse::<f32>().ok())
                    .collect();
                if vals.len() >= 3 && vals[0].is_finite() && vals[1].is_finite() && vals[2].is_finite() {
                    positions.push([vals[0], vals[1], vals[2]]);
                    if vals.len() >= 6 && vals[3].is_finite() && vals[4].is_finite() && vals[5].is_finite() {
                        colors.push(Some([
                            vals[3].clamp(0.0, 1.0),
                            vals[4].clamp(0.0, 1.0),
                            vals[5].clamp(0.0, 1.0),
                        ]));
                    } else {
                        colors.push(None);
                    }
                }
            }
            "vt" => {
                let vals: Vec<f32> = parts
                    .flat_map(|t| t.split(','))
                    .filter(|s| !s.is_empty())
                    .filter_map(|s| s.parse::<f32>().ok())
                    .collect();
                if !vals.is_empty() {
                    let u = if vals[0].is_finite() { vals[0] } else { 0.0 };
                    let v = vals.get(1).copied().filter(|x| x.is_finite()).unwrap_or(0.0);
                    texcoords.push([u, v]);
                }
            }
            "vn" => {
                let vals: Vec<f32> = parts
                    .flat_map(|t| t.split(','))
                    .filter(|s| !s.is_empty())
                    .filter_map(|s| s.parse::<f32>().ok())
                    .collect();
                if vals.len() >= 3 && vals[0].is_finite() && vals[1].is_finite() && vals[2].is_finite() {
                    normals.push([vals[0], vals[1], vals[2]]);
                }
            }
            "o" | "g" => {
                let next_name = parts.collect::<Vec<_>>().join(" ");
                flush_group(
                    &mut cur_name,
                    &mut cur_verts,
                    &mut cur_indices,
                    &mut cur_dedup,
                    &mut primitives,
                );
                cur_name = next_name;
            }
            "f" => {
                let mut poly: Vec<u32> = Vec::new();
                for tok in parts {
                    let mut segs = tok.split('/');
                    let Some(v_raw) = segs.next() else {
                        continue;
                    };
                    let Some(vi) = resolve_idx(v_raw, positions.len()) else {
                        continue;
                    };
                    let vti = segs
                        .next()
                        .filter(|s| !s.is_empty())
                        .and_then(|s| resolve_idx(s, texcoords.len()));
                    let vni = segs
                        .next()
                        .filter(|s| !s.is_empty())
                        .and_then(|s| resolve_idx(s, normals.len()));
                    let key = (vi, vti, vni);
                    let out_idx = if let Some(&existing) = cur_dedup.get(&key) {
                        existing
                    } else {
                        let idx = cur_verts.len() as u32;
                        let pos = positions[vi];
                        let nrm = vni.map(|i| normals[i]).unwrap_or([0.0, 0.0, 0.0]);
                        let uv = vti
                            .map(|i| [texcoords[i][0], 1.0 - texcoords[i][1]])
                            .unwrap_or([0.0, 0.0]);
                        let col = colors
                            .get(vi)
                            .and_then(|c| *c)
                            .map(|c| [c[0], c[1], c[2], 1.0])
                            .unwrap_or([1.0, 1.0, 1.0, 1.0]);
                        cur_verts.push(Vertex3D {
                            position: pos,
                            normal: nrm,
                            uv0: uv,
                            color: col,
                            ..Vertex3D::default()
                        });
                        cur_dedup.insert(key, idx);
                        idx
                    };
                    poly.push(out_idx);
                }
                if poly.len() >= 3 {
                    fan_triangulate(&poly, &mut cur_indices);
                } else {
                    skipped_faces += 1;
                }
            }
            _ => {}
        }
    }

    flush_group(
        &mut cur_name,
        &mut cur_verts,
        &mut cur_indices,
        &mut cur_dedup,
        &mut primitives,
    );

    if skipped_faces > 0 {
        warnings.push(format!("OBJ fallback skipped {skipped_faces} malformed/out-of-range faces"));
    }
    if primitives.is_empty() {
        return Err(ViewerError::DecodeError(
            "OBJ fallback found no valid faces".to_string(),
        ));
    }

    let nodes = make_single_root_node(title, primitives.len());
    Ok(Scene3D {
        format: Model3DFormat::Obj,
        title: title.to_string(),
        nodes,
        roots: vec![0],
        primitives,
        materials: vec![PbrMaterial::default()],
        textures: Vec::new(),
        skins: Vec::new(),
        animations: Vec::new(),
        bounds: SceneBounds::default(),
        stats: Default::default(),
        warnings,
    })
}

// ---------------------------------------------------------------------------
// STL (binary & ASCII via stl_io)
// ---------------------------------------------------------------------------

pub fn load_stl(bytes: &[u8], title: &str) -> Result<Scene3D> {
    let mut cursor = Cursor::new(bytes);
    let mesh = stl_io::read_stl(&mut cursor)
        .map_err(|e| ViewerError::DecodeError(format!("STL parse error: {e}")))?;
    let mut vertices = Vec::with_capacity(mesh.faces.len() * 3);
    for face in &mesh.faces {
        let fn_raw = Vec3::new(face.normal[0], face.normal[1], face.normal[2]);
        let normal = if fn_raw.length_squared() > 1e-8 {
            fn_raw.normalize().to_array()
        } else {
            [0.0, 0.0, 0.0]
        };
        for &vi in &face.vertices {
            let v = mesh.vertices[vi];
            vertices.push(Vertex3D {
                position: [v[0], v[1], v[2]],
                normal,
                ..Vertex3D::default()
            });
        }
    }
    compute_missing_normals_and_tangents(&mut vertices, &[], false);
    let bounds = SceneBounds::from_positions(vertices.iter().map(|v| v.position));
    let primitives = vec![MeshPrimitive {
        name: title.to_string(),
        node_index: 0,
        material_index: Some(0),
        topology: PrimitiveTopologyMode::Triangles,
        vertices,
        indices: Vec::new(),
        morph_targets: Vec::new(),
        skin_index: None,
        bounds,
    }];
    Ok(Scene3D {
        format: Model3DFormat::Stl,
        title: title.to_string(),
        nodes: make_single_root_node(title, 1),
        roots: vec![0],
        primitives,
        materials: vec![PbrMaterial::default()],
        textures: Vec::new(),
        skins: Vec::new(),
        animations: Vec::new(),
        bounds: SceneBounds::default(),
        stats: Default::default(),
        warnings: Vec::new(),
    })
}

// ---------------------------------------------------------------------------
// PLY (ASCII + binary_little_endian + binary_big_endian, Mesh & Point Cloud)
// ---------------------------------------------------------------------------

#[derive(Clone, Copy)]
enum PlyEncoding {
    Ascii,
    BinaryLe,
    BinaryBe,
}

#[derive(Clone, Copy)]
enum PlyScalar {
    I8,
    U8,
    I16,
    U16,
    I32,
    U32,
    F32,
    F64,
}

impl PlyScalar {
    fn from_name(s: &str) -> Option<Self> {
        match s {
            "char" | "int8" => Some(Self::I8),
            "uchar" | "uint8" => Some(Self::U8),
            "short" | "int16" => Some(Self::I16),
            "ushort" | "uint16" => Some(Self::U16),
            "int" | "int32" => Some(Self::I32),
            "uint" | "uint32" => Some(Self::U32),
            "float" | "float32" => Some(Self::F32),
            "double" | "float64" => Some(Self::F64),
            _ => None,
        }
    }

    fn size(self) -> usize {
        match self {
            Self::I8 | Self::U8 => 1,
            Self::I16 | Self::U16 => 2,
            Self::I32 | Self::U32 | Self::F32 => 4,
            Self::F64 => 8,
        }
    }

    fn read_bin(self, data: &[u8], pos: &mut usize, be: bool) -> Result<(f64, u64)> {
        let sz = self.size();
        let slice = data
            .get(*pos..*pos + sz)
            .ok_or_else(|| ViewerError::DecodeError("PLY unexpected EOF".to_string()))?;
        *pos += sz;
        let val = match self {
            Self::I8 => (slice[0] as i8) as f64,
            Self::U8 => slice[0] as f64,
            Self::I16 => {
                let b: [u8; 2] = slice.try_into().unwrap();
                (if be { i16::from_be_bytes(b) } else { i16::from_le_bytes(b) }) as f64
            }
            Self::U16 => {
                let b: [u8; 2] = slice.try_into().unwrap();
                (if be { u16::from_be_bytes(b) } else { u16::from_le_bytes(b) }) as f64
            }
            Self::I32 => {
                let b: [u8; 4] = slice.try_into().unwrap();
                (if be { i32::from_be_bytes(b) } else { i32::from_le_bytes(b) }) as f64
            }
            Self::U32 => {
                let b: [u8; 4] = slice.try_into().unwrap();
                let u = if be { u32::from_be_bytes(b) } else { u32::from_le_bytes(b) };
                return Ok((u as f64, u as u64));
            }
            Self::F32 => {
                let b: [u8; 4] = slice.try_into().unwrap();
                (if be { f32::from_be_bytes(b) } else { f32::from_le_bytes(b) }) as f64
            }
            Self::F64 => {
                let b: [u8; 8] = slice.try_into().unwrap();
                if be { f64::from_be_bytes(b) } else { f64::from_le_bytes(b) }
            }
        };
        Ok((val, val.max(0.0) as u64))
    }
}

enum PlyProp {
    Scalar { name: String, ty: PlyScalar },
    List { count_ty: PlyScalar, item_ty: PlyScalar },
}

struct PlyElement {
    name: String,
    count: usize,
    props: Vec<PlyProp>,
}

pub fn load_ply(bytes: &[u8], title: &str) -> Result<Scene3D> {
    let header_end = find_ply_header_end(bytes)
        .ok_or_else(|| ViewerError::DecodeError("PLY missing end_header".to_string()))?;
    let header_str = std::str::from_utf8(&bytes[..header_end])
        .map_err(|e| ViewerError::DecodeError(format!("PLY header UTF-8 error: {e}")))?;

    let mut encoding = PlyEncoding::Ascii;
    let mut elements: Vec<PlyElement> = Vec::new();
    for line in header_str.lines() {
        let mut parts = line.split_whitespace();
        let Some(kw) = parts.next() else {
            continue;
        };
        match kw {
            "format" => match parts.next().unwrap_or("") {
                "ascii" => encoding = PlyEncoding::Ascii,
                "binary_little_endian" => encoding = PlyEncoding::BinaryLe,
                "binary_big_endian" => encoding = PlyEncoding::BinaryBe,
                other => {
                    return Err(ViewerError::DecodeError(format!(
                        "unsupported PLY format '{other}'"
                    )))
                }
            },
            "element" => {
                let name = parts.next().unwrap_or("").to_string();
                let count = parts
                    .next()
                    .and_then(|s| s.parse::<usize>().ok())
                    .unwrap_or(0);
                elements.push(PlyElement {
                    name,
                    count,
                    props: Vec::new(),
                });
            }
            "property" => {
                let Some(cur) = elements.last_mut() else {
                    continue;
                };
                let first = parts.next().unwrap_or("");
                if first == "list" {
                    let count_ty = parts
                        .next()
                        .and_then(PlyScalar::from_name)
                        .ok_or_else(|| ViewerError::DecodeError("PLY invalid list count type".into()))?;
                    let item_ty = parts
                        .next()
                        .and_then(PlyScalar::from_name)
                        .ok_or_else(|| ViewerError::DecodeError("PLY invalid list item type".into()))?;
                    let _name = parts.next();
                    cur.props.push(PlyProp::List {
                        count_ty,
                        item_ty,
                    });
                } else if let Some(ty) = PlyScalar::from_name(first) {
                    let name = parts.next().unwrap_or("").to_string();
                    cur.props.push(PlyProp::Scalar { name, ty });
                }
            }
            _ => {}
        }
    }

    let body = &bytes[header_end..];
    let mut vertices: Vec<Vertex3D> = Vec::new();
    let mut indices: Vec<u32> = Vec::new();

    match encoding {
        PlyEncoding::Ascii => {
            let body_str = std::str::from_utf8(body)
                .map_err(|e| ViewerError::DecodeError(format!("PLY ASCII body error: {e}")))?;
            let mut lines = body_str.lines().filter(|l| !l.trim().is_empty());
            for elem in &elements {
                for _ in 0..elem.count {
                    let Some(line) = lines.next() else {
                        break;
                    };
                    let tokens: Vec<&str> = line.split_whitespace().collect();
                    let mut ti = 0usize;
                    if elem.name == "vertex" {
                        let mut v = Vertex3D::default();
                        let mut col_is_u8 = false;
                        for prop in &elem.props {
                            match prop {
                                PlyProp::Scalar { name, ty } => {
                                    let val = tokens
                                        .get(ti)
                                        .and_then(|s| s.parse::<f64>().ok())
                                        .unwrap_or(0.0);
                                    ti += 1;
                                    apply_ply_vertex_prop(
                                        &mut v,
                                        name,
                                        *ty,
                                        val,
                                        &mut col_is_u8,
                                    );
                                }
                                PlyProp::List { .. } => {
                                    let cnt = tokens
                                        .get(ti)
                                        .and_then(|s| s.parse::<usize>().ok())
                                        .unwrap_or(0);
                                    ti += 1 + cnt;
                                }
                            }
                        }
                        vertices.push(v);
                    } else if elem.name == "face" {
                        for prop in &elem.props {
                            match prop {
                                PlyProp::List { .. } => {
                                    let cnt = tokens
                                        .get(ti)
                                        .and_then(|s| s.parse::<usize>().ok())
                                        .unwrap_or(0);
                                    ti += 1;
                                    let mut poly = Vec::with_capacity(cnt);
                                    for _ in 0..cnt {
                                        if let Some(id) = tokens.get(ti).and_then(|s| s.parse::<u32>().ok()) {
                                            poly.push(id);
                                        }
                                        ti += 1;
                                    }
                                    fan_triangulate(&poly, &mut indices);
                                }
                                PlyProp::Scalar { .. } => {
                                    ti += 1;
                                }
                            }
                        }
                    }
                }
            }
        }
        PlyEncoding::BinaryLe | PlyEncoding::BinaryBe => {
            let be = matches!(encoding, PlyEncoding::BinaryBe);
            let mut pos = 0usize;
            // Skip any single leading newline left right after `end_header`
            if let Some(&b'\r') = body.get(pos) {
                pos += 1;
            }
            if let Some(&b'\n') = body.get(pos) {
                pos += 1;
            }
            for elem in &elements {
                for _ in 0..elem.count {
                    if elem.name == "vertex" {
                        let mut v = Vertex3D::default();
                        let mut col_is_u8 = false;
                        for prop in &elem.props {
                            match prop {
                                PlyProp::Scalar { name, ty } => {
                                    let (val, _) = ty.read_bin(body, &mut pos, be)?;
                                    apply_ply_vertex_prop(
                                        &mut v,
                                        name,
                                        *ty,
                                        val,
                                        &mut col_is_u8,
                                    );
                                }
                                PlyProp::List {
                                    count_ty, item_ty, ..
                                } => {
                                    let (_, cnt) = count_ty.read_bin(body, &mut pos, be)?;
                                    for _ in 0..cnt {
                                        let _ = item_ty.read_bin(body, &mut pos, be)?;
                                    }
                                }
                            }
                        }
                        vertices.push(v);
                    } else if elem.name == "face" {
                        for prop in &elem.props {
                            match prop {
                                PlyProp::List {
                                    count_ty, item_ty, ..
                                } => {
                                    let (_, cnt) = count_ty.read_bin(body, &mut pos, be)?;
                                    let mut poly = Vec::with_capacity(cnt as usize);
                                    for _ in 0..cnt {
                                        let (_, id) = item_ty.read_bin(body, &mut pos, be)?;
                                        poly.push(id as u32);
                                    }
                                    fan_triangulate(&poly, &mut indices);
                                }
                                PlyProp::Scalar { ty, .. } => {
                                    let _ = ty.read_bin(body, &mut pos, be)?;
                                }
                            }
                        }
                    } else {
                        for prop in &elem.props {
                            match prop {
                                PlyProp::Scalar { ty, .. } => {
                                    let _ = ty.read_bin(body, &mut pos, be)?;
                                }
                                PlyProp::List {
                                    count_ty, item_ty, ..
                                } => {
                                    let (_, cnt) = count_ty.read_bin(body, &mut pos, be)?;
                                    for _ in 0..cnt {
                                        let _ = item_ty.read_bin(body, &mut pos, be)?;
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    let topology = if indices.is_empty() {
        PrimitiveTopologyMode::Points
    } else {
        compute_missing_normals_and_tangents(&mut vertices, &indices, true);
        PrimitiveTopologyMode::Triangles
    };
    let bounds = SceneBounds::from_positions(vertices.iter().map(|v| v.position));
    let primitives = vec![MeshPrimitive {
        name: title.to_string(),
        node_index: 0,
        material_index: Some(0),
        topology,
        vertices,
        indices,
        morph_targets: Vec::new(),
        skin_index: None,
        bounds,
    }];
    Ok(Scene3D {
        format: Model3DFormat::Ply,
        title: title.to_string(),
        nodes: make_single_root_node(title, 1),
        roots: vec![0],
        primitives,
        materials: vec![PbrMaterial::default()],
        textures: Vec::new(),
        skins: Vec::new(),
        animations: Vec::new(),
        bounds: SceneBounds::default(),
        stats: Default::default(),
        warnings: Vec::new(),
    })
}

fn find_ply_header_end(bytes: &[u8]) -> Option<usize> {
    let needle = b"end_header";
    let search = &bytes[..bytes.len().min(65536)];
    let idx = search.windows(needle.len()).position(|w| w == needle)?;
    let mut end = idx + needle.len();
    if end < bytes.len() && bytes[end] == b'\r' {
        end += 1;
    }
    if end < bytes.len() && bytes[end] == b'\n' {
        end += 1;
    }
    Some(end)
}

fn apply_ply_vertex_prop(
    v: &mut Vertex3D,
    name: &str,
    ty: PlyScalar,
    val: f64,
    col_is_u8: &mut bool,
) {
    let norm_color = |x: f64, t: PlyScalar| -> f32 {
        match t {
            PlyScalar::U8 | PlyScalar::I8 => (x / 255.0).clamp(0.0, 1.0) as f32,
            PlyScalar::U16 | PlyScalar::I16 => (x / 65535.0).clamp(0.0, 1.0) as f32,
            _ => x.clamp(0.0, 1.0) as f32,
        }
    };
    match name {
        "x" => v.position[0] = val as f32,
        "y" => v.position[1] = val as f32,
        "z" => v.position[2] = val as f32,
        "nx" => v.normal[0] = val as f32,
        "ny" => v.normal[1] = val as f32,
        "nz" => v.normal[2] = val as f32,
        "s" | "u" | "texture_u" => v.uv0[0] = val as f32,
        "t" | "v" | "texture_v" => v.uv0[1] = 1.0 - val as f32,
        "red" | "r" | "diffuse_red" => {
            *col_is_u8 = matches!(ty, PlyScalar::U8);
            v.color[0] = norm_color(val, ty);
        }
        "green" | "g" | "diffuse_green" => v.color[1] = norm_color(val, ty),
        "blue" | "b" | "diffuse_blue" => v.color[2] = norm_color(val, ty),
        "alpha" | "a" => v.color[3] = norm_color(val, ty),
        _ => {}
    }
}

fn fan_triangulate(poly: &[u32], out: &mut Vec<u32>) {
    if poly.len() < 3 {
        return;
    }
    for i in 1..(poly.len() - 1) {
        out.push(poly[0]);
        out.push(poly[i]);
        out.push(poly[i + 1]);
    }
}

// ---------------------------------------------------------------------------
// 3MF (ZIP containing 3D/3dmodel.model XML)
// ---------------------------------------------------------------------------

pub fn load_3mf(bytes: &[u8], title: &str) -> Result<Scene3D> {
    let mut zip = zip::ZipArchive::new(Cursor::new(bytes))
        .map_err(|e| ViewerError::DecodeError(format!("3MF ZIP error: {e}")))?;
    let mut model_xml = Vec::new();
    let mut found = false;
    for i in 0..zip.len() {
        let Ok(mut entry) = zip.by_index(i) else {
            continue;
        };
        let norm = entry.name().replace('\\', "/").to_ascii_lowercase();
        if norm == "3d/3dmodel.model" || norm.ends_with(".model") {
            entry
                .read_to_end(&mut model_xml)
                .map_err(|e| ViewerError::DecodeError(format!("3MF XML read error: {e}")))?;
            found = true;
            break;
        }
    }
    if !found {
        return Err(ViewerError::DecodeError(
            "3MF archive missing 3D/3dmodel.model".to_string(),
        ));
    }

    let mut reader = XmlReader::from_reader(Cursor::new(&model_xml));
    reader.config_mut().trim_text(true);
    let mut buf = Vec::new();

    let mut materials: Vec<PbrMaterial> = Vec::new();
    let mut basemat_map: HashMap<(u32, usize), usize> = HashMap::new();
    let mut cur_res_id: u32 = 0;
    let mut cur_base_idx: usize = 0;

    let mut obj_verts: Vec<[f32; 3]> = Vec::new();
    let mut obj_tris: Vec<(usize, usize, usize, Option<usize>)> = Vec::new();
    let mut obj_name = String::new();
    let mut obj_default_mat: Option<usize> = None;
    let mut primitives: Vec<MeshPrimitive> = Vec::new();

    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(e)) | Ok(Event::Empty(e)) => {
                let local = e.name().local_name();
                match local.as_ref() {
                    b"basematerials" => {
                        cur_base_idx = 0;
                        for attr in e.attributes().flatten() {
                            if attr.key.local_name().as_ref() == b"id" {
                                cur_res_id = attr_str(&reader, &attr).parse().unwrap_or(0);
                            }
                        }
                    }
                    b"base" => {
                        let mut name = format!("Material_{}", materials.len());
                        let mut color = [0.82f32, 0.82, 0.84, 1.0];
                        for attr in e.attributes().flatten() {
                            match attr.key.local_name().as_ref() {
                                b"name" => name = attr_str(&reader, &attr),
                                b"displaycolor" => {
                                    if let Some(c) = parse_hex_rgba(&attr_str(&reader, &attr)) {
                                        color = c;
                                    }
                                }
                                _ => {}
                            }
                        }
                        let m_idx = materials.len();
                        materials.push(PbrMaterial {
                            name,
                            base_color_factor: color,
                            ..PbrMaterial::default()
                        });
                        basemat_map.insert((cur_res_id, cur_base_idx), m_idx);
                        cur_base_idx += 1;
                    }
                    b"object" => {
                        obj_verts.clear();
                        obj_tris.clear();
                        obj_name = format!("Object_{}", primitives.len());
                        obj_default_mat = None;
                        let mut pid = 0u32;
                        let mut pindex = 0usize;
                        let mut has_pid = false;
                        for attr in e.attributes().flatten() {
                            match attr.key.local_name().as_ref() {
                                b"name" => obj_name = attr_str(&reader, &attr),
                                b"pid" => {
                                    pid = attr_str(&reader, &attr).parse().unwrap_or(0);
                                    has_pid = true;
                                }
                                b"pindex" => {
                                    pindex = attr_str(&reader, &attr).parse().unwrap_or(0);
                                }
                                _ => {}
                            }
                        }
                        if has_pid {
                            obj_default_mat = basemat_map.get(&(pid, pindex)).copied();
                        }
                    }
                    b"vertex" => {
                        let (mut x, mut y, mut z) = (0.0f32, 0.0f32, 0.0f32);
                        for attr in e.attributes().flatten() {
                            match attr.key.local_name().as_ref() {
                                b"x" => x = attr_str(&reader, &attr).parse().unwrap_or(0.0),
                                b"y" => y = attr_str(&reader, &attr).parse().unwrap_or(0.0),
                                b"z" => z = attr_str(&reader, &attr).parse().unwrap_or(0.0),
                                _ => {}
                            }
                        }
                        // Convert 3MF Z-up to Y-up
                        obj_verts.push([x, z, -y]);
                    }
                    b"triangle" => {
                        let (mut v1, mut v2, mut v3) = (0usize, 0usize, 0usize);
                        let mut pid: Option<u32> = None;
                        let mut p1: usize = 0;
                        for attr in e.attributes().flatten() {
                            match attr.key.local_name().as_ref() {
                                b"v1" => v1 = attr_str(&reader, &attr).parse().unwrap_or(0),
                                b"v2" => v2 = attr_str(&reader, &attr).parse().unwrap_or(0),
                                b"v3" => v3 = attr_str(&reader, &attr).parse().unwrap_or(0),
                                b"pid" => pid = attr_str(&reader, &attr).parse().ok(),
                                b"p1" => p1 = attr_str(&reader, &attr).parse().unwrap_or(0),
                                _ => {}
                            }
                        }
                        let m = pid
                            .and_then(|p| basemat_map.get(&(p, p1)).copied())
                            .or(obj_default_mat);
                        obj_tris.push((v1, v2, v3, m));
                    }
                    _ => {}
                }
            }
            Ok(Event::End(e)) if e.name().local_name().as_ref() == b"object" => {
                if !obj_tris.is_empty() {
                    let mut vertices = Vec::with_capacity(obj_tris.len() * 3);
                    for &(i0, i1, i2, mat_opt) in &obj_tris {
                        if let (Some(&p0), Some(&p1), Some(&p2)) =
                            (obj_verts.get(i0), obj_verts.get(i1), obj_verts.get(i2))
                        {
                            let col = mat_opt
                                .and_then(|mi| materials.get(mi))
                                .map(|m| m.base_color_factor)
                                .unwrap_or([1.0, 1.0, 1.0, 1.0]);
                            for p in [p0, p1, p2] {
                                vertices.push(Vertex3D {
                                    position: p,
                                    normal: [0.0, 0.0, 0.0],
                                    color: col,
                                    ..Vertex3D::default()
                                });
                            }
                        }
                    }
                    compute_missing_normals_and_tangents(&mut vertices, &[], false);
                    let bounds = SceneBounds::from_positions(vertices.iter().map(|v| v.position));
                    primitives.push(MeshPrimitive {
                        name: std::mem::take(&mut obj_name),
                        node_index: 0,
                        material_index: obj_default_mat.or(Some(0)),
                        topology: PrimitiveTopologyMode::Triangles,
                        vertices,
                        indices: Vec::new(),
                        morph_targets: Vec::new(),
                        skin_index: None,
                        bounds,
                    });
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => {
                return Err(ViewerError::DecodeError(format!("3MF XML parse error: {e}")));
            }
            _ => {}
        }
        buf.clear();
    }

    if materials.is_empty() {
        materials.push(PbrMaterial::default());
    }
    let nodes = make_single_root_node(title, primitives.len());
    Ok(Scene3D {
        format: Model3DFormat::ThreeMf,
        title: title.to_string(),
        nodes,
        roots: vec![0],
        primitives,
        materials,
        textures: Vec::new(),
        skins: Vec::new(),
        animations: Vec::new(),
        bounds: SceneBounds::default(),
        stats: Default::default(),
        warnings: Vec::new(),
    })
}

// ---------------------------------------------------------------------------
// AMF (XML direct or ZIP containing .amf/.xml)
// ---------------------------------------------------------------------------

pub fn load_amf(bytes: &[u8], title: &str) -> Result<Scene3D> {
    let xml_bytes: Vec<u8> = if bytes.starts_with(b"PK\x03\x04") {
        let mut zip = zip::ZipArchive::new(Cursor::new(bytes))
            .map_err(|e| ViewerError::DecodeError(format!("AMF ZIP error: {e}")))?;
        let mut extracted = Vec::new();
        for i in 0..zip.len() {
            let Ok(mut entry) = zip.by_index(i) else {
                continue;
            };
            let lower = entry.name().to_ascii_lowercase();
            if lower.ends_with(".amf") || lower.ends_with(".xml") {
                entry
                    .read_to_end(&mut extracted)
                    .map_err(|e| ViewerError::DecodeError(format!("AMF ZIP entry read: {e}")))?;
                break;
            }
        }
        if extracted.is_empty() {
            return Err(ViewerError::DecodeError(
                "AMF ZIP missing .amf/.xml entry".to_string(),
            ));
        }
        extracted
    } else {
        bytes.to_vec()
    };

    let mut reader = XmlReader::from_reader(Cursor::new(&xml_bytes));
    reader.config_mut().trim_text(true);
    let mut buf = Vec::new();

    let mut materials: Vec<PbrMaterial> = Vec::new();
    let mut mat_map: HashMap<String, usize> = HashMap::new();
    let mut cur_mat_id = String::new();
    let mut cur_color = [0.82f32, 0.82, 0.84, 1.0];
    let mut in_material = false;
    let mut cur_tag = String::new();

    let mut obj_verts: Vec<[f32; 3]> = Vec::new();
    let mut cur_v = [0.0f32; 3];
    let mut cur_tri = [0usize; 3];
    let mut cur_vol_mat: Option<usize> = None;
    let mut vol_tris: Vec<[usize; 3]> = Vec::new();
    let mut primitives: Vec<MeshPrimitive> = Vec::new();

    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(e)) => {
                let name = String::from_utf8_lossy(e.name().local_name().as_ref()).into_owned();
                match name.as_str() {
                    "material" => {
                        in_material = true;
                        cur_color = [0.82, 0.82, 0.84, 1.0];
                        cur_mat_id.clear();
                        for attr in e.attributes().flatten() {
                            if attr.key.local_name().as_ref() == b"id" {
                                cur_mat_id = attr_str(&reader, &attr);
                            }
                        }
                    }
                    "object" => obj_verts.clear(),
                    "coordinates" => cur_v = [0.0; 3],
                    "volume" => {
                        vol_tris.clear();
                        cur_vol_mat = None;
                        for attr in e.attributes().flatten() {
                            if attr.key.local_name().as_ref() == b"materialid" {
                                let mid = attr_str(&reader, &attr);
                                cur_vol_mat = mat_map.get(&mid).copied();
                            }
                        }
                    }
                    "triangle" => cur_tri = [0; 3],
                    _ => {}
                }
                cur_tag = name;
            }
            Ok(Event::Text(e)) => {
                let s = e.unescape().map(|c| c.into_owned()).unwrap_or_default();
                let val_f = s.trim().parse::<f32>().unwrap_or(0.0);
                let val_u = s.trim().parse::<usize>().unwrap_or(0);
                if in_material {
                    match cur_tag.as_str() {
                        "r" => cur_color[0] = val_f.clamp(0.0, 1.0),
                        "g" => cur_color[1] = val_f.clamp(0.0, 1.0),
                        "b" => cur_color[2] = val_f.clamp(0.0, 1.0),
                        "a" => cur_color[3] = val_f.clamp(0.0, 1.0),
                        _ => {}
                    }
                } else {
                    match cur_tag.as_str() {
                        "x" => cur_v[0] = val_f,
                        "y" => cur_v[1] = val_f,
                        "z" => cur_v[2] = val_f,
                        "v1" => cur_tri[0] = val_u,
                        "v2" => cur_tri[1] = val_u,
                        "v3" => cur_tri[2] = val_u,
                        _ => {}
                    }
                }
            }
            Ok(Event::End(e)) => {
                let name = String::from_utf8_lossy(e.name().local_name().as_ref()).into_owned();
                match name.as_str() {
                    "material" => {
                        let idx = materials.len();
                        materials.push(PbrMaterial {
                            name: format!("AMF_Mat_{cur_mat_id}"),
                            base_color_factor: cur_color,
                            ..PbrMaterial::default()
                        });
                        mat_map.insert(cur_mat_id.clone(), idx);
                        in_material = false;
                    }
                    "coordinates" => {
                        // AMF Z-up -> Y-up
                        obj_verts.push([cur_v[0], cur_v[2], -cur_v[1]]);
                    }
                    "triangle" => vol_tris.push(cur_tri),
                    "volume" if !vol_tris.is_empty() => {
                        let mut vertices = Vec::with_capacity(vol_tris.len() * 3);
                        for &[i0, i1, i2] in &vol_tris {
                            if let (Some(&p0), Some(&p1), Some(&p2)) =
                                (obj_verts.get(i0), obj_verts.get(i1), obj_verts.get(i2))
                            {
                                for p in [p0, p1, p2] {
                                    vertices.push(Vertex3D {
                                        position: p,
                                        normal: [0.0, 0.0, 0.0],
                                        ..Vertex3D::default()
                                    });
                                }
                            }
                        }
                        compute_missing_normals_and_tangents(&mut vertices, &[], false);
                        let bounds =
                            SceneBounds::from_positions(vertices.iter().map(|v| v.position));
                        primitives.push(MeshPrimitive {
                            name: format!("{title}_vol_{}", primitives.len()),
                            node_index: 0,
                            material_index: cur_vol_mat.or(Some(0)),
                            topology: PrimitiveTopologyMode::Triangles,
                            vertices,
                            indices: Vec::new(),
                            morph_targets: Vec::new(),
                            skin_index: None,
                            bounds,
                        });
                    }
                    _ => {}
                }
                cur_tag.clear();
            }
            Ok(Event::Eof) => break,
            Err(e) => {
                return Err(ViewerError::DecodeError(format!("AMF XML parse error: {e}")));
            }
            _ => {}
        }
        buf.clear();
    }

    if materials.is_empty() {
        materials.push(PbrMaterial::default());
    }
    let nodes = make_single_root_node(title, primitives.len());
    Ok(Scene3D {
        format: Model3DFormat::Amf,
        title: title.to_string(),
        nodes,
        roots: vec![0],
        primitives,
        materials,
        textures: Vec::new(),
        skins: Vec::new(),
        animations: Vec::new(),
        bounds: SceneBounds::default(),
        stats: Default::default(),
        warnings: Vec::new(),
    })
}

// ---------------------------------------------------------------------------
// MagicaVoxel VOX (neighbor-face-culled voxel mesh with palette colors)
// ---------------------------------------------------------------------------

pub fn load_vox(bytes: &[u8], title: &str) -> Result<Scene3D> {
    let data = dot_vox::load_bytes(bytes)
        .map_err(|e| ViewerError::DecodeError(format!("VOX parse error: {e}")))?;
    let mut primitives = Vec::new();

    for (m_idx, model) in data.models.iter().enumerate() {
        let mut occupied: HashSet<(i32, i32, i32)> = HashSet::with_capacity(model.voxels.len());
        for v in &model.voxels {
            occupied.insert((v.x as i32, v.z as i32, -(v.y as i32)));
        }

        let cx = model.size.x as f32 * 0.5;
        let cy = model.size.z as f32 * 0.5;
        let cz = -(model.size.y as f32) * 0.5;

        let mut vertices = Vec::new();
        let mut indices = Vec::new();

        // 6 cube faces in Y-up coordinates: (neighbor_dir, outward_normal, 4 CCW corners)
        type VoxFaceDef = ([i32; 3], [f32; 3], [[f32; 3]; 4]);
        let faces: [VoxFaceDef; 6] = [
            (
                [1, 0, 0],
                [1.0, 0.0, 0.0],
                [[1.0, 0.0, 1.0], [1.0, 0.0, 0.0], [1.0, 1.0, 0.0], [1.0, 1.0, 1.0]],
            ),
            (
                [-1, 0, 0],
                [-1.0, 0.0, 0.0],
                [[0.0, 0.0, 0.0], [0.0, 0.0, 1.0], [0.0, 1.0, 1.0], [0.0, 1.0, 0.0]],
            ),
            (
                [0, 1, 0],
                [0.0, 1.0, 0.0],
                [[0.0, 1.0, 1.0], [1.0, 1.0, 1.0], [1.0, 1.0, 0.0], [0.0, 1.0, 0.0]],
            ),
            (
                [0, -1, 0],
                [0.0, -1.0, 0.0],
                [[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [1.0, 0.0, 1.0], [0.0, 0.0, 1.0]],
            ),
            (
                [0, 0, 1],
                [0.0, 0.0, 1.0],
                [[0.0, 0.0, 1.0], [1.0, 0.0, 1.0], [1.0, 1.0, 1.0], [0.0, 1.0, 1.0]],
            ),
            (
                [0, 0, -1],
                [0.0, 0.0, -1.0],
                [[1.0, 0.0, 0.0], [0.0, 0.0, 0.0], [0.0, 1.0, 0.0], [1.0, 1.0, 0.0]],
            ),
        ];

        for v in &model.voxels {
            let gx = v.x as i32;
            let gy = v.z as i32;
            let gz = -(v.y as i32);
            let col = data
                .palette
                .get(v.i as usize)
                .map(|c| {
                    [
                        c.r as f32 / 255.0,
                        c.g as f32 / 255.0,
                        c.b as f32 / 255.0,
                        c.a as f32 / 255.0,
                    ]
                })
                .unwrap_or([0.85, 0.85, 0.85, 1.0]);
            for (dir, normal, corners) in &faces {
                if occupied.contains(&(gx + dir[0], gy + dir[1], gz + dir[2])) {
                    continue;
                }
                let base = vertices.len() as u32;
                let uvs = [[0.0, 1.0], [1.0, 1.0], [1.0, 0.0], [0.0, 0.0]];
                for (ci, c) in corners.iter().enumerate() {
                    vertices.push(Vertex3D {
                        position: [gx as f32 + c[0] - cx, gy as f32 + c[1] - cy, gz as f32 + c[2] - cz],
                        normal: *normal,
                        uv0: uvs[ci],
                        color: col,
                        ..Vertex3D::default()
                    });
                }
                indices.extend_from_slice(&[base, base + 1, base + 2, base, base + 2, base + 3]);
            }
        }
        compute_missing_normals_and_tangents(&mut vertices, &indices, false);
        let bounds = SceneBounds::from_positions(vertices.iter().map(|v| v.position));
        primitives.push(MeshPrimitive {
            name: format!("{title}_model_{m_idx}"),
            node_index: 0,
            material_index: Some(0),
            topology: PrimitiveTopologyMode::Triangles,
            vertices,
            indices,
            morph_targets: Vec::new(),
            skin_index: None,
            bounds,
        });
    }

    let nodes = make_single_root_node(title, primitives.len());
    Ok(Scene3D {
        format: Model3DFormat::Vox,
        title: title.to_string(),
        nodes,
        roots: vec![0],
        primitives,
        materials: vec![PbrMaterial {
            name: "VoxelPalette".to_string(),
            roughness_factor: 0.72,
            ..PbrMaterial::default()
        }],
        textures: Vec::new(),
        skins: Vec::new(),
        animations: Vec::new(),
        bounds: SceneBounds::default(),
        stats: Default::default(),
        warnings: Vec::new(),
    })
}

// ---------------------------------------------------------------------------
// Quake II MD2 (`IDP2` v8, triangles + UVs + vertex frames -> morph targets + clip)
// ---------------------------------------------------------------------------

pub fn load_md2(bytes: &[u8], path: &Path, title: &str) -> Result<Scene3D> {
    if bytes.len() < 68 || &bytes[0..4] != b"IDP2" {
        return Err(ViewerError::DecodeError("invalid MD2 magic".to_string()));
    }
    let version = read_i32_le(bytes, 4);
    if version != 8 {
        return Err(ViewerError::DecodeError(format!(
            "unsupported MD2 version {version}"
        )));
    }
    let skin_w = read_i32_le(bytes, 8).max(1) as f32;
    let skin_h = read_i32_le(bytes, 12).max(1) as f32;
    let frame_size = read_i32_le(bytes, 16).max(0) as usize;
    let num_skins = read_i32_le(bytes, 20).max(0) as usize;
    let num_xyz = read_i32_le(bytes, 24).max(0) as usize;
    let num_st = read_i32_le(bytes, 28).max(0) as usize;
    let num_tris = read_i32_le(bytes, 32).max(0) as usize;
    let num_frames = read_i32_le(bytes, 40).max(0) as usize;
    let ofs_skins = read_i32_le(bytes, 44).max(0) as usize;
    let ofs_st = read_i32_le(bytes, 48).max(0) as usize;
    let ofs_tris = read_i32_le(bytes, 52).max(0) as usize;
    let ofs_frames = read_i32_le(bytes, 56).max(0) as usize;

    let mut warnings = Vec::new();
    let mut textures = Vec::new();
    let mut base_color_texture = None;
    if num_skins > 0 && ofs_skins + 64 <= bytes.len() {
        let raw = &bytes[ofs_skins..ofs_skins + 64];
        let end = raw.iter().position(|&b| b == 0).unwrap_or(raw.len());
        let skin_name = String::from_utf8_lossy(&raw[..end]).into_owned();
        if !skin_name.is_empty() {
            let base_dir = path.parent().unwrap_or_else(|| Path::new("."));
            let fname = Path::new(&skin_name.replace('\\', "/"))
                .file_name()
                .map(|s| s.to_owned());
            let loaded = std::fs::read(base_dir.join(&skin_name))
                .ok()
                .or_else(|| fname.and_then(|n| std::fs::read(base_dir.join(n)).ok()));
            if let Some(tb) = loaded {
                match SceneTexture::from_encoded_bytes(skin_name, &tb, true) {
                    Ok(st) => {
                        base_color_texture = Some(0);
                        textures.push(st);
                    }
                    Err(e) => warnings.push(e.to_string()),
                }
            }
        }
    }

    // Read ST texcoords
    let mut sts: Vec<[f32; 2]> = Vec::with_capacity(num_st);
    for i in 0..num_st {
        let off = ofs_st + i * 4;
        if off + 4 > bytes.len() {
            break;
        }
        let s = read_i16_le(bytes, off) as f32 / skin_w;
        let t = read_i16_le(bytes, off + 2) as f32 / skin_h;
        sts.push([s, t]);
    }

    // Read triangles: 3 vertex indices + 3 st indices (u16 each, 12 bytes/tri)
    let mut tris: Vec<([u16; 3], [u16; 3])> = Vec::with_capacity(num_tris);
    for i in 0..num_tris {
        let off = ofs_tris + i * 12;
        if off + 12 > bytes.len() {
            break;
        }
        let vi = [
            read_u16_le(bytes, off),
            read_u16_le(bytes, off + 2),
            read_u16_le(bytes, off + 4),
        ];
        let si = [
            read_u16_le(bytes, off + 6),
            read_u16_le(bytes, off + 8),
            read_u16_le(bytes, off + 10),
        ];
        tris.push((vi, si));
    }

    // Decode frames
    let mut frame_names: Vec<String> = Vec::with_capacity(num_frames);
    let mut frame_positions: Vec<Vec<[f32; 3]>> = Vec::with_capacity(num_frames);
    for f in 0..num_frames {
        let foff = ofs_frames + f * frame_size;
        if foff + 40 + num_xyz * 4 > bytes.len() {
            break;
        }
        let sx = read_f32_le(bytes, foff);
        let sy = read_f32_le(bytes, foff + 4);
        let sz = read_f32_le(bytes, foff + 8);
        let tx = read_f32_le(bytes, foff + 12);
        let ty = read_f32_le(bytes, foff + 16);
        let tz = read_f32_le(bytes, foff + 20);
        let name_raw = &bytes[foff + 24..foff + 40];
        let name_end = name_raw.iter().position(|&b| b == 0).unwrap_or(16);
        frame_names.push(String::from_utf8_lossy(&name_raw[..name_end]).into_owned());
        let mut pts = Vec::with_capacity(num_xyz);
        for v in 0..num_xyz {
            let voff = foff + 40 + v * 4;
            let px = bytes[voff] as f32 * sx + tx;
            let py = bytes[voff + 1] as f32 * sy + ty;
            let pz = bytes[voff + 2] as f32 * sz + tz;
            // Convert MD2 Z-up to Y-up
            pts.push([px, pz, -py]);
        }
        frame_positions.push(pts);
    }

    if frame_positions.is_empty() || tris.is_empty() {
        return Err(ViewerError::DecodeError(
            "MD2 contains no frames or triangles".to_string(),
        ));
    }

    let base_pts = &frame_positions[0];
    let mut vertices = Vec::with_capacity(tris.len() * 3);
    for &(vi, si) in &tris {
        // Flip winding order to match Y-up handedness
        for corner in [0usize, 2, 1] {
            let p = base_pts
                .get(vi[corner] as usize)
                .copied()
                .unwrap_or([0.0, 0.0, 0.0]);
            let uv = sts
                .get(si[corner] as usize)
                .copied()
                .unwrap_or([0.0, 0.0]);
            vertices.push(Vertex3D {
                position: p,
                normal: [0.0, 0.0, 0.0],
                uv0: uv,
                ..Vertex3D::default()
            });
        }
    }
    compute_missing_normals_and_tangents(&mut vertices, &[], false);

    // Export frames 1.. as morph targets + Weights animation clip
    let mut morph_targets = Vec::new();
    for (f, fpts) in frame_positions.iter().enumerate().skip(1) {
        let mut position_deltas = Vec::with_capacity(vertices.len());
        let mut v_idx = 0usize;
        for &(vi, _) in &tris {
            for corner in [0usize, 2, 1] {
                let fp = fpts
                    .get(vi[corner] as usize)
                    .copied()
                    .unwrap_or([0.0, 0.0, 0.0]);
                let bp = vertices[v_idx].position;
                position_deltas.push([fp[0] - bp[0], fp[1] - bp[1], fp[2] - bp[2]]);
                v_idx += 1;
            }
        }
        morph_targets.push(MorphTarget {
            name: frame_names
                .get(f)
                .cloned()
                .unwrap_or_else(|| format!("frame_{f}")),
            position_deltas,
            normal_deltas: Vec::new(),
        });
    }

    let mut animations = Vec::new();
    if !morph_targets.is_empty() {
        let m_count = morph_targets.len();
        let fps = 8.0f32;
        let total_frames = frame_positions.len();
        let mut timestamps = Vec::with_capacity(total_frames);
        let mut values = Vec::with_capacity(total_frames * m_count);
        for f in 0..total_frames {
            timestamps.push(f as f32 / fps);
            for m in 0..m_count {
                values.push(if f == m + 1 { 1.0 } else { 0.0 });
            }
        }
        animations.push(AnimationClip {
            name: "MD2_Frames".to_string(),
            duration_sec: timestamps.last().copied().unwrap_or(0.0),
            channels: vec![AnimationChannel {
                node_index: 0,
                interpolation: AnimationInterpolation::Linear,
                timestamps,
                target: AnimationChannelTarget::Weights {
                    morph_count: m_count,
                    values,
                },
            }],
        });
    }

    let bounds = SceneBounds::from_positions(vertices.iter().map(|v| v.position));
    let primitives = vec![MeshPrimitive {
        name: title.to_string(),
        node_index: 0,
        material_index: Some(0),
        topology: PrimitiveTopologyMode::Triangles,
        vertices,
        indices: Vec::new(),
        morph_targets,
        skin_index: None,
        bounds,
    }];
    Ok(Scene3D {
        format: Model3DFormat::Md2,
        title: title.to_string(),
        nodes: make_single_root_node(title, 1),
        roots: vec![0],
        primitives,
        materials: vec![PbrMaterial {
            name: "MD2_Skin".to_string(),
            base_color_texture,
            ..PbrMaterial::default()
        }],
        textures,
        skins: Vec::new(),
        animations,
        bounds: SceneBounds::default(),
        stats: Default::default(),
        warnings,
    })
}

// ---------------------------------------------------------------------------
// PCD (Point Cloud Data — ASCII & binary)
// ---------------------------------------------------------------------------

pub fn load_pcd(bytes: &[u8], title: &str) -> Result<Scene3D> {
    let mut fields: Vec<String> = Vec::new();
    let mut sizes: Vec<usize> = Vec::new();
    let mut types: Vec<char> = Vec::new();
    let mut counts: Vec<usize> = Vec::new();
    let mut num_points: usize = 0;
    let mut data_mode = String::new();
    let mut data_offset = 0usize;

    let mut line_start = 0usize;
    while line_start < bytes.len() {
        let rel_end = bytes[line_start..]
            .iter()
            .position(|&b| b == b'\n')
            .unwrap_or(bytes.len() - line_start);
        let line_end = line_start + rel_end;
        let line = String::from_utf8_lossy(&bytes[line_start..line_end]);
        let trimmed = line.trim();
        let next_start = (line_end + 1).min(bytes.len());
        if !trimmed.is_empty() && !trimmed.starts_with('#') {
            let mut parts = trimmed.split_whitespace();
            let kw = parts.next().unwrap_or("").to_ascii_uppercase();
            match kw.as_str() {
                "FIELDS" => fields = parts.map(|s| s.to_ascii_lowercase()).collect(),
                "SIZE" => sizes = parts.filter_map(|s| s.parse().ok()).collect(),
                "TYPE" => types = parts.filter_map(|s| s.chars().next()).collect(),
                "COUNT" => counts = parts.filter_map(|s| s.parse().ok()).collect(),
                "POINTS" => num_points = parts.next().and_then(|s| s.parse().ok()).unwrap_or(0),
                "DATA" => {
                    data_mode = parts.next().unwrap_or("ascii").to_ascii_lowercase();
                    data_offset = next_start;
                    break;
                }
                _ => {}
            }
        }
        line_start = next_start;
    }

    if fields.is_empty() || data_offset == 0 {
        return Err(ViewerError::DecodeError("PCD missing FIELDS or DATA".into()));
    }

    let mut vertices = Vec::with_capacity(num_points.min(10_000_000));
    match data_mode.as_str() {
        "ascii" => {
            let body = std::str::from_utf8(&bytes[data_offset..])
                .map_err(|e| ViewerError::DecodeError(format!("PCD ASCII UTF-8 error: {e}")))?;
            for line in body.lines() {
                let t = line.trim();
                if t.is_empty() {
                    continue;
                }
                let cols: Vec<&str> = t.split_whitespace().collect();
                let mut v = Vertex3D::default();
                let mut ci = 0usize;
                for (fi, fname) in fields.iter().enumerate() {
                    let cnt = counts.get(fi).copied().unwrap_or(1);
                    let raw = cols.get(ci).copied().unwrap_or("0");
                    let ty = types.get(fi).copied().unwrap_or('F');
                    ci += cnt;
                    match fname.as_str() {
                        "x" => v.position[0] = raw.parse().unwrap_or(0.0),
                        "y" => v.position[1] = raw.parse().unwrap_or(0.0),
                        "z" => v.position[2] = raw.parse().unwrap_or(0.0),
                        "normal_x" | "nx" => v.normal[0] = raw.parse().unwrap_or(0.0),
                        "normal_y" | "ny" => v.normal[1] = raw.parse().unwrap_or(0.0),
                        "normal_z" | "nz" => v.normal[2] = raw.parse().unwrap_or(0.0),
                        "rgb" | "rgba" => {
                            let bits: u32 = if ty == 'F' {
                                raw.parse::<f32>().unwrap_or(0.0).to_bits()
                            } else {
                                raw.parse::<u32>().unwrap_or(0)
                            };
                            v.color = unpack_pcd_rgb(bits, fname == "rgba");
                        }
                        "r" => v.color[0] = parse_unit_color(raw),
                        "g" => v.color[1] = parse_unit_color(raw),
                        "b" => v.color[2] = parse_unit_color(raw),
                        _ => {}
                    }
                }
                vertices.push(v);
            }
        }
        "binary" => {
            let stride: usize = fields
                .iter()
                .enumerate()
                .map(|(i, _)| sizes.get(i).copied().unwrap_or(4) * counts.get(i).copied().unwrap_or(1))
                .sum();
            let mut pos = data_offset;
            for _ in 0..num_points {
                if pos + stride > bytes.len() {
                    break;
                }
                let mut v = Vertex3D::default();
                let mut foff = pos;
                for (fi, fname) in fields.iter().enumerate() {
                    let sz = sizes.get(fi).copied().unwrap_or(4);
                    let cnt = counts.get(fi).copied().unwrap_or(1);
                    let ty = types.get(fi).copied().unwrap_or('F');
                    let val_f = if sz == 4 && ty == 'F' {
                        read_f32_le(bytes, foff)
                    } else if sz == 8 && ty == 'F' {
                        read_f64_le(bytes, foff) as f32
                    } else if sz == 1 {
                        bytes[foff] as f32
                    } else {
                        read_u32_le(bytes, foff) as f32
                    };
                    match fname.as_str() {
                        "x" => v.position[0] = val_f,
                        "y" => v.position[1] = val_f,
                        "z" => v.position[2] = val_f,
                        "normal_x" | "nx" => v.normal[0] = val_f,
                        "normal_y" | "ny" => v.normal[1] = val_f,
                        "normal_z" | "nz" => v.normal[2] = val_f,
                        "rgb" | "rgba" if sz >= 4 => {
                            let bits = read_u32_le(bytes, foff);
                            v.color = unpack_pcd_rgb(bits, fname == "rgba");
                        }
                        "r" => v.color[0] = if ty == 'U' { val_f / 255.0 } else { val_f },
                        "g" => v.color[1] = if ty == 'U' { val_f / 255.0 } else { val_f },
                        "b" => v.color[2] = if ty == 'U' { val_f / 255.0 } else { val_f },
                        _ => {}
                    }
                    foff += sz * cnt;
                }
                vertices.push(v);
                pos += stride;
            }
        }
        other => {
            return Err(ViewerError::DecodeError(format!(
                "unsupported PCD DATA mode '{other}'"
            )));
        }
    }

    let bounds = SceneBounds::from_positions(vertices.iter().map(|v| v.position));
    let primitives = vec![MeshPrimitive {
        name: title.to_string(),
        node_index: 0,
        material_index: Some(0),
        topology: PrimitiveTopologyMode::Points,
        vertices,
        indices: Vec::new(),
        morph_targets: Vec::new(),
        skin_index: None,
        bounds,
    }];
    Ok(Scene3D {
        format: Model3DFormat::Pcd,
        title: title.to_string(),
        nodes: make_single_root_node(title, 1),
        roots: vec![0],
        primitives,
        materials: vec![PbrMaterial {
            name: "PointCloud".to_string(),
            unlit: true,
            ..PbrMaterial::default()
        }],
        textures: Vec::new(),
        skins: Vec::new(),
        animations: Vec::new(),
        bounds: SceneBounds::default(),
        stats: Default::default(),
        warnings: Vec::new(),
    })
}

fn unpack_pcd_rgb(bits: u32, has_alpha: bool) -> [f32; 4] {
    let r = ((bits >> 16) & 0xFF) as f32 / 255.0;
    let g = ((bits >> 8) & 0xFF) as f32 / 255.0;
    let b = (bits & 0xFF) as f32 / 255.0;
    let a = if has_alpha {
        ((bits >> 24) & 0xFF) as f32 / 255.0
    } else {
        1.0
    };
    [r, g, b, a]
}

fn parse_unit_color(s: &str) -> f32 {
    let v = s.parse::<f32>().unwrap_or(1.0);
    if v > 1.0 {
        (v / 255.0).clamp(0.0, 1.0)
    } else {
        v.clamp(0.0, 1.0)
    }
}

// ---------------------------------------------------------------------------
// XYZ ASCII Point Cloud
// ---------------------------------------------------------------------------

pub fn load_xyz(bytes: &[u8], title: &str) -> Result<Scene3D> {
    let text = std::str::from_utf8(bytes)
        .map_err(|e| ViewerError::DecodeError(format!("XYZ UTF-8 error: {e}")))?;
    let mut vertices = Vec::new();
    let mut first_data_line = true;
    for line in text.lines() {
        let t = line.trim();
        if t.is_empty() || t.starts_with('#') || t.starts_with("//") {
            continue;
        }
        let cols: Vec<&str> = t.split([' ', '\t', ',']).filter(|s| !s.is_empty()).collect();
        if first_data_line && cols.len() == 1 && cols[0].parse::<usize>().is_ok() {
            first_data_line = false;
            continue;
        }
        first_data_line = false;
        if cols.len() < 3 {
            continue;
        }
        let (Ok(x), Ok(y), Ok(z)) = (
            cols[0].parse::<f32>(),
            cols[1].parse::<f32>(),
            cols[2].parse::<f32>(),
        ) else {
            continue;
        };
        let mut v = Vertex3D {
            position: [x, y, z],
            ..Vertex3D::default()
        };
        if cols.len() >= 9 {
            v.normal = [
                cols[3].parse().unwrap_or(0.0),
                cols[4].parse().unwrap_or(1.0),
                cols[5].parse().unwrap_or(0.0),
            ];
            v.color = [
                parse_unit_color(cols[6]),
                parse_unit_color(cols[7]),
                parse_unit_color(cols[8]),
                1.0,
            ];
        } else if cols.len() >= 6 {
            v.color = [
                parse_unit_color(cols[3]),
                parse_unit_color(cols[4]),
                parse_unit_color(cols[5]),
                1.0,
            ];
        }
        vertices.push(v);
    }
    let bounds = SceneBounds::from_positions(vertices.iter().map(|v| v.position));
    let primitives = vec![MeshPrimitive {
        name: title.to_string(),
        node_index: 0,
        material_index: Some(0),
        topology: PrimitiveTopologyMode::Points,
        vertices,
        indices: Vec::new(),
        morph_targets: Vec::new(),
        skin_index: None,
        bounds,
    }];
    Ok(Scene3D {
        format: Model3DFormat::Xyz,
        title: title.to_string(),
        nodes: make_single_root_node(title, 1),
        roots: vec![0],
        primitives,
        materials: vec![PbrMaterial {
            name: "XYZ_Points".to_string(),
            unlit: true,
            ..PbrMaterial::default()
        }],
        textures: Vec::new(),
        skins: Vec::new(),
        animations: Vec::new(),
        bounds: SceneBounds::default(),
        stats: Default::default(),
        warnings: Vec::new(),
    })
}

// ---------------------------------------------------------------------------
// Blockbench `.bbmodel` JSON (cubes, pivots/rotations, outliner hierarchy, base64 PNG)
// ---------------------------------------------------------------------------

pub fn load_bbmodel(bytes: &[u8], title: &str) -> Result<Scene3D> {
    let doc: serde_json::Value = serde_json::from_slice(bytes)
        .map_err(|e| ViewerError::DecodeError(format!("bbmodel JSON error: {e}")))?;
    let mut warnings = Vec::new();
    let res_w = doc
        .get("resolution")
        .and_then(|r| r.get("width"))
        .and_then(|v| v.as_f64())
        .unwrap_or(16.0) as f32;
    let res_h = doc
        .get("resolution")
        .and_then(|r| r.get("height"))
        .and_then(|v| v.as_f64())
        .unwrap_or(16.0) as f32;

    // Decode embedded base64 textures
    let mut textures = Vec::new();
    let mut materials = Vec::new();
    if let Some(tex_arr) = doc.get("textures").and_then(|v| v.as_array()) {
        for (idx, t) in tex_arr.iter().enumerate() {
            let name = t
                .get("name")
                .and_then(|v| v.as_str())
                .unwrap_or("bb_tex")
                .to_string();
            let mut mat = PbrMaterial {
                name: name.clone(),
                roughness_factor: 0.85,
                ..PbrMaterial::default()
            };
            if let Some(src) = t.get("source").and_then(|v| v.as_str()) {
                if let Some((_, b64)) = src.split_once(";base64,") {
                    match base64::engine::general_purpose::STANDARD.decode(b64.trim()) {
                        Ok(png_bytes) => match SceneTexture::from_encoded_bytes(name, &png_bytes, true) {
                            Ok(st) => {
                                mat.base_color_texture = Some(textures.len());
                                textures.push(st);
                            }
                            Err(e) => warnings.push(e.to_string()),
                        },
                        Err(e) => warnings.push(format!("bbmodel texture {idx} base64 error: {e}")),
                    }
                }
            }
            materials.push(mat);
        }
    }
    if materials.is_empty() {
        materials.push(PbrMaterial::default());
    }

    // Parse elements indexed by uuid
    let mut elem_map: HashMap<String, &serde_json::Value> = HashMap::new();
    let elems = doc
        .get("elements")
        .and_then(|v| v.as_array())
        .map(Vec::as_slice)
        .unwrap_or(&[]);
    for e in elems {
        if let Some(uuid) = e.get("uuid").and_then(|v| v.as_str()) {
            elem_map.insert(uuid.to_string(), e);
        }
    }

    let mut nodes: Vec<SceneNode> = vec![SceneNode {
        name: title.to_string(),
        ..SceneNode::default()
    }];
    let mut primitives: Vec<MeshPrimitive> = Vec::new();
    let mut emitted_uuids: HashSet<String> = HashSet::new();

    // Recursively build outliner hierarchy
    if let Some(outliner) = doc.get("outliner").and_then(|v| v.as_array()) {
        for item in outliner {
            build_bb_outliner(
                item,
                0,
                &elem_map,
                &mut emitted_uuids,
                &mut nodes,
                &mut primitives,
                res_w,
                res_h,
                materials.len(),
            );
        }
    }
    // Emit any elements not referenced by outliner
    for e in elems {
        let uuid = e.get("uuid").and_then(|v| v.as_str()).unwrap_or("");
        if !uuid.is_empty() && emitted_uuids.contains(uuid) {
            continue;
        }
        emit_bb_cube(e, 0, &mut nodes, &mut primitives, res_w, res_h, materials.len());
    }

    Ok(Scene3D {
        format: Model3DFormat::Bbmodel,
        title: title.to_string(),
        nodes,
        roots: vec![0],
        primitives,
        materials,
        textures,
        skins: Vec::new(),
        animations: Vec::new(),
        bounds: SceneBounds::default(),
        stats: Default::default(),
        warnings,
    })
}

#[allow(clippy::too_many_arguments)]
fn build_bb_outliner(
    item: &serde_json::Value,
    parent_idx: usize,
    elem_map: &HashMap<String, &serde_json::Value>,
    emitted: &mut HashSet<String>,
    nodes: &mut Vec<SceneNode>,
    primitives: &mut Vec<MeshPrimitive>,
    res_w: f32,
    res_h: f32,
    mat_count: usize,
) {
    if let Some(uuid) = item.as_str() {
        if let Some(&elem) = elem_map.get(uuid) {
            emitted.insert(uuid.to_string());
            emit_bb_cube(elem, parent_idx, nodes, primitives, res_w, res_h, mat_count);
        }
        return;
    }
    let Some(obj) = item.as_object() else {
        return;
    };
    let name = obj
        .get("name")
        .and_then(|v| v.as_str())
        .unwrap_or("Group")
        .to_string();
    let origin = read_json_vec3(obj.get("origin")).map(|v| v / 16.0).unwrap_or(Vec3::ZERO);
    let rot_deg = read_json_vec3(obj.get("rotation")).unwrap_or(Vec3::ZERO);
    let q = Quat::from_euler(
        EulerRot::ZYX,
        rot_deg.z.to_radians(),
        rot_deg.y.to_radians(),
        rot_deg.x.to_radians(),
    );
    let g_idx = nodes.len();
    nodes.push(SceneNode {
        name,
        parent: Some(parent_idx),
        local_translation: origin.to_array(),
        local_rotation: q.to_array(),
        ..SceneNode::default()
    });
    nodes[parent_idx].children.push(g_idx);
    if let Some(children) = obj.get("children").and_then(|v| v.as_array()) {
        for ch in children {
            build_bb_outliner(
                ch, g_idx, elem_map, emitted, nodes, primitives, res_w, res_h, mat_count,
            );
        }
    }
}

fn emit_bb_cube(
    e: &serde_json::Value,
    parent_idx: usize,
    nodes: &mut [SceneNode],
    primitives: &mut Vec<MeshPrimitive>,
    res_w: f32,
    res_h: f32,
    mat_count: usize,
) {
    let from = read_json_vec3(e.get("from")).unwrap_or(Vec3::ZERO) / 16.0;
    let to = read_json_vec3(e.get("to")).unwrap_or(Vec3::ONE) / 16.0;
    let origin = read_json_vec3(e.get("origin")).unwrap_or((from + to) * 8.0) / 16.0;
    let rot_deg = read_json_vec3(e.get("rotation")).unwrap_or(Vec3::ZERO);
    let q = Quat::from_euler(
        EulerRot::ZYX,
        rot_deg.z.to_radians(),
        rot_deg.y.to_radians(),
        rot_deg.x.to_radians(),
    );
    let xform = Mat4::from_translation(origin)
        * Mat4::from_quat(q)
        * Mat4::from_translation(-origin);

    let (x0, y0, z0) = (from.x, from.y, from.z);
    let (x1, y1, z1) = (to.x, to.y, to.z);
    type BbFaceDef<'a> = (&'a str, [f32; 3], [[f32; 3]; 4]);
    let face_defs: [BbFaceDef<'_>; 6] = [
        ("east", [1.0, 0.0, 0.0], [[x1, y0, z1], [x1, y0, z0], [x1, y1, z0], [x1, y1, z1]]),
        ("west", [-1.0, 0.0, 0.0], [[x0, y0, z0], [x0, y0, z1], [x0, y1, z1], [x0, y1, z0]]),
        ("up", [0.0, 1.0, 0.0], [[x0, y1, z1], [x1, y1, z1], [x1, y1, z0], [x0, y1, z0]]),
        ("down", [0.0, -1.0, 0.0], [[x0, y0, z0], [x1, y0, z0], [x1, y0, z1], [x0, y0, z1]]),
        ("south", [0.0, 0.0, 1.0], [[x0, y0, z1], [x1, y0, z1], [x1, y1, z1], [x0, y1, z1]]),
        ("north", [0.0, 0.0, -1.0], [[x1, y0, z0], [x0, y0, z0], [x0, y1, z0], [x1, y1, z0]]),
    ];

    let faces_obj = e.get("faces").and_then(|v| v.as_object());
    let mut vertices = Vec::with_capacity(24);
    let mut indices = Vec::with_capacity(36);
    let mut mat_index = 0usize;

    for (fname, nrm, corners) in &face_defs {
        let mut uv_rect = [0.0f32, 0.0, 1.0, 1.0];
        if let Some(fval) = faces_obj.and_then(|fo| fo.get(*fname)) {
            if let Some(arr) = fval.get("uv").and_then(|v| v.as_array()) {
                if arr.len() >= 4 {
                    uv_rect = [
                        arr[0].as_f64().unwrap_or(0.0) as f32 / res_w.max(1.0),
                        arr[1].as_f64().unwrap_or(0.0) as f32 / res_h.max(1.0),
                        arr[2].as_f64().unwrap_or(res_w as f64) as f32 / res_w.max(1.0),
                        arr[3].as_f64().unwrap_or(res_h as f64) as f32 / res_h.max(1.0),
                    ];
                }
            }
            if let Some(ti) = fval.get("texture").and_then(|v| v.as_u64()) {
                if (ti as usize) < mat_count {
                    mat_index = ti as usize;
                }
            }
        }
        let uvs = [
            [uv_rect[0], uv_rect[3]],
            [uv_rect[2], uv_rect[3]],
            [uv_rect[2], uv_rect[1]],
            [uv_rect[0], uv_rect[1]],
        ];
        let base = vertices.len() as u32;
        let rot_n = q.mul_vec3(Vec3::from_array(*nrm)).normalize_or(Vec3::Y).to_array();
        for (ci, c) in corners.iter().enumerate() {
            let p = xform.transform_point3(Vec3::from_array(*c)).to_array();
            vertices.push(Vertex3D {
                position: p,
                normal: rot_n,
                uv0: uvs[ci],
                ..Vertex3D::default()
            });
        }
        indices.extend_from_slice(&[base, base + 1, base + 2, base, base + 2, base + 3]);
    }
    compute_missing_normals_and_tangents(&mut vertices, &indices, false);
    let bounds = SceneBounds::from_positions(vertices.iter().map(|v| v.position));
    let prim_idx = primitives.len();
    primitives.push(MeshPrimitive {
        name: e
            .get("name")
            .and_then(|v| v.as_str())
            .unwrap_or("Cube")
            .to_string(),
        node_index: parent_idx,
        material_index: Some(mat_index),
        topology: PrimitiveTopologyMode::Triangles,
        vertices,
        indices,
        morph_targets: Vec::new(),
        skin_index: None,
        bounds,
    });
    nodes[parent_idx].mesh_primitives.push(prim_idx);
}

fn read_json_vec3(v: Option<&serde_json::Value>) -> Option<Vec3> {
    let arr = v?.as_array()?;
    if arr.len() < 3 {
        return None;
    }
    Some(Vec3::new(
        arr[0].as_f64()? as f32,
        arr[1].as_f64()? as f32,
        arr[2].as_f64()? as f32,
    ))
}

// ---------------------------------------------------------------------------
// OFF (`OFF`, `COFF`, `NOFF`, `NCOFF`)
// ---------------------------------------------------------------------------

pub fn load_off(bytes: &[u8], title: &str) -> Result<Scene3D> {
    let text = std::str::from_utf8(bytes)
        .map_err(|e| ViewerError::DecodeError(format!("OFF UTF-8 error: {e}")))?;
    let mut lines = text
        .lines()
        .map(|l| l.split('#').next().unwrap_or("").trim())
        .filter(|l| !l.is_empty());
    let header = lines
        .next()
        .ok_or_else(|| ViewerError::DecodeError("OFF empty file".into()))?;
    let mut hdr_tokens = header.split_whitespace();
    let magic = hdr_tokens.next().unwrap_or("");
    if !matches!(magic, "OFF" | "COFF" | "NOFF" | "NCOFF" | "4OFF") {
        return Err(ViewerError::DecodeError(format!("invalid OFF header '{magic}'")));
    }
    let has_colors = magic.contains('C');
    let has_normals = magic.contains('N');

    let count_toks: Vec<&str> = hdr_tokens.collect();
    let (vcount, fcount) = if count_toks.len() >= 2 {
        (
            count_toks[0].parse::<usize>().unwrap_or(0),
            count_toks[1].parse::<usize>().unwrap_or(0),
        )
    } else {
        let cline = lines
            .next()
            .ok_or_else(|| ViewerError::DecodeError("OFF missing counts".into()))?;
        let c: Vec<&str> = cline.split_whitespace().collect();
        if c.len() < 2 {
            return Err(ViewerError::DecodeError("OFF invalid counts line".into()));
        }
        (
            c[0].parse::<usize>().unwrap_or(0),
            c[1].parse::<usize>().unwrap_or(0),
        )
    };

    let mut vertices = Vec::with_capacity(vcount);
    for _ in 0..vcount {
        let Some(l) = lines.next() else {
            break;
        };
        let cols: Vec<&str> = l.split_whitespace().collect();
        if cols.len() < 3 {
            continue;
        }
        let mut v = Vertex3D {
            position: [
                cols[0].parse().unwrap_or(0.0),
                cols[1].parse().unwrap_or(0.0),
                cols[2].parse().unwrap_or(0.0),
            ],
            normal: [0.0, 0.0, 0.0],
            ..Vertex3D::default()
        };
        let mut ci = 3usize;
        if has_normals && cols.len() >= ci + 3 {
            v.normal = [
                cols[ci].parse().unwrap_or(0.0),
                cols[ci + 1].parse().unwrap_or(0.0),
                cols[ci + 2].parse().unwrap_or(0.0),
            ];
            ci += 3;
        }
        if has_colors && cols.len() >= ci + 3 {
            v.color = [
                parse_unit_color(cols[ci]),
                parse_unit_color(cols[ci + 1]),
                parse_unit_color(cols[ci + 2]),
                cols.get(ci + 3).map(|s| parse_unit_color(s)).unwrap_or(1.0),
            ];
        }
        vertices.push(v);
    }

    let mut indices = Vec::new();
    for _ in 0..fcount {
        let Some(l) = lines.next() else {
            break;
        };
        let cols: Vec<&str> = l.split_whitespace().collect();
        if cols.is_empty() {
            continue;
        }
        let n = cols[0].parse::<usize>().unwrap_or(0);
        if cols.len() < 1 + n {
            continue;
        }
        let poly: Vec<u32> = cols[1..1 + n]
            .iter()
            .filter_map(|s| s.parse::<u32>().ok())
            .collect();
        fan_triangulate(&poly, &mut indices);
    }

    compute_missing_normals_and_tangents(&mut vertices, &indices, true);
    let bounds = SceneBounds::from_positions(vertices.iter().map(|v| v.position));
    let primitives = vec![MeshPrimitive {
        name: title.to_string(),
        node_index: 0,
        material_index: Some(0),
        topology: PrimitiveTopologyMode::Triangles,
        vertices,
        indices,
        morph_targets: Vec::new(),
        skin_index: None,
        bounds,
    }];
    Ok(Scene3D {
        format: Model3DFormat::Off,
        title: title.to_string(),
        nodes: make_single_root_node(title, 1),
        roots: vec![0],
        primitives,
        materials: vec![PbrMaterial::default()],
        textures: Vec::new(),
        skins: Vec::new(),
        animations: Vec::new(),
        bounds: SceneBounds::default(),
        stats: Default::default(),
        warnings: Vec::new(),
    })
}

// ---------------------------------------------------------------------------
// VRML 2.0 (`.wrl`, pure-Rust IndexedFaceSet reader)
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, PartialEq)]
enum VrmlToken {
    LBrace,
    RBrace,
    LBracket,
    RBracket,
    Str(String),
    Atom(String),
}

fn tokenize_vrml(input: &str) -> Vec<VrmlToken> {
    let mut tokens = Vec::new();
    let bytes = input.as_bytes();
    let mut i = 0usize;
    while i < bytes.len() {
        let b = bytes[i];
        if b.is_ascii_whitespace() || b == b',' {
            i += 1;
            continue;
        }
        if b == b'#' {
            while i < bytes.len() && bytes[i] != b'\n' {
                i += 1;
            }
            continue;
        }
        match b {
            b'{' => {
                tokens.push(VrmlToken::LBrace);
                i += 1;
            }
            b'}' => {
                tokens.push(VrmlToken::RBrace);
                i += 1;
            }
            b'[' => {
                tokens.push(VrmlToken::LBracket);
                i += 1;
            }
            b']' => {
                tokens.push(VrmlToken::RBracket);
                i += 1;
            }
            b'"' => {
                i += 1;
                let mut s = String::new();
                while i < bytes.len() && bytes[i] != b'"' {
                    if bytes[i] == b'\\' && i + 1 < bytes.len() {
                        i += 1;
                    }
                    let ch_str = &input[i..];
                    if let Some(ch) = ch_str.chars().next() {
                        s.push(ch);
                        i += ch.len_utf8();
                    } else {
                        break;
                    }
                }
                if i < bytes.len() && bytes[i] == b'"' {
                    i += 1;
                }
                tokens.push(VrmlToken::Str(s));
            }
            _ => {
                let start = i;
                while i < bytes.len() {
                    let c = bytes[i];
                    if c.is_ascii_whitespace()
                        || matches!(c, b',' | b'#' | b'{' | b'}' | b'[' | b']' | b'"')
                    {
                        break;
                    }
                    i += 1;
                }
                if i > start {
                    tokens.push(VrmlToken::Atom(input[start..i].to_string()));
                } else {
                    i += 1;
                }
            }
        }
    }
    tokens
}

#[derive(Clone)]
struct VrmlIfs {
    coords: Vec<[f32; 3]>,
    coord_index: Vec<i32>,
    colors: Vec<[f32; 3]>,
    color_index: Vec<i32>,
    color_per_vertex: bool,
    ccw: bool,
    solid: bool,
    crease_angle: f32,
}

impl Default for VrmlIfs {
    fn default() -> Self {
        Self {
            coords: Vec::new(),
            coord_index: Vec::new(),
            colors: Vec::new(),
            color_index: Vec::new(),
            color_per_vertex: true,
            ccw: true,
            solid: true,
            crease_angle: 0.0,
        }
    }
}

struct VrmlParser {
    tokens: Vec<VrmlToken>,
    pos: usize,
    def_materials: HashMap<String, PbrMaterial>,
    def_appearances: HashMap<String, Option<PbrMaterial>>,
    def_coords: HashMap<String, Vec<[f32; 3]>>,
    def_colors: HashMap<String, Vec<[f32; 3]>>,
    def_geoms: HashMap<String, VrmlIfs>,
    primitives: Vec<MeshPrimitive>,
    materials: Vec<PbrMaterial>,
}

impl VrmlParser {
    fn new(tokens: Vec<VrmlToken>) -> Self {
        Self {
            tokens,
            pos: 0,
            def_materials: HashMap::new(),
            def_appearances: HashMap::new(),
            def_coords: HashMap::new(),
            def_colors: HashMap::new(),
            def_geoms: HashMap::new(),
            primitives: Vec::new(),
            materials: Vec::new(),
        }
    }

    fn peek(&self) -> Option<&VrmlToken> {
        self.tokens.get(self.pos)
    }

    fn next(&mut self) -> Option<VrmlToken> {
        let tok = self.tokens.get(self.pos).cloned();
        if tok.is_some() {
            self.pos += 1;
        }
        tok
    }

    fn peek_atom(&self) -> Option<&str> {
        match self.peek() {
            Some(VrmlToken::Atom(s)) => Some(s.as_str()),
            _ => None,
        }
    }

    fn eat_lbrace(&mut self) -> bool {
        if matches!(self.peek(), Some(VrmlToken::LBrace)) {
            self.pos += 1;
            true
        } else {
            false
        }
    }

    fn eat_rbrace(&mut self) -> bool {
        if matches!(self.peek(), Some(VrmlToken::RBrace)) {
            self.pos += 1;
            true
        } else {
            false
        }
    }

    fn parse_f32(&mut self) -> Option<f32> {
        let s = self.peek_atom()?;
        let v = s.parse::<f32>().ok()?;
        self.pos += 1;
        Some(v)
    }

    fn parse_i32(&mut self) -> Option<i32> {
        let s = self.peek_atom()?;
        let v = s.parse::<i32>().ok()?;
        self.pos += 1;
        Some(v)
    }

    fn parse_bool(&mut self) -> Option<bool> {
        let s = self.peek_atom()?;
        let val = if s.eq_ignore_ascii_case("TRUE") {
            true
        } else if s.eq_ignore_ascii_case("FALSE") {
            false
        } else {
            return None;
        };
        self.pos += 1;
        Some(val)
    }

    fn parse_vec3(&mut self) -> Option<[f32; 3]> {
        let x = self.parse_f32()?;
        let y = self.parse_f32()?;
        let z = self.parse_f32()?;
        Some([x, y, z])
    }

    fn parse_rotation(&mut self) -> Option<(Vec3, f32)> {
        let x = self.parse_f32()?;
        let y = self.parse_f32()?;
        let z = self.parse_f32()?;
        let angle = self.parse_f32()?;
        Some((Vec3::new(x, y, z), angle))
    }

    fn parse_f32_array(&mut self) -> Vec<f32> {
        let mut out = Vec::new();
        if matches!(self.peek(), Some(VrmlToken::LBracket)) {
            self.pos += 1;
            while let Some(tok) = self.peek() {
                if matches!(tok, VrmlToken::RBracket) {
                    self.pos += 1;
                    break;
                }
                if let Some(v) = self.parse_f32() {
                    out.push(v);
                } else {
                    self.pos += 1;
                }
            }
        } else if let Some(v) = self.parse_f32() {
            out.push(v);
        }
        out
    }

    fn parse_i32_array(&mut self) -> Vec<i32> {
        let mut out = Vec::new();
        if matches!(self.peek(), Some(VrmlToken::LBracket)) {
            self.pos += 1;
            while let Some(tok) = self.peek() {
                if matches!(tok, VrmlToken::RBracket) {
                    self.pos += 1;
                    break;
                }
                if let Some(v) = self.parse_i32() {
                    out.push(v);
                } else {
                    self.pos += 1;
                }
            }
        } else if let Some(v) = self.parse_i32() {
            out.push(v);
        }
        out
    }

    fn skip_balanced(&mut self, open: VrmlToken, close: VrmlToken) {
        let mut depth = 0usize;
        while let Some(tok) = self.next() {
            if tok == open {
                depth += 1;
            } else if tok == close {
                depth = depth.saturating_sub(1);
                if depth == 0 {
                    break;
                }
            }
        }
    }

    fn skip_node_or_value(&mut self) {
        match self.peek() {
            Some(VrmlToken::LBrace) => self.skip_balanced(VrmlToken::LBrace, VrmlToken::RBrace),
            Some(VrmlToken::LBracket) => {
                self.skip_balanced(VrmlToken::LBracket, VrmlToken::RBracket)
            }
            Some(VrmlToken::Atom(kw)) if kw == "DEF" => {
                self.pos += 1;
                let _name = self.next();
                self.skip_node_or_value();
            }
            Some(VrmlToken::Atom(kw)) if kw == "USE" => {
                self.pos += 1;
                let _name = self.next();
            }
            Some(VrmlToken::Atom(_)) => {
                self.pos += 1;
                if matches!(self.peek(), Some(VrmlToken::LBrace)) {
                    self.skip_balanced(VrmlToken::LBrace, VrmlToken::RBrace);
                }
            }
            Some(VrmlToken::Str(_)) => {
                self.pos += 1;
            }
            Some(VrmlToken::RBrace) | Some(VrmlToken::RBracket) | None => {}
        }
    }

    fn parse_top_level(&mut self) {
        while self.pos < self.tokens.len() {
            match self.peek_atom() {
                Some("ROUTE") => {
                    // ROUTE from.field TO to.field
                    self.pos += 1;
                    let _ = self.next();
                    if self.peek_atom() == Some("TO") {
                        self.pos += 1;
                        let _ = self.next();
                    }
                }
                Some("PROTO") | Some("EXTERNPROTO") => {
                    self.pos += 1;
                    let _ = self.next();
                    if matches!(self.peek(), Some(VrmlToken::LBracket)) {
                        self.skip_balanced(VrmlToken::LBracket, VrmlToken::RBracket);
                    }
                    if matches!(self.peek(), Some(VrmlToken::LBrace)) {
                        self.skip_balanced(VrmlToken::LBrace, VrmlToken::RBrace);
                    }
                }
                Some(_) => {
                    self.parse_node(Mat4::IDENTITY);
                }
                None => {
                    self.pos += 1;
                }
            }
        }
    }

    fn parse_node(&mut self, world: Mat4) {
        let mut def_name: Option<String> = None;
        if self.peek_atom() == Some("DEF") {
            self.pos += 1;
            if let Some(VrmlToken::Atom(n)) = self.next() {
                def_name = Some(n);
            }
        } else if self.peek_atom() == Some("USE") {
            self.pos += 1;
            let _ = self.next();
            return;
        }
        let Some(node_type) = (match self.next() {
            Some(VrmlToken::Atom(s)) => Some(s),
            _ => None,
        }) else {
            return;
        };

        match node_type.as_str() {
            "Transform" => self.parse_transform(world),
            "Group" | "Collision" | "Switch" | "Billboard" | "LOD" | "Anchor" => {
                self.parse_group(world)
            }
            "Shape" => self.parse_shape(world, def_name.as_deref()),
            _ => {
                if matches!(self.peek(), Some(VrmlToken::LBrace)) {
                    self.skip_balanced(VrmlToken::LBrace, VrmlToken::RBrace);
                }
            }
        }
    }

    fn parse_group(&mut self, world: Mat4) {
        if !self.eat_lbrace() {
            return;
        }
        while self.pos < self.tokens.len() && !self.eat_rbrace() {
            let Some(field) = self.peek_atom().map(str::to_string) else {
                self.pos += 1;
                continue;
            };
            self.pos += 1;
            if matches!(field.as_str(), "children" | "choice" | "level") {
                self.parse_children_field(world);
            } else {
                self.skip_node_or_value();
            }
        }
    }

    fn parse_transform(&mut self, world: Mat4) {
        if !self.eat_lbrace() {
            return;
        }
        let mut translation = Vec3::ZERO;
        let mut rotation = (Vec3::Z, 0.0f32);
        let mut scale = Vec3::ONE;
        let mut scale_orientation = (Vec3::Z, 0.0f32);
        let mut center = Vec3::ZERO;
        let mut children_ranges: Vec<usize> = Vec::new();

        while self.pos < self.tokens.len() && !self.eat_rbrace() {
            let Some(field) = self.peek_atom().map(str::to_string) else {
                self.pos += 1;
                continue;
            };
            self.pos += 1;
            match field.as_str() {
                "translation" => {
                    if let Some(v) = self.parse_vec3() {
                        translation = Vec3::from_array(v);
                    }
                }
                "rotation" => {
                    if let Some(r) = self.parse_rotation() {
                        rotation = r;
                    }
                }
                "scale" => {
                    if let Some(v) = self.parse_vec3() {
                        scale = Vec3::from_array(v);
                    }
                }
                "scaleOrientation" => {
                    if let Some(r) = self.parse_rotation() {
                        scale_orientation = r;
                    }
                }
                "center" => {
                    if let Some(v) = self.parse_vec3() {
                        center = Vec3::from_array(v);
                    }
                }
                "children" => {
                    // Record token start so Transform fields declared AFTER `children` still apply.
                    children_ranges.push(self.pos);
                    if matches!(self.peek(), Some(VrmlToken::LBracket)) {
                        self.skip_balanced(VrmlToken::LBracket, VrmlToken::RBracket);
                    } else {
                        self.skip_node_or_value();
                    }
                }
                _ => self.skip_node_or_value(),
            }
        }

        let end_pos = self.pos;
        let m_t = Mat4::from_translation(translation);
        let m_c = Mat4::from_translation(center);
        let m_nc = Mat4::from_translation(-center);
        let m_r = if rotation.0.length_squared() > 1e-10 {
            Mat4::from_axis_angle(rotation.0.normalize(), rotation.1)
        } else {
            Mat4::IDENTITY
        };
        let m_sr = if scale_orientation.0.length_squared() > 1e-10 {
            Mat4::from_axis_angle(scale_orientation.0.normalize(), scale_orientation.1)
        } else {
            Mat4::IDENTITY
        };
        let m_s = Mat4::from_scale(scale);
        let local = m_t * m_c * m_r * m_sr * m_s * m_sr.inverse() * m_nc;
        let child_world = world * local;

        for start in children_ranges {
            self.pos = start;
            self.parse_children_field(child_world);
        }
        self.pos = end_pos;
    }

    fn parse_children_field(&mut self, world: Mat4) {
        if matches!(self.peek(), Some(VrmlToken::LBracket)) {
            self.pos += 1;
            while self.pos < self.tokens.len() {
                if matches!(self.peek(), Some(VrmlToken::RBracket)) {
                    self.pos += 1;
                    break;
                }
                self.parse_node(world);
            }
        } else {
            self.parse_node(world);
        }
    }

    fn parse_shape(&mut self, world: Mat4, def_name: Option<&str>) {
        if !self.eat_lbrace() {
            return;
        }
        let mut mat: Option<PbrMaterial> = None;
        let mut ifs: Option<VrmlIfs> = None;

        while self.pos < self.tokens.len() && !self.eat_rbrace() {
            let Some(field) = self.peek_atom().map(str::to_string) else {
                self.pos += 1;
                continue;
            };
            self.pos += 1;
            match field.as_str() {
                "appearance" => {
                    mat = self.parse_appearance_field();
                }
                "geometry" => {
                    ifs = self.parse_geometry_field();
                }
                _ => self.skip_node_or_value(),
            }
        }

        let Some(geom) = ifs else {
            return;
        };
        self.emit_ifs(geom, mat, world, def_name);
    }

    fn parse_appearance_field(&mut self) -> Option<PbrMaterial> {
        let mut def_name: Option<String> = None;
        if self.peek_atom() == Some("DEF") {
            self.pos += 1;
            if let Some(VrmlToken::Atom(n)) = self.next() {
                def_name = Some(n);
            }
        } else if self.peek_atom() == Some("USE") {
            self.pos += 1;
            if let Some(VrmlToken::Atom(n)) = self.next() {
                return self.def_appearances.get(&n).cloned().flatten();
            }
            return None;
        }
        let Some(VrmlToken::Atom(node_type)) = self.next() else {
            return None;
        };
        if node_type != "Appearance" {
            if matches!(self.peek(), Some(VrmlToken::LBrace)) {
                self.skip_balanced(VrmlToken::LBrace, VrmlToken::RBrace);
            }
            return None;
        }
        if !self.eat_lbrace() {
            return None;
        }
        let mut mat: Option<PbrMaterial> = None;
        while self.pos < self.tokens.len() && !self.eat_rbrace() {
            let Some(field) = self.peek_atom().map(str::to_string) else {
                self.pos += 1;
                continue;
            };
            self.pos += 1;
            if field == "material" {
                mat = self.parse_material_field();
            } else {
                self.skip_node_or_value();
            }
        }
        if let Some(name) = def_name {
            self.def_appearances.insert(name, mat.clone());
        }
        mat
    }

    fn parse_material_field(&mut self) -> Option<PbrMaterial> {
        let mut def_name: Option<String> = None;
        if self.peek_atom() == Some("DEF") {
            self.pos += 1;
            if let Some(VrmlToken::Atom(n)) = self.next() {
                def_name = Some(n);
            }
        } else if self.peek_atom() == Some("USE") {
            self.pos += 1;
            if let Some(VrmlToken::Atom(n)) = self.next() {
                return self.def_materials.get(&n).cloned();
            }
            return None;
        }
        let Some(VrmlToken::Atom(node_type)) = self.next() else {
            return None;
        };
        if node_type != "Material" {
            if matches!(self.peek(), Some(VrmlToken::LBrace)) {
                self.skip_balanced(VrmlToken::LBrace, VrmlToken::RBrace);
            }
            return None;
        }
        if !self.eat_lbrace() {
            return None;
        }
        let mut mat = PbrMaterial {
            name: def_name
                .clone()
                .unwrap_or_else(|| format!("VRML_Mat_{}", self.materials.len())),
            base_color_factor: [0.8, 0.8, 0.8, 1.0],
            roughness_factor: 0.8,
            ..PbrMaterial::default()
        };
        while self.pos < self.tokens.len() && !self.eat_rbrace() {
            let Some(field) = self.peek_atom().map(str::to_string) else {
                self.pos += 1;
                continue;
            };
            self.pos += 1;
            match field.as_str() {
                "diffuseColor" => {
                    if let Some(rgb) = self.parse_vec3() {
                        mat.base_color_factor[0] = rgb[0].clamp(0.0, 1.0);
                        mat.base_color_factor[1] = rgb[1].clamp(0.0, 1.0);
                        mat.base_color_factor[2] = rgb[2].clamp(0.0, 1.0);
                    }
                }
                "emissiveColor" => {
                    if let Some(rgb) = self.parse_vec3() {
                        mat.emissive_factor = [
                            rgb[0].clamp(0.0, 1.0),
                            rgb[1].clamp(0.0, 1.0),
                            rgb[2].clamp(0.0, 1.0),
                        ];
                    }
                }
                "specularColor" => {
                    // Consume r g b cleanly; VRML shininess drives roughness.
                    let _ = self.parse_vec3();
                }
                "shininess" => {
                    if let Some(s) = self.parse_f32() {
                        mat.roughness_factor = (1.0 - s.clamp(0.0, 1.0)).clamp(0.08, 1.0);
                    }
                }
                "transparency" => {
                    if let Some(t) = self.parse_f32() {
                        let alpha = (1.0 - t.clamp(0.0, 1.0)).clamp(0.0, 1.0);
                        mat.base_color_factor[3] = alpha;
                        if t > 0.001 {
                            mat.alpha_mode = AlphaMode::Blend;
                        }
                    }
                }
                "ambientIntensity" => {
                    let _ = self.parse_f32();
                }
                _ => self.skip_node_or_value(),
            }
        }
        if let Some(name) = def_name {
            self.def_materials.insert(name, mat.clone());
        }
        Some(mat)
    }

    fn parse_geometry_field(&mut self) -> Option<VrmlIfs> {
        let mut def_name: Option<String> = None;
        if self.peek_atom() == Some("DEF") {
            self.pos += 1;
            if let Some(VrmlToken::Atom(n)) = self.next() {
                def_name = Some(n);
            }
        } else if self.peek_atom() == Some("USE") {
            self.pos += 1;
            if let Some(VrmlToken::Atom(n)) = self.next() {
                return self.def_geoms.get(&n).cloned();
            }
            return None;
        }
        let Some(VrmlToken::Atom(node_type)) = self.next() else {
            return None;
        };
        if node_type != "IndexedFaceSet" {
            if matches!(self.peek(), Some(VrmlToken::LBrace)) {
                self.skip_balanced(VrmlToken::LBrace, VrmlToken::RBrace);
            }
            return None;
        }
        if !self.eat_lbrace() {
            return None;
        }
        let mut ifs = VrmlIfs::default();
        while self.pos < self.tokens.len() && !self.eat_rbrace() {
            let Some(field) = self.peek_atom().map(str::to_string) else {
                self.pos += 1;
                continue;
            };
            self.pos += 1;
            match field.as_str() {
                "coord" => {
                    ifs.coords = self.parse_coord_field();
                }
                "coordIndex" => {
                    ifs.coord_index = self.parse_i32_array();
                }
                "color" => {
                    ifs.colors = self.parse_color_field();
                }
                "colorIndex" => {
                    ifs.color_index = self.parse_i32_array();
                }
                "colorPerVertex" => {
                    if let Some(b) = self.parse_bool() {
                        ifs.color_per_vertex = b;
                    }
                }
                "ccw" => {
                    if let Some(b) = self.parse_bool() {
                        ifs.ccw = b;
                    }
                }
                "solid" => {
                    if let Some(b) = self.parse_bool() {
                        ifs.solid = b;
                    }
                }
                "creaseAngle" => {
                    if let Some(a) = self.parse_f32() {
                        ifs.crease_angle = a;
                    }
                }
                _ => self.skip_node_or_value(),
            }
        }
        if let Some(name) = def_name {
            self.def_geoms.insert(name, ifs.clone());
        }
        Some(ifs)
    }

    fn parse_coord_field(&mut self) -> Vec<[f32; 3]> {
        let mut def_name: Option<String> = None;
        if self.peek_atom() == Some("DEF") {
            self.pos += 1;
            if let Some(VrmlToken::Atom(n)) = self.next() {
                def_name = Some(n);
            }
        } else if self.peek_atom() == Some("USE") {
            self.pos += 1;
            if let Some(VrmlToken::Atom(n)) = self.next() {
                return self.def_coords.get(&n).cloned().unwrap_or_default();
            }
            return Vec::new();
        }
        let Some(VrmlToken::Atom(node_type)) = self.next() else {
            return Vec::new();
        };
        if node_type != "Coordinate" {
            if matches!(self.peek(), Some(VrmlToken::LBrace)) {
                self.skip_balanced(VrmlToken::LBrace, VrmlToken::RBrace);
            }
            return Vec::new();
        }
        if !self.eat_lbrace() {
            return Vec::new();
        }
        let mut points = Vec::new();
        while self.pos < self.tokens.len() && !self.eat_rbrace() {
            let Some(field) = self.peek_atom().map(str::to_string) else {
                self.pos += 1;
                continue;
            };
            self.pos += 1;
            if field == "point" {
                let floats = self.parse_f32_array();
                for chunk in floats.as_chunks::<3>().0 {
                    points.push([chunk[0], chunk[1], chunk[2]]);
                }
            } else {
                self.skip_node_or_value();
            }
        }
        if let Some(name) = def_name {
            self.def_coords.insert(name, points.clone());
        }
        points
    }

    fn parse_color_field(&mut self) -> Vec<[f32; 3]> {
        let mut def_name: Option<String> = None;
        if self.peek_atom() == Some("DEF") {
            self.pos += 1;
            if let Some(VrmlToken::Atom(n)) = self.next() {
                def_name = Some(n);
            }
        } else if self.peek_atom() == Some("USE") {
            self.pos += 1;
            if let Some(VrmlToken::Atom(n)) = self.next() {
                return self.def_colors.get(&n).cloned().unwrap_or_default();
            }
            return Vec::new();
        }
        let Some(VrmlToken::Atom(node_type)) = self.next() else {
            return Vec::new();
        };
        if node_type != "Color" {
            if matches!(self.peek(), Some(VrmlToken::LBrace)) {
                self.skip_balanced(VrmlToken::LBrace, VrmlToken::RBrace);
            }
            return Vec::new();
        }
        if !self.eat_lbrace() {
            return Vec::new();
        }
        let mut colors = Vec::new();
        while self.pos < self.tokens.len() && !self.eat_rbrace() {
            let Some(field) = self.peek_atom().map(str::to_string) else {
                self.pos += 1;
                continue;
            };
            self.pos += 1;
            if field == "color" {
                let floats = self.parse_f32_array();
                for chunk in floats.as_chunks::<3>().0 {
                    colors.push([
                        chunk[0].clamp(0.0, 1.0),
                        chunk[1].clamp(0.0, 1.0),
                        chunk[2].clamp(0.0, 1.0),
                    ]);
                }
            } else {
                self.skip_node_or_value();
            }
        }
        if let Some(name) = def_name {
            self.def_colors.insert(name, colors.clone());
        }
        colors
    }

    fn emit_ifs(
        &mut self,
        ifs: VrmlIfs,
        mat_opt: Option<PbrMaterial>,
        world: Mat4,
        def_name: Option<&str>,
    ) {
        if ifs.coords.is_empty() || ifs.coord_index.is_empty() {
            return;
        }
        let smooth = ifs.crease_angle > 0.5;
        let flip_winding = (!ifs.ccw) ^ (world.determinant() < 0.0);
        let has_colors = !ifs.colors.is_empty();
        let mut vertices: Vec<Vertex3D> = Vec::new();
        let mut vert_coord_ids: Vec<usize> = Vec::new();
        let mut smooth_accum = if smooth {
            vec![Vec3::ZERO; ifs.coords.len()]
        } else {
            Vec::new()
        };
        let mut poly_pos: Vec<u32> = Vec::new();
        let mut poly_col_idx: Vec<usize> = Vec::new();
        let mut face_idx = 0usize;

        let flush_poly = |poly_pos: &mut Vec<u32>,
                          poly_col_idx: &mut Vec<usize>,
                          vertices: &mut Vec<Vertex3D>,
                          vert_coord_ids: &mut Vec<usize>,
                          smooth_accum: &mut [Vec3],
                          face_idx: &mut usize| {
            if poly_pos.len() >= 3 {
                let fcol = if has_colors && !ifs.color_per_vertex {
                    let ci = ifs
                        .color_index
                        .get(*face_idx)
                        .copied()
                        .filter(|&v| v >= 0)
                        .map(|v| v as usize)
                        .unwrap_or(*face_idx);
                    ifs.colors
                        .get(ci)
                        .map(|c| [c[0], c[1], c[2], 1.0])
                        .unwrap_or([1.0, 1.0, 1.0, 1.0])
                } else {
                    [1.0, 1.0, 1.0, 1.0]
                };

                for i in 1..(poly_pos.len() - 1) {
                    let corners = if flip_winding {
                        [0, i + 1, i]
                    } else {
                        [0, i, i + 1]
                    };
                    let tri_start = vertices.len();
                    for c in corners {
                        let pi = poly_pos[c] as usize;
                        let p = world.transform_point3(Vec3::from_array(ifs.coords[pi])).to_array();
                        let col = if has_colors && ifs.color_per_vertex {
                            let ci = poly_col_idx.get(c).copied().unwrap_or(pi);
                            ifs.colors
                                .get(ci)
                                .map(|cc| [cc[0], cc[1], cc[2], 1.0])
                                .unwrap_or([1.0, 1.0, 1.0, 1.0])
                        } else {
                            fcol
                        };
                        vertices.push(Vertex3D {
                            position: p,
                            normal: [0.0, 0.0, 0.0],
                            color: col,
                            ..Vertex3D::default()
                        });
                        if smooth {
                            vert_coord_ids.push(pi);
                        }
                    }
                    if smooth {
                        let p0 = Vec3::from_array(vertices[tri_start].position);
                        let p1 = Vec3::from_array(vertices[tri_start + 1].position);
                        let p2 = Vec3::from_array(vertices[tri_start + 2].position);
                        let fn_w = (p1 - p0).cross(p2 - p0);
                        for c in corners {
                            smooth_accum[poly_pos[c] as usize] += fn_w;
                        }
                    }
                }
            }
            poly_pos.clear();
            poly_col_idx.clear();
            *face_idx += 1;
        };

        for (slot, &raw) in ifs.coord_index.iter().enumerate() {
            if raw < 0 {
                flush_poly(
                    &mut poly_pos,
                    &mut poly_col_idx,
                    &mut vertices,
                    &mut vert_coord_ids,
                    &mut smooth_accum,
                    &mut face_idx,
                );
                continue;
            }
            let vi = raw as usize;
            if vi >= ifs.coords.len() {
                continue;
            }
            poly_pos.push(raw as u32);
            if has_colors && ifs.color_per_vertex {
                let ci = ifs
                    .color_index
                    .get(slot)
                    .copied()
                    .filter(|&v| v >= 0)
                    .map(|v| v as usize)
                    .unwrap_or(vi);
                poly_col_idx.push(ci);
            }
        }
        if !poly_pos.is_empty() {
            flush_poly(
                &mut poly_pos,
                &mut poly_col_idx,
                &mut vertices,
                &mut vert_coord_ids,
                &mut smooth_accum,
                &mut face_idx,
            );
        }
        if vertices.is_empty() {
            return;
        }

        if smooth {
            for (v, &ci) in vertices.iter_mut().zip(&vert_coord_ids) {
                v.normal = smooth_accum[ci].normalize_or(Vec3::Y).to_array();
            }
        }
        compute_missing_normals_and_tangents(&mut vertices, &[], false);

        let mut mat = mat_opt.unwrap_or_default();
        if !ifs.solid {
            mat.double_sided = true;
        }
        let mat_idx = self.materials.len();
        self.materials.push(mat);

        let bounds = SceneBounds::from_positions(vertices.iter().map(|v| v.position));
        let name = def_name
            .map(str::to_string)
            .unwrap_or_else(|| format!("Shape_{}", self.primitives.len()));
        self.primitives.push(MeshPrimitive {
            name,
            node_index: 0,
            material_index: Some(mat_idx),
            topology: PrimitiveTopologyMode::Triangles,
            vertices,
            indices: Vec::new(),
            morph_targets: Vec::new(),
            skin_index: None,
            bounds,
        });
    }
}

pub fn load_wrl(bytes: &[u8], title: &str) -> Result<Scene3D> {
    let stripped = bytes.strip_prefix(&[0xEF, 0xBB, 0xBF]).unwrap_or(bytes);
    let text = String::from_utf8_lossy(stripped);
    let first_line = text
        .lines()
        .map(str::trim)
        .find(|l| !l.is_empty())
        .unwrap_or("");
    let looks_vrml2 = first_line.starts_with("#VRML V2.0")
        || text.contains("IndexedFaceSet") && !first_line.starts_with("#VRML V1.0");
    if !looks_vrml2 {
        return Err(ViewerError::DecodeError(format!(
            "unsupported VRML header '{first_line}'"
        )));
    }

    let tokens = tokenize_vrml(&text);
    let mut parser = VrmlParser::new(tokens);
    parser.parse_top_level();

    if parser.primitives.is_empty() {
        return Err(ViewerError::DecodeError(
            "VRML 2.0 file contains no IndexedFaceSet geometry".to_string(),
        ));
    }

    let mut materials = parser.materials;
    if materials.is_empty() {
        materials.push(PbrMaterial::default());
    }
    let nodes = make_single_root_node(title, parser.primitives.len());
    Ok(Scene3D {
        format: Model3DFormat::Wrl,
        title: title.to_string(),
        nodes,
        roots: vec![0],
        primitives: parser.primitives,
        materials,
        textures: Vec::new(),
        skins: Vec::new(),
        animations: Vec::new(),
        bounds: SceneBounds::default(),
        stats: Default::default(),
        warnings: Vec::new(),
    })
}

// ---------------------------------------------------------------------------
// Shared binary / XML helpers
// ---------------------------------------------------------------------------

fn attr_str<R: std::io::BufRead>(
    reader: &XmlReader<R>,
    attr: &quick_xml::events::attributes::Attribute<'_>,
) -> String {
    attr.decode_and_unescape_value(reader.decoder())
        .map(|s| s.into_owned())
        .unwrap_or_default()
}

fn parse_hex_rgba(s: &str) -> Option<[f32; 4]> {
    let hex = s.trim().strip_prefix('#')?;
    if hex.len() < 6 {
        return None;
    }
    let r = u8::from_str_radix(&hex[0..2], 16).ok()? as f32 / 255.0;
    let g = u8::from_str_radix(&hex[2..4], 16).ok()? as f32 / 255.0;
    let b = u8::from_str_radix(&hex[4..6], 16).ok()? as f32 / 255.0;
    let a = if hex.len() >= 8 {
        u8::from_str_radix(&hex[6..8], 16).ok()? as f32 / 255.0
    } else {
        1.0
    };
    Some([r, g, b, a])
}

#[inline]
fn read_u16_le(b: &[u8], off: usize) -> u16 {
    u16::from_le_bytes([b[off], b[off + 1]])
}

#[inline]
fn read_i16_le(b: &[u8], off: usize) -> i16 {
    i16::from_le_bytes([b[off], b[off + 1]])
}

#[inline]
fn read_u32_le(b: &[u8], off: usize) -> u32 {
    u32::from_le_bytes([b[off], b[off + 1], b[off + 2], b[off + 3]])
}

#[inline]
fn read_i32_le(b: &[u8], off: usize) -> i32 {
    i32::from_le_bytes([b[off], b[off + 1], b[off + 2], b[off + 3]])
}

#[inline]
fn read_f32_le(b: &[u8], off: usize) -> f32 {
    f32::from_le_bytes([b[off], b[off + 1], b[off + 2], b[off + 3]])
}

#[inline]
fn read_f64_le(b: &[u8], off: usize) -> f64 {
    f64::from_le_bytes([
        b[off],
        b[off + 1],
        b[off + 2],
        b[off + 3],
        b[off + 4],
        b[off + 5],
        b[off + 6],
        b[off + 7],
    ])
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn obj_missing_and_spaced_mtl_falls_back_to_default_material() {
        let obj = b"\
mtllib my missing material file.mtl
usemtl GhostMat
v 0 0 0
v 1 0 0
v 0 1 0
f 1 2 3
";
        let scene = load_obj(obj, Path::new("C:/nonexistent/spaced.obj"), "spaced")
            .expect("OBJ with missing spaced mtllib should still load");
        assert_eq!(scene.format, Model3DFormat::Obj);
        assert_eq!(scene.primitives.len(), 1);
        assert!(!scene.materials.is_empty());
        assert!(!scene.warnings.is_empty());
    }

    #[test]
    fn obj_negative_and_oob_indices_use_tolerant_fallback() {
        let obj = b"\
mtllib broken.mtl
v 0 0 0
v 1 0 0
v 0 1 0
v 1 1 0
f -4 -3 -2
f 1// 2// 4//
f 1 999 2
";
        let scene = load_obj(obj, Path::new("C:/nonexistent/quirky.obj"), "quirky")
            .expect("OBJ with negative/OOB indices should load via fallback");
        assert_eq!(scene.primitives.len(), 1);
        let prim = &scene.primitives[0];
        assert!(prim.vertices.len() >= 3);
        let tri_count = if prim.indices.is_empty() {
            prim.vertices.len() / 3
        } else {
            prim.indices.len() / 3
        };
        assert_eq!(tri_count, 2);
    }

    #[test]
    fn obj_malformed_and_non_utf8_mtl_retries_without_mtl() {
        let dir = tempfile::tempdir().expect("tempdir");
        let mtl_path = dir.path().join("bad.mtl");
        // Write invalid UTF-8 + broken Kd line
        std::fs::write(&mtl_path, b"newmtl Broken\nKd \xFF\xFE not_a_float\n").expect("write mtl");
        let obj_path = dir.path().join("model.obj");
        let obj = b"\
mtllib bad.mtl
usemtl Broken
v 0 0 0
v 1 0 0
v 0 1 0
f 1 2 3
";
        std::fs::write(&obj_path, obj).expect("write obj");
        let scene = load_obj(obj, &obj_path, "model")
            .expect("OBJ with malformed non-UTF-8 .mtl should still load");
        assert_eq!(scene.primitives.len(), 1);
        assert_eq!(scene.materials.len(), 1);
    }

    #[test]
    fn wrl_pedestal_parses_geometry_and_material() {
        let wrl = br#"#VRML V2.0 utf8
Shape {
  appearance Appearance {
    material Material { diffuseColor 0.85 0.25 0.35 specularColor 0.9 0.9 0.9 shininess 0.6 }
  }
  geometry IndexedFaceSet {
    coord Coordinate {
      point [ -1 0 -1, 1 0 -1, 1 0 1, -1 0 1, -0.6 1.8 -0.6, 0.6 1.8 -0.6, 0.6 1.8 0.6, -0.6 1.8 0.6 ]
    }
    coordIndex [
      0, 1, 2, 3, -1,
      4, 7, 6, 5, -1,
      0, 4, 5, 1, -1,
      1, 5, 6, 2, -1,
      2, 6, 7, 3, -1,
      3, 7, 4, 0, -1
    ]
  }
}
"#;
        let scene = load_wrl(wrl, "05_vrml_pedestal").expect("VRML pedestal should parse");
        assert_eq!(scene.format, Model3DFormat::Wrl);
        assert_eq!(scene.primitives.len(), 1);
        // 6 quads -> 12 triangles -> 36 unindexed vertices
        assert_eq!(scene.primitives[0].vertices.len(), 36);
        let m = &scene.materials[0];
        assert!((m.base_color_factor[0] - 0.85).abs() < 1e-4);
        assert!((m.base_color_factor[1] - 0.25).abs() < 1e-4);
        assert!((m.base_color_factor[2] - 0.35).abs() < 1e-4);
        assert!((m.roughness_factor - 0.4).abs() < 1e-4);
        assert!((scene.primitives[0].bounds.max[1] - 1.8).abs() < 1e-4);
    }

    #[test]
    fn wrl_nested_transforms_and_multiple_shapes() {
        let wrl = br#"#VRML V2.0 utf8
# Outer transform with comment & commas
Transform {
  translation 10, 0, 0
  children [
    Group {
      children [
        DEF BaseShape Shape {
          appearance Appearance {
            material DEF SharedMat Material {
              diffuseColor 0.2 0.7 0.4
              emissiveColor 0.1 0.0 0.0
              transparency 0.5
            }
          }
          geometry IndexedFaceSet {
            coord Coordinate { point [ 0 0 0, 1 0 0, 0 1 0 ] }
            coordIndex [ 0 1 2 -1 ]
          }
        }
        Transform {
          translation 0 2 0
          rotation 0 0 1 1.5707963
          scale 2 2 2
          children [
            Shape {
              appearance Appearance { material USE SharedMat }
              geometry IndexedFaceSet {
                solid FALSE
                coord Coordinate { point [ 0 0 0, 1 0 0, 0 1 0 ] }
                coordIndex [ 0, 1, 2, -1 ]
              }
            }
          ]
        }
      ]
    }
  ]
}
"#;
        let scene = load_wrl(wrl, "nested").expect("nested VRML should parse");
        assert_eq!(scene.primitives.len(), 2);
        assert_eq!(scene.primitives[0].name, "BaseShape");
        assert!((scene.primitives[0].bounds.min[0] - 10.0).abs() < 1e-4);
        assert!((scene.primitives[1].bounds.max[1] - 4.0).abs() < 1e-3);
        assert!((scene.primitives[1].bounds.min[0] - 8.0).abs() < 1e-3);
        assert!(scene.materials[1].double_sided);
        assert_eq!(scene.materials[0].alpha_mode, AlphaMode::Blend);
        assert!((scene.materials[0].base_color_factor[3] - 0.5).abs() < 1e-4);
    }
}
