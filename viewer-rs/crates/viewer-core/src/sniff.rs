use std::fs::File;
use std::io::{Cursor, Read};
use std::path::Path;

use flate2::read::GzDecoder;
use serde::{Deserialize, Serialize};

use crate::error::Result;

/// Maximum header bytes inspected during format sniffing.
pub const SNIFF_HEADER_BYTES: usize = 8192;

/// Canonical list of all recognized Video file extensions (`.ts` requires MPEG-TS sync bytes!).
pub const ALL_VIDEO_EXTENSIONS: &[&str] = &[
    // Core / existing
    "mp4", "m4v", "mkv", "webm", "mov", "qt", "avi", "wmv", "asf", "flv", "ts", "m2ts", "mts",
    "vob", "mpg", "mpeg", "ogv", "3gp", "mxf", "rmvb", "y4m",
    // Consumer, Broadcast & DVR (27)
    "3g2", "rm", "f4v", "m2v", "mpv", "mpe", "m2p", "trp", "tp", "wtv", "dvr-ms", "dv", "gxf",
    "lxf", "ty", "pva", "nuv", "nsv", "nut", "divx", "xvid", "ogm", "mj2", "ivf", "dav", "dhav",
    "kux",
    // Raw Elementary Video Bitstreams (18)
    "h264", "264", "h265", "hevc", "265", "av1", "obu", "vvc", "h266", "vc1", "mjpg", "mjpeg",
    "dnxhd", "dirac", "h261", "h263", "avs2", "avs3",
    // Cinema, Astronomy & Game Video (18)
    "r3d", "cine", "mlv", "bik", "bk2", "smk", "roq", "fli", "flc", "flx", "usm", "thp", "xmv",
    "pmp", "vmd", "dxa", "ser", "swf",
];

/// Canonical list of all recognized Audio file extensions.
pub const ALL_AUDIO_EXTENSIONS: &[&str] = &[
    // Core / existing
    "mp3", "wav", "flac", "ogg", "oga", "opus", "m4a", "m4b", "m4p", "aac", "alac", "wma", "aiff",
    "aif", "aifc", "ape", "wv", "mpc", "ac3", "dts", "amr", "mka", "caf", "dsf", "dff", "mod",
    "xm", "it", "s3m",
    // Everyday, Pro & Game Audio (additional beyond already-listed aif/aifc/m4b/m4p/oga)
    "m4r", "spx", "weba", "mp2", "mp1", "eac3", "dtshd", "ac4", "tta", "au", "snd", "voc", "qoa",
    "brstm", "oma", "gsm", "sbc", "binka", "qta", "tak", "shn", "truehd", "mlp", "w64", "sox",
    "adx", "hca", "fsb", "bfstm", "xwma", "vag", "xvag", "xa", "qcp", "dss", "ast", "ircam",
    // libopenmpt Tracker Modules (59)
    "mptm", "med", "mtm", "669", "667", "far", "ult", "stm", "okt", "dbm", "dmf", "dsm", "dsym",
    "dtm", "psm", "ptm", "mo3", "umx", "ams", "mdl", "mt2", "nst", "oxm", "plm", "pt36", "rtm",
    "sfx", "sfx2", "smod", "st26", "stk", "stx", "symmod", "wow", "j2b", "gdm", "imf", "ims",
    "ice", "gtk", "gt2", "fc", "fc13", "fc14", "digi", "cba", "c67", "etx", "fmt", "fst", "ftm",
    "gmc", "m15", "mmcmp", "mms", "puma", "tcb", "unic", "xpk",
];

/// Canonical list of all recognized Document file extensions (15).
pub const ALL_DOCUMENT_EXTENSIONS: &[&str] = &[
    "pdf", "xps", "oxps", "epub", "fb2", "mobi", "cbz", "xhtml", "djvu", "djv", "ps", "eps",
    "docx", "odt", "pptx",
];

/// Canonical list of all recognized Data, Spreadsheet, Database & Code extensions (incl. dotfile names).
pub const ALL_DATA_CODE_EXTENSIONS: &[&str] = &[
    // Text & Markup
    "txt", "log", "lang", "pgn", "fen", "env", "gitignore", "editorconfig",
    "md", "markdown", "rtf", "rst", "adoc", "org", "textile", "typ",
    "srt", "vtt", "ass", "ssa", "lrc",
    // Structured Data
    "json", "jsonc", "json5", "jsonl", "ndjson", "yaml", "yml", "toml",
    "xml", "xspf", "plist", "csproj", "vcxproj", "props", "targets",
    "ini", "cfg", "conf", "properties", "bson",
    // Spreadsheets
    "csv", "tsv", "xlsx", "xlsm", "xlsb", "xls", "ods",
    // Databases
    "sqlite", "sqlite3", "db", "db3", "s3db",
    // Code (50+ languages)
    "rs", "py", "pyw", "pyi", "js", "jsx", "mjs", "cjs", "ts", "tsx",
    "c", "h", "cpp", "hpp", "cc", "cxx", "hh", "cs", "java", "kt", "kts",
    "go", "swift", "rb", "php", "lua", "sql", "r", "dart", "zig", "nim",
    "vue", "svelte", "html", "htm", "css", "scss", "less", "sass",
    "sh", "bash", "zsh", "fish", "bat", "cmd", "ps1", "psm1",
    "cmake", "gradle", "glsl", "hlsl", "wgsl", "vert", "frag",
    "sol", "mm", "m", "pl", "pm", "ex", "exs", "erl", "hs", "ml",
    "scala", "groovy", "tf", "hcl", "nix", "proto", "graphql", "gql",
    "wat", "s", "asm", "tex", "bib", "diff", "patch",
];

/// Canonical list of all recognized 3D Model file extensions (31 unique; `.amf` is magic-gated
/// to `Model3DFormat::Amf` for XML/ZIP vs `AudioFormat::Tracker` for ASYLUM/DSMI binary, and `.ase`
/// is magic-gated to `Model3DFormat::Ase` for `*3DSMAX_ASCIIEXPORT` vs `ImageFormat::Aseprite`,
/// so static cross-container overlap across all 7 containers stays strictly zero).
pub const ALL_MODEL3D_EXTENSIONS: &[&str] = &[
    // Native pure-Rust / static ufbx (13 statically unambiguous; .amf is magic-gated)
    "glb", "gltf", "fbx", "obj", "stl", "ply", "3mf", "vox", "md2", "pcd", "xyz", "bbmodel", "off",
    // Assimp Layer B (12 statically unambiguous; .ase is magic-gated)
    "dae", "kmz", "3ds", "wrl", "x", "bvh", "lwo", "md3", "md5mesh", "smd", "ac", "nff",
    // Blender headless bridge (6)
    "blend", "usd", "usda", "usdc", "usdz", "abc",
];

/// Canonical list of all recognized Archive & Disk-Image candidate extensions (62 total:
/// 24 pure-Rust Layer A + 38 optional 7-Zip Layer B; strictly zero overlap with all 6 other
/// container lists and `EXCLUDED_MEDIA_EXTENSIONS`).
pub const ALL_ARCHIVE_EXTENSIONS: &[&str] = &[
    // Layer A — pure-Rust native (24)
    "zip", "sb3", "jar", "apk", "gmd2", "brarchive",
    "tar", "cbt", "tgz", "tbz2", "txz", "tzst",
    "gz", "bz2", "xz", "zst", "lzma",
    "7z", "cb7",
    "ar", "cpio", "wad", "b64", "ihex",
    // Layer B — optional 7-Zip backend (38)
    "rar", "cbr", "iso", "udf", "dmg", "vhd", "vhdx", "vmdk", "qcow", "qcow2", "vdi",
    "mbr", "gpt", "apfs", "hfs", "ntfs", "fat", "ext", "squashfs", "cramfs",
    "wim", "simg", "cab", "msi", "nsis", "chm", "hxs", "rpm", "xar",
    "arj", "lzh", "z", "lzma86", "mslz", "mub", "pmd", "scap", "001",
];

/// Canonical list of all recognized Font file extensions (10; strictly zero overlap with all
/// other 8 container lists and `EXCLUDED_MEDIA_EXTENSIONS`).
pub const ALL_FONT_EXTENSIONS: &[&str] = &[
    "ttf", "otf", "ttc", "otc", "woff", "woff2", "pfb", "pfa", "bdf", "pcf",
];

/// Canonical list of all recognized Photometric luminaire file extensions (2; strictly zero
/// overlap with all other 8 container lists and `EXCLUDED_MEDIA_EXTENSIONS`).
pub const ALL_PHOTOMETRIC_EXTENSIONS: &[&str] = &["ies", "ldt"];

/// Strictly excluded binary/pseudo/MIDI extensions (16 — never classified as media; `pfa` and
/// `pfb` graduated into `ALL_FONT_EXTENSIONS`).
pub const EXCLUDED_MEDIA_EXTENSIONS: &[&str] = &[
    "bin", "data", "amf", "ace", "msl", "pcl", "vst", "rgb", "rgba", "rawvideo", "png24", "png32",
    "concat", "lavfi", "mid", "midi",
];

/// Returns `true` if `bytes` contain valid repeating MPEG-TS (`0x47` at `0, 188[, 376]`) or
/// 192-byte M2TS (`0x47` at `4, 196[, 388]`) sync bytes.
pub fn is_mpeg_ts_bytes(bytes: &[u8]) -> bool {
    if bytes.len() > 376 && bytes[0] == 0x47 && bytes[188] == 0x47 && bytes[376] == 0x47 {
        return true;
    }
    if (189..=376).contains(&bytes.len()) && bytes[0] == 0x47 && bytes[188] == 0x47 {
        return true;
    }
    if bytes.len() > 388 && bytes[4] == 0x47 && bytes[196] == 0x47 && bytes[388] == 0x47 {
        return true;
    }
    if (197..=388).contains(&bytes.len()) && bytes[4] == 0x47 && bytes[196] == 0x47 {
        return true;
    }
    false
}

/// High-level media container kind across all 9 GGU Viewer pillars.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Default, Serialize, Deserialize)]
pub enum ContainerKind {
    #[default]
    Image,
    Video,
    Audio,
    Document,
    DataCode,
    Model3D,
    Archive,
    Font,
    Photometric,
}

/// Every outline, web, PostScript Type 1, and bitmap font format recognized by `viewer-core`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum FontFormat {
    Ttf,
    Otf,
    Ttc,
    Otc,
    Woff,
    Woff2,
    Pfb,
    Pfa,
    Bdf,
    Pcf,
}

impl FontFormat {
    pub fn display_name(self) -> &'static str {
        match self {
            Self::Ttf => "TrueType Font",
            Self::Otf => "OpenType Font",
            Self::Ttc => "TrueType Collection",
            Self::Otc => "OpenType Collection",
            Self::Woff => "WOFF 1.0 Web Font",
            Self::Woff2 => "WOFF 2.0 Web Font",
            Self::Pfb => "PostScript Type 1 (PFB)",
            Self::Pfa => "PostScript Type 1 (PFA)",
            Self::Bdf => "Glyph Bitmap Distribution (BDF)",
            Self::Pcf => "Portable Compiled Font (PCF)",
        }
    }

    pub fn mime(self) -> &'static str {
        match self {
            Self::Ttf => "font/ttf",
            Self::Otf => "font/otf",
            Self::Ttc | Self::Otc => "font/collection",
            Self::Woff => "font/woff",
            Self::Woff2 => "font/woff2",
            Self::Pfb | Self::Pfa => "application/x-font-type1",
            Self::Bdf => "application/x-font-bdf",
            Self::Pcf => "application/x-font-pcf",
        }
    }

    pub fn expected_extensions(self) -> &'static [&'static str] {
        match self {
            Self::Ttf => &["ttf"],
            Self::Otf => &["otf"],
            Self::Ttc => &["ttc"],
            Self::Otc => &["otc"],
            Self::Woff => &["woff"],
            Self::Woff2 => &["woff2"],
            Self::Pfb => &["pfb"],
            Self::Pfa => &["pfa"],
            Self::Bdf => &["bdf"],
            Self::Pcf => &["pcf"],
        }
    }

    pub fn from_extension(ext: &str) -> Option<Self> {
        match ext.to_ascii_lowercase().trim_start_matches('.') {
            "ttf" => Some(Self::Ttf),
            "otf" => Some(Self::Otf),
            "ttc" => Some(Self::Ttc),
            "otc" => Some(Self::Otc),
            "woff" => Some(Self::Woff),
            "woff2" => Some(Self::Woff2),
            "pfb" => Some(Self::Pfb),
            "pfa" => Some(Self::Pfa),
            "bdf" => Some(Self::Bdf),
            "pcf" => Some(Self::Pcf),
            _ => None,
        }
    }

    pub fn is_bitmap(self) -> bool {
        matches!(self, Self::Bdf | Self::Pcf)
    }

    pub fn is_web_font(self) -> bool {
        matches!(self, Self::Woff | Self::Woff2)
    }

    pub fn is_type1(self) -> bool {
        matches!(self, Self::Pfb | Self::Pfa)
    }

    pub fn is_collection(self) -> bool {
        matches!(self, Self::Ttc | Self::Otc)
    }
}

/// Every photometric luminaire distribution format recognized by `viewer-core`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum PhotometricFormat {
    Ies,
    Ldt,
}

impl PhotometricFormat {
    pub fn display_name(self) -> &'static str {
        match self {
            Self::Ies => "IESNA LM-63 Photometric",
            Self::Ldt => "EULUMDAT Photometric",
        }
    }

    pub fn mime(self) -> &'static str {
        match self {
            Self::Ies => "application/x-iesna-lm63",
            Self::Ldt => "application/x-eulumdat",
        }
    }

    pub fn expected_extensions(self) -> &'static [&'static str] {
        match self {
            Self::Ies => &["ies"],
            Self::Ldt => &["ldt"],
        }
    }

    pub fn from_extension(ext: &str) -> Option<Self> {
        match ext.to_ascii_lowercase().trim_start_matches('.') {
            "ies" => Some(Self::Ies),
            "ldt" => Some(Self::Ldt),
            _ => None,
        }
    }
}

/// Every archive, compressed stream, firmware, and disk-image format recognized by `viewer-core`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum ArchiveFormat {
    // Layer A — pure-Rust native (24 extension candidates)
    Zip,
    Sb3,
    Jar,
    Apk,
    Gmd2,
    BrArchive,
    Tar,
    Cbt,
    TarGz,
    TarBz2,
    TarXz,
    TarZst,
    Gz,
    Bz2,
    Xz,
    Zst,
    Lzma,
    SevenZ,
    Cb7,
    Ar,
    Cpio,
    Wad,
    B64,
    IHex,
    // Layer B — optional 7-Zip backend (38 extension candidates)
    Rar,
    Cbr,
    Iso,
    Udf,
    Dmg,
    Vhd,
    Vhdx,
    Vmdk,
    Qcow,
    Qcow2,
    Vdi,
    Mbr,
    Gpt,
    Apfs,
    Hfs,
    Ntfs,
    Fat,
    Ext,
    SquashFs,
    CramFs,
    Wim,
    Simg,
    Cab,
    Msi,
    Nsis,
    Chm,
    Hxs,
    Rpm,
    Xar,
    Arj,
    Lzh,
    CompressZ,
    Lzma86,
    Mslz,
    Mub,
    Pmd,
    Scap,
    SplitVolume,
}

impl ArchiveFormat {
    /// True if handled natively in pure Rust without requiring optional `7z.exe`.
    pub fn is_native_layer_a(self) -> bool {
        matches!(
            self,
            Self::Zip
                | Self::Sb3
                | Self::Jar
                | Self::Apk
                | Self::Gmd2
                | Self::BrArchive
                | Self::Tar
                | Self::Cbt
                | Self::TarGz
                | Self::TarBz2
                | Self::TarXz
                | Self::TarZst
                | Self::Gz
                | Self::Bz2
                | Self::Xz
                | Self::Zst
                | Self::Lzma
                | Self::SevenZ
                | Self::Cb7
                | Self::Ar
                | Self::Cpio
                | Self::Wad
                | Self::B64
                | Self::IHex
        )
    }

    /// True if handled by the optional Layer B `7z.exe` backend.
    pub fn is_sevenz_layer_b(self) -> bool {
        !self.is_native_layer_a()
    }

    pub fn display_name(self) -> &'static str {
        match self {
            Self::Zip => "ZIP Archive",
            Self::Sb3 => "Scratch 3 Project",
            Self::Jar => "Java JAR",
            Self::Apk => "Android APK",
            Self::Gmd2 => "Geometry Dash Level",
            Self::BrArchive => "Brotli Archive",
            Self::Tar => "TAR Archive",
            Self::Cbt => "Comic Book TAR",
            Self::TarGz => "Gzipped TAR",
            Self::TarBz2 => "Bzip2 TAR",
            Self::TarXz => "XZ TAR",
            Self::TarZst => "Zstd TAR",
            Self::Gz => "GZIP Stream",
            Self::Bz2 => "BZIP2 Stream",
            Self::Xz => "XZ Stream",
            Self::Zst => "Zstandard Stream",
            Self::Lzma => "LZMA Stream",
            Self::SevenZ => "7-Zip Archive",
            Self::Cb7 => "Comic Book 7Z",
            Self::Ar => "Unix AR Archive",
            Self::Cpio => "CPIO Archive",
            Self::Wad => "Doom WAD",
            Self::B64 => "Base64 Payload",
            Self::IHex => "Intel HEX",
            Self::Rar => "RAR Archive",
            Self::Cbr => "Comic Book RAR",
            Self::Iso => "ISO 9660 Image",
            Self::Udf => "UDF Image",
            Self::Dmg => "Apple DMG Image",
            Self::Vhd => "Hyper-V VHD",
            Self::Vhdx => "Hyper-V VHDX",
            Self::Vmdk => "VMware VMDK",
            Self::Qcow => "QEMU QCOW",
            Self::Qcow2 => "QEMU QCOW2",
            Self::Vdi => "VirtualBox VDI",
            Self::Mbr => "MBR Partition Image",
            Self::Gpt => "GPT Partition Image",
            Self::Apfs => "Apple APFS Image",
            Self::Hfs => "Apple HFS Image",
            Self::Ntfs => "NTFS Volume Image",
            Self::Fat => "FAT Volume Image",
            Self::Ext => "Linux EXT Image",
            Self::SquashFs => "SquashFS Image",
            Self::CramFs => "CramFS Image",
            Self::Wim => "Windows WIM",
            Self::Simg => "Android Sparse Image",
            Self::Cab => "Windows Cabinet",
            Self::Msi => "Windows Installer MSI",
            Self::Nsis => "NSIS Installer",
            Self::Chm => "Compiled HTML Help",
            Self::Hxs => "Microsoft Help HXS",
            Self::Rpm => "RPM Package",
            Self::Xar => "XAR Archive",
            Self::Arj => "ARJ Archive",
            Self::Lzh => "LZH / LHA Archive",
            Self::CompressZ => "Unix Compress (.Z)",
            Self::Lzma86 => "LZMA86 Stream",
            Self::Mslz => "MSLZ Archive",
            Self::Mub => "MUB Archive",
            Self::Pmd => "PMD Archive",
            Self::Scap => "UEFI Capsule",
            Self::SplitVolume => "Split Archive (.001)",
        }
    }

    pub fn mime(self) -> &'static str {
        match self {
            Self::Zip | Self::Sb3 | Self::BrArchive => "application/zip",
            Self::Jar => "application/java-archive",
            Self::Apk => "application/vnd.android.package-archive",
            Self::Gmd2 => "application/octet-stream",
            Self::Tar | Self::Cbt => "application/x-tar",
            Self::TarGz => "application/gzip",
            Self::TarBz2 => "application/x-bzip2",
            Self::TarXz => "application/x-xz",
            Self::TarZst => "application/zstd",
            Self::Gz => "application/gzip",
            Self::Bz2 => "application/x-bzip2",
            Self::Xz => "application/x-xz",
            Self::Zst => "application/zstd",
            Self::Lzma | Self::Lzma86 => "application/x-lzma",
            Self::SevenZ | Self::Cb7 => "application/x-7z-compressed",
            Self::Ar => "application/x-archive",
            Self::Cpio => "application/x-cpio",
            Self::Wad => "application/x-doom",
            Self::B64 => "text/plain",
            Self::IHex => "text/plain",
            Self::Rar | Self::Cbr => "application/vnd.rar",
            Self::Iso => "application/x-iso9660-image",
            Self::Udf => "application/x-udf",
            Self::Dmg => "application/x-apple-diskimage",
            Self::Vhd | Self::Vhdx => "application/x-vhd",
            Self::Vmdk => "application/x-vmdk",
            Self::Qcow | Self::Qcow2 => "application/x-qcow",
            Self::Vdi => "application/x-virtualbox-vdi",
            Self::Cab => "application/vnd.ms-cab-compressed",
            Self::Msi => "application/x-msi",
            Self::Chm => "application/vnd.ms-htmlhelp",
            Self::Rpm => "application/x-rpm",
            Self::Xar => "application/x-xar",
            Self::Arj => "application/x-arj",
            Self::Lzh => "application/x-lzh-compressed",
            Self::CompressZ => "application/x-compress",
            _ => "application/octet-stream",
        }
    }

    pub fn expected_extensions(self) -> &'static [&'static str] {
        match self {
            Self::Zip => &["zip"],
            Self::Sb3 => &["sb3"],
            Self::Jar => &["jar"],
            Self::Apk => &["apk"],
            Self::Gmd2 => &["gmd2"],
            Self::BrArchive => &["brarchive"],
            Self::Tar => &["tar"],
            Self::Cbt => &["cbt"],
            Self::TarGz => &["tgz", "gz"],
            Self::TarBz2 => &["tbz2", "bz2"],
            Self::TarXz => &["txz", "xz"],
            Self::TarZst => &["tzst", "zst"],
            Self::Gz => &["gz"],
            Self::Bz2 => &["bz2"],
            Self::Xz => &["xz"],
            Self::Zst => &["zst"],
            Self::Lzma => &["lzma"],
            Self::SevenZ => &["7z"],
            Self::Cb7 => &["cb7"],
            Self::Ar => &["ar"],
            Self::Cpio => &["cpio"],
            Self::Wad => &["wad"],
            Self::B64 => &["b64"],
            Self::IHex => &["ihex"],
            Self::Rar => &["rar"],
            Self::Cbr => &["cbr"],
            Self::Iso => &["iso"],
            Self::Udf => &["udf"],
            Self::Dmg => &["dmg"],
            Self::Vhd => &["vhd"],
            Self::Vhdx => &["vhdx"],
            Self::Vmdk => &["vmdk"],
            Self::Qcow => &["qcow"],
            Self::Qcow2 => &["qcow2"],
            Self::Vdi => &["vdi"],
            Self::Mbr => &["mbr"],
            Self::Gpt => &["gpt"],
            Self::Apfs => &["apfs"],
            Self::Hfs => &["hfs"],
            Self::Ntfs => &["ntfs"],
            Self::Fat => &["fat"],
            Self::Ext => &["ext"],
            Self::SquashFs => &["squashfs"],
            Self::CramFs => &["cramfs"],
            Self::Wim => &["wim"],
            Self::Simg => &["simg"],
            Self::Cab => &["cab"],
            Self::Msi => &["msi"],
            Self::Nsis => &["nsis"],
            Self::Chm => &["chm"],
            Self::Hxs => &["hxs"],
            Self::Rpm => &["rpm"],
            Self::Xar => &["xar"],
            Self::Arj => &["arj"],
            Self::Lzh => &["lzh"],
            Self::CompressZ => &["z"],
            Self::Lzma86 => &["lzma86"],
            Self::Mslz => &["mslz"],
            Self::Mub => &["mub"],
            Self::Pmd => &["pmd"],
            Self::Scap => &["scap"],
            Self::SplitVolume => &["001"],
        }
    }

    /// Detect compound `.tar.*` suffixes before inspecting lone compressor extensions.
    pub fn compound_suffix_match(path: &Path) -> Option<Self> {
        let name = path.file_name()?.to_str()?.to_ascii_lowercase();
        if name.ends_with(".tar.gz") {
            Some(Self::TarGz)
        } else if name.ends_with(".tar.bz2") {
            Some(Self::TarBz2)
        } else if name.ends_with(".tar.xz") {
            Some(Self::TarXz)
        } else if name.ends_with(".tar.zst") {
            Some(Self::TarZst)
        } else {
            None
        }
    }

    /// Match a full path (checking compound `.tar.*` suffixes first, then single extension).
    pub fn from_path(path: &Path) -> Option<Self> {
        if let Some(compound) = Self::compound_suffix_match(path) {
            return Some(compound);
        }
        let ext = path.extension()?.to_str()?;
        Self::from_extension(ext)
    }

    pub fn from_extension(ext: &str) -> Option<Self> {
        match ext.to_ascii_lowercase().trim_start_matches('.') {
            "zip" => Some(Self::Zip),
            "sb3" => Some(Self::Sb3),
            "jar" => Some(Self::Jar),
            "apk" => Some(Self::Apk),
            "gmd2" => Some(Self::Gmd2),
            "brarchive" => Some(Self::BrArchive),
            "tar" => Some(Self::Tar),
            "cbt" => Some(Self::Cbt),
            "tgz" => Some(Self::TarGz),
            "tbz2" => Some(Self::TarBz2),
            "txz" => Some(Self::TarXz),
            "tzst" => Some(Self::TarZst),
            "gz" => Some(Self::Gz),
            "bz2" => Some(Self::Bz2),
            "xz" => Some(Self::Xz),
            "zst" => Some(Self::Zst),
            "lzma" => Some(Self::Lzma),
            "7z" => Some(Self::SevenZ),
            "cb7" => Some(Self::Cb7),
            "ar" => Some(Self::Ar),
            "cpio" => Some(Self::Cpio),
            "wad" => Some(Self::Wad),
            "b64" => Some(Self::B64),
            "ihex" => Some(Self::IHex),
            "rar" => Some(Self::Rar),
            "cbr" => Some(Self::Cbr),
            "iso" => Some(Self::Iso),
            "udf" => Some(Self::Udf),
            "dmg" => Some(Self::Dmg),
            "vhd" => Some(Self::Vhd),
            "vhdx" => Some(Self::Vhdx),
            "vmdk" => Some(Self::Vmdk),
            "qcow" => Some(Self::Qcow),
            "qcow2" => Some(Self::Qcow2),
            "vdi" => Some(Self::Vdi),
            "mbr" => Some(Self::Mbr),
            "gpt" => Some(Self::Gpt),
            "apfs" => Some(Self::Apfs),
            "hfs" => Some(Self::Hfs),
            "ntfs" => Some(Self::Ntfs),
            "fat" => Some(Self::Fat),
            "ext" => Some(Self::Ext),
            "squashfs" => Some(Self::SquashFs),
            "cramfs" => Some(Self::CramFs),
            "wim" => Some(Self::Wim),
            "simg" => Some(Self::Simg),
            "cab" => Some(Self::Cab),
            "msi" => Some(Self::Msi),
            "nsis" => Some(Self::Nsis),
            "chm" => Some(Self::Chm),
            "hxs" => Some(Self::Hxs),
            "rpm" => Some(Self::Rpm),
            "xar" => Some(Self::Xar),
            "arj" => Some(Self::Arj),
            "lzh" => Some(Self::Lzh),
            "z" => Some(Self::CompressZ),
            "lzma86" => Some(Self::Lzma86),
            "mslz" => Some(Self::Mslz),
            "mub" => Some(Self::Mub),
            "pmd" => Some(Self::Pmd),
            "scap" => Some(Self::Scap),
            "001" => Some(Self::SplitVolume),
            _ => None,
        }
    }
}

