use std::path::PathBuf;

use iced::keyboard;
use iced::window;
use viewer_core::{
    AudioChannelMode, AudioEqPreset, AudioViewMode, ChannelMode, CropRect, DataCodeDrawerTab,
    DataCodeViewMode, DeinterlaceMode, DocumentDrawerTab, DocumentLayoutMode, DocumentReadingTheme,
    DocumentZoomMode, PixelSample, TabId, TonemapMode, VideoAspectMode,
};

use crate::ui::native_menu::VideoMenuKind;

/// Active tab inside the 320px right drawer when viewing an audio track.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum AudioDrawerTab {
    #[default]
    InfoTags,
    EqLoudness,
    LyricsCues,
}

/// Active tab inside the 320px right drawer when viewing a video.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum VideoDrawerTab {
    #[default]
    Info,
    EffectsSync,
    Chapters,
}

/// A/B comparison viewing mode.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum CompareMode {
    #[default]
    Off,
    SplitWipe,
    Blink,
}

/// Animation playback speed multiplier.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum PlaybackSpeed {
    Half,
    #[default]
    Normal,
    Double,
}

impl PlaybackSpeed {
    pub fn factor(self) -> f32 {
        match self {
            Self::Half => 0.5,
            Self::Normal => 1.0,
            Self::Double => 2.0,
        }
    }

    pub fn label(self) -> &'static str {
        match self {
            Self::Half => "0.5x",
            Self::Normal => "1x",
            Self::Double => "2x",
        }
    }

    pub fn cycle(self) -> Self {
        match self {
            Self::Half => Self::Normal,
            Self::Normal => Self::Double,
            Self::Double => Self::Half,
        }
    }
}

/// Unified `iced` message enum for GGU Viewer.
#[derive(Debug, Clone)]
pub enum Message {
    // Window chrome
    WindowDrag,
    WindowMinimize,
    WindowToggleMaximize,
    WindowClose,
    WindowResized(f32, f32),
    WindowMaximizedChanged(bool),
    ScaleFactorChanged(f32),
    ParentHwndResolved(Option<isize>),
    FileDropped(PathBuf),

    // Tab management
    NewTab,
    SelectTab(TabId),
    CloseTab(TabId),
    CloseOtherTabs(TabId),
    CloseAllTabs,
    CloseFilteredTabs,
    ReopenClosedTab,
    CycleTab(isize),
    HoverTab(Option<TabId>),
    ScrollTabStrip(isize),
    ToggleTabSearch,
    CloseTabSearch,
    TabSearchQueryChanged(String),

    // File operations
    OpenFilesDialog,
    OpenFolderDialog,
    OpenPaths(Vec<PathBuf>),

    // Camera & Canvas interactions
    CanvasZoom {
        new_zoom: f32,
        new_pan: [f32; 2],
    },
    CanvasPan([f32; 2]),
    CanvasFit,
    CanvasActualSize,
    CanvasDoubleClick {
        viewport_w: f32,
        viewport_h: f32,
    },
    CanvasHoverPixel(Option<PixelSample>),
    TogglePixelArtLock,
    SetSplitPosition(f32),

    // Context bar view controls
    CycleBackdrop,
    SetChannel(ChannelMode),
    ToggleFullscreenCanvas,
    ToggleInspector,

    // A/B Compare
    PinReferenceTab,
    ClearReferenceTab,
    SetCompareMode(CompareMode),

    // HDR controls
    SetExposure(f32),
    SetGamma(f32),
    SetTonemap(TonemapMode),
    SelectHdrLayer(String),

    // Animation & multi-page controls
    ToggleAnimationPlay,
    StepFrame(isize),
    StepPage(isize),
    CyclePlaybackSpeed,

    // Non-destructive quick edits
    RotateLeft,
    RotateRight,
    FlipHorizontal,
    FlipVertical,
    ToggleCropMode,
    UpdateDraftCrop(Option<CropRect>),
    ApplyDraftCrop,
    ClearCrop,
    ResetEdits,
    CopyImageToClipboard,
    SaveCopyAs,

    // Inspector & Metadata
    CopyText(String),
    CopyPaletteSwatch(usize, String),
    MetadataSearchChanged(String),
    StartSha256,
    CancelSha256,
    RetryActiveTabMagick,
    DismissMagickBanner,
    RetryActiveTabMpv,
    DismissMpvBanner,

    // Video playback & transport controls
    VideoTogglePause,
    VideoSeekAbsolute(f64),
    VideoSeekRelative(f64),
    VideoFrameStep,
    VideoFrameBackStep,
    VideoSetSpeed(f64),
    VideoSetVolume(f64),
    VideoAdjustVolume(f64),
    VideoToggleMute,
    VideoCycleLoop,
    VideoToggleAbLoop,
    VideoSelectAudioTrack(Option<i64>),
    VideoSelectSubTrack(Option<i64>),
    VideoLoadExternalSub,
    VideoSetAspect(VideoAspectMode),
    VideoSetDeinterlace(DeinterlaceMode),
    VideoRotateCw,
    VideoRotateCcw,
    VideoFlipH,
    VideoFlipV,
    VideoSetZoom(f32),
    VideoResetGeometry,
    VideoSetEqBrightness(i32),
    VideoSetEqContrast(i32),
    VideoSetEqSaturation(i32),
    VideoSetEqGamma(i32),
    VideoSetEqHue(i32),
    VideoResetEq,
    VideoAdjustAudioDelay(i32),
    VideoResetAudioDelay,
    VideoAdjustSubDelay(i32),
    VideoResetSubDelay,
    VideoSetSubScale(f32),
    VideoSetAudioEqBand(usize, f32),
    VideoApplyAudioEqPreset(AudioEqPreset),
    VideoTogglePitchCorrection,
    VideoSnapshot,
    VideoSelectDrawerTab(VideoDrawerTab),
    VideoOpenEffectsDrawer,
    VideoOpenInspectorDrawer,
    VideoOpenMenu(VideoMenuKind),
    VideoToggleRemainingTime,
    VideoJumpChapter(usize),
    VideoStepChapter(isize),
    VideoAddBookmark,
    VideoDeleteBookmark(usize),
    VideoFocusJumpToTime,
    VideoJumpInputChanged(String),
    VideoJumpSubmit,
    VideoTimelineHover(Option<(f64, String)>),

