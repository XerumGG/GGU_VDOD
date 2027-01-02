use iced::alignment::{Horizontal, Vertical};
use iced::widget::{button, column, container, pick_list, row, slider, text, text_input, Space};
use iced::{Background, Border, Element, Length, Padding, Shadow};
use viewer_core::{
    ArchiveTabState, AudioChannelMode, AudioTabState, AudioViewMode, BackdropMode, ChannelMode,
    CropRect, DataCodeFormat, DataCodeLoadResult, DataCodeTabState, DataCodeViewMode,
    DecodedImage, DeinterlaceMode, DocumentLayoutMode, DocumentReadingTheme, DocumentTabState,
    DocumentZoomMode, FontTabState, FontViewMode, Model3DTabState, PhotometricTabState,
    PhotometricViewMode, PixelBuffer, Scene3D, ShadingMode, TonemapMode, UpAxis, VideoAspectMode,
    VideoTabState,
};

use crate::i18n::{ltr_isolate, I18n};
use crate::icons;
use crate::message::{AudioDrawerTab, CompareMode, Message, PlaybackSpeed, VideoDrawerTab};
use crate::state::TabEntry;
use crate::theme::{rgb8, ui_text, with_alpha, ViewerTheme};
use crate::ui::data_code_view::{data_code_goto_line_input_id, resolve_active_sheet};
use crate::ui::document_view::doc_page_input_id;
use crate::ui::native_menu::{VideoMenuKind, MODEL3D_CHANNEL_MODES};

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
        container(ui_text(zoom_pct).size(11).color(theme.text_muted)).padding([0, 4]),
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
                    ui_text(format!("{} x {} px", rect.width, rect.height))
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
        ui_text(i18n.t("hdr_exposure")).size(11).color(theme.text_muted),
        slider(-10.0_f32..=10.0_f32, exposure, Message::SetExposure)
            .step(0.1_f32)
            .width(Length::Fixed(120.0)),
        ui_text(ltr_isolate(&format!("{exposure:+.1}")))
            .size(11)
            .color(theme.text_primary)
            .width(Length::Fixed(36.0)),
    ]
    .spacing(6)
    .align_y(Vertical::Center);

    let gamma_control = row![
        ui_text(i18n.t("hdr_gamma")).size(11).color(theme.text_muted),
        slider(0.1_f32..=4.0_f32, gamma, Message::SetGamma)
            .step(0.05_f32)
            .width(Length::Fixed(100.0)),
        ui_text(ltr_isolate(&format!("{gamma:.2}")))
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
    let mut tm_items: Vec<Element<'a, Message>> = vec![ui_text(i18n.t("hdr_tonemap"))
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
            ui_text(i18n.t("hdr_layer"))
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

/// Responsive layout tier for the 36px Archive context bar so trailing controls never wrap or clip.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ArchiveBarMode {
    Full,
    CompactIcons,
    Overflow,
}

/// Choose Archive context bar density strictly from current logical window width.
pub fn archive_context_bar_mode(window_width: f32) -> ArchiveBarMode {
    if window_width >= 960.0 {
        ArchiveBarMode::Full
    } else if window_width >= 680.0 {
        ArchiveBarMode::CompactIcons
    } else {
        ArchiveBarMode::Overflow
    }
}

/// Optional Layer B Archive engine banner (`7zip`) with Retry + Dismiss.
pub fn view_archive_backend_banner<'a>(
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    view_optional_engine_banner(
        i18n.t("arc_backend_missing_title"),
        i18n.t("arc_backend_missing_body"),
        Message::ArchiveRetryBackend,
        Message::ArchiveDismissBackendBanner,
        theme,
        i18n,
    )
}

/// Morphing 36px Archive & Disk Image Context Bar (`Up`, `Tree / Flat`, `Peek in Tab`,
/// `Extract Selected`, `Extract All`, flex space, `Inspector`, `Fullscreen`).
#[allow(clippy::too_many_arguments)]
pub fn view_archive_context_bar<'a>(
    astate: &'a ArchiveTabState,
    window_width: f32,
    can_up: bool,
    can_peek: bool,
    can_extract_selected: bool,
    can_extract_all: bool,
    more_menu_open: bool,
    inspector_open: bool,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let mode = archive_context_bar_mode(window_width);
    let mode_icon = if astate.flat_mode {
        icons::TREE
    } else {
        icons::LIST_FLAT
    };
    let mode_label = if astate.flat_mode {
        i18n.t("arc_tree_view")
    } else {
        i18n.t("arc_flat_view")
    };

    let make_action = |icon_bytes: &'static [u8],
                       label: &'a str,
                       active: bool,
                       enabled: bool,
                       compact: bool,
                       msg: Message|
     -> Element<'a, Message> {
        let fg = if !enabled {
            with_alpha(theme.text_muted, 0.45)
        } else if active {
            theme.accent
        } else {
            theme.text_primary
        };
        let btn = if compact {
            button(
                container(icons::icon(icon_bytes, 14.0, fg))
                    .center_x(Length::Fill)
                    .center_y(Length::Fill),
            )
            .width(Length::Fixed(26.0))
            .height(Length::Fixed(26.0))
            .padding(0)
            .style(move |_t, status| theme.icon_button_style(active, false, status))
        } else {
            button(
                row![
                    icons::icon(icon_bytes, 13.0, fg),
                    ui_text(label)
                        .size(11)
                        .wrapping(text::Wrapping::None)
                        .color(fg),
                ]
                .spacing(4)
                .align_y(Vertical::Center),
            )
            .padding([4, 7])
            .style(move |_t, status| theme.icon_button_style(active, false, status))
        };
        if enabled {
            btn.on_press(msg).into()
        } else {
            btn.into()
        }
    };

    let left_items: Vec<Element<'a, Message>> = match mode {
        ArchiveBarMode::Full => vec![
            make_action(icons::FOLDER_UP, i18n.t("arc_up"), false, can_up, false, Message::ArchiveNavigateUp),
            make_action(mode_icon, mode_label, astate.flat_mode, true, false, Message::ArchiveToggleFlatMode),
            v_sep(theme),
            make_action(icons::PEEK, i18n.t("arc_peek_in_tab"), false, can_peek, false, Message::ArchivePeekActive),
            v_sep(theme),
            make_action(icons::EXTRACT, i18n.t("arc_extract_selected"), false, can_extract_selected, false, Message::ArchiveExtractSelected),
            make_action(icons::EXTRACT, i18n.t("arc_extract_all"), false, can_extract_all, false, Message::ArchiveExtractAll),
        ],
        ArchiveBarMode::CompactIcons => vec![
            make_action(icons::FOLDER_UP, i18n.t("arc_up"), false, can_up, true, Message::ArchiveNavigateUp),
            make_action(mode_icon, mode_label, astate.flat_mode, true, true, Message::ArchiveToggleFlatMode),
            v_sep(theme),
            make_action(icons::PEEK, i18n.t("arc_peek_in_tab"), false, can_peek, true, Message::ArchivePeekActive),
            v_sep(theme),
            make_action(icons::EXTRACT, i18n.t("arc_extract_selected"), false, can_extract_selected, true, Message::ArchiveExtractSelected),
            make_action(icons::EXTRACT, i18n.t("arc_extract_all"), false, can_extract_all, true, Message::ArchiveExtractAll),
        ],
        ArchiveBarMode::Overflow => vec![
            make_action(icons::FOLDER_UP, i18n.t("arc_up"), false, can_up, true, Message::ArchiveNavigateUp),
            make_action(icons::PEEK, i18n.t("arc_peek_in_tab"), false, can_peek, true, Message::ArchivePeekActive),
            v_sep(theme),
            make_action(icons::CHEVRON_DOWN, i18n.t("arc_more"), more_menu_open, true, false, Message::ArchiveToggleMoreMenu),
        ],
    };

    let compact_right = mode != ArchiveBarMode::Full;
    let right_items: Vec<Element<'a, Message>> = vec![
        make_action(
            icons::INSPECTOR,
            i18n.t("inspector"),
            inspector_open,
            true,
            compact_right,
            Message::ToggleInspector,
        ),
        icon_only_btn(
            icons::FULLSCREEN,
            false,
            theme,
            Message::ToggleFullscreenCanvas,
        ),
    ];

    let bar_items: Vec<Element<'a, Message>> = if i18n.is_rtl() {
        vec![
            row(right_items).spacing(3).align_y(Vertical::Center).into(),
            Space::with_width(Length::Fill).into(),
            row(left_items).spacing(3).align_y(Vertical::Center).into(),
        ]
    } else {
        vec![
            row(left_items).spacing(3).align_y(Vertical::Center).into(),
            Space::with_width(Length::Fill).into(),
            row(right_items).spacing(3).align_y(Vertical::Center).into(),
        ]
    };

    container(
        row(bar_items)
            .spacing(4)
            .align_y(Vertical::Center)
            .padding([0, 8])
            .height(Length::Fixed(CONTEXT_BAR_HEIGHT)),
    )
    .width(Length::Fill)
    .height(Length::Fixed(CONTEXT_BAR_HEIGHT))
    .clip(true)
    .style(move |_t| container::Style {
        background: Some(Background::Color(theme.tab_active_bg)),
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
    view_optional_engine_banner(
        i18n.t("magick_banner_title"),
        i18n.t("magick_banner_body"),
        Message::RetryActiveTabMagick,
        Message::DismissMagickBanner,
        theme,
        i18n,
    )
}

/// Optional `libmpv` Layer B video engine notice banner with actionable Retry + Dismiss.
pub fn view_libmpv_banner<'a>(theme: ViewerTheme, i18n: &'a I18n) -> Element<'a, Message> {
    view_optional_engine_banner(
        i18n.t("mpv_banner_title"),
        i18n.t("mpv_banner_body"),
        Message::RetryActiveTabMpv,
        Message::DismissMpvBanner,
        theme,
        i18n,
    )
}

