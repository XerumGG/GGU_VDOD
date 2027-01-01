use viewer_core::{DeinterlaceMode, VideoAspectMode, VideoMediaInfo, VideoTabState};

use crate::i18n::I18n;
use crate::theme::ViewerTheme;

/// Supported playback speed presets matching VLC parity.
pub const VIDEO_SPEEDS: [f64; 9] = [0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 3.0, 4.0];

/// Which native Win32 popup menu to show over the live video surface.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum VideoMenuKind {
    Speed,
    Audio,
    Subtitles,
    Aspect,
    Deinterlace,
    Context,
}

/// Action returned when the user selects an item from a native Win32 popup menu.
#[derive(Debug, Clone, Copy, PartialEq)]
pub enum NativeMenuAction {
    TogglePause,
    PrevTab,
    NextTab,
    SetSpeed(f64),
    SelectAudioTrack(Option<i64>),
    SelectSubTrack(Option<i64>),
    LoadExternalSub,
    SetAspect(VideoAspectMode),
    SetDeinterlace(DeinterlaceMode),
    RotateCw,
    FlipH,
    FlipV,
    TakeSnapshot,
    AbSetA,
    AbSetB,
    AbClear,
    OpenEffects,
    ToggleInspector,
    ToggleFullscreen,
}

const CMD_TOGGLE_PAUSE: u32 = 100;
const CMD_PREV_TAB: u32 = 101;
const CMD_NEXT_TAB: u32 = 102;
const CMD_LOAD_EXT_SUB: u32 = 103;
const CMD_ROTATE_CW: u32 = 104;
const CMD_FLIP_H: u32 = 105;
const CMD_FLIP_V: u32 = 106;
const CMD_TAKE_SNAPSHOT: u32 = 107;
const CMD_AB_SET_A: u32 = 108;
const CMD_AB_SET_B: u32 = 109;
const CMD_AB_CLEAR: u32 = 110;
const CMD_OPEN_EFFECTS: u32 = 111;
const CMD_TOGGLE_INSPECTOR: u32 = 112;
const CMD_TOGGLE_FULLSCREEN: u32 = 113;

const CMD_SPEED_BASE: u32 = 200;
const CMD_ASPECT_BASE: u32 = 300;
const CMD_DEINT_BASE: u32 = 310;
const CMD_AUDIO_BASE: u32 = 1000;
const CMD_SUB_BASE: u32 = 2000;

/// Deterministically encode a [`NativeMenuAction`] into a non-zero Win32 `HMENU` command ID.
pub fn encode_menu_command(action: NativeMenuAction) -> u32 {
    match action {
        NativeMenuAction::TogglePause => CMD_TOGGLE_PAUSE,
        NativeMenuAction::PrevTab => CMD_PREV_TAB,
        NativeMenuAction::NextTab => CMD_NEXT_TAB,
        NativeMenuAction::LoadExternalSub => CMD_LOAD_EXT_SUB,
        NativeMenuAction::RotateCw => CMD_ROTATE_CW,
        NativeMenuAction::FlipH => CMD_FLIP_H,
        NativeMenuAction::FlipV => CMD_FLIP_V,
        NativeMenuAction::TakeSnapshot => CMD_TAKE_SNAPSHOT,
        NativeMenuAction::AbSetA => CMD_AB_SET_A,
        NativeMenuAction::AbSetB => CMD_AB_SET_B,
        NativeMenuAction::AbClear => CMD_AB_CLEAR,
        NativeMenuAction::OpenEffects => CMD_OPEN_EFFECTS,
        NativeMenuAction::ToggleInspector => CMD_TOGGLE_INSPECTOR,
        NativeMenuAction::ToggleFullscreen => CMD_TOGGLE_FULLSCREEN,
        NativeMenuAction::SetSpeed(spd) => {
            let idx = VIDEO_SPEEDS
                .iter()
                .position(|&s| (s - spd).abs() < 0.01)
                .unwrap_or(3);
            CMD_SPEED_BASE + idx as u32
        }
        NativeMenuAction::SetAspect(mode) => {
            let off = match mode {
                VideoAspectMode::Auto => 0,
                VideoAspectMode::Ratio16x9 => 1,
                VideoAspectMode::Ratio4x3 => 2,
                VideoAspectMode::Ratio21x9 => 3,
                VideoAspectMode::Ratio1x1 => 4,
            };
            CMD_ASPECT_BASE + off
        }
        NativeMenuAction::SetDeinterlace(mode) => {
            let off = match mode {
                DeinterlaceMode::Off => 0,
                DeinterlaceMode::Auto => 1,
                DeinterlaceMode::On => 2,
            };
            CMD_DEINT_BASE + off
        }
        NativeMenuAction::SelectAudioTrack(id) => {
            let raw = id.unwrap_or(0).clamp(0, 999) as u32;
            CMD_AUDIO_BASE + raw
        }
        NativeMenuAction::SelectSubTrack(id) => {
            let raw = id.unwrap_or(0).clamp(0, 999) as u32;
            CMD_SUB_BASE + raw
        }
    }
}

