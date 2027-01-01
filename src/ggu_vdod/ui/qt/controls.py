"""Modern reusable PySide6 controls: toggle switch, collapsible navigation rail, queue delegate, and slide-over drawer."""

from __future__ import annotations

from pathlib import Path
import os
import re

from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QParallelAnimationGroup,
    QPoint,
    QPropertyAnimation,
    QRect,
    QRectF,
    QSize,
    Qt,
    Property,
    Signal,
)
from PySide6.QtGui import QColor, QFont, QFontMetrics, QIcon, QKeySequence, QPainter, QPen, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QToolButton,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid as _is_qt_valid

from ...services.i18n import i18n, t
from .icons import render_svg_file_icon, themed_icon
from .theme import (
    MIN_FONT_SIZE,
    _contrast_ratio,
    app_font_tokens,
    is_applying_theme,
    normalize_theme,
    sync_widget_tree_palettes,
    theme_palette_tokens,
)


def _escape_qt_amp(text: str) -> str:
    """Escape single ampersands for Qt button text while keeping existing '&&' intact."""
    return re.sub(r"&&|&", "&&", str(text or ""))


def _active_theme_dict():
    app = QApplication.instance()
    raw = app.property("ggu_theme") if app is not None else None
    return normalize_theme(raw) if isinstance(raw, dict) else None


def _active_tokens(theme=None):
    resolved = normalize_theme(theme) if isinstance(theme, dict) else _active_theme_dict()
    return resolved, theme_palette_tokens(resolved)