/// Optional Layer B 3D engine banner (`assimp` | `blender`) with Retry + Dismiss.
pub fn view_model3d_backend_banner<'a>(
    backend: &str,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let (title, body) = match backend {
        "blender" => (
            i18n.t("m3d_blender_banner_title"),
            i18n.t("m3d_blender_banner_body"),
        ),
        _ => (
            i18n.t("m3d_assimp_banner_title"),
            i18n.t("m3d_assimp_banner_body"),
        ),
    };
    view_optional_engine_banner(
        title,
        body,
        Message::RetryActiveTabModel3DBackend,
        Message::DismissModel3DBanner,
        theme,
        i18n,
    )
}

/// Optional Layer B Document engine banner (`mupdf` | `djvulibre` | `ghostscript`) with Retry + Dismiss.
pub fn view_doc_backend_banner<'a>(
    backend: &str,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let (title, body) = match backend {
        "djvulibre" => (i18n.t("djvu_banner_title"), i18n.t("djvu_banner_body")),
        "ghostscript" => (i18n.t("gs_banner_title"), i18n.t("gs_banner_body")),
        _ => (i18n.t("mupdf_banner_title"), i18n.t("mupdf_banner_body")),
    };
    view_optional_engine_banner(
        title,
        body,
        Message::RetryActiveTabDocBackend,
        Message::DismissDocBanner,
        theme,
        i18n,
    )
}

