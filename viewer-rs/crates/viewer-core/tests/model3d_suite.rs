use std::collections::HashSet;
use std::io::{Cursor, Write};
use std::path::Path;
use std::time::Instant;

use base64::Engine;
use glam::{Mat4, Quat, Vec3};
use viewer_core::{
    apply_morph_targets, build_ibl_from_hdri_path, build_procedural_ibl, compute_mesh_audit,
    discover_assimp_path, discover_assimp_path_in, discover_blender_path, discover_blender_path_in,
    evaluate_pose, explode_offset_for_primitive, load_model3d_file,
    load_model3d_file_with_backends, raycast_scene, sniff_bytes, sniff_file, AnimationChannel,
    AnimationChannelTarget, AnimationClip, AnimationInterpolation, AudioFormat, ContainerKind,
    DataCodeFormat, DocumentFormat, ImageFormat, MeasurementReadout, MeshPrimitive, Model3DEvent,
    Model3DFormat, Model3DScheduler, PbrMaterial, PrimitiveTopologyMode, Scene3D, SceneBounds,
    SceneNode, ShadingMode, SkinData, StudioLightPreset, TabId, TabMeta, Vertex3D, VideoFormat,
    ViewerError, ALL_AUDIO_EXTENSIONS, ALL_DATA_CODE_EXTENSIONS, ALL_DOCUMENT_EXTENSIONS,
    ALL_MODEL3D_EXTENSIONS, ALL_VIDEO_EXTENSIONS, EXCLUDED_MEDIA_EXTENSIONS, IBL_BASE_HEIGHT,
    IBL_BASE_WIDTH, IBL_MIP_COUNT,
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

    // Async Model3DScheduler round-trip (emits Loaded then AuditComputed)
    let dir = tempfile::tempdir().expect("tempdir");
    let off_path = dir.path().join("tri.off");
    std::fs::write(&off_path, "OFF\n3 1 0\n0 0 0\n1 0 0\n0 1 0\n3 0 1 2\n").expect("write off");
    let sched = Model3DScheduler::new();
    let req = sched.schedule_load(TabId(7), off_path, Model3DFormat::Off);
    match sched.recv_event().expect("Model3DEvent::Loaded") {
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
    match sched.recv_event().expect("Model3DEvent::AuditComputed") {
        Model3DEvent::AuditComputed {
            tab_id: TabId(7),
            request_id,
            audit,
        } => {
            assert_eq!(request_id, req);
            assert_eq!(audit.total_triangles, 1);
            assert_eq!(audit.open_boundary_edges, 3);
            assert!(!audit.is_watertight);
        }
        other => panic!("unexpected second Model3DEvent: {other:?}"),
    }

    // Static 6-container extension isolation check (31 static + magic-gated .amf & .ase)
    assert_eq!(ALL_MODEL3D_EXTENSIONS.len(), 31);
    assert!(EXCLUDED_MEDIA_EXTENSIONS.contains(&"amf"));
    assert!(!ALL_MODEL3D_EXTENSIONS.contains(&"amf"));
    assert!(!ALL_MODEL3D_EXTENSIONS.contains(&"ase"));
    assert!(Model3DFormat::from_extension("amf").is_none());
    assert!(Model3DFormat::from_extension("ase").is_none());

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

fn make_unit_cube_scene() -> Scene3D {
    // 8 vertices of unit cube [0,1]^3, 12 outward CCW triangles
    let pts: [[f32; 3]; 8] = [
        [0.0, 0.0, 0.0], // 0
        [1.0, 0.0, 0.0], // 1
        [1.0, 1.0, 0.0], // 2
        [0.0, 1.0, 0.0], // 3
        [0.0, 0.0, 1.0], // 4
        [1.0, 0.0, 1.0], // 5
        [1.0, 1.0, 1.0], // 6
        [0.0, 1.0, 1.0], // 7
    ];
    let vertices: Vec<Vertex3D> = pts
        .iter()
        .map(|&p| Vertex3D {
            position: p,
            uv0: [p[0], p[1]],
            ..Vertex3D::default()
        })
        .collect();
    let indices: Vec<u32> = vec![
        // front (+Z)
        4, 5, 6, 4, 6, 7, // back (-Z)
        1, 0, 3, 1, 3, 2, // right (+X)
        5, 1, 2, 5, 2, 6, // left (-X)
        0, 4, 7, 0, 7, 3, // top (+Y)
        7, 6, 2, 7, 2, 3, // bottom (-Y)
        0, 1, 5, 0, 5, 4,
    ];
    let bounds = SceneBounds::from_positions(pts);
    let mut scene = Scene3D {
        format: Model3DFormat::Glb,
        title: "UnitCube".into(),
        nodes: vec![SceneNode {
            name: "CubeNode".into(),
            mesh_primitives: vec![0],
            ..SceneNode::default()
        }],
        roots: vec![0],
        primitives: vec![MeshPrimitive {
            name: "CubePrim".into(),
            node_index: 0,
            material_index: Some(0),
            topology: PrimitiveTopologyMode::Triangles,
            vertices,
            indices,
            morph_targets: Vec::new(),
            skin_index: None,
            bounds,
        }],
        materials: vec![PbrMaterial::default()],
        textures: Vec::new(),
        skins: Vec::new(),
        animations: Vec::new(),
        bounds,
        stats: Default::default(),
        warnings: Vec::new(),
    };
    scene.recompute_bounds_and_stats();
    scene
}

#[test]
fn mesh_health_audit_raycast_ruler_and_explode() {
    // 1. Closed unit cube: watertight, 0 open, 0 non-manifold, area=6.0, volume=1.0
    let cube = make_unit_cube_scene();
    let audit_cube = compute_mesh_audit(&cube);
    assert!(audit_cube.is_watertight);
    assert_eq!(audit_cube.open_boundary_edges, 0);
    assert_eq!(audit_cube.non_manifold_edges, 0);
    assert_eq!(audit_cube.degenerate_triangles, 0);
    assert_eq!(audit_cube.total_triangles, 12);
    assert!(audit_cube.has_uvs);
    assert!((audit_cube.surface_area - 6.0).abs() < 1e-6);
    assert!((audit_cube.signed_volume.expect("volume") - 1.0).abs() < 1e-6);

    // 2. Open quad + 1 degenerate triangle
    let mut open = Scene3D {
        format: Model3DFormat::Off,
        title: "OpenQuad".into(),
        nodes: vec![SceneNode {
            name: "Quad".into(),
            mesh_primitives: vec![0],
            ..SceneNode::default()
        }],
        roots: vec![0],
        primitives: vec![MeshPrimitive {
            name: "QuadPrim".into(),
            node_index: 0,
            material_index: Some(0),
            topology: PrimitiveTopologyMode::Triangles,
            vertices: vec![
                Vertex3D {
                    position: [0.0, 0.0, 0.0],
                    ..Vertex3D::default()
                },
                Vertex3D {
                    position: [1.0, 0.0, 0.0],
                    ..Vertex3D::default()
                },
                Vertex3D {
                    position: [1.0, 1.0, 0.0],
                    ..Vertex3D::default()
                },
                Vertex3D {
                    position: [0.0, 1.0, 0.0],
                    ..Vertex3D::default()
                },
                Vertex3D {
                    position: [2.0, 0.0, 0.0],
                    ..Vertex3D::default()
                },
            ],
            // Quad (2 tris) + collinear degenerate tri (0,1,4)
            indices: vec![0, 1, 2, 0, 2, 3, 0, 1, 4],
            morph_targets: Vec::new(),
            skin_index: None,
            bounds: SceneBounds::default(),
        }],
        materials: vec![PbrMaterial::default()],
        textures: Vec::new(),
        skins: Vec::new(),
        animations: Vec::new(),
        bounds: SceneBounds::default(),
        stats: Default::default(),
        warnings: Vec::new(),
    };
    open.recompute_bounds_and_stats();
    let audit_open = compute_mesh_audit(&open);
    assert!(!audit_open.is_watertight);
    assert_eq!(audit_open.degenerate_triangles, 1);
    assert_eq!(audit_open.signed_volume, None);
    assert!(audit_open.open_boundary_edges >= 4);

    // 3. Raycast hit + vertex snap + explode offset
    let hidden = HashSet::new();
    let hit = raycast_scene(&cube, &hidden, [0.5, 0.5, 5.0], [0.0, 0.0, -1.0], false, 0.0)
        .expect("center hit");
    assert_eq!(hit.mesh_index, 0);
    assert!(!hit.snapped);
    assert!((hit.position[2] - 1.0).abs() < 1e-4);

    // Near corner (1,1,1) -> snaps to exact vertex
    let snap_hit =
        raycast_scene(&cube, &hidden, [0.995, 0.995, 5.0], [0.0, 0.0, -1.0], false, 0.0)
            .expect("corner hit");
    assert!(snap_hit.snapped);
    assert_eq!(snap_hit.position, [1.0, 1.0, 1.0]);

    // Hidden primitive returns None
    let mut hide0 = HashSet::new();
    hide0.insert(0);
    assert!(raycast_scene(&cube, &hide0, [0.5, 0.5, 5.0], [0.0, 0.0, -1.0], false, 0.0).is_none());

    // Explode offset
    assert_eq!(
        explode_offset_for_primitive([1.0, 0.0, 0.0], [0.0, 0.0, 0.0], 2.0, 0.0),
        [0.0, 0.0, 0.0]
    );
    let eo = explode_offset_for_primitive([1.0, 0.0, 0.0], [0.0, 0.0, 0.0], 2.0, 1.0);
    assert!((eo[0] - 2.5).abs() < 1e-5);

    // 4. MeasurementReadout 2-pt & 3-pt 90 deg angle
    let m2 = MeasurementReadout::from_points(&[[0.0, 0.0, 0.0], [3.0, 4.0, 0.0]]).unwrap();
    assert!((m2.distance - 5.0).abs() < 1e-5);
    assert_eq!(m2.delta, [3.0, 4.0, 0.0]);
    assert_eq!(m2.angle_deg, None);

    let m3 =
        MeasurementReadout::from_points(&[[1.0, 0.0, 0.0], [0.0, 0.0, 0.0], [0.0, 1.0, 0.0]])
            .unwrap();
    assert!((m3.distance - 1.0).abs() < 1e-5);
    assert!((m3.angle_deg.expect("angle") - 90.0).abs() < 1e-4);
}

#[test]
fn ibl_presets_and_hdri_decode() {
    for &preset in StudioLightPreset::ALL {
        let ibl = build_procedural_ibl(preset);
        assert_eq!(ibl.mip_width, IBL_BASE_WIDTH);
        assert_eq!(ibl.mip_height, IBL_BASE_HEIGHT);
        assert_eq!(ibl.mips_rgba8.len(), IBL_MIP_COUNT as usize);
        assert_eq!(ibl.mips_rgba8[0].len(), (IBL_BASE_WIDTH * IBL_BASE_HEIGHT * 4) as usize);
        assert_eq!(ibl.mips_rgba8[5].len(), (16 * 8 * 4) as usize);
        assert!(ibl.sh_irradiance[0][0] > 0.05);
    }

    // Synthetic Radiance .hdr decode -> non-zero SH & 6 mips
    let dir = tempfile::tempdir().expect("tempdir");
    let hdr_path = dir.path().join("env.hdr");
    let mut hdr = b"#?RADIANCE\nFORMAT=32-bit_rle_rgbe\n\n-Y 4 +X 8\n".to_vec();
    for _ in 0..(4 * 8) {
        hdr.extend_from_slice(&[180, 140, 100, 130]);
    }
    std::fs::write(&hdr_path, &hdr).expect("write hdr");
    let custom = build_ibl_from_hdri_path(&hdr_path).expect("build ibl from hdr");
    assert_eq!(custom.mips_rgba8.len(), IBL_MIP_COUNT as usize);
    assert!(custom.sh_irradiance[0][0] > 0.05);
    assert_eq!(custom.preset, None);
    std::fs::remove_file(&hdr_path).expect("WinError 32: remove hdr");
}

#[test]
fn layer_b_ase_collision_missing_backends_and_live_smoke() {
    // 1. `.ase` collision guard: `*3DSMAX_ASCIIEXPORT` -> Model3D(Ase), else Image(Aseprite)
    let ase_3d = b"*3DSMAX_ASCIIEXPORT\t200\n*SCENE {\n}\n";
    let s3d = sniff_bytes(ase_3d, Some(Path::new("prop.ase")));
    assert_eq!(s3d.container_kind, ContainerKind::Model3D);
    assert_eq!(s3d.model3d_format, Some(Model3DFormat::Ase));

    let ase_img = b"\x00\x01\x00\x00\xe0\xa5\x00\x00\x01\x00\x10\x00\x10\x00";
    let simg = sniff_bytes(ase_img, Some(Path::new("sprite.ase")));
    assert_eq!(simg.container_kind, ContainerKind::Image);
    assert_eq!(simg.format, ImageFormat::Aseprite);

    // 2. Magic sniffing for new Layer B formats
    assert_eq!(
        sniff_bytes(b"BLENDER-v405", Some(Path::new("a.blend"))).model3d_format,
        Some(Model3DFormat::Blend)
    );
    assert_eq!(
        sniff_bytes(b"PXR-USDC\x00\x08\x00\x00", Some(Path::new("a.usdc"))).model3d_format,
        Some(Model3DFormat::Usdc)
    );
    assert_eq!(
        sniff_bytes(b"#usda 1.0\n", Some(Path::new("a.usda"))).model3d_format,
        Some(Model3DFormat::Usda)
    );
    assert_eq!(
        sniff_bytes(b"Ogawa\x00\x00\x01", Some(Path::new("a.abc"))).model3d_format,
        Some(Model3DFormat::Abc)
    );
    assert_eq!(
        sniff_bytes(b"#VRML V2.0 utf8\n", Some(Path::new("a.wrl"))).model3d_format,
        Some(Model3DFormat::Wrl)
    );
    assert_eq!(
        sniff_bytes(b"IDP3\x0f\x00\x00\x00", Some(Path::new("a.md3"))).model3d_format,
        Some(Model3DFormat::Md3)
    );
    assert_eq!(
        sniff_bytes(b"MD5Version 10\n", Some(Path::new("a.md5mesh"))).model3d_format,
        Some(Model3DFormat::Md5Mesh)
    );
    assert_eq!(
        sniff_bytes(b"FORM\x00\x00\x00\x10LWO2", Some(Path::new("a.lwo"))).model3d_format,
        Some(Model3DFormat::Lwo)
    );
    assert_eq!(
        sniff_bytes(b"HIERARCHY\nROOT Hips\n", Some(Path::new("a.bvh"))).model3d_format,
        Some(Model3DFormat::Bvh)
    );
    assert_eq!(
        sniff_bytes(b"xof 0303txt 0032", Some(Path::new("a.x"))).model3d_format,
        Some(Model3DFormat::X)
    );
    assert_eq!(
        sniff_bytes(b"AC3Db\n", Some(Path::new("a.ac"))).model3d_format,
        Some(Model3DFormat::Ac)
    );
    assert_eq!(
        sniff_bytes(b"\x4d\x4d\x10\x00\x00\x00", Some(Path::new("a.3ds"))).model3d_format,
        Some(Model3DFormat::ThreeDs)
    );
    assert_eq!(
        sniff_bytes(b"<?xml version=\"1.0\"?><COLLADA>", Some(Path::new("a.dae")))
            .model3d_format,
        Some(Model3DFormat::Dae)
    );
    let kmz = make_zip(&[("doc.kml", b"<kml/>"), ("models/box.dae", b"<COLLADA/>")]);
    assert_eq!(
        sniff_bytes(&kmz, Some(Path::new("scene.kmz"))).model3d_format,
        Some(Model3DFormat::Kmz)
    );
    let usdz = make_zip(&[("asset.usdc", b"PXR-USDC\x00\x08\x00\x00")]);
    assert_eq!(
        sniff_bytes(&usdz, Some(Path::new("asset.usdz"))).model3d_format,
        Some(Model3DFormat::Usdz)
    );

    // 3. Discovery helpers (isolated empty dirs -> None)
    let dir = tempfile::tempdir().expect("tempdir");
    let empty_dir = dir.path().join("empty");
    std::fs::create_dir_all(&empty_dir).unwrap();
    assert!(discover_assimp_path_in(None, Some(&empty_dir), Some(&empty_dir), None).is_none());
    assert!(discover_blender_path_in(None, Some(&empty_dir), None).is_none());

    // 4. Missing-backend errors when neither explicit nor system binary exists
    if discover_assimp_path(None).is_none() {
        let dae = dir.path().join("missing.dae");
        std::fs::write(&dae, "<COLLADA/>").unwrap();
        let err = load_model3d_file_with_backends(&dae, Model3DFormat::Dae, None, None)
            .expect_err("expected NeedsOptionalBackend(assimp)");
        assert!(matches!(err, ViewerError::NeedsOptionalBackend(ref s) if s == "assimp"));
    }
    if discover_blender_path(None).is_none() {
        let usda = dir.path().join("missing.usda");
        std::fs::write(&usda, "#usda 1.0\n").unwrap();
        let err = load_model3d_file_with_backends(&usda, Model3DFormat::Usda, None, None)
            .expect_err("expected NeedsOptionalBackend(blender)");
        assert!(matches!(err, ViewerError::NeedsOptionalBackend(ref s) if s == "blender"));
    }

    // 5. Live Assimp conversion smoke (guarded if installed)
    if let Some(assimp_bin) = discover_assimp_path(None) {
        let dae_xml = r##"<?xml version="1.0" encoding="utf-8"?>
<COLLADA xmlns="http://www.collada.org/2005/11/COLLADASchema" version="1.4.1">
  <asset><up_axis>Y_UP</up_axis></asset>
  <library_geometries>
    <geometry id="tri-mesh" name="Tri">
      <mesh>
        <source id="pos">
          <float_array id="pos-arr" count="9">0 0 0 1 0 0 0 1 0</float_array>
          <technique_common>
            <accessor source="#pos-arr" count="3" stride="3">
              <param name="X" type="float"/><param name="Y" type="float"/><param name="Z" type="float"/>
            </accessor>
          </technique_common>
        </source>
        <vertices id="verts"><input semantic="POSITION" source="#pos"/></vertices>
        <triangles count="1">
          <input semantic="VERTEX" source="#verts" offset="0"/>
          <p>0 1 2</p>
        </triangles>
      </mesh>
    </geometry>
  </library_geometries>
  <library_visual_scenes>
    <visual_scene id="Scene">
      <node id="TriNode"><instance_geometry url="#tri-mesh"/></node>
    </visual_scene>
  </library_visual_scenes>
  <scene><instance_visual_scene url="#Scene"/></scene>
</COLLADA>"##;
        let dae_path = dir.path().join("live_tri.dae");
        std::fs::write(&dae_path, dae_xml).unwrap();
        let scene = load_model3d_file_with_backends(
            &dae_path,
            Model3DFormat::Dae,
            Some(&assimp_bin),
            None,
        )
        .expect("live assimp dae->glb");
        assert!(scene.stats.triangles >= 1);
        println!("LIVE_ASSIMP_DAE_OK tris={} bin={}", scene.stats.triangles, assimp_bin.display());
    }

    // 6. Live Blender .usda -> .glb smoke (guarded if installed)
    if let Some(blender_bin) = discover_blender_path(None) {
        let usda = r#"#usda 1.0
(
    defaultPrim = "Tri"
    upAxis = "Y"
)
def Mesh "Tri"
{
    int[] faceVertexCounts = [3]
    int[] faceVertexIndices = [0, 1, 2]
    point3f[] points = [(0, 0, 0), (1, 0, 0), (0, 1, 0)]
}
"#;
        let usda_path = dir.path().join("live_tri.usda");
        std::fs::write(&usda_path, usda).unwrap();
        let scene = load_model3d_file_with_backends(
            &usda_path,
            Model3DFormat::Usda,
            None,
            Some(&blender_bin),
        )
        .expect("live blender usda->glb");
        assert!(scene.stats.triangles >= 1);
        println!(
            "LIVE_BLENDER_USDA_OK tris={} bin={}",
            scene.stats.triangles,
            blender_bin.display()
        );
    }
}

#[test]
fn vrml_native_pedestal_and_tolerant_obj_regression() {
    // 1. Native VRML 2.0 reader on the real-world pedestal sample (guarded if file absent)
    let wrl_sample_buf = std::env::var_os("USERPROFILE")
        .map(std::path::PathBuf::from)
        .map(|home| {
            home.join("Downloads")
                .join("ggu_viewer_model3d_6b_test_pack")
                .join("05_vrml_pedestal.wrl")
        })
        .unwrap_or_default();
    let wrl_sample = wrl_sample_buf.as_path();
    if wrl_sample.is_file() {
        let raw = std::fs::read(wrl_sample).expect("read 05_vrml_pedestal.wrl");
        let mut direct = viewer_core::model3d::mesh_loaders::load_wrl(&raw, "05_vrml_pedestal")
            .expect("native pure-Rust VRML parse should succeed");
        direct.recompute_bounds_and_stats();
        assert!(direct.stats.triangles > 0, "pedestal must have triangles");

        // Also verify end-to-end routing via load_model3d_file_with_backends (no Assimp needed)
        let routed = load_model3d_file_with_backends(wrl_sample, Model3DFormat::Wrl, None, None)
            .expect("routed WRL load should succeed");
        assert_eq!(routed.stats.triangles, direct.stats.triangles);
        assert!(!routed.materials.is_empty());
        println!(
            "LIVE_VRML_PEDESTAL_OK tris={} verts={} mats={}",
            routed.stats.triangles, routed.stats.vertices, routed.stats.materials
        );
    }

    // 2. Tolerant .obj: missing .mtl with spaces in mtllib name
    let dir = tempfile::tempdir().expect("tempdir");
    let obj_missing_mtl = dir.path().join("spaced_missing_mtl.obj");
    std::fs::write(
        &obj_missing_mtl,
        "mtllib my missing material lib.mtl\nusemtl GhostMat\nv 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n",
    )
    .expect("write obj with missing mtl");
    let s1 = load_model3d_file(&obj_missing_mtl, Model3DFormat::Obj)
        .expect("obj with missing spaced mtllib must still load");
    assert_eq!(s1.stats.triangles, 1);
    assert!(!s1.materials.is_empty());

    // 3. Tolerant .obj: malformed / non-UTF-8 .mtl
    let bad_mtl_path = dir.path().join("corrupt.mtl");
    std::fs::write(&bad_mtl_path, [0xFFu8, 0xFE, 0x00, 0x80, b'\n', b'K', b'd', b' ', 0xC3])
        .expect("write corrupt mtl");
    let obj_bad_mtl = dir.path().join("bad_mtl.obj");
    std::fs::write(
        &obj_bad_mtl,
        "mtllib corrupt.mtl\nusemtl BrokenMat\nv 0 0 0\nv 1 0 0\nv 1 1 0\nv 0 1 0\nf 1 2 3 4\n",
    )
    .expect("write obj with corrupt mtl");
    let s2 = load_model3d_file(&obj_bad_mtl, Model3DFormat::Obj)
        .expect("obj with malformed non-UTF-8 mtl must still load");
    assert_eq!(s2.stats.triangles, 2);
    assert!(!s2.materials.is_empty());
}

#[test]
fn skeleton_segment_filtering_regression() {
    let bounds = SceneBounds::from_positions([[0.0, 0.0, 0.0], [10.0, 10.0, 10.0]]);
    // radius is sqrt(75) ~= 8.66, so max allowed bone length is ~= 12.99
    let scene = Scene3D {
        format: Model3DFormat::Glb,
        title: "SkelFilterTest".into(),
        nodes: vec![
            // 0: Armature root at origin (NOT a skin joint)
            SceneNode {
                name: "P2DBOT_Armature".into(),
                parent: None,
                children: vec![1, 2],
                ..SceneNode::default()
            },
            // 1: Non-joint helper node (MCH_PARENT_*)
            SceneNode {
                name: "MCH_PARENT_ARM_POLE_IK.L".into(),
                parent: Some(0),
                children: vec![3],
                local_translation: [0.0, 2.0, 0.0],
                ..SceneNode::default()
            },
            // 2: True skin joint parent (Hip)
            SceneNode {
                name: "DEF_Hip".into(),
                parent: Some(0),
                children: vec![4, 5],
                local_translation: [1.0, 5.0, 0.0],
                ..SceneNode::default()
            },
            // 3: True skin joint under non-joint helper -> must NOT draw edge to helper or (0,0,0)
            SceneNode {
                name: "ARM_POLE_IK.L".into(),
                parent: Some(1),
                local_translation: [2.0, 2.0, 0.0],
                ..SceneNode::default()
            },
            // 4: Valid child skin joint (Spine)
            SceneNode {
                name: "DEF_Spine".into(),
                parent: Some(2),
                children: vec![6],
                local_translation: [0.0, 3.0, 0.0],
                ..SceneNode::default()
            },
            // 5: Zero-length child skin joint at same pos as Hip -> must be skipped
            SceneNode {
                name: "DEF_Hip_Zero".into(),
                parent: Some(2),
                local_translation: [0.0, 0.0, 0.0],
                ..SceneNode::default()
            },
            // 6: Extreme outlier skin joint (dist = 200 > radius * 1.5) -> must be skipped
            SceneNode {
                name: "PROPERTIES".into(),
                parent: Some(4),
                local_translation: [200.0, 0.0, 0.0],
                ..SceneNode::default()
            },
        ],
        roots: vec![0],
        primitives: vec![],
        materials: vec![],
        textures: vec![],
        skins: vec![SkinData {
            name: "BotRig".into(),
            joints: vec![2, 3, 4, 5, 6],
            inverse_bind_matrices: vec![Mat4::IDENTITY.to_cols_array_2d(); 5],
        }],
        animations: vec![],
        bounds,
        stats: Default::default(),
        warnings: vec![],
    };

    let pose = evaluate_pose(&scene, None, 0.0);
    assert_eq!(
        pose.bone_segments.len(),
        1,
        "expected only DEF_Hip -> DEF_Spine segment, got {:?}",
        pose.bone_segments
    );
    assert_eq!(
        pose.bone_segments[0],
        ([1.0, 5.0, 0.0], [1.0, 8.0, 0.0])
    );
}

fn make_quantized_glb() -> Vec<u8> {
    let mut bin = Vec::new();
    // Quantized SHORT VEC3 normalized positions (padded to 4 bytes per vertex = 8 bytes each)
    for (x, y, z) in [(0i16, 0i16, 0i16), (32767, 0, 0), (0, 32767, 0)] {
        bin.extend_from_slice(&x.to_le_bytes());
        bin.extend_from_slice(&y.to_le_bytes());
        bin.extend_from_slice(&z.to_le_bytes());
        bin.extend_from_slice(&0i16.to_le_bytes()); // stride padding
    }
    let pos_len = bin.len();
    let idx_off = bin.len();
    push_u16s(&mut bin, &[0, 1, 2]);
    let idx_len = bin.len() - idx_off;
    while bin.len() % 4 != 0 {
        bin.push(0);
    }

    let json = serde_json::json!({
        "asset": { "version": "2.0" },
        "extensionsUsed": ["KHR_mesh_quantization"],
        "extensionsRequired": ["KHR_mesh_quantization"],
        "scene": 0,
        "scenes": [{ "nodes": [0] }],
        "nodes": [{ "name": "QuantTri", "mesh": 0 }],
        "meshes": [{
            "name": "QuantMesh",
            "primitives": [{
                "attributes": { "POSITION": 0 },
                "indices": 1
            }]
        }],
        "buffers": [{ "byteLength": bin.len() }],
        "bufferViews": [
            { "buffer": 0, "byteOffset": 0, "byteLength": pos_len, "byteStride": 8, "target": 34962 },
            { "buffer": 0, "byteOffset": idx_off, "byteLength": idx_len, "target": 34963 }
        ],
        "accessors": [
            {
                "bufferView": 0,
                "componentType": 5122,
                "normalized": true,
                "count": 3,
                "type": "VEC3",
                "min": [0, 0, 0],
                "max": [32767, 32767, 0]
            },
            {
                "bufferView": 1,
                "componentType": 5123,
                "count": 3,
                "type": "SCALAR"
            }
        ]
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
    glb
}

#[test]
fn compressed_gltf_extension_detection_and_blender_fallback() {
    use viewer_core::model3d::is_unsupported_gltf_extension_error;

    assert!(is_unsupported_gltf_extension_error(
        r#"glTF parse error: invalid glTF: extensionsRequired[0] = "KHR_mesh_quantization": Unsupported extension"#
    ));
    assert!(is_unsupported_gltf_extension_error(
        r#"extensionsRequired[1] = "EXT_meshopt_compression": Unsupported extension"#
    ));
    assert!(is_unsupported_gltf_extension_error(
        "KHR_draco_mesh_compression required"
    ));
    assert!(!is_unsupported_gltf_extension_error("invalid JSON syntax at line 1"));

    if let Some(blender_bin) = discover_blender_path(None) {
        let dir = tempfile::tempdir().expect("tempdir");
        let glb_path = dir.path().join("quantized_tri.glb");
        std::fs::write(&glb_path, make_quantized_glb()).expect("write quantized glb");

        let first = load_model3d_file_with_backends(
            &glb_path,
            Model3DFormat::Glb,
            None,
            Some(&blender_bin),
        )
        .expect("live Blender fallback must decode KHR_mesh_quantization glb");
        assert!(first.stats.triangles >= 1);
        assert!(
            first.warnings.iter().any(|w| w.to_ascii_lowercase().contains("blender")),
            "expected Blender fallback warning, got {:?}",
            first.warnings
        );

        let second = load_model3d_file_with_backends(
            &glb_path,
            Model3DFormat::Glb,
            None,
            Some(&blender_bin),
        )
        .expect("second load should hit decompression cache");
        assert_eq!(second.stats.triangles, first.stats.triangles);
        assert!(
            second.warnings.iter().any(|w| w.to_ascii_lowercase().contains("cached blender")),
            "expected cached Blender warning, got {:?}",
            second.warnings
        );
        println!(
            "LIVE_QUANTIZED_GLB_FALLBACK_OK tris={} bin={}",
            second.stats.triangles,
            blender_bin.display()
        );
    }
}

#[test]
fn blender_udim_export_script_syntax_check() {
    let ext_path = Path::new(env!("CARGO_MANIFEST_DIR")).join("src/model3d/external.rs");
    let src = std::fs::read_to_string(&ext_path)
        .expect("read external.rs")
        .replace("\r\n", "\n");

    // Extract raw Python template inside build_blender_export_script
    let start_marker = "format!(\n        r#\"import os\n";
    let start = src
        .find(start_marker)
        .expect("find build_blender_export_script template start")
        + "format!(\n        r#\"".len();
    let rest = &src[start..];
    let end = rest
        .find("\n\"#\n    )")
        .expect("find build_blender_export_script template end");
    let template = &rest[..end];

    for required in [
        "TILED",
        "packed_files",
        "export_image_format=\"NONE\"",
        "export_materials=\"PLACEHOLDER\"",
        "export_draco_mesh_compression_enable=False",
    ] {
        assert!(
            template.contains(required),
            "Blender export script missing required safeguard: {required}"
        );
    }

    // Substitute Rust format! placeholders and double-brace escapes with valid Python literals
    let rendered = template
        .replace("{out_lit}", r#""C:\\temp\\out.glb""#)
        .replace("{unpack_lit}", r#""C:\\temp\\unpack""#)
        .replace("{import_block}", r#"bpy.ops.wm.open_mainfile(filepath="C:\\temp\\in.blend")"#)
        .replace("{BLENDER_FALLBACK_NO_IMAGES_MARKER}", "GGU_FALLBACK_NO_IMAGES")
        .replace("{{", "{")
        .replace("}}", "}");

    let dir = tempfile::tempdir().expect("tempdir");
    let py_path = dir.path().join("blender_export_check.py");
    std::fs::write(&py_path, &rendered).expect("write rendered py script");

    if let Ok(output) = std::process::Command::new("python")
        .args(["-m", "py_compile"])
        .arg(&py_path)
        .output()
    {
        assert!(
            output.status.success(),
            "py_compile failed:\nstdout: {}\nstderr: {}",
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        );
        println!("BLENDER_EXPORT_SCRIPT_PY_COMPILE_OK");
    }
}