/// Every 3D model / point-cloud / voxel format recognized by `viewer-core`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum Model3DFormat {
    // Native pure-Rust / static ufbx (14)
    Glb,
    Gltf,
    Fbx,
    Obj,
    Stl,
    Ply,
    ThreeMf,
    Amf,
    Vox,
    Md2,
    Pcd,
    Xyz,
    Bbmodel,
    Off,
    // Assimp Layer B (13; `.ase` magic-gated against Aseprite)
    Dae,
    Kmz,
    ThreeDs,
    Wrl,
    X,
    Bvh,
    Lwo,
    Md3,
    Md5Mesh,
    Smd,
    Ase,
    Ac,
    Nff,
    // Blender headless bridge (6)
    Blend,
    Usd,
    Usda,
    Usdc,
    Usdz,
    Abc,
}

impl Model3DFormat {
    pub fn is_assimp_backend(self) -> bool {
        matches!(
            self,
            Self::Dae
                | Self::Kmz
                | Self::ThreeDs
                | Self::Wrl
                | Self::X
                | Self::Bvh
                | Self::Lwo
                | Self::Md3
                | Self::Md5Mesh
                | Self::Smd
                | Self::Ase
                | Self::Ac
                | Self::Nff
        )
    }

    pub fn is_blender_backend(self) -> bool {
        matches!(
            self,
            Self::Blend | Self::Usd | Self::Usda | Self::Usdc | Self::Usdz | Self::Abc
        )
    }

    pub fn mime(self) -> &'static str {
        match self {
            Self::Glb => "model/gltf-binary",
            Self::Gltf => "model/gltf+json",
            Self::Fbx => "application/octet-stream",
            Self::Obj => "model/obj",
            Self::Stl => "model/stl",
            Self::Ply => "application/x-ply",
            Self::ThreeMf => "model/3mf",
            Self::Amf => "application/x-amf",
            Self::Vox => "application/x-magicavoxel",
            Self::Md2 => "application/x-quake-md2",
            Self::Pcd => "application/x-pcd",
            Self::Xyz => "chemical/x-xyz",
            Self::Bbmodel => "application/x-blockbench+json",
            Self::Off => "application/x-geomview-off",
            Self::Dae => "model/vnd.collada+xml",
            Self::Kmz => "application/vnd.google-earth.kmz",
            Self::ThreeDs => "application/x-3ds",
            Self::Wrl => "model/vrml",
            Self::X => "model/x-directx",
            Self::Bvh => "application/x-bvh",
            Self::Lwo => "application/x-lwo",
            Self::Md3 => "application/x-quake-md3",
            Self::Md5Mesh => "application/x-idtech4-md5mesh",
            Self::Smd => "application/x-valve-smd",
            Self::Ase => "application/x-3dsmax-ase",
            Self::Ac => "application/x-ac3d",
            Self::Nff => "application/x-sense8-nff",
            Self::Blend => "application/x-blender",
            Self::Usd | Self::Usda | Self::Usdc => "model/vnd.usd",
            Self::Usdz => "model/vnd.usdz+zip",
            Self::Abc => "application/x-alembic",
        }
    }

    pub fn display_name(self) -> &'static str {
        match self {
            Self::Glb => "glTF Binary",
            Self::Gltf => "glTF 2.0",
            Self::Fbx => "FBX",
            Self::Obj => "Wavefront OBJ",
            Self::Stl => "STL",
            Self::Ply => "PLY",
            Self::ThreeMf => "3MF",
            Self::Amf => "AMF",
            Self::Vox => "MagicaVoxel VOX",
            Self::Md2 => "Quake II MD2",
            Self::Pcd => "PCD Point Cloud",
            Self::Xyz => "XYZ Point Cloud",
            Self::Bbmodel => "Blockbench Model",
            Self::Off => "OFF Mesh",
            Self::Dae => "COLLADA DAE",
            Self::Kmz => "Google Earth KMZ",
            Self::ThreeDs => "Autodesk 3DS",
            Self::Wrl => "VRML WRL",
            Self::X => "DirectX X",
            Self::Bvh => "BioVision BVH",
            Self::Lwo => "LightWave LWO",
            Self::Md3 => "Quake III MD3",
            Self::Md5Mesh => "id Tech 4 MD5",
            Self::Smd => "Valve SMD",
            Self::Ase => "3ds Max ASE",
            Self::Ac => "AC3D",
            Self::Nff => "Sense8 NFF",
            Self::Blend => "Blender Scene",
            Self::Usd => "Universal Scene Description",
            Self::Usda => "USD ASCII",
            Self::Usdc => "USD Crate",
            Self::Usdz => "USDZ Package",
            Self::Abc => "Alembic Cache",
        }
    }

    pub fn expected_extensions(self) -> &'static [&'static str] {
        match self {
            Self::Glb => &["glb"],
            Self::Gltf => &["gltf"],
            Self::Fbx => &["fbx"],
            Self::Obj => &["obj"],
            Self::Stl => &["stl"],
            Self::Ply => &["ply"],
            Self::ThreeMf => &["3mf"],
            Self::Amf => &["amf"],
            Self::Vox => &["vox"],
            Self::Md2 => &["md2"],
            Self::Pcd => &["pcd"],
            Self::Xyz => &["xyz"],
            Self::Bbmodel => &["bbmodel"],
            Self::Off => &["off"],
            Self::Dae => &["dae"],
            Self::Kmz => &["kmz"],
            Self::ThreeDs => &["3ds"],
            Self::Wrl => &["wrl"],
            Self::X => &["x"],
            Self::Bvh => &["bvh"],
            Self::Lwo => &["lwo"],
            Self::Md3 => &["md3"],
            Self::Md5Mesh => &["md5mesh"],
            Self::Smd => &["smd"],
            Self::Ase => &["ase"],
            Self::Ac => &["ac"],
            Self::Nff => &["nff"],
            Self::Blend => &["blend"],
            Self::Usd => &["usd"],
            Self::Usda => &["usda"],
            Self::Usdc => &["usdc"],
            Self::Usdz => &["usdz"],
            Self::Abc => &["abc"],
        }
    }

    /// Map a lowercase file extension (without leading dot) to a `Model3DFormat`, if statically
    /// unambiguous. Note: `"amf"` (AMF XML/ZIP vs tracker audio) and `"ase"` (3ds Max ASCII export
    /// vs Aseprite pixel art) intentionally return `None` here and are magic-gated in `sniff_bytes`.
    pub fn from_extension(ext: &str) -> Option<Self> {
        match ext.to_ascii_lowercase().trim_start_matches('.') {
            "glb" => Some(Self::Glb),
            "gltf" => Some(Self::Gltf),
            "fbx" => Some(Self::Fbx),
            "obj" => Some(Self::Obj),
            "stl" => Some(Self::Stl),
            "ply" => Some(Self::Ply),
            "3mf" => Some(Self::ThreeMf),
            "vox" => Some(Self::Vox),
            "md2" => Some(Self::Md2),
            "pcd" => Some(Self::Pcd),
            "xyz" => Some(Self::Xyz),
            "bbmodel" => Some(Self::Bbmodel),
            "off" => Some(Self::Off),
            "dae" => Some(Self::Dae),
            "kmz" => Some(Self::Kmz),
            "3ds" => Some(Self::ThreeDs),
            "wrl" => Some(Self::Wrl),
            "x" => Some(Self::X),
            "bvh" => Some(Self::Bvh),
            "lwo" => Some(Self::Lwo),
            "md3" => Some(Self::Md3),
            "md5mesh" => Some(Self::Md5Mesh),
            "smd" => Some(Self::Smd),
            "ac" => Some(Self::Ac),
            "nff" => Some(Self::Nff),
            "blend" => Some(Self::Blend),
            "usd" => Some(Self::Usd),
            "usda" => Some(Self::Usda),
            "usdc" => Some(Self::Usdc),
            "usdz" => Some(Self::Usdz),
            "abc" => Some(Self::Abc),
            _ => None,
        }
    }
}

/// Programming / shader / markup / shell language recognized for `DataCodeFormat::Code`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum CodeLang {
    Rust,
    Python,
    JavaScript,
    Jsx,
    TypeScript,
    Tsx,
    C,
    CHeader,
    Cpp,
    CppHeader,
    CSharp,
    Java,
    Kotlin,
    Go,
    Swift,
    Ruby,
    Php,
    Lua,
    Sql,
    R,
    Dart,
    Zig,
    Nim,
    Vue,
    Svelte,
    Html,
    Css,
    Scss,
    Less,
    Sass,
    Shell,
    Batch,
    PowerShell,
    CMake,
    Gradle,
    Glsl,
    Hlsl,
    Wgsl,
    Solidity,
    ObjectiveCpp,
    ObjectiveC,
    Perl,
    Elixir,
    Erlang,
    Haskell,
    OCaml,
    Scala,
    Groovy,
    Terraform,
    Nix,
    Protobuf,
    GraphQl,
    WebAssemblyText,
    Assembly,
    LaTeX,
    BibTeX,
    Diff,
}

impl CodeLang {
    pub fn display_name(self) -> &'static str {
        match self {
            Self::Rust => "Rust",
            Self::Python => "Python",
            Self::JavaScript => "JavaScript",
            Self::Jsx => "JSX",
            Self::TypeScript => "TypeScript",
            Self::Tsx => "TSX",
            Self::C => "C",
            Self::CHeader => "C Header",
            Self::Cpp => "C++",
            Self::CppHeader => "C++ Header",
            Self::CSharp => "C#",
            Self::Java => "Java",
            Self::Kotlin => "Kotlin",
            Self::Go => "Go",
            Self::Swift => "Swift",
            Self::Ruby => "Ruby",
            Self::Php => "PHP",
            Self::Lua => "Lua",
            Self::Sql => "SQL",
            Self::R => "R",
            Self::Dart => "Dart",
            Self::Zig => "Zig",
            Self::Nim => "Nim",
            Self::Vue => "Vue",
            Self::Svelte => "Svelte",
            Self::Html => "HTML",
            Self::Css => "CSS",
            Self::Scss => "SCSS",
            Self::Less => "Less",
            Self::Sass => "Sass",
            Self::Shell => "Shell",
            Self::Batch => "Batch",
            Self::PowerShell => "PowerShell",
            Self::CMake => "CMake",
            Self::Gradle => "Gradle",
            Self::Glsl => "GLSL",
            Self::Hlsl => "HLSL",
            Self::Wgsl => "WGSL",
            Self::Solidity => "Solidity",
            Self::ObjectiveCpp => "Objective-C++",
            Self::ObjectiveC => "Objective-C",
            Self::Perl => "Perl",
            Self::Elixir => "Elixir",
            Self::Erlang => "Erlang",
            Self::Haskell => "Haskell",
            Self::OCaml => "OCaml",
            Self::Scala => "Scala",
            Self::Groovy => "Groovy",
            Self::Terraform => "Terraform / HCL",
            Self::Nix => "Nix",
            Self::Protobuf => "Protocol Buffers",
            Self::GraphQl => "GraphQL",
            Self::WebAssemblyText => "WebAssembly Text",
            Self::Assembly => "Assembly",
            Self::LaTeX => "LaTeX",
            Self::BibTeX => "BibTeX",
            Self::Diff => "Diff / Patch",
        }
    }

    /// Best-matching extension recognized by `syntect::parsing::SyntaxSet::load_defaults_newlines()`.
    pub fn syntect_extension(self) -> &'static str {
        match self {
            Self::Rust | Self::Wgsl | Self::Zig | Self::Solidity => "rs",
            Self::Python | Self::Nim => "py",
            Self::JavaScript | Self::Jsx | Self::TypeScript | Self::Tsx => "js",
            Self::C | Self::Glsl | Self::Hlsl => "c",
            Self::CHeader => "h",
            Self::Cpp => "cpp",
            Self::CppHeader => "hpp",
            Self::CSharp => "cs",
            Self::Java | Self::Kotlin => "java",
            Self::Go => "go",
            Self::Swift => "swift",
            Self::Ruby | Self::Elixir => "rb",
            Self::Php => "php",
            Self::Lua => "lua",
            Self::Sql => "sql",
            Self::R => "r",
            Self::Dart => "java",
            Self::Vue | Self::Svelte | Self::Html => "html",
            Self::Css | Self::Scss | Self::Less | Self::Sass => "css",
            Self::Shell | Self::Nix | Self::Terraform => "sh",
            Self::Batch => "bat",
            Self::PowerShell => "ps1",
            Self::CMake => "cmake",
            Self::Gradle | Self::Groovy => "groovy",
            Self::ObjectiveCpp => "mm",
            Self::ObjectiveC => "m",
            Self::Perl => "pl",
            Self::Erlang => "erl",
            Self::Haskell => "hs",
            Self::OCaml => "ml",
            Self::Scala => "scala",
            Self::Protobuf | Self::GraphQl => "js",
            Self::WebAssemblyText => "lisp",
            Self::Assembly => "asm",
            Self::LaTeX => "tex",
            Self::BibTeX => "bib",
            Self::Diff => "diff",
        }
    }

    pub fn from_extension(ext: &str) -> Option<Self> {
        match ext.to_ascii_lowercase().as_str() {
            "rs" => Some(Self::Rust),
            "py" | "pyw" | "pyi" => Some(Self::Python),
            "js" | "mjs" | "cjs" => Some(Self::JavaScript),
            "jsx" => Some(Self::Jsx),
            "ts" => Some(Self::TypeScript),
            "tsx" => Some(Self::Tsx),
            "c" => Some(Self::C),
            "h" => Some(Self::CHeader),
            "cpp" | "cc" | "cxx" => Some(Self::Cpp),
            "hpp" | "hh" => Some(Self::CppHeader),
            "cs" => Some(Self::CSharp),
            "java" => Some(Self::Java),
            "kt" | "kts" => Some(Self::Kotlin),
            "go" => Some(Self::Go),
            "swift" => Some(Self::Swift),
            "rb" => Some(Self::Ruby),
            "php" => Some(Self::Php),
            "lua" => Some(Self::Lua),
            "sql" => Some(Self::Sql),
            "r" => Some(Self::R),
            "dart" => Some(Self::Dart),
            "zig" => Some(Self::Zig),
            "nim" => Some(Self::Nim),
            "vue" => Some(Self::Vue),
            "svelte" => Some(Self::Svelte),
            "html" | "htm" => Some(Self::Html),
            "css" => Some(Self::Css),
            "scss" => Some(Self::Scss),
            "less" => Some(Self::Less),
            "sass" => Some(Self::Sass),
            "sh" | "bash" | "zsh" | "fish" => Some(Self::Shell),
            "bat" | "cmd" => Some(Self::Batch),
            "ps1" | "psm1" => Some(Self::PowerShell),
            "cmake" => Some(Self::CMake),
            "gradle" => Some(Self::Gradle),
            "glsl" | "vert" | "frag" => Some(Self::Glsl),
            "hlsl" => Some(Self::Hlsl),
            "wgsl" => Some(Self::Wgsl),
            "sol" => Some(Self::Solidity),
            "mm" => Some(Self::ObjectiveCpp),
            "m" => Some(Self::ObjectiveC),
            "pl" | "pm" => Some(Self::Perl),
            "ex" | "exs" => Some(Self::Elixir),
            "erl" => Some(Self::Erlang),
            "hs" => Some(Self::Haskell),
            "ml" => Some(Self::OCaml),
            "scala" => Some(Self::Scala),
            "groovy" => Some(Self::Groovy),
            "tf" | "hcl" => Some(Self::Terraform),
            "nix" => Some(Self::Nix),
            "proto" => Some(Self::Protobuf),
            "graphql" | "gql" => Some(Self::GraphQl),
            "wat" => Some(Self::WebAssemblyText),
            "s" | "asm" => Some(Self::Assembly),
            "tex" => Some(Self::LaTeX),
            "bib" => Some(Self::BibTeX),
            "diff" | "patch" => Some(Self::Diff),
            _ => None,
        }
    }
}

/// Every text, markup, structured-data, spreadsheet, database, and code format recognized by `viewer-core`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum DataCodeFormat {
    // Text & Markup
    PlainText,
    Markdown,
    Rtf,
    RestructuredText,
    Subtitle,
    // Structured Data
    Json,
    Jsonc,
    Json5,
    Jsonl,
    Yaml,
    Toml,
    Xml,
    Ini,
    Bson,
    // Spreadsheets
    Csv,
    Tsv,
    Xlsx,
    Xlsb,
    Xls,
    Ods,
    // Databases
    Sqlite,
    // Source Code
    Code(CodeLang),
}

impl DataCodeFormat {
    pub fn mime(self) -> &'static str {
        match self {
            Self::PlainText | Self::RestructuredText | Self::Subtitle => "text/plain",
            Self::Markdown => "text/markdown",
            Self::Rtf => "application/rtf",
            Self::Json | Self::Jsonc | Self::Json5 => "application/json",
            Self::Jsonl => "application/x-ndjson",
            Self::Yaml => "application/yaml",
            Self::Toml => "application/toml",
            Self::Xml => "application/xml",
            Self::Ini => "text/plain",
            Self::Bson => "application/bson",
            Self::Csv => "text/csv",
            Self::Tsv => "text/tab-separated-values",
            Self::Xlsx => "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            Self::Xlsb => "application/vnd.ms-excel.sheet.binary.macroEnabled.12",
            Self::Xls => "application/vnd.ms-excel",
            Self::Ods => "application/vnd.oasis.opendocument.spreadsheet",
            Self::Sqlite => "application/vnd.sqlite3",
            Self::Code(_) => "text/plain",
        }
    }

    pub fn display_name(self) -> &'static str {
        match self {
            Self::PlainText => "Plain Text",
            Self::Markdown => "Markdown",
            Self::Rtf => "RTF",
            Self::RestructuredText => "Markup",
            Self::Subtitle => "Subtitle",
            Self::Json => "JSON",
            Self::Jsonc => "JSONC",
            Self::Json5 => "JSON5",
            Self::Jsonl => "JSONL",
            Self::Yaml => "YAML",
            Self::Toml => "TOML",
            Self::Xml => "XML",
            Self::Ini => "INI / Config",
            Self::Bson => "BSON",
            Self::Csv => "CSV",
            Self::Tsv => "TSV",
            Self::Xlsx => "Excel (XLSX)",
            Self::Xlsb => "Excel (XLSB)",
            Self::Xls => "Excel (XLS)",
            Self::Ods => "Spreadsheet (ODS)",
            Self::Sqlite => "SQLite",
            Self::Code(lang) => lang.display_name(),
        }
    }

    pub fn syntect_extension(self) -> &'static str {
        match self {
            Self::Json | Self::Jsonc | Self::Json5 | Self::Jsonl | Self::Bson => "json",
            Self::Yaml => "yaml",
            Self::Toml => "ini",
            Self::Xml => "xml",
            Self::Ini => "ini",
            Self::Markdown => "md",
            Self::Code(lang) => lang.syntect_extension(),
            _ => "txt",
        }
    }

    pub fn is_tree_format(self) -> bool {
        matches!(
            self,
            Self::Json
                | Self::Jsonc
                | Self::Json5
                | Self::Jsonl
                | Self::Yaml
                | Self::Toml
                | Self::Xml
                | Self::Ini
                | Self::Bson
        )
    }

    pub fn is_spreadsheet(self) -> bool {
        matches!(
            self,
            Self::Csv | Self::Tsv | Self::Xlsx | Self::Xlsb | Self::Xls | Self::Ods
        )
    }

    pub fn is_sqlite(self) -> bool {
        matches!(self, Self::Sqlite)
    }

    pub fn is_markdown(self) -> bool {
        matches!(self, Self::Markdown)
    }

    pub fn is_tabular(self) -> bool {
        self.is_spreadsheet() || self.is_sqlite()
    }

    pub fn expected_extensions(self) -> &'static [&'static str] {
        match self {
            Self::PlainText => &[
                "txt", "log", "lang", "pgn", "fen", "env", "gitignore", "editorconfig",
            ],
            Self::Markdown => &["md", "markdown"],
            Self::Rtf => &["rtf"],
            Self::RestructuredText => &["rst", "adoc", "org", "textile", "typ"],
            Self::Subtitle => &["srt", "vtt", "ass", "ssa", "lrc"],
            Self::Json => &["json"],
            Self::Jsonc => &["jsonc"],
            Self::Json5 => &["json5"],
            Self::Jsonl => &["jsonl", "ndjson"],
            Self::Yaml => &["yaml", "yml"],
            Self::Toml => &["toml"],
            Self::Xml => &[
                "xml", "xspf", "plist", "csproj", "vcxproj", "props", "targets",
            ],
            Self::Ini => &["ini", "cfg", "conf", "properties"],
            Self::Bson => &["bson"],
            Self::Csv => &["csv"],
            Self::Tsv => &["tsv"],
            Self::Xlsx => &["xlsx", "xlsm"],
            Self::Xlsb => &["xlsb"],
            Self::Xls => &["xls"],
            Self::Ods => &["ods"],
            Self::Sqlite => &["sqlite", "sqlite3", "db", "db3", "s3db"],
            Self::Code(lang) => match lang {
                CodeLang::Rust => &["rs"],
                CodeLang::Python => &["py", "pyw", "pyi"],
                CodeLang::JavaScript => &["js", "mjs", "cjs"],
                CodeLang::Jsx => &["jsx"],
                CodeLang::TypeScript => &["ts"],
                CodeLang::Tsx => &["tsx"],
                CodeLang::C => &["c"],
                CodeLang::CHeader => &["h"],
                CodeLang::Cpp => &["cpp", "cc", "cxx"],
                CodeLang::CppHeader => &["hpp", "hh"],
                CodeLang::CSharp => &["cs"],
                CodeLang::Java => &["java"],
                CodeLang::Kotlin => &["kt", "kts"],
                CodeLang::Go => &["go"],
                CodeLang::Swift => &["swift"],
                CodeLang::Ruby => &["rb"],
                CodeLang::Php => &["php"],
                CodeLang::Lua => &["lua"],
                CodeLang::Sql => &["sql"],
                CodeLang::R => &["r"],
                CodeLang::Dart => &["dart"],
                CodeLang::Zig => &["zig"],
                CodeLang::Nim => &["nim"],
                CodeLang::Vue => &["vue"],
                CodeLang::Svelte => &["svelte"],
                CodeLang::Html => &["html", "htm"],
                CodeLang::Css => &["css"],
                CodeLang::Scss => &["scss"],
                CodeLang::Less => &["less"],
                CodeLang::Sass => &["sass"],
                CodeLang::Shell => &["sh", "bash", "zsh", "fish"],
                CodeLang::Batch => &["bat", "cmd"],
                CodeLang::PowerShell => &["ps1", "psm1"],
                CodeLang::CMake => &["cmake"],
                CodeLang::Gradle => &["gradle"],
                CodeLang::Glsl => &["glsl", "vert", "frag"],
                CodeLang::Hlsl => &["hlsl"],
                CodeLang::Wgsl => &["wgsl"],
                CodeLang::Solidity => &["sol"],
                CodeLang::ObjectiveCpp => &["mm"],
                CodeLang::ObjectiveC => &["m"],
                CodeLang::Perl => &["pl", "pm"],
                CodeLang::Elixir => &["ex", "exs"],
                CodeLang::Erlang => &["erl"],
                CodeLang::Haskell => &["hs"],
                CodeLang::OCaml => &["ml"],
                CodeLang::Scala => &["scala"],
                CodeLang::Groovy => &["groovy"],
                CodeLang::Terraform => &["tf", "hcl"],
                CodeLang::Nix => &["nix"],
                CodeLang::Protobuf => &["proto"],
                CodeLang::GraphQl => &["graphql", "gql"],
                CodeLang::WebAssemblyText => &["wat"],
                CodeLang::Assembly => &["s", "asm"],
                CodeLang::LaTeX => &["tex"],
                CodeLang::BibTeX => &["bib"],
                CodeLang::Diff => &["diff", "patch"],
            },
        }
    }

    pub fn from_extension(ext: &str) -> Option<Self> {
        let lower = ext.to_ascii_lowercase();
        let s = lower.trim_start_matches('.');
        if let Some(lang) = CodeLang::from_extension(s) {
            return Some(Self::Code(lang));
        }
        match s {
            "txt" | "log" | "lang" | "pgn" | "fen" | "env" | "gitignore" | "editorconfig" => {
                Some(Self::PlainText)
            }
            "md" | "markdown" => Some(Self::Markdown),
            "rtf" => Some(Self::Rtf),
            "rst" | "adoc" | "org" | "textile" | "typ" => Some(Self::RestructuredText),
            "srt" | "vtt" | "ass" | "ssa" | "lrc" => Some(Self::Subtitle),
            "json" => Some(Self::Json),
            "jsonc" => Some(Self::Jsonc),
            "json5" => Some(Self::Json5),
            "jsonl" | "ndjson" => Some(Self::Jsonl),
            "yaml" | "yml" => Some(Self::Yaml),
            "toml" => Some(Self::Toml),
            "xml" | "xspf" | "plist" | "csproj" | "vcxproj" | "props" | "targets" => {
                Some(Self::Xml)
            }
            "ini" | "cfg" | "conf" | "properties" => Some(Self::Ini),
            "bson" => Some(Self::Bson),
            "csv" => Some(Self::Csv),
            "tsv" => Some(Self::Tsv),
            "xlsx" | "xlsm" => Some(Self::Xlsx),
            "xlsb" => Some(Self::Xlsb),
            "xls" => Some(Self::Xls),
            "ods" => Some(Self::Ods),
            "sqlite" | "sqlite3" | "db" | "db3" | "s3db" => Some(Self::Sqlite),
            _ => None,
        }
    }

    /// Resolve a `DataCodeFormat` from a full file path, supporting dotfiles (`.env`,
    /// `.gitignore`, `.editorconfig`) when `Path::extension()` returns `None`.
    pub fn from_path(path: &Path) -> Option<Self> {
        if let Some(ext) = path.extension().and_then(|e| e.to_str()) {
            if let Some(fmt) = Self::from_extension(ext) {
                return Some(fmt);
            }
        }
        let file_name = path.file_name()?.to_str()?.to_ascii_lowercase();
        match file_name.as_str() {
            ".env" | ".gitignore" | ".editorconfig" => Some(Self::PlainText),
            "cmakelists.txt" => Some(Self::Code(CodeLang::CMake)),
            _ => {
                if file_name.starts_with(".env.") {
                    Some(Self::PlainText)
                } else {
                    None
                }
            }
        }
    }
}

