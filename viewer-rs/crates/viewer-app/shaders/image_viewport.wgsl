struct ViewportUniforms {
    viewport_rect: vec4<f32>,   // (x, y, w, h) in physical pixels
    image_a_size: vec4<f32>,    // (raw_w, raw_h, view_w, view_h)
    image_b_size: vec4<f32>,    // (raw_w, raw_h, has_ref, is_hdr_b)
    camera: vec4<f32>,          // (pan_x_phys, pan_y_phys, zoom_phys, split_pos_01)
    hdr_params: vec4<f32>,      // (exposure_ev, gamma, is_hdr_a, scale_factor)
    flags: vec4<u32>,           // (channel_mode, tonemap_mode, backdrop_mode, compare_mode)
    extra_flags: vec4<u32>,     // (nearest_lock, rot_steps_0_3, bitflags, reserved)
    crop_rect: vec4<f32>,       // (x, y, w, h) in post-rotate/flip image pixels (w<=0 => full)
    crop_overlay: vec4<f32>,    // (x, y, w, h) in view image pixels (w>0 => show crop UI)
    color_surface: vec4<f32>,
    color_checker_a: vec4<f32>,
    color_checker_b: vec4<f32>,
    color_accent: vec4<f32>,
    color_border: vec4<f32>,
}

@group(0) @binding(0) var<uniform> u: ViewportUniforms;
@group(0) @binding(1) var tex_a: texture_2d<f32>;
@group(0) @binding(2) var tex_b: texture_2d<f32>;

struct VertexOutput {
    @builtin(position) position: vec4<f32>,
}

@vertex
fn vs_main(@builtin(vertex_index) vid: u32) -> VertexOutput {
    var out: VertexOutput;
    let x = f32((vid << 1u) & 2u) * 2.0 - 1.0;
    let y = f32(vid & 2u) * 2.0 - 1.0;
    out.position = vec4<f32>(x, y, 0.0, 1.0);
    return out;
}

fn srgb_channel_to_linear(c: f32) -> f32 {
    let clamped = clamp(c, 0.0, 1.0);
    if clamped <= 0.04045 {
        return clamped / 12.92;
    }
    return pow((clamped + 0.055) / 1.055, 2.4);
}

fn srgb_to_linear(c: vec3<f32>) -> vec3<f32> {
    return vec3<f32>(
        srgb_channel_to_linear(c.r),
        srgb_channel_to_linear(c.g),
        srgb_channel_to_linear(c.b),
    );
}

fn finalize_output(rgb_srgb: vec3<f32>) -> vec4<f32> {
    let target_is_srgb = (u.extra_flags.z & 4u) != 0u;
    if target_is_srgb {
        return vec4<f32>(srgb_to_linear(rgb_srgb), 1.0);
    }
    return vec4<f32>(clamp(rgb_srgb, vec3<f32>(0.0), vec3<f32>(1.0)), 1.0);
}

fn load_tex_a(coord: vec2<i32>, dims: vec2<i32>) -> vec4<f32> {
    let c = clamp(coord, vec2<i32>(0, 0), max(dims - vec2<i32>(1, 1), vec2<i32>(0, 0)));
    return textureLoad(tex_a, c, 0);
}

fn load_tex_b(coord: vec2<i32>, dims: vec2<i32>) -> vec4<f32> {
    let c = clamp(coord, vec2<i32>(0, 0), max(dims - vec2<i32>(1, 1), vec2<i32>(0, 0)));
    return textureLoad(tex_b, c, 0);
}

