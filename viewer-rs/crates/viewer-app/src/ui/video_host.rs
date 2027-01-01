use std::path::{Path, PathBuf};
use std::sync::mpsc;

use crate::ui::context_bar::CONTEXT_BAR_HEIGHT;
use crate::ui::inspector::INSPECTOR_WIDTH;
use crate::ui::tab_strip::{TAB_SEARCH_PANEL_WIDTH, TITLEBAR_HEIGHT};
use crate::ui::video_transport::TRANSPORT_BAR_HEIGHT;

/// Physical-pixel rectangle for positioning the native child video `HWND`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct PhysicalRect {
    pub x: i32,
    pub y: i32,
    pub width: i32,
    pub height: i32,
}

/// High-level input events captured on the Win32 child video window without stealing keyboard focus.
#[derive(Debug, Clone)]
pub enum VideoHostEvent {
    TogglePause,
    ToggleFullscreen,
    AdjustVolume(f64),
    ContextMenu,
    FilesDropped(Vec<PathBuf>),
}

/// Recognized external subtitle extensions loaded directly into the active video on drop.
pub fn is_subtitle_extension(path: &Path) -> bool {
    let Some(ext) = path.extension().and_then(|e| e.to_str()) else {
        return false;
    };
    matches!(
        ext.to_ascii_lowercase().as_str(),
        "srt" | "ass" | "ssa" | "vtt" | "sub" | "sup"
    )
}

/// Compute exact DPI-aware physical pixel bounds `(x, y, width, height)` for the embedded
/// Win32 child `HWND` inside the `iced` window, respecting frameless titlebar, context bar,
/// banners, bottom transport bar, live side-docked Tab Search (300px), right drawer (320px),
/// and Arabic RTL mirroring so both panels can stay open simultaneously alongside live video!
#[allow(clippy::too_many_arguments)]
pub fn compute_video_host_rect(
    window_w: f32,
    window_h: f32,
    scale_factor: f32,
    fullscreen: bool,
    transport_visible: bool,
    tab_search_open: bool,
    drawer_open: bool,
    rtl: bool,
    top_banner_h: f32,
) -> PhysicalRect {
    let scale = if scale_factor.is_finite() && scale_factor > 0.25 {
        scale_factor
    } else {
        1.0
    };

    let top_logical = TITLEBAR_HEIGHT
        + if fullscreen { 0.0 } else { CONTEXT_BAR_HEIGHT }
        + top_banner_h.max(0.0);
    let bottom_logical = if fullscreen && !transport_visible {
        0.0
    } else {
        TRANSPORT_BAR_HEIGHT
    };
    let search_logical = if tab_search_open {
        TAB_SEARCH_PANEL_WIDTH
    } else {
        0.0
    };
    let drawer_logical = if drawer_open { INSPECTOR_WIDTH } else { 0.0 };

    let (left_logical, right_logical) = if rtl {
        (drawer_logical, search_logical)
    } else {
        (search_logical, drawer_logical)
    };

    let width_logical = (window_w - left_logical - right_logical).max(0.0);
    let height_logical = (window_h - top_logical - bottom_logical).max(0.0);

    PhysicalRect {
        x: (left_logical * scale).round() as i32,
        y: (top_logical * scale).round() as i32,
        width: (width_logical * scale).round().max(0.0) as i32,
        height: (height_logical * scale).round().max(0.0) as i32,
    }
}

/// Video `HWND` visibility predicate: stays `true` whenever a video tab is active and `libmpv`
/// is healthy (NEVER hides when native Win32 menus, side-docked Tab Search, or Inspector/Chapters
/// drawers are open — zero video blackout!).
pub fn should_show_video_host(
    active_is_video: bool,
    engine_ready: bool,
    needs_libmpv: bool,
    has_error: bool,
) -> bool {
    active_is_video && engine_ready && !needs_libmpv && !has_error
}

/// Managed Win32 borderless child window hosting `libmpv`'s zero-copy D3D11/GPU swapchain.
pub struct VideoHostWindow {
    hwnd: isize,
    last_rect: PhysicalRect,
    visible: bool,
    #[cfg(windows)]
    tx_ptr: *mut mpsc::Sender<VideoHostEvent>,
}

impl VideoHostWindow {
    /// Native window handle (`HWND` as `isize` / `i64` for `libmpv` `wid`).
    pub fn hwnd(&self) -> isize {
        self.hwnd
    }

