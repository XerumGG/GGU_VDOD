use std::io::{Cursor, Write};
use std::path::Path;

use base64::Engine;
use flate2::write::GzEncoder;
use flate2::Compression;
use image::{ExtendedColorType, ImageEncoder};
use viewer_core::{
    decode_bytes, decode_file, sniff_bytes, sniff_file, DecodeOptions, ImageFormat, PixelBuffer,
    ViewerError,
};

fn make_rgba_png(w: u32, h: u32, rgba: &[u8]) -> Vec<u8> {
    let mut out = Vec::new();
    let enc = image::codecs::png::PngEncoder::new(&mut out);
    enc.write_image(rgba, w, h, ExtendedColorType::Rgba8)
        .expect("encode png");
    out
}

fn make_rgb_jpeg(w: u32, h: u32, rgb: &[u8]) -> Vec<u8> {
    let mut out = Cursor::new(Vec::new());
    let enc = image::codecs::jpeg::JpegEncoder::new_with_quality(&mut out, 90);
    enc.write_image(rgb, w, h, ExtendedColorType::Rgb8)
        .expect("encode jpeg");
    out.into_inner()
}

#[test]
fn test_png_strict_unpremultiplied_alpha_zero_preserved() {
    // 2x1 PNG where pixel (0,0) has A=0 with packed game-texture RGB=(210, 120, 45)
    let pixels = vec![210, 120, 45, 0, 10, 200, 250, 255];
    let png_bytes = make_rgba_png(2, 1, &pixels);

    let img = decode_bytes(&png_bytes, Some(Path::new("packed.png")), &DecodeOptions::default())
        .expect("decode png");
    assert_eq!(img.format, ImageFormat::Png);
    assert_eq!(img.width(), 2);
    assert_eq!(img.height(), 1);

    let p0 = img.sample_pixel(0, 0).expect("pixel 0,0");
    assert_eq!(
        p0.rgba8,
        [210, 120, 45, 0],
        "A=0 RGB channels must NEVER be wiped out by premultiplication"
    );
    let p1 = img.sample_pixel(1, 0).expect("pixel 1,0");
    assert_eq!(p1.rgba8, [10, 200, 250, 255]);
}

#[test]
fn test_apng_multiframe_decode() {
    let mut out = Vec::new();
    {
        let mut encoder = png::Encoder::new(&mut out, 2, 2);
        encoder.set_color(png::ColorType::Rgba);
        encoder.set_depth(png::BitDepth::Eight);
        encoder.set_animated(2, 0).expect("set animated");
        encoder.set_frame_delay(1, 10).expect("frame delay"); // 100 ms
        let mut writer = encoder.write_header().expect("write header");
        // Frame 0: red
        let f0 = [255, 0, 0, 255].repeat(4);
        writer.write_image_data(&f0).expect("write f0");
        // Frame 1: green
        let f1 = [0, 255, 0, 255].repeat(4);
        writer.write_image_data(&f1).expect("write f1");
    }

    let sniff = sniff_bytes(&out, Some(Path::new("anim.png")));
    assert_eq!(sniff.format, ImageFormat::Apng);
    assert!(!sniff.extension_mismatch);

    let img = decode_bytes(&out, Some(Path::new("anim.png")), &DecodeOptions::default())
        .expect("decode apng");
    assert_eq!(img.format, ImageFormat::Apng);
    assert!(img.is_animated());
    assert_eq!(img.frames.len(), 2);
    assert_eq!(img.frames[0].delay_ms, 100);
    assert_eq!(img.sample_frame_pixel(0, 0, 0).unwrap().rgba8, [255, 0, 0, 255]);
    assert_eq!(img.sample_frame_pixel(1, 0, 0).unwrap().rgba8, [0, 255, 0, 255]);
}

#[test]
fn test_standard_raster_formats_jpeg_webp_gif_bmp_tga_qoi_pnm_pcx() {
    let opts = DecodeOptions::default();

    // JPEG
    let jpeg = make_rgb_jpeg(4, 4, &[200, 50, 100].repeat(16));
    let dec = decode_bytes(&jpeg, Some(Path::new("a.jpg")), &opts).expect("jpeg");
    assert_eq!(dec.format, ImageFormat::Jpeg);
    assert_eq!((dec.width(), dec.height()), (4, 4));

    // WebP (lossless)
    let mut webp = Vec::new();
    image::codecs::webp::WebPEncoder::new_lossless(&mut webp)
        .write_image(&[12, 34, 56, 255].repeat(4), 2, 2, ExtendedColorType::Rgba8)
        .expect("encode webp");
    let dec = decode_bytes(&webp, Some(Path::new("a.webp")), &opts).expect("webp");
    assert_eq!(dec.format, ImageFormat::WebP);
    assert_eq!(dec.sample_pixel(0, 0).unwrap().rgba8, [12, 34, 56, 255]);

    // Animated GIF (2 frames)
    let mut gif_bytes = Vec::new();
    {
        let palette = [255, 0, 0, 0, 0, 255];
        let mut enc = gif::Encoder::new(&mut gif_bytes, 2, 2, &palette).expect("gif enc");
        let mut f0 = gif::Frame::from_indexed_pixels(2, 2, vec![0, 0, 0, 0], None);
        f0.delay = 5; // 50ms
        enc.write_frame(&f0).expect("gif f0");
        let mut f1 = gif::Frame::from_indexed_pixels(2, 2, vec![1, 1, 1, 1], None);
        f1.delay = 10; // 100ms
        enc.write_frame(&f1).expect("gif f1");
    }
    let dec = decode_bytes(&gif_bytes, Some(Path::new("a.gif")), &opts).expect("gif");
    assert_eq!(dec.format, ImageFormat::Gif);
    assert_eq!(dec.frames.len(), 2);
    assert_eq!(dec.frames[0].delay_ms, 50);
    assert_eq!(dec.sample_frame_pixel(0, 0, 0).unwrap().rgba8, [255, 0, 0, 255]);
    assert_eq!(dec.sample_frame_pixel(1, 0, 0).unwrap().rgba8, [0, 0, 255, 255]);

    // BMP
    let mut bmp = Vec::new();
    image::codecs::bmp::BmpEncoder::new(&mut bmp)
        .write_image(&[10, 20, 30].repeat(4), 2, 2, ExtendedColorType::Rgb8)
        .expect("encode bmp");
    let dec = decode_bytes(&bmp, Some(Path::new("a.bmp")), &opts).expect("bmp");
    assert_eq!(dec.format, ImageFormat::Bmp);
    assert_eq!(dec.sample_pixel(0, 0).unwrap().rgba8, [10, 20, 30, 255]);

    // TGA
    let mut tga = Cursor::new(Vec::new());
    image::codecs::tga::TgaEncoder::new(&mut tga)
        .write_image(&[40, 80, 120, 255].repeat(4), 2, 2, ExtendedColorType::Rgba8)
        .expect("encode tga");
    let dec = decode_bytes(&tga.into_inner(), Some(Path::new("a.tga")), &opts).expect("tga");
    assert_eq!(dec.format, ImageFormat::Tga);
    assert_eq!(dec.sample_pixel(0, 0).unwrap().rgba8, [40, 80, 120, 255]);

    // QOI
    let mut qoi = Vec::new();
    image::codecs::qoi::QoiEncoder::new(&mut qoi)
        .write_image(&[99, 88, 77, 255].repeat(4), 2, 2, ExtendedColorType::Rgba8)
        .expect("encode qoi");
    let dec = decode_bytes(&qoi, Some(Path::new("a.qoi")), &opts).expect("qoi");
    assert_eq!(dec.format, ImageFormat::Qoi);
    assert_eq!(dec.sample_pixel(0, 0).unwrap().rgba8, [99, 88, 77, 255]);

    // PNM (P6 binary PPM)
    let ppm = b"P6\n2 1\n255\n\x10\x20\x30\x40\x50\x60";
    let dec = decode_bytes(ppm, Some(Path::new("a.ppm")), &opts).expect("ppm");
    assert_eq!(dec.format, ImageFormat::Pnm);
    assert_eq!(dec.sample_pixel(0, 0).unwrap().rgba8, [0x10, 0x20, 0x30, 255]);
    assert_eq!(dec.sample_pixel(1, 0).unwrap().rgba8, [0x40, 0x50, 0x60, 255]);

    // PCX (2x1 24-bit planar RGB)
    let mut pcx = vec![0u8; 128];
    pcx[0] = 0x0A; // manufacturer
    pcx[1] = 5;    // version
    pcx[2] = 1;    // RLE
    pcx[3] = 8;    // bpp
    pcx[8..10].copy_from_slice(&1u16.to_le_bytes()); // xmax=1 => width=2
    pcx[10..12].copy_from_slice(&0u16.to_le_bytes()); // ymax=0 => height=1
    pcx[65] = 3;   // 3 planes (RGB)
    pcx[66..68].copy_from_slice(&2u16.to_le_bytes()); // bytes_per_line=2
    // R plane: [10, 20], G plane: [30, 40], B plane: [50, 60] (all < 0xC0 so literal bytes)
    pcx.extend_from_slice(&[10, 20, 30, 40, 50, 60]);
    let dec = decode_bytes(&pcx, Some(Path::new("a.pcx")), &opts).expect("pcx");
    assert_eq!(dec.format, ImageFormat::Pcx);
    assert_eq!(dec.sample_pixel(0, 0).unwrap().rgba8, [10, 30, 50, 255]);
    assert_eq!(dec.sample_pixel(1, 0).unwrap().rgba8, [20, 40, 60, 255]);
}