/// Decode a Win32 `TrackPopupMenuEx` return command ID back into a [`NativeMenuAction`].
pub fn decode_menu_command(cmd: u32) -> Option<NativeMenuAction> {
    match cmd {
        0 => None,
        CMD_TOGGLE_PAUSE => Some(NativeMenuAction::TogglePause),
        CMD_PREV_TAB => Some(NativeMenuAction::PrevTab),
        CMD_NEXT_TAB => Some(NativeMenuAction::NextTab),
        CMD_LOAD_EXT_SUB => Some(NativeMenuAction::LoadExternalSub),
        CMD_ROTATE_CW => Some(NativeMenuAction::RotateCw),
        CMD_FLIP_H => Some(NativeMenuAction::FlipH),
        CMD_FLIP_V => Some(NativeMenuAction::FlipV),
        CMD_TAKE_SNAPSHOT => Some(NativeMenuAction::TakeSnapshot),
        CMD_AB_SET_A => Some(NativeMenuAction::AbSetA),
        CMD_AB_SET_B => Some(NativeMenuAction::AbSetB),
        CMD_AB_CLEAR => Some(NativeMenuAction::AbClear),
        CMD_OPEN_EFFECTS => Some(NativeMenuAction::OpenEffects),
        CMD_TOGGLE_INSPECTOR => Some(NativeMenuAction::ToggleInspector),
        CMD_TOGGLE_FULLSCREEN => Some(NativeMenuAction::ToggleFullscreen),
        c if (CMD_SPEED_BASE..CMD_SPEED_BASE + VIDEO_SPEEDS.len() as u32).contains(&c) => {
            Some(NativeMenuAction::SetSpeed(
                VIDEO_SPEEDS[(c - CMD_SPEED_BASE) as usize],
            ))
        }
        c if (CMD_ASPECT_BASE..=CMD_ASPECT_BASE + 4).contains(&c) => {
            let mode = match c - CMD_ASPECT_BASE {
                0 => VideoAspectMode::Auto,
                1 => VideoAspectMode::Ratio16x9,
                2 => VideoAspectMode::Ratio4x3,
                3 => VideoAspectMode::Ratio21x9,
                _ => VideoAspectMode::Ratio1x1,
            };
            Some(NativeMenuAction::SetAspect(mode))
        }
        c if (CMD_DEINT_BASE..=CMD_DEINT_BASE + 2).contains(&c) => {
            let mode = match c - CMD_DEINT_BASE {
                0 => DeinterlaceMode::Off,
                1 => DeinterlaceMode::Auto,
                _ => DeinterlaceMode::On,
            };
            Some(NativeMenuAction::SetDeinterlace(mode))
        }
        c if (CMD_AUDIO_BASE..CMD_AUDIO_BASE + 1000).contains(&c) => {
            Some(NativeMenuAction::SelectAudioTrack(Some(
                (c - CMD_AUDIO_BASE) as i64,
            )))
        }
        c if (CMD_SUB_BASE..CMD_SUB_BASE + 1000).contains(&c) => {
            Some(NativeMenuAction::SelectSubTrack(Some(
                (c - CMD_SUB_BASE) as i64,
            )))
        }
        _ => None,
    }
}

/// Apply Windows 10/11 dark/light popup menu theming via `uxtheme.dll` ordinals 135 & 136
/// based on the active `ViewerTheme`'s `surface_bg` luminance.
#[cfg(windows)]
pub fn apply_win32_menu_theme(theme: ViewerTheme) {
    let lum =
        0.2126 * theme.surface_bg.r + 0.7152 * theme.surface_bg.g + 0.0722 * theme.surface_bg.b;
    // PreferredAppMode: 2 = ForceDark, 3 = ForceLight
    let preferred_mode: i32 = if lum < 0.5 { 2 } else { 3 };

    if let Ok(lib) = unsafe { libloading::os::windows::Library::new("uxtheme.dll") } {
        type FnSetPreferredAppMode = unsafe extern "system" fn(i32) -> i32;
        type FnFlushMenuThemes = unsafe extern "system" fn();

        if let Ok(set_mode) = unsafe { lib.get_ordinal::<FnSetPreferredAppMode>(135) } {
            unsafe {
                let _ = set_mode(preferred_mode);
            }
        }
        if let Ok(flush) = unsafe { lib.get_ordinal::<FnFlushMenuThemes>(136) } {
            unsafe {
                flush();
            }
        }
    }
}

#[cfg(not(windows))]
pub fn apply_win32_menu_theme(_theme: ViewerTheme) {}

/// Display one of the 6 native Win32 dark/light popup menus floating directly above the live
/// `libmpv` child `HWND` with zero video blackout and zero playback pause.
#[cfg(windows)]
pub fn show_video_native_menu(
    kind: VideoMenuKind,
    parent_hwnd: isize,
    vstate: &VideoTabState,
    info: Option<&VideoMediaInfo>,
    theme: ViewerTheme,
    i18n: &I18n,
) -> Option<NativeMenuAction> {
    use std::ptr;
    use windows_sys::Win32::Foundation::{HWND, POINT};
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        CreatePopupMenu, DestroyMenu, GetCursorPos, PostMessageW, SetForegroundWindow,
        TrackPopupMenuEx, TPM_LEFTALIGN, TPM_NONOTIFY, TPM_RETURNCMD, TPM_TOPALIGN, WM_NULL,
    };

    if parent_hwnd == 0 {
        return None;
    }

    apply_win32_menu_theme(theme);

    let root = unsafe { CreatePopupMenu() };
    if root.is_null() {
        return None;
    }

    match kind {
        VideoMenuKind::Speed => populate_speed_menu(root, vstate),
        VideoMenuKind::Audio => populate_audio_menu(root, vstate, info, i18n),
        VideoMenuKind::Subtitles => populate_subtitles_menu(root, vstate, info, i18n),
        VideoMenuKind::Aspect => populate_aspect_menu(root, vstate, i18n),
        VideoMenuKind::Deinterlace => populate_deinterlace_menu(root, vstate, i18n),
        VideoMenuKind::Context => populate_context_menu(root, vstate, info, i18n),
    }

    let mut pt = POINT { x: 0, y: 0 };
    unsafe {
        let _ = GetCursorPos(&mut pt);
        let hwnd = parent_hwnd as HWND;
        let _ = SetForegroundWindow(hwnd);
        let cmd = TrackPopupMenuEx(
            root,
            TPM_LEFTALIGN | TPM_TOPALIGN | TPM_RETURNCMD | TPM_NONOTIFY,
            pt.x,
            pt.y,
            hwnd,
            ptr::null(),
        );
        let _ = PostMessageW(hwnd, WM_NULL, 0, 0);
        let _ = DestroyMenu(root);
        if cmd > 0 {
            decode_menu_command(cmd as u32)
        } else {
            None
        }
    }
}

