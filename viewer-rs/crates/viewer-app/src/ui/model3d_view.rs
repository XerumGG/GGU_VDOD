use std::sync::Arc;

use iced::alignment::{Horizontal, Vertical};
use iced::widget::{button, column, container, row, slider, stack, text, Space};
use iced::{Background, Border, Element, Length, Padding, Shadow};
use viewer_core::{Model3DTabState, Scene3D, TabId};

use crate::i18n::{ltr_isolate, I18n};
use crate::icons;
use crate::message::Message;
use crate::state::TabEntry;
use crate::theme::{rgb8, ui_text, with_alpha, ViewerTheme};
use crate::ui::model3d_gpu::{view_model3d_shader, Model3DProgram, SnapshotSlot};

/// Main 3D Model viewport: shows loading/error states, the live native `wgpu` PBR shader canvas,
/// and the auto-appearing floating bottom animation bar (ONLY when `!scene.animations.is_empty()`).
#[allow(clippy::too_many_arguments)]
pub fn view_model3d_canvas<'a>(
    entry: &'a TabEntry,
    mstate: &'a Model3DTabState,
    scene: Option<&'a Arc<Scene3D>>,
    scene_generation: u64,
    morph_revision: u64,
    live_tab_ids: Vec<TabId>,
    snapshot_request_id: u64,
    snapshot_slot: SnapshotSlot,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    if entry.model3d_loading && scene.is_none() {
        return container(
            row![
                icons::icon(icons::CUBE, 18.0, theme.accent),
                ui_text(i18n.t("m3d_loading"))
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
        if scene.is_none() {
            return container(
                column![
                    icons::icon(icons::ALERT, 32.0, theme.danger),
                    ui_text(i18n.t("m3d_load_failed"))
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

    let Some(scene_arc) = scene else {
        return container(Space::new(Length::Fill, Length::Fill))
            .width(Length::Fill)
            .height(Length::Fill)
            .style(move |_t| theme.surface_style())
            .into();
    };

    let program = Model3DProgram {
        tab_id: entry.meta.id,
        scene_generation,
        scene: Arc::clone(scene_arc),
        state: mstate.clone(),
        morph_revision,
        live_tab_ids,
        theme,
        snapshot_request_id,
        snapshot_slot,
    };

    let mut layers: Vec<Element<'a, Message>> = vec![view_model3d_shader(program)];

    // Subtle warning strip if loader emitted warnings (e.g. missing external texture)
    if let Some(first_warn) = scene_arc.warnings.first() {
        layers.push(
            container(
                container(
                    row![
                        icons::icon(icons::ALERT, 12.0, rgb8(245, 158, 11)),
                        ui_text(ltr_isolate(first_warn))
                            .size(10)
                            .wrapping(text::Wrapping::None)
                            .color(theme.text_primary),
                    ]
                    .spacing(6)
                    .align_y(Vertical::Center),
                )
                .padding([4, 10])
                .style(move |_t| container::Style {
                    background: Some(Background::Color(with_alpha(theme.tab_active_bg, 0.88))),
                    border: Border {
                        color: with_alpha(rgb8(245, 158, 11), 0.5),
                        width: 1.0,
                        radius: 6.0.into(),
                    },
                    ..Default::default()
                }),
            )
            .width(Length::Fill)
            .height(Length::Fill)
            .align_x(Horizontal::Left)
            .align_y(Vertical::Top)
            .padding(10)
            .into(),
        );
    }

    // Floating Bottom Animation Bar (ONLY when scene has animations)
    if !scene_arc.animations.is_empty() {
        layers.push(view_animation_bar(scene_arc, mstate, theme, i18n));
    }

    stack(layers)
        .width(Length::Fill)
        .height(Length::Fill)
        .into()
}

fn view_animation_bar<'a>(
    scene: &'a Scene3D,
    mstate: &'a Model3DTabState,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let active_idx = mstate.anim_clip.unwrap_or(0).min(scene.animations.len() - 1);
    let clip = &scene.animations[active_idx];
    let dur = clip.duration_sec.max(0.001);
    let cur_t = mstate.anim_time.clamp(0.0, dur);

    let clip_btn = button(
        row![
            ui_text(ltr_isolate(&clip.name))
                .size(11)
                .wrapping(text::Wrapping::None)
                .color(theme.text_primary),
            icons::icon(icons::CHEVRON_DOWN, 11.0, theme.text_muted),
        ]
        .spacing(5)
        .align_y(Vertical::Center),
    )
    .padding([4, 8])
    .style(move |_t, status| theme.icon_button_style(false, false, status))
    .on_press(Message::Model3DOpenClipMenu);

    let play_btn = button(
        container(icons::icon(
            if mstate.anim_playing {
                icons::PAUSE
            } else {
                icons::PLAY
            },
            13.0,
            if mstate.anim_playing {
                theme.accent
            } else {
                theme.text_primary
            },
        ))
        .center_x(Length::Fill)
        .center_y(Length::Fill),
    )
    .width(Length::Fixed(26.0))
    .height(Length::Fixed(26.0))
    .padding(0)
    .style(move |_t, status| theme.icon_button_style(mstate.anim_playing, false, status))
    .on_press(Message::Model3DToggleAnimPlay);

    let step_prev = button(
        container(icons::icon(icons::STEP_PREV, 12.0, theme.text_primary))
            .center_x(Length::Fill)
            .center_y(Length::Fill),
    )
    .width(Length::Fixed(24.0))
    .height(Length::Fixed(24.0))
    .padding(0)
    .style(move |_t, status| theme.icon_button_style(false, false, status))
    .on_press(Message::Model3DStepAnim(-1.0 / 30.0));

    let step_next = button(
        container(icons::icon(icons::STEP_NEXT, 12.0, theme.text_primary))
            .center_x(Length::Fill)
            .center_y(Length::Fill),
    )
    .width(Length::Fixed(24.0))
    .height(Length::Fixed(24.0))
    .padding(0)
    .style(move |_t, status| theme.icon_button_style(false, false, status))
    .on_press(Message::Model3DStepAnim(1.0 / 30.0));

    let scrub = slider(0.0..=dur, cur_t, Message::Model3DSeekAnim)
        .step((dur / 240.0).max(0.005))
        .width(Length::Fixed(180.0));

    let time_label = ui_text(ltr_isolate(&format!("{cur_t:.2}s / {dur:.2}s")))
        .size(11)
        .wrapping(text::Wrapping::None)
        .color(theme.text_muted);

    let loop_btn = button(
        container(icons::icon(
            icons::LOOP_ICON,
            13.0,
            if mstate.anim_loop {
                theme.accent
            } else {
                theme.text_muted
            },
        ))
        .center_x(Length::Fill)
        .center_y(Length::Fill),
    )
    .width(Length::Fixed(24.0))
    .height(Length::Fixed(24.0))
    .padding(0)
    .style(move |_t, status| theme.icon_button_style(mstate.anim_loop, false, status))
    .on_press(Message::Model3DToggleAnimLoop);

    let speed_lbl = if (mstate.anim_speed - mstate.anim_speed.round()).abs() < 0.01 {
        format!("{}x", mstate.anim_speed.round() as u32)
    } else {
        format!("{:.2}x", mstate.anim_speed).replace(".50x", ".5x")
    };
    let speed_btn = button(
        ui_text(ltr_isolate(&speed_lbl))
            .size(11)
            .wrapping(text::Wrapping::None)
            .color(theme.text_primary),
    )
    .padding([4, 7])
    .style(move |_t, status| theme.icon_button_style(false, false, status))
    .on_press(Message::Model3DCycleAnimSpeed);

    let _ = i18n;
    let pill = container(
        row![
            clip_btn,
            play_btn,
            step_prev,
            scrub,
            step_next,
            time_label,
            loop_btn,
            speed_btn,
        ]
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
        .into()
}
