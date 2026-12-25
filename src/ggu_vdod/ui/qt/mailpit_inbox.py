"""PySide6 Local Test Inbox (Mailpit) UI Widget for GGU_VDOD."""

import urllib.parse

from PySide6.QtCore import QEvent, QSignalBlocker, QSize, Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QFont
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QFrame, QHBoxLayout, QHeaderView, QLabel,
    QMessageBox, QPlainTextEdit, QPushButton, QSizePolicy, QSplitter, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from ...auth.mailpit import MailpitClient, is_staging_domain
from ...auth.manager import extract_domain
from .icons import themed_icon
from .theme import _blend_hex, app_font_tokens, is_applying_theme, normalize_theme, theme_palette_tokens
from .widgets import detach_running_worker

try:
    from shiboken6 import isValid as _is_qt_valid
except ImportError:  # pragma: no cover - fallback when shiboken6 is unavailable
    def _is_qt_valid(_obj) -> bool:
        return True


class MailpitPollThread(QThread):
    """Background worker to check Mailpit status and messages off the UI loop."""

    poll_completed = Signal(bool, list)

    def __init__(self, client: MailpitClient, parent=None):
        super().__init__(parent)
        self.client = client

    def run(self):
        is_running = self.client.is_server_running()
        messages = []
        if is_running:
            messages = self.client.list_messages()
        self.poll_completed.emit(is_running, messages)


class MailpitMessageDetailThread(QThread):
    """Fetch one message body and its verification links off the UI loop."""

    detail_ready = Signal(str, dict, list)

    def __init__(self, client: MailpitClient, message_id: str, parent=None):
        super().__init__(parent)
        self.client = client
        self.message_id = message_id

    def run(self):
        detail = self.client.get_message(self.message_id) or {}
        links = self.client.extract_links_from_message(detail)
        self.detail_ready.emit(self.message_id, detail, links)


class MailpitClearThread(QThread):
    """Clear all messages from Mailpit off the UI thread."""

    clear_completed = Signal(bool)

    def __init__(self, client: MailpitClient, parent=None):
        super().__init__(parent)
        self.client = client

    def run(self):
        ok = self.client.delete_all_messages()
        self.clear_completed.emit(ok)