#[cfg(not(windows))]
pub fn show_video_native_menu(
    _kind: VideoMenuKind,
    _parent_hwnd: isize,
    _vstate: &VideoTabState,
    _info: Option<&VideoMediaInfo>,
    _theme: ViewerTheme,
    _i18n: &I18n,
) -> Option<NativeMenuAction> {
    None
}

/// Display a native Win32 dark/light popup menu for selecting audio playback speed (`0.25x..4x`).
#[cfg(windows)]
pub fn show_audio_speed_menu(
    parent_hwnd: isize,
    current_speed: f64,
    theme: ViewerTheme,
) -> Option<f64> {
    use std::ptr;
    use windows_sys::Win32::Foundation::{HWND, POINT};
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        CreatePopupMenu, DestroyMenu, GetCursorPos, PostMessageW, SetForegroundWindow,
        TrackPopupMenuEx, TPM_LEFTALIGN, TPM_NONOTIFY, TPM_RETURNCMD, TPM_TOPALIGN, WM_NULL,
    };

    if parent_hwnd == 0 {
        return None;
    }

    apply_win32_menu_theme(theme);

    let root = unsafe { CreatePopupMenu() };
    if root.is_null() {
        return None;
    }

    for &spd in &VIDEO_SPEEDS {
        let active = (current_speed - spd).abs() < 0.01;
        let lbl = if (spd - spd.round()).abs() < 0.01 {
            format!("{}x", spd.round() as u32)
        } else {
            format!("{spd}x")
        };
        append_item(root, &lbl, NativeMenuAction::SetSpeed(spd), active);
    }

    let mut pt = POINT { x: 0, y: 0 };
    unsafe {
        let _ = GetCursorPos(&mut pt);
        let hwnd = parent_hwnd as HWND;
        let _ = SetForegroundWindow(hwnd);
        let cmd = TrackPopupMenuEx(
            root,
            TPM_LEFTALIGN | TPM_TOPALIGN | TPM_RETURNCMD | TPM_NONOTIFY,
            pt.x,
            pt.y,
            hwnd,
            ptr::null(),
        );
        let _ = PostMessageW(hwnd, WM_NULL, 0, 0);
        let _ = DestroyMenu(root);
        if cmd > 0 {
            if let Some(NativeMenuAction::SetSpeed(spd)) = decode_menu_command(cmd as u32) {
                return Some(spd);
            }
        }
        None
    }
}

#[cfg(not(windows))]
pub fn show_audio_speed_menu(
    _parent_hwnd: isize,
    _current_speed: f64,
    _theme: ViewerTheme,
) -> Option<f64> {
    None
}

/// Display a native Win32 dark/light popup menu for selecting a Spreadsheet sheet or SQLite table.
#[cfg(windows)]
pub fn show_data_sheet_menu(
    parent_hwnd: isize,
    names: &[String],
    active: Option<&str>,
    theme: ViewerTheme,
) -> Option<String> {
    use std::ffi::OsStr;
    use std::os::windows::ffi::OsStrExt;
    use std::ptr;
    use windows_sys::Win32::Foundation::{HWND, POINT};
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        AppendMenuW, CreatePopupMenu, DestroyMenu, GetCursorPos, PostMessageW, SetForegroundWindow,
        TrackPopupMenuEx, MF_CHECKED, MF_STRING, MF_UNCHECKED, TPM_LEFTALIGN, TPM_NONOTIFY,
        TPM_RETURNCMD, TPM_TOPALIGN, WM_NULL,
    };

    if parent_hwnd == 0 || names.is_empty() {
        return None;
    }

    apply_win32_menu_theme(theme);

    let root = unsafe { CreatePopupMenu() };
    if root.is_null() {
        return None;
    }

    for (idx, name) in names.iter().enumerate() {
        let is_active = active == Some(name.as_str());
        let flags = MF_STRING | if is_active { MF_CHECKED } else { MF_UNCHECKED };
        let label = name.replace('&', "&&");
        let wide: Vec<u16> = OsStr::new(&label)
            .encode_wide()
            .chain(std::iter::once(0))
            .collect();
        unsafe {
            let _ = AppendMenuW(root, flags, idx + 1, wide.as_ptr());
        }
    }

    let mut pt = POINT { x: 0, y: 0 };
    unsafe {
        let _ = GetCursorPos(&mut pt);
        let hwnd = parent_hwnd as HWND;
        let _ = SetForegroundWindow(hwnd);
        let cmd = TrackPopupMenuEx(
            root,
            TPM_LEFTALIGN | TPM_TOPALIGN | TPM_RETURNCMD | TPM_NONOTIFY,
            pt.x,
            pt.y,
            hwnd,
            ptr::null(),
        );
        let _ = PostMessageW(hwnd, WM_NULL, 0, 0);
        let _ = DestroyMenu(root);
        if cmd > 0 {
            names.get((cmd - 1) as usize).cloned()
        } else {
            None
        }
    }
}