    // Audio playback, visualization & drawer controls
    AudioTogglePause,
    AudioSeekAbsolute(f64),
    AudioSeekRelative(f64),
    AudioSetSpeed(f64),
    AudioOpenSpeedMenu,
    AudioSetVolume(f64),
    AudioAdjustVolume(f64),
    AudioToggleMute,
    AudioCycleLoop,
    AudioToggleAbLoop,
    AudioSetViewMode(AudioViewMode),
    AudioSetChannelMode(AudioChannelMode),
    AudioSetEqBand(usize, f32),
    AudioApplyEqPreset(AudioEqPreset),
    AudioTogglePitchPreserve,
    AudioSelectDrawerTab(AudioDrawerTab),
    AudioOpenEffectsDrawer,
    AudioOpenInspectorDrawer,
    AudioToggleRemainingTime,
    AudioZoomAt {
        cursor_norm: f32,
        factor: f32,
    },
    AudioPan(f32),
    AudioResetZoom,
    AudioCanvasHover(Option<(f64, Option<f32>)>),
    AudioTransportHover(Option<f64>),
    AudioAddBookmark,
    AudioDeleteBookmark(usize),
    AudioTagSearchChanged(String),

    // Document playback, navigation, search & drawer controls
    DocGotoPage(usize),
    DocOutlineJump {
        flat_index: usize,
        page_index: usize,
    },
    DocScrolled(f32, f32),
    DocStepPage(isize),
    DocPageInputChanged(String),
    DocPageInputSubmit,
    DocFocusPageInput,
    DocSetZoomMode(DocumentZoomMode),
    DocZoomStep(f32),
    DocSetLayoutMode(DocumentLayoutMode),
    DocToggleCoverOffset,
    DocToggleRtlReading,
    DocSetReadingTheme(DocumentReadingTheme),
    DocRotateCw,
    DocFontScaleStep(f32),
    DocCopyPageText,
    DocSelectDrawerTab(DocumentDrawerTab),
    DocToggleOutlineNode(String),
    DocAddBookmark,
    DocDeleteBookmark(usize),
    DocSearchQueryChanged(String),
    DocSearchSubmit,
    DocSearchCancel,
    DocSearchNextHit,
    DocSearchPrevHit,
    DocSearchJumpHit(usize),
    DocFocusSearch,
    DocPasswordInputChanged(String),
    DocPasswordSubmit,
    DocToggleSlideNotes(usize),
    RetryActiveTabDocBackend,
    DismissDocBanner,

    // Data, Spreadsheet, Database & Code controls
    DataCodeSetViewMode(DataCodeViewMode),
    DataCodeToggleWrap,
    DataCodeFontScaleStep(f32),
    DataCodeFormatPretty,
    DataCodeCopyAll,
    DataCodeCopyPretty,
    DataCodeSelectSheet(String),
    DataCodeOpenSheetMenu,
    DataCodeFilterChanged(String),
    DataCodeSortColumn(usize),
    DataCodeSelectCell(Option<(usize, usize)>),
    DataCodeCopyCell,
    DataCodeCopyRow,
    DataCodeExpandAll,
    DataCodeCollapseAll,
    DataCodeToggleTreePath(String),
    DataCodeScrolled(f32, f32),
    DataCodeGoToLineChanged(String),
    DataCodeGoToLineSubmit,
    DataCodeFocusGoToLine,
    DataCodeSelectDrawerTab(DataCodeDrawerTab),
    DataCodeSearchQueryChanged(String),
    DataCodeSearchSubmit,
    DataCodeSearchCancel,
    DataCodeToggleCaseSensitive,
    DataCodeSearchNextHit,
    DataCodeSearchPrevHit,
    DataCodeSearchJumpHit(usize),
    DataCodeOutlineJump {
        line_index: Option<usize>,
        sheet_or_table: Option<String>,
        tree_path: Option<String>,
    },
    DataCodeSqlitePage(isize),

    // Global Ctrl+F search across all 5 containers
    GlobalFind,

    // Modifiers & global wheel (for Ctrl+Wheel document/code zoom)
    ModifiersChanged(keyboard::Modifiers),
    GlobalWheelScrolled(f32),

    // Outbound AMEBA IPC
    OpenInConverter,

    // Async background polling & events
    Tick,

    // Keyboard & Window events
    KeyPressed(keyboard::Key, keyboard::Modifiers),
    KeyReleased(keyboard::Key, keyboard::Modifiers),
    WindowIdResolved(Option<window::Id>),
}
