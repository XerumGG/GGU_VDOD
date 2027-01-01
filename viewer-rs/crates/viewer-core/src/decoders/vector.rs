use std::fmt::Write as _;
use std::io::Read;

use flate2::read::GzDecoder;
use resvg::tiny_skia::{Pixmap, Transform};
use resvg::usvg::{Options, Tree};

use crate::buffer::{DecodedImage, PixelBuffer};
use crate::error::{Result, ViewerError};
use crate::sniff::ImageFormat;

/// Maximum rasterized edge dimension to prevent OOM on extreme vector zoom factors.
const MAX_VECTOR_EDGE: u32 = 8192;
/// Maximum uncompressed SVGZ byte size (64 MiB).
const MAX_SVGZ_UNCOMPRESSED: u64 = 64 * 1024 * 1024;

/// Rasterize an `.svg` document at `scale` into strictly unpremultiplied RGBA8.
pub fn decode_svg(bytes: &[u8], scale: f32) -> Result<DecodedImage> {
    rasterize_svg_bytes(bytes, scale, ImageFormat::Svg)
}

/// Gunzip `.svgz` and rasterize at `scale` into strictly unpremultiplied RGBA8.
pub fn decode_svgz(bytes: &[u8], scale: f32) -> Result<DecodedImage> {
    let mut decoder = GzDecoder::new(bytes);
    let mut svg_bytes = Vec::new();
    decoder
        .by_ref()
        .take(MAX_SVGZ_UNCOMPRESSED)
        .read_to_end(&mut svg_bytes)
        .map_err(|e| ViewerError::DecodeError(format!("SVGZ gunzip error: {e}")))?;

    rasterize_svg_bytes(&svg_bytes, scale, ImageFormat::Svgz)
}

/// Translate Android VectorDrawable `.xml` (`<vector>`) to SVG and rasterize via `resvg`.
pub fn decode_vector_drawable(bytes: &[u8], scale: f32) -> Result<DecodedImage> {
    let xml = std::str::from_utf8(bytes)
        .map_err(|e| ViewerError::DecodeError(format!("VectorDrawable UTF-8 error: {e}")))?;
    let svg = vector_drawable_to_svg(xml)?;
    rasterize_svg_bytes(svg.as_bytes(), scale, ImageFormat::VectorDrawable)
}

fn rasterize_svg_bytes(bytes: &[u8], scale: f32, format: ImageFormat) -> Result<DecodedImage> {
    let opts = Options::default();
    let tree = Tree::from_data(bytes, &opts)
        .map_err(|e| ViewerError::DecodeError(format!("{format:?} parse error: {e}")))?;

    let base_size = tree.size();
    let safe_scale = if scale.is_finite() && scale > 0.0 {
        scale.clamp(0.05, 32.0)
    } else {
        1.0
    };

    let raw_w = (base_size.width() * safe_scale).ceil().max(1.0);
    let raw_h = (base_size.height() * safe_scale).ceil().max(1.0);

    // Clamp proportionally if either axis exceeds MAX_VECTOR_EDGE
    let clamp_factor = (MAX_VECTOR_EDGE as f32 / raw_w)
        .min(MAX_VECTOR_EDGE as f32 / raw_h)
        .min(1.0);
    let final_scale = safe_scale * clamp_factor;
    let width = ((base_size.width() * final_scale).ceil().max(1.0) as u32).min(MAX_VECTOR_EDGE);
    let height = ((base_size.height() * final_scale).ceil().max(1.0) as u32).min(MAX_VECTOR_EDGE);

    let mut pixmap = Pixmap::new(width, height)
        .ok_or_else(|| ViewerError::DecodeError("failed to allocate SVG pixmap".into()))?;

    let transform = Transform::from_scale(
        width as f32 / base_size.width().max(1.0),
        height as f32 / base_size.height().max(1.0),
    );
    resvg::render(&tree, transform, &mut pixmap.as_mut());

    // Convert tiny-skia premultiplied RGBA -> strictly unpremultiplied RGBA8
    let rgba = unpremultiply_rgba(pixmap.data());

    Ok(DecodedImage::static_image(
        format,
        PixelBuffer::new_rgba8(width, height, rgba),
        8,
        "sRGB",
    ))
}