#[cfg(not(windows))]
pub fn show_data_sheet_menu(
    _parent_hwnd: isize,
    _names: &[String],
    _active: Option<&str>,
    _theme: ViewerTheme,
) -> Option<String> {
    None
}

/// Canonical diagnostic channel modes shown in the `Channels` Win32 popup menu.
pub const MODEL3D_CHANNEL_MODES: [viewer_core::ShadingMode; 5] = [
    viewer_core::ShadingMode::Albedo,
    viewer_core::ShadingMode::Metallic,
    viewer_core::ShadingMode::Roughness,
    viewer_core::ShadingMode::Backface,
    viewer_core::ShadingMode::Depth,
];

/// Deterministically encode a 3D diagnostic `ShadingMode` to a Win32 menu command ID.
pub fn encode_model3d_channel_cmd(mode: viewer_core::ShadingMode) -> u32 {
    4000 + mode.as_u32()
}

/// Decode a Win32 menu command ID back into a 3D diagnostic `ShadingMode`.
pub fn decode_model3d_channel_cmd(cmd: u32) -> Option<viewer_core::ShadingMode> {
    if (4000..=4008).contains(&cmd) {
        Some(viewer_core::ShadingMode::from_u32(cmd - 4000))
    } else {
        None
    }
}

/// Display a native Win32 dark/light popup menu for 3D diagnostic channels.
#[cfg(windows)]
pub fn show_model3d_channels_menu(
    parent_hwnd: isize,
    active: viewer_core::ShadingMode,
    theme: ViewerTheme,
    i18n: &I18n,
) -> Option<viewer_core::ShadingMode> {
    use std::ffi::OsStr;
    use std::os::windows::ffi::OsStrExt;
    use std::ptr;
    use windows_sys::Win32::Foundation::{HWND, POINT};
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        AppendMenuW, CreatePopupMenu, DestroyMenu, GetCursorPos, PostMessageW, SetForegroundWindow,
        TrackPopupMenuEx, MF_CHECKED, MF_STRING, MF_UNCHECKED, TPM_LEFTALIGN, TPM_NONOTIFY,
        TPM_RETURNCMD, TPM_TOPALIGN, WM_NULL,
    };

    if parent_hwnd == 0 {
        return None;
    }
    apply_win32_menu_theme(theme);
    let root = unsafe { CreatePopupMenu() };
    if root.is_null() {
        return None;
    }

    for mode in MODEL3D_CHANNEL_MODES {
        let key = match mode {
            viewer_core::ShadingMode::Albedo => "m3d_ch_albedo",
            viewer_core::ShadingMode::Metallic => "m3d_ch_metallic",
            viewer_core::ShadingMode::Roughness => "m3d_ch_roughness",
            viewer_core::ShadingMode::Backface => "m3d_ch_backface",
            viewer_core::ShadingMode::Depth => "m3d_ch_depth",
            _ => "m3d_shade_pbr",
        };
        let label = i18n.t(key).replace('&', "&&");
        let wide: Vec<u16> = OsStr::new(&label)
            .encode_wide()
            .chain(std::iter::once(0))
            .collect();
        let flags = MF_STRING | if active == mode { MF_CHECKED } else { MF_UNCHECKED };
        unsafe {
            let _ = AppendMenuW(root, flags, encode_model3d_channel_cmd(mode) as usize, wide.as_ptr());
        }
    }

    let mut pt = POINT { x: 0, y: 0 };
    unsafe {
        let _ = GetCursorPos(&mut pt);
        let hwnd = parent_hwnd as HWND;
        let _ = SetForegroundWindow(hwnd);
        let cmd = TrackPopupMenuEx(
            root,
            TPM_LEFTALIGN | TPM_TOPALIGN | TPM_RETURNCMD | TPM_NONOTIFY,
            pt.x,
            pt.y,
            hwnd,
            ptr::null(),
        );
        let _ = PostMessageW(hwnd, WM_NULL, 0, 0);
        let _ = DestroyMenu(root);
        if cmd > 0 {
            decode_model3d_channel_cmd(cmd as u32)
        } else {
            None
        }
    }
}

#[cfg(not(windows))]
pub fn show_model3d_channels_menu(
    _parent_hwnd: isize,
    _active: viewer_core::ShadingMode,
    _theme: ViewerTheme,
    _i18n: &I18n,
) -> Option<viewer_core::ShadingMode> {
    None
}

