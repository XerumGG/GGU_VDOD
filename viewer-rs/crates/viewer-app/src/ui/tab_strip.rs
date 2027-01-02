use std::path::PathBuf;

use iced::alignment::{Horizontal, Vertical};
use iced::mouse;
use iced::widget::{
    button, column, container, mouse_area, row, scrollable, text, text_input, tooltip, Space,
};
use iced::{Background, Border, Color, Element, Length, Shadow};
use viewer_core::TabId;

use crate::i18n::{ltr_isolate, I18n};
use crate::icons;
use crate::message::Message;
use crate::state::{
    compute_tab_strip_available_width, compute_visible_tab_window, data_code_icon_bytes,
    fuzzy_match_tab, guess_archive_format_from_path, guess_audio_format_from_extension,
    guess_data_code_format_from_extension, guess_document_format_from_extension,
    guess_font_format_from_extension, guess_model3d_format_from_extension,
    guess_photometric_format_from_extension, guess_video_format_from_extension, TabEntry,
};
use crate::theme::{rgb8, ui_text, with_alpha, ViewerTheme};

pub const TITLEBAR_HEIGHT: f32 = 34.0;
pub const TAB_SEARCH_PANEL_WIDTH: f32 = 300.0;

/// Compute the label for an inactive tab so compressed tabs show meaningful filename stems
/// (e.g. `02_01...`) instead of repeating `"MP4"` / `"PNG"`, and fall back to icon-only pips
/// strictly below `48.0px`.
pub fn inactive_tab_label(entry: &TabEntry, tab_width: f32) -> Option<String> {
    if tab_width < 48.0 {
        return None;
    }
    let stem = if entry.is_new_tab {
        entry.meta.title.as_str()
    } else {
        entry
            .meta
            .path
            .file_stem()
            .and_then(|s| s.to_str())
            .filter(|s| !s.is_empty())
            .unwrap_or(entry.meta.title.as_str())
    };
    if tab_width >= 56.0 {
        let max_chars = ((tab_width - 30.0) / 7.0).floor().max(4.0) as usize;
        Some(truncate_title(stem, max_chars))
    } else {
        Some(truncate_title(stem, 4))
    }
}

