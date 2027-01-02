use std::collections::HashSet;
use std::fs;
use std::io::{Cursor, Write};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::AtomicBool;
use std::sync::Arc;
use std::time::{Duration, Instant};

use base64::Engine as _;
use flate2::write::GzEncoder;
use flate2::Compression;
use viewer_core::{
    cleanup_peek_cache, cleanup_stale_peek_sessions, compute_archive_sha256_cancellable,
    discover_sevenz_path, discover_sevenz_path_in, extract_archive_auto, extract_native,
    extract_sevenz, is_unix_special_mode, list_archive_auto, list_native, list_sevenz,
    peek_member_auto, peek_native_entry, peek_sevenz_entry, release_peek_lease,
    resolve_archive_companion_path, sanitize_archive_rel_path, stream_to_staged_file,
    validate_split_volumes, ArchiveEvent, ArchiveFormat, ArchiveIndex, ArchiveLimits, ArchiveOp,
    ArchiveScheduler, ArchiveSortKey, ArchiveTabState, AudioFormat, ContainerKind, DataCodeFormat,
    DecodeOptions, DecodeScheduler, DecodedImageCache, DestinationCollisionGuard, DocumentFormat,
    FontFormat, ImageFormat, Model3DFormat, PeekCache, PeekKey, PhotometricFormat, RawArchiveEntry,
    SourceFingerprint, TabId, TabMeta, VideoFormat, ViewerError, ALL_ARCHIVE_EXTENSIONS,
    ALL_AUDIO_EXTENSIONS, ALL_DATA_CODE_EXTENSIONS, ALL_DOCUMENT_EXTENSIONS, ALL_FONT_EXTENSIONS,
    ALL_MODEL3D_EXTENSIONS, ALL_PHOTOMETRIC_EXTENSIONS, ALL_VIDEO_EXTENSIONS,
    EXCLUDED_MEDIA_EXTENSIONS,
};

const SEVENZ_SYSTEM_PATH: &str = r"C:\Program Files\7-Zip\7z.exe";

fn system_sevenz() -> Option<PathBuf> {
    let p = Path::new(SEVENZ_SYSTEM_PATH);
    if p.is_file() {
        Some(p.to_path_buf())
    } else {
        discover_sevenz_path(None)
    }
}

fn run_7z(bin: &Path, args: &[&str]) -> std::process::Output {
    #[allow(unused_mut)]
    let mut cmd = Command::new(bin);
    cmd.args(args);
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x0800_0000);
    }
    cmd.output()
        .unwrap_or_else(|e| panic!("failed to run {}: {e}", bin.display()))
}

fn make_zip(entries: &[(&str, &[u8])]) -> Vec<u8> {
    let mut buf = Cursor::new(Vec::new());
    {
        let mut zw = zip::ZipWriter::new(&mut buf);
        let opts = zip::write::SimpleFileOptions::default()
            .compression_method(zip::CompressionMethod::Deflated);
        for (name, data) in entries {
            zw.start_file(*name, opts).expect("start_file");
            zw.write_all(data).expect("write_all");
        }
        zw.finish().expect("finish zip");
    }
    buf.into_inner()
}

