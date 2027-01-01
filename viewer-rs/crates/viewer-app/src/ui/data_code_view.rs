use std::collections::HashMap;

use iced::alignment::{Horizontal, Vertical};
use iced::widget::{
    button, column, container, rich_text, row, scrollable, span, text, text_input, Space,
};
use iced::{Background, Border, Color, Element, Font, Length, Padding};
use viewer_core::{
    line_slice, CodeLang, DataCodeFormat, DataCodeLoadResult, DataCodeTabState, DataCodeViewMode,
    FlatTreeRow, MdBlock, SortDir, SyntaxTokenKind, TabId, TableSheet, DEFAULT_SQLITE_WINDOW_LIMIT,
};

use crate::i18n::{ltr_isolate, I18n};
use crate::icons;
use crate::message::Message;
use crate::state::{
    data_code_icon_bytes, data_code_line_height, syntax_token_color, visible_fixed_row_range,
    TabEntry,
};
use crate::theme::{rgb8, ui_text, with_alpha, ViewerTheme};

pub const DC_TREE_ROW_HEIGHT: f32 = 24.0;
pub const DC_TABLE_ROW_HEIGHT: f32 = 28.0;
pub const DC_TABLE_HEADER_HEIGHT: f32 = 30.0;
pub const DC_TABLE_MIN_COL_W: f32 = 132.0;

/// Stable widget ID for the virtualized Data/Code `scrollable` container (for `scroll_to` jumps).
pub fn data_code_scroll_id(tab_id: TabId) -> scrollable::Id {
    scrollable::Id::new(format!("ggu_dc_scroll_{}", tab_id.0))
}

/// Stable widget ID for the Data/Code Search input in the right drawer (`Ctrl+F`).
pub fn data_code_search_input_id() -> text_input::Id {
    text_input::Id::new("ggu_dc_search_input")
}

/// Stable widget ID for the `Go to Line` input (`Ctrl+G`).
pub fn data_code_goto_line_input_id() -> text_input::Id {
    text_input::Id::new("ggu_dc_goto_line_input")
}

/// Resolve a Markdown fenced code block info string (e.g. `"rust"`, `"python"`, `"ts,ignore"`)
/// into a [`DataCodeFormat`] for `SyntaxHighlighter`, falling back cleanly to `PlainText`.
pub fn resolve_md_code_format(lang: Option<&str>) -> DataCodeFormat {
    let Some(raw) = lang else {
        return DataCodeFormat::PlainText;
    };
    let tok = raw
        .split(|c: char| c.is_whitespace() || c == ',' || c == '{' || c == ';')
        .next()
        .unwrap_or("")
        .trim()
        .to_ascii_lowercase();
    if tok.is_empty() {
        return DataCodeFormat::PlainText;
    }
    let normalized = match tok.as_str() {
        "rust" => "rs",
        "python" | "python3" => "py",
        "javascript" | "node" => "js",
        "typescript" => "ts",
        "c++" | "cplusplus" => "cpp",
        "csharp" | "c#" => "cs",
        "shell" | "sh" | "bash" | "zsh" | "console" => "sh",
        "powershell" | "pwsh" => "ps1",
        "golang" => "go",
        "ruby" => "rb",
        "kotlin" => "kt",
        "markdown" | "md" => "md",
        "yml" | "yaml" => "yaml",
        "dockerfile" => "sh",
        other => other,
    };
    if let Some(cl) = CodeLang::from_extension(normalized) {
        return DataCodeFormat::Code(cl);
    }
    DataCodeFormat::from_extension(normalized).unwrap_or(DataCodeFormat::PlainText)
}

