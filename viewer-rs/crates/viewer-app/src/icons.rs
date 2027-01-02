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
pub const VIDEO: &[u8] = include_bytes!("../assets/icons/video.svg");
pub const VOLUME: &[u8] = include_bytes!("../assets/icons/volume.svg");
pub const VOLUME_MUTE: &[u8] = include_bytes!("../assets/icons/volume_mute.svg");
pub const LOOP_ICON: &[u8] = include_bytes!("../assets/icons/loop_icon.svg");
pub const SKIP_BACK: &[u8] = include_bytes!("../assets/icons/skip_back.svg");
pub const SKIP_FORWARD: &[u8] = include_bytes!("../assets/icons/skip_forward.svg");
pub const SUBTITLES: &[u8] = include_bytes!("../assets/icons/subtitles.svg");
pub const AUDIO_TRACK: &[u8] = include_bytes!("../assets/icons/audio_track.svg");
pub const SLIDERS: &[u8] = include_bytes!("../assets/icons/sliders.svg");
pub const CHAPTERS: &[u8] = include_bytes!("../assets/icons/chapters.svg");
pub const CAMERA: &[u8] = include_bytes!("../assets/icons/camera.svg");
pub const BOOKMARK: &[u8] = include_bytes!("../assets/icons/bookmark.svg");
pub const CLOCK: &[u8] = include_bytes!("../assets/icons/clock.svg");
pub const TRASH: &[u8] = include_bytes!("../assets/icons/trash.svg");
pub const SPEED: &[u8] = include_bytes!("../assets/icons/speed.svg");
pub const MUSIC: &[u8] = include_bytes!("../assets/icons/music.svg");
pub const WAVEFORM: &[u8] = include_bytes!("../assets/icons/waveform.svg");
pub const SPECTROGRAM: &[u8] = include_bytes!("../assets/icons/spectrogram.svg");
pub const SPLIT_VIEW: &[u8] = include_bytes!("../assets/icons/split_view.svg");
pub const LYRICS: &[u8] = include_bytes!("../assets/icons/lyrics.svg");
pub const DOCUMENT: &[u8] = include_bytes!("../assets/icons/document.svg");
pub const OUTLINE: &[u8] = include_bytes!("../assets/icons/outline.svg");
pub const THUMBNAILS: &[u8] = include_bytes!("../assets/icons/thumbnails.svg");
pub const SPREAD: &[u8] = include_bytes!("../assets/icons/spread.svg");
pub const SINGLE_PAGE: &[u8] = include_bytes!("../assets/icons/single_page.svg");
pub const CONTINUOUS: &[u8] = include_bytes!("../assets/icons/continuous.svg");
pub const SEPIA: &[u8] = include_bytes!("../assets/icons/sepia.svg");
pub const LOCK: &[u8] = include_bytes!("../assets/icons/lock.svg");
pub const COPY_TEXT: &[u8] = include_bytes!("../assets/icons/copy_text.svg");
pub const CODE: &[u8] = include_bytes!("../assets/icons/code.svg");
pub const TABLE: &[u8] = include_bytes!("../assets/icons/table.svg");
pub const TREE: &[u8] = include_bytes!("../assets/icons/tree.svg");
pub const DATABASE: &[u8] = include_bytes!("../assets/icons/database.svg");
pub const MARKDOWN: &[u8] = include_bytes!("../assets/icons/markdown.svg");
pub const WRAP: &[u8] = include_bytes!("../assets/icons/wrap.svg");
pub const CUBE: &[u8] = include_bytes!("../assets/icons/cube.svg");
pub const WIREFRAME: &[u8] = include_bytes!("../assets/icons/wireframe.svg");
pub const GRID: &[u8] = include_bytes!("../assets/icons/grid.svg");
pub const BBOX: &[u8] = include_bytes!("../assets/icons/bbox.svg");
pub const BONE: &[u8] = include_bytes!("../assets/icons/bone.svg");
pub const TURNTABLE: &[u8] = include_bytes!("../assets/icons/turntable.svg");
#[allow(dead_code)]
pub const SNAPSHOT: &[u8] = include_bytes!("../assets/icons/snapshot.svg");
pub const AXIS: &[u8] = include_bytes!("../assets/icons/axis.svg");
pub const RULER: &[u8] = include_bytes!("../assets/icons/ruler.svg");
pub const SLICE: &[u8] = include_bytes!("../assets/icons/slice.svg");
pub const EXPLODE: &[u8] = include_bytes!("../assets/icons/explode.svg");
pub const SUN: &[u8] = include_bytes!("../assets/icons/sun.svg");
pub const VIDEO_EXPORT: &[u8] = include_bytes!("../assets/icons/video_export.svg");
pub const ARCHIVE: &[u8] = include_bytes!("../assets/icons/archive.svg");
pub const FOLDER_UP: &[u8] = include_bytes!("../assets/icons/folder_up.svg");
pub const EXTRACT: &[u8] = include_bytes!("../assets/icons/extract.svg");
pub const PEEK: &[u8] = include_bytes!("../assets/icons/peek.svg");
pub const LIST_FLAT: &[u8] = include_bytes!("../assets/icons/list_flat.svg");
pub const FONT: &[u8] = include_bytes!("../assets/icons/font.svg");
pub const GLYPH_GRID: &[u8] = include_bytes!("../assets/icons/glyph_grid.svg");
pub const LIGHTBULB: &[u8] = include_bytes!("../assets/icons/lightbulb.svg");
pub const POLAR_PLOT: &[u8] = include_bytes!("../assets/icons/polar_plot.svg");

/// Render a crisp bundled SVG icon tinted with `color` at `size` px.
pub fn icon<'a>(bytes: &'static [u8], size: f32, color: Color) -> svg::Svg<'a> {
    svg::Svg::new(svg::Handle::from_memory(bytes))
        .width(Length::Fixed(size))
        .height(Length::Fixed(size))
        .style(move |_theme, _status| svg::Style { color: Some(color) })
}
