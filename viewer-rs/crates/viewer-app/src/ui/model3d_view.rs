use std::path::Path;
use std::sync::Arc;

use iced::alignment::{Horizontal, Vertical};
use iced::mouse;
use iced::widget::canvas::{self, Frame, Geometry, Path as CanvasPath, Stroke};
use iced::widget::{button, column, container, row, slider, stack, text, Canvas, Space};
use iced::{Background, Border, Element, Length, Padding, Point, Rectangle, Renderer, Shadow, Theme};
use viewer_core::model3d::Model3DLoadStage;
use viewer_core::{IblEnvironment, Model3DFormat, Model3DTabState, Scene3D, TabId};

use crate::i18n::{ltr_isolate, I18n};
use crate::icons;
use crate::message::Message;
use crate::state::{Model3DStudioState, TabEntry};
use crate::theme::{rgb8, ui_text, with_alpha, ViewerTheme};
use crate::ui::model3d_gpu::{view_model3d_shader, Model3DProgram, SnapshotSlot};

/// Returns `true` ONLY while the active tab is a 3D model actively loading (no scene, no error).
/// Dropping the frame subscription immediately once loaded or errored keeps idle GPU usage at 0%.
pub fn should_request_loading_frames(
    active_is_3d: bool,
    model3d_loading: bool,
    has_scene: bool,
    has_error: bool,
) -> bool {
    active_is_3d && model3d_loading && !has_scene && !has_error
}

/// Resolve the localized loading-stage subtitle key for an active 3D model load.
/// Prefers the live backend stage from `Model3DScheduler::current_stage` when present,
/// falling back cleanly to the model format or file extension.
pub fn model3d_loading_stage_key(
    stage: Option<Model3DLoadStage>,
    format: Option<Model3DFormat>,
    path: &Path,
) -> &'static str {
    if let Some(s) = stage {
        return match s {
            Model3DLoadStage::ConvertingBlend => "m3d_loading_blender",
            Model3DLoadStage::ConvertingAssimp => "m3d_loading_assimp",
            Model3DLoadStage::DecompressingGltf => "m3d_loading_gltf_decompress",
            Model3DLoadStage::Loading => "m3d_loading",
        };
    }
    if let Some(fmt) = format {
        if fmt.is_blender_backend() {
            return "m3d_loading_blender";
        }
        if fmt.is_assimp_backend() {
            return "m3d_loading_assimp";
        }
        if matches!(fmt, Model3DFormat::Glb | Model3DFormat::Gltf) {
            return "m3d_loading_gltf_decompress";
        }
        return "m3d_loading";
    }
    match path
        .extension()
        .and_then(|e| e.to_str())
        .map(|e| e.to_ascii_lowercase())
        .as_deref()
    {
        Some("blend" | "usd" | "usda" | "usdc" | "usdz" | "abc") => "m3d_loading_blender",
        Some(
            "dae" | "kmz" | "3ds" | "wrl" | "x" | "bvh" | "lwo" | "md3" | "md5mesh" | "smd"
            | "ase" | "ac" | "nff",
        ) => "m3d_loading_assimp",
        Some("glb" | "gltf") => "m3d_loading_gltf_decompress",
        _ => "m3d_loading",
    }
}

/// Format an elapsed loading time in seconds as `1.4s` (safe for negative or non-finite inputs).
pub fn format_loading_elapsed(elapsed_secs: f32) -> String {
    let clamped = if elapsed_secs.is_finite() {
        elapsed_secs.max(0.0)
    } else {
        0.0
    };
    format!("{clamped:.1}s")
}

/// Cube corner coordinates in `[-1, 1]^3` for the animated loading wireframe.
const CUBE_VERTICES: [[f32; 3]; 8] = [
    [-1.0, -1.0, -1.0],
    [1.0, -1.0, -1.0],
    [1.0, 1.0, -1.0],
    [-1.0, 1.0, -1.0],
    [-1.0, -1.0, 1.0],
    [1.0, -1.0, 1.0],
    [1.0, 1.0, 1.0],
    [-1.0, 1.0, 1.0],
];

/// Edge index pairs connecting the 8 unit-cube vertices.
const CUBE_EDGES: [(usize, usize); 12] = [
    (0, 1),
    (1, 2),
    (2, 3),
    (3, 0),
    (4, 5),
    (5, 6),
    (6, 7),
    (7, 4),
    (0, 4),
    (1, 5),
    (2, 6),
    (3, 7),
];

