use std::collections::{HashMap, HashSet};

use iced::alignment::{Horizontal, Vertical};
use iced::mouse;
use iced::widget::canvas::{self, Frame, Geometry, Path, Stroke};
use iced::widget::{
    button, column, container, image, row, scrollable, stack, text, text_input, Canvas, Space,
};
use iced::{
    Background, Border, Color, ContentFit, Element, Length, Padding, Point, Rectangle, Renderer,
    Shadow, Size, Theme,
};
use viewer_core::{
    DocPageKey, DocumentLayoutMode, DocumentReadingTheme, DocumentTabState, OfficeBlock,
    OfficeDocument, SearchHit, SearchMatchBox, TabId,
};

use crate::i18n::I18n;
use crate::icons;
use crate::message::Message;
use crate::state::{
    compute_doc_effective_zoom, compute_spread_pairs, doc_page_display_size, TabEntry,
    DOC_PAGE_CAPTION_H, DOC_PAGE_GAP_PX,
};
use crate::theme::{rgb8, ui_text, with_alpha, ViewerTheme};

/// Stable widget ID for the Continuous Document `scrollable` container (for `scroll_to` jumps).
pub fn doc_scroll_id(tab_id: TabId) -> scrollable::Id {
    scrollable::Id::new(format!("ggu_doc_scroll_{}", tab_id.0))
}

/// Stable widget ID for the page jumper input in the Document context bar (`Ctrl+G`).
pub fn doc_page_input_id() -> text_input::Id {
    text_input::Id::new("ggu_doc_page_input")
}

/// Stable widget ID for the Document Search input in the right drawer (`Ctrl+F`).
pub fn doc_search_input_id() -> text_input::Id {
    text_input::Id::new("ggu_doc_search_input")
}

/// Stable widget ID for the inline encrypted PDF password input.
pub fn doc_password_input_id() -> text_input::Id {
    text_input::Id::new("ggu_doc_password_input")
}

