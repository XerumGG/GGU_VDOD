use std::path::PathBuf;

use iced::alignment::{Horizontal, Vertical};
use iced::mouse;
use iced::widget::{
    button, column, container, mouse_area, row, scrollable, stack, text, text_input, tooltip, Space,
};
use iced::{Background, Border, Color, Element, Length, Shadow};
use viewer_core::TabId;

use crate::i18n::{ltr_isolate, I18n};
use crate::icons;
use crate::message::Message;
use crate::state::{
    compute_tab_strip_available_width, compute_visible_tab_window, fuzzy_match_tab, TabEntry,
};
use crate::theme::{rgb8, with_alpha, ViewerTheme};

pub const TITLEBAR_HEIGHT: f32 = 34.0;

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
        let is_compact = !is_active && win.is_compact;
        let is_pip = !is_active && win.is_pip;

        let tab_el = build_single_tab(
            entry,
            is_active,
            is_hovered,
            width,
            is_compact,
            is_pip,
            theme,
        );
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
            text(ltr_isolate(&format!("{}", tabs.len())))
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
    is_compact: bool,
    is_pip: bool,
    theme: ViewerTheme,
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
    } else {
        icons::icon(icons::IMAGE, 12.0, icon_color)
    };

    let show_close = !is_pip && (is_active || is_hovered);

    let inner: Element<'a, Message> = if is_pip {
        container(tab_icon)
            .center_x(Length::Fill)
            .center_y(Length::Fill)
            .into()
    } else {
        let mut items: Vec<Element<'a, Message>> = Vec::with_capacity(3);
        items.push(tab_icon.into());

        if !is_compact {
            let title_text = truncate_title(&entry.meta.title, ((width - 48.0) / 7.0).max(4.0) as usize);
            items.push(
                text(ltr_isolate(&title_text))
                    .size(12)
                    .wrapping(text::Wrapping::None)
                    .color(if is_active {
                        theme.text_primary
                    } else {
                        theme.text_muted
                    })
                    .width(Length::Fill)
                    .into(),
            );
        } else {
            let ext = entry.ext_badge();
            let short = truncate_title(&ext, 4);
            items.push(
                text(ltr_isolate(&short))
                    .size(10)
                    .wrapping(text::Wrapping::None)
                    .color(if is_active {
                        theme.text_primary
                    } else {
                        theme.text_muted
                    })
                    .width(Length::Fill)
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
            .padding([0, 7])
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
            .align_y(Vertical::Center),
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

    // Show clean themed tooltip with `filename (WxH)` on compressed tabs
    if is_compact || is_pip {
        let tip_label = entry.tooltip_label();
        let tip_card = container(
            text(tip_label)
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

/// Floating Tab Search & Overview popup supporting fuzzy filtering across 1,000+ tabs.
pub fn view_tab_search_popup<'a>(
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
        text(format!(
            "{} ({})",
            i18n.t("tab_search_title"),
            ltr_isolate(&format!("{total_matches} / {}", tabs.len()))
        ))
        .size(13)
        .color(theme.text_primary)
        .width(Length::Fill),
        button(icons::icon(icons::CLOSE, 13.0, theme.text_muted))
            .padding(4)
            .style(move |_t, status| theme.icon_button_style(false, false, status))
            .on_press(Message::ToggleTabSearch),
    ]
    .spacing(8)
    .align_y(Vertical::Center);

    let search_input = text_input(i18n.t("tab_search_placeholder"), query)
        .on_input(Message::TabSearchQueryChanged)
        .padding([6, 10])
        .size(13)
        .style(move |_t, status| theme.text_input_style(status));

    // Bulk tab actions
    let mut actions = row![
        button(text(i18n.t("close_filtered")).size(11))
            .padding([4, 8])
            .style(move |_t, status| theme.secondary_button_style(status))
            .on_press(Message::CloseFilteredTabs),
        button(text(i18n.t("close_all")).size(11))
            .padding([4, 8])
            .style(move |_t, status| theme.secondary_button_style(status))
            .on_press(Message::CloseAllTabs),
    ]
    .spacing(6);

    if let Some(active_id) = active_tab {
        actions = actions.push(
            button(text(i18n.t("close_others")).size(11))
                .padding([4, 8])
                .style(move |_t, status| theme.secondary_button_style(status))
                .on_press(Message::CloseOtherTabs(active_id)),
        );
    }
    if can_reopen {
        actions = actions.push(
            button(text(i18n.t("reopen_closed")).size(11))
                .padding([4, 8])
                .style(move |_t, status| theme.secondary_button_style(status))
                .on_press(Message::ReopenClosedTab),
        );
    }

    // Cap rendered list items to 100 for instant responsiveness even with 1,000+ tabs
    let mut list_items: Vec<Element<'a, Message>> = Vec::new();
    for entry in matches.into_iter().take(100) {
        let is_active = Some(entry.meta.id) == active_tab;
        let tid = entry.meta.id;
        let ext_badge = entry.ext_badge();

        let item_row = row![
            icons::icon(
                if entry.is_new_tab {
                    icons::PLUS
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
            text(ltr_isolate(&truncate_title(&entry.meta.title, 34)))
                .size(12)
                .color(if is_active {
                    theme.text_primary
                } else {
                    theme.text_muted
                })
                .width(Length::Fill),
            container(
                text(ltr_isolate(&ext_badge))
                    .size(10)
                    .color(theme.text_muted)
            )
            .padding([1, 5])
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
        .spacing(6)
        .align_y(Vertical::Center);

        list_items.push(
            button(item_row)
                .width(Length::Fill)
                .padding([5, 8])
                .style(move |_t, status| theme.icon_button_style(is_active, false, status))
                .on_press(Message::SelectTab(tid))
                .into(),
        );
    }

    let list_view = scrollable(column(list_items).spacing(2))
        .height(Length::Fixed(280.0))
        .width(Length::Fill);

    let panel = container(
        column![header, search_input, actions, list_view]
            .spacing(8)
            .padding(12),
    )
    .width(Length::Fixed(380.0))
    .style(move |_t| container::Style {
        background: Some(Background::Color(theme.tab_active_bg)),
        border: Border {
            color: theme.border,
            width: 1.0,
            radius: 10.0.into(),
        },
        shadow: Shadow {
            color: with_alpha(rgb8(0, 0, 0), 0.55),
            offset: iced::Vector::new(0.0, 6.0),
            blur_radius: 18.0,
        },
        text_color: Some(theme.text_primary),
    });

    let backdrop = mouse_area(
        container(Space::new(Length::Fill, Length::Fill))
            .width(Length::Fill)
            .height(Length::Fill),
    )
    .on_press(Message::CloseTabSearch);

    // Swallow clicks inside the popup card itself so they don't dismiss the popup
    let popup_layer = container(mouse_area(panel).on_press(Message::Noop))
        .padding([6, 10])
        .width(Length::Fill)
        .align_x(if i18n.is_rtl() {
            Horizontal::Right
        } else {
            Horizontal::Left
        });

    stack![backdrop, popup_layer]
        .width(Length::Fill)
        .height(Length::Fill)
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
            text(i18n.t("open_files")).size(13),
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
            text(i18n.t("open_folder")).size(13),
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
            text(i18n.t("drop_zone_title"))
                .size(20)
                .color(theme.text_primary),
            text(i18n.t("drop_zone_subtitle"))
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
        text(i18n.t("no_recent_files"))
            .size(12)
            .color(theme.text_muted)
            .into()
    } else {
        let mut items: Vec<Element<'a, Message>> = Vec::new();
        items.push(
            text(i18n.t("recent_files"))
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

            let row_content = row![
                icons::icon(icons::IMAGE, 13.0, theme.accent),
                text(ltr_isolate(&truncate_title(&label, 22)))
                    .size(12)
                    .wrapping(text::Wrapping::None)
                    .color(theme.text_primary),
                text(ltr_isolate(&truncate_path(&path_display, 38)))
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
    if count <= max_chars || max_chars <= 2 {
        return s.to_string();
    }
    let prefix: String = s.chars().take(max_chars.saturating_sub(1)).collect();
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