    #[cfg(windows)]
    pub fn create(parent_hwnd: isize) -> Result<(Self, mpsc::Receiver<VideoHostEvent>), String> {
        use std::ffi::OsStr;
        use std::os::windows::ffi::OsStrExt;
        use std::ptr;
        use std::sync::Once;
        use windows_sys::Win32::Foundation::HWND;
        use windows_sys::Win32::Graphics::Gdi::{GetStockObject, BLACK_BRUSH, HBRUSH};
        use windows_sys::Win32::System::LibraryLoader::GetModuleHandleW;
        use windows_sys::Win32::UI::Shell::DragAcceptFiles;
        use windows_sys::Win32::UI::WindowsAndMessaging::{
            CreateWindowExW, RegisterClassW, SetWindowLongPtrW, CS_DBLCLKS, GWLP_USERDATA,
            WNDCLASSW, WS_CHILD, WS_CLIPCHILDREN, WS_CLIPSIBLINGS,
        };

        if parent_hwnd == 0 {
            return Err("parent HWND is null".to_string());
        }

        let class_wide: Vec<u16> = OsStr::new("GGUViewerVideoHost")
            .encode_wide()
            .chain(std::iter::once(0))
            .collect();

        static REGISTER_ONCE: Once = Once::new();
        let hinstance = unsafe { GetModuleHandleW(ptr::null()) };

        REGISTER_ONCE.call_once(|| {
            let wc = WNDCLASSW {
                style: CS_DBLCLKS,
                lpfnWndProc: Some(video_host_wnd_proc),
                cbClsExtra: 0,
                cbWndExtra: 0,
                hInstance: hinstance,
                hIcon: ptr::null_mut(),
                hCursor: ptr::null_mut(),
                hbrBackground: unsafe { GetStockObject(BLACK_BRUSH) as HBRUSH },
                lpszMenuName: ptr::null(),
                lpszClassName: class_wide.as_ptr(),
            };
            unsafe {
                let _ = RegisterClassW(&wc);
            }
        });

        let parent = parent_hwnd as HWND;
        let hwnd = unsafe {
            CreateWindowExW(
                0,
                class_wide.as_ptr(),
                ptr::null(),
                WS_CHILD | WS_CLIPCHILDREN | WS_CLIPSIBLINGS,
                0,
                0,
                1,
                1,
                parent,
                ptr::null_mut(),
                hinstance,
                ptr::null(),
            )
        };

        if hwnd.is_null() {
            return Err(format!(
                "CreateWindowExW failed: {}",
                std::io::Error::last_os_error()
            ));
        }

        let (tx, rx) = mpsc::channel();
        let tx_ptr = Box::into_raw(Box::new(tx));

        unsafe {
            SetWindowLongPtrW(hwnd, GWLP_USERDATA, tx_ptr as isize);
            DragAcceptFiles(hwnd, 1);
        }

        Ok((
            Self {
                hwnd: hwnd as isize,
                last_rect: PhysicalRect::default(),
                visible: false,
                tx_ptr,
            },
            rx,
        ))
    }

    #[cfg(not(windows))]
    pub fn create(_parent_hwnd: isize) -> Result<(Self, mpsc::Receiver<VideoHostEvent>), String> {
        let (_tx, rx) = mpsc::channel();
        Ok((
            Self {
                hwnd: 0,
                last_rect: PhysicalRect::default(),
                visible: false,
            },
            rx,
        ))
    }

    /// Update child window physical-pixel rectangle via `SetWindowPos` (no-op if unchanged).
    pub fn set_rect(&mut self, rect: PhysicalRect) {
        if self.last_rect == rect {
            return;
        }
        self.apply_rect_unconditional(rect);
    }

    /// Unconditionally resize/position the child window (`SWP_NOACTIVATE | SWP_NOZORDER | SWP_FRAMECHANGED`)
    /// and show it without stealing focus (`SW_SHOWNA`) whenever dimensions are non-zero.
    /// Must be called BEFORE `MpvEngine` init and BEFORE `engine.load_file(...)` on every video tab switch
    /// so `libmpv` always receives a valid, visible, non-zero D3D11 swapchain surface.
    pub fn force_rect_and_show(&mut self, rect: PhysicalRect) {
        self.apply_rect_unconditional(rect);
        if rect.width > 0 && rect.height > 0 {
            self.visible = true;
            #[cfg(windows)]
            if self.hwnd != 0 {
                use windows_sys::Win32::Foundation::HWND;
                use windows_sys::Win32::UI::WindowsAndMessaging::{ShowWindow, SW_SHOWNA};
                unsafe {
                    let _ = ShowWindow(self.hwnd as HWND, SW_SHOWNA);
                }
            }
        }
    }

    fn apply_rect_unconditional(&mut self, rect: PhysicalRect) {
        self.last_rect = rect;
        #[cfg(windows)]
        if self.hwnd != 0 {
            use windows_sys::Win32::Foundation::HWND;
            use windows_sys::Win32::UI::WindowsAndMessaging::{
                SetWindowPos, SWP_FRAMECHANGED, SWP_NOACTIVATE, SWP_NOZORDER,
            };
            unsafe {
                let _ = SetWindowPos(
                    self.hwnd as HWND,
                    std::ptr::null_mut(),
                    rect.x,
                    rect.y,
                    rect.width.max(1),
                    rect.height.max(1),
                    SWP_NOACTIVATE | SWP_NOZORDER | SWP_FRAMECHANGED,
                );
            }
        }
    }

