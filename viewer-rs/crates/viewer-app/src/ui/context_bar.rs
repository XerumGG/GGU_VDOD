use iced::alignment::{Horizontal, Vertical};
use iced::widget::{button, column, container, pick_list, row, slider, text, Space};
use iced::{Background, Border, Element, Length, Padding, Shadow};
use viewer_core::{BackdropMode, ChannelMode, CropRect, DecodedImage, PixelBuffer, TonemapMode};

use crate::i18n::{ltr_isolate, I18n};
use crate::icons;
use crate::message::{CompareMode, Message, PlaybackSpeed};
use crate::state::TabEntry;
use crate::theme::{rgb8, with_alpha, ViewerTheme};

pub const CONTEXT_BAR_HEIGHT: f32 = 36.0;

/// Slim 36px context-sensitive bar directly below the Chrome tab strip (ZERO URL bar).
#[allow(clippy::too_many_arguments)]
pub fn view_context_bar<'a>(
    active_entry: &'a TabEntry,
    decoded: Option<&'a DecodedImage>,
    has_reference: bool,
    is_active_reference: bool,
    compare_mode: CompareMode,
    crop_mode: bool,
    draft_crop: Option<CropRect>,
    inspector_open: bool,
    ameba_ipc_active: bool,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let meta = &active_entry.meta;

    // 1. Zoom & Pixel-Art Lock group
    let zoom_pct = ltr_isolate(&format!("{}%", (meta.zoom * 100.0).round() as u32));
    let zoom_group = row![
        pill_btn(
            Some(icons::ZOOM_FIT),
            i18n.t("zoom_fit"),
            false,
            theme,
            Message::CanvasFit,
        ),
        pill_btn(None, i18n.t("zoom_100"), (meta.zoom - 1.0).abs() < 0.01, theme, Message::CanvasActualSize),
        container(text(zoom_pct).size(11).color(theme.text_muted)).padding([0, 4]),
        pill_btn(
            Some(icons::PIXEL_GRID),
            i18n.t("nearest_lock"),
            meta.pixel_art_lock,
            theme,
            Message::TogglePixelArtLock,
        ),
    ]
    .spacing(3)
    .align_y(Vertical::Center);

    // 2. Backdrop cycle
    let backdrop_label = match meta.backdrop {
        BackdropMode::CheckerDark => i18n.t("backdrop_checker_dark"),
        BackdropMode::CheckerLight => i18n.t("backdrop_checker_light"),
        BackdropMode::SolidBlack => i18n.t("backdrop_solid_black"),
        BackdropMode::SolidWhite => i18n.t("backdrop_solid_white"),
        BackdropMode::SolidGray => i18n.t("backdrop_solid_gray"),
    };
    let backdrop_btn = pill_btn(
        Some(icons::BACKDROP),
        backdrop_label,
        false,
        theme,
        Message::CycleBackdrop,
    );

    // 3. Unpremultiplied Channel Isolation pills
    let channels = [
        (ChannelMode::Rgba, i18n.t("channel_rgba")),
        (ChannelMode::Rgb, i18n.t("channel_rgb")),
        (ChannelMode::Red, i18n.t("channel_r")),
        (ChannelMode::Green, i18n.t("channel_g")),
        (ChannelMode::Blue, i18n.t("channel_b")),
        (ChannelMode::Alpha, i18n.t("channel_a")),
        (ChannelMode::Luminance, i18n.t("channel_luma")),
    ];
    let mut ch_items: Vec<Element<'a, Message>> = Vec::with_capacity(channels.len());
    for (mode, lbl) in channels {
        ch_items.push(pill_btn(
            None,
            lbl,
            meta.channel == mode,
            theme,
            Message::SetChannel(mode),
        ));
    }
    let channel_group = row(ch_items).spacing(2).align_y(Vertical::Center);

    // 4. A/B Compare group
    let pin_btn = if is_active_reference {
        pill_btn(
            Some(icons::PIN),
            i18n.t("compare_clear_ref"),
            true,
            theme,
            Message::ClearReferenceTab,
        )
    } else {
        pill_btn(
            Some(icons::PIN),
            i18n.t("compare_pin_ref"),
            false,
            theme,
            Message::PinReferenceTab,
        )
    };

    let mut compare_items: Vec<Element<'a, Message>> = vec![pin_btn];
    if has_reference {
        compare_items.push(pill_btn(
            Some(icons::COMPARE),
            i18n.t("compare_split"),
            compare_mode == CompareMode::SplitWipe,
            theme,
            Message::SetCompareMode(if compare_mode == CompareMode::SplitWipe {
                CompareMode::Off
            } else {
                CompareMode::SplitWipe
            }),
        ));
        compare_items.push(pill_btn(
            Some(icons::BLINK),
            i18n.t("compare_blink"),
            compare_mode == CompareMode::Blink,
            theme,
            Message::SetCompareMode(if compare_mode == CompareMode::Blink {
                CompareMode::Off
            } else {
                CompareMode::Blink
            }),
        ));
    }
    let compare_group = row(compare_items).spacing(2).align_y(Vertical::Center);

    // 5. Non-destructive Quick Edits group
    let mut edit_items: Vec<Element<'a, Message>> = vec![
        icon_only_btn(icons::ROTATE_LEFT, false, theme, Message::RotateLeft),
        icon_only_btn(icons::ROTATE_RIGHT, false, theme, Message::RotateRight),
        icon_only_btn(icons::FLIP_H, meta.transform.flip_h, theme, Message::FlipHorizontal),
        icon_only_btn(icons::FLIP_V, meta.transform.flip_v, theme, Message::FlipVertical),
        icon_only_btn(icons::CROP, crop_mode || meta.transform.crop.is_some(), theme, Message::ToggleCropMode),
    ];

    if crop_mode {
        if let Some(rect) = draft_crop {
            edit_items.push(
                container(
                    text(format!("{} x {} px", rect.width, rect.height))
                        .size(11)
                        .wrapping(text::Wrapping::None)
                        .color(theme.text_primary),
                )
                .padding([3, 7])
                .style(move |_t| container::Style {
                    background: Some(Background::Color(with_alpha(theme.accent, 0.16))),
                    border: Border {
                        color: with_alpha(theme.accent, 0.5),
                        width: 1.0,
                        radius: 5.0.into(),
                    },
                    ..Default::default()
                })
                .into(),
            );
            edit_items.push(pill_btn(
                None,
                i18n.t("crop_apply"),
                true,
                theme,
                Message::ApplyDraftCrop,
            ));
        }
        edit_items.push(pill_btn(
            None,
            i18n.t("crop_cancel"),
            false,
            theme,
            Message::ToggleCropMode,
        ));
    }
    if meta.transform.crop.is_some() && !crop_mode {
        edit_items.push(pill_btn(
            None,
            i18n.t("crop_clear"),
            false,
            theme,
            Message::ClearCrop,
        ));
    }
    if !meta.transform.is_identity() {
        edit_items.push(icon_only_btn(icons::RESET, false, theme, Message::ResetEdits));
    }

    edit_items.push(icon_only_btn(
        icons::COPY,
        false,
        theme,
        Message::CopyImageToClipboard,
    ));
    edit_items.push(pill_btn(
        Some(icons::SAVE),
        i18n.t("save_copy_as"),
        false,
        theme,
        Message::SaveCopyAs,
    ));
    let edit_group = row(edit_items).spacing(2).align_y(Vertical::Center);

    // 6. Right-side actions: Open in Converter (only when --ameba-ipc active), Inspector, Focus
    let mut right_items: Vec<Element<'a, Message>> = Vec::new();
    if ameba_ipc_active {
        right_items.push(pill_btn(
            Some(icons::CONVERTER),
            i18n.t("open_in_converter"),
            false,
            theme,
            Message::OpenInConverter,
        ));
    }
    right_items.push(pill_btn(
        Some(icons::INSPECTOR),
        i18n.t("inspector"),
        inspector_open,
        theme,
        Message::ToggleInspector,
    ));
    right_items.push(icon_only_btn(
        icons::FULLSCREEN,
        false,
        theme,
        Message::ToggleFullscreenCanvas,
    ));
    let right_group = row(right_items).spacing(3).align_y(Vertical::Center);

    let main_bar_items: Vec<Element<'a, Message>> = if i18n.is_rtl() {
        vec![
            right_group.into(),
            Space::with_width(Length::Fill).into(),
            edit_group.into(),
            v_sep(theme),
            compare_group.into(),
            v_sep(theme),
            channel_group.into(),
            v_sep(theme),
            backdrop_btn,
            v_sep(theme),
            zoom_group.into(),
        ]
    } else {
        vec![
            zoom_group.into(),
            v_sep(theme),
            backdrop_btn,
            v_sep(theme),
            channel_group.into(),
            v_sep(theme),
            compare_group.into(),
            v_sep(theme),
            edit_group.into(),
            Space::with_width(Length::Fill).into(),
            right_group.into(),
        ]
    };

    let main_bar = container(
        row(main_bar_items)
            .spacing(4)
            .align_y(Vertical::Center)
            .padding([0, 8])
            .height(Length::Fixed(CONTEXT_BAR_HEIGHT)),
    )
    .width(Length::Fill)
    .height(Length::Fixed(CONTEXT_BAR_HEIGHT))
    .style(move |_t| container::Style {
        background: Some(Background::Color(theme.tab_active_bg)),
        border: Border {
            color: theme.border,
            width: 1.0,
            radius: 0.0.into(),
        },
        ..Default::default()
    });

    let mut bars: Vec<Element<'a, Message>> = vec![main_bar.into()];

    // Auto-appearing HDR sub-strip ONLY when active decoded image is Rgba32F / HDR/EXR/PFM
    if let Some(img) = decoded {
        if let PixelBuffer::Rgba32F {
            layers,
            active_layer,
            ..
        } = &img.buffer
        {
            bars.push(view_hdr_substrip(
                meta.exposure,
                meta.gamma,
                meta.tonemap,
                layers,
                active_layer,
                theme,
                i18n,
            ));
        }
    }

    column(bars).width(Length::Fill).into()
}

