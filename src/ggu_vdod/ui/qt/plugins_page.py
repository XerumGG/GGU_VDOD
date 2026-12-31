"""Windhawk-inspired PluginsPage UI and compact Storage & Dependencies panel."""

from __future__ import annotations

import logging
from pathlib import Path
import threading
from typing import Any

from PySide6.QtCore import QEvent, QPoint, QRect, QSize, Qt, QThread, QUrl, Signal
from PySide6.QtGui import (
    QAction,
    QDesktopServices,
    QFontMetrics,
    QPainter,
    QPixmap,
    QTextLayout,
    QTextOption,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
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
    QStyle,
    QStyleOptionButton,
    QStylePainter,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid as _is_qt_valid

from ...core.deps.manager import DependencyManager
from ...core.plugins.host import PluginHost
from ...core.plugins.models import (
    InstalledPluginRecord,
    PluginCancelledError,
    PluginError,
    PluginInstallProgress,
    PluginManifest,
)
from ...services.i18n import i18n, t
from .controls import AnimatedToggleSwitch
from .icons import render_svg_pixmap, themed_icon
from .theme import (
    is_applying_theme,
    normalize_theme,
    sync_widget_tree_palettes,
    theme_palette_tokens,
)
from .widgets import detach_running_worker

logger = logging.getLogger(__name__)

_PLUGIN_ICON_ALIASES: dict[str, str] = {
    "downloader": "download",
    "ameba.downloader": "download",
    "images": "images",
    "ameba.images": "images",
    "converter": "convert",
    "ameba.converter": "convert",
    "pdf_toolkit": "file_text",
    "ameba.pdf_toolkit": "file_text",
    "lossless_cutter": "cut",
    "ameba.lossless_cutter": "cut",
    "gif_studio": "film",
    "ameba.gif_studio": "film",
    "ggu_vpn": "shield",
    "ameba.ggu_vpn": "shield",
    "file_viewer": "preview",
    "ameba.file_viewer": "preview",
}

_CAPABILITY_KEYS: dict[str, tuple[str, str]] = {
    "filesystem": ("plugins.cap_filesystem", "Filesystem"),
    "network": ("plugins.cap_network", "Network"),
    "subprocess": ("plugins.cap_subprocess", "Subprocess"),
    "global_hotkey": ("plugins.cap_global_hotkey", "Global Hotkey"),
    "elevated_helper": ("plugins.cap_elevated_helper", "Elevated Helper"),
}

_SURFACE_KEYS: dict[str, tuple[str, str]] = {
    "workspace_tab": ("plugins.surface_workspace_tab", "Workspace Tab"),
    "background_service": ("plugins.surface_background_service", "Background Service"),
    "extension": ("plugins.surface_extension", "Extension"),
}

_STAGE_KEYS: dict[str, tuple[str, str]] = {
    "resolving": ("plugins.stage_resolving", "Resolving..."),
    "downloading_plugin": ("plugins.stage_downloading_plugin", "Downloading plugin..."),
    "verifying_plugin": ("plugins.stage_verifying_plugin", "Verifying checksum..."),
    "downloading_deps": ("plugins.stage_downloading_deps", "Downloading dependencies..."),
    "activating": ("plugins.stage_activating", "Activating..."),
    "ready": ("plugins.stage_ready", "Installed"),
    "cancelled": ("plugins.stage_cancelled", "Cancelled"),
    "failed": ("plugins.stage_failed", "Install failed"),
}

_CATEGORY_KEYS: dict[str, tuple[str, str]] = {
    "media": ("plugins.cat_media", "Media"),
    "documents": ("plugins.cat_documents", "Documents"),
    "network": ("plugins.cat_network", "Network"),
    "tools": ("plugins.cat_tools", "Tools"),
    "utilities": ("plugins.cat_utilities", "Utilities"),
    "general": ("plugins.cat_general", "General"),
}


def format_bytes_human(num_bytes: int | float) -> str:
    """Format byte counts concisely for cards and storage tables."""
    val = max(0.0, float(num_bytes or 0))
    if val < 1024:
        return f"{int(val)} B"
    if val < 1024 * 1024:
        return f"{val / 1024.0:.1f} KB"
    if val < 1024 * 1024 * 1024:
        mb = val / (1024.0 * 1024.0)
        return f"{mb:.0f} MB" if mb >= 10.0 else f"{mb:.1f} MB"
    return f"{val / (1024.0 * 1024.0 * 1024.0):.2f} GB"


def _active_theme_and_tokens(theme=None):
    if isinstance(theme, dict):
        resolved = normalize_theme(theme)
    else:
        app = QApplication.instance()
        raw = app.property("ggu_theme") if app is not None else None
        resolved = normalize_theme(raw) if isinstance(raw, dict) else normalize_theme(None)
    return resolved, theme_palette_tokens(resolved)


def _current_lang_code() -> str:
    try:
        lang = i18n.get_active_language()
        if lang and lang != "Auto":
            return str(lang).lower()
    except Exception:
        pass
    return "en"


def _localized_manifest_field(manifest: PluginManifest, field: str) -> str:
    lang = _current_lang_code()
    if manifest.i18n:
        loc_map = manifest.i18n.get(lang) or manifest.i18n.get(lang.split("-")[0])
        if isinstance(loc_map, dict) and loc_map.get(field):
            return str(loc_map[field])
        en_map = manifest.i18n.get("en")
        if isinstance(en_map, dict) and en_map.get(field):
            return str(en_map[field])
    return str(getattr(manifest, field, "") or "")


def _surface_label(surface: str) -> str:
    key, fallback = _SURFACE_KEYS.get(surface, ("", surface.replace("_", " ").title()))
    return t(key, fallback) if key else fallback


def _capability_label(capability: str) -> str:
    norm = str(capability or "").strip().lower()
    key, fallback = _CAPABILITY_KEYS.get(norm, ("", norm.replace("_", " ").title()))
    return t(key, fallback) if key else fallback


def _stage_label(stage: str) -> str:
    key, fallback = _STAGE_KEYS.get(stage, ("", stage.replace("_", " ").title()))
    return t(key, fallback) if key else fallback


def _category_label(category: str) -> str:
    norm = str(category or "").strip().lower() or "general"
    entry = _CATEGORY_KEYS.get(norm)
    if entry is not None:
        return t(entry[0], entry[1])
    return norm.replace("_", " ").title() or t("plugins.cat_general", "General")


def _format_progress_stage(progress: PluginInstallProgress | None) -> str:
    if progress is None:
        return _stage_label("resolving")
    stage_txt = _stage_label(progress.stage)
    if progress.stage == "downloading_deps" and progress.dep_progress is not None:
        return f"{stage_txt} ({progress.dep_progress.dep_id})"
    return stage_txt


def _compute_progress_pct(progress: PluginInstallProgress | None) -> float | None:
    """Return 0..100 progress percentage, or None when indeterminate."""
    if progress is None:
        return None
    if progress.total_bytes > 0 and progress.downloaded_bytes >= 0:
        return max(0.0, min(100.0, 100.0 * progress.downloaded_bytes / progress.total_bytes))
    if progress.stage == "ready":
        return 100.0
    if progress.stage in ("verifying_plugin", "activating"):
        return 92.0
    return None


def _compute_installed_size_bytes(
    manifest: PluginManifest,
    record: InstalledPluginRecord | None,
) -> int:
    """Compute installed plugin size on disk (falling back to manifest.size_bytes)."""
    if record is not None and record.install_path:
        root = Path(record.install_path)
        if root.is_dir():
            total = 0
            try:
                for path in root.rglob("*"):
                    if path.is_file() and not path.is_symlink():
                        try:
                            total += path.stat().st_size
                        except OSError:
                            continue
                if total > 0:
                    return total
            except OSError:
                pass
    return max(0, int(manifest.size_bytes or 0))


def _resolve_plugin_icon_pixmap(
    manifest: PluginManifest,
    record: InstalledPluginRecord | None,
    *,
    plugin_dir: Path | None = None,
    theme=None,
    color: str | None = None,
    size: int = 24,
) -> QPixmap:
    """Render a plugin's 24x24 (or custom size) SVG icon with theme-aware fallback."""
    icon_ref = str(manifest.icon or "").strip()
    # 1. Try installed or local bundled plugin SVG if present
    search_roots: list[Path] = []
    if record is not None and record.install_path:
        search_roots.append(Path(record.install_path))
    if plugin_dir is not None:
        search_roots.append(Path(plugin_dir))

    if icon_ref:
        for base_root in search_roots:
            try:
                root = base_root.resolve()
                candidate = (root / icon_ref).resolve()
                if candidate.is_relative_to(root) and candidate.is_file() and candidate.suffix.lower() == ".svg":
                    from PySide6.QtCore import QByteArray
                    from PySide6.QtSvg import QSvgRenderer

                    raw = candidate.read_text(encoding="utf-8")
                    _resolved_theme, tokens = _active_theme_and_tokens(theme)
                    effective_color = color or tokens["text"]
                    rendered = raw.replace("currentColor", effective_color)
                    renderer = QSvgRenderer(QByteArray(rendered.encode("utf-8")))
                    if renderer.isValid():
                        pm = QPixmap(size, size)
                        pm.fill(Qt.GlobalColor.transparent)
                        painter = QPainter(pm)
                        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                        renderer.render(painter)
                        painter.end()
                        if not pm.isNull():
                            return pm
            except Exception:
                pass

    # 2. Try bundled icon or alias in assets/branding/svg/icons/
    stem = Path(icon_ref).stem.lower() if icon_ref else ""
    candidates = []
    if stem and stem != "icon":
        candidates.append(stem)
        alias = _PLUGIN_ICON_ALIASES.get(stem)
        if alias and alias not in candidates:
            candidates.append(alias)
    id_alias = _PLUGIN_ICON_ALIASES.get(manifest.id)
    if id_alias and id_alias not in candidates:
        candidates.append(id_alias)
    candidates.append("puzzle")

    for name in candidates:
        pm = render_svg_pixmap(f"svg/icons/{name}.svg", size, size, theme=theme, color=color)
        if not pm.isNull():
            return pm

    fallback = QPixmap(size, size)
    fallback.fill(Qt.GlobalColor.transparent)
    return fallback


class _SingleLineElidedLabel(QLabel):
    """Single-line label that elides overflow without expanding minimumSizeHint."""

    def __init__(self, text: str = "", parent=None):
        super().__init__(text, parent)
        self._full_text = str(text or "")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(0)

    def setText(self, text: str) -> None:
        self._full_text = str(text or "")
        super().setText(self._full_text)
        self.setToolTip(self._full_text)
        self.update()

    def minimumSizeHint(self) -> QSize:
        hint = super().minimumSizeHint()
        return QSize(0, max(16, hint.height()))

    def sizeHint(self) -> QSize:
        hint = super().sizeHint()
        return QSize(min(hint.width(), 220), max(16, hint.height()))

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setFont(self.font())
        painter.setPen(self.palette().color(self.foregroundRole()))
        rect = self.contentsRect()
        avail_w = max(8, rect.width())
        fm = QFontMetrics(self.font())
        is_rtl = self.layoutDirection() == Qt.LayoutDirection.RightToLeft
        elided = fm.elidedText(self._full_text, Qt.TextElideMode.ElideRight, avail_w)
        align = (Qt.AlignmentFlag.AlignRight if is_rtl else Qt.AlignmentFlag.AlignLeft) | Qt.AlignmentFlag.AlignVCenter
        painter.drawText(rect, int(align), elided)


class _ElidedLinkButton(QPushButton):
    """Flat link button that elides long URLs visually without pushing parent card width."""

    def __init__(self, text: str = "", parent=None):
        super().__init__(text, parent)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(0)

    def minimumSizeHint(self) -> QSize:
        hint = super().minimumSizeHint()
        return QSize(0, max(20, hint.height()))

    def sizeHint(self) -> QSize:
        hint = super().sizeHint()
        return QSize(min(hint.width(), 280), max(20, hint.height()))

    def paintEvent(self, event):
        painter = QStylePainter(self)
        opt = QStyleOptionButton()
        self.initStyleOption(opt)
        icon_extra = (self.iconSize().width() + 8) if not self.icon().isNull() else 0
        avail_w = max(24, self.contentsRect().width() - icon_extra - 4)
        opt.text = QFontMetrics(self.font()).elidedText(
            self.text(), Qt.TextElideMode.ElideMiddle, avail_w
        )
        painter.drawControl(QStyle.ControlElement.CE_PushButton, opt)


class _FlowLayout(QLayout):
    """Wrapping flow layout for capability pills with RTL mirroring support."""

    def __init__(self, parent=None, margin: int = 0, spacing: int = 6):
        super().__init__(parent)
        self.setContentsMargins(margin, margin, margin, margin)
        self._spacing = max(0, int(spacing))
        self._items: list = []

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
        return self._do_layout(QRect(0, 0, max(1, width), 0), test_only=True)

    def setGeometry(self, rect: QRect) -> None:
        super().setGeometry(rect)
        self._do_layout(rect, test_only=False)

    def sizeHint(self) -> QSize:
        return self.minimumSize()

    def minimumSize(self) -> QSize:
        size = QSize(0, 0)
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        m = self.contentsMargins()
        size += QSize(m.left() + m.right(), m.top() + m.bottom())
        return size

    def _do_layout(self, rect: QRect, test_only: bool) -> int:
        m = self.contentsMargins()
        eff = rect.adjusted(m.left(), m.top(), -m.right(), -m.bottom())
        if eff.width() <= 0:
            eff.setWidth(200)
        is_rtl = (
            self.parentWidget() is not None
            and self.parentWidget().layoutDirection() == Qt.LayoutDirection.RightToLeft
        )
        rows: list[list[tuple[object, QSize]]] = []
        cur_row: list[tuple[object, QSize]] = []
        cur_w = 0
        for item in self._items:
            sz = item.sizeHint()
            next_w = sz.width() if not cur_row else cur_w + self._spacing + sz.width()
            if cur_row and next_w > eff.width():
                rows.append(cur_row)
                cur_row = [(item, sz)]
                cur_w = sz.width()
            else:
                cur_row.append((item, sz))
                cur_w = next_w
        if cur_row:
            rows.append(cur_row)

        y = eff.y()
        for row in rows:
            row_h = max(sz.height() for _, sz in row)
            if not test_only:
                if is_rtl:
                    x = eff.right() + 1
                    for item, sz in row:
                        x -= sz.width()
                        item.setGeometry(QRect(QPoint(x, y), sz))
                        x -= self._spacing
                else:
                    x = eff.x()
                    for item, sz in row:
                        item.setGeometry(QRect(QPoint(x, y), sz))
                        x += sz.width() + self._spacing
            y += row_h + self._spacing
        total_h = (y - self._spacing - rect.y() + m.bottom()) if rows else (m.top() + m.bottom())
        return max(0, total_h)


class _TwoLineElidedLabel(QLabel):
    """Multi-line label clamped to exactly 2 lines with trailing ellipsis and RTL support."""

    def __init__(self, text: str = "", parent=None):
        super().__init__(text, parent)
        self._full_text = self._normalize(text)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(0)
        self._update_fixed_height()

    @staticmethod
    def _normalize(text: str) -> str:
        return " ".join(str(text or "").splitlines()).strip()

    def setText(self, text: str) -> None:
        self._full_text = self._normalize(text)
        super().setText(self._full_text)
        self.setToolTip(self._full_text)
        self._update_fixed_height()
        self.update()

    def fullText(self) -> str:
        return self._full_text

    def minimumSizeHint(self) -> QSize:
        return QSize(0, self.height())

    def sizeHint(self) -> QSize:
        return QSize(200, self.height())

    def _update_fixed_height(self) -> None:
        fm = QFontMetrics(self.font())
        line_h = max(14, fm.lineSpacing())
        self.setFixedHeight(line_h * 2 + 2)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event is not None and event.type() == QEvent.Type.FontChange:
            self._update_fixed_height()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setFont(self.font())
        painter.setPen(self.palette().color(self.foregroundRole()))
        rect = self.contentsRect()
        avail_w = max(20, rect.width())
        fm = QFontMetrics(self.font())
        line_h = fm.lineSpacing()

        is_rtl = self.layoutDirection() == Qt.LayoutDirection.RightToLeft
        align = (Qt.AlignmentFlag.AlignRight if is_rtl else Qt.AlignmentFlag.AlignLeft) | Qt.AlignmentFlag.AlignTop

        layout = QTextLayout(self._full_text, self.font())
        opt = QTextOption()
        opt.setTextDirection(self.layoutDirection())
        opt.setAlignment(align)
        layout.setTextOption(opt)
        layout.beginLayout()
        line1 = layout.createLine()
        lines: list[str] = []
        if line1.isValid():
            line1.setLineWidth(avail_w)
            start1 = line1.textStart()
            len1 = line1.textLength()
            lines.append(self._full_text[start1 : start1 + len1].strip())
            rest = self._full_text[start1 + len1 :].strip()
            if rest:
                elided_second = fm.elidedText(rest, Qt.TextElideMode.ElideRight, avail_w)
                lines.append(elided_second)
        layout.endLayout()

        y = rect.y()
        for line_text in lines[:2]:
            painter.drawText(rect.x(), y, avail_w, line_h, int(align), line_text)
            y += line_h


class PluginInstallWorker(QThread):
    """Background worker executing PluginHost.install() off the Qt UI thread."""

    progress_updated = Signal(str, object)
    install_succeeded = Signal(str, object)
    install_cancelled = Signal(str)
    install_failed = Signal(str, str)

    def __init__(
        self,
        plugin_host: PluginHost,
        plugin_id: str,
        *,
        auto_enable: bool = True,
        parent=None,
    ):
        super().__init__(parent)
        self._host = plugin_host
        self._plugin_id = plugin_id
        self._auto_enable = bool(auto_enable)
        self._cancel_event = threading.Event()

    @property
    def plugin_id(self) -> str:
        return self._plugin_id

    def cancel(self) -> None:
        self._cancel_event.set()

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def run(self) -> None:
        def _on_progress(prog: PluginInstallProgress) -> None:
            self.progress_updated.emit(self._plugin_id, prog)

        try:
            record = self._host.install(
                self._plugin_id,
                progress_cb=_on_progress,
                cancel_event=self._cancel_event,
                auto_enable=self._auto_enable,
            )
            if self._cancel_event.is_set():
                self.install_cancelled.emit(self._plugin_id)
                return
            self.install_succeeded.emit(self._plugin_id, record)
        except PluginCancelledError:
            self.install_cancelled.emit(self._plugin_id)
        except Exception as exc:
            self.install_failed.emit(self._plugin_id, str(exc))


class RemovePluginDialog(QDialog):
    """Themed confirmation dialog for plugin removal with optional unused-dep cleanup."""

    def __init__(self, plugin_name: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle(t("plugins.remove_dialog_title", "Remove Plugin"))
        self.setModal(True)
        self.setMinimumWidth(380)

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 18)
        root.setSpacing(14)

        self.message_label = QLabel(
            t("plugins.remove_dialog_body", "Remove {name}? You can reinstall it later from Explore.").format(
                name=plugin_name
            ),
            self,
        )
        self.message_label.setWordWrap(True)
        root.addWidget(self.message_label)

        self.remove_deps_check = QCheckBox(
            t("plugins.remove_unused_deps", "Also remove unused dependencies"),
            self,
        )
        self.remove_deps_check.setChecked(True)
        root.addWidget(self.remove_deps_check)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.cancel_btn = QPushButton(t("plugins.btn_cancel", "Cancel"), self)
        self.cancel_btn.clicked.connect(self.reject)
        self.confirm_btn = QPushButton(t("plugins.btn_remove", "Remove"), self)
        self.confirm_btn.setObjectName("PluginDangerBtn")
        self.confirm_btn.clicked.connect(self.accept)
        btn_row.addWidget(self.cancel_btn)
        btn_row.addWidget(self.confirm_btn)
        root.addLayout(btn_row)

        active_theme, _ = _active_theme_and_tokens()
        sync_widget_tree_palettes(self, active_theme)

    def remove_unused_deps(self) -> bool:
        return bool(self.remove_deps_check.isChecked())


class PluginCard(QFrame):
    """Windhawk-style plugin card supporting both Installed (Home) and Explore modes."""

    details_requested = Signal(str)
    install_requested = Signal(str)
    cancel_install_requested = Signal(str)
    remove_requested = Signal(str)
    toggle_requested = Signal(str, bool)

    def __init__(self, mode: str, parent=None):
        super().__init__(parent)
        self.setObjectName("PluginCard")
        self._mode = mode  # "installed" | "explore"
        self._plugin_id = ""
        self._manifest: PluginManifest | None = None
        self._record: InstalledPluginRecord | None = None
        self._net_size_bytes: int = 0
        self._is_installed: bool = False
        self._installing: bool = False
        self._syncing_toggle: bool = False

        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(250)
        self._init_ui()

    @property
    def plugin_id(self) -> str:
        return self._plugin_id

    @property
    def manifest(self) -> PluginManifest | None:
        return self._manifest

    @property
    def record(self) -> InstalledPluginRecord | None:
        return self._record

    @property
    def net_size_bytes(self) -> int:
        return self._net_size_bytes

    def _init_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 12)
        root.setSpacing(8)

        # Header row: 24x24 icon + title + top-right pill
        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(10)

        self.icon_label = QLabel(self)
        self.icon_label.setFixedSize(24, 24)
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        header_row.addWidget(self.icon_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self.title_label = _SingleLineElidedLabel("", self)
        self.title_label.setObjectName("PluginCardTitle")
        header_row.addWidget(self.title_label, 1, Qt.AlignmentFlag.AlignVCenter)

        self.status_pill = QLabel(self)
        self.status_pill.setObjectName("PluginPill")
        self.status_pill.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        header_row.addWidget(self.status_pill, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(header_row)

        # Metadata line: Category · Surface · Version / Net size
        self.meta_label = _SingleLineElidedLabel("", self)
        self.meta_label.setObjectName("PluginCardMeta")
        root.addWidget(self.meta_label)

        # 2-line elided description
        self.desc_label = _TwoLineElidedLabel("", self)
        self.desc_label.setObjectName("PluginCardDesc")
        root.addWidget(self.desc_label)

        # Footer stack: index 0 = normal actions, index 1 = inline install progress
        self.footer_stack = QStackedWidget(self)
        self.footer_stack.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        # Normal footer
        normal_page = QWidget(self.footer_stack)
        normal_page.setStyleSheet("background: transparent;")
        normal_row = QHBoxLayout(normal_page)
        normal_row.setContentsMargins(0, 4, 0, 0)
        normal_row.setSpacing(8)

        self.details_btn = QPushButton(t("plugins.btn_details", "Details"), normal_page)
        self.details_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.details_btn.setIconSize(QSize(14, 14))
        self.details_btn.clicked.connect(lambda: self.details_requested.emit(self._plugin_id))
        normal_row.addWidget(self.details_btn)

        self.remove_btn = QPushButton(t("plugins.btn_remove", "Remove"), normal_page)
        self.remove_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.remove_btn.setIconSize(QSize(14, 14))
        self.remove_btn.clicked.connect(lambda: self.remove_requested.emit(self._plugin_id))
        normal_row.addWidget(self.remove_btn)

        normal_row.addStretch(1)

        self.enable_toggle = AnimatedToggleSwitch("", normal_page)
        self.enable_toggle.toggled.connect(self._on_toggle_changed)
        normal_row.addWidget(self.enable_toggle)

        self.install_btn = QPushButton(t("plugins.btn_install", "Install"), normal_page)
        self.install_btn.setObjectName("primary")
        self.install_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.install_btn.clicked.connect(lambda: self.install_requested.emit(self._plugin_id))
        normal_row.addWidget(self.install_btn)

        self.footer_stack.addWidget(normal_page)

        # Inline progress footer (Explore installing state)
        progress_page = QWidget(self.footer_stack)
        progress_page.setStyleSheet("background: transparent;")
        prog_row = QHBoxLayout(progress_page)
        prog_row.setContentsMargins(0, 4, 0, 0)
        prog_row.setSpacing(8)

        prog_col = QVBoxLayout()
        prog_col.setContentsMargins(0, 0, 0, 0)
        prog_col.setSpacing(4)
        self.install_stage_label = QLabel("", progress_page)
        self.install_stage_label.setObjectName("PluginCardMeta")
        self.install_progress = QProgressBar(progress_page)
        self.install_progress.setObjectName("PluginInstallProgress")
        self.install_progress.setRange(0, 100)
        self.install_progress.setValue(0)
        self.install_progress.setTextVisible(False)
        prog_col.addWidget(self.install_stage_label)
        prog_col.addWidget(self.install_progress)
        prog_row.addLayout(prog_col, 1)

        self.cancel_install_btn = QPushButton(t("plugins.btn_cancel", "Cancel"), progress_page)
        self.cancel_install_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_install_btn.clicked.connect(lambda: self.cancel_install_requested.emit(self._plugin_id))
        prog_row.addWidget(self.cancel_install_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.footer_stack.addWidget(progress_page)
        root.addWidget(self.footer_stack)

        # Mode visibility defaults
        is_installed_mode = self._mode == "installed"
        self.enable_toggle.setVisible(is_installed_mode)
        self.remove_btn.setVisible(is_installed_mode)
        self.install_btn.setVisible(not is_installed_mode)

    def _on_toggle_changed(self, checked: bool) -> None:
        if self._syncing_toggle or not self._plugin_id:
            return
        self.toggle_requested.emit(self._plugin_id, bool(checked))

    def _set_pill(self, text: str, kind: str) -> None:
        self.status_pill.setText(text)
        if self.status_pill.property("pillKind") != kind:
            self.status_pill.setProperty("pillKind", kind)
            style = self.status_pill.style()
            if style is not None:
                style.unpolish(self.status_pill)
                style.polish(self.status_pill)

    def bind(
        self,
        manifest: PluginManifest,
        *,
        record: InstalledPluginRecord | None = None,
        plugin_dir: Path | None = None,
        is_installed: bool = False,
        net_size_bytes: int = 0,
        theme=None,
    ) -> None:
        self._plugin_id = manifest.id
        self._manifest = manifest
        self._record = record
        self._plugin_dir = plugin_dir
        self._is_installed = bool(is_installed or record is not None)
        self._net_size_bytes = max(0, int(net_size_bytes or 0))

        title = _localized_manifest_field(manifest, "name")
        desc = _localized_manifest_field(manifest, "description")
        self.title_label.setText(title)
        self.title_label.setToolTip(title)
        self.desc_label.setText(desc)

        cat = _category_label(manifest.category)
        surf = _surface_label(manifest.surface)

        if self._mode == "installed":
            ver = record.version if record is not None else manifest.version
            self.meta_label.setText(f"{cat} \u00b7 {surf} \u00b7 v{ver}")

            is_builtin = bool(manifest.builtin or (record is not None and record.builtin))
            if record is not None and record.last_error:
                self._set_pill(t("plugins.pill_error", "Error"), "danger")
            elif is_builtin:
                self._set_pill(t("plugins.pill_builtin", "Built-in"), "builtin")
            elif manifest.tier == "official":
                self._set_pill(t("plugins.pill_official", "Official"), "official")
            else:
                self._set_pill(t("plugins.pill_community", "Community"), "community")

            self.remove_btn.setVisible(not is_builtin)
            self.remove_btn.setEnabled(not is_builtin)
            self.enable_toggle.setVisible(True)
            self.install_btn.setVisible(False)
            self._syncing_toggle = True
            try:
                self.enable_toggle.setChecked(bool(record.enabled) if record is not None else False)
            finally:
                self._syncing_toggle = False
        else:
            if manifest.builtin:
                size_text = t("plugins.size_builtin", "Built-in")
            elif self._net_size_bytes == 0:
                size_text = t("plugins.size_deps_ready", "Deps ready")
            else:
                size_text = f"~{format_bytes_human(self._net_size_bytes)}"
            self.meta_label.setText(f"{cat} \u00b7 {surf} \u00b7 {size_text}")

            if self._is_installed:
                self._set_pill(t("plugins.pill_installed", "Installed"), "installed")
            elif manifest.tier == "official":
                self._set_pill(t("plugins.pill_official", "Official"), "official")
            else:
                self._set_pill(t("plugins.pill_community", "Community"), "community")

            self.remove_btn.setVisible(False)
            self.enable_toggle.setVisible(False)
            self.install_btn.setVisible(True)
            self.install_btn.setEnabled(not self._is_installed and not self._installing)
            self.install_btn.setText(
                t("plugins.btn_installed", "Installed")
                if self._is_installed
                else t("plugins.btn_install", "Install")
            )

        self.details_btn.setText(t("plugins.btn_details", "Details"))
        self.remove_btn.setText(t("plugins.btn_remove", "Remove"))
        self.cancel_install_btn.setText(t("plugins.btn_cancel", "Cancel"))
        self.refresh_theme(theme)

    def set_installing(self, installing: bool, progress: PluginInstallProgress | None = None) -> None:
        self._installing = bool(installing)
        if installing:
            self.footer_stack.setCurrentIndex(1)
            self.update_install_progress(progress)
        else:
            self.footer_stack.setCurrentIndex(0)
            self.install_progress.setRange(0, 100)
            self.install_progress.setValue(0)
            self.install_stage_label.setText("")
            if self._mode == "explore":
                self.install_btn.setEnabled(not self._is_installed)

    def update_install_progress(self, progress: PluginInstallProgress | None) -> None:
        self.install_stage_label.setText(_format_progress_stage(progress))
        pct = _compute_progress_pct(progress)
        if pct is not None:
            self.install_progress.setRange(0, 100)
            self.install_progress.setValue(int(round(pct)))
        else:
            self.install_progress.setRange(0, 0)

    def refresh_theme(self, theme=None) -> None:
        resolved_theme, tokens = _active_theme_and_tokens(theme)
        if self._manifest is not None:
            pm = _resolve_plugin_icon_pixmap(
                self._manifest,
                self._record,
                plugin_dir=getattr(self, "_plugin_dir", None),
                theme=resolved_theme,
                color=tokens["text"],
                size=24,
            )
            self.icon_label.setPixmap(pm)
        self.details_btn.setIcon(themed_icon("info", theme=resolved_theme, color=tokens["text"], size=14))
        self.remove_btn.setIcon(themed_icon("trash", theme=resolved_theme, color=tokens["text"], size=14))
        self.enable_toggle.update()


class PluginsPage(QWidget):
    """Windhawk-inspired Installed + Explore + Details plugin workspace."""

    install_status_changed = Signal(str, float, bool)
    active_installs_changed = Signal(int)
    plugins_mutated = Signal()

    def __init__(
        self,
        plugin_host: PluginHost,
        dep_manager: DependencyManager,
        parent=None,
    ):
        super().__init__(parent)
        self.setObjectName("PluginsPage")
        self._host = plugin_host
        self._deps = dep_manager
        self._active_tab: str = "installed"  # "installed" | "explore"
        self._current_details_id: str | None = None
        self._installed_cards: dict[str, PluginCard] = {}
        self._explore_cards: dict[str, PluginCard] = {}
        self._install_workers: dict[str, PluginInstallWorker] = {}
        self._last_progress: dict[str, PluginInstallProgress] = {}
        self._last_install_errors: dict[str, str] = {}
        self._grid_columns: int = 2
        self._applying_theme = False
        self._i18n_connected = False
        self._syncing_details_toggle = False
        self._details_trace_expanded = False

        self._init_ui()
        self.refresh_data()
        self.refresh_theme()
        self.retranslate_ui()

        try:
            i18n.language_changed.connect(self.retranslate_ui)
            self._i18n_connected = True
        except Exception:
            pass
        self.destroyed.connect(self._disconnect_i18n)

    def _disconnect_i18n(self, *_args) -> None:
        if not getattr(self, "_i18n_connected", False):
            return
        self._i18n_connected = False
        try:
            i18n.language_changed.disconnect(self.retranslate_ui)
        except (RuntimeError, TypeError):
            pass

    @property
    def active_tab(self) -> str:
        return self._active_tab

    @property
    def current_details_plugin_id(self) -> str | None:
        return self._current_details_id

    @property
    def installed_cards(self) -> dict[str, PluginCard]:
        return self._installed_cards

    @property
    def explore_cards(self) -> dict[str, PluginCard]:
        return self._explore_cards

    def active_install_count(self) -> int:
        return len(self._install_workers)

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------

    def _init_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 14, 14, 14)
        outer.setSpacing(12)

        self.view_stack = QStackedWidget(self)
        outer.addWidget(self.view_stack, 1)

        # Page 0: Main Grid View
        self._grid_view = QWidget(self.view_stack)
        self._grid_view.setStyleSheet("background: transparent;")
        grid_root = QVBoxLayout(self._grid_view)
        grid_root.setContentsMargins(0, 0, 0, 0)
        grid_root.setSpacing(12)

        # Header Bar
        self.header_bar = QFrame(self._grid_view)
        self.header_bar.setObjectName("PluginsHeaderBar")
        header_vbox = QVBoxLayout(self.header_bar)
        header_vbox.setContentsMargins(14, 12, 14, 12)
        header_vbox.setSpacing(10)

        # Row 1: Segmented top tabs (Installed / Explore) + Sideload Folder icon button
        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(10)

        self.tab_bar_frame = QFrame(self.header_bar)
        self.tab_bar_frame.setObjectName("PluginsTabBar")
        tab_bar_layout = QHBoxLayout(self.tab_bar_frame)
        tab_bar_layout.setContentsMargins(3, 3, 3, 3)
        tab_bar_layout.setSpacing(4)

        self.installed_tab_btn = QPushButton(self.tab_bar_frame)
        self.installed_tab_btn.setObjectName("pillTab")
        self.installed_tab_btn.setCheckable(True)
        self.installed_tab_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.installed_tab_btn.clicked.connect(lambda: self.set_active_tab("installed"))

        self.explore_tab_btn = QPushButton(self.tab_bar_frame)
        self.explore_tab_btn.setObjectName("pillTab")
        self.explore_tab_btn.setCheckable(True)
        self.explore_tab_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.explore_tab_btn.clicked.connect(lambda: self.set_active_tab("explore"))

        tab_bar_layout.addWidget(self.installed_tab_btn)
        tab_bar_layout.addWidget(self.explore_tab_btn)
        top_row.addWidget(self.tab_bar_frame, 0)
        top_row.addStretch(1)

        self.sideload_btn = QToolButton(self.header_bar)
        self.sideload_btn.setObjectName("SideloadFolderBtn")
        self.sideload_btn.setAutoRaise(True)
        self.sideload_btn.setFixedSize(32, 32)
        self.sideload_btn.setIconSize(QSize(18, 18))
        self.sideload_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.sideload_btn.clicked.connect(self._on_sideload_clicked)
        top_row.addWidget(self.sideload_btn, 0)
        header_vbox.addLayout(top_row)

        # Row 2: Search input + Category + Surface + Sort
        filter_row = QHBoxLayout()
        filter_row.setContentsMargins(0, 0, 0, 0)
        filter_row.setSpacing(8)

        self.search_input = QLineEdit(self.header_bar)
        self.search_input.setObjectName("PluginsSearchInput")
        self.search_input.setClearButtonEnabled(True)
        self._search_icon_action = QAction(self.search_input)
        self.search_input.addAction(self._search_icon_action, QLineEdit.ActionPosition.LeadingPosition)
        self.search_input.textChanged.connect(self._apply_filters_and_layout)
        filter_row.addWidget(self.search_input, 2)

        self.category_combo = QComboBox(self.header_bar)
        self.category_combo.setObjectName("PluginsCategoryCombo")
        self.category_combo.setMinimumWidth(130)
        self.category_combo.currentIndexChanged.connect(self._apply_filters_and_layout)
        filter_row.addWidget(self.category_combo, 0)

        self.surface_combo = QComboBox(self.header_bar)
        self.surface_combo.setObjectName("PluginsSurfaceCombo")
        self.surface_combo.setMinimumWidth(150)
        self.surface_combo.currentIndexChanged.connect(self._apply_filters_and_layout)
        filter_row.addWidget(self.surface_combo, 0)

        self.sort_combo = QComboBox(self.header_bar)
        self.sort_combo.setObjectName("PluginsSortCombo")
        self.sort_combo.setMinimumWidth(145)
        self.sort_combo.currentIndexChanged.connect(self._apply_filters_and_layout)
        filter_row.addWidget(self.sort_combo, 0)

        header_vbox.addLayout(filter_row)
        grid_root.addWidget(self.header_bar, 0)

        # Status feedback banner (sideload / remove / error)
        self.feedback_label = QLabel("", self._grid_view)
        self.feedback_label.setObjectName("muted")
        self.feedback_label.setWordWrap(True)
        self.feedback_label.setVisible(False)
        grid_root.addWidget(self.feedback_label, 0)

        # Responsive Scrollable Card Grid
        self.scroll_area = QScrollArea(self._grid_view)
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)

        self._grid_container = QWidget(self.scroll_area)
        self._grid_container.setStyleSheet("background: transparent;")
        self._grid_outer = QVBoxLayout(self._grid_container)
        self._grid_outer.setContentsMargins(0, 0, 4, 0)
        self._grid_outer.setSpacing(12)

        self._grid_layout = QGridLayout()
        self._grid_layout.setContentsMargins(0, 0, 0, 0)
        self._grid_layout.setHorizontalSpacing(12)
        self._grid_layout.setVerticalSpacing(12)
        self._grid_outer.addLayout(self._grid_layout)

        self.empty_state_label = QLabel("", self._grid_container)
        self.empty_state_label.setObjectName("muted")
        self.empty_state_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_state_label.setMinimumHeight(120)
        self.empty_state_label.setVisible(False)
        self._grid_outer.addWidget(self.empty_state_label)

        self._grid_outer.addStretch(1)
        self.scroll_area.setWidget(self._grid_container)
        grid_root.addWidget(self.scroll_area, 1)

        self.view_stack.addWidget(self._grid_view)

        # Page 1: Details Sub-View
        self._details_view = self._build_details_view()
        self.view_stack.addWidget(self._details_view)
        self.view_stack.setCurrentIndex(0)

    def _build_details_view(self) -> QWidget:
        wrapper = QWidget(self.view_stack)
        wrapper.setStyleSheet("background: transparent;")
        root = QVBoxLayout(wrapper)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(12)

        # Top navigation bar
        nav_row = QHBoxLayout()
        nav_row.setContentsMargins(0, 0, 0, 0)
        nav_row.setSpacing(8)
        self.back_btn = QPushButton(t("plugins.btn_back", "Back"), wrapper)
        self.back_btn.setObjectName("PluginsBackBtn")
        self.back_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.back_btn.setIconSize(QSize(16, 16))
        self.back_btn.clicked.connect(self.show_grid)
        nav_row.addWidget(self.back_btn, 0)
        nav_row.addStretch(1)
        root.addLayout(nav_row)

        # Scrollable details body
        details_scroll = QScrollArea(wrapper)
        details_scroll.setWidgetResizable(True)
        details_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        details_scroll.setFrameShape(QFrame.Shape.NoFrame)

        body = QWidget(details_scroll)
        body.setStyleSheet("background: transparent;")
        body_vbox = QVBoxLayout(body)
        body_vbox.setContentsMargins(0, 0, 4, 0)
        body_vbox.setSpacing(12)

        # Hero Card
        hero = QFrame(body)
        hero.setObjectName("PluginDetailsCard")
        hero_vbox = QVBoxLayout(hero)
        hero_vbox.setContentsMargins(16, 16, 16, 16)
        hero_vbox.setSpacing(12)

        hero_top = QHBoxLayout()
        hero_top.setSpacing(12)
        self.details_icon_label = QLabel(hero)
        self.details_icon_label.setFixedSize(32, 32)
        self.details_icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        hero_top.addWidget(self.details_icon_label, 0, Qt.AlignmentFlag.AlignTop)

        hero_title_col = QVBoxLayout()
        hero_title_col.setSpacing(4)
        title_pill_row = QHBoxLayout()
        title_pill_row.setSpacing(8)
        self.details_title_label = QLabel("", hero)
        self.details_title_label.setObjectName("sectionTitle")
        self.details_title_label.setWordWrap(True)
        self.details_title_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        self.details_tier_pill = QLabel("", hero)
        self.details_tier_pill.setObjectName("PluginPill")
        self.details_tier_pill.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        title_pill_row.addWidget(self.details_title_label, 1)
        title_pill_row.addWidget(self.details_tier_pill, 0, Qt.AlignmentFlag.AlignTop)
        hero_title_col.addLayout(title_pill_row)

        self.details_meta_label = QLabel("", hero)
        self.details_meta_label.setObjectName("PluginCardMeta")
        self.details_meta_label.setWordWrap(True)
        hero_title_col.addWidget(self.details_meta_label)

        self.details_repo_btn = _ElidedLinkButton("", hero)
        self.details_repo_btn.setObjectName("PluginsRepoBtn")
        self.details_repo_btn.setFlat(True)
        self.details_repo_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.details_repo_btn.clicked.connect(self._open_details_repo)
        hero_title_col.addWidget(self.details_repo_btn)

        hero_top.addLayout(hero_title_col, 1)

        # Right-side action controls
        actions_col = QHBoxLayout()
        actions_col.setSpacing(8)
        self.details_toggle = AnimatedToggleSwitch("", hero)
        self.details_toggle.toggled.connect(self._on_details_toggle_changed)
        actions_col.addWidget(self.details_toggle)

        self.details_remove_btn = QPushButton(t("plugins.btn_remove", "Remove"), hero)
        self.details_remove_btn.setObjectName("PluginDangerBtn")
        self.details_remove_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.details_remove_btn.clicked.connect(self._on_details_remove_clicked)
        actions_col.addWidget(self.details_remove_btn)

        self.details_install_btn = QPushButton(t("plugins.btn_install", "Install"), hero)
        self.details_install_btn.setObjectName("primary")
        self.details_install_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.details_install_btn.clicked.connect(self._on_details_install_clicked)
        actions_col.addWidget(self.details_install_btn)

        self.details_cancel_btn = QPushButton(t("plugins.btn_cancel", "Cancel"), hero)
        self.details_cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.details_cancel_btn.clicked.connect(self._on_details_cancel_clicked)
        self.details_cancel_btn.setVisible(False)
        actions_col.addWidget(self.details_cancel_btn)

        hero_top.addLayout(actions_col, 0)
        hero_vbox.addLayout(hero_top)

        # Inline details install progress bar
        self.details_progress_row = QWidget(hero)
        self.details_progress_row.setStyleSheet("background: transparent;")
        dpr_layout = QVBoxLayout(self.details_progress_row)
        dpr_layout.setContentsMargins(0, 0, 0, 0)
        dpr_layout.setSpacing(4)
        self.details_progress_label = QLabel("", self.details_progress_row)
        self.details_progress_label.setObjectName("PluginCardMeta")
        self.details_progress_bar = QProgressBar(self.details_progress_row)
        self.details_progress_bar.setObjectName("PluginInstallProgress")
        self.details_progress_bar.setRange(0, 100)
        self.details_progress_bar.setTextVisible(False)
        dpr_layout.addWidget(self.details_progress_label)
        dpr_layout.addWidget(self.details_progress_bar)
        self.details_progress_row.setVisible(False)
        hero_vbox.addWidget(self.details_progress_row)

        body_vbox.addWidget(hero)

        # Error Banner (hidden unless record.last_error is non-empty)
        self.details_error_banner = QFrame(body)
        self.details_error_banner.setObjectName("PluginErrorBanner")
        err_vbox = QVBoxLayout(self.details_error_banner)
        err_vbox.setContentsMargins(14, 12, 14, 12)
        err_vbox.setSpacing(8)

        err_hdr = QHBoxLayout()
        err_hdr.setSpacing(8)
        self.details_error_icon = QLabel(self.details_error_banner)
        self.details_error_icon.setFixedSize(18, 18)
        self.details_error_title = QLabel(t("plugins.details_error_title", "Plugin Error"), self.details_error_banner)
        self.details_error_title.setObjectName("PluginErrorTitle")
        self.details_error_toggle_btn = QPushButton(
            t("plugins.details_show_traceback", "Show details"), self.details_error_banner
        )
        self.details_error_toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.details_error_toggle_btn.clicked.connect(self._toggle_details_error_trace)
        err_hdr.addWidget(self.details_error_icon)
        err_hdr.addWidget(self.details_error_title, 1)
        err_hdr.addWidget(self.details_error_toggle_btn)
        err_vbox.addLayout(err_hdr)

        self.details_error_summary = QLabel("", self.details_error_banner)
        self.details_error_summary.setWordWrap(True)
        err_vbox.addWidget(self.details_error_summary)

        self.details_error_trace = QPlainTextEdit(self.details_error_banner)
        self.details_error_trace.setObjectName("PluginErrorTrace")
        self.details_error_trace.setReadOnly(True)
        self.details_error_trace.setMaximumHeight(160)
        self.details_error_trace.setVisible(False)
        err_vbox.addWidget(self.details_error_trace)

        self.details_error_banner.setVisible(False)
        body_vbox.addWidget(self.details_error_banner)

        # Description Card
        desc_card = QFrame(body)
        desc_card.setObjectName("PluginDetailsCard")
        desc_vbox = QVBoxLayout(desc_card)
        desc_vbox.setContentsMargins(16, 14, 16, 14)
        desc_vbox.setSpacing(6)
        self.details_desc_heading = QLabel(t("plugins.details_description", "Description"), desc_card)
        self.details_desc_heading.setObjectName("sectionTitle")
        self.details_desc_body = QLabel("", desc_card)
        self.details_desc_body.setWordWrap(True)
        desc_vbox.addWidget(self.details_desc_heading)
        desc_vbox.addWidget(self.details_desc_body)
        body_vbox.addWidget(desc_card)

        # Capabilities Card
        cap_card = QFrame(body)
        cap_card.setObjectName("PluginDetailsCard")
        cap_vbox = QVBoxLayout(cap_card)
        cap_vbox.setContentsMargins(16, 14, 16, 14)
        cap_vbox.setSpacing(8)
        cap_hdr = QHBoxLayout()
        cap_hdr.setSpacing(6)
        self.details_cap_icon = QLabel(cap_card)
        self.details_cap_icon.setFixedSize(16, 16)
        self.details_cap_heading = QLabel(t("plugins.details_capabilities", "Capabilities"), cap_card)
        self.details_cap_heading.setObjectName("sectionTitle")
        cap_hdr.addWidget(self.details_cap_icon)
        cap_hdr.addWidget(self.details_cap_heading, 1)
        cap_vbox.addLayout(cap_hdr)

        self.details_caps_container = QWidget(cap_card)
        self.details_caps_container.setStyleSheet("background: transparent;")
        self.details_caps_layout = _FlowLayout(self.details_caps_container, margin=0, spacing=6)
        cap_vbox.addWidget(self.details_caps_container)
        body_vbox.addWidget(cap_card)

        # Dependencies Breakdown Card (read-only)
        deps_card = QFrame(body)
        deps_card.setObjectName("PluginDetailsCard")
        deps_vbox = QVBoxLayout(deps_card)
        deps_vbox.setContentsMargins(16, 14, 16, 14)
        deps_vbox.setSpacing(8)
        deps_hdr = QHBoxLayout()
        deps_hdr.setSpacing(6)
        self.details_deps_icon = QLabel(deps_card)
        self.details_deps_icon.setFixedSize(16, 16)
        self.details_deps_heading = QLabel(t("plugins.details_dependencies", "Dependencies"), deps_card)
        self.details_deps_heading.setObjectName("sectionTitle")
        deps_hdr.addWidget(self.details_deps_icon)
        deps_hdr.addWidget(self.details_deps_heading, 1)
        deps_vbox.addLayout(deps_hdr)

        self.details_deps_container = QWidget(deps_card)
        self.details_deps_container.setStyleSheet("background: transparent;")
        self.details_deps_layout = QVBoxLayout(self.details_deps_container)
        self.details_deps_layout.setContentsMargins(0, 0, 0, 0)
        self.details_deps_layout.setSpacing(6)
        deps_vbox.addWidget(self.details_deps_container)
        body_vbox.addWidget(deps_card)

        body_vbox.addStretch(1)
        details_scroll.setWidget(body)
        root.addWidget(details_scroll, 1)
        return wrapper

    # ------------------------------------------------------------------
    # Data Sync & Card Caching
    # ------------------------------------------------------------------

    def set_active_tab(self, tab: str) -> None:
        target = "explore" if tab == "explore" else "installed"
        self._active_tab = target
        self._sync_tab_buttons()
        self.view_stack.setCurrentIndex(0)
        self._current_details_id = None
        self._apply_filters_and_layout()

    def _sync_tab_buttons(self) -> None:
        installed_active = self._active_tab == "installed"
        for btn, active in (
            (self.installed_tab_btn, installed_active),
            (self.explore_tab_btn, not installed_active),
        ):
            btn.setChecked(active)
            btn.setProperty("active", "true" if active else "false")
            style = btn.style()
            if style is not None:
                style.unpolish(btn)
                style.polish(btn)

    def _populate_filter_combos(self, manifests: list[PluginManifest]) -> None:
        prev_cat = self.category_combo.currentData()
        prev_surf = self.surface_combo.currentData()
        prev_sort = self.sort_combo.currentData()

        categories = sorted({str(m.category).strip().lower() for m in manifests if m.category})

        self.category_combo.blockSignals(True)
        try:
            self.category_combo.clear()
            self.category_combo.addItem(t("plugins.filter_all_categories", "All Categories"), "")
            for cat in categories:
                self.category_combo.addItem(_category_label(cat), cat)
            idx = self.category_combo.findData(prev_cat)
            self.category_combo.setCurrentIndex(idx if idx >= 0 else 0)
        finally:
            self.category_combo.blockSignals(False)

        self.surface_combo.blockSignals(True)
        try:
            self.surface_combo.clear()
            self.surface_combo.addItem(t("plugins.filter_all_surfaces", "All Surfaces"), "")
            self.surface_combo.addItem(_surface_label("workspace_tab"), "workspace_tab")
            self.surface_combo.addItem(_surface_label("background_service"), "background_service")
            self.surface_combo.addItem(_surface_label("extension"), "extension")
            idx = self.surface_combo.findData(prev_surf)
            self.surface_combo.setCurrentIndex(idx if idx >= 0 else 0)
        finally:
            self.surface_combo.blockSignals(False)

        self.sort_combo.blockSignals(True)
        try:
            self.sort_combo.clear()
            self.sort_combo.addItem(t("plugins.sort_name", "Sort: Name"), "name")
            self.sort_combo.addItem(t("plugins.sort_size", "Sort: Size"), "size")
            self.sort_combo.addItem(t("plugins.sort_official_first", "Sort: Official First"), "official_first")
            idx = self.sort_combo.findData(prev_sort)
            self.sort_combo.setCurrentIndex(idx if idx >= 0 else 0)
        finally:
            self.sort_combo.blockSignals(False)

    def _create_card(self, mode: str) -> PluginCard:
        card = PluginCard(mode, self._grid_container)
        card.details_requested.connect(self.open_details)
        card.install_requested.connect(self.start_install)
        card.cancel_install_requested.connect(self.cancel_install)
        card.remove_requested.connect(self.request_remove_plugin)
        card.toggle_requested.connect(self._on_card_toggle_requested)
        return card

    def refresh_data(self) -> None:
        """Synchronize cached Installed & Explore cards from PluginHost."""
        installed_records = self._host.list_installed()
        installed_by_id = {rec.id: rec for rec in installed_records}
        explore_manifests = self._host.list_explore(include_installed=True)

        resolved_theme, _ = _active_theme_and_tokens()

        # Reconcile Installed cards cache
        all_manifests: list[PluginManifest] = list(explore_manifests)
        valid_installed_ids: set[str] = set()
        for rec in installed_records:
            manifest = self._host.get_manifest(rec.id)
            if manifest is None:
                continue
            valid_installed_ids.add(rec.id)
            all_manifests.append(manifest)
            card = self._installed_cards.get(rec.id)
            if card is None:
                card = self._create_card("installed")
                self._installed_cards[rec.id] = card
            card.bind(
                manifest,
                record=rec,
                plugin_dir=self._host.get_plugin_dir(rec.id),
                is_installed=True,
                net_size_bytes=_compute_installed_size_bytes(manifest, rec),
                theme=resolved_theme,
            )

        for stale_id in list(self._installed_cards.keys()):
            if stale_id not in valid_installed_ids:
                stale_card = self._installed_cards.pop(stale_id)
                self._grid_layout.removeWidget(stale_card)
                stale_card.hide()
                stale_card.deleteLater()

        # Reconcile Explore cards cache
        valid_explore_ids: set[str] = set()
        for manifest in explore_manifests:
            valid_explore_ids.add(manifest.id)
            card = self._explore_cards.get(manifest.id)
            if card is None:
                card = self._create_card("explore")
                self._explore_cards[manifest.id] = card
            try:
                net_bytes = self._host.get_net_install_size(manifest.id)
            except Exception:
                net_bytes = max(0, int(manifest.size_bytes or 0))
            rec = installed_by_id.get(manifest.id)
            card.bind(
                manifest,
                record=rec,
                plugin_dir=self._host.get_plugin_dir(manifest.id),
                is_installed=rec is not None,
                net_size_bytes=net_bytes,
                theme=resolved_theme,
            )
            worker = self._install_workers.get(manifest.id)
            if worker is not None and worker.isRunning():
                card.set_installing(True, self._last_progress.get(manifest.id))
            else:
                card.set_installing(False)

        for stale_id in list(self._explore_cards.keys()):
            if stale_id not in valid_explore_ids:
                stale_card = self._explore_cards.pop(stale_id)
                self._grid_layout.removeWidget(stale_card)
                stale_card.hide()
                stale_card.deleteLater()

        self._populate_filter_combos(all_manifests)
        self._update_tab_labels()
        self._sync_tab_buttons()
        self._apply_filters_and_layout()

        if self._current_details_id is not None and self.view_stack.currentIndex() == 1:
            self._populate_details(self._current_details_id)

    def _update_tab_labels(self) -> None:
        installed_count = len(self._installed_cards)
        self.installed_tab_btn.setText(
            t("plugins.tab_installed", "Installed ({count})").format(count=installed_count)
        )
        self.explore_tab_btn.setText(t("plugins.tab_explore", "Explore"))

    def _compute_grid_columns(self) -> int:
        viewport = self.scroll_area.viewport() if hasattr(self, "scroll_area") else None
        width = viewport.width() if viewport is not None and viewport.width() > 0 else self.width()
        if width >= 980:
            return 3
        if width >= 560:
            return 2
        return 1

    def _card_matches_filters(self, card: PluginCard) -> bool:
        manifest = card.manifest
        if manifest is None:
            return False

        query = self.search_input.text().strip().lower()
        if query:
            haystack = " ".join(
                (
                    manifest.id,
                    manifest.name,
                    _localized_manifest_field(manifest, "name"),
                    manifest.description,
                    _localized_manifest_field(manifest, "description"),
                    manifest.author,
                    manifest.category,
                )
            ).lower()
            if query not in haystack:
                return False

        cat_filter = str(self.category_combo.currentData() or "").strip().lower()
        if cat_filter and str(manifest.category or "").strip().lower() != cat_filter:
            return False

        surf_filter = str(self.surface_combo.currentData() or "").strip().lower()
        if surf_filter and str(manifest.surface or "").strip().lower() != surf_filter:
            return False

        return True

    def _sort_key(self, card: PluginCard):
        manifest = card.manifest
        if manifest is None:
            return ("", 0, "")
        mode = str(self.sort_combo.currentData() or "name")
        title = _localized_manifest_field(manifest, "name").lower()
        if mode == "size":
            return (card.net_size_bytes, title)
        if mode == "official_first":
            tier_rank = 0 if manifest.tier == "official" else 1
            return (tier_rank, title)
        return (title,)

    def _apply_filters_and_layout(self, *_args) -> None:
        """Filter cached card widgets via visibility toggling and reflow into 2-3 columns."""
        cols = self._compute_grid_columns()
        self._grid_columns = cols

        # Clear layout items without destroying cached card widgets
        while self._grid_layout.count():
            item = self._grid_layout.takeAt(0)
            if item is None:
                break

        active_map = self._installed_cards if self._active_tab == "installed" else self._explore_cards
        inactive_map = self._explore_cards if self._active_tab == "installed" else self._installed_cards

        for card in inactive_map.values():
            card.setVisible(False)

        matching: list[PluginCard] = []
        for card in active_map.values():
            if self._card_matches_filters(card):
                matching.append(card)
            else:
                card.setVisible(False)

        matching.sort(key=self._sort_key)

        for idx, card in enumerate(matching):
            row = idx // cols
            col = idx % cols
            self._grid_layout.addWidget(card, row, col)
            card.setVisible(True)

        for c in range(3):
            self._grid_layout.setColumnStretch(c, 1 if c < cols else 0)

        is_empty = len(matching) == 0
        self.empty_state_label.setVisible(is_empty)
        if is_empty:
            self.empty_state_label.setText(
                t("plugins.empty_installed", "No installed plugins match your filter.")
                if self._active_tab == "installed"
                else t("plugins.empty_explore", "No catalog plugins match your filter.")
            )

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        new_cols = self._compute_grid_columns()
        if new_cols != self._grid_columns:
            self._apply_filters_and_layout()

    # ------------------------------------------------------------------
    # Actions: Toggle, Install, Cancel, Remove, Sideload
    # ------------------------------------------------------------------

    def _set_feedback(self, text: str) -> None:
        cleaned = str(text or "").strip()
        self.feedback_label.setText(cleaned)
        self.feedback_label.setVisible(bool(cleaned))

    def _on_card_toggle_requested(self, plugin_id: str, enabled: bool) -> None:
        self._toggle_plugin(plugin_id, enabled)

    def _toggle_plugin(self, plugin_id: str, enabled: bool) -> None:
        try:
            if enabled:
                ok = self._host.activate(plugin_id)
                if not ok:
                    rec = self._host.get_record(plugin_id)
                    if rec is not None and rec.last_error:
                        first_line = str(rec.last_error).splitlines()[0]
                        self._set_feedback(first_line)
                else:
                    self._set_feedback("")
            else:
                self._host.deactivate(plugin_id)
        except Exception as exc:
            self._set_feedback(str(exc))
        self.refresh_data()
        self.plugins_mutated.emit()

    def _emit_active_install_status(self, plugin_id: str, progress: PluginInstallProgress | None) -> None:
        manifest = self._host.get_manifest(plugin_id)
        display_name = _localized_manifest_field(manifest, "name") if manifest else plugin_id
        pct = _compute_progress_pct(progress)
        stage_text = _format_progress_stage(progress)
        status_text = t("plugins.status_installing", "Installing {name}: {stage}").format(
            name=display_name,
            stage=stage_text,
        )
        self.install_status_changed.emit(status_text, float(pct if pct is not None else 0.0), True)

    def _emit_post_completion_status(self, final_text: str, final_pct: float) -> None:
        """Keep status bar active if other plugin installs are still running."""
        if self._install_workers:
            remaining_id = next(iter(self._install_workers.keys()))
            self._emit_active_install_status(remaining_id, self._last_progress.get(remaining_id))
            return
        self.install_status_changed.emit(final_text, final_pct, False)

    def start_install(self, plugin_id: str) -> None:
        if not plugin_id:
            return
        existing = self._install_workers.get(plugin_id)
        if existing is not None and existing.isRunning():
            return

        self._last_install_errors.pop(plugin_id, None)

        worker = PluginInstallWorker(self._host, plugin_id, auto_enable=True, parent=self)
        worker.progress_updated.connect(self._on_install_progress)
        worker.install_succeeded.connect(self._on_install_succeeded)
        worker.install_cancelled.connect(self._on_install_cancelled)
        worker.install_failed.connect(self._on_install_failed)
        self._install_workers[plugin_id] = worker
        self._last_progress[plugin_id] = PluginInstallProgress(plugin_id=plugin_id, stage="resolving")

        explore_card = self._explore_cards.get(plugin_id)
        if explore_card is not None:
            explore_card.set_installing(True, self._last_progress[plugin_id])
        if self._current_details_id == plugin_id and self.view_stack.currentIndex() == 1:
            self._populate_details(plugin_id)

        self.active_installs_changed.emit(self.active_install_count())
        self._emit_active_install_status(plugin_id, self._last_progress[plugin_id])
        worker.start()

    def cancel_install(self, plugin_id: str) -> None:
        worker = self._install_workers.get(plugin_id)
        if worker is not None:
            worker.cancel()

    def _on_install_progress(self, plugin_id: str, progress: PluginInstallProgress) -> None:
        self._last_progress[plugin_id] = progress
        explore_card = self._explore_cards.get(plugin_id)
        if explore_card is not None:
            explore_card.update_install_progress(progress)
        if self._current_details_id == plugin_id and self.view_stack.currentIndex() == 1:
            self._sync_details_install_ui(plugin_id)

        self._emit_active_install_status(plugin_id, progress)

    def _cleanup_install_worker(self, plugin_id: str) -> None:
        worker = self._install_workers.pop(plugin_id, None)
        self._last_progress.pop(plugin_id, None)
        if worker is not None:
            if worker.isRunning():
                worker.wait(250)
            worker.deleteLater()
        self.active_installs_changed.emit(self.active_install_count())

    def _on_install_succeeded(self, plugin_id: str, _record: Any) -> None:
        self._last_install_errors.pop(plugin_id, None)
        self._cleanup_install_worker(plugin_id)
        manifest = self._host.get_manifest(plugin_id)
        display_name = _localized_manifest_field(manifest, "name") if manifest else plugin_id
        self.refresh_data()
        self.plugins_mutated.emit()
        self._emit_post_completion_status(
            t("plugins.status_installed", "Installed {name}").format(name=display_name),
            100.0,
        )

    def _on_install_cancelled(self, plugin_id: str) -> None:
        self._last_install_errors.pop(plugin_id, None)
        self._cleanup_install_worker(plugin_id)
        manifest = self._host.get_manifest(plugin_id)
        display_name = _localized_manifest_field(manifest, "name") if manifest else plugin_id
        self.refresh_data()
        self._emit_post_completion_status(
            t("plugins.status_install_cancelled", "Installation cancelled: {name}").format(
                name=display_name
            ),
            0.0,
        )

    def _on_install_failed(self, plugin_id: str, error_msg: str) -> None:
        self._last_install_errors[plugin_id] = str(error_msg or "")
        self._cleanup_install_worker(plugin_id)
        manifest = self._host.get_manifest(plugin_id)
        display_name = _localized_manifest_field(manifest, "name") if manifest else plugin_id
        self._set_feedback(f"{display_name}: {error_msg}")
        self.refresh_data()
        self._emit_post_completion_status(
            t("plugins.status_install_failed", "Failed to install {name}").format(name=display_name),
            0.0,
        )

    def _confirm_remove_plugin(self, plugin_id: str, display_name: str) -> tuple[bool, bool]:
        dlg = RemovePluginDialog(display_name, parent=self)
        accepted = dlg.exec() == int(QDialog.DialogCode.Accepted)
        return accepted, dlg.remove_unused_deps()

    def request_remove_plugin(self, plugin_id: str) -> bool:
        rec = self._host.get_record(plugin_id)
        if rec is None or rec.builtin:
            return False
        manifest = self._host.get_manifest(plugin_id)
        display_name = _localized_manifest_field(manifest, "name") if manifest else plugin_id
        confirmed, remove_unused_deps = self._confirm_remove_plugin(plugin_id, display_name)
        if not confirmed:
            return False
        try:
            self._host.remove(plugin_id, remove_orphan_deps=remove_unused_deps)
        except Exception as exc:
            self._set_feedback(str(exc))
            return False
        if self._current_details_id == plugin_id and self.view_stack.currentIndex() == 1:
            self.show_grid()
        self.refresh_data()
        self.plugins_mutated.emit()
        return True

    def _on_sideload_clicked(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self,
            t("plugins.sideload_dialog_title", "Select Plugin Folder to Sideload"),
            "",
        )
        if not folder:
            return
        self.sideload_folder(folder)

    def sideload_folder(self, folder_path: Path | str) -> bool:
        try:
            record = self._host.sideload(folder_path, auto_enable=True)
        except (PluginError, OSError, ValueError) as exc:
            self._set_feedback(
                t("plugins.sideload_failed", "Failed to sideload plugin: {error}").format(error=str(exc))
            )
            return False
        manifest = self._host.get_manifest(record.id)
        name = _localized_manifest_field(manifest, "name") if manifest else record.id
        self._set_feedback(t("plugins.sideload_success", "Sideloaded plugin: {name}").format(name=name))
        self.refresh_data()
        self.plugins_mutated.emit()
        return True

    # ------------------------------------------------------------------
    # Details Sub-View
    # ------------------------------------------------------------------

    def open_details(self, plugin_id: str) -> None:
        if not plugin_id:
            return
        self._current_details_id = plugin_id
        self._details_trace_expanded = False
        self._populate_details(plugin_id)
        self.view_stack.setCurrentIndex(1)

    def show_grid(self) -> None:
        self._current_details_id = None
        self.view_stack.setCurrentIndex(0)
        if self._compute_grid_columns() != self._grid_columns:
            self._apply_filters_and_layout()

    def _populate_details(self, plugin_id: str) -> None:
        manifest = self._host.get_manifest(plugin_id)
        if manifest is None:
            self.show_grid()
            return
        record = self._host.get_record(plugin_id)
        resolved_theme, tokens = _active_theme_and_tokens()

        pm = _resolve_plugin_icon_pixmap(
            manifest,
            record,
            plugin_dir=self._host.get_plugin_dir(plugin_id),
            theme=resolved_theme,
            color=tokens["text"],
            size=32,
        )
        self.details_icon_label.setPixmap(pm)

        title = _localized_manifest_field(manifest, "name")
        desc = _localized_manifest_field(manifest, "description")
        self.details_title_label.setText(title)
        self.details_desc_body.setText(desc)

        is_builtin = bool(manifest.builtin or (record is not None and record.builtin))
        if record is not None and record.last_error:
            pill_text, pill_kind = t("plugins.pill_error", "Error"), "danger"
        elif is_builtin:
            pill_text, pill_kind = t("plugins.pill_builtin", "Built-in"), "builtin"
        elif manifest.tier == "official":
            pill_text, pill_kind = t("plugins.pill_official", "Official"), "official"
        else:
            pill_text, pill_kind = t("plugins.pill_community", "Community"), "community"
        self.details_tier_pill.setText(pill_text)
        self.details_tier_pill.setProperty("pillKind", pill_kind)
        if self.details_tier_pill.style() is not None:
            self.details_tier_pill.style().unpolish(self.details_tier_pill)
            self.details_tier_pill.style().polish(self.details_tier_pill)

        version_str = record.version if record is not None else manifest.version
        tier_label = (
            t("plugins.pill_official", "Official")
            if manifest.tier == "official"
            else t("plugins.pill_community", "Community")
        )
        meta_parts = [
            f"{t('plugins.details_version', 'Version')}: v{version_str}",
            f"{t('plugins.details_author', 'Author')}: {manifest.author}",
            f"{t('plugins.details_tier', 'Tier')}: {tier_label}",
            f"{t('plugins.details_category', 'Category')}: {_category_label(manifest.category)}",
            f"{t('plugins.details_surface', 'Surface')}: {_surface_label(manifest.surface)}",
        ]
        self.details_meta_label.setText("  \u00b7  ".join(meta_parts))

        if manifest.repo_url:
            self.details_repo_btn.setText(manifest.repo_url)
            self.details_repo_btn.setToolTip(manifest.repo_url)
            self.details_repo_btn.setVisible(True)
        else:
            self.details_repo_btn.setVisible(False)

        # Error Banner (shows runtime record.last_error or transient install failure)
        active_error = (
            str(record.last_error)
            if (record is not None and record.last_error)
            else self._last_install_errors.get(plugin_id, "")
        )
        if active_error:
            first_line = active_error.splitlines()[0] if active_error.splitlines() else active_error
            self.details_error_summary.setText(first_line)
            self.details_error_trace.setPlainText(active_error)
            self.details_error_trace.setVisible(self._details_trace_expanded)
            self.details_error_toggle_btn.setText(
                t("plugins.details_hide_traceback", "Hide details")
                if self._details_trace_expanded
                else t("plugins.details_show_traceback", "Show details")
            )
            self.details_error_banner.setVisible(True)
        else:
            self.details_error_banner.setVisible(False)

        # Action Controls
        self._sync_details_install_ui(plugin_id)

        # Capabilities Pills
        while self.details_caps_layout.count():
            item = self.details_caps_layout.takeAt(0)
            if item is not None and item.widget() is not None:
                item.widget().deleteLater()

        if manifest.capabilities:
            for cap in manifest.capabilities:
                pill = QLabel(_capability_label(cap), self.details_caps_container)
                pill.setObjectName("CapabilityPill")
                self.details_caps_layout.addWidget(pill)
        else:
            empty_cap = QLabel(
                t("plugins.details_no_capabilities", "No special capabilities declared."),
                self.details_caps_container,
            )
            empty_cap.setObjectName("muted")
            self.details_caps_layout.addWidget(empty_cap)

        # Dependencies Breakdown (read-only)
        while self.details_deps_layout.count():
            item = self.details_deps_layout.takeAt(0)
            if item is not None:
                if item.widget() is not None:
                    item.widget().deleteLater()
                elif item.layout() is not None:
                    while item.layout().count():
                        sub = item.layout().takeAt(0)
                        if sub is not None and sub.widget() is not None:
                            sub.widget().deleteLater()

        dep_rows: list[tuple[str, str, bool]] = []
        for dep_id, constraint in manifest.required_deps.items():
            dep_rows.append((dep_id, constraint, True))
        for dep_id, constraint in manifest.optional_deps.items():
            dep_rows.append((dep_id, constraint, False))

        if not dep_rows:
            no_deps = QLabel(
                t("plugins.details_no_dependencies", "No external dependencies required."),
                self.details_deps_container,
            )
            no_deps.setObjectName("muted")
            self.details_deps_layout.addWidget(no_deps)
        else:
            for dep_id, constraint, is_required in dep_rows:
                row_widget = QWidget(self.details_deps_container)
                row_widget.setStyleSheet("background: transparent;")
                row_layout = QHBoxLayout(row_widget)
                row_layout.setContentsMargins(0, 2, 0, 2)
                row_layout.setSpacing(8)

                name_lbl = QLabel(f"{dep_id} ({constraint})", row_widget)
                req_pill = QLabel(
                    t("plugins.dep_required", "Required")
                    if is_required
                    else t("plugins.dep_optional", "Optional"),
                    row_widget,
                )
                req_pill.setObjectName("PluginPill")
                req_pill.setProperty("pillKind", "builtin" if is_required else "community")

                installed = self._deps.is_installed(dep_id, constraint)
                status_text = (
                    t("plugins.dep_installed", "Installed")
                    if installed
                    else t("plugins.dep_will_download", "Will download")
                )
                status_pill = QLabel(status_text, row_widget)
                status_pill.setObjectName("PluginPill")
                status_pill.setProperty("pillKind", "installed" if installed else "warning")

                row_layout.addWidget(name_lbl, 1)
                row_layout.addWidget(req_pill, 0)
                row_layout.addWidget(status_pill, 0)
                self.details_deps_layout.addWidget(row_widget)

    def _sync_details_install_ui(self, plugin_id: str) -> None:
        manifest = self._host.get_manifest(plugin_id)
        record = self._host.get_record(plugin_id)
        worker = self._install_workers.get(plugin_id)
        installing = worker is not None and worker.isRunning()
        is_installed = record is not None
        is_builtin = bool((manifest and manifest.builtin) or (record and record.builtin))

        self.details_toggle.setVisible(is_installed and not installing)
        self.details_remove_btn.setVisible(is_installed and not is_builtin and not installing)
        self.details_install_btn.setVisible(not is_installed and not installing)
        self.details_cancel_btn.setVisible(installing)
        self.details_progress_row.setVisible(installing)

        if is_installed:
            self._syncing_details_toggle = True
            try:
                self.details_toggle.setChecked(bool(record.enabled))
            finally:
                self._syncing_details_toggle = False

        if installing:
            prog = self._last_progress.get(plugin_id)
            self.details_progress_label.setText(_format_progress_stage(prog))
            pct = _compute_progress_pct(prog)
            if pct is not None:
                self.details_progress_bar.setRange(0, 100)
                self.details_progress_bar.setValue(int(round(pct)))
            else:
                self.details_progress_bar.setRange(0, 0)

    def _toggle_details_error_trace(self) -> None:
        self._details_trace_expanded = not self._details_trace_expanded
        self.details_error_trace.setVisible(self._details_trace_expanded)
        self.details_error_toggle_btn.setText(
            t("plugins.details_hide_traceback", "Hide details")
            if self._details_trace_expanded
            else t("plugins.details_show_traceback", "Show details")
        )

    def _open_details_repo(self) -> None:
        if not self._current_details_id:
            return
        manifest = self._host.get_manifest(self._current_details_id)
        if manifest is not None and manifest.repo_url:
            QDesktopServices.openUrl(QUrl(manifest.repo_url))

    def _on_details_toggle_changed(self, checked: bool) -> None:
        if self._syncing_details_toggle or not self._current_details_id:
            return
        self._toggle_plugin(self._current_details_id, bool(checked))

    def _on_details_remove_clicked(self) -> None:
        if self._current_details_id:
            self.request_remove_plugin(self._current_details_id)

    def _on_details_install_clicked(self) -> None:
        if self._current_details_id:
            self.start_install(self._current_details_id)

    def _on_details_cancel_clicked(self) -> None:
        if self._current_details_id:
            self.cancel_install(self._current_details_id)

    # ------------------------------------------------------------------
    # Theme, Localization & Shutdown
    # ------------------------------------------------------------------

    def refresh_theme(self, theme=None) -> None:
        if getattr(self, "_applying_theme", False) or not _is_qt_valid(self):
            return
        self._applying_theme = True
        try:
            resolved_theme, tokens = _active_theme_and_tokens(theme)
            self.sideload_btn.setIcon(themed_icon("folder", theme=resolved_theme, color=tokens["text"], size=18))
            self._search_icon_action.setIcon(
                themed_icon("search", theme=resolved_theme, color=tokens["muted"], size=15)
            )
            back_icon_name = (
                "chevron_right"
                if self.layoutDirection() == Qt.LayoutDirection.RightToLeft
                else "arrow_left"
            )
            self.back_btn.setIcon(themed_icon(back_icon_name, theme=resolved_theme, color=tokens["text"], size=16))
            self.details_repo_btn.setIcon(
                themed_icon("external_link", theme=resolved_theme, color=tokens["link"], size=14)
            )
            is_rtl = self.layoutDirection() == Qt.LayoutDirection.RightToLeft
            repo_align = "right" if is_rtl else "left"
            self.details_repo_btn.setStyleSheet(
                f"QPushButton#PluginsRepoBtn {{ color: {tokens['link']}; text-align: {repo_align}; padding: 2px 0; border: none; background: transparent; }}"
                f"QPushButton#PluginsRepoBtn:hover {{ text-decoration: underline; }}"
            )
            self.details_error_icon.setPixmap(
                render_svg_pixmap("svg/icons/alert.svg", 18, 18, theme=resolved_theme, color=tokens["danger"])
            )
            self.details_cap_icon.setPixmap(
                render_svg_pixmap("svg/icons/shield.svg", 16, 16, theme=resolved_theme, color=tokens["text"])
            )
            self.details_deps_icon.setPixmap(
                render_svg_pixmap("svg/icons/package.svg", 16, 16, theme=resolved_theme, color=tokens["text"])
            )

            for card in list(self._installed_cards.values()) + list(self._explore_cards.values()):
                card.refresh_theme(resolved_theme)
            if self._current_details_id is not None and self.view_stack.currentIndex() == 1:
                self._populate_details(self._current_details_id)
        finally:
            self._applying_theme = False

    def retranslate_ui(self) -> None:
        if not _is_qt_valid(self):
            self._disconnect_i18n()
            return
        self.search_input.setPlaceholderText(t("plugins.search_placeholder", "Search plugins..."))
        self.sideload_btn.setToolTip(
            t("plugins.sideload_tooltip", "Sideload local plugin folder (Developer Mode)")
        )
        self.back_btn.setText(t("plugins.btn_back", "Back"))
        self.details_desc_heading.setText(t("plugins.details_description", "Description"))
        self.details_cap_heading.setText(t("plugins.details_capabilities", "Capabilities"))
        self.details_deps_heading.setText(t("plugins.details_dependencies", "Dependencies"))
        self.details_error_title.setText(t("plugins.details_error_title", "Plugin Error"))
        self.details_remove_btn.setText(t("plugins.btn_remove", "Remove"))
        self.details_install_btn.setText(t("plugins.btn_install", "Install"))
        self.details_cancel_btn.setText(t("plugins.btn_cancel", "Cancel"))
        self.refresh_data()
        self.refresh_theme()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if not is_applying_theme() and event is not None and event.type() in (
            QEvent.Type.PaletteChange,
            QEvent.Type.ApplicationPaletteChange,
            QEvent.Type.LayoutDirectionChange,
        ):
            self.refresh_theme()

    def shutdown(self) -> None:
        """Cancel and cleanly detach any background install workers before window close."""
        self._disconnect_i18n()
        workers = list(self._install_workers.values())
        for worker in workers:
            try:
                worker.progress_updated.disconnect()
                worker.install_succeeded.disconnect()
                worker.install_cancelled.disconnect()
                worker.install_failed.disconnect()
            except (RuntimeError, TypeError):
                pass
            worker.cancel()
        for worker in workers:
            detach_running_worker(worker, grace_ms=1000)
        self._install_workers.clear()
        self._last_progress.clear()


class StorageDependenciesWidget(QWidget):
    """Compact Layer B Storage & Dependencies manager embedded inside Advanced drawer."""

    updates_checked = Signal(int)
    deps_mutated = Signal()

    def __init__(self, dep_manager: DependencyManager, parent=None):
        super().__init__(parent)
        self.setObjectName("StorageDependenciesWidget")
        self._deps = dep_manager
        self._applying_theme = False
        self._i18n_connected = False
        self._init_ui()
        self.refresh()
        self.refresh_theme()
        self.retranslate_ui()

        try:
            i18n.language_changed.connect(self.retranslate_ui)
            self._i18n_connected = True
        except Exception:
            pass
        self.destroyed.connect(self._disconnect_i18n)

    def _disconnect_i18n(self, *_args) -> None:
        if not getattr(self, "_i18n_connected", False):
            return
        self._i18n_connected = False
        try:
            i18n.language_changed.disconnect(self.retranslate_ui)
        except (RuntimeError, TypeError):
            pass

    def _init_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(10)

        # Summary + Action buttons
        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(8)

        self.disk_icon_lbl = QLabel(self)
        self.disk_icon_lbl.setFixedSize(16, 16)
        self.disk_usage_lbl = QLabel("", self)
        self.disk_usage_lbl.setWordWrap(True)
        top_row.addWidget(self.disk_icon_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        top_row.addWidget(self.disk_usage_lbl, 1, Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(top_row)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(8)

        self.check_updates_btn = QPushButton(t("plugins.storage_check_updates", "Check Updates"), self)
        self.check_updates_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.check_updates_btn.setIconSize(QSize(14, 14))
        self.check_updates_btn.clicked.connect(self.check_updates)

        self.clean_unused_btn = QPushButton(t("plugins.storage_clean_unused", "Clean Unused"), self)
        self.clean_unused_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clean_unused_btn.setIconSize(QSize(14, 14))
        self.clean_unused_btn.clicked.connect(self.clean_unused)

        btn_row.addWidget(self.check_updates_btn)
        btn_row.addWidget(self.clean_unused_btn)
        btn_row.addStretch(1)
        root.addLayout(btn_row)

        self.status_lbl = QLabel("", self)
        self.status_lbl.setObjectName("muted")
        self.status_lbl.setWordWrap(True)
        self.status_lbl.setVisible(False)
        root.addWidget(self.status_lbl)

        self.deps_table = QTableWidget(0, 4, self)
        self.deps_table.setObjectName("StorageDepsTable")
        self.deps_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.deps_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.deps_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.deps_table.verticalHeader().setVisible(False)
        self.deps_table.setMinimumHeight(110)
        self.deps_table.setMaximumHeight(200)
        hdr = self.deps_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        root.addWidget(self.deps_table)

        self.empty_lbl = QLabel(t("plugins.storage_empty", "No managed dependencies installed."), self)
        self.empty_lbl.setObjectName("muted")
        self.empty_lbl.setVisible(False)
        root.addWidget(self.empty_lbl)

    def refresh(self) -> None:
        if not _is_qt_valid(self):
            return
        total_bytes = self._deps.total_disk_usage()
        self.disk_usage_lbl.setText(
            t("plugins.storage_total_usage", "Total dependency disk usage: {size}").format(
                size=format_bytes_human(total_bytes)
            )
        )

        records = sorted(self._deps.list_installed(), key=lambda r: r.id.lower())
        self.deps_table.setRowCount(len(records))
        for row_idx, rec in enumerate(records):
            used_by = (
                ", ".join(rec.dependents)
                if rec.dependents
                else t("plugins.storage_unused", "Unused")
            )
            values = (
                rec.id,
                rec.active_version or "-",
                format_bytes_human(rec.size_bytes),
                used_by,
            )
            for col_idx, val in enumerate(values):
                item = QTableWidgetItem(val)
                item.setToolTip(val)
                self.deps_table.setItem(row_idx, col_idx, item)

        has_rows = len(records) > 0
        self.deps_table.setVisible(has_rows)
        self.empty_lbl.setVisible(not has_rows)

    def check_updates(self) -> int:
        updates = self._deps.check_updates()
        count = len(updates)
        if count == 0:
            self.status_lbl.setText(
                t("plugins.storage_up_to_date", "All installed dependencies are up to date.")
            )
        else:
            names = ", ".join(f"{u.dep_id} ({u.available_version})" for u in updates)
            self.status_lbl.setText(
                t("plugins.storage_updates_available", "{count} update(s) available: {names}").format(
                    count=count,
                    names=names,
                )
            )
        self.status_lbl.setVisible(True)
        self.updates_checked.emit(count)
        return count

    def clean_unused(self) -> int:
        orphan_ids = [rec.id for rec in self._deps.list_installed() if not rec.dependents]
        removed_orphans: list[str] = []
        if orphan_ids:
            removed_orphans = self._deps.release(
                "__cleanup__", dep_ids=orphan_ids, remove_orphans=True
            )
        cleaned_stale = self._deps.sweep_stale()
        cleaned = len(removed_orphans) + cleaned_stale
        self.refresh()
        if cleaned > 0:
            self.status_lbl.setText(
                t("plugins.storage_cleaned", "Cleaned {count} stale dependency item(s).").format(
                    count=cleaned
                )
            )
            self.deps_mutated.emit()
        else:
            self.status_lbl.setText(
                t("plugins.storage_nothing_to_clean", "No stale dependency files to clean.")
            )
        self.status_lbl.setVisible(True)
        return cleaned

    def shutdown(self) -> None:
        """Disconnect i18n listeners cleanly before window teardown."""
        self._disconnect_i18n()

    def refresh_theme(self, theme=None) -> None:
        if getattr(self, "_applying_theme", False) or not _is_qt_valid(self):
            return
        self._applying_theme = True
        try:
            resolved_theme, tokens = _active_theme_and_tokens(theme)
            self.disk_icon_lbl.setPixmap(
                render_svg_pixmap("svg/icons/hard_drive.svg", 16, 16, theme=resolved_theme, color=tokens["text"])
            )
            self.check_updates_btn.setIcon(
                themed_icon("refresh", theme=resolved_theme, color=tokens["text"], size=14)
            )
            self.clean_unused_btn.setIcon(
                themed_icon("trash", theme=resolved_theme, color=tokens["text"], size=14)
            )
        finally:
            self._applying_theme = False

    def retranslate_ui(self) -> None:
        if not _is_qt_valid(self):
            self._disconnect_i18n()
            return
        self.check_updates_btn.setText(t("plugins.storage_check_updates", "Check Updates"))
        self.clean_unused_btn.setText(t("plugins.storage_clean_unused", "Clean Unused"))
        self.empty_lbl.setText(t("plugins.storage_empty", "No managed dependencies installed."))
        self.deps_table.setHorizontalHeaderLabels(
            [
                t("plugins.storage_col_name", "Dependency"),
                t("plugins.storage_col_version", "Version"),
                t("plugins.storage_col_size", "Size"),
                t("plugins.storage_col_used_by", "Used by"),
            ]
        )
        self.refresh()
