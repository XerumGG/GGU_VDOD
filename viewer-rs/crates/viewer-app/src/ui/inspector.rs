use std::collections::{HashMap, HashSet};

use iced::alignment::{Horizontal, Vertical};
use iced::mouse;
use iced::widget::canvas::{self, Frame, Geometry, Path, Stroke};
use iced::widget::{
    button, column, container, image, row, scrollable, slider, text, text_input, Canvas, Space,
};
use iced::{
    Background, Border, Color, ContentFit, Element, Length, Padding, Point, Rectangle, Renderer,
    Size, Theme,
};
use viewer_core::{
    extract_glyph_outline, ArchiveDrawerTab, ArchiveEngine, ArchiveTabState, AudioAnalysis,
    AudioEqPreset, AudioMetadata, AudioTabState, DataCodeDrawerTab, DataCodeLoadResult,
    DataCodeTabState, DeinterlaceMode, DocumentDrawerTab, DocumentTabState, FontDrawerTab,
    FontTabState, Histogram, Model3DDrawerTab, Model3DTabState, OutlineItem, PhotometricDrawerTab,
    PhotometricSymmetry, PhotometricTabState, PixelSample, Scene3D, VideoAspectMode,
    VideoMediaInfo, VideoTabState, AUDIO_EQ_FREQUENCIES,
};

use crate::i18n::{ltr_isolate, I18n};
use crate::icons;
use crate::message::{AudioDrawerTab, Message, VideoDrawerTab};
use crate::state::{
    active_lrc_line_index, data_code_icon_bytes, flatten_outline_pages, format_audio_kbps,
    format_audio_sample_rate, format_audio_timecode, format_bitrate, format_file_size,
    format_timecode, format_unix_timestamp, resolve_active_outline_index, visible_fixed_row_range,
    Sha256State, TabEntry,
};
use crate::theme::{format_rgb_hex, rgb8, ui_text, with_alpha, ViewerTheme};
use crate::ui::archive_view::{fmt_loc, format_crc32, format_ratio_pct};
use crate::ui::data_code_view::data_code_search_input_id;
use crate::ui::document_view::doc_search_input_id;
use crate::ui::font_view::view_glyph_preview_canvas;

pub const INSPECTOR_WIDTH: f32 = 320.0;

/// Stable widget ID for the Font Studio glyph search input (`Ctrl+F`).
pub fn font_glyph_search_input_id() -> text_input::Id {
    text_input::Id::new("ggu_font_glyph_search_input")
}

/// Stable widget ID for the Photometric candela table search input (`Ctrl+F`).
pub fn photometric_search_input_id() -> text_input::Id {
    text_input::Id::new("ggu_ies_search_input")
}

/// Stable widget ID for the Archive Summary search input (`Ctrl+F`).
pub fn archive_search_input_id() -> text_input::Id {
    text_input::Id::new("ggu_arc_search_input")
}

/// Stable widget ID for the Image EXIF/AI metadata search input (`Ctrl+F`).
pub fn image_metadata_search_input_id() -> text_input::Id {
    text_input::Id::new("ggu_img_meta_search_input")
}

/// Stable widget ID for the 3D Scene search input (`Ctrl+F`).
pub fn model3d_scene_search_input_id() -> text_input::Id {
    text_input::Id::new("ggu_m3d_scene_search_input")
}

/// Stable widget ID for the Audio tag search input (`Ctrl+F`).
pub fn audio_tag_search_input_id() -> text_input::Id {
    text_input::Id::new("ggu_audio_tag_search_input")
}

/// Stable widget ID for the `Jump to Time` text input in the `Chapters` drawer tab
/// so `Ctrl+G` focuses it directly without overlaying or hiding the video surface.
pub fn jump_to_time_input_id() -> text_input::Id {
    text_input::Id::new("ggu_jump_to_time_input")
}

/// Collapsible right-hand (left-hand in Arabic RTL) Inspector drawer.
pub fn view_inspector<'a>(
    entry: &'a TabEntry,
    hover_sample: Option<PixelSample>,
    copied_swatch_idx: Option<usize>,
    metadata_search: &'a str,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let header = row![
        icons::icon(icons::INSPECTOR, 14.0, theme.accent),
        ui_text(i18n.t("inspector_title"))
            .size(13)
            .color(theme.text_primary)
            .width(Length::Fill),
        button(icons::icon(icons::CLOSE, 13.0, theme.text_muted))
            .padding(4)
            .style(move |_t, status| theme.icon_button_style(false, false, status))
            .on_press(Message::ToggleInspector),
    ]
    .spacing(8)
    .align_y(Vertical::Center)
    .padding([8, 12]);

    let mut sections: Vec<Element<'a, Message>> = Vec::new();

    // 1. File & Format section
    sections.push(view_file_format_section(entry, theme, i18n));

    // 2. Live Hover Pixel Readout
    sections.push(view_hover_section(hover_sample, theme, i18n));

    // 3. Live 256-bin RGB / Luma Histogram
    if let Some(hist) = &entry.histogram {
        sections.push(view_histogram_section(hist, theme, i18n));
    }

    // 4. Dominant 6-color Palette Strip (2-row x 3-column grid)
    if let Some(palette) = &entry.palette {
        if !palette.is_empty() {
            sections.push(view_palette_section(palette, copied_swatch_idx, theme, i18n));
        }
    }

    // 5. EXIF / Camera / AI Prompt Metadata
    sections.push(view_metadata_section(entry, metadata_search, theme, i18n));

    // 6. On-Demand SHA-256 Checksum
    sections.push(view_sha256_section(entry, theme, i18n));

    let body = scrollable(column(sections).spacing(10).padding(Padding {
        top: 4.0,
        right: 10.0,
        bottom: 14.0,
        left: 10.0,
    }))
        .height(Length::Fill)
        .width(Length::Fill);

    container(column![header, body].width(Length::Fill).height(Length::Fill))
        .width(Length::Fixed(INSPECTOR_WIDTH))
        .height(Length::Fill)
        .style(move |_t| theme.panel_style())
        .into()
}

fn view_file_format_section<'a>(
    entry: &'a TabEntry,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let mut rows: Vec<Element<'a, Message>> = Vec::new();

    if let Some(meta) = &entry.metadata {
        let format_badge = row![
            badge(
                ltr_isolate(&format!("{:?}", meta.format).to_ascii_uppercase()),
                theme.accent,
                theme,
            ),
            badge(ltr_isolate(&meta.mime), theme.text_muted, theme),
        ]
        .spacing(6);
        rows.push(format_badge.into());

        if meta.extension_mismatch {
            let warn = container(
                row![
                    icons::icon(icons::ALERT, 13.0, theme.danger),
                    ui_text(i18n.t("label_mismatch"))
                        .size(11)
                        .color(theme.danger),
                ]
                .spacing(6)
                .align_y(Vertical::Center),
            )
            .padding([4, 8])
            .style(move |_t| container::Style {
                background: Some(Background::Color(with_alpha(theme.danger, 0.14))),
                border: Border {
                    color: with_alpha(theme.danger, 0.5),
                    width: 1.0,
                    radius: 5.0.into(),
                },
                ..Default::default()
            });
            rows.push(warn.into());
        }

        rows.push(kv_row(
            i18n.t("label_resolution"),
            ltr_isolate(&format!("{} x {}", meta.width, meta.height)),
            theme,
        ));
        rows.push(kv_row(
            i18n.t("label_aspect"),
            ltr_isolate(&format!("{} ({:.2})", meta.aspect_ratio_label, meta.aspect_ratio)),
            theme,
        ));
        rows.push(kv_row(
            i18n.t("label_bit_depth"),
            ltr_isolate(&format!("{}-bit", meta.bit_depth)),
            theme,
        ));
        rows.push(kv_row(
            i18n.t("label_color_space"),
            ltr_isolate(&meta.color_space),
            theme,
        ));
        rows.push(kv_row(
            i18n.t("label_file_size"),
            ltr_isolate(&format_file_size(meta.file_size)),
            theme,
        ));
        if let Some(secs) = meta.modified_unix_secs {
            rows.push(kv_row(
                i18n.t("label_modified"),
                ltr_isolate(&format_unix_timestamp(secs)),
                theme,
            ));
        }
    } else {
        rows.push(kv_row(
            i18n.t("label_format"),
            ltr_isolate(&format!("{:?}", entry.meta.format).to_ascii_uppercase()),
            theme,
        ));
    }

    section_card(i18n.t("section_file_format"), rows, theme)
}

fn view_hover_section<'a>(
    sample: Option<PixelSample>,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let mut rows: Vec<Element<'a, Message>> = Vec::new();
    if let Some(px) = sample {
        let [r, g, b, a] = px.rgba8;
        let hex = format_rgb_hex(r, g, b);
        let swatch = container(Space::with_width(Length::Fixed(22.0)))
            .width(Length::Fixed(22.0))
            .height(Length::Fixed(22.0))
            .style(move |_t| container::Style {
                background: Some(Background::Color(rgb8(r, g, b))),
                border: Border {
                    color: theme.border,
                    width: 1.0,
                    radius: 4.0.into(),
                },
                ..Default::default()
            });

        let hex_copy_btn = button(
            row![
                swatch,
                ui_text(ltr_isolate(&hex)).size(12).color(theme.text_primary),
                Space::with_width(Length::Fill),
                icons::icon(icons::COPY, 12.0, theme.text_muted),
            ]
            .spacing(8)
            .align_y(Vertical::Center),
        )
        .width(Length::Fill)
        .padding([4, 6])
        .style(move |_t, status| theme.secondary_button_style(status))
        .on_press(Message::CopyText(hex));

        rows.push(kv_row(
            i18n.t("label_coords"),
            ltr_isolate(&format!("({}, {})", px.x, px.y)),
            theme,
        ));
        rows.push(kv_row(
            i18n.t("label_rgba"),
            ltr_isolate(&format!("{r}, {g}, {b}, {a}")),
            theme,
        ));
        if px.is_hdr {
            let [fr, fg, fb, fa] = px.rgba32f;
            rows.push(kv_row(
                i18n.t("label_linear"),
                ltr_isolate(&format!("{fr:.3}, {fg:.3}, {fb:.3}, {fa:.3}")),
                theme,
            ));
        }
        rows.push(hex_copy_btn.into());
    } else {
        rows.push(
            ui_text(i18n.t("hover_hint"))
                .size(11)
                .color(theme.text_muted)
                .into(),
        );
    }

    section_card(i18n.t("section_hover_readout"), rows, theme)
}

fn view_histogram_section<'a>(
    hist: &'a Histogram,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let canvas_widget = Canvas::new(HistogramPlot {
        histogram: hist.clone(),
        theme,
    })
    .width(Length::Fill)
    .height(Length::Fixed(86.0));

    let plot_box = container(canvas_widget)
        .padding(4)
        .style(move |_t| container::Style {
            background: Some(Background::Color(theme.surface_bg)),
            border: Border {
                color: theme.border,
                width: 1.0,
                radius: 6.0.into(),
            },
            ..Default::default()
        });

    section_card(i18n.t("section_histogram"), vec![plot_box.into()], theme)
}

fn view_palette_section<'a>(
    palette: &'a [viewer_core::PaletteSwatch],
    copied_swatch_idx: Option<usize>,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let items: Vec<&viewer_core::PaletteSwatch> = palette.iter().take(6).collect();
    let mut grid_rows: Vec<Element<'a, Message>> = Vec::with_capacity(2);

    for (row_i, chunk) in items.chunks(3).enumerate() {
        let mut cells: Vec<Element<'a, Message>> = Vec::with_capacity(3);
        for (col_i, sw) in chunk.iter().enumerate() {
            let idx = row_i * 3 + col_i;
            let [r, g, b] = sw.rgb;
            let hex = format_rgb_hex(r, g, b);
            let is_copied = copied_swatch_idx == Some(idx);
            let label = if is_copied {
                "Copied".to_string()
            } else {
                ltr_isolate(&hex)
            };

            let cell = button(
                column![
                    container(Space::with_height(Length::Fixed(24.0)))
                        .width(Length::Fill)
                        .height(Length::Fixed(24.0))
                        .style(move |_t| container::Style {
                            background: Some(Background::Color(rgb8(r, g, b))),
                            border: Border {
                                color: if is_copied {
                                    theme.accent
                                } else {
                                    with_alpha(theme.border, 0.9)
                                },
                                width: 1.0,
                                radius: 4.0.into(),
                            },
                            ..Default::default()
                        }),
                    ui_text(label)
                        .size(10)
                        .wrapping(text::Wrapping::None)
                        .color(if is_copied {
                            theme.accent
                        } else {
                            theme.text_muted
                        }),
                ]
                .spacing(4)
                .align_x(Horizontal::Center)
                .width(Length::Fill),
            )
            .width(Length::FillPortion(1))
            .padding(3)
            .style(move |_t, status| theme.icon_button_style(is_copied, false, status))
            .on_press(Message::CopyPaletteSwatch(idx, hex));
            cells.push(cell.into());
        }
        while cells.len() < 3 {
            cells.push(Space::with_width(Length::FillPortion(1)).into());
        }
        grid_rows.push(row(cells).spacing(6).width(Length::Fill).into());
    }

    let grid = column(grid_rows).spacing(6).width(Length::Fill);
    section_card(i18n.t("section_palette"), vec![grid.into()], theme)
}

fn view_metadata_section<'a>(
    entry: &'a TabEntry,
    search_query: &'a str,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let mut rows: Vec<Element<'a, Message>> = Vec::new();
    let Some(meta) = &entry.metadata else {
        rows.push(
            ui_text(i18n.t("metadata_empty"))
                .size(11)
                .color(theme.text_muted)
                .into(),
        );
        return section_card(i18n.t("section_metadata"), rows, theme);
    };

    let has_any =
        !meta.ai_prompts.is_empty() || !meta.exif.is_empty() || !meta.png_text_chunks.is_empty();
    if !has_any {
        rows.push(
            ui_text(i18n.t("metadata_empty"))
                .size(11)
                .color(theme.text_muted)
                .into(),
        );
        return section_card(i18n.t("section_metadata"), rows, theme);
    }

    rows.push(
        text_input(i18n.t("metadata_search"), search_query)
            .id(image_metadata_search_input_id())
            .on_input(Message::MetadataSearchChanged)
            .padding([4, 8])
            .size(11)
            .style(move |_t, status| theme.text_input_style(status))
            .into(),
    );

    let q = search_query.trim().to_ascii_lowercase();
    let mut entries: Vec<(String, String, bool)> = Vec::new();
    for (k, v) in &meta.ai_prompts {
        entries.push((k.clone(), v.clone(), true));
    }
    for (k, v) in &meta.exif {
        if !meta.ai_prompts.contains_key(k) {
            entries.push((k.clone(), v.clone(), false));
        }
    }
    for (k, v) in &meta.png_text_chunks {
        if !meta.ai_prompts.contains_key(k) && !meta.exif.contains_key(k) {
            entries.push((k.clone(), v.clone(), false));
        }
    }

    let mut shown = 0usize;
    for (k, v, is_ai) in entries {
        if !q.is_empty()
            && !k.to_ascii_lowercase().contains(&q)
            && !v.to_ascii_lowercase().contains(&q)
        {
            continue;
        }
        let copy_val = v.clone();
        let preview = if v.chars().count() > 140 {
            let short: String = v.chars().take(137).collect();
            format!("{short}...")
        } else {
            v
        };

        let mut key_row_items: Vec<Element<'a, Message>> = vec![ui_text(ltr_isolate(&k))
            .size(10)
            .color(theme.text_muted)
            .width(Length::Fill)
            .into()];
        if is_ai {
            key_row_items.push(badge(i18n.t("ai_prompt_badge").to_string(), theme.accent, theme));
        }

        let item = button(
            column![
                row(key_row_items).spacing(4).align_y(Vertical::Center),
                ui_text(ltr_isolate(&preview))
                    .size(11)
                    .color(theme.text_primary),
            ]
            .spacing(2)
            .width(Length::Fill),
        )
        .width(Length::Fill)
        .padding([4, 6])
        .style(move |_t, status| theme.icon_button_style(false, false, status))
        .on_press(Message::CopyText(copy_val));

        rows.push(item.into());
        shown += 1;
        if shown >= 32 {
            break;
        }
    }

    section_card(i18n.t("section_metadata"), rows, theme)
}

fn view_sha256_section<'a>(
    entry: &'a TabEntry,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    view_sha256_section_titled(entry, i18n.t("section_checksum"), theme, i18n)
}

fn view_sha256_section_titled<'a>(
    entry: &'a TabEntry,
    title: &'a str,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let mut rows: Vec<Element<'a, Message>> = Vec::new();
    match &entry.sha256 {
        Sha256State::Idle => {
            rows.push(
                button(ui_text(i18n.t("sha256_compute")).size(11))
                    .width(Length::Fill)
                    .padding([6, 10])
                    .style(move |_t, status| theme.secondary_button_style(status))
                    .on_press(Message::StartSha256)
                    .into(),
            );
        }
        Sha256State::Computing(_) => {
            rows.push(
                row![
                    ui_text(i18n.t("sha256_computing"))
                        .size(11)
                        .color(theme.text_muted)
                        .width(Length::Fill),
                    button(ui_text(i18n.t("sha256_cancel")).size(11))
                        .padding([4, 8])
                        .style(move |_t, status| theme.icon_button_style(false, true, status))
                        .on_press(Message::CancelSha256),
                ]
                .spacing(6)
                .align_y(Vertical::Center)
                .into(),
            );
        }
        Sha256State::Done(hash) => {
            let half1 = &hash[..hash.len().min(32)];
            let half2 = if hash.len() > 32 { &hash[32..] } else { "" };
            rows.push(
                container(
                    column![
                        ui_text(ltr_isolate(half1)).size(10).color(theme.text_primary),
                        ui_text(ltr_isolate(half2)).size(10).color(theme.text_primary),
                    ]
                    .spacing(1),
                )
                .width(Length::Fill)
                .padding([5, 7])
                .style(move |_t| container::Style {
                    background: Some(Background::Color(theme.surface_bg)),
                    border: Border {
                        color: theme.border,
                        width: 1.0,
                        radius: 5.0.into(),
                    },
                    ..Default::default()
                })
                .into(),
            );
            rows.push(
                button(
                    row![
                        icons::icon(icons::COPY, 12.0, theme.text_primary),
                        ui_text(i18n.t("sha256_copy")).size(11),
                    ]
                    .spacing(6)
                    .align_y(Vertical::Center),
                )
                .width(Length::Fill)
                .padding([5, 8])
                .style(move |_t, status| theme.secondary_button_style(status))
                .on_press(Message::CopyText(hash.clone()))
                .into(),
            );
        }
        Sha256State::Failed(err) => {
            rows.push(ui_text(ltr_isolate(err)).size(11).color(theme.danger).into());
            rows.push(
                button(ui_text(i18n.t("sha256_compute")).size(11))
                    .width(Length::Fill)
                    .padding([5, 8])
                    .style(move |_t, status| theme.secondary_button_style(status))
                    .on_press(Message::StartSha256)
                    .into(),
            );
        }
    }

    section_card(title, rows, theme)
}

/// 3-tab Video Right Drawer (`Info` | `Effects & Sync` | `Chapters`, 320px, mirrored in RTL).
#[allow(clippy::too_many_arguments)]
pub fn view_video_drawer<'a>(
    entry: &'a TabEntry,
    vstate: &'a VideoTabState,
    info: Option<&'a VideoMediaInfo>,
    active_tab: VideoDrawerTab,
    jump_input: &'a str,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let header_icon = match active_tab {
        VideoDrawerTab::Info => icons::VIDEO,
        VideoDrawerTab::EffectsSync => icons::SLIDERS,
        VideoDrawerTab::Chapters => icons::CHAPTERS,
    };
    let header = row![
        icons::icon(header_icon, 14.0, theme.accent),
        ui_text(i18n.t("inspector_title"))
            .size(13)
            .color(theme.text_primary)
            .width(Length::Fill),
        button(icons::icon(icons::CLOSE, 13.0, theme.text_muted))
            .padding(4)
            .style(move |_t, status| theme.icon_button_style(false, false, status))
            .on_press(Message::ToggleInspector),
    ]
    .spacing(8)
    .align_y(Vertical::Center)
    .padding([8, 12]);

    let tab_bar = row![
        drawer_tab_btn(
            i18n.t("video_tab_info"),
            active_tab == VideoDrawerTab::Info,
            theme,
            Message::VideoSelectDrawerTab(VideoDrawerTab::Info),
        ),
        drawer_tab_btn(
            i18n.t("video_tab_effects"),
            active_tab == VideoDrawerTab::EffectsSync,
            theme,
            Message::VideoSelectDrawerTab(VideoDrawerTab::EffectsSync),
        ),
        drawer_tab_btn(
            i18n.t("video_tab_chapters"),
            active_tab == VideoDrawerTab::Chapters,
            theme,
            Message::VideoSelectDrawerTab(VideoDrawerTab::Chapters),
        ),
    ]
    .spacing(4)
    .padding([0, 10]);

    let sections: Vec<Element<'a, Message>> = match active_tab {
        VideoDrawerTab::Info => view_video_info_sections(entry, vstate, info, theme, i18n),
        VideoDrawerTab::EffectsSync => view_video_effects_sections(vstate, theme, i18n),
        VideoDrawerTab::Chapters => {
            view_video_chapters_sections(vstate, info, jump_input, theme, i18n)
        }
    };

    let body = scrollable(column(sections).spacing(10).padding(Padding {
        top: 6.0,
        right: 10.0,
        bottom: 14.0,
        left: 10.0,
    }))
    .height(Length::Fill)
    .width(Length::Fill);

    container(
        column![header, tab_bar, body]
            .spacing(4)
            .width(Length::Fill)
            .height(Length::Fill),
    )
    .width(Length::Fixed(INSPECTOR_WIDTH))
    .height(Length::Fill)
    .style(move |_t| theme.panel_style())
    .into()
}

