"""Smooth Animated ToolTip system with fade-in/out transitions for PySide6."""

from PySide6.QtCore import QEvent, QObject, QPoint, QPropertyAnimation, QRect, Qt, QTimer
from PySide6.QtGui import QColor, QCursor, QPalette
from PySide6.QtWidgets import QApplication, QFrame, QGraphicsDropShadowEffect, QLabel, QVBoxLayout, QWidget

from .theme import is_applying_theme, theme_palette_tokens


class SmoothAnimatedToolTip(QFrame):
    """Floating custom tooltip widget with smooth fade-in and fade-out animations."""

    _instance = None

    def __init__(self):
        super().__init__(None, Qt.WindowType.ToolTip | Qt.WindowType.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setObjectName("ToolTipFrame")

        # Layout & Text Label
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.label = QLabel(self)
        self.label.setWordWrap(True)
        layout.addWidget(self.label)

        self._applying_theme = False
        self._last_qss = ""
        self._apply_theme_colors()

        # Subtle Drop Shadow Effect
        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(12)
        shadow.setColor(QColor(0, 0, 0, 160))
        shadow.setOffset(0, 3)
        self.setGraphicsEffect(shadow)

        # Fade Animations
        self._fade_anim = QPropertyAnimation(self, b"windowOpacity", self)
        self._fade_out_connected: bool = False
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self.hide_tooltip)

    def _apply_theme_colors(self, theme=None):
        """Style the tooltip from the active theme or QApplication palette."""
        if getattr(self, "_applying_theme", False):
            return
        self._applying_theme = True
        try:
            app = QApplication.instance()
            theme_data = theme if isinstance(theme, dict) else (app.property("ggu_theme") if app is not None else None)
            if isinstance(theme_data, dict):
                tokens = theme_palette_tokens(theme_data)
                bg = tokens["panel_bg"]
                fg = tokens["text"]
                border = tokens["border_strong"]
            else:
                pal = app.palette() if app is not None else self.palette()
                bg = pal.color(QPalette.ColorRole.ToolTipBase).name()
                fg = pal.color(QPalette.ColorRole.ToolTipText).name()
                border = pal.color(QPalette.ColorRole.Mid).name()

            app_font = app.font() if app is not None else self.font()
            font_family = (app_font.family() or "Segoe UI").replace("'", "")
            pt_size = max(8, (app_font.pointSize() if app_font.pointSize() > 0 else 10) - 1)

            qss = f"""
            QFrame#ToolTipFrame {{
                background-color: {bg};
                color: {fg};
                border: 1px solid {border};
                border-radius: 6px;
            }}
            QLabel {{
                background: transparent;
                color: {fg};
                font-family: '{font_family}', 'Segoe UI', system-ui, sans-serif;
                font-size: {pt_size}pt;
                padding: 4px 8px;
            }}
            """
            if qss != getattr(self, "_last_qss", ""):
                self._last_qss = qss
                self.setStyleSheet(qss)
        finally:
            self._applying_theme = False

    def _disconnect_fade_finished(self):
        """Disconnect pending fade-out finish slots before starting a new transition."""
        if self._fade_out_connected:
            self._fade_out_connected = False
            try:
                self._fade_anim.finished.disconnect(self._on_fade_out_finished)
            except (RuntimeError, TypeError):
                pass

    def refresh_theme(self, theme=None):
        self._apply_theme_colors(theme)

    def changeEvent(self, event):
        super().changeEvent(event)
        if (
            not is_applying_theme()
            and not getattr(self, "_applying_theme", False)
            and event is not None
            and event.type() in (
                QEvent.Type.PaletteChange,
                QEvent.Type.ApplicationPaletteChange,
            )
        ):
            self._apply_theme_colors()

    @classmethod
    def get_instance(cls):
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def show_tooltip(self, text: str, pos: QPoint):
        if not text.strip():
            self.hide_tooltip()
            return

        self._apply_theme_colors()
        self.label.setText(text)
        self.adjustSize()

        # Keep tooltip on screen boundaries
        screen = QApplication.screenAt(pos) or QApplication.primaryScreen()
        screen_geo = screen.availableGeometry() if screen else QRect(0, 0, 1920, 1080)

        w, h = self.width(), self.height()
        x = pos.x() + 12
        y = pos.y() + 16

        if x + w > screen_geo.right():
            x = pos.x() - w - 6
        if y + h > screen_geo.bottom():
            y = pos.y() - h - 6

        self.move(max(screen_geo.left(), x), max(screen_geo.top(), y))

        # Disconnect any interrupted fade-out handler so fade-in completion never hides it.
        self._disconnect_fade_finished()
        self._fade_anim.stop()
        self.setWindowOpacity(0.0)
        self.show()

        self._fade_anim.setDuration(180)
        self._fade_anim.setStartValue(0.0)
        self._fade_anim.setEndValue(0.95)
        self._fade_anim.start()

        # Auto hide after 6 seconds of static display
        self._hide_timer.stop()
        self._hide_timer.start(6000)

    def hide_tooltip(self):
        if not self.isVisible():
            return
        self._hide_timer.stop()
        self._disconnect_fade_finished()
        self._fade_anim.stop()
        self._fade_anim.setDuration(140)
        self._fade_anim.setStartValue(self.windowOpacity())
        self._fade_anim.setEndValue(0.0)
        self._fade_anim.finished.connect(self._on_fade_out_finished)
        self._fade_out_connected = True
        self._fade_anim.start()

    def _on_fade_out_finished(self):
        self._disconnect_fade_finished()
        self.hide()


class AnimatedToolTipFilter(QObject):
    """Global Qt Event Filter capturing QEvent.ToolTip to display smooth animated tooltips."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._tooltip = SmoothAnimatedToolTip.get_instance()
        self._last_target = None

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        etype = event.type()
        if etype == QEvent.Type.ToolTip:
            if isinstance(watched, QWidget):
                curr = watched
                text = ""
                while curr:
                    if hasattr(curr, "toolTip") and curr.toolTip() and curr.toolTip().strip():
                        text = curr.toolTip().strip()
                        break
                    curr = curr.parentWidget()
                if text:
                    self._last_target = watched
                    self._tooltip.show_tooltip(text, QCursor.pos())
                    return True
        elif etype in (QEvent.Type.Leave, QEvent.Type.MouseButtonPress, QEvent.Type.KeyPress):
            self._tooltip.hide_tooltip()

        return False


def install_animated_tooltips(application: QApplication):
    """Install animated tooltip filter on the global QApplication instance."""
    existing_filter = getattr(application, "_ggu_tooltip_filter", None)
    if existing_filter is not None:
        return existing_filter
    filter_obj = AnimatedToolTipFilter(application)
    application.installEventFilter(filter_obj)
    application._ggu_tooltip_filter = filter_obj
    return filter_obj
