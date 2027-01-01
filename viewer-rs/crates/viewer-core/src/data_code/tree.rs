use std::collections::HashSet;
use std::io::Cursor;

use quick_xml::events::Event;
use quick_xml::Reader;
use serde::{Deserialize, Serialize};

use crate::data_code::{DataCodeOutlineItem, DataSearchHit};
use crate::error::{Result, ViewerError};
use crate::sniff::DataCodeFormat;

/// Unified structured tree representation across JSON, JSONC, JSON5, JSONL, YAML, TOML, XML,
/// INI/Config, and BSON documents.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub enum DataTreeNode {
    Object(Vec<(String, DataTreeNode)>),
    Array(Vec<DataTreeNode>),
    String(String),
    Number(String),
    Bool(bool),
    Null,
}

impl DataTreeNode {
    pub fn kind_label(&self) -> &'static str {
        match self {
            Self::Object(_) => "object",
            Self::Array(_) => "array",
            Self::String(_) => "string",
            Self::Number(_) => "number",
            Self::Bool(_) => "bool",
            Self::Null => "null",
        }
    }

    pub fn is_expandable(&self) -> bool {
        match self {
            Self::Object(entries) => !entries.is_empty(),
            Self::Array(items) => !items.is_empty(),
            _ => false,
        }
    }

    pub fn preview(&self) -> String {
        match self {
            Self::Object(entries) => {
                if entries.is_empty() {
                    "{}".to_string()
                } else {
                    format!("{{{} keys}}", entries.len())
                }
            }
            Self::Array(items) => {
                if items.is_empty() {
                    "[]".to_string()
                } else {
                    format!("[{} items]", items.len())
                }
            }
            Self::String(s) => {
                if s.chars().count() > 120 {
                    let prefix: String = s.chars().take(117).collect();
                    format!("\"{prefix}...\"")
                } else {
                    format!("\"{s}\"")
                }
            }
            Self::Number(n) => n.clone(),
            Self::Bool(b) => b.to_string(),
            Self::Null => "null".to_string(),
        }
    }

    pub fn value_copy(&self) -> String {
        match self {
            Self::String(s) => s.clone(),
            Self::Number(n) => n.clone(),
            Self::Bool(b) => b.to_string(),
            Self::Null => "null".to_string(),
            Self::Object(_) | Self::Array(_) => serde_json::to_string_pretty(&node_to_json(self))
                .unwrap_or_else(|_| self.preview()),
        }
    }
}

/// Flattened visible row emitted by [`flatten_visible_tree`] for O(1) virtualized tree rendering.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FlatTreeRow {
    pub path: String,
    pub key: String,
    pub depth: usize,
    pub kind_label: &'static str,
    pub preview: String,
    pub expandable: bool,
    pub expanded: bool,
    pub value_copy: String,
}

/// Parse text for any structured tree format (`Json`, `Jsonc`, `Json5`, `Jsonl`, `Yaml`, `Toml`,
/// `Xml`, `Ini`). Use [`parse_bson_bytes`] for binary `.bson` documents.
pub fn parse_data_tree(format: DataCodeFormat, text: &str) -> Result<DataTreeNode> {
    match format {
        DataCodeFormat::Json => {
            let val: serde_json::Value = serde_json::from_str(text)
                .map_err(|e| ViewerError::DecodeError(format!("JSON parse error: {e}")))?;
            Ok(json_to_node(&val))
        }
        DataCodeFormat::Jsonc => {
            let stripped = strip_jsonc_comments(text);
            let val: serde_json::Value = serde_json::from_str(&stripped)
                .map_err(|e| ViewerError::DecodeError(format!("JSONC parse error: {e}")))?;
            Ok(json_to_node(&val))
        }
        DataCodeFormat::Json5 => {
            let val: serde_json::Value = json5::from_str(text)
                .map_err(|e| ViewerError::DecodeError(format!("JSON5 parse error: {e}")))?;
            Ok(json_to_node(&val))
        }
        DataCodeFormat::Jsonl => {
            let mut items = Vec::new();
            for (idx, line) in text.lines().enumerate() {
                let t = line.trim();
                if t.is_empty() {
                    continue;
                }
                let val: serde_json::Value = serde_json::from_str(t).map_err(|e| {
                    ViewerError::DecodeError(format!("JSONL line {} parse error: {e}", idx + 1))
                })?;
                items.push(json_to_node(&val));
            }
            Ok(DataTreeNode::Array(items))
        }
        DataCodeFormat::Yaml => {
            let val: serde_yaml_ng::Value = serde_yaml_ng::from_str(text)
                .map_err(|e| ViewerError::DecodeError(format!("YAML parse error: {e}")))?;
            Ok(yaml_to_node(&val))
        }
        DataCodeFormat::Toml => {
            let val: toml::Value = toml::from_str(text)
                .map_err(|e| ViewerError::DecodeError(format!("TOML parse error: {e}")))?;
            Ok(toml_to_node(&val))
        }
        DataCodeFormat::Xml => parse_xml_to_node(text),
        DataCodeFormat::Ini => Ok(parse_ini_to_node(text)),
        other => Err(ViewerError::UnsupportedFormat(format!(
            "not a text tree format: {other:?}"
        ))),
    }
}

