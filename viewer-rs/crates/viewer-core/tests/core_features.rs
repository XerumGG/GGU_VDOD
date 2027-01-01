use std::path::PathBuf;
use std::sync::atomic::AtomicBool;
use std::sync::Arc;

use flate2::write::ZlibEncoder;
use flate2::Compression;
use image::{ExtendedColorType, ImageEncoder};
use viewer_core::{
    apply_transforms, compute_histogram, compute_sha256, decode_bytes, encode_jpeg, encode_png,
    encode_webp, extract_metadata, extract_palette, CropRect, DecodeOptions, DecodeScheduler,
    DecodedImage, DecodedImageCache, ImageFormat, PixelBuffer, Rotation, TabId, TabMeta,
    TransformState, ViewerError,
};

fn build_png_with_text_chunks(w: u32, h: u32, rgba: &[u8]) -> Vec<u8> {
    let mut base = Vec::new();
    image::codecs::png::PngEncoder::new(&mut base)
        .write_image(rgba, w, h, ExtendedColorType::Rgba8)
        .expect("encode base png");

    // Insert custom tEXt ("parameters"), iTXt ("prompt"), and zTXt ("workflow") chunks before IEND
    let iend_pos = base.len() - 12;
    let mut out = Vec::with_capacity(base.len() + 512);
    out.extend_from_slice(&base[..iend_pos]);

    let push_chunk = |dst: &mut Vec<u8>, chunk_type: &[u8; 4], data: &[u8]| {
        dst.extend_from_slice(&(data.len() as u32).to_be_bytes());
        dst.extend_from_slice(chunk_type);
        dst.extend_from_slice(data);
        // Simple placeholder CRC (our chunk scanner does not require CRC, and png::Decoder ignores ancillary CRCs if valid; compute real CRC32!)
        let crc = crc32_ieee(chunk_type, data);
        dst.extend_from_slice(&crc.to_be_bytes());
    };

    // tEXt: parameters
    let mut text_data = b"parameters\0a cyberpunk cat, 8k\nSteps: 20".to_vec();
    push_chunk(&mut out, b"tEXt", &text_data);
    text_data.clear();

    // iTXt: prompt (uncompressed UTF-8)
    let itxt_data = b"prompt\0\0\0\0\0{\"seed\":42,\"cfg\":7.5}";
    push_chunk(&mut out, b"iTXt", itxt_data);

    // zTXt: workflow (zlib compressed)
    let mut zenc = ZlibEncoder::new(Vec::new(), Compression::default());
    use std::io::Write as _;
    zenc.write_all(b"{\"nodes\":[1,2,3]}").unwrap();
    let compressed = zenc.finish().unwrap();
    let mut ztxt_data = b"workflow\0\0".to_vec();
    ztxt_data.extend_from_slice(&compressed);
    push_chunk(&mut out, b"zTXt", &ztxt_data);

    out.extend_from_slice(&base[iend_pos..]);
    out
}

fn crc32_ieee(chunk_type: &[u8; 4], data: &[u8]) -> u32 {
    let mut crc = 0xFFFF_FFFFu32;
    for &b in chunk_type.iter().chain(data.iter()) {
        crc ^= b as u32;
        for _ in 0..8 {
            if crc & 1 != 0 {
                crc = (crc >> 1) ^ 0xEDB8_8320;
            } else {
                crc >>= 1;
            }
        }
    }
    !crc
}

#[test]
fn test_1000_tabs_metadata_and_lru_eviction_under_budget() {
    // Verify TabMeta stays lightweight
    assert!(
        std::mem::size_of::<TabMeta>() <= 320,
        "TabMeta too large: {} bytes",
        std::mem::size_of::<TabMeta>()
    );

    let tabs: Vec<TabMeta> = (0..1000u64)
        .map(|i| {
            TabMeta::new(
                TabId(i),
                PathBuf::from(format!("C:/images/frame_{i:04}.png")),
                ImageFormat::Png,
            )
        })
        .collect();
    assert_eq!(tabs.len(), 1000);

    // Budget = 4096 bytes; each 32x8 RGBA8 image = 1024 bytes -> at most 4 cached at once
    let mut cache = DecodedImageCache::new(4096);
    cache.set_active_tab(Some(TabId(0)));

    for i in 0..20u64 {
        let buf = PixelBuffer::new_rgba8(32, 8, vec![i as u8; 32 * 8 * 4]);
        let img = Arc::new(DecodedImage::static_image(ImageFormat::Png, buf, 8, "sRGB"));
        cache.insert(TabId(i), img);
    }

    assert!(
        cache.total_bytes() <= 4096,
        "cache exceeded budget: {} > 4096",
        cache.total_bytes()
    );
    assert!(
        cache.contains(TabId(0)),
        "active tab must NOT be evicted during LRU cleanup"
    );
    assert!(
        cache.contains(TabId(19)),
        "most recently inserted tab should remain in cache"
    );
    assert!(
        !cache.contains(TabId(1)),
        "oldest inactive tab should have been evicted"
    );
}

