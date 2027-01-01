use std::cmp::Ordering;
use std::fs;
use std::io::Cursor;
use std::path::Path;

use calamine::{open_workbook_auto_from_rs, Data, Reader};
use rusqlite::{params_from_iter, types::ValueRef, Connection, OpenFlags};
use serde::{Deserialize, Serialize};

use crate::data_code::SortDir;
use crate::error::{Result, ViewerError};

/// Maximum CSV/TSV rows loaded in memory (with `is_truncated = true` when exceeded).
pub const MAX_CSV_ROWS: usize = 200_000;
/// Default SQLite virtualized window row limit.
pub const DEFAULT_SQLITE_WINDOW_LIMIT: usize = 500;

/// Tabular sheet backing CSV, TSV, Excel (XLSX/XLSM/XLSB/XLS), ODS, and SQLite query windows.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct TableSheet {
    pub name: String,
    pub headers: Vec<String>,
    pub rows: Vec<Vec<String>>,
    pub total_rows: usize,
    pub is_truncated: bool,
}

/// Metadata for a single SQLite table or view.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SqliteTableMeta {
    pub name: String,
    pub is_view: bool,
    pub sql: Option<String>,
    pub row_count: usize,
}

/// Schema summary returned by [`probe_sqlite`].
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SqliteProbeResult {
    pub tables: Vec<SqliteTableMeta>,
    pub page_size: u64,
    pub encoding: String,
}

/// Auto-detect delimiter (`,`, `\t`, `;`, `|`) from the leading lines of a CSV/TSV sample.
pub fn detect_csv_delimiter(sample: &str) -> u8 {
    let candidates: &[u8] = b",\t;|";
    let lines: Vec<&str> = sample.lines().filter(|l| !l.trim().is_empty()).take(8).collect();
    if lines.is_empty() {
        return b',';
    }

    let mut best = b',';
    let mut best_score = (0usize, 0usize); // (consistency, count)

    for &delim in candidates {
        let counts: Vec<usize> = lines
            .iter()
            .map(|l| count_unquoted_delimiter(l, delim))
            .collect();
        let first = counts[0];
        if first == 0 {
            continue;
        }
        let consistent = counts.iter().filter(|&&c| c == first).count();
        let score = (consistent, first);
        if score > best_score {
            best_score = score;
            best = delim;
        }
    }
    best
}

fn count_unquoted_delimiter(line: &str, delim: u8) -> usize {
    let mut in_quotes = false;
    let mut count = 0usize;
    let bytes = line.as_bytes();
    let mut i = 0usize;
    while i < bytes.len() {
        let b = bytes[i];
        if b == b'"' {
            if in_quotes && i + 1 < bytes.len() && bytes[i + 1] == b'"' {
                i += 2;
                continue;
            }
            in_quotes = !in_quotes;
        } else if !in_quotes && b == delim {
            count += 1;
        }
        i += 1;
    }
    count
}

/// Parse CSV/TSV text into a [`TableSheet`] with delimiter auto-detection and `max_rows` cap.
pub fn parse_csv_sheet(
    text: &str,
    sheet_name: &str,
    forced_delimiter: Option<u8>,
    max_rows: usize,
) -> Result<TableSheet> {
    let delim = forced_delimiter.unwrap_or_else(|| detect_csv_delimiter(text));
    let mut rdr = csv::ReaderBuilder::new()
        .delimiter(delim)
        .flexible(true)
        .has_headers(true)
        .from_reader(Cursor::new(text.as_bytes()));

    let headers: Vec<String> = rdr
        .headers()
        .map_err(|e| ViewerError::DecodeError(format!("CSV header error: {e}")))?
        .iter()
        .enumerate()
        .map(|(i, h)| {
            let trimmed = h.trim();
            if trimmed.is_empty() {
                format!("Col {}", i + 1)
            } else {
                trimmed.to_string()
            }
        })
        .collect();

    let mut rows = Vec::new();
    let mut total_rows = 0usize;
    let mut is_truncated = false;
    let col_count = headers.len();

    for rec in rdr.records() {
        let record = match rec {
            Ok(r) => r,
            Err(_) => continue,
        };
        total_rows += 1;
        if rows.len() < max_rows {
            let mut row: Vec<String> = record.iter().map(|s| s.to_string()).collect();
            if row.len() < col_count {
                row.resize(col_count, String::new());
            }
            rows.push(row);
        } else {
            is_truncated = true;
        }
    }

    Ok(TableSheet {
        name: sheet_name.to_string(),
        headers,
        rows,
        total_rows,
        is_truncated,
    })
}

