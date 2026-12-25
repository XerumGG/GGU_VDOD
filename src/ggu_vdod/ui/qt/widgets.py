"""Reusable PySide6 widgets that are independent of downloader logic."""

import logging
import re

from PySide6.QtCore import QEasingCurve, QEvent, QPropertyAnimation, QSize, QThread, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter
from PySide6.QtWidgets import (
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QSizePolicy,
    QWidget,
)
from shiboken6 import isValid as _is_qt_valid

from ...core.formatting import format_rate
from ...core.version import PACKAGE_VERSION, STATUS_BUILD_LABEL
from ...services.i18n import i18n, t
from .theme import (
    app_font_tokens,
    get_mono_font_family,
    is_applying_theme,
    normalize_theme,
    theme_palette_tokens,
)

logger = logging.getLogger(__name__)
_detached_workers: list = []

_RATE_RE = re.compile(r"^\s*~?\s*([0-9]+(?:\.[0-9]+)?)\s*([a-zA-Z]+)?(?:/s)?\s*$")
_RATE_UNITS = {
    "": 1.0,
    "b": 1.0,
    "bps": 1.0,
    "bytes": 1.0,
    "k": 1024.0,
    "kb": 1024.0,
    "kib": 1024.0,
    "m": 1024.0 ** 2,
    "mb": 1024.0 ** 2,
    "mib": 1024.0 ** 2,
    "g": 1024.0 ** 3,
    "gb": 1024.0 ** 3,
    "gib": 1024.0 ** 3,
    "t": 1024.0 ** 4,
    "tb": 1024.0 ** 4,
    "tib": 1024.0 ** 4,
}
_EMA_ALPHA = 0.25
_IDLE_STATUSES = frozenset({"ready", "idle", "completed", "done", "cancelled", "canceled", "failed", "error"})


def _parse_rate_bps(rate_value) -> float | None:
    """Parse a human-readable transfer rate string into bytes/sec, or None if unparseable."""
    if rate_value is None:
        return 0.0
    if isinstance(rate_value, (int, float)):
        return max(0.0, float(rate_value))
    text = str(rate_value).strip()
    if not text or text in {"—", "-", "N/A", "n/a"}:
        return 0.0
    match = _RATE_RE.match(text)
    if not match:
        return None
    number = float(match.group(1))
    unit = (match.group(2) or "").lower()
    multiplier = _RATE_UNITS.get(unit)
    if multiplier is None:
        return None
    return max(0.0, number * multiplier)


def _is_idle_status(status) -> bool:
    normalized = str(status or "").strip().lower()
    if not normalized:
        return True
    first_word = normalized.split(None, 1)[0].rstrip(":.,;!")
    return first_word in _IDLE_STATUSES or any(
        token in normalized for token in ("completed", "cancelled", "canceled")
    )


def detach_running_worker(worker: QThread, grace_ms: int = 1000) -> None:
    """Wait briefly for a running QThread, then orphan it instead of letting Qt
    destroy it mid-run (which aborts the process). The reference list keeps the
    Python wrapper alive until the thread finishes on its own."""
    if worker is None or not worker.isRunning():
        return
    worker.wait(grace_ms)
    if worker.isRunning():
        try:
            worker.setParent(None)
        except Exception as exc:
            logger.debug("Could not clear parent on detached worker %s: %s", type(worker).__name__, exc)
        _detached_workers.append(worker)
        worker.finished.connect(lambda w=worker: _detached_workers.remove(w) if w in _detached_workers else None)


