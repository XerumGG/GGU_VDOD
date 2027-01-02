use std::collections::{HashMap, HashSet};
use std::fs::{self, File};
use std::io::{BufReader, Cursor, Read, Seek, SeekFrom, Write};
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

use base64::Engine as _;
use bzip2_rs::DecoderReader as Bz2Decoder;
use flate2::read::GzDecoder;
use ruzstd::decoding::StreamingDecoder as ZstdDecoder;
use sevenz_rust2::{ArchiveReader as SevenZReader, EntryDecision, Password as SevenZPassword};
use zip::result::ZipError;
use zip::ZipArchive;

use crate::archive::index::{ArchiveIndex, RawArchiveEntry};
use crate::archive::safety::{
    create_safe_parent_dirs, is_unix_special_mode, make_staging_path, open_source_file,
    publish_no_clobber, read_bounded_bytes, sanitize_archive_rel_path, stream_to_staged_file,
    ArchiveLimits, DestinationCollisionGuard, SourceFingerprint, TempPartGuard,
};
use crate::archive::sevenzip::{days_from_civil, format_unix_timestamp};
use crate::error::{Result, ViewerError};
use crate::sniff::ArchiveFormat;

/// Maximum decompressed bytes for a single stream inside an archive index/parse safety fallback.
const MAX_INDEX_DECOMPRESS_TEMP: u64 = 4 * 1024 * 1024 * 1024;
/// Maximum allowed sparse gap when decoding Intel HEX (64 MiB).
const MAX_IHEX_SPAN_BYTES: u64 = 64 * 1024 * 1024;

/// List any Layer A archive natively (zero open file handles retained after return).
pub fn list_native(
    path: &Path,
    format: ArchiveFormat,
    password: Option<&str>,
    cancel: &AtomicBool,
) -> Result<(ArchiveIndex, SourceFingerprint)> {
    let fp = SourceFingerprint::capture(path)?;
    if cancel.load(Ordering::Relaxed) {
        return Err(ViewerError::Cancelled);
    }
    let idx = match format {
        ArchiveFormat::Zip
        | ArchiveFormat::Sb3
        | ArchiveFormat::Jar
        | ArchiveFormat::Apk
        | ArchiveFormat::Gmd2
        | ArchiveFormat::BrArchive => list_zip(path, cancel)?,
        ArchiveFormat::Tar
        | ArchiveFormat::Cbt
        | ArchiveFormat::TarGz
        | ArchiveFormat::TarBz2
        | ArchiveFormat::TarXz
        | ArchiveFormat::TarZst => list_tar_family(path, format, cancel)?,
        ArchiveFormat::Gz
        | ArchiveFormat::Bz2
        | ArchiveFormat::Xz
        | ArchiveFormat::Zst
        | ArchiveFormat::Lzma => list_single_stream(path, format)?,
        ArchiveFormat::SevenZ | ArchiveFormat::Cb7 => list_7z(path, password, cancel)?,
        ArchiveFormat::Ar => list_ar(path, cancel)?,
        ArchiveFormat::Cpio => list_cpio(path, cancel)?,
        ArchiveFormat::Wad => list_wad(path, cancel)?,
        ArchiveFormat::B64 => list_b64(path)?,
        ArchiveFormat::IHex => list_ihex(path)?,
        _ => {
            return Err(ViewerError::NeedsOptionalBackend("7zip".into()));
        }
    };
    Ok((idx, fp))
}

/// Peek a single member (by ordinal) from a Layer A archive directly to `dest_path`.
#[allow(clippy::too_many_arguments)]
pub fn peek_native_entry(
    path: &Path,
    format: ArchiveFormat,
    source_fp: &SourceFingerprint,
    ordinal: usize,
    password: Option<&str>,
    dest_path: &Path,
    limits: ArchiveLimits,
    cancel: &AtomicBool,
) -> Result<u64> {
    source_fp.verify(path)?;
    if cancel.load(Ordering::Relaxed) {
        return Err(ViewerError::Cancelled);
    }
    let stage_dir = dest_path.parent().unwrap_or_else(|| Path::new("."));
    fs::create_dir_all(stage_dir)?;

    let (guard, bytes) = match format {
        ArchiveFormat::Zip
        | ArchiveFormat::Sb3
        | ArchiveFormat::Jar
        | ArchiveFormat::Apk
        | ArchiveFormat::Gmd2
        | ArchiveFormat::BrArchive => {
            peek_zip(path, ordinal, password, stage_dir, limits, cancel)?
        }
        ArchiveFormat::Tar
        | ArchiveFormat::Cbt
        | ArchiveFormat::TarGz
        | ArchiveFormat::TarBz2
        | ArchiveFormat::TarXz
        | ArchiveFormat::TarZst => peek_tar(path, format, ordinal, stage_dir, limits, cancel)?,
        ArchiveFormat::Gz
        | ArchiveFormat::Bz2
        | ArchiveFormat::Xz
        | ArchiveFormat::Zst
        | ArchiveFormat::Lzma => peek_single_stream(path, format, stage_dir, limits, cancel)?,
        ArchiveFormat::SevenZ | ArchiveFormat::Cb7 => {
            peek_7z(path, ordinal, password, stage_dir, limits, cancel)?
        }
        ArchiveFormat::Ar => peek_ar(path, ordinal, stage_dir, limits, cancel)?,
        ArchiveFormat::Cpio => peek_cpio(path, ordinal, stage_dir, limits, cancel)?,
        ArchiveFormat::Wad => peek_wad(path, ordinal, stage_dir, limits, cancel)?,
        ArchiveFormat::B64 => peek_b64(path, stage_dir, limits, cancel)?,
        ArchiveFormat::IHex => peek_ihex(path, stage_dir, limits, cancel)?,
        _ => return Err(ViewerError::NeedsOptionalBackend("7zip".into())),
    };

    if dest_path.exists() {
        let _ = fs::remove_file(dest_path);
    }
    publish_no_clobber(guard, dest_path)?;
    Ok(bytes)
}

/// Extract selected ordinals (or all if `None`) from a Layer A archive into `dest_dir`.
/// Returns `(extracted_count, skipped_count, failed_count)`.
#[allow(clippy::too_many_arguments)]
pub fn extract_native(
    path: &Path,
    format: ArchiveFormat,
    source_fp: &SourceFingerprint,
    dest_dir: &Path,
    selected_ordinals: Option<&HashSet<usize>>,
    password: Option<&str>,
    limits: ArchiveLimits,
    cancel: &AtomicBool,
    on_progress: &dyn Fn(usize, usize),
) -> Result<(usize, usize, usize)> {
    source_fp.verify(path)?;
    crate::archive::safety::reject_link_or_reparse(dest_dir)?;
    fs::create_dir_all(dest_dir)?;

    match format {
        ArchiveFormat::Zip
        | ArchiveFormat::Sb3
        | ArchiveFormat::Jar
        | ArchiveFormat::Apk
        | ArchiveFormat::Gmd2
        | ArchiveFormat::BrArchive => extract_zip(
            path,
            dest_dir,
            selected_ordinals,
            password,
            limits,
            cancel,
            on_progress,
        ),
        ArchiveFormat::Tar
        | ArchiveFormat::Cbt
        | ArchiveFormat::TarGz
        | ArchiveFormat::TarBz2
        | ArchiveFormat::TarXz
        | ArchiveFormat::TarZst => extract_tar(
            path,
            format,
            dest_dir,
            selected_ordinals,
            limits,
            cancel,
            on_progress,
        ),
        ArchiveFormat::Gz
        | ArchiveFormat::Bz2
        | ArchiveFormat::Xz
        | ArchiveFormat::Zst
        | ArchiveFormat::Lzma => extract_single_stream(path, format, dest_dir, limits, cancel),
        ArchiveFormat::SevenZ | ArchiveFormat::Cb7 => extract_7z(
            path,
            dest_dir,
            selected_ordinals,
            password,
            limits,
            cancel,
            on_progress,
        ),
        ArchiveFormat::Ar => extract_ar(path, dest_dir, selected_ordinals, limits, cancel, on_progress),
        ArchiveFormat::Cpio => {
            extract_cpio(path, dest_dir, selected_ordinals, limits, cancel, on_progress)
        }
        ArchiveFormat::Wad => {
            extract_wad(path, dest_dir, selected_ordinals, limits, cancel, on_progress)
        }
        ArchiveFormat::B64 => extract_b64(path, dest_dir, limits, cancel),
        ArchiveFormat::IHex => extract_ihex(path, dest_dir, limits, cancel),
        _ => Err(ViewerError::NeedsOptionalBackend("7zip".into())),
    }
}

// ============================================================================
// ZIP Family (zip, sb3, jar, apk, gmd2, brarchive)
// ============================================================================

struct ZipCdEntry {
    ordinal: usize,
    raw_name: String,
    is_dir: bool,
    method: u16,
    encrypted: bool,
    crc32: u32,
    compressed_size: u64,
    uncompressed_size: u64,
    local_header_offset: u64,
    dos_time: u16,
    dos_date: u16,
    unix_mode: Option<u32>,
}