fn drawer_tab_btn<'a>(
    label: &'a str,
    active: bool,
    theme: ViewerTheme,
    msg: Message,
) -> Element<'a, Message> {
    button(
        container(
            ui_text(label)
                .size(11)
                .wrapping(text::Wrapping::None)
                .color(if active {
                    theme.accent
                } else {
                    theme.text_muted
                }),
        )
        .center_x(Length::Fill),
    )
    .width(Length::FillPortion(1))
    .padding([5, 4])
    .style(move |_t, status| theme.icon_button_style(active, false, status))
    .on_press(msg)
    .into()
}

fn view_video_info_sections<'a>(
    entry: &'a TabEntry,
    vstate: &'a VideoTabState,
    info: Option<&'a VideoMediaInfo>,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Vec<Element<'a, Message>> {
    let mut sections = Vec::new();
    let mut stream_rows: Vec<Element<'a, Message>> = Vec::new();

    if let Some(m) = info {
        let container_lbl = if m.container.is_empty() {
            entry.ext_badge()
        } else {
            m.container.clone()
        };
        stream_rows.push(kv_row(i18n.t("video_label_container"), container_lbl, theme));
        stream_rows.push(kv_row(
            i18n.t("video_label_codec"),
            if m.video_codec.is_empty() {
                "N/A".to_string()
            } else {
                m.video_codec.clone()
            },
            theme,
        ));
        stream_rows.push(kv_row(
            i18n.t("label_resolution"),
            format!("{} x {}", m.width, m.height),
            theme,
        ));
        stream_rows.push(kv_row(
            i18n.t("video_label_fps"),
            if m.fps > 0.0 {
                format!("{:.2} fps", m.fps)
            } else {
                "N/A".to_string()
            },
            theme,
        ));
        stream_rows.push(kv_row(
            i18n.t("video_label_bitrate"),
            format_bitrate(m.bitrate_bps),
            theme,
        ));
        stream_rows.push(kv_row(
            i18n.t("video_label_pixfmt"),
            if m.pixel_format.is_empty() {
                "N/A".to_string()
            } else {
                m.pixel_format.clone()
            },
            theme,
        ));
        stream_rows.push(kv_row(
            i18n.t("video_label_hdr"),
            if m.hdr_transfer.is_empty() {
                "SDR".to_string()
            } else {
                m.hdr_transfer.clone()
            },
            theme,
        ));
        stream_rows.push(kv_row(
            i18n.t("video_label_hwdec"),
            if m.hwdec_current.is_empty() || m.hwdec_current == "no" {
                "sw".to_string()
            } else {
                m.hwdec_current.clone()
            },
            theme,
        ));
    } else {
        stream_rows.push(kv_row(
            i18n.t("video_label_container"),
            entry.ext_badge(),
            theme,
        ));
    }
    sections.push(section_card(i18n.t("video_section_stream"), stream_rows, theme));

    // Full Audio & Subtitle track lists
    let mut track_rows: Vec<Element<'a, Message>> = Vec::new();
    if let Some(m) = info {
        track_rows.push(
            ui_text(i18n.t("video_audio"))
                .size(10)
                .color(theme.text_muted)
                .into(),
        );
        if m.audio_tracks.is_empty() {
            track_rows.push(
                ui_text(i18n.t("video_no_tracks"))
                    .size(11)
                    .color(theme.text_muted)
                    .into(),
            );
        } else {
            for tr in &m.audio_tracks {
                let lbl = format_track_line(tr);
                let sel = vstate.audio_track == Some(tr.id)
                    || (vstate.audio_track.is_none() && tr.selected);
                track_rows.push(
                    button(ui_text(lbl).size(11).color(if sel {
                        theme.accent
                    } else {
                        theme.text_primary
                    }))
                    .width(Length::Fill)
                    .padding([3, 6])
                    .style(move |_t, status| theme.icon_button_style(sel, false, status))
                    .on_press(Message::VideoSelectAudioTrack(Some(tr.id)))
                    .into(),
                );
            }
        }

        track_rows.push(
            ui_text(i18n.t("video_subtitles"))
                .size(10)
                .color(theme.text_muted)
                .into(),
        );
        if m.sub_tracks.is_empty() {
            track_rows.push(
                ui_text(i18n.t("video_no_tracks"))
                    .size(11)
                    .color(theme.text_muted)
                    .into(),
            );
        } else {
            for tr in &m.sub_tracks {
                let lbl = format_track_line(tr);
                let sel = vstate.sub_track == Some(tr.id)
                    || (vstate.sub_track.is_none() && tr.selected);
                track_rows.push(
                    button(ui_text(lbl).size(11).color(if sel {
                        theme.accent
                    } else {
                        theme.text_primary
                    }))
                    .width(Length::Fill)
                    .padding([3, 6])
                    .style(move |_t, status| theme.icon_button_style(sel, false, status))
                    .on_press(Message::VideoSelectSubTrack(Some(tr.id)))
                    .into(),
                );
            }
        }
    } else {
        track_rows.push(
            ui_text(i18n.t("video_no_tracks"))
                .size(11)
                .color(theme.text_muted)
                .into(),
        );
    }
    sections.push(section_card(i18n.t("video_section_tracks"), track_rows, theme));

    // On-Demand cancellable SHA-256 checksum
    sections.push(view_sha256_section(entry, theme, i18n));
    sections
}

fn format_track_line(tr: &viewer_core::VideoTrackInfo) -> String {
    let mut parts = vec![format!("#{}", tr.id)];
    if let Some(lang) = &tr.lang {
        parts.push(lang.clone());
    }
    if let Some(title) = &tr.title {
        parts.push(title.clone());
    }
    if let Some(codec) = &tr.codec {
        parts.push(format!("[{codec}]"));
    }
    parts.join(" ")
}

fn view_video_effects_sections<'a>(
    vstate: &'a VideoTabState,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Vec<Element<'a, Message>> {
    let mut sections = Vec::new();

    // 1. Video EQ (-100..+100)
    let eq_rows: Vec<Element<'a, Message>> = vec![
        eq_slider_row(
            i18n.t("video_eq_brightness"),
            vstate.eq.brightness,
            theme,
            Message::VideoSetEqBrightness,
        ),
        eq_slider_row(
            i18n.t("video_eq_contrast"),
            vstate.eq.contrast,
            theme,
            Message::VideoSetEqContrast,
        ),
        eq_slider_row(
            i18n.t("video_eq_saturation"),
            vstate.eq.saturation,
            theme,
            Message::VideoSetEqSaturation,
        ),
        eq_slider_row(
            i18n.t("video_eq_gamma"),
            vstate.eq.gamma,
            theme,
            Message::VideoSetEqGamma,
        ),
        eq_slider_row(
            i18n.t("video_eq_hue"),
            vstate.eq.hue,
            theme,
            Message::VideoSetEqHue,
        ),
        button(ui_text(i18n.t("video_eq_reset")).size(11))
            .width(Length::Fill)
            .padding([5, 8])
            .style(move |_t, status| theme.secondary_button_style(status))
            .on_press(Message::VideoResetEq)
            .into(),
    ];
    sections.push(section_card(i18n.t("video_section_eq"), eq_rows, theme));

    // 2. Geometry & Deinterlace
    let zoom_row = row![
        ui_text(i18n.t("video_zoom"))
            .size(11)
            .color(theme.text_muted)
            .width(Length::Fixed(58.0)),
        slider(0.5_f32..=4.0_f32, vstate.video_zoom, Message::VideoSetZoom)
            .step(0.05_f32)
            .width(Length::Fill),
        ui_text(format!("{:.2}x", vstate.video_zoom))
            .size(11)
            .color(theme.text_primary)
            .width(Length::Fixed(38.0)),
    ]
    .spacing(6)
    .align_y(Vertical::Center);

    let aspect_row = row![
        small_pill(
            i18n.t("video_aspect_auto"),
            vstate.aspect_override == VideoAspectMode::Auto,
            theme,
            Message::VideoSetAspect(VideoAspectMode::Auto),
        ),
        small_pill(
            "16:9",
            vstate.aspect_override == VideoAspectMode::Ratio16x9,
            theme,
            Message::VideoSetAspect(VideoAspectMode::Ratio16x9),
        ),
        small_pill(
            "4:3",
            vstate.aspect_override == VideoAspectMode::Ratio4x3,
            theme,
            Message::VideoSetAspect(VideoAspectMode::Ratio4x3),
        ),
        small_pill(
            "21:9",
            vstate.aspect_override == VideoAspectMode::Ratio21x9,
            theme,
            Message::VideoSetAspect(VideoAspectMode::Ratio21x9),
        ),
        small_pill(
            "1:1",
            vstate.aspect_override == VideoAspectMode::Ratio1x1,
            theme,
            Message::VideoSetAspect(VideoAspectMode::Ratio1x1),
        ),
    ]
    .spacing(3);

    let rot_flip_row = row![
        small_pill(
            i18n.t("rotate_left"),
            false,
            theme,
            Message::VideoRotateCcw,
        ),
        small_pill(
            i18n.t("rotate_right"),
            vstate.rotate_deg != 0,
            theme,
            Message::VideoRotateCw,
        ),
        small_pill(
            i18n.t("flip_h"),
            vstate.flip_h,
            theme,
            Message::VideoFlipH,
        ),
        small_pill(
            i18n.t("flip_v"),
            vstate.flip_v,
            theme,
            Message::VideoFlipV,
        ),
    ]
    .spacing(3);

    let deint_row = row![
        ui_text(i18n.t("video_deinterlace"))
            .size(11)
            .color(theme.text_muted)
            .width(Length::Fill),
        small_pill(
            i18n.t("video_deint_off"),
            vstate.deinterlace == DeinterlaceMode::Off,
            theme,
            Message::VideoSetDeinterlace(DeinterlaceMode::Off),
        ),
        small_pill(
            i18n.t("video_deint_auto"),
            vstate.deinterlace == DeinterlaceMode::Auto,
            theme,
            Message::VideoSetDeinterlace(DeinterlaceMode::Auto),
        ),
        small_pill(
            i18n.t("video_deint_on"),
            vstate.deinterlace == DeinterlaceMode::On,
            theme,
            Message::VideoSetDeinterlace(DeinterlaceMode::On),
        ),
    ]
    .spacing(3)
    .align_y(Vertical::Center);

    let geom_rows: Vec<Element<'a, Message>> = vec![
        zoom_row.into(),
        aspect_row.into(),
        rot_flip_row.into(),
        deint_row.into(),
        button(ui_text(i18n.t("reset_edits")).size(11))
            .width(Length::Fill)
            .padding([5, 8])
            .style(move |_t, status| theme.secondary_button_style(status))
            .on_press(Message::VideoResetGeometry)
            .into(),
    ];
    sections.push(section_card(
        i18n.t("video_section_geometry"),
        geom_rows,
        theme,
    ));

    // 3. Audio & Subtitle Sync Delay + Subtitle Scale
    let sync_rows: Vec<Element<'a, Message>> = vec![
        row![
            ui_text(i18n.t("video_audio_delay"))
                .size(11)
                .color(theme.text_muted)
                .width(Length::Fill),
            small_pill("-50", false, theme, Message::VideoAdjustAudioDelay(-50)),
            small_pill_owned(
                format!("{}ms", vstate.audio_delay_ms),
                vstate.audio_delay_ms != 0,
                theme,
                Message::VideoResetAudioDelay,
            ),
            small_pill("+50", false, theme, Message::VideoAdjustAudioDelay(50)),
        ]
        .spacing(3)
        .align_y(Vertical::Center)
        .into(),
        row![
            ui_text(i18n.t("video_sub_delay"))
                .size(11)
                .color(theme.text_muted)
                .width(Length::Fill),
            small_pill("-50", false, theme, Message::VideoAdjustSubDelay(-50)),
            small_pill_owned(
                format!("{}ms", vstate.sub_delay_ms),
                vstate.sub_delay_ms != 0,
                theme,
                Message::VideoResetSubDelay,
            ),
            small_pill("+50", false, theme, Message::VideoAdjustSubDelay(50)),
        ]
        .spacing(3)
        .align_y(Vertical::Center)
        .into(),
        row![
            ui_text(i18n.t("video_sub_scale"))
                .size(11)
                .color(theme.text_muted)
                .width(Length::Fixed(84.0)),
            slider(0.5_f32..=2.0_f32, vstate.sub_scale, Message::VideoSetSubScale)
                .step(0.05_f32)
                .width(Length::Fill),
            ui_text(format!("{:.2}x", vstate.sub_scale))
                .size(11)
                .color(theme.text_primary)
                .width(Length::Fixed(36.0)),
        ]
        .spacing(6)
        .align_y(Vertical::Center)
        .into(),
    ];
    sections.push(section_card(i18n.t("video_section_sync"), sync_rows, theme));

    // 4. 10-Band Audio Equalizer + Presets + Pitch Preserve
    let preset_row_1 = row![
        small_pill(
            i18n.t("video_preset_flat"),
            vstate.audio_eq_bands == AudioEqPreset::Flat.bands(),
            theme,
            Message::VideoApplyAudioEqPreset(AudioEqPreset::Flat),
        ),
        small_pill(
            i18n.t("video_preset_bass"),
            vstate.audio_eq_bands == AudioEqPreset::BassBoost.bands(),
            theme,
            Message::VideoApplyAudioEqPreset(AudioEqPreset::BassBoost),
        ),
        small_pill(
            i18n.t("video_preset_vocal"),
            vstate.audio_eq_bands == AudioEqPreset::Vocal.bands(),
            theme,
            Message::VideoApplyAudioEqPreset(AudioEqPreset::Vocal),
        ),
    ]
    .spacing(3);

    let preset_row_2 = row![
        small_pill(
            i18n.t("video_preset_cinema"),
            vstate.audio_eq_bands == AudioEqPreset::Cinema.bands(),
            theme,
            Message::VideoApplyAudioEqPreset(AudioEqPreset::Cinema),
        ),
        small_pill(
            i18n.t("video_preset_headphones"),
            vstate.audio_eq_bands == AudioEqPreset::Headphones.bands(),
            theme,
            Message::VideoApplyAudioEqPreset(AudioEqPreset::Headphones),
        ),
        small_pill(
            i18n.t("video_preset_rock"),
            vstate.audio_eq_bands == AudioEqPreset::Rock.bands(),
            theme,
            Message::VideoApplyAudioEqPreset(AudioEqPreset::Rock),
        ),
    ]
    .spacing(3);

    let mut eq10_rows: Vec<Element<'a, Message>> = vec![preset_row_1.into(), preset_row_2.into()];
    for (idx, &freq) in AUDIO_EQ_FREQUENCIES.iter().enumerate() {
        let freq_lbl = if freq >= 1000 {
            format!("{}kHz", freq / 1000)
        } else {
            format!("{freq}Hz")
        };
        let gain = vstate.audio_eq_bands[idx];
        eq10_rows.push(
            row![
                ui_text(freq_lbl)
                    .size(10)
                    .color(theme.text_muted)
                    .width(Length::Fixed(38.0)),
                slider(-12.0_f32..=12.0_f32, gain, move |v| {
                    Message::VideoSetAudioEqBand(idx, v)
                })
                .step(0.5_f32)
                .width(Length::Fill),
                ui_text(format!("{gain:+.1}"))
                    .size(10)
                    .color(if gain.abs() >= 0.05 {
                        theme.accent
                    } else {
                        theme.text_muted
                    })
                    .width(Length::Fixed(34.0)),
            ]
            .spacing(6)
            .align_y(Vertical::Center)
            .into(),
        );
    }

    eq10_rows.push(
        button(
            row![
                ui_text(i18n.t("video_pitch_preserve"))
                    .size(11)
                    .color(if vstate.pitch_correction {
                        theme.accent
                    } else {
                        theme.text_primary
                    })
                    .width(Length::Fill),
                ui_text(if vstate.pitch_correction {
                    i18n.t("video_deint_on")
                } else {
                    i18n.t("video_deint_off")
                })
                .size(11)
                .color(if vstate.pitch_correction {
                    theme.accent
                } else {
                    theme.text_muted
                }),
            ]
            .align_y(Vertical::Center),
        )
        .width(Length::Fill)
        .padding([5, 8])
        .style(move |_t, status| theme.icon_button_style(vstate.pitch_correction, false, status))
        .on_press(Message::VideoTogglePitchCorrection)
        .into(),
    );

    sections.push(section_card(
        i18n.t("video_section_audio_eq"),
        eq10_rows,
        theme,
    ));

    sections
}

fn view_video_chapters_sections<'a>(
    vstate: &'a VideoTabState,
    info: Option<&'a VideoMediaInfo>,
    jump_input: &'a str,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Vec<Element<'a, Message>> {
    let mut sections = Vec::new();

    // 1. Jump to Time card (focused directly via Ctrl+G without hiding video)
    let jump_row = row![
        icons::icon(icons::CLOCK, 13.0, theme.accent),
        text_input(i18n.t("video_jump_placeholder"), jump_input)
            .id(jump_to_time_input_id())
            .on_input(Message::VideoJumpInputChanged)
            .on_submit(Message::VideoJumpSubmit)
            .padding([5, 8])
            .size(12)
            .width(Length::Fill)
            .style(move |_t, status| theme.text_input_style(status)),
        button(ui_text(i18n.t("video_jump_btn")).size(11))
            .padding([5, 10])
            .style(move |_t, status| theme.primary_button_style(status))
            .on_press(Message::VideoJumpSubmit),
    ]
    .spacing(6)
    .align_y(Vertical::Center);
    sections.push(section_card(
        i18n.t("video_jump_to_time"),
        vec![jump_row.into()],
        theme,
    ));

    // 2. Chapters list
    let mut chap_rows: Vec<Element<'a, Message>> = Vec::new();
    let chapters = info.map(|m| m.chapters.as_slice()).unwrap_or(&[]);
    if chapters.is_empty() {
        chap_rows.push(
            ui_text(i18n.t("video_no_chapters"))
                .size(11)
                .color(theme.text_muted)
                .into(),
        );
    } else {
        for ch in chapters {
            let idx = ch.index;
            chap_rows.push(
                button(
                    row![
                        ui_text(format_timecode(ch.time_sec))
                            .size(10)
                            .wrapping(text::Wrapping::None)
                            .color(theme.accent),
                        ui_text(&ch.title)
                            .size(11)
                            .color(theme.text_primary)
                            .width(Length::Fill),
                    ]
                    .spacing(8)
                    .align_y(Vertical::Center),
                )
                .width(Length::Fill)
                .padding([4, 6])
                .style(move |_t, status| theme.icon_button_style(false, false, status))
                .on_press(Message::VideoJumpChapter(idx))
                .into(),
            );
        }
    }
    sections.push(section_card(i18n.t("video_tab_chapters"), chap_rows, theme));

    // 3. Bookmarks
    let mut bm_rows: Vec<Element<'a, Message>> = vec![
        button(
            row![
                icons::icon(icons::BOOKMARK, 12.0, rgb8(255, 255, 255)),
                ui_text(format!(
                    "{} ({})",
                    i18n.t("video_add_bookmark"),
                    format_timecode(vstate.position_sec)
                ))
                .size(11),
            ]
            .spacing(6)
            .align_y(Vertical::Center),
        )
        .width(Length::Fill)
        .padding([5, 8])
        .style(move |_t, status| theme.primary_button_style(status))
        .on_press(Message::VideoAddBookmark)
        .into(),
    ];

    if vstate.bookmarks.is_empty() {
        bm_rows.push(
            ui_text(i18n.t("video_no_bookmarks"))
                .size(11)
                .color(theme.text_muted)
                .into(),
        );
    } else {
        for (idx, (ts, label)) in vstate.bookmarks.iter().enumerate() {
            let seek_ts = *ts;
            bm_rows.push(
                row![
                    button(
                        row![
                            ui_text(format_timecode(seek_ts))
                                .size(10)
                                .wrapping(text::Wrapping::None)
                                .color(theme.accent),
                            ui_text(label)
                                .size(11)
                                .color(theme.text_primary)
                                .width(Length::Fill),
                        ]
                        .spacing(8)
                        .align_y(Vertical::Center),
                    )
                    .width(Length::Fill)
                    .padding([4, 6])
                    .style(move |_t, status| theme.icon_button_style(false, false, status))
                    .on_press(Message::VideoSeekAbsolute(seek_ts)),
                    button(icons::icon(icons::TRASH, 12.0, theme.text_muted))
                        .padding(4)
                        .style(move |_t, status| theme.icon_button_style(false, true, status))
                        .on_press(Message::VideoDeleteBookmark(idx)),
                ]
                .spacing(4)
                .align_y(Vertical::Center)
                .into(),
            );
        }
    }
    sections.push(section_card(
        i18n.t("video_section_bookmarks"),
        bm_rows,
        theme,
    ));

    sections
}

