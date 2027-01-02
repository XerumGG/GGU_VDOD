use iced::alignment::{Horizontal, Vertical};
use iced::mouse;
use iced::widget::canvas::{self, fill, Frame, Geometry, Path, Stroke, Text as CanvasText};
use iced::widget::{
    button, column, container, row, scrollable, slider, text, text_input, Canvas, Space,
};
use iced::{
    Background, Border, Color, Element, Length, Padding, Point, Rectangle, Renderer, Size, Theme,
};
use std::sync::Arc;
use viewer_core::{
    extract_glyph_outline, FontDocument, FontFace, FontSpecimenPreset, FontTabState, FontViewMode,
    GlyphEntry, GlyphOutline, OutlineCmd, TabId,
};

use crate::i18n::{ltr_isolate, I18n};
use crate::icons;
use crate::message::Message;
use crate::state::visible_fixed_row_range;
use crate::theme::{rgb8, ui_text, with_alpha, ViewerTheme};

/// Fixed tile dimensions and row pitch for O(1) virtualized glyph grid.
pub const FONT_GLYPH_TILE_W: f32 = 84.0;
pub const FONT_GLYPH_TILE_H: f32 = 88.0;
pub const FONT_GLYPH_GAP: f32 = 6.0;
pub const FONT_GLYPH_ROW_HEIGHT: f32 = FONT_GLYPH_TILE_H + FONT_GLYPH_GAP;
/// Max rows inside one `scrollable` coordinate space (`10_000 * 94.0 = 940_000 px`),
/// keeping total spacer height strictly below 1M px to avoid `f32` precision glitches at 65,535+ glyphs.
pub const FONT_GLYPH_VIRTUAL_MAX_ROWS: usize = 10_000;
/// Overscan rows rendered above and below the viewport.
pub const FONT_GLYPH_OVERSCAN_ROWS: usize = 2;

/// Fixed Waterfall point sizes (px).
pub const WATERFALL_SIZES_PX: [f32; 8] = [12.0, 16.0, 20.0, 24.0, 32.0, 48.0, 64.0, 96.0];

/// Stable widget ID for the virtualized Glyph Grid `scrollable`.
pub fn font_glyph_scroll_id(tab_id: TabId) -> scrollable::Id {
    scrollable::Id::new(format!("ggu_font_glyph_scroll_{}", tab_id.0))
}

/// Stable widget ID for the Specimen editable sample text input.
pub fn font_specimen_input_id() -> text_input::Id {
    text_input::Id::new("ggu_font_specimen_input")
}

/// Computed O(1) virtualized grid window for up to 65,535+ glyphs with f32-safe segmentation.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct FontGlyphGridWindow {
    pub cols: usize,
    pub total_rows: usize,
    pub segment_start_row: usize,
    pub segment_end_row: usize,
    pub visible_start_row: usize,
    pub visible_end_row: usize,
    pub top_spacer_h: f32,
    pub bottom_spacer_h: f32,
    pub needs_segmentation: bool,
}

/// Compute column count and O(1) visible row slice for the Glyph Grid.
pub fn compute_font_glyph_grid_window(
    total_glyphs: usize,
    viewport_w: f32,
    viewport_h: f32,
    scroll_y: f32,
    requested_segment_start_row: usize,
    overscan_rows: usize,
) -> FontGlyphGridWindow {
    let usable_w = (viewport_w - 32.0).max(FONT_GLYPH_TILE_W);
    let cols = ((usable_w + FONT_GLYPH_GAP) / (FONT_GLYPH_TILE_W + FONT_GLYPH_GAP))
        .floor()
        .max(1.0) as usize;
    if total_glyphs == 0 {
        return FontGlyphGridWindow {
            cols,
            total_rows: 0,
            segment_start_row: 0,
            segment_end_row: 0,
            visible_start_row: 0,
            visible_end_row: 0,
            top_spacer_h: 0.0,
            bottom_spacer_h: 0.0,
            needs_segmentation: false,
        };
    }

    let total_rows = total_glyphs.div_ceil(cols);
    let needs_segmentation = total_rows > FONT_GLYPH_VIRTUAL_MAX_ROWS;
    let max_seg_start = total_rows.saturating_sub(FONT_GLYPH_VIRTUAL_MAX_ROWS);
    let segment_start_row = if needs_segmentation {
        requested_segment_start_row.min(max_seg_start)
    } else {
        0
    };
    let segment_end_row = if needs_segmentation {
        segment_start_row
            .saturating_add(FONT_GLYPH_VIRTUAL_MAX_ROWS)
            .min(total_rows)
    } else {
        total_rows
    };
    let segment_len = segment_end_row.saturating_sub(segment_start_row);
    let (local_start, local_end) = visible_fixed_row_range(
        segment_len,
        FONT_GLYPH_ROW_HEIGHT,
        scroll_y,
        viewport_h,
        overscan_rows,
    );
    let top_spacer_h = (local_start as f32) * FONT_GLYPH_ROW_HEIGHT;
    let bottom_spacer_h = (segment_len.saturating_sub(local_end) as f32) * FONT_GLYPH_ROW_HEIGHT;

    FontGlyphGridWindow {
        cols,
        total_rows,
        segment_start_row,
        segment_end_row,
        visible_start_row: segment_start_row + local_start,
        visible_end_row: segment_start_row + local_end,
        top_spacer_h,
        bottom_spacer_h,
        needs_segmentation,
    }
}

