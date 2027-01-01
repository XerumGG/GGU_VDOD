use iced::alignment::Vertical;
use iced::event;
use iced::mouse;
use iced::widget::canvas::{self, Frame, Geometry, Path, Stroke};
use iced::widget::{button, column, container, row, slider, text, Canvas};
use iced::{Background, Border, Element, Length, Point, Rectangle, Renderer, Size, Theme};
use viewer_core::{AudioTabState, VideoLoopMode};

use crate::i18n::I18n;
use crate::icons;
use crate::message::Message;
use crate::state::format_audio_timecode;
use crate::theme::{rgb8, ui_text, with_alpha, ViewerTheme};

pub const AUDIO_TRANSPORT_BAR_HEIGHT: f32 = 52.0;

/// Bottom 52px unified audio transport bar matching the polish of `video_transport.rs`,
/// with `MM:SS.ms / MM:SS.ms` clickable remaining-time readout, A-B/bookmark scrubber,
/// `0-150%` volume boost slider, and Loop mode cycling.
#[allow(clippy::too_many_arguments)]
pub fn view_audio_transport<'a>(
    astate: &'a AudioTabState,
    show_remaining: bool,
    transport_hover: Option<f64>,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let play_btn = icon_btn(
        if astate.paused {
            icons::PLAY
        } else {
            icons::PAUSE
        },
        !astate.paused,
        theme,
        Message::AudioTogglePause,
    );
    let skip_back_btn = icon_btn(
        icons::STEP_PREV,
        false,
        theme,
        Message::AudioSeekRelative(-5.0),
    );
    let skip_fwd_btn = icon_btn(
        icons::STEP_NEXT,
        false,
        theme,
        Message::AudioSeekRelative(5.0),
    );

    let left_row = row![play_btn, skip_back_btn, skip_fwd_btn]
        .spacing(3)
        .align_y(Vertical::Center);

    let scrubber = Canvas::new(AudioScrubber {
        position_sec: astate.position_sec,
        duration_sec: astate.duration_sec,
        ab_a: astate.ab_a,
        ab_b: astate.ab_b,
        bookmarks: astate.bookmarks.clone(),
        theme,
    })
    .width(Length::Fill)
    .height(Length::Fixed(24.0));

    let scrubber_col: Element<'a, Message> = if let Some(sec) = transport_hover {
        column![
            ui_text(format_audio_timecode(sec))
                .size(10)
                .wrapping(text::Wrapping::None)
                .color(theme.accent),
            scrubber,
        ]
        .spacing(1)
        .width(Length::Fill)
        .into()
    } else {
        container(scrubber)
            .width(Length::Fill)
            .align_y(Vertical::Center)
            .into()
    };

    // Clickable MM:SS.ms / MM:SS.ms (click toggles remaining -MM:SS.ms)
    let left_tc = if show_remaining && astate.duration_sec > 0.0 {
        let rem = (astate.duration_sec - astate.position_sec).max(0.0);
        format!("-{}", format_audio_timecode(rem))
    } else {
        format_audio_timecode(astate.position_sec)
    };
    let tc_str = format!("{} / {}", left_tc, format_audio_timecode(astate.duration_sec));
    let tc_btn = button(
        ui_text(tc_str)
            .size(11)
            .wrapping(text::Wrapping::None)
            .color(theme.text_primary),
    )
    .padding([4, 6])
    .style(move |_t, status| theme.icon_button_style(false, false, status))
    .on_press(Message::AudioToggleRemainingTime);

    let mute_btn = icon_btn(
        if astate.muted || astate.volume <= 0.1 {
            icons::VOLUME_MUTE
        } else {
            icons::VOLUME
        },
        astate.muted,
        theme,
        Message::AudioToggleMute,
    );
    let vol_pct = astate.volume.round() as u32;
    let vol_boost = vol_pct > 100;
    let vol_slider = slider(0.0_f64..=150.0_f64, astate.volume, Message::AudioSetVolume)
        .step(1.0_f64)
        .width(Length::Fixed(88.0));
    let vol_label = ui_text(format!("{vol_pct}%"))
        .size(11)
        .wrapping(text::Wrapping::None)
        .color(if vol_boost {
            theme.accent
        } else {
            theme.text_muted
        })
        .width(Length::Fixed(36.0));

    let loop_label = match astate.loop_mode {
        VideoLoopMode::Off => i18n.t("video_loop_off"),
        VideoLoopMode::One => i18n.t("video_loop_one"),
        VideoLoopMode::Ab => i18n.t("video_loop_ab"),
    };
    let loop_active = astate.loop_mode != VideoLoopMode::Off;
    let loop_btn = button(
        row![
            icons::icon(
                icons::LOOP_ICON,
                13.0,
                if loop_active {
                    theme.accent
                } else {
                    theme.text_primary
                },
            ),
            ui_text(loop_label)
                .size(11)
                .wrapping(text::Wrapping::None)
                .color(if loop_active {
                    theme.accent
                } else {
                    theme.text_primary
                }),
        ]
        .spacing(4)
        .align_y(Vertical::Center),
    )
    .padding([4, 7])
    .style(move |_t, status| theme.icon_button_style(loop_active, false, status))
    .on_press(Message::AudioCycleLoop);

    let right_row = row![tc_btn, mute_btn, vol_slider, vol_label, loop_btn]
        .spacing(5)
        .align_y(Vertical::Center);

    let bar_items: Vec<Element<'a, Message>> = if i18n.is_rtl() {
        vec![right_row.into(), scrubber_col, left_row.into()]
    } else {
        vec![left_row.into(), scrubber_col, right_row.into()]
    };

    container(
        row(bar_items)
            .spacing(10)
            .align_y(Vertical::Center)
            .padding([0, 10])
            .height(Length::Fixed(AUDIO_TRANSPORT_BAR_HEIGHT)),
    )
    .width(Length::Fill)
    .height(Length::Fixed(AUDIO_TRANSPORT_BAR_HEIGHT))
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