fn view_optional_engine_banner<'a>(
    title: &'a str,
    body: &'a str,
    retry_msg: Message,
    dismiss_msg: Message,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let content = row![
        icons::icon(icons::ALERT, 16.0, theme.accent),
        column![
            ui_text(title).size(12).color(theme.text_primary),
            ui_text(body).size(11).color(theme.text_muted),
        ]
        .spacing(2)
        .width(Length::Fill),
        button(
            row![
                icons::icon(icons::RESET, 12.0, rgb8(255, 255, 255)),
                ui_text(i18n.t("magick_banner_retry")).size(11),
            ]
            .spacing(5)
            .align_y(Vertical::Center),
        )
        .padding([4, 10])
        .style(move |_t, status| theme.primary_button_style(status))
        .on_press(retry_msg),
        button(ui_text(i18n.t("magick_banner_dismiss")).size(11))
            .padding([4, 10])
            .style(move |_t, status| theme.secondary_button_style(status))
            .on_press(dismiss_msg),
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

/// Morphing 36px Video Context Bar (replaces the Image Context Bar when active tab is a Video).
/// Top-bar dropdown buttons (`Speed`, `Audio`, `Subtitles`, `Aspect`, `Deinterlace`) launch native
/// Win32 dark/light popup menus directly above the live video `HWND` with zero blackout!
#[allow(clippy::too_many_arguments)]
pub fn view_video_context_bar<'a>(
    vstate: &'a VideoTabState,
    inspector_open: bool,
    video_drawer_tab: VideoDrawerTab,
    ameba_ipc_active: bool,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let speed_label = if (vstate.speed - vstate.speed.round()).abs() < 0.01 {
        format!("{}x", vstate.speed.round() as u32)
    } else {
        let num = format!("{:.2}", vstate.speed);
        let trimmed = num.trim_end_matches('0').trim_end_matches('.');
        format!("{trimmed}x")
    };

    let speed_btn = pill_btn_owned(
        Some(icons::SPEED),
        speed_label,
        (vstate.speed - 1.0).abs() >= 0.01,
        theme,
        Message::VideoOpenMenu(VideoMenuKind::Speed),
    );
    let audio_btn = pill_btn(
        Some(icons::AUDIO_TRACK),
        i18n.t("video_audio"),
        false,
        theme,
        Message::VideoOpenMenu(VideoMenuKind::Audio),
    );
    let sub_btn = pill_btn(
        Some(icons::SUBTITLES),
        i18n.t("video_subtitles"),
        vstate.sub_track.is_some_and(|id| id > 0),
        theme,
        Message::VideoOpenMenu(VideoMenuKind::Subtitles),
    );

    let ab_label = match (vstate.ab_a, vstate.ab_b) {
        (None, _) => i18n.t("video_ab_set_a"),
        (Some(_), None) => i18n.t("video_ab_set_b"),
        (Some(_), Some(_)) => i18n.t("video_ab_clear"),
    };
    let ab_active = vstate.ab_a.is_some();
    let ab_btn = pill_btn(
        Some(icons::LOOP_ICON),
        ab_label,
        ab_active,
        theme,
        Message::VideoToggleAbLoop,
    );

    let step_group = row![
        icon_only_btn(icons::STEP_PREV, false, theme, Message::VideoFrameBackStep),
        icon_only_btn(icons::STEP_NEXT, false, theme, Message::VideoFrameStep),
    ]
    .spacing(2)
    .align_y(Vertical::Center);

    let aspect_label = match vstate.aspect_override {
        VideoAspectMode::Auto => i18n.t("video_aspect_auto"),
        VideoAspectMode::Ratio16x9 => "16:9",
        VideoAspectMode::Ratio4x3 => "4:3",
        VideoAspectMode::Ratio21x9 => "21:9",
        VideoAspectMode::Ratio1x1 => "1:1",
    };
    let aspect_btn = pill_btn(
        None,
        aspect_label,
        vstate.aspect_override != VideoAspectMode::Auto,
        theme,
        Message::VideoOpenMenu(VideoMenuKind::Aspect),
    );

    let deint_val = match vstate.deinterlace {
        DeinterlaceMode::Off => i18n.t("video_deint_off"),
        DeinterlaceMode::Auto => i18n.t("video_deint_auto"),
        DeinterlaceMode::On => i18n.t("video_deint_on"),
    };
    let deint_btn = pill_btn_owned(
        None,
        format!("{}: {}", i18n.t("video_deinterlace"), deint_val),
        vstate.deinterlace == DeinterlaceMode::On,
        theme,
        Message::VideoOpenMenu(VideoMenuKind::Deinterlace),
    );

    let transform_group = row![
        icon_only_btn(
            icons::ROTATE_RIGHT,
            vstate.rotate_deg != 0,
            theme,
            Message::VideoRotateCw,
        ),
        icon_only_btn(icons::FLIP_H, vstate.flip_h, theme, Message::VideoFlipH),
        icon_only_btn(icons::FLIP_V, vstate.flip_v, theme, Message::VideoFlipV),
        pill_btn(
            Some(icons::CAMERA),
            i18n.t("video_snapshot"),
            false,
            theme,
            Message::VideoSnapshot,
        ),
    ]
    .spacing(2)
    .align_y(Vertical::Center);

    // Fix 4: Mutually exclusive active highlights for Effects vs Inspector
    let effects_active = inspector_open && video_drawer_tab == VideoDrawerTab::EffectsSync;
    let inspector_active = inspector_open
        && matches!(
            video_drawer_tab,
            VideoDrawerTab::Info | VideoDrawerTab::Chapters
        );

    let mut right_items: Vec<Element<'a, Message>> = vec![
        pill_btn(
            Some(icons::SLIDERS),
            i18n.t("video_effects"),
            effects_active,
            theme,
            Message::VideoOpenEffectsDrawer,
        ),
        pill_btn(
            Some(icons::INSPECTOR),
            i18n.t("inspector"),
            inspector_active,
            theme,
            Message::VideoOpenInspectorDrawer,
        ),
    ];
    if ameba_ipc_active {
        right_items.push(pill_btn(
            Some(icons::CONVERTER),
            i18n.t("open_in_converter"),
            false,
            theme,
            Message::OpenInConverter,
        ));
    }
    right_items.push(icon_only_btn(
        icons::FULLSCREEN,
        false,
        theme,
        Message::ToggleFullscreenCanvas,
    ));
    let right_group = row(right_items).spacing(3).align_y(Vertical::Center);

    let bar_items: Vec<Element<'a, Message>> = if i18n.is_rtl() {
        vec![
            right_group.into(),
            Space::with_width(Length::Fill).into(),
            transform_group.into(),
            v_sep(theme),
            deint_btn,
            aspect_btn,
            v_sep(theme),
            step_group.into(),
            ab_btn,
            v_sep(theme),
            sub_btn,
            audio_btn,
            speed_btn,
        ]
    } else {
        vec![
            speed_btn,
            audio_btn,
            sub_btn,
            v_sep(theme),
            ab_btn,
            step_group.into(),
            v_sep(theme),
            aspect_btn,
            deint_btn,
            v_sep(theme),
            transform_group.into(),
            Space::with_width(Length::Fill).into(),
            right_group.into(),
        ]
    };

    container(
        row(bar_items)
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
    })
    .into()
}

/// Exclusive `(effects_active, inspector_active)` highlight state for Audio drawers.
pub fn audio_drawer_highlights(inspector_open: bool, tab: AudioDrawerTab) -> (bool, bool) {
    if !inspector_open {
        (false, false)
    } else if tab == AudioDrawerTab::EqLoudness {
        (true, false)
    } else {
        (false, true)
    }
}

/// Morphing 36px Audio Context Bar (`View`, `Channels`, `Speed`, `A-B Loop`, `Effects`,
/// `Inspector`, optional `Open in Converter`) with full Arabic RTL mirroring.
#[allow(clippy::too_many_arguments)]
pub fn view_audio_context_bar<'a>(
    astate: &'a AudioTabState,
    inspector_open: bool,
    audio_drawer_tab: AudioDrawerTab,
    ameba_ipc_active: bool,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let view_group = row![
        pill_btn(
            Some(icons::WAVEFORM),
            i18n.t("audio_view_waveform"),
            astate.view_mode == AudioViewMode::Waveform,
            theme,
            Message::AudioSetViewMode(AudioViewMode::Waveform),
        ),
        pill_btn(
            Some(icons::SPECTROGRAM),
            i18n.t("audio_view_spectrogram"),
            astate.view_mode == AudioViewMode::Spectrogram,
            theme,
            Message::AudioSetViewMode(AudioViewMode::Spectrogram),
        ),
        pill_btn(
            Some(icons::SPLIT_VIEW),
            i18n.t("audio_view_split"),
            astate.view_mode == AudioViewMode::Split,
            theme,
            Message::AudioSetViewMode(AudioViewMode::Split),
        ),
    ]
    .spacing(2)
    .align_y(Vertical::Center);

    let channel_group = row![
        pill_btn(
            None,
            i18n.t("audio_ch_stereo"),
            astate.channel_mode == AudioChannelMode::Stereo,
            theme,
            Message::AudioSetChannelMode(AudioChannelMode::Stereo),
        ),
        pill_btn(
            None,
            i18n.t("audio_ch_mono"),
            astate.channel_mode == AudioChannelMode::Mono,
            theme,
            Message::AudioSetChannelMode(AudioChannelMode::Mono),
        ),
    ]
    .spacing(2)
    .align_y(Vertical::Center);

    let speed_label = if (astate.speed - astate.speed.round()).abs() < 0.01 {
        format!("{}x", astate.speed.round() as u32)
    } else {
        let num = format!("{:.2}", astate.speed);
        let trimmed = num.trim_end_matches('0').trim_end_matches('.');
        format!("{trimmed}x")
    };
    let speed_btn = pill_btn_owned(
        Some(icons::SPEED),
        speed_label,
        (astate.speed - 1.0).abs() >= 0.01,
        theme,
        Message::AudioOpenSpeedMenu,
    );

    let ab_label = match (astate.ab_a, astate.ab_b) {
        (None, _) => i18n.t("video_ab_set_a"),
        (Some(_), None) => i18n.t("video_ab_set_b"),
        (Some(_), Some(_)) => i18n.t("video_ab_clear"),
    };
    let ab_btn = pill_btn(
        Some(icons::LOOP_ICON),
        ab_label,
        astate.ab_a.is_some(),
        theme,
        Message::AudioToggleAbLoop,
    );

    let (effects_active, inspector_active) =
        audio_drawer_highlights(inspector_open, audio_drawer_tab);

    let mut right_items: Vec<Element<'a, Message>> = vec![
        pill_btn(
            Some(icons::SLIDERS),
            i18n.t("video_effects"),
            effects_active,
            theme,
            Message::AudioOpenEffectsDrawer,
        ),
        pill_btn(
            Some(icons::INSPECTOR),
            i18n.t("inspector"),
            inspector_active,
            theme,
            Message::AudioOpenInspectorDrawer,
        ),
    ];
    if ameba_ipc_active {
        right_items.push(pill_btn(
            Some(icons::CONVERTER),
            i18n.t("open_in_converter"),
            false,
            theme,
            Message::OpenInConverter,
        ));
    }
    let right_group = row(right_items).spacing(3).align_y(Vertical::Center);

    let bar_items: Vec<Element<'a, Message>> = if i18n.is_rtl() {
        vec![
            right_group.into(),
            Space::with_width(Length::Fill).into(),
            ab_btn,
            speed_btn,
            v_sep(theme),
            channel_group.into(),
            v_sep(theme),
            view_group.into(),
        ]
    } else {
        vec![
            view_group.into(),
            v_sep(theme),
            channel_group.into(),
            v_sep(theme),
            speed_btn,
            ab_btn,
            Space::with_width(Length::Fill).into(),
            right_group.into(),
        ]
    };

    container(
        row(bar_items)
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
    })
    .into()
}