fn make_zip_stored(entries: &[(&str, &[u8])]) -> Vec<u8> {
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

fn make_zip_aes256(entries: &[(&str, &[u8])], password: &str) -> Vec<u8> {
    let mut buf = Cursor::new(Vec::new());
    {
        let mut zw = zip::ZipWriter::new(&mut buf);
        let opts = zip::write::SimpleFileOptions::default()
            .compression_method(zip::CompressionMethod::Deflated)
            .with_aes_encryption(zip::AesMode::Aes256, password);
        for (name, data) in entries {
            zw.start_file(*name, opts).expect("start_file");
            zw.write_all(data).expect("write_all");
        }
        zw.finish().expect("finish encrypted zip");
    }
    buf.into_inner()
}

fn make_tar_bytes(entries: &[(&str, &[u8])]) -> Vec<u8> {
    let mut buf = Vec::new();
    {
        let mut tb = tar::Builder::new(&mut buf);
        for (name, data) in entries {
            let mut hdr = tar::Header::new_gnu();
            hdr.set_size(data.len() as u64);
            hdr.set_mode(0o644);
            hdr.set_mtime(1_700_000_000);
            hdr.set_cksum();
            tb.append_data(&mut hdr, *name, *data).expect("append tar");
        }
        tb.finish().expect("finish tar");
    }
    buf
}

fn make_gzip_bytes(data: &[u8]) -> Vec<u8> {
    let mut enc = GzEncoder::new(Vec::new(), Compression::fast());
    enc.write_all(data).expect("gz write");
    enc.finish().expect("gz finish")
}

/// Build a valid single-frame Zstandard payload using a raw uncompressed block (RFC 8878).
fn make_zstd_raw_frame(data: &[u8]) -> Vec<u8> {
    assert!(data.len() < 128 * 1024, "single raw block helper limit");
    let mut out = Vec::with_capacity(data.len() + 16);
    out.extend_from_slice(&0xFD2F_B528u32.to_le_bytes());
    // Frame_Header_Descriptor: Single_Segment_Flag = 1 (bit 5), FCS_Field_Size = 01 (2 bytes) -> 0x60
    // Or simpler: Single_Segment=1, FCS=2 bytes for len<=65535, else 4 bytes.
    if data.len() <= 0xFFFF {
        out.push(0x60);
        out.extend_from_slice(&(data.len() as u16).to_le_bytes());
    } else {
        out.push(0xA0);
        out.extend_from_slice(&(data.len() as u32).to_le_bytes());
    }
    // Block_Header: Last_Block=1 (bit 0), Block_Type=00 (Raw), Block_Size = data.len() << 3
    let bh = ((data.len() as u32) << 3) | 1;
    out.extend_from_slice(&bh.to_le_bytes()[..3]);
    out.extend_from_slice(data);
    out
}

fn make_lzma_alone_bytes(data: &[u8]) -> Vec<u8> {
    let mut out = Vec::new();
    lzma_rs::lzma_compress(&mut Cursor::new(data), &mut out).expect("lzma compress");
    out
}

fn make_xz_bytes(data: &[u8]) -> Vec<u8> {
    let mut out = Vec::new();
    lzma_rs::xz_compress(&mut Cursor::new(data), &mut out).expect("xz compress");
    out
}

fn make_ar_bytes(entries: &[(&str, &[u8])]) -> Vec<u8> {
    let mut out = b"!<arch>\n".to_vec();
    for (name, data) in entries {
        let field_name = format!("{name}/");
        let hdr = format!(
            "{field_name:<16}{:<12}{:<6}{:<6}{:<8}{:<10}`\n",
            1_700_000_000u64,
            1000,
            1000,
            "100644",
            data.len()
        );
        assert_eq!(hdr.len(), 60);
        out.extend_from_slice(hdr.as_bytes());
        out.extend_from_slice(data);
        if data.len() % 2 == 1 {
            out.push(b'\n');
        }
    }
    out
}

fn make_cpio_newc_bytes(entries: &[(&str, &[u8], u32)]) -> Vec<u8> {
    let mut out = Vec::new();
    let mut ino = 1u32;
    let push_entry = |out: &mut Vec<u8>, name: &str, data: &[u8], mode: u32, ino: u32| {
        let name_bytes = name.as_bytes();
        let namesize = name_bytes.len() + 1;
        let hdr = format!(
            "070701{:08X}{:08X}{:08X}{:08X}{:08X}{:08X}{:08X}{:08X}{:08X}{:08X}{:08X}{:08X}{:08X}",
            ino,
            mode,
            0u32,
            0u32,
            1u32,
            1_700_000_000u32,
            data.len() as u32,
            0u32,
            0u32,
            0u32,
            0u32,
            namesize as u32,
            0u32
        );
        assert_eq!(hdr.len(), 110);
        out.extend_from_slice(hdr.as_bytes());
        out.extend_from_slice(name_bytes);
        out.push(0);
        while out.len() % 4 != 0 {
            out.push(0);
        }
        out.extend_from_slice(data);
        while out.len() % 4 != 0 {
            out.push(0);
        }
    };

    for (name, data, mode) in entries {
        push_entry(&mut out, name, data, *mode, ino);
        ino += 1;
    }
    push_entry(&mut out, "TRAILER!!!", &[], 0, 0);
    out
}

fn make_wad_bytes(magic: &[u8; 4], lumps: &[(&str, &[u8])]) -> Vec<u8> {
    let mut payload = Vec::new();
    let mut dir = Vec::new();
    for (name, data) in lumps {
        let pos = 12 + payload.len() as i32;
        let sz = data.len() as i32;
        payload.extend_from_slice(data);
        dir.extend_from_slice(&pos.to_le_bytes());
        dir.extend_from_slice(&sz.to_le_bytes());
        let mut nm = [0u8; 8];
        let nb = name.as_bytes();
        let copy_len = nb.len().min(8);
        nm[..copy_len].copy_from_slice(&nb[..copy_len]);
        dir.extend_from_slice(&nm);
    }
    let info_ofs = (12 + payload.len()) as i32;
    let mut out = Vec::with_capacity(12 + payload.len() + dir.len());
    out.extend_from_slice(magic);
    out.extend_from_slice(&(lumps.len() as i32).to_le_bytes());
    out.extend_from_slice(&info_ofs.to_le_bytes());
    out.extend_from_slice(&payload);
    out.extend_from_slice(&dir);
    out
}

fn make_ihex_bytes(addr: u16, data: &[u8]) -> Vec<u8> {
    let mut s = String::new();
    let mut offset = 0usize;
    while offset < data.len() {
        let chunk = &data[offset..(offset + 16).min(data.len())];
        let rec_addr = addr.wrapping_add(offset as u16);
        let mut rec = Vec::with_capacity(chunk.len() + 4);
        rec.push(chunk.len() as u8);
        rec.push((rec_addr >> 8) as u8);
        rec.push((rec_addr & 0xFF) as u8);
        rec.push(0x00);
        rec.extend_from_slice(chunk);
        let sum = rec.iter().fold(0u8, |a, &b| a.wrapping_add(b));
        let cksum = (!sum).wrapping_add(1);
        s.push(':');
        for b in rec {
            s.push_str(&format!("{b:02X}"));
        }
        s.push_str(&format!("{cksum:02X}\r\n"));
        offset += chunk.len();
    }
    s.push_str(":00000001FF\r\n");
    s.into_bytes()
}

/// Build a minimal valid ISO-9660 image with PVD (`CD001` at 32769), Volume Descriptor Set
/// Terminator, root directory, and one file (`HELLO.TXT;1`) readable by `7z.exe`.
fn make_minimal_iso9660(file_content: &[u8]) -> Vec<u8> {
    const SEC: usize = 2048;
    let total_sectors = 20usize;
    let mut img = vec![0u8; total_sectors * SEC];

    let put_both_u16 = |buf: &mut [u8], off: usize, v: u16| {
        buf[off..off + 2].copy_from_slice(&v.to_le_bytes());
        buf[off + 2..off + 4].copy_from_slice(&v.to_be_bytes());
    };
    let put_both_u32 = |buf: &mut [u8], off: usize, v: u32| {
        buf[off..off + 4].copy_from_slice(&v.to_le_bytes());
        buf[off + 4..off + 8].copy_from_slice(&v.to_be_bytes());
    };
    let put_dir_rec = |buf: &mut [u8], off: usize, lba: u32, size: u32, flags: u8, name: &[u8]| -> usize {
        let mut len = 33 + name.len();
        if len % 2 == 1 {
            len += 1;
        }
        buf[off] = len as u8;
        buf[off + 1] = 0; // ext attr len
        put_both_u32(buf, off + 2, lba);
        put_both_u32(buf, off + 10, size);
        // Recording date (2026-01-01 00:00:00 UTC)
        buf[off + 18] = 126;
        buf[off + 19] = 1;
        buf[off + 20] = 1;
        buf[off + 21] = 0;
        buf[off + 22] = 0;
        buf[off + 23] = 0;
        buf[off + 24] = 0;
        buf[off + 25] = flags;
        buf[off + 26] = 0;
        buf[off + 27] = 0;
        put_both_u16(buf, off + 28, 1); // vol seq num
        buf[off + 32] = name.len() as u8;
        buf[off + 33..off + 33 + name.len()].copy_from_slice(name);
        len
    };

    // Sector 16: Primary Volume Descriptor (offset 32768)
    let pvd = 16 * SEC;
    img[pvd] = 1; // Primary Volume Descriptor
    img[pvd + 1..pvd + 6].copy_from_slice(b"CD001");
    img[pvd + 6] = 1; // Version
    img[pvd + 8..pvd + 40].fill(b' '); // System ID
    img[pvd + 40..pvd + 72].fill(b' ');
    img[pvd + 40..pvd + 48].copy_from_slice(b"GGU_TEST");
    put_both_u32(&mut img, pvd + 80, total_sectors as u32);
    put_both_u16(&mut img, pvd + 120, 1); // Vol set size
    put_both_u16(&mut img, pvd + 124, 1); // Vol seq num
    put_both_u16(&mut img, pvd + 128, SEC as u16); // Logical block size
    put_both_u32(&mut img, pvd + 132, 0); // Path table size
    // Root directory record at PVD + 156 (34 bytes)
    put_dir_rec(&mut img, pvd + 156, 18, SEC as u32, 0x02, &[0x00]);
    img[pvd + 881] = 1; // File structure version

    // Sector 17: Volume Descriptor Set Terminator
    let term = 17 * SEC;
    img[term] = 255;
    img[term + 1..term + 6].copy_from_slice(b"CD001");
    img[term + 6] = 1;

    // Sector 18: Root Directory entries (., .., HELLO.TXT;1)
    let mut cur = 18 * SEC;
    cur += put_dir_rec(&mut img, cur, 18, SEC as u32, 0x02, &[0x00]);
    cur += put_dir_rec(&mut img, cur, 18, SEC as u32, 0x02, &[0x01]);
    put_dir_rec(
        &mut img,
        cur,
        19,
        file_content.len() as u32,
        0x00,
        b"HELLO.TXT;1",
    );

    // Sector 19: File payload
    let foff = 19 * SEC;
    let copy_len = file_content.len().min(SEC);
    img[foff..foff + copy_len].copy_from_slice(&file_content[..copy_len]);
    img
}

fn verify_roundtrip(
    archive_path: &Path,
    format: ArchiveFormat,
    expected_entries: &[(&str, &[u8])],
    password: Option<&str>,
    dest_dir: &Path,
) {
    let cancel = AtomicBool::new(false);
    let (index, fp) = list_native(archive_path, format, password, &cancel)
        .unwrap_or_else(|e| panic!("list_native failed for {format:?} ({}): {e}", archive_path.display()));
    assert!(
        index.stats().file_count >= expected_entries.len(),
        "file_count mismatch for {format:?}: got {}, expected >= {}",
        index.stats().file_count,
        expected_entries.len()
    );

    let tag = format!(
        "{format:?}_{}",
        archive_path
            .file_name()
            .and_then(|s| s.to_str())
            .unwrap_or("archive")
            .replace('.', "_")
    );
    // Peek every expected entry and confirm exact byte equality.
    let peek_dir = dest_dir.join(format!("peek_{tag}"));
    fs::create_dir_all(&peek_dir).unwrap();
    for (rel_path, want) in expected_entries {
        let id = index
            .find_entry_by_path(rel_path)
            .unwrap_or_else(|| panic!("missing entry '{rel_path}' in {format:?}"));
        let ordinal = index.ordinal_of(id);
        let peek_out = peek_dir.join(format!("ord_{ordinal}.bin"));
        let n = peek_native_entry(
            archive_path,
            format,
            &fp,
            ordinal,
            password,
            &peek_out,
            ArchiveLimits::default(),
            &cancel,
        )
        .unwrap_or_else(|e| panic!("peek failed for {format:?} '{rel_path}': {e}"));
        assert_eq!(n, want.len() as u64, "peek size mismatch for {format:?} '{rel_path}'");
        let got = fs::read(&peek_out).expect("read peek file");
        assert_eq!(got, *want, "peek bytes mismatch for {format:?} '{rel_path}'");
    }

    // Selective extraction (first entry only when multiple exist).
    if expected_entries.len() >= 2 {
        let (sel_path, sel_want) = expected_entries[0];
        let sel_id = index.find_entry_by_path(sel_path).unwrap();
        let mut sel = HashSet::new();
        sel.insert(index.ordinal_of(sel_id));
        let sel_dest = dest_dir.join(format!("sel_{tag}"));
        let (done, skipped, failed) = extract_native(
            archive_path,
            format,
            &fp,
            &sel_dest,
            Some(&sel),
            password,
            ArchiveLimits::default(),
            &cancel,
            &|_, _| {},
        )
        .unwrap_or_else(|e| panic!("selective extract failed for {format:?}: {e}"));
        assert_eq!((done, skipped, failed), (1, 0, 0), "selective extract counts for {format:?}");
        assert_eq!(fs::read(sel_dest.join(sel_path)).unwrap(), *sel_want);
        let (_, other_path) = (0, expected_entries[1].0);
        assert!(!sel_dest.join(other_path).exists(), "non-selected entry leaked in {format:?}");
    }

    // Full extraction round-trip.
    let full_dest = dest_dir.join(format!("full_{tag}"));
    let (done, _skipped, failed) = extract_native(
        archive_path,
        format,
        &fp,
        &full_dest,
        None,
        password,
        ArchiveLimits::default(),
        &cancel,
        &|_, _| {},
    )
    .unwrap_or_else(|e| panic!("full extract failed for {format:?}: {e}"));
    assert!(done >= expected_entries.len(), "full extract done mismatch for {format:?}");
    assert_eq!(failed, 0, "full extract had failures for {format:?}");
    for (rel_path, want) in expected_entries {
        assert_eq!(
            fs::read(full_dest.join(rel_path)).unwrap(),
            *want,
            "full extract mismatch for {format:?} '{rel_path}'"
        );
    }
}

#[test]
fn layer_a_all_24_native_formats_roundtrip() {
    let dir = tempfile::tempdir().expect("tempdir");
    let dest = dir.path().join("out");
    let payload_a = b"Hello GGU Archive Engine! \xC3\xA9\xE2\x9C\x93";
    let payload_b = b"Second member payload 0123456789 repeated repeated repeated";
    let two: &[(&str, &[u8])] = &[("dir/alpha.txt", payload_a), ("beta.bin", payload_b)];

    // 1. ZIP & all 5 ZIP aliases (sb3, jar, apk, gmd2, brarchive)
    let zip_bytes = make_zip(two);
    for (ext, fmt) in [
        ("zip", ArchiveFormat::Zip),
        ("sb3", ArchiveFormat::Sb3),
        ("jar", ArchiveFormat::Jar),
        ("apk", ArchiveFormat::Apk),
        ("gmd2", ArchiveFormat::Gmd2),
        ("brarchive", ArchiveFormat::BrArchive),
    ] {
        let p = dir.path().join(format!("sample.{ext}"));
        fs::write(&p, &zip_bytes).unwrap();
        assert_eq!(
            viewer_core::sniff_file(&p).unwrap().archive_format,
            Some(fmt),
            "sniff mismatch .{ext}"
        );
        verify_roundtrip(&p, fmt, two, None, &dest);
    }

    // 2. Duplicate path ordinal preservation inside ZIP
    // (`zip::ZipWriter` rejects duplicate names at write time, so build distinct equal-length names
    // and patch both Local File Header + Central Directory Header to identical `dupX.txt`.)
    let mut dup_zip = make_zip_stored(&[("dup1.txt", b"FIRST"), ("dup2.txt", b"SECOND")]);
    for needle in [b"dup1.txt", b"dup2.txt"] {
        let mut pos = 0;
        while let Some(rel) = dup_zip[pos..].windows(needle.len()).position(|w| w == needle) {
            dup_zip[pos + rel..pos + rel + needle.len()].copy_from_slice(b"dupX.txt");
            pos += rel + needle.len();
        }
    }
    let dup_path = dir.path().join("dups.zip");
    fs::write(&dup_path, &dup_zip).unwrap();
    let cancel = AtomicBool::new(false);
    let (dup_idx, dup_fp) = list_native(&dup_path, ArchiveFormat::Zip, None, &cancel).unwrap();
    assert_eq!(dup_idx.stats().file_count, 2);
    let mut seen_payloads = Vec::new();
    for id in 0..dup_idx.len() as u32 {
        if dup_idx.path_of(id) == "dupX.txt" {
            let ord = dup_idx.ordinal_of(id);
            let out = dest.join(format!("dup_{ord}.txt"));
            peek_native_entry(
                &dup_path,
                ArchiveFormat::Zip,
                &dup_fp,
                ord,
                None,
                &out,
                ArchiveLimits::default(),
                &cancel,
            )
            .unwrap();
            seen_payloads.push(fs::read(out).unwrap());
        }
    }
    assert_eq!(seen_payloads, vec![b"FIRST".to_vec(), b"SECOND".to_vec()]);

    // 3. TAR & CBT
    let tar_bytes = make_tar_bytes(two);
    for (ext, fmt) in [("tar", ArchiveFormat::Tar), ("cbt", ArchiveFormat::Cbt)] {
        let p = dir.path().join(format!("sample.{ext}"));
        fs::write(&p, &tar_bytes).unwrap();
        assert_eq!(viewer_core::sniff_file(&p).unwrap().archive_format, Some(fmt));
        verify_roundtrip(&p, fmt, two, None, &dest);
    }

    // 4. TAR.GZ / TGZ
    let tgz_bytes = make_gzip_bytes(&tar_bytes);
    for ext in ["tar.gz", "tgz"] {
        let p = dir.path().join(format!("sample.{ext}"));
        fs::write(&p, &tgz_bytes).unwrap();
        assert_eq!(
            viewer_core::sniff_file(&p).unwrap().archive_format,
            Some(ArchiveFormat::TarGz)
        );
        verify_roundtrip(&p, ArchiveFormat::TarGz, two, None, &dest);
    }

    // 5. TAR.XZ / TXZ & XZ
    let txz_bytes = make_xz_bytes(&tar_bytes);
    for ext in ["tar.xz", "txz"] {
        let p = dir.path().join(format!("sample.{ext}"));
        fs::write(&p, &txz_bytes).unwrap();
        assert_eq!(
            viewer_core::sniff_file(&p).unwrap().archive_format,
            Some(ArchiveFormat::TarXz)
        );
        verify_roundtrip(&p, ArchiveFormat::TarXz, two, None, &dest);
    }
    let xz_path = dir.path().join("single.txt.xz");
    fs::write(&xz_path, make_xz_bytes(payload_a)).unwrap();
    assert_eq!(viewer_core::sniff_file(&xz_path).unwrap().archive_format, Some(ArchiveFormat::Xz));
    verify_roundtrip(&xz_path, ArchiveFormat::Xz, &[("single.txt", payload_a)], None, &dest);

    // 6. TAR.ZST / TZST & ZST
    let tzst_bytes = make_zstd_raw_frame(&tar_bytes);
    for ext in ["tar.zst", "tzst"] {
        let p = dir.path().join(format!("sample.{ext}"));
        fs::write(&p, &tzst_bytes).unwrap();
        assert_eq!(
            viewer_core::sniff_file(&p).unwrap().archive_format,
            Some(ArchiveFormat::TarZst)
        );
        verify_roundtrip(&p, ArchiveFormat::TarZst, two, None, &dest);
    }
    let zst_path = dir.path().join("single.txt.zst");
    fs::write(&zst_path, make_zstd_raw_frame(payload_a)).unwrap();
    assert_eq!(viewer_core::sniff_file(&zst_path).unwrap().archive_format, Some(ArchiveFormat::Zst));
    verify_roundtrip(&zst_path, ArchiveFormat::Zst, &[("single.txt", payload_a)], None, &dest);

    // 7. Single-stream GZ & LZMA
    let gz_path = dir.path().join("note.txt.gz");
    fs::write(&gz_path, make_gzip_bytes(payload_a)).unwrap();
    assert_eq!(viewer_core::sniff_file(&gz_path).unwrap().archive_format, Some(ArchiveFormat::Gz));
    verify_roundtrip(&gz_path, ArchiveFormat::Gz, &[("note.txt", payload_a)], None, &dest);

    let lzma_path = dir.path().join("blob.bin.lzma");
    fs::write(&lzma_path, make_lzma_alone_bytes(payload_b)).unwrap();
    assert_eq!(
        viewer_core::sniff_file(&lzma_path).unwrap().archive_format,
        Some(ArchiveFormat::Lzma)
    );
    verify_roundtrip(&lzma_path, ArchiveFormat::Lzma, &[("blob.bin", payload_b)], None, &dest);

    // 8. TAR.BZ2 / TBZ2, BZ2, 7Z, CB7 (created via 7z.exe when available; also test repo sample.bz2!)
    let repo_bz2 = Path::new(r"D:\GGU_VDOD\scripts\qa_output\converter\bootstrapped_fixtures\08_Archive\sample.bz2");
    if repo_bz2.is_file() {
        assert_eq!(
            viewer_core::sniff_file(repo_bz2).unwrap().archive_format,
            Some(ArchiveFormat::Bz2)
        );
        let (b_idx, b_fp) = list_native(repo_bz2, ArchiveFormat::Bz2, None, &cancel).unwrap();
        assert_eq!(b_idx.stats().file_count, 1);
        let out_b = dest.join("repo_bz2.out");
        let n = peek_native_entry(
            repo_bz2,
            ArchiveFormat::Bz2,
            &b_fp,
            0,
            None,
            &out_b,
            ArchiveLimits::default(),
            &cancel,
        )
        .unwrap();
        assert!(n > 0);
    }

    if let Some(sz) = system_sevenz() {
        // Synthetic single .bz2
        let src_txt = dir.path().join("hello.txt");
        fs::write(&src_txt, payload_a).unwrap();
        let bz2_path = dir.path().join("hello.txt.bz2");
        let o = run_7z(&sz, &["a", "-tbzip2", bz2_path.to_str().unwrap(), src_txt.to_str().unwrap()]);
        assert!(o.status.success(), "7z bz2 create failed: {}", String::from_utf8_lossy(&o.stderr));
        verify_roundtrip(&bz2_path, ArchiveFormat::Bz2, &[("hello.txt", payload_a)], None, &dest);

        // Synthetic .tar.bz2 / .tbz2
        let tar_src = dir.path().join("src.tar");
        fs::write(&tar_src, &tar_bytes).unwrap();
        let tbz2_path = dir.path().join("bundle.tar.bz2");
        let o = run_7z(&sz, &["a", "-tbzip2", tbz2_path.to_str().unwrap(), tar_src.to_str().unwrap()]);
        assert!(o.status.success(), "7z tar.bz2 create failed");
        assert_eq!(
            viewer_core::sniff_file(&tbz2_path).unwrap().archive_format,
            Some(ArchiveFormat::TarBz2)
        );
        verify_roundtrip(&tbz2_path, ArchiveFormat::TarBz2, two, None, &dest);

        let tbz2_alias = dir.path().join("bundle.tbz2");
        fs::copy(&tbz2_path, &tbz2_alias).unwrap();
        assert_eq!(
            viewer_core::sniff_file(&tbz2_alias).unwrap().archive_format,
            Some(ArchiveFormat::TarBz2)
        );
        verify_roundtrip(&tbz2_alias, ArchiveFormat::TarBz2, two, None, &dest);

        // Synthetic .7z & .cb7 (solid LZMA2 native via sevenz-rust2!)
        let tree_dir = dir.path().join("sz_in");
        fs::create_dir_all(tree_dir.join("dir")).unwrap();
        fs::write(tree_dir.join("dir/alpha.txt"), payload_a).unwrap();
        fs::write(tree_dir.join("beta.bin"), payload_b).unwrap();
        let sz_path = dir.path().join("solid.7z");
        let o = run_7z(
            &sz,
            &[
                "a",
                "-t7z",
                "-ms=on",
                sz_path.to_str().unwrap(),
                &format!("{}\\*", tree_dir.display()),
            ],
        );
        assert!(o.status.success(), "7z create failed: {}", String::from_utf8_lossy(&o.stderr));
        assert_eq!(
            viewer_core::sniff_file(&sz_path).unwrap().archive_format,
            Some(ArchiveFormat::SevenZ)
        );
        verify_roundtrip(&sz_path, ArchiveFormat::SevenZ, two, None, &dest);

        let cb7_path = dir.path().join("comic.cb7");
        fs::copy(&sz_path, &cb7_path).unwrap();
        assert_eq!(
            viewer_core::sniff_file(&cb7_path).unwrap().archive_format,
            Some(ArchiveFormat::Cb7)
        );
        verify_roundtrip(&cb7_path, ArchiveFormat::Cb7, two, None, &dest);
    }

    // 9. Pure-Rust AR
    let ar_entries: &[(&str, &[u8])] = &[("first.txt", payload_a), ("odd.bin", b"12345")];
    let ar_path = dir.path().join("libfoo.ar");
    fs::write(&ar_path, make_ar_bytes(ar_entries)).unwrap();
    assert_eq!(viewer_core::sniff_file(&ar_path).unwrap().archive_format, Some(ArchiveFormat::Ar));
    verify_roundtrip(&ar_path, ArchiveFormat::Ar, ar_entries, None, &dest);

    // 10. Pure-Rust CPIO (070701)
    let cpio_path = dir.path().join("initrd.cpio");
    let cpio_bytes = make_cpio_newc_bytes(&[
        ("dir/alpha.txt", payload_a, 0o100644),
        ("beta.bin", payload_b, 0o100644),
        ("evil_link", b"/etc/passwd", 0o120777),
    ]);
    fs::write(&cpio_path, &cpio_bytes).unwrap();
    assert_eq!(
        viewer_core::sniff_file(&cpio_path).unwrap().archive_format,
        Some(ArchiveFormat::Cpio)
    );
    verify_roundtrip(&cpio_path, ArchiveFormat::Cpio, two, None, &dest);
    assert!(!dest.join("full_Cpio_initrd_cpio").join("evil_link").exists(), "CPIO symlink must be skipped");

    // 11. Pure-Rust Doom WAD (IWAD & PWAD)
    let wad_lumps: &[(&str, &[u8])] = &[("PALETTE", b"RGBPAL01"), ("MAP01", payload_a)];
    let wad_path = dir.path().join("test.wad");
    fs::write(&wad_path, make_wad_bytes(b"IWAD", wad_lumps)).unwrap();
    assert_eq!(viewer_core::sniff_file(&wad_path).unwrap().archive_format, Some(ArchiveFormat::Wad));
    verify_roundtrip(&wad_path, ArchiveFormat::Wad, wad_lumps, None, &dest);
    let pwad_sniff = viewer_core::sniff_bytes(&make_wad_bytes(b"PWAD", wad_lumps), Some(Path::new("mod.wad")));
    assert_eq!(pwad_sniff.archive_format, Some(ArchiveFormat::Wad));

    // 12. Pure-Rust B64
    let b64_path = dir.path().join("secret.bin.b64");
    let encoded = base64::engine::general_purpose::STANDARD.encode(payload_a);
    fs::write(&b64_path, format!("{encoded}\r\n")).unwrap();
    assert_eq!(viewer_core::sniff_file(&b64_path).unwrap().archive_format, Some(ArchiveFormat::B64));
    verify_roundtrip(&b64_path, ArchiveFormat::B64, &[("secret.bin", payload_a)], None, &dest);

    // 13. Pure-Rust Intel HEX
    let ihex_path = dir.path().join("fw.ihex");
    fs::write(&ihex_path, make_ihex_bytes(0x0100, payload_a)).unwrap();
    assert_eq!(
        viewer_core::sniff_file(&ihex_path).unwrap().archive_format,
        Some(ArchiveFormat::IHex)
    );
    verify_roundtrip(&ihex_path, ArchiveFormat::IHex, &[("fw.bin", payload_a)], None, &dest);
}

#[test]
fn zip_disambiguation_compound_suffixes_and_magic_sniff_consistency() {
    let dir = tempfile::tempdir().expect("tempdir");

    // 1. Valid owner ZIP packages stay with their existing containers
    let docx = make_zip_stored(&[
        ("[Content_Types].xml", b"<Types/>"),
        ("word/document.xml", b"<w:document/>"),
    ]);
    assert_eq!(
        viewer_core::sniff_bytes(&docx, Some(Path::new("a.docx"))).container_kind,
        ContainerKind::Document
    );
    assert_eq!(
        viewer_core::sniff_bytes(&docx, Some(Path::new("a.docx"))).document_format,
        Some(DocumentFormat::Docx)
    );

    let pptx = make_zip_stored(&[
        ("[Content_Types].xml", b"<Types/>"),
        ("ppt/presentation.xml", b"<p:presentation/>"),
    ]);
    assert_eq!(
        viewer_core::sniff_bytes(&pptx, Some(Path::new("a.pptx"))).document_format,
        Some(DocumentFormat::Pptx)
    );

    let odt = make_zip_stored(&[
        ("mimetype", b"application/vnd.oasis.opendocument.text"),
        ("content.xml", b"<office:document-content/>"),
    ]);
    assert_eq!(
        viewer_core::sniff_bytes(&odt, Some(Path::new("a.odt"))).document_format,
        Some(DocumentFormat::Odt)
    );

    let epub = make_zip_stored(&[
        ("mimetype", b"application/epub+zip"),
        ("META-INF/container.xml", b"<container/>"),
    ]);
    assert_eq!(
        viewer_core::sniff_bytes(&epub, Some(Path::new("book.epub"))).document_format,
        Some(DocumentFormat::Epub)
    );

    let cbz = make_zip_stored(&[("001.png", b"\x89PNG\r\n\x1a\n")]);
    assert_eq!(
        viewer_core::sniff_bytes(&cbz, Some(Path::new("issue.cbz"))).document_format,
        Some(DocumentFormat::Cbz)
    );

    let xlsx = make_zip_stored(&[
        ("[Content_Types].xml", b"<Types/>"),
        ("xl/workbook.xml", b"<workbook/>"),
    ]);
    assert_eq!(
        viewer_core::sniff_bytes(&xlsx, Some(Path::new("s.xlsx"))).data_code_format,
        Some(DataCodeFormat::Xlsx)
    );

    let ods = make_zip_stored(&[
        ("mimetype", b"application/vnd.oasis.opendocument.spreadsheet"),
        ("content.xml", b"<office:document-content/>"),
    ]);
    assert_eq!(
        viewer_core::sniff_bytes(&ods, Some(Path::new("s.ods"))).data_code_format,
        Some(DataCodeFormat::Ods)
    );

    let kra = make_zip_stored(&[("mimetype", b"application/x-krita"), ("mergedimage.png", b"png")]);
    assert_eq!(
        viewer_core::sniff_bytes(&kra, Some(Path::new("art.kra"))).container_kind,
        ContainerKind::Image
    );

    let ora = make_zip_stored(&[("mimetype", b"image/openraster"), ("stack.xml", b"<image/>")]);
    assert_eq!(
        viewer_core::sniff_bytes(&ora, Some(Path::new("art.ora"))).container_kind,
        ContainerKind::Image
    );

    let tmf = make_zip_stored(&[("3D/3dmodel.model", b"<model/>")]);
    assert_eq!(
        viewer_core::sniff_bytes(&tmf, Some(Path::new("m.3mf"))).model3d_format,
        Some(Model3DFormat::ThreeMf)
    );

    let kmz = make_zip_stored(&[("doc.kml", b"<kml/>"), ("models/x.dae", b"<COLLADA/>")]);
    assert_eq!(
        viewer_core::sniff_bytes(&kmz, Some(Path::new("m.kmz"))).model3d_format,
        Some(Model3DFormat::Kmz)
    );

    let amf = make_zip_stored(&[("model.amf", b"<amf/>")]);
    assert_eq!(
        viewer_core::sniff_bytes(&amf, Some(Path::new("m.amf"))).model3d_format,
        Some(Model3DFormat::Amf)
    );

    // 2. Generic asset ZIP containing lookalike nested files opens as ContainerKind::Archive!
    let lookalike = make_zip_stored(&[
        ("assets/word/document.xml", b"<w:document/>"),
        ("nested/xl/workbook.xml", b"<workbook/>"),
        ("backup/3D/3dmodel.model", b"<model/>"),
        ("icons/logo.png", b"\x89PNG\r\n\x1a\n"),
    ]);
    let r_look = viewer_core::sniff_bytes(&lookalike, Some(Path::new("asset_pack.zip")));
    assert_eq!(r_look.container_kind, ContainerKind::Archive);
    assert_eq!(r_look.archive_format, Some(ArchiveFormat::Zip));

    // Even a real `.zip` whose root happens to hold `word/document.xml` vs `doc.docx` stays Archive when named `.zip` or lacks `[Content_Types].xml`
    let partial_docx = make_zip_stored(&[("word/document.xml", b"<w:document/>"), ("readme.txt", b"hi")]);
    let r_part = viewer_core::sniff_bytes(&partial_docx, Some(Path::new("not_a_docx.zip")));
    assert_eq!(r_part.container_kind, ContainerKind::Archive);
    assert_eq!(r_part.archive_format, Some(ArchiveFormat::Zip));

    // 3. Compound `.tar.gz` containing SVG near byte 0 MUST NOT become ImageFormat::Svgz!
    let svg_tar = make_tar_bytes(&[(
        "icon.svg",
        br#"<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16"><circle r="5"/></svg>"#,
    )]);
    let svg_tgz = make_gzip_bytes(&svg_tar);
    let svg_tgz_path = dir.path().join("icons.tar.gz");
    fs::write(&svg_tgz_path, &svg_tgz).unwrap();
    let r_tgz_b = viewer_core::sniff_bytes(&svg_tgz, Some(Path::new("icons.tar.gz")));
    let r_tgz_f = viewer_core::sniff_file(&svg_tgz_path).unwrap();
    assert_eq!(r_tgz_b.container_kind, ContainerKind::Archive);
    assert_eq!(r_tgz_b.archive_format, Some(ArchiveFormat::TarGz));
    assert_eq!(r_tgz_f.container_kind, ContainerKind::Archive);
    assert_eq!(r_tgz_f.archive_format, Some(ArchiveFormat::TarGz));

    // True `.svgz` stays Image::Svgz
    let svgz = make_gzip_bytes(br#"<svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>"#);
    assert_eq!(
        viewer_core::sniff_bytes(&svgz, Some(Path::new("vector.svgz"))).format,
        ImageFormat::Svgz
    );

    // 4. ISO CD001 targeted offset read at byte 32769 (sniff_file vs sniff_bytes)
    let iso_bytes = make_minimal_iso9660(b"ISO payload!");
    let iso_path = dir.path().join("disc.iso");
    fs::write(&iso_path, &iso_bytes).unwrap();
    let iso_f = viewer_core::sniff_file(&iso_path).unwrap();
    assert_eq!(iso_f.container_kind, ContainerKind::Archive);
    assert_eq!(iso_f.archive_format, Some(ArchiveFormat::Iso));
    // Also sniff with unknown extension to prove magic offset 32769 drives detection!
    let iso_anon = dir.path().join("disc.unknown");
    fs::write(&iso_anon, &iso_bytes).unwrap();
    assert_eq!(
        viewer_core::sniff_file(&iso_anon).unwrap().archive_format,
        Some(ArchiveFormat::Iso)
    );

    // 5. Magic-byte matrix (consistent across sniff_bytes & sniff_file)
    let magic_cases: &[(&str, &[u8], ArchiveFormat)] = &[
        ("a.7z", b"7z\xBC\xAF\x27\x1C\x00\x04", ArchiveFormat::SevenZ),
        ("r4.rar", b"Rar!\x1A\x07\x00\xCF\x90\x73", ArchiveFormat::Rar),
        ("r5.rar", b"Rar!\x1A\x07\x01\x00\xF3\xE1", ArchiveFormat::Rar),
        ("c.cab", b"MSCF\x00\x00\x00\x00\x10\x00\x00\x00", ArchiveFormat::Cab),
        ("w.wim", b"MSWIM\x00\x00\x00\xD0\x00\x00\x00", ArchiveFormat::Wim),
        ("s.squashfs", b"hsqs\x01\x00\x00\x00", ArchiveFormat::SquashFs),
        ("x.xar", b"xar!\x00\x1C\x00\x01", ArchiveFormat::Xar),
        ("h.chm", b"ITSF\x03\x00\x00\x00", ArchiveFormat::Chm),
        ("p.rpm", b"\xED\xAB\xEE\xDB\x03\x00\x00\x00", ArchiveFormat::Rpm),
        ("q.qcow2", b"QFI\xFB\x00\x00\x00\x03", ArchiveFormat::Qcow2),
        ("v.vhdx", b"vhdxfile\x00\x00\x00\x00", ArchiveFormat::Vhdx),
        ("m.vmdk", b"KDMV\x01\x00\x00\x00", ArchiveFormat::Vmdk),
        ("d.wad", b"IWAD\x00\x00\x00\x00\x0C\x00\x00\x00", ArchiveFormat::Wad),
        ("l.ar", b"!<arch>\n", ArchiveFormat::Ar),
        ("c.cpio", b"07070100000001", ArchiveFormat::Cpio),
        ("c2.cpio", b"07070200000001", ArchiveFormat::Cpio),
        ("c7.cpio", b"07070700000001", ArchiveFormat::Cpio),
    ];
    for (fname, bytes, expected) in magic_cases {
        let p = dir.path().join(fname);
        fs::write(&p, bytes).unwrap();
        let rb = viewer_core::sniff_bytes(bytes, Some(Path::new(fname)));
        let rf = viewer_core::sniff_file(&p).unwrap();
        assert_eq!(rb.container_kind, ContainerKind::Archive, "bytes kind {fname}");
        assert_eq!(rb.archive_format, Some(*expected), "bytes fmt {fname}");
        assert_eq!(rf.container_kind, ContainerKind::Archive, "file kind {fname}");
        assert_eq!(rf.archive_format, Some(*expected), "file fmt {fname}");
    }

    // Valid TAR ustar checksum vs corrupted checksum
    let valid_tar = make_tar_bytes(&[("x.txt", b"ok")]);
    assert_eq!(
        viewer_core::sniff_bytes(&valid_tar, Some(Path::new("noext.bin"))).archive_format,
        Some(ArchiveFormat::Tar)
    );
    let mut bad_tar = valid_tar.clone();
    bad_tar[148] = b'9';
    bad_tar[149] = b'9';
    bad_tar[150] = b'9';
    assert_ne!(
        viewer_core::sniff_bytes(&bad_tar, Some(Path::new("noext.bin"))).archive_format,
        Some(ArchiveFormat::Tar)
    );

    // Malformed / truncated .b64, .ihex, and short buffers never panic
    for bad in [
        b"".as_slice(),
        b"7z",
        b"Rar!",
        b"not base64 !@#",
        b":020000040000ZZ\n",
        b":01000000AA00\n",
    ] {
        let _ = viewer_core::sniff_bytes(bad, Some(Path::new("bad.b64")));
        let _ = viewer_core::sniff_bytes(bad, Some(Path::new("bad.ihex")));
        let _ = viewer_core::sniff_bytes(bad, Some(Path::new("bad.zip")));
        let _ = viewer_core::sniff_bytes(bad, Some(Path::new("bad.tar")));
    }
    let b64_bad = dir.path().join("bad.b64");
    fs::write(&b64_bad, b"!!!not-b64!!!").unwrap();
    assert!(list_native(&b64_bad, ArchiveFormat::B64, None, &AtomicBool::new(false)).is_err());
    let ihex_bad = dir.path().join("bad.ihex");
    fs::write(&ihex_bad, b":01000000AA00\r\n:00000001FF\r\n").unwrap();
    assert!(list_native(&ihex_bad, ArchiveFormat::IHex, None, &AtomicBool::new(false)).is_err());
}

#[test]
fn security_paths_collisions_limits_peek_leases_and_companions() {
    // 1. Path sanitization rejection matrix
    let bad_paths = [
        "",
        ".",
        "..",
        "../../../evil.txt",
        r"foo/..\..\bar",
        r"C:\Windows\evil.txt",
        "c:/evil.txt",
        r"\\server\share\x",
        r"\\?\C:\x",
        r"\\.\pipe\x",
        "/etc/passwd",
        r"\leading\slash.txt",
        "foo:bar",
        "dir/file.txt:Zone.Identifier",
        "foo\0bar.txt",
        "foo\nbar.txt",
        "CON",
        "con.txt",
        "NUL",
        "COM1.txt",
        "LPT9",
        "file. ",
        "dir./child.txt",
        "bad<name>.txt",
    ];
    for p in bad_paths {
        assert!(
            sanitize_archive_rel_path(p).is_err(),
            "expected UnsafeArchivePath for {p:?}"
        );
    }
    assert_eq!(
        sanitize_archive_rel_path("assets/sub/texture_01.png").unwrap(),
        PathBuf::from("assets").join("sub").join("texture_01.png")
    );

    // 2. Destination collisions & file-vs-folder conflicts
    let mut guard = DestinationCollisionGuard::new();
    guard.register(Path::new("docs/Readme.txt"), false).unwrap();
    assert!(guard.register(Path::new("docs/readme.txt"), false).is_err(), "CI collision");
    assert!(guard.register(Path::new("docs/Readme.txt/child"), false).is_err(), "file/dir conflict");
    assert!(guard.register(Path::new("docs"), false).is_err(), "dir/file conflict");
    assert!(is_unix_special_mode(0o120777)); // symlink
    assert!(is_unix_special_mode(0o010644)); // FIFO
    assert!(!is_unix_special_mode(0o100644)); // regular file

    // 3. Zip-Slip archive extraction refuses outside write & preserves no residue
    let dir = tempfile::tempdir().expect("tempdir");
    let escape_zip = dir.path().join("slip.zip");
    let escaped_target = dir.path().join("pwned.txt");
    let slip_bytes = make_zip_stored(&[("../pwned.txt", b"EVIL"), ("safe.txt", b"OK")]);
    fs::write(&escape_zip, &slip_bytes).unwrap();
    let dest = dir.path().join("safe_dest");
    let cancel = AtomicBool::new(false);
    let (idx, fp) = list_native(&escape_zip, ArchiveFormat::Zip, None, &cancel).unwrap();
    assert_eq!(idx.stats().unsafe_count, 1);
    let extract_res = extract_native(
        &escape_zip,
        ArchiveFormat::Zip,
        &fp,
        &dest,
        None,
        None,
        ArchiveLimits::default(),
        &cancel,
        &|_, _| {},
    );
    assert!(extract_res.is_err(), "Zip-Slip extraction must fail");
    assert!(!escaped_target.exists(), "must NEVER write outside dest_dir");

    // 4. Case-insensitive collision inside real ZIP extraction
    let ci_zip = dir.path().join("ci.zip");
    fs::write(&ci_zip, make_zip_stored(&[("A.txt", b"1"), ("a.txt", b"2")])).unwrap();
    let (ci_idx, ci_fp) = list_native(&ci_zip, ArchiveFormat::Zip, None, &cancel).unwrap();
    assert_eq!(ci_idx.stats().file_count, 2);
    let ci_res = extract_native(
        &ci_zip,
        ArchiveFormat::Zip,
        &ci_fp,
        &dir.path().join("ci_out"),
        None,
        None,
        ArchiveLimits::default(),
        &cancel,
        &|_, _| {},
    );
    assert!(matches!(ci_res, Err(ViewerError::UnsafeArchivePath(_))));

    // 5. Injectable limits + actual streamed byte enforcement even when declared size lies!
    let big_data = vec![b'X'; 4096];
    let stage = dir.path().join("stage_limit");
    let mut total = 0u64;
    let stream_err = stream_to_staged_file(
        &mut Cursor::new(&big_data),
        &stage,
        1024, // max_file_bytes
        &mut total,
        1024, // max_total_bytes
        None,
        Some(10), // forged declared size of 10 bytes!
        &cancel,
    );
    assert!(matches!(stream_err, Err(ViewerError::LimitExceeded(_))));
    if stage.is_dir() {
        let leftovers: Vec<_> = fs::read_dir(&stage).unwrap().collect();
        assert!(leftovers.is_empty(), "failed stream must leave zero .part files");
    }

    // Real gzip peek exceeding injectable peek_max_bytes
    let gz_big = dir.path().join("big.bin.gz");
    fs::write(&gz_big, make_gzip_bytes(&vec![b'Z'; 8192])).unwrap();
    let (_, gz_fp) = list_native(&gz_big, ArchiveFormat::Gz, None, &cancel).unwrap();
    let tiny_limits = ArchiveLimits {
        peek_max_bytes: 1024,
        peek_cache_max_bytes: 2048,
        extract_max_total_bytes: 2048,
        max_nested_depth: 3,
        max_entries: 1000,
    };
    let peek_err = peek_native_entry(
        &gz_big,
        ArchiveFormat::Gz,
        &gz_fp,
        0,
        None,
        &dir.path().join("never_written.bin"),
        tiny_limits,
        &cancel,
    );
    assert!(matches!(peek_err, Err(ViewerError::LimitExceeded(_))));
    assert!(!dir.path().join("never_written.bin").exists());

    // 6. PeekCache refcount lease survival across LRU eviction & max_nested_depth == 3
    let peek_root = dir.path().join("peek_root");
    let cache = PeekCache::new_in(&peek_root, 1200).unwrap();
    let src_fp = SourceFingerprint {
        size: 100,
        modified_nanos: Some(1),
        file_time_id: None,
    };
    let k1 = PeekKey::new(Path::new("a.zip"), src_fp, vec![], 1);
    let k2 = PeekKey::new(Path::new("a.zip"), src_fp, vec![], 2);
    let k3 = PeekKey::new(Path::new("a.zip"), src_fp, vec![], 3);

    // Depth > 3 rejected
    let depth_err = cache.get_or_insert_with(
        k3.clone(),
        "deep.zip",
        "outer.zip",
        Some(10),
        false,
        4,
        ArchiveLimits::default(),
        |_| Ok((10, Vec::new())),
    );
    assert!(matches!(depth_err, Err(ViewerError::LimitExceeded(_))));

    let lease1 = cache
        .get_or_insert_with(
            k1.clone(),
            "first.txt",
            "a.zip",
            Some(700),
            false,
            1,
            ArchiveLimits::default(),
            |p| {
                fs::write(p, vec![b'1'; 700])?;
                Ok((700, Vec::new()))
            },
        )
        .unwrap();
    // Insert second item that exceeds budget -> MUST NOT evict leased `lease1`!
    let lease2 = cache
        .get_or_insert_with(
            k2.clone(),
            "second.txt",
            "a.zip",
            Some(700),
            false,
            1,
            ArchiveLimits::default(),
            |p| {
                fs::write(p, vec![b'2'; 700])?;
                Ok((700, Vec::new()))
            },
        )
        .unwrap();
    assert!(lease1.path.is_file(), "leased file must survive budget pressure");
    assert!(lease2.path.is_file());
    let p1 = lease1.path.clone();
    let p2 = lease2.path.clone();
    release_peek_lease(&lease1);
    assert!(!p1.exists(), "released unbudgeted lease must be evicted immediately");
    assert!(p2.is_file(), "second lease still alive");
    drop(lease2);
    cache.cleanup_session();
    assert!(!p2.exists());
    assert!(!cache.session_dir().exists(), "empty session dir cleaned up");

    // Stale peek session sweep spares unmarked dirs & live PID dirs, removes dead PID marker dir
    let dead_dir = peek_root.join("sess_dead");
    fs::create_dir_all(&dead_dir).unwrap();
    fs::write(
        dead_dir.join(".ggu_session_meta.json"),
        serde_json::json!({
            "app": "ggu_viewer",
            "kind": "archive_peek_session",
            "pid": 999999u32,
            "created_unix": 0u64,
        })
        .to_string(),
    )
    .unwrap();
    let foreign_dir = peek_root.join("keep_me");
    fs::create_dir_all(&foreign_dir).unwrap();
    fs::write(foreign_dir.join("notes.txt"), b"keep").unwrap();
    let live_dir = peek_root.join("sess_live");
    fs::create_dir_all(&live_dir).unwrap();
    fs::write(
        live_dir.join(".ggu_session_meta.json"),
        serde_json::json!({
            "app": "ggu_viewer",
            "kind": "archive_peek_session",
            "pid": std::process::id(),
            "created_unix": 0u64,
        })
        .to_string(),
    )
    .unwrap();
    cleanup_stale_peek_sessions(&peek_root);
    assert!(!dead_dir.exists(), "dead marked session dir must be removed");
    assert!(foreign_dir.exists(), "unmarked dir must be spared");
    assert!(live_dir.exists(), "live PID dir must be spared");

    // 7. Multi-file asset companion resolver
    assert_eq!(
        resolve_archive_companion_path("models/robot/scene.gltf", "textures/albedo.png").unwrap(),
        "models/robot/textures/albedo.png"
    );
    assert_eq!(
        resolve_archive_companion_path("models/robot/scene.gltf", "../shared/geom.bin").unwrap(),
        "models/shared/geom.bin"
    );
    for bad_ref in [
        "../../escape.bin",
        "https://evil.example/a.png",
        "http://evil.example/a.png",
        "data:image/png;base64,AA==",
        "file:///etc/passwd",
        "/abs/path.bin",
        r"\abs\path.bin",
        "file.bin:ads",
    ] {
        assert!(
            resolve_archive_companion_path("models/a.gltf", bad_ref).is_err(),
            "companion resolver must reject {bad_ref}"
        );
    }

    cleanup_peek_cache();
}

#[test]
fn encryption_redaction_cancellation_stale_source_and_winerror32() {
    let dir = tempfile::tempdir().expect("tempdir");
    let secret = "S3cr3t!Pass#42";
    let payload = b"Top secret archive content!";
    let cancel = AtomicBool::new(false);

    // 1. ArchiveTabState redacts password in Debug and zeros on clear_password()
    let mut tab_state = ArchiveTabState::new(ArchiveFormat::Zip);
    tab_state.set_password(secret.to_string());
    let dbg_str = format!("{tab_state:?}");
    assert!(!dbg_str.contains(secret), "password leaked into Debug: {dbg_str}");
    assert!(dbg_str.contains("<redacted>"));
    tab_state.clear_password();
    assert!(!tab_state.has_password());

    // 2. Native AES-256 ZIP
    let aes_zip = dir.path().join("aes.zip");
    fs::write(&aes_zip, make_zip_aes256(&[("secret.txt", payload)], secret)).unwrap();
    let (idx, fp) = list_native(&aes_zip, ArchiveFormat::Zip, None, &cancel).unwrap();
    assert_eq!(idx.stats().encrypted_count, 1);
    let no_pw = peek_native_entry(
        &aes_zip,
        ArchiveFormat::Zip,
        &fp,
        0,
        None,
        &dir.path().join("aes_none.txt"),
        ArchiveLimits::default(),
        &cancel,
    );
    assert!(matches!(no_pw, Err(ViewerError::PasswordRequired)));
    let wrong_pw = peek_native_entry(
        &aes_zip,
        ArchiveFormat::Zip,
        &fp,
        0,
        Some("wrong-pass"),
        &dir.path().join("aes_wrong.txt"),
        ArchiveLimits::default(),
        &cancel,
    );
    assert!(matches!(wrong_pw, Err(ViewerError::WrongPassword)));
    let ok_out = dir.path().join("aes_ok.txt");
    peek_native_entry(
        &aes_zip,
        ArchiveFormat::Zip,
        &fp,
        0,
        Some(secret),
        &ok_out,
        ArchiveLimits::default(),
        &cancel,
    )
    .unwrap();
    assert_eq!(fs::read(&ok_out).unwrap(), payload);

    // 3. ZipCrypto ZIP & AES-256 header-encrypted 7z (via 7z.exe)
    if let Some(sz) = system_sevenz() {
        let plain_src = dir.path().join("secret.txt");
        fs::write(&plain_src, payload).unwrap();

        let zc_zip = dir.path().join("zipcrypto.zip");
        let o = run_7z(
            &sz,
            &[
                "a",
                "-tzip",
                "-mem=ZipCrypto",
                &format!("-p{secret}"),
                zc_zip.to_str().unwrap(),
                plain_src.to_str().unwrap(),
            ],
        );
        assert!(o.status.success(), "ZipCrypto create failed");
        let (_, zc_fp) = list_native(&zc_zip, ArchiveFormat::Zip, None, &cancel).unwrap();
        assert!(matches!(
            peek_native_entry(
                &zc_zip,
                ArchiveFormat::Zip,
                &zc_fp,
                0,
                None,
                &dir.path().join("zc_none.txt"),
                ArchiveLimits::default(),
                &cancel,
            ),
            Err(ViewerError::PasswordRequired)
        ));
        assert!(matches!(
            peek_native_entry(
                &zc_zip,
                ArchiveFormat::Zip,
                &zc_fp,
                0,
                Some("nope"),
                &dir.path().join("zc_bad.txt"),
                ArchiveLimits::default(),
                &cancel,
            ),
            Err(ViewerError::WrongPassword)
        ));
        let zc_ok = dir.path().join("zc_ok.txt");
        peek_native_entry(
            &zc_zip,
            ArchiveFormat::Zip,
            &zc_fp,
            0,
            Some(secret),
            &zc_ok,
            ArchiveLimits::default(),
            &cancel,
        )
        .unwrap();
        assert_eq!(fs::read(&zc_ok).unwrap(), payload);

        // AES-256 header-encrypted .7z (native sevenz-rust2 + WinError 32 delete/rename!)
        let enc_7z = dir.path().join("header_enc.7z");
        let o = run_7z(
            &sz,
            &[
                "a",
                "-t7z",
                "-mhe=on",
                &format!("-p{secret}"),
                enc_7z.to_str().unwrap(),
                plain_src.to_str().unwrap(),
            ],
        );
        assert!(o.status.success(), "AES-256 7z create failed");
        assert!(matches!(
            list_native(&enc_7z, ArchiveFormat::SevenZ, None, &cancel),
            Err(ViewerError::PasswordRequired)
        ));
        assert!(matches!(
            list_native(&enc_7z, ArchiveFormat::SevenZ, Some("bad"), &cancel),
            Err(ViewerError::WrongPassword)
        ));
        let (s_idx, s_fp) = list_native(&enc_7z, ArchiveFormat::SevenZ, Some(secret), &cancel).unwrap();
        assert_eq!(s_idx.stats().file_count, 1);
        let s_out = dir.path().join("s_ok.txt");
        peek_native_entry(
            &enc_7z,
            ArchiveFormat::SevenZ,
            &s_fp,
            0,
            Some(secret),
            &s_out,
            ArchiveLimits::default(),
            &cancel,
        )
        .unwrap();
        assert_eq!(fs::read(&s_out).unwrap(), payload);

        // WinError 32 on .7z: rename AND delete immediately after list/peek
        let renamed_7z = dir.path().join("header_enc_renamed.7z");
        fs::rename(&enc_7z, &renamed_7z).expect("WinError 32: rename .7z immediately");
        fs::remove_file(&renamed_7z).expect("WinError 32: delete .7z immediately");
    }

    // 4. Cooperative cancellation & SourceChanged detection
    let src_zip = dir.path().join("cancel_test.zip");
    fs::write(&src_zip, make_zip(&[("a.txt", b"hello"), ("b.txt", b"world")])).unwrap();
    let pre_cancelled = AtomicBool::new(true);
    assert!(matches!(
        list_native(&src_zip, ArchiveFormat::Zip, None, &pre_cancelled),
        Err(ViewerError::Cancelled)
    ));
    assert!(matches!(
        compute_archive_sha256_cancellable(&src_zip, &pre_cancelled),
        Err(ViewerError::Cancelled)
    ));

    let (idx, old_fp) = list_native(&src_zip, ArchiveFormat::Zip, None, &cancel).unwrap();
    let sha = compute_archive_sha256_cancellable(&src_zip, &cancel).unwrap();
    assert_eq!(sha.len(), 64);

    // Rewrite archive with different content -> SourceChanged!
    fs::write(&src_zip, make_zip(&[("changed.txt", b"different bytes 123456")])).unwrap();
    assert!(matches!(
        peek_native_entry(
            &src_zip,
            ArchiveFormat::Zip,
            &old_fp,
            0,
            None,
            &dir.path().join("stale.txt"),
            ArchiveLimits::default(),
            &cancel,
        ),
        Err(ViewerError::SourceChanged(_))
    ));

    // 5. WinError 32 rename & delete immediately on .zip and .tar.gz
    let (_, fresh_fp) = list_native(&src_zip, ArchiveFormat::Zip, None, &cancel).unwrap();
    let _ = extract_native(
        &src_zip,
        ArchiveFormat::Zip,
        &fresh_fp,
        &dir.path().join("w32_zip"),
        None,
        None,
        ArchiveLimits::default(),
        &cancel,
        &|_, _| {},
    )
    .unwrap();
    let renamed_zip = dir.path().join("cancel_test_renamed.zip");
    fs::rename(&src_zip, &renamed_zip).expect("WinError 32: rename .zip immediately");
    fs::remove_file(&renamed_zip).expect("WinError 32: delete .zip immediately");

    let tgz_path = dir.path().join("w32.tar.gz");
    fs::write(&tgz_path, make_gzip_bytes(&make_tar_bytes(&[("x.txt", b"ok")]))).unwrap();
    let (_, tgz_fp) = list_native(&tgz_path, ArchiveFormat::TarGz, None, &cancel).unwrap();
    peek_native_entry(
        &tgz_path,
        ArchiveFormat::TarGz,
        &tgz_fp,
        0,
        None,
        &dir.path().join("w32_tgz.txt"),
        ArchiveLimits::default(),
        &cancel,
    )
    .unwrap();
    let renamed_tgz = dir.path().join("w32_renamed.tar.gz");
    fs::rename(&tgz_path, &renamed_tgz).expect("WinError 32: rename .tar.gz immediately");
    fs::remove_file(&renamed_tgz).expect("WinError 32: delete .tar.gz immediately");

    // 6. Scheduler: stale query gen filtered, typing/query cancel NEVER cancels extraction!
    let sched = ArchiveScheduler::new();
    let sched_zip = dir.path().join("sched.zip");
    let big_entries: Vec<(String, Vec<u8>)> = (0..120)
        .map(|i| (format!("dir/file_{i:03}.txt"), vec![b'A'; 4096]))
        .collect();
    let refs: Vec<(&str, &[u8])> = big_entries
        .iter()
        .map(|(k, v)| (k.as_str(), v.as_slice()))
        .collect();
    fs::write(&sched_zip, make_zip(&refs)).unwrap();
    let (s_index, s_fp) = list_native(&sched_zip, ArchiveFormat::Zip, None, &cancel).unwrap();
    let s_arc = Arc::new(s_index);

    let g_ext = sched.schedule_extract(
        TabId(1),
        1,
        sched_zip,
        ArchiveFormat::Zip,
        s_fp,
        dir.path().join("sched_out"),
        None,
        None,
        None,
        ArchiveLimits::default(),
    );
    let g_q1 = sched.schedule_query(
        TabId(1),
        1,
        Arc::clone(&s_arc),
        String::new(),
        true,
        "file_01".into(),
        ArchiveSortKey::Name,
        true,
    );
    let g_q2 = sched.schedule_query(
        TabId(1),
        1,
        Arc::clone(&s_arc),
        String::new(),
        true,
        "file_09".into(),
        ArchiveSortKey::Name,
        true,
    );
    assert!(!sched.is_current(TabId(1), ArchiveOp::Query, g_q1));
    assert!(sched.is_current(TabId(1), ArchiveOp::Query, g_q2));
    assert!(sched.is_current(TabId(1), ArchiveOp::Extract, g_ext));
    sched.cancel_op(TabId(1), ArchiveOp::Query);
    assert!(sched.is_current(TabId(1), ArchiveOp::Extract, g_ext));

    let deadline = Instant::now() + Duration::from_secs(10);
    let mut extract_ok = false;
    while Instant::now() < deadline && !extract_ok {
        for ev in sched.drain_events() {
            match ev {
                ArchiveEvent::Queried { generation, .. } => {
                    assert_ne!(generation, g_q1, "stale query gen must be dropped");
                }
                ArchiveEvent::ExtractFinished { generation, result, .. } => {
                    assert_eq!(generation, g_ext);
                    let (done, _, failed) = result.expect("query cancel must NOT cancel extract");
                    assert_eq!((done, failed), (120, 0));
                    extract_ok = true;
                }
                _ => {}
            }
        }
        if !extract_ok {
            std::thread::sleep(Duration::from_millis(10));
        }
    }
    assert!(extract_ok, "expected ExtractFinished after Query cancel");
    let _ = idx;
}

#[test]
fn live_sevenz_integration_iso_split_volume_encrypted_zstd_and_discovery() {
    let dir = tempfile::tempdir().expect("tempdir");
    let cancel = AtomicBool::new(false);

    // 1. Trusted discovery rejects 7za.exe and temp peek dir
    let fake_peek = dir.path().join("ggu_viewer_archive_peek");
    fs::create_dir_all(&fake_peek).unwrap();
    fs::write(fake_peek.join("7z.exe"), b"MZ").unwrap();
    let only_7za = dir.path().join("only_7za");
    fs::create_dir_all(&only_7za).unwrap();
    fs::write(only_7za.join("7za.exe"), b"MZ").unwrap();
    // Pass isolated dirs (note PATH may still contain a system 7z, so validate return never points at fake_peek or 7za)
    if let Some(hit) = discover_sevenz_path_in(None, Some(&fake_peek.join("7z.exe")), &[fake_peek, only_7za]) {
        assert!(!hit.to_string_lossy().to_ascii_lowercase().contains("ggu_viewer_archive_peek"));
        assert!(!hit.to_string_lossy().to_ascii_lowercase().ends_with("7za.exe"));
    }

    // 2. Missing backend error on Layer B format when sevenz_bin == None
    let iso_path = dir.path().join("mini.iso");
    let iso_payload = b"Hello ISO 9660 via live 7-Zip!\n";
    fs::write(&iso_path, make_minimal_iso9660(iso_payload)).unwrap();
    let miss = list_archive_auto(&iso_path, ArchiveFormat::Iso, None, None, &cancel);
    assert!(matches!(miss, Err(ViewerError::NeedsOptionalBackend(ref s)) if s == "7zip"));

    let Some(sz) = system_sevenz() else {
        println!("LIVE_7Z_SKIP=7z.exe not installed");
        return;
    };
    println!("LIVE_7Z_BIN={}", sz.display());

    // 3. Live ISO-9660 list + peek via 7z.exe
    let (iso_idx, iso_fp, engine) =
        list_archive_auto(&iso_path, ArchiveFormat::Iso, None, Some(&sz), &cancel)
            .expect("live 7z ISO list");
    assert_eq!(engine, viewer_core::ArchiveEngine::SevenZip);
    let iso_entry = (0..iso_idx.len() as u32)
        .find(|&id| !iso_idx.is_dir(id) && iso_idx.name_of(id).to_ascii_uppercase().starts_with("HELLO.TXT"))
        .expect("HELLO.TXT in ISO");
    let iso_member_path = iso_idx.path_of(iso_entry).to_string();
    let iso_peek_out = dir.path().join("iso_hello.txt");
    peek_member_auto(
        &iso_path,
        ArchiveFormat::Iso,
        &iso_fp,
        iso_idx.ordinal_of(iso_entry),
        &iso_member_path,
        iso_idx.size_of(iso_entry),
        None,
        Some(&sz),
        &iso_peek_out,
        ArchiveLimits::default(),
        &cancel,
    )
    .expect("live 7z ISO peek");
    assert_eq!(fs::read(&iso_peek_out).unwrap(), iso_payload);

    let iso_ext_dir = dir.path().join("iso_ext");
    let (iso_done, _, iso_failed) = extract_archive_auto(
        &iso_path,
        ArchiveFormat::Iso,
        &iso_fp,
        &iso_ext_dir,
        None,
        None,
        None,
        Some(&sz),
        ArchiveLimits::default(),
        &cancel,
        &|_, _| {},
    )
    .expect("live 7z ISO extract_archive_auto");
    assert!(iso_done >= 1 && iso_failed == 0);
    assert_eq!(fs::read(iso_ext_dir.join(&iso_member_path)).unwrap(), iso_payload);

    // 4. Live AES-256 header-encrypted .7z via sevenz.rs stdin password (no `-p<secret>` in CLI!)
    let secret = "StdinOnly!99";
    let src_dir = dir.path().join("sz_live");
    fs::create_dir_all(&src_dir).unwrap();
    fs::write(src_dir.join("alpha.txt"), b"AES stdin ok").unwrap();
    fs::write(src_dir.join("-dash.txt"), b"leading dash ok").unwrap();
    fs::write(src_dir.join("a[1].txt"), b"bracket glob ok").unwrap();

    let enc7z = dir.path().join("stdin_enc.7z");
    let o = run_7z(
        &sz,
        &[
            "a",
            "-t7z",
            "-mhe=on",
            &format!("-p{secret}"),
            enc7z.to_str().unwrap(),
            &format!("{}\\*", src_dir.display()),
        ],
    );
    assert!(o.status.success(), "7z enc create failed");

    let wrong_err = list_sevenz(&sz, &enc7z, Some("WrongPw"), &cancel).expect_err("wrong pw");
    assert!(matches!(wrong_err, ViewerError::WrongPassword));
    let enc_idx = list_sevenz(&sz, &enc7z, Some(secret), &cancel).expect("stdin list ok");
    assert_eq!(enc_idx.stats().file_count, 3);
    let enc_fp = SourceFingerprint::capture(&enc7z).unwrap();

    // Peek leading-dash & bracket wildcard names safely via exact matching
    for (name, want) in [("-dash.txt", b"leading dash ok".as_slice()), ("a[1].txt", b"bracket glob ok".as_slice())] {
        let out = dir.path().join(format!("pk_{name}"));
        let n = peek_sevenz_entry(
            &sz,
            &enc7z,
            &enc_fp,
            name,
            Some(want.len() as u64),
            Some(secret),
            &out,
            ArchiveLimits::default(),
            &cancel,
        )
        .unwrap_or_else(|e| panic!("peek_sevenz_entry failed for {name}: {e}"));
        assert_eq!(n, want.len() as u64);
        assert_eq!(fs::read(&out).unwrap(), want);
    }

    // Selective extract via 7z.exe
    let sel_out = dir.path().join("sz_sel_out");
    let (done, _, failed) = extract_sevenz(
        &sz,
        &enc7z,
        &enc_fp,
        &sel_out,
        Some(&["alpha.txt".to_string()]),
        Some(secret),
        ArchiveLimits::default(),
        &cancel,
        &|_, _| {},
    )
    .unwrap();
    assert_eq!((done, failed), (1, 0));
    assert_eq!(fs::read(sel_out.join("alpha.txt")).unwrap(), b"AES stdin ok");
    assert!(!sel_out.join("-dash.txt").exists());

    // 5. Zstd-compressed .7z fallback to 7z.exe (if 7z 26.00 supports -m0=zstd)
    let zstd_7z = dir.path().join("zstd_fallback.7z");
    let z_out = run_7z(
        &sz,
        &[
            "a",
            "-t7z",
            "-m0=zstd",
            zstd_7z.to_str().unwrap(),
            src_dir.join("alpha.txt").to_str().unwrap(),
        ],
    );
    if z_out.status.success() {
        let (z_idx, _, z_eng) =
            list_archive_auto(&zstd_7z, ArchiveFormat::SevenZ, None, Some(&sz), &cancel)
                .expect("zstd 7z should fall back cleanly to 7z.exe");
        assert_eq!(z_idx.stats().file_count, 1);
        println!("LIVE_7Z_ZSTD_FALLBACK_OK engine={z_eng:?}");
    } else {
        println!("LIVE_7Z_ZSTD_SKIP=7z build lacks -m0=zstd");
    }

    // 6. Split volumes (.7z.001 / .002) & missing-part detection
    let split_src = dir.path().join("big_split.bin");
    let mut rng_buf = vec![0u8; 400_000];
    for (i, b) in rng_buf.iter_mut().enumerate() {
        *b = ((i.wrapping_mul(1103515245).wrapping_add(12345)) >> 16) as u8;
    }
    fs::write(&split_src, &rng_buf).unwrap();
    let split_base = dir.path().join("parts.7z");
    let sp = run_7z(
        &sz,
        &[
            "a",
            "-t7z",
            "-mx=0",
            "-v150k",
            split_base.to_str().unwrap(),
            split_src.to_str().unwrap(),
        ],
    );
    assert!(sp.status.success(), "split volume create failed");
    let p001 = dir.path().join("parts.7z.001");
    let p002 = dir.path().join("parts.7z.002");
    let p003 = dir.path().join("parts.7z.003");
    assert!(p001.is_file() && p002.is_file() && p003.is_file());
    assert!(validate_split_volumes(&p001).is_ok());
    let sp_idx = list_sevenz(&sz, &p001, None, &cancel).expect("split list ok");
    assert_eq!(sp_idx.stats().file_count, 1);

    // Delete middle part .002 -> MissingVolume!
    fs::remove_file(&p002).unwrap();
    assert!(matches!(
        validate_split_volumes(&p001),
        Err(ViewerError::MissingVolume(ref name)) if name.ends_with(".002")
    ));
    assert!(matches!(
        list_sevenz(&sz, &p001, None, &cancel),
        Err(ViewerError::MissingVolume(_))
    ));
}

#[test]
fn seven_container_overlap_audit_and_tabmeta_isolation() {
    assert_eq!(EXCLUDED_MEDIA_EXTENSIONS.len(), 16);
    assert_eq!(ALL_ARCHIVE_EXTENSIONS.len(), 62);
    assert_eq!(ALL_MODEL3D_EXTENSIONS.len(), 31);
    assert_eq!(ALL_FONT_EXTENSIONS.len(), 10);
    assert_eq!(ALL_PHOTOMETRIC_EXTENSIONS.len(), 2);

    let vid: HashSet<&str> = ALL_VIDEO_EXTENSIONS.iter().copied().collect();
    let aud: HashSet<&str> = ALL_AUDIO_EXTENSIONS.iter().copied().collect();
    let doc: HashSet<&str> = ALL_DOCUMENT_EXTENSIONS.iter().copied().collect();
    let dc: HashSet<&str> = ALL_DATA_CODE_EXTENSIONS.iter().copied().collect();
    let m3d: HashSet<&str> = ALL_MODEL3D_EXTENSIONS.iter().copied().collect();
    let arc: HashSet<&str> = ALL_ARCHIVE_EXTENSIONS.iter().copied().collect();
    let fnt: HashSet<&str> = ALL_FONT_EXTENSIONS.iter().copied().collect();
    let pho: HashSet<&str> = ALL_PHOTOMETRIC_EXTENSIONS.iter().copied().collect();
    let excl: HashSet<&str> = EXCLUDED_MEDIA_EXTENSIONS.iter().copied().collect();

    let all_lists: [(&str, &[&str], &HashSet<&str>); 8] = [
        ("Video", ALL_VIDEO_EXTENSIONS, &vid),
        ("Audio", ALL_AUDIO_EXTENSIONS, &aud),
        ("Document", ALL_DOCUMENT_EXTENSIONS, &doc),
        ("DataCode", ALL_DATA_CODE_EXTENSIONS, &dc),
        ("Model3D", ALL_MODEL3D_EXTENSIONS, &m3d),
        ("Archive", ALL_ARCHIVE_EXTENSIONS, &arc),
        ("Font", ALL_FONT_EXTENSIONS, &fnt),
        ("Photometric", ALL_PHOTOMETRIC_EXTENSIONS, &pho),
    ];

    for (name, slice, set) in all_lists {
        assert_eq!(slice.len(), set.len(), "duplicate extension in {name}");
    }

    // Zero overlap between Archive and ANY other container or excluded list
    for &ext in ALL_ARCHIVE_EXTENSIONS {
        assert!(ArchiveFormat::from_extension(ext).is_some(), "missing ArchiveFormat for .{ext}");
        assert!(!vid.contains(ext), "Archive/Video overlap: {ext}");
        assert!(!aud.contains(ext), "Archive/Audio overlap: {ext}");
        assert!(!doc.contains(ext), "Archive/Document overlap: {ext}");
        assert!(!dc.contains(ext), "Archive/DataCode overlap: {ext}");
        assert!(!m3d.contains(ext), "Archive/Model3D overlap: {ext}");
        assert!(!fnt.contains(ext), "Archive/Font overlap: {ext}");
        assert!(!pho.contains(ext), "Archive/Photometric overlap: {ext}");
        assert!(!excl.contains(ext), "Archive/Excluded overlap: {ext}");
        assert!(VideoFormat::from_extension(ext).is_none());
        assert!(AudioFormat::from_extension(ext).is_none());
        assert!(DocumentFormat::from_extension(ext).is_none());
        assert!(DataCodeFormat::from_extension(ext).is_none());
        assert!(Model3DFormat::from_extension(ext).is_none());
        assert!(FontFormat::from_extension(ext).is_none());
        assert!(PhotometricFormat::from_extension(ext).is_none());
        let probe = viewer_core::sniff_bytes(&[], Some(Path::new(&format!("probe.{ext}"))));
        assert_eq!(probe.format, ImageFormat::Unknown, "Archive/Image sniff overlap: {ext}");
    }

    // Across all 8 non-Image static lists (9 containers incl. Image), ONLY intentional dual-gated `ts` and `xml` may overlap
    let allowed: HashSet<&str> = ["ts", "xml"].into_iter().collect();
    for i in 0..all_lists.len() {
        for j in (i + 1)..all_lists.len() {
            for ext in all_lists[i].2.intersection(all_lists[j].2) {
                assert!(
                    allowed.contains(ext),
                    "unexpected overlap '{ext}' between {} and {}",
                    all_lists[i].0,
                    all_lists[j].0
                );
            }
        }
    }

    // Verify all 16 excluded extensions never leak into Archive, Font, or Photometric
    for &ext in EXCLUDED_MEDIA_EXTENSIONS {
        assert!(ArchiveFormat::from_extension(ext).is_none(), "Excluded leaked into Archive: {ext}");
        assert!(FontFormat::from_extension(ext).is_none(), "Excluded leaked into Font: {ext}");
        assert!(PhotometricFormat::from_extension(ext).is_none(), "Excluded leaked into Photometric: {ext}");
        let r = viewer_core::sniff_bytes(b"opaque\x00\x01", Some(Path::new(&format!("x.{ext}"))));
        assert_eq!(r.archive_format, None, "Excluded sniff leaked Archive: {ext}");
        assert_eq!(r.font_format, None, "Excluded sniff leaked Font: {ext}");
        assert_eq!(r.photometric_format, None, "Excluded sniff leaked Photometric: {ext}");
    }

    let mut union_8: HashSet<&str> = HashSet::new();
    for (_, _, s) in all_lists {
        union_8.extend(s.iter().copied());
    }
    println!(
        "OVERLAP_AUDIT_OK video={} audio={} doc={} data_code={} model3d={} archive={} font={} photometric={} unique_union_8={} excluded={}",
        vid.len(),
        aud.len(),
        doc.len(),
        dc.len(),
        m3d.len(),
        arc.len(),
        fnt.len(),
        pho.len(),
        union_8.len(),
        excl.len()
    );

    // TabMeta compact handle & DecodeScheduler skips Archive
    assert!(std::mem::size_of::<TabMeta>() <= 352, "TabMeta grew too large: {}", std::mem::size_of::<TabMeta>());
    let tab = TabMeta::new_archive(TabId(77), PathBuf::from("bundle.zip"), ArchiveFormat::Zip);
    assert!(tab.is_archive());
    assert!(tab.archive_state().is_some());
    let img_sched = DecodeScheduler::new();
    let img_cache = DecodedImageCache::new(1024 * 1024);
    img_sched.schedule_window(&[tab], 0, &img_cache, DecodeOptions::default());
    assert!(img_sched.drain_events().is_empty());
}

fn build_synthetic_raw_entries(count: usize) -> Vec<RawArchiveEntry> {
    let mut raw = Vec::with_capacity(count);
    for i in 0..count {
        let path = if i % 10 == 0 {
            format!("huge_single_dir/asset_shared_prefix_0000111122223333_bundle_{i:07}.png")
        } else if i % 10 == 1 {
            format!("deep/l1/l2/l3/l4/l5/unicode_caf\u{00E9}_{i:07}.txt")
        } else if i % 50 == 2 {
            format!("dups/same_name_{}.json", i % 5)
        } else {
            format!("group_{:03}/sub_{:02}/shared_long_prefix_item_name_alpha_beta_{i:07}.dat", i % 100, i % 16)
        };
        raw.push(RawArchiveEntry {
            ordinal: i,
            raw_path: path,
            is_dir: false,
            uncompressed_size: Some(((i * 997) % 1_000_000) as u64),
            packed_size: Some(((i * 571) % 500_000) as u64),
            modified: Some("2026-06-15 12:30:00".into()),
            modified_unix: Some(1_781_526_600 + (i as i64 % 100_000)),
            crc32: Some((i as u32).wrapping_mul(0x9E37_79B1)),
            method: Some(if i % 2 == 0 { "Deflated".into() } else { "LZMA2".into() }),
            encrypted: i % 100 == 0,
            is_link: false,
            is_solid_shared: false,
            unix_mode: Some(0o100644),
            block_index: None,
            header_bytes: None,
        });
    }
    raw
}

fn percentiles_ms(mut samples: Vec<f64>) -> (f64, f64, f64) {
    samples.sort_by(|a, b| a.total_cmp(b));
    let n = samples.len();
    let p50 = samples[n / 2];
    let p95 = samples[((n as f64) * 0.95).ceil().min((n - 1) as f64) as usize];
    let max = samples[n - 1];
    (p50, p95, max)
}

#[test]
fn performance_benchmarks_100k_1m_and_real_archives() {
    let is_release = !cfg!(debug_assertions);
    let n100k = if is_release { 100_000 } else { 5_000 };

    // 1. 100,000-entry synthetic ArchiveIndex benchmark
    let raw_100k = build_synthetic_raw_entries(n100k);
    let avg_path_len = raw_100k.iter().map(|e| e.raw_path.len()).sum::<usize>() as f64 / n100k as f64;
    let t_build = Instant::now();
    let idx_100k = ArchiveIndex::build(raw_100k, false, None);
    let build_ms = t_build.elapsed().as_secs_f64() * 1000.0;
    let est_bytes = idx_100k.estimated_bytes();
    let est_mib = est_bytes as f64 / (1024.0 * 1024.0);
    println!(
        "BENCH_INDEX_100K n={n100k} avg_path_bytes={avg_path_len:.1} build_ms={build_ms:.2} est_mib={est_mib:.2} files={} folders={}",
        idx_100k.stats().file_count,
        idx_100k.stats().folder_count
    );
    if is_release {
        assert!(est_mib <= 64.0, "100k index memory exceeded 64 MiB: {est_mib:.2} MiB");
    }

    // Uncached sort: Name, Size, Modified
    let mut uncached = Vec::new();
    for (key, asc) in [
        (ArchiveSortKey::Name, true),
        (ArchiveSortKey::Name, false),
        (ArchiveSortKey::Size, true),
        (ArchiveSortKey::Size, false),
        (ArchiveSortKey::Modified, true),
        (ArchiveSortKey::Modified, false),
    ] {
        let t0 = Instant::now();
        let ids = idx_100k.filter_and_sort("", true, "", key, asc);
        assert!(ids.len() >= n100k);
        uncached.push(t0.elapsed().as_secs_f64() * 1000.0);
    }
    let (u50, u95, umax) = percentiles_ms(uncached);

    // Cached dir/sort switch
    let mut cached = Vec::new();
    for _ in 0..20 {
        let t0 = Instant::now();
        let _ = idx_100k.filter_and_sort("", true, "", ArchiveSortKey::Name, true);
        cached.push(t0.elapsed().as_secs_f64() * 1000.0);
    }
    let (c50, c95, cmax) = percentiles_ms(cached);

    // Filter queries (sparse & dense)
    let mut q_times = Vec::new();
    for q in ["0004999", "caf\u{00E9}", "bundle_", "same_name_3", "no_such_match_xyz", "huge_single_dir"] {
        let t0 = Instant::now();
        let _ = idx_100k.filter_and_sort("", true, q, ArchiveSortKey::Name, true);
        q_times.push(t0.elapsed().as_secs_f64() * 1000.0);
    }
    let (q50, q95, qmax) = percentiles_ms(q_times);
    println!(
        "BENCH_SORT_QUERY_100K uncached_ms=p50:{u50:.2}/p95:{u95:.2}/max:{umax:.2} cached_ms=p50:{c50:.4}/p95:{c95:.4}/max:{cmax:.4} query_ms=p50:{q50:.2}/p95:{q95:.2}/max:{qmax:.2}"
    );
    if is_release {
        assert!(c95 <= 5.0, "cached switch p95 too slow: {c95:.2}ms");
        assert!(u95 <= 100.0, "uncached sort p95 too slow: {u95:.2}ms");
        assert!(q95 <= 25.0, "filter query p95 too slow: {q95:.2}ms");
    }

    // 2. 1,000,000-entry ArchiveIndex benchmark (release only to keep debug suite fast)
    if is_release {
        let n1m = 1_000_000usize;
        let raw_1m: Vec<RawArchiveEntry> = (0..n1m)
            .map(|i| RawArchiveEntry {
                ordinal: i,
                raw_path: format!("d{:02}/f_{i:07}.bin", i % 64),
                is_dir: false,
                uncompressed_size: Some(i as u64),
                packed_size: Some((i / 2) as u64),
                modified: None,
                modified_unix: Some(1_700_000_000 + (i as i64)),
                crc32: Some(i as u32),
                method: Some("Stored".into()),
                ..RawArchiveEntry::default()
            })
            .collect();
        let t0 = Instant::now();
        let idx_1m = ArchiveIndex::build(raw_1m, false, None);
        let b1m_ms = t0.elapsed().as_secs_f64() * 1000.0;
        let m1m_mib = idx_1m.estimated_bytes() as f64 / (1024.0 * 1024.0);
        let slope = m1m_mib / est_mib.max(0.01);

        let t_folder = Instant::now();
        let folder_ids = idx_1m.list_folder_ids("d32");
        let f_us = t_folder.elapsed().as_secs_f64() * 1_000_000.0;
        let t_slice = Instant::now();
        let mut checksum = 0usize;
        for &id in &folder_ids[..50.min(folder_ids.len())] {
            checksum += idx_1m.name_of(id).len();
        }
        let s_us = t_slice.elapsed().as_secs_f64() * 1_000_000.0;
        assert!(checksum > 0);
        println!(
            "BENCH_INDEX_1M build_ms={b1m_ms:.2} est_mib={m1m_mib:.2} slope_vs_100k={slope:.2}x folder_lookup_us={f_us:.2} slice50_us={s_us:.2}"
        );
    }

    // 3. Real archive I/O benchmarks: ZIP, TAR.GZ, and 7Z listing + first/mid/last/repeat Peek + extract
    let dir = tempfile::tempdir().expect("tempdir");
    let count = if is_release { 200 } else { 20 };
    let owned: Vec<(String, Vec<u8>)> = (0..count)
        .map(|i| {
            let data = vec![b'A' + (i % 26) as u8; 4096];
            (format!("pkg/sub_{:02}/item_{i:04}.dat", i % 10), data)
        })
        .collect();
    let refs: Vec<(&str, &[u8])> = owned.iter().map(|(k, v)| (k.as_str(), v.as_slice())).collect();
    let cancel = AtomicBool::new(false);

    let bench_format = |label: &str, path: &Path, fmt: ArchiveFormat| {
        let t_l = Instant::now();
        let (idx, fp) = list_native(path, fmt, None, &cancel).unwrap();
        let list_ms = t_l.elapsed().as_secs_f64() * 1000.0;

        let file_ids: Vec<u32> = (0..idx.len() as u32).filter(|&id| !idx.is_dir(id)).collect();
        let picks = [file_ids[0], file_ids[file_ids.len() / 2], file_ids[file_ids.len() - 1]];
        let mut peek_ms = Vec::new();
        for (k, &fid) in picks.iter().enumerate() {
            let out = dir.path().join(format!("bp_{label}_{k}.dat"));
            let t0 = Instant::now();
            peek_native_entry(path, fmt, &fp, idx.ordinal_of(fid), None, &out, ArchiveLimits::default(), &cancel).unwrap();
            peek_ms.push(t0.elapsed().as_secs_f64() * 1000.0);
        }
        // Repeat peek on last
        let out_rep = dir.path().join(format!("bp_{label}_rep.dat"));
        let t_r = Instant::now();
        peek_native_entry(path, fmt, &fp, idx.ordinal_of(picks[2]), None, &out_rep, ArchiveLimits::default(), &cancel).unwrap();
        let rep_ms = t_r.elapsed().as_secs_f64() * 1000.0;

        let ext_dir = dir.path().join(format!("be_{label}"));
        let t_e = Instant::now();
        let (done, _, failed) = extract_native(path, fmt, &fp, &ext_dir, None, None, ArchiveLimits::default(), &cancel, &|_, _| {}).unwrap();
        let ext_ms = t_e.elapsed().as_secs_f64() * 1000.0;
        assert!(done >= count && failed == 0, "{label}: done={done} count={count} failed={failed}");
        assert_eq!(fs::read(ext_dir.join(&owned[0].0)).unwrap(), owned[0].1);
        assert_eq!(fs::read(ext_dir.join(&owned[count - 1].0)).unwrap(), owned[count - 1].1);
        let mb = (count * 4096) as f64 / (1024.0 * 1024.0);
        let mbps = mb / (ext_ms / 1000.0).max(0.0001);
        println!(
            "BENCH_IO fmt={label} files={count} done={done} list_ms={list_ms:.2} peek_first={:.2}ms peek_mid={:.2}ms peek_last={:.2}ms peek_rep={rep_ms:.2}ms extract_ms={ext_ms:.2} ({mbps:.1} MiB/s)",
            peek_ms[0], peek_ms[1], peek_ms[2]
        );
    };

    let zip_p = dir.path().join("bench.zip");
    fs::write(&zip_p, make_zip(&refs)).unwrap();
    bench_format("ZIP", &zip_p, ArchiveFormat::Zip);

    let tgz_p = dir.path().join("bench.tar.gz");
    fs::write(&tgz_p, make_gzip_bytes(&make_tar_bytes(&refs))).unwrap();
    bench_format("TAR_GZ", &tgz_p, ArchiveFormat::TarGz);

    if let Some(sz) = system_sevenz() {
        let tree = dir.path().join("bench_src");
        for (rel, data) in &owned {
            let full = tree.join(rel);
            fs::create_dir_all(full.parent().unwrap()).unwrap();
            fs::write(full, data).unwrap();
        }
        let sz_p = dir.path().join("bench.7z");
        let o = run_7z(&sz, &["a", "-t7z", sz_p.to_str().unwrap(), &format!("{}\\*", tree.display())]);
        assert!(o.status.success(), "bench 7z create failed");
        bench_format("7Z", &sz_p, ArchiveFormat::SevenZ);
    }
}
