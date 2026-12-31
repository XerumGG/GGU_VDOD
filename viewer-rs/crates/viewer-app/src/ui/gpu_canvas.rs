use std::sync::Arc;
use std::time::Instant;

use bytemuck::{Pod, Zeroable};
use iced::advanced::Shell;
use iced::event;
use iced::mouse;
use iced::widget::shader::{self, wgpu, Viewport};
use iced::{Element, Length, Point, Rectangle};
use viewer_core::{
    BackdropMode, ChannelMode, CropRect, DecodedImage, PixelBuffer, Rotation, TabId, TonemapMode,
    TransformState,
};

use crate::message::{CompareMode, Message};
use crate::state::{
    active_pixel_buffer, effective_image_size, make_crop_rect, sample_transformed_pixel,
};
use crate::theme::{color_to_vec4, ViewerTheme};

pub const VIEWPORT_WGSL: &str = include_str!("../../shaders/image_viewport.wgsl");

/// GPU uniform payload matching `ViewportUniforms` in `shaders/image_viewport.wgsl`.
#[repr(C)]
#[derive(Debug, Clone, Copy, Pod, Zeroable)]
pub struct ViewportUniforms {
    pub viewport_rect: [f32; 4],
    pub image_a_size: [f32; 4],
    pub image_b_size: [f32; 4],
    pub camera: [f32; 4],
    pub hdr_params: [f32; 4],
    pub flags: [u32; 4],
    pub extra_flags: [u32; 4],
    pub crop_rect: [f32; 4],
    pub crop_overlay: [f32; 4],
    pub color_surface: [f32; 4],
    pub color_checker_a: [f32; 4],
    pub color_checker_b: [f32; 4],
    pub color_accent: [f32; 4],
    pub color_border: [f32; 4],
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct TextureKey {
    tab_id: TabId,
    generation: u64,
    frame_idx: usize,
}

struct GpuTextureSlot {
    key: TextureKey,
    _texture: wgpu::Texture,
    view: wgpu::TextureView,
    width: u32,
    height: u32,
    is_hdr: bool,
}

struct ViewportPipeline {
    render_pipeline: wgpu::RenderPipeline,
    target_format: wgpu::TextureFormat,
    bind_group_layout: wgpu::BindGroupLayout,
    uniform_buffer: wgpu::Buffer,
    _dummy_texture: wgpu::Texture,
    dummy_view: wgpu::TextureView,
    slot_a: Option<GpuTextureSlot>,
    slot_b: Option<GpuTextureSlot>,
    bind_group: Option<wgpu::BindGroup>,
}

impl ViewportPipeline {
    fn new(device: &wgpu::Device, queue: &wgpu::Queue, format: wgpu::TextureFormat) -> Self {
        let shader_module = device.create_shader_module(wgpu::ShaderModuleDescriptor {
            label: Some("ggu_image_viewport_wgsl"),
            source: wgpu::ShaderSource::Wgsl(VIEWPORT_WGSL.into()),
        });

        let bind_group_layout = device.create_bind_group_layout(&wgpu::BindGroupLayoutDescriptor {
            label: Some("ggu_viewport_bgl"),
            entries: &[
                wgpu::BindGroupLayoutEntry {
                    binding: 0,
                    visibility: wgpu::ShaderStages::FRAGMENT,
                    ty: wgpu::BindingType::Buffer {
                        ty: wgpu::BufferBindingType::Uniform,
                        has_dynamic_offset: false,
                        min_binding_size: None,
                    },
                    count: None,
                },
                wgpu::BindGroupLayoutEntry {
                    binding: 1,
                    visibility: wgpu::ShaderStages::FRAGMENT,
                    ty: wgpu::BindingType::Texture {
                        sample_type: wgpu::TextureSampleType::Float { filterable: false },
                        view_dimension: wgpu::TextureViewDimension::D2,
                        multisampled: false,
                    },
                    count: None,
                },
                wgpu::BindGroupLayoutEntry {
                    binding: 2,
                    visibility: wgpu::ShaderStages::FRAGMENT,
                    ty: wgpu::BindingType::Texture {
                        sample_type: wgpu::TextureSampleType::Float { filterable: false },
                        view_dimension: wgpu::TextureViewDimension::D2,
                        multisampled: false,
                    },
                    count: None,
                },
            ],
        });

        let pipeline_layout = device.create_pipeline_layout(&wgpu::PipelineLayoutDescriptor {
            label: Some("ggu_viewport_pipeline_layout"),
            bind_group_layouts: &[&bind_group_layout],
            push_constant_ranges: &[],
        });

        let render_pipeline = device.create_render_pipeline(&wgpu::RenderPipelineDescriptor {
            label: Some("ggu_viewport_pipeline"),
            layout: Some(&pipeline_layout),
            vertex: wgpu::VertexState {
                module: &shader_module,
                entry_point: "vs_main",
                buffers: &[],
            },
            primitive: wgpu::PrimitiveState {
                topology: wgpu::PrimitiveTopology::TriangleList,
                strip_index_format: None,
                front_face: wgpu::FrontFace::Ccw,
                cull_mode: None,
                polygon_mode: wgpu::PolygonMode::Fill,
                unclipped_depth: false,
                conservative: false,
            },
            depth_stencil: None,
            multisample: wgpu::MultisampleState::default(),
            fragment: Some(wgpu::FragmentState {
                module: &shader_module,
                entry_point: "fs_main",
                targets: &[Some(wgpu::ColorTargetState {
                    format,
                    blend: Some(wgpu::BlendState::REPLACE),
                    write_mask: wgpu::ColorWrites::ALL,
                })],
            }),
            multiview: None,
        });

        let uniform_buffer = device.create_buffer(&wgpu::BufferDescriptor {
            label: Some("ggu_viewport_uniforms"),
            size: std::mem::size_of::<ViewportUniforms>() as u64,
            usage: wgpu::BufferUsages::UNIFORM | wgpu::BufferUsages::COPY_DST,
            mapped_at_creation: false,
        });

        let (dummy_texture, dummy_view) = create_dummy_texture(device, queue);

        Self {
            render_pipeline,
            target_format: format,
            bind_group_layout,
            uniform_buffer,
            _dummy_texture: dummy_texture,
            dummy_view,
            slot_a: None,
            slot_b: None,
            bind_group: None,
        }
    }