/// Display a native Win32 dark/light popup menu for selecting a 3D Animation clip index.
#[cfg(windows)]
pub fn show_model3d_clip_menu(
    parent_hwnd: isize,
    clip_names: &[String],
    active_idx: Option<usize>,
    theme: ViewerTheme,
) -> Option<usize> {
    use std::ffi::OsStr;
    use std::os::windows::ffi::OsStrExt;
    use std::ptr;
    use windows_sys::Win32::Foundation::{HWND, POINT};
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        AppendMenuW, CreatePopupMenu, DestroyMenu, GetCursorPos, PostMessageW, SetForegroundWindow,
        TrackPopupMenuEx, MF_CHECKED, MF_STRING, MF_UNCHECKED, TPM_LEFTALIGN, TPM_NONOTIFY,
        TPM_RETURNCMD, TPM_TOPALIGN, WM_NULL,
    };

    if parent_hwnd == 0 || clip_names.is_empty() {
        return None;
    }
    apply_win32_menu_theme(theme);
    let root = unsafe { CreatePopupMenu() };
    if root.is_null() {
        return None;
    }

    for (idx, name) in clip_names.iter().enumerate() {
        let label = name.replace('&', "&&");
        let wide: Vec<u16> = OsStr::new(&label)
            .encode_wide()
            .chain(std::iter::once(0))
            .collect();
        let flags = MF_STRING | if active_idx == Some(idx) { MF_CHECKED } else { MF_UNCHECKED };
        unsafe {
            let _ = AppendMenuW(root, flags, idx + 1, wide.as_ptr());
        }
    }

    let mut pt = POINT { x: 0, y: 0 };
    unsafe {
        let _ = GetCursorPos(&mut pt);
        let hwnd = parent_hwnd as HWND;
        let _ = SetForegroundWindow(hwnd);
        let cmd = TrackPopupMenuEx(
            root,
            TPM_LEFTALIGN | TPM_TOPALIGN | TPM_RETURNCMD | TPM_NONOTIFY,
            pt.x,
            pt.y,
            hwnd,
            ptr::null(),
        );
        let _ = PostMessageW(hwnd, WM_NULL, 0, 0);
        let _ = DestroyMenu(root);
        if cmd > 0 {
            Some((cmd - 1) as usize)
        } else {
            None
        }
    }
}

#[cfg(not(windows))]
pub fn show_model3d_clip_menu(
    _parent_hwnd: isize,
    _clip_names: &[String],
    _active_idx: Option<usize>,
    _theme: ViewerTheme,
) -> Option<usize> {
    None
}

/// Action returned by the native Win32 3D Lighting popup menu.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Model3DLightingAction {
    Preset(viewer_core::StudioLightPreset),
    LoadHdri,
    ToggleSkybox,
}

/// Display a native Win32 dark/light popup menu for 3D Studio IBL lighting presets, custom HDRI,
/// and Skybox visibility toggle.
#[cfg(windows)]
pub fn show_model3d_lighting_menu(
    parent_hwnd: isize,
    active_preset: Option<viewer_core::StudioLightPreset>,
    show_skybox: bool,
    theme: ViewerTheme,
    i18n: &I18n,
) -> Option<Model3DLightingAction> {
    use std::ffi::OsStr;
    use std::os::windows::ffi::OsStrExt;
    use std::ptr;
    use windows_sys::Win32::Foundation::{HWND, POINT};
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        AppendMenuW, CreatePopupMenu, DestroyMenu, GetCursorPos, PostMessageW, SetForegroundWindow,
        TrackPopupMenuEx, MF_CHECKED, MF_SEPARATOR, MF_STRING, MF_UNCHECKED, TPM_LEFTALIGN,
        TPM_NONOTIFY, TPM_RETURNCMD, TPM_TOPALIGN, WM_NULL,
    };

    if parent_hwnd == 0 {
        return None;
    }
    apply_win32_menu_theme(theme);
    let root = unsafe { CreatePopupMenu() };
    if root.is_null() {
        return None;
    }

    let add_str = |menu, id: usize, label: &str, checked: bool| {
        let escaped = label.replace('&', "&&");
        let wide: Vec<u16> = OsStr::new(&escaped)
            .encode_wide()
            .chain(std::iter::once(0))
            .collect();
        let flags = MF_STRING | if checked { MF_CHECKED } else { MF_UNCHECKED };
        unsafe {
            let _ = AppendMenuW(menu, flags, id, wide.as_ptr());
        }
    };

    add_str(
        root,
        1,
        i18n.t("m3d_light_softbox"),
        active_preset == Some(viewer_core::StudioLightPreset::StudioSoftbox),
    );
    add_str(
        root,
        2,
        i18n.t("m3d_light_sunset"),
        active_preset == Some(viewer_core::StudioLightPreset::WarmSunset),
    );
    add_str(
        root,
        3,
        i18n.t("m3d_light_neutral"),
        active_preset == Some(viewer_core::StudioLightPreset::NeutralLab),
    );
    unsafe {
        let _ = AppendMenuW(root, MF_SEPARATOR, 0, ptr::null());
    }
    add_str(root, 4, i18n.t("m3d_load_hdri"), false);
    add_str(root, 5, i18n.t("m3d_show_skybox"), show_skybox);

    let mut pt = POINT { x: 0, y: 0 };
    unsafe {
        let _ = GetCursorPos(&mut pt);
        let hwnd = parent_hwnd as HWND;
        let _ = SetForegroundWindow(hwnd);
        let cmd = TrackPopupMenuEx(
            root,
            TPM_LEFTALIGN | TPM_TOPALIGN | TPM_RETURNCMD | TPM_NONOTIFY,
            pt.x,
            pt.y,
            hwnd,
            ptr::null(),
        );
        let _ = PostMessageW(hwnd, WM_NULL, 0, 0);
        let _ = DestroyMenu(root);
        match cmd {
            1 => Some(Model3DLightingAction::Preset(
                viewer_core::StudioLightPreset::StudioSoftbox,
            )),
            2 => Some(Model3DLightingAction::Preset(
                viewer_core::StudioLightPreset::WarmSunset,
            )),
            3 => Some(Model3DLightingAction::Preset(
                viewer_core::StudioLightPreset::NeutralLab,
            )),
            4 => Some(Model3DLightingAction::LoadHdri),
            5 => Some(Model3DLightingAction::ToggleSkybox),
            _ => None,
        }
    }
}

