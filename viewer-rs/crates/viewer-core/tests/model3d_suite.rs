use std::collections::HashSet;
use std::io::{Cursor, Write};
use std::path::Path;
use std::time::Instant;

use base64::Engine;
use glam::{Mat4, Quat, Vec3};
use viewer_core::{
    apply_morph_targets, evaluate_pose, load_model3d_file, sniff_bytes, sniff_file,
    AnimationChannel, AnimationChannelTarget, AnimationClip, AnimationInterpolation, AudioFormat,
    ContainerKind, DataCodeFormat, DocumentFormat, ImageFormat, MeshPrimitive, Model3DEvent,
    Model3DFormat, Model3DScheduler, PbrMaterial, PrimitiveTopologyMode, Scene3D, SceneBounds,
    SceneNode, ShadingMode, SkinData, TabId, TabMeta, Vertex3D, VideoFormat,
    ALL_AUDIO_EXTENSIONS, ALL_DATA_CODE_EXTENSIONS, ALL_DOCUMENT_EXTENSIONS,
    ALL_MODEL3D_EXTENSIONS, ALL_VIDEO_EXTENSIONS, EXCLUDED_MEDIA_EXTENSIONS,
};

fn make_zip(entries: &[(&str, &[u8])]) -> Vec<u8> {
    let mut buf = Cursor::new(Vec::new());
    {
        let mut zw = zip::ZipWriter::new(&mut buf);
        let opts = zip::write::SimpleFileOptions::default()
            .compression_method(zip::CompressionMethod::Stored);
        for (name, data) in entries {
            zw.start_file(*name, opts).expect("start_file");
            zw.write_all(data).expect("write_all");
        }
        zw.finish().expect("finish zip");
    }
    buf.into_inner()
}

fn make_1x1_png(r: u8, g: u8, b: u8, a: u8) -> Vec<u8> {
    let img = image::RgbaImage::from_pixel(1, 1, image::Rgba([r, g, b, a]));
    let mut out = Cursor::new(Vec::new());
    img.write_to(&mut out, image::ImageFormat::Png)
        .expect("encode png");
    out.into_inner()
}

fn push_f32s(buf: &mut Vec<u8>, vals: &[f32]) {
    for &v in vals {
        buf.extend_from_slice(&v.to_le_bytes());
    }
}

fn push_u16s(buf: &mut Vec<u8>, vals: &[u16]) {
    for &v in vals {
        buf.extend_from_slice(&v.to_le_bytes());
    }
}