    /// Show (`SW_SHOWNA` — never steals focus!) or hide (`SW_HIDE`) the child window.
    pub fn set_visible(&mut self, visible: bool) {
        if self.visible == visible {
            return;
        }
        self.visible = visible;
        #[cfg(windows)]
        if self.hwnd != 0 {
            use windows_sys::Win32::Foundation::HWND;
            use windows_sys::Win32::UI::WindowsAndMessaging::{ShowWindow, SW_HIDE, SW_SHOWNA};
            unsafe {
                let _ = ShowWindow(self.hwnd as HWND, if visible { SW_SHOWNA } else { SW_HIDE });
            }
        }
    }
}

impl Drop for VideoHostWindow {
    fn drop(&mut self) {
        #[cfg(windows)]
        {
            use windows_sys::Win32::Foundation::HWND;
            use windows_sys::Win32::UI::WindowsAndMessaging::{
                DestroyWindow, SetWindowLongPtrW, GWLP_USERDATA,
            };
            if self.hwnd != 0 {
                unsafe {
                    SetWindowLongPtrW(self.hwnd as HWND, GWLP_USERDATA, 0);
                    let _ = DestroyWindow(self.hwnd as HWND);
                }
                self.hwnd = 0;
            }
            if !self.tx_ptr.is_null() {
                unsafe {
                    drop(Box::from_raw(self.tx_ptr));
                }
                self.tx_ptr = std::ptr::null_mut();
            }
        }
    }
}

