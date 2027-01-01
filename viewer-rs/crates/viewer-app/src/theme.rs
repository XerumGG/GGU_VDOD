use std::fs;
use std::path::Path;

use iced::theme::Palette;
use iced::widget::{button, container, text, text_input};
use iced::{Background, Border, Color, Shadow, Theme};
use serde::Deserialize;

/// Create a text widget with `text::Shaping::Advanced` enabled so `cosmic-text` performs full
/// Windows system-font fallback for CJK, Arabic, Hindi, Bengali, Cyrillic, and Unicode filenames.
pub fn ui_text<'a>(content: impl text::IntoFragment<'a>) -> text::Text<'a> {
    text(content).shaping(text::Shaping::Advanced)
}

/// Construct an `iced::Color` from integer 8-bit RGB channels.
#[inline]
pub const fn rgb8(r: u8, g: u8, b: u8) -> Color {
    Color {
        r: r as f32 / 255.0,
        g: g as f32 / 255.0,
        b: b as f32 / 255.0,
        a: 1.0,
    }
}

/// Construct an `iced::Color` from integer 8-bit RGBA channels.
#[inline]
pub const fn rgba8(r: u8, g: u8, b: u8, a: u8) -> Color {
    Color {
        r: r as f32 / 255.0,
        g: g as f32 / 255.0,
        b: b as f32 / 255.0,
        a: a as f32 / 255.0,
    }
}

/// Format an RGB triplet dynamically as an uppercase 6-digit hex color string.
pub fn format_rgb_hex(r: u8, g: u8, b: u8) -> String {
    format!("#{:02X}{:02X}{:02X}", r, g, b)
}

/// Convert `iced::Color` into `[f32; 4]` uniform array.
#[inline]
pub const fn color_to_vec4(c: Color) -> [f32; 4] {
    [c.r, c.g, c.b, c.a]
}

/// Return a color with replaced alpha channel.
#[inline]
pub const fn with_alpha(c: Color, alpha: f32) -> Color {
    Color { a: alpha, ..c }
}

/// Active theme tokens (10+1 contract pinned with AMEBA Studio Desktop).
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct ViewerTheme {
    pub surface_bg: Color,
    pub tab_strip_bg: Color,
    pub tab_active_bg: Color,
    pub tab_inactive_bg: Color,
    pub border: Color,
    pub text_primary: Color,
    pub text_muted: Color,
    pub accent: Color,
    pub danger: Color,
    pub checker_a: Color,
    pub checker_b: Color,
}

impl Default for ViewerTheme {
    /// Soft Rose dark default theme constructed strictly from integer RGB constants.
    fn default() -> Self {
        Self::soft_rose_dark()
    }
}

impl ViewerTheme {
    /// Soft Rose dark default palette via integer `rgb8` tuples.
    pub const fn soft_rose_dark() -> Self {
        Self {
            surface_bg: rgb8(18, 15, 19),
            tab_strip_bg: rgb8(13, 11, 14),
            tab_active_bg: rgb8(27, 22, 29),
            tab_inactive_bg: rgb8(21, 17, 23),
            border: rgb8(48, 38, 51),
            text_primary: rgb8(250, 245, 248),
            text_muted: rgb8(166, 149, 161),
            accent: rgb8(244, 63, 94),
            danger: rgb8(239, 68, 68),
            checker_a: rgb8(38, 31, 41),
            checker_b: rgb8(27, 22, 29),
        }
    }

    /// Load theme overrides from a JSON file path, falling back per-token to Soft Rose defaults.
    pub fn load_from_path(path: &Path) -> Self {
        let Ok(raw) = fs::read_to_string(path) else {
            return Self::soft_rose_dark();
        };
        Self::from_json_str(&raw)
    }

