"""Bento Universal File Converter 2x2 workspace widget with progressive slide-reveal."""

from __future__ import annotations

from dataclasses import replace as _dc_replace
import logging
import math
import mimetypes
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading
import wave

from PySide6.QtCore import (
    Property,
    QEasingCurve,
    QEvent,
    QObject,
    QParallelAnimationGroup,
    QPropertyAnimation,
    QRectF,
    QRunnable,
    QSize,
    Qt,
    QThread,
    QThreadPool,
    QUrl,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QFont,
    QFontDatabase,
    QFontMetrics,
    QImage,
    QPainter,
    QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QBoxLayout,
    QComboBox,
    QFileDialog,
    QFrame,
    QGraphicsOpacityEffect,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid as _is_qt_valid

from ...config.paths import (
    get_default_ffmpeg_path,
    get_default_output_dir,
    get_default_pandoc_path,
    get_default_typst_path,
)
from ...converter import (
    TARGET_CATALOG,
    ComputeDevice,
    ConversionGraph,
    ConversionRoute,
    FileProbeInfo,
    TargetOption,
    TraversionGraph,
    UniversalConverter,
    build_default_conversion_graph,
    canon_ext,
    get_cached_compute_devices,
    get_universal_converter,
    normalize_ext,
    probe_file,
    resolve_compute_device,
)
from ...converter.worker import (
    ConversionJob,
    ConversionQueueManager,
    DeviceDetectRunnable,
    QuickPreviewCache,
    QuickPreviewResult,
    QuickPreviewRunnable,
    resolve_output_path,
)
from ...services.i18n import t
from .bubble_progress_banner import BubbleProgressBanner
from .icons import themed_icon
from .queue_log_panel import QueueAndLogPanel
from .widgets import detach_running_worker
from .theme import (
    app_font_tokens,
    get_mono_font_family,
    is_applying_theme,
    normalize_theme,
    sync_widget_tree_palettes,
    theme_palette_tokens,
)

logger = logging.getLogger(__name__)


def _resolve_cache_policy():
    """Return ``(CacheMode, CachePolicyManager)`` when ``core.cache_policy`` is available."""
    try:
        from ...core.cache_policy import CacheMode, get_cache_policy

        return CacheMode, get_cache_policy()
    except ImportError:
        return None, None

# Single-row scrollable 14-category pill strip (All + all 14 FormatCategory values).
_CATEGORY_TABS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    ("All", "converter.cat_all", "All", ("All",)),
    ("Image", "converter.cat_image", "Image", ("Image",)),
    ("Vector", "converter.cat_vector", "Vector", ("Vector",)),
    ("Video", "converter.cat_video", "Video", ("Video",)),
    ("Audio", "converter.cat_audio", "Audio", ("Audio",)),
    ("Document", "converter.cat_document", "Document", ("Document",)),
    ("Spreadsheet", "converter.cat_spreadsheet", "Spreadsheet", ("Spreadsheet",)),
    ("Presentation", "converter.cat_presentation", "Presentation", ("Presentation",)),
    ("Archive", "converter.cat_archive", "Archive", ("Archive",)),
    ("Data", "converter.cat_data", "Data", ("Data",)),
    ("Font", "converter.cat_font", "Font", ("Font",)),
    ("3D", "converter.cat_3d", "3D", ("3D", "MODEL_3D", "3D Model")),
    ("Database", "converter.cat_database", "Database", ("Database",)),
    ("Text", "converter.cat_text", "Text", ("Text",)),
    ("Code", "converter.cat_code", "Code", ("Code",)),
)

_POPULAR_DEFAULT_EXTS: frozenset[str] = frozenset({
    "MP4", "MKV", "WEBM", "MOV", "AVI", "GIF",
    "MP3", "WAV", "FLAC", "AAC", "OGG", "OPUS", "M4A",
    "PNG", "JPG", "WEBP", "AVIF", "BMP", "TIFF", "ICO", "SVG",
    "PDF", "DOCX", "MD", "HTML", "TXT", "RTF",
    "XLSX", "CSV", "TSV", "ODS",
    "PPTX", "ODP",
    "ZIP", "TAR", "7Z", "CBZ",
    "JSON", "YAML", "TOML", "XML",
    "TTF", "OTF", "WOFF2",
    "OBJ", "STL", "GLB", "PLY",
    "SQLITE", "SQL",
})

_ENGINE_MODES: tuple[tuple[str, str, str], ...] = (
    ("auto", "converter.engine_auto", "Auto (Fastest Native)"),
    ("ffmpeg", "converter.engine_ffmpeg", "Prefer FFmpeg"),
    ("image", "converter.engine_pillow", "Prefer Pillow"),
    ("document", "converter.engine_pandoc", "Prefer Pandoc"),
)

_DEST_MODES: tuple[tuple[str, str, str], ...] = (
    ("source", "converter.dest_same_short", "Same folder"),
    ("downloads", "converter.dest_downloads", "Downloads\\GGU_VDOD\\Converted"),
    ("custom", "converter.dest_custom", "Choose custom folder..."),
)