/// Build a valid `.glb` containing:
/// - 1 triangle mesh with positions, UVs, morph target ("Stretch"), skin joints/weights
/// - 1 PBR material with `KHR_materials_emissive_strength`, `KHR_materials_unlit`, `KHR_texture_transform`, and embedded 1x1 PNG
/// - 2-node skeleton + Linear/Step/CubicSpline animation channels
fn make_rich_glb() -> (Vec<u8>, Vec<u8>) {
    let mut bin = Vec::new();
    // 0: positions (3 * vec3 = 36 bytes)
    let pos_off = bin.len();
    push_f32s(
        &mut bin,
        &[0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0],
    );
    let pos_len = bin.len() - pos_off;

    // 1: uvs (3 * vec2 = 24 bytes)
    let uv_off = bin.len();
    push_f32s(&mut bin, &[0.0, 0.0, 1.0, 0.0, 0.0, 1.0]);
    let uv_len = bin.len() - uv_off;

    // 2: indices (3 * u16 = 6 bytes, padded to 4)
    let idx_off = bin.len();
    push_u16s(&mut bin, &[0, 1, 2]);
    let idx_len = bin.len() - idx_off;
    while bin.len() % 4 != 0 {
        bin.push(0);
    }

    // 3: morph target POSITION delta (3 * vec3 = 36 bytes)
    let morph_off = bin.len();
    push_f32s(&mut bin, &[0.0, 0.0, 0.0, 0.5, 0.0, 0.0, 0.0, 0.5, 0.0]);
    let morph_len = bin.len() - morph_off;

    // 4: JOINTS_0 (3 * u8x4 = 12 bytes)
    let jnt_off = bin.len();
    bin.extend_from_slice(&[0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0]);
    let jnt_len = bin.len() - jnt_off;

    // 5: WEIGHTS_0 (3 * vec4 = 48 bytes)
    let wgt_off = bin.len();
    push_f32s(
        &mut bin,
        &[
            1.0, 0.0, 0.0, 0.0, 0.5, 0.5, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0,
        ],
    );
    let wgt_len = bin.len() - wgt_off;

    // 6: IBMs (2 * mat4 = 128 bytes)
    let ibm_off = bin.len();
    let ibm0 = Mat4::IDENTITY.to_cols_array();
    let ibm1 = Mat4::from_translation(Vec3::new(0.0, -1.0, 0.0)).to_cols_array();
    push_f32s(&mut bin, &ibm0);
    push_f32s(&mut bin, &ibm1);
    let ibm_len = bin.len() - ibm_off;

    // 7: anim timestamps (2 * f32 = 8 bytes)
    let t_off = bin.len();
    push_f32s(&mut bin, &[0.0, 1.0]);
    let t_len = bin.len() - t_off;

    // 8: anim translations (2 * vec3 = 24 bytes)
    let tr_off = bin.len();
    push_f32s(&mut bin, &[0.0, 1.0, 0.0, 2.0, 1.0, 0.0]);
    let tr_len = bin.len() - tr_off;

    // 9: embedded PNG
    let png = make_1x1_png(220, 64, 32, 255);
    let png_off = bin.len();
    bin.extend_from_slice(&png);
    let png_len = bin.len() - png_off;
    while bin.len() % 4 != 0 {
        bin.push(0);
    }

    let json = serde_json::json!({
        "asset": { "version": "2.0" },
        "extensionsUsed": [
            "KHR_materials_emissive_strength",
            "KHR_materials_unlit",
            "KHR_texture_transform"
        ],
        "scene": 0,
        "scenes": [{ "nodes": [0, 1] }],
        "nodes": [
            { "name": "MeshNode", "mesh": 0, "skin": 0 },
            { "name": "RootBone", "children": [2] },
            { "name": "ChildBone", "translation": [0.0, 1.0, 0.0] }
        ],
        "skins": [{
            "name": "TestRig",
            "joints": [1, 2],
            "inverseBindMatrices": 6
        }],
        "meshes": [{
            "name": "HeroTri",
            "extras": { "targetNames": ["Stretch"] },
            "primitives": [{
                "attributes": {
                    "POSITION": 0,
                    "TEXCOORD_0": 1,
                    "JOINTS_0": 4,
                    "WEIGHTS_0": 5
                },
                "indices": 2,
                "material": 0,
                "targets": [{ "POSITION": 3 }]
            }]
        }],
        "materials": [{
            "name": "HeroMat",
            "pbrMetallicRoughness": {
                "baseColorFactor": [1.0, 1.0, 1.0, 1.0],
                "metallicFactor": 0.2,
                "roughnessFactor": 0.4,
                "baseColorTexture": {
                    "index": 0,
                    "extensions": {
                        "KHR_texture_transform": {
                            "offset": [0.1, 0.2],
                            "scale": [2.0, 3.0],
                            "rotation": 0.5
                        }
                    }
                }
            },
            "emissiveFactor": [0.5, 0.2, 0.1],
            "extensions": {
                "KHR_materials_emissive_strength": { "emissiveStrength": 4.0 },
                "KHR_materials_unlit": {}
            }
        }],
        "textures": [{ "source": 0 }],
        "images": [{ "bufferView": 9, "mimeType": "image/png" }],
        "buffers": [{ "byteLength": bin.len() }],
        "bufferViews": [
            { "buffer": 0, "byteOffset": pos_off, "byteLength": pos_len, "target": 34962 },
            { "buffer": 0, "byteOffset": uv_off, "byteLength": uv_len, "target": 34962 },
            { "buffer": 0, "byteOffset": idx_off, "byteLength": idx_len, "target": 34963 },
            { "buffer": 0, "byteOffset": morph_off, "byteLength": morph_len, "target": 34962 },
            { "buffer": 0, "byteOffset": jnt_off, "byteLength": jnt_len, "target": 34962 },
            { "buffer": 0, "byteOffset": wgt_off, "byteLength": wgt_len, "target": 34962 },
            { "buffer": 0, "byteOffset": ibm_off, "byteLength": ibm_len },
            { "buffer": 0, "byteOffset": t_off, "byteLength": t_len },
            { "buffer": 0, "byteOffset": tr_off, "byteLength": tr_len },
            { "buffer": 0, "byteOffset": png_off, "byteLength": png_len }
        ],
        "accessors": [
            { "bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3", "min": [0.0, 0.0, 0.0], "max": [1.0, 1.0, 0.0] },
            { "bufferView": 1, "componentType": 5126, "count": 3, "type": "VEC2" },
            { "bufferView": 2, "componentType": 5123, "count": 3, "type": "SCALAR" },
            { "bufferView": 3, "componentType": 5126, "count": 3, "type": "VEC3", "min": [0.0, 0.0, 0.0], "max": [0.5, 0.5, 0.0] },
            { "bufferView": 4, "componentType": 5121, "count": 3, "type": "VEC4" },
            { "bufferView": 5, "componentType": 5126, "count": 3, "type": "VEC4" },
            { "bufferView": 6, "componentType": 5126, "count": 2, "type": "MAT4" },
            { "bufferView": 7, "componentType": 5126, "count": 2, "type": "SCALAR", "min": [0.0], "max": [1.0] },
            { "bufferView": 8, "componentType": 5126, "count": 2, "type": "VEC3" }
        ],
        "animations": [{
            "name": "Slide",
            "samplers": [{ "input": 7, "output": 8, "interpolation": "LINEAR" }],
            "channels": [{ "sampler": 0, "target": { "node": 2, "path": "translation" } }]
        }]
    });

    let mut json_bytes = serde_json::to_vec(&json).expect("json");
    while json_bytes.len() % 4 != 0 {
        json_bytes.push(b' ');
    }

    let total_len = 12 + 8 + json_bytes.len() + 8 + bin.len();
    let mut glb = Vec::with_capacity(total_len);
    glb.extend_from_slice(b"glTF");
    glb.extend_from_slice(&2u32.to_le_bytes());
    glb.extend_from_slice(&(total_len as u32).to_le_bytes());
    glb.extend_from_slice(&(json_bytes.len() as u32).to_le_bytes());
    glb.extend_from_slice(b"JSON");
    glb.extend_from_slice(&json_bytes);
    glb.extend_from_slice(&(bin.len() as u32).to_le_bytes());
    glb.extend_from_slice(b"BIN\0");
    glb.extend_from_slice(&bin);
    (glb, bin)
}