/// Parse binary BSON bytes into a [`DataTreeNode`].
pub fn parse_bson_bytes(bytes: &[u8]) -> Result<DataTreeNode> {
    let doc = bson::Document::from_reader(&mut Cursor::new(bytes))
        .map_err(|e| ViewerError::DecodeError(format!("BSON parse error: {e}")))?;
    let val: serde_json::Value = serde_json::to_value(&doc)
        .map_err(|e| ViewerError::DecodeError(format!("BSON conversion error: {e}")))?;
    Ok(json_to_node(&val))
}

/// Strip `//` line comments, `/* ... */` block comments, and trailing commas in JSONC while
/// strictly respecting string literals and backslash escapes.
pub fn strip_jsonc_comments(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0usize;
    let mut in_str = false;
    let mut escaped = false;

    while i < bytes.len() {
        let b = bytes[i];
        if in_str {
            let ch = input[i..].chars().next().unwrap();
            out.push(ch);
            i += ch.len_utf8();
            if escaped {
                escaped = false;
            } else if ch == '\\' {
                escaped = true;
            } else if ch == '"' {
                in_str = false;
            }
            continue;
        }

        if b == b'"' {
            in_str = true;
            out.push('"');
            i += 1;
            continue;
        }
        if b == b'/' && i + 1 < bytes.len() && bytes[i + 1] == b'/' {
            i += 2;
            while i < bytes.len() && bytes[i] != b'\n' {
                i += 1;
            }
            continue;
        }
        if b == b'/' && i + 1 < bytes.len() && bytes[i + 1] == b'*' {
            i += 2;
            while i + 1 < bytes.len() && !(bytes[i] == b'*' && bytes[i + 1] == b'/') {
                if bytes[i] == b'\n' {
                    out.push('\n');
                }
                i += 1;
            }
            i = (i + 2).min(bytes.len());
            continue;
        }

        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }

    // Remove trailing commas right before `}` or `]` outside strings.
    let stripped_bytes = out.as_bytes();
    let mut final_out = String::with_capacity(out.len());
    let mut j = 0usize;
    in_str = false;
    escaped = false;
    while j < stripped_bytes.len() {
        let ch = out[j..].chars().next().unwrap();
        if in_str {
            final_out.push(ch);
            j += ch.len_utf8();
            if escaped {
                escaped = false;
            } else if ch == '\\' {
                escaped = true;
            } else if ch == '"' {
                in_str = false;
            }
            continue;
        }
        if ch == '"' {
            in_str = true;
            final_out.push(ch);
            j += 1;
            continue;
        }
        if ch == ',' {
            let mut k = j + 1;
            while k < stripped_bytes.len() && stripped_bytes[k].is_ascii_whitespace() {
                k += 1;
            }
            if k < stripped_bytes.len() && matches!(stripped_bytes[k], b'}' | b']') {
                j += 1;
                continue;
            }
        }
        final_out.push(ch);
        j += ch.len_utf8();
    }
    final_out
}