/// Frameless 34px top Chrome-style tab strip (ZERO URL/address bar).
#[allow(clippy::too_many_arguments)]
pub fn view_tab_strip<'a>(
    tabs: &'a [TabEntry],
    active_tab: Option<TabId>,
    hovered_tab: Option<TabId>,
    tab_scroll_offset: usize,
    window_width: f32,
    is_maximized: bool,
    tab_search_open: bool,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let active_idx = active_tab.and_then(|id| tabs.iter().position(|t| t.meta.id == id));
    let strip_avail = compute_tab_strip_available_width(window_width, tabs.len());
    let win = compute_visible_tab_window(tabs.len(), strip_avail, tab_scroll_offset, active_idx);

    let search_btn = button(
        container(icons::icon(
            icons::CHEVRON_DOWN,
            14.0,
            if tab_search_open {
                theme.accent
            } else {
                theme.text_muted
            },
        ))
        .center_x(Length::Fill)
        .center_y(Length::Fill),
    )
    .width(Length::Fixed(30.0))
    .height(Length::Fixed(26.0))
    .padding(0)
    .style(move |_t, status| theme.icon_button_style(tab_search_open, false, status))
    .on_press(Message::ToggleTabSearch);

    // Virtualized slice of visible Chrome tabs
    let mut tab_row_items: Vec<Element<'a, Message>> = Vec::with_capacity(win.visible_count * 2 + 2);
    let visible_indices: Vec<usize> = if i18n.is_rtl() {
        (win.start..win.end).rev().collect()
    } else {
        (win.start..win.end).collect()
    };

    for (pos, idx) in visible_indices.iter().enumerate() {
        let entry = &tabs[*idx];
        let is_active = Some(entry.meta.id) == active_tab;
        let is_hovered = Some(entry.meta.id) == hovered_tab;

        let next_is_active = visible_indices
            .get(pos + 1)
            .is_some_and(|n_idx| Some(tabs[*n_idx].meta.id) == active_tab);

        let width = if is_active {
            win.active_tab_width
        } else {
            win.inactive_tab_width
        };

        let tab_el = build_single_tab(entry, is_active, is_hovered, width, theme, i18n);
        tab_row_items.push(tab_el);

        // Subtle vertical separator between adjacent inactive tabs
        if pos + 1 < visible_indices.len() && !is_active && !next_is_active {
            tab_row_items.push(
                container(Space::with_width(Length::Fixed(1.0)))
                    .width(Length::Fixed(1.0))
                    .height(Length::Fixed(16.0))
                    .style(move |_t| container::Style {
                        background: Some(Background::Color(with_alpha(theme.border, 0.8))),
                        ..Default::default()
                    })
                    .into(),
            );
        }
    }

    let tab_strip_scroll = mouse_area(
        row(tab_row_items)
            .spacing(1)
            .align_y(Vertical::Bottom)
            .height(Length::Fill),
    )
    .on_scroll(|delta| {
        let step = match delta {
            mouse::ScrollDelta::Lines { x, y } => {
                let v = if x.abs() > y.abs() { x } else { y };
                if v > 0.0 { -2 } else { 2 }
            }
            mouse::ScrollDelta::Pixels { x, y } => {
                let v = if x.abs() > y.abs() { x } else { y };
                if v > 0.0 { -2 } else { 2 }
            }
        };
        Message::ScrollTabStrip(step)
    });

    let new_tab_btn = button(
        container(icons::icon(icons::PLUS, 14.0, theme.text_muted))
            .center_x(Length::Fill)
            .center_y(Length::Fill),
    )
    .width(Length::Fixed(28.0))
    .height(Length::Fixed(26.0))
    .padding(0)
    .style(move |_t, status| theme.icon_button_style(false, false, status))
    .on_press(Message::NewTab);

    // Tab count badge when many tabs are open (> 20)
    let left_group: Element<'a, Message> = if tabs.len() > 20 {
        let badge = container(
            ui_text(ltr_isolate(&format!("{}", tabs.len())))
                .size(11)
                .wrapping(text::Wrapping::None)
                .color(theme.text_muted),
        )
        .padding([2, 6])
        .style(move |_t| container::Style {
            background: Some(Background::Color(theme.tab_inactive_bg)),
            border: Border {
                color: theme.border,
                width: 1.0,
                radius: 10.0.into(),
            },
            ..Default::default()
        });
        if i18n.is_rtl() {
            row![badge, search_btn]
                .spacing(4)
                .align_y(Vertical::Center)
                .width(Length::Shrink)
                .into()
        } else {
            row![search_btn, badge]
                .spacing(4)
                .align_y(Vertical::Center)
                .width(Length::Shrink)
                .into()
        }
    } else {
        container(search_btn)
            .width(Length::Shrink)
            .align_y(Vertical::Center)
            .into()
    };

    // Native window drag region (also supports double-click toggle maximize in update)
    let drag_region = mouse_area(
        container(Space::with_width(Length::Fill))
            .width(Length::Fill)
            .height(Length::Fill),
    )
    .on_press(Message::WindowDrag);

    // Center flexible region: strictly clipped so tabs NEVER push window controls off-screen
    let center_row = if i18n.is_rtl() {
        row![drag_region, new_tab_btn, tab_strip_scroll]
            .spacing(4)
            .align_y(Vertical::Center)
            .width(Length::Fill)
            .height(Length::Fill)
    } else {
        row![tab_strip_scroll, new_tab_btn, drag_region]
            .spacing(4)
            .align_y(Vertical::Center)
            .width(Length::Fill)
            .height(Length::Fill)
    };
    let center_clipped = container(center_row)
        .width(Length::Fill)
        .height(Length::Fill)
        .clip(true);

    // Native-style frameless window controls (Min / Max-Restore / Close) — strictly pinned
    let min_btn = window_control_btn(icons::WIN_MINIMIZE, false, theme, Message::WindowMinimize);
    let max_icon = if is_maximized {
        icons::WIN_RESTORE
    } else {
        icons::WIN_MAXIMIZE
    };
    let max_btn = window_control_btn(max_icon, false, theme, Message::WindowToggleMaximize);
    let close_btn = window_control_btn(icons::WIN_CLOSE, true, theme, Message::WindowClose);

    let win_controls = if i18n.is_rtl() {
        row![close_btn, max_btn, min_btn]
            .spacing(2)
            .align_y(Vertical::Center)
            .width(Length::Shrink)
    } else {
        row![min_btn, max_btn, close_btn]
            .spacing(2)
            .align_y(Vertical::Center)
            .width(Length::Shrink)
    };

    // Strict 3-region layout: Left(Shrink) | Center(Fill, clip) | Right(Shrink)
    let bar_row = if i18n.is_rtl() {
        row![win_controls, center_clipped, left_group]
            .spacing(4)
            .align_y(Vertical::Center)
            .height(Length::Fixed(TITLEBAR_HEIGHT))
            .padding([0, 4])
    } else {
        row![left_group, center_clipped, win_controls]
            .spacing(4)
            .align_y(Vertical::Center)
            .height(Length::Fixed(TITLEBAR_HEIGHT))
            .padding([0, 4])
    };

    container(bar_row)
        .width(Length::Fill)
        .height(Length::Fixed(TITLEBAR_HEIGHT))
        .style(move |_t| theme.tab_strip_style())
        .into()
}