/// 3-tab Audio Right Drawer (`Info & Tags` | `EQ & Loudness` | `Lyrics & Cues`, 320px, mirrored in RTL).
#[allow(clippy::too_many_arguments)]
pub fn view_audio_drawer<'a>(
    entry: &'a TabEntry,
    astate: &'a AudioTabState,
    meta: Option<&'a AudioMetadata>,
    analysis: Option<&'a AudioAnalysis>,
    active_tab: AudioDrawerTab,
    tag_search: &'a str,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let header_icon = match active_tab {
        AudioDrawerTab::InfoTags => icons::MUSIC,
        AudioDrawerTab::EqLoudness => icons::SLIDERS,
        AudioDrawerTab::LyricsCues => icons::LYRICS,
    };
    let header = row![
        icons::icon(header_icon, 14.0, theme.accent),
        ui_text(i18n.t("inspector_title"))
            .size(13)
            .color(theme.text_primary)
            .width(Length::Fill),
        button(icons::icon(icons::CLOSE, 13.0, theme.text_muted))
            .padding(4)
            .style(move |_t, status| theme.icon_button_style(false, false, status))
            .on_press(Message::ToggleInspector),
    ]
    .spacing(8)
    .align_y(Vertical::Center)
    .padding([8, 12]);

    let tab_bar = row![
        drawer_tab_btn(
            i18n.t("audio_tab_info_tags"),
            active_tab == AudioDrawerTab::InfoTags,
            theme,
            Message::AudioSelectDrawerTab(AudioDrawerTab::InfoTags),
        ),
        drawer_tab_btn(
            i18n.t("audio_tab_eq_loudness"),
            active_tab == AudioDrawerTab::EqLoudness,
            theme,
            Message::AudioSelectDrawerTab(AudioDrawerTab::EqLoudness),
        ),
        drawer_tab_btn(
            i18n.t("audio_tab_lyrics_cues"),
            active_tab == AudioDrawerTab::LyricsCues,
            theme,
            Message::AudioSelectDrawerTab(AudioDrawerTab::LyricsCues),
        ),
    ]
    .spacing(4)
    .padding([0, 10]);

    let sections: Vec<Element<'a, Message>> = match active_tab {
        AudioDrawerTab::InfoTags => view_audio_info_tags_sections(entry, meta, tag_search, theme, i18n),
        AudioDrawerTab::EqLoudness => {
            view_audio_eq_loudness_sections(astate, analysis, theme, i18n)
        }
        AudioDrawerTab::LyricsCues => view_audio_lyrics_cues_sections(astate, meta, theme, i18n),
    };

    let body = scrollable(column(sections).spacing(10).padding(Padding {
        top: 6.0,
        right: 10.0,
        bottom: 14.0,
        left: 10.0,
    }))
    .height(Length::Fill)
    .width(Length::Fill);

    container(
        column![header, tab_bar, body]
            .spacing(4)
            .width(Length::Fill)
            .height(Length::Fill),
    )
    .width(Length::Fixed(INSPECTOR_WIDTH))
    .height(Length::Fill)
    .style(move |_t| theme.panel_style())
    .into()
}

fn view_audio_info_tags_sections<'a>(
    entry: &'a TabEntry,
    meta: Option<&'a AudioMetadata>,
    tag_search: &'a str,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Vec<Element<'a, Message>> {
    let mut sections = Vec::new();
    let mut spec_rows: Vec<Element<'a, Message>> = Vec::new();

    if let Some(m) = meta {
        let container_val = if m.container.is_empty() {
            entry.ext_badge()
        } else {
            m.container.clone()
        };
        spec_rows.push(kv_row(i18n.t("video_label_container"), container_val, theme));
        if !m.codec.is_empty() {
            spec_rows.push(kv_row(i18n.t("video_label_codec"), m.codec.clone(), theme));
        }
        let sr = format_audio_sample_rate(m.sample_rate);
        if !sr.is_empty() {
            spec_rows.push(kv_row(i18n.t("audio_label_sample_rate"), sr, theme));
        }
        if m.bit_depth > 0 {
            spec_rows.push(kv_row(
                i18n.t("label_bit_depth"),
                format!("{}-bit", m.bit_depth),
                theme,
            ));
        }
        if m.channels > 0 {
            let ch_lbl = match m.channels {
                1 => i18n.t("audio_ch_mono").to_string(),
                2 => i18n.t("audio_ch_stereo").to_string(),
                n => format!("{n} ch"),
            };
            spec_rows.push(kv_row(i18n.t("audio_label_channels"), ch_lbl, theme));
        }
        let br = format_audio_kbps(m.bitrate_kbps);
        if !br.is_empty() {
            spec_rows.push(kv_row(i18n.t("video_label_bitrate"), br, theme));
        }
        if m.duration_sec > 0.0 {
            spec_rows.push(kv_row(
                i18n.t("audio_label_duration"),
                format_audio_timecode(m.duration_sec),
                theme,
            ));
        }
        if let Some((cw, ch)) = m.cover_art_dims {
            spec_rows.push(kv_row(
                i18n.t("audio_label_cover_art"),
                format!("{cw} x {ch}"),
                theme,
            ));
        }
    } else {
        spec_rows.push(kv_row(
            i18n.t("video_label_container"),
            entry.ext_badge(),
            theme,
        ));
    }
    sections.push(section_card(i18n.t("video_section_stream"), spec_rows, theme));

    // Searchable click-to-copy tags card (deduplicated against canonical named fields)
    let mut tag_rows: Vec<Element<'a, Message>> = Vec::new();
    let mut pairs: Vec<(String, String)> = Vec::new();
    let mut seen_keys = std::collections::HashSet::<String>::new();
    if let Some(m) = meta {
        let mut push_opt = |k: &str, v: &Option<String>| {
            if let Some(val) = v.as_deref().filter(|s| !s.trim().is_empty()) {
                seen_keys.insert(k.to_ascii_lowercase());
                pairs.push((k.to_string(), val.to_string()));
            }
        };
        push_opt("Title", &m.title);
        push_opt("Artist", &m.artist);
        push_opt("Album", &m.album);
        push_opt("Album Artist", &m.album_artist);
        push_opt("Genre", &m.genre);
        push_opt("Composer", &m.composer);
        push_opt("BPM", &m.bpm);
        push_opt("Key", &m.key);
        push_opt("ReplayGain", &m.replay_gain);
        push_opt("Comment", &m.comment);
        drop(push_opt);
        if let Some(tr) = m.track_number {
            seen_keys.insert("track".to_string());
            pairs.push(("Track".to_string(), tr.to_string()));
        }
        if let Some(yr) = m.year {
            seen_keys.insert("year".to_string());
            pairs.push(("Year".to_string(), yr.to_string()));
        }
        for (ek, ev) in &m.extra_tags {
            let kt = ek.trim();
            let vt = ev.trim();
            if kt.is_empty() || vt.is_empty() {
                continue;
            }
            let norm = kt.to_ascii_lowercase();
            // Guard against canonical alias duplication even if also present in extra_tags
            let canonical_alias = match norm.as_str() {
                "tracktitle" | "title" => "title",
                "trackartist" | "artist" => "artist",
                "albumtitle" | "album" => "album",
                "albumartist" | "album artist" => "album artist",
                "recordingdate" | "year" | "date" => "year",
                "tracknumber" | "track" => "track",
                "genre" => "genre",
                "composer" => "composer",
                "bpm" | "integerbpm" => "bpm",
                "initialkey" | "key" => "key",
                "comment" => "comment",
                other => other,
            };
            if seen_keys.insert(canonical_alias.to_string()) {
                pairs.push((kt.to_string(), vt.to_string()));
            }
        }
    }

    if pairs.is_empty() {
        tag_rows.push(
            ui_text(i18n.t("audio_no_tags"))
                .size(11)
                .color(theme.text_muted)
                .into(),
        );
    } else {
        tag_rows.push(
            text_input(i18n.t("metadata_search"), tag_search)
                .id(audio_tag_search_input_id())
                .on_input(Message::AudioTagSearchChanged)
                .padding([4, 8])
                .size(11)
                .style(move |_t, status| theme.text_input_style(status))
                .into(),
        );
        let q = tag_search.trim().to_ascii_lowercase();
        let mut shown = 0usize;
        for (k, v) in pairs {
            if !q.is_empty()
                && !k.to_ascii_lowercase().contains(&q)
                && !v.to_ascii_lowercase().contains(&q)
            {
                continue;
            }
            let copy_val = v.clone();
            let item = button(
                column![
                    ui_text(k).size(10).color(theme.text_muted),
                    ui_text(v).size(11).color(theme.text_primary),
                ]
                .spacing(2)
                .width(Length::Fill),
            )
            .width(Length::Fill)
            .padding([4, 6])
            .style(move |_t, status| theme.icon_button_style(false, false, status))
            .on_press(Message::CopyText(copy_val));
            tag_rows.push(item.into());
            shown += 1;
            if shown >= 48 {
                break;
            }
        }
    }
    sections.push(section_card(i18n.t("audio_section_tags"), tag_rows, theme));

    sections.push(view_sha256_section(entry, theme, i18n));
    sections
}

fn view_audio_eq_loudness_sections<'a>(
    astate: &'a AudioTabState,
    analysis: Option<&'a AudioAnalysis>,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Vec<Element<'a, Message>> {
    let mut sections = Vec::new();

    // 1. Loudness Analysis Card
    let mut loud_rows: Vec<Element<'a, Message>> = Vec::new();
    if let Some(an) = analysis {
        loud_rows.push(kv_row(
            i18n.t("audio_label_lufs"),
            format!("{:.1} LUFS", an.integrated_lufs),
            theme,
        ));
        loud_rows.push(kv_row(
            i18n.t("audio_label_peak"),
            format!("{:.1} dBFS", an.peak_dbfs),
            theme,
        ));
        loud_rows.push(kv_row(
            i18n.t("audio_label_rms"),
            format!("{:.1} dBFS", an.rms_dbfs),
            theme,
        ));
        loud_rows.push(kv_row(
            i18n.t("audio_label_dr"),
            format!("{:.1} dB", an.dynamic_range_db),
            theme,
        ));

        let clip_color = if an.clipped_samples > 0 {
            theme.danger
        } else {
            theme.text_primary
        };
        loud_rows.push(
            row![
                ui_text(i18n.t("audio_label_clipped"))
                    .size(11)
                    .color(theme.text_muted)
                    .width(Length::FillPortion(2)),
                ui_text(format!("{}", an.clipped_samples))
                    .size(11)
                    .color(clip_color)
                    .width(Length::FillPortion(3)),
            ]
            .spacing(6)
            .align_y(Vertical::Center)
            .into(),
        );
        if an.used_ffmpeg_fallback {
            loud_rows.push(badge("FFmpeg".to_string(), theme.accent, theme));
        }
    } else {
        loud_rows.push(
            ui_text(i18n.t("audio_waveform_unavailable"))
                .size(11)
                .color(theme.text_muted)
                .into(),
        );
    }
    sections.push(section_card(i18n.t("audio_section_loudness"), loud_rows, theme));

    // 2. 10-Band Audio Equalizer + 6 Presets + Pitch-Preserve
    let preset_row_1 = row![
        small_pill(
            i18n.t("video_preset_flat"),
            astate.audio_eq_bands == AudioEqPreset::Flat.bands(),
            theme,
            Message::AudioApplyEqPreset(AudioEqPreset::Flat),
        ),
        small_pill(
            i18n.t("video_preset_bass"),
            astate.audio_eq_bands == AudioEqPreset::BassBoost.bands(),
            theme,
            Message::AudioApplyEqPreset(AudioEqPreset::BassBoost),
        ),
        small_pill(
            i18n.t("video_preset_vocal"),
            astate.audio_eq_bands == AudioEqPreset::Vocal.bands(),
            theme,
            Message::AudioApplyEqPreset(AudioEqPreset::Vocal),
        ),
    ]
    .spacing(3);

    let preset_row_2 = row![
        small_pill(
            i18n.t("video_preset_cinema"),
            astate.audio_eq_bands == AudioEqPreset::Cinema.bands(),
            theme,
            Message::AudioApplyEqPreset(AudioEqPreset::Cinema),
        ),
        small_pill(
            i18n.t("video_preset_headphones"),
            astate.audio_eq_bands == AudioEqPreset::Headphones.bands(),
            theme,
            Message::AudioApplyEqPreset(AudioEqPreset::Headphones),
        ),
        small_pill(
            i18n.t("video_preset_rock"),
            astate.audio_eq_bands == AudioEqPreset::Rock.bands(),
            theme,
            Message::AudioApplyEqPreset(AudioEqPreset::Rock),
        ),
    ]
    .spacing(3);

    let mut eq10_rows: Vec<Element<'a, Message>> = vec![preset_row_1.into(), preset_row_2.into()];
    for (idx, &freq) in AUDIO_EQ_FREQUENCIES.iter().enumerate() {
        let freq_lbl = if freq >= 1000 {
            format!("{}kHz", freq / 1000)
        } else {
            format!("{freq}Hz")
        };
        let gain = astate.audio_eq_bands[idx];
        eq10_rows.push(
            row![
                ui_text(freq_lbl)
                    .size(10)
                    .color(theme.text_muted)
                    .width(Length::Fixed(38.0)),
                slider(-12.0_f32..=12.0_f32, gain, move |v| {
                    Message::AudioSetEqBand(idx, v)
                })
                .step(0.5_f32)
                .width(Length::Fill),
                ui_text(format!("{gain:+.1}"))
                    .size(10)
                    .color(if gain.abs() >= 0.05 {
                        theme.accent
                    } else {
                        theme.text_muted
                    })
                    .width(Length::Fixed(34.0)),
            ]
            .spacing(6)
            .align_y(Vertical::Center)
            .into(),
        );
    }

    eq10_rows.push(
        button(
            row![
                ui_text(i18n.t("video_pitch_preserve"))
                    .size(11)
                    .color(if astate.pitch_preserve {
                        theme.accent
                    } else {
                        theme.text_primary
                    })
                    .width(Length::Fill),
                ui_text(if astate.pitch_preserve {
                    i18n.t("video_deint_on")
                } else {
                    i18n.t("video_deint_off")
                })
                .size(11)
                .color(if astate.pitch_preserve {
                    theme.accent
                } else {
                    theme.text_muted
                }),
            ]
            .align_y(Vertical::Center),
        )
        .width(Length::Fill)
        .padding([5, 8])
        .style(move |_t, status| theme.icon_button_style(astate.pitch_preserve, false, status))
        .on_press(Message::AudioTogglePitchPreserve)
        .into(),
    );

    sections.push(section_card(
        i18n.t("video_section_audio_eq"),
        eq10_rows,
        theme,
    ));

    sections
}

fn view_audio_lyrics_cues_sections<'a>(
    astate: &'a AudioTabState,
    meta: Option<&'a AudioMetadata>,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Vec<Element<'a, Message>> {
    let mut sections = Vec::new();

    // 1. Synced LRC / embedded lyrics viewer
    let mut lyric_rows: Vec<Element<'a, Message>> = Vec::new();
    let synced = meta.map(|m| m.synced_lyrics.as_slice()).unwrap_or(&[]);
    if !synced.is_empty() {
        let active_idx = active_lrc_line_index(synced, astate.position_sec);
        for (idx, cue) in synced.iter().enumerate() {
            let is_active = active_idx == Some(idx);
            let ts = cue.time_sec;
            let text_line = if cue.text.is_empty() {
                "..."
            } else {
                cue.text.as_str()
            };
            lyric_rows.push(
                button(
                    row![
                        ui_text(format_audio_timecode(ts))
                            .size(10)
                            .wrapping(text::Wrapping::None)
                            .color(if is_active {
                                theme.accent
                            } else {
                                theme.text_muted
                            }),
                        ui_text(text_line)
                            .size(11)
                            .color(if is_active {
                                theme.text_primary
                            } else {
                                theme.text_muted
                            })
                            .width(Length::Fill),
                    ]
                    .spacing(8)
                    .align_y(Vertical::Center),
                )
                .width(Length::Fill)
                .padding([4, 6])
                .style(move |_t, status| theme.icon_button_style(is_active, false, status))
                .on_press(Message::AudioSeekAbsolute(ts))
                .into(),
            );
        }
    } else if let Some(plain) = meta
        .and_then(|m| m.embedded_lyrics.as_deref())
        .filter(|s| !s.trim().is_empty())
    {
        lyric_rows.push(ui_text(plain).size(11).color(theme.text_primary).into());
    } else {
        lyric_rows.push(
            ui_text(i18n.t("audio_no_lyrics"))
                .size(11)
                .color(theme.text_muted)
                .into(),
        );
    }
    sections.push(section_card(i18n.t("audio_section_lyrics"), lyric_rows, theme));

    // 2. Bookmarks
    let mut bm_rows: Vec<Element<'a, Message>> = vec![button(
        row![
            icons::icon(icons::BOOKMARK, 12.0, rgb8(255, 255, 255)),
            ui_text(format!(
                "{} ({})",
                i18n.t("video_add_bookmark"),
                format_audio_timecode(astate.position_sec)
            ))
            .size(11),
        ]
        .spacing(6)
        .align_y(Vertical::Center),
    )
    .width(Length::Fill)
    .padding([5, 8])
    .style(move |_t, status| theme.primary_button_style(status))
    .on_press(Message::AudioAddBookmark)
    .into()];

    if astate.bookmarks.is_empty() {
        bm_rows.push(
            ui_text(i18n.t("video_no_bookmarks"))
                .size(11)
                .color(theme.text_muted)
                .into(),
        );
    } else {
        for (idx, (ts, label)) in astate.bookmarks.iter().enumerate() {
            let seek_ts = *ts;
            bm_rows.push(
                row![
                    button(
                        row![
                            ui_text(format_audio_timecode(seek_ts))
                                .size(10)
                                .wrapping(text::Wrapping::None)
                                .color(theme.accent),
                            ui_text(label)
                                .size(11)
                                .color(theme.text_primary)
                                .width(Length::Fill),
                        ]
                        .spacing(8)
                        .align_y(Vertical::Center),
                    )
                    .width(Length::Fill)
                    .padding([4, 6])
                    .style(move |_t, status| theme.icon_button_style(false, false, status))
                    .on_press(Message::AudioSeekAbsolute(seek_ts)),
                    button(icons::icon(icons::TRASH, 12.0, theme.text_muted))
                        .padding(4)
                        .style(move |_t, status| theme.icon_button_style(false, true, status))
                        .on_press(Message::AudioDeleteBookmark(idx)),
                ]
                .spacing(4)
                .align_y(Vertical::Center)
                .into(),
            );
        }
    }
    sections.push(section_card(
        i18n.t("video_section_bookmarks"),
        bm_rows,
        theme,
    ));

    sections
}

/// 3-tab Document Right Drawer (`Outline` | `Pages` | `Search & Info`, 320px, mirrored in RTL).
#[allow(clippy::too_many_arguments)]
pub fn view_document_drawer<'a>(
    entry: &'a TabEntry,
    dstate: &'a DocumentTabState,
    thumb_handles: &'a HashMap<usize, image::Handle>,
    collapsed_outline: &'a HashSet<String>,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let header_icon = match dstate.drawer_tab {
        DocumentDrawerTab::Outline => icons::OUTLINE,
        DocumentDrawerTab::Pages => icons::THUMBNAILS,
        DocumentDrawerTab::SearchInfo => icons::SEARCH,
    };
    let header = row![
        icons::icon(header_icon, 14.0, theme.accent),
        ui_text(i18n.t("inspector_title"))
            .size(13)
            .color(theme.text_primary)
            .width(Length::Fill),
        button(icons::icon(icons::CLOSE, 13.0, theme.text_muted))
            .padding(4)
            .style(move |_t, status| theme.icon_button_style(false, false, status))
            .on_press(Message::ToggleInspector),
    ]
    .spacing(8)
    .align_y(Vertical::Center)
    .padding([8, 12]);

    let tab_bar = row![
        drawer_tab_btn(
            i18n.t("doc_tab_outline"),
            dstate.drawer_tab == DocumentDrawerTab::Outline,
            theme,
            Message::DocSelectDrawerTab(DocumentDrawerTab::Outline),
        ),
        drawer_tab_btn(
            i18n.t("doc_tab_pages"),
            dstate.drawer_tab == DocumentDrawerTab::Pages,
            theme,
            Message::DocSelectDrawerTab(DocumentDrawerTab::Pages),
        ),
        drawer_tab_btn(
            i18n.t("doc_tab_search_info"),
            dstate.drawer_tab == DocumentDrawerTab::SearchInfo,
            theme,
            Message::DocSelectDrawerTab(DocumentDrawerTab::SearchInfo),
        ),
    ]
    .spacing(4)
    .padding([0, 10]);

    let sections: Vec<Element<'a, Message>> = match dstate.drawer_tab {
        DocumentDrawerTab::Outline => {
            view_doc_outline_sections(entry, dstate, collapsed_outline, theme, i18n)
        }
        DocumentDrawerTab::Pages => view_doc_pages_sections(dstate, thumb_handles, theme, i18n),
        DocumentDrawerTab::SearchInfo => view_doc_search_info_sections(entry, dstate, theme, i18n),
    };

    let body = scrollable(column(sections).spacing(10).padding(Padding {
        top: 6.0,
        right: 10.0,
        bottom: 14.0,
        left: 10.0,
    }))
    .height(Length::Fill)
    .width(Length::Fill);

    container(
        column![header, tab_bar, body]
            .spacing(4)
            .width(Length::Fill)
            .height(Length::Fill),
    )
    .width(Length::Fixed(INSPECTOR_WIDTH))
    .height(Length::Fill)
    .style(move |_t| theme.panel_style())
    .into()
}