/// Main Font Studio viewport switching cleanly between `Waterfall`, `Specimen`, `Glyphs`, and `Anatomy`.
#[allow(clippy::too_many_arguments)]
pub fn view_font_canvas<'a>(
    tab_id: TabId,
    fstate: &'a FontTabState,
    glyph_scroll_y: f32,
    glyph_segment_start_row: usize,
    viewport_w: f32,
    viewport_h: f32,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    if fstate.is_loading {
        return container(
            row![
                icons::icon(icons::FONT, 18.0, theme.accent),
                ui_text(i18n.t("font_loading"))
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

    if let Some(err) = fstate.error_message.as_deref() {
        return container(
            column![
                icons::icon(icons::ALERT, 30.0, theme.danger),
                ui_text(i18n.t("font_load_failed"))
                    .size(15)
                    .color(theme.text_primary),
                ui_text(ltr_isolate(err))
                    .size(12)
                    .color(theme.text_muted),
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

    let Some(doc) = fstate.doc.as_ref() else {
        return container(Space::new(Length::Fill, Length::Fill))
            .width(Length::Fill)
            .height(Length::Fill)
            .style(move |_t| theme.surface_style())
            .into();
    };

    let Some(face) = doc.face(fstate.active_face_index) else {
        return container(Space::new(Length::Fill, Length::Fill))
            .width(Length::Fill)
            .height(Length::Fill)
            .style(move |_t| theme.surface_style())
            .into();
    };

    match fstate.view_mode {
        FontViewMode::Waterfall => view_waterfall(doc, face, fstate, theme, i18n),
        FontViewMode::Specimen => view_specimen(doc, face, fstate, theme, i18n),
        FontViewMode::Glyphs => view_glyph_grid(
            tab_id,
            doc,
            face,
            fstate,
            glyph_scroll_y,
            glyph_segment_start_row,
            viewport_w,
            viewport_h,
            theme,
            i18n,
        ),
        FontViewMode::Anatomy => view_anatomy(doc, face, fstate, theme, i18n),
    }
}

fn view_waterfall<'a>(
    doc: &'a Arc<FontDocument>,
    face: &'a FontFace,
    fstate: &'a FontTabState,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let sample = if fstate.sample_text.is_empty() {
        fstate.specimen_preset.sample_text().to_string()
    } else {
        fstate.sample_text.clone()
    };

    let input_bar = container(
        row![
            ui_text(i18n.t("font_mode_waterfall"))
                .size(11)
                .color(theme.accent)
                .wrapping(text::Wrapping::None),
            text_input(i18n.t("font_specimen_placeholder"), &fstate.sample_text)
                .id(font_specimen_input_id())
                .on_input(Message::FontSampleTextChanged)
                .padding([5, 10])
                .size(12)
                .width(Length::Fill)
                .style(move |_t, status| theme.text_input_style(status)),
            preset_pills_row(fstate.specimen_preset, theme, i18n),
        ]
        .spacing(8)
        .align_y(Vertical::Center)
        .padding([8, 14]),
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

    let mut rows: Vec<Element<'a, Message>> = Vec::with_capacity(WATERFALL_SIZES_PX.len());
    for &px in &WATERFALL_SIZES_PX {
        let line_h = (px * fstate.line_height.max(1.15) + 16.0).max(34.0);
        let canvas_el = Canvas::new(VectorRunCanvas {
            doc: Arc::clone(doc),
            face_index: fstate.active_face_index,
            text: sample.clone(),
            size_px: px,
            tracking: fstate.tracking,
            line_height_mult: fstate.line_height,
            axis_values: fstate.axis_values.clone(),
            show_guides: fstate.show_metrics,
            single_line: true,
            theme,
        })
        .width(Length::Fill)
        .height(Length::Fixed(line_h));

        let label = container(
            ui_text(ltr_isolate(&format!("{} px", px as u32)))
                .size(11)
                .wrapping(text::Wrapping::None)
                .color(theme.text_muted),
        )
        .width(Length::Fixed(56.0))
        .align_x(Horizontal::Right)
        .padding([0, 8]);

        let row_card = container(
            row![label, canvas_el]
                .spacing(6)
                .align_y(Vertical::Center)
                .padding([4, 12]),
        )
        .width(Length::Fill)
        .style(move |_t| container::Style {
            background: Some(Background::Color(theme.surface_bg)),
            border: Border {
                color: with_alpha(theme.border, 0.55),
                width: 1.0,
                radius: 0.0.into(),
            },
            ..Default::default()
        });
        rows.push(row_card.into());
    }

    let _ = face;
    column![
        input_bar,
        scrollable(column(rows).spacing(0).padding(Padding {
            top: 4.0,
            right: 0.0,
            bottom: 24.0,
            left: 0.0,
        }))
        .width(Length::Fill)
        .height(Length::Fill),
    ]
    .width(Length::Fill)
    .height(Length::Fill)
    .into()
}

fn view_specimen<'a>(
    doc: &'a Arc<FontDocument>,
    face: &'a FontFace,
    fstate: &'a FontTabState,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let controls = container(
        column![
            row![
                text_input(i18n.t("font_specimen_placeholder"), &fstate.sample_text)
                    .id(font_specimen_input_id())
                    .on_input(Message::FontSampleTextChanged)
                    .padding([6, 10])
                    .size(13)
                    .width(Length::Fill)
                    .style(move |_t, status| theme.text_input_style(status)),
                preset_pills_row(fstate.specimen_preset, theme, i18n),
            ]
            .spacing(10)
            .align_y(Vertical::Center),
            row![
                ui_text(i18n.t("font_size"))
                    .size(11)
                    .color(theme.text_muted),
                slider(12.0_f32..=192.0_f32, fstate.specimen_size_px, Message::FontSetSpecimenSize)
                    .step(1.0_f32)
                    .width(Length::Fixed(180.0)),
                ui_text(ltr_isolate(&format!("{} px", fstate.specimen_size_px.round() as u32)))
                    .size(11)
                    .color(theme.text_primary)
                    .width(Length::Fixed(48.0)),
                Space::with_width(Length::Fixed(12.0)),
                ui_text(i18n.t("font_tracking"))
                    .size(11)
                    .color(theme.text_muted),
                slider(-4.0_f32..=24.0_f32, fstate.tracking, Message::FontSetTracking)
                    .step(0.25_f32)
                    .width(Length::Fixed(150.0)),
                ui_text(ltr_isolate(&format!("{:+.2}", fstate.tracking)))
                    .size(11)
                    .color(theme.text_primary)
                    .width(Length::Fixed(44.0)),
                Space::with_width(Length::Fill),
                ui_text(ltr_isolate(&format!(
                    "{} {}",
                    face.metadata.family, face.metadata.subfamily
                )))
                .size(11)
                .color(theme.text_muted)
                .wrapping(text::Wrapping::None),
            ]
            .spacing(8)
            .align_y(Vertical::Center),
        ]
        .spacing(8)
        .padding([10, 14]),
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

    let sample = if fstate.sample_text.is_empty() {
        fstate.specimen_preset.sample_text().to_string()
    } else {
        fstate.sample_text.clone()
    };

    let guide_legend: Element<'a, Message> = if fstate.show_metrics {
        let upm = face.metrics.units_per_em.max(1);
        let mut items: Vec<Element<'a, Message>> = vec![
            metric_chip(i18n.t("font_guide_ascender"), face.metrics.ascender, upm, theme.accent, theme),
            metric_chip(i18n.t("font_guide_baseline"), 0.0, upm, theme.text_muted, theme),
            metric_chip(i18n.t("font_guide_descender"), face.metrics.descender, upm, rgb8(249, 115, 22), theme),
        ];
        if let Some(cap) = face.metrics.cap_height {
            items.insert(1, metric_chip(i18n.t("font_guide_cap"), cap, upm, rgb8(56, 189, 248), theme));
        }
        if let Some(xh) = face.metrics.x_height {
            items.insert(2, metric_chip(i18n.t("font_guide_x_height"), xh, upm, rgb8(52, 211, 153), theme));
        }
        container(row(items).spacing(10).align_y(Vertical::Center))
            .padding([6, 14])
            .width(Length::Fill)
            .style(move |_t| container::Style {
                background: Some(Background::Color(theme.tab_inactive_bg)),
                border: Border {
                    color: with_alpha(theme.border, 0.7),
                    width: 1.0,
                    radius: 0.0.into(),
                },
                ..Default::default()
            })
            .into()
    } else {
        Space::new(Length::Shrink, Length::Shrink).into()
    };

    let canvas_el = Canvas::new(VectorRunCanvas {
        doc: Arc::clone(doc),
        face_index: fstate.active_face_index,
        text: sample,
        size_px: fstate.specimen_size_px,
        tracking: fstate.tracking,
        line_height_mult: fstate.line_height,
        axis_values: fstate.axis_values.clone(),
        show_guides: fstate.show_metrics,
        single_line: false,
        theme,
    })
    .width(Length::Fill)
    .height(Length::Fill);

    column![
        controls,
        guide_legend,
        container(canvas_el)
            .width(Length::Fill)
            .height(Length::Fill)
            .padding(16)
            .style(move |_t| theme.surface_style()),
    ]
    .width(Length::Fill)
    .height(Length::Fill)
    .into()
}

fn metric_chip<'a>(
    label: &'a str,
    val: f32,
    upm: u16,
    color: Color,
    theme: ViewerTheme,
) -> Element<'a, Message> {
    row![
        container(Space::new(Length::Fixed(8.0), Length::Fixed(3.0)))
            .width(Length::Fixed(8.0))
            .height(Length::Fixed(3.0))
            .style(move |_t| container::Style {
                background: Some(Background::Color(color)),
                border: Border {
                    color: Color::TRANSPARENT,
                    width: 0.0,
                    radius: 2.0.into(),
                },
                ..Default::default()
            }),
        ui_text(format!("{label}: {}", ltr_isolate(&format!("{val:.0}/{upm}"))))
            .size(10)
            .wrapping(text::Wrapping::None)
            .color(theme.text_muted),
    ]
    .spacing(5)
    .align_y(Vertical::Center)
    .into()
}