#[cfg(not(windows))]
pub fn show_model3d_lighting_menu(
    _parent_hwnd: isize,
    _active_preset: Option<viewer_core::StudioLightPreset>,
    _show_skybox: bool,
    _theme: ViewerTheme,
    _i18n: &I18n,
) -> Option<Model3DLightingAction> {
    None
}

/// Action returned by the native Win32 3D Export popup menu.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Model3DExportAction {
    SnapshotPng,
    TurntableMp4,
    TurntableGif,
}

/// Display a native Win32 dark/light popup menu for 3D PNG Snapshot and 360° Turntable MP4/GIF export.
#[cfg(windows)]
pub fn show_model3d_export_menu(
    parent_hwnd: isize,
    theme: ViewerTheme,
    i18n: &I18n,
) -> Option<Model3DExportAction> {
    use std::ffi::OsStr;
    use std::os::windows::ffi::OsStrExt;
    use std::ptr;
    use windows_sys::Win32::Foundation::{HWND, POINT};
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        AppendMenuW, CreatePopupMenu, DestroyMenu, GetCursorPos, PostMessageW, SetForegroundWindow,
        TrackPopupMenuEx, MF_SEPARATOR, MF_STRING, TPM_LEFTALIGN, TPM_NONOTIFY, TPM_RETURNCMD,
        TPM_TOPALIGN, WM_NULL,
    };

    if parent_hwnd == 0 {
        return None;
    }
    apply_win32_menu_theme(theme);
    let root = unsafe { CreatePopupMenu() };
    if root.is_null() {
        return None;
    }
    let add_str = |menu, id: usize, label: &str| {
        let escaped = label.replace('&', "&&");
        let wide: Vec<u16> = OsStr::new(&escaped)
            .encode_wide()
            .chain(std::iter::once(0))
            .collect();
        unsafe {
            let _ = AppendMenuW(menu, MF_STRING, id, wide.as_ptr());
        }
    };
    add_str(root, 1, i18n.t("m3d_export_snapshot_png"));
    unsafe {
        let _ = AppendMenuW(root, MF_SEPARATOR, 0, ptr::null());
    }
    add_str(root, 2, i18n.t("m3d_export_turntable_mp4"));
    add_str(root, 3, i18n.t("m3d_export_turntable_gif"));

    let mut pt = POINT { x: 0, y: 0 };
    unsafe {
        let _ = GetCursorPos(&mut pt);
        let hwnd = parent_hwnd as HWND;
        let _ = SetForegroundWindow(hwnd);
        let cmd = TrackPopupMenuEx(
            root,
            TPM_LEFTALIGN | TPM_TOPALIGN | TPM_RETURNCMD | TPM_NONOTIFY,
            pt.x,
            pt.y,
            hwnd,
            ptr::null(),
        );
        let _ = PostMessageW(hwnd, WM_NULL, 0, 0);
        let _ = DestroyMenu(root);
        match cmd {
            1 => Some(Model3DExportAction::SnapshotPng),
            2 => Some(Model3DExportAction::TurntableMp4),
            3 => Some(Model3DExportAction::TurntableGif),
            _ => None,
        }
    }
}

#[cfg(not(windows))]
pub fn show_model3d_export_menu(
    _parent_hwnd: isize,
    _theme: ViewerTheme,
    _i18n: &I18n,
) -> Option<Model3DExportAction> {
    None
}

#[cfg(windows)]
fn to_menu_wide(label: &str) -> Vec<u16> {
    use std::ffi::OsStr;
    use std::os::windows::ffi::OsStrExt;
    let escaped = label.replace('&', "&&");
    OsStr::new(&escaped)
        .encode_wide()
        .chain(std::iter::once(0))
        .collect()
}

#[cfg(windows)]
fn append_item(
    menu: windows_sys::Win32::UI::WindowsAndMessaging::HMENU,
    label: &str,
    action: NativeMenuAction,
    checked: bool,
) {
    use windows_sys::Win32::UI::WindowsAndMessaging::{AppendMenuW, MF_CHECKED, MF_STRING};
    let wide = to_menu_wide(label);
    let flags = if checked {
        MF_STRING | MF_CHECKED
    } else {
        MF_STRING
    };
    unsafe {
        let _ = AppendMenuW(
            menu,
            flags,
            encode_menu_command(action) as usize,
            wide.as_ptr(),
        );
    }
}

#[cfg(windows)]
fn append_separator(menu: windows_sys::Win32::UI::WindowsAndMessaging::HMENU) {
    use windows_sys::Win32::UI::WindowsAndMessaging::{AppendMenuW, MF_SEPARATOR};
    unsafe {
        let _ = AppendMenuW(menu, MF_SEPARATOR, 0, std::ptr::null());
    }
}

#[cfg(windows)]
fn append_submenu(
    parent: windows_sys::Win32::UI::WindowsAndMessaging::HMENU,
    label: &str,
    sub: windows_sys::Win32::UI::WindowsAndMessaging::HMENU,
) {
    use windows_sys::Win32::UI::WindowsAndMessaging::{AppendMenuW, MF_POPUP, MF_STRING};
    let wide = to_menu_wide(label);
    unsafe {
        let _ = AppendMenuW(parent, MF_STRING | MF_POPUP, sub as usize, wide.as_ptr());
    }
}