#[test]
fn test_multipage_tiff_and_ico() {
    // 2-page TIFF: page 0 is 2x2 red, page 1 is 4x4 blue
    let mut tiff_bytes = Cursor::new(Vec::new());
    {
        let mut enc = tiff::encoder::TiffEncoder::new(&mut tiff_bytes).expect("tiff enc");
        enc.write_image::<tiff::encoder::colortype::RGBA8>(2, 2, &[255, 0, 0, 255].repeat(4))
            .expect("tiff p0");
        enc.write_image::<tiff::encoder::colortype::RGBA8>(4, 4, &[0, 0, 255, 255].repeat(16))
            .expect("tiff p1");
    }
    let raw_tiff = tiff_bytes.into_inner();
    let p0 = decode_bytes(&raw_tiff, Some(Path::new("m.tiff")), &DecodeOptions::default())
        .expect("tiff page 0");
    assert_eq!(p0.pages.len(), 2);
    assert_eq!((p0.width(), p0.height()), (2, 2));
    assert_eq!(p0.sample_pixel(0, 0).unwrap().rgba8, [255, 0, 0, 255]);

    let p1 = decode_bytes(
        &raw_tiff,
        Some(Path::new("m.tiff")),
        &DecodeOptions {
            page_index: 1,
            ..Default::default()
        },
    )
    .expect("tiff page 1");
    assert_eq!(p1.active_page, 1);
    assert_eq!((p1.width(), p1.height()), (4, 4));
    assert_eq!(p1.sample_pixel(0, 0).unwrap().rgba8, [0, 0, 255, 255]);

    // 2-page ICO: 16x16 green and 32x32 yellow
    let mut icon_dir = ico::IconDir::new(ico::ResourceType::Icon);
    let img16 = ico::IconImage::from_rgba_data(16, 16, [0, 255, 0, 255].repeat(16 * 16));
    icon_dir.add_entry(ico::IconDirEntry::encode(&img16).expect("ico 16"));
    let img32 = ico::IconImage::from_rgba_data(32, 32, [255, 255, 0, 255].repeat(32 * 32));
    icon_dir.add_entry(ico::IconDirEntry::encode(&img32).expect("ico 32"));
    let mut ico_bytes = Vec::new();
    icon_dir.write(&mut ico_bytes).expect("write ico");

    let ip0 = decode_bytes(&ico_bytes, Some(Path::new("a.ico")), &DecodeOptions::default())
        .expect("ico p0");
    assert_eq!(ip0.pages.len(), 2);
    assert_eq!((ip0.width(), ip0.height()), (16, 16));
    let ip1 = decode_bytes(
        &ico_bytes,
        Some(Path::new("a.ico")),
        &DecodeOptions {
            page_index: 1,
            ..Default::default()
        },
    )
    .expect("ico p1");
    assert_eq!((ip1.width(), ip1.height()), (32, 32));
    assert_eq!(ip1.sample_pixel(0, 0).unwrap().rgba8, [255, 255, 0, 255]);
}

#[test]
fn test_vector_svg_svgz_and_android_vectordrawable() {
    let svg = br##"<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16">
        <rect x="0" y="0" width="16" height="16" fill="#FF0000" fill-opacity="0.5"/>
    </svg>"##;

    let img_1x = decode_bytes(svg, Some(Path::new("icon.svg")), &DecodeOptions::default())
        .expect("svg 1x");
    assert_eq!(img_1x.format, ImageFormat::Svg);
    assert_eq!((img_1x.width(), img_1x.height()), (16, 16));
    // Verify cleanly unpremultiplied RGB (red should be ~255, not premultiplied ~128!)
    let px = img_1x.sample_pixel(8, 8).unwrap();
    assert!(px.rgba8[0] >= 250, "expected unpremultiplied red ~255, got {:?}", px.rgba8);
    assert!((120..=135).contains(&px.rgba8[3]), "expected alpha ~128, got {:?}", px.rgba8);

    // 2x raster scale
    let img_2x = decode_bytes(
        svg,
        Some(Path::new("icon.svg")),
        &DecodeOptions {
            vector_scale: 2.0,
            ..Default::default()
        },
    )
    .expect("svg 2x");
    assert_eq!((img_2x.width(), img_2x.height()), (32, 32));

    // SVGZ
    let mut gz = GzEncoder::new(Vec::new(), Compression::default());
    gz.write_all(svg).expect("gz write");
    let svgz = gz.finish().expect("gz finish");
    let dec_gz = decode_bytes(&svgz, Some(Path::new("icon.svgz")), &DecodeOptions::default())
        .expect("svgz");
    assert_eq!(dec_gz.format, ImageFormat::Svgz);
    assert_eq!((dec_gz.width(), dec_gz.height()), (16, 16));

    // Android VectorDrawable XML
    let vd_xml = br##"<vector xmlns:android="http://schemas.android.com/apk/res/android"
        android:width="24dp"
        android:height="24dp"
        android:viewportWidth="24"
        android:viewportHeight="24">
        <group android:translateX="0" android:translateY="0">
            <path android:fillColor="#FF00AAFF" android:pathData="M0,0 L24,0 L24,24 L0,24 Z" />
        </group>
    </vector>"##;
    let dec_vd = decode_bytes(vd_xml, Some(Path::new("ic_test.xml")), &DecodeOptions::default())
        .expect("vector drawable");
    assert_eq!(dec_vd.format, ImageFormat::VectorDrawable);
    assert_eq!((dec_vd.width(), dec_vd.height()), (24, 24));
    let vpx = dec_vd.sample_pixel(12, 12).unwrap();
    assert_eq!(vpx.rgba8, [0, 0xAA, 0xFF, 255]);
}

#[test]
fn test_vfx_exr_multilayer_hdr_pfm_dds_ktx2() {
    // 1. Multi-layer OpenEXR ("Beauty" + "Depth")
    use exr::prelude::*;
    let beauty = Layer::new(
        (2, 2),
        LayerAttributes::named("Beauty"),
        Encoding::FAST_LOSSLESS,
        AnyChannels::sort(SmallVec::from_vec(vec![
            AnyChannel::new("R", FlatSamples::F32(vec![2.5; 4])),
            AnyChannel::new("G", FlatSamples::F32(vec![1.0; 4])),
            AnyChannel::new("B", FlatSamples::F32(vec![0.5; 4])),
            AnyChannel::new("A", FlatSamples::F32(vec![1.0; 4])),
        ])),
    );
    let depth = Layer::new(
        (2, 2),
        LayerAttributes::named("Depth"),
        Encoding::FAST_LOSSLESS,
        AnyChannels::sort(SmallVec::from_vec(vec![AnyChannel::new(
            "Z",
            FlatSamples::F32(vec![4.25; 4]),
        )])),
    );
    let exr_img = Image::empty(ImageAttributes::new(IntegerBounds::from_dimensions((2, 2))))
        .with_layer(beauty)
        .with_layer(depth);
    let mut exr_bytes = Cursor::new(Vec::new());
    exr_img
        .write()
        .to_buffered(&mut exr_bytes)
        .expect("write multilayer exr");
    let raw_exr = exr_bytes.into_inner();

    let dec_beauty = decode_bytes(&raw_exr, Some(Path::new("aov.exr")), &DecodeOptions::default())
        .expect("decode exr beauty");
    assert_eq!(dec_beauty.format, ImageFormat::Exr);
    match &dec_beauty.buffer {
        PixelBuffer::Rgba32F {
            layers,
            active_layer,
            ..
        } => {
            assert_eq!(layers, &vec!["Beauty".to_string(), "Depth".to_string()]);
            assert_eq!(active_layer, "Beauty");
        }
        _ => panic!("expected Rgba32F for EXR"),
    }
    let bp = dec_beauty.sample_pixel(0, 0).unwrap();
    assert!(bp.is_hdr);
    assert!((bp.rgba32f[0] - 2.5).abs() < 1e-4);

    let dec_depth = decode_bytes(
        &raw_exr,
        Some(Path::new("aov.exr")),
        &DecodeOptions {
            layer_name: Some("Depth".into()),
            ..Default::default()
        },
    )
    .expect("decode exr depth");
    let dp = dec_depth.sample_pixel(0, 0).unwrap();
    assert!((dp.rgba32f[0] - 4.25).abs() < 1e-4);

    // 2. Radiance HDR
    let mut hdr_bytes = Vec::new();
    {
        let enc = image::codecs::hdr::HdrEncoder::new(&mut hdr_bytes);
        let pixels = [image::Rgb([2.0f32, 0.5, 0.25]); 4];
        enc.encode(&pixels, 2, 2).expect("encode hdr");
    }
    let dec_hdr = decode_bytes(&hdr_bytes, Some(Path::new("env.hdr")), &DecodeOptions::default())
        .expect("decode hdr");
    assert_eq!(dec_hdr.format, ImageFormat::Hdr);
    assert!(dec_hdr.buffer.is_hdr());
    let hp = dec_hdr.sample_pixel(0, 0).unwrap();
    assert!(hp.rgba32f[0] > 1.5);

    // 3. PFM (little-endian color PF, verifying bottom-to-top row flip)
    let mut pfm = b"PF\n1 2\n-1.0\n".to_vec();
    // Bottom row (y=1 in final image): red (1.5, 0.0, 0.0)
    for v in [1.5f32, 0.0, 0.0] {
        pfm.extend_from_slice(&v.to_le_bytes());
    }
    // Top row (y=0 in final image): green (0.0, 3.0, 0.0)
    for v in [0.0f32, 3.0, 0.0] {
        pfm.extend_from_slice(&v.to_le_bytes());
    }
    let dec_pfm = decode_bytes(&pfm, Some(Path::new("grad.pfm")), &DecodeOptions::default())
        .expect("decode pfm");
    assert_eq!(dec_pfm.format, ImageFormat::Pfm);
    assert!((dec_pfm.sample_pixel(0, 0).unwrap().rgba32f[1] - 3.0).abs() < 1e-5);
    assert!((dec_pfm.sample_pixel(0, 1).unwrap().rgba32f[0] - 1.5).abs() < 1e-5);

    // 4. DDS (uncompressed RGBA8)
    let mut dds = ddsfile::Dds::new_dxgi(ddsfile::NewDxgiParams {
        height: 2,
        width: 2,
        depth: None,
        format: ddsfile::DxgiFormat::R8G8B8A8_UNorm,
        mipmap_levels: Some(1),
        array_layers: None,
        caps2: None,
        is_cubemap: false,
        resource_dimension: ddsfile::D3D10ResourceDimension::Texture2D,
        alpha_mode: ddsfile::AlphaMode::Straight,
    })
    .expect("new dds");
    dds.data = [11, 22, 33, 255].repeat(4);
    let mut dds_bytes = Vec::new();
    dds.write(&mut dds_bytes).expect("write dds");
    let dec_dds = decode_bytes(&dds_bytes, Some(Path::new("tex.dds")), &DecodeOptions::default())
        .expect("decode dds");
    assert_eq!(dec_dds.format, ImageFormat::Dds);
    assert_eq!(dec_dds.sample_pixel(0, 0).unwrap().rgba8, [11, 22, 33, 255]);

    // 5. KTX2 (uncompressed R8G8B8A8_UNORM 2x2)
    let mut ktx2_bytes = Vec::new();
    // 12-byte identifier
    ktx2_bytes.extend_from_slice(&[
        0xAB, 0x4B, 0x54, 0x58, 0x20, 0x32, 0x30, 0xBB, 0x0D, 0x0A, 0x1A, 0x0A,
    ]);
    // Header (68 bytes): vkFormat=37 (R8G8B8A8_UNORM), typeSize=1, width=2, height=2, depth=0, layerCount=0, faceCount=1, levelCount=1, supercompression=0
    ktx2_bytes.extend_from_slice(&37u32.to_le_bytes());
    ktx2_bytes.extend_from_slice(&1u32.to_le_bytes());
    ktx2_bytes.extend_from_slice(&2u32.to_le_bytes());
    ktx2_bytes.extend_from_slice(&2u32.to_le_bytes());
    ktx2_bytes.extend_from_slice(&0u32.to_le_bytes());
    ktx2_bytes.extend_from_slice(&0u32.to_le_bytes());
    ktx2_bytes.extend_from_slice(&1u32.to_le_bytes());
    ktx2_bytes.extend_from_slice(&1u32.to_le_bytes());
    ktx2_bytes.extend_from_slice(&0u32.to_le_bytes());
    // Index (32 bytes): dfdOffset=0, dfdLen=0, kvdOffset=0, kvdLen=0, sgdOffset=0, sgdLen=0
    ktx2_bytes.extend_from_slice(&[0u8; 32]);
    // Level 0 index (24 bytes): byteOffset=104 (80 + 24), byteLength=16, uncompressedByteLength=16
    ktx2_bytes.extend_from_slice(&104u64.to_le_bytes());
    ktx2_bytes.extend_from_slice(&16u64.to_le_bytes());
    ktx2_bytes.extend_from_slice(&16u64.to_le_bytes());
    assert_eq!(ktx2_bytes.len(), 104);
    ktx2_bytes.extend_from_slice(&[55, 66, 77, 255].repeat(4));

    let dec_ktx2 = decode_bytes(
        &ktx2_bytes,
        Some(Path::new("tex.ktx2")),
        &DecodeOptions::default(),
    )
    .expect("decode ktx2");
    assert_eq!(dec_ktx2.format, ImageFormat::Ktx2);
    assert_eq!(
        dec_ktx2.sample_pixel(0, 0).unwrap().rgba8,
        [55, 66, 77, 255]
    );

    // 6. PSD (minimal valid 2x2 uncompressed RGB Photoshop document)
    let mut psd_bytes = Vec::new();
    psd_bytes.extend_from_slice(b"8BPS");
    psd_bytes.extend_from_slice(&1u16.to_be_bytes()); // version 1
    psd_bytes.extend_from_slice(&[0u8; 6]); // reserved
    psd_bytes.extend_from_slice(&3u16.to_be_bytes()); // 3 channels (RGB)
    psd_bytes.extend_from_slice(&2u32.to_be_bytes()); // height=2
    psd_bytes.extend_from_slice(&2u32.to_be_bytes()); // width=2
    psd_bytes.extend_from_slice(&8u16.to_be_bytes()); // depth=8
    psd_bytes.extend_from_slice(&3u16.to_be_bytes()); // color_mode=RGB(3)
    psd_bytes.extend_from_slice(&0u32.to_be_bytes()); // color mode data len=0
    psd_bytes.extend_from_slice(&0u32.to_be_bytes()); // image resources len=0
    psd_bytes.extend_from_slice(&0u32.to_be_bytes()); // layer & mask info len=0
    psd_bytes.extend_from_slice(&0u16.to_be_bytes()); // compression=0 (Raw)
    // Planar channels: R (4 bytes), G (4 bytes), B (4 bytes)
    psd_bytes.extend_from_slice(&[200u8; 4]);
    psd_bytes.extend_from_slice(&[100u8; 4]);
    psd_bytes.extend_from_slice(&[50u8; 4]);

    let dec_psd = decode_bytes(
        &psd_bytes,
        Some(Path::new("comp.psd")),
        &DecodeOptions::default(),
    )
    .expect("decode psd");
    assert_eq!(dec_psd.format, ImageFormat::Psd);
    assert_eq!(
        dec_psd.sample_pixel(0, 0).unwrap().rgba8,
        [200, 100, 50, 255]
    );
}