fn sample_tex_a(pos: vec2<f32>, use_nearest: bool) -> vec4<f32> {
    let dims = vec2<i32>(max(i32(u.image_a_size.x), 1), max(i32(u.image_a_size.y), 1));
    if use_nearest {
        return load_tex_a(vec2<i32>(floor(pos)), dims);
    }
    let p = pos - vec2<f32>(0.5, 0.5);
    let p0 = vec2<i32>(floor(p));
    let f = fract(p);
    let c00 = load_tex_a(p0, dims);
    let c10 = load_tex_a(p0 + vec2<i32>(1, 0), dims);
    let c01 = load_tex_a(p0 + vec2<i32>(0, 1), dims);
    let c11 = load_tex_a(p0 + vec2<i32>(1, 1), dims);
    let top = mix(c00, c10, f.x);
    let bot = mix(c01, c11, f.x);
    return mix(top, bot, f.y);
}

fn sample_tex_b(pos: vec2<f32>, use_nearest: bool) -> vec4<f32> {
    let dims = vec2<i32>(max(i32(u.image_b_size.x), 1), max(i32(u.image_b_size.y), 1));
    if use_nearest {
        return load_tex_b(vec2<i32>(floor(pos)), dims);
    }
    let p = pos - vec2<f32>(0.5, 0.5);
    let p0 = vec2<i32>(floor(p));
    let f = fract(p);
    let c00 = load_tex_b(p0, dims);
    let c10 = load_tex_b(p0 + vec2<i32>(1, 0), dims);
    let c01 = load_tex_b(p0 + vec2<i32>(0, 1), dims);
    let c11 = load_tex_b(p0 + vec2<i32>(1, 1), dims);
    let top = mix(c00, c10, f.x);
    let bot = mix(c01, c11, f.x);
    return mix(top, bot, f.y);
}

fn map_view_to_raw_a(view_pos: vec2<f32>) -> vec2<f32> {
    let raw_w = u.image_a_size.x;
    let raw_h = u.image_a_size.y;
    let rot = u.extra_flags.y & 3u;
    let flip_h = (u.extra_flags.z & 1u) != 0u;
    let flip_v = (u.extra_flags.z & 2u) != 0u;

    var rot_w = raw_w;
    var rot_h = raw_h;
    if rot == 1u || rot == 3u {
        rot_w = raw_h;
        rot_h = raw_w;
    }

    var p = view_pos;
    if u.crop_rect.z > 0.0 && u.crop_rect.w > 0.0 {
        p = p + u.crop_rect.xy;
    }
    if flip_h {
        p.x = rot_w - p.x;
    }
    if flip_v {
        p.y = rot_h - p.y;
    }

    if rot == 1u {
        // 90 deg CW: (sx, sy) -> (raw_h - sy, sx), inverse: sx = p.y, sy = raw_h - p.x
        return vec2<f32>(p.y, raw_h - p.x);
    } else if rot == 2u {
        return vec2<f32>(raw_w - p.x, raw_h - p.y);
    } else if rot == 3u {
        // 270 deg CW: (sx, sy) -> (sy, raw_w - sx), inverse: sx = raw_w - p.y, sy = p.x
        return vec2<f32>(raw_w - p.y, p.x);
    }
    return p;
}

fn tonemap_aces(x: vec3<f32>) -> vec3<f32> {
    let a = 2.51;
    let b = 0.03;
    let c = 2.43;
    let d = 0.59;
    let e = 0.14;
    return clamp((x * (a * x + b)) / (x * (c * x + d) + e), vec3<f32>(0.0), vec3<f32>(1.0));
}

fn tonemap_reinhard(x: vec3<f32>) -> vec3<f32> {
    let pos = max(x, vec3<f32>(0.0));
    return pos / (vec3<f32>(1.0) + pos);
}

fn tonemap_srgb_soft(x: vec3<f32>) -> vec3<f32> {
    let pos = max(x, vec3<f32>(0.0));
    // Smooth AgX-inspired shoulder curve preserving highlights
    let compressed = pos / pow(vec3<f32>(1.0) + pow(pos, vec3<f32>(2.0)), vec3<f32>(0.5));
    return clamp(compressed, vec3<f32>(0.0), vec3<f32>(1.0));
}