/// Load all sheets from `.xlsx`, `.xlsm`, `.xlsb`, `.xls`, or `.ods` via `calamine` over an
/// in-memory `Cursor<Vec<u8>>` so the Windows file handle is closed immediately (`WinError 32` safe).
pub fn load_spreadsheet_sheets(path: &Path) -> Result<Vec<TableSheet>> {
    let bytes = fs::read(path)?;
    let mut workbook = open_workbook_auto_from_rs(Cursor::new(bytes))
        .map_err(|e| ViewerError::DecodeError(format!("spreadsheet open error: {e}")))?;

    let sheet_names: Vec<String> = workbook.sheet_names().to_vec();
    let mut sheets = Vec::with_capacity(sheet_names.len());

    for name in sheet_names {
        if let Ok(range) = workbook.worksheet_range(&name) {
            let (row_count, col_count) = range.get_size();
            if row_count == 0 || col_count == 0 {
                sheets.push(TableSheet {
                    name,
                    headers: Vec::new(),
                    rows: Vec::new(),
                    total_rows: 0,
                    is_truncated: false,
                });
                continue;
            }

            let mut iter = range.rows();
            let headers: Vec<String> = iter
                .next()
                .map(|r| {
                    r.iter()
                        .enumerate()
                        .map(|(i, cell)| {
                            let s = format_calamine_cell(cell);
                            if s.trim().is_empty() {
                                format!("Col {}", i + 1)
                            } else {
                                s
                            }
                        })
                        .collect()
                })
                .unwrap_or_default();

            let mut rows = Vec::with_capacity(row_count.saturating_sub(1).min(MAX_CSV_ROWS));
            let mut total_rows = 0usize;
            let mut is_truncated = false;
            for r in iter {
                total_rows += 1;
                if rows.len() < MAX_CSV_ROWS {
                    let mut out_row = Vec::with_capacity(col_count);
                    for cell in r {
                        out_row.push(format_calamine_cell(cell));
                    }
                    if out_row.len() < headers.len() {
                        out_row.resize(headers.len(), String::new());
                    }
                    rows.push(out_row);
                } else {
                    is_truncated = true;
                }
            }

            sheets.push(TableSheet {
                name,
                headers,
                rows,
                total_rows,
                is_truncated,
            });
        }
    }

    Ok(sheets)
}

fn format_calamine_cell(cell: &Data) -> String {
    match cell {
        Data::Empty => String::new(),
        Data::String(s) => s.clone(),
        Data::Int(i) => i.to_string(),
        Data::Float(f) => {
            if f.fract() == 0.0 && f.abs() < 1e15 {
                format!("{:.0}", f)
            } else {
                f.to_string()
            }
        }
        Data::Bool(b) => b.to_string(),
        Data::DateTime(dt) => dt.to_string(),
        Data::DateTimeIso(s) | Data::DurationIso(s) => s.clone(),
        Data::Error(e) => format!("#{e:?}"),
    }
}

fn quote_sql_ident(name: &str) -> String {
    format!("\"{}\"", name.replace('"', "\"\""))
}

fn open_sqlite_readonly(path: &Path) -> Result<Connection> {
    let flags = OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX;
    Connection::open_with_flags(path, flags)
        .map_err(|e| ViewerError::DecodeError(format!("SQLite open error: {e}")))
}