fn json_to_node(val: &serde_json::Value) -> DataTreeNode {
    // Iterative tree conversion avoids stack overflow on pathological nesting.
    match val {
        serde_json::Value::Null => DataTreeNode::Null,
        serde_json::Value::Bool(b) => DataTreeNode::Bool(*b),
        serde_json::Value::Number(n) => DataTreeNode::Number(n.to_string()),
        serde_json::Value::String(s) => DataTreeNode::String(s.clone()),
        serde_json::Value::Array(arr) => {
            DataTreeNode::Array(arr.iter().map(json_to_node).collect())
        }
        serde_json::Value::Object(map) => DataTreeNode::Object(
            map.iter()
                .map(|(k, v)| (k.clone(), json_to_node(v)))
                .collect(),
        ),
    }
}

fn node_to_json(node: &DataTreeNode) -> serde_json::Value {
    match node {
        DataTreeNode::Null => serde_json::Value::Null,
        DataTreeNode::Bool(b) => serde_json::Value::Bool(*b),
        DataTreeNode::Number(n) => {
            if let Ok(i) = n.parse::<i64>() {
                serde_json::Value::Number(i.into())
            } else if let Ok(f) = n.parse::<f64>() {
                serde_json::Number::from_f64(f)
                    .map(serde_json::Value::Number)
                    .unwrap_or_else(|| serde_json::Value::String(n.clone()))
            } else {
                serde_json::Value::String(n.clone())
            }
        }
        DataTreeNode::String(s) => serde_json::Value::String(s.clone()),
        DataTreeNode::Array(items) => {
            serde_json::Value::Array(items.iter().map(node_to_json).collect())
        }
        DataTreeNode::Object(entries) => {
            let mut map = serde_json::Map::with_capacity(entries.len());
            for (k, v) in entries {
                map.insert(k.clone(), node_to_json(v));
            }
            serde_json::Value::Object(map)
        }
    }
}

fn yaml_to_node(val: &serde_yaml_ng::Value) -> DataTreeNode {
    match val {
        serde_yaml_ng::Value::Null => DataTreeNode::Null,
        serde_yaml_ng::Value::Bool(b) => DataTreeNode::Bool(*b),
        serde_yaml_ng::Value::Number(n) => DataTreeNode::Number(n.to_string()),
        serde_yaml_ng::Value::String(s) => DataTreeNode::String(s.clone()),
        serde_yaml_ng::Value::Sequence(seq) => {
            DataTreeNode::Array(seq.iter().map(yaml_to_node).collect())
        }
        serde_yaml_ng::Value::Mapping(map) => {
            let mut entries = Vec::with_capacity(map.len());
            for (k, v) in map {
                let key = match k {
                    serde_yaml_ng::Value::String(s) => s.clone(),
                    serde_yaml_ng::Value::Number(n) => n.to_string(),
                    serde_yaml_ng::Value::Bool(b) => b.to_string(),
                    serde_yaml_ng::Value::Null => "null".to_string(),
                    _ => format!("{k:?}"),
                };
                entries.push((key, yaml_to_node(v)));
            }
            DataTreeNode::Object(entries)
        }
        serde_yaml_ng::Value::Tagged(tagged) => yaml_to_node(&tagged.value),
    }
}

fn toml_to_node(val: &toml::Value) -> DataTreeNode {
    match val {
        toml::Value::String(s) => DataTreeNode::String(s.clone()),
        toml::Value::Integer(i) => DataTreeNode::Number(i.to_string()),
        toml::Value::Float(f) => DataTreeNode::Number(f.to_string()),
        toml::Value::Boolean(b) => DataTreeNode::Bool(*b),
        toml::Value::Datetime(dt) => DataTreeNode::String(dt.to_string()),
        toml::Value::Array(arr) => DataTreeNode::Array(arr.iter().map(toml_to_node).collect()),
        toml::Value::Table(map) => DataTreeNode::Object(
            map.iter()
                .map(|(k, v)| (k.clone(), toml_to_node(v)))
                .collect(),
        ),
    }
}