class _ConverterDropZone(QFrame):
    """Click-and-drop file staging target with dragActive QSS property."""

    files_dropped = Signal(list)
    clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ConverterDropZone")
        self.setAcceptDrops(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumHeight(64)
        self._compact = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 10, 14, 10)
        outer.setSpacing(4)
        outer.addStretch(1)

        self._content_host = QWidget(self)
        self._content_host.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._content_host.setStyleSheet("background: transparent;")

        self.icon_label = QLabel(self._content_host)
        self.icon_label.setFixedSize(24, 24)
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.icon_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.icon_label.setStyleSheet("background: transparent;")

        self.title_label = QLabel(self._content_host)
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.title_label.setStyleSheet("background: transparent; font-weight: 600;")

        self.sub_label = QLabel(self._content_host)
        self.sub_label.setObjectName("muted")
        self.sub_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.sub_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        self._content_layout = QBoxLayout(QBoxLayout.Direction.TopToBottom, self._content_host)
        self._content_layout.setContentsMargins(0, 0, 0, 0)
        self._content_layout.setSpacing(3)
        self._content_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._content_layout.addWidget(self.icon_label, 0, Qt.AlignmentFlag.AlignCenter)
        self._content_layout.addWidget(self.title_label, 0, Qt.AlignmentFlag.AlignCenter)
        self._content_layout.addWidget(self.sub_label, 0, Qt.AlignmentFlag.AlignCenter)

        outer.addWidget(self._content_host, 0, Qt.AlignmentFlag.AlignCenter)
        outer.addStretch(1)

    def set_compact(self, compact: bool) -> None:
        compact_flag = bool(compact)
        if self._compact == compact_flag:
            return
        self._compact = compact_flag
        outer = self.layout()
        if compact_flag:
            if outer is not None:
                outer.setContentsMargins(12, 6, 12, 6)
            self._content_layout.setDirection(QBoxLayout.Direction.LeftToRight)
            self._content_layout.setSpacing(8)
        else:
            if outer is not None:
                outer.setContentsMargins(14, 10, 14, 10)
            self._content_layout.setDirection(QBoxLayout.Direction.TopToBottom)
            self._content_layout.setSpacing(3)

    def _set_drag_active(self, active: bool) -> None:
        val = "true" if active else "false"
        if self.property("dragActive") == val:
            return
        self.setProperty("dragActive", val)
        self.style().unpolish(self)
        self.style().polish(self)

    @staticmethod
    def _extract_local_files(mime) -> list[Path]:
        if mime is None or not mime.hasUrls():
            return []
        files: list[Path] = []
        for url in mime.urls():
            if not url.isLocalFile():
                continue
            p = Path(url.toLocalFile())
            if p.is_file():
                files.append(p)
        return files

    def dragEnterEvent(self, event) -> None:
        if self._extract_local_files(event.mimeData()):
            self._set_drag_active(True)
            event.acceptProposedAction()
            return
        event.ignore()

    def dragMoveEvent(self, event) -> None:
        if self._extract_local_files(event.mimeData()):
            event.acceptProposedAction()
            return
        event.ignore()

    def dragLeaveEvent(self, event) -> None:
        self._set_drag_active(False)
        super().dragLeaveEvent(event)

    def dropEvent(self, event) -> None:
        self._set_drag_active(False)
        files = self._extract_local_files(event.mimeData())
        if files:
            self.files_dropped.emit(files)
            event.acceptProposedAction()
            return
        event.ignore()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.pos()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class _StagedFileRow(QFrame):
    """Compact staged file row with .EXT pill, middle-elided filename, metadata, and remove SVG button."""

    selected_requested = Signal(str)
    remove_requested = Signal(str)

    def __init__(self, path: Path, probe: FileProbeInfo, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ConverterFileRow")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(40)
        self.path_key = os.path.normcase(os.path.abspath(str(path)))
        self.file_path = path
        self.probe = probe
        self._full_name = probe.filename or path.name

        row = QHBoxLayout(self)
        row.setContentsMargins(8, 3, 6, 3)
        row.setSpacing(8)

        self.ext_pill = QLabel(f".{probe.ext or 'FILE'}", self)
        self.ext_pill.setObjectName("ConverterExtPill")
        self.ext_pill.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.ext_pill.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        info_col = QVBoxLayout()
        info_col.setContentsMargins(0, 0, 0, 0)
        info_col.setSpacing(0)

        self.name_label = QLabel(self)
        self.name_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.name_label.setStyleSheet("background: transparent; font-weight: 600;")
        self.name_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.name_label.setToolTip(self._full_name)

        self.meta_label = QLabel(self)
        self.meta_label.setObjectName("muted")
        self.meta_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.meta_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

        info_col.addWidget(self.name_label)
        info_col.addWidget(self.meta_label)

        self.remove_btn = QToolButton(self)
        self.remove_btn.setFixedSize(22, 22)
        self.remove_btn.setIconSize(QSize(12, 12))
        self.remove_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.remove_btn.setStyleSheet(
            "QToolButton { padding: 2px; border: none; background: transparent; border-radius: 6px; }"
        )
        self.remove_btn.clicked.connect(lambda: self.remove_requested.emit(self.path_key))

        row.addWidget(self.ext_pill, 0, Qt.AlignmentFlag.AlignVCenter)
        row.addLayout(info_col, 1)
        row.addWidget(self.remove_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.setToolTip(str(path))
        self.update_probe(probe)

    def update_probe(self, probe: FileProbeInfo) -> None:
        self.probe = probe
        self._full_name = probe.filename or self.file_path.name
        self.ext_pill.setText(f".{probe.ext or 'FILE'}")
        self.name_label.setToolTip(self._full_name)
        self._refresh_elided_texts()

    def _refresh_elided_texts(self) -> None:
        avail_w = max(140, self.name_label.width() or (self.width() - 108))
        fm = QFontMetrics(self.name_label.font())
        self.name_label.setText(
            fm.elidedText(self._full_name, Qt.TextElideMode.ElideMiddle, avail_w)
        )
        summary = str(self.probe.summary or "").strip()
        size_txt = str(self.probe.size_text or "").strip()
        meta_parts: list[str] = []
        if size_txt and size_txt not in summary:
            meta_parts.append(size_txt)
        if summary:
            meta_parts.append(summary)
        meta_text = " · ".join(p for p in meta_parts if p)
        mfm = QFontMetrics(self.meta_label.font())
        self.meta_label.setText(
            mfm.elidedText(meta_text, Qt.TextElideMode.ElideRight, avail_w)
        )

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._refresh_elided_texts()

    def set_selected(self, selected: bool) -> None:
        val = "true" if selected else "false"
        if self.property("selected") == val:
            return
        self.setProperty("selected", val)
        self.style().unpolish(self)
        self.style().polish(self)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.pos()):
            self.selected_requested.emit(self.path_key)
        super().mouseReleaseEvent(event)


class _QuickPreviewVisual(QFrame):
    """Edge-to-edge 16:9 visual canvas rendering image, keyframe, waveform, snippet, or idle icon."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("QuickPreviewVisual")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMinimumSize(200, 112)
        self._kind = "idle"
        self._image: QImage | None = None
        self._bars: list[float] = []
        self._snippet = ""
        self._category = ""
        self._font_path: Path | None = None
        self._theme = None

    def set_idle(self, theme=None) -> None:
        self._kind = "idle"
        self._image = None
        self._bars = []
        self._snippet = ""
        self._category = ""
        self._font_path = None
        self._theme = theme
        self.update()

    def set_preview(self, result: QuickPreviewResult, theme=None) -> None:
        self._kind = result.preview_kind or "generic"
        self._image = result.image
        self._bars = list(result.waveform_bars)
        self._snippet = result.text_snippet or ""
        self._category = result.probe.category if result.probe else ""
        self._font_path = result.path if self._kind == "font" else None
        self._theme = theme
        self.update()

    def refresh_theme(self, theme=None) -> None:
        self._theme = theme
        self.update()

    def _active_tokens(self):
        app = QApplication.instance()
        raw = (
            self._theme
            if isinstance(self._theme, dict)
            else (app.property("ggu_theme") if app is not None else None)
        )
        resolved = normalize_theme(raw) if isinstance(raw, dict) else None
        return resolved, theme_palette_tokens(resolved)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        resolved, tokens = self._active_tokens()
        w = self.width()
        h = self.height()
        if w <= 4 or h <= 4:
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        if self._image is not None and not self._image.isNull():
            pm = QPixmap.fromImage(self._image)
            scaled = pm.scaled(
                max(1, w - 12),
                max(1, h - 12),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            x = (w - scaled.width()) // 2
            y = (h - scaled.height()) // 2
            painter.drawPixmap(x, y, scaled)
            painter.end()
            return

        if self._kind == "audio" and self._bars:
            bars = self._bars[:36]
            pad_x = max(18.0, w * 0.08)
            pad_y = max(18.0, h * 0.16)
            avail_w = max(16.0, w - pad_x * 2)
            avail_h = max(16.0, h - pad_y * 2)
            step = avail_w / max(1, len(bars))
            bar_w = max(2.2, step * 0.56)
            bar_color = QColor(tokens["accent"])
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(bar_color)
            mid_y = h / 2.0
            for idx, amp in enumerate(bars):
                bar_h = max(5.0, min(avail_h, amp * avail_h))
                bx = pad_x + idx * step + (step - bar_w) / 2.0
                by = mid_y - bar_h / 2.0
                painter.drawRoundedRect(QRectF(bx, by, bar_w, bar_h), 1.5, 1.5)
            painter.end()
            return

        if self._kind == "font" and self._font_path is not None and self._font_path.is_file():
            font_id = -1
            try:
                font_id = QFontDatabase.addApplicationFont(str(self._font_path))
                families = QFontDatabase.applicationFontFamilies(font_id) if font_id >= 0 else []
                family = families[0] if families else ""
                if family:
                    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
                    painter.setPen(QColor(tokens["text"]))
                    f_lg = QFont(family, 18)
                    painter.setFont(f_lg)
                    painter.drawText(
                        QRectF(14, 14, max(20, w - 28), 38),
                        int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                        "Aa Bb Cc 0123456789",
                    )
                    f_md = QFont(family, 11)
                    painter.setFont(f_md)
                    painter.setPen(QColor(tokens["muted"]))
                    painter.drawText(
                        QRectF(14, 56, max(20, w - 28), max(20, h - 68)),
                        int(Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextWordWrap),
                        "The quick brown fox jumps over the lazy dog.",
                    )
                    painter.end()
                    return
            except Exception:
                pass
            finally:
                if font_id >= 0:
                    try:
                        QFontDatabase.removeApplicationFont(font_id)
                    except Exception:
                        pass

        if self._snippet:
            lines = [ln.rstrip() for ln in self._snippet.splitlines() if ln.strip()][:18]
            if lines:
                font = QFont(get_mono_font_family())
                font.setPointSize(max(8, app_font_tokens()["pt_sm"]))
                painter.setFont(font)
                painter.setPen(QColor(tokens["text"]))
                fm = painter.fontMetrics()
                line_h = max(14, fm.height() + 3)
                y = 14
                max_w = max(40, w - 24)
                for ln in lines:
                    elided = fm.elidedText(ln, Qt.TextElideMode.ElideRight, max_w)
                    painter.drawText(12, y + fm.ascent(), elided)
                    y += line_h
                    if y > h - 10:
                        break
                painter.end()
                return

        if self._kind == "idle":
            pm = themed_icon("preview", theme=resolved, color=tokens["muted"], size=36).pixmap(
                QSize(36, 36)
            )
            painter.drawPixmap((w - pm.width()) // 2, (h - pm.height()) // 2, pm)
            painter.end()
            return

        icon_name = {
            "Video": "video",
            "Audio": "audio",
            "Image": "image",
            "Vector": "image",
            "Document": "library",
            "Data": "preview",
            "Archive": "folder",
        }.get(self._category, "preview")
        pm = themed_icon(icon_name, theme=resolved, color=tokens["muted"], size=34).pixmap(
            QSize(34, 34)
        )
        painter.drawPixmap((w - pm.width()) // 2, (h - pm.height()) // 2, pm)
        painter.end()


class _TopRowHost(QWidget):
    """Transparent top-row host that positions Input Files and Convert To during slide-reveal."""

    def __init__(self, on_resize, size_provider, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ConverterTopRowHost")
        self.setStyleSheet("QWidget#ConverterTopRowHost { background: transparent; }")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._on_resize = on_resize
        self._size_provider = size_provider

    def sizeHint(self) -> QSize:
        return self._size_provider(minimum=False)

    def minimumSizeHint(self) -> QSize:
        return self._size_provider(minimum=True)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._on_resize()


def _reveal_path_in_explorer(path: Path) -> None:
    """Open the system file manager highlighting *path* or its parent folder."""
    target = Path(path)
    if sys.platform == "win32" and target.is_file():
        try:
            subprocess.Popen(
                ["explorer", "/select,", str(target)],
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            return
        except Exception as exc:
            logger.debug("Explorer /select failed for %s: %s", target, exc)

    folder = target.parent if target.parent.exists() else target
    if folder.exists():
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))


def _normalize_category_name(raw_cat: object) -> str:
    """Normalize FormatCategory enum or string to canonical UI category label."""
    val = getattr(raw_cat, "value", raw_cat)
    text = str(val or "").strip()
    upper = text.upper()
    mapping = {
        "MODEL_3D": "3D",
        "3D": "3D",
        "3D MODEL": "3D",
        "IMAGE": "Image",
        "VECTOR": "Vector",
        "VIDEO": "Video",
        "AUDIO": "Audio",
        "DOCUMENT": "Document",
        "SPREADSHEET": "Spreadsheet",
        "PRESENTATION": "Presentation",
        "ARCHIVE": "Archive",
        "DATA": "Data",
        "FONT": "Font",
        "DATABASE": "Database",
        "TEXT": "Text",
        "CODE": "Code",
    }
    return mapping.get(upper, text.title() if text else "Data")


def _canon_ui_ext(ext: str | None, registry=None) -> str:
    """Resolve a format extension to canonical uppercase without conflating distinct registry entries."""
    if not ext:
        return ""
    if registry is not None:
        resolved = registry.resolve_alias(ext)
        if resolved:
            return resolved.upper()
    cleaned = canon_ext(ext)
    return cleaned.upper() if cleaned else normalize_ext(ext)


def _is_utf8_text_file(path: Path) -> bool:
    """Return True if *path* begins with valid text bytes (UTF-8 or UTF-16 BOM)."""
    try:
        with path.open("rb") as fh:
            chunk = fh.read(1024)
    except OSError:
        return False
    if not chunk:
        return True
    if chunk.startswith((b"\xff\xfe", b"\xfe\xff")):
        return True
    if b"\x00" in chunk:
        return False
    try:
        chunk.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


def _resolve_probe_fallback(
    path: Path,
    probe: FileProbeInfo,
    converter: UniversalConverter,
) -> FileProbeInfo:
    """Resolve unknown file extensions via FormatRegistry, MIME guessing, or UTF-8 text detection."""
    reg = converter.registry
    canon = _canon_ui_ext(probe.ext, reg)
    if canon and converter.reachable_targets(canon):
        if canon != probe.ext:
            fmt = reg.get(canon)
            cat = fmt.category.value if fmt is not None else probe.category
            return _dc_replace(probe, ext=canon, category=cat)
        return probe

    mime_type, _ = mimetypes.guess_type(str(path))
    if mime_type:
        mime_lower = mime_type.lower()
        for fmt in reg.all_formats():
            if fmt.mime.lower() == mime_lower and converter.reachable_targets(fmt.ext):
                ext_up = fmt.ext.upper()
                cat = fmt.category.value
                summary = f"{ext_up} · {cat} · {probe.size_text}"
                return _dc_replace(probe, ext=ext_up, category=cat, summary=summary)

    if path.is_file() and _is_utf8_text_file(path):
        snippet = probe.text_snippet
        if not snippet:
            try:
                raw = path.read_bytes()[:1024]
                if raw.startswith(b"\xef\xbb\xbf"):
                    raw = raw[3:]
                snippet = "\n".join(raw.decode("utf-8", errors="replace").strip().splitlines()[:12]).strip()
            except OSError:
                snippet = ""
        return _dc_replace(
            probe,
            ext="TXT",
            category="Text",
            summary=f"TXT · Text · {probe.size_text}",
            text_snippet=snippet,
        )

    return probe


def _load_canonical_formats(
    registry=None,
) -> list[tuple[str, str, str, str, bool, tuple[str, ...]]]:
    """Return deduplicated format entries: (ext_upper, category, name, engine, is_popular, aliases_lower)."""
    seen: set[str] = set()
    entries: list[tuple[str, str, str, str, bool, tuple[str, ...]]] = []

    reg = registry
    if reg is None:
        try:
            from ...converter import registry as _reg_mod  # type: ignore

            reg_cls = getattr(_reg_mod, "FormatRegistry", None)
            get_reg = getattr(_reg_mod, "get_default_registry", None)
            reg = get_reg() if callable(get_reg) else (reg_cls() if reg_cls is not None else None)
        except Exception:
            reg = None

    if reg is not None and hasattr(reg, "all_formats"):
        for fmt in reg.all_formats():
            ext = _canon_ui_ext(getattr(fmt, "ext", ""), reg)
            if not ext or ext in seen:
                continue
            seen.add(ext)
            cat = _normalize_category_name(getattr(fmt, "category", ""))
            name = str(getattr(fmt, "name", "") or ext)
            aliases = tuple(str(a).lower() for a in (getattr(fmt, "aliases", ()) or ()) if a)
            is_pop = bool(getattr(fmt, "is_popular", False)) or (ext in _POPULAR_DEFAULT_EXTS)
            entries.append((ext, cat, name, "Auto", is_pop, aliases))
        if entries:
            return entries

    for spec in TARGET_CATALOG:
        ext = normalize_ext(spec.ext)
        if not ext or ext in seen:
            continue
        seen.add(ext)
        cat = _normalize_category_name(spec.category)
        is_pop = ext in _POPULAR_DEFAULT_EXTS
        entries.append((ext, cat, spec.description or ext, spec.engine or "Auto", is_pop, ()))
    return entries


def _route_hops_and_engines(route: object) -> tuple[list[str], list[str]]:
    """Extract (hops, engines) from either legacy or new ConversionRoute."""
    if route is None:
        return [], []
    hops_attr = getattr(route, "hops", None)
    engines_attr = getattr(route, "engines", None)
    if hops_attr:
        return [str(h).upper() for h in hops_attr], list(engines_attr or [])
    edges_attr = getattr(route, "edges", None)
    if edges_attr:
        edges_list = list(edges_attr)
        hops = [str(edges_list[0].src).upper()] + [str(e.dst).upper() for e in edges_list]
        engines = [str(getattr(e, "handler_id", "Native")) for e in edges_list]
        return hops, engines
    return [], []


class _EnhancedPreviewSignals(QObject):
    ready = Signal(object)
    failed = Signal(str, str)


class _EnhancedPreviewRunnable(QRunnable):
    """Non-blocking Quick Preview runnable covering Video, Image/Vector, Document, Audio, Text/Data/Code/DB, Archive, Font, 3D."""

    def __init__(
        self,
        path: Path | str,
        *,
        cache: QuickPreviewCache | None = None,
        max_size: tuple[int, int] = (640, 360),
        custom_ffmpeg_path: str = "",
        cancel_event: threading.Event | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__()
        self.path = Path(path)
        self.cache = cache
        self.max_size = max_size
        self.custom_ffmpeg_path = custom_ffmpeg_path
        self.cancel_event = cancel_event
        self.signals = _EnhancedPreviewSignals(parent)

    def run(self) -> None:
        import time as _time

        started = _time.perf_counter()
        key = QuickPreviewCache.make_key(self.path)
        if self.cancel_event is not None and self.cancel_event.is_set():
            return
        if self.cache is not None:
            cached = self.cache.get(key)
            if cached is not None:
                hit = QuickPreviewResult(
                    path=cached.path,
                    cache_key=cached.cache_key,
                    probe=cached.probe,
                    image=cached.image,
                    waveform_bars=list(cached.waveform_bars),
                    text_snippet=cached.text_snippet,
                    preview_kind=cached.preview_kind,
                    elapsed_ms=round((_time.perf_counter() - started) * 1000.0, 2),
                    from_cache=True,
                    error=cached.error,
                )
                self._emit_ready(hit)
                return

        try:
            probe = probe_file(
                self.path,
                run_ffprobe=True,
                custom_ffmpeg_path=self.custom_ffmpeg_path,
                timeout=6,
            )
            if self.cancel_event is not None and self.cancel_event.is_set():
                return

            ext = (probe.ext or self.path.suffix.lstrip(".")).upper()
            cat = _normalize_category_name(probe.category)
            image: QImage | None = None
            bars: list[float] = []
            snippet = ""
            kind = "generic"

            if ext in ("SVG", "SVGZ"):
                kind, image, snippet = self._preview_vector(ext)
            elif cat == "Document" or ext in ("PDF", "XPS", "EPUB", "MOBI", "FB2", "CBZ"):
                kind, image, snippet = self._preview_document(ext, probe)
            elif cat == "Archive" or ext in ("ZIP", "TAR", "GZ", "TGZ", "BZ2", "TBZ2", "XZ", "TXZ", "7Z", "ZST", "TZST", "CBZ", "CBT"):
                kind, snippet = self._preview_archive(ext)
            elif cat == "Font" or ext in ("TTF", "OTF", "WOFF", "WOFF2", "TTC"):
                kind, image, snippet = self._preview_font()
            elif cat == "3D" or ext in ("OBJ", "STL", "PLY", "OFF", "GLB", "GLTF", "3MF", "DAE", "BBMODEL", "XYZ"):
                kind, snippet = self._preview_3d(ext)
            elif cat == "Database" or ext in ("DB", "SQLITE", "SQLITE3", "ITDB"):
                kind, snippet = self._preview_database()
            elif cat in ("Text", "Data", "Code", "Spreadsheet", "Presentation") or ext in (
                "TXT", "MD", "JSON", "JSONL", "NDJSON", "JSON5", "JSONC", "YAML", "YML", "TOML",
                "XML", "CSV", "TSV", "INI", "CFG", "CONF", "ENV", "PROPERTIES", "LOG", "ANS",
                "PY", "JS", "TS", "HTML", "HTM", "CSS", "SQL", "SRT", "VTT", "ASS", "SSA",
                "SBV", "LRC", "ICS", "VCF", "M3U", "M3U8", "PLS", "XSPF", "B64", "HEX", "DATAURI",
            ):
                kind, snippet = self._preview_text_capped()

            if kind == "generic":
                # Delegate Video, Image, Audio, and fallback to QuickPreviewRunnable logic
                delegate = QuickPreviewRunnable(
                    self.path,
                    cache=None,
                    max_size=self.max_size,
                    custom_ffmpeg_path=self.custom_ffmpeg_path,
                    cancel_event=self.cancel_event,
                )
                holder: list[QuickPreviewResult] = []
                delegate.signals.ready.connect(holder.append)
                delegate.run()
                if holder:
                    res = holder[0]
                    image = res.image
                    bars = list(res.waveform_bars)
                    snippet = res.text_snippet
                    kind = res.preview_kind
                if kind == "generic" and _is_utf8_text_file(self.path):
                    kind, snippet = self._preview_text_capped()

            result = QuickPreviewResult(
                path=self.path,
                cache_key=key,
                probe=probe,
                image=image,
                waveform_bars=bars,
                text_snippet=snippet,
                preview_kind=kind,
                elapsed_ms=round((_time.perf_counter() - started) * 1000.0, 2),
                from_cache=False,
            )
            if self.cache is not None:
                self.cache.put(key, result)
            self._emit_ready(result)
        except Exception as exc:
            self._emit_failed(str(exc))

    def _preview_vector(self, ext: str) -> tuple[str, QImage | None, str]:
        try:
            from PySide6.QtSvg import QSvgRenderer
            import gzip

            raw = self.path.read_bytes()
            if ext == "SVGZ":
                raw = gzip.decompress(raw)
            renderer = QSvgRenderer(raw)
            if renderer.isValid():
                img = QImage(self.max_size[0], self.max_size[1], QImage.Format.Format_ARGB32)
                img.fill(Qt.GlobalColor.transparent)
                p = QPainter(img)
                renderer.render(p, QRectF(0, 0, self.max_size[0], self.max_size[1]))
                p.end()
                return "image", img, ""
        except Exception:
            pass
        return self._preview_text_capped()

    def _preview_document(self, ext: str, probe: FileProbeInfo) -> tuple[str, QImage | None, str]:
        try:
            import fitz  # PyMuPDF

            with fitz.open(str(self.path)) as doc:
                if doc.page_count > 0:
                    page = doc.load_page(0)
                    pix = page.get_pixmap(matrix=fitz.Matrix(1.25, 1.25), alpha=False)
                    fmt = QImage.Format.Format_RGB888 if pix.n == 3 else QImage.Format.Format_RGBA8888
                    img = QImage(pix.samples, pix.width, pix.height, pix.stride, fmt).copy()
                    return "image", img, ""
        except Exception:
            pass
        if probe.text_snippet:
            return "text", None, "\n".join(probe.text_snippet.splitlines()[:30])
        if ext in ("MD", "HTML", "HTM", "RTF", "RST", "ADOC", "ASCIIDOC", "TEX", "LATEX", "ORG", "TYP"):
            txt_kind, txt_snip = self._preview_text_capped()
            if txt_snip:
                return txt_kind, None, txt_snip
        return "generic", None, ""

    def _preview_archive(self, ext: str) -> tuple[str, str]:
        import tarfile
        import zipfile

        names: list[str] = []
        total = 0
        try:
            if zipfile.is_zipfile(self.path):
                with zipfile.ZipFile(self.path, "r") as zf:
                    infos = zf.infolist()
                    total = len(infos)
                    names = [info.filename for info in infos[:15]]
            elif tarfile.is_tarfile(self.path):
                with tarfile.open(self.path, "r:*") as tf:
                    members = tf.getmembers()
                    total = len(members)
                    names = [m.name for m in members[:15]]
        except Exception:
            pass
        if total > 0 or names:
            header = f"Archive entries: {total}"
            if total > 15:
                header += " (showing first 15)"
            return "archive", "\n".join([header, *names])
        return "generic", ""

    def _preview_font(self) -> tuple[str, QImage | None, str]:
        if self.path.is_file():
            return "font", None, f"Font file: {self.path.name}"
        return "generic", None, ""

    def _preview_3d(self, ext: str) -> tuple[str, str]:
        if ext == "OBJ":
            verts = 0
            faces = 0
            min_xyz = [float("inf")] * 3
            max_xyz = [float("-inf")] * 3
            try:
                with self.path.open("r", encoding="utf-8", errors="ignore") as fh:
                    for i, line in enumerate(fh):
                        if i > 50_000:
                            break
                        if line.startswith("v "):
                            verts += 1
                            parts = line.split()
                            if len(parts) >= 4:
                                for idx in range(3):
                                    val = float(parts[idx + 1])
                                    min_xyz[idx] = min(min_xyz[idx], val)
                                    max_xyz[idx] = max(max_xyz[idx], val)
                        elif line.startswith("f "):
                            faces += 1
                lines = ["3D Mesh (.OBJ)", f"Vertices: {verts:,}", f"Faces: {faces:,}"]
                if verts > 0 and min_xyz[0] != float("inf"):
                    dims = [max_xyz[i] - min_xyz[i] for i in range(3)]
                    lines.append(f"Bounds: {dims[0]:.2f} x {dims[1]:.2f} x {dims[2]:.2f}")
                return "text", "\n".join(lines)
            except Exception:
                pass
        try:
            import trimesh

            mesh = trimesh.load(str(self.path), force="mesh")
            v_cnt = len(getattr(mesh, "vertices", ()))
            f_cnt = len(getattr(mesh, "faces", ()))
            bounds = getattr(mesh, "extents", None)
            lines = [f"3D Model (.{ext})", f"Vertices: {v_cnt:,}", f"Faces: {f_cnt:,}"]
            if bounds is not None and len(bounds) >= 3:
                lines.append(f"Bounds: {bounds[0]:.2f} x {bounds[1]:.2f} x {bounds[2]:.2f}")
            return "text", "\n".join(lines)
        except Exception:
            return "text", f"3D Model (.{ext})\nSize: {self.path.stat().st_size:,} bytes"

    def _preview_database(self) -> tuple[str, str]:
        import sqlite3

        try:
            conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=2.0)
            try:
                cur = conn.cursor()
                cur.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name LIMIT 25")
                tables = [r[0] for r in cur.fetchall()]
                lines = [f"SQLite Database ({len(tables)} tables)"]
                for tbl in tables[:15]:
                    safe_tbl = tbl.replace('"', '""')
                    try:
                        cnt = cur.execute(f'SELECT COUNT(*) FROM "{safe_tbl}"').fetchone()[0]
                        lines.append(f"{tbl}: {cnt:,} rows")
                    except Exception:
                        lines.append(tbl)
                return "text", "\n".join(lines)
            finally:
                conn.close()
        except Exception:
            return self._preview_text_capped()

    def _preview_text_capped(self) -> tuple[str, str]:
        try:
            with self.path.open("rb") as fh:
                raw = fh.read(16_384)
            text = raw.decode("utf-8", errors="replace")
            lines = text.splitlines()[:30]
            if lines:
                return "text", "\n".join(lines)
        except Exception:
            pass
        return "generic", ""

    def _emit_ready(self, result: QuickPreviewResult) -> None:
        try:
            if _is_qt_valid(self.signals):
                self.signals.ready.emit(result)
        except RuntimeError:
            pass
        finally:
            try:
                if _is_qt_valid(self.signals):
                    self.signals.deleteLater()
            except RuntimeError:
                pass

    def _emit_failed(self, err: str) -> None:
        try:
            if _is_qt_valid(self.signals):
                self.signals.failed.emit(str(self.path), err)
        except RuntimeError:
            pass
        finally:
            try:
                if _is_qt_valid(self.signals):
                    self.signals.deleteLater()
            except RuntimeError:
                pass


_OPTIONAL_DEP_DISPLAY_NAMES: dict[str, str] = {
    "pandoc": "Pandoc",
    "typst": "Typst",
}

_PANDOC_DOCUMENT_EXTS: frozenset[str] = frozenset({
    "DOCX", "ODT", "EPUB", "RTF", "MD", "HTML", "RST", "ADOC",
    "TEX", "ORG", "TEXI", "MAN", "OPML", "WIKI", "IPYNB", "TYP",
})

_PANDOC_EXCLUSIVE_EXTS: frozenset[str] = frozenset({
    "TEXI", "MAN", "OPML", "WIKI", "IPYNB",
})

_PANDOC_TARGET_EXTS: frozenset[str] = _PANDOC_DOCUMENT_EXTS | {"TXT", "PDF"}


class _OptionalDepInstallWorker(QThread):
    """Non-blocking background worker invoking ``ctx.deps.ensure_optional(dep_id)``."""

    progress_changed = Signal(str, object)
    finished_install = Signal(str, bool, str)

    def __init__(self, plugin_ctx, dep_id: str, parent=None) -> None:
        super().__init__(parent)
        self._ctx = plugin_ctx
        self._dep_id = dep_id
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    def run(self) -> None:
        try:
            self._ctx.deps.ensure_optional(
                self._dep_id,
                progress_cb=lambda dp: self.progress_changed.emit(self._dep_id, dp),
                cancel_event=self._cancel_event,
            )
            self.finished_install.emit(self._dep_id, True, "")
        except Exception as exc:
            self.finished_install.emit(self._dep_id, False, str(exc))


class ConverterWorkspaceWidget(QWidget):
    """Minimal 2x2 Universal File Converter workspace with progressive slide-reveal and GPU selection."""

    staged_count_changed = Signal(int)
    device_changed = Signal(str)
    optional_dep_installed = Signal(str)

    def __init__(self, parent: QWidget | None = None, *, plugin_ctx=None, plugin_host=None) -> None:
        super().__init__(parent)
        self._plugin_ctx = plugin_ctx
        self._plugin_host = plugin_host
        self._optional_dep_id: str | None = None
        self._optional_dep_worker: _OptionalDepInstallWorker | None = None
        self._shutting_down = False
        self._applying_theme = False
        self._cache_mode_cls, self._cache_policy = _resolve_cache_policy()
        self._private_mode_active: bool = self._is_private_mode()
        self._private_preview_keys: set[tuple[str, int, int]] = set()
        self._private_temp_files: list[Path] = []
        self._private_job_ids: set[str] = set()
        self._pre_private_log_text: str | None = None
        self._pre_private_log_count: int = 0
        self._cache_policy_connected: bool = False

        self._converter: UniversalConverter = get_universal_converter()
        self._graph: TraversionGraph | ConversionGraph = self._converter.graph
        self._preview_cache = QuickPreviewCache(max_entries=64)
        self._preview_pool = QThreadPool(self)
        self._preview_pool.setMaxThreadCount(2)
        self._preview_cancel_event = threading.Event()
        self._preview_seq = 0

        self._device_pool = QThreadPool(self)
        self._device_pool.setMaxThreadCount(1)
        self._device_cancel_event = threading.Event()
        self._device_probe_gen = 0
        self._detected_devices: tuple[ComputeDevice, ...] = get_cached_compute_devices()
        self._devices_probed: bool = bool(self._detected_devices)
        self._selected_device_id: str = "auto"

        self._queue_manager = ConversionQueueManager(self, max_workers=2, graph=self._graph)
        self._queue_manager.set_converter(self._converter)
        self._queue_manager.job_started.connect(self._on_job_started)
        self._queue_manager.job_progress.connect(self._on_job_progress)
        self._queue_manager.job_finished.connect(self._on_job_finished)
        self._queue_manager.log_emitted.connect(self._append_log)
        self._queue_manager.queue_finished.connect(self._on_queue_finished)

        self._staged_paths: list[Path] = []
        self._staged_probes: dict[str, FileProbeInfo] = {}
        self._staged_rows: dict[str, _StagedFileRow] = {}
        self._temp_sample_files: list[Path] = []
        self._selected_path_key: str = ""
        self._active_category: str = "All"
        self._selected_target_ext: str = "MP4"
        self._user_picked_target: bool = False
        self._custom_output_dir: Path | None = None
        self._last_dest_mode: str = "source"
        self._paused = False
        self._active_job_id: str = ""
        self._job_rows: dict[str, int] = {}
        self._job_progress_bars: dict[str, QProgressBar] = {}
        self._jobs_by_id: dict[str, ConversionJob] = {}
        self._cat_buttons: dict[str, QPushButton] = {}
        self._canonical_formats = _load_canonical_formats(self._converter.registry)
        self._search_index: list[tuple[str, str, str, str, bool, str]] = [
            (
                ext,
                cat,
                name,
                engine,
                is_pop,
                f"{ext.lower()} {cat.lower()} {name.lower()} {engine.lower()} {' '.join(aliases)}",
            )
            for ext, cat, name, engine, is_pop, aliases in self._canonical_formats
        ]
        self._format_tiles: dict[str, tuple[str, str, str, str, QToolButton]] = {}
        self._tile_columns = 6
        self._log_count = 0
        self._qp_full_name = ""
        self._route_preview_full = ""

        self._reveal_progress = 0.0
        self._target_revealed = False
        self._reveal_group = QParallelAnimationGroup(self)
        self._reveal_anim = QPropertyAnimation(self, b"revealProgress", self)
        self._reveal_anim.setDuration(240)
        self._reveal_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._reveal_group.addAnimation(self._reveal_anim)
        self._reveal_group.finished.connect(self._on_reveal_anim_finished)
        self._target_opacity_effect: QGraphicsOpacityEffect | None = None

        self._init_ui()
        self._populate_device_combo()
        self.refresh_theme()
        self.retranslate_ui()
        self._refresh_target_grid()
        self._update_route_and_actions()
        self._sync_staged_empty_state()
        self._apply_top_row_geometry()
        self._start_device_probe()
        if self._cache_policy is not None and hasattr(self._cache_policy, "mode_changed"):
            try:
                self._cache_policy.mode_changed.connect(self._on_cache_mode_changed)
                self._cache_policy_connected = True
            except Exception as exc:
                logger.debug("Could not connect ConverterWorkspaceWidget cache mode signal: %s", exc)

    def _is_private_mode(self) -> bool:
        policy = getattr(self, "_cache_policy", None)
        if policy is None:
            return False
        try:
            return bool(policy.is_private())
        except Exception:
            return False

    def should_persist_history(self) -> bool:
        """Return False when Private Mode disables persisting recent format/file state."""
        policy = getattr(self, "_cache_policy", None)
        if policy is None:
            return True
        try:
            return bool(policy.should_persist_history())
        except Exception:
            return True

    def get_preview_temp_dir(self) -> Path:
        """Return the active Quick Preview temp directory routed through CachePolicyManager."""
        policy = getattr(self, "_cache_policy", None)
        if policy is not None:
            try:
                temp_dir = Path(policy.get_temp_dir("ggu_prev_"))
                temp_dir.mkdir(parents=True, exist_ok=True)
                return temp_dir
            except Exception as exc:
                logger.debug("CachePolicy get_temp_dir fallback for preview: %s", exc)
        fallback = Path(tempfile.gettempdir()) / "ggu_prev_samples"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback

    def _sync_private_mode_cards(self) -> None:
        val = "true" if self._is_private_mode() else "false"
        for card in (
            getattr(self, "input_card", None),
            getattr(self, "target_card", None),
            getattr(self, "quick_preview_card", None),
            getattr(self, "bottom_card", None),
        ):
            if card is not None and _is_qt_valid(card) and card.property("privateMode") != val:
                card.setProperty("privateMode", val)
                card.style().unpolish(card)
                card.style().polish(card)

    def _on_cache_mode_changed(self, mode) -> None:
        if self._shutting_down or not _is_qt_valid(self):
            return
        is_private = (
            mode == self._cache_mode_cls.PRIVATE
            if self._cache_mode_cls is not None and isinstance(mode, self._cache_mode_cls)
            else str(mode).strip().lower().endswith("private")
        )
        if is_private and not self._private_mode_active:
            self._private_mode_active = True
            self._pre_private_log_text = self.log_box.toPlainText()
            self._pre_private_log_count = self._log_count
            self._private_preview_keys.clear()
            self._private_temp_files.clear()
            self._private_job_ids.clear()
        elif not is_private and self._private_mode_active:
            self.clear_private_session_state()
        self._sync_private_mode_cards()

    def clear_private_session_state(self) -> None:
        """Clear Private-session RAM previews, temp sample stages, and logs without touching outputs."""
        self._private_mode_active = False

        if self._private_preview_keys:
            lock = getattr(self._preview_cache, "_lock", None)
            store = getattr(self._preview_cache, "_store", None)
            if lock is not None and isinstance(store, dict):
                with lock:
                    for key in self._private_preview_keys:
                        store.pop(key, None)
            else:
                self._preview_cache.clear()
            if self._selected_path_key and self._selected_path_key in self._staged_probes:
                cur_key = QuickPreviewCache.make_key(self._staged_probes[self._selected_path_key].path)
                if cur_key in self._private_preview_keys:
                    self._reset_quick_preview()
            elif not self._staged_paths:
                self._reset_quick_preview()
            self._private_preview_keys.clear()

        if self._private_temp_files:
            private_keys = {
                os.path.normcase(os.path.abspath(str(p)))
                for p in self._private_temp_files
            }
            for sample_path in list(self._private_temp_files):
                if sample_path in self._temp_sample_files:
                    self._temp_sample_files.remove(sample_path)
            self._private_temp_files.clear()
            for key in private_keys:
                if key in self._staged_rows:
                    self.remove_staged_file(key)

        if self._private_job_ids:
            active_ids = {j.job_id for j in self._queue_manager.jobs() if getattr(j, "status", "") in ("queued", "running", "paused")}
            removable = self._private_job_ids - active_ids
            if removable:
                for row_idx in range(self.queue_table.rowCount() - 1, -1, -1):
                    matched = any(
                        r_idx == row_idx and jid in removable
                        for jid, r_idx in list(self._job_rows.items())
                    )
                    if matched:
                        self.queue_table.removeRow(row_idx)
                for jid in removable:
                    self._job_rows.pop(jid, None)
                    self._job_progress_bars.pop(jid, None)
                    self._jobs_by_id.pop(jid, None)
                # Re-index remaining rows
                reindexed: dict[str, int] = {}
                for row_idx in range(self.queue_table.rowCount()):
                    idx_item = self.queue_table.item(row_idx, 0)
                    if idx_item is not None:
                        idx_item.setText(str(row_idx + 1))
                for jid, job in self._jobs_by_id.items():
                    for row_idx in range(self.queue_table.rowCount()):
                        item = self.queue_table.item(row_idx, 1)
                        if item is not None and item.data(Qt.ItemDataRole.ToolTipRole) == job.src_path.name:
                            reindexed[jid] = row_idx
                            break
                self._job_rows = reindexed
                self._update_bottom_tab_counts()
                self.refresh_viewer_integration()
            self._private_job_ids.clear()

        if self._pre_private_log_text is not None:
            if hasattr(self, "queue_log_panel"):
                self.queue_log_panel.set_log_text(self._pre_private_log_text)
                self._log_count = self.queue_log_panel.log_count()
            else:
                self.log_box.setPlainText(self._pre_private_log_text)
                self._log_count = self._pre_private_log_count
            self._pre_private_log_text = None
            self._pre_private_log_count = 0
            self._update_bottom_tab_counts()

    def _build_graph(self) -> ConversionGraph:
        ffmpeg_exe = get_default_ffmpeg_path()
        return build_default_conversion_graph(ffmpeg_path=ffmpeg_exe or "")

    def eventFilter(self, obj, event) -> bool:
        if obj is getattr(self, "cat_scroll", None) or (
            hasattr(self, "cat_scroll") and obj is self.cat_scroll.viewport()
        ) or obj is getattr(self, "cat_tab_bar", None):
            if event.type() == QEvent.Type.Wheel:
                delta = event.angleDelta().y() or event.angleDelta().x()
                if delta:
                    hbar = self.cat_scroll.horizontalScrollBar()
                    hbar.setValue(hbar.value() - delta)
                    return True

        if obj is getattr(self, "input_card", None) or (
            hasattr(self, "staged_scroll") and obj is self.staged_scroll.viewport()
        ):
            etype = event.type()
            if etype in (QEvent.Type.DragEnter, QEvent.Type.DragMove):
                if _ConverterDropZone._extract_local_files(event.mimeData()):
                    self.drop_zone._set_drag_active(True)
                    event.acceptProposedAction()
                    return True
            elif etype == QEvent.Type.DragLeave:
                self.drop_zone._set_drag_active(False)
            elif etype == QEvent.Type.Drop:
                self.drop_zone._set_drag_active(False)
                files = _ConverterDropZone._extract_local_files(event.mimeData())
                if files:
                    self.stage_files(files)
                    event.acceptProposedAction()
                    return True

        return super().eventFilter(obj, event)

    def _active_theme_and_tokens(self, theme=None):
        app = QApplication.instance()
        raw = (
            theme
            if isinstance(theme, dict)
            else (app.property("ggu_theme") if app is not None else None)
        )
        resolved = normalize_theme(raw) if isinstance(raw, dict) else None
        return resolved, theme_palette_tokens(resolved)

    def _top_row_size_hint(self, *, minimum: bool) -> QSize:
        if minimum:
            in_h = self.input_card.minimumSizeHint().height() if hasattr(self, "input_card") else 220
            return QSize(420, max(210, min(275, in_h)))
        return QSize(960, 290)

    def _init_ui(self) -> None:
        self._main_grid = QGridLayout(self)
        self._main_grid.setContentsMargins(12, 12, 12, 12)
        self._main_grid.setHorizontalSpacing(12)
        self._main_grid.setVerticalSpacing(12)
        self._main_grid.setRowStretch(0, 1)
        self._main_grid.setRowStretch(1, 1)
        self._main_grid.setColumnStretch(0, 1)
        self._main_grid.setColumnStretch(1, 1)

        self._top_row_host = _TopRowHost(
            self._apply_top_row_geometry,
            self._top_row_size_hint,
            self,
        )
        self.input_card = self._build_input_card(self._top_row_host)

        self._target_clip = QWidget(self._top_row_host)
        self._target_clip.setObjectName("ConverterTargetClip")
        self._target_clip.setStyleSheet("QWidget#ConverterTargetClip { background: transparent; }")
        self._target_clip.setMinimumSize(0, 0)
        self.target_card = self._build_target_card(self._target_clip)

        self._main_grid.addWidget(self._top_row_host, 0, 0, 1, 2)

        self.quick_preview_card = self._build_quick_preview_card()
        self.bottom_card = self._build_bottom_card()
        self._main_grid.addWidget(self.quick_preview_card, 1, 0)
        self._main_grid.addWidget(self.bottom_card, 1, 1)

    def _build_input_card(self, parent: QWidget) -> QFrame:
        card = QFrame(parent)
        card.setObjectName("ConverterInputCard")
        card.setAcceptDrops(True)
        card.installEventFilter(self)
        card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)

        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        hdr.setSpacing(6)
        self.input_title_lbl = QLabel(card)
        self.input_title_lbl.setObjectName("sectionTitle")

        self.add_files_btn = QPushButton(card)
        self.add_files_btn.setObjectName("ConverterCompactBtn")
        self.add_files_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.add_files_btn.clicked.connect(self._browse_files)

        self.clear_files_btn = QPushButton(card)
        self.clear_files_btn.setObjectName("ConverterCompactBtn")
        self.clear_files_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clear_files_btn.clicked.connect(self.clear_staged_files)

        hdr.addWidget(self.input_title_lbl, 1)
        hdr.addWidget(self.add_files_btn, 0)
        hdr.addWidget(self.clear_files_btn, 0)
        layout.addLayout(hdr)

        self.drop_zone = _ConverterDropZone(card)
        self.drop_zone.files_dropped.connect(self.stage_files)
        self.drop_zone.clicked.connect(self._browse_files)
        layout.addWidget(self.drop_zone, 1)

        self.staged_scroll = QScrollArea(card)
        self.staged_scroll.setWidgetResizable(True)
        self.staged_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.staged_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.staged_scroll.setMinimumHeight(72)
        self.staged_scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self.staged_scroll.viewport().setAcceptDrops(True)
        self.staged_scroll.viewport().installEventFilter(self)

        self._staged_container = QWidget()
        self._staged_container.setObjectName("ConverterStagedContainer")
        self._staged_container.setStyleSheet(
            "QWidget#ConverterStagedContainer { background: transparent; }"
        )
        self._staged_layout = QVBoxLayout(self._staged_container)
        self._staged_layout.setContentsMargins(0, 0, 2, 0)
        self._staged_layout.setSpacing(5)
        self._staged_layout.addStretch(1)

        self.staged_scroll.setWidget(self._staged_container)
        self.staged_scroll.hide()
        layout.addWidget(self.staged_scroll, 1)

        return card

    def _build_target_card(self, parent: QWidget) -> QFrame:
        card = QFrame(parent)
        card.setObjectName("ConverterTargetCard")
        card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(5)

        # Header: Convert To + reachable format count badge + live search
        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        hdr.setSpacing(6)
        self.target_title_lbl = QLabel(card)
        self.target_title_lbl.setObjectName("sectionTitle")

        self.reachable_count_lbl = QLabel(card)
        self.reachable_count_lbl.setObjectName("ConverterPreviewChip")
        self.reachable_count_lbl.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

        self.format_search = QLineEdit(card)
        self.format_search.setObjectName("ConverterFormatSearch")
        self.format_search.setClearButtonEnabled(True)
        self.format_search.setMinimumWidth(130)
        self.format_search.setMaximumWidth(230)
        self.format_search.textChanged.connect(lambda _txt: self._refresh_target_grid())

        hdr.addWidget(self.target_title_lbl, 0)
        hdr.addWidget(self.reachable_count_lbl, 0)
        hdr.addStretch(1)
        hdr.addWidget(self.format_search, 0)
        layout.addLayout(hdr)

        # Single-row horizontally scrollable 14-category pill strip
        self.cat_scroll = QScrollArea(card)
        self.cat_scroll.setObjectName("ConverterCatScroll")
        self.cat_scroll.setWidgetResizable(True)
        self.cat_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.cat_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.cat_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.cat_scroll.setFixedHeight(30)
        self.cat_scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self.cat_scroll.viewport().installEventFilter(self)

        self.cat_tab_bar = QFrame(self.cat_scroll)
        self.cat_tab_bar.setObjectName("ConverterCatTabBar")
        self.cat_tab_bar.installEventFilter(self)
        cat_row = QHBoxLayout(self.cat_tab_bar)
        cat_row.setContentsMargins(2, 2, 2, 2)
        cat_row.setSpacing(4)
        for cat_key, _loc_key, fallback, _mapped in _CATEGORY_TABS:
            btn = QPushButton(fallback, self.cat_tab_bar)
            btn.setObjectName("ConverterCatPill")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            btn.clicked.connect(lambda _checked=False, ck=cat_key: self._on_category_clicked(ck))
            self._cat_buttons[cat_key] = btn
            cat_row.addWidget(btn)
        cat_row.addStretch(1)
        self.cat_scroll.setWidget(self.cat_tab_bar)
        layout.addWidget(self.cat_scroll, 0)

        # Scrollable Format Grid exposing ALL reachable 1-hop & multi-hop targets
        self.format_scroll = QScrollArea(card)
        self.format_scroll.setObjectName("ConverterFormatScroll")
        self.format_scroll.setWidgetResizable(True)
        self.format_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.format_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.format_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.format_scroll.setMinimumHeight(64)
        self.format_scroll.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.format_scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self.format_scroll.viewport().setStyleSheet("background: transparent;")

        self.format_grid_host = QWidget(self.format_scroll)
        self.format_grid_host.setObjectName("ConverterFormatGridHost")
        self.format_grid_host.setMinimumWidth(0)
        self.format_grid_host.setStyleSheet(
            "QWidget#ConverterFormatGridHost { background: transparent; }"
        )
        self.format_grid_layout = QGridLayout(self.format_grid_host)
        self.format_grid_layout.setContentsMargins(0, 0, 2, 0)
        self.format_grid_layout.setSpacing(4)
        self.format_grid_layout.setAlignment(Qt.AlignmentFlag.AlignTop)

        self.empty_formats_lbl = QLabel(self.format_grid_host)
        self.empty_formats_lbl.setObjectName("muted")
        self.empty_formats_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_formats_lbl.setWordWrap(True)
        self.empty_formats_lbl.hide()

        self.format_scroll.setWidget(self.format_grid_host)
        layout.addWidget(self.format_scroll, 1)

        # Route preview line (e.g. "Route: Direct · ffmpeg" or "Route: 2 steps: MD → HTML → PDF")
        self.route_preview_lbl = QLabel(card)
        self.route_preview_lbl.setObjectName("muted")
        self.route_preview_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.route_preview_lbl.setStyleSheet("background: transparent;")
        layout.addWidget(self.route_preview_lbl, 0)

        # Route Banner
        self.route_banner = BubbleProgressBanner(card)
        self.route_banner.setMinimumHeight(36)
        self.route_banner.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        layout.addWidget(self.route_banner, 0)

        # Optional Layer B dependency 1-click install banner (pandoc / typst)
        self.optional_dep_banner = QFrame(card)
        self.optional_dep_banner.setObjectName("ConverterOptionalDepBanner")
        opt_dep_lay = QHBoxLayout(self.optional_dep_banner)
        opt_dep_lay.setContentsMargins(10, 6, 10, 6)
        opt_dep_lay.setSpacing(8)
        self.optional_dep_label = QLabel(self.optional_dep_banner)
        self.optional_dep_label.setWordWrap(True)
        self.optional_dep_label.setStyleSheet("background: transparent;")
        opt_dep_lay.addWidget(self.optional_dep_label, 1)
        self.optional_dep_install_btn = QPushButton(self.optional_dep_banner)
        self.optional_dep_install_btn.setObjectName("ConverterOptionalDepInstallBtn")
        self.optional_dep_install_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.optional_dep_install_btn.clicked.connect(self._on_install_optional_dep_clicked)
        opt_dep_lay.addWidget(self.optional_dep_install_btn, 0)
        self.optional_dep_banner.hide()
        layout.addWidget(self.optional_dep_banner, 0)

        # 3-Column Inline Options Strip (Engine | Save | Device)
        opts_row = QHBoxLayout()
        opts_row.setContentsMargins(0, 0, 0, 0)
        opts_row.setSpacing(8)

        self.engine_combo = QComboBox(card)
        self.engine_combo.setObjectName("ConverterEngineCombo")
        self.engine_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.engine_combo.setMinimumContentsLength(8)
        for key, _loc_key, fallback in _ENGINE_MODES:
            self.engine_combo.addItem(fallback, key)
        self.engine_combo.currentIndexChanged.connect(self._on_engine_changed)

        self.dest_combo = QComboBox(card)
        self.dest_combo.setObjectName("ConverterDestCombo")
        self.dest_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.dest_combo.setMinimumContentsLength(8)
        for key, _loc_key, fallback in _DEST_MODES:
            self.dest_combo.addItem(fallback, key)
        self.dest_combo.currentIndexChanged.connect(self._on_dest_changed)

        self.device_combo = QComboBox(card)
        self.device_combo.setObjectName("ConverterDeviceCombo")
        self.device_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.device_combo.setMinimumContentsLength(10)
        self.device_combo.currentIndexChanged.connect(self._on_device_combo_changed)

        opts_row.addWidget(self.engine_combo, 10)
        opts_row.addWidget(self.dest_combo, 11)
        opts_row.addWidget(self.device_combo, 13)
        layout.addLayout(opts_row)

        # Action Footer
        footer = QHBoxLayout()
        footer.setContentsMargins(0, 2, 0, 0)
        footer.setSpacing(8)

        self.convert_btn = QPushButton(card)
        self.convert_btn.setObjectName("primary")
        self.convert_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.convert_btn.clicked.connect(self.start_conversion)

        self.pause_btn = QPushButton(card)
        self.pause_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pause_btn.setEnabled(False)
        self.pause_btn.clicked.connect(self._toggle_pause_resume)

        self.cancel_btn = QPushButton(card)
        self.cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._cancel_queue)

        footer.addWidget(self.convert_btn, 1)
        footer.addWidget(self.pause_btn, 0)
        footer.addWidget(self.cancel_btn, 0)
        layout.addLayout(footer)

        self._sync_category_pills()
        self._sync_format_tile_selection()
        return card

    def _build_quick_preview_card(self) -> QFrame:
        card = QFrame(self)
        card.setObjectName("QuickPreviewCard")
        card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)

        self.qp_header = QFrame(card)
        self.qp_header.setObjectName("QuickPreviewHeader")
        hdr = QHBoxLayout(self.qp_header)
        hdr.setContentsMargins(0, 0, 0, 6)
        hdr.setSpacing(8)

        self.qp_title_lbl = QLabel(self.qp_header)
        self.qp_title_lbl.setObjectName("sectionTitle")

        self.qp_filename_lbl = QLabel(self.qp_header)
        self.qp_filename_lbl.setStyleSheet("background: transparent; font-weight: 600;")
        self.qp_filename_lbl.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )

        self.qp_latency_badge = QLabel(self.qp_header)
        self.qp_latency_badge.setObjectName("QuickPreviewLatencyBadge")
        self.qp_latency_badge.setProperty("state", "idle")
        self.qp_latency_badge.hide()

        self.qp_details_lbl = QLabel(self.qp_header)
        self.qp_details_lbl.setObjectName("muted")
        self.qp_details_lbl.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )

        hdr.addWidget(self.qp_title_lbl, 0)
        hdr.addWidget(self.qp_filename_lbl, 1)
        hdr.addWidget(self.qp_latency_badge, 0)
        hdr.addWidget(self.qp_details_lbl, 0)
        layout.addWidget(self.qp_header, 0)

        self.qp_visual = _QuickPreviewVisual(card)
        layout.addWidget(self.qp_visual, 1)
        return card

    def _build_bottom_card(self) -> QFrame:
        card = QFrame(self)
        card.setObjectName("ConverterBottomCard")
        card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(6)

        queue_page = QWidget(card)
        qp_layout = QVBoxLayout(queue_page)
        qp_layout.setContentsMargins(0, 0, 0, 0)
        qp_layout.setSpacing(0)

        self.queue_table = QTableWidget(0, 6, queue_page)
        self.queue_table.setObjectName("ConverterQueueTable")
        self.queue_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.queue_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.queue_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.queue_table.setAlternatingRowColors(False)
        self.queue_table.verticalHeader().setVisible(False)
        self.queue_table.setMinimumHeight(110)

        header = self.queue_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self.queue_table.setColumnWidth(0, 36)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Fixed)
        self.queue_table.setColumnWidth(4, 110)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.Fixed)
        self.queue_table.setColumnWidth(5, 96)
        header.sectionResized.connect(self._on_queue_section_resized)
        self.queue_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.queue_table.customContextMenuRequested.connect(self._show_queue_context_menu)
        self.queue_table.itemSelectionChanged.connect(self.refresh_viewer_integration)

        qp_layout.addWidget(self.queue_table, 1)

        self.queue_log_panel = QueueAndLogPanel(
            card,
            queue_widget=queue_page,
            queue_label=t("converter.tab_queue_base", "Conversion Queue"),
            log_label=t("converter.tab_log_base", "Engine Log"),
            log_object_name="ConverterLogBox",
        )

        self.open_in_viewer_btn = QPushButton(self.queue_log_panel.queue_toolbar_page)
        self.open_in_viewer_btn.setObjectName("ConverterOpenInViewerBtn")
        self.open_in_viewer_btn.setAutoDefault(False)
        self.open_in_viewer_btn.setDefault(False)
        self.open_in_viewer_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_in_viewer_btn.setEnabled(False)
        self.open_in_viewer_btn.hide()
        self.open_in_viewer_btn.clicked.connect(self._open_selected_job_in_viewer)

        self.open_output_btn = QPushButton(self.queue_log_panel.queue_toolbar_page)
        self.open_output_btn.setObjectName("ConverterCompactBtn")
        self.open_output_btn.setAutoDefault(False)
        self.open_output_btn.setDefault(False)
        self.open_output_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_output_btn.clicked.connect(self._open_output_folder)

        self.clear_queue_btn = QPushButton(self.queue_log_panel.queue_toolbar_page)
        self.clear_queue_btn.setObjectName("ConverterCompactBtn")
        self.clear_queue_btn.setAutoDefault(False)
        self.clear_queue_btn.setDefault(False)
        self.clear_queue_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clear_queue_btn.clicked.connect(self.clear_queue)

        self.queue_log_panel.add_queue_toolbar_widget(self.open_in_viewer_btn)
        self.queue_log_panel.add_queue_toolbar_widget(self.open_output_btn)
        self.queue_log_panel.add_queue_toolbar_widget(self.clear_queue_btn)
        self.queue_log_panel.log_cleared.connect(self._on_panel_log_cleared)

        # Compatibility aliases
        self.bottom_tab_bar = self.queue_log_panel.tab_bar_frame
        self.queue_tab_btn = self.queue_log_panel.queue_tab_btn
        self.log_tab_btn = self.queue_log_panel.log_tab_btn
        self.bottom_stack = self.queue_log_panel.content_stack
        self.log_box = self.queue_log_panel.log_box
        self.log_buffer = self.queue_log_panel.log_buffer

        layout.addWidget(self.queue_log_panel, 1)
        return card

    # --- Progressive Slide-Reveal Geometry & Animation ---

    def _get_reveal_progress(self) -> float:
        return float(self._reveal_progress)

    def _set_reveal_progress(self, value: float) -> None:
        if self._shutting_down or not _is_qt_valid(self):
            return
        self._reveal_progress = max(0.0, min(1.0, float(value)))
        if self._target_opacity_effect is not None and _is_qt_valid(self._target_opacity_effect):
            self._target_opacity_effect.setOpacity(self._reveal_progress)
        self._apply_top_row_geometry()

    revealProgress = Property(float, _get_reveal_progress, _set_reveal_progress)

    def is_convert_panel_revealed(self) -> bool:
        """Return True when staged files exist and Convert To panel is revealed."""
        return bool(self._target_revealed)

    def reveal_progress(self) -> float:
        """Return current slide-reveal progress in [0.0, 1.0]."""
        return float(self._reveal_progress)

    def reveal_animation_duration_ms(self) -> int:
        """Return slide-reveal QPropertyAnimation duration in milliseconds."""
        return int(self._reveal_anim.duration())

    def _set_convert_panel_revealed(self, revealed: bool, *, animate: bool = True) -> None:
        want = bool(revealed)
        if want == self._target_revealed and (
            (want and abs(self._reveal_progress - 1.0) < 1e-3)
            or (not want and abs(self._reveal_progress) < 1e-3)
        ):
            return
        self._target_revealed = want
        target_val = 1.0 if want else 0.0
        if not animate:
            self._reveal_group.stop()
            self._reveal_progress = target_val
            self._clear_target_opacity_effect()
            self._apply_top_row_geometry()
            return

        self._reveal_group.stop()
        self._reveal_anim.setStartValue(float(self._reveal_progress))
        self._reveal_anim.setEndValue(target_val)
        self._ensure_target_opacity_effect()
        self._reveal_group.start()

    def _ensure_target_opacity_effect(self) -> None:
        if not _is_qt_valid(self.target_card):
            return
        if self._target_opacity_effect is None or not _is_qt_valid(self._target_opacity_effect):
            self._target_opacity_effect = QGraphicsOpacityEffect(self.target_card)
            self.target_card.setGraphicsEffect(self._target_opacity_effect)
        self._target_opacity_effect.setOpacity(max(0.0, min(1.0, self._reveal_progress)))

    def _clear_target_opacity_effect(self) -> None:
        if _is_qt_valid(self.target_card) and self.target_card.graphicsEffect() is not None:
            self.target_card.setGraphicsEffect(None)
        self._target_opacity_effect = None

    def _on_reveal_anim_value(self, value) -> None:
        if self._shutting_down or not _is_qt_valid(self):
            return
        self._reveal_progress = max(0.0, min(1.0, float(value)))
        if self._target_opacity_effect is not None and _is_qt_valid(self._target_opacity_effect):
            self._target_opacity_effect.setOpacity(self._reveal_progress)
        self._apply_top_row_geometry()

    def _on_reveal_anim_finished(self) -> None:
        if self._shutting_down or not _is_qt_valid(self):
            return
        self._reveal_progress = 1.0 if self._target_revealed else 0.0
        self._clear_target_opacity_effect()
        self._apply_top_row_geometry()

    def _compute_revealed_column_widths(self, host_w: int, gap: int) -> tuple[int, int]:
        cell_left = self._main_grid.cellRect(1, 0).width() if hasattr(self, "_main_grid") else 0
        cell_right = self._main_grid.cellRect(1, 1).width() if hasattr(self, "_main_grid") else 0
        if cell_left > 0 and cell_right > 0 and (cell_left + cell_right + gap) <= host_w + 2:
            return cell_left, host_w - gap - cell_left
        avail = max(0, host_w - gap)
        left_w = avail // 2
        return left_w, max(0, avail - left_w)

    def _apply_top_row_geometry(self) -> None:
        if not hasattr(self, "_top_row_host") or not _is_qt_valid(self._top_row_host):
            return
        host_w = max(0, self._top_row_host.width())
        host_h = max(0, self._top_row_host.height())
        if host_w <= 0 or host_h <= 0:
            if self._reveal_progress <= 0.001:
                self.target_card.setMaximumWidth(0)
                self.target_card.hide()
                self._target_clip.hide()
            return

        gap = self._main_grid.horizontalSpacing()
        if gap < 0:
            gap = 12

        p = max(0.0, min(1.0, self._reveal_progress))
        revealed_left_w, revealed_target_w = self._compute_revealed_column_widths(host_w, gap)
        if p <= 0.001:
            self.input_card.setGeometry(0, 0, host_w, host_h)
            self._target_clip.setGeometry(host_w, 0, 0, host_h)
            self._target_clip.hide()
            self.target_card.setMaximumWidth(0)
            self.target_card.setGeometry(0, 0, 0, host_h)
            self.target_card.hide()
            return

        self.target_card.setMaximumWidth(16777215)
        if not self._target_clip.isVisible():
            self._target_clip.show()
        if not self.target_card.isVisible():
            self.target_card.show()

        gap_eff = round(gap * min(1.0, p * 2.0)) if p < 0.999 else gap
        if p >= 0.999:
            input_w = revealed_left_w
            target_w = revealed_target_w
        else:
            target_w = max(1, round(revealed_target_w * p))
            input_w = max(0, host_w - gap_eff - target_w)

        self.input_card.setGeometry(0, 0, input_w, host_h)
        self._target_clip.setGeometry(input_w + gap_eff, 0, target_w, host_h)
        full_w = max(target_w, revealed_target_w)
        self.target_card.setGeometry(0, 0, full_w, host_h)
        self._update_tile_columns_for_width(full_w)

    def _update_tile_columns_for_width(self, card_w: int) -> None:
        inner_w = max(220, card_w - 38)
        max_tile_w = 68
        for _ext, _cat, _name, _eng, tile in self._format_tiles.values():
            if tile.isVisible():
                max_tile_w = max(max_tile_w, tile.minimumSizeHint().width())
        spacing = self.format_grid_layout.horizontalSpacing()
        if spacing < 0:
            spacing = 4
        new_cols = max(4, min(9, (inner_w + spacing) // max(66, max_tile_w + spacing)))
        if new_cols != self._tile_columns:
            self._tile_columns = new_cols
            self._refresh_target_grid()

    # --- Async GPU/CPU Device Detection & Combo Wiring ---

    def _start_device_probe(self) -> None:
        self._device_cancel_event.set()
        self._device_cancel_event = threading.Event()
        self._device_probe_gen += 1
        probe_gen = self._device_probe_gen
        runnable = DeviceDetectRunnable(
            ffmpeg_path=get_default_ffmpeg_path() or "",
            force_refresh=False,
            cancel_event=self._device_cancel_event,
            parent=self,
        )
        runnable.signals.ready.connect(
            lambda devices, g=probe_gen: self._on_devices_detected(devices, _probe_gen=g)
        )
        runnable.signals.failed.connect(
            lambda err, g=probe_gen: self._on_device_detect_failed(err, _probe_gen=g)
        )
        self._device_pool.start(runnable)

    def _on_devices_detected(self, devices: object, *, _probe_gen: int | None = None) -> None:
        if self._shutting_down or not _is_qt_valid(self):
            return
        if _probe_gen is not None:
            if _probe_gen != self._device_probe_gen:
                return
        else:
            # Direct caller override: invalidate and cancel any in-flight probe.
            self._device_probe_gen += 1
            self._device_cancel_event.set()
        self._detected_devices = tuple(devices) if isinstance(devices, (list, tuple)) else ()
        self._devices_probed = True
        self._populate_device_combo()
        self._update_route_and_actions()

    def _on_device_detect_failed(self, err: str, *, _probe_gen: int | None = None) -> None:
        if self._shutting_down or not _is_qt_valid(self):
            return
        if _probe_gen is not None and _probe_gen != self._device_probe_gen:
            return
        logger.debug("Async compute device probe failed: %s", err)
        self._devices_probed = True
        self._populate_device_combo()
        self._update_route_and_actions()

    def _format_auto_device_label(self) -> str:
        cpu_label = t("converter.device_cpu", "CPU · Software")
        if self._detected_devices:
            resolved = resolve_compute_device("auto", self._detected_devices)
            if resolved.backend != "cpu":
                tag = (
                    f"GPU {resolved.gpu_index} · {resolved.short_tag}"
                    if resolved.gpu_index is not None
                    else resolved.short_tag
                )
            else:
                tag = cpu_label
        else:
            tag = cpu_label
        return t("converter.device_auto_fmt", "{short_tag} (Auto)", short_tag=tag)

    def _populate_device_combo(self) -> None:
        if not hasattr(self, "device_combo") or not _is_qt_valid(self.device_combo):
            return
        target_id = self._selected_device_id or "auto"
        cpu_label = t("converter.device_cpu", "CPU · Software")
        with self._block_signals(self.device_combo):
            self.device_combo.clear()
            self.device_combo.addItem(self._format_auto_device_label(), "auto")
            seen_ids = {"auto"}
            for dev in self._detected_devices:
                if not dev.device_id or dev.device_id in seen_ids:
                    continue
                seen_ids.add(dev.device_id)
                label = cpu_label if dev.backend == "cpu" else dev.display_label
                self.device_combo.addItem(label, dev.device_id)
            if "cpu" not in seen_ids:
                self.device_combo.addItem(cpu_label, "cpu")

            idx = self.device_combo.findData(target_id)
            if idx >= 0:
                self.device_combo.setCurrentIndex(idx)
            elif self._devices_probed:
                self._selected_device_id = "auto"
                self.device_combo.setCurrentIndex(0)
            else:
                self.device_combo.setCurrentIndex(0)
            self.device_combo.setToolTip(self.device_combo.currentText())

    @staticmethod
    def _block_signals(widget):
        class _Guard:
            def __enter__(self_g):
                self_g._prev = widget.blockSignals(True)

            def __exit__(self_g, *_exc):
                widget.blockSignals(self_g._prev)

        return _Guard()

    def selected_device_id(self) -> str:
        """Return the currently selected compute device ID ('auto', 'cpu', 'nvenc:0', etc.)."""
        return str(self._selected_device_id or "auto").strip() or "auto"

    def set_selected_device_id(self, device_id: str | None) -> None:
        """Set active compute device ID without emitting device_changed."""
        norm = str(device_id or "auto").strip() or "auto"
        self._selected_device_id = norm
        if hasattr(self, "device_combo") and _is_qt_valid(self.device_combo):
            idx = self.device_combo.findData(norm)
            with self._block_signals(self.device_combo):
                if idx >= 0:
                    self.device_combo.setCurrentIndex(idx)
                elif self._devices_probed:
                    self._selected_device_id = "auto"
                    self.device_combo.setCurrentIndex(0)
            self.device_combo.setToolTip(self.device_combo.currentText())
        self._update_route_and_actions()

    def _on_device_combo_changed(self, _index: int) -> None:
        data = str(self.device_combo.currentData() or "auto").strip() or "auto"
        self._selected_device_id = data
        self.device_combo.setToolTip(self.device_combo.currentText())
        self._update_route_and_actions()
        self.device_changed.emit(data)

    def _active_device_banner_tag(self) -> str:
        cpu_label = t("converter.device_cpu", "CPU · Software")
        dev_id = self.selected_device_id()
        if not self._detected_devices:
            return cpu_label if dev_id.lower() == "cpu" else ""
        resolved = resolve_compute_device(dev_id, self._detected_devices)
        if resolved.backend == "cpu":
            return cpu_label
        if resolved.gpu_index is not None:
            return f"GPU {resolved.gpu_index} · {resolved.short_tag}"
        return resolved.short_tag

    # --- Bottom Tabs, Categories, Format Grid ---

    def _switch_bottom_tab(self, index: int) -> None:
        idx = 1 if int(index) == 1 else 0
        if hasattr(self, "queue_log_panel"):
            self.queue_log_panel.set_current_tab(idx)

    def _on_panel_log_cleared(self) -> None:
        self._log_count = 0

    def _on_category_clicked(self, category: str) -> None:
        self._active_category = category
        self._sync_category_pills()
        btn = self._cat_buttons.get(category)
        if btn is not None and hasattr(self, "cat_scroll"):
            self.cat_scroll.ensureWidgetVisible(btn)
        self._refresh_target_grid()

    def _sync_category_pills(self) -> None:
        for cat_key, btn in self._cat_buttons.items():
            active = cat_key == self._active_category
            btn.setChecked(active)
            btn.setProperty("active", "true" if active else "false")
            btn.style().unpolish(btn)
            btn.style().polish(btn)

    def _on_format_selected(self, ext: str) -> None:
        self._selected_target_ext = _canon_ui_ext(ext, self._converter.registry) or "MP4"
        self._user_picked_target = True
        self._sync_format_tile_selection()
        self._update_route_and_actions()

    def _sync_format_tile_selection(self) -> None:
        for ext, (_e, _c, _n, _eng, tile) in self._format_tiles.items():
            selected = ext == self._selected_target_ext
            tile.setChecked(selected)
            tile.setProperty("selected", "true" if selected else "false")
            tile.style().unpolish(tile)
            tile.style().polish(tile)

    def _get_or_create_format_tile(self, ext: str, cat: str, name: str, engine: str) -> QToolButton:
        existing = self._format_tiles.get(ext)
        if existing is not None:
            return existing[4]
        tile = QToolButton(self.format_grid_host)
        tile.setObjectName("ConverterFormatTile")
        tile.setText(f".{ext}")
        tile.setCheckable(True)
        tile.setCursor(Qt.CursorShape.PointingHandCursor)
        tile.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        tile.setToolTip(f".{ext} — {name} ({cat})")
        tile.clicked.connect(lambda _checked=False, target_ext=ext: self._on_format_selected(target_ext))
        selected = ext == self._selected_target_ext
        tile.setChecked(selected)
        tile.setProperty("selected", "true" if selected else "false")
        self._format_tiles[ext] = (ext, cat, name, engine, tile)
        return tile

    def _allowed_categories_for_active_tab(self) -> tuple[str, ...]:
        for cat_key, _loc_key, _fallback, mapped in _CATEGORY_TABS:
            if cat_key == self._active_category:
                return mapped
        return ("All",)

    def _active_source_ext(self) -> str:
        probe = self._staged_probes.get(self._selected_path_key)
        if probe is None and self._staged_paths:
            first_key = os.path.normcase(os.path.abspath(str(self._staged_paths[0])))
            probe = self._staged_probes.get(first_key)
        return _canon_ui_ext(probe.ext, self._converter.registry) if probe is not None else ""

    def _ensure_valid_target_selection(self) -> None:
        """Auto-pick the top reachable non-self target when current selection is unreachable."""
        if not self._staged_paths:
            return
        src_ext = self._active_source_ext()
        if not src_ext:
            return
        prefer_engine = self._current_prefer_engine()
        current_dst = _canon_ui_ext(self._selected_target_ext, self._converter.registry)
        route = self._graph.find_route(src_ext, current_dst, prefer_engine=prefer_engine) if current_dst else None
        if route is not None and (self._user_picked_target or current_dst != src_ext):
            return
        # If another staged file in a mixed batch can reach current_dst and user picked it, preserve it
        if self._user_picked_target and current_dst:
            for p in self._staged_paths:
                k = os.path.normcase(os.path.abspath(str(p)))
                pr = self._staged_probes.get(k)
                if pr and self._graph.find_route(pr.ext, current_dst, prefer_engine=prefer_engine) is not None:
                    return
        opts = self._converter.search_targets(src_ext, prefer_engine=prefer_engine, include_wrappers=True)
        non_self = [o for o in opts if o.ext.upper() != src_ext]
        non_wrap = [o for o in non_self if not o.is_wrapper]
        chosen = non_wrap[0] if non_wrap else (non_self[0] if non_self else (opts[0] if opts else None))
        if chosen is not None:
            self._selected_target_ext = _canon_ui_ext(chosen.ext, self._converter.registry) or chosen.ext.upper()

    def _refresh_target_grid(self) -> None:
        query = self.format_search.text().strip().lower().lstrip(".")
        allowed_cats = self._allowed_categories_for_active_tab()
        prefer_engine = self._current_prefer_engine()
        tokens = query.split() if query else []

        while self.format_grid_layout.count():
            item = self.format_grid_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setVisible(False)
        if hasattr(self, "empty_formats_lbl"):
            self.empty_formats_lbl.hide()

        cols = max(4, min(9, self._tile_columns))

        if self._staged_paths:
            active_src_ext = self._active_source_ext()
            total_files = len(self._staged_paths)
            distinct_exts: list[str] = []
            routable_counts: dict[str, int] = {}
            routes_by_src: dict[str, dict[str, ConversionRoute]] = {}

            for p in self._staged_paths:
                key = os.path.normcase(os.path.abspath(str(p)))
                pr = self._staged_probes.get(key)
                s_ext = _canon_ui_ext(pr.ext if pr is not None else p.suffix, self._converter.registry)
                if not s_ext:
                    continue
                if s_ext not in routes_by_src:
                    distinct_exts.append(s_ext)
                    routes_by_src[s_ext] = self._converter.reachable_routes(
                        s_ext, prefer_engine=prefer_engine, include_wrappers=True
                    )
                for dst_c in routes_by_src[s_ext]:
                    dst_u = _canon_ui_ext(dst_c, self._converter.registry)
                    routable_counts[dst_u] = routable_counts.get(dst_u, 0) + 1

            combined_opts: list[TargetOption] = []
            seen_opts: set[str] = set()
            ordered_srcs = (
                [active_src_ext] + [e for e in distinct_exts if e != active_src_ext]
                if active_src_ext
                else distinct_exts
            )
            for s_ext in ordered_srcs:
                for opt in self._converter.search_targets(
                    s_ext, query="", category=None, prefer_engine=prefer_engine, include_wrappers=True
                ):
                    ext_u = _canon_ui_ext(opt.ext, self._converter.registry)
                    if ext_u and ext_u not in seen_opts:
                        seen_opts.add(ext_u)
                        combined_opts.append(opt)

            cat_counts: dict[str, int] = {}
            for opt in combined_opts:
                norm_c = _normalize_category_name(opt.category)
                cat_counts[norm_c] = cat_counts.get(norm_c, 0) + 1
            for cat_key, loc_key, fallback, _mapped in _CATEGORY_TABS:
                btn = self._cat_buttons.get(cat_key)
                if btn is not None:
                    cnt = len(combined_opts) if cat_key == "All" else cat_counts.get(cat_key, 0)
                    btn.setToolTip(f"{t(loc_key, fallback)} ({cnt})")

            matched_opts: list[TargetOption] = []
            for opt in combined_opts:
                norm_cat = _normalize_category_name(opt.category)
                if "All" not in allowed_cats and norm_cat not in allowed_cats:
                    continue
                if tokens:
                    aliases = " ".join(opt.fmt.aliases) if opt.fmt is not None else ""
                    hay = (
                        f"{opt.ext.lower()} {opt.name.lower()} {norm_cat.lower()} "
                        f"{aliases.lower()} {opt.label.lower()}"
                    )
                    if not all(tok in hay for tok in tokens):
                        continue
                matched_opts.append(opt)

            total_cnt = len(combined_opts)
            shown_cnt = len(matched_opts)
            if hasattr(self, "reachable_count_lbl"):
                if shown_cnt == total_cnt:
                    self.reachable_count_lbl.setText(
                        t("converter.formats_count", "{count} formats", count=total_cnt)
                    )
                else:
                    self.reachable_count_lbl.setText(
                        t(
                            "converter.formats_filtered",
                            "{shown} / {total}",
                            shown=shown_cnt,
                            total=total_cnt,
                        )
                    )

            if not matched_opts and hasattr(self, "empty_formats_lbl"):
                self.empty_formats_lbl.setText(
                    t("converter.no_matching_formats", "No reachable formats match your filter.")
                )
                self.empty_formats_lbl.setVisible(True)
                self.format_grid_layout.addWidget(self.empty_formats_lbl, 0, 0, 1, cols)
            else:
                for idx, opt in enumerate(matched_opts):
                    ext_u = _canon_ui_ext(opt.ext, self._converter.registry)
                    norm_cat = _normalize_category_name(opt.category)
                    eng_label = " + ".join(opt.engines) if opt.engines else "Native"
                    tile = self._get_or_create_format_tile(ext_u, norm_cat, opt.name, eng_label)
                    tile.setText(f".{ext_u} ·{opt.steps}" if opt.steps >= 2 else f".{ext_u}")
                    tip = f".{ext_u} — {opt.name} ({norm_cat})\n{opt.label}"
                    if total_files > 1:
                        rc = routable_counts.get(ext_u, 0)
                        tip += f"\n{rc}/{total_files} staged files ready"
                    tile.setToolTip(tip)
                    tile.setProperty(
                        "routeKind",
                        "wrapper" if opt.is_wrapper else ("multihop" if opt.steps >= 2 else "direct"),
                    )
                    tile.setEnabled(True)
                    tile.setVisible(True)
                    self.format_grid_layout.addWidget(tile, idx // cols, idx % cols)

            self._sync_format_tile_selection()
            return

        # 0 files staged: browse all registered formats (capped before reveal for instant startup)
        matched_entries: list[tuple[str, str, str, str]] = []
        cap = 40 if (not self._target_revealed and not query and "All" in allowed_cats) else len(self._search_index)
        for ext, cat, name, engine, is_pop, haystack in self._search_index:
            if "All" not in allowed_cats and cat not in allowed_cats:
                continue
            if not self._target_revealed and not query and "All" in allowed_cats and not is_pop:
                continue
            if tokens and not all(tok in haystack for tok in tokens):
                continue
            matched_entries.append((ext, cat, name, engine))
            if len(matched_entries) >= cap:
                break

        if hasattr(self, "reachable_count_lbl"):
            total_reg = len(self._canonical_formats)
            self.reachable_count_lbl.setText(
                t("converter.formats_count", "{count} formats", count=total_reg)
            )
        for cat_key, loc_key, fallback, _mapped in _CATEGORY_TABS:
            btn = self._cat_buttons.get(cat_key)
            if btn is not None:
                btn.setToolTip(t(loc_key, fallback))

        for idx, (ext, cat, name, engine) in enumerate(matched_entries):
            tile = self._get_or_create_format_tile(ext, cat, name, engine)
            tile.setText(f".{ext}")
            tile.setToolTip(f".{ext} — {name} ({cat})")
            tile.setEnabled(True)
            tile.setVisible(True)
            self.format_grid_layout.addWidget(tile, idx // cols, idx % cols)
        self._sync_format_tile_selection()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._apply_top_row_geometry()
        self._refresh_qp_filename_elide()
        self._refresh_route_preview_elide()
        self._re_elide_queue_filenames()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._apply_top_row_geometry()

    # --- File Staging, Sample Generation & Quick Preview ---

    def _browse_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(
            self,
            t("converter.browse_btn", "Browse Files..."),
            "",
            "All Files (*.*)",
        )
        if files:
            self.stage_files([Path(f) for f in files])

    def stage_sample_file(self) -> Path | None:
        """Generate and stage a tiny temporary sample file inside the active temp directory."""
        sample_dir = self.get_preview_temp_dir() / "ggu_vdod_samples"
        sample_dir.mkdir(parents=True, exist_ok=True)
        existing_keys = {
            os.path.normcase(os.path.abspath(str(p))) for p in self._staged_paths
        }

        png_path = sample_dir / "sample_image.png"
        wav_path = sample_dir / "sample_audio.wav"
        json_path = sample_dir / "sample_data.json"

        chosen: Path | None = None
        if os.path.normcase(os.path.abspath(str(png_path))) not in existing_keys:
            _, tokens = self._active_theme_and_tokens()
            img = QImage(160, 90, QImage.Format.Format_ARGB32)
            img.fill(QColor(tokens["media_background"]))
            painter = QPainter(img)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(tokens["accent"]))
            painter.drawRoundedRect(24, 18, 112, 54, 10, 10)
            painter.setBrush(QColor(tokens["panel_background"]))
            painter.drawEllipse(64, 29, 32, 32)
            painter.end()
            if img.save(str(png_path), "PNG"):
                chosen = png_path
        elif os.path.normcase(os.path.abspath(str(wav_path))) not in existing_keys:
            sample_rate = 8000
            n_frames = int(sample_rate * 0.25)
            frames = b"".join(
                struct.pack("<h", int(12000 * math.sin(2.0 * math.pi * 440.0 * i / sample_rate)))
                for i in range(n_frames)
            )
            with wave.open(str(wav_path), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sample_rate)
                wf.writeframes(frames)
            chosen = wav_path
        else:
            json_path.write_text(
                '[\n  {"id": 1, "name": "Sample", "status": "ready"}\n]\n',
                encoding="utf-8",
            )
            chosen = json_path

        if chosen is not None and chosen.is_file():
            if chosen not in self._temp_sample_files:
                self._temp_sample_files.append(chosen)
            if self._is_private_mode() and chosen not in self._private_temp_files:
                self._private_temp_files.append(chosen)
            self.stage_files([chosen])
            return chosen
        return None

    def stage_files(self, paths: list[Path | str]) -> None:
        """Stage one or more local files, probe metadata, reveal Convert To, and preview latest."""
        existing = {os.path.normcase(os.path.abspath(str(p))) for p in self._staged_paths}
        added_keys: list[str] = []
        for raw in paths:
            p = Path(raw)
            if not p.is_file():
                continue
            key = os.path.normcase(os.path.abspath(str(p)))
            if key in existing:
                continue
            existing.add(key)
            probe = probe_file(
                p,
                run_ffprobe=False,
                custom_ffmpeg_path=get_default_ffmpeg_path() or "",
            )
            probe = _resolve_probe_fallback(p, probe, self._converter)
            self._staged_paths.append(p)
            self._staged_probes[key] = probe
            self._add_staged_row(p, probe)
            added_keys.append(key)

        if added_keys:
            self._sync_staged_empty_state()
            self._set_convert_panel_revealed(True, animate=True)
            self.staged_count_changed.emit(len(self._staged_paths))
            target_key = added_keys[0] if not self._selected_path_key else added_keys[-1]
            self.select_staged_file(target_key)

    def _add_staged_row(self, path: Path, probe: FileProbeInfo) -> None:
        row = _StagedFileRow(path, probe, self._staged_container)
        row.selected_requested.connect(self.select_staged_file)
        row.remove_requested.connect(self.remove_staged_file)
        resolved, tokens = self._active_theme_and_tokens()
        row.remove_btn.setIcon(
            themed_icon("close", theme=resolved, color=tokens["muted"], size=12)
        )
        fmt = self._converter.registry.get(probe.ext)
        reach_cnt = len(self._converter.reachable_targets(probe.ext))
        fmt_desc = fmt.name if fmt is not None else probe.ext
        row.setToolTip(f"{path}\n{fmt_desc} ({probe.category}) · {reach_cnt} targets")
        insert_idx = max(0, self._staged_layout.count() - 1)
        self._staged_layout.insertWidget(insert_idx, row)
        self._staged_rows[row.path_key] = row

    def remove_staged_file(self, path_key: str) -> None:
        """Remove a single staged file by normalized key."""
        self._staged_paths = [
            p
            for p in self._staged_paths
            if os.path.normcase(os.path.abspath(str(p))) != path_key
        ]
        self._staged_probes.pop(path_key, None)
        row = self._staged_rows.pop(path_key, None)
        if row is not None:
            self._staged_layout.removeWidget(row)
            row.deleteLater()

        if self._selected_path_key == path_key:
            self._selected_path_key = ""
            if self._staged_paths:
                first_key = os.path.normcase(os.path.abspath(str(self._staged_paths[0])))
                self.select_staged_file(first_key)
            else:
                self._user_picked_target = False
                self._reset_quick_preview()
        self._sync_staged_empty_state()
        if not self._staged_paths:
            self._user_picked_target = False
            self._set_convert_panel_revealed(False, animate=True)
        else:
            self._ensure_valid_target_selection()
        self._refresh_target_grid()
        self._update_route_and_actions()
        self.staged_count_changed.emit(len(self._staged_paths))

    def clear_staged_files(self) -> None:
        """Remove all staged input files, reset quick preview, and collapse Convert To panel."""
        for row in list(self._staged_rows.values()):
            self._staged_layout.removeWidget(row)
            row.deleteLater()
        self._staged_rows.clear()
        self._staged_paths.clear()
        self._staged_probes.clear()
        self._selected_path_key = ""
        self._user_picked_target = False
        self._sync_staged_empty_state()
        self._set_convert_panel_revealed(False, animate=True)
        self._reset_quick_preview()
        self._refresh_target_grid()
        self._update_route_and_actions()
        self.staged_count_changed.emit(0)

    def _sync_staged_empty_state(self) -> None:
        has_files = bool(self._staged_paths)
        self.staged_scroll.setVisible(has_files)
        self.clear_files_btn.setEnabled(has_files)
        input_layout = self.input_card.layout()
        if input_layout is not None:
            input_layout.setStretchFactor(self.drop_zone, 0 if has_files else 1)
            input_layout.setStretchFactor(self.staged_scroll, 1 if has_files else 0)
        if has_files:
            self.drop_zone.set_compact(True)
            self.drop_zone.setMinimumHeight(56)
            self.drop_zone.setMaximumHeight(68)
        else:
            self.drop_zone.set_compact(False)
            self.drop_zone.setMinimumHeight(100)
            self.drop_zone.setMaximumHeight(16777215)

    def select_staged_file(self, path_key: str) -> None:
        """Select a staged file, trigger instant QuickPreviewCache/runnable, and update route."""
        self._selected_path_key = path_key
        for key, row in self._staged_rows.items():
            row.set_selected(key == path_key)

        probe = self._staged_probes.get(path_key)
        if probe is None:
            return

        self._ensure_valid_target_selection()
        self._refresh_target_grid()
        self._update_route_and_actions()
        self._trigger_quick_preview(probe.path)

    def _reset_quick_preview(self) -> None:
        self._preview_seq += 1
        self._qp_full_name = ""
        resolved, _ = self._active_theme_and_tokens()
        self.qp_visual.set_idle(theme=resolved)
        self.qp_latency_badge.setText("")
        self.qp_latency_badge.setProperty("state", "idle")
        self.qp_latency_badge.hide()
        self.qp_filename_lbl.setText("")
        self.qp_filename_lbl.setToolTip("")
        self.qp_details_lbl.setText("")

    def _refresh_qp_filename_elide(self) -> None:
        if not self._qp_full_name:
            return
        avail = max(120, self.qp_filename_lbl.width() or 220)
        fm = QFontMetrics(self.qp_filename_lbl.font())
        self.qp_filename_lbl.setText(
            fm.elidedText(self._qp_full_name, Qt.TextElideMode.ElideMiddle, avail)
        )

    def _trigger_quick_preview(self, path: Path) -> None:
        self._preview_seq += 1
        seq = self._preview_seq
        cache_key = QuickPreviewCache.make_key(path)
        if self._is_private_mode():
            self._private_preview_keys.add(cache_key)
        cached = self._preview_cache.get(cache_key)
        if cached is not None:
            hit = QuickPreviewResult(
                path=cached.path,
                cache_key=cached.cache_key,
                probe=cached.probe,
                image=cached.image,
                waveform_bars=list(cached.waveform_bars),
                text_snippet=cached.text_snippet,
                preview_kind=cached.preview_kind,
                elapsed_ms=0.1,
                from_cache=True,
                error=cached.error,
            )
            self._apply_preview_result(seq, hit)
            return

        runnable = _EnhancedPreviewRunnable(
            path,
            cache=self._preview_cache,
            max_size=(640, 360),
            custom_ffmpeg_path=get_default_ffmpeg_path() or "",
            cancel_event=self._preview_cancel_event,
            parent=self,
        )
        runnable.signals.ready.connect(
            lambda res, s=seq: self._apply_preview_result(s, res)
        )
        runnable.signals.failed.connect(
            lambda p_str, err, s=seq: self._on_preview_failed(s, p_str, err)
        )
        self._preview_pool.start(runnable)

    def _apply_preview_result(self, seq: int, result: QuickPreviewResult) -> None:
        if self._shutting_down or seq != self._preview_seq or not _is_qt_valid(self):
            return
        resolved, _ = self._active_theme_and_tokens()
        self.qp_visual.set_preview(result, theme=resolved)

        probe = result.probe
        key = os.path.normcase(os.path.abspath(str(result.path)))
        if probe is not None:
            probe = _resolve_probe_fallback(result.path, probe, self._converter)
        if probe is not None and key in self._staged_rows:
            self._staged_probes[key] = probe
            self._staged_rows[key].update_probe(probe)
            if key == self._selected_path_key:
                self._ensure_valid_target_selection()
                self._refresh_target_grid()
                self._update_route_and_actions()

        badge_text = (
            t("converter.qp_cached", "Cached")
            if result.from_cache
            else t("converter.qp_instant", "Instant")
        )
        if result.elapsed_ms > 0:
            self.qp_latency_badge.setText(f"{badge_text} · {result.elapsed_ms:.0f}ms")
        else:
            self.qp_latency_badge.setText(badge_text)
        self.qp_latency_badge.setProperty("state", "ready")
        self.qp_latency_badge.style().unpolish(self.qp_latency_badge)
        self.qp_latency_badge.style().polish(self.qp_latency_badge)
        self.qp_latency_badge.show()

        if probe is not None:
            self._qp_full_name = probe.filename or result.path.name
            self.qp_filename_lbl.setToolTip(self._qp_full_name)
            self._refresh_qp_filename_elide()
            detail_parts = [probe.size_text]
            if probe.summary:
                detail_parts.append(probe.summary)
            self.qp_details_lbl.setText(" · ".join(p for p in detail_parts if p))

    def _on_preview_failed(self, seq: int, path_str: str, err: str) -> None:
        if self._shutting_down or seq != self._preview_seq or not _is_qt_valid(self):
            return
        self.qp_details_lbl.setText(err)

    # --- Engine, Destination, Route Banner & Conversion Queue ---

    def _current_prefer_engine(self) -> str:
        return str(self.engine_combo.currentData() or "auto")

    def _current_dest_mode(self) -> str:
        return str(self.dest_combo.currentData() or "source")

    def _on_engine_changed(self, _index: int) -> None:
        self._refresh_target_grid()
        self._update_route_and_actions()

    def _on_dest_changed(self, _index: int) -> None:
        mode = self._current_dest_mode()
        if mode == "custom":
            start_dir = str(self._custom_output_dir or get_default_output_dir())
            chosen = QFileDialog.getExistingDirectory(
                self,
                t("converter.dest_custom", "Choose custom folder..."),
                start_dir,
            )
            if chosen:
                self._custom_output_dir = Path(chosen)
                self._last_dest_mode = "custom"
                self._retranslate_dest_combo()
                self.dest_combo.setToolTip(str(self._custom_output_dir))
            else:
                idx = self.dest_combo.findData(self._last_dest_mode)
                if idx >= 0:
                    with self._block_signals(self.dest_combo):
                        self.dest_combo.setCurrentIndex(idx)
        else:
            self._last_dest_mode = mode
            self.dest_combo.setToolTip("")

    def _active_route(self) -> tuple[ConversionRoute | None, str, bool]:
        """Return (route, active_src_ext, unreachable) for the current selection or batch."""
        if not self._staged_paths:
            return None, "", False
        probe = self._staged_probes.get(self._selected_path_key)
        if probe is None:
            first_key = os.path.normcase(os.path.abspath(str(self._staged_paths[0])))
            probe = self._staged_probes.get(first_key)
        if probe is None:
            return None, "", False
        prefer_engine = self._current_prefer_engine()
        route = self._graph.find_route(
            probe.ext,
            self._selected_target_ext,
            prefer_engine=prefer_engine,
        )
        if route is not None:
            return route, probe.ext, False
        # Mixed-file batch: show first routable file's route when selected file lacks a path
        for p in self._staged_paths:
            k = os.path.normcase(os.path.abspath(str(p)))
            other_probe = self._staged_probes.get(k)
            if other_probe is None:
                continue
            alt_route = self._graph.find_route(
                other_probe.ext,
                self._selected_target_ext,
                prefer_engine=prefer_engine,
            )
            if alt_route is not None:
                return alt_route, other_probe.ext, False
        return None, probe.ext, True

    def _set_route_preview_text(self, text: str) -> None:
        self._route_preview_full = text
        if hasattr(self, "route_preview_lbl") and _is_qt_valid(self.route_preview_lbl):
            self.route_preview_lbl.setToolTip(text)
            self._refresh_route_preview_elide()

    def _refresh_route_preview_elide(self) -> None:
        if not hasattr(self, "route_preview_lbl") or not _is_qt_valid(self.route_preview_lbl):
            return
        full = self._route_preview_full
        if not full:
            self.route_preview_lbl.setText("")
            return
        avail = max(
            180,
            self.route_preview_lbl.width()
            or (self.target_card.width() - 28 if hasattr(self, "target_card") else 320),
        )
        fm = QFontMetrics(self.route_preview_lbl.font())
        self.route_preview_lbl.setText(fm.elidedText(full, Qt.TextElideMode.ElideRight, avail))

    def set_plugin_context(self, plugin_ctx) -> None:
        """Attach (or detach) the active ``ameba.converter`` ``PluginContext`` for optional deps."""
        self._plugin_ctx = plugin_ctx
        if hasattr(self, "optional_dep_banner") and _is_qt_valid(self.optional_dep_banner):
            self._update_route_and_actions()

    def set_plugin_host(self, plugin_host) -> None:
        """Attach (or detach) the active ``PluginHost`` for optional GGU Viewer integration."""
        self._plugin_host = plugin_host
        self.refresh_viewer_integration()

    def _resolve_plugin_host(self):
        if self._plugin_host is not None:
            return self._plugin_host
        win = self.window()
        return getattr(win, "plugin_host", None) if win is not None else None

    def _find_file_viewer_command(self):
        host = self._resolve_plugin_host()
        if host is None:
            return None
        try:
            for entry in host.list_active_commands():
                if entry.id == "file_viewer.open_path" and host.is_active(entry.plugin_id):
                    return entry
        except Exception:
            return None
        return None

    def _job_for_queue_row(self, row_idx: int) -> ConversionJob | None:
        for jid, mapped_row in self._job_rows.items():
            if mapped_row == row_idx:
                return self._jobs_by_id.get(jid)
        return None

    def _selected_or_latest_completed_output(self) -> Path | None:
        if hasattr(self, "queue_table") and _is_qt_valid(self.queue_table):
            cur_row = self.queue_table.currentRow()
            if cur_row >= 0:
                job = self._job_for_queue_row(cur_row)
                if job is not None and job.status == "completed" and job.dst_path.exists():
                    return job.dst_path
            for row_idx in range(self.queue_table.rowCount() - 1, -1, -1):
                job = self._job_for_queue_row(row_idx)
                if job is not None and job.status == "completed" and job.dst_path.exists():
                    return job.dst_path
        return None

    def refresh_viewer_integration(self) -> None:
        """Show/enable the optional Open in GGU Viewer toolbar action when available."""
        btn = getattr(self, "open_in_viewer_btn", None)
        if btn is None or not _is_qt_valid(btn):
            return
        cmd = self._find_file_viewer_command()
        if cmd is None:
            btn.hide()
            btn.setEnabled(False)
            return
        btn.show()
        btn.setEnabled(self._selected_or_latest_completed_output() is not None)

    def _open_path_in_viewer(self, path: Path | str | None) -> bool:
        if path is None:
            return False
        target = Path(path)
        if not target.exists():
            return False
        cmd = self._find_file_viewer_command()
        if cmd is None or not callable(cmd.callback):
            return False
        try:
            return bool(cmd.callback(str(target)))
        except Exception as exc:
            logger.debug("file_viewer.open_path invocation failed: %s", exc)
            return False

    def _open_selected_job_in_viewer(self) -> bool:
        return self._open_path_in_viewer(self._selected_or_latest_completed_output())

    def _build_queue_context_menu(self, row_idx: int):
        from PySide6.QtWidgets import QMenu

        menu = QMenu(self)
        job = self._job_for_queue_row(row_idx)
        ready = bool(job is not None and job.status == "completed" and job.dst_path.exists())

        act_reveal = menu.addAction(t("converter.reveal", "Reveal"))
        act_reveal.setEnabled(ready)
        if job is not None:
            act_reveal.triggered.connect(
                lambda _c=False, jid=job.job_id: self._reveal_job_output(jid)
            )

        actions: dict[str, object] = {"reveal": act_reveal}
        if self._find_file_viewer_command() is not None:
            act_viewer = menu.addAction(t("converter.open_in_viewer", "Open in GGU Viewer"))
            act_viewer.setEnabled(ready)
            if job is not None:
                act_viewer.triggered.connect(
                    lambda _c=False, p=job.dst_path: self._open_path_in_viewer(p)
                )
            actions["open_in_viewer"] = act_viewer

        menu._queue_actions = actions  # type: ignore[attr-defined]
        resolved, _ = self._active_theme_and_tokens()
        sync_widget_tree_palettes(menu, resolved)
        return menu

    def _show_queue_context_menu(self, pos) -> None:
        if not hasattr(self, "queue_table") or not _is_qt_valid(self.queue_table):
            return
        idx = self.queue_table.indexAt(pos)
        row_idx = idx.row() if idx.isValid() else self.queue_table.currentRow()
        if row_idx < 0 or row_idx >= self.queue_table.rowCount():
            return
        menu = self._build_queue_context_menu(row_idx)
        menu.exec(self.queue_table.viewport().mapToGlobal(pos))

    def _detect_missing_optional_dep(
        self,
        src_ext: str,
        dst_ext: str,
        route: ConversionRoute | None,
        prefer_engine: str,
    ) -> str | None:
        """Return missing optional dep id ('typst' or 'pandoc') when current route requires it."""
        if not self._staged_paths:
            return None
        src_up = str(src_ext or "").strip().lstrip(".").upper()
        dst_up = str(dst_ext or "").strip().lstrip(".").upper()
        raw_suffixes = {
            p.suffix.strip().lstrip(".").upper()
            for p in self._staged_paths
            if p.suffix
        }

        if (src_up == "TYP" or "TYP" in raw_suffixes) and not get_default_typst_path():
            return "typst"

        if not get_default_pandoc_path() and (
            src_up in _PANDOC_EXCLUSIVE_EXTS
            or dst_up in _PANDOC_EXCLUSIVE_EXTS
            or bool(raw_suffixes & _PANDOC_EXCLUSIVE_EXTS)
        ):
            return "pandoc"

        if prefer_engine == "document" and not get_default_pandoc_path():
            if (
                src_up in _PANDOC_DOCUMENT_EXTS
                or dst_up in _PANDOC_DOCUMENT_EXTS
                or bool(raw_suffixes & _PANDOC_DOCUMENT_EXTS)
            ):
                return "pandoc"

        if route is None and not get_default_pandoc_path():
            if (
                (src_up in _PANDOC_DOCUMENT_EXTS or bool(raw_suffixes & _PANDOC_DOCUMENT_EXTS))
                and dst_up in _PANDOC_TARGET_EXTS
                and src_up != dst_up
            ):
                return "pandoc"

        return None

    def _update_optional_dep_banner(
        self,
        src_ext: str,
        dst_ext: str,
        route: ConversionRoute | None,
        prefer_engine: str,
    ) -> None:
        if not hasattr(self, "optional_dep_banner") or not _is_qt_valid(self.optional_dep_banner):
            return
        if self._optional_dep_worker is not None and self._optional_dep_worker.isRunning():
            return

        missing_dep = self._detect_missing_optional_dep(src_ext, dst_ext, route, prefer_engine)
        self._optional_dep_id = missing_dep
        if not missing_dep:
            self.optional_dep_banner.hide()
            return

        dep_label = _OPTIONAL_DEP_DISPLAY_NAMES.get(missing_dep, missing_dep)
        self.optional_dep_label.setText(
            t(
                "converter.optional_dep_missing",
                "{dep} is required for this conversion route.",
                dep=dep_label,
            )
        )
        self.optional_dep_install_btn.setText(
            t("converter.optional_dep_install_btn", "Install {dep}", dep=dep_label)
        )
        self.optional_dep_install_btn.setEnabled(self._plugin_ctx is not None)
        self.optional_dep_banner.show()

    def _on_install_optional_dep_clicked(self) -> None:
        dep_id = self._optional_dep_id
        if not dep_id or self._plugin_ctx is None:
            return
        if self._optional_dep_worker is not None and self._optional_dep_worker.isRunning():
            return

        dep_label = _OPTIONAL_DEP_DISPLAY_NAMES.get(dep_id, dep_id)
        self.optional_dep_install_btn.setEnabled(False)
        self.optional_dep_install_btn.setText(
            t("converter.optional_dep_installing", "Installing {dep}...", dep=dep_label)
        )
        worker = _OptionalDepInstallWorker(self._plugin_ctx, dep_id, parent=self)
        self._optional_dep_worker = worker
        worker.progress_changed.connect(self._on_optional_dep_progress)
        worker.finished_install.connect(self._on_optional_dep_finished)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_optional_dep_progress(self, dep_id: str, progress) -> None:
        if self._shutting_down or not _is_qt_valid(self):
            return
        dep_label = _OPTIONAL_DEP_DISPLAY_NAMES.get(dep_id, dep_id)
        total = int(getattr(progress, "total_bytes", 0) or 0)
        done = int(getattr(progress, "downloaded_bytes", 0) or 0)
        if total > 0 and done >= 0:
            pct = min(100, int(round(100.0 * done / total)))
            self.optional_dep_install_btn.setText(
                f"{t('converter.optional_dep_installing', 'Installing {dep}...', dep=dep_label)} {pct}%"
            )

    def _on_optional_dep_finished(self, dep_id: str, ok: bool, error: str) -> None:
        self._optional_dep_worker = None
        if self._shutting_down or not _is_qt_valid(self):
            return

        dep_label = _OPTIONAL_DEP_DISPLAY_NAMES.get(dep_id, dep_id)
        if ok:
            try:
                from ...converter.handlers.document_handler import _probe_pandoc

                _probe_pandoc.cache_clear()
            except Exception:
                pass
            try:
                self._converter = UniversalConverter()
                self._graph = self._converter.graph
                self._queue_manager.set_converter(self._converter)
                for p in self._staged_paths:
                    key = os.path.normcase(os.path.abspath(str(p)))
                    probe = probe_file(
                        p,
                        run_ffprobe=False,
                        custom_ffmpeg_path=get_default_ffmpeg_path() or "",
                    )
                    self._staged_probes[key] = _resolve_probe_fallback(p, probe, self._converter)
            except Exception as exc:
                logger.debug("Could not refresh UniversalConverter graph after %s install: %s", dep_id, exc)
            self._append_log(
                t("converter.optional_dep_installed", "{dep} installed and ready.", dep=dep_label)
            )
            self.optional_dep_banner.hide()
            self._refresh_target_grid()
            self._update_route_and_actions()
            self.optional_dep_installed.emit(dep_id)
        else:
            self.optional_dep_label.setText(
                t(
                    "converter.optional_dep_failed",
                    "Failed to install {dep}: {error}",
                    dep=dep_label,
                    error=error or "Unknown error",
                )
            )
            self.optional_dep_install_btn.setText(
                t("converter.optional_dep_install_btn", "Install {dep}", dep=dep_label)
            )
            self.optional_dep_install_btn.setEnabled(self._plugin_ctx is not None)
            self.optional_dep_banner.show()

    def _update_route_and_actions(self) -> None:
        route, src_ext, unreachable = self._active_route()
        device_tag = self._active_device_banner_tag()
        prefer_engine = self._current_prefer_engine()
        dst_ext = self._selected_target_ext
        count = len(self._staged_paths)

        routable_count = 0
        if count > 0:
            for p in self._staged_paths:
                key = os.path.normcase(os.path.abspath(str(p)))
                pr = self._staged_probes.get(key)
                if pr is not None and (
                    self._graph.find_route(pr.ext, dst_ext, prefer_engine=prefer_engine) is not None
                ):
                    routable_count += 1

        if not self._queue_manager.is_running():
            self.route_banner.set_route(
                route,
                src_ext=src_ext,
                dst_ext=dst_ext,
                unreachable=unreachable,
                device_tag=device_tag,
            )
            if unreachable:
                self.route_banner.set_state("unreachable")
            elif self.route_banner._state == "unreachable":
                self.route_banner.set_state("idle")

        if route is not None:
            desc = self._converter.describe_route(route)
            if count > 1 and routable_count == count:
                preview_txt = t(
                    "converter.route_batch_all",
                    "{label} · {count}/{count} files ready",
                    label=desc,
                    count=count,
                )
            elif count > 1 and routable_count < count:
                preview_txt = t(
                    "converter.route_batch_partial",
                    "{label} · {routable}/{total} files ready",
                    label=desc,
                    routable=routable_count,
                    total=count,
                )
            else:
                preview_txt = t("converter.route_preview_prefix", "Route: {label}", label=desc)
            self._set_route_preview_text(preview_txt)
            self.route_banner.setToolTip(desc)
        elif count > 0 and unreachable:
            self._set_route_preview_text(
                t(
                    "converter.route_none_selected",
                    "No conversion route from .{src} to .{dst}",
                    src=src_ext or "FILE",
                    dst=dst_ext,
                )
            )
            self.route_banner.setToolTip("")
        else:
            self._set_route_preview_text("")
            self.route_banner.setToolTip("")

        self._update_optional_dep_banner(src_ext, dst_ext, route, prefer_engine)

        if count <= 0:
            self.convert_btn.setText(t("converter.convert_btn_empty", "Drop a file to convert"))
            self.convert_btn.setEnabled(False)
        else:
            if routable_count <= 0:
                label = t(
                    "converter.convert_btn_unavailable",
                    "Unavailable for .{ext}",
                    ext=dst_ext,
                )
            elif count == 1:
                label = t(
                    "converter.convert_btn_single",
                    "Convert 1 File to .{ext}",
                    ext=dst_ext,
                )
            elif routable_count == count:
                label = t(
                    "converter.convert_btn_plural",
                    "Convert {count} Files to .{ext}",
                    count=count,
                    ext=dst_ext,
                )
            else:
                label = t(
                    "converter.convert_btn_partial",
                    "Convert {routable} of {total} Files to .{ext}",
                    routable=routable_count,
                    total=count,
                    ext=dst_ext,
                )
            self.convert_btn.setText(label)
            self.convert_btn.setEnabled(routable_count > 0 and not self._queue_manager.is_running())

    def start_conversion(self) -> list[ConversionJob]:
        """Queue and start conversions for all staged files to the selected target format."""
        if not self._staged_paths or self._queue_manager.is_running():
            return []

        device_id = self.selected_device_id()

        prefer_engine = self._current_prefer_engine()
        dest_mode = self._current_dest_mode()
        dst_ext = self._selected_target_ext
        device_tag = self._active_device_banner_tag()
        jobs: list[ConversionJob] = []
        skipped_logs: list[str] = []

        for src_path in self._staged_paths:
            key = os.path.normcase(os.path.abspath(str(src_path)))
            probe = self._staged_probes.get(key)
            src_ext = probe.ext if probe is not None else _canon_ui_ext(src_path.suffix, self._converter.registry)
            route = self._graph.find_route(src_ext, dst_ext, prefer_engine=prefer_engine)
            if route is None:
                skipped_logs.append(
                    f"[Skip] {src_path.name}: no conversion route {src_ext} to {dst_ext}"
                )
                continue
            dst_path = resolve_output_path(
                src_path,
                dst_ext,
                dest_mode=dest_mode,
                custom_dir=self._custom_output_dir,
            )
            job = ConversionJob(
                src_path=src_path,
                dst_path=dst_path,
                src_ext=src_ext,
                dst_ext=dst_ext,
                route=route,
                prefer_engine=prefer_engine,
                device_id=device_id,
            )
            jobs.append(job)

        if not jobs:
            for msg in skipped_logs:
                self._append_log(msg)
            return []

        for msg in skipped_logs:
            self._append_log(msg)

        self._paused = False
        self._active_job_id = jobs[0].job_id
        for job in jobs:
            if self._is_private_mode():
                self._private_job_ids.add(job.job_id)
            self._append_job_row(job)

        self.route_banner.set_route(
            jobs[0].route,
            src_ext=jobs[0].src_ext,
            dst_ext=jobs[0].dst_ext,
            device_tag=device_tag,
        )
        self.route_banner.set_progress(0.0)
        self.route_banner.set_state("running")
        self.route_banner.set_running(True)

        self.pause_btn.setEnabled(True)
        self.pause_btn.setText(t("converter.pause", "Pause"))
        self.cancel_btn.setEnabled(True)
        self.convert_btn.setEnabled(False)

        self._queue_manager.start_jobs(
            jobs,
            graph=self._graph,
            prefer_engine=prefer_engine,
            device_id=device_id,
            options={"ffmpeg_path": get_default_ffmpeg_path() or ""},
        )
        self._update_bottom_tab_counts()
        self.refresh_viewer_integration()
        return jobs

    def _append_job_row(self, job: ConversionJob) -> None:
        row_idx = self.queue_table.rowCount()
        self.queue_table.insertRow(row_idx)
        self.queue_table.setRowHeight(row_idx, 34)
        self._job_rows[job.job_id] = row_idx
        self._jobs_by_id[job.job_id] = job

        idx_item = QTableWidgetItem(str(row_idx + 1))
        idx_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self.queue_table.setItem(row_idx, 0, idx_item)

        full_name = job.src_path.name
        col_w = max(80, self.queue_table.columnWidth(1) - 12)
        fm = QFontMetrics(self.queue_table.font())
        elided_name = fm.elidedText(full_name, Qt.TextElideMode.ElideMiddle, col_w)
        file_item = QTableWidgetItem(elided_name)
        file_item.setData(Qt.ItemDataRole.ToolTipRole, full_name)
        file_item.setData(Qt.ItemDataRole.UserRole, full_name)
        self.queue_table.setItem(row_idx, 1, file_item)

        hops, _engines = _route_hops_and_engines(job.route)
        route_text = " → ".join(hops) if hops else f"{job.src_ext} → {job.dst_ext}"
        route_item = QTableWidgetItem(route_text)
        if job.route is not None:
            route_item.setToolTip(self._converter.describe_route(job.route))
        self.queue_table.setItem(row_idx, 2, route_item)

        status_item = QTableWidgetItem(self._localized_status("queued"))
        status_item.setData(Qt.ItemDataRole.UserRole, "queued")
        self.queue_table.setItem(row_idx, 3, status_item)

        pbar = QProgressBar(self.queue_table)
        pbar.setRange(0, 100)
        pbar.setValue(0)
        pbar.setTextVisible(True)
        self.queue_table.setCellWidget(row_idx, 4, pbar)
        self._job_progress_bars[job.job_id] = pbar

        reveal_btn = QPushButton(t("converter.reveal", "Reveal"), self.queue_table)
        reveal_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        reveal_btn.setEnabled(False)
        resolved, tokens = self._active_theme_and_tokens()
        reveal_btn.setIcon(
            themed_icon("external_link", theme=resolved, color=tokens["text"], size=13)
        )
        reveal_btn.setStyleSheet("QPushButton { padding: 2px 8px; min-height: 20px; }")
        reveal_btn.clicked.connect(
            lambda _c=False, jid=job.job_id: self._reveal_job_output(jid)
        )
        self.queue_table.setCellWidget(row_idx, 5, reveal_btn)

    def _on_queue_section_resized(self, logical_index: int, _old: int, _new: int) -> None:
        if logical_index == 1:
            self._re_elide_queue_filenames()

    def _re_elide_queue_filenames(self) -> None:
        if not hasattr(self, "queue_table") or not _is_qt_valid(self.queue_table):
            return
        col_w = max(80, self.queue_table.columnWidth(1) - 12)
        fm = QFontMetrics(self.queue_table.font())
        for row_idx in range(self.queue_table.rowCount()):
            item = self.queue_table.item(row_idx, 1)
            if item is None:
                continue
            full_name = str(item.data(Qt.ItemDataRole.UserRole) or item.data(Qt.ItemDataRole.ToolTipRole) or item.text())
            if full_name:
                item.setText(fm.elidedText(full_name, Qt.TextElideMode.ElideMiddle, col_w))

    def _reveal_job_output(self, job_id: str) -> None:
        job = self._jobs_by_id.get(job_id)
        if job is not None:
            _reveal_path_in_explorer(job.dst_path)

    def _localized_status(self, status: str) -> str:
        mapping = {
            "queued": ("converter.status_queued", "Queued"),
            "converting": ("converter.status_converting", "Converting"),
            "paused": ("converter.status_paused", "Paused"),
            "completed": ("converter.status_completed", "Completed"),
            "failed": ("converter.status_failed", "Failed"),
            "cancelled": ("converter.status_cancelled", "Cancelled"),
        }
        key, fallback = mapping.get(status, ("converter.status_queued", status.title()))
        return t(key, fallback)

    def _on_job_started(self, job_id: str) -> None:
        if self._shutting_down or not _is_qt_valid(self):
            return
        self._active_job_id = job_id
        job = self._jobs_by_id.get(job_id)
        if job is not None and job.route is not None:
            self.route_banner.set_route(
                job.route,
                src_ext=job.src_ext,
                dst_ext=job.dst_ext,
                device_tag=self._active_device_banner_tag(),
            )
        row_idx = self._job_rows.get(job_id)
        if row_idx is not None and row_idx < self.queue_table.rowCount():
            item = self.queue_table.item(row_idx, 3)
            if item is not None:
                item.setData(Qt.ItemDataRole.UserRole, "converting")
                item.setText(self._localized_status("converting"))

    def _on_job_progress(self, job_id: str, pct: float, detail: str) -> None:
        if self._shutting_down or not _is_qt_valid(self):
            return
        pbar = self._job_progress_bars.get(job_id)
        if pbar is not None and _is_qt_valid(pbar):
            pbar.setValue(max(0, min(100, int(round(pct)))))
        row_idx = self._job_rows.get(job_id)
        if row_idx is not None and row_idx < self.queue_table.rowCount():
            item = self.queue_table.item(row_idx, 3)
            if item is not None:
                if detail == "Paused":
                    item.setData(Qt.ItemDataRole.UserRole, "paused")
                    item.setText(self._localized_status("paused"))
                elif detail == "Queued":
                    item.setData(Qt.ItemDataRole.UserRole, "queued")
                    item.setText(self._localized_status("queued"))
                else:
                    item.setData(Qt.ItemDataRole.UserRole, "converting")
                    item.setText(self._localized_status("converting"))
        if job_id == self._active_job_id or not self._active_job_id:
            self.route_banner.set_progress(pct)

    def _on_job_finished(self, job_id: str, success: bool, payload: str, status: str) -> None:
        if self._shutting_down or not _is_qt_valid(self):
            return
        job = self._jobs_by_id.get(job_id)
        row_idx = self._job_rows.get(job_id)
        if row_idx is not None and row_idx < self.queue_table.rowCount():
            status_item = self.queue_table.item(row_idx, 3)
            if status_item is not None:
                status_item.setData(Qt.ItemDataRole.UserRole, status)
                status_item.setText(self._localized_status(status))
                _, tokens = self._active_theme_and_tokens()
                self._apply_queue_status_color(status_item, status, tokens)
                if status == "failed":
                    status_item.setToolTip(payload)

            pbar = self._job_progress_bars.get(job_id)
            if pbar is not None and _is_qt_valid(pbar) and success:
                pbar.setValue(100)

            reveal_btn = self.queue_table.cellWidget(row_idx, 5)
            if isinstance(reveal_btn, QPushButton):
                reveal_btn.setEnabled(bool(success and job is not None and job.dst_path.exists()))

        if success and job is not None:
            self._append_log(
                f"[Done] {job.src_path.name} -> {job.dst_path.name} ({job.elapsed_sec:.2f}s)"
            )
        self.refresh_viewer_integration()

    def _on_queue_finished(self) -> None:
        if self._shutting_down or not _is_qt_valid(self):
            return
        self._paused = False
        self.pause_btn.setEnabled(False)
        self.pause_btn.setText(t("converter.pause", "Pause"))
        self.cancel_btn.setEnabled(False)

        jobs = list(self._jobs_by_id.values())
        if any(j.status == "completed" for j in jobs) and not any(
            j.status == "failed" for j in jobs
        ):
            self.route_banner.set_state("completed")
        elif any(j.status == "failed" for j in jobs):
            self.route_banner.set_state("failed")
        elif any(j.status == "cancelled" for j in jobs):
            self.route_banner.set_state("cancelled")
        else:
            self.route_banner.set_state("idle")

        self._update_route_and_actions()

    def _toggle_pause_resume(self) -> None:
        if not self._queue_manager.is_running():
            return
        self._paused = not self._paused
        if self._paused:
            self._queue_manager.pause_all()
            self.pause_btn.setText(t("converter.resume", "Resume"))
            self.route_banner.set_state("paused")
        else:
            self._queue_manager.resume_all()
            self.pause_btn.setText(t("converter.pause", "Pause"))
            self.route_banner.set_state("running")
            self.route_banner.set_running(True)

    def _cancel_queue(self) -> None:
        if not self._queue_manager.is_running():
            return
        self._queue_manager.cancel_all()
        self.route_banner.set_state("cancelled")

    def clear_queue(self) -> None:
        """Clear completed/inactive rows from the conversion queue table."""
        self._queue_manager.clear()
        active_ids = {j.job_id for j in self._queue_manager.jobs()}
        for row_idx in range(self.queue_table.rowCount() - 1, -1, -1):
            keep = False
            for jid, r_idx in self._job_rows.items():
                if r_idx == row_idx and jid in active_ids:
                    keep = True
                    break
            if not keep:
                self.queue_table.removeRow(row_idx)

        new_rows: dict[str, int] = {}
        new_bars: dict[str, QProgressBar] = {}
        new_jobs: dict[str, ConversionJob] = {}
        if not active_ids:
            self._job_rows.clear()
            self._job_progress_bars.clear()
            self._jobs_by_id.clear()
        else:
            for idx, job in enumerate(self._queue_manager.jobs()):
                new_rows[job.job_id] = idx
                new_jobs[job.job_id] = job
                w = self.queue_table.cellWidget(idx, 4)
                if isinstance(w, QProgressBar):
                    new_bars[job.job_id] = w
            self._job_rows = new_rows
            self._job_progress_bars = new_bars
            self._jobs_by_id = new_jobs
        self._update_bottom_tab_counts()
        self.refresh_viewer_integration()

    def clear_workspace(self) -> None:
        """Reset staged files, quick preview, queue, and engine log cleanly (Ctrl+N)."""
        self._preview_cancel_event.set()
        self._preview_cancel_event = threading.Event()
        if hasattr(self, "format_search"):
            with self._block_signals(self.format_search):
                self.format_search.clear()
        self._active_category = "All"
        self._user_picked_target = False
        self._sync_category_pills()
        self.clear_staged_files()
        self.clear_queue()
        if hasattr(self, "queue_log_panel"):
            self.queue_log_panel.clear_log()
        else:
            self.log_box.clear()
            self._log_count = 0
            self._update_bottom_tab_counts()
        self.route_banner.set_state("idle")

    def _open_output_folder(self) -> None:
        mode = self._current_dest_mode()
        if mode == "custom" and self._custom_output_dir and self._custom_output_dir.exists():
            target_dir = self._custom_output_dir
        elif mode == "downloads":
            target_dir = Path(get_default_output_dir()) / "Converted"
            target_dir.mkdir(parents=True, exist_ok=True)
        elif self._staged_paths:
            target_dir = self._staged_paths[0].parent
        else:
            target_dir = Path(get_default_output_dir())
        if target_dir.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(target_dir)))

    def _append_log(self, msg: str) -> None:
        if self._shutting_down or not _is_qt_valid(self):
            return
        if hasattr(self, "queue_log_panel"):
            self.queue_log_panel.append_log(str(msg))
            self._log_count = self.queue_log_panel.log_count()
        else:
            self.log_box.appendPlainText(str(msg))
            self._log_count += 1
        self._update_bottom_tab_counts()

    def _update_bottom_tab_counts(self) -> None:
        q_count = self.queue_table.rowCount()
        if hasattr(self, "queue_log_panel"):
            self._log_count = self.queue_log_panel.log_count()
            self.queue_log_panel.set_queue_count(q_count)
            self.queue_log_panel.set_log_count(self._log_count)

    # --- Theme & Localization ---

    def _apply_queue_status_color(self, item: QTableWidgetItem, status: str, tokens: dict) -> None:
        if status == "completed":
            item.setForeground(QColor(tokens["success"]))
        elif status == "failed":
            item.setForeground(QColor(tokens["danger"]))
        elif status in ("cancelled", "paused"):
            item.setForeground(QColor(tokens["warn"]))
        elif status == "converting":
            item.setForeground(QColor(tokens["info"]))
        else:
            item.setForeground(QColor(tokens["text"]))

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if (
            not is_applying_theme()
            and event is not None
            and event.type() in (
                QEvent.Type.PaletteChange,
                QEvent.Type.ApplicationPaletteChange,
            )
        ):
            self.refresh_theme()

    def refresh_theme(self, theme=None) -> None:
        """Synchronize icons, palettes, combo popups, and child widget themes."""
        if getattr(self, "_applying_theme", False) or not _is_qt_valid(self):
            return
        self._applying_theme = True
        try:
            resolved, tokens = self._active_theme_and_tokens(theme)

            self.add_files_btn.setIcon(
                themed_icon("folder", theme=resolved, color=tokens["text"], size=14)
            )
            self.clear_files_btn.setIcon(
                themed_icon("trash", theme=resolved, color=tokens["text"], size=14)
            )
            self.drop_zone.icon_label.setPixmap(
                themed_icon("upload", theme=resolved, color=tokens["accent"], size=22).pixmap(
                    QSize(22, 22)
                )
            )
            self.convert_btn.setIcon(
                themed_icon("convert", theme=resolved, color=tokens["accent_fg"], size=16)
            )
            self.pause_btn.setIcon(
                themed_icon("pause", theme=resolved, color=tokens["text"], size=15)
            )
            self.cancel_btn.setIcon(
                themed_icon("cancel", theme=resolved, color=tokens["text"], size=15)
            )
            if hasattr(self, "open_in_viewer_btn") and _is_qt_valid(self.open_in_viewer_btn):
                self.open_in_viewer_btn.setIcon(
                    themed_icon("preview", theme=resolved, color=tokens["text"], size=14)
                )
            self.open_output_btn.setIcon(
                themed_icon("folder", theme=resolved, color=tokens["text"], size=14)
            )
            self.clear_queue_btn.setIcon(
                themed_icon("trash", theme=resolved, color=tokens["text"], size=14)
            )

            for row in self._staged_rows.values():
                if _is_qt_valid(row):
                    row.remove_btn.setIcon(
                        themed_icon("close", theme=resolved, color=tokens["muted"], size=12)
                    )

            for row_idx in range(self.queue_table.rowCount()):
                status_item = self.queue_table.item(row_idx, 3)
                if status_item is not None:
                    role = str(status_item.data(Qt.ItemDataRole.UserRole) or "queued").lower()
                    self._apply_queue_status_color(status_item, role, tokens)
                reveal_btn = self.queue_table.cellWidget(row_idx, 5)
                if isinstance(reveal_btn, QPushButton):
                    reveal_btn.setIcon(
                        themed_icon("external_link", theme=resolved, color=tokens["text"], size=13)
                    )

            self.route_banner.refresh_theme(resolved)
            if hasattr(self, "optional_dep_banner") and _is_qt_valid(self.optional_dep_banner):
                self.optional_dep_banner.setStyleSheet(
                    f"QFrame#ConverterOptionalDepBanner {{"
                    f" background: {tokens['surface_2']};"
                    f" border: 1px solid {tokens['border']};"
                    f" border-radius: 8px;"
                    f"}}"
                )
                self.optional_dep_install_btn.setStyleSheet(
                    f"QPushButton#ConverterOptionalDepInstallBtn {{"
                    f" background: {tokens['accent']};"
                    f" color: {tokens['accent_fg']};"
                    f" border: none; border-radius: 6px; padding: 4px 10px; font-weight: 600;"
                    f"}}"
                    f"QPushButton#ConverterOptionalDepInstallBtn:hover {{"
                    f" background: {tokens['accent_hover']};"
                    f"}}"
                    f"QPushButton#ConverterOptionalDepInstallBtn:disabled {{"
                    f" opacity: 0.55;"
                    f"}}"
                )
            self.qp_visual.refresh_theme(resolved)
            if hasattr(self, "queue_log_panel"):
                self.queue_log_panel.refresh_theme(resolved)
            self._sync_private_mode_cards()
            sync_widget_tree_palettes(self, resolved)
        finally:
            self._applying_theme = False

    def _retranslate_engine_combo(self) -> None:
        auto_short = t("converter.engine_auto", "Auto (Fastest Native)").split("(")[0].strip()
        labels = (
            t("converter.engine_prefix", "Engine: {value}", value=auto_short),
            t("converter.engine_prefix", "Engine: {value}", value="FFmpeg"),
            t("converter.engine_prefix", "Engine: {value}", value="Pillow"),
            t("converter.engine_prefix", "Engine: {value}", value="Pandoc"),
        )
        for idx, text in enumerate(labels):
            if idx < self.engine_combo.count():
                self.engine_combo.setItemText(idx, text)

    def _retranslate_dest_combo(self) -> None:
        same_short = t("converter.dest_same_short", "Same folder")
        downloads_short = t("converter.dest_downloads", "Downloads\\GGU_VDOD\\Converted")
        custom_val = (
            self._custom_output_dir.name or str(self._custom_output_dir)
            if self._custom_output_dir is not None
            else t("converter.dest_custom", "Choose custom folder...")
        )
        labels = (
            t("converter.save_prefix", "Save: {value}", value=same_short),
            t("converter.save_prefix", "Save: {value}", value=downloads_short),
            t("converter.save_prefix", "Save: {value}", value=custom_val),
        )
        for idx, text in enumerate(labels):
            if idx < self.dest_combo.count():
                self.dest_combo.setItemText(idx, text)

    def retranslate_ui(self) -> None:
        """Retranslate all Converter workspace strings using active locale."""
        if not _is_qt_valid(self):
            return
        self.input_title_lbl.setText(t("converter.input_title", "Input Files"))
        self.add_files_btn.setText(t("converter.add_files", "+ Add"))
        self.clear_files_btn.setText(t("converter.clear_short", "Clear"))
        self.drop_zone.title_label.setText(
            t("converter.drop_title", "Click to select a file")
        )
        self.drop_zone.sub_label.setText(
            t("converter.drop_sub", "or drag and drop")
        )
        self.qp_title_lbl.setText(t("converter.quick_preview", "Quick Preview"))

        self.target_title_lbl.setText(t("converter.convert_to", "Convert To"))
        self.format_search.setPlaceholderText(t("converter.search_placeholder", "Search"))
        for cat_key, loc_key, fallback, _mapped in _CATEGORY_TABS:
            btn = self._cat_buttons.get(cat_key)
            if btn is not None:
                btn.setText(t(loc_key, fallback))

        self._retranslate_engine_combo()
        self._retranslate_dest_combo()
        self._populate_device_combo()

        self.pause_btn.setText(
            t("converter.resume", "Resume") if self._paused else t("converter.pause", "Pause")
        )
        self.cancel_btn.setText(t("converter.cancel", "Cancel"))
        if hasattr(self, "open_in_viewer_btn") and _is_qt_valid(self.open_in_viewer_btn):
            self.open_in_viewer_btn.setText(t("converter.open_in_viewer", "Open in GGU Viewer"))
        self.open_output_btn.setText(t("converter.open_folder", "Open Folder"))
        self.clear_queue_btn.setText(t("converter.clear_short", "Clear"))
        self.queue_table.setHorizontalHeaderLabels([
            t("converter.col_idx", "#"),
            t("converter.col_file", "File"),
            t("converter.col_route", "Route"),
            t("converter.col_status", "Status"),
            t("converter.col_progress", "Progress"),
            t("converter.col_output", "Output"),
        ])
        for row_idx in range(self.queue_table.rowCount()):
            reveal_btn = self.queue_table.cellWidget(row_idx, 5)
            if isinstance(reveal_btn, QPushButton):
                reveal_btn.setText(t("converter.reveal", "Reveal"))

        if hasattr(self, "queue_log_panel"):
            q_lbl = t("converter.tab_queue_base", "Conversion Queue")
            l_lbl = t("converter.tab_log_base", "Engine Log")
            self.queue_log_panel.set_tab_labels(q_lbl, l_lbl)
            self.queue_log_panel.retranslate_ui()
        self._update_bottom_tab_counts()
        self.refresh_viewer_integration()
        self.route_banner.retranslate_ui()
        self._refresh_target_grid()
        self._update_route_and_actions()

    def shutdown(self) -> None:
        """Stop preview/device/conversion pools and banner/reveal animations cleanly on close."""
        self._shutting_down = True
        if getattr(self, "_cache_policy_connected", False) and self._cache_policy is not None:
            self._cache_policy_connected = False
            try:
                self._cache_policy.mode_changed.disconnect(self._on_cache_mode_changed)
            except (RuntimeError, TypeError):
                pass
        self._preview_cancel_event.set()
        self._device_cancel_event.set()
        opt_worker = getattr(self, "_optional_dep_worker", None)
        if opt_worker is not None:
            if opt_worker.isRunning():
                opt_worker.cancel()
                detach_running_worker(opt_worker, grace_ms=1000)
            self._optional_dep_worker = None
        self._reveal_group.stop()
        self.route_banner.shutdown()
        self._preview_pool.waitForDone(1500)
        self._device_pool.waitForDone(1500)
        if self._queue_manager.is_running():
            self._queue_manager.cancel_all()
            self._queue_manager.wait_for_done(2500)
        self._preview_cache.clear()
        for sample_path in self._temp_sample_files:
            try:
                if sample_path.is_file():
                    sample_path.unlink()
            except OSError:
                pass
        self._temp_sample_files.clear()


__all__ = ["ConverterWorkspaceWidget"]