/// Auto-appearing HDR sub-strip (Exposure EV, Gamma, Tonemapper, EXR Layer/AOV dropdown).
fn view_hdr_substrip<'a>(
    exposure: f32,
    gamma: f32,
    tonemap: TonemapMode,
    layers: &'a [String],
    active_layer: &'a str,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let ev_control = row![
        text(i18n.t("hdr_exposure")).size(11).color(theme.text_muted),
        slider(-10.0_f32..=10.0_f32, exposure, Message::SetExposure)
            .step(0.1_f32)
            .width(Length::Fixed(120.0)),
        text(ltr_isolate(&format!("{exposure:+.1}")))
            .size(11)
            .color(theme.text_primary)
            .width(Length::Fixed(36.0)),
    ]
    .spacing(6)
    .align_y(Vertical::Center);

    let gamma_control = row![
        text(i18n.t("hdr_gamma")).size(11).color(theme.text_muted),
        slider(0.1_f32..=4.0_f32, gamma, Message::SetGamma)
            .step(0.05_f32)
            .width(Length::Fixed(100.0)),
        text(ltr_isolate(&format!("{gamma:.2}")))
            .size(11)
            .color(theme.text_primary)
            .width(Length::Fixed(34.0)),
    ]
    .spacing(6)
    .align_y(Vertical::Center);

    let tonemaps = [
        (TonemapMode::Aces, i18n.t("tonemap_aces")),
        (TonemapMode::Reinhard, i18n.t("tonemap_reinhard")),
        (TonemapMode::AgX, i18n.t("tonemap_srgb")),
        (TonemapMode::LinearClamp, i18n.t("tonemap_linear")),
    ];
    let mut tm_items: Vec<Element<'a, Message>> = vec![text(i18n.t("hdr_tonemap"))
        .size(11)
        .color(theme.text_muted)
        .into()];
    for (mode, lbl) in tonemaps {
        tm_items.push(pill_btn(
            None,
            lbl,
            tonemap == mode,
            theme,
            Message::SetTonemap(mode),
        ));
    }
    let tm_group = row(tm_items).spacing(3).align_y(Vertical::Center);

    let mut strip_items: Vec<Element<'a, Message>> = vec![
        ev_control.into(),
        v_sep(theme),
        gamma_control.into(),
        v_sep(theme),
        tm_group.into(),
    ];

    if layers.len() > 1 {
        strip_items.push(v_sep(theme));
        strip_items.push(
            text(i18n.t("hdr_layer"))
                .size(11)
                .color(theme.text_muted)
                .into(),
        );
        let selected = Some(active_layer.to_string());
        strip_items.push(
            pick_list(layers, selected, Message::SelectHdrLayer)
                .text_size(11)
                .padding([3, 8])
                .into(),
        );
    }

    if i18n.is_rtl() {
        strip_items.reverse();
    }

    container(
        row(strip_items)
            .spacing(8)
            .align_y(Vertical::Center)
            .padding([0, 10])
            .height(Length::Fixed(32.0)),
    )
    .width(Length::Fill)
    .height(Length::Fixed(32.0))
    .style(move |_t| container::Style {
        background: Some(Background::Color(theme.tab_inactive_bg)),
        border: Border {
            color: theme.border,
            width: 1.0,
            radius: 0.0.into(),
        },
        ..Default::default()
    })
    .into()
}

