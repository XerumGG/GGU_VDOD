use std::ffi::{CStr, CString, OsStr};
use std::fs;
use std::hash::{Hash, Hasher};
use std::io::Read;
use std::os::raw::{c_char, c_uint, c_void};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use libloading::Library;

use crate::error::{Result, ViewerError};
use crate::model3d::gltf_loader::load_gltf_or_glb;
use crate::model3d::{Model3DLoadStage, Scene3D};
use crate::sniff::Model3DFormat;

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

/// Maximum disk cache budget for converted Layer B `.glb` intermediates (256 MiB).
pub const MAX_3D_CONVERT_CACHE_BYTES: u64 = 256 * 1024 * 1024;
const ASSIMP_TIMEOUT_SECS: u64 = 60;
const BLENDER_TIMEOUT_SECS: u64 = 90;

/// Assimp post-processing flags: `aiProcess_Triangulate (0x8) | aiProcess_GenSmoothNormals (0x40)`.
const AI_PROCESS_TRIANGULATE_AND_NORMALS: c_uint = 0x8 | 0x40;

#[repr(C)]
struct AiExportDataBlobHeader {
    size: usize,
    data: *const u8,
}

type AiImportFileFn = unsafe extern "C" fn(*const c_char, c_uint) -> *const c_void;
type AiImportFileFromMemoryFn =
    unsafe extern "C" fn(*const u8, c_uint, c_uint, *const c_char) -> *const c_void;
type AiExportSceneToBlobFn =
    unsafe extern "C" fn(*const c_void, *const c_char, c_uint) -> *const AiExportDataBlobHeader;
type AiReleaseExportBlobFn = unsafe extern "C" fn(*const AiExportDataBlobHeader);
type AiReleaseImportFn = unsafe extern "C" fn(*const c_void);
type AiGetErrorStringFn = unsafe extern "C" fn() -> *const c_char;

struct LoadedAssimp {
    path: PathBuf,
    // Keep Library alive for process lifetime so C++ static state & returned pointers stay valid.
    _lib: Library,
    import_file: AiImportFileFn,
    import_from_memory: Option<AiImportFileFromMemoryFn>,
    export_to_blob: AiExportSceneToBlobFn,
    release_blob: AiReleaseExportBlobFn,
    release_import: AiReleaseImportFn,
    get_error: Option<AiGetErrorStringFn>,
}

// SAFETY: All calls into `LoadedAssimp` are serialized behind `GLOBAL_ASSIMP`'s `Mutex`.
unsafe impl Send for LoadedAssimp {}

static GLOBAL_ASSIMP: OnceLock<Mutex<Option<LoadedAssimp>>> = OnceLock::new();

fn with_assimp_dll<T>(dll_path: &Path, f: impl FnOnce(&LoadedAssimp) -> Result<T>) -> Result<T> {
    let lock = GLOBAL_ASSIMP.get_or_init(|| Mutex::new(None));
    let mut guard = lock
        .lock()
        .map_err(|_| ViewerError::DecodeError("assimp mutex poisoned".into()))?;

    let needs_load = match guard.as_ref() {
        Some(loaded) => loaded.path != dll_path,
        None => true,
    };
    if needs_load {
        // SAFETY: Loading user/Layer-B installed official Assimp shared library and resolving
        // standard C ABI exports by exact symbol name & signature.
        let lib = unsafe {
            Library::new(dll_path).map_err(|e| {
                ViewerError::DecodeError(format!(
                    "failed to load assimp library '{}': {e}",
                    dll_path.display()
                ))
            })?
        };
        let import_file: AiImportFileFn = unsafe {
            *lib.get::<AiImportFileFn>(b"aiImportFile\0")
                .map_err(|e| ViewerError::DecodeError(format!("missing aiImportFile: {e}")))?
        };
        let import_from_memory: Option<AiImportFileFromMemoryFn> = unsafe {
            lib.get::<AiImportFileFromMemoryFn>(b"aiImportFileFromMemory\0")
                .ok()
                .map(|s| *s)
        };
        let export_to_blob: AiExportSceneToBlobFn = unsafe {
            *lib.get::<AiExportSceneToBlobFn>(b"aiExportSceneToBlob\0").map_err(|e| {
                ViewerError::DecodeError(format!("missing aiExportSceneToBlob: {e}"))
            })?
        };
        let release_blob: AiReleaseExportBlobFn = unsafe {
            *lib.get::<AiReleaseExportBlobFn>(b"aiReleaseExportBlob\0").map_err(|e| {
                ViewerError::DecodeError(format!("missing aiReleaseExportBlob: {e}"))
            })?
        };
        let release_import: AiReleaseImportFn = unsafe {
            *lib.get::<AiReleaseImportFn>(b"aiReleaseImport\0")
                .map_err(|e| ViewerError::DecodeError(format!("missing aiReleaseImport: {e}")))?
        };
        let get_error: Option<AiGetErrorStringFn> = unsafe {
            lib.get::<AiGetErrorStringFn>(b"aiGetErrorString\0")
                .ok()
                .map(|s| *s)
        };

        *guard = Some(LoadedAssimp {
            path: dll_path.to_path_buf(),
            _lib: lib,
            import_file,
            import_from_memory,
            export_to_blob,
            release_blob,
            release_import,
            get_error,
        });
    }

    let handle = guard
        .as_ref()
        .ok_or_else(|| ViewerError::NeedsOptionalBackend("assimp".into()))?;
    f(handle)
}