fn view_doc_outline_sections<'a>(
    entry: &'a TabEntry,
    dstate: &'a DocumentTabState,
    collapsed: &'a HashSet<String>,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Vec<Element<'a, Message>> {
    let mut rows: Vec<Element<'a, Message>> = Vec::new();
    if dstate.outline.is_empty() {
        rows.push(
            ui_text(i18n.t("doc_no_outline"))
                .size(11)
                .color(theme.text_muted)
                .into(),
        );
    } else {
        let flat_pages = flatten_outline_pages(&dstate.outline);
        let active_flat_idx = resolve_active_outline_index(
            &flat_pages,
            dstate.current_page,
            entry.active_outline_index,
        );
        let mut flat_cursor = 0usize;
        for (idx, item) in dstate.outline.iter().enumerate() {
            push_outline_tree_rows(
                item,
                &format!("{idx}"),
                0,
                active_flat_idx,
                &mut flat_cursor,
                collapsed,
                theme,
                &mut rows,
            );
        }
    }
    vec![section_card(i18n.t("doc_tab_outline"), rows, theme)]
}

fn count_outline_nodes(items: &[OutlineItem]) -> usize {
    items
        .iter()
        .map(|it| 1 + count_outline_nodes(&it.children))
        .sum()
}

#[allow(clippy::too_many_arguments)]
fn push_outline_tree_rows<'a>(
    item: &'a OutlineItem,
    node_key: &str,
    depth: usize,
    active_flat_idx: Option<usize>,
    flat_cursor: &mut usize,
    collapsed: &'a HashSet<String>,
    theme: ViewerTheme,
    out: &mut Vec<Element<'a, Message>>,
) {
    let my_flat_idx = *flat_cursor;
    *flat_cursor += 1;

    if out.len() >= 180 {
        *flat_cursor += count_outline_nodes(&item.children);
        return;
    }
    let has_children = !item.children.is_empty();
    let is_collapsed = collapsed.contains(node_key);
    let is_active = active_flat_idx == Some(my_flat_idx);
    let indent = ((depth.min(5)) as f32) * 12.0;

    let mut line_items: Vec<Element<'a, Message>> = Vec::new();
    if indent > 0.0 {
        line_items.push(Space::with_width(Length::Fixed(indent)).into());
    }
    if has_children {
        let key_owned = node_key.to_string();
        line_items.push(
            button(
                ui_text(if is_collapsed { "+" } else { "-" })
                    .size(10)
                    .wrapping(text::Wrapping::None)
                    .color(theme.text_muted),
            )
            .padding([1, 4])
            .style(move |_t, status| theme.icon_button_style(false, false, status))
            .on_press(Message::DocToggleOutlineNode(key_owned))
            .into(),
        );
    }
    line_items.push(
        button(
            row![
                ui_text(&item.title)
                    .size(11)
                    .color(if is_active {
                        theme.accent
                    } else {
                        theme.text_primary
                    })
                    .width(Length::Fill),
                ui_text(format!("{}", item.page_index + 1))
                    .size(10)
                    .wrapping(text::Wrapping::None)
                    .color(theme.text_muted),
            ]
            .spacing(6)
            .align_y(Vertical::Center),
        )
        .width(Length::Fill)
        .padding([4, 6])
        .style(move |_t, status| theme.icon_button_style(is_active, false, status))
        .on_press(Message::DocOutlineJump {
            flat_index: my_flat_idx,
            page_index: item.page_index,
        })
        .into(),
    );

    out.push(
        row(line_items)
            .spacing(2)
            .align_y(Vertical::Center)
            .width(Length::Fill)
            .into(),
    );

    if has_children {
        if is_collapsed {
            *flat_cursor += count_outline_nodes(&item.children);
        } else {
            for (c_idx, child) in item.children.iter().enumerate() {
                push_outline_tree_rows(
                    child,
                    &format!("{node_key}.{c_idx}"),
                    depth + 1,
                    active_flat_idx,
                    flat_cursor,
                    collapsed,
                    theme,
                    out,
                );
            }
        }
    }
}

fn view_doc_pages_sections<'a>(
    dstate: &'a DocumentTabState,
    thumb_handles: &'a HashMap<usize, image::Handle>,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Vec<Element<'a, Message>> {
    let mut sections = Vec::new();

    // 1. Page Bookmarks CRUD
    let mut bm_rows: Vec<Element<'a, Message>> = vec![button(
        row![
            icons::icon(icons::BOOKMARK, 12.0, rgb8(255, 255, 255)),
            ui_text(format!(
                "{} ({} {})",
                i18n.t("video_add_bookmark"),
                i18n.t("anim_page"),
                dstate.current_page + 1
            ))
            .size(11),
        ]
        .spacing(6)
        .align_y(Vertical::Center),
    )
    .width(Length::Fill)
    .padding([5, 8])
    .style(move |_t, status| theme.primary_button_style(status))
    .on_press(Message::DocAddBookmark)
    .into()];

    if dstate.bookmarks.is_empty() {
        bm_rows.push(
            ui_text(i18n.t("video_no_bookmarks"))
                .size(11)
                .color(theme.text_muted)
                .into(),
        );
    } else {
        for (idx, bm) in dstate.bookmarks.iter().enumerate() {
            let p_idx = bm.page_index;
            bm_rows.push(
                row![
                    button(
                        row![
                            ui_text(format!("p.{}", p_idx + 1))
                                .size(10)
                                .wrapping(text::Wrapping::None)
                                .color(theme.accent),
                            ui_text(&bm.label)
                                .size(11)
                                .color(theme.text_primary)
                                .width(Length::Fill),
                        ]
                        .spacing(8)
                        .align_y(Vertical::Center),
                    )
                    .width(Length::Fill)
                    .padding([4, 6])
                    .style(move |_t, status| theme.icon_button_style(
                        p_idx == dstate.current_page,
                        false,
                        status,
                    ))
                    .on_press(Message::DocGotoPage(p_idx)),
                    button(icons::icon(icons::TRASH, 12.0, theme.text_muted))
                        .padding(4)
                        .style(move |_t, status| theme.icon_button_style(false, true, status))
                        .on_press(Message::DocDeleteBookmark(idx)),
                ]
                .spacing(4)
                .align_y(Vertical::Center)
                .into(),
            );
        }
    }
    sections.push(section_card(
        i18n.t("video_section_bookmarks"),
        bm_rows,
        theme,
    ));

    // 2. Lazy-rendered compact page thumbnail grid (windowed for 1,000-page safety)
    let mut thumb_rows: Vec<Element<'a, Message>> = Vec::new();
    let total = dstate.page_count;
    if total == 0 {
        thumb_rows.push(
            ui_text(i18n.t("doc_no_pages"))
                .size(11)
                .color(theme.text_muted)
                .into(),
        );
    } else {
        let (win_start, win_end) = if total <= 30 {
            (0, total)
        } else {
            let s = dstate.current_page.saturating_sub(8);
            let e = (s + 24).min(total);
            (e.saturating_sub(24), e)
        };

        let indices: Vec<usize> = (win_start..win_end).collect();
        for pair in indices.chunks(2) {
            let mut cells: Vec<Element<'a, Message>> = Vec::with_capacity(2);
            for &p_idx in pair {
                let is_active = p_idx == dstate.current_page;
                let thumb_box: Element<'a, Message> = if let Some(handle) = thumb_handles.get(&p_idx)
                {
                    container(
                        image(handle.clone())
                            .width(Length::Fill)
                            .height(Length::Fixed(104.0))
                            .content_fit(ContentFit::Contain),
                    )
                    .width(Length::Fill)
                    .height(Length::Fixed(104.0))
                    .center_x(Length::Fill)
                    .center_y(Length::Fill)
                    .style(move |_t| container::Style {
                        background: Some(Background::Color(theme.surface_bg)),
                        border: Border {
                            color: if is_active { theme.accent } else { theme.border },
                            width: if is_active { 1.5 } else { 1.0 },
                            radius: 4.0.into(),
                        },
                        ..Default::default()
                    })
                    .into()
                } else {
                    container(
                        column![
                            icons::icon(icons::DOCUMENT, 18.0, theme.text_muted),
                            ui_text(format!("{}", p_idx + 1))
                                .size(11)
                                .wrapping(text::Wrapping::None)
                                .color(theme.text_muted),
                        ]
                        .spacing(4)
                        .align_x(Horizontal::Center),
                    )
                    .width(Length::Fill)
                    .height(Length::Fixed(104.0))
                    .center_x(Length::Fill)
                    .center_y(Length::Fill)
                    .style(move |_t| container::Style {
                        background: Some(Background::Color(theme.surface_bg)),
                        border: Border {
                            color: if is_active { theme.accent } else { theme.border },
                            width: if is_active { 1.5 } else { 1.0 },
                            radius: 4.0.into(),
                        },
                        ..Default::default()
                    })
                    .into()
                };

                cells.push(
                    button(
                        column![
                            thumb_box,
                            ui_text(format!("{} {}", i18n.t("anim_page"), p_idx + 1))
                                .size(10)
                                .wrapping(text::Wrapping::None)
                                .color(if is_active {
                                    theme.accent
                                } else {
                                    theme.text_muted
                                }),
                        ]
                        .spacing(3)
                        .align_x(Horizontal::Center)
                        .width(Length::Fill),
                    )
                    .width(Length::FillPortion(1))
                    .padding(3)
                    .style(move |_t, status| theme.icon_button_style(is_active, false, status))
                    .on_press(Message::DocGotoPage(p_idx))
                    .into(),
                );
            }
            if cells.len() < 2 {
                cells.push(Space::with_width(Length::FillPortion(1)).into());
            }
            thumb_rows.push(row(cells).spacing(6).width(Length::Fill).into());
        }
    }
    sections.push(section_card(i18n.t("doc_tab_pages"), thumb_rows, theme));
    sections
}

fn view_doc_search_info_sections<'a>(
    entry: &'a TabEntry,
    dstate: &'a DocumentTabState,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Vec<Element<'a, Message>> {
    let mut sections = Vec::new();

    // 1. Live Ctrl+F Search Card
    let search_bar = row![
        text_input(i18n.t("doc_search_placeholder"), &dstate.search_query)
            .id(doc_search_input_id())
            .on_input(Message::DocSearchQueryChanged)
            .on_submit(Message::DocSearchSubmit)
            .padding([5, 8])
            .size(11)
            .width(Length::Fill)
            .style(move |_t, status| theme.text_input_style(status)),
        if entry.doc_searching {
            button(ui_text(i18n.t("sha256_cancel")).size(10))
                .padding([5, 8])
                .style(move |_t, status| theme.icon_button_style(false, true, status))
                .on_press(Message::DocSearchCancel)
        } else {
            button(icons::icon(icons::SEARCH, 12.0, rgb8(255, 255, 255)))
                .padding([5, 8])
                .style(move |_t, status| theme.primary_button_style(status))
                .on_press(Message::DocSearchSubmit)
        },
    ]
    .spacing(5)
    .align_y(Vertical::Center);

    let mut search_rows: Vec<Element<'a, Message>> = vec![search_bar.into()];

    if entry.doc_searching {
        search_rows.push(
            ui_text(i18n.t("doc_searching"))
                .size(11)
                .color(theme.text_muted)
                .into(),
        );
    } else if !dstate.search_hits.is_empty() {
        let total_hits = dstate.search_hits.len();
        let active_num = dstate.active_hit.map(|i| i + 1).unwrap_or(0);
        search_rows.push(
            row![
                ui_text(format!("{active_num} / {total_hits}"))
                    .size(11)
                    .wrapping(text::Wrapping::None)
                    .color(theme.accent)
                    .width(Length::Fill),
                button(icons::icon(icons::STEP_PREV, 12.0, theme.text_primary))
                    .padding([3, 6])
                    .style(move |_t, status| theme.secondary_button_style(status))
                    .on_press(Message::DocSearchPrevHit),
                button(icons::icon(icons::STEP_NEXT, 12.0, theme.text_primary))
                    .padding([3, 6])
                    .style(move |_t, status| theme.secondary_button_style(status))
                    .on_press(Message::DocSearchNextHit),
            ]
            .spacing(4)
            .align_y(Vertical::Center)
            .into(),
        );

        for (idx, hit) in dstate.search_hits.iter().take(60).enumerate() {
            let is_active = dstate.active_hit == Some(idx);
            let snippet = if hit.snippet.chars().count() > 72 {
                let s: String = hit.snippet.chars().take(69).collect();
                format!("{s}...")
            } else {
                hit.snippet.clone()
            };
            search_rows.push(
                button(
                    column![
                        ui_text(format!("{} {}", i18n.t("anim_page"), hit.page_index + 1))
                            .size(10)
                            .wrapping(text::Wrapping::None)
                            .color(if is_active {
                                theme.accent
                            } else {
                                theme.text_muted
                            }),
                        ui_text(snippet).size(11).color(theme.text_primary),
                    ]
                    .spacing(2)
                    .width(Length::Fill),
                )
                .width(Length::Fill)
                .padding([4, 6])
                .style(move |_t, status| theme.icon_button_style(is_active, false, status))
                .on_press(Message::DocSearchJumpHit(idx))
                .into(),
            );
        }
    } else if !dstate.search_query.trim().is_empty() {
        search_rows.push(
            ui_text(i18n.t("doc_no_hits"))
                .size(11)
                .color(theme.text_muted)
                .into(),
        );
    }
    sections.push(section_card(i18n.t("doc_section_search"), search_rows, theme));

    // 2. Document Info Card
    let mut info_rows: Vec<Element<'a, Message>> = Vec::new();
    let meta = &dstate.metadata;
    info_rows.push(kv_row(
        i18n.t("label_format"),
        format!("{:?}", dstate.format).to_ascii_uppercase(),
        theme,
    ));
    info_rows.push(kv_row(
        i18n.t("doc_label_pages"),
        format!("{}", dstate.page_count),
        theme,
    ));
    if let Some(&(pw, ph)) = dstate.page_sizes_pt.get(dstate.current_page) {
        info_rows.push(kv_row(
            i18n.t("doc_label_page_size"),
            format!("{:.0} x {:.0} pt", pw, ph),
            theme,
        ));
    }
    if let Some(ref v) = meta.format_version {
        info_rows.push(kv_row(i18n.t("doc_label_version"), v.clone(), theme));
    }
    if let Some(ref v) = meta.title {
        info_rows.push(kv_row(i18n.t("doc_label_title"), v.clone(), theme));
    }
    if let Some(ref v) = meta.author {
        info_rows.push(kv_row(i18n.t("doc_label_author"), v.clone(), theme));
    }
    if let Some(ref v) = meta.subject {
        info_rows.push(kv_row(i18n.t("doc_label_subject"), v.clone(), theme));
    }
    if let Some(ref v) = meta.creator {
        info_rows.push(kv_row(i18n.t("doc_label_creator"), v.clone(), theme));
    }
    if let Some(ref v) = meta.producer {
        info_rows.push(kv_row(i18n.t("doc_label_producer"), v.clone(), theme));
    }
    info_rows.push(kv_row(
        i18n.t("doc_label_encrypted"),
        if meta.encrypted || dstate.password_required {
            i18n.t("doc_yes").to_string()
        } else {
            i18n.t("doc_no").to_string()
        },
        theme,
    ));
    sections.push(section_card(i18n.t("doc_section_info"), info_rows, theme));

    // 3. Cancellable SHA-256 Checksum
    sections.push(view_sha256_section(entry, theme, i18n));
    sections
}

fn eq_slider_row<'a>(
    label: &'a str,
    val: i32,
    theme: ViewerTheme,
    on_change: impl Fn(i32) -> Message + 'a,
) -> Element<'a, Message> {
    row![
        ui_text(label)
            .size(11)
            .color(theme.text_muted)
            .width(Length::Fixed(74.0)),
        slider(-100_i32..=100_i32, val, on_change)
            .step(1_i32)
            .width(Length::Fill),
        ui_text(format!("{val:+}"))
            .size(11)
            .color(if val != 0 {
                theme.accent
            } else {
                theme.text_muted
            })
            .width(Length::Fixed(34.0)),
    ]
    .spacing(6)
    .align_y(Vertical::Center)
    .into()
}

fn small_pill<'a>(
    label: &'a str,
    active: bool,
    theme: ViewerTheme,
    msg: Message,
) -> Element<'a, Message> {
    button(
        ui_text(label)
            .size(10)
            .wrapping(text::Wrapping::None)
            .color(if active {
                theme.accent
            } else {
                theme.text_primary
            }),
    )
    .padding([3, 6])
    .style(move |_t, status| theme.icon_button_style(active, false, status))
    .on_press(msg)
    .into()
}

fn small_pill_owned<'a>(
    label: String,
    active: bool,
    theme: ViewerTheme,
    msg: Message,
) -> Element<'a, Message> {
    button(
        ui_text(label)
            .size(10)
            .wrapping(text::Wrapping::None)
            .color(if active {
                theme.accent
            } else {
                theme.text_primary
            }),
    )
    .padding([3, 6])
    .style(move |_t, status| theme.icon_button_style(active, false, status))
    .on_press(msg)
    .into()
}

/// 3-tab 3D Model Right Inspector (`Scene` | `Materials` | `Info`, 320px, mirrored in RTL).
#[allow(clippy::too_many_arguments)]
pub fn view_model3d_drawer<'a>(
    entry: &'a TabEntry,
    mstate: &'a Model3DTabState,
    studio: &'a crate::state::Model3DStudioState,
    scene: Option<&'a Scene3D>,
    audit: Option<&'a viewer_core::MeshHealthAudit>,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let header = row![
        icons::icon(icons::CUBE, 14.0, theme.accent),
        ui_text(i18n.t("inspector_title"))
            .size(13)
            .wrapping(text::Wrapping::None)
            .color(theme.text_primary)
            .width(Length::Fill),
        button(icons::icon(icons::CLOSE, 13.0, theme.text_muted))
            .padding(4)
            .style(move |_t, status| theme.icon_button_style(false, false, status))
            .on_press(Message::ToggleInspector),
    ]
    .spacing(8)
    .align_y(Vertical::Center)
    .padding([8, 12]);

    let tab_bar = row![
        drawer_tab_btn(
            i18n.t("m3d_tab_scene"),
            mstate.drawer_tab == Model3DDrawerTab::Scene,
            theme,
            Message::Model3DSelectDrawerTab(Model3DDrawerTab::Scene),
        ),
        drawer_tab_btn(
            i18n.t("m3d_tab_materials"),
            mstate.drawer_tab == Model3DDrawerTab::Materials,
            theme,
            Message::Model3DSelectDrawerTab(Model3DDrawerTab::Materials),
        ),
        drawer_tab_btn(
            i18n.t("m3d_tab_info"),
            mstate.drawer_tab == Model3DDrawerTab::Info,
            theme,
            Message::Model3DSelectDrawerTab(Model3DDrawerTab::Info),
        ),
    ]
    .spacing(4)
    .padding([0, 10]);

    let sections: Vec<Element<'a, Message>> = match mstate.drawer_tab {
        Model3DDrawerTab::Scene => {
            view_m3d_scene_sections(entry, mstate, studio, scene, theme, i18n)
        }
        Model3DDrawerTab::Materials => view_m3d_materials_sections(entry, scene, theme, i18n),
        Model3DDrawerTab::Info => view_m3d_info_sections(entry, mstate, scene, audit, theme, i18n),
    };

    let body = scrollable(column(sections).spacing(10).padding(Padding {
        top: 6.0,
        right: 10.0,
        bottom: 14.0,
        left: 10.0,
    }))
    .height(Length::Fill)
    .width(Length::Fill);

    container(
        column![header, tab_bar, body]
            .spacing(4)
            .width(Length::Fill)
            .height(Length::Fill),
    )
    .width(Length::Fixed(INSPECTOR_WIDTH))
    .height(Length::Fill)
    .style(move |_t| theme.panel_style())
    .into()
}

