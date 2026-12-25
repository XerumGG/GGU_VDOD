import re
import time
from PySide6.QtCore import QEvent, QSize, Qt, Signal, QUrl
from PySide6.QtWidgets import (
    QApplication, QDialog, QHBoxLayout, QVBoxLayout, QLabel, QPlainTextEdit,
    QPushButton, QProgressBar, QFrame
)
from PySide6.QtGui import QColor, QDesktopServices, QPalette

from ...auth.sanitizer import sanitize_log_text
from ...services.i18n import i18n, t
from .icons import themed_icon
from .theme import is_applying_theme


def _escape_qt_amp(text: str) -> str:
    """Escape literal ampersands as '&&' for Qt buttons so they never become mnemonics."""
    return re.sub(r"&&|&", "&&", str(text or ""))


def _relative_luminance(color: QColor) -> float:
    """Return WCAG relative luminance in [0.0, 1.0]."""
    def _channel(val: float) -> float:
        return val / 12.92 if val <= 0.03928 else ((val + 0.055) / 1.055) ** 2.4

    return (
        0.2126 * _channel(color.redF())
        + 0.7152 * _channel(color.greenF())
        + 0.0722 * _channel(color.blueF())
    )


def _contrast_ratio(c1: QColor, c2: QColor) -> float:
    l1 = _relative_luminance(c1)
    l2 = _relative_luminance(c2)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