fn assimp_last_error(handle: &LoadedAssimp) -> String {
    let Some(get_err) = handle.get_error else {
        return "unknown assimp error".to_string();
    };
    unsafe {
        let ptr = get_err();
        if ptr.is_null() {
            "unknown assimp error".to_string()
        } else {
            CStr::from_ptr(ptr).to_string_lossy().into_owned()
        }
    }
}

fn is_assimp_dll_name(name: &str) -> bool {
    let lower = name.to_ascii_lowercase();
    (lower == "assimp.dll"
        || lower == "libassimp.so"
        || lower == "libassimp.dylib"
        || (lower.starts_with("assimp-") && lower.ends_with(".dll")))
        && !lower.ends_with(".pdb")
}

fn is_assimp_exe_name(name: &str) -> bool {
    let lower = name.to_ascii_lowercase();
    lower == "assimp.exe" || lower == "assimp"
}

fn is_library_path(path: &Path) -> bool {
    path.extension()
        .and_then(|s| s.to_str())
        .is_some_and(|ext| {
            ext.eq_ignore_ascii_case("dll")
                || ext.eq_ignore_ascii_case("so")
                || ext.eq_ignore_ascii_case("dylib")
        })
}

/// Auto-discover optional Layer B Assimp runtime (`assimp-vc145-mt.dll` / `assimp*.dll`, with
/// `assimp.exe` CLI fallback if explicitly present).
///
/// Priority:
/// 1. Explicit override (`--assimp-path`, file or directory with depth-3 scan).
/// 2. `%LOCALAPPDATA%\AMEBA_Studio\deps\assimp\` (`deps_state.json` active version + depth-3 scan).
/// 3. Executable directory + up to 4 ancestor directories.
/// 4. System `PATH`.
pub fn discover_assimp_path(explicit: Option<&Path>) -> Option<PathBuf> {
    let deps_dir = default_ameba_deps_dir();
    let exe_dir = std::env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(Path::to_path_buf));
    let path_env = std::env::var_os("PATH");
    discover_assimp_path_in(
        explicit,
        deps_dir.as_deref(),
        exe_dir.as_deref(),
        path_env.as_deref(),
    )
}

/// Testable implementation of [`discover_assimp_path`].
pub fn discover_assimp_path_in(
    explicit: Option<&Path>,
    deps_dir: Option<&Path>,
    exe_dir: Option<&Path>,
    path_env: Option<&OsStr>,
) -> Option<PathBuf> {
    if let Some(exp) = explicit {
        if exp.is_file() {
            return Some(exp.to_path_buf());
        }
        if exp.is_dir() {
            if let Some(found) = find_assimp_recursive(exp, 3) {
                return Some(found);
            }
        }
    }

    if let Some(deps) = deps_dir {
        if let Some(found) = find_assimp_in_deps_dir(deps) {
            return Some(found);
        }
    }

    if let Some(dir) = exe_dir {
        for ancestor in dir.ancestors().take(5) {
            if let Some(found) = candidate_assimp_in_dir(ancestor) {
                return Some(found);
            }
            let sub = ancestor.join("assimp");
            if sub.is_dir() {
                if let Some(found) = find_assimp_recursive(&sub, 3) {
                    return Some(found);
                }
            }
            let deps_sub = ancestor.join("deps");
            if deps_sub.is_dir() {
                if let Some(found) = find_assimp_in_deps_dir(&deps_sub) {
                    return Some(found);
                }
            }
        }
    }

    if let Some(paths) = path_env {
        for dir in std::env::split_paths(paths) {
            if let Some(found) = candidate_assimp_in_dir(&dir) {
                return Some(found);
            }
        }
    }

    None
}

/// Auto-discover optional Blender executable (`blender.exe` / `blender`).
///
/// Priority:
/// 1. Explicit override (`--blender-path`).
/// 2. Newest `C:\Program Files\Blender Foundation\Blender *\blender.exe` (Windows).
/// 3. System `PATH`.
pub fn discover_blender_path(explicit: Option<&Path>) -> Option<PathBuf> {
    let pf_root = Path::new(r"C:\Program Files\Blender Foundation");
    let path_env = std::env::var_os("PATH");
    discover_blender_path_in(explicit, Some(pf_root), path_env.as_deref())
}

/// Testable implementation of [`discover_blender_path`].
pub fn discover_blender_path_in(
    explicit: Option<&Path>,
    blender_foundation_dir: Option<&Path>,
    path_env: Option<&OsStr>,
) -> Option<PathBuf> {
    if let Some(exp) = explicit {
        if exp.is_file() {
            return Some(exp.to_path_buf());
        }
        if exp.is_dir() {
            if let Some(found) = candidate_binary_in_dir(exp, &["blender.exe", "blender"]) {
                return Some(found);
            }
        }
    }

    if let Some(root) = blender_foundation_dir {
        if root.is_dir() {
            let mut versions: Vec<(Vec<u32>, PathBuf)> = Vec::new();
            if let Ok(entries) = fs::read_dir(root) {
                for entry in entries.flatten() {
                    let p = entry.path();
                    if !p.is_dir() {
                        continue;
                    }
                    let exe = p.join("blender.exe");
                    if exe.is_file() {
                        let name = entry.file_name().to_string_lossy().into_owned();
                        versions.push((parse_version_tuple(&name), exe));
                    }
                }
            }
            versions.sort_by(|a, b| b.0.cmp(&a.0));
            if let Some((_, best)) = versions.into_iter().next() {
                return Some(best);
            }
        }
    }

    if let Some(paths) = path_env {
        for dir in std::env::split_paths(paths) {
            if let Some(found) = candidate_binary_in_dir(&dir, &["blender.exe", "blender"]) {
                return Some(found);
            }
        }
    }

    None
}

