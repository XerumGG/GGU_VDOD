use std::collections::{HashMap, HashSet, VecDeque};
use std::ffi::{c_char, c_double, c_float, c_int, c_uint, c_ulong, c_void, CString, OsStr};
use std::fs;
use std::hash::{Hash, Hasher};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{mpsc, Arc, Mutex, OnceLock, Weak};
use std::thread::{self, JoinHandle};

use libloading::Library;

use crate::cache::TabId;
use crate::document::{
    DocumentMetadata, DocumentProbeResult, OutlineItem, PageTextData, PageTextLine,
    RenderedDocPage, SearchHit, SearchMatchBox,
};
use crate::error::{Result, ViewerError};

/// Maximum PDF size loaded into RAM via `FPDF_LoadMemDocument` (256 MiB) for strict
/// Windows `WinError 32` zero-handle-lock safety. Larger PDFs fall back to `FPDF_LoadDocument`.
const MAX_MEM_PDF_BYTES: u64 = 256 * 1024 * 1024;
/// Maximum simultaneously open `FPDF_DOCUMENT` handles kept warm in [`PdfiumWorker`].
const MAX_OPEN_DOCS: usize = 8;

const FPDF_ERR_PASSWORD: c_ulong = 4;
const FPDF_BITMAP_BGRA: c_int = 4;
const FPDF_ANNOT: c_int = 0x01;
const FPDF_LCD_TEXT: c_int = 0x02;

type FpdfDocument = *mut c_void;
type FpdfPage = *mut c_void;
type FpdfBitmap = *mut c_void;
type FpdfBookmark = *mut c_void;
type FpdfDest = *mut c_void;
type FpdfTextPage = *mut c_void;
type FpdfSchHandle = *mut c_void;

#[repr(C)]
struct FpdfLibraryConfig {
    version: c_int,
    user_font_paths: *const *const c_char,
    isolate: *mut c_void,
    v8_embedder_slot: c_uint,
    platform: *mut c_void,
    renderer_type: c_int,
}

#[repr(C)]
#[derive(Default, Clone, Copy)]
struct FsSizeF {
    width: c_float,
    height: c_float,
}

type FnInitLibraryWithConfig = unsafe extern "C" fn(*const FpdfLibraryConfig);
type FnDestroyLibrary = unsafe extern "C" fn();
type FnLoadDocument = unsafe extern "C" fn(*const c_char, *const c_char) -> FpdfDocument;
type FnLoadMemDocument = unsafe extern "C" fn(*const c_void, c_int, *const c_char) -> FpdfDocument;
type FnCloseDocument = unsafe extern "C" fn(FpdfDocument);
type FnGetLastError = unsafe extern "C" fn() -> c_ulong;
type FnGetPageCount = unsafe extern "C" fn(FpdfDocument) -> c_int;
type FnGetPageSizeByIndexF = unsafe extern "C" fn(FpdfDocument, c_int, *mut FsSizeF) -> c_int;
type FnLoadPage = unsafe extern "C" fn(FpdfDocument, c_int) -> FpdfPage;
type FnClosePage = unsafe extern "C" fn(FpdfPage);
type FnBitmapCreateEx =
    unsafe extern "C" fn(c_int, c_int, c_int, *mut c_void, c_int) -> FpdfBitmap;
type FnBitmapFillRect =
    unsafe extern "C" fn(FpdfBitmap, c_int, c_int, c_int, c_int, c_ulong) -> c_int;
type FnRenderPageBitmap =
    unsafe extern "C" fn(FpdfBitmap, FpdfPage, c_int, c_int, c_int, c_int, c_int, c_int);
type FnBitmapDestroy = unsafe extern "C" fn(FpdfBitmap);
type FnGetMetaText =
    unsafe extern "C" fn(FpdfDocument, *const c_char, *mut c_void, c_ulong) -> c_ulong;
type FnGetSecurityHandlerRevision = unsafe extern "C" fn(FpdfDocument) -> c_int;
type FnBookmarkGetFirstChild = unsafe extern "C" fn(FpdfDocument, FpdfBookmark) -> FpdfBookmark;
type FnBookmarkGetNextSibling = unsafe extern "C" fn(FpdfDocument, FpdfBookmark) -> FpdfBookmark;
type FnBookmarkGetTitle = unsafe extern "C" fn(FpdfBookmark, *mut c_void, c_ulong) -> c_ulong;
type FnBookmarkGetDest = unsafe extern "C" fn(FpdfDocument, FpdfBookmark) -> FpdfDest;
type FnDestGetDestPageIndex = unsafe extern "C" fn(FpdfDocument, FpdfDest) -> c_int;
type FnTextLoadPage = unsafe extern "C" fn(FpdfPage) -> FpdfTextPage;
type FnTextClosePage = unsafe extern "C" fn(FpdfTextPage);
type FnTextCountChars = unsafe extern "C" fn(FpdfTextPage) -> c_int;
type FnTextGetText = unsafe extern "C" fn(FpdfTextPage, c_int, c_int, *mut u16) -> c_int;
type FnTextFindStart =
    unsafe extern "C" fn(FpdfTextPage, *const u16, c_ulong, c_int) -> FpdfSchHandle;
type FnTextFindNext = unsafe extern "C" fn(FpdfSchHandle) -> c_int;
type FnTextFindClose = unsafe extern "C" fn(FpdfSchHandle);
type FnTextGetSchResultIndex = unsafe extern "C" fn(FpdfSchHandle) -> c_int;
type FnTextGetSchCount = unsafe extern "C" fn(FpdfSchHandle) -> c_int;
type FnTextCountRects = unsafe extern "C" fn(FpdfTextPage, c_int, c_int) -> c_int;
type FnTextGetRect = unsafe extern "C" fn(
    FpdfTextPage,
    c_int,
    *mut c_double,
    *mut c_double,
    *mut c_double,
    *mut c_double,
) -> c_int;

