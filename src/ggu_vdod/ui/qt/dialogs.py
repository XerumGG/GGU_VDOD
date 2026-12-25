"""PySide6 dialog windows for preferences, help center, supported platforms, update checker, and shortcuts."""

import importlib.metadata
import html
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
from PySide6.QtCore import QEvent, QObject, QRunnable, QSize, Qt, QThread, QThreadPool, QTimer, Signal, QUrl
from PySide6.QtGui import QAction, QColor, QDesktopServices, QFont, QFontDatabase, QFontMetrics, QKeySequence, QTextOption
from PySide6.QtWidgets import (
    QApplication, QAbstractItemView, QCheckBox, QColorDialog, QComboBox, QDialog, QFileDialog, QFormLayout,
    QFrame, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMainWindow,
    QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QSizePolicy, QSlider, QSpinBox,
    QTableWidget, QTableWidgetItem, QTabWidget, QTextEdit, QVBoxLayout, QWidget,
)

from ...config.paths import get_app_dir, get_default_output_dir
from ...core.constants import (
    APP_NAME, DEFAULT_KEY_BINDINGS, KEY_BINDING_CHOICES, SCROLL_SPEED_DEFAULT,
    SCROLL_SPEED_MAX, SCROLL_SPEED_MIN, UPDATE_COMPONENTS, clamp_scroll_speed,
)
from ...core.error_diagnostics import TechnicalDetails, diagnose_error
from ...core.power_actions import execute_power_action, normalize_post_queue_action
from ...core.version import DEVELOPMENT_BUILD_LABEL, PACKAGE_VERSION
from .icons import app_logo_pixmap, app_window_icon, themed_icon
from .theme import (
    THEME_COLOR_FIELDS, THEME_PRESETS, app_font_tokens, get_mono_font_family, is_applying_theme,
    is_valid_theme_color, normalize_theme, sync_widget_tree_palettes, theme_name, theme_palette_tokens,
)
from .widgets import detach_running_worker


def _escape_qt_amp(text: str) -> str:
    """Escape literal ampersands as '&&' for Qt widgets that interpret '&' as mnemonics."""
    return re.sub(r"&&|&", "&&", str(text or ""))


def _active_qt_theme():
    """Return the normalized active QApplication theme dict, or None if unset."""
    app = QApplication.instance()
    raw = app.property("ggu_theme") if app is not None else None
    return normalize_theme(raw) if isinstance(raw, dict) else None


def _apply_button_icon(
    button: QPushButton | None,
    icon_name: str,
    *,
    theme=None,
    tokens: dict | None = None,
    color: str | None = None,
    size: int = 16,
) -> None:
    """Attach a contrast-safe themed SVG icon to *button*."""
    if button is None or not icon_name:
        return
    resolved_theme = _active_qt_theme() if theme is None else theme
    resolved_tokens = tokens if tokens is not None else theme_palette_tokens(resolved_theme)
    resolved_color = (
        color
        if color is not None
        else (resolved_tokens["accent_text"] if button.objectName() == "primary" else resolved_tokens["text"])
    )
    button.setIcon(themed_icon(icon_name, theme=resolved_theme, color=resolved_color, size=size))
    button.setIconSize(QSize(size, size))


def _set_label_themed_icon(
    label: QLabel | None,
    icon_name: str,
    *,
    theme=None,
    color: str | None = None,
    size: int = 20,
) -> None:
    """Render a crisp themed SVG icon onto a QLabel."""
    if label is None or not icon_name:
        return
    resolved_theme = _active_qt_theme() if theme is None else theme
    pm = themed_icon(icon_name, theme=resolved_theme, color=color, size=size).pixmap(size, size)
    label.setPixmap(pm)
    label.setFixedSize(size, size)
    label.setAlignment(Qt.AlignmentFlag.AlignCenter)
    label.setStyleSheet("background: transparent; border: none;")


def _is_theme_change_event(event) -> bool:
    if is_applying_theme():
        return False
    return event is not None and event.type() in (
        QEvent.Type.PaletteChange,
        QEvent.Type.ApplicationPaletteChange,
    )


def _style_dialog_elevated(dialog: QDialog, active_theme=None) -> dict:
    """Style a QDialog with the active theme's elevated surface and sync native titlebar/palettes."""
    resolved_theme = _active_qt_theme() if active_theme is None else active_theme
    tokens = theme_palette_tokens(resolved_theme)
    if not dialog.objectName():
        dialog.setObjectName(type(dialog).__name__)
    obj_name = dialog.objectName()
    dialog.setStyleSheet(
        f"QDialog#{obj_name} {{ background-color: {tokens['bg_card']}; color: {tokens['text']}; }}"
    )
    sync_widget_tree_palettes(dialog, resolved_theme)
    return tokens


_DEFAULT_MENU_SHORTCUTS = {
    "Ctrl+N": "New link list",
    "Ctrl+H": "Link history...",
    "Alt+F4": "Exit",
    "Ctrl+Z": "Undo",
    "Ctrl+Y": "Redo",
    "Ctrl+X": "Cut",
    "Ctrl+C": "Copy",
    "Ctrl+V": "Paste",
    "Ctrl+A": "Select all",
    "Ctrl+Shift+`": "Force restart application (reboot)",
    "Ctrl+L": "Downloaded content library...",
    "Ctrl+I": "Inspect local file / stream details...",
}


def _normalize_seq_str(seq: QKeySequence | str) -> str:
    qseq = seq if isinstance(seq, QKeySequence) else QKeySequence(str(seq or "").strip())
    if qseq.isEmpty():
        return ""
    return qseq.toString(QKeySequence.SequenceFormat.PortableText)


def _expand_shortcut_choice(choice: str) -> list[str]:
    text = str(choice or "").strip()
    if not text or text == "None":
        return []
    if text == "Ctrl + + / Ctrl + =":
        return [s for s in (_normalize_seq_str("Ctrl++"), _normalize_seq_str("Ctrl+=")) if s]
    parts = [p.strip() for p in text.split("/") if p.strip()]
    normalized = []
    for part in parts:
        seq = _normalize_seq_str(part)
        if seq and seq not in normalized:
            normalized.append(seq)
    return normalized


class KeyBindingsDialog(QDialog):
    """Preferences dialog for key bindings and scroll speed."""

    def __init__(self, key_bindings=None, scroll_speed=SCROLL_SPEED_DEFAULT, parent=None, reserved_shortcuts=None):
        super().__init__(parent)
        self.setWindowTitle("Preferences - Key Bindings & Scroll Speed")
        self.resize(600, 480)
        self.setMinimumSize(500, 400)

        self.bindings = dict(DEFAULT_KEY_BINDINGS if key_bindings is None else key_bindings)
        self.scroll_speed = clamp_scroll_speed(scroll_speed)
        self.combos = {}
        self.reserved_shortcuts = self._collect_reserved_shortcuts(parent, reserved_shortcuts)

        self._build_ui()

    @staticmethod
    def _collect_reserved_shortcuts(parent, explicit_reserved=None) -> dict[str, str]:
        reserved: dict[str, str] = {}
        zoom_action_ids = set()
        if parent is not None and isinstance(getattr(parent, "_zoom_actions", None), dict):
            for entry in parent._zoom_actions.values():
                acts = entry if isinstance(entry, (tuple, list)) else (entry,)
                for act in acts:
                    zoom_action_ids.add(id(act))

        if isinstance(parent, QMainWindow) or (parent is not None and hasattr(parent, "findChildren")):
            for act in parent.findChildren(QAction):
                if id(act) in zoom_action_ids:
                    continue
                label = act.text().replace("&&", "\x00").replace("&", "").replace("\x00", "&").strip() or "Menu action"
                seqs = list(act.shortcuts())
                if not seqs and not act.shortcut().isEmpty():
                    seqs = [act.shortcut()]
                for seq in seqs:
                    norm = _normalize_seq_str(seq)
                    if norm and norm not in reserved:
                        reserved[norm] = label

        if not reserved and explicit_reserved is None:
            for raw_seq, label in _DEFAULT_MENU_SHORTCUTS.items():
                norm = _normalize_seq_str(raw_seq)
                if norm:
                    reserved[norm] = label

        if isinstance(explicit_reserved, dict):
            for raw_seq, label in explicit_reserved.items():
                norm = _normalize_seq_str(raw_seq)
                if norm:
                    reserved[norm] = str(label or "Menu action")
        return reserved

    def _build_ui(self):
        ft = app_font_tokens()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(14)

        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        self.header_icon_lbl = QLabel(self)
        title_row.addWidget(self.header_icon_lbl)
        title = QLabel("Key Bindings & Scroll Speed")
        title.setStyleSheet(f"font-size: {ft['pt_lg']}pt; font-weight: bold;")
        title_row.addWidget(title, 1)
        layout.addLayout(title_row)

        form = QFormLayout()
        form.setSpacing(10)

        for action_name, default_val in DEFAULT_KEY_BINDINGS.items():
            combo = QComboBox()
            combo.addItems(KEY_BINDING_CHOICES)
            if action_name in self.bindings:
                raw_val = self.bindings[action_name]
                current = "None" if raw_val in (None, "") else str(raw_val)
            else:
                current = default_val
            idx = combo.findText(current)
            if idx < 0:
                combo.addItem(current)
                idx = combo.findText(current)
            combo.setCurrentIndex(idx)
            self.combos[action_name] = combo
            form.addRow(QLabel(f"{action_name}:"), combo)

        layout.addLayout(form)

        # Scroll Speed Slider
        scroll_box = QFrame()
        scroll_box.setObjectName("panel")
        scroll_layout = QHBoxLayout(scroll_box)
        scroll_layout.addWidget(QLabel("Scroll Speed:"))

        self.speed_slider = QSlider(Qt.Orientation.Horizontal)
        self.speed_slider.setRange(SCROLL_SPEED_MIN, SCROLL_SPEED_MAX)
        self.speed_slider.setValue(self.scroll_speed)
        self.speed_label = QLabel(str(self.scroll_speed))

        self.speed_slider.valueChanged.connect(lambda val: self.speed_label.setText(str(val)))

        scroll_layout.addWidget(self.speed_slider, 1)
        scroll_layout.addWidget(self.speed_label)
        layout.addWidget(scroll_box)

        # Action Buttons
        btn_box = QHBoxLayout()
        btn_box.addStretch(1)

        self.reset_btn = QPushButton("Restore Defaults")
        self.reset_btn.clicked.connect(self._reset_defaults)
        btn_box.addWidget(self.reset_btn)

        self.save_btn = QPushButton("Save")
        self.save_btn.setObjectName("primary")
        self.save_btn.clicked.connect(self._accept_bindings)
        btn_box.addWidget(self.save_btn)

        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.clicked.connect(self.reject)
        btn_box.addWidget(self.cancel_btn)

        layout.addLayout(btn_box)
        self._apply_theme_styles()

    def _apply_theme_styles(self):
        if getattr(self, "_applying_theme", False):
            return
        self._applying_theme = True
        try:
            active_theme = _active_qt_theme()
            tokens = theme_palette_tokens(active_theme)
            self.setWindowIcon(themed_icon("keyboard", theme=active_theme, color=tokens["info"], size=20))
            _set_label_themed_icon(self.header_icon_lbl, "keyboard", theme=active_theme, color=tokens["info"], size=20)
            _apply_button_icon(self.reset_btn, "update", theme=active_theme, tokens=tokens)
            _apply_button_icon(self.save_btn, "check", theme=active_theme, tokens=tokens)
            _apply_button_icon(self.cancel_btn, "cancel", theme=active_theme, tokens=tokens)
            _style_dialog_elevated(self, active_theme)
        finally:
            self._applying_theme = False

    def changeEvent(self, event):
        super().changeEvent(event)
        if _is_theme_change_event(event):
            self._apply_theme_styles()

    def _accept_bindings(self):
        seen_choices = {}
        seen_seqs = {}
        for name, combo in self.combos.items():
            choice = combo.currentText()
            if choice == "None":
                continue
            if choice in seen_choices:
                QMessageBox.warning(
                    self,
                    "Duplicate shortcut",
                    f"Shortcut '{choice}' is already assigned to '{seen_choices[choice]}'. "
                    "Choose a unique shortcut or 'None' for each action.",
                )
                combo.setFocus()
                return
            for seq in _expand_shortcut_choice(choice):
                if seq in self.reserved_shortcuts:
                    QMessageBox.warning(
                        self,
                        "Shortcut collision",
                        f"Shortcut '{choice}' conflicts with menu shortcut '{self.reserved_shortcuts[seq]}'. "
                        "Choose a different shortcut or 'None'.",
                    )
                    combo.setFocus()
                    return
                if seq in seen_seqs:
                    QMessageBox.warning(
                        self,
                        "Duplicate shortcut",
                        f"Shortcut '{choice}' conflicts with '{seen_seqs[seq]}'. "
                        "Choose a unique shortcut or 'None' for each action.",
                    )
                    combo.setFocus()
                    return
                seen_seqs[seq] = name
            seen_choices[choice] = name
        self.accept()

    def _reset_defaults(self):
        for action_name, default_val in DEFAULT_KEY_BINDINGS.items():
            if action_name in self.combos:
                idx = self.combos[action_name].findText(default_val)
                if idx >= 0:
                    self.combos[action_name].setCurrentIndex(idx)
        self.speed_slider.setValue(SCROLL_SPEED_DEFAULT)

    def get_settings(self):
        result_bindings = {name: combo.currentText() for name, combo in self.combos.items()}
        return result_bindings, self.speed_slider.value()


class SupportedPlatformsWorker(QThread):
    """Background worker to extract supported yt-dlp extractors."""
    loaded = Signal(list)
    failed = Signal(str)

    def run(self):
        from ...auth.sanitizer import sanitize_log_text

        extractors = []
        try:
            import yt_dlp
        except ImportError as err:
            self.failed.emit(sanitize_log_text(f"yt-dlp library is missing: {err}"))
            return

        try:
            for ie in yt_dlp.list_extractors():
                name = ie.IE_NAME if hasattr(ie, "IE_NAME") else str(ie)
                desc = ie.description() if hasattr(ie, "description") and callable(ie.description) else ""
                extractors.append((name, desc or "Supported media extractor"))
            extractors.sort(key=lambda x: x[0].lower())
        except Exception as err:
            self.failed.emit(sanitize_log_text(str(err) or type(err).__name__))
            return
        self.loaded.emit(extractors)


class SupportedPlatformsDialog(QDialog):
    """Searchable dialog listing supported video platforms and extractors."""

    def __init__(self, parent=None):
        super().__init__(parent)
        from ...services.i18n import t

        self.setWindowTitle(t("menu.platforms", "Supported Platforms & Extractors"))
        self.resize(750, 550)
        self.setMinimumSize(600, 400)
        self.all_extractors = []

        self._build_ui()
        self._start_loading()

    def _build_ui(self):
        from ...services.i18n import t

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)

        header = QHBoxLayout()
        self.header_icon_lbl = QLabel(self)
        header.addWidget(self.header_icon_lbl)
        header.addWidget(QLabel(t("platforms.search_lbl", "Search Platform / Extractor:")))
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText(t("platforms.search_placeholder", "Filter platforms (e.g. youtube, vimeo, twitter, twitch)..."))
        self.search_input.textChanged.connect(self._filter_table)
        header.addWidget(self.search_input, 1)
        layout.addLayout(header)

        self.table = QTableWidget()
        self.table.setColumnCount(2)
        self.table.setHorizontalHeaderLabels([
            t("platforms.table_name", "Extractor / Platform Name"),
            t("platforms.table_desc", "Description"),
        ])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.setColumnWidth(0, 240)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setAlternatingRowColors(True)

        layout.addWidget(self.table, 1)

        btn_row = QHBoxLayout()
        self.count_label = QLabel(t("platforms.loading", "Loading extractors..."))
        self.count_label.setObjectName("muted")
        btn_row.addWidget(self.count_label)
        btn_row.addStretch(1)
        self.close_btn = QPushButton(_escape_qt_amp(t("dialogs.close", "Close")))
        self.close_btn.clicked.connect(self.close)
        btn_row.addWidget(self.close_btn)
        layout.addLayout(btn_row)
        self._apply_theme_styles()

    def _apply_theme_styles(self):
        if getattr(self, "_applying_theme", False):
            return
        self._applying_theme = True
        try:
            active_theme = _active_qt_theme()
            tokens = theme_palette_tokens(active_theme)
            _set_label_themed_icon(self.header_icon_lbl, "globe", theme=active_theme, color=tokens["info"], size=18)
            _apply_button_icon(self.close_btn, "check", theme=active_theme, tokens=tokens)
            _style_dialog_elevated(self, active_theme)
        finally:
            self._applying_theme = False

    def changeEvent(self, event):
        super().changeEvent(event)
        if _is_theme_change_event(event):
            self._apply_theme_styles()

    def _start_loading(self):
        prev = getattr(self, "worker", None)
        if prev is not None and prev.isRunning():
            for sig, slot in (
                (prev.loaded, self._on_extractors_loaded),
                (prev.failed, self._on_extractors_failed),
            ):
                try:
                    sig.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass
            detach_running_worker(prev, grace_ms=0)
        self.worker = SupportedPlatformsWorker(self)
        self.worker.loaded.connect(self._on_extractors_loaded)
        self.worker.failed.connect(self._on_extractors_failed)
        self.worker.start()

    def _on_extractors_loaded(self, extractors):
        self.all_extractors = extractors
        self.count_label.setText(f"Loaded {len(extractors)} supported platform extractors.")
        self.count_label.setToolTip("")
        self._filter_table(self.search_input.text())

    def _on_extractors_failed(self, err_msg):
        from ...services.errors import classify_error

        details = classify_error(err_msg, context="supported platforms")
        self.all_extractors = []
        self.table.setRowCount(0)
        self.count_label.setText(
            f"Failed to load extractors [{details.code}]: {details.title} — {details.simple_message}"
        )
        self.count_label.setToolTip(f"{details.recommendation}\n\n{details.raw_log}")

    def _cleanup_workers(self):
        detach_running_worker(getattr(self, "worker", None))

    def done(self, r):
        self._cleanup_workers()
        super().done(r)

    def closeEvent(self, event):
        self._cleanup_workers()
        super().closeEvent(event)

    def _filter_table(self, query):
        query = query.strip().lower()
        filtered = [
            (name, desc) for name, desc in self.all_extractors
            if not query or query in name.lower() or query in desc.lower()
        ]

        self.table.setRowCount(len(filtered))
        for row, (name, desc) in enumerate(filtered):
            self.table.setItem(row, 0, QTableWidgetItem(name))
            self.table.setItem(row, 1, QTableWidgetItem(desc))


