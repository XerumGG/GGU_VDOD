"""Reusable PySide6 widgets that are independent of downloader logic."""

import logging

from PySide6.QtCore import QEvent, QThread, Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QProgressBar
from shiboken6 import isValid as _is_qt_valid

from ...core.version import DEVELOPMENT_BUILD_LABEL
from ...services.i18n import i18n, t
from .theme import app_font_tokens, get_mono_font_family

logger = logging.getLogger(__name__)
_detached_workers: list = []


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


class TransferStatusBar(QFrame):
    """Compact bottom status bar with monospace transfer metrics, 6px progress bar, and build label."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("AppStatusBar")
        self.setFixedHeight(28)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 2, 12, 2)
        layout.setSpacing(8)

        self._last_status = "Ready"
        self._last_dl = "0 B/s"
        self._last_ul = "0 B/s"
        self._last_transferred = "0 B"
        self._last_eta = "—"

        self.status_label = QLabel(self)
        self.download_rate_label = QLabel(self)
        self.upload_rate_label = QLabel(self)
        self.transferred_label = QLabel(self)
        self.eta_label = QLabel(self)
        self._metric_labels = (
            self.status_label,
            self.download_rate_label,
            self.upload_rate_label,
            self.transferred_label,
            self.eta_label,
        )
        for widget in self._metric_labels:
            widget.setStyleSheet("background: transparent;")
            layout.addWidget(widget)

        layout.addStretch(1)

        self.progress = QProgressBar(self)
        self.progress.setObjectName("statusProgress")
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(6)
        self.progress.setMinimumWidth(140)
        self.progress.setMaximumWidth(220)
        self.progress.setStyleSheet(
            "QProgressBar#statusProgress { min-height: 6px; max-height: 6px; border-radius: 3px; }"
            "QProgressBar#statusProgress::chunk { border-radius: 3px; }"
        )
        layout.addWidget(self.progress, 0, Qt.AlignmentFlag.AlignVCenter)

        self.version_label = QLabel(DEVELOPMENT_BUILD_LABEL, self)
        self.version_label.setObjectName("version")
        self.version_label.setToolTip(f"GGU_VDOD Build Version: {DEVELOPMENT_BUILD_LABEL}")
        layout.addWidget(self.version_label, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        layout.setAlignment(Qt.AlignmentFlag.AlignVCenter)

        self._apply_metric_font()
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
        mono = QFont(get_mono_font_family(), font_tokens["pt_sm"])
        for widget in getattr(self, "_metric_labels", ()):
            if _is_qt_valid(widget):
                widget.setFont(mono)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event is not None and event.type() in (
            QEvent.Type.PaletteChange,
            QEvent.Type.ApplicationPaletteChange,
            QEvent.Type.FontChange,
        ):
            self._apply_metric_font()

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
        """Detach global signals prior to widget destruction."""
        self._disconnect_i18n()

    def closeEvent(self, event):
        self.shutdown()
        super().closeEvent(event)

    def set_transfer_state(self, status, download_rate="0 B/s", upload_rate="0 B/s", transferred="0 B", eta="—", progress=0):
        self._last_status = status
        self._last_dl = download_rate
        self._last_ul = upload_rate
        self._last_transferred = transferred
        self._last_eta = eta
        self._update_text()
        self.progress.setValue(max(0, min(100, int(progress))))

    def _update_text(self):
        if not (
            _is_qt_valid(self)
            and _is_qt_valid(self.status_label)
            and _is_qt_valid(self.download_rate_label)
            and _is_qt_valid(self.upload_rate_label)
            and _is_qt_valid(self.transferred_label)
            and _is_qt_valid(self.eta_label)
            and _is_qt_valid(self.version_label)
        ):
            self._disconnect_i18n()
            return
        st = t("home.status_idle", "Ready") if self._last_status == "Ready" else self._last_status
        self.status_label.setText(st)
        self.download_rate_label.setText(f"· ↓ {self._last_dl}")
        self.upload_rate_label.setText(f"· ↑ {self._last_ul}")
        self.transferred_label.setText(f"· {t('status.transferred', 'Transferred')}: {self._last_transferred}")
        self.eta_label.setText(f"· {t('status.eta', 'ETA')}: {self._last_eta}")
        self.version_label.setText(DEVELOPMENT_BUILD_LABEL)

    def _retranslate_ui(self):
        self._update_text()
