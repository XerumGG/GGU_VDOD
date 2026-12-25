"""Shared reusable Queue & Log bottom dock panel for Downloader, Images, and Converter."""

from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QEvent, QSignalBlocker, QSize, Qt, Signal
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid as _is_qt_valid

from ...core.log_buffer import LogBuffer, matches_filter_mode
from ...services.i18n import t
from .icons import themed_icon
from .theme import (
    app_font_tokens,
    is_applying_theme,
    normalize_theme,
    sync_widget_tree_palettes,
    theme_palette_tokens,
)


class _BufferedLogTextEdit(QPlainTextEdit):
    """Compact read-only log stream backed by :class:`QueueAndLogPanel`."""

    def __init__(self, panel: QueueAndLogPanel, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._panel = panel
        self.setReadOnly(True)
        self.setMaximumBlockCount(2000)

    def sizeHint(self) -> QSize:
        hint = super().sizeHint()
        return QSize(hint.width(), 56)

    def minimumSizeHint(self) -> QSize:
        hint = super().minimumSizeHint()
        return QSize(hint.width(), 40)

    def appendPlainText(self, text: str) -> None:  # noqa: N802
        self._panel.append_log(text)

    def setPlainText(self, text: str) -> None:  # noqa: N802
        self._panel.set_log_text(text)

    def clear(self) -> None:
        self._panel.clear_log()

    def append_raw_line(self, text: str) -> None:
        super().appendPlainText(text)

    def set_raw_text(self, text: str) -> None:
        super().setPlainText(text)

    def clear_raw(self) -> None:
        super().clear()


class QueueAndLogPanel(QWidget):
    """Unified Queue & Log dock with a single 38px header row and contextual right toolbars.

    Left side of the header holds exclusive ``Queue (N)`` and ``Log (N)`` segmented
    toggle buttons. Right side holds a ``QStackedWidget`` that swaps between the
    caller's custom Queue toolbar (Page 0) and the standard Log toolbar (Page 1:
    ``All | Simple | Details | Errors`` + ``Copy Log`` + ``Clear Log``).
    """

    tab_changed = Signal(int)
    log_filter_changed = Signal(str)
    copy_log_requested = Signal(str)
    log_cleared = Signal()
    queue_count_changed = Signal(int)
    log_count_changed = Signal(int)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        queue_widget: QWidget | None = None,
        queue_label: str | None = None,
        log_label: str | None = None,
        log_object_name: str = "LogStream",
        maxlen: int = 2000,
        on_copy_log: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._queue_label_override = queue_label
        self._log_label_override = log_label
        self._on_copy_log_cb = on_copy_log
        self._queue_count = 0
        self._log_count = 0
        self._active_log_filter = "all"
        self._applying_theme = False
        self._last_theme_render_key: tuple | None = None

        self.log_buffer = LogBuffer(maxlen=maxlen)

        self.setObjectName("QueueAndLogPanel")
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)

        # Single-row 38px header: [Queue(N) | Log(N)]  <stretch>  [Queue/Log Toolbar Stack]
        self.header_widget = QWidget(self)
        self.header_widget.setObjectName("QueueLogHeader")
        self.header_widget.setFixedHeight(38)
        hdr = QHBoxLayout(self.header_widget)
        hdr.setContentsMargins(0, 0, 0, 0)
        hdr.setSpacing(3)
        hdr.setAlignment(Qt.AlignmentFlag.AlignVCenter)

        self.tab_bar_frame = QFrame(self.header_widget)
        self.tab_bar_frame.setObjectName("DockTabBar")
        self.tab_bar_frame.setFixedHeight(32)
        tab_row = QHBoxLayout(self.tab_bar_frame)
        tab_row.setContentsMargins(2, 2, 2, 2)
        tab_row.setSpacing(1)

        self.tab_group = QButtonGroup(self)
        self.tab_group.setExclusive(True)

        pill_compact_qss = "QPushButton#pillTab { padding: 3px 8px; min-height: 18px; }"

        self.queue_tab_btn = QPushButton(self.tab_bar_frame)
        self.queue_tab_btn.setObjectName("pillTab")
        self.queue_tab_btn.setCheckable(True)
        self.queue_tab_btn.setStyleSheet(pill_compact_qss)
        self.queue_tab_btn.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Expanding)
        self.queue_tab_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.queue_tab_btn.clicked.connect(lambda: self.set_current_tab(0))

        self.log_tab_btn = QPushButton(self.tab_bar_frame)
        self.log_tab_btn.setObjectName("pillTab")
        self.log_tab_btn.setCheckable(True)
        self.log_tab_btn.setStyleSheet(pill_compact_qss)
        self.log_tab_btn.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Expanding)
        self.log_tab_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.log_tab_btn.clicked.connect(lambda: self.set_current_tab(1))

        self.tab_group.addButton(self.queue_tab_btn, 0)
        self.tab_group.addButton(self.log_tab_btn, 1)
        tab_row.addWidget(self.queue_tab_btn)
        tab_row.addWidget(self.log_tab_btn)

        hdr.addWidget(self.tab_bar_frame, 0, Qt.AlignmentFlag.AlignVCenter)
        hdr.addStretch(1)

        self.toolbar_stack = QStackedWidget(self.header_widget)
        self.toolbar_stack.setFixedHeight(32)
        self.toolbar_stack.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)

        # Page 0: Queue Toolbar (caller populates via add_queue_toolbar_widget / queue_toolbar_layout)
        self.queue_toolbar_page = QWidget(self.toolbar_stack)
        self.queue_toolbar_layout = QHBoxLayout(self.queue_toolbar_page)
        self.queue_toolbar_layout.setContentsMargins(0, 0, 0, 0)
        self.queue_toolbar_layout.setSpacing(4)
        self.queue_toolbar_layout.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        self.queue_toolbar_layout.addStretch(1)

        # Page 1: Log Toolbar (identical across Downloader, Images, Converter)
        self.log_toolbar_page = QWidget(self.toolbar_stack)
        self.log_toolbar_layout = QHBoxLayout(self.log_toolbar_page)
        self.log_toolbar_layout.setContentsMargins(0, 0, 0, 0)
        self.log_toolbar_layout.setSpacing(3)
        self.log_toolbar_layout.setAlignment(Qt.AlignmentFlag.AlignVCenter)

        self.log_filter_frame = QFrame(self.log_toolbar_page)
        self.log_filter_frame.setObjectName("DockTabBar")
        self.log_filter_frame.setFixedHeight(32)
        lf_row = QHBoxLayout(self.log_filter_frame)
        lf_row.setContentsMargins(2, 2, 2, 2)
        lf_row.setSpacing(1)

        self.log_filter_group = QButtonGroup(self)
        self.log_filter_group.setExclusive(True)
        self.log_filter_all_btn = QPushButton(self.log_filter_frame)
        self.log_filter_simple_btn = QPushButton(self.log_filter_frame)
        self.log_filter_details_btn = QPushButton(self.log_filter_frame)
        self.log_filter_errors_btn = QPushButton(self.log_filter_frame)
        self._log_filter_buttons: tuple[tuple[str, QPushButton], ...] = (
            ("all", self.log_filter_all_btn),
            ("simple", self.log_filter_simple_btn),
            ("details", self.log_filter_details_btn),
            ("errors", self.log_filter_errors_btn),
        )
        filter_compact_qss = "QPushButton#pillTab { padding: 2px 6px; min-height: 18px; }"
        for mode_key, btn in self._log_filter_buttons:
            btn.setObjectName("pillTab")
            btn.setCheckable(True)
            btn.setStyleSheet(filter_compact_qss)
            btn.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Expanding)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _checked=False, m=mode_key: self.set_log_filter(m))
            self.log_filter_group.addButton(btn)
            lf_row.addWidget(btn)

        self.log_toolbar_layout.addWidget(self.log_filter_frame, 0, Qt.AlignmentFlag.AlignVCenter)

        compact_action_qss = "QPushButton { min-height: 20px; max-height: 20px; padding: 3px 7px; }"
        self.copy_log_btn = QPushButton(self.log_toolbar_page)
        self.copy_log_btn.setFixedHeight(30)
        self.copy_log_btn.setStyleSheet(compact_action_qss)
        self.copy_log_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.copy_log_btn.clicked.connect(self._on_copy_log_clicked)
        self.log_toolbar_layout.addWidget(self.copy_log_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.clear_log_btn = QPushButton(self.log_toolbar_page)
        self.clear_log_btn.setFixedHeight(30)
        self.clear_log_btn.setStyleSheet(compact_action_qss)
        self.clear_log_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clear_log_btn.clicked.connect(self.clear_log)
        self.log_toolbar_layout.addWidget(self.clear_log_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.toolbar_stack.addWidget(self.queue_toolbar_page)
        self.toolbar_stack.addWidget(self.log_toolbar_page)
        hdr.addWidget(self.toolbar_stack, 0, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight)
        root.addWidget(self.header_widget)

        # 1px divider below single header row
        self.divider = QFrame(self)
        self.divider.setObjectName("QueueLogDivider")
        self.divider.setFrameShape(QFrame.Shape.HLine)
        self.divider.setFixedHeight(1)
        root.addWidget(self.divider)

        # Content stack: Page 0 = Queue widget, Page 1 = Log stream
        self.content_stack = QStackedWidget(self)
        self._queue_widget: QWidget = queue_widget if queue_widget is not None else QWidget(self.content_stack)
        if self._queue_widget.parent() is not self.content_stack:
            self._queue_widget.setParent(self.content_stack)

        self.log_box = _BufferedLogTextEdit(self, self.content_stack)
        self.log_box.setObjectName(str(log_object_name or "LogStream"))

        self.content_stack.addWidget(self._queue_widget)
        self.content_stack.addWidget(self.log_box)
        root.addWidget(self.content_stack, 1)

        self.retranslate_ui()
        self.set_log_filter("all")
        self.set_current_tab(0)
        self.refresh_theme()

    # --- Queue widget & Queue toolbar API ---

    def set_queue_widget(self, widget: QWidget) -> None:
        """Replace Page 0 of ``content_stack`` with *widget*."""
        if widget is None or widget is self._queue_widget:
            return
        old = self._queue_widget
        current_idx = self.content_stack.currentIndex()
        self.content_stack.removeWidget(old)
        if old is not None and _is_qt_valid(old):
            old.deleteLater()
        self._queue_widget = widget
        widget.setParent(self.content_stack)
        self.content_stack.insertWidget(0, widget)
        self.content_stack.setCurrentIndex(current_idx)

    def queue_widget(self) -> QWidget:
        return self._queue_widget

    def add_queue_toolbar_widget(self, widget: QWidget, stretch: int = 0) -> None:
        """Add a tab-specific control into the Queue toolbar (Page 0)."""
        if widget is None:
            return
        widget.setParent(self.queue_toolbar_page)
        self.queue_toolbar_layout.addWidget(widget, stretch, Qt.AlignmentFlag.AlignVCenter)

    def clear_queue_toolbar(self) -> None:
        """Remove all widgets from the Queue toolbar layout."""
        while self.queue_toolbar_layout.count():
            item = self.queue_toolbar_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
        self.queue_toolbar_layout.addStretch(1)

    # --- Tab switching & count updates ---

    def current_tab(self) -> int:
        return 1 if self.content_stack.currentIndex() == 1 else 0

    def set_current_tab(self, index: int) -> None:
        idx = 1 if int(index) == 1 else 0
        self.content_stack.setCurrentIndex(idx)
        self.toolbar_stack.setCurrentIndex(idx)
        for tab_idx, btn in enumerate((self.queue_tab_btn, self.log_tab_btn)):
            active = tab_idx == idx
            with QSignalBlocker(btn):
                btn.setChecked(active)
            btn.setProperty("active", "true" if active else "false")
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        self.tab_changed.emit(idx)

    def set_tab_labels(
        self,
        queue_label: str | None = None,
        log_label: str | None = None,
    ) -> None:
        """Override the base Queue/Log tab label text (counts remain appended)."""
        self._queue_label_override = queue_label
        self._log_label_override = log_label
        self._update_tab_texts()

    def set_queue_count(self, count: int) -> None:
        val = max(0, int(count))
        self._queue_count = val
        self._update_tab_texts()
        self.queue_count_changed.emit(val)

    def set_log_count(self, count: int) -> None:
        val = max(0, int(count))
        self._log_count = val
        self._update_tab_texts()
        self.log_count_changed.emit(val)

    def queue_count(self) -> int:
        return self._queue_count

    def log_count(self) -> int:
        return self._log_count

    def _resolved_queue_label(self) -> str:
        if self._queue_label_override is not None:
            return self._queue_label_override
        return t("home.queue_title", "Queue")

    def _resolved_log_label(self) -> str:
        if self._log_label_override is not None:
            return self._log_label_override
        return t("home.log_title", "Log")

    def _update_tab_texts(self) -> None:
        self.queue_tab_btn.setText(f"{self._resolved_queue_label()} ({self._queue_count})")
        self.log_tab_btn.setText(f"{self._resolved_log_label()} ({self._log_count})")

    # --- Buffered logging & filtering ---

    def active_log_filter(self) -> str:
        return self._active_log_filter

    def set_log_filter(self, mode: str) -> None:
        normalized = str(mode or "all").strip().lower()
        if normalized not in ("all", "simple", "details", "errors"):
            normalized = "all"
        self._active_log_filter = normalized
        for key, btn in self._log_filter_buttons:
            active = key == normalized
            with QSignalBlocker(btn):
                btn.setChecked(active)
            btn.setProperty("active", "true" if active else "false")
            btn.style().unpolish(btn)
            btn.style().polish(btn)

        vbar = self.log_box.verticalScrollBar()
        at_bottom = vbar.value() >= vbar.maximum() - 4
        prev_val = vbar.value()
        rendered = self.log_buffer.render(normalized)
        self.log_box.set_raw_text(rendered)
        if at_bottom:
            vbar.setValue(vbar.maximum())
        else:
            vbar.setValue(min(prev_val, vbar.maximum()))

        self.set_log_count(len(self.log_buffer))
        self.log_filter_changed.emit(normalized)

    def append_log(self, text: str, *, level: str | None = None) -> list:
        """Classify, buffer, filter-append, and update the ``Log (N)`` count."""
        vbar = self.log_box.verticalScrollBar()
        at_bottom = vbar.value() >= vbar.maximum() - 4
        entries = self.log_buffer.append(str(text or ""), level=level)
        visible_lines = [
            entry.text
            for entry in entries
            if matches_filter_mode(entry, self._active_log_filter)
        ]
        if visible_lines:
            self.log_box.append_raw_line("\n".join(visible_lines))
            if at_bottom:
                vbar.setValue(vbar.maximum())
        self.set_log_count(len(self.log_buffer))
        return entries

    def set_log_text(self, text: str) -> None:
        """Replace buffered log contents with *text* and re-render using the active filter."""
        self.log_buffer.clear()
        raw = str(text or "")
        if raw.strip():
            self.log_buffer.append(raw)
        rendered = self.log_buffer.render(self._active_log_filter)
        self.log_box.set_raw_text(rendered)
        self.set_log_count(len(self.log_buffer))

    def clear_log(self) -> None:
        """Clear both the ring buffer and visible text, resetting ``Log (0)`` cleanly."""
        self.log_buffer.clear()
        self.log_box.clear_raw()
        self.set_log_count(0)
        self.log_cleared.emit()

    def _on_copy_log_clicked(self) -> None:
        text = self.log_box.toPlainText()
        if text:
            if callable(self._on_copy_log_cb):
                self._on_copy_log_cb(text)
            else:
                win = self.window()
                if win is not None and hasattr(win, "suppress_clipboard_watcher"):
                    try:
                        win.suppress_clipboard_watcher()
                    except Exception:
                        pass
                clipboard = QApplication.clipboard()
                if clipboard is not None:
                    clipboard.setText(text)
        self.copy_log_requested.emit(text)

    # --- Theme & Localization ---

    def retranslate_ui(self) -> None:
        self._update_tab_texts()
        self.log_filter_all_btn.setText(t("home.log_filter_all", "All"))
        self.log_filter_simple_btn.setText(t("home.log_filter_simple", "Simple"))
        self.log_filter_details_btn.setText(t("home.log_filter_details", "Details"))
        self.log_filter_errors_btn.setText(t("home.log_filter_errors", "Errors"))
        self.copy_log_btn.setText(t("home.copy_log", "Copy Log"))
        self.copy_log_btn.setToolTip(t("home.copy_log_tooltip", "Copy all visible log lines to the clipboard."))
        self.clear_log_btn.setText(t("home.clear_log", "Clear Log"))

    def refresh_theme(self, theme: dict[str, str] | None = None) -> None:
        if self._applying_theme or not _is_qt_valid(self):
            return
        self._applying_theme = True
        try:
            app = QApplication.instance()
            raw = theme if isinstance(theme, dict) else (app.property("ggu_theme") if app is not None else None)
            resolved = normalize_theme(raw)
            tokens = theme_palette_tokens(resolved)
            ft = app_font_tokens()
            pt_sm = ft["pt_sm"]
            render_key = (
                tokens["bg"],
                tokens["panel_bg"],
                tokens["surface_2"],
                tokens["border"],
                tokens["text"],
                tokens["muted"],
                tokens["accent"],
                tokens["accent_fg"],
                pt_sm,
            )
            if self._last_theme_render_key == render_key:
                return
            self._last_theme_render_key = render_key

            pill_pt = max(8, pt_sm - 1)
            pill_tab_qss = f"QPushButton#pillTab {{ padding: 2px 4px; min-height: 18px; font-size: {pill_pt}pt; }}"
            self.queue_tab_btn.setStyleSheet(pill_tab_qss)
            self.log_tab_btn.setStyleSheet(pill_tab_qss)

            filter_qss = f"QPushButton#pillTab {{ padding: 2px 4px; min-height: 18px; font-size: {pt_sm}pt; }}"
            for _mode_key, btn in self._log_filter_buttons:
                btn.setStyleSheet(filter_qss)

            action_qss = (
                f"QPushButton {{ min-height: 20px; max-height: 20px; padding: 2px 5px; font-size: {pt_sm}pt; }}"
            )
            self.copy_log_btn.setStyleSheet(action_qss)
            self.clear_log_btn.setStyleSheet(action_qss)

            self.divider.setStyleSheet(f"background-color: {tokens['border']}; border: none;")
            self.copy_log_btn.setIcon(themed_icon("copy", theme=resolved, color=tokens["text"], size=11))
            self.copy_log_btn.setIconSize(QSize(11, 11))
            self.clear_log_btn.setIcon(themed_icon("trash", theme=resolved, color=tokens["muted"], size=11))
            self.clear_log_btn.setIconSize(QSize(11, 11))
            sync_widget_tree_palettes(self, resolved)
        finally:
            self._applying_theme = False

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


__all__ = ["QueueAndLogPanel"]