struct PdfiumApi {
    init_with_config: FnInitLibraryWithConfig,
    destroy_library: FnDestroyLibrary,
    load_document: FnLoadDocument,
    load_mem_document: FnLoadMemDocument,
    close_document: FnCloseDocument,
    get_last_error: FnGetLastError,
    get_page_count: FnGetPageCount,
    get_page_size_by_index_f: FnGetPageSizeByIndexF,
    load_page: FnLoadPage,
    close_page: FnClosePage,
    bitmap_create_ex: FnBitmapCreateEx,
    bitmap_fill_rect: FnBitmapFillRect,
    render_page_bitmap: FnRenderPageBitmap,
    bitmap_destroy: FnBitmapDestroy,
    get_meta_text: FnGetMetaText,
    get_security_handler_revision: Option<FnGetSecurityHandlerRevision>,
    bookmark_get_first_child: FnBookmarkGetFirstChild,
    bookmark_get_next_sibling: FnBookmarkGetNextSibling,
    bookmark_get_title: FnBookmarkGetTitle,
    bookmark_get_dest: FnBookmarkGetDest,
    dest_get_dest_page_index: FnDestGetDestPageIndex,
    text_load_page: FnTextLoadPage,
    text_close_page: FnTextClosePage,
    text_count_chars: FnTextCountChars,
    text_get_text: FnTextGetText,
    text_find_start: FnTextFindStart,
    text_find_next: FnTextFindNext,
    text_find_close: FnTextFindClose,
    text_get_sch_result_index: FnTextGetSchResultIndex,
    text_get_sch_count: FnTextGetSchCount,
    text_count_rects: FnTextCountRects,
    text_get_rect: FnTextGetRect,
}

impl PdfiumApi {
    unsafe fn load(lib: &Library) -> Result<Self> {
        macro_rules! sym {
            ($name:literal, $ty:ty) => {{
                let s = lib.get::<$ty>($name).map_err(|e| {
                    ViewerError::DecodeError(format!(
                        "pdfium symbol {} missing: {e}",
                        String::from_utf8_lossy($name)
                    ))
                })?;
                *s
            }};
        }

        Ok(Self {
            init_with_config: sym!(b"FPDF_InitLibraryWithConfig\0", FnInitLibraryWithConfig),
            destroy_library: sym!(b"FPDF_DestroyLibrary\0", FnDestroyLibrary),
            load_document: sym!(b"FPDF_LoadDocument\0", FnLoadDocument),
            load_mem_document: sym!(b"FPDF_LoadMemDocument\0", FnLoadMemDocument),
            close_document: sym!(b"FPDF_CloseDocument\0", FnCloseDocument),
            get_last_error: sym!(b"FPDF_GetLastError\0", FnGetLastError),
            get_page_count: sym!(b"FPDF_GetPageCount\0", FnGetPageCount),
            get_page_size_by_index_f: sym!(
                b"FPDF_GetPageSizeByIndexF\0",
                FnGetPageSizeByIndexF
            ),
            load_page: sym!(b"FPDF_LoadPage\0", FnLoadPage),
            close_page: sym!(b"FPDF_ClosePage\0", FnClosePage),
            bitmap_create_ex: sym!(b"FPDFBitmap_CreateEx\0", FnBitmapCreateEx),
            bitmap_fill_rect: sym!(b"FPDFBitmap_FillRect\0", FnBitmapFillRect),
            render_page_bitmap: sym!(b"FPDF_RenderPageBitmap\0", FnRenderPageBitmap),
            bitmap_destroy: sym!(b"FPDFBitmap_Destroy\0", FnBitmapDestroy),
            get_meta_text: sym!(b"FPDF_GetMetaText\0", FnGetMetaText),
            get_security_handler_revision: lib
                .get::<FnGetSecurityHandlerRevision>(b"FPDF_GetSecurityHandlerRevision\0")
                .ok()
                .map(|s| *s),
            bookmark_get_first_child: sym!(
                b"FPDFBookmark_GetFirstChild\0",
                FnBookmarkGetFirstChild
            ),
            bookmark_get_next_sibling: sym!(
                b"FPDFBookmark_GetNextSibling\0",
                FnBookmarkGetNextSibling
            ),
            bookmark_get_title: sym!(b"FPDFBookmark_GetTitle\0", FnBookmarkGetTitle),
            bookmark_get_dest: sym!(b"FPDFBookmark_GetDest\0", FnBookmarkGetDest),
            dest_get_dest_page_index: sym!(
                b"FPDFDest_GetDestPageIndex\0",
                FnDestGetDestPageIndex
            ),
            text_load_page: sym!(b"FPDFText_LoadPage\0", FnTextLoadPage),
            text_close_page: sym!(b"FPDFText_ClosePage\0", FnTextClosePage),
            text_count_chars: sym!(b"FPDFText_CountChars\0", FnTextCountChars),
            text_get_text: sym!(b"FPDFText_GetText\0", FnTextGetText),
            text_find_start: sym!(b"FPDFText_FindStart\0", FnTextFindStart),
            text_find_next: sym!(b"FPDFText_FindNext\0", FnTextFindNext),
            text_find_close: sym!(b"FPDFText_FindClose\0", FnTextFindClose),
            text_get_sch_result_index: sym!(
                b"FPDFText_GetSchResultIndex\0",
                FnTextGetSchResultIndex
            ),
            text_get_sch_count: sym!(b"FPDFText_GetSchCount\0", FnTextGetSchCount),
            text_count_rects: sym!(b"FPDFText_CountRects\0", FnTextCountRects),
            text_get_rect: sym!(b"FPDFText_GetRect\0", FnTextGetRect),
        })
    }
}

