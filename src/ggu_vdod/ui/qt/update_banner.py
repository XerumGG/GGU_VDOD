import time
from PySide6.QtCore import QEvent, Qt, Signal, QUrl
from PySide6.QtWidgets import (
    QApplication, QHBoxLayout, QVBoxLayout, QLabel, QPushButton, QProgressBar, QFrame
)
from PySide6.QtGui import QColor, QDesktopServices, QPalette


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

        self.hide()
        self._build_ui()
        self._apply_theme_styles()

    def _resolve_theme_tokens(self):
        from .theme import BASE_FONT_SIZE, normalize_theme

        app = QApplication.instance()
        raw_theme = app.property("ggu_theme") if app is not None else None
        base_pt = BASE_FONT_SIZE
        if app is not None and app.font().pointSize() > 0:
            base_pt = app.font().pointSize()
        elif self.font().pointSize() > 0:
            base_pt = self.font().pointSize()
        base_pt = max(8, int(base_pt))

        if isinstance(raw_theme, dict):
            colors = normalize_theme(raw_theme)
            bg = colors["panel_background"]
            border = colors["border"]
            text = colors["text"]
            muted = colors["muted_text"]
            accent = colors["accent"]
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

        bg_qcolor = QColor(bg)
        accent_qcolor = QColor(accent)
        if _contrast_ratio(bg_qcolor, accent_qcolor) >= 4.5:
            link_color = accent
        elif _relative_luminance(bg_qcolor) > 0.35:
            link_color = "#0d47a1"
        else:
            link_color = "#7ab8ff"

        return {
            "bg": bg,
            "border": border,
            "text": text,
            "muted": muted,
            "link": link_color,
            "base_pt": base_pt,
            "title_pt": base_pt + 1,
            "status_pt": max(8, base_pt - 1),
            "icon_pt": base_pt + 6,
        }

    def _apply_theme_styles(self):
        if self._applying_theme:
            return
        self._applying_theme = True
        try:
            tokens = self._resolve_theme_tokens()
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
        finally:
            self._applying_theme = False

    def changeEvent(self, event):
        super().changeEvent(event)
        if event is not None and event.type() in (
            QEvent.Type.PaletteChange,
            QEvent.Type.ApplicationPaletteChange,
            QEvent.Type.StyleChange,
            QEvent.Type.FontChange,
        ):
            self._apply_theme_styles()

    def _build_ui(self):
        main_layout = QHBoxLayout(self)
        main_layout.setContentsMargins(16, 12, 16, 12)
        main_layout.setSpacing(16)

        # Left side: Icon
        self.icon_label = QLabel("🔄")
        self.icon_label.setObjectName("icon")
        main_layout.addWidget(self.icon_label, 0, Qt.AlignmentFlag.AlignTop)

        # Middle: Text and Progress
        mid_layout = QVBoxLayout()
        mid_layout.setSpacing(6)

        self.title_label = QLabel("Update available")
        self.title_label.setObjectName("title")
        mid_layout.addWidget(self.title_label)

        self.status_label = QLabel("Waiting...")
        self.status_label.setObjectName("status")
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

        self.primary_btn = QPushButton("Download Now")
        self.primary_btn.setObjectName("primary")
        self.primary_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.primary_btn.clicked.connect(self._on_primary_clicked)
        btn_layout.addWidget(self.primary_btn)

        self.secondary_btn = QPushButton("Dismiss")
        self.secondary_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.secondary_btn.clicked.connect(self._on_secondary_clicked)
        btn_layout.addWidget(self.secondary_btn)

        self.release_link_btn = QPushButton("Releases Page")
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
            
    def show_available(self, release):
        self.release_info = release
        self._current_state = "available"
        tag = release.get("tag_name", "unknown")
        self.title_label.setText(f"Update available: {tag}")
        self.status_label.setText("A newer version of GGU_VDOD is available. Download and install it now?")
        self.status_label.show()
        self.progress_bar.hide()
        
        self.primary_btn.setText("Download Now")
        self.primary_btn.show()
        self.secondary_btn.setText("Dismiss")
        self.secondary_btn.show()
        
        self.show()
        
    def show_downloading(self):
        self._current_state = "downloading"
        tag = self.release_info.get("tag_name", "unknown") if self.release_info else ""
        self.title_label.setText(f"Downloading update {tag}...")
        self.status_label.setText("Connecting...")
        self.progress_bar.setValue(0)
        self.progress_bar.show()
        
        self.primary_btn.setText("Cancel")
        self.secondary_btn.hide()
        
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
        self.installer_path = installer_path
        self.title_label.setText("Ready to Install")
        self.status_label.setText("Download complete. The app will close while the setup runs.")
        self.progress_bar.hide()
        
        self.primary_btn.setText("Install & Restart")
        self.secondary_btn.setText("Dismiss")
        self.secondary_btn.show()
        self.show()
        
    def show_error(self, error_msg):
        self._current_state = "error"
        self.title_label.setText("Update Failed")
        self.status_label.setText(f"Error: {error_msg}")
        self.progress_bar.hide()
        
        self.primary_btn.setText("Retry")
        self.secondary_btn.setText("Dismiss")
        self.secondary_btn.show()
        self.show()