fn icon_btn<'a>(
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
    .width(Length::Fixed(28.0))
    .height(Length::Fixed(28.0))
    .padding(0)
    .style(move |_t, status| theme.icon_button_style(active, false, status))
    .on_press(msg)
    .into()
}

#[derive(Debug, Default)]
struct AudioScrubberState {
    dragging: bool,
    hover_x: Option<f32>,
}

struct AudioScrubber {
    position_sec: f64,
    duration_sec: f64,
    ab_a: Option<f64>,
    ab_b: Option<f64>,
    bookmarks: Vec<(f64, String)>,
    theme: ViewerTheme,
}

impl AudioScrubber {
    fn x_to_seconds(&self, local_x: f32, width: f32) -> f64 {
        if self.duration_sec <= 0.0 || width <= 2.0 {
            return 0.0;
        }
        ((local_x / width).clamp(0.0, 1.0) as f64) * self.duration_sec
    }
}

impl canvas::Program<Message> for AudioScrubber {
    type State = AudioScrubberState;

    fn update(
        &self,
        state: &mut Self::State,
        event: canvas::Event,
        bounds: Rectangle,
        cursor: mouse::Cursor,
    ) -> (event::Status, Option<Message>) {
        let canvas::Event::Mouse(mouse_ev) = event else {
            return (event::Status::Ignored, None);
        };

        match mouse_ev {
            mouse::Event::ButtonPressed(mouse::Button::Left) => {
                if let Some(local) = cursor.position_in(bounds) {
                    state.dragging = true;
                    state.hover_x = Some(local.x);
                    return (
                        event::Status::Captured,
                        Some(Message::AudioSeekAbsolute(
                            self.x_to_seconds(local.x, bounds.width),
                        )),
                    );
                }
            }
            mouse::Event::ButtonReleased(mouse::Button::Left) if state.dragging => {
                state.dragging = false;
                return (event::Status::Captured, None);
            }
            mouse::Event::CursorMoved { .. } => {
                if state.dragging {
                    if let Some(pos) = cursor.position() {
                        let lx = (pos.x - bounds.x).clamp(0.0, bounds.width);
                        state.hover_x = Some(lx);
                        return (
                            event::Status::Captured,
                            Some(Message::AudioSeekAbsolute(
                                self.x_to_seconds(lx, bounds.width),
                            )),
                        );
                    }
                } else if let Some(local) = cursor.position_in(bounds) {
                    state.hover_x = Some(local.x);
                    let sec = self.x_to_seconds(local.x, bounds.width);
                    return (
                        event::Status::Ignored,
                        Some(Message::AudioTransportHover(Some(sec))),
                    );
                } else if state.hover_x.is_some() {
                    state.hover_x = None;
                    return (
                        event::Status::Ignored,
                        Some(Message::AudioTransportHover(None)),
                    );
                }
            }
            mouse::Event::CursorLeft if state.hover_x.is_some() => {
                state.hover_x = None;
                return (
                    event::Status::Ignored,
                    Some(Message::AudioTransportHover(None)),
                );
            }
            _ => {}
        }

        (event::Status::Ignored, None)
    }