/// Auto-discover optional Layer B PDFium (`pdfium.dll`) shared library.
///
/// Search priority:
/// 1. Explicit override (`--pdfium-path`, file or dir with recursive depth-3 search).
/// 2. `%LOCALAPPDATA%\AMEBA_Studio\deps\pdfium\` (`deps_state.json` `deps.pdfium.active_version`,
///    then scanning subdirectories newest-first recursively up to depth 3).
/// 3. Executable directory and up to 4 ancestor directories (`pdfium.dll`, `bin/pdfium.dll`,
///    `pdfium/` recursively up to depth 3, and `deps/pdfium/`).
/// 4. System `PATH`.
pub fn discover_pdfium_path(explicit: Option<&Path>) -> Option<PathBuf> {
    let deps_dir = default_ameba_deps_dir();
    let exe_dir = std::env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(Path::to_path_buf));
    let path_env = std::env::var_os("PATH");
    discover_pdfium_path_in(
        explicit,
        deps_dir.as_deref(),
        exe_dir.as_deref(),
        path_env.as_deref(),
    )
}

/// Testable implementation of [`discover_pdfium_path`].
pub fn discover_pdfium_path_in(
    explicit: Option<&Path>,
    deps_dir: Option<&Path>,
    exe_dir: Option<&Path>,
    path_env: Option<&OsStr>,
) -> Option<PathBuf> {
    // 1. Explicit override
    if let Some(exp) = explicit {
        if exp.is_file() {
            return Some(exp.to_path_buf());
        }
        if exp.is_dir() {
            if let Some(found) = find_pdfium_recursive(exp, 3) {
                return Some(found);
            }
        }
    }

    // 2. AMEBA Studio deps/pdfium/
    if let Some(deps) = deps_dir {
        if let Some(found) = find_pdfium_in_deps_dir(deps) {
            return Some(found);
        }
    }

    // 3. Executable directory + up to 4 ancestors
    if let Some(dir) = exe_dir {
        for ancestor in dir.ancestors().take(5) {
            if let Some(found) = candidate_pdfium_in_dir(ancestor) {
                return Some(found);
            }
            let pd_sub = ancestor.join("pdfium");
            if pd_sub.is_dir() {
                if let Some(found) = find_pdfium_recursive(&pd_sub, 3) {
                    return Some(found);
                }
            }
            let deps_sub = ancestor.join("deps");
            if deps_sub.is_dir() {
                if let Some(found) = find_pdfium_in_deps_dir(&deps_sub) {
                    return Some(found);
                }
            }
        }
    }

    // 4. System PATH
    if let Some(paths) = path_env {
        for dir in std::env::split_paths(paths) {
            if let Some(found) = candidate_pdfium_in_dir(&dir) {
                return Some(found);
            }
        }
    }

    None
}

fn default_ameba_deps_dir() -> Option<PathBuf> {
    #[cfg(windows)]
    {
        if let Some(local_app_data) = std::env::var_os("LOCALAPPDATA") {
            return Some(
                PathBuf::from(local_app_data)
                    .join("AMEBA_Studio")
                    .join("deps"),
            );
        }
        std::env::var_os("USERPROFILE").map(|home| {
            PathBuf::from(home)
                .join("AppData")
                .join("Local")
                .join("AMEBA_Studio")
                .join("deps")
        })
    }
    #[cfg(not(windows))]
    {
        std::env::var_os("HOME").map(|home| {
            PathBuf::from(home)
                .join(".local")
                .join("share")
                .join("AMEBA_Studio")
                .join("deps")
        })
    }
}

fn find_pdfium_in_deps_dir(deps_dir: &Path) -> Option<PathBuf> {
    let pd_root = deps_dir.join("pdfium");
    let state_path = deps_dir.join("deps_state.json");
    if let Ok(raw) = fs::read_to_string(&state_path) {
        if let Ok(val) = serde_json::from_str::<serde_json::Value>(&raw) {
            let active_ver = val
                .get("deps")
                .and_then(|d| d.get("pdfium"))
                .and_then(|p| p.get("active_version"))
                .and_then(serde_json::Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty());

            if let Some(ver) = active_ver {
                if !ver.contains('/') && !ver.contains('\\') && !ver.contains("..") {
                    let ver_dir = pd_root.join(ver);
                    if ver_dir.is_dir() {
                        if let Some(found) = find_pdfium_recursive(&ver_dir, 3) {
                            return Some(found);
                        }
                    }
                }
            }
        }
    }

    if pd_root.is_dir() {
        if let Some(found) = find_pdfium_recursive(&pd_root, 3) {
            return Some(found);
        }
    }

    None
}

fn find_pdfium_recursive(dir: &Path, max_depth: usize) -> Option<PathBuf> {
    if let Some(direct) = candidate_pdfium_in_dir(dir) {
        return Some(direct);
    }
    if max_depth == 0 {
        return None;
    }
    let entries = fs::read_dir(dir).ok()?;
    let mut subdirs: Vec<(Option<std::time::SystemTime>, String, PathBuf)> = entries
        .flatten()
        .filter_map(|e| {
            let path = e.path();
            if !path.is_dir() {
                return None;
            }
            let name = e.file_name().to_string_lossy().into_owned();
            let modified = e.metadata().ok().and_then(|m| m.modified().ok());
            Some((modified, name, path))
        })
        .collect();
    subdirs.sort_by(|a, b| b.0.cmp(&a.0).then_with(|| b.1.cmp(&a.1)));

    for (_, _, subdir) in subdirs {
        if let Some(found) = find_pdfium_recursive(&subdir, max_depth - 1) {
            return Some(found);
        }
    }
    None
}

fn candidate_pdfium_in_dir(dir: &Path) -> Option<PathBuf> {
    #[cfg(windows)]
    const REL_CANDIDATES: &[&str] = &["pdfium.dll", "bin/pdfium.dll"];
    #[cfg(not(windows))]
    const REL_CANDIDATES: &[&str] = &[
        "libpdfium.so",
        "lib/libpdfium.so",
        "libpdfium.dylib",
        "lib/libpdfium.dylib",
    ];
    for rel in REL_CANDIDATES {
        let candidate = dir.join(rel);
        if candidate.is_file() {
            return Some(candidate);
        }
    }
    None
}

