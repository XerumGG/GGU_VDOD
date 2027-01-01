// GGU Viewer Native 3D PBR, L2 SH + Prefiltered IBL, Skybox, Cross-Section Clip Plane,
// Diagnostic Shading, Shadow Map, Infinite Grid & Overlay Shaders.
// Zero hardcoded hex colors: all palette colors arrive via uniform buffers derived from ViewerTheme.

struct CameraUniforms {
    view_proj: mat4x4<f32>,
    light_view_proj: mat4x4<f32>,
    inv_view_proj: mat4x4<f32>,
    cam_pos: vec4<f32>,                 // xyz = world camera pos, w = far plane
    grid_params: vec4<f32>,             // x = ground y, y = step size, z = fade radius, w = show_grid (0/1)
    bg_color: vec4<f32>,                // rgb = studio backdrop, a = clear alpha (1 or 0 for snapshot)
    accent_color: vec4<f32>,            // rgb = ViewerTheme.accent
    border_color: vec4<f32>,            // rgb = ViewerTheme.border
    misc: vec4<f32>,                    // x = shading_mode (0..8), y = shadow_enabled (0/1), z = near, w = point_size
    key_light_dir: vec4<f32>,           // xyz = normalized dir TOWARD key light, w = intensity
    sh_irradiance: array<vec4<f32>, 9>, // L2 Spherical Harmonics radiance coefficients
    ibl_params: vec4<f32>,              // x = rotation_rad, y = exposure, z = show_skybox (0/1), w = hdr_scale
    clip_plane: vec4<f32>,              // xyz = unit normal (len > 0.5 active), w = plane offset
    clip_cap_color: vec4<f32>,          // rgb = cross-section cap tint derived from theme
};

struct ObjectUniforms {
    model: mat4x4<f32>,
    base_color_factor: vec4<f32>,
    emissive_factor: vec4<f32>, // xyz = emissive, w = occlusion_strength
    pbr_params: vec4<f32>,      // x = metallic, y = roughness, z = normal_scale, w = alpha_cutoff
    uv_params: vec4<f32>,       // xy = uv_offset, zw = uv_scale
    flags: vec4<u32>,           // x = alpha_mode (0=Opaque,1=Mask,2=Blend), y = unlit, z = skinned, w = has_tex_mask
    extra: vec4<f32>,           // x = uv_rotation, y = double_sided (0/1), z = unused, w = unused
};

struct JointBuffer {
    matrices: array<mat4x4<f32>, 256>,
};

@group(0) @binding(0) var<uniform> cam: CameraUniforms;
@group(0) @binding(1) var shadow_map: texture_depth_2d;
@group(0) @binding(2) var shadow_sampler: sampler_comparison;
@group(0) @binding(3) var ibl_tex: texture_2d<f32>;
@group(0) @binding(4) var ibl_sampler: sampler;

@group(1) @binding(0) var<uniform> obj: ObjectUniforms;
@group(1) @binding(1) var base_tex: texture_2d<f32>;
@group(1) @binding(2) var mr_tex: texture_2d<f32>;
@group(1) @binding(3) var norm_tex: texture_2d<f32>;
@group(1) @binding(4) var emis_tex: texture_2d<f32>;
@group(1) @binding(5) var occ_tex: texture_2d<f32>;
@group(1) @binding(6) var mat_sampler: sampler;
@group(1) @binding(7) var<uniform> joints: JointBuffer;

struct VsIn {
    @location(0) position: vec3<f32>,
    @location(1) normal: vec3<f32>,
    @location(2) tangent: vec4<f32>,
    @location(3) uv0: vec2<f32>,
    @location(4) color: vec4<f32>,
    @location(5) joints: vec4<u32>,
    @location(6) weights: vec4<f32>,
};

struct VsOut {
    @builtin(position) clip_pos: vec4<f32>,
    @location(0) world_pos: vec3<f32>,
    @location(1) world_normal: vec3<f32>,
    @location(2) world_tangent: vec4<f32>,
    @location(3) uv0: vec2<f32>,
    @location(4) color: vec4<f32>,
    @location(5) light_pos: vec4<f32>,
    @location(6) view_depth: f32,
};

