use iced::alignment::{Horizontal, Vertical};
use iced::mouse;
use iced::widget::canvas::{self, fill, Frame, Geometry, Path, Stroke, Text as CanvasText};
use iced::widget::{button, column, container, image, row, stack, text, Canvas, Space};
use iced::{
    Background, Border, Color, ContentFit, Element, Length, Padding, Point, Rectangle, Renderer,
    Size, Theme,
};
use std::sync::Arc;
use viewer_core::{PhotometricDocument, PhotometricTabState, PhotometricViewMode};

use crate::i18n::{ltr_isolate, I18n};
use crate::icons;
use crate::message::Message;
use crate::theme::{rgb8, ui_text, with_alpha, ViewerTheme};

/// Normalize a candela intensity in `[0.0, 1.0]` under linear or logarithmic polar scaling.
pub fn polar_norm_radius(candela: f32, max_candela: f32, log_scale: bool) -> f32 {
    let peak = max_candela.max(1e-6);
    let val = candela.clamp(0.0, peak);
    if log_scale {
        let log_val = (val + 1.0).ln();
        let log_peak = (peak + 1.0).ln().max(1e-6);
        (log_val / log_peak).clamp(0.0, 1.0)
    } else {
        (val / peak).clamp(0.0, 1.0)
    }
}

/// Project a photometric polar curve point `(angle_deg, candela)` into screen coordinates:
/// - `0°` (nadir) strictly at bottom (`x == center.x, y == center.y + r`)
/// - `+90°` at right (`x == center.x + r, y == center.y`)
/// - `-90°` at left (`x == center.x - r, y == center.y`)
/// - `±180°` (zenith) strictly at top (`x == center.x, y == center.y - r`)
pub fn polar_candela_point(
    center: Point,
    max_radius: f32,
    angle_deg: f32,
    candela: f32,
    max_candela: f32,
    log_scale: bool,
) -> Point {
    let norm = polar_norm_radius(candela, max_candela, log_scale);
    let r = norm * max_radius.max(0.0);
    let rad = angle_deg.to_radians();
    Point::new(center.x + rad.sin() * r, center.y + rad.cos() * r)
}

/// Secondary C90-C270 plot color derived dynamically from theme surface luminance (zero hex literals).
pub fn secondary_curve_color(theme: ViewerTheme) -> Color {
    let lum =
        0.2126 * theme.surface_bg.r + 0.7152 * theme.surface_bg.g + 0.0722 * theme.surface_bg.b;
    if lum < 0.5 {
        rgb8(56, 189, 248)
    } else {
        rgb8(2, 132, 199)
    }
}

/// Active C-plane highlight color derived dynamically from theme surface luminance.
pub fn active_plane_color(theme: ViewerTheme) -> Color {
    let lum =
        0.2126 * theme.surface_bg.r + 0.7152 * theme.surface_bg.g + 0.0722 * theme.surface_bg.b;
    if lum < 0.5 {
        rgb8(251, 191, 36)
    } else {
        rgb8(217, 119, 6)
    }
}