fn unpremultiply_rgba(pm: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(pm.len());
    for px in pm.as_chunks::<4>().0 {
        let a = px[3];
        if a == 0 {
            out.extend_from_slice(&[0, 0, 0, 0]);
        } else if a == 255 {
            out.extend_from_slice(px);
        } else {
            let a32 = a as u32;
            let half = a32 / 2;
            let r = ((px[0] as u32 * 255 + half) / a32).min(255) as u8;
            let g = ((px[1] as u32 * 255 + half) / a32).min(255) as u8;
            let b = ((px[2] as u32 * 255 + half) / a32).min(255) as u8;
            out.extend_from_slice(&[r, g, b, a]);
        }
    }
    out
}

/// Convert Android VectorDrawable XML (`<vector>`) into a clean SVG string.
pub fn vector_drawable_to_svg(xml: &str) -> Result<String> {
    let doc = roxmltree::Document::parse(xml)
        .map_err(|e| ViewerError::DecodeError(format!("VectorDrawable XML parse error: {e}")))?;

    let root = doc.root_element();
    if root.tag_name().name() != "vector" {
        return Err(ViewerError::DecodeError(format!(
            "expected <vector> root element, found <{}>",
            root.tag_name().name()
        )));
    }

    let width = android_attr(&root, "width")
        .map(parse_android_dim)
        .unwrap_or(24.0);
    let height = android_attr(&root, "height")
        .map(parse_android_dim)
        .unwrap_or(24.0);
    let vw = android_attr(&root, "viewportWidth")
        .and_then(|s| s.parse::<f32>().ok())
        .unwrap_or(width);
    let vh = android_attr(&root, "viewportHeight")
        .and_then(|s| s.parse::<f32>().ok())
        .unwrap_or(height);
    let alpha = android_attr(&root, "alpha")
        .and_then(|s| s.parse::<f32>().ok())
        .unwrap_or(1.0);

    let mut svg = String::new();
    let _ = write!(
        svg,
        "<svg xmlns=\"http://www.w3.org/2000/svg\" width=\"{width}\" height=\"{height}\" viewBox=\"0 0 {vw} {vh}\" opacity=\"{alpha}\">"
    );

    for child in root.children().filter(|n| n.is_element()) {
        emit_vd_node(&child, &mut svg);
    }

    svg.push_str("</svg>");
    Ok(svg)
}