fn view_m3d_scene_sections<'a>(
    entry: &'a TabEntry,
    mstate: &'a Model3DTabState,
    studio: &'a crate::state::Model3DStudioState,
    scene: Option<&'a Scene3D>,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Vec<Element<'a, Message>> {
    use crate::message::Model3DClipAxis;
    let mut sections = Vec::new();

    // Collapsible Studio & CAD Tools card (Cross-Section, Explode, Lighting, 3D Ruler)
    let studio_hdr = button(
        row![
            icons::icon(icons::SLICE, 12.0, theme.accent),
            ui_text(i18n.t("m3d_section_studio"))
                .size(11)
                .wrapping(text::Wrapping::None)
                .color(theme.accent)
                .width(Length::Fill),
            icons::icon(
                if studio.studio_section_open {
                    icons::CHEVRON_DOWN
                } else {
                    icons::STEP_NEXT
                },
                11.0,
                theme.text_muted,
            ),
        ]
        .spacing(6)
        .align_y(Vertical::Center),
    )
    .width(Length::Fill)
    .padding([2, 2])
    .style(move |_t, status| theme.icon_button_style(false, false, status))
    .on_press(Message::Model3DToggleStudioSection);

    let mut studio_items: Vec<Element<'a, Message>> = vec![studio_hdr.into()];
    if studio.studio_section_open {
        // Cross-Section axis pills + Flip + Offset slider
        studio_items.push(
            row![
                icons::icon(icons::SLICE, 11.0, theme.text_muted),
                ui_text(i18n.t("m3d_slice"))
                    .size(10.5)
                    .wrapping(text::Wrapping::None)
                    .color(theme.text_muted)
                    .width(Length::Fill),
                small_pill_owned(
                    i18n.t("m3d_slice_flip").to_string(),
                    studio.clip_flip,
                    theme,
                    Message::Model3DToggleClipFlip,
                ),
            ]
            .spacing(4)
            .align_y(Vertical::Center)
            .into(),
        );
        studio_items.push(
            row![
                small_pill_owned(
                    i18n.t("m3d_slice_off").to_string(),
                    studio.clip_axis == Model3DClipAxis::Off,
                    theme,
                    Message::Model3DSetClipAxis(Model3DClipAxis::Off),
                ),
                small_pill_owned(
                    "X".to_string(),
                    studio.clip_axis == Model3DClipAxis::X,
                    theme,
                    Message::Model3DSetClipAxis(Model3DClipAxis::X),
                ),
                small_pill_owned(
                    "Y".to_string(),
                    studio.clip_axis == Model3DClipAxis::Y,
                    theme,
                    Message::Model3DSetClipAxis(Model3DClipAxis::Y),
                ),
                small_pill_owned(
                    "Z".to_string(),
                    studio.clip_axis == Model3DClipAxis::Z,
                    theme,
                    Message::Model3DSetClipAxis(Model3DClipAxis::Z),
                ),
            ]
            .spacing(4)
            .into(),
        );
        if studio.clip_axis != Model3DClipAxis::Off {
            studio_items.push(
                column![
                    row![
                        ui_text(i18n.t("m3d_slice_offset"))
                            .size(10)
                            .wrapping(text::Wrapping::None)
                            .color(theme.text_muted)
                            .width(Length::Fill),
                        ui_text(ltr_isolate(&format!("{:+.2}", studio.clip_offset)))
                            .size(10)
                            .wrapping(text::Wrapping::None)
                            .color(theme.text_primary),
                    ],
                    slider(-1.0..=1.0, studio.clip_offset, Message::Model3DSetClipOffset)
                        .step(0.01_f32),
                ]
                .spacing(2)
                .into(),
            );
        }

        // Exploded View (0..100%)
        studio_items.push(
            column![
                row![
                    icons::icon(icons::EXPLODE, 11.0, theme.text_muted),
                    ui_text(i18n.t("m3d_explode"))
                        .size(10.5)
                        .wrapping(text::Wrapping::None)
                        .color(theme.text_muted)
                        .width(Length::Fill),
                    ui_text(ltr_isolate(&format!(
                        "{}%",
                        (studio.explode_factor * 100.0).round() as u32
                    )))
                    .size(10)
                    .wrapping(text::Wrapping::None)
                    .color(theme.text_primary),
                ]
                .spacing(4)
                .align_y(Vertical::Center),
                slider(0.0..=1.0, studio.explode_factor, Message::Model3DSetExplodeFactor)
                    .step(0.01_f32),
            ]
            .spacing(2)
            .into(),
        );

        // Lighting Rotation (0..360°) & Exposure (0.25..3.0)
        studio_items.push(
            column![
                row![
                    icons::icon(icons::SUN, 11.0, theme.text_muted),
                    ui_text(i18n.t("m3d_env_rotation"))
                        .size(10.5)
                        .wrapping(text::Wrapping::None)
                        .color(theme.text_muted)
                        .width(Length::Fill),
                    ui_text(ltr_isolate(&format!(
                        "{} deg",
                        studio.env_rotation_deg.round() as i32
                    )))
                    .size(10)
                    .wrapping(text::Wrapping::None)
                    .color(theme.text_primary),
                ]
                .spacing(4)
                .align_y(Vertical::Center),
                slider(0.0..=360.0, studio.env_rotation_deg, Message::Model3DSetEnvRotation)
                    .step(1.0_f32),
            ]
            .spacing(2)
            .into(),
        );
        studio_items.push(
            column![
                row![
                    ui_text(i18n.t("m3d_env_exposure"))
                        .size(10.5)
                        .wrapping(text::Wrapping::None)
                        .color(theme.text_muted)
                        .width(Length::Fill),
                    ui_text(ltr_isolate(&format!("{:.2}x", studio.env_exposure)))
                        .size(10)
                        .wrapping(text::Wrapping::None)
                        .color(theme.text_primary),
                ],
                slider(0.25..=3.0, studio.env_exposure, Message::Model3DSetEnvExposure)
                    .step(0.05_f32),
            ]
            .spacing(2)
            .into(),
        );

        // Measurement Readout block
        let mut meas_rows: Vec<Element<'a, Message>> = vec![row![
            icons::icon(icons::RULER, 11.0, theme.accent),
            ui_text(i18n.t("m3d_section_measure"))
                .size(10.5)
                .wrapping(text::Wrapping::None)
                .color(theme.text_primary)
                .width(Length::Fill),
            small_pill_owned(
                i18n.t("m3d_clear").to_string(),
                false,
                theme,
                Message::Model3DClearMeasurement,
            ),
        ]
        .spacing(4)
        .align_y(Vertical::Center)
        .into()];
        if let Some(readout) = viewer_core::MeasurementReadout::from_points(&studio.measure_points)
        {
            meas_rows.push(kv_row(
                i18n.t("m3d_distance"),
                ltr_isolate(&format!("{:.4}", readout.distance)),
                theme,
            ));
            meas_rows.push(kv_row(
                "dX / dY / dZ",
                ltr_isolate(&format!(
                    "{:.3} / {:.3} / {:.3}",
                    readout.delta[0], readout.delta[1], readout.delta[2]
                )),
                theme,
            ));
            if let Some(deg) = readout.angle_deg {
                meas_rows.push(kv_row(
                    i18n.t("m3d_angle"),
                    ltr_isolate(&format!("{deg:.2} deg")),
                    theme,
                ));
            }
            if studio.measure_snapped {
                meas_rows.push(badge(i18n.t("m3d_snap").to_string(), theme.accent, theme));
            }
        } else {
            meas_rows.push(
                ui_text(i18n.t("m3d_measure_hint"))
                    .size(10)
                    .color(theme.text_muted)
                    .into(),
            );
        }
        studio_items.push(
            container(column(meas_rows).spacing(4).padding(6))
                .width(Length::Fill)
                .style(move |_t| container::Style {
                    background: Some(Background::Color(theme.surface_bg)),
                    border: Border {
                        color: theme.border,
                        width: 1.0,
                        radius: 6.0.into(),
                    },
                    ..Default::default()
                })
                .into(),
        );
    }
    sections.push(
        container(column(studio_items).spacing(6).padding(10))
            .width(Length::Fill)
            .style(move |_t| container::Style {
                background: Some(Background::Color(theme.tab_inactive_bg)),
                border: Border {
                    color: theme.border,
                    width: 1.0,
                    radius: 8.0.into(),
                },
                ..Default::default()
            })
            .into(),
    );

    let search_bar = text_input(i18n.t("m3d_search_placeholder"), &mstate.scene_search)
        .id(model3d_scene_search_input_id())
        .on_input(Message::Model3DSceneSearchChanged)
        .padding([5, 8])
        .size(11)
        .style(move |_t, status| theme.text_input_style(status));

    let Some(sc) = scene else {
        let placeholder_rows: Vec<Element<'a, Message>> = if let Some(err) = entry.error.as_deref() {
            vec![
                row![
                    icons::icon(icons::ALERT, 13.0, theme.danger),
                    ui_text(i18n.t("m3d_load_failed"))
                        .size(11)
                        .color(theme.danger),
                ]
                .spacing(6)
                .align_y(Vertical::Center)
                .into(),
                ui_text(ltr_isolate(err))
                    .size(10.5)
                    .color(theme.text_muted)
                    .into(),
            ]
        } else if entry.model3d_loading {
            vec![
                search_bar.into(),
                ui_text(i18n.t("m3d_loading"))
                    .size(11)
                    .color(theme.text_muted)
                    .into(),
            ]
        } else {
            vec![ui_text(i18n.t("m3d_scene_empty"))
                .size(11)
                .color(theme.text_muted)
                .into()]
        };
        sections.push(section_card(i18n.t("m3d_tab_scene"), placeholder_rows, theme));
        return sections;
    };

    let q = mstate.scene_search.trim().to_ascii_lowercase();
    let mut mesh_rows: Vec<Element<'a, Message>> = vec![search_bar.into()];
    for (p_idx, prim) in sc.primitives.iter().enumerate() {
        let name = if prim.name.trim().is_empty() {
            format!("Mesh {}", p_idx + 1)
        } else {
            prim.name.clone()
        };
        if !q.is_empty() && !name.to_ascii_lowercase().contains(&q) {
            continue;
        }
        let hidden = mstate.hidden_primitives.contains(&p_idx);
        let tri_count = if prim.indices.is_empty() {
            prim.vertices.len() / 3
        } else {
            prim.indices.len() / 3
        };
        let count_lbl = match prim.topology {
            viewer_core::PrimitiveTopologyMode::Triangles => format!("{tri_count} tris"),
            viewer_core::PrimitiveTopologyMode::Points => format!("{} pts", prim.vertices.len()),
        };
        mesh_rows.push(
            button(
                row![
                    icons::icon(
                        icons::CUBE,
                        12.0,
                        if hidden {
                            with_alpha(theme.text_muted, 0.45)
                        } else {
                            theme.accent
                        },
                    ),
                    container(
                        ui_text(ltr_isolate(&name))
                            .size(11)
                            .wrapping(text::Wrapping::None)
                            .color(if hidden {
                                theme.text_muted
                            } else {
                                theme.text_primary
                            }),
                    )
                    .width(Length::Fill)
                    .clip(true),
                    ui_text(ltr_isolate(&count_lbl))
                        .size(10)
                        .wrapping(text::Wrapping::None)
                        .color(theme.text_muted),
                ]
                .spacing(6)
                .align_y(Vertical::Center),
            )
            .width(Length::Fill)
            .padding([4, 6])
            .style(move |_t, status| theme.icon_button_style(!hidden, false, status))
            .on_press(Message::Model3DTogglePrimitiveVisible(p_idx))
            .into(),
        );
    }
    sections.push(section_card(i18n.t("m3d_section_meshes"), mesh_rows, theme));

    // Skeleton / Bones card (when rigged)
    if !sc.skins.is_empty() {
        let mut bone_rows: Vec<Element<'a, Message>> = Vec::new();
        for skin in &sc.skins {
            for &node_idx in skin.joints.iter().take(64) {
                let bname = sc
                    .nodes
                    .get(node_idx)
                    .map(|n| n.name.as_str())
                    .unwrap_or("Bone");
                if !q.is_empty() && !bname.to_ascii_lowercase().contains(&q) {
                    continue;
                }
                bone_rows.push(
                    row![
                        icons::icon(icons::BONE, 11.0, theme.text_muted),
                        ui_text(ltr_isolate(bname))
                            .size(10.5)
                            .wrapping(text::Wrapping::None)
                            .color(theme.text_primary),
                    ]
                    .spacing(6)
                    .align_y(Vertical::Center)
                    .into(),
                );
            }
        }
        if !bone_rows.is_empty() {
            sections.push(section_card(i18n.t("m3d_section_bones"), bone_rows, theme));
        }
    }

    // Morph Targets / Blendshapes (`0.0..=1.0` sliders when present)
    let mut morph_rows: Vec<Element<'a, Message>> = Vec::new();
    for (p_idx, prim) in sc.primitives.iter().enumerate() {
        for (m_idx, mt) in prim.morph_targets.iter().enumerate() {
            let cur_w = mstate
                .morph_weights
                .get(&p_idx)
                .and_then(|v| v.get(m_idx))
                .copied()
                .unwrap_or(0.0);
            let lbl = if mt.name.trim().is_empty() {
                format!("Morph {}", m_idx + 1)
            } else {
                mt.name.clone()
            };
            morph_rows.push(
                column![
                    row![
                        ui_text(ltr_isolate(&lbl))
                            .size(10.5)
                            .wrapping(text::Wrapping::None)
                            .color(theme.text_primary)
                            .width(Length::Fill),
                        ui_text(ltr_isolate(&format!("{cur_w:.2}")))
                            .size(10)
                            .wrapping(text::Wrapping::None)
                            .color(theme.text_muted),
                    ]
                    .spacing(4),
                    slider(0.0..=1.0, cur_w, move |val| Message::Model3DSetMorphWeight {
                        primitive_index: p_idx,
                        morph_index: m_idx,
                        weight: val,
                    })
                    .step(0.01_f32),
                ]
                .spacing(2)
                .into(),
            );
        }
    }
    if !morph_rows.is_empty() {
        sections.push(section_card(i18n.t("m3d_section_morphs"), morph_rows, theme));
    }

    sections
}

fn view_m3d_materials_sections<'a>(
    entry: &'a TabEntry,
    scene: Option<&'a Scene3D>,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Vec<Element<'a, Message>> {
    let Some(sc) = scene else {
        let placeholder_rows: Vec<Element<'a, Message>> = if let Some(err) = entry.error.as_deref() {
            vec![
                row![
                    icons::icon(icons::ALERT, 13.0, theme.danger),
                    ui_text(i18n.t("m3d_load_failed"))
                        .size(11)
                        .color(theme.danger),
                ]
                .spacing(6)
                .align_y(Vertical::Center)
                .into(),
                ui_text(ltr_isolate(err))
                    .size(10.5)
                    .color(theme.text_muted)
                    .into(),
            ]
        } else if entry.model3d_loading {
            vec![ui_text(i18n.t("m3d_loading"))
                .size(11)
                .color(theme.text_muted)
                .into()]
        } else {
            vec![ui_text(i18n.t("m3d_scene_empty"))
                .size(11)
                .color(theme.text_muted)
                .into()]
        };
        return vec![section_card(
            i18n.t("m3d_tab_materials"),
            placeholder_rows,
            theme,
        )];
    };
    if sc.materials.is_empty() {
        return vec![section_card(
            i18n.t("m3d_tab_materials"),
            vec![ui_text(i18n.t("m3d_no_materials")).size(11).color(theme.text_muted).into()],
            theme,
        )];
    }

    let mut sections = Vec::with_capacity(sc.materials.len());
    for (idx, mat) in sc.materials.iter().enumerate() {
        let title = if mat.name.trim().is_empty() {
            format!("Material {}", idx + 1)
        } else {
            mat.name.clone()
        };
        let bc = mat.base_color_factor;
        let r = (bc[0].clamp(0.0, 1.0) * 255.0).round() as u8;
        let g = (bc[1].clamp(0.0, 1.0) * 255.0).round() as u8;
        let b = (bc[2].clamp(0.0, 1.0) * 255.0).round() as u8;
        let swatch_color = rgb8(r, g, b);
        let hex = format_rgb_hex(r, g, b);

        let mut rows: Vec<Element<'a, Message>> = vec![
            row![
                container(Space::new(Length::Fixed(18.0), Length::Fixed(18.0))).style(
                    move |_t| container::Style {
                        background: Some(Background::Color(swatch_color)),
                        border: Border {
                            color: theme.border,
                            width: 1.0,
                            radius: 4.0.into(),
                        },
                        ..Default::default()
                    },
                ),
                ui_text(ltr_isolate(&hex))
                    .size(11)
                    .wrapping(text::Wrapping::None)
                    .color(theme.text_primary)
                    .width(Length::Fill),
                if mat.double_sided {
                    badge(i18n.t("m3d_double_sided").to_string(), theme.accent, theme)
                } else {
                    badge(format!("{:?}", mat.alpha_mode), theme.text_muted, theme)
                },
            ]
            .spacing(6)
            .align_y(Vertical::Center)
            .into(),
            kv_row(
                i18n.t("m3d_ch_metallic"),
                format!("{:.2}", mat.metallic_factor),
                theme,
            ),
            kv_row(
                i18n.t("m3d_ch_roughness"),
                format!("{:.2}", mat.roughness_factor),
                theme,
            ),
        ];

        for (slot_lbl, tex_idx) in [
            ("Base Color", mat.base_color_texture),
            ("Metal/Rough", mat.metallic_roughness_texture),
            ("Normal", mat.normal_texture),
            ("Emissive", mat.emissive_texture),
            ("Occlusion", mat.occlusion_texture),
        ] {
            if let Some(ti) = tex_idx {
                if let Some(tex) = sc.textures.get(ti) {
                    rows.push(kv_row(
                        slot_lbl,
                        format!("{} x {}", tex.width, tex.height),
                        theme,
                    ));
                }
            }
        }
        sections.push(section_card_owned(title, rows, theme));
    }
    sections
}

fn view_m3d_info_sections<'a>(
    entry: &'a TabEntry,
    mstate: &'a Model3DTabState,
    scene: Option<&'a Scene3D>,
    audit: Option<&'a viewer_core::MeshHealthAudit>,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Vec<Element<'a, Message>> {
    let mut rows: Vec<Element<'a, Message>> = vec![
        kv_row(
            i18n.t("dc_label_format"),
            ltr_isolate(mstate.format.display_name()),
            theme,
        ),
        kv_row("MIME", ltr_isolate(mstate.format.mime()), theme),
    ];
    if let Ok(meta) = std::fs::metadata(&entry.meta.path) {
        rows.push(kv_row(
            i18n.t("label_file_size"),
            ltr_isolate(&format_file_size(meta.len())),
            theme,
        ));
    }
    if let Some(sc) = scene {
        let st = &sc.stats;
        let dx = sc.bounds.max[0] - sc.bounds.min[0];
        let dy = sc.bounds.max[1] - sc.bounds.min[1];
        let dz = sc.bounds.max[2] - sc.bounds.min[2];
        rows.push(kv_row(i18n.t("m3d_label_vertices"), format!("{}", st.vertices), theme));
        rows.push(kv_row(i18n.t("m3d_label_triangles"), format!("{}", st.triangles), theme));
        if st.points > 0 {
            rows.push(kv_row(i18n.t("m3d_label_points"), format!("{}", st.points), theme));
        }
        rows.push(kv_row(i18n.t("m3d_section_meshes"), format!("{}", st.meshes), theme));
        rows.push(kv_row(i18n.t("m3d_tab_materials"), format!("{}", st.materials), theme));
        rows.push(kv_row(i18n.t("m3d_label_textures"), format!("{}", st.textures), theme));
        rows.push(kv_row(i18n.t("m3d_section_bones"), format!("{}", st.bones), theme));
        rows.push(kv_row(i18n.t("m3d_label_animations"), format!("{}", st.animations), theme));
        rows.push(kv_row(
            i18n.t("m3d_label_bounds"),
            format!("{dx:.2} x {dy:.2} x {dz:.2}"),
            theme,
        ));
    }

    let mut audit_rows: Vec<Element<'a, Message>> = Vec::new();
    if let Some(a) = audit {
        let wt_lbl = if a.is_watertight {
            i18n.t("m3d_audit_yes")
        } else {
            i18n.t("m3d_audit_no")
        };
        let wt_tint = if a.is_watertight {
            rgb8(34, 197, 94)
        } else {
            rgb8(245, 158, 11)
        };
        audit_rows.push(
            row![
                ui_text(i18n.t("m3d_audit_watertight"))
                    .size(11)
                    .color(theme.text_muted)
                    .width(Length::FillPortion(2)),
                badge(wt_lbl.to_string(), wt_tint, theme),
            ]
            .spacing(6)
            .align_y(Vertical::Center)
            .into(),
        );
        audit_rows.push(kv_row(
            i18n.t("m3d_audit_open_edges"),
            ltr_isolate(&format!("{}", a.open_boundary_edges)),
            theme,
        ));
        audit_rows.push(kv_row(
            i18n.t("m3d_audit_non_manifold"),
            ltr_isolate(&format!("{}", a.non_manifold_edges)),
            theme,
        ));
        audit_rows.push(kv_row(
            i18n.t("m3d_audit_degenerate"),
            ltr_isolate(&format!("{}", a.degenerate_triangles)),
            theme,
        ));
        audit_rows.push(kv_row(
            i18n.t("m3d_audit_area"),
            ltr_isolate(&format!("{:.4}", a.surface_area)),
            theme,
        ));
        if let Some(vol) = a.signed_volume {
            audit_rows.push(kv_row(
                i18n.t("m3d_audit_volume"),
                ltr_isolate(&format!("{vol:.4}")),
                theme,
            ));
        }
    } else if scene.is_some() {
        audit_rows.push(
            ui_text(i18n.t("m3d_audit_computing"))
                .size(11)
                .color(theme.text_muted)
                .into(),
        );
    }

    let mut out = vec![section_card(i18n.t("m3d_tab_info"), rows, theme)];
    if !audit_rows.is_empty() {
        out.push(section_card(i18n.t("m3d_section_audit"), audit_rows, theme));
    }
    out.push(view_sha256_section(entry, theme, i18n));
    out
}