/// Every document container format recognized by `viewer-core`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum DocumentFormat {
    Pdf,
    Xps,
    Oxps,
    Epub,
    Fb2,
    Mobi,
    Cbz,
    Xhtml,
    Djvu,
    Ps,
    Eps,
    Docx,
    Odt,
    Pptx,
}

impl DocumentFormat {
    pub fn mime(self) -> &'static str {
        match self {
            Self::Pdf => "application/pdf",
            Self::Xps => "application/vnd.ms-xpsdocument",
            Self::Oxps => "application/oxps",
            Self::Epub => "application/epub+zip",
            Self::Fb2 => "application/x-fictionbook+xml",
            Self::Mobi => "application/x-mobipocket-ebook",
            Self::Cbz => "application/vnd.comicbook+zip",
            Self::Xhtml => "application/xhtml+xml",
            Self::Djvu => "image/vnd.djvu",
            Self::Ps => "application/postscript",
            Self::Eps => "application/postscript",
            Self::Docx => "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            Self::Odt => "application/vnd.oasis.opendocument.text",
            Self::Pptx => {
                "application/vnd.openxmlformats-officedocument.presentationml.presentation"
            }
        }
    }

    pub fn expected_extensions(self) -> &'static [&'static str] {
        match self {
            Self::Pdf => &["pdf"],
            Self::Xps => &["xps"],
            Self::Oxps => &["oxps"],
            Self::Epub => &["epub"],
            Self::Fb2 => &["fb2"],
            Self::Mobi => &["mobi"],
            Self::Cbz => &["cbz"],
            Self::Xhtml => &["xhtml"],
            Self::Djvu => &["djvu", "djv"],
            Self::Ps => &["ps"],
            Self::Eps => &["eps"],
            Self::Docx => &["docx"],
            Self::Odt => &["odt"],
            Self::Pptx => &["pptx"],
        }
    }

    /// Map a lowercase file extension (without leading dot) to a `DocumentFormat`, if recognized.
    pub fn from_extension(ext: &str) -> Option<Self> {
        match ext.to_ascii_lowercase().as_str() {
            "pdf" => Some(Self::Pdf),
            "xps" => Some(Self::Xps),
            "oxps" => Some(Self::Oxps),
            "epub" => Some(Self::Epub),
            "fb2" => Some(Self::Fb2),
            "mobi" => Some(Self::Mobi),
            "cbz" => Some(Self::Cbz),
            "xhtml" => Some(Self::Xhtml),
            "djvu" | "djv" => Some(Self::Djvu),
            "ps" => Some(Self::Ps),
            "eps" => Some(Self::Eps),
            "docx" => Some(Self::Docx),
            "odt" => Some(Self::Odt),
            "pptx" => Some(Self::Pptx),
            _ => None,
        }
    }

    /// True if this format is rendered natively via MuPDF (`mutool.exe`).
    pub fn is_mupdf_supported(self) -> bool {
        matches!(
            self,
            Self::Pdf | Self::Xps | Self::Oxps | Self::Epub | Self::Fb2 | Self::Mobi | Self::Xhtml
        )
    }

    /// True if this format is parsed by the pure-Rust Office reader.
    pub fn is_office(self) -> bool {
        matches!(self, Self::Docx | Self::Odt | Self::Pptx)
    }

    /// True if this format is handled by the pure-Rust CBZ comic reader.
    pub fn is_cbz(self) -> bool {
        matches!(self, Self::Cbz)
    }
}

/// Every audio container format recognized by `viewer-core`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum AudioFormat {
    Mp3,
    Wav,
    Flac,
    Ogg,
    Opus,
    M4a,
    Aac,
    Alac,
    Wma,
    Aiff,
    Ape,
    Wv,
    Mpc,
    Ac3,
    Dts,
    Amr,
    Mka,
    Caf,
    Dsf,
    Dff,
    Mod,
    Xm,
    It,
    S3m,
    Spx,
    Weba,
    Eac3,
    Ac4,
    Tta,
    Au,
    Voc,
    Qoa,
    Brstm,
    Bfstm,
    Oma,
    Gsm,
    Sbc,
    Binka,
    Qta,
    Tak,
    Shn,
    TrueHd,
    Mlp,
    W64,
    Sox,
    Adx,
    Hca,
    Fsb,
    Xwma,
    Vag,
    Xvag,
    Xa,
    Qcp,
    Dss,
    Ast,
    Ircam,
    Tracker,
}

impl AudioFormat {
    pub fn mime(self) -> &'static str {
        match self {
            Self::Mp3 => "audio/mpeg",
            Self::Wav => "audio/wav",
            Self::Flac => "audio/flac",
            Self::Ogg => "audio/ogg",
            Self::Opus => "audio/opus",
            Self::M4a => "audio/mp4",
            Self::Aac => "audio/aac",
            Self::Alac => "audio/mp4",
            Self::Wma => "audio/x-ms-wma",
            Self::Aiff => "audio/aiff",
            Self::Ape => "audio/x-ape",
            Self::Wv => "audio/x-wavpack",
            Self::Mpc => "audio/x-musepack",
            Self::Ac3 => "audio/ac3",
            Self::Dts => "audio/vnd.dts",
            Self::Amr => "audio/amr",
            Self::Mka => "audio/x-matroska",
            Self::Caf => "audio/x-caf",
            Self::Dsf => "audio/x-dsf",
            Self::Dff => "audio/x-dff",
            Self::Mod => "audio/x-mod",
            Self::Xm => "audio/x-xm",
            Self::It => "audio/x-it",
            Self::S3m => "audio/x-s3m",
            Self::Spx => "audio/ogg",
            Self::Weba => "audio/webm",
            Self::Eac3 => "audio/eac3",
            Self::Ac4 => "audio/ac4",
            Self::Tta => "audio/x-tta",
            Self::Au => "audio/basic",
            Self::Voc => "audio/x-voc",
            Self::Qoa => "audio/x-qoa",
            Self::Brstm => "audio/x-brstm",
            Self::Bfstm => "audio/x-bfstm",
            Self::Oma => "audio/x-oma",
            Self::Gsm => "audio/x-gsm",
            Self::Sbc => "audio/x-sbc",
            Self::Binka => "audio/x-binka",
            Self::Qta => "audio/x-quicktime-audio",
            Self::Tak => "audio/x-tak",
            Self::Shn => "audio/x-shorten",
            Self::TrueHd => "audio/x-truehd",
            Self::Mlp => "audio/x-mlp",
            Self::W64 => "audio/x-w64",
            Self::Sox => "audio/x-sox",
            Self::Adx => "audio/x-adx",
            Self::Hca => "audio/x-hca",
            Self::Fsb => "audio/x-fsb",
            Self::Xwma => "audio/x-xwma",
            Self::Vag => "audio/x-vag",
            Self::Xvag => "audio/x-xvag",
            Self::Xa => "audio/x-xa",
            Self::Qcp => "audio/x-qcelp",
            Self::Dss => "audio/x-dss",
            Self::Ast => "audio/x-ast",
            Self::Ircam => "audio/x-ircam",
            Self::Tracker => "audio/x-tracker",
        }
    }

    pub fn expected_extensions(self) -> &'static [&'static str] {
        match self {
            Self::Mp3 => &["mp3", "mp2", "mp1"],
            Self::Wav => &["wav"],
            Self::Flac => &["flac"],
            Self::Ogg => &["ogg", "oga"],
            Self::Opus => &["opus"],
            Self::M4a => &["m4a", "m4b", "m4p", "m4r"],
            Self::Aac => &["aac"],
            Self::Alac => &["alac", "m4a"],
            Self::Wma => &["wma"],
            Self::Aiff => &["aiff", "aif", "aifc"],
            Self::Ape => &["ape"],
            Self::Wv => &["wv"],
            Self::Mpc => &["mpc"],
            Self::Ac3 => &["ac3"],
            Self::Dts => &["dts", "dtshd"],
            Self::Amr => &["amr"],
            Self::Mka => &["mka"],
            Self::Caf => &["caf"],
            Self::Dsf => &["dsf"],
            Self::Dff => &["dff"],
            Self::Mod => &["mod"],
            Self::Xm => &["xm"],
            Self::It => &["it"],
            Self::S3m => &["s3m"],
            Self::Spx => &["spx"],
            Self::Weba => &["weba"],
            Self::Eac3 => &["eac3"],
            Self::Ac4 => &["ac4"],
            Self::Tta => &["tta"],
            Self::Au => &["au", "snd"],
            Self::Voc => &["voc"],
            Self::Qoa => &["qoa"],
            Self::Brstm => &["brstm"],
            Self::Bfstm => &["bfstm"],
            Self::Oma => &["oma"],
            Self::Gsm => &["gsm"],
            Self::Sbc => &["sbc"],
            Self::Binka => &["binka"],
            Self::Qta => &["qta"],
            Self::Tak => &["tak"],
            Self::Shn => &["shn"],
            Self::TrueHd => &["truehd"],
            Self::Mlp => &["mlp"],
            Self::W64 => &["w64"],
            Self::Sox => &["sox"],
            Self::Adx => &["adx"],
            Self::Hca => &["hca"],
            Self::Fsb => &["fsb"],
            Self::Xwma => &["xwma"],
            Self::Vag => &["vag"],
            Self::Xvag => &["xvag"],
            Self::Xa => &["xa"],
            Self::Qcp => &["qcp"],
            Self::Dss => &["dss"],
            Self::Ast => &["ast"],
            Self::Ircam => &["ircam"],
            Self::Tracker => &[
                "mptm", "med", "mtm", "669", "667", "far", "ult", "stm", "okt", "dbm", "dmf",
                "dsm", "dsym", "dtm", "psm", "ptm", "mo3", "umx", "ams", "mdl", "mt2", "nst",
                "oxm", "plm", "pt36", "rtm", "sfx", "sfx2", "smod", "st26", "stk", "stx",
                "symmod", "wow", "j2b", "gdm", "imf", "ims", "ice", "gtk", "gt2", "fc", "fc13",
                "fc14", "digi", "cba", "c67", "etx", "fmt", "fst", "ftm", "gmc", "m15", "mmcmp",
                "mms", "puma", "tcb", "unic", "xpk",
            ],
        }
    }

    /// Map a lowercase file extension (without leading dot) to an `AudioFormat`, if recognized.
    pub fn from_extension(ext: &str) -> Option<Self> {
        match ext.to_ascii_lowercase().as_str() {
            "mp3" | "mp2" | "mp1" => Some(Self::Mp3),
            "wav" => Some(Self::Wav),
            "flac" => Some(Self::Flac),
            "ogg" | "oga" => Some(Self::Ogg),
            "opus" => Some(Self::Opus),
            "m4a" | "m4b" | "m4p" | "m4r" => Some(Self::M4a),
            "aac" => Some(Self::Aac),
            "alac" => Some(Self::Alac),
            "wma" => Some(Self::Wma),
            "aiff" | "aif" | "aifc" => Some(Self::Aiff),
            "ape" => Some(Self::Ape),
            "wv" => Some(Self::Wv),
            "mpc" => Some(Self::Mpc),
            "ac3" => Some(Self::Ac3),
            "dts" | "dtshd" => Some(Self::Dts),
            "amr" => Some(Self::Amr),
            "mka" => Some(Self::Mka),
            "caf" => Some(Self::Caf),
            "dsf" => Some(Self::Dsf),
            "dff" => Some(Self::Dff),
            "mod" => Some(Self::Mod),
            "xm" => Some(Self::Xm),
            "it" => Some(Self::It),
            "s3m" => Some(Self::S3m),
            "spx" => Some(Self::Spx),
            "weba" => Some(Self::Weba),
            "eac3" => Some(Self::Eac3),
            "ac4" => Some(Self::Ac4),
            "tta" => Some(Self::Tta),
            "au" | "snd" => Some(Self::Au),
            "voc" => Some(Self::Voc),
            "qoa" => Some(Self::Qoa),
            "brstm" => Some(Self::Brstm),
            "bfstm" => Some(Self::Bfstm),
            "oma" => Some(Self::Oma),
            "gsm" => Some(Self::Gsm),
            "sbc" => Some(Self::Sbc),
            "binka" => Some(Self::Binka),
            "qta" => Some(Self::Qta),
            "tak" => Some(Self::Tak),
            "shn" => Some(Self::Shn),
            "truehd" => Some(Self::TrueHd),
            "mlp" => Some(Self::Mlp),
            "w64" => Some(Self::W64),
            "sox" => Some(Self::Sox),
            "adx" => Some(Self::Adx),
            "hca" => Some(Self::Hca),
            "fsb" => Some(Self::Fsb),
            "xwma" => Some(Self::Xwma),
            "vag" => Some(Self::Vag),
            "xvag" => Some(Self::Xvag),
            "xa" => Some(Self::Xa),
            "qcp" => Some(Self::Qcp),
            "dss" => Some(Self::Dss),
            "ast" => Some(Self::Ast),
            "ircam" => Some(Self::Ircam),
            "mptm" | "med" | "mtm" | "669" | "667" | "far" | "ult" | "stm" | "okt" | "dbm"
            | "dmf" | "dsm" | "dsym" | "dtm" | "psm" | "ptm" | "mo3" | "umx" | "ams" | "mdl"
            | "mt2" | "nst" | "oxm" | "plm" | "pt36" | "rtm" | "sfx" | "sfx2" | "smod" | "st26"
            | "stk" | "stx" | "symmod" | "wow" | "j2b" | "gdm" | "imf" | "ims" | "ice" | "gtk"
            | "gt2" | "fc" | "fc13" | "fc14" | "digi" | "cba" | "c67" | "etx" | "fmt" | "fst"
            | "ftm" | "gmc" | "m15" | "mmcmp" | "mms" | "puma" | "tcb" | "unic" | "xpk" => {
                Some(Self::Tracker)
            }
            _ => None,
        }
    }
}

/// Every video container format recognized by `viewer-core`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum VideoFormat {
    Mp4,
    M4v,
    Mkv,
    Webm,
    Mov,
    Avi,
    Wmv,
    Asf,
    Flv,
    Ts,
    M2ts,
    Vob,
    Mpeg,
    Ogv,
    ThreeGp,
    Mxf,
    Rmvb,
    Y4m,
    F4v,
    Wtv,
    Dv,
    Gxf,
    Lxf,
    Ty,
    Pva,
    Nuv,
    Nsv,
    Nut,
    Mj2,
    Ivf,
    Dav,
    RawBitstream,
    R3d,
    Cine,
    Mlv,
    Bink,
    Smacker,
    Roq,
    Flic,
    Usm,
    Thp,
    Xmv,
    Pmp,
    Vmd,
    Dxa,
    Ser,
    Swf,
}

impl VideoFormat {
    pub fn mime(self) -> &'static str {
        match self {
            Self::Mp4 => "video/mp4",
            Self::M4v => "video/x-m4v",
            Self::Mkv => "video/x-matroska",
            Self::Webm => "video/webm",
            Self::Mov => "video/quicktime",
            Self::Avi => "video/x-msvideo",
            Self::Wmv => "video/x-ms-wmv",
            Self::Asf => "video/x-ms-asf",
            Self::Flv => "video/x-flv",
            Self::Ts => "video/mp2t",
            Self::M2ts => "video/mp2t",
            Self::Vob => "video/mpeg",
            Self::Mpeg => "video/mpeg",
            Self::Ogv => "video/ogg",
            Self::ThreeGp => "video/3gpp",
            Self::Mxf => "application/mxf",
            Self::Rmvb => "application/vnd.rn-realmedia-vbr",
            Self::Y4m => "video/x-raw-yuv",
            Self::F4v => "video/x-f4v",
            Self::Wtv => "video/x-ms-wtv",
            Self::Dv => "video/dv",
            Self::Gxf => "application/gxf",
            Self::Lxf => "video/x-lxf",
            Self::Ty => "video/x-tivo-ty",
            Self::Pva => "video/x-pva",
            Self::Nuv => "video/x-nuv",
            Self::Nsv => "video/x-nsv",
            Self::Nut => "video/x-nut",
            Self::Mj2 => "video/mj2",
            Self::Ivf => "video/x-ivf",
            Self::Dav => "video/x-dav",
            Self::RawBitstream => "video/x-elementary",
            Self::R3d => "video/x-r3d",
            Self::Cine => "video/x-phantom-cine",
            Self::Mlv => "video/x-magic-lantern-mlv",
            Self::Bink => "video/x-bink",
            Self::Smacker => "video/x-smacker",
            Self::Roq => "video/x-roq",
            Self::Flic => "video/x-fli",
            Self::Usm => "video/x-usm",
            Self::Thp => "video/x-thp",
            Self::Xmv => "video/x-xmv",
            Self::Pmp => "video/x-pmp",
            Self::Vmd => "video/x-vmd",
            Self::Dxa => "video/x-dxa",
            Self::Ser => "video/x-ser",
            Self::Swf => "application/x-shockwave-flash",
        }
    }

    pub fn expected_extensions(self) -> &'static [&'static str] {
        match self {
            Self::Mp4 => &["mp4", "m4v", "kux"],
            Self::M4v => &["m4v", "mp4"],
            Self::Mkv => &["mkv"],
            Self::Webm => &["webm"],
            Self::Mov => &["mov", "qt"],
            Self::Avi => &["avi", "divx", "xvid"],
            Self::Wmv => &["wmv", "asf"],
            Self::Asf => &["asf", "wmv"],
            Self::Flv => &["flv"],
            Self::Ts => &["ts", "trp", "tp"],
            Self::M2ts => &["m2ts", "mts"],
            Self::Vob => &["vob", "mpg", "mpeg", "mpe", "m2p", "m2v", "mpv"],
            Self::Mpeg => &["mpg", "mpeg", "vob", "mpe", "m2p", "m2v", "mpv"],
            Self::Ogv => &["ogv", "ogm"],
            Self::ThreeGp => &["3gp", "3g2"],
            Self::Mxf => &["mxf"],
            Self::Rmvb => &["rmvb", "rm"],
            Self::Y4m => &["y4m"],
            Self::F4v => &["f4v"],
            Self::Wtv => &["wtv", "dvr-ms"],
            Self::Dv => &["dv"],
            Self::Gxf => &["gxf"],
            Self::Lxf => &["lxf"],
            Self::Ty => &["ty"],
            Self::Pva => &["pva"],
            Self::Nuv => &["nuv"],
            Self::Nsv => &["nsv"],
            Self::Nut => &["nut"],
            Self::Mj2 => &["mj2"],
            Self::Ivf => &["ivf"],
            Self::Dav => &["dav", "dhav"],
            Self::RawBitstream => &[
                "h264", "264", "h265", "hevc", "265", "av1", "obu", "vvc", "h266", "vc1", "mjpg",
                "mjpeg", "dnxhd", "dirac", "h261", "h263", "avs2", "avs3",
            ],
            Self::R3d => &["r3d"],
            Self::Cine => &["cine"],
            Self::Mlv => &["mlv"],
            Self::Bink => &["bik", "bk2"],
            Self::Smacker => &["smk"],
            Self::Roq => &["roq"],
            Self::Flic => &["fli", "flc", "flx"],
            Self::Usm => &["usm"],
            Self::Thp => &["thp"],
            Self::Xmv => &["xmv"],
            Self::Pmp => &["pmp"],
            Self::Vmd => &["vmd"],
            Self::Dxa => &["dxa"],
            Self::Ser => &["ser"],
            Self::Swf => &["swf"],
        }
    }

    /// Map a lowercase file extension (without leading dot) to a `VideoFormat`, if recognized.
    ///
    /// NOTE: `"ts"` intentionally returns `None` here so plain TypeScript files are never
    /// misclassified by extension alone; MPEG-TS requires repeating `0x47` sync bytes.
    pub fn from_extension(ext: &str) -> Option<Self> {
        match ext.to_ascii_lowercase().as_str() {
            "mp4" | "kux" => Some(Self::Mp4),
            "m4v" => Some(Self::M4v),
            "mkv" => Some(Self::Mkv),
            "webm" => Some(Self::Webm),
            "mov" | "qt" => Some(Self::Mov),
            "avi" | "divx" | "xvid" => Some(Self::Avi),
            "wmv" => Some(Self::Wmv),
            "asf" => Some(Self::Asf),
            "flv" => Some(Self::Flv),
            "trp" | "tp" => Some(Self::Ts),
            "m2ts" | "mts" => Some(Self::M2ts),
            "vob" => Some(Self::Vob),
            "mpg" | "mpeg" | "mpe" | "m2p" | "m2v" | "mpv" => Some(Self::Mpeg),
            "ogv" | "ogm" => Some(Self::Ogv),
            "3gp" | "3g2" => Some(Self::ThreeGp),
            "mxf" => Some(Self::Mxf),
            "rmvb" | "rm" => Some(Self::Rmvb),
            "y4m" => Some(Self::Y4m),
            "f4v" => Some(Self::F4v),
            "wtv" | "dvr-ms" => Some(Self::Wtv),
            "dv" => Some(Self::Dv),
            "gxf" => Some(Self::Gxf),
            "lxf" => Some(Self::Lxf),
            "ty" => Some(Self::Ty),
            "pva" => Some(Self::Pva),
            "nuv" => Some(Self::Nuv),
            "nsv" => Some(Self::Nsv),
            "nut" => Some(Self::Nut),
            "mj2" => Some(Self::Mj2),
            "ivf" => Some(Self::Ivf),
            "dav" | "dhav" => Some(Self::Dav),
            "h264" | "264" | "h265" | "hevc" | "265" | "av1" | "obu" | "vvc" | "h266" | "vc1"
            | "mjpg" | "mjpeg" | "dnxhd" | "dirac" | "h261" | "h263" | "avs2" | "avs3" => {
                Some(Self::RawBitstream)
            }
            "r3d" => Some(Self::R3d),
            "cine" => Some(Self::Cine),
            "mlv" => Some(Self::Mlv),
            "bik" | "bk2" => Some(Self::Bink),
            "smk" => Some(Self::Smacker),
            "roq" => Some(Self::Roq),
            "fli" | "flc" | "flx" => Some(Self::Flic),
            "usm" => Some(Self::Usm),
            "thp" => Some(Self::Thp),
            "xmv" => Some(Self::Xmv),
            "pmp" => Some(Self::Pmp),
            "vmd" => Some(Self::Vmd),
            "dxa" => Some(Self::Dxa),
            "ser" => Some(Self::Ser),
            "swf" => Some(Self::Swf),
            _ => None,
        }
    }
}

