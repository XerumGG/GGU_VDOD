pub mod highlight;
pub mod markdown;
pub mod table;
pub mod text;
pub mod tree;

use std::collections::HashSet;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{mpsc, Arc};

use serde::{Deserialize, Serialize};

use crate::cache::TabId;
use crate::error::{Result, ViewerError};
use crate::sniff::DataCodeFormat;

pub use highlight::{SyntaxHighlighter, SyntaxTokenKind, MAX_HIGHLIGHT_CACHE_LINES};
pub use markdown::{markdown_plain_text, parse_markdown_gfm, search_markdown, MdBlock, MdDocument};
pub use table::{
    detect_csv_delimiter, filter_table_indices, format_row_csv, load_spreadsheet_sheets,
    parse_csv_sheet, probe_sqlite, query_sqlite_window, sort_table_indices, SqliteProbeResult,
    SqliteTableMeta, TableSheet, DEFAULT_SQLITE_WINDOW_LIMIT, MAX_CSV_ROWS,
};
pub use text::{
    build_line_starts, decode_text_bytes, extract_text_outline, line_slice, read_text_file_bounded,
    search_text_lines, strip_rtf_to_plain_text, HEAD_PREVIEW_BYTES, MAX_FULL_TEXT_BYTES,
    MINIFIED_LINE_CLAMP_CHARS,
};
pub use tree::{
    collect_all_expandable_paths, collect_paths_to_depth, flatten_visible_tree, parse_data_tree,
    pretty_format_json_or_xml, search_tree_nodes, DataTreeNode, FlatTreeRow,
};

/// Active view presentation mode for Data, Spreadsheet, Database & Code tabs.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum DataCodeViewMode {
    /// Format-native view (Syntax Code / Rendered Markdown / Tree / Table).
    #[default]
    Primary,
    /// Raw monospace text view (or formatted pretty text).
    Raw,
    /// Schema / DDL / structure summary view (SQLite DDL, Data schema stats, etc.).
    Schema,
}

/// Active tab inside the right-hand Data & Code inspector drawer.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum DataCodeDrawerTab {
    #[default]
    Outline,
    Search,
    Info,
}

/// Column sort direction for spreadsheet and SQLite table views.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum SortDir {
    #[default]
    None,
    Asc,
    Desc,
}

impl SortDir {
    pub fn next(self) -> Self {
        match self {
            Self::None => Self::Asc,
            Self::Asc => Self::Desc,
            Self::Desc => Self::None,
        }
    }
}

/// Detected line-ending style for text/code documents.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum LineEnding {
    #[default]
    Lf,
    CrLf,
    Mixed,
}

impl LineEnding {
    pub fn label(self) -> &'static str {
        match self {
            Self::Lf => "LF",
            Self::CrLf => "CRLF",
            Self::Mixed => "Mixed",
        }
    }
}

/// Single search match inside a Data/Code, Markdown, Tree, or Table view.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DataSearchHit {
    pub line_index: Option<usize>,
    pub row_index: Option<usize>,
    pub col_index: Option<usize>,
    pub char_offset: usize,
    pub snippet: String,
}

/// Outline entry navigating to a line, sheet/table, or structured tree path.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DataCodeOutlineItem {
    pub title: String,
    pub line_index: Option<usize>,
    pub sheet_or_table: Option<String>,
    pub tree_path: Option<String>,
    pub level: u8,
}

/// Metadata summary displayed in the Data/Code status bar & Info inspector card.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DataCodeMetadata {
    pub format: DataCodeFormat,
    pub encoding: String,
    pub line_ending: LineEnding,
    pub total_file_bytes: u64,
    pub is_truncated: bool,
    pub line_count: usize,
    pub word_count: usize,
    pub char_count: usize,
    pub row_count: Option<usize>,
    pub col_count: Option<usize>,
    pub sheet_count: Option<usize>,
}

impl DataCodeMetadata {
    pub fn new(format: DataCodeFormat, total_file_bytes: u64) -> Self {
        Self {
            format,
            encoding: "UTF-8".to_string(),
            line_ending: LineEnding::Lf,
            total_file_bytes,
            is_truncated: false,
            line_count: 0,
            word_count: 0,
            char_count: 0,
            row_count: None,
            col_count: None,
            sheet_count: None,
        }
    }
}

