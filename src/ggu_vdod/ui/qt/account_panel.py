"""PySide6 Account & Session Management UI Panel for GGU_VDOD."""

import time
from PySide6.QtCore import QEvent, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QComboBox, QDialog, QFormLayout,
    QFrame, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox,
    QPushButton, QSizePolicy, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from ...auth.manager import AuthManager
from ...auth.sanitizer import sanitize_log_text
from .icons import themed_icon
from .theme import _blend_hex, is_applying_theme, normalize_theme, theme_palette_tokens

try:
    from shiboken6 import isValid as _is_qt_valid
except ImportError:  # pragma: no cover - fallback when shiboken6 is unavailable
    def _is_qt_valid(_obj) -> bool:
        return True


class AddCredentialDialog(QDialog):
    """Dialog to manually register domain credentials."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setProperty("ggu_compact_dialog", True)
        self.setMinimumWidth(400)

        layout = QFormLayout(self)

        self.domain_lbl = QLabel(self)
        self.domain_input = QLineEdit(self)

        self.account_lbl = QLabel(self)
        self.account_input = QLineEdit(self)

        self.secret_lbl = QLabel(self)
        self.secret_input = QLineEdit(self)
        self.secret_input.setEchoMode(QLineEdit.EchoMode.Password)

        self.mode_lbl = QLabel(self)
        self.mode_combo = QComboBox(self)
        self.mode_combo.addItems(["credentials", "local_test", "browser_cookie", "imported_cookies"])

        layout.addRow(self.domain_lbl, self.domain_input)
        layout.addRow(self.account_lbl, self.account_input)
        layout.addRow(self.secret_lbl, self.secret_input)
        layout.addRow(self.mode_lbl, self.mode_combo)

        btn_box = QHBoxLayout()
        self.save_btn = QPushButton(self)
        self.save_btn.setObjectName("primary")
        self.cancel_btn = QPushButton(self)
        self.save_btn.clicked.connect(self.accept)
        self.cancel_btn.clicked.connect(self.reject)
        btn_box.addWidget(self.save_btn)
        btn_box.addWidget(self.cancel_btn)

        layout.addRow(btn_box)
        self._i18n_connected = False
        self._applying_theme = False
        self._apply_theme_styles()
        self._retranslate_ui()

        from ...services.i18n import i18n
        i18n.language_changed.connect(self._retranslate_ui)
        self._i18n_connected = True
        self.finished.connect(self._disconnect_i18n)

    def _apply_theme_styles(self):
        if getattr(self, "_applying_theme", False):
            return
        self._applying_theme = True
        try:
            app = QApplication.instance()
            raw = app.property("ggu_theme") if app is not None else None
            active_theme = normalize_theme(raw) if isinstance(raw, dict) else None
            tokens = theme_palette_tokens(active_theme)
            self.save_btn.setIcon(themed_icon("check", theme=active_theme, color=tokens["accent_text"], size=16))
            self.save_btn.setIconSize(QSize(16, 16))
            self.cancel_btn.setIcon(themed_icon("cancel", theme=active_theme, color=tokens["text"], size=16))
            self.cancel_btn.setIconSize(QSize(16, 16))
        finally:
            self._applying_theme = False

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

    def _disconnect_i18n(self):
        if not getattr(self, "_i18n_connected", False):
            return
        from ...services.i18n import i18n
        try:
            i18n.language_changed.disconnect(self._retranslate_ui)
        except (RuntimeError, TypeError):
            pass
        self._i18n_connected = False

    def closeEvent(self, event):
        self._disconnect_i18n()
        super().closeEvent(event)

    def _retranslate_ui(self):
        if not _is_qt_valid(self) or not _is_qt_valid(getattr(self, "domain_lbl", None)):
            self._disconnect_i18n()
            return
        from ...services.i18n import t
        self.setWindowTitle(t("auth.add_dialog_title", "Add Domain Credential"))
        self.domain_lbl.setText(t("auth.field_domain", "Domain / URL:"))
        self.domain_input.setPlaceholderText(t("auth.domain_placeholder", "e.g. staging.local or example.com"))
        self.account_lbl.setText(t("auth.field_account", "Account Label:"))
        self.account_input.setPlaceholderText(t("auth.account_placeholder", "Username or email"))
        self.secret_lbl.setText(t("auth.field_secret", "Secret / Token:"))
        self.secret_input.setPlaceholderText(t("auth.secret_placeholder", "Password or Auth Token"))
        self.mode_lbl.setText(t("auth.field_mode", "Auth Mode:"))
        self.save_btn.setText(t("auth.save_session_btn", "Save Session"))
        self.cancel_btn.setText(t("dialogs.cancel", "Cancel"))

    def get_data(self) -> tuple[str, str, str, str]:
        return (
            self.domain_input.text().strip(),
            self.account_input.text().strip(),
            self.secret_input.text().strip(),
            self.mode_combo.currentText(),
        )


class AccountSessionWidget(QWidget):
    """Account and active domain session management panel."""

    session_count_changed = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._shutting_down = False
        self._i18n_connected = False
        self._applying_theme = False
        self._init_ui()

    def _disconnect_i18n(self):
        if not getattr(self, "_i18n_connected", False):
            return
        from ...services.i18n import i18n
        try:
            i18n.language_changed.disconnect(self._retranslate_ui)
        except (RuntimeError, TypeError):
            pass
        self._i18n_connected = False

    def shutdown(self):
        self._shutting_down = True
        self._disconnect_i18n()

    def closeEvent(self, event):
        self.shutdown()
        super().closeEvent(event)

    def showEvent(self, event):
        """Refresh whenever the panel is shown."""
        super().showEvent(event)
        self.refresh_sessions(force=True)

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

    def refresh_theme(self, theme=None):
        self._apply_theme_styles(theme)

    def _apply_theme_styles(self, theme=None):
        if getattr(self, "_applying_theme", False):
            return
        self._applying_theme = True
        try:
            app = QApplication.instance()
            raw_theme = theme if isinstance(theme, dict) else (app.property("ggu_theme") if app is not None else None)
            active_theme = normalize_theme(raw_theme) if isinstance(raw_theme, dict) else None
            tokens = theme_palette_tokens(active_theme)
            if hasattr(self, "header_icon_lbl"):
                pm = themed_icon("account", theme=active_theme, color=tokens["info"], size=20).pixmap(20, 20)
                self.header_icon_lbl.setPixmap(pm)
                self.header_icon_lbl.setFixedSize(20, 20)
                self.header_icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                self.header_icon_lbl.setStyleSheet("background: transparent; border: none;")
            add_icon_color = tokens["accent_text"]
            for attr, icon_name, color in (
                ("add_btn", "account", add_icon_color),
                ("forget_btn", "trash", tokens["text"]),
                ("purge_btn", "update", tokens["text"]),
                ("clear_btn", "trash", tokens["warning"]),
            ):
                btn = getattr(self, attr, None)
                if btn is not None:
                    btn.setIcon(themed_icon(icon_name, theme=active_theme, color=color, size=16))
                    btn.setIconSize(QSize(16, 16))
            if hasattr(self, "table"):
                self._refresh_status_colors(tokens)
        finally:
            self._applying_theme = False

    def _refresh_status_colors(self, tokens: dict | None = None):
        if tokens is None:
            app = QApplication.instance()
            raw_theme = app.property("ggu_theme") if app is not None else None
            active_theme = normalize_theme(raw_theme) if isinstance(raw_theme, dict) else None
            tokens = theme_palette_tokens(active_theme)
        for row in range(self.table.rowCount()):
            status_item = self.table.item(row, 4)
            if status_item is None:
                continue
            is_expired = bool(status_item.data(Qt.ItemDataRole.UserRole))
            fg = QColor(tokens["danger"] if is_expired else tokens["success"])
            bg = QColor(_blend_hex(tokens["panel_bg"], tokens["danger"] if is_expired else tokens["success"], 0.14))
            status_item.setForeground(fg)
            status_item.setBackground(bg)

    def _init_ui(self):
        outer = QHBoxLayout(self)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(12)

        from ...services.i18n import i18n, t

        left_col = QVBoxLayout()
        left_col.setContentsMargins(0, 0, 0, 0)
        left_col.setSpacing(12)

        # Top Card: Sessions Header
        header_card = QFrame(self)
        header_card.setObjectName("panel")
        hc_lay = QHBoxLayout(header_card)
        hc_lay.setContentsMargins(16, 14, 16, 14)
        hc_lay.setSpacing(10)
        self.header_icon_lbl = QLabel(header_card)
        hc_lay.addWidget(self.header_icon_lbl)
        self.title_label = QLabel(t("auth.title", "Active Domain Sessions"), header_card)
        self.title_label.setObjectName("sectionTitle")
        self.title_label.setWordWrap(True)
        hc_lay.addWidget(self.title_label, 1)
        self.sub_label = QLabel(t("auth.subtitle", ""), header_card)
        self.sub_label.setObjectName("muted")
        self.sub_label.hide()
        left_col.addWidget(header_card, 0)

        # Bottom Card: 5-column table
        self.table_card = QFrame(self)
        self.table_card.setObjectName("panel")
        card_layout = QVBoxLayout(self.table_card)
        card_layout.setContentsMargins(16, 14, 16, 14)
        card_layout.setSpacing(10)

        self.table = QTableWidget(self.table_card)
        self.table.setColumnCount(5)
        self.table.setHorizontalHeaderLabels([
            t("auth.table_domain", "Domain"),
            t("auth.table_label", "Account Label"),
            t("auth.table_mode", "Auth Mode"),
            t("auth.table_expires", "Expires In"),
            t("auth.table_status", "Status"),
        ])
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        header = self.table.horizontalHeader()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Fixed)
        header.resizeSection(3, 110)
        header.resizeSection(4, 95)
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        card_layout.addWidget(self.table, 1)
        left_col.addWidget(self.table_card, 1)

        # Right Inspector Column (388px): Session Actions
        self.options_card = QFrame(self)
        self.options_card.setObjectName("OptionsCard")
        self.options_card.setFixedWidth(388)
        self.options_card.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        insp = QVBoxLayout(self.options_card)
        insp.setContentsMargins(16, 14, 16, 14)
        insp.setSpacing(10)

        self._actions_title_lbl = QLabel(t("auth.actions_title", "Session Actions"), self.options_card)
        self._actions_title_lbl.setObjectName("sectionTitle")
        insp.addWidget(self._actions_title_lbl)

        self.forget_btn = QPushButton(t("auth.forget_btn", "Forget Selected"), self.options_card)
        self.forget_btn.setFixedHeight(36)
        self.forget_btn.clicked.connect(self._forget_selected)
        insp.addWidget(self.forget_btn)

        self.purge_btn = QPushButton(t("auth.purge_btn", "Purge Expired"), self.options_card)
        self.purge_btn.setFixedHeight(36)
        self.purge_btn.clicked.connect(self._purge_expired)
        insp.addWidget(self.purge_btn)

        insp.addStretch(1)

        self.add_btn = QPushButton(t("auth.add_btn", "Add Session..."), self.options_card)
        self.add_btn.setObjectName("primary")
        self.add_btn.setFixedHeight(36)
        self.add_btn.clicked.connect(self._add_session)
        insp.addWidget(self.add_btn)

        self.clear_btn = QPushButton(t("auth.clear_btn", "Clear All Sessions"), self.options_card)
        self.clear_btn.setObjectName("danger")
        self.clear_btn.setFixedHeight(36)
        self.clear_btn.clicked.connect(self._clear_all)
        insp.addWidget(self.clear_btn)

        outer.addLayout(left_col, 1)
        outer.addWidget(self.options_card, 0)

        self._apply_theme_styles()
        i18n.language_changed.connect(self._retranslate_ui)
        self._i18n_connected = True
        self.refresh_sessions()

    def _retranslate_ui(self):
        if getattr(self, "_shutting_down", False) or not _is_qt_valid(self):
            self._disconnect_i18n()
            return
        if not _is_qt_valid(getattr(self, "title_label", None)):
            return
        from ...services.i18n import t
        self.title_label.setText(t("auth.title", "Active Domain Sessions & Security Controls"))
        self.sub_label.setText(t("auth.subtitle", "Credentials are encrypted with Windows DPAPI / Windows Credential Manager. Plaintext passwords are never stored."))
        self.table.setHorizontalHeaderLabels([
            t("auth.table_domain", "Domain"),
            t("auth.table_label", "Account Label"),
            t("auth.table_mode", "Auth Mode"),
            t("auth.table_expires", "Expires In"),
            t("auth.table_status", "Status"),
        ])
        for row in range(self.table.rowCount()):
            account_item = self.table.item(row, 1)
            if account_item is not None and account_item.data(Qt.ItemDataRole.UserRole) == "anonymous":
                account_item.setText(t("auth.anonymous", "Anonymous"))
            ttl_item = self.table.item(row, 3)
            if ttl_item is not None and ttl_item.data(Qt.ItemDataRole.UserRole) == "never":
                ttl_item.setText(t("auth.never", "Never"))
            status_item = self.table.item(row, 4)
            if status_item is not None:
                is_expired = status_item.data(Qt.ItemDataRole.UserRole)
                if is_expired is not None:
                    status_item.setText(
                        t("auth.status_expired", "Expired")
                        if is_expired
                        else t("auth.status_active", "Active")
                    )
        self.add_btn.setText(t("auth.add_btn", "Add Session..."))
        self.forget_btn.setText(t("auth.forget_btn", "Forget Selected"))
        self.purge_btn.setText(t("auth.purge_btn", "Purge Expired"))
        self.clear_btn.setText(t("auth.clear_btn", "Clear All Sessions"))

    def refresh_sessions(self, force: bool = False):
        """Reload active sessions into table widget."""
        if getattr(self, "_shutting_down", False) or not _is_qt_valid(self):
            return
        if not force and not self.isVisible():
            return
        from ...auth.store import list_active_sessions
        from ...services.i18n import t
        active_list = list_active_sessions()

        self.table.setRowCount(0)
        now = int(time.time())

        for row, entry in enumerate(active_list):
            self.table.insertRow(row)

            domain_item = QTableWidgetItem(entry.get("domain", ""))
            raw_label = entry.get("account_label")
            account_item = QTableWidgetItem(raw_label or t("auth.anonymous", "Anonymous"))
            if not raw_label:
                account_item.setData(Qt.ItemDataRole.UserRole, "anonymous")
            mode_item = QTableWidgetItem(entry.get("auth_mode", "credentials"))

            expires_at = entry.get("expires_at", 0)
            if expires_at:
                ttl_secs = max(0, expires_at - now)
                days = ttl_secs // 86400
                hours = (ttl_secs % 86400) // 3600
                ttl_str = f"{days}d {hours}h"
                ttl_item = QTableWidgetItem(ttl_str)
            else:
                ttl_item = QTableWidgetItem(t("auth.never", "Never"))
                ttl_item.setData(Qt.ItemDataRole.UserRole, "never")

            is_expired = bool(entry.get("is_expired"))
            status_str = t("auth.status_expired", "Expired") if is_expired else t("auth.status_active", "Active")
            status_item = QTableWidgetItem(status_str)
            status_item.setData(Qt.ItemDataRole.UserRole, is_expired)
            status_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            status_font = QFont(status_item.font())
            status_font.setBold(True)
            status_item.setFont(status_font)

            self.table.setItem(row, 0, domain_item)
            self.table.setItem(row, 1, account_item)
            self.table.setItem(row, 2, mode_item)
            self.table.setItem(row, 3, ttl_item)
            self.table.setItem(row, 4, status_item)

        self._refresh_status_colors()
        self.session_count_changed.emit(len(active_list))

    def _add_session(self):
        try:
            from ...auth.service import get_auth_service

            dec = get_auth_service().entitlements.check_saved_session_create(self.table.rowCount())
            if not dec.allowed:
                win = self.window()
                if win is not None and hasattr(win, "_check_gate_or_prompt"):
                    win._check_gate_or_prompt(dec)
                else:
                    from .account_popover import UpgradeOrSignInDialog

                    UpgradeOrSignInDialog(dec, self).exec()
                return
        except Exception:
            pass
        dlg = AddCredentialDialog(self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            domain, account, secret, mode = dlg.get_data()
            if not domain:
                QMessageBox.warning(
                    self,
                    "Invalid Domain",
                    "Please enter a valid domain name or URL.",
                )
                return
            try:
                AuthManager.authenticate_domain(domain, account, secret, auth_mode=mode)
            except ValueError as exc:
                QMessageBox.warning(
                    self,
                    "Invalid Domain",
                    str(exc),
                )
                return
            except Exception as exc:
                QMessageBox.critical(
                    self,
                    "Session Error",
                    sanitize_log_text(str(exc)),
                )
                return
            self.refresh_sessions(force=True)

    def _forget_selected(self):
        selected_rows = self.table.selectionModel().selectedRows()
        if not selected_rows:
            QMessageBox.information(self, "No Selection", "Please select a domain session to forget.")
            return

        domains = [
            self.table.item(index.row(), 0).text()
            for index in selected_rows
            if self.table.item(index.row(), 0)
        ]
        domains = [d for d in domains if d]
        if not domains:
            return
        answer = QMessageBox.question(
            self,
            "Forget Session(s)",
            "Delete the selected session(s) and their stored credentials?\n\n"
            + "\n".join(domains[:8])
            + ("\n…" if len(domains) > 8 else ""),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        for domain in domains:
            AuthManager.forget_session(domain)

        self.refresh_sessions(force=True)

    def _purge_expired(self):
        from ...services.i18n import t

        count = AuthManager.purge_expired_sessions()
        QMessageBox.information(self, t("auth.purge_title", "Purge Complete"), t("auth.purged_msg", f"Purged {count} expired session(s).", count=count))
        self.refresh_sessions(force=True)

    def _clear_all(self):
        from ...services.i18n import t

        res = QMessageBox.question(
            self,
            t("auth.clear_title", "Clear All Sessions"),
            t("auth.clear_confirm", "Are you sure you want to delete all stored domain sessions and credentials?"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if res == QMessageBox.StandardButton.Yes:
            count = AuthManager.clear_all()
            QMessageBox.information(self, t("auth.cleared_title", "Sessions Cleared"), t("auth.cleared_msg", f"Cleared {count} stored session(s).", count=count))
            self.refresh_sessions(force=True)