/// Optional ImageMagick Layer B engine notice banner.
pub fn view_magick_banner<'a>(theme: ViewerTheme, i18n: &'a I18n) -> Element<'a, Message> {
    let content = row![
        icons::icon(icons::ALERT, 16.0, theme.accent),
        column![
            text(i18n.t("magick_banner_title"))
                .size(12)
                .color(theme.text_primary),
            text(i18n.t("magick_banner_body"))
                .size(11)
                .color(theme.text_muted),
        ]
        .spacing(2)
        .width(Length::Fill),
        button(
            row![
                icons::icon(icons::RESET, 12.0, rgb8(255, 255, 255)),
                text(i18n.t("magick_banner_retry")).size(11),
            ]
            .spacing(5)
            .align_y(Vertical::Center),
        )
        .padding([4, 10])
        .style(move |_t, status| theme.primary_button_style(status))
        .on_press(Message::RetryActiveTabMagick),
        button(text(i18n.t("magick_banner_dismiss")).size(11))
            .padding([4, 10])
            .style(move |_t, status| theme.secondary_button_style(status))
            .on_press(Message::DismissMagickBanner),
    ]
    .spacing(10)
    .align_y(Vertical::Center)
    .padding([8, 12]);

    container(content)
        .width(Length::Fill)
        .style(move |_t| container::Style {
            background: Some(Background::Color(with_alpha(theme.accent, 0.12))),
            border: Border {
                color: with_alpha(theme.accent, 0.45),
                width: 1.0,
                radius: 0.0.into(),
            },
            ..Default::default()
        })
        .into()
}