/// Main Document Container viewport: dispatches cleanly between the Encrypted PDF password card,
/// Structured Office reflowable reader (`.docx`/`.odt`/`.pptx`), and Paginated raster viewport
/// (`Continuous` | `Single` | `Spread` with on-page search match overlays).
#[allow(clippy::too_many_arguments)]
pub fn view_document_canvas<'a>(
    entry: &'a TabEntry,
    dstate: &'a DocumentTabState,
    page_handles: &'a HashMap<DocPageKey, image::Handle>,
    fallback_handles: &'a HashMap<(TabId, usize), (bool, u16, image::Handle)>,
    thumb_handles: &'a HashMap<usize, image::Handle>,
    page_offsets: &'a [f32],
    visible_range: (usize, usize),
    dpi_bucket: u16,
    viewport_size: (f32, f32),
    password_input: &'a str,
    password_error: Option<&'a str>,
    expanded_slide_notes: &'a HashSet<usize>,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    // 1. Encrypted PDF inline password prompt (password RAM-only, never logged)
    if dstate.password_required {
        return view_password_prompt(entry, password_input, password_error, theme, i18n);
    }

    // 2. Loading state while initial probe runs
    if entry.doc_loading && dstate.page_count == 0 && dstate.office_doc.is_none() {
        return container(
            row![
                icons::icon(icons::DOCUMENT, 18.0, theme.accent),
                ui_text(i18n.t("doc_loading"))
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

    // 3. Error / missing backend fallback when nothing could be probed
    if let Some(err) = entry.error.as_deref() {
        if dstate.page_count == 0 && dstate.office_doc.is_none() {
            return container(
                column![
                    icons::icon(icons::ALERT, 32.0, theme.danger),
                    ui_text(i18n.t("doc_load_failed"))
                        .size(16)
                        .color(theme.text_primary),
                    ui_text(err).size(12).color(theme.text_muted),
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

    // 4. Structured Office Viewport (`.docx`, `.odt`, `.pptx`)
    if let Some(office) = dstate.office_doc.as_ref() {
        return view_office_document(
            office,
            dstate,
            expanded_slide_notes,
            theme,
            i18n,
        );
    }

    // 5. Paginated Document Viewport (`Continuous` | `Single` | `Spread`)
    view_paginated_document(
        entry,
        dstate,
        page_handles,
        fallback_handles,
        thumb_handles,
        page_offsets,
        visible_range,
        dpi_bucket,
        viewport_size,
        theme,
        i18n,
    )
}

fn view_password_prompt<'a>(
    entry: &'a TabEntry,
    password_input: &'a str,
    password_error: Option<&'a str>,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let mut card_items: Vec<Element<'a, Message>> = vec![
        container(icons::icon(icons::LOCK, 32.0, theme.accent))
            .padding(14)
            .style(move |_t| container::Style {
                background: Some(Background::Color(with_alpha(theme.accent, 0.14))),
                border: Border {
                    color: with_alpha(theme.accent, 0.35),
                    width: 1.0,
                    radius: 14.0.into(),
                },
                ..Default::default()
            })
            .into(),
        ui_text(i18n.t("doc_password_title"))
            .size(18)
            .color(theme.text_primary)
            .into(),
        ui_text(&entry.meta.title)
            .size(12)
            .color(theme.text_muted)
            .into(),
        text_input(i18n.t("doc_password_placeholder"), password_input)
            .id(doc_password_input_id())
            .secure(true)
            .on_input(Message::DocPasswordInputChanged)
            .on_submit(Message::DocPasswordSubmit)
            .padding([8, 12])
            .size(13)
            .width(Length::Fill)
            .style(move |_t, status| theme.text_input_style(status))
            .into(),
    ];

    if let Some(err) = password_error {
        card_items.push(ui_text(err).size(11).color(theme.danger).into());
    }

    card_items.push(
        button(
            container(ui_text(i18n.t("doc_unlock_btn")).size(13))
                .center_x(Length::Fill),
        )
        .width(Length::Fill)
        .padding([8, 16])
        .style(move |_t, status| theme.primary_button_style(status))
        .on_press(Message::DocPasswordSubmit)
        .into(),
    );

    let card = container(
        column(card_items)
            .spacing(12)
            .align_x(Horizontal::Center)
            .padding(28),
    )
    .width(Length::Fixed(380.0))
    .style(move |_t| theme.card_style(12.0));

    container(card)
        .width(Length::Fill)
        .height(Length::Fill)
        .center_x(Length::Fill)
        .center_y(Length::Fill)
        .style(move |_t| theme.surface_style())
        .into()
}

#[allow(clippy::too_many_arguments)]
fn view_paginated_document<'a>(
    entry: &'a TabEntry,
    dstate: &'a DocumentTabState,
    page_handles: &'a HashMap<DocPageKey, image::Handle>,
    fallback_handles: &'a HashMap<(TabId, usize), (bool, u16, image::Handle)>,
    thumb_handles: &'a HashMap<usize, image::Handle>,
    page_offsets: &'a [f32],
    visible_range: (usize, usize),
    dpi_bucket: u16,
    viewport_size: (f32, f32),
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    if dstate.page_count == 0 {
        return container(
            ui_text(i18n.t("doc_no_pages"))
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

    let invert = dstate.reading_theme == DocumentReadingTheme::Dark;
    let tab_id = entry.meta.id;
    let active_hit_idx = dstate.active_hit;
    let (cur_pw, cur_ph) = dstate
        .page_sizes_pt
        .get(dstate.current_page)
        .copied()
        .unwrap_or((612.0, 792.0));
    let shared_eff_zoom = compute_doc_effective_zoom(
        dstate.zoom_mode,
        dstate.zoom,
        cur_pw,
        cur_ph,
        viewport_size.0,
        viewport_size.1,
        dstate.layout_mode,
        dstate.rotation_deg,
    );

    let render_page_card = |page_idx: usize| -> Element<'a, Message> {
        let (disp_w, disp_h) = doc_page_display_size(
            &dstate.page_sizes_pt,
            page_idx,
            shared_eff_zoom,
            dstate.rotation_deg,
        );

        let key = DocPageKey {
            tab_id,
            page_index: page_idx,
            dpi_bucket,
            invert,
            rotation_deg: dstate.rotation_deg,
        };

        // Zero-white-flash lookup: exact DPI handle -> matching (invert, rot) fallback -> any fallback -> thumbnail
        let resolved_handle: Option<&image::Handle> = page_handles
            .get(&key)
            .or_else(|| {
                fallback_handles
                    .get(&(tab_id, page_idx))
                    .filter(|(inv, rot, _)| *inv == invert && *rot == dstate.rotation_deg)
                    .map(|(_, _, h)| h)
            })
            .or_else(|| {
                fallback_handles
                    .get(&(tab_id, page_idx))
                    .filter(|(_, rot, _)| *rot == dstate.rotation_deg)
                    .map(|(_, _, h)| h)
            })
            .or_else(|| {
                (dstate.rotation_deg == 0)
                    .then(|| thumb_handles.get(&page_idx))
                    .flatten()
            });

        let page_hits: Vec<(bool, Vec<SearchMatchBox>)> = dstate
            .search_hits
            .iter()
            .enumerate()
            .filter(|(_, h)| h.page_index == page_idx && !h.boxes.is_empty())
            .map(|(i, h)| (active_hit_idx == Some(i), h.boxes.clone()))
            .collect();

        let page_bg = match dstate.reading_theme {
            DocumentReadingTheme::Original => rgb8(255, 255, 255),
            DocumentReadingTheme::Dark => rgb8(24, 22, 27),
            DocumentReadingTheme::Sepia => rgb8(246, 232, 203),
        };

        let inner: Element<'a, Message> = if let Some(handle) = resolved_handle {
            let img_el: Element<'a, Message> = image(handle.clone())
                .width(Length::Fixed(disp_w))
                .height(Length::Fixed(disp_h))
                .content_fit(ContentFit::Fill)
                .into();

            if page_hits.is_empty() {
                img_el
            } else {
                let overlay = Canvas::new(SearchOverlayCanvas {
                    hits: page_hits,
                    theme,
                })
                .width(Length::Fixed(disp_w))
                .height(Length::Fixed(disp_h));
                stack![img_el, overlay]
                    .width(Length::Fixed(disp_w))
                    .height(Length::Fixed(disp_h))
                    .into()
            }
        } else {
            let is_cur = page_idx == dstate.current_page;
            button(
                container(
                    column![
                        icons::icon(icons::DOCUMENT, 22.0, theme.text_muted),
                        ui_text(format!("{} {}", i18n.t("anim_page"), page_idx + 1))
                            .size(12)
                            .color(if is_cur {
                                theme.accent
                            } else {
                                theme.text_muted
                            }),
                    ]
                    .spacing(6)
                    .align_x(Horizontal::Center),
                )
                .width(Length::Fixed(disp_w))
                .height(Length::Fixed(disp_h))
                .center_x(Length::Fill)
                .center_y(Length::Fill),
            )
            .padding(0)
            .style(move |_t, _status| button::Style {
                background: Some(Background::Color(page_bg)),
                text_color: theme.text_muted,
                border: Border::default(),
                shadow: Shadow::default(),
            })
            .on_press(Message::DocGotoPage(page_idx))
            .into()
        };

        let is_current = page_idx == dstate.current_page;
        container(inner)
            .width(Length::Fixed(disp_w))
            .height(Length::Fixed(disp_h))
            .style(move |_t| container::Style {
                background: Some(Background::Color(page_bg)),
                border: Border {
                    color: if is_current && dstate.layout_mode == DocumentLayoutMode::Continuous {
                        with_alpha(theme.accent, 0.7)
                    } else {
                        theme.border
                    },
                    width: if is_current && dstate.layout_mode == DocumentLayoutMode::Continuous {
                        1.5
                    } else {
                        1.0
                    },
                    radius: 3.0.into(),
                },
                shadow: Shadow {
                    color: with_alpha(rgb8(0, 0, 0), 0.35),
                    offset: iced::Vector::new(0.0, 3.0),
                    blur_radius: 10.0,
                },
                ..Default::default()
            })
            .into()
    };

    let scroll_el: Element<'a, Message> = match dstate.layout_mode {
        DocumentLayoutMode::Single => {
            let content = column![render_page_card(dstate.current_page)]
                .align_x(Horizontal::Center)
                .width(Length::Fill)
                .padding(20);
            scrollable(content)
                .width(Length::Fill)
                .height(Length::Fill)
                .into()
        }
        DocumentLayoutMode::Spread => {
            let pairs = compute_spread_pairs(
                dstate.page_count,
                dstate.cover_page_offset,
                dstate.rtl_reading,
            );
            let pair = pairs
                .iter()
                .copied()
                .find(|(l, r)| *l == Some(dstate.current_page) || *r == Some(dstate.current_page))
                .or_else(|| pairs.first().copied())
                .unwrap_or((Some(dstate.current_page), None));

            let mut spread_items: Vec<Element<'a, Message>> = Vec::with_capacity(2);
            if let Some(lp) = pair.0 {
                spread_items.push(render_page_card(lp));
            }
            if let Some(rp) = pair.1 {
                spread_items.push(render_page_card(rp));
            }
            let content = column![row(spread_items).spacing(12).align_y(Vertical::Center)]
                .align_x(Horizontal::Center)
                .width(Length::Fill)
                .padding(20);
            scrollable(content)
                .width(Length::Fill)
                .height(Length::Fill)
                .into()
        }
        DocumentLayoutMode::Continuous => {
            // True O(1) virtualized Continuous scroll using prefix-sum Y-offset spacers!
            let total_pages = dstate.page_count;
            let first_vis = visible_range.0.min(total_pages.saturating_sub(1));
            let last_vis = visible_range
                .1
                .max(first_vis)
                .min(total_pages.saturating_sub(1));
            let render_start = first_vis.saturating_sub(1);
            let render_end = (last_vis + 1).min(total_pages.saturating_sub(1));

            let has_offsets = page_offsets.len() == total_pages + 1;
            let top_spacer_px = if has_offsets {
                page_offsets[render_start].max(0.0)
            } else {
                16.0
            };
            let bottom_spacer_px = if has_offsets {
                let total_h = page_offsets[total_pages];
                (total_h - page_offsets[render_end + 1]).max(0.0)
            } else {
                16.0
            };

            let mut stack_items: Vec<Element<'a, Message>> =
                Vec::with_capacity((render_end - render_start) + 4);
            if top_spacer_px > 0.5 {
                stack_items.push(Space::with_height(Length::Fixed(top_spacer_px)).into());
            }

            for p in render_start..=render_end {
                let (_, disp_h) = doc_page_display_size(
                    &dstate.page_sizes_pt,
                    p,
                    shared_eff_zoom,
                    dstate.rotation_deg,
                );
                let slot_h = if has_offsets {
                    (page_offsets[p + 1] - page_offsets[p]).max(disp_h)
                } else {
                    disp_h + DOC_PAGE_CAPTION_H + DOC_PAGE_GAP_PX
                };
                let caption = container(
                    ui_text(format!(
                        "{} {} / {}",
                        i18n.t("anim_page"),
                        p + 1,
                        total_pages
                    ))
                    .size(10)
                    .wrapping(text::Wrapping::None)
                    .color(theme.text_muted),
                )
                .height(Length::Fixed(DOC_PAGE_CAPTION_H))
                .align_y(Vertical::Center);

                let slot = container(
                    column![render_page_card(p), caption]
                        .spacing(0)
                        .align_x(Horizontal::Center),
                )
                .width(Length::Fill)
                .height(Length::Fixed(slot_h))
                .align_x(Horizontal::Center)
                .align_y(Vertical::Top);
                stack_items.push(slot.into());
            }

            if bottom_spacer_px > 0.5 {
                stack_items.push(Space::with_height(Length::Fixed(bottom_spacer_px)).into());
            }

            let content = column(stack_items)
                .spacing(0)
                .align_x(Horizontal::Center)
                .width(Length::Fill);

            scrollable(content)
                .id(doc_scroll_id(tab_id))
                .on_scroll(|vp| Message::DocScrolled(vp.absolute_offset().y, vp.bounds().height))
                .width(Length::Fill)
                .height(Length::Fill)
                .into()
        }
    };

    container(scroll_el)
        .width(Length::Fill)
        .height(Length::Fill)
        .style(move |_t| theme.surface_style())
        .into()
}

struct OfficePalette {
    paper_bg: Color,
    card_bg: Color,
    ink_primary: Color,
    ink_muted: Color,
    border: Color,
    table_header_bg: Color,
    accent: Color,
}

fn office_palette(reading_theme: DocumentReadingTheme, theme: ViewerTheme) -> OfficePalette {
    match reading_theme {
        DocumentReadingTheme::Original => OfficePalette {
            paper_bg: rgb8(236, 237, 242),
            card_bg: rgb8(252, 252, 254),
            ink_primary: rgb8(24, 24, 30),
            ink_muted: rgb8(96, 98, 110),
            border: rgb8(210, 212, 220),
            table_header_bg: rgb8(238, 240, 246),
            accent: theme.accent,
        },
        DocumentReadingTheme::Dark => OfficePalette {
            paper_bg: theme.surface_bg,
            card_bg: theme.tab_active_bg,
            ink_primary: theme.text_primary,
            ink_muted: theme.text_muted,
            border: theme.border,
            table_header_bg: theme.tab_inactive_bg,
            accent: theme.accent,
        },
        DocumentReadingTheme::Sepia => OfficePalette {
            paper_bg: rgb8(230, 217, 192),
            card_bg: rgb8(246, 236, 214),
            ink_primary: rgb8(46, 34, 22),
            ink_muted: rgb8(112, 92, 68),
            border: rgb8(208, 190, 158),
            table_header_bg: rgb8(235, 222, 196),
            accent: theme.accent,
        },
    }
}

fn view_office_document<'a>(
    office: &'a OfficeDocument,
    dstate: &'a DocumentTabState,
    expanded_slide_notes: &'a HashSet<usize>,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let pal = office_palette(dstate.reading_theme, theme);
    let scale = dstate.font_scale.clamp(0.7, 2.0);
    let hit_blocks: HashSet<usize> = dstate
        .search_hits
        .iter()
        .filter_map(|h| h.block_index)
        .collect();
    let active_block: Option<usize> = dstate
        .active_hit
        .and_then(|idx| dstate.search_hits.get(idx))
        .and_then(|h| h.block_index);

    let mut rendered_blocks: Vec<Element<'a, Message>> = Vec::with_capacity(office.blocks.len());

    if office.blocks.is_empty() {
        rendered_blocks.push(
            ui_text(i18n.t("doc_empty_office"))
                .size(13.0 * scale)
                .color(pal.ink_muted)
                .into(),
        );
    } else {
        for (idx, block) in office.blocks.iter().enumerate() {
            let is_active_hit = active_block == Some(idx);
            let is_hit = hit_blocks.contains(&idx);
            let el = render_office_block(
                block,
                scale,
                expanded_slide_notes,
                &pal,
                theme,
                i18n,
            );
            if is_active_hit || is_hit {
                let tint = if is_active_hit {
                    with_alpha(pal.accent, 0.22)
                } else {
                    with_alpha(rgb8(250, 204, 21), 0.20)
                };
                let border_col = if is_active_hit {
                    pal.accent
                } else {
                    with_alpha(rgb8(234, 179, 8), 0.65)
                };
                rendered_blocks.push(
                    container(el)
                        .width(Length::Fill)
                        .padding([6, 10])
                        .style(move |_t| container::Style {
                            background: Some(Background::Color(tint)),
                            border: Border {
                                color: border_col,
                                width: if is_active_hit { 1.5 } else { 1.0 },
                                radius: 6.0.into(),
                            },
                            ..Default::default()
                        })
                        .into(),
                );
            } else {
                rendered_blocks.push(el);
            }
        }
    }

    let is_slides = office.format == viewer_core::DocumentFormat::Pptx;
    let body_el: Element<'a, Message> = if is_slides {
        column(rendered_blocks)
            .spacing(16)
            .max_width(820.0)
            .width(Length::Fill)
            .into()
    } else {
        let card_bg = pal.card_bg;
        let card_border = pal.border;
        container(
            column(rendered_blocks)
                .spacing(10)
                .width(Length::Fill)
                .padding(Padding {
                    top: 28.0,
                    right: 32.0,
                    bottom: 36.0,
                    left: 32.0,
                }),
        )
        .max_width(820.0)
        .width(Length::Fill)
        .style(move |_t| container::Style {
            background: Some(Background::Color(card_bg)),
            border: Border {
                color: card_border,
                width: 1.0,
                radius: 8.0.into(),
            },
            shadow: Shadow {
                color: with_alpha(rgb8(0, 0, 0), 0.18),
                offset: iced::Vector::new(0.0, 2.0),
                blur_radius: 8.0,
            },
            ..Default::default()
        })
        .into()
    };

    let paper_bg = pal.paper_bg;
    container(
        scrollable(
            container(body_el)
                .width(Length::Fill)
                .center_x(Length::Fill)
                .padding(20),
        )
        .width(Length::Fill)
        .height(Length::Fill),
    )
    .width(Length::Fill)
    .height(Length::Fill)
    .style(move |_t| container::Style {
        background: Some(Background::Color(paper_bg)),
        ..Default::default()
    })
    .into()
}

fn render_office_block<'a>(
    block: &'a OfficeBlock,
    scale: f32,
    expanded_slide_notes: &'a HashSet<usize>,
    pal: &OfficePalette,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    match block {
        OfficeBlock::Heading { level, text } => {
            let base = match level {
                1 => 23.0,
                2 => 19.0,
                3 => 16.5,
                _ => 15.0,
            };
            let color = if *level <= 2 {
                pal.accent
            } else {
                pal.ink_primary
            };
            container(ui_text(text).size(base * scale).color(color))
                .padding(Padding {
                    top: if *level == 1 { 8.0 } else { 4.0 },
                    right: 0.0,
                    bottom: 2.0,
                    left: 0.0,
                })
                .into()
        }
        OfficeBlock::Paragraph(txt) => ui_text(txt)
            .size(14.0 * scale)
            .color(pal.ink_primary)
            .into(),
        OfficeBlock::ListItem(txt) => row![
            ui_text("\u{2022}")
                .size(14.0 * scale)
                .color(pal.accent)
                .width(Length::Fixed(14.0)),
            ui_text(txt)
                .size(14.0 * scale)
                .color(pal.ink_primary)
                .width(Length::Fill),
        ]
        .spacing(6)
        .padding(Padding {
            top: 0.0,
            right: 0.0,
            bottom: 0.0,
            left: 12.0,
        })
        .into(),
        OfficeBlock::Table(rows) => {
            let border_col = pal.border;
            let header_bg = pal.table_header_bg;
            let ink = pal.ink_primary;
            let mut row_els: Vec<Element<'a, Message>> = Vec::with_capacity(rows.len());
            for (r_idx, r) in rows.iter().enumerate() {
                let mut cell_els: Vec<Element<'a, Message>> = Vec::with_capacity(r.len());
                for cell in r {
                    cell_els.push(
                        container(ui_text(cell).size(12.5 * scale).color(ink))
                            .width(Length::FillPortion(1))
                            .padding([5, 8])
                            .style(move |_t| container::Style {
                                background: if r_idx == 0 {
                                    Some(Background::Color(header_bg))
                                } else {
                                    None
                                },
                                border: Border {
                                    color: border_col,
                                    width: 0.5,
                                    radius: 0.0.into(),
                                },
                                ..Default::default()
                            })
                            .into(),
                    );
                }
                row_els.push(row(cell_els).width(Length::Fill).into());
            }
            container(column(row_els).width(Length::Fill))
                .width(Length::Fill)
                .style(move |_t| container::Style {
                    border: Border {
                        color: border_col,
                        width: 1.0,
                        radius: 4.0.into(),
                    },
                    ..Default::default()
                })
                .into()
        }
        OfficeBlock::Slide {
            index,
            title,
            blocks,
            notes,
        } => {
            let slide_idx = *index;
            let mut items: Vec<Element<'a, Message>> = vec![row![
                container(
                    ui_text(format!("{} {}", i18n.t("doc_slide"), slide_idx + 1))
                        .size(10)
                        .wrapping(text::Wrapping::None)
                        .color(pal.accent),
                )
                .padding([2, 8])
                .style(move |_t| container::Style {
                    background: Some(Background::Color(with_alpha(theme.accent, 0.14))),
                    border: Border {
                        color: with_alpha(theme.accent, 0.35),
                        width: 1.0,
                        radius: 10.0.into(),
                    },
                    ..Default::default()
                }),
                ui_text(title)
                    .size(18.0 * scale)
                    .color(pal.ink_primary)
                    .width(Length::Fill),
            ]
            .spacing(10)
            .align_y(Vertical::Center)
            .into()];

            for inner in blocks {
                items.push(render_office_block(
                    inner,
                    scale,
                    expanded_slide_notes,
                    pal,
                    theme,
                    i18n,
                ));
            }

            if let Some(note_text) = notes.as_deref().filter(|s| !s.trim().is_empty()) {
                let expanded = expanded_slide_notes.contains(&slide_idx);
                let toggle_lbl = if expanded {
                    i18n.t("doc_hide_notes")
                } else {
                    i18n.t("doc_show_notes")
                };
                items.push(
                    button(
                        row![
                            icons::icon(icons::CHEVRON_DOWN, 12.0, pal.accent),
                            ui_text(toggle_lbl)
                                .size(11)
                                .wrapping(text::Wrapping::None)
                                .color(pal.accent),
                        ]
                        .spacing(5)
                        .align_y(Vertical::Center),
                    )
                    .padding([4, 8])
                    .style(move |_t, status| theme.icon_button_style(expanded, false, status))
                    .on_press(Message::DocToggleSlideNotes(slide_idx))
                    .into(),
                );
                if expanded {
                    let note_bg = pal.table_header_bg;
                    let note_border = pal.border;
                    let note_ink = pal.ink_muted;
                    items.push(
                        container(ui_text(note_text).size(12.5 * scale).color(note_ink))
                            .width(Length::Fill)
                            .padding([8, 12])
                            .style(move |_t| container::Style {
                                background: Some(Background::Color(note_bg)),
                                border: Border {
                                    color: note_border,
                                    width: 1.0,
                                    radius: 6.0.into(),
                                },
                                ..Default::default()
                            })
                            .into(),
                    );
                }
            }

            let card_bg = pal.card_bg;
            let card_border = pal.border;
            container(column(items).spacing(10).padding(22))
                .width(Length::Fill)
                .style(move |_t| container::Style {
                    background: Some(Background::Color(card_bg)),
                    border: Border {
                        color: card_border,
                        width: 1.0,
                        radius: 10.0.into(),
                    },
                    shadow: Shadow {
                        color: with_alpha(rgb8(0, 0, 0), 0.16),
                        offset: iced::Vector::new(0.0, 2.0),
                        blur_radius: 8.0,
                    },
                    ..Default::default()
                })
                .into()
        }
    }
}