fn make_minimal_gltf_pair() -> (Vec<u8>, Vec<u8>, Vec<u8>) {
    let mut bin = Vec::new();
    push_f32s(&mut bin, &[0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0]);
    let png = make_1x1_png(16, 180, 220, 255);
    let json = serde_json::json!({
        "asset": { "version": "2.0" },
        "extensionsUsed": ["KHR_materials_pbrSpecularGlossiness"],
        "nodes": [{ "mesh": 0 }],
        "scenes": [{ "nodes": [0] }],
        "meshes": [{
            "primitives": [{
                "attributes": { "POSITION": 0 },
                "material": 0
            }]
        }],
        "materials": [{
            "name": "SpecGlossMat",
            "extensions": {
                "KHR_materials_pbrSpecularGlossiness": {
                    "diffuseFactor": [0.9, 0.4, 0.2, 1.0],
                    "specularFactor": [0.8, 0.8, 0.8],
                    "glossinessFactor": 0.75,
                    "diffuseTexture": { "index": 0 }
                }
            }
        }],
        "textures": [{ "source": 0 }],
        "images": [{ "uri": "albedo.png" }],
        "buffers": [{ "uri": "geom.bin", "byteLength": bin.len() }],
        "bufferViews": [{ "buffer": 0, "byteOffset": 0, "byteLength": bin.len() }],
        "accessors": [{
            "bufferView": 0,
            "componentType": 5126,
            "count": 3,
            "type": "VEC3",
            "min": [0.0, 0.0, 0.0],
            "max": [1.0, 1.0, 0.0]
        }]
    });
    (serde_json::to_vec(&json).expect("gltf json"), bin, png)
}

fn make_minimal_ascii_fbx() -> Vec<u8> {
    let fbx = r#"; FBX 7.4.0 project file
FBXHeaderExtension:  {
	FBXHeaderVersion: 1003
	FBXVersion: 7400
}
Objects:  {
	Geometry: 1001, "Geometry::Tri", "Mesh" {
		Vertices: *9 {
			a: 0,0,0,1,0,0,0,1,0
		}
		PolygonVertexIndex: *3 {
			a: 0,1,-3
		}
		GeometryVersion: 124
	}
	Model: 2001, "Model::TriObj", "Mesh" {
		Version: 232
		Properties70:  {
			P: "Lcl Translation", "Lcl Translation", "", "A",0,0,0
		}
	}
	Material: 3001, "Material::RedMat", "" {
		Version: 102
		ShadingModel: "phong"
		Properties70:  {
			P: "DiffuseColor", "Color", "", "A",0.8,0.1,0.1
		}
	}
}
Connections:  {
	C: "OO",2001,0
	C: "OO",1001,2001
	C: "OO",3001,2001
}
"#;
    fbx.as_bytes().to_vec()
}

fn make_binary_stl(header_prefix: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(84 + 50);
    let mut hdr = [0u8; 80];
    let copy_len = header_prefix.len().min(80);
    hdr[..copy_len].copy_from_slice(&header_prefix[..copy_len]);
    out.extend_from_slice(&hdr);
    out.extend_from_slice(&1u32.to_le_bytes());
    // normal
    push_f32s(&mut out, &[0.0, 0.0, 1.0]);
    // 3 vertices
    push_f32s(
        &mut out,
        &[0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0],
    );
    // attribute byte count
    out.extend_from_slice(&0u16.to_le_bytes());
    out
}

fn make_vox_two_adjacent_voxels() -> Vec<u8> {
    let mut size_data = Vec::new();
    size_data.extend_from_slice(&4u32.to_le_bytes());
    size_data.extend_from_slice(&4u32.to_le_bytes());
    size_data.extend_from_slice(&4u32.to_le_bytes());

    let mut xyzi_data = Vec::new();
    xyzi_data.extend_from_slice(&2u32.to_le_bytes());
    // Two adjacent voxels along X: 12 - 2 shared = 10 exposed faces = 20 tris
    xyzi_data.extend_from_slice(&[0, 0, 0, 1]);
    xyzi_data.extend_from_slice(&[1, 0, 0, 2]);

    let mut children = Vec::new();
    children.extend_from_slice(b"SIZE");
    children.extend_from_slice(&(size_data.len() as u32).to_le_bytes());
    children.extend_from_slice(&0u32.to_le_bytes());
    children.extend_from_slice(&size_data);

    children.extend_from_slice(b"XYZI");
    children.extend_from_slice(&(xyzi_data.len() as u32).to_le_bytes());
    children.extend_from_slice(&0u32.to_le_bytes());
    children.extend_from_slice(&xyzi_data);

    let mut out = Vec::new();
    out.extend_from_slice(b"VOX ");
    out.extend_from_slice(&150u32.to_le_bytes());
    out.extend_from_slice(b"MAIN");
    out.extend_from_slice(&0u32.to_le_bytes());
    out.extend_from_slice(&(children.len() as u32).to_le_bytes());
    out.extend_from_slice(&children);
    out
}