/// Read-only SQLite schema probe. Opens, queries, and immediately drops the connection so zero
/// Windows file handles remain locked (`WinError 32` safe).
pub fn probe_sqlite(path: &Path) -> Result<SqliteProbeResult> {
    let conn = open_sqlite_readonly(path)?;
    let page_size: u64 = conn
        .query_row("PRAGMA page_size;", [], |row| row.get::<_, i64>(0))
        .map(|v| v.max(0) as u64)
        .unwrap_or(4096);
    let encoding: String = conn
        .query_row("PRAGMA encoding;", [], |row| row.get::<_, String>(0))
        .unwrap_or_else(|_| "UTF-8".to_string());

    let mut raw_items: Vec<(String, bool, Option<String>)> = Vec::new();
    {
        let mut stmt = conn
            .prepare(
                "SELECT name, type, sql FROM sqlite_master \
                 WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%' \
                 ORDER BY type ASC, name ASC",
            )
            .map_err(|e| ViewerError::DecodeError(format!("SQLite schema query error: {e}")))?;
        let rows = stmt
            .query_map([], |row| {
                let name: String = row.get(0)?;
                let kind: String = row.get(1)?;
                let sql: Option<String> = row.get(2)?;
                Ok((name, kind == "view", sql))
            })
            .map_err(|e| ViewerError::DecodeError(format!("SQLite schema map error: {e}")))?;
        for r in rows.flatten() {
            raw_items.push(r);
        }
    }

    let mut tables = Vec::with_capacity(raw_items.len());
    for (name, is_view, sql) in raw_items {
        let q = format!("SELECT COUNT(*) FROM {}", quote_sql_ident(&name));
        let row_count = conn
            .query_row(&q, [], |row| row.get::<_, i64>(0))
            .map(|c| c.max(0) as usize)
            .unwrap_or(0);
        tables.push(SqliteTableMeta {
            name,
            is_view,
            sql,
            row_count,
        });
    }

    drop(conn);
    Ok(SqliteProbeResult {
        tables,
        page_size,
        encoding,
    })
}

/// Read-only windowed SQLite table query with parameterized `LIKE` filtering and safe identifier
/// quoting. Opens and immediately drops the connection per call (`WinError 32` safe).
pub fn query_sqlite_window(
    path: &Path,
    table: &str,
    offset: usize,
    limit: usize,
    filter: Option<&str>,
    sort_col: Option<usize>,
    sort_dir: SortDir,
) -> Result<TableSheet> {
    let conn = open_sqlite_readonly(path)?;
    let ident = quote_sql_ident(table);
    let safe_limit = if limit == 0 {
        DEFAULT_SQLITE_WINDOW_LIMIT
    } else {
        limit.min(10_000)
    };

    // Query column headers via `PRAGMA table_info`
    let mut headers = Vec::new();
    {
        let pragma = format!("PRAGMA table_info({ident})");
        let mut stmt = conn
            .prepare(&pragma)
            .map_err(|e| ViewerError::DecodeError(format!("SQLite pragma error: {e}")))?;
        let cols = stmt
            .query_map([], |row| row.get::<_, String>(1))
            .map_err(|e| ViewerError::DecodeError(format!("SQLite column error: {e}")))?;
        for c in cols.flatten() {
            headers.push(c);
        }
    }
    if headers.is_empty() {
        return Err(ViewerError::DecodeError(format!(
            "SQLite table or view '{table}' has no columns or does not exist"
        )));
    }

    let filter_trimmed = filter.map(str::trim).filter(|s| !s.is_empty());
    let where_clause;
    let params: Vec<String>;
    if let Some(q) = filter_trimmed {
        let clauses: Vec<String> = headers
            .iter()
            .map(|h| format!("CAST({} AS TEXT) LIKE ?", quote_sql_ident(h)))
            .collect();
        where_clause = format!(" WHERE {}", clauses.join(" OR "));
        let pattern = format!("%{q}%");
        params = vec![pattern; headers.len()];
    } else {
        where_clause = String::new();
        params = Vec::new();
    }

    // Total matching rows
    let count_sql = format!("SELECT COUNT(*) FROM {ident}{where_clause}");
    let total_rows: usize = conn
        .query_row(&count_sql, params_from_iter(params.iter()), |row| {
            row.get::<_, i64>(0)
        })
        .map(|c| c.max(0) as usize)
        .unwrap_or(0);

    // Optional ORDER BY
    let order_clause = match (sort_col.and_then(|c| headers.get(c)), sort_dir) {
        (Some(col_name), SortDir::Asc) => format!(" ORDER BY {} ASC", quote_sql_ident(col_name)),
        (Some(col_name), SortDir::Desc) => format!(" ORDER BY {} DESC", quote_sql_ident(col_name)),
        _ => String::new(),
    };

    let data_sql = format!(
        "SELECT * FROM {ident}{where_clause}{order_clause} LIMIT {safe_limit} OFFSET {offset}"
    );
    let mut rows = Vec::new();
    {
        let mut stmt = conn
            .prepare(&data_sql)
            .map_err(|e| ViewerError::DecodeError(format!("SQLite query error: {e}")))?;
        let col_count = stmt.column_count();
        let mut qrows = stmt
            .query(params_from_iter(params.iter()))
            .map_err(|e| ViewerError::DecodeError(format!("SQLite exec error: {e}")))?;
        while let Some(r) = qrows
            .next()
            .map_err(|e| ViewerError::DecodeError(format!("SQLite row error: {e}")))?
        {
            let mut vals = Vec::with_capacity(col_count);
            for i in 0..col_count {
                let s = match r.get_ref(i) {
                    Ok(ValueRef::Null) => "NULL".to_string(),
                    Ok(ValueRef::Integer(v)) => v.to_string(),
                    Ok(ValueRef::Real(v)) => v.to_string(),
                    Ok(ValueRef::Text(bytes)) => String::from_utf8_lossy(bytes).into_owned(),
                    Ok(ValueRef::Blob(bytes)) => format!("<BLOB {} B>", bytes.len()),
                    Err(_) => String::new(),
                };
                vals.push(s);
            }
            rows.push(vals);
        }
    }

    drop(conn);
    let is_truncated = offset + rows.len() < total_rows;
    Ok(TableSheet {
        name: table.to_string(),
        headers,
        rows,
        total_rows,
        is_truncated,
    })
}