fn build_single_tab<'a>(
    entry: &'a TabEntry,
    is_active: bool,
    is_hovered: bool,
    width: f32,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let tab_id = entry.meta.id;
    let icon_color = if is_active {
        theme.accent
    } else if entry.error.is_some() {
        theme.danger
    } else {
        theme.text_muted
    };

    let tab_icon = if entry.is_new_tab {
        icons::icon(icons::PLUS, 12.0, icon_color)
    } else if entry.is_font() {
        icons::icon(icons::FONT, 12.0, icon_color)
    } else if entry.is_photometric() {
        icons::icon(icons::LIGHTBULB, 12.0, icon_color)
    } else if entry.is_archive() {
        icons::icon(icons::ARCHIVE, 12.0, icon_color)
    } else if entry.is_model3d() {
        icons::icon(icons::CUBE, 12.0, icon_color)
    } else if entry.is_data_code() {
        let fmt = entry
            .meta
            .data_code_format
            .unwrap_or(viewer_core::DataCodeFormat::PlainText);
        icons::icon(data_code_icon_bytes(fmt), 12.0, icon_color)
    } else if entry.is_document() {
        icons::icon(icons::DOCUMENT, 12.0, icon_color)
    } else if entry.is_audio() {
        icons::icon(icons::MUSIC, 12.0, icon_color)
    } else if entry.is_video() {
        icons::icon(icons::VIDEO, 12.0, icon_color)
    } else {
        icons::icon(icons::IMAGE, 12.0, icon_color)
    };

    let is_pip = !is_active && width < 48.0;
    let show_close = is_active || (!is_pip && is_hovered && width >= 68.0);

    let inner: Element<'a, Message> = if is_pip {
        container(tab_icon)
            .center_x(Length::Fill)
            .center_y(Length::Fill)
            .into()
    } else {
        let mut items: Vec<Element<'a, Message>> = Vec::with_capacity(3);
        items.push(tab_icon.into());

        if is_active {
            let max_chars = ((width - 48.0) / 7.0).max(4.0) as usize;
            let title_text = truncate_title(&entry.meta.title, max_chars);
            items.push(
                container(
                    ui_text(ltr_isolate(&title_text))
                        .size(12)
                        .wrapping(text::Wrapping::None)
                        .color(theme.text_primary),
                )
                .width(Length::Fill)
                .height(Length::Fixed(18.0))
                .align_y(Vertical::Center)
                .clip(true)
                .into(),
            );
        } else if let Some(stem_label) = inactive_tab_label(entry, width) {
            items.push(
                container(
                    ui_text(ltr_isolate(&stem_label))
                        .size(11)
                        .wrapping(text::Wrapping::None)
                        .color(theme.text_muted),
                )
                .width(Length::Fill)
                .height(Length::Fixed(18.0))
                .align_y(Vertical::Center)
                .clip(true)
                .into(),
            );
        }

        if show_close {
            let close_x = button(
                container(icons::icon(icons::CLOSE, 10.0, theme.text_muted))
                    .center_x(Length::Fill)
                    .center_y(Length::Fill),
            )
            .width(Length::Fixed(16.0))
            .height(Length::Fixed(16.0))
            .padding(0)
            .style(move |_t, status| theme.icon_button_style(false, false, status))
            .on_press(Message::CloseTab(tab_id));
            items.push(close_x.into());
        }

        row(items)
            .spacing(5)
            .align_y(Vertical::Center)
            .padding([0, 6])
            .width(Length::Fill)
            .height(Length::Fill)
            .into()
    };

    let bg = if is_active {
        theme.tab_active_bg
    } else if is_hovered {
        with_alpha(theme.tab_active_bg, 0.65)
    } else {
        theme.tab_inactive_bg
    };

    let tab_body = column![
        // Thin top accent indicator on active tab
        container(Space::with_height(Length::Fixed(2.0)))
            .width(Length::Fill)
            .height(Length::Fixed(2.0))
            .style(move |_t| container::Style {
                background: Some(Background::Color(if is_active {
                    theme.accent
                } else {
                    Color::TRANSPARENT
                })),
                ..Default::default()
            }),
        container(inner)
            .width(Length::Fill)
            .height(Length::Fill)
            .align_y(Vertical::Center)
            .clip(true),
    ]
    .width(Length::Fixed(width))
    .height(Length::Fixed(30.0));

    let styled = container(tab_body)
        .width(Length::Fixed(width))
        .height(Length::Fixed(30.0))
        .style(move |_t| container::Style {
            background: Some(Background::Color(bg)),
            border: Border {
                color: if is_active {
                    theme.border
                } else {
                    Color::TRANSPARENT
                },
                width: if is_active { 1.0 } else { 0.0 },
                radius: iced::border::Radius {
                    top_left: 7.0,
                    top_right: 7.0,
                    bottom_right: 0.0,
                    bottom_left: 0.0,
                },
            },
            shadow: Shadow::default(),
            text_color: Some(theme.text_primary),
        });

    let interactive = mouse_area(styled)
        .on_press(Message::SelectTab(tab_id))
        .on_middle_press(Message::CloseTab(tab_id))
        .on_enter(Message::HoverTab(Some(tab_id)))
        .on_exit(Message::HoverTab(None));

    // Show clean themed tooltip with `filename (WxH)` on compressed tabs,
    // and archive provenance on peeked child tabs.
    if (!is_active && width < 140.0) || entry.is_peeked() {
        let tip_label = entry.tooltip_label_with_i18n(i18n);
        let tip_card = container(
            ui_text(tip_label)
                .size(11)
                .wrapping(text::Wrapping::None)
                .color(theme.text_primary),
        )
        .padding([4, 8])
        .style(move |_t| container::Style {
            background: Some(Background::Color(theme.tab_active_bg)),
            border: Border {
                color: theme.border,
                width: 1.0,
                radius: 6.0.into(),
            },
            shadow: Shadow {
                color: with_alpha(rgb8(0, 0, 0), 0.45),
                offset: iced::Vector::new(0.0, 3.0),
                blur_radius: 10.0,
            },
            text_color: Some(theme.text_primary),
        });
        tooltip(interactive, tip_card, tooltip::Position::Bottom)
            .gap(4.0)
            .into()
    } else {
        interactive.into()
    }
}