#[derive(Clone, PartialEq, Eq, Hash)]
struct DocPoolKey {
    tab_id: TabId,
    path: PathBuf,
    password_hash: u64,
}

fn hash_password(pwd: Option<&str>) -> u64 {
    let mut h = std::collections::hash_map::DefaultHasher::new();
    pwd.hash(&mut h);
    h.finish()
}

struct OpenPdfDoc {
    doc: FpdfDocument,
    /// Owned PDF byte buffer backing `FPDF_LoadMemDocument`.
    /// MUST be dropped strictly AFTER `FPDF_CloseDocument(self.doc)`!
    _owned_bytes: Option<Box<[u8]>>,
}

struct PdfDocPool {
    entries: HashMap<DocPoolKey, OpenPdfDoc>,
    lru: VecDeque<DocPoolKey>,
}

impl PdfDocPool {
    fn new() -> Self {
        Self {
            entries: HashMap::new(),
            lru: VecDeque::new(),
        }
    }

    fn get_or_open(
        &mut self,
        api: &PdfiumApi,
        tab_id: TabId,
        path: &Path,
        password: Option<&str>,
    ) -> Result<FpdfDocument> {
        let key = DocPoolKey {
            tab_id,
            path: path.to_path_buf(),
            password_hash: hash_password(password),
        };
        if let Some(entry) = self.entries.get(&key) {
            let doc = entry.doc;
            self.touch(&key);
            return Ok(doc);
        }

        // Evict any prior open doc for the same tab_id (e.g. password changed or file reloaded)
        self.close_tab(api, tab_id);

        // Enforce pool cap
        while self.entries.len() >= MAX_OPEN_DOCS {
            let Some(victim_key) = self.lru.pop_front() else {
                break;
            };
            if let Some(victim) = self.entries.remove(&victim_key) {
                close_open_doc(api, victim);
            }
        }

        let pwd_cstr = match password {
            Some(p) => Some(
                CString::new(p)
                    .map_err(|_| ViewerError::DecodeError("password contains NUL byte".into()))?,
            ),
            None => None,
        };
        let pwd_ptr = pwd_cstr
            .as_ref()
            .map(|c| c.as_ptr())
            .unwrap_or(std::ptr::null());

        let file_len = fs::metadata(path)?.len();
        let (doc, owned_bytes) = if file_len <= MAX_MEM_PDF_BYTES {
            // WinError 32 safe: read into memory and close Windows file handle immediately!
            let bytes = fs::read(path)?.into_boxed_slice();
            let doc = unsafe {
                (api.load_mem_document)(
                    bytes.as_ptr() as *const c_void,
                    bytes.len() as c_int,
                    pwd_ptr,
                )
            };
            (doc, Some(bytes))
        } else {
            let path_str = path.to_string_lossy();
            let c_path = CString::new(path_str.as_ref())
                .map_err(|_| ViewerError::DecodeError("PDF path contains NUL byte".into()))?;
            let doc = unsafe { (api.load_document)(c_path.as_ptr(), pwd_ptr) };
            (doc, None)
        };

        if doc.is_null() {
            let err_code = unsafe { (api.get_last_error)() };
            drop(owned_bytes);
            if err_code == FPDF_ERR_PASSWORD {
                return Err(ViewerError::PasswordRequired);
            }
            return Err(ViewerError::DecodeError(format!(
                "PDFium failed to open PDF (error code {err_code})"
            )));
        }

        self.entries.insert(
            key.clone(),
            OpenPdfDoc {
                doc,
                _owned_bytes: owned_bytes,
            },
        );
        self.lru.push_back(key);
        Ok(doc)
    }

    fn close_tab(&mut self, api: &PdfiumApi, tab_id: TabId) {
        let doomed: Vec<DocPoolKey> = self
            .entries
            .keys()
            .filter(|k| k.tab_id == tab_id)
            .cloned()
            .collect();
        for key in doomed {
            if let Some(entry) = self.entries.remove(&key) {
                close_open_doc(api, entry);
            }
            if let Some(pos) = self.lru.iter().position(|k| k == &key) {
                self.lru.remove(pos);
            }
        }
    }

    fn close_all(&mut self, api: &PdfiumApi) {
        self.lru.clear();
        for (_, entry) in self.entries.drain() {
            close_open_doc(api, entry);
        }
    }

    fn touch(&mut self, key: &DocPoolKey) {
        if let Some(pos) = self.lru.iter().position(|k| k == key) {
            self.lru.remove(pos);
        }
        self.lru.push_back(key.clone());
    }
}

fn close_open_doc(api: &PdfiumApi, entry: OpenPdfDoc) {
    unsafe {
        (api.close_document)(entry.doc);
    }
    drop(entry._owned_bytes);
}

enum WorkerCmd {
    Probe {
        tab_id: TabId,
        path: PathBuf,
        password: Option<String>,
        reply: mpsc::Sender<Result<DocumentProbeResult>>,
    },
    RenderPage {
        tab_id: TabId,
        path: PathBuf,
        page_index: usize,
        dpi: u16,
        invert: bool,
        rotation_deg: u16,
        password: Option<String>,
        reply: mpsc::Sender<Result<RenderedDocPage>>,
    },
    ExtractText {
        tab_id: TabId,
        path: PathBuf,
        page_index: usize,
        password: Option<String>,
        reply: mpsc::Sender<Result<PageTextData>>,
    },
    Search {
        tab_id: TabId,
        path: PathBuf,
        query: String,
        password: Option<String>,
        cancel: std::sync::Arc<AtomicBool>,
        reply: mpsc::Sender<Result<Vec<SearchHit>>>,
    },
    CloseTab(TabId),
    Shutdown,
}

struct PdfiumWorkerInner {
    dll_path: PathBuf,
    tx: mpsc::Sender<WorkerCmd>,
    join: Option<JoinHandle<()>>,
}

