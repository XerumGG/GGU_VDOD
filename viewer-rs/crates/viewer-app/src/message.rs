use std::path::PathBuf;

use iced::keyboard;
use iced::window;
use viewer_core::{
    ArchiveDrawerTab, ArchiveSortKey, AudioChannelMode, AudioEqPreset, AudioViewMode, ChannelMode,
    CropRect, DataCodeDrawerTab, DataCodeViewMode, DeinterlaceMode, DocumentDrawerTab,
    DocumentLayoutMode, DocumentReadingTheme, DocumentZoomMode, FontDrawerTab, FontSpecimenPreset,
    FontViewMode, Model3DDrawerTab, PhotometricDrawerTab, PhotometricViewMode, PixelSample,
    ShadingMode, StudioLightPreset, TabId, TonemapMode, VideoAspectMode,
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

    // 3D Model viewport, shading, overlay, animation & snapshot controls
    Model3DSetShadingMode(ShadingMode),
    Model3DOpenChannelsMenu,
    Model3DToggleWireframe,
    Model3DToggleGrid,
    Model3DToggleBbox,
    Model3DToggleSkeleton,
    Model3DToggleOrtho,
    Model3DToggleUpAxis,
    Model3DToggleTurntable,
    Model3DResetCamera,
    Model3DSetPresetView(Model3DCameraPreset),
    Model3DCameraOrbit {
        dyaw: f32,
        dpitch: f32,
    },
    Model3DCameraPan {
        dx: f32,
        dy: f32,
    },
    Model3DCameraDolly(f32),
    Model3DToggleAnimPlay,
    Model3DStepAnim(f32),
    Model3DSeekAnim(f32),
    Model3DSelectClip(Option<usize>),
    Model3DOpenClipMenu,
    Model3DToggleAnimLoop,
    Model3DCycleAnimSpeed,
    Model3DTogglePrimitiveVisible(usize),
    Model3DSetMorphWeight {
        primitive_index: usize,
        morph_index: usize,
        weight: f32,
    },
    Model3DSceneSearchChanged(String),
    Model3DSelectDrawerTab(Model3DDrawerTab),
    Model3DRequestSnapshot,
    Model3DSnapshotReady {
        width: u32,
        height: u32,
        rgba: Vec<u8>,
    },
    Model3DAnimFrame(std::time::Instant),
    // Phase 6B Studio, IBL, CAD Cross-Section, Explode, Measure, Turntable Export & Layer B
    Model3DOpenLightingMenu,
    Model3DSetLightPreset(StudioLightPreset),
    Model3DLoadHdriDialog,
    Model3DToggleSkybox,
    Model3DSetEnvRotation(f32),
    Model3DSetEnvExposure(f32),
    Model3DToggleStudioSection,
    Model3DSetClipAxis(Model3DClipAxis),
    Model3DToggleClipFlip,
    Model3DSetClipOffset(f32),
    Model3DSetExplodeFactor(f32),
    Model3DToggleMeasureMode,
    Model3DMeasureClick {
        norm_x: f32,
        norm_y: f32,
        aspect: f32,
    },
    Model3DClearMeasurement,
    Model3DOpenExportMenu,
    Model3DExportTurntable(TurntableExportFormat),
    RetryActiveTabModel3DBackend,
    DismissModel3DBanner,

    // Archive & Disk Image controls
    ArchiveNavigateDir(String),
    ArchiveNavigateUp,
    ArchiveToggleFlatMode,
    ArchiveSortBy(ArchiveSortKey),
    ArchiveRowClick(u32),
    ArchiveScrolled(f32, f32),
    ArchiveJumpSegment(usize),
    ArchiveSearchQueryChanged(String),
    ArchiveClearSearch,
    ArchiveSelectDrawerTab(ArchiveDrawerTab),
    ArchiveToggleColumnsMenu,
    ArchiveToggleColumn(ArchiveSortKey),
    ArchiveToggleMoreMenu,
    ArchiveClosePopovers,
    ArchivePeekActive,
    ArchivePeekEntry(u32),
    ArchiveCancelPeek,
    ArchiveExtractSelected,
    ArchiveExtractAll,
    ArchiveExtractEntry(u32),
    ArchiveCancelExtract,
    ArchivePasswordInputChanged(String),
    ArchivePasswordSubmit,
    ArchivePasswordCancel,
    ArchiveCancelLoading,
    ArchiveRefresh,
    ArchiveDismissNotice,
    ArchiveRetryBackend,
    ArchiveDismissBackendBanner,
    ArchiveStartSha256,
    ArchiveCancelSha256,

    // Font Studio controls
    FontSetViewMode(FontViewMode),
    FontSelectDrawerTab(FontDrawerTab),
    FontSelectFace(usize),
    FontSampleTextChanged(String),
    FontSelectPreset(FontSpecimenPreset),
    FontSetSpecimenSize(f32),
    FontStepSpecimenSize(f32),
    FontSetTracking(f32),
    FontToggleGuides,
    FontToggleControlPoints,
    FontSetAxisValue([u8; 4], f32),
    FontSelectNamedInstance(usize),
    FontResetAxes,
    FontGlyphSearchChanged(String),
    FontGlyphTileClicked(u32),
    FontGlyphGridScrolled(f32, f32),
    FontGlyphSegmentJump(usize),

    // Photometric Studio controls
    PhotometricSetViewMode(PhotometricViewMode),
    PhotometricSelectDrawerTab(PhotometricDrawerTab),
    PhotometricToggleLogScale,
    PhotometricToggleC0,
    PhotometricToggleC90,
    PhotometricStepCPlane(f32),
    PhotometricSetCPlane(f32),
    PhotometricSetWallDistance(f32),
    PhotometricSetExposureMult(f32),
    PhotometricSetCct(f32),
    PhotometricSearchChanged(String),
    PhotometricTableScrolled(f32, f32),

    // Global Ctrl+F search across all 9 containers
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

/// Camera viewpoint preset for 3D Model inspection (`1` Front, `3` Right, `7` Top).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Model3DCameraPreset {
    Front,
    Right,
    Top,
}

/// Cross-section clipping plane axis for 3D CAD inspection.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum Model3DClipAxis {
    #[default]
    Off,
    X,
    Y,
    Z,
}

/// Turntable video export output format (`ffmpeg.exe` stdin pipe).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TurntableExportFormat {
    Mp4,
    Gif,
}