    fn draw(
        &self,
        state: &Self::State,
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

        let track_h = 6.0;
        let track_y = (height - track_h) * 0.5;
        let dur = self.duration_sec.max(0.001);
        let frac = if self.duration_sec > 0.0 {
            (self.position_sec / dur).clamp(0.0, 1.0) as f32
        } else {
            0.0
        };

        frame.fill_rectangle(
            Point::new(0.0, track_y),
            Size::new(width, track_h),
            self.theme.surface_bg,
        );
        frame.stroke(
            &Path::rectangle(Point::new(0.0, track_y), Size::new(width, track_h)),
            Stroke::default()
                .with_color(self.theme.border)
                .with_width(1.0),
        );

        if self.duration_sec > 0.0 {
            if let Some(a) = self.ab_a {
                let ax = ((a / dur).clamp(0.0, 1.0) as f32) * width;
                let bx = self
                    .ab_b
                    .map(|b| ((b / dur).clamp(0.0, 1.0) as f32) * width)
                    .unwrap_or(ax + 3.0);
                frame.fill_rectangle(
                    Point::new(ax.min(bx), track_y - 2.0),
                    Size::new((ax - bx).abs().max(3.0), track_h + 4.0),
                    with_alpha(self.theme.accent, 0.38),
                );
            }
        }

        let play_w = (frac * width).clamp(0.0, width);
        if play_w > 0.5 {
            frame.fill_rectangle(
                Point::new(0.0, track_y),
                Size::new(play_w, track_h),
                self.theme.accent,
            );
        }

        if self.duration_sec > 0.0 {
            for &(ts, _) in &self.bookmarks {
                if ts < 0.0 || ts > self.duration_sec {
                    continue;
                }
                let bx = ((ts / dur).clamp(0.0, 1.0) as f32) * width;
                frame.stroke(
                    &Path::line(
                        Point::new(bx, track_y - 3.0),
                        Point::new(bx, track_y + track_h + 3.0),
                    ),
                    Stroke::default()
                        .with_color(with_alpha(self.theme.text_primary, 0.72))
                        .with_width(1.5),
                );
            }
        }

        if let Some(hx) = state.hover_x {
            frame.stroke(
                &Path::line(
                    Point::new(hx, track_y - 3.0),
                    Point::new(hx, track_y + track_h + 3.0),
                ),
                Stroke::default()
                    .with_color(with_alpha(self.theme.text_primary, 0.5))
                    .with_width(1.0),
            );
        }

        let thumb_r = if state.dragging || state.hover_x.is_some() {
            6.5
        } else {
            5.0
        };
        let thumb_x = play_w.clamp(thumb_r, (width - thumb_r).max(thumb_r));
        let thumb = Path::circle(Point::new(thumb_x, height * 0.5), thumb_r);
        frame.fill(&thumb, rgb8(255, 255, 255));
        frame.stroke(
            &thumb,
            Stroke::default()
                .with_color(self.theme.accent)
                .with_width(2.0),
        );

        vec![frame.into_geometry()]
    }

    fn mouse_interaction(
        &self,
        state: &Self::State,
        bounds: Rectangle,
        cursor: mouse::Cursor,
    ) -> mouse::Interaction {
        if state.dragging || cursor.is_over(bounds) {
            mouse::Interaction::Pointer
        } else {
            mouse::Interaction::default()
        }
    }
}