/// Convert a Layer B Assimp format (`.dae`, `.kmz`, `.3ds`, `.wrl`, `.x`, `.bvh`, `.lwo`,
/// `.md3`, `.md5mesh`, `.smd`, `.ase`, `.ac`, `.nff`) to cached `.glb` using in-process
/// `assimp-vc145-mt.dll` via `libloading` (or `assimp.exe` CLI if an `.exe` is explicitly passed),
/// and load it with [`load_gltf_or_glb`].
pub fn load_via_assimp(
    path: &Path,
    format: Model3DFormat,
    title: &str,
    explicit_assimp: Option<&Path>,
) -> Result<Scene3D> {
    let assimp_bin = discover_assimp_path(explicit_assimp)
        .ok_or_else(|| ViewerError::NeedsOptionalBackend("assimp".into()))?;
    let cache_dir = ensure_convert_cache_dir()?;
    let cached_glb = cache_key_glb_path(&cache_dir, path, "assimp")?;

    if !cached_glb.is_file() {
        let mut temp_extract: Option<PathBuf> = None;
        let input_path: PathBuf = if format == Model3DFormat::Kmz {
            let ext_dir = cache_dir.join(format!("kmz_{}_{}", std::process::id(), now_nanos()));
            let dae = extract_kmz_archive(path, &ext_dir)?;
            temp_extract = Some(ext_dir);
            dae
        } else {
            path.to_path_buf()
        };

        let tmp_glb =
            cache_dir.join(format!("assimp_{}_{}.tmp.glb", std::process::id(), now_nanos()));
        let conv_res = if is_library_path(&assimp_bin) {
            convert_via_assimp_dll(&assimp_bin, &input_path, format, &tmp_glb)
        } else {
            convert_via_assimp_cli(&assimp_bin, &input_path, &tmp_glb)
        };
        if let Some(d) = temp_extract {
            let _ = fs::remove_dir_all(&d);
        }
        match conv_res {
            Ok(()) if tmp_glb.is_file() => {
                let _ = fs::rename(&tmp_glb, &cached_glb);
            }
            Ok(()) => {
                let _ = fs::remove_file(&tmp_glb);
                return Err(ViewerError::DecodeError(format!(
                    "assimp produced no GLB output for {}",
                    path.display()
                )));
            }
            Err(e) => {
                let _ = fs::remove_file(&tmp_glb);
                return Err(e);
            }
        }
        evict_cache_over_budget(&cache_dir, MAX_3D_CONVERT_CACHE_BYTES);
    }

    let glb_bytes = fs::read(&cached_glb)?;
    let mut scene = load_gltf_or_glb(&glb_bytes, &cached_glb, format, title)?;
    scene.format = format;
    Ok(scene)
}

fn convert_via_assimp_dll(
    dll_path: &Path,
    input_path: &Path,
    format: Model3DFormat,
    out_glb: &Path,
) -> Result<()> {
    let glb_bytes: Vec<u8> = with_assimp_dll(dll_path, |handle| {
        let path_str = input_path.to_string_lossy();
        let path_c = CString::new(path_str.as_bytes()).ok();
        let mut scene: *const c_void = std::ptr::null();

        if let Some(c) = &path_c {
            // SAFETY: Valid NUL-terminated path passed to official Assimp `aiImportFile`.
            scene = unsafe { (handle.import_file)(c.as_ptr(), AI_PROCESS_TRIANGULATE_AND_NORMALS) };
        }
        // Fallback to in-memory import if path-based import failed (e.g., Unicode path on fopen).
        if scene.is_null() {
            if let Some(import_mem) = handle.import_from_memory {
                if let Ok(raw) = fs::read(input_path) {
                    let hint = input_path
                        .extension()
                        .and_then(|s| s.to_str())
                        .or_else(|| format.expected_extensions().first().copied())
                        .unwrap_or("dae");
                    if let Ok(hint_c) = CString::new(hint) {
                        if let Ok(len_u32) = c_uint::try_from(raw.len()) {
                            // SAFETY: `raw` lives across the synchronous call and `hint_c` is NUL-terminated.
                            scene = unsafe {
                                import_mem(
                                    raw.as_ptr(),
                                    len_u32,
                                    AI_PROCESS_TRIANGULATE_AND_NORMALS,
                                    hint_c.as_ptr(),
                                )
                            };
                        }
                    }
                }
            }
        }

        if scene.is_null() {
            return Err(ViewerError::DecodeError(format!(
                "assimp import failed for '{}': {}",
                input_path.display(),
                assimp_last_error(handle)
            )));
        }

        let fmt_c = CString::new("glb2").expect("static cstr");
        // SAFETY: `scene` is non-null and valid until `aiReleaseImport(scene)` below.
        let blob = unsafe { (handle.export_to_blob)(scene, fmt_c.as_ptr(), 0) };
        if blob.is_null() {
            let err = assimp_last_error(handle);
            unsafe { (handle.release_import)(scene) };
            return Err(ViewerError::DecodeError(format!(
                "assimp glb2 export failed for '{}': {err}",
                input_path.display()
            )));
        }

        let copied = unsafe {
            let hdr = &*blob;
            if hdr.data.is_null() || hdr.size == 0 {
                Vec::new()
            } else {
                std::slice::from_raw_parts(hdr.data, hdr.size).to_vec()
            }
        };
        // Release export blob and scene immediately while `_lib` stays alive inside `GLOBAL_ASSIMP`.
        unsafe {
            (handle.release_blob)(blob);
            (handle.release_import)(scene);
        }

        if copied.is_empty() {
            return Err(ViewerError::DecodeError(format!(
                "assimp exported empty GLB for '{}'",
                input_path.display()
            )));
        }
        Ok(copied)
    })?;

    fs::write(out_glb, glb_bytes)?;
    Ok(())
}