/// Auto-appearing bottom-center floating pill for animated or multi-page images.
pub fn view_animation_pill<'a>(
    decoded: &'a DecodedImage,
    current_frame: usize,
    current_page: usize,
    playing: bool,
    speed: PlaybackSpeed,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Option<Element<'a, Message>> {
    let is_anim = decoded.frames.len() > 1;
    let is_multipage = decoded.pages.len() > 1;
    if !is_anim && !is_multipage {
        return None;
    }

    let mut items: Vec<Element<'a, Message>> = Vec::new();

    if is_anim {
        let total = decoded.frames.len();
        let idx = (current_frame % total) + 1;
        items.push(icon_only_btn(
            if playing { icons::PAUSE } else { icons::PLAY },
            playing,
            theme,
            Message::ToggleAnimationPlay,
        ));
        items.push(icon_only_btn(
            icons::STEP_PREV,
            false,
            theme,
            Message::StepFrame(-1),
        ));
        items.push(
            text(format!(
                "{} {}",
                i18n.t("anim_frame"),
                ltr_isolate(&format!("{idx} / {total}"))
            ))
            .size(12)
            .color(theme.text_primary)
            .into(),
        );
        items.push(icon_only_btn(
            icons::STEP_NEXT,
            false,
            theme,
            Message::StepFrame(1),
        ));
        items.push(pill_btn(
            None,
            speed.label(),
            false,
            theme,
            Message::CyclePlaybackSpeed,
        ));
    }

    if is_multipage {
        if is_anim {
            items.push(v_sep(theme));
        }
        let total = decoded.pages.len();
        let idx = current_page.min(total - 1) + 1;
        items.push(icon_only_btn(
            icons::STEP_PREV,
            false,
            theme,
            Message::StepPage(-1),
        ));
        items.push(
            text(format!(
                "{} {}",
                i18n.t("anim_page"),
                ltr_isolate(&format!("{idx} / {total}"))
            ))
            .size(12)
            .color(theme.text_primary)
            .into(),
        );
        items.push(icon_only_btn(
            icons::STEP_NEXT,
            false,
            theme,
            Message::StepPage(1),
        ));
    }

    let pill = container(
        row(items)
            .spacing(6)
            .align_y(Vertical::Center)
            .padding([5, 12]),
    )
    .style(move |_t| container::Style {
        background: Some(Background::Color(with_alpha(theme.tab_active_bg, 0.94))),
        border: Border {
            color: theme.border,
            width: 1.0,
            radius: 18.0.into(),
        },
        shadow: Shadow {
            color: with_alpha(rgb8(0, 0, 0), 0.45),
            offset: iced::Vector::new(0.0, 4.0),
            blur_radius: 14.0,
        },
        text_color: Some(theme.text_primary),
    });

    Some(
        container(pill)
            .width(Length::Fill)
            .height(Length::Fill)
            .align_x(Horizontal::Center)
            .align_y(Vertical::Bottom)
            .padding(Padding {
                top: 0.0,
                right: 0.0,
                bottom: 14.0,
                left: 0.0,
            })
            .into(),
    )
}