    /// Parse theme overrides from JSON text, merging over Soft Rose dark defaults.
    pub fn from_json_str(raw: &str) -> Self {
        let mut theme = Self::soft_rose_dark();
        let Ok(parsed) = serde_json::from_str::<ThemeJson>(raw) else {
            return theme;
        };

        if let Some(c) = parsed.surface_bg.as_deref().and_then(parse_hex_color) {
            theme.surface_bg = c;
        }
        if let Some(c) = parsed.tab_strip_bg.as_deref().and_then(parse_hex_color) {
            theme.tab_strip_bg = c;
        }
        if let Some(c) = parsed.tab_active_bg.as_deref().and_then(parse_hex_color) {
            theme.tab_active_bg = c;
        }
        if let Some(c) = parsed.tab_inactive_bg.as_deref().and_then(parse_hex_color) {
            theme.tab_inactive_bg = c;
        }
        if let Some(c) = parsed.border.as_deref().and_then(parse_hex_color) {
            theme.border = c;
        }
        if let Some(c) = parsed.text_primary.as_deref().and_then(parse_hex_color) {
            theme.text_primary = c;
        }
        if let Some(c) = parsed.text_muted.as_deref().and_then(parse_hex_color) {
            theme.text_muted = c;
        }
        if let Some(c) = parsed.accent.as_deref().and_then(parse_hex_color) {
            theme.accent = c;
        }
        if let Some(c) = parsed.danger.as_deref().and_then(parse_hex_color) {
            theme.danger = c;
        }
        if let Some(c) = parsed.checker_a.as_deref().and_then(parse_hex_color) {
            theme.checker_a = c;
        }
        if let Some(c) = parsed.checker_b.as_deref().and_then(parse_hex_color) {
            theme.checker_b = c;
        }

        theme
    }

    /// Build a matching `iced::Theme` from these tokens.
    pub fn to_iced_theme(self) -> Theme {
        Theme::custom(
            "GGU Viewer".to_string(),
            Palette {
                background: self.surface_bg,
                text: self.text_primary,
                primary: self.accent,
                success: rgb8(34, 197, 94),
                danger: self.danger,
            },
        )
    }

    pub fn panel_style(&self) -> container::Style {
        container::Style {
            background: Some(Background::Color(self.tab_active_bg)),
            text_color: Some(self.text_primary),
            border: Border {
                color: self.border,
                width: 1.0,
                radius: 0.0.into(),
            },
            shadow: Shadow::default(),
        }
    }

    pub fn surface_style(&self) -> container::Style {
        container::Style {
            background: Some(Background::Color(self.surface_bg)),
            text_color: Some(self.text_primary),
            border: Border::default(),
            shadow: Shadow::default(),
        }
    }

    pub fn tab_strip_style(&self) -> container::Style {
        container::Style {
            background: Some(Background::Color(self.tab_strip_bg)),
            text_color: Some(self.text_primary),
            border: Border::default(),
            shadow: Shadow::default(),
        }
    }

    pub fn card_style(&self, radius: f32) -> container::Style {
        container::Style {
            background: Some(Background::Color(self.tab_active_bg)),
            text_color: Some(self.text_primary),
            border: Border {
                color: self.border,
                width: 1.0,
                radius: radius.into(),
            },
            shadow: Shadow::default(),
        }
    }

    pub fn icon_button_style(
        &self,
        active: bool,
        danger: bool,
        status: button::Status,
    ) -> button::Style {
        let base_bg = if active {
            with_alpha(self.accent, 0.22)
        } else {
            Color::TRANSPARENT
        };
        let hover_bg = if danger {
            self.danger
        } else if active {
            with_alpha(self.accent, 0.34)
        } else {
            with_alpha(self.text_primary, 0.09)
        };
        let pressed_bg = if danger {
            with_alpha(self.danger, 0.85)
        } else {
            with_alpha(self.accent, 0.42)
        };

        let bg = match status {
            button::Status::Active => base_bg,
            button::Status::Hovered => hover_bg,
            button::Status::Pressed => pressed_bg,
            button::Status::Disabled => Color::TRANSPARENT,
        };

        let text_color = match status {
            button::Status::Disabled => with_alpha(self.text_muted, 0.45),
            button::Status::Hovered | button::Status::Pressed if danger => rgb8(255, 255, 255),
            _ if active => self.accent,
            _ => self.text_primary,
        };

        button::Style {
            background: Some(Background::Color(bg)),
            text_color,
            border: Border {
                color: if active {
                    with_alpha(self.accent, 0.55)
                } else {
                    Color::TRANSPARENT
                },
                width: if active { 1.0 } else { 0.0 },
                radius: 5.0.into(),
            },
            shadow: Shadow::default(),
        }
    }