/// Main Data, Spreadsheet, Database & Code viewport dispatching cleanly across Code/Text,
/// Markdown/RTF, Structured Tree, Table Grid, and SQLite Schema DDL views.
#[allow(clippy::too_many_arguments)]
pub fn view_data_code_canvas<'a>(
    entry: &'a TabEntry,
    dstate: &'a DataCodeTabState,
    data: Option<&'a DataCodeLoadResult>,
    highlights: &'a HashMap<usize, Vec<(SyntaxTokenKind, String)>>,
    md_highlights: &'a HashMap<(usize, usize), Vec<(SyntaxTokenKind, String)>>,
    flat_tree_rows: &'a [FlatTreeRow],
    table_indices: &'a [usize],
    sqlite_offset: usize,
    scroll_y: f32,
    viewport_h: f32,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    if entry.data_code_loading && data.is_none() {
        return container(
            row![
                icons::icon(data_code_icon_bytes(dstate.format), 18.0, theme.accent),
                ui_text(i18n.t("dc_loading"))
                    .size(13)
                    .color(theme.text_muted),
            ]
            .spacing(10)
            .align_y(Vertical::Center),
        )
        .width(Length::Fill)
        .height(Length::Fill)
        .center_x(Length::Fill)
        .center_y(Length::Fill)
        .style(move |_t| theme.surface_style())
        .into();
    }

    if let Some(err) = entry.error.as_deref() {
        if data.is_none() {
            return container(
                column![
                    icons::icon(icons::ALERT, 32.0, theme.danger),
                    ui_text(i18n.t("dc_load_failed"))
                        .size(16)
                        .color(theme.text_primary),
                    ui_text(ltr_isolate(err)).size(12).color(theme.text_muted),
                ]
                .spacing(8)
                .align_x(Horizontal::Center)
                .padding(24),
            )
            .width(Length::Fill)
            .height(Length::Fill)
            .center_x(Length::Fill)
            .center_y(Length::Fill)
            .style(move |_t| theme.surface_style())
            .into();
        }
    }

    let Some(loaded) = data else {
        return container(Space::new(Length::Fill, Length::Fill))
            .width(Length::Fill)
            .height(Length::Fill)
            .style(move |_t| theme.surface_style())
            .into();
    };

    let mut banner_col: Vec<Element<'a, Message>> = Vec::with_capacity(2);
    if loaded.metadata.is_truncated && !loaded.format.is_sqlite() {
        banner_col.push(info_strip(
            icons::ALERT,
            i18n.t("dc_truncated_banner"),
            with_alpha(rgb8(245, 158, 11), 0.14),
            rgb8(245, 158, 11),
            theme,
        ));
    }
    if let Some(note) = entry.data_code_parse_note.as_deref() {
        banner_col.push(info_strip(
            icons::ALERT,
            note,
            with_alpha(theme.danger, 0.14),
            theme.danger,
            theme,
        ));
    }

    let main_view: Element<'a, Message> = match dstate.view_mode {
        DataCodeViewMode::Raw => view_code_lines(
            entry.meta.id,
            loaded,
            dstate,
            highlights,
            scroll_y,
            viewport_h,
            theme,
            i18n,
        ),
        DataCodeViewMode::Schema => {
            if loaded.format.is_sqlite() {
                view_sqlite_schema(entry.meta.id, loaded, dstate, highlights, scroll_y, viewport_h, theme, i18n)
            } else {
                view_code_lines(
                    entry.meta.id,
                    loaded,
                    dstate,
                    highlights,
                    scroll_y,
                    viewport_h,
                    theme,
                    i18n,
                )
            }
        }
        DataCodeViewMode::Primary => {
            if loaded.format.is_markdown() {
                if let Some(md) = loaded.markdown.as_ref() {
                    view_markdown_document(entry.meta.id, md, md_highlights, dstate, theme, i18n)
                } else {
                    view_code_lines(
                        entry.meta.id,
                        loaded,
                        dstate,
                        highlights,
                        scroll_y,
                        viewport_h,
                        theme,
                        i18n,
                    )
                }
            } else if loaded.format == DataCodeFormat::Rtf {
                view_rtf_document(entry.meta.id, loaded, dstate, theme)
            } else if loaded.format.is_tree_format() && loaded.tree.is_some() {
                view_structured_tree(
                    entry.meta.id,
                    flat_tree_rows,
                    dstate,
                    scroll_y,
                    viewport_h,
                    theme,
                    i18n,
                )
            } else if loaded.format.is_tabular() && !loaded.sheets.is_empty() {
                let sheet = resolve_active_sheet(loaded, dstate.selected_sheet_or_table.as_deref());
                view_table_grid(
                    entry.meta.id,
                    sheet,
                    loaded.format,
                    dstate,
                    table_indices,
                    sqlite_offset,
                    scroll_y,
                    viewport_h,
                    theme,
                    i18n,
                )
            } else {
                view_code_lines(
                    entry.meta.id,
                    loaded,
                    dstate,
                    highlights,
                    scroll_y,
                    viewport_h,
                    theme,
                    i18n,
                )
            }
        }
    };

    banner_col.push(main_view);
    column(banner_col)
        .width(Length::Fill)
        .height(Length::Fill)
        .into()
}

pub fn resolve_active_sheet<'a>(
    loaded: &'a DataCodeLoadResult,
    selected_name: Option<&str>,
) -> &'a TableSheet {
    if let Some(name) = selected_name {
        if let Some(found) = loaded.sheets.iter().find(|s| s.name == name) {
            return found;
        }
    }
    &loaded.sheets[0]
}

fn info_strip<'a>(
    icon_bytes: &'static [u8],
    msg: &'a str,
    bg: Color,
    fg: Color,
    theme: ViewerTheme,
) -> Element<'a, Message> {
    container(
        row![
            icons::icon(icon_bytes, 13.0, fg),
            ui_text(msg)
                .size(11)
                .wrapping(text::Wrapping::None)
                .color(theme.text_primary),
        ]
        .spacing(8)
        .align_y(Vertical::Center)
        .padding([4, 12]),
    )
    .width(Length::Fill)
    .style(move |_t| container::Style {
        background: Some(Background::Color(bg)),
        border: Border {
            color: with_alpha(fg, 0.35),
            width: 1.0,
            radius: 0.0.into(),
        },
        ..Default::default()
    })
    .into()
}