/// Perspective-project the 8 wireframe cube corners at animation time `t` seconds.
/// Returns `(screen_pos, rotated_z)` where larger `z` is closer to the viewer.
fn project_cube_vertices(center: Point, half_extent: f32, t: f32) -> [(Point, f32); 8] {
    let ay = t * 1.15;
    let ax = t * 0.68 + 0.35;
    let az = (t * 0.9).sin() * 0.22;
    let (sy, cy) = ay.sin_cos();
    let (sx, cx) = ax.sin_cos();
    let (sz, cz) = az.sin_cos();

    let mut out = [(center, 0.0); 8];
    for (i, &[vx, vy, vz]) in CUBE_VERTICES.iter().enumerate() {
        // Rotate around Y
        let x1 = vx * cy + vz * sy;
        let z1 = -vx * sy + vz * cy;
        let y1 = vy;
        // Rotate around X
        let y2 = y1 * cx - z1 * sx;
        let z2 = y1 * sx + z1 * cx;
        let x2 = x1;
        // Gentle roll around Z
        let x3 = x2 * cz - y2 * sz;
        let y3 = x2 * sz + y2 * cz;

        let perspective = 3.4 / (3.4 - z2);
        let px = center.x + x3 * half_extent * perspective;
        let py = center.y + y3 * half_extent * perspective;
        out[i] = (Point::new(px, py), z2);
    }
    out
}

/// Native `iced::widget::Canvas` live animated 3D loading indicator:
/// rotating perspective wireframe cube + pulsing tilted orbital ring in `ViewerTheme` tokens.
struct LoadingCubeCanvas {
    elapsed_secs: f32,
    theme: ViewerTheme,
}

impl canvas::Program<Message> for LoadingCubeCanvas {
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
        let center = Point::new(bounds.width * 0.5, bounds.height * 0.5);
        let base_r = bounds.width.min(bounds.height) * 0.5;
        let t = if self.elapsed_secs.is_finite() {
            self.elapsed_secs.max(0.0)
        } else {
            0.0
        };

        // 1. Soft inner backdrop disc so the wireframe pops cleanly off the viewport surface
        let halo_r = base_r * 0.80;
        frame.fill(
            &CanvasPath::circle(center, halo_r),
            with_alpha(self.theme.tab_active_bg, 0.65),
        );

        // 2. Subtle outer reference ring
        let outer_r = base_r * 0.80;
        frame.stroke(
            &CanvasPath::circle(center, outer_r),
            Stroke::default()
                .with_width(1.25)
                .with_color(with_alpha(self.theme.border, 0.90)),
        );

        // 3. Pulsing tilted orbital ring + rotating accent sweep arc + head beacon dot
        let pulse = (t * 2.4).sin() * 0.5 + 0.5;
        let orbit_rx = base_r * (0.72 + pulse * 0.055);
        let orbit_ry = orbit_rx * 0.36;
        let orbit_tilt = -0.42 + (t * 0.55).sin() * 0.10;
        let (ts, tc) = orbit_tilt.sin_cos();
        let orbit_pt = |angle: f32| -> Point {
            let lx = angle.cos() * orbit_rx;
            let ly = angle.sin() * orbit_ry;
            Point::new(center.x + lx * tc - ly * ts, center.y + lx * ts + ly * tc)
        };

        let ring_steps = 64usize;
        let ring_path = CanvasPath::new(|builder| {
            builder.move_to(orbit_pt(0.0));
            for i in 1..=ring_steps {
                let a = (i as f32 / ring_steps as f32) * std::f32::consts::TAU;
                builder.line_to(orbit_pt(a));
            }
        });
        frame.stroke(
            &ring_path,
            Stroke::default()
                .with_width(1.2)
                .with_color(with_alpha(self.theme.accent, 0.22 + pulse * 0.22)),
        );

        let sweep_head = t * 2.1;
        let sweep_len = 1.65_f32;
        let sweep_steps = 20usize;
        for s in 0..sweep_steps {
            let frac0 = s as f32 / sweep_steps as f32;
            let frac1 = (s + 1) as f32 / sweep_steps as f32;
            let a0 = sweep_head - (1.0 - frac0) * sweep_len;
            let a1 = sweep_head - (1.0 - frac1) * sweep_len;
            let seg = CanvasPath::line(orbit_pt(a0), orbit_pt(a1));
            frame.stroke(
                &seg,
                Stroke::default()
                    .with_width(1.3 + frac1 * 1.4)
                    .with_color(with_alpha(self.theme.accent, 0.08 + frac1 * 0.85)),
            );
        }
        let head_pt = orbit_pt(sweep_head);
        frame.fill(
            &CanvasPath::circle(head_pt, 3.2 + pulse * 1.1),
            with_alpha(self.theme.accent, 0.30),
        );
        frame.fill(&CanvasPath::circle(head_pt, 2.2), self.theme.text_primary);