/// Lightweight canvas overlay rendering normalized `0..=1` search match boxes over a rendered page.
struct SearchOverlayCanvas {
    hits: Vec<(bool, Vec<SearchMatchBox>)>,
    theme: ViewerTheme,
}

impl canvas::Program<Message> for SearchOverlayCanvas {
    type State = ();

    fn draw(
        &self,
        _state: &Self::State,
        renderer: &Renderer,
        _theme: &Theme,
        bounds: Rectangle,
        _cursor: mouse::Cursor,
    ) -> Vec<Geometry> {
        let mut frame = Frame::new(renderer, bounds.size());
        let Size { width, height } = bounds.size();
        if width <= 2.0 || height <= 2.0 {
            return vec![frame.into_geometry()];
        }

        for (is_active, boxes) in &self.hits {
            let fill = if *is_active {
                with_alpha(self.theme.accent, 0.42)
            } else {
                with_alpha(rgb8(250, 204, 21), 0.34)
            };
            let stroke_col = if *is_active {
                self.theme.accent
            } else {
                with_alpha(rgb8(234, 179, 8), 0.8)
            };
            for b in boxes {
                let x = (b.x0.clamp(0.0, 1.0)) * width;
                let y = (b.y0.clamp(0.0, 1.0)) * height;
                let w = ((b.x1 - b.x0).clamp(0.005, 1.0)) * width;
                let h = ((b.y1 - b.y0).clamp(0.008, 1.0)) * height;
                let rect_pos = Point::new(x, y);
                let rect_sz = Size::new(w.max(4.0), h.max(6.0));
                frame.fill_rectangle(rect_pos, rect_sz, fill);
                frame.stroke(
                    &Path::rectangle(rect_pos, rect_sz),
                    Stroke::default()
                        .with_color(stroke_col)
                        .with_width(if *is_active { 1.5 } else { 1.0 }),
                );
            }
        }

        vec![frame.into_geometry()]
    }
}

/// Helper to keep SearchHit imported cleanly for callers / tests.
#[allow(dead_code)]
pub fn count_hits_on_page(hits: &[SearchHit], page_index: usize) -> usize {
    hits.iter().filter(|h| h.page_index == page_index).count()
}