/// Every image format recognized by `viewer-core`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum ImageFormat {
    // Standard & Animated
    Png,
    Apng,
    Jpeg,
    WebP,
    Gif,
    Bmp,
    Dib,
    Tiff,
    Ico,
    Cur,
    Ani,
    Icns,
    Qoi,
    Tga,
    Pnm,
    Pcx,

    // VFX & Game Textures
    Exr,
    Hdr,
    Pfm,
    Dds,
    Ktx2,
    Vtf,
    Psd,

    // Pixel Art & Containers
    Kra,
    Ora,
    Piskel,
    Aseprite,
    Rpgmvp,

    // Vector
    Svg,
    Svgz,
    VectorDrawable,

    // Camera RAW (Fast Preview Path)
    Dng,
    Cr2,
    Cr3,
    Nef,
    Arw,
    Raf,
    Orf,
    Rw2,
    Raw,

    // Native next-gen (decoded via jxl-oxide) & Exotic / Layer B (ImageMagick optional fallback)
    Avif,
    Heic,
    Jxl,
    Jp2,
    Jng,
    Jbig2,
    Cin,
    Ilbm,
    Pict,
    Fax,
    Otb,
    Pdb,
    Xwd,
    Miff,
    Viff,
    Cut,
    Tim,
    Rla,
    Palm,
    Wmf,
    Emf,
    Eps,
    Ras,
    Sgi,
    Wbmp,
    Xbm,
    Xpm,
    Xcf,
    Dcm,
    Fits,
    Dpx,
    Jxr,
    Psb,

    Unknown,
}

impl ImageFormat {
    pub fn mime(self) -> &'static str {
        match self {
            Self::Png => "image/png",
            Self::Apng => "image/apng",
            Self::Jpeg => "image/jpeg",
            Self::WebP => "image/webp",
            Self::Gif => "image/gif",
            Self::Bmp => "image/bmp",
            Self::Dib => "image/bmp",
            Self::Tiff => "image/tiff",
            Self::Ico => "image/x-icon",
            Self::Cur => "image/x-win-bitmap",
            Self::Ani => "application/x-navi-animation",
            Self::Icns => "image/icns",
            Self::Qoi => "image/qoi",
            Self::Tga => "image/x-tga",
            Self::Pnm => "image/x-portable-anymap",
            Self::Pcx => "image/x-pcx",
            Self::Exr => "image/x-exr",
            Self::Hdr => "image/vnd.radiance",
            Self::Pfm => "image/x-portable-floatmap",
            Self::Dds => "image/vnd.ms-dds",
            Self::Ktx2 => "image/ktx2",
            Self::Vtf => "image/x-vtf",
            Self::Psd => "image/vnd.adobe.photoshop",
            Self::Kra => "application/x-krita",
            Self::Ora => "image/openraster",
            Self::Piskel => "application/x-piskel+json",
            Self::Aseprite => "image/x-aseprite",
            Self::Rpgmvp => "application/x-rpgmvp",
            Self::Svg => "image/svg+xml",
            Self::Svgz => "image/svg+xml",
            Self::VectorDrawable => "application/vnd.android.vectordrawable+xml",
            Self::Dng => "image/x-adobe-dng",
            Self::Cr2 => "image/x-canon-cr2",
            Self::Cr3 => "image/x-canon-cr3",
            Self::Nef => "image/x-nikon-nef",
            Self::Arw => "image/x-sony-arw",
            Self::Raf => "image/x-fuji-raf",
            Self::Orf => "image/x-olympus-orf",
            Self::Rw2 => "image/x-panasonic-rw2",
            Self::Raw => "image/x-raw",
            Self::Avif => "image/avif",
            Self::Heic => "image/heic",
            Self::Jxl => "image/jxl",
            Self::Jp2 => "image/jp2",
            Self::Jng => "image/x-jng",
            Self::Jbig2 => "image/x-jbig2",
            Self::Cin => "image/x-cineon",
            Self::Ilbm => "image/x-ilbm",
            Self::Pict => "image/x-pict",
            Self::Fax => "image/g3fax",
            Self::Otb => "image/x-otb",
            Self::Pdb => "image/x-palm-db",
            Self::Xwd => "image/x-xwindowdump",
            Self::Miff => "image/x-miff",
            Self::Viff => "image/x-viff",
            Self::Cut => "image/x-dr-halo",
            Self::Tim => "image/x-tim",
            Self::Rla => "image/x-rla",
            Self::Palm => "image/x-palm-pixmap",
            Self::Wmf => "image/wmf",
            Self::Emf => "image/emf",
            Self::Eps => "application/postscript",
            Self::Ras => "image/x-cmu-raster",
            Self::Sgi => "image/sgi",
            Self::Wbmp => "image/vnd.wap.wbmp",
            Self::Xbm => "image/x-xbitmap",
            Self::Xpm => "image/x-xpixmap",
            Self::Xcf => "image/x-xcf",
            Self::Dcm => "application/dicom",
            Self::Fits => "image/fits",
            Self::Dpx => "image/x-dpx",
            Self::Jxr => "image/jxr",
            Self::Psb => "image/vnd.adobe.photoshop.psb",
            Self::Unknown => "application/octet-stream",
        }
    }

    pub fn expected_extensions(self) -> &'static [&'static str] {
        match self {
            Self::Png => &["png"],
            Self::Apng => &["apng", "png"],
            Self::Jpeg => &["jpg", "jpeg", "jpe", "jfif", "pjpeg", "jps", "mpo"],
            Self::WebP => &["webp"],
            Self::Gif => &["gif", "gif87"],
            Self::Bmp => &["bmp", "dib", "bmp2", "bmp3"],
            Self::Dib => &["dib"],
            Self::Tiff => &["tif", "tiff", "ptif", "tiff64"],
            Self::Ico => &["ico"],
            Self::Cur => &["cur"],
            Self::Ani => &["ani"],
            Self::Icns => &["icns"],
            Self::Qoi => &["qoi"],
            Self::Tga => &["tga", "icb", "vda"],
            Self::Pnm => &["pnm", "pbm", "pgm", "ppm", "pam"],
            Self::Pcx => &["pcx"],
            Self::Exr => &["exr"],
            Self::Hdr => &["hdr", "pic", "rgbe"],
            Self::Pfm => &["pfm"],
            Self::Dds => &["dds"],
            Self::Ktx2 => &["ktx2"],
            Self::Vtf => &["vtf"],
            Self::Psd => &["psd"],
            Self::Kra => &["kra"],
            Self::Ora => &["ora"],
            Self::Piskel => &["piskel"],
            Self::Aseprite => &["ase", "aseprite"],
            Self::Rpgmvp => &["rpgmvp", "png_"],
            Self::Svg => &["svg"],
            Self::Svgz => &["svgz"],
            Self::VectorDrawable => &["xml"],
            Self::Dng => &["dng"],
            Self::Cr2 => &["cr2"],
            Self::Cr3 => &["cr3"],
            Self::Nef => &["nef"],
            Self::Arw => &["arw"],
            Self::Raf => &["raf"],
            Self::Orf => &["orf"],
            Self::Rw2 => &["rw2"],
            Self::Raw => &[
                "dcr", "pef", "srw", "3fr", "mrw", "erf", "kdc", "mos", "x3f", "iiq",
            ],
            Self::Avif => &["avif", "avci"],
            Self::Heic => &["heic", "heif", "hif", "avci"],
            Self::Jxl => &["jxl"],
            Self::Jp2 => &["jp2", "j2k", "j2c", "jpc", "jpm", "jpt", "jpx"],
            Self::Jng => &["jng"],
            Self::Jbig2 => &["jb2", "jbig2"],
            Self::Cin => &["cin"],
            Self::Ilbm => &["iff", "ilbm", "lbm"],
            Self::Pict => &["pct", "pict"],
            Self::Fax => &["g3", "group4", "fax"],
            Self::Otb => &["otb"],
            Self::Pdb => &["pdb"],
            Self::Xwd => &["xwd"],
            Self::Miff => &["miff"],
            Self::Viff => &["viff"],
            Self::Cut => &["cut"],
            Self::Tim => &["tim"],
            Self::Rla => &["rla"],
            Self::Palm => &["palm"],
            Self::Wmf => &["wmf"],
            Self::Emf => &["emf"],
            Self::Eps => &[],
            Self::Ras => &["ras", "sun"],
            Self::Sgi => &["sgi", "bw"],
            Self::Wbmp => &["wbmp"],
            Self::Xbm => &["xbm"],
            Self::Xpm => &["xpm"],
            Self::Xcf => &["xcf"],
            Self::Dcm => &["dcm", "dicom"],
            Self::Fits => &["fits", "fit", "fts"],
            Self::Dpx => &["dpx"],
            Self::Jxr => &["jxr", "wdp", "hdp"],
            Self::Psb => &["psb"],
            Self::Unknown => &[],
        }
    }

    /// True if this format requires the optional Layer B ImageMagick backend by default.
    pub fn is_layer_b_exotic(self) -> bool {
        matches!(
            self,
            Self::Avif
                | Self::Heic
                | Self::Jp2
                | Self::Jng
                | Self::Jbig2
                | Self::Cin
                | Self::Ilbm
                | Self::Pict
                | Self::Fax
                | Self::Otb
                | Self::Pdb
                | Self::Xwd
                | Self::Miff
                | Self::Viff
                | Self::Cut
                | Self::Tim
                | Self::Rla
                | Self::Palm
                | Self::Wmf
                | Self::Emf
                | Self::Eps
                | Self::Ras
                | Self::Sgi
                | Self::Wbmp
                | Self::Xbm
                | Self::Xpm
                | Self::Xcf
                | Self::Dcm
                | Self::Fits
                | Self::Dpx
                | Self::Jxr
                | Self::Psb
        )
    }

    /// True if this format is a Camera RAW format.
    pub fn is_camera_raw(self) -> bool {
        matches!(
            self,
            Self::Dng
                | Self::Cr2
                | Self::Cr3
                | Self::Nef
                | Self::Arw
                | Self::Raf
                | Self::Orf
                | Self::Rw2
                | Self::Raw
        )
    }

    /// True if this format is a vector image that supports resolution-independent scaling.
    pub fn is_vector(self) -> bool {
        matches!(self, Self::Svg | Self::Svgz | Self::VectorDrawable)
    }

    /// True if this format produces floating-point HDR pixel data natively.
    pub fn is_hdr_native(self) -> bool {
        matches!(self, Self::Exr | Self::Hdr | Self::Pfm)
    }
}

/// Result of inspecting file magic bytes (and comparing against its path extension).
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct SniffResult {
    pub container_kind: ContainerKind,
    pub format: ImageFormat,
    pub video_format: Option<VideoFormat>,
    pub audio_format: Option<AudioFormat>,
    pub document_format: Option<DocumentFormat>,
    pub data_code_format: Option<DataCodeFormat>,
    pub model3d_format: Option<Model3DFormat>,
    pub archive_format: Option<ArchiveFormat>,
    pub font_format: Option<FontFormat>,
    pub photometric_format: Option<PhotometricFormat>,
    pub mime: &'static str,
    pub extension_mismatch: bool,
    pub declared_extension: Option<String>,
    pub expected_extensions: &'static [&'static str],
}

/// Extract a lowercase extension from `path`, falling back to dotfile stems (`.env`, `.gitignore`,
/// `.editorconfig`) when `Path::extension()` returns `None`.
fn path_declared_extension(path: &Path) -> Option<String> {
    if let Some(ext) = path.extension().and_then(|e| e.to_str()) {
        return Some(ext.to_ascii_lowercase());
    }
    let name = path.file_name()?.to_str()?.to_ascii_lowercase();
    match name.as_str() {
        ".env" => Some("env".to_string()),
        ".gitignore" => Some("gitignore".to_string()),
        ".editorconfig" => Some("editorconfig".to_string()),
        _ => None,
    }
}

/// Sniff up to [`SNIFF_HEADER_BYTES`] from a file on disk, immediately closing the handle
/// (strict Windows `WinError 32` safety). For ZIP containers larger than 8 KiB, briefly opens
/// the ZIP central directory to disambiguate `.epub`/`.odt`/`.docx`/`.pptx`/`.xps`/`.oxps`/`.cbz`
/// vs `.xlsx`/`.xlsm`/`.xlsb`/`.ods` vs `.kra`/`.ora`, dropping the file handle immediately afterward.
pub fn sniff_file(path: &Path) -> Result<SniffResult> {
    let declared_ext = path_declared_extension(path);
    let read_limit = if matches!(declared_ext.as_deref(), Some("b64" | "ihex")) {
        2 * 1024 * 1024
    } else {
        SNIFF_HEADER_BYTES
    };
    let buf = {
        let mut file = File::open(path)?;
        let mut buf = vec![0u8; read_limit];
        let mut read_total = 0;
        while read_total < read_limit {
            let n = file.read(&mut buf[read_total..])?;
            if n == 0 {
                break;
            }
            read_total += n;
        }
        buf.truncate(read_total);
        buf
    };

    // For ZIP archives on disk, inspect central directory if the 8 KiB header alone wasn't complete.
    if buf.starts_with(&[b'P', b'K', 0x03, 0x04]) || buf.starts_with(&[b'P', b'K', 0x05, 0x06]) {
        if let Some(zip_res) = sniff_zip_file_on_disk(path, declared_ext.clone()) {
            return Ok(zip_res);
        }
        // Not a recognized Document / Spreadsheet / Image / 3D package -> opens as Archive!
        let afmt = declared_ext
            .as_deref()
            .and_then(ArchiveFormat::from_extension)
            .filter(|f| {
                matches!(
                    f,
                    ArchiveFormat::Zip
                        | ArchiveFormat::Sb3
                        | ArchiveFormat::Jar
                        | ArchiveFormat::Apk
                        | ArchiveFormat::Gmd2
                        | ArchiveFormat::BrArchive
                        | ArchiveFormat::SplitVolume
                )
            })
            .unwrap_or(ArchiveFormat::Zip);
        return Ok(make_archive_sniff_result(afmt, declared_ext));
    }

    let res = sniff_bytes(&buf, Some(path));
    if res.video_format.is_none()
        && res.audio_format.is_none()
        && res.document_format.is_none()
        && res.data_code_format.is_none()
        && res.model3d_format.is_none()
        && res.archive_format.is_none()
        && res.font_format.is_none()
        && res.photometric_format.is_none()
        && res.format == ImageFormat::Unknown
    {
        // Targeted bounded offset read at byte 32769 for ISO 9660 (`CD001`) / UDF (`NSR02`/`NSR03`)
        // — never reads the whole file and never slows normal media sniffs!
        if let Some(iso_fmt) = probe_iso_udf_on_disk(path) {
            return Ok(make_archive_sniff_result(iso_fmt, res.declared_extension));
        }
        if let Some(ext) = res.declared_extension.as_deref() {
            if ext == "ts" {
                return Err(crate::error::ViewerError::UnsupportedFormat(format!(
                    "unrecognized .ts file: {}",
                    path.display()
                )));
            }
        }
    }
    Ok(res)
}

fn probe_iso_udf_on_disk(path: &Path) -> Option<ArchiveFormat> {
    use std::io::{Seek, SeekFrom};
    let meta = std::fs::metadata(path).ok()?;
    if meta.len() < 32769 + 5 {
        return None;
    }
    let mut f = File::open(path).ok()?;
    let mut sig = [0u8; 5];
    for offset in [32769u64, 34817u64, 36865u64] {
        if meta.len() < offset + 5 {
            break;
        }
        f.seek(SeekFrom::Start(offset)).ok()?;
        f.read_exact(&mut sig).ok()?;
        if &sig == b"CD001" {
            let is_udf_ext = path_declared_extension(path).as_deref() == Some("udf");
            return Some(if is_udf_ext {
                ArchiveFormat::Udf
            } else {
                ArchiveFormat::Iso
            });
        }
        if &sig == b"NSR02" || &sig == b"NSR03" || &sig == b"BEA01" {
            return Some(ArchiveFormat::Udf);
        }
    }
    None
}

fn sniff_zip_file_on_disk(path: &Path, declared_ext: Option<String>) -> Option<SniffResult> {
    let file = File::open(path).ok()?;
    let mut archive = zip::ZipArchive::new(file).ok()?;
    classify_zip_archive(&mut archive, declared_ext)
}

fn classify_zip_archive<R: Read + std::io::Seek>(
    archive: &mut zip::ZipArchive<R>,
    declared_ext: Option<String>,
) -> Option<SniffResult> {
    let ext = declared_ext.as_deref();

    // Check `mimetype` entry first (uncompressed or deflated).
    let mut mimetype_val: Option<String> = None;
    if let Ok(mt) = archive.by_name("mimetype") {
        let mut s = String::new();
        let _ = mt.take(128).read_to_string(&mut s);
        mimetype_val = Some(s.trim().to_ascii_lowercase());
    }

    // 1. Check KRA / ORA FIRST so Krita & OpenRaster strictly remain ContainerKind::Image!
    if matches!(mimetype_val.as_deref(), Some("application/x-krita")) {
        return Some(make_image_sniff_result(ImageFormat::Kra, declared_ext));
    }
    if matches!(mimetype_val.as_deref(), Some("image/openraster")) {
        return Some(make_image_sniff_result(ImageFormat::Ora, declared_ext));
    }

    // 2. Check EPUB / ODT / ODS via `mimetype`
    if matches!(mimetype_val.as_deref(), Some("application/epub+zip")) {
        return Some(make_document_sniff_result(DocumentFormat::Epub, declared_ext));
    }
    if matches!(
        mimetype_val.as_deref(),
        Some("application/vnd.oasis.opendocument.text")
    ) {
        return Some(make_document_sniff_result(DocumentFormat::Odt, declared_ext));
    }
    if matches!(
        mimetype_val.as_deref(),
        Some("application/vnd.oasis.opendocument.spreadsheet")
    ) {
        return Some(make_data_code_sniff_result(DataCodeFormat::Ods, declared_ext));
    }

    // 3. Inspect entry names across the central directory
    let mut has_content_types = false;
    let mut has_maindoc = false;
    let mut has_stack = false;
    let mut has_merged = false;
    let mut has_docx = false;
    let mut has_pptx = false;
    let mut has_xlsx = false;
    let mut has_xlsb = false;
    let mut has_fdseq = false;
    let mut has_epub_container = false;
    let mut has_odt_content = false;
    let mut has_3mf = false;
    let mut has_amf_entry = false;
    let mut has_dae_entry = false;
    let mut has_usd_entry = false;
    let mut has_image_entry = false;

    for i in 0..archive.len().min(2048) {
        if let Ok(entry) = archive.by_index_raw(i) {
            let name = entry.name().to_ascii_lowercase();
            match name.as_str() {
                "[content_types].xml" => has_content_types = true,
                "maindoc.xml" => has_maindoc = true,
                "stack.xml" => has_stack = true,
                "mergedimage.png" => has_merged = true,
                "word/document.xml" => has_docx = true,
                "ppt/presentation.xml" => has_pptx = true,
                "xl/workbook.xml" => has_xlsx = true,
                "xl/workbook.bin" => has_xlsb = true,
                "3d/3dmodel.model" => has_3mf = true,
                "fixeddocumentsequence.fdseq" | "fixeddocseq.fdseq" => has_fdseq = true,
                "meta-inf/container.xml" => has_epub_container = true,
                "content.xml" => has_odt_content = true,
                _ => {
                    if name.ends_with(".fdseq") {
                        has_fdseq = true;
                    } else if name.ends_with(".amf") || (ext == Some("amf") && name.ends_with(".xml"))
                    {
                        has_amf_entry = true;
                    } else if name.ends_with(".dae") {
                        has_dae_entry = true;
                    } else if name.ends_with(".usd")
                        || name.ends_with(".usda")
                        || name.ends_with(".usdc")
                    {
                        has_usd_entry = true;
                    } else if is_cbz_image_entry_name(&name) {
                        has_image_entry = true;
                    }
                }
            }
        }
    }

    let is_explicit_archive_ext = matches!(
        ext,
        Some("zip" | "sb3" | "jar" | "apk" | "gmd2" | "brarchive")
    );

    if has_maindoc {
        return Some(make_image_sniff_result(ImageFormat::Kra, declared_ext));
    }
    if has_stack {
        return Some(make_image_sniff_result(ImageFormat::Ora, declared_ext));
    }
    if has_merged && matches!(ext, Some("kra" | "ora")) {
        let fmt = if ext == Some("ora") {
            ImageFormat::Ora
        } else {
            ImageFormat::Kra
        };
        return Some(make_image_sniff_result(fmt, declared_ext));
    }
    if has_3mf && (has_content_types || ext == Some("3mf")) {
        return Some(make_model3d_sniff_result(
            Model3DFormat::ThreeMf,
            declared_ext,
        ));
    }
    if has_amf_entry && ext == Some("amf") {
        return Some(make_model3d_sniff_result(Model3DFormat::Amf, declared_ext));
    }
    if has_dae_entry && ext == Some("kmz") {
        return Some(make_model3d_sniff_result(Model3DFormat::Kmz, declared_ext));
    }
    if has_usd_entry && (ext == Some("usdz") || !is_explicit_archive_ext) {
        return Some(make_model3d_sniff_result(Model3DFormat::Usdz, declared_ext));
    }
    if has_xlsx && (has_content_types || matches!(ext, Some("xlsx" | "xlsm"))) {
        return Some(make_data_code_sniff_result(DataCodeFormat::Xlsx, declared_ext));
    }
    if has_xlsb && (has_content_types || ext == Some("xlsb")) {
        return Some(make_data_code_sniff_result(DataCodeFormat::Xlsb, declared_ext));
    }
    if has_docx && (has_content_types || ext == Some("docx")) {
        return Some(make_document_sniff_result(DocumentFormat::Docx, declared_ext));
    }
    if has_pptx && (has_content_types || ext == Some("pptx")) {
        return Some(make_document_sniff_result(DocumentFormat::Pptx, declared_ext));
    }
    if has_fdseq && (has_content_types || matches!(ext, Some("xps" | "oxps"))) {
        let fmt = if ext == Some("oxps") {
            DocumentFormat::Oxps
        } else {
            DocumentFormat::Xps
        };
        return Some(make_document_sniff_result(fmt, declared_ext));
    }
    if has_epub_container && ext == Some("epub") {
        return Some(make_document_sniff_result(DocumentFormat::Epub, declared_ext));
    }
    if has_odt_content && ext == Some("odt") {
        return Some(make_document_sniff_result(DocumentFormat::Odt, declared_ext));
    }
    if has_odt_content && ext == Some("ods") {
        return Some(make_data_code_sniff_result(DataCodeFormat::Ods, declared_ext));
    }
    if ext == Some("cbz") && has_image_entry {
        return Some(make_document_sniff_result(DocumentFormat::Cbz, declared_ext));
    }
    if ext == Some("cbz") {
        return Some(make_document_sniff_result(DocumentFormat::Cbz, declared_ext));
    }

    None
}