/// Morphing 36px Document Context Bar (Paginated PDF/EPUB/CBZ/XPS/DjVu/PS vs Structured Office).
#[allow(clippy::too_many_arguments)]
pub fn view_document_context_bar<'a>(
    dstate: &'a DocumentTabState,
    effective_zoom: f32,
    page_input: &'a str,
    inspector_open: bool,
    ameba_ipc_active: bool,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let is_office = dstate.format.is_office();

    let reading_theme_group = row![
        pill_btn(
            None,
            i18n.t("doc_theme_original"),
            dstate.reading_theme == DocumentReadingTheme::Original,
            theme,
            Message::DocSetReadingTheme(DocumentReadingTheme::Original),
        ),
        pill_btn(
            None,
            i18n.t("doc_theme_dark"),
            dstate.reading_theme == DocumentReadingTheme::Dark,
            theme,
            Message::DocSetReadingTheme(DocumentReadingTheme::Dark),
        ),
        pill_btn(
            Some(icons::SEPIA),
            i18n.t("doc_theme_sepia"),
            dstate.reading_theme == DocumentReadingTheme::Sepia,
            theme,
            Message::DocSetReadingTheme(DocumentReadingTheme::Sepia),
        ),
    ]
    .spacing(2)
    .align_y(Vertical::Center);

    let mut right_items: Vec<Element<'a, Message>> = vec![
        icon_only_btn(icons::SEARCH, false, theme, Message::DocFocusSearch),
        pill_btn(
            Some(icons::COPY_TEXT),
            i18n.t("doc_copy_text"),
            false,
            theme,
            Message::DocCopyPageText,
        ),
    ];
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

    let bar_items: Vec<Element<'a, Message>> = if is_office {
        let font_pct = format!("{}%", (dstate.font_scale * 100.0).round() as u32);
        let font_group = row![
            ui_text(i18n.t("doc_font_scale"))
                .size(11)
                .wrapping(text::Wrapping::None)
                .color(theme.text_muted),
            pill_btn(None, "-", false, theme, Message::DocFontScaleStep(-0.1)),
            container(
                ui_text(font_pct)
                    .size(11)
                    .wrapping(text::Wrapping::None)
                    .color(theme.text_primary),
            )
            .padding([0, 4]),
            pill_btn(None, "+", false, theme, Message::DocFontScaleStep(0.1)),
        ]
        .spacing(3)
        .align_y(Vertical::Center);

        if i18n.is_rtl() {
            vec![
                right_group.into(),
                Space::with_width(Length::Fill).into(),
                reading_theme_group.into(),
                v_sep(theme),
                font_group.into(),
            ]
        } else {
            vec![
                font_group.into(),
                v_sep(theme),
                reading_theme_group.into(),
                Space::with_width(Length::Fill).into(),
                right_group.into(),
            ]
        }
    } else {
        // Paginated Document Controls
        let total_pages = dstate.page_count.max(1);
        let page_jumper = row![
            icon_only_btn(icons::STEP_PREV, false, theme, Message::DocStepPage(-1)),
            text_input("1", page_input)
                .id(doc_page_input_id())
                .on_input(Message::DocPageInputChanged)
                .on_submit(Message::DocPageInputSubmit)
                .width(Length::Fixed(44.0))
                .padding([3, 6])
                .size(11)
                .style(move |_t, status| theme.text_input_style(status)),
            ui_text(format!("/ {total_pages}"))
                .size(11)
                .wrapping(text::Wrapping::None)
                .color(theme.text_muted),
            icon_only_btn(icons::STEP_NEXT, false, theme, Message::DocStepPage(1)),
        ]
        .spacing(3)
        .align_y(Vertical::Center);

        let zoom_pct = format!("{}%", (effective_zoom * 100.0).round() as u32);
        let zoom_group = row![
            pill_btn(
                None,
                i18n.t("doc_fit_width"),
                dstate.zoom_mode == DocumentZoomMode::FitWidth,
                theme,
                Message::DocSetZoomMode(DocumentZoomMode::FitWidth),
            ),
            pill_btn(
                None,
                i18n.t("doc_fit_page"),
                dstate.zoom_mode == DocumentZoomMode::FitPage,
                theme,
                Message::DocSetZoomMode(DocumentZoomMode::FitPage),
            ),
            pill_btn(
                None,
                i18n.t("zoom_100"),
                dstate.zoom_mode == DocumentZoomMode::Actual,
                theme,
                Message::DocSetZoomMode(DocumentZoomMode::Actual),
            ),
            pill_btn(None, "-", false, theme, Message::DocZoomStep(-0.15)),
            container(
                ui_text(zoom_pct)
                    .size(11)
                    .wrapping(text::Wrapping::None)
                    .color(theme.text_muted),
            )
            .padding([0, 3]),
            pill_btn(None, "+", false, theme, Message::DocZoomStep(0.15)),
        ]
        .spacing(2)
        .align_y(Vertical::Center);

        let mut layout_items: Vec<Element<'a, Message>> = vec![
            icon_only_btn(
                icons::CONTINUOUS,
                dstate.layout_mode == DocumentLayoutMode::Continuous,
                theme,
                Message::DocSetLayoutMode(DocumentLayoutMode::Continuous),
            ),
            icon_only_btn(
                icons::SINGLE_PAGE,
                dstate.layout_mode == DocumentLayoutMode::Single,
                theme,
                Message::DocSetLayoutMode(DocumentLayoutMode::Single),
            ),
            icon_only_btn(
                icons::SPREAD,
                dstate.layout_mode == DocumentLayoutMode::Spread,
                theme,
                Message::DocSetLayoutMode(DocumentLayoutMode::Spread),
            ),
        ];
        if dstate.layout_mode == DocumentLayoutMode::Spread {
            layout_items.push(pill_btn(
                None,
                i18n.t("doc_cover_offset"),
                dstate.cover_page_offset,
                theme,
                Message::DocToggleCoverOffset,
            ));
        }
        layout_items.push(pill_btn(
            None,
            i18n.t("doc_rtl_reading"),
            dstate.rtl_reading,
            theme,
            Message::DocToggleRtlReading,
        ));
        layout_items.push(icon_only_btn(
            icons::ROTATE_RIGHT,
            dstate.rotation_deg != 0,
            theme,
            Message::DocRotateCw,
        ));
        let layout_group = row(layout_items).spacing(2).align_y(Vertical::Center);

        if i18n.is_rtl() {
            vec![
                right_group.into(),
                Space::with_width(Length::Fill).into(),
                reading_theme_group.into(),
                v_sep(theme),
                layout_group.into(),
                v_sep(theme),
                zoom_group.into(),
                v_sep(theme),
                page_jumper.into(),
            ]
        } else {
            vec![
                page_jumper.into(),
                v_sep(theme),
                zoom_group.into(),
                v_sep(theme),
                layout_group.into(),
                v_sep(theme),
                reading_theme_group.into(),
                Space::with_width(Length::Fill).into(),
                right_group.into(),
            ]
        }
    };

    container(
        row(bar_items)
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
    })
    .into()
}