impl Drop for PdfiumWorkerInner {
    fn drop(&mut self) {
        let _ = self.tx.send(WorkerCmd::Shutdown);
        if let Some(handle) = self.join.take() {
            let _ = handle.join();
        }
    }
}

static GLOBAL_PDFIUM: OnceLock<Mutex<Option<Weak<PdfiumWorkerInner>>>> = OnceLock::new();

/// Thread-safe handle to the process-global dedicated background worker owning a dynamically
/// loaded `pdfium.dll` `Library`, `FPDF_InitLibraryWithConfig`, and an LRU pool of open
/// `FPDF_DOCUMENT` handles.
///
/// PDFium maintains process-global library state (`FPDF_InitLibraryWithConfig` /
/// `FPDF_DestroyLibrary`), so multiple `PdfiumWorker` instances safely share one serialized
/// background worker thread. Dropping the last `PdfiumWorker` handle shuts down the worker
/// thread cleanly, closes all open documents, calls `FPDF_DestroyLibrary`, and unloads `Library`
/// last.
#[derive(Clone)]
pub struct PdfiumWorker {
    inner: Arc<PdfiumWorkerInner>,
}

impl PdfiumWorker {
    /// Load `pdfium.dll` from `dll_path` (or attach to the already-running process-global
    /// PDFium worker thread).
    pub fn new(dll_path: &Path) -> Result<Self> {
        if !dll_path.is_file() {
            return Err(ViewerError::NeedsOptionalBackend("pdfium".to_string()));
        }
        let slot = GLOBAL_PDFIUM.get_or_init(|| Mutex::new(None));
        let mut guard = slot
            .lock()
            .map_err(|_| ViewerError::DecodeError("pdfium singleton lock poisoned".into()))?;
        if let Some(existing) = guard.as_ref().and_then(Weak::upgrade) {
            return Ok(Self { inner: existing });
        }

        let path_owned = dll_path.to_path_buf();
        let (tx, rx) = mpsc::channel::<WorkerCmd>();
        let (init_tx, init_rx) = mpsc::channel::<Result<()>>();

        let thread_path = path_owned.clone();
        let join = thread::Builder::new()
            .name("ggu-pdfium-worker".to_string())
            .spawn(move || {
                let lib = match unsafe { Library::new(&thread_path) } {
                    Ok(l) => l,
                    Err(e) => {
                        let _ = init_tx.send(Err(ViewerError::DecodeError(format!(
                            "failed to load pdfium library {}: {e}",
                            thread_path.display()
                        ))));
                        return;
                    }
                };
                let api = match unsafe { PdfiumApi::load(&lib) } {
                    Ok(a) => a,
                    Err(e) => {
                        let _ = init_tx.send(Err(e));
                        return;
                    }
                };

                let cfg = FpdfLibraryConfig {
                    version: 2,
                    user_font_paths: std::ptr::null(),
                    isolate: std::ptr::null_mut(),
                    v8_embedder_slot: 0,
                    platform: std::ptr::null_mut(),
                    renderer_type: 0,
                };
                unsafe {
                    (api.init_with_config)(&cfg);
                }
                let _ = init_tx.send(Ok(()));

                let mut pool = PdfDocPool::new();
                while let Ok(cmd) = rx.recv() {
                    match cmd {
                        WorkerCmd::Probe {
                            tab_id,
                            path,
                            password,
                            reply,
                        } => {
                            let res =
                                worker_probe(&api, &mut pool, tab_id, &path, password.as_deref());
                            let _ = reply.send(res);
                        }
                        WorkerCmd::RenderPage {
                            tab_id,
                            path,
                            page_index,
                            dpi,
                            invert,
                            rotation_deg,
                            password,
                            reply,
                        } => {
                            let res = worker_render_page(
                                &api,
                                &mut pool,
                                tab_id,
                                &path,
                                page_index,
                                dpi,
                                invert,
                                rotation_deg,
                                password.as_deref(),
                            );
                            let _ = reply.send(res);
                        }
                        WorkerCmd::ExtractText {
                            tab_id,
                            path,
                            page_index,
                            password,
                            reply,
                        } => {
                            let res = worker_extract_text(
                                &api,
                                &mut pool,
                                tab_id,
                                &path,
                                page_index,
                                password.as_deref(),
                            );
                            let _ = reply.send(res);
                        }
                        WorkerCmd::Search {
                            tab_id,
                            path,
                            query,
                            password,
                            cancel,
                            reply,
                        } => {
                            let res = worker_search(
                                &api,
                                &mut pool,
                                tab_id,
                                &path,
                                &query,
                                password.as_deref(),
                                &cancel,
                            );
                            let _ = reply.send(res);
                        }
                        WorkerCmd::CloseTab(tab_id) => {
                            pool.close_tab(&api, tab_id);
                        }
                        WorkerCmd::Shutdown => break,
                    }
                }

                // Strictly close every document -> destroy PDFium library -> drop Library last!
                pool.close_all(&api);
                unsafe {
                    (api.destroy_library)();
                }
                drop(lib);
            })
            .map_err(|e| ViewerError::DecodeError(format!("failed to spawn pdfium thread: {e}")))?;

        match init_rx.recv() {
            Ok(Ok(())) => {
                let inner = Arc::new(PdfiumWorkerInner {
                    dll_path: path_owned,
                    tx,
                    join: Some(join),
                });
                *guard = Some(Arc::downgrade(&inner));
                Ok(Self { inner })
            }
            Ok(Err(e)) => {
                let _ = join.join();
                Err(e)
            }
            Err(_) => {
                let _ = join.join();
                Err(ViewerError::DecodeError(
                    "pdfium worker exited during initialization".into(),
                ))
            }
        }
    }

    pub fn dll_path(&self) -> &Path {
        &self.inner.dll_path
    }