fn is_cbz_image_entry_name(lower_name: &str) -> bool {
    if lower_name.ends_with('/') || lower_name.starts_with("__macosx/") {
        return false;
    }
    let file_part = lower_name.rsplit('/').next().unwrap_or(lower_name);
    if file_part.starts_with("._") {
        return false;
    }
    let Some(ext) = file_part.rsplit('.').next() else {
        return false;
    };
    matches!(
        ext,
        "png" | "jpg" | "jpeg" | "jpe" | "jfif" | "webp" | "gif" | "bmp" | "tif" | "tiff" | "avif"
            | "jxl" | "qoi" | "tga"
    )
}

fn make_image_sniff_result(format: ImageFormat, declared_ext: Option<String>) -> SniffResult {
    let expected = format.expected_extensions();
    let extension_mismatch = match &declared_ext {
        Some(ext) if !expected.is_empty() => !expected.contains(&ext.as_str()),
        _ => false,
    };
    SniffResult {
        container_kind: ContainerKind::Image,
        format,
        video_format: None,
        audio_format: None,
        document_format: None,
        data_code_format: None,
        model3d_format: None,
        archive_format: None,
        font_format: None,
        photometric_format: None,
        mime: format.mime(),
        extension_mismatch,
        declared_extension: declared_ext,
        expected_extensions: expected,
    }
}

fn make_document_sniff_result(
    dfmt: DocumentFormat,
    declared_ext: Option<String>,
) -> SniffResult {
    let expected = dfmt.expected_extensions();
    let extension_mismatch = match &declared_ext {
        Some(ext) if !expected.is_empty() => !expected.contains(&ext.as_str()),
        _ => false,
    };
    SniffResult {
        container_kind: ContainerKind::Document,
        format: ImageFormat::Unknown,
        video_format: None,
        audio_format: None,
        document_format: Some(dfmt),
        data_code_format: None,
        model3d_format: None,
        archive_format: None,
        font_format: None,
        photometric_format: None,
        mime: dfmt.mime(),
        extension_mismatch,
        declared_extension: declared_ext,
        expected_extensions: expected,
    }
}

fn make_data_code_sniff_result(
    dcfmt: DataCodeFormat,
    declared_ext: Option<String>,
) -> SniffResult {
    let expected = dcfmt.expected_extensions();
    let extension_mismatch = match &declared_ext {
        Some(ext) if !expected.is_empty() => !expected.contains(&ext.as_str()),
        _ => false,
    };
    SniffResult {
        container_kind: ContainerKind::DataCode,
        format: ImageFormat::Unknown,
        video_format: None,
        audio_format: None,
        document_format: None,
        data_code_format: Some(dcfmt),
        model3d_format: None,
        archive_format: None,
        font_format: None,
        photometric_format: None,
        mime: dcfmt.mime(),
        extension_mismatch,
        declared_extension: declared_ext,
        expected_extensions: expected,
    }
}

fn make_model3d_sniff_result(
    mfmt: Model3DFormat,
    declared_ext: Option<String>,
) -> SniffResult {
    let expected = mfmt.expected_extensions();
    let extension_mismatch = match &declared_ext {
        Some(ext) if !expected.is_empty() => !expected.contains(&ext.as_str()),
        _ => false,
    };
    SniffResult {
        container_kind: ContainerKind::Model3D,
        format: ImageFormat::Unknown,
        video_format: None,
        audio_format: None,
        document_format: None,
        data_code_format: None,
        model3d_format: Some(mfmt),
        archive_format: None,
        font_format: None,
        photometric_format: None,
        mime: mfmt.mime(),
        extension_mismatch,
        declared_extension: declared_ext,
        expected_extensions: expected,
    }
}

fn make_archive_sniff_result(
    afmt: ArchiveFormat,
    declared_ext: Option<String>,
) -> SniffResult {
    let expected = afmt.expected_extensions();
    let extension_mismatch = match &declared_ext {
        Some(ext) if !expected.is_empty() => !expected.contains(&ext.as_str()),
        _ => false,
    };
    SniffResult {
        container_kind: ContainerKind::Archive,
        format: ImageFormat::Unknown,
        video_format: None,
        audio_format: None,
        document_format: None,
        data_code_format: None,
        model3d_format: None,
        archive_format: Some(afmt),
        font_format: None,
        photometric_format: None,
        mime: afmt.mime(),
        extension_mismatch,
        declared_extension: declared_ext,
        expected_extensions: expected,
    }
}

fn make_font_sniff_result(ffmt: FontFormat, declared_ext: Option<String>) -> SniffResult {
    let expected = ffmt.expected_extensions();
    let extension_mismatch = match &declared_ext {
        Some(ext) if !expected.is_empty() => !expected.contains(&ext.as_str()),
        _ => false,
    };
    SniffResult {
        container_kind: ContainerKind::Font,
        format: ImageFormat::Unknown,
        video_format: None,
        audio_format: None,
        document_format: None,
        data_code_format: None,
        model3d_format: None,
        archive_format: None,
        font_format: Some(ffmt),
        photometric_format: None,
        mime: ffmt.mime(),
        extension_mismatch,
        declared_extension: declared_ext,
        expected_extensions: expected,
    }
}

fn make_photometric_sniff_result(
    pfmt: PhotometricFormat,
    declared_ext: Option<String>,
) -> SniffResult {
    let expected = pfmt.expected_extensions();
    let extension_mismatch = match &declared_ext {
        Some(ext) if !expected.is_empty() => !expected.contains(&ext.as_str()),
        _ => false,
    };
    SniffResult {
        container_kind: ContainerKind::Photometric,
        format: ImageFormat::Unknown,
        video_format: None,
        audio_format: None,
        document_format: None,
        data_code_format: None,
        model3d_format: None,
        archive_format: None,
        font_format: None,
        photometric_format: Some(pfmt),
        mime: pfmt.mime(),
        extension_mismatch,
        declared_extension: declared_ext,
        expected_extensions: expected,
    }
}

/// Classify a media format (Image, Video, Audio, Document, DataCode, or Model3D) from its leading
/// bytes (up to 8192 bytes inspected, plus full ZIP central directory if an in-memory ZIP is
/// provided) and optional path.
pub fn sniff_bytes(bytes: &[u8], path: Option<&Path>) -> SniffResult {
    let head = &bytes[..bytes.len().min(SNIFF_HEADER_BYTES)];
    let declared_ext = path.and_then(path_declared_extension);
    let compound_archive = path.and_then(ArchiveFormat::compound_suffix_match);

    // 0. Magic-gated `.amf` disambiguation: XML/ZIP -> Model3D(Amf), binary `AMF`/`ASYLUM` -> Audio(Tracker).
    if declared_ext.as_deref() == Some("amf") {
        if let Some(res) = detect_amf_disambiguation(bytes, head, declared_ext.clone()) {
            return res;
        }
    }

    // 0b. Magic-gated `.ase` disambiguation: `*3DSMAX_ASCIIEXPORT` -> Model3D(Ase), else Image(Aseprite).
    if declared_ext.as_deref() == Some("ase") {
        let slice = head.strip_prefix(&[0xEF, 0xBB, 0xBF]).unwrap_or(head);
        if let Ok(text) = std::str::from_utf8(&slice[..slice.len().min(512)]) {
            if text.trim_start().starts_with("*3DSMAX_ASCIIEXPORT") {
                return make_model3d_sniff_result(Model3DFormat::Ase, declared_ext);
            }
        }
        return make_image_sniff_result(ImageFormat::Aseprite, declared_ext);
    }

    // 1. Check unambiguous Audio container magic bytes first (disambiguates `OggS`, `.m4a`/`.alac`,
    //    `.mka`, `.wma` cleanly without colliding with Video, Document, DataCode, Model3D, or Image).
    if let Some(afmt) = detect_audio_format_magic(head, declared_ext.as_deref()) {
        let expected = afmt.expected_extensions();
        let extension_mismatch = match &declared_ext {
            Some(ext) if !expected.is_empty() => !expected.contains(&ext.as_str()),
            _ => false,
        };
        return SniffResult {
            container_kind: ContainerKind::Audio,
            format: ImageFormat::Unknown,
            video_format: None,
            audio_format: Some(afmt),
            document_format: None,
            data_code_format: None,
            model3d_format: None,
            archive_format: None,
            font_format: None,
            photometric_format: None,
            mime: afmt.mime(),
            extension_mismatch,
            declared_extension: declared_ext,
            expected_extensions: expected,
        };
    }

    // 2. Check unambiguous Video container magic bytes (ISO-BMFF image brands like
    //    avif/heic/cr3/jp2 and audio brands M4A/M4B/M4P are explicitly excluded).
    if let Some(vfmt) = detect_video_format_magic(head, declared_ext.as_deref()) {
        let expected = vfmt.expected_extensions();
        let extension_mismatch = match &declared_ext {
            Some(ext) if !expected.is_empty() => !expected.contains(&ext.as_str()),
            _ => false,
        };
        return SniffResult {
            container_kind: ContainerKind::Video,
            format: ImageFormat::Unknown,
            video_format: Some(vfmt),
            audio_format: None,
            document_format: None,
            data_code_format: None,
            model3d_format: None,
            archive_format: None,
            font_format: None,
            photometric_format: None,
            mime: vfmt.mime(),
            extension_mismatch,
            declared_extension: declared_ext,
            expected_extensions: expected,
        };
    }

    // 2b. Check unambiguous Font magic bytes (SFNT, TTC/OTC, WOFF1/2, Type 1 PFA/PFB, BDF, PCF)
    //     BEFORE Document/PS/EPS sniffing so `%!PS-AdobeFont` & `%!FontType1` always route to Font!
    if let Some(res) = detect_font_format_magic(head, declared_ext.clone()) {
        return res;
    }

    // 2c. Check unambiguous Photometric magic bytes (IESNA LM-63 / EULUMDAT `.ldt`).
    if let Some(res) = detect_photometric_format_magic(head, declared_ext.clone()) {
        return res;
    }

    // 3. Check unambiguous 3D Model magic bytes (GLB, FBX, VOX, MD2, PLY, 3MF ZIP, STL, PCD, OFF,
    //    glTF JSON, Blockbench JSON) before generic Document/DataCode JSON/XML fallbacks.
    if let Some(res) = detect_model3d_format_magic(bytes, head, declared_ext.clone()) {
        return res;
    }

    // 4. Check unambiguous DataCode magic bytes (SQLite, RTF, OLE2 .xls) before Document/Image
    if let Some(res) = detect_data_code_format_magic(head, declared_ext.clone()) {
        return res;
    }

    // 5. Check Document container magic bytes & ZIP-entry disambiguation
    //    (also routes XLSX/XLSB/ODS ZIPs to DataCode and 3MF/AMF ZIPs to Model3D, while KRA/ORA yield to Image).
    if let Some(res) = detect_document_format_magic(bytes, head, declared_ext.clone()) {
        return res;
    }

    // 6. Check Image magic bytes & image extension fallback (keeps Android VectorDrawable `.xml`
    //    and `.svg`/`.piskel`/`.kra`/`.ora`/`.svgz` strictly in ContainerKind::Image!).
    let format = detect_format(head, declared_ext.as_deref());
    if format != ImageFormat::Unknown {
        return make_image_sniff_result(format, declared_ext);
    }

    // 6b. Check Archive & Disk-Image magic bytes (compound `.tar.*` checked BEFORE lone compressors,
    //     generic ZIPs after KRA/ORA/Office/EPUB/3MF/USDZ/AMF/KMZ/CBZ disambiguation above, and
    //     strict content validation for `.b64` / `.ihex`!).
    if let Some(res) =
        detect_archive_format_magic(bytes, head, declared_ext.clone(), compound_archive)
    {
        return res;
    }

    // 7. Extension fallback for Document / Model3D / DataCode / Audio / Video / Archive containers whose magic could not be identified
    if let Some(ext) = declared_ext.as_deref() {
        // Strictly reject excluded extensions (never fall back on them).
        if EXCLUDED_MEDIA_EXTENSIONS.contains(&ext) {
            return SniffResult {
                container_kind: ContainerKind::Image,
                format: ImageFormat::Unknown,
                video_format: None,
                audio_format: None,
                document_format: None,
                data_code_format: None,
                model3d_format: None,
                archive_format: None,
                font_format: None,
                photometric_format: None,
                mime: ImageFormat::Unknown.mime(),
                extension_mismatch: false,
                declared_extension: declared_ext,
                expected_extensions: &[],
            };
        }
        if let Some(mfmt) = Model3DFormat::from_extension(ext) {
            return make_model3d_sniff_result(mfmt, declared_ext);
        }
        if let Some(dfmt) = DocumentFormat::from_extension(ext) {
            return SniffResult {
                container_kind: ContainerKind::Document,
                format: ImageFormat::Unknown,
                video_format: None,
                audio_format: None,
                document_format: Some(dfmt),
                data_code_format: None,
                model3d_format: None,
                archive_format: None,
                font_format: None,
                photometric_format: None,
                mime: dfmt.mime(),
                extension_mismatch: false,
                declared_extension: declared_ext,
                expected_extensions: dfmt.expected_extensions(),
            };
        }
        if let Some(afmt) = AudioFormat::from_extension(ext) {
            return SniffResult {
                container_kind: ContainerKind::Audio,
                format: ImageFormat::Unknown,
                video_format: None,
                audio_format: Some(afmt),
                document_format: None,
                data_code_format: None,
                model3d_format: None,
                archive_format: None,
                font_format: None,
                photometric_format: None,
                mime: afmt.mime(),
                extension_mismatch: false,
                declared_extension: declared_ext,
                expected_extensions: afmt.expected_extensions(),
            };
        }
        if let Some(vfmt) = VideoFormat::from_extension(ext) {
            return SniffResult {
                container_kind: ContainerKind::Video,
                format: ImageFormat::Unknown,
                video_format: Some(vfmt),
                audio_format: None,
                document_format: None,
                data_code_format: None,
                model3d_format: None,
                archive_format: None,
                font_format: None,
                photometric_format: None,
                mime: vfmt.mime(),
                extension_mismatch: false,
                declared_extension: declared_ext,
                expected_extensions: vfmt.expected_extensions(),
            };
        }
        if let Some(dcfmt) = DataCodeFormat::from_extension(ext) {
            return SniffResult {
                container_kind: ContainerKind::DataCode,
                format: ImageFormat::Unknown,
                video_format: None,
                audio_format: None,
                document_format: None,
                data_code_format: Some(dcfmt),
                model3d_format: None,
                archive_format: None,
                font_format: None,
                photometric_format: None,
                mime: dcfmt.mime(),
                extension_mismatch: false,
                declared_extension: declared_ext,
                expected_extensions: dcfmt.expected_extensions(),
            };
        }
        // `.b64` and `.ihex` are strictly content-validated in `detect_archive_format_magic` and
        // MUST NOT fall back solely on extension when malformed!
        if !matches!(ext, "b64" | "ihex") {
            if let Some(afmt) = compound_archive.or_else(|| ArchiveFormat::from_extension(ext)) {
                return SniffResult {
                    container_kind: ContainerKind::Archive,
                    format: ImageFormat::Unknown,
                    video_format: None,
                    audio_format: None,
                    document_format: None,
                    data_code_format: None,
                    model3d_format: None,
                    archive_format: Some(afmt),
                    font_format: None,
                    photometric_format: None,
                    mime: afmt.mime(),
                    extension_mismatch: false,
                    declared_extension: declared_ext,
                    expected_extensions: afmt.expected_extensions(),
                };
            }
        }
        if let Some(ffmt) = FontFormat::from_extension(ext) {
            return make_font_sniff_result(ffmt, declared_ext);
        }
        if let Some(pfmt) = PhotometricFormat::from_extension(ext) {
            return make_photometric_sniff_result(pfmt, declared_ext);
        }
    }

    SniffResult {
        container_kind: ContainerKind::Image,
        format: ImageFormat::Unknown,
        video_format: None,
        audio_format: None,
        document_format: None,
        data_code_format: None,
        model3d_format: None,
        archive_format: None,
        font_format: None,
        photometric_format: None,
        mime: ImageFormat::Unknown.mime(),
        extension_mismatch: false,
        declared_extension: declared_ext,
        expected_extensions: &[],
    }
}

fn detect_amf_disambiguation(
    full_bytes: &[u8],
    head: &[u8],
    declared_ext: Option<String>,
) -> Option<SniffResult> {
    if head.starts_with(&[b'P', b'K', 0x03, 0x04]) {
        if let Ok(mut archive) = zip::ZipArchive::new(Cursor::new(full_bytes)) {
            for i in 0..archive.len().min(64) {
                if let Ok(entry) = archive.by_index_raw(i) {
                    let name = entry.name().to_ascii_lowercase();
                    if name.ends_with(".amf") || name.ends_with(".xml") {
                        return Some(make_model3d_sniff_result(Model3DFormat::Amf, declared_ext));
                    }
                }
            }
        }
        if find_subslice(head, b".amf").is_some() || find_subslice(head, b"<amf").is_some() {
            return Some(make_model3d_sniff_result(Model3DFormat::Amf, declared_ext));
        }
    }

    // XML / plain AMF 3D mesh check
    let slice = head.strip_prefix(&[0xEF, 0xBB, 0xBF]).unwrap_or(head);
    if let Ok(text) = std::str::from_utf8(&slice[..slice.len().min(1024)]) {
        let lower = text.trim_start().to_ascii_lowercase();
        if lower.starts_with("<?xml") || lower.starts_with("<amf") {
            return Some(make_model3d_sniff_result(Model3DFormat::Amf, declared_ext));
        }
    }

    // ASYLUM / DSMI tracker module check (`AMF` or `ASYLUM`)
    if head.starts_with(b"AMF") || head.starts_with(b"ASYLUM") {
        let afmt = AudioFormat::Tracker;
        return Some(SniffResult {
            container_kind: ContainerKind::Audio,
            format: ImageFormat::Unknown,
            video_format: None,
            audio_format: Some(afmt),
            document_format: None,
            data_code_format: None,
            model3d_format: None,
            archive_format: None,
            font_format: None,
            photometric_format: None,
            mime: afmt.mime(),
            extension_mismatch: false,
            declared_extension: declared_ext,
            expected_extensions: afmt.expected_extensions(),
        });
    }

    None
}

fn detect_archive_format_magic(
    full_bytes: &[u8],
    head: &[u8],
    declared_ext: Option<String>,
    compound_archive: Option<ArchiveFormat>,
) -> Option<SniffResult> {
    let ext = declared_ext.as_deref();

    // 1. Compound `.tar.*` extensions win when matching outer compressor magic (or fallback below).
    if head.starts_with(&[0x1F, 0x8B]) {
        // Note: `.svgz` already returned ImageFormat::Svgz in step 6!
        let fmt = if compound_archive == Some(ArchiveFormat::TarGz) || ext == Some("tgz") {
            ArchiveFormat::TarGz
        } else {
            ArchiveFormat::Gz
        };
        return Some(make_archive_sniff_result(fmt, declared_ext));
    }
    if head.len() >= 4 && &head[0..3] == b"BZh" && (b'1'..=b'9').contains(&head[3]) {
        let fmt = if compound_archive == Some(ArchiveFormat::TarBz2) || ext == Some("tbz2") {
            ArchiveFormat::TarBz2
        } else {
            ArchiveFormat::Bz2
        };
        return Some(make_archive_sniff_result(fmt, declared_ext));
    }
    if head.starts_with(&[0xFD, b'7', b'z', b'X', b'Z', 0x00]) {
        let fmt = if compound_archive == Some(ArchiveFormat::TarXz) || ext == Some("txz") {
            ArchiveFormat::TarXz
        } else {
            ArchiveFormat::Xz
        };
        return Some(make_archive_sniff_result(fmt, declared_ext));
    }
    if head.starts_with(&[0x28, 0xB5, 0x2F, 0xFD]) {
        let fmt = if compound_archive == Some(ArchiveFormat::TarZst) || ext == Some("tzst") {
            ArchiveFormat::TarZst
        } else {
            ArchiveFormat::Zst
        };
        return Some(make_archive_sniff_result(fmt, declared_ext));
    }

    // 2. 7-Zip (`7z\xBC\xAF\x27\x1C`)
    if head.starts_with(&[b'7', b'z', 0xBC, 0xAF, 0x27, 0x1C]) {
        let fmt = if ext == Some("cb7") {
            ArchiveFormat::Cb7
        } else if ext == Some("001") {
            ArchiveFormat::SplitVolume
        } else {
            ArchiveFormat::SevenZ
        };
        return Some(make_archive_sniff_result(fmt, declared_ext));
    }

    // 3. RAR 4 / RAR 5
    if head.starts_with(&[0x52, 0x61, 0x72, 0x21, 0x1A, 0x07, 0x00])
        || head.starts_with(&[0x52, 0x61, 0x72, 0x21, 0x1A, 0x07, 0x01, 0x00])
    {
        let fmt = if ext == Some("cbr") {
            ArchiveFormat::Cbr
        } else {
            ArchiveFormat::Rar
        };
        return Some(make_archive_sniff_result(fmt, declared_ext));
    }

    // 4. Generic ZIP (only reaches here after KRA/ORA/Office/EPUB/3MF/USDZ/AMF/KMZ/CBZ declined!)
    if head.starts_with(&[b'P', b'K', 0x03, 0x04]) || head.starts_with(&[b'P', b'K', 0x05, 0x06]) {
        let fmt = match ext {
            Some("sb3") => ArchiveFormat::Sb3,
            Some("jar") => ArchiveFormat::Jar,
            Some("apk") => ArchiveFormat::Apk,
            Some("gmd2") => ArchiveFormat::Gmd2,
            Some("brarchive") => ArchiveFormat::BrArchive,
            Some("001") => ArchiveFormat::SplitVolume,
            _ => ArchiveFormat::Zip,
        };
        return Some(make_archive_sniff_result(fmt, declared_ext));
    }

    // 5. TAR `ustar` at offset 257 with header checksum validation
    if is_valid_tar_header(head) {
        let fmt = if ext == Some("cbt") {
            ArchiveFormat::Cbt
        } else {
            ArchiveFormat::Tar
        };
        return Some(make_archive_sniff_result(fmt, declared_ext));
    }

    // 6. Unix AR (`!<arch>\n`)
    if head.starts_with(b"!<arch>\n") {
        return Some(make_archive_sniff_result(ArchiveFormat::Ar, declared_ext));
    }

    // 7. CPIO (`070701`, `070702`, `070707`)
    if head.len() >= 6 && matches!(&head[0..6], b"070701" | b"070702" | b"070707") {
        return Some(make_archive_sniff_result(ArchiveFormat::Cpio, declared_ext));
    }

    // 8. Doom WAD (`IWAD` / `PWAD` with sane directory header)
    if head.len() >= 12 && (head.starts_with(b"IWAD") || head.starts_with(b"PWAD")) {
        let num = i32::from_le_bytes([head[4], head[5], head[6], head[7]]);
        let ofs = i32::from_le_bytes([head[8], head[9], head[10], head[11]]);
        if num >= 0 && ofs >= 12 {
            return Some(make_archive_sniff_result(ArchiveFormat::Wad, declared_ext));
        }
    }

    // 9. Layer B magic bytes
    if head.starts_with(b"MSCF") {
        return Some(make_archive_sniff_result(ArchiveFormat::Cab, declared_ext));
    }
    if head.starts_with(b"MSWIM\0\0\0") {
        return Some(make_archive_sniff_result(ArchiveFormat::Wim, declared_ext));
    }
    if head.starts_with(b"hsqs") || head.starts_with(b"sqsh") {
        return Some(make_archive_sniff_result(
            ArchiveFormat::SquashFs,
            declared_ext,
        ));
    }
    if head.starts_with(b"xar!") {
        return Some(make_archive_sniff_result(ArchiveFormat::Xar, declared_ext));
    }
    if head.starts_with(b"ITSF") {
        let fmt = if ext == Some("hxs") {
            ArchiveFormat::Hxs
        } else {
            ArchiveFormat::Chm
        };
        return Some(make_archive_sniff_result(fmt, declared_ext));
    }
    if head.starts_with(&[0xED, 0xAB, 0xEE, 0xDB]) {
        return Some(make_archive_sniff_result(ArchiveFormat::Rpm, declared_ext));
    }
    if head.starts_with(&[b'Q', b'F', b'I', 0xFB]) {
        let fmt = if ext == Some("qcow") {
            ArchiveFormat::Qcow
        } else {
            ArchiveFormat::Qcow2
        };
        return Some(make_archive_sniff_result(fmt, declared_ext));
    }
    if head.starts_with(b"vhdxfile") {
        return Some(make_archive_sniff_result(ArchiveFormat::Vhdx, declared_ext));
    }
    if head.starts_with(b"KDMV") {
        return Some(make_archive_sniff_result(ArchiveFormat::Vmdk, declared_ext));
    }

    // 10. ISO 9660 (`CD001`) / UDF (`NSR02`/`NSR03`/`BEA01`) when full buffer covers offset 32769
    for off in [32769usize, 34817usize, 36865usize] {
        if let Some(sig) = full_bytes.get(off..off + 5) {
            if sig == b"CD001" {
                let fmt = if ext == Some("udf") {
                    ArchiveFormat::Udf
                } else {
                    ArchiveFormat::Iso
                };
                return Some(make_archive_sniff_result(fmt, declared_ext));
            }
            if sig == b"NSR02" || sig == b"NSR03" || sig == b"BEA01" {
                return Some(make_archive_sniff_result(ArchiveFormat::Udf, declared_ext));
            }
        }
    }

    // 11. Content-validated `.b64` / `.ihex` (only on explicit candidate extensions!)
    if ext == Some("b64") && is_valid_b64_candidate(full_bytes) {
        return Some(make_archive_sniff_result(ArchiveFormat::B64, declared_ext));
    }
    if ext == Some("ihex") && is_valid_ihex_candidate(full_bytes) {
        return Some(make_archive_sniff_result(ArchiveFormat::IHex, declared_ext));
    }

    // 12. Valid LZMA stream on explicit `.lzma` extension (props byte <= 224, valid dict size)
    if ext == Some("lzma") && head.len() >= 13 && head[0] <= 224 {
        let dict_sz = u32::from_le_bytes([head[1], head[2], head[3], head[4]]);
        if dict_sz >= 4096 {
            return Some(make_archive_sniff_result(ArchiveFormat::Lzma, declared_ext));
        }
    }

    None
}