    fn sync_texture_slot(
        device: &wgpu::Device,
        queue: &wgpu::Queue,
        slot: &mut Option<GpuTextureSlot>,
        key: TextureKey,
        decoded: &DecodedImage,
    ) -> bool {
        if slot.as_ref().is_some_and(|s| s.key == key) {
            return false;
        }
        let buf = active_pixel_buffer(decoded, key.frame_idx);
        let uploaded = upload_pixel_buffer(device, queue, key, buf);
        *slot = Some(uploaded);
        true
    }

    fn rebuild_bind_group(&mut self, device: &wgpu::Device) {
        let view_a = self
            .slot_a
            .as_ref()
            .map(|s| &s.view)
            .unwrap_or(&self.dummy_view);
        let view_b = self
            .slot_b
            .as_ref()
            .map(|s| &s.view)
            .unwrap_or(&self.dummy_view);

        self.bind_group = Some(device.create_bind_group(&wgpu::BindGroupDescriptor {
            label: Some("ggu_viewport_bg"),
            layout: &self.bind_group_layout,
            entries: &[
                wgpu::BindGroupEntry {
                    binding: 0,
                    resource: self.uniform_buffer.as_entire_binding(),
                },
                wgpu::BindGroupEntry {
                    binding: 1,
                    resource: wgpu::BindingResource::TextureView(view_a),
                },
                wgpu::BindGroupEntry {
                    binding: 2,
                    resource: wgpu::BindingResource::TextureView(view_b),
                },
            ],
        }));
    }
}

fn create_dummy_texture(
    device: &wgpu::Device,
    queue: &wgpu::Queue,
) -> (wgpu::Texture, wgpu::TextureView) {
    let size = wgpu::Extent3d {
        width: 1,
        height: 1,
        depth_or_array_layers: 1,
    };
    let texture = device.create_texture(&wgpu::TextureDescriptor {
        label: Some("ggu_dummy_1x1"),
        size,
        mip_level_count: 1,
        sample_count: 1,
        dimension: wgpu::TextureDimension::D2,
        format: wgpu::TextureFormat::Rgba8Unorm,
        usage: wgpu::TextureUsages::TEXTURE_BINDING | wgpu::TextureUsages::COPY_DST,
        view_formats: &[],
    });
    let pixel: [u8; 4] = [0, 0, 0, 0];
    queue.write_texture(
        wgpu::ImageCopyTexture {
            texture: &texture,
            mip_level: 0,
            origin: wgpu::Origin3d::ZERO,
            aspect: wgpu::TextureAspect::All,
        },
        &pixel,
        wgpu::ImageDataLayout {
            offset: 0,
            bytes_per_row: Some(4),
            rows_per_image: Some(1),
        },
        size,
    );
    let view = texture.create_view(&wgpu::TextureViewDescriptor::default());
    (texture, view)
}

/// Build an exact unpadded `wgpu::ImageDataLayout` for `queue.write_texture`.
/// `queue.write_texture` handles internal row padding automatically; passing a 256-aligned
/// `bytes_per_row` against an unpadded pixel buffer would cause diagonal row shear on
/// non-256-aligned widths (such as `420x260`).
fn unpadded_texture_layout(width: u32, height: u32, bytes_per_pixel: u32) -> wgpu::ImageDataLayout {
    wgpu::ImageDataLayout {
        offset: 0,
        bytes_per_row: Some(width * bytes_per_pixel),
        rows_per_image: Some(height),
    }
}

fn upload_pixel_buffer(
    device: &wgpu::Device,
    queue: &wgpu::Queue,
    key: TextureKey,
    buffer: &PixelBuffer,
) -> GpuTextureSlot {
    let width = buffer.width().max(1);
    let height = buffer.height().max(1);
    let extent = wgpu::Extent3d {
        width,
        height,
        depth_or_array_layers: 1,
    };

    match buffer {
        PixelBuffer::Rgba8 { data, .. } => {
            let texture = device.create_texture(&wgpu::TextureDescriptor {
                label: Some("ggu_image_rgba8"),
                size: extent,
                mip_level_count: 1,
                sample_count: 1,
                dimension: wgpu::TextureDimension::D2,
                format: wgpu::TextureFormat::Rgba8Unorm,
                usage: wgpu::TextureUsages::TEXTURE_BINDING | wgpu::TextureUsages::COPY_DST,
                view_formats: &[],
            });
            queue.write_texture(
                wgpu::ImageCopyTexture {
                    texture: &texture,
                    mip_level: 0,
                    origin: wgpu::Origin3d::ZERO,
                    aspect: wgpu::TextureAspect::All,
                },
                data,
                unpadded_texture_layout(width, height, 4),
                extent,
            );
            let view = texture.create_view(&wgpu::TextureViewDescriptor::default());
            GpuTextureSlot {
                key,
                _texture: texture,
                view,
                width,
                height,
                is_hdr: false,
            }
        }
        PixelBuffer::Rgba32F { data, .. } => {
            let texture = device.create_texture(&wgpu::TextureDescriptor {
                label: Some("ggu_image_rgba32f"),
                size: extent,
                mip_level_count: 1,
                sample_count: 1,
                dimension: wgpu::TextureDimension::D2,
                format: wgpu::TextureFormat::Rgba32Float,
                usage: wgpu::TextureUsages::TEXTURE_BINDING | wgpu::TextureUsages::COPY_DST,
                view_formats: &[],
            });
            let bytes: &[u8] = bytemuck::cast_slice(data);
            queue.write_texture(
                wgpu::ImageCopyTexture {
                    texture: &texture,
                    mip_level: 0,
                    origin: wgpu::Origin3d::ZERO,
                    aspect: wgpu::TextureAspect::All,
                },
                bytes,
                unpadded_texture_layout(width, height, 16),
                extent,
            );
            let view = texture.create_view(&wgpu::TextureViewDescriptor::default());
            GpuTextureSlot {
                key,
                _texture: texture,
                view,
                width,
                height,
                is_hdr: true,
            }
        }
    }
}

/// GPU primitive submitted each frame to `iced_wgpu`.
#[derive(Debug)]
pub struct ViewportPrimitive {
    primary_key: TextureKey,
    primary_image: Arc<DecodedImage>,
    reference: Option<(TextureKey, Arc<DecodedImage>)>,
    pan: [f32; 2],
    zoom: f32,
    channel: ChannelMode,
    exposure: f32,
    gamma: f32,
    tonemap: TonemapMode,
    backdrop: BackdropMode,
    pixel_art_lock: bool,
    transform: TransformState,
    compare_mode: CompareMode,
    split_pos: f32,
    blink_show_ref: bool,
    crop_overlay: Option<CropRect>,
    theme: ViewerTheme,
}

impl shader::Primitive for ViewportPrimitive {
    fn prepare(
        &self,
        device: &wgpu::Device,
        queue: &wgpu::Queue,
        format: wgpu::TextureFormat,
        storage: &mut shader::Storage,
        bounds: &Rectangle,
        viewport: &Viewport,
    ) {
        let needs_init = storage
            .get::<ViewportPipeline>()
            .is_none_or(|p| p.target_format != format);
        if needs_init {
            storage.store(ViewportPipeline::new(device, queue, format));
        }

        let pipeline = storage
            .get_mut::<ViewportPipeline>()
            .expect("ViewportPipeline stored");

        let mut dirty_bg = pipeline.bind_group.is_none();
        if ViewportPipeline::sync_texture_slot(
            device,
            queue,
            &mut pipeline.slot_a,
            self.primary_key,
            &self.primary_image,
        ) {
            dirty_bg = true;
        }

        if let Some((ref_key, ref_img)) = &self.reference {
            if ViewportPipeline::sync_texture_slot(
                device,
                queue,
                &mut pipeline.slot_b,
                *ref_key,
                ref_img,
            ) {
                dirty_bg = true;
            }
        } else if pipeline.slot_b.is_some() {
            pipeline.slot_b = None;
            dirty_bg = true;
        }

        if dirty_bg {
            pipeline.rebuild_bind_group(device);
        }

        let scale = viewport.scale_factor() as f32;
        let (raw_w, raw_h, is_hdr_a) = pipeline
            .slot_a
            .as_ref()
            .map(|s| (s.width, s.height, s.is_hdr))
            .unwrap_or((1, 1, false));
        let (ref_w, ref_h, has_ref, is_hdr_b) = pipeline
            .slot_b
            .as_ref()
            .map(|s| (s.width as f32, s.height as f32, 1.0f32, if s.is_hdr { 1.0f32 } else { 0.0 }))
            .unwrap_or((1.0, 1.0, 0.0, 0.0));

        let (view_w, view_h) = effective_image_size(raw_w, raw_h, &self.transform);

        let channel_u32 = match self.channel {
            ChannelMode::Rgba => 0,
            ChannelMode::Rgb => 1,
            ChannelMode::Red => 2,
            ChannelMode::Green => 3,
            ChannelMode::Blue => 4,
            ChannelMode::Alpha => 5,
            ChannelMode::Luminance => 6,
        };
        let tonemap_u32 = match self.tonemap {
            TonemapMode::Aces => 0,
            TonemapMode::Reinhard => 1,
            TonemapMode::AgX => 2,
            TonemapMode::LinearClamp => 3,
        };
        let backdrop_u32 = match self.backdrop {
            BackdropMode::CheckerDark => 0,
            BackdropMode::CheckerLight => 1,
            BackdropMode::SolidBlack => 2,
            BackdropMode::SolidWhite => 3,
            BackdropMode::SolidGray => 4,
        };
        let compare_u32 = match self.compare_mode {
            CompareMode::Off => 0,
            CompareMode::SplitWipe => 1,
            CompareMode::Blink => {
                if self.blink_show_ref {
                    3
                } else {
                    2
                }
            }
        };
        let rot_u32 = match self.transform.rotation {
            Rotation::Deg0 => 0,
            Rotation::Deg90 => 1,
            Rotation::Deg180 => 2,
            Rotation::Deg270 => 3,
        };
        let mut bitflags = 0u32;
        if self.transform.flip_h {
            bitflags |= 1;
        }
        if self.transform.flip_v {
            bitflags |= 2;
        }
        if format.is_srgb() {
            bitflags |= 4;
        }

        let crop_rect = self
            .transform
            .crop
            .map(|c| [c.x as f32, c.y as f32, c.width as f32, c.height as f32])
            .unwrap_or([0.0, 0.0, 0.0, 0.0]);
        let crop_overlay = self
            .crop_overlay
            .map(|c| [c.x as f32, c.y as f32, c.width as f32, c.height as f32])
            .unwrap_or([0.0, 0.0, 0.0, 0.0]);

        let uniforms = ViewportUniforms {
            viewport_rect: [
                bounds.x * scale,
                bounds.y * scale,
                bounds.width * scale,
                bounds.height * scale,
            ],
            image_a_size: [raw_w as f32, raw_h as f32, view_w as f32, view_h as f32],
            image_b_size: [ref_w, ref_h, has_ref, is_hdr_b],
            camera: [
                self.pan[0] * scale,
                self.pan[1] * scale,
                self.zoom * scale,
                self.split_pos.clamp(0.0, 1.0),
            ],
            hdr_params: [
                self.exposure,
                self.gamma,
                if is_hdr_a { 1.0 } else { 0.0 },
                scale,
            ],
            flags: [channel_u32, tonemap_u32, backdrop_u32, compare_u32],
            extra_flags: [
                if self.pixel_art_lock { 1 } else { 0 },
                rot_u32,
                bitflags,
                0,
            ],
            crop_rect,
            crop_overlay,
            color_surface: color_to_vec4(self.theme.surface_bg),
            color_checker_a: color_to_vec4(self.theme.checker_a),
            color_checker_b: color_to_vec4(self.theme.checker_b),
            color_accent: color_to_vec4(self.theme.accent),
            color_border: color_to_vec4(self.theme.border),
        };

        queue.write_buffer(&pipeline.uniform_buffer, 0, bytemuck::bytes_of(&uniforms));
    }