#[allow(clippy::too_many_arguments)]
fn view_code_lines<'a>(
    tab_id: TabId,
    loaded: &'a DataCodeLoadResult,
    dstate: &'a DataCodeTabState,
    highlights: &'a HashMap<usize, Vec<(SyntaxTokenKind, String)>>,
    scroll_y: f32,
    viewport_h: f32,
    theme: ViewerTheme,
    _i18n: &'a I18n,
) -> Element<'a, Message> {
    let total_lines = loaded.line_starts.len();
    let line_h = data_code_line_height(dstate.font_scale);
    let font_size = (13.0 * dstate.font_scale.clamp(0.7, 2.0)).round();
    let gutter_digits = total_lines.max(1).to_string().len().max(3);
    let gutter_w = ((gutter_digits as f32) * font_size * 0.65 + 22.0).max(48.0);

    let active_hit_line = dstate
        .search_hits
        .get(dstate.active_hit)
        .and_then(|h| h.line_index);
    let search_hit_lines: Option<usize> = active_hit_line;

    // When line wrapping is enabled on moderate files, clamp virtualized window slightly wider
    let overscan = if dstate.wrap_lines { 4 } else { 8 };
    let (start, end) = visible_fixed_row_range(total_lines, line_h, scroll_y, viewport_h, overscan);

    let top_h = (start as f32) * line_h;
    let bottom_h = (total_lines.saturating_sub(end) as f32) * line_h;

    let mut stack_items: Vec<Element<'a, Message>> = Vec::with_capacity((end - start) + 2);
    if top_h > 0.5 {
        stack_items.push(Space::with_height(Length::Fixed(top_h)).into());
    }

    let hit_bg = with_alpha(theme.accent, 0.22);
    let gutter_bg = with_alpha(theme.tab_strip_bg, 0.65);

    for line_idx in start..end {
        let is_active_hit = search_hit_lines == Some(line_idx);
        let raw_line = line_slice(&loaded.text, &loaded.line_starts, line_idx);
        let num_el = container(
            ui_text(ltr_isolate(&format!("{}", line_idx + 1)))
                .font(Font::MONOSPACE)
                .size((font_size - 1.5).max(10.0))
                .wrapping(text::Wrapping::None)
                .color(if is_active_hit {
                    theme.accent
                } else {
                    with_alpha(theme.text_muted, 0.78)
                }),
        )
        .width(Length::Fixed(gutter_w))
        .align_x(Horizontal::Right)
        .padding(Padding {
            top: 0.0,
            right: 10.0,
            bottom: 0.0,
            left: 4.0,
        })
        .style(move |_t| container::Style {
            background: Some(Background::Color(gutter_bg)),
            ..Default::default()
        });

        let code_content: Element<'a, Message> = if let Some(tokens) = highlights.get(&line_idx) {
            if tokens.is_empty() {
                ui_text(" ")
                    .font(Font::MONOSPACE)
                    .size(font_size)
                    .into()
            } else {
                let mut spans = Vec::with_capacity(tokens.len());
                for (kind, seg) in tokens {
                    let color = syntax_token_color(*kind, theme);
                    spans.push(
                        span(seg.clone())
                            .color(color)
                            .font(Font::MONOSPACE)
                            .size(font_size),
                    );
                }
                let rt = rich_text(spans).wrapping(if dstate.wrap_lines {
                    text::Wrapping::WordOrGlyph
                } else {
                    text::Wrapping::None
                });
                container(rt)
                    .width(if dstate.wrap_lines {
                        Length::Fill
                    } else {
                        Length::Shrink
                    })
                    .clip(!dstate.wrap_lines)
                    .padding([0, 12])
                    .into()
            }
        } else {
            let clamped = if raw_line.len() > 2000 {
                let end_b = raw_line
                    .char_indices()
                    .nth(2000)
                    .map(|(i, _)| i)
                    .unwrap_or(raw_line.len());
                &raw_line[..end_b]
            } else {
                raw_line
            };
            container(
                ui_text(if clamped.is_empty() { " " } else { clamped })
                    .font(Font::MONOSPACE)
                    .size(font_size)
                    .wrapping(if dstate.wrap_lines {
                        text::Wrapping::WordOrGlyph
                    } else {
                        text::Wrapping::None
                    })
                    .color(theme.text_primary),
            )
            .width(if dstate.wrap_lines {
                Length::Fill
            } else {
                Length::Shrink
            })
            .clip(!dstate.wrap_lines)
            .padding([0, 12])
            .into()
        };

        let line_row = row![num_el, code_content]
            .align_y(Vertical::Center)
            .width(Length::Fill);

        stack_items.push(
            container(line_row)
                .width(Length::Fill)
                .height(if dstate.wrap_lines {
                    Length::Shrink
                } else {
                    Length::Fixed(line_h)
                })
                .clip(!dstate.wrap_lines)
                .style(move |_t| container::Style {
                    background: is_active_hit.then_some(Background::Color(hit_bg)),
                    ..Default::default()
                })
                .into(),
        );
    }

    if bottom_h > 0.5 {
        stack_items.push(Space::with_height(Length::Fixed(bottom_h)).into());
    }

    let inner = column(stack_items).spacing(0).width(Length::Fill);
    let scroll = if dstate.wrap_lines {
        scrollable(inner)
            .id(data_code_scroll_id(tab_id))
            .on_scroll(|vp| Message::DataCodeScrolled(vp.absolute_offset().y, vp.bounds().height))
            .width(Length::Fill)
            .height(Length::Fill)
    } else {
        scrollable(container(inner).width(Length::Fill))
            .id(data_code_scroll_id(tab_id))
            .direction(scrollable::Direction::Both {
                vertical: scrollable::Scrollbar::default(),
                horizontal: scrollable::Scrollbar::default(),
            })
            .on_scroll(|vp| Message::DataCodeScrolled(vp.absolute_offset().y, vp.bounds().height))
            .width(Length::Fill)
            .height(Length::Fill)
    };

    container(scroll)
        .width(Length::Fill)
        .height(Length::Fill)
        .style(move |_t| theme.surface_style())
        .into()
}

#[allow(clippy::too_many_arguments)]
fn view_sqlite_schema<'a>(
    tab_id: TabId,
    loaded: &'a DataCodeLoadResult,
    dstate: &'a DataCodeTabState,
    highlights: &'a HashMap<usize, Vec<(SyntaxTokenKind, String)>>,
    scroll_y: f32,
    viewport_h: f32,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let mut header_items: Vec<Element<'a, Message>> = Vec::new();
    if let Some(info) = loaded.sqlite_info.as_ref() {
        header_items.push(
            container(
                row![
                    icons::icon(icons::DATABASE, 14.0, theme.accent),
                    ui_text(format!(
                        "{}: {}  |  {}: {} B  |  {}: {}",
                        i18n.t("dc_tables"),
                        info.tables.len(),
                        i18n.t("dc_page_size"),
                        info.page_size,
                        i18n.t("dc_encoding"),
                        info.encoding
                    ))
                    .size(11)
                    .wrapping(text::Wrapping::None)
                    .color(theme.text_muted),
                ]
                .spacing(8)
                .align_y(Vertical::Center)
                .padding([6, 12]),
            )
            .width(Length::Fill)
            .style(move |_t| container::Style {
                background: Some(Background::Color(theme.tab_inactive_bg)),
                border: Border {
                    color: theme.border,
                    width: 1.0,
                    radius: 0.0.into(),
                },
                ..Default::default()
            })
            .into(),
        );
    }
    header_items.push(view_code_lines(
        tab_id,
        loaded,
        dstate,
        highlights,
        scroll_y,
        viewport_h,
        theme,
        i18n,
    ));
    column(header_items)
        .width(Length::Fill)
        .height(Length::Fill)
        .into()
}