    pub fn primary_button_style(&self, status: button::Status) -> button::Style {
        let bg = match status {
            button::Status::Active => self.accent,
            button::Status::Hovered => with_alpha(self.accent, 0.88),
            button::Status::Pressed => with_alpha(self.accent, 0.76),
            button::Status::Disabled => with_alpha(self.accent, 0.35),
        };
        button::Style {
            background: Some(Background::Color(bg)),
            text_color: rgb8(255, 255, 255),
            border: Border {
                color: Color::TRANSPARENT,
                width: 0.0,
                radius: 6.0.into(),
            },
            shadow: Shadow::default(),
        }
    }

    pub fn secondary_button_style(&self, status: button::Status) -> button::Style {
        let bg = match status {
            button::Status::Active => self.tab_inactive_bg,
            button::Status::Hovered => self.tab_active_bg,
            button::Status::Pressed => with_alpha(self.accent, 0.2),
            button::Status::Disabled => with_alpha(self.tab_inactive_bg, 0.5),
        };
        button::Style {
            background: Some(Background::Color(bg)),
            text_color: self.text_primary,
            border: Border {
                color: self.border,
                width: 1.0,
                radius: 6.0.into(),
            },
            shadow: Shadow::default(),
        }
    }

    pub fn text_input_style(&self, status: text_input::Status) -> text_input::Style {
        let border_color = match status {
            text_input::Status::Focused => self.accent,
            text_input::Status::Hovered => with_alpha(self.text_muted, 0.65),
            _ => self.border,
        };
        text_input::Style {
            background: Background::Color(self.surface_bg),
            border: Border {
                color: border_color,
                width: 1.0,
                radius: 6.0.into(),
            },
            icon: self.text_muted,
            placeholder: self.text_muted,
            value: self.text_primary,
            selection: with_alpha(self.accent, 0.35),
        }
    }
}

#[derive(Debug, Deserialize)]
struct ThemeJson {
    surface_bg: Option<String>,
    tab_strip_bg: Option<String>,
    tab_active_bg: Option<String>,
    tab_inactive_bg: Option<String>,
    border: Option<String>,
    text_primary: Option<String>,
    text_muted: Option<String>,
    accent: Option<String>,
    danger: Option<String>,
    checker_a: Option<String>,
    checker_b: Option<String>,
}

/// Dynamically parse a CSS hex color string (3, 4, 6, or 8 hex digits with optional leading `#`).
pub fn parse_hex_color(raw: &str) -> Option<Color> {
    let trimmed = raw.trim();
    let hex = trimmed.strip_prefix('#').unwrap_or(trimmed);
    let bytes = hex.as_bytes();
    match bytes.len() {
        3 => {
            let r = parse_hex_nibble(bytes[0])? * 17;
            let g = parse_hex_nibble(bytes[1])? * 17;
            let b = parse_hex_nibble(bytes[2])? * 17;
            Some(rgb8(r, g, b))
        }
        4 => {
            let r = parse_hex_nibble(bytes[0])? * 17;
            let g = parse_hex_nibble(bytes[1])? * 17;
            let b = parse_hex_nibble(bytes[2])? * 17;
            let a = parse_hex_nibble(bytes[3])? * 17;
            Some(rgba8(r, g, b, a))
        }
        6 => {
            let r = parse_hex_byte(bytes[0], bytes[1])?;
            let g = parse_hex_byte(bytes[2], bytes[3])?;
            let b = parse_hex_byte(bytes[4], bytes[5])?;
            Some(rgb8(r, g, b))
        }
        8 => {
            let r = parse_hex_byte(bytes[0], bytes[1])?;
            let g = parse_hex_byte(bytes[2], bytes[3])?;
            let b = parse_hex_byte(bytes[4], bytes[5])?;
            let a = parse_hex_byte(bytes[6], bytes[7])?;
            Some(rgba8(r, g, b, a))
        }
        _ => None,
    }
}