class MailpitTestInboxWidget(QWidget):
    """Built-in Local Test Inbox panel displaying captured Mailpit emails."""

    server_status_changed = Signal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.client = MailpitClient()
        self._active_poll_thread = None
        self._active_detail_thread = None
        self._active_clear_thread = None
        self._pending_detail_id: str | None = None
        self._current_message_id: str | None = None
        self._extracted_links: list[str] = []
        self._status_state = "checking"
        self._status_endpoint = ""
        self._status_smtp_port = None
        self._shutting_down = False
        self._i18n_connected = False
        self._applying_theme = False
        self._init_ui()

        self._poll_timer = QTimer(self)
        self._poll_timer.timeout.connect(self.trigger_poll)
        self._poll_timer.start(15000)

    def _disconnect_i18n(self):
        if not getattr(self, "_i18n_connected", False):
            return
        from ...services.i18n import i18n

        try:
            i18n.language_changed.disconnect(self._retranslate_ui)
        except (RuntimeError, TypeError):
            pass
        self._i18n_connected = False

    def _clear_worker_ref(self, attr_name: str, expected):
        if getattr(self, attr_name, None) is expected:
            setattr(self, attr_name, None)

    def shutdown(self):
        self._shutting_down = True
        self._disconnect_i18n()
        if hasattr(self, "_poll_timer") and _is_qt_valid(self._poll_timer):
            self._poll_timer.stop()
        threads = []
        seen_ids = set()
        for worker in (
            self._active_poll_thread,
            self._active_detail_thread,
            self._active_clear_thread,
        ):
            if worker is not None and id(worker) not in seen_ids:
                seen_ids.add(id(worker))
                threads.append(worker)
        if _is_qt_valid(self):
            for child_thread in self.findChildren(QThread):
                if id(child_thread) not in seen_ids:
                    seen_ids.add(id(child_thread))
                    threads.append(child_thread)
        for worker in threads:
            detach_running_worker(worker)
        self._active_poll_thread = None
        self._active_detail_thread = None
        self._active_clear_thread = None
        self._pending_detail_id = None

    def showEvent(self, event):
        super().showEvent(event)
        self.trigger_poll()

    def changeEvent(self, event):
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

    def closeEvent(self, event):
        self.shutdown()
        super().closeEvent(event)

    def _active_theme(self):
        app = QApplication.instance()
        raw = app.property("ggu_theme") if app is not None else None
        return normalize_theme(raw) if isinstance(raw, dict) else None

    def _theme_colors(self) -> dict:
        return normalize_theme(self._active_theme())

    def refresh_theme(self, theme=None):
        self._apply_theme_styles(theme)

    def _apply_theme_styles(self, theme=None):
        if getattr(self, "_applying_theme", False):
            return
        self._applying_theme = True
        try:
            active_theme = normalize_theme(theme) if isinstance(theme, dict) else self._active_theme()
            colors = normalize_theme(active_theme)
            tokens = theme_palette_tokens(active_theme)
            if hasattr(self, "header_icon_lbl"):
                pm = themed_icon("mail", theme=active_theme, color=tokens["info"], size=20).pixmap(20, 20)
                self.header_icon_lbl.setPixmap(pm)
                self.header_icon_lbl.setFixedSize(20, 20)
                self.header_icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                self.header_icon_lbl.setStyleSheet("background: transparent; border: none;")
            if hasattr(self, "status_label"):
                is_online = self._status_state == "online"
                fg = tokens["success"] if is_online else colors["warning"]
                bg = _blend_hex(tokens["panel_bg"], fg, 0.14)
                bd = _blend_hex(tokens["border"], fg, 0.45)
                pill_font = QFont(self.status_label.font())
                pill_font.setPointSize(app_font_tokens()["pt_sm"])
                pill_font.setWeight(QFont.Weight.DemiBold)
                self.status_label.setFont(pill_font)
                self.status_label.setStyleSheet(
                    f"background: {bg}; color: {fg}; border: 1px solid {bd}; "
                    f"border-radius: 10px; padding: 2px 10px;"
                )
            for attr, icon_name, color in (
                ("open_link_btn", "external_link", tokens["text"]),
                ("refresh_btn", "update", tokens["text"]),
                ("open_webui_btn", "external_link", tokens["text"]),
                ("clear_btn", "trash", tokens["warning"]),
            ):
                btn = getattr(self, attr, None)
                if btn is not None:
                    btn.setIcon(themed_icon(icon_name, theme=active_theme, color=color, size=16))
                    btn.setIconSize(QSize(16, 16))
        finally:
            self._applying_theme = False

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(14)

        from ...services.i18n import i18n, t

        # Header block: Row 1 = icon + title + status pill; Row 2 = subtitle + right-aligned action buttons
        header_col = QVBoxLayout()
        header_col.setContentsMargins(0, 0, 0, 0)
        header_col.setSpacing(8)

        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        self.header_icon_lbl = QLabel(self)
        title_row.addWidget(self.header_icon_lbl)
        self.title_label = QLabel(t("mailpit.title", "Local Test Inbox (Mailpit - Owned Staging Only)"), self)
        self.title_label.setObjectName("sectionTitle")
        title_row.addWidget(self.title_label)

        self.status_label = QLabel("", self)
        self._update_status_label()
        title_row.addWidget(self.status_label)
        title_row.addStretch(1)
        header_col.addLayout(title_row)

        sub_and_actions = QHBoxLayout()
        sub_and_actions.setSpacing(12)

        self.sub_label = QLabel(
            t("mailpit.subtitle", "Captures local test verification emails for user-owned staging sites (localhost, *.local, *.test). Never used for external public sites."),
            self,
        )
        self.sub_label.setObjectName("muted")
        self.sub_label.setWordWrap(True)
        sub_and_actions.addWidget(self.sub_label, 1)

        # Right-aligned header actions
        header_actions = QHBoxLayout()
        header_actions.setSpacing(8)

        self.refresh_btn = QPushButton(t("mailpit.refresh_btn", "Refresh Inbox"), self)
        self.refresh_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.refresh_btn.clicked.connect(self.trigger_poll)

        self.open_webui_btn = QPushButton(t("mailpit.open_webui_btn", "Open Mailpit Web UI (127.0.0.1:8025)"), self)
        self.open_webui_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.open_webui_btn.setToolTip(f"Open Mailpit web dashboard ({self.client.base_url}) in your default web browser.")
        self.open_webui_btn.clicked.connect(self._open_webui)

        self.clear_btn = QPushButton(t("mailpit.clear_btn", "Clear Test Mailbox"), self)
        self.clear_btn.setObjectName("danger")
        self.clear_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.clear_btn.clicked.connect(self._clear_mailbox)

        header_actions.addWidget(self.refresh_btn)
        header_actions.addWidget(self.open_webui_btn)
        header_actions.addWidget(self.clear_btn)
        sub_and_actions.addLayout(header_actions)
        header_col.addLayout(sub_and_actions)
        layout.addLayout(header_col)

        # Horizontal 7:5 Splitter (Left: Message Table Card, Right: Email Content & Verification Links Card)
        self.splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setHandleWidth(14)
        self.splitter.setStyleSheet("QSplitter::handle { background: transparent; }")

        self.table_card = QFrame(self.splitter)
        self.table_card.setObjectName("panel")
        table_card_layout = QVBoxLayout(self.table_card)
        table_card_layout.setContentsMargins(16, 16, 16, 16)
        table_card_layout.setSpacing(12)

        self.table = QTableWidget(self.table_card)
        self.table.setColumnCount(4)
        self.table.setHorizontalHeaderLabels([
            t("mailpit.table_from", "From"),
            t("mailpit.table_to", "To"),
            t("mailpit.table_subject", "Subject"),
            t("mailpit.table_created", "Created"),
        ])
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        header = self.table.horizontalHeader()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        header.resizeSection(3, 90)
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.itemSelectionChanged.connect(self._on_message_selected)
        table_card_layout.addWidget(self.table, 1)
        self.splitter.addWidget(self.table_card)

        # Email Detail & Extracted Links Card
        self.preview_card = QFrame(self.splitter)
        self.preview_card.setObjectName("panel")
        prev_layout = QVBoxLayout(self.preview_card)
        prev_layout.setContentsMargins(16, 16, 16, 16)
        prev_layout.setSpacing(12)

        prev_header = QHBoxLayout()
        prev_header.setSpacing(8)
        self.prev_lbl = QLabel(t("mailpit.email_content", "Email Content & Verification Links:"), self.preview_card)
        self.prev_lbl.setObjectName("sectionTitle")
        prev_header.addWidget(self.prev_lbl, 1)

        self.open_link_btn = QPushButton(t("mailpit.open_link_btn", "Open Verification Link in Browser"), self.preview_card)
        self.open_link_btn.setEnabled(False)
        self.open_link_btn.clicked.connect(self._open_selected_verification_link)
        prev_header.addWidget(self.open_link_btn)

        prev_layout.addLayout(prev_header)

        self.preview_box = QPlainTextEdit(self.preview_card)
        self.preview_box.setReadOnly(True)
        self.preview_box.setObjectName("mailContent")
        prev_layout.addWidget(self.preview_box, 1)

        self.splitter.addWidget(self.preview_card)
        self.splitter.setStretchFactor(0, 7)
        self.splitter.setStretchFactor(1, 5)
        self.splitter.setSizes([700, 500])
        layout.addWidget(self.splitter, 1)

        self._apply_theme_styles()
        i18n.language_changed.connect(self._retranslate_ui)
        self._i18n_connected = True

    def _update_status_label(self):
        from ...services.i18n import t

        if self._status_state == "online":
            smtp_suffix = f", SMTP :{self._status_smtp_port}" if self._status_smtp_port else ""
            text = t(
                "mailpit.status_online",
                "Mailpit: Online ({endpoint}{smtp_suffix})",
                endpoint=self._status_endpoint,
                smtp_suffix=smtp_suffix,
            )
        elif self._status_state == "offline":
            text = t(
                "mailpit.status_offline",
                "Mailpit: Offline ({endpoint})",
                endpoint=self._status_endpoint,
            )
        else:
            text = t("mailpit.status_checking", "Mailpit: Checking...")
        self.status_label.setText(text)

    def _retranslate_ui(self):
        if getattr(self, "_shutting_down", False) or not _is_qt_valid(self):
            self._disconnect_i18n()
            return
        if not _is_qt_valid(getattr(self, "title_label", None)):
            return
        from ...services.i18n import t
        self.title_label.setText(t("mailpit.title", "Local Test Inbox (Mailpit - Owned Staging Only)"))
        self.sub_label.setText(t("mailpit.subtitle", "Captures local test verification emails for user-owned staging sites (localhost, *.local, *.test). Never used for external public sites."))
        self._update_status_label()
        self.table.setHorizontalHeaderLabels([
            t("mailpit.table_from", "From"),
            t("mailpit.table_to", "To"),
            t("mailpit.table_subject", "Subject"),
            t("mailpit.table_created", "Created"),
        ])
        self.prev_lbl.setText(t("mailpit.email_content", "Email Content & Verification Links:"))
        self.open_link_btn.setText(t("mailpit.open_link_btn", "Open Verification Link in Browser"))
        self.refresh_btn.setText(t("mailpit.refresh_btn", "Refresh Inbox"))
        self.open_webui_btn.setText(t("mailpit.open_webui_btn", "Open Mailpit Web UI (127.0.0.1:8025)"))
        self.open_webui_btn.setToolTip(f"Open Mailpit web dashboard ({self.client.base_url}) in your default web browser.")
        self.clear_btn.setText(t("mailpit.clear_btn", "Clear Test Mailbox"))

    def _open_webui(self):
        import webbrowser
        target_url = getattr(self.client, "base_url", "http://127.0.0.1:8025") or "http://127.0.0.1:8025"
        try:
            if not webbrowser.open(target_url):
                QDesktopServices.openUrl(QUrl(target_url))
        except Exception:
            QDesktopServices.openUrl(QUrl(target_url))

    def trigger_poll(self):
        """Poll Mailpit asynchronously off the UI thread."""
        if getattr(self, "_shutting_down", False) or not _is_qt_valid(self) or not self.isVisible():
            return
        if self._active_poll_thread and self._active_poll_thread.isRunning():
            return
        worker = MailpitPollThread(self.client, self)
        self._active_poll_thread = worker
        worker.poll_completed.connect(self._on_poll_completed)
        worker.finished.connect(
            lambda t=worker: self._clear_worker_ref("_active_poll_thread", t)
        )
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _selected_message_id(self) -> str | None:
        selected_rows = self.table.selectionModel().selectedRows()
        if not selected_rows:
            return None
        item = self.table.item(selected_rows[0].row(), 0)
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def _clear_preview_state(self):
        self._current_message_id = None
        self._pending_detail_id = None
        self._extracted_links = []
        self.preview_box.clear()
        self.open_link_btn.setEnabled(False)

    def _on_poll_completed(self, is_running: bool, messages: list):
        if getattr(self, "_shutting_down", False) or not _is_qt_valid(self):
            return
        endpoint = urllib.parse.urlparse(self.client.base_url).netloc or self.client.base_url
        self._status_endpoint = endpoint
        if not is_running:
            self._status_state = "offline"
            self._status_smtp_port = None
            self._update_status_label()
            self._apply_theme_styles()
            with QSignalBlocker(self.table):
                self.table.setRowCount(0)
            self._clear_preview_state()
            self.server_status_changed.emit(False)
            return

        self._status_state = "online"
        self._status_smtp_port = getattr(self.client, "smtp_port", None)
        self._update_status_label()
        self.open_webui_btn.setToolTip(f"Open Mailpit web dashboard ({self.client.base_url}) in your default web browser.")
        self._apply_theme_styles()
        self.server_status_changed.emit(True)

        previous_selected_id = self._selected_message_id() or self._current_message_id
        matched_row = None

        with QSignalBlocker(self.table):
            self.table.setRowCount(0)
            for row, msg in enumerate(messages):
                self.table.insertRow(row)

                msg_id = msg.get("ID", "")
                from_field = msg.get("From", {})
                from_str = (from_field.get("Address", "") if isinstance(from_field, dict) else str(from_field)) or "Unknown"
                to_list = msg.get("To", [])
                if isinstance(to_list, list) and to_list:
                    first_to = to_list[0]
                    to_str = (first_to.get("Address", "") if isinstance(first_to, dict) else str(first_to)) or "Unknown"
                else:
                    to_str = "Unknown"
                subject = msg.get("Subject", "(No Subject)")
                created = str(msg.get("Created", ""))[:19].replace("T", " ")

                item_from = QTableWidgetItem(from_str)
                item_from.setData(Qt.ItemDataRole.UserRole, msg_id)

                self.table.setItem(row, 0, item_from)
                self.table.setItem(row, 1, QTableWidgetItem(to_str))
                self.table.setItem(row, 2, QTableWidgetItem(subject))
                self.table.setItem(row, 3, QTableWidgetItem(created))

                if previous_selected_id and msg_id == previous_selected_id:
                    matched_row = row

            if matched_row is not None:
                self.table.selectRow(matched_row)

        if previous_selected_id and matched_row is None:
            self._clear_preview_state()

    def _start_detail_fetch(self, msg_id: str):
        if getattr(self, "_shutting_down", False) or not _is_qt_valid(self):
            return
        if self._active_detail_thread and self._active_detail_thread.isRunning():
            self._pending_detail_id = msg_id
            return
        self._pending_detail_id = None
        worker = MailpitMessageDetailThread(self.client, msg_id, self)
        self._active_detail_thread = worker
        worker.detail_ready.connect(self._on_message_detail)
        worker.finished.connect(self._on_detail_thread_finished)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_detail_thread_finished(self):
        if getattr(self, "_shutting_down", False) or not _is_qt_valid(self):
            self._active_detail_thread = None
            self._pending_detail_id = None
            return
        self._active_detail_thread = None
        next_id = self._pending_detail_id
        self._pending_detail_id = None
        if next_id:
            self._start_detail_fetch(next_id)

    def _on_message_selected(self):
        selected_rows = self.table.selectionModel().selectedRows()
        if not selected_rows:
            self._clear_preview_state()
            return

        row = selected_rows[0].row()
        item = self.table.item(row, 0)
        if not item:
            return

        msg_id = item.data(Qt.ItemDataRole.UserRole)
        if not msg_id:
            return

        self._current_message_id = msg_id
        self.preview_box.setPlainText("Loading message…")
        self.open_link_btn.setEnabled(False)
        self._start_detail_fetch(msg_id)

    def _on_message_detail(self, msg_id, detail, links):
        if getattr(self, "_shutting_down", False) or not _is_qt_valid(self):
            return
        if msg_id != self._current_message_id:
            return
        self._extracted_links = links
        if not detail:
            self.preview_box.setPlainText("(Could not load message details)")
            return
        body = detail.get("Text") or detail.get("HTML") or "(Empty Email Body)"
        from_field = detail.get("From", {})
        from_addr = from_field.get("Address") if isinstance(from_field, dict) else from_field
        preview_text = (
            f"Subject: {detail.get('Subject')}\n"
            f"From: {from_addr}\n"
            f"Date: {detail.get('Created')}\n"
        )
        preview_text += f"\n--- Verification Links ({len(links)}) ---\n"
        for link in links:
            domain = extract_domain(link)
            if is_staging_domain(domain):
                preview_text += f" [STAGING] {link}\n"
            else:
                preview_text += f" [NON-STAGING WARNING: {domain or 'unknown'}] {link}\n"
        preview_text += f"\n--- Email Body ---\n{body}"
        self.preview_box.setPlainText(preview_text)
        self.open_link_btn.setEnabled(bool(links))

    def _open_selected_verification_link(self):
        if not self._extracted_links:
            return
        target_link = self._extracted_links[0]
        domain = extract_domain(target_link)
        if not is_staging_domain(domain):
            answer = QMessageBox.warning(
                self,
                "Non-Staging Verification Link",
                f"This link points to '{domain or target_link}', which is not in the local staging allowlist.\n\nOpen it in your browser anyway?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        QDesktopServices.openUrl(QUrl(target_link))

    def _clear_mailbox(self):
        from ...services.i18n import t

        res = QMessageBox.question(
            self,
            t("mailpit.clear_title", "Clear Mailpit Mailbox"),
            t("mailpit.clear_confirm", "Are you sure you want to delete all captured messages in local Mailpit?"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if res != QMessageBox.StandardButton.Yes:
            return
        if self._active_clear_thread and self._active_clear_thread.isRunning():
            return
        self.clear_btn.setEnabled(False)
        worker = MailpitClearThread(self.client, self)
        self._active_clear_thread = worker
        worker.clear_completed.connect(self._on_clear_completed)
        worker.finished.connect(
            lambda t=worker: self._clear_worker_ref("_active_clear_thread", t)
        )
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_clear_completed(self, _ok: bool):
        if getattr(self, "_shutting_down", False) or not _is_qt_valid(self):
            return
        self.clear_btn.setEnabled(True)
        self._clear_preview_state()
        self.trigger_poll()