struct VsShadowOut {
    @builtin(position) clip_pos: vec4<f32>,
    @location(0) world_pos: vec3<f32>,
};

const PI: f32 = 3.14159265359;

fn compute_skin_matrix(j: vec4<u32>, w: vec4<f32>) -> mat4x4<f32> {
    let wsum = w.x + w.y + w.z + w.w;
    if wsum <= 0.0001 {
        return mat4x4<f32>(
            vec4<f32>(1.0, 0.0, 0.0, 0.0),
            vec4<f32>(0.0, 1.0, 0.0, 0.0),
            vec4<f32>(0.0, 0.0, 1.0, 0.0),
            vec4<f32>(0.0, 0.0, 0.0, 1.0),
        );
    }
    let nw = w / wsum;
    let i0 = min(j.x, 255u);
    let i1 = min(j.y, 255u);
    let i2 = min(j.z, 255u);
    let i3 = min(j.w, 255u);
    return joints.matrices[i0] * nw.x
        + joints.matrices[i1] * nw.y
        + joints.matrices[i2] * nw.z
        + joints.matrices[i3] * nw.w;
}

fn transform_uv(uv: vec2<f32>) -> vec2<f32> {
    let s = sin(obj.extra.x);
    let c = cos(obj.extra.x);
    let scaled = uv * obj.uv_params.zw;
    let rot = vec2<f32>(
        scaled.x * c - scaled.y * s,
        scaled.x * s + scaled.y * c,
    );
    return rot + obj.uv_params.xy;
}

fn rotate_y(v: vec3<f32>, angle: f32) -> vec3<f32> {
    let c = cos(angle);
    let s = sin(angle);
    return vec3<f32>(v.x * c + v.z * s, v.y, -v.x * s + v.z * c);
}

fn dir_to_equirect_uv(d: vec3<f32>) -> vec2<f32> {
    let n = normalize(d);
    let phi = atan2(n.x, n.z);
    let u = phi / (2.0 * PI) + 0.5;
    let v = acos(clamp(n.y, -1.0, 1.0)) / PI;
    return vec2<f32>(u, v);
}

fn eval_sh_l2(n: vec3<f32>) -> vec3<f32> {
    let x = n.x;
    let y = n.y;
    let z = n.z;
    let e = cam.sh_irradiance[0].rgb * 0.886227
        + cam.sh_irradiance[1].rgb * (1.023328 * y)
        + cam.sh_irradiance[2].rgb * (1.023328 * z)
        + cam.sh_irradiance[3].rgb * (1.023328 * x)
        + cam.sh_irradiance[4].rgb * (0.858086 * x * y)
        + cam.sh_irradiance[5].rgb * (0.858086 * y * z)
        + cam.sh_irradiance[6].rgb * (0.247708 * (3.0 * z * z - 1.0))
        + cam.sh_irradiance[7].rgb * (0.858086 * x * z)
        + cam.sh_irradiance[8].rgb * (0.429043 * (x * x - y * y));
    return max(e, vec3<f32>(0.0));
}

fn clip_plane_discarded(world_pos: vec3<f32>) -> bool {
    return length(cam.clip_plane.xyz) > 0.5
        && dot(world_pos, cam.clip_plane.xyz) > cam.clip_plane.w;
}

@vertex
fn vs_shadow(input: VsIn) -> VsShadowOut {
    var local_pos = vec4<f32>(input.position, 1.0);
    if obj.flags.z != 0u {
        let skin_m = compute_skin_matrix(input.joints, input.weights);
        local_pos = skin_m * local_pos;
    }
    let world_pos = obj.model * local_pos;
    var out: VsShadowOut;
    out.clip_pos = cam.light_view_proj * world_pos;
    out.world_pos = world_pos.xyz;
    return out;
}

@fragment
fn fs_shadow(input: VsShadowOut) {
    if clip_plane_discarded(input.world_pos) {
        discard;
    }
}