    pub fn probe(
        &self,
        tab_id: TabId,
        path: &Path,
        password: Option<&str>,
    ) -> Result<DocumentProbeResult> {
        let (reply, rx) = mpsc::channel();
        self.inner
            .tx
            .send(WorkerCmd::Probe {
                tab_id,
                path: path.to_path_buf(),
                password: password.map(ToString::to_string),
                reply,
            })
            .map_err(|_| ViewerError::DecodeError("pdfium worker unavailable".into()))?;
        rx.recv()
            .map_err(|_| ViewerError::DecodeError("pdfium worker dropped probe reply".into()))?
    }

    #[allow(clippy::too_many_arguments)]
    pub fn render_page(
        &self,
        tab_id: TabId,
        path: &Path,
        page_index_0based: usize,
        dpi: u16,
        invert: bool,
        rotation_deg: u16,
        password: Option<&str>,
    ) -> Result<RenderedDocPage> {
        let (reply, rx) = mpsc::channel();
        self.inner
            .tx
            .send(WorkerCmd::RenderPage {
                tab_id,
                path: path.to_path_buf(),
                page_index: page_index_0based,
                dpi,
                invert,
                rotation_deg,
                password: password.map(ToString::to_string),
                reply,
            })
            .map_err(|_| ViewerError::DecodeError("pdfium worker unavailable".into()))?;
        rx.recv()
            .map_err(|_| ViewerError::DecodeError("pdfium worker dropped render reply".into()))?
    }

    pub fn extract_text(
        &self,
        tab_id: TabId,
        path: &Path,
        page_index_0based: usize,
        password: Option<&str>,
    ) -> Result<PageTextData> {
        let (reply, rx) = mpsc::channel();
        self.inner
            .tx
            .send(WorkerCmd::ExtractText {
                tab_id,
                path: path.to_path_buf(),
                page_index: page_index_0based,
                password: password.map(ToString::to_string),
                reply,
            })
            .map_err(|_| ViewerError::DecodeError("pdfium worker unavailable".into()))?;
        rx.recv()
            .map_err(|_| ViewerError::DecodeError("pdfium worker dropped text reply".into()))?
    }

    pub fn search(
        &self,
        tab_id: TabId,
        path: &Path,
        query: &str,
        password: Option<&str>,
        cancel: std::sync::Arc<AtomicBool>,
    ) -> Result<Vec<SearchHit>> {
        let (reply, rx) = mpsc::channel();
        self.inner
            .tx
            .send(WorkerCmd::Search {
                tab_id,
                path: path.to_path_buf(),
                query: query.to_string(),
                password: password.map(ToString::to_string),
                cancel,
                reply,
            })
            .map_err(|_| ViewerError::DecodeError("pdfium worker unavailable".into()))?;
        rx.recv()
            .map_err(|_| ViewerError::DecodeError("pdfium worker dropped search reply".into()))?
    }

    /// Immediately evict & close any open `FPDF_DOCUMENT` handle owned by `tab_id`.
    pub fn close_tab(&self, tab_id: TabId) {
        let _ = self.inner.tx.send(WorkerCmd::CloseTab(tab_id));
    }
}

fn read_meta_text(api: &PdfiumApi, doc: FpdfDocument, tag: &[u8]) -> Option<String> {
    let tag_ptr = tag.as_ptr() as *const c_char;
    let needed_bytes = unsafe { (api.get_meta_text)(doc, tag_ptr, std::ptr::null_mut(), 0) };
    if needed_bytes <= 2 {
        return None;
    }
    let units = (needed_bytes as usize).div_ceil(2);
    let mut buf = vec![0u16; units];
    let written = unsafe {
        (api.get_meta_text)(
            doc,
            tag_ptr,
            buf.as_mut_ptr() as *mut c_void,
            (buf.len() * 2) as c_ulong,
        )
    };
    if written <= 2 {
        return None;
    }
    let valid_units = ((written as usize) / 2).min(buf.len());
    let trimmed_units = if valid_units > 0 && buf[valid_units - 1] == 0 {
        &buf[..valid_units - 1]
    } else {
        &buf[..valid_units]
    };
    let s = String::from_utf16_lossy(trimmed_units).trim().to_string();
    if s.is_empty() {
        None
    } else {
        Some(s)
    }
}

fn read_bookmark_title(api: &PdfiumApi, bm: FpdfBookmark) -> String {
    let needed_bytes = unsafe { (api.bookmark_get_title)(bm, std::ptr::null_mut(), 0) };
    if needed_bytes <= 2 {
        return String::new();
    }
    let units = (needed_bytes as usize).div_ceil(2);
    let mut buf = vec![0u16; units];
    let written = unsafe {
        (api.bookmark_get_title)(
            bm,
            buf.as_mut_ptr() as *mut c_void,
            (buf.len() * 2) as c_ulong,
        )
    };
    if written <= 2 {
        return String::new();
    }
    let valid_units = ((written as usize) / 2).min(buf.len());
    let trimmed_units = if valid_units > 0 && buf[valid_units - 1] == 0 {
        &buf[..valid_units - 1]
    } else {
        &buf[..valid_units]
    };
    String::from_utf16_lossy(trimmed_units).trim().to_string()
}

fn walk_bookmarks(
    api: &PdfiumApi,
    doc: FpdfDocument,
    parent: FpdfBookmark,
    level: u8,
    visited: &mut HashSet<usize>,
) -> Vec<OutlineItem> {
    if level >= 16 {
        return Vec::new();
    }
    let mut items = Vec::new();
    let mut cur = unsafe { (api.bookmark_get_first_child)(doc, parent) };
    let mut guard = 0usize;
    while !cur.is_null() && guard < 4096 {
        guard += 1;
        let ptr_id = cur as usize;
        if !visited.insert(ptr_id) {
            break;
        }
        let title = read_bookmark_title(api, cur);
        let dest = unsafe { (api.bookmark_get_dest)(doc, cur) };
        let page_idx = if dest.is_null() {
            0
        } else {
            let idx = unsafe { (api.dest_get_dest_page_index)(doc, dest) };
            idx.max(0) as usize
        };
        let children = walk_bookmarks(api, doc, cur, level + 1, visited);
        items.push(OutlineItem {
            title,
            page_index: page_idx,
            level,
            children,
        });
        cur = unsafe { (api.bookmark_get_next_sibling)(doc, cur) };
    }
    items
}