fn window_control_btn<'a>(
    svg_bytes: &'static [u8],
    is_close: bool,
    theme: ViewerTheme,
    msg: Message,
) -> Element<'a, Message> {
    button(
        container(icons::icon(svg_bytes, 13.0, theme.text_primary))
            .center_x(Length::Fill)
            .center_y(Length::Fill),
    )
    .width(Length::Fixed(38.0))
    .height(Length::Fixed(28.0))
    .padding(0)
    .style(move |_t, status| {
        let bg = match status {
            button::Status::Hovered => {
                if is_close {
                    theme.danger
                } else {
                    with_alpha(theme.text_primary, 0.1)
                }
            }
            button::Status::Pressed => {
                if is_close {
                    with_alpha(theme.danger, 0.85)
                } else {
                    with_alpha(theme.text_primary, 0.16)
                }
            }
            _ => Color::TRANSPARENT,
        };
        let fg = if is_close && matches!(status, button::Status::Hovered | button::Status::Pressed) {
            rgb8(255, 255, 255)
        } else {
            theme.text_primary
        };
        button::Style {
            background: Some(Background::Color(bg)),
            text_color: fg,
            border: Border {
                color: Color::TRANSPARENT,
                width: 0.0,
                radius: 4.0.into(),
            },
            shadow: Shadow::default(),
        }
    })
    .on_press(msg)
    .into()
}