fn apply_hdr(rgb: vec3<f32>) -> vec3<f32> {
    let exposed = max(rgb * exp2(u.hdr_params.x), vec3<f32>(0.0));
    var mapped: vec3<f32>;
    let mode = u.flags.y;
    if mode == 0u {
        mapped = tonemap_aces(exposed);
    } else if mode == 1u {
        mapped = tonemap_reinhard(exposed);
    } else if mode == 2u {
        mapped = tonemap_srgb_soft(exposed);
    } else {
        mapped = clamp(exposed, vec3<f32>(0.0), vec3<f32>(1.0));
    }
    let inv_gamma = 1.0 / max(u.hdr_params.y, 0.05);
    return pow(clamp(mapped, vec3<f32>(0.0), vec3<f32>(1.0)), vec3<f32>(inv_gamma));
}

fn compute_backdrop(local_phys: vec2<f32>) -> vec3<f32> {
    let mode = u.flags.z;
    let cell = max(12.0 * max(u.hdr_params.w, 1.0), 8.0);
    let tile = vec2<i32>(floor(local_phys / cell));
    let odd = ((tile.x + tile.y) & 1) != 0;

    if mode == 0u {
        // CheckerDark using active theme checker tokens
        if odd {
            return u.color_checker_b.rgb;
        }
        return u.color_checker_a.rgb;
    } else if mode == 1u {
        // CheckerLight derived neutrally
        if odd {
            return vec3<f32>(0.84, 0.84, 0.86);
        }
        return vec3<f32>(0.95, 0.95, 0.96);
    } else if mode == 2u {
        // SolidBlack / Dark
        return vec3<f32>(0.05, 0.05, 0.06);
    } else if mode == 3u {
        // SolidWhite / Light
        return vec3<f32>(0.96, 0.96, 0.97);
    } else {
        // SolidGray
        return vec3<f32>(0.50, 0.50, 0.52);
    }
}