    fn render(
        &self,
        encoder: &mut wgpu::CommandEncoder,
        storage: &shader::Storage,
        target: &wgpu::TextureView,
        clip_bounds: &Rectangle<u32>,
    ) {
        if clip_bounds.width == 0 || clip_bounds.height == 0 {
            return;
        }
        let Some(pipeline) = storage.get::<ViewportPipeline>() else {
            return;
        };
        let Some(bind_group) = pipeline.bind_group.as_ref() else {
            return;
        };

        let mut pass = encoder.begin_render_pass(&wgpu::RenderPassDescriptor {
            label: Some("ggu_viewport_render_pass"),
            color_attachments: &[Some(wgpu::RenderPassColorAttachment {
                view: target,
                resolve_target: None,
                ops: wgpu::Operations {
                    load: wgpu::LoadOp::Load,
                    store: wgpu::StoreOp::Store,
                },
            })],
            depth_stencil_attachment: None,
            timestamp_writes: None,
            occlusion_query_set: None,
        });

        pass.set_scissor_rect(
            clip_bounds.x,
            clip_bounds.y,
            clip_bounds.width,
            clip_bounds.height,
        );
        pass.set_viewport(
            clip_bounds.x as f32,
            clip_bounds.y as f32,
            clip_bounds.width as f32,
            clip_bounds.height as f32,
            0.0,
            1.0,
        );
        pass.set_pipeline(&pipeline.render_pipeline);
        pass.set_bind_group(0, bind_group, &[]);
        pass.draw(0..3, 0..1);
    }
}

/// Interactive state retained by the `iced::widget::Shader` widget.
#[derive(Debug, Default)]
pub struct ViewportInteractionState {
    dragging_pan: bool,
    dragging_split: bool,
    dragging_crop: bool,
    drag_start_cursor: Option<Point>,
    drag_start_pan: [f32; 2],
    crop_start_img: Option<[f32; 2]>,
    last_click_time: Option<Instant>,
    last_click_pos: Option<Point>,
    last_hover_coord: Option<(u32, u32)>,
}

/// Shader program props passed from application view each frame.
pub struct ViewportProgram {
    pub tab_id: TabId,
    pub generation: u64,
    pub frame_idx: usize,
    pub primary_image: Arc<DecodedImage>,
    pub reference: Option<(TabId, u64, usize, Arc<DecodedImage>)>,
    pub pan: [f32; 2],
    pub zoom: f32,
    pub channel: ChannelMode,
    pub exposure: f32,
    pub gamma: f32,
    pub tonemap: TonemapMode,
    pub backdrop: BackdropMode,
    pub pixel_art_lock: bool,
    pub transform: TransformState,
    pub compare_mode: CompareMode,
    pub split_pos: f32,
    pub blink_show_ref: bool,
    pub crop_mode: bool,
    pub draft_crop: Option<CropRect>,
    pub theme: ViewerTheme,
}

impl ViewportProgram {
    fn view_dimensions(&self) -> (u32, u32) {
        let buf = active_pixel_buffer(&self.primary_image, self.frame_idx);
        effective_image_size(buf.width(), buf.height(), &self.transform)
    }

