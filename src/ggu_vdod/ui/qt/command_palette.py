"""Frameless centered floating Command Palette (Ctrl+K) backed by core.command_search."""

from __future__ import annotations

from typing import Callable, Sequence

from PySide6.QtCore import QEvent, QSize, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QStyledItemDelegate,
    QStyle,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
)

from ...core.command_search import CommandItem, search_commands
from ...services.i18n import t
from .theme import (
    app_font_tokens,
    get_mono_font_family,
    is_applying_theme,
    normalize_theme,
    sync_widget_tree_palettes,
    theme_palette_tokens,
)


class _CommandRowDelegate(QStyledItemDelegate):
    """Render each command palette row with category pill, title, and shortcut hint."""

    ROW_HEIGHT = 38

    def __init__(self, palette_dialog: "CommandPalette"):
        super().__init__(palette_dialog)
        self._dialog = palette_dialog

    def sizeHint(self, option: QStyleOptionViewItem, index) -> QSize:
        base = super().sizeHint(option, index)
        return QSize(base.width(), self.ROW_HEIGHT)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:
        item_data = index.data(Qt.ItemDataRole.UserRole)
        if not isinstance(item_data, CommandItem):
            super().paint(painter, option, index)
            return

        tokens = self._dialog._active_tokens()
        rect = option.rect.adjusted(4, 2, -4, -2)
        is_selected = bool(option.state & QStyle.StateFlag.State_Selected)
        is_hover = bool(option.state & QStyle.StateFlag.State_MouseOver)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        if is_selected:
            painter.setBrush(QColor(tokens["accent"]))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(rect, 7, 7)
            title_color = QColor(tokens["accent_fg"])
            cat_bg = QColor(tokens["accent_hover"])
            cat_fg = QColor(tokens["accent_fg"])
            shortcut_fg = QColor(tokens["accent_fg"])
        elif is_hover:
            painter.setBrush(QColor(tokens["surface_hover"]))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(rect, 7, 7)
            title_color = QColor(tokens["text"])
            cat_bg = QColor(tokens["surface_2"])
            cat_fg = QColor(tokens["muted"])
            shortcut_fg = QColor(tokens["muted"])
        else:
            title_color = QColor(tokens["text"])
            cat_bg = QColor(tokens["surface_2"])
            cat_fg = QColor(tokens["muted"])
            shortcut_fg = QColor(tokens["muted"])

        font_tokens = app_font_tokens(QApplication.instance())
        base_font = painter.font()
        base_font.setFamily(font_tokens["family"])

        # Category badge on left
        cat_font = painter.font()
        cat_font.setFamily(font_tokens["family"])
        cat_font.setPointSize(max(8, font_tokens["pt_sm"] - 1))
        cat_font.setBold(True)
        painter.setFont(cat_font)
        cat_text = (item_data.category or "").strip()
        cat_fm = painter.fontMetrics()
        cat_w = max(58, min(92, cat_fm.horizontalAdvance(cat_text) + 14))
        cat_rect = rect.adjusted(8, 6, 0, -6)
        cat_rect.setWidth(cat_w)

        painter.setBrush(cat_bg)
        painter.setPen(QPen(QColor(tokens["border"]), 1) if not is_selected else Qt.PenStyle.NoPen)
        painter.drawRoundedRect(cat_rect, 5, 5)
        painter.setPen(cat_fg)
        painter.drawText(cat_rect, Qt.AlignmentFlag.AlignCenter, cat_text)

        # Optional shortcut hint on right
        right_edge = rect.right() - 10
        if item_data.shortcut:
            sc_font = painter.font()
            sc_font.setFamily(get_mono_font_family())
            sc_font.setPointSize(max(8, font_tokens["pt_sm"] - 1))
            sc_font.setBold(False)
            painter.setFont(sc_font)
            sc_fm = painter.fontMetrics()
            sc_w = sc_fm.horizontalAdvance(item_data.shortcut) + 12
            sc_rect = rect.adjusted(0, 6, -8, -6)
            sc_rect.setLeft(sc_rect.right() - sc_w)
            painter.setPen(shortcut_fg)
            painter.drawText(sc_rect, Qt.AlignmentFlag.AlignCenter, item_data.shortcut)
            right_edge = sc_rect.left() - 8

        # Title text in remaining space
        title_font = painter.font()
        title_font.setFamily(font_tokens["family"])
        title_font.setPointSize(font_tokens["pt"])
        title_font.setBold(is_selected)
        painter.setFont(title_font)
        painter.setPen(title_color)
        title_rect = rect.adjusted(cat_w + 18, 0, -(rect.right() - right_edge), 0)
        elided_title = painter.fontMetrics().elidedText(
            item_data.title,
            Qt.TextElideMode.ElideRight,
            max(10, title_rect.width()),
        )
        painter.drawText(
            title_rect,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            elided_title,
        )

        painter.restore()