fn view_markdown_document<'a>(
    tab_id: TabId,
    md: &'a viewer_core::MdDocument,
    md_highlights: &'a HashMap<(usize, usize), Vec<(SyntaxTokenKind, String)>>,
    dstate: &'a DataCodeTabState,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let scale = dstate.font_scale.clamp(0.7, 2.0);
    let mut blocks: Vec<Element<'a, Message>> = Vec::with_capacity(md.blocks.len().max(1));

    if md.blocks.is_empty() {
        blocks.push(
            ui_text(i18n.t("dc_empty_file"))
                .size(13.0 * scale)
                .color(theme.text_muted)
                .into(),
        );
    }

    for (b_idx, block) in md.blocks.iter().enumerate() {
        let is_hit = dstate
            .search_hits
            .get(dstate.active_hit)
            .and_then(|h| h.line_index)
            == Some(b_idx);
        let hit_border = if is_hit { theme.accent } else { Color::TRANSPARENT };

        let el: Element<'a, Message> = match block {
            MdBlock::Heading { level, text: htext } => {
                let sz = match level {
                    1 => 26.0,
                    2 => 21.0,
                    3 => 17.0,
                    4 => 15.0,
                    _ => 13.5,
                } * scale;
                container(
                    column![
                        ui_text(htext.as_str()).size(sz).color(theme.text_primary),
                        container(Space::with_height(Length::Fixed(if *level <= 2 { 1.0 } else { 0.0 })))
                            .width(Length::Fill)
                            .style(move |_t| container::Style {
                                background: Some(Background::Color(with_alpha(theme.border, 0.8))),
                                ..Default::default()
                            }),
                    ]
                    .spacing(4),
                )
                .padding(Padding {
                    top: if *level == 1 { 8.0 } else { 6.0 },
                    right: 0.0,
                    bottom: 2.0,
                    left: 0.0,
                })
                .into()
            }
            MdBlock::Paragraph(p) => ui_text(p.as_str())
                .size(13.5 * scale)
                .color(theme.text_primary)
                .into(),
            MdBlock::ListItem {
                ordered,
                index,
                text: item_text,
            } => {
                let marker = if *ordered {
                    format!("{index}.")
                } else {
                    "-".to_string()
                };
                row![
                    ui_text(marker)
                        .size(13.0 * scale)
                        .color(theme.accent)
                        .width(Length::Fixed(24.0)),
                    ui_text(item_text.as_str())
                        .size(13.5 * scale)
                        .color(theme.text_primary)
                        .width(Length::Fill),
                ]
                .spacing(4)
                .align_y(Vertical::Top)
                .into()
            }
            MdBlock::Blockquote(q) => container(
                ui_text(q.as_str())
                    .size(13.0 * scale)
                    .color(theme.text_muted),
            )
            .width(Length::Fill)
            .padding(Padding {
                top: 6.0,
                right: 12.0,
                bottom: 6.0,
                left: 14.0,
            })
            .style(move |_t| container::Style {
                background: Some(Background::Color(with_alpha(theme.tab_active_bg, 0.7))),
                border: Border {
                    color: with_alpha(theme.accent, 0.7),
                    width: 2.0,
                    radius: 4.0.into(),
                },
                ..Default::default()
            })
            .into(),
            MdBlock::CodeBlock { lang, code } => {
                let mut cb_items: Vec<Element<'a, Message>> = Vec::with_capacity(2);
                let header_lbl = lang.as_deref().unwrap_or("code").to_string();
                let copy_code = code.clone();
                cb_items.push(
                    row![
                        ui_text(ltr_isolate(&header_lbl))
                            .size(10)
                            .wrapping(text::Wrapping::None)
                            .color(theme.text_muted)
                            .width(Length::Fill),
                        button(
                            row![
                                icons::icon(icons::COPY, 11.0, theme.text_muted),
                                ui_text(i18n.t("dc_copy"))
                                    .size(10)
                                    .wrapping(text::Wrapping::None)
                                    .color(theme.text_muted),
                            ]
                            .spacing(4)
                            .align_y(Vertical::Center),
                        )
                        .padding([2, 6])
                        .style(move |_t, status| theme.icon_button_style(false, false, status))
                        .on_press(Message::CopyText(copy_code)),
                    ]
                    .align_y(Vertical::Center)
                    .padding([4, 10])
                    .into(),
                );
                let code_font_sz = 12.0 * scale;
                let mut code_lines_col: Vec<Element<'a, Message>> = Vec::new();
                for (l_idx, line) in code.lines().enumerate().take(200) {
                    if let Some(tokens) = md_highlights.get(&(b_idx, l_idx)) {
                        if tokens.is_empty() {
                            code_lines_col.push(
                                ui_text(" ")
                                    .font(Font::MONOSPACE)
                                    .size(code_font_sz)
                                    .into(),
                            );
                        } else {
                            let mut spans = Vec::with_capacity(tokens.len());
                            for (kind, seg) in tokens {
                                let color = syntax_token_color(*kind, theme);
                                spans.push(
                                    span(seg.clone())
                                        .color(color)
                                        .font(Font::MONOSPACE)
                                        .size(code_font_sz),
                                );
                            }
                            code_lines_col.push(
                                rich_text(spans)
                                    .wrapping(text::Wrapping::WordOrGlyph)
                                    .into(),
                            );
                        }
                    } else {
                        code_lines_col.push(
                            ui_text(if line.is_empty() { " " } else { line })
                                .font(Font::MONOSPACE)
                                .size(code_font_sz)
                                .color(theme.text_primary)
                                .into(),
                        );
                    }
                }
                if code_lines_col.is_empty() {
                    code_lines_col.push(
                        ui_text(" ")
                            .font(Font::MONOSPACE)
                            .size(code_font_sz)
                            .into(),
                    );
                }
                cb_items.push(
                    container(column(code_lines_col).spacing(1).width(Length::Fill))
                        .width(Length::Fill)
                        .padding(Padding {
                            top: 2.0,
                            right: 10.0,
                            bottom: 10.0,
                            left: 10.0,
                        })
                        .into(),
                );
                container(column(cb_items).spacing(2))
                    .width(Length::Fill)
                    .style(move |_t| container::Style {
                        background: Some(Background::Color(theme.tab_strip_bg)),
                        border: Border {
                            color: theme.border,
                            width: 1.0,
                            radius: 6.0.into(),
                        },
                        ..Default::default()
                    })
                    .into()
            }
            MdBlock::Table { headers, rows } => {
                let mut tbl_rows: Vec<Element<'a, Message>> = Vec::with_capacity(rows.len() + 1);
                if !headers.is_empty() {
                    let hdr_cells: Vec<Element<'a, Message>> = headers
                        .iter()
                        .map(|h| {
                            container(
                                ui_text(h.as_str())
                                    .size(12.0 * scale)
                                    .color(theme.text_primary),
                            )
                            .width(Length::FillPortion(1))
                            .padding([6, 8])
                            .into()
                        })
                        .collect();
                    tbl_rows.push(
                        container(row(hdr_cells).spacing(0))
                            .width(Length::Fill)
                            .style(move |_t| container::Style {
                                background: Some(Background::Color(theme.tab_inactive_bg)),
                                border: Border {
                                    color: theme.border,
                                    width: 1.0,
                                    radius: 0.0.into(),
                                },
                                ..Default::default()
                            })
                            .into(),
                    );
                }
                for (r_i, r) in rows.iter().enumerate() {
                    let cells: Vec<Element<'a, Message>> = r
                        .iter()
                        .map(|c| {
                            container(
                                ui_text(c.as_str())
                                    .size(12.0 * scale)
                                    .color(theme.text_primary),
                            )
                            .width(Length::FillPortion(1))
                            .padding([5, 8])
                            .into()
                        })
                        .collect();
                    let zebra = r_i % 2 == 1;
                    tbl_rows.push(
                        container(row(cells).spacing(0))
                            .width(Length::Fill)
                            .style(move |_t| container::Style {
                                background: zebra
                                    .then_some(Background::Color(with_alpha(theme.tab_active_bg, 0.45))),
                                border: Border {
                                    color: with_alpha(theme.border, 0.6),
                                    width: 1.0,
                                    radius: 0.0.into(),
                                },
                                ..Default::default()
                            })
                            .into(),
                    );
                }
                container(column(tbl_rows).spacing(0))
                    .width(Length::Fill)
                    .style(move |_t| container::Style {
                        border: Border {
                            color: theme.border,
                            width: 1.0,
                            radius: 6.0.into(),
                        },
                        ..Default::default()
                    })
                    .into()
            }
            MdBlock::Rule => container(Space::with_height(Length::Fixed(1.0)))
                .width(Length::Fill)
                .style(move |_t| container::Style {
                    background: Some(Background::Color(theme.border)),
                    ..Default::default()
                })
                .into(),
        };

        blocks.push(
            container(el)
                .width(Length::Fill)
                .padding([2, 4])
                .style(move |_t| container::Style {
                    border: Border {
                        color: hit_border,
                        width: if is_hit { 1.0 } else { 0.0 },
                        radius: 4.0.into(),
                    },
                    ..Default::default()
                })
                .into(),
        );
    }

    let centered = container(column(blocks).spacing(10).padding(Padding {
        top: 24.0,
        right: 32.0,
        bottom: 48.0,
        left: 32.0,
    }))
    .max_width(840.0)
    .width(Length::Fill);

    let scroll = scrollable(
        container(centered)
            .width(Length::Fill)
            .align_x(Horizontal::Center),
    )
    .id(data_code_scroll_id(tab_id))
    .on_scroll(|vp| Message::DataCodeScrolled(vp.absolute_offset().y, vp.bounds().height))
    .width(Length::Fill)
    .height(Length::Fill);

    container(scroll)
        .width(Length::Fill)
        .height(Length::Fill)
        .style(move |_t| theme.surface_style())
        .into()
}