class _ElidedStatusLabel(QLabel):
    """Single-line status label that elides overflow with an ellipsis without pushing sibling slots."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def minimumSizeHint(self) -> QSize:
        hint = super().minimumSizeHint()
        return QSize(max(0, self.minimumWidth()), hint.height())

    def sizeHint(self) -> QSize:
        hint = super().sizeHint()
        min_w = max(0, self.minimumWidth())
        return QSize(max(min_w, min(hint.width(), 360)), hint.height())

    def paintEvent(self, event):
        painter = QPainter(self)
        rect = self.contentsRect()
        fm = QFontMetrics(self.font())
        elided = fm.elidedText(self.text(), Qt.TextElideMode.ElideRight, max(0, rect.width()))
        self.style().drawItemText(
            painter,
            rect,
            int(self.alignment()),
            self.palette(),
            self.isEnabled(),
            elided,
            self.foregroundRole(),
        )


class SmoothProgressBar(QProgressBar):
    """8px high-resolution (0..1000) progress bar with 220ms OutCubic value animation."""

    progressChanged = Signal(float)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("statusProgress")
        self.setRange(0, 1000)
        self.setValue(0)
        self.setTextVisible(False)
        self.setMinimumWidth(240)
        self.setFixedSize(240, 10)
        self.setStyleSheet(
            "QProgressBar#statusProgress { min-height: 10px; max-height: 10px; "
            "min-width: 240px; max-width: 280px; border-radius: 5px; }"
            "QProgressBar#statusProgress::chunk { border-radius: 5px; }"
        )
        self._target_pct: float = 0.0
        self._target_value: int = 0
        self._anim = QPropertyAnimation(self, b"value", self)
        self._anim.setDuration(220)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.valueChanged.connect(self._emit_progress_changed)
        self.destroyed.connect(self._on_destroyed)

    @property
    def target_progress(self) -> float:
        return self._target_pct

    def progress_percent(self) -> float:
        return self.value() / 10.0

    def _emit_progress_changed(self, raw_value: int) -> None:
        if _is_qt_valid(self):
            self.progressChanged.emit(raw_value / 10.0)

    def stop_animation(self) -> None:
        anim = getattr(self, "_anim", None)
        if anim is not None and _is_qt_valid(anim):
            try:
                if anim.state() == QPropertyAnimation.State.Running:
                    anim.stop()
            except RuntimeError:
                pass

    def _on_destroyed(self, *_args) -> None:
        self.stop_animation()

    def set_target_progress(self, float_pct: float) -> None:
        if not _is_qt_valid(self):
            return
        try:
            clamped = max(0.0, min(100.0, float(float_pct or 0.0)))
        except (TypeError, ValueError):
            clamped = 0.0
        target_val = int(round(clamped * 10.0))

        if target_val == 0:
            self._target_pct = 0.0
            self._target_value = 0
            self.stop_animation()
            if self.value() != 0:
                self.setValue(0)
            return

        anim = getattr(self, "_anim", None)
        if (
            target_val == self._target_value
            and anim is not None
            and _is_qt_valid(anim)
            and (anim.state() == QPropertyAnimation.State.Running or self.value() == target_val)
        ):
            self._target_pct = clamped
            return

        self._target_pct = clamped
        self._target_value = target_val
        self.stop_animation()
        if self.value() == target_val:
            return
        if anim is not None and _is_qt_valid(anim):
            anim.setStartValue(self.value())
            anim.setEndValue(target_val)
            anim.start()
        else:
            self.setValue(target_val)


class TransferStatusBar(QFrame):
    """Stabilized bottom status bar with fixed-width telemetry slots, EMA smoothing, and smooth progress."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("AppStatusBar")
        self.setFixedHeight(32)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 2, 12, 2)
        layout.setSpacing(12)
        layout.setAlignment(Qt.AlignmentFlag.AlignVCenter)

        self._last_status = "Ready"
        self._last_dl = "0 B/s"
        self._last_ul = "0 B/s"
        self._last_transferred = "0 B"
        self._last_eta = "—"
        self._last_pct = 0
        self._ema_dl_bps = 0.0
        self._ema_ul_bps = 0.0
        self._private_mode = False
        self._applying_theme = False

        status_group = QWidget(self)
        status_group.setStyleSheet("background: transparent;")
        sg_layout = QHBoxLayout(status_group)
        sg_layout.setContentsMargins(0, 0, 0, 0)
        sg_layout.setSpacing(6)
        sg_layout.setAlignment(Qt.AlignmentFlag.AlignVCenter)

        self.status_dot = QFrame(status_group)
        self.status_dot.setObjectName("StatusReadyDot")
        self.status_dot.setFixedSize(8, 8)
        self._apply_status_dot_style(active_job=False)
        sg_layout.addWidget(self.status_dot, 0, Qt.AlignmentFlag.AlignVCenter)

        self.status_label = _ElidedStatusLabel(status_group)
        self.status_label.setMinimumWidth(90)
        self.status_label.setMaximumWidth(340)
        self.status_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.status_label.setStyleSheet("background: transparent;")
        sg_layout.addWidget(self.status_label, 0, Qt.AlignmentFlag.AlignVCenter)

        layout.addWidget(status_group, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addStretch(1)

        self._separator = QFrame(self)
        self._separator.setObjectName("statusSeparator")
        self._separator.setFrameShape(QFrame.Shape.VLine)
        self._separator.setFixedSize(1, 16)
        self._separator.hide()

        self.download_rate_label = QLabel(self)
        self.download_rate_label.setMinimumWidth(78)
        self.download_rate_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        self.upload_rate_label = QLabel(self)
        self.upload_rate_label.setMinimumWidth(85)
        self.upload_rate_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

        self.transferred_label = QLabel(self)
        self.transferred_label.setMinimumWidth(155)
        self.transferred_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

        self.eta_label = QLabel(self)
        self.eta_label.setMinimumWidth(80)
        self.eta_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

        self._telemetry_labels = (
            self.download_rate_label,
            self.upload_rate_label,
            self.transferred_label,
            self.eta_label,
        )
        for widget in self._telemetry_labels:
            widget.setStyleSheet("background: transparent;")
            widget.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        layout.addWidget(self.download_rate_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self.progress = SmoothProgressBar(self)
        layout.addWidget(self.progress, 0, Qt.AlignmentFlag.AlignVCenter)

        self.pct_label = QLabel("0%", self)
        self.pct_label.setMinimumWidth(34)
        self.pct_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.pct_label.setStyleSheet("background: transparent;")
        layout.addWidget(self.pct_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self._progress_group = self.progress

        self.upload_rate_label.hide()
        self.transferred_label.hide()
        self.eta_label.hide()

        self.clipboard_indicator = QLabel(t("clipboard.indicator_badge", "Clipboard"), self)
        self.clipboard_indicator.setObjectName("ClipboardIndicator")
        self.clipboard_indicator.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.clipboard_indicator.setVisible(False)
        self._clipboard_watcher_active = False
        layout.addWidget(self.clipboard_indicator, 0, Qt.AlignmentFlag.AlignVCenter)

        self.version_label = QLabel(STATUS_BUILD_LABEL, self)
        self.version_label.setObjectName("version")
        self.version_label.setToolTip(f"AMEBA Studio v{PACKAGE_VERSION}")
        layout.addWidget(self.version_label, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        self._metric_labels = (self.status_label, *self._telemetry_labels)
        self._mono_labels = (*self._telemetry_labels, self.pct_label, self.version_label)

        self._apply_metric_font()
        self._apply_separator_style()
        self._update_text()

        self._i18n_connected = False
        try:
            i18n.language_changed.connect(self._retranslate_ui)
            self._i18n_connected = True
        except Exception as exc:
            logger.debug("Could not connect TransferStatusBar i18n signal: %s", exc)
        self.destroyed.connect(self._disconnect_i18n)

    def _apply_metric_font(self):
        if not _is_qt_valid(self):
            return
        font_tokens = app_font_tokens()

        if _is_qt_valid(self.status_label):
            status_font = QFont(font_tokens["family"])
            status_font.setPointSizeF(max(8.5, float(font_tokens["pt"]) - 0.5))
            status_font.setWeight(QFont.Weight.Medium)
            self.status_label.setFont(status_font)

        mono = QFont(get_mono_font_family(), font_tokens["pt_sm"])
        for widget in getattr(self, "_mono_labels", ()):
            if _is_qt_valid(widget):
                widget.setFont(mono)

    def _apply_separator_style(self) -> None:
        if not hasattr(self, "_separator") or not _is_qt_valid(self._separator):
            return
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance()
        raw = app.property("ggu_theme") if app is not None else None
        tokens = theme_palette_tokens(normalize_theme(raw) if isinstance(raw, dict) else None)
        self._separator.setStyleSheet(f"background: {tokens['border']}; border: none;")

    def _apply_status_dot_style(self, *, active_job: bool) -> None:
        if not hasattr(self, "status_dot") or not _is_qt_valid(self.status_dot):
            return
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance()
        raw = app.property("ggu_theme") if app is not None else None
        tokens = theme_palette_tokens(normalize_theme(raw) if isinstance(raw, dict) else None)
        if getattr(self, "_private_mode", False):
            dot_color = "#9B7BFF"
            glow = self.status_dot.graphicsEffect()
            if not isinstance(glow, QGraphicsDropShadowEffect):
                glow = QGraphicsDropShadowEffect(self.status_dot)
                glow.setOffset(0.0, 0.0)
                glow.setBlurRadius(10.0)
                self.status_dot.setGraphicsEffect(glow)
            glow.setColor(QColor("#9B7BFF"))
        else:
            dot_color = tokens["accent"] if active_job else tokens["success"]
            if self.status_dot.graphicsEffect() is not None:
                self.status_dot.setGraphicsEffect(None)
        self.status_dot.setStyleSheet(
            f"QFrame#StatusReadyDot {{ background-color: {dot_color}; border-radius: 4px; border: none; }}"
        )

    def set_private_mode(self, private: bool) -> None:
        """Toggle Private/Incognito signifier on the status bar dot and idle label."""
        self._private_mode = bool(private)
        prop_val = "true" if self._private_mode else "false"
        for target in (self, getattr(self, "status_dot", None)):
            if target is not None and _is_qt_valid(target) and target.property("privateMode") != prop_val:
                target.setProperty("privateMode", prop_val)
                style = target.style()
                if style is not None:
                    style.unpolish(target)
                    style.polish(target)
                target.update()
        self._update_text()

    def refresh_theme(self, theme=None):
        """Refresh fonts and indicator styles for the active theme."""
        _ = theme
        if getattr(self, "_applying_theme", False):
            return
        self._applying_theme = True
        try:
            self._apply_metric_font()
            self._apply_separator_style()
            active_job = not _is_idle_status(getattr(self, "_last_status", "Ready")) or getattr(self, "_last_pct", 0) > 0
            self._apply_status_dot_style(active_job=active_job)
        finally:
            self._applying_theme = False

    def changeEvent(self, event):
        super().changeEvent(event)
        if is_applying_theme() or getattr(self, "_applying_theme", False):
            return
        if event is not None and event.type() in (
            QEvent.Type.PaletteChange,
            QEvent.Type.ApplicationPaletteChange,
            QEvent.Type.FontChange,
        ):
            self.refresh_theme()

    def _disconnect_i18n(self, *_args):
        """Disconnect the global i18n signal when shutting down or destroyed."""
        if not getattr(self, "_i18n_connected", False):
            return
        self._i18n_connected = False
        try:
            i18n.language_changed.disconnect(self._retranslate_ui)
        except (RuntimeError, TypeError):
            pass

    def shutdown(self):
        """Detach global signals and stop progress animations prior to widget destruction."""
        self._disconnect_i18n()
        progress = getattr(self, "progress", None)
        if progress is not None and _is_qt_valid(progress):
            progress.stop_animation()

    def closeEvent(self, event):
        self.shutdown()
        super().closeEvent(event)

    def _update_ema_rate(self, attr_name: str, raw_rate, is_idle: bool) -> str:
        if is_idle:
            setattr(self, attr_name, 0.0)
            return "0 B/s"
        parsed_bps = _parse_rate_bps(raw_rate)
        if parsed_bps is None:
            return str(raw_rate or "0 B/s")
        if parsed_bps <= 0.0:
            setattr(self, attr_name, 0.0)
            return "0 B/s"
        prev_bps = float(getattr(self, attr_name, 0.0) or 0.0)
        ema_bps = parsed_bps if prev_bps <= 0.0 else (prev_bps * (1.0 - _EMA_ALPHA) + parsed_bps * _EMA_ALPHA)
        setattr(self, attr_name, ema_bps)
        return format_rate(ema_bps)

    def set_transfer_state(self, status, download_rate="0 B/s", upload_rate="0 B/s", transferred="0 B", eta="—", progress=0):
        self._last_status = status
        idle = _is_idle_status(status)
        self._last_dl = self._update_ema_rate("_ema_dl_bps", download_rate, idle)
        self._last_ul = self._update_ema_rate("_ema_ul_bps", upload_rate, idle)
        self._last_transferred = transferred or "0 B"
        self._last_eta = eta or "—"
        self.progress.set_target_progress(progress)
        self._last_pct = int(round(self.progress.target_progress))
        self._update_text()

    def set_aggregate_telemetry(self, telemetry: dict) -> None:
        """Apply aggregate DownloadEngine telemetry onto status, combined speed, transferred, and progress."""
        data = dict(telemetry) if isinstance(telemetry, dict) else {}
        try:
            active = max(0, int(data.get("active", 0) or 0))
        except (TypeError, ValueError):
            active = 0
        try:
            total = max(0, int(data.get("total", 0) or 0))
        except (TypeError, ValueError):
            total = 0

        raw_status = str(data.get("status") or "").strip()
        if not raw_status:
            raw_status = f"Downloading {active} / {max(active, total)}" if active > 0 else "Ready"

        speed_bps = data.get("speed_bps")
        if speed_bps is not None:
            try:
                dl_rate = max(0.0, float(speed_bps))
            except (TypeError, ValueError):
                dl_rate = str(data.get("download_rate") or "0 B/s")
        else:
            dl_rate = str(data.get("download_rate") or "0 B/s")

        transferred = str(data.get("transferred") or "0 B")
        raw_pct = data.get("pct") if data.get("pct") is not None else data.get("progress", 0.0)
        try:
            pct = max(0.0, min(100.0, float(raw_pct or 0.0)))
        except (TypeError, ValueError):
            pct = 0.0
        eta = str(data.get("eta") or "—")

        self.set_transfer_state(
            status=raw_status,
            download_rate=dl_rate,
            upload_rate="0 B/s",
            transferred=transferred,
            eta=eta,
            progress=pct,
        )

    def _update_text(self):
        if not (
            _is_qt_valid(self)
            and _is_qt_valid(self.status_label)
            and _is_qt_valid(self.download_rate_label)
            and _is_qt_valid(self.upload_rate_label)
            and _is_qt_valid(self.transferred_label)
            and _is_qt_valid(self.eta_label)
            and _is_qt_valid(self.pct_label)
            and _is_qt_valid(self.version_label)
        ):
            self._disconnect_i18n()
            return
        if self._last_status in ("Ready", "Status: Ready"):
            if getattr(self, "_private_mode", False):
                st = t("private_mode.status_zero_trace", "Incognito: Zero-Trace Ready")
            else:
                st = f"Status: {t('home.status_idle', 'Ready')}"
        else:
            st = str(self._last_status or "")
        self.status_label.setText(st)
        self.download_rate_label.setText(f"↓ {self._last_dl}")
        self.upload_rate_label.setText(f"↑ {self._last_ul}")
        self.transferred_label.setText(str(self._last_transferred))
        self.eta_label.setText(f"{t('status.eta', 'ETA')}: {self._last_eta}")
        self.pct_label.setText(f"{self._last_pct}%")
        self.version_label.setText(STATUS_BUILD_LABEL)
        active_job = not _is_idle_status(self._last_status) or self._last_pct > 0
        self._apply_status_dot_style(active_job=active_job)
        self._sync_clipboard_indicator()

    def set_clipboard_watcher_active(self, active: bool) -> None:
        self._clipboard_watcher_active = bool(active)
        self._sync_clipboard_indicator()

    def _sync_clipboard_indicator(self) -> None:
        indicator = getattr(self, "clipboard_indicator", None)
        if indicator is None or not _is_qt_valid(indicator):
            return
        active = bool(getattr(self, "_clipboard_watcher_active", False))
        indicator.setText(t("clipboard.indicator_badge", "Clipboard"))
        if active:
            indicator.setToolTip(
                t(
                    "clipboard.indicator_tooltip",
                    "Smart Clipboard Watcher active — monitoring copied media URLs",
                )
            )
        else:
            indicator.setToolTip("")
        indicator.setVisible(active)

    def _retranslate_ui(self):
        self._update_text()