#[test]
fn test_containers_kra_ora_piskel_rpgmvp() {
    let opts = DecodeOptions::default();
    let sample_png = make_rgba_png(2, 2, &[77, 144, 211, 255].repeat(4));

    // KRA ZIP
    let mut kra_buf = Cursor::new(Vec::new());
    {
        let mut zw = zip::ZipWriter::new(&mut kra_buf);
        let zopts = zip::write::SimpleFileOptions::default()
            .compression_method(zip::CompressionMethod::Stored);
        zw.start_file("mimetype", zopts).unwrap();
        zw.write_all(b"application/x-krita").unwrap();
        zw.start_file("mergedimage.png", zopts).unwrap();
        zw.write_all(&sample_png).unwrap();
        zw.finish().unwrap();
    }
    let dec_kra = decode_bytes(&kra_buf.into_inner(), Some(Path::new("art.kra")), &opts)
        .expect("decode kra");
    assert_eq!(dec_kra.format, ImageFormat::Kra);
    assert_eq!(dec_kra.sample_pixel(0, 0).unwrap().rgba8, [77, 144, 211, 255]);

    // ORA ZIP
    let mut ora_buf = Cursor::new(Vec::new());
    {
        let mut zw = zip::ZipWriter::new(&mut ora_buf);
        let zopts = zip::write::SimpleFileOptions::default()
            .compression_method(zip::CompressionMethod::Stored);
        zw.start_file("mimetype", zopts).unwrap();
        zw.write_all(b"image/openraster").unwrap();
        zw.start_file("mergedimage.png", zopts).unwrap();
        zw.write_all(&sample_png).unwrap();
        zw.finish().unwrap();
    }
    let dec_ora = decode_bytes(&ora_buf.into_inner(), Some(Path::new("art.ora")), &opts)
        .expect("decode ora");
    assert_eq!(dec_ora.format, ImageFormat::Ora);
    assert_eq!(dec_ora.sample_pixel(0, 0).unwrap().rgba8, [77, 144, 211, 255]);

    // PISKEL (2 frames of 2x2 placed side by side in a 4x2 sprite sheet)
    let mut sheet = vec![0u8; 4 * 2 * 4];
    for y in 0..2 {
        for x in 0..2 {
            // Frame 0 (cols 0..2): red
            let i0 = (y * 4 + x) * 4;
            sheet[i0..i0 + 4].copy_from_slice(&[255, 0, 0, 255]);
            // Frame 1 (cols 2..4): cyan
            let i1 = (y * 4 + (x + 2)) * 4;
            sheet[i1..i1 + 4].copy_from_slice(&[0, 255, 255, 255]);
        }
    }
    let sheet_png = make_rgba_png(4, 2, &sheet);
    let b64 = base64::engine::general_purpose::STANDARD.encode(&sheet_png);
    let layer_json = serde_json::json!({
        "name": "Layer 1",
        "opacity": 1.0,
        "frameCount": 2,
        "chunks": [{
            "layout": [[0], [1]],
            "base64PNG": format!("data:image/png;base64,{b64}")
        }]
    })
    .to_string();
    let piskel_json = serde_json::json!({
        "modelVersion": 2,
        "piskel": {
            "name": "sprite",
            "fps": 10,
            "width": 2,
            "height": 2,
            "layers": [layer_json]
        }
    })
    .to_string();
    let dec_piskel = decode_bytes(
        piskel_json.as_bytes(),
        Some(Path::new("hero.piskel")),
        &opts,
    )
    .expect("decode piskel");
    assert_eq!(dec_piskel.format, ImageFormat::Piskel);
    assert_eq!(dec_piskel.frames.len(), 2);
    assert_eq!(dec_piskel.frames[0].delay_ms, 100);
    assert_eq!(
        dec_piskel.sample_frame_pixel(0, 0, 0).unwrap().rgba8,
        [255, 0, 0, 255]
    );
    assert_eq!(
        dec_piskel.sample_frame_pixel(1, 0, 0).unwrap().rgba8,
        [0, 255, 255, 255]
    );

    // RPGMVP: 16-byte RPGMV header + XOR-masked first 16 bytes of PNG + rest of PNG
    let mut rpgmvp = Vec::new();
    rpgmvp.extend_from_slice(&[
        b'R', b'P', b'G', b'M', b'V', 0, 0, 0, 0, 3, 1, 0, 0, 0, 0, 0,
    ]);
    let fake_key = [0xA5u8; 16];
    let mut masked_png = sample_png.clone();
    for i in 0..16 {
        masked_png[i] ^= fake_key[i];
    }
    rpgmvp.extend_from_slice(&masked_png);
    let dec_rpg = decode_bytes(&rpgmvp, Some(Path::new("hero.rpgmvp")), &opts)
        .expect("decode rpgmvp");
    assert_eq!(dec_rpg.format, ImageFormat::Rpgmvp);
    assert_eq!(dec_rpg.sample_pixel(0, 0).unwrap().rgba8, [77, 144, 211, 255]);
}

#[test]
fn test_camera_raw_preview_raf_and_dng() {
    let embedded_jpg = make_rgb_jpeg(8, 8, &[30, 180, 90].repeat(64));

    // 1. Synthetic Fuji RAF container with embedded JPEG at offset 128
    let mut raf = vec![0u8; 128];
    raf[..16].copy_from_slice(b"FUJIFILMCCD-RAW ");
    raf[84..88].copy_from_slice(&128u32.to_be_bytes());
    raf[88..92].copy_from_slice(&(embedded_jpg.len() as u32).to_be_bytes());
    raf.extend_from_slice(&embedded_jpg);

    let dec_raf = decode_bytes(&raf, Some(Path::new("shot.raf")), &DecodeOptions::default())
        .expect("decode raf preview");
    assert_eq!(dec_raf.format, ImageFormat::Raf);
    assert!(dec_raf.is_raw_preview);
    assert_eq!((dec_raf.width(), dec_raf.height()), (8, 8));

    // 2. Synthetic TIFF-based DNG with IFD0 pointing to JPEGInterchangeFormat (0x0201 / 0x0202)
    let mut dng = Vec::new();
    // Little-endian TIFF header: II, 42, IFD0 at offset 8
    dng.extend_from_slice(&[b'I', b'I', 0x2A, 0x00]);
    dng.extend_from_slice(&8u32.to_le_bytes());
    // IFD0 at offset 8: 2 entries -> 2 + 24 + 4 = 30 bytes -> JPEG starts at offset 64
    let jpeg_offset = 64u32;
    dng.extend_from_slice(&2u16.to_le_bytes());
    // Entry 1: tag 0x0201 (JPEGInterchangeFormat), type LONG(4), count 1, value jpeg_offset
    dng.extend_from_slice(&0x0201u16.to_le_bytes());
    dng.extend_from_slice(&4u16.to_le_bytes());
    dng.extend_from_slice(&1u32.to_le_bytes());
    dng.extend_from_slice(&jpeg_offset.to_le_bytes());
    // Entry 2: tag 0x0202 (JPEGInterchangeFormatLength), type LONG(4), count 1, value len
    dng.extend_from_slice(&0x0202u16.to_le_bytes());
    dng.extend_from_slice(&4u16.to_le_bytes());
    dng.extend_from_slice(&1u32.to_le_bytes());
    dng.extend_from_slice(&(embedded_jpg.len() as u32).to_le_bytes());
    // Next IFD = 0
    dng.extend_from_slice(&0u32.to_le_bytes());
    dng.resize(jpeg_offset as usize, 0);
    dng.extend_from_slice(&embedded_jpg);

    let dec_dng = decode_bytes(&dng, Some(Path::new("photo.dng")), &DecodeOptions::default())
        .expect("decode dng preview");
    assert_eq!(dec_dng.format, ImageFormat::Dng);
    assert!(dec_dng.is_raw_preview);
    assert_eq!((dec_dng.width(), dec_dng.height()), (8, 8));
}