fn make_minimal_md2() -> Vec<u8> {
    let num_xyz = 3u32;
    let num_st = 3u32;
    let num_tris = 1u32;
    let num_frames = 2u32;
    let frame_size = 40 + num_xyz * 4;
    let ofs_skins = 68u32;
    let ofs_st = ofs_skins;
    let ofs_tris = ofs_st + num_st * 4;
    let ofs_frames = ofs_tris + num_tris * 12;
    let ofs_glcmds = ofs_frames + num_frames * frame_size;
    let ofs_end = ofs_glcmds;

    let mut out = Vec::with_capacity(ofs_end as usize);
    out.extend_from_slice(b"IDP2");
    for v in [
        8u32,         // version
        64,           // skinwidth
        64,           // skinheight
        frame_size,   // framesize
        0,            // num_skins
        num_xyz,      // num_xyz
        num_st,       // num_st
        num_tris,     // num_tris
        0,            // num_glcmds
        num_frames,   // num_frames
        ofs_skins,    // ofs_skins
        ofs_st,       // ofs_st
        ofs_tris,     // ofs_tris
        ofs_frames,   // ofs_frames
        ofs_glcmds,   // ofs_glcmds
        ofs_end,      // ofs_end
    ] {
        out.extend_from_slice(&v.to_le_bytes());
    }
    // ST coords
    for (s, t) in [(0i16, 0i16), (64, 0), (0, 64)] {
        out.extend_from_slice(&s.to_le_bytes());
        out.extend_from_slice(&t.to_le_bytes());
    }
    // 1 triangle
    for idx in [0u16, 1, 2, 0, 1, 2] {
        out.extend_from_slice(&idx.to_le_bytes());
    }
    // Frame 0
    push_f32s(&mut out, &[0.1, 0.1, 0.1, 0.0, 0.0, 0.0]);
    let mut name0 = [0u8; 16];
    name0[..4].copy_from_slice(b"idle");
    out.extend_from_slice(&name0);
    out.extend_from_slice(&[0, 0, 0, 0, 10, 0, 0, 0, 0, 10, 0, 0]);

    // Frame 1 (shifted up along Z -> Y-up)
    push_f32s(&mut out, &[0.1, 0.1, 0.1, 0.0, 0.0, 1.0]);
    let mut name1 = [0u8; 16];
    name1[..4].copy_from_slice(b"jump");
    out.extend_from_slice(&name1);
    out.extend_from_slice(&[0, 0, 0, 0, 10, 0, 0, 0, 0, 10, 0, 0]);
    out
}

fn time_load(path: &Path, fmt: Model3DFormat) -> Scene3D {
    let t0 = Instant::now();
    let scene = load_model3d_file(path, fmt)
        .unwrap_or_else(|e| panic!("failed to load {fmt:?} ({}): {e}", path.display()));
    let ms = t0.elapsed().as_secs_f64() * 1000.0;
    println!(
        "MODEL3D_TIMING fmt={fmt:?} ms={ms:.3} verts={} tris={} pts={} meshes={} mats={} tex={} bones={} anims={}",
        scene.stats.vertices,
        scene.stats.triangles,
        scene.stats.points,
        scene.stats.meshes,
        scene.stats.materials,
        scene.stats.textures,
        scene.stats.bones,
        scene.stats.animations,
    );
    scene
}