fn is_valid_tar_header(head: &[u8]) -> bool {
    if head.len() < 512 {
        return false;
    }
    let magic = &head[257..263];
    if magic != b"ustar\0" && magic != b"ustar " {
        return false;
    }
    let chksum_field = &head[148..156];
    let Ok(chksum_str) = std::str::from_utf8(chksum_field) else {
        return false;
    };
    let trimmed = chksum_str.trim_matches(|c: char| c == '\0' || c.is_ascii_whitespace());
    let Ok(expected) = u32::from_str_radix(trimmed, 8) else {
        return false;
    };
    let mut unsigned_sum = 0u32;
    let mut signed_sum = 0i32;
    for (i, &b) in head[..512].iter().enumerate() {
        let v = if (148..156).contains(&i) { b' ' } else { b };
        unsigned_sum += v as u32;
        signed_sum += (v as i8) as i32;
    }
    unsigned_sum == expected || (signed_sum as u32) == expected
}

fn is_valid_b64_candidate(bytes: &[u8]) -> bool {
    if bytes.is_empty() {
        return false;
    }
    let mut non_ws = 0usize;
    let mut eq_seen = 0usize;
    let sample = &bytes[..bytes.len().min(SNIFF_HEADER_BYTES)];
    for &b in sample {
        if b.is_ascii_whitespace() {
            continue;
        }
        if b == b'=' {
            eq_seen += 1;
            if eq_seen > 2 {
                return false;
            }
        } else if b.is_ascii_alphanumeric() || b == b'+' || b == b'/' {
            if eq_seen > 0 {
                return false;
            }
        } else {
            return false;
        }
        non_ws += 1;
    }
    if bytes.len() <= SNIFF_HEADER_BYTES {
        non_ws >= 4 && non_ws % 4 == 0
    } else {
        non_ws >= 4
    }
}

fn is_valid_ihex_candidate(bytes: &[u8]) -> bool {
    let truncated = bytes.len() > SNIFF_HEADER_BYTES;
    let slice = &bytes[..bytes.len().min(SNIFF_HEADER_BYTES)];
    let text = match std::str::from_utf8(slice) {
        Ok(s) => s,
        Err(e) if truncated => match std::str::from_utf8(&slice[..e.valid_up_to()]) {
            Ok(s) => s,
            Err(_) => return false,
        },
        Err(_) => return false,
    };
    let lines: Vec<&str> = text.lines().collect();
    let check_lines = if truncated && !text.ends_with('\n') && lines.len() > 1 {
        &lines[..lines.len() - 1]
    } else {
        &lines[..]
    };
    let mut valid_records = 0usize;
    let mut seen_eof = false;
    for line in check_lines {
        let t = line.trim();
        if t.is_empty() {
            continue;
        }
        let Some(body) = t.strip_prefix(':') else {
            return false;
        };
        if body.len() < 10 || body.len() % 2 != 0 {
            return false;
        }
        let mut sum = 0u8;
        let mut rec_bytes = Vec::with_capacity(body.len() / 2);
        for chunk in body.as_bytes().as_chunks::<2>().0 {
            let Some(hi) = (chunk[0] as char).to_digit(16) else {
                return false;
            };
            let Some(lo) = (chunk[1] as char).to_digit(16) else {
                return false;
            };
            let v = ((hi << 4) | lo) as u8;
            sum = sum.wrapping_add(v);
            rec_bytes.push(v);
        }
        if rec_bytes.len() != rec_bytes[0] as usize + 5 || sum != 0 {
            return false;
        }
        if rec_bytes[3] == 0x01 {
            seen_eof = true;
        }
        valid_records += 1;
    }
    if !truncated {
        valid_records > 0 && seen_eof
    } else {
        valid_records > 0
    }
}

fn detect_model3d_format_magic(
    full_bytes: &[u8],
    head: &[u8],
    declared_ext: Option<String>,
) -> Option<SniffResult> {
    if head.is_empty() {
        return None;
    }
    let ext = declared_ext.as_deref();

    // 1. glTF Binary (`.glb`): `glTF` magic (`0x46546C67`)
    if head.len() >= 12 && head.starts_with(b"glTF") {
        return Some(make_model3d_sniff_result(Model3DFormat::Glb, declared_ext));
    }

    // 2. Kaydara FBX Binary or ASCII FBX
    if head.starts_with(b"Kaydara FBX Binary  \0") {
        return Some(make_model3d_sniff_result(Model3DFormat::Fbx, declared_ext));
    }
    if head.starts_with(b"; FBX ") {
        return Some(make_model3d_sniff_result(Model3DFormat::Fbx, declared_ext));
    }

    // 3. MagicaVoxel `.vox`
    if head.len() >= 8 && head.starts_with(b"VOX ") {
        return Some(make_model3d_sniff_result(Model3DFormat::Vox, declared_ext));
    }

    // 4. Quake II `.md2` (`IDP2` + LE version 8)
    if head.len() >= 8
        && head.starts_with(b"IDP2")
        && u32::from_le_bytes([head[4], head[5], head[6], head[7]]) == 8
    {
        return Some(make_model3d_sniff_result(Model3DFormat::Md2, declared_ext));
    }

    // 5. Stanford `.ply`
    if head.starts_with(b"ply\n") || head.starts_with(b"ply\r\n") {
        return Some(make_model3d_sniff_result(Model3DFormat::Ply, declared_ext));
    }

    // 5b. Blender, USD, Alembic, Quake III MD3, LightWave LWO, DirectX X, 3DS
    if head.starts_with(b"BLENDER") {
        return Some(make_model3d_sniff_result(Model3DFormat::Blend, declared_ext));
    }
    if head.starts_with(b"PXR-USDC") {
        return Some(make_model3d_sniff_result(Model3DFormat::Usdc, declared_ext));
    }
    if head.starts_with(b"#usda") {
        return Some(make_model3d_sniff_result(Model3DFormat::Usda, declared_ext));
    }
    if ext == Some("abc")
        && (head.starts_with(b"Ogawa")
            || head.starts_with(b"\x89HDF")
            || head.starts_with(b"HDF"))
    {
        return Some(make_model3d_sniff_result(Model3DFormat::Abc, declared_ext));
    }
    if head.starts_with(b"IDP3") {
        return Some(make_model3d_sniff_result(Model3DFormat::Md3, declared_ext));
    }
    if head.len() >= 12 && head.starts_with(b"FORM") && (&head[8..12] == b"LWO2" || &head[8..12] == b"LWOB") {
        return Some(make_model3d_sniff_result(Model3DFormat::Lwo, declared_ext));
    }
    if head.starts_with(b"xof ") {
        return Some(make_model3d_sniff_result(Model3DFormat::X, declared_ext));
    }
    if ext == Some("3ds") && head.len() >= 6 && head[0] == 0x4D && head[1] == 0x4D {
        return Some(make_model3d_sniff_result(Model3DFormat::ThreeDs, declared_ext));
    }

    // 6. 3MF / KMZ / USDZ ZIP containers
    if head.starts_with(&[b'P', b'K', 0x03, 0x04]) {
        if (find_subslice(head, b"3D/3dmodel.model").is_some()
            || find_subslice(head, b"3d/3dmodel.model").is_some())
            && (find_subslice(head, b"[Content_Types].xml").is_some() || ext == Some("3mf"))
        {
            return Some(make_model3d_sniff_result(
                Model3DFormat::ThreeMf,
                declared_ext,
            ));
        }
        if let Ok(mut archive) = zip::ZipArchive::new(Cursor::new(full_bytes)) {
            if let Some(res) = classify_zip_archive(&mut archive, declared_ext.clone()) {
                if res.container_kind == ContainerKind::Model3D {
                    return Some(res);
                }
            }
        }
    }

    // 7. STL (ASCII `solid ` validated against false binary headers matching `84 + tri_count * 50`)
    if ext == Some("stl") {
        if full_bytes.len() >= 84 {
            let tri_count = u32::from_le_bytes([
                full_bytes[80],
                full_bytes[81],
                full_bytes[82],
                full_bytes[83],
            ]) as u64;
            if 84 + tri_count.saturating_mul(50) == full_bytes.len() as u64 {
                return Some(make_model3d_sniff_result(Model3DFormat::Stl, declared_ext));
            }
        }
        return Some(make_model3d_sniff_result(Model3DFormat::Stl, declared_ext));
    }
    if head.starts_with(b"solid ") && find_subslice(&head[..head.len().min(512)], b"facet").is_some()
    {
        return Some(make_model3d_sniff_result(Model3DFormat::Stl, declared_ext));
    }

    // 8. Text-based 3D headers: PCD, OFF/COFF/NOFF, VRML, MD5Mesh, BVH, AC3D, COLLADA, 3DS ASE, glTF JSON, Blockbench JSON
    let slice = head.strip_prefix(&[0xEF, 0xBB, 0xBF]).unwrap_or(head);
    if let Ok(text) = std::str::from_utf8(&slice[..slice.len().min(2048)]) {
        let trimmed = text.trim_start();
        if trimmed.starts_with("# .PCD")
            || (trimmed.starts_with("VERSION ") && trimmed.contains("POINTS"))
        {
            return Some(make_model3d_sniff_result(Model3DFormat::Pcd, declared_ext));
        }
        if trimmed.starts_with("#VRML") {
            return Some(make_model3d_sniff_result(Model3DFormat::Wrl, declared_ext));
        }
        if trimmed.starts_with("MD5Version") {
            return Some(make_model3d_sniff_result(Model3DFormat::Md5Mesh, declared_ext));
        }
        if trimmed.starts_with("HIERARCHY") && trimmed.contains("ROOT") {
            return Some(make_model3d_sniff_result(Model3DFormat::Bvh, declared_ext));
        }
        if trimmed.starts_with("AC3Db") {
            return Some(make_model3d_sniff_result(Model3DFormat::Ac, declared_ext));
        }
        if trimmed.starts_with("*3DSMAX_ASCIIEXPORT") {
            return Some(make_model3d_sniff_result(Model3DFormat::Ase, declared_ext));
        }
        if trimmed.contains("<COLLADA") {
            return Some(make_model3d_sniff_result(Model3DFormat::Dae, declared_ext));
        }
        if matches!(
            trimmed.lines().next().map(str::trim),
            Some("OFF" | "COFF" | "NOFF" | "NCOFF")
        ) || (ext == Some("off") && (trimmed.starts_with("OFF") || trimmed.starts_with("COFF")))
        {
            return Some(make_model3d_sniff_result(Model3DFormat::Off, declared_ext));
        }
        if trimmed.starts_with('{') {
            if ext == Some("gltf") && trimmed.contains("\"asset\"") {
                return Some(make_model3d_sniff_result(Model3DFormat::Gltf, declared_ext));
            }
            if ext == Some("bbmodel")
                && (trimmed.contains("\"meta\"")
                    || trimmed.contains("\"elements\"")
                    || trimmed.contains("\"model_format\""))
            {
                return Some(make_model3d_sniff_result(
                    Model3DFormat::Bbmodel,
                    declared_ext,
                ));
            }
        }
    }

    None
}

fn detect_font_format_magic(head: &[u8], declared_ext: Option<String>) -> Option<SniffResult> {
    if head.len() < 4 {
        return None;
    }
    let ext = declared_ext.as_deref();

    // WOFF1 / WOFF2
    if head.starts_with(b"wOFF") && head.len() >= 12 {
        return Some(make_font_sniff_result(FontFormat::Woff, declared_ext));
    }
    if head.starts_with(b"wOF2") && head.len() >= 12 {
        return Some(make_font_sniff_result(FontFormat::Woff2, declared_ext));
    }

    // OpenType CFF (`OTTO`)
    if head.starts_with(b"OTTO") && is_valid_sfnt_offset_table(head) {
        return Some(make_font_sniff_result(FontFormat::Otf, declared_ext));
    }

    // TrueType/OpenType Collection (`ttcf`)
    if head.starts_with(b"ttcf") && head.len() >= 12 {
        let major = u16::from_be_bytes([head[4], head[5]]);
        let num_fonts = u32::from_be_bytes([head[8], head[9], head[10], head[11]]);
        if matches!(major, 1 | 2) && (1..=256).contains(&num_fonts) {
            let fmt = if ext == Some("otc") {
                FontFormat::Otc
            } else {
                FontFormat::Ttc
            };
            return Some(make_font_sniff_result(fmt, declared_ext));
        }
    }

    // TrueType (`\x00\x01\x00\x00` or Apple `true`)
    if (head.starts_with(&[0x00, 0x01, 0x00, 0x00]) || head.starts_with(b"true"))
        && is_valid_sfnt_offset_table(head)
    {
        return Some(make_font_sniff_result(FontFormat::Ttf, declared_ext));
    }

    // BDF bitmap font (`STARTFONT `)
    if head.starts_with(b"STARTFONT ") {
        return Some(make_font_sniff_result(FontFormat::Bdf, declared_ext));
    }

    // X11 PCF bitmap font (`\x01fcp`)
    if head.starts_with(&[0x01, b'f', b'c', b'p']) {
        return Some(make_font_sniff_result(FontFormat::Pcf, declared_ext));
    }

    // PostScript Type 1 PFA (`%!PS-AdobeFont` / `%!FontType1`)
    let stripped = head.strip_prefix(&[0xEF, 0xBB, 0xBF]).unwrap_or(head);
    if stripped.starts_with(b"%!PS-AdobeFont") || stripped.starts_with(b"%!FontType1") {
        return Some(make_font_sniff_result(FontFormat::Pfa, declared_ext));
    }

    // PostScript Type 1 PFB (`\x80\x01` + LE u32 segment length + Type 1 header)
    if head.len() >= 6 && head[0] == 0x80 && head[1] == 0x01 {
        let seg_len = u32::from_le_bytes([head[2], head[3], head[4], head[5]]);
        let body = &head[6..];
        let has_t1_hdr = body.starts_with(b"%!PS-AdobeFont") || body.starts_with(b"%!FontType1");
        if seg_len > 0
            && (has_t1_hdr || (ext == Some("pfb") && seg_len < 64 * 1024 * 1024))
        {
            return Some(make_font_sniff_result(FontFormat::Pfb, declared_ext));
        }
    }

    None
}

fn is_valid_sfnt_offset_table(head: &[u8]) -> bool {
    if head.len() < 12 {
        return false;
    }
    let num_tables = u16::from_be_bytes([head[4], head[5]]);
    let search_range = u16::from_be_bytes([head[6], head[7]]);
    let entry_selector = u16::from_be_bytes([head[8], head[9]]);
    if !(1..=256).contains(&num_tables) || search_range == 0 || search_range % 16 != 0 {
        return false;
    }
    if entry_selector > 12 {
        return false;
    }
    // Check first table tag is printable ASCII when present.
    if head.len() >= 16 {
        return head[12..16].iter().all(|&b| (0x20..=0x7E).contains(&b));
    }
    true
}

fn detect_photometric_format_magic(
    head: &[u8],
    declared_ext: Option<String>,
) -> Option<SniffResult> {
    let ext = declared_ext.as_deref();
    let slice = head.strip_prefix(&[0xEF, 0xBB, 0xBF]).unwrap_or(head);
    let prefix = &slice[..slice.len().min(512)];
    if prefix.is_empty() {
        return None;
    }

    // Must be printable ASCII text (allow CR/LF/TAB) to prevent binary false positives.
    let is_ascii_text = prefix
        .iter()
        .all(|&b| matches!(b, b'\t' | b'\r' | b'\n' | 0x20..=0x7E));
    if !is_ascii_text {
        return None;
    }
    let text = std::str::from_utf8(prefix).ok()?;
    let trimmed = text.trim_start();

    // IESNA LM-63 (`IESNA...` header or `TILT=` directive in first 512 bytes)
    if trimmed.starts_with("IESNA") {
        return Some(make_photometric_sniff_result(
            PhotometricFormat::Ies,
            declared_ext,
        ));
    }
    if text.lines().any(|line| {
        if let Some(rest) = line.trim_start().strip_prefix("TILT=") {
            let r = rest.trim();
            r.starts_with("NONE") || r.starts_with("INCLUDE") || ext == Some("ies")
        } else {
            false
        }
    }) {
        return Some(make_photometric_sniff_result(
            PhotometricFormat::Ies,
            declared_ext,
        ));
    }

    // EULUMDAT (`.ldt` extension + plausible numeric header fields on lines 2..=6)
    if ext == Some("ldt") {
        let lines: Vec<&str> = slice
            .split(|&b| b == b'\n')
            .take(8)
            .filter_map(|l| std::str::from_utf8(l).ok())
            .map(|l| l.trim_end_matches('\r').trim())
            .collect();
        if lines.len() >= 6 {
            let parse_num = |s: &str| -> Option<f32> {
                if s.contains(',') && !s.contains('.') {
                    s.replace(',', ".").parse::<f32>().ok()
                } else {
                    s.parse::<f32>().ok()
                }
            };
            let ityp = parse_num(lines[1]);
            let isym = parse_num(lines[2]);
            let mc = parse_num(lines[3]);
            let ng = parse_num(lines[5]);
            if let (Some(it), Some(is), Some(m), Some(n)) = (ityp, isym, mc, ng) {
                if (0.0..=3.0).contains(&it)
                    && (0.0..=4.0).contains(&is)
                    && m >= 1.0
                    && n >= 1.0
                {
                    return Some(make_photometric_sniff_result(
                        PhotometricFormat::Ldt,
                        declared_ext,
                    ));
                }
            }
        }
    }

    None
}

fn detect_data_code_format_magic(
    head: &[u8],
    declared_ext: Option<String>,
) -> Option<SniffResult> {
    if head.is_empty() {
        return None;
    }
    let ext = declared_ext.as_deref();

    // 1. SQLite 3 database header (`SQLite format 3\0`)
    if head.starts_with(b"SQLite format 3\0") {
        return Some(make_data_code_sniff_result(
            DataCodeFormat::Sqlite,
            declared_ext,
        ));
    }

    // 2. RTF (`{\rtf`)
    if head.starts_with(b"{\\rtf") {
        return Some(make_data_code_sniff_result(
            DataCodeFormat::Rtf,
            declared_ext,
        ));
    }

    // 3. OLE2 Compound File (`D0 CF 11 E0 A1 B1 1A E1`) strictly gated to `.xls`
    if head.starts_with(&[0xD0, 0xCF, 0x11, 0xE0, 0xA1, 0xB1, 0x1A, 0xE1]) && ext == Some("xls") {
        return Some(make_data_code_sniff_result(
            DataCodeFormat::Xls,
            declared_ext,
        ));
    }

    None
}

fn detect_document_format_magic(
    full_bytes: &[u8],
    head: &[u8],
    declared_ext: Option<String>,
) -> Option<SniffResult> {
    if head.is_empty() {
        return None;
    }
    let ext = declared_ext.as_deref();

    // 1. PDF (`%PDF-`, tolerating small leading BOM/junk up to 1024 bytes per PDF spec)
    let pdf_scan = &head[..head.len().min(1024)];
    if pdf_scan.starts_with(b"%PDF-") || find_subslice(pdf_scan, b"%PDF-").is_some() {
        return Some(make_document_sniff_result(DocumentFormat::Pdf, declared_ext));
    }

    // 2. DjVu (`AT&TFORM....DJVU` / `DJVM` / `PM44` / `BM44`)
    if head.len() >= 16
        && &head[0..8] == b"AT&TFORM"
        && matches!(&head[12..16], b"DJVU" | b"DJVM" | b"PM44" | b"BM44")
    {
        return Some(make_document_sniff_result(DocumentFormat::Djvu, declared_ext));
    }

    // 3. PostScript / EPS (`%!PS-Adobe` excluding `%!PS-AdobeFont` & `.pfa`/`.pfb`, or DOS EPS)
    if head.starts_with(&[0xC5, 0xD0, 0xD3, 0xC6]) && !matches!(ext, Some("pfa" | "pfb")) {
        return Some(make_document_sniff_result(DocumentFormat::Eps, declared_ext));
    }
    if head.starts_with(b"%!PS-Adobe")
        && !head.starts_with(b"%!PS-AdobeFont")
        && !head.starts_with(b"%!FontType1")
        && !matches!(ext, Some("pfa" | "pfb"))
    {
        let probe = &head[..head.len().min(256)];
        let is_eps = ext == Some("eps") || find_subslice(probe, b"EPSF").is_some();
        let dfmt = if is_eps {
            DocumentFormat::Eps
        } else {
            DocumentFormat::Ps
        };
        return Some(make_document_sniff_result(dfmt, declared_ext));
    }

    // 4. Mobipocket (`BOOKMOBI` at byte offset 60)
    if head.len() >= 68 && &head[60..68] == b"BOOKMOBI" {
        return Some(make_document_sniff_result(DocumentFormat::Mobi, declared_ext));
    }

    // 5. ZIP-based Document containers (`.epub`, `.odt`, `.docx`, `.pptx`, `.xps`, `.oxps`, `.cbz`),
    //    checking `.kra`/`.ora` FIRST so Krita and OpenRaster remain strictly `ContainerKind::Image`!
    if head.starts_with(&[b'P', b'K', 0x03, 0x04]) {
        // First try full in-memory ZIP central directory if `full_bytes` is a complete archive
        if let Ok(mut archive) = zip::ZipArchive::new(Cursor::new(full_bytes)) {
            if let Some(res) = classify_zip_archive(&mut archive, declared_ext.clone()) {
                return Some(res);
            }
        }
        // Fallback header scan for partial/truncated 8 KiB buffers
        if find_subslice(head, b"application/x-krita").is_some()
            || find_subslice(head, b"maindoc.xml").is_some()
            || find_subslice(head, b"image/openraster").is_some()
            || find_subslice(head, b"stack.xml").is_some()
            || find_subslice(head, b"mergedimage.png").is_some()
            || matches!(ext, Some("kra" | "ora"))
        {
            return None; // Yield to Image sniffer!
        }
        if find_subslice(head, b"application/epub+zip").is_some() {
            return Some(make_document_sniff_result(DocumentFormat::Epub, declared_ext));
        }
        if find_subslice(head, b"application/vnd.oasis.opendocument.text").is_some() {
            return Some(make_document_sniff_result(DocumentFormat::Odt, declared_ext));
        }
        if find_subslice(head, b"application/vnd.oasis.opendocument.spreadsheet").is_some() {
            return Some(make_data_code_sniff_result(DataCodeFormat::Ods, declared_ext));
        }
        if find_subslice(head, b"xl/workbook.xml").is_some()
            && (find_subslice(head, b"[Content_Types].xml").is_some()
                || matches!(ext, Some("xlsx" | "xlsm")))
        {
            return Some(make_data_code_sniff_result(DataCodeFormat::Xlsx, declared_ext));
        }
        if find_subslice(head, b"xl/workbook.bin").is_some()
            && (find_subslice(head, b"[Content_Types].xml").is_some() || ext == Some("xlsb"))
        {
            return Some(make_data_code_sniff_result(DataCodeFormat::Xlsb, declared_ext));
        }
        if find_subslice(head, b"word/document.xml").is_some()
            && (find_subslice(head, b"[Content_Types].xml").is_some() || ext == Some("docx"))
        {
            return Some(make_document_sniff_result(DocumentFormat::Docx, declared_ext));
        }
        if find_subslice(head, b"ppt/presentation.xml").is_some()
            && (find_subslice(head, b"[Content_Types].xml").is_some() || ext == Some("pptx"))
        {
            return Some(make_document_sniff_result(DocumentFormat::Pptx, declared_ext));
        }
        if (find_subslice(head, b"FixedDocumentSequence.fdseq").is_some()
            || find_subslice(head, b"FixedDocSeq.fdseq").is_some())
            && (find_subslice(head, b"[Content_Types].xml").is_some()
                || matches!(ext, Some("xps" | "oxps")))
        {
            let fmt = if ext == Some("oxps") {
                DocumentFormat::Oxps
            } else {
                DocumentFormat::Xps
            };
            return Some(make_document_sniff_result(fmt, declared_ext));
        }
        if ext == Some("cbz") {
            return Some(make_document_sniff_result(DocumentFormat::Cbz, declared_ext));
        }
    }

    // 6. XML-based Document containers: FB2 (`<FictionBook`) & XHTML
    let xml_probe = &head[..head.len().min(1024)];
    let xml_slice = xml_probe.strip_prefix(&[0xEF, 0xBB, 0xBF]).unwrap_or(xml_probe);
    let text = match std::str::from_utf8(xml_slice) {
        Ok(s) => Some(s),
        Err(e) => std::str::from_utf8(&xml_slice[..e.valid_up_to()]).ok(),
    };
    if let Some(t) = text {
        let trimmed = t.trim_start();
        if trimmed.contains("<FictionBook") || trimmed.contains("<fictionbook") {
            return Some(make_document_sniff_result(DocumentFormat::Fb2, declared_ext));
        }
        let lower = trimmed.to_ascii_lowercase();
        if ext == Some("xhtml")
            && (lower.contains("<html")
                || lower.contains("<!doctype html")
                || lower.contains("xmlns=\"http://www.w3.org/1999/xhtml\""))
        {
            return Some(make_document_sniff_result(DocumentFormat::Xhtml, declared_ext));
        }
        if lower.contains("xmlns=\"http://www.w3.org/1999/xhtml\"") && lower.contains("<html") {
            return Some(make_document_sniff_result(DocumentFormat::Xhtml, declared_ext));
        }
    }

    None
}