@vertex
fn vs_main(input: VsIn) -> VsOut {
    var local_pos = vec4<f32>(input.position, 1.0);
    var local_nrm = input.normal;
    var local_tan = input.tangent.xyz;
    if obj.flags.z != 0u {
        let skin_m = compute_skin_matrix(input.joints, input.weights);
        local_pos = skin_m * local_pos;
        let sm3 = mat3x3<f32>(skin_m[0].xyz, skin_m[1].xyz, skin_m[2].xyz);
        local_nrm = sm3 * local_nrm;
        local_tan = sm3 * local_tan;
    }

    let world_p4 = obj.model * local_pos;
    let m3 = mat3x3<f32>(obj.model[0].xyz, obj.model[1].xyz, obj.model[2].xyz);
    let wn = normalize(m3 * local_nrm);
    let wt_len = length(m3 * local_tan);
    let wt = select(vec3<f32>(1.0, 0.0, 0.0), (m3 * local_tan) / wt_len, wt_len > 0.0001);

    var out: VsOut;
    out.clip_pos = cam.view_proj * world_p4;
    out.world_pos = world_p4.xyz;
    out.world_normal = wn;
    out.world_tangent = vec4<f32>(wt, input.tangent.w);
    out.uv0 = input.uv0;
    out.color = input.color;
    out.light_pos = cam.light_view_proj * world_p4;
    out.view_depth = length(cam.cam_pos.xyz - world_p4.xyz);
    return out;
}

fn distribution_ggx(n: vec3<f32>, h: vec3<f32>, roughness: f32) -> f32 {
    let a = roughness * roughness;
    let a2 = a * a;
    let ndh = max(dot(n, h), 0.0);
    let ndh2 = ndh * ndh;
    let denom = ndh2 * (a2 - 1.0) + 1.0;
    return a2 / max(PI * denom * denom, 0.00001);
}

fn geometry_schlick_ggx(ndv: f32, roughness: f32) -> f32 {
    let r = roughness + 1.0;
    let k = (r * r) * 0.125;
    return ndv / max(ndv * (1.0 - k) + k, 0.00001);
}

fn geometry_smith(n: vec3<f32>, v: vec3<f32>, l: vec3<f32>, roughness: f32) -> f32 {
    let ndv = max(dot(n, v), 0.0);
    let ndl = max(dot(n, l), 0.0);
    return geometry_schlick_ggx(ndv, roughness) * geometry_schlick_ggx(ndl, roughness);
}

fn fresnel_schlick(cos_theta: f32, f0: vec3<f32>) -> vec3<f32> {
    return f0 + (1.0 - f0) * pow(clamp(1.0 - cos_theta, 0.0, 1.0), 5.0);
}

fn sample_shadow_pcf(light_pos: vec4<f32>, ndl: f32) -> f32 {
    if cam.misc.y < 0.5 || light_pos.w <= 0.0 {
        return 1.0;
    }
    let proj = light_pos.xyz / light_pos.w;
    let uv = vec2<f32>(proj.x * 0.5 + 0.5, -proj.y * 0.5 + 0.5);
    if uv.x < 0.0 || uv.x > 1.0 || uv.y < 0.0 || uv.y > 1.0 || proj.z < 0.0 || proj.z > 1.0 {
        return 1.0;
    }
    let bias = max(0.0025 * (1.0 - ndl), 0.0006);
    let texel = 1.0 / 2048.0;
    var sum: f32 = 0.0;
    for (var y: i32 = -1; y <= 1; y = y + 1) {
        for (var x: i32 = -1; x <= 1; x = x + 1) {
            let off = vec2<f32>(f32(x), f32(y)) * texel;
            sum = sum + textureSampleCompareLevel(shadow_map, shadow_sampler, uv + off, proj.z - bias);
        }
    }
    return sum / 9.0;
}