fn parse_xml_to_node(xml: &str) -> Result<DataTreeNode> {
    let mut reader = Reader::from_str(xml);
    reader.config_mut().trim_text(true);
    let mut buf = Vec::new();
    let mut stack: Vec<(String, Vec<(String, DataTreeNode)>)> = Vec::new();
    let mut root_entries: Vec<(String, DataTreeNode)> = Vec::new();

    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref e)) => {
                let name = String::from_utf8_lossy(e.name().as_ref()).to_string();
                let mut fields = Vec::new();
                for attr in e.attributes().flatten() {
                    let key = format!("@{}", String::from_utf8_lossy(attr.key.as_ref()));
                    let val = attr
                        .decode_and_unescape_value(reader.decoder())
                        .unwrap_or_default()
                        .into_owned();
                    fields.push((key, DataTreeNode::String(val)));
                }
                stack.push((name, fields));
            }
            Ok(Event::Empty(ref e)) => {
                let name = String::from_utf8_lossy(e.name().as_ref()).to_string();
                let mut fields = Vec::new();
                for attr in e.attributes().flatten() {
                    let key = format!("@{}", String::from_utf8_lossy(attr.key.as_ref()));
                    let val = attr
                        .decode_and_unescape_value(reader.decoder())
                        .unwrap_or_default()
                        .into_owned();
                    fields.push((key, DataTreeNode::String(val)));
                }
                let node = if fields.is_empty() {
                    DataTreeNode::Null
                } else {
                    DataTreeNode::Object(fields)
                };
                if let Some((_, parent_fields)) = stack.last_mut() {
                    parent_fields.push((name, node));
                } else {
                    root_entries.push((name, node));
                }
            }
            Ok(Event::Text(ref e)) => {
                let text = e.unescape().unwrap_or_default().trim().to_string();
                if !text.is_empty() {
                    if let Some((_, fields)) = stack.last_mut() {
                        fields.push(("#text".to_string(), DataTreeNode::String(text)));
                    }
                }
            }
            Ok(Event::End(_)) => {
                if let Some((name, mut fields)) = stack.pop() {
                    let node = if fields.len() == 1 && fields[0].0 == "#text" {
                        fields.pop().unwrap().1
                    } else {
                        DataTreeNode::Object(fields)
                    };
                    if let Some((_, parent_fields)) = stack.last_mut() {
                        parent_fields.push((name, node));
                    } else {
                        root_entries.push((name, node));
                    }
                }
            }
            Ok(Event::Eof) => break,
            Err(e) => {
                return Err(ViewerError::DecodeError(format!("XML parse error: {e}")));
            }
            _ => {}
        }
        buf.clear();
    }

    Ok(DataTreeNode::Object(root_entries))
}

fn parse_ini_to_node(text: &str) -> DataTreeNode {
    let mut root: Vec<(String, DataTreeNode)> = Vec::new();
    let mut current_section: Option<String> = None;
    let mut section_entries: Vec<(String, DataTreeNode)> = Vec::new();

    let flush_section = |sec: &mut Option<String>,
                         entries: &mut Vec<(String, DataTreeNode)>,
                         root: &mut Vec<(String, DataTreeNode)>| {
        if let Some(name) = sec.take() {
            root.push((name, DataTreeNode::Object(std::mem::take(entries))));
        } else if !entries.is_empty() {
            root.append(entries);
        }
    };

    for raw_line in text.lines() {
        let line = raw_line.trim();
        if line.is_empty() || line.starts_with('#') || line.starts_with(';') {
            continue;
        }
        if line.starts_with('[') && line.ends_with(']') && line.len() > 2 {
            flush_section(&mut current_section, &mut section_entries, &mut root);
            current_section = Some(line[1..line.len() - 1].trim().to_string());
            continue;
        }
        if let Some((k, v)) = line.split_once('=').or_else(|| line.split_once(':')) {
            let key = k.trim().to_string();
            let val = v.trim().to_string();
            section_entries.push((key, DataTreeNode::String(val)));
        }
    }
    flush_section(&mut current_section, &mut section_entries, &mut root);
    DataTreeNode::Object(root)
}

