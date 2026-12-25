"""Theme-aware route chain banner with translucent bubble-fill progress animation."""

from __future__ import annotations

from dataclasses import dataclass
import math
import time

from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import (
    QColor,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QRadialGradient,
)
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QWidget,
)
from shiboken6 import isValid as _is_qt_valid

try:
    from ...converter.models import ConversionRoute
except ImportError:
    try:
        from ...converter.graph import ConversionRoute
    except ImportError:
        ConversionRoute = object  # type: ignore
from ...services.i18n import t
from .icons import themed_icon
from .theme import (
    MIN_FONT_SIZE,
    app_font_tokens,
    is_applying_theme,
    normalize_theme,
    theme_palette_tokens,
)


@dataclass
class _BubbleParticle:
    """Single soft translucent bubble particle inside the progress clip region."""

    x_frac: float
    y_frac: float
    radius: float
    speed_y: float
    drift_amp: float
    drift_freq: float
    phase: float
    alpha: int


def _create_bubbles() -> list[_BubbleParticle]:
    """Create 12 deterministic soft bubbles with varied sizes and drift speeds."""
    specs = (
        (0.07, 0.85, 3.2, 0.28, 3.5, 1.8, 0.2, 52),
        (0.15, 0.40, 4.6, 0.22, 4.2, 1.3, 1.1, 44),
        (0.23, 0.72, 2.6, 0.34, 2.8, 2.1, 2.0, 58),
        (0.32, 0.18, 5.2, 0.19, 4.6, 1.1, 2.9, 38),
        (0.41, 0.62, 3.5, 0.27, 3.2, 1.7, 3.7, 50),
        (0.49, 0.92, 2.4, 0.36, 2.5, 2.4, 4.4, 60),
        (0.57, 0.31, 4.4, 0.23, 4.0, 1.4, 5.1, 42),
        (0.65, 0.78, 3.0, 0.30, 3.4, 1.9, 0.8, 54),
        (0.73, 0.48, 4.9, 0.21, 4.4, 1.2, 1.7, 40),
        (0.81, 0.14, 2.8, 0.33, 2.9, 2.2, 2.6, 56),
        (0.88, 0.67, 3.8, 0.25, 3.6, 1.6, 3.5, 48),
        (0.94, 0.36, 3.1, 0.29, 3.0, 2.0, 4.8, 52),
    )
    return [_BubbleParticle(*item) for item in specs]