#[cfg(windows)]
fn format_track_menu_label(tr: &viewer_core::VideoTrackInfo) -> String {
    let mut parts = vec![format!("#{}", tr.id)];
    if let Some(lang) = &tr.lang {
        parts.push(lang.clone());
    }
    if let Some(title) = &tr.title {
        parts.push(title.clone());
    }
    if let Some(codec) = &tr.codec {
        parts.push(format!("({codec})"));
    }
    parts.join(" ")
}

#[cfg(windows)]
fn populate_speed_menu(
    menu: windows_sys::Win32::UI::WindowsAndMessaging::HMENU,
    vstate: &VideoTabState,
) {
    for &spd in &VIDEO_SPEEDS {
        let active = (vstate.speed - spd).abs() < 0.01;
        let lbl = if (spd - spd.round()).abs() < 0.01 {
            format!("{}x", spd.round() as u32)
        } else {
            format!("{spd}x")
        };
        append_item(menu, &lbl, NativeMenuAction::SetSpeed(spd), active);
    }
}

#[cfg(windows)]
fn populate_audio_menu(
    menu: windows_sys::Win32::UI::WindowsAndMessaging::HMENU,
    vstate: &VideoTabState,
    info: Option<&VideoMediaInfo>,
    i18n: &I18n,
) {
    append_item(
        menu,
        i18n.t("video_sub_off"),
        NativeMenuAction::SelectAudioTrack(Some(0)),
        vstate.audio_track == Some(0),
    );
    if let Some(m) = info {
        if !m.audio_tracks.is_empty() {
            append_separator(menu);
            for tr in &m.audio_tracks {
                let checked = vstate.audio_track == Some(tr.id)
                    || (vstate.audio_track.is_none() && tr.selected);
                append_item(
                    menu,
                    &format_track_menu_label(tr),
                    NativeMenuAction::SelectAudioTrack(Some(tr.id)),
                    checked,
                );
            }
        }
    }
}

#[cfg(windows)]
fn populate_subtitles_menu(
    menu: windows_sys::Win32::UI::WindowsAndMessaging::HMENU,
    vstate: &VideoTabState,
    info: Option<&VideoMediaInfo>,
    i18n: &I18n,
) {
    let any_selected = info.is_some_and(|m| m.sub_tracks.iter().any(|t| t.selected));
    let off_checked = vstate.sub_track == Some(0) || (vstate.sub_track.is_none() && !any_selected);
    append_item(
        menu,
        i18n.t("video_sub_off"),
        NativeMenuAction::SelectSubTrack(Some(0)),
        off_checked,
    );
    if let Some(m) = info {
        for tr in &m.sub_tracks {
            let checked =
                vstate.sub_track == Some(tr.id) || (vstate.sub_track.is_none() && tr.selected);
            append_item(
                menu,
                &format_track_menu_label(tr),
                NativeMenuAction::SelectSubTrack(Some(tr.id)),
                checked,
            );
        }
    }
    append_separator(menu);
    append_item(
        menu,
        i18n.t("video_load_external_sub"),
        NativeMenuAction::LoadExternalSub,
        false,
    );
}

#[cfg(windows)]
fn populate_aspect_menu(
    menu: windows_sys::Win32::UI::WindowsAndMessaging::HMENU,
    vstate: &VideoTabState,
    i18n: &I18n,
) {
    for (mode, lbl) in [
        (VideoAspectMode::Auto, i18n.t("video_aspect_auto")),
        (VideoAspectMode::Ratio16x9, "16:9"),
        (VideoAspectMode::Ratio4x3, "4:3"),
        (VideoAspectMode::Ratio21x9, "21:9"),
        (VideoAspectMode::Ratio1x1, "1:1"),
    ] {
        append_item(
            menu,
            lbl,
            NativeMenuAction::SetAspect(mode),
            vstate.aspect_override == mode,
        );
    }
}

#[cfg(windows)]
fn populate_deinterlace_menu(
    menu: windows_sys::Win32::UI::WindowsAndMessaging::HMENU,
    vstate: &VideoTabState,
    i18n: &I18n,
) {
    for (mode, lbl) in [
        (DeinterlaceMode::Off, i18n.t("video_deint_off")),
        (DeinterlaceMode::Auto, i18n.t("video_deint_auto")),
        (DeinterlaceMode::On, i18n.t("video_deint_on")),
    ] {
        append_item(
            menu,
            lbl,
            NativeMenuAction::SetDeinterlace(mode),
            vstate.deinterlace == mode,
        );
    }
}

