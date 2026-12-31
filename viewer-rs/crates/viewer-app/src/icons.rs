use iced::widget::svg;
use iced::{Color, Length};

pub const WIN_MINIMIZE: &[u8] = include_bytes!("../assets/icons/win_minimize.svg");
pub const WIN_MAXIMIZE: &[u8] = include_bytes!("../assets/icons/win_maximize.svg");
pub const WIN_RESTORE: &[u8] = include_bytes!("../assets/icons/win_restore.svg");
pub const WIN_CLOSE: &[u8] = include_bytes!("../assets/icons/win_close.svg");
pub const PLUS: &[u8] = include_bytes!("../assets/icons/plus.svg");
pub const CHEVRON_DOWN: &[u8] = include_bytes!("../assets/icons/chevron_down.svg");
pub const SEARCH: &[u8] = include_bytes!("../assets/icons/search.svg");
pub const CLOSE: &[u8] = include_bytes!("../assets/icons/close.svg");
pub const PLAY: &[u8] = include_bytes!("../assets/icons/play.svg");
pub const PAUSE: &[u8] = include_bytes!("../assets/icons/pause.svg");
pub const STEP_PREV: &[u8] = include_bytes!("../assets/icons/step_prev.svg");
pub const STEP_NEXT: &[u8] = include_bytes!("../assets/icons/step_next.svg");
pub const ROTATE_LEFT: &[u8] = include_bytes!("../assets/icons/rotate_left.svg");
pub const ROTATE_RIGHT: &[u8] = include_bytes!("../assets/icons/rotate_right.svg");
pub const FLIP_H: &[u8] = include_bytes!("../assets/icons/flip_h.svg");
pub const FLIP_V: &[u8] = include_bytes!("../assets/icons/flip_v.svg");
pub const CROP: &[u8] = include_bytes!("../assets/icons/crop.svg");
pub const COPY: &[u8] = include_bytes!("../assets/icons/copy.svg");
pub const SAVE: &[u8] = include_bytes!("../assets/icons/save.svg");
pub const COMPARE: &[u8] = include_bytes!("../assets/icons/compare.svg");
pub const PIN: &[u8] = include_bytes!("../assets/icons/pin.svg");
pub const BLINK: &[u8] = include_bytes!("../assets/icons/blink.svg");
pub const BACKDROP: &[u8] = include_bytes!("../assets/icons/backdrop.svg");
pub const PIXEL_GRID: &[u8] = include_bytes!("../assets/icons/pixel_grid.svg");
pub const INSPECTOR: &[u8] = include_bytes!("../assets/icons/inspector.svg");
pub const CONVERTER: &[u8] = include_bytes!("../assets/icons/converter.svg");
pub const FOLDER: &[u8] = include_bytes!("../assets/icons/folder.svg");
pub const IMAGE: &[u8] = include_bytes!("../assets/icons/image.svg");
pub const ALERT: &[u8] = include_bytes!("../assets/icons/alert.svg");
pub const FULLSCREEN: &[u8] = include_bytes!("../assets/icons/fullscreen.svg");
pub const ZOOM_FIT: &[u8] = include_bytes!("../assets/icons/zoom_fit.svg");
pub const RESET: &[u8] = include_bytes!("../assets/icons/reset.svg");

/// Render a crisp bundled SVG icon tinted with `color` at `size` px.
pub fn icon<'a>(bytes: &'static [u8], size: f32, color: Color) -> svg::Svg<'a> {
    svg::Svg::new(svg::Handle::from_memory(bytes))
        .width(Length::Fixed(size))
        .height(Length::Fixed(size))
        .style(move |_theme, _status| svg::Style { color: Some(color) })
}
