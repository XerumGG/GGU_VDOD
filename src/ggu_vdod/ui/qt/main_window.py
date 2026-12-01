"""PySide6 main window providing 100% complete desktop downloader capabilities."""

import json
import logging
import os
import re
import sys
import time

from PySide6.QtCore import QEvent, Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QColor, QDesktopServices, QFont, QKeySequence, QPixmap
from PySide6.QtWidgets import (
    QApplication, QAbstractItemView, QButtonGroup, QCheckBox, QComboBox, QDialog, QFileDialog,
    QFrame, QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QMainWindow, QMenu, QMessageBox, QPlainTextEdit,
    QPushButton, QRadioButton, QScrollArea, QSizePolicy,
    QSystemTrayIcon, QTableWidget, QTableWidgetItem, QTabWidget, QToolButton,
    QVBoxLayout, QWidget,
)

from ...config.paths import (
    get_default_ffmpeg_path, get_default_output_dir,
)
from ...config.manager import settings_manager
from ...config.store import (
    compute_settings_fingerprint, load_history,
    save_history, update_history_entry,
)
from ...core.constants import (
    APP_NAME, AUDIO_OUTPUT_FORMATS, AUDIO_QUALITIES,
    CHANNEL_OPTIONS, COMPRESSION_OPTIONS,
    DEFAULT_KEY_BINDINGS, FRAME_RATE_OPTIONS,
    PREVIEW_HEIGHT, PREVIEW_WIDTH,
    SAMPLE_RATE_OPTIONS, SCROLL_SPEED_DEFAULT,
    VIDEO_CODEC_OPTIONS,
    VIDEO_OUTPUT_FORMATS, VIDEO_QUALITIES, VIDEO_RESOLUTION_OPTIONS,
    ZOOM_DEFAULT_PERCENT,
    ZOOM_STEP_PERCENT, clamp_scroll_speed, clamp_zoom_percent,
)
from ...core.version import DEVELOPMENT_BUILD_LABEL
from ...preview.metadata import download_thumbnail_bytes
from ...preview.service import fetch_preview
from ...services.cookies import inspect_netscape_cookie_file
from .account_panel import AccountSessionWidget
from .mailpit_inbox import MailpitTestInboxWidget
from .dialogs import (
    AboutDialog, BatchRecoveryDialog, DeepMediaInspectorDialog,
    ErrorAlertDialog, FontPreferencesDialog, HelpCenterDialog, KeyBindingsDialog, LibraryDialog,
    LinkHistoryDialog, SubtitleLanguagesDialog, SupportedPlatformsDialog,
    ThemePreferencesDialog, UpdateCheckDialog,
    _build_batch_recovery_report_compat, _format_batch_recovery_text_compat,
)
from ...services.i18n import SUPPORTED_LANGUAGES, i18n, t
from ...services.power import SleepInhibitor
from .icons import app_window_icon, media_placeholder_pixmap, themed_icon, tray_status_icon
from .theme import BASE_FONT_SIZE, apply_theme, normalize_theme, theme_palette_tokens
from .widgets import TransferStatusBar, detach_running_worker
from .update_banner import UpdateBanner

logger = logging.getLogger(__name__)

def _load_yt_dlp():
    """Import yt-dlp lazily so cold start does not pay for it before a download.
    Honors a module-level injection (used by tests to supply fakes)."""
    global yt_dlp
    if yt_dlp is not None:
        return yt_dlp
    try:
        import yt_dlp as _yt_dlp
    except ImportError:
        return None
    yt_dlp = _yt_dlp
    return yt_dlp


yt_dlp = None


class PreviewWorker(QThread):
    """Fetch media metadata off the Qt event loop."""
    preview_ready = Signal(int, object)
    preview_failed = Signal(int, str)

    def __init__(self, token, url, browser, cookies_file, proxy, parent=None):
        super().__init__(parent)
        self.token = token
        self.url = url
        self.browser = browser
        self.cookies_file = cookies_file
        self.proxy = proxy

    def run(self):
        from ...auth.sanitizer import sanitize_log_text

        try:
            preview = fetch_preview(self.url, self.browser, self.cookies_file, self.proxy)
            if not isinstance(preview, dict) or not preview:
                raise RuntimeError("Preview extractor returned no metadata.")
        except Exception as error:
            self.preview_failed.emit(self.token, sanitize_log_text(str(error) or type(error).__name__))
        else:
            self.preview_ready.emit(self.token, preview)


class ThumbnailDownloadWorker(QThread):
    """Download HQ thumbnail file asynchronously."""
    thumbnail_saved = Signal(str)
    thumbnail_failed = Signal(str)

    def __init__(self, thumbnail_url, title, output_dir, parent=None):
        super().__init__(parent)
        self.thumbnail_url = thumbnail_url
        self.title = title
        self.output_dir = output_dir

    def run(self):
        from ...auth.sanitizer import sanitize_log_text

        try:
            raw_bytes = download_thumbnail_bytes(self.thumbnail_url)
            if not raw_bytes:
                self.thumbnail_failed.emit("Failed to download thumbnail bytes from server.")
                return

            ext = ".jpg"
            if ".png" in self.thumbnail_url.lower():
                ext = ".png"
            elif ".webp" in self.thumbnail_url.lower():
                ext = ".webp"

            safe_title = re.sub(r'[\\/*?:"<>|]', '_', self.title or "thumbnail").strip(" .")
            if not safe_title or safe_title.upper() in {
                "CON", "PRN", "AUX", "NUL",
                *(f"{name}{i}" for name in ("COM", "LPT") for i in range(1, 10)),
            }:
                safe_title = "thumbnail"
            os.makedirs(self.output_dir, exist_ok=True)
            save_path = os.path.join(self.output_dir, f"{safe_title}_HQ{ext}")
            index = 1
            while os.path.exists(save_path):
                save_path = os.path.join(self.output_dir, f"{safe_title}_HQ ({index}){ext}")
                index += 1

            with open(save_path, "wb") as f:
                f.write(raw_bytes)

            self.thumbnail_saved.emit(save_path)
        except Exception as err:
            self.thumbnail_failed.emit(sanitize_log_text(str(err) or type(err).__name__))


class FormatListWorker(QThread):
    """Inspect all available formats without blocking the main Qt event loop."""

    formats_ready = Signal(list)
    formats_failed = Signal(str)

    def __init__(self, url, browser, cookies_file, proxy, parent=None):
        super().__init__(parent)
        self.url = url
        self.browser = browser
        self.cookies_file = cookies_file
        self.proxy = proxy

    def run(self):
        from ...auth.sanitizer import sanitize_log_text

        try:
            yt_dlp_mod = _load_yt_dlp()
            if not yt_dlp_mod:
                raise RuntimeError("yt-dlp library is missing.")
            options = {
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "remote_components": ["ejs:github"],
            }
            try:
                from ...config.paths import get_default_qjs_path
                qjs_bin = get_default_qjs_path()
                if qjs_bin and os.path.exists(qjs_bin):
                    options["js_runtimes"] = {"quickjs": {"path": qjs_bin}}
            except Exception as exc:
                logger.debug("QuickJS runtime detection skipped: %s", exc)
            try:
                from yt_dlp.networking.impersonate import ImpersonateTarget
                options["impersonate"] = ImpersonateTarget.from_str("chrome")
                options.setdefault("extractor_args", {})["generic"] = ["impersonate"]
            except Exception as exc:
                logger.debug("yt-dlp impersonation setup skipped: %s", exc)
            try:
                from ...download.engine import _inject_domain_auth
                _inject_domain_auth(options, self.url)
            except Exception as exc:
                logger.debug("Domain auth injection skipped for format list: %s", exc)
            if self.cookies_file and os.path.exists(self.cookies_file):
                options["cookiefile"] = self.cookies_file
            elif self.browser and self.browser not in ("None", "Custom cookies.txt file..."):
                options["cookiesfrombrowser"] = (self.browser.lower(),)
            if self.proxy:
                options["proxy"] = self.proxy

            try:
                with yt_dlp_mod.YoutubeDL(options) as ydl:
                    info = ydl.extract_info(self.url, download=False)
            except Exception as first_err:
                if "impersonate" in options:
                    fallback_opts = dict(options)
                    fallback_opts.pop("impersonate", None)
                    fallback_opts.pop("extractor_args", None)
                    with yt_dlp_mod.YoutubeDL(fallback_opts) as ydl:
                        info = ydl.extract_info(self.url, download=False)
                else:
                    raise first_err

            if not isinstance(info, dict):
                raise RuntimeError("Extractor returned no format metadata for this URL.")

            rows = []
            for item in info.get("formats") or []:
                rows.append({
                    "id": item.get("format_id", "?"),
                    "ext": item.get("ext", "?"),
                    "resolution": item.get("resolution") or item.get("format_note") or "audio",
                    "vcodec": item.get("vcodec", "none"),
                    "acodec": item.get("acodec", "none"),
                    "size": item.get("filesize") or item.get("filesize_approx"),
                })
            self.formats_ready.emit(rows)
        except Exception as error:
            self.formats_failed.emit(sanitize_log_text(str(error) or type(error).__name__))



from ...download.engine import (
    DownloadEngine,
    expand_playlist_urls,
    kill_own_ffmpeg_children as _kill_own_ffmpeg_children,
)


class QtDownloadWorker(QThread):
    """Thin Qt adapter: owns a DownloadEngine and maps its events to signals."""
    log_emitted = Signal(str)
    progress_updated = Signal(dict)
    status_updated = Signal(str)
    items_planned = Signal(list)  # list of (title, url) after playlist expansion
    item_started = Signal(str, int, int)
    item_finished = Signal(str, bool, str, object)
    error_occurred = Signal(str, str)
    queue_completed = Signal(int, int)

    def __init__(self, urls, settings, parent=None):
        super().__init__(parent)
        self.urls = list(urls)
        self.settings = dict(settings or {})
        self.cancelled = False
        self._current_index = 0
        self._current_url = ""
        self.expanded_items = []
        worker = self

        def _emit_item_finished(url, succeeded, format_type, result):
            worker.item_finished.emit(
                url,
                bool(succeeded),
                str(format_type or worker.settings.get("format", "video")),
                dict(result) if isinstance(result, dict) else {},
            )

        class _Engine(DownloadEngine):
            def _on_item_started(self, url, index, total):
                worker._current_index = index
                worker._current_url = url
                worker.item_started.emit(url, index, total)

        import inspect
        engine_kwargs = {
            "log": self.log_emitted.emit,
            "status": self.status_updated.emit,
            "progress": lambda data: self.progress_updated.emit({
                "item_index": worker._current_index,
                "url": worker._current_url,
                **data,
            }),
            "error": self.error_occurred.emit,
            "cancel": lambda: self.cancelled,
        }
        if "on_item_finished" in inspect.signature(DownloadEngine.__init__).parameters:
            engine_kwargs["on_item_finished"] = _emit_item_finished
        else:
            def _fallback_item_finished(self_eng, url, success, format_type=None, result=None):
                _emit_item_finished(
                    url,
                    success,
                    format_type or worker.settings.get("format", "video"),
                    result if isinstance(result, dict) else getattr(self_eng, "last_result", {}),
                )
            _Engine._on_item_finished = _fallback_item_finished

        self.engine = _Engine(self.settings, **engine_kwargs)

    def cancel(self):
        self.cancelled = True

    def run(self):
        success_count = 0
        failure_count = 0
        try:
            # The checkbox is the source of truth.  When it is checked, the
            # selected video remains one item even if the URL contains a
            # playlist parameter.
            if not self.settings.get("single_only", True):
                pairs = expand_playlist_urls(
                    self.urls,
                    log=self.log_emitted.emit,
                    settings=self.settings,
                )
                self.expanded_items = pairs
                self.urls = [url for _title, url in pairs]
                self.items_planned.emit(pairs)
            success_count, failure_count = self.engine.run_queue(self.urls)
        except Exception as error:
            failure_count = max(1, len(self.urls))
            self.log_emitted.emit(f"[ERROR] Download worker stopped unexpectedly: {error}")
            self.error_occurred.emit("", str(error))
        finally:
            self.status_updated.emit("Ready.")
            self.queue_completed.emit(success_count, failure_count)

    def _process_single_url(self, url, settings):
        self.engine.process_url(url, dict(settings))

class UpdateFetchWorker(QThread):
    """Check GitHub for a newer release off the UI thread."""
    checked = Signal(object)
    failed = Signal(str)

    def run(self):
        try:
            from ...services import updates
            self.checked.emit(updates.fetch_latest_release())
        except Exception as error:
            self.failed.emit(str(error))


class UpdateDownloadWorker(QThread):
    """Stream the new setup exe with progress callbacks."""
    progressed = Signal(int, int, float)
    finished_ok = Signal(str)
    failed = Signal(str)

    def __init__(self, url, dest, parent=None, expected_sha256: str = ""):
        super().__init__(parent)
        self.url = url
        self.dest = dest
        self.expected_sha256 = str(expected_sha256 or "")
        self._is_cancelled = False

    def cancel(self):
        self._is_cancelled = True

    def run(self):
        try:
            from ...services import updates
            last_error = ""
            for _attempt in (1, 2):
                if self._is_cancelled:
                    return

                def _throttled_progress(done, total, speed_bps=0.0):
                    self.progressed.emit(done, total, float(speed_bps))

                try:
                    updates.download_installer(
                        self.url,
                        self.dest,
                        progress_cb=_throttled_progress,
                        should_stop=lambda: self._is_cancelled,
                    )
                    if self._is_cancelled:
                        return
                    if hasattr(updates, "verify_installer_detailed"):
                        ok, reason = updates.verify_installer_detailed(
                            self.dest, expected_sha256=self.expected_sha256
                        )
                    else:
                        ok = updates.verify_installer_file(
                            self.dest, expected_sha256=self.expected_sha256
                        )
                        reason = (
                            "the downloaded file failed verification "
                            "(incomplete download or a server error page, not an installer)"
                        )
                    if not ok:
                        raise RuntimeError(reason or "the downloaded file failed verification")
                    self.finished_ok.emit(self.dest)
                    return
                except InterruptedError:
                    return
                except Exception as error:
                    last_error = str(error) or type(error).__name__
                    if self._is_cancelled:
                        return
                    try:
                        if os.path.exists(self.dest):
                            os.remove(self.dest)
                    except Exception as rm_err:
                        logger.debug("Could not remove partial update installer %s: %s", self.dest, rm_err)
            self.failed.emit(last_error or "download failed")
        except Exception as error:
            if not self._is_cancelled:
                self.failed.emit(str(error))


class InstallerVerifyWorker(QThread):
    """Verify installer PE signature and SHA-256 off the UI thread."""
    verified = Signal(bool, str, str)

    def __init__(self, path: str, expected_sha256: str = "", parent=None):
        super().__init__(parent)
        self.path = path
        self.expected_sha256 = str(expected_sha256 or "")

    def run(self):
        from ...services import updates

        try:
            if hasattr(updates, "verify_installer_detailed"):
                ok, reason = updates.verify_installer_detailed(
                    self.path, expected_sha256=self.expected_sha256
                )
            else:
                ok = updates.verify_installer_file(
                    self.path, expected_sha256=self.expected_sha256
                )
                reason = "" if ok else "Downloaded file failed installer verification (invalid PE or SHA-256 mismatch)."
        except Exception as exc:
            ok = False
            reason = str(exc) or type(exc).__name__
        self.verified.emit(bool(ok), str(reason or ""), self.path)


class UninstallWipeWorker(QThread):
    """Wipe local config directory off the UI thread before uninstall/exit."""
    completed = Signal(str)

    def __init__(self, config_dir: str, parent=None):
        super().__init__(parent)
        self.config_dir = config_dir

    def run(self):
        import shutil

        try:
            if self.config_dir:
                shutil.rmtree(self.config_dir, ignore_errors=True)
            self.completed.emit("")
        except Exception as exc:
            self.completed.emit(str(exc) or type(exc).__name__)


class RestartCleanupWorker(QThread):
    """Terminate owned FFmpeg child processes off the UI thread before restart."""

    def run(self):
        try:
            _kill_own_ffmpeg_children()
        except Exception as exc:
            logger.warning("Failed stopping child ffmpeg processes before restart: %s", exc)