fn parse_zip_cd_entries(path: &Path) -> Result<Vec<ZipCdEntry>> {
    let mut f = open_source_file(path)?;
    let file_len = f.metadata()?.len();
    if file_len < 22 {
        return Err(ViewerError::CorruptArchive("ZIP file smaller than EOCD".into()));
    }
    let tail_len = file_len.min(65_557);
    let tail_start = file_len - tail_len;
    f.seek(SeekFrom::Start(tail_start))?;
    let mut tail = vec![0u8; tail_len as usize];
    f.read_exact(&mut tail)?;

    // Locate EOCD signature `PK\x05\x06` from the end, respecting the comment length field.
    let mut eocd_rel = None;
    for i in (0..=tail.len().saturating_sub(22)).rev() {
        if &tail[i..i + 4] == b"PK\x05\x06" {
            let comment_len = u16::from_le_bytes([tail[i + 20], tail[i + 21]]) as usize;
            if i + 22 + comment_len == tail.len() {
                eocd_rel = Some(i);
                break;
            }
            if eocd_rel.is_none() {
                eocd_rel = Some(i);
            }
        }
    }
    let eocd_rel = eocd_rel
        .ok_or_else(|| ViewerError::CorruptArchive("ZIP EOCD signature not found".into()))?;
    let eocd = &tail[eocd_rel..];
    let eocd_abs = tail_start + eocd_rel as u64;

    let mut total_entries = u16::from_le_bytes([eocd[10], eocd[11]]) as u64;
    let mut cd_size = u32::from_le_bytes([eocd[12], eocd[13], eocd[14], eocd[15]]) as u64;
    let mut cd_offset = u32::from_le_bytes([eocd[16], eocd[17], eocd[18], eocd[19]]) as u64;

    // Handle ZIP64 EOCD locator (`PK\x06\x07`) immediately before EOCD when sentinel fields appear.
    if (total_entries == 0xFFFF || cd_size == 0xFFFF_FFFF || cd_offset == 0xFFFF_FFFF)
        && eocd_abs >= 20
    {
        f.seek(SeekFrom::Start(eocd_abs - 20))?;
        let mut loc = [0u8; 20];
        f.read_exact(&mut loc)?;
        if &loc[0..4] == b"PK\x06\x07" {
            let z64_off = u64::from_le_bytes(loc[8..16].try_into().expect("8 bytes"));
            if z64_off.checked_add(56).is_some_and(|e| e <= file_len) {
                f.seek(SeekFrom::Start(z64_off))?;
                let mut z64 = [0u8; 56];
                f.read_exact(&mut z64)?;
                if &z64[0..4] == b"PK\x06\x06" {
                    total_entries = u64::from_le_bytes(z64[32..40].try_into().expect("8 bytes"));
                    cd_size = u64::from_le_bytes(z64[40..48].try_into().expect("8 bytes"));
                    cd_offset = u64::from_le_bytes(z64[48..56].try_into().expect("8 bytes"));
                }
            }
        }
    }

    let cd_end = cd_offset
        .checked_add(cd_size)
        .ok_or_else(|| ViewerError::CorruptArchive("ZIP central directory overflow".into()))?;
    if cd_end > file_len {
        return Err(ViewerError::CorruptArchive(
            "ZIP central directory extends past EOF".into(),
        ));
    }

    let mut pos = cd_offset;
    let mut entries = Vec::with_capacity((total_entries as usize).min(1_000_000));
    let mut hdr = [0u8; 46];
    for ordinal in 0..total_entries {
        if pos.checked_add(46).is_none_or(|e| e > cd_end) {
            break;
        }
        f.seek(SeekFrom::Start(pos))?;
        f.read_exact(&mut hdr)?;
        if &hdr[0..4] != b"PK\x01\x02" {
            return Err(ViewerError::CorruptArchive(format!(
                "invalid ZIP central directory signature at offset {pos}"
            )));
        }
        let version_made_by = u16::from_le_bytes([hdr[4], hdr[5]]);
        let gp_flags = u16::from_le_bytes([hdr[8], hdr[9]]);
        let method = u16::from_le_bytes([hdr[10], hdr[11]]);
        let dos_time = u16::from_le_bytes([hdr[12], hdr[13]]);
        let dos_date = u16::from_le_bytes([hdr[14], hdr[15]]);
        let crc32 = u32::from_le_bytes([hdr[16], hdr[17], hdr[18], hdr[19]]);
        let mut comp_sz = u32::from_le_bytes([hdr[20], hdr[21], hdr[22], hdr[23]]) as u64;
        let mut uncomp_sz = u32::from_le_bytes([hdr[24], hdr[25], hdr[26], hdr[27]]) as u64;
        let name_len = u16::from_le_bytes([hdr[28], hdr[29]]) as u64;
        let extra_len = u16::from_le_bytes([hdr[30], hdr[31]]) as u64;
        let comment_len = u16::from_le_bytes([hdr[32], hdr[33]]) as u64;
        let ext_attr = u32::from_le_bytes([hdr[38], hdr[39], hdr[40], hdr[41]]);
        let mut lfh_off = u32::from_le_bytes([hdr[42], hdr[43], hdr[44], hdr[45]]) as u64;

        let var_len = name_len + extra_len + comment_len;
        let next_pos = pos
            .checked_add(46)
            .and_then(|v| v.checked_add(var_len))
            .ok_or_else(|| ViewerError::CorruptArchive("ZIP CD entry overflow".into()))?;
        if next_pos > cd_end {
            return Err(ViewerError::CorruptArchive("truncated ZIP CD entry".into()));
        }

        let mut name_buf = vec![0u8; name_len as usize];
        f.read_exact(&mut name_buf)?;
        let raw_name = if gp_flags & 0x0800 != 0 {
            String::from_utf8_lossy(&name_buf).into_owned()
        } else {
            String::from_utf8(name_buf.clone())
                .unwrap_or_else(|_| name_buf.iter().map(|&b| b as char).collect())
        };

        if extra_len > 0 {
            let mut extra = vec![0u8; extra_len as usize];
            f.read_exact(&mut extra)?;
            apply_zip64_extra(&extra, &mut uncomp_sz, &mut comp_sz, &mut lfh_off);
        }

        let unix_mode = ((version_made_by >> 8) == 3).then_some(ext_attr >> 16);
        let is_dir = raw_name.ends_with('/') || raw_name.ends_with('\\');
        entries.push(ZipCdEntry {
            ordinal: ordinal as usize,
            raw_name,
            is_dir,
            method,
            encrypted: gp_flags & 0x0001 != 0,
            crc32,
            compressed_size: comp_sz,
            uncompressed_size: uncomp_sz,
            local_header_offset: lfh_off,
            dos_time,
            dos_date,
            unix_mode,
        });
        pos = next_pos;
    }
    Ok(entries)
}

fn apply_zip64_extra(extra: &[u8], uncomp_sz: &mut u64, comp_sz: &mut u64, lfh_off: &mut u64) {
    let mut i = 0usize;
    while i + 4 <= extra.len() {
        let tag = u16::from_le_bytes([extra[i], extra[i + 1]]);
        let len = u16::from_le_bytes([extra[i + 2], extra[i + 3]]) as usize;
        i += 4;
        if i + len > extra.len() {
            break;
        }
        if tag == 0x0001 {
            let data = &extra[i..i + len];
            let mut cur = 0usize;
            if *uncomp_sz == 0xFFFF_FFFF && cur + 8 <= data.len() {
                *uncomp_sz = u64::from_le_bytes(data[cur..cur + 8].try_into().expect("8 bytes"));
                cur += 8;
            }
            if *comp_sz == 0xFFFF_FFFF && cur + 8 <= data.len() {
                *comp_sz = u64::from_le_bytes(data[cur..cur + 8].try_into().expect("8 bytes"));
                cur += 8;
            }
            if *lfh_off == 0xFFFF_FFFF && cur + 8 <= data.len() {
                *lfh_off = u64::from_le_bytes(data[cur..cur + 8].try_into().expect("8 bytes"));
            }
            break;
        }
        i += len;
    }
}

fn zip_dos_datetime(dos_date: u16, dos_time: u16) -> (Option<String>, Option<i64>) {
    if dos_date == 0 {
        return (None, None);
    }
    let year = 1980 + i64::from((dos_date >> 9) & 0x7F);
    let month = u32::from((dos_date >> 5) & 0x0F).clamp(1, 12);
    let day = u32::from(dos_date & 0x1F).clamp(1, 31);
    let hour = u32::from((dos_time >> 11) & 0x1F).min(23);
    let minute = u32::from((dos_time >> 5) & 0x3F).min(59);
    let second = u32::from((dos_time & 0x1F) * 2).min(59);
    let text = format!("{year:04}-{month:02}-{day:02} {hour:02}:{minute:02}:{second:02}");
    let unix = days_from_civil(year, month, day) * 86_400
        + i64::from(hour) * 3_600
        + i64::from(minute) * 60
        + i64::from(second);
    (Some(text), Some(unix))
}

fn zip_method_label(method: u16) -> String {
    match method {
        0 => "Stored".to_string(),
        8 => "Deflated".to_string(),
        9 => "Deflate64".to_string(),
        12 => "BZip2".to_string(),
        14 => "LZMA".to_string(),
        93 => "Zstd".to_string(),
        99 => "Aes".to_string(),
        other => format!("Method({other})"),
    }
}

fn open_zip_cd_stream(path: &Path, cd: &ZipCdEntry) -> Result<Box<dyn Read>> {
    let mut f = open_source_file(path)?;
    let file_len = f.metadata()?.len();
    if cd.local_header_offset.checked_add(30).is_none_or(|e| e > file_len) {
        return Err(ViewerError::CorruptArchive(
            "ZIP local header offset out of bounds".into(),
        ));
    }
    f.seek(SeekFrom::Start(cd.local_header_offset))?;
    let mut lfh = [0u8; 30];
    f.read_exact(&mut lfh)?;
    if &lfh[0..4] != b"PK\x03\x04" {
        return Err(ViewerError::CorruptArchive(
            "invalid ZIP local file header signature".into(),
        ));
    }
    let name_len = u16::from_le_bytes([lfh[26], lfh[27]]) as u64;
    let extra_len = u16::from_le_bytes([lfh[28], lfh[29]]) as u64;
    let data_start = cd
        .local_header_offset
        .checked_add(30)
        .and_then(|v| v.checked_add(name_len))
        .and_then(|v| v.checked_add(extra_len))
        .ok_or_else(|| ViewerError::CorruptArchive("ZIP data offset overflow".into()))?;
    let data_end = data_start
        .checked_add(cd.compressed_size)
        .ok_or_else(|| ViewerError::CorruptArchive("ZIP data end overflow".into()))?;
    if data_end > file_len {
        return Err(ViewerError::CorruptArchive(
            "ZIP member payload extends past EOF".into(),
        ));
    }
    f.seek(SeekFrom::Start(data_start))?;
    let limited = f.take(cd.compressed_size);
    match cd.method {
        0 => Ok(Box::new(limited)),
        8 => Ok(Box::new(flate2::read::DeflateDecoder::new(limited))),
        other => Err(ViewerError::UnsupportedCodec(format!(
            "ZIP compression method {other} unsupported in ordinal reader"
        ))),
    }
}

fn list_zip(path: &Path, cancel: &AtomicBool) -> Result<ArchiveIndex> {
    if let Ok(cd_entries) = parse_zip_cd_entries(path) {
        let mut raw_entries = Vec::with_capacity(cd_entries.len());
        for cd in cd_entries {
            if cancel.load(Ordering::Relaxed) {
                return Err(ViewerError::Cancelled);
            }
            let is_link = cd.unix_mode.is_some_and(is_unix_special_mode);
            let (modified, modified_unix) = zip_dos_datetime(cd.dos_date, cd.dos_time);
            raw_entries.push(RawArchiveEntry {
                ordinal: cd.ordinal,
                raw_path: cd.raw_name,
                is_dir: cd.is_dir,
                uncompressed_size: (!cd.is_dir).then_some(cd.uncompressed_size),
                packed_size: (!cd.is_dir).then_some(cd.compressed_size),
                modified,
                modified_unix,
                crc32: (!cd.is_dir).then_some(cd.crc32),
                method: Some(zip_method_label(cd.method)),
                encrypted: cd.encrypted,
                is_link,
                is_solid_shared: false,
                unix_mode: cd.unix_mode,
                block_index: None,
                header_bytes: None,
            });
        }
        return Ok(ArchiveIndex::build(raw_entries, false, None));
    }

    // Fallback to `zip::ZipArchive` for exotic ZIP variants our minimal CD parser declines.
    let file = open_source_file(path)?;
    let mut archive = ZipArchive::new(file).map_err(map_zip_err)?;
    let mut raw_entries = Vec::with_capacity(archive.len());
    for i in 0..archive.len() {
        if cancel.load(Ordering::Relaxed) {
            return Err(ViewerError::Cancelled);
        }
        let entry = archive.by_index_raw(i).map_err(map_zip_err)?;
        let raw_name = entry.name().to_string();
        let unix_mode = entry.unix_mode();
        let is_link = unix_mode.is_some_and(is_unix_special_mode);
        let is_dir = entry.is_dir() || raw_name.ends_with('/');
        let modified = entry.last_modified().map(|dt| {
            format!(
                "{:04}-{:02}-{:02} {:02}:{:02}:{:02}",
                dt.year(),
                dt.month(),
                dt.day(),
                dt.hour(),
                dt.minute(),
                dt.second()
            )
        });
        let modified_unix = entry.last_modified().map(|dt| {
            days_from_civil(dt.year() as i64, dt.month() as u32, dt.day() as u32) * 86_400
                + i64::from(dt.hour()) * 3_600
                + i64::from(dt.minute()) * 60
                + i64::from(dt.second())
        });
        let method = Some(format!("{:?}", entry.compression()));
        raw_entries.push(RawArchiveEntry {
            ordinal: i,
            raw_path: raw_name,
            is_dir,
            uncompressed_size: (!is_dir).then_some(entry.size()),
            packed_size: (!is_dir).then_some(entry.compressed_size()),
            modified,
            modified_unix,
            crc32: (!is_dir).then_some(entry.crc32()),
            method,
            encrypted: entry.encrypted(),
            is_link,
            is_solid_shared: false,
            unix_mode,
            block_index: None,
            header_bytes: None,
        });
    }
    drop(archive);
    Ok(ArchiveIndex::build(raw_entries, false, None))
}

