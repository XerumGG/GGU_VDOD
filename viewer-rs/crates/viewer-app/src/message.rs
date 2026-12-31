use std::path::PathBuf;

use iced::keyboard;
use iced::window;
use viewer_core::{ChannelMode, CropRect, PixelSample, TabId, TonemapMode};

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
    Noop,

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

    // Outbound AMEBA IPC
    OpenInConverter,

    // Async background polling & events
    Tick,

    // Keyboard & Window events
    KeyPressed(keyboard::Key, keyboard::Modifiers),
    KeyReleased(keyboard::Key, keyboard::Modifiers),
    WindowIdResolved(Option<window::Id>),
}