@fragment
fn fs_main(in: VertexOutput) -> @location(0) vec4<f32> {
    let local = in.position.xy - u.viewport_rect.xy;
    let vp_size = max(u.viewport_rect.zw, vec2<f32>(1.0, 1.0));
    let scale = max(u.hdr_params.w, 1.0);
    let zoom_phys = max(u.camera.z, 0.001);
    let logical_zoom = zoom_phys / scale;
    let compare_mode = u.flags.w;

    // Split wipe vertical divider line
    let split_x = vp_size.x * clamp(u.camera.w, 0.0, 1.0);
    if compare_mode == 1u && u.image_b_size.z > 0.5 && abs(local.x - split_x) <= 1.25 * scale {
        return finalize_output(u.color_accent.rgb);
    }

    let view_size = max(u.image_a_size.zw, vec2<f32>(1.0, 1.0));
    let view_pos = (local - vp_size * 0.5 - u.camera.xy) / zoom_phys + view_size * 0.5;

    if view_pos.x < 0.0 || view_pos.y < 0.0 || view_pos.x >= view_size.x || view_pos.y >= view_size.y {
        return finalize_output(u.color_surface.rgb);
    }

    let use_nearest = (u.extra_flags.x != 0u) || (logical_zoom >= 2.0);
    let has_ref = u.image_b_size.z > 0.5;
    let show_ref = has_ref && (
        (compare_mode == 1u && local.x > split_x) || (compare_mode == 3u)
    );

    var texel: vec4<f32>;
    var is_hdr = false;
    if show_ref {
        let norm_uv = view_pos / view_size;
        let ref_pos = norm_uv * u.image_b_size.xy;
        texel = sample_tex_b(ref_pos, use_nearest);
        is_hdr = u.image_b_size.w > 0.5;
    } else {
        let raw_pos = map_view_to_raw_a(view_pos);
        texel = sample_tex_a(raw_pos, use_nearest);
        is_hdr = u.hdr_params.z > 0.5;
    }

    var rgb = texel.rgb;
    let alpha = clamp(texel.a, 0.0, 1.0);
    if is_hdr {
        rgb = apply_hdr(rgb);
    }

    let backdrop = compute_backdrop(local);
    let ch = u.flags.x;
    var out_rgb: vec3<f32>;
    if ch == 0u {
        // Unpremultiplied straight RGBA compositing over backdrop
        out_rgb = mix(backdrop, rgb, alpha);
    } else if ch == 1u {
        // RGB ignoring alpha (preserves packed RGB where A == 0)
        out_rgb = rgb;
    } else if ch == 2u {
        out_rgb = vec3<f32>(rgb.r);
    } else if ch == 3u {
        out_rgb = vec3<f32>(rgb.g);
    } else if ch == 4u {
        out_rgb = vec3<f32>(rgb.b);
    } else if ch == 5u {
        out_rgb = vec3<f32>(alpha);
    } else {
        let lum = dot(rgb, vec3<f32>(0.2126, 0.7152, 0.0722));
        out_rgb = vec3<f32>(lum);
    }

    // Subtle 1px pixel grid overlay when zoomed > 1200%
    if logical_zoom > 12.0 {
        let frac_px = fract(view_pos);
        let edge_thresh = scale / zoom_phys;
        if frac_px.x < edge_thresh || frac_px.y < edge_thresh {
            out_rgb = mix(out_rgb, u.color_border.rgb, 0.35);
        }
    }

    // Interactive rectangular crop overlay with 55% outer dark scrim + crisp corner handles
    if u.crop_overlay.z > 0.0 && u.crop_overlay.w > 0.0 {
        let cx0 = u.crop_overlay.x;
        let cy0 = u.crop_overlay.y;
        let cx1 = cx0 + u.crop_overlay.z;
        let cy1 = cy0 + u.crop_overlay.w;
        let inside = view_pos.x >= cx0 && view_pos.x <= cx1 && view_pos.y >= cy0 && view_pos.y <= cy1;
        let border_px = (1.75 * scale) / zoom_phys;
        let handle_len = min((12.0 * scale) / zoom_phys, min(u.crop_overlay.z, u.crop_overlay.w) * 0.35);
        let handle_thick = (3.5 * scale) / zoom_phys;

        let near_left = view_pos.x >= cx0 - handle_thick * 0.5 && view_pos.x <= cx0 + handle_len;
        let near_right = view_pos.x >= cx1 - handle_len && view_pos.x <= cx1 + handle_thick * 0.5;
        let near_top = view_pos.y >= cy0 - handle_thick * 0.5 && view_pos.y <= cy0 + handle_len;
        let near_bot = view_pos.y >= cy1 - handle_len && view_pos.y <= cy1 + handle_thick * 0.5;

        let on_left_edge = abs(view_pos.x - cx0) <= handle_thick * 0.5;
        let on_right_edge = abs(view_pos.x - cx1) <= handle_thick * 0.5;
        let on_top_edge = abs(view_pos.y - cy0) <= handle_thick * 0.5;
        let on_bot_edge = abs(view_pos.y - cy1) <= handle_thick * 0.5;

        let on_corner_handle =
            ((on_left_edge || on_right_edge) && (near_top || near_bot))
                || ((on_top_edge || on_bot_edge) && (near_left || near_right));

        let on_border = inside && (
            view_pos.x - cx0 <= border_px ||
            cx1 - view_pos.x <= border_px ||
            view_pos.y - cy0 <= border_px ||
            cy1 - view_pos.y <= border_px
        );

        if on_corner_handle {
            out_rgb = mix(u.color_accent.rgb, vec3<f32>(1.0), 0.35);
        } else if on_border {
            out_rgb = u.color_accent.rgb;
        } else if !inside {
            out_rgb = mix(out_rgb, vec3<f32>(0.0), 0.55);
        }
    }

    return finalize_output(out_rgb);
}