        // 4. Depth-sorted rotating 3D perspective wireframe cube
        let cube_half = base_r * 0.27;
        let projected = project_cube_vertices(center, cube_half, t);
        let mut sorted_edges: [(usize, usize, f32); 12] = [(0, 0, 0.0); 12];
        for (idx, &(a, b)) in CUBE_EDGES.iter().enumerate() {
            sorted_edges[idx] = (a, b, (projected[a].1 + projected[b].1) * 0.5);
        }
        sorted_edges.sort_by(|x, y| x.2.total_cmp(&y.2));

        let max_z = 1.732_f32;
        for (a, b, mid_z) in sorted_edges {
            let depth = ((mid_z / max_z) * 0.5 + 0.5).clamp(0.0, 1.0);
            let p0 = projected[a].0;
            let p1 = projected[b].0;
            let width = 1.15 + depth * 1.05;
            let alpha = 0.28 + depth * 0.68;
            frame.stroke(
                &CanvasPath::line(p0, p1),
                Stroke::default()
                    .with_width(width)
                    .with_color(with_alpha(self.theme.accent, alpha)),
            );
            if depth > 0.62 {
                frame.stroke(
                    &CanvasPath::line(p0, p1),
                    Stroke::default()
                        .with_width(0.8)
                        .with_color(with_alpha(self.theme.text_primary, (depth - 0.62) * 1.4)),
                );
            }
        }

        // 5. Depth-scaled corner vertex nodes
        let mut verts_sorted: Vec<(Point, f32)> = projected.to_vec();
        verts_sorted.sort_by(|x, y| x.1.total_cmp(&y.1));
        for (pt, vz) in verts_sorted {
            let depth = ((vz / max_z) * 0.5 + 0.5).clamp(0.0, 1.0);
            let dot_r = 1.3 + depth * 1.35;
            let col = if depth > 0.72 {
                with_alpha(self.theme.text_primary, 0.85)
            } else {
                with_alpha(self.theme.accent, 0.35 + depth * 0.55)
            };
            frame.fill(&CanvasPath::circle(pt, dot_r), col);
        }

        vec![frame.into_geometry()]
    }
}