fn eval_dir_light(
    n: vec3<f32>,
    v: vec3<f32>,
    l: vec3<f32>,
    radiance: vec3<f32>,
    albedo: vec3<f32>,
    metallic: f32,
    roughness: f32,
    f0: vec3<f32>,
) -> vec3<f32> {
    let ndl = max(dot(n, l), 0.0);
    if ndl <= 0.0 {
        return vec3<f32>(0.0);
    }
    let h = normalize(v + l);
    let ndf = distribution_ggx(n, h, roughness);
    let g = geometry_smith(n, v, l, roughness);
    let f = fresnel_schlick(max(dot(h, v), 0.0), f0);
    let num = ndf * g * f;
    let den = max(4.0 * max(dot(n, v), 0.0) * ndl, 0.0001);
    let spec = num / den;
    let ks = f;
    let kd = (vec3<f32>(1.0) - ks) * (1.0 - metallic);
    return (kd * albedo / PI + spec) * radiance * ndl;
}

fn tonemap_aces(x: vec3<f32>) -> vec3<f32> {
    let a = 2.51;
    let b = 0.03;
    let c = 2.43;
    let d = 0.59;
    let e = 0.14;
    return clamp((x * (a * x + b)) / (x * (c * x + d) + e), vec3<f32>(0.0), vec3<f32>(1.0));
}

fn linear_to_srgb(c: vec3<f32>) -> vec3<f32> {
    let lo = c * 12.92;
    let hi = 1.055 * pow(max(c, vec3<f32>(0.0)), vec3<f32>(1.0 / 2.4)) - 0.055;
    return select(lo, hi, c > vec3<f32>(0.0031308));
}