def _sidebar_toggle_icon(color_hex: str, compact: bool, size: int = 16) -> QIcon:
    """Render a crisp 1px vector sidebar/chevron toggle icon without external SVG dependencies."""
    icon = QIcon()
    pen_color = QColor(color_hex)
    for dpr in (1.0, 2.0):
        px = max(1, round(size * dpr))
        pm = QPixmap(px, px)
        pm.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pm)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.scale(dpr, dpr)
        pen = QPen(pen_color, 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        # Outer frame + sidebar divider
        painter.drawRoundedRect(QRectF(2.0, 2.5, 12.0, 11.0), 2.0, 2.0)
        painter.drawLine(QPoint(6, 3), QPoint(6, 13))
        if compact:
            # Chevron pointing right (expand)
            painter.drawLine(QPoint(9, 6), QPoint(11, 8))
            painter.drawLine(QPoint(11, 8), QPoint(9, 10))
        else:
            # Chevron pointing left (collapse)
            painter.drawLine(QPoint(11, 6), QPoint(9, 8))
            painter.drawLine(QPoint(9, 8), QPoint(11, 10))
        painter.end()
        pm.setDevicePixelRatio(dpr)
        icon.addPixmap(pm)
    return icon


class AnimatedToggleSwitch(QAbstractButton):
    """34x19 pill toggle switch with animated thumb and optional right-side label."""

    _TRACK_W = 34
    _TRACK_H = 19
    _LABEL_GAP = 8

    def __init__(self, text: str = "", parent=None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setText(text)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        self._offset = 0.0
        self._anim = QPropertyAnimation(self, b"_thumb_offset", self)
        self._anim.setDuration(160)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.toggled.connect(self._on_toggled)

    def get_thumb_offset(self) -> float:
        return self._offset

    def set_thumb_offset(self, value: float) -> None:
        self._offset = max(0.0, min(1.0, float(value)))
        self.update()

    _thumb_offset = Property(float, get_thumb_offset, set_thumb_offset)

    def _on_toggled(self, checked: bool) -> None:
        target = 1.0 if checked else 0.0
        if not self.isVisible():
            self._anim.stop()
            self.set_thumb_offset(target)
            return
        self._anim.stop()
        self._anim.setStartValue(self._offset)
        self._anim.setEndValue(target)
        self._anim.start()

    def setChecked(self, checked: bool) -> None:
        was_checked = self.isChecked()
        super().setChecked(checked)
        if was_checked == bool(checked):
            self._anim.stop()
            self.set_thumb_offset(1.0 if checked else 0.0)

    def setText(self, text: str) -> None:
        super().setText(text)
        self.updateGeometry()
        self.update()

    def sizeHint(self) -> QSize:
        fm = self.fontMetrics()
        label_w = (self._LABEL_GAP + fm.horizontalAdvance(self.text())) if self.text() else 0
        h = max(self._TRACK_H + 4, fm.height() + 4)
        return QSize(self._TRACK_W + label_w + 2, h)

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        _, tokens = _active_tokens()
        checked = self.isChecked()
        enabled = self.isEnabled()
        hovered = self.underMouse() and enabled

        track_y = (self.height() - self._TRACK_H) / 2.0
        track_rect = QRectF(0.5, track_y + 0.5, self._TRACK_W - 1.0, self._TRACK_H - 1.0)
        radius = (self._TRACK_H - 1.0) / 2.0

        if checked:
            fill_hex = tokens["accent_hover"] if hovered else tokens["accent"]
            border_hex = fill_hex
        else:
            fill_hex = tokens["surface_hover"] if hovered else tokens["surface_2"]
            border_hex = tokens["border_strong"]

        fill_color = QColor(fill_hex)
        border_color = QColor(border_hex)
        if not enabled:
            fill_color.setAlpha(120)
            border_color.setAlpha(120)

        painter.setPen(QPen(border_color, 1.0))
        painter.setBrush(fill_color)
        painter.drawRoundedRect(track_rect, radius, radius)

        if self.hasFocus() and enabled:
            focus_pen = QPen(QColor(tokens["accent"]), 1.5)
            painter.setPen(focus_pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(track_rect.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)

        thumb_d = 13.0
        min_x = 3.0
        max_x = self._TRACK_W - 3.0 - thumb_d
        thumb_x = min_x + (max_x - min_x) * self._offset
        thumb_y = track_y + (self._TRACK_H - thumb_d) / 2.0

        if checked:
            thumb_hex = tokens["accent_fg"]
        else:
            candidate = QColor(tokens["muted"])
            if _contrast_ratio(fill_color, candidate) < 3.0:
                thumb_hex = tokens["text"]
            else:
                thumb_hex = tokens["muted"]
        thumb_color = QColor(thumb_hex)
        if not enabled:
            thumb_color.setAlpha(150)

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(thumb_color)
        painter.drawEllipse(QRectF(thumb_x, thumb_y, thumb_d, thumb_d))

        text = self.text()
        if text:
            text_color = QColor(tokens["text"] if enabled else tokens["muted"])
            painter.setPen(text_color)
            painter.setFont(self.font())
            text_x = self._TRACK_W + self._LABEL_GAP
            text_rect = QRectF(text_x, 0.0, max(0.0, self.width() - text_x), float(self.height()))
            painter.drawText(
                text_rect,
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                text,
            )


class NavigationRail(QFrame):
    """Collapsible workspace navigation rail (200px expanded <-> 56px compact)."""

    EXPANDED_WIDTH = 200
    COMPACT_WIDTH = 56

    page_selected = Signal(int)
    advanced_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("NavigationRail")
        self._compact = False
        self._developer_mode = False
        self._active_index = 0
        self._queue_count = 0
        self._images_count = 0
        self._session_count = 0
        self._converter_count = 0
        self._mailpit_online = False
        self._advanced_override_count = 0
        self._plugins_installing_count = 0
        self._plugins_update_count = 0
        self._ffmpeg_ready = False
        self._image_engine_gallery_dl = False
        self._image_engine_http2 = True
        self._image_engine_status_text = ""
        self._applying_theme = False
        self._i18n_connected = False
        self._dynamic_plugin_buttons: dict[str, QPushButton] = {}
        self._dynamic_plugin_meta: dict[str, dict[str, object]] = {}

        self.setMinimumWidth(self.EXPANDED_WIDTH)
        self.setMaximumWidth(self.EXPANDED_WIDTH)

        self._width_anim_group = QParallelAnimationGroup(self)
        self._min_anim = QPropertyAnimation(self, b"minimumWidth", self)
        self._max_anim = QPropertyAnimation(self, b"maximumWidth", self)
        for anim in (self._min_anim, self._max_anim):
            anim.setDuration(180)
            anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            self._width_anim_group.addAnimation(anim)

        self._init_ui()
        self._detect_default_image_engines()
        self.refresh_theme()
        self.retranslate_ui()

        try:
            i18n.language_changed.connect(self.retranslate_ui)
            self._i18n_connected = True
        except Exception:
            pass
        self.destroyed.connect(self._disconnect_i18n)

    def _disconnect_i18n(self, *_args):
        if not getattr(self, "_i18n_connected", False):
            return
        self._i18n_connected = False
        try:
            i18n.language_changed.disconnect(self.retranslate_ui)
        except (RuntimeError, TypeError):
            pass

    def _make_nav_button(self, index: int | None = None):
        btn = QPushButton(self)
        btn.setCheckable(index is not None)
        btn.setIconSize(QSize(18, 18))
        btn.setMinimumHeight(34)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)

        inner = QHBoxLayout(btn)
        inner.setContentsMargins(8, 0, 8, 0)
        inner.setSpacing(4)
        inner.addStretch(1)

        if index is not None:
            btn.clicked.connect(lambda _checked=False, idx=index: self._on_nav_clicked(idx))
        return btn, inner

    def _make_badge_pill(self) -> QLabel:
        pill = QLabel("0", self)
        pill.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        pill.setAlignment(Qt.AlignmentFlag.AlignCenter)
        pill.setMinimumWidth(18)
        pill.setFixedHeight(16)
        pill.hide()
        return pill

    def _make_dot(self) -> QLabel:
        dot = QLabel(self)
        dot.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        dot.setFixedSize(8, 8)
        return dot

    def _init_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 10, 8, 10)
        root.setSpacing(6)

        # Workspace header + collapse toggle
        hdr_row = QHBoxLayout()
        hdr_row.setContentsMargins(6, 0, 2, 2)
        hdr_row.setSpacing(4)
        self.workspace_header = QLabel(self)
        self.workspace_header.setObjectName("subtle")
        hdr_row.addWidget(self.workspace_header, 1)

        self.collapse_btn = QToolButton(self)
        self.collapse_btn.setAutoRaise(True)
        self.collapse_btn.setFixedSize(26, 26)
        self.collapse_btn.setIconSize(QSize(16, 16))
        self.collapse_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.collapse_btn.setStyleSheet("QToolButton { padding: 3px; border-radius: 6px; border: none; }")
        self.collapse_btn.clicked.connect(self.toggle_compact)
        hdr_row.addWidget(self.collapse_btn, 0, Qt.AlignmentFlag.AlignRight)
        root.addLayout(hdr_row)

        # Workspace items
        self.downloader_btn, dl_inner = self._make_nav_button(0)
        self.queue_badge = self._make_badge_pill()
        dl_inner.addWidget(self.queue_badge)
        root.addWidget(self.downloader_btn)

        self.images_btn, img_inner = self._make_nav_button(4)
        self.images_badge = self._make_badge_pill()
        img_inner.addWidget(self.images_badge)
        root.addWidget(self.images_btn)

        self.sessions_btn, sess_inner = self._make_nav_button(1)
        self.session_badge = self._make_badge_pill()
        sess_inner.addWidget(self.session_badge)
        root.addWidget(self.sessions_btn)

        self.converter_btn, conv_inner = self._make_nav_button(3)
        self.converter_badge = self._make_badge_pill()
        conv_inner.addWidget(self.converter_badge)
        root.addWidget(self.converter_btn)

        # Dynamic workspace_tab plugin buttons container
        self._dynamic_plugins_layout = QVBoxLayout()
        self._dynamic_plugins_layout.setContentsMargins(0, 0, 0, 0)
        self._dynamic_plugins_layout.setSpacing(6)
        root.addLayout(self._dynamic_plugins_layout)

        root.addSpacing(8)

        # Developer section
        self.developer_header = QLabel(self)
        self.developer_header.setObjectName("subtle")
        dev_hdr_wrap = QHBoxLayout()
        dev_hdr_wrap.setContentsMargins(6, 0, 6, 2)
        dev_hdr_wrap.addWidget(self.developer_header)
        root.addLayout(dev_hdr_wrap)

        self.inbox_btn, inbox_inner = self._make_nav_button(2)
        self.mailpit_dot = self._make_dot()
        inbox_inner.addWidget(self.mailpit_dot)
        root.addWidget(self.inbox_btn)

        root.addStretch(1)

        # Pinned + Plugins entry directly above the bottom divider (above Advanced)
        self.plugins_btn, plugins_inner = self._make_nav_button(5)
        self.plugins_btn.setObjectName("SidebarPluginsBtn")
        self.plugins_badge = self._make_badge_pill()
        plugins_inner.addWidget(self.plugins_badge)
        root.addWidget(self.plugins_btn)

        # Footer divider
        self._footer_sep = QFrame(self)
        self._footer_sep.setFixedHeight(1)
        self._footer_sep.setFrameShape(QFrame.Shape.NoFrame)
        root.addWidget(self._footer_sep)
        root.addSpacing(2)

        # Settings (Advanced) drawer trigger button + override count badge
        self.advanced_btn, adv_inner = self._make_nav_button(None)
        self.advanced_btn.setObjectName("SidebarSettingsBtn")
        self.advanced_badge = self._make_badge_pill()
        adv_inner.addWidget(self.advanced_badge)
        self.advanced_btn.clicked.connect(self.advanced_requested.emit)
        root.addWidget(self.advanced_btn)

        self._nav_buttons = (
            self.downloader_btn,
            self.images_btn,
            self.sessions_btn,
            self.inbox_btn,
            self.converter_btn,
            self.plugins_btn,
        )
        self._nav_button_map = {
            0: self.downloader_btn,
            1: self.sessions_btn,
            2: self.inbox_btn,
            3: self.converter_btn,
            4: self.images_btn,
            5: self.plugins_btn,
        }
        self._builtin_plugin_buttons: dict[str, QPushButton] = {
            "ameba.downloader": self.downloader_btn,
            "ameba.images": self.images_btn,
            "ameba.converter": self.converter_btn,
        }
        self.set_active_index(0)
        self._sync_developer_visibility()

    def set_builtin_plugin_visible(self, plugin_id: str, visible: bool) -> None:
        """Show or hide a built-in core workspace plugin's sidebar button live."""
        btn = self._builtin_plugin_buttons.get(plugin_id)
        if btn is not None:
            btn.setVisible(bool(visible))

    def plugin_tab_button(self, plugin_id: str) -> QPushButton | None:
        """Return the sidebar button for a built-in or dynamic ``workspace_tab`` plugin."""
        if plugin_id in self._builtin_plugin_buttons:
            return self._builtin_plugin_buttons[plugin_id]
        return self._dynamic_plugin_buttons.get(plugin_id)

    def add_plugin_tab(
        self,
        plugin_id: str,
        page_index: int,
        title: str,
        *,
        icon_path: Path | str | None = None,
        icon_name: str = "puzzle",
    ) -> QPushButton:
        """Dynamically add (or update) a ``workspace_tab`` plugin button in the WORKSPACE section."""
        existing = self._dynamic_plugin_buttons.get(plugin_id)
        if existing is not None:
            old_idx = self._dynamic_plugin_meta.get(plugin_id, {}).get("page_index")
            if isinstance(old_idx, int) and self._nav_button_map.get(old_idx) is existing:
                self._nav_button_map.pop(old_idx, None)
            self._dynamic_plugin_meta[plugin_id] = {
                "page_index": int(page_index),
                "title": str(title or plugin_id),
                "icon_path": Path(icon_path) if icon_path else None,
                "icon_name": str(icon_name or "puzzle"),
            }
            self._nav_button_map[int(page_index)] = existing
            self._apply_dynamic_button_presentation(plugin_id)
            return existing

        btn = QPushButton(self)
        btn.setObjectName(f"DynamicPluginBtn_{plugin_id}")
        btn.setProperty("plugin_id", plugin_id)
        btn.setCheckable(True)
        btn.setIconSize(QSize(18, 18))
        btn.setMinimumHeight(34)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)

        inner = QHBoxLayout(btn)
        inner.setContentsMargins(8, 0, 8, 0)
        inner.setSpacing(4)
        inner.addStretch(1)

        btn.clicked.connect(
            lambda _checked=False, pid=plugin_id: self._on_dynamic_plugin_clicked(pid)
        )

        self._dynamic_plugin_buttons[plugin_id] = btn
        self._dynamic_plugin_meta[plugin_id] = {
            "page_index": int(page_index),
            "title": str(title or plugin_id),
            "icon_path": Path(icon_path) if icon_path else None,
            "icon_name": str(icon_name or "puzzle"),
        }
        self._nav_button_map[int(page_index)] = btn
        self._dynamic_plugins_layout.addWidget(btn)
        self._apply_dynamic_button_presentation(plugin_id)
        return btn

    def _on_dynamic_plugin_clicked(self, plugin_id: str) -> None:
        meta = self._dynamic_plugin_meta.get(plugin_id)
        if not meta:
            return
        idx = int(meta["page_index"])
        self._on_nav_clicked(idx)

    def update_plugin_tab_index(self, plugin_id: str, new_page_index: int) -> None:
        """Update the stacked page index bound to a dynamic plugin sidebar button."""
        btn = self._dynamic_plugin_buttons.get(plugin_id)
        meta = self._dynamic_plugin_meta.get(plugin_id)
        if btn is None or meta is None:
            return
        old_idx = meta.get("page_index")
        if isinstance(old_idx, int) and self._nav_button_map.get(old_idx) is btn:
            self._nav_button_map.pop(old_idx, None)
        meta["page_index"] = int(new_page_index)
        self._nav_button_map[int(new_page_index)] = btn

    def update_plugin_tab_title(self, plugin_id: str, title: str) -> None:
        """Update the localized display label for a dynamic plugin sidebar button."""
        meta = self._dynamic_plugin_meta.get(plugin_id)
        if meta is None:
            return
        meta["title"] = str(title or plugin_id)
        self._apply_dynamic_button_presentation(plugin_id)

    def reorder_plugin_tabs(self, ordered_plugin_ids: list[str]) -> None:
        """Reorder dynamic plugin sidebar buttons to match *ordered_plugin_ids*."""
        if len(self._dynamic_plugin_buttons) <= 1:
            return
        new_order: list[str] = []
        seen: set[str] = set()
        for pid in ordered_plugin_ids:
            if pid in self._dynamic_plugin_buttons and pid not in seen:
                new_order.append(pid)
                seen.add(pid)
        for pid in self._dynamic_plugin_buttons:
            if pid not in seen:
                new_order.append(pid)
                seen.add(pid)
        if list(self._dynamic_plugin_buttons.keys()) == new_order:
            return
        reordered_buttons: dict[str, QPushButton] = {}
        for pid in new_order:
            btn = self._dynamic_plugin_buttons[pid]
            self._dynamic_plugins_layout.removeWidget(btn)
            self._dynamic_plugins_layout.addWidget(btn)
            reordered_buttons[pid] = btn
        self._dynamic_plugin_buttons = reordered_buttons

    def remove_plugin_tab(self, plugin_id: str) -> bool:
        """Remove and dispose a dynamic ``workspace_tab`` plugin sidebar button."""
        btn = self._dynamic_plugin_buttons.pop(plugin_id, None)
        meta = self._dynamic_plugin_meta.pop(plugin_id, None)
        if btn is None:
            return False
        if meta is not None:
            old_idx = meta.get("page_index")
            if isinstance(old_idx, int) and self._nav_button_map.get(old_idx) is btn:
                self._nav_button_map.pop(old_idx, None)
        self._dynamic_plugins_layout.removeWidget(btn)
        btn.hide()
        btn.deleteLater()
        return True

    def visible_workspace_indices(self) -> list[int]:
        """Return currently visible workspace tab page indices in priority fallback order."""
        indices: list[int] = []
        # Core workspace_tab plugins first
        for idx, btn in (
            (0, self.downloader_btn),
            (4, self.images_btn),
            (3, self.converter_btn),
        ):
            if not btn.isHidden():
                indices.append(idx)
        # Dynamic workspace_tab plugins next
        for pid, btn in self._dynamic_plugin_buttons.items():
            if not btn.isHidden():
                meta = self._dynamic_plugin_meta.get(pid)
                if meta is not None:
                    indices.append(int(meta["page_index"]))
        # Always-available core fallback pages: Sessions (1), then Plugins (5)
        if not self.sessions_btn.isHidden():
            indices.append(1)
        if not self.plugins_btn.isHidden():
            indices.append(5)
        return indices

    def _apply_dynamic_button_presentation(self, plugin_id: str, theme=None) -> None:
        btn = self._dynamic_plugin_buttons.get(plugin_id)
        meta = self._dynamic_plugin_meta.get(plugin_id)
        if btn is None or meta is None or not _is_qt_valid(btn):
            return
        title = str(meta.get("title") or plugin_id)
        btn.setToolTip(title)
        btn.setText("" if self._compact else f"  {_escape_qt_amp(title)}")
        active_theme, tokens = _active_tokens(theme)
        icon_path = meta.get("icon_path")
        icon_name = str(meta.get("icon_name") or "puzzle")
        btn.setIcon(
            render_svg_file_icon(
                icon_path if isinstance(icon_path, (Path, str)) else None,
                fallback_name=icon_name,
                theme=active_theme,
                color=tokens["text"],
                size=18,
            )
        )

    def _on_nav_clicked(self, idx: int) -> None:
        self.set_active_index(idx)
        self.page_selected.emit(idx)

    def set_active_index(self, idx: int) -> None:
        try:
            target_idx = int(idx)
        except (TypeError, ValueError):
            target_idx = 0
        if target_idx not in self._nav_button_map:
            target_idx = 0
        self._active_index = target_idx
        for page_idx, btn in self._nav_button_map.items():
            active = page_idx == target_idx
            btn.setChecked(active)
            btn.setProperty("active", "true" if active else "false")
            btn.style().unpolish(btn)
            btn.style().polish(btn)

    def is_compact(self) -> bool:
        return self._compact

    def toggle_compact(self) -> None:
        self.set_compact(not self._compact, animate=True)

    def set_compact(self, compact: bool, animate: bool = True) -> None:
        compact = bool(compact)
        self._compact = compact
        target_w = self.COMPACT_WIDTH if compact else self.EXPANDED_WIDTH

        self._width_anim_group.stop()
        if animate and self.isVisible():
            current_w = self.width() or (self.EXPANDED_WIDTH if not compact else self.COMPACT_WIDTH)
            self._min_anim.setStartValue(current_w)
            self._min_anim.setEndValue(target_w)
            self._max_anim.setStartValue(current_w)
            self._max_anim.setEndValue(target_w)
            self._width_anim_group.start()
        else:
            self.setMinimumWidth(target_w)
            self.setMaximumWidth(target_w)

        self.workspace_header.setVisible(not compact)
        self._sync_developer_visibility()
        self._apply_button_labels()
        self._update_badges()
        self.refresh_theme()

    def is_developer_mode(self) -> bool:
        return bool(self._developer_mode)

    def set_developer_mode(self, enabled: bool) -> None:
        self._developer_mode = bool(enabled)
        self._sync_developer_visibility()
        self._update_badges()

    def _sync_developer_visibility(self) -> None:
        show_dev = os.environ.get("AMEBA_DEV_UI", "").strip() == "1"
        if hasattr(self, "developer_header"):
            self.developer_header.setVisible(show_dev and not self._compact)
        if hasattr(self, "inbox_btn"):
            self.inbox_btn.setVisible(show_dev)

    def set_queue_count(self, count: int) -> None:
        self._queue_count = max(0, int(count))
        self._update_badges()

    def set_images_count(self, count: int) -> None:
        self._images_count = max(0, int(count))
        self._update_badges()

    def set_session_count(self, count: int) -> None:
        self._session_count = max(0, int(count))
        self._update_badges()

    def set_converter_count(self, count: int) -> None:
        self._converter_count = max(0, int(count))
        self._update_badges()

    def set_mailpit_online(self, online: bool) -> None:
        self._mailpit_online = bool(online)
        self.refresh_theme()

    def set_advanced_override_count(self, count: int) -> None:
        self._advanced_override_count = max(0, int(count))
        self._update_badges()

    def set_plugins_status(
        self,
        *,
        installing: int | None = None,
        updates: int | None = None,
    ) -> None:
        if installing is not None:
            self._plugins_installing_count = max(0, int(installing))
        if updates is not None:
            self._plugins_update_count = max(0, int(updates))
        self._update_badges()

    def set_ffmpeg_ready(self, ready: bool) -> None:
        self._ffmpeg_ready = bool(ready)

    def _detect_default_image_engines(self) -> None:
        self._image_engine_gallery_dl = False
        self._image_engine_http2 = True

    def set_image_engine_status(self, status_or_engines=None, http2: bool = True) -> None:
        """Retain state for backwards compatibility; sidebar footer status rows are removed in v3.2."""
        if isinstance(status_or_engines, dict):
            self._image_engine_gallery_dl = bool(status_or_engines.get("gallery_dl", False))
            self._image_engine_http2 = bool(
                status_or_engines.get("httpx", False) or status_or_engines.get("curl_cffi", True)
            )
            self._image_engine_status_text = ""
        elif isinstance(status_or_engines, str):
            self._image_engine_status_text = status_or_engines.strip()
        else:
            self._image_engine_gallery_dl = bool(status_or_engines)
            self._image_engine_http2 = bool(http2)
            self._image_engine_status_text = ""

    def _update_badges(self) -> None:
        compact = self._compact
        self.queue_badge.setText(str(self._queue_count))
        self.queue_badge.setVisible(not compact and self._queue_count > 0)

        self.images_badge.setText(str(self._images_count))
        self.images_badge.setVisible(not compact and self._images_count > 0)

        self.session_badge.setText(str(self._session_count))
        self.session_badge.setVisible(not compact and self._session_count > 0)

        self.converter_badge.setText(str(self._converter_count))
        self.converter_badge.setVisible(not compact and self._converter_count > 0)

        self.advanced_badge.setText(str(self._advanced_override_count))
        self.advanced_badge.setVisible(not compact and self._advanced_override_count > 0)

        plugins_count = (
            self._plugins_installing_count
            if self._plugins_installing_count > 0
            else self._plugins_update_count
        )
        self.plugins_badge.setText(str(plugins_count))
        self.plugins_badge.setVisible(not compact and plugins_count > 0)

        show_dev = os.environ.get("AMEBA_DEV_UI", "").strip() == "1"
        self.mailpit_dot.setVisible(show_dev and not compact)

    def _apply_button_labels(self) -> None:
        dl_text = t("nav.downloader", "Downloader")
        img_text = t("nav.images", "Images")
        sess_text = t("nav.sessions", "Sessions")
        conv_text = t("nav.converter", "Converter")
        inbox_text = t("nav.test_inbox", "Test Inbox")
        plugins_text = t("plugins.nav_label", "Plugins")
        adv_text = t("nav.advanced_options", "Advanced")

        pairs = (
            (self.downloader_btn, dl_text),
            (self.images_btn, img_text),
            (self.sessions_btn, sess_text),
            (self.converter_btn, conv_text),
            (self.inbox_btn, inbox_text),
            (self.plugins_btn, plugins_text),
            (self.advanced_btn, adv_text),
        )
        for btn, label in pairs:
            btn.setToolTip(label)
            btn.setText("" if self._compact else f"  {label}")
        for pid in list(self._dynamic_plugin_buttons.keys()):
            self._apply_dynamic_button_presentation(pid)

    def retranslate_ui(self) -> None:
        if not _is_qt_valid(self) or not _is_qt_valid(getattr(self, "workspace_header", None)):
            self._disconnect_i18n()
            return
        self.workspace_header.setText(t("nav.workspace_section", "WORKSPACE"))
        self.developer_header.setText(t("nav.developer_section", "DEVELOPER"))
        self.collapse_btn.setToolTip(t("menu.toggle_sidebar", "Toggle sidebar"))
        self._apply_button_labels()

    def changeEvent(self, event):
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
        if getattr(self, "_applying_theme", False) or not _is_qt_valid(self):
            return
        self._applying_theme = True
        try:
            active_theme, tokens = _active_tokens(theme)
            font_tokens = app_font_tokens()

            hdr_font = QFont(self.workspace_header.font())
            hdr_font.setPointSize(max(MIN_FONT_SIZE, font_tokens["pt_sm"] - 1))
            hdr_font.setBold(True)
            for hdr in (self.workspace_header, self.developer_header):
                hdr.setFont(hdr_font)

            badge_font = QFont(self.queue_badge.font())
            badge_font.setPointSize(max(MIN_FONT_SIZE, font_tokens["pt_sm"] - 1))
            badge_font.setBold(True)

            neutral_badge_qss = (
                f"background: {tokens['surface_2']}; color: {tokens['text']}; "
                f"border: 1px solid {tokens['border']}; border-radius: 8px; padding: 0 5px;"
            )
            accent_badge_qss = (
                f"background: {tokens['accent']}; color: {tokens['accent_fg']}; "
                f"border: none; border-radius: 8px; padding: 0 5px;"
            )
            for badge in (self.queue_badge, self.images_badge, self.session_badge, self.converter_badge):
                badge.setFont(badge_font)
                badge.setStyleSheet(neutral_badge_qss)
            self.advanced_badge.setFont(badge_font)
            self.advanced_badge.setStyleSheet(accent_badge_qss)
            self.plugins_badge.setFont(badge_font)
            self.plugins_badge.setStyleSheet(accent_badge_qss)

            mailpit_color = tokens["success"] if self._mailpit_online else tokens["subtle"]
            self.mailpit_dot.setStyleSheet(f"background: {mailpit_color}; border-radius: 4px; border: none;")

            self._footer_sep.setStyleSheet(f"background: {tokens['border']}; border: none;")
            self.collapse_btn.setIcon(_sidebar_toggle_icon(tokens["muted"], self._compact, size=16))

            for btn, icon_name in (
                (self.downloader_btn, "download"),
                (self.images_btn, "images"),
                (self.sessions_btn, "account"),
                (self.converter_btn, "convert"),
                (self.inbox_btn, "mail"),
                (self.plugins_btn, "plus"),
                (self.advanced_btn, "settings"),
            ):
                btn.setIcon(themed_icon(icon_name, theme=active_theme, color=tokens["text"], size=18))
            for pid in list(self._dynamic_plugin_buttons.keys()):
                self._apply_dynamic_button_presentation(pid, theme=active_theme)
        finally:
            self._applying_theme = False