fn convert_via_assimp_cli(assimp_exe: &Path, input_path: &Path, out_glb: &Path) -> Result<()> {
    let mut cmd = Command::new(assimp_exe);
    cmd.arg("export")
        .arg(input_path)
        .arg(out_glb)
        .arg("-fglb2")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }

    match run_command_with_timeout(cmd, Duration::from_secs(ASSIMP_TIMEOUT_SECS))? {
        (true, _out, _err) => Ok(()),
        (false, _out, err) => Err(ViewerError::DecodeError(format!(
            "assimp CLI conversion failed for {}: {}",
            input_path.display(),
            err.trim()
        ))),
    }
}

/// Input importer mode for the headless Blender -> GLB conversion script.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum BlenderInputMode {
    Blend,
    Usd,
    Abc,
    Gltf,
}

const BLENDER_FALLBACK_NO_IMAGES_MARKER: &str = "GGU_BLENDER_FALLBACK_NO_IMAGES";

/// Build a resilient headless Blender Python script that sanitizes UDIM/packed images in memory
/// (never modifying or saving back to the original `.blend`), disables Draco re-compression, and
/// retries glTF export with `export_image_format='NONE', export_materials='PLACEHOLDER'` (then
/// `'NONE'`) if full texture/material export fails.
fn build_blender_export_script(
    mode: BlenderInputMode,
    input_path: &Path,
    out_glb: &Path,
    unpack_dir: &Path,
) -> String {
    let in_lit =
        serde_json::to_string(&input_path.to_string_lossy().into_owned()).unwrap_or_default();
    let out_lit =
        serde_json::to_string(&out_glb.to_string_lossy().into_owned()).unwrap_or_default();
    let unpack_lit =
        serde_json::to_string(&unpack_dir.to_string_lossy().into_owned()).unwrap_or_default();
    let import_block = match mode {
        BlenderInputMode::Blend => format!("bpy.ops.wm.open_mainfile(filepath={in_lit})"),
        BlenderInputMode::Usd => format!(
            "bpy.ops.wm.read_factory_settings(use_empty=True)\nbpy.ops.wm.usd_import(filepath={in_lit})"
        ),
        BlenderInputMode::Abc => format!(
            "bpy.ops.wm.read_factory_settings(use_empty=True)\nbpy.ops.wm.alembic_import(filepath={in_lit})"
        ),
        BlenderInputMode::Gltf => format!(
            "bpy.ops.wm.read_factory_settings(use_empty=True)\nbpy.ops.import_scene.gltf(filepath={in_lit})"
        ),
    };

    format!(
        r#"import os
import sys
import bpy

out_path = {out_lit}
unpack_dir = {unpack_lit}
{import_block}

def _unpack_tiled_image(img, idx):
    packed_files = list(getattr(img, "packed_files", None) or [])
    raw_fp = (getattr(img, "filepath", "") or "").replace("\\", "/")
    base_name = raw_fp.rsplit("/", 1)[-1] if raw_fp else ""
    if "<UDIM>" not in base_name:
        first_pf = (getattr(packed_files[0], "filepath", "") or "").replace("\\", "/") if packed_files else ""
        first_base = first_pf.rsplit("/", 1)[-1] if first_pf else ""
        ext = os.path.splitext(first_base)[1] or ".png"
        safe_stem = "".join(c if c.isalnum() or c in "-_." else "_" for c in getattr(img, "name", f"udim_{{idx}}"))
        base_name = f"{{safe_stem}}.<UDIM>{{ext}}"
    prefix, suffix = base_name.split("<UDIM>", 1)
    img_dir = os.path.join(unpack_dir, f"img_{{idx}}")
    os.makedirs(img_dir, exist_ok=True)
    wrote_any = False
    for pf in packed_files:
        tnum = getattr(pf, "tile_number", 0)
        pfile = getattr(pf, "packed_file", None)
        data = getattr(pfile, "data", None) if pfile is not None else None
        if tnum and data:
            dst = os.path.join(img_dir, f"{{prefix}}{{tnum}}{{suffix}}")
            with open(dst, "wb") as fh:
                fh.write(data)
            wrote_any = True
    try:
        img.unpack(method="REMOVE")
    except Exception:
        pass
    if wrote_any:
        target_pattern = os.path.join(img_dir, base_name)
        img.filepath = target_pattern
        img.filepath_raw = target_pattern
        try:
            img.reload()
        except Exception:
            pass
    else:
        img.filepath = ""
        img.filepath_raw = ""

def _sanitize_images():
    for idx, img in enumerate(list(bpy.data.images)):
        try:
            name = getattr(img, "name", "")
            if name in ("Render Result", "Viewer Node"):
                continue
            is_tiled = getattr(img, "source", "") == "TILED"
            packed_files = getattr(img, "packed_files", None)
            has_packed = bool(getattr(img, "packed_file", None)) or (
                packed_files is not None and len(packed_files) > 0
            )
            if is_tiled and has_packed:
                # Unpack packed UDIM tiles into our temp dir (never touching source .blend dir).
                try:
                    _unpack_tiled_image(img, idx)
                except Exception as exc:
                    print(f"GGU UDIM unpack warning for {{name}}: {{exc}}", file=sys.stderr)
                    try:
                        img.unpack(method="REMOVE")
                    except Exception:
                        pass
                    try:
                        img.filepath = ""
                        img.filepath_raw = ""
                    except Exception:
                        pass
            elif is_tiled:
                try:
                    fp = bpy.path.abspath(getattr(img, "filepath", ""))
                    if fp and not os.path.exists(fp):
                        img.filepath = ""
                        img.filepath_raw = ""
                except Exception:
                    pass
            elif has_packed:
                try:
                    if packed_files is not None:
                        _ = len(packed_files)
                except Exception:
                    try:
                        img.unpack(method="REMOVE")
                    except Exception:
                        pass
        except Exception as exc:
            print(f"GGU image sanitize warning: {{exc}}", file=sys.stderr)

_sanitize_images()

def _try_export(kwargs):
    try:
        if os.path.exists(out_path):
            try:
                os.remove(out_path)
            except OSError:
                pass
        res = bpy.ops.export_scene.gltf(**kwargs)
        return ("FINISHED" in res) and os.path.isfile(out_path) and os.path.getsize(out_path) > 0
    except Exception as exc:
        print(f"GGU glTF export attempt failed: {{exc}}", file=sys.stderr)
        return False

base_kwargs = dict(
    filepath=out_path,
    export_format="GLB",
    export_yup=True,
    export_draco_mesh_compression_enable=False,
)

if not _try_export(base_kwargs):
    print("{BLENDER_FALLBACK_NO_IMAGES_MARKER}", flush=True)
    fb_placeholder = dict(
        base_kwargs,
        export_image_format="NONE",
        export_materials="PLACEHOLDER",
    )
    if not _try_export(fb_placeholder):
        fb_none = dict(
            base_kwargs,
            export_image_format="NONE",
            export_materials="NONE",
        )
        if not _try_export(fb_none):
            sys.exit(2)
"#
    )
}