fn section_card_owned<'a>(
    title: String,
    mut children: Vec<Element<'a, Message>>,
    theme: ViewerTheme,
) -> Element<'a, Message> {
    let mut items: Vec<Element<'a, Message>> = Vec::with_capacity(children.len() + 1);
    items.push(
        ui_text(ltr_isolate(&title))
            .size(11)
            .wrapping(text::Wrapping::None)
            .color(theme.accent)
            .into(),
    );
    items.append(&mut children);

    container(column(items).spacing(6).padding(10))
        .width(Length::Fill)
        .style(move |_t| container::Style {
            background: Some(Background::Color(theme.tab_inactive_bg)),
            border: Border {
                color: theme.border,
                width: 1.0,
                radius: 8.0.into(),
            },
            ..Default::default()
        })
        .into()
}

/// 3-tab Data, Spreadsheet, Database & Code Right Drawer (`Outline` | `Search` | `Info`,
/// 320px, mirrored left in Arabic RTL).
#[allow(clippy::too_many_arguments)]
pub fn view_data_code_drawer<'a>(
    entry: &'a TabEntry,
    dstate: &'a DataCodeTabState,
    loaded: Option<&'a DataCodeLoadResult>,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let header_icon = data_code_icon_bytes(dstate.format);
    let header = row![
        icons::icon(header_icon, 14.0, theme.accent),
        ui_text(i18n.t("inspector_title"))
            .size(13)
            .wrapping(text::Wrapping::None)
            .color(theme.text_primary)
            .width(Length::Fill),
        button(icons::icon(icons::CLOSE, 13.0, theme.text_muted))
            .padding(4)
            .style(move |_t, status| theme.icon_button_style(false, false, status))
            .on_press(Message::ToggleInspector),
    ]
    .spacing(8)
    .align_y(Vertical::Center)
    .padding([8, 12]);

    let tab_bar = row![
        drawer_tab_btn(
            i18n.t("dc_tab_outline"),
            dstate.drawer_tab == DataCodeDrawerTab::Outline,
            theme,
            Message::DataCodeSelectDrawerTab(DataCodeDrawerTab::Outline),
        ),
        drawer_tab_btn(
            i18n.t("dc_tab_search"),
            dstate.drawer_tab == DataCodeDrawerTab::Search,
            theme,
            Message::DataCodeSelectDrawerTab(DataCodeDrawerTab::Search),
        ),
        drawer_tab_btn(
            i18n.t("dc_tab_info"),
            dstate.drawer_tab == DataCodeDrawerTab::Info,
            theme,
            Message::DataCodeSelectDrawerTab(DataCodeDrawerTab::Info),
        ),
    ]
    .spacing(4)
    .padding([0, 10]);

    let sections: Vec<Element<'a, Message>> = match dstate.drawer_tab {
        DataCodeDrawerTab::Outline => view_data_code_outline_sections(dstate, loaded, theme, i18n),
        DataCodeDrawerTab::Search => view_data_code_search_sections(entry, dstate, theme, i18n),
        DataCodeDrawerTab::Info => view_data_code_info_sections(entry, dstate, loaded, theme, i18n),
    };

    let body = scrollable(column(sections).spacing(10).padding(Padding {
        top: 6.0,
        right: 10.0,
        bottom: 14.0,
        left: 10.0,
    }))
    .height(Length::Fill)
    .width(Length::Fill);

    container(
        column![header, tab_bar, body]
            .spacing(4)
            .width(Length::Fill)
            .height(Length::Fill),
    )
    .width(Length::Fixed(INSPECTOR_WIDTH))
    .height(Length::Fill)
    .style(move |_t| theme.panel_style())
    .into()
}

fn view_data_code_outline_sections<'a>(
    dstate: &'a DataCodeTabState,
    loaded: Option<&'a DataCodeLoadResult>,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Vec<Element<'a, Message>> {
    let mut rows: Vec<Element<'a, Message>> = Vec::new();
    let Some(data) = loaded else {
        rows.push(
            ui_text(i18n.t("dc_loading"))
                .size(11)
                .color(theme.text_muted)
                .into(),
        );
        return vec![section_card(i18n.t("dc_tab_outline"), rows, theme)];
    };

    if data.outline.is_empty() {
        rows.push(
            ui_text(i18n.t("dc_no_outline"))
                .size(11)
                .color(theme.text_muted)
                .into(),
        );
    } else {
        for item in data.outline.iter().take(400) {
            let indent = (item.level.min(6) as f32) * 10.0;
            let is_active = item
                .sheet_or_table
                .as_deref()
                .is_some_and(|s| dstate.selected_sheet_or_table.as_deref() == Some(s));
            let suffix = if let Some(li) = item.line_index {
                format!("L{}", li + 1)
            } else {
                String::new()
            };
            let msg = Message::DataCodeOutlineJump {
                line_index: item.line_index,
                sheet_or_table: item.sheet_or_table.clone(),
                tree_path: item.tree_path.clone(),
            };
            let mut line_parts: Vec<Element<'a, Message>> = vec![
                Space::with_width(Length::Fixed(indent)).into(),
                container(
                    ui_text(ltr_isolate(&item.title))
                        .size(11)
                        .wrapping(text::Wrapping::None)
                        .color(if is_active {
                            theme.accent
                        } else {
                            theme.text_primary
                        }),
                )
                .width(Length::Fill)
                .clip(true)
                .into(),
            ];
            if !suffix.is_empty() {
                line_parts.push(
                    ui_text(ltr_isolate(&suffix))
                        .size(10)
                        .wrapping(text::Wrapping::None)
                        .color(theme.text_muted)
                        .into(),
                );
            }
            rows.push(
                button(row(line_parts).spacing(4).align_y(Vertical::Center))
                    .width(Length::Fill)
                    .padding([4, 6])
                    .style(move |_t, status| theme.icon_button_style(is_active, false, status))
                    .on_press(msg)
                    .into(),
            );
        }
    }

    vec![section_card(i18n.t("dc_tab_outline"), rows, theme)]
}

fn view_data_code_search_sections<'a>(
    entry: &'a TabEntry,
    dstate: &'a DataCodeTabState,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Vec<Element<'a, Message>> {
    let mut rows: Vec<Element<'a, Message>> = Vec::new();
    rows.push(
        text_input(i18n.t("dc_search_placeholder"), &dstate.search_query)
            .id(data_code_search_input_id())
            .on_input(Message::DataCodeSearchQueryChanged)
            .on_submit(Message::DataCodeSearchSubmit)
            .padding([5, 8])
            .size(11)
            .style(move |_t, status| theme.text_input_style(status))
            .into(),
    );

    let hit_count_label = if dstate.search_hits.is_empty() {
        ltr_isolate("0 / 0")
    } else {
        ltr_isolate(&format!(
            "{} / {}",
            dstate.active_hit + 1,
            dstate.search_hits.len()
        ))
    };

    rows.push(
        row![
            small_pill_owned(
                "Aa".to_string(),
                dstate.case_sensitive,
                theme,
                Message::DataCodeToggleCaseSensitive,
            ),
            button(icons::icon(icons::STEP_PREV, 12.0, theme.text_primary))
                .padding([3, 6])
                .style(move |_t, status| theme.icon_button_style(false, false, status))
                .on_press(Message::DataCodeSearchPrevHit),
            button(icons::icon(icons::STEP_NEXT, 12.0, theme.text_primary))
                .padding([3, 6])
                .style(move |_t, status| theme.icon_button_style(false, false, status))
                .on_press(Message::DataCodeSearchNextHit),
            ui_text(hit_count_label)
                .size(10)
                .wrapping(text::Wrapping::None)
                .color(theme.text_muted)
                .width(Length::Fill),
            if entry.data_code_searching {
                small_pill_owned(
                    i18n.t("sha256_cancel").to_string(),
                    false,
                    theme,
                    Message::DataCodeSearchCancel,
                )
            } else {
                small_pill_owned(
                    i18n.t("dc_find_btn").to_string(),
                    false,
                    theme,
                    Message::DataCodeSearchSubmit,
                )
            },
        ]
        .spacing(4)
        .align_y(Vertical::Center)
        .into(),
    );

    if entry.data_code_searching {
        rows.push(
            ui_text(i18n.t("dc_searching"))
                .size(11)
                .color(theme.text_muted)
                .into(),
        );
    } else if !dstate.search_query.trim().is_empty() && dstate.search_hits.is_empty() {
        rows.push(
            ui_text(i18n.t("doc_no_hits"))
                .size(11)
                .color(theme.text_muted)
                .into(),
        );
    } else {
        for (idx, hit) in dstate.search_hits.iter().enumerate().take(200) {
            let is_active = dstate.active_hit == idx;
            let loc = if let (Some(r), Some(c)) = (hit.row_index, hit.col_index) {
                format!("R{}, C{}", r + 1, c + 1)
            } else if let Some(l) = hit.line_index {
                format!("Line {}", l + 1)
            } else {
                format!("#{}", idx + 1)
            };
            rows.push(
                button(
                    column![
                        ui_text(ltr_isolate(&loc))
                            .size(10)
                            .wrapping(text::Wrapping::None)
                            .color(if is_active {
                                theme.accent
                            } else {
                                theme.text_muted
                            }),
                        ui_text(ltr_isolate(&hit.snippet))
                            .size(11)
                            .wrapping(text::Wrapping::None)
                            .color(theme.text_primary),
                    ]
                    .spacing(1)
                    .width(Length::Fill),
                )
                .width(Length::Fill)
                .padding([4, 6])
                .style(move |_t, status| theme.icon_button_style(is_active, false, status))
                .on_press(Message::DataCodeSearchJumpHit(idx))
                .into(),
            );
        }
    }

    vec![section_card(i18n.t("dc_section_search"), rows, theme)]
}

fn view_data_code_info_sections<'a>(
    entry: &'a TabEntry,
    dstate: &'a DataCodeTabState,
    loaded: Option<&'a DataCodeLoadResult>,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Vec<Element<'a, Message>> {
    let mut rows: Vec<Element<'a, Message>> = Vec::new();
    rows.push(kv_row(
        i18n.t("dc_label_format"),
        ltr_isolate(dstate.format.display_name()),
        theme,
    ));
    rows.push(kv_row(
        "MIME",
        ltr_isolate(dstate.format.mime()),
        theme,
    ));

    if let Some(data) = loaded {
        let m = &data.metadata;
        rows.push(kv_row(
            i18n.t("dc_encoding"),
            ltr_isolate(&m.encoding),
            theme,
        ));
        rows.push(kv_row(
            i18n.t("dc_line_endings"),
            ltr_isolate(m.line_ending.label()),
            theme,
        ));
        rows.push(kv_row(
            i18n.t("label_file_size"),
            ltr_isolate(&format_file_size(m.total_file_bytes)),
            theme,
        ));
        if let Some(sc) = m.sheet_count {
            rows.push(kv_row(
                i18n.t("dc_tables"),
                ltr_isolate(&format!("{sc}")),
                theme,
            ));
        }
        if let Some(rc) = m.row_count {
            rows.push(kv_row(
                i18n.t("dc_label_rows"),
                ltr_isolate(&format!("{rc}")),
                theme,
            ));
        }
        if let Some(cc) = m.col_count {
            rows.push(kv_row(
                i18n.t("dc_label_cols"),
                ltr_isolate(&format!("{cc}")),
                theme,
            ));
        }
        if m.line_count > 0 && !dstate.format.is_spreadsheet() {
            rows.push(kv_row(
                i18n.t("dc_label_lines"),
                ltr_isolate(&format!("{}", m.line_count)),
                theme,
            ));
            rows.push(kv_row(
                i18n.t("dc_label_words"),
                ltr_isolate(&format!("{}", m.word_count)),
                theme,
            ));
            rows.push(kv_row(
                i18n.t("dc_label_chars"),
                ltr_isolate(&format!("{}", m.char_count)),
                theme,
            ));
        }
        if m.is_truncated {
            rows.push(badge(
                i18n.t("dc_truncated_badge").to_string(),
                rgb8(245, 158, 11),
                theme,
            ));
        }
    }

    vec![
        section_card(i18n.t("dc_section_info"), rows, theme),
        view_sha256_section(entry, theme, i18n),
    ]
}

/// 3-tab Archive & Disk Image Right Drawer (`Summary` | `Entry` | `Info`, 320px, mirrored in RTL).
#[allow(clippy::too_many_arguments)]
pub fn view_archive_drawer<'a>(
    _entry: &'a TabEntry,
    astate: &'a ArchiveTabState,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let header = row![
        icons::icon(icons::ARCHIVE, 14.0, theme.accent),
        ui_text(i18n.t("inspector_title"))
            .size(13)
            .wrapping(text::Wrapping::None)
            .color(theme.text_primary)
            .width(Length::Fill),
        button(icons::icon(icons::CLOSE, 13.0, theme.text_muted))
            .padding(4)
            .style(move |_t, status| theme.icon_button_style(false, false, status))
            .on_press(Message::ToggleInspector),
    ]
    .spacing(8)
    .align_y(Vertical::Center)
    .padding([8, 12]);

    let tab_bar = row![
        drawer_tab_btn(
            i18n.t("arc_tab_summary"),
            astate.drawer_tab == ArchiveDrawerTab::Summary,
            theme,
            Message::ArchiveSelectDrawerTab(ArchiveDrawerTab::Summary),
        ),
        drawer_tab_btn(
            i18n.t("arc_tab_entry"),
            astate.drawer_tab == ArchiveDrawerTab::Entry,
            theme,
            Message::ArchiveSelectDrawerTab(ArchiveDrawerTab::Entry),
        ),
        drawer_tab_btn(
            i18n.t("arc_tab_info"),
            astate.drawer_tab == ArchiveDrawerTab::Info,
            theme,
            Message::ArchiveSelectDrawerTab(ArchiveDrawerTab::Info),
        ),
    ]
    .spacing(4)
    .padding([0, 10]);

    let sections: Vec<Element<'a, Message>> = match astate.drawer_tab {
        ArchiveDrawerTab::Summary => view_archive_summary_sections(astate, theme, i18n),
        ArchiveDrawerTab::Entry => view_archive_entry_sections(astate, theme, i18n),
        ArchiveDrawerTab::Info => view_archive_info_sections(astate, theme, i18n),
    };

    let body = scrollable(column(sections).spacing(10).padding(Padding {
        top: 6.0,
        right: 10.0,
        bottom: 14.0,
        left: 10.0,
    }))
    .height(Length::Fill)
    .width(Length::Fill);

    container(
        column![header, tab_bar, body]
            .spacing(4)
            .width(Length::Fill)
            .height(Length::Fill),
    )
    .width(Length::Fixed(INSPECTOR_WIDTH))
    .height(Length::Fill)
    .style(move |_t| theme.panel_style())
    .into()
}

fn view_archive_summary_sections<'a>(
    astate: &'a ArchiveTabState,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Vec<Element<'a, Message>> {
    // Sole Archive search input (focused by GlobalFindTarget::ArchiveSearch / Ctrl+F)
    let mut search_rows: Vec<Element<'a, Message>> = vec![text_input(
        i18n.t("arc_search_placeholder"),
        &astate.search_query,
    )
    .id(archive_search_input_id())
    .on_input(Message::ArchiveSearchQueryChanged)
    .padding([5, 8])
    .size(11)
    .style(move |_t, status| theme.text_input_style(status))
    .into()];

    if !astate.search_query.trim().is_empty() {
        let match_lbl = fmt_loc(
            i18n.t("arc_match_count"),
            &[("count", astate.visible_ids.len().to_string())],
        );
        search_rows.push(
            row![
                ui_text(ltr_isolate(&match_lbl))
                    .size(10)
                    .wrapping(text::Wrapping::None)
                    .color(theme.text_muted)
                    .width(Length::Fill),
                button(ui_text(i18n.t("arc_cancel")).size(10))
                    .padding([2, 6])
                    .style(move |_t, status| theme.icon_button_style(false, false, status))
                    .on_press(Message::ArchiveClearSearch),
            ]
            .spacing(4)
            .align_y(Vertical::Center)
            .into(),
        );
    }

    let mut sections: Vec<Element<'a, Message>> =
        vec![section_card(i18n.t("arc_filter_label"), search_rows, theme)];

    let unknown = i18n.t("arc_unknown");
    let Some(index) = astate.index.as_ref() else {
        sections.push(section_card(
            i18n.t("arc_tab_summary"),
            vec![ui_text(unknown).size(11).color(theme.text_muted).into()],
            theme,
        ));
        return sections;
    };

    let stats = index.stats();
    let mut stat_rows: Vec<Element<'a, Message>> = vec![
        kv_row(
            i18n.t("arc_files"),
            ltr_isolate(&stats.file_count.to_string()),
            theme,
        ),
        kv_row(
            i18n.t("arc_folders"),
            ltr_isolate(&stats.folder_count.to_string()),
            theme,
        ),
        kv_row(
            i18n.t("arc_total_size"),
            ltr_isolate(
                &stats
                    .total_logical_bytes
                    .map(format_file_size)
                    .unwrap_or_else(|| unknown.to_string()),
            ),
            theme,
        ),
        kv_row(
            i18n.t("arc_packed_size"),
            ltr_isolate(
                &stats
                    .total_packed_bytes
                    .map(format_file_size)
                    .unwrap_or_else(|| unknown.to_string()),
            ),
            theme,
        ),
    ];

    if let Some(ratio) = stats.savings_ratio() {
        let fill_frac = ratio.clamp(0.0, 1.0);
        let pct_label = format!("{}%", (ratio * 100.0).round() as i64);
        stat_rows.push(kv_row(i18n.t("arc_savings"), ltr_isolate(&pct_label), theme));
        let bar_fill_pct = (fill_frac * 100.0).round() as u16;
        let bar_rest_pct = 100u16.saturating_sub(bar_fill_pct);
        let bar_track = if bar_fill_pct == 0 {
            row![Space::with_width(Length::Fill)].into()
        } else if bar_rest_pct == 0 {
            row![container(Space::with_height(Length::Fixed(6.0)))
                .width(Length::Fill)
                .style(move |_t| container::Style {
                    background: Some(Background::Color(theme.accent)),
                    border: Border {
                        radius: 3.0.into(),
                        ..Default::default()
                    },
                    ..Default::default()
                })]
            .into()
        } else {
            Element::from(row![
                container(Space::with_height(Length::Fixed(6.0)))
                    .width(Length::FillPortion(bar_fill_pct))
                    .style(move |_t| container::Style {
                        background: Some(Background::Color(theme.accent)),
                        border: Border {
                            radius: 3.0.into(),
                            ..Default::default()
                        },
                        ..Default::default()
                    }),
                Space::with_width(Length::FillPortion(bar_rest_pct)),
            ])
        };
        stat_rows.push(
            container(bar_track)
                .width(Length::Fill)
                .height(Length::Fixed(6.0))
                .style(move |_t| container::Style {
                    background: Some(Background::Color(theme.surface_bg)),
                    border: Border {
                        color: theme.border,
                        width: 1.0,
                        radius: 3.0.into(),
                    },
                    ..Default::default()
                })
                .into(),
        );
    }

    if stats.is_solid {
        stat_rows.push(
            ui_text(i18n.t("arc_solid_note"))
                .size(10)
                .color(theme.text_muted)
                .into(),
        );
    }

    if stats.encrypted_count > 0 {
        let enc_lbl = fmt_loc(
            i18n.t("arc_encrypted_count"),
            &[("count", stats.encrypted_count.to_string())],
        );
        stat_rows.push(
            row![
                icons::icon(icons::LOCK, 12.0, theme.accent),
                ui_text(ltr_isolate(&enc_lbl))
                    .size(11)
                    .color(theme.text_primary),
            ]
            .spacing(6)
            .align_y(Vertical::Center)
            .into(),
        );
    }

    sections.push(section_card(i18n.t("arc_tab_summary"), stat_rows, theme));

    let b = &stats.breakdown;
    let cats = [
        (i18n.t("arc_cat_images"), b.images),
        (i18n.t("arc_cat_video"), b.video),
        (i18n.t("arc_cat_audio"), b.audio),
        (i18n.t("arc_cat_docs"), b.documents),
        (i18n.t("arc_cat_data_code"), b.data_code),
        (i18n.t("arc_cat_model3d"), b.model3d),
        (i18n.t("arc_cat_archive"), b.archives),
        (i18n.t("arc_cat_other"), b.other),
    ];
    let mut bd_rows: Vec<Element<'a, Message>> = Vec::new();
    for (lbl, cnt) in cats {
        if cnt > 0 {
            bd_rows.push(kv_row(lbl, ltr_isolate(&cnt.to_string()), theme));
        }
    }
    if !bd_rows.is_empty() {
        sections.push(section_card(i18n.t("arc_breakdown"), bd_rows, theme));
    }

    sections
}