/// Morphing 36px Context Bar for 3D Model tabs.
#[allow(clippy::too_many_arguments)]
pub fn view_model3d_context_bar<'a>(
    mstate: &'a Model3DTabState,
    studio: &'a crate::state::Model3DStudioState,
    scene: Option<&'a Scene3D>,
    turntable_progress: Option<(u32, u32)>,
    inspector_open: bool,
    ameba_ipc_active: bool,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let is_channel_mode = MODEL3D_CHANNEL_MODES.contains(&mstate.shading_mode);
    let is_rigged = scene.is_some_and(|s| !s.skins.is_empty());

    let shading_group = row![
        pill_btn(
            None,
            i18n.t("m3d_shade_pbr"),
            mstate.shading_mode == ShadingMode::Pbr,
            theme,
            Message::Model3DSetShadingMode(ShadingMode::Pbr),
        ),
        pill_btn(
            None,
            i18n.t("m3d_shade_matcap"),
            mstate.shading_mode == ShadingMode::MatCap,
            theme,
            Message::Model3DSetShadingMode(ShadingMode::MatCap),
        ),
        pill_btn(
            None,
            i18n.t("m3d_shade_normals"),
            mstate.shading_mode == ShadingMode::Normals,
            theme,
            Message::Model3DSetShadingMode(ShadingMode::Normals),
        ),
        pill_btn(
            None,
            i18n.t("m3d_shade_uv"),
            mstate.shading_mode == ShadingMode::UvChecker,
            theme,
            Message::Model3DSetShadingMode(ShadingMode::UvChecker),
        ),
        pill_btn(
            Some(icons::CHEVRON_DOWN),
            i18n.t("m3d_channels"),
            is_channel_mode,
            theme,
            Message::Model3DOpenChannelsMenu,
        ),
    ]
    .spacing(2)
    .align_y(Vertical::Center);

    let mut overlay_items: Vec<Element<'a, Message>> = vec![
        pill_btn(
            Some(icons::WIREFRAME),
            i18n.t("m3d_wire"),
            mstate.wireframe,
            theme,
            Message::Model3DToggleWireframe,
        ),
        pill_btn(
            Some(icons::GRID),
            i18n.t("m3d_grid"),
            mstate.show_grid,
            theme,
            Message::Model3DToggleGrid,
        ),
        pill_btn(
            Some(icons::BBOX),
            i18n.t("m3d_bbox"),
            mstate.show_bbox,
            theme,
            Message::Model3DToggleBbox,
        ),
    ];
    if is_rigged {
        overlay_items.push(pill_btn(
            Some(icons::BONE),
            i18n.t("m3d_skeleton"),
            mstate.show_skeleton,
            theme,
            Message::Model3DToggleSkeleton,
        ));
    }
    let overlay_group = row(overlay_items).spacing(2).align_y(Vertical::Center);

    let axis_lbl = match mstate.up_axis {
        UpAxis::YUp => i18n.t("m3d_y_up"),
        UpAxis::ZUp => i18n.t("m3d_z_up"),
    };
    let proj_lbl = if mstate.orthographic {
        i18n.t("m3d_ortho")
    } else {
        i18n.t("m3d_persp")
    };

    let cam_group = row![
        pill_btn(
            None,
            proj_lbl,
            mstate.orthographic,
            theme,
            Message::Model3DToggleOrtho,
        ),
        pill_btn(
            Some(icons::AXIS),
            axis_lbl,
            mstate.up_axis == UpAxis::ZUp,
            theme,
            Message::Model3DToggleUpAxis,
        ),
        pill_btn(
            Some(icons::TURNTABLE),
            i18n.t("m3d_turntable"),
            mstate.turntable,
            theme,
            Message::Model3DToggleTurntable,
        ),
        pill_btn(
            Some(icons::SUN),
            i18n.t("m3d_lighting"),
            studio.show_skybox || studio.custom_hdri_name.is_some(),
            theme,
            Message::Model3DOpenLightingMenu,
        ),
        pill_btn(
            Some(icons::RULER),
            i18n.t("m3d_measure"),
            studio.measure_mode,
            theme,
            Message::Model3DToggleMeasureMode,
        ),
        pill_btn(
            Some(icons::VIDEO_EXPORT),
            i18n.t("m3d_export"),
            turntable_progress.is_some(),
            theme,
            Message::Model3DOpenExportMenu,
        ),
        icon_only_btn(icons::RESET, false, theme, Message::Model3DResetCamera),
    ]
    .spacing(2)
    .align_y(Vertical::Center);

    let mut right_items: Vec<Element<'a, Message>> = Vec::new();
    if let Some((done, total)) = turntable_progress {
        right_items.push(
            container(
                ui_text(ltr_isolate(&format!(
                    "{} {done}/{total}",
                    i18n.t("m3d_exporting_turntable")
                )))
                .size(10.5)
                .wrapping(text::Wrapping::None)
                .color(theme.accent),
            )
            .padding([3, 8])
            .style(move |_t| container::Style {
                background: Some(Background::Color(with_alpha(theme.accent, 0.14))),
                border: Border {
                    color: with_alpha(theme.accent, 0.45),
                    width: 1.0,
                    radius: 5.0.into(),
                },
                ..Default::default()
            })
            .into(),
        );
    } else if studio.hdri_loading {
        right_items.push(
            container(
                ui_text(i18n.t("m3d_hdri_loading"))
                    .size(10.5)
                    .wrapping(text::Wrapping::None)
                    .color(theme.accent),
            )
            .padding([3, 8])
            .style(move |_t| container::Style {
                background: Some(Background::Color(with_alpha(theme.accent, 0.14))),
                border: Border {
                    color: with_alpha(theme.accent, 0.45),
                    width: 1.0,
                    radius: 5.0.into(),
                },
                ..Default::default()
            })
            .into(),
        );
    }
    right_items.push(icon_only_btn(
        icons::INSPECTOR,
        inspector_open,
        theme,
        Message::ToggleInspector,
    ));
    if ameba_ipc_active {
        right_items.push(pill_btn(
            Some(icons::CONVERTER),
            i18n.t("open_in_converter"),
            false,
            theme,
            Message::OpenInConverter,
        ));
    }
    right_items.push(icon_only_btn(
        icons::FULLSCREEN,
        false,
        theme,
        Message::ToggleFullscreenCanvas,
    ));

    let bar_items: Vec<Element<'a, Message>> = if i18n.is_rtl() {
        vec![
            row(right_items).spacing(3).align_y(Vertical::Center).into(),
            Space::with_width(Length::Fill).into(),
            cam_group.into(),
            v_sep(theme),
            overlay_group.into(),
            v_sep(theme),
            shading_group.into(),
        ]
    } else {
        vec![
            shading_group.into(),
            v_sep(theme),
            overlay_group.into(),
            v_sep(theme),
            cam_group.into(),
            Space::with_width(Length::Fill).into(),
            row(right_items).spacing(3).align_y(Vertical::Center).into(),
        ]
    };

    container(
        row(bar_items)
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
    })
    .into()
}