fn view_rtf_document<'a>(
    tab_id: TabId,
    loaded: &'a DataCodeLoadResult,
    dstate: &'a DataCodeTabState,
    theme: ViewerTheme,
) -> Element<'a, Message> {
    let scale = dstate.font_scale.clamp(0.7, 2.0);
    let centered = container(
        ui_text(loaded.text.as_str())
            .size(13.5 * scale)
            .color(theme.text_primary),
    )
    .max_width(840.0)
    .width(Length::Fill)
    .padding([24, 32]);

    container(
        scrollable(
            container(centered)
                .width(Length::Fill)
                .align_x(Horizontal::Center),
        )
        .id(data_code_scroll_id(tab_id))
        .on_scroll(|vp| Message::DataCodeScrolled(vp.absolute_offset().y, vp.bounds().height))
        .width(Length::Fill)
        .height(Length::Fill),
    )
    .width(Length::Fill)
    .height(Length::Fill)
    .style(move |_t| theme.surface_style())
    .into()
}

fn view_structured_tree<'a>(
    tab_id: TabId,
    rows: &'a [FlatTreeRow],
    dstate: &'a DataCodeTabState,
    scroll_y: f32,
    viewport_h: f32,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    if rows.is_empty() {
        return container(
            ui_text(i18n.t("dc_empty_file"))
                .size(13)
                .color(theme.text_muted),
        )
        .width(Length::Fill)
        .height(Length::Fill)
        .center_x(Length::Fill)
        .center_y(Length::Fill)
        .style(move |_t| theme.surface_style())
        .into();
    }

    let (start, end) = visible_fixed_row_range(rows.len(), DC_TREE_ROW_HEIGHT, scroll_y, viewport_h, 6);
    let top_h = (start as f32) * DC_TREE_ROW_HEIGHT;
    let bottom_h = (rows.len().saturating_sub(end) as f32) * DC_TREE_ROW_HEIGHT;

    let active_hit_line = dstate
        .search_hits
        .get(dstate.active_hit)
        .and_then(|h| h.line_index);
    let hit_bg = with_alpha(theme.accent, 0.2);

    let mut items: Vec<Element<'a, Message>> = Vec::with_capacity((end - start) + 2);
    if top_h > 0.5 {
        items.push(Space::with_height(Length::Fixed(top_h)).into());
    }

    for (idx, r) in rows.iter().enumerate().skip(start).take(end - start) {
        let indent = (r.depth.min(20) as f32) * 16.0;
        let is_hit = active_hit_line == Some(idx);

        let toggle_el: Element<'a, Message> = if r.expandable {
            let icon_bytes = if r.expanded {
                icons::CHEVRON_DOWN
            } else {
                icons::STEP_NEXT
            };
            button(
                container(icons::icon(icon_bytes, 11.0, theme.text_muted))
                    .center_x(Length::Fill)
                    .center_y(Length::Fill),
            )
            .width(Length::Fixed(18.0))
            .height(Length::Fixed(18.0))
            .padding(0)
            .style(move |_t, status| theme.icon_button_style(false, false, status))
            .on_press(Message::DataCodeToggleTreePath(r.path.clone()))
            .into()
        } else {
            Space::with_width(Length::Fixed(18.0)).into()
        };

        let val_kind = match r.kind_label {
            "string" => SyntaxTokenKind::StringLit,
            "number" => SyntaxTokenKind::NumberLit,
            "bool" => SyntaxTokenKind::Keyword,
            "null" => SyntaxTokenKind::Comment,
            "object" | "array" => SyntaxTokenKind::Type,
            _ => SyntaxTokenKind::Plain,
        };
        let val_color = syntax_token_color(val_kind, theme);
        let key_color = syntax_token_color(SyntaxTokenKind::Attribute, theme);
        let copy_payload = format!("{} = {}", r.path, r.value_copy);

        let row_btn = button(
            row![
                Space::with_width(Length::Fixed(indent)),
                toggle_el,
                ui_text(ltr_isolate(&r.key))
                    .font(Font::MONOSPACE)
                    .size(12)
                    .wrapping(text::Wrapping::None)
                    .color(key_color),
                ui_text(":")
                    .font(Font::MONOSPACE)
                    .size(12)
                    .wrapping(text::Wrapping::None)
                    .color(theme.text_muted),
                ui_text(ltr_isolate(&r.preview))
                    .font(Font::MONOSPACE)
                    .size(12)
                    .wrapping(text::Wrapping::None)
                    .color(val_color)
                    .width(Length::Fill),
                container(
                    ui_text(r.kind_label)
                        .size(9)
                        .wrapping(text::Wrapping::None)
                        .color(theme.text_muted),
                )
                .padding([1, 5])
                .style(move |_t| container::Style {
                    background: Some(Background::Color(with_alpha(theme.tab_inactive_bg, 0.9))),
                    border: Border {
                        color: with_alpha(theme.border, 0.7),
                        width: 1.0,
                        radius: 4.0.into(),
                    },
                    ..Default::default()
                }),
            ]
            .spacing(5)
            .align_y(Vertical::Center)
            .width(Length::Fill),
        )
        .width(Length::Fill)
        .height(Length::Fixed(DC_TREE_ROW_HEIGHT))
        .padding([0, 8])
        .style(move |_t, status| {
            let mut st = theme.icon_button_style(false, false, status);
            if is_hit {
                st.background = Some(Background::Color(hit_bg));
            }
            st
        })
        .on_press(Message::CopyText(copy_payload));

        items.push(container(row_btn).clip(true).width(Length::Fill).into());
    }

    if bottom_h > 0.5 {
        items.push(Space::with_height(Length::Fixed(bottom_h)).into());
    }

    container(
        scrollable(column(items).spacing(0).width(Length::Fill))
            .id(data_code_scroll_id(tab_id))
            .on_scroll(|vp| Message::DataCodeScrolled(vp.absolute_offset().y, vp.bounds().height))
            .width(Length::Fill)
            .height(Length::Fill),
    )
    .width(Length::Fill)
    .height(Length::Fill)
    .style(move |_t| theme.surface_style())
    .into()
}

