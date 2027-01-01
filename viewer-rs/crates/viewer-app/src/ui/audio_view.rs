use std::sync::Arc;
use std::time::Instant;

use iced::alignment::{Horizontal, Vertical};
use iced::event;
use iced::keyboard;
use iced::mouse;
use iced::widget::canvas::{self, Frame, Geometry, Image as CanvasImage, Path, Stroke, Text};
use iced::widget::{button, column, container, image, row, text, Canvas, Space};
use iced::{
    Background, Border, Color, ContentFit, Element, Length, Padding, Point, Rectangle, Renderer,
    Size, Theme,
};
use viewer_core::{
    AudioAnalysis, AudioChannelMode, AudioTabState, AudioViewMode, SPECTROGRAM_BINS,
};

use crate::i18n::I18n;
use crate::icons;
use crate::message::Message;
use crate::state::{
    audio_view_window, compute_audio_plot_layout, format_audio_tech_pill, format_audio_timecode,
    pan_audio, spectrogram_y_to_hz, AudioPlotLayout, TabEntry,
};
use crate::theme::{rgb8, ui_text, with_alpha, ViewerTheme};

pub const AUDIO_HEADER_HEIGHT: f32 = 96.0;
pub const AUDIO_COVER_SIZE: f32 = 72.0;

/// Main Audio Container workspace: compact fixed-height 96px track header (72x72 cover art or
/// exact 72x72 fallback placeholder, title, artist/album/year, technical pill) above the
/// interactive Waveform / Spectrogram / Split canvas sharing synchronized zoom, scroll,
/// playhead, A-B loop span, bookmarks, and strictly non-overlapping plot gutters.
#[allow(clippy::too_many_arguments)]
pub fn view_audio_canvas<'a>(
    entry: &'a TabEntry,
    astate: &'a AudioTabState,
    analysis: Option<&'a Arc<AudioAnalysis>>,
    sliced_spectrogram: Option<&'a image::Handle>,
    canvas_hover: Option<(f64, Option<f32>)>,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let header = view_track_header(entry, astate, theme, i18n);

    let plot_area: Element<'a, Message> = if let Some(an) = analysis {
        let dur = if astate.duration_sec > 0.0 {
            astate.duration_sec
        } else {
            an.duration_sec
        };

        let make_waveform = || -> Element<'a, Message> {
            Canvas::new(AudioVizProgram {
                mode: VizPaneMode::Waveform,
                analysis: Arc::clone(an),
                sliced_spectrogram: None,
                channel_mode: astate.channel_mode,
                position_sec: astate.position_sec,
                duration_sec: dur,
                zoom: astate.zoom,
                scroll_offset: astate.scroll_offset,
                ab_a: astate.ab_a,
                ab_b: astate.ab_b,
                bookmarks: astate.bookmarks.clone(),
                canvas_hover,
                theme,
            })
            .width(Length::Fill)
            .height(Length::Fill)
            .into()
        };

        let make_spectrogram = || -> Element<'a, Message> {
            Canvas::new(AudioVizProgram {
                mode: VizPaneMode::Spectrogram,
                analysis: Arc::clone(an),
                sliced_spectrogram: sliced_spectrogram.cloned(),
                channel_mode: astate.channel_mode,
                position_sec: astate.position_sec,
                duration_sec: dur,
                zoom: astate.zoom,
                scroll_offset: astate.scroll_offset,
                ab_a: astate.ab_a,
                ab_b: astate.ab_b,
                bookmarks: astate.bookmarks.clone(),
                canvas_hover,
                theme,
            })
            .width(Length::Fill)
            .height(Length::Fill)
            .into()
        };

        match astate.view_mode {
            AudioViewMode::Waveform => make_waveform(),
            AudioViewMode::Spectrogram => make_spectrogram(),
            AudioViewMode::Split => column![
                container(make_waveform())
                    .width(Length::Fill)
                    .height(Length::FillPortion(1)),
                container(Space::with_height(Length::Fixed(1.0)))
                    .width(Length::Fill)
                    .height(Length::Fixed(1.0))
                    .style(move |_t| container::Style {
                        background: Some(Background::Color(theme.border)),
                        ..Default::default()
                    }),
                container(make_spectrogram())
                    .width(Length::Fill)
                    .height(Length::FillPortion(1)),
            ]
            .width(Length::Fill)
            .height(Length::Fill)
            .into(),
        }
    } else if entry.audio_analysis_loading {
        container(
            row![
                icons::icon(icons::WAVEFORM, 18.0, theme.accent),
                ui_text(i18n.t("audio_analyzing"))
                    .size(13)
                    .color(theme.text_muted),
            ]
            .spacing(10)
            .align_y(Vertical::Center)
            .padding([10, 18]),
        )
        .width(Length::Fill)
        .height(Length::Fill)
        .center_x(Length::Fill)
        .center_y(Length::Fill)
        .style(move |_t| theme.surface_style())
        .into()
    } else {
        let detail = entry
            .audio_waveform_unavailable
            .as_deref()
            .unwrap_or(i18n.t("audio_waveform_unavailable_hint"));
        container(
            column![
                icons::icon(icons::MUSIC, 34.0, theme.text_muted),
                ui_text(i18n.t("audio_waveform_unavailable"))
                    .size(15)
                    .color(theme.text_primary),
                ui_text(detail).size(12).color(theme.text_muted),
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
        .into()
    };

    let mut content_col: Vec<Element<'a, Message>> = vec![header];

    // Subtle horizontal zoom status strip when zoomed in (> 1.01x)
    if astate.zoom > 1.01 && analysis.is_some() {
        let (ws, we) = audio_view_window(astate.zoom, astate.scroll_offset);
        let dur = astate.duration_sec.max(0.0);
        let range_lbl = format!(
            "{} - {} ({:.1}x)",
            format_audio_timecode(dur * ws as f64),
            format_audio_timecode(dur * we as f64),
            astate.zoom
        );
        let zoom_bar = container(
            row![
                ui_text(range_lbl)
                    .size(11)
                    .wrapping(text::Wrapping::None)
                    .color(theme.text_muted)
                    .width(Length::Fill),
                button(
                    ui_text(i18n.t("audio_reset_zoom"))
                        .size(10)
                        .wrapping(text::Wrapping::None)
                        .color(theme.accent),
                )
                .padding([2, 8])
                .style(move |_t, status| theme.icon_button_style(true, false, status))
                .on_press(Message::AudioResetZoom),
            ]
            .spacing(8)
            .align_y(Vertical::Center)
            .padding([3, 14]),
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
        });
        content_col.push(zoom_bar.into());
    }

    content_col.push(
        container(plot_area)
            .width(Length::Fill)
            .height(Length::Fill)
            .padding(Padding {
                top: 6.0,
                right: 10.0,
                bottom: 6.0,
                left: 10.0,
            })
            .style(move |_t| theme.surface_style())
            .into(),
    );

    container(
        column(content_col)
            .width(Length::Fill)
            .height(Length::Fill),
    )
    .width(Length::Fill)
    .height(Length::Fill)
    .style(move |_t| theme.surface_style())
    .into()
}