fn preset_pills_row<'a>(
    active: FontSpecimenPreset,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let presets = [
        (FontSpecimenPreset::Pangram, i18n.t("font_preset_pangram")),
        (FontSpecimenPreset::Code, i18n.t("font_preset_code")),
        (FontSpecimenPreset::Numbers, i18n.t("font_preset_numbers")),
        (
            FontSpecimenPreset::Multilingual,
            i18n.t("font_preset_multilingual"),
        ),
    ];
    let mut items: Vec<Element<'a, Message>> = Vec::with_capacity(presets.len());
    for (p, lbl) in presets {
        let is_active = active == p;
        let fg = if is_active {
            theme.accent
        } else {
            theme.text_muted
        };
        items.push(
            button(
                ui_text(lbl)
                    .size(11)
                    .wrapping(text::Wrapping::None)
                    .color(fg),
            )
            .padding([4, 8])
            .style(move |_t, status| theme.icon_button_style(is_active, false, status))
            .on_press(Message::FontSelectPreset(p))
            .into(),
        );
    }
    row(items).spacing(3).align_y(Vertical::Center).into()
}

#[allow(clippy::too_many_arguments)]
fn view_glyph_grid<'a>(
    tab_id: TabId,
    doc: &'a Arc<FontDocument>,
    face: &'a FontFace,
    fstate: &'a FontTabState,
    scroll_y: f32,
    segment_start_row: usize,
    viewport_w: f32,
    viewport_h: f32,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let total_filtered = fstate.filtered_glyph_indices.len();
    let grid_vp_h = (viewport_h - 40.0).max(160.0);
    let win = compute_font_glyph_grid_window(
        total_filtered,
        viewport_w,
        grid_vp_h,
        scroll_y,
        segment_start_row,
        FONT_GLYPH_OVERSCAN_ROWS,
    );

    let count_label = if fstate.glyph_search.trim().is_empty() {
        i18n.t("font_glyphs_count")
            .replace("{count}", &face.glyphs.len().to_string())
    } else {
        i18n.t("font_matches_count")
            .replace("{count}", &total_filtered.to_string())
    };

    let mut header_items: Vec<Element<'a, Message>> = vec![
        icons::icon(icons::GLYPH_GRID, 13.0, theme.accent).into(),
        ui_text(count_label)
            .size(11)
            .color(theme.text_muted)
            .wrapping(text::Wrapping::None)
            .into(),
        Space::with_width(Length::Fill).into(),
    ];

    if win.needs_segmentation {
        let prev_row = win.segment_start_row.saturating_sub(FONT_GLYPH_VIRTUAL_MAX_ROWS / 2);
        let next_row = (win.segment_start_row + FONT_GLYPH_VIRTUAL_MAX_ROWS / 2)
            .min(win.total_rows.saturating_sub(FONT_GLYPH_VIRTUAL_MAX_ROWS));
        let seg_text = format!(
            "Rows {}..{} / {}",
            win.segment_start_row + 1,
            win.segment_end_row,
            win.total_rows
        );
        header_items.push(
            button(ui_text("Prev").size(10))
                .padding([2, 6])
                .style(move |_t, status| theme.secondary_button_style(status))
                .on_press(Message::FontGlyphSegmentJump(prev_row))
                .into(),
        );
        header_items.push(
            ui_text(ltr_isolate(&seg_text))
                .size(10)
                .color(theme.text_muted)
                .into(),
        );
        header_items.push(
            button(ui_text("Next").size(10))
                .padding([2, 6])
                .style(move |_t, status| theme.secondary_button_style(status))
                .on_press(Message::FontGlyphSegmentJump(next_row))
                .into(),
        );
    }

    let status_bar = container(
        row(header_items)
            .spacing(8)
            .align_y(Vertical::Center)
            .padding([5, 14]),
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

    if total_filtered == 0 {
        return column![
            status_bar,
            container(
                ui_text(i18n.t("font_no_glyph_matches"))
                    .size(13)
                    .color(theme.text_muted),
            )
            .width(Length::Fill)
            .height(Length::Fill)
            .center_x(Length::Fill)
            .center_y(Length::Fill)
            .style(move |_t| theme.surface_style()),
        ]
        .width(Length::Fill)
        .height(Length::Fill)
        .into();
    }

    let mut content_rows: Vec<Element<'a, Message>> = Vec::with_capacity(
        win.visible_end_row
            .saturating_sub(win.visible_start_row)
            .saturating_add(2),
    );
    if win.top_spacer_h > 0.0 {
        content_rows.push(Space::with_height(Length::Fixed(win.top_spacer_h)).into());
    }

    for row_idx in win.visible_start_row..win.visible_end_row {
        let start_i = row_idx * win.cols;
        let end_i = (start_i + win.cols).min(total_filtered);
        let mut cells: Vec<Element<'a, Message>> = Vec::with_capacity(win.cols);
        for &g_idx in &fstate.filtered_glyph_indices[start_i..end_i] {
            if let Some(entry) = face.glyphs.get(g_idx) {
                cells.push(build_glyph_tile(
                    doc,
                    entry,
                    fstate.active_face_index,
                    &fstate.axis_values,
                    fstate.selected_glyph_id == entry.glyph_id,
                    theme,
                ));
            }
        }
        while cells.len() < win.cols {
            cells.push(Space::with_width(Length::Fixed(FONT_GLYPH_TILE_W)).into());
        }
        content_rows.push(
            row(cells)
                .spacing(FONT_GLYPH_GAP)
                .height(Length::Fixed(FONT_GLYPH_ROW_HEIGHT))
                .align_y(Vertical::Top)
                .into(),
        );
    }

    if win.bottom_spacer_h > 0.0 {
        content_rows.push(Space::with_height(Length::Fixed(win.bottom_spacer_h)).into());
    }

    let list = scrollable(
        column(content_rows)
            .spacing(0)
            .padding(Padding {
                top: 10.0,
                right: 12.0,
                bottom: 16.0,
                left: 12.0,
            })
            .width(Length::Fill),
    )
    .id(font_glyph_scroll_id(tab_id))
    .on_scroll(|vp| Message::FontGlyphGridScrolled(vp.absolute_offset().y, vp.bounds().height))
    .width(Length::Fill)
    .height(Length::Fill);

    column![
        status_bar,
        container(list)
            .width(Length::Fill)
            .height(Length::Fill)
            .style(move |_t| theme.surface_style()),
    ]
    .width(Length::Fill)
    .height(Length::Fill)
    .into()
}