/// Morphing 36px Context Bar for Data, Spreadsheet, Database & Code tabs.
#[allow(clippy::too_many_arguments)]
pub fn view_data_code_context_bar<'a>(
    dstate: &'a DataCodeTabState,
    loaded: Option<&'a DataCodeLoadResult>,
    inspector_open: bool,
    ameba_ipc_active: bool,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let fmt = dstate.format;
    let is_md_or_rtf = fmt.is_markdown() || fmt == DataCodeFormat::Rtf;
    let is_tree = fmt.is_tree_format();
    let is_tabular = fmt.is_tabular();
    let is_sqlite = fmt.is_sqlite();
    let can_pretty = matches!(
        fmt,
        DataCodeFormat::Json
            | DataCodeFormat::Jsonc
            | DataCodeFormat::Json5
            | DataCodeFormat::Xml
    );

    // Format / language pill
    let fmt_badge = container(
        ui_text(ltr_isolate(fmt.display_name()))
            .size(11)
            .wrapping(text::Wrapping::None)
            .color(theme.accent),
    )
    .padding([3, 7])
    .style(move |_t| container::Style {
        background: Some(Background::Color(with_alpha(theme.accent, 0.14))),
        border: Border {
            color: with_alpha(theme.accent, 0.4),
            width: 1.0,
            radius: 5.0.into(),
        },
        ..Default::default()
    });

    let mut left_items: Vec<Element<'a, Message>> = vec![fmt_badge.into()];

    if is_tabular {
        // Table | Raw (or Table | Schema for SQLite)
        left_items.push(v_sep(theme));
        left_items.push(pill_btn(
            Some(icons::TABLE),
            i18n.t("dc_mode_table"),
            dstate.view_mode == DataCodeViewMode::Primary,
            theme,
            Message::DataCodeSetViewMode(DataCodeViewMode::Primary),
        ));
        if is_sqlite {
            left_items.push(pill_btn(
                Some(icons::DATABASE),
                i18n.t("dc_mode_schema"),
                dstate.view_mode == DataCodeViewMode::Schema,
                theme,
                Message::DataCodeSetViewMode(DataCodeViewMode::Schema),
            ));
        } else {
            left_items.push(pill_btn(
                Some(icons::CODE),
                i18n.t("dc_mode_raw"),
                dstate.view_mode == DataCodeViewMode::Raw,
                theme,
                Message::DataCodeSetViewMode(DataCodeViewMode::Raw),
            ));
        }

        // Sheet / Table selector menu trigger + Rows x Cols pill + Filter...
        if let Some(data) = loaded {
            let sheet_count = if is_sqlite {
                data.sqlite_info.as_ref().map(|s| s.tables.len()).unwrap_or(data.sheets.len())
            } else {
                data.sheets.len()
            };
            if sheet_count > 0 {
                let active_name = dstate
                    .selected_sheet_or_table
                    .as_deref()
                    .or_else(|| data.outline.first().map(|o| o.title.as_str()))
                    .unwrap_or("Sheet1");
                left_items.push(v_sep(theme));
                left_items.push(pill_btn_owned(
                    Some(if is_sqlite { icons::DATABASE } else { icons::CHEVRON_DOWN }),
                    ltr_isolate(active_name),
                    false,
                    theme,
                    Message::DataCodeOpenSheetMenu,
                ));
            }
            if !data.sheets.is_empty() {
                let sh = resolve_active_sheet(data, dstate.selected_sheet_or_table.as_deref());
                left_items.push(
                    container(
                        ui_text(ltr_isolate(&format!("{} x {}", sh.total_rows, sh.headers.len())))
                            .size(11)
                            .wrapping(text::Wrapping::None)
                            .color(theme.text_muted),
                    )
                    .padding([0, 4])
                    .into(),
                );
            }
        }

        left_items.push(v_sep(theme));
        left_items.push(
            text_input(i18n.t("dc_filter_placeholder"), &dstate.filter_query)
                .on_input(Message::DataCodeFilterChanged)
                .width(Length::Fixed(140.0))
                .padding([3, 8])
                .size(11)
                .style(move |_t, status| theme.text_input_style(status))
                .into(),
        );
        left_items.push(pill_btn(
            Some(icons::COPY),
            i18n.t("dc_copy_cell"),
            false,
            theme,
            Message::DataCodeCopyCell,
        ));
    } else if is_tree {
        left_items.push(v_sep(theme));
        left_items.push(pill_btn(
            Some(icons::TREE),
            i18n.t("dc_mode_tree"),
            dstate.view_mode == DataCodeViewMode::Primary,
            theme,
            Message::DataCodeSetViewMode(DataCodeViewMode::Primary),
        ));
        left_items.push(pill_btn(
            Some(icons::CODE),
            i18n.t("dc_mode_raw"),
            dstate.view_mode == DataCodeViewMode::Raw,
            theme,
            Message::DataCodeSetViewMode(DataCodeViewMode::Raw),
        ));
        left_items.push(v_sep(theme));
        left_items.push(pill_btn(
            None,
            i18n.t("dc_expand_all"),
            false,
            theme,
            Message::DataCodeExpandAll,
        ));
        left_items.push(pill_btn(
            None,
            i18n.t("dc_collapse_all"),
            false,
            theme,
            Message::DataCodeCollapseAll,
        ));
        if can_pretty {
            left_items.push(pill_btn(
                Some(icons::COPY_TEXT),
                i18n.t("dc_pretty_copy"),
                false,
                theme,
                Message::DataCodeCopyPretty,
            ));
        } else {
            left_items.push(pill_btn(
                Some(icons::COPY),
                i18n.t("dc_copy_all"),
                false,
                theme,
                Message::DataCodeCopyAll,
            ));
        }
    } else if is_md_or_rtf {
        left_items.push(v_sep(theme));
        left_items.push(pill_btn(
            Some(icons::MARKDOWN),
            i18n.t("dc_mode_rendered"),
            dstate.view_mode == DataCodeViewMode::Primary,
            theme,
            Message::DataCodeSetViewMode(DataCodeViewMode::Primary),
        ));
        left_items.push(pill_btn(
            Some(icons::CODE),
            i18n.t("dc_mode_raw"),
            dstate.view_mode == DataCodeViewMode::Raw,
            theme,
            Message::DataCodeSetViewMode(DataCodeViewMode::Raw),
        ));
        left_items.push(v_sep(theme));
        left_items.push(pill_btn(
            None,
            "A-",
            false,
            theme,
            Message::DataCodeFontScaleStep(-0.1),
        ));
        left_items.push(
            container(
                ui_text(ltr_isolate(&format!(
                    "{}%",
                    (dstate.font_scale * 100.0).round() as u32
                )))
                .size(11)
                .wrapping(text::Wrapping::None)
                .color(theme.text_muted),
            )
            .padding([0, 3])
            .into(),
        );
        left_items.push(pill_btn(
            None,
            "A+",
            false,
            theme,
            Message::DataCodeFontScaleStep(0.1),
        ));
        left_items.push(pill_btn(
            Some(icons::COPY),
            i18n.t("dc_copy"),
            false,
            theme,
            Message::DataCodeCopyAll,
        ));
    } else {
        // Code / Text mode
        left_items.push(v_sep(theme));
        left_items.push(pill_btn(
            Some(icons::WRAP),
            i18n.t("dc_wrap"),
            dstate.wrap_lines,
            theme,
            Message::DataCodeToggleWrap,
        ));
        left_items.push(pill_btn(
            None,
            "A-",
            false,
            theme,
            Message::DataCodeFontScaleStep(-0.1),
        ));
        left_items.push(
            container(
                ui_text(ltr_isolate(&format!(
                    "{}%",
                    (dstate.font_scale * 100.0).round() as u32
                )))
                .size(11)
                .wrapping(text::Wrapping::None)
                .color(theme.text_muted),
            )
            .padding([0, 3])
            .into(),
        );
        left_items.push(pill_btn(
            None,
            "A+",
            false,
            theme,
            Message::DataCodeFontScaleStep(0.1),
        ));
        if can_pretty {
            left_items.push(pill_btn(
                Some(icons::CODE),
                i18n.t("dc_format"),
                false,
                theme,
                Message::DataCodeFormatPretty,
            ));
        }
        left_items.push(v_sep(theme));
        left_items.push(
            text_input(i18n.t("dc_goto_line"), &dstate.go_to_line_input)
                .id(data_code_goto_line_input_id())
                .on_input(Message::DataCodeGoToLineChanged)
                .on_submit(Message::DataCodeGoToLineSubmit)
                .width(Length::Fixed(64.0))
                .padding([3, 6])
                .size(11)
                .style(move |_t, status| theme.text_input_style(status))
                .into(),
        );
        left_items.push(pill_btn(
            Some(icons::COPY),
            i18n.t("dc_copy_all"),
            false,
            theme,
            Message::DataCodeCopyAll,
        ));
    }

    // Right utility group (Search, Inspector, Converter, Fullscreen)
    let mut right_items: Vec<Element<'a, Message>> = vec![
        icon_only_btn(icons::SEARCH, false, theme, Message::GlobalFind),
        icon_only_btn(
            icons::INSPECTOR,
            inspector_open,
            theme,
            Message::ToggleInspector,
        ),
    ];
    if ameba_ipc_active {
        right_items.push(pill_btn(
            Some(icons::CONVERTER),
            i18n.t("open_in_converter"),
            false,
            theme,
            Message::OpenInConverter,
        ));
    }
    right_items.push(icon_only_btn(
        icons::FULLSCREEN,
        false,
        theme,
        Message::ToggleFullscreenCanvas,
    ));

    let bar_items: Vec<Element<'a, Message>> = if i18n.is_rtl() {
        vec![
            row(right_items).spacing(3).align_y(Vertical::Center).into(),
            Space::with_width(Length::Fill).into(),
            row(left_items).spacing(3).align_y(Vertical::Center).into(),
        ]
    } else {
        vec![
            row(left_items).spacing(3).align_y(Vertical::Center).into(),
            Space::with_width(Length::Fill).into(),
            row(right_items).spacing(3).align_y(Vertical::Center).into(),
        ]
    };

    container(
        row(bar_items)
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
    })
    .into()
}