fn view_track_header<'a>(
    entry: &'a TabEntry,
    astate: &'a AudioTabState,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let meta = entry.audio_metadata.as_ref();

    // Locked to exact 72x72px for both embedded cover art and fallback placeholder!
    let cover: Element<'a, Message> = if let Some(handle) = &entry.cover_art_handle {
        container(
            image(handle.clone())
                .width(Length::Fixed(AUDIO_COVER_SIZE))
                .height(Length::Fixed(AUDIO_COVER_SIZE))
                .content_fit(ContentFit::Cover),
        )
        .width(Length::Fixed(AUDIO_COVER_SIZE))
        .height(Length::Fixed(AUDIO_COVER_SIZE))
        .clip(true)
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
    } else {
        container(icons::icon(icons::MUSIC, 28.0, theme.accent))
            .width(Length::Fixed(AUDIO_COVER_SIZE))
            .height(Length::Fixed(AUDIO_COVER_SIZE))
            .center_x(Length::Fixed(AUDIO_COVER_SIZE))
            .center_y(Length::Fixed(AUDIO_COVER_SIZE))
            .style(move |_t| container::Style {
                background: Some(Background::Color(with_alpha(theme.accent, 0.14))),
                border: Border {
                    color: with_alpha(theme.accent, 0.35),
                    width: 1.0,
                    radius: 8.0.into(),
                },
                ..Default::default()
            })
            .into()
    };

    let fallback_stem = entry
        .meta
        .path
        .file_stem()
        .and_then(|s| s.to_str())
        .filter(|s| !s.is_empty())
        .unwrap_or(entry.meta.title.as_str());
    let title = meta
        .and_then(|m| m.title.as_deref())
        .filter(|s| !s.trim().is_empty())
        .unwrap_or(fallback_stem)
        .to_string();

    let mut sub_parts: Vec<String> = Vec::new();
    if let Some(m) = meta {
        if let Some(artist) = m.artist.as_deref().filter(|s| !s.trim().is_empty()) {
            sub_parts.push(artist.to_string());
        }
        if let Some(album) = m.album.as_deref().filter(|s| !s.trim().is_empty()) {
            sub_parts.push(album.to_string());
        }
        if let Some(year) = m.year.filter(|&y| y > 0) {
            sub_parts.push(year.to_string());
        }
    }
    let subtitle = sub_parts.join(" \u{2022} ");
    let tech_pill = format_audio_tech_pill(entry, meta);

    let mut meta_col: Vec<Element<'a, Message>> = vec![container(
        ui_text(title)
            .size(18)
            .wrapping(text::Wrapping::None)
            .color(theme.text_primary),
    )
    .width(Length::Fill)
    .clip(true)
    .into()];

    if !subtitle.is_empty() {
        meta_col.push(
            container(
                ui_text(subtitle)
                    .size(12)
                    .wrapping(text::Wrapping::None)
                    .color(theme.text_muted),
            )
            .width(Length::Fill)
            .clip(true)
            .into(),
        );
    }

    let mut badges: Vec<Element<'a, Message>> = vec![container(
        ui_text(tech_pill)
            .size(10)
            .wrapping(text::Wrapping::None)
            .color(theme.accent),
    )
    .padding([3, 8])
    .style(move |_t| container::Style {
        background: Some(Background::Color(with_alpha(theme.accent, 0.14))),
        border: Border {
            color: with_alpha(theme.accent, 0.35),
            width: 1.0,
            radius: 10.0.into(),
        },
        ..Default::default()
    })
    .into()];

    if entry.audio_analysis_loading {
        badges.push(
            container(
                ui_text(i18n.t("audio_analyzing"))
                    .size(10)
                    .wrapping(text::Wrapping::None)
                    .color(theme.text_muted),
            )
            .padding([3, 8])
            .style(move |_t| container::Style {
                background: Some(Background::Color(theme.surface_bg)),
                border: Border {
                    color: theme.border,
                    width: 1.0,
                    radius: 10.0.into(),
                },
                ..Default::default()
            })
            .into(),
        );
    }

    meta_col.push(row(badges).spacing(6).align_y(Vertical::Center).into());

    let mode_lbl = match astate.view_mode {
        AudioViewMode::Waveform => i18n.t("audio_view_waveform"),
        AudioViewMode::Spectrogram => i18n.t("audio_view_spectrogram"),
        AudioViewMode::Split => i18n.t("audio_view_split"),
    };
    let right_hint = ui_text(format!("{mode_lbl} \u{2022} {:.1}x", astate.zoom))
        .size(10)
        .wrapping(text::Wrapping::None)
        .color(theme.text_muted);

    let items: Vec<Element<'a, Message>> = if i18n.is_rtl() {
        vec![
            right_hint.into(),
            column(meta_col)
                .spacing(4)
                .width(Length::Fill)
                .align_x(Horizontal::Right)
                .into(),
            cover,
        ]
    } else {
        vec![
            cover,
            column(meta_col).spacing(4).width(Length::Fill).into(),
            right_hint.into(),
        ]
    };

    container(
        row(items)
            .spacing(16)
            .align_y(Vertical::Center)
            .padding([10, 16]),
    )
    .width(Length::Fill)
    .height(Length::Fixed(AUDIO_HEADER_HEIGHT))
    .align_y(Vertical::Center)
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

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum VizPaneMode {
    Waveform,
    Spectrogram,
}