fn peek_zip(
    path: &Path,
    ordinal: usize,
    password: Option<&str>,
    stage_dir: &Path,
    limits: ArchiveLimits,
    cancel: &AtomicBool,
) -> Result<(TempPartGuard, u64)> {
    // Use our ordinal-addressed CD parser first so duplicate ZIP filenames resolve deterministically!
    if let Ok(cd_entries) = parse_zip_cd_entries(path) {
        let Some(cd) = cd_entries.get(ordinal) else {
            return Err(ViewerError::CorruptArchive(format!(
                "ZIP member ordinal {ordinal} out of range"
            )));
        };
        if cd.is_dir {
            return Err(ViewerError::DecodeError("cannot peek a directory".into()));
        }
        if cd.unix_mode.is_some_and(is_unix_special_mode) {
            return Err(ViewerError::UnsafeArchivePath(
                "refusing to peek symlink/special ZIP entry".into(),
            ));
        }
        if !cd.encrypted && matches!(cd.method, 0 | 8) {
            let mut stream = open_zip_cd_stream(path, cd)?;
            let mut total = 0u64;
            let (guard, stats) = stream_to_staged_file(
                &mut stream,
                stage_dir,
                limits.peek_max_bytes,
                &mut total,
                limits.peek_max_bytes,
                Some(cd.crc32),
                None,
                cancel,
            )?;
            return Ok((guard, stats.bytes_written));
        }
        // Encrypted or exotic method: delegate to `zip::ZipArchive` if the name is unambiguous.
        let dup_count = cd_entries.iter().filter(|e| e.raw_name == cd.raw_name).count();
        if dup_count > 1 {
            return Err(ViewerError::UnsupportedCodec(format!(
                "encrypted/exotic duplicate ZIP member '{}' requires 7-Zip",
                cd.raw_name
            )));
        }
        let target_name = cd.raw_name.clone();
        let expected_crc = cd.crc32;
        let encrypted = cd.encrypted;
        let file = open_source_file(path)?;
        let mut archive = ZipArchive::new(file).map_err(map_zip_err)?;
        let mut entry = if encrypted {
            let pw = password.ok_or(ViewerError::PasswordRequired)?;
            archive
                .by_name_decrypt(&target_name, pw.as_bytes())
                .map_err(|e| map_zip_decrypt_err(e, true))?
        } else {
            archive.by_name(&target_name).map_err(map_zip_err)?
        };
        let mut total = 0u64;
        let (guard, stats) = stream_to_staged_file(
            &mut entry,
            stage_dir,
            limits.peek_max_bytes,
            &mut total,
            limits.peek_max_bytes,
            if encrypted { None } else { Some(expected_crc) },
            None,
            cancel,
        )?;
        return Ok((guard, stats.bytes_written));
    }

    let file = open_source_file(path)?;
    let mut archive = ZipArchive::new(file).map_err(map_zip_err)?;
    if ordinal >= archive.len() {
        return Err(ViewerError::CorruptArchive(format!(
            "ZIP member ordinal {ordinal} out of range"
        )));
    }
    let meta_info = {
        let raw = archive.by_index_raw(ordinal).map_err(map_zip_err)?;
        if raw.is_dir() {
            return Err(ViewerError::DecodeError("cannot peek a directory".into()));
        }
        if raw.unix_mode().is_some_and(is_unix_special_mode) {
            return Err(ViewerError::UnsafeArchivePath(
                "refusing to peek symlink/special ZIP entry".into(),
            ));
        }
        (raw.encrypted(), raw.crc32(), raw.size())
    };
    let (encrypted, expected_crc, _declared_size) = meta_info;
    let mut entry = if encrypted {
        let pw = password.ok_or(ViewerError::PasswordRequired)?;
        archive
            .by_index_decrypt(ordinal, pw.as_bytes())
            .map_err(|e| map_zip_decrypt_err(e, true))?
    } else {
        archive.by_index(ordinal).map_err(map_zip_err)?
    };
    let mut total = 0u64;
    let (guard, stats) = stream_to_staged_file(
        &mut entry,
        stage_dir,
        limits.peek_max_bytes,
        &mut total,
        limits.peek_max_bytes,
        if encrypted { None } else { Some(expected_crc) },
        None,
        cancel,
    )?;
    Ok((guard, stats.bytes_written))
}

fn extract_zip(
    path: &Path,
    dest_dir: &Path,
    selected: Option<&HashSet<usize>>,
    password: Option<&str>,
    limits: ArchiveLimits,
    cancel: &AtomicBool,
    on_progress: &dyn Fn(usize, usize),
) -> Result<(usize, usize, usize)> {
    // Use our ordinal-preserving CD parser when available so duplicate names never silently drop
    // earlier entries before collision checks run.
    if let Ok(cd_entries) = parse_zip_cd_entries(path) {
        let mut collision = DestinationCollisionGuard::new();
        let mut plan: Vec<(&ZipCdEntry, std::path::PathBuf)> = Vec::new();
        let mut skipped = 0usize;
        for cd in &cd_entries {
            if selected.is_some_and(|s| !s.contains(&cd.ordinal)) {
                continue;
            }
            if cd.unix_mode.is_some_and(is_unix_special_mode) {
                skipped += 1;
                continue;
            }
            let rel = sanitize_archive_rel_path(cd.raw_name.trim_end_matches(['/', '\\']))?;
            collision.register(&rel, cd.is_dir)?;
            plan.push((cd, rel));
        }

        let needs_zip_crate = plan
            .iter()
            .any(|(cd, _)| !cd.is_dir && (cd.encrypted || !matches!(cd.method, 0 | 8)));
        if !needs_zip_crate {
            let mut done = 0usize;
            let mut total_written = 0u64;
            let total_count = plan.len();
            for (idx, (cd, rel)) in plan.into_iter().enumerate() {
                if cancel.load(Ordering::Relaxed) {
                    return Err(ViewerError::Cancelled);
                }
                if cd.is_dir {
                    let dir_path = dest_dir.join(&rel);
                    crate::archive::safety::reject_link_or_reparse(&dir_path)?;
                    fs::create_dir_all(&dir_path)?;
                } else {
                    let final_path = create_safe_parent_dirs(dest_dir, &rel)?;
                    let stage_dir = final_path.parent().unwrap_or(dest_dir);
                    let mut stream = open_zip_cd_stream(path, cd)?;
                    let (guard, _stats) = stream_to_staged_file(
                        &mut stream,
                        stage_dir,
                        limits.extract_max_total_bytes,
                        &mut total_written,
                        limits.extract_max_total_bytes,
                        Some(cd.crc32),
                        None,
                        cancel,
                    )?;
                    publish_no_clobber(guard, &final_path)?;
                }
                done += 1;
                on_progress(idx + 1, total_count);
            }
            return Ok((done, skipped, 0));
        }
    }

    let file = open_source_file(path)?;
    let mut archive = ZipArchive::new(file).map_err(map_zip_err)?;
    let total_entries = archive.len();
    let targets: Vec<usize> = (0..total_entries)
        .filter(|i| selected.is_none_or(|s| s.contains(i)))
        .collect();

    // First validate all selected entry paths & collisions before extracting anything.
    let mut collision = DestinationCollisionGuard::new();
    let mut plan: Vec<(usize, std::path::PathBuf, bool, bool, u32)> = Vec::new();
    let mut skipped = 0usize;
    for ord in targets {
        let raw = archive.by_index_raw(ord).map_err(map_zip_err)?;
        let raw_name = raw.name().to_string();
        let is_dir = raw.is_dir() || raw_name.ends_with('/');
        if raw.unix_mode().is_some_and(is_unix_special_mode) {
            skipped += 1;
            continue;
        }
        let rel = sanitize_archive_rel_path(raw_name.trim_end_matches(['/', '\\']))?;
        collision.register(&rel, is_dir)?;
        plan.push((ord, rel, is_dir, raw.encrypted(), raw.crc32()));
    }

    let mut done = 0usize;
    let mut failed = 0usize;
    let mut total_written = 0u64;
    let total_count = plan.len();

    for (idx, (ord, rel, is_dir, encrypted, expected_crc)) in plan.into_iter().enumerate() {
        if cancel.load(Ordering::Relaxed) {
            return Err(ViewerError::Cancelled);
        }
        if is_dir {
            let dir_path = dest_dir.join(&rel);
            crate::archive::safety::reject_link_or_reparse(&dir_path)?;
            fs::create_dir_all(&dir_path)?;
            done += 1;
            on_progress(idx + 1, total_count);
            continue;
        }
        let final_path = create_safe_parent_dirs(dest_dir, &rel)?;
        let stage_dir = final_path.parent().unwrap_or(dest_dir);
        let entry_res = if encrypted {
            let pw = password.ok_or(ViewerError::PasswordRequired)?;
            archive
                .by_index_decrypt(ord, pw.as_bytes())
                .map_err(|e| map_zip_decrypt_err(e, true))
        } else {
            archive.by_index(ord).map_err(map_zip_err)
        };
        let mut entry = match entry_res {
            Ok(e) => e,
            Err(ViewerError::PasswordRequired | ViewerError::WrongPassword) => {
                return entry_res.map(|_| (0, 0, 0));
            }
            Err(ViewerError::UnsupportedCodec(msg)) => {
                return Err(ViewerError::UnsupportedCodec(msg));
            }
            Err(_) => {
                failed += 1;
                on_progress(idx + 1, total_count);
                continue;
            }
        };
        let (guard, _stats) = stream_to_staged_file(
            &mut entry,
            stage_dir,
            limits.extract_max_total_bytes,
            &mut total_written,
            limits.extract_max_total_bytes,
            if encrypted { None } else { Some(expected_crc) },
            None,
            cancel,
        )?;
        match publish_no_clobber(guard, &final_path) {
            Ok(()) => done += 1,
            Err(e) => return Err(e),
        }
        on_progress(idx + 1, total_count);
    }
    Ok((done, skipped, failed))
}

fn map_zip_err(err: ZipError) -> ViewerError {
    match err {
        ZipError::Io(e) => ViewerError::Io(e),
        ZipError::InvalidPassword => ViewerError::WrongPassword,
        ZipError::UnsupportedArchive(msg) => ViewerError::UnsupportedCodec(msg.to_string()),
        ZipError::InvalidArchive(msg) => ViewerError::CorruptArchive(msg.to_string()),
        ZipError::FileNotFound => ViewerError::CorruptArchive("ZIP member not found".into()),
        _ => ViewerError::CorruptArchive(err.to_string()),
    }
}

fn map_zip_decrypt_err(err: ZipError, password_supplied: bool) -> ViewerError {
    match err {
        ZipError::InvalidPassword => {
            if password_supplied {
                ViewerError::WrongPassword
            } else {
                ViewerError::PasswordRequired
            }
        }
        other => map_zip_err(other),
    }
}

// ============================================================================
// TAR Family (tar, cbt, tar.gz/tgz, tar.bz2/tbz2, tar.xz/txz, tar.zst/tzst)
// ============================================================================

/// Boxed multi-frame Zstd reader so skippable & concatenated frames seamlessly chain.
struct BoxedZstdReader {
    source: Option<Box<dyn Read>>,
    active: Option<ZstdDecoder<Box<dyn Read>, ruzstd::decoding::FrameDecoder>>,
}

impl BoxedZstdReader {
    fn new(source: Box<dyn Read>) -> Result<Self> {
        let dec = ZstdDecoder::new(source)
            .map_err(|e| ViewerError::CorruptArchive(format!("zstd header error: {e}")))?;
        Ok(Self {
            source: None,
            active: Some(dec),
        })
    }
}

impl Read for BoxedZstdReader {
    fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
        loop {
            if let Some(dec) = self.active.as_mut() {
                let n = dec.read(buf)?;
                if n > 0 {
                    return Ok(n);
                }
                let src = self.active.take().expect("active").into_inner();
                self.source = Some(src);
            }
            let mut src = match self.source.take() {
                Some(s) => s,
                None => return Ok(0),
            };
            let mut peek = [0u8; 4];
            let mut filled = 0;
            while filled < 4 {
                let n = src.read(&mut peek[filled..])?;
                if n == 0 {
                    break;
                }
                filled += n;
            }
            if filled == 0 {
                return Ok(0);
            }
            if filled < 4 {
                return Err(std::io::Error::new(
                    std::io::ErrorKind::UnexpectedEof,
                    "truncated trailing zstd frame",
                ));
            }
            let magic = u32::from_le_bytes(peek);
            if (0x184D_2A50..=0x184D_2A5F).contains(&magic) {
                let mut len_buf = [0u8; 4];
                src.read_exact(&mut len_buf)?;
                let skip_len = u32::from_le_bytes(len_buf) as u64;
                std::io::copy(&mut src.by_ref().take(skip_len), &mut std::io::sink())?;
                self.source = Some(src);
                continue;
            }
            let chained: Box<dyn Read> = Box::new(Cursor::new(peek).chain(src));
            let dec = ZstdDecoder::new(chained)
                .map_err(|e| std::io::Error::new(std::io::ErrorKind::InvalidData, e.to_string()))?;
            self.active = Some(dec);
        }
    }
}