/// Live side-docked Tab Search & Overview panel (300px, left in LTR / right in Arabic RTL)
/// supporting fuzzy filtering across 1,000+ tabs alongside live playing video with zero blackout.
pub fn view_tab_search_panel<'a>(
    tabs: &'a [TabEntry],
    active_tab: Option<TabId>,
    query: &'a str,
    can_reopen: bool,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let matches: Vec<&TabEntry> = tabs
        .iter()
        .filter(|entry| fuzzy_match_tab(query, entry))
        .collect();
    let total_matches = matches.len();

    let header = row![
        icons::icon(icons::SEARCH, 14.0, theme.accent),
        ui_text(format!(
            "{} ({})",
            i18n.t("tab_search_title"),
            ltr_isolate(&format!("{total_matches} / {}", tabs.len()))
        ))
        .size(13)
        .wrapping(text::Wrapping::None)
        .color(theme.text_primary)
        .width(Length::Fill),
        button(icons::icon(icons::CLOSE, 13.0, theme.text_muted))
            .padding(4)
            .style(move |_t, status| theme.icon_button_style(false, false, status))
            .on_press(Message::CloseTabSearch),
    ]
    .spacing(8)
    .align_y(Vertical::Center);

    let search_input = text_input(i18n.t("tab_search_placeholder"), query)
        .on_input(Message::TabSearchQueryChanged)
        .padding([6, 10])
        .size(12)
        .style(move |_t, status| theme.text_input_style(status));

    // Bulk tab actions
    let mut actions_top = row![
        button(ui_text(i18n.t("close_filtered")).size(10))
            .padding([4, 6])
            .style(move |_t, status| theme.secondary_button_style(status))
            .on_press(Message::CloseFilteredTabs),
        button(ui_text(i18n.t("close_all")).size(10))
            .padding([4, 6])
            .style(move |_t, status| theme.secondary_button_style(status))
            .on_press(Message::CloseAllTabs),
    ]
    .spacing(4);

    if let Some(active_id) = active_tab {
        actions_top = actions_top.push(
            button(ui_text(i18n.t("close_others")).size(10))
                .padding([4, 6])
                .style(move |_t, status| theme.secondary_button_style(status))
                .on_press(Message::CloseOtherTabs(active_id)),
        );
    }

    let mut actions_col: Vec<Element<'a, Message>> = vec![actions_top.into()];
    if can_reopen {
        actions_col.push(
            button(ui_text(i18n.t("reopen_closed")).size(10))
                .padding([4, 8])
                .style(move |_t, status| theme.secondary_button_style(status))
                .on_press(Message::ReopenClosedTab)
                .into(),
        );
    }

    // Cap rendered list items to 120 for instant responsiveness even with 1,000+ tabs
    let mut list_items: Vec<Element<'a, Message>> = Vec::new();
    for entry in matches.into_iter().take(120) {
        let is_active = Some(entry.meta.id) == active_tab;
        let tid = entry.meta.id;
        let ext_badge = entry.ext_badge();

        let item_row = row![
            icons::icon(
                if entry.is_new_tab {
                    icons::PLUS
                } else if entry.is_font() {
                    icons::FONT
                } else if entry.is_photometric() {
                    icons::LIGHTBULB
                } else if entry.is_archive() {
                    icons::ARCHIVE
                } else if entry.is_model3d() {
                    icons::CUBE
                } else if entry.is_data_code() {
                    let fmt = entry
                        .meta
                        .data_code_format
                        .unwrap_or(viewer_core::DataCodeFormat::PlainText);
                    data_code_icon_bytes(fmt)
                } else if entry.is_document() {
                    icons::DOCUMENT
                } else if entry.is_audio() {
                    icons::MUSIC
                } else if entry.is_video() {
                    icons::VIDEO
                } else {
                    icons::IMAGE
                },
                13.0,
                if is_active {
                    theme.accent
                } else {
                    theme.text_muted
                }
            ),
            ui_text(ltr_isolate(&truncate_title(&entry.meta.title, 26)))
                .size(12)
                .wrapping(text::Wrapping::None)
                .color(if is_active {
                    theme.text_primary
                } else {
                    theme.text_muted
                })
                .width(Length::Fill),
            container(
                ui_text(ltr_isolate(&ext_badge))
                    .size(9)
                    .wrapping(text::Wrapping::None)
                    .color(theme.text_muted)
            )
            .padding([1, 4])
            .style(move |_t| container::Style {
                background: Some(Background::Color(theme.surface_bg)),
                border: Border {
                    color: theme.border,
                    width: 1.0,
                    radius: 4.0.into(),
                },
                ..Default::default()
            }),
            button(icons::icon(icons::CLOSE, 11.0, theme.text_muted))
                .padding(3)
                .style(move |_t, status| theme.icon_button_style(false, false, status))
                .on_press(Message::CloseTab(tid)),
        ]
        .spacing(5)
        .align_y(Vertical::Center);

        list_items.push(
            button(item_row)
                .width(Length::Fill)
                .padding([5, 6])
                .style(move |_t, status| theme.icon_button_style(is_active, false, status))
                .on_press(Message::SelectTab(tid))
                .into(),
        );
    }

    let list_view = scrollable(column(list_items).spacing(2))
        .height(Length::Fill)
        .width(Length::Fill);

    container(
        column![
            header,
            search_input,
            column(actions_col).spacing(4),
            list_view,
        ]
        .spacing(8)
        .padding(10)
        .width(Length::Fill)
        .height(Length::Fill),
    )
    .width(Length::Fixed(TAB_SEARCH_PANEL_WIDTH))
    .height(Length::Fill)
    .style(move |_t| theme.panel_style())
    .into()
}