#[cfg(windows)]
unsafe extern "system" fn video_host_wnd_proc(
    hwnd: windows_sys::Win32::Foundation::HWND,
    msg: u32,
    wparam: windows_sys::Win32::Foundation::WPARAM,
    lparam: windows_sys::Win32::Foundation::LPARAM,
) -> windows_sys::Win32::Foundation::LRESULT {
    use windows_sys::Win32::UI::Shell::{DragFinish, DragQueryFileW, HDROP};
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        DefWindowProcW, GetWindowLongPtrW, GWLP_USERDATA, MA_NOACTIVATE, WM_DROPFILES,
        WM_LBUTTONDBLCLK, WM_LBUTTONDOWN, WM_MOUSEACTIVATE, WM_MOUSEWHEEL, WM_RBUTTONUP,
    };

    let send_event = |ev: VideoHostEvent| {
        let ptr = unsafe { GetWindowLongPtrW(hwnd, GWLP_USERDATA) } as *const mpsc::Sender<VideoHostEvent>;
        if !ptr.is_null() {
            let tx = unsafe { &*ptr };
            let _ = tx.send(ev);
        }
    };

    match msg {
        // CRITICAL: Never steal keyboard focus from iced!
        WM_MOUSEACTIVATE => MA_NOACTIVATE as isize,
        WM_LBUTTONDOWN => {
            send_event(VideoHostEvent::TogglePause);
            0
        }
        WM_LBUTTONDBLCLK => {
            send_event(VideoHostEvent::ToggleFullscreen);
            0
        }
        WM_RBUTTONUP => {
            send_event(VideoHostEvent::ContextMenu);
            0
        }
        WM_MOUSEWHEEL => {
            let delta = ((wparam >> 16) & 0xFFFF) as i16;
            let steps = (delta as f64 / 120.0).round();
            if steps.abs() >= 1.0 {
                send_event(VideoHostEvent::AdjustVolume(steps * 5.0));
            }
            0
        }
        WM_DROPFILES => {
            let hdrop = wparam as HDROP;
            let count = unsafe { DragQueryFileW(hdrop, 0xFFFF_FFFF, std::ptr::null_mut(), 0) };
            let mut paths = Vec::with_capacity(count as usize);
            for i in 0..count {
                let len = unsafe { DragQueryFileW(hdrop, i, std::ptr::null_mut(), 0) };
                if len > 0 {
                    let mut buf = vec![0u16; (len as usize) + 1];
                    let copied = unsafe { DragQueryFileW(hdrop, i, buf.as_mut_ptr(), len + 1) };
                    if copied > 0 {
                        use std::os::windows::ffi::OsStringExt;
                        let os = std::ffi::OsString::from_wide(&buf[..copied as usize]);
                        paths.push(PathBuf::from(os));
                    }
                }
            }
            unsafe {
                DragFinish(hdrop);
            }
            if !paths.is_empty() {
                send_event(VideoHostEvent::FilesDropped(paths));
            }
            0
        }
        _ => unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) },
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn computes_dpi_aware_video_host_rect_across_modes_side_panels_and_rtl() {
        // Normal 1280x820 @ 1.0x, no side panels: top=34+36=70, bottom=52 -> h=698
        let normal =
            compute_video_host_rect(1280.0, 820.0, 1.0, false, true, false, false, false, 0.0);
        assert_eq!(
            normal,
            PhysicalRect {
                x: 0,
                y: 70,
                width: 1280,
                height: 698,
            }
        );

        // Fullscreen with transport hidden @ 1.5x DPI: top=34, bottom=0 -> y=51, h=786*1.5=1179
        let fs = compute_video_host_rect(1280.0, 820.0, 1.5, true, false, false, false, false, 0.0);
        assert_eq!(
            fs,
            PhysicalRect {
                x: 0,
                y: 51,
                width: 1920,
                height: 1179,
            }
        );

        // Side-docked Tab Search (300px) alone in LTR vs Arabic RTL @ 1.0x
        let ltr_search =
            compute_video_host_rect(1280.0, 820.0, 1.0, false, true, true, false, false, 0.0);
        assert_eq!(ltr_search.x, 300);
        assert_eq!(ltr_search.width, 980);

        let rtl_search =
            compute_video_host_rect(1280.0, 820.0, 1.0, false, true, true, false, true, 0.0);
        assert_eq!(rtl_search.x, 0);
        assert_eq!(rtl_search.width, 980);

        // Both Tab Search (300px) + Right Drawer (320px) simultaneously @ 1.25x DPI
        let both_ltr =
            compute_video_host_rect(1280.0, 820.0, 1.25, false, true, true, true, false, 0.0);
        assert_eq!(both_ltr.x, (300.0 * 1.25) as i32);
        assert_eq!(both_ltr.width, ((1280.0 - 300.0 - 320.0) * 1.25) as i32);

        let both_rtl =
            compute_video_host_rect(1280.0, 820.0, 1.25, false, true, true, true, true, 0.0);
        assert_eq!(both_rtl.x, (320.0 * 1.25) as i32);
        assert_eq!(both_rtl.width, ((1280.0 - 300.0 - 320.0) * 1.25) as i32);
    }

    #[test]
    fn video_host_stays_visible_with_live_side_panels_and_hides_only_on_non_video_or_error() {
        assert!(should_show_video_host(true, true, false, false));
        assert!(!should_show_video_host(false, true, false, false));
        let audio_entry = crate::state::TabEntry::new_media(
            viewer_core::TabId(99),
            PathBuf::from("master.flac"),
        );
        assert!(audio_entry.is_audio());
        assert!(!should_show_video_host(audio_entry.is_video(), true, false, false));
        let doc_entry = crate::state::TabEntry::new_media(
            viewer_core::TabId(100),
            PathBuf::from("report.pdf"),
        );
        assert!(doc_entry.is_document());
        assert!(!should_show_video_host(doc_entry.is_video(), true, false, false));
        assert!(!should_show_video_host(true, false, false, false));
        assert!(!should_show_video_host(true, true, true, false));
        assert!(!should_show_video_host(true, true, false, true));
    }

    #[test]
    fn compute_video_host_rect_never_overlaps_chrome_bars_at_any_dpi() {
        for &scale in &[1.0_f32, 1.25, 1.5, 2.0] {
            for &(w, h) in &[(1024.0_f32, 700.0_f32), (1280.0, 820.0), (1920.0, 1080.0)] {
                for &rtl in &[false, true] {
                    // Normal mode: never overlaps 34px tab strip, 36px context bar, or 52px transport
                    let r = compute_video_host_rect(w, h, scale, false, true, false, false, rtl, 0.0);
                    let min_top = ((34.0 + 36.0) * scale).round() as i32;
                    let max_bottom = ((h - 52.0) * scale).round() as i32;
                    assert!(r.y >= min_top, "overlaps top bars: y={} < {min_top}", r.y);
                    assert!(
                        r.y + r.height <= max_bottom + 1,
                        "overlaps bottom transport: bottom={} > {max_bottom}",
                        r.y + r.height
                    );

                    // Fullscreen mode: still never overlaps 34px tab strip
                    let fs = compute_video_host_rect(w, h, scale, true, false, false, false, rtl, 0.0);
                    let tab_bottom = (34.0 * scale).round() as i32;
                    assert!(fs.y >= tab_bottom, "overlaps tab strip in fullscreen");
                }
            }
        }
    }

    #[test]
    fn detects_external_subtitle_extensions() {
        assert!(is_subtitle_extension(Path::new("movie.srt")));
        assert!(is_subtitle_extension(Path::new("anime.ASS")));
        assert!(is_subtitle_extension(Path::new("web.vtt")));
        assert!(!is_subtitle_extension(Path::new("clip.mp4")));
        assert!(!is_subtitle_extension(Path::new("photo.png")));
    }
}