class BubbleProgressBanner(QFrame):
    """Route chain banner with zero-idle-CPU rising bubble progress fill."""

    _TICK_INTERVAL_MS = 33

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ConverterRouteBanner")
        self.setMinimumHeight(44)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        self._progress = 0.0
        self._state = "idle"
        self._running = False
        self._route: ConversionRoute | None = None
        self._src_ext = ""
        self._dst_ext = ""
        self._unreachable = False
        self._device_tag = ""
        self._bubbles = _create_bubbles()
        self._last_tick = time.perf_counter()
        self._elapsed_anim = 0.0
        self._node_chips: list[tuple[QLabel, str]] = []
        self._chevrons: list[QLabel] = []

        self._timer = QTimer(self)
        self._timer.setInterval(self._TICK_INTERVAL_MS)
        self._timer.timeout.connect(self._on_tick)

        self._init_ui()
        self.refresh_theme()
        self.retranslate_ui()

    def _active_theme_and_tokens(self, theme=None):
        app = QApplication.instance()
        raw = theme if isinstance(theme, dict) else (app.property("ggu_theme") if app is not None else None)
        resolved = normalize_theme(raw) if isinstance(raw, dict) else None
        return resolved, theme_palette_tokens(resolved)

    def _init_ui(self) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(12, 8, 12, 8)
        root.setSpacing(10)

        self._chain_widget = QWidget(self)
        self._chain_widget.setObjectName("ConverterChainHost")
        self._chain_widget.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._chain_widget.setStyleSheet("QWidget#ConverterChainHost { background: transparent; }")
        self._chain_layout = QHBoxLayout(self._chain_widget)
        self._chain_layout.setContentsMargins(0, 0, 0, 0)
        self._chain_layout.setSpacing(6)

        self.summary_label = QLabel(self)
        self.summary_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.summary_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.summary_label.setStyleSheet("background: transparent;")

        root.addWidget(self._chain_widget, 1)
        root.addWidget(self.summary_label, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

    def is_animating(self) -> bool:
        """Return True only while the bubble timer is actively ticking."""
        return bool(self._timer.isActive())

    def set_running(self, running: bool) -> None:
        """Start or stop the lightweight bubble animation timer."""
        active = bool(running)
        self._running = active
        if active:
            self._state = "running"
            self._last_tick = time.perf_counter()
            if not self._timer.isActive():
                self._timer.start()
        else:
            if self._timer.isActive():
                self._timer.stop()
        self._update_summary_style()
        self.update()

    def set_progress(self, pct: float) -> None:
        """Update fill percentage (0.0..100.0)."""
        self._progress = max(0.0, min(100.0, float(pct)))
        self.update()

    def set_state(self, state: str) -> None:
        """Set banner visual state: idle, running, paused, completed, failed, cancelled, unreachable."""
        norm = str(state or "idle").strip().lower()
        self._state = norm
        if norm == "running":
            self.set_running(True)
            return
        self._running = False
        if self._timer.isActive():
            self._timer.stop()
        if norm == "completed":
            self._progress = 100.0
        elif norm == "idle":
            self._progress = 0.0
        self._update_summary_style()
        self.update()

    def set_route(
        self,
        route: ConversionRoute | None,
        *,
        src_ext: str = "",
        dst_ext: str = "",
        unreachable: bool = False,
        device_tag: str = "",
    ) -> None:
        """Update displayed route node chain, step/engine summary, and optional HW device tag."""
        self._route = route
        self._src_ext = str(src_ext or "").strip().upper()
        self._dst_ext = str(dst_ext or "").strip().upper()
        self._unreachable = bool(unreachable)
        self._device_tag = str(device_tag or "").strip()
        self._rebuild_chain()

    def _clear_chain(self) -> None:
        self._node_chips.clear()
        self._chevrons.clear()
        while self._chain_layout.count():
            item = self._chain_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

    def _rebuild_chain(self) -> None:
        self._clear_chain()

        if self._route is not None:
            hops_attr = getattr(self._route, "hops", None)
            engines_attr = getattr(self._route, "engines", None)
            steps_attr = getattr(self._route, "steps", None)
            edges_attr = getattr(self._route, "edges", None)

            if hops_attr:
                hops = list(hops_attr)
                engines_list = list(engines_attr) if engines_attr else ["Native"]
                steps = max(1, int(steps_attr or len(hops) - 1 or 1))
            elif edges_attr:
                edges_list = list(edges_attr)
                hops = [str(edges_list[0].src).upper()] + [str(e.dst).upper() for e in edges_list]
                engines_list = [str(getattr(e, "handler_id", "Native")) for e in edges_list]
                steps = max(1, len(edges_list))
            else:
                hops = []
                engines_list = []
                steps = 0
        else:
            hops = []
            engines_list = []
            steps = 0

        if hops:
            last_idx = len(hops) - 1
            for idx, hop in enumerate(hops):
                chip = QLabel(hop, self._chain_widget)
                chip.setObjectName("ConverterNodeChip")
                chip.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
                role = "source" if idx == 0 else ("target" if idx == last_idx else "hop")
                self._chain_layout.addWidget(chip)
                self._node_chips.append((chip, role))

                if idx < last_idx:
                    chev = QLabel(self._chain_widget)
                    chev.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
                    chev.setFixedSize(12, 12)
                    chev.setStyleSheet("background: transparent;")
                    self._chain_layout.addWidget(chev)
                    self._chevrons.append(chev)

            engines_text = " + ".join(engines_list) if engines_list else "Native"
            uses_ffmpeg = any("ffmpeg" in str(eng).strip().lower() for eng in engines_list)
            if uses_ffmpeg and self._device_tag:
                if steps == 1:
                    summary = t(
                        "converter.route_step_single_hw",
                        "{steps} step · {engines} ({device})",
                        steps=steps,
                        engines=engines_text,
                        device=self._device_tag,
                    )
                else:
                    summary = t(
                        "converter.route_step_plural_hw",
                        "{steps} steps · {engines} ({device})",
                        steps=steps,
                        engines=engines_text,
                        device=self._device_tag,
                    )
            elif steps == 1:
                summary = t(
                    "converter.route_step_single",
                    "{steps} step · {engines}",
                    steps=steps,
                    engines=engines_text,
                )
            else:
                summary = t(
                    "converter.route_step_plural",
                    "{steps} steps · {engines}",
                    steps=steps,
                    engines=engines_text,
                )
            self.summary_label.setText(summary)
        elif self._unreachable and self._src_ext and self._dst_ext:
            src_chip = QLabel(self._src_ext, self._chain_widget)
            src_chip.setObjectName("ConverterNodeChip")
            self._chain_layout.addWidget(src_chip)
            self._node_chips.append((src_chip, "source"))

            chev = QLabel(self._chain_widget)
            chev.setFixedSize(12, 12)
            chev.setStyleSheet("background: transparent;")
            self._chain_layout.addWidget(chev)
            self._chevrons.append(chev)

            dst_chip = QLabel(self._dst_ext, self._chain_widget)
            dst_chip.setObjectName("ConverterNodeChip")
            self._chain_layout.addWidget(dst_chip)
            self._node_chips.append((dst_chip, "hop"))

            self.summary_label.setText(
                t("converter.route_unreachable", "No conversion route available")
            )
        else:
            waiting_lbl = QLabel(
                t("converter.route_waiting", "Waiting for input"),
                self._chain_widget,
            )
            waiting_lbl.setObjectName("ConverterNodeChip")
            self._chain_layout.addWidget(waiting_lbl)
            self._node_chips.append((waiting_lbl, "hop"))

            if self._dst_ext:
                chev = QLabel(self._chain_widget)
                chev.setFixedSize(12, 12)
                chev.setStyleSheet("background: transparent;")
                self._chain_layout.addWidget(chev)
                self._chevrons.append(chev)

                dst_chip = QLabel(f".{self._dst_ext}", self._chain_widget)
                dst_chip.setObjectName("ConverterNodeChip")
                self._chain_layout.addWidget(dst_chip)
                self._node_chips.append((dst_chip, "target"))

            self.summary_label.setText(t("converter.route_drop", "Drop file"))

        self._chain_layout.addStretch(1)
        self.refresh_theme()

    def _update_summary_style(self, tokens: dict | None = None) -> None:
        if not _is_qt_valid(self) or not _is_qt_valid(self.summary_label):
            return
        if tokens is None:
            _, tokens = self._active_theme_and_tokens()
        font_tokens = app_font_tokens()
        pt_sm = max(MIN_FONT_SIZE, font_tokens["pt_sm"])

        if self._state == "completed":
            color = tokens["success"]
        elif self._state == "failed":
            color = tokens["danger"]
        elif self._state in ("paused", "cancelled", "unreachable"):
            color = tokens["warn"]
        elif self._state == "running":
            color = tokens["text"]
        else:
            color = tokens["muted"]

        self.summary_label.setStyleSheet(
            f"background: transparent; color: {color}; font-size: {pt_sm}pt; font-weight: 600;"
        )

    def refresh_theme(self, theme=None) -> None:
        """Apply active palette tokens to node chips, chevrons, and summary label."""
        if not _is_qt_valid(self):
            return
        resolved, tokens = self._active_theme_and_tokens(theme)
        font_tokens = app_font_tokens()
        pt_sm = max(MIN_FONT_SIZE, font_tokens["pt_sm"])

        for chip, role in self._node_chips:
            if not _is_qt_valid(chip):
                continue
            if role == "source":
                chip.setStyleSheet(
                    f"background-color: {tokens['surface_2']}; color: {tokens['text']}; "
                    f"border: 1px solid {tokens['border_strong']}; border-radius: 6px; "
                    f"padding: 2px 7px; font-size: {pt_sm}pt; font-weight: 700;"
                )
            elif role == "target":
                chip.setStyleSheet(
                    f"background-color: {tokens['accent_soft']}; color: {tokens['text']}; "
                    f"border: 1px solid {tokens['accent']}; border-radius: 6px; "
                    f"padding: 2px 7px; font-size: {pt_sm}pt; font-weight: 700;"
                )
            else:
                chip.setStyleSheet(
                    f"background-color: {tokens['panel_bg']}; color: {tokens['muted']}; "
                    f"border: 1px dashed {tokens['border_strong']}; border-radius: 6px; "
                    f"padding: 2px 7px; font-size: {pt_sm}pt; font-weight: 600;"
                )

        chev_pm = themed_icon(
            "chevron_right",
            theme=resolved,
            color=tokens["muted"],
            size=12,
        ).pixmap(QSize(12, 12))
        for chev in self._chevrons:
            if _is_qt_valid(chev):
                chev.setPixmap(chev_pm)

        self._update_summary_style(tokens)
        self.update()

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

    def retranslate_ui(self) -> None:
        """Refresh translated route/waiting strings."""
        if not _is_qt_valid(self):
            return
        self._rebuild_chain()

    def shutdown(self) -> None:
        """Stop animation timer cleanly on widget/window shutdown."""
        self._running = False
        if self._timer.isActive():
            self._timer.stop()

    def _on_tick(self) -> None:
        now = time.perf_counter()
        dt = max(0.005, min(0.1, now - self._last_tick))
        self._last_tick = now
        self._elapsed_anim += dt
        for b in self._bubbles:
            b.y_frac -= b.speed_y * dt
            if b.y_frac < -0.15:
                b.y_frac = 1.15
        self.update()

    def paintEvent(self, event) -> None:
        super().paintEvent(event)

        pct = max(0.0, min(100.0, self._progress))
        if pct <= 0.0 and not self._running:
            return

        w = float(self.width())
        h = float(self.height())
        if w <= 4.0 or h <= 4.0:
            return

        _, tokens = self._active_theme_and_tokens()
        inner = QRectF(1.0, 1.0, w - 2.0, h - 2.0)
        fill_w = inner.width() * (pct / 100.0)
        if self._running and fill_w < 10.0:
            fill_w = min(inner.width(), 10.0)
        if fill_w <= 0.5:
            return

        outer_path = QPainterPath()
        outer_path.addRoundedRect(inner, 9.0, 9.0)

        fill_rect = QRectF(inner.left(), inner.top(), fill_w, inner.height())
        fill_path = QPainterPath()
        fill_path.addRect(fill_rect)
        clip_path = outer_path.intersected(fill_path)

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setClipPath(clip_path)

        if self._state == "completed":
            c_left = QColor(tokens["success"])
            c_right = QColor(tokens["success"])
            c_left.setAlpha(48)
            c_right.setAlpha(92)
            bubble_base = QColor(tokens["success"])
        elif self._state == "failed":
            c_left = QColor(tokens["danger"])
            c_right = QColor(tokens["danger"])
            c_left.setAlpha(45)
            c_right.setAlpha(85)
            bubble_base = QColor(tokens["danger"])
        elif self._state in ("paused", "cancelled"):
            c_left = QColor(tokens["warn"])
            c_right = QColor(tokens["warn"])
            c_left.setAlpha(42)
            c_right.setAlpha(80)
            bubble_base = QColor(tokens["warn"])
        else:
            c_left = QColor(tokens["route_fill"])
            c_right = QColor(tokens["route_stripe"])
            c_left.setAlpha(155)
            c_right.setAlpha(205)
            bubble_base = QColor(tokens["route_glow"])

        grad = QLinearGradient(inner.left(), 0.0, inner.left() + max(fill_w, 1.0), 0.0)
        grad.setColorAt(0.0, c_left)
        grad.setColorAt(1.0, c_right)
        painter.fillPath(clip_path, grad)

        # Leading edge soft accent glow line
        edge_x = inner.left() + fill_w - 1.0
        edge_color = QColor(
            tokens["success"] if self._state == "completed" else tokens["route_glow"]
        )
        edge_color.setAlpha(120)
        painter.setPen(QPen(edge_color, 1.5))
        painter.drawLine(QPointF(edge_x, inner.top() + 2.0), QPointF(edge_x, inner.bottom() - 2.0))

        # Soft floating bubbles inside the filled clip region (no barber-pole stripes)
        painter.setPen(Qt.PenStyle.NoPen)
        for b in self._bubbles:
            bx = inner.left() + b.x_frac * fill_w
            bx += math.sin(self._elapsed_anim * b.drift_freq + b.phase) * b.drift_amp
            by = inner.top() + b.y_frac * inner.height()
            if bx + b.radius < inner.left() or bx - b.radius > inner.left() + fill_w:
                continue

            center = QPointF(bx, by)
            radial = QRadialGradient(center, b.radius)
            c_core = QColor(bubble_base)
            c_core.setAlpha(b.alpha)
            c_edge = QColor(bubble_base)
            c_edge.setAlpha(max(8, b.alpha // 4))
            radial.setColorAt(0.0, c_core)
            radial.setColorAt(1.0, c_edge)
            painter.setBrush(radial)
            painter.drawEllipse(center, b.radius, b.radius)

        painter.end()


__all__ = ["BubbleProgressBanner"]