#[derive(Debug, Default)]
struct VizInteractionState {
    seeking: bool,
    panning: bool,
    pan_start_x: f32,
    pan_start_scroll: f32,
    shift_held: bool,
    last_click: Option<Instant>,
    hover_active: bool,
}

struct AudioVizProgram {
    mode: VizPaneMode,
    analysis: Arc<AudioAnalysis>,
    sliced_spectrogram: Option<image::Handle>,
    channel_mode: AudioChannelMode,
    position_sec: f64,
    duration_sec: f64,
    zoom: f32,
    scroll_offset: f32,
    ab_a: Option<f64>,
    ab_b: Option<f64>,
    bookmarks: Vec<(f64, String)>,
    canvas_hover: Option<(f64, Option<f32>)>,
    theme: ViewerTheme,
}

impl AudioVizProgram {
    fn local_x_to_sec(&self, local_x: f32, plot: Rectangle) -> f64 {
        let (ws, we) = audio_view_window(self.zoom, self.scroll_offset);
        let rel = ((local_x - plot.x) / plot.width).clamp(0.0, 1.0);
        let track_norm = ws + rel * (we - ws);
        (track_norm as f64) * self.duration_sec.max(0.0)
    }

    fn local_xy_to_hover(&self, local: Point, plot: Rectangle) -> (f64, Option<f32>) {
        let sec = self.local_x_to_sec(local.x, plot);
        let freq = if self.mode == VizPaneMode::Spectrogram {
            let yn = ((local.y - plot.y) / plot.height).clamp(0.0, 1.0);
            Some(spectrogram_y_to_hz(yn, self.analysis.sample_rate))
        } else {
            None
        };
        (sec, freq)
    }
}