fn list_tar_family(
    path: &Path,
    format: ArchiveFormat,
    cancel: &AtomicBool,
) -> Result<ArchiveIndex> {
    let (stream, _guard) =
        open_decompressed_stream_v2(path, format, MAX_INDEX_DECOMPRESS_TEMP, cancel)?;
    let mut archive = tar::Archive::new(stream);
    let mut raw_entries = Vec::new();
    let method = match format {
        ArchiveFormat::TarGz => Some("TAR+GZIP".to_string()),
        ArchiveFormat::TarBz2 => Some("TAR+BZIP2".to_string()),
        ArchiveFormat::TarXz => Some("TAR+XZ".to_string()),
        ArchiveFormat::TarZst => Some("TAR+ZSTD".to_string()),
        _ => Some("TAR".to_string()),
    };
    for (ordinal, entry_res) in archive
        .entries()
        .map_err(|e| ViewerError::CorruptArchive(format!("TAR error: {e}")))?
        .enumerate()
    {
        if cancel.load(Ordering::Relaxed) {
            return Err(ViewerError::Cancelled);
        }
        let entry =
            entry_res.map_err(|e| ViewerError::CorruptArchive(format!("TAR entry error: {e}")))?;
        let etype = entry.header().entry_type();
        let is_dir = etype.is_dir();
        let is_link = etype.is_symlink() || etype.is_hard_link();
        let path_cow = entry
            .path()
            .map_err(|e| ViewerError::CorruptArchive(format!("invalid TAR path: {e}")))?;
        let raw_path = path_cow.to_string_lossy().into_owned();
        let size = (!is_dir && !is_link).then_some(entry.size());
        let mtime = entry.header().mtime().ok().and_then(|t| i64::try_from(t).ok());
        let modified = mtime.map(format_unix_timestamp);
        let unix_mode = entry.header().mode().ok();
        raw_entries.push(RawArchiveEntry {
            ordinal,
            raw_path,
            is_dir,
            uncompressed_size: size,
            packed_size: None,
            modified,
            modified_unix: mtime,
            crc32: None,
            method: method.clone(),
            encrypted: false,
            is_link,
            is_solid_shared: format != ArchiveFormat::Tar && format != ArchiveFormat::Cbt,
            unix_mode,
            block_index: None,
            header_bytes: None,
        });
    }
    let packed_total = fs::metadata(path).ok().map(|m| m.len());
    let is_solid = format != ArchiveFormat::Tar && format != ArchiveFormat::Cbt;
    Ok(ArchiveIndex::build(raw_entries, is_solid, packed_total))
}

fn peek_tar(
    path: &Path,
    format: ArchiveFormat,
    ordinal: usize,
    stage_dir: &Path,
    limits: ArchiveLimits,
    cancel: &AtomicBool,
) -> Result<(TempPartGuard, u64)> {
    let (stream, _guard) =
        open_decompressed_stream_v2(path, format, limits.extract_max_total_bytes, cancel)?;
    let mut archive = tar::Archive::new(stream);
    for (idx, entry_res) in archive
        .entries()
        .map_err(|e| ViewerError::CorruptArchive(format!("TAR error: {e}")))?
        .enumerate()
    {
        if cancel.load(Ordering::Relaxed) {
            return Err(ViewerError::Cancelled);
        }
        let mut entry =
            entry_res.map_err(|e| ViewerError::CorruptArchive(format!("TAR entry error: {e}")))?;
        if idx != ordinal {
            continue;
        }
        let etype = entry.header().entry_type();
        if etype.is_dir() {
            return Err(ViewerError::DecodeError("cannot peek a directory".into()));
        }
        if etype.is_symlink() || etype.is_hard_link() || etype.is_fifo() || etype.is_block_special() || etype.is_character_special() {
            return Err(ViewerError::UnsafeArchivePath(
                "refusing to peek special TAR entry".into(),
            ));
        }
        let mut total = 0u64;
        let (guard, stats) = stream_to_staged_file(
            &mut entry,
            stage_dir,
            limits.peek_max_bytes,
            &mut total,
            limits.peek_max_bytes,
            None,
            None,
            cancel,
        )?;
        return Ok((guard, stats.bytes_written));
    }
    Err(ViewerError::CorruptArchive(format!(
        "TAR member ordinal {ordinal} not found"
    )))
}

/// Single sequential pass for grouped bulk extraction of `.tar` / `.tar.*`.
fn extract_tar(
    path: &Path,
    format: ArchiveFormat,
    dest_dir: &Path,
    selected: Option<&HashSet<usize>>,
    limits: ArchiveLimits,
    cancel: &AtomicBool,
    on_progress: &dyn Fn(usize, usize),
) -> Result<(usize, usize, usize)> {
    let (stream, _guard) =
        open_decompressed_stream_v2(path, format, limits.extract_max_total_bytes, cancel)?;
    let mut archive = tar::Archive::new(stream);
    let mut collision = DestinationCollisionGuard::new();
    let mut done = 0usize;
    let mut skipped = 0usize;
    let failed = 0usize;
    let mut total_written = 0u64;
    let expected_total = selected.map(|s| s.len()).unwrap_or(0);

    for (idx, entry_res) in archive
        .entries()
        .map_err(|e| ViewerError::CorruptArchive(format!("TAR error: {e}")))?
        .enumerate()
    {
        if cancel.load(Ordering::Relaxed) {
            return Err(ViewerError::Cancelled);
        }
        let mut entry =
            entry_res.map_err(|e| ViewerError::CorruptArchive(format!("TAR entry error: {e}")))?;
        if let Some(sel) = selected {
            if !sel.contains(&idx) {
                continue;
            }
        }
        let etype = entry.header().entry_type();
        if etype.is_symlink()
            || etype.is_hard_link()
            || etype.is_fifo()
            || etype.is_block_special()
            || etype.is_character_special()
        {
            skipped += 1;
            continue;
        }
        let raw_path = entry
            .path()
            .map_err(|e| ViewerError::CorruptArchive(format!("invalid TAR path: {e}")))?
            .to_string_lossy()
            .into_owned();
        let is_dir = etype.is_dir();
        if is_dir && raw_path.trim_matches(['/', '\\', '.']).is_empty() {
            continue;
        }
        let rel = sanitize_archive_rel_path(raw_path.trim_end_matches(['/', '\\']))?;
        collision.register(&rel, is_dir)?;
        if is_dir {
            let dir_path = dest_dir.join(&rel);
            crate::archive::safety::reject_link_or_reparse(&dir_path)?;
            fs::create_dir_all(&dir_path)?;
            done += 1;
        } else {
            let final_path = create_safe_parent_dirs(dest_dir, &rel)?;
            let stage_dir = final_path.parent().unwrap_or(dest_dir);
            let (guard, _stats) = stream_to_staged_file(
                &mut entry,
                stage_dir,
                limits.extract_max_total_bytes,
                &mut total_written,
                limits.extract_max_total_bytes,
                None,
                None,
                cancel,
            )?;
            publish_no_clobber(guard, &final_path)?;
            done += 1;
        }
        on_progress(done, expected_total.max(done));
    }
    Ok((done, skipped, failed))
}

fn open_decompressed_stream_v2(
    path: &Path,
    format: ArchiveFormat,
    max_bytes: u64,
    cancel: &AtomicBool,
) -> Result<(Box<dyn Read>, Option<TempPartGuard>)> {
    match format {
        ArchiveFormat::Tar | ArchiveFormat::Cbt => {
            let file = open_source_file(path)?;
            Ok((Box::new(BufReader::new(file)), None))
        }
        ArchiveFormat::TarGz | ArchiveFormat::Gz => {
            let file = open_source_file(path)?;
            Ok((Box::new(GzDecoder::new(BufReader::new(file))), None))
        }
        ArchiveFormat::TarBz2 | ArchiveFormat::Bz2 => {
            let file = open_source_file(path)?;
            Ok((Box::new(Bz2Decoder::new(BufReader::new(file))), None))
        }
        ArchiveFormat::TarZst | ArchiveFormat::Zst => {
            let file = open_source_file(path)?;
            let reader = BoxedZstdReader::new(Box::new(BufReader::new(file)))?;
            Ok((Box::new(reader), None))
        }
        ArchiveFormat::TarXz | ArchiveFormat::Xz | ArchiveFormat::Lzma => {
            let file = open_source_file(path)?;
            let stage_dir = std::env::temp_dir().join("ggu_viewer_archive_peek");
            fs::create_dir_all(&stage_dir)?;
            let tmp = make_staging_path(&stage_dir, "lzma");
            let out_file = fs::File::create(&tmp)?;
            let guard = TempPartGuard::new(tmp.clone());
            let mut written = 0u64;
            let mut exceeded = false;
            let mut sink = CheckedSink {
                inner: out_file,
                written: &mut written,
                max_bytes,
                exceeded: &mut exceeded,
                cancel,
            };
            let mut br = BufReader::new(file);
            let res = if format == ArchiveFormat::Lzma {
                lzma_rs::lzma_decompress(&mut br, &mut sink)
            } else {
                lzma_rs::xz_decompress(&mut br, &mut sink)
            };
            res.map_err(|e| {
                if cancel.load(Ordering::Relaxed) {
                    ViewerError::Cancelled
                } else if *sink.exceeded {
                    ViewerError::LimitExceeded(format!(
                        "decompressed stream exceeded {max_bytes} bytes"
                    ))
                } else {
                    ViewerError::CorruptArchive(format!("LZMA/XZ decode error: {e}"))
                }
            })?;
            sink.inner.flush()?;
            drop(sink);
            let read_back = File::open(&tmp)?;
            Ok((Box::new(BufReader::new(read_back)), Some(guard)))
        }
        _ => Err(ViewerError::UnsupportedCodec(format!(
            "not a stream format: {}",
            format.display_name()
        ))),
    }
}

struct CheckedSink<'a, W: Write> {
    inner: W,
    written: &'a mut u64,
    max_bytes: u64,
    exceeded: &'a mut bool,
    cancel: &'a AtomicBool,
}

impl<W: Write> Write for CheckedSink<'_, W> {
    fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
        if self.cancel.load(Ordering::Relaxed) {
            return Err(std::io::Error::new(
                std::io::ErrorKind::Interrupted,
                "cancelled",
            ));
        }
        let next = self.written.checked_add(buf.len() as u64).ok_or_else(|| {
            *self.exceeded = true;
            std::io::Error::new(std::io::ErrorKind::InvalidData, "size overflow")
        })?;
        if next > self.max_bytes {
            *self.exceeded = true;
            return Err(std::io::Error::new(
                std::io::ErrorKind::InvalidData,
                "limit exceeded",
            ));
        }
        let n = self.inner.write(buf)?;
        *self.written += n as u64;
        Ok(n)
    }
    fn flush(&mut self) -> std::io::Result<()> {
        self.inner.flush()
    }
}

// ============================================================================
// Single-Stream Compressors (.gz, .bz2, .xz, .zst, .lzma)
// ============================================================================

pub fn single_stream_entry_name(path: &Path) -> String {
    let fname = path
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("payload.bin");
    let lower = fname.to_ascii_lowercase();
    for suffix in [".gz", ".bz2", ".xz", ".zst", ".lzma", ".b64"] {
        if lower.ends_with(suffix) && fname.len() > suffix.len() {
            return fname[..fname.len() - suffix.len()].to_string();
        }
    }
    if lower.ends_with(".ihex") && fname.len() > 5 {
        return format!("{}.bin", &fname[..fname.len() - 5]);
    }
    format!("{fname}.out")
}

fn list_single_stream(path: &Path, format: ArchiveFormat) -> Result<ArchiveIndex> {
    let meta = fs::metadata(path)?;
    let name = single_stream_entry_name(path);
    let mtime = meta
        .modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .and_then(|d| i64::try_from(d.as_secs()).ok());
    let method = match format {
        ArchiveFormat::Gz => "GZIP",
        ArchiveFormat::Bz2 => "BZIP2",
        ArchiveFormat::Xz => "XZ",
        ArchiveFormat::Zst => "ZSTD",
        ArchiveFormat::Lzma => "LZMA",
        _ => "STREAM",
    };
    let raw = RawArchiveEntry {
        ordinal: 0,
        raw_path: name,
        is_dir: false,
        uncompressed_size: None,
        packed_size: Some(meta.len()),
        modified: mtime.map(format_unix_timestamp),
        modified_unix: mtime,
        crc32: None,
        method: Some(method.to_string()),
        encrypted: false,
        is_link: false,
        is_solid_shared: false,
        unix_mode: None,
        block_index: None,
        header_bytes: None,
    };
    Ok(ArchiveIndex::build(vec![raw], false, Some(meta.len())))
}

