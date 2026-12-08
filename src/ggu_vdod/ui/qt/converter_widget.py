"""Bento Universal File Converter workspace widget for GGU_VDOD."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import subprocess
import sys
import threading

from PySide6.QtCore import QEvent, QPoint, QRect, QRectF, QSize, Qt, QThreadPool, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QFont, QFontMetrics, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLayout,
    QLineEdit,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid as _is_qt_valid

from ...config.paths import get_default_ffmpeg_path, get_default_output_dir
from ...converter import (
    TARGET_CATALOG,
    ConversionGraph,
    ConversionRoute,
    FileProbeInfo,
    FormatSpec,
    build_default_conversion_graph,
    get_format_category,
    normalize_ext,
    probe_file,
)
from ...converter.worker import (
    ConversionJob,
    ConversionQueueManager,
    QuickPreviewCache,
    QuickPreviewResult,
    QuickPreviewRunnable,
    resolve_output_path,
)
from ...services.i18n import t
from .bubble_progress_banner import BubbleProgressBanner
from .icons import media_placeholder_pixmap, themed_icon
from .theme import (
    MIN_FONT_SIZE,
    app_font_tokens,
    get_mono_font_family,
    normalize_theme,
    sync_widget_tree_palettes,
    theme_palette_tokens,
)

logger = logging.getLogger(__name__)

_CATEGORIES: tuple[tuple[str, str, str], ...] = (
    ("All", "converter.cat_all", "All"),
    ("Video", "converter.cat_video", "Video"),
    ("Audio", "converter.cat_audio", "Audio"),
    ("Image", "converter.cat_image", "Image"),
    ("Vector", "converter.cat_vector", "Vector"),
    ("Document", "converter.cat_document", "Document"),
    ("Data", "converter.cat_data", "Data"),
    ("Archive", "converter.cat_archive", "Archive"),
)

_ENGINE_MODES: tuple[tuple[str, str, str], ...] = (
    ("auto", "converter.engine_auto", "Auto (Fastest Native)"),
    ("ffmpeg", "converter.engine_ffmpeg", "Prefer FFmpeg"),
    ("pillow", "converter.engine_pillow", "Prefer Pillow"),
    ("pandoc", "converter.engine_pandoc", "Prefer Pandoc"),
)

_DEST_MODES: tuple[tuple[str, str, str], ...] = (
    ("source", "converter.dest_source", "Same folder as source"),
    ("downloads", "converter.dest_downloads", "Downloads\\GGU_VDOD\\Converted"),
    ("custom", "converter.dest_custom", "Choose custom folder..."),
)


class _FlowLayout(QLayout):
    """Lightweight wrapping flow layout for category pills."""

    def __init__(self, parent: QWidget | None = None, margin: int = 0, spacing: int = 6) -> None:
        super().__init__(parent)
        self._items = []
        self._spacing = spacing
        self.setContentsMargins(margin, margin, margin, margin)

    def addItem(self, item) -> None:
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int):
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index: int):
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    def expandingDirections(self):
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self._do_layout(QRect(0, 0, width, 0), test_only=True)

    def setGeometry(self, rect: QRect) -> None:
        super().setGeometry(rect)
        self._do_layout(rect, test_only=False)

    def sizeHint(self) -> QSize:
        return self.minimumSize()

    def minimumSize(self) -> QSize:
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        margins = self.contentsMargins()
        size += QSize(margins.left() + margins.right(), margins.top() + margins.bottom())
        return size

    def _do_layout(self, rect: QRect, *, test_only: bool) -> int:
        margins = self.contentsMargins()
        effective = rect.adjusted(margins.left(), margins.top(), -margins.right(), -margins.bottom())
        x = effective.x()
        y = effective.y()
        line_height = 0

        for item in self._items:
            widget = item.widget()
            if widget is not None and not widget.isVisibleTo(self.parentWidget()):
                continue
            hint = item.sizeHint()
            next_x = x + hint.width() + self._spacing
            if next_x - self._spacing > effective.right() + 1 and line_height > 0:
                x = effective.x()
                y += line_height + self._spacing
                next_x = x + hint.width() + self._spacing
                line_height = 0
            if not test_only:
                item.setGeometry(QRect(QPoint(x, y), hint))
            x = next_x
            line_height = max(line_height, hint.height())

        return y + line_height - rect.y() + margins.bottom()


class _ConverterDropZone(QFrame):
    """Click-and-drop file staging target with dragActive QSS property."""

    files_dropped = Signal(list)
    clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ConverterDropZone")
        self.setAcceptDrops(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumHeight(68)
        self.setMaximumHeight(82)

        row = QHBoxLayout(self)
        row.setContentsMargins(12, 8, 12, 8)
        row.setSpacing(10)

        self.icon_label = QLabel(self)
        self.icon_label.setFixedSize(26, 26)
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.icon_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.icon_label.setStyleSheet("background: transparent;")

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(2)

        self.title_label = QLabel(self)
        self.title_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.title_label.setStyleSheet("background: transparent; font-weight: 600;")

        self.sub_label = QLabel(self)
        self.sub_label.setObjectName("muted")
        self.sub_label.setWordWrap(True)
        self.sub_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        text_col.addWidget(self.title_label)
        text_col.addWidget(self.sub_label)

        row.addWidget(self.icon_label, 0, Qt.AlignmentFlag.AlignVCenter)
        row.addLayout(text_col, 1)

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
    """Single compact staged file row with .EXT pill, probe details, and remove SVG button."""

    selected_requested = Signal(str)
    remove_requested = Signal(str)

    def __init__(self, path: Path, probe: FileProbeInfo, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ConverterFileRow")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(44)
        self.path_key = os.path.normcase(os.path.abspath(str(path)))
        self.file_path = path
        self.probe = probe

        row = QHBoxLayout(self)
        row.setContentsMargins(8, 4, 6, 4)
        row.setSpacing(8)

        self.ext_pill = QLabel(f".{probe.ext or 'FILE'}", self)
        self.ext_pill.setObjectName("ConverterExtPill")
        self.ext_pill.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.ext_pill.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        info_col = QVBoxLayout()
        info_col.setContentsMargins(0, 0, 0, 0)
        info_col.setSpacing(1)

        self.name_label = QLabel(self)
        self.name_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.name_label.setStyleSheet("background: transparent; font-weight: 600;")
        self.name_label.setToolTip(str(path))

        self.meta_label = QLabel(self)
        self.meta_label.setObjectName("muted")
        self.meta_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        info_col.addWidget(self.name_label)
        info_col.addWidget(self.meta_label)

        self.remove_btn = QToolButton(self)
        self.remove_btn.setFixedSize(24, 24)
        self.remove_btn.setIconSize(QSize(13, 13))
        self.remove_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.remove_btn.setStyleSheet("QToolButton { padding: 2px; border: none; background: transparent; border-radius: 6px; }")
        self.remove_btn.clicked.connect(lambda: self.remove_requested.emit(self.path_key))

        row.addWidget(self.ext_pill, 0, Qt.AlignmentFlag.AlignVCenter)
        row.addLayout(info_col, 1)
        row.addWidget(self.remove_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.update_probe(probe)

    def update_probe(self, probe: FileProbeInfo) -> None:
        self.probe = probe
        self.ext_pill.setText(f".{probe.ext or 'FILE'}")
        fm = QFontMetrics(self.name_label.font())
        elided_name = fm.elidedText(probe.filename, Qt.TextElideMode.ElideMiddle, 230)
        self.name_label.setText(elided_name)
        meta_parts = [probe.size_text]
        if probe.summary:
            meta_parts.append(probe.summary)
        meta_text = " · ".join(p for p in meta_parts if p)
        mfm = QFontMetrics(self.meta_label.font())
        self.meta_label.setText(mfm.elidedText(meta_text, Qt.TextElideMode.ElideRight, 240))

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
    """156x88px 16:9 visual canvas rendering image, audio waveform, or 4-line text snippet."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("QuickPreviewVisual")
        self.setFixedSize(156, 88)
        self._kind = "idle"
        self._image: QImage | None = None
        self._bars: list[float] = []
        self._snippet = ""
        self._category = ""
        self._theme = None

    def set_idle(self, theme=None) -> None:
        self._kind = "idle"
        self._image = None
        self._bars = []
        self._snippet = ""
        self._category = ""
        self._theme = theme
        self.update()

    def set_preview(self, result: QuickPreviewResult, theme=None) -> None:
        self._kind = result.preview_kind or "generic"
        self._image = result.image
        self._bars = list(result.waveform_bars)
        self._snippet = result.text_snippet or ""
        self._category = result.probe.category if result.probe else ""
        self._theme = theme
        self.update()

    def refresh_theme(self, theme=None) -> None:
        self._theme = theme
        self.update()

    def _active_tokens(self):
        app = QApplication.instance()
        raw = self._theme if isinstance(self._theme, dict) else (app.property("ggu_theme") if app is not None else None)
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
                max(1, w - 6),
                max(1, h - 6),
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
            pad_x = 10.0
            pad_y = 12.0
            avail_w = max(10.0, w - pad_x * 2)
            avail_h = max(12.0, h - pad_y * 2)
            step = avail_w / max(1, len(bars))
            bar_w = max(1.8, step * 0.58)
            bar_color = QColor(tokens["accent"])
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(bar_color)
            mid_y = h / 2.0
            for idx, amp in enumerate(bars):
                bar_h = max(4.0, min(avail_h, amp * avail_h))
                bx = pad_x + idx * step + (step - bar_w) / 2.0
                by = mid_y - bar_h / 2.0
                painter.drawRoundedRect(QRectF(bx, by, bar_w, bar_h), 1.2, 1.2)
            painter.end()
            return

        if self._snippet:
            lines = [ln.rstrip() for ln in self._snippet.splitlines() if ln.strip()][:4]
            if lines:
                font = QFont(get_mono_font_family())
                font.setPointSize(max(7, app_font_tokens()["pt_sm"] - 1))
                painter.setFont(font)
                painter.setPen(QColor(tokens["text"]))
                fm = painter.fontMetrics()
                line_h = max(12, fm.height() + 1)
                y = 10
                max_w = max(20, w - 16)
                for ln in lines:
                    elided = fm.elidedText(ln, Qt.TextElideMode.ElideRight, max_w)
                    painter.drawText(8, y + fm.ascent(), elided)
                    y += line_h
                    if y > h - 6:
                        break
                painter.end()
                return

        if self._kind == "idle":
            placeholder = media_placeholder_pixmap(w - 8, h - 8, theme=resolved)
            if not placeholder.isNull():
                painter.drawPixmap(4, 4, placeholder)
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
        pm = themed_icon(icon_name, theme=resolved, color=tokens["muted"], size=28).pixmap(QSize(28, 28))
        painter.drawPixmap((w - pm.width()) // 2, (h - pm.height()) // 2, pm)
        painter.end()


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


class ConverterWorkspaceWidget(QWidget):
    """Universal File Converter Bento workspace with instant quick preview and queue."""

    staged_count_changed = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._shutting_down = False
        self._applying_theme = False
        self._graph: ConversionGraph = self._build_graph()
        self._preview_cache = QuickPreviewCache(max_entries=64)
        self._preview_pool = QThreadPool(self)
        self._preview_pool.setMaxThreadCount(2)
        self._preview_cancel_event = threading.Event()
        self._preview_seq = 0

        self._queue_manager = ConversionQueueManager(self, max_workers=2, graph=self._graph)
        self._queue_manager.job_started.connect(self._on_job_started)
        self._queue_manager.job_progress.connect(self._on_job_progress)
        self._queue_manager.job_finished.connect(self._on_job_finished)
        self._queue_manager.log_emitted.connect(self._append_log)
        self._queue_manager.queue_finished.connect(self._on_queue_finished)

        self._staged_paths: list[Path] = []
        self._staged_probes: dict[str, FileProbeInfo] = {}
        self._staged_rows: dict[str, _StagedFileRow] = {}
        self._selected_path_key: str = ""
        self._active_category: str = "All"
        self._selected_target_ext: str = "MP4"
        self._custom_output_dir: Path | None = None
        self._last_dest_mode: str = "source"
        self._paused = False
        self._active_job_id: str = ""
        self._job_rows: dict[str, int] = {}
        self._job_progress_bars: dict[str, QProgressBar] = {}
        self._jobs_by_id: dict[str, ConversionJob] = {}
        self._cat_buttons: dict[str, QPushButton] = {}
        self._format_tiles: dict[str, tuple[FormatSpec, QToolButton]] = {}
        self._tile_columns = 6
        self._log_count = 0

        self._init_ui()
        self.refresh_theme()
        self.retranslate_ui()
        self._refresh_target_grid()
        self._update_route_and_actions()

    def _build_graph(self) -> ConversionGraph:
        ffmpeg_exe = get_default_ffmpeg_path()
        return build_default_conversion_graph(ffmpeg_path=ffmpeg_exe or "")

    def _active_theme_and_tokens(self, theme=None):
        app = QApplication.instance()
        raw = theme if isinstance(theme, dict) else (app.property("ggu_theme") if app is not None else None)
        resolved = normalize_theme(raw) if isinstance(raw, dict) else None
        return resolved, theme_palette_tokens(resolved)

    def _init_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 12, 16, 12)
        outer.setSpacing(12)

        top_bento = QHBoxLayout()
        top_bento.setContentsMargins(0, 0, 0, 0)
        top_bento.setSpacing(12)

        self.input_card = self._build_input_card()
        self.target_card = self._build_target_card()
        top_bento.addWidget(self.input_card, 46)
        top_bento.addWidget(self.target_card, 54)
        outer.addLayout(top_bento, 0)

        self.bottom_card = self._build_bottom_card()
        outer.addWidget(self.bottom_card, 1)

    def _build_input_card(self) -> QFrame:
        card = QFrame(self)
        card.setObjectName("ConverterInputCard")
        card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)

        # Header
        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        hdr.setSpacing(8)
        hdr_text = QVBoxLayout()
        hdr_text.setContentsMargins(0, 0, 0, 0)
        hdr_text.setSpacing(1)
        self.input_title_lbl = QLabel(card)
        self.input_title_lbl.setObjectName("sectionTitle")
        self.input_sub_lbl = QLabel(card)
        self.input_sub_lbl.setObjectName("muted")
        hdr_text.addWidget(self.input_title_lbl)
        hdr_text.addWidget(self.input_sub_lbl)

        self.add_files_btn = QPushButton(card)
        self.add_files_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.add_files_btn.clicked.connect(self._browse_files)

        self.clear_files_btn = QPushButton(card)
        self.clear_files_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clear_files_btn.clicked.connect(self.clear_staged_files)

        hdr.addLayout(hdr_text, 1)
        hdr.addWidget(self.add_files_btn, 0)
        hdr.addWidget(self.clear_files_btn, 0)
        layout.addLayout(hdr)

        # Drop Zone
        self.drop_zone = _ConverterDropZone(card)
        self.drop_zone.files_dropped.connect(self.stage_files)
        self.drop_zone.clicked.connect(self._browse_files)
        layout.addWidget(self.drop_zone)

        # Staged Files Scroll Area
        self.staged_scroll = QScrollArea(card)
        self.staged_scroll.setWidgetResizable(True)
        self.staged_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.staged_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.staged_scroll.setMinimumHeight(86)
        self.staged_scroll.setMaximumHeight(145)
        self.staged_scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")

        self._staged_container = QWidget()
        self._staged_container.setObjectName("ConverterStagedContainer")
        self._staged_container.setStyleSheet("QWidget#ConverterStagedContainer { background: transparent; }")
        self._staged_layout = QVBoxLayout(self._staged_container)
        self._staged_layout.setContentsMargins(0, 0, 2, 0)
        self._staged_layout.setSpacing(5)

        self.empty_staged_lbl = QLabel(self._staged_container)
        self.empty_staged_lbl.setObjectName("muted")
        self.empty_staged_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_staged_lbl.setWordWrap(True)
        self._staged_layout.addWidget(self.empty_staged_lbl)
        self._staged_layout.addStretch(1)

        self.staged_scroll.setWidget(self._staged_container)
        layout.addWidget(self.staged_scroll, 1)

        # Quick Preview pinned at bottom
        self.quick_preview_box = QFrame(card)
        self.quick_preview_box.setObjectName("QuickPreviewBox")
        qp_root = QVBoxLayout(self.quick_preview_box)
        qp_root.setContentsMargins(10, 8, 10, 8)
        qp_root.setSpacing(6)

        qp_hdr = QHBoxLayout()
        qp_hdr.setContentsMargins(0, 0, 0, 0)
        qp_hdr.setSpacing(6)
        self.qp_title_lbl = QLabel(self.quick_preview_box)
        self.qp_title_lbl.setObjectName("muted")
        self.qp_latency_badge = QLabel(self.quick_preview_box)
        self.qp_latency_badge.setObjectName("QuickPreviewLatencyBadge")
        self.qp_latency_badge.setProperty("state", "idle")
        qp_hdr.addWidget(self.qp_title_lbl)
        qp_hdr.addStretch(1)
        qp_hdr.addWidget(self.qp_latency_badge)
        qp_root.addLayout(qp_hdr)

        qp_body = QHBoxLayout()
        qp_body.setContentsMargins(0, 0, 0, 0)
        qp_body.setSpacing(10)

        self.qp_visual = _QuickPreviewVisual(self.quick_preview_box)
        qp_body.addWidget(self.qp_visual, 0, Qt.AlignmentFlag.AlignVCenter)

        qp_info = QVBoxLayout()
        qp_info.setContentsMargins(0, 0, 0, 0)
        qp_info.setSpacing(4)
        self.qp_filename_lbl = QLabel(self.quick_preview_box)
        self.qp_filename_lbl.setWordWrap(True)
        self.qp_filename_lbl.setStyleSheet("background: transparent; font-weight: 600;")

        self.qp_details_lbl = QLabel(self.quick_preview_box)
        self.qp_details_lbl.setObjectName("muted")
        self.qp_details_lbl.setWordWrap(True)

        self._qp_chips_row = QHBoxLayout()
        self._qp_chips_row.setContentsMargins(0, 0, 0, 0)
        self._qp_chips_row.setSpacing(5)
        self._qp_chips: list[QLabel] = []
        for _ in range(3):
            chip = QLabel(self.quick_preview_box)
            chip.setObjectName("ConverterPreviewChip")
            chip.hide()
            self._qp_chips.append(chip)
            self._qp_chips_row.addWidget(chip)
        self._qp_chips_row.addStretch(1)

        qp_info.addWidget(self.qp_filename_lbl)
        qp_info.addWidget(self.qp_details_lbl)
        qp_info.addLayout(self._qp_chips_row)
        qp_info.addStretch(1)

        qp_body.addLayout(qp_info, 1)
        qp_root.addLayout(qp_body)
        layout.addWidget(self.quick_preview_box, 0)

        return card

    def _build_target_card(self) -> QFrame:
        card = QFrame(self)
        card.setObjectName("ConverterTargetCard")
        card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)

        # Header
        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        hdr.setSpacing(8)
        hdr_text = QVBoxLayout()
        hdr_text.setContentsMargins(0, 0, 0, 0)
        hdr_text.setSpacing(1)
        self.target_title_lbl = QLabel(card)
        self.target_title_lbl.setObjectName("sectionTitle")
        self.target_sub_lbl = QLabel(card)
        self.target_sub_lbl.setObjectName("muted")
        hdr_text.addWidget(self.target_title_lbl)
        hdr_text.addWidget(self.target_sub_lbl)

        self.formats_count_lbl = QLabel(card)
        self.formats_count_lbl.setObjectName("ConverterPreviewChip")

        hdr.addLayout(hdr_text, 1)
        hdr.addWidget(self.formats_count_lbl, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(hdr)

        # Search
        self.format_search = QLineEdit(card)
        self.format_search.setObjectName("ConverterFormatSearch")
        self.format_search.setClearButtonEnabled(True)
        self.format_search.textChanged.connect(lambda _txt: self._refresh_target_grid())
        layout.addWidget(self.format_search)

        # Category pills (wrapping flow layout so zero clipping at 1280px)
        cat_host = QWidget(card)
        cat_host.setObjectName("ConverterCatHost")
        cat_host.setStyleSheet("QWidget#ConverterCatHost { background: transparent; }")
        self._cat_flow = _FlowLayout(cat_host, margin=0, spacing=5)
        for cat_key, _loc_key, fallback in _CATEGORIES:
            btn = QPushButton(fallback, cat_host)
            btn.setObjectName("ConverterCatPill")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _checked=False, ck=cat_key: self._on_category_clicked(ck))
            self._cat_buttons[cat_key] = btn
            self._cat_flow.addWidget(btn)
        layout.addWidget(cat_host)

        # Deduplicated Format Grid (each TARGET_CATALOG entry created ONCE)
        self.format_grid_host = QWidget(card)
        self.format_grid_host.setObjectName("ConverterFormatGridHost")
        self.format_grid_host.setStyleSheet("QWidget#ConverterFormatGridHost { background: transparent; }")
        self.format_grid_layout = QGridLayout(self.format_grid_host)
        self.format_grid_layout.setContentsMargins(0, 0, 0, 0)
        self.format_grid_layout.setSpacing(6)

        for spec in TARGET_CATALOG:
            tile = QToolButton(self.format_grid_host)
            tile.setObjectName("ConverterFormatTile")
            tile.setText(f".{spec.ext}")
            tile.setCheckable(True)
            tile.setCursor(Qt.CursorShape.PointingHandCursor)
            tile.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            tile.setToolTip(f"{spec.ext} ({spec.category} - {spec.engine})\n{spec.description}")
            tile.clicked.connect(lambda _checked=False, ext=spec.ext: self._on_format_selected(ext))
            self._format_tiles[spec.ext] = (spec, tile)

        layout.addWidget(self.format_grid_host, 0)

        # Route Banner
        self.route_banner = BubbleProgressBanner(card)
        layout.addWidget(self.route_banner, 0)

        # 2-Column Options Row
        opts_row = QHBoxLayout()
        opts_row.setContentsMargins(0, 0, 0, 0)
        opts_row.setSpacing(10)

        eng_col = QVBoxLayout()
        eng_col.setContentsMargins(0, 0, 0, 0)
        eng_col.setSpacing(3)
        self.engine_route_lbl = QLabel(card)
        self.engine_route_lbl.setObjectName("muted")
        self.engine_combo = QComboBox(card)
        self.engine_combo.setObjectName("ConverterEngineCombo")
        for key, _loc_key, fallback in _ENGINE_MODES:
            self.engine_combo.addItem(fallback, key)
        self.engine_combo.currentIndexChanged.connect(self._on_engine_changed)
        eng_col.addWidget(self.engine_route_lbl)
        eng_col.addWidget(self.engine_combo)

        dest_col = QVBoxLayout()
        dest_col.setContentsMargins(0, 0, 0, 0)
        dest_col.setSpacing(3)
        self.save_dest_lbl = QLabel(card)
        self.save_dest_lbl.setObjectName("muted")
        self.dest_combo = QComboBox(card)
        self.dest_combo.setObjectName("ConverterDestCombo")
        for key, _loc_key, fallback in _DEST_MODES:
            self.dest_combo.addItem(fallback, key)
        self.dest_combo.currentIndexChanged.connect(self._on_dest_changed)
        dest_col.addWidget(self.save_dest_lbl)
        dest_col.addWidget(self.dest_combo)

        opts_row.addLayout(eng_col, 1)
        opts_row.addLayout(dest_col, 1)
        layout.addLayout(opts_row)

        layout.addStretch(1)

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

    def _build_bottom_card(self) -> QFrame:
        card = QFrame(self)
        card.setObjectName("ConverterBottomCard")
        card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(12, 8, 12, 10)
        layout.setSpacing(8)

        bar = QHBoxLayout()
        bar.setContentsMargins(0, 0, 0, 0)
        bar.setSpacing(8)

        self.bottom_tab_bar = QFrame(card)
        self.bottom_tab_bar.setObjectName("DockTabBar")
        tab_row = QHBoxLayout(self.bottom_tab_bar)
        tab_row.setContentsMargins(3, 3, 3, 3)
        tab_row.setSpacing(4)

        self.queue_tab_btn = QPushButton(self.bottom_tab_bar)
        self.queue_tab_btn.setObjectName("pillTab")
        self.queue_tab_btn.setCheckable(True)
        self.queue_tab_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.queue_tab_btn.clicked.connect(lambda: self._switch_bottom_tab(0))

        self.log_tab_btn = QPushButton(self.bottom_tab_bar)
        self.log_tab_btn.setObjectName("pillTab")
        self.log_tab_btn.setCheckable(True)
        self.log_tab_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.log_tab_btn.clicked.connect(lambda: self._switch_bottom_tab(1))

        tab_row.addWidget(self.queue_tab_btn)
        tab_row.addWidget(self.log_tab_btn)

        self.open_output_btn = QPushButton(card)
        self.open_output_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_output_btn.clicked.connect(self._open_output_folder)

        self.clear_queue_btn = QPushButton(card)
        self.clear_queue_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clear_queue_btn.clicked.connect(self.clear_queue)

        bar.addWidget(self.bottom_tab_bar, 0)
        bar.addStretch(1)
        bar.addWidget(self.open_output_btn, 0)
        bar.addWidget(self.clear_queue_btn, 0)
        layout.addLayout(bar)

        self.bottom_stack = QStackedWidget(card)

        # Page 0: Conversion Queue Table + Empty hint
        queue_page = QWidget(self.bottom_stack)
        qp_layout = QVBoxLayout(queue_page)
        qp_layout.setContentsMargins(0, 0, 0, 0)
        qp_layout.setSpacing(4)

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

        self.queue_empty_lbl = QLabel(queue_page)
        self.queue_empty_lbl.setObjectName("muted")
        self.queue_empty_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)

        qp_layout.addWidget(self.queue_table, 1)
        qp_layout.addWidget(self.queue_empty_lbl, 0)

        # Page 1: Engine Log Box
        self.log_box = QPlainTextEdit(self.bottom_stack)
        self.log_box.setObjectName("ConverterLogBox")
        self.log_box.setReadOnly(True)

        self.bottom_stack.addWidget(queue_page)
        self.bottom_stack.addWidget(self.log_box)
        layout.addWidget(self.bottom_stack, 1)

        self._switch_bottom_tab(0)
        return card

    def _switch_bottom_tab(self, index: int) -> None:
        idx = 1 if int(index) == 1 else 0
        self.bottom_stack.setCurrentIndex(idx)
        for tab_idx, btn in ((0, self.queue_tab_btn), (1, self.log_tab_btn)):
            active = tab_idx == idx
            btn.setChecked(active)
            btn.setProperty("active", "true" if active else "false")
            btn.style().unpolish(btn)
            btn.style().polish(btn)

    def _on_category_clicked(self, category: str) -> None:
        self._active_category = category
        self._sync_category_pills()
        self._refresh_target_grid()

    def _sync_category_pills(self) -> None:
        for cat_key, btn in self._cat_buttons.items():
            active = cat_key == self._active_category
            btn.setChecked(active)
            btn.setProperty("active", "true" if active else "false")
            btn.style().unpolish(btn)
            btn.style().polish(btn)

    def _on_format_selected(self, ext: str) -> None:
        self._selected_target_ext = normalize_ext(ext) or "MP4"
        self._sync_format_tile_selection()
        self._update_route_and_actions()

    def _sync_format_tile_selection(self) -> None:
        for ext, (_spec, tile) in self._format_tiles.items():
            selected = ext == self._selected_target_ext
            tile.setChecked(selected)
            tile.setProperty("selected", "true" if selected else "false")
            tile.style().unpolish(tile)
            tile.style().polish(tile)

    def _refresh_target_grid(self) -> None:
        query = self.format_search.text().strip().lower()
        active_cat = self._active_category
        prefer_engine = self._current_prefer_engine()

        active_src_ext = ""
        if self._selected_path_key and self._selected_path_key in self._staged_probes:
            active_src_ext = self._staged_probes[self._selected_path_key].ext
        reachable_for_active: set[str] | None = None
        if active_src_ext:
            reachable_for_active = self._graph.reachable_targets(
                active_src_ext,
                prefer_engine=prefer_engine,
            )

        while self.format_grid_layout.count():
            self.format_grid_layout.takeAt(0)

        visible_count = 0
        cols = max(4, min(8, self._tile_columns))
        for spec, tile in self._format_tiles.values():
            cat_match = active_cat == "All" or spec.category == active_cat
            text_match = (
                not query
                or query in spec.ext.lower()
                or query in spec.category.lower()
                or query in spec.engine.lower()
                or query in spec.description.lower()
            )
            matches = cat_match and text_match
            tile.setVisible(matches)
            if reachable_for_active is not None:
                tile.setEnabled(spec.ext in reachable_for_active)
            else:
                tile.setEnabled(True)

            if matches:
                row = visible_count // cols
                col = visible_count % cols
                self.format_grid_layout.addWidget(tile, row, col)
                visible_count += 1

        self.formats_count_lbl.setText(
            t("converter.formats_count", "{count} formats", count=visible_count)
        )

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        grid_w = self.format_grid_host.width() if hasattr(self, "format_grid_host") else 0
        if grid_w > 0:
            new_cols = max(4, min(8, grid_w // 80))
            if new_cols != self._tile_columns:
                self._tile_columns = new_cols
                self._refresh_target_grid()

    def _browse_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(
            self,
            t("converter.browse_btn", "Browse Files..."),
            "",
            "All Files (*.*)",
        )
        if files:
            self.stage_files([Path(f) for f in files])

    def stage_files(self, paths: list[Path | str]) -> None:
        """Stage one or more local files, probe metadata, and preview the latest selection."""
        existing = {
            os.path.normcase(os.path.abspath(str(p))) for p in self._staged_paths
        }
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
            self._staged_paths.append(p)
            self._staged_probes[key] = probe
            self._add_staged_row(p, probe)
            added_keys.append(key)

        if added_keys:
            self._sync_staged_empty_state()
            self.staged_count_changed.emit(len(self._staged_paths))
            target_key = added_keys[0] if not self._selected_path_key else added_keys[-1]
            self.select_staged_file(target_key)

    def _add_staged_row(self, path: Path, probe: FileProbeInfo) -> None:
        row = _StagedFileRow(path, probe, self._staged_container)
        row.selected_requested.connect(self.select_staged_file)
        row.remove_requested.connect(self.remove_staged_file)
        _, tokens = self._active_theme_and_tokens()
        resolved, _ = self._active_theme_and_tokens()
        row.remove_btn.setIcon(themed_icon("close", theme=resolved, color=tokens["muted"], size=13))
        insert_idx = max(0, self._staged_layout.count() - 1)
        self._staged_layout.insertWidget(insert_idx, row)
        self._staged_rows[row.path_key] = row

    def remove_staged_file(self, path_key: str) -> None:
        """Remove a single staged file by normalized key."""
        self._staged_paths = [
            p for p in self._staged_paths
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
                self._reset_quick_preview()
        self._sync_staged_empty_state()
        self._refresh_target_grid()
        self._update_route_and_actions()
        self.staged_count_changed.emit(len(self._staged_paths))

    def clear_staged_files(self) -> None:
        """Remove all staged input files and reset quick preview."""
        for row in list(self._staged_rows.values()):
            self._staged_layout.removeWidget(row)
            row.deleteLater()
        self._staged_rows.clear()
        self._staged_paths.clear()
        self._staged_probes.clear()
        self._selected_path_key = ""
        self._sync_staged_empty_state()
        self._reset_quick_preview()
        self._refresh_target_grid()
        self._update_route_and_actions()
        self.staged_count_changed.emit(0)

    def _sync_staged_empty_state(self) -> None:
        has_files = bool(self._staged_paths)
        self.empty_staged_lbl.setVisible(not has_files)
        self.clear_files_btn.setEnabled(has_files)

    def select_staged_file(self, path_key: str) -> None:
        """Select a staged file, trigger instant QuickPreviewCache/runnable, and update route."""
        self._selected_path_key = path_key
        for key, row in self._staged_rows.items():
            row.set_selected(key == path_key)

        probe = self._staged_probes.get(path_key)
        if probe is None:
            return

        self._refresh_target_grid()
        self._update_route_and_actions()
        self._trigger_quick_preview(probe.path)

    def _reset_quick_preview(self) -> None:
        self._preview_seq += 1
        resolved, _ = self._active_theme_and_tokens()
        self.qp_visual.set_idle(theme=resolved)
        self.qp_latency_badge.setText(t("converter.qp_idle", "Idle"))
        self.qp_latency_badge.setProperty("state", "idle")
        self.qp_latency_badge.style().unpolish(self.qp_latency_badge)
        self.qp_latency_badge.style().polish(self.qp_latency_badge)
        self.qp_filename_lbl.setText(
            t("converter.qp_placeholder", "Select or drop any file to inspect an instant preview.")
        )
        self.qp_details_lbl.setText("")
        for chip in self._qp_chips:
            chip.hide()

    def _trigger_quick_preview(self, path: Path) -> None:
        self._preview_seq += 1
        seq = self._preview_seq
        cache_key = QuickPreviewCache.make_key(path)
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

        runnable = QuickPreviewRunnable(
            path,
            cache=self._preview_cache,
            max_size=(312, 176),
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
        if probe is not None and key in self._staged_rows:
            self._staged_probes[key] = probe
            self._staged_rows[key].update_probe(probe)
            if key == self._selected_path_key:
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

        if probe is not None:
            fm = QFontMetrics(self.qp_filename_lbl.font())
            self.qp_filename_lbl.setText(
                fm.elidedText(probe.filename, Qt.TextElideMode.ElideMiddle, 220)
            )
            detail_parts = [probe.size_text]
            if probe.summary:
                detail_parts.append(probe.summary)
            self.qp_details_lbl.setText(" · ".join(p for p in detail_parts if p))

            chip_values = [probe.ext, probe.category]
            if probe.codec:
                chip_values.append(probe.codec.upper())
            elif probe.width and probe.height:
                chip_values.append(f"{probe.width}x{probe.height}")
            for idx, chip in enumerate(self._qp_chips):
                if idx < len(chip_values) and chip_values[idx]:
                    chip.setText(chip_values[idx])
                    chip.show()
                else:
                    chip.hide()

    def _on_preview_failed(self, seq: int, path_str: str, err: str) -> None:
        if self._shutting_down or seq != self._preview_seq or not _is_qt_valid(self):
            return
        self.qp_details_lbl.setText(err)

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
                self.dest_combo.setToolTip(str(self._custom_output_dir))
            else:
                idx = self.dest_combo.findData(self._last_dest_mode)
                if idx >= 0:
                    self.dest_combo.blockSignals(True)
                    self.dest_combo.setCurrentIndex(idx)
                    self.dest_combo.blockSignals(False)
        else:
            self._last_dest_mode = mode
            self.dest_combo.setToolTip("")

    def _active_route(self) -> tuple[ConversionRoute | None, str, bool]:
        """Return (route, active_src_ext, unreachable) for the current selection."""
        if not self._staged_paths:
            return None, "", False
        probe = self._staged_probes.get(self._selected_path_key)
        if probe is None:
            first_key = os.path.normcase(os.path.abspath(str(self._staged_paths[0])))
            probe = self._staged_probes.get(first_key)
        if probe is None:
            return None, "", False
        route = self._graph.find_route(
            probe.ext,
            self._selected_target_ext,
            prefer_engine=self._current_prefer_engine(),
        )
        return route, probe.ext, route is None

    def _update_route_and_actions(self) -> None:
        route, src_ext, unreachable = self._active_route()
        if not self._queue_manager.is_running():
            self.route_banner.set_route(
                route,
                src_ext=src_ext,
                dst_ext=self._selected_target_ext,
                unreachable=unreachable,
            )
            if unreachable:
                self.route_banner.set_state("unreachable")
            elif self.route_banner._state == "unreachable":
                self.route_banner.set_state("idle")

        count = len(self._staged_paths)
        dst_ext = self._selected_target_ext
        if count <= 0:
            self.convert_btn.setText(t("converter.convert_btn_empty", "Drop a file to convert"))
            self.convert_btn.setEnabled(False)
        else:
            if count == 1:
                label = t(
                    "converter.convert_btn_single",
                    "Convert 1 File to .{ext}",
                    ext=dst_ext,
                )
            else:
                label = t(
                    "converter.convert_btn_plural",
                    "Convert {count} Files to .{ext}",
                    count=count,
                    ext=dst_ext,
                )
            self.convert_btn.setText(label)
            prefer_engine = self._current_prefer_engine()
            any_routable = any(
                self._graph.find_route(
                    self._staged_probes[os.path.normcase(os.path.abspath(str(p)))].ext,
                    dst_ext,
                    prefer_engine=prefer_engine,
                )
                is not None
                for p in self._staged_paths
                if os.path.normcase(os.path.abspath(str(p))) in self._staged_probes
            )
            self.convert_btn.setEnabled(any_routable and not self._queue_manager.is_running())

    def start_conversion(self) -> list[ConversionJob]:
        """Queue and start conversions for all staged files to the selected target format."""
        if not self._staged_paths or self._queue_manager.is_running():
            return []

        prefer_engine = self._current_prefer_engine()
        dest_mode = self._current_dest_mode()
        dst_ext = self._selected_target_ext
        jobs: list[ConversionJob] = []

        for src_path in self._staged_paths:
            key = os.path.normcase(os.path.abspath(str(src_path)))
            probe = self._staged_probes.get(key)
            src_ext = probe.ext if probe is not None else normalize_ext(src_path.suffix)
            route = self._graph.find_route(src_ext, dst_ext, prefer_engine=prefer_engine)
            if route is None:
                self._append_log(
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
            )
            jobs.append(job)

        if not jobs:
            return []

        self._paused = False
        self._active_job_id = jobs[0].job_id
        for job in jobs:
            self._append_job_row(job)

        self.route_banner.set_route(
            jobs[0].route,
            src_ext=jobs[0].src_ext,
            dst_ext=jobs[0].dst_ext,
        )
        self.route_banner.set_progress(0.0)
        self.route_banner.set_state("running")
        self.route_banner.set_running(True)

        self.pause_btn.setEnabled(True)
        self.pause_btn.setText(t("converter.pause", "Pause"))
        self.cancel_btn.setEnabled(True)
        self.convert_btn.setEnabled(False)

        self._queue_manager.start_jobs(jobs, graph=self._graph, prefer_engine=prefer_engine)
        self._update_bottom_tab_counts()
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

        file_item = QTableWidgetItem(job.src_path.name)
        file_item.setToolTip(str(job.src_path))
        self.queue_table.setItem(row_idx, 1, file_item)

        route_text = (
            " / ".join(job.route.hops)
            if job.route and job.route.hops
            else f"{job.src_ext} / {job.dst_ext}"
        )
        route_item = QTableWidgetItem(route_text)
        self.queue_table.setItem(row_idx, 2, route_item)

        status_item = QTableWidgetItem(self._localized_status("queued"))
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
        reveal_btn.clicked.connect(lambda _c=False, jid=job.job_id: self._reveal_job_output(jid))
        self.queue_table.setCellWidget(row_idx, 5, reveal_btn)
        self.queue_empty_lbl.hide()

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
            )
        row_idx = self._job_rows.get(job_id)
        if row_idx is not None and row_idx < self.queue_table.rowCount():
            item = self.queue_table.item(row_idx, 3)
            if item is not None:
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
                    item.setText(self._localized_status("paused"))
                elif detail == "Queued":
                    item.setText(self._localized_status("queued"))
                else:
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
                status_item.setText(self._localized_status(status))
                _, tokens = self._active_theme_and_tokens()
                if status == "completed":
                    status_item.setForeground(QColor(tokens["success"]))
                elif status == "failed":
                    status_item.setForeground(QColor(tokens["danger"]))
                    status_item.setToolTip(payload)
                elif status == "cancelled":
                    status_item.setForeground(QColor(tokens["warn"]))

            pbar = self._job_progress_bars.get(job_id)
            if pbar is not None and _is_qt_valid(pbar):
                if success:
                    pbar.setValue(100)

            reveal_btn = self.queue_table.cellWidget(row_idx, 5)
            if isinstance(reveal_btn, QPushButton):
                reveal_btn.setEnabled(bool(success and job is not None and job.dst_path.exists()))

        if success and job is not None:
            self._append_log(f"[Done] {job.src_path.name} -> {job.dst_path.name} ({job.elapsed_sec:.2f}s)")

    def _on_queue_finished(self) -> None:
        if self._shutting_down or not _is_qt_valid(self):
            return
        self._paused = False
        self.pause_btn.setEnabled(False)
        self.pause_btn.setText(t("converter.pause", "Pause"))
        self.cancel_btn.setEnabled(False)

        jobs = list(self._jobs_by_id.values())
        if any(j.status == "completed" for j in jobs) and not any(j.status == "failed" for j in jobs):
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
            # Keep active rows only
            keep = False
            for jid, r_idx in self._job_rows.items():
                if r_idx == row_idx and jid in active_ids:
                    keep = True
                    break
            if not keep:
                self.queue_table.removeRow(row_idx)

        # Rebuild index maps cleanly
        new_rows: dict[str, int] = {}
        new_bars: dict[str, QProgressBar] = {}
        new_jobs: dict[str, ConversionJob] = {}
        if not active_ids:
            self._job_rows.clear()
            self._job_progress_bars.clear()
            self._jobs_by_id.clear()
            self.queue_empty_lbl.show()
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
        self.log_box.appendPlainText(str(msg))
        self._log_count += 1
        self._update_bottom_tab_counts()

    def _update_bottom_tab_counts(self) -> None:
        q_count = self.queue_table.rowCount()
        self.queue_tab_btn.setText(
            t("converter.tab_queue", "Conversion Queue ({count})", count=q_count)
        )
        self.log_tab_btn.setText(
            t("converter.tab_log", "Engine Log ({count})", count=self._log_count)
        )

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event is not None and event.type() in (
            QEvent.Type.PaletteChange,
            QEvent.Type.ApplicationPaletteChange,
        ):
            self.refresh_theme()

    def refresh_theme(self, theme=None) -> None:
        """Synchronize icons, palettes, combo popups, and child widget themes."""
        if getattr(self, "_applying_theme", False) or not _is_qt_valid(self):
            return
        self._applying_theme = True
        try:
            resolved, tokens = self._active_theme_and_tokens(theme)

            self.add_files_btn.setIcon(themed_icon("folder", theme=resolved, color=tokens["text"], size=16))
            self.clear_files_btn.setIcon(themed_icon("trash", theme=resolved, color=tokens["text"], size=16))
            self.drop_zone.icon_label.setPixmap(
                themed_icon("convert", theme=resolved, color=tokens["accent"], size=22).pixmap(QSize(22, 22))
            )
            self.convert_btn.setIcon(
                themed_icon("convert", theme=resolved, color=tokens["accent_fg"], size=16)
            )
            self.pause_btn.setIcon(themed_icon("pause", theme=resolved, color=tokens["text"], size=15))
            self.cancel_btn.setIcon(themed_icon("cancel", theme=resolved, color=tokens["text"], size=15))
            self.open_output_btn.setIcon(
                themed_icon("folder", theme=resolved, color=tokens["text"], size=15)
            )
            self.clear_queue_btn.setIcon(
                themed_icon("trash", theme=resolved, color=tokens["text"], size=15)
            )

            for row in self._staged_rows.values():
                if _is_qt_valid(row):
                    row.remove_btn.setIcon(
                        themed_icon("close", theme=resolved, color=tokens["muted"], size=13)
                    )

            for row_idx in range(self.queue_table.rowCount()):
                reveal_btn = self.queue_table.cellWidget(row_idx, 5)
                if isinstance(reveal_btn, QPushButton):
                    reveal_btn.setIcon(
                        themed_icon("external_link", theme=resolved, color=tokens["text"], size=13)
                    )

            self.route_banner.refresh_theme(resolved)
            self.qp_visual.refresh_theme(resolved)
            sync_widget_tree_palettes(self, resolved)
        finally:
            self._applying_theme = False

    def retranslate_ui(self) -> None:
        """Retranslate all Converter workspace strings using active locale."""
        if not _is_qt_valid(self):
            return
        self.input_title_lbl.setText(t("converter.input_title", "Input Files"))
        self.input_sub_lbl.setText(
            t("converter.input_sub", "Auto-detected via FFprobe & magic bytes")
        )
        self.add_files_btn.setText(t("converter.add_files", "+ Add"))
        self.clear_files_btn.setText(t("converter.clear", "Clear"))
        self.drop_zone.title_label.setText(
            t("converter.drop_title", "Drop files here or click to browse")
        )
        self.drop_zone.sub_label.setText(
            t(
                "converter.drop_sub",
                "Video, audio, images, documents, data & archives — batch supported",
            )
        )
        self.empty_staged_lbl.setText(
            t("converter.empty_staged", "No files staged. Drop files above or click + Add.")
        )
        self.qp_title_lbl.setText(t("converter.quick_preview", "Quick Preview"))
        if not self._selected_path_key:
            self.qp_latency_badge.setText(t("converter.qp_idle", "Idle"))
            self.qp_filename_lbl.setText(
                t(
                    "converter.qp_placeholder",
                    "Select or drop any file to inspect an instant preview.",
                )
            )

        self.target_title_lbl.setText(t("converter.convert_to", "Convert To"))
        self.target_sub_lbl.setText(
            t(
                "converter.convert_sub",
                "Deduplicated formats · optimal multi-hop engine auto-selected",
            )
        )
        self.format_search.setPlaceholderText(
            t(
                "converter.search_placeholder",
                "Search target format (e.g. gif, mp4, webp, flac, pdf, svg)...",
            )
        )
        for cat_key, loc_key, fallback in _CATEGORIES:
            btn = self._cat_buttons.get(cat_key)
            if btn is not None:
                btn.setText(t(loc_key, fallback))

        self.engine_route_lbl.setText(t("converter.engine_route", "Engine route"))
        for idx, (_key, loc_key, fallback) in enumerate(_ENGINE_MODES):
            if idx < self.engine_combo.count():
                self.engine_combo.setItemText(idx, t(loc_key, fallback))

        self.save_dest_lbl.setText(t("converter.save_dest", "Save destination"))
        for idx, (_key, loc_key, fallback) in enumerate(_DEST_MODES):
            if idx < self.dest_combo.count():
                self.dest_combo.setItemText(idx, t(loc_key, fallback))

        self.pause_btn.setText(
            t("converter.resume", "Resume") if self._paused else t("converter.pause", "Pause")
        )
        self.cancel_btn.setText(t("converter.cancel", "Cancel"))
        self.open_output_btn.setText(
            t("converter.open_output_folder", "Open Output Folder")
        )
        self.clear_queue_btn.setText(t("converter.clear_queue", "Clear Queue"))
        self.queue_empty_lbl.setText(
            t(
                "converter.queue_empty",
                "Select a target format above and click Convert to run the multi-hop pipeline.",
            )
        )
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

        self._update_bottom_tab_counts()
        self.route_banner.retranslate_ui()
        self._refresh_target_grid()
        self._update_route_and_actions()

    def shutdown(self) -> None:
        """Stop preview/conversion pools and banner timer cleanly on app close."""
        self._shutting_down = True
        self._preview_cancel_event.set()
        self.route_banner.shutdown()
        self._preview_pool.waitForDone(1500)
        if self._queue_manager.is_running():
            self._queue_manager.cancel_all()
            self._queue_manager.wait_for_done(2500)
        self._preview_cache.clear()


__all__ = ["ConverterWorkspaceWidget"]