#[test]
fn test_decode_scheduler_priority_and_cancellation() {
    let dir = tempfile::tempdir().expect("tempdir");
    let mut tabs = Vec::new();
    for i in 0..6u64 {
        let path = dir.path().join(format!("img_{i}.png"));
        let mut png = Vec::new();
        image::codecs::png::PngEncoder::new(&mut png)
            .write_image(&[i as u8 * 30, 50, 100, 255].repeat(4), 2, 2, ExtendedColorType::Rgba8)
            .unwrap();
        std::fs::write(&path, &png).unwrap();
        tabs.push(TabMeta::new(TabId(i), path, ImageFormat::Png));
    }

    let cache = DecodedImageCache::with_default_budget();
    let scheduler = DecodeScheduler::new();

    // Schedule around active index 2 -> should decode tabs 2 (active) and 3, 1, 4, 0 (prefetch ±2), NOT 5
    let req_id = scheduler.schedule_window(&tabs, 2, &cache, DecodeOptions::default());
    let mut received_ids = Vec::new();
    for _ in 0..5 {
        let ev = scheduler.recv_event().expect("decode event");
        if ev.request_id == req_id {
            assert!(ev.result.is_ok());
            received_ids.push((ev.tab_id, ev.is_prefetch));
        }
    }

    assert!(received_ids.iter().any(|&(id, pf)| id == TabId(2) && !pf));
    assert!(received_ids.iter().any(|&(id, pf)| id == TabId(1) && pf));
    assert!(received_ids.iter().any(|&(id, pf)| id == TabId(3) && pf));
    assert!(received_ids.iter().any(|&(id, pf)| id == TabId(0) && pf));
    assert!(received_ids.iter().any(|&(id, pf)| id == TabId(4) && pf));
    assert!(!received_ids.iter().any(|&(id, _)| id == TabId(5)));

    // Verify monotonic cancellation bumps request_id
    let next_id = scheduler.cancel_pending();
    assert!(next_id > req_id);
}

#[test]
fn test_histogram_palette_ai_prompts_and_cancellable_sha256() {
    // Build a 6x2 image containing 6 distinct solid colors (2 pixels each)
    let colors: [[u8; 4]; 6] = [
        [255, 0, 0, 255],
        [0, 255, 0, 255],
        [0, 0, 255, 255],
        [255, 255, 0, 255],
        [0, 255, 255, 255],
        [255, 0, 255, 255],
    ];
    let mut rgba = Vec::new();
    for c in &colors {
        rgba.extend_from_slice(c);
        rgba.extend_from_slice(c);
    }

    let buf = PixelBuffer::new_rgba8(6, 2, rgba.clone());
    let hist = compute_histogram(&buf);
    assert_eq!(hist.r.len(), 256);
    assert_eq!(hist.g.len(), 256);
    assert_eq!(hist.b.len(), 256);
    assert_eq!(hist.luma.len(), 256);
    assert_eq!(hist.pixel_count, 12);
    // 3 colors have R=255 (6 pixels), 3 colors have R=0 (6 pixels)
    assert_eq!(hist.r[255], 6);
    assert_eq!(hist.r[0], 6);

    let palette = extract_palette(&buf, 6);
    assert_eq!(palette.len(), 6);
    let total_ratio: f32 = palette.iter().map(|s| s.ratio).sum();
    assert!((total_ratio - 1.0).abs() < 1e-3);

    // PNG with tEXt/iTXt/zTXt AI generation prompt chunks
    let dir = tempfile::tempdir().expect("tempdir");
    let png_path = dir.path().join("ai_gen.png");
    let png_bytes = build_png_with_text_chunks(6, 2, &rgba);
    std::fs::write(&png_path, &png_bytes).unwrap();

    let dec = viewer_core::decode_file(&png_path, &DecodeOptions::default()).expect("decode ai png");
    let meta = extract_metadata(&png_path, Some(&dec)).expect("extract metadata");
    assert_eq!(meta.width, 6);
    assert_eq!(meta.height, 2);
    assert_eq!(meta.aspect_ratio_label, "3:1");
    assert_eq!(
        meta.ai_prompts.get("parameters").map(String::as_str),
        Some("a cyberpunk cat, 8k\nSteps: 20")
    );
    assert_eq!(
        meta.ai_prompts.get("prompt").map(String::as_str),
        Some("{\"seed\":42,\"cfg\":7.5}")
    );
    assert_eq!(
        meta.ai_prompts.get("workflow").map(String::as_str),
        Some("{\"nodes\":[1,2,3]}")
    );

    // Cancellable SHA-256
    let hash_file = dir.path().join("hello.bin");
    std::fs::write(&hash_file, b"hello").unwrap();
    let cancel_false = AtomicBool::new(false);
    let sha = compute_sha256(&hash_file, &cancel_false).expect("sha256");
    assert_eq!(
        sha,
        "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"
    );

    let cancel_true = AtomicBool::new(true);
    assert!(matches!(
        compute_sha256(&hash_file, &cancel_true),
        Err(ViewerError::Cancelled)
    ));
}