fn peek_single_stream(
    path: &Path,
    format: ArchiveFormat,
    stage_dir: &Path,
    limits: ArchiveLimits,
    cancel: &AtomicBool,
) -> Result<(TempPartGuard, u64)> {
    let (mut stream, _guard) =
        open_decompressed_stream_v2(path, format, limits.peek_max_bytes, cancel)?;
    let mut total = 0u64;
    let (guard, stats) = stream_to_staged_file(
        &mut stream,
        stage_dir,
        limits.peek_max_bytes,
        &mut total,
        limits.peek_max_bytes,
        None,
        None,
        cancel,
    )?;
    Ok((guard, stats.bytes_written))
}

fn extract_single_stream(
    path: &Path,
    format: ArchiveFormat,
    dest_dir: &Path,
    limits: ArchiveLimits,
    cancel: &AtomicBool,
) -> Result<(usize, usize, usize)> {
    let rel = sanitize_archive_rel_path(&single_stream_entry_name(path))?;
    let final_path = create_safe_parent_dirs(dest_dir, &rel)?;
    let stage_dir = final_path.parent().unwrap_or(dest_dir);
    let (mut stream, _guard) =
        open_decompressed_stream_v2(path, format, limits.extract_max_total_bytes, cancel)?;
    let mut total = 0u64;
    let (guard, _stats) = stream_to_staged_file(
        &mut stream,
        stage_dir,
        limits.extract_max_total_bytes,
        &mut total,
        limits.extract_max_total_bytes,
        None,
        None,
        cancel,
    )?;
    publish_no_clobber(guard, &final_path)?;
    Ok((1, 0, 0))
}

// ============================================================================
// 7-Zip Family (.7z, .cb7) via pure-Rust `sevenz-rust2`
// ============================================================================

fn map_7z_err(err: sevenz_rust2::Error, password_supplied: bool) -> ViewerError {
    match err {
        sevenz_rust2::Error::PasswordRequired => ViewerError::PasswordRequired,
        sevenz_rust2::Error::MaybeBadPassword(_) => {
            if password_supplied {
                ViewerError::WrongPassword
            } else {
                ViewerError::PasswordRequired
            }
        }
        sevenz_rust2::Error::UnsupportedCompressionMethod(m) => {
            ViewerError::UnsupportedCodec(format!("7z method unsupported natively: {m}"))
        }
        sevenz_rust2::Error::Unsupported(m) => ViewerError::UnsupportedCodec(m.to_string()),
        sevenz_rust2::Error::Io(e, _) => ViewerError::Io(e),
        other => ViewerError::CorruptArchive(other.to_string()),
    }
}

fn list_7z(path: &Path, password: Option<&str>, cancel: &AtomicBool) -> Result<ArchiveIndex> {
    if cancel.load(Ordering::Relaxed) {
        return Err(ViewerError::Cancelled);
    }
    let file = open_source_file(path)?;
    let pw = match password {
        Some(p) => SevenZPassword::from(p),
        None => SevenZPassword::empty(),
    };
    let reader = SevenZReader::new(file, pw)
        .map_err(|e| map_7z_err(e, password.is_some()))?;
    let archive = reader.archive();

    let mut block_file_counts: HashMap<usize, usize> = HashMap::new();
    for bi in archive.stream_map.file_block_index.iter().flatten() {
        *block_file_counts.entry(*bi).or_insert(0) += 1;
    }

    let mut raw_entries = Vec::with_capacity(archive.files.len());
    for (i, entry) in archive.files.iter().enumerate() {
        if cancel.load(Ordering::Relaxed) {
            return Err(ViewerError::Cancelled);
        }
        let is_dir = entry.is_directory();
        let block_idx = archive
            .stream_map
            .file_block_index
            .get(i)
            .and_then(|b| *b);
        let is_solid_shared = block_idx
            .is_some_and(|bi| block_file_counts.get(&bi).copied().unwrap_or(0) > 1);
        let encrypted = archive.is_file_encrypted(i);
        let modified_unix = if entry.has_last_modified_date {
            let st: SystemTime = entry.last_modified_date.into();
            st.duration_since(UNIX_EPOCH)
                .ok()
                .and_then(|d| i64::try_from(d.as_secs()).ok())
        } else {
            None
        };
        let modified = modified_unix.map(format_unix_timestamp);
        let method = if !is_dir {
            let mut mlist = Vec::new();
            let _ = reader.file_compression_methods(entry.name(), &mut mlist);
            let joined = mlist
                .iter()
                .map(|c| c.name().to_string())
                .collect::<Vec<_>>()
                .join(" ");
            (!joined.is_empty()).then_some(joined)
        } else {
            None
        };
        let is_link = entry.has_windows_attributes
            && (entry.windows_attributes & 0x0400 != 0);

        raw_entries.push(RawArchiveEntry {
            ordinal: i,
            raw_path: entry.name().to_string(),
            is_dir,
            uncompressed_size: (!is_dir).then_some(entry.size()),
            packed_size: if is_dir || is_solid_shared {
                None
            } else {
                Some(entry.compressed_size)
            },
            modified,
            modified_unix,
            crc32: (!is_dir && entry.has_crc).then_some(entry.crc as u32),
            method,
            encrypted,
            is_link,
            is_solid_shared,
            unix_mode: None,
            block_index: block_idx.map(|b| b as u32),
            header_bytes: None,
        });
    }

    let explicit_packed = archive
        .pack_sizes()
        .iter()
        .try_fold(0u64, |acc, &sz| acc.checked_add(sz));
    let is_solid = archive.is_solid || block_file_counts.values().any(|&c| c > 1);
    drop(reader);
    Ok(ArchiveIndex::build(raw_entries, is_solid, explicit_packed))
}

fn peek_7z(
    path: &Path,
    ordinal: usize,
    password: Option<&str>,
    stage_dir: &Path,
    limits: ArchiveLimits,
    cancel: &AtomicBool,
) -> Result<(TempPartGuard, u64)> {
    let file = open_source_file(path)?;
    let pw = match password {
        Some(p) => SevenZPassword::from(p),
        None => SevenZPassword::empty(),
    };
    let mut reader = SevenZReader::new(file, pw)
        .map_err(|e| map_7z_err(e, password.is_some()))?;
    let target_entry = reader
        .archive()
        .files
        .get(ordinal)
        .ok_or_else(|| ViewerError::CorruptArchive(format!("7z ordinal {ordinal} out of range")))?;
    if target_entry.is_directory() {
        return Err(ViewerError::DecodeError("cannot peek a directory".into()));
    }
    let target_name = target_entry.name().to_string();
    let target_size = target_entry.size();
    let target_has_crc = target_entry.has_crc;
    let target_crc = target_entry.crc;
    let target_encrypted = reader.archive().is_file_encrypted(ordinal);
    if target_encrypted && password.is_none() {
        return Err(ViewerError::PasswordRequired);
    }
    // Count how many matching entries precede `ordinal` so duplicate names resolve to the exact member.
    let target_dup_rank = reader.archive().files[..ordinal]
        .iter()
        .filter(|e| {
            !e.is_directory()
                && e.name() == target_name
                && e.size() == target_size
                && e.has_crc == target_has_crc
                && e.crc == target_crc
        })
        .count();

    let mut result_guard: Option<(TempPartGuard, u64)> = None;
    let mut error_out: Option<ViewerError> = None;
    let mut dup_seen = 0usize;

    let iter_res = reader.for_each_entries_with_decision(|entry, r| {
        if cancel.load(Ordering::Relaxed) {
            error_out = Some(ViewerError::Cancelled);
            return Ok(EntryDecision::Stop);
        }
        let is_candidate = !entry.is_directory()
            && entry.name() == target_name
            && entry.size() == target_size
            && entry.has_crc == target_has_crc
            && entry.crc == target_crc;
        if is_candidate {
            if dup_seen == target_dup_rank {
                let mut total = 0u64;
                match stream_to_staged_file(
                    r,
                    stage_dir,
                    limits.peek_max_bytes,
                    &mut total,
                    limits.peek_max_bytes,
                    entry.has_crc.then_some(entry.crc as u32),
                    None,
                    cancel,
                ) {
                    Ok((g, stats)) => {
                        result_guard = Some((g, stats.bytes_written));
                        return Ok(EntryDecision::Stop);
                    }
                    Err(e) => {
                        error_out = Some(e);
                        return Ok(EntryDecision::Stop);
                    }
                }
            }
            dup_seen += 1;
        }
        Ok(EntryDecision::Continue)
    });

    if let Some(err) = error_out {
        return Err(err);
    }
    iter_res.map_err(|e| map_7z_err(e, password.is_some()))?;
    result_guard.ok_or_else(|| ViewerError::CorruptArchive("7z target entry not decoded".into()))
}

fn extract_7z(
    path: &Path,
    dest_dir: &Path,
    selected: Option<&HashSet<usize>>,
    password: Option<&str>,
    limits: ArchiveLimits,
    cancel: &AtomicBool,
    on_progress: &dyn Fn(usize, usize),
) -> Result<(usize, usize, usize)> {
    let file = open_source_file(path)?;
    let pw = match password {
        Some(p) => SevenZPassword::from(p),
        None => SevenZPassword::empty(),
    };
    let mut reader = SevenZReader::new(file, pw)
        .map_err(|e| map_7z_err(e, password.is_some()))?;

    let mut target_names: HashSet<String> = HashSet::new();
    let mut collision = DestinationCollisionGuard::new();
    let mut skipped = 0usize;
    let mut any_encrypted = false;

    for (ord, entry) in reader.archive().files.iter().enumerate() {
        if let Some(sel) = selected {
            if !sel.contains(&ord) {
                continue;
            }
        }
        let is_link = entry.has_windows_attributes && (entry.windows_attributes & 0x0400 != 0);
        if is_link {
            skipped += 1;
            continue;
        }
        if reader.archive().is_file_encrypted(ord) {
            any_encrypted = true;
        }
        let rel = sanitize_archive_rel_path(entry.name().trim_end_matches(['/', '\\']))?;
        collision.register(&rel, entry.is_directory())?;
        target_names.insert(entry.name().to_string());
    }

    if any_encrypted && password.is_none() {
        return Err(ViewerError::PasswordRequired);
    }

    let total_wanted = target_names.len();
    let mut done = 0usize;
    let mut total_written = 0u64;
    let mut err_out: Option<ViewerError> = None;

    let res = reader.for_each_entries_with_decision(|entry, r| {
        if cancel.load(Ordering::Relaxed) {
            err_out = Some(ViewerError::Cancelled);
            return Ok(EntryDecision::Stop);
        }
        if !target_names.contains(entry.name()) {
            return Ok(EntryDecision::Continue);
        }
        let rel = match sanitize_archive_rel_path(entry.name().trim_end_matches(['/', '\\'])) {
            Ok(p) => p,
            Err(e) => {
                err_out = Some(e);
                return Ok(EntryDecision::Stop);
            }
        };
        if entry.is_directory() {
            let dir_path = dest_dir.join(&rel);
            if let Err(e) = crate::archive::safety::reject_link_or_reparse(&dir_path)
                .and_then(|()| fs::create_dir_all(&dir_path).map_err(ViewerError::from))
            {
                err_out = Some(e);
                return Ok(EntryDecision::Stop);
            }
            done += 1;
            on_progress(done, total_wanted);
            return Ok(EntryDecision::Continue);
        }
        let final_path = match create_safe_parent_dirs(dest_dir, &rel) {
            Ok(p) => p,
            Err(e) => {
                err_out = Some(e);
                return Ok(EntryDecision::Stop);
            }
        };
        let stage_dir = final_path.parent().unwrap_or(dest_dir);
        let copy_res = stream_to_staged_file(
            r,
            stage_dir,
            limits.extract_max_total_bytes,
            &mut total_written,
            limits.extract_max_total_bytes,
            entry.has_crc.then_some(entry.crc as u32),
            None,
            cancel,
        );
        match copy_res.and_then(|(g, _)| publish_no_clobber(g, &final_path)) {
            Ok(()) => {
                done += 1;
                on_progress(done, total_wanted);
                if done >= total_wanted {
                    return Ok(EntryDecision::Stop);
                }
                Ok(EntryDecision::Continue)
            }
            Err(e) => {
                err_out = Some(e);
                Ok(EntryDecision::Stop)
            }
        }
    });

    if let Some(err) = err_out {
        return Err(err);
    }
    res.map_err(|e| map_7z_err(e, password.is_some()))?;
    Ok((done, skipped, 0))
}