    fn screen_to_view_image(&self, cursor_local: Point, bounds: Rectangle) -> [f32; 2] {
        let (vw, vh) = self.view_dimensions();
        let zoom = self.zoom.max(0.001);
        let vx = (cursor_local.x - bounds.width * 0.5 - self.pan[0]) / zoom + vw as f32 * 0.5;
        let vy = (cursor_local.y - bounds.height * 0.5 - self.pan[1]) / zoom + vh as f32 * 0.5;
        [vx, vy]
    }
}

impl shader::Program<Message> for ViewportProgram {
    type State = ViewportInteractionState;
    type Primitive = ViewportPrimitive;

    fn update(
        &self,
        state: &mut Self::State,
        event: shader::Event,
        bounds: Rectangle,
        cursor: mouse::Cursor,
        _shell: &mut Shell<'_, Message>,
    ) -> (event::Status, Option<Message>) {
        let shader::Event::Mouse(mouse_event) = event else {
            return (event::Status::Ignored, None);
        };

        match mouse_event {
            mouse::Event::WheelScrolled { delta } => {
                let Some(local) = cursor.position_in(bounds) else {
                    return (event::Status::Ignored, None);
                };
                let lines = match delta {
                    mouse::ScrollDelta::Lines { y, .. } => y,
                    mouse::ScrollDelta::Pixels { y, .. } => y / 40.0,
                };
                if lines.abs() < 0.001 {
                    return (event::Status::Ignored, None);
                }

                let old_zoom = self.zoom.max(0.02);
                let factor = 1.16f32.powf(lines.clamp(-8.0, 8.0));
                let new_zoom = (old_zoom * factor).clamp(0.02, 64.0);
                let ratio = new_zoom / old_zoom;

                let rel_x = local.x - bounds.width * 0.5;
                let rel_y = local.y - bounds.height * 0.5;
                let new_pan = [
                    rel_x - (rel_x - self.pan[0]) * ratio,
                    rel_y - (rel_y - self.pan[1]) * ratio,
                ];
                return (
                    event::Status::Captured,
                    Some(Message::CanvasZoom { new_zoom, new_pan }),
                );
            }
            mouse::Event::ButtonPressed(mouse::Button::Left) => {
                let Some(local) = cursor.position_in(bounds) else {
                    return (event::Status::Ignored, None);
                };

                // Check double-click (toggle Fit <-> 100%)
                let now = Instant::now();
                if let (Some(prev_t), Some(prev_p)) = (state.last_click_time, state.last_click_pos) {
                    let dt = now.duration_since(prev_t).as_millis();
                    let dist = ((local.x - prev_p.x).powi(2) + (local.y - prev_p.y).powi(2)).sqrt();
                    if dt <= 320 && dist <= 6.0 && !self.crop_mode {
                        state.last_click_time = None;
                        state.last_click_pos = None;
                        return (
                            event::Status::Captured,
                            Some(Message::CanvasDoubleClick {
                                viewport_w: bounds.width,
                                viewport_h: bounds.height,
                            }),
                        );
                    }
                }
                state.last_click_time = Some(now);
                state.last_click_pos = Some(local);

                // Split wipe divider grab
                if self.compare_mode == CompareMode::SplitWipe && self.reference.is_some() {
                    let split_x = bounds.width * self.split_pos;
                    if (local.x - split_x).abs() <= 10.0 {
                        state.dragging_split = true;
                        return (event::Status::Captured, None);
                    }
                }

                // Interactive crop drag
                if self.crop_mode {
                    let img_pt = self.screen_to_view_image(local, bounds);
                    state.dragging_crop = true;
                    state.crop_start_img = Some(img_pt);
                    return (event::Status::Captured, Some(Message::UpdateDraftCrop(None)));
                }

                // Pan drag
                state.dragging_pan = true;
                state.drag_start_cursor = Some(local);
                state.drag_start_pan = self.pan;
                return (event::Status::Captured, None);
            }
            mouse::Event::ButtonPressed(mouse::Button::Middle) => {
                let Some(local) = cursor.position_in(bounds) else {
                    return (event::Status::Ignored, None);
                };
                state.dragging_pan = true;
                state.drag_start_cursor = Some(local);
                state.drag_start_pan = self.pan;
                return (event::Status::Captured, None);
            }
            mouse::Event::ButtonReleased(mouse::Button::Left | mouse::Button::Middle) => {
                let was_dragging = state.dragging_pan || state.dragging_split || state.dragging_crop;
                state.dragging_pan = false;
                state.dragging_split = false;
                state.dragging_crop = false;
                state.drag_start_cursor = None;
                state.crop_start_img = None;
                if was_dragging {
                    return (event::Status::Captured, None);
                }
            }
            mouse::Event::CursorMoved { .. } => {
                let Some(pos) = cursor.position() else {
                    return (event::Status::Ignored, None);
                };
                let local = Point::new(pos.x - bounds.x, pos.y - bounds.y);

                if state.dragging_split {
                    let ratio = (local.x / bounds.width.max(1.0)).clamp(0.02, 0.98);
                    return (
                        event::Status::Captured,
                        Some(Message::SetSplitPosition(ratio)),
                    );
                }

                if state.dragging_crop {
                    if let Some(start) = state.crop_start_img {
                        let cur = self.screen_to_view_image(local, bounds);
                        let (vw, vh) = self.view_dimensions();
                        let rect = make_crop_rect(start, cur, vw, vh);
                        return (
                            event::Status::Captured,
                            Some(Message::UpdateDraftCrop(rect)),
                        );
                    }
                }

                if state.dragging_pan {
                    if let Some(start) = state.drag_start_cursor {
                        let dx = local.x - start.x;
                        let dy = local.y - start.y;
                        return (
                            event::Status::Captured,
                            Some(Message::CanvasPan([
                                state.drag_start_pan[0] + dx,
                                state.drag_start_pan[1] + dy,
                            ])),
                        );
                    }
                }

                // Hover Pixel Loupe coordinate sampling
                if cursor.position_in(bounds).is_some() {
                    let [vx, vy] = self.screen_to_view_image(local, bounds);
                    let sample = sample_transformed_pixel(
                        &self.primary_image,
                        self.frame_idx,
                        vx,
                        vy,
                        &self.transform,
                    );
                    let coord = sample.map(|s| (s.x, s.y));
                    if coord != state.last_hover_coord {
                        state.last_hover_coord = coord;
                        return (event::Status::Ignored, Some(Message::CanvasHoverPixel(sample)));
                    }
                } else if state.last_hover_coord.is_some() {
                    state.last_hover_coord = None;
                    return (event::Status::Ignored, Some(Message::CanvasHoverPixel(None)));
                }
            }
            mouse::Event::CursorLeft if state.last_hover_coord.is_some() => {
                state.last_hover_coord = None;
                return (event::Status::Ignored, Some(Message::CanvasHoverPixel(None)));
            }
            _ => {}
        }

        (event::Status::Ignored, None)
    }