fn view_archive_entry_sections<'a>(
    astate: &'a ArchiveTabState,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Vec<Element<'a, Message>> {
    let Some(item) = astate.active_entry() else {
        return vec![section_card(
            i18n.t("arc_tab_entry"),
            vec![ui_text(i18n.t("arc_entry_empty"))
                .size(11)
                .color(theme.text_muted)
                .into()],
            theme,
        )];
    };

    let unknown = i18n.t("arc_unknown");
    let kind_lbl = if item.is_link {
        i18n.t("arc_entry_link")
    } else if item.is_dir {
        i18n.t("arc_entry_folder")
    } else {
        i18n.t("arc_entry_file")
    };

    let mut rows: Vec<Element<'a, Message>> = vec![
        kv_row(i18n.t("arc_entry_path"), ltr_isolate(&item.path), theme),
        kv_row(i18n.t("arc_entry_type"), kind_lbl.to_string(), theme),
        kv_row(
            i18n.t("arc_col_size"),
            ltr_isolate(
                &item
                    .uncompressed_size
                    .map(format_file_size)
                    .unwrap_or_else(|| unknown.to_string()),
            ),
            theme,
        ),
        kv_row(
            i18n.t("arc_col_packed"),
            ltr_isolate(&if item.is_solid_shared {
                unknown.to_string()
            } else {
                item.packed_size
                    .map(format_file_size)
                    .unwrap_or_else(|| unknown.to_string())
            }),
            theme,
        ),
    ];

    if item.is_solid_shared {
        rows.push(
            ui_text(i18n.t("arc_solid_note"))
                .size(10)
                .color(theme.text_muted)
                .into(),
        );
    } else if let (Some(sz), Some(pk)) = (item.uncompressed_size, item.packed_size) {
        if let Some(ratio_str) = format_ratio_pct(sz, pk) {
            rows.push(kv_row(i18n.t("arc_savings"), ltr_isolate(&ratio_str), theme));
        }
    }

    rows.push(kv_row(
        i18n.t("arc_entry_method"),
        ltr_isolate(item.method.as_deref().unwrap_or(unknown)),
        theme,
    ));
    rows.push(kv_row(
        i18n.t("arc_entry_crc32"),
        ltr_isolate(
            &item
                .crc32
                .map(format_crc32)
                .unwrap_or_else(|| unknown.to_string()),
        ),
        theme,
    ));
    rows.push(kv_row(
        i18n.t("arc_entry_modified"),
        ltr_isolate(item.modified.as_deref().unwrap_or(unknown)),
        theme,
    ));
    rows.push(kv_row(
        i18n.t("arc_encrypted"),
        if item.encrypted {
            i18n.t("arc_yes").to_string()
        } else {
            i18n.t("arc_no").to_string()
        },
        theme,
    ));

    if item.is_unsafe_path {
        rows.push(
            ui_text(i18n.t("arc_unsafe_path"))
                .size(10)
                .color(theme.danger)
                .into(),
        );
    }

    let can_peek = !item.is_dir && !item.is_link && !item.is_unsafe_path;
    let can_extract = !item.is_dir && !item.is_unsafe_path && !astate.is_extracting;

    let peek_btn = button(
        row![
            icons::icon(
                icons::PEEK,
                12.0,
                if can_peek {
                    rgb8(255, 255, 255)
                } else {
                    with_alpha(theme.text_muted, 0.5)
                },
            ),
            ui_text(i18n.t("arc_peek_in_tab"))
                .size(11)
                .wrapping(text::Wrapping::None),
        ]
        .spacing(5)
        .align_y(Vertical::Center),
    )
    .width(Length::FillPortion(1))
    .padding([6, 8])
    .style(move |_t, status| theme.primary_button_style(status));
    let peek_btn = if can_peek {
        peek_btn.on_press(Message::ArchivePeekEntry(item.id))
    } else {
        peek_btn
    };

    let extract_btn = button(
        row![
            icons::icon(
                icons::EXTRACT,
                12.0,
                if can_extract {
                    theme.text_primary
                } else {
                    with_alpha(theme.text_muted, 0.5)
                },
            ),
            ui_text(i18n.t("arc_extract_file"))
                .size(11)
                .wrapping(text::Wrapping::None),
        ]
        .spacing(5)
        .align_y(Vertical::Center),
    )
    .width(Length::FillPortion(1))
    .padding([6, 8])
    .style(move |_t, status| theme.secondary_button_style(status));
    let extract_btn = if can_extract {
        extract_btn.on_press(Message::ArchiveExtractEntry(item.id))
    } else {
        extract_btn
    };

    rows.push(
        row![peek_btn, extract_btn]
            .spacing(6)
            .width(Length::Fill)
            .into(),
    );

    vec![section_card(i18n.t("arc_tab_entry"), rows, theme)]
}

fn view_archive_info_sections<'a>(
    astate: &'a ArchiveTabState,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Vec<Element<'a, Message>> {
    let unknown = i18n.t("arc_unknown");
    let engine_lbl = match astate.engine {
        ArchiveEngine::Native => i18n.t("arc_engine_native"),
        ArchiveEngine::SevenZip => i18n.t("arc_engine_sevenz"),
    };
    let rows: Vec<Element<'a, Message>> = vec![
        kv_row(
            i18n.t("arc_format"),
            ltr_isolate(astate.format.display_name()),
            theme,
        ),
        kv_row("MIME", ltr_isolate(astate.format.mime()), theme),
        kv_row(i18n.t("arc_engine"), engine_lbl.to_string(), theme),
        kv_row(
            i18n.t("arc_source_size"),
            ltr_isolate(
                &astate
                    .source_size
                    .map(format_file_size)
                    .unwrap_or_else(|| unknown.to_string()),
            ),
            theme,
        ),
    ];

    let mut sha_rows: Vec<Element<'a, Message>> = Vec::new();
    if astate.is_hashing {
        sha_rows.push(
            row![
                ui_text(i18n.t("sha256_computing"))
                    .size(11)
                    .color(theme.text_muted)
                    .width(Length::Fill),
                button(ui_text(i18n.t("sha256_cancel")).size(11))
                    .padding([4, 8])
                    .style(move |_t, status| theme.icon_button_style(false, true, status))
                    .on_press(Message::ArchiveCancelSha256),
            ]
            .spacing(6)
            .align_y(Vertical::Center)
            .into(),
        );
    } else if let Some(hash) = astate.sha256.as_deref() {
        let half1 = &hash[..hash.len().min(32)];
        let half2 = if hash.len() > 32 { &hash[32..] } else { "" };
        sha_rows.push(
            container(
                column![
                    ui_text(ltr_isolate(half1))
                        .size(10)
                        .color(theme.text_primary),
                    ui_text(ltr_isolate(half2))
                        .size(10)
                        .color(theme.text_primary),
                ]
                .spacing(1),
            )
            .width(Length::Fill)
            .padding([5, 7])
            .style(move |_t| container::Style {
                background: Some(Background::Color(theme.surface_bg)),
                border: Border {
                    color: theme.border,
                    width: 1.0,
                    radius: 5.0.into(),
                },
                ..Default::default()
            })
            .into(),
        );
        sha_rows.push(
            button(
                row![
                    icons::icon(icons::COPY, 12.0, theme.text_primary),
                    ui_text(i18n.t("sha256_copy")).size(11),
                ]
                .spacing(6)
                .align_y(Vertical::Center),
            )
            .width(Length::Fill)
            .padding([5, 8])
            .style(move |_t, status| theme.secondary_button_style(status))
            .on_press(Message::CopyText(hash.to_string()))
            .into(),
        );
    } else {
        sha_rows.push(
            button(ui_text(i18n.t("sha256_compute")).size(11))
                .width(Length::Fill)
                .padding([6, 10])
                .style(move |_t, status| theme.secondary_button_style(status))
                .on_press(Message::ArchiveStartSha256)
                .into(),
        );
    }

    vec![
        section_card(i18n.t("arc_tab_info"), rows, theme),
        section_card(i18n.t("arc_sha256_title"), sha_rows, theme),
    ]
}

fn section_card<'a>(
    title: &'a str,
    mut children: Vec<Element<'a, Message>>,
    theme: ViewerTheme,
) -> Element<'a, Message> {
    let mut items: Vec<Element<'a, Message>> = Vec::with_capacity(children.len() + 1);
    items.push(ui_text(title).size(11).color(theme.accent).into());
    items.append(&mut children);

    container(column(items).spacing(6).padding(10))
        .width(Length::Fill)
        .style(move |_t| container::Style {
            background: Some(Background::Color(theme.tab_inactive_bg)),
            border: Border {
                color: theme.border,
                width: 1.0,
                radius: 8.0.into(),
            },
            ..Default::default()
        })
        .into()
}

fn kv_row<'a>(label: &'a str, value: String, theme: ViewerTheme) -> Element<'a, Message> {
    row![
        ui_text(label)
            .size(11)
            .color(theme.text_muted)
            .width(Length::FillPortion(2)),
        ui_text(value)
            .size(11)
            .color(theme.text_primary)
            .width(Length::FillPortion(3)),
    ]
    .spacing(6)
    .align_y(Vertical::Center)
    .into()
}

fn badge<'a>(label: String, tint: Color, theme: ViewerTheme) -> Element<'a, Message> {
    container(ui_text(label).size(10).color(tint))
        .padding([2, 6])
        .style(move |_t| container::Style {
            background: Some(Background::Color(with_alpha(tint, 0.14))),
            border: Border {
                color: with_alpha(theme.border, 0.8),
                width: 1.0,
                radius: 4.0.into(),
            },
            ..Default::default()
        })
        .into()
}

/// Custom 256-bin RGB + Luma vector histogram canvas program.
struct HistogramPlot {
    histogram: Histogram,
    theme: ViewerTheme,
}

impl canvas::Program<Message> for HistogramPlot {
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

        // Compute log-scaled peak across all channels for crisp visibility
        let peak = self
            .histogram
            .r
            .iter()
            .chain(self.histogram.g.iter())
            .chain(self.histogram.b.iter())
            .chain(self.histogram.luma.iter())
            .copied()
            .max()
            .unwrap_or(1)
            .max(1);
        let log_peak = ((peak as f32) + 1.0).ln().max(1.0);

        let channels: [(&[u32], Color); 4] = [
            (&self.histogram.luma, with_alpha(self.theme.text_muted, 0.55)),
            (&self.histogram.r, with_alpha(rgb8(239, 68, 68), 0.78)),
            (&self.histogram.g, with_alpha(rgb8(34, 197, 94), 0.78)),
            (&self.histogram.b, with_alpha(rgb8(59, 130, 246), 0.78)),
        ];

        for (bins, color) in channels {
            if bins.len() < 2 {
                continue;
            }
            let path = Path::new(|builder| {
                for (i, &val) in bins.iter().enumerate() {
                    let x = (i as f32 / (bins.len() - 1) as f32) * width;
                    let norm = ((val as f32) + 1.0).ln() / log_peak;
                    let y = height - (norm.clamp(0.0, 1.0) * (height - 4.0)) - 2.0;
                    if i == 0 {
                        builder.move_to(Point::new(x, y));
                    } else {
                        builder.line_to(Point::new(x, y));
                    }
                }
            });
            frame.stroke(
                &path,
                Stroke::default().with_color(color).with_width(1.25),
            );
        }

        vec![frame.into_geometry()]
    }
}

/// 3-tab Font Studio Right Drawer (`Glyph` | `Axes & Tables` | `Info`, 320px, mirrored in RTL).
pub fn view_font_drawer<'a>(
    entry: &'a TabEntry,
    fstate: &'a FontTabState,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let header_icon = match fstate.drawer_tab {
        FontDrawerTab::Glyph => icons::GLYPH_GRID,
        FontDrawerTab::AxesTables => icons::SLIDERS,
        FontDrawerTab::Info => icons::FONT,
    };
    let header = row![
        icons::icon(header_icon, 14.0, theme.accent),
        ui_text(i18n.t("inspector_title"))
            .size(13)
            .color(theme.text_primary)
            .width(Length::Fill),
        button(icons::icon(icons::CLOSE, 13.0, theme.text_muted))
            .padding(4)
            .style(move |_t, status| theme.icon_button_style(false, false, status))
            .on_press(Message::ToggleInspector),
    ]
    .spacing(8)
    .align_y(Vertical::Center)
    .padding([8, 12]);

    let tab_bar = row![
        drawer_tab_btn(
            i18n.t("font_tab_glyph"),
            fstate.drawer_tab == FontDrawerTab::Glyph,
            theme,
            Message::FontSelectDrawerTab(FontDrawerTab::Glyph),
        ),
        drawer_tab_btn(
            i18n.t("font_tab_axes_tables"),
            fstate.drawer_tab == FontDrawerTab::AxesTables,
            theme,
            Message::FontSelectDrawerTab(FontDrawerTab::AxesTables),
        ),
        drawer_tab_btn(
            i18n.t("font_tab_info"),
            fstate.drawer_tab == FontDrawerTab::Info,
            theme,
            Message::FontSelectDrawerTab(FontDrawerTab::Info),
        ),
    ]
    .spacing(4)
    .padding([0, 10]);

    let sections: Vec<Element<'a, Message>> = match fstate.drawer_tab {
        FontDrawerTab::Glyph => view_font_glyph_sections(fstate, theme, i18n),
        FontDrawerTab::AxesTables => view_font_axes_tables_sections(fstate, theme, i18n),
        FontDrawerTab::Info => view_font_info_sections(entry, fstate, theme, i18n),
    };

    let body = scrollable(column(sections).spacing(10).padding(Padding {
        top: 6.0,
        right: 10.0,
        bottom: 14.0,
        left: 10.0,
    }))
    .height(Length::Fill)
    .width(Length::Fill);

    container(
        column![header, tab_bar, body]
            .spacing(4)
            .width(Length::Fill)
            .height(Length::Fill),
    )
    .width(Length::Fixed(INSPECTOR_WIDTH))
    .height(Length::Fill)
    .style(move |_t| theme.panel_style())
    .into()
}

fn view_font_glyph_sections<'a>(
    fstate: &'a FontTabState,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Vec<Element<'a, Message>> {
    let mut search_rows: Vec<Element<'a, Message>> = vec![text_input(
        i18n.t("font_search_placeholder"),
        &fstate.glyph_search,
    )
    .id(font_glyph_search_input_id())
    .on_input(Message::FontGlyphSearchChanged)
    .padding([5, 8])
    .size(11)
    .style(move |_t, status| theme.text_input_style(status))
    .into()];

    if let Some(doc) = fstate.doc.as_ref() {
        let count_str = i18n
            .t("font_matches_count")
            .replace("{count}", &fstate.filtered_glyph_indices.len().to_string());
        search_rows.push(
            ui_text(count_str)
                .size(10)
                .color(theme.text_muted)
                .into(),
        );

        let mut sections = vec![section_card(i18n.t("font_tab_glyph"), search_rows, theme)];

        let Some(face) = doc.face(fstate.active_face_index) else {
            return sections;
        };
        let mut detail_rows: Vec<Element<'a, Message>> = Vec::new();
        detail_rows.push(view_glyph_preview_canvas(
            doc,
            fstate.active_face_index,
            fstate.selected_glyph_id,
            &fstate.axis_values,
            136.0,
            theme,
        ));

        let entry_opt = face
            .glyph_id_to_entry
            .get(&fstate.selected_glyph_id)
            .and_then(|&idx| face.glyphs.get(idx));

        if let Some(ge) = entry_opt {
            let mut copy_btns: Vec<Element<'a, Message>> = Vec::new();
            if let Some(ch) = ge.codepoint.and_then(char::from_u32) {
                copy_btns.push(
                    button(
                        row![
                            icons::icon(icons::COPY, 11.0, theme.text_primary),
                            ui_text(i18n.t("font_copy_char"))
                                .size(11)
                                .wrapping(text::Wrapping::None),
                        ]
                        .spacing(4)
                        .align_y(Vertical::Center),
                    )
                    .width(Length::FillPortion(1))
                    .padding([5, 6])
                    .style(move |_t, status| theme.secondary_button_style(status))
                    .on_press(Message::CopyText(ch.to_string()))
                    .into(),
                );
            }
            if !ge.unicode_hex.is_empty() {
                copy_btns.push(
                    button(
                        row![
                            icons::icon(icons::COPY, 11.0, theme.text_primary),
                            ui_text(i18n.t("font_copy_codepoint"))
                                .size(11)
                                .wrapping(text::Wrapping::None),
                        ]
                        .spacing(4)
                        .align_y(Vertical::Center),
                    )
                    .width(Length::FillPortion(1))
                    .padding([5, 6])
                    .style(move |_t, status| theme.secondary_button_style(status))
                    .on_press(Message::CopyText(ge.unicode_hex.clone()))
                    .into(),
                );
            }
            if !copy_btns.is_empty() {
                detail_rows.push(row(copy_btns).spacing(6).width(Length::Fill).into());
            }

            let unknown = i18n.t("font_unknown");
            detail_rows.push(kv_row(
                i18n.t("font_glyph_id"),
                ltr_isolate(&format!("#{}", ge.glyph_id)),
                theme,
            ));
            detail_rows.push(kv_row(
                i18n.t("font_codepoint"),
                ltr_isolate(if ge.unicode_hex.is_empty() {
                    unknown
                } else {
                    &ge.unicode_hex
                }),
                theme,
            ));
            detail_rows.push(kv_row(
                i18n.t("font_glyph_name"),
                ltr_isolate(ge.name.as_deref().unwrap_or(unknown)),
                theme,
            ));
        } else {
            detail_rows.push(
                ui_text(i18n.t("font_select_glyph_hint"))
                    .size(11)
                    .color(theme.text_muted)
                    .into(),
            );
        }

        let outline = fstate.selected_outline.clone().or_else(|| {
            extract_glyph_outline(
                doc,
                fstate.active_face_index,
                fstate.selected_glyph_id,
                face.metrics.units_per_em.max(1) as f32,
                &fstate.axis_values,
            )
        });
        if let Some(ol) = outline {
            detail_rows.push(kv_row(
                i18n.t("font_advance"),
                ltr_isolate(&format!("{:.1}", ol.advance_width)),
                theme,
            ));
            detail_rows.push(kv_row(
                i18n.t("font_lsb"),
                ltr_isolate(&format!("{:.1}", ol.lsb)),
                theme,
            ));
            detail_rows.push(kv_row(
                i18n.t("font_rsb"),
                ltr_isolate(&format!("{:.1}", ol.rsb)),
                theme,
            ));
            let bbox_str = match ol.bbox {
                Some([x0, y0, x1, y1]) => {
                    format!("[{x0:.0}, {y0:.0}, {x1:.0}, {y1:.0}]")
                }
                None => i18n.t("font_unknown").to_string(),
            };
            detail_rows.push(kv_row(i18n.t("font_bbox"), ltr_isolate(&bbox_str), theme));
        }

        sections.push(section_card(i18n.t("font_tab_glyph"), detail_rows, theme));
        sections
    } else {
        vec![section_card(i18n.t("font_tab_glyph"), search_rows, theme)]
    }
}

fn view_font_axes_tables_sections<'a>(
    fstate: &'a FontTabState,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Vec<Element<'a, Message>> {
    let Some(doc) = fstate.doc.as_ref() else {
        return Vec::new();
    };
    let Some(face) = doc.face(fstate.active_face_index) else {
        return Vec::new();
    };

    let mut axes_rows: Vec<Element<'a, Message>> = Vec::new();
    if face.axes.is_empty() {
        axes_rows.push(
            ui_text(i18n.t("font_no_axes"))
                .size(11)
                .color(theme.text_muted)
                .into(),
        );
    } else {
        if !face.named_instances.is_empty() {
            axes_rows.push(
                ui_text(i18n.t("font_named_instance"))
                    .size(10)
                    .color(theme.text_muted)
                    .into(),
            );
            for (i, inst) in face.named_instances.iter().enumerate() {
                let is_match = inst.coords.iter().all(|&(tag, target)| {
                    fstate
                        .axis_values
                        .iter()
                        .find(|(t, _)| *t == tag)
                        .is_some_and(|(_, v)| (*v - target).abs() < 0.05)
                });
                axes_rows.push(
                    button(
                        ui_text(ltr_isolate(&inst.name))
                            .size(11)
                            .color(if is_match {
                                theme.accent
                            } else {
                                theme.text_primary
                            }),
                    )
                    .width(Length::Fill)
                    .padding([3, 6])
                    .style(move |_t, status| theme.icon_button_style(is_match, false, status))
                    .on_press(Message::FontSelectNamedInstance(i))
                    .into(),
                );
            }
        }

        for axis in &face.axes {
            let cur = fstate
                .axis_values
                .iter()
                .find(|(t, _)| *t == axis.tag)
                .map(|(_, v)| *v)
                .unwrap_or(axis.default_value)
                .clamp(axis.min_value, axis.max_value);
            let tag = axis.tag;
            let span = (axis.max_value - axis.min_value).max(0.01);
            let step = if span > 20.0 { 1.0_f32 } else { 0.05_f32 };
            let title = if axis.name.is_empty() {
                axis.tag_str.clone()
            } else {
                format!("{} ({})", axis.name, axis.tag_str)
            };
            axes_rows.push(
                column![
                    row![
                        ui_text(ltr_isolate(&title))
                            .size(10)
                            .color(theme.text_muted)
                            .width(Length::Fill),
                        ui_text(ltr_isolate(&format!("{cur:.1}")))
                            .size(10)
                            .color(theme.text_primary),
                    ]
                    .align_y(Vertical::Center),
                    slider(axis.min_value..=axis.max_value, cur, move |v| {
                        Message::FontSetAxisValue(tag, v)
                    })
                    .step(step)
                    .width(Length::Fill),
                ]
                .spacing(2)
                .into(),
            );
        }

        axes_rows.push(
            button(
                row![
                    icons::icon(icons::RESET, 11.0, theme.text_primary),
                    ui_text(i18n.t("font_reset_axes")).size(11),
                ]
                .spacing(5)
                .align_y(Vertical::Center),
            )
            .width(Length::Fill)
            .padding([5, 8])
            .style(move |_t, status| theme.secondary_button_style(status))
            .on_press(Message::FontResetAxes)
            .into(),
        );
    }

    let mut table_rows: Vec<Element<'a, Message>> = Vec::new();
    if face.tables.is_empty() {
        table_rows.push(
            ui_text(i18n.t("font_no_tables"))
                .size(11)
                .color(theme.text_muted)
                .into(),
        );
    } else {
        for tbl in &face.tables {
            table_rows.push(
                row![
                    ui_text(ltr_isolate(&tbl.tag_str()))
                        .size(11)
                        .color(theme.accent)
                        .width(Length::FillPortion(2)),
                    ui_text(ltr_isolate(&format_file_size(tbl.length as u64)))
                        .size(11)
                        .color(theme.text_primary)
                        .width(Length::FillPortion(3)),
                ]
                .spacing(6)
                .align_y(Vertical::Center)
                .into(),
            );
        }
    }

    vec![
        section_card(i18n.t("font_section_axes"), axes_rows, theme),
        section_card(i18n.t("font_section_tables"), table_rows, theme),
    ]
}