/// Run headless Blender with a temp `.py` script file to convert `input_path` to `out_glb`.
/// Returns `Ok(used_no_image_fallback)`.
fn run_blender_to_glb(
    blender_bin: &Path,
    cache_dir: &Path,
    input_path: &Path,
    mode: BlenderInputMode,
    out_glb: &Path,
) -> Result<bool> {
    let stamp = format!("{}_{}", std::process::id(), now_nanos());
    let script_path = cache_dir.join(format!("blender_script_{stamp}.py"));
    let unpack_dir = cache_dir.join(format!("blender_unpack_{stamp}"));
    let script_src = build_blender_export_script(mode, input_path, out_glb, &unpack_dir);
    fs::write(&script_path, script_src)?;

    let mut cmd = Command::new(blender_bin);
    cmd.arg("--background")
        .arg("--factory-startup")
        .arg("--python")
        .arg(&script_path)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }

    let run_res = run_command_with_timeout(cmd, Duration::from_secs(BLENDER_TIMEOUT_SECS));
    let _ = fs::remove_file(&script_path);
    let _ = fs::remove_dir_all(&unpack_dir);

    match run_res {
        Ok((true, out, _err)) if out_glb.is_file() => {
            Ok(out.contains(BLENDER_FALLBACK_NO_IMAGES_MARKER))
        }
        Ok((_, out, err)) => {
            let _ = fs::remove_file(out_glb);
            let detail = if err.trim().is_empty() {
                out.trim()
            } else {
                err.trim()
            };
            Err(ViewerError::DecodeError(format!(
                "blender conversion failed for {}: {}",
                input_path.display(),
                detail
            )))
        }
        Err(e) => {
            let _ = fs::remove_file(out_glb);
            Err(e)
        }
    }
}

/// Convert a Blender-bridged format (`.blend`, `.usd`, `.usda`, `.usdc`, `.usdz`, `.abc`) to
/// cached `.glb` via headless `blender.exe --background --factory-startup` and load it with
/// [`load_gltf_or_glb`].
pub fn load_via_blender(
    path: &Path,
    format: Model3DFormat,
    title: &str,
    explicit_blender: Option<&Path>,
) -> Result<Scene3D> {
    let blender_bin = discover_blender_path(explicit_blender)
        .ok_or_else(|| ViewerError::NeedsOptionalBackend("blender".into()))?;
    let cache_dir = ensure_convert_cache_dir()?;
    let cached_glb = cache_key_glb_path(&cache_dir, path, "blender")?;
    let mut used_no_image_fallback = false;

    if !cached_glb.is_file() {
        let mode = match format {
            Model3DFormat::Blend => BlenderInputMode::Blend,
            Model3DFormat::Usd
            | Model3DFormat::Usda
            | Model3DFormat::Usdc
            | Model3DFormat::Usdz => BlenderInputMode::Usd,
            Model3DFormat::Abc => BlenderInputMode::Abc,
            _ => {
                return Err(ViewerError::UnsupportedFormat(format!(
                    "format {format:?} does not use Blender bridge"
                )));
            }
        };

        let tmp_glb =
            cache_dir.join(format!("blender_{}_{}.tmp.glb", std::process::id(), now_nanos()));
        used_no_image_fallback =
            run_blender_to_glb(&blender_bin, &cache_dir, path, mode, &tmp_glb)?;
        if tmp_glb.is_file() {
            let _ = fs::rename(&tmp_glb, &cached_glb);
        } else {
            return Err(ViewerError::DecodeError(format!(
                "blender produced no GLB output for {}",
                path.display()
            )));
        }
        evict_cache_over_budget(&cache_dir, MAX_3D_CONVERT_CACHE_BYTES);
    }

    let glb_bytes = fs::read(&cached_glb)?;
    let mut scene = load_gltf_or_glb(&glb_bytes, &cached_glb, format, title)?;
    scene.format = format;
    if used_no_image_fallback {
        scene.warnings.push(
            "exported via Blender fallback without embedded images due to unsupported/UDIM textures"
                .to_string(),
        );
    }
    Ok(scene)
}