fn build_glyph_tile<'a>(
    doc: &'a Arc<FontDocument>,
    entry: &'a GlyphEntry,
    face_index: usize,
    axis_values: &[([u8; 4], f32)],
    selected: bool,
    theme: ViewerTheme,
) -> Element<'a, Message> {
    let code_lbl = if !entry.unicode_hex.is_empty() {
        ltr_isolate(&entry.unicode_hex)
    } else {
        ltr_isolate(&format!("#{}", entry.glyph_id))
    };

    let mini_canvas = Canvas::new(SingleGlyphCanvas {
        doc: Arc::clone(doc),
        face_index,
        glyph_id: entry.glyph_id,
        axis_values: axis_values.to_vec(),
        size_px: 44.0,
        theme,
        show_fill: true,
        show_stroke: false,
    })
    .width(Length::Fill)
    .height(Length::Fixed(54.0));

    button(
        column![
            mini_canvas,
            container(
                ui_text(code_lbl)
                    .size(9)
                    .wrapping(text::Wrapping::None)
                    .color(if selected {
                        theme.accent
                    } else {
                        theme.text_muted
                    }),
            )
            .width(Length::Fill)
            .center_x(Length::Fill),
        ]
        .spacing(2)
        .width(Length::Fill)
        .align_x(Horizontal::Center),
    )
    .width(Length::Fixed(FONT_GLYPH_TILE_W))
    .height(Length::Fixed(FONT_GLYPH_TILE_H))
    .padding([4, 4])
    .style(move |_t, status| {
        let bg = if selected {
            with_alpha(theme.accent, 0.18)
        } else if matches!(status, button::Status::Hovered) {
            theme.tab_active_bg
        } else {
            theme.tab_inactive_bg
        };
        button::Style {
            background: Some(Background::Color(bg)),
            text_color: theme.text_primary,
            border: Border {
                color: if selected {
                    theme.accent
                } else {
                    with_alpha(theme.border, 0.85)
                },
                width: 1.0,
                radius: 7.0.into(),
            },
            ..Default::default()
        }
    })
    .on_press(Message::FontGlyphTileClicked(entry.glyph_id))
    .into()
}

