use std::collections::{HashMap, VecDeque};

use syntect::easy::HighlightLines;
use syntect::highlighting::{ScopeSelectors, Style, Theme, ThemeItem, ThemeSet, ThemeSettings};
use syntect::parsing::{Scope, SyntaxReference, SyntaxSet};

use crate::data_code::text::MINIFIED_LINE_CLAMP_CHARS;
use crate::sniff::DataCodeFormat;

/// Maximum highlighted lines retained per tab inside [`SyntaxHighlighter`].
pub const MAX_HIGHLIGHT_CACHE_LINES: usize = 1024;

/// Semantic syntax token category mapped cleanly onto `ViewerTheme` colors in `viewer-app`
/// (zero hardcoded hex colors inside `viewer-core` or `viewer-app`!).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum SyntaxTokenKind {
    Plain,
    Keyword,
    Type,
    StringLit,
    NumberLit,
    Comment,
    Function,
    Operator,
    Punctuation,
    Tag,
    Attribute,
}

/// Lazy visible-lines-only syntax highlighter backed by pure-Rust `syntect` (`default-fancy`,
/// ZERO C/Oniguruma dependencies) with a bounded 1024-line LRU cache.
pub struct SyntaxHighlighter {
    syntax_set: SyntaxSet,
    semantic_theme: Theme,
    cache_key: Option<String>,
    cache: HashMap<usize, Vec<(SyntaxTokenKind, String)>>,
    lru: VecDeque<usize>,
}

impl Default for SyntaxHighlighter {
    fn default() -> Self {
        Self::new()
    }
}

impl SyntaxHighlighter {
    pub fn new() -> Self {
        let syntax_set = SyntaxSet::load_defaults_newlines();
        let semantic_theme = build_semantic_theme();
        Self {
            syntax_set,
            semantic_theme,
            cache_key: None,
            cache: HashMap::new(),
            lru: VecDeque::new(),
        }
    }

    /// Clear cached lines (e.g. when closing a tab or switching formats).
    pub fn clear_cache(&mut self) {
        self.cache.clear();
        self.lru.clear();
        self.cache_key = None;
    }

    pub fn cached_lines(&self) -> usize {
        self.cache.len()
    }

    /// Highlight a single visible line for `format`, using the bounded 1024-line LRU cache.
    /// Minified lines exceeding [`MINIFIED_LINE_CLAMP_CHARS`] are safely truncated to avoid
    /// pathological regex backtracking.
    pub fn highlight_line(
        &mut self,
        doc_key: &str,
        format: DataCodeFormat,
        line_index: usize,
        line_text: &str,
    ) -> Vec<(SyntaxTokenKind, String)> {
        if self.cache_key.as_deref() != Some(doc_key) {
            self.cache.clear();
            self.lru.clear();
            self.cache_key = Some(doc_key.to_string());
        }

        if let Some(hit) = self.cache.get(&line_index) {
            let cloned = hit.clone();
            self.touch_lru(line_index);
            return cloned;
        }

        let tokens = self.tokenize_line_uncached(format, line_text);
        self.insert_cache(line_index, tokens.clone());
        tokens
    }

    fn tokenize_line_uncached(
        &self,
        format: DataCodeFormat,
        line_text: &str,
    ) -> Vec<(SyntaxTokenKind, String)> {
        if line_text.is_empty() {
            return Vec::new();
        }

        // Safely clamp minified lines (> 4000 chars) on a UTF-8 char boundary.
        let clamped_owned;
        let sample = if line_text.chars().count() > MINIFIED_LINE_CLAMP_CHARS {
            let end_byte = line_text
                .char_indices()
                .nth(MINIFIED_LINE_CLAMP_CHARS)
                .map(|(idx, _)| idx)
                .unwrap_or(line_text.len());
            clamped_owned = format!("{} ...", &line_text[..end_byte]);
            return vec![(SyntaxTokenKind::Plain, clamped_owned)];
        } else {
            line_text
        };

        let syntax: &SyntaxReference = self
            .syntax_set
            .find_syntax_by_extension(format.syntect_extension())
            .unwrap_or_else(|| self.syntax_set.find_syntax_plain_text());

        let mut hl = HighlightLines::new(syntax, &self.semantic_theme);
        let with_nl = format!("{sample}\n");
        let Ok(ranges) = hl.highlight_line(&with_nl, &self.syntax_set) else {
            return vec![(SyntaxTokenKind::Plain, sample.to_string())];
        };

        let mut out: Vec<(SyntaxTokenKind, String)> = Vec::with_capacity(ranges.len());
        for (style, slice) in ranges {
            let clean = slice.strip_suffix('\n').unwrap_or(slice);
            if clean.is_empty() {
                continue;
            }
            let kind = decode_semantic_kind(style);
            if let Some((last_kind, last_text)) = out.last_mut() {
                if *last_kind == kind {
                    last_text.push_str(clean);
                    continue;
                }
            }
            out.push((kind, clean.to_string()));
        }
        out
    }