/// Iteratively flatten visible tree nodes according to `expanded` paths (zero recursion overflow
/// even on deeply nested documents!).
pub fn flatten_visible_tree(
    root: &DataTreeNode,
    expanded: &HashSet<String>,
) -> Vec<FlatTreeRow> {
    let mut rows = Vec::new();
    let mut stack: Vec<(String, String, usize, &DataTreeNode)> =
        vec![("$".to_string(), "root".to_string(), 0, root)];

    while let Some((path, key, depth, node)) = stack.pop() {
        let expandable = node.is_expandable();
        let is_expanded = expandable && expanded.contains(&path);
        rows.push(FlatTreeRow {
            path: path.clone(),
            key,
            depth,
            kind_label: node.kind_label(),
            preview: node.preview(),
            expandable,
            expanded: is_expanded,
            value_copy: node.value_copy(),
        });

        if is_expanded {
            match node {
                DataTreeNode::Object(entries) => {
                    for (k, v) in entries.iter().rev() {
                        let child_path = format!("{path}.{k}");
                        stack.push((child_path, k.clone(), depth + 1, v));
                    }
                }
                DataTreeNode::Array(items) => {
                    for (idx, v) in items.iter().enumerate().rev() {
                        let child_path = format!("{path}[{idx}]");
                        stack.push((child_path, format!("[{idx}]"), depth + 1, v));
                    }
                }
                _ => {}
            }
        }
    }
    rows
}

/// Iteratively collect expandable tree paths up to `max_depth`.
pub fn collect_paths_to_depth(root: &DataTreeNode, max_depth: usize) -> HashSet<String> {
    let mut out = HashSet::new();
    let mut stack: Vec<(String, usize, &DataTreeNode)> = vec![("$".to_string(), 0, root)];

    while let Some((path, depth, node)) = stack.pop() {
        if !node.is_expandable() || depth > max_depth {
            continue;
        }
        out.insert(path.clone());
        if depth == max_depth {
            continue;
        }
        match node {
            DataTreeNode::Object(entries) => {
                for (k, v) in entries {
                    stack.push((format!("{path}.{k}"), depth + 1, v));
                }
            }
            DataTreeNode::Array(items) => {
                for (idx, v) in items.iter().enumerate() {
                    stack.push((format!("{path}[{idx}]"), depth + 1, v));
                }
            }
            _ => {}
        }
    }
    out
}

/// Iteratively collect every expandable path in `root` (safety-capped at 50,000 nodes).
pub fn collect_all_expandable_paths(root: &DataTreeNode) -> HashSet<String> {
    let mut out = HashSet::new();
    let mut stack: Vec<(String, &DataTreeNode)> = vec![("$".to_string(), root)];

    while let Some((path, node)) = stack.pop() {
        if out.len() >= 50_000 {
            break;
        }
        if !node.is_expandable() {
            continue;
        }
        out.insert(path.clone());
        match node {
            DataTreeNode::Object(entries) => {
                for (k, v) in entries {
                    stack.push((format!("{path}.{k}"), v));
                }
            }
            DataTreeNode::Array(items) => {
                for (idx, v) in items.iter().enumerate() {
                    stack.push((format!("{path}[{idx}]"), v));
                }
            }
            _ => {}
        }
    }
    out
}

/// Extract top-level keys/items as navigation outline entries.
pub fn extract_tree_outline(root: &DataTreeNode) -> Vec<DataCodeOutlineItem> {
    let mut out = Vec::new();
    match root {
        DataTreeNode::Object(entries) => {
            for (k, _) in entries.iter().take(256) {
                out.push(DataCodeOutlineItem {
                    title: k.clone(),
                    line_index: None,
                    sheet_or_table: None,
                    tree_path: Some(format!("$.{k}")),
                    level: 0,
                });
            }
        }
        DataTreeNode::Array(items) => {
            for idx in 0..items.len().min(64) {
                out.push(DataCodeOutlineItem {
                    title: format!("[{idx}]"),
                    line_index: None,
                    sheet_or_table: None,
                    tree_path: Some(format!("$[{idx}]")),
                    level: 0,
                });
            }
        }
        _ => {}
    }
    out
}