class UpdateBanner(QFrame):
    """
    An inline banner that sits at the top or bottom of the main content area,
    showing update availability, progress, speed, and CTA buttons.
    """
    # Signals for user actions
    download_requested = Signal()
    install_requested = Signal(str)
    cancel_requested = Signal()
    dismiss_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("updateBanner")

        # State
        self.release_info = None
        self.installer_path = None
        self._last_progress_time = 0
        self._current_state = "hidden"
        self._applying_theme = False
        self._error_summary = ""
        self._error_raw_details = ""

        self.hide()
        self._build_ui()
        self._apply_theme_styles()
        i18n.language_changed.connect(self.retranslate_ui)

    def _resolve_theme_tokens(self, theme=None):
        from .theme import BASE_FONT_SIZE, normalize_theme, theme_palette_tokens

        app = QApplication.instance()
        raw_theme = theme if isinstance(theme, dict) else (app.property("ggu_theme") if app is not None else None)
        base_pt = BASE_FONT_SIZE
        if app is not None and app.font().pointSize() > 0:
            base_pt = app.font().pointSize()
        elif self.font().pointSize() > 0:
            base_pt = self.font().pointSize()
        base_pt = max(8, int(base_pt))

        active_theme = None
        if isinstance(raw_theme, dict):
            active_theme = normalize_theme(raw_theme)
            palette_tokens = theme_palette_tokens(active_theme)
            bg = active_theme["panel_background"]
            border = active_theme["border"]
            text = active_theme["text"]
            muted = active_theme["muted_text"]
            accent = active_theme["accent"]
            accent_text = active_theme["accent_text"]
            success = palette_tokens["success"]
            danger = palette_tokens["danger"]
            info = palette_tokens["info"]
            link_color = palette_tokens["link"]
        else:
            pal = app.palette() if app is not None else self.palette()
            bg_color = pal.color(QPalette.ColorRole.AlternateBase)
            if not bg_color.isValid():
                bg_color = pal.color(QPalette.ColorRole.Window)
            bg = bg_color.name()
            border = pal.color(QPalette.ColorRole.Mid).name()
            text = pal.color(QPalette.ColorRole.WindowText).name()
            muted = pal.color(QPalette.ColorRole.PlaceholderText).name()
            accent = pal.color(QPalette.ColorRole.Highlight).name()
            accent_text = pal.color(QPalette.ColorRole.HighlightedText).name()
            is_light_pal = _relative_luminance(QColor(bg)) > 0.35
            success = "#1b5e3a" if is_light_pal else "#70d6a0"
            danger = "#b71c1c" if is_light_pal else "#ff6b6b"
            info = None
            bg_qcolor = QColor(bg)
            accent_qcolor = QColor(accent)
            if _contrast_ratio(bg_qcolor, accent_qcolor) >= 4.5:
                link_color = accent
            elif is_light_pal:
                link_color = "#0d47a1"
            else:
                link_color = "#7ab8ff"

        return {
            "theme": active_theme,
            "bg": bg,
            "border": border,
            "text": text,
            "muted": muted,
            "accent_text": accent_text,
            "success": success,
            "danger": danger,
            "info": info or link_color,
            "link": link_color,
            "base_pt": base_pt,
            "title_pt": base_pt + 1,
            "status_pt": max(8, base_pt - 1),
            "icon_pt": base_pt + 6,
        }

    def refresh_theme(self, theme=None):
        self._apply_theme_styles(theme)

    def _apply_theme_styles(self, theme=None):
        if self._applying_theme:
            return
        self._applying_theme = True
        try:
            from .theme import sync_widget_tree_palettes

            tokens = self._resolve_theme_tokens(theme)
            self.setStyleSheet(f"""
                QFrame#updateBanner {{
                    background-color: {tokens['bg']};
                    border: 1px solid {tokens['border']};
                    border-radius: 6px;
                }}
                QFrame#updateBanner QLabel {{
                    background: transparent;
                    color: {tokens['text']};
                    font-size: {tokens['base_pt']}pt;
                }}
                QFrame#updateBanner QLabel#title {{
                    font-weight: bold;
                    font-size: {tokens['title_pt']}pt;
                    color: {tokens['text']};
                }}
                QFrame#updateBanner QLabel#status {{
                    color: {tokens['muted']};
                    font-size: {tokens['status_pt']}pt;
                }}
                QFrame#updateBanner QLabel#icon {{
                    font-size: {tokens['icon_pt']}pt;
                }}
                QFrame#updateBanner QPushButton#releaseLink {{
                    background: transparent;
                    border: none;
                    color: {tokens['link']};
                    text-decoration: underline;
                    font-size: {tokens['status_pt']}pt;
                    padding: 2px 4px;
                }}
            """)
            self._update_state_icons(tokens)
            sync_widget_tree_palettes(self, tokens.get("theme"))
        finally:
            self._applying_theme = False

    def _update_state_icons(self, tokens: dict | None = None):
        if not hasattr(self, "icon_label"):
            return
        resolved = tokens if tokens is not None else self._resolve_theme_tokens()
        active_theme = resolved.get("theme")

        if self._current_state == "ready":
            badge_icon, badge_color = "check", resolved["success"]
            primary_icon = "check"
        elif self._current_state == "error":
            badge_icon, badge_color = "alert", resolved["danger"]
            primary_icon = "update"
        elif self._current_state == "downloading":
            badge_icon, badge_color = "update", resolved["info"]
            primary_icon = "cancel"
        else:
            badge_icon, badge_color = "update", resolved["info"]
            primary_icon = "download"

        badge_pm = themed_icon(badge_icon, theme=active_theme, color=badge_color, size=20).pixmap(20, 20)
        if not badge_pm.isNull():
            self.icon_label.setText("")
            self.icon_label.setPixmap(badge_pm)

        if hasattr(self, "primary_btn"):
            self.primary_btn.setIcon(
                themed_icon(primary_icon, theme=active_theme, color=resolved["accent_text"], size=16)
            )
            self.primary_btn.setIconSize(QSize(16, 16))
        if hasattr(self, "secondary_btn"):
            self.secondary_btn.setIcon(
                themed_icon("cancel", theme=active_theme, color=resolved["text"], size=16)
            )
            self.secondary_btn.setIconSize(QSize(16, 16))
        if hasattr(self, "details_btn"):
            self.details_btn.setIcon(
                themed_icon("alert", theme=active_theme, color=resolved["text"], size=16)
            )
            self.details_btn.setIconSize(QSize(16, 16))
        if hasattr(self, "release_link_btn"):
            self.release_link_btn.setIcon(
                themed_icon("external_link", theme=active_theme, color=resolved["link"], size=14)
            )
            self.release_link_btn.setIconSize(QSize(14, 14))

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
            self._apply_theme_styles()

    def _build_ui(self):
        main_layout = QHBoxLayout(self)
        main_layout.setContentsMargins(16, 12, 16, 12)
        main_layout.setSpacing(16)

        # Left side: Icon
        self.icon_label = QLabel(self)
        self.icon_label.setObjectName("icon")
        self.icon_label.setFixedSize(20, 20)
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        main_layout.addWidget(self.icon_label, 0, Qt.AlignmentFlag.AlignTop)

        # Middle: Text and Progress
        mid_layout = QVBoxLayout()
        mid_layout.setSpacing(6)

        self.title_label = QLabel(t("updater.available_title", "Update available"))
        self.title_label.setObjectName("title")
        mid_layout.addWidget(self.title_label)

        self.status_label = QLabel(t("updater.waiting", "Waiting..."))
        self.status_label.setObjectName("status")
        self.status_label.setWordWrap(True)
        mid_layout.addWidget(self.status_label)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedHeight(8)
        self.progress_bar.hide()
        mid_layout.addWidget(self.progress_bar)

        main_layout.addLayout(mid_layout, 1)

        # Right side: Buttons
        btn_layout = QVBoxLayout()
        btn_layout.setSpacing(8)

        self.primary_btn = QPushButton(t("updater.download_btn", "Download Now"))
        self.primary_btn.setObjectName("primary")
        self.primary_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.primary_btn.clicked.connect(self._on_primary_clicked)
        btn_layout.addWidget(self.primary_btn)

        self.secondary_btn = QPushButton(t("updater.dismiss_btn", "Dismiss"))
        self.secondary_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.secondary_btn.clicked.connect(self._on_secondary_clicked)
        btn_layout.addWidget(self.secondary_btn)

        self.details_btn = QPushButton(t("updater.details_btn", "Details"))
        self.details_btn.setObjectName("detailsBtn")
        self.details_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.details_btn.clicked.connect(self._show_error_details)
        self.details_btn.hide()
        btn_layout.addWidget(self.details_btn)

        self.release_link_btn = QPushButton(t("updater.releases_btn", "Releases Page"))
        self.release_link_btn.setObjectName("releaseLink")
        self.release_link_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.release_link_btn.setFlat(True)
        self.release_link_btn.clicked.connect(self._open_releases)
        btn_layout.addWidget(self.release_link_btn)

        main_layout.addLayout(btn_layout, 0)

    def _open_releases(self):
        url = "https://github.com/XerumGG/GGU_VDOD/releases/latest"
        if self.release_info and self.release_info.get("html_url"):
            url = self.release_info["html_url"]
        QDesktopServices.openUrl(QUrl(url))

    def _on_install_clicked(self):
        path = str(self.installer_path or "").strip()
        if not path:
            return
        self.install_requested.emit(path)

    def _on_primary_clicked(self):
        if self._current_state == "available":
            self.download_requested.emit()
        elif self._current_state == "downloading":
            self.cancel_requested.emit()
        elif self._current_state == "ready":
            self._on_install_clicked()
        elif self._current_state == "error":
            self.download_requested.emit()
            
    def _on_secondary_clicked(self):
        if self._current_state == "downloading":
            self.cancel_requested.emit()
        else:
            self.dismiss_requested.emit()
            self.hide()
            self._current_state = "hidden"
            
    def _show_error_details(self):
        """Show sanitized updater error details with a one-click Copy button."""
        details_text = self._error_raw_details or self._error_summary or "No additional details available."
        dlg = QDialog(self)
        dlg.setWindowTitle(t("updater.details_title", "Update Error Details"))
        dlg.resize(540, 280)
        layout = QVBoxLayout(dlg)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        info_lbl = QLabel(t("updater.details_desc", "Sanitized diagnostic details for this update failure:"), dlg)
        info_lbl.setWordWrap(True)
        layout.addWidget(info_lbl)

        text_box = QPlainTextEdit(dlg)
        text_box.setObjectName("logBox")
        text_box.setReadOnly(True)
        text_box.setPlainText(details_text)
        layout.addWidget(text_box, 1)

        btn_row = QHBoxLayout()
        copy_btn = QPushButton(t("dialogs.copy_details", "Copy Details"), dlg)

        def _copy():
            clipboard = QApplication.clipboard()
            if clipboard is not None:
                win = self.window()
                if hasattr(win, "suppress_clipboard_watcher"):
                    win.suppress_clipboard_watcher()
                clipboard.setText(details_text)
            copy_btn.setText(t("dialogs.copied", "Copied!"))

        copy_btn.clicked.connect(_copy)
        btn_row.addWidget(copy_btn)
        btn_row.addStretch(1)

        close_btn = QPushButton(_escape_qt_amp(t("dialogs.close", "Close")), dlg)
        close_btn.clicked.connect(dlg.accept)
        btn_row.addWidget(close_btn)
        layout.addLayout(btn_row)
        from .theme import sync_widget_tree_palettes
        sync_widget_tree_palettes(dlg)
        dlg.exec()

    def show_available(self, release):
        self.release_info = release
        self._current_state = "available"
        self._error_summary = ""
        self._error_raw_details = ""
        tag = release.get("tag_name", "unknown")
        self.title_label.setText(t("updater.available_tag", f"Update available: {tag}", tag=tag))
        self.status_label.setText(
            t("updater.available_msg", "A newer version of AMEBA Studio is available. Download and install it now?")
        )
        self.status_label.show()
        self.progress_bar.hide()
        self.details_btn.hide()

        self.primary_btn.setText(t("updater.download_btn", "Download Now"))
        self.primary_btn.show()
        self.secondary_btn.setText(t("updater.dismiss_btn", "Dismiss"))
        self.secondary_btn.show()

        self._apply_theme_styles()
        self.show()

    def show_downloading(self):
        self._current_state = "downloading"
        self._error_summary = ""
        self._error_raw_details = ""
        tag = self.release_info.get("tag_name", "unknown") if self.release_info else ""
        self.title_label.setText(t("updater.downloading_title", f"Downloading update {tag}...", tag=tag))
        self.status_label.setText(t("updater.connecting", "Connecting..."))
        self.progress_bar.setValue(0)
        self.progress_bar.show()
        self.details_btn.hide()

        self.primary_btn.setText(t("dialogs.cancel", "Cancel"))
        self.secondary_btn.hide()

        self._apply_theme_styles()
        self.show()

    def update_progress(self, done, total, speed_bps):
        now = time.monotonic()
        if now - self._last_progress_time < 0.1 and done < total:
            return
        self._last_progress_time = now

        pct = int(done * 100 / total) if total else 0
        self.progress_bar.setValue(pct)

        done_mb = done / (1024 * 1024)
        total_mb = total / (1024 * 1024) if total else 0
        speed_mb = speed_bps / (1024 * 1024)

        eta_str = ""
        if speed_bps > 0 and total > done:
            eta_s = int((total - done) / speed_bps)
            eta_str = f" · ~{eta_s}s left"

        if total > 0:
            self.status_label.setText(f"{pct}% · {done_mb:.1f} / {total_mb:.1f} MB · {speed_mb:.1f} MB/s{eta_str}")
        else:
            self.status_label.setText(f"{done_mb:.1f} MB downloaded · {speed_mb:.1f} MB/s")

    def show_ready(self, installer_path):
        self._current_state = "ready"
        self._error_summary = ""
        self._error_raw_details = ""
        self.installer_path = installer_path
        self.title_label.setText(t("updater.ready_title", "Ready to Install"))
        self.status_label.setText(
            t("updater.ready_msg", "Download complete. The app will close while the setup runs.")
        )
        self.progress_bar.hide()
        self.details_btn.hide()

        self.primary_btn.setText(_escape_qt_amp(t("updater.install_btn", "Install & Restart")))
        self.secondary_btn.setText(_escape_qt_amp(t("updater.dismiss_btn", "Dismiss")))
        self.secondary_btn.show()
        self._apply_theme_styles()
        self.show()

    def show_error(self, error_msg, raw_details: str = ""):
        self._current_state = "error"
        self._error_summary = sanitize_log_text(str(error_msg or "Unknown update error")).strip()
        self._error_raw_details = sanitize_log_text(str(raw_details or error_msg or "")).strip()
        self.title_label.setText(t("updater.failed_title", "Update Failed"))
        self.status_label.setText(f"{t('updater.error_prefix', 'Error')}: {self._error_summary}")
        self.progress_bar.hide()

        self.primary_btn.setText(t("updater.retry_btn", "Retry"))
        self.secondary_btn.setText(t("updater.dismiss_btn", "Dismiss"))
        self.secondary_btn.show()
        self.details_btn.setText(t("updater.details_btn", "Details"))
        self.details_btn.setVisible(bool(self._error_raw_details))
        self._apply_theme_styles()
        self.show()

    def retranslate_ui(self, _lang_code=None):
        """Refresh banner labels when the active UI language changes."""
        self.release_link_btn.setText(t("updater.releases_btn", "Releases Page"))
        self.details_btn.setText(t("updater.details_btn", "Details"))
        if self._current_state == "available" and self.release_info:
            tag = self.release_info.get("tag_name", "unknown")
            self.title_label.setText(t("updater.available_tag", f"Update available: {tag}", tag=tag))
            self.status_label.setText(
                t("updater.available_msg", "A newer version of AMEBA Studio is available. Download and install it now?")
            )
            self.primary_btn.setText(t("updater.download_btn", "Download Now"))
            self.secondary_btn.setText(t("updater.dismiss_btn", "Dismiss"))
        elif self._current_state == "downloading":
            tag = self.release_info.get("tag_name", "unknown") if self.release_info else ""
            self.title_label.setText(t("updater.downloading_title", f"Downloading update {tag}...", tag=tag))
            self.primary_btn.setText(t("dialogs.cancel", "Cancel"))
        elif self._current_state == "ready":
            self.title_label.setText(t("updater.ready_title", "Ready to Install"))
            self.status_label.setText(
                t("updater.ready_msg", "Download complete. The app will close while the setup runs.")
            )
            self.primary_btn.setText(_escape_qt_amp(t("updater.install_btn", "Install & Restart")))
            self.secondary_btn.setText(_escape_qt_amp(t("updater.dismiss_btn", "Dismiss")))
        elif self._current_state == "error":
            self.title_label.setText(t("updater.failed_title", "Update Failed"))
            self.status_label.setText(f"{t('updater.error_prefix', 'Error')}: {self._error_summary}")
            self.primary_btn.setText(t("updater.retry_btn", "Retry"))
            self.secondary_btn.setText(t("updater.dismiss_btn", "Dismiss"))