/// Main Photometric Studio viewport (`Split` side-by-side default, `Polar`, or `Wall Wash`).
pub fn view_photometric_canvas<'a>(
    pstate: &'a PhotometricTabState,
    wall_wash_handle: Option<&'a image::Handle>,
    log_scale: bool,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    if pstate.is_loading {
        return container(
            row![
                icons::icon(icons::LIGHTBULB, 18.0, theme.accent),
                ui_text(i18n.t("ies_loading"))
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

    if let Some(err) = pstate.error_message.as_deref() {
        return container(
            column![
                icons::icon(icons::ALERT, 30.0, theme.danger),
                ui_text(i18n.t("ies_load_failed"))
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

    let Some(doc) = pstate.doc.as_ref() else {
        return container(Space::new(Length::Fill, Length::Fill))
            .width(Length::Fill)
            .height(Length::Fill)
            .style(move |_t| theme.surface_style())
            .into();
    };

    let content: Element<'a, Message> = match pstate.view_mode {
        PhotometricViewMode::Polar => view_polar_panel(doc, pstate, log_scale, theme, i18n),
        PhotometricViewMode::WallWash => {
            view_wall_wash_panel(doc, pstate, wall_wash_handle, theme, i18n)
        }
        PhotometricViewMode::Split => row![
            view_polar_panel(doc, pstate, log_scale, theme, i18n),
            view_wall_wash_panel(doc, pstate, wall_wash_handle, theme, i18n),
        ]
        .spacing(12)
        .width(Length::Fill)
        .height(Length::Fill)
        .into(),
    };

    container(content)
        .width(Length::Fill)
        .height(Length::Fill)
        .padding(12)
        .style(move |_t| theme.surface_style())
        .into()
}

fn view_polar_panel<'a>(
    doc: &'a Arc<PhotometricDocument>,
    pstate: &'a PhotometricTabState,
    log_scale: bool,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let c90_col = secondary_curve_color(theme);
    let active_col = active_plane_color(theme);

    let toggle_c0 = legend_toggle(
        i18n.t("ies_polar_c0"),
        theme.accent,
        pstate.show_c0_c180,
        theme,
        Message::PhotometricToggleC0,
    );
    let toggle_c90 = legend_toggle(
        i18n.t("ies_polar_c90"),
        c90_col,
        pstate.show_c90_c270,
        theme,
        Message::PhotometricToggleC90,
    );

    let active_label = ltr_isolate(&format!("C{}°", pstate.active_h_angle.round() as i32));
    let header = row![
        icons::icon(icons::POLAR_PLOT, 14.0, theme.accent),
        ui_text(i18n.t("ies_mode_polar"))
            .size(12)
            .color(theme.text_primary)
            .wrapping(text::Wrapping::None),
        Space::with_width(Length::Fill),
        toggle_c0,
        toggle_c90,
        container(
            row![
                container(Space::new(Length::Fixed(8.0), Length::Fixed(3.0)))
                    .width(Length::Fixed(8.0))
                    .height(Length::Fixed(3.0))
                    .style(move |_t| container::Style {
                        background: Some(Background::Color(active_col)),
                        border: Border {
                            color: Color::TRANSPARENT,
                            width: 0.0,
                            radius: 2.0.into(),
                        },
                        ..Default::default()
                    }),
                ui_text(active_label)
                    .size(10)
                    .wrapping(text::Wrapping::None)
                    .color(active_col),
            ]
            .spacing(4)
            .align_y(Vertical::Center),
        )
        .padding([3, 6]),
    ]
    .spacing(8)
    .align_y(Vertical::Center);

    let plot = Canvas::new(PolarPlotCanvas {
        doc: Arc::clone(doc),
        show_c0_c180: pstate.show_c0_c180,
        show_c90_c270: pstate.show_c90_c270,
        active_h_angle: pstate.active_h_angle,
        log_scale,
        theme,
    })
    .width(Length::Fill)
    .height(Length::Fill);

    let scale_tag = if log_scale {
        i18n.t("ies_scale_log")
    } else {
        i18n.t("ies_scale_linear")
    };
    let footer = row![
        ui_text(format!(
            "{}: {}",
            i18n.t("ies_label_peak_candela"),
            ltr_isolate(&format!("{:.0} cd", doc.peak_candela))
        ))
        .size(11)
        .color(theme.text_muted),
        Space::with_width(Length::Fill),
        ui_text(scale_tag).size(10).color(theme.text_muted),
    ]
    .spacing(8)
    .align_y(Vertical::Center);

    container(
        column![header, plot, footer]
            .spacing(8)
            .padding(12)
            .width(Length::Fill)
            .height(Length::Fill),
    )
    .width(Length::FillPortion(1))
    .height(Length::Fill)
    .style(move |_t| theme.card_style(10.0))
    .into()
}

fn legend_toggle<'a>(
    label: &'a str,
    swatch_color: Color,
    active: bool,
    theme: ViewerTheme,
    msg: Message,
) -> Element<'a, Message> {
    let fg = if active {
        theme.text_primary
    } else {
        with_alpha(theme.text_muted, 0.55)
    };
    let bar_col = if active {
        swatch_color
    } else {
        with_alpha(swatch_color, 0.25)
    };
    button(
        row![
            container(Space::new(Length::Fixed(10.0), Length::Fixed(3.0)))
                .width(Length::Fixed(10.0))
                .height(Length::Fixed(3.0))
                .style(move |_t| container::Style {
                    background: Some(Background::Color(bar_col)),
                    border: Border {
                        color: Color::TRANSPARENT,
                        width: 0.0,
                        radius: 2.0.into(),
                    },
                    ..Default::default()
                }),
            ui_text(label)
                .size(10)
                .wrapping(text::Wrapping::None)
                .color(fg),
        ]
        .spacing(5)
        .align_y(Vertical::Center),
    )
    .padding([3, 7])
    .style(move |_t, status| theme.icon_button_style(active, false, status))
    .on_press(msg)
    .into()
}

fn view_wall_wash_panel<'a>(
    _doc: &'a Arc<PhotometricDocument>,
    pstate: &'a PhotometricTabState,
    handle: Option<&'a image::Handle>,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let exp_mult = 2.0_f32.powf(pstate.exposure).clamp(0.25, 4.0);
    let header = row![
        icons::icon(icons::LIGHTBULB, 14.0, theme.accent),
        ui_text(i18n.t("ies_mode_wall_wash"))
            .size(12)
            .color(theme.text_primary)
            .wrapping(text::Wrapping::None),
        Space::with_width(Length::Fill),
        ui_text(ltr_isolate(&format!(
            "{:.2} m  |  {:.2}x  |  {} K",
            pstate.wall_dist_m,
            exp_mult,
            pstate.kelvin_cct.round() as u32
        )))
        .size(10)
        .color(theme.text_muted)
        .wrapping(text::Wrapping::None),
    ]
    .spacing(8)
    .align_y(Vertical::Center);

    let stage: Element<'a, Message> = if let Some(h) = handle {
        let img = image(h.clone())
            .content_fit(ContentFit::Contain)
            .width(Length::Fill)
            .height(Length::Fill);

        // Subtle meter scale markings along the left edge of the wall wash preview
        let scale_overlay = Canvas::new(WallScaleOverlay {
            wall_dist_m: pstate.wall_dist_m,
            mount_height_m: pstate.mount_height_m,
            theme,
        })
        .width(Length::Fill)
        .height(Length::Fill);

        container(
            stack![img, scale_overlay]
                .width(Length::Fill)
                .height(Length::Fill),
        )
        .width(Length::Fill)
        .height(Length::Fill)
        .style(move |_t| container::Style {
            background: Some(Background::Color(rgb8(8, 8, 10))),
            border: Border {
                color: theme.border,
                width: 1.0,
                radius: 7.0.into(),
            },
            ..Default::default()
        })
        .into()
    } else {
        container(
            ui_text(i18n.t("ies_loading"))
                .size(12)
                .color(theme.text_muted),
        )
        .width(Length::Fill)
        .height(Length::Fill)
        .center_x(Length::Fill)
        .center_y(Length::Fill)
        .style(move |_t| container::Style {
            background: Some(Background::Color(theme.surface_bg)),
            border: Border {
                color: theme.border,
                width: 1.0,
                radius: 7.0.into(),
            },
            ..Default::default()
        })
        .into()
    };

    let wall_half_w = (pstate.mount_height_m * 1.15)
        .max(pstate.wall_dist_m * 1.8)
        .max(1.5);
    let wall_h = pstate.mount_height_m * 1.12;
    let footer = row![
        ui_text(ltr_isolate(&format!(
            "0.0 m .. {:.1} m W  x  {:.1} m H",
            wall_half_w * 2.0,
            wall_h
        )))
        .size(10)
        .color(theme.text_muted),
        Space::with_width(Length::Fill),
        ui_text(format!(
            "{}: {}",
            i18n.t("ies_wall_distance"),
            ltr_isolate(&format!("{:.2} m", pstate.wall_dist_m))
        ))
        .size(10)
        .color(theme.text_muted),
    ]
    .spacing(8)
    .align_y(Vertical::Center);

    container(
        column![header, stage, footer]
            .spacing(8)
            .padding(Padding::from(12))
            .width(Length::Fill)
            .height(Length::Fill),
    )
    .width(Length::FillPortion(1))
    .height(Length::Fill)
    .style(move |_t| theme.card_style(10.0))
    .into()
}