impl canvas::Program<Message> for AudioVizProgram {
    type State = VizInteractionState;

    fn update(
        &self,
        state: &mut Self::State,
        event: canvas::Event,
        bounds: Rectangle,
        cursor: mouse::Cursor,
    ) -> (event::Status, Option<Message>) {
        let layout = compute_audio_plot_layout(bounds.size());
        let plot = layout.plot_rect;

        match event {
            canvas::Event::Keyboard(keyboard::Event::ModifiersChanged(mods)) => {
                state.shift_held = mods.shift();
                return (event::Status::Ignored, None);
            }
            canvas::Event::Mouse(mouse_ev) => match mouse_ev {
                mouse::Event::ButtonPressed(mouse::Button::Middle) => {
                    if let Some(local) = cursor.position_in(bounds) {
                        if self.zoom > 1.01 {
                            state.panning = true;
                            state.pan_start_x = local.x;
                            state.pan_start_scroll = self.scroll_offset;
                            return (event::Status::Captured, None);
                        }
                    }
                }
                mouse::Event::ButtonReleased(mouse::Button::Middle) if state.panning => {
                    state.panning = false;
                    return (event::Status::Captured, None);
                }
                mouse::Event::ButtonPressed(mouse::Button::Left) => {
                    if let Some(local) = cursor.position_in(bounds) {
                        let now = Instant::now();
                        let is_double = state
                            .last_click
                            .is_some_and(|prev| now.duration_since(prev).as_millis() <= 320);
                        if is_double {
                            state.last_click = None;
                            state.seeking = false;
                            return (event::Status::Captured, Some(Message::AudioResetZoom));
                        }
                        state.last_click = Some(now);

                        if state.shift_held && self.zoom > 1.01 {
                            state.panning = true;
                            state.pan_start_x = local.x;
                            state.pan_start_scroll = self.scroll_offset;
                            return (event::Status::Captured, None);
                        }

                        state.seeking = true;
                        let sec = self.local_x_to_sec(local.x, plot);
                        return (
                            event::Status::Captured,
                            Some(Message::AudioSeekAbsolute(sec)),
                        );
                    }
                }
                mouse::Event::ButtonReleased(mouse::Button::Left) => {
                    if state.panning {
                        state.panning = false;
                        return (event::Status::Captured, None);
                    }
                    if state.seeking {
                        state.seeking = false;
                        return (event::Status::Captured, None);
                    }
                }
                mouse::Event::CursorMoved { .. } => {
                    if state.panning {
                        if let Some(pos) = cursor.position() {
                            let local_x = pos.x - bounds.x;
                            let span = 1.0 / self.zoom.max(1.0);
                            let dx_norm = ((state.pan_start_x - local_x) / plot.width) * span;
                            let next = pan_audio(self.zoom, state.pan_start_scroll, dx_norm);
                            return (event::Status::Captured, Some(Message::AudioPan(next)));
                        }
                    } else if state.seeking {
                        if let Some(pos) = cursor.position() {
                            let local_x = pos.x - bounds.x;
                            let sec = self.local_x_to_sec(local_x, plot);
                            return (
                                event::Status::Captured,
                                Some(Message::AudioSeekAbsolute(sec)),
                            );
                        }
                    } else if let Some(local) = cursor.position_in(bounds) {
                        if plot.contains(local) {
                            state.hover_active = true;
                            let hover = self.local_xy_to_hover(local, plot);
                            return (
                                event::Status::Ignored,
                                Some(Message::AudioCanvasHover(Some(hover))),
                            );
                        } else if state.hover_active {
                            state.hover_active = false;
                            return (
                                event::Status::Ignored,
                                Some(Message::AudioCanvasHover(None)),
                            );
                        }
                    } else if state.hover_active {
                        state.hover_active = false;
                        return (
                            event::Status::Ignored,
                            Some(Message::AudioCanvasHover(None)),
                        );
                    }
                }
                mouse::Event::CursorLeft => {
                    state.hover_active = false;
                    return (
                        event::Status::Ignored,
                        Some(Message::AudioCanvasHover(None)),
                    );
                }
                mouse::Event::WheelScrolled { delta } => {
                    if let Some(local) = cursor.position_in(bounds) {
                        let (dx, dy) = match delta {
                            mouse::ScrollDelta::Lines { x, y } => (x, y),
                            mouse::ScrollDelta::Pixels { x, y } => (x / 40.0, y / 40.0),
                        };
                        if state.shift_held || dx.abs() > dy.abs() {
                            let span = 1.0 / self.zoom.max(1.0);
                            let shift_dir = if dx.abs() > dy.abs() { -dx } else { -dy };
                            let next =
                                pan_audio(self.zoom, self.scroll_offset, shift_dir * span * 0.14);
                            return (event::Status::Captured, Some(Message::AudioPan(next)));
                        }
                        let cursor_norm = ((local.x - plot.x) / plot.width).clamp(0.0, 1.0);
                        let factor = if dy > 0.0 { 1.3 } else { 1.0 / 1.3 };
                        return (
                            event::Status::Captured,
                            Some(Message::AudioZoomAt {
                                cursor_norm,
                                factor,
                            }),
                        );
                    }
                }
                _ => {}
            },
            _ => {}
        }

        (event::Status::Ignored, None)
    }