/// Per-tab Data/Code viewer state (boxed inside `TabMeta` so 1,000+ tabs remain lightweight).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct DataCodeTabState {
    pub format: DataCodeFormat,
    pub view_mode: DataCodeViewMode,
    pub wrap_lines: bool,
    pub font_scale: f32,
    pub scroll_line: usize,
    pub selected_sheet_or_table: Option<String>,
    pub filter_query: String,
    pub sort_col: Option<usize>,
    pub sort_dir: SortDir,
    pub selected_cell: Option<(usize, usize)>,
    pub search_query: String,
    pub case_sensitive: bool,
    pub search_hits: Vec<DataSearchHit>,
    pub active_hit: usize,
    pub drawer_tab: DataCodeDrawerTab,
    pub expanded_tree_paths: HashSet<String>,
    pub go_to_line_input: String,
}

impl Default for DataCodeTabState {
    fn default() -> Self {
        Self::new(DataCodeFormat::PlainText)
    }
}

impl DataCodeTabState {
    pub fn new(format: DataCodeFormat) -> Self {
        let mut expanded = HashSet::new();
        expanded.insert("$".to_string());
        Self {
            format,
            view_mode: DataCodeViewMode::Primary,
            wrap_lines: false,
            font_scale: 1.0,
            scroll_line: 0,
            selected_sheet_or_table: None,
            filter_query: String::new(),
            sort_col: None,
            sort_dir: SortDir::None,
            selected_cell: None,
            search_query: String::new(),
            case_sensitive: false,
            search_hits: Vec::new(),
            active_hit: 0,
            drawer_tab: DataCodeDrawerTab::Outline,
            expanded_tree_paths: expanded,
            go_to_line_input: String::new(),
        }
    }

    pub fn set_font_scale(&mut self, scale: f32) {
        self.font_scale = if scale.is_finite() {
            scale.clamp(0.7, 2.0)
        } else {
            1.0
        };
    }

    pub fn toggle_sort(&mut self, col: usize) {
        if self.sort_col == Some(col) {
            self.sort_dir = self.sort_dir.next();
            if self.sort_dir == SortDir::None {
                self.sort_col = None;
            }
        } else {
            self.sort_col = Some(col);
            self.sort_dir = SortDir::Asc;
        }
    }

    pub fn clamp_all(&mut self) {
        self.set_font_scale(self.font_scale);
        if self.search_hits.is_empty() {
            self.active_hit = 0;
        } else if self.active_hit >= self.search_hits.len() {
            self.active_hit = self.search_hits.len() - 1;
        }
    }
}

/// Complete loaded payload for a Data, Spreadsheet, Database, or Code tab.
#[derive(Debug, Clone)]
pub struct DataCodeLoadResult {
    pub format: DataCodeFormat,
    pub text: String,
    pub line_starts: Vec<usize>,
    pub outline: Vec<DataCodeOutlineItem>,
    pub metadata: DataCodeMetadata,
    pub markdown: Option<MdDocument>,
    pub tree: Option<DataTreeNode>,
    pub sheets: Vec<TableSheet>,
    pub sqlite_info: Option<SqliteProbeResult>,
    pub parse_note: Option<String>,
}