class CommandPalette(QDialog):
    """Frameless 520px centered spotlight command launcher."""

    PALETTE_WIDTH = 520
    MAX_RESULTS = 50

    command_triggered = Signal(object)

    def __init__(
        self,
        commands: Sequence[CommandItem] = (),
        *,
        on_execute: Callable[[CommandItem], None] | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._commands: list[CommandItem] = list(commands or ())
        self._on_execute = on_execute
        self._selected_command: CommandItem | None = None
        self._applying_theme = False
        self._theme_override: dict[str, str] | None = None

        self.setObjectName("CommandPalette")
        self.setProperty("ggu_compact_dialog", True)
        self.setWindowFlags(Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedWidth(self.PALETTE_WIDTH)
        self.setWindowTitle(t("palette.dialog_title", "Command Palette"))

        self._build_ui()
        self._apply_theme_styles()
        self._refresh_results()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.frame = QFrame(self)
        self.frame.setObjectName("CommandPaletteFrame")
        frame_lay = QVBoxLayout(self.frame)
        frame_lay.setContentsMargins(12, 12, 12, 10)
        frame_lay.setSpacing(8)

        search_row = QHBoxLayout()
        search_row.setSpacing(8)
        self.search_input = QLineEdit(self.frame)
        self.search_input.setObjectName("CommandPaletteSearch")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.setPlaceholderText(
            t("palette.search_placeholder", "Type a command, preset, or theme…")
        )
        self.search_input.textChanged.connect(self._refresh_results)
        self.search_input.installEventFilter(self)
        search_row.addWidget(self.search_input, 1)

        self.shortcut_hint_lbl = QLabel("Ctrl+K", self.frame)
        self.shortcut_hint_lbl.setObjectName("muted")
        search_row.addWidget(self.shortcut_hint_lbl)
        frame_lay.addLayout(search_row)

        self.results_list = QListWidget(self.frame)
        self.results_list.setObjectName("CommandPaletteList")
        self.results_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.results_list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.results_list.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.results_list.setMouseTracking(True)
        self.results_list.setMinimumHeight(220)
        self.results_list.setMaximumHeight(340)
        self.results_list.setItemDelegate(_CommandRowDelegate(self))
        self.results_list.itemActivated.connect(self._on_item_activated)
        self.results_list.itemClicked.connect(self._on_item_activated)
        frame_lay.addWidget(self.results_list, 1)

        footer_row = QHBoxLayout()
        footer_row.setSpacing(10)
        self.footer_hint_lbl = QLabel(
            t("palette.footer_hint", "Up/Down navigate  |  Enter run  |  Esc close"),
            self.frame,
        )
        self.footer_hint_lbl.setObjectName("muted")
        footer_row.addWidget(self.footer_hint_lbl, 1)

        self.count_lbl = QLabel("", self.frame)
        self.count_lbl.setObjectName("muted")
        footer_row.addWidget(self.count_lbl)
        frame_lay.addLayout(footer_row)

        outer.addWidget(self.frame)

    def set_commands(self, commands: Sequence[CommandItem]) -> None:
        self._commands = list(commands or ())
        self._refresh_results()

    def _refresh_results(self, *_args) -> None:
        query = self.search_input.text()
        matches = search_commands(query, self._commands, limit=self.MAX_RESULTS)
        self.results_list.clear()
        for cmd in matches:
            item = QListWidgetItem(cmd.title, self.results_list)
            item.setData(Qt.ItemDataRole.UserRole, cmd)
            item.setSizeHint(QSize(0, _CommandRowDelegate.ROW_HEIGHT))
        if matches:
            self.results_list.setCurrentRow(0)
        self.count_lbl.setText(
            t("palette.result_count", "{count} command(s)", count=len(matches))
        )

    def selected_command(self) -> CommandItem | None:
        return self._selected_command

    def current_highlighted_command(self) -> CommandItem | None:
        item = self.results_list.currentItem()
        if item is None:
            return None
        data = item.data(Qt.ItemDataRole.UserRole)
        return data if isinstance(data, CommandItem) else None

    def trigger_current(self) -> bool:
        cmd = self.current_highlighted_command()
        if cmd is None:
            return False
        self._execute_command(cmd)
        return True

    def _on_item_activated(self, item: QListWidgetItem) -> None:
        if item is None:
            return
        cmd = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(cmd, CommandItem):
            self._execute_command(cmd)

    def _execute_command(self, cmd: CommandItem) -> None:
        self._selected_command = cmd
        self.accept()
        self.command_triggered.emit(cmd)
        if callable(self._on_execute):
            self._on_execute(cmd)

    def _move_selection(self, delta: int) -> None:
        count = self.results_list.count()
        if count <= 0:
            return
        cur = self.results_list.currentRow()
        if cur < 0:
            nxt = 0
        else:
            nxt = (cur + delta) % count
        self.results_list.setCurrentRow(nxt)
        item = self.results_list.item(nxt)
        if item is not None:
            self.results_list.scrollToItem(item)

    def eventFilter(self, watched, event) -> bool:
        if watched is self.search_input and event is not None and event.type() == QEvent.Type.KeyPress:
            key = event.key()
            if key == Qt.Key.Key_Down:
                self._move_selection(1)
                return True
            if key == Qt.Key.Key_Up:
                self._move_selection(-1)
                return True
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self.trigger_current()
                return True
            if key == Qt.Key.Key_Escape:
                self.reject()
                return True
        return super().eventFilter(watched, event)

    def keyPressEvent(self, event) -> None:
        if event is not None:
            key = event.key()
            if key == Qt.Key.Key_Down:
                self._move_selection(1)
                event.accept()
                return
            if key == Qt.Key.Key_Up:
                self._move_selection(-1)
                event.accept()
                return
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self.trigger_current()
                event.accept()
                return
            if key == Qt.Key.Key_Escape:
                self.reject()
                event.accept()
                return
        super().keyPressEvent(event)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.center_over_parent()
        self.search_input.setFocus(Qt.FocusReason.PopupFocusReason)
        self.search_input.selectAll()

    def center_over_parent(self) -> None:
        self.adjustSize()
        parent = self.parentWidget()
        if parent is not None and parent.isVisible():
            geo = parent.frameGeometry()
            x = geo.center().x() - self.width() // 2
            y = geo.top() + max(48, int(geo.height() * 0.16))
            self.move(x, y)
            return
        screen = QApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            x = avail.center().x() - self.width() // 2
            y = avail.top() + max(48, int(avail.height() * 0.18))
            self.move(x, y)

    def _active_tokens(self, theme=None) -> dict:
        app = QApplication.instance()
        raw_theme = (
            theme
            if isinstance(theme, dict)
            else (
                self._theme_override
                if isinstance(self._theme_override, dict)
                else (app.property("ggu_theme") if app is not None else None)
            )
        )
        return theme_palette_tokens(normalize_theme(raw_theme))

    def _apply_theme_styles(self, theme=None) -> None:
        if getattr(self, "_applying_theme", False):
            return
        self._applying_theme = True
        try:
            tokens = self._active_tokens(theme)
            font_tokens = app_font_tokens(QApplication.instance())
            self.frame.setStyleSheet(
                f"QFrame#CommandPaletteFrame {{"
                f" background: {tokens['panel_bg']};"
                f" border: 1px solid {tokens['border_strong']};"
                f" border-radius: 12px;"
                f"}}"
            )
            self.search_input.setStyleSheet(
                f"QLineEdit#CommandPaletteSearch {{"
                f" background: {tokens['surface_2']};"
                f" color: {tokens['text']};"
                f" border: 1px solid {tokens['border']};"
                f" border-radius: 8px;"
                f" padding: 8px 10px;"
                f" font-size: {font_tokens['pt_md']}pt;"
                f"}}"
                f"QLineEdit#CommandPaletteSearch:focus {{"
                f" border-color: {tokens['accent']};"
                f"}}"
            )
            self.results_list.setStyleSheet(
                f"QListWidget#CommandPaletteList {{"
                f" background: {tokens['panel_bg']};"
                f" color: {tokens['text']};"
                f" border: none;"
                f" outline: none;"
                f"}}"
            )
            sync_widget_tree_palettes(self)
        finally:
            self._applying_theme = False

    def refresh_theme(self, theme=None) -> None:
        self._theme_override = normalize_theme(theme) if isinstance(theme, dict) else None
        self._apply_theme_styles(self._theme_override)
        self.results_list.viewport().update()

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