fn worker_probe(
    api: &PdfiumApi,
    pool: &mut PdfDocPool,
    tab_id: TabId,
    path: &Path,
    password: Option<&str>,
) -> Result<DocumentProbeResult> {
    let doc = pool.get_or_open(api, tab_id, path, password)?;
    let page_count = unsafe { (api.get_page_count)(doc) }.max(0) as usize;
    let mut page_sizes_pt = Vec::with_capacity(page_count);
    for idx in 0..page_count {
        let mut sz = FsSizeF::default();
        let ok = unsafe { (api.get_page_size_by_index_f)(doc, idx as c_int, &mut sz) };
        if ok != 0 && sz.width > 0.0 && sz.height > 0.0 {
            page_sizes_pt.push((sz.width, sz.height));
        } else {
            page_sizes_pt.push((612.0, 792.0));
        }
    }

    let encrypted = password.is_some()
        || api
            .get_security_handler_revision
            .map(|f| unsafe { f(doc) } >= 0)
            .unwrap_or(false);

    let metadata = DocumentMetadata {
        title: read_meta_text(api, doc, b"Title\0"),
        author: read_meta_text(api, doc, b"Author\0"),
        subject: read_meta_text(api, doc, b"Subject\0"),
        creator: read_meta_text(api, doc, b"Creator\0"),
        producer: read_meta_text(api, doc, b"Producer\0"),
        format_version: Some("PDF (PDFium)".to_string()),
        encrypted,
        page_count,
    };

    let mut visited = HashSet::new();
    let outline = walk_bookmarks(api, doc, std::ptr::null_mut(), 0, &mut visited);

    Ok(DocumentProbeResult {
        page_count,
        page_sizes_pt,
        metadata,
        outline,
        office_doc: None,
    })
}

#[allow(clippy::too_many_arguments)]
fn worker_render_page(
    api: &PdfiumApi,
    pool: &mut PdfDocPool,
    tab_id: TabId,
    path: &Path,
    page_index: usize,
    dpi: u16,
    invert: bool,
    rotation_deg: u16,
    password: Option<&str>,
) -> Result<RenderedDocPage> {
    let doc = pool.get_or_open(api, tab_id, path, password)?;
    let page_count = unsafe { (api.get_page_count)(doc) }.max(0) as usize;
    if page_index >= page_count {
        return Err(ViewerError::InvalidPage(page_index));
    }

    let mut sz = FsSizeF {
        width: 612.0,
        height: 792.0,
    };
    let ok = unsafe { (api.get_page_size_by_index_f)(doc, page_index as c_int, &mut sz) };
    let (pt_w, pt_h) = if ok != 0 && sz.width > 0.0 && sz.height > 0.0 {
        (sz.width, sz.height)
    } else {
        (612.0, 792.0)
    };

    let scale = (dpi.clamp(18, 600) as f32) / 72.0;
    let rot_quadrants = ((rotation_deg / 90) % 4) as c_int;
    let (raw_w, raw_h) = if rot_quadrants == 1 || rot_quadrants == 3 {
        ((pt_h * scale).round(), (pt_w * scale).round())
    } else {
        ((pt_w * scale).round(), (pt_h * scale).round())
    };
    let w = (raw_w as u32).clamp(1, 12_000);
    let h = (raw_h as u32).clamp(1, 12_000);

    let page = unsafe { (api.load_page)(doc, page_index as c_int) };
    if page.is_null() {
        return Err(ViewerError::DecodeError(format!(
            "PDFium failed to load page {page_index}"
        )));
    }

    let stride = (w as usize) * 4;
    let mut buf = vec![0u8; stride * (h as usize)];
    let bitmap = unsafe {
        (api.bitmap_create_ex)(
            w as c_int,
            h as c_int,
            FPDF_BITMAP_BGRA,
            buf.as_mut_ptr() as *mut c_void,
            stride as c_int,
        )
    };
    if bitmap.is_null() {
        unsafe {
            (api.close_page)(page);
        }
        return Err(ViewerError::DecodeError(
            "PDFium FPDFBitmap_CreateEx returned null".into(),
        ));
    }

    unsafe {
        (api.bitmap_fill_rect)(bitmap, 0, 0, w as c_int, h as c_int, 0xFFFF_FFFF);
        (api.render_page_bitmap)(
            bitmap,
            page,
            0,
            0,
            w as c_int,
            h as c_int,
            rot_quadrants,
            FPDF_ANNOT | FPDF_LCD_TEXT,
        );
        (api.bitmap_destroy)(bitmap);
        (api.close_page)(page);
    }

    // Swizzle BGRA -> RGBA in-place (+ optional dark-mode RGB inversion, keeping alpha opaque 255)
    if invert {
        for px in buf.as_chunks_mut::<4>().0 {
            let b = px[0];
            let g = px[1];
            let r = px[2];
            px[0] = 255 - r;
            px[1] = 255 - g;
            px[2] = 255 - b;
            px[3] = 255;
        }
    } else {
        for px in buf.as_chunks_mut::<4>().0 {
            px.swap(0, 2);
            px[3] = 255;
        }
    }

    Ok(RenderedDocPage {
        width: w,
        height: h,
        rgba: buf,
    })
}

fn read_text_page_utf16(api: &PdfiumApi, text_page: FpdfTextPage) -> Vec<u16> {
    let char_count = unsafe { (api.text_count_chars)(text_page) };
    if char_count <= 0 {
        return Vec::new();
    }
    let count = char_count as usize;
    let mut buf = vec![0u16; count + 2];
    let written = unsafe { (api.text_get_text)(text_page, 0, char_count, buf.as_mut_ptr()) };
    if written <= 1 {
        return Vec::new();
    }
    let len = ((written as usize) - 1).min(buf.len());
    buf.truncate(len);
    buf
}