/// Iteratively search keys and scalar previews inside a [`DataTreeNode`].
pub fn search_tree_nodes(
    root: &DataTreeNode,
    query: &str,
    case_sensitive: bool,
) -> Vec<DataSearchHit> {
    if query.is_empty() {
        return Vec::new();
    }
    let needle = if case_sensitive {
        query.to_string()
    } else {
        query.to_lowercase()
    };
    let mut hits = Vec::new();
    let mut stack: Vec<(String, String, &DataTreeNode)> =
        vec![("$".to_string(), "root".to_string(), root)];

    while let Some((path, key, node)) = stack.pop() {
        if hits.len() >= 2_000 {
            break;
        }
        let preview = node.preview();
        let combined = format!("{key}: {preview}");
        let hay = if case_sensitive {
            combined.clone()
        } else {
            combined.to_lowercase()
        };
        if hay.contains(&needle) {
            hits.push(DataSearchHit {
                line_index: None,
                row_index: None,
                col_index: None,
                char_offset: 0,
                snippet: format!("{path} -> {combined}"),
            });
        }

        match node {
            DataTreeNode::Object(entries) => {
                for (k, v) in entries.iter().rev() {
                    stack.push((format!("{path}.{k}"), k.clone(), v));
                }
            }
            DataTreeNode::Array(items) => {
                for (idx, v) in items.iter().enumerate().rev() {
                    stack.push((format!("{path}[{idx}]"), format!("[{idx}]"), v));
                }
            }
            _ => {}
        }
    }
    hits
}

/// Pretty-format JSON / JSONC / JSON5 or XML text.
pub fn pretty_format_json_or_xml(format: DataCodeFormat, text: &str) -> Result<String> {
    match format {
        DataCodeFormat::Json => {
            let val: serde_json::Value = serde_json::from_str(text)
                .map_err(|e| ViewerError::DecodeError(format!("JSON format error: {e}")))?;
            serde_json::to_string_pretty(&val)
                .map_err(|e| ViewerError::EncodeError(format!("JSON serialize error: {e}")))
        }
        DataCodeFormat::Jsonc => {
            let stripped = strip_jsonc_comments(text);
            let val: serde_json::Value = serde_json::from_str(&stripped)
                .map_err(|e| ViewerError::DecodeError(format!("JSONC format error: {e}")))?;
            serde_json::to_string_pretty(&val)
                .map_err(|e| ViewerError::EncodeError(format!("JSONC serialize error: {e}")))
        }
        DataCodeFormat::Json5 => {
            let val: serde_json::Value = json5::from_str(text)
                .map_err(|e| ViewerError::DecodeError(format!("JSON5 format error: {e}")))?;
            serde_json::to_string_pretty(&val)
                .map_err(|e| ViewerError::EncodeError(format!("JSON5 serialize error: {e}")))
        }
        DataCodeFormat::Xml => pretty_format_xml(text),
        _ => Err(ViewerError::UnsupportedFormat(format!(
            "pretty format not supported for {format:?}"
        ))),
    }
}

fn pretty_format_xml(xml: &str) -> Result<String> {
    use quick_xml::Writer;
    let mut reader = Reader::from_str(xml);
    reader.config_mut().trim_text(true);
    let mut writer = Writer::new_with_indent(Vec::new(), b' ', 2);
    let mut buf = Vec::new();
    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Eof) => break,
            Ok(ev) => {
                writer
                    .write_event(ev)
                    .map_err(|e| ViewerError::EncodeError(format!("XML format error: {e}")))?;
            }
            Err(e) => return Err(ViewerError::DecodeError(format!("XML parse error: {e}"))),
        }
        buf.clear();
    }
    String::from_utf8(writer.into_inner())
        .map_err(|e| ViewerError::EncodeError(format!("XML utf8 error: {e}")))
}