/// Decluttered New Tab (`+`) centered drop-zone view with Open Files / Open Folder and Recent Files.
pub fn view_new_tab<'a>(
    recent_files: &'a [PathBuf],
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let open_files_btn = button(
        row![
            icons::icon(icons::IMAGE, 15.0, rgb8(255, 255, 255)),
            ui_text(i18n.t("open_files")).size(13),
        ]
        .spacing(8)
        .align_y(Vertical::Center),
    )
    .padding([9, 16])
    .style(move |_t, status| theme.primary_button_style(status))
    .on_press(Message::OpenFilesDialog);

    let open_folder_btn = button(
        row![
            icons::icon(icons::FOLDER, 15.0, theme.text_primary),
            ui_text(i18n.t("open_folder")).size(13),
        ]
        .spacing(8)
        .align_y(Vertical::Center),
    )
    .padding([9, 16])
    .style(move |_t, status| theme.secondary_button_style(status))
    .on_press(Message::OpenFolderDialog);

    let drop_card = container(
        column![
            container(icons::icon(icons::IMAGE, 40.0, theme.accent))
                .padding(14)
                .style(move |_t| container::Style {
                    background: Some(Background::Color(with_alpha(theme.accent, 0.12))),
                    border: Border {
                        color: with_alpha(theme.accent, 0.35),
                        width: 1.0,
                        radius: 16.0.into(),
                    },
                    ..Default::default()
                }),
            ui_text(i18n.t("drop_zone_title"))
                .size(20)
                .color(theme.text_primary),
            ui_text(i18n.t("drop_zone_subtitle"))
                .size(13)
                .color(theme.text_muted),
            row![open_files_btn, open_folder_btn]
                .spacing(12)
                .align_y(Vertical::Center),
        ]
        .spacing(14)
        .align_x(Horizontal::Center)
        .padding(32),
    )
    .width(Length::Fixed(520.0))
    .style(move |_t| container::Style {
        background: Some(Background::Color(theme.tab_active_bg)),
        border: Border {
            color: theme.border,
            width: 1.0,
            radius: 14.0.into(),
        },
        ..Default::default()
    });

    let recent_section: Element<'a, Message> = if recent_files.is_empty() {
        ui_text(i18n.t("no_recent_files"))
            .size(12)
            .color(theme.text_muted)
            .into()
    } else {
        let mut items: Vec<Element<'a, Message>> = Vec::new();
        items.push(
            ui_text(i18n.t("recent_files"))
                .size(12)
                .color(theme.text_muted)
                .into(),
        );
        for p in recent_files.iter().take(8) {
            let label = p
                .file_name()
                .and_then(|n| n.to_str())
                .unwrap_or("file")
                .to_string();
            let path_display = p.to_string_lossy().into_owned();
            let path_clone = p.clone();

            let recent_icon = if guess_font_format_from_extension(p).is_some() {
                icons::FONT
            } else if guess_photometric_format_from_extension(p).is_some() {
                icons::LIGHTBULB
            } else if guess_archive_format_from_path(p).is_some() {
                icons::ARCHIVE
            } else if guess_model3d_format_from_extension(p).is_some() {
                icons::CUBE
            } else if guess_document_format_from_extension(p).is_some() {
                icons::DOCUMENT
            } else if guess_audio_format_from_extension(p).is_some() {
                icons::MUSIC
            } else if guess_video_format_from_extension(p).is_some() {
                icons::VIDEO
            } else if let Some(dcfmt) = guess_data_code_format_from_extension(p) {
                data_code_icon_bytes(dcfmt)
            } else {
                icons::IMAGE
            };
            let row_content = row![
                icons::icon(recent_icon, 13.0, theme.accent),
                ui_text(ltr_isolate(&truncate_title(&label, 22)))
                    .size(12)
                    .wrapping(text::Wrapping::None)
                    .color(theme.text_primary),
                ui_text(ltr_isolate(&truncate_path(&path_display, 38)))
                    .size(11)
                    .wrapping(text::Wrapping::None)
                    .color(theme.text_muted)
                    .width(Length::Fill),
            ]
            .spacing(8)
            .align_y(Vertical::Center);

            items.push(
                button(row_content)
                    .width(Length::Fill)
                    .padding([6, 10])
                    .style(move |_t, status| theme.icon_button_style(false, false, status))
                    .on_press(Message::OpenPaths(vec![path_clone]))
                    .into(),
            );
        }

        container(column(items).spacing(4).padding(12))
            .width(Length::Fixed(520.0))
            .style(move |_t| theme.card_style(10.0))
            .into()
    };

    container(
        column![drop_card, recent_section]
            .spacing(18)
            .align_x(Horizontal::Center),
    )
    .width(Length::Fill)
    .height(Length::Fill)
    .center_x(Length::Fill)
    .center_y(Length::Fill)
    .style(move |_t| theme.surface_style())
    .into()
}