fn pill_btn_owned<'a>(
    svg_bytes: Option<&'static [u8]>,
    label: String,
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
    parts.push(
        ui_text(label)
            .size(11)
            .wrapping(text::Wrapping::None)
            .color(fg)
            .into(),
    );

    button(row(parts).spacing(4).align_y(Vertical::Center))
        .padding([4, 7])
        .style(move |_t, status| theme.icon_button_style(active, false, status))
        .on_press(msg)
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
            ui_text(format!(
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
            ui_text(format!(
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
    parts.push(ui_text(label).size(11).color(fg).into());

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

/// Morphing 36px Font Studio context bar (`Waterfall | Specimen | Glyphs | Anatomy`,
/// collection Face picker, `A- / Size / A+`, `Guides`, `Points` in Anatomy, `Inspector`, `Fullscreen`).
pub fn view_font_context_bar<'a>(
    fstate: &'a FontTabState,
    inspector_open: bool,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let modes = [
        (FontViewMode::Waterfall, i18n.t("font_mode_waterfall")),
        (FontViewMode::Specimen, i18n.t("font_mode_specimen")),
        (FontViewMode::Glyphs, i18n.t("font_mode_glyphs")),
        (FontViewMode::Anatomy, i18n.t("font_mode_anatomy")),
    ];
    let mut mode_items: Vec<Element<'a, Message>> = Vec::with_capacity(modes.len());
    for (mode, label) in modes {
        mode_items.push(pill_btn(
            None,
            label,
            fstate.view_mode == mode,
            theme,
            Message::FontSetViewMode(mode),
        ));
    }
    let mode_group = row(mode_items).spacing(2).align_y(Vertical::Center);

    let mut left_items: Vec<Element<'a, Message>> = vec![mode_group.into()];

    if let Some(doc) = fstate.doc.as_ref() {
        if doc.face_count > 1 && !doc.face_names.is_empty() {
            left_items.push(v_sep(theme));
            left_items.push(
                ui_text(i18n.t("font_face"))
                    .size(11)
                    .wrapping(text::Wrapping::None)
                    .color(theme.text_muted)
                    .into(),
            );
            let options: Vec<String> = doc.face_names.clone();
            let selected = options.get(fstate.active_face_index).cloned();
            let names_for_cb = options.clone();
            left_items.push(
                pick_list(options, selected, move |picked| {
                    let idx = names_for_cb
                        .iter()
                        .position(|n| n == &picked)
                        .unwrap_or(0);
                    Message::FontSelectFace(idx)
                })
                .text_size(11)
                .padding([3, 8])
                .into(),
            );
        }
    }

    left_items.push(v_sep(theme));
    let size_group = row![
        pill_btn(None, "A-", false, theme, Message::FontStepSpecimenSize(-4.0)),
        container(
            ui_text(ltr_isolate(&format!(
                "{} px",
                fstate.specimen_size_px.round() as u32
            )))
            .size(11)
            .wrapping(text::Wrapping::None)
            .color(theme.text_primary),
        )
        .padding([0, 4]),
        pill_btn(None, "A+", false, theme, Message::FontStepSpecimenSize(4.0)),
    ]
    .spacing(2)
    .align_y(Vertical::Center);
    left_items.push(size_group.into());

    left_items.push(v_sep(theme));
    left_items.push(pill_btn(
        None,
        i18n.t("font_guides"),
        fstate.show_metrics,
        theme,
        Message::FontToggleGuides,
    ));
    if fstate.view_mode == FontViewMode::Anatomy {
        left_items.push(pill_btn(
            None,
            i18n.t("font_points"),
            fstate.show_control_points,
            theme,
            Message::FontToggleControlPoints,
        ));
    }

    let right_group = row![
        pill_btn(
            Some(icons::INSPECTOR),
            i18n.t("inspector"),
            inspector_open,
            theme,
            Message::ToggleInspector,
        ),
        icon_only_btn(
            icons::FULLSCREEN,
            false,
            theme,
            Message::ToggleFullscreenCanvas,
        ),
    ]
    .spacing(3)
    .align_y(Vertical::Center);

    let bar_items: Vec<Element<'a, Message>> = if i18n.is_rtl() {
        vec![
            right_group.into(),
            Space::with_width(Length::Fill).into(),
            row(left_items).spacing(4).align_y(Vertical::Center).into(),
        ]
    } else {
        vec![
            row(left_items).spacing(4).align_y(Vertical::Center).into(),
            Space::with_width(Length::Fill).into(),
            right_group.into(),
        ]
    };

    container(
        row(bar_items)
            .spacing(4)
            .align_y(Vertical::Center)
            .padding([0, 8])
            .height(Length::Fixed(CONTEXT_BAR_HEIGHT)),
    )
    .width(Length::Fill)
    .height(Length::Fixed(CONTEXT_BAR_HEIGHT))
    .clip(true)
    .style(move |_t| container::Style {
        background: Some(Background::Color(theme.tab_active_bg)),
        border: Border {
            color: theme.border,
            width: 1.0,
            radius: 0.0.into(),
        },
        ..Default::default()
    })
    .into()
}

/// Morphing 36px Photometric Studio context bar (`Split | Polar | Wall Wash`,
/// `Linear | Log`, `C-Plane` readout/step, `Inspector`, `Fullscreen`).
pub fn view_photometric_context_bar<'a>(
    pstate: &'a PhotometricTabState,
    log_scale: bool,
    inspector_open: bool,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let modes = [
        (PhotometricViewMode::Split, i18n.t("ies_mode_split")),
        (PhotometricViewMode::Polar, i18n.t("ies_mode_polar")),
        (PhotometricViewMode::WallWash, i18n.t("ies_mode_wall_wash")),
    ];
    let mut mode_items: Vec<Element<'a, Message>> = Vec::with_capacity(modes.len());
    for (mode, label) in modes {
        mode_items.push(pill_btn(
            None,
            label,
            pstate.view_mode == mode,
            theme,
            Message::PhotometricSetViewMode(mode),
        ));
    }

    let scale_group = row![
        pill_btn(
            None,
            i18n.t("ies_scale_linear"),
            !log_scale,
            theme,
            Message::PhotometricToggleLogScale,
        ),
        pill_btn(
            None,
            i18n.t("ies_scale_log"),
            log_scale,
            theme,
            Message::PhotometricToggleLogScale,
        ),
    ]
    .spacing(2)
    .align_y(Vertical::Center);

    let c_plane_lbl = ltr_isolate(&format!(
        "{} {}°",
        i18n.t("ies_c_plane"),
        pstate.active_h_angle.round() as i32
    ));
    let plane_group = row![
        icon_only_btn(
            icons::STEP_PREV,
            false,
            theme,
            Message::PhotometricStepCPlane(-15.0),
        ),
        container(
            ui_text(c_plane_lbl)
                .size(11)
                .wrapping(text::Wrapping::None)
                .color(theme.text_primary),
        )
        .padding([0, 4]),
        icon_only_btn(
            icons::STEP_NEXT,
            false,
            theme,
            Message::PhotometricStepCPlane(15.0),
        ),
    ]
    .spacing(2)
    .align_y(Vertical::Center);

    let left_group = row![
        row(mode_items).spacing(2).align_y(Vertical::Center),
        v_sep(theme),
        scale_group,
        v_sep(theme),
        plane_group,
    ]
    .spacing(4)
    .align_y(Vertical::Center);

    let right_group = row![
        pill_btn(
            Some(icons::INSPECTOR),
            i18n.t("inspector"),
            inspector_open,
            theme,
            Message::ToggleInspector,
        ),
        icon_only_btn(
            icons::FULLSCREEN,
            false,
            theme,
            Message::ToggleFullscreenCanvas,
        ),
    ]
    .spacing(3)
    .align_y(Vertical::Center);

    let bar_items: Vec<Element<'a, Message>> = if i18n.is_rtl() {
        vec![
            right_group.into(),
            Space::with_width(Length::Fill).into(),
            left_group.into(),
        ]
    } else {
        vec![
            left_group.into(),
            Space::with_width(Length::Fill).into(),
            right_group.into(),
        ]
    };

    container(
        row(bar_items)
            .spacing(4)
            .align_y(Vertical::Center)
            .padding([0, 8])
            .height(Length::Fixed(CONTEXT_BAR_HEIGHT)),
    )
    .width(Length::Fill)
    .height(Length::Fixed(CONTEXT_BAR_HEIGHT))
    .clip(true)
    .style(move |_t| container::Style {
        background: Some(Background::Color(theme.tab_active_bg)),
        border: Border {
            color: theme.border,
            width: 1.0,
            radius: 0.0.into(),
        },
        ..Default::default()
    })
    .into()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn audio_drawer_effects_and_inspector_highlights_are_mutually_exclusive() {
        assert_eq!(
            audio_drawer_highlights(false, AudioDrawerTab::EqLoudness),
            (false, false)
        );
        assert_eq!(
            audio_drawer_highlights(false, AudioDrawerTab::InfoTags),
            (false, false)
        );
        assert_eq!(
            audio_drawer_highlights(true, AudioDrawerTab::EqLoudness),
            (true, false)
        );
        assert_eq!(
            audio_drawer_highlights(true, AudioDrawerTab::InfoTags),
            (false, true)
        );
        assert_eq!(
            audio_drawer_highlights(true, AudioDrawerTab::LyricsCues),
            (false, true)
        );
    }

    #[test]
    fn archive_context_bar_collapses_cleanly_at_narrow_widths() {
        assert_eq!(archive_context_bar_mode(1280.0), ArchiveBarMode::Full);
        assert_eq!(archive_context_bar_mode(960.0), ArchiveBarMode::Full);
        assert_eq!(archive_context_bar_mode(959.0), ArchiveBarMode::CompactIcons);
        assert_eq!(archive_context_bar_mode(680.0), ArchiveBarMode::CompactIcons);
        assert_eq!(archive_context_bar_mode(679.0), ArchiveBarMode::Overflow);
        assert_eq!(archive_context_bar_mode(640.0), ArchiveBarMode::Overflow);
    }
}