struct PolarPlotCanvas {
    doc: Arc<PhotometricDocument>,
    show_c0_c180: bool,
    show_c90_c270: bool,
    active_h_angle: f32,
    log_scale: bool,
    theme: ViewerTheme,
}

impl canvas::Program<Message> for PolarPlotCanvas {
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
        if width <= 40.0 || height <= 40.0 {
            return vec![frame.into_geometry()];
        }

        let center = Point::new(width * 0.5, height * 0.5);
        let max_radius = ((width.min(height) * 0.5) - 34.0).max(20.0);
        let max_cd = self.doc.peak_candela.max(1.0);

        // 1. 15° radial lines (every 30° slightly stronger + degree labels)
        for step in 0..24 {
            let deg = -180.0 + (step as f32) * 15.0;
            let rad = deg.to_radians();
            let outer = Point::new(
                center.x + rad.sin() * max_radius,
                center.y + rad.cos() * max_radius,
            );
            let major = step % 2 == 0;
            let alpha = if major { 0.30 } else { 0.13 };
            frame.stroke(
                &Path::line(center, outer),
                Stroke::default()
                    .with_color(with_alpha(self.theme.border, alpha + 0.25))
                    .with_width(if major { 1.0 } else { 0.7 }),
            );
            if major && deg >= 0.0 {
                let lbl_r = max_radius + 15.0;
                let lp = Point::new(
                    center.x + rad.sin() * lbl_r - 10.0,
                    center.y + rad.cos() * lbl_r - 6.0,
                );
                frame.fill_text(CanvasText {
                    content: format!("{}°", deg as i32),
                    position: lp,
                    color: self.theme.text_muted,
                    size: 10.0.into(),
                    shaping: text::Shaping::Advanced,
                    ..CanvasText::default()
                });
                if deg > 0.0 && deg < 180.0 {
                    let lpm = Point::new(
                        center.x - rad.sin() * lbl_r - 10.0,
                        center.y + rad.cos() * lbl_r - 6.0,
                    );
                    frame.fill_text(CanvasText {
                        content: format!("{}°", deg as i32),
                        position: lpm,
                        color: self.theme.text_muted,
                        size: 10.0.into(),
                        shaping: text::Shaping::Advanced,
                        ..CanvasText::default()
                    });
                }
            }
        }