/// Load a Data, Spreadsheet, Database, or Code file cleanly without holding persistent handles
/// (`WinError 32` safe).
pub fn load_data_code_file(
    path: &Path,
    format: DataCodeFormat,
    cancel: &AtomicBool,
) -> Result<DataCodeLoadResult> {
    if cancel.load(Ordering::Relaxed) {
        return Err(ViewerError::Cancelled);
    }

    // 1. SQLite read-only probe + initial window query (connection dropped immediately per call).
    if format == DataCodeFormat::Sqlite {
        let probe = probe_sqlite(path)?;
        let total_bytes = std::fs::metadata(path)?.len();
        let mut sheets = Vec::new();
        let mut outline = Vec::with_capacity(probe.tables.len());
        let mut initial_rows = None;
        let mut initial_cols = None;

        for (idx, tbl) in probe.tables.iter().enumerate() {
            outline.push(DataCodeOutlineItem {
                title: tbl.name.clone(),
                line_index: None,
                sheet_or_table: Some(tbl.name.clone()),
                tree_path: None,
                level: if tbl.is_view { 1 } else { 0 },
            });
            if idx == 0 {
                if let Ok(window) = query_sqlite_window(
                    path,
                    &tbl.name,
                    0,
                    DEFAULT_SQLITE_WINDOW_LIMIT,
                    None,
                    None,
                    SortDir::None,
                ) {
                    initial_rows = Some(window.total_rows);
                    initial_cols = Some(window.headers.len());
                    sheets.push(window);
                }
            }
        }

        let schema_text: String = probe
            .tables
            .iter()
            .filter_map(|t| t.sql.as_deref().map(|s| format!("{s};")))
            .collect::<Vec<_>>()
            .join("\n\n");
        let line_starts = build_line_starts(&schema_text);
        let mut metadata = DataCodeMetadata::new(format, total_bytes);
        metadata.encoding = probe.encoding.clone();
        metadata.line_count = line_starts.len();
        metadata.char_count = schema_text.chars().count();
        metadata.word_count = schema_text.split_whitespace().count();
        metadata.row_count = initial_rows;
        metadata.col_count = initial_cols;
        metadata.sheet_count = Some(probe.tables.len());

        return Ok(DataCodeLoadResult {
            format,
            text: schema_text,
            line_starts,
            outline,
            metadata,
            markdown: None,
            tree: None,
            sheets,
            sqlite_info: Some(probe),
            parse_note: None,
        });
    }

    // 2. Binary Excel / ODS spreadsheets via `calamine` over in-memory bytes (`WinError 32` safe).
    if matches!(
        format,
        DataCodeFormat::Xlsx | DataCodeFormat::Xlsb | DataCodeFormat::Xls | DataCodeFormat::Ods
    ) {
        let total_bytes = std::fs::metadata(path)?.len();
        let sheets = load_spreadsheet_sheets(path)?;
        let outline: Vec<DataCodeOutlineItem> = sheets
            .iter()
            .map(|s| DataCodeOutlineItem {
                title: s.name.clone(),
                line_index: None,
                sheet_or_table: Some(s.name.clone()),
                tree_path: None,
                level: 0,
            })
            .collect();
        let mut metadata = DataCodeMetadata::new(format, total_bytes);
        metadata.encoding = "Binary (OOXML/ODF)".to_string();
        metadata.sheet_count = Some(sheets.len());
        if let Some(first) = sheets.first() {
            metadata.row_count = Some(first.total_rows);
            metadata.col_count = Some(first.headers.len());
            metadata.is_truncated = first.is_truncated;
        }
        return Ok(DataCodeLoadResult {
            format,
            text: String::new(),
            line_starts: vec![0],
            outline,
            metadata,
            markdown: None,
            tree: None,
            sheets,
            sqlite_info: None,
            parse_note: None,
        });
    }

    // 3. BSON binary document -> unified DataTreeNode + pretty JSON raw text.
    if format == DataCodeFormat::Bson {
        let total_bytes = std::fs::metadata(path)?.len();
        let bytes = std::fs::read(path)?;
        if cancel.load(Ordering::Relaxed) {
            return Err(ViewerError::Cancelled);
        }
        let doc = bson::Document::from_reader(&mut std::io::Cursor::new(&bytes))
            .map_err(|e| ViewerError::DecodeError(format!("invalid BSON document: {e}")))?;
        let json_val: serde_json::Value = serde_json::to_value(&doc)
            .map_err(|e| ViewerError::DecodeError(format!("BSON->JSON error: {e}")))?;
        let pretty = serde_json::to_string_pretty(&json_val).unwrap_or_default();
        let line_starts = build_line_starts(&pretty);
        let tree_node = tree::parse_bson_bytes(&bytes)?;
        let outline = tree::extract_tree_outline(&tree_node);

        let mut metadata = DataCodeMetadata::new(format, total_bytes);
        metadata.encoding = "Binary (BSON)".to_string();
        metadata.line_count = line_starts.len();
        metadata.char_count = pretty.chars().count();
        metadata.word_count = pretty.split_whitespace().count();

        return Ok(DataCodeLoadResult {
            format,
            text: pretty,
            line_starts,
            outline,
            metadata,
            markdown: None,
            tree: Some(tree_node),
            sheets: Vec::new(),
            sqlite_info: None,
            parse_note: None,
        });
    }

    // 4. Text-based formats (Code, PlainText, Markdown, RTF, Structured Data, CSV, TSV).
    let (raw_text, encoding, line_ending, total_bytes, is_truncated) =
        read_text_file_bounded(path, MAX_FULL_TEXT_BYTES, HEAD_PREVIEW_BYTES)?;
    if cancel.load(Ordering::Relaxed) {
        return Err(ViewerError::Cancelled);
    }

    let text = if format == DataCodeFormat::Rtf {
        strip_rtf_to_plain_text(&raw_text)
    } else {
        raw_text
    };
    let line_starts = build_line_starts(&text);
    let mut metadata = DataCodeMetadata::new(format, total_bytes);
    metadata.encoding = encoding;
    metadata.line_ending = line_ending;
    metadata.is_truncated = is_truncated;
    metadata.line_count = line_starts.len();
    metadata.char_count = text.chars().count();
    metadata.word_count = text.split_whitespace().count();

    let mut markdown = None;
    let mut tree_node = None;
    let mut sheets = Vec::new();
    let mut outline = Vec::new();
    let mut parse_note = None;

    if format.is_markdown() {
        let md = parse_markdown_gfm(&text);
        outline = md.outline.clone();
        markdown = Some(md);
    } else if matches!(format, DataCodeFormat::Csv | DataCodeFormat::Tsv) {
        let forced = if format == DataCodeFormat::Tsv {
            Some(b'\t')
        } else {
            None
        };
        let sheet_name = path
            .file_stem()
            .and_then(|s| s.to_str())
            .unwrap_or("Sheet1");
        match parse_csv_sheet(&text, sheet_name, forced, MAX_CSV_ROWS) {
            Ok(sheet) => {
                metadata.row_count = Some(sheet.total_rows);
                metadata.col_count = Some(sheet.headers.len());
                metadata.sheet_count = Some(1);
                metadata.is_truncated |= sheet.is_truncated;
                outline.push(DataCodeOutlineItem {
                    title: sheet.name.clone(),
                    line_index: None,
                    sheet_or_table: Some(sheet.name.clone()),
                    tree_path: None,
                    level: 0,
                });
                sheets.push(sheet);
            }
            Err(e) => {
                parse_note = Some(format!("CSV parse fallback: {e}"));
            }
        }
    } else if format.is_tree_format() && !is_truncated {
        match parse_data_tree(format, &text) {
            Ok(node) => {
                outline = tree::extract_tree_outline(&node);
                tree_node = Some(node);
            }
            Err(e) => {
                parse_note = Some(format!("Structured parse fallback (raw text shown): {e}"));
                outline = extract_text_outline(&text, &line_starts);
            }
        }
    } else {
        outline = extract_text_outline(&text, &line_starts);
    }

    Ok(DataCodeLoadResult {
        format,
        text,
        line_starts,
        outline,
        metadata,
        markdown,
        tree: tree_node,
        sheets,
        sqlite_info: None,
        parse_note,
    })
}

