"""Standalone, frameless AMEBA Studio Sign-In / Sign-Up gate window."""

from __future__ import annotations

import logging
import threading

from PySide6.QtCore import QEvent, QPoint, QSize, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid as _is_qt_valid

from ...auth.models import AuthState
from ...auth.pkce_loopback import PKCECancelledError
from ...auth.service import AuthService, get_auth_service
from ...config.manager import settings_manager
from ...services.i18n import t
from .icons import app_logo_pixmap, app_window_icon, themed_icon
from .theme import (
    _blend_hex,
    _rgba_string,
    app_font_tokens,
    is_applying_theme,
    normalize_theme,
    sync_widget_tree_palettes,
    theme_palette_tokens,
)
from .widgets import detach_running_worker

logger = logging.getLogger(__name__)


def _resolve_gate_theme() -> dict[str, str]:
    app = QApplication.instance()
    raw = app.property("ggu_theme") if app is not None else None
    if isinstance(raw, dict):
        return normalize_theme(raw)
    try:
        saved = settings_manager.get("theme_colors", None)
        if isinstance(saved, dict):
            return normalize_theme(saved)
    except Exception:
        pass
    return normalize_theme(None)


class _OAuthPkceWorker(QThread):
    """Run RFC 8252 browser PKCE sign-in off the Qt UI thread."""

    succeeded = Signal(object)
    cancelled = Signal()
    failed = Signal(str)

    def __init__(
        self,
        auth_service: AuthService,
        provider: str,
        cancel_event: threading.Event,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._auth_service = auth_service
        self._provider = provider
        self._cancel_event = cancel_event

    def run(self) -> None:
        try:
            state = self._auth_service.start_oauth_pkce(
                self._provider,
                cancel_event=self._cancel_event,
            )
            self.succeeded.emit(state)
        except PKCECancelledError:
            self.cancelled.emit()
        except Exception as exc:
            self.failed.emit(str(exc) or type(exc).__name__)


class _SendOtpWorker(QThread):
    """Send 6-digit email OTP off the Qt UI thread."""

    sent = Signal(str)
    failed = Signal(str)

    def __init__(
        self,
        auth_service: AuthService,
        email: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._auth_service = auth_service
        self._email = email

    def run(self) -> None:
        try:
            self._auth_service.send_email_otp(self._email)
            self.sent.emit(self._email)
        except Exception as exc:
            self.failed.emit(str(exc) or type(exc).__name__)


class _VerifyOtpWorker(QThread):
    """Verify 6-digit email OTP off the Qt UI thread."""

    verified = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        auth_service: AuthService,
        email: str,
        token: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._auth_service = auth_service
        self._email = email
        self._token = token

    def run(self) -> None:
        try:
            state = self._auth_service.verify_email_otp(self._email, self._token)
            self.verified.emit(state)
        except Exception as exc:
            self.failed.emit(str(exc) or type(exc).__name__)


class AuthGateWindow(QWidget):
    """Standalone frameless Sign-In / Sign-Up window shown before MainWindow is constructed."""

    authenticated = Signal(object)

    def __init__(
        self,
        auth_service: AuthService | None = None,
        parent: QWidget | None = None,
        *,
        embedded_overlay: bool = False,
    ) -> None:
        super().__init__(parent)
        self._auth_service = auth_service or get_auth_service()
        self._embedded_overlay = bool(embedded_overlay and parent is not None)
        self._drag_offset: QPoint | None = None
        self._oauth_cancel_event: threading.Event | None = None
        self._oauth_worker: _OAuthPkceWorker | None = None
        self._otp_send_worker: _SendOtpWorker | None = None
        self._otp_verify_worker: _VerifyOtpWorker | None = None
        self._pending_email: str = ""
        self._resend_seconds: int = 0
        self._applying_theme = False
        self._completed = False

        self._resend_timer = QTimer(self)
        self._resend_timer.setInterval(1000)
        self._resend_timer.timeout.connect(self._on_resend_tick)

        self.setObjectName("AuthGateWindow")
        self.setWindowTitle("AMEBA Studio — Sign In")
        if not self._embedded_overlay:
            self.setWindowFlags(
                Qt.WindowType.Window
                | Qt.WindowType.FramelessWindowHint
            )
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setFixedSize(430, 540)
        else:
            self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
            self.setFixedSize(484, 580)

        self._build_ui()
        self.apply_theme()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        if self._embedded_overlay:
            outer.setContentsMargins(32, 24, 32, 24)
        else:
            outer.setContentsMargins(5, 4, 5, 4)
        outer.setSpacing(0)

        self._card = QFrame(self)
        self._card.setObjectName("AuthGateCard")
        self._card.setFixedWidth(420)
        self._card_shadow = QGraphicsDropShadowEffect(self._card)
        self._card_shadow.setBlurRadius(48)
        self._card_shadow.setOffset(0, 12)
        self._card_shadow.setColor(QColor(0, 0, 0, 115))
        self._card.setGraphicsEffect(self._card_shadow)
        outer.addWidget(self._card, 0, Qt.AlignmentFlag.AlignCenter)

        root = QVBoxLayout(self._card)
        root.setContentsMargins(32, 28, 32, 28)
        root.setSpacing(6)

        # Header row: balanced spacer + centered logo + top-right close button
        top_bar = QHBoxLayout()
        top_bar.setContentsMargins(0, 0, 0, 0)
        top_spacer = QWidget(self._card)
        top_spacer.setFixedSize(26, 26)
        top_spacer.setStyleSheet("background: transparent;")
        top_bar.addWidget(top_spacer, 0, Qt.AlignmentFlag.AlignTop)
        top_bar.addStretch(1)

        self.logo_lbl = QLabel(self._card)
        self.logo_lbl.setFixedSize(36, 36)
        self.logo_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        top_bar.addWidget(self.logo_lbl, 0, Qt.AlignmentFlag.AlignCenter)

        top_bar.addStretch(1)
        self.close_btn = QToolButton(self._card)
        self.close_btn.setObjectName("AuthGateCloseBtn")
        self.close_btn.setAutoRaise(True)
        self.close_btn.setFixedSize(26, 26)
        self.close_btn.setIconSize(QSize(14, 14))
        self.close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_btn.setToolTip(t("dialogs.close", "Close"))
        self.close_btn.setAccessibleName(t("dialogs.close", "Close"))
        self.close_btn.clicked.connect(self.close)
        top_bar.addWidget(self.close_btn, 0, Qt.AlignmentFlag.AlignTop)
        root.addLayout(top_bar)

        self.title_lbl = QLabel(
            t("ameba_auth.welcome_title", "Welcome to AMEBA Studio"),
            self._card,
        )
        self.title_lbl.setObjectName("AuthGateTitle")
        self.title_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        root.addWidget(self.title_lbl)

        self.subtitle_lbl = QLabel(
            t(
                "ameba_auth.welcome_subtitle",
                "Unlock 1080p–8K capture and GPU conversion.",
            ),
            self._card,
        )
        self.subtitle_lbl.setObjectName("muted")
        self.subtitle_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.subtitle_lbl.setWordWrap(True)
        root.addWidget(self.subtitle_lbl)
        root.addSpacing(4)

        # OAuth stack: Page 0 = 3 sleek 42px OAuth buttons; Page 1 = inline waiting + Cancel
        self.oauth_stack = QStackedWidget(self._card)
        self.oauth_stack.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.oauth_stack.setMinimumHeight(146)

        oauth_buttons_page = QWidget(self.oauth_stack)
        oauth_col = QVBoxLayout(oauth_buttons_page)
        oauth_col.setContentsMargins(0, 0, 0, 0)
        oauth_col.setSpacing(10)

        self.google_btn = QPushButton(
            t("ameba_auth.continue_google", "Continue with Google"),
            oauth_buttons_page,
        )
        self.github_btn = QPushButton(
            t("ameba_auth.continue_github", "Continue with GitHub"),
            oauth_buttons_page,
        )
        self.discord_btn = QPushButton(
            t("ameba_auth.continue_discord", "Continue with Discord"),
            oauth_buttons_page,
        )
        for btn, provider in (
            (self.google_btn, "google"),
            (self.github_btn, "github"),
            (self.discord_btn, "discord"),
        ):
            btn.setObjectName(f"OAuthBtn_{provider}")
            btn.setFixedHeight(42)
            btn.setIconSize(QSize(20, 20))
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _c=False, p=provider: self._start_oauth(p))
            oauth_col.addWidget(btn)

        oauth_waiting_page = QWidget(self.oauth_stack)
        wait_col = QVBoxLayout(oauth_waiting_page)
        wait_col.setContentsMargins(0, 4, 0, 4)
        wait_col.setSpacing(6)
        wait_col.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.waiting_frame = QFrame(oauth_waiting_page)
        self.waiting_frame.setObjectName("AuthWaitingFrame")
        wf_layout = QVBoxLayout(self.waiting_frame)
        wf_layout.setContentsMargins(14, 12, 14, 12)
        wf_layout.setSpacing(8)
        self.waiting_spinner_lbl = QLabel(self.waiting_frame)
        self.waiting_spinner_lbl.setFixedSize(22, 22)
        self.waiting_spinner_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        wf_layout.addWidget(self.waiting_spinner_lbl, 0, Qt.AlignmentFlag.AlignHCenter)

        self.waiting_lbl = QLabel(
            t("ameba_auth.waiting_browser", "Waiting for browser sign-in..."),
            self.waiting_frame,
        )
        self.waiting_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.waiting_lbl.setWordWrap(True)
        self.waiting_lbl.setMinimumHeight(34)
        wf_layout.addWidget(self.waiting_lbl)

        self.cancel_oauth_btn = QPushButton(
            t("ameba_auth.cancel_oauth", "Cancel"),
            self.waiting_frame,
        )
        self.cancel_oauth_btn.setFixedHeight(32)
        self.cancel_oauth_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_oauth_btn.clicked.connect(self._cancel_oauth)
        wf_layout.addWidget(self.cancel_oauth_btn, 0, Qt.AlignmentFlag.AlignHCenter)
        wait_col.addWidget(self.waiting_frame)

        self.oauth_stack.addWidget(oauth_buttons_page)
        self.oauth_stack.addWidget(oauth_waiting_page)
        root.addWidget(self.oauth_stack)

        # Divider: "or continue with email"
        div_row = QHBoxLayout()
        div_row.setContentsMargins(0, 2, 0, 2)
        div_row.setSpacing(10)
        self._div_left = QFrame(self._card)
        self._div_left.setFixedHeight(1)
        self._div_right = QFrame(self._card)
        self._div_right.setFixedHeight(1)
        self.divider_lbl = QLabel(
            t("ameba_auth.or_email_divider", "or continue with email"),
            self._card,
        )
        self.divider_lbl.setObjectName("muted")
        div_row.addWidget(self._div_left, 1)
        div_row.addWidget(self.divider_lbl, 0)
        div_row.addWidget(self._div_right, 1)
        root.addLayout(div_row)

        # Email / OTP stack
        self.email_stack = QStackedWidget(self._card)
        self.email_stack.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        email_page = QWidget(self.email_stack)
        email_col = QVBoxLayout(email_page)
        email_col.setContentsMargins(0, 0, 0, 0)
        email_col.setSpacing(10)
        self.email_input = QLineEdit(email_page)
        self.email_input.setObjectName("AuthEmailInput")
        self.email_input.setFixedHeight(42)
        self.email_input.setPlaceholderText(
            t("ameba_auth.email_placeholder", "you@example.com")
        )
        self.email_input.returnPressed.connect(self._send_otp_clicked)
        email_col.addWidget(self.email_input)

        self.send_code_btn = QPushButton(
            t("ameba_auth.send_code_btn", "Send 6-Digit Code"),
            email_page,
        )
        self.send_code_btn.setObjectName("primary")
        self.send_code_btn.setFixedHeight(42)
        self.send_code_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.send_code_btn.clicked.connect(self._send_otp_clicked)
        email_col.addWidget(self.send_code_btn)

        otp_page = QWidget(self.email_stack)
        otp_col = QVBoxLayout(otp_page)
        otp_col.setContentsMargins(0, 0, 0, 0)
        otp_col.setSpacing(4)
        self.otp_hint_lbl = QLabel("", otp_page)
        self.otp_hint_lbl.setObjectName("muted")
        self.otp_hint_lbl.setWordWrap(True)
        otp_col.addWidget(self.otp_hint_lbl)

        self.otp_input = QLineEdit(otp_page)
        self.otp_input.setObjectName("AuthOtpInput")
        self.otp_input.setFixedHeight(36)
        self.otp_input.setMaxLength(12)
        self.otp_input.setPlaceholderText(t("ameba_auth.otp_placeholder", "123456"))
        self.otp_input.returnPressed.connect(self._verify_otp_clicked)
        otp_col.addWidget(self.otp_input)

        self.verify_btn = QPushButton(
            t("ameba_auth.verify_btn", "Verify & Enter AMEBA Studio"),
            otp_page,
        )
        self.verify_btn.setObjectName("primary")
        self.verify_btn.setFixedHeight(36)
        self.verify_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.verify_btn.clicked.connect(self._verify_otp_clicked)
        otp_col.addWidget(self.verify_btn)

        otp_actions = QHBoxLayout()
        otp_actions.setContentsMargins(0, 0, 0, 0)
        otp_actions.setSpacing(8)
        self.resend_btn = QPushButton(t("ameba_auth.resend_btn", "Resend Code"), otp_page)
        self.resend_btn.setObjectName("AuthOtpActionBtn")
        self.resend_btn.setFixedHeight(26)
        self.resend_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.resend_btn.clicked.connect(self._resend_otp_clicked)

        self.change_email_btn = QPushButton(
            t("ameba_auth.change_email_btn", "Change"),
            otp_page,
        )
        self.change_email_btn.setObjectName("AuthOtpActionBtn")
        self.change_email_btn.setFixedHeight(26)
        self.change_email_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.change_email_btn.clicked.connect(self._switch_to_email_page)
        otp_actions.addWidget(self.resend_btn, 1)
        otp_actions.addWidget(self.change_email_btn, 0)
        otp_col.addLayout(otp_actions)

        self.email_stack.addWidget(email_page)
        self.email_stack.addWidget(otp_page)
        root.addWidget(self.email_stack)

        # Inline error message
        self.error_lbl = QLabel("", self._card)
        self.error_lbl.setObjectName("AuthGateError")
        self.error_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.error_lbl.setWordWrap(True)
        self.error_lbl.hide()
        root.addWidget(self.error_lbl)

        root.addStretch(1)

        # Guest footer ghost button
        self.guest_btn = QPushButton(
            t("ameba_auth.guest_prompt", "Continue as Guest"),
            self._card,
        )
        self.guest_btn.setObjectName("AuthGuestBtn")
        self.guest_btn.setFlat(True)
        self.guest_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.guest_btn.clicked.connect(self._continue_as_guest)
        root.addWidget(self.guest_btn, 0, Qt.AlignmentFlag.AlignHCenter)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._embedded_overlay:
            return
        screen = QApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            x = geo.x() + max(0, (geo.width() - self.width()) // 2)
            y = geo.y() + max(0, (geo.height() - self.height()) // 2)
            self.move(x, y)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and event.position().y() <= 48:
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        self._drag_offset = None
        super().mouseReleaseEvent(event)

    def apply_theme(self, theme: dict[str, str] | None = None) -> None:
        if self._applying_theme:
            return
        self._applying_theme = True
        try:
            resolved = normalize_theme(theme) if isinstance(theme, dict) else _resolve_gate_theme()
            tokens = theme_palette_tokens(resolved)
            ft = app_font_tokens()
            dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))

            win_icon = app_window_icon(resolved)
            if not win_icon.isNull():
                self.setWindowIcon(win_icon)

            logo_pm = app_logo_pixmap(36, theme=resolved, dpr=dpr)
            if not logo_pm.isNull():
                self.logo_lbl.setPixmap(logo_pm)

            self.close_btn.setIcon(themed_icon("close", theme=resolved, color=tokens["text"], size=14))
            self.google_btn.setIcon(themed_icon("oauth_google", theme=resolved, color=tokens["text"], size=20))
            self.github_btn.setIcon(themed_icon("oauth_github", theme=resolved, color=tokens["text"], size=20))
            self.discord_btn.setIcon(themed_icon("oauth_discord", theme=resolved, color=tokens["text"], size=20))
            if hasattr(self, "waiting_spinner_lbl"):
                self.waiting_spinner_lbl.setPixmap(
                    themed_icon("spinner_scan", theme=resolved, color=tokens["accent"], size=20).pixmap(20, 20)
                )

            is_light = bool(tokens["is_light"])
            card_bg = (
                _blend_hex(tokens["bg_card"], tokens["text"], 0.03)
                if not is_light
                else tokens["bg_card"]
            )
            inner_border = _rgba_string(tokens["text"], 0.10)
            input_bg = tokens["bg_input"]
            soft_fill = _blend_hex(card_bg, tokens["text"], 0.05 if not is_light else 0.04)
            hover_bg = _blend_hex(card_bg, tokens["text"], 0.10 if not is_light else 0.08)

            if hasattr(self, "_card_shadow"):
                self._card_shadow.setBlurRadius(48)
                self._card_shadow.setColor(QColor(0, 0, 0, 55 if is_light else 125))

            self._card.setStyleSheet(
                f"QFrame#AuthGateCard {{"
                f"  background-color: {card_bg};"
                f"  border: 1px solid {inner_border};"
                f"  border-radius: 20px;"
                f"}}"
                f"QFrame#AuthGateCard QStackedWidget,"
                f"QFrame#AuthGateCard QStackedWidget > QWidget {{"
                f"  background: transparent;"
                f"}}"
            )
            self.close_btn.setStyleSheet(
                f"QToolButton#AuthGateCloseBtn {{"
                f"  padding: 0px; min-width: 26px; min-height: 26px;"
                f"  border: none; border-radius: 8px; background: transparent;"
                f"}}"
                f"QToolButton#AuthGateCloseBtn:hover {{ background-color: {hover_bg}; }}"
            )
            self.title_lbl.setStyleSheet(
                f"font-size: {ft['pt_lg']}pt; font-weight: 700; color: {tokens['text']}; background: transparent;"
            )
            self.subtitle_lbl.setStyleSheet(
                f"font-size: {ft['pt_sm']}pt; color: {tokens['muted']}; background: transparent;"
            )
            self.divider_lbl.setStyleSheet(
                f"font-size: {ft['pt_sm']}pt; color: {tokens['muted']}; background: transparent;"
            )
            self._div_left.setStyleSheet(f"background: {tokens['border']}; border: none;")
            self._div_right.setStyleSheet(f"background: {tokens['border']}; border: none;")

            oauth_btn_qss = (
                f"QPushButton {{"
                f"  background-color: {soft_fill}; color: {tokens['text']};"
                f"  border: 1px solid {inner_border}; border-radius: 10px;"
                f"  font-size: {ft['pt_md']}pt; font-weight: 600;"
                f"  min-height: 24px; padding: 6px 14px;"
                f"}}"
                f"QPushButton:hover {{ background-color: {hover_bg}; border-color: {tokens['border_strong']}; }}"
            )
            for btn in (self.google_btn, self.github_btn, self.discord_btn):
                btn.setStyleSheet(oauth_btn_qss)

            input_qss = (
                f"QLineEdit {{"
                f"  background-color: {input_bg}; color: {tokens['text']};"
                f"  border: 1px solid {tokens['border']}; border-radius: 10px;"
                f"  padding: 6px 12px; min-height: 24px;"
                f"}}"
                f"QLineEdit:focus {{ border-color: {tokens['accent']}; }}"
            )
            self.email_input.setStyleSheet(input_qss)
            self.otp_input.setStyleSheet(input_qss)

            primary_btn_qss = (
                f"QPushButton#primary {{"
                f"  background-color: {tokens['accent']}; color: {tokens['accent_fg']};"
                f"  border: 1px solid {tokens['accent']}; border-radius: 10px;"
                f"  font-weight: 600; min-height: 24px; padding: 6px 14px;"
                f"}}"
                f"QPushButton#primary:hover {{"
                f"  background-color: {tokens['accent_hover']}; border-color: {tokens['accent_hover']};"
                f"}}"
            )
            self.send_code_btn.setStyleSheet(primary_btn_qss)
            self.verify_btn.setStyleSheet(primary_btn_qss)

            otp_action_qss = (
                f"QPushButton {{"
                f"  background-color: {soft_fill}; color: {tokens['text']};"
                f"  border: 1px solid {tokens['border']}; border-radius: 8px;"
                f"  font-size: {ft['pt_sm']}pt; min-height: 18px; padding: 2px 10px;"
                f"}}"
                f"QPushButton:hover {{ background-color: {hover_bg}; border-color: {tokens['border_strong']}; }}"
                f"QPushButton:disabled {{ color: {tokens['muted']}; }}"
            )
            self.resend_btn.setStyleSheet(otp_action_qss)
            self.change_email_btn.setStyleSheet(otp_action_qss)

            self.waiting_frame.setStyleSheet(
                f"QFrame#AuthWaitingFrame {{"
                f"  background-color: {soft_fill}; border: 1px solid {tokens['border']}; border-radius: 12px;"
                f"}}"
            )
            self.waiting_lbl.setStyleSheet(
                f"font-size: {ft['pt_md']}pt; color: {tokens['text']}; background: transparent;"
            )
            self.error_lbl.setStyleSheet(
                f"QLabel#AuthGateError {{"
                f"  font-size: {ft['pt_sm']}pt; color: {tokens['danger']};"
                f"  background: transparent; padding: 1px 4px;"
                f"}}"
            )
            self.guest_btn.setStyleSheet(
                f"QPushButton#AuthGuestBtn {{"
                f"  font-size: {ft['pt_sm']}pt; color: {tokens['muted']};"
                f"  background: transparent; border: none; border-radius: 8px;"
                f"  min-height: 20px; padding: 4px 14px; font-weight: 500;"
                f"}}"
                f"QPushButton#AuthGuestBtn:hover {{ color: {tokens['text']}; background-color: {soft_fill}; }}"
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

    def _set_error(self, message: str = "") -> None:
        text = str(message or "").strip()
        if text:
            self.error_lbl.setText(text)
            self.error_lbl.show()
        else:
            self.error_lbl.clear()
            self.error_lbl.hide()

    def _start_oauth(self, provider: str) -> None:
        if self._oauth_worker is not None and self._oauth_worker.isRunning():
            return
        self._set_error("")
        self._oauth_cancel_event = threading.Event()
        self.oauth_stack.setCurrentIndex(1)
        self.waiting_lbl.setText(
            t("ameba_auth.waiting_browser", "Waiting for browser sign-in...")
        )

        worker = _OAuthPkceWorker(
            self._auth_service,
            provider,
            self._oauth_cancel_event,
            parent=self,
        )
        worker.succeeded.connect(self._on_auth_succeeded)
        worker.cancelled.connect(self._on_oauth_cancelled)
        worker.failed.connect(self._on_oauth_failed)
        worker.finished.connect(self._on_oauth_finished)
        worker.finished.connect(worker.deleteLater)
        self._oauth_worker = worker
        worker.start()

    def _cancel_oauth(self) -> None:
        if self._oauth_cancel_event is not None:
            self._oauth_cancel_event.set()
        self.oauth_stack.setCurrentIndex(0)

    def _on_oauth_cancelled(self) -> None:
        if _is_qt_valid(self):
            self.oauth_stack.setCurrentIndex(0)

    def _on_oauth_failed(self, err: str) -> None:
        if not _is_qt_valid(self):
            return
        self.oauth_stack.setCurrentIndex(0)
        self._set_error(err)

    def _on_oauth_finished(self) -> None:
        self._oauth_worker = None

    def _send_otp_clicked(self) -> None:
        email = self.email_input.text().strip()
        if not email or "@" not in email:
            self._set_error("Enter a valid email address.")
            self.email_input.setFocus()
            return
        if self._otp_send_worker is not None and self._otp_send_worker.isRunning():
            return

        self._set_error("")
        self.send_code_btn.setEnabled(False)
        self.send_code_btn.setText(t("ameba_auth.sending_code", "Sending code..."))

        worker = _SendOtpWorker(self._auth_service, email, parent=self)
        worker.sent.connect(self._on_otp_sent)
        worker.failed.connect(self._on_otp_send_failed)
        worker.finished.connect(self._on_otp_send_finished)
        worker.finished.connect(worker.deleteLater)
        self._otp_send_worker = worker
        worker.start()

    def _on_otp_sent(self, email: str) -> None:
        if not _is_qt_valid(self):
            return
        self._pending_email = email
        self.otp_hint_lbl.setText(
            t("ameba_auth.otp_hint", "Enter the 6-digit code sent to {email}", email=email)
        )
        self.otp_input.clear()
        self.email_stack.setCurrentIndex(1)
        self.otp_input.setFocus()
        self._start_resend_countdown(30)

    def _on_otp_send_failed(self, err: str) -> None:
        if _is_qt_valid(self):
            self._set_error(err)

    def _on_otp_send_finished(self) -> None:
        if _is_qt_valid(self):
            self.send_code_btn.setEnabled(True)
            self.send_code_btn.setText(t("ameba_auth.send_code_btn", "Send 6-Digit Code"))
        self._otp_send_worker = None

    def _start_resend_countdown(self, seconds: int = 30) -> None:
        self._resend_seconds = max(0, int(seconds))
        self._sync_resend_button()
        if self._resend_seconds > 0:
            self._resend_timer.start()
        else:
            self._resend_timer.stop()

    def _on_resend_tick(self) -> None:
        self._resend_seconds = max(0, self._resend_seconds - 1)
        self._sync_resend_button()
        if self._resend_seconds <= 0:
            self._resend_timer.stop()

    def _sync_resend_button(self) -> None:
        if self._resend_seconds > 0:
            self.resend_btn.setEnabled(False)
            self.resend_btn.setText(
                t("ameba_auth.resend_countdown", "Resend ({seconds}s)", seconds=self._resend_seconds)
            )
        else:
            self.resend_btn.setEnabled(True)
            self.resend_btn.setText(t("ameba_auth.resend_btn", "Resend Code"))

    def _resend_otp_clicked(self) -> None:
        if not self._pending_email or self._resend_seconds > 0:
            return
        self.email_input.setText(self._pending_email)
        self._send_otp_clicked()

    def _switch_to_email_page(self) -> None:
        self._resend_timer.stop()
        self._set_error("")
        self.email_stack.setCurrentIndex(0)
        self.email_input.setFocus()

    def _verify_otp_clicked(self) -> None:
        email = self._pending_email or self.email_input.text().strip()
        code = self.otp_input.text().strip()
        if not email or not code:
            self._set_error("Enter the 6-digit verification code sent to your email.")
            self.otp_input.setFocus()
            return
        if self._otp_verify_worker is not None and self._otp_verify_worker.isRunning():
            return

        self._set_error("")
        self.verify_btn.setEnabled(False)
        self.verify_btn.setText(t("ameba_auth.verifying_btn", "Verifying..."))

        worker = _VerifyOtpWorker(self._auth_service, email, code, parent=self)
        worker.verified.connect(self._on_auth_succeeded)
        worker.failed.connect(self._on_otp_verify_failed)
        worker.finished.connect(self._on_otp_verify_finished)
        worker.finished.connect(worker.deleteLater)
        self._otp_verify_worker = worker
        worker.start()

    def _on_otp_verify_failed(self, err: str) -> None:
        if _is_qt_valid(self):
            self._set_error(err)

    def _on_otp_verify_finished(self) -> None:
        if _is_qt_valid(self):
            self.verify_btn.setEnabled(True)
            self.verify_btn.setText(t("ameba_auth.verify_btn", "Verify & Enter AMEBA Studio"))
        self._otp_verify_worker = None

    def _continue_as_guest(self) -> None:
        state = self._auth_service.enter_guest_mode()
        self._on_auth_succeeded(state)

    def _on_auth_succeeded(self, state: AuthState) -> None:
        if self._completed or not _is_qt_valid(self):
            return
        self._completed = True
        self._resend_timer.stop()
        self.authenticated.emit(state)

    def shutdown(self) -> None:
        if _is_qt_valid(getattr(self, "_resend_timer", None)):
            self._resend_timer.stop()
        if self._oauth_cancel_event is not None:
            self._oauth_cancel_event.set()
        for attr in ("_oauth_worker", "_otp_send_worker", "_otp_verify_worker"):
            worker = getattr(self, attr, None)
            setattr(self, attr, None)
            if worker is not None:
                detach_running_worker(worker, grace_ms=500)

    def closeEvent(self, event) -> None:
        self.shutdown()
        super().closeEvent(event)


__all__ = ["AuthGateWindow"]