/// Decompress a `.glb`/`.gltf` file that failed native `gltf` parsing due to unsupported
/// extensions (such as `KHR_mesh_quantization`, `EXT_meshopt_compression`, or
/// `KHR_draco_mesh_compression`).
///
/// Fallback order (cached in `%TEMP%\ggu_viewer_3d_cache\` by `(path, size, mtime)`):
/// 1. Local Blender headless (decodes meshopt, quantization, and Draco natively).
/// 2. Assimp (`assimp-vc145-mt.dll` or CLI) conversion to standard `glb2`.
/// 3. Clear error preserving `orig_err` with installation hint if neither fallback succeeds.
pub fn load_gltf_via_fallback(
    path: &Path,
    format: Model3DFormat,
    title: &str,
    explicit_assimp: Option<&Path>,
    explicit_blender: Option<&Path>,
    orig_err: &ViewerError,
    on_stage: Option<&dyn Fn(Model3DLoadStage)>,
) -> Result<Scene3D> {
    let report = |stage: Model3DLoadStage| {
        if let Some(cb) = on_stage {
            cb(stage);
        }
    };

    let cache_dir = ensure_convert_cache_dir()?;
    let blender_cache = cache_key_glb_path(&cache_dir, path, "gltf_decomp_blender")?;
    let assimp_cache = cache_key_glb_path(&cache_dir, path, "gltf_decomp_assimp")?;
    let mut failures: Vec<String> = Vec::new();

    // 1. Check Blender decompression cache, then invoke Blender headless if available.
    if blender_cache.is_file() {
        report(Model3DLoadStage::DecompressingGltf);
        match fs::read(&blender_cache)
            .map_err(ViewerError::from)
            .and_then(|b| load_gltf_or_glb(&b, &blender_cache, format, title))
        {
            Ok(mut scene) => {
                scene.format = format;
                scene
                    .warnings
                    .push("glTF decompressed via cached Blender conversion".to_string());
                return Ok(scene);
            }
            Err(e) => {
                let _ = fs::remove_file(&blender_cache);
                failures.push(format!("cached Blender GLB invalid: {e}"));
            }
        }
    }

    if let Some(blender_bin) = discover_blender_path(explicit_blender) {
        report(Model3DLoadStage::DecompressingGltf);
        let tmp_glb = cache_dir.join(format!(
            "gltf_blender_{}_{}.tmp.glb",
            std::process::id(),
            now_nanos()
        ));
        match run_blender_to_glb(
            &blender_bin,
            &cache_dir,
            path,
            BlenderInputMode::Gltf,
            &tmp_glb,
        ) {
            Ok(used_no_image_fallback) => {
                let _ = fs::rename(&tmp_glb, &blender_cache);
                evict_cache_over_budget(&cache_dir, MAX_3D_CONVERT_CACHE_BYTES);
                match fs::read(&blender_cache)
                    .map_err(ViewerError::from)
                    .and_then(|b| load_gltf_or_glb(&b, &blender_cache, format, title))
                {
                    Ok(mut scene) => {
                        scene.format = format;
                        if used_no_image_fallback {
                            scene.warnings.push(
                                "glTF decompressed via Blender without embedded images"
                                    .to_string(),
                            );
                        } else {
                            scene
                                .warnings
                                .push("glTF decompressed via Blender headless".to_string());
                        }
                        return Ok(scene);
                    }
                    Err(e) => {
                        let _ = fs::remove_file(&blender_cache);
                        failures.push(format!("Blender output failed glTF parse: {e}"));
                    }
                }
            }
            Err(e) => {
                let _ = fs::remove_file(&tmp_glb);
                failures.push(format!("Blender failed: {e}"));
            }
        }
    } else {
        failures.push("Blender not found".to_string());
    }

    // 2. Check Assimp decompression cache, then invoke Assimp DLL/CLI if available.
    if assimp_cache.is_file() {
        report(Model3DLoadStage::ConvertingAssimp);
        match fs::read(&assimp_cache)
            .map_err(ViewerError::from)
            .and_then(|b| load_gltf_or_glb(&b, &assimp_cache, format, title))
        {
            Ok(mut scene) => {
                scene.format = format;
                scene
                    .warnings
                    .push("glTF decompressed via cached Assimp conversion".to_string());
                return Ok(scene);
            }
            Err(e) => {
                let _ = fs::remove_file(&assimp_cache);
                failures.push(format!("cached Assimp GLB invalid: {e}"));
            }
        }
    }

    if let Some(assimp_bin) = discover_assimp_path(explicit_assimp) {
        report(Model3DLoadStage::ConvertingAssimp);
        let tmp_glb = cache_dir.join(format!(
            "gltf_assimp_{}_{}.tmp.glb",
            std::process::id(),
            now_nanos()
        ));
        let conv_res = if is_library_path(&assimp_bin) {
            convert_via_assimp_dll(&assimp_bin, path, format, &tmp_glb)
        } else {
            convert_via_assimp_cli(&assimp_bin, path, &tmp_glb)
        };
        match conv_res {
            Ok(()) if tmp_glb.is_file() => {
                let _ = fs::rename(&tmp_glb, &assimp_cache);
                evict_cache_over_budget(&cache_dir, MAX_3D_CONVERT_CACHE_BYTES);
                match fs::read(&assimp_cache)
                    .map_err(ViewerError::from)
                    .and_then(|b| load_gltf_or_glb(&b, &assimp_cache, format, title))
                {
                    Ok(mut scene) => {
                        scene.format = format;
                        scene
                            .warnings
                            .push("glTF decompressed via Assimp".to_string());
                        return Ok(scene);
                    }
                    Err(e) => {
                        let _ = fs::remove_file(&assimp_cache);
                        failures.push(format!("Assimp output failed glTF parse: {e}"));
                    }
                }
            }
            Ok(()) => {
                let _ = fs::remove_file(&tmp_glb);
                failures.push("Assimp produced no GLB output".to_string());
            }
            Err(e) => {
                let _ = fs::remove_file(&tmp_glb);
                failures.push(format!("Assimp failed: {e}"));
            }
        }
    } else {
        failures.push("Assimp not found".to_string());
    }

    Err(ViewerError::DecodeError(format!(
        "{orig_err} (glTF decompression fallback failed: {}; install Blender or Assimp to decode KHR_mesh_quantization/EXT_meshopt_compression/KHR_draco_mesh_compression)",
        failures.join("; ")
    )))
}