fn truncate_title(s: &str, max_chars: usize) -> String {
    let count = s.chars().count();
    if count <= max_chars {
        return s.to_string();
    }
    if max_chars <= 3 {
        return s.chars().take(max_chars).collect();
    }
    let prefix: String = s.chars().take(max_chars - 3).collect();
    format!("{prefix}...")
}

fn truncate_path(s: &str, max_chars: usize) -> String {
    let count = s.chars().count();
    if count <= max_chars {
        return s.to_string();
    }
    let tail: String = s
        .chars()
        .skip(count.saturating_sub(max_chars.saturating_sub(3)))
        .collect();
    format!("...{tail}")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn inactive_tab_label_shows_filename_stem_and_pips_below_48px() {
        let entry = TabEntry::new_media(TabId(1), PathBuf::from("02_01_battle_scene.mp4"));
        assert_eq!(inactive_tab_label(&entry, 34.0), None);
        assert_eq!(inactive_tab_label(&entry, 47.9), None);

        let stem = inactive_tab_label(&entry, 86.0).expect("stem at 86px");
        assert!(stem.starts_with("02_01"), "unexpected stem: {stem}");
        assert_ne!(stem.to_ascii_uppercase(), "MP4");

        // Strict max_chars bound prevents 2-line overflow on narrow tabs
        for max_chars in 1..=20 {
            let t = truncate_title("02_01_very_long_battle_scene_name", max_chars);
            assert!(
                t.chars().count() <= max_chars,
                "truncate_title exceeded max_chars={max_chars}: '{t}'"
            );
        }

        // CJK filename stem truncates safely on UTF-8 char boundaries within budget
        let cjk = TabEntry::new_media(TabId(2), PathBuf::from("测试视频文件_01.mp4"));
        let cjk_stem = inactive_tab_label(&cjk, 72.0).expect("cjk stem");
        assert!(cjk_stem.starts_with("测试"));
        assert!(cjk_stem.chars().count() <= 6);
    }
}