fn view_font_info_sections<'a>(
    entry: &'a TabEntry,
    fstate: &'a FontTabState,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Vec<Element<'a, Message>> {
    let unknown = i18n.t("font_unknown");
    let non_empty = |s: &str| {
        if s.trim().is_empty() {
            unknown.to_string()
        } else {
            s.to_string()
        }
    };

    let mut info_rows: Vec<Element<'a, Message>> = vec![kv_row(
        i18n.t("font_label_format"),
        ltr_isolate(fstate.format.display_name()),
        theme,
    )];
    let mut metrics_rows: Vec<Element<'a, Message>> = Vec::new();

    if let Some(doc) = fstate.doc.as_ref() {
        info_rows.push(kv_row(
            i18n.t("font_label_file_size"),
            ltr_isolate(&format_file_size(doc.source_bytes_len)),
            theme,
        ));
        info_rows.push(kv_row(
            i18n.t("font_label_face_count"),
            ltr_isolate(&doc.face_count.to_string()),
            theme,
        ));
        if let Some(face) = doc.face(fstate.active_face_index) {
            let md = &face.metadata;
            let mt = &face.metrics;
            info_rows.push(kv_row(i18n.t("font_label_family"), ltr_isolate(&non_empty(&md.family)), theme));
            info_rows.push(kv_row(i18n.t("font_label_subfamily"), ltr_isolate(&non_empty(&md.subfamily)), theme));
            info_rows.push(kv_row(i18n.t("font_label_full_name"), ltr_isolate(&non_empty(&md.full_name)), theme));
            info_rows.push(kv_row(i18n.t("font_label_postscript"), ltr_isolate(&non_empty(&md.postscript_name)), theme));
            info_rows.push(kv_row(i18n.t("font_label_version"), ltr_isolate(&non_empty(&md.version)), theme));
            info_rows.push(kv_row(i18n.t("font_label_designer"), ltr_isolate(&non_empty(&md.designer)), theme));
            info_rows.push(kv_row(i18n.t("font_label_manufacturer"), ltr_isolate(&non_empty(&md.manufacturer)), theme));
            info_rows.push(kv_row(i18n.t("font_label_license"), ltr_isolate(&non_empty(&md.license)), theme));
            info_rows.push(kv_row(i18n.t("font_label_copyright"), ltr_isolate(&non_empty(&md.copyright)), theme));

            metrics_rows.push(kv_row(i18n.t("font_label_upm"), ltr_isolate(&mt.units_per_em.to_string()), theme));
            metrics_rows.push(kv_row(i18n.t("font_label_ascender"), ltr_isolate(&format!("{:.0}", mt.ascender)), theme));
            metrics_rows.push(kv_row(i18n.t("font_label_descender"), ltr_isolate(&format!("{:.0}", mt.descender)), theme));
            metrics_rows.push(kv_row(
                i18n.t("font_label_cap_height"),
                ltr_isolate(&mt.cap_height.map(|v| format!("{v:.0}")).unwrap_or_else(|| unknown.to_string())),
                theme,
            ));
            metrics_rows.push(kv_row(
                i18n.t("font_label_x_height"),
                ltr_isolate(&mt.x_height.map(|v| format!("{v:.0}")).unwrap_or_else(|| unknown.to_string())),
                theme,
            ));
            metrics_rows.push(kv_row(i18n.t("font_label_line_gap"), ltr_isolate(&format!("{:.0}", mt.line_gap)), theme));
            metrics_rows.push(kv_row(i18n.t("font_label_weight"), ltr_isolate(&mt.weight_class.to_string()), theme));
            metrics_rows.push(kv_row(i18n.t("font_label_italic_angle"), ltr_isolate(&format!("{:.1}°", mt.italic_angle)), theme));
            metrics_rows.push(kv_row(
                i18n.t("font_label_monospace"),
                if mt.is_monospace {
                    i18n.t("font_yes").to_string()
                } else {
                    i18n.t("font_no").to_string()
                },
                theme,
            ));
            metrics_rows.push(kv_row(i18n.t("font_label_glyph_count"), ltr_isolate(&mt.glyph_count.to_string()), theme));
        }
    }

    let mut sections = vec![section_card(i18n.t("font_tab_info"), info_rows, theme)];
    if !metrics_rows.is_empty() {
        sections.push(section_card(i18n.t("font_guides"), metrics_rows, theme));
    }
    sections.push(view_sha256_section_titled(
        entry,
        i18n.t("font_sha256_title"),
        theme,
        i18n,
    ));
    sections
}

/// 3-tab Photometric Studio Right Drawer (`Metrics` | `Table` | `Info`, 320px, mirrored in RTL).
#[allow(clippy::too_many_arguments)]
pub fn view_photometric_drawer<'a>(
    entry: &'a TabEntry,
    pstate: &'a PhotometricTabState,
    table_search: &'a str,
    table_scroll_y: f32,
    viewport_h: f32,
    file_size_bytes: Option<u64>,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let header_icon = match pstate.drawer_tab {
        PhotometricDrawerTab::Metrics => icons::POLAR_PLOT,
        PhotometricDrawerTab::Table => icons::TABLE,
        PhotometricDrawerTab::Info => icons::LIGHTBULB,
    };
    let header = row![
        icons::icon(header_icon, 14.0, theme.accent),
        ui_text(i18n.t("inspector_title"))
            .size(13)
            .color(theme.text_primary)
            .width(Length::Fill),
        button(icons::icon(icons::CLOSE, 13.0, theme.text_muted))
            .padding(4)
            .style(move |_t, status| theme.icon_button_style(false, false, status))
            .on_press(Message::ToggleInspector),
    ]
    .spacing(8)
    .align_y(Vertical::Center)
    .padding([8, 12]);

    let tab_bar = row![
        drawer_tab_btn(
            i18n.t("ies_tab_metrics"),
            pstate.drawer_tab == PhotometricDrawerTab::Metrics,
            theme,
            Message::PhotometricSelectDrawerTab(PhotometricDrawerTab::Metrics),
        ),
        drawer_tab_btn(
            i18n.t("ies_tab_table"),
            pstate.drawer_tab == PhotometricDrawerTab::Table,
            theme,
            Message::PhotometricSelectDrawerTab(PhotometricDrawerTab::Table),
        ),
        drawer_tab_btn(
            i18n.t("ies_tab_info"),
            pstate.drawer_tab == PhotometricDrawerTab::Info,
            theme,
            Message::PhotometricSelectDrawerTab(PhotometricDrawerTab::Info),
        ),
    ]
    .spacing(4)
    .padding([0, 10]);

    let body: Element<'a, Message> = match pstate.drawer_tab {
        PhotometricDrawerTab::Table => {
            view_photometric_table_tab(pstate, table_search, table_scroll_y, viewport_h, theme, i18n)
        }
        PhotometricDrawerTab::Metrics => {
            let sections = view_photometric_metrics_sections(pstate, theme, i18n);
            scrollable(column(sections).spacing(10).padding(Padding {
                top: 6.0,
                right: 10.0,
                bottom: 14.0,
                left: 10.0,
            }))
            .height(Length::Fill)
            .width(Length::Fill)
            .into()
        }
        PhotometricDrawerTab::Info => {
            let sections = view_photometric_info_sections(entry, pstate, file_size_bytes, theme, i18n);
            scrollable(column(sections).spacing(10).padding(Padding {
                top: 6.0,
                right: 10.0,
                bottom: 14.0,
                left: 10.0,
            }))
            .height(Length::Fill)
            .width(Length::Fill)
            .into()
        }
    };

    container(
        column![header, tab_bar, body]
            .spacing(4)
            .width(Length::Fill)
            .height(Length::Fill),
    )
    .width(Length::Fixed(INSPECTOR_WIDTH))
    .height(Length::Fill)
    .style(move |_t| theme.panel_style())
    .into()
}

fn view_photometric_metrics_sections<'a>(
    pstate: &'a PhotometricTabState,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Vec<Element<'a, Message>> {
    let mut metrics_rows: Vec<Element<'a, Message>> = Vec::new();
    if let Some(doc) = pstate.doc.as_ref() {
        let sym_label = match doc.symmetry {
            PhotometricSymmetry::Axial => i18n.t("ies_sym_axial"),
            PhotometricSymmetry::Quadrant => i18n.t("ies_sym_quadrant"),
            PhotometricSymmetry::Bilateral => i18n.t("ies_sym_bilateral"),
            PhotometricSymmetry::Asymmetric => i18n.t("ies_sym_asymmetric"),
        };
        let eff_str = doc
            .efficacy_lm_per_w
            .map(|e| format!("{e:.1} lm/W"))
            .unwrap_or_else(|| i18n.t("ies_unknown").to_string());
        let [dw, dl, dh] = doc.luminaire_dims_m;
        metrics_rows.push(kv_row(i18n.t("ies_label_peak_candela"), ltr_isolate(&format!("{:.1} cd", doc.peak_candela)), theme));
        metrics_rows.push(kv_row(i18n.t("ies_label_peak_angle"), ltr_isolate(&format!("V {:.1}° / H {:.1}°", doc.peak_v_angle, doc.peak_h_angle)), theme));
        metrics_rows.push(kv_row(i18n.t("ies_label_total_lumens"), ltr_isolate(&format!("{:.0} lm", doc.total_lumens)), theme));
        metrics_rows.push(kv_row(i18n.t("ies_label_nominal_lumens"), ltr_isolate(&format!("{:.0} lm", doc.nominal_lumens)), theme));
        metrics_rows.push(kv_row(i18n.t("ies_label_input_watts"), ltr_isolate(&format!("{:.1} W", doc.input_watts)), theme));
        metrics_rows.push(kv_row(i18n.t("ies_label_efficacy"), ltr_isolate(&eff_str), theme));
        metrics_rows.push(kv_row(i18n.t("ies_label_beam_angle"), ltr_isolate(&format!("{:.1}°", doc.beam_angle_deg)), theme));
        metrics_rows.push(kv_row(i18n.t("ies_label_field_angle"), ltr_isolate(&format!("{:.1}°", doc.field_angle_deg)), theme));
        metrics_rows.push(kv_row(i18n.t("ies_label_symmetry"), sym_label.to_string(), theme));
        metrics_rows.push(kv_row(i18n.t("ies_label_dimensions"), ltr_isolate(&format!("{dw:.2} x {dl:.2} x {dh:.2} m")), theme));
    }

    let exp_mult = 2.0_f32.powf(pstate.exposure).clamp(0.25, 4.0);
    let wash_rows: Vec<Element<'a, Message>> = vec![
        column![
            row![
                ui_text(i18n.t("ies_wall_distance")).size(10).color(theme.text_muted).width(Length::Fill),
                ui_text(ltr_isolate(&format!("{:.2} m", pstate.wall_dist_m))).size(10).color(theme.text_primary),
            ],
            slider(0.5_f32..=4.0_f32, pstate.wall_dist_m.clamp(0.5, 4.0), Message::PhotometricSetWallDistance)
                .step(0.05_f32)
                .width(Length::Fill),
        ]
        .spacing(2)
        .into(),
        column![
            row![
                ui_text(i18n.t("ies_exposure")).size(10).color(theme.text_muted).width(Length::Fill),
                ui_text(ltr_isolate(&format!("{exp_mult:.2}x"))).size(10).color(theme.text_primary),
            ],
            slider(0.25_f32..=4.0_f32, exp_mult, Message::PhotometricSetExposureMult)
                .step(0.05_f32)
                .width(Length::Fill),
        ]
        .spacing(2)
        .into(),
        column![
            row![
                ui_text(i18n.t("ies_cct")).size(10).color(theme.text_muted).width(Length::Fill),
                ui_text(ltr_isolate(&format!("{} K", pstate.kelvin_cct.round() as u32))).size(10).color(theme.text_primary),
            ],
            slider(2700.0_f32..=6500.0_f32, pstate.kelvin_cct.clamp(2700.0, 6500.0), Message::PhotometricSetCct)
                .step(100.0_f32)
                .width(Length::Fill),
        ]
        .spacing(2)
        .into(),
        column![
            row![
                ui_text(i18n.t("ies_c_plane")).size(10).color(theme.text_muted).width(Length::Fill),
                ui_text(ltr_isolate(&format!("C{}°", pstate.active_h_angle.round() as i32))).size(10).color(theme.text_primary),
            ],
            slider(0.0_f32..=355.0_f32, pstate.active_h_angle.rem_euclid(360.0).clamp(0.0, 355.0), Message::PhotometricSetCPlane)
                .step(5.0_f32)
                .width(Length::Fill),
        ]
        .spacing(2)
        .into(),
    ];

    vec![
        section_card(i18n.t("ies_section_metrics"), metrics_rows, theme),
        section_card(i18n.t("ies_section_wall_wash"), wash_rows, theme),
    ]
}

fn view_photometric_table_tab<'a>(
    pstate: &'a PhotometricTabState,
    query: &'a str,
    scroll_y: f32,
    viewport_h: f32,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let search_box = container(
        text_input(i18n.t("ies_search_placeholder"), query)
            .id(photometric_search_input_id())
            .on_input(Message::PhotometricSearchChanged)
            .padding([5, 8])
            .size(11)
            .style(move |_t, status| theme.text_input_style(status)),
    )
    .padding([6, 10]);

    let Some(doc) = pstate.doc.as_ref() else {
        return column![search_box]
            .width(Length::Fill)
            .height(Length::Fill)
            .into();
    };

    let q = query.trim().to_ascii_lowercase();
    let mut rows_data: Vec<(f32, f32, f32)> = Vec::new();
    for (hi, &h_deg) in doc.horizontal_angles.iter().enumerate() {
        for (vi, &v_deg) in doc.vertical_angles.iter().enumerate() {
            let cd = doc
                .candela_grid
                .get(hi)
                .and_then(|r| r.get(vi))
                .copied()
                .unwrap_or(0.0);
            if !q.is_empty() {
                let hay = format!("{v_deg:.1} {h_deg:.1} {cd:.1}");
                if !hay.contains(&q) {
                    continue;
                }
            }
            rows_data.push((v_deg, h_deg, cd));
        }
    }

    let count_line = container(
        ui_text(
            i18n.t("ies_matches_count")
                .replace("{count}", &rows_data.len().to_string()),
        )
        .size(10)
        .color(theme.text_muted),
    )
    .padding([0, 12]);

    let header = container(
        row![
            ui_text(i18n.t("ies_col_v_angle"))
                .size(10)
                .color(theme.accent)
                .width(Length::FillPortion(1)),
            ui_text(i18n.t("ies_col_h_angle"))
                .size(10)
                .color(theme.accent)
                .width(Length::FillPortion(1)),
            ui_text(i18n.t("ies_col_candela"))
                .size(10)
                .color(theme.accent)
                .width(Length::FillPortion(1)),
        ]
        .padding([4, 12]),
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

    if rows_data.is_empty() {
        return column![
            search_box,
            count_line,
            header,
            container(
                ui_text(i18n.t("ies_no_matches"))
                    .size(11)
                    .color(theme.text_muted),
            )
            .width(Length::Fill)
            .height(Length::Fill)
            .center_x(Length::Fill)
            .center_y(Length::Fill),
        ]
        .spacing(4)
        .width(Length::Fill)
        .height(Length::Fill)
        .into();
    }

    const ROW_H: f32 = 24.0;
    let total = rows_data.len();
    let list_vp_h = (viewport_h - 140.0).max(160.0);
    let (start, end) = visible_fixed_row_range(total, ROW_H, scroll_y, list_vp_h, 6);
    let top_h = (start as f32) * ROW_H;
    let bot_h = (total.saturating_sub(end) as f32) * ROW_H;

    let mut items: Vec<Element<'a, Message>> = Vec::with_capacity(end.saturating_sub(start) + 2);
    if top_h > 0.0 {
        items.push(Space::with_height(Length::Fixed(top_h)).into());
    }
    for (idx, &(v_deg, h_deg, cd)) in rows_data[start..end].iter().enumerate() {
        let abs_i = start + idx;
        let bg = if abs_i % 2 == 0 {
            theme.tab_inactive_bg
        } else {
            theme.surface_bg
        };
        items.push(
            container(
                row![
                    ui_text(ltr_isolate(&format!("{v_deg:.1}°")))
                        .size(10)
                        .color(theme.text_primary)
                        .width(Length::FillPortion(1)),
                    ui_text(ltr_isolate(&format!("{h_deg:.1}°")))
                        .size(10)
                        .color(theme.text_muted)
                        .width(Length::FillPortion(1)),
                    ui_text(ltr_isolate(&format!("{cd:.1}")))
                        .size(10)
                        .color(theme.text_primary)
                        .width(Length::FillPortion(1)),
                ]
                .align_y(Vertical::Center)
                .padding([0, 12]),
            )
            .width(Length::Fill)
            .height(Length::Fixed(ROW_H))
            .style(move |_t| container::Style {
                background: Some(Background::Color(bg)),
                ..Default::default()
            })
            .into(),
        );
    }
    if bot_h > 0.0 {
        items.push(Space::with_height(Length::Fixed(bot_h)).into());
    }

    let list = scrollable(column(items).spacing(0).width(Length::Fill))
        .on_scroll(|vp| Message::PhotometricTableScrolled(vp.absolute_offset().y, vp.bounds().height))
        .width(Length::Fill)
        .height(Length::Fill);

    column![search_box, count_line, header, list]
        .spacing(4)
        .width(Length::Fill)
        .height(Length::Fill)
        .into()
}

fn view_photometric_info_sections<'a>(
    entry: &'a TabEntry,
    pstate: &'a PhotometricTabState,
    file_size_bytes: Option<u64>,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Vec<Element<'a, Message>> {
    let unknown = i18n.t("ies_unknown");
    let mut rows: Vec<Element<'a, Message>> = Vec::new();
    if let Some(doc) = pstate.doc.as_ref() {
        let meta_val = |key: &str| {
            doc.metadata
                .get(key)
                .map(|s| s.trim())
                .filter(|s| !s.is_empty())
                .unwrap_or(unknown)
                .to_string()
        };
        rows.push(kv_row(i18n.t("ies_label_standard"), ltr_isolate(&doc.standard), theme));
        rows.push(kv_row(i18n.t("ies_label_manufacturer"), ltr_isolate(&meta_val("MANUFAC")), theme));
        rows.push(kv_row(i18n.t("ies_label_catalog"), ltr_isolate(&meta_val("LUMCAT")), theme));
        rows.push(kv_row(i18n.t("ies_label_luminaire"), ltr_isolate(&meta_val("LUMINAIRE")), theme));
        rows.push(kv_row(i18n.t("ies_label_lamp"), ltr_isolate(&meta_val("LAMP")), theme));
        rows.push(kv_row(i18n.t("ies_label_test"), ltr_isolate(&meta_val("TEST")), theme));
        rows.push(kv_row(i18n.t("ies_label_test_lab"), ltr_isolate(&meta_val("TESTLAB")), theme));
        rows.push(kv_row(i18n.t("ies_label_issue_date"), ltr_isolate(&meta_val("ISSUEDATE")), theme));
    }
    if let Some(sz) = file_size_bytes {
        rows.push(kv_row(
            i18n.t("ies_label_file_size"),
            ltr_isolate(&format_file_size(sz)),
            theme,
        ));
    }
    vec![
        section_card(i18n.t("ies_section_info"), rows, theme),
        view_sha256_section_titled(entry, i18n.t("ies_sha256_title"), theme, i18n),
    ]
}