@fragment
fn fs_main(input: VsOut, @builtin(front_facing) is_front: bool) -> @location(0) vec4<f32> {
    let uv = transform_uv(input.uv0);
    let has_base = (obj.flags.w & 1u) != 0u;
    let has_mr = (obj.flags.w & 2u) != 0u;
    let has_norm = (obj.flags.w & 4u) != 0u;
    let has_emis = (obj.flags.w & 8u) != 0u;
    let has_occ = (obj.flags.w & 16u) != 0u;

    // Sample textures in uniform control flow before any discard
    let base_sample_raw = textureSample(base_tex, mat_sampler, uv);
    let mr_sample_raw = textureSample(mr_tex, mat_sampler, uv);
    let norm_sample_raw = textureSample(norm_tex, mat_sampler, uv);
    let emis_sample_raw = textureSample(emis_tex, mat_sampler, uv);
    let occ_sample_raw = textureSample(occ_tex, mat_sampler, uv);

    let clip_active = length(cam.clip_plane.xyz) > 0.5;
    if clip_active && dot(input.world_pos, cam.clip_plane.xyz) > cam.clip_plane.w {
        discard;
    }

    let base_sample = select(vec4<f32>(1.0), base_sample_raw, has_base);
    let base_rgba = base_sample * obj.base_color_factor * input.color;

    if obj.flags.x == 1u && base_rgba.a < obj.pbr_params.w {
        discard;
    }

    // Solid cross-section cap tint on exposed clipped backfaces
    if clip_active && !is_front {
        return vec4<f32>(cam.clip_cap_color.rgb, 1.0);
    }

    var n = normalize(input.world_normal);
    if !is_front {
        n = -n;
    }
    if has_norm {
        let tn_raw = norm_sample_raw.xyz * 2.0 - 1.0;
        let tn = normalize(vec3<f32>(tn_raw.xy * obj.pbr_params.z, tn_raw.z));
        let t_orth = normalize(input.world_tangent.xyz - n * dot(n, input.world_tangent.xyz));
        let b = cross(n, t_orth) * input.world_tangent.w;
        n = normalize(t_orth * tn.x + b * tn.y + n * tn.z);
    }

    let mr_sample = select(vec4<f32>(1.0), mr_sample_raw, has_mr);
    let roughness = clamp(mr_sample.g * obj.pbr_params.y, 0.04, 1.0);
    let metallic = clamp(mr_sample.b * obj.pbr_params.x, 0.0, 1.0);

    let emis_sample = select(vec3<f32>(1.0), emis_sample_raw.rgb, has_emis);
    let emissive = emis_sample * obj.emissive_factor.rgb;

    let occ_sample = select(1.0, occ_sample_raw.r, has_occ);
    let ao = mix(1.0, occ_sample, clamp(obj.emissive_factor.w, 0.0, 1.0));

    let shading_mode = u32(round(cam.misc.x));
    let out_alpha = select(1.0, base_rgba.a, obj.flags.x == 2u);

    // Diagnostic Shading Modes (1..=8)
    if shading_mode == 1u {
        let v = normalize(cam.cam_pos.xyz - input.world_pos);
        let right = normalize(cross(vec3<f32>(0.0, 1.0, 0.0), v));
        let up = cross(v, right);
        let vn = vec2<f32>(dot(n, right), dot(n, up)) * 0.5 + 0.5;
        let r_dist = length(vn - vec2<f32>(0.36, 0.68));
        let spec_rim = pow(clamp(1.0 - max(dot(n, v), 0.0), 0.0, 1.0), 3.0) * 0.35;
        let dome = clamp(1.0 - r_dist * 1.15, 0.0, 1.0);
        let clay = mix(vec3<f32>(0.24, 0.22, 0.26), vec3<f32>(0.88, 0.84, 0.86), dome) + vec3<f32>(spec_rim);
        return vec4<f32>(clamp(clay, vec3<f32>(0.0), vec3<f32>(1.0)), out_alpha);
    } else if shading_mode == 2u {
        return vec4<f32>(n * 0.5 + 0.5, out_alpha);
    } else if shading_mode == 3u {
        let cell = floor(uv * 12.0);
        let parity = (i32(cell.x) + i32(cell.y)) & 1;
        let col = select(vec3<f32>(0.86, 0.84, 0.88), vec3<f32>(0.22, 0.20, 0.26), parity == 0);
        let tint = vec3<f32>(fract(uv.x), fract(uv.y), 0.5) * 0.25;
        return vec4<f32>(col + tint, out_alpha);
    } else if shading_mode == 4u {
        return vec4<f32>(linear_to_srgb(clamp(base_rgba.rgb, vec3<f32>(0.0), vec3<f32>(1.0))), out_alpha);
    } else if shading_mode == 5u {
        return vec4<f32>(vec3<f32>(metallic), out_alpha);
    } else if shading_mode == 6u {
        return vec4<f32>(vec3<f32>(roughness), out_alpha);
    } else if shading_mode == 7u {
        let front_c = vec3<f32>(0.68, 0.69, 0.74) * (0.45 + 0.55 * max(dot(n, normalize(vec3<f32>(0.5, 0.8, 0.4))), 0.0));
        let back_c = vec3<f32>(0.96, 0.16, 0.22);
        return vec4<f32>(select(back_c, front_c, is_front), out_alpha);
    } else if shading_mode == 8u {
        let far_d = max(cam.cam_pos.w, 1.0);
        let d_norm = clamp(1.0 - (input.view_depth / far_d), 0.0, 1.0);
        return vec4<f32>(vec3<f32>(pow(d_norm, 0.75)), out_alpha);
    }

    let exposure = max(cam.ibl_params.y, 0.05);

    // Mode 0: Cook-Torrance GGX PBR + Key/Fill/Rim + L2 SH diffuse IBL + prefiltered specular IBL
    if obj.flags.y != 0u {
        let out_c = linear_to_srgb(tonemap_aces((base_rgba.rgb + emissive) * exposure));
        return vec4<f32>(out_c, out_alpha);
    }

    let v = normalize(cam.cam_pos.xyz - input.world_pos);
    let albedo = max(base_rgba.rgb, vec3<f32>(0.0));
    let f0 = mix(vec3<f32>(0.04), albedo, metallic);

    let key_l = normalize(cam.key_light_dir.xyz);
    let key_ndl = max(dot(n, key_l), 0.0);
    let shadow = sample_shadow_pcf(input.light_pos, key_ndl);
    let key_c = eval_dir_light(n, v, key_l, vec3<f32>(2.4, 2.3, 2.18) * cam.key_light_dir.w, albedo, metallic, roughness, f0) * shadow;

    let fill_l = normalize(vec3<f32>(-0.75, 0.42, -0.52));
    let fill_c = eval_dir_light(n, v, fill_l, vec3<f32>(0.55, 0.62, 0.74), albedo, metallic, roughness, f0);

    let rim_l = normalize(vec3<f32>(0.15, 0.55, -0.82));
    let rim_c = eval_dir_light(n, v, rim_l, vec3<f32>(0.68, 0.56, 0.66), albedo, metallic, roughness, f0);

    // Rotated L2 Spherical Harmonics diffuse irradiance + 6-mip prefiltered specular IBL
    let rot_n = rotate_y(n, -cam.ibl_params.x);
    let r_dir = reflect(-v, n);
    let rot_r = rotate_y(r_dir, -cam.ibl_params.x);
    let hdr_scale = max(cam.ibl_params.w, 0.01);

    let sh_irrad = eval_sh_l2(rot_n);
    let amb_diff = (sh_irrad / PI) * albedo * (1.0 - metallic) * ao * 0.9;

    let spec_uv = dir_to_equirect_uv(rot_r);
    let env_spec = textureSampleLevel(ibl_tex, ibl_sampler, spec_uv, roughness * 5.0).rgb * hdr_scale;
    let f_ibl = fresnel_schlick(max(dot(n, v), 0.0), f0);
    let amb_spec = env_spec * f_ibl * ao * (1.0 - roughness * 0.35) * 0.85;

    let color_lin = (key_c + fill_c + rim_c + amb_diff + amb_spec + emissive) * exposure;
    let color_tm = linear_to_srgb(tonemap_aces(color_lin));
    return vec4<f32>(color_tm, out_alpha);
}