fn extract_kmz_archive(kmz_path: &Path, dest_dir: &Path) -> Result<PathBuf> {
    let raw = fs::read(kmz_path)?;
    let mut archive = zip::ZipArchive::new(std::io::Cursor::new(&raw))
        .map_err(|e| ViewerError::DecodeError(format!("KMZ ZIP error: {e}")))?;
    fs::create_dir_all(dest_dir)?;
    let mut first_dae: Option<PathBuf> = None;

    for i in 0..archive.len() {
        let mut entry = archive
            .by_index(i)
            .map_err(|e| ViewerError::DecodeError(format!("KMZ entry error: {e}")))?;
        let Some(rel) = entry.enclosed_name() else {
            continue;
        };
        let target = dest_dir.join(&rel);
        if entry.is_dir() {
            let _ = fs::create_dir_all(&target);
            continue;
        }
        if let Some(parent) = target.parent() {
            let _ = fs::create_dir_all(parent);
        }
        let mut buf = Vec::new();
        entry
            .read_to_end(&mut buf)
            .map_err(|e| ViewerError::DecodeError(format!("KMZ read error: {e}")))?;
        fs::write(&target, buf)?;
        if first_dae.is_none()
            && target
                .extension()
                .and_then(|s| s.to_str())
                .is_some_and(|ext| ext.eq_ignore_ascii_case("dae"))
        {
            first_dae = Some(target);
        }
    }

    first_dae.ok_or_else(|| ViewerError::DecodeError("KMZ archive contains no .dae model".into()))
}

fn ensure_convert_cache_dir() -> Result<PathBuf> {
    let dir = std::env::temp_dir().join("ggu_viewer_3d_cache");
    fs::create_dir_all(&dir)?;
    Ok(dir)
}

fn cache_key_glb_path(cache_dir: &Path, path: &Path, tag: &str) -> Result<PathBuf> {
    let canon = fs::canonicalize(path).unwrap_or_else(|_| path.to_path_buf());
    let meta = fs::metadata(path)?;
    let mtime = meta
        .modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_secs())
        .unwrap_or(0);
    let mut hasher = std::collections::hash_map::DefaultHasher::new();
    tag.hash(&mut hasher);
    canon.to_string_lossy().hash(&mut hasher);
    meta.len().hash(&mut hasher);
    mtime.hash(&mut hasher);
    let key = hasher.finish();
    Ok(cache_dir.join(format!("{tag}_{key:016x}.glb")))
}

fn evict_cache_over_budget(cache_dir: &Path, budget: u64) {
    let Ok(entries) = fs::read_dir(cache_dir) else {
        return;
    };
    let mut files: Vec<(SystemTime, u64, PathBuf)> = Vec::new();
    let mut total = 0u64;
    for entry in entries.flatten() {
        let p = entry.path();
        if !p.is_file() || p.extension().and_then(|s| s.to_str()) != Some("glb") {
            continue;
        }
        if let Ok(meta) = entry.metadata() {
            let sz = meta.len();
            let mt = meta.modified().unwrap_or(UNIX_EPOCH);
            total = total.saturating_add(sz);
            files.push((mt, sz, p));
        }
    }
    if total <= budget {
        return;
    }
    files.sort_by_key(|(mt, _, _)| *mt);
    for (_, sz, p) in files {
        if total <= budget {
            break;
        }
        if fs::remove_file(&p).is_ok() {
            total = total.saturating_sub(sz);
        }
    }
}