    fn draw(
        &self,
        _state: &Self::State,
        renderer: &Renderer,
        _theme: &Theme,
        bounds: Rectangle,
        _cursor: mouse::Cursor,
    ) -> Vec<Geometry> {
        let mut frame = Frame::new(renderer, bounds.size());
        let layout = compute_audio_plot_layout(bounds.size());
        let plot = layout.plot_rect;
        if plot.width < 16.0 || plot.height < 16.0 {
            return vec![frame.into_geometry()];
        }

        // Strict center plot background
        frame.fill_rectangle(
            Point::new(plot.x, plot.y),
            Size::new(plot.width, plot.height),
            self.theme.tab_inactive_bg,
        );

        let (win_start, win_end) = audio_view_window(self.zoom, self.scroll_offset);
        let dur = self.duration_sec.max(0.001);
        let frac_to_x =
            |f: f32| -> f32 { plot.x + ((f - win_start) / (win_end - win_start)) * plot.width };

        // 1. Primary data strictly clipped to plot_rect (+ axes in left/right gutters)
        match self.mode {
            VizPaneMode::Waveform => self.draw_waveform(&mut frame, layout, win_start, win_end, dur),
            VizPaneMode::Spectrogram => self.draw_spectrogram(&mut frame, layout),
        }

        // 2. Always render overlays ON TOP of waveform/spectrogram inside plot_rect
        // Shared A-B Loop span highlight
        if self.duration_sec > 0.0 {
            if let Some(a) = self.ab_a {
                let fa = (a / dur).clamp(0.0, 1.0) as f32;
                let fb = self
                    .ab_b
                    .map(|b| (b / dur).clamp(0.0, 1.0) as f32)
                    .unwrap_or(fa);
                let ax = frac_to_x(fa.min(fb)).clamp(plot.x, plot.x + plot.width);
                let bx = frac_to_x(fa.max(fb)).clamp(plot.x, plot.x + plot.width);
                if bx > ax + 0.5 {
                    frame.fill_rectangle(
                        Point::new(ax, plot.y),
                        Size::new(bx - ax, plot.height),
                        with_alpha(self.theme.accent, 0.16),
                    );
                }
                for edge in [ax, bx] {
                    if edge >= plot.x && edge <= plot.x + plot.width {
                        frame.stroke(
                            &Path::line(
                                Point::new(edge, plot.y),
                                Point::new(edge, plot.y + plot.height),
                            ),
                            Stroke::default()
                                .with_color(with_alpha(self.theme.accent, 0.9))
                                .with_width(1.5),
                        );
                    }
                }
            }
        }

        // Shared Bookmark tick marks
        if self.duration_sec > 0.0 {
            for &(ts, _) in &self.bookmarks {
                let f = (ts / dur).clamp(0.0, 1.0) as f32;
                if f >= win_start && f <= win_end {
                    let bx = frac_to_x(f);
                    frame.stroke(
                        &Path::line(
                            Point::new(bx, plot.y),
                            Point::new(bx, plot.y + plot.height),
                        ),
                        Stroke::default()
                            .with_color(with_alpha(self.theme.text_primary, 0.72))
                            .with_width(1.2),
                    );
                    let marker = Path::circle(Point::new(bx, plot.y + 4.0), 3.0);
                    frame.fill(&marker, self.theme.accent);
                }
            }
        }

        // Shared vertical Hover crosshair + live readout inside plot_rect
        if let Some((hsec, hfreq)) = self.canvas_hover {
            let hf = (hsec / dur).clamp(0.0, 1.0) as f32;
            if hf >= win_start && hf <= win_end {
                let hx = frac_to_x(hf);
                frame.stroke(
                    &Path::line(
                        Point::new(hx, plot.y),
                        Point::new(hx, plot.y + plot.height),
                    ),
                    Stroke::default()
                        .with_color(with_alpha(self.theme.text_primary, 0.55))
                        .with_width(1.0),
                );
                let readout = if let Some(hz) = hfreq {
                    format!(
                        "{} \u{2022} {}",
                        format_audio_timecode(hsec),
                        format_freq_label(hz)
                    )
                } else {
                    format_audio_timecode(hsec)
                };
                let label_w = if hfreq.is_some() { 112.0 } else { 62.0 };
                let label_x = (hx + 6.0)
                    .min(plot.x + plot.width - label_w)
                    .max(plot.x + 4.0);
                frame.fill_rectangle(
                    Point::new(label_x - 3.0, plot.y + 3.0),
                    Size::new(label_w, 15.0),
                    with_alpha(self.theme.surface_bg, 0.82),
                );
                frame.fill_text(Text {
                    content: readout,
                    position: Point::new(label_x, plot.y + 5.0),
                    color: self.theme.text_primary,
                    size: 10.0.into(),
                    ..Text::default()
                });
            }
        }

        // Crisp full-height vertical Playhead line + top handle dot
        let pf = (self.position_sec / dur).clamp(0.0, 1.0) as f32;
        if pf >= win_start && pf <= win_end {
            let px = frac_to_x(pf);
            frame.stroke(
                &Path::line(
                    Point::new(px, plot.y),
                    Point::new(px, plot.y + plot.height),
                ),
                Stroke::default()
                    .with_color(rgb8(255, 255, 255))
                    .with_width(1.75),
            );
            let cap = Path::circle(Point::new(px, plot.y), 4.0);
            frame.fill(&cap, self.theme.accent);
        }

        // 3. Plot crisp border frame separating plot from gutters
        frame.stroke(
            &Path::rectangle(Point::new(plot.x, plot.y), Size::new(plot.width, plot.height)),
            Stroke::default()
                .with_color(self.theme.border)
                .with_width(1.0),
        );

        // 4. Bottom time-axis gutter (strictly below plot_rect — NEVER overlapped!)
        let tick_count = 5usize;
        for i in 0..=tick_count {
            let t = i as f32 / tick_count as f32;
            let tx = layout.bottom_gutter.x + t * layout.bottom_gutter.width;
            let sec =
                (win_start + t * (win_end - win_start)) as f64 * self.duration_sec.max(0.0);
            frame.stroke(
                &Path::line(
                    Point::new(tx, layout.bottom_gutter.y),
                    Point::new(tx, layout.bottom_gutter.y + 4.0),
                ),
                Stroke::default()
                    .with_color(self.theme.border)
                    .with_width(1.0),
            );
            let align_x = if i == tick_count {
                (tx - 44.0).max(layout.bottom_gutter.x)
            } else if i > 0 {
                (tx - 20.0).max(layout.bottom_gutter.x)
            } else {
                tx
            };
            frame.fill_text(Text {
                content: format_audio_timecode(sec),
                position: Point::new(align_x, layout.bottom_gutter.y + 6.0),
                color: self.theme.text_muted,
                size: 10.0.into(),
                ..Text::default()
            });
        }

        vec![frame.into_geometry()]
    }