#[test]
fn load_all_14_model3d_formats_and_winerror32() {
    let dir = tempfile::tempdir().expect("tempdir");

    // 1. GLB
    let (glb_bytes, _) = make_rich_glb();
    let glb_path = dir.path().join("hero.glb");
    std::fs::write(&glb_path, &glb_bytes).expect("write glb");
    assert_eq!(sniff_file(&glb_path).unwrap().model3d_format, Some(Model3DFormat::Glb));
    let glb = time_load(&glb_path, Model3DFormat::Glb);
    assert_eq!(glb.stats.triangles, 1);
    assert_eq!(glb.stats.textures, 1);
    assert_eq!(glb.stats.bones, 2);
    assert_eq!(glb.stats.animations, 1);
    assert!(glb.materials[0].unlit);
    assert!((glb.materials[0].emissive_factor[0] - 2.0).abs() < 1e-4);
    assert_eq!(glb.materials[0].uv_offset, [0.1, 0.2]);
    assert_eq!(glb.materials[0].uv_scale, [2.0, 3.0]);
    assert_eq!(glb.primitives[0].morph_targets.len(), 1);
    assert_eq!(glb.primitives[0].morph_targets[0].name, "Stretch");
    std::fs::remove_file(&glb_path).expect("WinError 32: delete glb immediately after load");

    // 2. glTF (+ external .bin + external .png + KHR_materials_pbrSpecularGlossiness)
    let (gltf_bytes, bin_bytes, png_bytes) = make_minimal_gltf_pair();
    let gltf_path = dir.path().join("ext.gltf");
    std::fs::write(&gltf_path, &gltf_bytes).expect("write gltf");
    std::fs::write(dir.path().join("geom.bin"), &bin_bytes).expect("write bin");
    std::fs::write(dir.path().join("albedo.png"), &png_bytes).expect("write png");
    assert_eq!(sniff_file(&gltf_path).unwrap().model3d_format, Some(Model3DFormat::Gltf));
    let gltf = time_load(&gltf_path, Model3DFormat::Gltf);
    assert_eq!(gltf.stats.triangles, 1);
    assert_eq!(gltf.stats.textures, 1);
    assert!((gltf.materials[0].roughness_factor - 0.25).abs() < 1e-4);

    // 3. FBX (minimal ASCII via ufbx)
    let fbx_path = dir.path().join("cube.fbx");
    std::fs::write(&fbx_path, make_minimal_ascii_fbx()).expect("write fbx");
    assert_eq!(sniff_file(&fbx_path).unwrap().model3d_format, Some(Model3DFormat::Fbx));
    let fbx = time_load(&fbx_path, Model3DFormat::Fbx);
    assert_eq!(fbx.stats.triangles, 1);
    assert!(!fbx.materials.is_empty());
    std::fs::remove_file(&fbx_path).expect("WinError 32: delete fbx immediately after load");

    // 4. OBJ + MTL + texture
    let obj_path = dir.path().join("quad.obj");
    std::fs::write(dir.path().join("tex.png"), make_1x1_png(100, 200, 50, 255)).expect("write tex");
    std::fs::write(
        dir.path().join("quad.mtl"),
        "newmtl GreenMat\nKd 0.1 0.8 0.2\nNs 50\nmap_Kd tex.png\n",
    )
    .expect("write mtl");
    std::fs::write(
        &obj_path,
        "mtllib quad.mtl\nusemtl GreenMat\nv 0 0 0\nv 1 0 0\nv 1 1 0\nv 0 1 0\nvt 0 0\nvt 1 0\nvt 1 1\nvt 0 1\nf 1/1 2/2 3/3 4/4\n",
    )
    .expect("write obj");
    let obj = time_load(&obj_path, Model3DFormat::Obj);
    assert_eq!(obj.stats.triangles, 2);
    assert_eq!(obj.stats.textures, 1);

    // 5. STL (binary with deceptive "solid " header + ASCII)
    let stl_bin_path = dir.path().join("solid_bin.stl");
    let deceptive_stl = make_binary_stl(b"solid deceptive_binary_header");
    assert_eq!(
        sniff_bytes(&deceptive_stl, Some(Path::new("solid_bin.stl"))).model3d_format,
        Some(Model3DFormat::Stl)
    );
    std::fs::write(&stl_bin_path, &deceptive_stl).expect("write binary stl");
    let stl_bin = time_load(&stl_bin_path, Model3DFormat::Stl);
    assert_eq!(stl_bin.stats.triangles, 1);
    std::fs::remove_file(&stl_bin_path).expect("WinError 32: delete stl immediately after load");

    let stl_ascii_path = dir.path().join("tri.stl");
    std::fs::write(
        &stl_ascii_path,
        "solid tri\nfacet normal 0 0 1\nouter loop\nvertex 0 0 0\nvertex 1 0 0\nvertex 0 1 0\nendloop\nendfacet\nendsolid tri\n",
    )
    .expect("write ascii stl");
    let stl_ascii = time_load(&stl_ascii_path, Model3DFormat::Stl);
    assert_eq!(stl_ascii.stats.triangles, 1);

    // 6. PLY (ASCII quad mesh + binary LE point cloud + binary BE triangle)
    let ply_mesh_path = dir.path().join("quad.ply");
    std::fs::write(
        &ply_mesh_path,
        "ply\nformat ascii 1.0\nelement vertex 4\nproperty float x\nproperty float y\nproperty float z\nelement face 1\nproperty list uchar int vertex_indices\nend_header\n0 0 0\n1 0 0\n1 1 0\n0 1 0\n4 0 1 2 3\n",
    )
    .expect("write ply mesh");
    let ply_mesh = time_load(&ply_mesh_path, Model3DFormat::Ply);
    assert_eq!(ply_mesh.stats.triangles, 2);
    assert_eq!(ply_mesh.primitives[0].topology, PrimitiveTopologyMode::Triangles);

    let mut ply_bin = b"ply\nformat binary_little_endian 1.0\nelement vertex 2\nproperty float x\nproperty float y\nproperty float z\nproperty uchar red\nproperty uchar green\nproperty uchar blue\nend_header\n".to_vec();
    push_f32s(&mut ply_bin, &[0.0, 0.0, 0.0]);
    ply_bin.extend_from_slice(&[255, 0, 0]);
    push_f32s(&mut ply_bin, &[1.0, 2.0, 3.0]);
    ply_bin.extend_from_slice(&[0, 255, 0]);
    let ply_pc_path = dir.path().join("cloud.ply");
    std::fs::write(&ply_pc_path, &ply_bin).expect("write ply pc");
    let ply_pc = time_load(&ply_pc_path, Model3DFormat::Ply);
    assert_eq!(ply_pc.primitives[0].topology, PrimitiveTopologyMode::Points);
    assert_eq!(ply_pc.stats.points, 2);

    // 7. 3MF
    let tmf_xml = br##"<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">
  <resources>
    <basematerials id="1">
      <base name="Orange" displaycolor="#FF8000"/>
    </basematerials>
    <object id="2" type="model" name="Plate" pid="1" pindex="0">
      <mesh>
        <vertices>
          <vertex x="0" y="0" z="0"/>
          <vertex x="10" y="0" z="0"/>
          <vertex x="0" y="10" z="0"/>
        </vertices>
        <triangles>
          <triangle v1="0" v2="1" v3="2"/>
        </triangles>
      </mesh>
    </object>
  </resources>
  <build><item objectid="2"/></build>
</model>"##;
    let tmf_bytes = make_zip(&[("3D/3dmodel.model", tmf_xml)]);
    let tmf_path = dir.path().join("part.3mf");
    std::fs::write(&tmf_path, &tmf_bytes).expect("write 3mf");
    assert_eq!(sniff_file(&tmf_path).unwrap().model3d_format, Some(Model3DFormat::ThreeMf));
    let tmf = time_load(&tmf_path, Model3DFormat::ThreeMf);
    assert_eq!(tmf.stats.triangles, 1);
    assert!((tmf.materials[0].base_color_factor[0] - 1.0).abs() < 1e-3);
    std::fs::remove_file(&tmf_path).expect("WinError 32: delete 3mf immediately after load");

    // 8. AMF (XML direct + ZIP + audio collision guard)
    let amf_xml = br#"<?xml version="1.0" encoding="UTF-8"?>
<amf unit="millimeter">
  <material id="1"><color><r>0.2</r><g>0.6</g><b>1.0</b><a>1.0</a></color></material>
  <object id="0">
    <mesh>
      <vertices>
        <vertex><coordinates><x>0</x><y>0</y><z>0</z></coordinates></vertex>
        <vertex><coordinates><x>1</x><y>0</y><z>0</z></coordinates></vertex>
        <vertex><coordinates><x>0</x><y>1</y><z>0</z></coordinates></vertex>
      </vertices>
      <volume materialid="1">
        <triangle><v1>0</v1><v2>1</v2><v3>2</v3></triangle>
      </volume>
    </mesh>
  </object>
</amf>"#;
    let amf_path = dir.path().join("mesh.amf");
    std::fs::write(&amf_path, amf_xml).expect("write amf");
    let sniff_amf = sniff_file(&amf_path).expect("sniff amf");
    assert_eq!(sniff_amf.container_kind, ContainerKind::Model3D);
    assert_eq!(sniff_amf.model3d_format, Some(Model3DFormat::Amf));
    let amf = time_load(&amf_path, Model3DFormat::Amf);
    assert_eq!(amf.stats.triangles, 1);

    let amf_zip_bytes = make_zip(&[("model.amf", amf_xml)]);
    let sniff_amf_zip = sniff_bytes(&amf_zip_bytes, Some(Path::new("zipped.amf")));
    assert_eq!(sniff_amf_zip.container_kind, ContainerKind::Model3D);
    assert_eq!(sniff_amf_zip.model3d_format, Some(Model3DFormat::Amf));
    let amf_zip_path = dir.path().join("zipped.amf");
    std::fs::write(&amf_zip_path, &amf_zip_bytes).expect("write amf zip");
    let amf_z = time_load(&amf_zip_path, Model3DFormat::Amf);
    assert_eq!(amf_z.stats.triangles, 1);

    // Binary ASYLUM/DSMI `.amf` MUST still route to Audio(Tracker)
    let audio_amf = b"AMF\x0eTrackerSongTest\x00\x00\x00\x00";
    let sniff_audio = sniff_bytes(audio_amf, Some(Path::new("song.amf")));
    assert_eq!(sniff_audio.container_kind, ContainerKind::Audio);
    assert_eq!(sniff_audio.audio_format, Some(AudioFormat::Tracker));

    // 9. VOX (2 adjacent voxels -> neighbor culling -> 10 faces = 20 tris)
    let vox_path = dir.path().join("pair.vox");
    std::fs::write(&vox_path, make_vox_two_adjacent_voxels()).expect("write vox");
    assert_eq!(sniff_file(&vox_path).unwrap().model3d_format, Some(Model3DFormat::Vox));
    let vox = time_load(&vox_path, Model3DFormat::Vox);
    assert_eq!(vox.stats.triangles, 20);

    // 10. MD2 (2 frames -> base mesh + 1 morph target + 1 clip)
    let md2_path = dir.path().join("hero.md2");
    std::fs::write(&md2_path, make_minimal_md2()).expect("write md2");
    assert_eq!(sniff_file(&md2_path).unwrap().model3d_format, Some(Model3DFormat::Md2));
    let md2 = time_load(&md2_path, Model3DFormat::Md2);
    assert_eq!(md2.stats.triangles, 1);
    assert_eq!(md2.primitives[0].morph_targets.len(), 1);
    assert_eq!(md2.stats.animations, 1);

    // 11. PCD (ASCII + binary)
    let pcd_ascii_path = dir.path().join("scan.pcd");
    let packed_red = 0x00FF0000u32;
    std::fs::write(
        &pcd_ascii_path,
        format!(
            "# .PCD v0.7\nVERSION 0.7\nFIELDS x y z rgb\nSIZE 4 4 4 4\nTYPE F F F U\nCOUNT 1 1 1 1\nWIDTH 2\nHEIGHT 1\nPOINTS 2\nDATA ascii\n0 0 0 {packed_red}\n1 2 3 65280\n"
        ),
    )
    .expect("write pcd ascii");
    assert_eq!(sniff_file(&pcd_ascii_path).unwrap().model3d_format, Some(Model3DFormat::Pcd));
    let pcd_a = time_load(&pcd_ascii_path, Model3DFormat::Pcd);
    assert_eq!(pcd_a.stats.points, 2);
    assert!((pcd_a.primitives[0].vertices[0].color[0] - 1.0).abs() < 1e-4);

    let mut pcd_bin = b"VERSION 0.7\nFIELDS x y z rgb\nSIZE 4 4 4 4\nTYPE F F F U\nCOUNT 1 1 1 1\nPOINTS 2\nDATA binary\n".to_vec();
    push_f32s(&mut pcd_bin, &[1.0, 0.0, 0.0]);
    pcd_bin.extend_from_slice(&0x000000FFu32.to_le_bytes());
    push_f32s(&mut pcd_bin, &[0.0, 1.0, 0.0]);
    pcd_bin.extend_from_slice(&0x0000FF00u32.to_le_bytes());
    let pcd_bin_path = dir.path().join("scan_bin.pcd");
    std::fs::write(&pcd_bin_path, &pcd_bin).expect("write pcd bin");
    let pcd_b = time_load(&pcd_bin_path, Model3DFormat::Pcd);
    assert_eq!(pcd_b.stats.points, 2);

    // 12. XYZ
    let xyz_path = dir.path().join("cloud.xyz");
    std::fs::write(
        &xyz_path,
        "# sample\n3\n0 0 0 255 0 0\n1 0 0 0 255 0\n0 1 0 0 0 255\n",
    )
    .expect("write xyz");
    let xyz = time_load(&xyz_path, Model3DFormat::Xyz);
    assert_eq!(xyz.stats.points, 3);
    assert_eq!(xyz.primitives[0].topology, PrimitiveTopologyMode::Points);

    // 13. Blockbench `.bbmodel`
    let b64_png = base64::engine::general_purpose::STANDARD.encode(make_1x1_png(255, 200, 0, 255));
    let bb_json = serde_json::json!({
        "meta": { "format_version": "4.10", "model_format": "free" },
        "resolution": { "width": 16, "height": 16 },
        "elements": [{
            "name": "Head",
            "uuid": "cube-1",
            "from": [0, 0, 0],
            "to": [8, 8, 8],
            "origin": [4, 4, 4],
            "rotation": [0, 45, 0],
            "faces": {
                "north": { "uv": [0, 0, 8, 8], "texture": 0 }
            }
        }],
        "outliner": [{
            "name": "RigGroup",
            "origin": [0, 8, 0],
            "rotation": [0, 0, 0],
            "children": ["cube-1"]
        }],
        "textures": [{
            "name": "skin.png",
            "source": format!("data:image/png;base64,{b64_png}")
        }]
    });
    let bb_bytes = serde_json::to_vec(&bb_json).expect("bb json");
    let bb_path = dir.path().join("char.bbmodel");
    std::fs::write(&bb_path, &bb_bytes).expect("write bbmodel");
    assert_eq!(sniff_file(&bb_path).unwrap().model3d_format, Some(Model3DFormat::Bbmodel));
    let bb = time_load(&bb_path, Model3DFormat::Bbmodel);
    assert_eq!(bb.stats.triangles, 12);
    assert_eq!(bb.stats.textures, 1);
    assert_eq!(bb.nodes.len(), 2);

    // 14. OFF (COFF colored quad)
    let off_path = dir.path().join("quad.off");
    std::fs::write(
        &off_path,
        "COFF\n4 1 0\n0 0 0 255 0 0 255\n1 0 0 0 255 0 255\n1 1 0 0 0 255 255\n0 1 0 255 255 0 255\n4 0 1 2 3\n",
    )
    .expect("write off");
    assert_eq!(sniff_file(&off_path).unwrap().model3d_format, Some(Model3DFormat::Off));
    let off = time_load(&off_path, Model3DFormat::Off);
    assert_eq!(off.stats.triangles, 2);
}