    fn draw(
        &self,
        _state: &Self::State,
        _cursor: mouse::Cursor,
        _bounds: Rectangle,
    ) -> Self::Primitive {
        ViewportPrimitive {
            primary_key: TextureKey {
                tab_id: self.tab_id,
                generation: self.generation,
                frame_idx: self.frame_idx,
            },
            primary_image: Arc::clone(&self.primary_image),
            reference: self.reference.as_ref().map(|(id, gen, frame, img)| {
                (
                    TextureKey {
                        tab_id: *id,
                        generation: *gen,
                        frame_idx: *frame,
                    },
                    Arc::clone(img),
                )
            }),
            pan: self.pan,
            zoom: self.zoom,
            channel: self.channel,
            exposure: self.exposure,
            gamma: self.gamma,
            tonemap: self.tonemap,
            backdrop: self.backdrop,
            pixel_art_lock: self.pixel_art_lock,
            transform: self.transform,
            compare_mode: self.compare_mode,
            split_pos: self.split_pos,
            blink_show_ref: self.blink_show_ref,
            crop_overlay: if self.crop_mode { self.draft_crop } else { None },
            theme: self.theme,
        }
    }

    fn mouse_interaction(
        &self,
        state: &Self::State,
        bounds: Rectangle,
        cursor: mouse::Cursor,
    ) -> mouse::Interaction {
        if state.dragging_split {
            return mouse::Interaction::ResizingHorizontally;
        }
        if state.dragging_pan {
            return mouse::Interaction::Grabbing;
        }
        if self.crop_mode {
            return mouse::Interaction::Crosshair;
        }
        if let Some(local) = cursor.position_in(bounds) {
            if self.compare_mode == CompareMode::SplitWipe && self.reference.is_some() {
                let split_x = bounds.width * self.split_pos;
                if (local.x - split_x).abs() <= 10.0 {
                    return mouse::Interaction::ResizingHorizontally;
                }
            }
            return mouse::Interaction::Grab;
        }
        mouse::Interaction::default()
    }
}

/// Build the GPU shader canvas widget filling available space.
pub fn view_gpu_canvas<'a>(program: ViewportProgram) -> Element<'a, Message> {
    shader::Shader::new(program)
        .width(Length::Fill)
        .height(Length::Fill)
        .into()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn wgsl_shader_parses_and_validates_cleanly() {
        let module = naga::front::wgsl::parse_str(VIEWPORT_WGSL)
            .expect("image_viewport.wgsl failed to parse");
        let mut validator = naga::valid::Validator::new(
            naga::valid::ValidationFlags::all(),
            naga::valid::Capabilities::empty(),
        );
        validator
            .validate(&module)
            .expect("image_viewport.wgsl failed naga validation");

        // Ensure uniform buffer layout is strictly 16-byte aligned and 224 bytes
        assert_eq!(std::mem::size_of::<ViewportUniforms>(), 224);
        assert_eq!(std::mem::size_of::<ViewportUniforms>() % 16, 0);
    }

    #[test]
    fn texture_upload_layout_uses_exact_unpadded_row_stride_for_420x260() {
        let rgba8 = unpadded_texture_layout(420, 260, 4);
        assert_eq!(rgba8.offset, 0);
        assert_eq!(rgba8.bytes_per_row, Some(420 * 4));
        assert_eq!(rgba8.rows_per_image, Some(260));
        assert_ne!(rgba8.bytes_per_row.unwrap() % 256, 0);

        let rgba32f = unpadded_texture_layout(420, 260, 16);
        assert_eq!(rgba32f.offset, 0);
        assert_eq!(rgba32f.bytes_per_row, Some(420 * 16));
        assert_eq!(rgba32f.rows_per_image, Some(260));
    }
}