#[allow(clippy::too_many_arguments)]
fn view_table_grid<'a>(
    tab_id: TabId,
    sheet: &'a TableSheet,
    format: DataCodeFormat,
    dstate: &'a DataCodeTabState,
    table_indices: &'a [usize],
    sqlite_offset: usize,
    scroll_y: f32,
    viewport_h: f32,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let col_count = sheet.headers.len().max(1);
    let row_num_w = 58.0;
    let total_table_w = row_num_w + (col_count as f32) * DC_TABLE_MIN_COL_W;
    let total_visible_rows = table_indices.len();

    // Sticky column header row (clickable for Asc / Desc / None sort)
    let mut header_cells: Vec<Element<'a, Message>> = Vec::with_capacity(col_count + 1);
    header_cells.push(
        container(
            ui_text("#")
                .size(11)
                .wrapping(text::Wrapping::None)
                .color(theme.text_muted),
        )
        .width(Length::Fixed(row_num_w))
        .height(Length::Fixed(DC_TABLE_HEADER_HEIGHT))
        .align_x(Horizontal::Right)
        .align_y(Vertical::Center)
        .padding([0, 8])
        .style(move |_t| container::Style {
            background: Some(Background::Color(theme.tab_strip_bg)),
            border: Border {
                color: theme.border,
                width: 1.0,
                radius: 0.0.into(),
            },
            ..Default::default()
        })
        .into(),
    );

    for (c_idx, h_name) in sheet.headers.iter().enumerate() {
        let is_sorted = dstate.sort_col == Some(c_idx) && dstate.sort_dir != SortDir::None;
        let sort_tag = if is_sorted {
            match dstate.sort_dir {
                SortDir::Asc => " [A-Z]",
                SortDir::Desc => " [Z-A]",
                SortDir::None => "",
            }
        } else {
            ""
        };
        let label = format!("{h_name}{sort_tag}");
        header_cells.push(
            button(
                container(
                    ui_text(ltr_isolate(&label))
                        .size(11)
                        .wrapping(text::Wrapping::None)
                        .color(if is_sorted {
                            theme.accent
                        } else {
                            theme.text_primary
                        }),
                )
                .width(Length::Fill)
                .clip(true)
                .align_y(Vertical::Center),
            )
            .width(Length::Fixed(DC_TABLE_MIN_COL_W))
            .height(Length::Fixed(DC_TABLE_HEADER_HEIGHT))
            .padding([0, 8])
            .style(move |_t, status| {
                let mut st = theme.icon_button_style(is_sorted, false, status);
                st.border = Border {
                    color: theme.border,
                    width: 1.0,
                    radius: 0.0.into(),
                };
                if !is_sorted {
                    st.background = Some(Background::Color(theme.tab_strip_bg));
                }
                st
            })
            .on_press(Message::DataCodeSortColumn(c_idx))
            .into(),
        );
    }

    let (start, end) =
        visible_fixed_row_range(total_visible_rows, DC_TABLE_ROW_HEIGHT, scroll_y, viewport_h, 6);
    let top_h = (start as f32) * DC_TABLE_ROW_HEIGHT;
    let bottom_h = (total_visible_rows.saturating_sub(end) as f32) * DC_TABLE_ROW_HEIGHT;

    let mut body_rows: Vec<Element<'a, Message>> = Vec::with_capacity((end - start) + 2);
    if top_h > 0.5 {
        body_rows.push(Space::with_height(Length::Fixed(top_h)).into());
    }

    let sel_bg = with_alpha(theme.accent, 0.24);
    let zebra_bg = with_alpha(theme.tab_active_bg, 0.48);

    for (display_idx, &src_row_idx) in table_indices
        .iter()
        .enumerate()
        .skip(start)
        .take(end - start)
    {
        let Some(row_data) = sheet.rows.get(src_row_idx) else {
            continue;
        };
        let row_num = if format.is_sqlite() {
            sqlite_offset + display_idx + 1
        } else {
            src_row_idx + 1
        };
        let zebra = display_idx % 2 == 1;

        let mut cells: Vec<Element<'a, Message>> = Vec::with_capacity(col_count + 1);
        cells.push(
            container(
                ui_text(ltr_isolate(&format!("{row_num}")))
                    .font(Font::MONOSPACE)
                    .size(11)
                    .wrapping(text::Wrapping::None)
                    .color(theme.text_muted),
            )
            .width(Length::Fixed(row_num_w))
            .height(Length::Fixed(DC_TABLE_ROW_HEIGHT))
            .align_x(Horizontal::Right)
            .align_y(Vertical::Center)
            .padding([0, 8])
            .style(move |_t| container::Style {
                background: Some(Background::Color(with_alpha(theme.tab_strip_bg, 0.65))),
                border: Border {
                    color: with_alpha(theme.border, 0.45),
                    width: 1.0,
                    radius: 0.0.into(),
                },
                ..Default::default()
            })
            .into(),
        );

        for c_idx in 0..sheet.headers.len() {
            let val = row_data.get(c_idx).map(String::as_str).unwrap_or("");
            let is_sel = dstate.selected_cell == Some((src_row_idx, c_idx));
            let cell_bg = if is_sel {
                Some(Background::Color(sel_bg))
            } else if zebra {
                Some(Background::Color(zebra_bg))
            } else {
                None
            };
            let cell_border = Border {
                color: if is_sel {
                    theme.accent
                } else {
                    with_alpha(theme.border, 0.35)
                },
                width: 1.0,
                radius: 0.0.into(),
            };
            cells.push(
                button(
                    container(
                        ui_text(ltr_isolate(val))
                            .size(11.5)
                            .wrapping(text::Wrapping::None)
                            .color(theme.text_primary),
                    )
                    .width(Length::Fill)
                    .clip(true)
                    .align_y(Vertical::Center),
                )
                .width(Length::Fixed(DC_TABLE_MIN_COL_W))
                .height(Length::Fixed(DC_TABLE_ROW_HEIGHT))
                .padding([0, 8])
                .style(move |_t, _status| iced::widget::button::Style {
                    background: cell_bg,
                    text_color: theme.text_primary,
                    border: cell_border,
                    ..Default::default()
                })
                .on_press(Message::DataCodeSelectCell(Some((src_row_idx, c_idx))))
                .into(),
            );
        }

        body_rows.push(row(cells).spacing(0).into());
    }

    if bottom_h > 0.5 {
        body_rows.push(Space::with_height(Length::Fixed(bottom_h)).into());
    }

    let grid_scroll = scrollable(
        column![
            row(header_cells).spacing(0),
            scrollable(column(body_rows).spacing(0))
                .id(data_code_scroll_id(tab_id))
                .on_scroll(|vp| {
                    Message::DataCodeScrolled(vp.absolute_offset().y, vp.bounds().height)
                })
                .height(Length::Fill),
        ]
        .width(Length::Fixed(total_table_w))
        .height(Length::Fill),
    )
    .direction(scrollable::Direction::Horizontal(
        scrollable::Scrollbar::default(),
    ))
    .width(Length::Fill)
    .height(Length::Fill);

    let mut stack_col: Vec<Element<'a, Message>> = vec![grid_scroll.into()];

    // SQLite windowed pagination strip when table has more rows than the active 500-row window
    if format.is_sqlite() && sheet.total_rows > DEFAULT_SQLITE_WINDOW_LIMIT {
        let win_start = sqlite_offset + 1;
        let win_end = (sqlite_offset + sheet.rows.len()).min(sheet.total_rows);
        let can_prev = sqlite_offset > 0;
        let can_next = sqlite_offset + sheet.rows.len() < sheet.total_rows;
        let prev_btn = button(
            row![
                icons::icon(icons::STEP_PREV, 12.0, if can_prev { theme.text_primary } else { theme.text_muted }),
                ui_text(i18n.t("dc_prev_window"))
                    .size(11)
                    .wrapping(text::Wrapping::None)
                    .color(if can_prev { theme.text_primary } else { theme.text_muted }),
            ]
            .spacing(4)
            .align_y(Vertical::Center),
        )
        .padding([3, 8])
        .style(move |_t, status| theme.icon_button_style(false, false, status));
        let prev_btn = if can_prev {
            prev_btn.on_press(Message::DataCodeSqlitePage(-1))
        } else {
            prev_btn
        };
        let next_btn = button(
            row![
                ui_text(i18n.t("dc_next_window"))
                    .size(11)
                    .wrapping(text::Wrapping::None)
                    .color(if can_next { theme.text_primary } else { theme.text_muted }),
                icons::icon(icons::STEP_NEXT, 12.0, if can_next { theme.text_primary } else { theme.text_muted }),
            ]
            .spacing(4)
            .align_y(Vertical::Center),
        )
        .padding([3, 8])
        .style(move |_t, status| theme.icon_button_style(false, false, status));
        let next_btn = if can_next {
            next_btn.on_press(Message::DataCodeSqlitePage(1))
        } else {
            next_btn
        };

        stack_col.push(
            container(
                row![
                    prev_btn,
                    ui_text(ltr_isolate(&format!(
                        "{win_start}-{win_end} / {}",
                        sheet.total_rows
                    )))
                    .size(11)
                    .wrapping(text::Wrapping::None)
                    .color(theme.text_muted),
                    next_btn,
                ]
                .spacing(10)
                .align_y(Vertical::Center)
                .padding([4, 12]),
            )
            .width(Length::Fill)
            .style(move |_t| container::Style {
                background: Some(Background::Color(theme.tab_inactive_bg)),
                border: Border {
                    color: theme.border,
                    width: 1.0,
                    radius: 0.0.into(),
                },
                ..Default::default()
            })
            .into(),
        );
    }

    // Bottom selected-cell preview bar (`Copy Cell` + `Copy Row`)
    let (cell_loc, cell_val) = if let Some((ri, ci)) = dstate.selected_cell {
        let col_name = sheet
            .headers
            .get(ci)
            .map(String::as_str)
            .unwrap_or("");
        let val = sheet
            .rows
            .get(ri)
            .and_then(|r| r.get(ci))
            .map(String::as_str)
            .unwrap_or("");
        let rnum = if format.is_sqlite() { sqlite_offset + ri + 1 } else { ri + 1 };
        (format!("R{rnum} {col_name}"), val.to_string())
    } else {
        (i18n.t("dc_select_cell").to_string(), String::new())
    };

    let preview_bar = container(
        row![
            ui_text(ltr_isolate(&cell_loc))
                .size(11)
                .wrapping(text::Wrapping::None)
                .color(theme.accent),
            container(
                ui_text(ltr_isolate(&cell_val))
                    .font(Font::MONOSPACE)
                    .size(11)
                    .wrapping(text::Wrapping::None)
                    .color(theme.text_primary),
            )
            .width(Length::Fill)
            .clip(true),
            button(
                row![
                    icons::icon(icons::COPY, 12.0, theme.text_primary),
                    ui_text(i18n.t("dc_copy_cell"))
                        .size(11)
                        .wrapping(text::Wrapping::None),
                ]
                .spacing(4)
                .align_y(Vertical::Center),
            )
            .padding([3, 8])
            .style(move |_t, status| theme.secondary_button_style(status))
            .on_press(Message::DataCodeCopyCell),
            button(
                row![
                    icons::icon(icons::COPY_TEXT, 12.0, theme.text_primary),
                    ui_text(i18n.t("dc_copy_row"))
                        .size(11)
                        .wrapping(text::Wrapping::None),
                ]
                .spacing(4)
                .align_y(Vertical::Center),
            )
            .padding([3, 8])
            .style(move |_t, status| theme.secondary_button_style(status))
            .on_press(Message::DataCodeCopyRow),
        ]
        .spacing(8)
        .align_y(Vertical::Center)
        .padding([5, 10]),
    )
    .width(Length::Fill)
    .style(move |_t| container::Style {
        background: Some(Background::Color(theme.tab_strip_bg)),
        border: Border {
            color: theme.border,
            width: 1.0,
            radius: 0.0.into(),
        },
        ..Default::default()
    });
    stack_col.push(preview_bar.into());

    container(column(stack_col).width(Length::Fill).height(Length::Fill))
        .width(Length::Fill)
        .height(Length::Fill)
        .style(move |_t| theme.surface_style())
        .into()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn resolves_markdown_fenced_code_languages() {
        assert_eq!(
            resolve_md_code_format(Some("rust")),
            DataCodeFormat::Code(CodeLang::Rust)
        );
        assert_eq!(
            resolve_md_code_format(Some("python3,ignore")),
            DataCodeFormat::Code(CodeLang::Python)
        );
        assert_eq!(
            resolve_md_code_format(Some("typescript")),
            DataCodeFormat::Code(CodeLang::TypeScript)
        );
        assert_eq!(
            resolve_md_code_format(Some("javascript")),
            DataCodeFormat::Code(CodeLang::JavaScript)
        );
        assert_eq!(
            resolve_md_code_format(Some("bash")),
            DataCodeFormat::Code(CodeLang::Shell)
        );
        assert_eq!(resolve_md_code_format(Some("json")), DataCodeFormat::Json);
        assert_eq!(
            resolve_md_code_format(Some("unknown_lang_xyz")),
            DataCodeFormat::PlainText
        );
        assert_eq!(resolve_md_code_format(None), DataCodeFormat::PlainText);
    }
}