#[test]
fn animation_trs_skinning_bones_and_morph_targets() {
    let base_verts = vec![
        Vertex3D {
            position: [0.0, 0.0, 0.0],
            ..Vertex3D::default()
        },
        Vertex3D {
            position: [1.0, 0.0, 0.0],
            ..Vertex3D::default()
        },
    ];
    let scene = Scene3D {
        format: Model3DFormat::Glb,
        title: "AnimTest".into(),
        nodes: vec![
            SceneNode {
                name: "Root".into(),
                parent: None,
                children: vec![1],
                local_translation: [0.0, 0.0, 0.0],
                local_rotation: [0.0, 0.0, 0.0, 1.0],
                local_scale: [1.0, 1.0, 1.0],
                mesh_primitives: vec![],
                skin_index: None,
            },
            SceneNode {
                name: "Child".into(),
                parent: Some(0),
                children: vec![],
                local_translation: [0.0, 1.0, 0.0],
                local_rotation: [0.0, 0.0, 0.0, 1.0],
                local_scale: [1.0, 1.0, 1.0],
                mesh_primitives: vec![0],
                skin_index: Some(0),
            },
        ],
        roots: vec![0],
        primitives: vec![MeshPrimitive {
            name: "Line".into(),
            node_index: 1,
            material_index: Some(0),
            topology: PrimitiveTopologyMode::Points,
            vertices: base_verts.clone(),
            indices: vec![],
            morph_targets: vec![viewer_core::MorphTarget {
                name: "Grow".into(),
                position_deltas: vec![[0.0, 2.0, 0.0], [0.0, 4.0, 0.0]],
                normal_deltas: vec![],
            }],
            skin_index: Some(0),
            bounds: SceneBounds::default(),
        }],
        materials: vec![PbrMaterial::default()],
        textures: vec![],
        skins: vec![SkinData {
            name: "Rig".into(),
            joints: vec![0, 1],
            inverse_bind_matrices: vec![
                Mat4::IDENTITY.to_cols_array_2d(),
                Mat4::from_translation(Vec3::new(0.0, -1.0, 0.0)).to_cols_array_2d(),
            ],
        }],
        animations: vec![
            AnimationClip {
                name: "StepClip".into(),
                duration_sec: 1.0,
                channels: vec![AnimationChannel {
                    node_index: 1,
                    interpolation: AnimationInterpolation::Step,
                    timestamps: vec![0.0, 1.0],
                    target: AnimationChannelTarget::Translation(vec![
                        [0.0, 1.0, 0.0],
                        [5.0, 1.0, 0.0],
                    ]),
                }],
            },
            AnimationClip {
                name: "LinearClip".into(),
                duration_sec: 1.0,
                channels: vec![
                    AnimationChannel {
                        node_index: 1,
                        interpolation: AnimationInterpolation::Linear,
                        timestamps: vec![0.0, 1.0],
                        target: AnimationChannelTarget::Translation(vec![
                            [0.0, 1.0, 0.0],
                            [4.0, 1.0, 0.0],
                        ]),
                    },
                    AnimationChannel {
                        node_index: 1,
                        interpolation: AnimationInterpolation::Linear,
                        timestamps: vec![0.0, 1.0],
                        target: AnimationChannelTarget::Rotation(vec![
                            Quat::IDENTITY.to_array(),
                            Quat::from_rotation_y(std::f32::consts::FRAC_PI_2).to_array(),
                        ]),
                    },
                ],
            },
            AnimationClip {
                name: "CubicClip".into(),
                duration_sec: 1.0,
                channels: vec![AnimationChannel {
                    node_index: 1,
                    interpolation: AnimationInterpolation::CubicSpline,
                    timestamps: vec![0.0, 1.0],
                    // (in_tangent, value, out_tangent) * 2
                    target: AnimationChannelTarget::Translation(vec![
                        [0.0, 0.0, 0.0],
                        [0.0, 1.0, 0.0],
                        [0.0, 0.0, 0.0],
                        [0.0, 0.0, 0.0],
                        [2.0, 1.0, 0.0],
                        [0.0, 0.0, 0.0],
                    ]),
                }],
            },
        ],
        bounds: SceneBounds::default(),
        stats: Default::default(),
        warnings: vec![],
    };

    // Step at t=0.5 holds value 0
    let p_step = evaluate_pose(&scene, Some(0), 0.5);
    assert!((p_step.world_transforms[1][3][0] - 0.0).abs() < 1e-5);
    assert_eq!(p_step.bone_segments.len(), 1);
    assert_eq!(p_step.bone_segments[0], ([0.0, 0.0, 0.0], [0.0, 1.0, 0.0]));

    // Linear at t=0.5 interpolates X=2.0 and rotates 45 deg
    let p_lin = evaluate_pose(&scene, Some(1), 0.5);
    assert!((p_lin.world_transforms[1][3][0] - 2.0).abs() < 1e-5);
    assert!((p_lin.joint_matrices[1][3][0] - 2.0).abs() < 1e-5);

    // CubicSpline at t=0.5 with zero tangents hits midpoint 1.0
    let p_cub = evaluate_pose(&scene, Some(2), 0.5);
    assert!((p_cub.world_transforms[1][3][0] - 1.0).abs() < 1e-5);

    // CPU morph blending
    let morphed = apply_morph_targets(&base_verts, &scene.primitives[0].morph_targets, &[0.5]);
    assert!((morphed[0].position[1] - 1.0).abs() < 1e-5);
    assert!((morphed[1].position[1] - 2.0).abs() < 1e-5);
}