class QueueItemDelegate(QStyledItemDelegate):
    """Custom delegate for ``queue_table`` rendering elided Title+URL, color status, and inline 6px progress bar."""

    ROW_HEIGHT = 44

    def sizeHint(self, option, index):
        hint = super().sizeHint(option, index)
        return QSize(hint.width(), self.ROW_HEIGHT)

    @staticmethod
    def _status_color_for_item(index, tokens: dict) -> QColor:
        role = str(index.data(Qt.ItemDataRole.UserRole) or "").strip().lower()
        text = str(index.data(Qt.ItemDataRole.DisplayRole) or "").strip().lower()
        if role == "downloading" or text.startswith("downloading"):
            return QColor(tokens["info"])
        if role == "completed" or text.startswith("completed"):
            return QColor(tokens["success"])
        if role == "cancelled" or text.startswith("cancelled"):
            return QColor(tokens["warn"])
        if role == "paused" or text.startswith("paused"):
            return QColor(tokens["warn"])
        if role == "skipped" or text.startswith("skipped"):
            return QColor(tokens["warn"])
        if role == "failed" or text.startswith("failed"):
            return QColor(tokens["danger"])
        return QColor(tokens["text"])

    @staticmethod
    def _parse_percent(text: str) -> float | None:
        m = re.search(r"(\d+(?:\.\d+)?)\s*%", text or "")
        if not m:
            return None
        try:
            return max(0.0, min(100.0, float(m.group(1))))
        except ValueError:
            return None

    def paint(self, painter: QPainter, option, index):
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        _, tokens = _active_tokens()
        font_tokens = app_font_tokens()
        rect = option.rect

        # Row background (keep subtle selection tint so colored status & progress stay readable)
        if option.state & QStyle.StateFlag.State_Selected:
            painter.fillRect(rect, QColor(tokens["accent_soft_hex"]))
        elif option.state & QStyle.StateFlag.State_MouseOver:
            painter.fillRect(rect, QColor(tokens["surface_hover"]))
        elif index.row() % 2 == 1:
            painter.fillRect(rect, QColor(tokens["panel_bg"]))

        col = index.column()
        display_text = str(index.data(Qt.ItemDataRole.DisplayRole) or "")

        if col == 1:
            url_text = str(index.data(Qt.ItemDataRole.UserRole) or "")
            inner = rect.adjusted(8, 5, -8, -5)
            primary_font = QFont(option.font)
            primary_font.setPointSize(font_tokens["pt"])
            primary_font.setWeight(QFont.Weight.Medium)
            primary_fm = QFontMetrics(primary_font)

            if url_text and url_text != display_text:
                sub_font = QFont(font_tokens["mono_family"], max(MIN_FONT_SIZE, font_tokens["pt_sm"] - 1))
                sub_fm = QFontMetrics(sub_font)
                top_h = primary_fm.height()
                bot_h = sub_fm.height()
                total_h = top_h + bot_h + 2
                y0 = inner.y() + max(0, (inner.height() - total_h) // 2)

                painter.setFont(primary_font)
                painter.setPen(QColor(tokens["text"]))
                elided_title = primary_fm.elidedText(display_text, Qt.TextElideMode.ElideRight, inner.width())
                painter.drawText(
                    QRect(inner.x(), y0, inner.width(), top_h),
                    int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                    elided_title,
                )

                painter.setFont(sub_font)
                painter.setPen(QColor(tokens["muted"]))
                elided_url = sub_fm.elidedText(url_text, Qt.TextElideMode.ElideMiddle, inner.width())
                painter.drawText(
                    QRect(inner.x(), y0 + top_h + 2, inner.width(), bot_h),
                    int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                    elided_url,
                )
            else:
                painter.setFont(primary_font)
                painter.setPen(QColor(tokens["text"]))
                elided = primary_fm.elidedText(display_text, Qt.TextElideMode.ElideRight, inner.width())
                painter.drawText(
                    inner,
                    int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                    elided,
                )

        elif col == 2:
            inner = rect.adjusted(8, 4, -8, -4)
            status_font = QFont(option.font)
            status_font.setPointSize(font_tokens["pt_sm"])
            status_font.setWeight(QFont.Weight.DemiBold)
            painter.setFont(status_font)
            painter.setPen(self._status_color_for_item(index, tokens))
            fm = QFontMetrics(status_font)
            elided = fm.elidedText(display_text, Qt.TextElideMode.ElideRight, inner.width())
            painter.drawText(
                inner,
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                elided,
            )

        elif col == 3:
            inner = rect.adjusted(8, 4, -8, -4)
            pct = self._parse_percent(display_text)
            mono_font = QFont(font_tokens["mono_family"], font_tokens["pt_sm"])
            painter.setFont(mono_font)
            if pct is None:
                painter.setPen(QColor(tokens["muted"]))
                painter.drawText(inner, int(Qt.AlignmentFlag.AlignCenter), display_text or "—")
            else:
                label_w = 38
                bar_w = max(24, inner.width() - label_w - 8)
                bar_h = 6
                bar_y = inner.y() + (inner.height() - bar_h) / 2.0
                bar_rect = QRectF(float(inner.x()), float(bar_y), float(bar_w), float(bar_h))

                painter.setPen(QPen(QColor(tokens["border"]), 1.0))
                painter.setBrush(QColor(tokens["surface_2"]))
                painter.drawRoundedRect(bar_rect, 3.0, 3.0)

                if pct > 0.0:
                    fill_w = max(4.0, (bar_w - 1.0) * (pct / 100.0))
                    chunk_rect = QRectF(bar_rect.x() + 0.5, bar_rect.y() + 0.5, fill_w, bar_h - 1.0)
                    chunk_color = QColor(tokens["success"] if pct >= 100.0 else tokens["accent"])
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(chunk_color)
                    painter.drawRoundedRect(chunk_rect, 2.5, 2.5)

                painter.setPen(QColor(tokens["text"]))
                pct_rect = QRect(inner.x() + bar_w + 6, inner.y(), label_w, inner.height())
                painter.drawText(
                    pct_rect,
                    int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                    display_text,
                )

        else:
            inner = rect.adjusted(6, 4, -6, -4)
            mono_font = QFont(font_tokens["mono_family"], font_tokens["pt_sm"])
            painter.setFont(mono_font)
            painter.setPen(QColor(tokens["muted"] if display_text == "—" else tokens["text"]))
            align = Qt.AlignmentFlag.AlignCenter if col == 0 else (Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            painter.drawText(inner, int(align), display_text)

        painter.restore()


class AdvancedOptionsDrawer(QWidget):
    """Right-anchored responsive slide-over drawer overlay with scrim backdrop and 3 segmented sub-tabs."""

    PANEL_WIDTH = 600

    opened = Signal()
    closed = Signal()
    tab_changed = Signal(int)
    help_requested = Signal()
    reset_requested = Signal()
    overrides_changed = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._is_open = False
        self._closing = False
        self._current_tab = 0
        self._applying_theme = False
        self._i18n_connected = False
        self._dynamic_plugin_buttons: dict[str, QPushButton] = {}
        self._dynamic_plugin_meta: dict[str, dict[str, object]] = {}

        self.setVisible(False)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)

        # Scrim backdrop
        self.scrim = QWidget(self)
        self.scrim.setObjectName("DrawerScrim")
        self.scrim.installEventFilter(self)
        self._scrim_opacity = QGraphicsOpacityEffect(self.scrim)
        self._scrim_opacity.setOpacity(0.0)
        self.scrim.setGraphicsEffect(self._scrim_opacity)

        # Slide-over panel
        self.panel = QFrame(self)
        self.panel.setObjectName("DrawerPanel")

        self._anim_group = QParallelAnimationGroup(self)
        self._panel_anim = QPropertyAnimation(self.panel, b"pos", self)
        self._scrim_anim = QPropertyAnimation(self._scrim_opacity, b"opacity", self)
        for anim in (self._panel_anim, self._scrim_anim):
            anim.setDuration(200)
            anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            self._anim_group.addAnimation(anim)
        self._anim_group.finished.connect(self._on_anim_finished)

        self._esc_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._esc_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._esc_shortcut.activated.connect(self.close_drawer)

        self._init_ui()
        self.refresh_theme()
        self.retranslate_ui()
        self.sync_geometry()

        try:
            i18n.language_changed.connect(self.retranslate_ui)
            self._i18n_connected = True
        except Exception:
            pass
        self.destroyed.connect(self._disconnect_i18n)

    def _disconnect_i18n(self, *_args):
        if not getattr(self, "_i18n_connected", False):
            return
        self._i18n_connected = False
        try:
            i18n.language_changed.disconnect(self.retranslate_ui)
        except (RuntimeError, TypeError):
            pass

    def _init_ui(self):
        panel_layout = QVBoxLayout(self.panel)
        panel_layout.setContentsMargins(20, 16, 20, 16)
        panel_layout.setSpacing(12)

        # Header
        header_row = QHBoxLayout()
        header_row.setSpacing(8)
        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        self.title_lbl = QLabel(self.panel)
        self.title_lbl.setObjectName("sectionTitle")
        self.subtitle_lbl = QLabel(self.panel)
        self.subtitle_lbl.setObjectName("muted")
        self.subtitle_lbl.setWordWrap(True)
        title_col.addWidget(self.title_lbl)
        title_col.addWidget(self.subtitle_lbl)
        header_row.addLayout(title_col, 1)

        self.drawer_help_btn = QToolButton(self.panel)
        self.drawer_help_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.drawer_help_btn.setIconSize(QSize(15, 15))
        self.drawer_help_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.drawer_help_btn.clicked.connect(self.help_requested.emit)
        header_row.addWidget(self.drawer_help_btn, 0, Qt.AlignmentFlag.AlignTop)

        self.close_icon_btn = QToolButton(self.panel)
        self.close_icon_btn.setAutoRaise(True)
        self.close_icon_btn.setFixedSize(32, 32)
        self.close_icon_btn.setIconSize(QSize(16, 16))
        self.close_icon_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_icon_btn.clicked.connect(lambda: self.close_drawer())
        header_row.addWidget(self.close_icon_btn, 0, Qt.AlignmentFlag.AlignTop)
        panel_layout.addLayout(header_row)

        # Segmented pill sub-tabs
        tab_bar_frame = QFrame(self.panel)
        tab_bar_frame.setObjectName("DrawerTabBar")
        self._tab_bar_frame = tab_bar_frame
        tab_row = QHBoxLayout(tab_bar_frame)
        tab_row.setContentsMargins(4, 4, 4, 4)
        tab_row.setSpacing(4)

        self.drawer_tab_auth = QPushButton(tab_bar_frame)
        self.drawer_tab_convert = QPushButton(tab_bar_frame)
        self.drawer_tab_ffmpeg = QPushButton(tab_bar_frame)
        self._tab_buttons = (
            self.drawer_tab_auth,
            self.drawer_tab_convert,
            self.drawer_tab_ffmpeg,
        )
        for idx, btn in enumerate(self._tab_buttons):
            btn.setObjectName("pillTab")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _checked=False, i=idx: self.set_current_tab(i))
            tab_row.addWidget(btn, 1)
        panel_layout.addWidget(tab_bar_frame)

        # Scrollable stacked body
        self.scroll_area = QScrollArea(self.panel)
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll_area.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll_area.setStyleSheet("QScrollArea { background: transparent; border: none; }")

        self.stack = QStackedWidget()
        self.stack.setMinimumWidth(0)
        self.stack.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.MinimumExpanding)
        self.stack.setStyleSheet("QStackedWidget { background: transparent; }")

        self.page_auth = QWidget()
        self.page_convert = QWidget()
        self.page_ffmpeg = QWidget()
        self._page_layouts: list[QVBoxLayout] = []
        for page in (self.page_auth, self.page_convert, self.page_ffmpeg):
            page.setMinimumWidth(0)
            page.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            page.setStyleSheet("background: transparent;")
            lay = QVBoxLayout(page)
            lay.setContentsMargins(6, 6, 10, 20)
            lay.setSpacing(12)
            self._page_layouts.append(lay)
            self.stack.addWidget(page)

        self.scroll_area.setWidget(self.stack)
        panel_layout.addWidget(self.scroll_area, 1)

        # Footer
        self._footer_sep = QFrame(self.panel)
        self._footer_sep.setFixedHeight(1)
        self._footer_sep.setFrameShape(QFrame.Shape.NoFrame)
        panel_layout.addWidget(self._footer_sep)

        footer_row = QHBoxLayout()
        footer_row.setSpacing(8)
        self.reset_btn = QPushButton(self.panel)
        self.reset_btn.clicked.connect(self.reset_requested.emit)
        self.done_btn = QPushButton(self.panel)
        self.done_btn.setObjectName("primary")
        self.done_btn.clicked.connect(lambda: self.close_drawer())
        footer_row.addWidget(self.reset_btn)
        footer_row.addStretch(1)
        footer_row.addWidget(self.done_btn)
        panel_layout.addLayout(footer_row)

        self.set_current_tab(0)

    def _clear_layout_widgets(self, layout: QVBoxLayout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)

    def set_tab_contents(
        self,
        auth_widget: QWidget | None = None,
        convert_widget: QWidget | None = None,
        ffmpeg_widget: QWidget | None = None,
    ) -> None:
        """Mount custom page widgets into the 3 drawer sub-tabs cleanly."""
        for idx, widget in enumerate((auth_widget, convert_widget, ffmpeg_widget)):
            if widget is None:
                continue
            widget.setMinimumWidth(0)
            lay = self._page_layouts[idx]
            self._clear_layout_widgets(lay)
            lay.addWidget(widget)
            lay.addStretch(1)
        self._sync_stack_page_policies()
        sync_widget_tree_palettes(self)

    set_tab_widgets = set_tab_contents

    def _sync_stack_page_policies(self) -> None:
        current = self.stack.currentIndex()
        for i in range(self.stack.count()):
            page = self.stack.widget(i)
            if page is None:
                continue
            if i == current:
                page.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            else:
                page.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.stack.updateGeometry()
        self.scroll_area.updateGeometry()

    def set_current_tab(self, index: int) -> None:
        idx = max(0, min(len(self._tab_buttons) - 1, int(index)))
        self._current_tab = idx
        self.stack.setCurrentIndex(idx)
        self._sync_stack_page_policies()
        for i, btn in enumerate(self._tab_buttons):
            active = i == idx
            btn.setChecked(active)
            btn.setProperty("active", "true" if active else "false")
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        self.tab_changed.emit(idx)

    def current_tab(self) -> int:
        return self._current_tab

    def is_open(self) -> bool:
        return self._is_open

    def _panel_width_for(self, total_width: int) -> int:
        if total_width <= 0:
            return self.PANEL_WIDTH
        scaled = int(total_width * 0.52)
        if scaled >= self.PANEL_WIDTH:
            target = self.PANEL_WIDTH
        else:
            target = max(320, min(620, scaled))
        return min(target, max(1, total_width - 24))

    def sync_geometry(self) -> None:
        parent = self.parentWidget()
        if parent is None:
            return
        top_offset = 0
        menu_fn = getattr(parent, "menuWidget", None)
        if callable(menu_fn):
            mw = menu_fn()
            if mw is not None and mw.isVisible():
                top_offset = mw.height()

        w = max(1, parent.width())
        h = max(1, parent.height() - top_offset)
        self.setGeometry(0, top_offset, w, h)
        self.scrim.setGeometry(0, 0, w, h)

        panel_w = self._panel_width_for(w)
        if self._is_open and not self._closing:
            panel_x = w - panel_w
        else:
            panel_x = w
        self.panel.setGeometry(panel_x, 0, panel_w, h)

    def open_drawer(self, tab_index: int | None = None, animate: bool = True) -> None:
        if tab_index is not None:
            self.set_current_tab(tab_index)

        self._anim_group.stop()
        self._closing = False
        self._is_open = True

        self.sync_geometry()
        w = max(1, self.width())
        h = max(1, self.height())
        panel_w = self._panel_width_for(w)
        target_x = w - panel_w
        self.panel.resize(panel_w, h)

        self.show()
        self.raise_()
        self.setFocus(Qt.FocusReason.PopupFocusReason)

        if animate:
            start_x = self.panel.x() if self.panel.x() > target_x else w
            self.panel.move(start_x, 0)
            self._panel_anim.setStartValue(QPoint(start_x, 0))
            self._panel_anim.setEndValue(QPoint(target_x, 0))
            self._scrim_anim.setStartValue(float(self._scrim_opacity.opacity()))
            self._scrim_anim.setEndValue(1.0)
            self._anim_group.start()
        else:
            self.panel.move(target_x, 0)
            self._scrim_opacity.setOpacity(1.0)

        self.opened.emit()

    def close_drawer(self, animate: bool = True) -> None:
        if not self._is_open and not self.isVisible():
            return

        self._anim_group.stop()
        self._is_open = False
        w = max(1, self.width())

        if animate and self.isVisible():
            self._closing = True
            self._panel_anim.setStartValue(self.panel.pos())
            self._panel_anim.setEndValue(QPoint(w, 0))
            self._scrim_anim.setStartValue(float(self._scrim_opacity.opacity()))
            self._scrim_anim.setEndValue(0.0)
            self._anim_group.start()
        else:
            self._closing = False
            self._scrim_opacity.setOpacity(0.0)
            self.panel.move(w, 0)
            self.hide()
            self.closed.emit()

    def _on_anim_finished(self) -> None:
        if self._closing and not self._is_open:
            self._closing = False
            self.hide()
            self.closed.emit()

    def eventFilter(self, watched, event):
        if watched is self.scrim and event is not None and event.type() == QEvent.Type.MouseButtonPress:
            self.close_drawer()
            return True
        return super().eventFilter(watched, event)

    def keyPressEvent(self, event):
        if event is not None and event.key() == Qt.Key.Key_Escape:
            self.close_drawer()
            event.accept()
            return
        super().keyPressEvent(event)

    def changeEvent(self, event):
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

    def retranslate_ui(self) -> None:
        if not _is_qt_valid(self) or not _is_qt_valid(getattr(self, "title_lbl", None)):
            self._disconnect_i18n()
            return
        self.title_lbl.setText(t("drawer.title", "Advanced Options"))
        self.subtitle_lbl.setText(
            t("drawer.subtitle", "Authentication, conversion, trimming, and FFmpeg settings")
        )
        self.drawer_help_btn.setText(t("home.help_btn", "Help"))
        self.drawer_help_btn.setToolTip(t("home.help_btn", "Help"))
        self.close_icon_btn.setToolTip(t("drawer.close_tooltip", "Close (Esc)"))
        self.drawer_tab_auth.setText(_escape_qt_amp(t("drawer.tab_auth", "Auth & Media")))
        self.drawer_tab_convert.setText(_escape_qt_amp(t("drawer.tab_convert", "Conversion & Trim")))
        self.drawer_tab_ffmpeg.setText(_escape_qt_amp(t("drawer.tab_ffmpeg", "FFmpeg & Libraries")))
        self.reset_btn.setText(_escape_qt_amp(t("drawer.reset_btn", "Reset Defaults")))
        self.done_btn.setText(_escape_qt_amp(t("drawer.done_btn", "Done")))

    def refresh_theme(self, theme=None) -> None:
        if getattr(self, "_applying_theme", False) or not _is_qt_valid(self):
            return
        self._applying_theme = True
        try:
            active_theme, tokens = _active_tokens(theme)
            scrim_base = QColor(tokens["text"] if tokens["is_light"] else tokens["log_background"])
            scrim_alpha = 95 if tokens["is_light"] else 165
            scrim_bg = f"rgba({scrim_base.red()}, {scrim_base.green()}, {scrim_base.blue()}, {scrim_alpha})"
            self.scrim.setStyleSheet(f"background: {scrim_bg}; border: none;")

            self._tab_bar_frame.setStyleSheet(
                f"QFrame#DrawerTabBar {{ background: {tokens['surface_2']}; "
                f"border: 1px solid {tokens['border']}; border-radius: 9px; }}"
            )
            self._footer_sep.setStyleSheet(f"background: {tokens['border']}; border: none;")

            self.drawer_help_btn.setIcon(
                themed_icon("help", theme=active_theme, color=tokens["text"], size=15)
            )
            self.close_icon_btn.setStyleSheet(
                "QToolButton { padding: 0px; min-width: 30px; min-height: 30px; "
                "max-width: 30px; max-height: 30px; border-radius: 8px; "
                "border: 1px solid transparent; background: transparent; }"
                f"QToolButton:hover {{ background: {tokens['surface_hover']}; border-color: {tokens['border']}; }}"
                f"QToolButton:pressed {{ background: {tokens['surface_2']}; border-color: {tokens['border_strong']}; }}"
            )
            self.close_icon_btn.setIcon(
                themed_icon("close", theme=active_theme, color=tokens["text"], size=16)
            )
            done_icon_color = tokens["accent_fg"]
            self.done_btn.setIcon(
                themed_icon("check", theme=active_theme, color=done_icon_color, size=15)
            )
            self.done_btn.setIconSize(QSize(15, 15))
            sync_widget_tree_palettes(self, active_theme)
        finally:
            self._applying_theme = False