#[test]
fn test_nondestructive_transforms_and_encoders() {
    // 2x3 image with unique pixels (including one A=0 packed game-texture pixel!)
    let src = PixelBuffer::new_rgba8(
        2,
        3,
        vec![
            10, 20, 30, 0,   // (0,0) A=0!
            40, 50, 60, 255, // (1,0)
            70, 80, 90, 255, // (0,1)
            100, 110, 120, 255, // (1,1)
            130, 140, 150, 255, // (0,2)
            160, 170, 180, 255, // (1,2)
        ],
    );

    // Rotate 90 CW -> 3x2: (0,0) moves to (2,0)
    let mut tf = TransformState::default();
    tf.rotate_cw();
    let rot = apply_transforms(&src, &tf).expect("rotate 90 cw");
    assert_eq!((rot.width(), rot.height()), (3, 2));
    assert_eq!(rot.sample_pixel(2, 0).unwrap().rgba8, [10, 20, 30, 0]);
    assert_eq!(rot.sample_pixel(0, 0).unwrap().rgba8, [130, 140, 150, 255]);

    // Flip H + Crop 2x2 from (1,0)
    tf.toggle_flip_h();
    tf.set_crop(Some(CropRect {
        x: 1,
        y: 0,
        width: 2,
        height: 2,
    }));
    let cropped = apply_transforms(&src, &tf).expect("flip + crop");
    assert_eq!((cropped.width(), cropped.height()), (2, 2));
    // Source buffer must remain untouched (non-destructive!)
    assert_eq!((src.width(), src.height()), (2, 3));

    // Invalid out-of-bounds crop must error cleanly
    let bad_tf = TransformState {
        rotation: Rotation::Deg0,
        flip_h: false,
        flip_v: false,
        crop: Some(CropRect {
            x: 1,
            y: 1,
            width: 5,
            height: 5,
        }),
    };
    assert!(matches!(
        apply_transforms(&src, &bad_tf),
        Err(ViewerError::InvalidCrop(_))
    ));

    // In-memory PNG, JPEG, WebP encoders round-trip
    let png_bytes = encode_png(&src).expect("encode_png");
    let dec_png = decode_bytes(&png_bytes, None, &DecodeOptions::default()).expect("roundtrip png");
    assert_eq!(dec_png.sample_pixel(0, 0).unwrap().rgba8, [10, 20, 30, 0]);

    let jpg_bytes = encode_jpeg(&src, 92).expect("encode_jpeg");
    let dec_jpg = decode_bytes(&jpg_bytes, None, &DecodeOptions::default()).expect("roundtrip jpg");
    assert_eq!((dec_jpg.width(), dec_jpg.height()), (2, 3));

    let webp_bytes = encode_webp(&src).expect("encode_webp");
    let dec_webp =
        decode_bytes(&webp_bytes, None, &DecodeOptions::default()).expect("roundtrip webp");
    assert_eq!(dec_webp.sample_pixel(1, 0).unwrap().rgba8, [40, 50, 60, 255]);
}