fn emit_vd_node(node: &roxmltree::Node<'_, '_>, out: &mut String) {
    match node.tag_name().name() {
        "group" => {
            let tx = android_attr(node, "translateX")
                .and_then(|s| s.parse::<f32>().ok())
                .unwrap_or(0.0);
            let ty = android_attr(node, "translateY")
                .and_then(|s| s.parse::<f32>().ok())
                .unwrap_or(0.0);
            let px = android_attr(node, "pivotX")
                .and_then(|s| s.parse::<f32>().ok())
                .unwrap_or(0.0);
            let py = android_attr(node, "pivotY")
                .and_then(|s| s.parse::<f32>().ok())
                .unwrap_or(0.0);
            let rot = android_attr(node, "rotation")
                .and_then(|s| s.parse::<f32>().ok())
                .unwrap_or(0.0);
            let sx = android_attr(node, "scaleX")
                .and_then(|s| s.parse::<f32>().ok())
                .unwrap_or(1.0);
            let sy = android_attr(node, "scaleY")
                .and_then(|s| s.parse::<f32>().ok())
                .unwrap_or(1.0);

            // Android group transform order: translate(tx+px, ty+py) rotate(rot) scale(sx, sy) translate(-px, -py)
            let _ = write!(
                out,
                "<g transform=\"translate({},{}) rotate({}) scale({},{}) translate({},{})\">",
                tx + px,
                ty + py,
                rot,
                sx,
                sy,
                -px,
                -py
            );
            for child in node.children().filter(|n| n.is_element()) {
                emit_vd_node(&child, out);
            }
            out.push_str("</g>");
        }
        "path" => {
            let Some(path_data) = android_attr(node, "pathData") else {
                return;
            };
            let (fill_color, fill_color_alpha) = android_attr(node, "fillColor")
                .map(parse_android_color)
                .unwrap_or_else(|| ("none".to_string(), 1.0));
            let fill_alpha = android_attr(node, "fillAlpha")
                .and_then(|s| s.parse::<f32>().ok())
                .unwrap_or(1.0)
                * fill_color_alpha;

            let (stroke_color, stroke_color_alpha) = android_attr(node, "strokeColor")
                .map(parse_android_color)
                .unwrap_or_else(|| ("none".to_string(), 1.0));
            let stroke_alpha = android_attr(node, "strokeAlpha")
                .and_then(|s| s.parse::<f32>().ok())
                .unwrap_or(1.0)
                * stroke_color_alpha;
            let stroke_width = android_attr(node, "strokeWidth").unwrap_or("0");
            let line_cap = android_attr(node, "strokeLineCap").unwrap_or("butt");
            let line_join = android_attr(node, "strokeLineJoin").unwrap_or("miter");
            let fill_rule = match android_attr(node, "fillType") {
                Some("evenOdd") => "evenodd",
                _ => "nonzero",
            };

            let _ = write!(
                out,
                "<path d=\"{}\" fill=\"{fill_color}\" fill-opacity=\"{fill_alpha}\" fill-rule=\"{fill_rule}\" stroke=\"{stroke_color}\" stroke-opacity=\"{stroke_alpha}\" stroke-width=\"{stroke_width}\" stroke-linecap=\"{line_cap}\" stroke-linejoin=\"{line_join}\" />",
                escape_xml_attr(path_data)
            );
        }
        _ => {}
    }
}

fn android_attr<'a>(node: &'a roxmltree::Node<'a, 'a>, local_name: &str) -> Option<&'a str> {
    node.attributes()
        .find(|a| a.name() == local_name)
        .map(|a| a.value())
}

fn parse_android_dim(s: &str) -> f32 {
    let trimmed = s
        .trim()
        .trim_end_matches("dp")
        .trim_end_matches("dip")
        .trim_end_matches("px")
        .trim_end_matches("sp");
    trimmed.parse::<f32>().unwrap_or(24.0).max(1.0)
}

/// Parse Android `#RGB`, `#ARGB`, `#RRGGBB`, `#AARRGGBB` into SVG `(color, alpha)`.
fn parse_android_color(raw: &str) -> (String, f32) {
    let s = raw.trim();
    if let Some(hex) = s.strip_prefix('#') {
        match hex.len() {
            3 => (format!("#{hex}"), 1.0),
            4 => {
                let a = u8::from_str_radix(&hex[0..1], 16).unwrap_or(0xF);
                let alpha = (a * 17) as f32 / 255.0;
                (format!("#{}", &hex[1..4]), alpha)
            }
            6 => (format!("#{hex}"), 1.0),
            8 => {
                let a = u8::from_str_radix(&hex[0..2], 16).unwrap_or(0xFF);
                let alpha = a as f32 / 255.0;
                (format!("#{}", &hex[2..8]), alpha)
            }
            _ => ("#000000".to_string(), 1.0),
        }
    } else if s.starts_with('@') || s.starts_with('?') {
        // Android theme/color reference cannot be resolved standalone; default to visible black
        ("#000000".to_string(), 1.0)
    } else {
        (s.to_string(), 1.0)
    }
}

fn escape_xml_attr(s: &str) -> String {
    s.replace('&', "&amp;")
        .replace('"', "&quot;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
}