fn view_anatomy<'a>(
    doc: &'a Arc<FontDocument>,
    face: &'a FontFace,
    fstate: &'a FontTabState,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let outline = fstate
        .selected_outline
        .clone()
        .or_else(|| {
            extract_glyph_outline(
                doc,
                fstate.active_face_index,
                fstate.selected_glyph_id,
                face.metrics.units_per_em.max(1) as f32,
                &fstate.axis_values,
            )
        })
        .unwrap_or_default();

    let entry_opt = face
        .glyph_id_to_entry
        .get(&fstate.selected_glyph_id)
        .and_then(|&idx| face.glyphs.get(idx));
    let title_str = if let Some(ge) = entry_opt {
        let name = ge.name.as_deref().unwrap_or("");
        if !name.is_empty() && !ge.unicode_hex.is_empty() {
            format!("{}  {}  (#{})", ge.unicode_hex, name, ge.glyph_id)
        } else if !ge.unicode_hex.is_empty() {
            format!("{}  (#{})", ge.unicode_hex, ge.glyph_id)
        } else {
            format!("#{}", ge.glyph_id)
        }
    } else {
        format!("#{}", fstate.selected_glyph_id)
    };

    let header = container(
        row![
            ui_text(i18n.t("font_mode_anatomy"))
                .size(11)
                .color(theme.accent)
                .wrapping(text::Wrapping::None),
            ui_text(ltr_isolate(&title_str))
                .size(12)
                .color(theme.text_primary)
                .wrapping(text::Wrapping::None),
            Space::with_width(Length::Fill),
            ui_text(format!(
                "{}: {}  {}: {}  {}: {}",
                i18n.t("font_advance"),
                ltr_isolate(&format!("{:.0}", outline.advance_width)),
                i18n.t("font_lsb"),
                ltr_isolate(&format!("{:.0}", outline.lsb)),
                i18n.t("font_rsb"),
                ltr_isolate(&format!("{:.0}", outline.rsb)),
            ))
            .size(11)
            .color(theme.text_muted)
            .wrapping(text::Wrapping::None),
        ]
        .spacing(10)
        .align_y(Vertical::Center)
        .padding([6, 14]),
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

    let canvas_el = Canvas::new(AnatomyCanvas {
        outline,
        upm: face.metrics.units_per_em.max(1) as f32,
        ascender: face.metrics.ascender,
        descender: face.metrics.descender,
        cap_height: face.metrics.cap_height,
        x_height: face.metrics.x_height,
        show_metrics: fstate.show_metrics,
        show_control_points: fstate.show_control_points,
        show_fill: fstate.show_fill,
        labels: AnatomyLabels {
            ascender: i18n.t("font_guide_ascender").to_string(),
            cap: i18n.t("font_guide_cap").to_string(),
            x_height: i18n.t("font_guide_x_height").to_string(),
            baseline: i18n.t("font_guide_baseline").to_string(),
            descender: i18n.t("font_guide_descender").to_string(),
            lsb: i18n.t("font_lsb").to_string(),
            rsb: i18n.t("font_rsb").to_string(),
            advance: i18n.t("font_advance").to_string(),
        },
        theme,
    })
    .width(Length::Fill)
    .height(Length::Fill);

    column![
        header,
        container(canvas_el)
            .width(Length::Fill)
            .height(Length::Fill)
            .style(move |_t| theme.surface_style()),
    ]
    .width(Length::Fill)
    .height(Length::Fill)
    .into()
}

/// Reusable zoomed glyph preview canvas (also embedded in the Inspector `Glyph` tab).
pub fn view_glyph_preview_canvas<'a>(
    doc: &'a Arc<FontDocument>,
    face_index: usize,
    glyph_id: u32,
    axis_values: &[([u8; 4], f32)],
    height: f32,
    theme: ViewerTheme,
) -> Element<'a, Message> {
    let c = Canvas::new(SingleGlyphCanvas {
        doc: Arc::clone(doc),
        face_index,
        glyph_id,
        axis_values: axis_values.to_vec(),
        size_px: (height * 0.62).max(24.0),
        theme,
        show_fill: true,
        show_stroke: true,
    })
    .width(Length::Fill)
    .height(Length::Fixed(height));

    container(c)
        .width(Length::Fill)
        .height(Length::Fixed(height))
        .style(move |_t| container::Style {
            background: Some(Background::Color(theme.surface_bg)),
            border: Border {
                color: theme.border,
                width: 1.0,
                radius: 8.0.into(),
            },
            ..Default::default()
        })
        .into()
}