    fn insert_cache(&mut self, line_index: usize, tokens: Vec<(SyntaxTokenKind, String)>) {
        if let std::collections::hash_map::Entry::Occupied(mut e) = self.cache.entry(line_index) {
            e.insert(tokens);
            self.touch_lru(line_index);
            return;
        }
        while self.cache.len() >= MAX_HIGHLIGHT_CACHE_LINES {
            let Some(evict) = self.lru.pop_front() else {
                break;
            };
            self.cache.remove(&evict);
        }
        self.cache.insert(line_index, tokens);
        self.lru.push_back(line_index);
    }

    fn touch_lru(&mut self, line_index: usize) {
        if let Some(pos) = self.lru.iter().position(|&k| k == line_index) {
            self.lru.remove(pos);
        }
        self.lru.push_back(line_index);
    }
}

/// Build an internal sentinel `Theme` encoding [`SyntaxTokenKind`] in the red channel (`r = 1..=10`)
/// so `syntect` classifies TextMate scopes accurately while UI layers render strictly with `ViewerTheme`.
fn build_semantic_theme() -> Theme {
    let base = ThemeSet::load_defaults()
        .themes
        .remove("base16-ocean.dark")
        .unwrap_or_default();

    let mk = |selector: &str, code: u8| -> Option<ThemeItem> {
        let scopes: ScopeSelectors = selector.parse().ok()?;
        let _ = Scope::new("source");
        Some(ThemeItem {
            scope: scopes,
            style: syntect::highlighting::StyleModifier {
                foreground: Some(syntect::highlighting::Color {
                    r: code,
                    g: 0,
                    b: 0,
                    a: 255,
                }),
                background: None,
                font_style: None,
            },
        })
    };

    let mut scopes = Vec::new();
    let specs: &[(&str, u8)] = &[
        ("comment", 5),
        ("string", 3),
        ("constant.numeric", 4),
        ("keyword, storage, constant.language", 1),
        ("entity.name.type, support.type, entity.name.class, entity.name.struct", 2),
        ("entity.name.function, support.function, variable.function", 6),
        ("keyword.operator", 7),
        ("punctuation", 8),
        ("entity.name.tag", 9),
        ("entity.other.attribute-name", 10),
    ];
    for &(sel, code) in specs {
        if let Some(item) = mk(sel, code) {
            scopes.push(item);
        }
    }

    Theme {
        name: Some("ggu-semantic".to_string()),
        author: base.author,
        settings: ThemeSettings {
            foreground: Some(syntect::highlighting::Color {
                r: 0,
                g: 0,
                b: 0,
                a: 255,
            }),
            background: Some(syntect::highlighting::Color {
                r: 0,
                g: 0,
                b: 0,
                a: 255,
            }),
            ..ThemeSettings::default()
        },
        scopes,
    }
}

fn decode_semantic_kind(style: Style) -> SyntaxTokenKind {
    match style.foreground.r {
        1 => SyntaxTokenKind::Keyword,
        2 => SyntaxTokenKind::Type,
        3 => SyntaxTokenKind::StringLit,
        4 => SyntaxTokenKind::NumberLit,
        5 => SyntaxTokenKind::Comment,
        6 => SyntaxTokenKind::Function,
        7 => SyntaxTokenKind::Operator,
        8 => SyntaxTokenKind::Punctuation,
        9 => SyntaxTokenKind::Tag,
        10 => SyntaxTokenKind::Attribute,
        _ => SyntaxTokenKind::Plain,
    }
}
