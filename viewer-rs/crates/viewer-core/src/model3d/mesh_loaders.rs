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
// Wavefront OBJ + MTL
// ---------------------------------------------------------------------------

pub fn load_obj(bytes: &[u8], path: &Path, title: &str) -> Result<Scene3D> {
    let base_dir = path.parent().unwrap_or_else(|| Path::new("."));
    let mut warnings = Vec::new();
    let opts = tobj::LoadOptions {
        triangulate: true,
        single_index: true,
        ignore_points: true,
        ignore_lines: true,
    };
    let mut reader = BufReader::new(Cursor::new(bytes));
    let (models, mtls_res) = tobj::load_obj_buf(&mut reader, &opts, |mtl_path| {
        let full = base_dir.join(mtl_path);
        match std::fs::read(&full) {
            Ok(data) => {
                let mut r = BufReader::new(Cursor::new(data));
                tobj::load_mtl_buf(&mut r)
            }
            Err(_) => {
                if let Some(name) = mtl_path.file_name() {
                    if let Ok(data) = std::fs::read(base_dir.join(name)) {
                        let mut r = BufReader::new(Cursor::new(data));
                        return tobj::load_mtl_buf(&mut r);
                    }
                }
                Err(tobj::LoadError::OpenFileFailed)
            }
        }
    })
    .map_err(|e| ViewerError::DecodeError(format!("OBJ parse error: {e}")))?;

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

    let mut materials: Vec<PbrMaterial> = Vec::new();
    if let Ok(mtl_list) = mtls_res {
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
            } else if let Some(t) = mtl.unknown_param.get("map_Bump").or_else(|| mtl.unknown_param.get("bump")) {
                pbr.normal_texture = load_tex(t, false);
            }
            if let Some(t) = &mtl.shininess_texture {
                pbr.metallic_roughness_texture = load_tex(t, false);
            } else if let Some(t) = mtl.unknown_param.get("map_Pr").or_else(|| mtl.unknown_param.get("map_Pm")) {
                pbr.metallic_roughness_texture = load_tex(t, false);
            }
            materials.push(pbr);
        }
    }
    if materials.is_empty() {
        materials.push(PbrMaterial::default());
    }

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
        primitives.push(MeshPrimitive {
            name: if model.name.is_empty() {
                format!("Object_{}", primitives.len())
            } else {
                model.name
            },
            node_index: 0,
            material_index: m.material_id.or(Some(0)),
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