/// Numeric-aware column sorting returning a permutation of row indices.
pub fn sort_table_indices(sheet: &TableSheet, col: usize, dir: SortDir) -> Vec<usize> {
    let mut indices: Vec<usize> = (0..sheet.rows.len()).collect();
    if dir == SortDir::None || col >= sheet.headers.len() {
        return indices;
    }

    indices.sort_by(|&a, &b| {
        let sa = sheet
            .rows
            .get(a)
            .and_then(|r| r.get(col))
            .map(String::as_str)
            .unwrap_or("");
        let sb = sheet
            .rows
            .get(b)
            .and_then(|r| r.get(col))
            .map(String::as_str)
            .unwrap_or("");

        let ord = match (parse_sort_num(sa), parse_sort_num(sb)) {
            (Some(na), Some(nb)) => na.partial_cmp(&nb).unwrap_or(Ordering::Equal),
            _ => sa.to_lowercase().cmp(&sb.to_lowercase()),
        };

        if dir == SortDir::Desc {
            ord.reverse()
        } else {
            ord
        }
    });
    indices
}

fn parse_sort_num(s: &str) -> Option<f64> {
    let trimmed = s.trim();
    if trimmed.is_empty() {
        return None;
    }
    let clean = trimmed.replace(',', "");
    clean.parse::<f64>().ok().filter(|v| v.is_finite())
}

/// Case-insensitive substring row filter returning matching row indices.
pub fn filter_table_indices(sheet: &TableSheet, query: &str) -> Vec<usize> {
    let trimmed = query.trim();
    if trimmed.is_empty() {
        return (0..sheet.rows.len()).collect();
    }
    let needle = trimmed.to_lowercase();
    sheet
        .rows
        .iter()
        .enumerate()
        .filter(|(_, row)| row.iter().any(|cell| cell.to_lowercase().contains(&needle)))
        .map(|(idx, _)| idx)
        .collect()
}

/// Format a slice of cells as a properly RFC-4180-escaped CSV line.
pub fn format_row_csv(cells: &[String]) -> String {
    let mut out = String::new();
    for (i, cell) in cells.iter().enumerate() {
        if i > 0 {
            out.push(',');
        }
        if cell.contains([',', '"', '\n', '\r']) {
            out.push('"');
            out.push_str(&cell.replace('"', "\"\""));
            out.push('"');
        } else {
            out.push_str(cell);
        }
    }
    out
}