// =========================================================================
// Fullscreen Environment Skybox (drawn at z = 1.0, LessEqual, depth write off)
// =========================================================================
struct SkyboxVsOut {
    @builtin(position) clip_pos: vec4<f32>,
    @location(0) far_pt: vec3<f32>,
};

@vertex
fn vs_skybox(@builtin(vertex_index) vid: u32) -> SkyboxVsOut {
    var pos = array<vec2<f32>, 3>(
        vec2<f32>(-1.0, -1.0),
        vec2<f32>(3.0, -1.0),
        vec2<f32>(-1.0, 3.0),
    );
    let p = pos[vid];
    let f4 = cam.inv_view_proj * vec4<f32>(p, 1.0, 1.0);
    var out: SkyboxVsOut;
    out.clip_pos = vec4<f32>(p, 1.0, 1.0);
    out.far_pt = f4.xyz / max(abs(f4.w), 0.00001) * select(-1.0, 1.0, f4.w >= 0.0);
    return out;
}

@fragment
fn fs_skybox(input: SkyboxVsOut) -> @location(0) vec4<f32> {
    let dir = normalize(input.far_pt - cam.cam_pos.xyz);
    let rot_d = rotate_y(dir, -cam.ibl_params.x);
    let uv = dir_to_equirect_uv(rot_d);
    let hdr_scale = max(cam.ibl_params.w, 0.01);
    let exposure = max(cam.ibl_params.y, 0.05);
    let env_lin = textureSampleLevel(ibl_tex, ibl_sampler, uv, 1.0).rgb * hdr_scale * exposure;
    return vec4<f32>(linear_to_srgb(tonemap_aces(env_lin)), 1.0);
}

// =========================================================================
// Infinite Anti-Aliased Ground Grid + Ground Shadow Catcher (fullscreen quad)
// =========================================================================
struct GridVsOut {
    @builtin(position) clip_pos: vec4<f32>,
    @location(0) near_pt: vec3<f32>,
    @location(1) far_pt: vec3<f32>,
};

struct GridFragOut {
    @location(0) color: vec4<f32>,
    @builtin(frag_depth) depth: f32,
};

