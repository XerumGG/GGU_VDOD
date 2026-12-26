"""Smart clipboard watcher and non-activating quick-queue corner toast."""

from __future__ import annotations

import hashlib
import logging
from typing import Any

from PySide6.QtCore import QEasingCurve, QObject, QPropertyAnimation, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QFont, QFontMetrics
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
)
from shiboken6 import isValid as _is_qt_valid

from ...core.url_utils import MAX_MEDIA_URL_LENGTH, clean_url, detect_platform_label, is_supported_media_url
from ...services.i18n import i18n, t
from .theme import (
    MIN_FONT_SIZE,
    app_font_tokens,
    normalize_theme,
    sync_widget_tree_palettes,
    theme_palette_tokens,
)

logger = logging.getLogger(__name__)


class ClipboardQuickQueueToast(QFrame):
    """Frameless, non-activating bottom-right toast for detected clipboard media URLs."""

    AUTO_HIDE_MS = 6000
    FADE_DURATION_MS = 220

    queue_requested = Signal(str)
    download_requested = Signal(str)
    dismissed = Signal()

    def __init__(self, parent=None, *, auto_hide_ms: int = AUTO_HIDE_MS):
        super().__init__(
            parent,
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint,
        )
        self.setObjectName("ClipboardToast")
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self._url: str = ""
        self._platform: str = ""
        self._auto_hide_ms = max(250, int(auto_hide_ms))
        self._remaining_ms = self._auto_hide_ms
        self._hovered = False
        self._fade_out_connected = False
        self._applying_theme = False
        self._i18n_connected = False

        self._dismiss_timer = QTimer(self)
        self._dismiss_timer.setSingleShot(True)
        self._dismiss_timer.setInterval(self._auto_hide_ms)
        self._dismiss_timer.timeout.connect(self.start_fade_out)

        self._fade_anim = QPropertyAnimation(self, b"windowOpacity", self)
        self._fade_anim.setDuration(self.FADE_DURATION_MS)
        self._fade_anim.setEasingCurve(QEasingCurve.Type.OutCubic)

        self._build_ui()
        self.refresh_theme()
        self.retranslate_ui()

        try:
            i18n.language_changed.connect(self.retranslate_ui)
            self._i18n_connected = True
        except Exception:
            pass
        self.destroyed.connect(self._disconnect_i18n)

    @property
    def url(self) -> str:
        return self._url

    @property
    def platform(self) -> str:
        return self._platform

    def _disconnect_i18n(self, *_args) -> None:
        if not getattr(self, "_i18n_connected", False):
            return
        self._i18n_connected = False
        try:
            i18n.language_changed.disconnect(self.retranslate_ui)
        except (RuntimeError, TypeError):
            pass

    def _build_ui(self) -> None:
        self.setFixedWidth(360)

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(8)

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(8)

        self.platform_badge = QLabel(self)
        self.platform_badge.setObjectName("ClipboardPlatformBadge")
        self.platform_badge.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        top_row.addWidget(self.platform_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        self.url_label = QLabel(self)
        self.url_label.setObjectName("ClipboardUrlLabel")
        self.url_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        top_row.addWidget(self.url_label, 1, Qt.AlignmentFlag.AlignVCenter)

        self.dismiss_btn = QPushButton("×", self)
        self.dismiss_btn.setObjectName("ClipboardDismissBtn")
        self.dismiss_btn.setFixedSize(24, 24)
        self.dismiss_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.dismiss_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.dismiss_btn.clicked.connect(self.dismiss)
        top_row.addWidget(self.dismiss_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        root.addLayout(top_row)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(8)
        btn_row.addStretch(1)

        self.queue_btn = QPushButton(self)
        self.queue_btn.setObjectName("ClipboardQueueBtn")
        self.queue_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.queue_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.queue_btn.clicked.connect(self._on_queue_clicked)
        btn_row.addWidget(self.queue_btn)

        self.download_btn = QPushButton(self)
        self.download_btn.setObjectName("primary")
        self.download_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.download_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.download_btn.clicked.connect(self._on_download_clicked)
        btn_row.addWidget(self.download_btn)

        root.addLayout(btn_row)

    def _update_elided_url(self) -> None:
        if not _is_qt_valid(self) or not _is_qt_valid(self.url_label):
            return
        available_w = max(120, self.width() - self.platform_badge.sizeHint().width() - 68)
        fm = QFontMetrics(self.url_label.font())
        elided = fm.elidedText(self._url, Qt.TextElideMode.ElideMiddle, available_w)
        self.url_label.setText(elided)
        self.url_label.setToolTip(self._url)

    def _position_bottom_right(self) -> None:
        parent = self.parentWidget()
        screen = None
        if parent is not None and parent.windowHandle() is not None:
            screen = parent.windowHandle().screen()
        if screen is None:
            screen = QApplication.primaryScreen()
        geo = screen.availableGeometry() if screen is not None else QRect(0, 0, 1280, 720)
        self.adjustSize()
        x = max(geo.left() + 12, geo.right() - self.width() - 18)
        y = max(geo.top() + 12, geo.bottom() - self.height() - 18)
        self.move(x, y)

    def show_url(self, url: str, platform: str = "") -> None:
        cleaned = str(url or "").strip()
        if not cleaned:
            return
        self._url = cleaned
        self._platform = platform or detect_platform_label(cleaned) or "Media"
        self.platform_badge.setText(self._platform)
        self.refresh_theme()
        self._update_elided_url()
        self._position_bottom_right()

        self._disconnect_fade_finished()
        self._fade_anim.stop()
        self.setWindowOpacity(1.0)
        self._remaining_ms = self._auto_hide_ms
        self._hovered = False

        self.show()
        self.raise_()
        self._dismiss_timer.start(self._auto_hide_ms)

    def _on_queue_clicked(self) -> None:
        target = self._url
        self.stop()
        self.hide()
        if target:
            self.queue_requested.emit(target)

    def _on_download_clicked(self) -> None:
        target = self._url
        self.stop()
        self.hide()
        if target:
            self.download_requested.emit(target)

    def dismiss(self) -> None:
        self.stop()
        self.hide()
        self.dismissed.emit()

    def _disconnect_fade_finished(self) -> None:
        if self._fade_out_connected:
            self._fade_out_connected = False
            try:
                self._fade_anim.finished.disconnect(self._on_fade_out_finished)
            except (RuntimeError, TypeError):
                pass

    def start_fade_out(self) -> None:
        if not _is_qt_valid(self) or not self.isVisible():
            return
        self._dismiss_timer.stop()
        self._disconnect_fade_finished()
        self._fade_anim.stop()
        self._fade_anim.setDuration(self.FADE_DURATION_MS)
        self._fade_anim.setStartValue(float(self.windowOpacity()))
        self._fade_anim.setEndValue(0.0)
        self._fade_anim.finished.connect(self._on_fade_out_finished)
        self._fade_out_connected = True
        self._fade_anim.start()

    def _on_fade_out_finished(self) -> None:
        self._disconnect_fade_finished()
        if _is_qt_valid(self):
            self.hide()
            self.dismissed.emit()

    def enterEvent(self, event) -> None:
        self._hovered = True
        if self._dismiss_timer.isActive():
            rem = self._dismiss_timer.remainingTime()
            if rem > 0:
                self._remaining_ms = max(200, rem)
            self._dismiss_timer.stop()
        if self._fade_anim.state() == QPropertyAnimation.State.Running:
            self._disconnect_fade_finished()
            self._fade_anim.stop()
            self.setWindowOpacity(1.0)
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        if self.isVisible() and not self._dismiss_timer.isActive():
            self._dismiss_timer.start(max(200, self._remaining_ms))
        super().leaveEvent(event)

    def stop(self) -> None:
        if _is_qt_valid(self._dismiss_timer):
            self._dismiss_timer.stop()
        self._disconnect_fade_finished()
        if _is_qt_valid(self._fade_anim):
            self._fade_anim.stop()

    def closeEvent(self, event) -> None:
        self.stop()
        self._disconnect_i18n()
        super().closeEvent(event)

    def retranslate_ui(self, _lang_code=None) -> None:
        if not _is_qt_valid(self) or not _is_qt_valid(getattr(self, "queue_btn", None)):
            self._disconnect_i18n()
            return
        self.queue_btn.setText(t("clipboard.queue_btn", "Queue"))
        self.download_btn.setText(t("clipboard.download_now_btn", "Download Now"))
        self.dismiss_btn.setToolTip(t("clipboard.dismiss_tooltip", "Dismiss"))

    def refresh_theme(self, theme=None) -> None:
        if getattr(self, "_applying_theme", False) or not _is_qt_valid(self):
            return
        self._applying_theme = True
        try:
            app = QApplication.instance()
            raw_theme = theme if isinstance(theme, dict) else (app.property("ggu_theme") if app is not None else None)
            resolved = normalize_theme(raw_theme if isinstance(raw_theme, dict) else None)
            tokens = theme_palette_tokens(resolved)
            font_tokens = app_font_tokens(app)
            fz = font_tokens["pt"]
            fz_sm = max(MIN_FONT_SIZE, font_tokens["pt_sm"])

            badge_font = QFont(font_tokens["family"], fz_sm)
            badge_font.setBold(True)
            self.platform_badge.setFont(badge_font)

            url_font = QFont(font_tokens["mono_family"], fz_sm)
            self.url_label.setFont(url_font)

            self.setStyleSheet(
                f"""
                QFrame#ClipboardToast {{
                    background: {tokens['panel_bg']};
                    color: {tokens['text']};
                    border: 1px solid {tokens['border_strong']};
                    border-radius: 10px;
                }}
                QLabel#ClipboardPlatformBadge {{
                    background: {tokens['accent_soft_hex']};
                    color: {tokens['text']};
                    border: 1px solid {tokens['border_strong']};
                    border-radius: 6px;
                    padding: 2px 8px;
                    font-size: {fz_sm}pt;
                    font-weight: 700;
                }}
                QLabel#ClipboardUrlLabel {{
                    background: transparent;
                    color: {tokens['muted']};
                    font-size: {fz_sm}pt;
                }}
                QFrame#ClipboardToast QPushButton {{
                    background: {tokens['surface_2']};
                    color: {tokens['text']};
                    border: 1px solid {tokens['border']};
                    border-radius: 7px;
                    padding: 4px 10px;
                    font-size: {fz_sm}pt;
                    min-height: 22px;
                }}
                QFrame#ClipboardToast QPushButton:hover {{
                    background: {tokens['surface_hover']};
                    border-color: {tokens['border_strong']};
                }}
                QFrame#ClipboardToast QPushButton#primary {{
                    background: {tokens['accent']};
                    color: {tokens['accent_fg']};
                    border: 1px solid {tokens['accent']};
                    font-weight: 600;
                }}
                QFrame#ClipboardToast QPushButton#primary:hover {{
                    background: {tokens['accent_hover']};
                    border-color: {tokens['accent_hover']};
                }}
                QFrame#ClipboardToast QPushButton#ClipboardDismissBtn {{
                    background: transparent;
                    border: 1px solid transparent;
                    border-radius: 6px;
                    padding: 0px;
                    min-height: 22px;
                    font-size: {fz}pt;
                    font-weight: 600;
                }}
                QFrame#ClipboardToast QPushButton#ClipboardDismissBtn:hover {{
                    background: {tokens['surface_hover']};
                    border-color: {tokens['border']};
                }}
                """
            )
            self._update_elided_url()
            sync_widget_tree_palettes(self, resolved)
        finally:
            self._applying_theme = False


class SmartClipboardWatcher(QObject):
    """Debounced clipboard monitor that surfaces supported media URLs via quick-queue toast."""

    DEBOUNCE_MS = 350

    media_url_detected = Signal(str, str)
    queue_requested = Signal(str)
    download_requested = Signal(str)

    def __init__(
        self,
        parent=None,
        *,
        clipboard: Any = None,
        toast: ClipboardQuickQueueToast | None = None,
        enabled: bool = False,
        auto_start: bool = False,
        debounce_ms: int = DEBOUNCE_MS,
    ):
        super().__init__(parent)
        self._clipboard = clipboard if clipboard is not None else QApplication.clipboard()
        self._enabled = bool(enabled)
        self._auto_start = bool(auto_start)
        self._suppress_next_change = False
        self._last_seen_hash: str | None = None
        self._clipboard_connected = False

        self._debounce_timer = QTimer(self)
        self._debounce_timer.setSingleShot(True)
        self._debounce_timer.setInterval(max(50, int(debounce_ms)))
        self._debounce_timer.timeout.connect(self._process_clipboard)

        self._owns_toast = toast is None
        self.toast = toast if toast is not None else ClipboardQuickQueueToast()
        self.toast.queue_requested.connect(self.queue_requested.emit)
        self.toast.download_requested.connect(self.download_requested.emit)

        if self._clipboard is not None and hasattr(self._clipboard, "dataChanged"):
            try:
                self._clipboard.dataChanged.connect(self._on_clipboard_data_changed)
                self._clipboard_connected = True
            except Exception as exc:
                logger.debug("Could not connect clipboard dataChanged: %s", exc)

    def is_enabled(self) -> bool:
        return self._enabled

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)
        if not self._enabled:
            self._debounce_timer.stop()
            self._suppress_next_change = False
            if _is_qt_valid(self.toast):
                self.toast.stop()
                self.toast.hide()

    def is_auto_start(self) -> bool:
        return self._auto_start

    def set_auto_start(self, auto_start: bool) -> None:
        self._auto_start = bool(auto_start)

    def suppress_next_change(self) -> None:
        """Ignore the very next clipboard ``dataChanged`` event caused by an in-app copy."""
        if self._enabled:
            self._suppress_next_change = True

    def reset_dedupe(self) -> None:
        """Clear the last-seen URL hash so identical URLs can be surfaced again."""
        self._last_seen_hash = None

    def refresh_theme(self, theme=None) -> None:
        if _is_qt_valid(self.toast):
            self.toast.refresh_theme(theme)

    def retranslate_ui(self) -> None:
        if _is_qt_valid(self.toast):
            self.toast.retranslate_ui()

    def _on_clipboard_data_changed(self) -> None:
        if not self._enabled:
            self._suppress_next_change = False
            return
        if self._suppress_next_change:
            self._suppress_next_change = False
            return
        self._debounce_timer.start()

    @staticmethod
    def _hash_url(url: str) -> str:
        return hashlib.sha256(url.encode("utf-8")).hexdigest()

    def _read_clipboard_text(self) -> str:
        if self._clipboard is None:
            return ""
        try:
            raw = self._clipboard.text()
        except Exception as exc:
            logger.debug("Clipboard text read failed safely: %s", exc)
            return ""
        return raw if isinstance(raw, str) else ""

    def _process_clipboard(self) -> None:
        if not self._enabled:
            return
        if self._suppress_next_change:
            self._suppress_next_change = False
            return

        raw_text = self._read_clipboard_text()
        if not raw_text or len(raw_text) > MAX_MEDIA_URL_LENGTH:
            return

        candidate = raw_text.strip()
        if not candidate or len(candidate) > MAX_MEDIA_URL_LENGTH:
            return
        if not is_supported_media_url(candidate):
            return

        cleaned = clean_url(candidate)
        if not cleaned or len(cleaned) > MAX_MEDIA_URL_LENGTH:
            return
        platform = detect_platform_label(cleaned)
        if not platform:
            return

        url_hash = self._hash_url(cleaned)
        if url_hash == self._last_seen_hash:
            return
        self._last_seen_hash = url_hash

        self.media_url_detected.emit(cleaned, platform)
        if self._auto_start:
            self.download_requested.emit(cleaned)
        elif _is_qt_valid(self.toast):
            self.toast.show_url(cleaned, platform)

    def stop(self) -> None:
        if _is_qt_valid(self._debounce_timer):
            self._debounce_timer.stop()
        if self._clipboard_connected and self._clipboard is not None and hasattr(self._clipboard, "dataChanged"):
            self._clipboard_connected = False
            try:
                self._clipboard.dataChanged.disconnect(self._on_clipboard_data_changed)
            except (RuntimeError, TypeError):
                pass
        if _is_qt_valid(self.toast):
            self.toast.stop()
            self.toast.close()
            if getattr(self, "_owns_toast", False):
                self.toast.deleteLater()