        // 2. Concentric candela rings + value labels
        let fracs: [f32; 4] = if self.log_scale {
            [0.1, 0.25, 0.5, 1.0]
        } else {
            [0.25, 0.5, 0.75, 1.0]
        };
        for &frac in &fracs {
            let cd = max_cd * frac;
            let r = polar_norm_radius(cd, max_cd, self.log_scale) * max_radius;
            let ring = Path::circle(center, r);
            frame.stroke(
                &ring,
                Stroke::default()
                    .with_color(with_alpha(
                        if frac >= 0.99 {
                            self.theme.text_muted
                        } else {
                            self.theme.border
                        },
                        if frac >= 0.99 { 0.55 } else { 0.75 },
                    ))
                    .with_width(1.0),
            );
            frame.fill_text(CanvasText {
                content: if cd >= 100.0 {
                    format!("{cd:.0}")
                } else {
                    format!("{cd:.1}")
                },
                position: Point::new(center.x + 4.0, center.y + r - 13.0),
                color: with_alpha(self.theme.text_muted, 0.9),
                size: 9.5.into(),
                shaping: text::Shaping::Advanced,
                ..CanvasText::default()
            });
        }

        let draw_curve = |frame: &mut Frame, h_deg: f32, color: Color, fill_alpha: f32, width_px: f32| {
            let pts = self.doc.polar_curve(h_deg, 180);
            if pts.len() < 3 {
                return;
            }
            let path = Path::new(|builder| {
                for (i, &(ang, cd)) in pts.iter().enumerate() {
                    let pt = polar_candela_point(center, max_radius, ang, cd, max_cd, self.log_scale);
                    if i == 0 {
                        builder.move_to(pt);
                    } else {
                        builder.line_to(pt);
                    }
                }
                builder.close();
            });
            if fill_alpha > 0.0 {
                frame.fill(
                    &path,
                    fill::Fill {
                        style: fill::Style::Solid(with_alpha(color, fill_alpha)),
                        rule: fill::Rule::NonZero,
                    },
                );
            }
            frame.stroke(&path, Stroke::default().with_color(color).with_width(width_px));
        };