// ============================================================================
// Pure-Rust `.ar` Parser (`!<arch>\n`)
// ============================================================================

struct ArMember {
    ordinal: usize,
    name: String,
    size: u64,
    data_offset: u64,
    mtime: Option<i64>,
    unix_mode: Option<u32>,
}

fn parse_ar_members(path: &Path) -> Result<Vec<ArMember>> {
    let mut f = open_source_file(path)?;
    let file_len = f.metadata()?.len();
    let mut magic = [0u8; 8];
    f.read_exact(&mut magic)
        .map_err(|_| ViewerError::CorruptArchive("truncated AR header".into()))?;
    if &magic != b"!<arch>\n" {
        return Err(ViewerError::CorruptArchive("invalid AR magic bytes".into()));
    }

    let mut pos = 8u64;
    let mut gnu_strtab: Vec<u8> = Vec::new();
    let mut members = Vec::new();
    let mut ordinal = 0usize;

    while pos + 60 <= file_len {
        f.seek(SeekFrom::Start(pos))?;
        let mut hdr = [0u8; 60];
        f.read_exact(&mut hdr)?;
        if &hdr[58..60] != b"`\n" {
            return Err(ViewerError::CorruptArchive("invalid AR member trailer".into()));
        }
        let raw_name = String::from_utf8_lossy(&hdr[0..16]).to_string();
        let mtime = std::str::from_utf8(&hdr[16..28])
            .ok()
            .and_then(|s| s.trim().parse::<i64>().ok());
        let unix_mode = std::str::from_utf8(&hdr[40..48])
            .ok()
            .and_then(|s| u32::from_str_radix(s.trim(), 8).ok());
        let size = std::str::from_utf8(&hdr[48..58])
            .ok()
            .and_then(|s| s.trim().parse::<u64>().ok())
            .ok_or_else(|| ViewerError::CorruptArchive("invalid AR member size".into()))?;
        let mut data_offset = pos + 60;
        let data_end = data_offset
            .checked_add(size)
            .ok_or_else(|| ViewerError::CorruptArchive("AR member offset overflow".into()))?;
        if data_end > file_len {
            return Err(ViewerError::CorruptArchive("truncated AR member data".into()));
        }

        let trimmed = raw_name.trim_end_matches(' ');
        if trimmed == "//" {
            let cap = usize::try_from(size.min(4 * 1024 * 1024))
                .map_err(|_| ViewerError::LimitExceeded("AR string table too large".into()))?;
            gnu_strtab.resize(cap, 0);
            f.read_exact(&mut gnu_strtab)?;
        } else if trimmed == "/" || trimmed == "/SYM64/" || trimmed == "__.SYMDEF" {
            // Skip linker symbol table pseudo-members.
        } else {
            let mut real_size = size;
            let name = if let Some(rest) = trimmed.strip_prefix("#1/") {
                let name_len: u64 = rest
                    .trim()
                    .parse()
                    .map_err(|_| ViewerError::CorruptArchive("invalid BSD AR name length".into()))?;
                if name_len > size || name_len > 4096 {
                    return Err(ViewerError::CorruptArchive("BSD AR name length out of range".into()));
                }
                let mut nbuf = vec![0u8; name_len as usize];
                f.read_exact(&mut nbuf)?;
                data_offset += name_len;
                real_size -= name_len;
                String::from_utf8_lossy(&nbuf)
                    .trim_end_matches('\0')
                    .to_string()
            } else if let Some(off_s) = trimmed.strip_prefix('/') {
                let off: usize = off_s
                    .trim()
                    .parse()
                    .map_err(|_| ViewerError::CorruptArchive("invalid GNU AR name offset".into()))?;
                let slice = gnu_strtab
                    .get(off..)
                    .ok_or_else(|| ViewerError::CorruptArchive("GNU AR name offset out of range".into()))?;
                let end = slice
                    .iter()
                    .position(|&b| b == b'/' || b == b'\n' || b == 0)
                    .unwrap_or(slice.len());
                String::from_utf8_lossy(&slice[..end]).into_owned()
            } else {
                trimmed.trim_end_matches('/').to_string()
            };
            members.push(ArMember {
                ordinal,
                name,
                size: real_size,
                data_offset,
                mtime,
                unix_mode,
            });
            ordinal += 1;
        }
        pos = data_end.saturating_add(size % 2);
    }
    Ok(members)
}

fn list_ar(path: &Path, cancel: &AtomicBool) -> Result<ArchiveIndex> {
    if cancel.load(Ordering::Relaxed) {
        return Err(ViewerError::Cancelled);
    }
    let members = parse_ar_members(path)?;
    let raw: Vec<RawArchiveEntry> = members
        .into_iter()
        .map(|m| RawArchiveEntry {
            ordinal: m.ordinal,
            raw_path: m.name,
            is_dir: false,
            uncompressed_size: Some(m.size),
            packed_size: Some(m.size),
            modified: m.mtime.map(format_unix_timestamp),
            modified_unix: m.mtime,
            crc32: None,
            method: Some("AR".into()),
            encrypted: false,
            is_link: m.unix_mode.is_some_and(is_unix_special_mode),
            is_solid_shared: false,
            unix_mode: m.unix_mode,
            block_index: None,
            header_bytes: None,
        })
        .collect();
    Ok(ArchiveIndex::build(raw, false, None))
}

fn peek_ar(
    path: &Path,
    ordinal: usize,
    stage_dir: &Path,
    limits: ArchiveLimits,
    cancel: &AtomicBool,
) -> Result<(TempPartGuard, u64)> {
    let members = parse_ar_members(path)?;
    let m = members
        .into_iter()
        .find(|m| m.ordinal == ordinal)
        .ok_or_else(|| ViewerError::CorruptArchive(format!("AR ordinal {ordinal} not found")))?;
    let mut f = open_source_file(path)?;
    f.seek(SeekFrom::Start(m.data_offset))?;
    let mut limited = f.take(m.size);
    let mut total = 0u64;
    let (guard, stats) = stream_to_staged_file(
        &mut limited,
        stage_dir,
        limits.peek_max_bytes,
        &mut total,
        limits.peek_max_bytes,
        None,
        Some(m.size),
        cancel,
    )?;
    Ok((guard, stats.bytes_written))
}

fn extract_ar(
    path: &Path,
    dest_dir: &Path,
    selected: Option<&HashSet<usize>>,
    limits: ArchiveLimits,
    cancel: &AtomicBool,
    on_progress: &dyn Fn(usize, usize),
) -> Result<(usize, usize, usize)> {
    let members = parse_ar_members(path)?;
    let mut f = open_source_file(path)?;
    let mut collision = DestinationCollisionGuard::new();
    let targets: Vec<_> = members
        .into_iter()
        .filter(|m| selected.is_none_or(|s| s.contains(&m.ordinal)))
        .collect();
    let total_count = targets.len();
    let mut done = 0usize;
    let mut skipped = 0usize;
    let mut total_written = 0u64;

    for (idx, m) in targets.into_iter().enumerate() {
        if cancel.load(Ordering::Relaxed) {
            return Err(ViewerError::Cancelled);
        }
        if m.unix_mode.is_some_and(is_unix_special_mode) {
            skipped += 1;
            continue;
        }
        let rel = sanitize_archive_rel_path(&m.name)?;
        collision.register(&rel, false)?;
        let final_path = create_safe_parent_dirs(dest_dir, &rel)?;
        let stage_dir = final_path.parent().unwrap_or(dest_dir);
        f.seek(SeekFrom::Start(m.data_offset))?;
        let mut limited = (&mut f).take(m.size);
        let (guard, _stats) = stream_to_staged_file(
            &mut limited,
            stage_dir,
            limits.extract_max_total_bytes,
            &mut total_written,
            limits.extract_max_total_bytes,
            None,
            Some(m.size),
            cancel,
        )?;
        publish_no_clobber(guard, &final_path)?;
        done += 1;
        on_progress(idx + 1, total_count);
    }
    Ok((done, skipped, 0))
}

// ============================================================================
// Pure-Rust `.cpio` Parser (`070701`, `070702`, `070707`)
// ============================================================================

struct CpioMember {
    ordinal: usize,
    name: String,
    is_dir: bool,
    is_link: bool,
    size: u64,
    data_offset: u64,
    mtime: Option<i64>,
    unix_mode: u32,
}

fn parse_cpio_members(path: &Path) -> Result<Vec<CpioMember>> {
    let mut f = open_source_file(path)?;
    let file_len = f.metadata()?.len();
    let mut pos = 0u64;
    let mut members = Vec::new();
    let mut ordinal = 0usize;

    while pos + 6 <= file_len {
        f.seek(SeekFrom::Start(pos))?;
        let mut magic = [0u8; 6];
        f.read_exact(&mut magic)?;
        let (mode, mtime, size, namesize, header_len, align4) = match &magic {
            b"070701" | b"070702" => {
                if pos + 110 > file_len {
                    return Err(ViewerError::CorruptArchive("truncated CPIO newc header".into()));
                }
                let mut rest = [0u8; 104];
                f.read_exact(&mut rest)?;
                let mode = parse_hex_u32(&rest[8..16])?;
                let mtime = parse_hex_u32(&rest[40..48])? as i64;
                let size = parse_hex_u32(&rest[48..56])? as u64;
                let namesize = parse_hex_u32(&rest[88..96])? as u64;
                (mode, Some(mtime), size, namesize, 110u64, true)
            }
            b"070707" => {
                if pos + 76 > file_len {
                    return Err(ViewerError::CorruptArchive("truncated CPIO odc header".into()));
                }
                let mut rest = [0u8; 70];
                f.read_exact(&mut rest)?;
                let mode = parse_oct_u32(&rest[12..18])?;
                let mtime = parse_oct_u64(&rest[42..53])? as i64;
                let namesize = parse_oct_u64(&rest[53..59])?;
                let size = parse_oct_u64(&rest[59..70])?;
                (mode, Some(mtime), size, namesize, 76u64, false)
            }
            _ => {
                return Err(ViewerError::CorruptArchive(format!(
                    "unsupported CPIO magic at offset {pos}"
                )));
            }
        };

        if namesize == 0 || namesize > 65_536 {
            return Err(ViewerError::CorruptArchive("invalid CPIO namesize".into()));
        }
        let name_end = pos
            .checked_add(header_len)
            .and_then(|v| v.checked_add(namesize))
            .ok_or_else(|| ViewerError::CorruptArchive("CPIO name offset overflow".into()))?;
        if name_end > file_len {
            return Err(ViewerError::CorruptArchive("truncated CPIO name".into()));
        }
        let mut nbuf = vec![0u8; namesize as usize];
        f.read_exact(&mut nbuf)?;
        let name = String::from_utf8_lossy(&nbuf)
            .trim_end_matches('\0')
            .to_string();
        let data_offset = if align4 {
            align_up_4(header_len + namesize) + pos
        } else {
            name_end
        };
        let data_end = data_offset
            .checked_add(size)
            .ok_or_else(|| ViewerError::CorruptArchive("CPIO data offset overflow".into()))?;
        if data_end > file_len {
            return Err(ViewerError::CorruptArchive("truncated CPIO entry data".into()));
        }
        if name == "TRAILER!!!" {
            break;
        }
        let ftype = mode & 0o170000;
        let is_dir = ftype == 0o040000;
        let is_link = is_unix_special_mode(mode);
        if !(name == "." && is_dir) {
            members.push(CpioMember {
                ordinal,
                name,
                is_dir,
                is_link,
                size,
                data_offset,
                mtime,
                unix_mode: mode,
            });
            ordinal += 1;
        }
        pos = if align4 {
            pos + align_up_4((data_offset - pos) + size)
        } else {
            data_end
        };
    }
    Ok(members)
}

fn align_up_4(n: u64) -> u64 {
    (n + 3) & !3
}

fn parse_hex_u32(b: &[u8]) -> Result<u32> {
    let s = std::str::from_utf8(b)
        .map_err(|_| ViewerError::CorruptArchive("non-UTF8 CPIO hex field".into()))?;
    u32::from_str_radix(s.trim(), 16)
        .map_err(|_| ViewerError::CorruptArchive(format!("invalid CPIO hex field: {s}")))
}