fn detect_audio_format_magic(head: &[u8], ext: Option<&str>) -> Option<AudioFormat> {
    if head.is_empty() {
        return None;
    }

    // 1. OggS container: inspect BOS packet to separate Opus / Vorbis / OggFLAC / Speex vs Theora (.ogv / .ogm)
    if head.starts_with(b"OggS") {
        let probe = &head[..head.len().min(256)];
        if find_subslice(probe, b"\x80theora").is_some() {
            return None; // VideoFormat::Ogv handles this
        }
        if find_subslice(probe, b"Speex   ").is_some() {
            return Some(AudioFormat::Spx);
        }
        if find_subslice(probe, b"OpusHead").is_some() {
            return Some(AudioFormat::Opus);
        }
        if find_subslice(probe, b"\x01vorbis").is_some() {
            return Some(AudioFormat::Ogg);
        }
        if find_subslice(probe, b"\x7fFLAC").is_some() {
            return Some(AudioFormat::Flac);
        }
        return match ext {
            Some("ogv" | "ogm") => None, // Yield to VideoFormat::Ogv
            Some("spx") => Some(AudioFormat::Spx),
            Some("opus") => Some(AudioFormat::Opus),
            Some("flac") => Some(AudioFormat::Flac),
            _ => Some(AudioFormat::Ogg),
        };
    }

    // 2. EBML Matroska Audio (.mka) & WebM Audio (.weba) vs Video (.mkv / .webm)
    if head.starts_with(&[0x1A, 0x45, 0xDF, 0xA3]) {
        let probe = &head[..head.len().min(256)];
        if ext == Some("mka") && find_subslice(probe, b"webm").is_none() {
            return Some(AudioFormat::Mka);
        }
        if ext == Some("weba") {
            return Some(AudioFormat::Weba);
        }
    }

    // 3. ASF / WMA GUID when extension declares `.wma`
    const ASF_GUID: [u8; 16] = [
        0x30, 0x26, 0xB2, 0x75, 0x8E, 0x66, 0xCF, 0x11, 0xA6, 0xD9, 0x00, 0xAA, 0x00, 0x62, 0xCE,
        0x6C,
    ];
    if head.starts_with(&ASF_GUID) && ext == Some("wma") {
        return Some(AudioFormat::Wma);
    }

    // 4. ISO-BMFF `ftyp`: `M4A ` / `M4B ` / `M4P ` / `M4R ` (or isom/mp42/qt with audio ext)
    if head.len() >= 12 && &head[4..8] == b"ftyp" {
        let major = &head[8..12];
        if matches!(major, b"M4A " | b"M4B " | b"M4P " | b"M4R ") {
            return Some(if ext == Some("alac") {
                AudioFormat::Alac
            } else {
                AudioFormat::M4a
            });
        }
        if matches!(ext, Some("m4a" | "m4b" | "m4p" | "m4r" | "alac"))
            && matches!(
                major,
                b"isom" | b"iso2" | b"mp41" | b"mp42" | b"dash" | b"avc1"
            )
        {
            return Some(if ext == Some("alac") {
                AudioFormat::Alac
            } else {
                AudioFormat::M4a
            });
        }
        if ext == Some("qta") && major == b"qt  " {
            return Some(AudioFormat::Qta);
        }
        return None;
    }

    // 5. RIFF WAVE / XWMA, Wave64 (`riff` GUID)
    if head.len() >= 12 && &head[0..4] == b"RIFF" {
        if &head[8..12] == b"WAVE" {
            return Some(AudioFormat::Wav);
        }
        if &head[8..12] == b"XWMA" {
            return Some(AudioFormat::Xwma);
        }
    }
    const W64_GUID: [u8; 16] = [
        0x72, 0x69, 0x66, 0x66, 0x2E, 0x91, 0xCF, 0x11, 0xA5, 0xD6, 0x28, 0xDB, 0x04, 0xC1, 0x00,
        0x00,
    ];
    if head.starts_with(&W64_GUID) {
        return Some(AudioFormat::W64);
    }

    // 6. Native FLAC (`fLaC`)
    if head.starts_with(b"fLaC") {
        return Some(AudioFormat::Flac);
    }

    // 7. ID3v2 header (MP3, or occasionally prepended to FLAC / AAC / APE / WV)
    if head.starts_with(b"ID3") {
        return Some(match ext {
            Some("flac") => AudioFormat::Flac,
            Some("aac") => AudioFormat::Aac,
            Some("ape") => AudioFormat::Ape,
            Some("wv") => AudioFormat::Wv,
            _ => AudioFormat::Mp3,
        });
    }

    // 8. FORM AIFF / AIFC
    if head.len() >= 12
        && &head[0..4] == b"FORM"
        && (&head[8..12] == b"AIFF" || &head[8..12] == b"AIFC")
    {
        return Some(AudioFormat::Aiff);
    }

    // 9. Monkey's Audio (`MAC `)
    if head.starts_with(b"MAC ") {
        return Some(AudioFormat::Ape);
    }

    // 10. WavPack (`wvpk`)
    if head.starts_with(b"wvpk") {
        return Some(AudioFormat::Wv);
    }

    // 11. Musepack (`MPCK` SV8 or `MP+` SV7)
    if head.starts_with(b"MPCK") || head.starts_with(b"MP+") {
        return Some(AudioFormat::Mpc);
    }

    // 12. DTS (`7F FE 80 01`)
    if head.starts_with(&[0x7F, 0xFE, 0x80, 0x01]) {
        return Some(AudioFormat::Dts);
    }

    // 13. AMR (`#!AMR`)
    if head.starts_with(b"#!AMR") {
        return Some(AudioFormat::Amr);
    }

    // 14. Core Audio Format (`caff`)
    if head.starts_with(b"caff") {
        return Some(AudioFormat::Caf);
    }

    // 15. DSD Stream File (`DSD `) & DSDIFF (`FRM8....DSD `)
    if head.starts_with(b"DSD ") {
        return Some(AudioFormat::Dsf);
    }
    if head.len() >= 16 && &head[0..4] == b"FRM8" && &head[12..16] == b"DSD " {
        return Some(AudioFormat::Dff);
    }

    // 16. Tracker modules: XM, IT/MPTM, S3M, MOD, MED, MTM, FAR, ULT, OKT, DBM, DMF, DSM, DTM, PSM, PTM, MO3, 669, STPM, XPK, MMCMP
    if head.starts_with(b"Extended Module:") {
        return Some(if ext == Some("oxm") {
            AudioFormat::Tracker
        } else {
            AudioFormat::Xm
        });
    }
    if head.starts_with(b"IMPM") {
        return Some(if ext == Some("mptm") {
            AudioFormat::Tracker
        } else {
            AudioFormat::It
        });
    }
    if head.len() >= 48 && &head[44..48] == b"SCRM" {
        return Some(AudioFormat::S3m);
    }
    if head.len() >= 1084 {
        let sig = &head[1080..1084];
        if matches!(
            sig,
            b"M.K." | b"M!K!" | b"4CHN" | b"6CHN" | b"8CHN" | b"FLT4" | b"FLT8" | b"16CN" | b"32CN"
        ) {
            return Some(AudioFormat::Mod);
        }
    }
    if head.len() >= 4 && matches!(&head[0..4], b"MMD0" | b"MMD1" | b"MMD2" | b"MMD3")
        || (head.len() >= 4 && head.starts_with(b"MTM") && head[3] <= 0x20)
        || head.starts_with(b"FAR\xFE")
        || head.starts_with(b"MAS_UTrack_V00")
        || head.starts_with(b"OKTASONG")
        || head.starts_with(b"DBM0")
        || head.starts_with(b"DDMF")
        || head.starts_with(b"DSMF")
        || head.starts_with(b"D.T.")
        || head.starts_with(b"PSM ")
        || head.starts_with(b"PTMF")
        || head.starts_with(b"MO3")
        || head.starts_with(b"STPM")
        || head.starts_with(b"XPKF")
        || head.starts_with(b"ziRC")
        || (ext == Some("669") && (head.starts_with(b"if") || head.starts_with(b"JN")))
    {
        return Some(AudioFormat::Tracker);
    }

    // 16b. Pro, Game & Lossless Audio magic bytes
    if head.starts_with(b".snd") {
        return Some(AudioFormat::Au);
    }
    if head.starts_with(b"Creative Voice File\x1A") {
        return Some(AudioFormat::Voc);
    }
    if head.starts_with(b"TTA1") {
        return Some(AudioFormat::Tta);
    }
    if head.starts_with(b"tBaK") {
        return Some(AudioFormat::Tak);
    }
    if head.starts_with(b"ajkg") {
        return Some(AudioFormat::Shn);
    }
    if head.starts_with(b"RSTM") {
        return Some(AudioFormat::Brstm);
    }
    if head.starts_with(b"FSTM") {
        return Some(AudioFormat::Bfstm);
    }
    if head.starts_with(b"FSB3") || head.starts_with(b"FSB4") || head.starts_with(b"FSB5") {
        return Some(AudioFormat::Fsb);
    }
    if head.starts_with(b"VAGp") {
        return Some(AudioFormat::Vag);
    }
    if head.starts_with(b"XVAG") {
        return Some(AudioFormat::Xvag);
    }
    if head.starts_with(b"STRM") {
        return Some(AudioFormat::Ast);
    }
    if head.starts_with(b"qoaf") {
        return Some(AudioFormat::Qoa);
    }
    if head.starts_with(b"ea3\x03") || head.starts_with(b"EA3\x03") {
        return Some(AudioFormat::Oma);
    }
    if head.starts_with(b".SoX") || head.starts_with(b"XoS.") {
        return Some(AudioFormat::Sox);
    }
    if head.len() >= 8 && head[4..8] == [0xF8, 0x72, 0x6F, 0xBA] {
        return Some(AudioFormat::TrueHd);
    }
    if head.len() >= 8 && head[4..8] == [0xF8, 0x72, 0x6F, 0xBB] {
        return Some(AudioFormat::Mlp);
    }

    // 17. E-AC-3 (`0B 77` with bsid 11..=16) & AC-3 syncword (`0B 77`)
    if head.starts_with(&[0x0B, 0x77]) {
        if head.len() >= 6 && (11..=16).contains(&(head[5] >> 3)) {
            return Some(AudioFormat::Eac3);
        }
        if ext == Some("ac3")
            || (head.len() >= 5 && (head[4] & 0xC0) != 0xC0 && (head[4] & 0x3F) < 38)
        {
            return Some(AudioFormat::Ac3);
        }
    }

    // 18. ADTS AAC (`FF F1` / `FF F9`)
    if head.len() >= 2 && head[0] == 0xFF && matches!(head[1], 0xF1 | 0xF9) {
        return Some(AudioFormat::Aac);
    }

    // 19. MP3/MP2/MP1 MPEG frame sync (Layer 1/2 guarded by extension to avoid UTF-16LE BOM `FF FE`)
    if head.len() >= 2 && head[0] == 0xFF {
        if matches!(head[1], 0xFB | 0xF3 | 0xF2 | 0xFA | 0xE3 | 0xE2) {
            return Some(AudioFormat::Mp3);
        }
        if matches!(ext, Some("mp2" | "mp1"))
            && matches!(
                head[1],
                0xFD | 0xFC | 0xF5 | 0xF4 | 0xE5 | 0xE4 | 0xFF | 0xFE | 0xF7 | 0xF6 | 0xE7 | 0xE6
            )
        {
            return Some(AudioFormat::Mp3);
        }
    }

    None
}

fn detect_video_format_magic(head: &[u8], ext: Option<&str>) -> Option<VideoFormat> {
    if head.is_empty() {
        return None;
    }

    // 1. EBML (Matroska .mkv / WebM .webm): 1A 45 DF A3
    if head.starts_with(&[0x1A, 0x45, 0xDF, 0xA3]) {
        let probe = &head[..head.len().min(256)];
        if find_subslice(probe, b"webm").is_some() {
            return Some(VideoFormat::Webm);
        }
        if find_subslice(probe, b"matroska").is_some() {
            return Some(VideoFormat::Mkv);
        }
        return Some(match ext {
            Some("webm") => VideoFormat::Webm,
            _ => VideoFormat::Mkv,
        });
    }

    // 2. RIFF AVI: "RIFF" .... "AVI "
    if head.len() >= 12 && &head[0..4] == b"RIFF" && &head[8..12] == b"AVI " {
        return Some(VideoFormat::Avi);
    }

    // 3. ASF / WMV GUID: 30 26 B2 75 8E 66 CF 11 A6 D9 00 AA 00 62 CE 6C
    const ASF_GUID: [u8; 16] = [
        0x30, 0x26, 0xB2, 0x75, 0x8E, 0x66, 0xCF, 0x11, 0xA6, 0xD9, 0x00, 0xAA, 0x00, 0x62, 0xCE,
        0x6C,
    ];
    if head.starts_with(&ASF_GUID) {
        return Some(match ext {
            Some("asf") => VideoFormat::Asf,
            _ => VideoFormat::Wmv,
        });
    }

    // 4. FLV: 46 4C 56 01
    if head.starts_with(&[0x46, 0x4C, 0x56, 0x01]) {
        return Some(VideoFormat::Flv);
    }

    // 5. MPEG-TS (0x47 sync byte at 0, 188[, 376]) & M2TS (0x47 at 4, 196[, 388])
    if (head.len() > 376 && head[0] == 0x47 && head[188] == 0x47 && head[376] == 0x47)
        || ((189..=376).contains(&head.len())
            && head[0] == 0x47
            && head[188] == 0x47
            && matches!(ext, Some("ts" | "trp" | "tp")))
    {
        return Some(VideoFormat::Ts);
    }

    // 6. M2TS / MTS (4-byte timestamp prefix + 0x47 sync byte at 4, 196[, 388])
    if (head.len() > 388 && head[4] == 0x47 && head[196] == 0x47 && head[388] == 0x47)
        || ((197..=388).contains(&head.len())
            && head[4] == 0x47
            && head[196] == 0x47
            && matches!(ext, Some("m2ts" | "mts")))
    {
        return Some(VideoFormat::M2ts);
    }

    // 7. MPEG-PS / VOB: 00 00 01 BA (must precede generic Annex-B check!)
    if head.starts_with(&[0x00, 0x00, 0x01, 0xBA]) {
        return Some(match ext {
            Some("vob") => VideoFormat::Vob,
            _ => VideoFormat::Mpeg,
        });
    }

    // 7b. Broadcast, DVR, Cinema, Astronomy & Game Video magic bytes
    if head.starts_with(&[0x00, 0x00, 0x00, 0x00, 0x01, 0xBC]) {
        return Some(VideoFormat::Gxf);
    }
    const WTV_GUID: [u8; 16] = [
        0xB7, 0xD8, 0x00, 0x20, 0x37, 0x49, 0xDA, 0x11, 0xA6, 0x4E, 0x00, 0x07, 0xE9, 0x5E, 0xAD,
        0x8D,
    ];
    if head.starts_with(&WTV_GUID) {
        return Some(VideoFormat::Wtv);
    }
    if head.starts_with(b"DKIF") {
        return Some(VideoFormat::Ivf);
    }
    if head.starts_with(b"BIK") || head.starts_with(b"KB2") {
        return Some(VideoFormat::Bink);
    }
    if head.starts_with(b"SMK2") || head.starts_with(b"SMK4") {
        return Some(VideoFormat::Smacker);
    }
    if head.len() >= 8 && (&head[4..8] == b"RED1" || &head[4..8] == b"RED2") {
        return Some(VideoFormat::R3d);
    }
    if head.len() >= 4 && matches!(&head[0..3], b"FWS" | b"CWS" | b"ZWS") && head[3] <= 60 {
        return Some(VideoFormat::Swf);
    }
    if head.starts_with(&[0x84, 0x10, 0xFF, 0xFF, 0xFF, 0xFF]) {
        return Some(VideoFormat::Roq);
    }
    if head.starts_with(b"nut/multimedia container\0") {
        return Some(VideoFormat::Nut);
    }
    if head.starts_with(b"NSVf") || head.starts_with(b"NSVs") {
        return Some(VideoFormat::Nsv);
    }
    if head.starts_with(b"MythTVVideo\0") || head.starts_with(b"NuppelVideo\0") {
        return Some(VideoFormat::Nuv);
    }
    if head.starts_with(b"CRID") {
        return Some(VideoFormat::Usm);
    }
    if head.starts_with(b"THP\0") {
        return Some(VideoFormat::Thp);
    }
    if head.starts_with(b"LUCAM-RECORDER") {
        return Some(VideoFormat::Ser);
    }
    if head.starts_with(b"DHAV") {
        return Some(VideoFormat::Dav);
    }
    if head.len() >= 6 && matches!(u16::from_le_bytes([head[4], head[5]]), 0xAF11 | 0xAF12) {
        let ext_ok = matches!(ext, Some("fli" | "flc" | "flx"));
        let hdr_ok = head.len() >= 12
            && u16::from_le_bytes([head[6], head[7]]) > 0
            && u16::from_le_bytes([head[8], head[9]]) > 0
            && u16::from_le_bytes([head[10], head[11]]) > 0;
        if ext_ok || hdr_ok {
            return Some(VideoFormat::Flic);
        }
    }
    // Elementary MJPEG stream with explicit `.mjpg`/`.mjpeg` extension
    if head.len() >= 3
        && head[0] == 0xFF
        && head[1] == 0xD8
        && head[2] == 0xFF
        && matches!(ext, Some("mjpg" | "mjpeg"))
    {
        return Some(VideoFormat::RawBitstream);
    }
    // Annex-B elementary video bitstreams (strictly extension-gated & non-MPEG-PS/non-ICO)
    if matches!(
        ext,
        Some("h264" | "264" | "h265" | "hevc" | "265" | "vvc" | "h266" | "vc1" | "avs2" | "avs3")
    ) && (head.starts_with(&[0x00, 0x00, 0x00, 0x01])
        || (head.len() >= 4
            && head.starts_with(&[0x00, 0x00, 0x01])
            && head[3] != 0x00
            && head[3] != 0xBA))
    {
        return Some(VideoFormat::RawBitstream);
    }

    // 8. Ogg Theora (.ogv / .ogm): "OggS" + "\x80theora"
    if head.starts_with(b"OggS")
        && (find_subslice(head, b"\x80theora").is_some() || matches!(ext, Some("ogv" | "ogm")))
    {
        return Some(VideoFormat::Ogv);
    }

    // 9. MXF SMPTE partition pack
    const MXF_MAGIC: [u8; 13] = [
        0x06, 0x0E, 0x2B, 0x34, 0x02, 0x05, 0x01, 0x01, 0x0D, 0x01, 0x02, 0x01, 0x01,
    ];
    if head.starts_with(&MXF_MAGIC) {
        return Some(VideoFormat::Mxf);
    }

    // 10. RMVB (".RMF")
    if head.starts_with(b".RMF") {
        return Some(VideoFormat::Rmvb);
    }

    // 11. Y4M ("YUV4MPEG2 ")
    if head.starts_with(b"YUV4MPEG2 ") {
        return Some(VideoFormat::Y4m);
    }

    // 12. ISO-BMFF `ftyp` video brands — explicitly NEVER collide with image brands
    //     (`avif`, `avis`, `heic`, `heix`, `hevc`, `hevx`, `heim`, `heis`, `mif1`, `msf1`,
    //      `crx `, `jp2 `, `jpx `, `jpm `, `j2is`).
    if head.len() >= 12 && &head[4..8] == b"ftyp" {
        let box_len = u32::from_be_bytes([head[0], head[1], head[2], head[3]]) as usize;
        let scan_end = box_len.clamp(12, head.len());
        let major = &head[8..12];
        let brands = &head[8..scan_end];

        // If major brand is an Image ISO-BMFF format, yield immediately to image sniffer!
        let is_image_major = matches!(
            major,
            b"avif"
                | b"avis"
                | b"avci"
                | b"heic"
                | b"heix"
                | b"hevc"
                | b"hevx"
                | b"heim"
                | b"heis"
                | b"mif1"
                | b"msf1"
                | b"crx "
                | b"jp2 "
                | b"jpx "
                | b"jpm "
                | b"j2is"
        );
        if is_image_major {
            return None;
        }
        // Also bail if compatible brands declare an image container (e.g., avif/avci/heic/crx)
        if contains_brand(brands, b"avif")
            || contains_brand(brands, b"avis")
            || contains_brand(brands, b"avci")
            || contains_brand(brands, b"heic")
            || contains_brand(brands, b"heix")
            || contains_brand(brands, b"crx ")
            || contains_brand(brands, b"jp2 ")
        {
            return None;
        }

        if major == b"qt  " {
            return Some(VideoFormat::Mov);
        }
        if major == b"mjp2" || contains_brand(brands, b"mjp2") {
            return Some(VideoFormat::Mj2);
        }
        if major == b"f4v " {
            return Some(VideoFormat::F4v);
        }
        if major == b"M4V " || major == b"M4VH" || major == b"M4VP" {
            return Some(VideoFormat::M4v);
        }
        if major.starts_with(b"3gp") || major.starts_with(b"3g2") {
            return Some(VideoFormat::ThreeGp);
        }
        if matches!(
            major,
            b"mp41" | b"mp42" | b"isom" | b"iso2" | b"avc1" | b"mp4v" | b"dash" | b"MSNV"
        ) || contains_brand(brands, b"mp41")
            || contains_brand(brands, b"mp42")
            || contains_brand(brands, b"isom")
            || contains_brand(brands, b"iso2")
            || contains_brand(brands, b"avc1")
        {
            return Some(match ext {
                Some("m4v") => VideoFormat::M4v,
                Some("mov") => VideoFormat::Mov,
                Some("f4v") => VideoFormat::F4v,
                Some("3gp" | "3g2") => VideoFormat::ThreeGp,
                _ => VideoFormat::Mp4,
            });
        }
        if contains_brand(brands, b"qt  ") {
            return Some(VideoFormat::Mov);
        }
        if contains_brand(brands, b"M4V ") {
            return Some(VideoFormat::M4v);
        }
    }

    None
}