/// Push `OutlineCmd` commands into an `iced::widget::canvas::path::Builder` with Y-up -> Y-down mapping.
fn append_outline_commands(
    builder: &mut canvas::path::Builder,
    commands: &[OutlineCmd],
    origin_x: f32,
    baseline_y: f32,
    scale: f32,
) {
    let tx = |p: [f32; 2]| Point::new(origin_x + p[0] * scale, baseline_y - p[1] * scale);
    for &cmd in commands {
        match cmd {
            OutlineCmd::MoveTo(p) => builder.move_to(tx(p)),
            OutlineCmd::LineTo(p) => builder.line_to(tx(p)),
            OutlineCmd::QuadTo(c, p) => builder.quadratic_curve_to(tx(c), tx(p)),
            OutlineCmd::CurveTo(c0, c1, p) => builder.bezier_curve_to(tx(c0), tx(c1), tx(p)),
            OutlineCmd::Close => builder.close(),
        }
    }
}

struct VectorRunCanvas {
    doc: Arc<FontDocument>,
    face_index: usize,
    text: String,
    size_px: f32,
    tracking: f32,
    line_height_mult: f32,
    axis_values: Vec<([u8; 4], f32)>,
    show_guides: bool,
    single_line: bool,
    theme: ViewerTheme,
}

impl canvas::Program<Message> for VectorRunCanvas {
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
        if width <= 4.0 || height <= 4.0 {
            return vec![frame.into_geometry()];
        }
        let Some(face) = self.doc.face(self.face_index) else {
            return vec![frame.into_geometry()];
        };
        let upm = face.metrics.units_per_em.max(1) as f32;
        let px_per_unit = self.size_px / upm;
        let asc_px = face.metrics.ascender * px_per_unit;
        let desc_px = face.metrics.descender * px_per_unit;
        let cap_px = face.metrics.cap_height.map(|v| v * px_per_unit);
        let xh_px = face.metrics.x_height.map(|v| v * px_per_unit);
        let line_adv = (self.size_px * self.line_height_mult.max(1.0)).max(self.size_px + 4.0);

        let pad_x = 12.0_f32;
        let max_x = (width - pad_x).max(pad_x + 20.0);
        let mut cur_x = pad_x;
        let mut baseline_y = if self.single_line {
            let content_h = asc_px - desc_px;
            ((height - content_h) * 0.5 + asc_px).clamp(asc_px * 0.5, height - 4.0)
        } else {
            asc_px + 12.0
        };

        let draw_guides = |frame: &mut Frame, base_y: f32| {
            let draw_h = |frame: &mut Frame, y: f32, color: Color| {
                if y >= 0.0 && y <= height {
                    let p = Path::line(Point::new(0.0, y), Point::new(width, y));
                    frame.stroke(&p, Stroke::default().with_color(color).with_width(1.0));
                }
            };
            draw_h(frame, base_y, with_alpha(self.theme.text_muted, 0.35));
            draw_h(frame, base_y - asc_px, with_alpha(self.theme.accent, 0.32));
            draw_h(frame, base_y - desc_px, with_alpha(rgb8(249, 115, 22), 0.32));
            if let Some(cap) = cap_px {
                draw_h(frame, base_y - cap, with_alpha(rgb8(56, 189, 248), 0.28));
            }
            if let Some(xh) = xh_px {
                draw_h(frame, base_y - xh, with_alpha(rgb8(52, 211, 153), 0.28));
            }
        };

        if self.show_guides {
            draw_guides(&mut frame, baseline_y);
        }

        let max_chars = if self.single_line { 180 } else { 420 };
        let mut run_builder = canvas::path::Builder::new();
        for ch in self.text.chars().take(max_chars) {
            if ch == '\n' {
                if self.single_line {
                    break;
                }
                cur_x = pad_x;
                baseline_y += line_adv;
                if baseline_y - asc_px > height {
                    break;
                }
                if self.show_guides {
                    draw_guides(&mut frame, baseline_y);
                }
                continue;
            }
            if ch == '\r' {
                continue;
            }
            let gid = self.doc.glyph_for_char(self.face_index, ch).unwrap_or(0);
            let Some(outline) = extract_glyph_outline(
                &self.doc,
                self.face_index,
                gid,
                self.size_px,
                &self.axis_values,
            ) else {
                cur_x += self.size_px * 0.3 + self.tracking;
                continue;
            };
            let adv = outline.advance_width.max(0.0);
            if !self.single_line && cur_x > pad_x && cur_x + adv > max_x {
                cur_x = pad_x;
                baseline_y += line_adv;
                if baseline_y - asc_px > height {
                    break;
                }
                if self.show_guides {
                    draw_guides(&mut frame, baseline_y);
                }
            }
            if self.single_line && cur_x > max_x {
                break;
            }
            if !outline.commands.is_empty() {
                append_outline_commands(&mut run_builder, &outline.commands, cur_x, baseline_y, 1.0);
            }
            cur_x += adv + self.tracking;
        }

        let full_path = run_builder.build();
        frame.fill(
            &full_path,
            fill::Fill {
                style: fill::Style::Solid(self.theme.text_primary),
                rule: fill::Rule::NonZero,
            },
        );
        vec![frame.into_geometry()]
    }
}

struct SingleGlyphCanvas {
    doc: Arc<FontDocument>,
    face_index: usize,
    glyph_id: u32,
    axis_values: Vec<([u8; 4], f32)>,
    size_px: f32,
    theme: ViewerTheme,
    show_fill: bool,
    show_stroke: bool,
}