#[test]
fn scheduler_tabmeta_and_6_container_overlap_guard() {
    // ShadingMode round-trip
    for (i, &mode) in ShadingMode::ALL.iter().enumerate() {
        assert_eq!(mode.as_u32(), i as u32);
        assert_eq!(ShadingMode::from_u32(i as u32), mode);
    }

    // TabMeta::new_model3d compact handle
    let mut tab = TabMeta::new_model3d(TabId(7), "mesh.glb".into(), Model3DFormat::Glb);
    assert!(tab.is_model3d());
    assert_eq!(tab.model3d_state().unwrap().format, Model3DFormat::Glb);
    tab.model3d_state_mut().wireframe = true;
    assert!(tab.model3d_state().unwrap().wireframe);

    // Async Model3DScheduler round-trip
    let dir = tempfile::tempdir().expect("tempdir");
    let off_path = dir.path().join("tri.off");
    std::fs::write(&off_path, "OFF\n3 1 0\n0 0 0\n1 0 0\n0 1 0\n3 0 1 2\n").expect("write off");
    let sched = Model3DScheduler::new();
    let req = sched.schedule_load(TabId(7), off_path, Model3DFormat::Off);
    match sched.recv_event().expect("Model3DEvent") {
        Model3DEvent::Loaded {
            tab_id: TabId(7),
            request_id,
            result: Ok(scene),
        } => {
            assert_eq!(request_id, req);
            assert_eq!(scene.stats.triangles, 1);
        }
        other => panic!("unexpected Model3DEvent: {other:?}"),
    }

    // Static 6-container extension isolation check
    assert_eq!(ALL_MODEL3D_EXTENSIONS.len(), 13);
    assert!(EXCLUDED_MEDIA_EXTENSIONS.contains(&"amf"));
    assert!(!ALL_MODEL3D_EXTENSIONS.contains(&"amf"));

    let m3d: HashSet<&str> = ALL_MODEL3D_EXTENSIONS.iter().copied().collect();
    let vid: HashSet<&str> = ALL_VIDEO_EXTENSIONS.iter().copied().collect();
    let aud: HashSet<&str> = ALL_AUDIO_EXTENSIONS.iter().copied().collect();
    let doc: HashSet<&str> = ALL_DOCUMENT_EXTENSIONS.iter().copied().collect();
    let dc: HashSet<&str> = ALL_DATA_CODE_EXTENSIONS.iter().copied().collect();

    // Ensure zero overlaps involving Model3D
    for ext in &m3d {
        let probe_name = format!("probe.{ext}");
        let sniffed = sniff_bytes(&[], Some(Path::new(&probe_name)));
        assert_eq!(sniffed.container_kind, ContainerKind::Model3D, "sniff overlap: {ext}");
        assert!(sniffed.format == ImageFormat::Unknown, "Image overlap: {ext}");
        assert!(!vid.contains(ext), "Video overlap: {ext}");
        assert!(!aud.contains(ext), "Audio overlap: {ext}");
        assert!(!doc.contains(ext), "Document overlap: {ext}");
        assert!(!dc.contains(ext), "DataCode overlap: {ext}");
        assert!(!EXCLUDED_MEDIA_EXTENSIONS.contains(ext), "Excluded overlap: {ext}");
        assert!(VideoFormat::from_extension(ext).is_none());
        assert!(AudioFormat::from_extension(ext).is_none());
        assert!(DocumentFormat::from_extension(ext).is_none());
        assert!(DataCodeFormat::from_extension(ext).is_none());
        assert!(Model3DFormat::from_extension(ext).is_some());
    }

    // Only intentional magic-gated cross-container overlaps across the other 5 containers: ts, xml
    let allowed: HashSet<&str> = ["ts", "xml"].into_iter().collect();
    let sets: [(&str, &HashSet<&str>); 5] = [
        ("Video", &vid),
        ("Audio", &aud),
        ("Document", &doc),
        ("DataCode", &dc),
        ("Model3D", &m3d),
    ];
    for i in 0..sets.len() {
        for j in (i + 1)..sets.len() {
            for ext in sets[i].1.intersection(sets[j].1) {
                assert!(
                    allowed.contains(ext),
                    "unexpected overlap '{ext}' between {} and {}",
                    sets[i].0,
                    sets[j].0
                );
            }
        }
    }
}