fn detect_format(head: &[u8], ext: Option<&str>) -> ImageFormat {
    if head.is_empty() {
        return ImageFormat::Unknown;
    }

    // 1. PNG / APNG
    if head.starts_with(&[0x89, b'P', b'N', b'G', 0x0D, 0x0A, 0x1A, 0x0A]) {
        if has_png_actl_chunk(head) {
            return ImageFormat::Apng;
        }
        return ImageFormat::Png;
    }

    // 1b. JNG (JPEG Network Graphics) & JBIG2
    if head.starts_with(&[0x8B, b'J', b'N', b'G', 0x0D, 0x0A, 0x1A, 0x0A]) {
        return ImageFormat::Jng;
    }
    if head.starts_with(&[0x97, b'J', b'B', b'2', 0x0D, 0x0A, 0x1A, 0x0A]) {
        return ImageFormat::Jbig2;
    }

    // 2. JPEG
    if head.len() >= 3 && head[0] == 0xFF && head[1] == 0xD8 && head[2] == 0xFF {
        return ImageFormat::Jpeg;
    }

    // 3. WebP (RIFF....WEBP) / Windows Animated Cursor (RIFF....ACON)
    if head.len() >= 12 && &head[0..4] == b"RIFF" {
        if &head[8..12] == b"WEBP" {
            return ImageFormat::WebP;
        }
        if &head[8..12] == b"ACON" {
            return ImageFormat::Ani;
        }
    }

    // 4. GIF
    if head.starts_with(b"GIF87a") || head.starts_with(b"GIF89a") {
        return ImageFormat::Gif;
    }

    // 5. OpenEXR
    if head.starts_with(&[0x76, 0x2F, 0x31, 0x01]) {
        return ImageFormat::Exr;
    }

    // 6. Radiance HDR
    if head.starts_with(b"#?RADIANCE") || head.starts_with(b"#?RGBE") {
        return ImageFormat::Hdr;
    }

    // 7. KTX2
    if head.starts_with(&[0xAB, b'K', b'T', b'X', b' ', b'2', b'0', 0xBB, 0x0D, 0x0A, 0x1A, 0x0A]) {
        return ImageFormat::Ktx2;
    }

    // 8. DDS / VTF
    if head.starts_with(b"DDS ") {
        return ImageFormat::Dds;
    }
    if head.starts_with(b"VTF\0") {
        return ImageFormat::Vtf;
    }

    // 9. QOI
    if head.starts_with(b"qoif") {
        return ImageFormat::Qoi;
    }

    // 10. PSD / PSB
    if head.len() >= 6 && &head[0..4] == b"8BPS" {
        if head[4] == 0x00 && head[5] == 0x02 {
            return ImageFormat::Psb;
        }
        return ImageFormat::Psd;
    }

    // 11. ICNS
    if head.starts_with(b"icns") {
        return ImageFormat::Icns;
    }

    // 12. RPGMVP (RPG Maker MV / MZ encrypted PNG: 16-byte header starting with "RPGMV\0")
    if head.len() >= 16 && head.starts_with(b"RPGMV\0") {
        return ImageFormat::Rpgmvp;
    }

    // 13. Fuji RAF
    if head.starts_with(b"FUJIFILMCCD-RAW ") {
        return ImageFormat::Raf;
    }

    // 14. Olympus ORF (`IIRO` or `IIRS`)
    if head.starts_with(b"IIRO") || head.starts_with(b"IIRS") {
        return ImageFormat::Orf;
    }

    // 15. Panasonic RW2 (`II\x55\x00`)
    if head.starts_with(&[b'I', b'I', 0x55, 0x00]) {
        return ImageFormat::Rw2;
    }

    // 16. JPEG XR (`II\xBC\x01` or `II\xBC\x00`)
    if head.starts_with(&[0x49, 0x49, 0xBC, 0x01]) || head.starts_with(&[0x49, 0x49, 0xBC, 0x00]) {
        return ImageFormat::Jxr;
    }

    // 17. JPEG XL (codestream `FF 0A` or ISOBMFF container)
    if head.starts_with(&[0xFF, 0x0A])
        || head.starts_with(&[
            0x00, 0x00, 0x00, 0x0C, 0x4A, 0x58, 0x4C, 0x20, 0x0D, 0x0A, 0x87, 0x0A,
        ])
    {
        return ImageFormat::Jxl;
    }

    // 17b. JPEG 2000 (JP2 container or J2K/J2C codestream)
    if head.starts_with(&[
        0x00, 0x00, 0x00, 0x0C, 0x6A, 0x50, 0x20, 0x20, 0x0D, 0x0A, 0x87, 0x0A,
    ]) || head.starts_with(&[0xFF, 0x4F, 0xFF, 0x51])
    {
        return ImageFormat::Jp2;
    }

    // 17b2. Kodak Cineon (.cin), Amiga IFF/ILBM (.iff/.ilbm/.lbm), MIFF, VIFF, MRW, X3F
    if head.starts_with(&[0x80, 0x2A, 0x5F, 0xD7]) {
        return ImageFormat::Cin;
    }
    if head.len() >= 12
        && &head[0..4] == b"FORM"
        && (&head[8..12] == b"ILBM" || &head[8..12] == b"PBM ")
    {
        return ImageFormat::Ilbm;
    }
    if head.starts_with(b"id=ImageMagick") {
        return ImageFormat::Miff;
    }
    if head.len() >= 2 && head[0] == 0xAB && head[1] == 0x01 && ext == Some("viff") {
        return ImageFormat::Viff;
    }
    if head.starts_with(&[0x00, b'M', b'R', b'M']) || head.starts_with(b"FOVb") {
        return ImageFormat::Raw;
    }

    // 17c. Aseprite (.ase / .aseprite): 128-byte header with magic 0xA5E0 LE at offset 4
    if is_likely_aseprite(head) {
        return ImageFormat::Aseprite;
    }

    // 17d. Sun Raster (.ras)
    if head.starts_with(&[0x59, 0xA6, 0x6A, 0x95]) {
        return ImageFormat::Ras;
    }

    // 17e. SGI RGB (.sgi)
    if head.len() >= 6
        && head[0] == 0x01
        && head[1] == 0xDA
        && matches!(head[2], 0 | 1)
        && matches!(head[3], 1 | 2)
        && matches!(u16::from_be_bytes([head[4], head[5]]), 1..=3)
    {
        return ImageFormat::Sgi;
    }

    // 17f. WMF (Aldus placeable or standard WMF) / EMF (PostScript `.ps`/`.eps` strictly excluded)
    if head.starts_with(&[0xD7, 0xCD, 0xC6, 0x9A])
        || (head.len() >= 6
            && matches!(head[0], 0x01 | 0x02)
            && head[1] == 0x00
            && head[2] == 0x09
            && head[3] == 0x00
            && head[4] == 0x00
            && matches!(head[5], 0x01 | 0x03))
    {
        return ImageFormat::Wmf;
    }
    if head.len() >= 44
        && head.starts_with(&[0x01, 0x00, 0x00, 0x00])
        && &head[40..44] == b" EMF"
    {
        return ImageFormat::Emf;
    }

    // 18. GIMP XCF
    if head.starts_with(b"gimp xcf ") {
        return ImageFormat::Xcf;
    }

    // 19. DICOM (`DICM` at offset 128)
    if head.len() >= 132 && &head[128..132] == b"DICM" {
        return ImageFormat::Dcm;
    }

    // 20. FITS (`SIMPLE  =`)
    if head.starts_with(b"SIMPLE  =") {
        return ImageFormat::Fits;
    }

    // 21. DPX (`SDPX` big-endian or `XPDS` little-endian)
    if head.starts_with(b"SDPX") || head.starts_with(b"XPDS") {
        return ImageFormat::Dpx;
    }

    // 22. ISOBMFF (`ftyp` box at offset 4): CR3 / JP2 / AVIF / HEIC
    if head.len() >= 12 && &head[4..8] == b"ftyp" {
        let box_len = u32::from_be_bytes([head[0], head[1], head[2], head[3]]) as usize;
        let scan_end = box_len.clamp(12, head.len());
        let brands = &head[8..scan_end];
        if contains_brand(brands, b"crx ") {
            return ImageFormat::Cr3;
        }
        if contains_brand(brands, b"jp2 ")
            || contains_brand(brands, b"jpx ")
            || contains_brand(brands, b"jpm ")
            || contains_brand(brands, b"j2is")
        {
            return ImageFormat::Jp2;
        }
        if contains_brand(brands, b"avif")
            || contains_brand(brands, b"avis")
            || contains_brand(brands, b"avci")
        {
            return ImageFormat::Avif;
        }
        if contains_brand(brands, b"heic")
            || contains_brand(brands, b"heix")
            || contains_brand(brands, b"hevc")
            || contains_brand(brands, b"hevx")
            || contains_brand(brands, b"heim")
            || contains_brand(brands, b"heis")
            || contains_brand(brands, b"mif1")
            || contains_brand(brands, b"msf1")
        {
            return ImageFormat::Heic;
        }
    }

    // 23. TIFF, BigTIFF (`II+\0` / `MM\0+`), and TIFF-based Camera RAWs
    if head.starts_with(&[b'I', b'I', 0x2B, 0x00]) || head.starts_with(&[b'M', b'M', 0x00, 0x2B]) {
        return ImageFormat::Tiff;
    }
    if head.starts_with(&[b'I', b'I', 0x2A, 0x00]) || head.starts_with(&[b'M', b'M', 0x00, 0x2A]) {
        // Canon CR2 has `CR\x02` at offset 8..11
        if head.len() >= 11 && &head[8..10] == b"CR" && head[10] == 0x02 {
            return ImageFormat::Cr2;
        }
        // Check extension hint for TIFF-based RAW formats
        match ext {
            Some("dng") => return ImageFormat::Dng,
            Some("nef") => return ImageFormat::Nef,
            Some("arw") => return ImageFormat::Arw,
            Some("cr2") => return ImageFormat::Cr2,
            Some("dcr" | "pef" | "srw" | "3fr" | "erf" | "kdc" | "mos" | "iiq") => {
                return ImageFormat::Raw
            }
            _ => {}
        }
        // Detect DNGVersion tag (0xC612) in IFD0 even if extension is wrong
        if has_tiff_tag_in_header(head, 0xC612) {
            return ImageFormat::Dng;
        }
        return ImageFormat::Tiff;
    }

    // 24. BMP / Headerless DIB
    if head.len() >= 14 && head.starts_with(b"BM") {
        let dib_size = u32::from_le_bytes([head[14.min(head.len() - 1)], 0, 0, 0]);
        let _ = dib_size;
        if head.len() >= 18 {
            let hdr_size = u32::from_le_bytes([head[14], head[15], head[16], head[17]]);
            if matches!(hdr_size, 12 | 40 | 52 | 56 | 64 | 108 | 124) {
                return ImageFormat::Bmp;
            }
        } else {
            return ImageFormat::Bmp;
        }
    }
    if is_likely_dib(head) {
        return ImageFormat::Dib;
    }

    // 25. ICO / CUR
    if head.len() >= 6 && head[0] == 0x00 && head[1] == 0x00 {
        let count = u16::from_le_bytes([head[4], head[5]]);
        if count > 0 {
            if head[2] == 0x01 && head[3] == 0x00 {
                return ImageFormat::Ico;
            }
            if head[2] == 0x02 && head[3] == 0x00 {
                return ImageFormat::Cur;
            }
        }
    }

    // 26. ZIP-based layered containers (.kra / .ora)
    if head.starts_with(&[b'P', b'K', 0x03, 0x04]) {
        if find_subslice(head, b"application/x-krita").is_some()
            || find_subslice(head, b"maindoc.xml").is_some()
        {
            return ImageFormat::Kra;
        }
        if find_subslice(head, b"image/openraster").is_some()
            || find_subslice(head, b"stack.xml").is_some()
        {
            return ImageFormat::Ora;
        }
        if find_subslice(head, b"mergedimage.png").is_some() {
            return match ext {
                Some("ora") => ImageFormat::Ora,
                _ => ImageFormat::Kra,
            };
        }
        match ext {
            Some("kra") => return ImageFormat::Kra,
            Some("ora") => return ImageFormat::Ora,
            _ => {}
        }
    }

    // 27. Gzipped SVG (.svgz) — never steal `.tar.gz`/`.tgz` archives containing an SVG near byte 0!
    if head.len() >= 2
        && head[0] == 0x1F
        && head[1] == 0x8B
        && (ext == Some("svgz") || (ext != Some("tgz") && is_gzipped_svg(head)))
    {
        return ImageFormat::Svgz;
    }

    // 28. PFM (`PF` or `Pf` followed by whitespace)
    if head.len() >= 3
        && head[0] == b'P'
        && (head[1] == b'F' || head[1] == b'f')
        && head[2].is_ascii_whitespace()
    {
        return ImageFormat::Pfm;
    }

    // 29. PNM (`P1`..`P7` followed by whitespace)
    if head.len() >= 3
        && head[0] == b'P'
        && (b'1'..=b'7').contains(&head[1])
        && head[2].is_ascii_whitespace()
    {
        return ImageFormat::Pnm;
    }

    // 30. Text/XML/JSON formats: SVG, Android VectorDrawable XML, Piskel JSON
    if let Some(text_fmt) = detect_text_format(head) {
        return text_fmt;
    }

    // 31. PCX (128-byte header starting with 0x0A, valid version & encoding)
    if is_likely_pcx(head, ext) {
        return ImageFormat::Pcx;
    }

    // 32. TGA (header validation + optional footer check)
    if is_likely_tga(head, ext) {
        return ImageFormat::Tga;
    }

    // 33. Extension fallback for formats that couldn't be uniquely identified from header alone
    if let Some(e) = ext {
        return match e {
            "jpe" | "jfif" | "pjpeg" | "jps" | "mpo" => ImageFormat::Jpeg,
            "gif87" => ImageFormat::Gif,
            "bmp2" | "bmp3" => ImageFormat::Bmp,
            "ptif" | "tiff64" => ImageFormat::Tiff,
            "dng" => ImageFormat::Dng,
            "cr2" => ImageFormat::Cr2,
            "cr3" => ImageFormat::Cr3,
            "nef" => ImageFormat::Nef,
            "arw" => ImageFormat::Arw,
            "raf" => ImageFormat::Raf,
            "orf" => ImageFormat::Orf,
            "rw2" => ImageFormat::Rw2,
            "dcr" | "pef" | "srw" | "3fr" | "mrw" | "erf" | "kdc" | "mos" | "x3f" | "iiq" => {
                ImageFormat::Raw
            }
            "dib" => ImageFormat::Dib,
            "ase" | "aseprite" => ImageFormat::Aseprite,
            "ani" => ImageFormat::Ani,
            "vtf" => ImageFormat::Vtf,
            "avif" | "avci" => ImageFormat::Avif,
            "heic" | "heif" | "hif" => ImageFormat::Heic,
            "jxl" => ImageFormat::Jxl,
            "jp2" | "j2k" | "j2c" | "jpc" | "jpm" | "jpt" | "jpx" => ImageFormat::Jp2,
            "jng" => ImageFormat::Jng,
            "jb2" | "jbig2" => ImageFormat::Jbig2,
            "cin" => ImageFormat::Cin,
            "iff" | "ilbm" | "lbm" => ImageFormat::Ilbm,
            "pct" | "pict" => ImageFormat::Pict,
            "g3" | "group4" | "fax" => ImageFormat::Fax,
            "otb" => ImageFormat::Otb,
            "pdb" => ImageFormat::Pdb,
            "xwd" => ImageFormat::Xwd,
            "miff" => ImageFormat::Miff,
            "viff" => ImageFormat::Viff,
            "cut" => ImageFormat::Cut,
            "tim" => ImageFormat::Tim,
            "rla" => ImageFormat::Rla,
            "palm" => ImageFormat::Palm,
            "wmf" => ImageFormat::Wmf,
            "emf" => ImageFormat::Emf,
            "ras" | "sun" => ImageFormat::Ras,
            "sgi" | "bw" => ImageFormat::Sgi,
            "wbmp" => ImageFormat::Wbmp,
            "xbm" => ImageFormat::Xbm,
            "xpm" => ImageFormat::Xpm,
            "xcf" => ImageFormat::Xcf,
            "dcm" | "dicom" => ImageFormat::Dcm,
            "fits" | "fit" | "fts" => ImageFormat::Fits,
            "dpx" => ImageFormat::Dpx,
            "jxr" | "wdp" | "hdp" => ImageFormat::Jxr,
            "psb" => ImageFormat::Psb,
            "rpgmvp" | "png_" => ImageFormat::Rpgmvp,
            _ => ImageFormat::Unknown,
        };
    }

    ImageFormat::Unknown
}

fn has_png_actl_chunk(head: &[u8]) -> bool {
    // Walk PNG chunks within `head` until `IDAT` or end of buffer.
    let mut offset = 8usize;
    while offset + 8 <= head.len() {
        let len = u32::from_be_bytes([
            head[offset],
            head[offset + 1],
            head[offset + 2],
            head[offset + 3],
        ]) as usize;
        let chunk_type = &head[offset + 4..offset + 8];
        if chunk_type == b"acTL" {
            return true;
        }
        if chunk_type == b"IDAT" || chunk_type == b"IEND" {
            return false;
        }
        match offset.checked_add(12).and_then(|v| v.checked_add(len)) {
            Some(next) => offset = next,
            None => break,
        }
    }
    false
}

fn contains_brand(brands: &[u8], target: &[u8; 4]) -> bool {
    let mut i = 0;
    while i + 4 <= brands.len() {
        if &brands[i..i + 4] == target {
            return true;
        }
        i += 4;
    }
    false
}

fn has_tiff_tag_in_header(head: &[u8], tag_id: u16) -> bool {
    if head.len() < 8 {
        return false;
    }
    let little = head[0] == b'I';
    let read_u16 = |off: usize| -> Option<u16> {
        let b = head.get(off..off + 2)?;
        Some(if little {
            u16::from_le_bytes([b[0], b[1]])
        } else {
            u16::from_be_bytes([b[0], b[1]])
        })
    };
    let read_u32 = |off: usize| -> Option<u32> {
        let b = head.get(off..off + 4)?;
        Some(if little {
            u32::from_le_bytes([b[0], b[1], b[2], b[3]])
        } else {
            u32::from_be_bytes([b[0], b[1], b[2], b[3]])
        })
    };

    let Some(ifd0) = read_u32(4) else {
        return false;
    };
    let ifd0 = ifd0 as usize;
    let Some(count) = read_u16(ifd0) else {
        return false;
    };
    for i in 0..(count as usize).min(256) {
        let entry_off = ifd0 + 2 + i * 12;
        if let Some(tag) = read_u16(entry_off) {
            if tag == tag_id {
                return true;
            }
        } else {
            break;
        }
    }
    false
}

fn is_gzipped_svg(head: &[u8]) -> bool {
    let mut decoder = GzDecoder::new(head);
    let mut out = [0u8; 1024];
    let mut total = 0;
    while total < out.len() {
        match decoder.read(&mut out[total..]) {
            Ok(0) => break,
            Ok(n) => total += n,
            Err(_) => break,
        }
    }
    if total == 0 || is_valid_tar_header(&out[..total]) {
        return false;
    }
    if let Ok(text) = std::str::from_utf8(&out[..total]) {
        let lower = text.trim_start_matches(['\u{FEFF}', ' ', '\t', '\r', '\n']).to_ascii_lowercase();
        return lower.starts_with('<') && lower.contains("<svg");
    }
    false
}

fn detect_text_format(head: &[u8]) -> Option<ImageFormat> {
    // Strip UTF-8 BOM if present
    let slice = head.strip_prefix(&[0xEF, 0xBB, 0xBF]).unwrap_or(head);
    // Must be valid UTF-8 prefix (tolerate trailing partial multi-byte char)
    let text = match std::str::from_utf8(slice) {
        Ok(s) => s,
        Err(e) => std::str::from_utf8(&slice[..e.valid_up_to()]).ok()?,
    };
    let trimmed = text.trim_start();
    if trimmed.is_empty() {
        return None;
    }

    if trimmed.starts_with('{') {
        if trimmed.contains("\"piskel\"") && trimmed.contains("\"modelVersion\"") {
            return Some(ImageFormat::Piskel);
        }
        if trimmed.contains("\"piskel\"") && trimmed.contains("\"layers\"") {
            return Some(ImageFormat::Piskel);
        }
        return None;
    }

    if trimmed.starts_with('<') {
        let lower = trimmed.to_ascii_lowercase();
        if lower.contains("<svg") {
            return Some(ImageFormat::Svg);
        }
        if lower.contains("<vector")
            && (lower.contains("android:")
                || lower.contains("schemas.android.com")
                || lower.contains("viewportwidth"))
        {
            return Some(ImageFormat::VectorDrawable);
        }
    }

    if trimmed.starts_with("/*") && trimmed.contains("XPM") && trimmed.contains("static char") {
        return Some(ImageFormat::Xpm);
    }

    if trimmed.starts_with("#define ")
        && trimmed.contains("_width ")
        && trimmed.contains("_height ")
    {
        return Some(ImageFormat::Xbm);
    }

    None
}

fn is_likely_aseprite(head: &[u8]) -> bool {
    if head.len() < 128 {
        return false;
    }
    let file_size = u32::from_le_bytes([head[0], head[1], head[2], head[3]]);
    let magic = u16::from_le_bytes([head[4], head[5]]);
    let frames = u16::from_le_bytes([head[6], head[7]]);
    let width = u16::from_le_bytes([head[8], head[9]]);
    let height = u16::from_le_bytes([head[10], head[11]]);
    let color_depth = u16::from_le_bytes([head[12], head[13]]);
    magic == 0xA5E0
        && file_size >= 128
        && frames >= 1
        && width > 0
        && height > 0
        && matches!(color_depth, 8 | 16 | 32)
}

fn is_likely_dib(head: &[u8]) -> bool {
    if head.len() < 12 {
        return false;
    }
    let hdr_size = u32::from_le_bytes([head[0], head[1], head[2], head[3]]);
    if hdr_size == 12 {
        let width = u16::from_le_bytes([head[4], head[5]]);
        let height = u16::from_le_bytes([head[6], head[7]]);
        let planes = u16::from_le_bytes([head[8], head[9]]);
        let bpp = u16::from_le_bytes([head[10], head[11]]);
        return width > 0 && height > 0 && planes == 1 && matches!(bpp, 1 | 4 | 8 | 24);
    }
    if matches!(hdr_size, 40 | 52 | 56 | 108 | 124) && head.len() >= hdr_size as usize {
        let width = i32::from_le_bytes([head[4], head[5], head[6], head[7]]);
        let height = i32::from_le_bytes([head[8], head[9], head[10], head[11]]);
        let planes = u16::from_le_bytes([head[12], head[13]]);
        let bpp = u16::from_le_bytes([head[14], head[15]]);
        let compression = u32::from_le_bytes([head[16], head[17], head[18], head[19]]);
        return width > 0
            && width <= 65_535
            && height != 0
            && height.unsigned_abs() <= 65_535
            && planes == 1
            && matches!(bpp, 1 | 4 | 8 | 16 | 24 | 32)
            && matches!(compression, 0..=6);
    }
    false
}

fn is_likely_pcx(head: &[u8], ext: Option<&str>) -> bool {
    if head.len() < 128 {
        return false;
    }
    let manufacturer = head[0];
    let version = head[1];
    let encoding = head[2];
    let bpp = head[3];
    let xmin = u16::from_le_bytes([head[4], head[5]]);
    let ymin = u16::from_le_bytes([head[6], head[7]]);
    let xmax = u16::from_le_bytes([head[8], head[9]]);
    let ymax = u16::from_le_bytes([head[10], head[11]]);
    let reserved = head[64];
    let planes = head[65];

    let valid_hdr = manufacturer == 0x0A
        && matches!(version, 0 | 2 | 3 | 4 | 5)
        && encoding == 1
        && matches!(bpp, 1 | 2 | 4 | 8)
        && xmax >= xmin
        && ymax >= ymin
        && reserved == 0
        && matches!(planes, 1 | 3 | 4);

    if !valid_hdr {
        return false;
    }
    // Require either `.pcx` extension or non-zero dimensions with valid bytes_per_line
    let bpl = u16::from_le_bytes([head[66], head[67]]);
    let width = (xmax - xmin) as u32 + 1;
    let min_bpl = (width * (bpp as u32)).div_ceil(8);
    ext == Some("pcx") || (bpl > 0 && (bpl as u32) >= min_bpl)
}

fn is_likely_tga(head: &[u8], ext: Option<&str>) -> bool {
    if head.len() < 18 {
        return false;
    }
    let color_map_type = head[1];
    let image_type = head[2];
    let width = u16::from_le_bytes([head[12], head[13]]);
    let height = u16::from_le_bytes([head[14], head[15]]);
    let pixel_depth = head[16];

    let valid_cm = color_map_type <= 1;
    let valid_type = matches!(image_type, 1 | 2 | 3 | 9 | 10 | 11);
    let valid_depth = matches!(pixel_depth, 8 | 15 | 16 | 24 | 32);
    let valid_dims = width > 0 && height > 0;

    if !(valid_cm && valid_type && valid_depth && valid_dims) {
        return false;
    }

    // Strong footer check if entire small file fits in header buffer
    if head.len() >= 26 && &head[head.len() - 18..] == b"TRUEVISION-XFILE.\0" {
        return true;
    }

    // Otherwise check extension or strict zero colormap fields when color_map_type == 0
    if matches!(ext, Some("tga" | "icb" | "vda")) {
        return true;
    }
    color_map_type == 0
        && head[3..8] == [0, 0, 0, 0, 0]
        && matches!(image_type, 2 | 3 | 10 | 11)
        && matches!(pixel_depth, 24 | 32)
}

fn find_subslice(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    if needle.is_empty() || needle.len() > haystack.len() {
        return None;
    }
    haystack.windows(needle.len()).position(|w| w == needle)
}