@vertex
fn vs_grid(@builtin(vertex_index) vid: u32) -> GridVsOut {
    var pos = array<vec2<f32>, 3>(
        vec2<f32>(-1.0, -1.0),
        vec2<f32>(3.0, -1.0),
        vec2<f32>(-1.0, 3.0),
    );
    let p = pos[vid];
    let n4 = cam.inv_view_proj * vec4<f32>(p, 0.0, 1.0);
    let f4 = cam.inv_view_proj * vec4<f32>(p, 1.0, 1.0);
    var out: GridVsOut;
    out.clip_pos = vec4<f32>(p, 0.0, 1.0);
    out.near_pt = n4.xyz / max(n4.w, 0.00001);
    out.far_pt = f4.xyz / max(f4.w, 0.00001);
    return out;
}

@fragment
fn fs_grid(input: GridVsOut) -> GridFragOut {
    let ground_y = cam.grid_params.x;
    let step = max(cam.grid_params.y, 0.05);
    let fade_rad = max(cam.grid_params.z, 1.0);
    let dir = input.far_pt - input.near_pt;
    if abs(dir.y) < 0.00001 {
        discard;
    }
    let t = (ground_y - input.near_pt.y) / dir.y;
    if t <= 0.0 {
        discard;
    }
    let wp = input.near_pt + t * dir;
    let clip = cam.view_proj * vec4<f32>(wp, 1.0);
    let ndc_z = clip.z / max(clip.w, 0.00001);
    if ndc_z < 0.0 || ndc_z > 1.0 {
        discard;
    }

    let dist = length(wp.xz);
    let fade = clamp(1.0 - dist / fade_rad, 0.0, 1.0);
    let fade_sq = fade * fade;

    let lp = cam.light_view_proj * vec4<f32>(wp, 1.0);
    let sh = sample_shadow_pcf(lp, 1.0);
    let shadow_alpha = (1.0 - sh) * 0.34 * fade_sq;

    var grid_rgb = cam.border_color.rgb;
    var grid_a: f32 = 0.0;
    if cam.grid_params.w > 0.5 {
        let coord = wp.xz / step;
        let deriv = max(fwidth(coord), vec2<f32>(0.0001));
        let grid_line = abs(fract(coord - 0.5) - 0.5) / deriv;
        let minor = 1.0 - min(min(grid_line.x, grid_line.y), 1.0);

        let maj_coord = wp.xz / (step * 5.0);
        let maj_deriv = max(fwidth(maj_coord), vec2<f32>(0.0001));
        let maj_line = abs(fract(maj_coord - 0.5) - 0.5) / maj_deriv;
        let major = 1.0 - min(min(maj_line.x, maj_line.y), 1.0);

        grid_a = max(minor * 0.28, major * 0.55) * fade_sq;

        let axis_deriv = max(fwidth(wp.xz), vec2<f32>(0.0001));
        let on_x = clamp(1.0 - abs(wp.z) / (axis_deriv.y * 1.4), 0.0, 1.0);
        let on_z = clamp(1.0 - abs(wp.x) / (axis_deriv.x * 1.4), 0.0, 1.0);
        if on_x > 0.05 {
            grid_rgb = mix(grid_rgb, cam.accent_color.rgb, on_x * 0.85);
            grid_a = max(grid_a, on_x * 0.65 * fade_sq);
        }
        if on_z > 0.05 {
            grid_rgb = mix(grid_rgb, vec3<f32>(0.32, 0.62, 0.96), on_z * 0.85);
            grid_a = max(grid_a, on_z * 0.65 * fade_sq);
        }
    }

    let final_a = max(grid_a, shadow_alpha);
    if final_a <= 0.004 {
        discard;
    }
    let final_rgb = select(vec3<f32>(0.0), grid_rgb * (grid_a / final_a), final_a > 0.001);

    var out: GridFragOut;
    out.color = vec4<f32>(final_rgb, final_a);
    out.depth = ndc_z;
    return out;
}

// =========================================================================
// Wireframe (exploded + clip-plane aware), BBox & X-Ray Skeleton / Ruler Lines
// =========================================================================
struct LineVsIn {
    @location(0) position: vec3<f32>,
    @location(1) color: vec4<f32>,
};

