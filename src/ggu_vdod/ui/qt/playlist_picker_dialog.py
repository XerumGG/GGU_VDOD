"""Interactive playlist picker modal with range selection, search, and Shorts filtering."""

from __future__ import annotations

from typing import Any, Callable, Sequence

from PySide6.QtCore import QEvent, Qt, QThread, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ...core.playlist_filter import (
    ShortsFilterMode,
    fetch_flat_playlist_entries,
    filter_playlist_entries,
    is_short_entry,
    normalize_shorts_filter,
    parse_selection_range,
)
from ...preview.metadata import format_duration
from ...services.i18n import t
from .theme import (
    app_font_tokens,
    get_mono_font_family,
    is_applying_theme,
    normalize_theme,
    sync_widget_tree_palettes,
    theme_palette_tokens,
)
from .widgets import detach_running_worker


def _resolve_entry_url(entry: dict[str, Any]) -> str:
    """Extract a usable URL from a flat playlist entry dictionary."""
    for key in ("webpage_url", "url", "original_url"):
        raw = entry.get(key)
        if isinstance(raw, str):
            text = raw.strip()
            if text:
                return text
    raw_id = entry.get("id")
    if isinstance(raw_id, str) and raw_id.strip():
        ie_key = str(entry.get("ie_key") or "").lower()
        if "youtube" in ie_key:
            return f"https://www.youtube.com/watch?v={raw_id.strip()}"
    return ""


