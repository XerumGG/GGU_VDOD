"""Offline Qt tests for SmartClipboardWatcher and ClipboardQuickQueueToast."""

from __future__ import annotations

import os
from pathlib import Path
import sys

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from PySide6.QtCore import QEvent, QObject, QPointF, Qt, Signal
from PySide6.QtGui import QEnterEvent


class _FakeClipboard(QObject):
    """Injectable clipboard stub with Signal ``dataChanged`` and optional read failure."""

    dataChanged = Signal()

    def __init__(self, initial: str = ""):
        super().__init__()
        self._text = initial
        self.raise_on_text = False

    def text(self) -> str:
        if self.raise_on_text:
            raise RuntimeError("clipboard locked")
        return self._text

    def setText(self, value: str) -> None:
        self._text = value
        self.dataChanged.emit()


@pytest.fixture
def qt_app():
    from ggu_vdod.ui.qt.application import create_qt_application
    from ggu_vdod.ui.qt.theme import THEME_PRESETS, apply_theme

    app = create_qt_application([])
    yield app
    apply_theme(app, THEME_PRESETS["Dark"])


def test_clipboard_watcher_debounce_filters_dedupe_and_self_copy(qt_app):
    from ggu_vdod.ui.qt.clipboard_watcher import SmartClipboardWatcher

    clip = _FakeClipboard()
    watcher = SmartClipboardWatcher(clipboard=clip, enabled=True, debounce_ms=350)
    try:
        assert watcher.DEBOUNCE_MS == 350
        assert watcher._debounce_timer.interval() == 350
        assert watcher._debounce_timer.isSingleShot() is True

        detected: list[tuple[str, str]] = []
        watcher.media_url_detected.connect(lambda u, p: detected.append((u, p)))

        # 1. Empty text & unsupported URLs are ignored
        clip.setText("   \n\t ")
        watcher._debounce_timer.stop()
        watcher._process_clipboard()
        assert detected == []

        clip.setText("https://example.com/about-us")
        watcher._debounce_timer.stop()
        watcher._process_clipboard()
        assert detected == []

        # 2. >2048 chars skipped
        long_url = "https://www.youtube.com/watch?v=" + ("x" * 2040)
        assert len(long_url) > 2048
        clip.setText(long_url)
        watcher._debounce_timer.stop()
        watcher._process_clipboard()
        assert detected == []

        # 3. Safe try/except around clipboard.text()
        clip.raise_on_text = True
        watcher._process_clipboard()
        assert detected == []
        clip.raise_on_text = False

        # 4. Self-copy suppression ignores dataChanged without starting debounce timer
        watcher.suppress_next_change()
        assert watcher._suppress_next_change is True
        clip.setText("https://www.youtube.com/watch?v=selfcopy123")
        assert watcher._suppress_next_change is False
        assert watcher._debounce_timer.isActive() is False
        assert detected == []

        # 5. Valid media URL starts 350ms debounce timer and cleans tracking params + mobile host
        clip.setText("  https://m.youtube.com/watch?v=dQw4w9WgXcQ&si=track123  ")
        assert watcher._debounce_timer.isActive() is True
        watcher._debounce_timer.stop()
        watcher._process_clipboard()

        expected_clean = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        assert detected == [(expected_clean, "YouTube")]
        assert watcher.toast.isVisible() is True
        assert watcher.toast.platform_badge.text() == "YouTube"
        assert watcher.toast.url == expected_clean

        # 6. _last_seen_hash deduplicates even if tracking params differ
        clip.setText("https://www.youtube.com/watch?v=dQw4w9WgXcQ&si=other999")
        watcher._debounce_timer.stop()
        watcher._process_clipboard()
        assert len(detected) == 1

        # 7. Different URL surfaces cleanly
        clip.setText("https://vimeo.com/987654?utm_source=share")
        watcher._debounce_timer.stop()
        watcher._process_clipboard()
        assert detected[-1] == ("https://vimeo.com/987654", "Vimeo")
    finally:
        watcher.stop()
        qt_app.processEvents()


def test_clipboard_quick_queue_toast_flags_buttons_hover_pause_and_fade(qt_app):
    from PySide6.QtCore import QPropertyAnimation
    from ggu_vdod.ui.qt.clipboard_watcher import ClipboardQuickQueueToast, SmartClipboardWatcher

    toast = ClipboardQuickQueueToast()
    try:
        assert toast.AUTO_HIDE_MS == 6000
        assert toast._dismiss_timer.interval() == 6000
        assert toast._dismiss_timer.isSingleShot() is True
        assert toast.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating) is True
        flags = toast.windowFlags()
        assert bool(flags & Qt.WindowType.Tool)
        assert bool(flags & Qt.WindowType.FramelessWindowHint)
        assert bool(flags & Qt.WindowType.WindowStaysOnTopHint)

        queued: list[str] = []
        downloaded: list[str] = []
        dismissed: list[bool] = []
        toast.queue_requested.connect(queued.append)
        toast.download_requested.connect(downloaded.append)
        toast.dismissed.connect(lambda: dismissed.append(True))

        sample_url = "https://www.youtube.com/watch?v=toast123"
        toast.show_url(sample_url, "YouTube")
        qt_app.processEvents()
        assert toast.isVisible() is True
        assert toast._dismiss_timer.isActive() is True

        # Hover pauses countdown & leave resumes countdown
        enter_ev = QEnterEvent(QPointF(10, 10), QPointF(10, 10), QPointF(10, 10))
        toast.enterEvent(enter_ev)
        assert toast._dismiss_timer.isActive() is False
        assert toast._remaining_ms > 0

        leave_ev = QEvent(QEvent.Type.Leave)
        toast.leaveEvent(leave_ev)
        assert toast._dismiss_timer.isActive() is True

        # Queue button emits queue_requested and hides toast
        toast.queue_btn.click()
        qt_app.processEvents()
        assert queued == [sample_url]
        assert toast.isVisible() is False

        # Download Now button emits download_requested and hides toast
        toast.show_url(sample_url, "YouTube")
        qt_app.processEvents()
        toast.download_btn.click()
        qt_app.processEvents()
        assert downloaded == [sample_url]
        assert toast.isVisible() is False

        # Dismiss (×) button emits dismissed and hides toast
        toast.show_url(sample_url, "YouTube")
        qt_app.processEvents()
        toast.dismiss_btn.click()
        qt_app.processEvents()
        assert dismissed == [True]
        assert toast.isVisible() is False

        # Auto-fade animation completes and hides toast
        toast.show_url(sample_url, "YouTube")
        qt_app.processEvents()
        toast.start_fade_out()
        assert toast._fade_anim.state() == QPropertyAnimation.State.Running
        toast._fade_anim.setCurrentTime(toast._fade_anim.duration())
        qt_app.processEvents()
        assert toast.isVisible() is False
    finally:
        toast.stop()
        toast.close()

    # auto_start=True bypasses toast and emits download_requested directly
    clip = _FakeClipboard("https://twitch.tv/videos/424242")
    auto_watcher = SmartClipboardWatcher(clipboard=clip, enabled=True, auto_start=True)
    try:
        auto_dl: list[str] = []
        auto_watcher.download_requested.connect(auto_dl.append)
        auto_watcher._process_clipboard()
        assert auto_dl == ["https://twitch.tv/videos/424242"]
        assert auto_watcher.toast.isVisible() is False
    finally:
        auto_watcher.stop()
        qt_app.processEvents()