class QueueRestoreBanner(QFrame):
    """Inline theme-aware banner offering crash-safe recovery of unfinished queue jobs."""

    restore_requested = Signal()
    dismiss_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("queueRestoreBanner")
        self._unfinished_count = 0
        self._applying_theme = False
        self._i18n_connected = False
        self._dynamic_plugin_buttons: dict[str, QPushButton] = {}
        self._dynamic_plugin_meta: dict[str, dict[str, object]] = {}

        self.hide()
        self._build_ui()
        self.refresh_theme()
        self._update_text()

        try:
            i18n.language_changed.connect(self.retranslate_ui)
            self._i18n_connected = True
        except Exception:
            pass
        self.destroyed.connect(self._disconnect_i18n)

    def _disconnect_i18n(self, *_args):
        if not getattr(self, "_i18n_connected", False):
            return
        self._i18n_connected = False
        try:
            i18n.language_changed.disconnect(self.retranslate_ui)
        except (RuntimeError, TypeError):
            pass

    def _build_ui(self):
        row = QHBoxLayout(self)
        row.setContentsMargins(12, 5, 12, 5)
        row.setSpacing(10)

        self.icon_label = QLabel(self)
        self.icon_label.setObjectName("restoreIcon")
        self.icon_label.setFixedSize(20, 20)
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        row.addWidget(self.icon_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self.message_label = QLabel(self)
        self.message_label.setObjectName("restoreMessage")
        self.message_label.setWordWrap(True)
        row.addWidget(self.message_label, 1)

        self.restore_btn = QPushButton(self)
        self.restore_btn.setObjectName("primary")
        self.restore_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.restore_btn.clicked.connect(self.restore_requested.emit)
        row.addWidget(self.restore_btn, 0)

        self.dismiss_btn = QPushButton(self)
        self.dismiss_btn.setObjectName("restoreDismissBtn")
        self.dismiss_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.dismiss_btn.clicked.connect(self._on_dismiss_clicked)
        row.addWidget(self.dismiss_btn, 0)

    def _on_dismiss_clicked(self):
        self._unfinished_count = 0
        self.hide()
        self.dismiss_requested.emit()

    def _update_text(self):
        count = max(0, int(self._unfinished_count))
        self.message_label.setText(
            t(
                "queue.restore_banner_msg",
                "Found {n} unfinished download(s) from your previous session.",
                n=count,
            )
        )
        self.restore_btn.setText(t("queue.restore_btn", "Restore Queue"))
        self.dismiss_btn.setText(t("queue.dismiss_btn", "Dismiss"))

    def show_unfinished(self, count: int) -> None:
        self._unfinished_count = max(0, int(count))
        if self._unfinished_count <= 0:
            self.hide()
            return
        self._update_text()
        self.refresh_theme()
        self.show()

    def retranslate_ui(self, _lang_code=None) -> None:
        if not _is_qt_valid(self) or not _is_qt_valid(getattr(self, "message_label", None)):
            self._disconnect_i18n()
            return
        self._update_text()

    def changeEvent(self, event):
        super().changeEvent(event)
        if (
            not is_applying_theme()
            and event is not None
            and event.type() in (
                QEvent.Type.PaletteChange,
                QEvent.Type.ApplicationPaletteChange,
                QEvent.Type.FontChange,
            )
        ):
            self.refresh_theme()

    def refresh_theme(self, theme=None) -> None:
        if getattr(self, "_applying_theme", False) or not _is_qt_valid(self):
            return
        self._applying_theme = True
        try:
            active_theme, tokens = _active_tokens(theme)
            font_tokens = app_font_tokens()
            base_pt = max(8, int(font_tokens["pt"]))
            self.setStyleSheet(
                f"""
                QFrame#queueRestoreBanner {{
                    background-color: {tokens['panel_bg']};
                    border: 1px solid {tokens['border_strong']};
                    border-radius: 6px;
                }}
                QFrame#queueRestoreBanner QLabel#restoreMessage {{
                    background: transparent;
                    color: {tokens['text']};
                    font-size: {base_pt}pt;
                    font-weight: 600;
                }}
                QFrame#queueRestoreBanner QPushButton {{
                    padding: 4px 12px;
                    min-height: 18px;
                }}
                """
            )
            pm = themed_icon("history", theme=active_theme, color=tokens["info"], size=18).pixmap(18, 18)
            if not pm.isNull():
                self.icon_label.setText("")
                self.icon_label.setPixmap(pm)
            if hasattr(self, "restore_btn"):
                self.restore_btn.setIcon(
                    themed_icon("history", theme=active_theme, color=tokens["accent_fg"], size=15)
                )
                self.restore_btn.setIconSize(QSize(15, 15))
            if hasattr(self, "dismiss_btn"):
                self.dismiss_btn.setIcon(
                    themed_icon("cancel", theme=active_theme, color=tokens["text"], size=15)
                )
                self.dismiss_btn.setIconSize(QSize(15, 15))
        finally:
            self._applying_theme = False