class FlatPlaylistFetchWorker(QThread):
    """Fetch flat playlist entries off the Qt UI thread."""

    fetched = Signal(str, list)
    failed = Signal(str)

    def __init__(
        self,
        url: str,
        *,
        settings: dict[str, Any] | None = None,
        playlist_end: int = 500,
        fetcher: Callable[..., tuple[str, list[dict[str, Any]]]] | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.url = str(url or "").strip()
        self.settings = dict(settings or {})
        self.playlist_end = max(1, int(playlist_end or 500))
        self._fetcher = fetcher or fetch_flat_playlist_entries
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def is_cancelled(self) -> bool:
        return self._cancelled

    def run(self) -> None:
        from ...auth.sanitizer import sanitize_log_text

        try:
            title, entries = self._fetcher(
                self.url,
                settings=self.settings,
                playlist_end=self.playlist_end,
                cancel_check=self.is_cancelled,
            )
            if self._cancelled:
                return
            normalized_entries = [dict(item) for item in (entries or []) if isinstance(item, dict)]
            self.fetched.emit(str(title or "").strip(), normalized_entries)
        except Exception as exc:
            if self._cancelled:
                return
            self.failed.emit(sanitize_log_text(str(exc) or type(exc).__name__))


class PlaylistPickerDialog(QDialog):
    """Theme-aware interactive playlist picker with range, search, and Shorts filter."""

    DEFAULT_WIDTH = 740
    DEFAULT_HEIGHT = 520

    def __init__(
        self,
        url: str = "",
        *,
        settings: dict[str, Any] | None = None,
        entries: Sequence[dict[str, Any]] | None = None,
        playlist_title: str = "",
        fetcher: Callable[..., tuple[str, list[dict[str, Any]]]] | None = None,
        playlist_end: int = 500,
        shorts_mode: ShortsFilterMode | str = "all",
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._url = str(url or "").strip()
        self._settings = dict(settings or {})
        self._fetcher = fetcher
        self._playlist_end = max(1, int(playlist_end or 500))
        self._playlist_title = str(playlist_title or "").strip()
        self._all_entries: list[dict[str, Any]] = []
        self._visible_rows: list[tuple[int, dict[str, Any]]] = []
        self._checked_indices: set[int] = set()
        self._row_checkboxes: dict[int, QCheckBox] = {}
        self._worker: FlatPlaylistFetchWorker | None = None
        self._updating_checks = False
        self._applying_theme = False

        self.setObjectName("PlaylistPickerDialog")
        self.setWindowTitle(t("picker.dialog_title", "Pick Playlist Items"))
        self.resize(self.DEFAULT_WIDTH, self.DEFAULT_HEIGHT)
        self.setMinimumSize(640, 420)

        self._build_ui()
        initial_mode = normalize_shorts_filter(shorts_mode)
        mode_idx = self.shorts_filter_combo.findData(initial_mode)
        if mode_idx >= 0:
            self.shorts_filter_combo.setCurrentIndex(mode_idx)

        self._apply_theme_styles()
        self.retranslate_ui()

        if entries is not None:
            self.set_entries(entries, playlist_title=self._playlist_title)
        elif self._url:
            self._start_fetch()
        else:
            self._set_loading_state(False)
            self._update_footer_count()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)

        # Header
        header_row = QHBoxLayout()
        header_row.setSpacing(10)
        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        self.title_lbl = QLabel(self)
        self.title_lbl.setObjectName("sectionTitle")
        self.subtitle_lbl = QLabel(self)
        self.subtitle_lbl.setObjectName("muted")
        self.subtitle_lbl.setWordWrap(True)
        title_col.addWidget(self.title_lbl)
        title_col.addWidget(self.subtitle_lbl)
        header_row.addLayout(title_col, 1)
        root.addLayout(header_row)

        # Loading / fetch status bar (spinner + Cancel button)
        self.loading_frame = QFrame(self)
        self.loading_frame.setObjectName("panel")
        load_row = QHBoxLayout(self.loading_frame)
        load_row.setContentsMargins(12, 8, 12, 8)
        load_row.setSpacing(10)

        self.loading_spinner = QProgressBar(self.loading_frame)
        self.loading_spinner.setRange(0, 0)
        self.loading_spinner.setFixedWidth(120)
        self.loading_spinner.setTextVisible(False)
        load_row.addWidget(self.loading_spinner)

        self.loading_status_lbl = QLabel(self.loading_frame)
        self.loading_status_lbl.setObjectName("muted")
        self.loading_status_lbl.setWordWrap(True)
        load_row.addWidget(self.loading_status_lbl, 1)

        self.cancel_fetch_btn = QPushButton(self.loading_frame)
        self.cancel_fetch_btn.clicked.connect(self._cancel_fetch)
        load_row.addWidget(self.cancel_fetch_btn)
        self.loading_frame.setVisible(False)
        root.addWidget(self.loading_frame)

        # Top filter & selection bar
        filter_row = QHBoxLayout()
        filter_row.setSpacing(8)

        self.search_input = QLineEdit(self)
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self._refresh_visible_rows)
        filter_row.addWidget(self.search_input, 2)

        self.range_input = QLineEdit(self)
        self.range_input.setMaximumWidth(120)
        self.range_input.returnPressed.connect(self._apply_range_selection)
        filter_row.addWidget(self.range_input)

        self.apply_range_btn = QPushButton(self)
        self.apply_range_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.apply_range_btn.clicked.connect(self._apply_range_selection)
        filter_row.addWidget(self.apply_range_btn)

        self.shorts_lbl = QLabel(self)
        self.shorts_lbl.setObjectName("muted")
        filter_row.addWidget(self.shorts_lbl)

        self.shorts_filter_combo = QComboBox(self)
        self.shorts_filter_combo.addItem("Show All", "all")
        self.shorts_filter_combo.addItem("Exclude Shorts", "exclude_shorts")
        self.shorts_filter_combo.addItem("Shorts Only", "only_shorts")
        self.shorts_filter_combo.currentIndexChanged.connect(self._refresh_visible_rows)
        filter_row.addWidget(self.shorts_filter_combo)

        self.select_all_btn = QPushButton(self)
        self.select_all_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.select_all_btn.clicked.connect(self._select_all_visible)
        filter_row.addWidget(self.select_all_btn)

        self.select_none_btn = QPushButton(self)
        self.select_none_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.select_none_btn.clicked.connect(self._select_none)
        filter_row.addWidget(self.select_none_btn)

        self.invert_btn = QPushButton(self)
        self.invert_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.invert_btn.clicked.connect(self._invert_visible_selection)
        filter_row.addWidget(self.invert_btn)

        root.addLayout(filter_row)

        # Entry table (zero horizontal scrollbars)
        self.table = QTableWidget(0, 6, self)
        self.table.setObjectName("PlaylistPickerTable")
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(False)
        self.table.setShowGrid(False)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(34)
        self.table.cellClicked.connect(self._on_cell_clicked)

        header = self.table.horizontalHeader()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(0, 36)
        self.table.setColumnWidth(1, 44)
        self.table.setColumnWidth(3, 74)
        self.table.setColumnWidth(4, 140)
        self.table.setColumnWidth(5, 68)
        root.addWidget(self.table, 1)

        # Footer
        footer_row = QHBoxLayout()
        footer_row.setSpacing(10)
        self.selection_count_lbl = QLabel(self)
        self.selection_count_lbl.setObjectName("muted")
        footer_row.addWidget(self.selection_count_lbl, 1)

        self.cancel_btn = QPushButton(self)
        self.cancel_btn.clicked.connect(self.reject)
        footer_row.addWidget(self.cancel_btn)

        self.add_selected_btn = QPushButton(self)
        self.add_selected_btn.setObjectName("primary")
        self.add_selected_btn.clicked.connect(self.accept)
        footer_row.addWidget(self.add_selected_btn)
        root.addLayout(footer_row)

    def _start_fetch(self) -> None:
        self._cancel_fetch()
        self._set_loading_state(True, t("picker.loading_status", "Fetching playlist items (up to 500)…"))
        worker = FlatPlaylistFetchWorker(
            self._url,
            settings=self._settings,
            playlist_end=self._playlist_end,
            fetcher=self._fetcher,
            parent=self,
        )
        worker.fetched.connect(self._on_fetch_finished)
        worker.failed.connect(self._on_fetch_failed)
        worker.finished.connect(self._on_worker_thread_finished)
        self._worker = worker
        worker.start()

    def _cancel_fetch(self) -> None:
        worker = getattr(self, "_worker", None)
        if worker is not None:
            worker.cancel()
            if worker.isRunning():
                detach_running_worker(worker, grace_ms=300)
            self._worker = None
        if self.loading_frame.isVisible():
            self._set_loading_state(False)
            self.subtitle_lbl.setText(t("picker.fetch_cancelled", "Playlist fetch cancelled."))

    def _on_worker_thread_finished(self) -> None:
        worker = self.sender()
        if worker is self._worker:
            self._worker = None
        if worker is not None:
            worker.deleteLater()

    def _on_fetch_finished(self, playlist_title: str, entries: list) -> None:
        self._set_loading_state(False)
        self.set_entries(entries, playlist_title=playlist_title)

    def _on_fetch_failed(self, error_text: str) -> None:
        self._set_loading_state(False)
        self.subtitle_lbl.setText(
            t("picker.fetch_failed", "Could not load playlist items: {error}", error=error_text)
        )

    def _set_loading_state(self, loading: bool, status_text: str = "") -> None:
        self.loading_frame.setVisible(bool(loading))
        self.loading_spinner.setVisible(bool(loading))
        if status_text:
            self.loading_status_lbl.setText(status_text)
        for widget in (
            self.search_input,
            self.range_input,
            self.apply_range_btn,
            self.shorts_filter_combo,
            self.select_all_btn,
            self.select_none_btn,
            self.invert_btn,
        ):
            widget.setEnabled(not loading)

    def set_entries(
        self,
        entries: Sequence[dict[str, Any]],
        *,
        playlist_title: str = "",
    ) -> None:
        """Populate the dialog with playlist entries and refresh the table."""
        self._all_entries = [dict(item) for item in (entries or []) if isinstance(item, dict)]
        self._checked_indices.clear()
        if playlist_title:
            self._playlist_title = str(playlist_title).strip()
        if self._playlist_title:
            self.subtitle_lbl.setText(
                t(
                    "picker.subtitle_playlist",
                    "{title} ({count} items)",
                    title=self._playlist_title,
                    count=len(self._all_entries),
                )
            )
        else:
            self.subtitle_lbl.setText(
                t("picker.subtitle_count", "{count} playlist item(s) loaded", count=len(self._all_entries))
            )
        self._refresh_visible_rows()
        self._update_footer_count()

    def _current_shorts_mode(self) -> ShortsFilterMode:
        return normalize_shorts_filter(self.shorts_filter_combo.currentData())

    def _refresh_visible_rows(self, *_args) -> None:
        query = self.search_input.text().strip()
        shorts_mode = self._current_shorts_mode()
        indexed_entries = [
            {"__picker_index__": idx + 1, **entry}
            for idx, entry in enumerate(self._all_entries)
        ]
        filtered = filter_playlist_entries(
            indexed_entries,
            query=query,
            shorts_mode=shorts_mode,
        )
        self._visible_rows = [
            (int(item["__picker_index__"]), self._all_entries[int(item["__picker_index__"]) - 1])
            for item in filtered
        ]
        self._populate_table()

    def _populate_table(self) -> None:
        tokens = theme_palette_tokens(self._active_theme())
        mono_font = QFont(get_mono_font_family(), app_font_tokens(QApplication.instance())["pt_sm"])

        self._row_checkboxes.clear()
        self.table.setRowCount(len(self._visible_rows))

        for row, (orig_idx, entry) in enumerate(self._visible_rows):
            # Col 0: Checkbox centered in cell
            cb_container = QWidget(self.table)
            cb_container.setStyleSheet("background: transparent;")
            cb_lay = QHBoxLayout(cb_container)
            cb_lay.setContentsMargins(0, 0, 0, 0)
            cb_lay.setAlignment(Qt.AlignmentFlag.AlignCenter)
            cb = QCheckBox(cb_container)
            cb.setChecked(orig_idx in self._checked_indices)
            cb.toggled.connect(
                lambda checked, idx=orig_idx: self._on_row_checkbox_toggled(idx, checked)
            )
            cb_lay.addWidget(cb)
            self.table.setCellWidget(row, 0, cb_container)
            self._row_checkboxes[orig_idx] = cb

            # Col 1: 1-based playlist index
            idx_item = QTableWidgetItem(str(orig_idx))
            idx_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            idx_item.setFont(mono_font)
            idx_item.setData(Qt.ItemDataRole.UserRole, orig_idx)
            self.table.setItem(row, 1, idx_item)

            # Col 2: Title
            title = str(entry.get("title") or _resolve_entry_url(entry) or f"Item {orig_idx}").strip()
            title_item = QTableWidgetItem(title)
            title_item.setToolTip(title)
            self.table.setItem(row, 2, title_item)

            # Col 3: Duration (monospace)
            dur_text = format_duration(entry.get("duration")) or "—"
            dur_item = QTableWidgetItem(dur_text)
            dur_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            dur_item.setFont(mono_font)
            self.table.setItem(row, 3, dur_item)

            # Col 4: Uploader
            uploader = str(entry.get("uploader") or entry.get("channel") or "—").strip()
            uploader_item = QTableWidgetItem(uploader)
            uploader_item.setToolTip(uploader)
            self.table.setItem(row, 4, uploader_item)

            # Col 5: Short pill badge if applicable
            if is_short_entry(entry):
                badge_wrap = QWidget(self.table)
                badge_wrap.setStyleSheet("background: transparent;")
                badge_lay = QHBoxLayout(badge_wrap)
                badge_lay.setContentsMargins(4, 2, 4, 2)
                badge_lay.setAlignment(Qt.AlignmentFlag.AlignCenter)
                badge = QLabel(t("picker.short_badge", "Short"), badge_wrap)
                badge.setObjectName("ShortPillBadge")
                badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
                badge.setStyleSheet(
                    f"QLabel#ShortPillBadge {{"
                    f" background: {tokens['warn_soft']};"
                    f" color: {tokens['warn']};"
                    f" border: 1px solid {tokens['warn']};"
                    f" border-radius: 9px;"
                    f" padding: 1px 7px;"
                    f" font-size: {max(8, app_font_tokens(QApplication.instance())['pt_sm'] - 1)}pt;"
                    f" font-weight: 700;"
                    f"}}"
                )
                badge_lay.addWidget(badge)
                self.table.setCellWidget(row, 5, badge_wrap)
            else:
                self.table.setItem(row, 5, QTableWidgetItem(""))

    def _on_cell_clicked(self, row: int, col: int) -> None:
        if col == 0 or not (0 <= row < len(self._visible_rows)):
            return
        orig_idx, _entry = self._visible_rows[row]
        cb = self._row_checkboxes.get(orig_idx)
        if cb is not None:
            cb.setChecked(not cb.isChecked())

    def _on_row_checkbox_toggled(self, orig_idx: int, checked: bool) -> None:
        if checked:
            self._checked_indices.add(orig_idx)
        else:
            self._checked_indices.discard(orig_idx)
        if not self._updating_checks:
            self._update_footer_count()

    def _sync_visible_checkboxes(self) -> None:
        self._updating_checks = True
        try:
            for orig_idx, cb in self._row_checkboxes.items():
                cb.setChecked(orig_idx in self._checked_indices)
        finally:
            self._updating_checks = False
        self._update_footer_count()

    def _apply_range_selection(self) -> None:
        expr = self.range_input.text().strip()
        if not expr:
            return
        parsed = parse_selection_range(expr, len(self._all_entries))
        self._checked_indices = set(parsed)
        self._sync_visible_checkboxes()

    def _select_all_visible(self) -> None:
        for orig_idx, _entry in self._visible_rows:
            self._checked_indices.add(orig_idx)
        self._sync_visible_checkboxes()

    def _select_none(self) -> None:
        self._checked_indices.clear()
        self._sync_visible_checkboxes()

    def _invert_visible_selection(self) -> None:
        for orig_idx, _entry in self._visible_rows:
            if orig_idx in self._checked_indices:
                self._checked_indices.discard(orig_idx)
            else:
                self._checked_indices.add(orig_idx)
        self._sync_visible_checkboxes()

    def _update_footer_count(self) -> None:
        k = len(self._checked_indices)
        n = len(self._all_entries)
        self.selection_count_lbl.setText(
            t("picker.selected_count", "Selected {selected} / {total} items", selected=k, total=n)
        )
        self.add_selected_btn.setEnabled(k > 0)

    def selected_entries(self) -> list[dict[str, Any]]:
        """Return selected playlist entry dicts in original playlist order."""
        return [
            self._all_entries[idx - 1]
            for idx in sorted(self._checked_indices)
            if 1 <= idx <= len(self._all_entries)
        ]

    def selected_urls(self) -> list[str]:
        """Return unique resolved URLs for all selected entries."""
        urls: list[str] = []
        seen: set[str] = set()
        for entry in self.selected_entries():
            resolved = _resolve_entry_url(entry)
            if resolved and resolved not in seen:
                seen.add(resolved)
                urls.append(resolved)
        return urls

    def _active_theme(self, theme=None) -> dict:
        if isinstance(theme, dict):
            return normalize_theme(theme)
        override = getattr(self, "_theme_override", None)
        if isinstance(override, dict):
            return override
        app = QApplication.instance()
        raw_theme = app.property("ggu_theme") if app is not None else None
        return normalize_theme(raw_theme)

    def _apply_theme_styles(self, theme=None) -> None:
        if getattr(self, "_applying_theme", False):
            return
        self._applying_theme = True
        try:
            active_theme = self._active_theme(theme)
            tokens = theme_palette_tokens(active_theme)
            self.table.setStyleSheet(
                f"QTableWidget#PlaylistPickerTable {{"
                f" background: {tokens['log_background']};"
                f" color: {tokens['text']};"
                f" border: 1px solid {tokens['border']};"
                f" border-radius: 8px;"
                f"}}"
                f"QTableWidget#PlaylistPickerTable::item {{ padding: 4px 6px; }}"
            )
            # Re-render Short pill badges with updated theme tokens when entries are loaded
            if self._visible_rows:
                self._populate_table()
            sync_widget_tree_palettes(self, active_theme)
        finally:
            self._applying_theme = False

    def refresh_theme(self, theme=None) -> None:
        self._theme_override = normalize_theme(theme) if isinstance(theme, dict) else None
        self._apply_theme_styles(self._theme_override)

    def retranslate_ui(self) -> None:
        self.setWindowTitle(t("picker.dialog_title", "Pick Playlist Items"))
        self.title_lbl.setText(t("picker.header_title", "Select Playlist Items"))
        if not self._all_entries and not self.loading_frame.isVisible():
            self.subtitle_lbl.setText(
                t("picker.subtitle_default", "Search, filter Shorts, or apply index ranges to queue specific items.")
            )
        self.search_input.setPlaceholderText(t("picker.search_placeholder", "Filter by title..."))
        self.range_input.setPlaceholderText(t("picker.range_placeholder", "1-10, 15"))
        self.apply_range_btn.setText(t("picker.apply_btn", "Apply"))
        self.shorts_lbl.setText(t("picker.shorts_label", "Shorts:"))
        if self.shorts_filter_combo.count() >= 3:
            self.shorts_filter_combo.setItemText(0, t("picker.shorts_show_all", "Show All"))
            self.shorts_filter_combo.setItemText(1, t("picker.shorts_exclude", "Exclude Shorts"))
            self.shorts_filter_combo.setItemText(2, t("picker.shorts_only", "Shorts Only"))
        self.select_all_btn.setText(t("picker.all_btn", "All"))
        self.select_none_btn.setText(t("picker.none_btn", "None"))
        self.invert_btn.setText(t("picker.invert_btn", "Invert"))
        self.cancel_fetch_btn.setText(t("dialogs.cancel", "Cancel"))
        self.cancel_btn.setText(t("dialogs.cancel", "Cancel"))
        self.add_selected_btn.setText(t("picker.add_selected_btn", "Add Selected to Queue"))
        self.table.setHorizontalHeaderLabels([
            "",
            "#",
            t("picker.col_title", "Title"),
            t("picker.col_duration", "Duration"),
            t("picker.col_uploader", "Uploader"),
            t("picker.col_type", "Type"),
        ])
        self._update_footer_count()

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
            self._apply_theme_styles()

    def _cleanup_workers(self) -> None:
        worker = getattr(self, "_worker", None)
        if worker is not None:
            worker.cancel()
            detach_running_worker(worker, grace_ms=300)
            self._worker = None

    def done(self, result: int) -> None:
        self._cleanup_workers()
        super().done(result)

    def closeEvent(self, event) -> None:
        self._cleanup_workers()
        super().closeEvent(event)