    fn mouse_interaction(
        &self,
        state: &Self::State,
        bounds: Rectangle,
        cursor: mouse::Cursor,
    ) -> mouse::Interaction {
        if state.panning {
            mouse::Interaction::Grabbing
        } else if state.seeking || cursor.is_over(bounds) {
            mouse::Interaction::Pointer
        } else {
            mouse::Interaction::default()
        }
    }
}

impl AudioVizProgram {
    fn draw_waveform(
        &self,
        frame: &mut Frame,
        layout: AudioPlotLayout,
        win_start: f32,
        win_end: f32,
        dur: f64,
    ) {
        let plot = layout.plot_rect;
        let play_frac = (self.position_sec / dur).clamp(0.0, 1.0) as f32;
        let is_stereo = self.channel_mode == AudioChannelMode::Stereo && self.analysis.channels >= 2;

        if is_stereo {
            let half_h = plot.height * 0.5;
            self.draw_peak_lane(
                frame,
                Rectangle {
                    x: plot.x,
                    y: plot.y,
                    width: plot.width,
                    height: half_h,
                },
                layout.left_gutter,
                &self.analysis.left_peaks,
                "L",
                win_start,
                win_end,
                play_frac,
            );
            frame.stroke(
                &Path::line(
                    Point::new(plot.x, plot.y + half_h),
                    Point::new(plot.x + plot.width, plot.y + half_h),
                ),
                Stroke::default()
                    .with_color(with_alpha(self.theme.border, 0.9))
                    .with_width(1.0),
            );
            self.draw_peak_lane(
                frame,
                Rectangle {
                    x: plot.x,
                    y: plot.y + half_h,
                    width: plot.width,
                    height: half_h,
                },
                layout.left_gutter,
                &self.analysis.right_peaks,
                "R",
                win_start,
                win_end,
                play_frac,
            );
        } else {
            self.draw_peak_lane(
                frame,
                plot,
                layout.left_gutter,
                &self.analysis.mono_peaks,
                "M",
                win_start,
                win_end,
                play_frac,
            );
        }

        // Right gutter dB scale labels (strictly outside plot_rect)
        for (lbl, y_off) in [
            ("0 dB", 2.0),
            ("-inf", (plot.height * 0.5 - 5.0).max(12.0)),
        ] {
            frame.fill_text(Text {
                content: lbl.to_string(),
                position: Point::new(layout.right_gutter.x + 6.0, plot.y + y_off),
                color: self.theme.text_muted,
                size: 9.0.into(),
                ..Text::default()
            });
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn draw_peak_lane(
        &self,
        frame: &mut Frame,
        lane: Rectangle,
        left_gutter: Rectangle,
        peaks: &[(f32, f32)],
        label: &str,
        win_start: f32,
        win_end: f32,
        play_frac: f32,
    ) {
        let mid_y = lane.y + lane.height * 0.5;
        let amp = (lane.height * 0.44).max(4.0);

        // Zero-crossing line
        frame.stroke(
            &Path::line(
                Point::new(lane.x, mid_y),
                Point::new(lane.x + lane.width, mid_y),
            ),
            Stroke::default()
                .with_color(with_alpha(self.theme.border, 0.7))
                .with_width(1.0),
        );

        // Left gutter lane badge (`L`, `R`, or `M`)
        frame.fill_text(Text {
            content: label.to_string(),
            position: Point::new(left_gutter.x + left_gutter.width - 18.0, mid_y - 6.0),
            color: self.theme.text_muted,
            size: 10.0.into(),
            ..Text::default()
        });

        let n = peaks.len();
        if n == 0 {
            return;
        }

        let bar_cols = (lane.width.round() as usize).clamp(16, 1600);
        let col_w = lane.width / bar_cols as f32;
        let span = (win_end - win_start).max(1e-5);
        let played_color = self.theme.accent;
        let unplayed_color = with_alpha(self.theme.text_muted, 0.46);

        for c in 0..bar_cols {
            let f0 = win_start + (c as f32 / bar_cols as f32) * span;
            let f1 = win_start + ((c + 1) as f32 / bar_cols as f32) * span;
            let i0 = ((f0 * n as f32).floor() as usize).min(n - 1);
            let i1 = ((f1 * n as f32).ceil() as usize).clamp(i0 + 1, n);

            let mut mn = f32::INFINITY;
            let mut mx = f32::NEG_INFINITY;
            for &(lo, hi) in &peaks[i0..i1] {
                if lo < mn {
                    mn = lo;
                }
                if hi > mx {
                    mx = hi;
                }
            }
            if !mn.is_finite() || !mx.is_finite() {
                continue;
            }
            let top_y = mid_y - mx.clamp(-1.0, 1.0) * amp;
            let bot_y = mid_y - mn.clamp(-1.0, 1.0) * amp;
            let y0 = top_y.min(bot_y);
            let h = (bot_y - top_y).abs().max(1.0);
            let color = if f0 <= play_frac {
                played_color
            } else {
                unplayed_color
            };
            frame.fill_rectangle(
                Point::new(lane.x + c as f32 * col_w, y0),
                Size::new(col_w.max(1.0), h),
                color,
            );
        }
    }

    fn draw_spectrogram(&self, frame: &mut Frame, layout: AudioPlotLayout) {
        let plot = layout.plot_rect;

        // Pre-baked & column-sliced RGBA8 heatmap drawn strictly inside plot_rect
        if let Some(handle) = &self.sliced_spectrogram {
            frame.with_clip(plot, |clipped| {
                clipped.draw_image(plot, CanvasImage::new(handle.clone()));
            });
        }

        // Left Y-axis gutter: 20 Hz .. 20 kHz log ticks aligned exactly to plot_rect
        let nyquist = (self.analysis.sample_rate.max(40) as f32 * 0.5).max(20.0);
        let max_freq = 20_000.0_f32.min(nyquist);
        let min_freq = 20.0_f32.min(max_freq * 0.5).max(1.0);
        let log_min = min_freq.ln();
        let log_span = (max_freq.ln() - log_min).max(0.01);

        let freqs: &[f32] = &[
            20.0, 50.0, 100.0, 200.0, 500.0, 1000.0, 2000.0, 5000.0, 10_000.0, 20_000.0,
        ];
        for &hz in freqs {
            if hz < min_freq || hz > max_freq * 1.01 {
                continue;
            }
            let norm_up = ((hz.ln() - log_min) / log_span).clamp(0.0, 1.0);
            let y = plot.y + (1.0 - norm_up) * plot.height;
            frame.stroke(
                &Path::line(Point::new(plot.x, y), Point::new(plot.x + plot.width, y)),
                Stroke::default()
                    .with_color(with_alpha(Color::WHITE, 0.14))
                    .with_width(0.8),
            );
            frame.stroke(
                &Path::line(Point::new(plot.x - 4.0, y), Point::new(plot.x, y)),
                Stroke::default()
                    .with_color(self.theme.border)
                    .with_width(1.0),
            );
            frame.fill_text(Text {
                content: format_freq_label(hz),
                position: Point::new(
                    layout.left_gutter.x + 6.0,
                    (y - 5.0).clamp(plot.y - 4.0, plot.y + plot.height - 9.0),
                ),
                color: self.theme.text_muted,
                size: 9.0.into(),
                ..Text::default()
            });
        }

        // Right gutter: full-height 10px Magma/Spek colorbar + dB labels (NEVER overlaps plot_rect)
        let bar_x = layout.right_gutter.x + 8.0;
        let bar_w = 10.0;
        let steps = SPECTROGRAM_BINS.min(64);
        let step_h = plot.height / steps as f32;
        for i in 0..steps {
            let v = (255.0 * (1.0 - i as f32 / (steps - 1).max(1) as f32)).round() as u8;
            let [r, g, b, _a] = viewer_core::spectrogram_palette_rgba(v);
            frame.fill_rectangle(
                Point::new(bar_x, plot.y + i as f32 * step_h),
                Size::new(bar_w, step_h + 0.5),
                rgb8(r, g, b),
            );
        }
        frame.stroke(
            &Path::rectangle(Point::new(bar_x, plot.y), Size::new(bar_w, plot.height)),
            Stroke::default()
                .with_color(self.theme.border)
                .with_width(1.0),
        );

        for (lbl, frac) in [("0", 0.0_f32), ("-48", 0.5), ("-96", 1.0)] {
            frame.fill_text(Text {
                content: lbl.to_string(),
                position: Point::new(
                    bar_x + bar_w + 4.0,
                    (plot.y + frac * plot.height - 5.0).clamp(plot.y, plot.y + plot.height - 9.0),
                ),
                color: self.theme.text_muted,
                size: 9.0.into(),
                ..Text::default()
            });
        }
    }
}

fn format_freq_label(hz: f32) -> String {
    if hz >= 1000.0 {
        let khz = hz / 1000.0;
        if (khz - khz.round()).abs() < 0.05 {
            format!("{}k", khz.round() as u32)
        } else {
            format!("{khz:.1}k")
        }
    } else {
        format!("{:.0}", hz)
    }
}