#[test]
fn test_extension_mismatch_sniffing_and_decode() {
    let dir = tempfile::tempdir().expect("tempdir");
    let png_bytes = make_rgba_png(3, 2, &[11, 22, 33, 255].repeat(6));
    let misnamed = dir.path().join("actually_a_png.jpg");
    std::fs::write(&misnamed, &png_bytes).expect("write");

    let sniff = sniff_file(&misnamed).expect("sniff");
    assert_eq!(sniff.format, ImageFormat::Png);
    assert!(sniff.extension_mismatch);
    assert_eq!(sniff.declared_extension.as_deref(), Some("jpg"));

    let decoded = decode_file(&misnamed, &DecodeOptions::default()).expect("decode misnamed");
    assert_eq!(decoded.format, ImageFormat::Png);
    assert_eq!((decoded.width(), decoded.height()), (3, 2));
}

#[test]
fn test_layer_b_exotic_formats_need_optional_imagemagick_backend() {
    let dir = tempfile::tempdir().expect("tempdir");
    // JXL is now decoded natively via `jxl-oxide`, NOT Layer B.
    assert!(!ImageFormat::Jxl.is_layer_b_exotic());

    let cases: &[(&str, Vec<u8>, ImageFormat)] = &[
        ("a.avif", b"\x00\x00\x00\x18ftypavif\x00\x00\x00\x00mif1avif".to_vec(), ImageFormat::Avif),
        ("a.heic", b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic".to_vec(), ImageFormat::Heic),
        ("a.jp2", b"\x00\x00\x00\x0CjP  \x0D\x0A\x87\x0A\x00\x00\x00\x14ftypjp2 ".to_vec(), ImageFormat::Jp2),
        ("a.j2k", vec![0xFF, 0x4F, 0xFF, 0x51, 0x00, 0x29], ImageFormat::Jp2),
        ("a.wmf", vec![0xD7, 0xCD, 0xC6, 0x9A, 0x00, 0x00], ImageFormat::Wmf),
        ("a.ras", vec![0x59, 0xA6, 0x6A, 0x95, 0x00, 0x00, 0x00, 0x02], ImageFormat::Ras),
        ("a.sgi", vec![0x01, 0xDA, 0x01, 0x01, 0x00, 0x03, 0x00, 0x02], ImageFormat::Sgi),
        ("a.wbmp", vec![0x00, 0x00, 0x81, 0x00, 0xFF], ImageFormat::Wbmp),
        ("a.xbm", b"#define img_width 2\n#define img_height 2\n".to_vec(), ImageFormat::Xbm),
        ("a.xpm", b"/* XPM */\nstatic char *test[] = {};\n".to_vec(), ImageFormat::Xpm),
        ("a.xcf", b"gimp xcf file\0".to_vec(), ImageFormat::Xcf),
        ("a.fits", b"SIMPLE  =                    T".to_vec(), ImageFormat::Fits),
        ("a.dpx", b"SDPX\x00\x00\x00\x00".to_vec(), ImageFormat::Dpx),
        ("a.jxr", vec![0x49, 0x49, 0xBC, 0x01, 0x08, 0x00, 0x00, 0x00], ImageFormat::Jxr),
        ("a.psb", b"8BPS\x00\x02\x00\x00\x00\x00".to_vec(), ImageFormat::Psb),
    ];

    // EMF header (type=1, signature " EMF" at offset 40)
    let mut emf = vec![0u8; 44];
    emf[0..4].copy_from_slice(&1u32.to_le_bytes());
    emf[40..44].copy_from_slice(b" EMF");
    let emf_path = dir.path().join("vec.emf");
    std::fs::write(&emf_path, &emf).unwrap();
    assert_eq!(sniff_file(&emf_path).unwrap().format, ImageFormat::Emf);
    assert!(ImageFormat::Emf.is_layer_b_exotic());
    match decode_bytes(&emf, None, &DecodeOptions::default()) {
        Err(ViewerError::NeedsOptionalBackend(b)) => assert_eq!(b, "imagemagick"),
        other => panic!("expected NeedsOptionalBackend(imagemagick) for EMF, got {other:?}"),
    }

    // Standard non-placeable WMF header (type=1, header_size=9, version=0x0300)
    let wmf_std = vec![0x01, 0x00, 0x09, 0x00, 0x00, 0x03, 0x00, 0x00];
    assert_eq!(
        sniff_bytes(&wmf_std, Some(Path::new("std.wmf"))).format,
        ImageFormat::Wmf
    );

    // Also DICOM (magic at offset 128)
    let mut dcm = vec![0u8; 136];
    dcm[128..132].copy_from_slice(b"DICM");
    let dcm_path = dir.path().join("scan.dcm");
    std::fs::write(&dcm_path, &dcm).unwrap();
    assert_eq!(sniff_file(&dcm_path).unwrap().format, ImageFormat::Dcm);
    assert!(ImageFormat::Dcm.is_layer_b_exotic());
    match decode_bytes(&dcm, None, &DecodeOptions::default()) {
        Err(ViewerError::NeedsOptionalBackend(b)) => assert_eq!(b, "imagemagick"),
        other => panic!("expected NeedsOptionalBackend(imagemagick) for DCM, got {other:?}"),
    }

    let has_magick = viewer_core::discover_magick_path().is_some();
    for (name, bytes, expected_fmt) in cases {
        let p = dir.path().join(name);
        std::fs::write(&p, bytes).unwrap();
        let sniff = sniff_file(&p).unwrap();
        assert_eq!(sniff.format, *expected_fmt, "sniff mismatch for {name}");
        assert!(expected_fmt.is_layer_b_exotic(), "{name} must route to Layer B");

        // Hermetic check with path=None: always NeedsOptionalBackend("imagemagick")
        match decode_bytes(bytes, Some(&p), &DecodeOptions::default()) {
            Err(ViewerError::UnsupportedFormat(_)) => {
                panic!("{name} must NEVER return UnsupportedFormat");
            }
            Err(ViewerError::NeedsOptionalBackend(backend)) => {
                assert_eq!(backend, "imagemagick");
            }
            Err(ViewerError::SubprocessFailed(_)) if has_magick => {
                // Expected when host has magick.exe installed and we pass tiny synthetic headers.
            }
            other => panic!("unexpected result for {name}: {other:?}"),
        }
    }
}

fn crc32_ieee(chunk_type: &[u8; 4], data: &[u8]) -> u32 {
    let mut crc = 0xFFFF_FFFFu32;
    for &b in chunk_type.iter().chain(data.iter()) {
        crc ^= b as u32;
        for _ in 0..8 {
            crc = if crc & 1 != 0 {
                (crc >> 1) ^ 0xEDB8_8320
            } else {
                crc >> 1
            };
        }
    }
    !crc
}

fn push_png_chunk(dst: &mut Vec<u8>, chunk_type: &[u8; 4], data: &[u8]) {
    dst.extend_from_slice(&(data.len() as u32).to_be_bytes());
    dst.extend_from_slice(chunk_type);
    dst.extend_from_slice(data);
    dst.extend_from_slice(&crc32_ieee(chunk_type, data).to_be_bytes());
}

fn zlib_compress_rgba_rows(w: u32, h: u32, rgba: &[u8]) -> Vec<u8> {
    use flate2::write::ZlibEncoder;
    use flate2::Compression;
    let mut raw = Vec::with_capacity((h as usize) * (1 + (w as usize) * 4));
    for y in 0..h as usize {
        raw.push(0); // filter type None
        let start = y * (w as usize) * 4;
        raw.extend_from_slice(&rgba[start..start + (w as usize) * 4]);
    }
    let mut z = ZlibEncoder::new(Vec::new(), Compression::fast());
    z.write_all(&raw).expect("zlib write");
    z.finish().expect("zlib finish")
}

#[test]
fn test_apng_420x260_subrect_no_diagonal_shear() {
    let canvas_w = 420u32;
    let canvas_h = 260u32;
    let mut apng = Vec::new();
    apng.extend_from_slice(&[0x89, b'P', b'N', b'G', 0x0D, 0x0A, 0x1A, 0x0A]);

    // IHDR
    let mut ihdr = Vec::new();
    ihdr.extend_from_slice(&canvas_w.to_be_bytes());
    ihdr.extend_from_slice(&canvas_h.to_be_bytes());
    ihdr.extend_from_slice(&[8, 6, 0, 0, 0]); // 8-bit RGBA
    push_png_chunk(&mut apng, b"IHDR", &ihdr);

    // acTL: 3 frames, infinite loop
    let mut actl = Vec::new();
    actl.extend_from_slice(&3u32.to_be_bytes());
    actl.extend_from_slice(&0u32.to_be_bytes());
    push_png_chunk(&mut apng, b"acTL", &actl);

    let push_fctl = |dst: &mut Vec<u8>, seq: u32, w: u32, h: u32, xo: u32, yo: u32| {
        let mut fc = Vec::new();
        fc.extend_from_slice(&seq.to_be_bytes());
        fc.extend_from_slice(&w.to_be_bytes());
        fc.extend_from_slice(&h.to_be_bytes());
        fc.extend_from_slice(&xo.to_be_bytes());
        fc.extend_from_slice(&yo.to_be_bytes());
        fc.extend_from_slice(&90u16.to_be_bytes());
        fc.extend_from_slice(&1000u16.to_be_bytes());
        fc.push(0); // DisposeOp::None
        fc.push(0); // BlendOp::Source
        push_png_chunk(dst, b"fcTL", &fc);
    };

    // Frame 0: 420x260 dark blue background
    let f0 = [10u8, 20, 40, 255].repeat((canvas_w * canvas_h) as usize);
    push_fctl(&mut apng, 0, canvas_w, canvas_h, 0, 0);
    push_png_chunk(&mut apng, b"IDAT", &zlib_compress_rgba_rows(canvas_w, canvas_h, &f0));

    // Frame 1: 418x151 sub-rect at (0,0) with crisp vertical bar at x=200 (red left, green right)
    // (Exact non-256-aligned dimensions matching animated_12frames.apng!)
    let (f1w, f1h) = (418u32, 151u32);
    let mut f1 = vec![0u8; (f1w * f1h * 4) as usize];
    for y in 0..f1h {
        for x in 0..f1w {
            let idx = ((y * f1w + x) * 4) as usize;
            let px = if x < 200 {
                [255, 0, 0, 255]
            } else {
                [0, 255, 0, 255]
            };
            f1[idx..idx + 4].copy_from_slice(&px);
        }
    }
    push_fctl(&mut apng, 1, f1w, f1h, 0, 0);
    let mut fdat1 = 2u32.to_be_bytes().to_vec();
    fdat1.extend_from_slice(&zlib_compress_rgba_rows(f1w, f1h, &f1));
    push_png_chunk(&mut apng, b"fdAT", &fdat1);

    // Frame 2: 200x100 sub-rect at (100, 80) solid yellow
    let (f2w, f2h) = (200u32, 100u32);
    let f2 = [255u8, 255, 0, 255].repeat((f2w * f2h) as usize);
    push_fctl(&mut apng, 3, f2w, f2h, 100, 80);
    let mut fdat2 = 4u32.to_be_bytes().to_vec();
    fdat2.extend_from_slice(&zlib_compress_rgba_rows(f2w, f2h, &f2));
    push_png_chunk(&mut apng, b"fdAT", &fdat2);

    push_png_chunk(&mut apng, b"IEND", &[]);

    let img = decode_bytes(&apng, Some(Path::new("shear.apng")), &DecodeOptions::default())
        .expect("decode 420x260 apng");
    assert_eq!(img.format, ImageFormat::Apng);
    assert_eq!(img.frames.len(), 3);
    assert_eq!(img.frames[1].delay_ms, 90);

    // Check EVERY row of frame 1 around x=199/200 for zero horizontal row shift/shear!
    for y in 0..f1h {
        assert_eq!(
            img.sample_frame_pixel(1, 199, y).unwrap().rgba8,
            [255, 0, 0, 255],
            "row {y} left of boundary sheared!"
        );
        assert_eq!(
            img.sample_frame_pixel(1, 200, y).unwrap().rgba8,
            [0, 255, 0, 255],
            "row {y} right of boundary sheared!"
        );
    }
    // Untouched columns (418..420) and rows (151..260) remain frame 0 dark blue
    assert_eq!(img.sample_frame_pixel(1, 419, 10).unwrap().rgba8, [10, 20, 40, 255]);
    assert_eq!(img.sample_frame_pixel(1, 10, 200).unwrap().rgba8, [10, 20, 40, 255]);

    // Frame 2 sub-rect at (100, 80)
    assert_eq!(img.sample_frame_pixel(2, 100, 80).unwrap().rgba8, [255, 255, 0, 255]);
    assert_eq!(img.sample_frame_pixel(2, 299, 179).unwrap().rgba8, [255, 255, 0, 255]);
    assert_eq!(img.sample_frame_pixel(2, 99, 80).unwrap().rgba8, [255, 0, 0, 255]);

    // Also decode the real 420x260 animated_12frames.apng if present on this machine
    let real_apng = Path::new(r"C:\Users\insta\Downloads\ggu_viewer_image_test_suite\ggu_viewer_image_test_suite\02_animated_and_multipage\animated_12frames.apng");
    if real_apng.exists() {
        let real = decode_file(real_apng, &DecodeOptions::default()).expect("real apng");
        assert_eq!(real.format, ImageFormat::Apng);
        assert_eq!(real.frames.len(), 12);
        assert_eq!((real.width(), real.height()), (420, 260));
        for (i, f) in real.frames.iter().enumerate() {
            assert_eq!((f.buffer.width(), f.buffer.height()), (420, 260), "frame {i} dims");
        }
    }
}

#[test]
fn test_dib_headerless_bmp_decode() {
    // Build a valid 2x2 24-bpp BMP, strip its 14-byte BITMAPFILEHEADER -> headerless .dib
    let mut bmp = Vec::new();
    image::codecs::bmp::BmpEncoder::new(&mut bmp)
        .write_image(
            &[255, 0, 0, 0, 255, 0, 0, 0, 255, 255, 255, 0],
            2,
            2,
            ExtendedColorType::Rgb8,
        )
        .expect("encode bmp");
    let dib = &bmp[14..];

    let sniff = sniff_bytes(dib, Some(Path::new("sample.dib")));
    assert_eq!(sniff.format, ImageFormat::Dib);
    assert!(!sniff.extension_mismatch);

    let dec = decode_bytes(dib, Some(Path::new("sample.dib")), &DecodeOptions::default())
        .expect("decode dib");
    assert_eq!(dec.format, ImageFormat::Dib);
    assert_eq!((dec.width(), dec.height()), (2, 2));
    assert_eq!(dec.sample_pixel(0, 0).unwrap().rgba8, [255, 0, 0, 255]);
    assert_eq!(dec.sample_pixel(1, 0).unwrap().rgba8, [0, 255, 0, 255]);
    assert_eq!(dec.sample_pixel(0, 1).unwrap().rgba8, [0, 0, 255, 255]);
    assert_eq!(dec.sample_pixel(1, 1).unwrap().rgba8, [255, 255, 0, 255]);

    // Also decode the real sample.dib if present on this machine
    let real_dib = Path::new(r"C:\Users\insta\Downloads\ggu_viewer_image_test_suite\ggu_viewer_image_test_suite\01_standard_raster\sample.dib");
    if real_dib.exists() {
        let real = decode_file(real_dib, &DecodeOptions::default()).expect("real dib");
        assert_eq!(real.format, ImageFormat::Dib);
        assert_eq!((real.width(), real.height()), (512, 320));
    }
}

#[test]
fn test_jxl_native_decode_via_jxl_oxide() {
    assert!(!ImageFormat::Jxl.is_layer_b_exotic());

    // Minimal valid JXL codestream from jxl-oxide docs (1x1 or small valid image)
    let real_jxl = Path::new(r"C:\Users\insta\Downloads\ggu_viewer_image_test_suite\ggu_viewer_image_test_suite\03_nextgen_hdr_and_vfx\sample.jxl");
    if real_jxl.exists() {
        let dec = decode_file(real_jxl, &DecodeOptions::default()).expect("decode real jxl");
        assert_eq!(dec.format, ImageFormat::Jxl);
        assert!(dec.width() > 0 && dec.height() > 0);
    }

    // Hermetic valid JXL codestream test vector (same vector used in jxl-oxide documentation)
    let minimal_jxl: &[u8] = &[
        0xFF, 0x0A, 0x30, 0x54, 0x10, 0x09, 0x08, 0x06, 0x01, 0x00, 0x78, 0x00, 0x4B, 0x38, 0x41,
        0x3C, 0xB6, 0x3A, 0x51, 0xFE, 0x00, 0x47, 0x1E, 0xA0, 0x85, 0xB8, 0x27, 0x1A, 0x48, 0x45,
        0x84, 0x1B, 0x71, 0x4F, 0xA8, 0x3E, 0x8E, 0x30, 0x03, 0x92, 0x84, 0x01,
    ];
    let dec = decode_bytes(minimal_jxl, Some(Path::new("tiny.jxl")), &DecodeOptions::default())
        .expect("decode minimal jxl");
    assert_eq!(dec.format, ImageFormat::Jxl);
    assert!(dec.width() > 0 && dec.height() > 0);
}

#[test]
fn test_aseprite_ani_cr3_vtf_sniff_and_decode() {
    let opts = DecodeOptions::default();

    // 1. ANI (Windows Animated Cursor) with 2 embedded 16x16 cursor frames, seq + rate
    let make_ico_bytes = |color: [u8; 4]| -> Vec<u8> {
        let mut dir = ico::IconDir::new(ico::ResourceType::Icon);
        let img = ico::IconImage::from_rgba_data(16, 16, color.repeat(16 * 16));
        dir.add_entry(ico::IconDirEntry::encode(&img).unwrap());
        let mut buf = Vec::new();
        dir.write(&mut buf).unwrap();
        buf
    };
    let icon0 = make_ico_bytes([255, 0, 0, 255]);
    let icon1 = make_ico_bytes([0, 0, 255, 255]);

    let mut fram_payload = b"fram".to_vec();
    for icon in [&icon0, &icon1] {
        fram_payload.extend_from_slice(b"icon");
        fram_payload.extend_from_slice(&(icon.len() as u32).to_le_bytes());
        fram_payload.extend_from_slice(icon);
        if icon.len() & 1 == 1 {
            fram_payload.push(0);
        }
    }

    let mut anih = [0u8; 36];
    anih[0..4].copy_from_slice(&36u32.to_le_bytes()); // cbSize
    anih[4..8].copy_from_slice(&2u32.to_le_bytes()); // nFrames
    anih[8..12].copy_from_slice(&2u32.to_le_bytes()); // nSteps
    anih[28..32].copy_from_slice(&6u32.to_le_bytes()); // iDispRate = 6 jiffies (~100ms)

    let mut rate = Vec::new();
    rate.extend_from_slice(&6u32.to_le_bytes()); // 100ms
    rate.extend_from_slice(&12u32.to_le_bytes()); // 200ms

    let mut seq = Vec::new();
    seq.extend_from_slice(&1u32.to_le_bytes()); // step 0 -> icon 1 (blue)
    seq.extend_from_slice(&0u32.to_le_bytes()); // step 1 -> icon 0 (red)

    let mut acon = b"ACON".to_vec();
    for (tag, payload) in [
        (b"anih", &anih[..]),
        (b"rate", &rate[..]),
        (b"seq ", &seq[..]),
        (b"LIST", &fram_payload[..]),
    ] {
        acon.extend_from_slice(tag);
        acon.extend_from_slice(&(payload.len() as u32).to_le_bytes());
        acon.extend_from_slice(payload);
        if payload.len() & 1 == 1 {
            acon.push(0);
        }
    }
    let mut ani = b"RIFF".to_vec();
    ani.extend_from_slice(&(acon.len() as u32).to_le_bytes());
    ani.extend_from_slice(&acon);

    let dec_ani = decode_bytes(&ani, Some(Path::new("busy.ani")), &opts).expect("decode ani");
    assert_eq!(dec_ani.format, ImageFormat::Ani);
    assert_eq!(dec_ani.frames.len(), 2);
    assert_eq!(dec_ani.frames[0].delay_ms, 100);
    assert_eq!(dec_ani.frames[1].delay_ms, 200);
    assert_eq!(dec_ani.sample_frame_pixel(0, 0, 0).unwrap().rgba8, [0, 0, 255, 255]);
    assert_eq!(dec_ani.sample_frame_pixel(1, 0, 0).unwrap().rgba8, [255, 0, 0, 255]);

    // 2. CR3 (Canon ISO-BMFF RAW fast preview via moov/uuid/PRVW)
    let preview_jpg = make_rgb_jpeg(16, 12, &[50, 120, 220].repeat(16 * 12));
    let mut prvw_payload = vec![0u8; 16];
    prvw_payload.extend_from_slice(&preview_jpg);
    let mut prvw_box = Vec::new();
    prvw_box.extend_from_slice(&((8 + prvw_payload.len()) as u32).to_be_bytes());
    prvw_box.extend_from_slice(b"PRVW");
    prvw_box.extend_from_slice(&prvw_payload);

    let mut uuid_payload = vec![0xAAu8; 16];
    uuid_payload.extend_from_slice(&prvw_box);
    let mut uuid_box = Vec::new();
    uuid_box.extend_from_slice(&((8 + uuid_payload.len()) as u32).to_be_bytes());
    uuid_box.extend_from_slice(b"uuid");
    uuid_box.extend_from_slice(&uuid_payload);

    let mut cr3 = Vec::new();
    cr3.extend_from_slice(&24u32.to_be_bytes());
    cr3.extend_from_slice(b"ftypcrx \x00\x00\x00\x01crx isom");
    cr3.extend_from_slice(&uuid_box);

    let dec_cr3 = decode_bytes(&cr3, Some(Path::new("canon.cr3")), &opts).expect("decode cr3");
    assert_eq!(dec_cr3.format, ImageFormat::Cr3);
    assert!(dec_cr3.is_raw_preview);
    assert_eq!((dec_cr3.width(), dec_cr3.height()), (16, 12));

    // 3a. VTF 7.3 RGBA8888 with resource directory tag [0x30, 0x00, 0x00] and 2 mips (1x1 + 2x2)
    let mut vtf = vec![0u8; 96];
    vtf[0..4].copy_from_slice(b"VTF\0");
    vtf[4..8].copy_from_slice(&7u32.to_le_bytes()); // major 7
    vtf[8..12].copy_from_slice(&3u32.to_le_bytes()); // minor 3
    vtf[12..16].copy_from_slice(&96u32.to_le_bytes()); // header size 96
    vtf[16..18].copy_from_slice(&2u16.to_le_bytes()); // width 2
    vtf[18..20].copy_from_slice(&2u16.to_le_bytes()); // height 2
    vtf[24..26].copy_from_slice(&1u16.to_le_bytes()); // 1 frame
    vtf[52..56].copy_from_slice(&0i32.to_le_bytes()); // RGBA8888
    vtf[56] = 2; // 2 mipmaps (1x1 then 2x2)
    vtf[57..61].copy_from_slice(&(-1i32).to_le_bytes()); // no low-res
    vtf[63..65].copy_from_slice(&1u16.to_le_bytes()); // depth 1
    vtf[68..72].copy_from_slice(&1u32.to_le_bytes()); // 1 resource entry
    vtf[80..84].copy_from_slice(&[0x30, 0x00, 0x00, 0x00]); // high-res data tag
    vtf[84..88].copy_from_slice(&96u32.to_le_bytes()); // offset 96
    vtf.extend_from_slice(&[1, 2, 3, 255]); // mip 1 (1x1)
    vtf.extend_from_slice(&[44, 188, 222, 255].repeat(4)); // mip 0 (2x2)

    let dec_vtf = decode_bytes(&vtf, Some(Path::new("wall.vtf")), &opts).expect("decode vtf 7.3");
    assert_eq!(dec_vtf.format, ImageFormat::Vtf);
    assert_eq!((dec_vtf.width(), dec_vtf.height()), (2, 2));
    assert_eq!(dec_vtf.sample_pixel(0, 0).unwrap().rgba8, [44, 188, 222, 255]);

    // 3b. VTF 7.2 DXT1 (BC1) 4x4 texture with 16-byte headerless low-res skipped
    let mut vtf_dxt = vec![0u8; 80];
    vtf_dxt[0..4].copy_from_slice(b"VTF\0");
    vtf_dxt[4..8].copy_from_slice(&7u32.to_le_bytes());
    vtf_dxt[8..12].copy_from_slice(&2u32.to_le_bytes());
    vtf_dxt[12..16].copy_from_slice(&80u32.to_le_bytes());
    vtf_dxt[16..18].copy_from_slice(&4u16.to_le_bytes());
    vtf_dxt[18..20].copy_from_slice(&4u16.to_le_bytes());
    vtf_dxt[24..26].copy_from_slice(&1u16.to_le_bytes());
    vtf_dxt[52..56].copy_from_slice(&13i32.to_le_bytes()); // DXT1
    vtf_dxt[56] = 1; // 1 mip
    vtf_dxt[57..61].copy_from_slice(&(-1i32).to_le_bytes());
    vtf_dxt[63..65].copy_from_slice(&1u16.to_le_bytes());
    // Solid pure red BC1 block: color0 = 0xF800 (R=31,G=0,B=0), color1 = 0x0000, indices = 0
    vtf_dxt.extend_from_slice(&[0x00, 0xF8, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00]);
    let dec_vtf_dxt =
        decode_bytes(&vtf_dxt, Some(Path::new("brick.vtf")), &opts).expect("decode vtf dxt1");
    assert_eq!(dec_vtf_dxt.format, ImageFormat::Vtf);
    assert_eq!((dec_vtf_dxt.width(), dec_vtf_dxt.height()), (4, 4));
    assert!(dec_vtf_dxt.sample_pixel(0, 0).unwrap().rgba8[0] >= 248);

    // 4. Aseprite (.ase) 2x2 RGBA, 2 frames with Layer + Raw Image Cels (100ms & 250ms)
    let make_chunk = |chunk_type: u16, data: &[u8]| -> Vec<u8> {
        let mut c = Vec::with_capacity(6 + data.len());
        c.extend_from_slice(&((6 + data.len()) as u32).to_le_bytes());
        c.extend_from_slice(&chunk_type.to_le_bytes());
        c.extend_from_slice(data);
        c
    };
    let make_frame = |duration_ms: u16, chunks: &[Vec<u8>]| -> Vec<u8> {
        let body_len: usize = chunks.iter().map(|c| c.len()).sum();
        let total = 16 + body_len;
        let mut f = Vec::with_capacity(total);
        f.extend_from_slice(&(total as u32).to_le_bytes());
        f.extend_from_slice(&0xF1FAu16.to_le_bytes()); // frame magic
        f.extend_from_slice(&(chunks.len() as u16).to_le_bytes());
        f.extend_from_slice(&duration_ms.to_le_bytes());
        f.extend_from_slice(&[0u8; 2]); // reserved
        f.extend_from_slice(&(chunks.len() as u32).to_le_bytes());
        for c in chunks {
            f.extend_from_slice(c);
        }
        f
    };
    // Layer chunk (0x2004): flags=1 (visible), type=0 (image), child=0, w=0, h=0, blend=0, opacity=255, name="L0"
    let mut layer_data = Vec::new();
    layer_data.extend_from_slice(&1u16.to_le_bytes()); // flags: visible
    layer_data.extend_from_slice(&0u16.to_le_bytes()); // type: normal image
    layer_data.extend_from_slice(&0u16.to_le_bytes()); // child level
    layer_data.extend_from_slice(&0u16.to_le_bytes()); // default w
    layer_data.extend_from_slice(&0u16.to_le_bytes()); // default h
    layer_data.extend_from_slice(&0u16.to_le_bytes()); // blend mode: normal
    layer_data.push(255); // opacity
    layer_data.extend_from_slice(&[0u8; 3]); // reserved
    layer_data.extend_from_slice(&2u16.to_le_bytes()); // name len
    layer_data.extend_from_slice(b"L0");
    let layer_chunk = make_chunk(0x2004, &layer_data);

    let make_cel_chunk = |rgba: [u8; 4]| -> Vec<u8> {
        let mut cel = Vec::new();
        cel.extend_from_slice(&0u16.to_le_bytes()); // layer index 0
        cel.extend_from_slice(&0i16.to_le_bytes()); // x
        cel.extend_from_slice(&0i16.to_le_bytes()); // y
        cel.push(255); // opacity
        cel.extend_from_slice(&0u16.to_le_bytes()); // cel type: 0 = raw image
        cel.extend_from_slice(&0i16.to_le_bytes()); // z-index (1.3, safe 0)
        cel.extend_from_slice(&[0u8; 5]); // reserved
        cel.extend_from_slice(&2u16.to_le_bytes()); // width
        cel.extend_from_slice(&2u16.to_le_bytes()); // height
        cel.extend_from_slice(&rgba.repeat(4));
        make_chunk(0x2005, &cel)
    };

    let f0 = make_frame(100, &[layer_chunk, make_cel_chunk([255, 0, 128, 255])]);
    let f1 = make_frame(250, &[make_cel_chunk([0, 200, 255, 255])]);
    let total_size = 128 + f0.len() + f1.len();
    let mut ase = vec![0u8; 128];
    ase[0..4].copy_from_slice(&(total_size as u32).to_le_bytes());
    ase[4..6].copy_from_slice(&0xA5E0u16.to_le_bytes());
    ase[6..8].copy_from_slice(&2u16.to_le_bytes()); // 2 frames
    ase[8..10].copy_from_slice(&2u16.to_le_bytes()); // width 2
    ase[10..12].copy_from_slice(&2u16.to_le_bytes()); // height 2
    ase[12..14].copy_from_slice(&32u16.to_le_bytes()); // 32 bpp RGBA
    ase[16..18].copy_from_slice(&100u16.to_le_bytes()); // default speed
    ase[32..34].copy_from_slice(&1u16.to_le_bytes()); // num colors
    ase.extend_from_slice(&f0);
    ase.extend_from_slice(&f1);

    let dec_ase = decode_bytes(&ase, Some(Path::new("hero.ase")), &opts).expect("decode ase");
    assert_eq!(dec_ase.format, ImageFormat::Aseprite);
    assert_eq!(dec_ase.frames.len(), 2);
    assert_eq!(dec_ase.frames[0].delay_ms, 100);
    assert_eq!(dec_ase.frames[1].delay_ms, 250);
    assert_eq!(dec_ase.sample_frame_pixel(0, 0, 0).unwrap().rgba8, [255, 0, 128, 255]);
    assert_eq!(dec_ase.sample_frame_pixel(1, 0, 0).unwrap().rgba8, [0, 200, 255, 255]);
}

#[test]
fn test_discover_magick_path_in_priority_order() {
    let tmp = tempfile::tempdir().expect("tempdir");
    let deps_dir = tmp.path().join("deps");
    let im_v1 = deps_dir.join("imagemagick").join("7.1.1-43");
    let im_v2 = deps_dir.join("imagemagick").join("7.1.2-0");
    let sys_dir = tmp.path().join("sysbin");
    std::fs::create_dir_all(&im_v1).unwrap();
    std::fs::create_dir_all(im_v2.join("bin")).unwrap();
    std::fs::create_dir_all(&sys_dir).unwrap();

    // Empty dirs -> None
    assert_eq!(
        viewer_core::discover_magick_path_in(Some(&deps_dir), Some(sys_dir.as_os_str())),
        None
    );

    // System PATH fallback
    let sys_magick = sys_dir.join("magick.exe");
    std::fs::write(&sys_magick, b"stub").unwrap();
    assert_eq!(
        viewer_core::discover_magick_path_in(Some(&deps_dir), Some(sys_dir.as_os_str())),
        Some(sys_magick)
    );

    // Subdirectory scan in deps/imagemagick/ takes precedence over PATH
    let v1_magick = im_v1.join("magick.exe");
    std::fs::write(&v1_magick, b"stub").unwrap();
    let v2_magick = im_v2.join("bin").join("magick.exe");
    std::fs::write(&v2_magick, b"stub").unwrap();

    // Explicit `deps_state.json` active_version selects 7.1.1-43 even though 7.1.2-0 exists
    let state_json = serde_json::json!({
        "schema_version": 1,
        "deps": {
            "imagemagick": {
                "id": "imagemagick",
                "active_version": "7.1.1-43"
            }
        }
    });
    std::fs::write(deps_dir.join("deps_state.json"), state_json.to_string()).unwrap();
    assert_eq!(
        viewer_core::discover_magick_path_in(Some(&deps_dir), Some(sys_dir.as_os_str())),
        Some(v1_magick)
    );
}

#[test]
fn test_all_54_real_suite_files_decode_when_present() {
    let suite_root = Path::new(
        r"C:\Users\insta\Downloads\ggu_viewer_image_test_suite\ggu_viewer_image_test_suite",
    );
    if !suite_root.is_dir() {
        return;
    }

    let mut stack = vec![suite_root.to_path_buf()];
    let mut files = Vec::new();
    while let Some(dir) = stack.pop() {
        for entry in std::fs::read_dir(dir).expect("read_dir").flatten() {
            let p = entry.path();
            if p.is_dir() {
                stack.push(p);
            } else if p.extension().and_then(|e| e.to_str()) != Some("txt") {
                files.push(p);
            }
        }
    }
    files.sort();
    assert!(
        files.len() >= 54,
        "expected >=54 suite files, found {}",
        files.len()
    );

    let magick_available = viewer_core::discover_magick_path().is_some();
    let opts = DecodeOptions::default();
    let mut ok = 0usize;
    let mut failures = Vec::new();

    for path in &files {
        let rel = path.strip_prefix(suite_root).unwrap_or(path);
        match sniff_file(path) {
            Ok(sniff) => match decode_file(path, &opts) {
                Ok(img) => {
                    assert!(
                        img.width() > 0 && img.height() > 0,
                        "zero dims on {}",
                        rel.display()
                    );
                    ok += 1;
                }
                Err(ViewerError::NeedsOptionalBackend(b))
                    if !magick_available && sniff.format.is_layer_b_exotic() && b == "imagemagick" =>
                {
                    ok += 1;
                }
                Err(e) => {
                    failures.push(format!("{} (sniff={:?}): {e}", rel.display(), sniff.format));
                }
            },
            Err(e) => failures.push(format!("{} (sniff err): {e}", rel.display())),
        }
    }

    assert!(
        failures.is_empty(),
        "Suite decode failures ({ok}/{} ok):\n{}",
        files.len(),
        failures.join("\n")
    );
    assert_eq!(ok, files.len());
}

#[test]
fn test_expanded_image_formats_sniffing_and_exclusions() {
    use viewer_core::ContainerKind;

    // 1. Magic-byte + extension sniff cases for expanded Layer B, native aliases, BigTIFF & RAWs
    let mut dcm = vec![0u8; 136];
    dcm[128..132].copy_from_slice(b"DICM");

    let cases: &[(&str, Vec<u8>, ImageFormat, bool)] = &[
        ("a.xcf", b"gimp xcf file\0".to_vec(), ImageFormat::Xcf, true),
        ("a.psb", b"8BPS\x00\x02\x00\x00\x00\x00".to_vec(), ImageFormat::Psb, true),
        ("a.dcm", dcm.clone(), ImageFormat::Dcm, true),
        ("a.dicom", dcm, ImageFormat::Dcm, true),
        ("a.heif", b"\x00\x00\x00\x18ftypmif1\x00\x00\x00\x00mif1heic".to_vec(), ImageFormat::Heic, true),
        ("a.hif", b"\x00\x00\x00\x18ftypheix\x00\x00\x00\x00mif1heix".to_vec(), ImageFormat::Heic, true),
        ("a.avci", b"\x00\x00\x00\x18ftypavci\x00\x00\x00\x00mif1avci".to_vec(), ImageFormat::Avif, true),
        ("a.j2k", vec![0xFF, 0x4F, 0xFF, 0x51, 0x00, 0x29], ImageFormat::Jp2, true),
        ("a.jpt", b"\x00\x00\x00\x0CjP  \x0D\x0A\x87\x0A".to_vec(), ImageFormat::Jp2, true),
        ("a.jpx", b"\x00\x00\x00\x0CjP  \x0D\x0A\x87\x0A".to_vec(), ImageFormat::Jp2, true),
        ("a.jxr", vec![0x49, 0x49, 0xBC, 0x01, 0x08, 0x00], ImageFormat::Jxr, true),
        ("a.wdp", vec![0x49, 0x49, 0xBC, 0x01, 0x08, 0x00], ImageFormat::Jxr, true),
        ("a.hdp", vec![0x49, 0x49, 0xBC, 0x01, 0x08, 0x00], ImageFormat::Jxr, true),
        ("a.jng", vec![0x8B, b'J', b'N', b'G', 0x0D, 0x0A, 0x1A, 0x0A], ImageFormat::Jng, true),
        ("a.jb2", vec![0x97, b'J', b'B', b'2', 0x0D, 0x0A, 0x1A, 0x0A], ImageFormat::Jbig2, true),
        ("a.jbig2", vec![0x97, b'J', b'B', b'2', 0x0D, 0x0A, 0x1A, 0x0A], ImageFormat::Jbig2, true),
        ("a.cin", vec![0x80, 0x2A, 0x5F, 0xD7, 0x00, 0x00], ImageFormat::Cin, true),
        ("a.iff", b"FORM\x00\x00\x00\x20ILBM".to_vec(), ImageFormat::Ilbm, true),
        ("a.ilbm", b"FORM\x00\x00\x00\x20ILBM".to_vec(), ImageFormat::Ilbm, true),
        ("a.lbm", b"FORM\x00\x00\x00\x20PBM ".to_vec(), ImageFormat::Ilbm, true),
        ("a.ptif", vec![b'I', b'I', 0x2B, 0x00, 0x08, 0x00], ImageFormat::Tiff, false),
        ("a.tiff64", vec![b'M', b'M', 0x00, 0x2B, 0x00, 0x08], ImageFormat::Tiff, false),
        ("a.mpo", vec![0xFF, 0xD8, 0xFF, 0xE1], ImageFormat::Jpeg, false),
        ("a.jpe", vec![0xFF, 0xD8, 0xFF, 0xE0], ImageFormat::Jpeg, false),
        ("a.jfif", vec![0xFF, 0xD8, 0xFF, 0xE0], ImageFormat::Jpeg, false),
        ("a.pjpeg", vec![0xFF, 0xD8, 0xFF, 0xE0], ImageFormat::Jpeg, false),
        ("a.jps", vec![0xFF, 0xD8, 0xFF, 0xE0], ImageFormat::Jpeg, false),
        ("a.gif87", b"GIF87a\x01\x00".to_vec(), ImageFormat::Gif, false),
        ("a.bmp2", b"BM\x00\x00".to_vec(), ImageFormat::Bmp, false),
        ("a.bmp3", b"BM\x00\x00".to_vec(), ImageFormat::Bmp, false),
        ("a.pct", vec![0u8; 16], ImageFormat::Pict, true),
        ("a.pict", vec![0u8; 16], ImageFormat::Pict, true),
        ("a.g3", vec![0u8; 16], ImageFormat::Fax, true),
        ("a.group4", vec![0u8; 16], ImageFormat::Fax, true),
        ("a.fax", vec![0u8; 16], ImageFormat::Fax, true),
        ("a.otb", vec![0u8; 16], ImageFormat::Otb, true),
        ("a.pdb", vec![0u8; 16], ImageFormat::Pdb, true),
        ("a.xwd", vec![0u8; 16], ImageFormat::Xwd, true),
        ("a.miff", b"id=ImageMagick\n".to_vec(), ImageFormat::Miff, true),
        ("a.viff", vec![0xAB, 0x01, 0x00, 0x00], ImageFormat::Viff, true),
        ("a.cut", vec![0u8; 16], ImageFormat::Cut, true),
        ("a.tim", vec![0u8; 16], ImageFormat::Tim, true),
        ("a.rla", vec![0u8; 16], ImageFormat::Rla, true),
        ("a.palm", vec![0u8; 16], ImageFormat::Palm, true),
        ("a.cr2", b"II\x2A\x00\x10\x00\x00\x00CR\x02\x00".to_vec(), ImageFormat::Cr2, false),
        ("a.nef", b"MM\x00\x2A\x00\x00\x00\x08".to_vec(), ImageFormat::Nef, false),
        ("a.arw", b"II\x2A\x00\x08\x00\x00\x00".to_vec(), ImageFormat::Arw, false),
        ("a.orf", b"IIRO\x08\x00\x00\x00".to_vec(), ImageFormat::Orf, false),
        ("a.rw2", b"II\x55\x00\x08\x00\x00\x00".to_vec(), ImageFormat::Rw2, false),
        ("a.raf", b"FUJIFILMCCD-RAW ".to_vec(), ImageFormat::Raf, false),
        ("a.dcr", b"II\x2A\x00\x08\x00\x00\x00".to_vec(), ImageFormat::Raw, false),
        ("a.pef", b"MM\x00\x2A\x00\x00\x00\x08".to_vec(), ImageFormat::Raw, false),
        ("a.srw", b"II\x2A\x00\x08\x00\x00\x00".to_vec(), ImageFormat::Raw, false),
        ("a.3fr", b"II\x2A\x00\x08\x00\x00\x00".to_vec(), ImageFormat::Raw, false),
        ("a.mrw", vec![0x00, b'M', b'R', b'M', 0x00, 0x00], ImageFormat::Raw, false),
        ("a.erf", b"II\x2A\x00\x08\x00\x00\x00".to_vec(), ImageFormat::Raw, false),
        ("a.kdc", b"II\x2A\x00\x08\x00\x00\x00".to_vec(), ImageFormat::Raw, false),
        ("a.mos", b"II\x2A\x00\x08\x00\x00\x00".to_vec(), ImageFormat::Raw, false),
        ("a.x3f", b"FOVb\x00\x00\x02\x00".to_vec(), ImageFormat::Raw, false),
        ("a.iiq", b"II\x2A\x00\x08\x00\x00\x00".to_vec(), ImageFormat::Raw, false),
    ];

    for (name, bytes, expected_fmt, expected_layer_b) in cases {
        let res = sniff_bytes(bytes, Some(Path::new(name)));
        assert_eq!(
            res.container_kind,
            ContainerKind::Image,
            "{name} must classify as ContainerKind::Image"
        );
        assert_eq!(res.format, *expected_fmt, "wrong format for {name}");
        assert_eq!(
            res.format.is_layer_b_exotic(),
            *expected_layer_b,
            "wrong is_layer_b_exotic for {name}"
        );
        assert!(!res.extension_mismatch, "unexpected mismatch for {name}");
    }

    // 2. Negative checks: excluded sidecar/doc/font/pseudo/media formats must NOT classify as valid Image
    let excluded: &[(&str, &[u8])] = &[
        ("video.mp4", b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00isommp42"),
        ("audio.m4a", b"\x00\x00\x00\x18ftypM4A \x00\x00\x00\x00isommp42"),
        ("lyrics.lrc", b"[00:01.00]hello"),
        ("notes.txt", b"plain text"),
        ("doc.xps", b"PK\x03\x04"),
        ("script.msl", b"<image/>"),
        ("audio.mpc", b"MPCK"),
        ("print.pcl", b"\x1bE"),
        ("synth.vst", b"\x00\x00\x00\x00"),
        ("raw.rgb", b"\x00\x00\x00\x00"),
        ("raw.rgba", b"\x00\x00\x00\x00"),
        ("pseudo.png24", b""),
        ("pseudo.png32", b""),
    ];
    for (name, bytes) in excluded {
        let res = sniff_bytes(bytes, Some(Path::new(name)));
        assert!(
            res.container_kind != ContainerKind::Image || res.format == ImageFormat::Unknown,
            "{name} must NOT be classified as a known Image format, got {:?}",
            res
        );
    }

    // Type 1 fonts `.pfa`/`.pfb` graduated to ContainerKind::Font in Phase 8.
    let pfa = sniff_bytes(b"%!PS-AdobeFont-1.0\n", Some(Path::new("font.pfa")));
    assert_eq!(pfa.container_kind, ContainerKind::Font);
    assert_eq!(pfa.font_format, Some(viewer_core::FontFormat::Pfa));
    let pfb = sniff_bytes(
        &[0x80, 0x01, 0x06, 0x00, 0x00, 0x00, b'%', b'!', b'P', b'S'],
        Some(Path::new("font.pfb")),
    );
    assert_eq!(pfb.container_kind, ContainerKind::Font);
    assert_eq!(pfb.font_format, Some(viewer_core::FontFormat::Pfb));

    // 3. Universal sweep: ALL 16 excluded extensions MUST NOT classify as any of the 9 containers
    //    (xps/ps/eps -> Document Phase 4; lrc/srt/ass/txt/md/sol/mm -> DataCode Phase 5; pfa/pfb -> Font Phase 8).
    assert_eq!(viewer_core::EXCLUDED_MEDIA_EXTENSIONS.len(), 16);
    for &ext in viewer_core::EXCLUDED_MEDIA_EXTENSIONS {
        let fname = format!("blocked.{ext}");
        let payload: &[u8] = match ext {
            "mid" | "midi" => b"MThd\x00\x00\x00\x06",
            _ => b"not a media file\x00\x00",
        };
        let res = sniff_bytes(payload, Some(Path::new(&fname)));
        assert_eq!(
            res.format,
            ImageFormat::Unknown,
            "excluded .{ext} leaked as Image: {res:?}"
        );
        assert_eq!(
            res.video_format, None,
            "excluded .{ext} leaked as Video: {res:?}"
        );
        assert_eq!(
            res.audio_format, None,
            "excluded .{ext} leaked as Audio: {res:?}"
        );
        assert_eq!(
            res.document_format, None,
            "excluded .{ext} leaked as Document: {res:?}"
        );
        assert_eq!(
            res.data_code_format, None,
            "excluded .{ext} leaked as DataCode: {res:?}"
        );
        assert_eq!(
            res.font_format, None,
            "excluded .{ext} leaked as Font: {res:?}"
        );
        assert_eq!(
            res.photometric_format, None,
            "excluded .{ext} leaked as Photometric: {res:?}"
        );
    }

    // 4. Cross-container collision guards
    let ppm = sniff_bytes(b"P6\n1 1\n255\n\xFF\x00\x00", Some(Path::new("img.ppm")));
    assert_eq!((ppm.container_kind, ppm.format), (ContainerKind::Image, ImageFormat::Pnm));
    let mpc = sniff_bytes(b"MPCK\x00\x00\x00\x00", Some(Path::new("snd.mpc")));
    assert_eq!(
        (mpc.container_kind, mpc.audio_format),
        (ContainerKind::Audio, Some(viewer_core::AudioFormat::Mpc))
    );
    let iff = sniff_bytes(b"FORM\x00\x00\x00\x20ILBM", Some(Path::new("pic.iff")));
    assert_eq!((iff.container_kind, iff.format), (ContainerKind::Image, ImageFormat::Ilbm));
    let qoi = sniff_bytes(b"qoif\x00\x00\x00\x01\x00\x00\x00\x01\x04\x00", Some(Path::new("tex.qoi")));
    assert_eq!((qoi.container_kind, qoi.format), (ContainerKind::Image, ImageFormat::Qoi));
    let qoa = sniff_bytes(b"qoaf\x00\x00\x00\x10", Some(Path::new("sfx.qoa")));
    assert_eq!(
        (qoa.container_kind, qoa.audio_format),
        (ContainerKind::Audio, Some(viewer_core::AudioFormat::Qoa))
    );
    let heif_hevc_brand = sniff_bytes(
        b"\x00\x00\x00\x18ftyphevc\x00\x00\x00\x00mif1hevc",
        Some(Path::new("photo.heic")),
    );
    assert_eq!(
        (heif_hevc_brand.container_kind, heif_hevc_brand.format),
        (ContainerKind::Image, ImageFormat::Heic)
    );
    let raw_hevc = sniff_bytes(
        &[0x00, 0x00, 0x00, 0x01, 0x40, 0x01, 0x0C, 0x01],
        Some(Path::new("stream.hevc")),
    );
    assert_eq!(
        (raw_hevc.container_kind, raw_hevc.video_format),
        (ContainerKind::Video, Some(viewer_core::VideoFormat::RawBitstream))
    );
}

#[test]
fn test_build_magick_args_format_specific_flags() {
    let xcf = viewer_core::build_magick_args(Path::new("art.xcf"), ImageFormat::Xcf);
    assert!(xcf.contains(&"-layers".to_string()) && xcf.contains(&"merge".to_string()));
    assert!(xcf.contains(&"art.xcf".to_string()));

    let psb = viewer_core::build_magick_args(Path::new("big.psb"), ImageFormat::Psb);
    assert!(psb.contains(&"-layers".to_string()) && psb.contains(&"merge".to_string()));
    assert!(psb.contains(&"big.psb".to_string()));

    let dcm = viewer_core::build_magick_args(Path::new("scan.dcm"), ImageFormat::Dcm);
    assert!(dcm.contains(&"scan.dcm[0]".to_string()));
    assert!(dcm.contains(&"-auto-level".to_string()));

    let ptif = viewer_core::build_magick_args(Path::new("pyr.ptif"), ImageFormat::Tiff);
    assert!(ptif.contains(&"pyr.ptif[0]".to_string()));

    let mpo = viewer_core::build_magick_args(Path::new("stereo.mpo"), ImageFormat::Jpeg);
    assert!(mpo.contains(&"stereo.mpo[0]".to_string()));
}

#[test]
fn test_live_magick_roundtrip_psb_j2k_cin_ptif_heif_miff_xwd() {
    let Some(magick_exe) = viewer_core::discover_magick_path() else {
        return;
    };
    let dir = tempfile::tempdir().expect("tempdir");
    let src_png = dir.path().join("src.png");
    let png_bytes = make_rgba_png(16, 12, &[40, 180, 220, 255].repeat(16 * 12));
    std::fs::write(&src_png, &png_bytes).expect("write src png");

    let targets: &[(&str, &str, ImageFormat)] = &[
        ("out.psb", "psb", ImageFormat::Psb),
        ("out.j2k", "j2k", ImageFormat::Jp2),
        ("out.cin", "cin", ImageFormat::Cin),
        ("out.ptif", "ptif", ImageFormat::Tiff),
        ("out.heif", "heif", ImageFormat::Heic),
        ("out.miff", "miff", ImageFormat::Miff),
        ("out.xwd", "xwd", ImageFormat::Xwd),
    ];

    let opts = DecodeOptions {
        magick_path: Some(magick_exe.clone()),
        ..Default::default()
    };

    let mut decoded_ok = Vec::new();
    for (filename, magick_fmt, expected_fmt) in targets {
        let out_path = dir.path().join(filename);
        let gen = std::process::Command::new(&magick_exe)
            .arg(&src_png)
            .arg(format!("{magick_fmt}:{}", out_path.display()))
            .output()
            .expect("spawn magick to generate synthetic sample");
        if !gen.status.success() {
            println!(
                "SKIP_MAGICK_GEN {filename}: {}",
                String::from_utf8_lossy(&gen.stderr).trim()
            );
            continue;
        }
        let img = decode_file(&out_path, &opts)
            .unwrap_or_else(|e| panic!("failed to decode generated {filename}: {e}"));
        assert_eq!(img.format, *expected_fmt, "format mismatch for {filename}");
        assert!(img.width() > 0 && img.height() > 0, "zero dims for {filename}");
        decoded_ok.push(format!("{filename}({}x{})", img.width(), img.height()));
    }
    println!("MAGICK_ROUNDTRIP_OK={}", decoded_ok.join(", "));
    assert!(
        decoded_ok.len() >= 5,
        "expected >=5 generated Layer B formats to round-trip via magick.exe, got {decoded_ok:?}"
    );
}

#[test]
fn test_windows_winerror32_immediate_delete_after_decode_and_inspect() {
    let dir = tempfile::tempdir().expect("tempdir");
    let file_path = dir.path().join("ephemeral.png");
    let png_bytes = make_rgba_png(8, 8, &[100, 150, 200, 255].repeat(64));
    std::fs::write(&file_path, &png_bytes).expect("write");

    let _sniff = sniff_file(&file_path).expect("sniff");
    let img = decode_file(&file_path, &DecodeOptions::default()).expect("decode");
    let _meta = viewer_core::extract_metadata(&file_path, Some(&img)).expect("metadata");
    let cancel = std::sync::atomic::AtomicBool::new(false);
    let _hash = viewer_core::compute_sha256(&file_path, &cancel).expect("sha256");

    // Must succeed immediately on Windows without WinError 32 sharing violation
    std::fs::remove_file(&file_path)
        .expect("file handle must be closed immediately (WinError 32 safety)");
    assert!(!file_path.exists());
}