        // 3. Secondary C90-C270 & Primary C0-C180 curves
        let c90_color = secondary_curve_color(self.theme);
        if self.show_c90_c270 {
            draw_curve(&mut frame, 90.0, c90_color, 0.14, 2.0);
        }
        if self.show_c0_c180 {
            draw_curve(&mut frame, 0.0, self.theme.accent, 0.18, 2.2);
        }

        // 4. Active C-plane highlight curve when stepped to a custom plane
        let h_mod = self.active_h_angle.rem_euclid(180.0);
        if h_mod > 0.5 && (h_mod - 90.0).abs() > 0.5 {
            draw_curve(
                &mut frame,
                self.active_h_angle,
                active_plane_color(self.theme),
                0.08,
                2.0,
            );
        }

        // Center luminaire origin dot
        frame.fill(&Path::circle(center, 3.0), self.theme.text_primary);

        vec![frame.into_geometry()]
    }
}

struct WallScaleOverlay {
    wall_dist_m: f32,
    mount_height_m: f32,
    theme: ViewerTheme,
}

impl canvas::Program<Message> for WallScaleOverlay {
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
        if width <= 40.0 || height <= 40.0 {
            return vec![frame.into_geometry()];
        }

        let wall_h = self.mount_height_m * 1.12;
        let max_m = wall_h.floor().max(1.0) as i32;
        let label_col = with_alpha(rgb8(245, 245, 247), 0.72);
        let tick_col = with_alpha(rgb8(245, 245, 247), 0.35);

        for m in 0..=max_m {
            let y_frac = 1.0 - (m as f32 / wall_h);
            let y = y_frac * height;
            if y < 6.0 || y > height - 6.0 {
                continue;
            }
            frame.stroke(
                &Path::line(Point::new(8.0, y), Point::new(20.0, y)),
                Stroke::default().with_color(tick_col).with_width(1.0),
            );
            frame.fill_text(CanvasText {
                content: format!("{m}m"),
                position: Point::new(24.0, y - 6.0),
                color: label_col,
                size: 9.5.into(),
                shaping: text::Shaping::Advanced,
                ..CanvasText::default()
            });
        }

        // Bottom horizontal wall-distance reference badge
        frame.fill_text(CanvasText {
            content: format!("d = {:.2}m", self.wall_dist_m),
            position: Point::new((width - 68.0).max(12.0), height - 18.0),
            color: with_alpha(self.theme.text_primary, 0.75),
            size: 9.5.into(),
            shaping: text::Shaping::Advanced,
            ..CanvasText::default()
        });

        vec![frame.into_geometry()]
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn polar_projection_places_nadir_bottom_zenith_top_and_90_sides() {
        let c = Point::new(200.0, 200.0);
        let r = 100.0;

        let nadir = polar_candela_point(c, r, 0.0, 1000.0, 1000.0, false);
        assert!((nadir.x - 200.0).abs() < 1e-4);
        assert!((nadir.y - 300.0).abs() < 1e-4);

        let right = polar_candela_point(c, r, 90.0, 1000.0, 1000.0, false);
        assert!((right.x - 300.0).abs() < 1e-4);
        assert!((right.y - 200.0).abs() < 1e-4);

        let left = polar_candela_point(c, r, -90.0, 1000.0, 1000.0, false);
        assert!((left.x - 100.0).abs() < 1e-4);
        assert!((left.y - 200.0).abs() < 1e-4);

        let zenith = polar_candela_point(c, r, 180.0, 1000.0, 1000.0, false);
        assert!((zenith.x - 200.0).abs() < 1e-4);
        assert!((zenith.y - 100.0).abs() < 1e-4);

        // Log scale boosts low candela readings visibly relative to linear
        let lin_low = polar_norm_radius(50.0, 1000.0, false);
        let log_low = polar_norm_radius(50.0, 1000.0, true);
        assert!(log_low > lin_low * 5.0);
    }
}