class QtMainWindow(QMainWindow):
    """Production PySide6 MainWindow for GGU_VDOD bringing 100% legacy parity."""

    def __init__(self, settings=None, persist_settings=True):
        super().__init__()
        if settings is None:
            self._config = settings_manager.snapshot()
        else:
            self._config = dict(settings)
        self._persist_settings = persist_settings
        self._preview_token = 0
        self._preview_workers = set()
        self._pending_preview_url = ""
        self._thumbnail_workers = set()
        self._format_workers = set()
        self._download_worker = None
        self._pending_error_alerts = []
        self._active_error_alert = None
        self._failed_this_run = []
        self._failed_by_url = {}
        self._suppressed_error_alerts = 0
        self._error_overflow_notified = False
        self._queue_rows = {}
        self._active_queue_url = ""
        self._current_preview_data = None
        self._cookie_file_approved = False
        self._cookie_summary = None
        self._verified_installer_meta = None
        self._verify_worker = None
        self._uninstall_worker = None
        self._restart_worker = None
        self._sleep_inhibitor = SleepInhibitor()
        self._tray_state = "idle"
        self._tray_icon = None
        self._tray_menu = None
        self._tray_hint_shown = False
        self._saved_quit_on_last_window_closed = None
        self._force_quit = False
        self._showing_preview_placeholder = True

        self._batch_urls = []
        self._batch_previews = {}
        self._current_batch_idx = 0
        self._ghost_step = 0

        self._ghost_timer = QTimer(self)
        self._ghost_timer.setInterval(180)
        self._ghost_timer.timeout.connect(self._on_ghost_pulse)

        self.zoom_percent = clamp_zoom_percent(self._config.get("zoom_percent", ZOOM_DEFAULT_PERCENT))
        self.base_font_size = self._clamp_font_size(self._config.get("font_size", BASE_FONT_SIZE))
        self.font_family = self._config.get("font_family") or "Segoe UI"

        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(500)
        self._preview_timer.timeout.connect(self._start_preview)

        self.setWindowTitle(APP_NAME)
        self.resize(1280, 880)
        self.setMinimumSize(900, 680)

        self._build_menu()
        self._build_content()
        self._init_tray_icon()
        self._restore_settings()
        self._connect_ui()
        self._apply_preferences()
        self._i18n_connected = False
        try:
            i18n.language_changed.connect(self._retranslate_ui)
            self._i18n_connected = True
        except Exception as exc:
            logger.debug("Could not connect QtMainWindow i18n signal: %s", exc)

    def _build_menu(self):
        menubar = self.menuBar()

        # File Menu
        self.file_menu = menubar.addMenu(t("menu.file", "File"))
        self.new_list_act = QAction(t("menu.new_list", "New link list"), self)
        self.new_list_act.setShortcut(QKeySequence("Ctrl+N"))
        self.new_list_act.triggered.connect(self._new_link_list)
        self.file_menu.addAction(self.new_list_act)

        self.open_folder_act = QAction(t("menu.open_folder", "Open save folder"), self)
        self.open_folder_act.triggered.connect(self._open_output_folder)
        self.file_menu.addAction(self.open_folder_act)

        self.file_menu.addSeparator()
        self.import_file_act = QAction(t("menu.import_file", "Import link list from file..."), self)
        self.import_file_act.triggered.connect(self._import_links_from_file)
        self.file_menu.addAction(self.import_file_act)

        self.import_clip_act = QAction(t("menu.import_clip", "Import links from clipboard"), self)
        self.import_clip_act.triggered.connect(self._import_links_from_clipboard)
        self.file_menu.addAction(self.import_clip_act)

        self.export_failed_act = QAction(t("menu.export_failed", "Export failed links..."), self)
        self.export_failed_act.triggered.connect(self._export_failed_links)
        self.file_menu.addAction(self.export_failed_act)

        self.file_menu.addSeparator()
        self.history_act = QAction(t("menu.history", "Link history..."), self)
        self.history_act.setShortcut(QKeySequence("Ctrl+H"))
        self.history_act.triggered.connect(self._show_history_dialog)
        self.file_menu.addAction(self.history_act)

        self.file_menu.addSeparator()
        self.minimize_to_tray_menu_act = QAction(t("menu.minimize_to_tray", "Hide to System Tray"), self)
        self.minimize_to_tray_menu_act.triggered.connect(lambda _checked=False: self.hide_to_tray(show_message=True))
        self.file_menu.addAction(self.minimize_to_tray_menu_act)

        self.exit_act = QAction(t("menu.exit", "Exit"), self)
        self.exit_act.setShortcut(QKeySequence("Alt+F4"))
        self.exit_act.triggered.connect(lambda _checked=False: self.force_close())
        self.file_menu.addAction(self.exit_act)

        # Edit Menu
        self.edit_menu = menubar.addMenu(t("menu.edit", "Edit"))
        self.undo_act = QAction(t("menu.undo", "Undo"), self)
        self.undo_act.setShortcut(QKeySequence.Undo)
        self.undo_act.triggered.connect(lambda: self._edit_focused("undo"))
        self.edit_menu.addAction(self.undo_act)

        self.redo_act = QAction(t("menu.redo", "Redo"), self)
        self.redo_act.setShortcut(QKeySequence.Redo)
        self.redo_act.triggered.connect(lambda: self._edit_focused("redo"))
        self.edit_menu.addAction(self.redo_act)

        self.edit_menu.addSeparator()
        self.cut_act = QAction(t("menu.cut", "Cut"), self)
        self.cut_act.setShortcut(QKeySequence.Cut)
        self.cut_act.triggered.connect(lambda: self._edit_focused("cut"))
        self.edit_menu.addAction(self.cut_act)

        self.copy_act = QAction(t("menu.copy", "Copy"), self)
        self.copy_act.setShortcut(QKeySequence.Copy)
        self.copy_act.triggered.connect(lambda: self._edit_focused("copy"))
        self.edit_menu.addAction(self.copy_act)

        self.paste_act = QAction(t("menu.paste", "Paste"), self)
        self.paste_act.setShortcut(QKeySequence.Paste)
        self.paste_act.triggered.connect(lambda: self._edit_focused("paste"))
        self.edit_menu.addAction(self.paste_act)

        self.select_all_act = QAction(t("menu.select_all", "Select all"), self)
        self.select_all_act.setShortcut(QKeySequence.SelectAll)
        self.select_all_act.triggered.connect(lambda: self._edit_focused("select_all"))
        self.edit_menu.addAction(self.select_all_act)

        self.edit_menu.addSeparator()
        self.pref_bindings_act = QAction(t("menu.pref_bindings", "Preferences - Key bindings and scroll speed..."), self)
        self.pref_bindings_act.triggered.connect(self._show_key_bindings_dialog)
        self.edit_menu.addAction(self.pref_bindings_act)

        self.pref_font_act = QAction(t("menu.pref_font", "Preferences - UI Font panel..."), self)
        self.pref_font_act.triggered.connect(self._show_font_dialog)
        self.edit_menu.addAction(self.pref_font_act)

        self.pref_theme_act = QAction(t("menu.pref_theme", "Preferences - Themes and colors..."), self)
        self.pref_theme_act.triggered.connect(self._show_theme_dialog)
        self.edit_menu.addAction(self.pref_theme_act)

        self.audio_alerts_act = QAction(t("settings.audio_alerts", "Audio Error & Completion Alerts"), self)
        self.audio_alerts_act.setCheckable(True)
        self.audio_alerts_act.setChecked(bool(self._config.get("audio_alerts", True)))
        self.audio_alerts_act.setToolTip("Play audible error cues and completion notification chimes.")
        self.audio_alerts_act.toggled.connect(self._on_audio_alerts_toggled)
        self.edit_menu.addAction(self.audio_alerts_act)

        self.minimize_to_tray_act = QAction(t("menu.tray_mode_toggle", "Minimize to Tray on Close"), self)
        self.minimize_to_tray_act.setCheckable(True)
        self.minimize_to_tray_act.setChecked(bool(self._config.get("minimize_to_tray", False)))
        self.minimize_to_tray_act.toggled.connect(self._on_minimize_to_tray_toggled)
        self.edit_menu.addAction(self.minimize_to_tray_act)

        self.tray_notifications_act = QAction(t("menu.tray_notifications_toggle", "Tray Completion Notifications"), self)
        self.tray_notifications_act.setCheckable(True)
        self.tray_notifications_act.setChecked(bool(self._config.get("tray_notifications", True)))
        self.tray_notifications_act.toggled.connect(self._on_tray_notifications_toggled)
        self.edit_menu.addAction(self.tray_notifications_act)

        self.prevent_sleep_act = QAction(t("menu.prevent_sleep_toggle", "Prevent System Sleep While Downloading"), self)
        self.prevent_sleep_act.setCheckable(True)
        self.prevent_sleep_act.setChecked(bool(self._config.get("prevent_sleep", True)))
        self.prevent_sleep_act.toggled.connect(self._on_prevent_sleep_toggled)
        self.edit_menu.addAction(self.prevent_sleep_act)

        self.edit_menu.addSeparator()
        self.restart_act = QAction(t("menu.restart", "Force restart application (reboot)"), self)
        self.restart_act.setShortcut(QKeySequence("Ctrl+Shift+`"))
        self.restart_act.setToolTip("Saves state, kills lingering background processes, and cleanly restarts the application.")
        self.restart_act.triggered.connect(self._force_restart_app)
        self.edit_menu.addAction(self.restart_act)

        # View Menu
        self.view_menu = menubar.addMenu(t("menu.view", "View"))
        self.library_act = QAction(t("menu.library", "Downloaded content library..."), self)
        self.library_act.setShortcut(QKeySequence("Ctrl+L"))
        self.library_act.triggered.connect(self._show_library_dialog)
        self.view_menu.addAction(self.library_act)

        self.inspect_act = QAction(t("menu.inspect", "Inspect local file / stream details..."), self)
        self.inspect_act.setShortcut(QKeySequence("Ctrl+I"))
        self.inspect_act.setToolTip("Inspect video, audio, and container streams using FFprobe.")
        self.inspect_act.triggered.connect(self._show_media_inspector)
        self.view_menu.addAction(self.inspect_act)

        self.view_menu.addSeparator()
        self.zoom_in_act = QAction(t("menu.zoom_in", "Zoom in"), self)
        self.zoom_in_act.setShortcut(QKeySequence("Ctrl++"))
        self.zoom_in_act.triggered.connect(lambda: self._change_zoom(ZOOM_STEP_PERCENT))
        self.view_menu.addAction(self.zoom_in_act)

        self.zoom_in_eq_act = QAction("Zoom in (=)", self)
        self.zoom_in_eq_act.setShortcut(QKeySequence("Ctrl+="))
        self.zoom_in_eq_act.triggered.connect(lambda: self._change_zoom(ZOOM_STEP_PERCENT))
        self.addAction(self.zoom_in_eq_act)

        self.zoom_out_act = QAction(t("menu.zoom_out", "Zoom out"), self)
        self.zoom_out_act.setShortcut(QKeySequence("Ctrl+-"))
        self.zoom_out_act.triggered.connect(lambda: self._change_zoom(-ZOOM_STEP_PERCENT))
        self.view_menu.addAction(self.zoom_out_act)

        self.zoom_reset_act = QAction(t("menu.zoom_reset", "Reset zoom"), self)
        self.zoom_reset_act.setShortcut(QKeySequence("Ctrl+0"))
        self.zoom_reset_act.triggered.connect(lambda: self._apply_zoom(ZOOM_DEFAULT_PERCENT))
        self.view_menu.addAction(self.zoom_reset_act)
        self._zoom_actions = {
            "zoom_in": (self.zoom_in_act, self.zoom_in_eq_act),
            "zoom_out": (self.zoom_out_act,),
            "zoom_reset": (self.zoom_reset_act,),
        }

        # Help Menu
        self.help_menu = menubar.addMenu(t("menu.help", "Help"))
        self.help_center_act = QAction(t("menu.help_center", "Help center"), self)
        self.help_center_act.triggered.connect(self._show_help_dialog)
        self.help_menu.addAction(self.help_center_act)

        self.platforms_act = QAction(t("menu.platforms", "Supported platforms and extractors..."), self)
        self.platforms_act.triggered.connect(self._show_supported_platforms_dialog)
        self.help_menu.addAction(self.platforms_act)

        self.updates_act = QAction(t("menu.updates", "Check for updates & dependencies..."), self)
        self.updates_act.triggered.connect(self._show_updates_dialog)
        self.help_menu.addAction(self.updates_act)

        self.about_menu = menubar.addMenu(t("menu.about", "About"))
        self.about_act = QAction(t("menu.about_app", "About GGU_VDOD"), self)
        self.about_act.triggered.connect(self._show_about_dialog)
        self.about_menu.addAction(self.about_act)

        # Language Selection Menu
        self.lang_menu = menubar.addMenu(t("menu.language", "Language"))
        self._lang_actions = {}
        saved_lang = self._config.get("language", "en")
        for code, label in SUPPORTED_LANGUAGES.items():
            act = QAction(label, self)
            act.setCheckable(True)
            act.setChecked(saved_lang == code)
            act.triggered.connect(lambda checked, c=code: self._change_language(c))
            self.lang_menu.addAction(act)
            self._lang_actions[code] = act

        # Header actions live on the menu bar row itself (top-right corner) so
        # they share the menubar height and inherit its font size.
        corner = QWidget(self)
        corner_row = QHBoxLayout(corner)
        corner_row.setContentsMargins(0, 0, 8, 0)
        corner_row.setSpacing(6)

        self.uninstall_btn = QPushButton(t("home.uninstall_btn", "Uninstall"))
        self.uninstall_btn.setToolTip("Remove GGU_VDOD from this computer. Optionally wipe settings, sessions, and history.")
        self.uninstall_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.uninstall_btn.clicked.connect(self._run_uninstall_flow)
        corner_row.addWidget(self.uninstall_btn)

        self.update_btn = QPushButton(t("home.update_btn", "Check for Updates"))
        self.update_btn.setToolTip("Download and install the latest version from GitHub Releases.")
        self.update_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.update_btn.clicked.connect(self._check_for_updates_clicked)
        corner_row.addWidget(self.update_btn)
        self._apply_corner_button_styles()

        menubar.setCornerWidget(corner, Qt.Corner.TopRightCorner)

    def _build_content(self):
        root = QWidget()
        main_vbox = QVBoxLayout(root)
        main_vbox.setContentsMargins(0, 0, 0, 0)
        main_vbox.setSpacing(0)

        # Update Banner
        self.update_banner = UpdateBanner(self)
        self.update_banner.download_requested.connect(self._start_update_download)
        self.update_banner.cancel_requested.connect(self._cancel_update_download)
        self.update_banner.install_requested.connect(self._launch_update)
        main_vbox.addWidget(self.update_banner)

        # Scroll Area for main content
        self.content_scroll = QScrollArea()
        self.content_scroll.setWidgetResizable(True)
        self.content_scroll.setFrameShape(QFrame.NoFrame)

        scroll_content = QWidget()
        layout = QVBoxLayout(scroll_content)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(14)

        # Header Title
        self.page_title_lbl = QLabel(t("app.title", APP_NAME))
        self.page_title_lbl.setObjectName("pageTitle")
        self.page_title_lbl.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self.subtitle_lbl = QLabel(t("app.subtitle", "Paste one or more video links below (one per line)"))
        self.subtitle_lbl.setObjectName("muted")
        self.subtitle_lbl.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self.subtitle_lbl.setWordWrap(True)
        layout.addWidget(self.page_title_lbl)
        layout.addWidget(self.subtitle_lbl)

        # URL Text Box
        self.url_text = QPlainTextEdit()
        self.url_text.setPlaceholderText("https://www.youtube.com/watch?v=...")
        self.url_text.setMinimumHeight(120)
        self.url_text.setToolTip("Paste one or multiple video/audio URLs (one per line) or playlist links here.")
        layout.addWidget(self.url_text)

        # Video Preview Box
        preview = QFrame()
        preview.setObjectName("panel")
        preview_layout = QVBoxLayout(preview)
        preview_layout.setContentsMargins(16, 12, 16, 12)
        preview_hdr_row = QHBoxLayout()
        self.preview_title_lbl = QLabel(t("home.preview_title", "Video preview"))
        self.preview_title_lbl.setObjectName("muted")
        self.preview_title_lbl.setStyleSheet("font-weight: 600;")
        preview_hdr_row.addWidget(self.preview_title_lbl)
        preview_hdr_row.addStretch(1)

        self.prev_batch_btn = QPushButton(t("preview.prev", "◄ Prev"))
        self.prev_batch_btn.setMinimumWidth(75)
        self.prev_batch_btn.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        self.prev_batch_btn.setEnabled(False)
        self.prev_batch_btn.setToolTip("Show preview for previous link in batch.")
        self.prev_batch_btn.clicked.connect(self._nav_prev_batch)

        self.batch_counter_lbl = QLabel(t("preview.item_counter", "Item 0 / 0", current=0, total=0))
        self.batch_counter_lbl.setMinimumWidth(84)
        self.batch_counter_lbl.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)
        self.batch_counter_lbl.setObjectName("muted")
        self.batch_counter_lbl.setStyleSheet("font-weight: 600; padding: 0 6px;")

        self.next_batch_btn = QPushButton(t("preview.next", "Next ►"))
        self.next_batch_btn.setMinimumWidth(75)
        self.next_batch_btn.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        self.next_batch_btn.setEnabled(False)
        self.next_batch_btn.setToolTip("Show preview for next link in batch.")
        self.next_batch_btn.clicked.connect(self._nav_next_batch)

        preview_hdr_row.addWidget(self.prev_batch_btn)
        preview_hdr_row.addWidget(self.batch_counter_lbl)
        preview_hdr_row.addWidget(self.next_batch_btn)
        preview_layout.addLayout(preview_hdr_row)

        preview_body = QHBoxLayout()
        self.preview_image = QLabel(t("preview.no_preview", "No preview"))
        self.preview_image.setObjectName("previewImage")
        self.preview_image.setFixedSize(PREVIEW_WIDTH, PREVIEW_HEIGHT)
        self.preview_image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._show_preview_placeholder()
        preview_body.addWidget(self.preview_image)

        preview_text_vbox = QVBoxLayout()
        self.preview_title = QLabel(t("preview.title_placeholder", "Paste a link to preview it"))
        self.preview_title.setObjectName("sectionTitle")
        self.preview_title.setWordWrap(True)
        self.preview_source = QLabel(t("preview.source_waiting", "Source: waiting for a link"))
        self.preview_source.setObjectName("muted")
        self.preview_source.setWordWrap(True)
        self.preview_details = QLabel(t("preview.details_placeholder", "Title, duration, uploader, and platform will appear here."))
        self.preview_details.setObjectName("muted")
        self.preview_details.setWordWrap(True)

        self.download_thumbnail_btn = QPushButton(t("preview.download_thumb_btn", "Download thumbnail (HQ)"))
        self.download_thumbnail_btn.setEnabled(False)
        self.download_thumbnail_btn.setMinimumWidth(180)
        self.download_thumbnail_btn.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        self.download_thumbnail_btn.setToolTip("Save high-resolution thumbnail image for the previewed video.")
        self.download_thumbnail_btn.clicked.connect(self._download_thumbnail_file)

        self.preview_status = QLabel("Waiting for a link")
        self.preview_status.setObjectName("muted")
        self.preview_status.setWordWrap(True)

        preview_text_vbox.addWidget(self.preview_title)
        preview_text_vbox.addWidget(self.preview_source)
        preview_text_vbox.addWidget(self.preview_details)
        preview_text_vbox.addWidget(self.download_thumbnail_btn)
        preview_text_vbox.addWidget(self.preview_status)
        preview_text_vbox.addStretch(1)

        preview_body.addLayout(preview_text_vbox, 1)
        preview_layout.addLayout(preview_body)
        layout.addWidget(preview)

        # Format & Quality Options Panel
        fmt_panel = QFrame()
        fmt_panel.setObjectName("panel")
        fmt_grid = QGridLayout(fmt_panel)
        fmt_grid.setContentsMargins(16, 14, 16, 14)
        fmt_grid.setHorizontalSpacing(16)
        fmt_grid.setVerticalSpacing(10)

        self.video_radio = QRadioButton("Video")
        self.audio_radio = QRadioButton("Audio only")
        self.video_radio.setChecked(True)
        self.video_radio.setToolTip("Download video streams with selectable resolution.")
        self.audio_radio.setToolTip("Extract audio tracks and convert to MP3, M4A, WAV, FLAC, OPUS, etc.")
        self.format_group = QButtonGroup(self)
        self.format_group.addButton(self.video_radio)
        self.format_group.addButton(self.audio_radio)

        self.single_only_check = QCheckBox("Only download this video (ignore playlist)")
        self.single_only_check.setChecked(True)
        self.single_only_check.setToolTip("Ignore playlist context and download only the specific video link.")

        self.quality_combo = QComboBox()
        self.quality_combo.addItems(VIDEO_QUALITIES)
        self.quality_combo.setToolTip("Select desired video resolution (e.g. 2160p 4K, 1080p, 720p, 480p) or audio bitrate.")

        self.output_format_combo = QComboBox()
        self.output_format_combo.addItems(VIDEO_OUTPUT_FORMATS)
        self.output_format_combo.setToolTip("Select output container format (MP4, MKV, MP3, WAV, etc.).")

        self.quality_lbl_widget = QLabel(t("home.quality_lbl", "Quality:"))
        self.save_as_lbl_widget = QLabel(t("home.save_as_lbl", "Save as:"))

        fmt_grid.addWidget(self.video_radio, 0, 0)
        fmt_grid.addWidget(self.audio_radio, 0, 1)
        fmt_grid.addWidget(self.quality_lbl_widget, 1, 0)
        fmt_grid.addWidget(self.quality_combo, 1, 1)
        fmt_grid.addWidget(self.save_as_lbl_widget, 2, 0)
        fmt_grid.addWidget(self.output_format_combo, 2, 1)
        fmt_grid.addWidget(self.single_only_check, 3, 0, 1, 3)
        fmt_grid.setColumnStretch(2, 1)
        layout.addWidget(fmt_panel)

        # Save Folder Picker Panel
        save_panel = QFrame()
        save_panel.setObjectName("panel")
        save_row = QHBoxLayout(save_panel)
        save_row.setContentsMargins(16, 12, 16, 12)
        save_row.setSpacing(12)
        self.output_path = QLineEdit()
        self.output_path.setPlaceholderText("Save folder")
        self.output_path.setToolTip("Destination folder where downloaded media files will be saved.")
        self.browse_button = QPushButton("Browse…")
        self.browse_button.setToolTip("Browse and select a destination folder on your computer.")
        self.save_to_lbl_widget = QLabel(t("home.save_to_lbl", "Save to:"))
        save_row.addWidget(self.save_to_lbl_widget)
        save_row.addWidget(self.output_path, 1)
        save_row.addWidget(self.browse_button)
        layout.addWidget(save_panel)

        # ------------------ Complex & Advanced Options Card Header ------------------
        adv_header_frame = QFrame()
        adv_header_frame.setObjectName("panel")
        adv_header_layout = QHBoxLayout(adv_header_frame)
        adv_header_layout.setContentsMargins(10, 4, 10, 4)

        self.adv_title_label = QLabel(t("home.adv_title", "Complex & Advanced Conversion Options"), self)
        self.adv_title_label.setStyleSheet("font-weight: 600;")

        self.advanced_toggle = QToolButton(self)
        self.advanced_toggle.setText(t("home.expand_advanced", "Expand [+]"))
        self.advanced_toggle.setCheckable(True)
        self.advanced_toggle.setToolTip("Expand or collapse advanced FFmpeg, cookie, proxy, subtitle, and codec settings.")

        self.complex_help_btn = QToolButton(self)
        self.complex_help_btn.setText(t("home.help_btn", "Help"))
        self.complex_help_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.complex_help_btn.setObjectName("primary")
        self.complex_help_btn.setToolTip("Click to view detailed explanations for all complex video, audio, codec, and network options.")
        self.complex_help_btn.clicked.connect(self._show_complex_options_help)

        adv_header_layout.addWidget(self.adv_title_label)
        adv_header_layout.addStretch(1)
        adv_header_layout.addWidget(self.advanced_toggle)
        adv_header_layout.addWidget(self.complex_help_btn)

        layout.addWidget(adv_header_frame)

        self.advanced_panel = QFrame()
        self.advanced_panel.setObjectName("panel")
        adv_vbox = QVBoxLayout(self.advanced_panel)
        adv_vbox.setContentsMargins(14, 12, 14, 12)
        adv_vbox.setSpacing(12)

        # ------------------ Box 1: FFmpeg location ------------------
        self.ffmpeg_box = QGroupBox(t("advanced.ffmpeg_group", "FFmpeg location (auto-detected - change only if needed)"))
        ffmpeg_layout = QVBoxLayout(self.ffmpeg_box)
        ffmpeg_row = QHBoxLayout()
        detected_ffmpeg = get_default_ffmpeg_path()
        self.ffmpeg_path_input = QLineEdit(detected_ffmpeg)
        self.ffmpeg_path_input.setPlaceholderText("Path to ffmpeg.exe")
        self.ffmpeg_path_input.setToolTip("Path to ffmpeg.exe binary for audio extraction, merging, and local re-encoding.")
        self.ffmpeg_browse_btn = QPushButton("Browse…")
        self.ffmpeg_browse_btn.setToolTip("Browse for ffmpeg.exe on your system.")
        self.ffmpeg_browse_btn.clicked.connect(self._choose_ffmpeg_file)
        ffmpeg_row.addWidget(self.ffmpeg_path_input, 1)
        ffmpeg_row.addWidget(self.ffmpeg_browse_btn)
        ffmpeg_layout.addLayout(ffmpeg_row)

        self.ffmpeg_status_label = QLabel()
        self._update_ffmpeg_status_label()
        ffmpeg_layout.addWidget(self.ffmpeg_status_label)
        adv_vbox.addWidget(self.ffmpeg_box)

        # ------------------ Box 2: Authentication and output options ------------------
        self.auth_box = QGroupBox(t("advanced.auth_group", "Authentication and output options"))
        auth_grid = QGridLayout(self.auth_box)
        auth_grid.setContentsMargins(12, 10, 12, 10)
        auth_grid.setHorizontalSpacing(14)
        auth_grid.setVerticalSpacing(8)

        self.cookie_browser_combo = QComboBox()
        self.cookie_browser_combo.addItems(["None", "chrome", "edge", "firefox", "brave", "vivaldi", "opera", "safari", "Custom cookies.txt file..."])
        self.cookie_browser_combo.setToolTip("Import browser cookies to bypass login screens or age restrictions.")

        cookie_row = QHBoxLayout()
        self.cookie_file_input = QLineEdit()
        self.cookie_file_input.setPlaceholderText("Path to cookies.txt")
        self.cookie_file_input.setToolTip("Validated Netscape-format cookies.txt file used only with your confirmation.")
        self.remember_cookie_path_check = QCheckBox("Remember path")
        self.remember_cookie_path_check.setToolTip("Save only the file path, never cookie contents. You will still confirm before use.")
        self.cookie_browse_btn = QPushButton("Browse…")
        self.cookie_browse_btn.setToolTip("Browse and select a cookies.txt file.")
        self.cookie_browse_btn.clicked.connect(self._choose_cookie_file)
        self.cookie_browse_btn.setText("Import and validate")
        cookie_row.addWidget(self.cookie_file_input, 1)
        cookie_row.addWidget(self.remember_cookie_path_check)
        cookie_row.addWidget(self.cookie_browse_btn)

        self.proxy_input = QLineEdit()
        self.proxy_input.setPlaceholderText("http://user:pass@host:port")
        self.proxy_input.setToolTip("Route downloads through HTTP/HTTPS/SOCKS proxy server.")

        self.check_library_btn = QPushButton("Check library updates")
        self.check_library_btn.setToolTip("Check for online updates to yt-dlp and FFmpeg core modules.")
        self.check_library_btn.clicked.connect(self._show_updates_dialog)

        self.browser_cookies_lbl = QLabel(t("advanced.cookie_browser", "Browser cookies:"))
        self.cookies_file_lbl = QLabel(t("advanced.cookies_file", "Cookies file:"))
        self.proxy_optional_lbl = QLabel(t("advanced.proxy_lbl", "Proxy (optional):"))

        auth_grid.addWidget(self.browser_cookies_lbl, 0, 0)
        auth_grid.addWidget(self.cookie_browser_combo, 0, 1)
        auth_grid.addWidget(self.cookies_file_lbl, 1, 0)
        auth_grid.addLayout(cookie_row, 1, 1, 1, 2)
        auth_grid.addWidget(self.proxy_optional_lbl, 2, 0)
        auth_grid.addWidget(self.proxy_input, 2, 1)
        auth_grid.addWidget(self.check_library_btn, 2, 2)

        # Subtitles row
        sub_row = QHBoxLayout()
        self.download_subs_check = QCheckBox("Download subtitles")
        self.download_subs_check.setToolTip("Download closed caption / subtitle files.")
        self.auto_subs_check = QCheckBox("Include auto-generated")
        self.auto_subs_check.setToolTip("Include automatically generated subtitle tracks.")
        self.sub_lang_input = QLineEdit("en.*")
        self.sub_lang_input.setMinimumWidth(100)
        self.sub_lang_input.setToolTip("Comma-separated language codes or regex patterns (e.g. en.*, es, fr).")
        self.sub_lang_pick_btn = QPushButton("Select Languages...")
        self.sub_lang_pick_btn.setToolTip("Open searchable multi-select dialog for choosing subtitle language codes.")
        self.sub_lang_pick_btn.clicked.connect(self._choose_subtitle_languages)
        self.sub_languages_lbl = QLabel(t("advanced.sub_langs", "Languages:"))
        sub_row.addWidget(self.download_subs_check)
        sub_row.addWidget(self.auto_subs_check)
        sub_row.addWidget(self.sub_languages_lbl)
        sub_row.addWidget(self.sub_lang_input)
        sub_row.addWidget(self.sub_lang_pick_btn)
        sub_row.addStretch(1)
        auth_grid.addLayout(sub_row, 3, 0, 1, 3)

        # Metadata row
        meta_row = QHBoxLayout()
        self.embed_metadata_check = QCheckBox("Embed metadata")
        self.embed_metadata_check.setChecked(True)
        self.embed_metadata_check.setToolTip("Embed media title, artist, uploader, and release tags directly into output files.")
        self.embed_thumb_check = QCheckBox("Embed thumbnail")
        self.embed_thumb_check.setToolTip("Embed video thumbnail image into output audio/video file cover art.")
        self.live_start_check = QCheckBox("Live: start from beginning")
        self.live_start_check.setToolTip("For ongoing live streams, start downloading from the beginning.")
        meta_row.addWidget(self.embed_metadata_check)
        meta_row.addWidget(self.embed_thumb_check)
        meta_row.addWidget(self.live_start_check)
        meta_row.addStretch(1)
        auth_grid.addLayout(meta_row, 4, 0, 1, 3)

        # Format ID row
        fmt_id_row = QHBoxLayout()
        self.exact_format_lbl = QLabel(t("advanced.custom_format", "Exact format ID(s) (optional):"))
        fmt_id_row.addWidget(self.exact_format_lbl)
        self.format_id_input = QLineEdit()
        self.format_id_input.setToolTip("Specify custom yt-dlp format codes (e.g. 137+140).")
        self.list_formats_btn = QPushButton("List formats")
        self.list_formats_btn.setToolTip("Fetch and display all available format IDs for the entered video URL.")
        self.list_formats_btn.clicked.connect(self._list_formats)
        fmt_id_row.addWidget(self.format_id_input, 1)
        fmt_id_row.addWidget(self.list_formats_btn)
        auth_grid.addLayout(fmt_id_row, 5, 0, 1, 3)

        adv_vbox.addWidget(self.auth_box)

        # ------------------ Box 3: Local conversion settings ------------------
        self.conv_box = QGroupBox(t("advanced.conversion_group", "Local conversion settings"))
        conv_grid = QGridLayout(self.conv_box)
        conv_grid.setContentsMargins(12, 10, 12, 10)
        conv_grid.setHorizontalSpacing(14)
        conv_grid.setVerticalSpacing(8)
        conv_grid.setColumnStretch(0, 0)
        conv_grid.setColumnStretch(1, 0)
        conv_grid.setColumnStretch(2, 0)
        conv_grid.setColumnStretch(3, 0)
        conv_grid.setColumnStretch(4, 1)

        self.video_codec_combo = QComboBox()
        self.video_codec_combo.addItems(VIDEO_CODEC_OPTIONS)
        self.video_codec_combo.setToolTip("Select video re-encoding codec (H.264, HEVC, VP9, AV1, ProRes, MPEG-4).")

        self.video_bitrate_input = QLineEdit()
        self.video_bitrate_input.setPlaceholderText("Auto (e.g. 8000k)")
        self.video_bitrate_input.setToolTip("Specify custom video bitrate (e.g. 8000k, 12M). Leave blank for auto.")

        self.resolution_combo = QComboBox()
        self.resolution_combo.addItems(VIDEO_RESOLUTION_OPTIONS)
        self.resolution_combo.setToolTip("Override video resolution scaling.")

        self.frame_rate_combo = QComboBox()
        self.frame_rate_combo.addItems(FRAME_RATE_OPTIONS)
        self.frame_rate_combo.setToolTip("Override video frame rate (FPS) during local re-encoding.")

        self.sample_rate_combo = QComboBox()
        self.sample_rate_combo.addItems(SAMPLE_RATE_OPTIONS)
        self.sample_rate_combo.setToolTip("Override audio sampling frequency (e.g. 44100 Hz, 48000 Hz).")

        self.channel_combo = QComboBox()
        self.channel_combo.addItems(CHANNEL_OPTIONS)
        self.channel_combo.setToolTip("Override audio channel layout (Source, Mono, Stereo).")

        self.compression_combo = QComboBox()
        self.compression_combo.addItems(COMPRESSION_OPTIONS)
        self.compression_combo.setToolTip("Set compression level for FLAC or OPUS audio encoders.")

        self.pattern_input = QLineEdit()
        self.pattern_input.setPlaceholderText("%(title)s [%(height)sp]")
        self.pattern_input.setToolTip("Customize output filename template pattern (e.g. %(title)s [%(height)sp]).")

        self.clean_sidecars_check = QCheckBox("Clean temporary sidecar files after conversion")
        self.clean_sidecars_check.setChecked(True)
        self.clean_sidecars_check.setToolTip("Automatically remove intermediate conversion files and sidecars after processing.")

        self.video_codec_lbl = QLabel(t("advanced.video_codec", "Video codec:"))
        self.video_bitrate_lbl = QLabel(t("advanced.video_bitrate", "Video bitrate:"))
        self.resolution_lbl = QLabel(t("advanced.resolution", "Resolution:"))
        self.fps_lbl = QLabel(t("advanced.fps", "FPS:"))
        self.sample_rate_lbl = QLabel(t("advanced.sample_rate", "Sample rate:"))
        self.channels_lbl = QLabel(t("advanced.channels", "Channels:"))
        self.compression_lbl = QLabel(t("advanced.compression", "Compression:"))
        self.clip_start_lbl = QLabel(t("home.start_time", "Clip start time:"))
        self.clip_end_lbl = QLabel(t("home.end_time", "Clip end time:"))
        self.pattern_lbl = QLabel(t("advanced.pattern_lbl", "Filename pattern (optional):"))

        conv_grid.addWidget(self.video_codec_lbl, 0, 0)
        conv_grid.addWidget(self.video_codec_combo, 0, 1)
        conv_grid.addWidget(self.video_bitrate_lbl, 0, 2)
        conv_grid.addWidget(self.video_bitrate_input, 0, 3)

        conv_grid.addWidget(self.resolution_lbl, 1, 0)
        conv_grid.addWidget(self.resolution_combo, 1, 1)
        conv_grid.addWidget(self.fps_lbl, 1, 2)
        conv_grid.addWidget(self.frame_rate_combo, 1, 3)

        conv_grid.addWidget(self.sample_rate_lbl, 2, 0)
        conv_grid.addWidget(self.sample_rate_combo, 2, 1)
        conv_grid.addWidget(self.channels_lbl, 2, 2)
        conv_grid.addWidget(self.channel_combo, 2, 3)

        self.start_time_input = QLineEdit()
        self.start_time_input.setPlaceholderText("00:00:00 or 90s")
        self.start_time_input.setToolTip("Clip start timestamp (e.g. 00:01:30 or 90s).")

        self.end_time_input = QLineEdit()
        self.end_time_input.setPlaceholderText("00:05:00 or 300s")
        self.end_time_input.setToolTip("Clip end timestamp (e.g. 00:03:45 or 225s).")

        conv_grid.addWidget(self.compression_lbl, 3, 0)
        conv_grid.addWidget(self.compression_combo, 3, 1)

        conv_grid.addWidget(self.clip_start_lbl, 4, 0)
        conv_grid.addWidget(self.start_time_input, 4, 1)
        conv_grid.addWidget(self.clip_end_lbl, 4, 2)
        conv_grid.addWidget(self.end_time_input, 4, 3)

        self.pattern_preset_combo = QComboBox()
        self.pattern_preset_combo.addItems([
            "Preset Organization Templates...",
            "Standard: %(title)s [%(height)sp]",
            "By Uploader / Channel: %(uploader)s/%(title)s",
            "By Upload Date: %(upload_date)s/%(title)s",
            "By Resolution Subfolder: %(height)sp/%(title)s",
            "By Playlist Name: %(playlist_title)s/%(playlist_index)s - %(title)s",
            "Title & Video ID: %(title)s (%(id)s)",
        ])
        self.pattern_preset_combo.setToolTip("Pick dynamic folder structure or filename template presets.")
        self.pattern_preset_combo.currentIndexChanged.connect(self._on_pattern_preset_changed)

        pattern_row = QHBoxLayout()
        pattern_row.addWidget(self.pattern_input, 1)
        pattern_row.addWidget(self.pattern_preset_combo)

        conv_grid.addWidget(self.pattern_lbl, 5, 0)
        conv_grid.addLayout(pattern_row, 5, 1, 1, 3)

        conv_grid.addWidget(self.clean_sidecars_check, 6, 0, 1, 4)

        adv_vbox.addWidget(self.conv_box)

        self.advanced_panel.setVisible(False)
        self.advanced_toggle.toggled.connect(lambda open_: self.advanced_panel.setVisible(open_))
        self.advanced_toggle.toggled.connect(
            lambda open_: self.advanced_toggle.setText(
                t("home.collapse_advanced", "Collapse [-]") if open_ else t("home.expand_advanced", "Expand [+]")
            )
        )
        layout.addWidget(self.advanced_panel)

        # Download Actions Row
        action_row = QHBoxLayout()
        action_row.setContentsMargins(4, 10, 4, 10)
        action_row.setSpacing(12)

        self.download_button = QPushButton("Download")
        self.download_button.setObjectName("primary")
        self.download_button.setMinimumHeight(38)
        self.download_button.setMinimumWidth(130)
        self.download_button.setToolTip("Start downloading all links currently in the queue.")

        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setMinimumHeight(38)
        self.cancel_button.setMinimumWidth(100)
        self.cancel_button.setEnabled(False)
        self.cancel_button.setToolTip("Cancel ongoing download operations.")

        self.open_folder_button = QPushButton("Open Save Folder")
        self.open_folder_button.setMinimumHeight(38)
        self.open_folder_button.setMinimumWidth(140)
        self.open_folder_button.setToolTip("Open the save directory in Windows File Explorer.")

        action_row.addWidget(self.download_button)
        action_row.addWidget(self.cancel_button)
        action_row.addWidget(self.open_folder_button)
        action_row.addStretch(1)
        layout.addLayout(action_row)

        # Queue Section: one live row per media item (title, status, progress, speed, ETA)
        queue_frame = QFrame()
        queue_frame.setObjectName("panel")
        queue_layout = QVBoxLayout(queue_frame)
        queue_layout.setContentsMargins(12, 10, 12, 10)

        queue_hdr = QHBoxLayout()
        self.queue_title_lbl = QLabel(t("home.queue_title", "Download Queue"))
        queue_hdr.addWidget(self.queue_title_lbl)
        queue_hdr.addStretch(1)
        self.queue_recovery_btn = QPushButton(t("home.queue_recovery_btn", "Recovery Report"))
        self.queue_recovery_btn.setEnabled(False)
        self.queue_recovery_btn.setToolTip("View structured error codes, reasons, and recommended actions for failed downloads.")
        self.queue_recovery_btn.clicked.connect(self._show_batch_recovery_dialog)
        queue_hdr.addWidget(self.queue_recovery_btn)
        self.queue_retry_btn = QPushButton(t("home.queue_retry_btn", "Retry Failed"))
        self.queue_retry_btn.setObjectName("primary")
        self.queue_retry_btn.setEnabled(False)
        self.queue_retry_btn.setToolTip("Re-queue every failed item from the last run.")
        self.queue_retry_btn.clicked.connect(self._retry_failed_from_queue)
        queue_hdr.addWidget(self.queue_retry_btn)
        self.queue_clear_btn = QPushButton(t("home.queue_clear_btn", "Clear Queue"))
        self.queue_clear_btn.setEnabled(False)
        self.queue_clear_btn.clicked.connect(self._clear_queue_view)
        queue_hdr.addWidget(self.queue_clear_btn)
        queue_layout.addLayout(queue_hdr)

        self.recovery_banner = QFrame()
        self.recovery_banner.setObjectName("panel")
        rec_row = QHBoxLayout(self.recovery_banner)
        rec_row.setContentsMargins(10, 6, 10, 6)
        rec_row.setSpacing(8)
        self.recovery_banner_lbl = QLabel("")
        self.recovery_banner_lbl.setWordWrap(True)
        rec_row.addWidget(self.recovery_banner_lbl, 1)
        self.recovery_view_btn = QPushButton("View Recovery Report")
        self.recovery_view_btn.setObjectName("primary")
        self.recovery_view_btn.clicked.connect(self._show_batch_recovery_dialog)
        rec_row.addWidget(self.recovery_view_btn)
        self.recovery_retry_btn = QPushButton("Retry All Failed")
        self.recovery_retry_btn.clicked.connect(self._retry_failed_from_queue)
        rec_row.addWidget(self.recovery_retry_btn)
        self.recovery_export_btn = QPushButton("Export Report")
        self.recovery_export_btn.clicked.connect(self._export_failed_links)
        rec_row.addWidget(self.recovery_export_btn)
        self.recovery_dismiss_btn = QPushButton("Dismiss")
        self.recovery_dismiss_btn.clicked.connect(self.recovery_banner.hide)
        rec_row.addWidget(self.recovery_dismiss_btn)
        self.recovery_banner.hide()
        queue_layout.addWidget(self.recovery_banner)

        self.queue_table = QTableWidget()
        self.queue_table.setColumnCount(6)
        self.queue_table.setHorizontalHeaderLabels([
            "#",
            t("home.queue_col_title", "Title / URL"),
            t("home.queue_col_status", "Status"),
            t("home.queue_col_progress", "Progress"),
            t("home.queue_col_speed", "Speed"),
            t("home.queue_col_eta", "ETA"),
        ])
        self.queue_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.queue_table.verticalHeader().setVisible(False)
        self.queue_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.queue_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.queue_table.setShowGrid(False)
        self.queue_table.setAlternatingRowColors(True)
        self.queue_table.setMinimumHeight(140)
        queue_layout.addWidget(self.queue_table)
        layout.addWidget(queue_frame)

        # Log Section
        log_frame = QFrame()
        log_frame.setObjectName("panel")
        log_layout = QVBoxLayout(log_frame)
        log_layout.setContentsMargins(12, 10, 12, 10)

        log_hdr = QHBoxLayout()
        self.log_title_lbl = QLabel(t("home.log_title", "Log Stream"))
        log_hdr.addWidget(self.log_title_lbl)
        log_hdr.addStretch(1)
        self.clear_log_btn = QPushButton(t("home.clear_log", "Clear Log"))
        self.clear_log_btn.setMinimumWidth(90)
        self.clear_log_btn.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        self.clear_log_btn.clicked.connect(lambda: self.log_box.clear())
        log_hdr.addWidget(self.clear_log_btn)
        log_layout.addLayout(log_hdr)

        self.log_box = QPlainTextEdit()
        self.log_box.setObjectName("logBox")
        self.log_box.setReadOnly(True)
        self.log_box.setMinimumHeight(150)
        self.log_box.setMaximumBlockCount(2000)
        log_layout.addWidget(self.log_box)
        layout.addWidget(log_frame)

        self.content_scroll.setWidget(scroll_content)

        # Main Tab Widget
        self.main_tab_widget = QTabWidget()
        self.main_tab_widget.addTab(self.content_scroll, self._tab_label(t("nav.home", "Downloader Queue")))

        self.account_widget = AccountSessionWidget(self)
        self.main_tab_widget.addTab(self.account_widget, self._tab_label(t("nav.auth", "Account Sessions")))

        self.test_inbox_widget = MailpitTestInboxWidget(self)
        self.main_tab_widget.addTab(self.test_inbox_widget, self._tab_label(t("nav.mailpit", "Local Test Inbox (Mailpit)")))

        main_vbox.addWidget(self.main_tab_widget, 1)

        # Status Bar
        self.transfer_status = TransferStatusBar()
        main_vbox.addWidget(self.transfer_status)

        self.setCentralWidget(root)

    def _connect_ui(self):
        self.url_text.textChanged.connect(self._schedule_preview)
        self.video_radio.toggled.connect(self._sync_format_controls)
        self.cookie_file_input.textChanged.connect(self._invalidate_cookie_consent)
        self.browse_button.clicked.connect(self._choose_output_folder)
        self.open_folder_button.clicked.connect(self._open_output_folder)
        self.download_button.clicked.connect(self._start_download)
        self.cancel_button.clicked.connect(self._cancel_download)

    def _restore_settings(self):
        is_audio = self._config.get("format", "video") == "audio"
        if is_audio:
            self.audio_radio.setChecked(True)
        else:
            self.video_radio.setChecked(True)
        self._sync_format_controls(not is_audio)
        self._set_combo_value(self.quality_combo, self._config.get("quality"))
        self._set_combo_value(self.output_format_combo, self._config.get("output_format"))
        self.output_path.setText(self._config.get("output_dir") or get_default_output_dir())
        self.single_only_check.setChecked(self._config.get("single_only", self._config.get("only_this_video", True)))
        self._auto_ffmpeg_path = get_default_ffmpeg_path()
        custom_ffmpeg = (self._config.get("ffmpeg_path") or "").strip()
        self.ffmpeg_path_input.setText(custom_ffmpeg or self._auto_ffmpeg_path)
        self._update_ffmpeg_status_label()
        self._set_combo_value(self.cookie_browser_combo, self._config.get("cookies_browser"))
        self.remember_cookie_path_check.setChecked(self._config.get("remember_cookie_file", False))
        self.cookie_file_input.setText(self._config.get("cookies_file", ""))
        self._cookie_file_approved = False
        self._cookie_summary = None
        self.proxy_input.setText(self._config.get("proxy", ""))
        self.download_subs_check.setChecked(self._config.get("embed_subtitles", self._config.get("subtitles", False)))
        self.auto_subs_check.setChecked(self._config.get("auto_subtitles", False))
        self.sub_lang_input.setText(self._config.get("subtitle_langs", self._config.get("subtitle_languages", "en.*")))
        self.embed_metadata_check.setChecked(self._config.get("embed_metadata", True))
        self.embed_thumb_check.setChecked(self._config.get("embed_thumbnail", False))
        self.live_start_check.setChecked(self._config.get("live_start_from_beginning", self._config.get("live_from_start", False)))
        self.format_id_input.setText(self._config.get("exact_format_id", self._config.get("format_id", "")))
        self._set_combo_value(self.video_codec_combo, self._config.get("video_codec"))
        self.video_bitrate_input.setText(self._config.get("video_bitrate", ""))
        self._set_combo_value(self.resolution_combo, self._config.get("conversion_resolution"))
        self._set_combo_value(self.frame_rate_combo, self._config.get("frame_rate"))
        self._set_combo_value(self.sample_rate_combo, self._config.get("sample_rate"))
        self._set_combo_value(self.channel_combo, self._config.get("channels"))
        self._set_combo_value(self.compression_combo, self._config.get("compression_level"))
        self.start_time_input.setText(self._config.get("start_time", ""))
        self.end_time_input.setText(self._config.get("end_time", ""))
        self.pattern_input.setText(self._config.get("filename_pattern", ""))
        self.clean_sidecars_check.setChecked(self._config.get("clean_sidecars", True))
        if hasattr(self, "audio_alerts_act"):
            self.audio_alerts_act.blockSignals(True)
            self.audio_alerts_act.setChecked(bool(self._config.get("audio_alerts", True)))
            self.audio_alerts_act.blockSignals(False)
        for act_name, cfg_key, default_val in (
            ("minimize_to_tray_act", "minimize_to_tray", False),
            ("tray_notifications_act", "tray_notifications", True),
            ("prevent_sleep_act", "prevent_sleep", True),
        ):
            act = getattr(self, act_name, None)
            if act is not None:
                act.blockSignals(True)
                act.setChecked(bool(self._config.get(cfg_key, default_val)))
                act.blockSignals(False)

        if hasattr(i18n, "apply_layout_direction"):
            i18n.apply_layout_direction()
        self._retranslate_ui()

        # Check 24-hour scheduled update check
        if getattr(self, "_scheduled_update_timer", None) is None:
            self._scheduled_update_timer = QTimer(self)
            self._scheduled_update_timer.setSingleShot(True)
            self._scheduled_update_timer.setInterval(2000)
            self._scheduled_update_timer.timeout.connect(self._run_scheduled_update_check)
        else:
            self._scheduled_update_timer.stop()

        try:
            last_check = max(0, int(self._config.get("last_update_check", 0) or 0))
        except (TypeError, ValueError):
            last_check = 0
        now = int(time.time())
        if now - last_check >= 86400:
            self._config["last_update_check"] = now
            if self._persist_settings:
                settings_manager.replace(self._config)
            self._scheduled_update_timer.start(2000)

    def _run_scheduled_update_check(self):
        existing = getattr(self, "_scheduled_update_worker", None)
        if existing is not None and existing.isRunning():
            return
        detach_running_worker(existing, grace_ms=0)
        self.log_box.appendPlainText("[INFO] Performing scheduled 24-hour component and dependency update check...")
        from .dialogs import UpdateCheckWorker
        self._scheduled_update_worker = UpdateCheckWorker(self)
        self._scheduled_update_worker.results_ready.connect(self._on_scheduled_update_results)
        self._scheduled_update_worker.failed.connect(self._on_scheduled_update_check_failed)
        self._scheduled_update_worker.start()

    def _on_scheduled_update_check_failed(self, error):
        from ...services.errors import classify_error
        details = classify_error(error, context="update check")
        self.log_box.appendPlainText(
            f"[WARNING] Scheduled component update check failed [{details.code}]: {details.title} — {details.simple_message}"
        )

    def _on_scheduled_update_results(self, results):
        updates = [f"{name} (Installed: {inst}, Latest: {lat})" for name, ctype, inst, lat, status in results if status == "Update available"]
        failed_items = [name for name, _ctype, _inst, _lat, status in results if str(status).startswith("Check failed")]
        if updates:
            msg = f"[NOTICE] Scheduled 24-hr update check: {len(updates)} component update(s) available -> " + ", ".join(updates)
            self.log_box.appendPlainText(msg)
        elif failed_items:
            self.log_box.appendPlainText(
                f"[WARNING] Scheduled 24-hr update check could not verify: {', '.join(failed_items)}."
            )
        else:
            self.log_box.appendPlainText("[INFO] Scheduled 24-hr update check complete: All frameworks, libraries, and binaries are up to date.")

        # Now check for app updates
        existing_fetch = getattr(self, "_update_fetch_worker", None)
        if existing_fetch is not None and existing_fetch.isRunning():
            return
        detach_running_worker(existing_fetch, grace_ms=0)
        self._update_fetch_worker = UpdateFetchWorker(self)
        self._update_fetch_worker.checked.connect(self._on_scheduled_app_update_check_done)
        self._update_fetch_worker.failed.connect(self._on_scheduled_app_update_check_failed)
        self._update_fetch_worker.start()

    def _on_scheduled_app_update_check_failed(self, error):
        self.log_box.appendPlainText(f"[INFO] Scheduled app update check skipped: {error}")

    def _on_scheduled_app_update_check_done(self, release):
        from ...services import updates
        if not isinstance(release, dict):
            return
        if updates.is_newer(release.get("version_tuple", ())):
            tag = release.get("tag_name") or "latest"
            self.log_box.appendPlainText(f"[NOTICE] App update available: {tag}")
            if release.get("installer_url"):
                self.update_banner.show_available(release)

    def _choose_ffmpeg_file(self):
        file_path, _ = QFileDialog.getOpenFileName(self, "Select ffmpeg.exe", "", "Executables (*.exe);;All files (*.*)")
        if file_path:
            self.ffmpeg_path_input.setText(file_path)
            self._update_ffmpeg_status_label()

    def _update_ffmpeg_status_label(self):
        tokens = theme_palette_tokens(self._config.get("theme_colors"))
        path = self.ffmpeg_path_input.text().strip()
        if path and os.path.exists(path):
            self.ffmpeg_status_label.setText(f"✔ Using: {path}")
            self.ffmpeg_status_label.setStyleSheet(f"color: {tokens['success']}; font-weight: 500;")
        else:
            self.ffmpeg_status_label.setText("⚠ FFmpeg executable not found at specified path. System PATH will be used.")
            self.ffmpeg_status_label.setStyleSheet(f"color: {tokens['warning']}; font-weight: 500;")

    def _list_formats(self):
        url = self._first_url()
        if not url:
            QMessageBox.warning(self, "No URL", "Paste a video link first to list available formats.")
            return
        if not self._ensure_cookie_file_consent():
            return

        self.log_box.appendPlainText(f"\n[INFO] Fetching exact format IDs for {url}...")
        self.list_formats_btn.setEnabled(False)
        browser, cookies_file = self._preview_cookie_args()
        worker = FormatListWorker(
            url,
            browser,
            cookies_file,
            self.proxy_input.text().strip(),
            self,
        )
        worker.formats_ready.connect(self._show_format_list)
        worker.formats_failed.connect(lambda error, u=url: self._on_format_list_failed(u, error))
        worker.finished.connect(lambda: self.list_formats_btn.setEnabled(True))
        worker.finished.connect(lambda: self._format_workers.discard(worker))
        worker.finished.connect(worker.deleteLater)
        self._format_workers.add(worker)
        worker.start()

    def _on_format_list_failed(self, url: str, error: str):
        from ...services.errors import classify_error

        details = classify_error(error, context=url)
        self.log_box.appendPlainText(
            f"[ERROR] Failed to fetch formats [{details.code}] {details.title}: {details.simple_message}"
        )
        dlg = ErrorAlertDialog(details, self, url=url)
        result = dlg.exec()
        self._handle_error_alert_action(result, source="format")

    def _show_format_list(self, formats):
        self.log_box.appendPlainText(f"\nAvailable Formats ({len(formats)}):")
        self.log_box.appendPlainText("format_id | ext  | resolution   | video codec  | audio codec  | size")
        for item in formats:
            self.log_box.appendPlainText(
                f"{str(item['id']):>8} | {item['ext']:<4} | {item['resolution']:<12} | "
                f"{item['vcodec']:<12} | {item['acodec']:<12} | {item['size'] or '?'}"
            )

    @staticmethod
    def _set_combo_value(combo, value):
        index = combo.findText(value or "")
        if index >= 0:
            combo.setCurrentIndex(index)

    def _sync_format_controls(self, video_selected):
        previous_quality = self.quality_combo.currentText()
        previous_output = self.output_format_combo.currentText()
        self.quality_combo.clear()
        self.output_format_combo.clear()
        if video_selected:
            self.quality_combo.addItems(VIDEO_QUALITIES)
            self.output_format_combo.addItems(VIDEO_OUTPUT_FORMATS)
        else:
            self.quality_combo.addItems(AUDIO_QUALITIES)
            self.output_format_combo.addItems(AUDIO_OUTPUT_FORMATS)
        self._set_combo_value(self.quality_combo, previous_quality)
        self._set_combo_value(self.output_format_combo, previous_output)

    def _settings_from_ui(self, include_cookie_file=False):
        """Return every user-facing setting using the stable Qt configuration schema."""
        cookie_file = self.cookie_file_input.text().strip()
        remember_cookie_file = self.remember_cookie_path_check.isChecked()
        ffmpeg_text = self.ffmpeg_path_input.text().strip()
        auto_ffmpeg = getattr(self, "_auto_ffmpeg_path", "") or get_default_ffmpeg_path()
        if not ffmpeg_text or (
            auto_ffmpeg
            and os.path.normcase(os.path.abspath(ffmpeg_text))
            == os.path.normcase(os.path.abspath(auto_ffmpeg))
        ):
            ffmpeg_path = ""
        else:
            ffmpeg_path = ffmpeg_text

        language = next(
            (code for code, act in getattr(self, "_lang_actions", {}).items() if act.isChecked()),
            None,
        )
        if not language:
            language = self._config.get("language", "en")

        try:
            last_update_check = max(0, int(self._config.get("last_update_check", 0) or 0))
        except (TypeError, ValueError):
            last_update_check = 0

        return {
            "format": "video" if self.video_radio.isChecked() else "audio",
            "quality": self.quality_combo.currentText(),
            "output_format": self.output_format_combo.currentText(),
            "output_dir": self.output_path.text().strip(),
            "single_only": self.single_only_check.isChecked(),
            "ffmpeg_path": ffmpeg_path,
            "cookies_browser": self.cookie_browser_combo.currentText(),
            "cookies_file": cookie_file if include_cookie_file or remember_cookie_file else "",
            "remember_cookie_file": remember_cookie_file,
            "proxy": self.proxy_input.text().strip(),
            "embed_subtitles": self.download_subs_check.isChecked(),
            "auto_subtitles": self.auto_subs_check.isChecked(),
            "subtitle_langs": self.sub_lang_input.text().strip() or "en.*",
            "embed_metadata": self.embed_metadata_check.isChecked(),
            "embed_thumbnail": self.embed_thumb_check.isChecked(),
            "live_start_from_beginning": self.live_start_check.isChecked(),
            "exact_format_id": self.format_id_input.text().strip(),
            "video_codec": self.video_codec_combo.currentText(),
            "video_bitrate": self.video_bitrate_input.text().strip(),
            "conversion_resolution": self.resolution_combo.currentText(),
            "frame_rate": self.frame_rate_combo.currentText(),
            "sample_rate": self.sample_rate_combo.currentText(),
            "channels": self.channel_combo.currentText(),
            "compression_level": self.compression_combo.currentText(),
            "start_time": self.start_time_input.text().strip(),
            "end_time": self.end_time_input.text().strip(),
            "filename_pattern": self.pattern_input.text().strip(),
            "clean_sidecars": self.clean_sidecars_check.isChecked(),
            "key_bindings": dict(self._config.get("key_bindings", DEFAULT_KEY_BINDINGS)),
            "scroll_speed": clamp_scroll_speed(self._config.get("scroll_speed", SCROLL_SPEED_DEFAULT)),
            "zoom_percent": self.zoom_percent,
            "font_family": self.font_family,
            "font_size": self.base_font_size,
            "theme_name": self._config.get("theme_name", "Dark"),
            "theme_colors": normalize_theme(self._config.get("theme_colors")),
            "language": language,
            "audio_alerts": self._is_audio_alerts_enabled(),
            "minimize_to_tray": self._is_minimize_to_tray_enabled(),
            "tray_notifications": self._is_tray_notifications_enabled(),
            "prevent_sleep": self._is_prevent_sleep_enabled(),
            "last_update_check": last_update_check,
        }

    def _is_audio_alerts_enabled(self) -> bool:
        if hasattr(self, "audio_alerts_act"):
            return bool(self.audio_alerts_act.isChecked())
        return bool(self._config.get("audio_alerts", True))

    def _on_audio_alerts_toggled(self, checked: bool):
        self._config["audio_alerts"] = bool(checked)
        self._save_settings()
        state = "enabled" if checked else "disabled"
        self.log_box.appendPlainText(f"[INFO] Audio error & completion alerts {state}.")

    def _is_minimize_to_tray_enabled(self) -> bool:
        if hasattr(self, "minimize_to_tray_act"):
            return bool(self.minimize_to_tray_act.isChecked())
        return bool(self._config.get("minimize_to_tray", False))

    def _on_minimize_to_tray_toggled(self, checked: bool):
        self._config["minimize_to_tray"] = bool(checked)
        self._save_settings()
        state = "enabled" if checked else "disabled"
        self.log_box.appendPlainText(f"[INFO] Minimize to tray on close {state}.")

    def _is_tray_notifications_enabled(self) -> bool:
        if hasattr(self, "tray_notifications_act"):
            return bool(self.tray_notifications_act.isChecked())
        return bool(self._config.get("tray_notifications", True))

    def _on_tray_notifications_toggled(self, checked: bool):
        self._config["tray_notifications"] = bool(checked)
        self._save_settings()
        state = "enabled" if checked else "disabled"
        self.log_box.appendPlainText(f"[INFO] Tray completion notifications {state}.")

    def _is_prevent_sleep_enabled(self) -> bool:
        if hasattr(self, "prevent_sleep_act"):
            return bool(self.prevent_sleep_act.isChecked())
        return bool(self._config.get("prevent_sleep", True))

    def _is_downloading(self) -> bool:
        worker = getattr(self, "_download_worker", None)
        try:
            return bool(worker is not None and worker.isRunning())
        except RuntimeError:
            self._download_worker = None
            return False

    def _on_prevent_sleep_toggled(self, checked: bool):
        enabled = bool(checked)
        self._config["prevent_sleep"] = enabled
        self._save_settings()
        if self._is_downloading():
            if enabled:
                if not self._sleep_inhibitor.is_active:
                    self._sleep_inhibitor.acquire("Active download queue")
            else:
                self._sleep_inhibitor.release("Active download queue")
        state = "enabled" if enabled else "disabled"
        self.log_box.appendPlainText(f"[INFO] Prevent system sleep while downloading {state}.")

    def _save_settings(self):
        if not self._persist_settings:
            return
        self._config = self._settings_from_ui()
        settings_manager.replace(self._config)

    def _apply_preferences(self):
        self._apply_ui_theme()
        self._apply_key_bindings(self._config.get("key_bindings", DEFAULT_KEY_BINDINGS))
        speed = clamp_scroll_speed(self._config.get("scroll_speed", SCROLL_SPEED_DEFAULT))
        vbar = self.content_scroll.verticalScrollBar()
        hbar = self.content_scroll.horizontalScrollBar()
        vbar.setSingleStep(12 * speed)
        hbar.setSingleStep(12 * speed)
        # Watch events application-wide so Ctrl+wheel zooms over ANY widget
        # (text boxes consume wheel events, a viewport-only filter never sees them).
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
            app.installEventFilter(self)

    @staticmethod
    def _clamp_font_size(value):
        try:
            value = int(value)
        except (TypeError, ValueError):
            value = BASE_FONT_SIZE
        return max(8, min(18, value))

    def _scaled_font_size(self):
        return self._clamp_font_size(round(self.base_font_size * self.zoom_percent / 100.0))

    def _apply_corner_button_styles(self):
        tokens = theme_palette_tokens(self._config.get("theme_colors"))
        if hasattr(self, "uninstall_btn"):
            self.uninstall_btn.setStyleSheet(
                f"QPushButton {{ background: transparent; color: {tokens['danger']}; border: 1px solid {tokens['danger_border']};"
                " border-radius: 4px; padding: 1px 12px; min-height: 16px; }"
                f"QPushButton:hover {{ background: {tokens['danger_hover_bg']}; border-color: {tokens['danger']}; }}"
            )
            self.uninstall_btn.setMinimumWidth(self.uninstall_btn.sizeHint().width() + 16)
        if hasattr(self, "update_btn"):
            self.update_btn.setStyleSheet(
                f"QPushButton {{ background: transparent; color: {tokens['info']}; border: 1px solid {tokens['info']};"
                " border-radius: 4px; padding: 1px 12px; min-height: 16px; }"
                f"QPushButton:hover {{ background: {tokens['info_hover_bg']}; border-color: {tokens['info']}; }}"
            )
            self.update_btn.setMinimumWidth(self.update_btn.sizeHint().width() + 16)

    def _show_preview_placeholder(self, theme=None):
        self._showing_preview_placeholder = True
        if not hasattr(self, "preview_image"):
            return
        resolved_theme = normalize_theme(self._config.get("theme_colors") if theme is None else theme)
        self.preview_image.setPixmap(
            media_placeholder_pixmap(PREVIEW_WIDTH, PREVIEW_HEIGHT, theme=resolved_theme)
        )
        self.preview_image.setText("")

    def _refresh_themed_icons(self, theme=None):
        """Refresh window, button, tab, radio, and menu icons for the active theme."""
        resolved_theme = normalize_theme(self._config.get("theme_colors") if theme is None else theme)
        tokens = theme_palette_tokens(resolved_theme)

        win_icon = app_window_icon(resolved_theme)
        if not win_icon.isNull():
            self.setWindowIcon(win_icon)
            app = QApplication.instance()
            if app is not None:
                app.setWindowIcon(win_icon)

        button_specs = (
            ("download_button", "download", tokens["accent_text"]),
            ("cancel_button", "cancel", tokens["text"]),
            ("open_folder_button", "folder", tokens["text"]),
            ("browse_button", "folder", tokens["text"]),
            ("output_browse_btn", "folder", tokens["text"]),
            ("browse_btn", "folder", tokens["text"]),
            ("ffmpeg_browse_btn", "folder", tokens["text"]),
            ("cookie_browse_btn", "folder", tokens["text"]),
            ("download_thumbnail_btn", "image", tokens["text"]),
            ("complex_help_btn", "help", tokens["accent_text"]),
            ("clear_log_btn", "trash", tokens["text"]),
            ("queue_clear_btn", "trash", tokens["text"]),
            ("queue_recovery_btn", "alert", tokens["text"]),
            ("queue_retry_btn", "history", tokens["accent_text"]),
            ("update_btn", "update", tokens["info"]),
            ("uninstall_btn", "alert", tokens["danger"]),
            ("check_library_btn", "update", tokens["text"]),
            ("list_formats_btn", "video", tokens["text"]),
        )
        for attr_name, icon_name, icon_color in button_specs:
            widget = getattr(self, attr_name, None)
            if widget is not None:
                widget.setIcon(themed_icon(icon_name, theme=resolved_theme, color=icon_color))

        if hasattr(self, "main_tab_widget"):
            tab_icons = ("download", "account", "mail")
            for idx, icon_name in enumerate(tab_icons):
                if idx < self.main_tab_widget.count():
                    self.main_tab_widget.setTabIcon(
                        idx, themed_icon(icon_name, theme=resolved_theme, color=tokens["text"])
                    )

        for attr_name, icon_name in (("video_radio", "video"), ("audio_radio", "audio")):
            radio = getattr(self, attr_name, None)
            if radio is not None:
                radio.setIcon(themed_icon(icon_name, theme=resolved_theme, color=tokens["text"]))

        action_specs = (
            ("new_list_act", "paste", tokens["text"]),
            ("open_folder_act", "folder", tokens["text"]),
            ("import_file_act", "folder", tokens["text"]),
            ("import_clip_act", "paste", tokens["text"]),
            ("export_failed_act", "alert", tokens["text"]),
            ("history_act", "history", tokens["text"]),
            ("exit_act", "exit", tokens["warning"]),
            ("undo_act", "undo", tokens["text"]),
            ("redo_act", "redo", tokens["text"]),
            ("cut_act", "cut", tokens["text"]),
            ("copy_act", "copy", tokens["text"]),
            ("paste_act", "paste", tokens["text"]),
            ("select_all_act", "select_all", tokens["text"]),
            ("pref_bindings_act", "keyboard", tokens["text"]),
            ("pref_font_act", "font", tokens["text"]),
            ("pref_theme_act", "theme", tokens["text"]),
            ("restart_act", "restart", tokens["warning"]),
            ("library_act", "library", tokens["text"]),
            ("inspect_act", "preview", tokens["text"]),
            ("zoom_in_act", "zoom_in", tokens["text"]),
            ("zoom_out_act", "zoom_out", tokens["text"]),
            ("zoom_reset_act", "zoom_reset", tokens["text"]),
            ("help_center_act", "help", tokens["text"]),
            ("platforms_act", "globe", tokens["text"]),
            ("updates_act", "update", tokens["text"]),
            ("about_act", "settings", tokens["text"]),
            ("_tray_cancel_act", "cancel", tokens["text"]),
            ("_tray_open_folder_act", "folder", tokens["text"]),
            ("_tray_quit_act", "exit", tokens["warning"]),
        )
        for attr_name, icon_name, icon_color in action_specs:
            act = getattr(self, attr_name, None)
            if act is not None:
                act.setIcon(themed_icon(icon_name, theme=resolved_theme, color=icon_color))

        if hasattr(self, "minimize_to_tray_menu_act"):
            tray_menu_icon = tray_status_icon(self._tray_state, theme=resolved_theme)
            if not tray_menu_icon.isNull():
                self.minimize_to_tray_menu_act.setIcon(tray_menu_icon)

    def _apply_ui_theme(self):
        """Apply the saved colors and one proportional font scale to all Qt widgets."""
        app = QApplication.instance()
        if not app:
            return
        scaled_size = self._scaled_font_size()
        font = QFont(self.font_family, scaled_size)
        app.setFont(font)
        theme = normalize_theme(self._config.get("theme_colors"))
        apply_theme(app, theme, base_font_size=scaled_size)
        self.setFont(font)
        self._refresh_themed_icons(theme)
        self._apply_corner_button_styles()
        if getattr(self, "_showing_preview_placeholder", False) and hasattr(self, "preview_image"):
            self.preview_image.setPixmap(
                media_placeholder_pixmap(PREVIEW_WIDTH, PREVIEW_HEIGHT, theme=theme)
            )
            self.preview_image.setText("")
        self._refresh_tray_appearance(theme)
        if hasattr(self, "ffmpeg_status_label"):
            self._update_ffmpeg_status_label()
        self._refresh_queue_status_colors()

    def _apply_key_bindings(self, bindings):
        sequence_map = {
            "Ctrl + + / Ctrl + =": [QKeySequence.ZoomIn, QKeySequence("Ctrl+="), QKeySequence("Ctrl++")],
            "Ctrl + -": [QKeySequence.ZoomOut, QKeySequence("Ctrl+-")],
            "Ctrl + 0": [QKeySequence("Ctrl+0")],
            "None": [],
        }
        for name, actions in self._zoom_actions.items():
            choice = bindings.get(name, DEFAULT_KEY_BINDINGS[name])
            if choice in sequence_map:
                seqs = sequence_map[choice]
            elif choice and choice != "None":
                parsed = QKeySequence(str(choice).strip())
                seqs = [parsed] if not parsed.isEmpty() else []
            else:
                seqs = []
            if isinstance(actions, (tuple, list)):
                primary = actions[0]
                if name == "zoom_in" and len(actions) > 1:
                    if choice == "Ctrl + + / Ctrl + =":
                        primary.setShortcuts([QKeySequence.ZoomIn, QKeySequence("Ctrl++")])
                        actions[1].setShortcuts([QKeySequence("Ctrl+=")])
                    else:
                        primary.setShortcuts(seqs)
                        actions[1].setShortcuts([])
                else:
                    primary.setShortcuts(seqs)
            else:
                actions.setShortcuts(seqs)

    def _choose_output_folder(self):
        folder = QFileDialog.getExistingDirectory(
            self, "Choose save folder", self.output_path.text().strip() or get_default_output_dir()
        )
        if folder:
            self.output_path.setText(folder)

    def _choose_cookie_file(self):
        file_path, _ = QFileDialog.getOpenFileName(
            self, "Import Netscape cookies.txt", "", "Cookie files (*.txt *.cookies);;All files (*.*)"
        )
        if not file_path:
            return
        self._confirm_cookie_file(file_path)

    def _confirm_cookie_file(self, file_path):
        """Validate locally and request clear user consent before a cookie file is used."""
        try:
            summary = inspect_netscape_cookie_file(file_path)
        except ValueError as error:
            QMessageBox.warning(self, "Cookie import failed", str(error))
            return False

        domains = ", ".join(summary["domains"][:6])
        if len(summary["domains"]) > 6:
            domains += f" and {len(summary['domains']) - 6} more"
        answer = QMessageBox.question(
            self,
            "Use imported cookies?",
            "This file contains session cookies that may grant account access.\n\n"
            f"Detected: {summary['cookie_count']} cookies for {len(summary['domains'])} domain(s)\n"
            f"Domains: {domains}\n\n"
            "Use this file only for downloads you are authorized to access?\n"
            "Cookie values will not be displayed, copied, or written to logs.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return False
        self.cookie_file_input.setText(file_path)
        self._set_combo_value(self.cookie_browser_combo, "Custom cookies.txt file...")
        self._cookie_file_approved = True
        self._cookie_summary = summary
        self.log_box.appendPlainText(
            f"[INFO] Authorized cookies.txt import ready for {len(summary['domains'])} domain(s); cookie values are hidden."
        )
        return True

    def _ensure_cookie_file_consent(self):
        """Require a confirmation in each app session before a saved path is used."""
        file_path = self.cookie_file_input.text().strip()
        if not file_path or self._cookie_file_approved:
            return True
        return self._confirm_cookie_file(file_path)

    def _invalidate_cookie_consent(self):
        self._cookie_file_approved = False
        self._cookie_summary = None

    def _open_output_folder(self):
        folder = self.output_path.text().strip() or get_default_output_dir()
        try:
            os.makedirs(folder, exist_ok=True)
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(folder)):
                raise RuntimeError(f"Could not open save folder in file manager: {folder}")
        except Exception as err:
            from ...services.errors import classify_error
            details = classify_error(err, context=folder)
            self.log_box.appendPlainText(
                f"[ERROR] Could not open save folder [{details.code}]: {details.simple_message}"
            )
            dlg = ErrorAlertDialog(details, self)
            result = dlg.exec()
            self._handle_error_alert_action(result, source="folder")

    def _edit_focused(self, action):
        widget = QApplication.focusWidget()
        if not widget:
            return
        if hasattr(widget, action):
            getattr(widget, action)()
        elif action == "select_all" and hasattr(widget, "selectAll"):
            widget.selectAll()

    def _new_link_list(self):
        self.url_text.clear()
        self.url_text.setFocus()
        self.log_box.appendPlainText("[INFO] New link list ready.")

    def _change_zoom(self, delta):
        self._apply_zoom(self.zoom_percent + delta)

    def _apply_zoom(self, percent):
        self.zoom_percent = clamp_zoom_percent(percent)
        self._apply_ui_theme()
        if self._persist_settings:
            self._save_settings()
        self.log_box.appendPlainText(f"[INFO] UI Zoom set to {self.zoom_percent}%")

    def eventFilter(self, watched, event):
        """Provide Ctrl + mouse-wheel zoom over every widget without
        interfering with normal scrolling."""
        if event.type() == QEvent.Type.Wheel:
            delta = event.angleDelta().y()
            if delta and event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                self._change_zoom(ZOOM_STEP_PERCENT if delta > 0 else -ZOOM_STEP_PERCENT)
                event.accept()
                return True
        return super().eventFilter(watched, event)

    def _preview_urls(self):
        """Return the distinct, non-empty URLs currently entered for preview."""
        urls = []
        seen = set()
        for line in self.url_text.toPlainText().splitlines():
            url = line.strip()
            if url and url not in seen:
                urls.append(url)
                seen.add(url)
        return urls

    def _update_batch_navigation(self):
        count = len(self._batch_urls)
        if not count:
            self.batch_counter_lbl.setText(t("preview.item_counter", "Item {current} / {total}", current=0, total=0))
            self.prev_batch_btn.setEnabled(False)
            self.next_batch_btn.setEnabled(False)
            return
        self.batch_counter_lbl.setText(t("preview.item_counter", "Item {current} / {total}", current=self._current_batch_idx + 1, total=count))
        self.prev_batch_btn.setEnabled(self._current_batch_idx > 0)
        self.next_batch_btn.setEnabled(self._current_batch_idx < count - 1)

    def _current_preview_url(self):
        if self._batch_urls:
            return self._batch_urls[self._current_batch_idx]
        return self._first_url()

    def _nav_prev_batch(self):
        if self._current_batch_idx <= 0:
            return
        self._current_batch_idx -= 1
        self._preview_token += 1
        self._update_batch_navigation()
        self._set_preview_loading()
        self._start_preview()

    def _nav_next_batch(self):
        if self._current_batch_idx >= len(self._batch_urls) - 1:
            return
        self._current_batch_idx += 1
        self._preview_token += 1
        self._update_batch_navigation()
        self._set_preview_loading()
        self._start_preview()

    def _on_ghost_pulse(self):
        """Animate the loading placeholder without redrawing the full window."""
        if not self._ghost_timer.isActive():
            return
        self._ghost_step = (self._ghost_step + 1) % 4
        dots = "." * self._ghost_step
        self.preview_image.setText(f"Loading thumbnail{dots}")
        self.preview_status.setText(f"Fetching preview{dots}")

    def _schedule_preview(self):
        self._preview_timer.stop()
        self._preview_token += 1
        self._batch_urls = self._preview_urls()
        self._batch_previews.clear()
        self._current_batch_idx = 0
        self._update_batch_navigation()
        if not self._batch_urls:
            self._clear_preview()
            return
        self._set_preview_loading()
        self._preview_timer.start()

    def _first_url(self):
        return next((line.strip() for line in self.url_text.toPlainText().splitlines() if line.strip()), "")

    def _preview_cookie_args(self):
        browser = self.cookie_browser_combo.currentText()
        custom_file = getattr(self, "_custom_cookies_file", "") or self.cookie_file_input.text().strip()
        if browser == "Custom cookies.txt file...":
            cookies_file = custom_file if (self._cookie_file_approved or getattr(self, "_custom_cookies_file", "")) else ""
            return "None", cookies_file
        cookies_file = custom_file if self._cookie_file_approved else ""
        return browser, cookies_file

    def _start_preview(self):
        url = self._current_preview_url()
        if not url:
            self._pending_preview_url = ""
            return
        # Serialize extractions: overlapping yt-dlp runs are GIL-heavy and
        # starve the GUI thread (the classic multi-paste freeze).
        if any(w.isRunning() for w in tuple(self._preview_workers)):
            self._pending_preview_url = url
            return
        self._pending_preview_url = ""
        token = self._preview_token
        cached = self._batch_previews.get(url)
        if cached is not None:
            self._apply_preview(token, cached)
            return
        self.preview_status.setText("Fetching preview…")
        browser, cookies_file = self._preview_cookie_args()
        worker = PreviewWorker(
            token, url,
            browser,
            cookies_file,
            self.proxy_input.text().strip(),
            self
        )
        worker.preview_ready.connect(self._apply_preview)
        worker.preview_failed.connect(self._apply_preview_error)
        worker.finished.connect(lambda w=worker: self._on_preview_worker_finished(w))
        self._preview_workers.add(worker)
        worker.start()

    def _on_preview_worker_finished(self, worker):
        self._preview_workers.discard(worker)
        worker.deleteLater()
        if getattr(self, "_pending_preview_url", ""):
            self._pending_preview_url = ""
            if self._current_preview_url():
                self._start_preview()
            else:
                self._clear_preview()

    def _clear_preview(self):
        self._pending_preview_url = ""
        self._ghost_timer.stop()
        self._current_preview_data = None
        self.preview_title.setText("Paste a link to preview it")
        self.preview_source.setText("Source: waiting for a link")
        self.preview_details.setText("Title, duration, uploader, and platform will appear here.")
        self.preview_status.setText("Waiting for a link")
        self.download_thumbnail_btn.setEnabled(False)
        self._show_preview_placeholder()

    def _set_preview_loading(self):
        self._showing_preview_placeholder = False
        self._ghost_step = 0
        self._ghost_timer.start()
        self.preview_title.setText("Loading preview…")
        self.preview_source.setText("Source: loading preview…")
        self.preview_details.setText("Fetching public title, source, and thumbnail…")
        self.preview_status.setText("Waiting for typing to finish…")
        self.download_thumbnail_btn.setEnabled(False)
        if hasattr(self, "preview_image"):
            self.preview_image.setPixmap(QPixmap())
            self.preview_image.setText("Loading thumbnail…")

    def _apply_preview_error(self, token, error):
        if token != self._preview_token:
            return
        from ...services.errors import classify_error

        self._showing_preview_placeholder = False
        self._ghost_timer.stop()
        self._current_preview_data = None
        url = self._current_preview_url()
        details = classify_error(error, context=url)
        self.preview_title.setText("Preview unavailable")
        self.preview_source.setText("Source: unavailable")
        self.preview_details.setText(details.simple_message)
        self.preview_status.setText(f"Preview unavailable [{details.code}]: {details.title}")
        self.preview_status.setToolTip(f"{details.recommendation}\n\n{details.raw_log}")
        self.log_box.appendPlainText(
            f"[WARNING] Preview unavailable [{details.code}] {details.title}: {details.simple_message}"
        )
        self.download_thumbnail_btn.setEnabled(False)
        if hasattr(self, "preview_image"):
            self.preview_image.setPixmap(QPixmap())
            self.preview_image.setText("Thumbnail unavailable")

    def _apply_preview(self, token, preview):
        if token != self._preview_token:
            return
        self._ghost_timer.stop()
        self._current_preview_data = preview
        if self._batch_urls:
            self._batch_previews[self._current_preview_url()] = preview
        self.preview_title.setText(preview["title"])
        self.preview_source.setText(f"Source: {preview.get('source') or 'Unknown source'}")
        self.preview_details.setText(preview["details"])
        self.preview_status.setText(preview.get("status", "Preview ready"))
        self.download_thumbnail_btn.setEnabled(bool(preview.get("thumbnail_url")))

        thumbnail_data = preview.get("thumbnail_data")
        pixmap = QPixmap()
        if thumbnail_data and pixmap.loadFromData(thumbnail_data):
            self._showing_preview_placeholder = False
            if hasattr(self, "preview_image"):
                self.preview_image.setPixmap(pixmap.scaled(
                    self.preview_image.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
                ))
                self.preview_image.setText("")
        else:
            self._show_preview_placeholder()

    def _download_thumbnail_file(self):
        if not self._current_preview_data or not self._current_preview_data.get("thumbnail_url"):
            return

        out_dir = self.output_path.text().strip() or get_default_output_dir()
        try:
            os.makedirs(out_dir, exist_ok=True)
        except Exception as err:
            from ...services.errors import classify_error
            details = classify_error(err, context=out_dir)
            self.log_box.appendPlainText(
                f"[ERROR] Could not prepare thumbnail folder [{details.code}]: {details.simple_message}"
            )
            dlg = ErrorAlertDialog(details, self)
            result = dlg.exec()
            self._handle_error_alert_action(result, source="thumbnail")
            return

        url = self._current_preview_data["thumbnail_url"]
        title = self._current_preview_data.get("title", "thumbnail")

        self.log_box.appendPlainText(f"[INFO] Downloading thumbnail HQ for '{title}'...")
        worker = ThumbnailDownloadWorker(url, title, out_dir, self)
        worker.thumbnail_saved.connect(lambda path: self.log_box.appendPlainText(f"[SUCCESS] Thumbnail saved: {path}"))
        worker.thumbnail_failed.connect(lambda err, u=url: self._on_thumbnail_failed(u, err))
        worker.finished.connect(lambda w=worker: self._thumbnail_workers.discard(w))
        worker.finished.connect(worker.deleteLater)
        self._thumbnail_workers.add(worker)
        worker.start()

    def _on_thumbnail_failed(self, url: str, err: str):
        from ...services.errors import classify_error

        details = classify_error(err, context=url)
        self.log_box.appendPlainText(
            f"[ERROR] Failed to save thumbnail [{details.code}] {details.title}: {details.simple_message}"
        )
        dlg = ErrorAlertDialog(details, self, url=url)
        result = dlg.exec()
        self._handle_error_alert_action(result, source="thumbnail")


    def _start_download(self):
        try:
            raw_text = self.url_text.toPlainText()
            urls = []
            for token in re.split(r"[\r\n,\s]+", raw_text):
                cleaned = token.strip(" \"'\t\r\n,;")
                if cleaned and (cleaned.startswith("http://") or cleaned.startswith("https://") or "www." in cleaned or "youtu" in cleaned):
                    urls.append(cleaned)
                elif cleaned and len(cleaned) > 5 and "." in cleaned:
                    urls.append("https://" + cleaned if not cleaned.startswith("http") else cleaned)

            if not urls:
                self.log_box.appendPlainText("[WARNING] Download clicked but no valid video links found in input box.")
                QMessageBox.warning(self, "No links provided", "Please paste at least one valid video link before clicking Download.")
                return

            unique_urls = list(dict.fromkeys(urls))
            if len(unique_urls) != len(urls):
                self.log_box.appendPlainText(
                    f"[INFO] Removed {len(urls) - len(unique_urls)} duplicate link(s) from the queue."
                )
            urls = unique_urls

            if not self._ensure_cookie_file_consent():
                return

            out_dir = self.output_path.text().strip() or get_default_output_dir()
            try:
                import shutil
                du = shutil.disk_usage(out_dir)
                free_mb = du.free / (1024 * 1024)
            except Exception as exc:
                logger.debug("Disk usage check skipped for %s: %s", out_dir, exc)
                free_mb = None
            if free_mb is not None and free_mb < 500:
                from ...services.errors import classify_error
                err_details = classify_error("insufficient disk space free on target drive", context=out_dir)
                dlg = ErrorAlertDialog(err_details, self)
                res = dlg.exec()
                if res == 3:  # Change Dir requested
                    self._choose_output_folder()
                return

            browser_choice = self.cookie_browser_combo.currentText()
            cookies_file_path = getattr(self, "_custom_cookies_file", "") or self.cookie_file_input.text().strip()
            settings = {
                "format": "video" if self.video_radio.isChecked() else "audio",
                "quality": self.quality_combo.currentText(),
                "output_format": self.output_format_combo.currentText(),
                "output_dir": out_dir,
                "ffmpeg_path": self.ffmpeg_path_input.text().strip() or get_default_ffmpeg_path(),
                "single_only": self.single_only_check.isChecked(),
                "filename_pattern": self.pattern_input.text().strip(),
                "cookies_browser": "None" if browser_choice == "Custom cookies.txt file..." else browser_choice,
                "cookies_file": cookies_file_path,
                "proxy": self.proxy_input.text().strip(),
                "embed_subtitles": self.download_subs_check.isChecked(),
                "auto_subtitles": self.auto_subs_check.isChecked(),
                "subtitle_langs": self.sub_lang_input.text().strip(),
                "embed_metadata": self.embed_metadata_check.isChecked(),
                "embed_thumbnail": self.embed_thumb_check.isChecked(),
                "live_start_from_beginning": self.live_start_check.isChecked(),
                "exact_format_id": self.format_id_input.text().strip(),
                "video_codec": self.video_codec_combo.currentText(),
                "video_bitrate": self.video_bitrate_input.text().strip(),
                "conversion_resolution": self.resolution_combo.currentText(),
                "frame_rate": self.frame_rate_combo.currentText(),
                "sample_rate": self.sample_rate_combo.currentText(),
                "channels": self.channel_combo.currentText(),
                "compression_level": self.compression_combo.currentText(),
                "start_time": self.start_time_input.text().strip(),
                "end_time": self.end_time_input.text().strip(),
                "clean_sidecars": self.clean_sidecars_check.isChecked(),
            }
            self._save_settings()

            current_fingerprint = compute_settings_fingerprint(settings)
            completed_by_url = {
                h.get("url"): h
                for h in load_history()
                if h.get("status") == "Completed" and h.get("fingerprint")
            }
            duplicates = [
                u for u in urls
                if completed_by_url.get(u, {}).get("fingerprint") == current_fingerprint
            ]
            if duplicates:
                shown = "\n".join(duplicates[:6]) + ("\n…" if len(duplicates) > 6 else "")
                box = QMessageBox(
                    QMessageBox.Icon.Warning,
                    "Media already exists",
                    "The following item(s) were already downloaded with the same "
                    f"format and quality:\n\n{shown}\n\nDownload them again anyway?",
                    parent=self,
                )
                btn_anyway = box.addButton("Download anyway", QMessageBox.ButtonRole.AcceptRole)
                btn_skip = box.addButton("Skip existing", QMessageBox.ButtonRole.DestructiveRole)
                box.setDefaultButton(btn_skip)
                box.exec()
                clicked = box.clickedButton()
                if clicked not in (btn_anyway, btn_skip):
                    self.log_box.appendPlainText("[INFO] Download cancelled at duplicate check.")
                    return
                if clicked is btn_skip:
                    urls = [u for u in urls if u not in set(duplicates)]
                    self.log_box.appendPlainText(
                        f"[INFO] Skipping {len(duplicates)} already-downloaded item(s)."
                    )
                    if not urls:
                        self.log_box.appendPlainText("[INFO] Nothing left to download.")
                        return

            self._record_queued_history_batch(
                [(u, u) for u in urls],
                format_type=settings.get("format", "video"),
                fingerprint=current_fingerprint,
            )

            self.download_button.setEnabled(False)
            self.cancel_button.setEnabled(True)
            self.log_box.appendPlainText(f"\n=== Starting Download Operation for {len(urls)} item(s) ===")
            self._failed_this_run = []
            self._failed_by_url = {}
            self._pending_error_alerts.clear()
            self._suppressed_error_alerts = 0
            self._error_overflow_notified = False
            self.recovery_banner.hide()
            self.queue_recovery_btn.setEnabled(False)
            self._queue_reset([("", u) for u in urls])

            worker = QtDownloadWorker(urls, settings, self)
            self._download_worker = worker
            worker.finished.connect(lambda w=worker: self._clear_download_worker(w))
            worker.finished.connect(worker.deleteLater)
            worker.log_emitted.connect(self.log_box.appendPlainText)
            worker.progress_updated.connect(self._on_progress_update)
            worker.progress_updated.connect(self._on_queue_progress)
            worker.status_updated.connect(self._on_status_update)
            worker.items_planned.connect(self._on_queue_items_planned)
            worker.item_started.connect(self._on_queue_item_started)
            worker.item_finished.connect(self._on_queue_item_finished)
            worker.queue_completed.connect(self._on_queue_completed)
            worker.item_finished.connect(self._on_item_finished)
            worker.error_occurred.connect(self._queue_error_alert)
            worker.queue_completed.connect(self._on_download_complete)
            if self._is_prevent_sleep_enabled():
                self._sleep_inhibitor.acquire("Active download queue")
            self._set_tray_state("downloading")
            worker.start()
        except Exception as err:
            self._sleep_inhibitor.release("Active download queue")
            self._set_tray_state("error")
            self.log_box.appendPlainText(f"[ERROR] Could not start download: {err}")
            self.download_button.setEnabled(True)
            self.cancel_button.setEnabled(False)
            from ...services.errors import classify_error
            err_details = classify_error(err)
            dlg = ErrorAlertDialog(err_details, self)
            dlg.exec()

    def _clear_download_worker(self, worker):
        """Clear ``_download_worker`` when the matching worker finishes."""
        if getattr(self, "_download_worker", None) is worker:
            self._download_worker = None

    def _cancel_download(self):
        if self._download_worker:
            self._download_worker.cancel()
            self.cancel_button.setEnabled(False)
            self.log_box.appendPlainText("[INFO] Cancellation requested...")
            import threading
            threading.Thread(
                target=_kill_own_ffmpeg_children,
                kwargs={"only_tracked": True},
                name="ggu-cancel-ffmpeg",
                daemon=True,
            ).start()

    def _on_progress_update(self, data):
        self.transfer_status.set_transfer_state(
            status=data.get("status", "Downloading..."),
            download_rate=data.get("download_rate", "0 B/s"),
            upload_rate=data.get("upload_rate", "0 B/s"),
            transferred=data.get("transferred", "0 B"),
            eta=data.get("eta", "—"),
            progress=data.get("progress", 0)
        )

    def _on_status_update(self, status):
        self.transfer_status.status_label.setText(f"Status: {status}")

    @staticmethod
    def _tab_label(text):
        """Tab titles never use mnemonics: drop & so no stray underline renders."""
        return str(text or "").replace("&", "")

    # ---- Download queue panel -------------------------------------------------

    def _queue_reset(self, pairs):
        """(Re)build queue rows from a list of (title, url) planned items."""
        self._queue_rows = {}
        self._active_queue_url = ""
        self.queue_table.setRowCount(0)
        self.queue_retry_btn.setEnabled(False)
        # Keep Clear Queue disabled while downloads are in progress to prevent
        # table corruption; it is re-enabled in _on_queue_completed.
        self.queue_clear_btn.setEnabled(False)
        for index, (title, url) in enumerate(pairs, 1):
            row = self.queue_table.rowCount()
            self.queue_table.insertRow(row)
            num_item = QTableWidgetItem(str(index))
            title_item = QTableWidgetItem(title or url)
            title_item.setToolTip(url)
            title_item.setData(Qt.ItemDataRole.UserRole, url)
            status_item = QTableWidgetItem("Queued")
            for column, item in enumerate((num_item, title_item, status_item,
                                           QTableWidgetItem("\u2014"),
                                           QTableWidgetItem("\u2014"),
                                           QTableWidgetItem("\u2014"))):
                self.queue_table.setItem(row, column, item)
            self._queue_rows.setdefault(url, row)

    def _queue_row_for_url(self, url):
        row = self._queue_rows.get(url)
        if row is None or row >= self.queue_table.rowCount():
            return None
        return row

    def _record_queued_history_batch(self, items, format_type="", fingerprint=""):
        """Batch-write Queued entries into history.json in a single atomic save."""
        if not items:
            return
        try:
            history = load_history()
            queued_urls = {str(url) for _title, url in items if url}
            if not queued_urls:
                return
            history = [entry for entry in history if entry.get("url") not in queued_urls]
            timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
            new_entries = []
            seen = set()
            for title, url in items:
                if not url or url in seen:
                    continue
                seen.add(url)
                new_entries.append({
                    "url": url,
                    "title": title or url,
                    "format": format_type,
                    "status": "Queued",
                    "fingerprint": fingerprint,
                    "output_dir": "",
                    "final_file": "",
                    "timestamp": timestamp,
                })
            save_history((new_entries + history)[:500])
        except Exception as exc:
            logger.warning("Failed to batch-record queued history entries: %s", exc)

    def _queue_status_color(self, role: str) -> str:
        tokens = theme_palette_tokens(self._config.get("theme_colors"))
        if role == "downloading":
            return tokens["info"]
        if role == "completed":
            return tokens["success"]
        if role == "cancelled":
            return tokens["warning"]
        if role == "failed":
            return tokens["danger"]
        return tokens["text"]

    def _refresh_queue_status_colors(self):
        if not hasattr(self, "queue_table"):
            return
        for row in range(self.queue_table.rowCount()):
            item = self.queue_table.item(row, 2)
            if item is None:
                continue
            role = item.data(Qt.ItemDataRole.UserRole)
            if role:
                item.setForeground(QColor(self._queue_status_color(str(role))))

    def _queue_set_status(self, url, status, color_role=None):
        row = self._queue_row_for_url(url)
        if row is None:
            return
        item = self.queue_table.item(row, 2)
        item.setText(status)
        if color_role:
            role = str(color_role)
            if role.startswith("#"):
                item.setForeground(QColor(role))
            else:
                item.setData(Qt.ItemDataRole.UserRole, role)
                item.setForeground(QColor(self._queue_status_color(role)))

    def _on_queue_items_planned(self, pairs):
        self._queue_reset(pairs)
        worker = self._download_worker
        if worker is not None:
            fingerprint = compute_settings_fingerprint(worker.settings)
            self._record_queued_history_batch(
                [(title or url, url) for title, url in pairs],
                format_type=worker.settings.get("format", "video"),
                fingerprint=fingerprint,
            )
        if self._tray_state == "downloading":
            self._refresh_tray_appearance()

    def _on_queue_item_started(self, url, _index, _total):
        self._active_queue_url = url
        self._queue_set_status(url, "Downloading", "downloading")
        row = self._queue_row_for_url(url)
        if row is not None:
            self.queue_table.item(row, 3).setText("0%")
        if self._tray_state == "downloading":
            self._refresh_tray_appearance()

    def _on_queue_progress(self, data):
        url = data.get("url")
        if url:
            row = self._queue_row_for_url(url)
        else:
            index = data.get("item_index") or 0
            row = index - 1 if 1 <= index <= self.queue_table.rowCount() else None
            if row is None:
                active_url = getattr(self, "_active_queue_url", "")
                if active_url:
                    row = self._queue_row_for_url(active_url)
        if row is None or row >= self.queue_table.rowCount():
            return
        progress = data.get("progress") or 0
        self.queue_table.item(row, 3).setText(f"{progress:.0f}%")
        self.queue_table.item(row, 4).setText(data.get("download_rate") or "\u2014")
        self.queue_table.item(row, 5).setText(data.get("eta") or "\u2014")

    def _apply_queue_failure_details(self, url: str, details):
        row = self._queue_row_for_url(url)
        if row is None or details is None:
            return
        item = self.queue_table.item(row, 2)
        if item is None:
            return
        label = f"Failed [{details.code}]: {details.title}"
        if len(label) > 52:
            label = label[:49] + "…"
        item.setText(label)
        item.setData(Qt.ItemDataRole.UserRole, "failed")
        item.setForeground(QColor(self._queue_status_color("failed")))
        item.setToolTip(
            f"[{details.code}] {details.title}\n"
            f"{details.simple_message}\n"
            f"Recommended Action: {details.recommendation}"
        )

    def _on_queue_item_finished(self, url, succeeded, _format_type, result=None):
        row = self._queue_row_for_url(url)
        payload = result if isinstance(result, dict) else {}
        if row is not None:
            if payload.get("title"):
                title_item = self.queue_table.item(row, 1)
                if title_item is not None and (not title_item.text() or title_item.text() == url):
                    title_item.setText(str(payload["title"]))
            self.queue_table.item(row, 3).setText("100%" if succeeded else "\u2014")
            self.queue_table.item(row, 4).setText("\u2014")
            self.queue_table.item(row, 5).setText("\u2014")
        if succeeded:
            self._queue_set_status(url, "Completed", "completed")
        else:
            is_cancelled = bool(
                (payload.get("job") or {}).get("status") == "cancelled"
                or (self._download_worker is not None and self._download_worker.cancelled)
            )
            if is_cancelled:
                self._queue_set_status(url, "Cancelled", "cancelled")
                return
            details = self._failed_by_url.get(url)
            if details is None and (payload.get("error") or payload.get("error_code")):
                from ...services.errors import classify_error
                details = classify_error(payload.get("error") or payload.get("error_code"), context=url)
            if details is not None:
                self._apply_queue_failure_details(url, details)
            else:
                self._queue_set_status(url, "Failed", "failed")
        if self._tray_state == "downloading":
            self._refresh_tray_appearance()

    def _on_queue_completed(self, _success_count, _failure_count):
        # Anything still marked queued was skipped (cancel or duplicate skip).
        for row in range(self.queue_table.rowCount()):
            item = self.queue_table.item(row, 2)
            if item and item.text() == "Queued":
                item.setText("Skipped")
        has_failures = any(
            (self.queue_table.item(r, 2) or QTableWidgetItem("")).text().startswith("Failed")
            for r in range(self.queue_table.rowCount())
        ) or bool(self._failed_this_run)
        self.queue_retry_btn.setEnabled(has_failures)
        self.queue_recovery_btn.setEnabled(bool(self._failed_this_run))

    def _clear_queue_view(self):
        self._queue_rows = {}
        self.queue_table.setRowCount(0)
        self.queue_clear_btn.setEnabled(False)
        self.queue_retry_btn.setEnabled(False)

    def _retry_failed_from_queue(self):
        failed = []
        for row in range(self.queue_table.rowCount()):
            status = self.queue_table.item(row, 2)
            if status and status.text().startswith("Failed"):
                title_item = self.queue_table.item(row, 1)
                url = title_item.data(Qt.ItemDataRole.UserRole) if title_item else ""
                if url and url not in failed:
                    failed.append(url)
        if not failed and self._failed_this_run:
            for item in self._failed_this_run:
                url = item.get("url", "") if isinstance(item, dict) else (item[0] if isinstance(item, (tuple, list)) and item else "")
                cleaned = str(url or "").strip()
                if cleaned and cleaned != "(Queue Worker)" and cleaned not in failed:
                    failed.append(cleaned)
        if not failed:
            QMessageBox.information(self, "Nothing to retry", "No failed items in the current queue.")
            return
        self.url_text.setPlainText("\n".join(failed))
        self._start_download()

    # ---- Batch import / export ------------------------------------------------

    @staticmethod
    def _extract_urls_from_text(text):
        """Pull unique http(s)/www URLs out of arbitrary text, CSV, or JSON."""
        pattern = re.compile(r"https?://[^\s\"'<>)\],]+|www\.[^\s\"'<>)\],]+", re.IGNORECASE)
        cleaned = []
        for url in pattern.findall(text or ""):
            url = url.rstrip(".,;:")
            if url not in cleaned:
                cleaned.append(url)
        return cleaned

    def _append_urls_to_box(self, urls, log_prefix="Imported"):
        existing = [line.strip() for line in self.url_text.toPlainText().splitlines() if line.strip()]
        seen = set(existing)
        added = []
        for raw_url in urls or ():
            cleaned = str(raw_url or "").strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                added.append(cleaned)
        if added:
            self.url_text.setPlainText("\n".join(existing + added))
            self.log_box.appendPlainText(f"[INFO] {log_prefix} {len(added)} link(s) into the download box.")
        return added

    def _init_tray_icon(self):
        """Initialize system tray icon and context menu when supported by the OS."""
        if not QSystemTrayIcon.isSystemTrayAvailable():
            self._tray_icon = None
            self._tray_menu = None
            if hasattr(self, "minimize_to_tray_menu_act"):
                self.minimize_to_tray_menu_act.setEnabled(False)
            return

        tray_icon = QSystemTrayIcon(self)
        tray_menu = QMenu(self)

        self._tray_show_act = QAction(t("tray.hide_window", "Hide to Tray"), self)
        self._tray_show_act.triggered.connect(self._toggle_window_visibility)
        tray_menu.addAction(self._tray_show_act)

        self._tray_cancel_act = QAction(t("tray.cancel_queue", "Cancel Active Queue"), self)
        self._tray_cancel_act.setEnabled(False)
        self._tray_cancel_act.triggered.connect(self._cancel_download)
        tray_menu.addAction(self._tray_cancel_act)

        self._tray_open_folder_act = QAction(t("tray.open_folder", "Open Save Folder"), self)
        self._tray_open_folder_act.triggered.connect(self._open_output_folder)
        tray_menu.addAction(self._tray_open_folder_act)

        tray_menu.addSeparator()

        self._tray_quit_act = QAction(t("tray.quit", "Quit GGU_VDOD"), self)
        self._tray_quit_act.triggered.connect(lambda _checked=False: self.force_close())
        tray_menu.addAction(self._tray_quit_act)

        tray_menu.aboutToShow.connect(self._sync_tray_menu_state)
        tray_icon.setContextMenu(tray_menu)
        tray_icon.activated.connect(self._on_tray_activated)

        self._tray_menu = tray_menu
        self._tray_icon = tray_icon
        self._refresh_tray_appearance()
        self._sync_tray_menu_state()
        tray_icon.show()

    def _active_queue_count(self) -> int:
        active = 0
        if hasattr(self, "queue_table"):
            for row in range(self.queue_table.rowCount()):
                item = self.queue_table.item(row, 2)
                status_text = item.text() if item is not None else ""
                if status_text in ("Queued", "Downloading"):
                    active += 1
        if active <= 0 and self._is_downloading():
            active = max(1, len(getattr(self._download_worker, "urls", ()) or ()))
        return active

    def _refresh_tray_appearance(self, theme=None):
        resolved_theme = normalize_theme(self._config.get("theme_colors") if theme is None else theme)
        icon = tray_status_icon(self._tray_state, theme=resolved_theme)
        if hasattr(self, "minimize_to_tray_menu_act") and not icon.isNull():
            self.minimize_to_tray_menu_act.setIcon(icon)
        tray_icon = getattr(self, "_tray_icon", None)
        if tray_icon is None:
            return
        if not icon.isNull():
            tray_icon.setIcon(icon)
        if self._tray_state == "downloading":
            tip = t(
                "tray.status_downloading",
                "GGU_VDOD — Downloading ({active})",
                active=self._active_queue_count(),
            )
        elif self._tray_state == "error":
            tip = t("tray.status_error", "GGU_VDOD — Attention needed")
        else:
            tip = t("tray.status_idle", "GGU_VDOD — Idle")
        tray_icon.setToolTip(tip)

    def _set_tray_state(self, state: str):
        normalized = str(state or "idle").strip().lower()
        if normalized not in ("idle", "downloading", "error"):
            normalized = "idle"
        self._tray_state = normalized
        self._refresh_tray_appearance()
        self._sync_tray_menu_state()

    def _sync_tray_menu_state(self):
        if hasattr(self, "_tray_show_act"):
            if self.isVisible() and not self.isMinimized():
                self._tray_show_act.setText(t("tray.hide_window", "Hide to Tray"))
            else:
                self._tray_show_act.setText(t("tray.show_window", "Show Window"))
        if hasattr(self, "_tray_cancel_act"):
            self._tray_cancel_act.setEnabled(
                self._tray_state == "downloading" or self._is_downloading()
            )

    def _toggle_window_visibility(self):
        if self.isVisible() and not self.isMinimized():
            self.hide_to_tray(show_message=False)
        else:
            self.bring_to_front()

    def _on_tray_activated(self, reason):
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self._toggle_window_visibility()

    def _show_tray_message(
        self,
        title: str,
        body: str,
        icon: QSystemTrayIcon.MessageIcon = QSystemTrayIcon.MessageIcon.Information,
        timeout_ms: int = 5000,
    ):
        tray_icon = getattr(self, "_tray_icon", None)
        if tray_icon is None:
            return
        try:
            tray_icon.showMessage(title, body, icon, timeout_ms)
        except Exception as exc:
            logger.debug("Tray notification showMessage failed: %s", exc)

    def can_hide_to_tray(self) -> bool:
        """Return whether a system tray icon is active and tray hiding is supported."""
        return bool(getattr(self, "_tray_icon", None) is not None and QSystemTrayIcon.isSystemTrayAvailable())

    def hide_to_tray(self, show_message: bool = True) -> bool:
        """Hide the main window into the system tray while keeping the event loop alive."""
        if not self.can_hide_to_tray():
            return False
        app = QApplication.instance()
        if app is not None:
            if getattr(self, "_saved_quit_on_last_window_closed", None) is None:
                self._saved_quit_on_last_window_closed = app.quitOnLastWindowClosed()
            app.setQuitOnLastWindowClosed(False)
        self.hide()
        self._sync_tray_menu_state()
        if (
            show_message
            and self._is_tray_notifications_enabled()
            and not getattr(self, "_tray_hint_shown", False)
        ):
            self._tray_hint_shown = True
            self._show_tray_message(
                t("tray.hidden_title", "GGU_VDOD Running in Background"),
                t("tray.hidden_body", "Minimized to the system tray. Click the tray icon to restore."),
                QSystemTrayIcon.MessageIcon.Information,
            )
        return True

    def start_minimized_to_tray(self) -> None:
        """Start minimized to the system tray when available, or minimized on taskbar."""
        if not self.hide_to_tray(show_message=False):
            self.showMinimized()

    def force_close(self) -> bool:
        """Close and terminate the application, bypassing minimize-to-tray interception."""
        self._force_quit = True
        return bool(self.close())

    def bring_to_front(self) -> None:
        """Restore the window from minimized or hidden state and bring it to foreground focus."""
        app = QApplication.instance()
        if app is not None:
            saved = getattr(self, "_saved_quit_on_last_window_closed", None)
            if saved is not None:
                app.setQuitOnLastWindowClosed(bool(saved))
                self._saved_quit_on_last_window_closed = None
        state = self.windowState()
        if state & Qt.WindowState.WindowMinimized:
            if state & Qt.WindowState.WindowMaximized:
                self.showMaximized()
            else:
                self.showNormal()
        elif not self.isVisible():
            self.show()
        self.raise_()
        self.activateWindow()
        if self._tray_state == "error" and not self._is_downloading():
            self._set_tray_state("idle")
        else:
            self._sync_tray_menu_state()

    def enqueue_external_urls(self, urls: list[str]) -> list[str]:
        """Append unique non-empty URLs without losing existing text, focus Downloader tab, and preview."""
        cleaned_urls = [str(u).strip() for u in (urls or []) if str(u or "").strip()]
        if not cleaned_urls:
            return []
        added = self._append_urls_to_box(cleaned_urls, log_prefix="Received")
        if hasattr(self, "main_tab_widget"):
            self.main_tab_widget.setCurrentIndex(0)
        if added and not self._preview_timer.isActive():
            self._schedule_preview()
        self.bring_to_front()
        return added

    def _import_links_from_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Import link list", "",
            "Link lists (*.txt *.csv *.json);;All files (*.*)",
        )
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
        except Exception as err:
            from ...services.errors import classify_error
            details = classify_error(err, context=path)
            self.log_box.appendPlainText(
                f"[ERROR] Failed to import links [{details.code}]: {details.simple_message}"
            )
            QMessageBox.warning(
                self,
                f"Import failed: {details.title}",
                f"[{details.code}] {details.simple_message}\n\n{details.recommendation}\n\n{details.raw_log}",
            )
            return
        urls = self._extract_urls_from_text(content)
        if not urls:
            QMessageBox.information(self, "No links found", "No http(s) links were found in that file.")
            return
        self._append_urls_to_box(urls)
        QMessageBox.information(self, "Links imported", f"{len(urls)} link(s) added to the download box.")

    def _import_links_from_clipboard(self):
        urls = self._extract_urls_from_text(QApplication.clipboard().text())
        if not urls:
            QMessageBox.information(self, "Clipboard empty", "No http(s) links were found on the clipboard.")
            return
        self._append_urls_to_box(urls)
        QMessageBox.information(self, "Links imported", f"{len(urls)} link(s) added to the download box.")

    def _collect_failures_for_recovery(self):
        failed = list(self._failed_this_run)
        if not failed:
            from ...config.store import load_history as _load_history
            failed = [
                (h.get("url", ""), "Failed in previous run (from history)")
                for h in _load_history()
                if str(h.get("status", "")).startswith("Failed")
            ]
        return failed

    def _show_batch_recovery_dialog(self):
        failures = self._collect_failures_for_recovery()
        if not failures:
            QMessageBox.information(self, "No failures recorded", "No failed downloads recorded for this run or in history.")
            return
        dlg = BatchRecoveryDialog(
            failures,
            self,
            suppressed_count=getattr(self, "_suppressed_error_alerts", 0),
        )
        result = dlg.exec()
        if result == BatchRecoveryDialog.RESULT_RETRY_FAILED and dlg.retry_urls:
            self.url_text.setPlainText("\n".join(dlg.retry_urls))
            self._start_download()

    def _export_failed_links(self):
        failed = self._collect_failures_for_recovery()
        report = _build_batch_recovery_report_compat(failed)
        items = report.get("items") or []
        if not items:
            QMessageBox.information(self, "Nothing to export", "No failed downloads recorded.")
            return
        default_name = time.strftime("GGU_VDOD_recovery_report_%Y%m%d_%H%M%S.txt")
        path, selected_filter = QFileDialog.getSaveFileName(
            self,
            "Export failed links & recovery report",
            default_name,
            "Recovery Report (*.txt);;JSON Recovery Report (*.json);;Plain URL List (*.txt);;All files (*.*)",
        )
        if not path:
            return
        try:
            parent_dir = os.path.dirname(path)
            if parent_dir:
                os.makedirs(parent_dir, exist_ok=True)
            filter_lower = (selected_filter or "").lower()
            if path.lower().endswith(".json") or "json" in filter_lower:
                content = json.dumps(report, indent=2, ensure_ascii=False)
            elif "plain url" in filter_lower:
                urls = []
                seen = set()
                for item in items:
                    u = str(item.get("url") or "").strip()
                    if u and u != "(Queue Worker)" and u not in seen:
                        seen.add(u)
                        urls.append(u)
                content = "\n".join(urls) + ("\n" if urls else "")
            else:
                content = _format_batch_recovery_text_compat(report)
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
        except Exception as err:
            from ...services.errors import classify_error
            details = classify_error(err, context=path)
            self.log_box.appendPlainText(
                f"[ERROR] Failed to export recovery report [{details.code}]: {details.simple_message}"
            )
            QMessageBox.warning(
                self,
                f"Export failed: {details.title}",
                f"[{details.code}] {details.simple_message}\n\n{details.recommendation}\n\n{details.raw_log}",
            )
            return
        QMessageBox.information(
            self,
            "Exported",
            f"Recovery report ({len(items)} failed item(s)) written to:\n{path}",
        )

    def _play_notification_sound(self):
        """Play completion sound chime if audio alerts are enabled."""
        if not self._is_audio_alerts_enabled():
            return
        import inspect
        from ...services.audio import play_success_sound

        sig = inspect.signature(play_success_sound)
        if "enabled" in sig.parameters:
            play_success_sound(enabled=True)
        else:
            play_success_sound()

    def _on_download_complete(self, success_count, failure_count):
        self._sleep_inhibitor.release("Active download queue")
        self.download_button.setEnabled(True)
        self.cancel_button.setEnabled(False)
        self.queue_clear_btn.setEnabled(True)
        self.queue_recovery_btn.setEnabled(bool(self._failed_this_run) or failure_count > 0)
        self.log_box.appendPlainText(f"\n[FINISHED] Queue finished: {success_count} succeeded, {failure_count} failed.")
        total_failed = max(int(failure_count or 0), len(self._failed_this_run))
        if failure_count > 0 or self._failed_this_run:
            self.transfer_status.status_label.setText(
                f"Status: Downloaded {success_count}; failed {total_failed}."
            )
            banner_msg = f"{total_failed} item(s) failed in this batch."
            if self._suppressed_error_alerts > 0:
                banner_msg += f" ({self._suppressed_error_alerts} alert modal(s) suppressed; all failures captured.)"
            self.recovery_banner_lbl.setText(banner_msg)
            self.recovery_banner.show()
            self._set_tray_state("error")
        else:
            self.recovery_banner.hide()
            self.transfer_status.status_label.setText(f"Status: Downloaded {success_count}; no failures.")
            self._set_tray_state("idle")
            if success_count > 0:
                self._play_notification_sound()

        if (
            self._is_tray_notifications_enabled()
            and getattr(self, "_tray_icon", None) is not None
            and (not self.isVisible() or self.isMinimized())
        ):
            if total_failed > 0 or self._failed_this_run:
                self._show_tray_message(
                    t("tray.failed_title", "Download Queue Finished with Errors"),
                    t(
                        "tray.failed_body",
                        "{succeeded} succeeded, {failed} failed.",
                        succeeded=success_count,
                        failed=total_failed,
                    ),
                    QSystemTrayIcon.MessageIcon.Warning,
                )
            else:
                self._show_tray_message(
                    t("tray.completed_title", "Download Queue Completed"),
                    t(
                        "tray.completed_body",
                        "{succeeded} item(s) downloaded successfully.",
                        succeeded=success_count,
                    ),
                    QSystemTrayIcon.MessageIcon.Information,
                )

    def _queue_error_alert(self, url, error_message):
        """Always record every failure and show classified alerts up to the modal cap."""
        from ...services.errors import classify_error

        details = classify_error(error_message, context=url)
        self._failed_this_run.append({
            "url": str(url or ""),
            "code": details.code,
            "title": details.title,
            "message": details.simple_message,
            "recommendation": details.recommendation,
            "action_type": details.action_type,
            "raw_log": details.raw_log,
        })
        if url:
            self._failed_by_url[url] = details
            self._apply_queue_failure_details(url, details)
        self.queue_recovery_btn.setEnabled(True)

        if len(self._pending_error_alerts) >= 25:
            self._suppressed_error_alerts += 1
            if not self._error_overflow_notified:
                self._error_overflow_notified = True
                self.log_box.appendPlainText(
                    "[WARNING] More than 25 errors occurred; remaining modal alerts suppressed to prevent dialog storm. "
                    "All failures are recorded in the Batch Recovery Report."
                )
            return
        self._pending_error_alerts.append((details, str(url or "")))
        self._show_next_error_alert()

    def _show_next_error_alert(self):
        if self._active_error_alert is not None:
            return
        if not self._pending_error_alerts:
            return

        entry = self._pending_error_alerts.pop(0)
        if isinstance(entry, tuple) and len(entry) == 2:
            details, url = entry
        else:
            details, url = entry, ""

        dialog = ErrorAlertDialog(details, self, url=url)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        dialog.setWindowModality(Qt.WindowModality.ApplicationModal)
        self._active_error_alert = dialog
        dialog.finished.connect(self._on_error_alert_closed)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _retry_queue_after_alert(self):
        if self._download_worker and self._download_worker.isRunning():
            self._download_worker.wait(100)
        if self._download_worker and self._download_worker.isRunning():
            self.log_box.appendPlainText(
                "[INFO] Download queue is still active; click 'Retry Failed' after the batch finishes."
            )
            return
        self._pending_error_alerts.clear()
        has_failed = any(
            (self.queue_table.item(r, 2) or QTableWidgetItem("")).text().startswith("Failed")
            for r in range(self.queue_table.rowCount())
        ) or bool(self._failed_this_run)
        if has_failed:
            self._retry_failed_from_queue()
        elif self.url_text.toPlainText().strip():
            self._start_download()

    def _handle_error_alert_action(self, result: int, source: str = "download"):
        if result == ErrorAlertDialog.RESULT_RETRY:
            if source == "update":
                self._check_for_updates_clicked()
            else:
                self._retry_queue_after_alert()
        elif result == ErrorAlertDialog.RESULT_CHANGE_DIR:
            self._choose_output_folder()
        elif result == ErrorAlertDialog.RESULT_AUTH_SETUP:
            if hasattr(self, "main_tab_widget") and hasattr(self, "account_widget"):
                self.main_tab_widget.setCurrentWidget(self.account_widget)
        elif result == ErrorAlertDialog.RESULT_FFMPEG_BROWSE:
            if hasattr(self, "advanced_toggle") and not self.advanced_toggle.isChecked():
                self.advanced_toggle.setChecked(True)
            self._choose_ffmpeg_file()
        elif result == ErrorAlertDialog.RESULT_CHANGE_QUALITY:
            if hasattr(self, "main_tab_widget") and hasattr(self, "content_scroll"):
                self.main_tab_widget.setCurrentWidget(self.content_scroll)
            if hasattr(self, "quality_combo"):
                self.quality_combo.setFocus()

    def _on_error_alert_closed(self, result):
        self._active_error_alert = None
        self._handle_error_alert_action(result, source="download")
        QTimer.singleShot(0, self._show_next_error_alert)

    def _on_item_finished(self, url, succeeded, format_type, result=None):
        fingerprint = ""
        if self._download_worker is not None and succeeded:
            fingerprint = compute_settings_fingerprint(self._download_worker.settings)
        payload = result if isinstance(result, dict) else {}
        title = str(payload.get("title") or "")
        output_dir = str(payload.get("output_dir") or "")
        final_file = str(payload.get("final_file") or "")
        if succeeded:
            history_status = "Completed"
        else:
            is_cancelled = bool(
                (payload.get("job") or {}).get("status") == "cancelled"
                or (self._download_worker is not None and self._download_worker.cancelled)
            )
            history_status = "Cancelled" if is_cancelled else "Failed"
        update_history_entry(
            url,
            history_status,
            title=title,
            format_type=format_type,
            fingerprint=fingerprint,
            output_dir=output_dir,
            final_file=final_file,
        )
        if succeeded and self.queue_table.rowCount() > 1:
            self._play_notification_sound()

    def closeEvent(self, event):
        """Intercept close into tray when enabled, otherwise run cleanup before exit."""
        if (
            self._is_minimize_to_tray_enabled()
            and not getattr(self, "_force_quit", False)
            and self.can_hide_to_tray()
        ):
            event.ignore()
            self.hide_to_tray(show_message=True)
            return

        app = QApplication.instance()
        if app is not None:
            saved = getattr(self, "_saved_quit_on_last_window_closed", None)
            if saved is not None:
                app.setQuitOnLastWindowClosed(bool(saved))
                self._saved_quit_on_last_window_closed = None

        self._ghost_timer.stop()
        self._preview_timer.stop()
        sched_timer = getattr(self, "_scheduled_update_timer", None)
        if sched_timer is not None:
            sched_timer.stop()
        self._pending_error_alerts.clear()
        if self._active_error_alert is not None:
            try:
                self._active_error_alert.close()
            except Exception as exc:
                logger.debug("Could not close active error alert on shutdown: %s", exc)
            self._active_error_alert = None

        for child_name in ("account_widget", "test_inbox_widget", "transfer_status"):
            child = getattr(self, child_name, None)
            if child and hasattr(child, "shutdown"):
                child.shutdown()
        if getattr(self, "_i18n_connected", False):
            self._i18n_connected = False
            try:
                i18n.language_changed.disconnect(self._retranslate_ui)
            except (RuntimeError, TypeError):
                pass
        banner = getattr(self, "update_banner", None)
        if banner is not None and not getattr(self, "_update_banner_i18n_disconnected", False):
            self._update_banner_i18n_disconnected = True
            try:
                i18n.language_changed.disconnect(banner.retranslate_ui)
            except (RuntimeError, TypeError):
                pass
        if self._download_worker and self._download_worker.isRunning():
            self._download_worker.cancel()
            detach_running_worker(self._download_worker, grace_ms=2500)
        for worker in tuple(self._preview_workers | self._thumbnail_workers | self._format_workers):
            detach_running_worker(worker, grace_ms=400)
        scheduled = getattr(self, "_scheduled_update_worker", None)
        detach_running_worker(scheduled, grace_ms=400)
        update_dl = getattr(self, "_update_dl_worker", None)
        if update_dl is not None:
            if hasattr(update_dl, "cancel"):
                update_dl.cancel()
            detach_running_worker(update_dl, grace_ms=400)
        update_fetch = getattr(self, "_update_fetch_worker", None)
        detach_running_worker(update_fetch, grace_ms=400)
        for worker_attr in ("_verify_worker", "_uninstall_worker", "_restart_worker"):
            detach_running_worker(getattr(self, worker_attr, None), grace_ms=400)
        self._save_settings()

        try:
            self._sleep_inhibitor.release_all()
        except Exception as exc:
            logger.debug("Failed releasing sleep inhibitor during close: %s", exc)
        tray_icon = getattr(self, "_tray_icon", None)
        if tray_icon is not None:
            try:
                tray_icon.hide()
            except Exception as exc:
                logger.debug("Failed hiding tray icon during close: %s", exc)

        try:
            from ...services.cookies import purge_process_temporary_cookie_files
            from ...auth.manager import AuthManager
            purge_process_temporary_cookie_files()
            AuthManager.purge_expired_sessions()
            _kill_own_ffmpeg_children()
        except Exception as exc:
            logger.warning("Cleanup failed during window close: %s", exc)
        super().closeEvent(event)

    # Dialog Connectors
    def _show_complex_options_help(self):
        title = t("help.dialog_title", "Complex Options Reference Guide")
        hdr = t("help.dialog_header", "Complex & Advanced Options Reference Guide")
        ffmpeg_desc = t("help.ffmpeg_desc", "Custom path to ffmpeg.exe for merging audio/video streams, converting containers, and re-encoding.")
        cookies_desc = t("help.cookies_desc", "Load authenticated session cookies directly from Chrome, Firefox, Edge, Brave, etc., to bypass age limits or login screens.")
        proxy_desc = t("help.proxy_desc", "Route HTTP/HTTPS/SOCKS traffic through a proxy server (format: http://user:pass@host:port).")
        subs_desc = t("help.subs_desc", "Select language codes (e.g. en.*, es) to download and embed closed captions or auto-generated tracks.")
        fmt_desc = t("help.fmt_desc", "Specify raw yt-dlp format codes (e.g. 137+140) after running List Formats.")
        codec_desc = t("help.codec_desc", "Re-encode video using H.264, H.265, VP9, or AV1 with custom bitrate targets (e.g. 8000k).")
        res_desc = t("help.res_desc", "Override output video dimensions (e.g. 1920x1080, 1080p) and frame rates (e.g. 60 FPS).")
        sample_desc = t("help.sample_desc", "Override audio frequency (e.g. 48000 Hz) and channel layout (Mono/Stereo).")

        msg = (
            f"<h3>{hdr}</h3><hr>"
            f"<p><b>FFmpeg Location:</b> {ffmpeg_desc}</p>"
            f"<p><b>Browser Cookies:</b> {cookies_desc}</p>"
            f"<p><b>Proxy:</b> {proxy_desc}</p>"
            f"<p><b>Subtitles:</b> {subs_desc}</p>"
            f"<p><b>Exact Format IDs:</b> {fmt_desc}</p>"
            f"<p><b>Video Codec & Bitrate:</b> {codec_desc}</p>"
            f"<p><b>Resolution & FPS:</b> {res_desc}</p>"
            f"<p><b>Sample Rate & Channels:</b> {sample_desc}</p>"
        )
        QMessageBox.information(self, title, msg)

    def _show_key_bindings_dialog(self):
        dlg = KeyBindingsDialog(self._config.get("key_bindings"), self._config.get("scroll_speed", SCROLL_SPEED_DEFAULT), self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            bindings, speed = dlg.get_settings()
            self._config["key_bindings"] = bindings
            self._config["scroll_speed"] = speed
            if self._persist_settings:
                settings_manager.replace(self._config)
            self._apply_preferences()

    def _show_history_dialog(self):
        dlg = LinkHistoryDialog(self)
        dlg.exec()

    def _show_library_dialog(self):
        dlg = LibraryDialog(self.output_path.text().strip() or get_default_output_dir(), self)
        dlg.exec()

    def _show_media_inspector(self, target_path: str = None):
        if not target_path or not isinstance(target_path, str):
            file_path, _ = QFileDialog.getOpenFileName(self, "Select Media File to Inspect", "", "Media Files (*.mp4 *.mkv *.mov *.avi *.webm *.mp3 *.flac *.wav *.m4a *.aac *.ogg *.opus);;All Files (*.*)")
            if not file_path:
                return
            target_path = file_path

        dlg = DeepMediaInspectorDialog(target_path, self)
        dlg.exec()

    def _choose_subtitle_languages(self):
        dlg = SubtitleLanguagesDialog(self.sub_lang_input.text().strip(), self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.sub_lang_input.setText(dlg.get_selected_string())

    def _on_pattern_preset_changed(self, idx: int):
        if idx == 1:
            self.pattern_input.setText("%(title)s [%(height)sp]")
        elif idx == 2:
            self.pattern_input.setText("%(uploader)s/%(title)s")
        elif idx == 3:
            self.pattern_input.setText("%(upload_date)s/%(title)s")
        elif idx == 4:
            self.pattern_input.setText("%(height)sp/%(title)s")
        elif idx == 5:
            self.pattern_input.setText("%(playlist_title)s/%(playlist_index)s - %(title)s")
        elif idx == 6:
            self.pattern_input.setText("%(title)s (%(id)s)")

    def _show_font_dialog(self):
        dlg = FontPreferencesDialog(QFont(self.font_family, self.base_font_size), self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            family, size = dlg.get_font_choice()
            self.font_family = family
            self.base_font_size = self._clamp_font_size(size)
            self._apply_ui_theme()
            if self._persist_settings:
                self._save_settings()

    def _show_theme_dialog(self):
        dlg = ThemePreferencesDialog(self._config.get("theme_colors"), self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            name, colors = dlg.get_theme_settings()
            self._config["theme_name"] = name
            self._config["theme_colors"] = colors
            self._apply_ui_theme()
            if self._persist_settings:
                self._save_settings()

    def _show_supported_platforms_dialog(self):
        dlg = SupportedPlatformsDialog(self)
        dlg.exec()

    def _show_updates_dialog(self):
        dlg = UpdateCheckDialog(self)
        dlg.exec()

    def _show_help_dialog(self):
        dlg = HelpCenterDialog(self)
        dlg.exec()

    def _show_about_dialog(self):
        dlg = AboutDialog(self)
        dlg.exec()

    def _check_for_updates_clicked(self):
        if getattr(self, "_update_dl_worker", None) and self._update_dl_worker.isRunning():
            return
        existing_fetch = getattr(self, "_update_fetch_worker", None)
        if existing_fetch is not None and existing_fetch.isRunning():
            return
        detach_running_worker(existing_fetch, grace_ms=0)

        self.update_btn.setEnabled(False)
        self.update_btn.setText(t("home.checking_updates", "Checking…"))
        self._update_fetch_worker = UpdateFetchWorker(self)
        self._update_fetch_worker.checked.connect(self._on_update_check_done)
        self._update_fetch_worker.failed.connect(self._on_update_check_failed)
        self._update_fetch_worker.finished.connect(self._on_update_check_finished)
        self._update_fetch_worker.start()

    def _on_update_check_finished(self):
        self.update_btn.setEnabled(True)
        self.update_btn.setText(t("home.update_btn", "Check for Updates"))
        self.update_btn.setMinimumWidth(self.update_btn.sizeHint().width() + 16)

    def _on_update_check_failed(self, error):
        """Explain update-check failures in simple English with a recommended fix."""
        from ...services.errors import classify_error

        details = classify_error(error, context="update check")
        dlg = ErrorAlertDialog(details, self)
        result = dlg.exec()
        if result == ErrorAlertDialog.RESULT_RETRY:
            worker = getattr(self, "_update_fetch_worker", None)
            if worker is not None and worker.isRunning():
                worker.wait(200)
        self._handle_error_alert_action(result, source="update")

    def _on_update_check_done(self, release):
        from ...services import updates
        from ...core.version import DEVELOPMENT_BUILD_LABEL
        if not isinstance(release, dict):
            self.log_box.appendPlainText("[WARNING] Update check returned malformed release data.")
            self.update_banner.show_error(
                "GitHub update check returned unexpected metadata.",
                raw_details=f"Expected release dict, got: {type(release).__name__}",
            )
            return
        tag_name = release.get("tag_name") or "unknown"
        latest = updates.is_newer(release.get("version_tuple", ()))
        if not latest:
            QMessageBox.information(
                self, "Up to date",
                f"This app: {DEVELOPMENT_BUILD_LABEL}\n"
                f"Latest GitHub release: {tag_name}\n\n"
                "You are running the newest published release."
            )
            return

        installer_url = release.get("installer_url")
        if not installer_url:
            answer = QMessageBox.question(
                self,
                "Update available",
                f"This app: {DEVELOPMENT_BUILD_LABEL}\n"
                f"Latest release: {tag_name}\n\n"
                "A newer version is available, but no direct installer asset was found.\n"
                "Open the GitHub Releases page to download it manually?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            if answer == QMessageBox.StandardButton.Yes:
                QDesktopServices.openUrl(QUrl(release.get("html_url") or "https://github.com/XerumGG/GGU_VDOD/releases/latest"))
            return

        self.update_banner.show_available(release)

    def _start_update_download(self):
        import tempfile
        release = self.update_banner.release_info
        if not isinstance(release, dict) or not release:
            return

        existing_dl = getattr(self, "_update_dl_worker", None)
        if existing_dl is not None:
            if hasattr(existing_dl, "cancel"):
                existing_dl.cancel()
            detach_running_worker(existing_dl, grace_ms=400)

        installer_url = release.get("installer_url")
        if not installer_url:
            self.update_banner.show_error(
                "No installer download URL is available for this release.",
                raw_details="Missing installer_url in release metadata.",
            )
            return
        expected_sha256 = str(release.get("sha256") or "")
        self._pending_update_sha256 = expected_sha256
        tag_name = release.get("tag_name") or "latest"
        dest = os.path.join(tempfile.gettempdir(), f"GGU_VDOD-setup-{tag_name}-{os.getpid()}.exe")
        self.log_box.appendPlainText(
            f"[UPDATE] Downloading {tag_name} — the app will close when the setup launches."
        )

        self.update_banner.show_downloading()

        self._update_dl_worker = UpdateDownloadWorker(
            installer_url, dest, self, expected_sha256=expected_sha256
        )
        self._update_dl_worker.progressed.connect(self.update_banner.update_progress)
        self._update_dl_worker.finished_ok.connect(self._on_update_download_finished)
        self._update_dl_worker.failed.connect(self._on_update_download_failed)
        self._update_dl_worker.start()

    def _cancel_update_download(self):
        if getattr(self, "_update_dl_worker", None):
            self._update_dl_worker.cancel()
        self.update_banner.hide()

    def _on_update_download_finished(self, dest):
        try:
            st = os.stat(dest)
            expected_sha256 = str(getattr(self, "_pending_update_sha256", "") or "")
            self._verified_installer_meta = (os.path.abspath(dest), expected_sha256, st.st_size, st.st_mtime_ns)
        except OSError as exc:
            logger.debug("Could not stat downloaded installer %s: %s", dest, exc)
            self._verified_installer_meta = None
        self.update_banner.show_ready(dest)

    def _on_update_download_failed(self, error):
        from ...services.errors import classify_error

        details = classify_error(error, context="update download")
        summary = f"{details.title} — {details.simple_message}"
        raw_details = (
            f"[{details.code}] {details.title}\n"
            f"{details.simple_message}\n\n"
            f"Recommended Action: {details.recommendation}\n\n"
            f"{details.raw_log}"
        )
        self.log_box.appendPlainText(f"[UPDATE] Download failed [{details.code}]: {summary}")
        self.update_banner.show_error(summary, raw_details=raw_details)

    def _handle_installer_verification_failure(self, path: str, reason: str):
        try:
            if os.path.exists(path):
                os.remove(path)
        except Exception as rm_err:
            self.log_box.appendPlainText(f"[WARNING] Could not remove invalid installer '{path}': {rm_err}")
        display_reason = reason or "Downloaded file failed verification."
        self.log_box.appendPlainText(f"[UPDATE] {display_reason}; deleted.")
        self.update_banner.show_error(
            display_reason,
            raw_details=f"Installer Verification Failed\nPath: {path}\nReason: {display_reason}",
        )

    def _execute_verified_installer(self, path: str):
        self.log_box.appendPlainText(f"[UPDATE] Launching installer: {path}")
        try:
            os.startfile(path)
        except Exception as start_err:
            logger.debug("os.startfile failed for %s (%s); falling back to Popen", path, start_err)
            import subprocess
            try:
                subprocess.Popen([path], shell=True)
            except Exception as err:
                QMessageBox.critical(
                    self,
                    "Could not launch installer",
                    f"The update downloaded to:\n{path}\n\nRun it manually to finish updating.\n\nError: {err}",
                )
                return  # do NOT quit: let the user run it by hand
        QApplication.quit()

    def _on_installer_verified(self, ok: bool, reason: str, path: str):
        if hasattr(self.update_banner, "primary_btn"):
            self.update_banner.primary_btn.setEnabled(True)
        if not ok:
            self._handle_installer_verification_failure(path, reason)
            return
        self._execute_verified_installer(path)

    def _launch_update(self, path):
        from ...services import updates
        release = getattr(self.update_banner, "release_info", None) or {}
        expected_sha256 = str(
            getattr(self, "_pending_update_sha256", "") or release.get("sha256") or ""
        )
        if not path:
            self.log_box.appendPlainText("[UPDATE] No installer path was provided; verification skipped.")
            self.update_banner.show_error("No installer path was provided for verification.")
            return

        # Fast-fail missing / non-PE files immediately without hashing on the UI thread.
        if hasattr(updates, "verify_installer_detailed"):
            header_ok, header_reason = updates.verify_installer_detailed(path, expected_sha256="")
        else:
            header_ok = updates.verify_installer_file(path, expected_sha256="")
            header_reason = "" if header_ok else "Downloaded file failed installer verification (invalid PE executable)."
        if not header_ok:
            self._handle_installer_verification_failure(path, header_reason)
            return

        if not expected_sha256:
            self._execute_verified_installer(path)
            return

        try:
            st = os.stat(path)
            current_meta = (os.path.abspath(path), expected_sha256, st.st_size, st.st_mtime_ns)
        except OSError:
            current_meta = None
        if current_meta is not None and current_meta == getattr(self, "_verified_installer_meta", None):
            self._execute_verified_installer(path)
            return

        if getattr(self, "_verify_worker", None) and self._verify_worker.isRunning():
            return
        if hasattr(self.update_banner, "primary_btn"):
            self.update_banner.primary_btn.setEnabled(False)
        self.log_box.appendPlainText("[UPDATE] Verifying installer SHA-256 checksum in background...")
        self._verify_worker = InstallerVerifyWorker(path, expected_sha256=expected_sha256, parent=self)
        self._verify_worker.verified.connect(self._on_installer_verified)
        self._verify_worker.finished.connect(lambda: setattr(self, "_verify_worker", None))
        self._verify_worker.start()

    def _run_uninstall_flow(self):
        from ...services.updates import find_installed_uninstaller
        uninstaller = find_installed_uninstaller()
        box = QMessageBox(self)
        box.setWindowTitle("Uninstall GGU_VDOD")
        box.setIcon(QMessageBox.Icon.Question)
        wipe = False
        if uninstaller:
            box.setText("Remove GGU_VDOD from this computer?")
            wipe_btn = box.addButton("Uninstall + wipe settings/sessions", QMessageBox.ButtonRole.DestructiveRole)
            keep_btn = box.addButton("Uninstall app only", QMessageBox.ButtonRole.AcceptRole)
            cancel_btn = box.addButton(QMessageBox.StandardButton.Cancel)
            box.setDefaultButton(cancel_btn)
            box.exec()
            clicked = box.clickedButton()
            if clicked not in (wipe_btn, keep_btn):
                return
            wipe = clicked is wipe_btn
        else:
            box.setText(
                "This copy looks portable or run from source.\n"
                "Delete its folder to remove it.\n\nAlso wipe local data "
                "(settings, history, sessions) now?"
            )
            yes = box.addButton("Wipe local data", QMessageBox.ButtonRole.DestructiveRole)
            box.addButton(QMessageBox.StandardButton.Cancel)
            box.exec()
            if box.clickedButton() is not yes:
                return
            wipe = True
            uninstaller = ""

        if wipe:
            from ...services.updates import get_config_dir

            if getattr(self, "_uninstall_worker", None) and self._uninstall_worker.isRunning():
                return
            self._uninstall_worker = UninstallWipeWorker(get_config_dir(), self)
            self._uninstall_worker.completed.connect(
                lambda err, u=uninstaller: self._on_uninstall_wipe_completed(err, u)
            )
            self._uninstall_worker.finished.connect(lambda: setattr(self, "_uninstall_worker", None))
            self._uninstall_worker.start()
            return

        self._launch_uninstaller_and_quit(uninstaller)

    def _on_uninstall_wipe_completed(self, err: str, uninstaller: str):
        if err:
            self.log_box.appendPlainText(f"[ERROR] Could not fully wipe local data: {err}")
        else:
            self.log_box.appendPlainText("[INFO] Local data wiped (settings, sessions, history).")
        self._launch_uninstaller_and_quit(uninstaller)

    def _launch_uninstaller_and_quit(self, uninstaller: str):
        if uninstaller:
            import subprocess
            self.log_box.appendPlainText("[INFO] Launching uninstaller…")
            subprocess.Popen([uninstaller, "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART"], close_fds=True)
            QApplication.quit()

    def _force_restart_app(self):
        """Force restart application (reboot) on Ctrl+Shift+` or menu selection."""
        if getattr(self, "_restart_worker", None) and self._restart_worker.isRunning():
            return
        self._force_quit = True
        self.log_box.appendPlainText("[INFO] Force restart requested. Terminating processes and relaunching...")
        self._save_settings()
        try:
            self._sleep_inhibitor.release_all()
        except Exception as exc:
            logger.debug("Failed releasing sleep inhibitor during restart: %s", exc)
        tray_icon = getattr(self, "_tray_icon", None)
        if tray_icon is not None:
            try:
                tray_icon.hide()
            except Exception as exc:
                logger.debug("Failed hiding tray icon during restart: %s", exc)
        self._restart_worker = RestartCleanupWorker(self)
        self._restart_worker.finished.connect(self._on_restart_cleanup_finished)
        self._restart_worker.start()

    def _on_restart_cleanup_finished(self):
        self._restart_worker = None
        from PySide6.QtCore import QProcess
        QProcess.startDetached(sys.executable, sys.argv)
        QApplication.quit()

    def _change_language(self, code: str):
        i18n.set_language(code, save_pref=True)
        for c, act in getattr(self, "_lang_actions", {}).items():
            act.setChecked(c == code)
        self._retranslate_ui()

    def _retranslate_ui(self):
        self.setWindowTitle(APP_NAME)
        # Top Menus
        if hasattr(self, "file_menu"):
            self.file_menu.setTitle(t("menu.file", "File"))
        if hasattr(self, "edit_menu"):
            self.edit_menu.setTitle(t("menu.edit", "Edit"))
        if hasattr(self, "view_menu"):
            self.view_menu.setTitle(t("menu.view", "View"))
        if hasattr(self, "help_menu"):
            self.help_menu.setTitle(t("menu.help", "Help"))
        if hasattr(self, "about_menu"):
            self.about_menu.setTitle(t("menu.about", "About"))
        if hasattr(self, "lang_menu"):
            self.lang_menu.setTitle(t("menu.language", "Language"))

        # Actions
        if hasattr(self, "new_list_act"):
            self.new_list_act.setText(t("menu.new_list", "New link list"))
        if hasattr(self, "open_folder_act"):
            self.open_folder_act.setText(t("menu.open_folder", "Open save folder"))
        if hasattr(self, "import_file_act"):
            self.import_file_act.setText(t("menu.import_file", "Import link list from file..."))
        if hasattr(self, "import_clip_act"):
            self.import_clip_act.setText(t("menu.import_clip", "Import links from clipboard"))
        if hasattr(self, "export_failed_act"):
            self.export_failed_act.setText(t("menu.export_failed", "Export failed links..."))
        if hasattr(self, "history_act"):
            self.history_act.setText(t("menu.history", "Link history..."))
        if hasattr(self, "minimize_to_tray_menu_act"):
            self.minimize_to_tray_menu_act.setText(t("menu.minimize_to_tray", "Hide to System Tray"))
        if hasattr(self, "exit_act"):
            self.exit_act.setText(t("menu.exit", "Exit"))
        if hasattr(self, "undo_act"):
            self.undo_act.setText(t("menu.undo", "Undo"))
        if hasattr(self, "redo_act"):
            self.redo_act.setText(t("menu.redo", "Redo"))
        if hasattr(self, "cut_act"):
            self.cut_act.setText(t("menu.cut", "Cut"))
        if hasattr(self, "copy_act"):
            self.copy_act.setText(t("menu.copy", "Copy"))
        if hasattr(self, "paste_act"):
            self.paste_act.setText(t("menu.paste", "Paste"))
        if hasattr(self, "select_all_act"):
            self.select_all_act.setText(t("menu.select_all", "Select all"))
        if hasattr(self, "pref_bindings_act"):
            self.pref_bindings_act.setText(t("menu.pref_bindings", "Preferences - Key bindings and scroll speed..."))
        if hasattr(self, "pref_font_act"):
            self.pref_font_act.setText(t("menu.pref_font", "Preferences - UI Font panel..."))
        if hasattr(self, "pref_theme_act"):
            self.pref_theme_act.setText(t("menu.pref_theme", "Preferences - Themes and colors..."))
        if hasattr(self, "audio_alerts_act"):
            self.audio_alerts_act.setText(t("settings.audio_alerts", "Audio Error & Completion Alerts"))
        if hasattr(self, "minimize_to_tray_act"):
            self.minimize_to_tray_act.setText(t("menu.tray_mode_toggle", "Minimize to Tray on Close"))
        if hasattr(self, "tray_notifications_act"):
            self.tray_notifications_act.setText(t("menu.tray_notifications_toggle", "Tray Completion Notifications"))
        if hasattr(self, "prevent_sleep_act"):
            self.prevent_sleep_act.setText(t("menu.prevent_sleep_toggle", "Prevent System Sleep While Downloading"))
        if hasattr(self, "restart_act"):
            self.restart_act.setText(t("menu.restart", "Force restart application (reboot)"))
        if hasattr(self, "library_act"):
            self.library_act.setText(t("menu.library", "Downloaded content library..."))
        if hasattr(self, "inspect_act"):
            self.inspect_act.setText(t("menu.inspect", "Inspect local file / stream details..."))
        if hasattr(self, "zoom_in_act"):
            self.zoom_in_act.setText(t("menu.zoom_in", "Zoom in"))
        if hasattr(self, "zoom_in_eq_act"):
            self.zoom_in_eq_act.setText(f"{t('menu.zoom_in', 'Zoom in')} (=)")
        if hasattr(self, "zoom_out_act"):
            self.zoom_out_act.setText(t("menu.zoom_out", "Zoom out"))
        if hasattr(self, "zoom_reset_act"):
            self.zoom_reset_act.setText(t("menu.zoom_reset", "Reset zoom"))
        if hasattr(self, "help_center_act"):
            self.help_center_act.setText(t("menu.help_center", "Help center"))
        if hasattr(self, "platforms_act"):
            self.platforms_act.setText(t("menu.platforms", "Supported platforms and extractors..."))
        if hasattr(self, "updates_act"):
            self.updates_act.setText(t("menu.updates", "Check for updates & dependencies..."))
        if hasattr(self, "about_act"):
            self.about_act.setText(t("menu.about_app", "About GGU_VDOD"))
        if hasattr(self, "uninstall_btn"):
            self.uninstall_btn.setText(t("home.uninstall_btn", "Uninstall"))
            self.uninstall_btn.setMinimumWidth(self.uninstall_btn.sizeHint().width() + 16)
        if hasattr(self, "update_btn"):
            if self.update_btn.isEnabled():
                self.update_btn.setText(t("home.update_btn", "Check for Updates"))
            else:
                self.update_btn.setText(t("home.checking_updates", "Checking…"))
            self.update_btn.setMinimumWidth(self.update_btn.sizeHint().width() + 16)

        # Main Page Labels & Headers
        if hasattr(self, "page_title_lbl"):
            self.page_title_lbl.setText(t("app.title", APP_NAME))
        if hasattr(self, "subtitle_lbl"):
            self.subtitle_lbl.setText(t("app.subtitle", "Paste one or more video links below (one per line)"))
        if hasattr(self, "url_text"):
            self.url_text.setPlaceholderText(t("home.url_placeholder", "https://www.youtube.com/watch?v=..."))
        if hasattr(self, "preview_title_lbl"):
            self.preview_title_lbl.setText(t("home.preview_title", "Video preview"))
        if hasattr(self, "prev_batch_btn"):
            self.prev_batch_btn.setText(t("preview.prev", "◄ Prev"))
        if hasattr(self, "next_batch_btn"):
            self.next_batch_btn.setText(t("preview.next", "Next ►"))
        if hasattr(self, "batch_counter_lbl"):
            self._update_batch_navigation()
        if hasattr(self, "download_thumbnail_btn"):
            self.download_thumbnail_btn.setText(t("preview.download_thumb_btn", "Download thumbnail (HQ)"))
        preview_active = bool(getattr(self, "_current_preview_data", None))
        if hasattr(self, "preview_image"):
            pm = self.preview_image.pixmap()
            has_pixmap = bool(pm is not None and not pm.isNull())
            if not has_pixmap and not preview_active:
                self.preview_image.setText(t("preview.no_preview", "No preview"))
        if hasattr(self, "preview_title") and not preview_active:
            self.preview_title.setText(t("preview.title_placeholder", "Paste a link to preview it"))
        if hasattr(self, "preview_source") and not preview_active:
            self.preview_source.setText(t("preview.source_waiting", "Source: waiting for a link"))
        if hasattr(self, "preview_details") and not preview_active:
            self.preview_details.setText(t("preview.details_placeholder", "Title, duration, uploader, and platform will appear here."))
        if hasattr(self, "preview_status") and not preview_active:
            self.preview_status.setText(t("preview.waiting_status", "Waiting for a link"))
        if hasattr(self, "video_radio"):
            self.video_radio.setText(t("home.video_radio", "Video"))
        if hasattr(self, "audio_radio"):
            self.audio_radio.setText(t("home.audio_radio", "Audio"))
        if hasattr(self, "quality_lbl_widget"):
            self.quality_lbl_widget.setText(t("home.quality_lbl", "Quality:"))
        if hasattr(self, "save_as_lbl_widget"):
            self.save_as_lbl_widget.setText(t("home.save_as_lbl", "Save as:"))
        if hasattr(self, "single_only_check"):
            self.single_only_check.setText(t("home.single_only", "Download single video only (ignore playlist)"))
        if hasattr(self, "save_to_lbl_widget"):
            self.save_to_lbl_widget.setText(t("home.save_to_lbl", "Save to:"))
        if hasattr(self, "browse_button"):
            self.browse_button.setText(t("settings.browse", "Browse…"))

        # Advanced Toggle Bar & Cards
        if hasattr(self, "adv_title_label"):
            self.adv_title_label.setText(t("home.adv_title", "Complex & Advanced Conversion Options"))
        if hasattr(self, "advanced_toggle"):
            self.advanced_toggle.setText(
                t("home.collapse_advanced", "Collapse [-]")
                if self.advanced_toggle.isChecked()
                else t("home.expand_advanced", "Expand [+]")
            )
        if hasattr(self, "complex_help_btn"):
            self.complex_help_btn.setText(t("home.help_btn", "Help"))
        if hasattr(self, "ffmpeg_box"):
            self.ffmpeg_box.setTitle(t("advanced.ffmpeg_group", "FFmpeg location (auto-detected - change only if needed)"))
        if hasattr(self, "ffmpeg_browse_btn"):
            self.ffmpeg_browse_btn.setText(t("settings.browse", "Browse…"))
        if hasattr(self, "auth_box"):
            self.auth_box.setTitle(t("advanced.auth_group", "Authentication and output options"))
        if hasattr(self, "browser_cookies_lbl"):
            self.browser_cookies_lbl.setText(t("advanced.cookie_browser", "Browser cookies:"))
        if hasattr(self, "cookies_file_lbl"):
            self.cookies_file_lbl.setText(t("advanced.cookies_file", "Cookies file:"))
        if hasattr(self, "remember_cookie_path_check"):
            self.remember_cookie_path_check.setText(t("advanced.remember_cookie", "Remember path"))
        if hasattr(self, "cookie_browse_btn"):
            self.cookie_browse_btn.setText(t("advanced.browse_cookie", "Import and validate"))
        if hasattr(self, "proxy_optional_lbl"):
            self.proxy_optional_lbl.setText(t("advanced.proxy_lbl", "Proxy (optional):"))
        if hasattr(self, "check_library_btn"):
            self.check_library_btn.setText(t("advanced.check_library", "Check library updates"))
        if hasattr(self, "download_subs_check"):
            self.download_subs_check.setText(t("advanced.subtitles", "Download subtitles"))
        if hasattr(self, "auto_subs_check"):
            self.auto_subs_check.setText(t("advanced.auto_subs", "Include auto-generated"))
        if hasattr(self, "sub_languages_lbl"):
            self.sub_languages_lbl.setText(t("advanced.sub_langs", "Languages:"))
        if hasattr(self, "sub_lang_pick_btn"):
            self.sub_lang_pick_btn.setText(t("advanced.sub_langs_btn", "Select Languages..."))
        if hasattr(self, "embed_metadata_check"):
            self.embed_metadata_check.setText(t("advanced.embed_metadata", "Embed metadata"))
        if hasattr(self, "embed_thumb_check"):
            self.embed_thumb_check.setText(t("advanced.embed_thumbnail", "Embed thumbnail"))
        if hasattr(self, "live_start_check"):
            self.live_start_check.setText(t("advanced.live_start", "Live: start from beginning"))
        if hasattr(self, "exact_format_lbl"):
            self.exact_format_lbl.setText(t("advanced.custom_format", "Exact format ID(s) (optional):"))
        if hasattr(self, "list_formats_btn"):
            self.list_formats_btn.setText(t("advanced.list_formats", "List formats"))
        if hasattr(self, "conv_box"):
            self.conv_box.setTitle(t("advanced.conversion_group", "Local conversion settings"))
        if hasattr(self, "video_codec_lbl"):
            self.video_codec_lbl.setText(t("advanced.video_codec", "Video codec:"))
        if hasattr(self, "video_bitrate_lbl"):
            self.video_bitrate_lbl.setText(t("advanced.video_bitrate", "Video bitrate:"))
        if hasattr(self, "resolution_lbl"):
            self.resolution_lbl.setText(t("advanced.resolution", "Resolution:"))
        if hasattr(self, "fps_lbl"):
            self.fps_lbl.setText(t("advanced.fps", "FPS:"))
        if hasattr(self, "sample_rate_lbl"):
            self.sample_rate_lbl.setText(t("advanced.sample_rate", "Sample rate:"))
        if hasattr(self, "channels_lbl"):
            self.channels_lbl.setText(t("advanced.channels", "Channels:"))
        if hasattr(self, "compression_lbl"):
            self.compression_lbl.setText(t("advanced.compression", "Compression:"))
        if hasattr(self, "clip_start_lbl"):
            self.clip_start_lbl.setText(t("home.start_time", "Clip start time:"))
        if hasattr(self, "clip_end_lbl"):
            self.clip_end_lbl.setText(t("home.end_time", "Clip end time:"))
        if hasattr(self, "pattern_lbl"):
            self.pattern_lbl.setText(t("advanced.pattern_lbl", "Filename pattern (optional):"))
        if hasattr(self, "clean_sidecars_check"):
            self.clean_sidecars_check.setText(t("advanced.clean_sidecars", "Clean temporary sidecar files after conversion"))

        # Bottom Actions & Log Stream
        if hasattr(self, "download_button"):
            self.download_button.setText(t("home.download_btn", "Start Download Queue"))
        if hasattr(self, "cancel_button"):
            self.cancel_button.setText(t("home.stop_btn", "Cancel Active Queue"))
        if hasattr(self, "open_folder_button"):
            self.open_folder_button.setText(t("home.open_folder_btn", "Open Save Folder"))
        if hasattr(self, "log_title_lbl"):
            self.log_title_lbl.setText(t("home.log_title", "Log Stream"))
        if hasattr(self, "clear_log_btn"):
            self.clear_log_btn.setText(t("home.clear_log", "Clear Log"))
        if hasattr(self, "queue_title_lbl"):
            self.queue_title_lbl.setText(t("home.queue_title", "Download Queue"))
        if hasattr(self, "queue_recovery_btn"):
            self.queue_recovery_btn.setText(t("home.queue_recovery_btn", "Recovery Report"))
        if hasattr(self, "queue_retry_btn"):
            self.queue_retry_btn.setText(t("home.queue_retry_btn", "Retry Failed"))
        if hasattr(self, "queue_clear_btn"):
            self.queue_clear_btn.setText(t("home.queue_clear_btn", "Clear Queue"))
        if hasattr(self, "queue_table"):
            self.queue_table.setHorizontalHeaderLabels([
                "#",
                t("home.queue_col_title", "Title / URL"),
                t("home.queue_col_status", "Status"),
                t("home.queue_col_progress", "Progress"),
                t("home.queue_col_speed", "Speed"),
                t("home.queue_col_eta", "ETA"),
            ])
        if hasattr(self, "update_banner") and hasattr(self.update_banner, "retranslate_ui"):
            self.update_banner.retranslate_ui()

        # Navigation Tabs
        if hasattr(self, "main_tab_widget"):
            self.main_tab_widget.setTabText(0, self._tab_label(t("nav.home", "Downloader Queue")))
            self.main_tab_widget.setTabText(1, self._tab_label(t("nav.auth", "Account Sessions")))
            if self.main_tab_widget.count() > 2:
                self.main_tab_widget.setTabText(2, self._tab_label(t("nav.mailpit", "Local Test Inbox (Mailpit)")))

        # System Tray Menu & Tooltip
        if hasattr(self, "_tray_cancel_act"):
            self._tray_cancel_act.setText(t("tray.cancel_queue", "Cancel Active Queue"))
        if hasattr(self, "_tray_open_folder_act"):
            self._tray_open_folder_act.setText(t("tray.open_folder", "Open Save Folder"))
        if hasattr(self, "_tray_quit_act"):
            self._tray_quit_act.setText(t("tray.quit", "Quit GGU_VDOD"))
        self._sync_tray_menu_state()
        self._refresh_tray_appearance()