/// Async events emitted by [`DataCodeScheduler`].
#[derive(Debug)]
pub enum DataCodeEvent {
    Loaded {
        tab_id: TabId,
        request_id: u64,
        result: std::result::Result<Box<DataCodeLoadResult>, ViewerError>,
    },
    SqliteWindowLoaded {
        tab_id: TabId,
        request_id: u64,
        table_name: String,
        result: std::result::Result<TableSheet, ViewerError>,
    },
    SearchCompleted {
        tab_id: TabId,
        request_id: u64,
        query: String,
        result: std::result::Result<Vec<DataSearchHit>, ViewerError>,
    },
}

/// Background `rayon` scheduler for Data, Spreadsheet, Database & Code loading, SQLite window
/// pagination, and cancellable text search.
pub struct DataCodeScheduler {
    load_gen: Arc<AtomicU64>,
    sqlite_gen: Arc<AtomicU64>,
    search_gen: Arc<AtomicU64>,
    load_cancel: Arc<AtomicBool>,
    search_cancel: Arc<AtomicBool>,
    tx: mpsc::Sender<DataCodeEvent>,
    rx: mpsc::Receiver<DataCodeEvent>,
}

impl Default for DataCodeScheduler {
    fn default() -> Self {
        Self::new()
    }
}

impl DataCodeScheduler {
    pub fn new() -> Self {
        let (tx, rx) = mpsc::channel();
        Self {
            load_gen: Arc::new(AtomicU64::new(0)),
            sqlite_gen: Arc::new(AtomicU64::new(0)),
            search_gen: Arc::new(AtomicU64::new(0)),
            load_cancel: Arc::new(AtomicBool::new(false)),
            search_cancel: Arc::new(AtomicBool::new(false)),
            tx,
            rx,
        }
    }