#[cfg(windows)]
fn populate_context_menu(
    menu: windows_sys::Win32::UI::WindowsAndMessaging::HMENU,
    vstate: &VideoTabState,
    info: Option<&VideoMediaInfo>,
    i18n: &I18n,
) {
    use windows_sys::Win32::UI::WindowsAndMessaging::CreatePopupMenu;

    let play_lbl = if vstate.paused {
        i18n.t("anim_play")
    } else {
        i18n.t("anim_pause")
    };
    append_item(menu, play_lbl, NativeMenuAction::TogglePause, false);
    append_item(
        menu,
        i18n.t("video_prev_tab"),
        NativeMenuAction::PrevTab,
        false,
    );
    append_item(
        menu,
        i18n.t("video_next_tab"),
        NativeMenuAction::NextTab,
        false,
    );
    append_separator(menu);

    // Speed submenu
    let sub_speed = unsafe { CreatePopupMenu() };
    if !sub_speed.is_null() {
        populate_speed_menu(sub_speed, vstate);
        append_submenu(menu, i18n.t("video_speed"), sub_speed);
    }

    // Audio Track submenu
    let sub_audio = unsafe { CreatePopupMenu() };
    if !sub_audio.is_null() {
        populate_audio_menu(sub_audio, vstate, info, i18n);
        append_submenu(menu, i18n.t("video_audio"), sub_audio);
    }

    // Subtitle submenu
    let sub_subs = unsafe { CreatePopupMenu() };
    if !sub_subs.is_null() {
        populate_subtitles_menu(sub_subs, vstate, info, i18n);
        append_submenu(menu, i18n.t("video_subtitles"), sub_subs);
    }

    // Video submenu (Aspect Ratio, Deinterlace, Rotate/Flip, Snapshot)
    let sub_video = unsafe { CreatePopupMenu() };
    if !sub_video.is_null() {
        let sub_aspect = unsafe { CreatePopupMenu() };
        if !sub_aspect.is_null() {
            populate_aspect_menu(sub_aspect, vstate, i18n);
            append_submenu(sub_video, i18n.t("video_aspect"), sub_aspect);
        }
        let sub_deint = unsafe { CreatePopupMenu() };
        if !sub_deint.is_null() {
            populate_deinterlace_menu(sub_deint, vstate, i18n);
            append_submenu(sub_video, i18n.t("video_deinterlace"), sub_deint);
        }
        append_separator(sub_video);
        append_item(
            sub_video,
            i18n.t("rotate_right"),
            NativeMenuAction::RotateCw,
            vstate.rotate_deg != 0,
        );
        append_item(
            sub_video,
            i18n.t("flip_h"),
            NativeMenuAction::FlipH,
            vstate.flip_h,
        );
        append_item(
            sub_video,
            i18n.t("flip_v"),
            NativeMenuAction::FlipV,
            vstate.flip_v,
        );
        append_separator(sub_video);
        append_item(
            sub_video,
            i18n.t("video_take_snapshot"),
            NativeMenuAction::TakeSnapshot,
            false,
        );
        append_submenu(menu, i18n.t("video_menu_video"), sub_video);
    }

    // A-B Loop submenu
    let sub_ab = unsafe { CreatePopupMenu() };
    if !sub_ab.is_null() {
        append_item(
            sub_ab,
            i18n.t("video_ab_set_a"),
            NativeMenuAction::AbSetA,
            vstate.ab_a.is_some(),
        );
        append_item(
            sub_ab,
            i18n.t("video_ab_set_b"),
            NativeMenuAction::AbSetB,
            vstate.ab_b.is_some(),
        );
        append_item(
            sub_ab,
            i18n.t("video_ab_clear"),
            NativeMenuAction::AbClear,
            false,
        );
        append_submenu(menu, i18n.t("video_menu_ab_loop"), sub_ab);
    }

    append_separator(menu);
    append_item(
        menu,
        i18n.t("video_tab_effects"),
        NativeMenuAction::OpenEffects,
        false,
    );
    append_item(
        menu,
        i18n.t("inspector"),
        NativeMenuAction::ToggleInspector,
        false,
    );
    append_item(
        menu,
        i18n.t("fullscreen_toggle"),
        NativeMenuAction::ToggleFullscreen,
        false,
    );
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn encodes_and_decodes_all_native_menu_commands_roundtrip() {
        for mode in MODEL3D_CHANNEL_MODES {
            let cmd = encode_model3d_channel_cmd(mode);
            assert_eq!(decode_model3d_channel_cmd(cmd), Some(mode));
        }
        assert_eq!(decode_model3d_channel_cmd(0), None);
        assert_eq!(decode_model3d_channel_cmd(9999), None);
        let samples = [
            NativeMenuAction::TogglePause,
            NativeMenuAction::PrevTab,
            NativeMenuAction::NextTab,
            NativeMenuAction::LoadExternalSub,
            NativeMenuAction::RotateCw,
            NativeMenuAction::FlipH,
            NativeMenuAction::FlipV,
            NativeMenuAction::TakeSnapshot,
            NativeMenuAction::AbSetA,
            NativeMenuAction::AbSetB,
            NativeMenuAction::AbClear,
            NativeMenuAction::OpenEffects,
            NativeMenuAction::ToggleInspector,
            NativeMenuAction::ToggleFullscreen,
            NativeMenuAction::SetSpeed(0.25),
            NativeMenuAction::SetSpeed(1.5),
            NativeMenuAction::SetSpeed(4.0),
            NativeMenuAction::SetAspect(VideoAspectMode::Auto),
            NativeMenuAction::SetAspect(VideoAspectMode::Ratio16x9),
            NativeMenuAction::SetAspect(VideoAspectMode::Ratio21x9),
            NativeMenuAction::SetDeinterlace(DeinterlaceMode::Off),
            NativeMenuAction::SetDeinterlace(DeinterlaceMode::Auto),
            NativeMenuAction::SetDeinterlace(DeinterlaceMode::On),
            NativeMenuAction::SelectAudioTrack(Some(0)),
            NativeMenuAction::SelectAudioTrack(Some(3)),
            NativeMenuAction::SelectSubTrack(Some(0)),
            NativeMenuAction::SelectSubTrack(Some(12)),
        ];

        let mut seen_ids = std::collections::HashSet::new();
        for action in samples {
            let id = encode_menu_command(action);
            assert_ne!(id, 0);
            assert!(seen_ids.insert(id), "duplicate menu command id {id}");
            assert_eq!(decode_menu_command(id), Some(action));
        }
        assert_eq!(decode_menu_command(0), None);
    }
}