fn parse_oct_u32(b: &[u8]) -> Result<u32> {
    let s = std::str::from_utf8(b)
        .map_err(|_| ViewerError::CorruptArchive("non-UTF8 CPIO octal field".into()))?;
    u32::from_str_radix(s.trim(), 8)
        .map_err(|_| ViewerError::CorruptArchive(format!("invalid CPIO octal field: {s}")))
}

fn parse_oct_u64(b: &[u8]) -> Result<u64> {
    let s = std::str::from_utf8(b)
        .map_err(|_| ViewerError::CorruptArchive("non-UTF8 CPIO octal field".into()))?;
    u64::from_str_radix(s.trim(), 8)
        .map_err(|_| ViewerError::CorruptArchive(format!("invalid CPIO octal field: {s}")))
}

fn list_cpio(path: &Path, cancel: &AtomicBool) -> Result<ArchiveIndex> {
    if cancel.load(Ordering::Relaxed) {
        return Err(ViewerError::Cancelled);
    }
    let members = parse_cpio_members(path)?;
    let raw: Vec<RawArchiveEntry> = members
        .into_iter()
        .map(|m| RawArchiveEntry {
            ordinal: m.ordinal,
            raw_path: m.name,
            is_dir: m.is_dir,
            uncompressed_size: (!m.is_dir && !m.is_link).then_some(m.size),
            packed_size: (!m.is_dir && !m.is_link).then_some(m.size),
            modified: m.mtime.map(format_unix_timestamp),
            modified_unix: m.mtime,
            crc32: None,
            method: Some("CPIO".into()),
            encrypted: false,
            is_link: m.is_link,
            is_solid_shared: false,
            unix_mode: Some(m.unix_mode),
            block_index: None,
            header_bytes: None,
        })
        .collect();
    Ok(ArchiveIndex::build(raw, false, None))
}

fn peek_cpio(
    path: &Path,
    ordinal: usize,
    stage_dir: &Path,
    limits: ArchiveLimits,
    cancel: &AtomicBool,
) -> Result<(TempPartGuard, u64)> {
    let members = parse_cpio_members(path)?;
    let m = members
        .into_iter()
        .find(|m| m.ordinal == ordinal)
        .ok_or_else(|| ViewerError::CorruptArchive(format!("CPIO ordinal {ordinal} not found")))?;
    if m.is_dir {
        return Err(ViewerError::DecodeError("cannot peek a directory".into()));
    }
    if m.is_link {
        return Err(ViewerError::UnsafeArchivePath(
            "refusing to peek special CPIO entry".into(),
        ));
    }
    let mut f = open_source_file(path)?;
    f.seek(SeekFrom::Start(m.data_offset))?;
    let mut limited = f.take(m.size);
    let mut total = 0u64;
    let (guard, stats) = stream_to_staged_file(
        &mut limited,
        stage_dir,
        limits.peek_max_bytes,
        &mut total,
        limits.peek_max_bytes,
        None,
        Some(m.size),
        cancel,
    )?;
    Ok((guard, stats.bytes_written))
}

fn extract_cpio(
    path: &Path,
    dest_dir: &Path,
    selected: Option<&HashSet<usize>>,
    limits: ArchiveLimits,
    cancel: &AtomicBool,
    on_progress: &dyn Fn(usize, usize),
) -> Result<(usize, usize, usize)> {
    let members = parse_cpio_members(path)?;
    let mut f = open_source_file(path)?;
    let mut collision = DestinationCollisionGuard::new();
    let targets: Vec<_> = members
        .into_iter()
        .filter(|m| selected.is_none_or(|s| s.contains(&m.ordinal)))
        .collect();
    let total_count = targets.len();
    let mut done = 0usize;
    let mut skipped = 0usize;
    let mut total_written = 0u64;

    for (idx, m) in targets.into_iter().enumerate() {
        if cancel.load(Ordering::Relaxed) {
            return Err(ViewerError::Cancelled);
        }
        if m.is_link {
            skipped += 1;
            continue;
        }
        let rel = sanitize_archive_rel_path(m.name.trim_end_matches(['/', '\\']))?;
        collision.register(&rel, m.is_dir)?;
        if m.is_dir {
            let dir_path = dest_dir.join(&rel);
            crate::archive::safety::reject_link_or_reparse(&dir_path)?;
            fs::create_dir_all(&dir_path)?;
        } else {
            let final_path = create_safe_parent_dirs(dest_dir, &rel)?;
            let stage_dir = final_path.parent().unwrap_or(dest_dir);
            f.seek(SeekFrom::Start(m.data_offset))?;
            let mut limited = (&mut f).take(m.size);
            let (guard, _stats) = stream_to_staged_file(
                &mut limited,
                stage_dir,
                limits.extract_max_total_bytes,
                &mut total_written,
                limits.extract_max_total_bytes,
                None,
                Some(m.size),
                cancel,
            )?;
            publish_no_clobber(guard, &final_path)?;
        }
        done += 1;
        on_progress(idx + 1, total_count);
    }
    Ok((done, skipped, 0))
}

// ============================================================================
// Pure-Rust Doom `.wad` Parser (`IWAD` / `PWAD`)
// ============================================================================

struct WadLump {
    ordinal: usize,
    name: String,
    filepos: u64,
    size: u64,
}

fn parse_wad_lumps(path: &Path) -> Result<Vec<WadLump>> {
    let mut f = open_source_file(path)?;
    let file_len = f.metadata()?.len();
    if file_len < 12 {
        return Err(ViewerError::CorruptArchive("truncated WAD header".into()));
    }
    let mut hdr = [0u8; 12];
    f.read_exact(&mut hdr)?;
    if &hdr[0..4] != b"IWAD" && &hdr[0..4] != b"PWAD" {
        return Err(ViewerError::CorruptArchive("invalid WAD magic bytes".into()));
    }
    let num_lumps_i32 = i32::from_le_bytes([hdr[4], hdr[5], hdr[6], hdr[7]]);
    let info_ofs_i32 = i32::from_le_bytes([hdr[8], hdr[9], hdr[10], hdr[11]]);
    if num_lumps_i32 < 0 || info_ofs_i32 < 12 {
        return Err(ViewerError::CorruptArchive("negative or invalid WAD header fields".into()));
    }
    let num_lumps = num_lumps_i32 as u64;
    let info_ofs = info_ofs_i32 as u64;
    let dir_bytes = num_lumps
        .checked_mul(16)
        .ok_or_else(|| ViewerError::CorruptArchive("WAD directory size overflow".into()))?;
    let dir_end = info_ofs
        .checked_add(dir_bytes)
        .ok_or_else(|| ViewerError::CorruptArchive("WAD directory offset overflow".into()))?;
    if dir_end > file_len {
        return Err(ViewerError::CorruptArchive("truncated WAD directory table".into()));
    }
    f.seek(SeekFrom::Start(info_ofs))?;
    let mut lumps = Vec::with_capacity(num_lumps as usize);
    let mut entry = [0u8; 16];
    for i in 0..(num_lumps as usize) {
        f.read_exact(&mut entry)?;
        let pos_i32 = i32::from_le_bytes([entry[0], entry[1], entry[2], entry[3]]);
        let sz_i32 = i32::from_le_bytes([entry[4], entry[5], entry[6], entry[7]]);
        if pos_i32 < 0 || sz_i32 < 0 {
            return Err(ViewerError::CorruptArchive("negative WAD lump offset/size".into()));
        }
        let pos = pos_i32 as u64;
        let sz = sz_i32 as u64;
        let end = pos
            .checked_add(sz)
            .ok_or_else(|| ViewerError::CorruptArchive("WAD lump end overflow".into()))?;
        if end > file_len {
            return Err(ViewerError::CorruptArchive("WAD lump extends past EOF".into()));
        }
        let name_end = entry[8..16].iter().position(|&b| b == 0).unwrap_or(8);
        let name = String::from_utf8_lossy(&entry[8..8 + name_end]).into_owned();
        let display_name = if name.is_empty() {
            format!("LUMP_{i:04}")
        } else {
            name
        };
        lumps.push(WadLump {
            ordinal: i,
            name: display_name,
            filepos: pos,
            size: sz,
        });
    }
    Ok(lumps)
}

fn list_wad(path: &Path, cancel: &AtomicBool) -> Result<ArchiveIndex> {
    if cancel.load(Ordering::Relaxed) {
        return Err(ViewerError::Cancelled);
    }
    let lumps = parse_wad_lumps(path)?;
    let raw: Vec<RawArchiveEntry> = lumps
        .into_iter()
        .map(|l| RawArchiveEntry {
            ordinal: l.ordinal,
            raw_path: l.name,
            is_dir: false,
            uncompressed_size: Some(l.size),
            packed_size: Some(l.size),
            modified: None,
            modified_unix: None,
            crc32: None,
            method: Some("WAD".into()),
            encrypted: false,
            is_link: false,
            is_solid_shared: false,
            unix_mode: None,
            block_index: None,
            header_bytes: None,
        })
        .collect();
    Ok(ArchiveIndex::build(raw, false, None))
}

fn peek_wad(
    path: &Path,
    ordinal: usize,
    stage_dir: &Path,
    limits: ArchiveLimits,
    cancel: &AtomicBool,
) -> Result<(TempPartGuard, u64)> {
    let lumps = parse_wad_lumps(path)?;
    let l = lumps
        .into_iter()
        .find(|l| l.ordinal == ordinal)
        .ok_or_else(|| ViewerError::CorruptArchive(format!("WAD lump {ordinal} not found")))?;
    let mut f = open_source_file(path)?;
    f.seek(SeekFrom::Start(l.filepos))?;
    let mut limited = f.take(l.size);
    let mut total = 0u64;
    let (guard, stats) = stream_to_staged_file(
        &mut limited,
        stage_dir,
        limits.peek_max_bytes,
        &mut total,
        limits.peek_max_bytes,
        None,
        Some(l.size),
        cancel,
    )?;
    Ok((guard, stats.bytes_written))
}

fn extract_wad(
    path: &Path,
    dest_dir: &Path,
    selected: Option<&HashSet<usize>>,
    limits: ArchiveLimits,
    cancel: &AtomicBool,
    on_progress: &dyn Fn(usize, usize),
) -> Result<(usize, usize, usize)> {
    let lumps = parse_wad_lumps(path)?;
    let mut f = open_source_file(path)?;
    let mut collision = DestinationCollisionGuard::new();
    let targets: Vec<_> = lumps
        .into_iter()
        .filter(|l| selected.is_none_or(|s| s.contains(&l.ordinal)))
        .collect();
    let total_count = targets.len();
    let mut done = 0usize;
    let mut total_written = 0u64;

    for (idx, l) in targets.into_iter().enumerate() {
        if cancel.load(Ordering::Relaxed) {
            return Err(ViewerError::Cancelled);
        }
        let rel = sanitize_archive_rel_path(&l.name)?;
        collision.register(&rel, false)?;
        let final_path = create_safe_parent_dirs(dest_dir, &rel)?;
        let stage_dir = final_path.parent().unwrap_or(dest_dir);
        f.seek(SeekFrom::Start(l.filepos))?;
        let mut limited = (&mut f).take(l.size);
        let (guard, _stats) = stream_to_staged_file(
            &mut limited,
            stage_dir,
            limits.extract_max_total_bytes,
            &mut total_written,
            limits.extract_max_total_bytes,
            None,
            Some(l.size),
            cancel,
        )?;
        publish_no_clobber(guard, &final_path)?;
        done += 1;
        on_progress(idx + 1, total_count);
    }
    Ok((done, 0, 0))
}

// ============================================================================
// Pure-Rust `.b64` Decoder (strict whitespace-stripped Base64)
// ============================================================================

/// Validate and decode a bounded Base64 file.
pub fn decode_b64_bytes(input: &[u8], max_out: u64) -> Result<Vec<u8>> {
    let mut cleaned = Vec::with_capacity(input.len());
    for &b in input {
        if b.is_ascii_whitespace() {
            continue;
        }
        if !(b.is_ascii_alphanumeric() || b == b'+' || b == b'/' || b == b'=') {
            return Err(ViewerError::CorruptArchive(format!(
                "invalid Base64 byte 0x{b:02X}"
            )));
        }
        cleaned.push(b);
    }
    if cleaned.is_empty() || cleaned.len() % 4 != 0 {
        return Err(ViewerError::CorruptArchive(
            "invalid Base64 length (must be non-empty multiple of 4)".into(),
        ));
    }
    let est = ((cleaned.len() / 4) as u64).saturating_mul(3);
    if est > max_out.saturating_add(2) {
        return Err(ViewerError::LimitExceeded(format!(
            "Base64 output exceeds {max_out} bytes"
        )));
    }
    let decoded = base64::engine::general_purpose::STANDARD
        .decode(&cleaned)
        .map_err(|e| ViewerError::CorruptArchive(format!("Base64 decode error: {e}")))?;
    if decoded.len() as u64 > max_out {
        return Err(ViewerError::LimitExceeded(format!(
            "Base64 output exceeds {max_out} bytes"
        )));
    }
    Ok(decoded)
}

