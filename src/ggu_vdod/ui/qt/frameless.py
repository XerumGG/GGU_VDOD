"""Frameless window chrome, Windows 11 Snap Layouts integration, and custom title bar."""

from __future__ import annotations

import os
import sys

from PySide6.QtCore import QEvent, QPoint, QSignalBlocker, QSize, Qt, Signal
from PySide6.QtGui import QColor, QCursor, QFont, QFontMetrics, QIcon
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenuBar,
    QSizePolicy,
    QToolButton,
)
from qframelesswindow import TitleBarBase
from qframelesswindow.titlebar.title_bar_buttons import TitleBarButtonState
from qframelesswindow.utils import toggleMaxState

from .icons import app_logo_pixmap, themed_icon
from .theme import THEME_PRESETS, is_applying_theme, normalize_theme, sync_widget_tree_palettes, theme_palette_tokens

if sys.platform == "win32":
    from ctypes.wintypes import MSG
    import win32con
    import win32gui
    from qframelesswindow.windows import WindowsFramelessMainWindow
else:  # pragma: no cover - non-Windows platforms
    MSG = None
    win32con = None
    win32gui = None
    WindowsFramelessMainWindow = QMainWindow


_HTMAXBUTTON = getattr(win32con, "HTMAXBUTTON", 9) if win32con is not None else 9
_WM_NCMOUSELEAVE = getattr(win32con, "WM_NCMOUSELEAVE", 0x02A2) if win32con is not None else 0x02A2


def _is_offscreen() -> bool:
    """Return True when running under Qt's offscreen platform plugin."""
    if os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen":
        return True
    app = QApplication.instance()
    return app is not None and app.platformName().strip().lower() == "offscreen"


def _resolve_active_theme(theme=None):
    if isinstance(theme, dict):
        return normalize_theme(theme)
    app = QApplication.instance()
    raw = app.property("ggu_theme") if app is not None else None
    return normalize_theme(raw) if isinstance(raw, dict) else None