fn parse_hex_nibble(b: u8) -> Option<u8> {
    match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'a'..=b'f' => Some(b - b'a' + 10),
        b'A'..=b'F' => Some(b - b'A' + 10),
        _ => None,
    }
}

fn parse_hex_byte(hi: u8, lo: u8) -> Option<u8> {
    Some((parse_hex_nibble(hi)? << 4) | parse_hex_nibble(lo)?)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn soft_rose_defaults_match_contract() {
        let t = ViewerTheme::default();
        assert_eq!(t.surface_bg, rgb8(18, 15, 19));
        assert_eq!(t.tab_strip_bg, rgb8(13, 11, 14));
        assert_eq!(t.tab_active_bg, rgb8(27, 22, 29));
        assert_eq!(t.tab_inactive_bg, rgb8(21, 17, 23));
        assert_eq!(t.border, rgb8(48, 38, 51));
        assert_eq!(t.text_primary, rgb8(250, 245, 248));
        assert_eq!(t.text_muted, rgb8(166, 149, 161));
        assert_eq!(t.accent, rgb8(244, 63, 94));
        assert_eq!(t.danger, rgb8(239, 68, 68));
        assert_eq!(t.checker_a, rgb8(38, 31, 41));
        assert_eq!(t.checker_b, rgb8(27, 22, 29));
    }

    #[test]
    fn dynamic_theme_json_parsing_and_fallback() {
        let accent_str = format_rgb_hex(16, 185, 129);
        let surface_str = format_rgb_hex(10, 20, 30);
        let json = serde_json::json!({
            "surface_bg": surface_str,
            "accent": accent_str,
            "border": "not-a-color"
        })
        .to_string();

        let loaded = ViewerTheme::from_json_str(&json);
        assert_eq!(loaded.surface_bg, rgb8(10, 20, 30));
        assert_eq!(loaded.accent, rgb8(16, 185, 129));
        // Unspecified or invalid tokens fall back to Soft Rose dark defaults
        assert_eq!(loaded.border, rgb8(48, 38, 51));
        assert_eq!(loaded.checker_a, rgb8(38, 31, 41));
    }

    #[test]
    fn loads_theme_json_from_disk_file() {
        let dir = tempfile::tempdir().expect("tempdir");
        let path = dir.path().join("theme.json");
        let accent = format_rgb_hex(59, 130, 246);
        let checker = format_rgb_hex(20, 25, 30);
        let content = serde_json::json!({
            "accent": accent,
            "checker_a": checker,
        })
        .to_string();
        std::fs::write(&path, content).expect("write theme.json");

        let loaded = ViewerTheme::load_from_path(&path);
        assert_eq!(loaded.accent, rgb8(59, 130, 246));
        assert_eq!(loaded.checker_a, rgb8(20, 25, 30));
        assert_eq!(loaded.surface_bg, rgb8(18, 15, 19));
    }

    #[test]
    fn formats_hex_dynamically() {
        let s = format_rgb_hex(244, 63, 94);
        assert_eq!(s.len(), 7);
        assert!(s.starts_with('#'));
        assert_eq!(parse_hex_color(&s), Some(rgb8(244, 63, 94)));
    }
}