fn pill_btn<'a>(
    svg_bytes: Option<&'static [u8]>,
    label: &'a str,
    active: bool,
    theme: ViewerTheme,
    msg: Message,
) -> Element<'a, Message> {
    let fg = if active {
        theme.accent
    } else {
        theme.text_primary
    };
    let mut parts: Vec<Element<'a, Message>> = Vec::with_capacity(2);
    if let Some(bytes) = svg_bytes {
        parts.push(icons::icon(bytes, 13.0, fg).into());
    }
    parts.push(text(label).size(11).color(fg).into());

    button(row(parts).spacing(4).align_y(Vertical::Center))
        .padding([4, 7])
        .style(move |_t, status| theme.icon_button_style(active, false, status))
        .on_press(msg)
        .into()
}

fn icon_only_btn<'a>(
    svg_bytes: &'static [u8],
    active: bool,
    theme: ViewerTheme,
    msg: Message,
) -> Element<'a, Message> {
    let fg = if active {
        theme.accent
    } else {
        theme.text_primary
    };
    button(
        container(icons::icon(svg_bytes, 14.0, fg))
            .center_x(Length::Fill)
            .center_y(Length::Fill),
    )
    .width(Length::Fixed(26.0))
    .height(Length::Fixed(26.0))
    .padding(0)
    .style(move |_t, status| theme.icon_button_style(active, false, status))
    .on_press(msg)
    .into()
}

fn v_sep<'a>(theme: ViewerTheme) -> Element<'a, Message> {
    container(Space::with_width(Length::Fixed(1.0)))
        .width(Length::Fixed(1.0))
        .height(Length::Fixed(18.0))
        .style(move |_t| container::Style {
            background: Some(Background::Color(with_alpha(theme.border, 0.9))),
            ..Default::default()
        })
        .into()
}