class CustomTitleBar(TitleBarBase):
    """Compact 38px frameless title bar with brand wordmark, menu bar, theme preset switcher, and window buttons."""

    theme_selected = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("TitleBar")
        self.setFixedHeight(38)
        self._applying_theme = False

        # Rewire maximize button safely for both offscreen and native platforms
        try:
            self.maxBtn.clicked.disconnect()
        except (RuntimeError, TypeError):
            pass
        self.maxBtn.clicked.connect(self._toggle_max_state)

        for btn in (self.minBtn, self.maxBtn, self.closeBtn):
            btn.setFixedSize(46, 38)
            btn.setStyleSheet("padding: 0px; margin: 0px; border: none;")

        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 0, 0, 0)
        layout.setSpacing(6)
        layout.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        self.hBoxLayout = layout

        self.logo_lbl = QLabel(self)
        self.logo_lbl.setFixedSize(16, 16)
        self.logo_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.logo_lbl.setStyleSheet("background: transparent; border: none;")
        layout.addWidget(self.logo_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self.title_lbl = QLabel("AMEBA Studio", self)
        title_font = QFont(self.title_lbl.font())
        title_font.setBold(True)
        self.title_lbl.setFont(title_font)
        self.title_lbl.setStyleSheet("background: transparent; border: none; padding: 0 2px;")
        layout.addWidget(self.title_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self._sep = QFrame(self)
        self._sep.setFixedSize(1, 16)
        self._sep.setFrameShape(QFrame.Shape.NoFrame)
        layout.addWidget(self._sep, 0, Qt.AlignmentFlag.AlignVCenter)

        self.menu_bar = QMenuBar(self)
        self.menu_bar.setNativeMenuBar(False)
        self.menu_bar.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        self.menu_bar.setStyleSheet(
            "QMenuBar { background: transparent; border: none; padding: 0px; }"
            "QMenuBar::item { background: transparent; padding: 4px 8px; border-radius: 6px; }"
        )
        layout.addWidget(self.menu_bar, 0, Qt.AlignmentFlag.AlignVCenter)

        # Stretchable empty draggable spacer
        layout.addStretch(1)

        self.theme_combo = QComboBox(self)
        self.theme_combo.setObjectName("titleThemeCombo")
        self.theme_combo.setIconSize(QSize(0, 0))
        self.theme_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.theme_combo.setMinimumContentsLength(14)
        for preset_label in (*THEME_PRESETS.keys(), "Custom"):
            self.theme_combo.addItem(preset_label)
        fm = QFontMetrics(self.theme_combo.font())
        longest = max(
            (fm.horizontalAdvance(self.theme_combo.itemText(i)) for i in range(self.theme_combo.count())),
            default=110,
        )
        min_combo_w = max(164, longest + 44)
        self.theme_combo.setMinimumWidth(min_combo_w)
        if self.theme_combo.view() is not None:
            self.theme_combo.view().setMinimumWidth(min_combo_w + 16)
        self.theme_combo.setFixedHeight(26)
        self.theme_combo.setToolTip("Switch UI theme preset")
        self.theme_combo.activated.connect(self._on_theme_combo_activated)
        layout.addWidget(self.theme_combo, 0, Qt.AlignmentFlag.AlignVCenter)

        self.update_btn = QToolButton(self)
        self.update_btn.setObjectName("titleUpdateBtn")
        self.update_btn.setAutoRaise(True)
        self.update_btn.setFixedSize(28, 28)
        self.update_btn.setIconSize(QSize(16, 16))
        self.update_btn.setText("")
        self.update_btn.setAccessibleName("Check for Updates")
        self.update_btn.setToolTip("Check for Updates")
        self.update_btn.setStyleSheet(
            "QToolButton { padding: 4px; border-radius: 6px; min-width: 0px; min-height: 0px; }"
        )
        layout.addWidget(self.update_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        layout.addSpacing(4)
        layout.addWidget(self.minBtn, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self.maxBtn, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self.closeBtn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.refresh_theme()

    def _toggle_max_state(self):
        win = self.window()
        if win is None:
            return
        if _is_offscreen() or sys.platform != "win32":
            if win.isMaximized():
                win.showNormal()
            else:
                win.showMaximized()
            return
        toggleMaxState(win)

    def _on_theme_combo_activated(self, index: int):
        name = self.theme_combo.itemText(index)
        if name:
            self.theme_selected.emit(name)

    def set_current_theme_name(self, name: str) -> None:
        """Sync the theme selector display without emitting ``theme_selected``."""
        target = name if name in THEME_PRESETS else "Custom"
        with QSignalBlocker(self.theme_combo):
            idx = self.theme_combo.findText(target)
            if idx >= 0:
                self.theme_combo.setCurrentIndex(idx)

    def _isDragRegion(self, pos: QPoint) -> bool:
        """Allow dragging only over empty space, logo, and title wordmark."""
        if pos.x() <= 0 or pos.y() < 0 or pos.x() >= self.width() or pos.y() >= self.height():
            return False
        widget = self.childAt(pos)
        while widget is not None and widget is not self:
            if isinstance(widget, (QMenuBar, QComboBox, QAbstractButton, QLineEdit, QToolButton)):
                return False
            widget = widget.parentWidget()
        return True

    def mouseDoubleClickEvent(self, event):
        if (
            event.button() != Qt.MouseButton.LeftButton
            or not self._isDoubleClickEnabled
            or not self._isDragRegion(event.position().toPoint())
        ):
            return
        self._toggle_max_state()

    def mouseMoveEvent(self, e):
        if _is_offscreen():
            return
        super().mouseMoveEvent(e)

    def mousePressEvent(self, e):
        if _is_offscreen():
            return
        super().mousePressEvent(e)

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
        """Recolor logo, update icon, separator, title, and caption buttons for *theme*."""
        if getattr(self, "_applying_theme", False):
            return
        self._applying_theme = True
        try:
            active_theme = _resolve_active_theme(theme)
            tokens = theme_palette_tokens(active_theme)
            dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))

            pm = app_logo_pixmap(16, theme=active_theme, dpr=dpr)
            if not pm.isNull():
                self.logo_lbl.setPixmap(pm)

            self.title_lbl.setStyleSheet(
                f"background: transparent; border: none; padding: 0 2px; color: {tokens['text']};"
            )
            self._sep.setStyleSheet(f"background: {tokens['border']}; border: none;")

            self.update_btn.setIcon(
                themed_icon("update", theme=active_theme, color=tokens["text"], size=16)
            )
            self._refresh_theme_combo_icons(active_theme)

            normal_fg = QColor(tokens["text"])
            hover_bg = QColor(normal_fg)
            hover_bg.setAlpha(20 if tokens["is_light"] else 22)
            pressed_bg = QColor(normal_fg)
            pressed_bg.setAlpha(38)

            for btn in (self.minBtn, self.maxBtn):
                btn.setNormalColor(normal_fg)
                btn.setHoverColor(normal_fg)
                btn.setPressedColor(normal_fg)
                btn.setNormalBackgroundColor(QColor(0, 0, 0, 0))
                btn.setHoverBackgroundColor(hover_bg)
                btn.setPressedBackgroundColor(pressed_bg)

            self.closeBtn.setNormalColor(normal_fg)
            self.closeBtn.setHoverColor(QColor("#ffffff"))
            self.closeBtn.setPressedColor(QColor("#ffffff"))
            self.closeBtn.setNormalBackgroundColor(QColor(0, 0, 0, 0))
            self.closeBtn.setHoverBackgroundColor(QColor("#e81123"))
            self.closeBtn.setPressedBackgroundColor(QColor("#c50f1f"))

            sync_widget_tree_palettes(self, active_theme)
        finally:
            self._applying_theme = False

    def _refresh_theme_combo_icons(self, active_theme=None) -> None:
        """Keep the titlebar theme dropdown clean text-only (no fruit/weather icons)."""
        if not hasattr(self, "theme_combo"):
            return
        self.theme_combo.setIconSize(QSize(0, 0))
        for idx in range(self.theme_combo.count()):
            self.theme_combo.setItemIcon(idx, QIcon())
        fm = QFontMetrics(self.theme_combo.font())
        longest = max(
            (fm.horizontalAdvance(self.theme_combo.itemText(i)) for i in range(self.theme_combo.count())),
            default=110,
        )
        min_combo_w = max(164, longest + 44)
        self.theme_combo.setMinimumWidth(min_combo_w)
        if self.theme_combo.view() is not None:
            self.theme_combo.view().setMinimumWidth(min_combo_w + 16)


_USE_WIN32_FRAMELESS = sys.platform == "win32" and not _is_offscreen()
_FramelessBase = WindowsFramelessMainWindow if _USE_WIN32_FRAMELESS else QMainWindow


class FramelessMainWindow(_FramelessBase):
    """Cross-platform main window with native Win11 Snap Layouts on Windows and QMainWindow fallback elsewhere."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._max_btn_hovered = False
        if not _USE_WIN32_FRAMELESS:
            self.titleBar = None

    def setTitleBar(self, title_bar: TitleBarBase) -> None:
        """Install *title_bar* in QMainWindow's top menu-widget slot (no overlap with centralWidget)."""
        old_bar = getattr(self, "titleBar", None)
        if old_bar is not None and old_bar is not title_bar:
            old_bar.hide()
            old_bar.deleteLater()
        self.titleBar = title_bar
        title_bar.setParent(self)
        self.setMenuWidget(title_bar)
        title_bar.raise_()

    def resizeEvent(self, event):
        QMainWindow.resizeEvent(self, event)
        bar = getattr(self, "titleBar", None)
        if bar is not None and self.menuWidget() is not bar:
            bar.resize(self.width(), bar.height())

    def _set_max_btn_hovered(self, hovered: bool, *, pressed: bool | None = None) -> None:
        bar = getattr(self, "titleBar", None)
        max_btn = getattr(bar, "maxBtn", None)
        if max_btn is None:
            return
        if pressed is True:
            state = TitleBarButtonState.PRESSED
        elif hovered:
            state = TitleBarButtonState.HOVER
        else:
            state = TitleBarButtonState.NORMAL

        if self._max_btn_hovered != hovered or max_btn._state != state:
            self._max_btn_hovered = hovered
            max_btn.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, hovered)
            max_btn.setState(state)
            max_btn.update()

    def _max_btn_contains_global(self, global_pos: QPoint) -> bool:
        """Return True when *global_pos* falls inside the visible title-bar maximize button."""
        bar = getattr(self, "titleBar", None)
        max_btn = getattr(bar, "maxBtn", None)
        if max_btn is None or not max_btn.isVisible():
            return False
        return max_btn.rect().contains(max_btn.mapFromGlobal(global_pos))

    if _USE_WIN32_FRAMELESS:

        def nativeEvent(self, eventType, message):
            if _is_offscreen() or MSG is None or win32con is None or win32gui is None:
                return QMainWindow.nativeEvent(self, eventType, message)

            msg = MSG.from_address(message.__int__())
            if not msg.hWnd or not win32gui.IsWindow(msg.hWnd):
                return False, 0

            if msg.message == win32con.WM_NCHITTEST:
                # Check resize borders/corners first via qframelesswindow
                handled, result = super().nativeEvent(eventType, message)
                if handled:
                    self._set_max_btn_hovered(False)
                    return handled, result

                if self._max_btn_contains_global(QCursor.pos()):
                    self._set_max_btn_hovered(True)
                    return True, _HTMAXBUTTON

                self._set_max_btn_hovered(False)
                return False, 0

            if msg.message == win32con.WM_NCMOUSEMOVE:
                self._set_max_btn_hovered(msg.wParam == _HTMAXBUTTON)
            elif msg.message == win32con.WM_NCLBUTTONDOWN:
                if msg.wParam == _HTMAXBUTTON:
                    self._set_max_btn_hovered(True, pressed=True)
                    return True, 0
            elif msg.message == win32con.WM_NCLBUTTONUP:
                if msg.wParam == _HTMAXBUTTON:
                    self._set_max_btn_hovered(True, pressed=False)
                    bar = getattr(self, "titleBar", None)
                    if bar is not None and hasattr(bar, "_toggle_max_state"):
                        bar._toggle_max_state()
                    elif self.isMaximized():
                        self.showNormal()
                    else:
                        self.showMaximized()
                    return True, 0
            elif msg.message == _WM_NCMOUSELEAVE:
                self._set_max_btn_hovered(False)

            return super().nativeEvent(eventType, message)
