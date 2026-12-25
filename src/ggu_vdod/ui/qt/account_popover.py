"""Account & Live Rolling Quota Popover and UpgradeOrSignInDialog modal."""

from __future__ import annotations

import logging
import time

from PySide6.QtCore import QEvent, QPoint, QSize, Qt, QThread, Signal
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QToolButton,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid as _is_qt_valid

from ...auth.entitlements import format_reset_countdown
from ...auth.models import AccountTier, GateDecision, GateReason, QuotaBucket
from ...auth.service import AuthService, get_auth_service
from ...services.i18n import t
from .icons import themed_icon
from .theme import (
    _blend_hex,
    app_font_tokens,
    is_applying_theme,
    normalize_theme,
    sync_widget_tree_palettes,
    theme_palette_tokens,
)
from .widgets import detach_running_worker

logger = logging.getLogger(__name__)


def _active_theme() -> dict[str, str]:
    app = QApplication.instance()
    raw = app.property("ggu_theme") if app is not None else None
    return normalize_theme(raw) if isinstance(raw, dict) else normalize_theme(None)


class _RefreshAccountWorker(QThread):
    completed = Signal(object, object)
    failed = Signal(str)

    def __init__(self, auth_service: AuthService, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._auth_service = auth_service

    def run(self) -> None:
        try:
            profile, quotas = self._auth_service.refresh_account_data()
            self.completed.emit(profile, quotas)
        except Exception as exc:
            self.failed.emit(str(exc) or type(exc).__name__)


class _SaveNameWorker(QThread):
    saved = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        auth_service: AuthService,
        display_name: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._auth_service = auth_service
        self._display_name = display_name

    def run(self) -> None:
        try:
            profile = self._auth_service.update_display_name(self._display_name)
            self.saved.emit(profile)
        except Exception as exc:
            self.failed.emit(str(exc) or type(exc).__name__)


class UpgradeOrSignInDialog(QDialog):
    """Clean modal explaining a tier/quota gate and offering Sign In or Upgrade to Pro."""

    RESULT_SIGN_IN = 10
    RESULT_UPGRADE = 11

    def __init__(
        self,
        decision: GateDecision,
        parent: QWidget | None = None,
        *,
        on_sign_in_requested=None,
    ) -> None:
        super().__init__(parent)
        self._decision = decision
        self._on_sign_in_requested = on_sign_in_requested
        self._applying_theme = False
        self.setObjectName("UpgradeOrSignInDialog")
        self.setProperty("ggu_compact_dialog", True)
        self.setModal(True)
        self.setFixedWidth(410)
        self._build_ui()
        self.apply_theme()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(22, 20, 22, 20)
        root.setSpacing(12)

        hdr = QHBoxLayout()
        hdr.setSpacing(10)
        self.icon_lbl = QLabel(self)
        self.icon_lbl.setFixedSize(28, 28)
        self.icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        hdr.addWidget(self.icon_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        if self._decision.reason == GateReason.QUOTA_EXHAUSTED:
            title_text = t("ameba_auth.gate_quota_title", "Free daily quota reached")
        elif self._decision.reason == GateReason.PRO_REQUIRED:
            title_text = t("ameba_auth.gate_pro_title", "Pro Plan Feature")
        else:
            title_text = t("ameba_auth.gate_account_title", "Sign in free to unlock")

        self.setWindowTitle(title_text)
        self.title_lbl = QLabel(title_text, self)
        self.title_lbl.setWordWrap(True)
        hdr.addWidget(self.title_lbl, 1, Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(hdr)

        _PRO_COPY = t(
            "ameba_auth.pro_placeholder_msg",
            "Upgrade to Pro for unlimited rolling quotas, 4K–8K capture, 8 concurrent workers, and the Custom Theme Editor.",
        )
        if self._decision.reason == GateReason.PRO_REQUIRED:
            body_text = self._decision.message or _PRO_COPY
            if "Step 4 Payment Gateway" in body_text:
                body_text = _PRO_COPY
        else:
            body_text = self._decision.message or title_text

        self.body_lbl = QLabel(body_text, self)
        self.body_lbl.setWordWrap(True)
        self.body_lbl.setObjectName("muted")
        root.addWidget(self.body_lbl)

        self.detail_box = QFrame(self)
        self.detail_box.setObjectName("GateDetailBox")
        db_layout = QHBoxLayout(self.detail_box)
        db_layout.setContentsMargins(12, 10, 12, 10)
        db_layout.setSpacing(8)

        if self._decision.reason == GateReason.QUOTA_EXHAUSTED:
            countdown = format_reset_countdown(self._decision.resets_at)
            key_lbl = QLabel(t("ameba_auth.quota_resets_label", "Resets in"), self.detail_box)
            key_lbl.setObjectName("muted")
            self.detail_lbl = QLabel(countdown, self.detail_box)
            self.detail_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            db_layout.addWidget(key_lbl, 0)
            db_layout.addStretch(1)
            db_layout.addWidget(self.detail_lbl, 0)
            self._detail_key_lbl = key_lbl
            root.addWidget(self.detail_box)
        elif self._decision.reason == GateReason.ACCOUNT_REQUIRED:
            info_text = (
                "Free Account unlocks 1080p–8K video, Raw Images (EXIF + SHA-256), "
                "14-Category GPU Converter, SponsorBlock, Trimming, Creator Presets, and 10/30/15 daily quotas."
            )
            self.detail_lbl = QLabel(info_text, self.detail_box)
            self.detail_lbl.setWordWrap(True)
            db_layout.addWidget(self.detail_lbl, 1)
            self._detail_key_lbl = None
            root.addWidget(self.detail_box)
        else:
            self.detail_lbl = QLabel("", self.detail_box)
            self._detail_key_lbl = None
            self.detail_box.hide()

        self.pro_notice_lbl = QLabel("", self)
        self.pro_notice_lbl.setWordWrap(True)
        self.pro_notice_lbl.hide()
        root.addWidget(self.pro_notice_lbl)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_row.addStretch(1)

        self.close_btn = QPushButton(
            t("ameba_auth.not_now_btn", "Not Now")
            if self._decision.reason == GateReason.ACCOUNT_REQUIRED
            else t("ameba_auth.close_btn", "Close"),
            self,
        )
        self.close_btn.clicked.connect(self.reject)
        btn_row.addWidget(self.close_btn)

        if self._decision.reason == GateReason.ACCOUNT_REQUIRED:
            self.primary_btn = QPushButton(
                t("ameba_auth.sign_in_free_btn", "Sign In / Create Free Account"),
                self,
            )
            self.primary_btn.setObjectName("primary")
            self.primary_btn.clicked.connect(self._on_sign_in_clicked)
        else:
            self.primary_btn = QPushButton(
                t("ameba_auth.upgrade_pro_btn", "Upgrade to Pro"),
                self,
            )
            self.primary_btn.setObjectName("primary")
            self.primary_btn.clicked.connect(self._on_upgrade_clicked)
        btn_row.addWidget(self.primary_btn)
        root.addLayout(btn_row)

    def _on_sign_in_clicked(self) -> None:
        self.done(self.RESULT_SIGN_IN)
        if callable(self._on_sign_in_requested):
            self._on_sign_in_requested()

    def _on_upgrade_clicked(self) -> None:
        self.pro_notice_lbl.setText(
            t(
                "ameba_auth.pro_coming_soon_notice",
                "Pro Checkout is coming soon — thank you for supporting AMEBA Studio.",
            )
        )
        self.pro_notice_lbl.show()
        self.primary_btn.setEnabled(False)

    def apply_theme(self, theme: dict[str, str] | None = None) -> None:
        if self._applying_theme:
            return
        self._applying_theme = True
        try:
            resolved = normalize_theme(theme) if isinstance(theme, dict) else _active_theme()
            tokens = theme_palette_tokens(resolved)
            ft = app_font_tokens()

            if self._decision.reason == GateReason.QUOTA_EXHAUSTED:
                icon_name = "lock_badge"
                icon_color = tokens["warn"]
            elif self._decision.reason == GateReason.PRO_REQUIRED:
                icon_name = "pro_star"
                icon_color = tokens["accent"]
            else:
                icon_name = "account_badge"
                icon_color = tokens["accent"]

            pm = themed_icon(icon_name, theme=resolved, color=icon_color, size=24).pixmap(24, 24)
            self.icon_lbl.setPixmap(pm)
            self.setWindowIcon(themed_icon(icon_name, theme=resolved, color=icon_color, size=20))

            self.setStyleSheet(
                f"QDialog#UpgradeOrSignInDialog {{"
                f"  background-color: {tokens['bg_card']};"
                f"  border: 1px solid {tokens['border_strong']};"
                f"  border-radius: 14px;"
                f"}}"
            )
            self.title_lbl.setStyleSheet(
                f"font-size: {ft['pt_lg']}pt; font-weight: 700; color: {tokens['text']};"
            )
            self.body_lbl.setStyleSheet(
                f"font-size: {ft['pt_md']}pt; color: {tokens['muted']};"
            )
            self.detail_box.setStyleSheet(
                f"QFrame#GateDetailBox {{"
                f"  background-color: {tokens['bg_input']};"
                f"  border: 1px solid {tokens['border']};"
                f"  border-radius: 8px;"
                f"}}"
            )
            if getattr(self, "_detail_key_lbl", None) is not None:
                self._detail_key_lbl.setStyleSheet(
                    f"font-size: {ft['pt_sm']}pt; color: {tokens['muted']}; background: transparent;"
                )
            self.detail_lbl.setStyleSheet(
                f"font-size: {ft['pt_sm']}pt; font-weight: 600; color: {tokens['text']}; background: transparent;"
            )
            self.pro_notice_lbl.setStyleSheet(
                f"font-size: {ft['pt_sm']}pt; color: {tokens['success']};"
            )
            self.close_btn.setStyleSheet(
                f"QPushButton {{"
                f"  background-color: {tokens['bg_input']};"
                f"  color: {tokens['text']};"
                f"  border: 1px solid {tokens['border']};"
                f"  border-radius: 7px;"
                f"  padding: 7px 14px;"
                f"}}"
                f"QPushButton:hover {{ background-color: {tokens['surface_hover']}; border-color: {tokens['border_strong']}; }}"
            )
            disabled_bg = _blend_hex(tokens["bg_card"], tokens["border"], 0.65)
            self.primary_btn.setStyleSheet(
                f"QPushButton#primary {{"
                f"  background-color: {tokens['accent']};"
                f"  color: {tokens['accent_fg']};"
                f"  border: none;"
                f"  border-radius: 7px;"
                f"  padding: 7px 16px;"
                f"  font-weight: 600;"
                f"}}"
                f"QPushButton#primary:hover {{ background-color: {tokens['accent_hover']}; }}"
                f"QPushButton#primary:disabled {{ background-color: {disabled_bg}; color: {tokens['muted']}; }}"
            )
            sync_widget_tree_palettes(self, resolved)
        finally:
            self._applying_theme = False

    def refresh_theme(self, theme=None) -> None:
        self.apply_theme(theme)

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
            self.apply_theme()


class _QuotaMeterRow(QWidget):
    """Single rolling-quota meter row (label, X/Y or Unlimited, progress bar, reset countdown)."""

    def __init__(self, label_text: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(3)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        self.name_lbl = QLabel(label_text, self)
        self.value_lbl = QLabel("0/10", self)
        self.value_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        top.addWidget(self.name_lbl, 1)
        top.addWidget(self.value_lbl, 0)
        root.addLayout(top)

        self.bar = QProgressBar(self)
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(6)
        self.bar.setRange(0, 100)
        root.addWidget(self.bar)

        self.reset_lbl = QLabel("", self)
        self.reset_lbl.setObjectName("muted")
        self.reset_lbl.hide()
        root.addWidget(self.reset_lbl)

    def update_bucket(self, bucket: QuotaBucket | None, *, label_text: str | None = None) -> None:
        if label_text is not None:
            self.name_lbl.setText(label_text)
        if bucket is None:
            self.value_lbl.setText("0/0")
            self.bar.setValue(0)
            self.reset_lbl.hide()
            return
        if bucket.is_unlimited:
            self.value_lbl.setText(t("ameba_auth.quota_unlimited", "Unlimited"))
            self.bar.setRange(0, 100)
            self.bar.setValue(100)
            self.reset_lbl.hide()
            return
        bucket = bucket.normalized()
        limit = max(1, int(bucket.limit))
        used = max(0, min(limit, int(bucket.used)))
        self.value_lbl.setText(f"{used}/{limit}")
        self.bar.setRange(0, limit)
        self.bar.setValue(used)
        if used > 0:
            countdown = format_reset_countdown(bucket.resets_at)
            self.reset_lbl.setText(
                t("ameba_auth.quota_resets_in", "Resets in {time}", time=countdown)
            )
            self.reset_lbl.show()
        else:
            self.reset_lbl.hide()


class AccountPopover(QFrame):
    """Popup panel showing profile, plan badge, live rolling quota meters, Upgrade, and Sign Out."""

    sign_in_requested = Signal()
    sign_out_requested = Signal()

    def __init__(
        self,
        auth_service: AuthService | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._auth_service = auth_service or get_auth_service()
        self._refresh_worker: _RefreshAccountWorker | None = None
        self._save_name_worker: _SaveNameWorker | None = None
        self._applying_theme = False
        self._last_refresh_monotonic: float = 0.0
        self._refresh_is_silent: bool = False

        self.setObjectName("AccountPopover")
        self.setWindowFlags(
            Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFixedWidth(320)

        self._build_ui()
        self.refresh_from_service()
        self.apply_theme()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        # Header: icon + name/email + plan pill
        hdr = QHBoxLayout()
        hdr.setSpacing(8)
        self.avatar_icon_lbl = QLabel(self)
        self.avatar_icon_lbl.setFixedSize(24, 24)
        hdr.addWidget(self.avatar_icon_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        id_col = QVBoxLayout()
        id_col.setContentsMargins(0, 0, 0, 0)
        id_col.setSpacing(1)
        self.email_lbl = QLabel("Guest", self)
        self.email_lbl.setObjectName("muted")
        id_col.addWidget(self.email_lbl)
        hdr.addLayout(id_col, 1)

        self.plan_badge_lbl = QLabel("GUEST", self)
        self.plan_badge_lbl.setObjectName("AccountPlanBadge")
        hdr.addWidget(self.plan_badge_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(hdr)

        # Editable display name row (shown for signed-in Free/Pro)
        self.name_row_widget = QWidget(self)
        name_row = QHBoxLayout(self.name_row_widget)
        name_row.setContentsMargins(0, 0, 0, 0)
        name_row.setSpacing(6)
        self.name_input = QLineEdit(self.name_row_widget)
        self.name_input.setFixedHeight(30)
        self.name_input.setPlaceholderText(t("ameba_auth.display_name_lbl", "Display Name"))
        self.name_input.returnPressed.connect(self._save_display_name)
        self.save_name_btn = QPushButton(t("ameba_auth.save_name_btn", "Save"), self.name_row_widget)
        self.save_name_btn.setFixedHeight(30)
        self.save_name_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.save_name_btn.clicked.connect(self._save_display_name)
        name_row.addWidget(self.name_input, 1)
        name_row.addWidget(self.save_name_btn, 0)
        root.addWidget(self.name_row_widget)

        # Rolling Quota Meters
        self.quotas_box = QFrame(self)
        self.quotas_box.setObjectName("PopoverQuotasBox")
        q_layout = QVBoxLayout(self.quotas_box)
        q_layout.setContentsMargins(12, 10, 12, 10)
        q_layout.setSpacing(8)

        q_hdr = QHBoxLayout()
        self.quotas_title_lbl = QLabel(
            t("ameba_auth.quotas_header", "Rolling 24h Quotas"),
            self.quotas_box,
        )
        q_hdr.addWidget(self.quotas_title_lbl, 1)
        self.refresh_btn = QToolButton(self.quotas_box)
        self.refresh_btn.setObjectName("PopoverRefreshBtn")
        self.refresh_btn.setAutoRaise(True)
        self.refresh_btn.setFixedSize(24, 24)
        self.refresh_btn.setIconSize(QSize(14, 14))
        self.refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.refresh_btn.setToolTip(t("ameba_auth.refresh_btn", "Refresh"))
        self.refresh_btn.clicked.connect(self._trigger_refresh)
        q_hdr.addWidget(self.refresh_btn, 0)
        q_layout.addLayout(q_hdr)

        self.videos_meter = _QuotaMeterRow(t("ameba_auth.quota_videos", "Videos"), self.quotas_box)
        self.images_meter = _QuotaMeterRow(t("ameba_auth.quota_images", "Raw Images"), self.quotas_box)
        self.conversions_meter = _QuotaMeterRow(
            t("ameba_auth.quota_conversions", "Conversions"), self.quotas_box
        )
        q_layout.addWidget(self.videos_meter)
        q_layout.addWidget(self.images_meter)
        q_layout.addWidget(self.conversions_meter)
        root.addWidget(self.quotas_box)

        self.status_lbl = QLabel("", self)
        self.status_lbl.setObjectName("muted")
        self.status_lbl.setWordWrap(True)
        self.status_lbl.hide()
        root.addWidget(self.status_lbl)

        # Action Buttons
        self.upgrade_btn = QPushButton(
            t("ameba_auth.upgrade_pro_btn", "Upgrade to Pro"),
            self,
        )
        self.upgrade_btn.setObjectName("primary")
        self.upgrade_btn.setFixedHeight(34)
        self.upgrade_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.upgrade_btn.clicked.connect(self._on_upgrade_clicked)
        root.addWidget(self.upgrade_btn)

        self.auth_action_btn = QPushButton(
            t("ameba_auth.sign_out_btn", "Sign Out"),
            self,
        )
        self.auth_action_btn.setFixedHeight(32)
        self.auth_action_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.auth_action_btn.clicked.connect(self._on_auth_action_clicked)
        root.addWidget(self.auth_action_btn)

    def refresh_from_service(self) -> None:
        tier = self._auth_service.tier
        profile = self._auth_service.profile
        quotas = self._auth_service.quotas

        if tier == AccountTier.ANONYMOUS:
            self.email_lbl.setText("Guest Mode (720p · 5/24h)")
            self.plan_badge_lbl.setText(t("ameba_auth.plan_guest", "GUEST"))
            self.name_row_widget.hide()
            self.refresh_btn.hide()
            self.upgrade_btn.setText(t("ameba_auth.sign_in_free_btn", "Sign In / Create Free Account"))
            self.upgrade_btn.show()
            self.auth_action_btn.setText(t("ameba_auth.upgrade_pro_btn", "Upgrade to Pro"))
        elif tier == AccountTier.PRO:
            email = profile.email if profile else ""
            name = profile.display_name if profile else "AMEBA Pro"
            self.email_lbl.setText(email or name)
            if not self.name_input.hasFocus():
                self.name_input.setText(name)
            self.plan_badge_lbl.setText(t("ameba_auth.plan_pro", "PRO"))
            self.name_row_widget.show()
            self.refresh_btn.show()
            self.upgrade_btn.hide()
            self.auth_action_btn.setText(t("ameba_auth.sign_out_btn", "Sign Out"))
        else:
            email = profile.email if profile else ""
            name = profile.display_name if profile else "AMEBA User"
            self.email_lbl.setText(email or name)
            if not self.name_input.hasFocus():
                self.name_input.setText(name)
            self.plan_badge_lbl.setText(t("ameba_auth.plan_free", "FREE"))
            self.name_row_widget.show()
            self.refresh_btn.show()
            self.upgrade_btn.setText(t("ameba_auth.upgrade_pro_btn", "Upgrade to Pro"))
            self.upgrade_btn.show()
            self.auth_action_btn.setText(t("ameba_auth.sign_out_btn", "Sign Out"))

        self.videos_meter.update_bucket(
            quotas.get("videos"), label_text=t("ameba_auth.quota_videos", "Videos")
        )
        self.images_meter.update_bucket(
            quotas.get("images"), label_text=t("ameba_auth.quota_images", "Raw Images")
        )
        self.conversions_meter.update_bucket(
            quotas.get("conversions"), label_text=t("ameba_auth.quota_conversions", "Conversions")
        )
        self.apply_theme()
        self.adjustSize()

    def show_anchored_above(self, anchor: QWidget | None, margin: int = 8) -> None:
        """Show the popover anchored upward-right from *anchor*, clamped inside the active screen."""
        self.refresh_from_service()
        self.adjustSize()
        if anchor is None:
            self.show()
            return
        top_left = anchor.mapToGlobal(QPoint(0, 0))
        pop_w = self.width() or 320
        pop_h = self.height() or self.sizeHint().height() or 340
        target_x = top_left.x() + anchor.width() + margin
        target_y = top_left.y() + anchor.height() - pop_h
        screen = anchor.screen() or QApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            target_x = max(avail.left() + 8, min(target_x, avail.right() - pop_w - 8))
            target_y = max(avail.top() + 8, min(target_y, avail.bottom() - pop_h - 8))
        self.move(target_x, target_y)
        self.show()
        self.raise_()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if _is_qt_valid(self):
            self.refresh_from_service()

    def trigger_silent_refresh(self, *, min_interval_seconds: float = 30.0) -> None:
        """Kick off a throttled background quota/profile sync when opening the popover."""
        if self._auth_service.session is None:
            return
        now = time.monotonic()
        if (now - self._last_refresh_monotonic) < max(0.0, float(min_interval_seconds)):
            return
        self._start_refresh_worker(silent=True)

    def _trigger_refresh(self) -> None:
        self._start_refresh_worker(silent=False)

    def _start_refresh_worker(self, *, silent: bool) -> None:
        if self._refresh_worker is not None and self._refresh_worker.isRunning():
            return
        self._refresh_is_silent = bool(silent)
        self.refresh_btn.setEnabled(False)
        worker = _RefreshAccountWorker(self._auth_service, parent=self)
        worker.completed.connect(self._on_refresh_done)
        worker.failed.connect(self._on_refresh_failed)
        worker.finished.connect(self._on_refresh_finished)
        worker.finished.connect(worker.deleteLater)
        self._refresh_worker = worker
        worker.start()

    def _on_refresh_done(self, _profile, _quotas) -> None:
        self._last_refresh_monotonic = time.monotonic()
        if _is_qt_valid(self):
            self.status_lbl.hide()
            self.refresh_from_service()

    def _on_refresh_failed(self, err: str) -> None:
        if self._refresh_is_silent:
            logger.debug("Silent account popover refresh deferred: %s", err)
            if _is_qt_valid(self):
                self.refresh_from_service()
            return
        if _is_qt_valid(self):
            self.status_lbl.setText(err)
            self.status_lbl.show()
            self.refresh_from_service()
            self.adjustSize()

    def _on_refresh_finished(self) -> None:
        self._refresh_is_silent = False
        if _is_qt_valid(self):
            self.refresh_btn.setEnabled(True)
        self._refresh_worker = None

    def _save_display_name(self) -> None:
        new_name = self.name_input.text().strip()
        if not new_name:
            return
        if self._save_name_worker is not None and self._save_name_worker.isRunning():
            return
        self.save_name_btn.setEnabled(False)
        worker = _SaveNameWorker(self._auth_service, new_name, parent=self)
        worker.saved.connect(self._on_name_saved)
        worker.failed.connect(self._on_refresh_failed)
        worker.finished.connect(self._on_name_save_finished)
        worker.finished.connect(worker.deleteLater)
        self._save_name_worker = worker
        worker.start()

    def _on_name_saved(self, _profile) -> None:
        if _is_qt_valid(self):
            self.status_lbl.hide()
            self.refresh_from_service()

    def _on_name_save_finished(self) -> None:
        if _is_qt_valid(self):
            self.save_name_btn.setEnabled(True)
        self._save_name_worker = None

    def _on_upgrade_clicked(self) -> None:
        tier = self._auth_service.tier
        self.hide()
        if tier == AccountTier.ANONYMOUS:
            self.sign_in_requested.emit()
            return
        dlg = UpgradeOrSignInDialog(
            GateDecision(
                allowed=False,
                reason=GateReason.PRO_REQUIRED,
                badge="pro",
                message=t(
                    "ameba_auth.pro_placeholder_msg",
                    "Upgrade to Pro for unlimited rolling quotas, 4K–8K capture, 8 concurrent workers, and the Custom Theme Editor.",
                ),
            ),
            self.parentWidget(),
        )
        dlg.exec()

    def _on_auth_action_clicked(self) -> None:
        tier = self._auth_service.tier
        self.hide()
        if tier == AccountTier.ANONYMOUS:
            dlg = UpgradeOrSignInDialog(
                GateDecision(
                    allowed=False,
                    reason=GateReason.PRO_REQUIRED,
                    badge="pro",
                    message=t(
                        "ameba_auth.pro_placeholder_msg",
                        "Upgrade to Pro for unlimited rolling quotas, 4K–8K capture, 8 concurrent workers, and the Custom Theme Editor.",
                    ),
                ),
                self.parentWidget(),
            )
            dlg.exec()
            return
        self.sign_out_requested.emit()

    def apply_theme(self, theme: dict[str, str] | None = None) -> None:
        if self._applying_theme:
            return
        self._applying_theme = True
        try:
            resolved = normalize_theme(theme) if isinstance(theme, dict) else _active_theme()
            tokens = theme_palette_tokens(resolved)
            ft = app_font_tokens()
            tier = self._auth_service.tier

            icon_name = "pro_star" if tier == AccountTier.PRO else "account_badge"
            icon_color = tokens["accent"] if tier == AccountTier.PRO else tokens["text"]
            self.avatar_icon_lbl.setPixmap(
                themed_icon(icon_name, theme=resolved, color=icon_color, size=20).pixmap(20, 20)
            )
            self.refresh_btn.setIcon(
                themed_icon("update", theme=resolved, color=tokens["text"], size=14)
            )
            hover_bg = _blend_hex(tokens["surface_2"], tokens["text"], 0.08)
            self.refresh_btn.setStyleSheet(
                f"QToolButton#PopoverRefreshBtn {{"
                f"  padding: 0px; min-width: 24px; min-height: 24px;"
                f"  border: none; border-radius: 6px; background: transparent;"
                f"}}"
                f"QToolButton#PopoverRefreshBtn:hover {{ background-color: {hover_bg}; }}"
            )
            self.save_name_btn.setStyleSheet(
                "QPushButton { min-height: 18px; padding: 3px 10px; }"
            )
            self.upgrade_btn.setStyleSheet(
                f"QPushButton#primary {{"
                f"  background-color: {tokens['accent']}; color: {tokens['accent_fg']};"
                f"  border: 1px solid {tokens['accent']}; border-radius: 8px;"
                f"  font-weight: 600; min-height: 20px; padding: 4px 12px;"
                f"}}"
                f"QPushButton#primary:hover {{"
                f"  background-color: {tokens['accent_hover']}; border-color: {tokens['accent_hover']};"
                f"}}"
            )
            self.auth_action_btn.setStyleSheet(
                "QPushButton { min-height: 20px; padding: 4px 12px; }"
            )

            self.setStyleSheet(
                f"QFrame#AccountPopover {{"
                f"  background-color: {tokens['bg_card']};"
                f"  border: 1px solid {tokens['border_strong']};"
                f"  border-radius: 12px;"
                f"}}"
            )
            self.quotas_box.setStyleSheet(
                f"QFrame#PopoverQuotasBox {{"
                f"  background-color: {tokens['bg_input']};"
                f"  border: 1px solid {tokens['border']};"
                f"  border-radius: 8px;"
                f"}}"
            )
            badge_bg = (
                _blend_hex(tokens["panel_bg"], tokens["accent"], 0.22)
                if tier == AccountTier.PRO
                else tokens["surface_2"]
            )
            self.plan_badge_lbl.setStyleSheet(
                f"QLabel#AccountPlanBadge {{"
                f"  background-color: {badge_bg}; color: {tokens['text']};"
                f"  border: 1px solid {tokens['border_strong']}; border-radius: 8px;"
                f"  padding: 2px 8px; font-size: {ft['pt_sm']}pt; font-weight: 700;"
                f"}}"
            )
            self.quotas_title_lbl.setStyleSheet(
                f"font-size: {ft['pt_sm']}pt; font-weight: 600; color: {tokens['text']}; background: transparent;"
            )
            self.email_lbl.setStyleSheet(
                f"font-size: {ft['pt_sm']}pt; color: {tokens['muted']}; background: transparent;"
            )
            for meter in (self.videos_meter, self.images_meter, self.conversions_meter):
                meter.name_lbl.setStyleSheet(
                    f"font-size: {ft['pt_sm']}pt; color: {tokens['text']}; background: transparent;"
                )
                meter.value_lbl.setStyleSheet(
                    f"font-size: {ft['pt_sm']}pt; color: {tokens['muted']}; background: transparent;"
                )
                meter.reset_lbl.setStyleSheet(
                    f"font-size: {ft['pt_sm']}pt; color: {tokens['muted']}; background: transparent;"
                )
                meter.bar.setStyleSheet(
                    f"QProgressBar {{ background-color: {tokens['panel_bg']}; border: none; border-radius: 3px; }}"
                    f"QProgressBar::chunk {{ background-color: {tokens['accent']}; border-radius: 3px; }}"
                )
            sync_widget_tree_palettes(self, resolved)
        finally:
            self._applying_theme = False

    def refresh_theme(self, theme=None) -> None:
        self.apply_theme(theme)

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
            self.apply_theme()

    def shutdown(self) -> None:
        for attr in ("_refresh_worker", "_save_name_worker"):
            worker = getattr(self, attr, None)
            setattr(self, attr, None)
            if worker is not None:
                detach_running_worker(worker, grace_ms=500)

    def closeEvent(self, event) -> None:
        self.shutdown()
        super().closeEvent(event)


__all__ = ["AccountPopover", "UpgradeOrSignInDialog"]