impl canvas::Program<Message> for SingleGlyphCanvas {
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
        if width <= 4.0 || height <= 4.0 {
            return vec![frame.into_geometry()];
        }
        let Some(outline) = extract_glyph_outline(
            &self.doc,
            self.face_index,
            self.glyph_id,
            self.size_px,
            &self.axis_values,
        ) else {
            return vec![frame.into_geometry()];
        };
        if outline.commands.is_empty() {
            return vec![frame.into_geometry()];
        }

        let (min_x, min_y, max_x, max_y) = match outline.bbox {
            Some([x0, y0, x1, y1]) => (x0, y0, x1, y1),
            None => (0.0, 0.0, outline.advance_width.max(1.0), self.size_px),
        };
        let gw = (max_x - min_x).max(1.0);
        let gh = (max_y - min_y).max(1.0);
        let pad = (width.min(height) * 0.14).max(4.0);
        let scale = ((width - pad * 2.0) / gw)
            .min((height - pad * 2.0) / gh)
            .clamp(0.05, 1.6);
        let drawn_w = gw * scale;
        let drawn_h = gh * scale;
        let origin_x = (width - drawn_w) * 0.5 - min_x * scale;
        let baseline_y = (height - drawn_h) * 0.5 + max_y * scale;

        let path = Path::new(|builder| {
            append_outline_commands(builder, &outline.commands, origin_x, baseline_y, scale);
        });
        if self.show_fill {
            frame.fill(
                &path,
                fill::Fill {
                    style: fill::Style::Solid(self.theme.text_primary),
                    rule: fill::Rule::NonZero,
                },
            );
        }
        if self.show_stroke {
            frame.stroke(
                &path,
                Stroke::default()
                    .with_color(with_alpha(self.theme.accent, 0.55))
                    .with_width(1.0),
            );
        }
        vec![frame.into_geometry()]
    }
}

struct AnatomyLabels {
    ascender: String,
    cap: String,
    x_height: String,
    baseline: String,
    descender: String,
    lsb: String,
    rsb: String,
    advance: String,
}

struct AnatomyCanvas {
    outline: GlyphOutline,
    upm: f32,
    ascender: f32,
    descender: f32,
    cap_height: Option<f32>,
    x_height: Option<f32>,
    show_metrics: bool,
    show_control_points: bool,
    show_fill: bool,
    labels: AnatomyLabels,
    theme: ViewerTheme,
}

impl canvas::Program<Message> for AnatomyCanvas {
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
        if width <= 20.0 || height <= 20.0 {
            return vec![frame.into_geometry()];
        }

        let adv_ref = self.outline.advance_width.max(self.upm * 0.5).max(1.0);
        let bbox = self.outline.bbox.unwrap_or([0.0, self.descender, adv_ref, self.ascender]);
        let y_top = self.ascender.max(bbox[3]).max(self.cap_height.unwrap_or(0.0));
        let y_bot = self.descender.min(bbox[1]).min(0.0);
        let x_left = bbox[0].min(0.0);
        let x_right = bbox[2].max(adv_ref);

        let span_x = (x_right - x_left).max(1.0);
        let span_y = (y_top - y_bot).max(1.0);
        let pad_left = 104.0_f32;
        let pad_right = 56.0_f32;
        let pad_top = 48.0_f32;
        let pad_bot = 48.0_f32;
        let avail_w = (width - pad_left - pad_right).max(40.0);
        let avail_h = (height - pad_top - pad_bot).max(40.0);
        let scale = (avail_w / span_x).min(avail_h / span_y).max(0.01);

        let content_w = span_x * scale;
        let content_h = span_y * scale;
        let origin_x = pad_left + (avail_w - content_w) * 0.5 - x_left * scale;
        let baseline_y = pad_top + (avail_h - content_h) * 0.5 + y_top * scale;
        let to_screen = |p: [f32; 2]| Point::new(origin_x + p[0] * scale, baseline_y - p[1] * scale);

        let is_dark = (0.2126 * self.theme.surface_bg.r
            + 0.7152 * self.theme.surface_bg.g
            + 0.0722 * self.theme.surface_bg.b)
            < 0.5;
        let off_curve_color = if is_dark {
            rgb8(56, 189, 248)
        } else {
            rgb8(2, 132, 199)
        };
        let cap_color = if is_dark {
            rgb8(56, 189, 248)
        } else {
            rgb8(2, 132, 199)
        };
        let xh_color = if is_dark {
            rgb8(52, 211, 153)
        } else {
            rgb8(5, 150, 105)
        };
        let desc_color = if is_dark {
            rgb8(251, 146, 60)
        } else {
            rgb8(234, 88, 12)
        };