fn list_b64(path: &Path) -> Result<ArchiveIndex> {
    let meta = fs::metadata(path)?;
    let mut f = open_source_file(path)?;
    let raw_bytes = read_bounded_bytes(&mut f, 256 * 1024 * 1024, &AtomicBool::new(false))?;
    let decoded = decode_b64_bytes(&raw_bytes, 256 * 1024 * 1024)?;
    let raw = RawArchiveEntry {
        ordinal: 0,
        raw_path: single_stream_entry_name(path),
        is_dir: false,
        uncompressed_size: Some(decoded.len() as u64),
        packed_size: Some(meta.len()),
        modified: None,
        modified_unix: None,
        crc32: Some(crc32fast::hash(&decoded)),
        method: Some("BASE64".into()),
        encrypted: false,
        is_link: false,
        is_solid_shared: false,
        unix_mode: None,
        block_index: None,
        header_bytes: None,
    };
    Ok(ArchiveIndex::build(vec![raw], false, Some(meta.len())))
}

fn peek_b64(
    path: &Path,
    stage_dir: &Path,
    limits: ArchiveLimits,
    cancel: &AtomicBool,
) -> Result<(TempPartGuard, u64)> {
    let mut f = open_source_file(path)?;
    let raw = read_bounded_bytes(&mut f, limits.peek_max_bytes.saturating_mul(2), cancel)?;
    let decoded = decode_b64_bytes(&raw, limits.peek_max_bytes)?;
    let mut total = 0u64;
    let mut cur = Cursor::new(&decoded);
    let (guard, stats) = stream_to_staged_file(
        &mut cur,
        stage_dir,
        limits.peek_max_bytes,
        &mut total,
        limits.peek_max_bytes,
        None,
        Some(decoded.len() as u64),
        cancel,
    )?;
    Ok((guard, stats.bytes_written))
}

fn extract_b64(
    path: &Path,
    dest_dir: &Path,
    limits: ArchiveLimits,
    cancel: &AtomicBool,
) -> Result<(usize, usize, usize)> {
    let rel = sanitize_archive_rel_path(&single_stream_entry_name(path))?;
    let final_path = create_safe_parent_dirs(dest_dir, &rel)?;
    let stage_dir = final_path.parent().unwrap_or(dest_dir);
    let mut f = open_source_file(path)?;
    let raw = read_bounded_bytes(
        &mut f,
        limits.extract_max_total_bytes.saturating_mul(2),
        cancel,
    )?;
    let decoded = decode_b64_bytes(&raw, limits.extract_max_total_bytes)?;
    let mut total = 0u64;
    let mut cur = Cursor::new(&decoded);
    let (guard, _stats) = stream_to_staged_file(
        &mut cur,
        stage_dir,
        limits.extract_max_total_bytes,
        &mut total,
        limits.extract_max_total_bytes,
        None,
        Some(decoded.len() as u64),
        cancel,
    )?;
    publish_no_clobber(guard, &final_path)?;
    Ok((1, 0, 0))
}

// ============================================================================
// Pure-Rust Intel HEX (`.ihex`) Parser & Validator
// ============================================================================

/// Strictly validate and decode Intel HEX bytes into a contiguous binary payload, rejecting
/// malformed records, bad checksums, missing EOF, and excessive sparse gaps (> `max_span`).
pub fn decode_ihex_bytes(input: &[u8], max_span: u64) -> Result<Vec<u8>> {
    let text = std::str::from_utf8(input)
        .map_err(|_| ViewerError::CorruptArchive("Intel HEX file is not valid UTF-8/ASCII".into()))?;
    let mut upper_base = 0u64;
    let mut seen_eof = false;
    let mut min_addr: Option<u64> = None;
    let mut max_end = 0u64;
    let mut segments: Vec<(u64, Vec<u8>)> = Vec::new();
    let mut record_count = 0usize;

    for (line_no, raw_line) in text.lines().enumerate() {
        let line = raw_line.trim();
        if line.is_empty() {
            continue;
        }
        if seen_eof {
            return Err(ViewerError::CorruptArchive(format!(
                "Intel HEX has trailing data after EOF at line {}",
                line_no + 1
            )));
        }
        let Some(hex_body) = line.strip_prefix(':') else {
            return Err(ViewerError::CorruptArchive(format!(
                "Intel HEX missing ':' prefix at line {}",
                line_no + 1
            )));
        };
        if hex_body.len() < 10 || hex_body.len() % 2 != 0 {
            return Err(ViewerError::CorruptArchive(format!(
                "Intel HEX invalid record length at line {}",
                line_no + 1
            )));
        }
        let raw = parse_hex_bytes(hex_body).ok_or_else(|| {
            ViewerError::CorruptArchive(format!("Intel HEX invalid hex digit at line {}", line_no + 1))
        })?;
        let byte_count = raw[0] as usize;
        if raw.len() != byte_count + 5 {
            return Err(ViewerError::CorruptArchive(format!(
                "Intel HEX declared byte count mismatch at line {}",
                line_no + 1
            )));
        }
        let sum = raw.iter().fold(0u8, |acc, &b| acc.wrapping_add(b));
        if sum != 0 {
            return Err(ViewerError::CorruptArchive(format!(
                "Intel HEX checksum mismatch at line {}",
                line_no + 1
            )));
        }
        let addr = u16::from_be_bytes([raw[1], raw[2]]) as u64;
        let rectype = raw[3];
        let data = &raw[4..4 + byte_count];
        record_count += 1;

        match rectype {
            0x00 => {
                let full_addr = upper_base
                    .checked_add(addr)
                    .ok_or_else(|| ViewerError::CorruptArchive("Intel HEX address overflow".into()))?;
                let end = full_addr
                    .checked_add(data.len() as u64)
                    .ok_or_else(|| ViewerError::CorruptArchive("Intel HEX end overflow".into()))?;
                let lo = min_addr.map_or(full_addr, |m| m.min(full_addr));
                let hi = max_end.max(end);
                if hi.saturating_sub(lo) > max_span {
                    return Err(ViewerError::LimitExceeded(format!(
                        "Intel HEX sparse span ({}) exceeds {max_span} bytes",
                        hi.saturating_sub(lo)
                    )));
                }
                min_addr = Some(lo);
                max_end = hi;
                segments.push((full_addr, data.to_vec()));
            }
            0x01 => {
                if byte_count != 0 {
                    return Err(ViewerError::CorruptArchive("Intel HEX EOF record must be empty".into()));
                }
                seen_eof = true;
            }
            0x02 => {
                if byte_count != 2 {
                    return Err(ViewerError::CorruptArchive("Intel HEX type 02 must be 2 bytes".into()));
                }
                upper_base = (u16::from_be_bytes([data[0], data[1]]) as u64) << 4;
            }
            0x03 | 0x05 => {
                if byte_count != 4 {
                    return Err(ViewerError::CorruptArchive("Intel HEX start address must be 4 bytes".into()));
                }
            }
            0x04 => {
                if byte_count != 2 {
                    return Err(ViewerError::CorruptArchive("Intel HEX type 04 must be 2 bytes".into()));
                }
                upper_base = (u16::from_be_bytes([data[0], data[1]]) as u64) << 16;
            }
            other => {
                return Err(ViewerError::CorruptArchive(format!(
                    "Intel HEX unsupported record type 0x{other:02X}"
                )));
            }
        }
    }

    if record_count == 0 || !seen_eof {
        return Err(ViewerError::CorruptArchive(
            "Intel HEX missing EOF record".into(),
        ));
    }
    let Some(base) = min_addr else {
        return Ok(Vec::new());
    };
    let span = usize::try_from(max_end - base)
        .map_err(|_| ViewerError::LimitExceeded("Intel HEX span overflows usize".into()))?;
    let mut out = vec![0xFFu8; span];
    for (addr, data) in segments {
        let off = (addr - base) as usize;
        out[off..off + data.len()].copy_from_slice(&data);
    }
    Ok(out)
}

fn parse_hex_bytes(s: &str) -> Option<Vec<u8>> {
    let b = s.as_bytes();
    if b.len() % 2 != 0 {
        return None;
    }
    let mut out = Vec::with_capacity(b.len() / 2);
    for pair in b.as_chunks::<2>().0 {
        let hi = hex_val(pair[0])?;
        let lo = hex_val(pair[1])?;
        out.push((hi << 4) | lo);
    }
    Some(out)
}

fn hex_val(c: u8) -> Option<u8> {
    match c {
        b'0'..=b'9' => Some(c - b'0'),
        b'a'..=b'f' => Some(c - b'a' + 10),
        b'A'..=b'F' => Some(c - b'A' + 10),
        _ => None,
    }
}

fn list_ihex(path: &Path) -> Result<ArchiveIndex> {
    let meta = fs::metadata(path)?;
    let mut f = open_source_file(path)?;
    let raw_bytes = read_bounded_bytes(&mut f, 64 * 1024 * 1024, &AtomicBool::new(false))?;
    let decoded = decode_ihex_bytes(&raw_bytes, MAX_IHEX_SPAN_BYTES)?;
    let raw = RawArchiveEntry {
        ordinal: 0,
        raw_path: single_stream_entry_name(path),
        is_dir: false,
        uncompressed_size: Some(decoded.len() as u64),
        packed_size: Some(meta.len()),
        modified: None,
        modified_unix: None,
        crc32: Some(crc32fast::hash(&decoded)),
        method: Some("IHEX".into()),
        encrypted: false,
        is_link: false,
        is_solid_shared: false,
        unix_mode: None,
        block_index: None,
        header_bytes: None,
    };
    Ok(ArchiveIndex::build(vec![raw], false, Some(meta.len())))
}

fn peek_ihex(
    path: &Path,
    stage_dir: &Path,
    limits: ArchiveLimits,
    cancel: &AtomicBool,
) -> Result<(TempPartGuard, u64)> {
    let mut f = open_source_file(path)?;
    let raw = read_bounded_bytes(&mut f, limits.peek_max_bytes.saturating_mul(2), cancel)?;
    let decoded = decode_ihex_bytes(&raw, MAX_IHEX_SPAN_BYTES.min(limits.peek_max_bytes))?;
    let mut total = 0u64;
    let mut cur = Cursor::new(&decoded);
    let (guard, stats) = stream_to_staged_file(
        &mut cur,
        stage_dir,
        limits.peek_max_bytes,
        &mut total,
        limits.peek_max_bytes,
        None,
        Some(decoded.len() as u64),
        cancel,
    )?;
    Ok((guard, stats.bytes_written))
}

fn extract_ihex(
    path: &Path,
    dest_dir: &Path,
    limits: ArchiveLimits,
    cancel: &AtomicBool,
) -> Result<(usize, usize, usize)> {
    let rel = sanitize_archive_rel_path(&single_stream_entry_name(path))?;
    let final_path = create_safe_parent_dirs(dest_dir, &rel)?;
    let stage_dir = final_path.parent().unwrap_or(dest_dir);
    let mut f = open_source_file(path)?;
    let raw = read_bounded_bytes(
        &mut f,
        limits.extract_max_total_bytes.saturating_mul(2),
        cancel,
    )?;
    let decoded = decode_ihex_bytes(&raw, MAX_IHEX_SPAN_BYTES.min(limits.extract_max_total_bytes))?;
    let mut total = 0u64;
    let mut cur = Cursor::new(&decoded);
    let (guard, _stats) = stream_to_staged_file(
        &mut cur,
        stage_dir,
        limits.extract_max_total_bytes,
        &mut total,
        limits.extract_max_total_bytes,
        None,
        Some(decoded.len() as u64),
        cancel,
    )?;
    publish_no_clobber(guard, &final_path)?;
    Ok((1, 0, 0))
}