#[test]
fn test_hdr_rgba32f_histogram_and_transforms() {
    let hdr = PixelBuffer::new_rgba32f(
        2,
        2,
        vec![
            0.0, 0.5, 1.0, 1.0,
            2.5, 0.0, 0.0, 1.0,
            0.0, 1.0, 0.0, 1.0,
            0.5, 0.5, 0.5, 1.0,
        ],
        vec!["RGBA".into()],
        "RGBA".into(),
    );

    let hist = compute_histogram(&hdr);
    assert_eq!(hist.pixel_count, 4);
    assert_eq!(hist.r[255], 1); // 2.5 clamped to 1.0 -> bin 255

    let mut tf = TransformState::default();
    tf.rotate_ccw();
    tf.toggle_flip_v();
    let out = apply_transforms(&hdr, &tf).expect("hdr transform");
    assert!(out.is_hdr());
    assert_eq!((out.width(), out.height()), (2, 2));
}

#[test]
fn test_palette_deduplication_min_rgb_distance() {
    let rgb_dist_sq = |a: [u8; 3], b: [u8; 3]| -> i32 {
        let dr = a[0] as i32 - b[0] as i32;
        let dg = a[1] as i32 - b[1] as i32;
        let db = a[2] as i32 - b[2] as i32;
        dr * dr + dg * dg + db * db
    };

    // 1. Multi-color image (8 distinct colors + slight jitter) -> up to 6 swatches, all pairs >= 24.0 apart
    let base_colors: [[u8; 3]; 8] = [
        [240, 20, 30],
        [20, 220, 40],
        [30, 50, 235],
        [245, 220, 15],
        [20, 225, 230],
        [210, 30, 210],
        [240, 130, 20],
        [120, 120, 120],
    ];
    let mut multi_rgba = Vec::with_capacity(16 * 16 * 4);
    for idx in 0..(16 * 16) {
        let c = base_colors[idx % base_colors.len()];
        let jitter = (idx % 5) as u8;
        multi_rgba.extend_from_slice(&[
            c[0].saturating_sub(jitter),
            c[1].saturating_add(jitter),
            c[2],
            255,
        ]);
    }
    let multi_buf = PixelBuffer::new_rgba8(16, 16, multi_rgba);
    let multi_palette = extract_palette(&multi_buf, 6);
    assert!(!multi_palette.is_empty() && multi_palette.len() <= 6);
    for i in 0..multi_palette.len() {
        for j in (i + 1)..multi_palette.len() {
            let d2 = rgb_dist_sq(multi_palette[i].rgb, multi_palette[j].rgb);
            assert!(
                d2 >= 24 * 24,
                "swatches {:?} and {:?} are too close (dist_sq={d2} < 576)",
                multi_palette[i],
                multi_palette[j]
            );
        }
    }

    // 2. Mostly near-black ((0,0,0), (5,5,5), (10,8,9)) and near-white ((255,255,255), (250,248,252))
    // Duplicates within RGB distance < 24 must collapse to just 2 distinct swatches!
    let mut bw_rgba = Vec::with_capacity(20 * 20 * 4);
    let near_blacks = [[0u8, 0, 0], [5, 5, 5], [10, 8, 9]];
    let near_whites = [[255u8, 255, 255], [250, 248, 252]];
    for i in 0..(20 * 20) {
        let c = if i % 4 == 0 {
            near_whites[i % near_whites.len()]
        } else {
            near_blacks[i % near_blacks.len()]
        };
        bw_rgba.extend_from_slice(&[c[0], c[1], c[2], 255]);
    }
    let bw_buf = PixelBuffer::new_rgba8(20, 20, bw_rgba);
    let bw_palette = extract_palette(&bw_buf, 6);
    assert_eq!(
        bw_palette.len(),
        2,
        "expected near-black and near-white duplicates to collapse to 2 swatches, got {bw_palette:?}"
    );
    assert!(
        rgb_dist_sq(bw_palette[0].rgb, bw_palette[1].rgb) >= 24 * 24,
        "returned swatches must be >= 24 RGB units apart"
    );
    let sum_ratio: f32 = bw_palette.iter().map(|s| s.ratio).sum();
    assert!((sum_ratio - 1.0).abs() < 1e-3);
}