def get_installed_component_version(name: str, module_name: str) -> str:
    """Return installed version of a python library or executable binary."""
    if name.lower() == "ffmpeg":
        from ...config.paths import get_default_ffmpeg_path
        exe = get_default_ffmpeg_path()
        if exe and os.path.exists(exe):
            try:
                creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
                res = subprocess.run(
                    [exe, "-version"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=4,
                    creationflags=creationflags,
                )
                m = re.search(r"ffmpeg version\s+([^\s]+)", res.stdout, re.IGNORECASE)
                if m:
                    return m.group(1)
            except Exception:
                pass
            return "Installed (Binary)"
        return "Not installed"

    if name.lower() == "ffprobe":
        from ...config.paths import get_default_ffprobe_path
        exe = get_default_ffprobe_path()
        if exe and os.path.exists(exe):
            try:
                creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
                res = subprocess.run(
                    [exe, "-version"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=4,
                    creationflags=creationflags,
                )
                m = re.search(r"ffprobe version\s+([^\s]+)", res.stdout, re.IGNORECASE)
                if m:
                    return m.group(1)
            except Exception:
                pass
            return "Installed (Binary)"
        return "Not installed"

    try:
        ver = importlib.metadata.version(name)
        if ver:
            return ver
    except Exception:
        pass

    try:
        mod = sys.modules.get(module_name) or __import__(module_name)
        if hasattr(mod, "version") and hasattr(mod.version, "__version__"):
            return str(mod.version.__version__)
        if hasattr(mod, "__version__"):
            return str(mod.__version__)
    except Exception:
        pass

    return "Not installed"


class UpdateCheckWorker(QThread):
    """Check installed package versions against PyPI in the background."""
    results_ready = Signal(list)
    failed = Signal(str)

    def run(self):
        from ...auth.sanitizer import sanitize_log_text

        results = []
        failed_errors = []
        for name, module_name, component_type in UPDATE_COMPONENTS:
            installed = get_installed_component_version(name, module_name)
            latest = "—"
            status = "Not installed" if installed == "Not installed" else "Up to date"
            if installed != "Not installed" and name.lower() not in ("ffmpeg", "ffprobe"):
                try:
                    package_name = urllib.parse.quote(name, safe="")
                    request = urllib.request.Request(
                        f"https://pypi.org/pypi/{package_name}/json",
                        headers={"User-Agent": f"{APP_NAME}/{installed}"},
                    )
                    with urllib.request.urlopen(request, timeout=8) as response:
                        payload = json.load(response)
                    latest = str(payload["info"]["version"])
                    if name == "curl_cffi" and self._version_key(latest) > (0, 15, 0):
                        latest = "0.15.0 (Max for yt-dlp)"
                        status = "Up to date"
                    else:
                        status = "Update available" if self._version_key(installed) < self._version_key(latest) else "Up to date"
                except Exception as exc:
                    clean_err = sanitize_log_text(str(exc) or type(exc).__name__)
                    latest = "Check failed"
                    status = f"Check failed ({type(exc).__name__})"
                    failed_errors.append(f"{name}: {clean_err}")
            elif installed != "Not installed":
                latest = "Latest Build"
                status = "Ready"

            results.append((name, component_type, installed, latest, status))
        self.results_ready.emit(results)
        if failed_errors:
            self.failed.emit("\n".join(failed_errors))

    @staticmethod
    def _version_key(version):
        return tuple(int(part) for part in re.findall(r"\d+", version or "0"))


UPDATEABLE_PACKAGES = {
    "yt-dlp": "yt-dlp",
    "curl_cffi": "curl_cffi",
    "Pillow": "Pillow",
    "PySide6": "PySide6",
    "PyInstaller": "PyInstaller",
}


def find_project_python() -> str | None:
    """Find the project virtual-environment interpreter used for package updates."""
    candidates = []
    if not getattr(sys, "frozen", False):
        candidates.append(sys.executable)

    app_dir = Path(get_app_dir()).resolve()
    for folder in (app_dir, *app_dir.parents):
        candidates.append(str(folder / "venv" / "Scripts" / "python.exe"))

    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    return None


class PackageUpdateWorker(QThread):
    """Update checked Python packages without blocking the Qt interface."""

    package_completed = Signal(str, bool, str)
    all_completed = Signal(int, int)

    def __init__(self, packages, parent=None):
        super().__init__(parent)
        self.packages = list(packages)

    def run(self):
        python_executable = find_project_python()
        if not python_executable:
            message = "Could not find the project's venv\\Scripts\\python.exe interpreter."
            for package in self.packages:
                self.package_completed.emit(package, False, message)
            self.all_completed.emit(0, len(self.packages))
            return

        succeeded = 0
        failed = 0
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        for package in self.packages:
            try:
                target_pkg = "curl_cffi==0.15.0" if package == "curl_cffi" else package
                cmd = [python_executable, "-m", "pip", "install", "--upgrade" if package != "curl_cffi" else "--force-reinstall", "--disable-pip-version-check", target_pkg]
                result = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=180,
                    creationflags=creation_flags,
                )
                output_parts = [part.strip() for part in (result.stdout, result.stderr) if part and part.strip()]
                from ...auth.sanitizer import sanitize_log_text
                output = sanitize_log_text("\n".join(output_parts) or "Package installer returned no details.")
                if result.returncode == 0:
                    succeeded += 1
                    self.package_completed.emit(package, True, output)
                else:
                    failed += 1
                    self.package_completed.emit(package, False, output)
            except Exception as error:
                from ...auth.sanitizer import sanitize_log_text
                failed += 1
                self.package_completed.emit(package, False, sanitize_log_text(str(error) or type(error).__name__))
        self.all_completed.emit(succeeded, failed)


class UpdateCheckDialog(QDialog):
    """Dialog showing runtime component versions and update check."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Check for Updates & Dependencies")
        self.resize(600, 400)
        self.setMinimumSize(540, 360)
        self._results = []
        self._row_for_component = {}
        self._update_worker = None
        self._update_failures = []

        self._build_ui()
        self._check_versions()

    def _build_ui(self):
        ft = app_font_tokens()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(14)

        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        self.header_icon_lbl = QLabel(self)
        title_row.addWidget(self.header_icon_lbl)
        title = QLabel("Component & Dependency Status")
        title.setStyleSheet(f"font-size: {ft['pt_lg']}pt; font-weight: bold;")
        title_row.addWidget(title, 1)
        layout.addLayout(title_row)

        self.update_note = QLabel(
            "Updates apply to this project's Python environment. Rebuild GGU_VDOD after updating to include them in the EXE."
        )
        self.update_note.setObjectName("muted")
        self.update_note.setWordWrap(True)
        layout.addWidget(self.update_note)

        self.table = QTableWidget()
        self.table.setColumnCount(5)
        self.table.setHorizontalHeaderLabels(["Component", "Type", "Installed", "Latest", "Status"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table, 1)

        btn_row = QHBoxLayout()
        self.update_btn = QPushButton("Update available components")
        self.update_btn.setObjectName("primary")
        self.update_btn.setEnabled(False)
        self.update_btn.clicked.connect(self._update_available_components)
        btn_row.addWidget(self.update_btn)

        self.refresh_btn = QPushButton("Check again")
        self.refresh_btn.clicked.connect(self._check_versions)
        btn_row.addWidget(self.refresh_btn)

        btn_row.addStretch(1)
        self.close_btn = QPushButton("Close")
        self.close_btn.clicked.connect(self.close)
        btn_row.addWidget(self.close_btn)
        layout.addLayout(btn_row)
        self._apply_theme_styles()

    def _apply_theme_styles(self):
        if getattr(self, "_applying_theme", False):
            return
        self._applying_theme = True
        try:
            active_theme = _active_qt_theme()
            tokens = theme_palette_tokens(active_theme)
            _set_label_themed_icon(self.header_icon_lbl, "update", theme=active_theme, color=tokens["info"], size=20)
            _apply_button_icon(self.update_btn, "update", theme=active_theme, tokens=tokens)
            _apply_button_icon(self.refresh_btn, "update", theme=active_theme, tokens=tokens)
            _apply_button_icon(self.close_btn, "check", theme=active_theme, tokens=tokens)
            _style_dialog_elevated(self, active_theme)
        finally:
            self._applying_theme = False

    def changeEvent(self, event):
        super().changeEvent(event)
        if _is_theme_change_event(event):
            self._apply_theme_styles()

    def _check_versions(self):
        prev = getattr(self, "worker", None)
        if prev is not None and prev.isRunning():
            for sig, slot in (
                (prev.results_ready, self._populate_results),
                (prev.failed, self._on_check_failed),
            ):
                try:
                    sig.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass
            detach_running_worker(prev, grace_ms=0)
        self.refresh_btn.setEnabled(False)
        self.worker = UpdateCheckWorker(self)
        self.worker.results_ready.connect(self._populate_results)
        self.worker.failed.connect(self._on_check_failed)
        self.worker.start()

    def _on_check_failed(self, error_text: str):
        from ...services.errors import classify_error

        details = classify_error(error_text, context="update check")
        self.update_note.setText(
            f"Update check warning [{details.code}]: {details.title} — {details.simple_message} {details.recommendation}"
        )
        self.update_note.setToolTip(details.raw_log)
        self.refresh_btn.setEnabled(True)

    def _populate_results(self, results):
        self._results = list(results)
        self._row_for_component = {}
        self.table.setRowCount(len(results))
        has_check_failures = False
        for row, (name, comp_type, installed, latest, status) in enumerate(results):
            self._row_for_component[name] = row
            self.table.setItem(row, 0, QTableWidgetItem(name))
            self.table.setItem(row, 1, QTableWidgetItem(comp_type))
            self.table.setItem(row, 2, QTableWidgetItem(installed))
            self.table.setItem(row, 3, QTableWidgetItem(latest))
            status_item = QTableWidgetItem(status)
            if str(status).startswith("Check failed"):
                has_check_failures = True
                status_item.setToolTip("PyPI query failed; check network connection or proxy settings.")
            self.table.setItem(row, 4, status_item)
        available = [
            name for name, _kind, _installed, _latest, status in results
            if status == "Update available" and name in UPDATEABLE_PACKAGES and name != "PySide6"
        ]
        self.update_btn.setEnabled(bool(available))
        if available:
            self.update_btn.setText(f"Update {len(available)} available component(s)")
        elif has_check_failures:
            self.update_btn.setText("Update check incomplete")
        else:
            self.update_btn.setText("Everything is up to date")
        self.refresh_btn.setEnabled(True)

    def _update_available_components(self):
        # PySide6 is deliberately excluded: replacing Qt DLLs under the running
        # process can break this session and the next launch. Update it manually
        # and rebuild instead.
        packages = [
            UPDATEABLE_PACKAGES[name]
            for name, _kind, _installed, _latest, status in self._results
            if status == "Update available" and name in UPDATEABLE_PACKAGES and name != "PySide6"
        ]
        if not packages:
            QMessageBox.information(
                self,
                "Update components",
                "Only PySide6 has an update, and it must be updated manually outside the running app "
                "(pip install --upgrade PySide6), followed by a rebuild.",
            )
            return

        answer = QMessageBox.question(
            self,
            "Update components",
            "Update the available Python components now?\n\n"
            "The app will stay open. Rebuild GGU_VDOD afterwards so the updated libraries are bundled into the EXE.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        self.update_btn.setEnabled(False)
        self.refresh_btn.setEnabled(False)
        for name, _kind, _installed, _latest, status in self._results:
            if status == "Update available" and name in UPDATEABLE_PACKAGES:
                row = self._row_for_component.get(name)
                if row is not None:
                    self.table.setItem(row, 4, QTableWidgetItem("Updating..."))

        self._update_failures = []
        prev_upd = getattr(self, "_update_worker", None)
        if prev_upd is not None and prev_upd.isRunning():
            for sig, slot in (
                (prev_upd.package_completed, self._on_package_updated),
                (prev_upd.all_completed, self._on_updates_completed),
            ):
                try:
                    sig.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass
            detach_running_worker(prev_upd, grace_ms=0)
        self._update_worker = PackageUpdateWorker(packages, self)
        self._update_worker.package_completed.connect(self._on_package_updated)
        self._update_worker.all_completed.connect(self._on_updates_completed)
        self._update_worker.start()

    def _on_package_updated(self, package, succeeded, output):
        component = next((name for name, pip_name in UPDATEABLE_PACKAGES.items() if pip_name == package), package)
        row = self._row_for_component.get(component)
        if row is not None:
            status_item = QTableWidgetItem("Updated - rebuild required" if succeeded else "Update failed")
            if output:
                status_item.setToolTip(output)
            self.table.setItem(row, 4, status_item)
        if not succeeded:
            detail_text = output or "Package installer returned no details."
            self._update_failures.append((component, detail_text))
            self.update_note.setText(f"{component}: update failed.\n{detail_text}")
            self.update_note.setToolTip(detail_text)
        elif output:
            self.update_note.setText(f"{component}: updated successfully. {output.splitlines()[-1]}")
            self.update_note.setToolTip(output)

    def _on_updates_completed(self, succeeded, failed):
        self.refresh_btn.setEnabled(True)
        self.update_btn.setEnabled(False)
        if failed > 0 and self._update_failures:
            failure_details = "\n\n".join(
                f"=== {comp} ===\n{err}" for comp, err in self._update_failures
            )
            box = QMessageBox(
                QMessageBox.Icon.Warning,
                "Component updates finished with errors",
                f"Updated: {succeeded}\nFailed: {failed}\n\n"
                "Expand Details below for full pip output.",
                QMessageBox.StandardButton.Ok,
                self,
            )
            box.setDetailedText(failure_details)
            box.exec()
        else:
            QMessageBox.information(
                self,
                "Component updates finished",
                f"Updated: {succeeded}\nFailed: {failed}\n\nRebuild GGU_VDOD to bundle successful updates into the EXE.",
            )
        self._check_versions()

    def _cleanup_workers(self):
        detach_running_worker(getattr(self, "worker", None))
        detach_running_worker(getattr(self, "_update_worker", None))

    def done(self, r):
        self._cleanup_workers()
        super().done(r)

    def closeEvent(self, event):
        self._cleanup_workers()
        super().closeEvent(event)


def _dialog_palette():
    """Live theme colors for dialogs with custom surfaces (never hardcoded)."""
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance()
    colors = theme_palette_tokens(app.property("ggu_theme") if app else None)
    return {
        "window": colors["window_background"],
        "panel": colors["panel_background"],
        "input": colors["input_background"],
        "border": colors["border"],
        "text": colors["text"],
        "muted": colors["muted_text"],
        "accent": colors["accent"],
        "success": colors["success"],
        "warning": colors["warning"],
        "danger": colors["danger"],
        "danger_bg": colors["danger_bg"],
        "danger_border": colors["danger_border"],
        "info": colors["info"],
        "is_light": colors["is_light"],
    }


def _format_bitrate(value) -> str:
    """Format raw bit/s values cleanly into Mbps, kbps, or bps."""
    if value is None or value == "" or value == "—":
        return "—"
    try:
        bps = float(value)
    except (TypeError, ValueError):
        return str(value)
    if bps <= 0:
        return "—"
    if bps >= 1_000_000:
        return f"{bps / 1_000_000:.2f} Mbps"
    if bps >= 1_000:
        return f"{bps / 1_000:.0f} kbps"
    return f"{int(bps)} bps"


class MediaProbeWorker(QThread):
    """Background worker executing ffprobe.exe stream analysis."""
    probe_completed = Signal(dict)
    failed = Signal(str)

    def __init__(self, target_path_or_url: str, parent=None):
        super().__init__(parent)
        self.target = target_path_or_url

    def run(self):
        from ...auth.sanitizer import sanitize_log_text
        from ...services.probe import probe_media_file

        try:
            res = probe_media_file(self.target, timeout=12)
            if not isinstance(res, dict):
                raise RuntimeError("Media probe returned an invalid result.")
            self.probe_completed.emit(res)
        except Exception as err:
            self.failed.emit(sanitize_log_text(str(err) or type(err).__name__))


class DeepMediaInspectorDialog(QDialog):
    """Modern FFprobe Deep Media Inspector Dialog displaying detailed video, audio, and container streams."""

    def __init__(self, target_path_or_url: str, parent=None):
        super().__init__(parent)
        self.target = target_path_or_url
        self.setWindowTitle("FFprobe Deep Media Inspector")
        self.resize(750, 560)
        self.setMinimumSize(640, 440)
        self._raw_json_text = ""
        self._health_state = "analyzing"
        self._last_probe_res = None
        self._last_probe_error = None

        self._build_ui()
        self._start_probe()

    def _build_ui(self):
        from ...services.i18n import t

        ft = app_font_tokens()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)

        # Header Title
        self.hdr_frame = QFrame()
        self.hdr_frame.setObjectName("panel")
        pal = _dialog_palette()
        self.hdr_frame.setStyleSheet(
            f"QFrame#panel {{ background: {pal['panel']};"
            f" border: 1px solid {pal['border']}; border-radius: 8px; }}"
        )
        hdr_layout = QHBoxLayout(self.hdr_frame)
        hdr_layout.setContentsMargins(16, 12, 16, 12)
        hdr_layout.setSpacing(12)

        self.header_icon_lbl = QLabel(self)
        hdr_layout.addWidget(self.header_icon_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        hdr_info = QVBoxLayout()
        self.title_lbl = QLabel("Inspecting Media Stream…", self)
        self.title_lbl.setStyleSheet(f"font-size: {ft['pt_lg']}pt; font-weight: 700; color: {pal['text']}; background: transparent;")
        self.target_lbl = QLabel(os.path.basename(self.target) or self.target, self)
        self.target_lbl.setObjectName("muted")
        self.target_lbl.setStyleSheet("background: transparent;")
        hdr_info.addWidget(self.title_lbl)
        hdr_info.addWidget(self.target_lbl)
        hdr_layout.addLayout(hdr_info, 1)

        self.health_badge = QLabel("ANALYZING…", self)
        self.health_badge.setStyleSheet(
            f"background: {pal['panel']}; color: {pal['muted']}; font-weight: 700;"
            f" border-radius: 4px; padding: 6px 12px; font-size: {ft['pt_sm']}pt;"
        )
        hdr_layout.addWidget(self.health_badge)
        layout.addWidget(self.hdr_frame)

        # Main Tab Widget
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, 1)

        # Tab 1: Overview Summary
        self.summary_tab = QWidget()
        sum_layout = QVBoxLayout(self.summary_tab)
        sum_layout.setContentsMargins(12, 12, 12, 12)

        self.summary_text = QTextEdit()
        self.summary_text.setReadOnly(True)
        sum_layout.addWidget(self.summary_text)
        self.tabs.addTab(self.summary_tab, "Overview")

        # Tab 2: Video Streams Table
        self.video_tab = QWidget()
        vid_layout = QVBoxLayout(self.video_tab)
        vid_layout.setContentsMargins(12, 12, 12, 12)
        self.video_table = QTableWidget()
        self.video_table.setColumnCount(8)
        self.video_table.setHorizontalHeaderLabels(["Index", "Codec", "Profile", "Resolution", "FPS", "Pix Format", "Bitrate", "Aspect Ratio"])
        self.video_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.video_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        vid_layout.addWidget(self.video_table)
        self.tabs.addTab(self.video_tab, "Video Tracks")

        # Tab 3: Audio Streams Table
        self.audio_tab = QWidget()
        aud_layout = QVBoxLayout(self.audio_tab)
        aud_layout.setContentsMargins(12, 12, 12, 12)
        self.audio_table = QTableWidget()
        self.audio_table.setColumnCount(7)
        self.audio_table.setHorizontalHeaderLabels(["Index", "Codec", "Sample Rate", "Channels", "Layout", "Bitrate", "Language"])
        self.audio_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.audio_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        aud_layout.addWidget(self.audio_table)
        self.tabs.addTab(self.audio_tab, "Audio Tracks")

        # Tab 4: Subtitle Streams Table
        self.subtitle_tab = QWidget()
        sub_layout = QVBoxLayout(self.subtitle_tab)
        sub_layout.setContentsMargins(12, 12, 12, 12)
        self.subtitle_table = QTableWidget()
        self.subtitle_table.setColumnCount(3)
        self.subtitle_table.setHorizontalHeaderLabels(["Index", "Codec", "Language"])
        self.subtitle_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.subtitle_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        sub_layout.addWidget(self.subtitle_table)
        self.tabs.addTab(self.subtitle_tab, "Subtitle Tracks")

        # Tab 5: Raw JSON Report
        self.json_tab = QWidget()
        json_layout = QVBoxLayout(self.json_tab)
        json_layout.setContentsMargins(12, 12, 12, 12)
        self.json_edit = QTextEdit()
        self.json_edit.setReadOnly(True)
        json_layout.addWidget(self.json_edit)
        self.tabs.addTab(self.json_tab, "FFprobe JSON")

        # Button Row
        btn_row = QHBoxLayout()
        self.refresh_btn = QPushButton(t("dialogs.refresh", "Refresh"), self)
        self.refresh_btn.setToolTip("Re-run FFprobe inspection for this media target.")
        self.refresh_btn.clicked.connect(self._start_probe)
        btn_row.addWidget(self.refresh_btn)

        self.copy_json_btn = QPushButton("Copy JSON")
        self.copy_json_btn.setToolTip("Copy complete ffprobe JSON report to clipboard.")
        self.copy_json_btn.clicked.connect(self._copy_json)
        self.save_json_btn = QPushButton("Save JSON Report…")
        self.save_json_btn.clicked.connect(self._save_json)
        btn_row.addWidget(self.copy_json_btn)
        btn_row.addWidget(self.save_json_btn)
        btn_row.addStretch(1)

        self.close_btn = QPushButton(t("dialogs.close", "Close"), self)
        self.close_btn.clicked.connect(self.accept)
        btn_row.addWidget(self.close_btn)
        layout.addLayout(btn_row)
        self._apply_theme_styles()

    def _apply_health_badge_style(self, tokens=None, ft=None):
        if not hasattr(self, "health_badge"):
            return
        if tokens is None:
            tokens = theme_palette_tokens(_active_qt_theme())
        if ft is None:
            ft = app_font_tokens()
        state = getattr(self, "_health_state", "analyzing")
        if state == "failed":
            qss = (
                f"background: {tokens['danger_bg']}; color: {tokens['danger']}; border: 1px solid {tokens['danger']};"
                f" font-weight: 700; border-radius: 4px; padding: 6px 12px; font-size: {ft['pt_sm']}pt;"
            )
        elif state == "healthy":
            qss = (
                f"background: {tokens['input_background']}; color: {tokens['success']}; border: 1px solid {tokens['success']};"
                f" font-weight: 700; border-radius: 4px; padding: 6px 12px; font-size: {ft['pt_sm']}pt;"
            )
        elif state == "warning":
            qss = (
                f"background: {tokens['input_background']}; color: {tokens['warning']}; border: 1px solid {tokens['warning']};"
                f" font-weight: 700; border-radius: 4px; padding: 6px 12px; font-size: {ft['pt_sm']}pt;"
            )
        else:
            qss = (
                f"background: {tokens['panel_background']}; color: {tokens['muted']}; font-weight: 700;"
                f" border-radius: 4px; padding: 6px 12px; font-size: {ft['pt_sm']}pt;"
            )
        self.health_badge.setStyleSheet(qss)

    def _apply_theme_styles(self):
        if getattr(self, "_applying_theme", False):
            return
        self._applying_theme = True
        try:
            active_theme = _active_qt_theme()
            tokens = theme_palette_tokens(active_theme)
            ft = app_font_tokens()
            self.hdr_frame.setStyleSheet(
                f"QFrame#panel {{ background: {tokens['panel_background']};"
                f" border: 1px solid {tokens['border']}; border-radius: 8px; }}"
            )
            self.title_lbl.setStyleSheet(
                f"font-size: {ft['pt_lg']}pt; font-weight: 700; color: {tokens['text']}; background: transparent;"
            )
            self._apply_health_badge_style(tokens, ft)
            _set_label_themed_icon(self.header_icon_lbl, "video", theme=active_theme, color=tokens["info"], size=22)
            self.tabs.setTabIcon(0, themed_icon("preview", theme=active_theme, color=tokens["text"], size=16))
            self.tabs.setTabIcon(1, themed_icon("video", theme=active_theme, color=tokens["text"], size=16))
            self.tabs.setTabIcon(2, themed_icon("audio", theme=active_theme, color=tokens["text"], size=16))
            _apply_button_icon(self.refresh_btn, "update", theme=active_theme, tokens=tokens)
            _apply_button_icon(self.copy_json_btn, "copy", theme=active_theme, tokens=tokens)
            _apply_button_icon(self.save_json_btn, "folder", theme=active_theme, tokens=tokens)
            _apply_button_icon(self.close_btn, "check", theme=active_theme, tokens=tokens)
            if self._last_probe_error is not None:
                self._render_probe_failure(self._last_probe_error)
            elif self._last_probe_res is not None:
                self._on_probe_completed(self._last_probe_res)
            _style_dialog_elevated(self, active_theme)
        finally:
            self._applying_theme = False

    def changeEvent(self, event):
        super().changeEvent(event)
        if _is_theme_change_event(event):
            self._apply_theme_styles()

    def _start_probe(self):
        prev = getattr(self, "worker", None)
        if prev is not None and prev.isRunning():
            for sig, slot in (
                (prev.probe_completed, self._on_probe_completed),
                (prev.failed, self._on_probe_failed),
            ):
                try:
                    sig.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass
            detach_running_worker(prev, grace_ms=0)
        ft = app_font_tokens()
        self._raw_json_text = ""
        self._last_probe_res = None
        self._last_probe_error = None
        self._health_state = "analyzing"
        self.title_lbl.setText("Inspecting Media Stream…")
        self.health_badge.setText("ANALYZING…")
        self._apply_health_badge_style(ft=ft)
        if hasattr(self, "refresh_btn"):
            self.refresh_btn.setEnabled(False)
        worker = MediaProbeWorker(self.target, self)
        self.worker = worker
        worker.probe_completed.connect(self._on_probe_completed)
        worker.failed.connect(self._on_probe_failed)
        worker.finished.connect(
            lambda w=worker: (
                self.refresh_btn.setEnabled(True)
                if hasattr(self, "refresh_btn") and getattr(self, "worker", None) is w
                else None
            )
        )
        worker.start()

    def _render_probe_failure(self, error_text: str):
        from ...services.errors import classify_error

        pal = _dialog_palette()
        ft = app_font_tokens()
        family_esc = html.escape(ft["family"])
        err_fg = pal["danger"]
        self._raw_json_text = ""
        if hasattr(self, "refresh_btn"):
            self.refresh_btn.setEnabled(True)

        self._last_probe_error = error_text
        self._last_probe_res = None
        self._health_state = "failed"
        details = classify_error(error_text, context=self.target)
        self.title_lbl.setText(f"Inspection Failed: {details.title}")
        self.health_badge.setText("PROBE FAILED")
        self._apply_health_badge_style(ft=ft)
        title_esc = html.escape(details.title)
        code_esc = html.escape(details.code)
        msg_esc = html.escape(details.simple_message)
        rec_esc = html.escape(details.recommendation)
        raw_esc = html.escape(details.raw_log or "")
        self.summary_text.setHtml(
            f"<div style='font-family: \"{family_esc}\", system-ui, sans-serif; font-size: {ft['pt']}pt; line-height: 1.5; color: {pal['text']};'>"
            f"<p style='color: {err_fg};'><b>[{code_esc}] {title_esc}</b></p>"
            f"<p>{msg_esc}</p>"
            f"<p style='color: {pal['muted']};'><b>Recommended Action:</b> {rec_esc}</p>"
            f"<pre style='white-space: pre-wrap; color: {pal['muted']};'>{raw_esc}</pre>"
            "</div>"
        )

    def _on_probe_failed(self, error_text: str):
        self._render_probe_failure(error_text or "Unexpected probe failure")

    def _on_probe_completed(self, res: dict):
        pal = _dialog_palette()
        ft = app_font_tokens()
        family_esc = html.escape(ft["family"])
        if hasattr(self, "refresh_btn"):
            self.refresh_btn.setEnabled(True)

        if not res.get("success"):
            self._render_probe_failure(str(res.get("error", "Unknown error inspecting media file")))
            return

        self._last_probe_res = res
        self._last_probe_error = None
        self.title_lbl.setText(str(res.get("filename") or os.path.basename(self.target) or "Media Stream Overview"))
        is_healthy = res.get("is_healthy", True)
        if is_healthy:
            self._health_state = "healthy"
            self.health_badge.setText("HEALTHY STREAM")
        else:
            self._health_state = "warning"
            self.health_badge.setText("CHECK REQUIRED")
        self._apply_health_badge_style(ft=ft)

        filename = html.escape(str(res.get("filename", "Media File")))
        format_name = html.escape(str(res.get("format_name", "—")))
        duration_fmt = html.escape(str(res.get("duration_formatted", "—")))
        from ...core.formatting import format_bytes
        size_str = html.escape(format_bytes(int(res.get("size") or 0)) if res.get("size") else "—")
        overall_bitrate = html.escape(_format_bitrate(res.get("overall_bitrate")))

        vid_streams = res.get("video_streams", []) or []
        aud_streams = res.get("audio_streams", []) or []
        sub_streams = res.get("subtitle_streams", []) or []
        chapters_count = int(res.get("chapters_count") or 0)
        sub_summary = ""
        if sub_streams:
            langs = ", ".join(
                html.escape(f"{s.get('codec_name', '?')}/{s.get('language', '—')}")
                for s in sub_streams[:5]
            )
            if len(sub_streams) > 5:
                langs += f", +{len(sub_streams) - 5} more"
            sub_summary = f" ({langs})"

        # Summary Tab HTML
        summary_html = f"""
        <div style="font-family: '{family_esc}', system-ui, sans-serif; font-size: {ft['pt']}pt; line-height: 1.6; color: {pal['text']};">
            <h3 style="margin-top: 0; color: {pal['text']};">Media Container Overview</h3>
            <table style="width: 100%; border-collapse: collapse; color: {pal['text']};">
                <tr><td style="padding: 4px 0; width: 150px; color: {pal['muted']};"><b>File Name:</b></td><td>{filename}</td></tr>
                <tr><td style="padding: 4px 0; color: {pal['muted']};"><b>Format Container:</b></td><td>{format_name}</td></tr>
                <tr><td style="padding: 4px 0; color: {pal['muted']};"><b>Duration:</b></td><td>{duration_fmt}</td></tr>
                <tr><td style="padding: 4px 0; color: {pal['muted']};"><b>File Size:</b></td><td>{size_str}</td></tr>
                <tr><td style="padding: 4px 0; color: {pal['muted']};"><b>Overall Bitrate:</b></td><td>{overall_bitrate}</td></tr>
                <tr><td style="padding: 4px 0; color: {pal['muted']};"><b>Video Streams:</b></td><td>{len(vid_streams)} track(s)</td></tr>
                <tr><td style="padding: 4px 0; color: {pal['muted']};"><b>Audio Streams:</b></td><td>{len(aud_streams)} track(s)</td></tr>
                <tr><td style="padding: 4px 0; color: {pal['muted']};"><b>Subtitle Streams:</b></td><td>{len(sub_streams)} track(s){sub_summary}</td></tr>
                <tr><td style="padding: 4px 0; color: {pal['muted']};"><b>Chapters:</b></td><td>{chapters_count}</td></tr>
            </table>
        </div>
        """
        self.summary_text.setHtml(summary_html)

        # Video Table
        self.video_table.setRowCount(len(vid_streams))
        for row, v in enumerate(vid_streams):
            self.video_table.setItem(row, 0, QTableWidgetItem(str(v.get("index", row))))
            self.video_table.setItem(row, 1, QTableWidgetItem(str(v.get("codec_name", "?"))))
            self.video_table.setItem(row, 2, QTableWidgetItem(str(v.get("profile", "—"))))
            self.video_table.setItem(row, 3, QTableWidgetItem(str(v.get("resolution", "—"))))
            self.video_table.setItem(row, 4, QTableWidgetItem(str(v.get("fps", "—"))))
            self.video_table.setItem(row, 5, QTableWidgetItem(str(v.get("pix_fmt", "—"))))
            self.video_table.setItem(row, 6, QTableWidgetItem(_format_bitrate(v.get("bit_rate"))))
            self.video_table.setItem(row, 7, QTableWidgetItem(str(v.get("aspect_ratio", "—"))))

        # Audio Table
        self.audio_table.setRowCount(len(aud_streams))
        for row, a in enumerate(aud_streams):
            self.audio_table.setItem(row, 0, QTableWidgetItem(str(a.get("index", row))))
            self.audio_table.setItem(row, 1, QTableWidgetItem(str(a.get("codec_name", "?"))))
            self.audio_table.setItem(row, 2, QTableWidgetItem(str(a.get("sample_rate", "—"))))
            self.audio_table.setItem(row, 3, QTableWidgetItem(str(a.get("channels", "—"))))
            self.audio_table.setItem(row, 4, QTableWidgetItem(str(a.get("channel_layout", "—"))))
            self.audio_table.setItem(row, 5, QTableWidgetItem(_format_bitrate(a.get("bit_rate"))))
            self.audio_table.setItem(row, 6, QTableWidgetItem(str(a.get("language", "—"))))

        # Subtitle Table
        self.subtitle_table.setRowCount(len(sub_streams))
        for row, s in enumerate(sub_streams):
            self.subtitle_table.setItem(row, 0, QTableWidgetItem(str(s.get("index", row))))
            self.subtitle_table.setItem(row, 1, QTableWidgetItem(str(s.get("codec_name", "?"))))
            self.subtitle_table.setItem(row, 2, QTableWidgetItem(str(s.get("language", "—"))))

        # Raw JSON Tab
        raw_obj = res.get("raw_json")
        self._raw_json_text = json.dumps(raw_obj, indent=2) if raw_obj else ""
        self.json_edit.setPlainText(self._raw_json_text)

    def _copy_json(self):
        if not self._raw_json_text.strip():
            QMessageBox.warning(self, "No Report Data", "No FFprobe JSON report data is available to copy.")
            return
        win = self.window() if hasattr(self, "window") else None
        if hasattr(win, "suppress_clipboard_watcher"):
            win.suppress_clipboard_watcher()
        elif hasattr(self.parent(), "suppress_clipboard_watcher"):
            self.parent().suppress_clipboard_watcher()
        QApplication.clipboard().setText(self._raw_json_text)
        QMessageBox.information(self, "Copied", "FFprobe JSON report copied to clipboard.")

    def _save_json(self):
        if not self._raw_json_text.strip():
            QMessageBox.warning(self, "No Report Data", "No FFprobe JSON report data is available to save.")
            return
        save_path, _ = QFileDialog.getSaveFileName(self, "Save FFprobe Report", f"{os.path.basename(self.target)}_probe.json", "JSON files (*.json)")
        if save_path:
            try:
                parent_dir = os.path.dirname(save_path)
                if parent_dir:
                    os.makedirs(parent_dir, exist_ok=True)
                with open(save_path, "w", encoding="utf-8") as f:
                    f.write(self._raw_json_text)
                QMessageBox.information(self, "Saved", f"FFprobe report saved to:\n{save_path}")
            except Exception as err:
                from ...services.errors import classify_error
                details = classify_error(err, context=save_path)
                QMessageBox.critical(
                    self,
                    details.title,
                    f"[{details.code}] {details.simple_message}\n\n{details.recommendation}\n\n{details.raw_log}",
                )

    def _cleanup_workers(self):
        detach_running_worker(getattr(self, "worker", None))

    def done(self, r):
        self._cleanup_workers()
        super().done(r)

    def closeEvent(self, event):
        self._cleanup_workers()
        super().closeEvent(event)


class AboutDialog(QDialog):
    """Detailed About Dialog displaying App Info, Developer details (XerumGG), License, and Key Use Cases."""

    def __init__(self, parent=None):
        super().__init__(parent)
        from ...services.i18n import t

        self.setWindowTitle(t("menu.about_app", "About AMEBA Studio"))
        self.resize(650, 520)
        self._applying_theme = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(14)

        self.hdr_frame = QFrame(self)
        self.hdr_frame.setObjectName("panel")
        hdr_layout = QHBoxLayout(self.hdr_frame)
        hdr_layout.setContentsMargins(18, 14, 18, 14)
        hdr_layout.setSpacing(16)

        self.logo_label = QLabel(self)
        self.logo_label.setFixedSize(64, 64)
        self.logo_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        hdr_layout.addWidget(self.logo_label, 0, Qt.AlignmentFlag.AlignVCenter)

        info_layout = QVBoxLayout()
        info_layout.setSpacing(4)
        self.title_label = QLabel(APP_NAME, self)
        self.sub_label = QLabel(f"Developer: XerumGG\n{DEVELOPMENT_BUILD_LABEL} | Version: {PACKAGE_VERSION}", self)
        info_layout.addWidget(self.title_label)
        info_layout.addWidget(self.sub_label)
        hdr_layout.addLayout(info_layout, 1)
        layout.addWidget(self.hdr_frame)

        self.text_edit = QTextEdit(self)
        self.text_edit.setReadOnly(True)
        layout.addWidget(self.text_edit, 1)

        btn_box = QHBoxLayout()
        btn_box.addStretch(1)
        self.close_btn = QPushButton(t("dialogs.close", "Close"), self)
        self.close_btn.clicked.connect(self.accept)
        btn_box.addWidget(self.close_btn)
        layout.addLayout(btn_box)

        self._apply_theme_styles()

    @staticmethod
    def _build_about_html(tokens: dict, ft: dict) -> str:
        from ...services.i18n import t

        family_esc = html.escape(ft["family"])
        return f"""
        <div style="font-family: '{family_esc}', system-ui, sans-serif; font-size: {ft['pt']}pt; line-height: 1.6; color: {tokens['text']};">
            <h3 style="color: {tokens['text']}; margin-top: 0;">{t('about.summary_header', 'Application Summary')}</h3>
            <p><b>{APP_NAME}</b> {t('about.summary_body', 'is a high-performance desktop media downloader, batch queue processor, and local converter designed for video/audio streams, HLS/DASH fragments, and playlists.')}</p>
            
            <h3 style="color: {tokens['text']};">{t('about.dev_header', 'Developer & License Details')}</h3>
            <ul style="padding-left: 20px;">
                <li><b>Developer / Maintainer:</b> XerumGG</li>
                <li><b>License:</b> MIT License (Open Source Software)</li>
                <li><b>UI Framework:</b> PySide6 (Qt 6 for Python)</li>
                <li><b>Core Downloader & Muxer:</b> yt-dlp, curl_cffi, FFmpeg, & FFprobe</li>
            </ul>

            <h3 style="color: {tokens['text']};">{t('about.cap_header', 'Key Capabilities & Use Cases')}</h3>
            <ol style="padding-left: 20px;">
                <li><b>{t('about.cap1_title', 'High-Res Downloads & Transcoding:')}</b> {t('about.cap1_body', 'Bulk download 4K/2K/1080p videos or convert audio to MP3, WAV, FLAC, AAC, OPUS, and M4A.')}</li>
                <li><b>{t('about.cap2_title', 'Cloudflare Anti-Bot Impersonation:')}</b> {t('about.cap2_body', 'Uses native TLS Chrome browser impersonation to bypass HTTP 403 Cloudflare challenges.')}</li>
                <li><b>{t('about.cap3_title', 'DPAPI Encrypted Account Sessions:')}</b> {t('about.cap3_body', 'Saves domain credentials and tokens securely under Windows DPAPI encryption.')}</li>
                <li><b>{t('about.cap4_title', 'Age Verification & Local Test Inbox:')}</b> {t('about.cap4_body', 'Automatically detects 18+ age restrictions and integrates with local Mailpit (127.0.0.1:8025) for signups.')}</li>
                <li><b>{t('about.cap5_title', 'Automatic Component Update Check:')}</b> {t('about.cap5_body', 'Periodically verifies installed versions of yt-dlp, PySide6, Pillow, PyInstaller, curl_cffi, FFmpeg, and FFprobe.')}</li>
            </ol>
        </div>
        """

    def _apply_theme_styles(self):
        if self._applying_theme:
            return
        self._applying_theme = True
        try:
            active_theme = _active_qt_theme()
            tokens = theme_palette_tokens(active_theme)
            ft = app_font_tokens()
            self.setWindowIcon(app_window_icon(active_theme))
            dpr = max(1.0, float(self.devicePixelRatioF())) if hasattr(self, "devicePixelRatioF") else 1.0
            self.logo_label.setPixmap(app_logo_pixmap(64, theme=active_theme, dpr=dpr))
            self.logo_label.setStyleSheet("background: transparent; border: none;")
            self.hdr_frame.setStyleSheet(
                f"QFrame#panel {{ background: {tokens['panel_background']};"
                f" border: 1px solid {tokens['border']}; border-radius: 8px; }}"
            )
            self.title_label.setStyleSheet(
                f"font-size: {ft['pt_xl']}pt; font-weight: 700; color: {tokens['accent']}; background: transparent;"
            )
            self.sub_label.setStyleSheet(
                f"font-size: {ft['pt_md']}pt; color: {tokens['text']}; margin-top: 4px; font-weight: 500; background: transparent;"
            )
            self.text_edit.setHtml(self._build_about_html(tokens, ft))
            _apply_button_icon(self.close_btn, "check", theme=active_theme, tokens=tokens)
            _style_dialog_elevated(self, active_theme)
        finally:
            self._applying_theme = False

    def changeEvent(self, event):
        super().changeEvent(event)
        if _is_theme_change_event(event):
            self._apply_theme_styles()


class HelpCenterDialog(QDialog):
    """Modern Help Center & User Guide Dialog."""

    @staticmethod
    def _doc_palette():
        """Live theme colors so help surfaces follow every theme incl. light ones."""
        from PySide6.QtWidgets import QApplication
        from .theme import normalize_theme
        app = QApplication.instance()
        colors = normalize_theme(app.property("ggu_theme") if app else None)
        return {
            "window": colors["window_background"],
            "panel": colors["panel_background"],
            "input": colors["input_background"],
            "border": colors["border"],
            "text": colors["text"],
            "muted": colors["muted_text"],
            "accent": colors["accent"],
        }

    def __init__(self, parent=None):
        super().__init__(parent)
        from ...services.i18n import t

        self.setWindowTitle(t("help.center_title", "AMEBA Studio Help Center & Quick Guide"))
        self.resize(780, 580)
        self.setMinimumSize(700, 500)
        self._doc = self._doc_palette()
        ft = app_font_tokens()
        self._ft = ft

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(14)

        # Header Title Banner
        self.hdr_box = QFrame()
        self.hdr_box.setObjectName("panel")
        self.hdr_box.setStyleSheet(
            f"QFrame#panel {{ background: {self._doc['panel']};"
            f" border: 1px solid {self._doc['border']}; border-radius: 8px; }}"
        )
        hdr_layout = QHBoxLayout(self.hdr_box)
        hdr_layout.setContentsMargins(16, 12, 16, 12)
        hdr_layout.setSpacing(12)

        self.header_icon_lbl = QLabel(self)
        hdr_layout.addWidget(self.header_icon_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        hdr_text = QVBoxLayout()
        hdr_text.setSpacing(2)
        self.title_lbl = QLabel(t("help.doc_header", f"{APP_NAME} Documentation & User Guide"), self)
        self.title_lbl.setStyleSheet(f"font-size: {ft['pt_lg']}pt; font-weight: 700; color: {self._doc['text']}; background: transparent;")
        self.subtitle_lbl = QLabel(t("help.doc_subtitle", "Reference guide for account sessions, local mailpit testing, media downloads, and conversion options."), self)
        self.subtitle_lbl.setStyleSheet(f"font-size: {ft['pt_sm']}pt; color: {self._doc['muted']}; margin-top: 2px; background: transparent;")
        self.subtitle_lbl.setWordWrap(True)
        hdr_text.addWidget(self.title_lbl)
        hdr_text.addWidget(self.subtitle_lbl)
        hdr_layout.addLayout(hdr_text, 1)
        layout.addWidget(self.hdr_box)

        # Main Help Tab Widget
        from PySide6.QtWidgets import QTabWidget

        self.tabs = QTabWidget(self)
        self.tabs.setStyleSheet(f"""
            QTabWidget::pane {{ border: 1px solid {self._doc['border']}; border-radius: 8px; background: {self._doc['window']}; }}
            QTabBar::tab {{
                background: {self._doc['panel']}; color: {self._doc['muted']}; border: 1px solid {self._doc['border']};
                padding: 9px 18px; font-size: {ft['pt_sm']}pt; font-weight: 600; border-top-left-radius: 6px; border-top-right-radius: 6px;
                margin-right: 4px;
            }}
            QTabBar::tab:selected {{ background: {self._doc['input']}; color: {self._doc['text']}; border-bottom: 2px solid {self._doc['accent']}; font-weight: 700; }}
            QTabBar::tab:hover {{ color: {self._doc['text']}; background: {self._doc['input']}; }}
        """)

        # Tab 1: Account Sessions & Local Test Inbox (Extreme Top / First Tab!)
        self._help_tab_renderers = []
        self.tabs.addTab(
            self._build_account_mailpit_tab(),
            _escape_qt_amp(t("help.tab_account", "Account Sessions & Local Inbox")),
        )
        # Tab 2: How to Download Media
        self.tabs.addTab(
            self._build_download_tab(),
            _escape_qt_amp(t("help.tab_download", "Downloading Media")),
        )
        # Tab 3: Complex Conversion Options
        self.tabs.addTab(
            self._build_complex_tab(),
            _escape_qt_amp(t("help.tab_complex", "Complex Options Guide")),
        )
        # Tab 4: Shortcuts
        self.tabs.addTab(
            self._build_shortcuts_tab(),
            _escape_qt_amp(t("help.tab_shortcuts", "Keyboard Shortcuts")),
        )

        layout.addWidget(self.tabs, 1)

        # Action bar
        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.close_btn = QPushButton(_escape_qt_amp(t("dialogs.close", "Close Help")), self)
        self.close_btn.setMinimumWidth(110)
        self.close_btn.setMinimumHeight(34)
        self.close_btn.clicked.connect(self.close)
        btn_row.addWidget(self.close_btn)
        layout.addLayout(btn_row)
        self._apply_theme_styles()

    def _apply_theme_styles(self):
        if getattr(self, "_applying_theme", False):
            return
        self._applying_theme = True
        try:
            active_theme = _active_qt_theme()
            tokens = theme_palette_tokens(active_theme)
            self._doc = self._doc_palette()
            ft = app_font_tokens()
            self._ft = ft
            self.setWindowIcon(app_window_icon(active_theme))
            self.hdr_box.setStyleSheet(
                f"QFrame#panel {{ background: {tokens['bg_card']};"
                f" border: 1px solid {tokens['border_strong']}; border-radius: 8px; }}"
            )
            self.title_lbl.setStyleSheet(
                f"font-size: {ft['pt_lg']}pt; font-weight: 700; color: {tokens['text']}; background: transparent;"
            )
            self.subtitle_lbl.setStyleSheet(
                f"font-size: {ft['pt_sm']}pt; color: {tokens['muted']}; margin-top: 2px; background: transparent;"
            )
            self.tabs.setStyleSheet(f"""
                QTabWidget::pane {{ border: 1px solid {tokens['border']}; border-radius: 8px; background: {tokens['bg_canvas']}; }}
                QTabBar::tab {{
                    background: {tokens['bg_card']}; color: {tokens['muted']}; border: 1px solid {tokens['border']};
                    padding: 9px 18px; font-size: {ft['pt_sm']}pt; font-weight: 600; border-top-left-radius: 6px; border-top-right-radius: 6px;
                    margin-right: 4px;
                }}
                QTabBar::tab:selected {{ background: {tokens['bg_input']}; color: {tokens['text']}; border-bottom: 2px solid {tokens['accent']}; font-weight: 700; }}
                QTabBar::tab:hover {{ color: {tokens['text']}; background: {tokens['bg_input']}; }}
            """)
            _set_label_themed_icon(self.header_icon_lbl, "help", theme=active_theme, color=tokens["info"], size=22)
            _apply_button_icon(self.close_btn, "check", theme=active_theme, tokens=tokens)
            for browser, render_fn in getattr(self, "_help_tab_renderers", ()):
                render_fn(browser)
            _style_dialog_elevated(self, active_theme)
        finally:
            self._applying_theme = False

    def changeEvent(self, event):
        super().changeEvent(event)
        if _is_theme_change_event(event):
            self._apply_theme_styles()

    def _build_account_mailpit_tab(self) -> QWidget:
        from PySide6.QtWidgets import QTextBrowser

        browser = QTextBrowser(self)
        browser.setOpenExternalLinks(True)
        self._render_account_mailpit_tab(browser)
        self._help_tab_renderers.append((browser, self._render_account_mailpit_tab))
        return browser

    def _render_account_mailpit_tab(self, browser) -> None:
        from ...auth.mailpit import DEFAULT_TEST_DOMAIN_ALLOWLIST

        d = self._doc
        ft = self._ft
        family_esc = html.escape(ft["family"])
        browser.setStyleSheet(
            f"QTextBrowser {{ background: {d['window']}; color: {d['text']};"
            f" border: none; padding: 16px; font-size: {ft['pt']}pt; line-height: 1.6; }}"
        )
        allowlist_codes = ", ".join(f"<code>{html.escape(dom)}</code>" for dom in DEFAULT_TEST_DOMAIN_ALLOWLIST)

        doc_html = f"""
        <div style="font-family: '{family_esc}', system-ui, sans-serif; font-size: {ft['pt']}pt; line-height: 1.6;">
            <div style="background: {d['panel']}; border: 1px solid {d['accent']}; border-radius: 8px; padding: 16px; margin-bottom: 18px;">
                <h3 style="margin-top: 0; color: {d['accent']}; font-size: {ft['pt_lg']}pt;">1. Account Sessions & Local Test Inbox Guide</h3>
                <p style="color: {d['muted']}; font-size: {ft['pt_sm']}pt; margin-top: -6px;"><i>Example Targets: Protected media platforms (e.g. <b>example.com</b> or <b>staging.local</b>)</i></p>

                <h4 style="color: {d['text']}; margin-bottom: 6px; font-size: {ft['pt_md']}pt;">B. Authentication Options for Age-Restricted Sites</h4>
                <ul style="margin-top: 4px; padding-left: 20px;">
                    <li><b>Option 1 (Auto-Import Browser Cookies):</b> Imports active session cookies from Chrome, Firefox, Edge, Brave, Vivaldi, etc., to bypass age verification gates automatically.</li>
                    <li><b>Option 2 (Account Sessions Tab):</b> Registers stored account credentials (username/password/token) under DPAPI encryption for the domain.</li>
                    <li><b>Option 3 (Local Test Inbox Mailpit):</b> Opens local email capture dashboard on <code>127.0.0.1:8025</code> for staging account signups.</li>
                    <li><b>Option 4 (Continue without sign-in):</b> Sets native <code>age_limit: 99</code> bypass flags in yt-dlp to extract public age-restricted streams without login.</li>
                </ul>
            </div>

            <div style="background: {d['panel']}; border: 1px solid {d['border']}; border-radius: 8px; padding: 16px; margin-bottom: 18px;">
                <h3 style="margin-top: 0; color: {d['text']}; font-size: {ft['pt_lg']}pt;">2. Elaborate Local Mailpit Test Inbox Guide</h3>
                <p style="color: {d['muted']}; font-size: {ft['pt_sm']}pt; margin-top: -6px;"><i>Complete walkthrough for testing local registration & email verification workflows</i></p>

                <h4 style="color: {d['text']}; margin-bottom: 6px; font-size: {ft['pt_md']}pt;">What is Mailpit?</h4>
                <p style="color: {d['text']}; margin-top: 4px;">Mailpit is a lightweight, zero-dependency local email capture server running directly inside GGU_VDOD on <code>127.0.0.1:8025</code>. It intercepts all outgoing emails sent to local staging domains ({allowlist_codes}) without sending real messages over the internet.</p>

                <h4 style="color: {d['text']}; margin-bottom: 6px; font-size: {ft['pt_md']}pt;">Step-by-Step Mailpit Workflow</h4>
                <ol style="margin-top: 4px; padding-left: 20px;">
                    <li><b>Open Local Inbox:</b> Switch to the <b>Local Test Inbox (Mailpit)</b> tab at the top of GGU_VDOD or click <i>Open Mailpit Web UI (127.0.0.1:8025)</i> to launch the web dashboard in Chrome, Firefox, or Edge.</li>
                    <li><b>Trigger Signup / Verification Email:</b> On your staging platform (e.g. <code>staging.local</code> or <code>app.test</code>), register a new test user account or trigger a password reset email.</li>
                    <li><b>Instant Email Capture:</b> The email is captured in-memory by GGU_VDOD's Mailpit server on port 8025. It appears instantly in the live inbox table.</li>
                    <li><b>One-Click Verification Link:</b> Select a captured message row and click <b>Open Verification Link in Browser</b>. GGU_VDOD automatically extracts verification links (e.g. <code>https://staging.local/verify?token=...</code>) for immediate confirmation!</li>
                    <li><b>Clear Mailbox:</b> Click <b>Clear Test Mailbox</b> at any time to purge captured test messages.</li>
                </ol>

                <h4 style="color: {d['text']}; margin-bottom: 6px; font-size: {ft['pt_md']}pt;">Mailpit Technical Details & Port Specs</h4>
                <ul style="margin-top: 4px; padding-left: 20px;">
                    <li><b>Web Dashboard URL:</b> <code>http://127.0.0.1:8025/</code> or <code>http://localhost:8025/</code></li>
                    <li><b>REST API Endpoint:</b> <code>http://127.0.0.1:8025/api/v1/messages</code></li>
                    <li><b>Supported Domains:</b> {allowlist_codes}</li>
                    <li><b>Automatic Fallback:</b> If an external Mailpit binary is not running, GGU_VDOD automatically launches its built-in in-memory Mailpit server fallback on port 8025.</li>
                </ul>
            </div>
        </div>
        """
        browser.setHtml(doc_html)

    def _build_download_tab(self) -> QWidget:
        from PySide6.QtWidgets import QTextBrowser
        browser = QTextBrowser(self)
        self._render_download_tab(browser)
        self._help_tab_renderers.append((browser, self._render_download_tab))
        return browser

    def _render_download_tab(self, browser) -> None:
        d = self._doc
        ft = self._ft
        family_esc = html.escape(ft["family"])
        browser.setStyleSheet(
            f"QTextBrowser {{ background: {d['window']}; color: {d['text']};"
            f" border: none; padding: 16px; font-size: {ft['pt']}pt; line-height: 1.6; }}"
        )
        doc_html = f"""
        <div style="font-family: '{family_esc}', system-ui, sans-serif; font-size: {ft['pt']}pt;">
            <h3 style="color: {d['text']}; margin-top: 0; font-size: {ft['pt_lg']}pt;">2. How to Download Media</h3>
            <ol style="padding-left: 20px;">
                <li>Paste video or audio links into the main URL text box (one link per line).</li>
                <li>Select media format: <b>Video</b> or <b>Audio only</b>.</li>
                <li>Choose target resolution (2160p 4K, 1080p, 720p, 480p) or audio quality (320k, 256k, FLAC, WAV).</li>
                <li>Select destination folder under <b>Save to:</b>.</li>
                <li>Click <b>Download</b> to begin parallel downloading.</li>
            </ol>
        </div>
        """
        browser.setHtml(doc_html)

    def _build_complex_tab(self) -> QWidget:
        from PySide6.QtWidgets import QTextBrowser
        browser = QTextBrowser(self)
        self._render_complex_tab(browser)
        self._help_tab_renderers.append((browser, self._render_complex_tab))
        return browser

    def _render_complex_tab(self, browser) -> None:
        d = self._doc
        ft = self._ft
        family_esc = html.escape(ft["family"])
        browser.setStyleSheet(
            f"QTextBrowser {{ background: {d['window']}; color: {d['text']};"
            f" border: none; padding: 16px; font-size: {ft['pt']}pt; line-height: 1.6; }}"
        )
        doc_html = f"""
        <div style="font-family: '{family_esc}', system-ui, sans-serif; font-size: {ft['pt']}pt;">
            <h3 style="color: {d['text']}; margin-top: 0; font-size: {ft['pt_lg']}pt;">3. Complex Conversion & Advanced Options</h3>
            <ul style="padding-left: 20px;">
                <li><b>Expand [+] Button:</b> Located on the <i>Complex & Advanced Conversion Options</i> section header to reveal granular FFmpeg controls.</li>
                <li><b>FFmpeg Location:</b> Custom path to <code>ffmpeg.exe</code> binary for local re-encoding and audio extraction.</li>
                <li><b>Browser Cookies:</b> Import authenticated cookies directly from Chrome, Firefox, Edge, or Brave.</li>
                <li><b>Proxy Settings:</b> Route network traffic through HTTP, HTTPS, or SOCKS5 proxies.</li>
                <li><b>Video Codec & Bitrate:</b> Select H.264, HEVC (H.265), VP9, AV1, or ProRes with custom bitrates.</li>
                <li><b>Resolution Scaling & FPS:</b> Force aspect-ratio safe resolution overrides and frame rates (e.g. 60 FPS).</li>
                <li><b>Audio Sampling & Channels:</b> Override audio frequency (44100 Hz, 48000 Hz) and channel layouts (Mono, Stereo).</li>
            </ul>
        </div>
        """
        browser.setHtml(doc_html)

    def _build_shortcuts_tab(self) -> QWidget:
        from PySide6.QtWidgets import QTextBrowser
        browser = QTextBrowser(self)
        self._render_shortcuts_tab(browser)
        self._help_tab_renderers.append((browser, self._render_shortcuts_tab))
        return browser

    def _render_shortcuts_tab(self, browser) -> None:
        d = self._doc
        ft = self._ft
        family_esc = html.escape(ft["family"])
        browser.setStyleSheet(
            f"QTextBrowser {{ background: {d['window']}; color: {d['text']};"
            f" border: none; padding: 16px; font-size: {ft['pt']}pt; line-height: 1.6; }}"
        )
        doc_html = f"""
        <div style="font-family: '{family_esc}', system-ui, sans-serif; font-size: {ft['pt']}pt;">
            <h3 style="color: {d['text']}; margin-top: 0; font-size: {ft['pt_lg']}pt;">4. Keyboard & Mouse Shortcuts</h3>
            <table style="width: 100%; border-collapse: collapse; margin-top: 10px;">
                <tr style="border-bottom: 1px solid {d['border']}; text-align: left;">
                    <th style="padding: 8px; color: {d['muted']};">Shortcut</th>
                    <th style="padding: 8px; color: {d['muted']};">Action</th>
                </tr>
                <tr style="border-bottom: 1px solid {d['border']};">
                    <td style="padding: 8px; font-family: monospace; color: {d['accent']};">Ctrl + + / Ctrl + -</td>
                    <td style="padding: 8px;">Zoom interface in or out uniformly</td>
                </tr>
                <tr style="border-bottom: 1px solid {d['border']};">
                    <td style="padding: 8px; font-family: monospace; color: {d['accent']};">Ctrl + 0</td>
                    <td style="padding: 8px;">Reset zoom to 100% baseline</td>
                </tr>
                <tr style="border-bottom: 1px solid {d['border']};">
                    <td style="padding: 8px; font-family: monospace; color: {d['accent']};">Ctrl + Mouse Wheel</td>
                    <td style="padding: 8px;">Dynamic zoom scaling</td>
                </tr>
                <tr style="border-bottom: 1px solid {d['border']};">
                    <td style="padding: 8px; font-family: monospace; color: {d['accent']};">Ctrl + N</td>
                    <td style="padding: 8px;">Clear text area and prepare new link list</td>
                </tr>
                <tr style="border-bottom: 1px solid {d['border']};">
                    <td style="padding: 8px; font-family: monospace; color: {d['accent']};">Ctrl + H</td>
                    <td style="padding: 8px;">Open Link History dialog</td>
                </tr>
            </table>
        </div>
        """
        browser.setHtml(doc_html)


class LinkHistoryDialog(QDialog):
    """Dialog showing history of past media links with retry and open actions."""

    def __init__(self, parent=None):
        super().__init__(parent)
        from ...services.i18n import t

        self.setWindowTitle(t("history.title", "Link History"))
        self.resize(880, 520)
        self._build_ui()
        self._load_data()

    def _build_ui(self):
        from ...services.i18n import t

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)

        hdr = QHBoxLayout()
        hdr.setSpacing(8)
        self.header_icon_lbl = QLabel(self)
        hdr.addWidget(self.header_icon_lbl)
        hdr.addWidget(QLabel(t("history.title", "Media Download History")))
        hdr.addStretch(1)
        self.clear_btn = QPushButton(t("history.clear_btn", "Clear History"))
        self.clear_btn.clicked.connect(self._clear_history)
        hdr.addWidget(self.clear_btn)
        layout.addLayout(hdr)

        self.table = QTableWidget()
        self.table.setColumnCount(4)
        self.table.setHorizontalHeaderLabels(["Title / URL", "Status", "Format", "Date"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        layout.addWidget(self.table, 1)

        btn_row = QHBoxLayout()

        self.copy_btn = QPushButton("Copy URL")
        self.copy_btn.clicked.connect(self._copy_selected)
        btn_row.addWidget(self.copy_btn)

        self.open_file_btn = QPushButton("Open File")
        self.open_file_btn.clicked.connect(self._open_selected_file)
        btn_row.addWidget(self.open_file_btn)

        self.open_folder_btn = QPushButton(t("history.open_folder", "Open Folder"))
        self.open_folder_btn.clicked.connect(self._open_selected_folder)
        btn_row.addWidget(self.open_folder_btn)

        self.retry_sel_btn = QPushButton(t("history.retry_selected", "Retry Selected"))
        self.retry_sel_btn.setObjectName("primary")
        self.retry_sel_btn.clicked.connect(lambda: self._retry_to_queue(only_failed=False))
        btn_row.addWidget(self.retry_sel_btn)

        self.retry_failed_btn = QPushButton(t("history.retry_failed", "Retry All Failed"))
        self.retry_failed_btn.setObjectName("primary")
        self.retry_failed_btn.clicked.connect(lambda: self._retry_to_queue(only_failed=True))
        btn_row.addWidget(self.retry_failed_btn)

        self.retry_cancelled_btn = QPushButton(t("history.retry_cancelled", "Retry Cancelled"))
        self.retry_cancelled_btn.clicked.connect(lambda: self._retry_to_queue(only_failed=False, only_cancelled=True))
        btn_row.addWidget(self.retry_cancelled_btn)

        btn_row.addStretch(1)
        self.close_btn = QPushButton(t("dialogs.close", "Close"))
        self.close_btn.clicked.connect(self.close)
        btn_row.addWidget(self.close_btn)
        layout.addLayout(btn_row)
        self._apply_theme_styles()

    def _apply_theme_styles(self):
        if getattr(self, "_applying_theme", False):
            return
        self._applying_theme = True
        try:
            active_theme = _active_qt_theme()
            tokens = theme_palette_tokens(active_theme)
            _set_label_themed_icon(self.header_icon_lbl, "history", theme=active_theme, color=tokens["info"], size=20)
            _apply_button_icon(self.clear_btn, "trash", theme=active_theme, tokens=tokens, color=tokens["warning"])
            _apply_button_icon(self.copy_btn, "copy", theme=active_theme, tokens=tokens)
            _apply_button_icon(self.open_file_btn, "preview", theme=active_theme, tokens=tokens)
            _apply_button_icon(self.open_folder_btn, "folder", theme=active_theme, tokens=tokens)
            _apply_button_icon(self.retry_sel_btn, "download", theme=active_theme, tokens=tokens)
            _apply_button_icon(self.retry_failed_btn, "download", theme=active_theme, tokens=tokens)
            _apply_button_icon(self.retry_cancelled_btn, "history", theme=active_theme, tokens=tokens)
            _apply_button_icon(self.close_btn, "check", theme=active_theme, tokens=tokens)
            self._refresh_status_colors(tokens)
            _style_dialog_elevated(self, active_theme)
        finally:
            self._applying_theme = False

    def _refresh_status_colors(self, tokens: dict | None = None):
        if not hasattr(self, "table"):
            return
        resolved = tokens if tokens is not None else theme_palette_tokens(_active_qt_theme())
        failed_color = QColor(resolved["danger"])
        cancelled_color = QColor(resolved["warning"])
        completed_color = QColor(resolved["success"])
        default_color = QColor(resolved["text"])
        for row in range(self.table.rowCount()):
            status_item = self.table.item(row, 1)
            if status_item is None:
                continue
            status_text = status_item.text()
            if self._is_cancelled_status(status_text):
                status_item.setForeground(cancelled_color)
            elif self._is_failed_status(status_text):
                status_item.setForeground(failed_color)
            elif status_text == "Completed":
                status_item.setForeground(completed_color)
            else:
                status_item.setForeground(default_color)

    def changeEvent(self, event):
        super().changeEvent(event)
        if _is_theme_change_event(event):
            self._apply_theme_styles()

    def _load_data(self):
        from ...config.store import load_history
        history = load_history()
        pal = _dialog_palette()
        failed_color = QColor(pal["danger"])
        cancelled_color = QColor(pal["warning"])
        completed_color = QColor(pal["success"])

        self.table.setRowCount(len(history))
        for row, item in enumerate(history):
            title_item = QTableWidgetItem(item.get("title") or item.get("url") or "")
            title_item.setData(Qt.ItemDataRole.UserRole, item.get("url") or "")
            title_item.setData(Qt.ItemDataRole.UserRole + 1, item.get("final_file") or "")
            title_item.setToolTip(item.get("url") or "")
            status_text = str(item.get("status", ""))
            status_item = QTableWidgetItem(status_text)
            if self._is_cancelled_status(status_text):
                status_item.setForeground(cancelled_color)
            elif self._is_failed_status(status_text):
                status_item.setForeground(failed_color)
            elif status_text == "Completed":
                status_item.setForeground(completed_color)
            self.table.setItem(row, 0, title_item)
            self.table.setItem(row, 1, status_item)
            self.table.setItem(row, 2, QTableWidgetItem(item.get("format", "")))
            self.table.setItem(row, 3, QTableWidgetItem(item.get("timestamp", "")))

    @staticmethod
    def _is_cancelled_status(status_text: str) -> bool:
        lower = str(status_text or "").strip().lower()
        return lower == "cancelled" or lower.startswith("cancelled")

    @staticmethod
    def _is_failed_status(status_text: str) -> bool:
        text = str(status_text or "").strip()
        lower = text.lower()
        if lower == "cancelled" or lower.startswith("cancelled"):
            return False
        return text.startswith("Failed") and "cancel" not in lower

    def _selected_rows(self) -> list[int]:
        sel_model = self.table.selectionModel()
        rows = sorted({idx.row() for idx in sel_model.selectedRows()}) if sel_model is not None else []
        if not rows and self.table.currentRow() >= 0:
            rows = [self.table.currentRow()]
        return rows

    def _selected_urls(self) -> list[str]:
        urls = []
        for row in self._selected_rows():
            item = self.table.item(row, 0)
            url = str(item.data(Qt.ItemDataRole.UserRole) or "") if item is not None else ""
            if url and url not in urls:
                urls.append(url)
        return urls

    def _selected_url(self):
        rows = self._selected_rows()
        if not rows:
            return "", ""
        item = self.table.item(rows[0], 0)
        if item is None:
            return "", ""
        return (item.data(Qt.ItemDataRole.UserRole) or "", item.data(Qt.ItemDataRole.UserRole + 1) or "")

    def _copy_selected(self):
        urls = self._selected_urls()
        if urls:
            parent_win = self.parent()
            if hasattr(parent_win, "suppress_clipboard_watcher"):
                parent_win.suppress_clipboard_watcher()
            QApplication.clipboard().setText("\n".join(urls))
            msg = "Link copied to clipboard!" if len(urls) == 1 else f"{len(urls)} links copied to clipboard!"
            QMessageBox.information(self, "Copied", msg)

    def _open_selected_file(self):
        _, final_file = self._selected_url()
        if final_file and os.path.isfile(final_file):
            QDesktopServices.openUrl(QUrl.fromLocalFile(final_file))
        else:
            QMessageBox.information(self, "Not available", "The output file for this entry was not recorded or no longer exists.")

    def _open_selected_folder(self):
        _, final_file = self._selected_url()
        folder = os.path.dirname(final_file) if final_file else ""
        if folder and os.path.isdir(folder):
            QDesktopServices.openUrl(QUrl.fromLocalFile(folder))
        else:
            QMessageBox.information(self, "Not available", "The folder for this entry was not recorded or no longer exists.")

    def _retry_to_queue(self, only_failed: bool = False, only_cancelled: bool = False):
        parent = self.parent()
        if not parent or not hasattr(parent, "url_text"):
            return
        selected_rows = set()
        if not only_failed and not only_cancelled:
            selected_rows = set(self._selected_rows())

        urls = []
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            status = self.table.item(row, 1)
            url = item.data(Qt.ItemDataRole.UserRole) if item else ""
            st = status.text() if status else ""
            if only_failed and not self._is_failed_status(st):
                continue
            if only_cancelled and not self._is_cancelled_status(st):
                continue
            if not only_failed and not only_cancelled and row not in selected_rows:
                continue
            if url and url not in urls:
                urls.append(url)
        if not urls:
            QMessageBox.information(self, "Nothing to retry", "Select one or more rows (or use Retry All Failed / Retry Cancelled).")
            return
        curr = parent.url_text.toPlainText().strip()
        existing = {line.strip() for line in curr.splitlines() if line.strip()}
        new_urls = [u for u in urls if u not in existing]
        if not new_urls:
            QMessageBox.information(self, "Already in Queue", "All selected URL(s) are already present in the download box.")
            return
        parent.url_text.setPlainText("\n".join(filter(None, [curr, *new_urls])))
        self.accept()

    def _clear_history(self):
        from ...config.store import clear_history
        from ...services.i18n import t

        answer = QMessageBox.question(
            self,
            t("history.clear_title", "Clear Link History"),
            t("history.clear_confirm", "Are you sure you want to permanently clear all download history entries?"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        clear_history()
        self._load_data()


def scan_library_files(output_dir):
    """Walk the output directory and bucket files into videos/audios/images."""
    video_exts = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".flv", ".mpeg", ".ts", ".m4v", ".ogv", ".3gp"}
    audio_exts = {".mp3", ".m4a", ".aac", ".wav", ".flac", ".opus", ".ogg", ".alac"}
    image_exts = {".jpg", ".jpeg", ".png", ".webp"}

    videos, audios, images = [], [], []
    if os.path.exists(output_dir):
        for root_path, _, filenames in os.walk(output_dir):
            for fn in filenames:
                ext = os.path.splitext(fn)[1].lower()
                full_path = os.path.join(root_path, fn)
                try:
                    sz = os.path.getsize(full_path)
                    from ...core.formatting import format_bytes
                    sz_str = format_bytes(sz)
                except Exception:
                    sz_str = "Unknown"

                entry = (fn, sz_str, ext[1:].upper(), full_path)
                if ext in video_exts:
                    videos.append(entry)
                elif ext in audio_exts:
                    audios.append(entry)
                elif ext in image_exts:
                    images.append(entry)
    return videos, audios, images


class LibraryScanWorker(QThread):
    """Scan the media library off the UI loop so large folders never freeze it."""

    scanned = Signal(list, list, list)
    failed = Signal(str)

    def __init__(self, output_dir, parent=None):
        super().__init__(parent)
        self.output_dir = output_dir

    def run(self):
        from ...auth.sanitizer import sanitize_log_text

        try:
            if not self.output_dir or not os.path.exists(self.output_dir):
                raise FileNotFoundError(f"Library folder does not exist: {self.output_dir}")
            if not os.path.isdir(self.output_dir):
                raise NotADirectoryError(f"Library path is not a directory: {self.output_dir}")
            videos, audios, images = scan_library_files(self.output_dir)
            self.scanned.emit(videos, audios, images)
        except Exception as err:
            self.failed.emit(sanitize_log_text(str(err) or type(err).__name__))


class LibraryDialog(QDialog):
    """Media library manager separating Videos, Audios, and Thumbnails."""

    def __init__(self, output_dir=None, parent=None):
        super().__init__(parent)
        self.output_dir = output_dir or get_default_output_dir()
        self.setWindowTitle("Downloaded Content Library")
        self.resize(850, 520)
        self._build_ui()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)

        hdr = QHBoxLayout()
        hdr.setSpacing(8)
        self.header_icon_lbl = QLabel(self)
        hdr.addWidget(self.header_icon_lbl)
        hdr.addWidget(QLabel(f"Library Output: {self.output_dir}"))
        hdr.addStretch(1)
        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.clicked.connect(self._scan_files)
        hdr.addWidget(self.refresh_btn)
        layout.addLayout(hdr)

        self.tabs = QTabWidget()
        self.video_table = self._create_table()
        self.audio_table = self._create_table()
        self.image_table = self._create_table()

        self.tabs.addTab(self.video_table, "Videos")
        self.tabs.addTab(self.audio_table, "Audios")
        self.tabs.addTab(self.image_table, "Thumbnails")

        layout.addWidget(self.tabs, 1)

        btn_row = QHBoxLayout()
        self.play_btn = QPushButton("Open / Play File")
        self.play_btn.setObjectName("primary")
        self.play_btn.clicked.connect(self._open_selected_file)
        btn_row.addWidget(self.play_btn)

        self.folder_btn = QPushButton("Show in Folder")
        self.folder_btn.clicked.connect(self._show_in_folder)
        btn_row.addWidget(self.folder_btn)

        self.probe_btn = QPushButton("Inspect Streams (FFprobe)")
        self.probe_btn.setToolTip("Inspect detailed video/audio stream properties using FFprobe.")
        self.probe_btn.clicked.connect(self._inspect_selected_file)
        btn_row.addWidget(self.probe_btn)

        btn_row.addStretch(1)
        self.status_label = QLabel("Scanning library…")
        self.status_label.setObjectName("muted")
        btn_row.addWidget(self.status_label)
        self.close_btn = QPushButton("Close")
        self.close_btn.clicked.connect(self.close)
        btn_row.addWidget(self.close_btn)
        layout.addLayout(btn_row)

        self._apply_theme_styles()
        self._scan_files()

    def _apply_theme_styles(self):
        if getattr(self, "_applying_theme", False):
            return
        self._applying_theme = True
        try:
            active_theme = _active_qt_theme()
            tokens = theme_palette_tokens(active_theme)
            _set_label_themed_icon(self.header_icon_lbl, "library", theme=active_theme, color=tokens["info"], size=20)
            self.tabs.setTabIcon(0, themed_icon("video", theme=active_theme, color=tokens["text"], size=16))
            self.tabs.setTabIcon(1, themed_icon("audio", theme=active_theme, color=tokens["text"], size=16))
            self.tabs.setTabIcon(2, themed_icon("preview", theme=active_theme, color=tokens["text"], size=16))
            _apply_button_icon(self.refresh_btn, "update", theme=active_theme, tokens=tokens)
            _apply_button_icon(self.play_btn, "video", theme=active_theme, tokens=tokens)
            _apply_button_icon(self.folder_btn, "folder", theme=active_theme, tokens=tokens)
            _apply_button_icon(self.probe_btn, "preview", theme=active_theme, tokens=tokens)
            _apply_button_icon(self.close_btn, "check", theme=active_theme, tokens=tokens)
            _style_dialog_elevated(self, active_theme)
        finally:
            self._applying_theme = False

    def changeEvent(self, event):
        super().changeEvent(event)
        if _is_theme_change_event(event):
            self._apply_theme_styles()

    def _create_table(self):
        table = QTableWidget()
        table.setColumnCount(4)
        table.setHorizontalHeaderLabels(["File Name", "Size", "Type", "Path"])
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        return table

    def _scan_files(self):
        prev = getattr(self, "_scan_worker", None)
        if prev is not None and prev.isRunning():
            for sig, slot in (
                (prev.scanned, self._on_library_scanned),
                (prev.failed, self._on_library_scan_failed),
            ):
                try:
                    sig.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass
            detach_running_worker(prev, grace_ms=0)
        self.status_label.setText("Scanning library…")
        self.status_label.setToolTip("")
        worker = LibraryScanWorker(self.output_dir, self)
        self._scan_worker = worker
        worker.scanned.connect(self._on_library_scanned)
        worker.failed.connect(self._on_library_scan_failed)
        worker.finished.connect(
            lambda w=worker: (
                setattr(self, "_scan_worker", None)
                if getattr(self, "_scan_worker", None) is w
                else None
            )
        )
        worker.start()

    def _on_library_scanned(self, videos, audios, images):
        self._populate_table(self.video_table, videos)
        self._populate_table(self.audio_table, audios)
        self._populate_table(self.image_table, images)
        self.status_label.setText(
            f"Loaded {len(videos)} video(s), {len(audios)} audio(s), {len(images)} thumbnail(s)."
        )
        self.status_label.setToolTip("")

    def _on_library_scan_failed(self, err_msg: str):
        from ...services.errors import classify_error

        details = classify_error(err_msg, context=self.output_dir)
        self._populate_table(self.video_table, [])
        self._populate_table(self.audio_table, [])
        self._populate_table(self.image_table, [])
        self.status_label.setText(
            f"Scan failed [{details.code}]: {details.title} — {details.simple_message}"
        )
        self.status_label.setToolTip(f"{details.recommendation}\n\n{details.raw_log}")

    def _populate_table(self, table, items):
        table.setRowCount(len(items))
        for row, (fn, sz, ext, path) in enumerate(items):
            table.setItem(row, 0, QTableWidgetItem(fn))
            table.setItem(row, 1, QTableWidgetItem(sz))
            table.setItem(row, 2, QTableWidgetItem(ext))
            table.setItem(row, 3, QTableWidgetItem(path))
            table.item(row, 0).setData(Qt.ItemDataRole.UserRole, path)

    def _get_active_table(self):
        tables = (self.video_table, self.audio_table, self.image_table)
        idx = self.tabs.currentIndex() if hasattr(self, "tabs") else -1
        if 0 <= idx < len(tables):
            return tables[idx]
        return None

    def _selected_entry_path(self) -> str | None:
        table = self._get_active_table()
        if table is None:
            return None
        row = table.currentRow()
        if row < 0:
            return None
        item = table.item(row, 0)
        if item is None:
            return None
        path = item.data(Qt.ItemDataRole.UserRole)
        return str(path) if path else None

    def _open_selected_file(self):
        path = self._selected_entry_path()
        if not path:
            QMessageBox.information(self, "No Selection", "Please select a media file first.")
            return
        if not os.path.exists(path):
            QMessageBox.warning(self, "File Missing", f"The selected file does not exist:\n{path}")
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(path)):
            QMessageBox.warning(self, "Open Failed", f"Could not open the selected file:\n{path}")

    def _show_in_folder(self):
        path = self._selected_entry_path()
        if not path:
            QMessageBox.information(self, "No Selection", "Please select a media file first.")
            return
        folder = os.path.dirname(path)
        if not folder or not os.path.isdir(folder):
            QMessageBox.warning(self, "Folder Missing", f"The containing folder does not exist:\n{folder or path}")
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(folder)):
            QMessageBox.warning(self, "Open Failed", f"Could not open the containing folder:\n{folder}")

    def _inspect_selected_file(self):
        path = self._selected_entry_path()
        if not path:
            QMessageBox.information(self, "No Selection", "Please select a media file first.")
            return
        if os.path.exists(path):
            dlg = DeepMediaInspectorDialog(path, self)
            dlg.exec()
        else:
            QMessageBox.warning(self, "File Missing", f"The selected file does not exist:\n{path}")

    def _cleanup_workers(self):
        detach_running_worker(getattr(self, "_scan_worker", None))

    def done(self, r):
        self._cleanup_workers()
        super().done(r)

    def closeEvent(self, event):
        self._cleanup_workers()
        super().closeEvent(event)


def _should_play_audio_alerts(parent) -> bool:
    """Resolve whether audio alert sounds are enabled from parent window or settings."""
    if parent is not None and hasattr(parent, "_is_audio_alerts_enabled"):
        try:
            return bool(parent._is_audio_alerts_enabled())
        except Exception:
            pass
    if parent is not None and isinstance(getattr(parent, "_config", None), dict):
        return bool(parent._config.get("audio_alerts", True))
    try:
        from ...config.manager import settings_manager
        return bool(settings_manager.get("audio_alerts", True))
    except Exception:
        return True


def _build_batch_recovery_report_compat(failures: list) -> dict:
    """Delegate to services.errors.build_batch_recovery_report with a contract-safe fallback."""
    from ...services import errors as errors_svc

    builder = getattr(errors_svc, "build_batch_recovery_report", None)
    if callable(builder):
        return builder(failures)

    by_code = {}
    items = []
    for entry in failures or []:
        if isinstance(entry, dict):
            url = str(entry.get("url") or "")
            raw = entry.get("raw_log") or entry.get("message") or entry.get("error") or ""
            if entry.get("code") and entry.get("title") and entry.get("recommendation"):
                item = {
                    "url": url,
                    "code": str(entry["code"]),
                    "title": str(entry["title"]),
                    "message": str(entry.get("message") or ""),
                    "recommendation": str(entry["recommendation"]),
                    "action_type": entry.get("action_type"),
                    "raw_log": str(entry.get("raw_log") or ""),
                }
            else:
                details = errors_svc.classify_error(raw, context=url)
                item = {
                    "url": url,
                    "code": details.code,
                    "title": details.title,
                    "message": details.simple_message,
                    "recommendation": details.recommendation,
                    "action_type": details.action_type,
                    "raw_log": details.raw_log,
                }
        elif isinstance(entry, (tuple, list)) and len(entry) >= 2:
            url = str(entry[0] or "")
            details = errors_svc.classify_error(entry[1], context=url)
            item = {
                "url": url,
                "code": details.code,
                "title": details.title,
                "message": details.simple_message,
                "recommendation": details.recommendation,
                "action_type": details.action_type,
                "raw_log": details.raw_log,
            }
        else:
            details = errors_svc.classify_error(str(entry))
            item = {
                "url": "",
                "code": details.code,
                "title": details.title,
                "message": details.simple_message,
                "recommendation": details.recommendation,
                "action_type": details.action_type,
                "raw_log": details.raw_log,
            }
        by_code[item["code"]] = by_code.get(item["code"], 0) + 1
        items.append(item)

    total = len(items)
    summary = f"{total} failed item(s) across {len(by_code)} error category(ies)." if total else "No failures recorded."
    return {"total_failed": total, "by_code": by_code, "items": items, "summary": summary}


def _format_batch_recovery_text_compat(report: dict) -> str:
    """Delegate to services.errors.format_batch_recovery_text with a contract-safe fallback."""
    from ...services import errors as errors_svc

    formatter = getattr(errors_svc, "format_batch_recovery_text", None)
    if callable(formatter):
        return formatter(report)

    lines = [report.get("summary") or f"{report.get('total_failed', 0)} failed item(s)"]
    by_code = report.get("by_code") or {}
    if by_code:
        lines.append("Breakdown: " + ", ".join(f"{code}={cnt}" for code, cnt in sorted(by_code.items())))
    lines.append("")
    for idx, item in enumerate(report.get("items") or [], 1):
        lines.append(f"{idx}. [{item.get('code', 'ERR')}] {item.get('title', 'Failure')}")
        if item.get("url"):
            lines.append(f"   URL: {item['url']}")
        if item.get("message"):
            lines.append(f"   Reason: {item['message']}")
        if item.get("recommendation"):
            lines.append(f"   Next Action: {item['recommendation']}")
    return "\n".join(lines)


class ErrorAlertDialog(QDialog):
    """Actionable failure alert displaying code, root cause, recovery action, technical details, and CPU fallback."""

    RESULT_RETRY = 2
    RESULT_CHANGE_DIR = 3
    RESULT_AUTH_SETUP = 4
    RESULT_FFMPEG_BROWSE = 5
    RESULT_CHANGE_QUALITY = 6
    RESULT_FALLBACK_CPU_X264 = 7
    RESULT_UPDATE_TOOLS = 8
    RESULT_OPEN_ACCOUNT = 9

    fallback_cpu_x264_requested = Signal()

    _ACTION_BUTTONS = {
        "retry": ("Retry Download", RESULT_RETRY),
        "close_browser": ("Retry After Closing Browser", RESULT_RETRY),
        "change_dir": ("Change Save Folder", RESULT_CHANGE_DIR),
        "auth_setup": ("Setup Verification / Auth", RESULT_AUTH_SETUP),
        "ffmpeg_browse": ("Browse FFmpeg", RESULT_FFMPEG_BROWSE),
        "change_quality": ("Change Quality", RESULT_CHANGE_QUALITY),
        "fallback_cpu_x264": ("Switch to CPU (libx264)", RESULT_FALLBACK_CPU_X264),
        "update_tools": ("Check for Updates", RESULT_UPDATE_TOOLS),
        "open_account": ("Account & Quotas", RESULT_OPEN_ACCOUNT),
    }

    _ACTION_ICONS = {
        "retry": "download",
        "close_browser": "history",
        "change_dir": "folder",
        "auth_setup": "account",
        "ffmpeg_browse": "settings",
        "change_quality": "settings",
        "fallback_cpu_x264": "settings",
        "update_tools": "update",
        "open_account": "account",
    }

    def __init__(self, error_details, parent=None, url: str = ""):
        super().__init__(parent)
        from ...auth.sanitizer import sanitize_log_text
        from ...services.i18n import t

        if isinstance(error_details, (str, Exception)):
            error_details = diagnose_error(error_details, url=url)

        self.details = error_details
        tech = getattr(error_details, "technical", None)
        tech_url = getattr(tech, "url", "") if tech is not None else ""
        self.url: str = sanitize_log_text(
            str(url or getattr(error_details, "url", "") or tech_url or "")
        ).strip()
        self._technical: TechnicalDetails | None = tech if isinstance(tech, TechnicalDetails) else None
        self._code: str = str(getattr(error_details, "code", "ERR_UNHANDLED_EXCEPTION") or "ERR_UNHANDLED_EXCEPTION")
        self._subcode: str = str(getattr(error_details, "subcode", "") or "")
        self._title_text: str = str(getattr(error_details, "title", "Operation Failed") or "Operation Failed")
        self._root_cause_text: str = str(
            getattr(error_details, "simple_message", None)
            or getattr(error_details, "root_cause", "")
            or ""
        )
        self._recovery_text: str = str(
            getattr(error_details, "recommendation", None)
            or getattr(error_details, "recovery_action", "")
            or ""
        )
        self._action_type: str | None = getattr(error_details, "action_type", None)
        self._can_fallback_cpu_x264: bool = bool(
            getattr(error_details, "can_fallback_cpu_x264", False)
            or self._action_type == "fallback_cpu_x264"
        )

        self.setObjectName("ErrorAlertDialog")
        prefix = t("dialogs.alert_prefix", "Alert")
        self.setWindowTitle(f"{prefix}: {self._title_text}")
        self.resize(660, 300)
        self.setMinimumSize(560, 220)

        if _should_play_audio_alerts(parent):
            import inspect
            from ...services.audio import play_error_sound

            sig = inspect.signature(play_error_sound)
            params = list(sig.parameters)
            kwargs = {"enabled": True} if "enabled" in sig.parameters else {}
            sound_type = str(getattr(self.details, "sound_type", "MB_ICONEXCLAMATION") or "MB_ICONEXCLAMATION")
            if "sound_type" in params:
                play_error_sound(sound_type, self._code, **kwargs)
            else:
                play_error_sound(self._code, **kwargs)

        self._build_ui()

    def _sanitized_raw_log(self) -> str:
        from ...auth.sanitizer import sanitize_log_text

        sections: list[str] = []
        if self._technical is not None:
            tech_lines: list[str] = []
            if self._technical.engine:
                tech_lines.append(f"Engine: {sanitize_log_text(self._technical.engine)}")
            if self._technical.exit_code is not None:
                tech_lines.append(f"Exit Code: {self._technical.exit_code}")
            if self._technical.url:
                tech_lines.append(f"URL: {sanitize_log_text(self._technical.url)}")
            if self._technical.path:
                tech_lines.append(f"Path: {sanitize_log_text(self._technical.path)}")
            if self._technical.stderr_tail:
                tech_lines.append(f"Stderr Tail:\n{sanitize_log_text(self._technical.stderr_tail)}")
            if tech_lines:
                sections.append("\n".join(tech_lines))

        raw_log = sanitize_log_text(getattr(self.details, "raw_log", "") or "").strip()
        if raw_log:
            if not sections:
                sections.append(raw_log)
            else:
                tail = sanitize_log_text(self._technical.stderr_tail or "").strip() if self._technical else ""
                if not tail or raw_log != tail:
                    sections.append(f"Raw Output:\n{raw_log}")

        return "\n\n".join(sections).strip()

    def _formatted_details(self) -> str:
        code_tag = f"{self._code} · {self._subcode}" if self._subcode else self._code
        parts = [f"[{code_tag}] {self._title_text}"]
        if self.url:
            parts.append(f"URL: {self.url}")
        parts.append(f"Root Cause: {self._root_cause_text}")
        if self._recovery_text:
            parts.append(f"Recovery Action: {self._recovery_text}")
        raw = self._sanitized_raw_log()
        if raw:
            parts.append(f"Technical Details:\n{raw}")
        return "\n\n".join(parts)

    def _trigger_cpu_x264_fallback(self) -> None:
        self.fallback_cpu_x264_requested.emit()
        self.done(self.RESULT_FALLBACK_CPU_X264)

    def _build_ui(self):
        from ...services.i18n import t

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        title_row = QHBoxLayout()
        title_row.setSpacing(10)
        self.alert_icon_lbl = QLabel(self)
        title_row.addWidget(self.alert_icon_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        self.title_lbl = QLabel(self._title_text, self)
        self.title_lbl.setObjectName("sectionTitle")
        self.title_lbl.setWordWrap(True)
        title_row.addWidget(self.title_lbl, 1)

        code_text = f"{self._code} · {self._subcode}" if self._subcode else self._code
        self.code_badge_lbl = QLabel(code_text, self)
        self.code_badge_lbl.setObjectName("ErrorCodeBadge")
        title_row.addWidget(self.code_badge_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(title_row)

        self.url_lbl = None
        if self.url:
            self.url_lbl = QLabel(f"URL: {self.url}", self)
            self.url_lbl.setObjectName("muted")
            self.url_lbl.setWordWrap(True)
            self.url_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            layout.addWidget(self.url_lbl)

        self.outcome_lbl = QLabel(f"Not downloaded. {self._root_cause_text}", self)
        self.outcome_lbl.setWordWrap(True)
        self.root_cause_lbl = self.outcome_lbl
        layout.addWidget(self.outcome_lbl)

        self.recommendation_lbl = None
        if self._recovery_text:
            self.recommendation_lbl = QLabel(self._recovery_text, self)
            self.recommendation_lbl.setObjectName("muted")
            self.recommendation_lbl.setWordWrap(True)
            layout.addWidget(self.recommendation_lbl)

        sanitized_log = self._sanitized_raw_log()
        self.details_toggle_btn = QPushButton(t("dialogs.show_details", "Show Technical Details"), self)
        self.details_toggle_btn.setCheckable(True)
        self.details_toggle_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.details_toggle_btn.toggled.connect(self._toggle_raw_log)
        self.details_toggle_btn.setVisible(bool(sanitized_log))

        self.raw_log_box = QPlainTextEdit(self)
        self.raw_log_box.setObjectName("logBox")
        self.raw_log_box.setReadOnly(True)
        self.raw_log_box.setPlainText(sanitized_log)
        self.raw_log_box.setMinimumHeight(120)
        self.raw_log_box.setMaximumHeight(220)
        self.raw_log_box.setVisible(False)
        layout.addWidget(self.raw_log_box)

        # Button Bar (generous spacing and >= 14px horizontal padding so labels never clip)
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        if sanitized_log:
            btn_row.addWidget(self.details_toggle_btn)

        self.copy_btn = QPushButton(t("dialogs.copy_details", "Copy Details"), self)
        self.copy_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.copy_btn.clicked.connect(self._copy_details)
        btn_row.addWidget(self.copy_btn)

        btn_row.addStretch(1)

        self.fallback_cpu_btn = None
        if self._can_fallback_cpu_x264 and self._action_type != "fallback_cpu_x264":
            self.fallback_cpu_btn = QPushButton(
                t("dialogs.fallback_cpu_x264", "Switch to CPU (libx264)"),
                self,
            )
            self.fallback_cpu_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            self.fallback_cpu_btn.clicked.connect(self._trigger_cpu_x264_fallback)
            btn_row.addWidget(self.fallback_cpu_btn)

        self.action_btn = None
        self._action_icon_name = None
        action_spec = self._ACTION_BUTTONS.get(self._action_type)
        if action_spec is not None:
            btn_label, result_code = action_spec
            self._action_icon_name = self._ACTION_ICONS.get(self._action_type, "check")
            self.action_btn = QPushButton(btn_label, self)
            self.action_btn.setObjectName("primary")
            self.action_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            if self._action_type == "fallback_cpu_x264":
                self.action_btn.clicked.connect(self._trigger_cpu_x264_fallback)
                self.fallback_cpu_btn = self.action_btn
            else:
                self.action_btn.clicked.connect(lambda _checked=False, code=result_code: self.done(code))
            btn_row.addWidget(self.action_btn)

        self.close_btn = QPushButton(t("dialogs.close", "Close"), self)
        self.close_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.close_btn.clicked.connect(self.accept)
        btn_row.addWidget(self.close_btn)

        layout.addLayout(btn_row)
        self._apply_theme_styles()

    def _apply_theme_styles(self):
        if getattr(self, "_applying_theme", False):
            return
        self._applying_theme = True
        try:
            active_theme = _active_qt_theme()
            tokens = _style_dialog_elevated(self, active_theme)
            ft = app_font_tokens()
            severity = str(getattr(self.details, "severity", "WARNING") or "WARNING").upper()
            is_critical = severity == "CRITICAL"
            badge_bg = tokens["danger_soft"] if is_critical else tokens["warn_soft"]
            badge_fg = tokens["danger"] if is_critical else tokens["warn"]
            badge_border = tokens["danger_border"] if is_critical else tokens["border_strong"]
            self.code_badge_lbl.setStyleSheet(
                f"QLabel#ErrorCodeBadge {{"
                f"  background-color: {badge_bg}; color: {badge_fg};"
                f"  border: 1px solid {badge_border}; border-radius: 6px;"
                f"  padding: 2px 8px; font-family: '{get_mono_font_family()}', monospace;"
                f"  font-size: {ft['pt_sm']}pt; font-weight: 700;"
                f"}}"
            )
            btn_qss = "QPushButton { padding: 7px 16px; min-height: 22px; }"
            primary_qss = (
                f"QPushButton#primary {{"
                f"  background-color: {tokens['accent']}; color: {tokens['accent_fg']};"
                f"  border: 1px solid {tokens['accent']}; border-radius: 8px;"
                f"  padding: 7px 16px; min-height: 22px; font-weight: 600;"
                f"}}"
                f"QPushButton#primary:hover {{"
                f"  background-color: {tokens['accent_hover']}; border-color: {tokens['accent_hover']};"
                f"}}"
            )
            self.details_toggle_btn.setStyleSheet(btn_qss)
            self.copy_btn.setStyleSheet(btn_qss)
            self.close_btn.setStyleSheet(btn_qss)
            if self.fallback_cpu_btn is not None and self.fallback_cpu_btn is not self.action_btn:
                self.fallback_cpu_btn.setStyleSheet(btn_qss)
                _apply_button_icon(self.fallback_cpu_btn, "settings", theme=active_theme, tokens=tokens)
            if self.action_btn is not None:
                self.action_btn.setStyleSheet(primary_qss)
                _apply_button_icon(self.action_btn, self._action_icon_name or "check", theme=active_theme, tokens=tokens)

            _set_label_themed_icon(self.alert_icon_lbl, "alert", theme=active_theme, color=tokens["danger"], size=22)
            _apply_button_icon(self.details_toggle_btn, "preview", theme=active_theme, tokens=tokens)
            _apply_button_icon(self.copy_btn, "copy", theme=active_theme, tokens=tokens)
            _apply_button_icon(self.close_btn, "check", theme=active_theme, tokens=tokens)

            # Guarantee zero button clipping across any combination of action + CPU fallback buttons
            buttons = [self.copy_btn, self.close_btn]
            if self.details_toggle_btn.isVisibleTo(self) or bool(self._sanitized_raw_log()):
                buttons.append(self.details_toggle_btn)
            if self.fallback_cpu_btn is not None and self.fallback_cpu_btn is not self.action_btn:
                buttons.append(self.fallback_cpu_btn)
            if self.action_btn is not None:
                buttons.append(self.action_btn)

            for b in buttons:
                b.ensurePolished()
                b.setMinimumWidth(b.sizeHint().width())

            # Ensure details toggle fits both "Show" and "Hide" labels without resizing later
            show_w = self.details_toggle_btn.sizeHint().width()
            cur_text = self.details_toggle_btn.text()
            from ...services.i18n import t
            hide_lbl = t("dialogs.hide_details", "Hide Technical Details")
            show_lbl = t("dialogs.show_details", "Show Technical Details")
            alt_lbl = hide_lbl if cur_text == show_lbl else show_lbl
            self.details_toggle_btn.setText(alt_lbl)
            alt_w = self.details_toggle_btn.sizeHint().width()
            self.details_toggle_btn.setText(cur_text)
            self.details_toggle_btn.setMinimumWidth(max(show_w, alt_w))

            required_w = sum(max(b.minimumWidth(), b.sizeHint().width()) for b in buttons) + 8 * max(0, len(buttons) - 1) + 56
            min_w = max(560, required_w)
            self.setMinimumWidth(min_w)
            if self.width() < min_w:
                self.resize(min_w, self.height())
        finally:
            self._applying_theme = False

    def changeEvent(self, event):
        super().changeEvent(event)
        if _is_theme_change_event(event):
            self._apply_theme_styles()

    def _toggle_raw_log(self, expanded: bool):
        from ...services.i18n import t

        self.raw_log_box.setVisible(expanded)
        self.details_toggle_btn.setText(
            t("dialogs.hide_details", "Hide Technical Details")
            if expanded
            else t("dialogs.show_details", "Show Technical Details")
        )
        self.details_toggle_btn.updateGeometry()
        if self.layout() is not None:
            self.layout().activate()
        target_w = max(self.width(), self.minimumWidth())
        target_h = max(self.minimumHeight(), self.sizeHint().height())
        self.resize(target_w, target_h)

    def _copy_details(self):
        from ...services.i18n import t

        clipboard = QApplication.clipboard()
        if clipboard is not None:
            parent_win = self.parent()
            if hasattr(parent_win, "suppress_clipboard_watcher"):
                parent_win.suppress_clipboard_watcher()
            clipboard.setText(self._formatted_details())
        self.copy_btn.setText(t("dialogs.copied", "Copied!"))


class BatchRecoveryDialog(QDialog):
    """Structured batch-failure recovery dialog with per-item error codes, reasons, next actions, and export."""

    RESULT_RETRY_FAILED = 2

    def __init__(self, failures: list, parent=None, suppressed_count: int = 0):
        super().__init__(parent)
        self.failures = list(failures or [])
        self.suppressed_count = max(0, int(suppressed_count or 0))
        self.report = _build_batch_recovery_report_compat(self.failures)
        self.report_text = _format_batch_recovery_text_compat(self.report)
        self.retry_urls = self._collect_retry_urls()

        self.setWindowTitle("Batch Failure Recovery Report")
        self.resize(860, 500)
        self.setMinimumSize(680, 380)
        self._build_ui()

    def _collect_retry_urls(self) -> list[str]:
        urls = []
        seen = set()
        for item in self.report.get("items") or []:
            u = str(item.get("url") or "").strip()
            if u and u != "(Queue Worker)" and u not in seen:
                seen.add(u)
                urls.append(u)
        return urls

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)

        summary_text = self.report.get("summary") or f"{self.report.get('total_failed', 0)} failed item(s)"
        if self.suppressed_count > 0:
            summary_text += f" ({self.suppressed_count} modal alert(s) suppressed after the 25-alert cap.)"
        hdr_row = QHBoxLayout()
        hdr_row.setSpacing(8)
        self.alert_icon_lbl = QLabel(self)
        hdr_row.addWidget(self.alert_icon_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        self.summary_lbl = QLabel(summary_text, self)
        self.summary_lbl.setObjectName("sectionTitle")
        self.summary_lbl.setWordWrap(True)
        hdr_row.addWidget(self.summary_lbl, 1)
        layout.addLayout(hdr_row)

        self.table = QTableWidget(self)
        self.table.setColumnCount(4)
        self.table.setHorizontalHeaderLabels(["URL", "Code", "Reason", "Recommended Action"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.table.setColumnWidth(0, 220)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setAlternatingRowColors(True)

        items = self.report.get("items") or []
        self.table.setRowCount(len(items))
        for row, item in enumerate(items):
            url = str(item.get("url") or "(Queue Worker)")
            code = str(item.get("code") or "ERR_UNHANDLED_EXCEPTION")
            title = str(item.get("title") or "")
            msg = str(item.get("message") or "")
            reason = f"{title}: {msg}" if title and msg else (title or msg)
            rec = str(item.get("recommendation") or "")
            raw_log = str(item.get("raw_log") or "")

            url_item = QTableWidgetItem(url)
            url_item.setToolTip(url)
            code_item = QTableWidgetItem(code)
            reason_item = QTableWidgetItem(reason)
            if raw_log:
                reason_item.setToolTip(raw_log)
            rec_item = QTableWidgetItem(rec)
            rec_item.setToolTip(rec)

            self.table.setItem(row, 0, url_item)
            self.table.setItem(row, 1, code_item)
            self.table.setItem(row, 2, reason_item)
            self.table.setItem(row, 3, rec_item)

        layout.addWidget(self.table, 1)

        btn_row = QHBoxLayout()
        self.copy_btn = QPushButton("Copy Report", self)
        self.copy_btn.clicked.connect(self._copy_report)
        btn_row.addWidget(self.copy_btn)

        self.export_btn = QPushButton("Export Report…", self)
        self.export_btn.clicked.connect(self._export_report)
        btn_row.addWidget(self.export_btn)

        btn_row.addStretch(1)

        self.retry_btn = QPushButton("Retry All Failed", self)
        self.retry_btn.setObjectName("primary")
        self.retry_btn.setEnabled(bool(self.retry_urls))
        self.retry_btn.clicked.connect(lambda: self.done(self.RESULT_RETRY_FAILED))
        btn_row.addWidget(self.retry_btn)

        self.close_btn = QPushButton("Close", self)
        self.close_btn.clicked.connect(self.accept)
        btn_row.addWidget(self.close_btn)
        layout.addLayout(btn_row)
        self._apply_theme_styles()

    def _apply_theme_styles(self):
        if getattr(self, "_applying_theme", False):
            return
        self._applying_theme = True
        try:
            active_theme = _active_qt_theme()
            tokens = theme_palette_tokens(active_theme)
            _set_label_themed_icon(self.alert_icon_lbl, "alert", theme=active_theme, color=tokens["danger"], size=22)
            _apply_button_icon(self.copy_btn, "copy", theme=active_theme, tokens=tokens)
            _apply_button_icon(self.export_btn, "folder", theme=active_theme, tokens=tokens)
            _apply_button_icon(self.retry_btn, "history", theme=active_theme, tokens=tokens)
            _apply_button_icon(self.close_btn, "cancel", theme=active_theme, tokens=tokens)
            btn_qss = "QPushButton { padding: 7px 16px; min-height: 22px; }"
            for b in (self.copy_btn, self.export_btn, self.close_btn):
                b.setStyleSheet(btn_qss)
            _style_dialog_elevated(self, active_theme)
        finally:
            self._applying_theme = False

    def changeEvent(self, event):
        super().changeEvent(event)
        if _is_theme_change_event(event):
            self._apply_theme_styles()

    def _copy_report(self):
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            parent_win = self.parent()
            if hasattr(parent_win, "suppress_clipboard_watcher"):
                parent_win.suppress_clipboard_watcher()
            clipboard.setText(self.report_text)
        self.copy_btn.setText("Copied!")

    def _export_report(self):
        import time as _time

        default_name = _time.strftime("GGU_VDOD_recovery_report_%Y%m%d_%H%M%S.txt")
        save_path, selected_filter = QFileDialog.getSaveFileName(
            self,
            "Export Batch Recovery Report",
            default_name,
            "Recovery Report (*.txt);;JSON Recovery Report (*.json);;All files (*.*)",
        )
        if not save_path:
            return
        try:
            parent_dir = os.path.dirname(save_path)
            if parent_dir:
                os.makedirs(parent_dir, exist_ok=True)
            is_json = save_path.lower().endswith(".json") or "json" in (selected_filter or "").lower()
            payload = (
                json.dumps(self.report, indent=2, ensure_ascii=False)
                if is_json
                else self.report_text
            )
            with open(save_path, "w", encoding="utf-8") as f:
                f.write(payload)
            QMessageBox.information(self, "Exported", f"Recovery report saved to:\n{save_path}")
        except Exception as err:
            from ...services.errors import classify_error
            details = classify_error(err, context=save_path)
            QMessageBox.critical(
                self,
                details.title,
                f"[{details.code}] {details.simple_message}\n\n{details.recommendation}\n\n{details.raw_log}",
            )


COMMON_SUBTITLE_LANGUAGES = [
    ("en", "English", "Global / Primary"),
    ("es", "Spanish (Español)", "International"),
    ("fr", "French (Français)", "International"),
    ("de", "German (Deutsch)", "International"),
    ("ja", "Japanese (日本語)", "Anime / East Asia"),
    ("zh-Hans", "Chinese Simplified (简体中文)", "East Asia"),
    ("zh-Hant", "Chinese Traditional (繁體中文)", "East Asia"),
    ("hi", "Hindi (हिन्दी)", "South Asia"),
    ("ru", "Russian (Русский)", "Eurasia"),
    ("pt", "Portuguese (Português)", "International"),
    ("it", "Italian (Italiano)", "Europe"),
    ("ar", "Arabic (العربية)", "Middle East"),
    ("ko", "Korean (한국어)", "East Asia"),
    ("tr", "Turkish (Türkçe)", "Eurasia"),
    ("nl", "Dutch (Nederlands)", "Europe"),
    ("pl", "Polish (Polski)", "Europe"),
    ("uk", "Ukrainian (Українська)", "Europe"),
    ("vi", "Vietnamese (Tiếng Việt)", "Southeast Asia"),
    ("th", "Thai (ไทย)", "Southeast Asia"),
    ("id", "Indonesian (Bahasa Indonesia)", "Southeast Asia"),
    ("all", "All Available Languages", "Wildcard"),
]


class SubtitleLanguagesDialog(QDialog):
    """Searchable multi-select dialog for choosing subtitle language codes."""

    def __init__(self, current_selection: str = "en.*", parent=None):
        super().__init__(parent)
        self.setWindowTitle("Select Subtitle Languages")
        self.resize(600, 480)
        self.selected_codes = []
        self._current_input = current_selection

        self._build_ui()
        self._preselect_current()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)

        hdr = QHBoxLayout()
        hdr.addWidget(QLabel("Filter Language:"))
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Filter (e.g. english, es, ja, hindi)...")
        self.search_input.textChanged.connect(self._filter_table)
        hdr.addWidget(self.search_input, 1)
        layout.addLayout(hdr)

        self.table = QTableWidget()
        self.table.setColumnCount(3)
        self.table.setHorizontalHeaderLabels(["Select", "Language Code", "Language Name / Region"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.setColumnWidth(0, 70)
        self.table.setColumnWidth(1, 140)
        layout.addWidget(self.table, 1)

        btn_row = QHBoxLayout()
        select_all_btn = QPushButton("Select All")
        select_all_btn.clicked.connect(lambda: self._set_all_checks(True))
        deselect_all_btn = QPushButton("Clear All")
        deselect_all_btn.clicked.connect(lambda: self._set_all_checks(False))
        btn_row.addWidget(select_all_btn)
        btn_row.addWidget(deselect_all_btn)
        btn_row.addStretch(1)

        ok_btn = QPushButton("Apply Selection")
        ok_btn.setObjectName("primary")
        ok_btn.clicked.connect(self._accept_selection)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(ok_btn)
        btn_row.addWidget(cancel_btn)
        layout.addLayout(btn_row)

        self._populate_table(COMMON_SUBTITLE_LANGUAGES)
        self._apply_theme_styles()

    def _apply_theme_styles(self):
        if getattr(self, "_applying_theme", False):
            return
        self._applying_theme = True
        try:
            _style_dialog_elevated(self)
        finally:
            self._applying_theme = False

    def changeEvent(self, event):
        super().changeEvent(event)
        if _is_theme_change_event(event):
            self._apply_theme_styles()

    def _populate_table(self, languages):
        self.table.setRowCount(len(languages))
        for row, (code, name, region) in enumerate(languages):
            chk_item = QTableWidgetItem()
            chk_item.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            chk_item.setCheckState(Qt.CheckState.Unchecked)
            chk_item.setData(Qt.ItemDataRole.UserRole, code)

            self.table.setItem(row, 0, chk_item)
            self.table.setItem(row, 1, QTableWidgetItem(code))
            self.table.setItem(row, 2, QTableWidgetItem(f"{name} ({region})"))

    def _preselect_current(self):
        curr_tokens = [t.strip().lower() for t in self._current_input.split(",") if t.strip()]
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            code = item.data(Qt.ItemDataRole.UserRole)
            if any(token in code.lower() or code.lower() in token for token in curr_tokens):
                item.setCheckState(Qt.CheckState.Checked)

    def _filter_table(self, query):
        query = query.strip().lower()
        for row in range(self.table.rowCount()):
            code = self.table.item(row, 1).text().lower()
            name = self.table.item(row, 2).text().lower()
            match = not query or query in code or query in name
            self.table.setRowHidden(row, not match)

    def _set_all_checks(self, checked: bool):
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        for row in range(self.table.rowCount()):
            if not self.table.isRowHidden(row):
                self.table.item(row, 0).setCheckState(state)

    def _accept_selection(self):
        selected = []
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item.checkState() == Qt.CheckState.Checked:
                selected.append(item.data(Qt.ItemDataRole.UserRole))
        self.selected_codes = selected
        self.accept()

    def get_selected_string(self) -> str:
        if not self.selected_codes:
            return "en.*"
        return ",".join(self.selected_codes)


class FontPreferencesDialog(QDialog):
    """Preferences dialog to choose UI font family and size."""

    def __init__(self, current_font=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Preferences - UI Font Panel")
        self.resize(480, 260)
        app = QApplication.instance()
        default_family = (app.font().family() if app is not None and app.font().family() else "") or "Segoe UI"
        default_pt = app.font().pointSize() if app is not None and app.font().pointSize() > 0 else 10
        self.font_family = current_font.family() if current_font and current_font.family() else default_family
        self.font_size = current_font.pointSize() if current_font and current_font.pointSize() > 0 else default_pt
        self._build_ui()

    def _build_ui(self):
        ft = app_font_tokens()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        self.header_icon_lbl = QLabel(self)
        title_row.addWidget(self.header_icon_lbl)
        title = QLabel("UI Font & Size")
        title.setStyleSheet(f"font-size: {ft['pt_lg']}pt; font-weight: bold;")
        title_row.addWidget(title, 1)
        layout.addLayout(title_row)

        form = QFormLayout()

        self.family_combo = QComboBox()
        self.family_combo.addItems(self._font_choices())
        if self.family_combo.findText(self.font_family) < 0:
            self.family_combo.addItem(self.font_family)
        self.family_combo.setCurrentText(self.font_family)
        form.addRow(QLabel("Font Family:"), self.family_combo)

        self.size_spin = QSpinBox()
        self.size_spin.setRange(8, 18)
        self.size_spin.setValue(max(8, min(18, self.font_size)))
        form.addRow(QLabel("Base Size (pt):"), self.size_spin)

        layout.addLayout(form)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.save_btn = QPushButton("Save Font")
        self.save_btn.setObjectName("primary")
        self.save_btn.clicked.connect(self.accept)
        btn_row.addWidget(self.save_btn)

        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(self.cancel_btn)
        layout.addLayout(btn_row)
        self._apply_theme_styles()

    def _apply_theme_styles(self):
        if getattr(self, "_applying_theme", False):
            return
        self._applying_theme = True
        try:
            active_theme = _active_qt_theme()
            tokens = theme_palette_tokens(active_theme)
            self.setWindowIcon(themed_icon("font", theme=active_theme, color=tokens["info"], size=20))
            _set_label_themed_icon(self.header_icon_lbl, "font", theme=active_theme, color=tokens["info"], size=20)
            _apply_button_icon(self.save_btn, "check", theme=active_theme, tokens=tokens)
            _apply_button_icon(self.cancel_btn, "cancel", theme=active_theme, tokens=tokens)
            _style_dialog_elevated(self, active_theme)
        finally:
            self._applying_theme = False

    def changeEvent(self, event):
        super().changeEvent(event)
        if _is_theme_change_event(event):
            self._apply_theme_styles()

    @staticmethod
    def _font_choices():
        """Curated favorites first (including Comic Sans MS), then every font
        installed on the system, alphabetically."""
        preferred = [
            "Segoe UI", "Comic Sans MS", "Arial", "Verdana", "Tahoma",
            "Trebuchet MS", "Georgia", "Times New Roman", "Courier New",
            "Consolas", "Cascadia Mono", "Inter", "Roboto",
            "Segoe UI Variable Display",
        ]
        try:
            installed = set(QFontDatabase.families())
        except Exception:
            installed = set()
        choices = list(preferred)
        choices += sorted(f for f in installed if f not in choices)
        return choices

    def get_font_choice(self):
        return self.family_combo.currentText(), self.size_spin.value()


class ThemePreferencesDialog(QDialog):
    """Edit a safe, persistent Qt color theme without allowing malformed colors."""

    def __init__(self, current_theme=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Preferences - Themes and Colors")
        self.resize(620, 680)
        self.setMinimumSize(520, 500)
        self._draft = normalize_theme(current_theme)
        self._color_inputs = {}
        self._building = False
        self._build_ui()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        self.header_icon_lbl = QLabel(self)
        title_row.addWidget(self.header_icon_lbl)
        title = QLabel("Themes and colors")
        title.setStyleSheet("font-weight: 700;")
        title_row.addWidget(title, 1)
        layout.addLayout(title_row)

        summary = QLabel(
            "Choose a preset or edit individual colors. Invalid values are rejected, and Reset restores the pitch-black Dark theme."
        )
        summary.setObjectName("muted")
        summary.setWordWrap(True)
        layout.addWidget(summary)

        preset_row = QHBoxLayout()
        preset_row.addWidget(QLabel("Theme:"))
        self.preset_combo = QComboBox()
        self.preset_combo.addItems([*THEME_PRESETS.keys(), "Custom"])
        self.preset_combo.setCurrentText(theme_name(self._draft))
        self.preset_combo.currentTextChanged.connect(self._load_preset)
        preset_row.addWidget(self.preset_combo, 1)
        self.reset_btn = QPushButton("Reset theme")
        self.reset_btn.clicked.connect(self._reset_theme)
        preset_row.addWidget(self.reset_btn)
        layout.addLayout(preset_row)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        form_widget = QWidget()
        form = QFormLayout(form_widget)
        form.setContentsMargins(0, 0, 8, 0)
        form.setHorizontalSpacing(12)
        form.setVerticalSpacing(8)

        for key, label in THEME_COLOR_FIELDS:
            row = QWidget()
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.setSpacing(8)
            entry = QLineEdit(self._draft[key])
            entry.setMaxLength(7)
            entry.setPlaceholderText("#RRGGBB")
            entry.editingFinished.connect(self._mark_custom)
            choose = QPushButton("Choose")
            choose.clicked.connect(lambda _checked=False, field=key: self._choose_color(field))
            row_layout.addWidget(entry, 1)
            row_layout.addWidget(choose)
            form.addRow(QLabel(f"{label}:"), row)
            self._color_inputs[key] = entry

        scroll.setWidget(form_widget)
        layout.addWidget(scroll, 1)

        button_row = QHBoxLayout()
        button_row.addStretch(1)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.clicked.connect(self.reject)
        self.apply_btn = QPushButton("Apply and save")
        self.apply_btn.setObjectName("primary")
        self.apply_btn.clicked.connect(self._accept_theme)
        button_row.addWidget(self.cancel_btn)
        button_row.addWidget(self.apply_btn)
        layout.addLayout(button_row)
        self._apply_theme_styles()

    def _apply_theme_styles(self):
        if getattr(self, "_applying_theme", False):
            return
        self._applying_theme = True
        try:
            active_theme = _active_qt_theme()
            tokens = theme_palette_tokens(active_theme)
            _set_label_themed_icon(self.header_icon_lbl, "theme", theme=active_theme, color=tokens["info"], size=20)
            _apply_button_icon(self.reset_btn, "update", theme=active_theme, tokens=tokens)
            _apply_button_icon(self.cancel_btn, "cancel", theme=active_theme, tokens=tokens)
            _apply_button_icon(self.apply_btn, "check", theme=active_theme, tokens=tokens)
            _style_dialog_elevated(self, active_theme)
        finally:
            self._applying_theme = False

    def changeEvent(self, event):
        super().changeEvent(event)
        if _is_theme_change_event(event):
            self._apply_theme_styles()

    def _load_preset(self, preset_name):
        if self._building or preset_name not in THEME_PRESETS:
            return
        self._draft = normalize_theme(THEME_PRESETS[preset_name])
        self._set_inputs(self._draft)

    def _set_inputs(self, colors):
        self._building = True
        try:
            for key, _label in THEME_COLOR_FIELDS:
                self._color_inputs[key].setText(colors[key])
        finally:
            self._building = False

    def _mark_custom(self):
        if not self._building:
            self.preset_combo.setCurrentText("Custom")

    def _choose_color(self, key):
        current = self._color_inputs[key].text().strip()
        chosen = QColorDialog.getColor(QColor(current), self, f"Choose {key.replace('_', ' ')}")
        if chosen.isValid():
            self._color_inputs[key].setText(chosen.name().lower())
            self._mark_custom()

    def _reset_theme(self):
        self._draft = normalize_theme(THEME_PRESETS["Dark"])
        self._set_inputs(self._draft)
        self.preset_combo.setCurrentText("Dark")

    def _accept_theme(self):
        colors = {}
        for key, label in THEME_COLOR_FIELDS:
            value = self._color_inputs[key].text().strip()
            if not is_valid_theme_color(value):
                QMessageBox.warning(self, "Invalid color", f"{label} must be a color in the form #RRGGBB.")
                self._color_inputs[key].setFocus()
                return
            colors[key] = value.lower()
        self._draft = normalize_theme(colors)
        self.accept()

    def get_theme_settings(self):
        """Return the selected name and a complete validated theme dictionary."""
        return theme_name(self._draft), dict(self._draft)


class DownloadPlanDialog(QDialog):
    """Theme-aware pre-download execution plan inspector with live redacted CLI preview."""

    def __init__(self, config: dict | None, preview_meta: dict | None = None, parent=None):
        super().__init__(parent)
        from ...core.plan_preview import build_download_plan
        from ...services.i18n import t

        self._config = dict(config or {})
        self._preview_meta = dict(preview_meta) if isinstance(preview_meta, dict) else None
        self._plan = build_download_plan(
            self._config,
            self._preview_meta,
            include_secrets=False,
        )

        self.setObjectName("DownloadPlanDialog")
        self.setWindowTitle(t("plan.dialog_title", "Download Plan & yt-dlp Command"))
        self.resize(680, 540)
        self.setMinimumSize(520, 420)
        self._build_ui()

    @property
    def current_plan(self):
        """Return the currently rendered DownloadPlan snapshot."""
        return self._plan

    def _build_ui(self):
        from ...services.i18n import t

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        # Header row: status pill + title
        header_row = QHBoxLayout()
        header_row.setSpacing(10)

        self.mode_badge_lbl = QLabel(self)
        self.mode_badge_lbl.setObjectName("DownloadPlanModeBadge")
        header_row.addWidget(self.mode_badge_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self.title_lbl = QLabel(t("plan.header_title", "Pre-Download Execution Plan"), self)
        self.title_lbl.setObjectName("sectionTitle")
        header_row.addWidget(self.title_lbl, 1, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(header_row)

        # Summary & reason card
        summary_card = QFrame(self)
        summary_card.setObjectName("panel")
        summary_vbox = QVBoxLayout(summary_card)
        summary_vbox.setContentsMargins(14, 12, 14, 12)
        summary_vbox.setSpacing(8)

        self.format_summary_lbl = QLabel(t("plan.format_summary_lbl", "Matched Format"), summary_card)
        self.format_summary_lbl.setObjectName("muted")
        self.format_summary_val = QLabel(self._plan.format_summary, summary_card)
        self.format_summary_val.setWordWrap(True)
        self.format_summary_val.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.format_summary_val.setStyleSheet("font-weight: 600; background: transparent;")

        self.reason_lbl = QLabel(t("plan.execution_reason_lbl", "Execution Mode"), summary_card)
        self.reason_lbl.setObjectName("muted")
        self.reason_val = QLabel(self._plan.reason, summary_card)
        self.reason_val.setWordWrap(True)
        self.reason_val.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.reason_val.setStyleSheet("background: transparent;")

        summary_vbox.addWidget(self.format_summary_lbl)
        summary_vbox.addWidget(self.format_summary_val)
        summary_vbox.addWidget(self.reason_lbl)
        summary_vbox.addWidget(self.reason_val)
        layout.addWidget(summary_card)

        # Active overrides section (zero horizontal scrollbars)
        self.overrides_lbl = QLabel(t("plan.active_overrides_lbl", "Active Overrides"), self)
        self.overrides_lbl.setObjectName("muted")
        layout.addWidget(self.overrides_lbl)

        self.overrides_list = QListWidget(self)
        self.overrides_list.setObjectName("DownloadPlanOverrides")
        self.overrides_list.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.overrides_list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.overrides_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.overrides_list.setWordWrap(True)
        self.overrides_list.setMaximumHeight(110)
        if self._plan.active_overrides:
            for item_text in self._plan.active_overrides:
                QListWidgetItem(f"• {item_text}", self.overrides_list)
        else:
            placeholder = QListWidgetItem(
                t("plan.no_overrides", "None — using direct stream defaults"),
                self.overrides_list,
            )
            placeholder.setFlags(Qt.ItemFlag.NoItemFlags)
        layout.addWidget(self.overrides_list)

        # Raw yt-dlp CLI command header + [Include Secrets] toggle
        cli_header = QHBoxLayout()
        cli_header.setSpacing(10)
        self.cli_lbl = QLabel(t("plan.raw_cli_lbl", "Raw yt-dlp Command"), self)
        self.cli_lbl.setObjectName("sectionTitle")
        cli_header.addWidget(self.cli_lbl)

        self.redacted_badge = QLabel(t("plan.secrets_redacted", "Secrets redacted"), self)
        self.redacted_badge.setObjectName("muted")
        cli_header.addWidget(self.redacted_badge)
        cli_header.addStretch(1)

        self.include_secrets_check = QCheckBox(t("plan.include_secrets", "Include Secrets"), self)
        self.include_secrets_check.setChecked(False)
        self.include_secrets_check.setToolTip(
            t(
                "plan.include_secrets_tooltip",
                "Reveal proxy credentials and cookie file paths in the command preview.",
            )
        )
        self.include_secrets_check.toggled.connect(self._on_include_secrets_toggled)
        cli_header.addWidget(self.include_secrets_check)
        layout.addLayout(cli_header)

        # Monospace command preview box (zero horizontal scrollbars)
        self.cli_box = QPlainTextEdit(self)
        self.cli_box.setObjectName("DownloadPlanCliBox")
        self.cli_box.setReadOnly(True)
        self.cli_box.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.cli_box.setWordWrapMode(QTextOption.WrapMode.WrapAnywhere)
        self.cli_box.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.cli_box.setMinimumHeight(110)
        layout.addWidget(self.cli_box, 1)

        # Footer buttons
        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)
        self.copy_cmd_btn = QPushButton(_escape_qt_amp(t("plan.copy_command", "Copy Command")), self)
        self.copy_cmd_btn.setObjectName("primary")
        self.copy_cmd_btn.clicked.connect(self._copy_command)
        btn_row.addWidget(self.copy_cmd_btn)

        btn_row.addStretch(1)

        self.close_btn = QPushButton(_escape_qt_amp(t("dialogs.close", "Close")), self)
        self.close_btn.clicked.connect(self.accept)
        btn_row.addWidget(self.close_btn)
        layout.addLayout(btn_row)

        self._render_plan()
        self._apply_theme_styles()

    def _render_plan(self):
        from ...services.i18n import t

        is_remux = self._plan.execution_mode == "instant_remux"
        badge_text = (
            t("plan.pill_instant_remux", "Instant Remux")
            if is_remux
            else t("plan.pill_reencode", "Re-Encode")
        )
        self.mode_badge_lbl.setText(badge_text)
        self.format_summary_val.setText(self._plan.format_summary)
        self.reason_val.setText(self._plan.reason)
        self.cli_box.setPlainText(self._plan.cli_command)
        self.redacted_badge.setVisible(bool(self._plan.has_redacted_secrets))

    def _on_include_secrets_toggled(self, checked: bool):
        from ...core.plan_preview import build_download_plan

        self._plan = build_download_plan(
            self._config,
            self._preview_meta,
            include_secrets=bool(checked),
        )
        self._render_plan()

    def _copy_command(self):
        from ...services.i18n import t

        clipboard = QApplication.clipboard()
        if clipboard is not None:
            parent_win = self.parent()
            if hasattr(parent_win, "suppress_clipboard_watcher"):
                parent_win.suppress_clipboard_watcher()
            elif hasattr(parent_win, "clipboard_watcher") and hasattr(
                parent_win.clipboard_watcher, "suppress_next_change"
            ):
                parent_win.clipboard_watcher.suppress_next_change()
            clipboard.setText(self.cli_box.toPlainText())
        self.copy_cmd_btn.setText(_escape_qt_amp(t("dialogs.copied", "Copied!")))

    def _apply_theme_styles(self):
        if getattr(self, "_applying_theme", False):
            return
        self._applying_theme = True
        try:
            active_theme = _active_qt_theme()
            tokens = theme_palette_tokens(active_theme)
            font_tokens = app_font_tokens()

            is_remux = self._plan.execution_mode == "instant_remux"
            bg = tokens["remux_bg"] if is_remux else tokens["transcode_bg"]
            fg = tokens["remux_fg"] if is_remux else tokens["transcode_fg"]
            border = tokens["remux_border"] if is_remux else tokens["transcode_border"]
            self.mode_badge_lbl.setStyleSheet(
                f"QLabel#DownloadPlanModeBadge {{ background: {bg}; color: {fg}; "
                f"border: 1px solid {border}; border-radius: 12px; "
                f"padding: 4px 10px; font-size: {font_tokens['pt_sm']}pt; font-weight: 600; }}"
            )

            mono = QFont(get_mono_font_family(), font_tokens["pt_sm"])
            self.cli_box.setFont(mono)
            _apply_button_icon(self.copy_cmd_btn, "copy", theme=active_theme, tokens=tokens)
            _apply_button_icon(self.close_btn, "check", theme=active_theme, tokens=tokens)
            _style_dialog_elevated(self, active_theme)
        finally:
            self._applying_theme = False

    def changeEvent(self, event):
        super().changeEvent(event)
        if _is_theme_change_event(event):
            self._apply_theme_styles()


class PowerCountdownDialog(QDialog):
    """Theme-aware countdown confirmation modal before sleep, hibernate, or shutdown."""

    def __init__(
        self,
        action: str,
        parent=None,
        *,
        countdown_seconds: int = 30,
        on_execute=None,
    ):
        super().__init__(parent)
        from ...services.i18n import t

        self.action = normalize_post_queue_action(action)
        if self.action not in ("sleep", "hibernate", "shutdown"):
            self.action = "shutdown"
        self._total_seconds = max(1, int(countdown_seconds))
        self._remaining_seconds = self._total_seconds
        self._on_execute = on_execute
        self._executed = False

        self.setModal(True)
        self.setWindowModality(Qt.WindowModality.ApplicationModal)
        self.setWindowTitle(t("power.dialog_title", "Scheduled Power Action"))
        self.setMinimumWidth(440)
        self.resize(460, 210)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        header_row = QHBoxLayout()
        header_row.setSpacing(10)
        self.icon_label = QLabel(self)
        header_row.addWidget(self.icon_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self.header_title_lbl = QLabel(
            t("power.header_title", "Queue Finished — Power Action Scheduled"),
            self,
        )
        self.header_title_lbl.setObjectName("sectionTitle")
        self.header_title_lbl.setWordWrap(True)
        header_row.addWidget(self.header_title_lbl, 1, Qt.AlignmentFlag.AlignVCenter)

        self.action_badge_lbl = QLabel(self._badge_label(), self)
        self.action_badge_lbl.setObjectName("PowerActionBadge")
        header_row.addWidget(self.action_badge_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(header_row)

        card = QFrame(self)
        card.setObjectName("panel")
        card_vbox = QVBoxLayout(card)
        card_vbox.setContentsMargins(14, 12, 14, 12)
        card_vbox.setSpacing(10)

        self.message_label = QLabel(self._formatted_message(), card)
        self.message_label.setWordWrap(True)
        self.message_label.setStyleSheet("background: transparent;")
        card_vbox.addWidget(self.message_label)

        self.countdown_bar = QProgressBar(card)
        self.countdown_bar.setRange(0, self._total_seconds)
        self.countdown_bar.setValue(self._remaining_seconds)
        self.countdown_bar.setTextVisible(False)
        self.countdown_bar.setFixedHeight(8)
        card_vbox.addWidget(self.countdown_bar)
        layout.addWidget(card)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)
        btn_row.addStretch(1)

        self.cancel_btn = QPushButton(t("dialogs.cancel", "Cancel"), self)
        self.cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(self.cancel_btn)

        self.execute_now_btn = QPushButton(t("power.execute_now", "Execute Now"), self)
        self.execute_now_btn.setObjectName("danger" if self.action == "shutdown" else "primary")
        self.execute_now_btn.clicked.connect(self._trigger_execute)
        btn_row.addWidget(self.execute_now_btn)
        layout.addLayout(btn_row)

        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._on_tick)
        self._timer.start()

        self._apply_theme_styles()

    @property
    def remaining_seconds(self) -> int:
        return self._remaining_seconds

    @property
    def executed(self) -> bool:
        return self._executed

    def _action_phrase(self) -> str:
        from ...services.i18n import t

        if self.action == "sleep":
            return t("power.action_sleep", "sleep")
        if self.action == "hibernate":
            return t("power.action_hibernate", "hibernate")
        return t("power.action_shutdown", "shut down")

    def _badge_label(self) -> str:
        from ...services.i18n import t

        if self.action == "sleep":
            return t("power.badge_sleep", "Sleep PC")
        if self.action == "hibernate":
            return t("power.badge_hibernate", "Hibernate PC")
        return t("power.badge_shutdown", "Shut down PC")

    def _formatted_message(self) -> str:
        from ...services.i18n import t

        return t(
            "power.countdown_msg",
            "All downloads finished. PC will {action} in {s}s.",
            action=self._action_phrase(),
            s=self._remaining_seconds,
        )

    def _on_tick(self) -> None:
        self._remaining_seconds = max(0, self._remaining_seconds - 1)
        self.message_label.setText(self._formatted_message())
        self.countdown_bar.setValue(self._remaining_seconds)
        if self._remaining_seconds <= 0:
            self._trigger_execute()

    def _trigger_execute(self) -> None:
        self._timer.stop()
        if not self._executed:
            self._executed = True
            if callable(self._on_execute):
                self._on_execute(self.action)
            else:
                execute_power_action(self.action)
        self.accept()

    def done(self, result: int) -> None:
        self._timer.stop()
        super().done(result)

    def closeEvent(self, event) -> None:
        self._timer.stop()
        super().closeEvent(event)

    def _apply_theme_styles(self) -> None:
        if getattr(self, "_applying_theme", False):
            return
        self._applying_theme = True
        try:
            active_theme = _active_qt_theme()
            tokens = theme_palette_tokens(active_theme)
            font_tokens = app_font_tokens()

            is_shutdown = self.action == "shutdown"
            badge_bg = tokens["danger_bg"] if is_shutdown else tokens["surface_2"]
            badge_fg = tokens["danger"] if is_shutdown else tokens["warning"]
            badge_border = tokens["danger_border"] if is_shutdown else tokens["border_strong"]
            icon_color = tokens["danger"] if is_shutdown else tokens["warning"]

            _set_label_themed_icon(self.icon_label, "alert", theme=active_theme, color=icon_color, size=24)
            self.action_badge_lbl.setStyleSheet(
                f"QLabel#PowerActionBadge {{ background: {badge_bg}; color: {badge_fg}; "
                f"border: 1px solid {badge_border}; border-radius: 10px; "
                f"padding: 3px 10px; font-size: {font_tokens['pt_sm']}pt; font-weight: 600; }}"
            )
            _apply_button_icon(self.cancel_btn, "cancel", theme=active_theme, tokens=tokens)
            exec_color = tokens["danger"] if is_shutdown else tokens["accent_text"]
            _apply_button_icon(
                self.execute_now_btn,
                "exit" if is_shutdown else "restart",
                theme=active_theme,
                tokens=tokens,
                color=exec_color,
            )
            _style_dialog_elevated(self, active_theme)
        finally:
            self._applying_theme = False

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if _is_theme_change_event(event):
            self._apply_theme_styles()


_OPTIONAL_TOOLCHAINS: tuple[tuple[str, str, tuple[str, ...], str], ...] = (
    ("ffmpeg", "FFmpeg", ("ffmpeg",), "-version"),
    ("gallery-dl", "gallery-dl", ("gallery-dl",), "--version"),
    (
        "imagemagick",
        "ImageMagick",
        ("magick.exe", "magick") if sys.platform == "win32" else ("magick", "convert"),
        "-version",
    ),
    ("pandoc", "Pandoc", ("pandoc",), "--version"),
    ("7zip", "7-Zip", ("7z", "7zz", "7za"), "i"),
    ("typst", "Typst", ("typst",), "--version"),
    ("libreoffice", "LibreOffice", ("soffice", "libreoffice"), "--version"),
)


def _probe_single_toolchain(
    key: str,
    display_name: str,
    candidates: tuple[str, ...],
    ver_flag: str,
    custom_path: str = "",
) -> tuple[str, bool, str, str]:
    """Probe a single optional toolchain binary and return (key, available, version_text, resolved_path)."""
    exe_path = ""
    custom = str(custom_path or "").strip()
    if custom and os.path.isfile(custom):
        if not (
            key == "imagemagick"
            and sys.platform == "win32"
            and os.path.basename(custom).lower() == "convert.exe"
        ):
            exe_path = custom
    elif key == "ffmpeg":
        try:
            from ...config.paths import get_default_ffmpeg_path

            detected = get_default_ffmpeg_path()
            if detected and os.path.isfile(detected):
                exe_path = detected
        except Exception:
            pass

    if not exe_path:
        for cand in candidates:
            if key == "imagemagick" and sys.platform == "win32" and cand.lower() in ("convert", "convert.exe"):
                continue
            found = shutil.which(cand)
            if found:
                if (
                    key == "imagemagick"
                    and sys.platform == "win32"
                    and os.path.basename(found).lower() == "convert.exe"
                ):
                    continue
                exe_path = found
                break

    if not exe_path and key == "gallery-dl":
        try:
            import importlib.metadata
            import importlib.util

            if importlib.util.find_spec("gallery_dl") is not None:
                try:
                    ver = importlib.metadata.version("gallery-dl")
                    return key, True, f"Ready ({ver})", "Python package (gallery_dl)"
                except importlib.metadata.PackageNotFoundError:
                    return key, True, "Ready (Python)", "Python package (gallery_dl)"
        except Exception:
            pass

    if not exe_path:
        return key, False, "Not detected", ""

    version_text = "Ready"
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        res = subprocess.run(
            [exe_path, ver_flag],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
            creationflags=creationflags,
        )
        out = (res.stdout or "") + "\n" + (res.stderr or "")
        first_line = next((ln.strip() for ln in out.splitlines() if ln.strip()), "")
        m = re.search(r"(\d+\.\d+(?:\.\d+)*)", first_line)
        if m:
            version_text = f"Ready ({m.group(1)})"
    except Exception:
        version_text = "Ready"

    return key, True, version_text, exe_path


class _ToolchainProbeSignals(QObject):
    ready = Signal(list)


class _ToolchainProbeRunnable(QRunnable):
    def __init__(self, overrides: dict[str, str], parent: QObject | None = None) -> None:
        super().__init__()
        self._overrides = dict(overrides)
        self.signals = _ToolchainProbeSignals(parent)

    def run(self) -> None:
        results = [
            _probe_single_toolchain(key, name, cands, flag, self._overrides.get(key, ""))
            for key, name, cands, flag in _OPTIONAL_TOOLCHAINS
        ]
        try:
            self.signals.ready.emit(results)
        except RuntimeError:
            pass


class OptionalToolchainsWidget(QWidget):
    """Compact read-only Optional Toolchains status table with custom binary path overrides."""

    toolchain_path_changed = Signal(str, str)

    def __init__(self, overrides: dict[str, str] | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("OptionalToolchainsWidget")
        self._overrides: dict[str, str] = {
            str(k): str(v) for k, v in (overrides or {}).items() if v
        }
        self._resolved_paths: dict[str, str] = {}
        self._status_availability: dict[str, bool] = {}
        self._row_by_key: dict[str, int] = {}
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        self.table = QTableWidget(len(_OPTIONAL_TOOLCHAINS), 4, self)
        self.table.setObjectName("OptionalToolchainsTable")
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.table.verticalHeader().setVisible(False)
        self.table.setHorizontalHeaderLabels(["Toolchain", "Status / Version", "Binary Path", ""])
        self.table.setFixedHeight(max(196, 28 * len(_OPTIONAL_TOOLCHAINS) + 30))

        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(3, 74)
        hdr.sectionResized.connect(self._on_section_resized)

        for row_idx, (key, display_name, _cands, _flag) in enumerate(_OPTIONAL_TOOLCHAINS):
            self._row_by_key[key] = row_idx
            self.table.setRowHeight(row_idx, 28)

            name_item = QTableWidgetItem(display_name)
            status_item = QTableWidgetItem("Checking...")
            path_item = QTableWidgetItem(self._overrides.get(key, "") or "Auto-detect")
            path_item.setData(Qt.ItemDataRole.ToolTipRole, self._overrides.get(key, "") or "Auto-detect")
            path_item.setData(Qt.ItemDataRole.UserRole, self._overrides.get(key, ""))

            self.table.setItem(row_idx, 0, name_item)
            self.table.setItem(row_idx, 1, status_item)
            self.table.setItem(row_idx, 2, path_item)

            browse_btn = QPushButton("Browse", self.table)
            browse_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            browse_btn.setStyleSheet("QPushButton { padding: 2px 8px; min-height: 20px; }")
            browse_btn.clicked.connect(lambda _c=False, k=key, dn=display_name: self._browse_toolchain(k, dn))
            self.table.setCellWidget(row_idx, 3, browse_btn)

        root.addWidget(self.table)

        footer = QHBoxLayout()
        footer.setContentsMargins(0, 0, 0, 0)
        footer.setSpacing(8)
        self.refresh_btn = QPushButton("Refresh Toolchains", self)
        self.refresh_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.refresh_btn.clicked.connect(self.refresh_probe)
        footer.addWidget(self.refresh_btn, 0, Qt.AlignmentFlag.AlignLeft)
        footer.addStretch(1)
        root.addLayout(footer)

        self.refresh_probe()

    def set_overrides(self, overrides: dict[str, str]) -> None:
        self._overrides = {str(k): str(v) for k, v in (overrides or {}).items() if v}
        self.refresh_probe()

    def overrides(self) -> dict[str, str]:
        return dict(self._overrides)

    def refresh_probe(self) -> None:
        runnable = _ToolchainProbeRunnable(self._overrides, parent=self)
        runnable.signals.ready.connect(self._on_probe_ready)
        self._pool.start(runnable)

    def refresh_theme(self, theme=None) -> None:
        resolved = normalize_theme(theme) if isinstance(theme, dict) else _active_qt_theme()
        tokens = theme_palette_tokens(resolved)
        for key, row_idx in self._row_by_key.items():
            if key not in self._status_availability:
                continue
            status_item = self.table.item(row_idx, 1)
            if status_item is not None:
                available = self._status_availability[key]
                status_item.setForeground(QColor(tokens["success"] if available else tokens["muted"]))

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if _is_theme_change_event(event):
            self.refresh_theme()

    def _on_probe_ready(self, results: list) -> None:
        tokens = theme_palette_tokens(_active_qt_theme())
        fm = QFontMetrics(self.table.font())
        col_w = max(80, self.table.columnWidth(2) - 10)
        for key, available, version_text, resolved_path in results:
            row_idx = self._row_by_key.get(key)
            if row_idx is None:
                continue
            self._resolved_paths[key] = resolved_path
            self._status_availability[key] = bool(available)
            status_item = self.table.item(row_idx, 1)
            if status_item is not None:
                status_item.setText(version_text)
                status_item.setForeground(QColor(tokens["success"] if available else tokens["muted"]))

            raw_path = self._overrides.get(key, "") or resolved_path or "Auto-detect"
            path_item = self.table.item(row_idx, 2)
            if path_item is not None:
                path_item.setData(Qt.ItemDataRole.UserRole, raw_path)
                path_item.setData(Qt.ItemDataRole.ToolTipRole, raw_path)
                path_item.setText(fm.elidedText(raw_path, Qt.TextElideMode.ElideMiddle, col_w))

    def _on_section_resized(self, logical_index: int, _old: int, _new: int) -> None:
        if logical_index != 2:
            return
        fm = QFontMetrics(self.table.font())
        col_w = max(80, self.table.columnWidth(2) - 10)
        for row_idx in range(self.table.rowCount()):
            item = self.table.item(row_idx, 2)
            if item is None:
                continue
            raw_path = str(item.data(Qt.ItemDataRole.UserRole) or item.text())
            item.setText(fm.elidedText(raw_path, Qt.TextElideMode.ElideMiddle, col_w))

    def _browse_toolchain(self, key: str, display_name: str) -> None:
        start_dir = self._overrides.get(key) or self._resolved_paths.get(key) or ""
        filt = "Executables (*.exe);;All Files (*.*)" if sys.platform == "win32" else "All Files (*)"
        chosen, _ = QFileDialog.getOpenFileName(self, f"Select {display_name} Binary", start_dir, filt)
        if chosen:
            self._overrides[key] = chosen
            self.toolchain_path_changed.emit(key, chosen)
            self.refresh_probe()