        // 1. Metric guide lines (Ascender, Cap, x-Height, Baseline, Descender, LSB/RSB/Advance)
        if self.show_metrics {
            let draw_h_guide = |frame: &mut Frame, y_font: f32, lbl: &str, col: Color| {
                let y = baseline_y - y_font * scale;
                let line = Path::line(Point::new(pad_left - 8.0, y), Point::new(width - 18.0, y));
                frame.stroke(&line, Stroke::default().with_color(with_alpha(col, 0.45)).with_width(1.0));
                frame.fill_text(CanvasText {
                    content: format!("{lbl} {}", y_font.round() as i32),
                    position: Point::new(14.0, y - 6.0),
                    color: with_alpha(col, 0.9),
                    size: 10.5.into(),
                    shaping: text::Shaping::Advanced,
                    ..CanvasText::default()
                });
            };

            draw_h_guide(&mut frame, self.ascender, &self.labels.ascender, self.theme.accent);
            if let Some(cap) = self.cap_height {
                draw_h_guide(&mut frame, cap, &self.labels.cap, cap_color);
            }
            if let Some(xh) = self.x_height {
                draw_h_guide(&mut frame, xh, &self.labels.x_height, xh_color);
            }
            draw_h_guide(&mut frame, 0.0, &self.labels.baseline, self.theme.text_primary);
            draw_h_guide(&mut frame, self.descender, &self.labels.descender, desc_color);

            let draw_v_guide = |frame: &mut Frame, x_font: f32, lbl: &str, col: Color, y_lbl: f32| {
                let x = origin_x + x_font * scale;
                let line = Path::line(Point::new(x, pad_top - 18.0), Point::new(x, height - pad_bot + 18.0));
                frame.stroke(&line, Stroke::default().with_color(with_alpha(col, 0.45)).with_width(1.0));
                frame.fill_text(CanvasText {
                    content: lbl.to_string(),
                    position: Point::new(x + 4.0, y_lbl),
                    color: with_alpha(col, 0.9),
                    size: 10.0.into(),
                    shaping: text::Shaping::Advanced,
                    ..CanvasText::default()
                });
            };

            draw_v_guide(&mut frame, 0.0, "0", self.theme.text_muted, height - 26.0);
            draw_v_guide(
                &mut frame,
                self.outline.advance_width,
                &format!("{} {:.0}", self.labels.advance, self.outline.advance_width),
                self.theme.accent,
                height - 26.0,
            );
            if let Some([x0, _, x1, _]) = self.outline.bbox {
                draw_v_guide(
                    &mut frame,
                    x0,
                    &format!("{} {:.0}", self.labels.lsb, self.outline.lsb),
                    xh_color,
                    16.0,
                );
                draw_v_guide(
                    &mut frame,
                    x1,
                    &format!("{} {:.0}", self.labels.rsb, self.outline.rsb),
                    desc_color,
                    16.0,
                );
            }
        }

        // 2. Glyph fill & crisp outline stroke
        if !self.outline.commands.is_empty() {
            let path = Path::new(|builder| {
                append_outline_commands(builder, &self.outline.commands, origin_x, baseline_y, scale);
            });
            if self.show_fill {
                frame.fill(
                    &path,
                    fill::Fill {
                        style: fill::Style::Solid(with_alpha(self.theme.text_primary, 0.14)),
                        rule: fill::Rule::NonZero,
                    },
                );
            }
            frame.stroke(
                &path,
                Stroke::default()
                    .with_color(self.theme.accent)
                    .with_width(2.0),
            );
        }

        // 3. Bezier tangent handles + on-curve circles + off-curve diamonds
        if self.show_control_points {
            let mut prev = [0.0_f32, 0.0_f32];
            let mut start = [0.0_f32, 0.0_f32];
            let handle_stroke = Stroke::default()
                .with_color(with_alpha(off_curve_color, 0.65))
                .with_width(1.0);
            for &cmd in &self.outline.commands {
                match cmd {
                    OutlineCmd::MoveTo(p) => {
                        prev = p;
                        start = p;
                    }
                    OutlineCmd::LineTo(p) => {
                        prev = p;
                    }
                    OutlineCmd::QuadTo(c, p) => {
                        frame.stroke(&Path::line(to_screen(prev), to_screen(c)), handle_stroke);
                        frame.stroke(&Path::line(to_screen(c), to_screen(p)), handle_stroke);
                        prev = p;
                    }
                    OutlineCmd::CurveTo(c0, c1, p) => {
                        frame.stroke(&Path::line(to_screen(prev), to_screen(c0)), handle_stroke);
                        frame.stroke(&Path::line(to_screen(c1), to_screen(p)), handle_stroke);
                        prev = p;
                    }
                    OutlineCmd::Close => {
                        prev = start;
                    }
                }
            }

            // Off-curve control diamonds
            for &pt in &self.outline.off_curve_pts {
                let s = to_screen(pt);
                let r = 4.2_f32;
                let diamond = Path::new(|b| {
                    b.move_to(Point::new(s.x, s.y - r));
                    b.line_to(Point::new(s.x + r, s.y));
                    b.line_to(Point::new(s.x, s.y + r));
                    b.line_to(Point::new(s.x - r, s.y));
                    b.close();
                });
                frame.fill(&diamond, self.theme.surface_bg);
                frame.stroke(
                    &diamond,
                    Stroke::default().with_color(off_curve_color).with_width(1.5),
                );
            }

            // On-curve anchor circles
            for &pt in &self.outline.on_curve_pts {
                let s = to_screen(pt);
                let circle = Path::circle(s, 3.8);
                frame.fill(&circle, self.theme.text_primary);
                frame.stroke(
                    &circle,
                    Stroke::default().with_color(self.theme.accent).with_width(1.4),
                );
            }
        }

        vec![frame.into_geometry()]
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn glyph_grid_virtual_window_handles_65535_glyphs_without_f32_overflow() {
        let win = compute_font_glyph_grid_window(65_535, 1000.0, 720.0, 4_700.0, 0, 2);
        assert!(win.cols >= 10);
        assert_eq!(win.total_rows, 65_535usize.div_ceil(win.cols));
        assert!(win.visible_end_row > win.visible_start_row);
        assert!(
            win.visible_end_row - win.visible_start_row <= 16,
            "should render only visible rows + overscan, got {}",
            win.visible_end_row - win.visible_start_row
        );
        assert!(win.top_spacer_h >= 0.0 && win.bottom_spacer_h >= 0.0);
        assert!(
            win.top_spacer_h + win.bottom_spacer_h < 1_000_000.0,
            "spacer height must stay f32-safe"
        );

        // Huge glyph repertoire triggers f32-safe segmentation cleanly
        let huge = compute_font_glyph_grid_window(1_000_000, 900.0, 600.0, 0.0, 5_000, 2);
        assert!(huge.needs_segmentation);
        assert_eq!(huge.segment_end_row - huge.segment_start_row, FONT_GLYPH_VIRTUAL_MAX_ROWS);
        assert!(huge.bottom_spacer_h < 1_000_000.0);
    }
}