fn worker_extract_text(
    api: &PdfiumApi,
    pool: &mut PdfDocPool,
    tab_id: TabId,
    path: &Path,
    page_index: usize,
    password: Option<&str>,
) -> Result<PageTextData> {
    let doc = pool.get_or_open(api, tab_id, path, password)?;
    let page = unsafe { (api.load_page)(doc, page_index as c_int) };
    if page.is_null() {
        return Err(ViewerError::InvalidPage(page_index));
    }
    let text_page = unsafe { (api.text_load_page)(page) };
    if text_page.is_null() {
        unsafe {
            (api.close_page)(page);
        }
        return Ok(PageTextData::default());
    }

    let utf16 = read_text_page_utf16(api, text_page);
    unsafe {
        (api.text_close_page)(text_page);
        (api.close_page)(page);
    }

    let plain_text = String::from_utf16_lossy(&utf16).replace("\r\n", "\n");
    let lines = plain_text
        .lines()
        .filter(|l| !l.trim().is_empty())
        .map(|l| PageTextLine {
            text: l.to_string(),
            x0: 0.0,
            y0: 0.0,
            x1: 1.0,
            y1: 1.0,
            char_boxes: Vec::new(),
        })
        .collect();

    Ok(PageTextData { plain_text, lines })
}

fn worker_search(
    api: &PdfiumApi,
    pool: &mut PdfDocPool,
    tab_id: TabId,
    path: &Path,
    query: &str,
    password: Option<&str>,
    cancel: &AtomicBool,
) -> Result<Vec<SearchHit>> {
    let trimmed = query.trim();
    if trimmed.is_empty() {
        return Ok(Vec::new());
    }
    let doc = pool.get_or_open(api, tab_id, path, password)?;
    let page_count = unsafe { (api.get_page_count)(doc) }.max(0) as usize;
    let mut query_utf16: Vec<u16> = trimmed.encode_utf16().collect();
    query_utf16.push(0);

    let mut hits = Vec::new();
    for page_idx in 0..page_count {
        if cancel.load(Ordering::Relaxed) {
            return Err(ViewerError::Cancelled);
        }

        let mut sz = FsSizeF {
            width: 612.0,
            height: 792.0,
        };
        let ok = unsafe { (api.get_page_size_by_index_f)(doc, page_idx as c_int, &mut sz) };
        let page_w = if ok != 0 && sz.width > 0.0 {
            sz.width as f64
        } else {
            612.0
        };
        let page_h = if ok != 0 && sz.height > 0.0 {
            sz.height as f64
        } else {
            792.0
        };

        let page = unsafe { (api.load_page)(doc, page_idx as c_int) };
        if page.is_null() {
            continue;
        }
        let text_page = unsafe { (api.text_load_page)(page) };
        if text_page.is_null() {
            unsafe {
                (api.close_page)(page);
            }
            continue;
        }

        let sch = unsafe { (api.text_find_start)(text_page, query_utf16.as_ptr(), 0, 0) };
        if !sch.is_null() {
            let mut page_utf16: Option<Vec<u16>> = None;
            while unsafe { (api.text_find_next)(sch) } != 0 {
                if cancel.load(Ordering::Relaxed) {
                    unsafe {
                        (api.text_find_close)(sch);
                        (api.text_close_page)(text_page);
                        (api.close_page)(page);
                    }
                    return Err(ViewerError::Cancelled);
                }

                let start_idx = unsafe { (api.text_get_sch_result_index)(sch) };
                let count = unsafe { (api.text_get_sch_count)(sch) };
                if start_idx < 0 || count <= 0 {
                    continue;
                }

                let rect_count = unsafe { (api.text_count_rects)(text_page, start_idx, count) };
                let mut boxes = Vec::with_capacity(rect_count.max(0) as usize);
                for r in 0..rect_count.max(0) {
                    let (mut left, mut top, mut right, mut bottom) = (0.0f64, 0.0f64, 0.0f64, 0.0f64);
                    let got = unsafe {
                        (api.text_get_rect)(
                            text_page,
                            r,
                            &mut left,
                            &mut top,
                            &mut right,
                            &mut bottom,
                        )
                    };
                    if got != 0 {
                        // PDF origin is bottom-left (top > bottom); normalize to top-left 0.0..=1.0
                        let nx0 = (left / page_w).clamp(0.0, 1.0) as f32;
                        let nx1 = (right / page_w).clamp(0.0, 1.0) as f32;
                        let ny0 = (1.0 - (top / page_h)).clamp(0.0, 1.0) as f32;
                        let ny1 = (1.0 - (bottom / page_h)).clamp(0.0, 1.0) as f32;
                        let x0 = nx0.min(nx1);
                        let x1 = nx0.max(nx1);
                        let y0 = ny0.min(ny1);
                        let y1 = ny0.max(ny1);
                        if x1 > x0 && y1 > y0 {
                            boxes.push(SearchMatchBox { x0, y0, x1, y1 });
                        }
                    }
                }

                let chars = page_utf16.get_or_insert_with(|| read_text_page_utf16(api, text_page));
                let s = (start_idx as usize).saturating_sub(24).min(chars.len());
                let e = ((start_idx as usize) + (count as usize) + 24).min(chars.len());
                let snippet = String::from_utf16_lossy(&chars[s..e])
                    .replace(['\r', '\n'], " ")
                    .trim()
                    .to_string();

                hits.push(SearchHit {
                    page_index: page_idx,
                    snippet,
                    boxes,
                    block_index: None,
                });
            }
            unsafe {
                (api.text_find_close)(sch);
            }
        }

        unsafe {
            (api.text_close_page)(text_page);
            (api.close_page)(page);
        }
    }

    Ok(hits)
}