    pub fn cancel_loads(&mut self) -> u64 {
        self.load_cancel.store(true, Ordering::SeqCst);
        self.load_cancel = Arc::new(AtomicBool::new(false));
        self.load_gen.fetch_add(1, Ordering::SeqCst) + 1
    }

    pub fn cancel_search(&mut self) -> u64 {
        self.search_cancel.store(true, Ordering::SeqCst);
        self.search_cancel = Arc::new(AtomicBool::new(false));
        self.search_gen.fetch_add(1, Ordering::SeqCst) + 1
    }

    pub fn cancel_all(&mut self) {
        let _ = self.cancel_loads();
        self.sqlite_gen.fetch_add(1, Ordering::SeqCst);
        let _ = self.cancel_search();
    }

    pub fn schedule_load(
        &mut self,
        tab_id: TabId,
        path: PathBuf,
        format: DataCodeFormat,
    ) -> u64 {
        let req_id = self.cancel_loads();
        let cancel = Arc::clone(&self.load_cancel);
        let tx = self.tx.clone();
        rayon::spawn(move || {
            let result = load_data_code_file(&path, format, &cancel).map(Box::new);
            if cancel.load(Ordering::Relaxed) {
                return;
            }
            let _ = tx.send(DataCodeEvent::Loaded {
                tab_id,
                request_id: req_id,
                result,
            });
        });
        req_id
    }

    #[allow(clippy::too_many_arguments)]
    pub fn schedule_sqlite_window(
        &self,
        tab_id: TabId,
        path: PathBuf,
        table_name: String,
        offset: usize,
        limit: usize,
        filter: Option<String>,
        sort_col: Option<usize>,
        sort_dir: SortDir,
    ) -> u64 {
        let req_id = self.sqlite_gen.fetch_add(1, Ordering::SeqCst) + 1;
        let tx = self.tx.clone();
        let gen_ref = Arc::clone(&self.sqlite_gen);
        rayon::spawn(move || {
            if gen_ref.load(Ordering::SeqCst) != req_id {
                return;
            }
            let result = query_sqlite_window(
                &path,
                &table_name,
                offset,
                limit,
                filter.as_deref(),
                sort_col,
                sort_dir,
            );
            if gen_ref.load(Ordering::SeqCst) != req_id {
                return;
            }
            let _ = tx.send(DataCodeEvent::SqliteWindowLoaded {
                tab_id,
                request_id: req_id,
                table_name,
                result,
            });
        });
        req_id
    }

    pub fn schedule_text_search(
        &mut self,
        tab_id: TabId,
        text: Arc<String>,
        line_starts: Arc<Vec<usize>>,
        query: String,
        case_sensitive: bool,
    ) -> u64 {
        let req_id = self.cancel_search();
        let cancel = Arc::clone(&self.search_cancel);
        let tx = self.tx.clone();
        rayon::spawn(move || {
            let hits = search_text_lines(&text, &line_starts, &query, case_sensitive, &cancel);
            if cancel.load(Ordering::Relaxed) {
                return;
            }
            let _ = tx.send(DataCodeEvent::SearchCompleted {
                tab_id,
                request_id: req_id,
                query,
                result: Ok(hits),
            });
        });
        req_id
    }

    pub fn drain_events(&self) -> Vec<DataCodeEvent> {
        let mut out = Vec::new();
        while let Ok(ev) = self.rx.try_recv() {
            out.push(ev);
        }
        out
    }

    pub fn recv_event(&self) -> Option<DataCodeEvent> {
        self.rx.recv().ok()
    }
}