/// Main 3D Model viewport: shows live animated loading/error states, the native `wgpu` PBR shader
/// canvas, and the auto-appearing floating bottom animation bar (ONLY when `!scene.animations.is_empty()`).
#[allow(clippy::too_many_arguments)]
pub fn view_model3d_canvas<'a>(
    entry: &'a TabEntry,
    mstate: &'a Model3DTabState,
    studio: &'a Model3DStudioState,
    ibl_id: u64,
    ibl: Arc<IblEnvironment>,
    scene: Option<&'a Arc<Scene3D>>,
    scene_generation: u64,
    morph_revision: u64,
    live_tab_ids: Vec<TabId>,
    snapshot_request_id: u64,
    snapshot_slot: SnapshotSlot,
    loading_stage: Option<Model3DLoadStage>,
    loading_elapsed_secs: f32,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    if entry.model3d_loading && scene.is_none() {
        let stage_key = model3d_loading_stage_key(
            loading_stage,
            entry.meta.model3d_format,
            &entry.meta.path,
        );
        let elapsed_lbl = format_loading_elapsed(loading_elapsed_secs);
        let pulse = (loading_elapsed_secs.max(0.0) * 3.0).sin() * 0.5 + 0.5;
        let indicator = Canvas::new(LoadingCubeCanvas {
            elapsed_secs: loading_elapsed_secs,
            theme,
        })
        .width(Length::Fixed(136.0))
        .height(Length::Fixed(136.0));

        let timer_pill = container(
            row![
                container(Space::new(Length::Fixed(6.0), Length::Fixed(6.0))).style(move |_t| {
                    container::Style {
                        background: Some(Background::Color(with_alpha(
                            theme.accent,
                            0.45 + pulse * 0.55,
                        ))),
                        border: Border {
                            color: with_alpha(theme.accent, 0.25),
                            width: 0.0,
                            radius: 3.0.into(),
                        },
                        ..Default::default()
                    }
                }),
                ui_text(ltr_isolate(&elapsed_lbl))
                    .size(11)
                    .wrapping(text::Wrapping::None)
                    .color(theme.text_muted),
            ]
            .spacing(6)
            .align_y(Vertical::Center),
        )
        .padding([4, 10])
        .style(move |_t| container::Style {
            background: Some(Background::Color(theme.tab_active_bg)),
            border: Border {
                color: theme.border,
                width: 1.0,
                radius: 10.0.into(),
            },
            ..Default::default()
        });

        let mut content_col = vec![
            indicator.into(),
            ui_text(i18n.t(stage_key))
                .size(14)
                .color(theme.text_primary)
                .into(),
        ];
        if !entry.meta.title.trim().is_empty() {
            content_col.push(
                ui_text(ltr_isolate(&entry.meta.title))
                    .size(11)
                    .wrapping(text::Wrapping::None)
                    .color(theme.text_muted)
                    .into(),
            );
        }
        content_col.push(timer_pill.into());

        return container(
            column(content_col)
                .spacing(10)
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
        studio: studio.clone(),
        ibl_id,
        ibl,
        morph_revision,
        live_tab_ids,
        theme,
        snapshot_request_id,
        snapshot_slot,
    };

    let mut layers: Vec<Element<'a, Message>> = vec![view_model3d_shader(program)];

    // Active Measure-Mode subtle pill overlay (top-right)
    if studio.measure_mode {
        let count = studio.measure_points.len();
        let lbl = format!("{} ({count}/3)", i18n.t("m3d_measure"));
        layers.push(
            container(
                container(
                    row![
                        icons::icon(icons::RULER, 12.0, theme.accent),
                        ui_text(ltr_isolate(&lbl))
                            .size(11)
                            .wrapping(text::Wrapping::None)
                            .color(theme.text_primary),
                    ]
                    .spacing(6)
                    .align_y(Vertical::Center),
                )
                .padding([4, 10])
                .style(move |_t| container::Style {
                    background: Some(Background::Color(with_alpha(theme.tab_active_bg, 0.9))),
                    border: Border {
                        color: with_alpha(theme.accent, 0.7),
                        width: 1.0,
                        radius: 6.0.into(),
                    },
                    ..Default::default()
                }),
            )
            .width(Length::Fill)
            .height(Length::Fill)
            .align_x(Horizontal::Right)
            .align_y(Vertical::Top)
            .padding(10)
            .into(),
        );
    }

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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn loading_frame_subscription_stops_when_loaded_or_errored() {
        assert!(should_request_loading_frames(true, true, false, false));
        assert!(!should_request_loading_frames(false, true, false, false));
        assert!(!should_request_loading_frames(true, false, false, false));
        assert!(!should_request_loading_frames(true, true, true, false));
        assert!(!should_request_loading_frames(true, true, false, true));
    }

    #[test]
    fn stage_key_prefers_live_backend_stage_then_format_and_ext() {
        assert_eq!(
            model3d_loading_stage_key(
                Some(Model3DLoadStage::ConvertingBlend),
                Some(Model3DFormat::Glb),
                Path::new("a.glb"),
            ),
            "m3d_loading_blender"
        );
        assert_eq!(
            model3d_loading_stage_key(
                Some(Model3DLoadStage::ConvertingAssimp),
                Some(Model3DFormat::Wrl),
                Path::new("a.wrl"),
            ),
            "m3d_loading_assimp"
        );
        assert_eq!(
            model3d_loading_stage_key(
                Some(Model3DLoadStage::DecompressingGltf),
                Some(Model3DFormat::Glb),
                Path::new("a.glb"),
            ),
            "m3d_loading_gltf_decompress"
        );
        assert_eq!(
            model3d_loading_stage_key(
                Some(Model3DLoadStage::Loading),
                Some(Model3DFormat::Blend),
                Path::new("a.blend"),
            ),
            "m3d_loading"
        );
        assert_eq!(
            model3d_loading_stage_key(None, Some(Model3DFormat::Blend), Path::new("x.blend")),
            "m3d_loading_blender"
        );
        assert_eq!(
            model3d_loading_stage_key(None, Some(Model3DFormat::Dae), Path::new("x.dae")),
            "m3d_loading_assimp"
        );
        assert_eq!(
            model3d_loading_stage_key(None, Some(Model3DFormat::Obj), Path::new("x.obj")),
            "m3d_loading"
        );
        assert_eq!(
            model3d_loading_stage_key(None, None, Path::new("x.USDZ")),
            "m3d_loading_blender"
        );
        assert_eq!(
            model3d_loading_stage_key(None, None, Path::new("x.GLB")),
            "m3d_loading_gltf_decompress"
        );
    }

    #[test]
    fn elapsed_timer_formats_cleanly() {
        assert_eq!(format_loading_elapsed(0.0), "0.0s");
        assert_eq!(format_loading_elapsed(1.42), "1.4s");
        assert_eq!(format_loading_elapsed(-2.0), "0.0s");
        assert_eq!(format_loading_elapsed(f32::NAN), "0.0s");
    }

    #[test]
    fn projected_cube_vertices_stay_finite_and_centered() {
        let center = Point::new(68.0, 68.0);
        let pts = project_cube_vertices(center, 20.0, 1.25);
        for (p, z) in pts {
            assert!(p.x.is_finite() && p.y.is_finite() && z.is_finite());
            let dist = ((p.x - center.x).powi(2) + (p.y - center.y).powi(2)).sqrt();
            assert!(dist > 0.0 && dist < 80.0);
        }
    }
}