fn run_command_with_timeout(mut cmd: Command, timeout: Duration) -> Result<(bool, String, String)> {
    let mut child = cmd
        .spawn()
        .map_err(|e| ViewerError::DecodeError(format!("failed to spawn backend: {e}")))?;
    let start = Instant::now();
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                let mut out_buf = Vec::new();
                let mut err_buf = Vec::new();
                if let Some(mut s) = child.stdout.take() {
                    let _ = s.read_to_end(&mut out_buf);
                }
                if let Some(mut s) = child.stderr.take() {
                    let _ = s.read_to_end(&mut err_buf);
                }
                return Ok((
                    status.success(),
                    String::from_utf8_lossy(&out_buf).into_owned(),
                    String::from_utf8_lossy(&err_buf).into_owned(),
                ));
            }
            Ok(None) => {
                if start.elapsed() >= timeout {
                    let _ = child.kill();
                    let _ = child.wait();
                    return Err(ViewerError::DecodeError(format!(
                        "backend timed out after {} ms",
                        timeout.as_millis()
                    )));
                }
                std::thread::sleep(Duration::from_millis(25));
            }
            Err(e) => {
                let _ = child.kill();
                return Err(ViewerError::DecodeError(format!(
                    "backend wait failed: {e}"
                )));
            }
        }
    }
}

fn find_assimp_in_deps_dir(deps_dir: &Path) -> Option<PathBuf> {
    let root = deps_dir.join("assimp");
    let state_path = deps_dir.join("deps_state.json");
    if let Ok(raw) = fs::read_to_string(&state_path) {
        if let Ok(val) = serde_json::from_str::<serde_json::Value>(&raw) {
            if let Some(ver) = val
                .get("deps")
                .and_then(|d| d.get("assimp"))
                .and_then(|m| m.get("active_version"))
                .and_then(serde_json::Value::as_str)
                .map(str::trim)
                .filter(|s| {
                    !s.is_empty() && !s.contains('/') && !s.contains('\\') && !s.contains("..")
                })
            {
                let vdir = root.join(ver);
                if vdir.is_dir() {
                    if let Some(found) = find_assimp_recursive(&vdir, 3) {
                        return Some(found);
                    }
                }
            }
        }
    }
    if root.is_dir() {
        return find_assimp_recursive(&root, 3);
    }
    None
}

fn candidate_assimp_in_dir(dir: &Path) -> Option<PathBuf> {
    let mut exe_fallback: Option<PathBuf> = None;
    for search_dir in [dir.to_path_buf(), dir.join("Release"), dir.join("bin")] {
        let Ok(entries) = fs::read_dir(&search_dir) else {
            continue;
        };
        let mut dll_hits: Vec<PathBuf> = Vec::new();
        for entry in entries.flatten() {
            let p = entry.path();
            if !p.is_file() {
                continue;
            }
            let name = entry.file_name().to_string_lossy().into_owned();
            if is_assimp_dll_name(&name) {
                dll_hits.push(p);
            } else if exe_fallback.is_none() && is_assimp_exe_name(&name) {
                exe_fallback = Some(p);
            }
        }
        dll_hits.sort();
        if let Some(best) = dll_hits.into_iter().next() {
            return Some(best);
        }
    }
    exe_fallback
}

fn find_assimp_recursive(dir: &Path, depth_left: usize) -> Option<PathBuf> {
    if let Some(hit) = candidate_assimp_in_dir(dir) {
        return Some(hit);
    }
    if depth_left == 0 {
        return None;
    }
    let mut subdirs: Vec<PathBuf> = fs::read_dir(dir)
        .ok()?
        .flatten()
        .map(|e| e.path())
        .filter(|p| p.is_dir())
        .collect();
    subdirs.sort_by(|a, b| b.file_name().cmp(&a.file_name()));
    for sub in subdirs {
        if let Some(hit) = find_assimp_recursive(&sub, depth_left - 1) {
            return Some(hit);
        }
    }
    None
}

fn candidate_binary_in_dir(dir: &Path, names: &[&str]) -> Option<PathBuf> {
    for &n in names {
        let p = dir.join(n);
        if p.is_file() {
            return Some(p);
        }
        let b = dir.join("bin").join(n);
        if b.is_file() {
            return Some(b);
        }
    }
    None
}

fn default_ameba_deps_dir() -> Option<PathBuf> {
    #[cfg(windows)]
    {
        std::env::var_os("LOCALAPPDATA")
            .map(|d| PathBuf::from(d).join("AMEBA_Studio").join("deps"))
            .or_else(|| {
                std::env::var_os("USERPROFILE").map(|h| {
                    PathBuf::from(h)
                        .join("AppData")
                        .join("Local")
                        .join("AMEBA_Studio")
                        .join("deps")
                })
            })
    }
    #[cfg(not(windows))]
    {
        std::env::var_os("HOME").map(|h| {
            PathBuf::from(h)
                .join(".local")
                .join("share")
                .join("AMEBA_Studio")
                .join("deps")
        })
    }
}

fn parse_version_tuple(name: &str) -> Vec<u32> {
    name.split(|c: char| !c.is_ascii_digit())
        .filter(|s| !s.is_empty())
        .filter_map(|s| s.parse::<u32>().ok())
        .collect()
}

fn now_nanos() -> u128 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0)
}