struct LineVsOut {
    @builtin(position) clip_pos: vec4<f32>,
    @location(0) color: vec4<f32>,
    @location(1) world_pos: vec3<f32>,
};

@vertex
fn vs_line(input: LineVsIn) -> LineVsOut {
    var out: LineVsOut;
    out.clip_pos = cam.view_proj * vec4<f32>(input.position, 1.0);
    out.color = input.color;
    out.world_pos = input.position;
    return out;
}

@fragment
fn fs_line(input: LineVsOut) -> @location(0) vec4<f32> {
    return input.color;
}

@vertex
fn vs_wire(input: LineVsIn) -> LineVsOut {
    let wp = obj.model * vec4<f32>(input.position, 1.0);
    var out: LineVsOut;
    out.clip_pos = cam.view_proj * wp;
    out.color = input.color;
    out.world_pos = wp.xyz;
    return out;
}

@fragment
fn fs_wire(input: LineVsOut) -> @location(0) vec4<f32> {
    if clip_plane_discarded(input.world_pos) {
        discard;
    }
    return input.color;
}

// =========================================================================
// Point Cloud Shader (camera-facing instanced quads supporting arbitrary point_size)
// =========================================================================
struct PointVsOut {
    @builtin(position) clip_pos: vec4<f32>,
    @location(0) color: vec4<f32>,
    @location(1) corner: vec2<f32>,
    @location(2) world_pos: vec3<f32>,
};

@vertex
fn vs_point(
    @builtin(vertex_index) vid: u32,
    @location(0) position: vec3<f32>,
    @location(1) color: vec4<f32>,
) -> PointVsOut {
    var corners = array<vec2<f32>, 6>(
        vec2<f32>(-1.0, -1.0),
        vec2<f32>(1.0, -1.0),
        vec2<f32>(1.0, 1.0),
        vec2<f32>(-1.0, -1.0),
        vec2<f32>(1.0, 1.0),
        vec2<f32>(-1.0, 1.0),
    );
    let c = corners[vid];
    let wp = obj.model * vec4<f32>(position, 1.0);
    var clip = cam.view_proj * wp;
    let p_rad = max(cam.misc.w, 1.0) * 0.0022;
    clip = vec4<f32>(clip.x + c.x * p_rad * clip.w, clip.y + c.y * p_rad * clip.w, clip.z, clip.w);
    var out: PointVsOut;
    out.clip_pos = clip;
    out.color = color;
    out.corner = c;
    out.world_pos = wp.xyz;
    return out;
}

@fragment
fn fs_point(input: PointVsOut) -> @location(0) vec4<f32> {
    if clip_plane_discarded(input.world_pos) || dot(input.corner, input.corner) > 1.0 {
        discard;
    }
    return vec4<f32>(input.color.rgb, 1.0);
}

// =========================================================================
// Fullscreen-triangle Blit Shader (offscreen MSAA-resolved texture -> iced pass)
// =========================================================================
@group(0) @binding(0) var blit_tex: texture_2d<f32>;
@group(0) @binding(1) var blit_sampler: sampler;

struct BlitOut {
    @builtin(position) clip_pos: vec4<f32>,
    @location(0) uv: vec2<f32>,
};

@vertex
fn vs_blit(@builtin(vertex_index) vid: u32) -> BlitOut {
    var pos = array<vec2<f32>, 3>(
        vec2<f32>(-1.0, -1.0),
        vec2<f32>(3.0, -1.0),
        vec2<f32>(-1.0, 3.0),
    );
    let p = pos[vid];
    var out: BlitOut;
    out.clip_pos = vec4<f32>(p, 0.0, 1.0);
    out.uv = vec2<f32>(p.x * 0.5 + 0.5, 0.5 - p.y * 0.5);
    return out;
}

@fragment
fn fs_blit(input: BlitOut) -> @location(0) vec4<f32> {
    return textureSample(blit_tex, blit_sampler, input.uv);
}
